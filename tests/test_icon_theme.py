import os
import re
import sys
import types
from pathlib import Path

import pytest
from PyQt6 import QtCore, QtGui, QtWidgets

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from appCommon.IconTheme import IconThemeResolver, normalize_icon_name
from appGUI.themes import dark_style_sheet, light_style_sheet


@pytest.fixture(scope='module')
def qapp():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _write_svg(path, fill='var(--accent)', extra=''):
    path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        f'<rect x="2" y="2" width="20" height="20" fill="{fill}" stroke="var(--ink)" '
        f'stroke-width="1.2"/>{extra}</svg>',
        encoding='utf-8')


def _write_png(path, color='#ff00aa'):
    img = QtGui.QImage(24, 24, QtGui.QImage.Format.Format_ARGB32)
    img.fill(QtGui.QColor(color))
    assert img.save(str(path))


def _center_color(icon, size=32):
    pixmap = icon.pixmap(QtCore.QSize(size, size))
    image = pixmap.toImage().convertToFormat(QtGui.QImage.Format.Format_ARGB32)
    return image.pixelColor(image.width() // 2, image.height() // 2).name()


def _make_resolver(tmp_path):
    icons = tmp_path / 'icons'
    light = tmp_path / 'resources'
    dark = tmp_path / 'resources' / 'dark_resources'
    icons.mkdir(parents=True)
    light.mkdir(parents=True)
    dark.mkdir(parents=True)
    return IconThemeResolver(
        icons_dir=str(icons),
        light_resources=str(light),
        dark_resources=str(dark)), icons, light, dark


class TestIconThemePalettes:
    def test_light_palette_exposed_from_theme_module(self):
        palette = light_style_sheet.ICON_PALETTE
        for role in ('ink', 'accent', 'accent2', 'tint', 'paper', 'surface', 'muted', 'border'):
            assert role in palette
            assert isinstance(palette[role], str)
            assert palette[role].startswith('#')

    def test_dark_palette_exposed_from_theme_module(self):
        palette = dark_style_sheet.ICON_PALETTE
        for role in ('ink', 'accent', 'accent2', 'tint', 'paper', 'surface', 'muted', 'border'):
            assert role in palette
            assert isinstance(palette[role], str)
            assert palette[role].startswith('#')

    def test_light_palette_values_come_from_stylesheet(self):
        # Accent/accent2 are the approved S3 values; every other token must come
        # from the light stylesheet (single source of truth / no drift).
        ss = light_style_sheet.L_STYLE_SHEET
        palette = light_style_sheet.ICON_PALETTE
        assert palette['accent'] == '#0081db'
        assert palette['accent2'] == '#59ade8'
        for role in ('ink', 'tint', 'paper', 'surface', 'muted', 'border'):
            assert palette[role].lower() in ss.lower(), role

    def test_dark_palette_values_come_from_stylesheet(self):
        ss = dark_style_sheet.D_STYLE_SHEET
        palette = dark_style_sheet.ICON_PALETTE
        # dark stylesheet uses rgba(); the hex token must correspond to a value
        # present in the stylesheet. Check by rgba tuple.
        rgba_expectations = {
            'ink': '228.000, 231.000, 235.000',
            'accent': '138.000, 180.000, 247.000',
            'accent2': '127.000, 166.000, 228.000',
            'tint': '46.000, 70.000, 94.000',
            'paper': '41.000, 42.000, 45.000',
            'surface': '32.000, 33.000, 36.000',
            'muted': '105.000, 113.000, 119.000',
            'border': '63.000, 64.000, 66.000',
        }
        for role, rgba in rgba_expectations.items():
            assert rgba in ss, (role, rgba)
            assert palette[role].startswith('#')

    def test_light_and_dark_accents_differ(self):
        assert light_style_sheet.ICON_PALETTE['accent'] != dark_style_sheet.ICON_PALETTE['accent']


class TestIconThemeResolver:
    def test_svg_preferred_over_legacy_raster(self, qapp, tmp_path):
        resolver, icons, light, _dark = _make_resolver(tmp_path)
        _write_svg(icons / 'demo.svg', fill='#00cc00')
        _write_png(light / 'demo32.png', color='#ff0000')

        icon = resolver.icon('demo', theme='light', size=32)

        assert not icon.isNull()
        assert _center_color(icon) == '#00cc00'

    def test_legacy_raster_used_when_no_svg_exists(self, qapp, tmp_path):
        resolver, _icons, light, _dark = _make_resolver(tmp_path)
        _write_png(light / 'legacy32.png', color='#0000ff')

        icon = resolver.icon('legacy', theme='light', size=32)

        assert not icon.isNull()
        assert _center_color(icon) == '#0000ff'

    def test_tokens_substituted_for_light_and_dark(self, qapp, tmp_path):
        resolver, icons, _light, _dark = _make_resolver(tmp_path)
        _write_svg(icons / 'accented.svg', fill='var(--accent)')

        light_icon = resolver.icon('accented', theme='light', size=32)
        dark_icon = resolver.icon('accented', theme='dark', size=32)

        assert _center_color(light_icon) == light_style_sheet.ICON_PALETTE['accent'].lower()
        assert _center_color(dark_icon) == dark_style_sheet.ICON_PALETTE['accent'].lower()
        assert _center_color(light_icon) != _center_color(dark_icon)

    def test_theme_switch_invalidates_cache(self, qapp, tmp_path):
        resolver, icons, _light, _dark = _make_resolver(tmp_path)
        _write_svg(icons / 'cached.svg', fill='#112233')
        first = _center_color(resolver.icon('cached', theme='light', size=32))

        _write_svg(icons / 'cached.svg', fill='#445566')
        cached = _center_color(resolver.icon('cached', theme='light', size=32))
        resolver.invalidate()
        refreshed = _center_color(resolver.icon('cached', theme='light', size=32))

        assert first == '#112233'
        assert cached == '#112233'
        assert refreshed == '#445566'

    def test_unknown_icon_name_returns_null_icon_deterministically(self, qapp, tmp_path):
        resolver, _icons, _light, _dark = _make_resolver(tmp_path)

        icon_a = resolver.icon('does_not_exist', theme='light', size=32)
        icon_b = resolver.icon('does_not_exist', theme='dark', size=32)

        assert isinstance(icon_a, QtGui.QIcon)
        assert isinstance(icon_b, QtGui.QIcon)
        assert icon_a.isNull()
        assert icon_b.isNull()

    def test_legacy_png_style_name_resolves_to_same_icon_as_canonical(self, qapp, tmp_path):
        resolver, icons, _light, _dark = _make_resolver(tmp_path)
        _write_svg(icons / 'save.svg', fill='var(--accent)')

        canonical = resolver.icon('save', theme='light', size=32)
        legacy = resolver.icon('save32.png', theme='light', size=32)

        assert _center_color(canonical) == _center_color(legacy)

    def test_normalize_legacy_name(self):
        assert normalize_icon_name('save32.png') == 'save'
        assert normalize_icon_name('save') == 'save'
        assert normalize_icon_name('distance16.png') == 'distance'
        assert normalize_icon_name('open_gerber32.png') == 'open_gerber'
        assert normalize_icon_name('iso_16.png') == 'iso'
        assert normalize_icon_name('app128.png') == 'app'


class TestAppGetIcon:
    def test_app_get_icon_uses_resolver(self, qapp, tmp_path, monkeypatch):
        # Minimal App-like object with the real get_icon method bound.
        from appMain import App

        icons = tmp_path / 'icons'
        light = tmp_path / 'resources'
        dark = tmp_path / 'resources' / 'dark_resources'
        icons.mkdir(parents=True)
        light.mkdir(parents=True)
        dark.mkdir(parents=True)
        _write_svg(icons / 'demo.svg', fill='var(--accent)')

        fake = types.SimpleNamespace(
            _icon_resolver=IconThemeResolver(
                icons_dir=str(icons), light_resources=str(light), dark_resources=str(dark)),
            _current_theme='light')
        icon = App.get_icon(fake, 'demo', size=32)

        assert not icon.isNull()
        assert _center_color(icon) == light_style_sheet.ICON_PALETTE['accent'].lower()


REPO_ROOT = Path(__file__).resolve().parent.parent

CORE_SVG_NAMES = [
    'project', 'open_gerber', 'open_excellon', 'new_file_geo', 'delete',
    'settings', 'undo', 'redo',
    'iso',
    'drill', 'milling_tool',
    'plot',
]

CORE_SVG_NAMES_BATCH2 = [
    'workspace', 'folder', 'file', 'floppy',
    'new_file_grb', 'new_file_exc', 'open_script', 'script', 'script_new',
    'import_pcb',
    'project_export_dxf', 'project_export_excellon', 'project_export_gerber',
    'project_export_pdf', 'project_export_png', 'project_export_svg',
    'copy', 'copy_file', 'delete_file', 'trash',
    'edit', 'edit_file', 'edit_ok',
]

CORE_SVG_NAMES_BATCH3_CAD_GEOMETRY = [
    'geometry', 'aperture', 'arc', 'circle', 'rectangle', 'polygon', 'poligonize',
    'draw', 'path', 'cut', 'cutpath', 'join', 'intersection', 'union',
    'subtract', 'subtract_alt', 'subtract_btn', 'sub',
    'move', 'move2origin', 'scale', 'resize', 'simplify', 'clean',
    'buffer', 'offsetx', 'offsety', 'teardrop', 'teardrop_delete',
]

GENERAL_OPS_SVG_NAMES = [
    'reset', 'refresh', 'restore', 'backup', 'backup_export', 'backup_import',
    'properties', 'shortcuts', 'shell', 'source', 'code_editor', 'notebook',
    'database', 'search_db', 'find', 'replace',
    'about', 'contribute', 'bug', 'link', 'globe', 'language', 'log', 'youtube',
    'rules', 'power', 'bookmarks', 'letter_t_',
]


def _real_resolver():
    return IconThemeResolver(
        icons_dir=str(REPO_ROOT / 'assets' / 'icons'),
        light_resources=str(REPO_ROOT / 'assets' / 'resources'),
        dark_resources=str(REPO_ROOT / 'assets' / 'resources' / 'dark_resources'))


class TestCoreSvgBatch1:
    def test_core_names_resolve_to_svg_not_legacy_raster(self, qapp):
        resolver = _real_resolver()
        raster_only = IconThemeResolver(
            icons_dir=str(REPO_ROOT / 'assets' / 'icons_missing'),
            light_resources=str(REPO_ROOT / 'assets' / 'resources'),
            dark_resources=str(REPO_ROOT / 'assets' / 'resources' / 'dark_resources'))
        for name in CORE_SVG_NAMES:
            svg_path = resolver.resolve_svg_path(name)
            assert svg_path is not None, name
            assert svg_path == REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            icon = resolver.icon(name, theme='light', size=32)
            assert not icon.isNull(), name
            # prove SVG is preferred over legacy raster when a legacy exists
            legacy = raster_only.icon(name, theme='light', size=32)
            cmp_size = 32
            if legacy.isNull():
                legacy = raster_only.icon(name, theme='light', size=16)
                cmp_size = 16
            if not legacy.isNull():
                svg_img = resolver.icon(name, theme='light', size=cmp_size).pixmap(
                    QtCore.QSize(cmp_size, cmp_size)).toImage()
                legacy_img = legacy.pixmap(QtCore.QSize(cmp_size, cmp_size)).toImage()
                assert svg_img != legacy_img, f'{name}: resolved to legacy raster instead of SVG'

    def test_unconverted_name_still_resolves_to_legacy_raster(self, qapp):
        resolver = _real_resolver()
        assert resolver.resolve_svg_path('help16') is None
        icon = resolver.icon('help16', theme='light', size=32)
        assert not icon.isNull()

    def test_brand_icons_app_and_flatcam_icon_stay_legacy_raster(self, qapp):
        # The human decided these two names are the app's original logo artwork:
        # the theme must not ship an SVG for them, and the resolver must keep
        # loading the legacy rasters under assets/resources/.
        resolver = _real_resolver()
        raster_only = IconThemeResolver(
            icons_dir=str(REPO_ROOT / 'assets' / 'icons_missing'),
            light_resources=str(REPO_ROOT / 'assets' / 'resources'),
            dark_resources=str(REPO_ROOT / 'assets' / 'resources' / 'dark_resources'))
        for name in ('app', 'flatcam_icon'):
            assert resolver.resolve_svg_path(name) is None, name
            icon = resolver.icon(name, theme='light', size=32)
            assert not icon.isNull(), name
            raster = raster_only.icon(name, theme='light', size=32)
            assert not raster.isNull(), name
            assert icon.pixmap(QtCore.QSize(32, 32)).toImage() == raster.pixmap(
                QtCore.QSize(32, 32)).toImage(), name

    def test_core_svg_files_meet_contract(self):
        var_re = re.compile(r'var\(--([a-z0-9_-]+)\)')
        for name in CORE_SVG_NAMES:
            path = REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            assert path.is_file(), name
            text = path.read_text(encoding='utf-8')
            # <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"> without width/height
            first_tag = text.split('>', 1)[0].lower()
            assert 'xmlns="http://www.w3.org/2000/svg"' in first_tag, name
            assert 'viewbox="0 0 24 24"' in first_tag, name
            assert 'width=' not in first_tag, name
            assert 'height=' not in first_tag, name
            # no gradients or external refs
            lower = text.lower()
            assert '<lineargradient' not in lower, name
            assert '<radialgradient' not in lower, name
            assert 'url(http' not in lower, name
            assert 'xlink:href' not in lower, name
            assert 'image href' not in lower, name
            # at least two distinct var(--...) references
            tokens = set(var_re.findall(text))
            assert len(tokens) >= 2, (name, sorted(tokens))


class TestCoreSvgBatch2:
    def test_core_names_resolve_to_svg_not_legacy_raster(self, qapp):
        resolver = _real_resolver()
        raster_only = IconThemeResolver(
            icons_dir=str(REPO_ROOT / 'assets' / 'icons_missing'),
            light_resources=str(REPO_ROOT / 'assets' / 'resources'),
            dark_resources=str(REPO_ROOT / 'assets' / 'resources' / 'dark_resources'))
        for name in CORE_SVG_NAMES_BATCH2:
            svg_path = resolver.resolve_svg_path(name)
            assert svg_path is not None, name
            assert svg_path == REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            icon = resolver.icon(name, theme='light', size=32)
            assert not icon.isNull(), name
            legacy = raster_only.icon(name, theme='light', size=32)
            cmp_size = 32
            if legacy.isNull():
                legacy = raster_only.icon(name, theme='light', size=16)
                cmp_size = 16
            if not legacy.isNull():
                svg_img = resolver.icon(name, theme='light', size=cmp_size).pixmap(
                    QtCore.QSize(cmp_size, cmp_size)).toImage()
                legacy_img = legacy.pixmap(QtCore.QSize(cmp_size, cmp_size)).toImage()
                assert svg_img != legacy_img, f'{name}: resolved to legacy raster instead of SVG'

    def test_core_svg_files_meet_contract(self):
        var_re = re.compile(r'var\(--([a-z0-9_-]+)\)')
        for name in CORE_SVG_NAMES_BATCH2:
            path = REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            assert path.is_file(), name
            text = path.read_text(encoding='utf-8')
            first_tag = text.split('>', 1)[0].lower()
            assert 'xmlns="http://www.w3.org/2000/svg"' in first_tag, name
            assert 'viewbox="0 0 24 24"' in first_tag, name
            assert 'width=' not in first_tag, name
            assert 'height=' not in first_tag, name
            lower = text.lower()
            assert '<lineargradient' not in lower, name
            assert '<radialgradient' not in lower, name
            assert 'url(http' not in lower, name
            assert 'xlink:href' not in lower, name
            assert 'image href' not in lower, name
            tokens = set(var_re.findall(text))
            assert len(tokens) >= 2, (name, sorted(tokens))


class TestCadGeometrySvgBatch3:
    def test_core_names_resolve_to_svg_not_legacy_raster(self, qapp):
        resolver = _real_resolver()
        raster_only = IconThemeResolver(
            icons_dir=str(REPO_ROOT / 'assets' / 'icons_missing'),
            light_resources=str(REPO_ROOT / 'assets' / 'resources'),
            dark_resources=str(REPO_ROOT / 'assets' / 'resources' / 'dark_resources'))
        for name in CORE_SVG_NAMES_BATCH3_CAD_GEOMETRY:
            svg_path = resolver.resolve_svg_path(name)
            assert svg_path is not None, name
            assert svg_path == REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            icon = resolver.icon(name, theme='light', size=32)
            assert not icon.isNull(), name
            legacy = raster_only.icon(name, theme='light', size=32)
            cmp_size = 32
            if legacy.isNull():
                legacy = raster_only.icon(name, theme='light', size=16)
                cmp_size = 16
            if not legacy.isNull():
                svg_img = resolver.icon(name, theme='light', size=cmp_size).pixmap(
                    QtCore.QSize(cmp_size, cmp_size)).toImage()
                legacy_img = legacy.pixmap(QtCore.QSize(cmp_size, cmp_size)).toImage()
                assert svg_img != legacy_img, f'{name}: resolved to legacy raster instead of SVG'

    def test_core_svg_files_meet_contract(self):
        var_re = re.compile(r'var\(--([a-z0-9_-]+)\)')
        for name in CORE_SVG_NAMES_BATCH3_CAD_GEOMETRY:
            path = REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            assert path.is_file(), name
            text = path.read_text(encoding='utf-8')
            first_tag = text.split('>', 1)[0].lower()
            assert 'xmlns="http://www.w3.org/2000/svg"' in first_tag, name
            assert 'viewbox="0 0 24 24"' in first_tag, name
            assert 'width=' not in first_tag, name
            assert 'height=' not in first_tag, name
            lower = text.lower()
            assert '<lineargradient' not in lower, name
            assert '<radialgradient' not in lower, name
            assert 'url(http' not in lower, name
            assert 'xlink:href' not in lower, name
            assert 'image href' not in lower, name
            tokens = set(var_re.findall(text))
            assert len(tokens) >= 2, (name, sorted(tokens))


class TestGeneralOpsSvgBatch4:
    def test_general_ops_names_resolve_to_svg_not_legacy_raster(self, qapp):
        resolver = _real_resolver()
        raster_only = IconThemeResolver(
            icons_dir=str(REPO_ROOT / 'assets' / 'icons_missing'),
            light_resources=str(REPO_ROOT / 'assets' / 'resources'),
            dark_resources=str(REPO_ROOT / 'assets' / 'resources' / 'dark_resources'))
        for name in GENERAL_OPS_SVG_NAMES:
            svg_path = resolver.resolve_svg_path(name)
            assert svg_path is not None, name
            assert svg_path == REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            icon = resolver.icon(name, theme='light', size=32)
            assert not icon.isNull(), name
            legacy = raster_only.icon(name, theme='light', size=32)
            cmp_size = 32
            if legacy.isNull():
                legacy = raster_only.icon(name, theme='light', size=16)
                cmp_size = 16
            if not legacy.isNull():
                svg_img = resolver.icon(name, theme='light', size=cmp_size).pixmap(
                    QtCore.QSize(cmp_size, cmp_size)).toImage()
                legacy_img = legacy.pixmap(QtCore.QSize(cmp_size, cmp_size)).toImage()
                assert svg_img != legacy_img, f'{name}: resolved to legacy raster instead of SVG'

    def test_general_ops_svg_files_meet_contract(self):
        var_re = re.compile(r'var\(--([a-z0-9_-]+)\)')
        for name in GENERAL_OPS_SVG_NAMES:
            path = REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            assert path.is_file(), name
            text = path.read_text(encoding='utf-8')
            first_tag = text.split('>', 1)[0].lower()
            assert 'xmlns="http://www.w3.org/2000/svg"' in first_tag, name
            assert 'viewbox="0 0 24 24"' in first_tag, name
            assert 'width=' not in first_tag, name
            assert 'height=' not in first_tag, name
            lower = text.lower()
            assert '<lineargradient' not in lower, name
            assert '<radialgradient' not in lower, name
            assert 'url(http' not in lower, name
            assert 'xlink:href' not in lower, name
            assert 'image href' not in lower, name
            tokens = set(var_re.findall(text))
            assert len(tokens) >= 2, (name, sorted(tokens))

CAD_PATTERNS_SVG_NAMES = [
    'panel', 'panelize', 'padarray', 'addarray', 'copperfill', 'solderpastebis',
    'qrcode', 'robber', 'track', 'pattern', 'punch', 'explode', 'extract',
    'convert', 'invert', 'irregular', 'semidisc', 'disc', 'corner', 'corners_',
    'distance', 'distance_min', 'locate', 'custom_origin', 'origin', 'origin2_',
    'origin3_', 'orientation', 'fiducials_', 'doubleside', 'level',
]


class TestCadPatternsSvgBatch5:
    def test_cad_patterns_names_resolve_to_svg_not_legacy_raster(self, qapp):
        resolver = _real_resolver()
        raster_only = IconThemeResolver(
            icons_dir=str(REPO_ROOT / 'assets' / 'icons_missing'),
            light_resources=str(REPO_ROOT / 'assets' / 'resources'),
            dark_resources=str(REPO_ROOT / 'assets' / 'resources' / 'dark_resources'))
        for name in CAD_PATTERNS_SVG_NAMES:
            svg_path = resolver.resolve_svg_path(name)
            assert svg_path is not None, name
            assert svg_path == REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            icon = resolver.icon(name, theme='light', size=32)
            assert not icon.isNull(), name
            legacy = raster_only.icon(name, theme='light', size=32)
            cmp_size = 32
            if legacy.isNull():
                legacy = raster_only.icon(name, theme='light', size=16)
                cmp_size = 16
            if not legacy.isNull():
                svg_img = resolver.icon(name, theme='light', size=cmp_size).pixmap(
                    QtCore.QSize(cmp_size, cmp_size)).toImage()
                legacy_img = legacy.pixmap(QtCore.QSize(cmp_size, cmp_size)).toImage()
                assert svg_img != legacy_img, f'{name}: resolved to legacy raster instead of SVG'

    def test_cad_patterns_svg_files_meet_contract(self):
        var_re = re.compile(r'var\(--([a-z0-9_-]+)\)')
        for name in CAD_PATTERNS_SVG_NAMES:
            path = REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            assert path.is_file(), name
            text = path.read_text(encoding='utf-8')
            first_tag = text.split('>', 1)[0].lower()
            assert 'xmlns="http://www.w3.org/2000/svg"' in first_tag, name
            assert 'viewbox="0 0 24 24"' in first_tag, name
            assert 'width=' not in first_tag, name
            assert 'height=' not in first_tag, name
            lower = text.lower()
            assert '<lineargradient' not in lower, name
            assert '<radialgradient' not in lower, name
            assert 'url(http' not in lower, name
            assert 'xlink:href' not in lower, name
            assert 'image href' not in lower, name
            tokens = set(var_re.findall(text))
            assert len(tokens) >= 2, (name, sorted(tokens))

VIEW_EXPORT_SVG_NAMES = [
    'grid', 'grid_lines', 'zoom_in', 'zoom_out', 'zoom_fit',
    'zoom-fit-page-', 'zoom-fit-width-', 'fscreen', 'image', 'image_import',
    'pdf', 'pdf_fit_page', 'pdf_fit_width', 'pdf_link', 'pdf_print',
    'pdf_print_preview', 'printer', 'printer-', 'page-setup-', 'svg', 'dxf',
    'odb', 'text', 'pointer', 'markarea', 'deselect_all', 'disable', 'apply',
    'apply_red',
]


class TestViewExportSvgBatch7:
    def test_view_export_names_resolve_to_svg_not_legacy_raster(self, qapp):
        resolver = _real_resolver()
        raster_only = IconThemeResolver(
            icons_dir=str(REPO_ROOT / 'assets' / 'icons_missing'),
            light_resources=str(REPO_ROOT / 'assets' / 'resources'),
            dark_resources=str(REPO_ROOT / 'assets' / 'resources' / 'dark_resources'))
        for name in VIEW_EXPORT_SVG_NAMES:
            svg_path = resolver.resolve_svg_path(name)
            assert svg_path is not None, name
            assert svg_path == REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            icon = resolver.icon(name, theme='light', size=32)
            assert not icon.isNull(), name
            legacy = raster_only.icon(name, theme='light', size=32)
            cmp_size = 32
            if legacy.isNull():
                legacy = raster_only.icon(name, theme='light', size=16)
                cmp_size = 16
            if not legacy.isNull():
                svg_img = resolver.icon(name, theme='light', size=cmp_size).pixmap(
                    QtCore.QSize(cmp_size, cmp_size)).toImage()
                legacy_img = legacy.pixmap(QtCore.QSize(cmp_size, cmp_size)).toImage()
                assert svg_img != legacy_img, f'{name}: resolved to legacy raster instead of SVG'

    def test_view_export_svg_files_meet_contract(self):
        var_re = re.compile(r'var\(--([a-z0-9_-]+)\)')
        for name in VIEW_EXPORT_SVG_NAMES:
            path = REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            assert path.is_file(), name
            text = path.read_text(encoding='utf-8')
            first_tag = text.split('>', 1)[0].lower()
            assert 'xmlns="http://www.w3.org/2000/svg"' in first_tag, name
            assert 'viewbox="0 0 24 24"' in first_tag, name
            assert 'width=' not in first_tag, name
            assert 'height=' not in first_tag, name
            lower = text.lower()
            assert '<lineargradient' not in lower, name
            assert '<radialgradient' not in lower, name
            assert 'url(http' not in lower, name
            assert 'xlink:href' not in lower, name
            assert 'image href' not in lower, name
            tokens = set(var_re.findall(text))
            assert len(tokens) >= 2, (name, sorted(tokens))

    def test_resolver_palette_exposes_danger_for_both_themes(self):
        for palette in (light_style_sheet.ICON_PALETTE,
                        dark_style_sheet.ICON_PALETTE):
            assert 'danger' in palette
            assert palette['danger'].startswith('#')


CNC_PLOT_SVG_NAMES = [
    'cnc', 'iso_', 'drilling_tool', 'ncc', 'photo_carving', 'etch_', 'film',
    'replot', 'clear_plot', 'preview', 'view', 'hud', 'hud_',
    '3d_area', '3D_area', 'axis', 'automation', 'run',
    'mcp_start', 'mcp_stop', 'calibrate_', 'calculator', 'compare', 'paint',
    'experiment',
]


class TestCncPlotSvgBatch6:
    def test_core_names_resolve_to_svg_not_legacy_raster(self, qapp):
        resolver = _real_resolver()
        raster_only = IconThemeResolver(
            icons_dir=str(REPO_ROOT / 'assets' / 'icons_missing'),
            light_resources=str(REPO_ROOT / 'assets' / 'resources'),
            dark_resources=str(REPO_ROOT / 'assets' / 'resources' / 'dark_resources'))
        for name in CNC_PLOT_SVG_NAMES:
            svg_path = resolver.resolve_svg_path(name)
            assert svg_path is not None, name
            assert svg_path == REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            icon = resolver.icon(name, theme='light', size=32)
            assert not icon.isNull(), name
            legacy = raster_only.icon(name, theme='light', size=32)
            cmp_size = 32
            if legacy.isNull():
                legacy = raster_only.icon(name, theme='light', size=16)
                cmp_size = 16
            if not legacy.isNull():
                svg_img = resolver.icon(name, theme='light', size=cmp_size).pixmap(
                    QtCore.QSize(cmp_size, cmp_size)).toImage()
                legacy_img = legacy.pixmap(QtCore.QSize(cmp_size, cmp_size)).toImage()
                assert svg_img != legacy_img, f'{name}: resolved to legacy raster instead of SVG'

    def test_cnc_plot_svg_files_meet_contract(self):
        var_re = re.compile(r'var\(--([a-z0-9_-]+)\)')
        for name in CNC_PLOT_SVG_NAMES:
            path = REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            assert path.is_file(), name
            text = path.read_text(encoding='utf-8')
            first_tag = text.split('>', 1)[0].lower()
            assert 'xmlns="http://www.w3.org/2000/svg"' in first_tag, name
            assert 'viewbox="0 0 24 24"' in first_tag, name
            assert 'width=' not in first_tag, name
            assert 'height=' not in first_tag, name
            lower = text.lower()
            assert '<lineargradient' not in lower, name
            assert '<radialgradient' not in lower, name
            assert 'url(http' not in lower, name
            assert 'xlink:href' not in lower, name
            assert 'image href' not in lower, name
            tokens = set(var_re.findall(text))
            assert len(tokens) >= 2, (name, sorted(tokens))


EDITOR_CONTROLS_SVG_NAMES = [
    'align', 'align_center', 'align_justify', 'align_left', 'align_right',
    'bold', 'italic', 'underline', 'desc_sort', 'plus',
    'up-arrow', 'down-arrow', 'left_arrow', 'right_arrow',
    'black', 'blue', 'brown', 'green', 'indigo', 'red', 'violet', 'white',
    'yellow', 'set_color', 'set_colors', 'deleteshape', 'clear_line',
    'recycle', 'jump_to', 'follow', 'param_all',
    'plugins_analysis', 'plugins_fabrication', 'plugins_gerber',
    'plugins_machining',
]

# Workbench artboards 11/12 (design/icon-theme/): the 55 names outside the
# 214-icon catalog. Each tuple is (legacy raster filename used by the code,
# SVG base name under assets/icons/). The base keeps the size digit for
# eraser/slot/slot_array because 26 is not a known icon size, so
# normalize_icon_name() does not strip it ('eraser26.png' -> 'eraser26').
REMAINING_OBJECTS_SVG_NAMES = [
    ('gerber16_project.png', 'gerber16_project'),
    ('excellon16_project.png', 'excellon16_project'),
    ('geometry16_project.png', 'geometry16_project'),
    ('cnc16_project.png', 'cnc16_project'),
    ('script16_project.png', 'script16_project'),
    ('notes16_project.png', 'notes16_project'),
    ('notes16_1.png', 'notes16_1'),
    ('aero.png', 'aero'),
    ('aero_arc.png', 'aero_arc'),
    ('aero_array.png', 'aero_array'),
    ('aero_circle.png', 'aero_circle'),
    ('aero_circle_geo.png', 'aero_circle_geo'),
    ('aero_disc.png', 'aero_disc'),
    ('aero_drill.png', 'aero_drill'),
    ('aero_drill_array.png', 'aero_drill_array'),
    ('aero_semidisc.png', 'aero_semidisc'),
    ('aero_slot.png', 'aero_slot'),
    ('aero_text.png', 'aero_text'),
    ('graylight12.png', 'graylight12'),
    ('redlight12.png', 'redlight12'),
    ('greenlight12.png', 'greenlight12'),
    ('yellowlight12.png', 'yellowlight12'),
    ('bluelight12.png', 'bluelight12'),
    ('active_static.png', 'active_static'),
    ('active_2_static.png', 'active_2_static'),
    ('active_3_static.png', 'active_3_static'),
    ('active_4_static.png', 'active_4_static'),
    ('active_5_static.png', 'active_5_static'),
]

REMAINING_ACTIONS_SVG_NAMES = [
    ('code.png', 'code'),
    ('copper_pour.png', 'copper_pour'),
    ('copy_geo.png', 'copy_geo'),
    ('defaults.png', 'defaults'),
    ('eraser26.png', 'eraser26'),
    ('export.png', 'export'),
    ('flipx.png', 'flipx'),
    ('flipy.png', 'flipy'),
    ('folder32_bis.png', 'folder32_bis'),
    ('grid18_status.png', 'grid18_status'),
    ('grid32_menu.png', 'grid32_menu'),
    ('import.png', 'import'),
    ('move32_bis.png', 'move32_bis'),
    ('pref.png', 'pref'),
    ('recent_files.png', 'recent_files'),
    ('restore_layout.png', 'restore_layout'),
    ('rotate.png', 'rotate'),
    ('save_as.png', 'save_as'),
    ('save_as_red.png', 'save_as_red'),
    ('script14.png', 'script14'),
    ('select_all.png', 'select_all'),
    ('skewX.png', 'skewX'),
    ('skewY.png', 'skewY'),
    ('slot26.png', 'slot26'),
    ('slot_array26.png', 'slot_array26'),
    ('transform.png', 'transform'),
    ('warning.png', 'warning'),
]

REMAINING_SVG_NAMES = REMAINING_OBJECTS_SVG_NAMES + REMAINING_ACTIONS_SVG_NAMES


class TestEditorControlsSvgBatch:
    def test_editor_controls_names_resolve_to_svg_not_legacy_raster(self, qapp):
        resolver = _real_resolver()
        raster_only = IconThemeResolver(
            icons_dir=str(REPO_ROOT / 'assets' / 'icons_missing'),
            light_resources=str(REPO_ROOT / 'assets' / 'resources'),
            dark_resources=str(REPO_ROOT / 'assets' / 'resources' / 'dark_resources'))
        for name in EDITOR_CONTROLS_SVG_NAMES:
            svg_path = resolver.resolve_svg_path(name)
            assert svg_path is not None, name
            assert svg_path == REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            icon = resolver.icon(name, theme='light', size=32)
            assert not icon.isNull(), name
            legacy = raster_only.icon(name, theme='light', size=32)
            cmp_size = 32
            if legacy.isNull():
                legacy = raster_only.icon(name, theme='light', size=16)
                cmp_size = 16
            if not legacy.isNull():
                svg_img = resolver.icon(name, theme='light', size=cmp_size).pixmap(
                    QtCore.QSize(cmp_size, cmp_size)).toImage()
                legacy_img = legacy.pixmap(QtCore.QSize(cmp_size, cmp_size)).toImage()
                assert svg_img != legacy_img, f'{name}: resolved to legacy raster instead of SVG'

    def test_editor_controls_svg_files_meet_contract(self):
        var_re = re.compile(r'var\(--([a-z0-9_-]+)\)')
        for name in EDITOR_CONTROLS_SVG_NAMES:
            path = REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            assert path.is_file(), name
            text = path.read_text(encoding='utf-8')
            first_tag = text.split('>', 1)[0].lower()
            assert 'xmlns="http://www.w3.org/2000/svg"' in first_tag, name
            assert 'viewbox="0 0 24 24"' in first_tag, name
            assert 'width=' not in first_tag, name
            assert 'height=' not in first_tag, name
            lower = text.lower()
            assert '<lineargradient' not in lower, name
            assert '<radialgradient' not in lower, name
            assert 'url(http' not in lower, name
            assert 'xlink:href' not in lower, name
            assert 'image href' not in lower, name
            tokens = set(var_re.findall(text))
            assert len(tokens) >= 2, (name, sorted(tokens))


class TestRemainingWorkbenchSvgBatch:
    def test_remaining_names_resolve_to_svg_not_legacy_raster(self, qapp):
        resolver = _real_resolver()
        raster_only = IconThemeResolver(
            icons_dir=str(REPO_ROOT / 'assets' / 'icons_missing'),
            light_resources=str(REPO_ROOT / 'assets' / 'resources'),
            dark_resources=str(REPO_ROOT / 'assets' / 'resources' / 'dark_resources'))
        for legacy, name in REMAINING_SVG_NAMES:
            assert normalize_icon_name(legacy) == name, legacy
            svg_path = resolver.resolve_svg_path(legacy)
            assert svg_path is not None, legacy
            assert svg_path == REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            icon = resolver.icon(legacy, theme='light', size=32)
            assert not icon.isNull(), legacy
            legacy_icon = raster_only.icon(legacy, theme='light', size=32)
            cmp_size = 32
            if legacy_icon.isNull():
                legacy_icon = raster_only.icon(legacy, theme='light', size=16)
                cmp_size = 16
            if not legacy_icon.isNull():
                svg_img = resolver.icon(legacy, theme='light', size=cmp_size).pixmap(
                    QtCore.QSize(cmp_size, cmp_size)).toImage()
                legacy_img = legacy_icon.pixmap(QtCore.QSize(cmp_size, cmp_size)).toImage()
                assert svg_img != legacy_img, f'{legacy}: resolved to legacy raster instead of SVG'

    def test_remaining_svg_files_meet_contract(self):
        var_re = re.compile(r'var\(--([a-z0-9_-]+)\)')
        for _legacy, name in REMAINING_SVG_NAMES:
            path = REPO_ROOT / 'assets' / 'icons' / f'{name}.svg'
            assert path.is_file(), name
            assert name not in ('app', 'flatcam_icon'), name  # S7: brand artwork stays raster
            text = path.read_text(encoding='utf-8')
            # <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"> without width/height
            first_tag = text.split('>', 1)[0].lower()
            assert 'xmlns="http://www.w3.org/2000/svg"' in first_tag, name
            assert 'viewbox="0 0 24 24"' in first_tag, name
            assert 'width=' not in first_tag, name
            assert 'height=' not in first_tag, name
            # no gradients or external refs
            lower = text.lower()
            assert '<lineargradient' not in lower, name
            assert '<radialgradient' not in lower, name
            assert 'url(http' not in lower, name
            assert 'xlink:href' not in lower, name
            assert 'image href' not in lower, name
            # at least two distinct var(--...) references
            tokens = set(var_re.findall(text))
            assert len(tokens) >= 2, (name, sorted(tokens))
