import math
from pathlib import Path
import re
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from PyQt6 import QtWidgets
import pytest
from shapely import box, LineString, Point, Polygon
from shapely.affinity import rotate, scale, translate
from shapely.geometry import GeometryCollection, Polygon
from shapely.ops import unary_union

from appHandlers.appIO import appIO
from appObjects.ExcellonObject import ExcellonObject
from appObjects.GerberObject import GerberObject
from appParsers.ParseExcellon import Excellon
from appParsers.ParseGerber import Gerber
from appParsers.ParsePcbDoc import PcbDocParser, _win_cell_height
from defaults import AppDefaults


UNIT = 2.54e-6


def raw(value):
    return round(value / UNIT)


def block(data):
    return struct.pack('<I', len(data)) + data


def properties(values):
    return block(('|' + '|'.join('%s=%s' % item for item in values.items()) + '\0').encode('latin1'))


def track(layer=1, start=(1, 2), end=(5, 2), width=0.4, flags=0):
    data = bytearray(45)
    data[0] = layer
    data[1] = flags
    struct.pack_into('<HHH', data, 3, 65535, 65535, 65535)
    struct.pack_into('<iiiii', data, 13, *(raw(v) for v in (*start, *end, width)))
    return b'\x04' + block(data)


def region(shell, holes=(), layer=1, kind=0, cutout=False, polygon=65535):
    data = bytearray(18)
    data[0] = layer
    struct.pack_into('<HHH', data, 3, 65535, polygon, 65535)
    struct.pack_into('<H', data, 14, len(holes))
    data += properties({'KIND': kind, 'ISBOARDCUTOUT': str(cutout).upper()})
    for ring in [shell, *holes]:
        data += struct.pack('<I', len(ring))
        for x, y in ring:
            data += struct.pack('<dd', x / UNIT, y / UNIT)
    return b'\x0b' + block(data)


def pad(layer=74, size=(3, 2), shape=1, hole=1, rotation=0, slot=0, slotrotation=0,
        mode=0, alt=0, corner=0, plated=True):
    data = bytearray(171)
    data[0] = layer
    struct.pack_into('<HHH', data, 3, 65535, 65535, 65535)
    struct.pack_into('<ii', data, 13, raw(5), raw(5))
    for offset in (21, 29, 37):
        struct.pack_into('<ii', data, offset, *(raw(v) for v in size))
    struct.pack_into('<i', data, 45, raw(hole))
    data[49:52] = bytes([shape] * 3)
    struct.pack_into('<d', data, 52, rotation)
    data[60] = plated
    data[62] = mode
    data[101] = 0
    data[102] = 2
    struct.pack_into('<i', data, 90, raw(0.1))
    stack = bytearray(596)
    stack[262] = 2 if slot else 0
    struct.pack_into('<id', stack, 263, raw(slot), slotrotation)
    stack[532:564] = bytes([alt] * 32)
    stack[564:596] = bytes([corner] * 32)
    return b'\x02' + block(b'\x011') + block(b'') * 3 + block(data) + block(stack)


def board(stack=(1, 32)):
    values = {'ORIGINX': '0mil', 'ORIGINY': '0mil', 'KIND': 'Protel_Advanced_PCB'}
    for i, (x, y) in enumerate([(0, 0), (10, 0), (10, 10), (0, 10)]):
        values['VX%d' % i] = '%smm' % x
        values['VY%d' % i] = '%smm' % y
    for i, layer in enumerate(stack):
        values['LAYER%dNAME' % layer] = 'Layer %d' % layer
        values['LAYER%dNEXT' % layer] = str(stack[i + 1] if i + 1 < len(stack) else 0)
        values['LAYER%dPREV' % layer] = str(stack[i - 1] if i else 0)
    return properties(values)


def text_record(text, position=(1, 2), height=1, width=0.1, angle=0, mirrored=False,
                inverted=False, frame=None, alphabet=1, ad26=False):
    data = bytearray(252 if ad26 else 137)
    data[0] = 1
    struct.pack_into('<HHH', data, 3, 65535, 65535, 65535)
    struct.pack_into('<iiiH', data, 13, raw(position[0]), raw(position[1]), raw(height), alphabet)
    struct.pack_into('<d', data, 27, angle)
    data[35] = mirrored
    struct.pack_into('<i', data, 36, raw(width))
    data[110] = inverted
    if frame:
        data[123] = 1
        struct.pack_into('<ii', data, 124, *(raw(v) for v in frame))
        data[132] = 5 if ad26 else 3
        data[230] = data[231] = ad26
    value = text.encode('latin1')
    return b'\x05' + block(data) + block(bytes([len(value)]) + value)


def reference_linear_strokes(filename, diameter):
    """Read original Gerber line strokes for comparison, not production rendering."""
    data = filename.read_bytes().decode('ascii')
    factor = 25.4 if '%MOIN' in data else 1.0
    format_spec = re.search(r'%FSLAX\d(\d)Y', data)
    if not format_spec:
        raise ValueError('Reference has no supported absolute coordinate format')
    decimals = int(format_spec[1])
    coordinate_factor = factor * 10 ** -decimals
    tools = {int(number) for number, size in re.findall(r'%ADD(\d+)C,([\d.]+)\*%', data)
             if abs(float(size) * factor - diameter) < 1e-9}
    x = y = 0.0
    operation = 2
    tool = 0
    interpolation = 1
    current = []
    paths = []
    for token in data.split('*'):
        token = token.strip().strip('%').strip()
        if re.fullmatch(r'D[1-9]\d+', token):
            if len(current) > 1 and tool in tools:
                paths.append(LineString(current))
            current = []
            tool = int(token[1:])
            continue
        if token in ('G01', 'G02', 'G03'):
            interpolation = int(token[-1])
            continue
        if not token or not re.fullmatch(r'(?:X-?\d+)?(?:Y-?\d+)?(?:I-?\d+)?(?:J-?\d+)?(?:D0?[123])?', token):
            continue
        code = re.search(r'D0?([123])$', token)
        if code:
            operation = int(code[1])
        coord_x = re.search(r'X(-?\d+)', token)
        coord_y = re.search(r'Y(-?\d+)', token)
        x = int(coord_x[1]) * coordinate_factor if coord_x else x
        y = int(coord_y[1]) * coordinate_factor if coord_y else y
        if operation == 2:
            if len(current) > 1 and tool in tools:
                paths.append(LineString(current))
            current = [(x, y)]
        elif operation == 1 and interpolation == 1:
            current.append((x, y))
    if len(current) > 1 and tool in tools:
        paths.append(LineString(current))
    return paths, coordinate_factor


