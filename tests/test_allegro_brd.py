import struct
import unittest
import warnings

from shapely.geometry import Point
from shapely.ops import unary_union

from appParsers.ParseAllegroBrd import AllegroBrdParseError, AllegroBrdParser
from camlib import circle_quad_segs, gerber_circle_steps


"""Allegro 17.2 importer safety net: one synthetic board, and damaged or unknown files."""

# Synthetic Allegro 17.2 boards, built byte by byte from the layout in the ParseAllegroBrd docstring and the
# sample boards. Coordinates are in the board's mils * 1000 (unit code 1, divisor 1000): 1 mil = 1000 = 0.0254 mm.

MM = 1000 / 0.0254


def circle_area(radius):
    # the area of a circle as the parsers draw it: the steps of the Gerber circle preference (adaptive by default)
    return Point(0, 0).buffer(radius, quad_segs=circle_quad_segs(gerber_circle_steps(None, radius))).area


SH_CIRCLE, SH_RECT = 0x02, 0x06


def u32(value):
    return struct.pack('<I', value & 0xFFFFFFFF)


def put(buf, offset, value, fmt='<i'):
    struct.pack_into(fmt, buf, offset, value)


class Builder:
    """Collects strings and blocks and writes a complete file."""

    def __init__(self, layers=('TOP', 'BOTTOM'), magic=0x00140400, role=1):
        self.magic = magic
        self.role = role
        self.strings = {}
        self.blocks = []
        self.next_key = 0x5BA20000
        self.layer_names = list(layers)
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
        names = [self.string(name) for name in self.layer_names]
        block = bytearray(8 + 12 * len(names))
        block[0] = 0x2A
        put(block, 2, len(names), '<H')
        for i, sid in enumerate(names):
            put(block, 4 + 12 * i, sid, '<I')
        put(block, len(block) - 4, self.layer_list_key, '<I')
        return block

    def build(self):
        header = bytearray(0x1200)
        put(header, 0, self.magic, '<I')
        put(header, 4, 3, '<I')
        put(header, 8, self.role, '<I')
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

    # ---- block builders (all return the key of the new block)

    def padstack(self, name, comps, drill=0.0, plated=True, layers=2, start=0, slot=(0.0, 0.0), ptype=0):
        """comps: {slot index: (shape code, w, h, ox, oy, z1)}, sizes in mm."""
        block = bytearray(192 + (21 + 4 * layers) * 36)
        key = self.key()
        block[0] = 0x1C
        block[3] = start
        put(block, 4, key, '<I')
        put(block, 12, self.string(name), '<I')
        block[28] = ptype
        block[30] = 0x21 if plated else 0x01
        put(block, 44, layers, '<H')
        put(block, 64, round(drill * MM))
        put(block, 76, round(slot[0] * MM))
        put(block, 80, round(slot[1] * MM))
        for index, (shape, w, h, ox, oy, z1) in comps.items():
            e = 192 + 36 * index
            block[e] = shape
            for offset, value in ((8, w), (12, h), (16, z1), (20, ox), (24, oy)):
                put(block, e + offset, round(value * MM))
        self.add(block)
        return key

    def through_padstack(self, name, diameter, drill, mask=None, layers=2, plated=True, shape=SH_CIRCLE, slot=(0, 0)):
        comps = {14: (shape, mask or diameter + 0.4, mask or diameter + 0.4, 0, 0, 0),
                 15: (shape, mask or diameter + 0.4, mask or diameter + 0.4, 0, 0, 0)}
        for g in range(layers):
            comps[21 + 4 * g + 2] = (shape, diameter, diameter, 0, 0, 0)
        return self.padstack(name, comps, drill=drill, layers=layers, plated=plated, slot=slot)

    def smd_padstack(self, name, shape, w, h, mask=None, paste=None):
        comps = {23: (shape, w, h, 0, 0, 0), 14: (shape, mask or w, mask or h, 0, 0, 0)}
        if paste:
            comps[16] = (shape, paste, paste, 0, 0, 0)
        return self.padstack(name, comps, layers=1)

    def footprint(self, x, y, rot, pads, bottom=False):
        """pads: list of (local x mm, local y mm, padstack key, local rotation deg)."""
        key = self.key()
        placed_keys = [self.key() for _ in pads]
        for i, (px, py, stack, prot) in enumerate(pads):
            pad = bytearray(44)
            pad[0] = 0x0D
            pad_key = self.key()
            put(pad, 4, pad_key, '<I')
            put(pad, 16, round(px * MM))
            put(pad, 20, round(py * MM))
            put(pad, 24, stack, '<I')
            put(pad, 40, round(prot * 1000))
            self.add(pad)
            placed = bytearray(84)
            placed[0] = 0x32
            placed[2] = 0x0C
            put(placed, 4, placed_keys[i], '<I')
            put(placed, 24, placed_keys[i + 1] if i + 1 < len(pads) else key, '<I')
            put(placed, 28, key, '<I')
            put(placed, 36, pad_key, '<I')
            self.add(placed)
        inst = bytearray(72)
        inst[0] = 0x2D
        inst[2] = 3 if bottom else 0
        put(inst, 4, key, '<I')
        put(inst, 28, round(rot * 1000))
        put(inst, 32, round(x * MM))
        put(inst, 36, round(y * MM))
        put(inst, 48, placed_keys[0] if pads else 0, '<I')
        self.add(inst)
        return key

    def segment(self, key, nxt, owner, width, p1, p2):
        seg = bytearray(44)
        seg[0] = 0x15
        put(seg, 4, key, '<I')
        put(seg, 8, nxt, '<I')
        put(seg, 12, owner, '<I')
        put(seg, 24, round(width * MM))
        for i, value in enumerate((p1[0], p1[1], p2[0], p2[1])):
            put(seg, 28 + 4 * i, round(value * MM))
        return seg

    def chain(self, owner, parts):
        """parts: functions (key, next key) -> block; returns the key of the first one."""
        keys = [self.key() for _ in parts]
        for i, make in enumerate(parts):
            self.add(make(keys[i], keys[i + 1] if i + 1 < len(parts) else owner))
        return keys[0]

    def polyline(self, owner, points, width=0.0, closed=False):
        pts = list(points) + ([points[0]] if closed else [])
        parts = [(lambda k, n, a=pts[i], b=pts[i + 1]: self.segment(k, n, owner, width, a, b))
                 for i in range(len(pts) - 1)]
        return self.chain(owner, parts)

    def track(self, layer, points, width):
        key = self.key()
        first = self.polyline(key, points, width)
        block = bytearray(68)
        block[0] = 0x05
        block[2], block[3] = 0x06, layer
        put(block, 4, key, '<I')
        put(block, 56, first, '<I')
        self.add(block)
        return key

    def shape(self, cls, sub, points, voids=(), parent=0x5ACE831B):
        key = self.key()
        first = self.polyline(key, points, closed=True)
        kout = 0
        void_keys = []
        for void in voids:
            vkey = self.key()
            void_keys.append((vkey, void))
        for i, (vkey, void) in enumerate(void_keys):
            seg = self.polyline(vkey, void, closed=True)
            block = bytearray(36)
            block[0] = 0x34
            block[2], block[3] = cls, sub
            put(block, 4, vkey, '<I')
            put(block, 8, void_keys[i + 1][0] if i + 1 < len(void_keys) else key, '<I')
            put(block, 24, seg, '<I')
            self.add(block)
        if void_keys:
            kout = void_keys[0][0]
        block = bytearray(76)
        block[0] = 0x28
        block[2], block[3] = cls, sub
        put(block, 4, key, '<I')
        put(block, 12, parent, '<I')
        put(block, 36, kout, '<I')
        put(block, 40, first, '<I')
        self.add(block)
        return key

