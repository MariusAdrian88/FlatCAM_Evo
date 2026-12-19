"""Native Gerber operations. The caller owns the session, history and GUI thread.

Pass the editor's aperture dictionary (millimetres), or GerberStorage for a
specific target and its precision settings. Input units default to target units.
Units: mm, in or inch. Pads: C, R or O. Polarity: dark or clear.
Arc direction: cw or ccw. Font style: regular, bold, italic or bi.
"""
import math
from copy import copy, deepcopy
from dataclasses import dataclass
from functools import wraps
from types import SimpleNamespace
from uuid import uuid4

from shapely import GEOSException, total_bounds
from shapely import affinity
from shapely.affinity import translate
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box

from appEditors.grb_plugins.GrbCommon import DrawToolShape, numeric_aperture_codes
from appParsers.ParseGerber import _flash_shape
from camlib import arc, gerber_circle_steps, gerber_quad_segs


@dataclass
class GerberStorage:
    apertures: dict
    app: object
    units: str = 'MM'
    font: object = None


def shape_id(shape):
    """Keep identity on the editor wrapper, never in exported Gerber data."""
    if not hasattr(shape, 'automation_id'):
        shape.automation_id = uuid4().hex
    return shape.automation_id


def place_flash(prepared, point):
    template, origin, from_source = prepared
    if not from_source:
        return {'solid': translate(template['solid'], *point), 'follow': Point(point)}
    result = deepcopy(template)
    # Exposure order and pin/net attributes belong to the source only.
    result.pop('seq', None)
    result.pop('to', None)
    for key in ('solid', 'clear', 'follow'):
        if key in result:
            result[key] = translate(result[key], point[0] - origin.x, point[1] - origin.y)
    return result


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('Expected a finite number.')
    return float(value)


def _length(value, factor):
    length = _number(value) * factor
    if not math.isfinite(length) or length <= 0:
        raise ValueError('Dimensions must be finite and positive.')
    return length


def _point(value, factor):
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise ValueError('Expected an XY position.')
    return tuple(_number(_number(v) * factor) for v in value)


def _points(params, factor):
    values = params['points']
    if not isinstance(values, (tuple, list)) or len(values) < 2:
        raise ValueError('Expected at least two points.')
    points = [_point(value, factor) for value in values]
    if any(a == b for a, b in zip(points, points[1:])):
        raise ValueError('Zero length segment.')
    return points


def _operation(*keys):
    def decorate(function):
        @wraps(function)
        def run(storage, params):
            try:
                if isinstance(storage, dict):
                    storage = GerberStorage(storage, SimpleNamespace(options={}))
                if not isinstance(storage, GerberStorage) or not isinstance(storage.apertures, dict) or \
                        not callable(getattr(getattr(storage.app, 'options', None), 'get', None)) or \
                        not isinstance(storage.units, str):
                    return _error('invalid_storage', 'Expected Gerber editor storage.')
                for tool in storage.apertures.values():
                    if not isinstance(tool, dict) or not isinstance(tool.get('geometry'), list) or any(
                            not isinstance(s, DrawToolShape) or not isinstance(s.geo, dict) for s in tool['geometry']):
                        return _error('invalid_storage', 'Expected editor shapes, not raw Gerber records.')
                if not isinstance(params, dict) or set(params).difference(keys, {'units'}):
                    raise ValueError('Unsupported parameters for ' + function.__name__)
                units = {'MM': 1.0, 'IN': 25.4, 'INCH': 25.4}
                source = str(params.get('units', storage.units)).upper()
                if source not in units or storage.units.upper() not in units:
                    raise ValueError('Expected mm or inch units.')
                return function(storage, params, units[source] / units[storage.units.upper()])
            except KeyError as exc:
                return _error('invalid_params', 'Missing parameter: %s' % exc)
            except (ValueError, TypeError, OverflowError, GEOSException) as exc:
                return _error('invalid_params', str(exc))
        return run
    return decorate


def _error(code, message):
    return {'status': 'error', 'code': code, 'message': message}


def _result(shape, deleted=False):
    images = [shape.geo[k] for k in ('solid', 'clear') if shape.geo.get(k) is not None]
    ids = [shape_id(shape)]
    return {'status': 'ok', 'created': [] if deleted else ids, 'changed': [],
            'deleted': ids if deleted else [], 'bounds': total_bounds(images).tolist(), 'warnings': []}


