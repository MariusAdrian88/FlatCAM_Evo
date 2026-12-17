import math
import struct
import unittest

from shapely.geometry import Point
from shapely.ops import unary_union

from appParsers.ParseAllegroBrd import AllegroBrdParser, AllegroBrdParseError
from appParsers.ParseAllegroBrd16 import AllegroBrd16Parser, is_16x, parse_into


# Synthetic Allegro 16.x boards, built byte by byte from the 16.x layout (see the ParseAllegroBrd16 docstring).
# Coordinates are in mils * 1000 (unit code 1, divisor 1000): 1 mm = 1000 / 0.0254 board units.

MM = 1000 / 0.0254
MAGIC_164, MAGIC_166 = 0x00130C03, 0x00131504


def u32(value):
    return struct.pack('<I', value & 0xFFFFFFFF)


def put(buf, offset, value, fmt='<i'):
    struct.pack_into(fmt, buf, offset, value)


def swapped_double(value):
    low, high = struct.unpack('<II', struct.pack('<d', value))
    return u32(high) + u32(low)


class Builder16:
    """Strings and blocks of a 16.4 or 16.6 board, written as a complete file."""

    def __init__(self, magic=MAGIC_166, layers=('TOP', 'BOTTOM')):
        self.magic = magic
        self.layer_names = list(layers)
        self.inline_names = magic == MAGIC_164          # 16.4 keeps the layer names in the layer list
        self.strings = {}
        self.blocks = []
        self.next_key = 0x5BA20000
        self.layer_list_key = self.key()
        self.add(self.layer_list())

    def key(self):
        self.next_key += 1
        return self.next_key

    def string(self, text):
        sid = 0xD9A20000 + len(self.strings) * 4 + 1
        self.strings[sid] = text
        return sid

    def add(self, block):
        self.blocks.append(bytes(block))
        return block

    def layer_list(self):
        entry = 36 if self.inline_names else 12
        block = bytearray(8 + entry * len(self.layer_names))
        block[0] = 0x2A
        put(block, 2, len(self.layer_names), '<H')
        for i, name in enumerate(self.layer_names):
            if self.inline_names:
                block[4 + entry * i:4 + entry * i + len(name)] = name.encode('latin-1')
            else:
                put(block, 4 + entry * i, self.string(name), '<I')
        put(block, len(block) - 4, self.layer_list_key, '<I')
        return block

    def build(self):
        header = bytearray(0x1200)
        put(header, 0, self.magic, '<I')
        put(header, 4, 3, '<I')
        put(header, 8, 1, '<I')
        header[0x180] = 1
        put(header, 0x194, len(self.strings), '<I')
        put(header, 0x26C, 1000, '<I')
        for i in range(25):
            put(header, 0x430 + 8 * i + 4, self.layer_list_key if i < 6 else 0, '<I')
        body = bytearray()
        for sid, text in self.strings.items():
            raw = text.encode('latin-1') + b'\0'
            raw += bytes((-len(raw)) % 4)
            body += u32(sid) + raw
        for block in self.blocks:
            body += block
        data = bytearray(header) + body
        put(data, 0x20, len(data), '<I')
        return bytes(data)

    # ---- block builders

    def padstack(self, name, diameter, drill, layers=2, plated=True):
        """A round through padstack of `layers` copper layers: pads, no mask."""
        newer = self.magic == MAGIC_166
        head, fixed = (88, 11) if newer else (84, 10)
        comps = fixed + 3 * layers
        block = bytearray(head + comps * 28 - 4)
        key = self.key()
        block[0] = 0x1C
        put(block, 4, key, '<I')
        put(block, 12, self.string(name), '<I')
        put(block, 16, round(drill * MM))
        block[41] = 0x01 if plated else 0x02
        put(block, 50, layers, '<H')
        for g in range(layers):
            e = head + 28 * (fixed + 3 * g + 2)
            block[e] = 0x02
            put(block, e + 4, round(diameter * MM))
            put(block, e + 8, round(diameter * MM))
        self.add(block)
        return key

    def net(self):
        """A net assignment block (0x04): word 3 of a via, track or shape of the net refers to it."""
        block = bytearray(20)
        block[0] = 0x04
        key = self.key()
        put(block, 4, key, '<I')
        self.add(block)
        return key

    def footprint_definition(self):
        block = bytearray(72 if self.magic == MAGIC_166 else 68)
        block[0] = 0x2B
        key = self.key()
        put(block, 4, key, '<I')
        self.add(block)
        return key

    def film(self, layers, keeps_unconnected_pads):
        """A film (0x38) with its layer list (0x39) and one node (0x3A) per copper layer it plots."""
        film_key, list_key = self.key(), self.key()
        nodes = [self.key() for _ in layers]
        block = bytearray(52 if self.magic == MAGIC_166 else 64)
        block[0] = 0x38
        put(block, 4, film_key, '<I')
        put(block, 12, list_key, '<I')
        self.add(block)
        block = bytearray(60)
        block[0] = 0x39
        put(block, 4, list_key, '<I')
        put(block, 8, film_key, '<I')
        put(block, 12, nodes[0], '<I')
        put(block, 44, 0x10000 if keeps_unconnected_pads else 0, '<I')
        self.add(block)
        for i, layer in enumerate(layers):
            block = bytearray(16)
            block[0], block[2], block[3] = 0x3A, 0x06, layer
            put(block, 4, nodes[i], '<I')
            put(block, 8, nodes[i + 1] if i + 1 < len(nodes) else list_key, '<I')
            self.add(block)

    def via(self, x, y, stack, flag=0x10, net=0):
        block = bytearray(72)
        block[0] = 0x33
        block[2] = 0x12
        block[3] = flag
        put(block, 4, self.key(), '<I')
        put(block, 12, net, '<I')
        put(block, 24, round(x * MM))
        put(block, 28, round(y * MM))
        put(block, 36, stack, '<I')
        self.add(block)

    def track(self, layer, segments, width, owner=0):
        """segments: ('line', (x1, y1), (x2, y2)) or ('arc', start, end, centre, clockwise), in mm; owner: its net
        assignment or footprint definition."""
        keys = [self.key() for _ in segments]
        track_key = self.key()
        block = bytearray(60)
        block[0], block[2], block[3] = 0x05, 0x06, layer
        put(block, 4, track_key, '<I')
        put(block, 12, owner, '<I')
        put(block, 48, keys[0], '<I')
        self.add(block)
        for i, segment in enumerate(segments):
            following = keys[i + 1] if i + 1 < len(keys) else track_key
            if segment[0] == 'line':
                seg = bytearray(40)
                seg[0] = 0x15
                coords = (*segment[1], *segment[2])
                start = 24
            else:
                seg = bytearray(80)
                seg[0] = 0x01
                seg[3] = 0x40 if segment[4] else 0
                coords = (*segment[1], *segment[2])
                start = 24
                seg[40:48] = swapped_double(segment[3][0] * MM)
                seg[48:56] = swapped_double(segment[3][1] * MM)
                seg[56:64] = swapped_double(math.hypot(segment[1][0] - segment[3][0], segment[1][1] - segment[3][1]) * MM)
            put(seg, 4, keys[i], '<I')
            put(seg, 8, following, '<I')
            put(seg, 12, track_key, '<I')
            put(seg, 20, round(width * MM))
            for k, value in enumerate(coords):
                put(seg, start + 4 * k, round(value * MM))
            self.add(seg)


