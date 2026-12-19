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


@_operation()
def delete_unused_apertures(storage, params, factor):
    keys = [key for key, tool in storage.apertures.items() if not tool['geometry']]
    for key in keys:
        del storage.apertures[key]
    return dict(status='ok', created=[], changed=[], deleted=[], deleted_apertures=keys,
                bounds=None, warnings=[])


@_operation('id', 'xfactor', 'yfactor', 'origin', *_guard)
def scale(storage, params, factor):
    tool, shape = _target(storage, params)
    xfactor = _length(params['xfactor'], 1)
    yfactor = _length(params['yfactor'], 1)
    origin = _point(params['origin'], factor)
    record = dict(shape.geo)
    images = [key for key in ('solid', 'clear') if record.get(key) is not None]
    if len(images) != 1:
        raise ValueError('Expected one dark or clear image.')
    key = images[0]
    record[key] = affinity.scale(record[key], xfactor, yfactor, origin=origin)
    record['follow'] = record[key].boundary
    # Nonuniform scaling cannot generally retain a native aperture.
    return _replace(storage, params, tool, shape, record, dict(type='REG', size=0.0))


@_operation('id', 'tolerance', *_guard)
def simplify(storage, params, factor):
    tool, shape = _target(storage, params)
    tolerance = _length(params['tolerance'], factor)
    record = dict(shape.geo)
    images = [key for key in ('solid', 'clear') if record.get(key) is not None]
    if len(images) != 1:
        raise ValueError('Expected one dark or clear image.')
    key = images[0]
    record[key] = record[key].simplify(tolerance, preserve_topology=True)
    record['follow'] = record[key].boundary
    return _replace(storage, params, tool, shape, record, dict(type='REG', size=0.0))


@_operation('start', 'end', 'width', 'angle', 'lead')
def add_elbow(storage, params, factor):
    start, end = _point(params['start'], factor), _point(params['end'], factor)
    width = _length(params['width'], factor)
    angle, lead = params['angle'], params['lead']
    if type(angle) is not int or angle not in (45, 90) or lead not in ('x', 'y') or start == end:
        raise ValueError('Expected distinct endpoints, angle 45 or 90 and lead x or y.')
    dx, dy = end[0] - start[0], end[1] - start[1]
    if angle == 90:
        corner = (end[0], start[1]) if lead == 'x' else (start[0], end[1])
    else:
        diagonal = min(abs(dx), abs(dy))
        sx, sy = math.copysign(diagonal, dx), math.copysign(diagonal, dy)
        if lead == 'x':
            corner = (end[0] - sx, start[1]) if abs(dx) >= abs(dy) else (end[0], start[1] + sy)
        else:
            corner = (start[0], end[1] - sy) if abs(dy) >= abs(dx) else (start[0] + sx, end[1])
    points = [start]
    if corner not in (start, end):
        points.append(corner)
    points.append(end)
    return _stroke(storage, points, width)


@_operation('ids')
def join_shapes(storage, params, factor):
    """Union plain dark regions, explicitly consuming all but the first ID."""
    from shapely.ops import unary_union

    identities = params['ids']
    if not isinstance(identities, list) or len(identities) < 2 or any(
            not isinstance(identity, str) or not identity for identity in identities) or \
            len(set(identities)) != len(identities):
        raise ValueError('Expected at least two unique shape IDs.')
    targets = [_target(storage, dict(id=identity)) for identity in identities]
    # Moving exposure order across clear records or combining net attributes
    # could change the board, even when the geometric union looks correct.
    if any('clear' in shape.geo for tool in storage.apertures.values() for shape in tool['geometry']):
        raise ValueError('Joining requires a layer without clear exposures.')
    if any(tool.get('type') != 'REG' or tool.get('ta') or 'to' in shape.geo or
           not isinstance(shape.geo.get('solid'), (Polygon, MultiPolygon))
           for tool, shape in targets):
        raise ValueError('Expected plain dark regions without aperture or object attributes.')
    tool, shape = targets[0]
    record = dict(shape.geo)
    record['solid'] = unary_union([item.geo['solid'] for _, item in targets])
    record['follow'] = record['solid'].boundary
    result = _replace(storage, params, tool, shape, record)
    if result['status'] != 'ok':
        return result
    for source, item in targets[1:]:
        source['geometry'].remove(item)
    result['deleted'] = identities[1:]
    return result


