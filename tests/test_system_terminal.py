import os
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PyQt6 import QtCore, QtGui, QtWidgets

from appPlugins.ToolShell import FCShell
from appPlugins.ToolShell.SystemTerminal import SystemTerminal


@pytest.fixture
def terminal():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    widget = SystemTerminal()
    widget.resize(820, 400)
    widget.show()
    app.processEvents()
    yield widget
    widget.shutdown()
    widget.close()


def test_full_screen_output_and_keyboard(terminal):
    from appPlugins.ToolShell.TerminalScreen import TerminalScreen

    sent = []
    terminal.screen = screen = TerminalScreen(91, 34, sent.append)
    screen.feed("shell\x1b[?1049h\x1b[?4m\x1b[31m界!\x1b[6n\x1b[?1h\x1b]11;")
    screen.feed("?\x1b\\")
    assert screen.display[0].startswith("界!")
    screen.resize(15, 199)
    assert screen.display[0].startswith("界!")
    assert screen.buffer[0][0].fg == "red"
    assert sent == ["\x1b[1;4R", "\x1b]11;rgb:1818/1818/1818\x1b\\"]
    event = QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, QtCore.Qt.Key.Key_Up,
                            QtCore.Qt.KeyboardModifier.NoModifier)
    terminal.keyPressEvent(event)
    assert sent[-1] == "\x1bOA"
    screen.feed("\x1b[?9001h")
    terminal.keyPressEvent(event)
    assert sent[-1] == "\x1b[A"
    terminal.process = object()  # a running shell: Return is sent, not a restart
    for key, mods, expected in ((QtCore.Qt.Key.Key_Return, QtCore.Qt.KeyboardModifier.ShiftModifier, "\x1b\r"),
                                (QtCore.Qt.Key.Key_Enter, QtCore.Qt.KeyboardModifier.ShiftModifier, "\x1b\r"),
                                (QtCore.Qt.Key.Key_Return, QtCore.Qt.KeyboardModifier.NoModifier, "\r")):
        terminal.keyPressEvent(QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, key, mods))
        assert sent[-1] == expected
    fixed = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont).family()
    assert terminal.font().family() in ("JetBrains Mono", "Cascadia Mono", "Consolas", "DejaVu Sans Mono",
                                        "Ubuntu Mono", "Menlo", "SF Mono", fixed)
    assert terminal.font().pointSize() == 10
    screen.feed("\x1b[?1049l!")
    assert screen.display[0].startswith("shell!")
    screen.feed("\x1b[38:2::100:20:30;48:2:1:2:3mX")
    assert screen.buffer[0][6].fg == "64141e"
    assert screen.buffer[0][6].bg == "010203"
    bar = terminal.scrollbar.geometry()  # on the right edge, full height
    assert (bar.right() + 1, bar.y(), bar.height()) == (terminal.width(), 0, terminal.height())


def test_interactive_shell_restart(terminal):
    def wait_for(predicate):
        deadline = time.monotonic() + 15
        while not predicate():
            QtWidgets.QApplication.processEvents()
            assert time.monotonic() < deadline, terminal.screen.display
            time.sleep(0.01)

    terminal.start()
    assert terminal.is_running(), terminal.error
    terminal.start()
    command = "Write-Output (23456 + 12345)" if os.name == "nt" else "echo $((23456 + 12345))"
    terminal.screen.send(command + "\r")
    wait_for(lambda: "35801" in "".join(terminal.screen.display))
    terminal.resize(640, 320)
    terminal.screen.send("exit\r")
    wait_for(lambda: not terminal.is_running())
    terminal.start()
    assert terminal.is_running()
    terminal.shutdown()
    assert not terminal.is_running()


