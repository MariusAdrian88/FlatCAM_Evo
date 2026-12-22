"""CADSTAR PCB archive (.cpa) importer safety net: a small archive, and files that are not CADSTAR boards."""

import pytest
from shapely.geometry import Point
from shapely.ops import unary_union

from appParsers.ParseCadstar import CadstarParseError, CadstarParser


def _layer(parsed, name):
    return next(layer for layer in parsed.layers.values() if layer['name'] == name)


def test_mirrored_component_and_arc_track_in_a_small_archive():
    # a bottom side component swaps its pad to the bottom layer; a counter-clockwise arc track keeps its radius
    archive = '''(CADSTARPCB (HEADER (FORMAT LAYOUT 2 19) (RESOLUTION (METRIC HUNDREDTH MICRON)))
 (ASSIGNMENTS (LAYERDEFS
   (LAYER LAY6 "Bottom" (ELEC 2)) (LAYER LAY15 "Top" (ELEC 1)) (SWAPPAIR LAY6 LAY15))
  (CODEDEFS (LINECODE LC1 "l" 10000) (ROUTECODE W0 "w" 100000) (PADCODE PC1 "p" (ROUND 200000))))
 (LIBRARY (SYMDEF L1 "s" (PT 0 0) (PAD 1 (PT 0 0) PC1 TOP)))
 (LAYOUT (BOARD BD0 LC1 (OUTLINE (PT 0 0) (PT 5000000 0) (PT 5000000 5000000) (PT 0 5000000) (PT 0 0)))
  (COMP CMP0 "U1" PAR0 L1 (PT 1000000 1000000) (MIRROR))
  (NET N0 (CONN P0 P1 W0 (ROUTE LAY15 (PT 2000000 2000000) (ROUTEWIDTH 100000)
    (ACWARC (PT 2000000 3000000) (PT 3000000 3000000))))))
)'''
    result = CadstarParser(circle_steps=64).parse_bytes(archive.encode())
    bottom = unary_union(_layer(result, 'Bottom')['solid_geometry'])
    assert not unary_union(_layer(result, 'Top')['solid_geometry']).contains(Point(10, 10))
    assert bottom.contains(Point(10, 10))
    track = unary_union(_layer(result, 'Top')['solid_geometry'])
    # the arc leaves (20, 20) downwards to the right: its far end (30, 30) is on the track, its centre is not
    assert track.distance(Point(30, 30)) < 0.1
    assert track.distance(Point(20, 30)) > 5



def test_other_files_are_refused():
    for data in (b'(KICAD_PCB (version 1))', b'not a board', b'', b'(CADSTARSCH (HEADER))'):
        with pytest.raises(CadstarParseError):
            CadstarParser().parse_bytes(data)
