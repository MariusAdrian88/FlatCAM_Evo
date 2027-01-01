"""App-level themed icon access for appGUI call sites.

Mirrors ``appMain._icon_or_legacy`` and ``appPlugins.Common.icon_fallback``: the guard is
``getattr(obj, 'get_icon', None)`` -- call it when callable and the result is a
``QtGui.QIcon``, else fall back to the legacy raster path under ``resource_location``.
Lightweight test doubles that bind App methods have no ``get_icon``, and icon names
without an SVG keep their legacy raster (S5).
"""

from PyQt6 import QtGui


def icon_or_legacy(app_obj, name, size, fallback_file):
    """Return a themed QIcon for *name*, or the legacy raster icon.

    *fallback_file* is the legacy raster path suffix under ``resource_location``,
    e.g. ``'/plus16.png'``.
    """
    get_icon = getattr(app_obj, 'get_icon', None)
    if callable(get_icon):
        icon = get_icon(name, size)
        # Tolerate a monkeypatched QtGui.QIcon (tests replace it with a Mock()): isinstance()
        # raises TypeError on a non-type, so only check real types -- anything else is not a usable icon.
        icon_cls = QtGui.QIcon
        if isinstance(icon_cls, type) and isinstance(icon, icon_cls):
            return icon
    return QtGui.QIcon((getattr(app_obj, 'resource_location', '') or '') + fallback_file)