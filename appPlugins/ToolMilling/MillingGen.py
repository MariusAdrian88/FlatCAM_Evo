"""Explicit-data geometry and tool calculations for Milling."""

import math
from bisect import bisect_left, bisect_right

from shapely import LineString, Point, box


# Diameter tolerance in mm: a bit up to this much larger than the hole still fits.
DIA_TOLERANCE = 0.0001
SLOT_DIA_TOLERANCE_MM = 0.01
# "Almost zero" ring radius in mm used when the bit has the hole's size.
ALMOST_ZERO = 0.0000001
# Paint margins below this collapse: the bit fills the whole feature.
PAINT_MIN_MARGIN = 0.000001
# Measured 104.5 bytes per helical XYZ sample: 2 million points are about 210 MB of path samples, plus the G-code and
# the preview. Ordinary boards (3000 holes) stay below it; extreme input (Advance 0.001 on many holes) is stopped.
EXCELLON_POINT_LIMIT = 2_000_000


def _milling_ring_radius(file_dia, tooldia, decimals, units, allowance=0.0):
    """Apply the established mm fit and rounding rules; return a radius in object units, or None if oversized."""
    mm_per_unit = 25.4 if units.upper() == 'IN' else 1.0
    hole_mm = float('%.*f' % (decimals, float(file_dia) * mm_per_unit))
    cutter_mm = float('%.*f' % (decimals, float(tooldia) * mm_per_unit))
    if cutter_mm > hole_mm + DIA_TOLERANCE:
        return None
    return max(hole_mm / 2 - cutter_mm / 2 + allowance, ALMOST_ZERO) / mm_per_unit


def milling_bit_too_large(file_dia, tooldia, decimals=6, *, units='MM'):
    """True when the milling bit is larger than the feature, beyond the rounding tolerance."""
    return _milling_ring_radius(file_dia, tooldia, decimals, units) is None


def milling_drills_too_small(tool_records, tools, tooldia, decimals=6, *, units='MM'):
    """Return the tools (keys) whose holes are smaller than the milling bit."""
    return [tool for tool in tools
            if tool_records[tool]['drills'] and
            milling_bit_too_large(tool_records[tool]['tooldia'], tooldia, decimals, units=units)]



def milling_drills_geometry(tool_records, tools, tooldia, steps=64, decimals=6, *, units='MM'):
    """Return per-drill milling rings in selected tool order.

    steps: circle steps of the whole circle (Shapely quad_segs = steps // 4), or a function of the radius of the
    milling ring that gives them.
    Holes smaller than the bit (beyond the IN/MM rounding tolerance) are skipped, never an empty ring;
    use milling_drills_too_small() to report them. An equal-size bit gives an almost-zero ring.
    """
    from camlib import circle_quad_segs
    geometry = []
    for tool in tools:
        buffer_value = _milling_ring_radius(tool_records[tool]['tooldia'], tooldia, decimals, units)
        if buffer_value is None:
            continue
        quad_segs = circle_quad_segs(steps(buffer_value) if callable(steps) else steps)
        for drill in tool_records[tool]['drills']:
            geometry.append(drill.buffer(buffer_value, quad_segs).exterior)
    return geometry


def milling_slots_geometry(tool_records, tools, tooldia, decimals, steps_per_circle, line_string=LineString, *, units='MM'):
    """Return slot milling rings with the existing unit-rounding allowance.

    steps_per_circle: circle steps of the whole circle (Shapely quad_segs = steps // 4), or a function of the radius
    of the milling ring that gives them.
    """
    from camlib import circle_quad_segs
    geometry = []
    for tool in tools:
        if not tool_records[tool]['slots']:
            continue
        buffer_value = _milling_ring_radius(tool_records[tool]['tooldia'], tooldia, decimals, units, DIA_TOLERANCE)
        if buffer_value is None:
            continue
        quad_segs = circle_quad_segs(
            steps_per_circle(buffer_value) if callable(steps_per_circle) else steps_per_circle)
        for start, stop in tool_records[tool]['slots']:
            lines_string = line_string([start, stop])
            geometry.append(lines_string.buffer(buffer_value, quad_segs).exterior)
    return geometry


