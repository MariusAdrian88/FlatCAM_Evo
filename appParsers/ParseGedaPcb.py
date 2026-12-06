# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# Native gEDA PCB (.pcb) geometry reader                   #
# Author: Marius Stanciu (c)                               #
# MIT Licence                                             #
# ##########################################################

"""Read the text boards of gEDA pcb (the ``.pcb`` format) without gEDA pcb.

The format is the S-expression-like save format of gEDA pcb: a ``PCB`` header with the
board size, ``Groups`` that map logical layers onto the physical copper stack, ``Layer``
blocks that own the free lines, arcs, texts and copper polygons, and ``Element`` blocks
that own pads, pins and the footprint artwork. Each value carries its own unit, and a bare
length is a centimil (1/100 mil) in a square-bracket record and a mil in a legacy
parenthesis record. The board file uses a Y-down frame, so the output is converted to the
Y-up frame of the CAM files.

The copper stack, solder mask, paste, silkscreen, outline and every named drawing layer are
produced from the saved geometry. Through-hole pins and vias are placed on every active
copper layer, a ``clearpoly`` pour clears the pads, pins, vias and clearline traces on its
layer (thermals leave their spokes), polygon ``Hole`` contours and island limits follow the
saved ``PolyArea``/``fullpoly`` settings, and the outline is turned into a board area that
keeps its cutouts while the visible outline layer stays the drawn stroke. Text is drawn with
the ``Symbol``/``SymbolLine`` font embedded in the board, following gEDA's own glyph
normalisation, advance, stroke-width clamp, rotation and solder-side mirroring, and each
``Element`` contributes its reference-designator label. A native fabrication drawing is
generated with gEDA's ``PrintFab`` drill markers, drill chart, outline and title, and saved
fabrication/drawing layers are kept beside it.
"""

import math
import re

from shapely import LineString, Point, Polygon, box, set_precision
from shapely.ops import polygonize, unary_union

from appParsers.ParseKiCadPcb import KiCadPcbParser


class GedaPcbParseError(ValueError):
    """Malformed gEDA board or geometry that cannot be represented safely."""


_LENGTH = re.compile(r'^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*'
                     r'(umil|cmil|mil|inch|in|nm|um|mm|m|km|px)?\s*$')
_MAX_NESTING = 256
_CMIL_MM = 0.000254
_MIL_MM = 0.0254
_UNITS_MM = {'umil': _MIL_MM / 1000000.0, 'cmil': _CMIL_MM, 'mil': _MIL_MM,
             'inch': 25.4, 'in': 25.4, 'nm': 1e-6, 'um': 1e-3, 'mm': 1.0,
             'm': 1000.0, 'km': 1000000.0, 'px': 1e-6}
DEFAULT_FONT_MM = 40 * _MIL_MM
# gEDA writes flags either symbolically ("square,onsolder") or as a numeric mask.
_FLAG_BITS = {'clearpoly': 0x0010, 'nopaste': 0x10000, 'hole': 0x0008,
              'clearline': 0x0020, 'fullpoly': 0x0020, 'onsolder': 0x0080,
              'square': 0x0100, 'usetherm': 0x0400, 'onsilk': 0x0400,
              'octagon': 0x0800, 'edge2': 0x4000}
# gEDA's layer types, in guess_layertype order. A name is matched as a substring, and a
# name without any match is copper.
_LAYER_TYPES = ('copper', 'silk', 'mask', 'paste', 'outline', 'route', 'keepout',
                'fab', 'assy', 'notes')
# Names gEDA's heuristic does not know but that are clearly not fabrication copper.
_NAMED_TYPES = (
    ('vscore', ('v-score', 'vscore', 'v score', 'score')),
    ('mechanical', ('mechanical', 'mech')),
    ('route', ('mill', 'rout')),
    ('keepout', ('keepout', 'keep-out', 'keep out', 'courtyard')),
    ('outline', ('dimension', 'board edge')),
    ('fab', ('fabrication', 'fab')),
    ('assy', ('assembly', 'assy')),
    ('notes', ('documentation', 'document', 'note', 'comment')),
    ('silk', ('legend', 'silkscreen')),
    ('mask', ('solder mask', 'soldermask')),
    ('paste', ('solder paste', 'solderpaste')),
)
_CANONICAL_NAMES = {'Top': 'Top', 'Bottom': 'Bottom',
                    'TopMask': 'Top Mask', 'BottomMask': 'Bottom Mask',
                    'TopPaste': 'Top Paste', 'BottomPaste': 'Bottom Paste',
                    'TopSilk': 'Top Silk', 'BottomSilk': 'Bottom Silk',
                    'Outline': 'Board Outline', 'Fabrication': 'Fabrication',
                    'Assembly': 'Assembly', 'Documentation': 'Documentation',
                    'Mechanical': 'Mechanical', 'VScore': 'V-Score',
                    'Route': 'Route', 'Keepout': 'Keepout'}
_FIXED_ORDER = ('TopMask', 'BottomMask', 'TopPaste', 'BottomPaste',
                'TopSilk', 'BottomSilk', 'Outline', 'Fabrication', 'Assembly',
                'Documentation', 'Mechanical', 'VScore', 'Route', 'Keepout')
_MASK_FRAME_MM = 3 * _MIL_MM
_GROUND_FRAME_MM = 15 * _MIL_MM
# PrintFab, print.c: a 150 mil text base, an 8 mil pen, a 10 mil outline and 16 mil marks.
_FAB_TEXT_MM = 150 * _MIL_MM
_FAB_LINE_MM = 8 * _MIL_MM
_FAB_OUTLINE_MM = 10 * _MIL_MM
_FAB_MARK_MM = 16 * _MIL_MM

