import math
import re
import tempfile
import time
from collections import Counter
from pathlib import Path
import unittest

import pytest
from shapely.geometry import Point, box
from shapely.ops import unary_union

from appParsers.ParseGedaPcb import GedaPcbParser, GedaPcbParseError

MIL = 0.0254
CMIL = 0.000254
GEDA = Path(__file__).parent / 'fixtures' / 'boards' / 'geda'
FIXTURE = GEDA / 'ayab_rs.pcb'
SECOND = GEDA / '2nd' / 'v2.pcb'

# A small native gEDA font so the synthetic boards carry the Symbol/SymbolLine records the
# fixtures embed. The shapes are copied from the fixture font: 'A' is 30.48 mil wide with a
# crossbar, 'I' is 10 mil wide with a top and bottom serif.
FONT = '\n'.join([
    "Symbol[' ' 18.00mil]", '(', ')',
    "Symbol['A' 12.00mil]", '(',
    '  SymbolLine[0.0000 10.00mil 15.24mil 50.00mil 8.00mil]',
    '  SymbolLine[15.24mil 10.00mil 30.48mil 50.00mil 8.00mil]',
    '  SymbolLine[5.72mil 36.67mil 24.77mil 36.67mil 8.00mil]',
    ')',
    "Symbol['I' 12.00mil]", '(',
    '  SymbolLine[0.0000 10.00mil 10.00mil 10.00mil 8.00mil]',
    '  SymbolLine[5.00mil 10.00mil 5.00mil 50.00mil 8.00mil]',
    '  SymbolLine[0.0000 50.00mil 10.00mil 50.00mil 8.00mil]',
    ')',
])
NO_CLAMP = 'DRC[0 0 0 0 0 0]'


def board(body, extra=''):
    return '\n'.join(['PCB["test" 4000.00mil 2000.00mil]', 'Groups("1,c:2,s")', extra,
                      'Layer(1 "top")', '(', body, ')',
                      'Layer(2 "bottom")', '(', ')']) + '\n'


def text_board(body, extra='', flags='nameonpcb'):
    return board(body, extra='\n'.join([NO_CLAMP, 'Flags("%s")' % flags, FONT, extra]))


def copper(parsed, name):
    return unary_union(parsed.layers[name]['solid_geometry'])


def drills(parsed, group):
    return Counter(round(tool['tooldia'], 4) for tool in parsed.drill_groups.get(group, {}).values()
                   for _ in tool['drills'])


def read_cnc(path):
    """Holes of a gEDA Excellon export as (diameter_mm, x_mm, y_mm), in the board frame."""
    diameters, tool, holes = {}, None, []
    for line in path.read_text().splitlines():
        match = re.match(r'T(\d+)C([\d.]+)', line)
        if match:
            diameters[match.group(1)] = float(match.group(2)) * 25.4
            continue
        match = re.match(r'T(\d+)$', line)
        if match:
            tool = match.group(1)
            continue
        match = re.match(r'X(\d+)Y(\d+)', line)
        if match and tool:
            x = int(match.group(1)) / 1e4 * 25.4
            y = int(match.group(2)) / 1e4 * 25.4
            # the gEDA drill export already uses the Y-up CAM frame of the parser output
            holes.append((diameters[tool], x, y))
    return holes


def reference(path):
    from appParsers.ParseGerber import Gerber
    from tests.helpers_objects import make_app_0b

    gerber = Gerber(make_app_0b(), steps_per_circle=64)
    assert gerber.parse_file(str(path)) != 'fail', path
    if gerber.units.upper() != 'MM':
        gerber.convert_units('MM')
    return unary_union(gerber.solid_geometry)


def overlap(mine, expected):
    intersection = mine.intersection(expected).area
    union = mine.area + expected.area - intersection
    return intersection / union if union else 1.0


