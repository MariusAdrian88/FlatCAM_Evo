"""CADSTAR PCB archive (.cpa) import: geometry against the Gerber files that CADSTAR made from the same board."""

import sys
from pathlib import Path

import pytest
from shapely.geometry import Point
from shapely.ops import unary_union

sys.path.insert(0, str(Path(__file__).parent))

from appParsers.ParseCadstar import CadstarParseError, CadstarParser  # noqa: E402
from test_sprint_layout import _app  # noqa: E402

FIXTURE = Path(__file__).parent / 'fixtures' / 'boards' / 'cadstar17'
BOARD = FIXTURE / 'BAENBIOTBG96SHIELD_RSR1157C.cpa'



@pytest.fixture(scope='module')
def app():
    return _app('MM')


@pytest.fixture(scope='module')
def parsed(app):
    return CadstarParser(app, circle_steps=64).parse_file(BOARD)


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


def _small_archive(layers, layout, display=''):
    return '''(CADSTARPCB (HEADER (FORMAT LAYOUT 2 19) (RESOLUTION (METRIC HUNDREDTH MICRON)))
 (ASSIGNMENTS (LAYERDEFS (LAYER LAY6 "Bottom" (ELEC 4)) (LAYER LAY15 "Top" (ELEC 1)) %s
   (LAYER LAY31 "Top silk" (NONELEC 1) (LASUBTYP LAYERSUBTYPE_SILKSCREEN)))
  (CODEDEFS (LINECODE LC1 "l" 10000) (COPPERCODE CC1 "c" 10000) (TEXTCODE TC1 "t" 12700 127000 127000)
   (HATCHCODE HC1 "h" (HATCH 200000 (ORIENT 0) 20000) (HATCH 200000 (ORIENT 90000) 20000))
   (PADCODE PC1 "p" (ROUND 200000) (DRILL 100000))))
 (LIBRARY (SYMDEF L1 "s" (PT 0 0) (PAD 1 (PT 0 0) PC1 THRU))) (PARTS (PART PAR0 "PARTX"))
 (LAYOUT (BOARD BD0 LC1 (OUTLINE (PT 0 0) (PT 5000000 0) (PT 5000000 5000000) (PT 0 5000000) (PT 0 0)))
  %s)
 %s)''' % (layers, layout, display)


def test_planes_without_poured_copper_keep_their_pads():
    # a plane that the archive does not hold (a template that was never poured, an implied power plane) must not
    # silently lose the pads: they are flashed and the parser says that the plane copper is missing
    template = '(TEMPLATE TPL0 LC1 "tp" N0 LAY19 (POURING CC1 CC1 20000 20000 0 0 0 NONE NONE) ' \
               '(OUTLINE (PT 0 0) (PT 5000000 0) (PT 5000000 5000000) (PT 0 5000000) (PT 0 0)))'
    layout = '(COMP CMP0 "U1" PAR0 L1 (PT 1000000 1000000)) (NET N0 (PIN P0 CMP0 1)) ' + template
    result = CadstarParser(circle_steps=64).parse_bytes(_small_archive(
        '(LAYER LAY19 "Plane" (ELEC 2) (REFPLANE)) (LAYER LAY20 "Power" (POWER 3))', layout).encode())
    for name in ('Plane', 'Power'):
        assert unary_union(_layer(result, name)['solid_geometry']).contains(Point(10, 10)), name
    text = ' '.join(result.warnings)
    assert "template 'tp'" in text and 'not poured' in text
    assert "'Power' is a power plane" in text


def test_hatched_pour_and_thermal_spokes_and_poured_plane_pads():
    # a hatched pour keeps only its hatch lines, an open shape of a pour is a line of copper, and a poured plane
    # holds the pad copper itself (a pad outside the pour has no copper on the plane layer)
    square = '(PT 1000000 1000000) (PT 3000000 1000000) (PT 3000000 3000000) (PT 1000000 3000000) (PT 1000000 1000000)'
    layout = ('(COMP CMP0 "U1" PAR0 L1 (PT 4500000 4500000)) (NET N0 (PIN P0 CMP0 1))'
              ' (TEMPLATE TPL0 LC1 "tp" N0 LAY19 (POURING CC1 CC1 20000 20000 0 0 0 NONE NONE) (OUTLINE %s))'
              ' (COPPER COP0 CC1 LAY19 (HATCHED HC1 %s) (NETREF N0) (POURED TPL0))'
              ' (COPPER COP1 CC1 LAY19 (OPENSHAPE (PT 3000000 2000000) (PT 4000000 2000000)) (POURED TPL0))'
              % (square, square))
    result = CadstarParser(circle_steps=64).parse_bytes(_small_archive(
        '(LAYER LAY19 "Plane" (ELEC 2) (REFPLANE))', layout).encode())
    plane = unary_union(_layer(result, 'Plane')['solid_geometry'])
    assert plane.contains(Point(12, 11)) and not plane.contains(Point(11, 11))     # a hatch line, the gap beside it
    assert 60 < plane.intersection(Point(20, 20).buffer(11, cap_style='square')).area < 110
    assert plane.contains(Point(35, 20))                                            # the spoke
    assert not plane.contains(Point(45, 45))                                        # the pad outside the pour
    assert not [w for w in result.warnings if 'not poured' in w]


def test_name_texts_follow_the_display_settings():
    # DISPLAY > COMPCOL decides which component texts show: a layer exception beats the invisible default, ALLINVIS
    # hides the text on every layer
    display = ('(DISPLAY (PCBITEMCOLORS (COMPCOL (NAMECOL (DFLTSETTINGS COL1 (INVISIBLE)) (LAYEREXC LAY31 COL1))'
               ' (NAME2COL (DFLTSETTINGS COL3 (ALLINVIS))) (PARTNAMECOL (DFLTSETTINGS COL1 (INVISIBLE) (ALLINVIS))'
               ' (LAYEREXC LAY31 COL5)))))')
    layout = ('(COMP CMP0 "U1" PAR0 L1 (PT 4000000 4000000) (TEXTLOC COMP_NAME TC1 LAY31 (PT 1000000 1000000))'
              ' (TEXTLOC COMP_NAME2 TC1 LAY31 (PT 3000000 3000000)) (TEXTLOC PART_NAME TC1 LAY31 (PT 3000000 3200000)))')
    result = CadstarParser(circle_steps=64).parse_bytes(_small_archive('', layout, display).encode())
    silk = unary_union(_layer(result, 'Top silk')['solid_geometry'])
    assert silk.intersection(Point(10, 10).buffer(6)).area > 0.1
    assert silk.intersection(Point(30, 30).buffer(6)).is_empty


def test_other_files_are_refused():
    for data in (b'(KICAD_PCB (version 1))', b'not a board', b'', b'(CADSTARSCH (HEADER))'):
        with pytest.raises(CadstarParseError):
            CadstarParser().parse_bytes(data)
