"""Select OpenGL before QtGui/VisPy import; risky rendering belongs to a child.

The launcher must dispatch PROBE_ARG before normal startup. Private arguments
following it are backend and result-file path (the file also works in windowed
frozen builds without stdout). Do not dispatch on a substring match.
The child writes "<result-file>.stage" once its imports are done, so the parent
can allow a slow cold start but only a short time for the render itself.
"""

import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import time


PROBE_ARG = '--flatcam-graphics-probe'
_IMPORT_TIMEOUT = 30    # cold start, antivirus on a frozen build
_RENDER_TIMEOUT = 8     # after the child's imports: context creation and one frame
_stage_file = None
_ENV_KEYS = ('QT_OPENGL', 'QT_OPENGL_DLL', 'VISPY_GL_LIB',
             'LIBGL_ALWAYS_SOFTWARE', '__GLX_VENDOR_LIBRARY_NAME')
_active_cache = None    # (path, key) of the entry used at this start
_MAX_ENTRIES = 8


def _software_dll():
    # QtCore is safe before backend selection; importing QtGui is not.
    from PyQt6.QtCore import QLibraryInfo
    candidates = [
        Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.BinariesPath)) / 'opengl32sw.dll',
        Path(sys.executable).parent / 'opengl32sw.dll',
        Path(sys.executable).parent / 'lib/PyQt6/Qt6/bin/opengl32sw.dll',
        Path(getattr(sys, '_MEIPASS', Path(sys.executable).parent)) / 'PyQt6/Qt6/bin/opengl32sw.dll',
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate.resolve())
    raise RuntimeError('Qt opengl32sw.dll unavailable; checked: %s' %
                       '; '.join(str(path) for path in candidates))


def _backend_environment(backend):
    env = os.environ.copy()
    if sys.platform == 'win32':
        for key in _ENV_KEYS:
            env.pop(key, None)
        env['QT_OPENGL'] = 'desktop' if backend == 'hardware' else 'software'
        if backend == 'software':
            dll = _software_dll()
            env.update(VISPY_GL_LIB=dll, QT_OPENGL_DLL=dll)
    elif sys.platform == 'darwin':
        # no Dock icon for the probe child
        env['QT_MAC_DISABLE_FOREGROUND_APPLICATION_TRANSFORM'] = '1'
    elif backend == 'software':
        env['LIBGL_ALWAYS_SOFTWARE'] = 'true'
        # A forced NVIDIA GLX vendor bypasses Mesa's software renderer.
        env['__GLX_VENDOR_LIBRARY_NAME'] = 'mesa'
        env.pop('VISPY_GL_LIB', None)
    else:
        env.pop('LIBGL_ALWAYS_SOFTWARE', None)
    return env


def _apply_environment(env):
    for key in _ENV_KEYS:
        if key in env:
            os.environ[key] = env[key]
        else:
            os.environ.pop(key, None)


def _cache_path():
    if sys.platform == 'win32':
        base = os.environ.get('LOCALAPPDATA')
        return Path(base) / 'FlatCAM_EVO/graphics.json' if base else None
    if sys.platform == 'darwin':
        return Path.home() / 'Library/Caches/FlatCAM_EVO/graphics.json'
    return Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'FlatCAM_EVO/graphics.json'