@_operation('id')
def split_shape(storage, params, factor):
    """Separate the disconnected polygons of a region, preserving exposure."""
    tool, shape = _target(storage, params)
    keys = [key for key in ('solid', 'clear') if shape.geo.get(key) is not None]
    if tool.get('type') != 'REG' or len(keys) != 1 or \
            not isinstance(shape.geo[keys[0]], MultiPolygon):
        raise ValueError('Expected a multipart region with one dark or clear image.')
    key = keys[0]
    parts = list(shape.geo[key].geoms)
    if len(parts) < 2 or any(not part.is_valid or part.is_empty or not math.isfinite(part.area)
                             or part.area <= 0 for part in parts):
        raise ValueError('Expected at least two valid nonempty polygons.')
    records = [dict(shape.geo, **{key: part, 'follow': part.boundary}) for part in parts]
    result = _replace(storage, params, tool, shape, records[0])
    if result['status'] != 'ok':
        return result
    for record in records[1:]:
        # All parts retain the source sequence and attributes: no exposure is
        # moved above a later clear or dark record.
        if 'seq' in shape.geo:
            record['seq'] = shape.geo['seq']
        if key == 'clear':
            record['_automation_clear'] = True
        item = DrawToolShape(record)
        tool['geometry'].append(item)
        result['created'].append(shape_id(item))
    return result


@_operation('metric', 'minimum', 'maximum')
def select_by_size(storage, params, factor):
    """Return matching IDs; the session owns the editor selection."""
    metric = params['metric']
    if metric not in ('area', 'width', 'height'):
        raise ValueError('Expected area, width or height.')
    conversion = factor ** (2 if metric == 'area' else 1)
    minimum = _number(_number(params['minimum']) * conversion)
    maximum = _number(_number(params['maximum']) * conversion)
    if minimum < 0 or maximum < minimum:
        raise ValueError('Expected 0 <= minimum <= maximum.')
    selected, images = [], []
    for tool in storage.apertures.values():
        for shape in tool['geometry']:
            image = shape.geo.get('solid', shape.geo.get('clear'))
            if not isinstance(image, (Polygon, MultiPolygon)) or image.is_empty:
                continue
            x0, y0, x1, y1 = image.bounds
            size = image.area if metric == 'area' else (x1 - x0 if metric == 'width' else y1 - y0)
            if minimum <= size <= maximum:
                selected.append(shape_id(shape))
                images.append(image)
    return dict(status='ok', created=[], changed=[], deleted=[], selected=selected,
                bounds=total_bounds(images).tolist() if images else None, warnings=[])


def _targets(storage, params):
    identities = params['ids']
    if not isinstance(identities, list) or not identities or any(
            not isinstance(identity, str) or not identity for identity in identities) or \
            len(set(identities)) != len(identities):
        raise ValueError('Expected unique nonempty shape IDs.')
    return [_target(storage, dict(id=identity)) for identity in identities]


def _combined(results, **extra):
    images = [box(*result['bounds']) for result in results if result['bounds'] is not None]
    return dict(status='ok', created=[i for r in results for i in r['created']],
                changed=[i for r in results for i in r['changed']],
                deleted=[i for r in results for i in r['deleted']],
                bounds=total_bounds(images).tolist() if images else None, warnings=[], **extra)


def _membership_result(shapes, **extra):
    result = _combined([_result(shape) for shape in shapes], **extra)
    result['changed'], result['created'] = result['created'], []
    return result


