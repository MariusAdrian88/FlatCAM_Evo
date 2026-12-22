
import sys
import os

# The environment FlatCAM was started with. The system shell terminal starts its programs from this copy
# (cleaned of bundle paths), so the variables set below and by Qt do not leak into them.
sys.flatcam_startup_environ = dict(os.environ)

import locale
import traceback
from datetime import datetime
import warnings
import logging

from multiprocessing import freeze_support
from appCommon.DataPath import default_data_path
from appCommon.Logging import configure_logging, flush_logging, stop_pool_logging

# A pool child (spawn runs this file again as __mp_main__; a frozen build runs it as __main__ with
# --multiprocessing-fork) does Shapely and triangulation work on one thread.
# This must come before any numpy import: OpenBLAS reserves buffers for every CPU otherwise.
if __name__ == '__mp_main__' or '--multiprocessing-fork' in sys.argv:
    for _name in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
        os.environ.setdefault(_name, '1')

# The heavy imports (Qt, appMain) are in the __main__ block below, so a pool child does not load the whole application.

MIN_VERSION_MAJOR = 3
MIN_VERSION_MINOR = 10

warnings.filterwarnings(
    "ignore",
    message="'__version__' is deprecated and slated for removal in Python 3.20",
    category=DeprecationWarning,
    module=r"OpenGL\.raw\.GL\._types",
)


def debug_trace():
    """
    Set a tracepoint in the Python debugger that works with Qt
    :return: None
    """
    from PyQt6.QtCore import pyqtRemoveInputHook
    # from pdb import set_trace
    pyqtRemoveInputHook()
    # set_trace()


def _shutdown_message_handler(message_type, context, message):
    from PyQt6 import QtCore
    if message.startswith('QThreadStorage: entry ') and ' destroyed before end of thread ' in message:
        return
    # the views and their selection models are destroyed after their models on exit; the selection is a no-op then
    if message.startswith('QItemSelectionModel: Selecting when no model has been set'):
        return

    prefixes = {
        QtCore.QtMsgType.QtDebugMsg: 'DEBUG',
        QtCore.QtMsgType.QtInfoMsg: 'INFO',
        QtCore.QtMsgType.QtWarningMsg: 'WARNING',
        QtCore.QtMsgType.QtCriticalMsg: 'CRITICAL',
        QtCore.QtMsgType.QtFatalMsg: 'FATAL'
    }
    prefix = prefixes.get(message_type, 'WARNING')
    sys.stderr.write('%s: %s\n' % (prefix, message))


def _install_shutdown_message_handler():
    from PyQt6 import QtCore
    QtCore.qInstallMessageHandler(_shutdown_message_handler)


def stop_mcp_servers():
    """Stop the MCP server. True when one was running."""
    # only a loaded module can have a server; an import of it during a crash is not safe
    server = sys.modules.get('appMCP.Server')
    return server is not None and server.stop_servers()


def critical_error_box(details, box_class):
    """Stop the MCP server, then show the error. True for "Quit", False for "Return"."""
    # first the server: the box runs an event loop, so the AI could still change the project
    stopped = stop_mcp_servers()

    from PyQt6 import QtGui, QtWidgets
    msgbox = box_class()
    displayed_msg = "The application encountered a critical error and it will close.\n"\
                    "Please report this error to the developers."
    title = "Critical Error"
    msgbox.setWindowTitle(title)  # taskbar still shows it
    ic = QtGui.QIcon()
    ic.addPixmap(QtGui.QPixmap("assets/resources/warning.png"), QtGui.QIcon.Mode.Normal)
    msgbox.setWindowIcon(ic)
    text = '<b>%s</b>' % displayed_msg
    if stopped:
        text += '<br>The MCP server was stopped. You can start it again in Plugins > Automation.'
    msgbox.setText(text)
    msgbox.setDetailedText(details)
    msgbox.setIcon(QtWidgets.QMessageBox.Icon.Critical)

    bt_yes = msgbox.addButton("Quit", QtWidgets.QMessageBox.ButtonRole.YesRole)
    msgbox.addButton("Return", QtWidgets.QMessageBox.ButtonRole.NoRole)

    msgbox.setDefaultButton(bt_yes)
    # msgbox.setTextFormat(Qt.TextFormat.RichText)
    # the box can be the last window on screen (only Welcome is open): its close must not end the application
    app = QtWidgets.QApplication.instance()
    quit_on_close = app.quitOnLastWindowClosed()
    app.setQuitOnLastWindowClosed(False)
    try:
        msgbox.exec()
    finally:
        app.setQuitOnLastWindowClosed(quit_on_close)
    return msgbox.clickedButton() == bt_yes


