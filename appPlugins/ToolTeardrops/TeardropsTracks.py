"""Pure geometry detection of track transitions and copper junctions."""

import math

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union
from shapely.strtree import STRtree

from .TeardropsCurves import curved_side
from .TeardropsDetection import Candidate


def _setting(settings, name, default):
    if isinstance(settings, dict):
        return settings.get(name, default)
    return getattr(settings, name, default)


def track_candidates(features, settings):
    """Yield local flares for connected track width changes and T/cross nodes."""
    features = list(features)
    tracks = [f for f in features if f.kind == 'track'
              and isinstance(f.follow, LineString) and f.width > 0]
    segments = []
    records = []
    for feature in tracks:
        coords = list(feature.follow.coords)
        for start, end in zip(coords, coords[1:]):
            segment = LineString([start, end])
            if segment.length:
                segments.append(segment)
                records.append(feature)
    if not segments:
        return
    tree = STRtree(segments)
    # Shapely 1 returns geometries, while Shapely 2 returns integer indices.
    indices = {id(segment): i for i, segment in enumerate(segments)}
    nodes = {}
    for i, segment in enumerate(segments):
        for match in tree.query(segment):
            j = indices[id(match)] if hasattr(match, 'geom_type') else int(match)
            if j <= i:
                continue
            intersection = segment.intersection(segments[j])
            if intersection.geom_type != 'Point':
                continue
            key = (round(intersection.x, 9), round(intersection.y, 9))
            node = nodes.setdefault(key, [intersection, set()])
            node[1].update((i, j))

    curved = bool(_setting(settings, 'curved', False))
    curvature = _setting(settings, 'curvature', 50)
    pads = [f.solid for f in features if f.kind == 'pad' and f.solid is not None]
    for point, members in nodes.values():
        if any(pad.covers(point) for pad in pads):
            continue
        rays = []
        owners = set()
        copper = []
        for index in sorted(members):
            feature = records[index]
            owners.add(feature.key)
            copper.append(feature.solid)
            for endpoint in segments[index].coords:
                dx, dy = endpoint[0] - point.x, endpoint[1] - point.y
                distance = math.hypot(dx, dy)
                if distance <= 1e-9:
                    continue
                direction = (dx / distance, dy / distance)
                existing = next((r for r in rays if
                                 r[0][0] * direction[0] + r[0][1] * direction[1]
                                 > 1 - 1e-9), None)
                if existing is None:
                    rays.append([direction, feature.width, distance])
                else:
                    existing[1] = max(existing[1], feature.width)
                    existing[2] = max(existing[2], distance)
        if len(rays) < 2:
            continue
        width = max(r[1] for r in rays)
        anchor = unary_union([s for s in copper if s is not None]).intersection(
            point.buffer(width))
        if anchor.is_empty:
            continue

        if len(rays) == 2 and _setting(settings, 'tracks', False):
            first, second = rays
            dot = sum(a * b for a, b in zip(first[0], second[0]))
            if dot > -1 + 1e-8 or abs(first[1] - second[1]) <= 1e-9:
                continue
            narrow, wide = sorted(rays, key=lambda ray: ray[1])
            length = min(narrow[2], wide[1] *
                         float(_setting(settings, 'tracks_length', 100)) / 100)
            if length <= 0:
                continue
            ux, uy = narrow[0]
            nx, ny = -uy, ux

            def at(x, y):
                return (point.x + ux * x + nx * y,
                        point.y + uy * x + ny * y)

            radius = wide[1] / 2
            small = narrow[1] / 2
            upper = [at(0, radius), at(length, small)]
            lower = [at(length, -small), at(0, -radius)]
            if curved:
                base = math.sqrt(max(0.0, radius * radius - small * small))
                if length > base + 1e-9 * max(1.0, radius, length):
                    corner_x = (base + length) / 2
                    distance2 = corner_x * corner_x + small * small
                    factor = (radius * math.sqrt(max(0.0, distance2 - radius * radius))
                              / distance2)
                    scale = radius * radius / distance2
                    start_x = scale * corner_x - factor * small
                    start_y = scale * small + factor * corner_x
                    upper = curved_side(at(start_x, start_y),
                                        at(corner_x, small),
                                        at(length, small), curvature)
                    lower = curved_side(at(length, -small),
                                        at(corner_x, -small),
                                        at(start_x, -start_y), curvature)
            shape = Polygon(upper + lower).buffer(0)
            if not shape.is_empty:
                yield Candidate('tracks', anchor, frozenset(owners), shape)

        elif len(rays) >= 3 and _setting(settings, 'junction', False):
            # A through pair distinguishes junctions from a fan of unrelated ends.
            through = [(a, b) for i, a in enumerate(rays) for b in rays[i + 1:]
                       if sum(x * y for x, y in zip(a[0], b[0])) < -1 + 1e-8]
            if not through:
                continue
            through_width = max(max(a[1], b[1]) for a, b in through)
            span = through_width * float(_setting(settings, 'junction_length', 300)) / 200
            height = through_width * float(_setting(settings, 'junction_height', 100)) / 100
            if span <= 0 or height <= 0:
                continue
            ordered = sorted(rays, key=lambda r: math.atan2(r[0][1], r[0][0]))
            pieces = []
            for a, b in zip(ordered, ordered[1:] + ordered[:1]):
                cross = a[0][0] * b[0][1] - a[0][1] * b[0][0]
                if cross <= 1e-8:
                    continue
                # Through arms use half the total span; branches use height.
                def reach(ray):
                    is_through = any(ray is x or ray is y for x, y in through)
                    return min(ray[2], span if is_through else height)

                # Meet the facing copper edges, not their buried centerlines.
                na = (-a[0][1] * a[1] / 2, a[0][0] * a[1] / 2)
                nb = (b[0][1] * b[1] / 2, -b[0][0] * b[1] / 2)
                pa = (point.x + a[0][0] * reach(a) + na[0],
                      point.y + a[0][1] * reach(a) + na[1])
                pb = (point.x + b[0][0] * reach(b) + nb[0],
                      point.y + b[0][1] * reach(b) + nb[1])
                distance = ((nb[0] - na[0]) * b[0][1] -
                            (nb[1] - na[1]) * b[0][0]) / cross
                corner = (point.x + na[0] + distance * a[0][0],
                          point.y + na[1] + distance * a[0][1])
                if curved:
                    beyond_a = ((pa[0] - corner[0]) * a[0][0] +
                                (pa[1] - corner[1]) * a[0][1])
                    beyond_b = ((pb[0] - corner[0]) * b[0][0] +
                                (pb[1] - corner[1]) * b[0][1])
                    if beyond_a <= 1e-9 or beyond_b <= 1e-9:
                        continue
                boundary = curved_side(pa, corner, pb, curvature) if curved else [pa, pb]
                piece = Polygon([(point.x, point.y)] + boundary)
                if piece.is_valid:
                    pieces.append(piece)
            if pieces:
                shape = unary_union(pieces).buffer(0)
                if not shape.is_empty and shape.area > 0:
                    yield Candidate('junction', anchor, frozenset(owners), shape)
