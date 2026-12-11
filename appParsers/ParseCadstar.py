# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# CADSTAR PCB archive (.cpa) board reader                  #
# Author: Marius Stanciu (c)                                #
# MIT Licence                                             #
# ##########################################################

"""Read CADSTAR PCB archives (text S-expression, *.cpa) without CADSTAR.

The format was decoded from a CADSTAR 17 archive (FORMAT LAYOUT 2 19) and checked against the Gerber files that
CADSTAR made from the same board. Units: RESOLUTION METRIC HUNDREDTH MICRON, 1 unit = 1e-5 mm, angles in
thousandths of a degree (counter-clockwise), Y up.

Format facts used here:
- Shapes are a list of PT vertices; an arc segment is (CWARC|ACWARC (PT centre) (PT end)) and a semicircle
  (CWSEMI|ACWSEMI (PT end)), both from the previous vertex. A (CUTOUT ...) child of a shape is a hole.
- A pad shape is a centre size plus a left and a right extension: RECTANGLE/FINGER/BULLET/ROUNDED size left
  right. PADREASSIGN replaces the shape on one layer (size 0 = no feature); a pad code without a reassign has
  its default shape on the electrical layers only. DRILLLENGTH makes the drill a slot with that distance between
  the end centres.
- COPPER items with POURED hold the finished pour (clearances and cutouts included), so pours are not recomputed.
  A TEMPLATE only holds the pouring rules; one without a COPPER that names it (POURED id) is not poured. An open
  shape (OPENSHAPE) of a COPPER is a line of copper with the width of its copper code (thermal reliefs). A HATCHED
  shape is filled with the lines of its HATCHCODE: (HATCH step (ORIENT angle) width), angle in 1/1000 degree.
  REGENERATE in a POURING is the automatic-repour setting, not a flag for an out-of-date pour.
- A POWER layer (like ELEC, with a layer number) is an implied plane over the whole board outline in the net that
  has the name of the layer; the archive stores no copper for it. A REFPLANE flag on an ELEC layer marks a plane
  that is poured by templates.
- Whether a component name (NAMECOL), second name (NAME2COL) or part name (PARTNAMECOL) text shows is set in
  DISPLAY > PCBITEMCOLORS > COMPCOL: the layer exceptions (LAYEREXC) with or without (INVISIBLE), else the
  default settings (DFLTSETTINGS (INVISIBLE)); ALLINVIS in the defaults hides the item on every layer (checked
  against the Gerber files of the fixture: the part names of the silkscreen are absent from them).
- A route is a PT list; (ROUTEWIDTH w) is the width of the next segment.
- A component is placed from its symbol: shift by the symbol origin, mirror (bottom side), rotate ORIENT, move to
  its PT. A mirrored component swaps the layer of every pair in SWAPPAIR.
"""

from collections import defaultdict
import math
from pathlib import Path
import re

from shapely.affinity import affine_transform, rotate, scale, translate
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union

from appParsers.board_primitives import BoardPrimitives
from camlib import circle_quad_segs, gerber_circle_steps

MAX_BYTES = 64 * 1024 * 1024


class CadstarParseError(ValueError):
    """Malformed or unsupported CADSTAR PCB archive."""


class _Quoted(str):
    """A quoted string token (an atom is a plain str)."""


