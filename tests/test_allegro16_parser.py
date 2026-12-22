import math
import struct
import unittest

from shapely.geometry import Point
from shapely.ops import unary_union

from appParsers.ParseAllegroBrd import AllegroBrdParseError
from appParsers.ParseAllegroBrd16 import AllegroBrd16Parser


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
