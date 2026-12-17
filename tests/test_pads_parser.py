import math
import struct

import pytest
from shapely import box, Point
from shapely.ops import unary_union


"""PADS manufacturing geometry, using real exports and focused in-memory records."""




def parse(text):
    from appParsers.ParsePADS import PADSParser
    return PADSParser(circle_steps=128).parse_text(text)


def board(body, units='METRIC'):
    return '!PADS-POWERPCB-V9.5-%s!\n*PCB*\nMAXIMUMLAYER 2\n%s\n*END*\n' % (units, body)


def test_reconstructed_pours_keep_foreign_clearance_voids_and_thermal_connections():
    result = parse(board('''DEFAULTCLEAR 0.4
THERLINEWID 0.3
*PARTDECAL*
D M 0 0 0 1 1 0 0
T0 0 0 0
PAD 0 3
-2 0 R 0.6 N
-1 0 R
0 0 R
*PARTTYPE*
P D UND 0 0 0 0
*PART*
H1 P 2 5 0 U N 0 -1 0 -1 0
*LINES*
B BOARD 0 0 1 1
CLOSED 5 0 0 0
0 0
10 0
10 10
0 10
0 0
K KEEPOUT 0 0 1 1
KPTCLS 5 0 0 1
3 7
4 7
4 8
3 8
3 7
C COPCUT 0 0 1 1
COPCUT 5 0 0 1
1 7
2 7
2 8
1 8
1 7
*VIA*
V 0.3 3
-2 2 R
-1 2 R
0 2 R
*ROUTE*
*SIGNAL* GND
U1.1 U2.1
2 2 1 0.2 0 V THERMAL
3 2 65 0.2 0
*SIGNAL* OTHER
U3.1 U4.1
5 -1 1 0.2 0
5 11 65 0.2 0
*POUR*
P POUROUT 0 0 1 0 P GND
POLY 5 0 0.2 1
0 0
10 0
10 10
0 10
0 0
Q POUROUT 5 5 1 0 Q GND
CIRCLE 2 0 0.2 2
-5 0
5 0'''))
    top, bottom = [pour['geometry'] for pour in result.pours]
    assert top.distance(box(4.9, 1, 5.1, 9)) >= 0.399
    assert top.covers(Point(3, 6))
    assert top.distance(Point(2, 5)) >= 0.699  # NPTH radius plus copper clearance
    assert not top.covers(Point(3.5, 7.5))  # keepout inside the connected island
    assert not top.covers(Point(1.5, 7.5))  # unassociated void only cuts new fill
    assert not top.covers(Point(8, 2))  # foreign track separates an unconnected island
    assert top.covers(Point(2, 3.1))  # a spoke connects the same-net via
    assert not top.covers(Point(2.8, 2.8))  # diagonal thermal gap
    assert bottom.covers(Point(3, 5)) and not bottom.covers(Point(0, 0))
    assert result.board_outline.covers(top) and result.board_outline.covers(bottom)


@pytest.mark.parametrize('reverse', [False, True])
def test_default_teardrop_is_regenerated_and_spans_short_collinear_segments(reverse):
    text = board('''*VIA*
V 0.3 3
-2 2 R
-1 2 R
0 2 R
*ROUTE*
*SIGNAL* N
U1.1 U2.1
0 0 1 0.2 0 V TEARDROP N 90 90
0.1 0 1 0.2 0
5 0 65 0.2 0''')
    if reverse:
        text = text.replace('0 0 1 0.2 0 V TEARDROP N 90 90\n0.1 0 1 0.2 0\n5 0 65 0.2 0',
                            '5 0 1 0.2 0\n0.1 0 1 0.2 0\n0 0 65 0.2 0 V TEARDROP P 90 90')
    result = parse(text)
    copper = unary_union(result.layers[1]['solid_geometry'])
    assert copper.covers(Point(1.1, 0.3))
    assert not copper.covers(Point(4, 0.3))
    # Default fields aren't interpreted as pad-diameter percentages.
    other = parse(text.replace('90 90', '10 10'))
    assert copper.symmetric_difference(unary_union(other.layers[1]['solid_geometry'])).area < 1e-9