def _insert(storage, aperture, record):
    image = record.get('solid', record.get('clear'))
    if not isinstance(image, (Polygon, MultiPolygon)) or not image.is_valid or \
            not math.isfinite(image.area) or image.area <= 0:
        raise ValueError('Invalid or empty geometry.')
    tools = storage.apertures
    shape = DrawToolShape(record)
    result = _result(shape)
    record['seq'] = _freeze_order(tools)
    if 'clear' in record:
        record['_automation_clear'] = True
    _attach(tools, aperture, shape)
    return result


def _freeze_order(tools):
    # The editor saves unnumbered drawings last, in storage order. Freeze that
    # order before appending, without modifying a source or history record.
    pending = []
    next_seq = 0
    for tool in tools.values():
        for existing in tool['geometry']:
            if 'clear' in existing.geo and not existing.geo.get('_automation_clear'):
                existing.geo = dict(existing.geo, _automation_clear=True)
            seq = existing.geo.get('seq')
            if isinstance(seq, int):
                next_seq = max(next_seq, seq + 1)
            else:
                pending.append(existing)
    for existing in pending:
        existing.geo = dict(existing.geo, seq=next_seq)
        next_seq += 1
    return next_seq


def _attach(tools, aperture, shape):
    for tool in tools.values():
        if tool.get('hole') == aperture.get('hole') and tool.get('ta') == aperture.get('ta') and \
                all(tool.get(k) == v for k, v in aperture.items()):
            tool['geometry'].append(shape)
            return
    codes = numeric_aperture_codes(tools)
    key = 0 if aperture['type'] == 'REG' and 0 not in codes else max([9] + codes) + 1
    tools[key] = dict(aperture, geometry=[shape])


@_operation('shape', 'position', 'diameter', 'width', 'height')
def add_pad(storage, params, factor):
    point = _point(params['position'], factor)
    kind = params['shape']
    if kind == 'C' and not {'width', 'height'}.intersection(params):
        aperture = {'type': kind, 'size': _length(params['diameter'], factor)}
    elif kind in ('R', 'O') and 'diameter' not in params:
        w, h = _length(params['width'], factor), _length(params['height'], factor)
        aperture = {'type': kind, 'width': w, 'height': h, 'size': math.hypot(w, h)}
    else:
        raise ValueError('Expected C with diameter or R/O with width and height.')
    prepared = ({'solid': _flash_shape(storage, aperture)}, None, False)
    return _insert(storage, aperture, place_flash(prepared, point))


def _stroke(storage, points, width):
    follow = LineString(points)
    quads = gerber_quad_segs(storage.app.options, width / 2, storage.units)
    return _insert(storage, {'type': 'C', 'size': width},
                   {'solid': follow.buffer(width / 2, quads), 'follow': follow})


@_operation('points', 'width')
def add_track(storage, params, factor):
    return _stroke(storage, _points(params, factor), _length(params['width'], factor))


def _region(storage, solid, params):
    polarity = params.get('polarity', 'dark')
    if polarity not in ('dark', 'clear'):
        raise ValueError('Expected dark or clear polarity.')
    follow = solid.exterior if isinstance(solid, Polygon) else solid.boundary
    return _insert(storage, {'type': 'REG', 'size': 0.0},
                   {'solid' if polarity == 'dark' else 'clear': solid, 'follow': follow})


@_operation('points', 'polarity')
def add_region(storage, params, factor):
    points = _points(params, factor)
    if len(points) < 4 or points[0] != points[-1]:
        raise ValueError('Region requires a closed ring.')
    return _region(storage, Polygon(points), params)


@_operation('points', 'polarity')
def add_polygon(storage, params, factor):
    return _region(storage, Polygon(_points(params, factor)), params)


@_operation('position', 'width', 'height', 'polarity')
def add_rectangle(storage, params, factor):
    x, y = _point(params['position'], factor)
    w, h = _length(params['width'], factor), _length(params['height'], factor)
    return _region(storage, box(x, y, x + w, y + h), params)


