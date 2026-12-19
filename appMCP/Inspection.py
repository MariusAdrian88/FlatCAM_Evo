"""Read-only measurements of project geometry, not inferred nets or design intent."""

import json
import math

from shapely import Geometry, LineString, Point, STRtree, box, union_all
from shapely.affinity import scale
from shapely.errors import GEOSException
from shapely.ops import nearest_points

from appAutomation.Automation import _unit_factor
from appMCP.ProjectObjects import NAMES, SPATIAL


TOOLS = {}
PERMISSIONS = {}
POINT = dict(type='array', items=dict(type='number'), minItems=2, maxItems=2)
MAX_ITEMS = 100


def _tool(name, description, *, targets=True, page=False, **fields):
    properties = dict(fields, units=dict(type='string', enum=['mm', 'in']))
    required = list(fields)
    if targets:
        properties.update(names=NAMES, selected=dict(type='boolean'))
        description += ' Supply names or selected:true. Units default to first target.'
    else:
        required.append('units')
    if page:
        properties.update(limit=dict(type='integer', minimum=1, maximum=MAX_ITEMS),
                          offset=dict(type='integer', minimum=0))
        description += ' IDs are local to this object snapshot.'
    schema = dict(type='object', properties=properties, required=required, additionalProperties=False)
    key = 'flatcam_' + name
    TOOLS[key] = dict(name=key, description=description, inputSchema=schema)
    PERMISSIONS[key] = 'inspect'


_tool('object_get_properties', 'Object type, visibility, source units and tool count.', page=True)
_tool('object_get_statistics', 'Stored primitive counts, union area and union length by object.', page=True)
_tool('inspect_board', 'Combined extent and individual layer statistics, not a board outline.', page=True)
_tool('measure_distance', 'XY distance between points.', targets=False, start=POINT, end=POINT)
_tool('measure_angle', 'Unsigned angle in degrees at vertex.', targets=False, start=POINT, vertex=POINT, end=POINT)
_tool('measure_clearance', 'Minimum distance between two objects; touching or overlapping gives zero.')
_tool('measure_area', 'Area of the union in squared units; open lines have no area.')
_tool('measure_length', 'Union length: lines and polygon boundaries including interior rings.')
_tool('inspect_holes', 'Excellon drill centers and slot endpoints with tool diameters.', page=True)
_tool('inspect_nearest', 'Stored primitives by distance to XY point.', page=True, point=POINT)
_tool('inspect_at', 'Stored primitives covering XY point, including boundaries.', page=True, point=POINT)
_tool('inspect_area', 'Stored primitives intersecting [xmin,ymin,xmax,ymax].', page=True,
      bounds=dict(type='array', items=dict(type='number'), minItems=4, maxItems=4))
_tool('inspect_overlap', 'Two objects: intersection area, length and bounds.')
_tool('inspect_difference', 'Two objects: first minus second, area, length and bounds.')
_tool('inspect_connectivity', 'Touching or intersecting XY components of one layer, not electrical nets.', page=True)
_tool('check_drill_alignment', 'Excellon then filled layer: holes/slots not fully contained in material. '
      'Checks radius from centerline, not pad concentricity.', page=True)
_tool('check_drc', 'Two objects: one minimum separation rule. Intersections always violate, even at zero.',
      minimum=dict(type='number', minimum=0))


def _numbers(values, count):
    if not isinstance(values, list) or len(values) != count or any(
            type(v) not in (int, float) or not math.isfinite(v) for v in values):
        raise ValueError('Expected finite numeric coordinates or dimensions.')
    return values


def _page(items, args):
    limit, offset = args.get('limit', MAX_ITEMS), args.get('offset', 0)
    if type(limit) is not int or not 1 <= limit <= MAX_ITEMS or type(offset) is not int or offset < 0:
        raise ValueError('Expected limit 1..100 and non-negative offset.')
    return dict(items=items[offset:offset + limit], total=len(items), truncated=len(items) > offset + limit)


def _parts(value):
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _parts(item)
    elif isinstance(value, Geometry):
        if value.is_empty:
            return
        if hasattr(value, 'geoms'):
            for part in value.geoms:
                yield from _parts(part)
        elif value.is_valid:
            yield value
        else:
            raise ValueError('Invalid geometry.')
    elif value is not None:
        raise ValueError('Unsupported geometry.')


def _geometry(obj, factor):
    if obj.kind not in SPATIAL:
        raise ValueError('Expected Gerber, Geometry or Excellon.')
    if obj.kind == 'geometry':
        source = [tool.get('solid_geometry') for tool in obj.tools.values()]
    else:
        source = obj.solid_geometry
    parts = [g if factor == 1 else scale(g, factor, factor, origin=(0, 0)) for g in _parts(source)]
    if not parts:
        raise ValueError('Empty geometry: ' + obj.obj_options['name'])
    return parts


def _summary(g):
    return dict(bounds=None if g.is_empty else list(g.bounds), area=g.area, length=g.length)


def _holes(obj, factor, layer=None):
    if obj.kind != 'excellon':
        raise ValueError('Expected Excellon holes.')
    for tid, tool in obj.tools.items():
        diameter = float(tool['tooldia']) * factor
        if not math.isfinite(diameter) or diameter <= 0:
            raise ValueError('Invalid drill diameter.')
        for kind in ('drills', 'slots'):
            for index, feature in enumerate(tool.get(kind, [])):
                points = [feature] if kind == 'drills' else feature
                coords = [_numbers([p.x * factor, p.y * factor], 2) for p in points]
                row = dict(name=obj.obj_options['name'], id=f'{tid}:{kind}:{index}', tool_id=str(tid),
                           diameter=diameter, kind=kind, coordinates=coords)
                if layer is not None:
                    axis = Point(coords[0]) if len(coords) == 1 else LineString(coords)
                    if layer.covers(axis) and layer.boundary.distance(axis) >= diameter / 2:
                        continue
                yield row


