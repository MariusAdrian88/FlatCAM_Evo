"""Native LibrePCB project/board parser.

``parse_file(path, pcb=None)`` -> self, with the attributes of the other board
importers: layers, drill_groups, default_layers, default_drill_groups, warnings,
board_outline, pcbs, default_pcb, pcb, name, version, copper_layers.

Coordinates are millimetres.  A project is read from its directory (the
``.librepcb-project`` marker) or from a ``.lppz``/zipped project; a standalone
``boards/<name>/board.lp`` is read with the project library found above it.
"""

import math
import os
import re
import zipfile
from datetime import datetime
from pathlib import Path

from shapely import LineString, Point, Polygon, set_precision
from shapely.affinity import affine_transform, rotate as shapely_rotate, translate
from shapely.geometry import box
from shapely.ops import polygonize, unary_union

from camlib import circle_quad_segs, gerber_circle_steps
from appParsers.board_primitives import BoardPrimitives
from appParsers.librepcb_font import StrokeFont


MAX_ENTRIES = 20000
MAX_ENTRY_BYTES = 192 << 20
MAX_TOTAL_BYTES = 768 << 20

_TOKEN = re.compile(r'\(|\)|"((?:\\.|[^"\\])*)"|([^\s()"]+)', re.S)
_ESCAPE = re.compile(r'\\(.)', re.S)
_ESCAPES = {'n': '\n', 't': '\t', 'r': '\r'}

_OUTLINE_LAYERS = frozenset(['brd_outlines'])
_CUTOUT_LAYERS = frozenset(['brd_cutouts', 'brd_plated_cutouts'])

_MIRRORED_LAYERS = {
    'top_cu': 'bot_cu', 'bot_cu': 'top_cu',
    'top_legend': 'bot_legend', 'bot_legend': 'top_legend',
    'top_names': 'bot_names', 'bot_names': 'top_names',
    'top_values': 'bot_values', 'bot_values': 'top_values',
    'top_documentation': 'bot_documentation', 'bot_documentation': 'top_documentation',
    'top_package_outlines': 'bot_package_outlines',
    'bot_package_outlines': 'top_package_outlines',
    'top_courtyard': 'bot_courtyard', 'bot_courtyard': 'top_courtyard',
    'top_stop_mask': 'bot_stop_mask', 'bot_stop_mask': 'top_stop_mask',
    'top_solder_paste': 'bot_solder_paste', 'bot_solder_paste': 'top_solder_paste',
    'top_finish': 'bot_finish', 'bot_finish': 'top_finish',
    'top_glue': 'bot_glue', 'bot_glue': 'top_glue',
}

_LAYER_NAMES = {
    'top_cu': 'Top Copper', 'bot_cu': 'Bottom Copper',
    'brd_outlines': 'Board Outlines', 'brd_cutouts': 'Board Cutouts',
    'brd_plated_cutouts': 'Plated Board Cutouts',
    'top_legend': 'Top Silkscreen', 'bot_legend': 'Bottom Silkscreen',
    'top_names': 'Top Names', 'bot_names': 'Bottom Names',
    'top_values': 'Top Values', 'bot_values': 'Bottom Values',
    'top_documentation': 'Top Documentation', 'bot_documentation': 'Bottom Documentation',
    'top_package_outlines': 'Top Package Outlines',
    'bot_package_outlines': 'Bottom Package Outlines',
    'top_courtyard': 'Top Courtyard', 'bot_courtyard': 'Bottom Courtyard',
    'top_stop_mask': 'Top Solder Mask', 'bot_stop_mask': 'Bottom Solder Mask',
    'top_solder_paste': 'Top Solder Paste', 'bot_solder_paste': 'Bottom Solder Paste',
    'top_finish': 'Top Finish', 'bot_finish': 'Bottom Finish',
    'top_glue': 'Top Glue', 'bot_glue': 'Bottom Glue',
}

_TECH_ORDER = (
    'brd_outlines', 'brd_cutouts', 'brd_plated_cutouts',
    'top_stop_mask', 'bot_stop_mask', 'top_solder_paste', 'bot_solder_paste',
    'top_legend', 'bot_legend', 'top_names', 'bot_names', 'top_values', 'bot_values',
    'top_documentation', 'bot_documentation',
    'top_package_outlines', 'bot_package_outlines',
    'top_courtyard', 'bot_courtyard', 'top_finish', 'bot_finish', 'top_glue', 'bot_glue',
)


class LibrePCBParseError(ValueError):
    """Malformed data or copper geometry that cannot be represented safely."""


def _unescape(value):
    return _ESCAPE.sub(lambda match: _ESCAPES.get(match.group(1), match.group(1)), value)


def _sexpr(text):
    """Parse LibrePCB S-expression text into nested lists of strings."""
    if not isinstance(text, str):
        raise LibrePCBParseError('The LibrePCB file is not text')
    stack = [[]]
    for match in _TOKEN.finditer(text):
        token = match.group(0)
        if token == '(':
            node = []
            stack[-1].append(node)
            stack.append(node)
        elif token == ')':
            if len(stack) == 1:
                raise LibrePCBParseError('Unbalanced ")" in the LibrePCB file')
            stack.pop()
        elif match.group(1) is not None:
            stack[-1].append(_unescape(match.group(1)))
        else:
            stack[-1].append(match.group(2))
    if len(stack) != 1:
        raise LibrePCBParseError('Unbalanced "(" in the LibrePCB file')
    roots = [item for item in stack[0] if isinstance(item, list)]
    if not roots:
        raise LibrePCBParseError('The LibrePCB file is empty')
    return roots[0]


def _child(node, key):
    for item in node[1:]:
        if isinstance(item, list) and item and item[0] == key:
            return item
    return None


def _children(node, key):
    return [item for item in node[1:] if isinstance(item, list) and item and item[0] == key]


def _atom(node, key, default=None):
    child = _child(node, key)
    if child is None or len(child) < 2 or isinstance(child[1], list):
        return default
    return child[1]


def _number(value, what='number'):
    try:
        result = float(value)
    except (TypeError, ValueError) as error:
        raise LibrePCBParseError('Invalid LibrePCB %s: %r' % (what, value)) from error
    if not math.isfinite(result):
        raise LibrePCBParseError('Invalid LibrePCB %s: %r' % (what, value))
    return result


def _xy(node, what='position'):
    if node is None or len(node) < 3 or isinstance(node[1], list) or isinstance(node[2], list):
        raise LibrePCBParseError('LibrePCB %s without two coordinates' % what)
    return (_number(node[1], what), _number(node[2], what))


def _boolean(value, default=False):
    if value is None:
        return default
    return str(value).lower() == 'true'


def _map_point(point, x, y, angle, mirror):
    px, py = point
    if mirror:
        px = -px
    if angle:
        radians = math.radians(angle)
        cos_a, sin_a = math.cos(radians), math.sin(radians)
        px, py = px * cos_a - py * sin_a, px * sin_a + py * cos_a
    return (x + px, y + py)


def _map_geometry(geometry, x, y, angle, mirror):
    if mirror:
        geometry = affine_transform(geometry, [-1.0, 0.0, 0.0, 1.0, 0.0, 0.0])
    if angle:
        geometry = shapely_rotate(geometry, angle, origin=(0, 0), use_radians=False)
    if x or y:
        geometry = translate(geometry, xoff=x, yoff=y)
    return geometry


def _polygons(geometry):
    if geometry is None or geometry.is_empty:
        return []
    if geometry.geom_type == 'Polygon':
        return [geometry]
    if geometry.geom_type == 'MultiPolygon':
        return list(geometry.geoms)
    return []


class _DirSource:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self._names = None
        self._read_sizes = {}

    def names(self):
        if self._names is None:
            result, pending = [], [self.root]
            count = total = 0
            while pending:
                with os.scandir(pending.pop()) as entries:
                    for entry in entries:
                        count += 1
                        if count > MAX_ENTRIES:
                            raise LibrePCBParseError('The LibrePCB project folder has too many entries')
                        path = Path(entry.path)
                        if entry.is_symlink() or not path.resolve().is_relative_to(self.root):
                            raise LibrePCBParseError('Unsafe path in LibrePCB project: %s' % path)
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(path)
                        elif entry.is_file(follow_symlinks=False):
                            size = entry.stat().st_size
                            if size > MAX_ENTRY_BYTES:
                                raise LibrePCBParseError('An entry of the LibrePCB project folder is too large: %s' % path)
                            total += size
                            if total > MAX_TOTAL_BYTES:
                                raise LibrePCBParseError('The LibrePCB project folder is too large')
                            result.append(path.relative_to(self.root).as_posix())
            self._names = result
        return list(self._names)

    def read(self, name):
        if name.startswith('/') or '..' in name.replace('\\', '/').split('/') or ':' in name:
            raise LibrePCBParseError('Unsafe path in LibrePCB project: %s' % name)
        path = self.root / name
        if not path.resolve().is_relative_to(self.root):
            raise LibrePCBParseError('Unsafe path in LibrePCB project: %s' % name)
        if not path.is_file():
            return None
        with path.open('rb') as stream:
            data = stream.read(MAX_ENTRY_BYTES + 1)
        if len(data) > MAX_ENTRY_BYTES:
            raise LibrePCBParseError('An entry of the LibrePCB project folder is too large: %s' % name)
        self._read_sizes[name] = len(data)
        if len(self._read_sizes) > MAX_ENTRIES or sum(self._read_sizes.values()) > MAX_TOTAL_BYTES:
            raise LibrePCBParseError('The LibrePCB project folder exceeds its entry or total size limit')
        return data.decode('utf-8-sig')

    def close(self):
        pass


