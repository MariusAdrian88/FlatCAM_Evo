"""Pure geometry records shared by the teardrop generators."""

from dataclasses import dataclass
import math
from typing import Hashable

from shapely import GeometryCollection, LineString, Point, Polygon, STRtree
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union
from shapely.prepared import prep


@dataclass
class Feature:
    key: tuple[Hashable, int]
    kind: str
    solid: BaseGeometry
    follow: BaseGeometry | None
    width: float
    circular: bool = False


@dataclass
class Candidate:
    kind: str
    anchor: BaseGeometry
    owners: frozenset[tuple[Hashable, int]]
    shape: BaseGeometry


def _polygonal(geometry):
    """Keep polygonal copper from nested legacy containers and collections."""
    if isinstance(geometry, Polygon):
        return geometry if not geometry.is_empty else GeometryCollection()
    if isinstance(geometry, BaseGeometry):
        parts = getattr(geometry, 'geoms', ())
    elif isinstance(geometry, (list, tuple)):
        parts = geometry
    else:
        return GeometryCollection()
    polygons = [_polygonal(part) for part in parts]
    return unary_union([part for part in polygons if not part.is_empty])


# The Gerber parser rounds repaired regions and rectangle flashes at 1e-7.
_PARSER_PRECISION = 1e-7


def _edge_noise_tolerance(bounds):
    scale = max((abs(value) for value in bounds), default=0.0)
    return max(math.ulp(scale) * 8, _PARSER_PRECISION)


def _width(aperture, solid):
    """Full aperture width (the smallest pad dimension for non-round pads)."""
    try:
        if aperture.get('type') == 'C':
            width = float(aperture['size'])
        elif aperture.get('type') in ('R', 'O'):
            width = min(float(aperture['width']), float(aperture['height']))
        else:
            x0, y0, x1, y1 = solid.bounds
            width = min(x1 - x0, y1 - y0)
    except (KeyError, TypeError, ValueError):
        return 0.0
    return width if math.isfinite(width) and width > 0 else 0.0


def buried_track_keys(features) -> set[tuple[Hashable, int]]:
    """Return keys of tracks whose full solid is covered by a pad or region."""
    features = list(features)
    tracks = [feature for feature in features
              if feature.kind == 'track' and not feature.solid.is_empty]
    containers = [feature.solid for feature in features
                  if feature.kind in ('pad', 'pour') and not feature.solid.is_empty]
    if not tracks or not containers:
        return set()
    tree = STRtree(containers)
    buried = set()
    for track in tracks:
        for index in tree.query(track.solid):
            if containers[int(index)].covers(track.solid):
                buried.add(track.key)
                break
    return buried


def features(tools, solid_geometry) -> list[Feature]:
    """Extract record identities without guessing a role for anonymous copper.

    ``solid_geometry`` is the authoritative, final copper after polarity has
    been applied. Intersecting dark records with it respects clear cuts and
    subsequent dark repaint without assuming aperture iteration is file order.
    Clear-only records describe removals, not copper features. A synthetic
    aperture identity outside the real aperture keys protects unrepresented copper.
    ``follow`` remains the original local geometry, not a clipped substitute.
    """
    copper = _polygonal(solid_geometry)
    prepared_copper = prep(copper)
    copper_parts = [copper] if isinstance(copper, Polygon) else list(copper.geoms)
    copper_index = STRtree(copper_parts)
    result = []
    represented = []
    for apid, aperture in (tools or {}).items():
        for index, record in enumerate(aperture.get('geometry') or ()):
            original = _polygonal(record.get('solid'))
            if original.is_empty:
                continue
            if prepared_copper.covers(original):
                solid = original
            else:
                nearby = [copper_parts[int(index)] for index in copper_index.query(original)]
                solid = _polygonal(original.intersection(unary_union(nearby)))
            if solid.is_empty:
                continue
            follow = record.get('follow')
            kind = 'unknown'
            if aperture.get('type') == 'REG':
                if follow is None or isinstance(follow, Polygon) or (
                        isinstance(follow, LineString) and follow.is_ring):
                    kind = 'pour'
            elif isinstance(follow, Point):
                kind = 'pad'
            elif isinstance(follow, LineString) and follow.length > 0:
                kind = 'track'
            width = _width(aperture, original)
            circular = kind == 'pad' and aperture.get('type') == 'C'
            result.append(Feature((apid, index), kind, solid,
                                  follow if isinstance(follow, BaseGeometry) else None,
                                  width, circular))
            represented.append(solid)

    represented_union = unary_union(represented)
    remainder = _polygonal(copper.difference(represented_union))
    if not remainder.is_empty:
        synthetic = '__teardrops_unknown__'
        while synthetic in (tools or {}):
            synthetic += '_'
        parts = [remainder] if isinstance(remainder, Polygon) else list(remainder.geoms)
        if represented:
            band = prep(represented_union.buffer(_edge_noise_tolerance(copper.bounds)))
            represented_islands = {index for index, part in enumerate(copper_parts)
                                   if part.intersects(represented_union)}
            kept = []
            for solid in parts:
                if band.covers(solid) and any(
                        int(index) in represented_islands
                        and copper_parts[int(index)].intersects(solid)
                        for index in copper_index.query(solid)):
                    continue
                kept.append(solid)
            parts = kept
        for index, solid in enumerate(parts):
            result.append(Feature((synthetic, index), 'unknown', solid, None, 0.0))
    return result
