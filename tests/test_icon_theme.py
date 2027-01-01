import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6 import QtGui, QtWidgets

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from appCommon.IconTheme import IconThemeResolver


@pytest.fixture(scope='module')
def qapp():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _image(icon):
    image = icon.pixmap(32, 32).toImage()
    assert not image.isNull()
    return image


def test_app_uses_classic_by_default_and_circuit_when_selected(qapp, tmp_path, monkeypatch):
    from appMain import App

    monkeypatch.chdir(tmp_path)
    icons = tmp_path / 'assets' / 'icons'
    (icons / 'classic').mkdir(parents=True)
    (icons / 'circuit').mkdir()
    resources = tmp_path / 'assets' / 'resources'
    resources.mkdir()
    raster = QtGui.QImage(32, 32, QtGui.QImage.Format.Format_ARGB32)
    raster.fill(QtGui.QColor('#ff0000'))
    assert raster.save(str(resources / 'save32.png'))
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
           '<rect width="16" height="32" fill="{}"/>'
           '<rect x="16" width="16" height="32" fill="{}"/></svg>')
    (icons / 'classic' / 'save.svg').write_text(svg.format('#24282d', '#0081db'))
    (icons / 'circuit' / 'save.svg').write_text(svg.format('var(--ink)', 'var(--accent)'))

    for theme, ink in (('light', '#4d4d4d'), ('dark', '#9aa0a6')):
        app = SimpleNamespace(_current_theme=theme)
        assert _image(App.get_icon(app, 'save', 32)).pixelColor(24, 16).name() == ink

    options = {'global_icon_color_light': '#123456', 'global_icon_secondary_light': '#abcdef',
               'global_icon_color_dark': '#fedcba', 'global_icon_secondary_dark': '#654321'}
    app = SimpleNamespace(options=options)
    classic = _image(App.get_icon(app, 'save32.png', 32))
    assert classic.pixelColor(8, 16).name() == '#123456'
    assert classic.pixelColor(24, 16).name() == '#abcdef'
    app._current_theme = 'dark'
    classic = _image(App.get_icon(app, 'save', 32))
    assert classic.pixelColor(8, 16).name() == '#fedcba'
    assert classic.pixelColor(24, 16).name() == '#654321'

    options['global_icon_set'] = 'circuit'
    app = SimpleNamespace(options=options)
    light = _image(App.get_icon(app, 'save32.png', 32))
    assert light.pixelColor(8, 16).name() == '#123456'
    assert light.pixelColor(24, 16).name() == '#abcdef'
    app._current_theme = 'dark'
    dark = _image(App.get_icon(app, 'save', 32))
    assert dark.pixelColor(8, 16).name() == '#fedcba'
    assert dark.pixelColor(24, 16).name() == '#654321'


def test_legacy_icons_use_the_matching_theme_when_no_svg_exists(qapp, tmp_path):
    light = tmp_path / 'resources'
    dark = light / 'dark_resources'
    dark.mkdir(parents=True)
    resolver = IconThemeResolver(tmp_path / 'icons', light, dark)
    for theme, folder, color in [('light', light, '#0000ff'), ('dark', dark, '#ff00aa')]:
        image = QtGui.QImage(32, 32, QtGui.QImage.Format.Format_ARGB32)
        image.fill(QtGui.QColor(color))
        assert image.save(str(folder / 'legacy32.png'))
        assert _image(resolver.icon('legacy', theme=theme)).pixelColor(16, 16).name() == color
    assert resolver.icon('missing').isNull()


def test_both_sets_render_the_workbench_icons_without_raster_fallback(qapp, tmp_path):
    icons = Path(__file__).resolve().parents[1] / 'assets' / 'icons'
    names = {path.stem for path in (icons / 'circuit').glob('*.svg')} - {
        'active_static', 'active_2_static', 'active_3_static', 'active_4_static', 'active_5_static',
    }
    assert {'3d_area', '3d_area_menu', 'iso', 'drill', 'mcp_start', 'mcp_stop'} <= names
    active = names - {'floppy', 'calibrate_', 'iso_'}
    assert {path.stem for path in (icons / 'classic').glob('*.svg')} == active
    for style, expected in (('circuit', names), ('classic', active)):
        resolver = IconThemeResolver(icons, tmp_path, tmp_path, icon_set=style)
        for name in sorted(expected):
            image = resolver.icon(name).pixmap(32, 32).toImage()
            assert not image.isNull(), (style, name)
            assert any(image.pixelColor(x, y).alpha() for x in range(image.width())
                       for y in range(image.height())), (style, name)