def test_mouse_reporting_and_wheel(terminal):
    from appPlugins.ToolShell.TerminalScreen import TerminalScreen

    class Pipe:
        def __init__(self):
            self.sent = []

        def write(self, text):
            self.sent.append(text)

        def running(self):
            return True

    terminal.process = pipe = Pipe()
    terminal.screen = screen = TerminalScreen(80, 24, pipe.sent.append)
    screen.feed("\r\n".join(str(n) for n in range(100)))
    Qt = QtCore.Qt
    point = QtCore.QPointF(2.5 * terminal.cell_width, 1.5 * terminal.cell_height)

    def mouse(kind, button=Qt.MouseButton.LeftButton, mods=Qt.KeyboardModifier.NoModifier):
        kinds = QtCore.QEvent.Type
        buttons = button if kind != kinds.MouseButtonRelease else Qt.MouseButton.NoButton
        return QtGui.QMouseEvent(kind, point, point, button, buttons, mods)

    def wheel(delta, mods=Qt.KeyboardModifier.NoModifier):
        return QtGui.QWheelEvent(point, point, QtCore.QPoint(), QtCore.QPoint(0, delta),
                                 Qt.MouseButton.NoButton, mods, Qt.ScrollPhase.NoScrollPhase, False)

    # Primary screen without tracking: touchpad deltas accumulate in both directions.
    terminal.wheelEvent(wheel(60))
    assert terminal.offset == 0
    terminal.wheelEvent(wheel(60))
    assert terminal.offset == 3
    terminal.wheelEvent(wheel(-60))
    assert terminal.offset == 3
    terminal.wheelEvent(wheel(-60))
    assert terminal.offset == 0
    assert pipe.sent == []

    screen.feed("\x1b[?1000h\x1b[?1006h")
    kinds = QtCore.QEvent.Type
    terminal.mousePressEvent(mouse(kinds.MouseButtonPress))
    terminal.mouseReleaseEvent(mouse(kinds.MouseButtonRelease))
    terminal.wheelEvent(wheel(120))
    terminal.wheelEvent(wheel(-120))
    assert pipe.sent == ["\x1b[<0;3;2M", "\x1b[<0;3;2m", "\x1b[<64;3;2M", "\x1b[<65;3;2M"]
    assert terminal.selection is None
    terminal.mousePressEvent(mouse(kinds.MouseButtonPress, mods=Qt.KeyboardModifier.ShiftModifier))
    assert len(pipe.sent) == 4 and terminal.selection is not None


def test_shell_environment_drops_bundle_variables(monkeypatch, tmp_path):
    import sys

    from appPlugins.ToolShell.TerminalProcess import shell_environment

    bundle = str(tmp_path / "bundle")
    other = str(tmp_path / "system")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", bundle, raising=False)
    base = {
        "PATH": os.pathsep.join([bundle + os.sep + "bin", other, bundle]),
        "LD_LIBRARY_PATH": bundle + os.sep + "lib",
        "LD_LIBRARY_PATH_ORIG": other + os.sep + "lib",
        "PYTHONHOME": bundle,
        "TCL_LIBRARY": other + os.sep + "tcl",
        "APPDIR": bundle,
        "HOME": other,
    }
    env = shell_environment(base)
    assert env["PATH"] == other
    assert env["LD_LIBRARY_PATH"] == other + os.sep + "lib"
    assert "LD_LIBRARY_PATH_ORIG" not in env and "PYTHONHOME" not in env and "APPDIR" not in env
    assert env["TCL_LIBRARY"] == other + os.sep + "tcl" and env["HOME"] == other
    assert base["PYTHONHOME"] == bundle


def test_shell_shutdown_reaps_background_job(monkeypatch, tmp_path):
    import re

    from appPlugins.ToolShell.TerminalProcess import UnixTerminal, WindowsTerminal

    if os.name == "nt":
        import _winapi

        shell = WindowsTerminal(200, 24)
        command = ("$job = Start-Process (Get-Process -Id $PID).Path -NoNewWindow -PassThru "
                   "-ArgumentList '-NoProfile -Command Start-Sleep 10'; \"job:$($job.Id)\"\r")
    else:
        monkeypatch.setenv("SHELL", "/bin/bash")
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("HISTFILE", os.devnull)
        shell = UnixTerminal(80, 24)
        command = "sh -c 'trap \"\" HUP; echo job:$$; exec sleep 5' &\r"
    try:
        shell.write(command)
        output = ""
        deadline = time.monotonic() + 10
        while not (match := re.search(r"job:(\d+)\D", output)):
            output += shell.read()
            assert time.monotonic() < deadline, output
            time.sleep(0.01)
        child = int(match.group(1))
        if os.name == "nt":
            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, child)
            before_shutdown = _winapi.WaitForSingleObject(handle, 0)
    finally:
        shell.close()
    if os.name == "nt":
        try:
            assert before_shutdown == _winapi.WAIT_TIMEOUT
            assert _winapi.WaitForSingleObject(handle, 1000) == _winapi.WAIT_OBJECT_0
        finally:
            _winapi.CloseHandle(handle)
        return
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return
        time.sleep(0.01)
    pytest.fail("Background job survived the shell")


# ==============================================================================================================
# System Shell tab inside the TCL Shell dock: lazy native terminal, Tcl page stays the default
# ==============================================================================================================

class _StubSystemTerminal(QtWidgets.QWidget):
    """Stand-in for appPlugins.ToolShell.SystemTerminal.SystemTerminal (parent=None), start/is_running/shutdown."""

    instances = []

    def __init__(self, parent=None, app=None):
        super().__init__(parent)
        self.start_calls = 0
        self.shutdown_calls = 0
        self._running = False
        type(self).instances.append(self)

    def start(self):
        self.start_calls += 1
        self.pid = 1000 + self.start_calls      # a new process per start
        self.start_width = self.width()         # the real terminal sizes the shell process from its width here
        self._running = True

    def is_running(self):
        return self._running

    def shutdown(self):
        self.shutdown_calls += 1
        self._running = False


