"""Pure geometry detection of pad-to-track teardrops."""

import math

from shapely.geometry import LineString, Point, Polygon
from shapely.strtree import STRtree

from .TeardropsCurves import pad_profile
from .TeardropsDetection import Candidate


def _lines(geometry):
    if isinstance(geometry, LineString):
        if not geometry.is_empty and len(geometry.coords) >= 2 and geometry.length > 0:
            yield geometry
    elif hasattr(geometry, 'geoms'):
        for part in geometry.geoms:
            yield from _lines(part)


def _taper(pad, run, width, length, chord, curved=False, curvature=50, circular=False):
    """Build a straight or curved taper from the actual boundary, not a nominal radius."""
    coords = list(run.coords)
    start = Point(coords[0])
    dx, dy = coords[1][0] - start.x, coords[1][1] - start.y
    distance = math.hypot(dx, dy)
    if distance == 0:
        return None
    dx, dy = dx / distance, dy / distance
    straight = distance
    for previous, current in zip(coords[1:], coords[2:]):
        vx, vy = current[0] - previous[0], current[1] - previous[1]
        if abs(vx * dy - vy * dx) > 1e-8 * max(math.hypot(vx, vy), width):
            break
        if vx * dx + vy * dy <= 0:
            break
        straight += math.hypot(vx, vy)
    if straight < length or chord <= width:
        return None
    half = chord / 2
    span = math.hypot(pad.bounds[2] - pad.bounds[0], pad.bounds[3] - pad.bounds[1])

    def base(depth):
        x, y = start.x - dx * depth, start.y - dy * depth
        return [(x - dy * half, y + dx * half), (x + dy * half, y - dx * half)]

    # Find the nearest inward section which fits on the real landing. This
    # handles rectangular and rotated pads as well as circular flashes.
    depth = None
    for step in range(1, 129):
        trial = span * step / 128
        if pad.covers(LineString(base(trial))):
            low, high = span * (step - 1) / 128, trial
            for _ in range(32):
                middle = (low + high) / 2
                if pad.covers(LineString(base(middle))):
                    high = middle
                else:
                    low = middle
            depth = high
            break
    if depth is None:
        return None
    if curved:
        base_left, base_right = base(depth)
        x, y = start.x + dx * length, start.y + dy * length
        tip_left = (x - dy * width / 2, y + dx * width / 2)
        tip_right = (x + dy * width / 2, y - dx * width / 2)
        shape = pad_profile(pad, base_left, base_right, tip_left, tip_right,
                            (dx, dy), curvature, circular)
        if shape is None or shape.is_empty or not shape.is_valid or shape.area <= 0:
            return None
        return shape
    x, y = start.x + dx * length, start.y + dy * length
    shape = Polygon(base(depth) + [(x + dy * width / 2, y - dx * width / 2),
                                  (x - dy * width / 2, y + dx * width / 2)])
    if shape.is_empty or not shape.is_valid or shape.area <= 0:
        return None
    return shape


def pad_candidates(features, drills, settings):
    """Yield via/SMD candidates, retaining only the intended copper owners."""
    features = list(features)
    pads = [feature for feature in features if feature.kind == 'pad'
            and isinstance(feature.follow, Point) and not feature.solid.is_empty]
    tracks = [feature for feature in features if feature.kind == 'track'
              and isinstance(feature.follow, LineString) and feature.width > 0
              and not feature.follow.is_empty]
    if not pads or not tracks:
        return
    track_tree = STRtree([track.follow for track in tracks])
    drill_points = list(drills) if drills is not None else []
    drill_tree = STRtree(drill_points) if drill_points else None
    seen = set()
    curved = bool(settings.get('curved', False))
    curvature = settings.get('curvature', 50)
    for pad in pads:
        if drills is None:
            fallback = settings.get('fallback', 'auto')
            kind = ('via' if pad.circular else 'smd') if fallback == 'auto' else fallback
        else:
            drilled = drill_tree is not None and any(
                pad.solid.covers(drill_points[int(index)]) for index in drill_tree.query(pad.solid))
            kind = 'via' if drilled else 'smd'
        if kind not in ('via', 'smd') or not settings.get(kind, True):
            continue
        for track_index in track_tree.query(pad.solid):
            track = tracks[int(track_index)]
            inside = track.follow.intersection(pad.solid)
            if inside.length <= 1e-10:
                continue
            scale = min(pad.solid.bounds[2] - pad.solid.bounds[0],
                        pad.solid.bounds[3] - pad.solid.bounds[1]) if kind == 'via' else track.width
            length = scale * float(settings.get(kind + '_length', 30 if kind == 'via' else 100)) / 100
            chord = scale * float(settings.get(kind + '_width', 70 if kind == 'via' else 200)) / 100
            if not math.isfinite(length) or not math.isfinite(chord) or length <= 0:
                continue
            for outside in _lines(track.follow.difference(pad.solid)):
                for reverse in (False, True):
                    coords = list(outside.coords)
                    if reverse:
                        coords.reverse()
                    start = Point(coords[0])
                    if pad.solid.boundary.distance(start) > 1e-9:
                        continue
                    shape = _taper(pad.solid, LineString(coords), track.width, length, chord,
                                   curved, curvature, pad.circular)
                    if shape is None:
                        continue
                    token = (pad.key, shape.normalize().wkb)
                    if token in seen:
                        continue
                    seen.add(token)
                    yield Candidate(kind, pad.solid, frozenset((pad.key, track.key)), shape)
