import pytest
from shapely import box
from shapely.ops import unary_union


"""PADS ASCII importer safety net: one mirrored placed part, and malformed or unsafe files."""


def parse(text):
    from appParsers.ParsePADS import PADSParser
    return PADSParser(circle_steps=128).parse_text(text)


def board(body, units='METRIC'):
    return '!PADS-POWERPCB-V9.5-%s!\n*PCB*\nMAXIMUMLAYER 2\n%s\n*END*\n' % (units, body)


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



def test_unsafe_incomplete_and_unrelated_files_are_rejected(subtests):
    from appParsers.ParsePADS import PADSParseError
    cases = [
        ('*POUR*\nP saved-outline-only', 'pour'),
        ('*ROUTE*\n*SIGNAL* N\nU1.1 U2.1\n0 0 1 1 0', 'end'),
        ('*LINES*\nA COPPER 0 0 1 1\nCOPCLS 5 0 0 1\n0 0', 'truncated'),
        ('*PART*\nU1 MISSING 0 0 0 U N 0 -1 0 -1 0', 'part type'),
        ('*TEXT*\n0 0 0 1 1 0.1 N LEFT DOWN\nRegular PADS\nCOPPER', 'copper text'),
    ]
    for body, message in cases:
        with subtests.test(message):
            with pytest.raises(PADSParseError, match=message):
                parse(board(body))
    for text in ('Version 4\nSHEET 1 880 680', '*PADS-PCB*\n*END*', '!PADS-POWERPCB-V2024.2-METRIC!\n*END*'):
        with subtests.test(text[:20]):
            with pytest.raises(PADSParseError):
                parse(text)
    with subtests.test('no end marker'):
        with pytest.raises(PADSParseError, match='END'):
            parse(board('').replace('*END*', ''))
