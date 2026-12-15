"""Shared curved teardrop profiles."""

import math

from shapely.geometry import Polygon

_HANDLE_MIN = 0.1
_HANDLE_MAX = 0.95
_SAMPLES = 64
_TANGENT_LIMIT = math.sin(0.75)


def _curvature(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 50.0
    if not math.isfinite(number):
        return 50.0
    return min(100.0, max(1.0, number))


def curved_side(start, corner, end, curvature=50):
    """Sample a cubic tangent to both legs at start and end."""
    start = (float(start[0]), float(start[1]))
    corner = (float(corner[0]), float(corner[1]))
    end = (float(end[0]), float(end[1]))
    handle = _HANDLE_MIN + (_HANDLE_MAX - _HANDLE_MIN) * (_curvature(curvature) - 1.0) / 99.0
    first = (start[0] + handle * (corner[0] - start[0]),
             start[1] + handle * (corner[1] - start[1]))
    second = (end[0] + handle * (corner[0] - end[0]),
              end[1] + handle * (corner[1] - end[1]))
    points = [start]
    for step in range(1, _SAMPLES):
        t = 0.5 - 0.5 * math.cos(math.pi * step / _SAMPLES)
        rest = 1.0 - t
        a = rest ** 3
        b = 3 * rest * rest * t
        c = 3 * rest * t * t
        d = t ** 3
        points.append((a * start[0] + b * first[0] + c * second[0] + d * end[0],
                       a * start[1] + b * first[1] + c * second[1] + d * end[1]))
    points.append(end)
    return points


def _boundary_lines(geometry):
    if geometry is None or geometry.is_empty:
        return
    if geometry.geom_type in ('LineString', 'LinearRing'):
        yield geometry
    elif hasattr(geometry, 'geoms'):
        for part in geometry.geoms:
            yield from _boundary_lines(part)


def _point_segment_distance(px, py, ax, ay, bx, by):
    vx, vy = bx - ax, by - ay
    length = vx * vx + vy * vy
    if length <= 0.0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / length))
    return math.hypot(px - ax - t * vx, py - ay - t * vy)


def _circular_tangent(pad, px, py):
    """True radial tangent for a known circular flash with an intact edge."""
    if getattr(pad, 'geom_type', None) != 'Polygon':
        return None
    minx, miny, maxx, maxy = pad.bounds
    width, height = maxx - minx, maxy - miny
    size = max(width, height)
    if size <= 1e-12 or abs(width - height) > 0.02 * size:
        return None
    cx, cy = (minx + maxx) / 2.0, (miny + maxy) / 2.0
    dx, dy = px - cx, py - cy
    radius = math.hypot(dx, dy)
    if radius <= 1e-12:
        return None
    nominal = (width + height) / 4.0
    if abs(radius - nominal) > 0.02 * nominal:
        return None
    return -dy / radius, dx / radius


def _edge_tangent(pad, point, circular=False):
    """Direction of the actual pad edge nearest to point, or None if ambiguous."""
    boundary = pad.boundary
    if boundary.is_empty:
        return None
    px, py = float(point[0]), float(point[1])
    if circular:
        tangent = _circular_tangent(pad, px, py)
        if tangent is not None:
            return tangent
    segments = []
    for line in _boundary_lines(boundary):
        coords = list(line.coords)
        for first, second in zip(coords, coords[1:]):
            vx, vy = second[0] - first[0], second[1] - first[1]
            size = math.hypot(vx, vy)
            if size <= 1e-12:
                continue
            distance = _point_segment_distance(px, py, first[0], first[1], second[0], second[1])
            segments.append((distance, vx / size, vy / size))
    if not segments:
        return None
    nearest = min(segment[0] for segment in segments)
    span = max(pad.bounds[2] - pad.bounds[0], pad.bounds[3] - pad.bounds[1])
    tolerance = max(1e-12, span * 1e-12)
    reference = None
    total_x = total_y = 0.0
    for distance, dx, dy in segments:
        if distance > nearest + tolerance:
            continue
        if reference is None:
            reference = (dx, dy)
        if dx * reference[0] + dy * reference[1] < 0:
            dx, dy = -dx, -dy
        if abs(reference[0] * dy - reference[1] * dx) > _TANGENT_LIMIT:
            return None
        total_x += dx
        total_y += dy
    size = math.hypot(total_x, total_y)
    if size <= 1e-12:
        return None
    return total_x / size, total_y / size