def layers_of(parsed):
    return {name: unary_union(layer['solid_geometry']) for name, layer in parsed.layers.items()}


class TestAllegro16Synthetic(unittest.TestCase):
    def test_shape_symbol_pads_with_outline_only_sizes_keep_flashes(self):
        from test_allegro_brd import export_layer
        builder = Builder16()
        shape_key = builder.key()
        vertices = [(-0.6, -0.4), (0.6, -0.4), (0.2, 0.5), (-0.6, -0.4)]
        keys = [builder.key() for _ in range(3)]
        for i in range(3):
            segment = bytearray(40)
            segment[0] = 0x15
            put(segment, 4, keys[i], '<I')
            put(segment, 8, keys[i + 1] if i < 2 else shape_key, '<I')
            put(segment, 12, shape_key, '<I')
            for j, value in enumerate((*vertices[i], *vertices[i + 1])):
                put(segment, 24 + 4 * j, round(value * MM))
            builder.add(segment)
        shape = bytearray(68)
        shape[0] = 0x28
        put(shape, 4, shape_key, '<I')
        put(shape, 12, builder.footprint_definition(), '<I')
        put(shape, 32, keys[0], '<I')
        builder.add(shape)
        stack = builder.padstack('SHAPE', 0.6, 0.3)
        block = bytearray(builder.blocks[-1])
        for slot in (1, 13, 16):
            at = 88 + 28 * slot
            block[at] = 0x16
            put(block, at + 4, 0)
            put(block, at + 8, 0)
            put(block, at + 12, round(0.2 * MM))
            put(block, at + 16, round(-0.1 * MM))
            put(block, at + 20, shape_key, '<I')
        builder.blocks[-1] = bytes(block)
        builder.via(20, 30, stack)
        parsed = AllegroBrd16Parser().parse_bytes(builder.build())
        self.assertEqual(set(parsed.layers), {'TOP', 'BOTTOM', 'SOLDERMASK_TOP'})
        for name, layer in parsed.layers.items():
            records = [r for t in layer['tools'].values() if t['type'] == 'AB' for r in t['geometry']]
            self.assertEqual(len(records), 1, name)
            self.assertLess(records[0]['follow'].distance(Point(20.2, 29.9)), 0.00003)
            exported, code = export_layer(layer)
            self.assertEqual(code.count('D03*'), 1)
            self.assertLess(unary_union(exported.solid_geometry).symmetric_difference(
                records[0]['solid']).area, 1e-5)

    def test_rotated_filled_rectangles_keep_source_flashes(self):
        from types import SimpleNamespace
        from test_allegro_brd import export_layer
        for magic in (MAGIC_164, MAGIC_166):
            builder = Builder16(magic)
            for cls, sub in ((0x06, 0), (0x09, 0xF4), (0x09, 0xED)):
                block = bytearray(52)
                block[0], block[2], block[3] = 0x24, cls, sub
                put(block, 4, builder.key(), '<I')
                for i, value in enumerate((10, 20, 12, 21)):
                    put(block, 20 + i * 4, round(value * MM))
                put(block, 48, 37000)
                builder.add(block)
            data = builder.build()
            parsed = AllegroBrd16Parser().parse_bytes(data)
            regions = AllegroBrd16Parser(app=SimpleNamespace(options={'gerber_board_import_mode': 'regions'})) \
                .parse_bytes(data)
            self.assertEqual(set(parsed.layers), {'TOP', 'SOLDERMASK_TOP', 'PASTEMASK_TOP'})
            for name, layer in parsed.layers.items():
                records = [r for t in layer['tools'].values() if t['type'] == 'AB' for r in t['geometry']]
                self.assertEqual(len(records), 1, name)
                self.assertTrue(records[0]['follow'].equals(records[0]['solid'].centroid))
                original = unary_union(regions.layers[name]['solid_geometry'])
                self.assertTrue(unary_union(layer['solid_geometry']).equals(original))
                exported, code = export_layer(layer)
                self.assertEqual(code.count('D03*'), 1)
                self.assertLess(unary_union(exported.solid_geometry).symmetric_difference(original).area, 1e-5)

    def test_16_4_and_16_6_boards_are_read(self):
        for magic, name in ((MAGIC_164, '16.4'), (MAGIC_166, '16.6')):
            with self.subTest(release=name):
                builder = Builder16(magic, layers=('TOP', 'BOTTOM'))
                builder.track(0, [('line', (0, 0), (10, 0))], 0.3)
                parsed = AllegroBrd16Parser().parse_bytes(builder.build())
                self.assertEqual(parsed.version, name)
                self.assertEqual(parsed.copper_layers, ['TOP', 'BOTTOM'])
                top = layers_of(parsed)['TOP']
                self.assertAlmostEqual(top.bounds[2], 10.15, places=2)
                self.assertTrue(top.contains(Point(5, 0)))

    def test_a_clockwise_arc_takes_the_short_way(self):
        # the direction bit of a 16.x arc is bit 6 of the 4th header byte
        for clockwise, inside in ((True, (7.07, 7.07)), (False, (-7.07, -7.07))):
            with self.subTest(clockwise=clockwise):
                builder = Builder16()
                builder.track(0, [('arc', (0, 10), (10, 0), (0, 0), clockwise)], 0.3)
                top = layers_of(AllegroBrd16Parser().parse_bytes(builder.build()))['TOP']
                self.assertTrue(top.contains(Point(inside)))
                self.assertFalse(top.contains(Point(-inside[0], -inside[1])))

    def test_vias_and_their_holes_but_not_the_footprint_definition_copper(self):
        builder = Builder16()
        stack = builder.padstack('VIA16', 0.6, 0.3)
        builder.via(5, 5, stack, 0x10)
        builder.via(8, 5, stack, 0x90)
        builder.via(20, 5, stack, 0x80)
        builder.track(0, [('line', (0, 10), (10, 10))], 0.3, owner=builder.footprint_definition())
        parsed = AllegroBrd16Parser().parse_bytes(builder.build())
        holes = [(round(point.x, 3), round(point.y, 3)) for tool in parsed.drill_groups['PTH'].values()
                 for point in tool['drills']]
        self.assertEqual(sorted(holes), [(5.0, 5.0), (8.0, 5.0)])
        self.assertAlmostEqual(list(parsed.drill_groups['PTH'].values())[0]['tooldia'], 0.3, places=3)
        top = layers_of(parsed)['TOP']
        self.assertTrue(top.contains(Point(5.2, 5)))
        self.assertFalse(top.intersects(Point(20, 5)) or top.intersects(Point(5, 10)))

    def test_inner_pads_without_copper_of_their_net_follow_the_film_option(self):
        for keeps in (True, False):
            with self.subTest(film_keeps_unconnected_pads=keeps):
                builder = Builder16(layers=('TOP', 'IN1', 'IN2', 'BOTTOM'))
                stack = builder.padstack('VIA4', 0.6, 0.3, layers=4)
                net = builder.net()
                builder.via(5, 5, stack, net=net)
                builder.via(20, 5, stack, net=net)
                builder.track(1, [('line', (5, 5), (10, 5))], 0.2, owner=net)
                builder.film([1], keeps)
                builder.film([0], True)
                layers = layers_of(AllegroBrd16Parser().parse_bytes(builder.build()))
                self.assertTrue(layers['IN1'].contains(Point(5, 5.25)))      # the pad its track reaches
                self.assertEqual(layers['IN1'].contains(Point(20, 5.25)), keeps)
                self.assertTrue(layers['TOP'].contains(Point(20, 5.25)))     # outer pads stay

    def test_only_connected_inner_pads_keep_flash_records(self):
        from types import SimpleNamespace
        builder = Builder16(layers=('TOP', 'IN1', 'IN2', 'BOTTOM'))
        stack = builder.padstack('VIA4', 0.6, 0.3, layers=4)
        net = builder.net()
        builder.via(5, 5, stack, net=net)
        builder.via(20, 5, stack, net=net)
        builder.track(1, [('line', (5, 5), (10, 5))], 0.2, owner=net)
        builder.film([1], False)
        builder.film([0], True)
        parsed = AllegroBrd16Parser(app=SimpleNamespace(options={'gerber_board_import_mode': 'primitives'})) \
            .parse_bytes(builder.build())
        records = [r for t in parsed.layers['IN1']['tools'].values() for r in t['geometry']]
        flashes = [r['follow'] for r in records if isinstance(r.get('follow'), Point)]
        self.assertEqual(len(flashes), 1)
        self.assertLess(flashes[0].distance(Point(5, 5)), 0.00002)  # the builder quantizes board coordinates

    def test_16_x_data_is_routed_for_the_base_reader(self):
        builder = Builder16()
        builder.track(0, [('line', (0, 0), (10, 0))], 0.3)
        data = builder.build()
        self.assertTrue(is_16x(data))
        self.assertFalse(is_16x(struct.pack('<I', 0x00140400) + data[4:]))
        owner = AllegroBrdParser()
        self.assertIs(parse_into(owner, data), owner)
        self.assertEqual(owner.version, '16.6')
        self.assertTrue(unary_union(owner.layers['TOP']['solid_geometry']).contains(Point(5, 0)))

    def test_other_releases_and_damaged_files_are_refused_by_name(self):
        good = Builder16().build()
        with self.assertRaises(AllegroBrdParseError) as context:
            AllegroBrd16Parser().parse_bytes(struct.pack('<I', 0x00140400) + good[4:])
        self.assertIn('Not an Allegro 16.x board', str(context.exception))
        with self.assertRaises(AllegroBrdParseError) as context:
            AllegroBrd16Parser().parse_bytes(struct.pack('<I', 0x00120A0C) + good[4:])
        self.assertIn('Allegro 15.x boards are not supported', str(context.exception))
        with self.assertRaises(AllegroBrdParseError) as context:
            AllegroBrd16Parser().parse_bytes(good[:-8])
        self.assertIn('truncated or damaged', str(context.exception))
        with self.assertRaises(AllegroBrdParseError) as context:
            AllegroBrd16Parser().parse_bytes(good[:0x400])
        self.assertIn('header is incomplete', str(context.exception))
