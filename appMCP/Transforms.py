"""MCP operations on complete project objects, on the GUI thread."""

import math
from types import SimpleNamespace

import shapely

from appHandlers.appHistory import (HistoryError, HistoryManager, apply_matrix_to_object, history_of,
                                    invert_matrix, object_state, supports_matrix, transform_metadata)
from appHandlers.appSourceRegen import flush
from appParsers.ParseExcellon import Excellon
from camlib import (affine_geometry, affine_mirror_matrix, affine_rotate_matrix, affine_scale_matrix,
                    affine_skew_matrix, affine_translate_matrix, flatten_shapely_geometry)


BOUNDS = 'flatcam_object_bounds'
TRANSFORM = 'flatcam_transform_objects'
LAYOUT = 'flatcam_layout_objects'
UNDO = 'flatcam_transform_undo'
REDO = 'flatcam_transform_redo'
PERMISSIONS = {BOUNDS: 'inspect', TRANSFORM: 'modify', LAYOUT: 'modify', UNDO: 'modify', REDO: 'modify'}


def _choice(*values):
    return dict(type='string', enum=list(values))


def _tool(name, description, required=(), **properties):
    return dict(name=name, description=description, inputSchema=dict(
        type='object', properties=properties, required=list(required), additionalProperties=False))


TARGET = dict(names=dict(type='array', items=dict(type='string'), minItems=1, uniqueItems=True),
              selected=dict(type='boolean'), units=_choice('mm', 'in'))
ACTION = dict(TARGET, preview=dict(type='boolean'))
NUMBER = dict(type='number')
TOOLS = {
    BOUNDS: _tool(BOUNDS, 'Supply names or selected:true. Inspect individual and combined bounds and centers.',
                  ['units'], **TARGET),
    TRANSFORM: _tool(
        TRANSFORM, 'Supply names or selected:true. Move by dx,dy or move_to center x,y. Rotate clockwise by '
        'angle degrees, mirror about axis, scale by sx,sy or skew by ax,ay degrees. Pivot defaults to shared '
        'center; use individual, origin or point (x,y). Preview returns expected bounds without writes.',
        ['units', 'operation'], **ACTION,
        operation=_choice('move', 'move_to', 'rotate', 'mirror', 'scale', 'skew'),
        pivot=_choice('center', 'individual', 'origin', 'point'), axis=_choice('x', 'y'),
        dx=NUMBER, dy=NUMBER, x=NUMBER, y=NUMBER, angle=NUMBER, sx=NUMBER, sy=NUMBER, ax=NUMBER, ay=NUMBER),
    LAYOUT: _tool(
        LAYOUT, 'Supply names or selected:true. Align to the combined edge or center (center_x or center_y), '
        'or distribute along axis by centers (default) or equal gaps. Preview returns bounds without writes.',
        ['units', 'operation'], **ACTION, operation=_choice('align', 'distribute'),
        edge=_choice('left', 'right', 'top', 'bottom', 'center_x', 'center_y'),
        axis=_choice('x', 'y'), spacing=_choice('centers', 'gaps')),
    UNDO: _tool(UNDO, 'Undo only a topmost transform, layout or shape change from this client.'),
    REDO: _tool(REDO, 'Redo only a topmost transform, layout or shape change from this client.')
}


def _validate(name, args):
    schema = TOOLS[name]['inputSchema']
    if not set(schema['required']) <= args.keys() <= schema['properties'].keys():
        raise ValueError('Missing or unexpected parameters.')
    for key, value in args.items():
        field = schema['properties'][key]
        if 'enum' in field and value not in field['enum']:
            raise ValueError('Invalid %s.' % key)
        if field['type'] == 'boolean' and not isinstance(value, bool):
            raise ValueError('Expected boolean %s.' % key)
        if field['type'] == 'number' and (type(value) not in (int, float) or not math.isfinite(value)):
            raise ValueError('Expected finite %s.' % key)
    if name not in (TRANSFORM, LAYOUT):
        return
    op = args['operation']
    fields = dict(move={'dx', 'dy'}, move_to={'x', 'y'}, rotate={'angle'}, mirror={'axis'},
                  scale={'sx', 'sy'}, skew={'ax', 'ay'}, align={'edge'}, distribute={'axis'})[op]
    optional = set()
    if op in ('rotate', 'mirror', 'scale', 'skew'):
        optional.add('pivot')
        if args.get('pivot') == 'point':
            fields.update(('x', 'y'))
    elif op == 'distribute':
        optional.add('spacing')
    given = args.keys() - ACTION.keys() - {'operation'}
    if fields - given:
        raise ValueError('%s: missing. Operation %s needs it.' % (min(fields - given), op))
    if given - fields - optional:
        raise ValueError('%s: operation %s does not use it.' % (min(given - fields - optional), op))