@pytest.fixture
def shell_dock(monkeypatch):
    import sys as _sys
    import types as _types
    from appGUI.DockTabs import DockTabs
    from appGUI.GUIElements import FCDock
    from appPlugins.ToolShell.SystemShellPage import SystemShellPage

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    qapp.processEvents()                                   # flush deferred deletions from earlier tests first
    _StubSystemTerminal.instances.clear()
    module = _types.ModuleType('appPlugins.ToolShell.SystemTerminal')
    module.SystemTerminal = _StubSystemTerminal
    monkeypatch.setitem(_sys.modules, 'appPlugins.ToolShell.SystemTerminal', module)

    window = QtWidgets.QMainWindow()
    window.setDockOptions(QtWidgets.QMainWindow.DockOption.AnimatedDocks |
                          QtWidgets.QMainWindow.DockOption.AllowTabbedDocks |
                          QtWidgets.QMainWindow.DockOption.AllowNestedDocks |
                          QtWidgets.QMainWindow.DockOption.GroupedDragging)
    dock = FCDock('TCL Shell', close_callback=lambda: None)
    dock.setObjectName('Shell_DockWidget')
    window.addDockWidget(QtCore.Qt.DockWidgetArea.BottomDockWidgetArea, dock)
    tabs = DockTabs(window, dock)
    app = SimpleNamespace(ui=SimpleNamespace(shell_dock=dock, dock_tabs=tabs), headless=False, log=Mock())
    page = SystemShellPage(app)
    system_dock = tabs.add('SystemShell_DockWidget', 'System Shell', page)
    page.bind(system_dock)
    app.ui.system_shell_page = page
    app.ui.system_shell_dock = system_dock
    shells = []

    def make():
        shell = FCShell.__new__(FCShell)       # no TermWidget/Tcl init: only the dock machinery is under test
        QtWidgets.QWidget.__init__(shell)
        shell.app = app
        shell._edit = QtWidgets.QLineEdit(shell)
        dock.setWidget(shell)
        shells.append(shell)
        return shell

    yield SimpleNamespace(qapp=qapp, window=window, dock=dock, app=app, make=make, tabs=tabs, page=page,
                          system_dock=system_dock)
    page.shutdown()
    window.close()
    window.deleteLater()
    qapp.processEvents()
    qapp.processEvents()                                   # deletions scheduled by the first round


def test_dock_close_sends_the_dock_to_the_bottom_and_title_bars_follow(shell_dock):
    window, home, tabs, dock, qapp = (shell_dock.window, shell_dock.dock, shell_dock.tabs, shell_dock.system_dock,
                                      shell_dock.qapp)
    bottom, right = QtCore.Qt.DockWidgetArea.BottomDockWidgetArea, QtCore.Qt.DockWidgetArea.RightDockWidgetArea
    window.show()
    qapp.processEvents()
    qapp.processEvents()

    def bar_shown(d):
        return d.titleBarWidget() is None

    assert not bar_shown(home) and not bar_shown(dock)     # tabs at the bottom: the tab is the handle, no title bar
    dock.close()                                           # at the bottom: the close does nothing
    home.close()
    qapp.processEvents()
    assert home.isVisible() and dock.isVisible() and dock in window.tabifiedDockWidgets(home)

    # a tab dragged out floats with its own title bar from the start: the native frame (and its theme, on every
    # platform) is made when the window is created, a bar added later gets a frame without the theme
    from PyQt6 import QtTest
    floated = []

    class BecomesWindow(QtCore.QObject):                   # installed last: it sees the dock before DockTabs does
        def eventFilter(self, watched, event):
            if event.type() == QtCore.QEvent.Type.WinIdChange and watched.isWindow():   # its native window is made
                floated.append((True, watched.titleBarWidget() is None))
            return False

    watcher = BecomesWindow(dock)
    dock.installEventFilter(watcher)
    tab_bar = next(b for b in window.findChildren(QtWidgets.QTabBar) if b.isVisible() and b.count() == 2)
    start = tab_bar.tabRect([tab_bar.tabText(i) for i in range(2)].index('System Shell')).center()
    QtTest.QTest.mousePress(tab_bar, QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier, start)
    for step in range(1, 20):
        QtTest.QTest.mouseMove(tab_bar, start + QtCore.QPoint(0, -20 * step))
        qapp.processEvents()
    QtTest.QTest.mouseRelease(tab_bar, QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier,
                              start + QtCore.QPoint(0, -380))
    qapp.processEvents()
    qapp.processEvents()
    assert dock.isFloating() and floated and floated[0] == (True, True) and bar_shown(dock)
    dock.removeEventFilter(watcher)
    dock.close()                                         # back as a tab at the bottom
    qapp.processEvents()
    qapp.processEvents()
    assert dock in window.tabifiedDockWidgets(home) and not bar_shown(dock)

    dock.setFloating(True)                                 # floating: title bar back at once (no event round needed),
    assert bar_shown(dock)                                 # else a window with no handle cannot move or close
    qapp.processEvents()
    qapp.processEvents()                                   # the title bar update runs after the dock signals
    import sys
    if sys.platform == 'win32':                            # the native frame keeps the dark frame of the Windows theme
        import ctypes
        flag = ctypes.c_int(-1)
        ctypes.windll.dwmapi.DwmGetWindowAttribute(ctypes.c_void_p(int(dock.winId())), 20, ctypes.byref(flag),
                                                   ctypes.sizeof(flag))
        assert flag.value == int(qapp.styleHints().colorScheme() == QtCore.Qt.ColorScheme.Dark)
    assert bar_shown(dock) and bar_shown(home)             # home is alone at the bottom: it keeps its bar to drag
    dock.close()
    qapp.processEvents()
    qapp.processEvents()
    assert dock.isVisible() and not dock.isFloating() and dock in window.tabifiedDockWidgets(home)
    assert not bar_shown(dock) and not bar_shown(home)

    window.addDockWidget(right, home)                      # home at another edge, alone: close joins the System Shell
    qapp.processEvents()
    home.close()
    qapp.processEvents()
    qapp.processEvents()
    assert window.dockWidgetArea(home) == bottom and home in window.tabifiedDockWidgets(dock)

    window.addDockWidget(right, home)                      # bottom empty: the closed dock goes there alone
    window.addDockWidget(right, dock)
    window.tabifyDockWidget(home, dock)
    qapp.processEvents()
    dock.close()
    qapp.processEvents()
    qapp.processEvents()
    assert window.dockWidgetArea(dock) == bottom and dock.isVisible() and bar_shown(dock)