def test_2005_named_silk_layers_and_finger_drill_without_corner_field():
    result = parse(board('''*PARTDECAL*
D M 0 0 1 1 1 0 0
OPEN 2 0.2 0
0 0
2 0
T0 0 0 0
PAD 0 3
-2 2 RF 0 4 1 0.5 N 90 3 0.5
-1 0 R
0 0 R
*PARTTYPE*
P D I UND 0 0 0 0 Y
*PART*
U1 P 10 20 90 U M 0 -1 0 -1 0
*MISC*
LAYER DATA
{
LAYER 22
{
LAYER_NAME Silkscreen Top
}
LAYER 25
{
LAYER_NAME Silkscreen Bottom
}
}''').replace('V9.5', 'V2005.0'))
    assert unary_union(result.layers[2]['solid_geometry']).symmetric_difference(box(9, 19, 11, 23)).area < 1e-9
    assert 25 in result.layers and result.layers[25]['name'] == 'Silkscreen Bottom'
    assert 26 not in result.layers and 27 not in result.layers
    slot = result.drill_groups['NPTH_1-2'][1]
    assert slot['tooldia'] == 0.5
    # Local slot offset (0, 0.5), rotated 90 and mirrored, places its centre at (10.5, 20).
    assert sorted(point.x for point in slot['slots'][0]) == pytest.approx([9.25, 11.75])
    assert [point.y for point in slot['slots'][0]] == pytest.approx([20, 20])


def test_2005_saved_copper_cutouts_route_arcs_and_via_drilling():
    result = parse(board('''*LINES*
A COPPER 0 0 2
COPCLS 5 0 1
0 0
5 0
5 5
0 5
0 0
COPCUT 5 0 1
1 1
4 1
4 4
1 4
1 1
*VIA*
V 0.5 3
-2 1 R
-1 1 R
0 1.5 S
*ROUTE*
*SIGNAL* N
U1.1 U2.1
12 0 1 0.2 0
10 0 1 0.2 4096 CCW
10 2 2 0.2 0 V
13 2 65 0.2 0''').replace('V9.5', 'V2005.0'))
    top = unary_union(result.layers[1]['solid_geometry'])
    assert top.covers(Point(0.5, 0.5))
    assert not top.covers(Point(2.5, 2.5))
    assert top.covers(Point(10 + 2 ** 0.5, 2 ** 0.5))
    assert not top.covers(Point(11, 1))
    assert unary_union(result.layers[2]['solid_geometry']).covers(Point(12, 2))
    tool = result.drill_groups['PTH_1-2'][1]
    assert tool['tooldia'] == 0.5
    assert len(tool['drills']) == 1 and tool['drills'][0].equals(Point(10, 2))


def test_2005_unsafe_artwork_is_not_silently_omitted():
    from appParsers.ParsePADS import PADSParseError
    body = '*TEXT*\n0 0 0 1 1 0.1 N LEFT DOWN\nRegular Unknown\nTOP COPPER'
    with pytest.raises(PADSParseError, match='font'):
        parse(board(body).replace('V9.5', 'V2005.0'))


@pytest.mark.parametrize(('units', 'length'), [('METRIC', '25.4'), ('BASIC', '38100000')])
def test_units_and_partial_routes(units, length):
    result = parse(board('*ROUTE*\n*SIGNAL* N\nU1.1 U2.1\n'
                         '0 0 1 0.1 0\n%s 0 0 0.1 0\n%s 10 65 0.1 0' % (length, length), units))
    follows = result.layers[1]['follow_geometry']
    assert len(follows) == 1
    assert follows[0].length == pytest.approx(25.4)


def test_mirrored_pad_offsets_slots_and_layer_stack():
    result = parse(board('''*PARTDECAL*
D M 0 0 0 1 1 0 0
T2 3 2 3 1
PAD 0 4
-2 2 RF 0 4 1 0 1 N 90 3 0.5
-1 0 R
0 0 R
26 2 RF 0 4 1 0
*PARTTYPE*
P D UND 0 0 0 0
*PART*
U1 P 10 20 90 U M 0 -1 0 -1 0'''))
    # PADS rotates before mirroring in the board frame (also checked against real JM3.54).
    copper = unary_union(result.layers[2]['solid_geometry'])
    assert copper.symmetric_difference(box(12, 21, 14, 25)).area < 1e-9
    assert 1 not in result.layers
    slot = result.drill_groups['NPTH_1-2'][1]['slots'][0]
    assert sorted(p.x for p in slot) == pytest.approx([12.5, 14.5])
    assert [p.y for p in slot] == pytest.approx([22, 22])
    assert 27 in result.layers  # explicit top silk pad is mirrored to bottom silk


