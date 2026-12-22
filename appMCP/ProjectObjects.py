"""Whole-project operations on resolved, ordered MCP targets."""

from contextlib import nullcontext
from math import isfinite

from appAutomation.Automation import _unit_factor
from appCommon.JobCause import JobCause
from appHandlers.appHistory import history_of
from appHandlers.appSourceRegen import waiting as source_waiting
from appObjects.ProjectContext import unique_name


TOOLS = {}
PERMISSIONS = {}
NAMES = dict(type='array', items=dict(type='string', minLength=1), minItems=1, uniqueItems=True)
SPATIAL = ('gerber', 'geometry', 'excellon')
MAX_COPIES = 100


def _tool(name, permission, description, **fields):
    properties = dict(names=NAMES, selected=dict(type='boolean'), **fields)
    schema = dict(type='object', properties=properties, required=list(fields), additionalProperties=False)
    TOOLS[name] = dict(name=name, description='Supply names or selected:true. ' + description, inputSchema=schema)
    PERMISSIONS[name] = permission


_tool('flatcam_duplicate_objects', 'create', 'Copy objects with unique names. CNC jobs cannot be copied.')
_tool('flatcam_array_objects', 'create',
      'Array Gerber, Geometry or Excellon objects. Rows and columns include the original at (0,0). '
      'Signed pitches in mm or in. At most 100 new objects total.',
      rows=dict(type='integer', minimum=1), columns=dict(type='integer', minimum=1),
      x_pitch=dict(type='number'), y_pitch=dict(type='number'), units=dict(type='string'))
_tool('flatcam_rename_objects', 'modify', 'Supply new_names in target order, without collisions.', new_names=NAMES)
_tool('flatcam_visibility', 'modify', 'Show, hide or isolate. Restore the previous visibility without targets.',
      action=dict(type='string', enum=['show', 'hide', 'isolate', 'restore']))
_tool('flatcam_zoom_objects', 'inspect', 'Zoom to combined bounds. Requires Follow the AI view.')


def _offsets(args, objects):
    rows, columns = args['rows'], args['columns']
    if any(type(n) is not int or n < 1 for n in (rows, columns)) or not (
            1 <= (rows * columns - 1) * len(objects) <= MAX_COPIES):
        raise ValueError('Expected positive dimensions and 1 to 100 new objects.')
    x, y = args['x_pitch'], args['y_pitch']
    if any(type(v) not in (int, float) or not isfinite(v) for v in (x, y)) or (
            columns > 1 and not x or rows > 1 and not y):
        raise ValueError('Expected finite pitches, nonzero on repeated axes.')
    if args['units'].upper() not in ('MM', 'IN', 'INCH') or any(obj.kind not in SPATIAL for obj in objects):
        raise ValueError('Expected Gerber, Geometry or Excellon targets and mm or in units.')
    result = []
    for obj in objects:
        factor = _unit_factor(args['units'], obj.units)
        offsets = [(column * x * factor, row * y * factor)
                   for row in range(rows) for column in range(columns) if row or column]
        if not all(isfinite(v) for pair in offsets for v in pair):
            raise ValueError('Array offset out of range.')
        result.append(offsets)
    return result


def _copy(app, source, name, offset):
    spatial = source.kind in SPATIAL

    def initialize(obj, app_obj):
        obj.copy_from(source)
        if spatial:
            obj.obj_options['plot'] = source.obj_options['plot']
            if offset and obj.offset(offset) == 'fail':
                return 'fail'
            if (offset or source_waiting(app, source)) and obj.regenerate_source() is False:
                return 'fail'

    # The factory records creation and computes bounds after initialization.
    # Its automatic plot would deselect unrelated objects and fit the camera.
    with JobCause(app):
        obj = app.app_obj.new_object(source.kind, name, initialize, plot=False, autoselected=False)
        if obj is None or isinstance(obj, str):
            raise ValueError(JobCause.explain('Could not create ' + name))
    return obj


def _visibility(client, args, objects, project):
    action = args['action']
    if action == 'restore':
        saved = getattr(client, 'previous_visibility', None)
        if objects or 'names' in args or 'selected' in args or saved is None:
            raise ValueError('Restore requires saved visibility and no targets.')
        current = {id(obj) for obj in project}
        if any(id(obj) not in current for obj, visible in saved):
            raise ValueError('Project objects changed since the visibility request.')
        return saved
    if action not in ('show', 'hide', 'isolate'):
        raise ValueError('Unknown visibility action.')
    targets = {id(obj) for obj in objects}
    affected = objects if action != 'isolate' else [obj for obj in project if obj.kind in (*SPATIAL, 'cncjob')]
    return [(obj, action != 'hide' and id(obj) in targets) for obj in affected]


