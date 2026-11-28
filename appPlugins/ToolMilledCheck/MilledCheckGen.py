"""Qt-free executable program and copper analysis for Milled Check."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import combinations
import math

import numpy as np
import shapely
from shapely.errors import GEOSException
from shapely.geometry.base import BaseGeometry

from appParsers.ParseGCode import parse_gcode


@dataclass(frozen=True)
class Cutter:
    number: int
    diameter: float
    tip: float | None = None
    angle: float | None = None


@dataclass(frozen=True)
class Program:
    name: str
    text: str
    units: str
    cutters: tuple[Cutter, ...]
    warnings: tuple[str, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, 'cutters', tuple(self.cutters))
        object.__setattr__(self, 'warnings', tuple(self.warnings))


@dataclass(frozen=True)
class ProgramSweep:
    swept: BaseGeometry
    warnings: tuple[str, ...]
    reasons: tuple[str, ...]

    @property
    def status(self):
        return 'approximate' if self.reasons else 'verified'

    @property
    def status_text(self):
        return 'approximate: shorts can be hidden' if self.reasons else 'verified'


class Cancelled(Exception):
    pass


def _check_cancelled(cancelled):
    if cancelled():
        raise Cancelled()


def sweep_program(program, target_units, cancelled=lambda: False, steps_per_circle=64):
    """Parse once and buffer only cuts, using actual job cutters, not parser defaults."""
    _check_cancelled(cancelled)
    if not program.cutters:
        raise ValueError(f'{program.name}: no usable cutter')
    target_units = target_units.upper()
    if target_units not in ('MM', 'IN'):
        raise ValueError(f'{program.name}: unknown target units')
    parsed = parse_gcode(program.text, target_units=target_units, keep_z=True,
                         steps_per_circle=steps_per_circle)
    if parsed['type'].lower() == 'excellon':
        raise ValueError(f'{program.name}: Excellon CNCJobs are not supported')
    factor = 1.0
    if program.units != target_units:
        factor = 25.4 if program.units == 'IN' else 1 / 25.4
    xy_factor = factor if not parsed['units'] else 1.0
    cutters = {cutter.number: cutter for cutter in program.cutters}
    if len(cutters) > 1 and not any(block['tool'] is not None for block in parsed['tools'].values()):
        raise ValueError(f'{program.name}: multiple job tools but no executable tool select')
    warnings = list(program.warnings) + parsed['warnings']
    reasons = []
    chunks = []
    paths, radii = [], []
    quad_segs = max(1, steps_per_circle // 4)

    def flush():
        _check_cancelled(cancelled)
        if paths:
            chunks.append(shapely.union_all(shapely.buffer(paths, radii, quad_segs=quad_segs)))
            paths.clear()
            radii.clear()

    for block in parsed['tools'].values():
        _check_cancelled(cancelled)
        number = block['tool']
        cutter = cutters.get(number) if number is not None else program.cutters[0]
        if cutter is None:
            raise ValueError(f'{program.name}: unknown tool T{number}')
        for path in block['gcode_parsed']:
            _check_cancelled(cancelled)
            geom = path['geom']
            if not np.isfinite(shapely.get_coordinates(geom)).all():
                raise ValueError(f'{program.name}: nonfinite program coordinates')
            if path['kind'][0] != 'C':
                continue
            if number is None:
                warning = f'{program.name}: cuts before the first tool select use the first job tool'
                if warning not in warnings:
                    warnings.append(warning)
            width = cutter.diameter * factor
            depth = path['z_range']
            if depth is not None and not all(map(math.isfinite, depth)):
                raise ValueError(f'{program.name}: nonfinite cutting depth')
            if depth is not None and depth[0] >= 0:
                continue
            if depth is None and cutter.tip is None:
                reason = f'{program.name}: unknown cutting depth for flat tool T{cutter.number}'
                if reason not in reasons:
                    reasons.append(reason)
            if 'crossing_xyz' in path:
                segments = []
                xyz = path['crossing_xyz']
                for start, end in zip(xyz, xyz[1:]):
                    _check_cancelled(cancelled)
                    a, b = start[:2], end[:2]
                    za, zb = start[2], end[2]
                    if za >= 0 and zb >= 0:
                        continue
                    if za > 0:
                        a = a + (b - a) * (za / (za - zb))
                    elif zb > 0:
                        b = a + (b - a) * (za / (za - zb))
                    segments.append((a, b))
                geom = shapely.MultiLineString(segments)
                if geom.is_empty:
                    continue
            if cutter.tip is not None:
                if depth is None:
                    raise ValueError(f'{program.name}: unknown cutting depth for V tool T{cutter.number}')
                low, high = depth
                if low != high:
                    reason = f'{program.name}: varying cutting depth for V tool T{cutter.number}'
                    if reason not in reasons:
                        reasons.append(reason)
                width = (cutter.tip * factor + 2 * abs(low) * xy_factor
                         * math.tan(math.radians(cutter.angle / 2)))
            if not math.isfinite(width) or width <= 0:
                raise ValueError(f'{program.name}: invalid cutting width for tool T{cutter.number}')
            if xy_factor != 1:
                geom = shapely.affinity.scale(geom, xy_factor, xy_factor, origin=(0, 0))
            paths.append(geom)
            radii.append(width / 2)
            if len(paths) == 128:
                flush()
    flush()
    if not chunks:
        raise ValueError(f'{program.name}: no cuts in the executable program')
    swept = shapely.union_all(chunks)
    _check_cancelled(cancelled)
    if swept.is_empty:
        raise ValueError(f'{program.name}: no usable cutter sweep')
    return ProgramSweep(swept, tuple(dict.fromkeys(warnings)), tuple(reasons))


# Physical area in mm², independent of the reporting thresholds.
EPS_AREA = 1e-6
Identity = tuple[str, str | int]


@dataclass(frozen=True)
class CopperRecord:
    """One ordered artwork record. No .N attribute is (), explicit empty .N is ('',)."""

    solid: BaseGeometry | None = None
    clear: BaseGeometry | None = None
    nets: Sequence[str] = ()

    def __post_init__(self):
        object.__setattr__(self, 'nets', tuple(self.nets))


@dataclass(frozen=True)
class CheckParams:
    margin: float = 0.0
    cut_tol: float = 0.0
    min_width: float = 0.1
    sliver_area: float = 0.0
    shorts: bool = True
    opens: bool = True
    cuts: bool = True
    necks: bool = True
    slivers: bool = True


@dataclass(frozen=True)
class Snapshot:
    """Worker inputs in app units except for Programs, which carry their own units.

    Copper is the already composed Gerber, not a union of the record solids.
    Shapely geometries are immutable and can be shared with the submitter.
    """

    copper: BaseGeometry
    records: Sequence[CopperRecord]
    programs: Sequence[Program]
    units: str
    params: CheckParams = CheckParams()
    steps_per_circle: int = 64

    def __post_init__(self):
        object.__setattr__(self, 'records', tuple(self.records))
        object.__setattr__(self, 'programs', tuple(self.programs))


@dataclass(frozen=True)
class Violation:
    kind: str
    x: float
    y: float
    value: float | int | None
    unit: str
    identities: tuple[Identity, ...]
    geometry: BaseGeometry | None = field(default=None, compare=False, repr=False)

    @property
    def marker(self):
        return shapely.Point(self.x, self.y)


def _violation(kind, marker, value=None, unit='', identities=(), geometry=None):
    return Violation(kind, marker.x, marker.y, value, unit, identities, geometry)


@dataclass(frozen=True)
class CheckStats:
    source_islands: int
    remaining_islands: int
    source_area: float
    remaining_area: float


@dataclass(frozen=True)
class CheckResult:
    violations: tuple[Violation, ...] = ()
    remaining: BaseGeometry | None = None
    stats: CheckStats | None = None
    warnings: tuple[str, ...] = ()
    error: str | None = None
    reasons: tuple[str, ...] = ()
    units: str | None = None

    @property
    def status(self):
        if self.error is not None:
            return 'error'
        return 'approximate' if self.reasons else 'verified'

    @property
    def status_text(self):
        return 'approximate: shorts can be hidden' if self.status == 'approximate' else self.status


def _polygons(geometry):
    if geometry.is_empty:
        return
    if geometry.geom_type == 'Polygon':
        yield geometry
    elif geometry.geom_type in ('MultiPolygon', 'GeometryCollection'):
        for part in geometry.geoms:
            yield from _polygons(part)


def _validate_geometry(geometry, label):
    coordinates = shapely.get_coordinates(geometry, include_z=geometry.has_z)
    if not np.isfinite(coordinates).all() or not math.isfinite(geometry.area):
        raise ValueError(f'{label}: nonfinite geometry')
    if not geometry.is_valid:
        raise ValueError(f'{label}: invalid geometry')


def _validate_snapshot(snapshot, cancelled):
    params = snapshot.params
    if (not all(map(math.isfinite, (params.margin, params.cut_tol, params.sliver_area, params.min_width)))
            or min(params.margin, params.cut_tol, params.sliver_area) < 0 or params.min_width <= 0):
        raise ValueError('Invalid copper check distance, width or area')
    if snapshot.units.upper() not in ('MM', 'IN'):
        raise ValueError('Unknown copper check units')
    if not isinstance(snapshot.steps_per_circle, int) or snapshot.steps_per_circle < 4:
        raise ValueError('Invalid circle resolution')
    _validate_geometry(snapshot.copper, 'Source copper')
    if not snapshot.programs:
        raise ValueError('No CNCJobs to check')
    for record in snapshot.records:
        _check_cancelled(cancelled)
        for geom in (record.solid, record.clear):
            if geom is not None:
                _validate_geometry(geom, 'Artwork record')
    for program in snapshot.programs:
        _check_cancelled(cancelled)
        if not isinstance(program.text, str) or not program.text.strip():
            raise ValueError(f'{program.name}: empty executable program')
        if program.units not in ('MM', 'IN'):
            raise ValueError(f'{program.name}: unknown program units')
        seen = {}
        for cutter in program.cutters:
            if cutter.number in seen and seen[cutter.number] != cutter:
                raise ValueError(f'{program.name}: conflicting cutter data for T{cutter.number}')
            seen[cutter.number] = cutter
            if not math.isfinite(cutter.diameter) or cutter.diameter <= 0:
                raise ValueError(f'{program.name}: invalid cutting width for tool T{cutter.number}')
            if cutter.tip is not None or cutter.angle is not None:
                if (cutter.tip is None or not math.isfinite(cutter.tip) or cutter.tip < 0
                        or cutter.angle is None or not 0 < cutter.angle < 180):
                    raise ValueError(f'{program.name}: invalid V profile for tool T{cutter.number}')


def _source_evidence(records, islands, cancelled):
    """Subtract only later clear records, then clip every labelled piece to C."""
    clears = [(i, r.clear) for i, r in enumerate(records) if r.clear is not None and not r.clear.is_empty]
    clear_tree = shapely.STRtree([geom for _, geom in clears])
    island_tree = shapely.STRtree(islands)
    real = [defaultdict(list) for _ in islands]
    reserved = [False] * len(islands)
    for index, record in enumerate(records):
        _check_cancelled(cancelled)
        solid = record.solid
        if solid is None or solid.is_empty or not record.nets:
            continue
        later = [clears[j][1] for j in clear_tree.query(solid, predicate='intersects') if clears[j][0] > index]
        if later:
            solid = solid.difference(shapely.union_all(later))
        for i in sorted(island_tree.query(solid, predicate='intersects')):
            _check_cancelled(cancelled)
            pieces = tuple(_polygons(solid.intersection(islands[i])))
            if not pieces:
                continue
            for name in record.nets:
                if name in ('', 'N/C'):
                    reserved[i] = True
                else:
                    real[i][name].extend(pieces)

    evidence = []
    conflicts = []
    for i, (island, names) in enumerate(zip(islands, real)):
        _check_cancelled(cancelled)
        identities = tuple(('net', name) for name in sorted(names))
        if len(identities) > 1:
            conflicts.append(_violation('source_conflict', island.representative_point(), identities=identities,
                                        geometry=island))
        if identities:
            for identity in identities:
                # Keep distant pieces separate in the index, but dissolve overlaps for area tests.
                evidence.extend((identity, i, p) for p in _polygons(shapely.union_all(names[identity[1]])))
        else:
            evidence.append((('nc' if reserved[i] else 'island', i), i, island))
    return evidence, conflicts


def _nearest_pair(groups, cancelled):
    """Return the nearest line between different groups and its keys."""
    if len(groups) < 2:
        return None
    keys = sorted(groups)
    geometries = [groups[key] for key in keys]
    tree = shapely.STRtree(geometries)
    best = None
    distance = math.inf
    for i, left in enumerate(geometries[:-1]):
        _check_cancelled(cancelled)
        if best is None:
            candidates = range(i + 1, len(keys))
        else:
            x0, y0, x1, y1 = left.bounds
            window = shapely.box(x0 - distance, y0 - distance, x1 + distance, y1 + distance)
            candidates = sorted(j for j in tree.query(window) if j > i)
        for j in candidates:
            _check_cancelled(cancelled)
            pair = keys[i], keys[j]
            line = shapely.shortest_line(left, geometries[j])
            length = line.length
            if not length:
                return line, pair
            if length < distance:
                best, distance = (line, pair), length
    return best


def _width_opening(geometry, radius, quad_segs):
    return shapely.buffer(shapely.buffer(geometry, -radius, quad_segs=quad_segs), radius, quad_segs=quad_segs)


def _neck_markers(piece, design_opened, removed_nearby, width, quad_segs, eps, cancelled):
    half = width / 2
    opened = _width_opening(piece, half, quad_segs)
    losses = piece.difference(opened)
    # Newly narrow copper used to admit the minimum-width disk. On an already
    # narrow trace, consider only local damage next to copper actually removed.
    changed = losses.intersection(design_opened).union(losses.intersection(removed_nearby))
    cores = shapely.STRtree(tuple(_polygons(opened)))
    for loss in _polygons(changed):
        _check_cancelled(cancelled)
        if loss.area <= eps:
            continue
        if opened.is_empty or len(cores.query(loss, predicate='intersects')) > 1:
            yield loss.representative_point(), loss
            continue
        coords = shapely.get_coordinates(shapely.segmentize(loss, width / 4))
        marker, distance = None, half
        for start in range(0, len(coords), 256):
            _check_cancelled(cancelled)
            points = shapely.points(coords[start:start + 256])
            distances = shapely.distance(points, opened)
            furthest = distances.argmax()
            if distances[furthest] > distance:
                marker, distance = points[furthest], distances[furthest]
        if marker is not None:
            yield marker, loss


def compute(snapshot: Snapshot, cancelled=lambda: False) -> CheckResult:
    """Run the copper checks. Input/GEOS failures are explicit; cancellation propagates."""
    warnings, reasons = [], []
    units = None
    try:
        _check_cancelled(cancelled)
        if isinstance(snapshot.units, str) and snapshot.units.upper() in ('MM', 'IN'):
            units = snapshot.units.upper()
        _validate_snapshot(snapshot, cancelled)
        params = snapshot.params
        units = snapshot.units.upper()
        length_unit = units.lower()
        area_unit = length_unit + '²'
        eps = EPS_AREA if units == 'MM' else EPS_AREA / 25.4**2
        islands = tuple(_polygons(snapshot.copper))
        if not islands:
            raise ValueError('No source copper to check')
        copper = snapshot.copper
        if copper.geom_type not in ('Polygon', 'MultiPolygon'):
            copper = shapely.union_all(islands)
            islands = tuple(_polygons(copper))

        sweeps = []
        for program in snapshot.programs:
            sweep = sweep_program(program, units, cancelled, snapshot.steps_per_circle)
            _validate_geometry(sweep.swept, 'Cutter sweep')
            sweeps.append(sweep.swept)
            warnings.extend(sweep.warnings)
            reasons.extend(sweep.reasons)
        swept = shapely.union_all(sweeps)
        _check_cancelled(cancelled)
        xmin, ymin, xmax, ymax = copper.bounds
        blank = shapely.buffer(shapely.box(xmin, ymin, xmax, ymax), params.margin, join_style='mitre')
        _validate_geometry(blank, 'Copper blank')
        if blank.is_empty:
            raise ValueError('Empty copper blank')
        remaining = blank.difference(swept)
        remainders = tuple(_polygons(remaining))

        evidence, violations = _source_evidence(snapshot.records, islands, cancelled)
        if params.shorts:
            evidence_tree = shapely.STRtree([geom for _, _, geom in evidence])
            for remainder in remainders:
                _check_cancelled(cancelled)
                hits = evidence_tree.query(remainder, predicate='intersects')
                # One electrical identity cannot short against itself, even if
                # many pads belonging to it intersect the remaining copper.
                if len(hits) < 2:
                    continue
                first_identity = evidence[hits[0]][0]
                if all(evidence[j][0] == first_identity for j in hits[1:]):
                    continue
                contacts = defaultdict(lambda: defaultdict(list))
                for j in hits:
                    _check_cancelled(cancelled)
                    identity, source, geom = evidence[j]
                    piece = remainder.intersection(geom)
                    if piece.area > 0:
                        contacts[identity][source].extend(_polygons(piece))
                groups = {identity: {source: shapely.union_all(pieces) for source, pieces in by_source.items()}
                          for identity, by_source in contacts.items()}
                keys = sorted(key for key, origins in groups.items() if sum(g.area for g in origins.values()) > eps)
                for pair in combinations(keys, 2):
                    _check_cancelled(cancelled)
                    nearest = None
                    for i, left in groups[pair[0]].items():
                        for j, right in groups[pair[1]].items():
                            _check_cancelled(cancelled)
                            if i == j:  # Already connected in the design on this source island.
                                continue
                            line = shapely.shortest_line(left, right)
                            if nearest is None or line.length < nearest.length:
                                nearest = line
                    if nearest is not None:
                        violations.append(_violation('short', nearest.interpolate(0.5, normalized=True),
                                                     identities=pair, geometry=nearest))

        quad_segs = snapshot.steps_per_circle // 4
        if params.cuts:
            for piece in _polygons(copper.intersection(swept)):
                _check_cancelled(cancelled)
                if params.cut_tol == 0 or not shapely.buffer(piece, -params.cut_tol / 2,
                                                             quad_segs=quad_segs).is_empty:
                    violations.append(_violation('cut_copper', piece.representative_point(), piece.area, area_unit,
                                                 geometry=piece))

        reference_area = defaultdict(float)
        inspect_survivors = params.opens or params.necks or params.slivers
        remaining_tree = shapely.STRtree(remainders)
        for island in (islands if inspect_survivors else ()):
            _check_cancelled(cancelled)
            surviving_area = 0.0
            groups = {}
            neck_reference = None
            if params.necks:
                removed = island.intersection(swept)
                if removed.area > eps:
                    half = params.min_width / 2
                    neck_reference = (_width_opening(island, half, quad_segs),
                                      shapely.buffer(removed, half, quad_segs=quad_segs))
            for j in remaining_tree.query(island, predicate='intersects'):
                _check_cancelled(cancelled)
                surviving = island.intersection(remainders[j])
                area = surviving.area
                surviving_area += area
                if params.slivers:
                    reference_area[j] += area
                if not params.opens and neck_reference is None:
                    continue
                significant = []
                for piece in _polygons(surviving):
                    _check_cancelled(cancelled)
                    if piece.area <= eps:
                        continue
                    significant.append(piece)
                    if neck_reference is not None:
                        design_opened, removed_nearby = neck_reference
                        if piece.intersects(removed_nearby):
                            for marker, region in _neck_markers(piece, design_opened, removed_nearby, params.min_width,
                                                                quad_segs, eps, cancelled):
                                violations.append(_violation('thin_neck', marker, params.min_width, length_unit,
                                                             geometry=region))
                if params.opens and significant:
                    groups[j] = significant
            if params.opens:
                if surviving_area <= eps:
                    violations.append(_violation('copper_removed', island.representative_point(), island.area,
                                                 area_unit, geometry=island))
                elif len(groups) > 1:
                    # Only disconnected survivors need geometry for an open marker.
                    nearest = _nearest_pair({j: shapely.union_all(parts) for j, parts in groups.items()}, cancelled)
                    if nearest is not None:
                        line, _ = nearest
                        violations.append(_violation('open', line.interpolate(0.5, normalized=True), len(groups),
                                                     geometry=line))

        if params.slivers:
            for j, remainder in enumerate(remainders):
                _check_cancelled(cancelled)
                if reference_area[j] <= eps and remainder.area < params.sliver_area:
                    violations.append(_violation('sliver', remainder.representative_point(), remainder.area, area_unit,
                                                 geometry=remainder))

        _check_cancelled(cancelled)
        stats = CheckStats(len(islands), len(remainders), copper.area, remaining.area)
        return CheckResult(tuple(violations), remaining, stats, tuple(dict.fromkeys(warnings)),
                           reasons=tuple(dict.fromkeys(reasons)), units=units)
    except (ValueError, TypeError, ArithmeticError, GEOSException) as exc:
        _check_cancelled(cancelled)
        return CheckResult(error=str(exc) or type(exc).__name__, warnings=tuple(dict.fromkeys(warnings)),
                           reasons=tuple(dict.fromkeys(reasons)), units=units)