@pytest.mark.boards
class TestPcbDocParser(unittest.TestCase):
    def test_source_primitives_and_per_feature_cutout_fallback(self):
        from types import SimpleNamespace
        from appParsers.ParseCSPcbDoc import CSPcbDocParser

        data = {'Board6': board(), 'Tracks6': track() + track(start=(7, 2), end=(9, 2)) +
                                             track(start=(2, 7), end=(2, 7)),
                'Pads6': pad(size=(2, 2)) + pad(layer=1, size=(3, 2), shape=2, hole=0, rotation=30),
                'Regions6': region(list(box(7.5, 1, 8, 3).exterior.coords), cutout=True)}
        baseline = PcbDocParser(app=SimpleNamespace(options={'gerber_board_import_mode': 'regions'}))._parse_streams(data)
        for cls in (PcbDocParser, CSPcbDocParser):
            parsed = cls(app=SimpleNamespace(options={'gerber_board_import_mode': 'primitives'}))._parse_streams(data)
            layer = parsed.layers[1]
            self.assertEqual({tool['type'] for tool in layer['tools'].values()}, {'REG', 'C', 'AB'})
            records = [record for tool in layer['tools'].values() for record in tool['geometry']]
            self.assertEqual(sum(isinstance(r.get('follow'), Point) for r in records), 3)
            self.assertEqual(sum(isinstance(r.get('follow'), LineString) for r in records), 1)
            self.assertTrue(unary_union(layer['solid_geometry']).equals(
                unary_union(baseline.layers[1]['solid_geometry'])))

    def parser(self, streams=None, stack=(1, 32)):
        self.assertIsNotNone(PcbDocParser, 'native PcbDoc parser is not implemented')
        parser = PcbDocParser()
        data = {'Board6': board(stack)}
        data.update(streams or {})
        parser._parse_streams(data)
        return parser

    def test_regions_cutouts_and_planes(self):
        self.check_regions_preserve_holes_and_nested_islands_for_export()
        self.check_keyhole_region_keeps_its_hole_and_bowtie_is_refused()
        self.check_cutout_removes_board_and_copper_not_keepout_tracks()
        self.check_negative_plane_is_bounded_and_not_positive_artwork()
        self.check_plane_clearance_and_connected_pad_relief()

    def test_pad_shapes_slots_stacks_and_mask_rules(self):
        self.check_multilayer_pad_uses_only_linked_copper_layers()
        self.check_rounded_rectangle_and_oblong_are_not_ellipses()
        self.check_true_slot_endpoints_include_pad_and_slot_rotation()
        self.check_full_pad_stack_uses_inner_size_and_positive_copper_offset()
        self.check_scoped_mask_rule_and_tenting()

    def test_tracks_arcs_text_and_dimensions(self):
        self.check_tracks_arcs_and_optional_tails()
        self.check_true_type_font_counters_remain_holes()
        self.check_dimension_annotations_render_on_native_layer()
    def check_regions_preserve_holes_and_nested_islands_for_export(self):
        from types import SimpleNamespace

        outer = list(box(0, 0, 9, 9).exterior.coords)
        inner = list(box(2, 2, 7, 7).exterior.coords)
        island = list(box(3, 3, 4, 4).exterior.coords)
        parser = PcbDocParser(app=SimpleNamespace(options={'gerber_board_import_mode': 'regions'}))
        parser._parse_streams({'Board6': board((1, 32)), 'Regions6': region(outer, [inner]) + region(island)})
        layer = parser.layers[1]
        self.assertAlmostEqual(unary_union(layer['solid_geometry']).area, 57)
        exported = Polygon()
        for item in layer['tools'][0]['geometry']:
            solid = item['solid']
            exported = exported.union(Polygon(solid.exterior)).difference(
                unary_union([Polygon(r) for r in solid.interiors]))
        self.assertAlmostEqual(exported.area, 57)
        self.assertTrue(exported.contains(Point(3.5, 3.5)))
        self.assertFalse(exported.contains(Point(5, 5)))

    def check_keyhole_region_keeps_its_hole_and_bowtie_is_refused(self):
        # Altium saves a hole as a zero-width cut from the shell into the hole (W5500-EVB-Pico2 board)
        keyhole = [(0, 0), (6, 0), (6, 6), (0, 6), (0, 3), (0.9, 3), (0.9, 5.1), (5.1, 5.1), (5.1, 0.9),
                   (0.9, 0.9), (0.9, 3), (0, 3)]
        geo = unary_union(self.parser({'Regions6': region(keyhole)}).layers[1]['solid_geometry'])
        self.assertAlmostEqual(geo.area, 36 - 4.2 ** 2)
        self.assertFalse(geo.contains(Point(3, 3)))
        with self.assertRaisesRegex(ValueError, 'Invalid region topology'):
            self.parser({'Regions6': region([(0, 0), (4, 4), (4, 0), (0, 4)])})

    def check_cutout_removes_board_and_copper_not_keepout_tracks(self):
        hole = list(box(4, 4, 6, 6).exterior.coords)
        parser = self.parser({'Regions6': region(list(box(0, 0, 10, 10).exterior.coords)) +
                              region(hole, cutout=True), 'Tracks6': track(56)})
        self.assertAlmostEqual(parser.board_outline.area, 96)
        self.assertAlmostEqual(unary_union(parser.layers[1]['solid_geometry']).area, 96)
        self.assertGreater(unary_union(parser.layers[56]['solid_geometry']).area, 0)

    def check_negative_plane_is_bounded_and_not_positive_artwork(self):
        parser = self.parser({'Tracks6': track(39)}, stack=(1, 39, 32))
        plane = unary_union(parser.layers[39]['solid_geometry'])
        self.assertFalse(plane.contains(Point(3, 2)))
        self.assertTrue(plane.contains(Point(8, 8)))
        self.assertTrue(box(0, 0, 10, 10).covers(plane))

    def check_multilayer_pad_uses_only_linked_copper_layers(self):
        parser = self.parser({'Pads6': pad()}, stack=(1, 2, 32))
        self.assertEqual(set(parser.layers), {1, 2, 32, 37, 38})
        self.assertEqual(sum(len(t['drills']) for g in parser.drill_groups.values() for t in g.values()), 1)
        self.assertAlmostEqual(next(iter(next(iter(parser.drill_groups.values())).values()))['tooldia'], 1, places=5)

    def check_rounded_rectangle_and_oblong_are_not_ellipses(self):
        oblong = self.parser({'Pads6': pad(layer=1, hole=0)})
        geo = unary_union(oblong.layers[1]['solid_geometry'])
        self.assertAlmostEqual(geo.area, 2 + math.pi, delta=0.01)
        rounded = self.parser({'Pads6': pad(layer=1, shape=2, hole=0, alt=9, corner=50)})
        geo = unary_union(rounded.layers[1]['solid_geometry'])
        self.assertAlmostEqual(geo.area, 6 - (4 - math.pi) * 0.25, delta=0.01)

    def check_true_slot_endpoints_include_pad_and_slot_rotation(self):
        parser = self.parser({'Pads6': pad(slot=3, rotation=30, slotrotation=15, plated=False)})
        group = next(iter(parser.drill_groups))
        self.assertIn('NPTH', group)
        tool = next(iter(parser.drill_groups[group].values()))
        self.assertEqual(tool['drills'], [])
        first, last = tool['slots'][0]
        self.assertAlmostEqual(first.distance(last), 2, places=5)
        self.assertAlmostEqual(last.x - first.x, math.sqrt(2), places=5)
        self.assertAlmostEqual(last.y - first.y, math.sqrt(2), places=5)

    def check_tracks_arcs_and_optional_tails(self):
        arc = bytearray(56)
        arc[0] = 1
        struct.pack_into('<HHH', arc, 3, 65535, 65535, 65535)
        struct.pack_into('<iii', arc, 13, raw(5), raw(5), raw(2))
        struct.pack_into('<dd', arc, 25, 0, 90)
        struct.pack_into('<i', arc, 41, raw(0.2))
        parser = self.parser({'Tracks6': track() * 2, 'Arcs6': b'\x01' + block(arc)})
        follows = parser.layers[1]['follow_geometry']
        self.assertEqual(len(follows), 3)
        self.assertAlmostEqual(follows[-1].length, math.pi, delta=0.001)
        self.assertAlmostEqual(follows[-1].coords[-1][1], 7, places=5)

    def check_full_pad_stack_uses_inner_size_and_positive_copper_offset(self):
        record = bytearray(pad(mode=2, shape=2, rotation=90))
        offset = 1
        parts = []
        for _ in range(6):
            length = struct.unpack_from('<I', record, offset)[0]
            parts.append(offset + 4)
            offset += 4 + length
        struct.pack_into('<ii', record, parts[4] + 29, raw(1.5), raw(0.8))
        struct.pack_into('<i', record, parts[5], raw(0.9))
        struct.pack_into('<i', record, parts[5] + 116, raw(0.5))
        record[parts[5] + 232] = 2
        struct.pack_into('<i', record, parts[5] + 275, raw(0.5))
        parser = self.parser({'Pads6': bytes(record)}, stack=(1, 2, 3, 32))
        top = unary_union(parser.layers[1]['solid_geometry'])
        inner = unary_union(parser.layers[2]['solid_geometry'])
        self.assertAlmostEqual(top.centroid.y, 5.5, places=5)
        self.assertAlmostEqual(inner.area, 1.2, places=5)
        mid2 = unary_union(parser.layers[3]['solid_geometry'])
        self.assertAlmostEqual(mid2.area, 0.45, places=5)
        drill = next(iter(parser.drill_groups['PTH_1-32'].values()))['drills'][0]
        self.assertAlmostEqual(drill.y, 5, places=5)

    def check_scoped_mask_rule_and_tenting(self):
        record = bytearray(pad(layer=1, hole=0))
        offset = 1
        for _ in range(4):
            offset += 4 + struct.unpack_from('<I', record, offset)[0]
        record[offset + 4 + 102] = 1
        rules = b'\0\0' + properties({'RULEKIND': 'SolderMaskExpansion', 'PRIORITY': 1,
            'SCOPE1EXPRESSION': "IsPad AND (IsSMDPad OR InNet('GND'))", 'EXPANSION': '0.2mm'})
        parser = self.parser({'Pads6': bytes(record), 'Rules6': rules})
        opening = unary_union(parser.layers[37]['solid_geometry'])
        self.assertAlmostEqual(opening.bounds[0], 3.3, delta=0.002)   # the circle tolerance (2 um)
        record[offset + 4 + 1] |= 0x20
        parser = self.parser({'Pads6': bytes(record), 'Rules6': rules})
        self.assertNotIn(37, parser.layers)

    def check_plane_clearance_and_connected_pad_relief(self):
        data = bytearray(pad(size=(2, 2)))
        offset = 1
        for _ in range(4):
            offset += 4 + struct.unpack_from('<I', data, offset)[0]
        struct.pack_into('<H', data, offset + 4 + 3, 0)
        board_data = board((1, 39, 32))
        values = PcbDocParser._props(board_data[4:])
        values['LAYER39NETNAME'] = 'GND'
        rules = b'\0\0' + properties({'RULEKIND': 'PlaneClearance', 'CLEARANCE': '0.5mm'})
        # the relief and the clearance start at the hole edge (r = 0.5): air gap from r = 1.1 to r = 1.5
        rules += b'\0\0' + properties({'RULEKIND': 'PlaneConnect', 'NETSCOPE': 'AnyNet',
            'PLANECONNECTSTYLE': 'Relief', 'RELIEFEXPANSION': '1mm', 'RELIEFAIRGAP': '0.4mm',
            'RELIEFCONDUCTORWIDTH': '0.3mm', 'RELIEFENTRIES': 4})
        parser = PcbDocParser()._parse_streams({'Board6': properties(values), 'Pads6': bytes(data),
                                              'Nets6': properties({'NAME': 'GND'}), 'Rules6': rules})
        copper = unary_union(parser.layers[39]['solid_geometry'])
        self.assertTrue(copper.contains(Point(6.3, 5)))
        self.assertFalse(copper.contains(Point(5.9, 5.9)))
        values['LAYER39NETNAME'] = 'VCC'
        parser = PcbDocParser()._parse_streams({'Board6': properties(values), 'Pads6': bytes(data),
                                              'Nets6': properties({'NAME': 'GND'}), 'Rules6': rules})
        copper = unary_union(parser.layers[39]['solid_geometry'])
        self.assertFalse(copper.contains(Point(5.9, 5)))
        self.assertTrue(copper.contains(Point(6.1, 5)))

    def check_true_type_font_counters_remain_holes(self):
        parser = self.parser()
        geo = parser._font_geometry('OB', 'Arial', 'Regular', 1)
        self.assertEqual(sum(len(p.interiors) for p in parser._polygons_of(geo)), 3)

    def test_reconstructed_strokes_match_original_gto_not_filled_glyphs(self):
        import olefile
        from appParsers.ParsePcbDoc import _Reader

        fixture = Path(__file__).parent / 'fixtures' / 'boards' / 'altium' / 'I2C'
        references, quantum = reference_linear_strokes(fixture / 'Gerber' / 'I2C_level_shifter.GTO', 0.127)
        parser = PcbDocParser().parse_file(fixture / 'I2C_level_shifter.PcbDoc')
        with olefile.OleFileIO(str(fixture / 'I2C_level_shifter.PcbDoc')) as container:
            reader = _Reader(container.openstream('Texts6/Data').read(), 'Texts6')
        checked = set()
        while reader.remaining():
            reader.take(1)
            data = reader.block()
            text = reader.block()[1:].decode('latin1')
            if data[0] != 33 or text not in ('H1', 'H2', 'R1', 'R2', 'R3', 'R4', 'T1', 'T2', '3.3V'):
                continue
            height = struct.unpack_from('<i', data, 21)[0] * UNIT
            width = struct.unpack_from('<i', data, 36)[0] * UNIT
            position = parser._xy(*struct.unpack_from('<ii', data, 13))
            angle = struct.unpack_from('<d', data, 27)[0]
            _, follows = parser._stroke_geometry(text, height, width)
            expected = unary_union([translate(rotate(line, angle, origin=(0, 0)),
                                              xoff=position[0], yoff=position[1]) for line in follows])
            window = box(*expected.bounds).buffer(quantum * (len(text) + 1))
            original = unary_union([line for line in references if window.covers(line)])
            self.assertFalse(original.is_empty, text)
            # Altium's export accumulates integer coordinate quantization per glyph.
            self.assertLessEqual(expected.hausdorff_distance(original), quantum * (len(text) + 1), text)
            retained = unary_union([r['follow'] for t in parser.layers[33]['tools'].values()
                                    for r in t['geometry'] if isinstance(r.get('follow'), LineString)
                                    and window.covers(r['follow'])])
            self.assertFalse(retained.is_empty, text)
            self.assertLessEqual(expected.hausdorff_distance(retained), quantum * (len(text) + 1), text)
            checked.add(text)
        self.assertEqual(checked, {'H1', 'H2', 'R1', 'R2', 'R3', 'R4', 'T1', 'T2', '3.3V'})

    def check_dimension_annotations_render_on_native_layer(self):
        dim = {'DIMENSIONKIND': 1, 'LAYER': 'MECHANICAL1', 'ANGLE': 0,
               'X1': '0mm', 'Y1': '-2mm', 'REFERENCES_COUNT': 2,
               'REFERENCE0POINTX': '0mm', 'REFERENCE0POINTY': '0mm',
               'REFERENCE1POINTX': '10mm', 'REFERENCE1POINTY': '0mm',
               'LINEWIDTH': '0.1mm', 'TEXTHEIGHT': '1mm', 'TEXT1X': '4mm', 'TEXT1Y': '-3mm',
               'TEXT1ANGLE': 0, 'TEXTDIMENSIONUNIT': 'Millimeters', 'TEXTPRECISION': 2,
               'FONTNAME': 'Arial', 'USETTFONTS': 'TRUE', 'ARROWSIZE': '0.3mm',
               'ARROWLENGTH': '0.5mm', 'EXTENSIONPICKGAP': '0.1mm', 'EXTENSIONOFFSET': '0.2mm'}
        parser = self.parser({'Dimensions6': b'\x01\0' + properties(dim)})
        self.assertIn(57, parser.layers)
        self.assertGreater(len(parser.layers[57]['follow_geometry']), 2)
        # a Sans Serif stroke alphabet has its own glyphs (no warning), a Serif one gets the default glyphs and 1 warning
        dim.update({'USETTFONTS': 'FALSE', 'FONT': 'SANSSERIF'})
        parser = self.parser({'Dimensions6': b'\x01\0' + properties(dim)})
        self.assertGreater(len(parser.layers[57]['follow_geometry']), 2)
        self.assertEqual(sum('SANSSERIF' in w for w in parser.warnings), 0)
        follows = parser.layers[57]['follow_geometry']
        # a stroke text stays at its saved position (the baseline at TEXT1Y, not centred on the line at -2 mm), and the
        # arrows are as long as ARROWSIZE and a third of it wide on each side (W5500-EVB-Pico2 and CircuitMaker Gerbers)
        self.assertAlmostEqual(min(line.bounds[1] for line in follows), -3.0, places=6)
        self.assertTrue(any(abs(line.length - math.hypot(0.3, 0.1)) < 1e-6 for line in follows))
        # a TEXTFORMAT with a unit shows the unit: "10.00mm"
        dim['TEXTFORMAT'] = '10mil'
        with_unit = self.parser({'Dimensions6': b'\x01\0' + properties(dim)}).layers[57]['follow_geometry']
        self.assertGreater(len(with_unit), len(follows))
        dim['FONT'] = 'SERIF'
        del dim['TEXTFORMAT']
        parser = self.parser({'Dimensions6': b'\x01\0' + properties(dim)})
        self.assertEqual(sum('SERIF' in w for w in parser.warnings), 1)

    def test_blind_via_uses_stack_span_and_only_reached_mask_side(self):
        data = bytearray(203)
        struct.pack_into('<HHH', data, 3, 65535, 65535, 65535)
        struct.pack_into('<iiii', data, 13, raw(4), raw(4), raw(2), raw(0.6))
        data[29:31] = bytes((2, 32))
        data[66] = 2
        struct.pack_into('<i', data, 54, raw(0.1))
        parser = self.parser({'Vias6': b'\x03' + block(data)}, stack=(1, 2, 32))
        self.assertEqual(set(parser.layers), {2, 32, 38})
        self.assertEqual(set(parser.drill_groups), {'PTH_2-32'})
        self.assertEqual(len(parser.drill_groups['PTH_2-32'][1]['drills']), 1)

    def test_fixture_native_content_origin_and_drills(self):
        self.assertIsNotNone(PcbDocParser, 'native PcbDoc parser is not implemented')
        filename = Path(__file__).parent / 'fixtures' / 'boards' / 'altium' / 'I2C' / 'I2C_level_shifter.PcbDoc'
        parser = PcbDocParser().parse_file(filename)
        self.assertEqual(parser.record_counts['Tracks6'], 284)
        self.assertEqual(parser.record_counts['Pads6'], 34)
        self.assertEqual(parser.record_counts['Texts6'], 32)
        self.assertEqual(parser.record_counts['Regions6'], 33)
        self.assertAlmostEqual(parser.origin[0], 57.15)
        self.assertAlmostEqual(parser.origin[1], 71.374)
        for actual, expected in zip(parser.board_outline.bounds, (0, 0, 20.32, 12.446)):
            self.assertAlmostEqual(actual, expected)
        self.assertEqual(set(parser.layers), {1, 32, 33, 34, 35, 36, 37, 38, 56, 57, 69, 70, 71})
        self.assertGreater(unary_union(parser.layers[32]['solid_geometry']).area, 35)
        self.assertGreater(len(parser.layers[32]['follow_geometry']), 10)
        self.assertGreater(sum(len(p.interiors) for p in parser.layers[1]['solid_geometry']), 0)
        self.assertEqual(sum(len(t['drills']) for g in parser.drill_groups.values() for t in g.values()), 8)
        for layer in parser.layers.values():
            self.assertTrue(all(isinstance(p, Polygon) and p.is_valid for p in layer['solid_geometry']))

    def test_circuitmaker_board_matches_its_gerber_x2_output(self):
        # The board and its Gerber X2 files from CircuitMaker Pro 2.0.5: split planes, hole based plane clearance,
        # no connection by a PlaneConnect rule for different nets, via mask from the pad, no paste on multilayer pads.
        from collections import Counter
        from shapely.affinity import scale
        from appHandlers.appIO import appIO
        from appParsers.ParseCSPcbDoc import CSPcbDocParser
        from appParsers.ParseGerber import Gerber
        from test_sprint_layout import _app

        fixture = Path(__file__).parent / 'fixtures' / 'boards' / 'altium_cs'
        filename = fixture / 'PCI Express_4-Port_Serial_Interface.CSPcbDoc'
        self.assertEqual(appIO._pcb_source_kind(filename), 'cspcbdoc')
        app = _app('MM')
        parser = CSPcbDocParser(app, circle_steps=128).parse_file(filename)

        def reference_gerber(name):
            gerber = Gerber(app, steps_per_circle=128)
            gerber.parse_file(str(fixture / 'gerbers_x2' / ('PCI Express_4-Port_Serial_Interface_%s.gbr' % name)))
            return gerber

        def reference(name):
            return scale(unary_union(reference_gerber(name).solid_geometry), 25.4, 25.4, origin=(0, 0))

        # the profile is a line drawing: only its follow geometry is needed, not the union of its stroked solids
        profile = scale(unary_union(reference_gerber('Profile').follow_geometry), 25.4, 25.4, origin=(0, 0))
        for actual, expected in zip(parser.board_outline.bounds, profile.bounds):
            self.assertAlmostEqual(actual, expected, delta=0.001)
        board = Polygon(parser.board_outline.exterior)
        window = board.buffer(1)
        for layer, name, limit in ((1, 'Copper_Signal_Top', 2e-4), (32, 'Copper_Signal_Bot', 2e-4),
                                   (40, 'Copper_Plane_1', 1e-4), (39, 'Copper_Plane_2', 1e-4),
                                   (37, 'Soldermask_Top', 5e-4), (38, 'Soldermask_Bot', 5e-4),
                                   (35, 'Paste_Top', 1e-3), (36, 'Paste_Bot', 1e-3)):
            expected = reference(name)
            if 39 <= layer <= 54:
                expected = board.difference(expected)    # negative plane files draw the clearances
            expected = expected.intersection(window)
            actual = unary_union(parser.layers[layer]['solid_geometry']).intersection(window)
            self.assertLess(actual.symmetric_difference(expected).area / expected.area, limit, name)
        # the width dimension (Mechanical 13): its value text interrupts the line and is centred across it
        for dimension in (reference('Mechanical_13'), unary_union(parser.layers[69]['solid_geometry'])):
            self.assertTrue(dimension.covers(Point(38.0, 115.75)))
            self.assertFalse(dimension.covers(Point(38.8, 115.75)))
            text = dimension.intersection(box(38.8, 115, 41.58, 116.5)).bounds
            self.assertAlmostEqual((text[1] + text[3]) / 2, 115.75, delta=0.02)
        drills = Counter()
        for group, tools in parser.drill_groups.items():
            for tool in tools.values():
                drills[(group[:4], round(tool['tooldia'], 3))] += len(tool['drills'])
        self.assertEqual(drills, Counter({('PTH_', 0.254): 169, ('PTH_', 0.9): 97, ('PTH_', 0.305): 33,
                                          ('PTH_', 1.0): 19, ('PTH_', 1.63): 8, ('PTH_', 3.175): 2,
                                          ('NPTH', 3.3): 8}))