class TestGedaGeometry(unittest.TestCase):
    def test_arc_uses_radius_and_geda_angular_convention(self):
        # Arc[X Y RadiusX RadiusY ... StartAngle DeltaAngle]: Width/Height run from the centre to the
        # edge, 0 degrees points left and a positive delta sweeps counter-clockwise.
        parsed = GedaPcbParser(circle_steps=64).parse_text(board(
            'Arc[2000.00mil 1000.00mil 200.00mil 200.00mil 10.00mil 10.00mil 0 180 ""]'))
        solid = copper(parsed, 'Top')
        centre_x, centre_y, radius = 2000 * MIL, (2000 - 1000) * MIL, 200 * MIL
        self.assertTrue(solid.contains(Point(centre_x - radius, centre_y)))   # start, points left
        self.assertTrue(solid.contains(Point(centre_x + radius, centre_y)))   # 180 degree end
        self.assertTrue(solid.contains(Point(centre_x, centre_y - radius)))   # swept lower half
        self.assertGreater(solid.distance(Point(centre_x, centre_y + radius)), radius / 2.0)
        min_x, min_y, max_x, _ = solid.bounds
        self.assertAlmostEqual(max_x - min_x, 2 * radius + 10 * MIL, delta=0.05)
        self.assertAlmostEqual(min_y, centre_y - radius - 10 * MIL / 2.0, delta=0.05)

    def test_polygon_hole_is_cut_out(self):
        # A Hole contour is negative copper; the legacy parenthesis point syntax is read too.
        modern = GedaPcbParser(circle_steps=64).parse_text(board(
            'Polygon("")\n'
            '(\n'
            '  [1000.00mil 1000.00mil] [2000.00mil 1000.00mil] '
            '[2000.00mil 1500.00mil] [1000.00mil 1500.00mil]\n'
            '  Hole ( [1300.00mil 1100.00mil] [1700.00mil 1100.00mil] '
            '[1700.00mil 1400.00mil] [1300.00mil 1400.00mil] )\n'
            ')'))
        legacy = GedaPcbParser(circle_steps=64).parse_text('\n'.join([
            'PCB("test" 4000 2000)', 'Layer(1 "top")', '(',
            'Polygon() (',
            '  (1000 1000) (2000 1000) (2000 1500) (1000 1500)',
            '  Hole ( (1300 1100) (1700 1100) (1700 1400) (1300 1400) )',
            ')', ')']))
        expected = (1000 * 500 - 400 * 300) * MIL ** 2
        for parsed in (modern, legacy):
            solid = copper(parsed, 'Top')
            self.assertAlmostEqual(solid.area, expected, delta=0.01)
            self.assertFalse(solid.contains(Point(1500 * MIL, (2000 - 1250) * MIL)))
            self.assertTrue(solid.contains(Point(1100 * MIL, (2000 - 1250) * MIL)))

    def test_clear_polygon_clears_traces_and_pads_and_keeps_thermal_spokes(self):
        # A clearline trace inside a clearpoly pour gets a clearance gap, not solid copper.
        parsed = GedaPcbParser(circle_steps=64).parse_text(board(
            'Polygon("clearpoly")\n'
            '(\n'
            '  [1000.00mil 1000.00mil] [2000.00mil 1000.00mil] '
            '[2000.00mil 1500.00mil] [1000.00mil 1500.00mil]\n'
            ')\n'
            'Line[1200.00mil 1250.00mil 1800.00mil 1250.00mil 20.00mil 10.00mil "clearline"]'))
        solid = copper(parsed, 'Top')
        self.assertTrue(solid.contains(Point(1500 * MIL, (2000 - 1250) * MIL)))   # trace copper
        self.assertFalse(solid.contains(Point(1500 * MIL, (2000 - 1264) * MIL)))  # clearance gap
        self.assertTrue(solid.contains(Point(1500 * MIL, (2000 - 1267) * MIL)))   # gEDA's half gap
        self.assertTrue(solid.contains(Point(1500 * MIL, (2000 - 1276) * MIL)))   # pour past gap

        # gEDA's clearpoly also clears SMD pads whose clearance is non-zero.
        element = '\n'.join([
            'Element["" "R" "R1" "" 1300.00mil 1200.00mil 0 0 0 100 ""]',
            '(',
            '  Pad[0 0 0 0 100.00mil 20.00mil 0 "1" "1" "square"]',
            ')'])
        parsed = GedaPcbParser(circle_steps=64).parse_text(board(
            'Polygon("clearpoly")\n'
            '(\n'
            '  [1000.00mil 1000.00mil] [2000.00mil 1000.00mil] '
            '[2000.00mil 1500.00mil] [1000.00mil 1500.00mil]\n'
            ')', extra=element))
        solid = copper(parsed, 'Top')
        self.assertTrue(solid.contains(Point(1300 * MIL, (2000 - 1200) * MIL)))   # pad copper
        self.assertFalse(solid.contains(Point(1355 * MIL, (2000 - 1200) * MIL)))  # clearance gap
        self.assertTrue(solid.contains(Point(1365 * MIL, (2000 - 1200) * MIL)))   # pour past gap

        # A thermal pin keeps four fingers through the clearance ring instead of an error.
        element = '\n'.join([
            'Element["" "R" "R1" "" 1300.00mil 1200.00mil 0 0 0 100 ""]',
            '(',
            '  Pin[0 0 60.00mil 20.00mil 70.00mil 30.00mil "1" "1" "usetherm"]',
            ')'])
        parsed = GedaPcbParser(circle_steps=64).parse_text(board(
            'Polygon("clearpoly")\n'
            '(\n'
            '  [1000.00mil 1000.00mil] [2000.00mil 1000.00mil] '
            '[2000.00mil 1500.00mil] [1000.00mil 1500.00mil]\n'
            ')', extra=element))
        solid = copper(parsed, 'Top')
        centre = Point(1300 * MIL, (2000 - 1200) * MIL)
        # 36 mil from the centre: inside the ring, on the diagonal spoke but not its empty quadrant.
        spoke = Point((1300 + 36 / math.sqrt(2)) * MIL,
                      (2000 - 1200 + 36 / math.sqrt(2)) * MIL)
        gap = Point((1300 + 36) * MIL, (2000 - 1200) * MIL)
        self.assertTrue(solid.contains(spoke))
        self.assertFalse(solid.contains(gap))
        self.assertTrue(solid.contains(centre))

    def test_polygon_fills_keep_islands_and_small_polygons(self):
        # fullpoly keeps every island split off by a clearance, and a fill smaller than
        # PolyArea is still kept for the polygon itself.
        pour = ('Polygon("clearpoly,fullpoly")\n'
                '(\n'
                '  [1000.00mil 1000.00mil] [2000.00mil 1000.00mil] '
                '[2000.00mil 1500.00mil] [1000.00mil 1500.00mil]\n'
                ')\n'
                'Line[1500.00mil 900.00mil 1500.00mil 1600.00mil 10.00mil 10.00mil "clearline"]')
        full = GedaPcbParser(circle_steps=64).parse_text(board(pour))
        biggest = GedaPcbParser(circle_steps=64).parse_text(board(pour.replace(',fullpoly', '')))
        self.assertGreater(copper(full, 'Top').area, copper(biggest, 'Top').area * 1.5)

        small = ('Polygon("clearpoly")\n'
                 '(\n'
                 '  [1000.00mil 1000.00mil] [1100.00mil 1000.00mil] '
                 '[1100.00mil 1100.00mil] [1000.00mil 1100.00mil]\n'
                 ')')
        parsed = GedaPcbParser(circle_steps=64).parse_text(board(small, extra='PolyArea[400000000]'))
        self.assertTrue(copper(parsed, 'Top').contains(Point(1050 * MIL, (2000 - 1050) * MIL)))

    def test_octagon_pin_shape(self):
        element = '\n'.join([
            'Element["" "R" "R1" "" 1000.00mil 1000.00mil 0 0 0 100 ""]',
            '(',
            '  Pin[0 0 100.00mil 0 0 0 "1" "1" "octagon"]',
            ')'])
        parsed = GedaPcbParser(circle_steps=64).parse_text(board('', extra=element))
        solid = copper(parsed, 'Top')
        radius = 50 * MIL
        expected = 8 * radius * radius * (math.sqrt(2) - 1)
        self.assertAlmostEqual(solid.area, expected, delta=expected * 0.01)
        self.assertGreater(solid.area, math.pi * radius * radius * 1.04)   # not a circle
        for actual, expected_bound in zip(solid.bounds, (950 * MIL, 950 * MIL, 1050 * MIL, 1050 * MIL)):
            self.assertAlmostEqual(actual, expected_bound, places=5)

    def test_board_outline_area_keeps_cutouts(self):
        def rectangle(x1, y1, x2, y2):
            return '\n'.join([
                'Line[%s %s %s %s 10.00mil 0 ""]' % (x1, y1, x2, y1),
                'Line[%s %s %s %s 10.00mil 0 ""]' % (x2, y1, x2, y2),
                'Line[%s %s %s %s 10.00mil 0 ""]' % (x2, y2, x1, y2),
                'Line[%s %s %s %s 10.00mil 0 ""]' % (x1, y2, x1, y1)])

        text = '\n'.join([
            'PCB["test" 4000.00mil 2000.00mil]',
            'Groups("1,c:2,s")',
            'Layer(1 "top")', '(', ')',
            'Layer(2 "bottom")', '(', ')',
            'Layer(7 "outline")', '(',
            rectangle('500.00mil', '500.00mil', '3500.00mil', '1500.00mil'),
            rectangle('1500.00mil', '800.00mil', '2500.00mil', '1200.00mil'),
            ')'])
        parsed = GedaPcbParser(circle_steps=64).parse_text(text)
        expected = (3000 * 1000 - 1000 * 400) * MIL ** 2
        self.assertAlmostEqual(parsed.board_outline.area, expected, delta=1.0)
        faces = getattr(parsed.board_outline, 'geoms', None)
        if faces is None:
            faces = [parsed.board_outline]
        self.assertTrue(any(getattr(face, 'interiors', ()) for face in faces))
        self.assertLess(copper(parsed, 'Outline').area, parsed.board_outline.area)

    def test_drawing_and_fabrication_layers_stay_distinct(self):
        # Layer types from the gEDA flags and names are drawing layers, never invented copper.
        parsed = GedaPcbParser(circle_steps=64).parse_text('\n'.join([
            'PCB["test" 4000.00mil 2000.00mil]',
            'Groups("1,c:2,s")',
            'Layer(1 "top")', '(', 'Line[100 100 200 100 10 0 ""]', ')',
            'Layer(2 "bottom")', '(', 'Line[100 200 200 200 10 0 ""]', ')',
            'Layer(3 "fab")', '(', 'Line[100 300 200 300 10 0 ""]', ')',
            'Layer(4 "assembly")', '(', 'Line[100 400 200 400 10 0 ""]', ')',
            'Layer(5 "documentation")', '(', 'Line[100 500 200 500 10 0 ""]', ')',
            'Layer(6 "mechanical")', '(', 'Line[100 600 200 600 10 0 ""]', ')',
            'Layer(7 "v-score")', '(', 'Line[100 700 200 700 10 0 ""]', ')',
        ]))
        self.assertEqual(parsed.copper_layers, ['Top', 'Bottom'])
        for key, name in (('Fabrication', 'fab'), ('Assembly', 'assembly'),
                          ('Documentation', 'documentation'),
                          ('Mechanical', 'mechanical'), ('VScore', 'v-score')):
            self.assertIn(key, parsed.layers)
            self.assertEqual(parsed.layers[key]['name'], name)
            self.assertTrue(copper(parsed, key).area > 0, key)

        # An explicit fab layer and the generated fabrication drawing are separate layers.
        parsed = GedaPcbParser(circle_steps=64).parse_text('\n'.join([
            'PCB["test" 4000.00mil 2000.00mil]',
            'Groups("1,c:2,s")',
            'Layer(1 "top")', '(', 'Line[0 0 2000 0 10 0 ""]', ')',
            'Layer(2 "bottom")', '(', ')',
            'Layer(8 "fab")', '(', 'Line[0.0000 1000.0000mil 100.0000mil 1000.0000mil 10.0000mil]', ')',
        ]))
        self.assertIn('Fabrication', parsed.layers)
        self.assertIn('FabricationDrawing', parsed.layers)
        self.assertEqual(parsed.layers['Fabrication']['name'], 'fab')
        self.assertEqual(parsed.layers['FabricationDrawing']['name'], 'Fabrication Drawing')
        explicit = copper(parsed, 'Fabrication')
        generated = copper(parsed, 'FabricationDrawing')
        self.assertGreater(explicit.intersection(box(0.0, 25.0, 2.0, 26.0)).area, 0.0)
        self.assertTrue(generated.intersection(box(0.5, 25.0, 2.0, 26.0)).is_empty)
        board_box = box(0.0, 0.0, 4000 * MIL, 2000 * MIL)
        self.assertTrue(generated.buffer(1e-4).covers(board_box.exterior))

    def test_thermal_style_is_layer_selective(self):
        # thermal(0+) puts a plus-shaped relief only on the top physical layer.
        pours = ('Polygon("clearpoly")\n(\n'
                 '  [1000.00mil 1000.00mil] [2000.00mil 1000.00mil] '
                 '[2000.00mil 1500.00mil] [1000.00mil 1500.00mil]\n'
                 ')\n')
        text = '\n'.join([
            'PCB["test" 4000.00mil 2000.00mil]',
            'Groups("1,c:2,s")',
            'Via[1300.00mil 1200.00mil 60.00mil 20.00mil 0 0 "" "thermal(0+)"]',
            'Layer(1 "top")', '(', pours, ')',
            'Layer(2 "bottom")', '(', pours, ')',
        ])
        parsed = GedaPcbParser(circle_steps=64).parse_text(text)
        spoke = Point((1300 + 36) * MIL, (2000 - 1200) * MIL)
        self.assertTrue(copper(parsed, 'Top').contains(spoke))    # plus spoke on top
        self.assertFalse(copper(parsed, 'Bottom').contains(spoke))  # plain clearance below

    def test_element_artwork_is_flipped_into_the_cam_frame(self):
        parsed = GedaPcbParser(circle_steps=64).parse_text(board('', extra='\n'.join([
            'Element["hidename" "R" "R1" "" 1000.00mil 1000.00mil 0 0 0 100 ""]',
            '(',
            '  ElementLine[0.0000 0.0000 0.0000 100.00mil 10.00mil]',
            '  ElementArc[0.0000 200.00mil 20.00mil 20.00mil 0 180 10.00mil]',
            ')',
        ])))
        height = 2000 * MIL
        line, arc = parsed.layers['TopSilk']['follow_geometry']
        self.assertAlmostEqual(line.bounds[1], height - 1100 * MIL, places=5)
        self.assertAlmostEqual(line.bounds[3], height - 1000 * MIL, places=5)
        self.assertAlmostEqual(arc.bounds[0], 1000 * MIL - 20 * MIL, places=5)
        self.assertAlmostEqual(arc.bounds[2], 1000 * MIL + 20 * MIL, places=5)
        self.assertAlmostEqual(arc.bounds[1], height - 1220 * MIL, places=5)
        self.assertAlmostEqual(arc.bounds[3], height - 1200 * MIL, places=5)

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

    def test_pad_and_pin_flags(self):
        parsed = GedaPcbParser(circle_steps=64).parse_text(board('', extra='\n'.join([
            'Element["" "R" "R1" "" 1000.00mil 1000.00mil 0 0 0 100 ""]',
            '(',
            '  Pad[0.0000 0.0000 100.00mil 0.0000 40.00mil 10.00mil 50.00mil "1" "1" "square"]',
            '  Pad[200.00mil 0.0000 300.00mil 0.0000 40.00mil 10.00mil 50.00mil "2" "2" "square,nopaste"]',
            '  Pad[400.00mil 0.0000 500.00mil 0.0000 40.00mil 10.00mil 50.00mil "3" "3" "square,edge2"]',
            '  Pin[600.00mil 0.0000 60.00mil 20.00mil 70.00mil 30.00mil "4" "4" "hole"]',
            ')',
        ])))
        pad_area = (140 * 40) * MIL ** 2
        # edge2 does not change the copper; nopaste drops the stencil opening; hole pins have no copper.
        self.assertAlmostEqual(copper(parsed, 'Top').area, 3 * pad_area, delta=0.05)
        self.assertAlmostEqual(copper(parsed, 'TopPaste').area, 2 * pad_area, delta=0.05)
        self.assertAlmostEqual(copper(parsed, 'TopMask').area,
                               3 * (150 * 50) * MIL ** 2 + math.pi * (70 * MIL / 2) ** 2, delta=0.2)
        self.assertEqual(drills(parsed, 'PTH_1-2'), Counter())
        self.assertEqual(drills(parsed, 'NPTH_1-2'), Counter({round(30 * MIL, 4): 1}))
        self.assertFalse(copper(parsed, 'Top').contains(Point((1000 + 600) * MIL, (2000 - 1000) * MIL)))

    def test_bottom_element_and_numeric_flag_masks(self):
        # An element marked onsolder puts its pads on the bottom copper and its artwork on bottom silk.
        element = '\n'.join([
            'Element["onsolder" "R" "R1" "" 1000.00mil 1000.00mil 0 0 0 100 ""]',
            '(',
            '  Pad[0 0 0 0 100.00mil 20.00mil 0 "1" "1" "square"]',
            '  ElementLine[0 0 100.00mil 0 10.00mil]',
            ')'])
        parsed = GedaPcbParser(circle_steps=64).parse_text(board('', extra=element))
        self.assertNotIn('Top', parsed.layers)
        self.assertIn('Bottom', parsed.layers)
        self.assertIn('BottomPaste', parsed.layers)
        self.assertIn('BottomSilk', parsed.layers)
        self.assertNotIn('TopSilk', parsed.layers)
        self.assertTrue(copper(parsed, 'Bottom').contains(Point(1000 * MIL, (2000 - 1000) * MIL)))

        # gEDA also saves flags as a numeric mask: 0x08 on a pin is an unplated hole.
        parsed = GedaPcbParser(circle_steps=64).parse_text(board('', extra='\n'.join([
            'Element["" "R" "R1" "" 1000.00mil 1000.00mil 0 0 0 100 ""]',
            '(',
            '  Pin[0.0000 0.0000 60.00mil 20.00mil 70.00mil 30.00mil "1" "1" 0x08]',
            ')',
        ])))
        self.assertNotIn('Top', parsed.layers)
        self.assertIn('TopMask', parsed.layers)
        self.assertEqual(drills(parsed, 'NPTH_1-2'), Counter({round(30 * MIL, 4): 1}))
        # 0x10000 is nopaste: the pad keeps its copper but gets no stencil opening.
        parsed = GedaPcbParser(circle_steps=64).parse_text(board('', extra='\n'.join([
            'Element["" "R" "R1" "" 1000.00mil 1000.00mil 0 0 0 100 ""]',
            '(',
            '  Pad[0.0000 0.0000 100.00mil 0.0000 40.00mil 10.00mil 50.00mil "1" "1" 0x10100]',
            ')',
        ])))
        self.assertGreater(copper(parsed, 'Top').area, 0.0)
        self.assertNotIn('TopPaste', parsed.layers)

    def test_bare_lengths_follow_each_record(self):
        modern = GedaPcbParser(circle_steps=64).parse_text(
            board('Line[1000 1000 2000 1000 100]'))
        line = modern.layers['Top']['follow_geometry'][0]
        self.assertAlmostEqual(line.bounds[0], 1000 * CMIL, places=6)
        self.assertAlmostEqual(line.bounds[2], 2000 * CMIL, places=6)
        self.assertAlmostEqual(line.bounds[1], 2000 * MIL - 1000 * CMIL, places=6)

        legacy = '\n'.join(['PCB("test" 4000 2000)', 'Layer(1 "top")', '(',
                            'Line(100 100 200 100 10)', ')'])
        old = GedaPcbParser(circle_steps=64).parse_text(legacy)
        line = old.layers['Top']['follow_geometry'][0]
        self.assertAlmostEqual(line.bounds[0], 100 * MIL, places=6)
        self.assertAlmostEqual(line.bounds[2], 200 * MIL, places=6)

        mixed = '\n'.join(['PCB["test" 4000.00mil 2000.00mil]', 'Groups("1,c:2,s")',
                           'Layer(1 "top")', '(', 'Line[1000 1000 2000 1000 100]',
                           'Line(100 100 200 100 10)', ')', 'Layer(2 "bottom")', '(', ')'])
        parsed = GedaPcbParser(circle_steps=64).parse_text(mixed)
        bracket, parenthesis = parsed.layers['Top']['follow_geometry']
        self.assertAlmostEqual(bracket.bounds[0], 1000 * CMIL, places=6)
        self.assertAlmostEqual(parenthesis.bounds[0], 100 * MIL, places=6)

    def test_layer_groups_decide_the_copper_sides(self):
        parsed = GedaPcbParser(circle_steps=64).parse_text('\n'.join([
            'PCB["test" 4000.00mil 2000.00mil]',
            'Groups("2,c:1,s")',
            'Layer(1 "back")',
            '(',
            '  Line[100.00mil 100.00mil 200.00mil 100.00mil 10.00mil 10.00mil ""]',
            ')',
            'Layer(2 "front")',
            '(',
            '  Line[300.00mil 100.00mil 400.00mil 100.00mil 10.00mil 10.00mil ""]',
            ')',
        ]))
        self.assertAlmostEqual(copper(parsed, 'Top').bounds[0], 300 * MIL, delta=0.2)
        self.assertAlmostEqual(copper(parsed, 'Bottom').bounds[2], 200 * MIL, delta=0.2)

    def test_native_font_glyphs_layout_scale_direction_and_fallback(self):
        def render(body):
            return GedaPcbParser(circle_steps=64).parse_text(text_board(body))

        single = render('Text[1000.00mil 1000.00mil 0 100 "I" ""]')
        self.assertEqual(len(single.layers['Top']['follow_geometry']), 3)  # serifs and stem
        bounds = copper(single, 'Top').bounds
        # 40 mil cap height plus the 4 mil stroke; the native cell is 10 mil wide.
        self.assertAlmostEqual(bounds[3] - bounds[1], 44 * MIL, delta=0.01)
        self.assertAlmostEqual(bounds[2] - bounds[0], 14 * MIL, delta=0.01)
        self.assertFalse(any('approximate' in warning.lower() for warning in single.warnings))

        wide = copper(render('Text[1000.00mil 1000.00mil 0 100 "AA" ""]'), 'Top')
        narrow = copper(render('Text[1000.00mil 1000.00mil 0 100 "II" ""]'), 'Top')
        self.assertGreater(wide.bounds[2] - wide.bounds[0],
                           narrow.bounds[2] - narrow.bounds[0] + 30 * MIL)

        def text_height(scale):
            parsed = GedaPcbParser(circle_steps=64).parse_text(
                text_board('Text[1000.00mil 1000.00mil 0 %d "IIII" ""]' % scale))
            bounds = copper(parsed, 'Top').bounds
            return bounds[3] - bounds[1]

        small, large = text_height(100), text_height(200)
        self.assertAlmostEqual(small, 44 * MIL, delta=0.01)
        self.assertAlmostEqual(large / small, 2.0, delta=0.01)

        def render_text(direction, flags='', layer='Top'):
            parsed = GedaPcbParser(circle_steps=64).parse_text(
                text_board('Text[1000.00mil 1000.00mil %d 100 "A" "%s"]' % (direction, flags)))
            return copper(parsed, layer)

        anchor_y = 2000 * MIL - 1000 * MIL
        flat = render_text(0)
        self.assertLess(flat.centroid.y, anchor_y)     # drawn below the top-left anchor
        up = render_text(1)
        self.assertGreater(up.bounds[2] - up.bounds[0], flat.bounds[2] - flat.bounds[0])
        self.assertLess(up.bounds[3] - up.bounds[1], flat.bounds[3] - flat.bounds[1])
        mirrored = render_text(0, 'onsolder', 'BottomSilk')
        self.assertGreater(mirrored.centroid.y, anchor_y)  # onsolder flips it above the anchor

        # A missing glyph becomes a box with a warning, and a board without Symbol records
        # falls back to gEDA's built-in default font instead of dropping its text.
        missing = GedaPcbParser(circle_steps=64).parse_text(
            text_board('Text[1000.00mil 1000.00mil 0 100 "Z" ""]'))
        self.assertGreater(copper(missing, 'Top').area, 0.0)
        self.assertTrue(any('Z' in warning for warning in missing.warnings))

        default = GedaPcbParser(circle_steps=64).parse_text(
            board('Text[1000.00mil 1000.00mil 0 100 "IIII" ""]'))
        self.assertGreater(copper(default, 'Top').area, 0.0)
        self.assertFalse(any('skipped' in warning for warning in default.warnings))

    def test_element_silk_labels(self):
        # nameonpcb draws the reference designator, hidename keeps it off the silk, and an
        # onsolder element mirrors the label onto the bottom silk.
        line = 'Line[100.00mil 100.00mil 200.00mil 100.00mil 10.00mil 0 ""]'
        element = 'Element["" "II" "A" "" 1000.00mil 1000.00mil 0.0000 0.0000 0 100 ""]'
        named = GedaPcbParser(circle_steps=64).parse_text(text_board(line, extra=element))
        self.assertEqual(len(named.layers['TopSilk']['follow_geometry']), 3)   # 'A'
        described = GedaPcbParser(circle_steps=64).parse_text(
            text_board(line, extra=element, flags='snappin'))
        self.assertEqual(len(described.layers['TopSilk']['follow_geometry']), 6)  # 'II'

        hidden = 'Element["hidename" "II" "A" "" 1000.00mil 1000.00mil 0.0000 0.0000 0 100 ""]'
        suppressed = GedaPcbParser(circle_steps=64).parse_text(text_board(line, extra=hidden))
        self.assertNotIn('TopSilk', suppressed.layers)

        bottom = 'Element["onsolder" "II" "A" "" 1000.00mil 1000.00mil 0.0000 0.0000 0 100 ""]'
        mirrored = GedaPcbParser(circle_steps=64).parse_text(text_board(line, extra=bottom))
        self.assertIn('BottomSilk', mirrored.layers)
        self.assertNotIn('TopSilk', mirrored.layers)
        self.assertGreater(copper(mirrored, 'BottomSilk').centroid.y, 2000 * MIL - 1000 * MIL)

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

    def test_input_variants_are_read(self):
        # quoted text does not change the record units
        parsed = GedaPcbParser(circle_steps=64).parse_text('\n'.join([
            'PCB["test" 4000.00mil 2000.00mil]', 'Groups("1,c:2,s")',
            'Layer(1 "top")', '(', 'Line[1000 1000 2000 1000 100]', ')',
            'Layer(9 "silk")', '(', 'Text[100 100 0 100 "PCB (" ""]', ')',
        ]))
        line = parsed.layers['Top']['follow_geometry'][0]
        self.assertAlmostEqual(line.bounds[0], 1000 * CMIL, places=6)
        self.assertAlmostEqual(line.bounds[2], 2000 * CMIL, places=6)

        # A header without a board size is accepted, and Text(X Y Direction "String" NFlags)
        # defaults the scale to 100%.
        parsed = GedaPcbParser(circle_steps=64).parse_text('\n'.join([
            'PCB("test")', 'Layer(1 "top")', '(', 'Line(100 100 200 100 10)', ')']))
        self.assertEqual((parsed.width, parsed.height), (0.0, 0.0))
        line = parsed.layers['Top']['follow_geometry'][0]
        self.assertAlmostEqual(line.bounds[0], 100 * MIL, places=6)

        parsed = GedaPcbParser(circle_steps=64).parse_text('\n'.join([
            'PCB("test" 4000 2000)', FONT, 'Layer(1 "top")', '(',
            'Text(1000 1000 0 "A" 0)', ')']))
        self.assertIn('Top', parsed.layers)
        self.assertEqual(len(parsed.layers['Top']['follow_geometry']), 3)
        self.assertTrue(copper(parsed, 'Top').area > 0)

        # The importer routes a BOM file to this parser, so the parser must read it.
        with tempfile.TemporaryDirectory() as folder:
            name = Path(folder) / 'bom.pcb'
            name.write_bytes(b'\xef\xbb\xbf' + board('Line[0 0 1000 0 100 0 ""]').encode())
            parsed = GedaPcbParser(circle_steps=64).parse_file(name)
        self.assertGreater(copper(parsed, 'Top').area, 0.0)

        # A pour over many clearline traces is cut once, not trace by trace: 4x the traces
        # must cost well under 5x (linear is at most 4x, a trace-by-trace cut is far above).
        def pour_seconds(columns):
            lines = ['Line[%d %d %d %d 1000 1000 "clearline"]'
                     % (x, y, x + 100000, y + 50000)
                     for y in range(10000, 10000 + 4 * 150000, 150000)
                     for x in range(10000, 10000 + columns * 150000, 150000)]
            pour = 'Polygon("clearpoly")\n([0 0] [20000000 0] [20000000 20000000] [0 20000000])'
            text = board('\n'.join(lines + [pour]))
            started = time.perf_counter()
            result = GedaPcbParser(circle_steps=16).parse_text(text)
            elapsed = time.perf_counter() - started
            self.assertGreater(copper(result, 'Top').area, 0.0)
            return elapsed

        pour_seconds(5)     # warm-up
        small = pour_seconds(40)
        large = pour_seconds(160)
        self.assertLess(large / small, 5.0)

        # Only a # outside a quoted string starts a comment.
        parsed = GedaPcbParser(circle_steps=64).parse_text(
            board('Text[0 0 0 100 "a\n# b" ""]\nLine[0 0 1000 0 100 0 ""]'))
        self.assertGreater(copper(parsed, 'Top').area, 0.0)


