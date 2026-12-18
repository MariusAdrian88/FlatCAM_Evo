"""Geometry operations on native editor wrappers, independent of the active drawing tool."""
from functools import partial
from math import isfinite

from shapely import LinearRing, LineString, Polygon
from shapely.affinity import rotate, scale, translate

from appEditors.appGeoEditor import DrawToolShape
from appEditors.grb_operations import _number, _point, _points, shape_id


def factor(storage, params, *keys):
    if set(params) != {'units', *keys}:
        raise ValueError('Expected parameters: %s.' % ', '.join(keys))
    units = {'MM': 1, 'IN': 25.4, 'INCH': 25.4}
    return units[params['units'].upper()] / units[storage.units.upper()]


def result(shape, action, previous=None):
    bounds = shape.geo.bounds
    if previous is not None:
        bounds = tuple(fn(a, b) for fn, a, b in zip((min, min, max, max), bounds, previous.bounds))
    response = dict(status='ok', created=[], changed=[], deleted=[], bounds=bounds, warnings=[])
    response[action] = [shape_id(shape)]
    return response


def add_path(storage, params):
    points = _points(params, factor(storage, params, 'points'))
    shape = DrawToolShape(LineString(points))
    storage.apertures['geometry']['geometry'].append(shape)
    return result(shape, 'created')


def add_polygon(storage, params):
    points = _points(params, factor(storage, params, 'points'))
    if len(points) < 3 or not Polygon(points).is_valid:
        raise ValueError('Expected a valid polygon.')
    shape = DrawToolShape(LinearRing(points))
    shape.data['type'] = _('Polygon')
    storage.apertures['geometry']['geometry'].append(shape)
    return result(shape, 'created')


def edit(storage, params, operation):
    shapes = storage.apertures['geometry']['geometry']
    shape = next((s for s in shapes if shape_id(s) == params.get('id')), None)
    if shape is None:
        raise ValueError('Unknown geometry shape.')
    if operation in ('select_shape', 'delete_shape'):
        factor(storage, params, 'id')
        if operation == 'select_shape':
            storage.selected = [shape]
            return result(shape, 'selected')
        shapes.remove(shape)
        storage.selected = [s for s in storage.selected if s is not shape]
        return result(shape, 'deleted')
    if operation == 'move_shape':
        offset = _point(params.get('offset'), factor(storage, params, 'id', 'offset'))
        geometry = translate(shape.geo, *offset)
    else:
        argument = 'angle' if operation == 'rotate' else 'axis'
        origin = _point(params.get('origin'), factor(storage, params, 'id', 'origin', argument))
        if operation == 'rotate':
            geometry = rotate(shape.geo, _number(params['angle']), origin=origin)
        else:
            if params['axis'] not in ('x', 'y'):
                raise ValueError('Expected x or y mirror axis.')
            x, y = (1, -1) if params['axis'] == 'x' else (-1, 1)
            geometry = scale(shape.geo, x, y, origin=origin)
    if not geometry.is_valid or not all(map(isfinite, geometry.bounds)):
        raise ValueError('Invalid transformed geometry.')
    replacement = DrawToolShape(geometry)
    replacement.data = dict(shape.data, bounds=replacement.data['bounds'])
    replacement.automation_id = shape_id(shape)
    shapes[shapes.index(shape)] = replacement
    storage.selected = [replacement if s is shape else s for s in storage.selected]
    return result(replacement, 'changed', shape.geo)


OPERATIONS = {
    'add_path': add_path, 'add_polygon': add_polygon,
    **{name: partial(edit, operation=name)
       for name in ('select_shape', 'move_shape', 'rotate', 'mirror', 'delete_shape')}
}