def milling_offset(offset_type, tooldia, custom_offset):
    """Resolve a validated CNC offset; custom input validation stays with the caller."""
    if offset_type == 1:
        return -tooldia / 2
    if offset_type == 2:
        return tooldia / 2
    if offset_type == 3:
        return float(custom_offset)
    return 0.0


def excellon_paint_offset(data, mill_dia=None):
    """Distance of the pocket boundary from the feature edge: the configured offset."""
    if mill_dia is None:
        mill_dia = data['tools_mill_milling_dia']
    offset_type = data['tools_mill_offset_type']
    if offset_type in (0, 1, 2):
        return milling_offset(offset_type, mill_dia, 0.0)
    return milling_offset(offset_type, mill_dia, data['tools_mill_offset_value'])


def excellon_method(data):
    """The cut method of an Excellon milling record: a record without the key is a legacy pocket record."""
    return data['tools_mill_milling_method'] if 'tools_mill_milling_method' in data else 'pocket'


def excellon_circle_steps(options, tool, mill_dia=None, units='MM'):
    """Whole-circle steps of the paths of one Excellon tool, from the radius of the PATH (the compensated radius
    of its features, the same for all of them), not of the cutter. The preflight estimate and the path generation
    both use it, so they agree. Fixed mode gives its Circle Steps for any radius."""
    from camlib import object_circle_steps
    data = tool['data']
    if mill_dia is None:
        mill_dia = data['tools_mill_milling_dia']
    radius = (float(tool['tooldia']) - float(mill_dia)) / 2.0 + excellon_paint_offset(data, mill_dia)
    return object_circle_steps(options, 'geometry', max(radius, ALMOST_ZERO), units)


def excellon_feature_records(tool, mill_dia=None, circle_steps=64):
    """Ordered per-feature records of the features selected by tools_mill_milling_type.

    kind: 'drill' (center) or 'slot' (start, end). feature_dia is the Excellon tool diameter (the slot width)
    and mill_dia the selected milling bit. offset and compensated_radius use the existing offset semantics:
    compensated_radius = (feature_dia - mill_dia) / 2 + offset. circle_steps are the whole-circle steps of the
    perimeter and of the pocket paths. Overlapping features stay separate records, in tool order (drills then
    slots). Returns [] when the margin collapses (PAINT_MIN_MARGIN).
    """
    data = tool['data']
    if mill_dia is None:
        mill_dia = data['tools_mill_milling_dia']
    feature_dia = float(tool['tooldia'])
    offset = excellon_paint_offset(data, mill_dia)
    buffer_radius = feature_dia / 2.0 + offset
    if buffer_radius <= PAINT_MIN_MARGIN:
        return []
    mill_dia = float(mill_dia)
    compensated_radius = (feature_dia - mill_dia) / 2.0 + offset
    common = dict(feature_dia=feature_dia, mill_dia=mill_dia, offset=offset,
                  compensated_radius=compensated_radius, circle_steps=circle_steps)
    mill_type = data['tools_mill_milling_type']
    drill_records = []
    slot_records = []
    if mill_type in ('drills', 'both'):
        drill_records = [dict(common, kind='drill', center=Point(point), start=None, end=None)
                         for point in tool.get('drills', [])]
    if mill_type in ('slots', 'both'):
        slot_records = [dict(common, kind='slot', center=None, start=Point(slot[0]), end=Point(slot[1]))
                        for slot in tool.get('slots', [])]
    if mill_type == 'both':
        return drill_records + slot_records
    return drill_records or slot_records


def _slot_centerline(record):
    """Allow nominal-size cutters on slots rounded down during unit conversion."""
    width = record['feature_dia']
    return (record['kind'] == 'slot' and record['offset'] == 0
            and width - ALMOST_ZERO <= record['mill_dia'] <= width + SLOT_DIA_TOLERANCE_MM
            and record['start'].distance(record['end']) > ALMOST_ZERO)


