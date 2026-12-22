import pytest
from shapely.geometry import box
from shapely.ops import unary_union

from appParsers.ParseEagleBrd import EagleBrdParseError, EagleBrdParser


"""Eagle .brd importer safety net: one through-hole board, and malformed files."""


LAYERS_XML = ('<layers><layer number="1" name="Top"/><layer number="16" name="Bottom"/>'
              '<layer number="20" name="Dimension"/><layer number="21" name="tPlace"/>'
              '<layer number="22" name="bPlace"/><layer number="25" name="tNames"/>'
              '<layer number="26" name="bNames"/><layer number="27" name="tValues"/>'
              '<layer number="29" name="tStop"/><layer number="30" name="bStop"/>'
              '<layer number="31" name="tCream"/><layer number="32" name="bCream"/>'
              '<layer number="45" name="Holes"/><layer number="51" name="tDocu"/></layers>')


def doc(plain='', libs='', rules='', elements='', signals='', version='9.6.2', layers=LAYERS_XML):
    return ('<?xml version="1.0" encoding="utf-8"?>\n<eagle version="%s"><drawing>%s<board>'
            '<designrules>%s</designrules><plain>%s</plain><libraries>%s</libraries>'
            '<elements>%s</elements><signals>%s</signals></board></drawing></eagle>'
            % (version, layers, rules, plain, libs, elements, signals))


def parse(text):
    return EagleBrdParser().parse_text(text)


def copper(parsed, name):
    return unary_union(parsed.layers[name]['solid_geometry'])


def rounded(values, digits=4):
    return [round(value, digits) for value in values]


def test_board_with_outline_pad_and_hole_has_its_copper_drills_and_outline():
    pad = '<pad name="1" x="0" y="0" drill="0.8" diameter="0.5" shape="round"/>'
    outline = ('<wire x1="0" y1="0" x2="20" y2="0" width="0" layer="20"/>'
               '<wire x1="20" y1="0" x2="20" y2="20" width="0" layer="20"/>'
               '<wire x1="20" y1="20" x2="0" y2="20" width="0" layer="20"/>'
               '<wire x1="0" y1="20" x2="0" y2="0" width="0" layer="20"/>')
    parsed = parse(doc(
        plain=outline + '<hole x="5" y="5" drill="3.2"/>',
        libs='<library name="l"><packages><package name="P">%s</package></packages></library>' % pad,
        elements='<element name="R1" library="l" package="P" value="" x="10" y="10"/>'))
    # drill 0.8 + 2 * clamp(0.25 * 0.8, 0.254, 0.508) = 1.308 mm copper on both sides
    assert rounded(copper(parsed, 'Top').bounds, 3) == [9.346, 9.346, 10.654, 10.654]
    assert rounded(copper(parsed, 'Bottom').bounds, 3) == [9.346, 9.346, 10.654, 10.654]
    assert rounded(copper(parsed, 'tStop').intersection(box(8, 8, 12, 12)).bounds, 2) == [9.24, 9.24, 10.76, 10.76]
    assert sorted(parsed.drill_groups) == ['NPTH', 'PTH']
    assert [(p.x, p.y) for tool in parsed.drill_groups['PTH'].values() for p in tool['drills']] == [(10.0, 10.0)]
    assert [(p.x, p.y) for tool in parsed.drill_groups['NPTH'].values() for p in tool['drills']] == [(5.0, 5.0)]
    assert rounded(parsed.board_outline.bounds) == [0.0, 0.0, 20.0, 20.0]


def test_malformed_and_foreign_files_are_parse_errors(subtests):
    for name, text, pattern in (('malformed xml', doc(plain='<wire x1="0" y1="0"'), 'Malformed XML'),
                                ('foreign root', '<?xml version="1.0"?><foo/>', 'Not an Eagle file')):
        with subtests.test(name):
            with pytest.raises(EagleBrdParseError, match=pattern):
                parse(text)
