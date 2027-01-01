"""Classic and Circuit SVG icons with per-theme user colors and raster fallback."""

from __future__ import annotations

import re
from pathlib import Path

from PyQt6 import QtCore, QtGui
from PyQt6.QtSvg import QSvgRenderer

from appGUI.themes import dark_style_sheet, light_style_sheet

ICON_PALETTES = {
    'light': light_style_sheet.ICON_PALETTE,
    'dark': dark_style_sheet.ICON_PALETTE,
}

# Legacy icon filenames end with a concrete pixel size (e.g. save32.png, iso_16.png).
_SIZE_SUFFIX_RE = re.compile(r'^(?P<base>.+?)(?:_)?(?P<size>16|20|24|32|48|64|128|256)$')
_SVG_EXTENSIONS = ('.svg',)
_RASTER_EXTENSIONS = ('.png',)

# Logical sizes requested by the GUI, editors and tools (not the PNG suffixes).
# A name belongs in each group that uses it, including dynamically selected variants.
ICON_NAMES_BY_SIZE = {
    12: 'bluelight12 graylight12 greenlight12 redlight12 yellowlight12'.split(),
    14: ('script14',),
    16: (
        'addarray align aperture arc bookmarks bug clear_line clear_plot cnc cnc16_project copy copy_geo cutpath '
        'delete_file deleteshape distance distance_min doubleside drill dxf edit edit_file excellon16_project file '
        'flipx flipy folder geometry geometry16_project gerber16_project globe intersection iso join link locate move '
        'new_file_exc new_file_geo new_file_grb notebook notes16_1 notes16_project origin panel panelize pdf_link '
        'plus power project recycle refresh replot resize script script16_project script_new select_all shell '
        'subtract svg trash undo union'
    ).split(),
    18: 'grid18_status hud settings'.split(),
    24: 'backup backup_export backup_import convert convert_units script_new shortcuts transform workspace'.split(),
    26: 'code defaults eraser26 export import recent_files slot26 slot_array26'.split(),
    32: (
        '3d_area 3d_area_menu about addarray align align_center align_justify align_left align_right aperture apply '
        'apply_red arc axis black blue bold brown buffer calculator circle clean clear_plot cnc code_editor '
        'convert copperfill copy copy_file corner corners_ custom_origin cut cutpath database delete deleteshape '
        'desc_sort deselect_all disable disc distance doubleside down-arrow draw drill drilling_tool edit edit_file '
        'edit_ok etch_ experiment explode extract fiducials_ file film find folder folder32_bis follow fscreen geometry '
        'green grid grid32_menu grid_lines hud_ image indigo intersection invert irregular iso italic join '
        'jump_to language left_arrow letter_t_ level link locate log markarea milling_tool move move2origin move32_bis '
        'ncc notebook offsetx offsety open_excellon open_gerber open_script orientation origin origin2_ origin3_ '
        'padarray page-setup- paint panelize param_all path pattern pdf plot plus pointer poligonize polygon pref '
        'preview printer printer- project_export_dxf project_export_excellon project_export_gerber project_export_pdf '
        'project_export_png project_export_svg properties punch qrcode rectangle red replace replot reset restore '
        'restore_layout right_arrow robber rules save_as_red scale search_db semidisc set_color shell simplify '
        'solderpastebis source sub subtract subtract_alt subtract_btn text track trash underline union up-arrow '
        'violet white yellow youtube zoom-fit-page- zoom-fit-width- zoom_fit zoom_in zoom_out'
    ).split(),
    40: ('skewX', 'skewY'),
    48: ('rotate', 'warning'),
    49: (
        'aero aero_arc aero_array aero_circle aero_circle_geo aero_disc aero_drill aero_drill_array aero_semidisc '
        'aero_slot aero_text'
    ).split(),
    64: (
        'automation compare copper_pour image_import import_pcb mcp_start mcp_stop odb pdf_fit_page pdf_fit_width '
        'pdf_print pdf_print_preview photo_carving plugins_analysis plugins_fabrication plugins_gerber '
        'plugins_machining redo run save_as set_colors teardrop teardrop_delete undo view'
    ).split(),
    256: ('contribute',),
}


def normalize_icon_name(name):
    """Return the canonical icon name for a legacy or logical icon request.

    Accepts logical names (``save``) and legacy raster names (``save32.png``).
    The size suffix is stripped only when it matches a known icon size so names
    like ``aero_path1`` are not mangled.
    """
    if name is None:
        return ''
    value = str(name).strip().replace('\\', '/')
    value = value.rsplit('/', 1)[-1]
    lower = value.lower()
    for ext in (*_SVG_EXTENSIONS, *_RASTER_EXTENSIONS):
        if lower.endswith(ext):
            value = value[: -len(ext)]
            lower = value.lower()
            break
    match = _SIZE_SUFFIX_RE.match(value)
    if match:
        return match.group('base')
    return value


def icon_default_colors(icon_set, theme):
    palette = ICON_PALETTES[theme]
    if icon_set == 'circuit':
        return palette['ink'], palette['accent']
    primary = '#4d4d4d' if theme == 'light' else '#9AA0A6'
    return primary, primary


def _color(value, default):
    if isinstance(value, str) and re.fullmatch(r'#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?', value):
        return value
    return default