def _bounds(values):
    box = tuple(map(float, values))
    if len(box) != 4 or not all(map(math.isfinite, box)) or box[0] > box[2] or box[1] > box[3]:
        raise ValueError('Invalid object bounds.')
    return box


def _combined(boxes):
    return tuple(fn(values) for fn, values in zip((min, min, max, max), zip(*boxes)))


def _center(box):
    return (box[0] / 2 + box[2] / 2, box[1] / 2 + box[3] / 2)


def _report(objects, boxes, units, factor):
    def describe(box):
        bounds = _bounds(v / factor for v in box)
        return dict(bounds=list(bounds), center=list(_center(bounds)))

    return dict(status='ok', units=units, combined=describe(_combined(boxes)),
                objects=[dict(name=obj.obj_options['name'], kind=obj.kind, **describe(box))
                         for obj, box in zip(objects, boxes)])


def _move(dx, dy):
    return affine_translate_matrix(dx, dy), dict(offset_x=dx, offset_y=dy)


def _transform(args, factor, box, combined, options):
    op = args['operation']
    if op == 'move':
        return _move(args['dx'] * factor, args['dy'] * factor)
    cx, cy = _center(combined)
    if op == 'move_to':
        return _move(args['x'] * factor - cx, args['y'] * factor - cy)
    pivot = args.get('pivot', 'center')
    if pivot == 'point':
        point = args['x'] * factor, args['y'] * factor
    elif pivot == 'individual':
        point = _center(box)
    else:
        point = (0, 0) if pivot == 'origin' else (cx, cy)
    if op == 'rotate':
        return affine_rotate_matrix(-args['angle'], point), dict(rotate=args['angle'])
    if op == 'mirror':
        axis = args['axis'].upper()
        key = 'mirror_y' if axis == 'X' else 'mirror_x'
        return affine_mirror_matrix(axis, point), {key: not options.get(key, False)}
    if op == 'scale':
        sx, sy = args['sx'], args['sy']
        return affine_scale_matrix(sx, sy, point), dict(scale_x=sx, scale_y=sy)
    ax, ay = args['ax'], args['ay']
    if any(abs(math.cos(math.radians(v))) <= 1e-12 for v in (ax, ay)):
        raise ValueError('Undefined skew angle.')
    return affine_skew_matrix(ax, ay, point), dict(skew_x=ax, skew_y=ay)


def _layout(args, boxes, combined):
    if args['operation'] == 'align':
        if len(boxes) < 2:
            raise ValueError('Alignment needs at least two objects.')
        edge = ('left', 'bottom', 'right', 'top', 'center_x', 'center_y').index(args['edge'])
        axis = edge % 2
        target = (combined + _center(combined))[edge]
        offsets = [target - (box + _center(box))[edge] for box in boxes]
    else:
        if len(boxes) < 3:
            raise ValueError('Distribution needs at least three objects.')
        axis = 0 if args['axis'] == 'x' else 1
        centers = [_center(box)[axis] for box in boxes]
        order = sorted(range(len(boxes)), key=centers.__getitem__)
        offsets = [0.] * len(boxes)
        if args.get('spacing') == 'gaps':
            widths = [box[axis + 2] - box[axis] for box in boxes]
            start = boxes[order[0]][axis]
            gap = (boxes[order[-1]][axis + 2] - start - sum(widths)) / (len(boxes) - 1)
            cursor = start + widths[order[0]] + gap
            for i in order[1:-1]:
                offsets[i] = cursor - boxes[i][axis]
                cursor += widths[i] + gap
        else:
            start = centers[order[0]]
            step = (centers[order[-1]] - start) / (len(boxes) - 1)
            for j, i in enumerate(order[1:-1], 1):
                offsets[i] = start + j * step - centers[i]
    return [_move(0, v) if axis else _move(v, 0) for v in offsets]