def _atomic(storage, operation):
    """Run multi-record edits detached; retain live wrappers for retained IDs."""
    originals = {shape_id(shape): shape for tool in storage.apertures.values() for shape in tool['geometry']}
    staged = GerberStorage(deepcopy(storage.apertures), storage.app, storage.units, storage.font)
    result = operation(staged)
    if result['status'] != 'ok':
        return result
    for tool in staged.apertures.values():
        retained = []
        for shape in tool['geometry']:
            original = originals.get(shape_id(shape))
            if original is not None and original.geo != shape.geo:
                original.geo = shape.geo
            retained.append(original if original is not None else shape)
        tool['geometry'] = retained
    storage.apertures.clear()
    storage.apertures.update(staged.apertures)
    return result


def _window(params, factor):
    bounds = params['bounds']
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        raise ValueError('Expected xmin, ymin, xmax, ymax.')
    bounds = tuple(_number(_number(value) * factor) for value in bounds)
    if bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
        raise ValueError('Expected a rectangle with positive width and height.')
    return bounds


def _native_editor(storage, selected=()):
    return SimpleNamespace(storage_dict=storage.apertures, selected=list(selected),
                           app=SimpleNamespace(options=storage.app.options, app_units=storage.units))


def _clip(storage, bounds, replace_pad):
    from appEditors.grb_plugins.GrbTrackEditPlugin import _clip_plan

    editor = _native_editor(storage)
    _freeze_order(storage.apertures)
    # Native clipping can rebuild circular tracks; do not silently repair
    # imported records whose image no longer agrees with their aperture.
    for tool in storage.apertures.values():
        for shape in tool['geometry']:
            if shape_kind(tool, shape.geo) == 'stroke' and shape.geo['follow'].intersects(box(*bounds)):
                radius = _length(tool['size'], 1) / 2
                if tool.get('type') != 'C' or tool.get('hole') or 'clear' in shape.geo or not _matches_image(
                        shape.geo.get('solid'), shape.geo['follow'].buffer(
                            radius, gerber_quad_segs(storage.app.options, radius, storage.units))):
                    raise ValueError('Clipping requires native circular tracks without clear geometry or holes.')
    plan = _clip_plan(editor, bounds)
    results, selected, replacements = [], [], []
    for code, index, pieces, cut in plan:
        tool = storage.apertures[code]
        source = tool['geometry'][index]
        kept = [shape for shape, inside in pieces if not (replace_pad and inside)]
        if not cut and kept == [source]:
            if pieces[0][1]:
                selected.append(shape_id(source))
            continue
        old = _result(source)
        # Replace in a second pass: native plan indices address the original lists.
        if kept:
            kept[0].automation_id = shape_id(source)
            changed = [shape_id(source)]
            created = [shape_id(shape) for shape in kept[1:]]
            deleted = []
        else:
            changed, created, deleted = [], [], [shape_id(source)]
        results.append(dict(status='ok', created=created, changed=changed, deleted=deleted,
                            bounds=old['bounds'], warnings=[]))
        for shape, inside in pieces:
            if inside and shape in kept:
                selected.append(shape_id(shape))
        replacements.append((code, index, kept))
    for code, index, kept in reversed(replacements):
        storage.apertures[code]['geometry'][index:index + 1] = kept
    if replace_pad:
        x0, y0, x1, y1 = bounds
        result = add_pad(storage, dict(shape='R', position=[(x0 + x1) / 2, (y0 + y1) / 2],
                                       width=x1 - x0, height=y1 - y0))
        if result['status'] != 'ok':
            return result
        results.insert(0, result)
        selected = result['created']
    return _combined(results, selected=selected)


@_operation('bounds')
def clip(storage, params, factor):
    bounds = _window(params, factor)
    return _atomic(storage, lambda staged: _clip(staged, bounds, False))


@_operation('bounds')
def clip_replace_pad(storage, params, factor):
    bounds = _window(params, factor)
    return _atomic(storage, lambda staged: _clip(staged, bounds, True))