# gEDA's built-in default font (pcb's src/default_font), used when a board file carries no
# Symbol records.  Values are (cell delta, strokes) in mil: x1, y1, x2, y2, thickness.
_DEFAULT_FONT = {
    ' ':(18,()),
    '!':(12,((0,35,0,40,8),(0,0,0,25,8))),
    '"':(12,((0,0,0,10,8),(10,0,10,10,8))),
    '#':(12,((0,25,20,25,8),(0,15,20,15,8),(15,10,15,30,8),(5,10,5,30,8))),
    '$':(12,((15,5,20,10,8),(5,5,15,5,8),(0,10,5,5,8),(0,10,0,15,8),(0,15,5,20,8),(5,20,15,20,8),(15,20,20,25,8),(20,25,20,30,8),(15,35,20,30,8),(5,35,15,35,8),(0,30,5,35,8),(10,0,10,40,8))),
    '%':(12,((0,5,0,10,8),(0,5,5,0,8),(5,0,10,0,8),(10,0,15,5,8),(15,5,15,10,8),(10,15,15,10,8),(5,15,10,15,8),(0,10,5,15,8),(0,40,40,0,8),(35,40,40,35,8),(40,30,40,35,8),(35,25,40,30,8),(30,25,35,25,8),(25,30,30,25,8),(25,30,25,35,8),(25,35,30,40,8),(30,40,35,40,8))),
    '&':(12,((0,35,5,40,8),(0,5,0,15,8),(0,5,5,0,8),(0,25,15,10,8),(5,40,10,40,8),(10,40,20,30,8),(0,15,25,40,8),(5,0,10,0,8),(10,0,15,5,8),(15,5,15,10,8),(0,25,0,35,8))),
    "'":(12,((0,10,10,0,8))),
    '(':(12,((0,35,5,40,8),(0,5,5,0,8),(0,5,0,35,8))),
    ')':(12,((0,0,5,5,8),(5,5,5,35,8),(0,40,5,35,8))),
    '*':(12,((0,10,20,30,8),(0,30,20,10,8),(0,20,20,20,8),(10,10,10,30,8))),
    '+':(12,((0,20,20,20,8),(10,10,10,30,8))),
    ',':(12,((0,50,10,40,8))),
    '-':(12,((0,20,20,20,8))),
    '.':(12,((0,40,5,40,8))),
    '/':(12,((0,35,30,5,8))),
    '0':(12,((0,35,5,40,8),(0,5,0,35,8),(0,5,5,0,8),(5,0,15,0,8),(15,0,20,5,8),(20,5,20,35,8),(15,40,20,35,8),(5,40,15,40,8),(0,30,20,10,8))),
    '1':(12,((0,8,8,0,8),(8,0,8,40,8),(0,40,15,40,8))),
    '2':(12,((0,5,5,0,8),(5,0,20,0,8),(20,0,25,5,8),(25,5,25,15,8),(0,40,25,15,8),(0,40,25,40,8))),
    '3':(12,((0,5,5,0,8),(5,0,15,0,8),(15,0,20,5,8),(15,40,20,35,8),(5,40,15,40,8),(0,35,5,40,8),(5,18,15,18,8),(20,5,20,13,8),(20,23,20,35,8),(20,23,15,18,8),(20,13,15,18,8))),
    '4':(12,((0,25,20,0,8),(0,25,25,25,8),(20,0,20,40,8))),
    '5':(12,((0,0,20,0,8),(0,0,0,20,8),(0,20,5,15,8),(5,15,15,15,8),(15,15,20,20,8),(20,20,20,35,8),(15,40,20,35,8),(5,40,15,40,8),(0,35,5,40,8))),
    '6':(12,((15,0,20,5,8),(5,0,15,0,8),(0,5,5,0,8),(0,5,0,35,8),(0,35,5,40,8),(15,18,20,23,8),(0,18,15,18,8),(5,40,15,40,8),(15,40,20,35,8),(20,23,20,35,8))),
    '7':(12,((5,40,25,0,8),(0,0,25,0,8))),
    '8':(12,((0,35,5,40,8),(0,27,0,35,8),(0,27,7,20,8),(7,20,13,20,8),(13,20,20,27,8),(20,27,20,35,8),(15,40,20,35,8),(5,40,15,40,8),(0,13,7,20,8),(0,5,0,13,8),(0,5,5,0,8),(5,0,15,0,8),(15,0,20,5,8),(20,5,20,13,8),(13,20,20,13,8))),
    '9':(12,((5,40,20,20,8),(20,5,20,20,8),(15,0,20,5,8),(5,0,15,0,8),(0,5,5,0,8),(0,5,0,15,8),(0,15,5,20,8),(5,20,20,20,8))),
    ':':(12,((0,15,5,15,8),(0,25,5,25,8))),
    ';':(12,((0,40,10,30,8),(10,15,10,20,8))),
    '<':(12,((0,20,10,10,8),(0,20,10,30,8))),
    '=':(12,((0,15,20,15,8),(0,25,20,25,8))),
    '>':(12,((0,10,10,20,8),(0,30,10,20,8))),
    '?':(12,((10,20,10,25,8),(10,35,10,40,8),(0,5,0,10,8),(0,5,5,0,8),(5,0,15,0,8),(15,0,20,5,8),(20,5,20,10,8),(10,20,20,10,8))),
    '@':(12,((0,0,0,30,8),(0,30,10,40,8),(10,40,40,40,8),(50,25,50,0,8),(50,0,40,-10,8),(40,-10,10,-10,8),(10,-10,0,0,8),(15,10,15,20,8),(15,20,20,25,8),(20,25,30,25,8),(30,25,35,20,8),(35,20,40,25,8),(35,20,35,5,8),(35,10,30,5,8),(20,5,30,5,8),(20,5,15,10,8),(40,25,50,25,8))),
    'A':(12,((0,10,0,40,8),(0,10,7,0,8),(7,0,18,0,8),(18,0,25,10,8),(25,10,25,40,8),(0,20,25,20,8))),
    'B':(12,((0,40,20,40,8),(20,40,25,35,8),(25,23,25,35,8),(20,18,25,23,8),(5,18,20,18,8),(5,0,5,40,8),(0,0,20,0,8),(20,0,25,5,8),(25,5,25,13,8),(20,18,25,13,8))),
    'C':(12,((7,40,20,40,8),(0,33,7,40,8),(0,7,0,33,8),(0,7,7,0,8),(7,0,20,0,8))),
    'D':(12,((5,0,5,40,8),(18,0,25,7,8),(25,7,25,33,8),(18,40,25,33,8),(0,40,18,40,8),(0,0,18,0,8))),
    'E':(12,((0,18,15,18,8),(0,40,20,40,8),(0,0,0,40,8),(0,0,20,0,8))),
    'F':(12,((0,0,0,40,8),(0,0,20,0,8),(0,18,15,18,8))),
    'G':(12,((20,0,25,5,8),(5,0,20,0,8),(0,5,5,0,8),(0,5,0,35,8),(0,35,5,40,8),(5,40,20,40,8),(20,40,25,35,8),(25,25,25,35,8),(20,20,25,25,8),(10,20,20,20,8))),
    'H':(12,((0,0,0,40,8),(25,0,25,40,8),(0,20,25,20,8))),
    'I':(12,((0,0,10,0,8),(5,0,5,40,8),(0,40,10,40,8))),
    'J':(12,((7,0,15,0,8),(15,0,15,35,8),(10,40,15,35,8),(5,40,10,40,8),(0,35,5,40,8),(0,35,0,30,8))),
    'K':(12,((0,0,0,40,8),(0,20,20,0,8),(0,20,20,40,8))),
    'L':(12,((0,0,0,40,8),(0,40,20,40,8))),
    'M':(12,((0,0,0,40,8),(0,0,15,20,8),(15,20,30,0,8),(30,0,30,40,8))),
    'N':(12,((0,0,0,40,8),(0,0,25,40,8),(25,0,25,40,8))),
    'O':(12,((0,5,0,35,8),(0,5,5,0,8),(5,0,15,0,8),(15,0,20,5,8),(20,5,20,35,8),(15,40,20,35,8),(5,40,15,40,8),(0,35,5,40,8))),
    'P':(12,((5,0,5,40,8),(0,0,20,0,8),(20,0,25,5,8),(25,5,25,15,8),(20,20,25,15,8),(5,20,20,20,8))),
    'Q':(12,((0,5,0,35,8),(0,5,5,0,8),(5,0,15,0,8),(15,0,20,5,8),(20,5,20,30,8),(10,40,20,30,8),(5,40,10,40,8),(0,35,5,40,8),(10,25,20,40,8))),
    'R':(12,((0,0,20,0,8),(20,0,25,5,8),(25,5,25,15,8),(20,20,25,15,8),(5,20,20,20,8),(5,0,5,40,8),(13,20,25,40,8))),
    'S':(12,((20,0,25,5,8),(5,0,20,0,8),(0,5,5,0,8),(0,5,0,15,8),(0,15,5,20,8),(5,20,20,20,8),(20,20,25,25,8),(25,25,25,35,8),(20,40,25,35,8),(5,40,20,40,8),(0,35,5,40,8))),
    'T':(12,((0,0,20,0,8),(10,0,10,40,8))),
    'U':(12,((0,0,0,35,8),(0,35,5,40,8),(5,40,15,40,8),(15,40,20,35,8),(20,0,20,35,8))),
    'V':(12,((0,0,10,40,8),(10,40,20,0,8))),
    'W':(12,((0,0,0,20,8),(0,20,5,40,8),(5,40,15,20,8),(15,20,25,40,8),(25,40,30,20,8),(30,20,30,0,8))),
    'X':(12,((0,40,25,0,8),(0,0,25,40,8))),
    'Y':(12,((0,0,10,20,8),(10,20,20,0,8),(10,20,10,40,8))),
    'Z':(12,((0,0,25,0,8),(0,40,25,0,8),(0,40,25,40,8))),
    '[':(12,((0,0,5,0,8),(0,0,0,40,8),(0,40,5,40,8))),
    '\\':(12,((0,5,30,35,8))),
    ']':(12,((0,0,5,0,8),(5,0,5,40,8),(0,40,5,40,8))),
    '^':(12,((0,5,5,0,8),(5,0,10,5,8))),
    '_':(12,((0,40,20,40,8))),
    'a':(12,((15,20,20,25,8),(5,20,15,20,8),(0,25,5,20,8),(0,25,0,35,8),(0,35,5,40,8),(20,20,20,35,8),(20,35,25,40,8),(5,40,15,40,8),(15,40,20,35,8))),
    'b':(12,((0,0,0,40,8),(0,35,5,40,8),(5,40,15,40,8),(15,40,20,35,8),(20,25,20,35,8),(15,20,20,25,8),(5,20,15,20,8),(0,25,5,20,8))),
    'c':(12,((5,20,20,20,8),(0,25,5,20,8),(0,25,0,35,8),(0,35,5,40,8),(5,40,20,40,8))),
    'd':(12,((20,0,20,40,8),(15,40,20,35,8),(5,40,15,40,8),(0,35,5,40,8),(0,25,0,35,8),(0,25,5,20,8),(5,20,15,20,8),(15,20,20,25,8))),
    'e':(12,((5,40,20,40,8),(0,35,5,40,8),(0,25,0,35,8),(0,25,5,20,8),(5,20,15,20,8),(15,20,20,25,8),(0,30,20,30,8),(20,30,20,25,8))),
    'f':(10,((5,5,5,40,8),(5,5,10,0,8),(10,0,15,0,8),(0,20,10,20,8))),
    'g':(12,((15,20,20,25,8),(5,20,15,20,8),(0,25,5,20,8),(0,25,0,35,8),(0,35,5,40,8),(5,40,15,40,8),(15,40,20,35,8),(0,50,5,55,8),(5,55,15,55,8),(15,55,20,50,8),(20,20,20,50,8))),
    'h':(12,((0,0,0,40,8),(0,25,5,20,8),(5,20,15,20,8),(15,20,20,25,8),(20,25,20,40,8))),
    'i':(10,((0,10,0,11,10),(0,25,0,40,8))),
    'j':(10,((5,10,5,11,10),(5,25,5,50,8),(0,55,5,50,8))),
    'k':(12,((0,0,0,40,8),(0,25,15,40,8),(0,25,10,15,8))),
    'l':(10,((0,0,0,35,8),(0,35,5,40,8))),
    'm':(12,((5,25,5,40,8),(5,25,10,20,8),(10,20,15,20,8),(15,20,20,25,8),(20,25,20,40,8),(20,25,25,20,8),(25,20,30,20,8),(30,20,35,25,8),(35,25,35,40,8),(0,20,5,25,8))),
    'n':(12,((5,25,5,40,8),(5,25,10,20,8),(10,20,15,20,8),(15,20,20,25,8),(20,25,20,40,8),(0,20,5,25,8))),
    'o':(12,((0,25,0,35,8),(0,25,5,20,8),(5,20,15,20,8),(15,20,20,25,8),(20,25,20,35,8),(15,40,20,35,8),(5,40,15,40,8),(0,35,5,40,8))),
    'p':(12,((5,25,5,55,8),(0,20,5,25,8),(5,25,10,20,8),(10,20,20,20,8),(20,20,25,25,8),(25,25,25,35,8),(20,40,25,35,8),(10,40,20,40,8),(5,35,10,40,8))),
    'q':(12,((20,25,20,55,8),(15,20,20,25,8),(5,20,15,20,8),(0,25,5,20,8),(0,25,0,35,8),(0,35,5,40,8),(5,40,15,40,8),(15,40,20,35,8))),
    'r':(12,((5,25,5,40,8),(5,25,10,20,8),(10,20,20,20,8),(0,20,5,25,8))),
    's':(12,((5,40,20,40,8),(20,40,25,35,8),(20,30,25,35,8),(5,30,20,30,8),(0,25,5,30,8),(0,25,5,20,8),(5,20,20,20,8),(20,20,25,25,8),(0,35,5,40,8))),
    't':(10,((5,0,5,35,8),(5,35,10,40,8),(0,15,10,15,8))),
    'u':(12,((0,20,0,35,8),(0,35,5,40,8),(5,40,15,40,8),(15,40,20,35,8),(20,20,20,35,8))),
    'v':(12,((0,20,10,40,8),(20,20,10,40,8))),
    'w':(12,((0,20,0,35,8),(0,35,5,40,8),(5,40,10,40,8),(10,40,15,35,8),(15,20,15,35,8),(15,35,20,40,8),(20,40,25,40,8),(25,40,30,35,8),(30,20,30,35,8))),
    'x':(12,((0,20,20,40,8),(0,40,20,20,8))),
    'y':(12,((0,20,0,35,8),(0,35,5,40,8),(20,20,20,50,8),(15,55,20,50,8),(5,55,15,55,8),(0,50,5,55,8),(5,40,15,40,8),(15,40,20,35,8))),
    'z':(12,((0,20,20,20,8),(0,40,20,20,8),(0,40,20,40,8))),
    '{':(12,((5,5,10,0,8),(5,5,5,15,8),(0,20,5,15,8),(0,20,5,25,8),(5,25,5,35,8),(5,35,10,40,8))),
    '|':(12,((0,0,0,40,8))),
    '}':(12,((0,0,5,5,8),(5,5,5,15,8),(5,15,10,20,8),(5,25,10,20,8),(5,25,5,35,8),(0,40,5,35,8))),
    '~':(12,((0,25,5,20,8),(5,20,10,20,8),(10,20,15,25,8),(15,25,20,25,8),(20,25,25,20,8))),
}


def _has_flag(flags, name):
    text = str(_value(flags)).lower()
    for token in re.split(r'[,\s]+', text):
        token = token.strip()
        if not token:
            continue
        if token == name or token.startswith(name + '('):
            return True
        try:
            value = int(token, 16) if token.startswith('0x') else int(token)
        except ValueError:
            continue
        if value & _FLAG_BITS.get(name, 0):
            return True
    return False