if __name__ == '__main__':
    # All X11 calling should be thread safe otherwise we have strange issues
    # QtCore.QCoreApplication.setAttribute(QtCore.Qt.AA_X11InitThreads)
    # NOTE: Never talk to the GUI from threads! This is why I commented the above.
    freeze_support()

    # the MCP server of an AI client; it needs no window and runs beside an open FlatCAM
    if sys.argv[1:] == ['--mcp']:
        from appCommon.DataPath import mcp_session_dir
        from appMCP.Bridge import run
        sys.exit(run(sys.stdin, sys.stdout, mcp_session_dir()))

    from appCommon.GraphicsRuntime import PROBE_ARG, run_graphics_probe
    from appCommon.LinuxRuntime import prepare_environment
    prepare_environment(os.environ, sys.platform, getattr(sys, 'frozen', False), os.path.dirname(sys.executable))
    if (len(sys.argv) == 4 and sys.argv[1] == PROBE_ARG and
            sys.argv[2] in ('hardware', 'software') and sys.argv[3]):
        status = run_graphics_probe()
        if sys.stderr is not None:
            sys.stderr.flush()
        # No interpreter teardown: Qt/GL cleanup of the probe canvas can crash (Xvfb + llvmpipe).
        os._exit(status)

    configure_logging(default_data_path(), headless=True)
    log = logging.getLogger('base')
    _bootstrap_excepthook = sys.excepthook

    def bootstrap_excepthook(exc_type, exc_value, exc_tb):
        if exc_type != KeyboardInterrupt:
            log.critical("Unhandled startup exception", exc_info=(exc_type, exc_value, exc_tb))
            flush_logging()
        _bootstrap_excepthook(exc_type, exc_value, exc_tb)

    sys.excepthook = bootstrap_excepthook

    from appCommon.LinuxRuntime import check_qt_cpu
    check_qt_cpu()

    # Match App's getopt rules, including abbreviated long options and stopping at the first file.
    # App still owns validation/help; these paths must not need a graphics probe.
    import getopt
    try:
        # Finder on old macOS adds a -psn_0_<n> process serial number argument
        _options, _args = getopt.getopt(
            [arg for arg in sys.argv[1:] if not arg.startswith('-psn_')], "h:", ["shellfile=", "shellvar=", "command=", "headless", "multiprocessing-fork="]
        )
        _gui_launch = not any(option in ('-h', '--headless', '--multiprocessing-fork')
                              for option, value in _options)
    except getopt.GetoptError:
        _gui_launch = False

    if _gui_launch and sys.platform in ('win32', 'darwin', 'linux'):
        from appCommon.DataPath import read_graphics_mode, is_portable
        from appCommon.GraphicsRuntime import prepare_graphics
        # A portable copy keeps the probe result beside its settings
        if not prepare_graphics(read_graphics_mode(default_data_path()),
                                default_data_path() if is_portable() else None, log):
            message = "FlatCAM EVO could not start its OpenGL canvas (OpenGL 2.1 or newer is required).\n"
            if sys.platform == 'win32':
                message += (
                    "Update your graphics driver and check the remote desktop/VM graphics settings. "
                    "If the problem stays, reinstall FlatCAM EVO (the bundled software renderer "
                    "opengl32sw.dll may be missing). See the application log for details."
                )
            elif sys.platform == 'darwin':
                message += "Update macOS and see the application log for details."
            else:
                message += (
                    "Update your graphics driver or install Mesa (the software OpenGL renderer, llvmpipe), "
                    "and check the remote desktop/VM settings. See the application log for details."
                )
            log.error(message)
            flush_logging()
            if sys.stderr is not None:
                print(message, file=sys.stderr, flush=True)
            # Do not create QApplication just to report a missing display or broken driver.
            if sys.platform in ('win32', 'darwin') or os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'):
                try:
                    import tkinter as tk
                    from tkinter import messagebox
                    _error_root = tk.Tk()
                    _error_root.withdraw()
                    try:
                        messagebox.showerror('FlatCAM EVO - Graphics unavailable', message, parent=_error_root)
                    finally:
                        _error_root.destroy()
                except Exception:
                    pass
            sys.exit(1)

    from PyQt6 import QtWidgets, QtGui, QtCore
    from PyQt6.QtCore import QSettings, QTimer
    from appMain import App
    from appParsers.clipper_fuse import remove_folder
    from appGUI import VisPyPatches
    from appGUI.GUIElements import FCMessageBox

    major_v = sys.version_info.major
    minor_v = sys.version_info.minor

    v_msg = "FlatCAM Evo needs Python %s.%s or newer, this is Python %s.%s" % (
        MIN_VERSION_MAJOR, MIN_VERSION_MINOR, str(major_v), str(minor_v))

    # Supported Python version is >= 3.10
    if (major_v, minor_v) < (MIN_VERSION_MAJOR, MIN_VERSION_MINOR):
        log.error(v_msg)
        flush_logging()

        # if minor_v >= 8:
        #     os._exit(0)
        # else:
        #     sys.exit(0)
        sys.exit(0)

    debug_trace()
    VisPyPatches.apply_patches()

    def excepthook(exc_type, exc_value, exc_tb):
        # The machine stops only when the application ends: an error in a GUI slot does not stop a running job.
        # The headless run ends here; the GUI ends with QApplication.quit(), and aboutToQuit runs MachineSafety.stop_all().
        if App.cmd_line_headless:
            # first the machine: stop the motion, the spindle and the outputs of the connected controllers
            from appCommon import MachineSafety
            MachineSafety.stop_all()
            # no window for a message box: the traceback goes to stderr and the run ends with exit code 1
            log.critical("Unhandled headless exception", exc_info=(exc_type, exc_value, exc_tb))
            flush_logging()
            sys.stderr.flush()
            os._exit(1)
        msg = '%s\n' % str(datetime.today())
        if exc_type != KeyboardInterrupt:
            msg += "".join(traceback.format_exception(exc_type, exc_value, exc_tb))

            log.critical("Unhandled application exception", exc_info=(exc_type, exc_value, exc_tb))
            flush_logging()

            # show the message
            try:
                # Quit ends the application; Return lets it (and a running job) continue
                if critical_error_box(msg, FCMessageBox):
                    # stop the machine now: a window can refuse the close (an updater or a save is active)
                    from appCommon import MachineSafety
                    MachineSafety.stop_all()
                    QtWidgets.QApplication.quit()
            except Exception:
                QtWidgets.QApplication.quit()
        else:
            QtWidgets.QApplication.quit()
        # or QtWidgets.QApplication.exit(0)

    sys.excepthook = excepthook

    if App.cmd_line_headless:
        # no display and no GPU: Qt draws nothing and needs no X11, Wayland or Windows desktop
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        if sys.platform == 'win32':
            # the offscreen platform does not know the Windows fonts ("QFontDatabase: Cannot find font directory")
            os.environ.setdefault('QT_QPA_FONTDIR', os.path.join(os.environ.get('WINDIR', 'C:\\Windows'), 'Fonts'))
        from appCommon.Headless import quiet_logs, headless_qt_message_handler
        quiet_logs()
        # the Qt warnings are about widgets nobody sees; only the critical and fatal messages reach stderr
        QtCore.qInstallMessageHandler(headless_qt_message_handler)

    if sys.platform == 'win32' and not getattr(sys, 'frozen', False):
        # Started by pythonw.exe (a double click on an associated file), the window got the taskbar button of
        # pythonw.exe, without the FlatCAM icon. An own AppUserModelID gives it a FlatCAM button with the window icon.
        # Not for FlatCAM.exe: it has the icon, and the ID would split a pinned shortcut from the running window.
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('FlatCAM.EVO')
        except (AttributeError, OSError):
            pass

    app = QtWidgets.QApplication(sys.argv)
    if App.cmd_line_headless and os.environ.get('FLATCAM_RELEASE_PDF_SMOKE') == '1':
        from appCommon.ReleaseSmoke import pdf_runtime_smoke
        pdf_runtime_smoke(app)
    if App.cmd_line_headless and os.environ.get('FLATCAM_RELEASE_VIRTUAL_SMOKE') == '1':
        from appCommon.ReleaseSmoke import virtual_controller_smoke
        virtual_controller_smoke()
    if App.cmd_line_headless and os.environ.get('FLATCAM_RELEASE_TERMINAL_SMOKE') == '1':
        from appCommon.ReleaseSmoke import terminal_smoke
        terminal_smoke()
    # Qt takes the LC_NUMERIC of the system on Unix; C libraries (protobuf, OR-Tools) then fail on a decimal comma.
    # The pool is made later, so its children get "C" too. RouteSolver.solve_route resets it again for other paths.
    locale.setlocale(locale.LC_NUMERIC, "C")
    app.aboutToQuit.connect(_install_shutdown_message_handler)

    # The listener for the files of a second launch starts here, before the App is built: files opened together in the
    # Explorer start several processes at once and only one of them keeps the window. The others hand their files to
    # it and end here. The files that arrive while the App is starting are kept until it is ready.
    # The options (--shellfile, --command, --shellvar) belong to this process: they start a new one.
    launch_server = None
    no_answer = False
    if not App.cmd_line_headless:
        from appCommon.SingleInstance import start_listening, send_to_running
        launch_server, listening = start_listening(app)
        if (not listening and App.args and not App.cmd_line_shellfile and not App.cmd_line_command and
                not App.cmd_line_shellvar):
            from appCommon.StartDir import absolute_paths
            if send_to_running(absolute_paths(App.args)):
                os._exit(0)
            # no answer: the files are not lost, this launch opens them itself
            sys.stderr.write("The open FlatCAM window did not answer: the files open in this one.\n")
            no_answer = True

    # apply style
    settings = QSettings("Open Source", "FlatCAM_EVO")
    styles = QtWidgets.QStyleFactory.keys()
    style = app.style().objectName()
    if settings.contains("style"):
        saved_style = settings.value('style', type=str)
        # Older versions stored a position in Qt's platform-dependent style list.
        try:
            idx = int(saved_style)
        except ValueError:
            style = next((name for name in styles if name.lower() == saved_style.lower()), style)
        else:
            if 0 <= idx < len(styles):
                style = styles[idx]
        app.setStyle(style)
        settings.setValue('style', style)
    # Application stylesheets wrap QStyle and hide its objectName().
    app.setProperty('flatcam_style', style)

    if settings.contains("font_size"):
        font_size = int(settings.value("font_size", type=str))      # noqa
        font = QtGui.QFont()
        font.setPointSize(font_size)
        app.setFont(font)

    fc = App(qapp=app, launch_server=launch_server)

    if fc.headless:
        from appCommon.Headless import HeadlessRunner
        status = HeadlessRunner(fc).run()
        remove_folder()
        os._exit(status)

    if no_answer:
        # the user sees that this is a second window: the open one did not answer
        import builtins
        _ = builtins.__dict__.get('_', lambda text: text)
        QTimer.singleShot(0, lambda: fc.inform.emit(
            '[WARNING_NOTCL] %s' % _("The open FlatCAM window did not answer. The files open in this new window.")))

    # interrupt the Qt loop such that Python events have a chance to be responsive
    timer = QTimer()
    timer.timeout.connect(lambda: None)
    timer.start(100)

    # Use os._exit() after the event loop ends to avoid Python GC destroying
    # Qt/VisPy C++ objects in unpredictable order, which causes 0xC0000005 on Windows.
    # All important cleanup (preferences, threads, pool) is done in quit_application().
    ret = app.exec()
    # Quit from the uncaught-exception dialog also bypasses quit_application().
    try:
        fc.pool.terminate()
        fc.pool.join()
    except (ValueError, AttributeError):
        pass
    stop_pool_logging()
    remove_folder()
    os._exit(ret)