def test_saved_layouts_regroup_old_and_split_states(shell_dock):
    window, tabs, system_dock = shell_dock.window, shell_dock.tabs, shell_dock.system_dock
    window.show()
    shell_dock.qapp.processEvents()
    only_home = QtCore.QByteArray(window.saveState(0))      # the System Shell tab never saved: restore knows only home

    window.addDockWidget(QtCore.Qt.DockWidgetArea.RightDockWidgetArea, system_dock)   # System Shell docked elsewhere
    split_state = QtCore.QByteArray(window.saveState(0))
    for state in (split_state, only_home):
        window.removeDockWidget(system_dock)
        window.addDockWidget(QtCore.Qt.DockWidgetArea.LeftDockWidgetArea, system_dock)
        window.restoreState(state, 0)
        tabs.regroup()
        assert tabs.in_home_group(system_dock)

    tabs.regroup()
    tabs.set_group_visible(False)                           # shell hidden at startup, then the saved layout restore
    window.restoreState(split_state, 0)
    tabs.regroup()
    tabs.set_group_visible(True)
    shell_dock.qapp.processEvents()
    assert system_dock in window.tabifiedDockWidgets(shell_dock.dock)


def test_messages_page_shows_the_tcl_shell_view_without_a_command_line(capsys):
    from appGUI.MessagesPage import MessagesPage

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    app = SimpleNamespace(ui=SimpleNamespace(), headless=False, headless_console=False, version='1.0')
    page = MessagesPage(app)
    page.show()
    qapp.processEvents()

    page.append_output('[log] plain <b>line</b>\n')
    page.append_error('[ERROR_NOTCL] broken\n')
    page.append_warning('[WARNING] careful\n')
    page.append_success('[success] done\n')
    page.append_selected('[selected] <span style="color:green;">Top Layer</span> selected\n')
    text = page.browser().toPlainText()
    for expected in ('plain <b>line</b>', '[ERROR] broken', 'careful', '[SUCCESS] done'):
        assert expected in text
    assert 'Top Layer' not in text                  # the Tcl shell did not show the canvas selections
    html = page._browser.document().toHtml()
    assert '#ff0000' in html and '#f4b642' in html and '#15b300' in html
    assert page._browser.isReadOnly()
    assert page.findChildren(QtWidgets.QTextEdit) == [page._browser]     # no command line
    page.close()
    page.deleteLater()
    qapp.processEvents()

    app.headless_console = True                     # headless runs write the messages to the console
    page = MessagesPage(app)
    page.append_success('[success] headless done\n')
    page.append_error('[ERROR_NOTCL] headless broken\n')
    captured = capsys.readouterr()
    assert '[success] headless done' in captured.out and 'headless broken' in captured.err
    assert page.browser().toPlainText() == ''
    page.deleteLater()
    qapp.processEvents()