def layers_of(parsed):
    return {name: unary_union(layer['solid_geometry']) for name, layer in parsed.layers.items()}


def parse(builder):
    return AllegroBrdParser().parse_bytes(builder.build())


class TestAllegroImport(unittest.TestCase):
    def test_track_and_round_pad_copper_mask_and_drill(self):
        builder = Builder()
        stack = builder.through_padstack('PAD60', 1.524, 0.914, mask=1.905)
        builder.footprint(10, 10, 0, [(0, 0, stack, 0), (2.54, 0, stack, 0)])
        builder.track(0, [(10, 10), (12.54, 10)], 0.3)
        parsed = parse(builder)
        self.assertEqual(list(parsed.layers), ['TOP', 'BOTTOM', 'SOLDERMASK_TOP', 'SOLDERMASK_BOTTOM'])
        layers = layers_of(parsed)
        disc = circle_area(0.762)
        self.assertAlmostEqual(layers['BOTTOM'].area, 2 * disc, delta=0.01)
        # the track between the pad centres adds its part outside the two pads
        self.assertAlmostEqual(layers['TOP'].area, 2 * disc + 0.3 * (2.54 - 1.524), delta=0.02)
        self.assertAlmostEqual(layers['SOLDERMASK_TOP'].area, 2 * circle_area(0.9525), delta=0.01)
        self.assertEqual(parsed.default_layers, list(parsed.layers))
        self.assertEqual({g: [(round(t['tooldia'], 3), len(t['drills'])) for t in tools.values()]
                          for g, tools in parsed.drill_groups.items()}, {'PTH': [(0.914, 2)]})
        points = sorted((p.x, p.y) for p in parsed.drill_groups['PTH'][1]['drills'])
        self.assertAlmostEqual(points[0][0], 10.0, places=3)
        self.assertAlmostEqual(points[1][0], 12.54, places=3)
        self.assertEqual(parsed.copper_layers, ['TOP', 'BOTTOM'])
        self.assertEqual(parsed.layers['TOP']['name'], 'ETCH/TOP')