def _cache_key():
    frozen = bool(getattr(sys, 'frozen', False))
    appimage = Path(os.environ.get('APPIMAGE', ''))
    use_appimage = sys.platform == 'linux' and frozen and appimage.is_absolute() and appimage.is_file()
    # AppImage mount paths change each launch. The original artifact represents
    # both the executable and bundled code, and changes when either is updated.
    # Only mtime and size count, not the path: a moved drive letter keeps the key.
    filenames = (str(appimage.resolve()),) if use_appimage else (sys.executable, __file__)
    parts = ['graphics-probe-v4', sys.platform, platform.release(), str(frozen)]
    for filename in filenames:
        try:
            stat = Path(filename).stat()
            parts.extend((str(stat.st_mtime_ns), str(stat.st_size)))
        except OSError:
            pass
    for package in ('PyQt6', 'PyQt6-Qt6', 'vispy'):
        try:
            parts.append(importlib.metadata.version(package))
        except importlib.metadata.PackageNotFoundError:
            parts.append('unknown')
    for key in ('QT_QPA_PLATFORM', 'DISPLAY', 'WAYLAND_DISPLAY', 'QT_PLUGIN_PATH',
                'LIBGL_DRIVERS_PATH', 'MESA_LOADER_DRIVER_OVERRIDE', 'DRI_PRIME'):
        value = os.environ.get(key, '')
        if use_appimage and key in ('QT_PLUGIN_PATH', 'LIBGL_DRIVERS_PATH'):
            appdir = os.environ.get('APPDIR')
            if appdir:
                value = value.replace(appdir, '$APPDIR')
        parts.append(value)
    if sys.platform == 'win32':
        parts.append(os.environ.get('SESSIONNAME', ''))
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'HARDWARE\DEVICEMAP\VIDEO') as video:
                index = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(video, index)
                    except OSError:
                        break
                    index += 1
                    parts.extend((name, str(value)))
                    if isinstance(value, str) and value.startswith('\\Registry\\Machine\\'):
                        try:
                            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, value[18:]) as adapter:
                                for field in ('DriverVersion', 'DriverDate', 'Device Description',
                                              'HardwareInformation.AdapterString'):
                                    try:
                                        parts.append(str(winreg.QueryValueEx(adapter, field)[0]))
                                    except OSError:
                                        pass
                        except OSError:
                            pass
        except OSError:
            pass
    elif sys.platform == 'darwin':
        parts.extend((platform.mac_ver()[0], platform.machine()))
    else:
        # Invalidate on driver/kernel/loader changes, not elapsed time.
        for path in (Path('/sys/module/drm/version'), Path('/etc/ld.so.cache'),
                     Path('/etc/X11/xorg.conf')):
            try:
                parts.append(str(path.stat().st_mtime_ns))
            except OSError:
                pass
        for path in sorted(Path('/sys/class/drm').glob('card[0-9]*/device/driver')):
            parts.append(str(path.resolve()))
            try:
                parts.append((path / 'module/version').read_text().strip())
            except OSError:
                pass
    return hashlib.sha256(repr(parts).encode()).hexdigest()


def _read_cache(path):
    """key -> {'backend', 'used'}; anything malformed (also the old single-entry file) is empty."""
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: entry for key, entry in data.items()
            if isinstance(entry, dict) and entry.get('backend') in ('hardware', 'software')
            and isinstance(entry.get('used'), (int, float))}


def invalidate_graphics_cache():
    """Forget the active cached result after normal canvas initialization fails."""
    global _active_cache
    if _active_cache is not None:
        path, key = _active_cache
        entries = _read_cache(path)
        if key in entries:
            del entries[key]
            _write_cache(path, entries)
    _active_cache = None