def excellon_point_estimate(record, data, seg_x, seg_y):
    """Conservative feature size, including a finishing turn and any levelling splits."""
    from camlib import circle_quad_segs

    radius = record['compensated_radius']
    mill = record['mill_dia']
    method = excellon_method(data)
    centerline = _slot_centerline(record)
    if not centerline and (mill >= record['feature_dia'] - ALMOST_ZERO or radius <= ALMOST_ZERO):
        return 0
    length = record['start'].distance(record['end']) if record['kind'] == 'slot' else 0
    if centerline:
        radius = 0.0
        edges = 1
    else:
        edges = 4 * circle_quad_segs(record['circle_steps']) + (2 if length else 0)
    depth = abs(float(data['tools_mill_cutz']))
    turns = passes = 1
    if method == 'helical':
        ratio = depth / float(data['tools_mill_milling_advance'])
        if not math.isfinite(ratio):
            return math.inf
        turns = max(1, math.ceil(ratio)) + 1
    else:
        if data['tools_mill_multidepth']:
            passes = math.ceil(depth / float(data['tools_mill_depthperpass']))
        if method == 'pocket' and not centerline:
            step = mill * (1 - data['tools_mill_milling_overlap'] / 100)
            if step <= ALMOST_ZERO:
                return 0
            turns = math.ceil(radius / step) + 1
            if length:
                turns += 1  # initial centerline traversal
                edges += 4  # shared endpoints of the four capsule pieces
    # Each inserted point consumes at least half a step on one axis. Bound total
    # variation by a full capsule perimeter plus radial growth per turn.
    for step in (seg_x, seg_y):
        if step > 0:
            edges += math.ceil(2 * (2 * length + (2 * math.pi + 1) * radius) / step)
    return (edges * turns + 3) * passes


def _excellon_perimeter_paths(record):
    """Closed compensated perimeter of one feature: a circle ring for a drill, a capsule for a slot."""
    radius = record['compensated_radius']
    if radius <= ALMOST_ZERO:
        return []
    from camlib import circle_quad_segs
    quad_segs = circle_quad_segs(record['circle_steps'])
    if record['kind'] == 'slot':
        geometry = LineString([record['start'], record['end']]).buffer(radius, quad_segs)
    else:
        geometry = record['center'].buffer(radius, quad_segs)
    return [geometry.exterior]


def _excellon_spiral_paths(record, overlap, check_abort):
    """Continuous outward Archimedean spiral of a circular hole, then one finishing perimeter turn.

    S = mill_dia * (1 - overlap) is the radial advance per revolution and R the compensated radius:
    r(theta) = S * theta / (2 * pi) from the center to theta = 2 * pi * R / S (the exact terminal point), then one
    full turn at R in the same direction, sampled at the record's circle resolution. One continuous LineString
    keeps the spiral in one piece downstream (start-coordinate grouping cannot split it); the pocket job's
    keep-direction flag stops the optimizer from entering it at the outer end and reversing it.
    """
    mill_dia = record['mill_dia']
    radius = record['compensated_radius']
    if mill_dia <= ALMOST_ZERO or radius <= ALMOST_ZERO or not math.isfinite(overlap):
        return []
    overlap = min(max(float(overlap), 0.0), 1.0)
    advance = mill_dia * (1.0 - overlap)
    if advance <= ALMOST_ZERO:
        return []
    from camlib import circle_quad_segs
    segments = 4 * circle_quad_segs(record['circle_steps'])
    step = 2.0 * math.pi / segments
    theta_end = 2.0 * math.pi * radius / advance
    center_x, center_y = record['center'].x, record['center'].y

    def point(r, theta):
        # theta grows clockwise, the direction of the contour and helical cuts
        return (center_x + r * math.cos(theta), center_y - r * math.sin(theta))

    coords = [(center_x, center_y)]
    grid_steps = int(math.floor(theta_end / step + 1e-9))
    last_sample = grid_steps if grid_steps * step < theta_end - 1e-9 else grid_steps - 1
    for k in range(1, last_sample + 1):
        if check_abort and k % 1024 == 0:
            check_abort()
        theta = k * step
        coords.append(point(advance * theta / (2.0 * math.pi), theta))
    # the exact terminal point instead of overshooting and clipping
    terminal = point(radius, math.fmod(theta_end, 2.0 * math.pi))
    coords.append(terminal)
    # one complete perimeter turn from the terminal point, its vertices on the circle grid of the pocket polygon
    for k in range(grid_steps + 1, grid_steps + segments + 1):
        coords.append(point(radius, (k % segments) * step))
    coords.append(terminal)
    scale = max(1.0, radius, abs(center_x), abs(center_y))
    tolerance = 1e-12 * scale
    clean = [coords[0]]
    for coordinate in coords[1:]:
        if math.hypot(coordinate[0] - clean[-1][0], coordinate[1] - clean[-1][1]) > tolerance:
            clean.append(coordinate)
    # the path ends on the exact terminal point: no near-duplicate left by the circle grid
    if math.hypot(terminal[0] - clean[-1][0], terminal[1] - clean[-1][1]) <= tolerance:
        clean[-1] = terminal
    else:
        clean.append(terminal)
    return [LineString(clean)]