def test_messages_page_copy_select_all_clear_find_and_autoscroll():
    from appGUI.MessagesPage import MessagesPage

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    app = SimpleNamespace(ui=SimpleNamespace(), headless=False, headless_console=False, version="1.0")
    page = MessagesPage(app)
    page.resize(240, 120)
    page.show()
    qapp.processEvents()
    page.append_output('\n'.join('line %d needle' % i for i in range(60)))
    qapp.processEvents()
    bar = page._browser.verticalScrollBar()
    assert bar.maximum() > 0 and bar.value() == bar.maximum()      # autoscroll follows the new text

    bar.setValue(0)
    page.append_output('\n'.join('more %d' % i for i in range(30)))
    qapp.processEvents()
    assert bar.value() == bar.maximum()

    QtWidgets.QApplication.clipboard().setText('needle')
    page._browser.moveCursor(QtGui.QTextCursor.MoveOperation.Start)
    page.find_text()
    assert page._browser.textCursor().selectedText() == 'needle'
    page.append_output('live needle\n')                            # a live append keeps the selection
    qapp.processEvents()
    assert page._browser.textCursor().selectedText() == 'needle'

    page._browser.selectAll()
    assert page._browser.textCursor().hasSelection()
    page._browser.copy_text()
    assert 'needle' in QtWidgets.QApplication.clipboard().text()
    page._browser.clear()
    assert page._browser.toPlainText() == ''                       # no shell banner in the Messages page
    page.close()
    page.deleteLater()
    qapp.processEvents()


def test_messages_dock_is_the_default_home_tab_of_the_lower_group():
    from appGUI.DockTabs import DockTabs
    from appGUI.GUIElements import FCDock
    from appGUI.MessagesPage import MessagesPage

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    qapp.processEvents()
    app = SimpleNamespace(ui=SimpleNamespace(), headless=False, headless_console=False, version="1.0")
    window = QtWidgets.QMainWindow()
    window.setDockOptions(QtWidgets.QMainWindow.DockOption.AnimatedDocks |
                          QtWidgets.QMainWindow.DockOption.AllowTabbedDocks |
                          QtWidgets.QMainWindow.DockOption.AllowNestedDocks |
                          QtWidgets.QMainWindow.DockOption.GroupedDragging)
    messages_dock = FCDock('Messages')
    messages_dock.setObjectName('Messages_DockWidget')
    window.addDockWidget(QtCore.Qt.DockWidgetArea.BottomDockWidgetArea, messages_dock)
    page = MessagesPage(app)
    messages_dock.setWidget(page)
    tabs = DockTabs(window, messages_dock)
    page.bind(messages_dock)
    shell_dock = tabs.add('Shell_DockWidget', 'TCL Shell', QtWidgets.QWidget())
    system_dock = tabs.add('SystemShell_DockWidget', 'System Shell', QtWidgets.QWidget())
    app.ui = SimpleNamespace(messages=page, messages_dock=messages_dock, shell_dock=shell_dock, dock_tabs=tabs)
    window.show()
    qapp.processEvents()

    assert tabs.home is messages_dock and page.front
    assert tabs.in_home_group(shell_dock) and tabs.in_home_group(system_dock)
    system_dock.raise_()
    qapp.processEvents()
    tabs.set_group_visible(True)                                   # showing the group returns to Messages
    qapp.processEvents()
    assert page.front
    assert tabs.is_group_visible()
    tabs.set_group_visible(False)
    qapp.processEvents()
    assert not tabs.is_group_visible() and messages_dock.isHidden()

    window.addDockWidget(QtCore.Qt.DockWidgetArea.RightDockWidgetArea, shell_dock)
    tabs.set_group_visible(True)
    tabs.regroup()                                                 # after a restore the other tabs are back, Messages in front
    qapp.processEvents()
    assert tabs.in_home_group(shell_dock) and page.front
    window.close()
    window.deleteLater()
    qapp.processEvents()


def test_shell_toggle_uses_the_group_and_focuses_the_displayed_messages_page():
    from appGUI.MainGUI import MainGUI

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    calls = []
    gui = MainGUI.__new__(MainGUI)
    QtWidgets.QWidget.__init__(gui)
    gui.messages_dock = Mock()                                     # Tcl tab behind Messages: not itself visible
    gui.shell_dock = Mock()
    gui.shell_dock.isVisible.return_value = False
    gui.dock_tabs = SimpleNamespace(is_group_visible=lambda: True,
                                    set_group_visible=lambda visible: calls.append(visible))
    gui.app = SimpleNamespace(plotcanvas=SimpleNamespace(native=Mock()))
    gui.toggle_shell_ui()
    assert calls == [False] and gui.app.plotcanvas.native.setFocus.called

    browser = Mock()
    gui.messages = SimpleNamespace(front=True, browser=lambda: browser)
    gui.dock_tabs = SimpleNamespace(is_group_visible=lambda: True, in_home_group=lambda dock: True,
                                    set_group_visible=lambda visible: calls.append(visible))
    gui.app.shell = SimpleNamespace(focus_active_shell_page=lambda: calls.append('shell'))
    gui._focus_shell_dock_page()
    assert browser.setFocus.called and 'shell' not in calls
    qapp.processEvents()