@_operation('bounds', 'offset')
def stretch(storage, params, factor):
    bounds, offset = _window(params, factor), _point(params['offset'], factor)
    if offset == (0, 0):
        raise ValueError('Expected a nonzero stretch offset.')

    def apply(staged):
        results = []

        def inside(point):
            return bounds[0] <= point[0] <= bounds[2] and bounds[1] <= point[1] <= bounds[3]

        for tool in list(staged.apertures.values()):
            for shape in list(tool['geometry']):
                follow = shape.geo.get('follow')
                kind = shape_kind(tool, shape.geo)
                if kind == 'flash':
                    if follow.is_empty:
                        raise ValueError('Cannot stretch an empty flash.')
                    if not inside(follow.coords[0]):
                        continue
                    result = move_shape(staged, dict(id=shape_id(shape), offset=offset))
                elif kind == 'stroke':
                    points = list(follow.coords)
                    moved = [(x + offset[0], y + offset[1]) if inside((x, y)) else (x, y) for x, y in points]
                    if moved == points:
                        continue
                    result = replace_path(staged, dict(id=shape_id(shape), points=moved))
                else:
                    continue
                if result['status'] != 'ok':
                    return result
                results.append(result)
        if not results:
            raise ValueError('Nothing to stretch inside the rectangle.')
        return _combined(results)
    return _atomic(storage, apply)


@_operation('ids', 'tolerance')
def drawn_pads_to_flashes(storage, params, factor):
    from appEditors.grb_plugins.GrbAutoPlugin import recognise, plain_aperture

    tolerance = _length(params['tolerance'], factor)

    def apply(staged):
        results = []
        for tool, shape in _targets(staged, params):
            solid, follow = shape.geo.get('solid'), shape.geo.get('follow')
            if not isinstance(solid, Polygon) or not plain_aperture(tool) or 'clear' in shape.geo or \
                    isinstance(follow, Point):
                raise ValueError('Expected drawn dark pads without holes, macros or clear geometry.')
            if tool.get('type') != 'REG' and (not isinstance(follow, LineString) or
                                             follow.length > min(solid.bounds[2] - solid.bounds[0],
                                                                 solid.bounds[3] - solid.bounds[1])):
                raise ValueError('Expected a region or a short drawn pad track.')
            found = recognise(solid, tolerance)
            if found is None:
                raise ValueError('Drawn pad does not match a native flash within tolerance.')
            kind, center, dims = found
            aperture = dict(type=kind, **dims)
            if kind != 'C':
                aperture['size'] = math.hypot(dims['width'], dims['height'])
            if 'ta' in tool:
                aperture['ta'] = deepcopy(tool['ta'])
            record = dict(shape.geo, solid=translate(_flash_shape(staged, aperture), center.x, center.y),
                          follow=center)
            results.append(_replace(staged, {}, tool, shape, record, aperture))
        return _combined(results)
    return _atomic(storage, apply)


@_operation('ids')
def delete_marked_polygons(storage, params, factor):
    targets = _targets(storage, params)
    if any(tool.get('type') != 'REG' for tool, shape in targets):
        raise ValueError('Expected explicitly marked region IDs.')
    results = [_result(shape, deleted=True) for tool, shape in targets]
    for tool, shape in targets:
        tool['geometry'].remove(shape)
    return _combined(results)


@_operation('ids', 'points')
def erase(storage, params, factor):
    points = _points(params, factor)
    if len(points) < 4 or points[0] != points[-1]:
        raise ValueError('Expected a closed eraser polygon.')
    mask = Polygon(points)
    if not mask.is_valid or mask.area <= 0:
        raise ValueError('Expected a valid eraser polygon.')

    def apply(staged):
        results = []
        for tool, shape in _targets(staged, params):
            record = dict(shape.geo)
            if 'clear' in record or 'solid' not in record:
                raise ValueError('Erasing requires dark geometry without clear components.')
            image = record['solid'].difference(mask)
            if image.equals(record['solid']):
                continue
            if image.is_empty:
                results.append(_result(shape, deleted=True))
                tool['geometry'].remove(shape)
            else:
                record.update(solid=image, follow=image.boundary)
                results.append(_replace(staged, {}, tool, shape, record, dict(type='REG', size=0.0)))
        return _combined(results)
    return _atomic(storage, apply)


