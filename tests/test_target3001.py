"""TARGET 3001! importer safety net: stroke text drawing, and damaged boards."""

import struct

import pytest


def test_umlauts_and_sharp_s_are_drawn_in_stroke_text():
    from appParsers.ParseTarget3001 import Target3001Parser, _Item

    parser = Target3001Parser(circle_steps=32)

    def shape(text):
        item = _Item(8, 0, 0, 0.0, 0.0, 21, {}, (text, 1000000, 500000, 0.0, 15, 0, 0, 0, 'DIN-ISO-ANSI'))
        return parser._text_shape(item)[0]

    for letter, base in (('ä', 'a'), ('ö', 'o'), ('ü', 'u'), ('Ä', 'A'), ('Ö', 'O'), ('Ü', 'U')):
        # The two dots sit above the base letter and nothing else moves.
        assert shape(letter).bounds[3] > shape(base).bounds[3] + 0.1, letter
        assert shape(letter).bounds[2] == pytest.approx(shape(base).bounds[2], abs=0.01), letter
    assert shape('ß').area > 0.2
    assert not parser._text_issues


def test_damaged_boards_raise_a_parse_error(subtests):
    from appParsers.ParseTarget3001 import Target3001ParseError, Target3001Parser

    header = (struct.pack('<I', Target3001Parser.TESTED_VERSIONS[0]) + struct.pack('<III', 0, 0, 0)
              + bytes(164 + 100 + 100 + 100 + 19) + b'\0')
    cases = [('empty file', b'', 'Truncated'),
             ('truncated header', header[:200], 'Truncated'),
             ('bad object list', header + b'\x07\0\0\0\0', 'Invalid TARGET object list'),
             ('no outline', header + b'\xff' * 4, 'no closed outline')]
    for name, data, message in cases:
        with subtests.test(name):
            parser = Target3001Parser(circle_steps=32)
            with pytest.raises(Target3001ParseError, match=message):
                parser.parse_bytes(data)
            assert parser.layers == {}