def test_system_shell_page_lifecycle(shell_dock, monkeypatch):
    page, system_dock, qapp = shell_dock.page, shell_dock.system_dock, shell_dock.qapp
    shell_dock.make()
    shell_dock.window.show()
    qapp.processEvents()
    assert page.terminal is None and _StubSystemTerminal.instances == []   # nothing created while it is not shown

    shell_dock.app.headless = True                                          # never created headless
    system_dock.raise_()
    qapp.processEvents()
    assert _StubSystemTerminal.instances == []
    shell_dock.app.headless = False
    shell_dock.dock.raise_()
    qapp.processEvents()

    import appPlugins.ToolShell.SystemShellPage as page_module

    def unavailable():
        raise ImportError('no terminal')

    real_loader = page_module._load_system_terminal_class
    monkeypatch.setattr(page_module, '_load_system_terminal_class', unavailable)
    system_dock.raise_()                                                    # unavailable terminal: no crash, text shown
    qapp.processEvents()
    assert _StubSystemTerminal.instances == [] and 'no terminal' in page._label.text()
    shell_dock.dock.raise_()
    qapp.processEvents()

    monkeypatch.setattr(page_module, '_load_system_terminal_class', real_loader)
    system_dock.raise_()                                                    # first display creates and starts it
    qapp.processEvents()
    terminal = _StubSystemTerminal.instances[0]
    assert len(_StubSystemTerminal.instances) == 1 and terminal.start_calls == 1 and terminal.is_running()
    assert page.terminal is terminal
    assert terminal.start_width == page.width() != 640                      # started at the page size, not the 640 px default

    shell_dock.dock.raise_()
    system_dock.raise_()                                                    # reshown while running: no restart
    system_dock.setFloating(True)
    qapp.processEvents()
    system_dock.setFloating(False)
    qapp.processEvents()
    assert terminal.is_running() and terminal.start_calls == 1

    terminal._running = False                                               # the shell process exited on its own
    shell_dock.dock.raise_()
    system_dock.raise_()
    qapp.processEvents()
    assert terminal.start_calls == 2 and terminal.is_running()

    system_dock.setFloating(True)
    system_dock.close()                                                     # Alt+F4 of the floating dock: back, same terminal
    qapp.processEvents()
    assert shell_dock.tabs.in_home_group(system_dock) and not system_dock.isFloating()
    assert terminal.shutdown_calls == 0 and terminal.is_running() and len(_StubSystemTerminal.instances) == 1


def test_system_terminal_survives_dock_moves_and_new_project_and_stops_on_quit(shell_dock):
    page, system_dock, qapp = shell_dock.page, shell_dock.system_dock, shell_dock.qapp
    shell_dock.make()
    shell_dock.window.show()
    system_dock.raise_()
    qapp.processEvents()
    terminal = page.terminal
    pid = terminal.pid

    system_dock.setFloating(True)                                           # float, dock at the right edge, drag back
    qapp.processEvents()
    shell_dock.window.addDockWidget(QtCore.Qt.DockWidgetArea.RightDockWidgetArea, system_dock)
    qapp.processEvents()
    shell_dock.tabs.regroup()
    qapp.processEvents()
    new_shell = shell_dock.make()                                           # New Project: the Tcl shell is re-instantiated
    qapp.processEvents()

    assert shell_dock.dock.widget() is new_shell
    assert page.terminal is terminal and terminal.is_running() and terminal.pid == pid
    assert len(_StubSystemTerminal.instances) == 1 and terminal.start_calls == 1

    qapp.aboutToQuit.emit()                                                 # quit stops it without asking
    assert not terminal.is_running()