class _ZipSource:
    def __init__(self, filename):
        self._zip = zipfile.ZipFile(filename)
        infos = self._zip.infolist()
        if len(infos) > MAX_ENTRIES:
            self._zip.close()
            raise LibrePCBParseError('The LibrePCB project archive has too many entries')
        total = 0
        names = []
        for info in infos:
            name = info.filename
            if name.endswith('/'):
                continue
            if info.file_size > MAX_ENTRY_BYTES:
                self._zip.close()
                raise LibrePCBParseError('An entry of the LibrePCB project archive is too large: %s' % name)
            total += info.file_size
            if total > MAX_TOTAL_BYTES:
                self._zip.close()
                raise LibrePCBParseError('The LibrePCB project archive is too large')
            parts = name.replace('\\', '/').split('/')
            if name.startswith('/') or '..' in parts:
                self._zip.close()
                raise LibrePCBParseError('Unsafe path in the LibrePCB project archive: %s' % name)
            names.append(name)
        prefix = ''
        for marker in ('.librepcb-project', 'boards/boards.lp', 'project/metadata.lp'):
            candidates = [name for name in names if name == marker or name.endswith('/' + marker)]
            if candidates:
                if len(candidates) != 1:
                    self._zip.close()
                    raise LibrePCBParseError('LibrePCB archive contains multiple project roots; export one .lppz')
                prefix = candidates[0][:-len(marker)].rstrip('/')
                break
        self._prefix = prefix + '/' if prefix else ''
        # A ZIP has no extracted directory. Path substitutions use its logical
        # project location beside the archive, including any wrapper directory.
        self.root = Path(filename).resolve().parent / prefix
        self._names = sorted({name[len(self._prefix):] for name in names
                              if name.startswith(self._prefix)})

    def names(self):
        return list(self._names)

    def read(self, name):
        parts = name.split('/')
        if name.startswith('/') or '..' in parts:
            raise LibrePCBParseError('Unsafe path in the LibrePCB project archive: %s' % name)
        try:
            data = self._zip.read(self._prefix + name)
        except KeyError:
            return None
        return data.decode('utf-8-sig')

    def close(self):
        self._zip.close()


class _Library:
    def __init__(self, source):
        self.source = source
        self._devices = {}
        self._packages = {}
        self.circuit = []
        text = source.read('circuit/circuit.lp')
        self.components = {}
        if text is not None:
            root = _sexpr(text)
            if root[0] != 'librepcb_circuit':
                raise LibrePCBParseError('Invalid LibrePCB circuit/circuit.lp')
            self.components = {node[1]: node for node in _children(root, 'component')}
            self.circuit = root

    def device(self, uuid_value):
        if uuid_value is None:
            return None
        if uuid_value in self._devices:
            return self._devices[uuid_value]
        text = self.source.read('library/dev/%s/device.lp' % uuid_value)
        device = None
        if text is not None:
            root = _sexpr(text)
            package = _atom(root, 'package')
            if package is not None:
                device = {'uuid': uuid_value, 'package': package, 'source': root,
                          'signals': {node[1]: _atom(node, 'signal') for node in _children(root, 'pad')}}
        self._devices[uuid_value] = device
        return device

    def package(self, uuid_value):
        if uuid_value is None:
            return None
        if uuid_value in self._packages:
            return self._packages[uuid_value]
        text = self.source.read('library/pkg/%s/package.lp' % uuid_value)
        package = None
        if text is not None:
            root = _sexpr(text)
            footprints = {}
            for node in _children(root, 'footprint'):
                if len(node) < 2 or isinstance(node[1], list):
                    continue
                footprints[node[1]] = {
                    'source': node,
                    'pads': _children(node, 'pad'),
                    'polygons': _children(node, 'polygon'),
                    'circles': _children(node, 'circle'),
                    'holes': _children(node, 'hole'),
                    'stroke_texts': _children(node, 'stroke_text'),
                    'zones': _children(node, 'zone'),
                }
            package = {'uuid': uuid_value, 'footprints': footprints, 'source': root}
        self._packages[uuid_value] = package
        return package


def _find_project_root(start):
    start = Path(start).resolve()
    for current in (start, *start.parents):
        if _is_project_root(current) and (start == current or start.parent == current / 'boards'):
            return current
    return None


def _is_project_root(path):
    return ((path / '.librepcb-project').is_file() and
            (path / 'boards' / 'boards.lp').is_file() and
            (path / 'project' / 'metadata.lp').is_file())


def librepcb_source(filename):
    """Recognize native folders (or one wrapper level) without walking dropped directory trees."""
    path = Path(filename)
    try:
        if path.is_dir():
            if _is_project_root(path):
                return True
            candidates = 0
            with os.scandir(path) as entries:
                for count, entry in enumerate(entries, 1):
                    if count > MAX_ENTRIES:
                        return False
                    if not entry.name.startswith('.') and entry.is_dir(follow_symlinks=False):
                        candidates += int(_is_project_root(Path(entry.path)))
                        if candidates > 1:
                            return False
            return candidates == 1
        if path.suffix.lower() != '.lp':
            return False
        with path.open('r', encoding='utf-8-sig') as stream:
            header = stream.read(8192)
        return re.match(r'\s*(?:(?:;|#|//)[^\n]*\n\s*)*\(librepcb_board(?:\s|\))', header) is not None
    except (OSError, UnicodeError):
        return False


