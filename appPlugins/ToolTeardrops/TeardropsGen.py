"""Pure orchestration and Gerber record assembly for teardrops."""

from copy import deepcopy
from dataclasses import dataclass

from shapely.geometry import GeometryCollection
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from appParsers.gerber_export_plan import hole_free_parts, polygon_parts

from .TeardropsDetection import buried_track_keys, features
from .TeardropsPads import pad_candidates
from .TeardropsTracks import track_candidates
from .TeardropsClearance import resolve


@dataclass
class Result:
    tools: dict
    solid_geometry: list
    follow_geometry: list
    generated: int
    corrections: list
    conflicts: list


def _union(geometry):
    if isinstance(geometry, BaseGeometry):
        return geometry
    return unary_union([_union(part) for part in geometry]) if geometry else GeometryCollection()


def generate(tools, solid_geometry, drills, settings):
    """Return generated copper and independent records without changing the inputs."""
    detected = features(tools, solid_geometry)
    buried = buried_track_keys(detected)
    exposed = [feature for feature in detected if feature.key not in buried]
    candidates = list(pad_candidates(exposed, drills, settings))
    candidates.extend(track_candidates(exposed, settings))
    accepted, replacements, corrections, conflicts = resolve(detected, candidates)
    result_tools = deepcopy(tools)
    copper = _union(solid_geometry)
    regions = []
    removed = []

    def region_records(geometry, metadata=None):
        records = []
        for polygon in polygon_parts(_union(geometry)):
            for part in hole_free_parts(polygon):
                record = deepcopy(metadata) if metadata else {}
                record.pop('solid', None)
                record.pop('follow', None)
                record['solid'] = part
                record['follow'] = part.exterior
                records.append(record)
        return records

    for aperture_id, aperture in result_tools.items():
        records = []
        for index, record in enumerate(aperture.get('geometry', [])):
            key = (aperture_id, index)
            if key not in replacements:
                records.append(record)
                continue
            remaining = _union(replacements[key])
            original = record.get('solid')
            if original is not None:
                removed.append(original.difference(remaining))
            # Keep clear objects and all their metadata in their original aperture.
            if 'clear' in record:
                clear_record = deepcopy(record)
                clear_record.pop('solid', None)
                clear_record.pop('follow', None)
                records.append(clear_record)
            metadata = {name: value for name, value in record.items()
                        if name not in ('solid', 'follow', 'clear')}
            regions.extend(region_records(remaining, metadata))
        if 'geometry' in aperture:
            aperture['geometry'] = records

    additions = []
    sequence = max((record.get('seq', -1) for aperture in tools.values()
                    for record in aperture.get('geometry', [])
                    if isinstance(record.get('seq'), (int, float))), default=-1)
    for candidate in accepted:
        additions.append(candidate.shape)
        for record in region_records(candidate.shape):
            sequence += 1
            record['seq'] = sequence
            regions.append(record)

    if regions:
        # Integer zero is the exporter's reserved region aperture.
        region_aperture = result_tools.setdefault(0, {'type': 'REG', 'size': 0.0, 'geometry': []})
        region_aperture.setdefault('geometry', []).extend(regions)
    if removed:
        copper = copper.difference(unary_union(removed))
    if additions:
        copper = unary_union([copper] + additions)
    follows = [record['follow'] for aperture in result_tools.values()
               for record in aperture.get('geometry', [])
               if 'follow' in record and 'solid' in record]
    return Result(result_tools, polygon_parts(copper), follows, len(accepted),
                  list(corrections), list(conflicts))
