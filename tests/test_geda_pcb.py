import math
from collections import Counter
import unittest

from shapely.ops import unary_union

from appParsers.ParseGedaPcb import GedaPcbParser, GedaPcbParseError

"""gEDA PCB importer safety net: pads, vias, masks and drills of one board, and malformed boards."""

MIL = 0.0254


def board(body, extra=''):
    return '\n'.join(['PCB["test" 4000.00mil 2000.00mil]', 'Groups("1,c:2,s")', extra,
                      'Layer(1 "top")', '(', body, ')',
                      'Layer(2 "bottom")', '(', ')']) + '\n'


def copper(parsed, name):
    return unary_union(parsed.layers[name]['solid_geometry'])


def drills(parsed, group):
    return Counter(round(tool['tooldia'], 4) for tool in parsed.drill_groups.get(group, {}).values()
                   for _ in tool['drills'])



class TestGedaImport(unittest.TestCase):
    def test_pads_vias_masks_and_drills(self):
        parsed = GedaPcbParser(circle_steps=64).parse_text(board('', extra='\n'.join([
            'Element["" "R" "R1" "" 1000.00mil 1000.00mil 0.0000 0.0000 0 100 ""]',
            '(',
            '  Pad[0.0000 0.0000 100.00mil 0.0000 40.00mil 10.00mil 50.00mil "1" "1" "square"]',
            ')',
            'Via[2000.00mil 1000.00mil 60.00mil 10.00mil 70.00mil 30.00mil "" ""]',
            'Via[3000.00mil 1000.00mil 120.00mil 10.00mil 140.00mil 80.00mil "" "hole"]',
        ])))
        pad_area = (140 * 40) * MIL ** 2
        via_area = math.pi * (60 * MIL / 2) ** 2
        self.assertAlmostEqual(copper(parsed, 'Top').area, pad_area + via_area, delta=0.15)
        self.assertAlmostEqual(copper(parsed, 'Bottom').area, via_area, delta=0.15)
        mask_pad = (150 * 50) * MIL ** 2
        mask_vias = math.pi * (70 * MIL / 2) ** 2 + math.pi * (140 * MIL / 2) ** 2
        self.assertAlmostEqual(copper(parsed, 'TopMask').area - copper(parsed, 'BottomMask').area,
                               mask_pad, delta=0.15)
        self.assertAlmostEqual(copper(parsed, 'TopMask').area, mask_pad + mask_vias, delta=0.15)
        self.assertAlmostEqual(copper(parsed, 'TopPaste').area, pad_area, delta=0.15)
        self.assertNotIn('BottomPaste', parsed.layers)
        self.assertEqual(drills(parsed, 'PTH_1-2'), Counter({round(30 * MIL, 4): 1}))
        self.assertEqual(drills(parsed, 'NPTH_1-2'), Counter({round(80 * MIL, 4): 1}))



class TestGedaValidation(unittest.TestCase):
    def test_malformed_board_is_rejected(self):
        # A file that does not start with a PCB record, a truncated board and a stray
        # closing delimiter are all refused instead of producing a partial board.
        with self.assertRaisesRegex(GedaPcbParseError, 'PCB'):
            GedaPcbParser().parse_text('hello world\n')
        with self.assertRaises(GedaPcbParseError):
            GedaPcbParser().parse_text(
                'PCB["test" 4000.00mil 2000.00mil]\nLayer(1 "top")\n(\n'
                'Line[0 0 100 0 10 0 ""]')
        with self.assertRaises(GedaPcbParseError):
            GedaPcbParser().parse_text('PCB["test" 4000.00mil 2000.00mil]\n)')
        # absurd nesting is a parse error, not a RecursionError
        for deep in ('[' * 5000, '(' * 5000, 'A(' * 5000):
            with self.assertRaisesRegex(GedaPcbParseError, '(?i)nesting too deep'):
                GedaPcbParser().parse_text('PCB["test" 4000.00mil 2000.00mil]\n' + deep)