@_operation('center', 'radius', 'start', 'stop', 'direction', 'width')
def add_arc(storage, params, factor):
    """Angles in degrees; emit a sampled circular stroke at Gerber precision."""
    center = _point(params['center'], factor)
    radius = _length(params['radius'], factor)
    width = _length(params['width'], factor)
    start, stop = _number(params['start']), _number(params['stop'])
    direction = params['direction']
    if direction not in ('cw', 'ccw') or not 0 < abs(stop - start) <= 360:
        raise ValueError('Expected cw or ccw and a nonzero sweep of at most one turn.')
    steps = gerber_circle_steps(storage.app.options, radius, storage.units)
    points = arc(center, radius, math.radians(start % 360), math.radians(stop % 360), direction, steps)
    return _stroke(storage, points, width)


@_operation('position', 'text', 'font', 'size', 'style')
def add_text(storage, params, factor):
    """Render a named font from the caller's ParseFont catalogue; size is in points."""
    x, y = _point(params['position'], factor)
    if not callable(getattr(storage.font, 'font_to_geometry', None)) or not isinstance(params['text'], str) or \
            not params['text'].strip() or not isinstance(params['font'], str) or \
            params.get('style', 'regular') not in ('regular', 'bold', 'italic', 'bi'):
        raise ValueError('A font catalogue and non-empty text are required.')
    solid = storage.font.font_to_geometry(params['text'], params['font'], params.get('style', 'regular'),
                                          _length(params['size'], 1), storage.units, x, y)
    if not isinstance(solid, (Polygon, MultiPolygon)):
        raise ValueError('Unsupported font or text geometry.')
    return _region(storage, solid, params)


@_operation('id')
def delete_shape(storage, params, factor):
    target = params['id']
    if isinstance(target, str) and target:
        for tool in storage.apertures.values():
            for index, shape in enumerate(tool['geometry']):
                if getattr(shape, 'automation_id', None) == target:
                    result = _result(shape, deleted=True)
                    del tool['geometry'][index]
                    return result
    return _error('stale_id', 'Shape not found in this layer.')


def shape_kind(tool, record):
    follow = record.get('follow')
    if tool.get('type') not in (None, 'REG'):
        if isinstance(follow, Point):
            return 'flash'
        if isinstance(follow, LineString) and follow.geom_type == 'LineString' and tool.get('size', 0) > 0:
            return 'stroke'
    return 'unclassified'


def _target(storage, params):
    identity = params['id']
    if isinstance(identity, str) and identity:
        for tool in storage.apertures.values():
            for shape in tool['geometry']:
                if getattr(shape, 'automation_id', None) == identity:
                    return tool, shape
    raise ValueError('Shape not found in this layer.')


_guard = ('minimum', 'against', 'exclude')


def _replace(storage, params, tool, shape, record, aperture=None, duplicate=False):
    image = record.get('solid', record.get('clear'))
    if not isinstance(image, (Polygon, MultiPolygon)) or not image.is_valid or \
            not math.isfinite(image.area) or image.area <= 0:
        raise ValueError('Invalid or empty geometry.')
    candidate = DrawToolShape(record)
    if not duplicate:
        candidate.automation_id = shape_id(shape)
    result = _result(candidate)
    if any(key in params for key in _guard):
        from appAutomation.Inspector import check_clearance
        if 'against' not in params or 'minimum' not in params or 'solid' not in record:
            raise ValueError('Clearance requires dark geometry, comparison IDs and a minimum.')
        # A duplicate is a new top exposure, not a second exposure at the
        # source sequence. Freeze manual records only on the proposed layer.
        tools = {k: dict(t, geometry=[copy(s) for s in t['geometry']])
                 for k, t in storage.apertures.items()}
        items = next(tools[k]['geometry'] for k, t in storage.apertures.items() if t is tool)
        index = tool['geometry'].index(shape)
        if duplicate:
            record['seq'] = _freeze_order(tools)
            items.append(candidate)
        else:
            items[index] = candidate
            if aperture is not None:
                _freeze_order(tools)
                del items[index]
                _attach(tools, aperture, candidate)
        check = check_clearance(GerberStorage(tools, storage.app, storage.units), dict(
            ids=result['created'], against=params['against'], minimum=params['minimum'],
            exclude=params.get('exclude', []), units=params.get('units', storage.units)))
        if check['status'] != 'ok':
            return check
        if check['violations']:
            return dict(_error('clearance', 'Minimum clearance violated.'), violations=check['violations'])
    if duplicate:
        record.pop('to', None)
        record['seq'] = _freeze_order(storage.apertures)
        if 'clear' in record:
            record['_automation_clear'] = True
        tool['geometry'].append(candidate)
        return result
    result['changed'], result['created'] = result['created'], []
    result['bounds'] = total_bounds([box(*_result(shape)['bounds']), box(*result['bounds'])]).tolist()
    if aperture is not None or 'clear' in record:
        _freeze_order(storage.apertures)
        record['seq'] = shape.geo['seq']
        if 'clear' in record:
            record['_automation_clear'] = True
    if aperture is not None:
        tool['geometry'].remove(shape)
        _attach(storage.apertures, aperture, shape)
    shape.geo = record
    return result