def _expected(obj, box, matrix):
    try:
        inverse = invert_matrix(matrix)
    except HistoryError as exc:
        raise ValueError(str(exc)) from exc
    a, b, d, e, dx, dy = matrix
    if not math.isfinite(a * e - b * d) or not all(map(math.isfinite, inverse)):
        raise ValueError('Invalid inverse transformation.')
    if obj.kind == 'geometry' and not obj.solid_geometry:
        raise ValueError('Cannot transform empty geometry.')
    if (a, b, d, e) == (1, 0, 0, 1):
        return _bounds((box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy))
    if obj.kind == 'excellon':
        # Physical drills keep their diameter. Rebuild only detached tool dictionaries.
        tools = {}
        for key, tool in obj.tools.items():
            tools[key] = dict(tooldia=tool['tooldia'], drills=affine_geometry(tool.get('drills', []), matrix),
                              slots=affine_geometry(tool.get('slots', []), matrix, any_iterable=True))
        copy = SimpleNamespace(app=obj.app, tools=tools, circle_steps=obj.circle_steps)
        if Excellon.create_geometry(copy) == 'fail':
            raise ValueError('Could not rebuild holes.')
        shapes = copy.solid_geometry
    else:
        shapes = affine_geometry(flatten_shapely_geometry(obj.solid_geometry), matrix)
    return _bounds(shapely.total_bounds(shapes))


def _history(client):
    history = history_of(client.app)
    if not isinstance(history, HistoryManager) or not history.is_recording() or history._group is not None:
        raise ValueError('Project history unavailable or busy.')
    reason = history.blocked_reason()
    if reason:
        raise ValueError(reason)
    return history


def _apply(client, objects, plans):
    history = _history(client)
    if any(history.find(obj.history_uid) is not obj for obj in objects):
        raise ValueError('Target not in active project.')
    flush(client.app, objects)
    label = 'MCP transform'
    completed = []
    names = [obj.obj_options['name'] for obj in objects]
    failure = None
    own = []
    with history.group(label):
        for i, (obj, (matrix, options)) in enumerate(zip(objects, plans)):
            try:
                client.require('modify')
                if tuple(matrix) != (1, 0, 0, 1, 0, 0):
                    checkpoint = object_state(obj)
                    source = getattr(obj, 'source_file', None)
                    before = transform_metadata(obj)
                    try:
                        apply_matrix_to_object(obj, matrix)
                        obj.obj_options.update(options)
                        _bounds(obj.bounds())
                        history.after_change(obj, matrix)
                        history.record_matrix(label, [(obj, matrix, before)])
                        own.append(history._group[1][-1])
                    except Exception:
                        if hasattr(obj, 'source_file'):
                            obj.source_file = source
                        history.restore_state(obj, checkpoint)
                        raise
                completed.append(names[i])
            except Exception as exc:
                code = 'permission_denied' if isinstance(exc, PermissionError) else 'operation_failed'
                failure = dict(status='error', completed=completed, failed=names[i], remaining=names[i + 1:],
                               code=code, message=str(exc))
                break
    if own and history.undo_stack:
        top = history.undo_stack[-1]
        if top is own[0] or getattr(top, 'steps', None) == own:
            client.steps[top] = frozenset({'modify'})
    return failure


def dispatch(client, name, args, objects):
    _validate(name, args)
    preview = args.get('preview', False)
    client.require('inspect' if preview else PERMISSIONS[name])
    if name in (UNDO, REDO):
        history = _history(client)
        stack = history.undo_stack if name == UNDO else history.redo_stack
        if not stack or stack[-1] not in client.steps:
            raise ValueError('No matching MCP transform or change on top of project history.')
        for permission in client.steps[stack[-1]]:
            client.require(permission)
        if not (history.undo() if name == UNDO else history.redo()):
            raise ValueError('Could not replay project history.')
        return dict(status='ok')
    if not objects or not all(supports_matrix(obj) for obj in objects):
        raise ValueError('Expected Gerber, Excellon or Geometry objects.')
    units = args['units']
    native = client.app.app_units.lower()
    factor = (25.4 if units == 'in' else 1.) / (25.4 if native in ('in', 'inch') else 1.)
    boxes = [_bounds(obj.bounds()) for obj in objects]
    if name == BOUNDS:
        return _report(objects, boxes, units, factor)
    combined = _combined(boxes)
    if name == LAYOUT:
        plans = _layout(args, boxes, combined)
    else:
        plans = [_transform(args, factor, box, combined, obj.obj_options) for box, obj in zip(boxes, objects)]
    expected = [_expected(obj, box, matrix) for obj, box, (matrix, _) in zip(objects, boxes, plans)]
    report = _report(objects, expected, units, factor)
    if preview:
        return dict(report, preview=True)
    failure = _apply(client, objects, plans)
    if failure:
        return failure
    return _report(objects, [_bounds(obj.bounds()) for obj in objects], units, factor)