def _render_svg_text(svg_text, palette):
    def replace(match):
        token = match.group(1)
        return palette.get(token, match.group(0))

    svg_text = re.sub(r'var\(--([a-z0-9_-]+)\)', replace, svg_text)

    # Qt SVG does not understand #RRGGBBAA. Keep opacity local to the paint.
    if not re.search(r'#[\da-fA-F]{8}\b', svg_text):
        return svg_text

    def paint(match):
        tag = match.group()
        for attr in ('fill', 'stroke'):
            color = re.search(rf"""\b{attr}\s*=\s*['"](#[\da-fA-F]{{6}})([\da-fA-F]{{2}})['"]""", tag)
            if not color:
                continue
            opacity = int(color[2], 16) / 255
            existing = re.search(rf"""\s{attr}-opacity\s*=\s*['"]([\d.]+)['"]""", tag)
            if existing:
                opacity *= float(existing[1])
                tag = tag.replace(existing[0], '')
            tag = tag.replace(color[0], f'{attr}="{color[1]}" {attr}-opacity="{opacity}"')
        return tag

    return re.sub(r'<[^>]+>', paint, svg_text)


class IconThemeResolver:
    """Resolve and render themed SVG icons with legacy raster fallback."""

    def __init__(self, icons_dir='assets/icons', light_resources='assets/resources',
                 dark_resources='assets/resources/dark_resources', *, icon_set=None, options=None):
        options = options if options is not None else {}
        selected = icon_set or options.get('global_icon_set', 'classic')
        self.icon_set = 'circuit' if selected in ('circuit', 'duotone') else 'classic'
        self.icons_dir = Path(icons_dir) / self.icon_set
        self.resource_dirs = {
            'light': Path(light_resources),
            'dark': Path(dark_resources),
        }
        self._palettes = {}
        for theme in ICON_PALETTES:
            primary, secondary = icon_default_colors(self.icon_set, theme)
            ink = _color(options.get(f'global_icon_color_{theme}'), primary)
            accent = _color(options.get(f'global_icon_secondary_{theme}'), secondary)
            # Blend towards the theme's paper while retaining the user's alpha.
            palette = ICON_PALETTES[theme].copy()
            companion = '#'
            for offset in (1, 3, 5):
                channel = int(accent[offset:offset + 2], 16)
                paper = int(palette['paper'][offset:offset + 2], 16)
                companion += f'{round(channel * 0.65 + paper * 0.35):02x}'
            palette.update(ink=ink, accent=accent, accent2=companion + accent[7:])
            self._palettes[theme] = palette
        self._cache = {}

    def palette(self, theme):
        return self._palettes.get(theme, self._palettes['light'])

    def normalize_name(self, name):
        return normalize_icon_name(name)

    def resolve_svg_path(self, name):
        canonical = self.normalize_name(name)
        if not canonical:
            return None
        candidate = self.icons_dir / f'{canonical}.svg'
        if candidate.is_file():
            return candidate
        return None

    def invalidate(self, theme=None):
        """Drop cached rendered icons.

        ``theme`` is accepted for call-site clarity; the current implementation
        clears the whole cache because the same icon may be rendered in multiple
        themes/sizes.
        """
        self._cache.clear()

    def _cache_key(self, canonical, theme, size, dpr):
        return (canonical, theme, int(size), float(dpr))

    def _render_svg(self, svg_path, theme, size, dpr):
        palette = self.palette(theme)
        try:
            svg_text = svg_path.read_text(encoding='utf-8')
        except OSError:
            return QtGui.QIcon()
        if self.icon_set == 'classic':
            svg_text = svg_text.replace('#24282d', 'var(--ink)').replace('#0081db', 'var(--accent)')
        svg_text = _render_svg_text(svg_text, palette)
        renderer = QSvgRenderer(QtCore.QByteArray(svg_text.encode('utf-8')))
        if not renderer.isValid():
            return QtGui.QIcon()
        pixel_size = max(1, int(round(size * dpr)))
        pixmap = QtGui.QPixmap(pixel_size, pixel_size)
        pixmap.fill(QtCore.Qt.GlobalColor.transparent)
        painter = QtGui.QPainter(pixmap)
        renderer.render(painter)
        painter.end()
        pixmap.setDevicePixelRatio(dpr)
        return QtGui.QIcon(pixmap)

    def _legacy_raster_icon(self, original_name, canonical, theme, size):
        resource_dir = self.resource_dirs.get(theme, self.resource_dirs['light'])
        candidates = []
        raw = str(original_name or '').strip().replace('\\', '/').rsplit('/', 1)[-1]
        lower = raw.lower()
        if lower.endswith('.png'):
            candidates.append(raw)
        if canonical:
            candidates.append(f'{canonical}{int(size)}.png')
            candidates.append(f'{canonical}_{int(size)}.png')
            candidates.append(f'{canonical}.png')
            # Keep compatibility for names whose canonical form still includes the
            # size (no known size suffix matched) by trying the raw basename.
        if raw and raw not in candidates:
            candidates.append(raw)
        seen = set()
        for filename in candidates:
            if not filename or filename in seen:
                continue
            seen.add(filename)
            path = resource_dir / filename
            if path.is_file():
                return QtGui.QIcon(str(path))
        return QtGui.QIcon()

    def icon(self, name, theme='light', size=32, dpr=1.0):
        """Return a QIcon for *name*, preferring themed SVG over legacy rasters."""
        canonical = self.normalize_name(name)
        if not canonical:
            return QtGui.QIcon()
        key = self._cache_key(canonical, theme, size, dpr)
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        raster_key = (key, str(name))
        if raster_key in self._cache:
            return self._cache[raster_key]
        svg_path = self.resolve_svg_path(name)
        if svg_path is not None:
            icon = self._render_svg(svg_path, theme, size, dpr)
            if not icon.isNull():
                self._cache[key] = icon
                return icon

        icon = self._legacy_raster_icon(name, canonical, theme, size)
        # Cache deterministic result (including null) to avoid repeated disk probes.
        self._cache[raster_key] = icon
        return icon
