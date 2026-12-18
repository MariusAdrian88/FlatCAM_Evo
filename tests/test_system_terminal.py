import os
import time

import pytest
from PyQt6 import QtCore, QtGui, QtWidgets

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