def test_filled_copper_cutouts_are_local_to_their_item():
    result = parse(board('''*LINES*
A COPPER 0 0 2 1
COPCLS 5 0 0 1
0 0
5 0
5 5
0 5
0 0
COPCUT 5 0 0 1
1 1
4 1
4 4
1 4
1 1
B COPPER 0 0 1 1
COPCIR 2 0 0 1
2 2.5
3 2.5
C COPPER 0 0 2 1
COPCIR 2 0 0 1
10 2.5
12 2.5
COPCUT 5 0 0 1
11 0
13 0
13 5
11 5
11 0'''))
    copper = unary_union(result.layers[1]['solid_geometry'])
    assert copper.covers(Point(2.5, 2.5))
    assert not copper.covers(Point(1.5, 1.5))
    flashes = [r for t in result.layers[1]['tools'].values() for r in t['geometry']
               if isinstance(r.get('follow'), Point)]
    assert len(flashes) == 1
    assert flashes[0]['follow'].distance(Point(2.5, 2.5)) < 1e-12
    assert copper.covers(Point(10.5, 2.5))
    assert not copper.covers(Point(11.5, 2.5))
    from test_allegro_brd import export_layer
    exported, code = export_layer(result.layers[1], circle_steps=128)
    assert code.count('D03*') == 1  # the partially cut circle must not be restored by a flash
    assert unary_union(exported.solid_geometry).symmetric_difference(copper).area < 1e-5


def test_multilayer_defaults_and_blind_via_span():
    result = parse(board('''*PARTDECAL*
D M 0 0 0 1 1 0 0
T0 0 0 0 1
PAD 0 4
-2 1 R 0.5 P
-1 2 R
0 3 S 0
3 4 S 0
*PARTTYPE*
P D UND 0 0 0 0
*PART*
U1 P 0 0 0 U N 0 -1 0 -1 0
*VIA*
V 0.3 3 2 3
-2 0.8 R
-1 1 R
0 1.2 R
*ROUTE*
*SIGNAL* N
U1.1 U2.1
10 0 2 0.1 0 V
11 0 65 0.1 0''').replace('MAXIMUMLAYER 2', 'MAXIMUMLAYER 4'))
    for layer, area in ((1, 3.1416 / 4), (2, 3.1416), (3, 16), (4, 9)):
        pad = unary_union(result.layers[layer]['solid_geometry']).intersection(box(-3, -3, 3, 3))
        assert pad.area == pytest.approx(area, rel=0.002)
    assert result.drill_groups['PTH_2-3'][1]['tooldia'] == pytest.approx(0.3)
    assert not unary_union(result.layers[1]['solid_geometry']).covers(Point(10, 0))


@pytest.mark.parametrize('corner', [0.2, -0.2])
def test_rounded_and_chamfered_finger_pads(corner):
    result = parse(board('''*PARTDECAL*
D M 0 0 0 1 1 0 0
T0 0 0 0 1
PAD 0 3
-2 2 RF 0 4 0 %s 0 P
-1 0 R
0 0 R
*PARTTYPE*
P D UND 0 0 0 0
*PART*
U1 P 0 0 0 U N 0 -1 0 -1 0''' % corner))
    expected = 8 - ((4 - math.pi) if corner > 0 else 2) * corner ** 2
    assert unary_union(result.layers[1]['solid_geometry']).area == pytest.approx(expected, abs=0.0001)
    flashes = [r for t in result.layers[1]['tools'].values() if t['type'] == 'AB' for r in t['geometry']]
    assert len(flashes) == 1
    assert flashes[0]['follow'].equals(Point(0, 0))
    assert flashes[0]['solid'].equals(unary_union(result.layers[1]['solid_geometry']))
    from test_allegro_brd import export_layer
    exported, code = export_layer(result.layers[1], units='IN')
    assert code.count('D03*') == 1
    assert unary_union(exported.solid_geometry).symmetric_difference(flashes[0]['solid']).area < 0.0001


@pytest.mark.parametrize(('body', 'message'), [
    ('*POUR*\nP saved-outline-only', 'pour'),
    ('*ROUTE*\n*SIGNAL* N\nU1.1 U2.1\n0 0 1 1 0', 'end'),
    ('*LINES*\nA COPPER 0 0 1 1\nCOPCLS 5 0 0 1\n0 0', 'truncated'),
    ('*PART*\nU1 MISSING 0 0 0 U N 0 -1 0 -1 0', 'part type'),
    ('*TEXT*\n0 0 0 1 1 0.1 N LEFT DOWN\nRegular PADS\nCOPPER', 'copper text'),
])
def test_unsafe_or_incomplete_geometry_is_rejected(body, message):
    from appParsers.ParsePADS import PADSParseError
    with pytest.raises(PADSParseError, match=message):
        parse(board(body))