@_operation('ids')
def polygonize(storage, params, factor):
    from shapely.ops import unary_union

    targets = _targets(storage, params)
    if any('clear' in shape.geo for tool in storage.apertures.values() for shape in tool['geometry']) or any(
            tool.get('ta') or 'to' in shape.geo or 'solid' not in shape.geo for tool, shape in targets):
        raise ValueError('Polygonize requires unattributed dark geometry on a layer without clear exposures.')
    tool, shape = targets[0]
    image = unary_union([item.geo['solid'] for source, item in targets])
    record = dict(shape.geo, solid=image, follow=image.boundary)
    result = _replace(storage, {}, tool, shape, record, dict(type='REG', size=0.0))
    if result['status'] == 'ok':
        for source, item in targets[1:]:
            source['geometry'].remove(item)
            result['deleted'].append(shape_id(item))
    return result


@_operation('center', 'radius', 'start', 'stop', 'direction', 'polarity')
def add_semidisc(storage, params, factor):
    center, radius = _point(params['center'], factor), _length(params['radius'], factor)
    start, stop = _number(params['start']), _number(params['stop'])
    direction = params['direction']
    if direction not in ('cw', 'ccw') or not 0 < abs(stop - start) < 360:
        raise ValueError('Expected cw or ccw and a nonzero arc of less than one turn.')
    steps = gerber_circle_steps(storage.app.options, radius, storage.units)
    points = arc(center, radius, math.radians(start % 360), math.radians(stop % 360), direction, steps)
    return _region(storage, Polygon(points), params)


@_operation('start')
def renumber_apertures(storage, params, factor):
    from appEditors.grb_plugins.GrbAperturePlugin import _rank

    start = params['start']
    if type(start) is not int or start < 10:
        raise ValueError('Expected an integer starting code of at least 10.')
    regions = {str(key) for key, tool in storage.apertures.items() if tool.get('type') == 'REG'}
    mapping = {}
    for key in sorted((key for key, tool in storage.apertures.items() if tool.get('type') != 'REG'), key=_rank):
        while str(start) in regions:
            start += 1
        mapping[key] = start
        start += 1
    items = [(mapping.get(key, key), tool) for key, tool in storage.apertures.items()]
    changed = [shape for key, tool in storage.apertures.items() if key != mapping.get(key, key)
               for shape in tool['geometry']]
    if any(key != code for key, code in mapping.items()):
        _freeze_order(storage.apertures)
    storage.apertures.clear()
    storage.apertures.update(items)
    return _membership_result(changed, renumbered_apertures={
        key: code for key, code in mapping.items() if key != code})


@_operation()
def merge_duplicate_apertures(storage, params, factor):
    from appEditors.grb_plugins.GrbAperturePlugin import _rank
    from appEditors.grb_plugins.GrbHistory import metadata

    groups, merged = [], {}
    for key in sorted((key for key, tool in storage.apertures.items() if tool.get('type') != 'REG'), key=_rank):
        meta = metadata(storage.apertures[key])
        for kept, previous in groups:
            if meta == previous:
                merged[key] = kept
                break
        else:
            groups.append((key, meta))
    # Preserve exposure order even when source apertures were not numbered.
    if merged:
        _freeze_order(storage.apertures)
    changed = [shape for key in merged for shape in storage.apertures[key]['geometry']]
    for other, kept in merged.items():
        storage.apertures[kept]['geometry'].extend(storage.apertures.pop(other)['geometry'])
    return _membership_result(changed, merged_apertures=merged)