def _excellon_slot_paths(record, overlap, check_abort):
    """Continuous outward capsule spiral of a slot, then one finishing capsule perimeter.

    S = mill_dia * (1 - overlap) is the radial advance from the slot centerline per full capsule traversal and R
    the compensated radius. The capsule level sets around the centerline are parameterized in local coordinates
    (x from the start to the end of the centerline, y to its left) in four pieces: both straight sides and both
    end semicircles, sampled on the record's circle resolution on the arcs; the traversal is clockwise (y of the
    local frame is mirrored to the right of the centerline when the points are made). First one full capsule traversal at
    radius 0 runs the whole centerline (start -> end -> start), so the centerline is covered before any outward
    expansion, even when R is smaller than a quarter stepover; the path then expands monotonically to R, and makes
    one complete capsule traversal at R. A zero-length slot is a circular hole and reuses the circular spiral. One
    continuous LineString keeps the path in one piece downstream (start-coordinate grouping cannot split it); the
    pocket job's keep-direction flag stops the optimizer from entering it at the outer end and reversing it.
    """
    start_x, start_y = record['start'].x, record['start'].y
    end_x, end_y = record['end'].x, record['end'].y
    length = math.hypot(end_x - start_x, end_y - start_y)
    if not math.isfinite(length) or length <= ALMOST_ZERO:
        return _excellon_spiral_paths(dict(record, kind='drill', center=record['start'], start=None, end=None),
                                      overlap, check_abort)
    mill_dia = record['mill_dia']
    radius = record['compensated_radius']
    if mill_dia <= ALMOST_ZERO or radius <= ALMOST_ZERO or not math.isfinite(overlap):
        return []
    overlap = min(max(float(overlap), 0.0), 1.0)
    advance = mill_dia * (1.0 - overlap)
    if advance <= ALMOST_ZERO:
        return []
    from camlib import circle_quad_segs
    segments = 4 * circle_quad_segs(record['circle_steps'])
    arc_steps = segments // 2
    half_pi = math.pi / 2.0
    turn = 2.0 * math.pi
    grid_step = half_pi / arc_steps
    axis_x, axis_y = (end_x - start_x) / length, (end_y - start_y) / length
    normal_x, normal_y = -axis_y, axis_x

    def capsule_local(u, r):
        piece_number = int(math.floor(u / half_pi))
        piece = piece_number % 4
        t = (u - piece_number * half_pi) / half_pi
        if piece == 0:
            return length * t, -r
        if piece == 1:
            phi = -half_pi + t * math.pi
            return length + r * math.cos(phi), r * math.sin(phi)
        if piece == 2:
            return length * (1.0 - t), r
        phi = half_pi + t * math.pi
        return r * math.cos(phi), r * math.sin(phi)

    def to_world(local):
        # the local y points to the right of the centerline: the traversal is clockwise, as contour and helical
        return (start_x + local[0] * axis_x - local[1] * normal_x,
                start_y + local[0] * axis_y - local[1] * normal_y)

    # the first traversal is at radius 0 (the centerline itself); the expansion to R follows
    u_end = turn + turn * radius / advance
    local_coords = []
    index = 0
    while index * half_pi < u_end - 1e-12:
        if check_abort:
            check_abort()
        u0 = index * half_pi
        u1 = min(u0 + half_pi, u_end)
        if index % 4 in (0, 2):
            samples = (u0, u1)
        else:
            samples = []
            step = 0
            while u0 + step * grid_step < u1 - 1e-12:
                samples.append(u0 + step * grid_step)
                step += 1
            samples.append(u1)
        for u in samples:
            local_coords.append(capsule_local(u, advance * max(u - turn, 0.0) / turn))
        index += 1
    terminal = to_world(capsule_local(u_end, radius))
    # one complete perimeter traversal at R from the terminal point, its vertices on the capsule grid
    grid = [0.0, half_pi]
    grid.extend(half_pi + step * grid_step for step in range(1, arc_steps))
    grid.extend((2.0 * half_pi, 3.0 * half_pi))
    grid.extend(3.0 * half_pi + step * grid_step for step in range(1, arc_steps))
    phase = u_end - math.floor(u_end / turn + 1e-12) * turn
    phase = max(phase, 0.0)
    first = next((position for position, u in enumerate(grid) if u > phase + 1e-12), 0)
    for u in grid[first:] + grid[:first]:
        local_coords.append(capsule_local(u, radius))
    coords = [to_world(local) for local in local_coords]
    coords.append(terminal)
    scale = max(1.0, radius, length, abs(start_x), abs(start_y), abs(end_x), abs(end_y))
    tolerance = 1e-12 * scale
    clean = [coords[0]]
    for coordinate in coords[1:]:
        if math.hypot(coordinate[0] - clean[-1][0], coordinate[1] - clean[-1][1]) > tolerance:
            clean.append(coordinate)
    # the path ends on the exact terminal point: no near-duplicate left by the capsule grid
    if math.hypot(terminal[0] - clean[-1][0], terminal[1] - clean[-1][1]) <= tolerance:
        clean[-1] = terminal
    else:
        clean.append(terminal)
    return [LineString(clean)]