def _matches_image(image, expected):
    if not isinstance(image, Polygon) or image.is_empty or not image.is_valid or image.interiors:
        return False
    # Translation and quarter turns can change the last bits of vertices.
    tolerance = 8 * math.ulp(max(abs(v) for v in expected.bounds))
    return image.boundary.hausdorff_distance(expected.boundary) <= tolerance


def nominal_rectangle(storage, tool, record):
    """Undo the parser's rectangle buffer only for a verified native flash."""
    from appEditors.appGerberEditor import drawn_geometry

    center = record.get('follow')
    if tool.get('type') != 'R' or tool.get('hole') or not isinstance(center, Point) or center.is_empty:
        return None
    x, y = center.x, center.y
    w, h = tool['width'] / 2, tool['height'] / 2
    nominal = box(x - w, y - h, x + w, y + h)
    image = drawn_geometry(record)
    if _matches_image(image, nominal) or _matches_image(image, translate(_flash_shape(storage, tool), x, y)):
        return nominal
    return None


def _matches_circle(image, center, radius):
    """Verify a regular sampled circle without assuming a starting angle."""
    points = list(image.exterior.coords)
    steps = len(points) - 1
    if steps % 4 or not image.is_valid or image.interiors:
        return False
    chord = 2 * radius * math.sin(math.pi / steps)
    tolerance = 8 * math.ulp(max(abs(v) for v in image.bounds))
    origin = center.coords[0]
    return all(abs(math.dist(origin, a) - radius) <= tolerance and
               abs(math.dist(a, b) - chord) <= tolerance for a, b in zip(points, points[1:]))


def _resize(storage, params, factor, stroke):
    tool, shape = _target(storage, params)
    record = dict(shape.geo)
    kind = tool['type']
    if shape_kind(tool, record) != ('stroke' if stroke else 'flash') or 'solid' not in record or \
            'clear' in record or tool.get('hole') or kind not in (('C',) if stroke else ('C', 'R', 'O')):
        raise ValueError('Expected a simple dark native stroke or flash without a hole.')
    aperture = {k: v for k, v in tool.items() if k != 'geometry'}
    follow = record['follow']
    if not stroke:
        image = record['solid']
        if not isinstance(image, Polygon) or image.is_empty or follow.is_empty:
            raise ValueError('Expected a non-empty native flash.')
        if kind == 'R':
            native = nominal_rectangle(storage, tool, record) is not None
        elif kind == 'C':
            native = _matches_circle(image, follow, tool['size'] / 2)
        else:
            # Imported flashes can use a different circle resolution from
            # the editor. An obround also has two straight sides.
            steps = len(image.exterior.coords) - 1
            if tool['width'] != tool['height']:
                steps -= 2
            expected = translate(_flash_shape(storage, tool, steps), follow.x, follow.y)
            native = _matches_image(image, expected)
        if not native:
            raise ValueError('Flash geometry does not match the native aperture; resize refused.')
    if kind == 'C':
        if not stroke and ('width' in params or 'height' in params):
            raise ValueError('Circular pads require diameter.')
        aperture['size'] = _length(params['width' if stroke else 'diameter'], factor)
    else:
        if 'diameter' in params:
            raise ValueError('Rectangular and obround pads require width and height.')
        w, h = _length(params['width'], factor), _length(params['height'], factor)
        aperture.update(width=w, height=h, size=math.hypot(w, h))
    if stroke:
        radius = aperture['size'] / 2
        record['solid'] = follow.buffer(radius, gerber_quad_segs(storage.app.options, radius, storage.units))
    else:
        record['solid'] = translate(_flash_shape(storage, aperture), follow.x, follow.y)
    return _replace(storage, params, tool, shape, record, aperture)