@_operation('decimals')
def round_sizes(storage, params, factor):
    from appEditors.grb_plugins.GrbAperturePlugin import _rounded

    decimals = params['decimals']
    if type(decimals) is not int or not 0 <= decimals <= 9:
        raise ValueError('Expected decimals between zero and nine.')

    def apply(staged):
        results = []
        for key, tool in list(staged.apertures.items()):
            dimensions = _rounded(tool, decimals)
            if dimensions is None:
                continue
            values = dict(aperture=key, shape=tool['type'], units=storage.units)
            if tool['type'] == 'C':
                values['diameter'] = dimensions['size']
            else:
                values.update(width=dimensions['width'], height=dimensions['height'])
            result = edit_aperture(staged, values)
            if result['status'] != 'ok':
                return result
            results.append(result)
        return _combined(results)
    return _atomic(storage, apply)


@_operation('ids', 'size_percent', 'position_percent')
def snowman_fillets(storage, params, factor):
    from appEditors.grb_plugins.GrbAutoPlugin import pad_ends, exit_distance, plain_aperture

    size = _length(params['size_percent'], 1)
    position = _number(params['position_percent'])
    if position < 0:
        raise ValueError('Expected a nonnegative position percentage.')
    targets = _targets(storage, params)
    if any(tool.get('type') != 'C' or not plain_aperture(tool) or 'clear' in shape.geo or
           not isinstance(shape.geo.get('follow'), Point) for tool, shape in targets):
        raise ValueError('Expected explicit plain dark circular pad IDs.')
    for tool, shape in targets:
        image, center = shape.geo.get('solid'), shape.geo['follow']
        if not isinstance(image, Polygon) or image.is_empty or center.is_empty or not _matches_circle(
                image, center, _length(tool['size'], 1) / 2):
            raise ValueError('Pad geometry does not match its circular aperture.')
    # Detection sees all tracks, but only the explicitly selected round pads.
    editor = _native_editor(storage, [shape for tool, shape in targets])
    records = []
    for center, radius, track, line, end in pad_ends(editor):
        track_tool = next(tool for tool in storage.apertures.values() if track in tool['geometry'])
        track_radius = _length(track_tool['size'], 1) / 2
        if 'clear' in track.geo or not plain_aperture(track_tool) or not _matches_image(
                track.geo['solid'], track.geo['follow'].buffer(
                    track_radius, gerber_quad_segs(storage.app.options, track_radius, storage.units))):
            raise ValueError('Snowman fillets require native circular tracks without holes or clear geometry.')
        leave = exit_distance(line, center, radius)
        offset = radius * position / 100
        if leave is None or line.length - leave < offset:
            continue
        diameter = _length(round(2 * radius * size / 100, 6), 1)
        spot = line.interpolate(leave + offset)
        aperture = dict(type='C', size=diameter)
        record = dict(solid=translate(_flash_shape(storage, aperture), spot.x, spot.y), follow=spot)
        if 'to' in track.geo:
            record['to'] = deepcopy(track.geo['to'])
        records.append((aperture, record))
    return _atomic(storage, lambda staged: _combined([_insert(staged, aperture, record)
                                                      for aperture, record in records]))


@_operation('id', 'index', 'position')
def bend(storage, params, factor):
    from appEditors.grb_plugins.GrbTrackBend import BendEdit
    from appEditors.grb_plugins.GrbFollowPlugin import circular_aperture

    _, shape = _target(storage, params)
    follow, index = shape.geo.get('follow'), params['index']
    if not isinstance(follow, LineString) or follow.is_empty or type(index) is not int or \
            not 0 <= index < len(follow.coords):
        raise ValueError('Expected a stored track and an existing zero-based bend index.')
    position = _point(params['position'], factor)
    source = tuple(follow.coords[index])

    def apply(staged):
        editor = _native_editor(staged)
        editor.geometry_revision = 0
        plan = BendEdit(editor, source, 0)
        results = []
        for entry, replacement in zip(plan.entries, plan.replacements(position)):
            code, _, original = entry[:3]
            aperture = staged.apertures[code]
            circular_aperture(aperture)
            results.append(_replace(staged, {}, aperture, original, replacement.geo))
        return _combined(results)
    return _atomic(storage, apply)


