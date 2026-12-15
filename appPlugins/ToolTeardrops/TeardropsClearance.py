"""Conservative, geometry-only clearance checks for proposed teardrops."""

from numbers import Integral
from math import cos, pi

from shapely.geometry import LineString, box
from shapely.ops import unary_union
from shapely.strtree import STRtree

from .TeardropsDetection import _edge_noise_tolerance


def _parts(geometry):
    if geometry.geom_type == "Polygon":
        return [geometry]
    return [part for part in getattr(geometry, "geoms", ()) if part.geom_type == "Polygon"]


def _marker(candidate):
    return candidate.anchor.representative_point()


def resolve(features, candidates):
    """Return accepted candidates, pour replacements, corrections and conflicts.

    Clearance is the original copper island's distance to the nearest other island.
    Existing copper is never removed except from explicitly identified pours.
    All cuts are checked together before any replacement is returned.
    """
    features = list(features)
    candidates = list(candidates)
    if not candidates:
        return [], {}, [], []

    solids = [feature.solid for feature in features]
    # A multipart feature can span electrically separate islands.
    parts = []
    sources = []
    for index, solid in enumerate(solids):
        for part in _parts(solid):
            if not part.is_empty:
                parts.append(part)
                sources.append(index)
    tree = STRtree(parts)
    # Shapely 1 returns geometries, while Shapely 2 returns integer indices.
    identities = {id(part): index for index, part in enumerate(parts)}

    def query_parts(geometry):
        hits = tree.query(geometry)
        return [int(hit) if isinstance(hit, Integral) else identities[id(hit)]
                for hit in hits]

    def query(geometry):
        return {sources[index] for index in query_parts(geometry)}

    islands = {}
    members = {}
    for root in range(len(parts)):
        if root in islands:
            continue
        islands[root] = root
        members[root] = [root]
        # Visit newly connected parts as they are appended to the queue.
        for index in members[root]:
            for other in query_parts(parts[index]):
                if other not in islands and parts[index].intersects(parts[other]):
                    islands[other] = root
                    members[root].append(other)

    boxes = [solid.bounds for solid in solids if not solid.is_empty]
    bounds = (min(item[0] for item in boxes), min(item[1] for item in boxes),
              max(item[2] for item in boxes), max(item[3] for item in boxes)) if boxes else (0, 0, 1, 1)
    extent = max(bounds[2] - bounds[0], bounds[3] - bounds[1], 1.0)
    precision = _edge_noise_tolerance(bounds)
    gaps = {}

    def island_gap(root):
        if len(members) < 2:
            return 0.0
        if root in gaps:
            return gaps[root]
        best = extent * 2
        for index in members[root]:
            part = parts[index]
            minx, miny, maxx, maxy = part.bounds
            radius = min(best, max(maxx - minx, maxy - miny, extent * 1e-9))
            while True:
                window = box(minx - radius, miny - radius, maxx + radius, maxy + radius)
                for other in query_parts(window):
                    if islands[other] != root:
                        best = min(best, part.distance(parts[other]))
                if radius >= best:
                    break
                radius = min(radius * 2, best)
        gaps[root] = best
        return best

    by_key = {feature.key: feature for feature in features}
    junctions = {}
    for number, candidate in enumerate(candidates):
        if candidate.kind == "junction":
            for key in candidate.owners:
                junctions.setdefault(key, []).append(number)

    def incident_segments(track, point):
        line = track.follow
        if track.kind != "track" or line is None or line.geom_type != "LineString":
            return []
        segments = []
        for a, b in zip(line.coords, line.coords[1:]):
            segment = LineString((a, b))
            if segment.length > 0 and segment.covers(point):
                segments.append(segment)
        return segments

    # On a short branch the two tapers can reach the opposite endpoint's
    # existing copper. Limit this permission to the actual paired footprints.
    local_contacts = {}
    for number, candidate in enumerate(candidates):
        if candidate.kind not in ("via", "smd") or not candidate.shape.is_valid:
            continue
        for key in candidate.owners:
            if key not in junctions or key not in by_key:
                continue
            branch = by_key[key]
            line = branch.follow
            if (branch.kind != "track" or line is None or line.geom_type != "LineString"
                    or not line.is_simple or len(line.boundary.geoms) != 2):
                continue
            coords = list(line.simplify(0).coords)
            if candidate.anchor.contains(line.boundary.geoms[1]):
                coords.reverse()
            # A record may retrace the through track beyond the T. Only the
            # straight run from the pad to the first bend is the branch.
            run = LineString(coords[:2])
            start, end = run.boundary.geoms
            if not candidate.anchor.contains(start) or candidate.anchor.intersects(end):
                continue
            corridor = run.buffer(branch.width, cap_style=2)
            for other in junctions[key]:
                junction = candidates[other]
                if (not junction.shape.is_valid or not junction.anchor.covers(end)
                        or not junction.shape.covers(end) or not junction.shape.intersects(candidate.shape)):
                    continue
                arms = [by_key[arm] for arm in junction.owners - {key} if arm in by_key]
                if not arms or len(arms) != len(junction.owners) - 1:
                    continue
                incident = {arm.key: incident_segments(arm, end) for arm in arms}
                if not all(incident.values()):
                    continue
                through = unary_union([s for segments in incident.values() for s in segments]).convex_hull
                if through.geom_type != "LineString" or not through.contains(end):
                    continue
                if len(coords) > 2 and not through.covers(LineString(coords[1:])):
                    continue
                for arm in arms:
                    stroke = unary_union(incident[arm.key]).buffer(arm.width / 2)
                    local_contacts[number, arm.key] = corridor.intersection(junction.anchor).intersection(stroke)
                for pad in candidate.owners - {key}:
                    if pad in by_key and by_key[pad].kind == "pad":
                        local_contacts[other, pad] = corridor.intersection(candidate.shape)
    records = []
    rejected = set()

    for candidate in candidates:
        shape = candidate.shape
        anchor = candidate.anchor
        record = {"candidate": candidate, "cuts": {}, "clearance": 0.0}
        records.append(record)
        number = len(records) - 1
        if shape.is_empty or not shape.is_valid or anchor.is_empty:
            rejected.add(number)
            continue
        nearby = query(shape)
        covered = unary_union([solids[index] for index in nearby])
        # Reassembling generated regions can leave long, sub-grid edge slivers.
        remainder = shape.difference(covered)
        if remainder.is_empty or (remainder.area <= precision ** 2
                                  and covered.buffer(precision).covers(remainder)):
            record["covered"] = True
            continue
        intended = set(candidate.owners)
        if any(key in by_key and by_key[key].kind == "pad" for key in intended):
            interior = anchor.buffer(-extent * 1e-10)
            for index in query(anchor):
                feature = features[index]
                follow = getattr(feature, "follow", None)
                if (feature.kind == "track" and follow is not None
                        and not interior.is_empty and follow.intersects(interior)
                        and anchor.intersection(feature.solid).area > 0):
                    intended.add(feature.key)
        roots = {islands[index] for index in query_parts(anchor)
                 if features[sources[index]].key in intended and parts[index].intersects(anchor)}
        if len(roots) != 1:
            rejected.add(number)
            continue
        root = roots.pop()
        record["island"] = root
        clearance = island_gap(root)
        record["clearance"] = clearance
        tolerance = max(extent * 1e-10, clearance * 1e-9)
        # A zero original gap to non-owner copper is ambiguous, not permission
        # to merge a new shape into that copper.
        # Circumscribe the circular arcs: the default inscribed approximation
        # otherwise leaves copper slightly closer than the requested gap.
        buffered_gap = clearance / cos(pi / 64) + tolerance if clearance > 0 else 0
        envelope = shape.buffer(buffered_gap) if clearance > 0 else shape
        original = anchor.buffer(clearance) if clearance > 0 else anchor
        additional = envelope.difference(original)
        added = shape.difference(anchor)
        for part_index in query_parts(envelope):
            index = sources[part_index]
            part = parts[part_index]
            feature = features[index]
            same_island = islands[part_index] == root
            if same_island and feature.key in intended:
                continue
            contact = added.intersection(part).difference(anchor)
            local = local_contacts.get((number, feature.key))
            if same_island and local is not None and local.covers(contact):
                continue
            if not contact.is_empty and (same_island or feature.kind != "pour"):
                rejected.add(number)
                break
            if same_island:
                continue
            intrusion = additional.intersection(part)
            if intrusion.is_empty:
                continue
            if (feature.kind != "pour" and clearance > tolerance
                    and shape.distance(part) >= clearance - tolerance):
                continue
            if feature.kind != "pour" or clearance <= tolerance:
                rejected.add(number)
                break
            record["cuts"][index] = additional

    # Check proposed copper against proposed copper, not just the input layer.
    active = [index for index, record in enumerate(records)
              if index not in rejected and not record.get("covered")]
    if active:
        proposed = [records[index]["candidate"].shape for index in active]
        proposed_tree = STRtree(proposed)
        proposed_ids = {id(shape): index for index, shape in enumerate(proposed)}
        largest_gap = max(records[index]["clearance"] or 0.0 for index in active)
        for local, number in enumerate(active):
            record = records[number]
            candidate = record["candidate"]
            gap = record["clearance"] or 0.0
            window = candidate.shape.buffer(largest_gap) if largest_gap else candidate.shape
            for hit in proposed_tree.query(window):
                other_local = int(hit) if isinstance(hit, Integral) else proposed_ids[id(hit)]
                other_number = active[other_local]
                if other_number <= number:
                    continue
                other = records[other_number]
                same_island = record["island"] == other["island"]
                if same_island and candidate.owners.intersection(other["candidate"].owners):
                    continue
                required = 0.0 if same_island else max(gap, other["clearance"] or 0.0)
                distance = candidate.shape.distance(other["candidate"].shape)
                if distance < required or candidate.shape.intersects(other["candidate"].shape):
                    rejected.update((number, other_number))

    replacements = {}
    # Reject every contributor to an unsafe combined cut. Recompute after
    # rejection so discarded candidates cannot leave cuts behind.
    while True:
        cuts = {}
        for number, record in enumerate(records):
            if number not in rejected:
                for index, cut in record["cuts"].items():
                    cuts.setdefault(index, []).append((number, cut))
        unsafe = set()
        replacements = {}
        for index, contributions in cuts.items():
            original = solids[index]
            cut = unary_union([item[1] for item in contributions])
            remaining = original.difference(cut)
            safe = not remaining.is_empty and remaining.is_valid
            for number, _ in contributions:
                record = records[number]
                gap = record["clearance"]
                if remaining.distance(record["candidate"].shape) < gap - extent * 1e-10:
                    safe = False
            # No original connected island may be deleted or split.
            for part in _parts(original):
                if len(_parts(part.difference(cut))) != 1:
                    safe = False
            # Preserve the complete original contact with every other feature,
            # including intended owners and other pours.
            for neighbour in query(original):
                if neighbour == index:
                    continue
                contact = original.intersection(solids[neighbour])
                if not contact.is_empty and not remaining.covers(contact):
                    safe = False
                    break
            if safe:
                replacements[features[index].key] = remaining
            else:
                unsafe.update(item[0] for item in contributions)
        if not unsafe:
            break
        rejected.update(unsafe)

    accepted = []
    corrections = []
    conflicts = []
    for number, record in enumerate(records):
        candidate = record["candidate"]
        if number in rejected:
            conflicts.append(_marker(candidate))
        elif not record.get("covered"):
            accepted.append(candidate)
            if record["cuts"]:
                corrections.append(_marker(candidate))
    return accepted, replacements, corrections, conflicts
