"""Bind provisional native editor wrappers to the shared session and history boundaries."""
from contextlib import contextmanager
from copy import copy
from functools import partial
from math import isclose, isfinite, radians

from shapely import Point, LinearRing, LineString, MultiLineString, Polygon, STRtree
from shapely.affinity import rotate, scale, translate
from shapely.ops import linemerge, polygonize, substring, unary_union

from appEditors import exc_operations, geo_operations
from appEditors.appExcEditor import GENERATED_DRILLS, OperationDiameter, keep_to_id
from appEditors.appGeoEditor import DrawToolShape, resized_circle, shapes_in_size_range
from appEditors.exc_plugins.ExcProperties import native_feature_properties
from appEditors.editor_corner import corner_point
from appEditors.geo_plugins.GeoBufferPlugin import BufferSelectionTool
from appEditors.grb_operations import _length, _number, _point, _points, shape_id
from camlib import arc


def _find(storage, identity):
    for key, tool in storage.apertures.items():
        for shape in tool['geometry']:
            if shape_id(shape) == identity:
                return key, shape
    raise ValueError('Unknown editor shape.')


def _replace(storage, key, shape, replacement, target=None):
    target = key if target is None else target
    replacement.automation_id = shape_id(shape)
    if target == key:
        shapes = storage.apertures[key]['geometry']
        shapes[shapes.index(shape)] = replacement
    else:
        storage.apertures[key]['geometry'].remove(shape)
        storage.apertures.setdefault(target, {'geometry': []})['geometry'].append(replacement)
    storage.selected = [replacement if item is shape else item for item in storage.selected]
    return geo_operations.result(replacement, 'changed', shape.geo)


def _geometry_shape(geometry, source=None):
    if geometry.is_empty or not geometry.is_valid or not all(map(isfinite, geometry.bounds)):
        raise ValueError('Expected valid finite geometry.')
    shape = DrawToolShape(geometry)
    if source is not None:
        shape.data = dict(source.data, bounds=shape.data['bounds'])
    return shape


