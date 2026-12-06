"""Embedded FontoBene strokes and LibrePCB text layout, without font substitution.

Coordinates use the native nine-unit cap height. Layout follows LibrePCB's
StrokeFont and StrokeTextPathBuilder (including stroke-width-aware auto spacing).
"""

import math
import re


class StrokeFont:
    def __init__(self, text):
        header, separator, body = text.partition('---')
        if not separator:
            raise ValueError('Missing FontoBene header')
        fields = {}
        section = None
        for line in header.splitlines():
            if line.strip().startswith('['):
                section = line.strip()
            if '=' in line and not line.lstrip().startswith('#') and section != '[user]':
                key, value = line.split('=', 1)
                fields[key.strip()] = value.strip()
        if fields.get('format') != 'FontoBene' or not fields.get('format_version', '').startswith('1.'):
            raise ValueError('Unsupported FontoBene format')
        self.monospace_width = (self._number(fields['monospace_width'])
                                if 'monospace_width' in fields else None)
        if self.monospace_width is not None and self.monospace_width <= 0:
            raise ValueError('Non-positive FontoBene monospace width')
        self.letter_spacing = self._number(fields.get('letter_spacing', '0'))
        self.line_spacing = self._number(fields.get('line_spacing', '9'))
        self._glyphs = {}
        self._decoded_glyphs = {}
        glyph_header = re.compile(r'^\[([0-9A-F]{4,6})\]')
        current = None
        for line in body.splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            match = glyph_header.match(line)
            if match:
                current = int(match.group(1), 16)
                if current in self._glyphs:
                    raise ValueError('Duplicate FontoBene glyph')
                self._glyphs[current] = []
            elif current is None:
                raise ValueError('FontoBene data before first glyph')
            else:
                self._glyphs[current].append(line)

    @staticmethod
    def _number(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError('Non-finite FontoBene coordinate')
        return number

    def _glyph(self, code, parents=()):
        if not parents and code not in self._glyphs:
            # Match LibrePCB StrokeFont::accessor's native replacement list.
            equivalent = {0x00B5: 0x03BC, 0x03BC: 0x00B5, 0x2126: 0x03A9, 0x03A9: 0x2126}
            replacement = equivalent.get(code)
            if replacement in self._glyphs:
                code = replacement
            elif 0xFFFD in self._glyphs:
                code = 0xFFFD
        if code in parents or code not in self._glyphs:
            raise ValueError('Missing or cyclic FontoBene glyph U+%04X' % code)
        if code in self._decoded_glyphs:
            return self._decoded_glyphs[code]
        paths, spacing = [], None
        for line in self._glyphs[code]:
            if line.startswith('@'):
                inherited, inherited_spacing = self._glyph(int(line[1:], 16), parents + (code,))
                paths.extend(inherited)
                if inherited_spacing is not None:
                    spacing = inherited_spacing
            elif line.startswith('~'):
                spacing = self._number(line[1:])
            else:
                vertices = []
                for vertex in line.split(';'):
                    values = [self._number(value) for value in vertex.split(',')]
                    if len(values) not in (2, 3):
                        raise ValueError('Invalid FontoBene vertex')
                    if len(values) == 3 and abs(values[2]) > 9:
                        raise ValueError('Invalid FontoBene arc angle')
                    vertices.append((values[0], values[1], values[2] * 20 if len(values) == 3 else 0))
                if not vertices:
                    raise ValueError('Empty FontoBene polyline')
                paths.append(tuple(vertices))
        result = (tuple(paths), spacing)
        self._decoded_glyphs[code] = result
        return result

    def stroke(self, text, height, width, letter_spacing, line_spacing, align, upside_down, arc_points):
        scale = height / 9
        letter_gap = (height * self.letter_spacing / 9 + width if letter_spacing == 'auto'
                      else height * self._number(letter_spacing))
        line_gap = (height * self.line_spacing / 9 + width if line_spacing == 'auto'
                    else height * self._number(line_spacing))
        lines = []
        for line in text.split('\n'):
            paths, offset, extent = [], 0.0, 0.0
            for index, character in enumerate(line):
                glyph, space = self._glyph(ord(character))
                space = space or 0
                strokes = []
                for vertices in glyph:
                    points = [(vertices[0][0] * scale, vertices[0][1] * scale)]
                    for start, end in zip(vertices, vertices[1:]):
                        points.extend(arc_points((start[0] * scale, start[1] * scale),
                                                 (end[0] * scale, end[1] * scale), start[2])[1:])
                    strokes.append(points)
                if self.monospace_width is not None:
                    # FontoBene 4.1.2: center each glyph in a fixed-width cell,
                    # including whitespace cells, with global spacing between cells.
                    cell = self.monospace_width * scale
                    if strokes:
                        xs = [x for points in strokes for x, _y in points]
                        shift = (cell - max(xs) - min(xs)) / 2
                        paths.extend([[(x + offset + shift, y) for x, y in points]
                                      for points in strokes])
                    extent = offset + cell
                    offset = extent + letter_gap
                elif strokes:
                    xs = [x for points in strokes for x, _y in points]
                    shift = -min(xs) if index == 0 else 0
                    paths.extend([[(x + offset + shift, y) for x, y in points] for points in strokes])
                    extent = offset + max(xs) + shift
                    offset = extent + space * scale + letter_gap
                elif space:
                    extent = offset + space * scale
                    offset = extent + letter_gap
            lines.append((paths, extent))
        total_width = max((extent for _paths, extent in lines), default=0)
        total_height = height + line_gap * (len(lines) - 1)
        horizontal, vertical = align
        if horizontal not in ('left', 'center', 'right') or vertical not in ('bottom', 'center', 'top'):
            raise ValueError('Unsupported LibrePCB text alignment')
        cx = {'left': total_width / 2, 'center': 0, 'right': -total_width / 2}[horizontal]
        cy = {'bottom': total_height / 2, 'center': 0, 'top': -total_height / 2}[vertical]
        result = []
        for index, (paths, extent) in enumerate(lines):
            xoff = {'left': 0, 'center': -extent / 2, 'right': -extent}[horizontal]
            yoff = {'bottom': line_gap * (len(lines) - index - 1),
                    'center': line_gap * (len(lines) - index - 1) - total_height / 2,
                    'top': -height - line_gap * index}[vertical]
            for points in paths:
                placed = [(x + xoff, y + yoff) for x, y in points]
                if upside_down:
                    placed = [(2 * cx - x, 2 * cy - y) for x, y in placed]
                result.append(placed)
        return result