class NativeGerberObject(GerberObject):
    def __init__(self, name, app):
        self.app = app
        self.obj_options = {'name': name, 'pcbdoc_import': False}
        self.units = app.app_units
        self.tools = {}
        self.solid_geometry = []
        self.follow_geometry = []
        self.source_file = ''
        self.export_as_regions = False


class NativeExcellonObject(ExcellonObject):
    def __init__(self, name, app):
        self.app = app
        self.obj_options = {'name': name, 'pcbdoc_import': False}
        self.units = app.app_units
        self.tools = {}
        self.solid_geometry = []
        self.source_file = ''
        self.excellon_circle_steps = 64
        self._fixed_steps = 64
        self.default_data = {}


@pytest.mark.boards
@pytest.mark.slow
class TestPcbDocE2E(unittest.TestCase):
    FIXTURE = Path(__file__).parent / 'fixtures' / 'boards' / 'altium' / 'I2C' / 'I2C_level_shifter.PcbDoc'
    LAYERS = [1, *range(32, 39), 56, 57, *range(69, 72)]
    GERBER_REFERENCES = ('GBL', 'GBO', 'GBS', 'GKO', 'GTL', 'GTO', 'GTS', 'TXT')

    @classmethod
    def setUpClass(cls):
        cls.qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    @staticmethod
    def _app(units):
        defaults = AppDefaults()
        options = dict(defaults.defaults)
        plotcanvas = Mock()
        plotcanvas.new_shape_collection.return_value = Mock()
        options.update({
            'gerber_exp_units': units,
            'gerber_exp_integer': 2,
            'gerber_exp_decimals': 4,
            'gerber_exp_zeros': 'L',
            'excellon_exp_units': 'METRIC' if units == 'MM' else 'INCH',
            'excellon_exp_integer': 2,
            'excellon_exp_decimals': 4,
            'excellon_exp_format': 'dec',
            'excellon_exp_slot_type': 'routing',
        })
        return SimpleNamespace(
            log=Mock(), inform=Mock(), splash=None, worker_task=Mock(),
            options=options, app_units=units, new_project_signal=Mock(),
            abort_flag=False, app_obj=Mock(), plot_all=Mock(),
            register_folder=Mock(), defaults=defaults, decimals=4,
            version='test', version_date='test',
            proc_container=Mock(), plotcanvas=plotcanvas, pool=Mock(),
            collection=Mock(), file_opened=Mock(), file_saved=Mock(),
        )

    @staticmethod
    def _union(value):
        if isinstance(value, list):
            geometries = [geo for geo in value if not geo.is_empty]
        elif value is None or value.is_empty:
            geometries = []
        elif isinstance(value, GeometryCollection):
            geometries = list(value.geoms)
        else:
            geometries = [value]
        return unary_union(geometries) if geometries else GeometryCollection()

    @staticmethod
    def _inches(geometry, units):
        factor = 1 / 25.4 if units == 'MM' else 1
        return scale(geometry, xfact=factor, yfact=factor, origin=(0, 0))

    @staticmethod
    def _nested_island(geometry):
        polygons = [geometry] if geometry.geom_type == 'Polygon' else list(geometry.geoms)
        for outer in polygons:
            for ring in outer.interiors:
                hole = Polygon(ring)
                for candidate in polygons:
                    if candidate is not outer and hole.contains(candidate.representative_point()):
                        void = hole.difference(candidate)
                        return void.representative_point(), candidate.representative_point()
        raise AssertionError('fixture has no nested island to verify')

    @staticmethod
    def _hole_point(geometry):
        polygons = [geometry] if geometry.geom_type == 'Polygon' else list(geometry.geoms)
        for polygon in polygons:
            if polygon.interiors:
                return Polygon(polygon.interiors[0]).representative_point()
        raise AssertionError('fixture has no hole to verify')

    def _import_fixture(self, units):
        app = self._app(units)
        io = appIO(app)
        io._register_pcbdoc_outputs = Mock()
        objects = {}

        def create(kind, name, initialize, **kwargs):
            obj = NativeGerberObject(name, app) if kind == 'gerber' else NativeExcellonObject(name, app)
            if initialize(obj, app) == 'fail':
                return 'fail'
            objects[name] = obj
            return obj

        app.app_obj.new_object.side_effect = create
        parsed = PcbDocParser().parse_file(self.FIXTURE)
        app.collection.get_by_name.side_effect = objects.__getitem__
        result = io.import_pcbdoc_objects(
            str(self.FIXTURE), parsed, self.LAYERS, sorted(parsed.drill_groups)
        )
        self.assertIsNone(result)
        return app, io, parsed, objects

    def test_real_fixture_import_export_reimport_preserves_layers_drills_and_polarity(self):
        gerber_dir = self.FIXTURE.parent / 'Gerber'
        self.assertTrue(self.FIXTURE.is_file())
        self.assertTrue(all((gerber_dir / ('I2C_level_shifter.' + ext)).is_file()
                            for ext in self.GERBER_REFERENCES))

        for units in ('MM', 'IN'):
            with self.subTest(units=units):
                app, io, parsed, objects = self._import_fixture(units)
                self.assertEqual(sorted(parsed.layers), self.LAYERS)
                self.assertEqual(sum(len(tool.get('drills', []))
                                     for group in parsed.drill_groups.values()
                                     for tool in group.values()), 8)
                self.assertTrue(any('DGN' in warning and 'unverified' in warning
                                    for warning in parsed.warnings))
                self.assertEqual(len(objects), len(self.LAYERS) + 1)

                reimported = {}
                # the inch run checks the unit conversion on the layers that the later checks use
                checked_layers = self.LAYERS if units == 'MM' else (1, 32, 56)
                with tempfile.TemporaryDirectory() as directory:
                    for layer, (name, obj) in zip(
                            self.LAYERS,
                            [(name, obj) for name, obj in objects.items()
                             if isinstance(obj, NativeGerberObject)]):
                        self.assertEqual(obj.units, units)
                        if layer not in checked_layers:
                            continue
                        filename = Path(directory) / ('layer_%s.gbr' % layer)
                        io.export_gerber(name, str(filename), local_use=None, use_thread=False)
                        self.assertTrue(filename.is_file())
                        parser = Gerber(app)
                        self.assertNotEqual(parser.parse_file(str(filename)), 'fail', name)
                        self.assertEqual(parser.units, units)
                        reimported[layer] = self._union(parser.solid_geometry)

                    drill_name, drill_obj = next(
                        (name, obj) for name, obj in objects.items()
                        if isinstance(obj, NativeExcellonObject)
                    )
                    self.assertEqual(drill_obj.units, units)
                    filename = Path(directory) / 'drills.drl'
                    io.export_excellon(drill_name, str(filename), local_use=None, use_thread=False)
                    self.assertTrue(filename.is_file())
                    parser = Excellon(app)
                    self.assertNotEqual(parser.parse_file(str(filename)), 'fail')
                    self.assertEqual(parser.units, units)
                    self.assertEqual(sum(len(tool.get('drills', []))
                                         for tool in parser.tools.values()), 8)
                    self.assertEqual(sum(len(tool.get('slots', []))
                                         for tool in parser.tools.values()), 0)
                    expected_dia = 1.0 if units == 'MM' else 1 / 25.4
                    self.assertAlmostEqual(parser.tools[1]['tooldia'], expected_dia, delta=0.0002)

                factor = 1 if units == 'MM' else 1 / 25.4
                for layer in sorted(reimported):
                    expected = scale(
                        self._union(parsed.layers[layer]['solid_geometry']),
                        xfact=factor, yfact=factor, origin=(0, 0)
                    )
                    actual = reimported[layer]
                    tolerance = max(0.01 * factor, expected.area * 0.0001)
                    difference = expected.symmetric_difference(actual).area
                    self.assertLessEqual(difference, tolerance, "layer %s geometry differs by %s" % (layer, difference))

                top_geometry = scale(
                    self._union(parsed.layers[1]['solid_geometry']),
                    xfact=factor, yfact=factor, origin=(0, 0)
                )
                hole_point = self._hole_point(top_geometry)
                self.assertFalse(reimported[1].covers(hole_point))

                hole_point, island_point = self._nested_island(
                    scale(self._union(parsed.layers[32]['solid_geometry']),
                          xfact=factor, yfact=factor, origin=(0, 0))
                )
                self.assertFalse(reimported[32].covers(hole_point))
                self.assertTrue(reimported[32].covers(island_point))

                if units == 'MM':
                    reference = Gerber(app)
                    reference.parse_file(str(gerber_dir / 'I2C_level_shifter.GKO'))
                    gko = self._union(reference.solid_geometry)
                    generated = self._inches(reimported[56], units)
                    tolerance = 0.002
                    for actual, expected in zip(generated.bounds, gko.bounds):
                        self.assertAlmostEqual(actual, expected, delta=tolerance)
                    self.assertAlmostEqual(generated.centroid.x, gko.centroid.x, delta=tolerance)
                    self.assertAlmostEqual(generated.centroid.y, gko.centroid.y, delta=tolerance)
                    self.assertAlmostEqual(generated.bounds[2] - generated.bounds[0],
                                           gko.bounds[2] - gko.bounds[0], delta=tolerance)
                    self.assertAlmostEqual(generated.bounds[3] - generated.bounds[1],
                                           gko.bounds[3] - gko.bounds[1], delta=tolerance)

                    reference = Gerber(app)
                    reference.parse_file(str(gerber_dir / 'I2C_level_shifter.GTS'))
                    gts = self._union(reference.solid_geometry)
                    top_mask = self._inches(reimported[37], units)
                    self.assertGreaterEqual(gts.intersection(top_mask).area / gts.area, 0.99)