@_operation('id', 'diameter', 'width', 'height', *_guard)
def resize_pad(storage, params, factor):
    return _resize(storage, params, factor, False)


@_operation('id', 'width', *_guard)
def change_track_width(storage, params, factor):
    return _resize(storage, params, factor, True)


def _transform(storage, params, transform, duplicate=False, angle=None):
    tool, shape = _target(storage, params)
    record = dict(shape.geo)
    for key in ('solid', 'clear', 'follow'):
        if record.get(key) is not None:
            record[key] = transform(record[key])
    aperture = None
    if angle is not None and tool['type'] not in ('C', 'REG'):
        if tool['type'] not in ('R', 'O') or tool.get('hole'):
            raise ValueError('Cannot transform this native aperture without changing its definition.')
        if angle % 90:
            # An arbitrary rotation is no longer an axis-aligned native flash.
            if 'clear' in record or 'solid' not in record:
                raise ValueError('Unsupported rotation of clear geometry.')
            aperture = {'type': 'REG', 'size': 0.0}
            record['follow'] = record['solid'].boundary
        elif angle % 180:
            aperture = {k: v for k, v in tool.items() if k != 'geometry'}
            aperture.update(width=tool['height'], height=tool['width'])
    return _replace(storage, params, tool, shape, record, aperture, duplicate)


@_operation('id', 'offset', *_guard)
def move_shape(storage, params, factor):
    offset = _point(params['offset'], factor)
    return _transform(storage, params, lambda g: translate(g, *offset))


@_operation('id', 'offset', *_guard)
def duplicate(storage, params, factor):
    offset = _point(params.get('offset', [0, 0]), factor)
    return _transform(storage, params, lambda g: translate(g, *offset), duplicate=True)


@_operation('id', 'angle', 'origin', *_guard)
def rotate(storage, params, factor):
    origin = _point(params['origin'], factor)
    angle = _number(params['angle']) % 360
    return _transform(storage, params, lambda g: affinity.rotate(g, angle, origin), angle=angle)


@_operation('id', 'axis', 'origin', *_guard)
def mirror(storage, params, factor):
    origin = _point(params['origin'], factor)
    if params['axis'] not in ('x', 'y'):
        raise ValueError('Expected x or y mirror axis.')
    x, y = (1, -1) if params['axis'] == 'x' else (-1, 1)
    return _transform(storage, params, lambda g: affinity.scale(g, x, y, origin=origin), angle=0)


@_operation('aperture')
def delete_aperture(storage, params, factor):
    key = params['aperture']
    if type(key) not in (int, str) or key not in storage.apertures:
        raise ValueError('Unknown aperture.')
    if storage.apertures[key]['geometry']:
        return _error('in_use', 'Cannot delete an aperture still in use.')
    del storage.apertures[key]
    return dict(status='ok', created=[], changed=[], deleted=[], deleted_aperture=key, bounds=None, warnings=[])


def _aperture_definition(params, factor):
    kind = params['shape']
    if kind == 'C' and not {'width', 'height'}.intersection(params):
        return dict(type='C', size=_length(params['diameter'], factor))
    if kind in ('R', 'O') and 'diameter' not in params:
        width, height = _length(params['width'], factor), _length(params['height'], factor)
        return dict(type=kind, width=width, height=height, size=_number(math.hypot(width, height)))
    raise ValueError('Expected C with diameter or R/O with width and height.')


@_operation('aperture', 'shape', 'diameter', 'width', 'height')
def add_aperture(storage, params, factor):
    key = params['aperture']
    if type(key) is not int or key < 10 or key in numeric_aperture_codes(storage.apertures):
        raise ValueError('Expected an unused integer aperture code of at least 10.')
    definition = _aperture_definition(params, factor)
    storage.apertures[key] = dict(definition, geometry=[])
    return dict(status='ok', created=[], changed=[], deleted=[], created_aperture=key,
                bounds=None, warnings=[])