_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[()]|[^\s()"]+', re.S)


def _tokenize(text):
    """The nested lists of the archive: [head, child, ...], with quoted strings as _Quoted."""
    stack = [[]]
    current = stack[0]
    for token in _TOKEN.findall(text):
        first = token[0]
        if first == '(':
            current = []
            stack.append(current)
        elif first == ')':
            if len(stack) < 2:
                raise CadstarParseError('Unbalanced parenthesis in the CADSTAR archive')
            node = stack.pop()
            current = stack[-1]
            if node:
                current.append(node)
        elif first == '"':
            current.append(_Quoted(token[1:-1]))
        else:
            current.append(token)
    if len(stack) != 1:
        raise CadstarParseError('The CADSTAR archive is truncated (an open parenthesis at the end)')
    if len(stack[0]) != 1 or not isinstance(stack[0][0], list):
        raise CadstarParseError('The CADSTAR archive does not have a single root')
    return stack[0][0]


def _kids(node, head):
    return [c for c in node if isinstance(c, list) and c[0] == head]


def _kid(node, head):
    for c in node:
        if isinstance(c, list) and c[0] == head:
            return c
    return None


def _text(raw):
    """A quoted archive string with its escapes resolved: \\\\ -> \\, \\" -> ", \\n -> line break."""
    return str(raw).replace('\\\\', '\x00').replace('\\"', '"').replace('\\r', '').replace(
        '\\n', '\n').replace('\x00', '\\')


class CadstarParser:
    source_kind = 'cadstar'
    UNIT = 1e-5
    TESTED_FORMATS = ((2, 19),)
    ALIGNS = {'TOPLEFT': 'top left', 'TOPCENTER': 'top', 'TOPRIGHT': 'top right',
              'CENTERLEFT': 'left', 'CENTERCENTER': '', 'CENTERRIGHT': 'right',
              'BOTTOMLEFT': 'bottom left', 'BOTTOMCENTER': 'bottom', 'BOTTOMRIGHT': 'bottom right'}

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
        self._warned = set()
        self._text_engine = None
        self._primitives = BoardPrimitives(self._options)

    # ------------------------------------------------------------------ helpers
    def _segs(self, radius):
        steps = self.circle_steps or gerber_circle_steps(self._options, radius, 'MM')
        return circle_quad_segs(steps)

    def _warn(self, message):
        if message not in self._warned:
            self._warned.add(message)
            self.warnings.append(message)

    def _check(self):
        if self.app is not None and self.app.abort_flag:
            raise CadstarParseError('Import cancelled')

    def _circle(self, centre, radius):
        return Point(centre).buffer(radius, quad_segs=self._segs(radius))

    def _xy(self, node):
        try:
            return float(node[1]) * self.UNIT, float(node[2]) * self.UNIT
        except (IndexError, ValueError) as error:
            raise CadstarParseError('Invalid CADSTAR point %s' % node[:3]) from error

    def _angle(self, node):
        found = _kid(node, 'ORIENT')
        return float(found[1]) / 1000.0 if found is not None else 0.0

    # ------------------------------------------------------------------ entry points
    def parse_file(self, filename):
        try:
            with open(str(filename), 'rb') as handle:
                data = handle.read(MAX_BYTES + 1)
        except OSError as error:
            self._reset()
            raise CadstarParseError('Cannot read CADSTAR archive: %s' % error) from error
        return self.parse_bytes(data, project_name=Path(str(filename)).stem)

    def parse_bytes(self, data, project_name=''):
        self._reset()
        try:
            if len(data) > MAX_BYTES:
                raise CadstarParseError('CADSTAR archive exceeds the 64 MiB input limit')
            text = bytes(data).decode('cp1252', errors='replace')
            if not re.match(r'\s*\(\s*CADSTARPCB\b', text):
                raise CadstarParseError('Not a CADSTAR PCB archive (no CADSTARPCB root)')
            root = _tokenize(text)
            self._build(root)
        except Exception as error:
            self._reset()
            if isinstance(error, CadstarParseError):
                raise
            raise CadstarParseError('Cannot read CADSTAR archive: %s' % error) from error
        return self

    # ------------------------------------------------------------------ definitions
    def _read_header(self, root):
        header = _kid(root, 'HEADER') or []
        resolution = _kid(header, 'RESOLUTION')
        unit = _kid(resolution, 'METRIC') if resolution else None
        if unit is None or unit[1:3] != ['HUNDREDTH', 'MICRON']:
            raise CadstarParseError('Unsupported CADSTAR resolution (only METRIC HUNDREDTH MICRON)')
        fmt = _kid(header, 'FORMAT')
        if fmt is not None and fmt[1] == 'LAYOUT':
            try:
                version = (int(fmt[2]), int(fmt[3]))
            except (IndexError, ValueError):
                version = None
            if version not in self.TESTED_FORMATS:
                self.serialization_warning = (
                    'CADSTAR archive format %s has not been tested (tested: %s). Import will be attempted. '
                    'Check the imported geometry before manufacturing.' % (
                        ' '.join(str(v) for v in fmt[1:]), ', '.join('LAYOUT %d %d' % v for v in self.TESTED_FORMATS)))
                self._warn(self.serialization_warning)

    def _read_layers(self, defs):
        self._layer_def = {}
        self._swap = {}
        elec = []
        for node in _kids(defs, 'LAYER'):
            lid, name = node[1], str(node[2])
            info = {'id': lid, 'name': name, 'role': 'other', 'side': None, 'plane': _kid(node, 'REFPLANE') is not None,
                    'implied': False}
            kind = node[3][0] if isinstance(node[3], list) else ''
            if kind in ('ELEC', 'POWER'):
                info['role'] = 'copper'
                if kind == 'POWER':
                    info['plane'] = info['implied'] = True
                info['order'] = int(node[3][1])
                elec.append(info)
            elif kind == 'NONELEC':
                info['order'] = int(node[3][1])
                sub = _kid(node, 'LASUBTYP')
                info['role'] = {'LAYERSUBTYPE_SOLDERRESIST': 'mask', 'LAYERSUBTYPE_PASTE': 'paste',
                                'LAYERSUBTYPE_SILKSCREEN': 'silk'}.get(sub[1] if sub else '', 'other')
            elif kind == 'DOC':
                info['role'] = 'doc'
            elif kind in ('ALLELEC', 'ALLLAYER', 'ALLDOC', 'NOLAYER', 'ASSCOMPCOPP', 'JUMPERLAYER'):
                info['role'] = kind
            else:
                info['role'] = 'construction'
            self._layer_def[lid] = info
        elec.sort(key=lambda info: info['order'])
        if not elec:
            raise CadstarParseError('The CADSTAR archive has no electrical layer')
        self._copper = [info['id'] for info in elec]
        top, bottom = elec[0]['order'], elec[-1]['order']
        for info in self._layer_def.values():
            if info['role'] in ('copper', 'mask', 'paste', 'silk', 'other'):
                order = info.get('order')
                info['side'] = 'top' if order == top else 'bottom' if order == bottom else None
            if info['role'] in ('doc', 'silk', 'other') and info['side'] is None:
                lowered = info['name'].lower()
                info['side'] = 'top' if 'top' in lowered else 'bottom' if 'bottom' in lowered else None
        for pair in _kids(defs, 'SWAPPAIR'):
            self._swap[pair[1]] = pair[2]
            self._swap[pair[2]] = pair[1]

    def _read_codes(self, codes):
        self._line, self._copper_width, self._route_codes, self._text_code = {}, {}, {}, {}
        for node in _kids(codes, 'LINECODE'):
            self._line[node[1]] = float(node[3]) * self.UNIT
        for node in _kids(codes, 'COPPERCODE'):
            self._copper_width[node[1]] = float(node[3]) * self.UNIT
        for node in _kids(codes, 'ROUTECODE'):
            self._route_codes[node[1]] = float(node[3]) * self.UNIT
        for node in _kids(codes, 'TEXTCODE'):
            self._text_code[node[1]] = tuple(float(v) * self.UNIT for v in node[3:6])
        self._hatch_codes = {}
        for node in _kids(codes, 'HATCHCODE'):
            hatches = []
            for hatch in _kids(node, 'HATCH'):
                orient = _kid(hatch, 'ORIENT')
                if len(hatch) > 3 and orient is not None:
                    hatches.append((float(hatch[1]) * self.UNIT, float(orient[1]) / 1000.0, float(hatch[3]) * self.UNIT))
            self._hatch_codes[node[1]] = hatches
        self._pad = {node[1]: node for node in _kids(codes, 'PADCODE')}
        self._via_codes = {node[1]: node for node in _kids(codes, 'VIACODE')}
        self._pair = {}
        for node in _kids(codes, 'LAYERPAIR'):
            ref = _kid(node, 'VIACODEREF')
            self._pair[node[1]] = (int(node[3]), int(node[4]), ref[1] if ref else None)

    def _read_display(self, root):
        """Text visibility per kind: {text kind: (all invisible, visible by default, {layer id: visible})}."""
        self._text_vis = {}
        display = _kid(root, 'DISPLAY')
        items = _kid(display, 'PCBITEMCOLORS') if display else None
        comp = _kid(items, 'COMPCOL') if items else None
        if comp is None:
            return
        for head, kind in (('NAMECOL', 'COMP_NAME'), ('NAME2COL', 'COMP_NAME2'), ('PARTNAMECOL', 'PART_NAME')):
            node = _kid(comp, head)
            if node is None:
                continue
            defaults = _kid(node, 'DFLTSETTINGS') or []
            self._text_vis[kind] = (_kid(defaults, 'ALLINVIS') is not None, _kid(defaults, 'INVISIBLE') is None,
                                    {e[1]: _kid(e, 'INVISIBLE') is None for e in _kids(node, 'LAYEREXC')})

    def _text_visible(self, kind, lid):
        rule = self._text_vis.get(kind)
        if rule is None:
            return True
        all_invisible, default, exceptions = rule
        return not all_invisible and exceptions.get(lid, default)

    # ------------------------------------------------------------------ shapes
    def _hatch_fill(self, polygon, code):
        """The lines of the hatch code inside a polygon (the lines are anchored at the origin of the board)."""
        hatches = self._hatch_codes.get(code)
        if polygon.is_empty:
            return polygon
        if not hatches:
            self._warn('A CADSTAR hatch code (%s) is not defined: its hatched shapes were imported as solid' % code)
            return polygon
        minx, miny, maxx, maxy = polygon.bounds
        reach = math.hypot(max(abs(minx), abs(maxx)), max(abs(miny), abs(maxy))) + 1.0
        lines = []
        for step, angle, width in hatches:
            if step <= 0 or width <= 0 or 2 * reach / step > 20000:
                self._warn('A CADSTAR hatched shape with a very fine hatch was imported as solid')
                return polygon
            if width >= step:
                return polygon
            for k in range(-int(reach / step) - 1, int(reach / step) + 2):
                lines.append(rotate(box(-reach, k * step - width / 2, reach, k * step + width / 2), angle, origin=(0, 0)))
        return polygon.intersection(unary_union(lines))

    def _arc_points(self, start, end, centre, clockwise):
        radius = (math.hypot(start[0] - centre[0], start[1] - centre[1]) +
                  math.hypot(end[0] - centre[0], end[1] - centre[1])) / 2
        a0 = math.atan2(start[1] - centre[1], start[0] - centre[0])
        a1 = math.atan2(end[1] - centre[1], end[0] - centre[0])
        delta = a1 - a0
        if clockwise:
            while delta > -1e-9:
                delta -= 2 * math.pi
        else:
            while delta < 1e-9:
                delta += 2 * math.pi
        steps = max(2, int(math.ceil(abs(delta) / (2 * math.pi) * 4 * self._segs(max(radius, 1e-6)))))
        r0 = math.hypot(start[0] - centre[0], start[1] - centre[1])
        r1 = math.hypot(end[0] - centre[0], end[1] - centre[1])
        points = []
        for k in range(1, steps):
            t = k / steps
            r = r0 + (r1 - r0) * t
            a = a0 + delta * t
            points.append((centre[0] + r * math.cos(a), centre[1] + r * math.sin(a)))
        points.append(end)
        return points

    def _path(self, items):
        """Points along PT / arc children, starting at the first PT. Width markers are returned with them."""
        points = []
        marks = []
        for item in items:
            if not isinstance(item, list):
                continue
            head = item[0]
            if head == 'PT':
                points.append(self._xy(item))
            elif head in ('CWARC', 'ACWARC', 'CWSEMI', 'ACWSEMI') and points:
                points.extend(self._curve(points[-1], item))
        return points, marks

    def _curve(self, start, item):
        """The points after `start` of an arc / semicircle child."""
        head = item[0]
        if head in ('CWARC', 'ACWARC'):
            pts = [self._xy(p) for p in _kids(item, 'PT')]
            if len(pts) != 2:
                raise CadstarParseError('Invalid CADSTAR arc')
            return self._arc_points(start, pts[1], pts[0], head == 'CWARC')
        end = self._xy(_kid(item, 'PT'))
        centre = ((start[0] + end[0]) / 2, (start[1] + end[1]) / 2)
        a = math.atan2(start[1] - centre[1], start[0] - centre[0])
        r = math.hypot(start[0] - centre[0], start[1] - centre[1])
        steps = max(2, int(math.ceil(2 * self._segs(max(r, 1e-6)))))
        sign = -1 if head == 'CWSEMI' else 1
        points = [(centre[0] + r * math.cos(a + sign * math.pi * k / steps),
                   centre[1] + r * math.sin(a + sign * math.pi * k / steps)) for k in range(1, steps)]
        points.append(end)
        return points

    def _polygon(self, node):
        """A SOLID / OUTLINE shape with its CUTOUT holes as a shapely geometry."""
        points, _ = self._path(node)
        if len(points) < 3:
            return Polygon()
        shape = Polygon(points)
        if not shape.is_valid:
            shape = shape.buffer(0)
        holes = []
        for cut in _kids(node, 'CUTOUT'):
            hole, _ = self._path(cut)
            if len(hole) >= 3:
                holes.append(Polygon(hole).buffer(0))
        if holes:
            # one difference with all the cutouts instead of one per cutout against the big shape
            shape = shape.difference(holes[0] if len(holes) == 1 else unary_union(holes))
        return shape

    def _stroke(self, points, width):
        if width <= 0 or len(points) < 1:
            return Polygon()
        if len(set(points)) == 1:
            return self._circle(points[0], width / 2)
        return LineString(points).buffer(width / 2, quad_segs=self._segs(width / 2), cap_style='round')

    # ------------------------------------------------------------------ pad shapes
    def _shape(self, node):
        """A pad / via shape node in its own frame (centre at the origin) or None for no feature."""
        kind, params = node[0], [float(v) * self.UNIT for v in node[1:] if not isinstance(v, list)]
        if not params or params[0] <= 0:
            return None
        size = params[0]
        left = params[1] if len(params) > 1 else 0.0
        right = params[2] if len(params) > 2 else 0.0
        if kind == 'ROUND':
            shape = self._circle((0, 0), size / 2)
        elif kind == 'SQUARE':
            shape = box(-size / 2, -size / 2, size / 2, size / 2)
        elif kind == 'RECTANGLE':
            shape = box(-size / 2 - left, -size / 2, size / 2 + right, size / 2)
        elif kind == 'FINGER':
            shape = LineString([(-left, 0), (right, 0)]).buffer(size / 2, quad_segs=self._segs(size / 2))
        elif kind == 'BULLET':
            shape = unary_union([box(-size / 2 - left, -size / 2, right, size / 2), self._circle((right, 0), size / 2)])
        elif kind == 'ROUNDED':
            radius = size / 2
            shape = box(-size / 2 - left, -size / 2, size / 2 + right, size / 2)
            if len(params) > 3 and params[3] > 0:
                radius = min(params[3], size / 2)
            shape = shape.buffer(-radius).buffer(radius, quad_segs=self._segs(radius))
        elif kind == 'ANNULUS':
            outer = size
            inner = size - 2 * left if left else 0.0
            shape = self._circle((0, 0), outer / 2)
            if inner > 0:
                shape = shape.difference(self._circle((0, 0), inner / 2))
        elif kind == 'DIAMOND':
            shape = Polygon([(size / 2, 0), (0, size / 2), (-size / 2, 0), (0, -size / 2)])
        elif kind == 'OCTAGON':
            radius = size / 2 / math.cos(math.pi / 8)
            shape = Polygon([(radius * math.cos(math.pi / 8 + k * math.pi / 4),
                              radius * math.sin(math.pi / 8 + k * math.pi / 4)) for k in range(8)])
        else:
            self._warn('Unsupported CADSTAR pad shape %s was skipped' % kind)
            return None
        angle = self._angle(node)
        return rotate(shape, angle, origin=(0, 0)) if angle else shape

    SHAPES = ('ROUND', 'SQUARE', 'RECTANGLE', 'FINGER', 'BULLET', 'ROUNDED', 'ANNULUS', 'DIAMOND', 'OCTAGON')

    def _code_shapes(self, code, reassign):
        """{layer id: shape node or None} of a pad / via code: 'default' plus every reassign."""
        key = (id(code), reassign)
        cached = self._node_cache.get(key)
        if cached is not None:
            return cached
        result = {}
        self._node_cache[key] = result
        default = next((c for c in code if isinstance(c, list) and c[0] in self.SHAPES), None)
        result['default'] = default
        for item in _kids(code, reassign):
            shape = next((c for c in item if isinstance(c, list) and c[0] in self.SHAPES), None)
            result[item[1]] = shape
        return result

    def _code_polygon(self, key, code, reassign):
        cache = self._shape_cache
        cached = cache.get(key)
        if cached is None:
            cached = {}
            for layer, node in self._code_shapes(code, reassign).items():
                cached[layer] = self._shape(node) if node is not None else None
            cache[key] = cached
        return cached

    # ------------------------------------------------------------------ placement
    @staticmethod
    def _matrix(angle=0.0, mirror=False, x=0.0, y=0.0):
        """The affine matrix (a, b, d, e, xoff, yoff) of: mirror in x, rotate by `angle` degrees, move by (x, y),
        all about the origin."""
        radians = math.radians(angle)
        cosp, sinp = math.cos(radians), math.sin(radians)
        if abs(cosp) < 2.5e-16:
            cosp = 0.0
        if abs(sinp) < 2.5e-16:
            sinp = 0.0
        sign = -1.0 if mirror else 1.0
        return cosp * sign, -sinp, sinp * sign, cosp, x, y

    @staticmethod
    def _then(first, second):
        """The matrix of `first` followed by `second`."""
        a1, b1, d1, e1, x1, y1 = first
        a2, b2, d2, e2, x2, y2 = second
        return (a2 * a1 + b2 * d1, a2 * b1 + b2 * e1, d2 * a1 + e2 * d1, d2 * b1 + e2 * e1,
                a2 * x1 + b2 * y1 + x2, d2 * x1 + e2 * y1 + y2)

    def _place(self, geometry, placement):
        """A symbol-frame geometry (symbol origin already removed) on the board."""
        if geometry.is_empty or placement is None:
            return geometry
        (x, y), angle, mirror = placement
        return affine_transform(geometry, self._matrix(angle, mirror, x, y))

    def _layer(self, lid, placement):
        if placement is not None and placement[2]:
            return self._swap.get(lid, lid)
        return lid

    def _targets(self, lid):
        info = self._layer_def.get(lid)
        if info is None:
            return []
        if info['role'] in ('ALLELEC', 'ALLLAYER'):
            return list(self._copper)
        if info['role'] in ('NOLAYER', 'ALLDOC', 'construction', 'ASSCOMPCOPP', 'JUMPERLAYER'):
            return []
        return [lid]

    def _put(self, lid, solid, follow=None, source=None, defer=False, net=None):
        """Add a feature to the layer. `source` = ('flash', shape, width, height, angle) or ('stroke', width)
        names the source feature that BoardPrimitives keeps; `follow` is its centre / centre line. A deferred
        feature (a pad or via on a plane layer) is added in _finish when the stored pour does not hold it."""
        if solid is None or solid.is_empty:
            return
        for target in self._targets(lid):
            if defer:
                self._deferred[target].append((solid, follow, source, net))
                continue
            self._solid[target].append(solid)
            self._follow[target].append(solid.boundary if follow is None else follow)
            if source is None:
                continue
            if source[0] == 'flash':
                self._primitives.flash(target, solid, follow, *source[1:])
            else:
                self._primitives.stroke(target, solid, follow, source[1])

    def _flash_source(self, node, angle=0.0, placement=None):
        """('flash', shape, width, height, angle) of a pad / via shape node; the angle is that of the placed shape.
        Shapes that are not centred on their origin or have a hole are a block."""
        kind = node[0]
        params = [float(v) * self.UNIT for v in node[1:] if not isinstance(v, list)]
        size = params[0]
        left = params[1] if len(params) > 1 else 0.0
        right = params[2] if len(params) > 2 else 0.0
        angle += self._angle(node)
        if placement is not None:
            angle = placement[1] + (-angle if placement[2] else angle)
        if kind == 'ROUND':
            return 'flash', 'circle', size, size, angle
        if kind == 'SQUARE':
            return 'flash', 'rect', size, size, angle
        if kind in ('RECTANGLE', 'FINGER') and abs(left - right) < 1e-9:
            return 'flash', 'rect' if kind == 'RECTANGLE' else 'oval', size + left + right, size, angle
        return 'flash', 'block', size, size, angle

    # ------------------------------------------------------------------ text
    def _engine(self):
        if self._text_engine is None:
            from appParsers.ParseKiCadPcb import KiCadPcbParser
            self._text_engine = KiCadPcbParser(app=self.app, circle_steps=self.circle_steps)
        return self._text_engine

    def _text_shape(self, string, code, node, anchor_shift=(0.0, 0.0)):
        """Text of a TEXT / TEXTLOC node at the origin, rotated and mirrored as the node says: (solid, follow)."""
        width, height, char_width = self._text_code.get(code, (0.0, 0.0, 0.0))
        if height <= 0 or width <= 0 or not str(string).strip():
            return Polygon(), None
        align = _kid(node, 'ALIGN')
        justify = self.ALIGNS.get(align[1] if align else 'BOTTOMLEFT', 'bottom left')
        engine = self._engine()
        # CADSTAR text height is the whole line cell: the capitals fill the upper 79 % of it
        cap = 0.79 * height
        size_h = cap / engine.CAP_RATIO
        horizontal = ' '.join(w for w in justify.split() if w not in ('top', 'bottom'))
        mirror = _kid(node, 'MIRROR') is not None
        size_w = (char_width or height) / engine.CAP_RATIO
        single = '\n' not in str(string)
        # a right or centre aligned line is measured with the gap that follows its last character
        # (the Gerber output of CADSTAR ends the ink one gap before the anchor): align it here
        angle = self._angle(node)
        key = (str(string), code, justify, mirror, angle)
        cached = self._text_cache.get(key)
        if cached is not None:
            return cached, None
        solid, follows = engine._text_geometry(
            str(string), size_w, size_h, width, 'bottom ' + (horizontal if not single else 'left'),
            mirror and not single)
        if solid.is_empty:
            return Polygon(), None
        dx = 0.0
        if single:
            line_width = max(f.bounds[2] for f in follows) + engine.ADVANCE_PAD * size_h * engine.CAP_RATIO / 6 * size_w / size_h
            dx = -line_width if horizontal == 'right' else -line_width / 2 if horizontal == '' else 0.0
        extra = (str(string).count('\n')) * size_h * engine.LINE_SPACING
        if 'top' in justify:
            dy = -(extra + cap)
        elif 'bottom' in justify:
            dy = 0.21 * height
        else:
            dy = -(extra + cap - 0.21 * height) / 2
        # move by dx, mirror a single line, move by dy, rotate: one transform of the solid (the follow lines are
        # not used by the callers)
        matrix = self._then(self._then((1.0, 0.0, 0.0, 1.0, dx, 0.0), self._matrix(0.0, single and mirror)),
                            (1.0, 0.0, 0.0, 1.0, 0.0, dy))
        if angle:
            matrix = self._then(matrix, self._matrix(angle))
        solid = affine_transform(solid, matrix)
        self._text_cache[key] = solid
        return solid, None

    # ------------------------------------------------------------------ figures and items
    def _figure(self, node, placement=None, layer=None):
        """FIGURE id linecode layer (SOLID|OUTLINE|OPENSHAPE ...): the stroked or filled shape on its layer."""
        width = self._line.get(node[2], 0.0)
        lid = self._layer(layer or node[3], placement)
        for shape in node[4:]:
            if not isinstance(shape, list) or shape[0] not in ('SOLID', 'OUTLINE', 'OPENSHAPE', 'HATCHED'):
                continue
            points, _ = self._path(shape)
            if len(points) < 2:
                continue
            if shape[0] == 'OPENSHAPE':
                solid = self._stroke(points, width)
            else:
                polygon = self._polygon(shape)
                outline = self._stroke(points + [points[0]], width)
                if shape[0] == 'HATCHED':
                    polygon = self._hatch_fill(polygon, shape[1])
                solid = unary_union([polygon, outline]) if shape[0] in ('SOLID', 'HATCHED') else outline
            self._put(lid, self._place(solid, placement))

    def _comp_text(self, node, placement, string):
        for item in _kids(node, 'TEXTLOC'):
            kind = item[1]
            if kind in ('COMP_NAME', 'COMP_NAME2'):
                label = string[0]
            elif kind == 'PART_NAME':
                label = string[1]
            else:
                continue
            if not label or not self._text_visible(kind, item[3]):
                continue
            solid, _ = self._text_shape(label, item[2], item)
            if not solid.is_empty:
                x, y = self._xy(_kid(item, 'PT'))
                self._put(item[3], translate(solid, x, y))

    # ------------------------------------------------------------------ the layout
    def _flash_pad(self, pad, sym_origin, placement):
        point, code_id, side = _kid(pad, 'PT'), pad[3], pad[4]
        code = self._pad.get(code_id)
        if code is None or point is None:
            self._warn('A pad refers to a pad code that is not defined and was skipped')
            return
        # layers are picked in the frame of the symbol (TOP = the component side), the placement swaps them
        x, y = self._xy(point)
        x -= sym_origin[0]
        y -= sym_origin[1]
        polygons = self._code_polygon(code_id, code, 'PADREASSIGN')
        nodes = self._code_shapes(code, 'PADREASSIGN')
        angle = self._angle(pad)
        copper_sides = ('top', 'bottom') if side == 'THRU' else ('top',) if side == 'TOP' else ('bottom',)
        plated = False
        # copper on the electrical layers of the pad
        for index, lid in enumerate(self._copper):
            outer = index in (0, len(self._copper) - 1)
            if side != 'THRU' and not (outer and ((index == 0) == (side == 'TOP'))):
                continue
            shape = polygons.get(lid, polygons['default'])
            if shape is None:
                continue
            plated = True
            # on a plane layer the stored pour holds the pad copper, the clearance and the thermal relief
            self._pad_to(lid, shape, x, y, angle, placement, nodes.get(lid, nodes['default']),
                         self._layer_def[lid]['plane'], self._pin_net.get((self._comp_id, pad[1])))
        # mask and paste openings of the reassigned layers on the sides of the pad
        for lid, info in self._layer_def.items():
            if info['role'] not in ('mask', 'paste') or info['side'] not in copper_sides:
                continue
            shape = polygons.get(lid, polygons['default'])
            if shape is None:
                continue
            self._pad_to(lid, shape, x, y, angle, placement, nodes.get(lid, nodes['default']))
        drill = _kid(code, 'DRILL')
        if drill is not None:
            self._hole(float(drill[1]) * self.UNIT, _kid(code, 'DRILLLENGTH'), x, y, angle, placement,
                       plated, polygons['default'], nodes['default'])

    def _pad_to(self, lid, shape, x, y, angle, placement, node, defer=False, net=None):
        actual = self._layer(lid, placement)
        matrix = self._matrix(angle, False, x, y)
        centre = Point(x, y)
        if placement is not None:
            (px, py), pangle, pmirror = placement
            place = self._matrix(pangle, pmirror, px, py)
            matrix = self._then(matrix, place)
            centre = Point(place[0] * x + place[1] * y + place[4], place[2] * x + place[3] * y + place[5])
        placed = affine_transform(shape, matrix)
        self._put(actual, placed, centre, self._flash_source(node, angle, placement), defer, net)

    def _hole(self, diameter, length, x, y, angle, placement, plated, shape, node):
        if diameter <= 0:
            return
        group = 'PTH' if plated else 'NPTH'
        centre = self._place(Point(x, y), placement)
        if length is not None and float(length[1]) > 0:
            half = float(length[1]) * self.UNIT / 2
            orient = angle + (self._angle(node) if node is not None else 0.0)
            ends = [self._place(translate(rotate(Point(dx, 0), orient, origin=(0, 0)), x, y), placement)
                    for dx in (-half, half)]
            self._drill(group, diameter, None, (ends[0], ends[1]))
        else:
            self._drill(group, diameter, centre, None)

    def _drill(self, group, diameter, centre, slot):
        diameter = round(diameter, 6)
        key = tuple(round(v, 5) for p in (slot or (centre,)) for v in (p.x, p.y))
        # two pads at one place are one hole (the drill file of CADSTAR lists it once)
        if (group, diameter, key) not in self._hole_keys:
            self._hole_keys.add((group, diameter, key))
            self._holes[group][diameter].append((centre, slot))

    def _via(self, via, net=None):
        code_id, pair_id, point = via[2], via[3], _kid(via, 'PT')
        code = self._via_codes.get(code_id)
        if code is None or point is None:
            return
        first, last, _ = self._pair.get(pair_id, (1, len(self._copper), None))
        x, y = self._xy(point)
        polygons = self._code_polygon(code_id, code, 'VIAREASSIGN')
        nodes = self._code_shapes(code, 'VIAREASSIGN')
        for lid in self._copper:
            order = self._layer_def[lid]['order']
            if first <= order <= last and (polygons.get(lid, polygons['default']) is not None):
                self._put(lid, translate(polygons.get(lid, polygons['default']), x, y), Point(x, y),
                          self._flash_source(nodes.get(lid, nodes['default'])), self._layer_def[lid]['plane'], net)
        sides = (['top'] if first == 1 else []) + (['bottom'] if last == len(self._copper) else [])
        for lid, info in self._layer_def.items():
            shape = polygons.get(lid, polygons['default'])
            if info['role'] in ('mask', 'paste') and info['side'] in sides and shape is not None:
                self._put(lid, translate(shape, x, y), Point(x, y), self._flash_source(nodes.get(lid, nodes['default'])))
        drill = _kid(code, 'DRILL')
        if drill is not None:
            full = first == 1 and last == len(self._copper)
            group = 'PTH' if full else 'PTH_%s-%s' % (first, last)
            self._drill(group, float(drill[1]) * self.UNIT, Point(x, y), None)

    def _route(self, conn, default_width):
        for route in _kids(conn, 'ROUTE'):
            width = default_width
            last = None
            segments = []
            for item in route[2:]:
                if not isinstance(item, list):
                    continue
                head = item[0]
                if head == 'ROUTEWIDTH':
                    width = float(item[1]) * self.UNIT
                    continue
                if head == 'PT':
                    new = [self._xy(item)]
                elif last is not None and head in ('CWARC', 'ACWARC', 'CWSEMI', 'ACWSEMI'):
                    new = self._curve(last, item)
                else:
                    continue
                for point in new:
                    if last is not None:
                        segments.append((last, point, width))
                    last = point
            current_width, current = None, []
            for start, end, w in segments:
                if w != current_width or (current and current[-1] != start):
                    if current:
                        self._put(route[1], self._stroke(current, current_width), LineString(current),
                                  ('stroke', current_width))
                    current, current_width = [start], w
                current.append(end)
            if current:
                self._put(route[1], self._stroke(current, current_width), LineString(current),
                          ('stroke', current_width))

    def _board(self, layout):
        outlines = []
        for board in _kids(layout, 'BOARD'):
            outline = _kid(board, 'OUTLINE')
            if outline is None:
                continue
            outlines.append((self._polygon(outline), self._line.get(board[2], 0.0), self._path(outline)[0]))
        if not outlines:
            raise CadstarParseError('The CADSTAR archive has no board outline')
        self.board_outline = unary_union([o[0] for o in outlines])
        if self.board_outline.is_empty:
            raise CadstarParseError('The CADSTAR board outline is not a closed shape')
        for polygon, width, points in outlines:
            self._outline.append(self._stroke(points + ([points[0]] if points[0] != points[-1] else []),
                                              width or 0.025))
        if _kids(layout, 'AREA'):
            self._warn('CADSTAR areas (board cutouts, keepouts) are not imported')

    def _build(self, root):
        if root[0] != 'CADSTARPCB':
            raise CadstarParseError('Not a CADSTAR PCB archive')
        self._read_header(root)
        assignments = _kid(root, 'ASSIGNMENTS')
        layout = _kid(root, 'LAYOUT')
        if assignments is None or layout is None:
            raise CadstarParseError('The CADSTAR archive has no layout')
        self._read_layers(_kid(assignments, 'LAYERDEFS') or [])
        self._read_codes(_kid(assignments, 'CODEDEFS') or [])
        self._read_display(root)
        self._shape_cache = {}
        self._node_cache = {}
        self._text_cache = {}
        self._pour = defaultdict(list)
        self._poured = set()
        self._hatched = {}
        self._pour_by_template = defaultdict(list)
        self._deferred = defaultdict(list)
        self._solid = defaultdict(list)
        self._follow = defaultdict(list)
        self._holes = defaultdict(lambda: defaultdict(list))
        self._outline = []
        self._hole_keys = set()
        symbols = {node[1]: node for node in _kids(_kid(root, 'LIBRARY') or [], 'SYMDEF')}
        parts = {node[1]: str(node[2]) for node in _kids(_kid(root, 'PARTS') or [], 'PART')}
        self._board(layout)
        self._templates = [(t[1], t[5], t[4]) for t in _kids(layout, 'TEMPLATE')]
        self._pin_net = {(pin[2], pin[3]): net[1] for net in _kids(layout, 'NET') for pin in _kids(net, 'PIN')
                         if len(pin) > 3}
        self._comp_id = None
        for node in layout:
            self._check()
            if not isinstance(node, list):
                continue
            head = node[0]
            if head == 'COMP':
                self._component(node, symbols, parts)
            elif head == 'FIGURE':
                self._figure(node)
            elif head == 'TEXT':
                self._text(node)
            elif head == 'COPPER':
                self._copper_item(node)
            elif head == 'NET':
                for conn in _kids(node, 'CONN'):
                    self._route(conn, self._route_width(conn))
                for via in _kids(node, 'VIA'):
                    self._via(via, node[1])
            elif head == 'DOCSYMBOL':
                self._docsymbol(node, symbols)
            elif head in ('TEMPLATE', 'NETSYNCH', 'BOARD', 'VHIERARCHY'):
                continue
            elif head not in ('AREA',):
                self._warn('CADSTAR %s items are not imported' % head)
        self._check_pours(_kids(layout, 'TEMPLATE'))
        self._finish()

    def _check_pours(self, templates):
        """Warn for every plane or pour whose copper the archive does not hold."""
        for template in templates:
            layer = self._layer_def.get(template[5], {})
            name = layer.get('name', template[5])
            pouring = _kid(template, 'POURING') or []
            if template[1] not in self._poured:
                self._warn("The CADSTAR template '%s' on layer '%s' is not poured: its copper is missing, "
                           "re-pour the template in CADSTAR and export again" % (template[3], name))
                continue
            if _kid(pouring, 'HATCHCODEREF') is not None and not self._hatched.get(template[1]):
                self._warn("The CADSTAR template '%s' on layer '%s' is hatched, but its stored copper is solid: "
                           "it was imported as stored" % (template[3], name))
            outline = _kid(template, 'OUTLINE')
            stored = unary_union(self._pour_by_template[template[1]])
            if outline is not None and stored.difference(self._polygon(outline).buffer(0.2)).area > 0.01:
                self._warn("The CADSTAR template '%s' on layer '%s' has stored copper outside its outline: the pour "
                           "may be out of date, re-pour the template in CADSTAR and export again" % (template[3], name))
        for lid in self._copper:
            info = self._layer_def[lid]
            if info['implied']:
                self._warn("The CADSTAR layer '%s' is a power plane (copper over the whole board in the net of the "
                           "layer, minus clearances): the archive does not store it, so only the pads and vias "
                           "were imported on it" % info['name'])
            elif info['plane'] and not self._pour[lid]:
                self._warn("The CADSTAR plane layer '%s' has no poured copper: the plane is missing, only its pads "
                           "and vias were imported" % info['name'])

    def _route_width(self, conn):
        return self._route_codes.get(conn[3], 0.0)

    def _copper_item(self, node):
        width = self._copper_width.get(node[2], 0.0)
        poured = _kid(node, 'POURED')
        if poured is not None:
            self._poured.add(poured[1])
        for shape in node[4:]:
            if not isinstance(shape, list) or shape[0] not in ('SOLID', 'HATCHED', 'OUTLINE', 'OPENSHAPE'):
                continue
            if shape[0] == 'OPENSHAPE':
                # a line of copper with the width of the copper code (the thermal reliefs of a pour)
                polygon = self._stroke(self._path(shape)[0], width)
            else:
                polygon = self._polygon(shape)
                if shape[0] == 'HATCHED' and not polygon.is_empty:
                    outline = self._stroke(self._path(shape)[0] + [self._path(shape)[0][0]], width)
                    polygon = unary_union([self._hatch_fill(polygon, shape[1]), outline])
                    if poured is not None:
                        self._hatched[poured[1]] = True
                elif width > 0 and not polygon.is_empty:
                    polygon = polygon.buffer(width / 2, quad_segs=self._segs(width / 2))
            if poured is not None:
                self._pour_by_template[poured[1]].append(polygon)
            for target in self._targets(node[3]):
                self._pour[target].append(polygon)
            self._put(node[3], polygon)

    def _text(self, node, placement=None, origin=(0.0, 0.0)):
        solid, _ = self._text_shape(_text(node[2]), node[3], node)
        if solid.is_empty:
            return
        x, y = self._xy(_kid(node, 'PT'))
        solid = translate(solid, x - origin[0], y - origin[1])
        self._put(self._layer(node[4], placement), self._place(solid, placement))

    def _component(self, node, symbols, parts):
        symbol = symbols.get(node[4])
        point = _kid(node, 'PT')
        if symbol is None or point is None:
            self._warn('A component refers to a symbol that is not defined and was skipped')
            return
        origin = self._xy(_kid(symbol, 'PT'))
        placement = (self._xy(point), self._angle(node), _kid(node, 'MIRROR') is not None)
        # the nets name the master record of a component, a variant record has the id of its master
        vcomp = _kid(node, 'VCOMPMASTER')
        self._comp_id = vcomp[1] if vcomp is not None else node[1]
        for pad in _kids(symbol, 'PAD'):
            self._flash_pad(pad, origin, placement)
        for figure in _kids(symbol, 'FIGURE'):
            shifted = self._figure_shift(figure, origin)
            self._figure(shifted, placement)
        for item in _kids(symbol, 'COMPCOPPER'):
            width = self._copper_width.get(item[1], 0.0)
            for shape in item[3:]:
                if isinstance(shape, list) and shape[0] in ('SOLID', 'OUTLINE'):
                    polygon = translate(self._polygon(shape), -origin[0], -origin[1])
                    if width > 0 and not polygon.is_empty:
                        polygon = polygon.buffer(width / 2, quad_segs=self._segs(width / 2))
                    self._put(self._layer(item[2], placement), self._place(polygon, placement))
        for item in _kids(symbol, 'TEXT'):
            self._text(item, placement, origin)
        self._comp_text(node, placement, (str(node[2]), parts.get(node[3], '')))

    def _figure_shift(self, figure, origin):
        """A symbol figure with its vertices moved by the symbol origin (a copy, the archive stays unchanged)."""
        def shift(node):
            if isinstance(node, list):
                if node[0] == 'PT':
                    return ['PT', str(float(node[1]) - origin[0] / self.UNIT), str(float(node[2]) - origin[1] / self.UNIT)]
                return [shift(c) for c in node]
            return node
        return shift(figure)

    def _docsymbol(self, node, symbols):
        symbol = symbols.get(node[2])
        point = _kid(node, 'PT')
        if symbol is None or point is None:
            return
        scale_node = _kid(node, 'SCALE')
        factor = float(scale_node[1]) / float(scale_node[2]) if scale_node else 1.0
        origin = self._xy(_kid(symbol, 'PT'))
        placement = (self._xy(point), self._angle(node), _kid(node, 'MIRROR') is not None)
        for figure in _kids(symbol, 'FIGURE'):
            shifted = self._figure_shift(figure, origin)
            width = self._line.get(figure[2], 0.0)
            for shape in shifted[4:]:
                if not isinstance(shape, list) or shape[0] not in ('SOLID', 'OUTLINE', 'OPENSHAPE'):
                    continue
                points, _ = self._path(shape)
                if len(points) < 2:
                    continue
                if shape[0] == 'OPENSHAPE':
                    solid = self._stroke(points, width)
                else:
                    solid = unary_union([self._polygon(shape), self._stroke(points + [points[0]], width)])
                solid = scale(solid, xfact=factor, yfact=factor, origin=(0, 0))
                self._put(node[3], self._place(solid, placement))

    # ------------------------------------------------------------------ result
    def _finish(self):
        # pads and vias of a plane layer: the stored pour holds those it covers, the others are flashed
        for lid, features in self._deferred.items():
            # on a poured plane layer a pad or via that the pour does not hold is left out: CADSTAR does not output
            # the unconnected pads of an inner layer (161 vias of the fixture sit outside the GND pour and the GND
            # Gerber has no copper there). Without a stored pour (an implied power plane, a plane that was not
            # poured) nothing is known, so every pad and via of the layer is flashed; so are those of the net of a
            # template of the layer that was not poured
            unpoured = {net for tid, layer, net in self._templates if layer == lid and tid not in self._poured}
            opened = 0
            for solid, follow, source, net in features:
                if self._pour[lid] and net not in unpoured:
                    continue
                opened += 1
                self._solid[lid].append(solid)
                self._follow[lid].append(solid.boundary if follow is None else follow)
                if source is not None:
                    self._primitives.flash(lid, solid, follow, *source[1:])
            if opened:
                self._warn("%d pads or vias of the CADSTAR plane layer '%s' were flashed because the archive holds "
                           "no poured copper for them: the plane copper around them is missing"
                           % (opened, self._layer_def[lid]['name']))
        order = []
        for lid in self._copper:
            order.append((lid, self._layer_def[lid]['name'], 'copper'))
        for role, label in (('mask', 'mask'), ('paste', 'paste'), ('silk', 'silk')):
            for side in ('top', 'bottom'):
                for lid, info in self._layer_def.items():
                    if info['role'] == role and info['side'] == side:
                        order.append((lid, info['name'], role))
        for lid, info in self._layer_def.items():
            if info['role'] == 'doc' and 'silk' in info['name'].lower():
                order.append((lid, info['name'], 'silk'))
        known = {item[0] for item in order}
        for lid, info in self._layer_def.items():
            if lid not in known and info['role'] in ('doc', 'other', 'mask', 'paste', 'silk') and self._solid.get(lid):
                order.append((lid, info['name'], 'other'))
        key = 0
        for lid, name, role in order:
            solids = self._solid.get(lid)
            if not solids:
                continue
            merged = unary_union(solids)
            if merged.is_empty:
                continue
            polygons = [p for p in self._polygons(merged)]
            result = {'name': name, 'solid_geometry': polygons, 'follow_geometry': list(self._follow.get(lid, [])),
                      'tools': {}}
            self._primitives.finish(lid, result)
            if not result.get('preserve_primitives'):
                result['tools'] = {0: {'type': 'REG', 'size': 0.0, 'geometry': [{'solid': p} for p in polygons]}}
            self.layers[key] = result
            if role != 'other':
                self.default_layers.append(key)
            key += 1
        outline = unary_union(self._outline)
        polygons = self._polygons(outline)
        self.layers[key] = {
            'name': 'Board Outline', 'solid_geometry': polygons, 'follow_geometry': list(self._outline),
            'tools': {0: {'type': 'REG', 'size': 0.0, 'geometry': [{'solid': p} for p in polygons]}}}
        self.default_layers.append(key)
        for group, sizes in sorted(self._holes.items()):
            tools = {}
            for index, diameter in enumerate(sorted(sizes), start=1):
                tool = {'tooldia': diameter, 'drills': [], 'slots': []}
                for centre, slot in sizes[diameter]:
                    if slot is None:
                        tool['drills'].append(centre)
                    else:
                        tool['slots'].append(slot)
                tools[index] = tool
            self.drill_groups[group] = tools

    @staticmethod
    def _polygons(geometry):
        if geometry.is_empty:
            return []
        if isinstance(geometry, Polygon):
            return [geometry]
        return [q for g in getattr(geometry, 'geoms', []) for q in CadstarParser._polygons(g)]