def _board_region(shell, bending=0):
    # A BoardRegions record: a region whose properties carry the stack data.
    data = bytearray(18)
    data[0] = 1
    struct.pack_into('<HHH', data, 3, 65535, 65535, 65535)
    data += properties({'KIND': 0, 'ISBOARDCUTOUT': 'FALSE', 'BENDINGLINECOUNT': bending})
    data += struct.pack('<I', len(shell))
    for x, y in shell:
        data += struct.pack('<dd', x / UNIT, y / UNIT)
    return b'\x0b' + block(bytes(data))


@pytest.mark.boards
class TestAltiumRigidFlexAndFonts(unittest.TestCase):
    def test_rigid_flex_board_regions_import_as_their_union(self):
        left = list(box(0, 0, 5, 10).exterior.coords)
        right = list(box(5, 0, 10, 10).exterior.coords)
        parsed = PcbDocParser()._parse_streams({'Board6': board(), 'BoardRegions':
                                                _board_region(left) + _board_region(right, bending=6)})
        self.assertAlmostEqual(parsed.board_outline.area, 100, delta=0.01)
        with self.assertRaises(ValueError):
            PcbDocParser()._parse_streams({'Board6': board(), 'BoardRegions':
                                           _board_region(list(box(0, 0, 4, 10).exterior.coords)) +
                                           _board_region(list(box(6, 0, 10, 10).exterior.coords))})
        with self.assertRaises(ValueError):
            PcbDocParser()._parse_streams({'Board6': board(), 'BoardRegions':
                                           _board_region(list(box(0, 0, 10, 10).exterior.coords), bending=2)})

    def test_embedded_fonts_accept_both_layouts_after_the_style(self):
        import zlib

        def font(name, skip, payload):
            def text(value):
                return block(value.encode('utf-16le') + b'\0\0')
            return text(name) + text(name) + text('Regular') + skip + block(zlib.compress(payload))

        streams = {'Board6': board(), 'EmbeddedFonts6': font('Old', b'\0\0\1', b'one') +
                                                           font('New', b'\1', b'two') +
                                                           font('Old2', b'\0\0\1', b'three')}
        parsed = PcbDocParser()._parse_streams(streams, {'EmbeddedFonts6': 3})
        self.assertEqual(parsed.record_counts['EmbeddedFonts6'], 3)
        self.assertEqual(parsed._fonts[('New', 'Regular')], b'two')
        self.assertEqual(parsed._fonts[('Old2', 'Regular')], b'three')

    def test_ad26_framed_inverted_text_centres_its_glyphs_in_the_frame(self):
        parsed = PcbDocParser()._parse_streams({'Board6': board(), 'Texts6': text_record(
            'HI', position=(1, 2), height=1, inverted=True, frame=(10, 2), ad26=True)})
        cover = unary_union(parsed.layers[1]['solid_geometry'])
        self.assertEqual(cover.envelope.bounds, pytest.approx((1, 2, 11, 4), abs=1e-3))
        cut = box(1, 2, 11, 4).difference(cover)
        self.assertFalse(cut.is_empty)
        self.assertEqual(((cut.bounds[0] + cut.bounds[2]) / 2, (cut.bounds[1] + cut.bounds[3]) / 2),
                         pytest.approx((6, 3), abs=0.01))

    def test_layer_name_special_string_and_plain_text_with_frame_flags(self):
        def geometry(*records):
            parsed = PcbDocParser()._parse_streams({'Board6': board(), 'Texts6': b''.join(records)})
            return parsed, unary_union(parsed.layers[1]['solid_geometry'])

        parsed, special = geometry(text_record('.LAYER_NAME'), text_record('.Legend', position=(5, 5)))
        self.assertTrue(special.equals(geometry(text_record('Layer 1'))[1]))
        self.assertEqual(sum('.Legend' in w for w in parsed.warnings), 1)
        # AD26 plain text with the border flag: no frame, the glyph ink box starts at position + margin
        record = bytearray(text_record('HI', position=(1, 2), ad26=True))
        record[5 + 230], record[5 + 132] = 1, 3
        struct.pack_into('<i', record, 5 + 111, raw(0.1))
        plain = geometry(bytes(record))[1]
        self.assertAlmostEqual(plain.area, geometry(text_record('HI'))[1].area)
        self.assertEqual(plain.bounds[:2], pytest.approx((1.1, 2.1), abs=1e-6))

    def test_stroke_alphabet_2_draws_and_a_glyph_without_shape_is_skipped_with_one_warning(self):
        for alphabet in (1, 2):
            parsed = PcbDocParser()._parse_streams({'Board6': board(), 'Texts6': text_record(
                'Pb\xe9\xe9', position=(1, 2), height=1, alphabet=alphabet)})
            self.assertEqual(sum('missing' in w for w in parsed.warnings), 1)
            self.assertGreater(unary_union(parsed.layers[1]['solid_geometry']).area, 0.1)

    def test_stroke_alphabet_2_draws_the_lowercase_sans_serif_glyphs_at_the_measured_size(self):
        parsed = PcbDocParser()._parse_streams({'Board6': board(), 'Texts6': text_record(
            'Top Layer', position=(1, 2), height=1.524, width=0.254, alphabet=2)})
        # The Gerber of "Top Layer" (W5500-EVB-Pico2) has its ink from -0.127 to 10.283 mm of the text position, the
        # descenders of p and y reach 7 of the 21 height units below the baseline.
        minx, miny, maxx, maxy = unary_union(parsed.layers[1]['solid_geometry']).bounds
        self.assertEqual((minx, maxx), pytest.approx((1 - 0.127, 1 + 10.283), abs=0.005))
        self.assertEqual((miny, maxy), pytest.approx((2 - 7 * 1.524 / 21 - 0.127, 2 + 1.524 + 0.127), abs=0.005))
        self.assertEqual(parsed.warnings, [])
        # the parentheses carry a second inner curve; the dots of i, . and : are diamonds (2 + 2 + 1 + 2 + 2 polylines)
        parsed = PcbDocParser()._parse_streams({'Board6': board(), 'Texts6': text_record(
            '(i.:)', position=(1, 2), height=1.524, width=0.254, alphabet=2)})
        self.assertEqual(len(parsed.layers[1]['follow_geometry']), 9)
        # the height of a TrueType text is the Windows cell height, the OS/2 win ascent plus win descent
        table = struct.pack('>4sIII', b'OS/2', 0, 12 + 16, 80)
        font = struct.pack('>IHHHH', 0x10000, 1, 0, 0, 0) + table + bytes(74) + struct.pack('>HH', 1884, 514) + bytes(2)
        self.assertEqual(_win_cell_height(font), 2398)