@_operation('aperture', 'shape', 'diameter', 'width', 'height')
def edit_aperture(storage, params, factor):
    key = params['aperture']
    if type(key) not in (int, str) or key not in storage.apertures:
        raise ValueError('Unknown aperture.')
    definition = _aperture_definition(params, factor)
    tool = storage.apertures[key]
    if tool.get('type') not in ('C', 'R', 'O') or tool.get('hole'):
        raise ValueError('Expected a simple native aperture without a hole.')
    if tool['geometry'] and definition['type'] != tool['type']:
        raise ValueError('Cannot change the type of an aperture in use.')
    records = []
    bounds = []
    # Validate every replacement before touching the live layer. Each isolated
    # resize uses the same native-flash checks as an individual resize.
    for shape in tool['geometry']:
        staged = copy(shape)
        staged.geo = dict(shape.geo)
        isolated = GerberStorage({key: dict(tool, geometry=[staged])}, storage.app, storage.units)
        stroke = shape_kind(tool, shape.geo) == 'stroke'
        if stroke:
            follow = shape.geo['follow']
            expected = follow.buffer(tool['size'] / 2, gerber_quad_segs(
                storage.app.options, tool['size'] / 2, storage.units))
            if not _matches_image(shape.geo.get('solid'), expected):
                raise ValueError('Track geometry does not match the native aperture.')
        dimensions = dict(params, id=shape_id(staged))
        if stroke:
            dimensions['width'] = dimensions.pop('diameter')
        result = _resize(isolated, dimensions, factor, stroke)
        if result['status'] != 'ok':
            return result
        records.append(staged.geo)
        bounds.append(box(*result['bounds']))
    changed = [shape_id(shape) for shape in tool['geometry']]
    for shape, record in zip(tool['geometry'], records):
        shape.geo = record
    if definition['type'] == 'C':
        tool.pop('width', None)
        tool.pop('height', None)
    tool.update(definition)
    return dict(status='ok', created=[], changed=changed, deleted=[], changed_aperture=key,
                bounds=total_bounds(bounds).tolist() if bounds else None, warnings=[])


def _edit_track(storage, params, factor, operation):
    tool, shape = _target(storage, params)
    record = dict(shape.geo)
    if tool.get('type') != 'C' or tool.get('hole') or shape_kind(tool, record) != 'stroke' or \
            'solid' not in record or 'clear' in record:
        raise ValueError('Expected a simple dark circular-aperture track.')
    radius = _length(tool['size'], 1) / 2
    quads = gerber_quad_segs(storage.app.options, radius, storage.units)
    if not _matches_image(record['solid'], record['follow'].buffer(radius, quads)):
        raise ValueError('Track geometry does not match the native aperture.')
    points = list(record['follow'].coords)
    if operation == 'replace':
        points = _points(params, factor)
    else:
        index = params['index']
        limit = len(points) + (operation == 'insert')
        if type(index) is not int or not 0 <= index < limit:
            raise ValueError('Expected an existing zero-based vertex index (or end index for insertion).')
        if operation == 'insert':
            points.insert(index, _point(params['position'], factor))
        elif operation == 'edit':
            points[index] = _point(params['position'], factor)
        else:
            del points[index]
        points = _points(dict(points=points), 1)
    record['follow'] = LineString(points)
    record['solid'] = record['follow'].buffer(radius, quads)
    return _replace(storage, params, tool, shape, record)


@_operation('id', 'points', *_guard)
def replace_path(storage, params, factor):
    return _edit_track(storage, params, factor, 'replace')


@_operation('id', 'index', 'position', *_guard)
def edit_vertex(storage, params, factor):
    return _edit_track(storage, params, factor, 'edit')


@_operation('id', 'index', 'position', *_guard)
def insert_vertex(storage, params, factor):
    return _edit_track(storage, params, factor, 'insert')


@_operation('id', 'index', *_guard)
def delete_vertex(storage, params, factor):
    return _edit_track(storage, params, factor, 'delete')


@_operation('id', 'distance', *_guard)
def buffer_shape(storage, params, factor):
    tool, shape = _target(storage, params)
    record = dict(shape.geo)
    images = [key for key in ('solid', 'clear') if record.get(key) is not None]
    if len(images) != 1:
        raise ValueError('Expected one dark or clear image.')
    distance = _number(_number(params['distance']) * factor)
    if distance == 0:
        raise ValueError('Expected a nonzero buffer distance.')
    key = images[0]
    record[key] = record[key].buffer(distance, gerber_quad_segs(
        storage.app.options, abs(distance), storage.units))
    record['follow'] = record[key].boundary
    # Buffering changes the native aperture representation to a region.
    return _replace(storage, params, tool, shape, record, dict(type='REG', size=0.0))