class LibrePCBParser:
    source_kind = 'librepcb'

    def __init__(self, app=None, circle_steps=None):
        # circle_steps: a fixed number of segments for every circle; None: the Gerber "Circle Steps" preference
        if circle_steps is not None and (not isinstance(circle_steps, int) or circle_steps < 16):
            raise ValueError('circle_steps must be an integer of at least 16')
        self.app = app
        self._options = getattr(app, 'options', None)
        self.circle_steps = circle_steps
        self._reset()

    def _reset(self):
        self._primitives = BoardPrimitives(self._options)
        self.layers = {}
        self.drill_groups = {}
        self.default_layers = []
        self.default_drill_groups = None
        self.warnings = []
        self.board_outline = Polygon()
        self.pcbs = []
        self.default_pcb = None
        self.pcb = None
        self.name = ''
        self.version = ''
        self.format_version = ''
        self.copper_layers = []
        self._lib = None
        self._solids = {}
        self._follows = {}
        self._copper_items = {}
        self._npth_items = []
        self._drill = {}
        self._pads = []
        self._pad_index = {}
        self._planes = []
        self._plane_fills = []
        self._outline_polygons = []
        self._cutout_polygons = []
        self._outline_lines = []
        self.zones = []
        self.metadata = {}
        self._text_attributes = {}
        self._board_attributes = {}
        self._input_path = None
        self._warned = set()
        self._rules = {}
        self._font = None

    # ------------------------------------------------------------------ input
    def parse_file(self, filename, pcb=None):
        self._reset()
        path = Path(str(filename))
        self._input_path = path.resolve()
        try:
            if not path.exists():
                raise LibrePCBParseError('Cannot read LibrePCB file: no such file: %s' % filename)
            if path.is_dir():
                if not (path / '.librepcb-project').is_file():
                    candidates = [name for name in _DirSource(path).names()
                                  if name.endswith('/.librepcb-project')
                                  and not any(part.startswith('.') for part in name.split('/')[:-1])]
                    if len(candidates) != 1:
                        raise LibrePCBParseError(
                            'LibrePCB folder has no unique project root (missing or multiple projects); '
                            'select the root .lpp file or a complete .lppz')
                    path = (path / candidates[0]).parent
                self._parse_project(_DirSource(path), pcb)
            elif zipfile.is_zipfile(path):
                source = _ZipSource(path)
                try:
                    self._parse_project(source, pcb)
                finally:
                    source.close()
            elif path.suffix.lower() == '.lpp':
                self._parse_project(_DirSource(path.parent), pcb)
            else:
                root = _sexpr(_DirSource(path.parent).read(path.name))
                if root and root[0] == 'librepcb_board':
                    self._parse_board_file(path, root)
                elif root and str(root[0]).startswith('librepcb_project'):
                    self._parse_project(_DirSource(path.parent), pcb)
                else:
                    raise LibrePCBParseError('Not a LibrePCB board or project file: %s' % filename)
        except LibrePCBParseError:
            self._reset()
            raise
        except (OSError, UnicodeError, zipfile.BadZipFile) as error:
            self._reset()
            raise LibrePCBParseError('Cannot read LibrePCB file: %s' % error) from error
        return self

    def _parse_board_file(self, path, root):
        project_root = _find_project_root(path.parent)
        source = _DirSource(project_root if project_root is not None else path.parent)
        self._lib = _Library(source)
        self.version = self._project_version(source)
        self._read_format(source)
        name = _atom(root, 'name', path.stem) or path.stem
        self.pcbs = [name]
        self.default_pcb = name
        self.pcb = name
        self.name = name
        self._board_attributes = {'BOARD_INDEX': '0', 'BOARD_DIRNAME': path.parent.name}
        self._build_board(root)

    def _parse_project(self, source, pcb):
        self._lib = _Library(source)
        self.version = self._project_version(source)
        self._read_format(source)
        boards = self._discover_boards(source)
        if not boards:
            raise LibrePCBParseError('The LibrePCB project has no board')
        labels = []
        seen = {}
        for board in boards:
            label = board['name'] or 'Board'
            seen[label] = seen.get(label, 0) + 1
            labels.append(label if seen[label] == 1 else '%s (%d)' % (label, seen[label]))
        self.pcbs = labels
        self.default_pcb = labels[0]
        if pcb is None and len(boards) > 1:
            return
        if pcb is None:
            chosen = 0
        else:
            wanted = str(pcb).casefold()
            chosen = None
            for index, board in enumerate(boards):
                if labels[index].casefold() == wanted or board['name'].casefold() == wanted or \
                        board['uuid'].casefold() == wanted or board['path'].split('/')[-2].casefold() == wanted:
                    chosen = index
                    break
            if chosen is None:
                raise LibrePCBParseError('The LibrePCB project has no board named %r' % str(pcb)[:60])
        board = boards[chosen]
        self.pcb = labels[chosen]
        self.name = board['name']
        self._board_attributes = {'BOARD_INDEX': str(chosen),
                                  'BOARD_DIRNAME': board['path'].split('/')[-2]}
        self._build_board(board['root'])

    def _project_version(self, source):
        text = source.read('project/metadata.lp')
        if not text:
            return ''
        try:
            return str(_atom(_sexpr(text), 'version', '') or '')
        except LibrePCBParseError:
            return ''

    def _read_format(self, source):
        self.format_version = (source.read('.librepcb-project') or '').strip()
        if self.format_version and self.format_version not in ('0.1', '1', '2'):
            raise LibrePCBParseError('Unsupported LibrePCB native project format %r' % self.format_version)

    def _discover_boards(self, source):
        board_files = self._boards_order(source)
        boards = []
        for name in board_files:
            text = source.read(name)
            if text is None:
                raise LibrePCBParseError('Missing LibrePCB indexed board %s; supply its complete .lpp project or .lppz'
                                         % name)
            try:
                root = _sexpr(text)
            except LibrePCBParseError as error:
                raise LibrePCBParseError('Invalid LibrePCB indexed board %s: %s' % (name, error)) from error
            if not root or root[0] != 'librepcb_board':
                raise LibrePCBParseError('Invalid LibrePCB indexed board %s' % name)
            board_uuid = root[1] if len(root) > 1 and not isinstance(root[1], list) else name
            name_value = _atom(root, 'name', '') or ''
            boards.append({'uuid': str(board_uuid), 'name': str(name_value),
                           'path': name, 'root': root})
        return boards

    def _boards_order(self, source):
        text = source.read('boards/boards.lp')
        if text is None:
            raise LibrePCBParseError('Missing LibrePCB boards/boards.lp; select the root .lpp with its '
                                     'neighbouring project files, or a complete .lppz')
        root = _sexpr(text)
        if root[0] != 'librepcb_boards':
            raise LibrePCBParseError('Invalid LibrePCB boards/boards.lp')
        order = []
        for node in _children(root, 'board'):
            if len(node) != 2 or isinstance(node[1], list) or not node[1]:
                raise LibrePCBParseError('Invalid board path in LibrePCB boards/boards.lp')
            if node[1] in order:
                raise LibrePCBParseError('Duplicate board path in LibrePCB boards/boards.lp: %s' % node[1])
            order.append(node[1])
        return order

    # ---------------------------------------------------------------- circles
    def _steps(self, radius):
        if self.circle_steps is not None:
            return self.circle_steps
        return gerber_circle_steps(self._options, radius)

    def _segs(self, radius):
        return circle_quad_segs(self._steps(radius))

    def _arc_points(self, p1, p2, angle):
        if abs(angle) < 1e-9 or p1 == p2:
            return [p1, p2]
        theta = math.radians(angle)
        dx, dy = p2[0] - p1[0], p2[1] - p1[1]
        chord = math.hypot(dx, dy)
        sine = math.sin(theta / 2.0)
        if chord < 1e-12 or abs(sine) < 1e-12:
            return [p1, p2]
        radius = chord / (2.0 * abs(sine))
        mx, my = (p1[0] + p2[0]) / 2.0, (p1[1] + p2[1]) / 2.0
        ux, uy = -dy / chord, dx / chord
        offset = radius * math.cos(theta / 2.0)
        candidates = ((mx + ux * offset, my + uy * offset),
                      (mx - ux * offset, my - uy * offset))

        def sweep(centre):
            a1 = math.atan2(p1[1] - centre[1], p1[0] - centre[0])
            a2 = math.atan2(p2[1] - centre[1], p2[0] - centre[0])
            delta = a2 - a1
            delta += 2.0 * math.pi * round((theta - delta) / (2.0 * math.pi))
            return delta

        centre = min(candidates, key=lambda candidate: abs(sweep(candidate) - theta))
        start = math.atan2(p1[1] - centre[1], p1[0] - centre[0])
        steps = max(1, int(round(self._steps(radius) * abs(angle) / 360.0)))
        points = [p1]
        for index in range(1, steps):
            value = start + theta * index / steps
            points.append((centre[0] + radius * math.cos(value),
                           centre[1] + radius * math.sin(value)))
        points.append(p2)
        return points

    def _path_points(self, node):
        return self._vertex_points(_children(node, 'vertex'))

    def _vertex_points(self, vertices):
        points = []
        previous = None
        previous_angle = 0.0
        for vertex in vertices:
            position = _child(vertex, 'position')
            if position is None:
                raise LibrePCBParseError('LibrePCB vertex without a position')
            point = _xy(position)
            angle_node = _child(vertex, 'angle')
            angle = _number(angle_node[1], 'angle') if angle_node is not None else 0.0
            if previous is None:
                points.append(point)
            elif abs(previous_angle) > 1e-9:
                points.extend(self._arc_points(previous, point, previous_angle)[1:])
            else:
                points.append(point)
            previous, previous_angle = point, angle
        return points

    # ------------------------------------------------------------------ rules
    def _read_rules(self, root):
        rules = _child(root, 'design_rules')

        def bounded(name, defaults):
            result = dict(defaults)
            node = _child(rules, name) if rules is not None else None
            if node is not None:
                for key in ('ratio', 'min', 'max'):
                    value = _atom(node, key)
                    if value is not None:
                        result[key] = _number(value, '%s %s' % (name, key))
            return result

        annular = _child(rules, 'pad_annular_ring') if rules is not None else None
        drill = _atom(rules, 'default_via_drill_diameter', '0.3') if rules is not None else '0.3'
        self._rules = {
            'stopmask': bounded('stopmask_clearance', {'ratio': 0.01, 'min': 0.1, 'max': 0.1}),
            'solderpaste': bounded('solderpaste_clearance', {'ratio': 0.1, 'min': 0.0, 'max': 1.0}),
            'via_ring': bounded('via_annular_ring', {'ratio': 0.25, 'min': 0.2, 'max': 2.0}),
            'pad_ring': {'ratio': 0.25, 'min': 0.25, 'max': 2.0},
            'pad_outer_full': True,
            'pad_inner_full': False,
            'default_via_drill': _number(drill, 'via drill'),
        }
        if annular is not None:
            for key in ('ratio', 'min', 'max'):
                value = _atom(annular, key)
                if value is not None:
                    self._rules['pad_ring'][key] = _number(value, 'pad annular ring %s' % key)
            self._rules['pad_outer_full'] = str(_atom(annular, 'outer', 'full')).lower() == 'full'
            self._rules['pad_inner_full'] = str(_atom(annular, 'inner', 'auto')).lower() == 'full'

    def _bounded(self, rule, size):
        value = rule['ratio'] * size
        low, high = sorted((rule['min'], rule['max']))
        return max(low, min(high, value))

    # ---------------------------------------------------------------- boards
    def _build_board(self, root):
        self._board_root = root
        board_attributes = dict(self._board_attributes)
        # Preserve native settings, approvals, assembly/3D data and resource
        # references without turning non-manufacturing content into copper.
        self.metadata['board'] = root
        self.metadata['devices'] = {}
        text = self._lib.source.read('project/metadata.lp')
        project = _sexpr(text) if text else []
        self.metadata['project'] = project
        self.metadata['circuit'] = self._lib.circuit
        self.metadata['resources'] = [name for name in self._lib.source.names()
                                      if name.startswith('resources/') or name.endswith('.step')]
        filenames = [name for name in self._lib.source.names()
                     if '/' not in name and name.endswith('.lpp')]
        filename = filenames[0] if len(filenames) == 1 else ''
        if self._input_path is not None and self._input_path.suffix.lower() == '.lpp':
            filename = self._input_path.name
        directory = getattr(self._lib.source, 'root', None)
        if directory is not None:
            directory = Path(directory).resolve()
        filepath = str(Path(directory) / filename) if directory is not None and filename else ''
        now = datetime.now().astimezone()
        created = _atom(project, 'created', '')
        settings_text = self._lib.source.read('project/settings.lp')
        settings = _sexpr(settings_text) if settings_text else []
        self.metadata['settings'] = settings
        schematics_text = self._lib.source.read('schematics/schematics.lp')
        schematics = _sexpr(schematics_text) if schematics_text else []
        self._board_attributes.update({
            'BOARD': _atom(root, 'name', ''), 'PROJECT': _atom(project, 'name', ''),
            'AUTHOR': _atom(project, 'author', ''), 'VERSION': _atom(project, 'version', ''),
            'PROJECT_FILENAME': filename, 'PROJECT_BASENAME': Path(filename).stem,
            'PROJECT_DIRPATH': str(directory) if directory is not None else '',
            'PROJECT_FILEPATH': filepath, 'CREATED_DATE': created[:10],
            'CREATED_TIME': created[11:19], 'DATE': now.date().isoformat(),
            'TIME': now.time().isoformat(timespec='seconds'),
            'PAGES': str(len(_children(schematics, 'schematic'))),
            'PAGE_X_OF_Y': 'Page {{PAGE}} of {{PAGES}}',
        })
        self._board_attributes.update(self._attributes(project))
        # A board's built-ins shadow project attributes, even when an attribute
        # has the same key as one of those built-ins.
        self._board_attributes.update(board_attributes)
        self._board_attributes['BOARD'] = _atom(root, 'name', '')
        self._text_attributes = self._board_attributes
        layers_node = _child(root, 'layers')
        inner = _number(_atom(layers_node or [], 'inner', '0'), 'inner layer count')
        if not inner.is_integer():
            raise LibrePCBParseError('Invalid LibrePCB inner layer count %r: it must be a whole number'
                                     % inner)
        inner = int(inner)
        if inner < 0 or inner > 62:
            raise LibrePCBParseError('Unsupported LibrePCB inner layer count %d: the native range is 0 to 62'
                                     % inner)
        self.copper_layers = ['top_cu'] + ['in%d_cu' % index for index in range(1, inner + 1)] + ['bot_cu']
        self._read_rules(root)
        self._process_devices(root)
        self._process_netsegments(root)
        self._emit_pads()
        self._process_board_shapes(root)
        self._compute_outline()
        self._fill_planes()
        self._finish()

    def _map_layer(self, layer, mirror):
        return _MIRRORED_LAYERS.get(layer, layer) if mirror else layer

    @staticmethod
    def _attributes(node):
        # Attribute::getValueTr(true) prints the stored number verbatim followed
        # by the unit symbol, with no locale-dependent reformatting or space.
        types = {'resistance': ('ohm', 'Ω', ('micro', 'milli', '', 'kilo', 'mega')),
                 'capacitance': ('farad', 'F', ('pico', 'nano', 'micro', 'milli', '')),
                 'inductance': ('henry', 'H', ('nano', 'micro', 'milli', '')),
                 'voltage': ('volt', 'V', ('nano', 'micro', 'milli', '', 'kilo', 'mega')),
                 'current': ('ampere', 'A', ('pico', 'nano', 'micro', 'milli', '', 'kilo', 'mega')),
                 'power': ('watt', 'W', ('nano', 'micro', 'milli', '', 'kilo', 'mega', 'giga')),
                 'frequency': ('hertz', 'Hz', ('micro', 'milli', '', 'kilo', 'mega', 'giga'))}
        prefixes = {'pico': 'p', 'nano': 'n', 'micro': 'μ', 'milli': 'm',
                    '': '', 'kilo': 'k', 'mega': 'M', 'giga': 'G'}
        result = {}
        for item in _children(node, 'attribute'):
            value = _atom(item, 'value', '')
            kind, unit = _atom(item, 'type', 'string'), _atom(item, 'unit', 'none')
            if kind == 'string':
                if unit not in ('none', ''):
                    raise LibrePCBParseError('Invalid LibrePCB string attribute unit %r' % unit)
            elif kind in types:
                base, symbol, allowed = types[kind]
                units = {prefix + base: prefixes[prefix] + symbol for prefix in allowed}
                if unit not in units:
                    raise LibrePCBParseError('Invalid LibrePCB %s attribute unit %r' % (kind, unit))
                if value:
                    _number(value, 'attribute value')
                    value += units[unit]
            else:
                raise LibrePCBParseError('Invalid LibrePCB attribute type %r' % kind)
            result[item[1]] = value
        return result

    def _substitute_text(self, value):
        # LibrePCB AttributeSubstitutor: ordered fallbacks, quoted literals,
        # recursive values and cycle suppression. Surrounding whitespace stays.
        position, seen = 0, set()
        while True:
            match = re.search(r'\{\{(.*?)\}\}', value[position:])
            if match is None:
                return value
            start, end = position + match.start(), position + match.end()
            keys = match.group(1).split(' or ')
            if value.startswith("{{ '}}' }}", start):
                keys, end = ["'}}'"], start + 10
            replacement, literal = None, False
            for key in keys:
                key = key.strip()
                if key.startswith("'") and key.endswith("'"):
                    replacement, literal = key[1:-1], True
                    break
                if key not in seen and self._text_attributes.get(key):
                    replacement = self._text_attributes[key]
                    seen.add(key)
                    break
            if replacement is None:
                replacement = ''
            value = value[:start] + replacement + value[end:]
            position = start + len(replacement) if literal else start

    def _library_name(self, node):
        names = _children(node, 'name')
        locales = _child(self.metadata.get('settings', []), 'library_locale_order') or []
        for locale in _children(locales, 'locale'):
            for name in names:
                if _atom(name, 'locale', '') == locale[1]:
                    return name[2] if isinstance(name[1], list) else name[1]
        return next((name[1] for name in names if _child(name, 'locale') is None), '')

    def _check_stroke_text(self, node, transform=None):
        layer = _atom(node, 'layer')
        if layer is None:
            raise LibrePCBParseError('LibrePCB text without a layer')
        mapped = self._map_layer(layer, transform[3]) if transform is not None else layer
        if re.fullmatch(r'(?:top|bot|in\d+)_cu', mapped) and mapped not in self.copper_layers:
            raise LibrePCBParseError('LibrePCB copper text uses layer %s outside the board stack' % mapped)
        try:
            value = _atom(node, 'value')
            if value is None:
                raise ValueError('missing text value')
            value = self._substitute_text(value)
            if self._font is None:
                filename = _atom(self._board_root, 'default_font', 'newstroke.bene')
                text = self._lib.source.read('resources/fontobene/' + filename)
                if text is None:
                    raise ValueError('missing embedded font resources/fontobene/%s' % filename)
                self._font = StrokeFont(text)
            height = _number(_atom(node, 'height'), 'text height')
            width = _number(_atom(node, 'stroke_width'), 'text stroke width')
            if height <= 0 or width < 0:
                raise ValueError('non-positive text height or negative stroke width')
            position = _xy(_child(node, 'position'))
            rotation = _number(_atom(node, 'rotation', '0'), 'text rotation')
            global_rotation = (transform[2] + (-rotation if transform[3] else rotation)
                               if transform is not None else rotation)
            align = _child(node, 'align')
            if align is None or len(align) != 3:
                raise ValueError('missing text alignment')
            paths = self._font.stroke(
                value, height, width, _atom(node, 'letter_spacing', 'auto'),
                _atom(node, 'line_spacing', 'auto'), align[1:],
                _boolean(_atom(node, 'auto_rotate')) and 90 < global_rotation % 360 <= 270,
                self._arc_points)
            mirror = _boolean(_atom(node, 'mirror'))
            for points in paths:
                follow = LineString(points) if len(points) > 1 else Point(points[0])
                follow = _map_geometry(follow, *position, rotation, mirror)
                if transform is not None:
                    follow = _map_geometry(follow, *transform)
                # Zero-width strokes are legal native data. Preserve their path
                # with the native plane builder's minimum 1nm geometric stroke.
                effective = max(width, 0.000001)
                if mapped in _OUTLINE_LAYERS or mapped in _CUTOUT_LAYERS:
                    effective = max(effective, 0.001)
                geometry = follow.buffer(effective / 2, cap_style='round', join_style='round',
                                         quad_segs=self._segs(effective / 2))
                if mapped in self.copper_layers:
                    self._add_copper(mapped, geometry, None, 'text', follow=follow)
                else:
                    self._add(mapped, geometry, follow)
                self._primitives.stroke(mapped, geometry, follow, effective)
        except ValueError as error:
            raise LibrePCBParseError('LibrePCB text on %s cannot be rendered: %s' % (mapped, error)) from error

    def _process_devices(self, root):
        for node in _children(root, 'device'):
            device_uuid = node[1] if len(node) > 1 and not isinstance(node[1], list) else ''
            lib_device = _atom(node, 'lib_device')
            lib_footprint = _atom(node, 'lib_footprint')
            position = _child(node, 'position')
            x, y = _xy(position) if position is not None else (0.0, 0.0)
            rotation = _number(_atom(node, 'rotation', '0'), 'device rotation')
            mirror = _boolean(_atom(node, 'flip', _atom(node, 'mirror', 'false')))
            transform = (x, y, rotation, mirror)
            device = self._lib.device(lib_device) if self._lib is not None else None
            if device is None:
                raise LibrePCBParseError(
                    'LibrePCB board references unavailable library device data (%s). '
                    'The board cannot be imported faithfully without its project library; '
                    'supply the complete .lpp project folder or an exported .lppz.'
                    % ('library/dev/%s/device.lp' % lib_device if lib_device else device_uuid or '(unknown)'))
            package = self._lib.package(device['package']) if self._lib is not None else None
            if package is None:
                raise LibrePCBParseError(
                    'LibrePCB board references unavailable library package data (%s). '
                    'Supply the complete .lpp project folder or an exported .lppz.'
                    % ('library/pkg/%s/package.lp' % device['package']))
            footprint = package['footprints'].get(lib_footprint)
            if footprint is None:
                raise LibrePCBParseError(
                    'LibrePCB board references footprint %s that is not available in library device %s. '
                    'Supply the complete .lpp project folder or an exported .lppz.'
                    % (lib_footprint or '(unknown)', lib_device or device_uuid or '(unknown)'))
            self.metadata['devices'][device_uuid] = {
                'board': node, 'device': device['source'], 'package': package['source']}
            component = self._lib.components.get(device_uuid, [])
            attributes = dict(self._board_attributes)
            attributes.update({'NAME': _atom(component, 'name', ''),
                               'VALUE': _atom(component, 'value', '')})
            if _atom(component, 'lib_component'):
                filename = 'library/cmp/%s/component.lp' % _atom(component, 'lib_component')
                text = self._lib.source.read(filename)
                if text is None:
                    raise LibrePCBParseError('Missing LibrePCB library component %s' % filename)
                attributes['COMPONENT'] = self._library_name(_sexpr(text))
            attributes.update(self._attributes(component))
            attributes.update({'DEVICE': self._library_name(device['source']),
                               'PACKAGE': self._library_name(package['source']),
                               'FOOTPRINT': self._library_name(footprint['source'])})
            attributes.update(self._attributes(node))
            # Board lettering uses the first part of the matching assembly
            # option, without filtering by assembly variant (BI_Device::getParts).
            for option in _children(component, 'device'):
                if option[1] == lib_device:
                    parts = _children(option, 'part')
                    if parts:
                        part = parts[0]
                        attributes.update({'MPN': part[1],
                                           'MANUFACTURER': _atom(part, 'manufacturer', '')})
                        attributes.update(self._attributes(part))
                    else:
                        attributes.update({'MPN': '', 'MANUFACTURER': ''})
                        attributes.update(self._attributes(option))
                    break
            self._text_attributes = attributes
            for text_node in _children(node, 'stroke_text'):
                # Board device texts already contain absolute board coordinates/layers.
                self._check_stroke_text(text_node)
            for zone in footprint['zones']:
                self._zone_item(zone, transform)
            for pad_node in footprint['pads']:
                pad = self._parse_pad(pad_node)
                pad['device'] = device_uuid
                pad['centre'] = _map_point(pad['position'], x, y, rotation, mirror)
                pad['angle'] = rotation - pad['rotation'] if mirror else rotation + pad['rotation']
                pad['flip'] = mirror
                if mirror:
                    pad['side'] = 'bottom' if pad['side'] == 'top' else 'top'
                pad['net'] = None
                package_pad = _atom(pad_node, 'package_pad', pad['uuid'])
                signal = device['signals'].get(package_pad)
                if signal not in (None, 'none'):
                    component = self._lib.components.get(device_uuid)
                    if component is None:
                        raise LibrePCBParseError('Missing LibrePCB circuit/circuit.lp component %s; '
                                                 'supply the complete .lpp project or .lppz' % device_uuid)
                    signals = {item[1]: _atom(item, 'net') for item in _children(component, 'signal')}
                    if signal not in signals:
                        raise LibrePCBParseError('Missing LibrePCB circuit signal %s for pad %s'
                                                 % (signal, pad['uuid']))
                    pad['net'] = signals[signal] if signals[signal] != 'none' else None
                self._pads.append(pad)
                self._pad_index[(device_uuid, pad['uuid'])] = pad
            for polygon_node in footprint['polygons']:
                self._polygon_item(polygon_node, transform)
            for circle_node in footprint['circles']:
                self._circle_item(circle_node, transform)
            for hole_node in footprint['holes']:
                self._hole_item(hole_node, transform)
            for text_node in footprint['stroke_texts']:
                if not any(item[1] == text_node[1] for item in _children(node, 'stroke_text')):
                    self._check_stroke_text(text_node, transform)
            self._text_attributes = self._board_attributes

    def _parse_pad(self, node):
        position = _child(node, 'position')
        size = _child(node, 'size')
        if position is None or size is None or len(size) < 3:
            raise LibrePCBParseError('LibrePCB pad without a position or size')
        return {
            'uuid': node[1] if len(node) > 1 and not isinstance(node[1], list) else '',
            'side': str(_atom(node, 'side', 'top')).lower(),
            'shape': str(_atom(node, 'shape', 'roundrect')).lower(),
            'position': _xy(position),
            'rotation': _number(_atom(node, 'rotation', '0'), 'pad rotation'),
            'width': _number(size[1], 'pad width'),
            'height': _number(size[2], 'pad height'),
            'radius': _number(_atom(node, 'radius', '0'), 'pad radius'),
            'function': str(_atom(node, 'function', 'unspecified')).lower(),
            'stop_mask': _atom(node, 'stop_mask', 'auto'),
            'solder_paste': _atom(node, 'solder_paste', 'auto'),
            'clearance': _number(_atom(node, 'clearance', '0'), 'pad copper clearance'),
            'holes': [self._parse_hole(item) for item in _children(node, 'hole')],
            'vertices': _children(node, 'vertex'),
        }

    @staticmethod
    def _parse_hole(node):
        diameter = _number(_atom(node, 'diameter', '0'), 'hole diameter')
        return {
            'uuid': node[1] if len(node) > 1 and not isinstance(node[1], list) else '',
            'diameter': diameter,
            'vertices': _children(node, 'vertex'),
        }

    def _process_netsegments(self, root):
        for segment in _children(root, 'netsegment'):
            net = _atom(segment, 'net')
            anchors = {}
            vias = []
            for pad_node in _children(segment, 'pad'):
                pad = self._parse_pad(pad_node)
                pad['device'] = None
                pad['centre'] = pad['position']
                pad['angle'] = pad['rotation']
                pad['flip'] = False
                pad['net'] = net
                self._pads.append(pad)
                anchors[('pad', pad['uuid'])] = pad['centre']
            for via in _children(segment, 'via'):
                position = _child(via, 'position')
                if position is None:
                    raise LibrePCBParseError('LibrePCB via without a position')
                point = _xy(position)
                uuid_value = via[1] if len(via) > 1 and not isinstance(via[1], list) else ''
                anchors[('via', uuid_value)] = point
                vias.append((via, point, uuid_value))
            for junction in _children(segment, 'junction'):
                position = _child(junction, 'position')
                if position is None:
                    raise LibrePCBParseError('LibrePCB junction without a position')
                uuid_value = junction[1] if len(junction) > 1 and not isinstance(junction[1], list) else ''
                anchors[('junction', uuid_value)] = _xy(position)
            for trace in _children(segment, 'trace'):
                layer = _atom(trace, 'layer')
                if layer not in self.copper_layers:
                    raise LibrePCBParseError('Trace uses copper layer %r that is not in the board stack' % layer)
                start = self._anchor(trace, 'from', anchors, net)
                end = self._anchor(trace, 'to', anchors, net)
                width = _number(_atom(trace, 'width', '0'), 'trace width')
                if start is None or end is None:
                    trace_uuid = trace[1] if len(trace) > 1 and not isinstance(trace[1], list) else '(unknown)'
                    missing = 'from' if start is None else 'to'
                    raise LibrePCBParseError(
                        'LibrePCB trace %s has an unresolved %s anchor; the board cannot be '
                        'imported faithfully without that junction, via or pad' % (trace_uuid, missing))
                if width <= 0:
                    raise LibrePCBParseError('Trace with a non-positive width')
                if start == end:
                    geometry = Point(start).buffer(width / 2.0, quad_segs=self._segs(width / 2.0))
                    follow = Point(start)
                else:
                    follow = LineString([start, end])
                    geometry = follow.buffer(width / 2.0, cap_style='round', join_style='round',
                                             quad_segs=self._segs(width / 2.0))
                self._add_copper(layer, geometry, net, 'trace', follow=follow)
                self._primitives.stroke(layer, geometry, follow, width)
            for via, position, uuid_value in vias:
                self._add_via(via, position, uuid_value, net)

    def _anchor(self, trace, key, anchors, net):
        anchor = _child(trace, key)
        if anchor is None or len(anchor) < 2 or not isinstance(anchor[1], list):
            return None
        target = anchor[1]
        kind = target[0] if target else ''
        uuid_value = target[1] if len(target) > 1 and not isinstance(target[1], list) else ''
        if kind in ('junction', 'via'):
            return anchors.get((kind, uuid_value))
        if kind == 'pad':
            return anchors.get(('pad', uuid_value))
        if kind == 'device':
            pad = anchor[2] if len(anchor) > 2 and isinstance(anchor[2], list) else None
            pad_uuid = pad[1] if pad is not None and len(pad) > 1 and not isinstance(pad[1], list) else ''
            record = self._pad_index.get((uuid_value, pad_uuid))
            if record is not None:
                if record['net'] is not None and record['net'] != net:
                    raise LibrePCBParseError('LibrePCB trace net conflicts with circuit net of pad %s' % pad_uuid)
                if record['net'] is None:
                    record['net'] = net
                return record['centre']
            return None
        return None

    def _add_via(self, via, position, uuid_value, net):
        start = str(_atom(via, 'from', 'top_cu'))
        end = str(_atom(via, 'to', 'bot_cu'))
        if start not in self.copper_layers or end not in self.copper_layers:
            raise LibrePCBParseError('Via %s uses a copper layer that is not in the board stack' % uuid_value)
        first, last = self.copper_layers.index(start), self.copper_layers.index(end)
        if first >= last:
            raise LibrePCBParseError('Via %s has an invalid copper span' % uuid_value)
        drill_value = _atom(via, 'drill', 'auto')
        drill = self._rules['default_via_drill'] if str(drill_value) == 'auto' else \
            _number(drill_value, 'via drill')
        size_value = _atom(via, 'size', 'auto')
        if str(size_value) == 'auto':
            size = drill + 2.0 * self._bounded(self._rules['via_ring'], drill)
        else:
            size = _number(size_value, 'via size')
        if drill <= 0 or size <= 0:
            raise LibrePCBParseError('Via %s has a non-positive drill or size' % uuid_value)
        if size < drill:
            raise LibrePCBParseError('Via %s is smaller than its drill' % uuid_value)
        centre = Point(position)
        geometry = centre.buffer(size / 2.0, quad_segs=self._segs(size / 2.0))
        for layer in self.copper_layers[first:last + 1]:
            self._add_copper(layer, geometry, net, 'via', centre=position, size=size)
            self._primitives.flash(layer, geometry, centre, 'circle', size, size)
        group = 'PTH' if (start == 'top_cu' and end == 'bot_cu') else 'PTH_%s-%s' % (start, end)
        self._record_drill(group, position, drill)
        exposure = str(_atom(via, 'exposure', 'off'))
        mask_size = size
        if exposure in ('auto', 'on', 'true'):
            exposed, offset = True, self._bounded(self._rules['stopmask'], size)
        elif exposure in ('off', 'false'):
            limit = _number(_atom(_child(self._board_root, 'design_rules') or [],
                                  'stopmask_max_via_drill_diameter', '0.5'), 'via mask drill limit')
            exposed = drill > limit
            mask_size = drill
            offset = self._bounded(self._rules['stopmask'], drill)
        else:
            exposed, offset = True, _number(exposure, 'via exposure offset')
        if exposed and mask_size / 2 + offset > 0:
            for layer, active in (('top_stop_mask', start == 'top_cu'), ('bot_stop_mask', end == 'bot_cu')):
                if active:
                    self._add(layer, Point(position).buffer(mask_size / 2.0 + offset,
                                                           quad_segs=self._segs(mask_size / 2.0 + offset)),
                              Point(position))

    # ------------------------------------------------------------------ pads
    def _pad_local_geometry(self, pad):
        width, height = pad['width'], pad['height']
        shape = pad['shape']
        if shape == 'custom':
            points = self._custom_points(pad)
            if len(points) < 3:
                raise LibrePCBParseError('LibrePCB custom pad %s has fewer than three vertices'
                                         % (pad.get('uuid') or '(unknown)'))
            if points[0] != points[-1]:
                points.append(points[0])
            geometry = Polygon(points)
            if not geometry.is_valid:
                geometry = geometry.buffer(0)
            if geometry.is_empty or geometry.area <= 0:
                raise LibrePCBParseError('LibrePCB custom pad %s has invalid geometry'
                                         % (pad.get('uuid') or '(unknown)'))
            return geometry
        if width <= 0 or height <= 0:
            raise LibrePCBParseError('LibrePCB pad %s has a non-positive size'
                                     % (pad.get('uuid') or '(unknown)'))
        radius = self._corner_radius(pad)
        if shape in ('rect', 'rectangle'):
            return box(-width / 2.0, -height / 2.0, width / 2.0, height / 2.0)
        if shape in ('round', 'circle'):
            return Point(0, 0).buffer(min(width, height) / 2.0, quad_segs=self._segs(min(width, height) / 2.0))
        if shape in ('obround', 'oval'):
            return self._stadium(width, height)
        if shape == 'octagon' or shape == 'roundoctagon':
            points = self._octagon(width, height)
            geometry = Polygon(points)
            if radius > 0:
                if radius >= min(width, height) / 2.0 - 1e-9:
                    geometry = self._stadium(width, height)
                else:
                    eroded = geometry.buffer(-radius, join_style='round', quad_segs=self._segs(radius))
                    geometry = eroded.buffer(radius, join_style='round', quad_segs=self._segs(radius)) \
                        if not eroded.is_empty else geometry
            result = geometry if geometry.is_valid else geometry.buffer(0)
            if result.is_empty or result.area <= 0:
                raise LibrePCBParseError('LibrePCB pad %s has collapsed geometry'
                                         % (pad.get('uuid') or '(unknown)'))
            return result
        if shape not in ('roundrect', 'rounded_rect'):
            raise LibrePCBParseError('Unsupported LibrePCB pad shape %r' % shape)
        return self._rounded_rect(width, height, radius)

    def _stadium(self, width, height):
        radius = min(width, height) / 2.0
        if width > height:
            half = (width - height) / 2.0
            line = LineString([(-half, 0.0), (half, 0.0)])
        elif height > width:
            half = (height - width) / 2.0
            line = LineString([(0.0, -half), (0.0, half)])
        else:
            return Point(0, 0).buffer(radius, quad_segs=self._segs(radius))
        return line.buffer(radius, cap_style='round', join_style='round', quad_segs=self._segs(radius))

    def _rounded_rect(self, width, height, radius):
        base = box(-width / 2.0, -height / 2.0, width / 2.0, height / 2.0)
        if radius <= 0:
            return base
        if radius >= min(width, height) / 2.0 - 1e-9:
            return self._stadium(width, height)
        eroded = base.buffer(-radius, join_style='round', quad_segs=self._segs(radius))
        if eroded.is_empty:
            return self._stadium(width, height)
        geometry = eroded.buffer(radius, join_style='round', quad_segs=self._segs(radius))
        if geometry.is_empty or geometry.area <= 0:
            raise LibrePCBParseError('LibrePCB pad geometry collapsed')
        return geometry

    def _corner_radius(self, pad):
        size = min(pad['width'], pad['height'])
        value = pad['radius']
        if value > 1.0:
            value /= 100.0
        return max(0.0, min(size / 2.0, size / 2.0 * value))

    def _custom_points(self, pad):
        points = []
        previous = None
        previous_angle = 0.0
        for vertex in pad['vertices']:
            position = _child(vertex, 'position')
            if position is None:
                raise LibrePCBParseError('LibrePCB custom pad vertex without a position')
            point = _xy(position)
            angle_node = _child(vertex, 'angle')
            angle = _number(angle_node[1], 'angle') if angle_node is not None else 0.0
            if previous is None:
                points.append(point)
            elif abs(previous_angle) > 1e-9:
                points.extend(self._arc_points(previous, point, previous_angle)[1:])
            else:
                points.append(point)
            previous, previous_angle = point, angle
        if points and points[0] != points[-1]:
            points.extend(self._arc_points(points[-1], points[0], previous_angle)[1:])
        return points

    @staticmethod
    def _octagon(width, height):
        rx, ry = width / 2.0, height / 2.0
        chamfer = min(rx, ry) * (2.0 - math.sqrt(2.0))
        return [(rx, ry - chamfer), (rx - chamfer, ry), (chamfer - rx, ry),
                (-rx, ry - chamfer), (-rx, chamfer - ry), (chamfer - rx, -ry),
                (rx - chamfer, -ry), (rx, chamfer - ry)]

    def _emit_pads(self):
        for pad in self._pads:
            local = self._pad_local_geometry(pad)
            if local is None or local.is_empty:
                raise LibrePCBParseError('LibrePCB pad %s has no geometry'
                                         % (pad.get('uuid') or '(unknown)'))
            x, y = pad['centre']
            angle, mirror = pad['angle'], pad['flip']
            is_tht = bool(pad['holes'])
            if is_tht:
                layers = list(self.copper_layers)
            else:
                layers = ['top_cu' if pad['side'] == 'top' else 'bot_cu']
            for layer in layers:
                if is_tht and layer not in ('top_cu', 'bot_cu') and not self._rules['pad_inner_full']:
                    local_copper = self._annular_geometry(pad)
                elif is_tht and layer in ('top_cu', 'bot_cu') and not self._rules['pad_outer_full']:
                    local_copper = self._annular_geometry(pad)
                else:
                    local_copper = local
                if local_copper is None or local_copper.is_empty:
                    continue
                geometry = _map_geometry(local_copper, x, y, angle, mirror)
                self._add_copper(layer, geometry, pad['net'], 'pad', centre=(x, y),
                                 clearance=pad['clearance'])
                circular = (pad['shape'] in ('round', 'circle') or
                            (pad['shape'] in ('roundrect', 'rounded_rect', 'octagon', 'roundoctagon') and
                             pad['width'] == pad['height'] and
                             self._corner_radius(pad) >= pad['width'] / 2))
                configurations = [((0, 0), direction + (45 if circular else 0))
                                  for direction in (0, 90, 180, 270)]
                if local_copper is not local:
                    configurations = []
                    for hole in pad['holes']:
                        points = self._hole_points(hole)
                        if len(points) == 1:
                            configurations.extend((points[0], direction) for direction in (45, 135, 225, 315))
                        elif len(points) > 1:
                            first, last = points[0], points[-1]
                            heading = math.degrees(math.atan2(last[1] - first[1], last[0] - first[0]))
                            if len(points) == 2:
                                centre = ((first[0] + last[0]) / 2, (first[1] + last[1]) / 2)
                                configurations.extend((centre, heading + direction)
                                                      for direction in (0, 90, 180, 270))
                            else:
                                configurations.extend([(first, heading + 135), (first, heading - 135),
                                                       (last, heading + 45), (last, heading - 45)])
                self._copper_items[layer][-1]['spokes'] = [
                    (_map_point(centre, x, y, angle, mirror), angle + (-direction if mirror else direction))
                    for centre, direction in configurations]
                shape = 'circle' if pad['shape'] in ('round', 'circle') else 'block'
                minx, miny, maxx, maxy = geometry.bounds
                self._primitives.flash(layer, geometry, Point(x, y), shape,
                                       maxx - minx, maxy - miny, angle)
            for hole in pad['holes']:
                self._pad_hole(pad, hole)
            self._pad_openings(pad, local, x, y, angle, mirror, is_tht)

    def _annular_geometry(self, pad):
        geometries = []
        for hole in pad['holes']:
            diameter = hole['diameter']
            grow = self._bounded(self._rules['pad_ring'], diameter)
            geometries.extend(self._hole_geometry(self._hole_points(hole), diameter, grow))
        if not geometries:
            return None
        return unary_union(geometries)

    def _pad_hole(self, pad, hole):
        diameter = hole['diameter']
        if diameter <= 0:
            raise LibrePCBParseError('Non-positive hole diameter')
        points = self._hole_points(hole)
        if not points:
            raise LibrePCBParseError('A footprint pad hole has no path')
        x, y = pad['centre']
        world = [_map_point(point, x, y, pad['angle'], pad['flip']) for point in points]
        if len(world) == 1:
            self._record_drill('PTH', world[0], diameter)
        else:
            for start, end in zip(world, world[1:]):
                self._record_slot('PTH', start, end, diameter)

    def _hole_points(self, hole):
        return self._vertex_points(hole['vertices'])

    def _hole_geometry(self, points, diameter, grow=0.0):
        if not points:
            return []
        radius = diameter / 2.0 + grow
        if len(points) == 1:
            return [Point(points[0]).buffer(radius, quad_segs=self._segs(radius))]
        return [LineString(points).buffer(radius, cap_style='round', join_style='round',
                                          quad_segs=self._segs(radius))]

    def _pad_openings(self, pad, local, x, y, angle, mirror, is_tht):
        size = 0.0 if pad['shape'] == 'custom' else min(pad['width'], pad['height'])
        for layer_kind, config, rule_name, sign in (
                ('stop_mask', pad['stop_mask'], 'stopmask', 1.0),
                ('solder_paste', pad['solder_paste'], 'solderpaste', -1.0)):
            config_text = str(config).lower()
            if config_text in ('none', 'off'):
                continue
            if config_text == 'auto':
                offset = self._bounded(self._rules[rule_name], size)
            else:
                offset = _number(config, '%s opening' % layer_kind)
            delta = sign * offset
            if delta == 0.0:
                geometry = local
            else:
                geometry = local.buffer(delta, join_style='round',
                                        quad_segs=self._segs(abs(delta) + size))
            if geometry.is_empty:
                continue
            geometry = _map_geometry(geometry, x, y, angle, mirror)
            if layer_kind == 'stop_mask':
                layers = ['top_stop_mask', 'bot_stop_mask'] if is_tht else \
                    ['top_stop_mask' if pad['side'] == 'top' else 'bot_stop_mask']
            elif is_tht:
                # Native LibrePCB applies THT paste on the side opposite the pad side.
                layers = ['bot_solder_paste' if pad['side'] == 'top' else 'top_solder_paste']
            else:
                layers = ['top_solder_paste' if pad['side'] == 'top' else 'bot_solder_paste']
            for layer in layers:
                self._add(layer, geometry, Point(x, y))
                minx, miny, maxx, maxy = geometry.bounds
                self._primitives.flash(layer, geometry, Point(x, y), 'block',
                                       maxx - minx, maxy - miny, angle)

    # --------------------------------------------------------------- shapes
    def _polygon_item(self, node, transform=None):
        layer = _atom(node, 'layer')
        if layer is None:
            raise LibrePCBParseError('LibrePCB polygon without a layer')
        if transform is not None:
            layer = self._map_layer(layer, transform[3])
        width = _number(_atom(node, 'width', '0'), 'polygon width')
        if width < 0:
            raise LibrePCBParseError('Negative LibrePCB polygon width')
        fill = _boolean(_atom(node, 'fill', 'false'))
        points = self._path_points(node)
        if not points:
            return
        if transform is not None:
            points = [_map_point(point, *transform) for point in points]
        closed = points[0] == points[-1]
        follow = LineString(points) if len(points) > 1 else Point(points[0])
        stroke = None
        effective = max(width, 0.000001)
        if width > 0 or not fill or not closed:
            stroke = follow.buffer(effective / 2.0, cap_style='round', join_style='round',
                                   quad_segs=self._segs(effective / 2.0))
        area = Polygon(points).buffer(0) if (closed and len(points) >= 4) else None
        if layer in _OUTLINE_LAYERS or layer in _CUTOUT_LAYERS:
            if area is not None and not area.is_empty:
                (self._outline_polygons if layer in _OUTLINE_LAYERS else self._cutout_polygons).append(area)
            elif not closed:
                (self._outline_lines if layer in _OUTLINE_LAYERS else self._outline_lines).append(follow)
            # The outline Gerber is a hairline contour, even when the source width is 0.
            outline_stroke = stroke if width >= 0.001 and stroke is not None else \
                follow.buffer(0.0005, cap_style='round', join_style='round', quad_segs=self._segs(0.0005))
            self._add(layer, outline_stroke, follow)
            self._primitives.stroke(layer, outline_stroke, follow, max(width, 0.001))
            if area is not None and fill:
                self._add(layer, area)
            return
        if layer in self.copper_layers:
            if fill and area is not None and not area.is_empty:
                self._add_copper(layer, area, None, 'polygon')
            if stroke is not None and not stroke.is_empty:
                self._add_copper(layer, stroke, None, 'polygon', follow=follow)
                self._primitives.stroke(layer, stroke, follow, effective)
            return
        if fill and area is not None and not area.is_empty:
            self._add(layer, area)
        if stroke is not None and not stroke.is_empty:
            self._add(layer, stroke, follow)
            self._primitives.stroke(layer, stroke, follow, effective)

    def _circle_item(self, node, transform=None):
        layer = _atom(node, 'layer')
        if layer is None:
            raise LibrePCBParseError('LibrePCB circle without a layer')
        if transform is not None:
            layer = self._map_layer(layer, transform[3])
        width = _number(_atom(node, 'width', '0'), 'circle width')
        fill = _boolean(_atom(node, 'fill', 'false'))
        position = _child(node, 'position')
        diameter = _number(_atom(node, 'diameter', '0'), 'circle diameter')
        if position is None or diameter <= 0:
            return
        centre = _xy(position)
        radius = diameter / 2.0
        if transform is not None:
            centre = _map_point(centre, *transform)
        area = Point(centre).buffer(radius, quad_segs=self._segs(radius))
        filled_area = (Point(centre).buffer(radius + width / 2,
                                           quad_segs=self._segs(radius + width / 2))
                       if fill and width > 0 else area)
        ring = None
        if width > 0 or not fill:
            effective = width if width > 0 else 0.001
            ring = Point(centre).buffer(radius + effective / 2.0, quad_segs=self._segs(radius + effective)) \
                .difference(Point(centre).buffer(max(0.0, radius - effective / 2.0),
                                                 quad_segs=self._segs(radius)))
        if layer in _OUTLINE_LAYERS or layer in _CUTOUT_LAYERS:
            if fill:
                (self._outline_polygons if layer in _OUTLINE_LAYERS else self._cutout_polygons).append(area)
            else:
                (self._outline_polygons if layer in _OUTLINE_LAYERS else self._cutout_polygons).append(area)
            if ring is not None:
                self._add(layer, ring, Point(centre))
                self._primitives.stroke(layer, ring, None, max(width, 0.001))
            return
        if layer in self.copper_layers:
            shape = filled_area if fill else ring
            if shape is not None and not shape.is_empty:
                self._add_copper(layer, shape, None, 'polygon')
            return
        shape = filled_area if fill else ring
        if shape is not None and not shape.is_empty:
            self._add(layer, shape, Point(centre))
            if ring is not None and width > 0:
                self._primitives.stroke(layer, ring, None, width)

    def _hole_item(self, node, transform=None):
        diameter = _number(_atom(node, 'diameter', '0'), 'hole diameter')
        if diameter <= 0:
            raise LibrePCBParseError('Non-positive board hole diameter')
        points = self._path_points(node)
        if not points:
            raise LibrePCBParseError('A board hole has no path')
        if transform is not None:
            points = [_map_point(point, *transform) for point in points]
        if len(points) == 1:
            self._record_drill('NPTH', points[0], diameter)
        else:
            for start, end in zip(points, points[1:]):
                self._record_slot('NPTH', start, end, diameter)
        for geometry in self._hole_geometry(points, diameter):
            self._npth_items.append(geometry)
        config = _atom(node, 'stop_mask', 'auto')
        if str(config) not in ('off', 'none'):
            offset = self._bounded(self._rules.get('stopmask', {'ratio': 0.01, 'min': 0.1, 'max': 0.1}),
                                   diameter) if str(config) == 'auto' else _number(config, 'hole mask')
            if diameter / 2.0 + offset > 0:
                follow = Point(points[0]) if len(points) == 1 else LineString(points)
                for geometry in self._hole_geometry(points, diameter, grow=offset):
                    for layer in ('top_stop_mask', 'bot_stop_mask'):
                        self._add(layer, geometry, follow)

    def _process_board_shapes(self, root):
        for node in _children(root, 'zone'):
            self._zone_item(node)
        if _child(root, 'image') is not None:
            raise LibrePCBParseError('Invalid native LibrePCB board node: image; native artwork '
                                     'is serialized as polygons and stroke text, not image nodes')
        for node in _children(root, 'stroke_text'):
            self._check_stroke_text(node)
        for node in _children(root, 'polygon'):
            self._polygon_item(node)
        for node in _children(root, 'circle'):
            self._circle_item(node)
        for node in _children(root, 'hole'):
            self._hole_item(node)

    def _zone_item(self, node, transform=None):
        points = self._path_points(node)
        if len(points) < 3:
            raise LibrePCBParseError('LibrePCB zone has no outline')
        # Native paths can omit the closing vertex. Retain its arc when closing.
        vertices = _children(node, 'vertex')
        if points[0] != points[-1]:
            angle = _number(_atom(vertices[-1], 'angle', '0'), 'zone closing angle')
            points.extend(self._arc_points(points[-1], points[0], angle)[1:])
        geometry = Polygon(points)
        if transform is None:
            layers = [item[1] for item in _children(node, 'layer')]
        else:
            layers = []
            for flag, selected in (('top', ['top_cu']), ('inner', self.copper_layers[1:-1]),
                                   ('bottom', ['bot_cu'])):
                if _boolean(_atom(node, flag)):
                    layers.extend(self._map_layer(layer, transform[3]) for layer in selected)
            geometry = _map_geometry(geometry, *transform)
        if any(layer not in self.copper_layers for layer in layers):
            raise LibrePCBParseError('LibrePCB zone uses a layer outside the copper stack')
        if not geometry.is_valid:
            geometry = geometry.buffer(0)
        self.zones.append({'uuid': node[1], 'layers': layers, 'geometry': geometry,
                           'rules': {key: _boolean(_atom(node, key)) for key in
                                     ('no_copper', 'no_planes', 'no_exposure', 'no_devices')},
                           'source': node})

    # --------------------------------------------------------------- outline
    def _compute_outline(self):
        polygons = [polygon for polygon in self._outline_polygons if not polygon.is_empty]
        if not polygons and self._outline_lines:
            faces = list(polygonize(unary_union([set_precision(line, 1e-5)
                                                 for line in self._outline_lines])))
            kept = []
            for face in faces:
                probe = face.representative_point()
                if not any(other is not face and other.interiors and
                           any(Polygon(ring).contains(probe) for ring in other.interiors)
                           for other in faces):
                    kept.append(face)
            polygons = kept
        if polygons:
            outline = unary_union([polygon.buffer(0) if not polygon.is_valid else polygon
                                   for polygon in polygons])
        else:
            outline = Polygon()
            self._warn('outline', 'The LibrePCB board has no closed board outline; board_outline is empty')
        cutouts = [polygon for polygon in self._cutout_polygons if not polygon.is_empty]
        if cutouts:
            outline = outline.difference(unary_union([polygon.buffer(0) if not polygon.is_valid else polygon
                                                      for polygon in cutouts]))
        self.board_outline = outline
        if 'brd_outlines' not in self._solids and not outline.is_empty:
            for polygon in _polygons(outline):
                for ring in [getattr(polygon, 'exterior')] + list(getattr(polygon, 'interiors')):
                    line = LineString(ring.coords)
                    self._add('brd_outlines', line.buffer(0.0005, cap_style='round', join_style='round',
                                                          quad_segs=self._segs(0.0005)), line)

    # ----------------------------------------------------------------- plane
    def _fill_planes(self):
        self._planes = _children(self._board_root, 'plane')
        planes = [self._parse_plane(node) for node in self._planes]
        # Native LibrePCB fills planes in a stable order: priority descending, then UUID descending.
        planes.sort(key=lambda plane: (plane['priority'], plane['uuid']), reverse=True)
        for plane in planes:
            higher = [item for item in self._plane_fills
                      if item['plane']['layer'] == plane['layer'] and
                      item['plane']['net'] != plane['net']]
            fill = self._plane_fill(plane, higher)
            self._plane_fills.append({'plane': plane, 'fill': fill})
        for item in self._plane_fills:
            for polygon in _polygons(item['fill']):
                self._add_copper(item['plane']['layer'], polygon, item['plane']['net'], 'plane')

    def _parse_plane(self, node):
        layer = _atom(node, 'layer')
        if layer not in self.copper_layers:
            raise LibrePCBParseError('Plane on copper layer %r that is not in the board stack' % layer)
        points = self._path_points(node)
        if len(points) < 3:
            raise LibrePCBParseError('A LibrePCB plane has no outline')
        if points[0] != points[-1]:
            vertices = _children(node, 'vertex')
            angle = _number(_atom(vertices[-1], 'angle', '0'), 'plane closing angle')
            points.extend(self._arc_points(points[-1], points[0], angle)[1:])
        connect = str(_atom(node, 'connect_style', 'thermal')).lower()
        if connect not in ('none', 'thermal', 'solid'):
            raise LibrePCBParseError('Unsupported LibrePCB plane connect style %r' % connect)
        uuid_value = node[1] if len(node) > 1 and not isinstance(node[1], list) else ''
        return {
            'uuid': str(uuid_value),
            'layer': layer,
            'net': _atom(node, 'net'),
            'points': points,
            'priority': int(_number(_atom(node, 'priority', '0'), 'plane priority')),
            'min_width': _number(_atom(node, 'min_width', '0'), 'plane min width'),
            'copper_clearance': _number(_atom(node, 'min_copper_clearance', '0'), 'plane copper clearance'),
            'board_clearance': _number(_atom(node, 'min_board_clearance', '0'), 'plane board clearance'),
            'npth_clearance': _number(_atom(node, 'min_npth_clearance', '0'), 'plane NPTH clearance'),
            'connect': connect,
            'thermal_gap': _number(_atom(node, 'thermal_gap', '0'), 'plane thermal gap'),
            'thermal_spoke': _number(_atom(node, 'thermal_spoke', '0'), 'plane thermal spoke'),
            'keep_islands': _boolean(_atom(node, 'keep_islands', 'false')),
        }

    def _plane_fill(self, plane, higher=()):
        region = Polygon(plane['points'])
        if not region.is_valid:
            region = region.buffer(0)
        if region.is_empty:
            return Polygon()
        if plane['board_clearance'] > 0 and not self.board_outline.is_empty:
            board = self.board_outline
            gap = 0 if plane['board_clearance'] == 0.000001 else plane['board_clearance']
            if gap > 0:
                board = board.buffer(-gap, join_style='round', quad_segs=self._segs(gap))
            region = region.intersection(board)
        items = self._copper_items.get(plane['layer'], [])
        blockers = []
        # NoCopper is a DRC restriction, not a destructive edit. Native plane
        # generation consults NoPlanes only, with no added copper clearance.
        blockers.extend(zone['geometry'] for zone in self.zones
                        if zone['rules']['no_planes'] and plane['layer'] in zone['layers'])
        for item in items:
            if plane['net'] is not None and item['net'] == plane['net']:
                continue
            distance = max(plane['copper_clearance'], item.get('clearance') or 0.0)
            blockers.append(item['geometry'].buffer(distance, join_style='round',
                                                    quad_segs=self._segs(distance))
                            if distance > 0 else item['geometry'])
        for item in self._npth_items:
            gap = plane['npth_clearance']
            if gap == 0:
                continue
            if gap == 0.000001:
                gap = 0
            blockers.append(item.buffer(gap, join_style='round', quad_segs=self._segs(gap))
                            if gap > 0 else item)
        for other in higher:
            if other['fill'].is_empty:
                continue
            gap = max(plane['copper_clearance'], other['plane']['copper_clearance'])
            blockers.append(other['fill'].buffer(gap, join_style='round', quad_segs=self._segs(gap))
                            if gap > 0 else other['fill'])
        if blockers:
            region = region.difference(unary_union(blockers))
        allowed = region
        if allowed.is_empty:
            return Polygon()

        same = [item for item in items
                if plane['net'] is not None and item['net'] == plane['net']]
        centred = [item for item in same if item.get('centre') is not None]
        # Vias are always connected solidly; the connect style only affects pads.
        thermal = [item for item in centred if item.get('kind') != 'via']
        if plane['connect'] in ('none', 'thermal') and thermal:
            region = region.difference(unary_union([self._same_net_gap(item, plane) for item in thermal]))
        if plane['min_width'] > 0 and not region.is_empty:
            half = max(0, plane['min_width'] / 2.0 - 0.000001)
            if half > 0:
                region = region.buffer(-half, join_style='round', quad_segs=self._segs(half)) \
                    .buffer(half, join_style='round', quad_segs=self._segs(half))
        if plane['connect'] == 'thermal' and thermal:
            spoke_pieces = []
            for item in thermal:
                spoke = self._thermal_spokes(item, plane, allowed)
                if spoke is None or spoke.is_empty or spoke.area <= 0:
                    continue
                # Split the spokes at the pad, otherwise all four are joined
                # through its centre and a dead-end spoke survives when any
                # other spoke connects to the plane.
                spoke = spoke.difference(item['geometry'].buffer(-0.00001))
                # Keep only a single connected spoke piece that reaches both the pad and the fill.
                pieces = [polygon for polygon in _polygons(spoke)
                          if polygon.intersects(item['geometry']) and polygon.intersects(region)]
                if pieces:
                    spoke_pieces.append(unary_union(pieces))
            if spoke_pieces:
                region = region.union(unary_union(spoke_pieces))
        if plane['net'] and not plane['keep_islands']:
            connected = unary_union([item['geometry'] for item in same]) if same else Polygon()
            if connected.is_empty:
                region = Polygon()
            else:
                kept = [polygon for polygon in _polygons(region)
                        if polygon.intersection(connected).area > 0]
                region = unary_union(kept) if kept else Polygon()
        return region

    def _same_net_gap(self, item, plane):
        gap = max(plane['thermal_gap'], item.get('clearance') or 0.0)
        return item['geometry'].buffer(gap, join_style='round', quad_segs=self._segs(gap)) \
            if gap > 0 else item['geometry']

    def _thermal_spokes(self, item, plane, allowed=None):
        geometry = item['geometry']
        centre = item['centre']
        minx, miny, maxx, maxy = geometry.bounds
        width = max(plane['thermal_spoke'], plane['min_width']) + 0.00001
        reach = math.hypot(maxx - minx, maxy - miny) + \
            max(plane['thermal_gap'], item.get('clearance') or 0) + \
            max(width, plane['min_width'], 0.01)
        if width <= 0 or reach <= 0:
            return Polygon()
        spokes = []
        configurations = item.get('spokes', [(centre, direction) for direction in (0, 90, 180, 270)])
        for centre, direction in configurations:
            radians = math.radians(direction)
            dx, dy = math.cos(radians), math.sin(radians)
            line = LineString([centre, (centre[0] + dx * reach, centre[1] + dy * reach)])
            spokes.append(line.buffer(width / 2.0, cap_style='flat', join_style='round',
                                      quad_segs=self._segs(width / 2.0)))
        result = unary_union(spokes)
        if allowed is not None:
            result = result.intersection(allowed)
        return result

    # -------------------------------------------------------------- geometry
    def _add(self, layer, geometry, follow=None):
        if geometry is None or geometry.is_empty:
            return
        if not geometry.is_valid:
            geometry = geometry.buffer(0)
        for polygon in _polygons(geometry):
            self._solids.setdefault(layer, []).append(polygon)
        if follow is not None:
            self._follows.setdefault(layer, []).append(follow)

    def _add_copper(self, layer, geometry, net, kind, centre=None, size=None,
                    clearance=0.0, follow=None):
        if geometry is None or geometry.is_empty:
            return
        if not geometry.is_valid:
            geometry = geometry.buffer(0)
        polygons = _polygons(geometry)
        if not polygons:
            return
        self._solids.setdefault(layer, []).extend(polygons)
        if follow is not None:
            self._follows.setdefault(layer, []).append(follow)
        self._copper_items.setdefault(layer, []).append({
            'net': net, 'kind': kind, 'centre': centre, 'size': size,
            'clearance': clearance, 'geometry': polygons[0] if len(polygons) == 1 else unary_union(polygons),
        })

    # ----------------------------------------------------------------- drills
    def _record_drill(self, group, position, diameter):
        if diameter <= 0:
            raise LibrePCBParseError('Non-positive hole diameter')
        tools = self._drill.setdefault(group, {})
        key = round(diameter, 6)
        tool = tools.setdefault(key, {'tooldia': diameter, 'drills': [], 'slots': []})
        tool['drills'].append(Point(position))

    def _record_slot(self, group, start, end, diameter):
        if diameter <= 0:
            raise LibrePCBParseError('Non-positive slot diameter')
        tools = self._drill.setdefault(group, {})
        key = round(diameter, 6)
        tool = tools.setdefault(key, {'tooldia': diameter, 'drills': [], 'slots': []})
        tool['slots'].append((Point(start), Point(end)))

    # ----------------------------------------------------------------- finish
    def _layer_name(self, layer):
        if layer in _LAYER_NAMES:
            return _LAYER_NAMES[layer]
        match = re.match(r'^in(\d+)_cu$', layer)
        if match:
            return 'Inner Copper %s' % match.group(1)
        return layer

    def _finish(self):
        ordered = list(self.copper_layers)
        ordered += [layer for layer in _TECH_ORDER if layer not in ordered]
        ordered += sorted(layer for layer in (set(self._solids) | set(self._follows))
                          if layer not in ordered)
        for layer in ordered:
            polygons = self._polygons_of(unary_union(self._solids.get(layer, [])))
            if not polygons and not self._follows.get(layer):
                continue
            polygons.sort(key=lambda polygon: polygon.area, reverse=True)
            result = {
                'name': self._layer_name(layer),
                'solid_geometry': polygons,
                'follow_geometry': list(self._follows.get(layer, [])),
                'tools': {0: {'type': 'REG', 'size': 0.0,
                              'geometry': [{'solid': polygon} for polygon in polygons]}},
            }
            if polygons:
                self._primitives.finish(layer, result)
            self.layers[layer] = result
        self.default_layers = list(self.layers)
        self.default_drill_groups = None
        for group in sorted(self._drill, key=lambda name: (name != 'PTH', name != 'NPTH', name)):
            tools = {}
            for number, key in enumerate(sorted(self._drill[group]), 1):
                tools[number] = self._drill[group][key]
            if any(tool['drills'] or tool['slots'] for tool in tools.values()):
                self.drill_groups[group] = tools
        if not self.layers and not self.drill_groups:
            raise LibrePCBParseError('The LibrePCB board has no manufacturing geometry')

    @staticmethod
    def _polygons_of(geometry):
        # Preserve sampled feature edges: snapping here clips intact native
        # strokes/flashes and makes BoardPrimitives discard their apertures.
        return _polygons(geometry) if geometry is not None and not geometry.is_empty else []

    def _warn(self, key, message):
        if key in self._warned:
            return
        self._warned.add(key)
        self.warnings.append(message)
