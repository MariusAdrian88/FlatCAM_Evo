# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# Native TARGET 3001! board reader                         #
# Author: Marius Stanciu (c)                                #
# MIT Licence                                             #
# ##########################################################

"""Read native TARGET binary boards without TARGET or companion CAM files.

The binary layout was independently decoded from the supplied board. Field
semantics are described by the manufacturer's public ASCII interface:
https://server.ibfriedrich.com/wiki/ibfwikien/index.php?title=ASCII
No third-party importer implementation or font data is used.

Tested serialization versions: 10031 and 10051. Little-endian packed records; strings
are u32 byte length followed by Windows-1252 bytes. Coordinates are nanometres,
Y up. Each object starts with type/u16 component/u16 signal/i32 X/i32 Y/u8
hidden, then colour/layer/repeated type and a counted list of property strings
(alternating names and values). Object lists use 0x10/u32 count, or 0xff for
an absent list. Nets contain separate schematic and PCB lists; components
contain package and symbol lists. Schematic connection objects own a text
object, which is not counted as another member of their containing list.

The header contains three fonts, 164 bytes of drawing settings, 100 layer
functions, 100 layer relations, 100 colours, 19 bytes of project state and a
u8-counted prefix table (u16 number/string). Four root lists follow: nets,
components, free schematic objects, free board objects. Other serialization
versions are attempted with a warning; unknown object types cannot be decoded.
Display-hidden PCB artwork is still exported.
Layer 100 pads belong to all copper layers. Area/deletion layers compose the
related copper layer; each object's saved aura controls its clearance, and
NO_AURA lists the copper layers on which the item connects to the plane.
"""

from dataclasses import dataclass
import math
from pathlib import Path
import struct

from shapely.affinity import rotate, scale, translate
from shapely.geometry import LineString, MultiLineString, Point, Polygon, box
from shapely.ops import polygonize, unary_union

from appParsers.board_primitives import BoardPrimitives
from camlib import circle_quad_segs, gerber_circle_steps


class Target3001ParseError(ValueError):
    """Malformed or unsupported native TARGET board."""


class _Reader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, count):
        if count < 0 or count > len(self.data) - self.pos:
            raise Target3001ParseError('Truncated TARGET record at byte %d' % self.pos)
        result = self.data[self.pos:self.pos + count]
        self.pos += count
        return result

    def unpack(self, fmt):
        return struct.unpack('<' + fmt, self.take(struct.calcsize('<' + fmt)))

    def string(self):
        length, = self.unpack('I')
        if length > 1024 * 1024:
            raise Target3001ParseError('Invalid TARGET string length at byte %d' % (self.pos - 4))
        return self.take(length).decode('cp1252', errors='replace')

    def properties(self):
        count, = self.unpack('I')
        if count > 10000 or count % 2:
            raise Target3001ParseError('Invalid TARGET property count at byte %d' % (self.pos - 4))
        values = [self.string() for _ in range(count)]
        return dict(zip(values[::2], values[1::2]))


@dataclass
class _Item:
    kind: int
    component: int
    net: int
    x: float
    y: float
    layer: int
    properties: dict
    values: tuple
    hidden: int = 0
    colour: int = 0