def mill_feature_paths(record, method, *, overlap=0.0, check_abort=None):
    """Dispatch one feature to the selected cut method.

    contour: the closed compensated perimeter; helical: the same ordered perimeter, tagged with 'helical': True
    for the variable-Z generation; pocket: the continuous spiral of a circular hole, or the continuous capsule
    spiral of a slot (a zero-length slot reuses the circular spiral).
    Returns {'method', 'kind', 'helical', 'paths'}: the flat list of the Shapely paths of the feature.
    """
    if method not in ('contour', 'helical', 'pocket'):
        raise ValueError("Unknown milling method '%s'" % str(method))
    if _slot_centerline(record):
        paths = [LineString([record['start'], record['end']])]
    elif record['mill_dia'] >= record['feature_dia'] - ALMOST_ZERO:
        paths = []
    elif method in ('contour', 'helical'):
        paths = _excellon_perimeter_paths(record)
    else:
        if record['kind'] == 'drill':
            paths = _excellon_spiral_paths(record, overlap, check_abort)
        else:
            paths = _excellon_slot_paths(record, overlap, check_abort)
    return {'method': method, 'kind': record['kind'], 'helical': method == 'helical',
            'paths': [g for g in paths if g and not g.is_empty]}


def helical_feature_path(paths, cut_z, advance, check_abort=None):
    """Convert one helical mill_feature_paths result's paths to surface-to-finish XYZ tuples."""
    if len(paths) != 1 or not math.isfinite(cut_z) or not math.isfinite(advance) or cut_z >= 0 or advance <= 0:
        return []
    perimeter, = paths
    if perimeter.is_empty:
        return []

    vertices = [perimeter.coords[0]]
    distances = [0.0]
    for point in perimeter.coords[1:]:
        distance = distances[-1] + math.dist(vertices[-1], point)
        if not math.isfinite(distance):
            return []
        if distance > distances[-1]:
            vertices.append(point)
            distances.append(distance)
    length = distances[-1]
    if not length:
        return []

    # Even a shallow cut descends over one complete orbit or slot traversal. Snap decimal whole turns
    # (e.g. 0.3 / 0.1) to avoid a microscopic extra segment at the seam.
    advance = min(advance, -cut_z)
    turns = -cut_z / advance
    if not math.isfinite(turns):
        return []
    if abs(turns - round(turns)) <= math.ulp(turns):
        turns = round(turns)
    last_turn = math.ceil(turns) - 1
    path = [(*vertices[0], 0.0)]
    if not perimeter.is_closed:
        # A collapsed slot advances once per traversal. Spread the last partial
        # drop over the whole line, then traverse it once more at full depth.
        for turn in range(last_turn + 2):
            start_z = path[-1][2]
            end_z = cut_z if turn >= last_turn else -advance * (turn + 1)
            reverse = turn % 2
            indices = range(len(vertices) - 2, -1, -1) if reverse else range(1, len(vertices))
            for i in indices:
                if check_abort and len(path) % 1024 == 0:
                    check_abort()
                distance = length - distances[i] if reverse else distances[i]
                z = end_z if distance == length else start_z + (end_z - start_z) * (distance / length)
                path.append((*vertices[i], z))
        return path

    terminal_distance = (turns - last_turn) * length
    # A split at a perimeter vertex must not become a microscopic segment from the unit rounding of the distances.
    snap = length * 1e-12
    for turn in range(last_turn + 1):
        for i in range(1, len(vertices)):
            if check_abort and len(path) % 1024 == 0:
                check_abort()
            if turn == last_turn and distances[i] >= terminal_distance - snap:
                # Split the segment and rotate the finishing ring to start at that split.
                terminal = vertices[i]
                if distances[i] > terminal_distance + snap:
                    fraction = (terminal_distance - distances[i - 1]) / (distances[i] - distances[i - 1])
                    terminal = tuple(a + fraction * (b - a) for a, b in zip(vertices[i - 1], vertices[i]))
                path.append((*terminal, cut_z))
                if terminal != vertices[i]:
                    path.append((*vertices[i], cut_z))
                path.extend((*point, cut_z) for point in vertices[i + 1:] + vertices[1:i])
                path.append((*terminal, cut_z))
                return path
            z = max(cut_z, -advance * (turn + distances[i] / length))
            path.append((*vertices[i], z))
    raise AssertionError('the helical terminal split must occur within the perimeter')


