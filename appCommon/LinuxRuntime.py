# ##########################################################
# FlatCAM EVO                                              #
# MIT Licence                                              #
# ##########################################################

import os
import subprocess
import sys

# The xkeyboard-config data that scripts/freeze_release.py copies next to the frozen executable (lib/xkb).
BUNDLED_XKB = os.path.join('lib', 'xkb')
SYSTEM_XKB = ('/usr/share/X11/xkb', '/usr/share/xkeyboard-config-2')

QT_CPU_CHECK_ARG = '--flatcam-qt-cpu-check'


def check_qt_cpu():
    """Probe the frozen Linux Qt in a child: its CPU check can abort, not raise a Python exception."""
    if not sys.platform.startswith('linux') or not getattr(sys, 'frozen', False):
        return
    if sys.argv[1:] == [QT_CPU_CHECK_ARG]:
        # A failed Qt import must not leave a potentially large core dump behind.
        try:
            import resource
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        except (ImportError, OSError, ValueError):
            pass
        from PyQt6 import QtCore, QtGui, QtWidgets
        QtCore.qVersion()
        raise SystemExit(0)
    try:
        probe = subprocess.run(
            [sys.executable, QT_CPU_CHECK_ARG], capture_output=True, text=True, errors='replace', timeout=15
        )
    except (OSError, subprocess.TimeoutExpired):
        return
    marker = 'Incompatible processor. This Qt build requires the following features:'
    if probe.returncode == 0 or marker not in probe.stderr:
        # Do not label missing libraries or other startup failures as CPU incompatibility.
        return
    diagnostic = probe.stderr[probe.stderr.index(marker):].strip()
    message = (
        'This FlatCAM EVO AppImage cannot start on this processor.\n\n'
        'Its bundled Qt6 libraries require CPU instructions that are unavailable on this machine:\n'
        f'{diagnostic}\n\n'
        'Installing Qt6 on the system will not replace the Qt6 bundled in this AppImage.\n\n'
        "Possible workaround: run FlatCAM EVO from source using your Linux distribution's Qt6/PyQt6 packages "
        '(including the required Qt modules). Installing PyQt6 from PyPI may reproduce this problem. '
        'Compatibility with older hardware is not guaranteed.\n\n'
        'Installation instructions:\nhttps://github.com/MariusAdrian88/FlatCAM_Evo'
    )
    show_startup_error(message)
    raise SystemExit(1)


def show_startup_error(message):
    """Report without Qt; Tk is already bundled for the Tcl shell, with stderr as a fallback."""
    if sys.stderr is not None:
        print(message, file=sys.stderr, flush=True)
    if '--headless' in sys.argv or not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        return
    try:
        import tkinter as tk
        from tkinter import messagebox
    except ImportError:
        return
    root = None
    try:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror('FlatCAM EVO - Incompatible processor', message, parent=root)
    except tk.TclError:
        pass
    finally:
        if root is not None:
            root.destroy()


def prepare_environment(environ, platform, frozen, exe_dir):
    """Linux only, before QApplication (issues #90 and #91); environ is changed in place, a value of the user stays.

    XKB: the bundled libxkbcommon looks for its data in the CI build prefix. A frozen app points XKB_CONFIG_ROOT to
    the bundled data, else to the system data.
    Platform: in the AppImage on a Wayland session with XWayland, Qt's Wayland plugin can give VisPy an OpenGL ES
    context (black canvas); xcb gives desktop OpenGL."""
    if not platform.startswith('linux'):
        return
    if frozen and 'XKB_CONFIG_ROOT' not in environ:
        for candidate in (os.path.join(exe_dir, BUNDLED_XKB),) + SYSTEM_XKB:
            if os.path.isfile(os.path.join(candidate, 'rules', 'evdev')):
                environ['XKB_CONFIG_ROOT'] = candidate
                break
    wayland = 'WAYLAND_DISPLAY' in environ or environ.get('XDG_SESSION_TYPE') == 'wayland'
    if 'APPIMAGE' in environ and 'QT_QPA_PLATFORM' not in environ and environ.get('DISPLAY') and wayland:
        environ['QT_QPA_PLATFORM'] = 'xcb'