def _thermal_spec(flags):
    """Layer-selective thermal styles from ``thermal(layer[style],...)``, or None.

    The list is 0-based layer numbers; a dash marks a range. gEDA's style letters are
    '+', 'S', 'X' and 't'; an empty style is the default X with straight spokes.
    """
    match = re.search(r'thermal\(([^)]*)\)', str(_value(flags)), re.IGNORECASE)
    if match is None:
        return None
    spec = {}
    for part in match.group(1).split(','):
        found = re.match(r'\s*(\d+)(?:\s*-\s*(\d+))?\s*([+SXt]?)\s*$', part)
        if found is None:
            continue
        first = int(found.group(1))
        last = int(found.group(2)) if found.group(2) is not None else first
        for number in range(first, last + 1):
            spec[number] = found.group(3) or ''
    return spec


class _Item:
    __slots__ = ('name', 'args', 'body', 'bracket')

    def __init__(self, name, args, body, bracket=False):
        self.name = name
        self.args = args
        self.body = body
        self.bracket = bracket


def _value(token):
    # a quoted string is carried as ('str', text), so a quoted bracket is not a delimiter
    if isinstance(token, tuple):
        return token[1]
    return token


def _tokenize(text):
    tokens = []
    index = 0
    length = len(text)
    line_start = True
    while index < length:
        char = text[index]
        if char.isspace():
            line_start = line_start or char == '\n'
            index += 1
            continue
        if char == '#' and line_start:
            # a comment is a # that opens a line; a # inside a quoted string is text
            end = text.find('\n', index)
            index = length if end < 0 else end
            continue
        line_start = False
        if char in '[]()':
            tokens.append(char)
            index += 1
        elif char == "'":
            # a symbol is one quoted character; a single quote itself is saved as '''
            if index + 2 < length and text[index + 2] == "'":
                tokens.append(('str', text[index + 1]))
                index += 3
            else:
                index += 1
                start = index
                while index < length and text[index] != "'":
                    index += 1
                if index >= length:
                    raise GedaPcbParseError('Unterminated quoted symbol')
                tokens.append(('str', text[start:index]))
                index += 1
        elif char == '"':
            index += 1
            buffer = []
            while index < length:
                if text[index] == '\\' and index + 1 < length:
                    buffer.append(text[index + 1])
                    index += 2
                elif text[index] == '"':
                    break
                else:
                    buffer.append(text[index])
                    index += 1
            if index >= length:
                raise GedaPcbParseError('Unterminated quoted string')
            tokens.append(('str', ''.join(buffer)))
            index += 1
        else:
            start = index
            while index < length and not text[index].isspace() and text[index] not in '[]()"':
                index += 1
            tokens.append(text[start:index])
    return tokens


def _check_depth(depth):
    # real boards nest a few levels; the limit keeps a hostile file from a RecursionError
    if depth > _MAX_NESTING:
        raise GedaPcbParseError('Nesting too deep (more than %d levels)'
                                % _MAX_NESTING)


def _read_list(tokens, position, opener, depth=0):
    _check_depth(depth)
    closer = ']' if opener == '[' else ')'
    position += 1
    args = []
    while position < len(tokens):
        token = tokens[position]
        if token == closer:
            return args, position + 1
        if token in ('[', '('):
            nested, position = _read_list(tokens, position, token, depth + 1)
            args.append(_Item('', nested, None, token == '['))
        elif token in (')', ']'):
            raise GedaPcbParseError('Mismatched %r delimiter' % token)
        else:
            args.append(token)
            position += 1
    raise GedaPcbParseError('Unterminated %r list' % opener)


def _read_items(tokens, position=0, depth=0):
    _check_depth(depth)
    items = []
    while position < len(tokens):
        token = tokens[position]
        if token in (')', ']'):
            return items, position, token
        if token == '[':
            args, position = _read_list(tokens, position, '[', depth + 1)
            items.append(_Item('', args, None, True))
            continue
        if token == '(':
            body, position, closer = _read_items(tokens, position + 1, depth + 1)
            if closer != ')':
                raise GedaPcbParseError('Unterminated ( grouping')
            items.append(_Item('', [], body, False))
            position += 1
            continue
        name = str(token)
        position += 1
        args = []
        body = None
        bracket = False
        if position < len(tokens) and tokens[position] in ('[', '('):
            opener = tokens[position]
            args, position = _read_list(tokens, position, opener, depth + 1)
            bracket = opener == '['
        if position < len(tokens) and tokens[position] == '(':
            body, position, closer = _read_items(tokens, position + 1, depth + 1)
            if closer != ')':
                raise GedaPcbParseError('Unterminated %s body' % name)
            position += 1
        items.append(_Item(name, args, body, bracket))
    return items, position, None