class RampPointLimitError(ValueError):
    """The ramp cannot fit within the requested point limit."""


def ramp_feature_path(paths, cut_z, depthperpass, angle, check_abort=None, *, point_limit=None):
    """Return surface-to-finish XYZ tuples. An explicit limit reports overflow via RampPointLimitError."""
    if (len(paths) != 1 or not math.isfinite(cut_z) or not math.isfinite(depthperpass)
            or not math.isfinite(angle) or cut_z >= 0 or depthperpass <= 0 or not 0 < angle < 90):
        return []
    perimeter, = paths
    if perimeter.is_empty:
        return []

    vertices = [perimeter.coords[0]]
    distances = [0.0]
    for point in perimeter.coords[1:]:
        distance = distances[-1] + math.dist(vertices[-1], point)
        if not math.isfinite(distance):
            return []
        if distance > distances[-1]:
            vertices.append(point)
            distances.append(distance)
    length = distances[-1]
    if not length:
        return []

    tangent = math.tan(math.radians(angle))
    if not math.isfinite(tangent) or tangent <= 0:
        return []
    total_depth = -cut_z
    try:
        ratio = total_depth / depthperpass
        total_ramp = total_depth / tangent
        laps = total_ramp / length
    except OverflowError:
        return []
    if not math.isfinite(ratio) or not math.isfinite(total_ramp) or not math.isfinite(laps):
        return []
    if abs(ratio - round(ratio)) <= math.ulp(ratio):
        ratio = round(ratio)
    steps = max(1, math.ceil(ratio))

    closed = perimeter.is_closed
    segments = len(vertices) - 1
    lower_edge = segments if closed else 1
    ramp_laps = max(0, math.floor(laps) - (steps - 1))
    # Each layer finishes with at least one full traversal.
    lower_points = 1 + max(steps, ramp_laps * lower_edge) + steps * segments
    limit = EXCELLON_POINT_LIMIT if point_limit is None else min(point_limit, EXCELLON_POINT_LIMIT)

    def exceeds_limit(count):
        if count <= limit:
            return False
        if point_limit is not None:
            raise RampPointLimitError(limit)
        return True

    if exceeds_limit(lower_points):
        return []
    if check_abort:
        check_abort()

    path = [(*vertices[0], 0.0)]
    count = len(vertices)
    snap = length * 1e-12
    u = 0.0
    direction = 1

    def append(point):
        if exceeds_limit(len(path) + 1):
            return False
        if check_abort and len(path) % 1024 == 0:
            check_abort()
        path.append(point)
        return True

    def advance(distance, end_z):
        nonlocal u, direction
        start_x, start_y, start_z = path[-1]
        start_u, start_direction = u, direction
        period = length if closed else 2.0 * length
        whole_laps = round(distance / period)
        whole_period = whole_laps > 0 and abs(distance - whole_laps * period) <= snap
        remaining = distance
        traveled = 0.0
        while True:
            if closed:
                if u >= length:
                    u = 0.0
            elif direction > 0:
                if u >= length:
                    u = length
                    direction = -1
            elif u <= 0.0:
                u = 0.0
                direction = 1
            if direction > 0:
                idx = bisect_right(distances, u) - 1
                if idx < 0:
                    idx = 0
                elif idx > count - 2:
                    idx = count - 2
                available = distances[idx + 1] - u
                next_u = distances[idx + 1]
            else:
                idx = bisect_left(distances, u) - 1
                if idx < 0:
                    idx = 0
                elif idx > count - 2:
                    idx = count - 2
                available = u - distances[idx]
                next_u = distances[idx]
            if available <= 0:
                return False
            if remaining <= available + snap:
                target_u = next_u if remaining >= available else u + direction * remaining
                fraction = (target_u - distances[idx]) / (distances[idx + 1] - distances[idx])
                x = vertices[idx][0] + fraction * (vertices[idx + 1][0] - vertices[idx][0])
                y = vertices[idx][1] + fraction * (vertices[idx + 1][1] - vertices[idx][1])
                if whole_period:
                    x, y = start_x, start_y
                    target_u = start_u
                    direction = start_direction
                if not (math.isfinite(x) and math.isfinite(y)):
                    return False
                if (x, y) == (path[-1][0], path[-1][1]):
                    return end_z == path[-1][2]
                u = target_u
                return append((x, y, end_z))
            next_index = idx + 1 if direction > 0 else idx
            x, y = vertices[next_index]
            traveled += available
            remaining -= available
            z = start_z + (end_z - start_z) * (traveled / distance)
            if not math.isfinite(z):
                return False
            if (x, y) != (path[-1][0], path[-1][1]):
                if not append((x, y, z)):
                    return False
            u = next_u
            if remaining <= 0:
                return True

    for step in range(steps):
        target_z = cut_z if step == steps - 1 else max(cut_z, -depthperpass * (step + 1))
        start_z = path[-1][2]
        if target_z >= start_z:
            continue
        drop = start_z - target_z
        try:
            ramp_distance = drop / tangent
        except OverflowError:
            return []
        if not math.isfinite(ramp_distance) or ramp_distance <= 0:
            return []
        if not advance(ramp_distance, target_z):
            return []
        if closed:
            if not advance(length, target_z):
                return []
            continue

        # Finish via the nearer end along the contour, then cut the entire span.
        if u <= length - u:
            to_end = range(bisect_left(distances, u) - 1, -1, -1)
            across = range(1, count)
        else:
            to_end = range(bisect_right(distances, u), count)
            across = range(count - 2, -1, -1)
        for indices in (to_end, across):
            for idx in indices:
                if vertices[idx] != path[-1][:2] and not append((*vertices[idx], target_z)):
                    return []
        u = distances[across[-1]]
        direction = 1 if u == 0.0 else -1
    if path[-1][2] != cut_z:
        return []
    return path