@_operation('ids')
def difference_keep(storage, params, factor):
    """Subtract the other selected records from the first without consuming cutters."""
    from shapely.ops import unary_union

    targets = _targets(storage, params)
    if len(targets) < 2 or any('clear' in shape.geo or not isinstance(
            shape.geo.get('solid'), (Polygon, MultiPolygon)) or shape.geo['solid'].is_empty or
            not shape.geo['solid'].is_valid
            for tool, shape in targets):
        raise ValueError('Expected a dark target followed by one or more valid dark cutters.')
    tool, shape = targets[0]
    if tool.get('ta'):
        raise ValueError('Cannot convert an aperture-attributed target into a region.')
    image = shape.geo['solid'].difference(unary_union([item.geo['solid'] for source, item in targets[1:]]))
    if image.is_empty:
        result = _result(shape, deleted=True)
        tool['geometry'].remove(shape)
        return result
    record = dict(shape.geo, solid=image, follow=image.boundary)
    return _replace(storage, {}, tool, shape, record, dict(type='REG', size=0.0))


@_operation('ids')
def invert_selection(storage, params, factor):
    identities = params['ids']
    if not isinstance(identities, list):
        raise ValueError('Expected the current selection IDs.')
    selected = {shape for tool, shape in _targets(storage, params)} if identities else set()
    shapes = [shape for tool in storage.apertures.values() for shape in tool['geometry'] if shape not in selected]
    result = _combined([_result(shape) for shape in shapes])
    result['selected'], result['created'] = result['created'], []
    return result


@_operation('ids')
def join_paths(storage, params, factor):
    """Join one connected, unbranched set of exactly coincident open FOLLOW paths."""
    from shapely.ops import linemerge, unary_union
    from appEditors.grb_plugins.GrbFollowPlugin import circular_aperture, selected_entries, check_junctions
    from appEditors.grb_plugins.GrbTrackBend import sweep_parameters

    def apply(staged):
        targets = _targets(staged, params)
        if len(targets) < 2 or any(tool is not targets[0][0] for tool, shape in targets):
            raise ValueError('Expected at least two open tracks in the same aperture.')
        tool = targets[0][0]
        circular_aperture(tool)
        if any('clear' in shape.geo for aperture in staged.apertures.values() for shape in aperture['geometry']):
            raise ValueError('Joining paths requires a layer without clear exposures.')
        editor = _native_editor(staged, [shape for aperture, shape in targets])
        parameters = [sweep_parameters(editor, tool, shape) for aperture, shape in targets]
        if len(set(parameters)) != 1:
            raise ValueError('Selected tracks have incompatible circular sweeps.')
        extras = [{key: value for key, value in shape.geo.items() if key not in ('solid', 'follow', 'seq')}
                  for aperture, shape in targets]
        if any(extra != extras[0] for extra in extras[1:]):
            raise ValueError('Selected tracks have incompatible object attributes.')
        check_junctions(editor, selected_entries(editor))
        lines = [shape.geo['follow'] for aperture, shape in targets]
        follow = linemerge(lines)
        if type(follow) is not LineString or not follow.is_valid or not follow.is_simple or follow.is_closed or \
                not math.isclose(follow.length, sum(line.length for line in lines), rel_tol=1e-12, abs_tol=1e-12):
            raise ValueError('Expected connected endpoints without gaps, rings, branches or overlaps.')
        record = dict(targets[0][1].geo, solid=unary_union([shape.geo['solid'] for aperture, shape in targets]),
                      follow=follow)
        result = _insert(staged, {key: value for key, value in tool.items() if key != 'geometry'}, record)
        for aperture, shape in targets:
            aperture['geometry'].remove(shape)
            result['deleted'].append(shape_id(shape))
        return result
    return _atomic(storage, apply)