@pytest.mark.boards
class TestGedaFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parsed = GedaPcbParser(circle_steps=64).parse_file(str(FIXTURE))

    def test_layers_match_the_exported_gerbers(self):
        # The reference files are gEDA's own Gerber export of the same board, in the Y-up CAM frame.
        for layer, filename in (('Top', 'ayab_rs.top.gbr'), ('Bottom', 'ayab_rs.bottom.gbr'),
                                ('TopSilk', 'ayab_rs.topsilk.gbr'),
                                ('BottomSilk', 'ayab_rs.bottomsilk.gbr'),
                                ('TopMask', 'ayab_rs.topmask.gbr'),
                                ('BottomMask', 'ayab_rs.bottommask.gbr'),
                                ('TopPaste', 'ayab_rs.toppaste.gbr'),
                                ('Outline', 'ayab_rs.outline.gbr')):
            expected = reference(FIXTURE.parent / 'gerber' / filename)
            mine = copper(self.parsed, layer)
            # Text is now drawn with the embedded native font; the remaining difference is
            # the Gerber export's own stroke/polygon tessellation.
            threshold = 0.99 if 'Silk' in layer else 0.995
            self.assertGreater(overlap(mine, expected), threshold, layer)
            self.assertAlmostEqual(mine.area / expected.area, 1.0, delta=0.01, msg=layer)
            for actual, wanted in zip(mine.bounds, expected.bounds):
                self.assertAlmostEqual(actual, wanted, delta=0.05, msg=layer)

    def test_drills_match_the_exported_plated_and_unplated_files(self):
        gerbers = FIXTURE.parent / 'gerber'
        for group, filename in (('PTH_1-2', 'ayab_rs.plated-drill.cnc'),
                                ('NPTH_1-2', 'ayab_rs.unplated-drill.cnc')):
            expected = read_cnc(gerbers / filename)
            mine = [(tool['tooldia'], point.x, point.y)
                    for tool in self.parsed.drill_groups.get(group, {}).values()
                    for point in tool['drills']]
            self.assertEqual(len(mine), len(expected), group)
            used = set()
            for diameter, x, y in expected:
                candidates = [(max(abs(mx - x), abs(my - y)), index)
                              for index, (md, mx, my) in enumerate(mine)
                              if index not in used and abs(md - diameter) <= 0.02]
                self.assertTrue(candidates, '%s: no hole of %.4f mm near (%.3f, %.3f)' %
                                (group, diameter, x, y))
                distance, index = min(candidates)
                used.add(index)
                self.assertLessEqual(distance, 0.02, '%s: hole at (%.3f, %.3f) is %.4f mm off' %
                                     (group, x, y, distance))

    def test_fabrication_drawing_has_markers_chart_and_title(self):
        parsed = self.parsed
        self.assertEqual(parsed.layers['Fabrication']['name'], 'Fabrication Drawing')
        fab = copper(parsed, 'Fabrication')
        self.assertGreater(fab.area, 0.0)
        self.assertGreater(fab.bounds[3], parsed.height + 40.0)

        holes = [(tool['tooldia'], point)
                 for tools in parsed.drill_groups.values()
                 for tool in tools.values() for point in tool['drills']]
        self.assertEqual(len(holes), 202)
        for diameter, point in holes:
            marker = fab.intersection(box(point.x - 1.6, point.y - 1.6,
                                          point.x + 1.6, point.y + 1.6))
            self.assertFalse(marker.is_empty,
                             'no marker for the %0.4f mm drill at %0.3f, %0.3f'
                             % (diameter, point.x, point.y))

        # PrintFab rows run largest to smallest, one 150 mil row per plating branch.
        # (diameter, plated, unplated, symbol id, half width, half up, half down)
        rows = (
            (3.7592, 0, 6, 9, 0.9144, 0.9144, 0.9144),
            (3.175, 1, 0, 8, 0.6858, 0.6858, 0.6858),
            (2.794, 3, 0, 7, 0.6858, 0.6858, 0.6858),
            (2.3114, 0, 2, 6, 0.8890, 0.8890, 0.8890),
            (0.9652, 60, 0, 5, 0.7806, 0.4826, 0.8890),
            (0.9144, 71, 0, 4, 0.4826, 0.4826, 0.4826),
            (0.8951, 29, 0, 3, 0.2794, 0.2794, 0.2794),
            (0.8890, 9, 0, 2, 0.3810, 0.3810, 0.3810),
            (0.7620, 2, 0, 1, 0.4826, 0.4826, 0.4826),
            (0.5080, 19, 0, 0, 0.4284, 0.2794, 0.4826),
        )
        yoff = -150 * MIL
        for diameter, plated, unplated, symbol, half_width, half_up, half_down in rows:
            cy = parsed.height - (yoff + 37.5 * MIL)
            marker = fab.intersection(box(150 * MIL - 60 * MIL, cy - 60 * MIL,
                                          150 * MIL + 60 * MIL, cy + 60 * MIL))
            self.assertFalse(marker.is_empty, 'missing chart symbol %d' % symbol)
            bounds = marker.bounds
            self.assertAlmostEqual(max(150 * MIL - bounds[0], bounds[2] - 150 * MIL),
                                   half_width, delta=0.01, msg='symbol %d' % symbol)
            self.assertAlmostEqual(bounds[3] - cy, half_up, delta=0.01,
                                   msg='symbol %d' % symbol)
            self.assertAlmostEqual(cy - bounds[1], half_down, delta=0.01,
                                   msg='symbol %d' % symbol)

            anchor = parsed.height - yoff
            for x, width in ((450 * MIL, 10.0), (980 * MIL, 6.0),
                             (1350 * MIL if plated else 1400 * MIL, 8.0)):
                text = fab.intersection(box(x, anchor - 2.6, x + width, anchor - 0.2))
                self.assertFalse(text.is_empty,
                                 'missing chart text at x %.1f for a %0.4f mm drill'
                                 % (x, diameter))
            yoff -= 150 * MIL

        # Header, then the total summary one row below it.
        header = parsed.height - yoff
        for x in (0.0, 410 * MIL, 950 * MIL, 1300 * MIL):
            self.assertFalse(fab.intersection(box(x, header - 2.6, x + 16.0,
                                                  header - 0.2)).is_empty)
        summary = header - 150 * MIL
        self.assertFalse(fab.intersection(box(0.0, summary - 2.6, 45.0,
                                              summary - 0.2)).is_empty)

        # The saved board title is drawn; Date and Author are not invented.
        title = parsed.height + 600 * MIL
        self.assertFalse(fab.intersection(box(2000 * MIL, title - 2.6,
                                              2000 * MIL + 30.0, title - 0.2)).is_empty)
        for source_y in (300, 450):
            slot = box(2000 * MIL + 0.2, parsed.height + source_y * MIL - MIL,
                       90.0, parsed.height + source_y * MIL + MIL)
            self.assertTrue(fab.intersection(slot).is_empty,
                            'exporter Date/Author must not be fabricated')

    def test_fabrication_matches_the_exported_fab_gerber(self):
        # Date, Author and the saved clock text depend on the export run, not the board, so
        # compare the reproducible crops: the board, the drill chart and the board title.
        expected = reference(FIXTURE.parent / 'gerber' / 'ayab_rs.fab.gbr')
        mine = copper(self.parsed, 'Fabrication')
        width, height = self.parsed.width, self.parsed.height
        crops = (('board', box(-1.0, -4.0, width + 0.6, height + 2.0)),
                 ('drill chart', box(0.0, height + 0.5, 48.0, height + 47.0)),
                 ('title', box(49.0, height + 13.5, 80.0, height + 18.0)))
        for name, crop in crops:
            self.assertGreater(overlap(mine.intersection(crop),
                                       expected.intersection(crop)), 0.96, name)
            self.assertAlmostEqual(mine.intersection(crop).area /
                                   expected.intersection(crop).area, 1.0,
                                   delta=0.02, msg=name)