def _fallback_corner(base, tip, nx, ny):
    bx, by = float(base[0]), float(base[1])
    offset = (float(tip[0]) - bx) * nx + (float(tip[1]) - by) * ny
    return bx + offset * nx, by + offset * ny


def _side_corner(pad, base, tip, ux, uy, nx, ny, circular=False):
    """Intersect the pad edge tangent at base with the tip tangent along axis."""
    bx, by = float(base[0]), float(base[1])
    tx, ty = float(tip[0]), float(tip[1])
    ahead = (tx - bx) * ux + (ty - by) * uy
    if ahead <= 1e-12:
        return None
    fallback = _fallback_corner(base, tip, nx, ny)
    tangent = _edge_tangent(pad, (bx, by), circular)
    if tangent is None:
        return fallback
    vx, vy = tangent
    denominator = vx * uy - vy * ux
    if abs(denominator) <= 1e-9:
        return fallback
    distance = ((tx - bx) * uy - (ty - by) * ux) / denominator
    corner = (bx + distance * vx, by + distance * vy)
    axial = (corner[0] - bx) * ux + (corner[1] - by) * uy
    tolerance = 1e-9 * max(1.0, ahead)
    if axial < -tolerance or axial > ahead + tolerance:
        return fallback
    return corner


def _profile(base_left, base_right, tip_left, tip_right, left_corner, right_corner, curvature):
    left = curved_side(base_left, left_corner, tip_left, curvature)
    right = curved_side(base_right, right_corner, tip_right, curvature)
    points = [(float(base_left[0]), float(base_left[1])),
              (float(base_right[0]), float(base_right[1]))]
    points.extend(right[1:])
    points.extend(reversed(left))
    if points[-1] == points[0]:
        points.pop()
    clean = []
    for point in points:
        if not clean or point != clean[-1]:
            clean.append(point)
    if len(clean) > 1 and clean[-1] == clean[0]:
        clean.pop()
    if len(clean) < 3:
        return None
    shape = Polygon(clean)
    if shape.is_empty or not shape.is_valid or shape.area <= 0:
        return None
    return shape


def pad_profile(pad, base_left, base_right, tip_left, tip_right, axis, curvature=50, circular=False):
    """Build a curved taper between pad-boundary base points and tip points."""
    if pad is None or pad.is_empty or not hasattr(pad, 'boundary'):
        return None
    ux, uy = float(axis[0]), float(axis[1])
    size = math.hypot(ux, uy)
    if not math.isfinite(size) or size <= 1e-12:
        return None
    ux, uy = ux / size, uy / size
    nx, ny = -uy, ux
    left_corner = _side_corner(pad, base_left, tip_left, ux, uy, nx, ny, circular)
    right_corner = _side_corner(pad, base_right, tip_right, ux, uy, nx, ny, circular)
    if left_corner is None or right_corner is None:
        return None
    shape = _profile(base_left, base_right, tip_left, tip_right,
                     left_corner, right_corner, curvature)
    if shape is not None:
        return shape
    shape = _profile(base_left, base_right, tip_left, tip_right,
                     _fallback_corner(base_left, tip_left, nx, ny),
                     _fallback_corner(base_right, tip_right, nx, ny), curvature)
    if shape is None or shape.is_empty or not shape.is_valid or shape.area <= 0:
        return None
    return shape