def test_terminal_keys_bypass_only_terminal_and_tcl_display_paths(shell_dock, monkeypatch, tmp_path):
    from appGUI import shortcuts
    from appGUI.MainGUI import MainGUI
    from appHandlers.appIO import appIO

    shell = shell_dock.make()
    shell_dock.window.show()
    shell_dock.qapp.processEvents()
    shell_dock.system_dock.raise_()
    shell_dock.qapp.processEvents()
    terminal = _StubSystemTerminal.instances[0]
    child = QtWidgets.QWidget(terminal)

    gui = MainGUI.__new__(MainGUI)
    QtWidgets.QMainWindow.__init__(gui)
    gui.shell_dock = shell_dock.dock
    gui.dock_tabs = shell_dock.tabs
    gui.messages_dock = shell_dock.dock      # the fixture's home dock stands in for the Messages dock
    gui.messages = SimpleNamespace(front=False, browser=Mock())
    gui.app = SimpleNamespace(shell=shell, options={}, plotcanvas=SimpleNamespace(native=QtWidgets.QWidget()))
    action = SimpleNamespace(id='global.axis', run=Mock())
    spy = Mock(return_value=action)
    monkeypatch.setattr(shortcuts.registry(), 'global_action', spy)

    def key_event():
        return QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, QtCore.Qt.Key.Key_A,
                               QtCore.Qt.KeyboardModifier.ShiftModifier, 'A')

    assert gui.eventFilter(child, key_event()) is False    # terminal keys are never app shortcuts (E-Stop aside)
    assert action.run.call_count == 0

    # the focus widget is given here: an offscreen or background window gets no real keyboard focus
    plain = QtWidgets.QWidget(shell_dock.window)
    focused = [terminal]
    monkeypatch.setattr(QtWidgets.QApplication, 'focusWidget', lambda: focused[0])
    assert MainGUI.app_focus_in_text() is True

    focused[0] = plain
    assert gui.eventFilter(gui, key_event()) is True       # outside the terminal the global shortcut still runs
    assert action.run.call_count == 1

    estop = SimpleNamespace(id='global.sender_estop', run=Mock())
    spy.side_effect = lambda key, modifiers: estop if key == QtCore.Qt.Key.Key_Pause else action
    override = QtGui.QKeyEvent(QtCore.QEvent.Type.ShortcutOverride, QtCore.Qt.Key.Key_Pause,
                               QtCore.Qt.KeyboardModifier.NoModifier)
    assert gui.eventFilter(child, override) is True        # the override is accepted, not executed...
    assert estop.run.call_count == 0                       # ...the E-Stop runs exactly once, on the KeyPress
    pause = QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, QtCore.Qt.Key.Key_Pause,
                            QtCore.Qt.KeyboardModifier.NoModifier)
    assert gui.eventFilter(child, pause) is True
    assert estop.run.call_count == 1
    shortcut_a = QtGui.QKeyEvent(QtCore.QEvent.Type.ShortcutOverride, QtCore.Qt.Key.Key_A,
                                 QtCore.Qt.KeyboardModifier.ShiftModifier)
    assert gui.eventFilter(child, shortcut_a) is False     # every other key still belongs to the terminal
    assert estop.run.call_count == 1 and action.run.call_count == 1

    from PyQt6 import QtTest

    shell_dock.qapp.installEventFilter(gui)                # MainGUI installs its filter on the QApplication
    try:
        shell_dock.system_dock.setFloating(True)           # the dock floats: its own top-level window
        shell_dock.qapp.processEvents()
        assert terminal.window() is not shell_dock.window
        terminal.setFocus()
        shell_dock.qapp.processEvents()
        QtTest.QTest.keyClick(terminal, QtCore.Qt.Key.Key_Pause)
        shell_dock.qapp.processEvents()
        assert estop.run.call_count == 2                   # the filter sees a floating dock: E-Stop works there
        QtTest.QTest.keyClick(terminal, QtCore.Qt.Key.Key_A, QtCore.Qt.KeyboardModifier.ShiftModifier)
        shell_dock.qapp.processEvents()
        assert action.run.call_count == 1                  # and every other key stays with the terminal
        shell_dock.system_dock.setFloating(False)
        shell_dock.qapp.processEvents()
    finally:
        shell_dock.qapp.removeEventFilter(gui)

    shell_dock.tabs.set_group_visible(False)
    gui.toggle_shell_ui()                                  # showing the group keeps the displayed (terminal) page
    shell_dock.qapp.processEvents()
    assert shell_dock.dock.isVisible()

    from appMain import App

    messages = Mock()
    shell_dock.app.ui.messages = messages
    shell_dock.app.ui.messages_dock = Mock()
    shell_dock.app.ui.messages_dock.isHidden.return_value = True
    message_app = SimpleNamespace(ui=shell_dock.app.ui, shell=shell, log=Mock())
    message_app._show_messages_dock = lambda: App._show_messages_dock(message_app)
    shell.append_error = Mock()
    shell.append_warning = Mock()
    shell.append_output = Mock()
    shell_dock.system_dock.raise_()
    shell_dock.qapp.processEvents()
    assert shell_dock.page.front
    App.shell_message(message_app, 'boom', show=True, error=True)       # application messages go to Messages...
    messages.append_error.assert_called_once_with('boom\n')
    assert shell_dock.page.front                                        # ...and never move the Tcl/system tabs
    App.shell_message(message_app, 'careful', show=True, warning=True)
    messages.append_warning.assert_called_once_with('careful\n')
    assert shell_dock.page.front
    App.shell_message(message_app, 'plain', show=True)                  # explicit display targets the Messages dock
    messages.append_output.assert_called_once_with('plain\n')
    shell_dock.qapp.processEvents()
    assert shell_dock.page.front
    assert not shell.append_error.called and not shell.append_warning.called and not shell.append_output.called

    seen = []
    gui.app = SimpleNamespace(
        ui=shell_dock.app.ui, shell=shell, script_processing=lambda code, origin=None: seen.append(shell_dock.page.front),
        script_state='completed', used_time=0, log=Mock(), inform=Mock())
    handler = appIO.__new__(appIO)
    handler.app = gui.app
    handler.log = Mock()
    script = tmp_path / 'run.tcl'
    script.write_text('puts hi\n', encoding='utf-8')
    handler.on_file_run_script(name=str(script), silent=True)   # a Tcl script run reveals the Tcl page
    shell_dock.qapp.processEvents()
    assert not shell_dock.page.front