@pytest.mark.boards
class TestGedaSecondFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parsed = GedaPcbParser(circle_steps=64).parse_file(str(SECOND))

    def test_four_layer_stack_is_named_and_ordered(self):
        parsed = self.parsed
        self.assertEqual(parsed.copper_layers, ['Top', 'In1', 'In2', 'Bottom'])
        self.assertEqual([parsed.layers[key]['name'] for key in parsed.copper_layers],
                         ['component', 'GND', 'power', 'solder'])
        board = box(0.0, 0.0, 165.1, 125.603)
        for key in parsed.copper_layers:
            geometry = copper(parsed, key)
            self.assertGreater(geometry.area, 0.0, key)
            self.assertGreater(geometry.intersection(board).area / geometry.area, 0.999, key)
        # The plain through via at (171800, 188100) centimils is on every copper layer.
        via = Point(171800 * CMIL, 125.603 - 188100 * CMIL)
        for key in parsed.copper_layers:
            self.assertTrue(copper(parsed, key).contains(via), key)

    def test_layers_match_the_exported_gerbers(self):
        gerbers = SECOND.parent / 'gerber'
        for layer, filename, threshold, area_delta in (
                ('Top', 'v2.top.gbr', 0.999, 0.005), ('Bottom', 'v2.bottom.gbr', 0.999, 0.005),
                ('In1', 'v2.group3.gbr', 0.999, 0.005), ('In2', 'v2.group4.gbr', 0.999, 0.005),
                ('TopMask', 'v2.topmask.gbr', 0.999, 0.005),
                ('BottomMask', 'v2.bottommask.gbr', 0.999, 0.005),
                ('TopSilk', 'v2.topsilk.gbr', 0.99, 0.01),
                ('BottomSilk', 'v2.bottomsilk.gbr', 0.99, 0.01)):
            expected = reference(gerbers / filename)
            mine = copper(self.parsed, layer)
            self.assertGreater(overlap(mine, expected), threshold, layer)
            self.assertAlmostEqual(mine.area / expected.area, 1.0, delta=area_delta, msg=layer)
            for actual, wanted in zip(mine.bounds, expected.bounds):
                self.assertAlmostEqual(actual, wanted, delta=0.05, msg=layer)

    def test_drills_match_the_exported_plated_file(self):
        expected = read_cnc(SECOND.parent / 'gerber' / 'v2.plated-drill.cnc')
        self.assertEqual(set(self.parsed.drill_groups), {'PTH_1-4'})
        mine = [(tool['tooldia'], point.x, point.y)
                for tool in self.parsed.drill_groups['PTH_1-4'].values()
                for point in tool['drills']]
        self.assertEqual(len(mine), len(expected))
        used = set()
        for diameter, x, y in expected:
            candidates = [(max(abs(mx - x), abs(my - y)), index)
                          for index, (md, mx, my) in enumerate(mine)
                          if index not in used and abs(md - diameter) <= 0.02]
            self.assertTrue(candidates, 'no hole of %.4f mm near (%.3f, %.3f)' % (diameter, x, y))
            distance, index = min(candidates)
            used.add(index)
            self.assertLessEqual(distance, 0.02)

    def test_board_outline_is_the_saved_dimension_and_paste_follows_the_smd_pads(self):
        outline = self.parsed.board_outline
        self.assertEqual(outline.geom_type, 'Polygon')
        self.assertAlmostEqual(outline.area, 165.1 * 125.603, delta=0.01)
        for actual, wanted in zip(outline.bounds, (0.0, 0.0, 165.1, 125.603)):
            self.assertAlmostEqual(actual, wanted, places=3)

        # top paste is generated from the SMD pads
        self.assertIn('TopPaste', self.parsed.layers)
        self.assertNotIn('BottomPaste', self.parsed.layers)
        self.assertGreater(copper(self.parsed, 'TopPaste').area, 0.0)
        self.assertLess(copper(self.parsed, 'TopPaste').area,
                        copper(self.parsed, 'Top').area)
        self.assertGreater(copper(self.parsed, 'TopSilk').area,
                           copper(self.parsed, 'BottomSilk').area)

    def test_fabrication_drawing_uses_the_declared_board_size(self):
        # The board declares no outline layer, so the drawing gets PrintFab's 10 mil
        # maximum-dimensions rectangle instead of a path outline.
        parsed = self.parsed
        self.assertEqual(parsed.layers['Fabrication']['name'], 'Fabrication Drawing')
        fab = copper(parsed, 'Fabrication')
        board = box(0.0, 0.0, parsed.width, parsed.height)
        self.assertTrue(fab.buffer(1e-4).covers(board.exterior))
        self.assertGreater(fab.bounds[3], parsed.height + 30.0)

        holes = [(tool['tooldia'], point)
                 for tools in parsed.drill_groups.values()
                 for tool in tools.values() for point in tool['drills']]
        self.assertEqual(len(holes), 291)
        for diameter, point in holes:
            marker = fab.intersection(box(point.x - 1.6, point.y - 1.6,
                                          point.x + 1.6, point.y + 1.6))
            self.assertFalse(marker.is_empty,
                             'no marker for the %0.4f mm drill at %0.3f, %0.3f'
                             % (diameter, point.x, point.y))

        rows = (
            (2.0574, 6, 0, 6, 0.9144, 0.9144, 0.9144),
            (1.9050, 2, 0, 5, 0.7806, 0.4826, 0.8890),
            (1.1430, 3, 0, 4, 0.4826, 0.4826, 0.4826),
            (1.0160, 8, 0, 3, 0.2794, 0.2794, 0.2794),
            (0.8992, 2, 0, 2, 0.3810, 0.3810, 0.3810),
            (0.8890, 44, 0, 1, 0.4826, 0.4826, 0.4826),
            (0.5080, 226, 0, 0, 0.4284, 0.2794, 0.4826),
        )
        yoff = -150 * MIL
        for diameter, plated, unplated, symbol, half_width, half_up, half_down in rows:
            cy = parsed.height - (yoff + 37.5 * MIL)
            marker = fab.intersection(box(150 * MIL - 60 * MIL, cy - 60 * MIL,
                                          150 * MIL + 60 * MIL, cy + 60 * MIL))
            self.assertFalse(marker.is_empty, 'missing chart symbol %d' % symbol)
            bounds = marker.bounds
            self.assertAlmostEqual(max(150 * MIL - bounds[0], bounds[2] - 150 * MIL),
                                   half_width, delta=0.01, msg='symbol %d' % symbol)
            self.assertAlmostEqual(bounds[3] - cy, half_up, delta=0.01,
                                   msg='symbol %d' % symbol)
            self.assertAlmostEqual(cy - bounds[1], half_down, delta=0.01,
                                   msg='symbol %d' % symbol)

            anchor = parsed.height - yoff
            for x, width in ((450 * MIL, 10.0), (980 * MIL, 6.0),
                             (1350 * MIL if plated else 1400 * MIL, 8.0)):
                text = fab.intersection(box(x, anchor - 2.6, x + width, anchor - 0.2))
                self.assertFalse(text.is_empty,
                                 'missing chart text at x %.1f for a %0.4f mm drill'
                                 % (x, diameter))
            yoff -= 150 * MIL

        title = parsed.height + 600 * MIL
        self.assertFalse(fab.intersection(box(2000 * MIL, title - 2.6,
                                              2000 * MIL + 30.0, title - 0.2)).is_empty)