class GedaPcbParser:
    source_kind = 'geda_pcb'

    def __init__(self, app=None, circle_steps=None):
        # circle_steps: a fixed number of segments for every circle; None: the Gerber "Circle Steps" preference
        if circle_steps is not None and (not isinstance(circle_steps, int) or circle_steps < 16):
            raise ValueError('circle_steps must be an integer of at least 16')
        self.app = app
        self._options = getattr(app, 'options', None)
        self.circle_steps = circle_steps
        self._text_engine = KiCadPcbParser(app=app, circle_steps=circle_steps)
        self._reset()

    def _reset(self):
        self.layers = {}
        self.drill_groups = {}
        self.warnings = []
        self.default_layers = []
        self.copper_layers = []
        self.board_outline = Polygon()
        self.name = ''
        self.width = 0.0
        self.height = 0.0
        self._layer_names = {}
        self._layer_flags = {}
        self._layer_types = {}
        self._groups = []
        self._layer_group = {}
        self._silk_side = {}
        self._number_key = {}
        self._copper_keys = []
        self._copper_names = {}
        self._group_span = {}
        self._key_names = {}
        self._number_solids = {}
        self._number_follows = {}
        self._number_clearers = {}
        self._key_solids = {}
        self._key_follows = {}
        self._key_clearers = {}
        self._pours = []
        self._layer_texts = []
        self._elements = []
        self._vias = []
        self._poly_area = 0.0
        self._therm_scale = 0.5
        self._bloat = 0.0
        self._min_wid = 10 * _MIL_MM
        self._min_slk = 10 * _MIL_MM
        self._fullpoly_default = False
        self._name_on_pcb = True
        self._font = {}
        self._font_width = 0.0
        self._font_height = 0.0
        self._text_used = False
        self._fab_stroke = _FAB_LINE_MM
        self._warned = set()

    def _warn(self, key, message):
        if key in self._warned:
            return
        self._warned.add(key)
        self.warnings.append(message)

    def parse_file(self, filename):
        with open(str(filename), 'r', encoding='utf-8-sig', errors='replace') as handle:
            return self.parse_text(handle.read())

    def parse_text(self, text):
        self._reset()
        items, _, closer = _read_items(_tokenize(text))
        if closer is not None:
            raise GedaPcbParseError('Unexpected %r delimiter' % closer)
        try:
            self._read(items)
        except GedaPcbParseError:
            raise
        except (IndexError, KeyError, TypeError, ValueError) as error:
            raise GedaPcbParseError('Malformed gEDA board: %s' % error) from error
        self._finish()
        return self

    # ------------------------------------------------------------------ settings and layers

    def _read(self, items):
        header = next((item for item in items if item.name == 'PCB'), None)
        if header is None or not header.args:
            raise GedaPcbParseError('Not a gEDA PCB file: missing the PCB board header')
        if any(item.name == '' for item in items):
            raise GedaPcbParseError('Unexpected point outside a polygon')
        self.name = str(_value(header.args[0]))
        if len(header.args) >= 3:
            self.width = self._mm(header.args[1], header.bracket)
            self.height = self._mm(header.args[2], header.bracket)
        elif len(header.args) != 1:
            raise GedaPcbParseError('The PCB header has an incomplete board size')
        if self.width < 0 or self.height < 0:
            raise GedaPcbParseError('The PCB header has a negative board size')

        for item in items:
            if item.name == 'Layer':
                if len(item.args) < 2:
                    raise GedaPcbParseError('A Layer record has too few fields')
                number = int(self._number(item.args[0]))
                if number <= 0:
                    raise GedaPcbParseError('Layer number out of range: %d' % number)
                if number in self._layer_names:
                    raise GedaPcbParseError('Layer number used twice: %d' % number)
                self._layer_names[number] = str(_value(item.args[1]))
                self._layer_flags[number] = (str(_value(item.args[2]))
                                             if len(item.args) > 2 else '')

        for item in items:
            if item.name == 'Groups' and item.args:
                self._read_groups(str(_value(item.args[0])))
            elif item.name == 'PolyArea' and item.args:
                self._poly_area = self._number(item.args[0]) * _CMIL_MM * _CMIL_MM
            elif item.name == 'Thermal' and item.args:
                self._therm_scale = self._number(item.args[0])
            elif item.name == 'DRC' and item.args:
                self._bloat = self._mm(item.args[0], item.bracket)
                if len(item.args) > 2:
                    self._min_wid = self._mm(item.args[2], item.bracket)
                if len(item.args) > 3:
                    self._min_slk = self._mm(item.args[3], item.bracket)
            elif item.name == 'Flags' and item.args:
                flag_text = _value(item.args[0])
                self._fullpoly_default = _has_flag(flag_text, 'newfullpoly')
                self._name_on_pcb = _has_flag(flag_text, 'nameonpcb')
        if not self._groups:
            self._read_groups('1,c:2,s')

        for item in items:
            if item.name == 'Symbol':
                self._symbol(item)
            elif item.name == 'Font' and item.body:
                for child in item.body:
                    if child.name == 'Symbol':
                        self._symbol(child)

        for item in items:
            if item.name == 'Layer':
                self._layer(item)
            elif item.name == 'Element':
                self._elements.append(item)
            elif item.name == 'Via':
                self._vias.append(item)

    def _symbol(self, item):
        # Symbol['A' Delta] (SymbolLine[X1 Y1 X2 Y2 Thickness] ...): one font cell. The saved
        # lines are not rendered as-is; gEDA first moves each cell to its own left edge and
        # the whole font to a common top edge (SetFontInfo).
        if not item.args:
            return
        char = str(_value(item.args[0]))
        delta = self._mm(item.args[1], item.bracket) if len(item.args) > 1 else 0.0
        lines = []
        for child in item.body or []:
            if child.name != 'SymbolLine' or len(child.args) < 5:
                continue
            args = child.args
            lines.append((self._mm(args[0], child.bracket), self._mm(args[1], child.bracket),
                          self._mm(args[2], child.bracket), self._mm(args[3], child.bracket),
                          self._mm(args[4], child.bracket)))
        self._font[char] = {'delta': delta, 'lines': lines, 'width': 0.0, 'height': 0.0}

    def _load_default_font(self):
        # A board saved without Symbol records uses gEDA's built-in default font.
        for char, (delta, strokes) in _DEFAULT_FONT.items():
            if strokes and isinstance(strokes[0], int):
                strokes = (strokes,)
            self._font[char] = {
                'delta': delta * _MIL_MM,
                'lines': [(x1 * _MIL_MM, y1 * _MIL_MM, x2 * _MIL_MM, y2 * _MIL_MM,
                           thickness * _MIL_MM)
                          for (x1, y1, x2, y2, thickness) in strokes],
                'width': 0.0, 'height': 0.0}

    def _prepare_font(self):
        if not self._font:
            return
        extents = {}
        down = None
        for char, glyph in self._font.items():
            lines = glyph['lines']
            if not lines:
                continue
            minx = min(min(line[0], line[2]) for line in lines)
            maxx = max(max(line[0], line[2]) for line in lines)
            miny = min(min(line[1], line[3]) for line in lines)
            maxy = max(max(line[1], line[3]) for line in lines)
            extents[char] = (minx, maxx, miny, maxy)
            down = miny if down is None else min(down, miny)
        down = 0.0 if down is None else down
        max_width = 50 * _CMIL_MM
        max_height = 50 * _CMIL_MM
        for char, glyph in self._font.items():
            extent = extents.get(char)
            if extent is None:
                continue
            minx, maxx, _, maxy = extent
            glyph['lines'] = [(x1 - minx, y1 - down, x2 - minx, y2 - down, thickness)
                              for (x1, y1, x2, y2, thickness) in glyph['lines']]
            glyph['width'] = (maxx - minx) + _CMIL_MM
            glyph['height'] = (maxy - down) + _CMIL_MM
            max_width = max(max_width, glyph['width'])
            max_height = max(max_height, glyph['height'])
        self._font_width = max_width
        self._font_height = max_height

    def _read_groups(self, text):
        # Groups("1,c:4,5,6,8:7:3:2,s"): each colon separated group lists the layers that are
        # electrically connected; a trailing c or s marks the component (top) or solder (bottom) group.
        self._groups = []
        self._layer_group = {}
        for index, group in enumerate(text.split(':')):
            side = None
            layers = []
            for token in group.split(','):
                token = token.strip()
                if token == 'c':
                    side = 'Top'
                elif token == 's':
                    side = 'Bottom'
                elif token:
                    try:
                        layers.append(int(token))
                    except ValueError:
                        pass
            self._groups.append({'index': index, 'layers': layers, 'side': side})
            for number in layers:
                self._layer_group[number] = index
        if not any(group['layers'] or group['side'] for group in self._groups):
            self._groups = [{'index': 0, 'layers': [1], 'side': 'Top'},
                            {'index': 1, 'layers': [2], 'side': 'Bottom'}]

    def _layer_type(self, number):
        for token in re.split(r'[,\s]+', self._layer_flags.get(number, '')):
            token = token.strip().lower()
            if token in _LAYER_TYPES:
                return token
        name = self._layer_names.get(number, '').lower()
        for kind in _LAYER_TYPES:
            if kind in name:
                return kind
        for kind, words in _NAMED_TYPES:
            if any(word in name for word in words):
                return kind
        return 'copper'

    def _silk_sides(self, types):
        silks = sorted(number for number, kind in types.items() if kind == 'silk')
        sides = {}
        for number in silks:
            low = self._layer_names.get(number, '').lower()
            group = self._layer_group.get(number)
            group_side = (self._groups[group]['side']
                          if group is not None and group < len(self._groups) else None)
            if 'solder' in low or 'bottom' in low or group_side == 'Bottom':
                sides[number] = 'Bottom'
            elif 'component' in low or 'top' in low or group_side == 'Top':
                sides[number] = 'Top'
        # gEDA numbers the two trailing silk layers solder side then component side.
        rest = sorted((number for number in silks if number not in sides), reverse=True)
        for position, number in enumerate(rest):
            if position == 0:
                sides[number] = 'Top'
            elif position == 1:
                sides[number] = 'Bottom'
            else:
                sides[number] = 'Silk%d' % (position + 1)
        return sides

    def _side_of(self, number):
        group = self._layer_group.get(number)
        if group is not None and group < len(self._groups):
            side = self._groups[group]['side']
            if side is not None:
                return side
        kind = self._layer_types.get(number) or self._layer_type(number)
        if kind == 'silk':
            return self._silk_side.get(number, 'Top')
        return None

    def _layer(self, item):
        number = int(self._number(item.args[0]))
        for child in item.body or []:
            if child.name == 'Line':
                self._line(child, number)
            elif child.name == 'Arc':
                self._arc(child, number)
            elif child.name == 'Text':
                self._layer_texts.append((child, number))
            elif child.name == 'Polygon':
                self._polygon(child, number)
            elif child.name == 'Rectangle':
                self._rectangle(child, number)
            elif child.name != 'Attribute':
                self._warn('layer-%s' % child.name, 'Unsupported layer record: %s' % child.name)

    # ----------------------------------------------------------------------------- primitives

    def _line(self, item, number):
        args = item.args
        if len(args) < 5:
            raise GedaPcbParseError('A Line record has too few fields')
        bracket = item.bracket
        if len(args) >= 7:
            clearance = self._mm(args[5], bracket)
            flags = _value(args[6])
        elif len(args) == 6:
            clearance = 0.0
            flags = _value(args[5])
        else:
            clearance = 0.0
            flags = ''
        self._stroke((False, number), self._mm_point(args[0], args[1], bracket),
                     self._mm_point(args[2], args[3], bracket),
                     self._mm(args[4], bracket), clearance, _has_flag(flags, 'clearline'))

    def _arc(self, item, number):
        args = item.args
        if len(args) < 8:
            raise GedaPcbParseError('An Arc record has too few fields')
        bracket = item.bracket
        if len(args) >= 9:
            clearance = self._mm(args[5], bracket)
            start, delta, flags = self._number(args[6]), self._number(args[7]), _value(args[8])
        else:
            # legacy Arc(X Y RadiusX RadiusY Thickness StartAngle DeltaAngle NFlags)
            clearance = 0.0
            start, delta, flags = self._number(args[5]), self._number(args[6]), _value(args[7])
        self._arc_points((False, number), self._mm_point(args[0], args[1], bracket),
                         self._mm(args[2], bracket), self._mm(args[3], bracket),
                         start, delta, self._mm(args[4], bracket),
                         clearance, _has_flag(flags, 'clearline'))

    def _rectangle(self, item, number):
        args = item.args
        if len(args) < 4:
            raise GedaPcbParseError('A Rectangle record has too few fields')
        bracket = item.bracket
        x1 = self._mm(args[0], bracket)
        y1 = self._mm(args[1], bracket)
        x2 = x1 + self._mm(args[2], bracket)
        y2 = y1 + self._mm(args[3], bracket)
        self._add((False, number), box(x1, self.height - y2, x2, self.height - y1))

    def _stroke(self, target, first, second, width, clearance=0.0, clearline=False):
        if width <= 0 or first == second:
            return
        line = LineString([first, second])
        solid = line.buffer(width / 2.0, quad_segs=self._segs(width / 2.0))
        self._add(target, solid, [line])
        if clearline:
            self._clear(target, solid, clearance, None, 'line')

    def _arc_points(self, target, centre, radius_x, radius_y, start, delta, thickness,
                    clearance=0.0, clearline=False):
        if thickness <= 0 or abs(delta) < 1e-9:
            return
        if radius_x <= 0 or radius_y <= 0:
            return
        steps = max(int(math.ceil(abs(delta) / 3.0)), 8)
        points = []
        for index in range(steps + 1):
            # gEDA: 0 degrees points left, 90 degrees points down, positive delta is counter-clockwise.
            # After the Y flip to the CAM frame that is angle + 180 with the delta unchanged.
            angle = math.radians(start + 180.0 + delta * index / steps)
            points.append((centre[0] + radius_x * math.cos(angle),
                           centre[1] + radius_y * math.sin(angle)))
        line = LineString(points)
        solid = line.buffer(thickness / 2.0, quad_segs=self._segs(thickness / 2.0))
        self._add(target, solid, [line])
        if clearline:
            self._clear(target, solid, clearance, None, 'arc')

    def _text(self, item, target, mirror, anchor=None):
        args = item.args
        if len(args) < 5:
            raise GedaPcbParseError('A Text record has too few fields')
        bracket = item.bracket
        if anchor is None:
            ax = self._mm(args[0], bracket)
            ay = self.height - self._mm(args[1], bracket)
        else:
            ax, ay = anchor
        direction = int(self._number(args[2])) % 4
        if len(args) >= 6:
            # The fourth field is a percentage of the ~40 mil default font, not a length.
            scale = int(self._number(args[3]))
            content = str(_value(args[4]))
        else:
            # legacy Text(X Y Direction "String" NFlags): the default scale is 100%
            scale = 100
            content = str(_value(args[3]))
        self._draw_text(content, ax, ay, direction, scale, self._text_flags(item),
                        target, mirror)

    def _draw_text(self, content, ax, ay, direction, scale, flags, target, mirror,
                   min_width=None):
        if not content or scale <= 0:
            return
        if not self._font:
            self._warn('font-missing', 'The board has no embedded font; its text was skipped.')
            return
        onsolder = mirror or _has_flag(flags, 'onsolder')
        if min_width is None:
            silk = 'Silk' in target[1]
            min_width = self._min_slk if silk else self._min_wid
        solid, follows, missing = self._font_geometry(content, direction, scale,
                                                      onsolder, min_width, ax, ay)
        if missing:
            self._warn('text-glyphs', 'Characters without a font glyph were drawn as boxes: %s'
                       % ''.join(sorted(set(missing))))
        if solid.is_empty:
            return
        self._text_used = True
        self._add(target, solid, follows)
        if _has_flag(flags, 'clearline'):
            self._clear(target, self._text_clearance(solid), 0.0, None, 'text', direct=True)

    def _font_geometry(self, content, direction, scale, onsolder, min_width, ax, ay):
        factor = scale / 100.0
        thickness_factor = (scale // 2) / 100.0
        pen = 0.0
        solids = []
        follows = []
        missing = []
        for char in content:
            glyph = self._font.get(char) if ord(char) <= 255 else None
            if glyph is None:
                missing.append(char)
                size = self._font_width * 6.0 / 5.0
                corners = [(pen, 0.0), (pen + self._font_width, 0.0),
                           (pen + self._font_width, self._font_height), (pen, self._font_height)]
                # gEDA draws a filled cell for a character the font does not define.
                solids.append(Polygon([self._text_point(x, y, direction, False, factor, ax, ay)
                                       for x, y in corners]))
                pen += size
                continue
            for (x1, y1, x2, y2, thickness) in glyph['lines']:
                first = self._text_point(x1 + pen, y1, direction, onsolder, factor, ax, ay)
                second = self._text_point(x2 + pen, y2, direction, onsolder, factor, ax, ay)
                # gEDA renders a glyph at half its defined stroke width, then clamps it to
                # the layer minimum (silk or copper).
                width = thickness * thickness_factor
                if width < min_width:
                    width = min_width
                if first == second:
                    if width > 0:
                        solids.append(Point(first).buffer(width / 2.0,
                                                         quad_segs=self._segs(width / 2.0)))
                    continue
                line = LineString([first, second])
                solids.append(line.buffer(width / 2.0, quad_segs=self._segs(width / 2.0)))
                follows.append(line)
            pen += glyph['width'] + glyph['delta']
        return (unary_union(solids) if solids else Polygon()), follows, missing

    def _text_point(self, x, y, direction, onsolder, factor, ax, ay):
        # The saved text is Y-down and anchored at its upper left. Rotate the scaled cell
        # about the anchor, mirror the solder side, then flip to the Y-up CAM frame.
        x *= factor
        y *= factor
        if direction == 1:
            x, y = y, -x
        elif direction == 2:
            x, y = -x, -y
        elif direction == 3:
            x, y = -y, x
        if onsolder:
            y = -y
        return (ax + x, ay - y)

    def _text_flags(self, item):
        args = item.args
        if len(args) >= 6:
            return str(_value(args[5]))
        return str(_value(args[4])) if len(args) == 5 else ''

    def _text_clearance(self, solid):
        if solid.is_empty:
            return Polygon()
        x1, y1, x2, y2 = solid.bounds
        shape = box(x1, y1, x2, y2)
        if self._bloat <= 0:
            return shape
        try:
            # gEDA clears a rounded rectangle around the text extent, bloat on every side.
            return shape.buffer(self._bloat, join_style='round')
        except ValueError:
            return shape

    def _polygon(self, item, number):
        # clearpoly marks a pour that clears the clearline traces and the pads, pins and vias
        # inside it; the polygon itself is positive copper. Hole contours are negative (cut out),
        # fullpoly keeps every island instead of only the biggest, and PolyArea drops tiny ones.
        flags = str(_value(item.args[0])) if item.args else ''
        points = []
        holes = []
        for child in item.body or []:
            if child.name == 'Hole':
                hole = self._hole_points(child)
                if len(hole) >= 3:
                    holes.append(Polygon(hole).buffer(0))
            elif child.name == '':
                point = self._point_of(child)
                if point is not None:
                    points.append(point)
        if len(points) < 3:
            return
        polygon = Polygon(points)
        if not polygon.is_valid:
            polygon = polygon.buffer(0)
        if polygon.is_empty:
            return
        self._pours.append({'number': number, 'polygon': polygon, 'holes': holes,
                            'clear': _has_flag(flags, 'clearpoly'),
                            'full': _has_flag(flags, 'fullpoly')})

    def _point_of(self, child):
        # a bracket point is a _Item('', [x, y]); a legacy point is a _Item('', [], [x, y])
        if child.name != '':
            return None
        if len(child.args) >= 2:
            return self._mm_point(child.args[0], child.args[1], child.bracket)
        body = child.body or []
        if len(body) == 2 and body[0].name and body[1].name:
            return self._mm_point(body[0].name, body[1].name, child.bracket)
        return None

    def _hole_points(self, child):
        points = []
        for entry in child.args or []:
            if isinstance(entry, _Item):
                if len(entry.args) >= 2:
                    points.append(self._mm_point(entry.args[0], entry.args[1], entry.bracket))
                    continue
                body = entry.body or []
                if len(body) == 2 and body[0].name and body[1].name:
                    points.append(self._mm_point(body[0].name, body[1].name, entry.bracket))
            elif isinstance(entry, list) and len(entry) >= 2:
                points.append(self._mm_point(entry[0], entry[1], child.bracket))
        return points

    # -------------------------------------------------------------------------------- elements

    def _element(self, item):
        args = item.args
        if len(args) >= 13:
            # Element(flags "desc" "name" "value" mark_x mark_y text_x text_y dir scale tflags)
            flags, mark_x, mark_y, relative = _value(args[0]), args[6], args[7], True
        elif len(args) == 11:
            # Element[flags "desc" "name" "value" mark_x mark_y text_x text_y dir scale tflags]
            flags, mark_x, mark_y, relative = _value(args[0]), args[4], args[5], True
        elif len(args) in (8, 9):
            # Element(flags "desc" "name" ["value"] text_x text_y dir scale tflags)
            flags, mark_x, mark_y, relative = _value(args[0]), 0, 0, False
        elif len(args) == 5:
            # Element("desc" "name" text_x text_y dir)
            flags, mark_x, mark_y, relative = '', 0, 0, False
        else:
            raise GedaPcbParseError('An Element record has too few fields')
        bottom = _has_flag(flags, 'onsolder')
        mark = (self._mm(mark_x, item.bracket), self.height - self._mm(mark_y, item.bracket))
        copper_key = 'Bottom' if bottom else 'Top'
        silk_key = 'BottomSilk' if bottom else 'TopSilk'
        for child in item.body or []:
            if child.name == 'Pad':
                self._pad(child, mark, relative, copper_key)
            elif child.name == 'Pin':
                self._pin(child, mark, relative)
            elif child.name == 'ElementLine':
                self._element_line(child, mark, relative, silk_key)
            elif child.name == 'ElementArc':
                self._element_arc(child, mark, relative, silk_key)
            elif child.name == 'Text':
                self._element_text(child, mark, relative, silk_key, bottom)
            elif child.name not in ('Mark', 'Connect', 'Net', 'Attribute'):
                self._warn('element-%s' % child.name, 'Unsupported element record: %s' % child.name)
        self._element_label(args, flags, mark, relative, silk_key, bottom, item.bracket)

    def _element_label(self, args, flags, mark, relative, key, bottom, bracket):
        # An Element draws only one of its three saved texts: the reference designator when
        # nameonpcb is set, otherwise the footprint description.
        if _has_flag(flags, 'hidename'):
            return
        if self._name_on_pcb:
            label = str(_value(args[2])) if len(args) > 2 else ''
        else:
            label = str(_value(args[1])) if len(args) > 1 else ''
        if not label.strip():
            return
        fields = self._element_text_fields(args, bracket)
        if fields is None:
            return
        text_x, text_y, direction, scale, text_flags = fields
        anchor = self._place(mark, text_x, text_y, relative)
        self._draw_text(label, anchor[0], anchor[1], direction, scale, text_flags,
                        (True, key), bottom)

    def _element_text_fields(self, args, bracket):
        count = len(args)
        if count == 11:
            # hi format: flags desc name value mark_x mark_y text_x text_y dir scale tflags
            return (self._mm(args[6], bracket), self._mm(args[7], bracket),
                    int(self._number(args[8])), int(self._number(args[9])),
                    str(_value(args[10])))
        if count == 9:
            # old format with value: flags desc name value text_x text_y dir scale tflags
            return (self._mm(args[4], bracket), self._mm(args[5], bracket),
                    int(self._number(args[6])), int(self._number(args[7])),
                    str(_value(args[8])))
        if count == 8:
            # old format without value: flags desc name text_x text_y dir scale tflags
            return (self._mm(args[3], bracket), self._mm(args[4], bracket),
                    int(self._number(args[5])), int(self._number(args[6])),
                    str(_value(args[7])))
        return None

    def _pin(self, item, mark, relative):
        args = item.args
        bracket = item.bracket
        count = len(args)
        if count >= 9:
            thickness = self._mm(args[2], bracket)
            clearance = self._mm(args[3], bracket)
            mask = self._mm(args[4], bracket)
            drill = self._mm(args[5], bracket)
            flags = _value(args[8])
        elif count == 7:
            # Pin(x y Thickness Drill "Name" "Number" NFlags)
            thickness = self._mm(args[2], bracket)
            clearance = 2 * _GROUND_FRAME_MM
            mask = thickness + 2 * _MASK_FRAME_MM
            drill = self._mm(args[3], bracket)
            flags = _value(args[6])
        elif count == 6:
            # Pin(x y Thickness Drill "Name" NFlags)
            thickness = self._mm(args[2], bracket)
            clearance = 2 * _GROUND_FRAME_MM
            mask = thickness + 2 * _MASK_FRAME_MM
            drill = self._mm(args[3], bracket)
            flags = _value(args[5])
        elif count == 5:
            # Pin(x y Thickness "Name" NFlags): the drill is 40% of the diameter
            thickness = self._mm(args[2], bracket)
            clearance = 2 * _GROUND_FRAME_MM
            mask = thickness + 2 * _MASK_FRAME_MM
            drill = 0.4 * thickness
            flags = _value(args[4])
        else:
            raise GedaPcbParseError('A Pin record has too few fields')
        dx, dy = self._relative(args[0], args[1], bracket)
        point = self._place(mark, dx, dy, relative)
        self._through_hole(point, thickness, clearance, mask, drill, flags)

    def _pad(self, item, mark, relative, element_key):
        args = item.args
        bracket = item.bracket
        count = len(args)
        if count >= 10:
            # Pad[rX1 rY1 rX2 rY2 Thickness Clearance Mask "Name" "Number" SFlags]
            first = self._place(mark, *self._relative(args[0], args[1], bracket), relative=relative)
            second = self._place(mark, *self._relative(args[2], args[3], bracket), relative=relative)
            thickness = self._mm(args[4], bracket)
            clearance = self._mm(args[5], bracket)
            mask = self._mm(args[6], bracket)
            flags = _value(args[9])
        elif count == 9:
            # Pad[x y Width Height Clearance Mask "Name" "Number" SFlags]: a centred rectangle
            x, y = self._mm(args[0], bracket), self._mm(args[1], bracket)
            width, height = self._mm(args[2], bracket), self._mm(args[3], bracket)
            thickness = min(width, height)
            half = (max(width, height) - thickness) / 2.0
            first = self._place(mark, x - half if width >= height else x,
                                y if width >= height else y - half, relative)
            second = self._place(mark, x + (half if width >= height else 0),
                                 y + (half if width < height else 0), relative)
            clearance = self._mm(args[4], bracket)
            mask = self._mm(args[5], bracket)
            flags = _value(args[8])
        elif count == 8:
            # Pad(x1 y1 x2 y2 Thickness "Name" "Number" NFlags)
            first = self._place(mark, *self._relative(args[0], args[1], bracket), relative=relative)
            second = self._place(mark, *self._relative(args[2], args[3], bracket), relative=relative)
            thickness = self._mm(args[4], bracket)
            clearance = 2 * _GROUND_FRAME_MM
            mask = thickness + 2 * _MASK_FRAME_MM
            flags = _value(args[7])
        elif count == 7:
            # Pad(x1 y1 x2 y2 Thickness "Name" NFlags)
            first = self._place(mark, *self._relative(args[0], args[1], bracket), relative=relative)
            second = self._place(mark, *self._relative(args[2], args[3], bracket), relative=relative)
            thickness = self._mm(args[4], bracket)
            clearance = 2 * _GROUND_FRAME_MM
            mask = thickness + 2 * _MASK_FRAME_MM
            flags = _value(args[6])
        else:
            raise GedaPcbParseError('A Pad record has too few fields')
        bottom = element_key == 'Bottom' or _has_flag(flags, 'onsolder')
        copper_key = 'Bottom' if bottom else 'Top'
        solid = self._pad_shape(first, second, thickness, flags)
        if thickness > 0 and solid is not None and not solid.is_empty:
            self._add_key_if_copper(copper_key, solid)
            if not _has_flag(flags, 'nopaste'):
                self._add((True, copper_key + 'Paste'), solid)
            if clearance > 0:
                self._clear((True, copper_key), solid, clearance, None, 'pad')
        if mask > 0:
            self._add((True, copper_key + 'Mask'),
                      self._pad_shape(first, second, mask, flags))

    def _element_line(self, item, mark, relative, key):
        args = item.args
        if len(args) < 5:
            raise GedaPcbParseError('An ElementLine record has too few fields')
        bracket = item.bracket
        first = self._place(mark, *self._relative(args[0], args[1], bracket), relative=relative)
        second = self._place(mark, *self._relative(args[2], args[3], bracket), relative=relative)
        self._stroke((True, key), first, second, self._mm(args[4], bracket))

    def _element_arc(self, item, mark, relative, key):
        args = item.args
        if len(args) < 7:
            raise GedaPcbParseError('An ElementArc record has too few fields')
        bracket = item.bracket
        centre = self._place(mark, *self._relative(args[0], args[1], bracket), relative=relative)
        self._arc_points((True, key), centre, self._mm(args[2], bracket),
                         self._mm(args[3], bracket), self._number(args[4]),
                         self._number(args[5]), self._mm(args[6], bracket))

    def _element_text(self, item, mark, relative, key, bottom):
        args = item.args
        if len(args) < 5:
            raise GedaPcbParseError('A Text record has too few fields')
        bracket = item.bracket
        anchor = self._place(mark, *self._relative(args[0], args[1], bracket), relative=relative)
        flags = self._text_flags(item)
        if _has_flag(flags, 'onsolder'):
            key = 'BottomSilk'
            bottom = True
        self._text(item, (True, key), bottom, anchor)

    def _via(self, item):
        args = item.args
        bracket = item.bracket
        count = len(args)
        buried = None
        if count >= 10:
            # Via[x y Thickness Clearance Mask Drill BuriedFrom BuriedTo "Name" SFlags]
            point = self._point(args[0], args[1], bracket)
            thickness = self._mm(args[2], bracket)
            clearance = self._mm(args[3], bracket)
            mask = self._mm(args[4], bracket)
            drill = self._mm(args[5], bracket)
            buried = (int(self._number(args[6])), int(self._number(args[7])))
            flags = _value(args[9])
        elif count == 8:
            point = self._point(args[0], args[1], bracket)
            thickness = self._mm(args[2], bracket)
            clearance = self._mm(args[3], bracket)
            mask = self._mm(args[4], bracket)
            drill = self._mm(args[5], bracket)
            flags = _value(args[7])
        elif count == 7:
            # Via(x y Thickness Clearance Drill "Name" NFlags)
            point = self._point(args[0], args[1], bracket)
            thickness = self._mm(args[2], bracket)
            clearance = self._mm(args[3], bracket)
            mask = thickness + clearance
            drill = self._mm(args[4], bracket)
            flags = _value(args[6])
        elif count == 6:
            # Via(x y Thickness Drill "Name" NFlags)
            point = self._point(args[0], args[1], bracket)
            thickness = self._mm(args[2], bracket)
            clearance = 2 * _GROUND_FRAME_MM
            mask = thickness + 2 * _MASK_FRAME_MM
            drill = self._mm(args[3], bracket)
            flags = _value(args[5])
        elif count == 5:
            # Via(x y Thickness "Name" NFlags)
            point = self._point(args[0], args[1], bracket)
            thickness = self._mm(args[2], bracket)
            clearance = 2 * _GROUND_FRAME_MM
            mask = thickness + 2 * _MASK_FRAME_MM
            drill = 0.4 * thickness
            flags = _value(args[4])
        else:
            raise GedaPcbParseError('A Via record has too few fields')
        unplated = _has_flag(flags, 'hole')
        span = self._via_span(buried)
        if not unplated and thickness > 0:
            solid = self._disc(point, thickness / 2.0)
            for key in span:
                self._add((True, key), solid)
                self._thermal_clear((True, key), solid, clearance, flags, point)
        if mask > 0:
            for side, key in (('Top', 'TopMask'), ('Bottom', 'BottomMask')):
                if side in span:
                    self._add((True, key), self._disc(point, mask / 2.0))
        self._drill(point, drill, plated=not unplated, span=self._copper_span(span))

    def _through_hole(self, point, thickness, clearance, mask, drill, flags):
        unplated = _has_flag(flags, 'hole')
        span = list(self._copper_keys)
        if not unplated and thickness > 0:
            solid = self._pad_shape(point, point, thickness, flags)
            for key in span:
                self._add((True, key), solid)
                self._thermal_clear((True, key), solid, clearance, flags, point)
        if mask > 0:
            shape = self._pad_shape(point, point, mask, flags)
            for key in ('TopMask', 'BottomMask'):
                self._add((True, key), shape)
        self._drill(point, drill, plated=not unplated, span=self._copper_span(span))

    def _thermal_clear(self, target, solid, clearance, flags, centre):
        if clearance <= 0:
            return
        spec = _thermal_spec(flags)
        if spec is not None:
            key = target[1]
            numbers = [number for number, mapped in self._number_key.items() if mapped == key]
            styles = [spec[number - 1] for number in numbers if number - 1 in spec]
            if not styles:
                self._clear(target, solid, clearance, None, 'pin')
            elif styles[0] == 'S':
                return
            else:
                self._clear(target, solid, clearance, styles[0], 'pin', centre=centre)
        elif _has_flag(flags, 'usetherm'):
            self._clear(target, solid, clearance, '', 'pin', centre=centre)
        else:
            self._clear(target, solid, clearance, None, 'pin')

    def _via_span(self, buried):
        if buried is None:
            return list(self._copper_keys)
        first, last = buried
        selected = sorted((position, self._copper_keys[position])
                          for index, position in self._group_span.items()
                          if first <= index <= last)
        if not selected:
            return list(self._copper_keys)
        return [key for _, key in selected]

    def _copper_span(self, keys):
        positions = [self._copper_keys.index(key) for key in keys if key in self._copper_keys]
        if not positions:
            return (0, max(len(self._copper_keys) - 1, 0))
        return (min(positions), max(positions))

    # --------------------------------------------------------------------------------- helpers

    def _relative(self, x, y, bracket):
        return self._mm(x, bracket), self._mm(y, bracket)

    def _point(self, x, y, bracket):
        return (self._mm(x, bracket), self.height - self._mm(y, bracket))

    def _place(self, mark, x, y, relative):
        if relative:
            return (mark[0] + x, mark[1] - y)
        return (x, self.height - y)

    def _pad_shape(self, first, second, diameter, flags):
        if diameter <= 0:
            return Polygon()
        # edge2 is a pinout-text orientation flag and does not change the copper shape.
        if first == second:
            if _has_flag(flags, 'square'):
                half = diameter / 2.0
                return box(first[0] - half, first[1] - half, first[0] + half, first[1] + half)
            if _has_flag(flags, 'octagon'):
                return self._octagon(first, diameter)
            return self._disc(first, diameter / 2.0)
        line = LineString([first, second])
        if _has_flag(flags, 'square'):
            return line.buffer(diameter / 2.0, cap_style='square', join_style='mitre',
                               quad_segs=self._segs(diameter / 2.0))
        if _has_flag(flags, 'octagon'):
            # gEDA draws an octagonal pad with a beveled cap at each end.
            return line.buffer(diameter / 2.0, cap_style='square', join_style='bevel',
                               quad_segs=self._segs(diameter / 2.0))
        return line.buffer(diameter / 2.0, quad_segs=self._segs(diameter / 2.0))

    def _octagon(self, centre, diameter):
        # regular octagon with the same across-flats size as a round pad
        radius = diameter / (2.0 * math.cos(math.radians(22.5)))
        points = []
        for index in range(8):
            angle = math.radians(22.5 + 45.0 * index)
            points.append((centre[0] + radius * math.cos(angle),
                           centre[1] + radius * math.sin(angle)))
        return Polygon(points)

    def _disc(self, centre, radius):
        return Point(centre).buffer(radius, quad_segs=self._segs(radius))

    def _drill(self, point, diameter, plated, span=None):
        if diameter <= 0:
            return
        if span is None:
            span = (0, max(len(self._copper_keys) - 1, 0))
        group = '%s_%d-%d' % ('PTH' if plated else 'NPTH', span[0] + 1, span[1] + 1)
        tools = self.drill_groups.setdefault(group, {})
        tool_id = next((key for key, tool in tools.items() if tool['tooldia'] == diameter),
                       len(tools) + 1)
        tool = tools.setdefault(tool_id, {'tooldia': diameter, 'drills': [], 'slots': []})
        tool['drills'].append(Point(point))

    def _add(self, target, geometry, follows=None):
        if geometry is None or geometry.is_empty:
            return
        keyed, value = target
        solids = self._key_solids if keyed else self._number_solids
        solids.setdefault(value, []).append(geometry)
        if follows:
            lines = self._key_follows if keyed else self._number_follows
            lines.setdefault(value, []).extend(follows)

    def _add_key_if_copper(self, key, geometry):
        if key not in self._copper_keys:
            self._warn('no-%s' % key, 'No active %s copper layer for a pad' % key)
            return
        self._add((True, key), geometry)

    def _clear(self, target, geometry, clearance, thermal, kind, direct=False, centre=None):
        keyed, value = target
        clearers = self._key_clearers if keyed else self._number_clearers
        clearers.setdefault(value, []).append(
            {'geometry': geometry, 'clearance': max(clearance, 0.0),
             'thermal': thermal, 'kind': kind, 'direct': direct, 'centre': centre})

    def _segs(self, radius):
        return self._text_engine._segs(radius)

    # --------------------------------------------------------------------------------- finish

    def _build_stack(self):
        types = {number: self._layer_type(number) for number in self._layer_names}
        self._layer_types = types
        self._silk_side = self._silk_sides(types)
        used_numbers = set(self._number_solids) | set(self._number_follows)
        used_numbers |= {pour['number'] for pour in self._pours}
        used_numbers |= {number for _, number in self._layer_texts}
        copper_groups = []
        for group in self._groups:
            members = [number for number in group['layers'] if types.get(number) == 'copper']
            if not members:
                continue
            active = (group['side'] in ('Top', 'Bottom') or
                      any(number in used_numbers for number in members))
            if active:
                copper_groups.append(dict(group, members=members))
        grouped = {number for group in self._groups for number in group['layers']}
        for number, kind in types.items():
            if kind == 'copper' and number not in grouped and number in used_numbers:
                copper_groups.append({'index': 1000 + number, 'side': None,
                                      'layers': [number], 'members': [number]})

        top = next((group for group in copper_groups if group['side'] == 'Top'), None)
        bottom = next((group for group in copper_groups if group['side'] == 'Bottom'), None)
        rest = [group for group in copper_groups if group is not top and group is not bottom]
        if top is None and copper_groups:
            top = min(copper_groups, key=lambda group: group['index'])
            rest = [group for group in copper_groups if group is not top and group is not bottom]
        if bottom is None and copper_groups:
            candidates = [group for group in copper_groups if group is not top]
            if candidates:
                bottom = max(candidates, key=lambda group: group['index'])
                rest = [group for group in copper_groups
                        if group is not top and group is not bottom]
        stack = ([top] if top is not None else [])
        stack += sorted(rest, key=lambda group: group['index'])
        stack += ([bottom] if bottom is not None else [])

        inner = 0
        for position, group in enumerate(stack):
            if group is top:
                key = 'Top'
            elif group is bottom:
                key = 'Bottom'
            else:
                inner += 1
                key = 'In%d' % inner
            self._copper_keys.append(key)
            self._group_span[group['index']] = position
            names = [self._layer_names.get(number, '') for number in group['members']]
            self._copper_names[key] = next((name for name in names if name), '')
            self._key_names[key] = self._copper_names[key]
            for number in group['members']:
                self._number_key[number] = key

        used = set(self._number_key.values())
        for number in sorted(self._layer_names):
            if number in self._number_key:
                continue
            kind = types.get(number, 'copper')
            if kind == 'copper':
                continue
            key = self._non_copper_key(number, kind, used)
            self._number_key[number] = key
            self._key_names[key] = self._layer_names.get(number) or key

    def _non_copper_key(self, number, kind, used):
        if kind == 'outline':
            return 'Outline'
        if kind == 'silk':
            side = self._silk_side.get(number, 'Top')
            base = {'Top': 'TopSilk', 'Bottom': 'BottomSilk'}.get(side, side)
        elif kind == 'mask':
            base = 'BottomMask' if self._side_of(number) == 'Bottom' else 'TopMask'
        elif kind == 'paste':
            base = 'BottomPaste' if self._side_of(number) == 'Bottom' else 'TopPaste'
        elif kind == 'fab':
            base = 'Fabrication'
        elif kind == 'assy':
            base = 'Assembly'
        elif kind == 'notes':
            base = 'Documentation'
        elif kind == 'route':
            base = 'Route'
        elif kind == 'mechanical':
            base = 'Mechanical'
        elif kind == 'vscore':
            base = 'VScore'
        elif kind == 'keepout':
            base = 'Keepout'
        else:
            base = re.sub(r'[^0-9A-Za-z]+', '', self._layer_names.get(number, '')) or \
                'Layer%d' % number
        unique = base
        index = 2
        while unique in used:
            unique = '%s%d' % (base, index)
            index += 1
        return unique

    def _process_elements(self):
        for item in self._elements:
            self._element(item)

    def _process_vias(self):
        for item in self._vias:
            self._via(item)

    def _process_layer_texts(self):
        for item, number in self._layer_texts:
            key = self._number_key.get(number)
            if key is None:
                continue
            flags = self._text_flags(item)
            kind = self._layer_types.get(number)
            if kind == 'copper' and (_has_flag(flags, 'onsilk') or _has_flag(flags, 'onsolder')):
                key = 'BottomSilk' if _has_flag(flags, 'onsolder') else 'TopSilk'
            elif kind == 'silk' and _has_flag(flags, 'onsolder'):
                key = 'BottomSilk'
            mirror = key in ('BottomSilk', 'BottomMask', 'BottomPaste') or \
                self._side_of(number) == 'Bottom'
            self._text(item, (True, key), mirror)

    def _build_pours(self):
        for pour in self._pours:
            key = self._number_key.get(pour['number'])
            if key is None:
                continue
            geometry = pour['polygon']
            holes = pour['holes']
            if holes:
                geometry = geometry.difference(unary_union(holes))
            if pour['clear']:
                # one union of all the cuts and one difference: cutting piece by piece makes every
                # step slower as the pour gets more complex
                cuts = []
                for clearer in self._key_clearers.get(key, []):
                    shape = clearer['geometry']
                    if shape is None or shape.is_empty or shape.intersection(geometry).area <= 1e-12:
                        continue
                    cut = self._clear_shape(clearer)
                    if cut is not None and not cut.is_empty:
                        cuts.append(cut)
                if cuts:
                    geometry = geometry.difference(unary_union(cuts))
            pieces = self._polygons_of(geometry)
            if not pieces:
                continue
            # gEDA keeps the largest piece after clipping; PolyArea is not applied
            # to the fill (its island test is disabled in pcb's biggest()).
            if not (pour['full'] or self._fullpoly_default):
                pieces = [max(pieces, key=lambda piece: piece.area)]
            for piece in pieces:
                self._add((True, key), piece)

    def _clear_shape(self, clearer):
        if clearer['direct']:
            return clearer['geometry']
        if clearer['clearance'] <= 0:
            return None
        if clearer['thermal'] is not None:
            return self._thermal_shape(clearer['geometry'], clearer['clearance'],
                                       clearer['thermal'], clearer['centre'])
        return clearer['geometry'].buffer(clearer['clearance'] / 2.0)

    def _thermal_shape(self, shape, clearance, style, centre):
        if style == 'S' or centre is None:
            return None
        ring = shape.buffer(clearance / 2.0).difference(shape)
        if ring.is_empty:
            return None
        width = max(self._therm_scale * clearance, clearance * 0.2)
        x, y = centre
        reach = max(ring.bounds[2] - ring.bounds[0], ring.bounds[3] - ring.bounds[1])
        if style in ('+', 't'):
            spokes = unary_union([
                box(x - reach, y - width / 2.0, x + reach, y + width / 2.0),
                box(x - width / 2.0, y - reach, x + width / 2.0, y + reach)])
        else:
            first = LineString([(x - reach, y - reach), (x + reach, y + reach)])
            second = LineString([(x - reach, y + reach), (x + reach, y - reach)])
            spokes = unary_union([first.buffer(width / 2.0, cap_style='flat'),
                                  second.buffer(width / 2.0, cap_style='flat')])
        return ring.difference(spokes)

    def _build_fab_key(self):
        key = 'Fabrication'
        used = set(self._number_key.values()) | set(self._key_solids) | set(self._key_follows)
        if key in used:
            key = 'FabricationDrawing'
            index = 2
            while key in used:
                key = 'FabricationDrawing%d' % index
                index += 1
        self._key_names[key] = 'Fabrication Drawing'
        return key

    def _fab_line(self, solids, x1, y1, x2, y2, width=None):
        # PrintFab works in the board's Y-down frame; the CAM frame is Y-up.
        width = self._fab_stroke if width is None else width
        first = (x1, self.height - y1)
        second = (x2, self.height - y2)
        if width <= 0 or first == second:
            return
        line = LineString([first, second])
        solids.append(line.buffer(width / 2.0, quad_segs=self._segs(width / 2.0)))

    def _fab_circle(self, solids, x, y, radius, width=None):
        width = self._fab_stroke if width is None else width
        if radius <= 0 or width <= 0:
            return
        centre = (x, self.height - y)
        outer = Point(centre).buffer(radius + width / 2.0,
                                     quad_segs=self._segs(radius + width / 2.0))
        inner = Point(centre).buffer(max(radius - width / 2.0, 0.0),
                                     quad_segs=self._segs(radius))
        solids.append(outer.difference(inner))

    def _fab_square(self, solids, x, y, half, width=None):
        self._fab_line(solids, x - half, y - half, x + half, y - half, width)
        self._fab_line(solids, x - half, y - half, x - half, y + half, width)
        self._fab_line(solids, x - half, y + half, x + half, y + half, width)
        self._fab_line(solids, x + half, y - half, x + half, y + half, width)

    def _fab_drill_symbol(self, solids, index, x, y):
        # PrintFab drill_sym: the marker type is id % 5 and its size is id // 5.
        kind = index % 5
        size = index // 5
        reach = (size + 1) * _FAB_MARK_MM
        if kind == 0:                               # Y
            self._fab_line(solids, x, y, x, y + reach)
            self._fab_line(solids, x, y, x + reach * 13.0 / 15.0, y - reach / 2.0)
            self._fab_line(solids, x, y, x - reach * 13.0 / 15.0, y - reach / 2.0)
            for step in range(1, size + 1):
                self._fab_circle(solids, x, y, step * _FAB_MARK_MM)
        elif kind == 1:                             # + with optional squares
            self._fab_line(solids, x, y - reach, x, y + reach)
            self._fab_line(solids, x - reach, y, x + reach, y)
            for step in range(1, size + 1):
                self._fab_square(solids, x, y, step * _FAB_MARK_MM)
        elif kind == 2:                             # X with optional squares
            reach = reach * 3.0 / 4.0
            self._fab_line(solids, x - reach, y - reach, x + reach, y + reach)
            self._fab_line(solids, x - reach, y + reach, x + reach, y - reach)
            for step in range(1, size + 1):
                self._fab_square(solids, x, y, step * _FAB_MARK_MM)
        elif kind == 3:                             # concentric half-step circles
            for step in range(0, size + 1):
                self._fab_circle(solids, x, y,
                                 (step + 1) * _FAB_MARK_MM - _FAB_MARK_MM / 2.0)
        else:                                       # squares
            for step in range(1, size + 2):
                self._fab_square(solids, x, y, step * _FAB_MARK_MM)

    def _fab_text(self, key, x, y, align, content):
        # text_at: scale is a percentage of the 100 mil font base, 0=left, 1=center,
        # 2=right, and bit 8 underlines the string.
        if not content:
            return
        if not self._font:
            self._warn('font-missing', 'The board has no embedded font; its text was skipped.')
            return
        scale = int(_FAB_TEXT_MM / _MIL_MM)
        width = 0.0
        for char in content:
            glyph = self._font.get(char)
            width += (glyph['width'] + glyph['delta']) if glyph is not None \
                else self._font_width * 6.0 / 5.0
        width *= scale / 100.0
        x -= width * (align & 3) / 2.0
        if x < 0:
            x = 0
        self._draw_text(content, x, self.height - y, 0, scale, '', (True, key), False,
                        min_width=0.0)
        # common_draw_pcb_text leaves the last glyph's stroke on the GC; PrintFab draws
        # the following markers and underlines with that width without setting it again.
        for char in reversed(content):
            glyph = self._font.get(char)
            if glyph is not None and glyph['lines']:
                self._fab_stroke = glyph['lines'][-1][4] * ((scale // 2) / 100.0)
                break
        if align & 8:
            top = y + self._font_height * scale / 100.0 + 10 * _MIL_MM
            self._fab_line(self._key_solids.setdefault(key, []), x, top, x + width, top)

    def _build_fab(self):
        if self.width <= 0 or self.height <= 0:
            return
        self._fab_stroke = _FAB_LINE_MM
        key = self._build_fab_key()
        solids = self._key_solids.setdefault(key, [])
        drills = {}
        for group, tools in self.drill_groups.items():
            plated = group.startswith('PTH')
            for tool in tools.values():
                entry = drills.setdefault(round(tool['tooldia'], 6), ([], []))
                entry[0 if plated else 1].extend(tool['drills'])

        rows = sum((1 if entry[0] else 0) + (1 if entry[1] else 0)
                   for entry in drills.values())
        yoff = -_FAB_TEXT_MM
        if rows < 4:
            yoff -= (4 - rows) * _FAB_TEXT_MM
        symbol = rows
        total = 0
        for diameter in sorted(drills, reverse=True):
            plated, unplated = drills[diameter]
            plated_sym = -1
            unplated_sym = -1
            if plated:
                symbol -= 1
                plated_sym = symbol
            if unplated:
                symbol -= 1
                unplated_sym = symbol
            for point in plated:
                self._fab_drill_symbol(solids, plated_sym, point.x, self.height - point.y)
            for point in unplated:
                self._fab_drill_symbol(solids, unplated_sym, point.x,
                                       self.height - point.y)
            if plated_sym != -1:
                self._fab_drill_symbol(solids, plated_sym, _FAB_TEXT_MM,
                                       yoff + _FAB_TEXT_MM / 4.0)
                self._fab_text(key, 1350 * _MIL_MM, yoff, 0, 'YES')
                self._fab_text(key, 980 * _MIL_MM, yoff, 0, str(len(plated)))
                if unplated_sym != -1:
                    yoff -= _FAB_TEXT_MM
            if unplated_sym != -1:
                self._fab_drill_symbol(solids, unplated_sym, _FAB_TEXT_MM,
                                       yoff + _FAB_TEXT_MM / 4.0)
                self._fab_text(key, 1400 * _MIL_MM, yoff, 0, 'NO')
                self._fab_text(key, 980 * _MIL_MM, yoff, 0, str(len(unplated)))
            self._fab_text(key, 450 * _MIL_MM, yoff, 0, '%0.3f' % (diameter / 25.4))
            if plated_sym != -1 and unplated_sym != -1:
                self._fab_text(key, 450 * _MIL_MM, yoff + _FAB_TEXT_MM, 0,
                               '%0.3f' % (diameter / 25.4))
            yoff -= _FAB_TEXT_MM
            total += len(plated) + len(unplated)

        # PrintFab passes MIL_TO_COORD(9) here; its low bits are 0, so the header is
        # left aligned (as the reference export shows) and bit 8 underlines it.
        self._fab_text(key, 0.0, yoff, 8, 'Symbol')
        self._fab_text(key, 410 * _MIL_MM, yoff, 8, 'Diam. (Inch)')
        self._fab_text(key, 950 * _MIL_MM, yoff, 8, 'Count')
        self._fab_text(key, 1300 * _MIL_MM, yoff, 8, 'Plated?')
        yoff -= _FAB_TEXT_MM
        self._fab_text(key, 0.0, yoff, 0,
                       'There are %d different drill sizes used in this layout, %d holes total'
                       % (len(drills), total))

        yoff = -_FAB_TEXT_MM
        path = self._key_follows.get('Outline') or self._key_follows.get('Route')
        path = [line for line in path if not line.is_empty] if path else []
        if path:
            for line in path:
                solids.append(line.buffer(_FAB_OUTLINE_MM / 2.0,
                                          quad_segs=self._segs(_FAB_OUTLINE_MM / 2.0)))
            self._fab_text(key, self.width / 2.0, self.height + 20 * _MIL_MM, 1,
                           'Board outline is the centerline of this path')
        else:
            self._fab_line(solids, 0.0, 0.0, self.width, 0.0, _FAB_OUTLINE_MM)
            self._fab_line(solids, 0.0, 0.0, 0.0, self.height, _FAB_OUTLINE_MM)
            self._fab_line(solids, self.width, 0.0, self.width, self.height,
                           _FAB_OUTLINE_MM)
            self._fab_line(solids, 0.0, self.height, self.width, self.height,
                           _FAB_OUTLINE_MM)
            self._fab_text(key, 2000 * _MIL_MM, yoff, 0,
                           'Maximum Dimensions: %f mils wide, %f mils high'
                           % (self.width / _MIL_MM, self.height / _MIL_MM))
            self._fab_text(key, self.width / 2.0, self.height + 20 * _MIL_MM, 1,
                           'Board outline is the centerline of this %f mil rectangle - '
                           '0,0 to %f,%f mils'
                           % (8.0, self.width / _MIL_MM, self.height / _MIL_MM))
        # Date and Author are exporter-time metadata that is not on disk; keep only the
        # saved board title instead of inventing them.
        self._fab_text(key, 2000 * _MIL_MM, -600 * _MIL_MM, 0,
                       'Title: %s - Fabrication Drawing' % (self.name or 'UNKNOWN'))

    def _build_layers(self):
        order = list(self._copper_keys)
        order += [key for key in _FIXED_ORDER if key not in order]
        order += sorted(key for key in self._key_solids if key not in order)
        for key in order:
            solids = self._key_solids.get(key, [])
            follows = self._key_follows.get(key, [])
            polygons = self._polygons_of(unary_union(solids)) if solids else []
            if not polygons:
                continue
            polygons.sort(key=lambda polygon: Polygon(polygon.exterior).area, reverse=True)
            self.layers[key] = {
                'name': self._layer_label(key),
                'solid_geometry': polygons,
                'follow_geometry': list(follows),
                'tools': {0: {'type': 'REG', 'size': 0.0,
                              'geometry': [{'solid': polygon} for polygon in polygons]}}}
        self.default_layers = list(self.layers)

    def _layer_label(self, key):
        if key == 'Outline':
            return 'Board Outline'
        if key in self._copper_names and self._copper_names[key]:
            return self._copper_names[key]
        if key in self._key_names and self._key_names[key]:
            return self._key_names[key]
        return _CANONICAL_NAMES.get(key, key)

    def _build_outline(self):
        lines = [set_precision(line, 1e-5) for line in self._key_follows.get('Outline', [])]
        if lines:
            faces = list(polygonize(unary_union(lines)))
            if faces:
                kept = []
                for face in faces:
                    probe = face.representative_point()
                    if not any(other is not face and other.interiors and
                               any(Polygon(ring).contains(probe) for ring in other.interiors)
                               for other in faces):
                        kept.append(face)
                self.board_outline = unary_union(kept) if len(kept) > 1 else kept[0]
        if self.board_outline.is_empty and not lines:
            filled = unary_union(self._key_solids.get('Outline', []))
            if filled.geom_type in ('Polygon', 'MultiPolygon'):
                self.board_outline = filled
        if self.board_outline.is_empty and self.width > 0 and self.height > 0:
            self.board_outline = box(0.0, 0.0, self.width, self.height)
        if self.board_outline.is_empty and self._key_follows.get('Outline'):
            self._warn('outline', 'The outline layer does not form a closed board area.')

    def _finish(self):
        self._build_stack()
        if not self._font:
            self._load_default_font()
        self._prepare_font()
        for number, solids in self._number_solids.items():
            key = self._number_key.get(number)
            if key is not None:
                self._key_solids.setdefault(key, []).extend(solids)
        for number, follows in self._number_follows.items():
            key = self._number_key.get(number)
            if key is not None:
                self._key_follows.setdefault(key, []).extend(follows)
        for number, clearers in self._number_clearers.items():
            key = self._number_key.get(number)
            if key is not None:
                self._key_clearers.setdefault(key, []).extend(clearers)
        self._process_layer_texts()
        self._process_elements()
        self._process_vias()
        self._build_pours()
        self._build_outline()
        self._build_fab()
        self._build_layers()
        self.copper_layers = list(self._copper_keys)
        if 'TopMask' in self.layers or 'BottomMask' in self.layers or \
                'TopPaste' in self.layers or 'BottomPaste' in self.layers:
            self._warn('mask-paste', 'The solder mask and paste layers are generated from the '
                                     'saved pad and via sizes; review them before manufacture.')
        if not self.layers and not self.drill_groups:
            raise GedaPcbParseError('The gEDA board contains no manufacturing geometry')

    @staticmethod
    def _polygons_of(geo):
        if geo is None or geo.is_empty:
            return []
        if isinstance(geo, Polygon):
            return [geo]
        if geo.geom_type in ('MultiPolygon', 'GeometryCollection'):
            return [polygon for child in geo.geoms for polygon in GedaPcbParser._polygons_of(child)]
        if geo.geom_type in ('LineString', 'MultiLineString', 'Point', 'MultiPoint', 'LinearRing'):
            return []
        raise GedaPcbParseError('Non-polygon material geometry: %s' % geo.geom_type)

    def _mm_point(self, x, y, bracket):
        return (self._mm(x, bracket), self.height - self._mm(y, bracket))

    def _mm(self, token, bracket):
        match = _LENGTH.match(str(_value(token)))
        if match is None:
            raise GedaPcbParseError('Invalid length: %s' % _value(token))
        unit = match.group(2)
        if unit is not None:
            factor = _UNITS_MM[unit]
        else:
            factor = _CMIL_MM if bracket else _MIL_MM
        return float(match.group(1)) * factor

    @staticmethod
    def _number(token):
        try:
            return float(_value(token))
        except (TypeError, ValueError) as error:
            raise GedaPcbParseError('Invalid number: %s' % _value(token)) from error
