"""Read-only Gerber queries. Coordinates and distances are in request units."""
from copy import copy
from math import isclose

from shapely import is_valid_reason, total_bounds
from shapely.geometry import Point, box

from appEditors.appGerberEditor import drawn_geometry, is_clear_record, native_display_geometries
from appEditors.grb_operations import _length, _operation, _point, nominal_rectangle, shape_id, shape_kind


def _records(storage):
    for key, tool in storage.apertures.items():
        for shape in tool['geometry']:
            yield key, tool, shape


def _ids(values, known, empty=False):
    if not isinstance(values, list) or not (values or empty):
        raise ValueError('Expected a list of shape IDs.')
    for i in values:
        if not isinstance(i, str) or i not in known:
            raise ValueError("No shape has the ID '%s'." % str(i)[:40])
    return list(dict.fromkeys(values))


def _bounds(images, factor):
    images = [image for image in images if image is not None and not image.is_empty]
    return (total_bounds(images) / factor).tolist() if images else None


def _dimensions(tool, factor):
    return {k: tool[k] / factor for k in ('size', 'width', 'height', 'hole')
            if type(tool.get(k)) in (int, float)}


@_operation()
def get_apertures(storage, params, factor):
    return dict(status='ok', apertures=[
        dict(aperture=k, type=t.get('type'), count=len(t['geometry']), **_dimensions(t, factor))
        for k, t in storage.apertures.items()])


def _describe(storage, params, factor, area=None):
    records = {shape_id(s): (k, t, s) for k, t, s in _records(storage)}
    ids = _ids(params['ids'], records, empty=True) if 'ids' in params else records
    result = []
    for identity in ids:
        key, tool, shape = records[identity]
        if 'aperture' in params and key != params['aperture']:
            continue
        record = shape.geo
        image = drawn_geometry(record)
        if area is not None and not area.intersects(image):
            continue
        kind = shape_kind(tool, record)
        row = dict(id=identity, aperture=key, type=tool.get('type'), kind=kind,
                   polarity='clear' if is_clear_record(record) else 'dark', bounds=_bounds([image], factor),
                   **_dimensions(tool, factor))
        if kind == 'flash':
            row['position'] = [v / factor for v in record['follow'].coords[0]]
            if tool['type'] == 'C':
                row['diameter'] = row['size']
        elif kind == 'stroke':
            row['points'] = [[v / factor for v in p] for p in record['follow'].coords]
            if tool['type'] == 'C':
                row['width'] = row['size']
        result.append(row)
    return dict(status='ok', shapes=result)


@_operation('ids')
def get_shapes(storage, params, factor):
    return _describe(storage, params, factor)


@_operation('ids')
def get_bounds(storage, params, factor):
    images = {shape_id(s): drawn_geometry(s.geo) for _, _, s in _records(storage)}
    ids = _ids(params['ids'], images) if 'ids' in params else images
    return dict(status='ok', bounds=_bounds([images[i] for i in ids], factor))


@_operation('position')
def find_at(storage, params, factor):
    return _describe(storage, params, factor, Point(_point(params['position'], factor)))


@_operation('bounds')
def find_in_area(storage, params, factor):
    bounds = params['bounds']
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        raise ValueError('Expected four bounds.')
    x, y = _point(bounds[:2], factor)
    right, top = _point(bounds[2:], factor)
    if x >= right or y >= top:
        raise ValueError('Expected increasing bounds.')
    return _describe(storage, params, factor, box(x, y, right, top))


@_operation('aperture')
def find_by_aperture(storage, params, factor):
    if type(params['aperture']) not in (int, str) or params['aperture'] not in storage.apertures:
        raise ValueError('Unknown aperture.')
    return _describe(storage, params, factor)


@_operation('ids')
def check_geometry(storage, params, factor):
    records = {shape_id(s): s.geo for _, _, s in _records(storage)}
    violations = []
    for identity in _ids(params['ids'], records):
        record = records[identity]
        image = drawn_geometry(record)
        if image is None:
            reason = 'Missing geometry'
        elif image.is_empty:
            reason = 'Empty geometry'
        elif image.area <= 0:
            reason = 'Zero-area geometry'
        elif not image.is_valid:
            reason = is_valid_reason(image)
        else:
            continue
        violations.append(dict(ids=[identity], bounds=_bounds([image], factor), reason=reason))
    return dict(status='ok', violations=violations)


def _compare(storage, params, factor, minimum):
    shapes = []
    for _, tool, shape in _records(storage):
        rectangle = nominal_rectangle(storage, tool, shape.geo)
        if rectangle is not None:
            shape_id(shape)
            shape = copy(shape)
            key = 'clear' if is_clear_record(shape.geo) else 'solid'
            shape.geo = {**shape.geo, key: rectangle}
        shapes.append(shape)
    shown = native_display_geometries(shapes, {})
    copper = {shape_id(s): g for s, g in shown.items() if not is_clear_record(s.geo)}
    ids = _ids(params['ids'], copper)
    against = _ids(params['against'], copper)
    exclude = _ids(params.get('exclude', []), against, empty=True)
    violations = []
    nearest = None
    seen = set()
    for i in ids:
        for j in against:
            if i == j or j in exclude or (j, i) in seen:
                continue
            seen.add((i, j))
            a, b = copper[i], copper[j]
            if a is None or b is None or not a.is_valid or not b.is_valid:
                raise ValueError('Invalid comparison geometry.')
            if a.is_empty or b.is_empty:
                continue
            distance = a.distance(b) / factor
            pair = dict(ids=[i, j], distance=distance, bounds=_bounds([a, b], factor))
            if nearest is None or distance < nearest['distance']:
                nearest = pair
            if a.intersects(b) or (distance < minimum and not isclose(distance, minimum, rel_tol=1e-12)):
                violations.append(pair)
    return dict(status='ok', violations=violations, nearest=nearest,
                distance=nearest['distance'] if nearest else None)


@_operation('ids', 'against', 'exclude')
def check_intersections(storage, params, factor):
    return _compare(storage, params, factor, 0)


@_operation('ids', 'against', 'exclude', 'minimum')
def check_clearance(storage, params, factor):
    return _compare(storage, params, factor, _length(params['minimum'], 1))


QUERIES = {fn.__name__: fn for fn in (get_apertures, get_shapes, get_bounds, find_at, find_in_area,
                                       find_by_aperture, check_geometry, check_intersections, check_clearance)}
