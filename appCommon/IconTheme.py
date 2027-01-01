"""Project-owned SVG icon theme with stylesheet-derived palette tokens.

The SVG source of truth lives in ``assets/icons/``. Icons use ``var(--token)``
placeholders which are substituted with the active theme's palette before
rendering (Qt SVG does not resolve CSS custom properties).

Palette tokens are defined per theme in ``appGUI/themes/light_style_sheet.py``
and ``appGUI/themes/dark_style_sheet.py`` so the stylesheet and icons share a
single source of truth.
"""

from __future__ import annotations

import os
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


def _render_svg_text(svg_text, palette):
    def replace(match):
        token = match.group(1)
        return palette.get(token, match.group(0))

    return re.sub(r'var\(--([a-z0-9_-]+)\)', replace, svg_text)


class IconThemeResolver:
    """Resolve and render themed SVG icons with legacy raster fallback."""

    def __init__(self, icons_dir='assets/icons', light_resources='assets/resources',
                 dark_resources='assets/resources/dark_resources'):
        self.icons_dir = Path(icons_dir)
        self.resource_dirs = {
            'light': Path(light_resources),
            'dark': Path(dark_resources),
        }
        self._cache = {}

    def palette(self, theme):
        return ICON_PALETTES.get(theme, ICON_PALETTES['light'])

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

        svg_path = self.resolve_svg_path(canonical)
        if svg_path is not None:
            icon = self._render_svg(svg_path, theme, size, dpr)
            if not icon.isNull():
                self._cache[key] = icon
                return icon

        icon = self._legacy_raster_icon(name, canonical, theme, size)
        # Cache deterministic result (including null) to avoid repeated disk probes.
        self._cache[key] = icon
        return icon