class _FakeMessages:
    def __init__(self):
        self.calls = []

    def append_output(self, text):
        self.calls.append(('output', text))

    def append_error(self, text):
        self.calls.append(('error', text))

    def append_warning(self, text):
        self.calls.append(('warning', text))

    def append_success(self, text):
        self.calls.append(('success', text))

    def append_selected(self, text):
        self.calls.append(('selected', text))


class _FakeDock:
    def __init__(self):
        self.hidden = True
        self.shown = False
        self.raised = False

    def isHidden(self):
        return self.hidden

    def show(self):
        self.shown = True
        self.hidden = False

    def raise_(self):
        self.raised = True
        self.hidden = False


class _FakeDockTabs:
    def __init__(self):
        self.group_visible_calls = []

    def set_group_visible(self, visible):
        self.group_visible_calls.append(visible)

    def in_home_group(self, dock):
        return True


def _message_routing_app(App):
    fcinfo = Mock()
    messages = _FakeMessages()
    messages_dock = _FakeDock()
    dock_tabs = _FakeDockTabs()
    shell = SimpleNamespace(append_output=Mock(), append_error=Mock(), append_warning=Mock(),
                            append_success=Mock(), append_selected=Mock(), show_tcl_page=Mock())
    app = SimpleNamespace(ui=SimpleNamespace(fcinfo=fcinfo, messages=messages,
                                             messages_dock=messages_dock, dock_tabs=dock_tabs),
                          shell=shell, log=Mock())
    app.shell_message = lambda msg, **kwargs: App.shell_message(app, msg, **kwargs)
    app._show_messages_dock = lambda: App._show_messages_dock(app)
    app._append_inform = lambda msg, kind, show: App._append_inform(app, msg, kind, show)
    app._parse_inform = App._parse_inform
    app._inform_routing = App._inform_routing
    return SimpleNamespace(app=app, fcinfo=fcinfo, messages=messages, messages_dock=messages_dock,
                           dock_tabs=dock_tabs, shell=shell)


def _assert_tcl_shell_untouched(routing):
    for name in ('append_output', 'append_error', 'append_warning', 'append_success', 'append_selected'):
        assert not getattr(routing.shell, name).called, name
    assert not routing.shell.show_tcl_page.called


def test_inform_routes_to_messages_not_tcl_shell(subtests):
    from appMain import App

    for msg, kind, shown in [
        ('[ERROR] boom', 'error', True),
        ('[WARNING_NOTCL] careful', 'warning', False),
        ('[SUCCESS] done', 'success', False),
        ('plain note', 'output', False),
    ]:
        with subtests.test(msg):
            routing = _message_routing_app(App)
            App.info(routing.app, msg)

            assert routing.fcinfo.set_status.call_count == 1     # the status bar message is preserved
            assert routing.messages.calls == [(kind, msg + '\n')]
            _assert_tcl_shell_untouched(routing)
            assert routing.dock_tabs.group_visible_calls == ([True] if shown else [])
            assert routing.messages_dock.shown is shown          # only ERROR/WARNING ask for display
            assert routing.messages_dock.raised is shown


def test_inform_no_echo_routes_to_messages_without_display():
    from appMain import App

    routing = _message_routing_app(App)
    App._on_inform_no_echo(routing.app, 'Connect: reducing tool lifts.')
    App._on_inform_no_echo(routing.app, '[ERROR] boom')     # even an error level asks for no display here

    assert routing.fcinfo.set_status.call_count == 2
    assert routing.messages.calls == [('output', 'Connect: reducing tool lifts.\n'), ('error', '[ERROR] boom\n')]
    _assert_tcl_shell_untouched(routing)
    assert routing.messages_dock.shown is False and routing.messages_dock.raised is False
    assert routing.dock_tabs.group_visible_calls == []


def test_info_shell_and_app_logs_route_to_messages_not_tcl_shell():
    from appMain import App
    from appCommon.Common import AppLogging

    routing = _message_routing_app(App)
    App.info_shell(routing.app, '[log]INFO 20260101_000000 ***\thello')
    assert routing.messages.calls == [('output', '[log]INFO 20260101_000000 ***\thello\n')]
    assert not routing.fcinfo.set_status.called          # info_shell never touches the status bar

    emitted = []
    logging_obj = AppLogging.__new__(AppLogging)
    logging_obj.app = SimpleNamespace(inform_shell=SimpleNamespace(emit=emitted.append))
    logging_obj.to_shell('ERROR', 'boom')
    assert len(emitted) == 1 and emitted[0].startswith('[log]ERROR')

    App.info_shell(routing.app, emitted[0])
    assert routing.messages.calls[-1] == ('output', emitted[0] + '\n')
    _assert_tcl_shell_untouched(routing)