def extend_finish_overlap(points, geo, cut_z, extra_length, check_abort=None):
    """Continue a closed helix or ramp along at most one final-depth lap."""
    if check_abort:
        check_abort()
    if (not points or len(points) > EXCELLON_POINT_LIMIT or geo.is_empty
            or not math.isfinite(cut_z) or cut_z >= 0
            or not math.isfinite(extra_length) or extra_length < 0):
        return []
    length = geo.length
    if not math.isfinite(length) or length <= 0:
        return []

    start = 0
    for i, point in enumerate(points):
        if check_abort and i and i % 1024 == 0:
            check_abort()
        if len(point) != 3 or not all(map(math.isfinite, point)):
            return []
        if point[2] != cut_z:
            start = i + 1
    if start >= len(points) - 1:
        return []
    result = list(points)
    if not geo.is_closed:
        return result
    # Ramp interpolation can round the two copies of the seam differently.
    if math.dist(points[start], points[-1]) > length * 1e-12:
        return []

    remaining = extra_length
    for i in range(start + 1, len(points)):
        if check_abort and i % 1024 == 0:
            check_abort()
        previous = result[-1]
        end = points[i]
        distance = math.dist(previous, end)
        if not distance:
            continue
        if not math.isfinite(distance) or len(result) >= EXCELLON_POINT_LIMIT:
            return []
        if 0 < remaining < distance:
            fraction = remaining / distance
            x = previous[0] + fraction * (end[0] - previous[0])
            y = previous[1] + fraction * (end[1] - previous[1])
            result.append((x, y, cut_z))
            break
        result.append(end)
        remaining -= distance
        if remaining <= 0:
            break
    return result