class TestAllegroDamagedFiles(unittest.TestCase):
    def assertRaisesWith(self, text, data):
        with self.assertRaises(AllegroBrdParseError) as context:
            AllegroBrdParser().parse_bytes(data)
        self.assertIn(text, str(context.exception))

    @staticmethod
    def _sample():
        builder = Builder(layers=('TOP', 'BOTTOM'))
        stack = builder.through_padstack('PAD', 1.5, 0.9)
        builder.footprint(10, 10, 90, [(0, 0, stack, 0), (2.54, 0, stack, 0)])
        builder.track(0, [(10, 10), (20, 10), (20, 20)], 0.25)
        builder.shape(0x06, 1, [(22, 22), (40, 22), (40, 40), (22, 40)])
        return builder.build()

    def test_unknown_unsupported_and_truncated_files_are_clean_errors(self):
        self.assertRaisesWith('empty or too short', b'')
        self.assertRaisesWith('unknown release', b'MZ' + bytes(5000))
        self.assertRaisesWith('Allegro 15.x boards are not supported', Builder(magic=0x00120A0C).build())
        data = self._sample()
        AllegroBrdParser().parse_bytes(data)
        with warnings.catch_warnings():
            warnings.simplefilter('error', RuntimeWarning)
            for cut in list(range(0, len(data), 7)) + [len(data) - 1, len(data) - 4]:
                for fix_size in (False, True):
                    blob = bytearray(data[:cut])
                    if fix_size and len(blob) >= 0x24:
                        put(blob, 0x20, len(blob), '<I')
                    with self.subTest(cut=cut, fix_size=fix_size):
                        try:
                            AllegroBrdParser().parse_bytes(bytes(blob))
                        except AllegroBrdParseError as error:
                            self.assertFalse(str(error).startswith('Cannot read Allegro board:'), str(error))
                        else:
                            # only a cut at a block boundary with a corrected size field is a valid shorter file
                            self.assertTrue(fix_size, 'a truncated file with the old size field was accepted')