AD26_FIXTURE = Path(__file__).parent / 'fixtures' / 'boards' / 'altium' / 'AD26' / 'Bluetooth_Sentinel.PcbDoc'


@pytest.fixture(scope='module')
def ad26_board():
    parser = PcbDocParser(circle_steps=64)
    parser.parse_file(str(AD26_FIXTURE))
    return parser


@pytest.mark.boards
@pytest.mark.slow
def test_ad26_rigid_flex_board_reads_stack_regions_and_both_fonts(ad26_board):
    minx, miny, maxx, maxy = ad26_board.board_outline.bounds
    assert (minx, miny, maxx, maxy) == pytest.approx((-34.4, -12, 45.6, 43), abs=0.5)
    assert ad26_board.copper_layers == [1, 2, 3, 32]
    assert ad26_board.record_counts['EmbeddedFonts6'] == 2
    # polygon-pour tracks and arcs (flag byte 0x0e, with a polygon parent) are copper: areas of the reference Gerbers
    for layer, area in ((1, 783.5), (2, 874.9), (3, 956.07), (32, 1166.9)):
        assert unary_union(ad26_board.layers[layer]['solid_geometry']).area == pytest.approx(area, abs=0.5)
    # the inverted framed text on the bottom overlay: the frame box has its right edge at x 14.3
    bottom = unary_union(ad26_board.layers[34]['solid_geometry'])
    assert bottom.covers(Point(13.0, 26.4)) and not bottom.covers(Point(16, 26.4))
    assert 72 in ad26_board.layers
    # single-layer bottom pads (size only in the bottom slot) and their paste/mask openings
    # stroke glyphs as in the Altium GTO: the bowl of the lower-case b of "Pb" and a stroke after a 1 (5-cell advance)
    top = unary_union(ad26_board.layers[33]['solid_geometry'])
    assert top.covers(Point(12.07, 7.28)) and top.covers(Point(17.17, -2.98))
    for layer in (36, 38):
        assert unary_union(ad26_board.layers[layer]['solid_geometry']).area == pytest.approx(48.58, abs=0.5)
    # pads on the inner component layer 3 (placement top) open paste and mask on the top layers
    for layer in (35, 37):
        assert unary_union(ad26_board.layers[layer]['solid_geometry']).covers(Point(-30.40, 15.00))
    assert unary_union(ad26_board.layers[37]['solid_geometry']).area == pytest.approx(118.638, abs=0.05)
