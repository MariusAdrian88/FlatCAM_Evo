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
    screen.feed("\x1b[?1049l!")
    assert screen.display[0].startswith("shell!")
    screen.feed("\x1b[38:2::100:20:30;48:2:1:2:3mX")
    assert screen.buffer[0][6].fg == "64141e"
    assert screen.buffer[0][6].bg == "010203"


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