class Target3001Parser:
    source_kind = 'target3001'
    UNIT = 1e-6
    TESTED_VERSIONS = (10031, 10051)
    # DIN run metrics measured independently from the supplied TARGET CAM,
    # in units of saved text height. Other glyphs use the nearest cell width;
    # the warning below distinguishes reconstructed curves from source fonts.
    TEXT_WIDTHS = {'I': 0.0, 'R': 0.45, 'N': 0.45, 'A': 0.63, 'S': 0.45,
                   'L': 0.40, 'E': 0.45, 'T': 0.45, 'P': 0.45, 'W': 0.90,
                   'D': 0.45, 'C': 0.45, 'M': 0.63, '0': 0.36, '1': 0.18, '2': 0.36,
                   '3': 0.36, '4': 0.36, '5': 0.36, '6': 0.36, '7': 0.36,
                   '8': 0.36, '9': 0.36, 'b': 0.36, 'o': 0.36, 'a': 0.45,
                   't': 0.27, 'e': 0.36, 'r': 0.23, 'y': 0.45, 'p': 0.36,
                   'c': 0.36, 'k': 0.40, 'w': 0.72, 'm': 0.72, 'i': 0.02, '-': 0.40, '(': 0.24, ')': 0.24,
                   'l': 0.14, 'f': 0.27, 'j': 0.18, '.': 0.0}
    # Advance widths of Arial for ASCII 32..126 in 1/1000 em (the standard metric
    # table); the glyph strokes themselves come from the stroke engine.
    ARIAL_ADVANCES = (
        278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556, 556,
        556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667, 611, 778,
        722, 278, 500, 667, 556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278,
        278, 278, 469, 556, 333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
        556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584)
    # Umlauts: the base letter with two short strokes above it
    UMLAUTS = {'ä': 'a', 'ö': 'o', 'ü': 'u', 'Ä': 'A', 'Ö': 'O', 'Ü': 'U'}
    NAMES = {0: 'Copper Bottom', 1: 'Inner Copper', 2: 'Copper Top',
             3: 'Silkscreen Bottom', 4: 'Silkscreen Top', 11: 'Solder Mask Bottom',
             12: 'Solder Mask Top', 13: 'Drilling', 14: 'Solder Paste Bottom',
             15: 'Solder Paste Top', 16: 'Gold Bottom', 17: 'Gold Top',
             18: 'Glue Bottom', 19: 'Glue Top', 20: 'Dimensions', 21: 'Board Outline',
             22: 'Milling', 23: 'Pad Numbers', 24: 'Documentation',
             41: 'Component Names Top', 42: 'Component Values Top',
             43: 'Component Names Bottom', 44: 'Component Values Bottom'}

    def __init__(self, app=None, circle_steps=None):
        if circle_steps is not None and (not isinstance(circle_steps, int) or circle_steps < 16):
            raise ValueError('circle_steps must be an integer of at least 16')
        self.app = app
        self._options = getattr(app, 'options', None)
        self.circle_steps = circle_steps
        self._reset()

    def _reset(self):
        self.layers = {}
        self.drill_groups = {}
        self.default_layers = []
        self.warnings = []
        self.serialization_warning = None
        self.board_outline = Polygon()
        self._items = []
        self._primitives = BoardPrimitives(self._options)
        self._warned = set()
        self._text_engine = None
        self._project_name = ''
        self._text_issues = {}

    # The text issues of one import, shown as one warning: category -> {text: [layer names]}
    TEXT_ISSUES = (
        ('font', 'drawn with the built-in stroke font (font not available)'),
        ('variable', 'skipped, text variable without a value in the board data'),
        ('glyph', 'drawn without the glyph that is not available'),
    )

    def _text_issue(self, category, text, layer_name=None):
        layers = self._text_issues.setdefault(category, {}).setdefault(text, [])
        if layer_name is not None and layer_name not in layers:
            layers.append(layer_name)

    def _warn_text_issues(self):
        lines = []
        for category, label in self.TEXT_ISSUES:
            texts = self._text_issues.get(category)
            if not texts:
                continue
            groups = {}
            for text, layers in texts.items():
                text = text.replace('\n', ' ')
                text = text if len(text) <= 40 else text[:40] + '...'
                groups.setdefault(tuple(layers), []).append('"%s"' % text)
            entries = [', '.join(names) + (' (%s)' % ', '.join(layers) if layers else '')
                       for layers, names in groups.items()]
            lines.append('- %s: %s' % (label, '; '.join(entries)))
        self._text_issues = {}
        if lines:
            self._warn('\n'.join(['TARGET texts changed on import:'] + lines))

    def _segs(self, radius):
        steps = self.circle_steps or gerber_circle_steps(self._options, radius, 'MM')
        return circle_quad_segs(steps)

    def _warn(self, message):
        if message not in self._warned:
            self._warned.add(message)
            self.warnings.append(message)

    def parse_file(self, filename):
        try:
            with open(str(filename), 'rb') as handle:
                data = handle.read(64 * 1024 * 1024 + 1)
        except OSError as error:
            self._reset()
            raise Target3001ParseError('Cannot read TARGET board: %s' % error) from error
        return self.parse_bytes(data, project_name=Path(str(filename)).stem)

    def parse_bytes(self, data, project_name=''):
        self._reset()
        self._project_name = project_name
        try:
            if len(data) > 64 * 1024 * 1024:
                raise Target3001ParseError('TARGET board exceeds the 64 MiB input limit')
            reader = _Reader(bytes(data))
            version, = reader.unpack('I')
            if version not in self.TESTED_VERSIONS:
                self.serialization_warning = (
                    'TARGET serialization version %d has not been tested (tested: %s). '
                    'Import will be attempted. Check the imported geometry before manufacturing.' %
                    (version, ', '.join(str(v) for v in self.TESTED_VERSIONS)))
                self._warn(self.serialization_warning)
            for _ in range(3):
                reader.string()
            reader.take(164)
            self._functions = tuple(reader.take(100))
            self._related = tuple(reader.take(100))
            reader.take(100 + 19)
            count, = reader.unpack('B')
            for _ in range(count):
                reader.take(2)
                reader.string()
            for _ in range(4):
                self._read_list(reader)
            # All board artwork is in the four complete object lists. The trailing
            # drawing/export preferences vary by version and are not used here.
            self._build()
        except Exception as error:
            self._reset()
            if isinstance(error, Target3001ParseError):
                raise
            raise Target3001ParseError('Cannot read TARGET board: %s' % error) from error
        return self

    def _read_list(self, reader, depth=0):
        if depth > 32:
            raise Target3001ParseError('TARGET object nesting is too deep')
        marker, = reader.unpack('B')
        if marker == 255:
            return
        count, = reader.unpack('I')
        if marker != 16 or count > 1000000 or count > len(reader.data) - reader.pos:
            raise Target3001ParseError('Invalid TARGET object list at byte %d' % (reader.pos - 5))
        for _ in range(count):
            self._read_item(reader, depth + 1)

    def _read_item(self, reader, depth):
        if len(self._items) >= 1000000:
            raise Target3001ParseError('Too many TARGET objects')
        if self.app is not None and getattr(self.app, 'abort_flag', False):
            raise Target3001ParseError('TARGET import cancelled')
        start = reader.pos
        kind, component, net, x, y, hidden = reader.unpack('BHHiiB')
        colour, layer, repeated = reader.unpack('BBB')
        if kind != repeated or not 1 <= kind <= 15 or kind in (9, 14) or layer > 200 or hidden > 1:
            raise Target3001ParseError('Unsupported TARGET object at byte %d (type %d)' % (start, kind))
        props = reader.properties()
        if kind == 1:
            values = reader.unpack('iiiiBB')  # end X/Y, width, aura, hatched, rounded
        elif kind == 2:
            values = reader.unpack('fiiBBBBBHH')
            self._read_item(reader, depth + 1)  # pin-number text, not a sibling
        elif kind == 3:
            values = reader.unpack('fBiiiiiH')  # angle, shape, width/height, aura, drill, offset, number
        elif kind == 4:
            values = reader.unpack('iiii')
        elif kind == 5:
            values = reader.unpack('iif')  # height, width, angle
        elif kind == 6:
            values = reader.unpack('iiiiiiiff')  # end point, centre, radius, width, aura, start/end
        elif kind == 7:
            values = reader.unpack('i')
        elif kind == 8:
            text = reader.string()
            values = (text, *reader.unpack('iifBBBB'), reader.string())
        elif kind == 10:
            values = tuple(reader.string() for _ in range(6))
            reader.take(5)
            self._read_list(reader, depth)
            self._read_list(reader, depth)
            reader.take(5)  # simulation index and component state
        elif kind == 11:
            values = (reader.string(), reader.string())
            reader.take(5)
            self._read_list(reader, depth)
        elif kind == 12:
            values = (reader.string(), reader.string(), *reader.unpack('HBf'))
        elif kind == 15:
            values = (*reader.unpack('i'), reader.string())  # design-check marker radius and message
        else:  # signal and its schematic / PCB objects
            values = (reader.string(),)
            self._read_list(reader, depth)
            self._read_list(reader, depth)
            reader.take(8)
            reader.string()
            reader.string()
            reader.take(48)  # net electrical/simulation parameters
            reader.string()  # trailing text, empty in older boards, the net name in v34 boards
        self._items.append(_Item(kind, component, net, x * self.UNIT, y * self.UNIT, layer, props, values, hidden, colour))

    def _stroke(self, points, width, rounded=True):
        if not math.isfinite(width) or not 0 < width < 100:
            raise Target3001ParseError('Invalid TARGET stroke width %s' % width)
        follow = Point(points[0]) if len(set(points)) == 1 else LineString(points)
        solid = follow.buffer(width / 2, quad_segs=self._segs(width / 2),
                              cap_style='round' if rounded else 'square')
        return solid, follow

    @staticmethod
    def _bracket(char):
        # Round bracket in the glyph units of the stroke engine. The CAM export draws it as a
        # smooth arc from 0.21 text heights below the baseline up to the cap height, not as
        # the engine's short polyline, which reads like '<' and '>'.
        points = []
        for step in range(9):
            t = step / 4.0 - 1.0
            at = -0.21 + (t + 1) / 2 * 1.11
            y = at / 0.135 if at < 0 else at / 0.15
            points.append((2 * t * t if char == '(' else 2 - 2 * t * t, y))
        return (tuple(points),)

    def _text_shape(self, item):
        text, height, width, angle, strength, inflexible, mirrored, function, font = item.values
        height, width = height * self.UNIT, width * self.UNIT
        # A text with language variants stores them as '$%&LANGUAGE' properties (spaces as DEL, 0x7f);
        # the English variant is used, other texts keep their base text. The name and value texts of a
        # component also carry the markers, with a placeholder ('0', 'K0') instead of a translation; they
        # keep the saved text.
        if not item.component:
            text = item.properties.get('$%&ENGLISH', text)
        text = text.replace('\x7f', ' ')
        if text.startswith('!') and text[1:].isalpha() and text.isupper():
            # A text variable. TARGET fills !PROJEKT with the project (file) name, which is
            # not stored in the board data; other variables are not known.
            value = self._project_name if text == '!PROJEKT' else ''
            if not value:
                self._text_issue('variable', text)
            text = value
        if not text.strip():
            return Polygon(), LineString(), 0.0, 0.0
        if not all(math.isfinite(v) for v in (height, width, angle)) or min(height, width) <= 0:
            raise Target3001ParseError('Invalid TARGET text dimensions')
        if not 0 < strength <= 100:
            raise Target3001ParseError('Invalid TARGET text stroke strength')
        if self._text_engine is None:
            from appParsers.ParseKiCadPcb import KiCadPcbParser
            self._text_engine = KiCadPcbParser(app=self.app, circle_steps=self.circle_steps)
        engine = self._text_engine
        self._warn('TARGET text is drawn with reconstructed stroke lettering; '
                   'the exact source font curves may differ.')
        # X/Y already stores the placed baseline origin, including ALIGN_RIGHT
        # and MULTILINE placement. Reapplying justification moves whole strings.
        # The named DIN font's widths/advances scale with height, not the saved
        # generic character-width field. Its cap height is 90%, tracking 23%.
        # The ARIAL font, unlike DIN, runs on the saved character width: the string
        # lengths that ALIGN_RIGHT texts store (ARXY) equal the Arial advances at an
        # em of 2.26 * width (label texts exactly, wide texts within 8 %).
        arial = font.upper() == 'ARIAL'
        em = 2.26 * width
        paths = []
        pen, baseline = 0.0, 0.0
        for char in text:
            if char == '\n':
                pen, baseline = 0.0, baseline - height * 1.4
                continue
            if arial:
                advance = (self.ARIAL_ADVANCES[ord(char) - 32] if 32 <= ord(char) < 127 else 556) / 1000 * em
            if char.isspace():
                pen += advance if arial else height * 0.43
                continue
            glyph = engine._glyphs.get(char)
            if char == 'I':
                glyph = (((0, 0), (0, 6)),)
            elif char == 'R':
                # Bowl: a half circle of 3 units height from the cap height to the mid bar at half
                # the cap height; the leg starts at the end of the bowl and runs to the bottom right.
                bowl = tuple((2 + 2 * math.cos(math.radians(90 - 22.5 * k)),
                              4.5 + 1.5 * math.sin(math.radians(90 - 22.5 * k))) for k in range(9))
                glyph = (((0, 0), (0, 6), *bowl, (0, 3)), ((2, 3), (4, 0)))
            elif char == 'K':
                # Both arms start on the stem at a third of the cap height, as in the CAM export.
                glyph = (((0, 0), (0, 6)), ((0, 2), (4, 6)), ((1.6, 3.6), (4, 0)))
            elif char == '1':
                # Stem on the right edge without a foot; the flag runs at 45 degrees (the advance is
                # 0.18 heights, so it spans 1.2 glyph units of height), as in TARGET's CAM export.
                glyph = (((0, 4.8), (2, 6), (2, 0)),)
            elif char == 'r':
                # The arm runs flat to the right end at the x-height; the engine's r hooks down at the end.
                glyph = (((0, 4), (0, 0)), ((0, 2), (1.2, 4), (3.6, 4)))
            elif char == 'i':
                # A plain stem with its dot; the engine's i has a flag at the top left.
                glyph = (((0, 0), (0, 4)), ((0, 5), (0, 6)))
            elif char == '4':
                # The crossbar sits at a quarter of the cap height (the engine's 4 has it at the middle).
                glyph = (((3, 0), (3, 6), (0, 1.5), (4, 1.5)),)
            elif char == '.':
                glyph = (((0, 0), (0, 0.6)),)
            elif char in '()':
                glyph = self._bracket(char)
            elif char == 'ß':
                glyph = (((0, 0), (0, 4), (1, 5.4), (2.4, 5.4), (3.2, 4.6), (3.2, 3.8), (2.4, 3.1), (1.4, 3.1),
                          (2.4, 3.1), (3.4, 2.4), (3.4, 0.9), (2.4, 0), (1.2, 0)),)
            elif char in self.UMLAUTS:
                base = engine._glyphs[self.UMLAUTS[char]]
                top = 7.6 if char.isupper() else 5.2
                glyph = (*base, ((1, top), (1, top + 0.3)), ((3, top), (3, top + 0.3)))
            if glyph is None:
                self._text_issue('glyph', text)
                pen += advance if arial else height * 0.59
                continue
            xmin = min(x for path in glyph for x, _ in path)
            xmax = max(x for path in glyph for x, _ in path)
            if arial:
                glyph_width = max(advance - 0.12 * em, 0.4 * advance)
            else:
                glyph_width = self.TEXT_WIDTHS.get(self.UMLAUTS.get(char, char),
                                                   0.36 if char.islower() else 0.45) * height
            for path in glyph:
                points = []
                for x, y in path:
                    x = pen + (x - xmin) * glyph_width / (xmax - xmin or 1)
                    if char.islower() and 0 <= y <= 4:
                        y *= 0.59 / 4
                    elif char.islower() and y > 4:
                        y = 0.59 + (y - 4) * 0.31 / 2
                    elif y < 0:
                        y *= 0.135
                    else:
                        y *= 0.15
                    points.append((x, baseline + y * height))
                paths.append(LineString(points))
            # The ink gap between DIN letters is a tenth of the height, so the pitch adds the stroke width.
            pen += advance if arial else glyph_width + height * (0.1 + strength / 100)
        follow = MultiLineString(paths)
        radius = height * strength / 200
        solid = follow.buffer(radius, quad_segs=self._segs(radius))
        if mirrored:
            solid = scale(solid, xfact=-1, yfact=1, origin=(0, 0))
            follow = scale(follow, xfact=-1, yfact=1, origin=(0, 0))
        solid = translate(rotate(solid, angle, origin=(0, 0)), item.x, item.y)
        follow = translate(rotate(follow, angle, origin=(0, 0)), item.x, item.y)
        return solid, follow, 0.0, 0.0

    def _shape(self, item):
        values = item.values
        if item.kind == 1:
            x2, y2, width, aura, hatched, rounded = values
            if hatched:
                raise Target3001ParseError('Hatched TARGET lines are not supported')
            solid, follow = self._stroke([(item.x, item.y), (x2 * self.UNIT, y2 * self.UNIT)],
                                         width * self.UNIT, bool(rounded))
            return solid, follow, aura * self.UNIT, width * self.UNIT
        if item.kind == 3:
            angle, form, w, h, aura, drill, offset, number = values
            w, h = w * self.UNIT, h * self.UNIT
            if not all(math.isfinite(v) for v in (angle, w, h)) or min(w, h) < 0:
                raise Target3001ParseError('Invalid TARGET pad dimensions')
            if form == 0:
                solid = Point(0, 0).buffer(w / 2, quad_segs=self._segs(w / 2))
            elif form == 1:
                # TARGET chamfers every corner by a quarter of the shorter side
                # at 45 degrees (the reference CAM macro of a 2.54 x 1.27 pad cuts 0.3175 on both axes).
                c = min(w, h) / 4
                solid = Polygon([(-w/2, -h/2 + c), (-w/2 + c, -h/2), (w/2 - c, -h/2),
                                 (w/2, -h/2 + c), (w/2, h/2 - c), (w/2 - c, h/2),
                                 (-w/2 + c, h/2), (-w/2, h/2 - c)])
            elif form == 2:
                solid = box(-w / 2, -h / 2, w / 2, h / 2)
                radius = float(item.properties.get('RECT_ROUNDED', '0')) * min(w, h) / 200
                if radius:
                    solid = box(-w/2 + radius, -h/2 + radius, w/2 - radius, h/2 - radius).buffer(
                        radius, quad_segs=self._segs(radius))
            elif form == 3:
                radius = min(w, h) / 2
                ends = [(-max(w - h, 0) / 2, -max(h - w, 0) / 2),
                        (max(w - h, 0) / 2, max(h - w, 0) / 2)]
                solid, _ = self._stroke(ends, 2 * radius)
            elif form == 4 and 'POLY_PAD' in item.properties:
                points = [tuple(float(v) * self.UNIT for v in p.split(','))
                          for p in item.properties['POLY_PAD'].split(';')]
                solid = Polygon(points)
            else:
                raise Target3001ParseError('Unsupported TARGET pad form %d' % form)
            if not solid.is_valid:
                raise Target3001ParseError('Invalid TARGET pad polygon')
            solid = translate(rotate(solid, angle, origin=(0, 0)), item.x, item.y)
            return solid, Point(item.x, item.y), aura * self.UNIT, 0.0
        if item.kind == 4:
            solid = Polygon([(item.x, item.y), (values[0] * self.UNIT, values[1] * self.UNIT),
                             (values[2] * self.UNIT, values[3] * self.UNIT)])
            return solid, solid.boundary, 0.0, 0.0
        if item.kind == 5:
            h, w, angle = values
            corners = [(0, 0), (w * self.UNIT, 0), (w * self.UNIT, h * self.UNIT), (0, h * self.UNIT)]
            solid = translate(rotate(Polygon(corners), angle, origin=(0, 0)), item.x, item.y)
            return solid, solid.boundary, 0.0, 0.0
        if item.kind == 6:
            ex, ey, cx, cy, saved_radius, width, aura, start, end = values
            ex, ey, cx, cy = (v * self.UNIT for v in (ex, ey, cx, cy))
            radius = math.hypot(ex - cx, ey - cy)
            if not all(math.isfinite(v) for v in (radius, start, end)) or radius < 0:
                raise Target3001ParseError('Invalid TARGET arc')
            if radius == 0:
                # A zero-radius arc is a dot of the pen width.
                solid, follow = self._stroke([(cx, cy)], width * self.UNIT)
                return solid, follow, aura * self.UNIT, width * self.UNIT
            sweep = (end - start) % 360 or 360
            count = max(2, math.ceil(self._segs(radius) * 4 * sweep / 360))
            points = [(cx + radius * math.cos(math.radians(start + sweep * i / count)),
                       cy + radius * math.sin(math.radians(start + sweep * i / count)))
                      for i in range(count + 1)]
            solid, follow = self._stroke(points, width * self.UNIT)
            return solid, follow, aura * self.UNIT, width * self.UNIT
        if item.kind == 7:
            radius = values[0] * self.UNIT
            if radius <= 0:
                raise Target3001ParseError('Invalid TARGET filled circle radius')
            centre = Point(item.x, item.y)
            solid = centre.buffer(radius, quad_segs=self._segs(radius))
            return solid, centre, 0.0, 0.0
        if item.kind == 8:
            return self._text_shape(item)
        return None

    def _build(self):
        copper = [layer for layer, role in enumerate(self._functions) if role in (0, 1, 2)]
        shapes = []
        outlines = []
        for item in self._items:
            if item.layer > 100 or item.kind in (2, 10, 11, 12, 13, 15):
                continue
            shape = self._shape(item)
            if shape is None:
                raise Target3001ParseError('Unsupported TARGET artwork type %d' % item.kind)
            shapes.append((item, *shape))
            if item.layer < 100 and self._functions[item.layer] == 21:
                outlines.append(shape[1])
        edges = unary_union(outlines)
        self.board_outline = unary_union(list(polygonize(edges)))
        if self.board_outline.is_empty:
            raise Target3001ParseError('TARGET board has no closed outline')
        kept = []
        for entry in shapes:
            item, solid = entry[0], entry[1]
            if item.kind == 8 and not solid.is_empty:
                layer_name = 'all copper layers' if item.layer >= 100 else self.NAMES.get(
                    self._functions[item.layer], 'Layer %d' % item.layer)
                if item.layer >= 100 or self._functions[item.layer] in (0, 1, 2, 5, 6, 7, 8, 9, 10):
                    self._text_issue('font', item.values[0], layer_name)
            kept.append(entry)
        shapes = kept
        self._warn_text_issues()
        # TARGET's CAM exporter measures from the lower-left of the outline.
        xmin, ymin, _, _ = self.board_outline.bounds
        origin = (-xmin, -ymin)
        self.board_outline = translate(self.board_outline, *origin)
        solids, follows, negative, planes = {}, {}, {}, {}
        for item, solid, follow, aura, width in shapes:
            if item.layer == 100:
                layers = copper
            else:
                layers = [item.layer]
            for layer in layers:
                role = self._functions[layer]
                if role in (8, 9, 10):
                    planes.setdefault(self._related[layer], []).append((item.net, solid))
                    continue
                if role in (5, 6, 7):
                    negative.setdefault(self._related[layer], []).append(solid)
                    continue
                if role in (13, 23, 25, 30):
                    continue
                self._add(layer, solid, follow, width, item, solids, follows)
            if item.kind == 3:
                self._pad_outputs(item, solid, origin, copper, solids, follows)
        for layer, entries in planes.items():
            pours = []
            for net, plane in entries:
                clearance = list(negative.get(layer, []))
                for item, solid, follow, aura, width in shapes:
                    if item.layer not in (layer, 100):
                        continue
                    if item.kind == 3 and solid.is_empty and item.values[5] > 0:
                        radius = item.values[5] * self.UNIT / 2 + aura
                        clearance.append(Point(item.x, item.y).buffer(radius, quad_segs=self._segs(radius)))
                        continue
                    no_aura = {int(value) for value in item.properties.get('NO_AURA', '').split(',') if value}
                    if item.net == net and layer in no_aura:
                        continue
                    if aura > 0:
                        clearance.append(solid.buffer(aura, quad_segs=self._segs(aura)))
                pours.append(plane.difference(unary_union(clearance)))
            solids.setdefault(layer, []).extend(pours)
        for layer in sorted(solids):
            merged = unary_union(solids[layer])
            if merged.is_empty:
                continue
            role = self._functions[layer]
            result = {'name': self.NAMES.get(role, 'Layer %d' % layer),
                      'solid_geometry': [translate(p, *origin) for p in BoardPrimitives._polygons(merged)],
                      'follow_geometry': [translate(p, *origin) for p in follows.get(layer, [])],
                      'tools': {}}
            # Recorded source features use the same origin as the composed layer.
            for tool, record in self._primitives.layers.get(layer, []):
                record['solid'] = translate(record['solid'], *origin)
                record['follow'] = translate(record['follow'], *origin)
            self._primitives.finish(layer, result)
            if not result.get('preserve_primitives'):
                result['tools'] = {0: {'type': 'REG', 'size': 0.0,
                                      'geometry': [{'solid': p} for p in result['solid_geometry']]}}
            self.layers[layer] = result
            if role in (0, 1, 2, 3, 4, 11, 12, 14, 15, 21, 41, 42, 43, 44):
                self.default_layers.append(layer)

    def _add(self, layer, solid, follow, width, item, solids, follows):
        if solid.is_empty:
            return
        solids.setdefault(layer, []).append(solid)
        follows.setdefault(layer, []).append(follow)
        if width:
            # A circular Gerber aperture would round a square-ended TARGET line.
            # Leave those strokes in the composed regions instead.
            if item.kind != 1 or item.values[-1]:
                self._primitives.stroke(layer, solid, follow, width)
        elif item.kind == 3:
            angle, form, w, h, *_ = item.values
            shape = {0: 'circle', 2: 'rect', 3: 'oval'}.get(form, 'block')
            if 'RECT_ROUNDED' in item.properties:
                shape = 'block'
            self._primitives.flash(layer, solid, follow, shape, w * self.UNIT, h * self.UNIT, angle)

    def _pad_outputs(self, item, solid, origin, copper, solids, follows):
        angle, form, w, h, aura, drill, offset, number = item.values
        if drill < 0 or offset:
            raise Target3001ParseError('Unsupported TARGET offset drill')
        if drill:
            groups = self.drill_groups.setdefault('PTH', {})
            diameter = drill * self.UNIT
            tool = next((v for v in groups.values() if v['tooldia'] == diameter), None)
            if tool is None:
                tool = {'tooldia': diameter, 'drills': [], 'slots': []}
                groups[len(groups) + 1] = tool
            tool['drills'].append(Point(item.x + origin[0], item.y + origin[1]))
        for layer, role in enumerate(self._functions):
            parent = self._related[layer]
            if parent not in copper or item.layer not in (parent, 100):
                continue
            if role in (11, 12):
                flags = int(item.properties.get('SOLDERSTOP', '0'))
                # TARGET's CAM closes the mask only for flag 3 (tented vias, both
                # sides). Flag 1 (castellated module pads) is open on both sides.
                if flags & 3 == 3:
                    continue
                if not solid.is_empty and drill > min(w, h):
                    # A pad smaller than its bore still opens the entire bore
                    # in the mask. Zero-size mechanical pads have no mask flash.
                    centre = Point(item.x, item.y)
                    radius = drill * self.UNIT / 2
                    opening = solid.union(centre.buffer(radius, quad_segs=self._segs(radius)))
                    solids.setdefault(layer, []).append(opening)
                    follows.setdefault(layer, []).append(centre)
                    self._primitives.flash(layer, opening, centre, 'block',
                                           max(w, drill) * self.UNIT, max(h, drill) * self.UNIT)
                    continue
            elif role in (14, 15):
                if drill or int(item.properties.get('SOLDERPASTE', '0')):
                    continue
            else:
                continue
            self._add(layer, solid, Point(item.x, item.y), 0.0, item, solids, follows)
