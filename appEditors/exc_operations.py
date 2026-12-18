"""Excellon features use the same cross and native slot endpoints as the editor."""
from math import isfinite

from shapely import LineString, MultiLineString

from appCommon.tool_diameter import same_diameter
from appEditors.appExcEditor import circle_quad_segs_of
from appEditors.appGeoEditor import DrawToolShape
from appEditors.geo_operations import factor, result
from appEditors.grb_operations import _length, _point


def add_tool(storage, params):
    diameter = _length(params.get('diameter'), factor(storage, params, 'diameter'))
    if any(same_diameter(diameter, float(key)) for key in storage.apertures):
        raise ValueError('Tool diameter already exists.')
    storage.apertures[diameter] = {'geometry': []}
    return dict(status='ok', created=[], changed=[], deleted=[], bounds=None, warnings=[], diameter=diameter)


def tool(storage, params, *keys):
    conversion = factor(storage, params, 'diameter', *keys)
    diameter = _length(params['diameter'], conversion)
    matches = [key for key in storage.apertures if same_diameter(float(key), diameter)]
    if len(matches) != 1:
        raise ValueError('Expected one unambiguous tool diameter.')
    return matches[0], conversion


def append(storage, diameter, shape):
    if shape.geo.is_empty or not shape.geo.is_valid or not all(map(isfinite, shape.geo.bounds)):
        raise ValueError('Invalid feature dimensions.')
    shapes = storage.apertures[diameter]['geometry']
    if shapes and hasattr(shapes[0], 'exc_source_diameter'):
        shape.exc_source_diameter = shapes[0].exc_source_diameter
    shapes.append(shape)
    return result(shape, 'created')


def add_drill(storage, params):
    diameter, conversion = tool(storage, params, 'position')
    x, y = _point(params['position'], conversion)
    radius = diameter / 2
    cross = MultiLineString([[(x - radius, y), (x + radius, y)], [(x, y - radius), (x, y + radius)]])
    shape = DrawToolShape(cross)
    shape.exc_center = (x, y)
    return append(storage, diameter, shape)


def add_slot(storage, params):
    diameter, conversion = tool(storage, params, 'start', 'end')
    start, end = (_point(params[key], conversion) for key in ('start', 'end'))
    if start == end:
        raise ValueError('Slot endpoints must be distinct.')
    radius = diameter / 2
    geometry = LineString([start, end]).buffer(radius, circle_quad_segs_of(storage.editor, radius))
    shape = DrawToolShape(geometry)
    shape.exc_slot = (start, end)
    shape.exc_slot_geometry = geometry
    return append(storage, diameter, shape)


OPERATIONS = {'add_tool': add_tool, 'add_drill': add_drill, 'add_slot': add_slot}