def _components(parts):
    tree = STRtree(parts)
    remaining = set(range(len(parts)))
    rows = []
    for index in range(len(parts)):
        if index not in remaining:
            continue
        remaining.remove(index)
        group = [parts[index]]
        for part in group:
            for neighbor in tree.query(part, predicate='intersects'):
                if neighbor in remaining:
                    remaining.remove(neighbor)
                    group.append(parts[neighbor])
        rows.append(dict(id=index, primitives=len(group), **_summary(union_all(group))))
    return rows


def _query(name, args, objects, factors):
    if name == 'object_get_properties':
        return _page([dict(name=o.obj_options['name'], kind=o.kind, visible=bool(o.obj_options.get('plot')),
                           source_units=o.units, tool_count=len(getattr(o, 'tools', {}))) for o in objects], args)
    if name == 'inspect_holes':
        return _page([row for obj, factor in zip(objects, factors) for row in _holes(obj, factor)], args)
    if name in ('check_drill_alignment', 'measure_clearance', 'inspect_overlap', 'inspect_difference', 'check_drc'):
        if len(objects) != 2:
            raise ValueError('Expected exactly two targets.')
    if name == 'check_drill_alignment':
        layer = union_all(_geometry(objects[1], factors[1]))
        if layer.geom_type not in ('Polygon', 'MultiPolygon'):
            raise ValueError('Expected a filled reference layer.')
        rows = list(_holes(objects[0], factors[0], layer))
        return dict(violations=len(rows), **_page(rows, args))

    layers = [_geometry(o, f) for o, f in zip(objects, factors)]
    if name == 'inspect_connectivity':
        if len(objects) != 1:
            raise ValueError('Expected one target.')
        rows = _components(layers[0])
        return dict(component_count=len(rows), **_page(rows, args))
    if name in ('inspect_at', 'inspect_area', 'inspect_nearest'):
        if name == 'inspect_area':
            x, y, right, top = _numbers(args['bounds'], 4)
            if x >= right or y >= top:
                raise ValueError('Expected increasing bounds.')
            probe = box(x, y, right, top)
        else:
            probe = Point(_numbers(args['point'], 2))
        rows = []
        for obj, parts in zip(objects, layers):
            for index, g in enumerate(parts):
                if name == 'inspect_nearest' or g.intersects(probe):
                    rows.append(dict(name=obj.obj_options['name'], id=index, type=g.geom_type,
                                     distance=g.distance(probe), **_summary(g)))
        if name == 'inspect_nearest':
            rows.sort(key=lambda row: row['distance'])
        return _page(rows, args)
    if name in ('measure_area', 'measure_length'):
        return _summary(union_all([g for parts in layers for g in parts]))
    solids = [union_all(parts) for parts in layers]
    if name in ('object_get_statistics', 'inspect_board'):
        rows = [dict(name=o.obj_options['name'], kind=o.kind, primitives=len(parts), **_summary(g))
                for o, parts, g in zip(objects, layers, solids)]
        bounds = [fn(values) for fn, values in zip((min, min, max, max), zip(*(g.bounds for g in solids)))]
        return dict(bounds=bounds, **_page(rows, args))
    a, b = solids
    if name == 'inspect_overlap':
        return dict(intersects=a.intersects(b), **_summary(a.intersection(b)))
    if name == 'inspect_difference':
        return _summary(a.difference(b))
    clearance = a.distance(b)
    result = dict(clearance=clearance, points=[[p.x, p.y] for p in nearest_points(a, b)])
    if name == 'check_drc':
        minimum, = _numbers([args['minimum']], 1)
        if minimum < 0:
            raise ValueError('Expected non-negative minimum.')
        result.update(minimum=minimum, violations=int(clearance < minimum or a.intersects(b)))
    return result


def dispatch(client, name, args):
    if name not in TOOLS:
        raise ValueError('Unknown inspection.')
    schema = TOOLS[name]['inputSchema']
    if set(args) - schema['properties'].keys() or set(schema['required']) - args.keys():
        raise ValueError('Unexpected or missing inspection arguments.')
    operation = name.removeprefix('flatcam_')
    try:
        if 'names' in schema['properties']:
            objects = client.targets(args)
            if not objects or len(objects) > MAX_ITEMS:
                raise ValueError('Expected 1..100 targets.')
            units = args.get('units', objects[0].units)
        else:
            objects = []
            units = args['units']
        if not isinstance(units, str) or units.upper() not in ('MM', 'IN', 'INCH'):
            raise ValueError('Expected mm or in.')
        units = 'mm' if units.upper() == 'MM' else 'in'
        if operation in ('measure_distance', 'measure_angle'):
            start, end = [_numbers(args[key], 2) for key in ('start', 'end')]
            if operation == 'measure_distance':
                result = dict(distance=math.dist(start, end))
            else:
                x, y = _numbers(args['vertex'], 2)
                if [x, y] in (start, end):
                    raise ValueError('Angle requires nonzero arms.')
                delta = math.atan2(start[1] - y, start[0] - x) - math.atan2(end[1] - y, end[0] - x)
                result = dict(degrees=abs(math.degrees(math.remainder(delta, math.tau))))
        else:
            factors = [_unit_factor(o.units, units) for o in objects]
            result = _query(operation, args, objects, factors)
        report = dict(status='ok', units=units, names=[o.obj_options['name'] for o in objects], **result)
        json.dumps(report, allow_nan=False)
        return report
    except (GEOSException, KeyError, TypeError, OverflowError) as exc:
        raise ValueError('Invalid inspection geometry or arguments.') from exc