def dispatch(client, name, args, objects):
    app = client.app
    client.require_idle(name)
    restore = name == 'flatcam_visibility' and args.get('action') == 'restore'
    if not objects and not restore:
        raise ValueError('Expected project targets.')
    permission = PERMISSIONS[name]
    client.require(permission)
    project = app.collection.get_list()
    existing = {obj.obj_options['name'] for obj in project}
    names = [obj.obj_options['name'] for obj in objects]
    report = dict(status='ok', completed=[])
    if name in ('flatcam_visibility', 'flatcam_zoom_objects'):
        if any(obj.kind not in (*SPATIAL, 'cncjob') for obj in objects):
            raise ValueError('Expected plottable objects.')
    if name == 'flatcam_zoom_objects':
        if not client.runner.follow:
            raise PermissionError('Enable Follow the AI view to allow zoom.')
        bounds = []
    elif name == 'flatcam_visibility':
        changes = _visibility(client, args, objects, project)
        objects = [obj for obj, visible in changes]
        names = [obj.obj_options['name'] for obj in objects]
        if not restore:
            client.previous_visibility = []
    elif name == 'flatcam_rename_objects':
        new_names = args['new_names']
        if len(new_names) != len(objects) or any(not isinstance(n, str) or not n.strip() for n in new_names) or (
                len(set(new_names)) != len(objects) or any(
                    new != old and new in existing for old, new in zip(names, new_names))):
            raise ValueError('Expected one unique available new name per object.')
        if any(obj.kind == 'cncjob' for obj in objects) and app.object_ops.sender_job_uses(objects):
            raise ValueError('Cannot rename a running job.')
    else:
        if any(obj.kind not in (*SPATIAL, 'script', 'document') for obj in objects):
            raise ValueError('Unsupported copy target.')
        offsets = _offsets(args, objects) if name == 'flatcam_array_objects' else [[None] for obj in objects]
        report['created'] = []

    history = history_of(app)
    with nullcontext() if name == 'flatcam_zoom_objects' else history.group(name):
        for index, (obj, target) in enumerate(zip(objects, names)):
            try:
                client.require(permission)
                if name == 'flatcam_zoom_objects':
                    box = obj.bounds()
                    if len(box) != 4 or not all(isfinite(v) for v in box) or box[0] > box[2] or box[1] > box[3]:
                        raise ValueError('Invalid object bounds.')
                    bounds.append(box)
                    if index == len(objects) - 1:
                        left, bottom, right, top = [fn(v) for fn, v in zip((min, min, max, max), zip(*bounds))]
                        margin = max(right - left, top - bottom, 1e-6) * 0.05
                        client.runner._follow([left - margin, bottom - margin, right + margin, top + margin])
                        report['bounds'] = [left, bottom, right, top]
                elif name == 'flatcam_visibility':
                    visible = changes[index][1]
                    if obj.obj_options['plot'] != visible:
                        previous = obj.obj_options['plot']
                        app.set_plot_visibility([obj] if visible else [], [] if visible else [obj])
                        if not restore and obj.obj_options['plot'] == visible:
                            client.previous_visibility.append((obj, previous))
                elif name == 'flatcam_rename_objects':
                    new = app.collection.rename_object(obj, new_names[index])
                    if new != target:
                        history.record_rename(obj, target, new)
                    if new != new_names[index]:
                        raise ValueError('Rename refused.')
                else:
                    for offset in offsets[index]:
                        client.require(permission)
                        copy_name = unique_name(target + '_copy', existing)
                        copy = _copy(app, obj, copy_name, offset)
                        existing.add(copy.obj_options['name'])
                        report['created'].append(copy.obj_options['name'])
                        if copy.kind in SPATIAL and copy.obj_options['plot']:
                            copy.plot()
                report['completed'].append(target)
            except Exception as exc:
                report.update(status='error', code='operation_failed', message=str(exc), failed=target,
                              remaining=names[index + 1:])
                if isinstance(exc, PermissionError):
                    report['code'] = 'permission_denied'
                break
    if restore and report['status'] == 'ok':
        client.previous_visibility = None
    return report