def polishing_area(bounds, margin, make_box=box):
    return make_box(bounds['xmin']-margin, bounds['ymin']-margin,
                    bounds['xmax']+margin, bounds['ymax']+margin)


def polishing_geometry(bbox, tooldia, circle_steps, overlap, paint_method,
                       clear_polygon_shrink, clear_polygon_seed, clear_polygon_lines):
    """Return polishing paths, or None when the selected method can't paint the area."""
    c_poly = None
    if paint_method == 0:
        c_poly = clear_polygon_shrink(
            bbox, tooldia=tooldia, steps_per_circle=circle_steps,
            overlap=overlap, contour=True, connect=True, prog_plot=False)
    elif paint_method == 1:
        c_poly = clear_polygon_seed(
            bbox, tooldia=tooldia, steps_per_circle=circle_steps,
            overlap=overlap, contour=True, connect=True, prog_plot=False)
    elif paint_method == 2:
        c_poly = clear_polygon_lines(
            bbox, tooldia=tooldia, steps_per_circle=circle_steps,
            overlap=overlap, contour=True, connect=True, prog_plot=False)
    if not c_poly or not c_poly.objects:
        return
    return [g for g in c_poly.get_objects() if g and not g.is_empty]


def xy_pair(value):
    """(x, y) of a position given as 'x, y', '(x, y)' or a pair; None when it is none of these."""
    try:
        if isinstance(value, str):
            value = value.strip('()[] ').split(',')
        x, y = value
        return float(x), float(y)
    except (TypeError, ValueError):
        return None


def parsed_end_point(parsed):
    """The last point of the parsed G-code of a tool (the list of {'geom', 'kind'}), None when there is none."""
    try:
        x, y = parsed[-1]['geom'].coords[-1][:2]
        return x, y
    except (TypeError, IndexError, KeyError, AttributeError, ValueError):
        return None