def test_native_binary_and_unrelated_asc_are_not_ascii_boards():
    from appParsers.ParsePADS import PADSParser, PADSParseError
    for text in ('Version 4\nSHEET 1 880 680', '*PADS-PCB*\n*END*',
                 '!PADS-POWERPCB-V2024.2-METRIC!\n*END*'):
        with pytest.raises(PADSParseError):
            parse(text)
    with pytest.raises(PADSParseError, match='END'):
        parse(board('').replace('*END*', ''))


def parameters_offset(reader):
    return reader.sections[3]['offset'] + reader.sections[1]['size'] - 12


def _shape_byte(reader, shape):
    """Offset of the shape code of the first padstack pad row that has this shape (or any row of the first
    referenced padstack when shape is None)."""
    base = reader.sections[4]['offset'] - 28
    layer_base = base + reader.sections[4]['size'] + 24
    for decal in reader.decals:
        for index in decal['stacks'].values():
            stack = reader.padstacks[index]
            start = struct.unpack_from('<I', reader.data, base + index * 64 + 52)[0]
            for k, layer in enumerate(stack['layers']):
                if shape is None or layer['shape'] == shape:
                    return layer_base + (start + k) * 24 + (24 if reader.version == 0x2027 else 0) + 1
    raise AssertionError('no pad row found')


ROMANSIM = 'Regular <Romansim Stroke Font>'


def label_board(decal_labels, parts, part_labels=None):
    """One label-only decal D (labels given as (visible, x, y, layer, attribute)) and its parts."""
    def record(label):
        visible, x, y, layer, attribute = label
        return '%s %s %s 0 %d 2 0.2 N CENTER CENTER\n%s\n%s' % (visible, x, y, layer, ROMANSIM, attribute)
    text = '*PARTDECAL*\nD M 0 0 0 0 0 0 %d\n%s\n*PARTTYPE*\nP D UND 0 0 0 0\n*PART*\n' % (
        len(decal_labels), '\n'.join(record(label) for label in decal_labels))
    for reference, x, y, mirror in parts:
        own = (part_labels or {}).get(reference, [])
        text += '%s P %s %s 0 U %s 0 -1 0 -1 %d\n%s\n' % (
            reference, x, y, mirror, len(own), '\n'.join(record(label) for label in own))
    return board(text)


def copper(result):
    return [p for layer in result.copper_layers for p in result.layers.get(layer, {}).get('solid_geometry', [])]


def layer_bounds(result, layer):
    return unary_union(result.layers[layer]['solid_geometry']).bounds


def test_ref_des_label_is_drawn_near_each_placed_part_on_its_side():
    result = parse(label_board([('VALUE', 0, 5, 1, 'Ref.Des.')],
                               [('U1', 10, 20, 'N'), ('U2', -10, 20, 'M')]))
    # A copper label is silkscreen: layer 1 -> top silkscreen 26, mirrored to the bottom -> 27.
    top, bottom = layer_bounds(result, 26), layer_bounds(result, 27)
    assert 8.5 < top[0] and top[2] < 11.5 and 24 < top[1] and top[3] < 26.5
    assert -11.5 < bottom[0] and bottom[2] < -8.5 and 24 < bottom[1] and bottom[3] < 26.5
    assert not copper(result)
    assert any('silkscreen' in warning for warning in result.warnings)


def test_invisible_label_draws_nothing_and_visibility_selects_name_or_value():
    labels = [('NONE', 0, 5, 1, 'Ref.Des.'), ('VALUE', 0, -5, 1, 'Ref.Des.')]
    top = layer_bounds(parse(label_board(labels, [('U1', 0, 20, 'N')])), 26)
    assert top[3] < 16
    widths = {}
    for visible in ('VALUE', 'NAME', 'BOTH'):
        bounds = layer_bounds(parse(label_board([(visible, 0, 0, 1, 'Ref.Des.')], [('U1', 0, 0, 'N')])), 26)
        widths[visible] = bounds[2] - bounds[0]
    assert widths['VALUE'] < widths['NAME'] < widths['BOTH']
