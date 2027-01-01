"""Canvas colors shared by Preferences and the 2D and 3D views."""

import re


# The previous grid used 26% opacity for minor lines and 59% (42.5% on dark) for major lines.
CANVAS_DEFAULTS = {
    'canvas_color_light': '#FFFFFFFF',
    'grid_major_color_light': '#69696996',
    'grid_minor_color_light': '#69696942',
    'canvas_color_dark': '#202124FF',
    'grid_major_color_dark': '#DEDEDE6C',
    'grid_minor_color_dark': '#DEDEDE42',
}


def _color(settings, name):
    theme = 'dark' if settings.value('theme', type=str) == 'dark' else 'light'
    key = '%s_%s' % (name, theme)
    value = settings.value(key, type=str)
    if isinstance(value, str) and re.fullmatch(r'#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?', value):
        return value
    return CANVAS_DEFAULTS[key]


def canvas_colors(settings):
    """Return background, major lines and minor lines in FlatCAM's RGBA order."""
    return tuple(_color(settings, name) for name in ('canvas_color', 'grid_major_color', 'grid_minor_color'))


def is_dark_canvas(settings):
    """Match the HUD's automatic contrast choice, independent of the GUI theme."""
    color = _color(settings, 'canvas_color')
    return sum(int(color[i:i + 2], 16) for i in (1, 3, 5)) < 3 * 127.5