@_operation('ids', 'grid_x', 'grid_y')
def snap_to_grid(storage, params, factor):
    grid_x, grid_y = _length(params['grid_x'], factor), _length(params['grid_y'], factor)

    def snap(point):
        return round(point[0] / grid_x) * grid_x + 0.0, round(point[1] / grid_y) * grid_y + 0.0

    def apply(staged):
        results = []
        for tool, shape in _targets(staged, params):
            follow = shape.geo.get('follow')
            kind = shape_kind(tool, shape.geo)
            if kind == 'flash' and not follow.is_empty:
                position = snap(follow.coords[0])
                record = dict(shape.geo)
                for key in ('solid', 'clear', 'follow'):
                    if record.get(key) is not None:
                        record[key] = translate(record[key], position[0] - follow.x, position[1] - follow.y)
                record['follow'] = Point(position)
                result = _replace(staged, {}, tool, shape, record)
            elif kind == 'stroke' and not follow.is_empty:
                result = replace_path(staged, dict(id=shape_id(shape), points=[snap(point) for point in follow.coords]))
            else:
                raise ValueError('Select flashes or native circular tracks to snap.')
            if result['status'] != 'ok':
                return result
            results.append(result)
        return _combined(results)
    return _atomic(storage, apply)


@_operation('ids', 'aperture')
def transcode_aperture(storage, params, factor):
    from appEditors.grb_plugins.GrbAutoPlugin import plain_aperture
    from appEditors.grb_plugins.GrbTrackBend import sweep_parameters

    key = params['aperture']
    if type(key) not in (str, int) or key not in storage.apertures:
        raise ValueError('Expected an existing target aperture code.')
    if storage.apertures[key].get('type') not in ('C', 'R', 'O') or not plain_aperture(storage.apertures[key]):
        raise ValueError('Expected a plain circular, rectangular or obround target aperture.')

    def apply(staged):
        target = staged.apertures[key]
        results = []
        for tool, shape in _targets(staged, params):
            if tool is target:
                continue
            if 'clear' in shape.geo or not plain_aperture(tool):
                raise ValueError('Transcoding requires plain dark native flashes or tracks.')
            kind = shape_kind(tool, shape.geo)
            follow = shape.geo.get('follow')
            if kind == 'flash':
                dimensions = dict(id=shape_id(shape))
                if tool.get('type') == 'C':
                    dimensions['diameter'] = tool['size']
                else:
                    dimensions.update(width=tool['width'], height=tool['height'])
                candidate = copy(shape)
                candidate.geo = dict(shape.geo)
                validation = GerberStorage({0: dict(tool, geometry=[candidate])}, staged.app, staged.units)
                check = _resize(validation, dimensions, 1, False)
                if check['status'] != 'ok':
                    return check
                record = dict(shape.geo, solid=translate(_flash_shape(staged, target), follow.x, follow.y))
            elif kind == 'stroke' and target['type'] == 'C':
                sweep_parameters(_native_editor(staged), tool, shape)
                radius = _length(target['size'], 1) / 2
                record = dict(shape.geo, solid=follow.buffer(
                    radius, gerber_quad_segs(staged.app.options, radius, staged.units)))
            else:
                raise ValueError('Regions cannot be transcoded; tracks require a circular target aperture.')
            result = _replace(staged, {}, tool, shape, record)
            if result['status'] != 'ok':
                return result
            _freeze_order(staged.apertures)
            tool['geometry'].remove(shape)
            target['geometry'].append(shape)
            results.append(result)
        if not results:
            raise ValueError('Select features outside the target aperture.')
        return _combined(results)
    return _atomic(storage, apply)