def geometry_primitive(storage, params, operation):
    if operation == 'add_arc':
        conversion = geo_operations.factor(storage, params, 'center', 'radius', 'start_angle',
                                           'end_angle', 'direction')
        center = _point(params['center'], conversion)
        radius = _length(params['radius'], conversion)
        start, end = (_number(params[field]) for field in ('start_angle', 'end_angle'))
        if params['direction'] not in ('cw', 'ccw') or abs(end - start) > 360:
            raise ValueError('Expected cw or ccw direction and angles within one revolution.')
        geometry = LineString(arc(center, radius, radians(start), radians(end), params['direction'], 64))
    elif operation == 'add_circle':
        conversion = geo_operations.factor(storage, params, 'center', 'radius')
        center = _point(params['center'], conversion)
        radius = _length(params['radius'], conversion)
        # A fixed boundary keeps Geometry replay deterministic: unlike Excellon,
        # Geometry recordings do not carry a circle-resolution preference.
        geometry = Point(center).buffer(radius, 16).exterior
    else:
        conversion = geo_operations.factor(storage, params, 'start', 'end')
        (x0, y0), (x1, y1) = (_point(params[key], conversion) for key in ('start', 'end'))
        if x0 == x1 or y0 == y1:
            raise ValueError('Rectangle dimensions must be nonzero.')
        geometry = LinearRing([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
    shape = _geometry_shape(geometry)
    storage.apertures['geometry']['geometry'].append(shape)
    return geo_operations.result(shape, 'created')


def geometry_path(storage, params, operation):
    key, source = _find(storage, params.get('id'))
    if not isinstance(source.geo, (LineString, LinearRing)):
        raise ValueError('Expected a native path or polygon boundary.')
    closed = isinstance(source.geo, LinearRing)
    if operation == 'replace_path':
        conversion = geo_operations.factor(storage, params, 'id', 'points')
        points = _points(params, conversion)
    else:
        keys = ('id', 'index') if operation == 'delete_vertex' else ('id', 'index', 'position')
        conversion = geo_operations.factor(storage, params, *keys)
        points = list(source.geo.coords)[:-1] if closed else list(source.geo.coords)
        index = params['index']
        limit = len(points) + (operation == 'insert_vertex')
        if type(index) is not int or not 0 <= index < limit:
            raise ValueError('Expected an in-range zero-based vertex index.')
        if operation == 'delete_vertex':
            points.pop(index)
        elif operation == 'insert_vertex':
            points.insert(index, _point(params['position'], conversion))
        else:
            points[index] = _point(params['position'], conversion)
    if len(points) < (3 if closed else 2):
        raise ValueError('Too few path vertices.')
    geometry = LinearRing(points) if closed else LineString(points)
    if closed and not geometry.is_simple:
        raise ValueError('Expected a simple polygon boundary.')
    return _replace(storage, key, source, _geometry_shape(geometry, source))


def _geometry_result(storage, removed, inserted):
    shapes = storage.apertures['geometry']['geometry']
    bounds = [shape.bounds() for shape in [*removed, *inserted]]
    shapes[:] = [shape for shape in shapes if shape not in removed] + inserted
    storage.selected = [shape for shape in storage.selected if shape not in removed] + inserted
    return dict(status='ok', created=[shape_id(shape) for shape in inserted], changed=[],
                deleted=[shape_id(shape) for shape in removed], warnings=[],
                bounds=(min(b[0] for b in bounds), min(b[1] for b in bounds),
                        max(b[2] for b in bounds), max(b[3] for b in bounds)) if bounds else None)


def _geometry_parts(geometry):
    if geometry.is_empty:
        return []
    if geometry.geom_type.startswith('Multi') or geometry.geom_type == 'GeometryCollection':
        return [part for geo in geometry.geoms for part in _geometry_parts(geo)]
    if not isinstance(geometry, (Polygon, LineString, LinearRing)):
        raise ValueError('Operation produced non-path geometry.')
    return [geometry]


def _open_path(shape):
    geometry = shape.geo
    if (type(geometry) is not LineString or geometry.is_closed or geometry.has_z or
            not geometry.is_valid or not geometry.is_simple or geometry.length <= 0 or
            not isfinite(geometry.length)):
        raise ValueError('Expected a simple two-dimensional open path.')
    return geometry


def geometry_modify(storage, params, operation):
    key, source = _find(storage, params.get('id'))
    if operation == 'bend':
        geo_operations.factor(storage, params, 'id', 'index', 'mode')
        geometry = source.geo
        if not isinstance(geometry, (LineString, LinearRing)):
            raise ValueError('Expected a path or polygon boundary.')
        points = list(geometry.coords)
        index, mode = params['index'], params['mode']
        if type(index) is not int or not 0 <= index < len(points) - 1:
            raise ValueError('Expected an in-range zero-based segment index.')
        if type(mode) is not int or mode not in (1, 2, 3, 4, 5):
            raise ValueError('Expected bend mode from 1 to 5.')
        corner = corner_point(mode, points[index], points[index + 1])
        if corner is not None:
            points.insert(index + 1, corner)
        geometry = LinearRing(points) if isinstance(geometry, LinearRing) else LineString(points)
        if not geometry.is_simple:
            raise ValueError('Bend would produce a self-intersecting boundary.')
        return _replace(storage, key, source, _geometry_shape(geometry, source))
    if operation == 'simplify':
        conversion = geo_operations.factor(storage, params, 'id', 'tolerance')
        tolerance = _number(params['tolerance']) * conversion
        if tolerance < 0:
            raise ValueError('Expected nonnegative tolerance.')
        return _replace(storage, key, source,
                        _geometry_shape(source.geo.simplify(tolerance, preserve_topology=True), source))
    if operation == 'split_path':
        conversion = geo_operations.factor(storage, params, 'id', 'position', 'tolerance')
        geometry = _open_path(source)
        tolerance = _number(params['tolerance']) * conversion
        point = Point(_point(params['position'], conversion))
        position = geometry.project(point)
        if (tolerance < 0 or geometry.distance(point) > tolerance or position <= tolerance or
                geometry.length - position <= tolerance):
            raise ValueError('Expected an interior split point within the path tolerance.')
        pieces = [substring(geometry, 0, position), substring(geometry, position, geometry.length)]
    elif operation == 'buffer':
        conversion = geo_operations.factor(storage, params, 'id', 'distance', 'join_style')
        distance = _number(params['distance']) * conversion
        if params['join_style'] not in ('round', 'mitre', 'bevel'):
            raise ValueError('Expected round, mitre or bevel join style.')
        pieces = BufferSelectionTool.buffer_contours(source.geo, distance, 16, params['join_style'])
        if not pieces:
            raise ValueError('Buffer produced no contours.')
        # Native buffering adds contours without removing the source.
        return _geometry_result(storage, [], [_geometry_shape(piece, source) for piece in pieces])
    else:
        geo_operations.factor(storage, params, 'id')
        pieces = []
        for geometry in _geometry_parts(source.geo):
            rings = [geometry.exterior, *geometry.interiors] if isinstance(geometry, Polygon) else [geometry]
            for ring in rings:
                coordinates = list(ring.coords)
                pieces.extend(LineString([a, b]) for a, b in zip(coordinates, coordinates[1:]))
    return _geometry_result(storage, [source], [_geometry_shape(piece, source) for piece in pieces])


def geometry_join(storage, params):
    conversion = geo_operations.factor(storage, params, 'ids', 'tolerance')
    shapes = _geometry_ids(storage, params['ids'])
    tolerance = _number(params['tolerance']) * conversion
    if tolerance < 0:
        raise ValueError('Expected nonnegative tolerance.')
    endpoints = [coord for shape in shapes for coord in (_open_path(shape).coords[0], shape.geo.coords[-1])]
    points = [Point(coord) for coord in endpoints]
    tree = STRtree(points)
    pairs, adjacency = [], [set() for shape in shapes]
    for i, point in enumerate(points):
        candidates = [int(j) for j in tree.query(point, predicate='dwithin', distance=tolerance)
                      if int(j) // 2 != i // 2]
        if len(candidates) > 1:
            raise ValueError('Ambiguous or branching endpoints.')
        if candidates and i < candidates[0]:
            j = candidates[0]
            pairs.append((i, j))
            adjacency[i // 2].add(j // 2)
            adjacency[j // 2].add(i // 2)
    if not pairs:
        raise ValueError('No selected endpoints are within the join tolerance.')
    removed, inserted, retained, visited = [], [], [], set()
    for start in range(len(shapes)):
        if start in visited:
            continue
        component, pending = set(), [start]
        while pending:
            index = pending.pop()
            if index not in component:
                component.add(index)
                pending.extend(adjacency[index] - component)
        visited.update(component)
        members = [shapes[index] for index in sorted(component)]
        if len(members) == 1:
            retained.extend(members)
            continue
        metadata = {k: v for k, v in members[0].data.items() if k != 'bounds'}
        if any({k: v for k, v in member.data.items() if k != 'bounds'} != metadata for member in members[1:]):
            raise ValueError('Joined paths must have compatible metadata and tool ownership.')
        lines = [member.geo for member in members]
        lines.extend(LineString([endpoints[i], endpoints[j]]) for i, j in pairs
                     if i // 2 in component and endpoints[i] != endpoints[j])
        geometry = linemerge(lines)
        if (type(geometry) is not LineString or not geometry.is_simple or not geometry.is_valid or
                not isclose(geometry.length, sum(line.length for line in lines), rel_tol=1e-12, abs_tol=1e-12)):
            raise ValueError('Join would create overlapping or invalid geometry.')
        removed.extend(members)
        inserted.append(_geometry_shape(geometry, members[0]))
    if not MultiLineString([shape.geo for shape in [*retained, *inserted]]).is_simple:
        raise ValueError('Joined components would intersect or branch.')
    return _geometry_result(storage, removed, inserted)


def _geometry_ids(storage, identities, minimum=2):
    if (not isinstance(identities, list) or len(identities) < minimum or
            any(not isinstance(identity, str) for identity in identities) or
            len(set(identities)) != len(identities)):
        raise ValueError('Expected at least %d distinct shape IDs.' % minimum)
    return [_find(storage, identity)[1] for identity in identities]


def geometry_paint(storage, params):
    import logging
    from types import SimpleNamespace
    from camlib import Geometry

    factor = geo_operations.factor(storage, params, 'id', 'diameter', 'overlap', 'angle')
    _, shape = _find(storage, params['id'])
    polygon = shape.geo
    if isinstance(polygon, (LineString, LinearRing)) and polygon.is_ring:
        polygon = Polygon(polygon)
    if not isinstance(polygon, Polygon) or polygon.is_empty or not polygon.is_valid:
        raise ValueError('Paint requires a valid polygon or closed contour.')
    diameter = _length(params['diameter'], factor)
    overlap = _number(params['overlap']) / 100
    angle = _number(params['angle'])
    if not 0 <= overlap < 1 or not 0 <= angle < 180:
        raise ValueError('Expected overlap in [0, 100) and angle in [0, 180).')
    left, bottom, right, top = polygon.bounds
    if diameter * (1 - overlap) * 10000 < right - left + top - bottom:
        raise ValueError('Paint would exceed the scan line budget.')
    # Pin contour accuracy for replay, independently of later preference changes.
    app = SimpleNamespace(options={'tools_clearing_edge': 'strict', 'tools_clearing_error': 0},
                          log=logging.getLogger(__name__), abort_flag=False)
    paths = Geometry.clear_polygon_lines(SimpleNamespace(app=app), polygon, diameter, 64, overlap=overlap,
                                         connect=False, contour=True, angle=angle)
    if not paths or isinstance(paths, str):
        raise ValueError('The cutter does not fit the contour.')
    inserted = [_geometry_shape(line, shape) for line in paths.get_objects()]
    if not inserted:
        raise ValueError('Paint produced no paths.')
    return _geometry_result(storage, [], inserted)


def geometry_boolean(storage, params, operation):
    geo_operations.factor(storage, params, 'ids')
    shapes = _geometry_ids(storage, params['ids'])
    geometries = []
    for shape in shapes:
        geometry = shape.geo
        if isinstance(geometry, (LineString, LinearRing)) and geometry.is_ring:
            geometry = Polygon(geometry)
        if not isinstance(geometry, Polygon) or not geometry.is_valid:
            raise ValueError('Boolean operations require valid polygons or closed boundaries.')
        geometries.append(geometry)
    if operation == 'union':
        geometry = unary_union(geometries)
    elif operation == 'difference':
        geometry = geometries[0].difference(unary_union(geometries[1:]))
    else:
        geometry = geometries[0]
        for other in geometries[1:]:
            geometry = geometry.intersection(other)
    # Keep polygons intact: converting to an exterior would silently lose holes.
    inserted = [_geometry_shape(piece, shapes[0]) for piece in _geometry_parts(geometry)]
    return _geometry_result(storage, shapes, inserted)


def geometry_invert_selection(storage, params):
    geo_operations.factor(storage, params)
    storage.selected = [shape for shape in storage.apertures['geometry']['geometry']
                        if shape not in storage.selected]
    bounds = [shape.geo.bounds for shape in storage.selected]
    return dict(status='ok', created=[], changed=[], deleted=[], warnings=[],
                selected=[shape_id(shape) for shape in storage.selected],
                bounds=(min(b[0] for b in bounds), min(b[1] for b in bounds),
                        max(b[2] for b in bounds), max(b[3] for b in bounds)) if bounds else None)


def geometry_size_filter(storage, params, operation):
    conversion = geo_operations.factor(storage, params, 'ranges')
    ranges = params['ranges']
    if not isinstance(ranges, dict) or not ranges or set(ranges) - {'area', 'length'}:
        raise ValueError('Expected area and/or length ranges.')
    limits = {}
    for metric, values in ranges.items():
        if not isinstance(values, (list, tuple)) or len(values) != 2:
            raise ValueError('Expected inclusive minimum and maximum size.')
        low, high = (_number(value) * conversion ** (2 if metric == 'area' else 1) for value in values)
        if not isfinite(low) or not isfinite(high) or not 0 <= low <= high:
            raise ValueError('Expected finite nonnegative ordered size limits.')
        limits[metric] = (low, high)
    scope = storage.apertures['geometry']['geometry']
    if operation == 'delete_by_size' and storage.selected:
        scope = storage.selected
    matches = shapes_in_size_range(scope, limits.get('area'), limits.get('length'))
    if operation == 'delete_by_size':
        return _geometry_result(storage, matches, [])
    storage.selected = matches
    bounds = [shape.bounds() for shape in matches]
    return dict(status='ok', created=[], changed=[], deleted=[], warnings=[],
                selected=[shape_id(shape) for shape in matches],
                bounds=(min(b[0] for b in bounds), min(b[1] for b in bounds),
                        max(b[2] for b in bounds), max(b[3] for b in bounds)) if bounds else None)


def geometry_resize_circles(storage, params):
    conversion = geo_operations.factor(storage, params, 'ids', 'diameter')
    diameter = _length(params['diameter'], conversion)
    sources = _geometry_ids(storage, params['ids'], minimum=1)
    replacements = [(source, resized_circle(source.geo, diameter)) for source in sources]
    replacements = [(source, _geometry_shape(geometry, source)) for source, geometry in replacements
                    if geometry is not None]
    if not replacements:
        raise ValueError('No circle found in the supplied shapes.')
    response = dict(status='ok', created=[], changed=[], deleted=[], warnings=[], bounds=None)
    bounds = []
    for source, replacement in replacements:
        result = _replace(storage, 'geometry', source, replacement)
        response['changed'].extend(result['changed'])
        bounds.append(result['bounds'])
    response['bounds'] = (min(b[0] for b in bounds), min(b[1] for b in bounds),
                          max(b[2] for b in bounds), max(b[3] for b in bounds))
    if len(replacements) < len(sources):
        response['warnings'].append('%d non-circle shapes skipped.' % (len(sources) - len(replacements)))
    return response


def _filled_geometry(geometry):
    return Polygon(geometry) if isinstance(geometry, (LineString, LinearRing)) and geometry.is_ring else geometry


def geometry_cut(storage, params, operation):
    geo_operations.factor(storage, params, 'id', 'against')
    source = _find(storage, params['id'])[1]
    cutters = _geometry_ids(storage, params['against'], minimum=1)
    if source in cutters:
        raise ValueError('The target cannot also be a cutter.')
    cutter_parts = [_filled_geometry(part) for cutter in cutters for part in _geometry_parts(cutter.geo)]
    if operation == 'subtract_keep' and any(not isinstance(part, Polygon) for part in cutter_parts):
        raise ValueError('Subtraction cutters must be polygons or closed boundaries.')
    tool = unary_union(cutter_parts)
    if operation == 'subtract_keep':
        target_parts = [_filled_geometry(part) for part in _geometry_parts(source.geo)]
        if any(not isinstance(part, Polygon) for part in target_parts):
            raise ValueError('Subtraction requires a polygon or closed target boundary.')
        target = unary_union(target_parts)
        parts = _geometry_parts(target.difference(tool))
    else:
        paths = []
        for part in _geometry_parts(source.geo):
            paths.extend([part.exterior, *part.interiors] if isinstance(part, Polygon) else [part])
        parts = [piece for path in paths for piece in _geometry_parts(path.difference(tool))]
    return _geometry_result(storage, [source], [_geometry_shape(part, source) for part in parts])


def geometry_erase(storage, params):
    conversion = geo_operations.factor(storage, params, 'ids', 'offset')
    cutters = _geometry_ids(storage, params['ids'], minimum=1)
    offset = _point(params['offset'], conversion)
    areas = []
    for cutter in cutters:
        for part in _geometry_parts(translate(cutter.geo, *offset).buffer(0.0000001)):
            if not isinstance(part, Polygon):
                raise ValueError('Expected a polygonal eraser area.')
            # Native Eraser fills the exterior of each buffered template.
            areas.append(Polygon(part.exterior))
    area = unary_union(areas)
    removed, inserted = [], []
    for source in storage.apertures['geometry']['geometry']:
        if source.geo.intersects(area):
            parts = _geometry_parts(source.geo.difference(area))
            inserted.extend(_geometry_shape(part, source) for part in parts)
            removed.append(source)
    return _geometry_result(storage, removed, inserted)


def geometry_polygonize(storage, params):
    geo_operations.factor(storage, params, 'ids')
    sources = _geometry_ids(storage, params['ids'], minimum=1)
    parts = {source: _geometry_parts(source.geo) for source in sources}
    lines = [part for geometries in parts.values() for part in geometries
             if isinstance(part, (LineString, LinearRing))]
    polygons = list(polygonize(unary_union(lines)))
    if not polygons:
        raise ValueError('Expected paths enclosing at least one area.')
    boundaries = unary_union([polygon.boundary for polygon in polygons])
    inserted = [_geometry_shape(polygon) for polygon in polygons]
    removed = []
    for source, geometries in parts.items():
        remaining = [part.difference(boundaries) if isinstance(part, (LineString, LinearRing)) else part
                     for part in geometries]
        if all(before.equals(after) for before, after in zip(geometries, remaining)):
            continue
        removed.append(source)
        inserted.extend(_geometry_shape(part, source) for geometry in remaining
                        for part in _geometry_parts(geometry))
    return _geometry_result(storage, removed, inserted)


def geometry_stamp_copies(storage, params):
    conversion = geo_operations.factor(storage, params, 'id', 'offsets')
    source = _find(storage, params['id'])[1]
    offsets = params['offsets']
    if not isinstance(offsets, list) or not 1 <= len(offsets) <= 1000:
        raise ValueError('Expected one to 1000 copy offsets.')
    inserted = [_geometry_shape(translate(source.geo, *_point(offset, conversion)), source) for offset in offsets]
    return _geometry_result(storage, [], inserted)


def geometry_text(storage, params):
    conversion = geo_operations.factor(storage, params, 'position', 'text', 'font', 'size', 'style')
    position = _point(params['position'], conversion)
    font = getattr(storage, 'font', None)
    if (not callable(getattr(font, 'font_to_geometry', None)) or
            not isinstance(params['text'], str) or not params['text'].strip() or
            not isinstance(params['font'], str) or not params['font'].strip() or
            params['style'] not in ('regular', 'bold', 'italic', 'bi')):
        raise ValueError('Expected a font catalogue, nonempty text and supported font style.')
    geometry = font.font_to_geometry(params['text'], params['font'], params['style'],
                                    _length(params['size'], 1), storage.units, *position)
    if (not hasattr(geometry, 'geom_type') or geometry.geom_type not in ('Polygon', 'MultiPolygon') or
            geometry.is_empty or not geometry.is_valid):
        raise ValueError('The font produced no supported text geometry.')
    polygons = _geometry_parts(geometry)
    if not polygons:
        raise ValueError('The font produced no text outlines.')
    inserted = [_geometry_shape(ring) for polygon in polygons for ring in [polygon.exterior, *polygon.interiors]]
    return _geometry_result(storage, [], inserted)


def _transform(params, storage, operation):
    if operation == 'circular_array':
        conversion = geo_operations.factor(storage, params, 'id', 'count', 'origin', 'angle')
        origin = _point(params['origin'], conversion)
        angle = _number(params['angle'])
        if not 0 < abs(angle) < 360:
            raise ValueError('Expected a nonzero angular step smaller than one revolution.')
        return lambda geo: rotate(geo, angle, origin=origin), 1
    if operation in ('move_shape', 'duplicate', 'array'):
        keys = ('id', 'count', 'offset') if operation == 'array' else ('id', 'offset')
        conversion = geo_operations.factor(storage, params, *keys)
        offset = _point(params['offset'], conversion)
        return lambda geo: translate(geo, *offset), 1
    argument = {'rotate': 'angle', 'mirror': 'axis', 'scale': 'factor'}[operation]
    conversion = geo_operations.factor(storage, params, 'id', 'origin', argument)
    origin = _point(params['origin'], conversion)
    if operation == 'rotate':
        angle = _number(params['angle'])
        return lambda geo: rotate(geo, angle, origin=origin), 1
    if operation == 'mirror':
        if params['axis'] not in ('x', 'y'):
            raise ValueError('Expected x or y mirror axis.')
        x, y = (1, -1) if params['axis'] == 'x' else (-1, 1)
        return lambda geo: scale(geo, x, y, origin=origin), 1
    value = _length(params['factor'], 1)
    return lambda geo: scale(geo, value, value, origin=origin), value


def _feature(storage, diameter, source, transform=lambda geo: geo, target=None):
    record = native_feature_properties(source, diameter, 0)
    # the native operations take a plain number, not the key of one of the tools of equal diameter
    width = float(diameter if target is None else target)
    scratch = copy(storage)
    scratch.apertures = {width: {'geometry': []}}
    if record['type'] == 'drill':
        center = transform(Point(record['center']))
        exc_operations.add_drill(scratch, dict(units=storage.units, diameter=width,
                                               position=[center.x, center.y]))
    else:
        line = transform(LineString(record['endpoints']))
        exc_operations.add_slot(scratch, dict(units=storage.units, diameter=width,
                                              start=list(line.coords[0]), end=list(line.coords[-1])))
    replacement = scratch.apertures[width]['geometry'][0]
    _feature_metadata(replacement, source, diameter)
    return replacement


def _feature_metadata(replacement, source, diameter):
    replacement.exc_source_diameter = getattr(source, 'exc_source_diameter', diameter)
    keep_to_id(replacement, source)
    if getattr(source, GENERATED_DRILLS, False):
        setattr(replacement, GENERATED_DRILLS, True)


def _destination(storage, diameter, source):
    if exc_operations.same_diameter(float(source), diameter):
        return source
    matches = [key for key in storage.apertures if exc_operations.same_diameter(float(key), diameter)]
    if len(matches) > 1:
        raise ValueError('Expected one unambiguous tool diameter.')
    if matches:
        return matches[0]
    return OperationDiameter(diameter, source.tool_id) if isinstance(source, OperationDiameter) else diameter


def edit_shape(storage, params, operation):
    key, shape = _find(storage, params.get('id'))
    if operation in ('select_shape', 'delete_shape'):
        geo_operations.factor(storage, params, 'id')
        if operation == 'select_shape':
            storage.selected = [shape]
            return geo_operations.result(shape, 'selected')
        storage.apertures[key]['geometry'].remove(shape)
        storage.selected = [item for item in storage.selected if item is not shape]
        return geo_operations.result(shape, 'deleted')
    if operation == 'edit_slot':
        conversion = geo_operations.factor(storage, params, 'id', 'start', 'end')
        if native_feature_properties(shape, key, 0)['type'] != 'slot':
            raise ValueError('Expected a slot.')
        width = float(key)
        scratch = copy(storage)
        scratch.apertures = {width: {'geometry': []}}
        start, end = (_point(params[field], conversion) for field in ('start', 'end'))
        exc_operations.add_slot(scratch, dict(units=storage.units, diameter=width, start=start, end=end))
        replacement = scratch.apertures[width]['geometry'][0]
        _feature_metadata(replacement, shape, key)
        target = key
    elif operation == 'resize_feature':
        conversion = geo_operations.factor(storage, params, 'id', 'diameter')
        diameter = _length(params['diameter'], conversion)
        target = _destination(storage, diameter, key)
        replacement = _feature(storage, key, shape, target=target)
    else:
        transform, size = _transform(params, storage, operation)
        target = key
        if operation in ('array', 'circular_array'):
            count = params['count']
            if type(count) is not int or not 2 <= count <= 1000:
                raise ValueError('Expected an array count from 2 to 1000, including the source.')
            if operation == 'circular_array' and abs(params['angle']) * (count - 1) >= 360:
                raise ValueError('Array would meet or pass the starting angle.')
        else:
            count = 2
        if storage.kind == 'excellon':
            diameter = float(key) * size
            target = key if size == 1 else _destination(storage, diameter, key)
            replacement = _feature(storage, key, shape, transform, target)
        else:
            replacement = _geometry_shape(transform(shape.geo), shape)
        if operation in ('duplicate', 'array', 'circular_array'):
            copies = [replacement]
            for _ in range(count - 2):
                previous = copies[-1]
                copies.append(_feature(storage, key, previous, transform) if storage.kind == 'excellon'
                              else _geometry_shape(transform(previous.geo), shape))
            storage.apertures[key]['geometry'].extend(copies)
            response = geo_operations.result(copies[0], 'created')
            response['created'] = [shape_id(item) for item in copies]
            bounds = [item.geo.bounds for item in copies]
            response['bounds'] = (min(b[0] for b in bounds), min(b[1] for b in bounds),
                                  max(b[2] for b in bounds), max(b[3] for b in bounds))
            return response
    return _replace(storage, key, shape, replacement, target)


def edit_tool(storage, params, operation):
    extras = ('new_diameter',) if operation == 'resize_tool' else ()
    diameter, conversion = exc_operations.tool(storage, params, *extras)
    shapes = storage.apertures[diameter]['geometry']
    if operation == 'resize_tool':
        target = _length(params['new_diameter'], conversion)
        if any(exc_operations.same_diameter(float(key), target) for key in storage.apertures):
            raise ValueError('Tool diameter already exists.')
        if isinstance(diameter, OperationDiameter):
            target = OperationDiameter(target, diameter.tool_id)
        replacements = [_feature(storage, diameter, shape, target=target) for shape in shapes]
        for source, replacement in zip(shapes, replacements):
            replacement.automation_id = shape_id(source)
        mapping = dict(zip(shapes, replacements))
        storage.selected = [mapping.get(shape, shape) for shape in storage.selected]
        storage.apertures[target] = {'geometry': replacements}
        action = 'changed'
    else:
        storage.selected = [shape for shape in storage.selected if shape not in shapes]
        action = 'deleted'
    del storage.apertures[diameter]
    bounds = [shape.geo.bounds for shape in shapes]
    response = dict(status='ok', created=[], changed=[], deleted=[], bounds=None, warnings=[])
    response[action] = [shape_id(shape) for shape in shapes]
    if bounds:
        if operation == 'resize_tool':
            bounds.extend(shape.geo.bounds for shape in replacements)
        response['bounds'] = (min(b[0] for b in bounds), min(b[1] for b in bounds),
                              max(b[2] for b in bounds), max(b[3] for b in bounds))
    return response


def select_features(storage, params):
    geo_operations.factor(storage, params, 'kind')
    kind = params['kind']
    if kind not in ('all', 'drill', 'slot'):
        raise ValueError('Expected all, drill or slot feature type.')
    selected = []
    for diameter, tool in storage.apertures.items():
        for shape in tool['geometry']:
            record = native_feature_properties(shape, diameter, 0)
            if kind == 'all' or record['type'] == kind:
                selected.append(shape)
    storage.selected = selected
    bounds = [shape.geo.bounds for shape in selected]
    return dict(status='ok', created=[], changed=[], deleted=[], warnings=[],
                selected=[shape_id(shape) for shape in selected],
                bounds=(min(b[0] for b in bounds), min(b[1] for b in bounds),
                        max(b[2] for b in bounds), max(b[3] for b in bounds)) if bounds else None)


class EditorTarget:
    def __init__(self, editor):
        self.editor = editor
        self.app = editor.app
        self.units = editor.units
        self.selected = list(editor.selected)
        self.initial_selection = list(editor.selected)
        self.apertures = self.tools()
        self.baseline = self.snapshot()

    def snapshot(self):
        return {key: dict(tool, geometry=list(tool['geometry'])) for key, tool in self.apertures.items()}

    def detached(self):
        scratch = copy(self)
        scratch.apertures = self.snapshot()
        scratch.selected = list(self.selected)
        return scratch

    def inspect(self, name, params, factor):
        if name == 'diagnostics':
            if set(params) - {'tolerance'}:
                raise ValueError('Expected only a tolerance.')
            tolerance = _number(params.get('tolerance', 0.001)) / factor
            if tolerance < 0:
                raise ValueError('Expected a non-negative tolerance.')
            if self.kind == 'excellon':
                report = self.editor.diagnose_features(False, tolerance)
                keys = ('empty', 'invalid', 'degenerate', 'duplicate', 'coincident', 'invalid_tools')
            else:
                from appEditors.appGeoEditor import AppGeoEditor

                # The live editor reserves its history for this transaction. Inspect the
                # detached selection without acquiring or changing the live history.
                snapshot = self.detached()
                if not snapshot.selected:
                    raise ValueError('Select geometry before running diagnostics.')
                report = AppGeoEditor.diagnose_selected(snapshot, tolerance)
                keys = ('empty', 'zero_length', 'duplicate', 'invalid', 'open', 'endpoints', 'near_endpoints')
            if report == 'fail':
                raise ValueError('Diagnostics unavailable. Check editor state and selection.')
            result = dict(status='ok', issues={key: len(report[key]) for key in keys})
            if self.kind == 'excellon':
                result.update(drills=report['drills'], slots=report['slots'])
            return result
        if name not in ('get_shapes', 'get_selection') or params:
            return dict(status='error', code='invalid_query', message='Unsupported query for this editor.')
        records = []
        for key, tool in self.apertures.items():
            for shape in tool['geometry']:
                if name == 'get_selection' and shape not in self.editor.selected:
                    continue
                row = dict(id=shape_id(shape), type=shape.geo.geom_type,
                           bounds=[v * factor for v in shape.geo.bounds])
                if self.kind == 'excellon':
                    row['diameter'] = float(key) * factor
                records.append(row)
        return dict(status='ok', shapes=records)


class GeometryTarget(EditorTarget):
    operations = {
        **geo_operations.OPERATIONS,
        **{name: partial(geometry_primitive, operation=name) for name in ('add_circle', 'add_rectangle', 'add_arc')},
        **{name: partial(geometry_path, operation=name)
           for name in ('replace_path', 'edit_vertex', 'insert_vertex', 'delete_vertex')},
        **{name: partial(edit_shape, operation=name) for name in ('scale', 'duplicate', 'array')},
        **{name: partial(geometry_modify, operation=name)
           for name in ('bend', 'buffer', 'simplify', 'explode', 'split_path')},
        **{name: partial(geometry_boolean, operation=name) for name in ('union', 'intersection', 'difference')},
        'join_paths': geometry_join,
        'paint': geometry_paint,
        'invert_selection': geometry_invert_selection,
        **{name: partial(geometry_size_filter, operation=name) for name in ('select_by_size', 'delete_by_size')},
        **{name: partial(geometry_cut, operation=name) for name in ('cut_path', 'subtract_keep')},
        'resize_circles': geometry_resize_circles,
        'erase': geometry_erase,
        'polygonize': geometry_polygonize,
        'stamp_copies': geometry_stamp_copies,
        'add_text': geometry_text,
    }
    kind = 'geometry'
    call_source = 'geo_editor'

    @property
    def source(self):
        return self.editor.fcgeometry

    def tools(self):
        with self.editor.history_access() as accepted:
            if not accepted or self.editor._history_pending is not None or self.editor._history_worker_pending:
                raise ValueError('Geometry editor is busy.')
            if self.editor._loaded_geometry_session != self.editor._history_session:
                raise ValueError('Geometry load incomplete or failed. Reopen the object.')
            return {'geometry': {'geometry': list(self.editor.storage.get_objects())}}

    def reserve(self):
        e = self.editor
        with e.history_access() as accepted:
            if not accepted or e._history_pending is not None or e._history_worker_pending:
                raise ValueError('Geometry editor is busy.')
            preview = e.make_storage()
            preview.replace(inserted=self.apertures['geometry']['geometry'])
            self.original = e.storage
            e.storage = e._automation_pending = preview

    def current(self):
        return self.editor._automation_pending is self.editor.storage

    def _changed_suffix(self, tools):
        # Native replacements append. Include the tail so undo and redo also
        # restore the original order used for recording references.
        current = list(self.editor.storage.get_objects())
        desired = tools['geometry']['geometry']
        start = 0
        for old, new in zip(current, desired):
            if old is not new:
                break
            start += 1
        return current[start:], desired[start:]

    def sync(self):
        e = self.editor
        e.storage.replace(*self._changed_suffix(self.apertures))
        e.selected[:] = self.selected
        e._snap_cache = None

    def restore(self):
        e = self.editor
        e.storage = self.original
        e._automation_pending = None
        e.selected[:] = self.initial_selection
        e._snap_cache = None

    @contextmanager
    def accepting(self):
        # Stage all steps on a separate index. A later failure must not clear
        # earlier undo/redo entries or invalidate the still-reviewable preview.
        e = self.editor
        preview = e.storage
        staged = e.make_storage()
        staged.replace(inserted=self.baseline['geometry']['geometry'])
        undo, redo = list(e._history_undo), list(e._history_redo)
        revision, evicted = e._history_revision, e._history_baseline_evicted
        try:
            self.restore()
            e.storage = staged
            yield
            if getattr(e.active_tool, 'storage', None) is self.original:
                e.active_tool.storage = staged
        except Exception:
            e._history_undo[:], e._history_redo[:] = undo, redo
            e._history_revision, e._history_baseline_evicted = revision, evicted
            e.storage = e._automation_pending = preview
            e.selected[:] = self.selected
            e._snap_cache = None
            e.notify_history()
            raise

    def commit(self, tools, selection):
        e = self.editor
        with e.history_operation(label='Automation') as accepted:
            if not accepted:
                raise ValueError('Geometry editor is busy.')
            e.replace_shapes(*self._changed_suffix(tools))
            e.selected[:] = selection

    def refresh(self):
        self.editor.build_ui_sig.emit()
        self.editor.plot_changes()


class ExcellonTarget(EditorTarget):
    operations = {
        **exc_operations.OPERATIONS,
        **{name: partial(edit_shape, operation=name) for name in (
            'select_shape', 'delete_shape', 'move_shape', 'rotate', 'mirror', 'scale',
            'duplicate', 'array', 'circular_array', 'resize_feature', 'edit_slot')},
        **{name: partial(edit_tool, operation=name) for name in ('delete_tool', 'resize_tool')},
        'select_features': select_features,
    }
    kind = 'excellon'
    call_source = 'exc_editor'

    @property
    def source(self):
        return self.editor.edited_obj

    def tools(self):
        return {key: {'geometry': list(store.get_objects())} for key, store in self.editor.storage_dict.items()}

    def reserve(self):
        e = self.editor
        h = e.history
        if not h.ready() or h.pending is not None or h.depth or h.suspended or h.replaying:
            raise ValueError('Excellon editor is busy.')
        self.state = h.state()
        self.original = e.storage_dict, e.points_edit, e.slot_points_edit
        self.pending = (object(), h.session, h.revision, None)
        h.pending = self.pending
        self.reset_preview()
        h.notify()

    def current(self):
        return self.editor.history.pending is self.pending

    def reset_preview(self):
        e = self.editor
        stores, points, slots = self.original
        e.storage_dict = dict(stores)
        e.points_edit = {key: list(values) for key, values in points.items()}
        e.slot_points_edit = {key: list(values) for key, values in slots.items()}
        e.history.restore_state(self.state)

    def sync(self):
        self._insert(self.apertures)
        self.editor.selected = list(self.selected)

    def _insert(self, tools):
        e = self.editor
        for key in e.storage_dict.keys() - tools.keys():
            del e.storage_dict[key]
            e.points_edit.pop(key, None)
            e.slot_points_edit.pop(key, None)
        e.olddia_newdia = {old: new for old, new in e.olddia_newdia.items() if new in tools}
        e.tool2tooldia = {tool: dia for tool, dia in e.tool2tooldia.items() if dia in tools}
        for key, tool in tools.items():
            desired = tool['geometry']
            store = e.storage_dict.get(key)
            current = list(store.get_objects()) if store is not None else None
            if current != desired:
                # Never mutate a baseline index retained by earlier native undo entries.
                if store is None or store is self.original[0].get(key):
                    store = e.make_storage()
                    e.storage_dict[key] = store
                else:
                    store.replace(removed=current)
                store.replace(inserted=desired)
                drills, slots = [], []
                for shape in desired:
                    record = native_feature_properties(shape, key, 0)
                    if record['type'] == 'drill':
                        drills.append(Point(record['center']))
                    else:
                        start, end = record['endpoints']
                        slots.append(dict(start=Point(start), stop=Point(end)))
                e.points_edit[key], e.slot_points_edit[key] = drills, slots
            if key not in e.olddia_newdia:
                e.olddia_newdia[key] = key
            if key not in e.tool2tooldia.values():
                e.tool2tooldia[max(e.tool2tooldia, default=0) + 1] = key
        e.current_storage = e.storage_dict.get(e.tool2tooldia.get(e.last_tool_selected))
        e._exc_snap_index = None

    def restore(self):
        e = self.editor
        e.storage_dict, e.points_edit, e.slot_points_edit = self.original
        e.history.restore_state(self.state)
        e._exc_snap_index = None
        e.history.pending = None
        e.history.notify()

    @contextmanager
    def accepting(self):
        e = self.editor
        h = e.history
        preview = e.storage_dict, e.points_edit, e.slot_points_edit
        state = h.state()
        undo, redo = list(h.undo_stack), list(h.redo_stack)
        revision, evicted = h.revision, h.baseline_evicted
        try:
            self.reset_preview()
            # Each staged commit needs independent indexes, including removed tools.
            for key, store in list(e.storage_dict.items()):
                e.storage_dict[key] = e.make_storage()
                e.storage_dict[key].replace(inserted=self.baseline[key]['geometry'])
            h.pending = None
            yield
            e.current_storage = e.storage_dict.get(e.tool2tooldia.get(e.last_tool_selected))
            h.notify()
            if getattr(e.active_tool, 'storage', None) is self.original[0]:
                e.active_tool.storage = e.storage_dict
        except Exception:
            h.undo_stack[:], h.redo_stack[:] = undo, redo
            h.revision, h.baseline_evicted = revision, evicted
            e.storage_dict, e.points_edit, e.slot_points_edit = preview
            h.restore_state(state)
            h.pending = self.pending
            h.notify()
            raise

    def commit(self, tools, selection):
        with self.editor.history.operation('Automation') as accepted:
            if not accepted:
                raise ValueError('Excellon editor is busy.')
            self._insert(tools)
            self.editor.selected = list(selection)

    def refresh(self):
        self.editor.history.refresh()