def _write_cache(path, entries):
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(entries, stream)
        os.replace(temporary, path)
    except OSError:
        pass
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _probe(backend, environment):
    """Run one probe child; a hung driver is killed at the import or the render time limit."""
    try:
        with tempfile.TemporaryDirectory(prefix='flatcam-gl-') as directory:
            result = Path(directory) / 'result.json'
            stage = Path(str(result) + '.stage')
            if getattr(sys, 'frozen', False):
                command = [sys.executable, PROBE_ARG, backend, str(result)]
            else:
                command = [sys.executable, str(Path(__file__).resolve().parents[1] / 'flatcam.py'),
                           PROBE_ARG, backend, str(result)]
            with open(Path(directory) / 'stderr.txt', 'w+b') as errors:
                process = subprocess.Popen(
                    command, env=environment, stdout=subprocess.DEVNULL, stderr=errors,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                started = time.monotonic()
                rendering = None
                while process.poll() is None:
                    now = time.monotonic()
                    if rendering is None and stage.exists():
                        rendering = now
                    if rendering is None and now - started > _IMPORT_TIMEOUT:
                        reason = 'imports'
                    elif rendering is not None and now - rendering > _RENDER_TIMEOUT:
                        reason = 'rendering'
                    else:
                        time.sleep(0.05)
                        continue
                    process.kill()
                    process.wait()
                    return False, 'probe timed out while %s' % reason
                try:
                    # The child writes the file after the render check; a crash after it (Qt/GL teardown
                    # under Xvfb + llvmpipe) does not undo a passed render, so the exit code is not used.
                    data = json.loads(result.read_text(encoding='utf-8'))
                    return data.get('ok') is True, str(data.get('detail', ''))[:500]
                except (OSError, ValueError):
                    errors.seek(0)
                    return False, 'probe exited %s: %s' % (
                        process.returncode, errors.read().decode(errors='replace')[-300:].strip())
    except OSError as error:
        return False, str(error)[:300]


def prepare_graphics(mode, cache_dir, log):
    """Apply a verified backend, without importing QtGui or VisPy in this process.

    cache_dir: folder of graphics.json for a portable copy; None for the per-user cache folder.
    macOS has no software fallback: only the hardware probe runs.
    """
    global _active_cache
    _active_cache = None
    if sys.platform not in ('win32', 'linux', 'darwin'):
        return True
    # a start without a display (QT_QPA_PLATFORM=offscreen or minimal, for checks and automation) has no
    # desktop OpenGL to probe: the start goes on, the canvas draws nothing visible
    qpa = os.environ.get('QT_QPA_PLATFORM', '').split(':')[0].strip().lower()
    if qpa in ('offscreen', 'minimal'):
        log.info('Graphics probe skipped: Qt platform %s has no display', qpa)
        return True
    log.info('VisPy requires OpenGL >= 2.1')
    if mode not in ('hardware', 'software'):
        log.error('Unknown graphics mode: %s', mode)
        return False
    if sys.platform == 'darwin':
        mode = 'hardware'
    path, key = None, None
    try:
        path = Path(cache_dir) / 'graphics.json' if cache_dir else _cache_path()
        key = _cache_key() + ':' + mode
        entries = _read_cache(path) if path else {}
        backend = entries.get(key, {}).get('backend')
        if backend and (mode != 'software' or backend == 'software'):
            _apply_environment(_backend_environment(backend))
            _active_cache = (path, key)
            entries[key]['used'] = time.time()
            _write_cache(path, entries)
            log.info('Graphics selected: %s (cached)',
                     'Software OpenGL' if backend == 'software' else 'Hardware OpenGL')
            return True
    except (OSError, ValueError, RuntimeError):
        pass
    failures = []
    backends = ('software',) if mode == 'software' else ('hardware',) if sys.platform == 'darwin' else (
        'hardware', 'software')
    for backend in backends:
        try:
            env = _backend_environment(backend)
            ok, detail = _probe(backend, env)
        except (OSError, RuntimeError) as error:
            ok, detail = False, str(error)
        if ok:
            _apply_environment(env)
            log.info('Graphics selected: %s%s; %s',
                     'Software OpenGL' if backend == 'software' else 'Hardware OpenGL',
                     ' (fallback: %s)' % '; '.join(failures) if failures else '', detail)
            if path is not None and key is not None:
                entries = _read_cache(path)
                entries[key] = {'backend': backend, 'used': time.time()}
                for old in sorted(entries, key=lambda name: entries[name]['used'])[:-_MAX_ENTRIES]:
                    del entries[old]
                _write_cache(path, entries)
                _active_cache = (path, key)
            return True
        failures.append('%s: %s' % (backend, detail))
    log.error('Graphics unavailable; %s', '; '.join(failures))
    return False


def _validate_context(version, renderer, is_es, backend):
    match = re.search(r'(\d+)\.(\d+)', version)
    if is_es or 'opengl es' in version.lower():
        raise RuntimeError('desktop OpenGL required; got %s' % version)
    if not match or tuple(map(int, match.groups())) < (2, 1):
        raise RuntimeError('OpenGL version %s' % version)
    software = any(name in renderer.lower() for name in ('llvmpipe', 'softpipe', 'swrast', 'software rasterizer',
                                                        'gdi generic', 'apple software renderer'))
    # macOS has no other backend to fall back to: a software renderer is accepted so the app still starts.
    if backend == 'hardware' and software and sys.platform != 'darwin':
        raise RuntimeError('hardware candidate uses Software OpenGL: %s' % renderer)
    if backend == 'software' and not any(name in renderer.lower() for name in ('llvmpipe', 'softpipe')):
        raise RuntimeError('software renderer not active: %s' % renderer)


def _render_probe(backend):
    os.environ['FLATCAM_GL_DEBUG'] = '1'
    from PyQt6 import QtCore, QtWidgets
    from vispy import app, gloo
    app.use_app('pyqt6')
    from appGUI.VisPyPatches import apply_patches
    apply_patches()
    from appGUI.VisPyCanvas import VisPyCanvas
    from appGUI.VisPyVisuals import ShapeCollection
    from shapely.geometry import Polygon
    import numpy as np
    if _stage_file is not None:
        try:
            _stage_file.write_text('render', encoding='utf-8')
        except OSError:
            pass

    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    canvas = VisPyCanvas()
    try:
        canvas.size = (160, 160)
        canvas.native.setAttribute(QtCore.Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        canvas.view.bgcolor = 'black'
        canvas.view.camera.rect = (0, 0, 10, 10)
        shapes = ShapeCollection(parent=canvas.view.scene, layers=3, linewidth=3,
                                 pool=None, fcoptions={'global_graphic_engine_3d_no_mp': True})
        shapes.add(shape=Polygon([(2, 2), (8, 2), (8, 8), (2, 8)]),
                   color='#FF0000FF', face_color='#00FF00FF')
        shapes.redraw([])
        canvas.native.show()
        for _ in range(3):
            application.processEvents()
        image = canvas.native.grabFramebuffer()
        canvas.native.makeCurrent()
        version = str(gloo.gl.glGetParameter(gloo.gl.GL_VERSION))
        renderer = str(gloo.gl.glGetParameter(gloo.gl.GL_RENDERER))
        _validate_context(version, renderer, canvas.native.context().isOpenGLES(), backend)
        image = image.convertToFormat(image.Format.Format_RGBA8888)
        pointer = image.bits()
        pointer.setsize(image.sizeInBytes())
        pixels = np.frombuffer(pointer, np.uint8).reshape(image.height(), image.bytesPerLine())
        pixels = pixels[:, :image.width() * 4].reshape(-1, 4)
        red = (pixels[:, 0] > 180) & (pixels[:, 1] < 70) & (pixels[:, 2] < 70)
        green = (pixels[:, 1] > 180) & (pixels[:, 0] < 70) & (pixels[:, 2] < 70)
        if red.sum() < 10 or green.sum() < 100:
            raise RuntimeError('framebuffer missing shape: fill=%s outline=%s' % (green.sum(), red.sum()))
        return '%s; OpenGL %s; fill=%s outline=%s' % (renderer, version, green.sum(), red.sum())
    finally:
        canvas.close()


def run_graphics_probe():
    """Private launcher dispatch: PROBE_ARG backend result-file; integer exit code."""
    global _stage_file
    result = None
    try:
        index = sys.argv.index(PROBE_ARG)
        backend, filename = sys.argv[index + 1:index + 3]
        result = Path(filename)
        _stage_file = Path(filename + '.stage')
        if backend not in ('hardware', 'software'):
            raise ValueError('invalid probe backend')
        if sys.platform == 'win32':
            import ctypes
            ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)
        _apply_environment(_backend_environment(backend))
        detail = _render_probe(backend)
        data, status = {'ok': True, 'detail': detail}, 0
    except Exception as error:
        data, status = {'ok': False, 'detail': '%s: %s' % (type(error).__name__, error)}, 1
    if result is not None:
        try:
            result.write_text(json.dumps(data), encoding='utf-8')
        except OSError:
            return 1
    if sys.stdout is not None:
        try:
            print(json.dumps(data), flush=True)
        except (OSError, ValueError):
            pass
    return status


if __name__ == '__main__':
    raise SystemExit(run_graphics_probe())
