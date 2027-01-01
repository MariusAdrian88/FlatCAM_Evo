"""
The safety rules of the GCode Sender, 1 section for each rule. Each rule has refused and accepted cases.
No real machine: the ports are in memory.
"""
# The rules and the 1 place in the code that decides each one. A new path or a new rule gets a row here.
# 1 the machine stops before the application ends      MachineSafety.stop_all()
# 2 the operator can always stop                       Sender.ACTION_RULES (the Pause key: MainGUI.eventFilter)
# 3 no cut while a tool setup is open                  ToolGCodeSender._tool_setup_block()
# 4 a new machine reference makes old positions old    ToolGCodeSender._machine_reference_changed()
# 5 a tool pause owns its commands and outputs         ToolGCodeSender._grbl_stream_run() (E-Cut: its G-code engine)
# 6 motion decisions use fresh controller data         ToolGCodeSender._read_live_z_mm()
# 7 the sent motion is the intended motion             SenderGen (restart preamble, levelled job)
# 8 the Sender accepts correct work                    no 1 place: each refusal keeps an accepted case beside it
# 9 no motion byte follows a stop                      GrblClient._grbl_active_locked()
import json
import os
import random
import re
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from PyQt6 import QtCore, QtGui, QtTest, QtWidgets, sip
from shapely.geometry import LineString

import appTranslation
from appCommon import MachineSafety, SingleInstance
from appCommon.Headless import HeadlessRunner
from appGUI import MainGUI
from appHandlers.appLifecycle import AppLifecycle
from appMCP import Files
from appMCP import Gcode as McpGcode
from appPlugins.Common.grbl.grbl_client import _GrblProbeAbort, is_tool_change_line, spindle_state_of_line, stream_lines
from appPlugins.Common.grbl.grbl_protocol import parse_grbl_offsets, parse_grbl_setting, parse_grbl_status_report
from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
from appPlugins.ToolAutomation import Tool as AutomationTool
from appPlugins.ToolAutomation.Tool import ToolAutomation
from appPlugins.ToolGcodeSender import Sender, SenderGen, SenderKeys, SenderPendant
from appPlugins.ToolGcodeSender.ToolChange import (
    PLATE_FIXED, PLATE_REMOVABLE, STATE_MEASURED, ToolChangeMeasurement)
from tests.grbl_stream_helpers import (
    CheckFake, FakeGrbl, ended_how, make_levelled_stream_tool, make_storage, make_stream_tool)
from tests.test_grbl_job_control import ToolChangeFake as NativeToolFake
from tests.test_levelling_tool import FakeGrbl as LevellingGrbl, emitted
from tests import test_gcode_sender_workflow, test_grbl_toolchange, test_levelling_tool
from tests.test_grbl_toolchange import (
    ToolChangeFake, ToolPauseFake, options as toolchange_options)


# shared helpers

class MemoryEcutPort:
    """An E-Cut port: its close() joins the port worker, and that stops the board."""

    def __init__(self):
        self.is_open = True
        self.written = []

    def prepare_program(self, lines):
        pass

    def write(self, data):
        self.written.append(bytes(data))
        return len(data)

    def close(self):
        self.is_open = False


@pytest.fixture
def connected():
    """connected(port) -> a Sender on `port`, registered in MachineSafety as the plugin registers itself."""
    tools = []

    def make(port):
        tool = make_stream_tool(port)
        # a worker task does not run by itself: os.execl() and the quit end the process before it
        tool.app.worker_task.emit.side_effect = None
        MachineSafety.register(tool.stop_machine)
        tools.append(tool)
        return tool

    yield make
    for tool in tools:
        MachineSafety.unregister(tool.stop_machine)


def console(tool, text):
    """Type `text` in the console and send it."""
    tool.ui.grbl_command_entry.get_value.return_value = text
    tool.on_grbl_send_command()


# rule 1: the machine stops before the application ends

@pytest.fixture
def restart(monkeypatch):
    """The real restart_program(); .order is what happened, .execl replaces os.execl()."""
    order = []
    settings = Mock()
    settings.return_value.contains.return_value = False
    monkeypatch.setattr(appTranslation, 'QSettings', settings)
    monkeypatch.setattr(appTranslation, 'flush_logging', Mock())
    monkeypatch.setattr(appTranslation, 'FCMessageBox', MagicMock())
    monkeypatch.setattr(appTranslation.QtGui, 'QIcon', Mock())
    s = SimpleNamespace(order=order, saved=True, at_execl=None)
    monkeypatch.setattr(appTranslation, 'save_before_restart', lambda app: order.append('save') or s.saved)
    stop_all = MachineSafety.stop_all
    monkeypatch.setattr(MachineSafety, 'stop_all', lambda: order.append('stop_all') or stop_all())
    s.execl = Mock(side_effect=lambda *args: order.append('execl'))
    monkeypatch.setattr(appTranslation, '_replace_process', s.execl)
    manager = Mock()
    manager.save_defaults_before_exit.side_effect = lambda **kwargs: order.append('save_defaults') or True
    s.app = SimpleNamespace(preferencesUiManager=manager, new_launch=Mock(), trayIcon=None, options={},
                            defaults={}, headless=False, ui=None, grbl_sender_tool=None)
    return s


@pytest.mark.parametrize('operation', ['stream', 'continuous jog', 'home'])
def test_restart_stops_the_machine_before_exec(restart, connected, operation):
    port = FakeGrbl()
    assert connected(port).grbl._grbl_reserve(operation, motion=True) is not None
    at_execl = []
    restart.execl.side_effect = lambda *args: (restart.order.append('execl'),
                                               at_execl.append((list(port.written), port.is_open)))
    appTranslation.restart_program(restart.app, confirmed=True)
    assert restart.order == ['save', 'save_defaults', 'stop_all', 'execl']
    written, is_open = at_execl[0]
    # stopped: feed hold and reset, and nothing but stop bytes
    assert b'\x18' in written and set(written) <= {b'!', b'\x18', b'\x85'}
    assert not is_open


@pytest.mark.parametrize('disconnecting', [False, True], ids=['connected', 'disconnect-not-finished'])
def test_restart_closes_an_ecut_port_before_exec(restart, connected, disconnecting):
    """The E-Cut close runs in a worker task, which os.execl() would kill; the restart must not leave it there."""
    port = MemoryEcutPort()
    tool = connected(port)
    if disconnecting:
        tool.grbl._grbl_disconnect()
        assert port.is_open
    open_at_execl = []
    restart.execl.side_effect = lambda *args: open_at_execl.append(port.is_open)
    appTranslation.restart_program(restart.app, confirmed=True)
    assert open_at_execl == [False]


@pytest.mark.parametrize('cancelled_by', ['save cancelled', 'answer No'])
def test_cancelled_restart_leaves_the_job_running(restart, connected, monkeypatch, cancelled_by):
    port = FakeGrbl()
    connected(port)
    restart.app.grbl_sender_tool = SimpleNamespace(job_active=lambda: True)
    answer = QtWidgets.QMessageBox.StandardButton.Yes
    if cancelled_by == 'save cancelled':
        restart.saved = False
    else:
        answer = QtWidgets.QMessageBox.StandardButton.No
    monkeypatch.setattr(QtWidgets.QMessageBox, 'question', Mock(return_value=answer))
    assert appTranslation.restart_program(restart.app) is False
    assert 'stop_all' not in restart.order
    restart.execl.assert_not_called()
    assert port.written == []
    assert port.is_open


def test_failed_exec_keeps_the_application(restart, connected):
    port = FakeGrbl()
    tool = connected(port)
    restart.execl.side_effect = OSError('no rights')
    assert appTranslation.restart_program(restart.app, confirmed=True) is False
    assert restart.order.count('stop_all') == 1
    # the application stays open and shows "not connected"
    assert tool.grbl.grbl_ser_port is None
    assert not tool.grbl._grbl_connected


def test_failed_exec_takes_files_from_a_second_launch_again(restart, monkeypatch):
    monkeypatch.setenv('FLATCAM_INSTANCE_NAME', 'FlatCAM_EVO-test-%d' % os.getpid())
    server = SingleInstance.InstanceServer()
    assert server.start()
    restart.app.new_launch = server
    restart.execl.side_effect = OSError('no rights')
    try:
        appTranslation.restart_program(restart.app, confirmed=True)
        assert server.server is not None and server.server.isListening()
        # the application does not quit, so the button must not say so
        assert appTranslation.FCMessageBox.return_value.addButton.call_args.args[0] == 'OK'
    finally:
        server.close()

@pytest.mark.parametrize('end', ['kill_app', 'headless run'])
def test_other_process_ends_stop_the_machine(connected, monkeypatch, end):
    port = FakeGrbl()
    connected(port)
    if end == 'kill_app':
        monkeypatch.setattr(QtCore, 'QCoreApplication', MagicMock())
        with pytest.raises(SystemExit):
            AppLifecycle.kill_app()
    else:
        # flatcam.py ends a headless run with os._exit(): aboutToQuit is never emitted
        monkeypatch.setattr('appCommon.Headless.stop_pool_logging', Mock())
        runner = HeadlessRunner(MagicMock(), out=MagicMock(), err=MagicMock())
        runner._shutdown()
    assert port.written[-2:] == [b'!', b'\x18']
    assert not port.is_open


# rule 2: the operator can always stop

@pytest.fixture
def keys(monkeypatch):
    """A main window with the real key filter of MainGUI; .ran holds the ids of the actions that ran."""
    ran = []
    actions = {QtCore.Qt.Key.Key_Pause: 'global.sender_estop', QtCore.Qt.Key.Key_1: 'global.view'}
    registry = SimpleNamespace(global_action=lambda key, modifiers: None if key not in actions else SimpleNamespace(
        id=actions[key], run=lambda window, key, name=actions[key]: ran.append(name)))
    monkeypatch.setattr(MainGUI.shortcuts, 'registry', lambda: registry)

    class Window(QtWidgets.QMainWindow):
        eventFilter = MainGUI.MainGUI.eventFilter
        app_focus_in_text = staticmethod(MainGUI.MainGUI.app_focus_in_text)
        app = Mock()

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    window = Window()
    qapp.installEventFilter(window)
    made = [window]
    yield SimpleNamespace(window=window, ran=ran, made=made)
    qapp.removeEventFilter(window)
    for widget in made:
        widget.close()


def key_target(keys, where):
    """A widget inside a window of the kind `where`: a key press there goes up its parent chain."""
    if where == 'main window':
        top = keys.window
    elif where == 'floating dock':
        top = QtWidgets.QDockWidget(keys.window)
        keys.window.addDockWidget(QtCore.Qt.DockWidgetArea.LeftDockWidgetArea, top)
        top.setFloating(True)
    elif where == 'detached tab':
        top = QtWidgets.QMainWindow()
        keys.made.append(top)
    else:
        top = QtWidgets.QDialog(keys.window)
        top.setModal(where == 'modal dialog')
    holder = QtWidgets.QWidget()
    child = QtWidgets.QLabel('x', holder)
    if isinstance(top, QtWidgets.QDockWidget):
        top.setWidget(holder)
    elif isinstance(top, QtWidgets.QMainWindow):
        top.setCentralWidget(holder)
    else:
        holder.setParent(top)
    top.show()
    return child


@pytest.mark.parametrize('where', ['main window', 'floating dock', 'detached tab', 'non-modal dialog',
                                   'modal dialog'])
def test_estop_key_works_from_each_window(keys, where):
    child = key_target(keys, where)
    QtTest.QTest.keyClick(child, QtCore.Qt.Key.Key_Pause)
    assert keys.ran == ['global.sender_estop']
    repeat = QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, QtCore.Qt.Key.Key_Pause,
                             QtCore.Qt.KeyboardModifier.NoModifier, '', True)
    QtWidgets.QApplication.sendEvent(child, repeat)
    assert keys.ran == ['global.sender_estop']


def test_other_global_keys_stay_in_the_main_window(keys):
    QtTest.QTest.keyClick(key_target(keys, 'non-modal dialog'), QtCore.Qt.Key.Key_1)
    assert keys.ran == []
    QtTest.QTest.keyClick(key_target(keys, 'main window'), QtCore.Qt.Key.Key_1)
    assert keys.ran == ['global.view']


@pytest.fixture
def parent():
    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    widget = QtWidgets.QWidget()
    widget.show()
    yield widget
    qapp.processEvents()
    if not sip.isdeleted(widget):
        widget.close()


def questions():
    return [w for w in QtWidgets.QApplication.topLevelWidgets()
            if isinstance(w, QtWidgets.QMessageBox) and w.isVisible()]


def while_open(action, seen):
    """Run `action(box)` when a question is open; .seen holds what was modal then. A stuck box ends after 2 s."""
    def answer():
        boxes = questions()
        seen.append(QtWidgets.QApplication.activeModalWidget())
        if not boxes:
            return
        box = boxes[-1]

        def rescue():
            seen.append('stuck')
            box.reject()

        timer = QtCore.QTimer(box)
        timer.setSingleShot(True)
        timer.timeout.connect(rescue)
        box.finished.connect(timer.stop)
        timer.start(2000)
        action(box)

    QtCore.QTimer.singleShot(20, answer)


def click(which):
    return lambda box: box.button(getattr(QtWidgets.QMessageBox.StandardButton, which)).click()


def ask_from(source, parent):
    if source == 'automation':
        return ToolAutomation._confirm_dialog(parent, 'Allow?')
    return Files._confirm(SimpleNamespace(ui=parent), 'Allow?')


@pytest.mark.parametrize('source', ['automation', 'files'])
@pytest.mark.parametrize('answer, result', [(click('Yes'), True), (click('No'), False),
                                            (lambda box: QtTest.QTest.keyClick(box, QtCore.Qt.Key.Key_Escape), False),
                                            (lambda box: box.close(), False)], ids=['yes', 'no', 'esc', 'close'])
def test_automation_question_does_not_block_stop(parent, source, answer, result):
    seen = []
    while_open(answer, seen)
    assert ask_from(source, parent) is result
    assert seen == [None]


def test_unanswered_file_question_times_out(parent, monkeypatch):
    monkeypatch.setattr(Files, 'APPROVAL_TIMEOUT_MS', 100)
    seen = []
    while_open(lambda box: None, seen)
    with pytest.raises(Files.ApprovalTimeout):
        ask_from('files', parent)
    assert seen == [None]
    assert questions() == []


def test_second_question_is_refused_while_one_is_open(parent):
    seen, inner = [], []

    def ask_again(box):
        inner.append(ask_from('automation', parent))
        assert len(questions()) == 1
        click('Yes')(box)

    while_open(ask_again, seen)
    assert ask_from('automation', parent) is True
    assert inner == [False]
    while_open(click('Yes'), seen)
    assert ask_from('automation', parent) is True


def test_question_ends_when_its_parent_is_destroyed(parent, monkeypatch):
    loops, seen = [], []

    class Loop(QtCore.QEventLoop):
        def __init__(self):
            super().__init__()
            loops.append(self)

    def rescue():
        # no box is left to reject: end the question's own loop, so the test fails and does not hang
        if loops and loops[-1].isRunning():
            seen.append('stuck')
            loops[-1].quit()

    monkeypatch.setattr(QtCore, 'QEventLoop', Loop)
    QtCore.QTimer.singleShot(2000, rescue)
    while_open(lambda box: sip.delete(parent), seen)
    assert ask_from('automation', parent) is False
    assert 'stuck' not in seen


@pytest.mark.parametrize('change', ['permissions changed', 'nothing changed'])
def test_restored_permissions_are_checked_again_after_yes(parent, monkeypatch, change):
    runner = SimpleNamespace(permissions={key: True for key, widget in AutomationTool.PERMISSION_WIDGETS})
    tool = QtWidgets.QWidget(parent)
    tool.runner, tool._permissions_unreviewed = runner, True
    tool.ui = SimpleNamespace(**{widget: SimpleNamespace(text=lambda name=widget: name)
                                 for key, widget in AutomationTool.PERMISSION_WIDGETS})
    for name in ('_confirm_dialog', '_permission_labels'):
        setattr(tool, name, getattr(ToolAutomation, name).__get__(tool))

    def answer(box):
        if change == 'permissions changed':
            runner.permissions[AutomationTool.PERMISSION_WIDGETS[0][0]] = False
        click('Yes')(box)

    while_open(answer, [])
    assert ToolAutomation._confirm_restored_permissions(tool) is (change == 'nothing changed')


@pytest.mark.parametrize('resumed', [True, False], ids=['operator resumed', 'still paused'])
def test_rollback_checks_the_workflow_again_after_yes(resumed):
    rolled_back = []
    runner = SimpleNamespace(session='s', running=True, paused=False, rollback=rolled_back.append)
    runner.pause = lambda: setattr(runner, 'paused', True)

    def confirm(text):
        runner.paused = not resumed
        return True

    tool = SimpleNamespace(runner=runner, _confirm_dialog=confirm, _has_pending_changes=lambda runner: True,
                           refresh=Mock(), activity=[], ui=Mock())
    ToolAutomation._rollback(tool)
    assert rolled_back == ([] if resumed else ['s'])


class JogGrbl(FakeGrbl):
    """A jog stays in 'Jog' until the jog cancel byte."""

    def write(self, data):
        if data == b'\x85':
            self.written.append(data)
            self.state = 'Idle'
            return len(data)
        super().write(data)
        return len(data)

    def _answer(self, cmd):
        if cmd.startswith('$J'):
            self.state = 'Jog'
        super()._answer(cmd)

    def jogs(self):
        return [data for data in self.written if data.startswith(b'$J')]


def wait_for(condition):
    deadline = time.monotonic() + 5.0
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def jog_tool(port):
    tool = make_stream_tool(port)
    tool.ui.jog_step_entry.get_value.return_value = 100.0
    tool.ui.jog_fr_entry.get_value.return_value = 600.0
    tool.app.worker_task.emit.side_effect = lambda task: threading.Thread(target=task['fcn'], daemon=True).start()
    return tool


@pytest.mark.parametrize('jog', ['step', 'held'])
def test_hold_stops_a_jog_without_recovery(jog):
    port = JogGrbl()
    tool = jog_tool(port)
    if jog == 'step':
        tool.on_grbl_jog('xplus')
    else:
        tool._continuous_jog_timer = MagicMock()
        op = tool.grbl._grbl_reserve('continuous jog', motion=True)
        tool._start_native_jog(op, MagicMock(), 'xplus', 600.0)
    wait_for(lambda: port.jogs())
    assert tool.action_allowed('hold') is None
    tool._on_hold_button()
    wait_for(lambda: tool.grbl._grbl_op is None)
    assert b'\x85' in port.written
    assert b'!' not in port.written
    assert tool.grbl._grbl_recovery is None
    assert port.written[-1] != port.jogs()[-1]
    count = len(port.jogs())
    time.sleep(0.3)
    assert len(port.jogs()) == count
    # the next jog is accepted
    tool.on_grbl_jog('xplus')
    wait_for(lambda: len(port.jogs()) > count)
    tool._on_hold_button()
    wait_for(lambda: tool.grbl._grbl_op is None)


def test_hold_before_the_jog_line_is_written_sends_no_jog():
    port = FakeGrbl()
    tool = jog_tool(port)
    tasks = []
    tool.app.worker_task.emit.side_effect = lambda task: tasks.append(task['fcn'])
    tool.on_grbl_jog('origin')
    tool._on_hold_button()
    assert port.written.count(b'\x85') == 1
    tasks.pop()()
    assert [data for data in port.written if data.startswith(b'$J')] == []
    assert tool.grbl._grbl_recovery is None and tool.grbl._grbl_op is None


def pendant_server(monkeypatch):
    """(server, clock, the number that GET /state gives now)."""
    clock = [1000.0]
    monkeypatch.setattr(SenderPendant.time, 'monotonic', lambda: clock[0])
    server = SenderPendant.PendantServer(
        lambda: {'state': 'Idle', 'fresh': True, 'machine': 'first'},
        None, 'tok', lambda: True, lambda: 20.0)
    handler = object.__new__(server._handler())
    handler.path, handler.headers, handler.client_address = '/state?t=tok', {}, ('127.0.0.1', 50000)
    replies = []
    handler._json = lambda code, payload: replies.append(payload)
    handler.do_GET()
    return server, clock, replies[0]['seq']


PENDANT_JOG = {'action': 'jog', 'direction': 'xplus', 'step': 1, 'units': 'MM', 'machine': 'first'}


@pytest.mark.parametrize('delay, accepted', [(0.3, True), (1.9, True), (2.5, False), (60.0, False)])
def test_pendant_jog_of_an_old_state_is_refused(monkeypatch, delay, accepted):
    server, clock, seq = pendant_server(monkeypatch)
    clock[0] += delay
    body = json.dumps(dict(PENDANT_JOG, seq=seq)).encode()
    if accepted:
        assert server.checked_command(body)[0] == 'jog'
    else:
        with pytest.raises(PermissionError, match='too old'):
            server.checked_command(body)
    # Stop, E-Stop and Hold are taken whatever their number or age
    for action in ('stop', 'estop', 'hold'):
        for extra in ({'seq': seq}, {}):
            assert server.checked_command(json.dumps(dict(extra, action=action)).encode())[0] == action


@pytest.mark.parametrize('seq', [None, 'x', 10 ** 400], ids=['none', 'text', 'huge'])
def test_pendant_jog_without_a_state_number_is_refused(monkeypatch, seq):
    server = pendant_server(monkeypatch)[0]
    body = PENDANT_JOG if seq is None else dict(PENDANT_JOG, seq=seq)
    with pytest.raises(PermissionError, match='too old' if seq == 10 ** 400 else '[Rr]eload the page'):
        server.checked_command(json.dumps(body).encode())


@pytest.mark.parametrize('action', ['jog', 'zero', 'home', 'resume'])
@pytest.mark.parametrize('changed', ['machine', 'fresh', 'age'])
def test_pendant_display_authority_expires(monkeypatch, action, changed):
    server, clock, seq = pendant_server(monkeypatch)
    body = dict(PENDANT_JOG, action=action, axis='x', seq=seq)
    assert server.checked_command(json.dumps(body).encode())[0] == action
    if changed == 'age':
        clock[0] += 60
    else:
        state = {'fresh': True, 'machine': 'first'}
        state[changed] = 'replacement' if changed == 'machine' else False
        server.snapshot = lambda: state
    with pytest.raises(PermissionError):
        server.checked_command(json.dumps(body).encode())
    for protective in ('hold', 'stop', 'estop'):
        assert server.checked_command(json.dumps({'action': protective}).encode())[0] == protective


@pytest.mark.parametrize('change', ['monitor', 'expired', 'report', 'machine', None])
def test_pendant_resume_rechecks_after_plate_question(change):
    tool, fake = tool_setup(PLATE_REMOVABLE)
    in_job(tool, fake, 'Hold')
    tool._pendant, tool._pendant_data = MagicMock(), {}
    tool.app.options['tools_grbl_pendant_motion'] = False  # Resume does not need jog/Home/zero permission
    tool._pendant_set(connected=True, report_time=tool._pendant_now(), report_session=tool._pendant_session())
    args = {'seq': SenderPendant.PendantServer.state_number(), 'machine': tool._pendant_machine(),
            'received': tool._pendant_now()}
    replacement = FakeGrbl()

    def answer():
        if change == 'monitor':
            tool.app.options['tools_grbl_pendant_monitor_only'] = True
        elif change == 'expired':
            args['seq'] -= 60000
        elif change == 'report':
            tool._pendant_set(report_time=tool._pendant_now() - 10)
        elif change == 'machine':
            tool.grbl.grbl_ser_port = replacement
        return True

    tool._plate_removed_ok = answer
    tool._on_pendant_request('resume', args, tool._pendant_generation, tool._pendant_session())
    assert (b'~' in fake.written + replacement.written) is (change is None)


@pytest.mark.parametrize('change', [None, 'monitor', 'machine'])
def test_pendant_resume_survives_a_long_preparation_but_no_change(change):
    tool, fake = coolant_pause(coolant_program(''))
    tool._pendant, tool._pendant_data = MagicMock(), {}
    tool._pendant_set(connected=True, report_time=tool._pendant_now(), report_session=tool._pendant_session())
    args = {'seq': SenderPendant.PendantServer.state_number(), 'machine': tool._pendant_machine(),
            'received': tool._pendant_now()}
    prepare = tool._prepare_tool_resume

    def long_check(*a, **k):
        prepared = prepare(*a, **k)
        args['seq'] -= 60000        # the check of a long job took a minute
        tool._pendant_set(report_time=tool._pendant_now() - 60)
        if change == 'monitor':
            tool.app.options['tools_grbl_pendant_monitor_only'] = True
        elif change == 'machine':
            tool._pendant_generation += 1
        return prepared

    tool._prepare_tool_resume = long_check
    start = len(fake.written)
    tool._on_pendant_request('resume', args, tool._pendant_generation, tool._pendant_session())
    assert (b'X30\n' in fake.written[start:]) is (change is None)
    assert (tool._tool_pause is None) is (change is None)
    # the program did not change: the refusal must not say that it did
    assert not any('program or object changed' in text for text in emitted(tool))
    assert any('refused' in text for text in emitted(tool)) is (change is not None)


@pytest.mark.parametrize('state, substate, claims', [('Hold', '0', True), ('Door', '0', True), ('Door', '2', False)])
def test_resume_claims_success_only_when_the_controller_could_resume(state, substate, claims):
    fake = FakeGrbl()
    tool = make_stream_tool(fake)
    in_job(tool, fake, state)
    tool._hold_substate = substate
    tool._on_resume_button()
    assert b'~' in fake.written
    assert any('Controller resumed' in text for text in emitted(tool)) is claims


def test_a_second_resume_during_the_preparation_claims_nothing():
    tool, fake = coolant_pause(coolant_program(''))
    tasks = []
    tool.app.worker_task.emit.side_effect = tasks.append
    tool._on_resume_button()
    tool._on_resume_button()
    assert not any('Controller resumed' in text for text in emitted(tool))
    tasks[0]['fcn']()
    assert b'X30\n' in fake.written


@pytest.mark.parametrize('late', [True, False, PermissionError('revoked')], ids=['approved', 'ended', 'revoked'])
def test_a_spindle_request_after_the_job_is_sent_or_told(late, monkeypatch):
    fake = FakeGrbl()
    tool = make_stream_tool(fake)
    op = tool.grbl._grbl_reserve('stream', motion=True)
    op.spindle_finished = True
    later = []
    monkeypatch.setattr(Sender.QtCore.QTimer, 'singleShot', lambda ms, fn: later.append(fn))
    approval = MagicMock(side_effect=[True, late, late])
    approval.transaction_guard = lambda: None
    assert tool._send_spindle_command('M3 S1000', True, approval_valid=approval)
    after_the_job = later[0]
    tool.grbl._grbl_release(op)
    after_the_job()
    assert ('M3 S1000' in fake.commands()) is (late is True)
    assert any('M3 S1000' in text and 'Not sent' in text for text in emitted(tool)) is (late is not True)


def test_pendant_resume_tells_that_the_plate_question_took_too_long():
    tool, fake = tool_setup(PLATE_REMOVABLE)
    in_job(tool, fake, 'Hold')
    tool._pendant, tool._pendant_data = MagicMock(), {}
    tool._pendant_set(connected=True, report_time=tool._pendant_now(), report_session=tool._pendant_session())
    args = {'seq': SenderPendant.PendantServer.state_number(), 'machine': tool._pendant_machine(),
            'received': tool._pendant_now(), 'request_id': 'r1'}

    def late_answer():
        args['seq'] -= 60000
        return True

    tool._plate_removed_ok = late_answer
    tool._on_pendant_request('resume', args, tool._pendant_generation, tool._pendant_session())
    assert b'~' not in fake.written
    assert tool._pendant_data['results']['r1']['status'] == 'refused'


@pytest.mark.parametrize('boundary', ['receipt', 'dispatch', 'write'])
@pytest.mark.parametrize('change', ['job', 'sequence'])
def test_pendant_resume_cannot_use_another_jobs_display(boundary, change):
    fake = FakeGrbl()
    tool = make_stream_tool(fake)
    job = tool.grbl._grbl_reserve('stream', motion=True)
    assert job is not None
    fake.state = tool.grbl._controller_state = 'Hold'
    tool._pendant, tool._pendant_data = MagicMock(), {}
    tool._pendant_set(connected=True, report_time=tool._pendant_now(), report_session=tool._pendant_session())
    server = SenderPendant.PendantServer(tool._pendant_snapshot, None, 'tok', lambda: False, lambda: 10.0)
    shown = tool._pendant_snapshot()
    body = dict(action='resume', seq=server.state_number(), machine=shown['machine'])

    def replace():
        if change == 'job':
            tool.grbl._grbl_release(job)
            fake.state = tool.grbl._controller_state = 'Idle'
            assert tool.grbl._grbl_reserve('stream', motion=True) is not None
            fake.state = tool.grbl._controller_state = 'Hold'
        else:
            tool.grbl._start_seq += 1
        return True

    if boundary == 'receipt':
        replace()
        with pytest.raises(PermissionError):
            server.checked_command(json.dumps(body).encode())
    else:
        action, args = server.checked_command(json.dumps(body).encode())
        if boundary == 'dispatch':
            replace()
        else:
            tool._plate_removed_ok = replace
        tool._on_pendant_request(action, args, tool._pendant_generation)
    assert b'~' not in fake.written
    # Refreshing the page cannot give B authority backed by A's still-recent report.
    refreshed = tool._pendant_snapshot()
    assert not refreshed['fresh']
    with pytest.raises(PermissionError):
        server.checked_command(json.dumps(
            dict(action='resume', seq=server.state_number(), machine=refreshed['machine'])).encode())
    # A fresh B report authorizes this job, without granting optional jog/Home/zero permission.
    tool._pendant_set(report_time=tool._pendant_now(), report_session=tool._pendant_session())
    assert tool._pendant_snapshot()['fresh']
    tool._plate_removed_ok = lambda: True
    action, args = server.checked_command(json.dumps(
        dict(action='resume', seq=server.state_number(), machine=tool._pendant_snapshot()['machine'])).encode())
    tool._on_pendant_request(action, args, tool._pendant_generation)
    assert fake.written.count(b'~') == 1


def test_pendant_resume_keeps_display_authority_during_live_monitor_reads():
    fake = FakeGrbl()
    tool = make_stream_tool(fake)
    fake.state = tool.grbl._controller_state = 'Hold'
    tool._pendant, tool._pendant_data = MagicMock(), {}
    tool._pendant_set(connected=True, report_time=tool._pendant_now(), report_session=tool._pendant_session())
    args = {'seq': SenderPendant.PendantServer.state_number(), 'machine': tool._pendant_snapshot()['machine']}
    monitor = tool.grbl._grbl_reserve(Sender.MONITOR_OPS[0], read_only=True)
    assert monitor is not None
    tool._on_pendant_request('resume', args, tool._pendant_generation)
    tool.grbl._grbl_release(monitor)
    assert fake.written.count(b'~') == 1


class TimedJogGrbl(JogGrbl):
    """A jog ends by itself `duration` s after its line; `status_delay`: the time that a status report takes."""

    def __init__(self, duration, status_delay=0.0):
        super().__init__()
        self.duration, self.status_delay, self.end = duration, status_delay, 0.0

    def write(self, data):
        if data == b'?':
            time.sleep(self.status_delay)
            if time.monotonic() >= self.end:
                self.state = 'Idle'
        return super().write(data)

    def _answer(self, cmd):
        super()._answer(cmd)
        if cmd.startswith('$J'):
            self.end = time.monotonic() + self.duration


def held_jog(port):
    tool = jog_tool(port)
    tool.CONTINUOUS_JOG_LEASE_S = 30.0      # the button stays down: no refresh timer runs here
    tool._continuous_jog_timer = MagicMock()
    op = tool.grbl._grbl_reserve('continuous jog', motion=True)
    tool._start_native_jog(op, MagicMock(), 'xplus', 600.0)
    return tool


def test_held_jog_ends_when_the_controller_stops_it_early():
    port = TimedJogGrbl(duration=0.0)       # a hardware feed hold and cancel: Idle long before the segment ends
    tool = held_jog(port)
    wait_for(lambda: tool.grbl._grbl_op is None)
    assert len(port.jogs()) == 1
    assert b'\x85' in port.written
    assert tool.grbl._grbl_recovery is None


@pytest.mark.parametrize('duration, status_delay', [(0.2, 0.0), (0.35, 0.0), (0.2, 0.3)],
                         ids=['nominal', 'acceleration-limited', 'slow-status'])
def test_held_jog_goes_on_after_a_complete_segment(duration, status_delay):
    port = TimedJogGrbl(duration, status_delay)
    tool = held_jog(port)
    wait_for(lambda: len(port.jogs()) >= 3)
    tool._stop_continuous_jog()
    wait_for(lambda: tool.grbl._grbl_op is None)
    assert tool.grbl._grbl_recovery is None

class EcutPort(EcutSenderPort):
    is_open = True


@pytest.mark.parametrize('operation, allowed', [('continuous jog', True), ('jog', False), ('command', False)])
def test_hold_on_ecut_takes_a_held_jog_only(operation, allowed):
    tool = make_stream_tool(EcutPort.__new__(EcutPort))
    tool.grbl._grbl_reserve(operation)
    assert (tool.action_allowed('hold') is None) is allowed


@pytest.fixture
def operation():
    return 'stream'


@pytest.fixture
def stopping(monkeypatch, operation):
    """A moving machine: Stop brakes while `operation` still holds the port. Workers and timers are queued."""
    queue = []
    monkeypatch.setattr(Sender.QtCore.QTimer, 'singleShot', lambda delay, fn: queue.append((delay, fn)))
    port = FakeGrbl()
    tool = make_stream_tool(port)
    tool.grbl._controller_state = 'Run'
    tool.app.worker_task.emit.side_effect = lambda task: queue.append((0, task['fcn']))
    op = tool.grbl._grbl_reserve(operation, motion=True)
    port.written.clear()
    tool.on_stream_stop()

    def pump(limit=200):
        # the retries and the workers; the watchdog timers (2 s and 7 s) do not run
        while limit and any(delay < 100 for delay, fn in queue):
            index = next(i for i, (delay, fn) in enumerate(queue) if delay < 100)
            queue.pop(index)[1]()
            limit -= 1

    return SimpleNamespace(tool=tool, port=port, op=op, pump=pump, queue=queue)


@pytest.mark.parametrize('operation', ['stream', 'command', 'probe'])
def test_second_stop_is_not_lost(stopping):
    stopping.tool.on_grbl_stop()
    stopping.pump(limit=3)
    assert b'\x18' not in stopping.port.written
    stopping.tool.grbl._grbl_release(stopping.op)
    stopping.pump()
    assert stopping.port.written.count(b'\x18') == 1


@pytest.mark.parametrize('end', ['disconnect', 'new connection', 'completed reset'])
def test_stop_request_does_not_reach_a_later_session(stopping, end):
    tool, port = stopping.tool, stopping.port
    tool.on_grbl_stop()
    other = FakeGrbl()
    if end == 'completed reset':
        tool.grbl._grbl_release(stopping.op)
        stopping.pump()
        assert port.written.count(b'\x18') == 1
    elif end == 'disconnect':
        tool.grbl._grbl_disconnect()
        tool.grbl._grbl_release(stopping.op)
    else:
        tool.grbl.grbl_ser_port = other
        tool.grbl._grbl_release(stopping.op)
    sent = port.written.count(b'\x18')
    for delay, fn in list(stopping.queue):
        fn()
    stopping.pump()
    assert port.written.count(b'\x18') == sent
    assert b'\x18' not in other.written


# rule 3: no cut while a tool setup is open

TOOL_PROGRAM = 'G21 G90\nG0 X10 Y10\nG1 Z-1 F300\nG1 X20\nT2 M6\nM0\nX30\n'
PLUNGE = 'G1 Z-1.0000 F300.0000'
APPLY, CLEAR = 'Apply Z correction', 'Forget reference'      # the labels of the Tool change tab
APPLY_ZERO = 'Apply Z zero'     # the Apply button of the removable plate


def tool_setup(mode):
    """A Sender with the real tool-change measurement; the reference tool has its plate contact at Z -30."""
    fake = ToolChangeFake(wcs_z=-20.0, start_z=-1.0, heights={(0.0, 0.0): -30.0})
    tool = make_stream_tool(fake, source=TOOL_PROGRAM)
    tool.app.collection.get_by_name.return_value.z_move = 5.0
    tool.app.options = dict(toolchange_options(mode), tools_grbl_m6_policy='pause', tools_grbl_status_ms=20)
    tool.app.app_units = tool.units = 'MM'
    tool._ecut_settings_capable = lambda port: False
    tool.toolchange = ToolChangeMeasurement()
    tool._toolchange_session_id, tool._toolchange_request_id = 1, 0
    tool._toolchange_busy, tool._toolchange_action = False, None
    tool.ui.toolchange_widget = MagicMock()
    tool.toolchange_result_sig = MagicMock()
    tool.toolchange_result_sig.emit.side_effect = tool._on_toolchange_result
    if mode == PLATE_FIXED:
        tool.on_toolchange_calibrate()
    fake.start_z = -1.0
    return tool, fake


def measure_longer_tool(tool, fake):
    fake.start_z, fake.x, fake.y = -1.0, 0.0, 0.0
    fake.heights = {(0.0, 0.0): -27.0}
    tool.on_toolchange_measure()
    assert tool.toolchange.state() == STATE_MEASURED


def in_job(tool, fake, state):
    """A streamed job that the controller stopped: 'Tool' is the native tool change, 'Hold' a feed hold."""
    assert tool.grbl._grbl_reserve('stream', motion=True) is not None
    tool.grbl._controller_state = fake.state = state


def message(tool):
    return tool.app.inform.emit.call_args.args[0]


BLOCKED = [(where, mode) for where in ('start', 'start from line', 'resume at the M6 pause', 'resume of the Tool state',
                                      'pendant resume', 'Space key')
           for mode in (PLATE_FIXED, PLATE_REMOVABLE)]


@pytest.mark.parametrize('where, mode', BLOCKED)
def test_open_measurement_blocks_the_cut(mode, where, monkeypatch):
    monkeypatch.setattr(Sender, 'ask_beside_stop', lambda *args: True)
    tool, fake = tool_setup(mode)
    if where in ('resume at the M6 pause', 'pendant resume', 'Space key'):
        tool.on_start()
        assert tool._tool_pause is not None
    measure_longer_tool(tool, fake)
    if where == 'resume of the Tool state':
        in_job(tool, fake, 'Tool')
    tool._choose_start_line = Mock(return_value=3)
    action = 'start' if where.startswith('start') else 'resume'
    before = len(fake.written)
    tool.app.inform.emit.reset_mock()
    if action == 'start':
        tool.on_start()
    elif where == 'pendant resume':
        tool._pendant, tool._pendant_refused, tool._pendant_data = MagicMock(), Mock(), {}
        tool._on_pendant_request('resume', {}, tool._pendant_generation)
    elif where == 'Space key':
        SenderKeys._hold_resume(tool)
    else:
        assert tool._on_resume_button() is False
    assert [data for data in fake.written[before:] if data != b'?'] == []
    tool._choose_start_line.assert_not_called()
    reason = tool.action_allowed(action)
    assert (APPLY if mode == PLATE_FIXED else APPLY_ZERO) in reason
    assert (CLEAR in reason) is (mode == PLATE_FIXED)       # a removable plate has no such button
    if where == 'pendant resume':
        assert tool._pendant_refused.call_args.args[1] == reason
    elif where != 'Space key':                              # the keys do not report a refused action
        assert reason in message(tool)
    tool._apply_machine_state()
    button = tool.ui.start_button if action == 'start' else tool.ui.hold_button
    assert button.setEnabled.call_args.args == (False,)
    assert reason in button.setToolTip.call_args.args[0]


@pytest.mark.parametrize('way_out, offset_z, mode', [('apply', -17.0, PLATE_FIXED), ('clear', -20.0, PLATE_FIXED),
                                                     ('apply', None, PLATE_REMOVABLE)])
def test_applied_or_cleared_measurement_permits_resume(way_out, offset_z, mode, monkeypatch):
    monkeypatch.setattr(Sender, 'ask_beside_stop', lambda *args: True)
    tool, fake = tool_setup(mode)
    tool.on_start()
    measure_longer_tool(tool, fake)
    tool._apply_machine_state()
    assert tool.ui.hold_button.setEnabled.call_args.args == (False,)
    if way_out == 'apply':
        tool.on_toolchange_apply()
        if mode == PLATE_REMOVABLE:
            tool.on_toolchange_acknowledge()
        tool._apply_machine_state()     # in the app the end of the Apply operation does this
    else:
        tool.on_toolchange_clear()

    assert tool.ui.hold_button.setEnabled.call_args.args == (True,)
    # the Z work offset of the controller at the moment of the first plunge
    at_plunge = []
    fake.command_hook = lambda cmd: at_plunge.append(fake.wcs_z) if cmd == PLUNGE else None
    assert tool._on_resume_button() is True
    assert 'X30' in fake.commands()
    if offset_z is None:        # removable plate: the offset is the plate thickness at the new contact
        offset_z = fake.wcs_z
        assert offset_z != -20.0
    assert at_plunge == [pytest.approx(offset_z)]
    assert bool([c for c in fake.commands() if c.startswith('G10')]) is (way_out == 'apply')


@pytest.mark.parametrize('situation', ['idle', 'M6 pause'])
def test_open_measurement_keeps_the_safe_actions(situation):
    tool, fake = tool_setup(PLATE_FIXED)
    if situation == 'M6 pause':
        tool.on_start()
    actions = ('stop', 'reset', 'jog', 'zero', 'console')
    before = [tool.action_allowed(action) for action in actions]
    measure_longer_tool(tool, fake)
    assert [tool.action_allowed(action) for action in actions] == before
    assert tool.action_allowed('jog') is None


@pytest.mark.parametrize('route', ['button', 'pendant', 'Space'])
@pytest.mark.parametrize('applied', [False, True])
def test_removable_plate_resume_of_a_held_job(route, applied):
    tool, fake = tool_setup(PLATE_REMOVABLE)
    measure_longer_tool(tool, fake)
    if applied:
        tool.on_toolchange_apply()
        tool.on_toolchange_acknowledge()
    else:
        tool._plate_on_board = False        # isolate the unapplied work Z from the physical plate
    in_job(tool, fake, 'Hold')
    if route == 'button':
        tool._on_resume_button()
    elif route == 'pendant':
        tool._pendant, tool._pendant_refused, tool._pendant_data = MagicMock(), Mock(), {}
        tool._pendant_set(connected=True, report_time=tool._pendant_now(), report_session=tool._pendant_session())
        tool._on_pendant_request('resume', {'seq': SenderPendant.PendantServer.state_number(),
                                          'machine': tool._pendant_machine()}, tool._pendant_generation)
    else:
        SenderKeys._hold_resume(tool)
    assert (b'~' in fake.written) is applied


@pytest.mark.parametrize('mode', [PLATE_FIXED, PLATE_REMOVABLE])
def test_manual_cuts_wait_for_the_measured_z(mode):
    tool, fake = tool_setup(mode)
    measure_longer_tool(tool, fake)
    tool.ui.spindle_rpm_entry.get_value.return_value = 1200

    def cuts():
        before = len(fake.written)
        console(tool, 'G1 X1 F100')
        tool.run_macro(['G1 X2 F100'])
        tool.on_spindle_button(True)
        return [line.strip() for line in fake.written[before:] if line != b'?']

    assert cuts() == []
    before = len(fake.written)
    console(tool, '$G')
    assert b'$G' in [line.strip() for line in fake.written[before:]]
    tool.on_toolchange_apply()
    if mode == PLATE_REMOVABLE:
        tool.on_toolchange_acknowledge()
    assert cuts() == [b'G1 X1 F100', b'G1 X2 F100', b'M3 S1200']


def test_plate_answer_only_allows_the_original_cut(parent, subtests):
    for change in ('home', 'state', 'epoch', 'controller', 'position', None):
        with subtests.test(str(change)):
            tool, fake = tool_setup(PLATE_REMOVABLE)
            tool.app.ui = parent
            tool._plate_on_board = True
            replacement = FakeGrbl()

            def answer(box):
                if change == 'home':
                    tool._machine_reference_changed('home')
                elif change == 'state':
                    tool.grbl._controller_state = 'Alarm'
                elif change == 'epoch':
                    tool.grbl._grbl_safety_generation += 1
                elif change == 'controller':
                    tool.grbl.grbl_ser_port = replacement
                elif change == 'position':
                    tool._last_work = (1, 2, 3)
                click('Yes')(box)

            seen = []
            while_open(answer, seen)
            console(tool, 'G1 X1 F100')
            assert seen == [None]
            assert ('G1 X1 F100' in fake.commands() + replacement.commands()) is (change is None)


@pytest.mark.parametrize('home', [True, False])
def test_profile_approval_expires_on_home(tmp_path, parent, home, monkeypatch):
    workflow = test_gcode_sender_workflow.SenderMachineProfileBlockTest()
    tool, fake = workflow.make_stream(str(tmp_path), True, workflow.MARKED)
    del tool._confirm_profile_stream
    ask = Sender.ask_beside_stop
    monkeypatch.setattr(Sender, 'ask_beside_stop', lambda ui, title, text: ask(parent, title, text))

    def answer(box):
        if home:
            tool._machine_reference_changed('home')
        click('Yes')(box)

    seen = []
    while_open(answer, seen)
    tool.on_start()
    assert seen == [None]
    assert bool(workflow.streamed(fake)) is not home


def test_ecut_confirmation_does_not_block_stop_or_confirm_a_replaced_request(parent, subtests):
    for answer in ('Yes', 'No'):
        with subtests.test(answer):
            tool, port = tool_setup(PLATE_REMOVABLE)
            tool.app.ui = parent
            token = port.tool_change_token = object()
            port.pending_tool_change = 2
            port.confirm_tool_change = Mock()
            tool._reset_now = Mock()

            def replace(box):
                port.tool_change_token = object()
                click(answer)(box)

            seen = []
            while_open(replace, seen)
            tool._on_ecut_tool_change(port, 2, token)
            assert seen == [None]
            port.confirm_tool_change.assert_not_called()
            tool._reset_now.assert_not_called()


def test_start_keeps_the_job_approved_before_the_plate_question(monkeypatch, subtests):
    for change in ('target', 'source', 'settings', None):
        with subtests.test(str(change)):
            fake = FakeGrbl()
            tool = make_stream_tool(fake, source='G21\nG90\nG1 X1 F100')
            tool._plate_on_board = True

            def answer(*args):
                if change == 'target':
                    from copy import copy
                    tool.app.collection.get_by_name.return_value = copy(tool._target())
                elif change == 'source':
                    tool._target().source_file = 'G21\nG90\nG1 X2 F100'
                elif change == 'settings':
                    tool.app.options['tools_grbl_spindle_dwell'] = 7
                return True

            with monkeypatch.context() as scoped:
                scoped.setattr(Sender, 'ask_beside_stop', answer)
                result = tool.on_start()
                if change:
                    assert not fake.written
                    assert result is False
                else:
                    assert 'G1 X1 F100' in fake.commands()


@pytest.mark.parametrize('line', ['$G', '$H'])
def test_macro_buttons_keep_maintenance_but_not_a_move_before_home(parent, line):
    from appPlugins.ToolGcodeSender.SenderMacros import MacroPage

    tool, fake = tool_setup(PLATE_FIXED)
    measure_longer_tool(tool, fake)
    page = tool.macro_page = MacroPage(tool, parent)
    mixed = ['G0 Z5', '$H']
    page.buttons()[:] = [dict(name='Maintenance', tip='', lines=[line]), dict(name='Move', tip='', lines=mixed)]
    page.rebuild()
    tool._apply_machine_state()
    before = len(fake.written)
    page.grid.itemAt(1).widget().click()
    assert not tool.run_macro(mixed)
    assert not fake.written[before:]
    page.grid.itemAt(0).widget().click()
    assert line.encode() in [data.strip() for data in fake.written[before:]]
    if line == '$G':
        tool.on_toolchange_apply()
    tool._apply_machine_state()
    before = len(fake.written)
    page.grid.itemAt(1).widget().click()
    assert [data.strip() for data in fake.written[before:] if data not in (b'?', b'$N\n')] == [b'G0 Z5', b'$H']


@pytest.mark.parametrize('mode', [PLATE_FIXED, PLATE_REMOVABLE])
@pytest.mark.parametrize('hold', ['M0 at the M6 pause', 'safety door with no job', 'console M6'])
def test_resume_of_a_hold_without_a_job_keeps_the_measurement(hold, mode, monkeypatch):
    """Only a job stream stops the operator from Apply: after every other hold the measurement is still open."""
    monkeypatch.setattr(Sender, 'ask_beside_stop', lambda *args: True)
    tool, fake = tool_setup(mode)
    paused = hold == 'M0 at the M6 pause'
    if paused:
        tool.on_start()
    measure_longer_tool(tool, fake)
    # a console or macro line that waits in its M0 holds the port; a door with no job has no operation
    op = tool.grbl._grbl_reserve('command', motion=True) if paused else None
    tool.grbl._controller_state = fake.state = {'M0 at the M6 pause': 'Hold', 'console M6': 'Tool',
                                                'safety door with no job': 'Door'}[hold]
    assert tool._on_resume_button() is True and b'~' in fake.written
    if op is not None:
        tool.grbl._grbl_release(op)
    tool.grbl._controller_state = fake.state = 'Idle'

    action, run = ('resume', tool._on_resume_button) if paused else ('start', tool.on_start)
    assert (APPLY if mode == PLATE_FIXED else APPLY_ZERO) in tool.action_allowed(action)
    before = len(fake.written)
    run()
    assert [data for data in fake.written[before:] if data != b'?'] == []

    tool.on_toolchange_apply()
    if mode == PLATE_REMOVABLE:
        tool.on_toolchange_acknowledge()
    assert tool.action_allowed(action) is None
    plunge = PLUNGE if paused else 'G1 Z-1 F300'
    at_plunge = []
    fake.command_hook = lambda cmd: at_plunge.append(fake.wcs_z) if cmd == plunge else None
    run()
    assert at_plunge == [pytest.approx(fake.wcs_z)] and fake.wcs_z != -20.0     # the new tool's offset


@pytest.mark.parametrize('mode, measured, held', [
    (PLATE_FIXED, True, 'Door:0'), (PLATE_REMOVABLE, True, 'Door:0'), (PLATE_FIXED, False, 'Door:0'),
    (PLATE_REMOVABLE, False, 'Hold:0')])
def test_resume_ends_a_door_or_hold_at_the_tool_pause_without_the_job(mode, measured, held, monkeypatch):
    question = Mock(return_value=True)
    monkeypatch.setattr(Sender, 'ask_beside_stop', question)
    tool, fake = tool_setup(mode)
    tool.on_start()
    if measured:
        measure_longer_tool(tool, fake)
    tool.grbl._controller_state, fake.state = held.split(':')[0], held

    assert tool.action_allowed('resume') is None
    before = len(fake.written)
    assert tool._on_resume_button() is True
    assert [data for data in fake.written[before:] if data != b'?'] == [b'~']
    assert 'press Resume again' in message(tool)
    assert tool._tool_pause is not None
    assert (tool.toolchange.state() == STATE_MEASURED) is measured
    question.assert_not_called()

    tool.grbl._controller_state = fake.state = 'Idle'
    if measured:
        before = len(fake.written)
        assert tool._on_resume_button() is False
        assert [data for data in fake.written[before:] if data != b'?'] == []
        tool.on_toolchange_apply()
        if mode == PLATE_REMOVABLE:
            tool.on_toolchange_acknowledge()
    at_plunge = []
    fake.command_hook = lambda cmd: at_plunge.append(fake.wcs_z) if cmd == PLUNGE else None
    assert tool._on_resume_button() is True
    assert 'X30' in fake.commands()
    assert at_plunge == [pytest.approx(fake.wcs_z)]
    assert (fake.wcs_z != -20.0) is measured


@pytest.mark.parametrize('door', ['Door:1', 'Door:2', 'Door:3'])
def test_resume_with_an_open_door_at_the_tool_pause_writes_nothing(door):
    tool, fake = tool_setup(PLATE_FIXED)
    tool.on_start()
    measure_longer_tool(tool, fake)
    tool.grbl._controller_state, fake.state = 'Door', door
    before = len(fake.written)
    assert tool._on_resume_button() is False
    assert [data for data in fake.written[before:] if data != b'?'] == []
    assert 'door' in message(tool)
    assert tool._tool_pause is not None and tool.toolchange.state() == STATE_MEASURED


def test_plate_that_is_still_on_the_board_blocks_each_cut(monkeypatch):
    monkeypatch.setattr(Sender, 'ask_beside_stop', lambda *args: True)
    tool, fake = tool_setup(PLATE_REMOVABLE)
    tool.on_start()
    measure_longer_tool(tool, fake)
    tool.on_toolchange_apply()
    before = len(fake.written)
    assert tool.run_macro(['G1 X1 F100']) is False
    assert tool._on_resume_button() is False
    console(tool, 'M3 S100')
    assert [data for data in fake.written[before:] if data != b'?'] == []
    assert all('probe plate' in tool.action_allowed(action) for action in ('resume', 'macro', 'spindle'))
    tool.on_toolchange_acknowledge()
    assert tool._on_resume_button() is True


# a feed hold of a job: Forget reference works there
def test_feed_hold_with_a_fixed_plate_has_a_way_out():
    tool, fake = tool_setup(PLATE_FIXED)
    measure_longer_tool(tool, fake)
    in_job(tool, fake, 'Hold')
    assert tool._on_resume_button() is False
    assert b'~' not in fake.written
    tool.on_toolchange_clear()
    tool._on_resume_button()
    assert b'~' in fake.written


# rule 4: a new machine reference makes old positions invalid


class EdgeGrbl(LevellingGrbl):
    """machine position = physical position - origin. $H moves to the switches and makes a new machine zero."""

    def __init__(self):
        super().__init__()
        self.origin = [0.0, 0.0, 0.0]       # not homed
        self.phys = [20.0, 30.0, -1.0]
        self.wco = [0.0, 0.0, 0.0]
        self.edge_phys = 25.0               # the board edge (physical X); the tool diameter is 2 mm

    def _machine(self):
        return ','.join('%.3f' % (p - o) for p, o in zip(self.phys, self.origin))

    def _answer(self, cmd):
        wco = ','.join('%.3f' % value for value in self.wco)
        word = ''.join(cmd.split()).replace('/', '').upper()
        if word.startswith('$H') and '=' not in word:
            if '$H' in self.replies:
                self._send(*self.replies['$H'])
                return
            self.origin = [-100.0, -100.0, 0.0]     # the switches: the tool keeps its place on the board
            self.phys[2] = -1.0                     # and goes down again to probe
            self._send('ok')
        elif cmd in self.replies:
            self._send(*self.replies[cmd])
        elif cmd == '\x18':
            self._send("Grbl 1.1h ['$' for help]")
        elif cmd == '?':
            self._send('<Idle|MPos:%s|WCO:%s|FS:0,0>' % (self._machine(), wco))
        elif cmd == '$N':
            self._send('$N0=', '$N1=', 'ok')      # empty startup blocks, as a stock controller reports them
        elif cmd == '$$':
            self._send('$13=0', 'ok')
        elif cmd == '$G':
            self._send('[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]', 'ok')
        elif cmd == '$#':
            self._send('[G54:%s]' % wco, '[G92:0.000,0.000,0.000]', '[TLO:0.000]', 'ok')
        elif cmd.startswith('G10 L20 P1'):
            for value in cmd.split()[3:]:
                index = 'XYZ'.index(value[0])
                self.wco[index] = self.phys[index] - self.origin[index] - float(value[1:])
            self._send('ok')
        elif cmd.startswith(('G38.2', 'G0 ')):
            for value in cmd.split()[1:]:
                if value[0] in 'XYZ':
                    index = 'XYZ'.index(value[0])
                    self.phys[index] = float(value[1:]) + self.wco[index] + self.origin[index]
            if cmd.startswith('G38.2'):
                self.phys[0] = self.edge_phys - 1.0
                self._send('[PRB:%s:1]' % self._machine(), 'ok')
            else:
                self._send('ok')
        else:
            self._send('ok')


def probe_edge(tool):
    tool.on_grbl_edge_probe()
    assert tool._edge_result is not None
    tool._apply_machine_state()             # in the app the end of the operation does this


def edge_tool():
    """A connected Sender with a probed +X edge, on a machine that was not homed."""
    fake = EdgeGrbl()
    tool = make_stream_tool(fake)
    tool.app.app_units = tool.units = 'MM'
    tool.grbl._grbl_identity_pending = False
    tool.machine_reference_sig = MagicMock()
    tool.machine_reference_sig.emit.side_effect = tool._machine_reference_changed
    tool._plate_on_board = False
    tool._single_axis_homing_axes = lambda: 'X'
    ui = tool.ui
    ui.edge_probe_travelz_entry.get_value.return_value = 5.0
    ui.edge_probe_distance_entry.get_value.return_value = 20.0
    ui.edge_probe_feed_entry.get_value.return_value = 100.0
    ui.edge_probe_pulloff_entry.get_value.return_value = 2.0
    ui.edge_probe_axis_radio.get_value.return_value = 'xplus'
    ui.edge_tool_dia_entry.get_value.return_value = 2.0
    probe_edge(tool)
    return tool, fake


def pendant_home(tool):
    tool._pendant, tool._pendant_refused, tool._pendant_data = MagicMock(), Mock(), {}
    tool.app.options['tools_grbl_pendant_motion'] = True
    tool._pendant_set(connected=True, report_time=tool._pendant_now(), report_session=tool._pendant_session())
    tool._on_pendant_request('home', {'seq': SenderPendant.PendantServer.state_number(),
                                    'machine': tool._pendant_machine()}, tool._pendant_generation)
    tool._pendant_refused.assert_not_called()


def disconnect(tool):
    tool.grbl._grbl_disconnect()
    tool._on_grbl_port_closed()


def ecut_reference(tool):
    dialog = tool._ecut_motion_dialog = MagicMock()
    tool._refresh_ecut_motion_io = lambda: None
    tool._on_ecut_motion_result((tool.grbl.grbl_ser_port, dialog, 'reference', None, None))


NEW_REFERENCE = {
    'Home button': lambda tool: tool.on_grbl_homing(),
    'single-axis Home': lambda tool: tool._start_homing('X'),
    'console $H': lambda tool: console(tool, '$H'),
    'console $h x': lambda tool: console(tool, ' $h x'),
    'console /$H with a comment': lambda tool: console(tool, '/$H (home'),
    'macro $H': lambda tool: tool.run_macro(['$H']),
    'pendant Home': pendant_home,
    'Reset': lambda tool: tool.on_grbl_reset(),
    'disconnect': disconnect,
    'E-Cut reference': ecut_reference,
}


def zero_button_enabled(tool):
    name, args, _kwargs = tool.ui.edge_set_zero_button.method_calls[-1]
    return args[0] if name == 'setEnabled' else not args[0]


def assert_old_result_is_gone(tool, fake):
    tool._apply_machine_state()
    assert not zero_button_enabled(tool)
    tool.on_edge_set_zero()
    assert [text for text in fake.commands() if text.startswith('G10')] == []


@pytest.mark.parametrize('path', NEW_REFERENCE)
def test_new_reference_drops_the_edge_result(path):
    tool, fake = edge_tool()
    assert zero_button_enabled(tool)
    NEW_REFERENCE[path](tool)
    assert_old_result_is_gone(tool, fake)


@pytest.mark.parametrize('path', ['Home button', 'console $H', 'macro $H'])
def test_failed_home_drops_the_edge_result(path):
    tool, fake = edge_tool()
    fake.replies['$H'] = ['ALARM:9']
    NEW_REFERENCE[path](tool)
    assert_old_result_is_gone(tool, fake)


def refused_home_button(tool):
    tool.grbl._grbl_start_op = lambda *args, **kwargs: False
    tool.on_grbl_homing()


def refused_console(tool):
    tool.grbl._grbl_start_op = lambda *args, **kwargs: False
    console(tool, '$H')


def macro_stopped_before_home(tool):
    tool.grbl.grbl_ser_port.replies['G0 X1'] = ['error:20']
    tool.run_macro(['G0 X1', '$H'])
    assert '$H' not in tool.grbl.grbl_ser_port.commands()


@pytest.mark.parametrize('line', [
    refused_home_button, refused_console, macro_stopped_before_home,
    lambda tool: console(tool, '$HX=1'), lambda tool: console(tool, '$$'), lambda tool: console(tool, 'G0 Z5'),
    lambda tool: tool.run_macro(['G0 Z5 ($H)']),
], ids=['refused Home', 'refused console $H', 'macro that stops before $H', 'console other $ line', 'console $$',
        'console move', 'macro with $H in a comment'])
def test_refused_home_keeps_the_edge_result(line):
    tool, fake = edge_tool()
    line(tool)
    assert tool._edge_result is not None


@pytest.mark.parametrize('path', ['console $H', 'macro $H'])
def test_typed_home_retires_the_tool_measurement(path):
    """As the Home button does: a later Apply must not use a contact of the old machine zero."""
    tool, fake = tool_setup(PLATE_FIXED)
    measure_longer_tool(tool, fake)
    NEW_REFERENCE[path](tool)
    before = len(fake.written)
    tool.on_toolchange_apply()
    assert not [data for data in fake.written[before:] if data.startswith(b'G10')]


def test_set_zero_after_a_new_probe():
    tool, fake = edge_tool()
    tool.on_grbl_homing()
    probe_edge(tool)
    tool.on_edge_set_zero()
    assert [text for text in fake.commands() if text.startswith('G10')] == ['G10 L20 P1 X-3']
    assert fake.wco[0] + fake.origin[0] == pytest.approx(fake.edge_phys, abs=1e-9)


def g10_writes(fake):
    return [text for text in fake.commands() if text.startswith('G10')]


def test_set_zero_refused_when_live_report_units_changed_then_a_fresh_probe():
    tool, fake = edge_tool()
    fake.replies['$$'] = ['$13=1', 'ok']          # $13 changed without the Sender seeing it; its cache still says mm
    tool.on_edge_set_zero()
    assert g10_writes(fake) == []
    fake.replies['$$'] = ['$13=0', 'ok']
    fake.phys[2] = -1.0       # the first probe lifted the tool to the travel Z; lower it back to the probing height
    probe_edge(tool)
    tool.on_edge_set_zero()
    assert g10_writes(fake) == ['G10 L20 P1 X-3']


def test_set_zero_refused_when_the_live_report_units_cannot_be_read():
    tool, fake = edge_tool()
    fake.replies['$$'] = ['ok']
    tool.on_edge_set_zero()
    assert g10_writes(fake) == []


def test_set_zero_refused_when_the_active_wcs_is_rotated():
    tool, fake = edge_tool()
    fake.replies['$#'] = ['[G54:0.000,0.000,0.000:90]', '[G92:0.000,0.000,0.000]', '[TLO:0.000]', 'ok']
    tool.on_edge_set_zero()
    assert g10_writes(fake) == []


@pytest.mark.parametrize('wco, allowed', [(5.0, True), (9.0, False)], ids=['wco_matches_active', 'wco_conflicts_active'])
def test_set_zero_without_a_g92_record_needs_a_coherent_wco(wco, allowed):
    tool, fake = edge_tool()
    fake.wco = [wco, 0.0, 0.0]
    fake.replies['$#'] = ['[G54:5.000,0.000,0.000]', '[TLO:0.000]', 'ok']
    tool.on_edge_set_zero()
    assert g10_writes(fake) == (['G10 L20 P1 X-3'] if allowed else [])


def test_set_zero_without_a_g92_record_or_a_wco_report_is_refused():
    tool, fake = edge_tool()
    fake.replies['$#'] = ['[G54:0.000,0.000,0.000]', '[TLO:0.000]', 'ok']
    fake.replies['?'] = ['<Idle|MPos:22.000,30.000,-1.000|FS:0,0>']
    tool.on_edge_set_zero()
    assert g10_writes(fake) == []


def test_set_zero_preserves_a_wcs_change_in_machine_coordinates():
    tool, fake = edge_tool()
    fake.replies['$G'] = ['[GC:G0 G55 G17 G21 G90 G94 M5 M9 T0 F0 S0]', 'ok']
    fake.replies['$#'] = ['[G54:0.000,0.000,0.000]', '[G55:10.000,0.000,0.000]',
                          '[G92:0.000,0.000,0.000]', '[TLO:0.000]', 'ok']
    tool.on_edge_set_zero()
    assert g10_writes(fake) == ['G10 L20 P2 X-3']


def test_set_zero_preserves_the_inch_report_conversion():
    tool, fake = edge_tool()
    fake.replies['$$'] = ['$13=1', 'ok']
    fake.replies['$#'] = ['[G54:0.0000,0.0000,0.0000]', '[G92:0.0000,0.0000,0.0000]', '[TLO:0.0000]', 'ok']
    fake.replies['?'] = ['<Idle|MPos:0.5000,0.0000,0.0000|WCO:0.0000,0.0000,0.0000|FS:0,0>']
    tool.grbl._grbl_report_inches = True
    tool._edge_result = {'units': 'MM', 'safety_generation': tool.grbl._grbl_safety_generation,
                         'frame': ('G54', (0.0, 0.0, 0.0), True), 'report_inches': True,
                         'kind': 'edge', 'contacts': {'xplus': (25.4, 0.0, 0.0)}, 'contact': (25.4, 0.0, 0.0)}
    tool.on_edge_set_zero()
    assert g10_writes(fake) == ['G10 L20 P1 X-13.7']


def test_probe_result_of_before_the_home_is_not_stored():
    """The result of the worker can still wait in the event queue when the Home starts."""
    tool, fake = edge_tool()
    queued = []
    tool.edge_probe_result_sig.emit.side_effect = queued.append
    fake.phys[2] = -1.0
    tool.on_grbl_edge_probe()
    assert [result['kind'] for result in queued] == ['edge']
    tool.on_grbl_homing()
    for result in queued:
        tool._on_edge_probe_result(result)
    assert_old_result_is_gone(tool, fake)


# rule 5: a tool pause owns its commands and outputs

JOG = '$J=G91 X1 F100'
TWO_CHANGES = 'G21\nM6\nG1 X1\nG1 X2\nM6\nG1 X3\n'


def queued_at_the_tool_state_end(command, end):
    """
    A native M6 that ends with a Cycle Start at the machine, while `command` is queued and not sent (probe V3/c2).
    `end`: the first status report after it, 'Idle' or 'Run'.
    """
    fake = NativeToolFake()
    tool = make_stream_tool(fake, source=TWO_CHANGES)
    tool.grbl._grbl_caps = {'manual_tool_change': True}
    seen = SimpleNamespace(external=False, queued=None, resume=None, ticks=0, reader=None, answers=[])
    read = fake.readline
    deadline = time.monotonic() + 10

    def readline():
        time.sleep(0.001)
        assert time.monotonic() < deadline, fake.written
        line = read()
        text = line.decode(errors='replace')
        pending = tool.grbl._grbl_tool_change_pending
        changes = fake.written.count(b'M6\n')
        if pending and changes == 1 and not seen.external:
            seen.external = True            # the operator presses Cycle Start at the machine
            fake.tool_waiting = False
            fake.state = 'Run' if end == 'Run' else 'Idle'
            fake._send('ok')
        elif seen.external and seen.queued is None and pending and text.startswith('<%s' % end):
            if command == '$#':             # the Sender reads the offsets itself and waits for the answer
                seen.reader = threading.Thread(
                    target=lambda: seen.answers.append(tool._read_tool_report('$#')), daemon=True)
                seen.reader.start()
                while not tool.grbl._grbl_tool_commands:
                    time.sleep(0.001)
                seen.queued = True
            else:
                seen.queued = tool._grbl_queue_tool_command(command)
        if seen.queued and end == 'Run':
            fake.state = 'Idle'
        if seen.queued and changes == 1 and b'G1 X1\n' in fake.written and seen.resume is None:
            count = len(fake.written)
            tool.grbl._controller_state, tool._hold_substate = 'Hold', '0'
            tool._send_cycle_start()
            seen.resume = fake.written[count:]
        if changes == 2 and fake.tool_waiting:
            seen.ticks += 1
            if seen.ticks > 20 and not tool.grbl._grbl_tool_command_busy:
                fake.tool_waiting, fake.state = False, 'Idle'
                fake._send('ok')
        return line

    fake.readline = readline
    tool.on_start()
    return tool, fake, seen


@pytest.mark.parametrize('command, end', [(JOG, 'Idle'), ('$TPW', 'Run')])
def test_queued_tool_command_ends_with_its_tool_state(command, end):
    tool, fake, seen = queued_at_the_tool_state_end(command, end)
    assert seen.queued is True
    assert (command + '\n').encode() not in fake.written
    assert b'~' in seen.resume          # a later hold resumes
    told = [c for c in tool.app.inform.emit.call_args_list if 'was not sent' in c.args[0]]
    assert len(told) == 1
    assert ended_how(tool) == 'finished'


def test_console_line_in_the_native_tool_state_goes_through_the_job():
    fake = NativeToolFake()
    tool = make_stream_tool(fake, source='G21\nM6\nG1 X1\n')
    tool.grbl._grbl_caps = {'manual_tool_change': True}
    typed = []
    deadline = time.monotonic() + 10

    def operator():
        assert time.monotonic() < deadline, fake.written
        if not (fake.tool_waiting and tool.grbl._grbl_tool_change_pending):
            return
        if not typed:
            tool.grbl._controller_state = 'Tool'        # the app sets it from the status reports
            typed.append(True)
            console(tool, JOG)
        elif (JOG + '\n').encode() in fake.written and not tool.grbl._grbl_tool_command_busy:
            tool._on_resume_button()

    fake.read_hook = operator
    tool.on_start()
    assert ended_how(tool) == 'finished'
    assert fake.written.index((JOG + '\n').encode()) < fake.written.index(b'G1 X1\n')


def test_dropped_offset_read_ends_its_wait():
    tool, fake, seen = queued_at_the_tool_state_end('$#', 'Idle')
    seen.reader.join(2.0)                   # the reader would wait 5 s for a reply that can not come
    assert not seen.reader.is_alive() and seen.answers == [None]


def native_tool_state():
    """A native grblHAL M6 job with the coolant on."""
    fake = NativeToolFake()
    tool = make_stream_tool(fake, source='G21\nM8\nM6\nG1 X1\n')
    tool.grbl._grbl_caps = {'manual_tool_change': True}
    return tool, fake


def test_tool_command_on_the_wire_keeps_its_reply():
    tool, fake = native_tool_state()
    seen = SimpleNamespace(queued=False, ended=False, busy=[], ticks=0)
    read, answer = fake.readline, fake._answer
    fake._answer = lambda cmd: None if cmd == JOG else answer(cmd)      # the ok of the jog is late
    deadline = time.monotonic() + 10

    def readline():
        time.sleep(0.001)
        assert time.monotonic() < deadline, fake.written
        line = read()
        if tool.grbl._grbl_tool_change_pending and not seen.queued:
            seen.queued = tool._grbl_queue_tool_command(JOG)
        elif seen.queued and not seen.ended and (JOG + '\n').encode() in fake.written:
            seen.ended = True
            fake.tool_waiting, fake.state = False, 'Idle'      # the reports say so before the replies come
        elif seen.ended and not tool.grbl._grbl_tool_change_pending:
            seen.ticks += 1
            seen.busy.append(tool.grbl._grbl_tool_command_busy)
            if seen.ticks == 5:
                fake._send('ok')        # the jog
                fake._send('ok')        # the M6
        return line

    fake.readline = readline
    tool.on_start()
    assert seen.busy[:5] == [True] * 5
    assert not tool.grbl._grbl_tool_command_busy
    assert not [c for c in tool.app.inform.emit.call_args_list if 'was not sent' in c.args[0]]
    assert ended_how(tool) == 'finished'
    assert b'M9\n' not in fake.written          # the firmware owns the outputs in the native Tool state


def coolant_pause(program, job_coolant=(), reported=None, replies=None):
    """A host M6 pause of `program`; job_coolant: what `$G` reports before the job."""
    tool, fake = tool_setup(PLATE_FIXED)
    tool.app.collection.get_by_name.return_value.source_file = program
    words = ' '.join('M%d' % m for m in job_coolant) or 'M9'
    fake.replies['$G'] = ['[GC:G0 G54 G17 G21 G90 G94 M5 %s T0 F0 S0]' % words, 'ok']
    if reported is not None:
        tool.sender_io.acc_states = {'Flood': reported == 'Flood', 'Mist': reported == 'Mist'}
    fake.replies.update(replies or {})
    fake.written.clear()
    tool.on_start()
    return tool, fake


def coolant_program(before_pause):
    return 'G21 G90\nG0 X10 Y10\nM3 S1000\n%sG1 Z-1 F300\nG1 X20\nG0 Z2\nT2 M6\nX30\n' % before_pause


def outputs(written):
    return [data for data in written if data.strip() in (b'M5', b'M7', b'M8', b'M9')]


@pytest.mark.parametrize('program, job, reported, restored', [
    ('M8\n', (), None, [b'M8\n']),
    ('M7\n', (), None, [b'M7\n']),
    ('', (8,), None, [b'M8\n']),            # on before the job
    ('', (), 'Flood', []),                  # switched on by the operator
    ('', (), None, None),
    ('M8\nM9\n', (), None, None),
])
def test_coolant_stops_at_the_tool_pause(program, job, reported, restored):
    tool, fake = coolant_pause(coolant_program(program), job, reported)
    assert tool._tool_pause is not None
    at_pause = [data for data in fake.written if data in (b'M5\n', b'M9\n')]
    if restored is None:
        # only the program's own M9
        assert at_pause == ([b'M9\n'] if program else []) + [b'M5\n']
        return
    assert fake.written[fake.written.index(b'M5\n') + 1:].count(b'M9\n') == 1
    start = len(fake.written)
    tool._on_resume_button()
    assert ended_how(tool) == 'finished'
    after = fake.written[start:]
    assert [data for data in after if data in (b'M7\n', b'M8\n')] == restored
    spindle = next(i for i, data in enumerate(after) if data.startswith(b'M3'))
    plunge = next(i for i, data in enumerate(after) if data.startswith(b'G1 Z'))
    for word in restored:
        assert spindle < after.index(word) < plunge


@pytest.mark.parametrize('refused', ['M5', 'M9'])
def test_refused_output_stop_fails_the_tool_pause(refused):
    tool, fake = coolant_pause(coolant_program('M8\n'), replies={refused: ['error:20']})
    assert tool._tool_pause is None
    assert ended_how(tool) == 'error'


@pytest.mark.parametrize('stop_at', ['M5', 'in the pause'])
def test_no_coolant_word_after_a_stop_in_the_tool_pause(stop_at):
    tool, fake = tool_setup(PLATE_FIXED)
    tool.app.collection.get_by_name.return_value.source_file = coolant_program('M8\n')
    write, at = fake.write, []

    def stopping_write(data):
        result = write(data)
        if stop_at == 'M5' and data == b'M5\n' and not at:
            operator = threading.Thread(target=tool.on_grbl_stop, daemon=True)    # Stop while the reply is due
            operator.start()
            operator.join(2.0)
            at.append(len(fake.written))
        return result

    fake.write = stopping_write
    fake.written.clear()
    tool.on_start()
    if stop_at != 'M5':
        tool.on_grbl_stop()
        at.append(len(fake.written))
        tool._on_resume_button()
    assert at and tool._tool_pause is None
    words = (b'M7\n', b'M8\n', b'M9\n') if stop_at == 'M5' else (b'M7\n', b'M8\n')
    assert not [data for data in fake.written[at[0]:] if data in words]

# rule 7: the sent motion is the intended motion

def _bowed(x, y):
    """A board bowed up 0.3 mm along Y = 50."""
    return 0.3 * (1.0 - abs(y - 50.0) / 50.0)


def _levelled(source, height, path, seg=(0.0, 0.0), segmented=True):
    """:return: (levelled lines or None, messages) of the Sender start or of the Levelling plugin."""
    from appPlugins.ToolGcodeSender import SenderGen
    from tests.test_levelling_tool import fake_job, make_storage_grid, make_tool

    tool = make_tool(storage=make_storage_grid([0, 50, 100], [0, 50, 100]))
    points = [(x, y, height(x, y)) for x in (0, 50, 100) for y in (0, 50, 100)]
    for index, (x, y, z) in enumerate(points):
        tool.levelling.al_voronoi_geo_storage[index]['height'] = z
    target = fake_job(source_file=source, tools={1: {'gcode': source}}, seg_x=seg[0], seg_y=seg[1],
                      is_segmented_gcode=segmented)
    lines = None
    if path == 'sender':
        level = SenderGen._LevelInput('b', (points, 'MM', 1e-6), 1.0, live_modes=('G17', 'G0'))
        inputs = SenderGen._StartInputs(None, target, source, False, True, 'split', 1.0, 'MM', 4,
                                        None, 100, 1, 1, level=level)
        prepared = SenderGen.prepare_levelled_job(inputs, None, tool.levelling.autolevell_gcode, lambda _l: None)
        if not prepared.error and prepared.lines:
            lines = prepared.lines
    else:
        result = tool.levelling.autolevell_gcode(target, 'b', snapshot=(points, 'MM', 1e-6))
        if result is not None:
            lines = result[1].splitlines()
    return lines, [call.args[0] for call in tool.app.inform.emit.call_args_list]


def _cut_points(lines):
    """The (x, y, z) after each G1 line."""
    pos, points = {}, []
    for line in lines:
        pos.update({axis: float(value) for axis, value in re.findall(r'([XYZ])\s*(-?[\d.]+)', line)})
        if re.match(r'G0?1\b', line) and len(pos) == 3:
            points.append((pos['X'], pos['Y'], pos['Z']))
    return points


@pytest.mark.parametrize('seg', [(1.0, 0.0), (0.0, 1.0), (1.0, 1.0), (1000.0, 1000.0), (0.0, 0.0)])
@pytest.mark.parametrize('path', ['sender', 'plugin'])
def test_levelled_job_splits_each_long_move(path, seg):
    from tests.test_cncjob_export_gcode import gcode_job, multi_geo_gcode

    job = gcode_job('default')
    job.seg_x, job.seg_y = seg
    job.is_segmented_gcode = False
    job, code = multi_geo_gcode([LineString([(10, 5), (10, 95)])], job=job)
    lines, messages = _levelled('G21\nG90\nG94\n' + code, _bowed, path, seg,
                                segmented=job.is_segmented_gcode or path == 'plugin')
    assert lines is not None, messages
    cuts = [p for p in _cut_points(lines) if 5.0 <= p[1] <= 95.0 and p[2] < 1.0]
    assert any(abs(y - 50.0) <= 1.0 for _x, y, _z in cuts)
    assert all(abs(z - (-0.05 + _bowed(x, y))) < 0.02 for x, y, z in cuts)
    assert max(b[1] - a[1] for a, b in zip(cuts, cuts[1:])) <= 1.0 + 1e-3


@pytest.mark.parametrize('path', ['sender', 'plugin'])
def test_short_levelled_moves_keep_their_text(path):
    source = 'G21\nG90\nG94\nG0 Z2\nG0 X10 Y5\nG1 Z-0.05 F50\nG1 X10.7 Y5.7 F100\n(end)\n'
    lines, messages = _levelled(source, lambda x, y: 0.0, path)
    assert lines is not None, messages
    assert 'G1 X10.7 Y5.7 F100 Z-0.0500' in lines
    assert sum(line.startswith('G1 ') for line in lines) == 2


@pytest.mark.parametrize('move', ['G1 Y95 T1', 'G1 Y95 M6', 'G1 Y95 M3 M5'])
@pytest.mark.parametrize('path', ['sender', 'plugin'])
def test_long_move_that_cannot_be_split_is_refused(path, move):
    source = 'G21\nG90\nG94\nG0 Z2\nG0 X10 Y5\nG1 Z-0.05 F50\n%s\n' % move
    lines, messages = _levelled(source, _bowed, path)
    assert lines is None
    assert any('could not be split' in message for message in messages)


@pytest.mark.parametrize('travel, accepted', [(2, False), (30, True)])
@pytest.mark.parametrize('path', ['sender', 'plugin'])
def test_touch_plate_zero_needs_a_travel_above_it(path, travel, accepted):
    source = ('G21\nG90\nG94\nG54\nG0 Z%d\nG0 X10 Y10\nG38.2 Z-30 F50\nG92 Z19\nG0 Z%d\nG0 X40 Y10\nG1 Z-0.1 F50\n'
              'G1 X41 F100\nG0 Z%d\n' % (travel, travel, travel))
    lines, messages = _levelled(source, lambda x, y: 0.0, path)
    if accepted:
        assert 'G1 Z-0.1000 F50' in lines, messages
        assert 'G1 X41 F100 Z-0.1000' in lines
    else:
        assert lines is None
        assert any('Z19' in message and 'above' in message for message in messages)


# D9: a jog of a rotary A has no unit scale


@pytest.mark.parametrize('axis_setting, direction, word', [
    ({376: 1}, 'aplus', 'G21'),     # A is rotary: F is degrees/min, G20 would multiply it by 25.4
    ({376: 0}, 'aplus', 'G20'),     # A is linear
    ({376: 1}, 'xplus', 'G20'),
])
def test_rotary_jog_has_no_unit_scale(axis_setting, direction, word):
    port = FakeGrbl()
    tool = make_stream_tool(port)
    tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
    tool.grbl._grbl_caps = {'axes': 'XYZA'}
    tool.grbl._grbl_identity = {'firmware': 'grblHAL', 'axis_letters': 'XYZA'}
    tool.units = tool.app.app_units = 'IN'
    tool._grbl_settings = axis_setting
    tool.app.decimals = 3
    tool.ui.jog_a_step_entry.get_value.return_value = 90.0
    tool.ui.jog_a_fr_entry.get_value.return_value = 360.0
    tool.ui.jog_step_entry.get_value.return_value = 90.0
    tool.ui.jog_fr_entry.get_value.return_value = 360.0
    tool.on_grbl_jog(direction)
    feed = '360' if axis_setting[376] == 1 and direction[0] == 'a' else '360.0'
    jog = '$J=G91 %s %s90.000 F%s\n' % (word, direction[0].upper(), feed)
    assert [data for data in port.written if data.startswith(b'$J')] == [jog.encode()]


# D24: a restart or a tool change does not plunge to a Z that the program did not set

RESTART = ['G21', 'G90', 'G94', 'G17', 'M5', 'G0 X10 Y10', 'M3 S10000', 'F300', 'G0 Z2', 'G1 Z-1', 'G1 X20',
           'G0 Z5', 'M5', 'M2']
TOOL_CHANGE = ['G21', 'G90', 'G94', 'T1 M6', 'G0 Z5', 'G0 X10 Y10', 'M3 S10000', 'G1 Z-1 F300', 'G1 X20', 'G0 Z5',
               'M5', 'M2']
NO_DEPTH = 'does not set'    # G91 from an unset Z keeps the older message


def _job_start(z, spindle=5, feed=300.0):
    from appPlugins.ToolGcodeSender import SenderGen

    return SenderGen.JobStart(pos=(50, 50, z), units='MM', dist=90, motion=0, feed_mode=94, plane=17, wcs=54.0,
                              feed=feed, spindle=spindle, speed=0.0)


def _start_at(program, start, z, tool_change=False, feed=300.0):
    """:return: (preamble, resumed) of a start from line `start` or of the resume after the M6 line `start`."""
    from appPlugins.ToolGcodeSender import SenderGen

    if tool_change:
        return SenderGen.tool_change_resume(program, start, start + 1, 5.0, 'MM', 4, 0.0, _job_start(z, feed=feed),
                                            live_z=z)
    return SenderGen.restart_preamble(program, start, 5.0, 'MM', 4, 0.0, initial=_job_start(z, feed=feed),
                                      confirmed_tlo=0.0, live_z=z)


@pytest.mark.parametrize('z', [-1.0, 0.5, 30.0])
@pytest.mark.parametrize('program, start, tool_change', [
    (RESTART, 7, False), (RESTART, 8, False), (RESTART, 9, False), (TOOL_CHANGE, 3, True)])
def test_restart_does_not_plunge_to_an_unset_z(program, start, tool_change, z):
    preamble, _resumed = _start_at(program, start, z, tool_change=tool_change)
    assert not [line for line in preamble if line.startswith('G1 ')]
    # the tool stays at the clearance, and the feed of the job is restored without the plunge
    assert [line for line in preamble if 'Z' in line] == ['G0 Z%.4f' % max(5.0, z)]
    assert 'F300.0000' in preamble


def test_restart_without_a_plunge_needs_no_feed_for_it():
    preamble, resumed = _start_at(RESTART, 8, -1.0, feed=None)
    assert not [line for line in preamble if line.startswith(('G1 ', 'F'))]
    assert resumed[0] == 'F300'


@pytest.mark.parametrize('z', [-1.0, 30.0])
@pytest.mark.parametrize('tail', [
    ['G1 X20 F100'], ['G1 A90 F100'], ['G2 I5 F100'], ['G0 Z5', 'G1 X1'][1:], ['G38.2 X20 F100'],
    ['G91', 'G1 Z-6 F100'], ['G92 Z0', 'G0 Z2'], ['X5']])
@pytest.mark.parametrize('tool_change', [False, True])
def test_cut_before_the_first_z_word_is_refused(tool_change, tail, z):
    head = ['G21', 'G90', 'G94', 'G17', 'M3 S1000', 'G0 X1 Y1 A0', 'T1 M6' if tool_change else 'G4 P0']
    program = head + (['G1'] if tail == ['X5'] else []) + tail + ['G0 Z5', 'M2']
    with pytest.raises(ValueError, match=NO_DEPTH):
        _start_at(program, 6 if tool_change else 8, z, tool_change=tool_change)


@pytest.mark.parametrize('tail', [
    ['G0 X3', 'G1 X5 Z-1 F100'], ['G53 G0 Z0', 'G0 X3', 'G0 Z2', 'G1 X5 F100'], ['G81 X3 Y3 Z-1 R1 F100', 'X4'],
    ['G38.2 Z-10 F100']])
def test_z_word_before_the_cut_is_accepted(tail):
    program = ['G21', 'G90', 'G94', 'G17', 'M3 S1000', 'G0 X1 Y1'] + tail + ['G0 Z5', 'M2']
    preamble, resumed = _start_at(program, 7, -1.0)
    assert not [line for line in preamble if line.startswith('G1 ')]
    assert resumed == program[6:]


@pytest.mark.parametrize('z', [-1.0, 30.0])
def test_restart_returns_to_a_z_that_the_program_set(z):
    preamble, _resumed = _start_at(RESTART, 12, z)
    assert 'G1 Z-1.0000 F300.0000' in preamble
    # an incremental move from a Z that an absolute move set keeps it known
    program = RESTART[:11] + ['G91', 'G0 Z0.5', 'G90'] + RESTART[11:]
    assert 'G1 Z-0.5000 F300.0000' in _start_at(program, 15, z)[0]


@pytest.mark.parametrize('program, reason', [
    (['G21', 'G90', 'G94', 'M3 S1000', 'G0 X1 Y1', 'T2 M6', 'G0 X3', 'G1 X5 F100', 'G0 Z5', 'M2'], NO_DEPTH),
    (['G21', 'G90', 'G94', 'M3 S1000', 'G0 X1 Y1', 'T2 M6', 'G0 X3', 'G1 Z-1 F100', 'G1 X5', 'M2'], None),
])
def test_tool_change_without_a_depth_is_refused_at_the_start(program, reason):
    from appPlugins.ToolGcodeSender import SenderGen

    message = SenderGen.check_tool_change_job(program, list(range(1, len(program) + 1)), 5.0, 'MM', 4, 0.0,
                                              _job_start(-1.0))
    if reason is None:
        assert message is None
    else:
        assert reason in message and '6' in message


# rule 8: the Sender accepts correct work

# a program of a laser preprocessor without Z moves (GRBL_laser): no line has a work Z
LASER = ['G21', 'G90', 'G17', 'G94', 'M5', 'G0 X10 Y10', 'M3 S500', 'G1 X20 F300', 'M5',
         'G0 X30 Y10', 'M4 S800', 'G1 X40', 'M5', 'M2']
# only machine and reference moves name Z: still no work Z
LASER_G53 = LASER[:-1] + ['G53 G0 Z0', 'G28 G91 Z0', 'G90', 'G43.1 Z0', 'M2']


@pytest.mark.parametrize('z', [0.0, 30.0])
@pytest.mark.parametrize('program', [LASER, LASER_G53], ids=['no-z', 'machine-z'])
def test_restart_of_a_program_without_a_work_z_returns_to_the_job_start(program, z):
    preamble, resumed = _start_at(program, program.index('G0 X30 Y10') + 1, z)
    clearance, plunge = 'G0 Z%.4f' % max(5.0, z), 'G1 Z%.4f F300.0000' % z
    assert preamble.index(clearance) < preamble.index(plunge)
    assert resumed == program[program.index('G0 X30 Y10'):]


def test_tool_change_of_a_program_without_a_work_z_returns_to_the_job_start():
    program = LASER[:9] + ['T2 M6'] + LASER[9:]
    numbers = list(range(1, len(program) + 1))
    from appPlugins.ToolGcodeSender import SenderGen
    assert SenderGen.check_tool_change_job(program, numbers, 5.0, 'MM', 4, 0.0, _job_start(0.0)) is None
    preamble, _resumed = _start_at(program, 10, 0.0, tool_change=True)
    assert 'G1 Z0.0000 F300.0000' in preamble


def test_restart_of_a_program_without_a_work_z_keeps_the_spindle_off_refusal():
    with pytest.raises(ValueError, match='spindle off'):
        _start_at(LASER, LASER.index('G0 X30 Y10') + 1, -1.0)


def _m6_program(before, after):
    return ['G21', 'G90', 'G94'] + before + ['T2 M6'] + after + ['G0 Z5', 'M5', 'M2']


def _resume_on_port(program):
    fake = ToolPauseFake()
    tool = make_stream_tool(fake, source='\n'.join(program) + '\n')
    tool.app.collection.get_by_name.return_value.z_move = 5.0
    tool.app.options['tools_grbl_m6_policy'] = 'pause'
    tool.on_start()
    assert tool._tool_pause is not None, tool.app.inform.emit.call_args_list
    before = len(fake.written)
    tool._on_resume_button()
    return [c for c in fake.commands()[before:] if c != '?']


@pytest.mark.parametrize('spindle_off', [['M5'], []], ids=['off', 'on'])
def test_bare_m3_after_a_tool_change_takes_the_modal_speed(spindle_off):
    program = _m6_program(['M3 S10000', 'G0 X1 Y1', 'G1 Z-1 F100', 'G0 Z5'] + spindle_off,
                          ['M3 (again)', 'G0 X3', 'G1 Z-1 F100'])
    written = _resume_on_port(program)
    started = [i for i, line in enumerate(written) if re.match(r'M3 S10000(\.0+)?( |$)', line)]
    assert started
    assert started[0] < written.index('G1 Z-1 F100')


@pytest.mark.parametrize('s', [[], ['M3 S0', 'M5']], ids=['none', 'zero'])
def test_bare_m3_after_a_tool_change_without_a_speed_in_the_program_is_refused(s):
    from appPlugins.ToolGcodeSender import SenderGen

    program = _m6_program(s + ['G0 X1 Y1'], ['M3', 'G1 Z-1 F100'])
    start = _job_start(5.0)
    start.speed = 12000.0   # the controller has a speed, the program does not
    message = SenderGen.check_tool_change_job(program, list(range(1, len(program) + 1)), 5.0, 'MM', 4, 0.0, start)
    assert 'positive spindle speed' in message


@pytest.mark.parametrize('approach, expected', [
    (['G1 Z1 F100', 'M3'], 1000.0),
    (['G0 Z1', 'M3'], 1000.0),
    (['G1 Z1 F100', 'M3 S2500'], 2500.0),
    (['G0 Z1', 'M3 S2500'], 2500.0),
    (['G1 Z1 F100', 'S2500', 'M3'], 2500.0),
], ids=['feed-bare', 'rapid-bare', 'feed-explicit', 'rapid-explicit', 'feed-explicit-before'])
def test_m6_speed_at_the_cut_with_an_approach_before_the_start(approach, expected):
    program = _m6_program(['M3 S1000', 'G0 X10 Y10', 'G1 Z-1 F300', 'G0 Z2'],
                          ['M5'] + approach + ['G1 Z-1 F100', 'G1 X30'])
    written = _resume_on_port(program)
    speed, at_cut = 0.0, None
    for line in written:
        word = re.search(r'(?:^|\s)S(\d+(?:\.\d+)?)', line)
        if word:
            speed = float(word.group(1))
        if line == 'G1 Z-1 F100':
            at_cut = speed
            break
    assert at_cut == expected


@pytest.mark.parametrize('before, after', [
    ([], ['M5', 'G1 Z1 F100', 'M3', 'G1 Z-1 F100']),
    (['M3 S0', 'M5'], ['M5', 'G1 Z1 F100', 'M3', 'G1 Z-1 F100']),
    (['M3 S1000', 'M5'], ['M5', 'G1 Z1 F100', 'M3 S0', 'G1 Z-1 F100']),
    ([], ['M5', 'G0 Z1', 'M3', 'G1 Z-1 F100']),
], ids=['feed-none', 'feed-program-zero', 'feed-explicit-zero', 'rapid-none'])
def test_m6_cut_after_an_approach_without_a_program_speed_is_refused(before, after):
    from appPlugins.ToolGcodeSender import SenderGen

    program = _m6_program(before + ['G0 X10 Y10', 'G0 Z2'], after)
    start = _job_start(2.0)
    start.speed = 12000.0   # the controller has a speed, the program does not
    message = SenderGen.check_tool_change_job(program, list(range(1, len(program) + 1)), 5.0, 'MM', 4, 0.0, start)
    assert 'positive spindle speed' in message


def test_m6_feed_approach_stays_before_the_start_and_the_dwell_follows_it():
    from appPlugins.ToolGcodeSender import SenderGen

    program = _m6_program(['M3 S1000', 'G0 X10 Y10', 'G1 Z-1 F300', 'G0 Z2'],
                          ['M5', 'G1 Z1 F100', 'M3', 'G1 Z-1 F100', 'G1 X30'])
    m6 = program.index('T2 M6')
    _preamble, tail = SenderGen.tool_change_resume(program, m6, m6 + 1, 5.0, 'MM', 4, 3.0, _job_start(2.0))
    starts = [i for i, line in enumerate(tail) if line.startswith('M3')]
    assert starts and 'S1000' in tail[starts[0]] and 'G4 P3' in tail[starts[0]]
    assert tail.index('G1 Z1 F100') < starts[0] < tail.index('G1 Z-1 F100')


@pytest.mark.parametrize('program, z, refused', [
    # M6 at the top, no F before it, the first motion is a rapid
    (['G21', 'G90', 'T1 M6', 'G0 Z5', 'G0 X1 Y1', 'M3 S100', 'G1 Z-1 F100', 'M2'], 1.0, False),
    # the resume writes a plunge: it has no feed
    (['G21', 'G90', 'G0 Z1', 'T2 M6', 'G0 X3', 'G1 Z-1 F100', 'M2'], 1.0, True),
    (['G21', 'G90', 'T2 M6', 'G0 Z5', 'G1 X3', 'M2'], 5.0, True),
])
def test_tool_change_asks_for_a_feed_only_for_a_feed_move(program, z, refused):
    from appPlugins.ToolGcodeSender import SenderGen

    numbers = list(range(1, len(program) + 1))
    message = SenderGen.check_tool_change_job(program, numbers, 5.0, 'MM', 4, 0.0, _job_start(z, feed=0.0))
    if refused:
        assert 'feed' in message
    else:
        assert message is None


def measured_tool(units, report_inches, live, feed, motion='G1'):
    """A removable plate, and a controller as a job leaves it: its units `live`, a modal feed `feed`."""
    fake = ToolChangeFake(heights={(0.0, 0.0): -5.0}, report_inches=report_inches)
    fake.units_word = live
    typed = ['[GC:%s G54 G17 %s G90 G94 M5 %s]' % (motion, live, feed), 'ok']
    tool = test_grbl_toolchange.make_tool(fake, toolchange_options(PLATE_REMOVABLE), units=units)

    def type_again():
        fake.units_word = live
        fake.replies['$G'] = typed

    def follow(cmd):
        if cmd == 'G90':    # the units and G90 are forced: from now on the controller reports them
            fake.replies.pop('$G', None)
    fake.command_hook = follow
    type_again()
    return tool, fake, type_again


def said(tool, text):
    return [c for c in tool.app.inform.emit.call_args_list if text in str(c)]


@pytest.mark.parametrize('units, report_inches, live', [
    ('IN', False, 'G20'), ('IN', True, 'G21'), ('MM', True, 'G21')])
def test_measure_with_a_feed_in_other_units_than_the_report_does_not_replay_it(units, report_inches, live):
    tool, fake, type_again = measured_tool(units, report_inches, live, 'F10')
    tool.on_toolchange_measure()
    assert tool.toolchange.measurement is not None
    assert not [c for c in fake.commands() if c.startswith(('F', 'G1 F'))]
    assert fake.commands()[-1] == 'G1'
    assert len(said(tool, 'feed was not restored')) == 1

    type_again()
    before = len(fake.commands())
    tool.on_toolchange_apply()
    commands = fake.commands()[before:]
    assert any(c.startswith('G10') for c in commands)
    assert tool.toolchange.applied
    assert not [c for c in commands if c.startswith(('F', 'G1 F'))]
    assert tool.grbl._grbl_recovery is None


@pytest.mark.parametrize('units, report_inches, live', [('IN', False, 'G21'), ('MM', False, 'G21')])
def test_measure_with_a_feed_in_the_report_units_replays_it(units, report_inches, live):
    tool, fake, _type = measured_tool(units, report_inches, live, 'F10')
    tool.on_toolchange_measure()
    assert tool.toolchange.measurement is not None
    assert fake.commands()[-1] == 'G1 F10'
    assert not said(tool, 'feed was not restored')


@pytest.mark.parametrize('gc', [
    '[GC:G1 G54 G17 G21 G90 G94 M5]', '[GC:G1 G54 G17 G20 G21 G90 G94 M5 F10]'], ids=['no-f', 'two-units'])
def test_measure_refuses_a_modal_report_without_one_feed_and_units(gc):
    tool, fake, _type = measured_tool('MM', False, 'G21', 'F10')
    fake.replies['$G'] = [gc, 'ok']
    tool.on_toolchange_measure()
    assert fake.probe_count == 0


def test_measure_refuses_a_feed_without_the_report_setting():
    tool, fake, _type = measured_tool('IN', False, 'G20', 'F10')
    fake.replies['$$'] = ['$10=1', 'ok']
    tool.on_toolchange_measure()
    assert fake.probe_count == 0


def test_no_job_motion_runs_with_the_probe_feed():
    """After a measurement the controller keeps the probe feed; the Resume writes the feed of the job."""
    fake = ToolPauseFake()
    tool = make_stream_tool(fake, source='\n'.join(_m6_program(
        ['G0 X1 Y1', 'M3 S100', 'G1 Z-1 F300', 'G0 Z5'], ['M3 S100', 'G0 X3', 'G1 Z-1', 'G1 X5'])) + '\n')
    tool.app.collection.get_by_name.return_value.z_move = 5.0
    tool.app.options['tools_grbl_m6_policy'] = 'pause'
    tool.on_start()
    before = len(fake.written)
    fake.gc = '[GC:G1 G54 G17 G21 G90 G94 M5 M9 T2 F50 S0]'    # the probe feed
    tool._on_resume_button()
    written = [c for c in fake.commands()[before:] if c != '?']
    feed, moves = 50.0, []
    for line in written:
        word = re.search(r'F([\d.]+)', line)
        feed = float(word.group(1)) if word else feed
        if line.startswith('G1 ') and re.search(r'[XYZ]', line):
            moves.append(feed)
    assert moves and set(moves) == {300.0}


def refused_measure(distance, failing=None, hook=None):
    """A fixed plate; the tool is away from the reference. The console left F300 and the distance mode."""
    fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
    tool = test_grbl_toolchange.make_tool(fake, toolchange_options(PLATE_FIXED))
    tool.on_toolchange_calibrate()
    typed = ['[GC:G0 G54 G17 G21 %s G94 M5 F300]' % distance, 'ok']

    def follow(cmd):
        if cmd == 'G90':
            fake.replies.pop('$G', None)
        if hook is not None:
            hook(tool, cmd)
    fake.command_hook = follow
    fake.replies['$G'] = typed
    if failing:
        fake.replies[failing] = ['error:20']
    fake.x = 10.0
    before = len(fake.commands())
    tool.app.inform.emit.reset_mock()
    tool.on_toolchange_measure()
    return tool, fake, [c for c in fake.commands()[before:] if c != '?']


@pytest.mark.parametrize('distance, restored', [('G90', ['F300']), ('G91', ['G91', 'F300'])])
def test_refusal_before_motion_puts_the_modes_back(distance, restored):
    tool, fake, commands = refused_measure(distance)
    assert not [c for c in commands if c.startswith(('G38', 'G0 '))]
    assert commands[-len(restored):] == restored
    assert tool.grbl._grbl_recovery is None
    assert not said(tool, 'Reset GRBL')
    assert tool.toolchange.reference is not None
    fake.x = 0.0
    tool.on_toolchange_measure()
    assert tool.toolchange.measurement is not None


def test_failed_restore_of_the_modes_needs_a_reset():
    tool, _fake, _commands = refused_measure('G91', failing='G91')
    assert tool.grbl._grbl_recovery is not None
    assert said(tool, 'Reset GRBL')


def test_refused_apply_puts_the_modes_back():
    tool, fake, type_again = measured_tool('MM', False, 'G20', 'F10')
    fake.report_inches = True
    tool.on_toolchange_measure()
    type_again()
    fake.wcs_z += 1.0      # another client moved the work offset after the measurement
    before = len(fake.commands())
    tool.on_toolchange_apply()
    commands = fake.commands()[before:]
    assert not any(c.startswith('G10') for c in commands)
    assert commands[-2:] == ['G20', 'G1 F10']
    assert tool.grbl._grbl_recovery is None
    assert not said(tool, 'Reset GRBL')


@pytest.mark.parametrize('event', ['stop', 'alarm', 'port'])
def test_no_mode_is_written_after_a_stop_an_alarm_or_a_port_error(event):
    def hook(tool, cmd):
        if cmd != '$#' or tool._toolchange_action != 'measure':
            return
        if event == 'stop':
            tool.grbl._grbl_op.cancel.set()
        elif event == 'port':
            raise OSError('gone')
        else:
            tool.grbl.grbl_ser_port.replies['$#'] = ['ALARM:1']
    _tool, _fake, commands = refused_measure('G91', hook=hook)
    assert not [c for c in commands[commands.index('$#') + 1:] if c.startswith(('G', 'F'))]


@pytest.mark.parametrize('path', ['sender', 'plugin'])
def test_long_relative_moves_and_moves_with_modal_words_are_levelled(path):
    source = ('G21\nG90\nG94\nG0 Z2\nG0 X10 Y5\nG1 Z-0.05 F50\nG1 Y95 F100 S1000 M3 M8\nG91\n'
              'G1 X5 Y-90 F80 M5\nG90\nG1 Y95 M9 M2\n')
    lines, messages = _levelled(source, _bowed, path)
    assert lines is not None, messages
    pos, relative, cuts = {}, False, []
    for line in lines:
        relative = 'G91' in line or (relative and 'G90' not in line)
        for axis, value in re.findall(r'([XYZ])\s*(-?[\d.]+)', line):
            pos[axis] = float(value) + (pos[axis] if relative else 0.0)
        if re.match(r'(G9[01] )*G0?1 X', line):
            cuts.append((pos['X'], pos['Y'], pos['Z']))
    assert pos['X'] == pytest.approx(15) and pos['Y'] == pytest.approx(95)
    assert len(cuts) > 260 and all(abs(z - (-0.05 + _bowed(x, y))) < 0.02 for x, y, z in cuts)
    for word in ('S1000', 'M3', 'M8', 'M5', 'M9', 'M2', 'F80.00'):
        assert sum(word in line.split() for line in lines) == 1, word
    first = next(i for i, line in enumerate(lines) if 'M3' in line.split())
    assert lines[first].startswith('G1 X10.0000') and {'F100.00', 'S1000', 'M8'} <= set(lines[first].split())
    assert float(re.search(r'Y([\d.]+)', lines[first])[1]) <= 6.001          # the words go before the first piece
    end = lines.index('M2')
    assert end == len(lines) - 1 and 'Y95.0000' in lines[end - 1]           # the program stop after the last piece


def test_relative_pieces_add_up_to_the_source_words_without_drift():
    from decimal import Decimal
    from appPlugins.Common.gcode_segment import split_long_moves

    move = 'G1 X10.000037 Y-3.33333 Z0.000011'
    lines, count = split_long_moves(['G0 X0 Y0 Z0', 'G91'] + [move] * 1000, 1.0)
    assert count == 1000 and len(lines) > 10000
    for axis, value in (('X', '10.000037'), ('Y', '-3.33333'), ('Z', '0.000011')):
        total = sum(Decimal(v) for line in lines[2:] for v in re.findall(axis + r'(-?[\d.]+)', line))
        assert total == 1000 * Decimal(value)


# a ';' inside '( )' is comment text: the controller runs the words after the ')'
@pytest.mark.parametrize('line, tool_change, spindle', [
    ('(a;b) M6', True, None), ('(a;b) M3 S1000', False, True), ('M3 (a;b) M6', True, True),
    ('; (x) M6', False, None), ('M3 ; (', False, True), ('M5 ;(x ;) M3', False, False),
])
def test_a_semicolon_inside_a_comment_does_not_hide_a_word(line, tool_change, spindle):
    assert is_tool_change_line(line) is tool_change
    assert spindle_state_of_line(line) is spindle


@pytest.mark.parametrize('line', ['(a;b) M3 S1000', 'M3 S1000 (a;b)', 'M3 S1000 ; (', 'M3 S1000 (a;b) ; c'])
def test_the_spindle_dwell_keeps_the_words_around_a_comment(line):
    lines = [line, 'G1 X1 F10']
    SenderGen._dwell_after_spindle_start(lines, 4.0, 0)
    words = SenderGen._code_words(lines[0])
    assert ('M', 3) in words and ('G', 4) in words and ('P', 4) in words
    # no comment that stays open hides the G4 from the controller
    assert '(' not in re.sub(r'\([^)]*\)', '', lines[0]).split(';')[0]


def test_mcp_program_check_reads_the_words_after_a_comment_with_a_semicolon():
    for accepted in ('G0 X1 (a;b)', '(a;b) G0 X1', 'G0 X1 ; (x) M6', 'M3 ; ('):
        McpGcode._numeric_program(accepted)
    with pytest.raises(ValueError, match='Unsupported'):
        McpGcode._numeric_program('(a;b) M6')


@pytest.mark.parametrize('word, unchanged', [('M8', True), ('M9', False)])
def test_mcp_unchanged_uncertainty_compares_the_words_after_a_comment_with_a_semicolon(word, unchanged):
    violation = SimpleNamespace(kind=SimpleNamespace(value='unverified'), line=1, message='unknown')
    result = SimpleNamespace(violations=[violation])
    gate = SimpleNamespace(result=result, text=None)
    baseline = SimpleNamespace(ok=True, ask_source=False, result=result, text=None)
    assert McpGcode._unchanged_uncertainty(
        gate, baseline, 'G0 X1 (a;b) %s' % word, 'G0 X1 (a;b) M8') is unchanged


# D12: a WPos report and the PRB record are rounded separately: they can differ by 1 report step
@pytest.mark.parametrize('report_inches', [False, True], ids=['mm', 'inch'])
def test_edge_contact_of_a_rounded_wpos_report_is_accepted(report_inches):
    tool = make_stream_tool(FakeGrbl())
    digits, step, unit = (4, 0.0001, 25.4) if report_inches else (3, 0.001, 1.0)
    offset = tuple(round(value / unit, digits) for value in (12.34625, 3.00125, -7.00375))
    random_point = random.Random(12)

    def check(start, contact):
        record = '[PRB:%s:1]\nok' % ','.join('%.*f' % (digits, value) for value in contact)
        return tool.grbl._al_check_axis_probe_reply(
            'G38.2', record, 'xplus', start, 1000.0, offset, 1.0, report_inches)

    differences = 0
    for _ in range(2000):
        machine = [random_point.uniform(-200.0, 200.0) / unit for _ in range(3)]
        wco = [value / unit for value in (12.34625, 3.00125, -7.00375)]
        start = tuple(round(m - w, digits) for m, w in zip(machine, wco))
        contact = (round(machine[0] + 5.0 / unit, digits), round(machine[1], digits), round(machine[2], digits))
        found = check(start, contact)
        differences += abs(found[1] - start[1]) > step / 2
        for axis in (1, 2):
            moved = list(contact)
            moved[axis] = start[axis] + offset[axis] + 2 * step
            moved[3 - axis] = start[3 - axis] + offset[3 - axis]
            with pytest.raises(_GrblProbeAbort):
                check(start, moved)
    assert differences > 100    # the case that was refused does occur


# D14: the allowance of a position is the half step of the motor, at most 0.1 mm
def coarse_probe(settings, target, reached):
    fake = LevellingGrbl(replies={'$$': ['$13=0', *settings, 'ok']})
    original = fake._answer

    def answer(cmd):
        if cmd == '?':
            fake._send('<Idle|MPos:%.3f,0,%.3f|WCO:0,0,0>' % (fake.x, fake.z))
        else:
            original(cmd)
            if cmd.startswith('G0 X'):
                fake.x = reached

    fake._answer = answer
    run = test_levelling_tool.TestGrblProbeRun()
    run.POINTS = {1: (target, 0.0)}
    tool, _target = run._tool(fake)
    tool.on_grbl_autolevel()
    test_levelling_tool.run_worker(tool)
    return tool, fake


@pytest.mark.parametrize('spm, target, reached', [(20, 10.03, 10.05), (5, 10.03, 10.0), (250, 10.0022, 10.004)])
def test_height_map_accepts_the_nearest_motor_step(spm, target, reached):
    tool, fake = coarse_probe(['$10%d=%s' % (axis, spm) for axis in range(3)], target, reached)
    assert fake.probe_count == 1
    tool.levelling._al_on_height_map_ready.assert_called_once()


@pytest.mark.parametrize('spm, target, reached', [(20, 10.0, 10.05), (250, 10.0, 10.008), (0, 10.03, 10.05)])
def test_height_map_refuses_a_real_position_error(spm, target, reached):
    tool, fake = coarse_probe(['$10%d=%s' % (axis, spm) for axis in range(3)], target, reached)
    assert fake.probe_count == 0 and '!' in fake.commands()


@pytest.mark.parametrize('setting', ['$100=4', '$101=4.9', '$102=0.01'])
def test_height_map_refuses_coarse_motor_steps_before_the_first_move(setting):
    tool, fake = coarse_probe([setting], 10.0, 10.0)
    assert not [c for c in fake.commands() if c.startswith(('G0', 'G38'))]
    assert tool.grbl._grbl_recovery is None
    assert said(tool, '$100 to $102')


def test_console_cycle_start_waits_for_the_hold_to_finish():
    tool, fake = tool_setup(PLATE_FIXED)
    tool.grbl._controller_state = 'Hold'
    tool._hold_substate = '1'
    console(tool, '~')
    assert not any(b'~' in data for data in fake.written)
    tool._hold_substate = '0'
    console(tool, '~')
    assert [data for data in fake.written if b'~' in data] == [b'~']


# D19: the check mode ($C) typed in the console or in a macro
def check_console(**kwargs):
    fake = CheckFake(**kwargs)
    tool = make_stream_tool(fake)
    tool.grbl._grbl_identity_pending = False
    tool._plate_on_board = False
    tool.machine_reference_sig = MagicMock()
    tool.machine_reference_sig.emit.side_effect = tool._machine_reference_changed
    tool.io_result_sig = MagicMock()
    return tool, fake


def test_check_refuses_stored_coordinates_before_the_first_job_line(subtests):
    for edit in ('N10 G1(comment)0 L2 P1 X10', 'G28.1', 'g030.10', 'G000000010.9 L2 P1 X10'):
        with subtests.test(edit):
            fake = CheckFake()
            tool = make_stream_tool(fake, 'G1 X1 F100\n%s\n' % edit, check_mode=True)
            tool.on_start()
            assert '$C' not in fake.commands() and 'G1 X1 F100' not in fake.commands()
            assert ended_how(tool) == 'rejected'

    # A commented edit leaves the move available for Check.
    fake = CheckFake()
    tool = make_stream_tool(fake, 'G1 X1 F100 (G10 L2 P1 X10)\n', check_mode=True)
    tool.on_start()
    assert 'G1 X1 F100' in fake.commands() and ended_how(tool) == 'check_passed'


def test_checked_console_and_macro_cannot_store_coordinates():
    tool, fake = check_console()
    console(tool, '$C')
    assert fake.in_check
    console(tool, 'G10 L2 P1 X10')
    # Native GRBL ends the comment at the first closing parenthesis.
    hidden = '((note)G10 L2 P1 X10;)'
    console(tool, hidden)
    tool.run_macro(['G28.1'])
    assert not {'G10 L2 P1 X10', hidden, 'G28.1'}.intersection(fake.commands())
    console(tool, '$C')
    console(tool, 'G10 L2 P1 X10')
    assert 'G10 L2 P1 X10' in fake.commands()


@pytest.mark.parametrize('send', [
    lambda tool: [console(tool, line) for line in ('$C', 'G0 X1', '/$c (leave', 'G0 X2')],
    lambda tool: tool.run_macro(['$C', 'G0 X1', '$C', 'G0 X2']),
], ids=['console', 'macro'])
def test_check_mode_can_be_typed_on_and_off(send):
    tool, fake = check_console()
    send(tool)
    commands = fake.commands()
    assert '!' not in commands and not fake.in_check
    assert commands[-1 - commands[::-1].index('G0 X2')] == 'G0 X2'
    assert tool.grbl._grbl_recovery is None and tool.grbl._grbl_op is None
    tool.spindle_state_sig.emit.assert_any_call(False)


def test_leaving_the_check_mode_drops_the_old_reference_knowledge():
    tool, _fake = check_console(in_check=True)
    tool._edge_result = {'kind': 'edge'}
    tool.grbl._last_wco = (1.0, 2.0, 3.0)
    console(tool, '$C')
    assert tool._edge_result is None and tool.grbl._last_wco != (1.0, 2.0, 3.0)
    tool.machine_reference_sig.emit.assert_called_once_with('reset')


def test_check_mode_exit_without_a_welcome_text_needs_recovery():
    tool, fake = check_console(in_check=True)
    fake.exit_lines = ['[MSG:Disabled]', 'ok']
    confirm = tool.grbl._grbl_confirm_reset
    tool.grbl._grbl_confirm_reset = lambda op: confirm(op, timeout=0.3)
    tool.run_macro(['$C', 'G0 X2'])
    assert 'G0 X2' not in fake.commands() and tool.grbl._grbl_recovery is not None


@pytest.mark.parametrize('state', ['Alarm', 'Sleep'])
def test_a_bad_state_after_a_console_command_still_holds(state):
    tool, fake = check_console()
    fake.command_state = state
    original = fake._answer

    def answer(cmd):
        if cmd == 'G0 X1':
            fake.state = state
        original(cmd)
    fake._answer = answer
    console(tool, 'G0 X1')
    assert tool.grbl._grbl_recovery is not None


@pytest.mark.parametrize('name', ['jog', 'probe', 'home', 'toolchange'])
def test_check_mode_is_not_idle_for_a_motion(name):
    tool, _fake = check_console(in_check=True)
    assert tool.grbl._grbl_start_op(name, lambda op: True, motion=True)
    assert tool.grbl._grbl_recovery == 'needs_reset'


# Q8: grblHAL can refuse each G-code line after an error until an empty line
class BlockingHal(test_levelling_tool.AxisFakeGrbl):
    """`fail`: the prefixes of the lines that get 1 error. After an error each G-code line is refused until ''."""

    def __init__(self, *fail, **kwargs):
        super().__init__(**kwargs)
        self.fail = list(fail)
        self.blocked = False

    def _answer(self, cmd):
        if cmd == '':
            self.blocked = False
            self._send('ok')
        elif cmd == '?' or cmd.startswith('$'):
            super()._answer(cmd)
        elif self.blocked:
            self._send('error:9')
        elif self.fail and cmd.startswith(self.fail[0]):
            del self.fail[0]
            self.blocked = True
            self._send('error:9')
        else:
            super()._answer(cmd)


def hal_edge_probe(*fail, hal=True, **kwargs):
    fake = BlockingHal(*fail, **kwargs)
    tool = test_levelling_tool.TestGrblEdgeProbe()._tool(fake)
    tool.grbl._grbl_grblhal = hal
    tool.on_grbl_edge_probe()
    test_levelling_tool.run_worker(tool)
    commands = fake.commands()
    return tool, fake, commands[next(i for i, c in enumerate(commands) if c.startswith('G38.2')) + 1:]


@pytest.mark.parametrize('units, restored', [('G21', []), ('G20', ['G20'])])
def test_grblhal_edge_probe_error_is_cleared_before_the_lift(units, restored):
    fake = BlockingHal('G38.2')
    fake.units_word = units
    tool = test_levelling_tool.TestGrblEdgeProbe()._tool(fake)
    tool.grbl._grbl_grblhal = True
    tool.on_grbl_edge_probe()
    test_levelling_tool.run_worker(tool)
    after = fake.commands()[fake.commands().index('G38.2 X5.0000 F100.0000') + 1:]
    assert [c for c in after if c != '?' and not c.startswith('$')] == ['', 'G0 Z2.0000', 'G4 P0', *restored]
    assert tool.grbl._grbl_recovery is None


def test_grblhal_second_error_holds_and_does_not_lift():
    tool, fake, after = hal_edge_probe('G38.2', '')
    fake_lines = [c for c in after if c.startswith('G0')]
    assert after.count('') == 1 and len(fake_lines) == 1     # the refused lift
    assert fake.z != 2.0 and tool.grbl._grbl_recovery is not None


@pytest.mark.parametrize('case', ['grbl', 'not the probe line', 'alarm', 'not Idle'])
def test_no_empty_line_outside_its_case(case):
    if case == 'grbl':
        _tool, _fake, after = hal_edge_probe('G38.2', hal=False)
    elif case == 'not the probe line':
        _tool, _fake, after = hal_edge_probe('G0 X')
    elif case == 'alarm':
        _tool, _fake, after = hal_edge_probe(replies={'G38.2': ['ALARM:4']})
    else:
        fake = BlockingHal('G38.2')
        original = fake._answer

        def answer(cmd):
            original(cmd)
            if cmd.startswith('G38.2'):
                fake.state = 'Door'
        fake._answer = answer
        tool = test_levelling_tool.TestGrblEdgeProbe()._tool(fake)
        tool.grbl._grbl_grblhal = True
        tool.on_grbl_edge_probe()
        test_levelling_tool.run_worker(tool)
        after = fake.commands()
    assert '' not in after


@pytest.mark.parametrize('hal', [True, False])
def test_refused_measure_restores_the_modes_behind_the_grblhal_error_block(hal):
    blocked = []

    def hook(tool, cmd):
        tool.grbl._grbl_grblhal = hal
        replies = tool.grbl.grbl_ser_port.replies
        for line in blocked[1:]:
            replies.pop(line, None)
        del blocked[1:]
        if cmd == '':
            del blocked[:]
            tool.grbl.grbl_ser_port._send('ok')     # this fake does not answer an empty line itself
        elif blocked and not cmd.startswith(('$', '?')):
            replies[cmd] = ['error:9']
            blocked.append(cmd)
        elif cmd == 'G94' and hal:
            blocked.append(True)
    tool, _fake, commands = refused_measure('G91', failing='G94', hook=hook)
    assert commands[commands.index('G94') + 1:][-2:] == ['G91', 'F300']
    assert ('' in commands) is hal
    assert tool.grbl._grbl_recovery is None


# rule 6: motion decisions use fresh controller data

GRBL_HEAD = ['$0=10', '$10=1', '$11=0.010', '$12=0.002']


@pytest.mark.parametrize('lines, value', [
    (GRBL_HEAD + ['$13=1', '$20=0', '$21=0', 'ok'], 1.0),
    (GRBL_HEAD + ['$13=1', '$21=0', '$22=1', 'ok'], None),     # '$13=' joined to the value of the $20 line
    (GRBL_HEAD + ['$13=0', '$131=200', 'ok'], None),           # joined to the value of a later line
    (['$10=1', '$12=0.002', '$13=1', '$30=24000', 'ok'], 1.0),  # the E-Cut adapter has no $20
    (['$13=0', 'ok'], 0.0),
], ids=['complete', 'lost-20', 'lost-many', 'ecut', 'short'])
def test_report_unit_setting_of_a_damaged_list_is_not_used(lines, value):
    assert parse_grbl_setting('\n'.join(lines), 13) == value

class SlashSim(ToolPauseFake):
    """Stock GRBL: it ignores every '/' of a line (gnea/grbl protocol.c)."""
    mm = (0.0, 0.0, 0.0)          # the real machine position

    def _answer(self, cmd):
        if cmd not in ('?', '!', '~', '\x18', ''):
            cmd = ''.join(cmd.split()).replace('/', '') if cmd.startswith(('$', '/')) else cmd
        if cmd.startswith('$13='):
            self.report_inches = float(cmd[4:]) == 1
            self._send('ok')
        elif cmd == '?':
            position = tuple(v / 25.4 if self.report_inches else v for v in self.mm)
            self._send('<%s|MPos:%.4f,%.4f,%.4f|FS:0,0>' % ((self.state,) + position))
        else:
            super()._answer(cmd)


def paused_at_m6(fake):
    tool, fake = test_grbl_toolchange.TestHostToolChangePolicy().start('pause', fake=fake)
    assert tool._tool_pause is not None
    return tool, fake


def resume_moves(tool, fake):
    before = len(fake.written)
    tool._on_resume_button()
    return [c for c in fake.commands()[before:] if c.startswith(('G0 ', 'G1 ', 'X'))]


@pytest.mark.parametrize('boundary', ['prepared', 'first write', 'after first write'])
@pytest.mark.parametrize('revoke', [True, False])
def test_pendant_host_resume_authority_survives_async_only_while_current(boundary, revoke):
    tool, fake = paused_at_m6(SlashSim())
    tool._pendant, tool._pendant_data = MagicMock(), {}
    tool._pendant_set(connected=True, report_time=tool._pendant_now(), report_session=tool._pendant_session())
    tool.app.options['tools_grbl_pendant_motion'] = False
    before = len(fake.written)
    if boundary == 'prepared':
        prepare = tool._prepare_tool_resume

        def delayed(*args):
            result = prepare(*args)
            tool.app.options['tools_grbl_pendant_monitor_only'] = revoke
            return result

        tool._prepare_tool_resume = delayed
    else:
        stream_io = tool._grbl_stream_io

        def delayed(*args):
            write, read = stream_io(*args)
            if boundary == 'first write':
                tool.app.options['tools_grbl_pendant_monitor_only'] = revoke
                return write, read

            def after_write(data, guard=None):
                result = write(data, guard)
                if data != b'?' and result == 'ok':
                    tool.app.options['tools_grbl_pendant_monitor_only'] = revoke
                return result

            return after_write, read

        tool._grbl_stream_io = delayed
    tool._on_pendant_request('resume', {'seq': SenderPendant.PendantServer.state_number(),
                                      'machine': tool._pendant_machine()}, tool._pendant_generation)
    sent = fake.written[before:]
    refused = revoke and boundary != 'after first write'
    assert any(data.startswith((b'G0 ', b'G1 ', b'X')) for data in sent) is not refused
    if not refused:
        assert ended_how(tool) == 'finished'
    if refused:
        assert tool._tool_pause is not None
        revoke = False
        tool.app.options['tools_grbl_pendant_monitor_only'] = False
        tool._pendant_set(report_time=tool._pendant_now(), report_session=tool._pendant_session())
        before = len(fake.written)
        tool._on_pendant_request('resume', {'seq': SenderPendant.PendantServer.state_number(),
                                          'machine': tool._pendant_machine()}, tool._pendant_generation)
        assert any(data.startswith((b'G0 ', b'G1 ', b'X')) for data in fake.written[before:])


@pytest.mark.parametrize('expired', [True, False])
def test_pendant_host_hold_resume_expires_during_status_refresh(expired):
    tool, fake = paused_at_m6(SlashSim())
    fake.state = tool.grbl._controller_state = 'Hold'
    tool._hold_substate = '0'
    tool._pendant, tool._pendant_data = MagicMock(), {}
    tool._pendant_set(connected=True, report_time=tool._pendant_now(), report_session=tool._pendant_session())
    args = {'seq': SenderPendant.PendantServer.state_number(), 'machine': tool._pendant_machine()}
    refresh = tool.grbl._grbl_refresh_state

    def delayed():
        report = refresh()
        if expired:
            args['seq'] -= 60000
        return report

    tool.grbl._grbl_refresh_state = delayed
    before = len(fake.written)
    tool._on_pendant_request('resume', args, tool._pendant_generation)
    assert (b'~' in fake.written[before:]) is not expired
    assert tool._tool_pause is not None


@pytest.mark.parametrize('z_mm, xy_first', [(30.0, True), (0.5, False)], ids=['above-travel', 'below-travel'])
@pytest.mark.parametrize('change', ['/$13=1', '$/13=1', '/$13=0', 'external'])
def test_resume_reads_the_report_units_again(change, z_mm, xy_first):
    tool, fake = paused_at_m6(SlashSim())
    if change == '/$13=0':
        console(tool, '$13=1')
    elif change == 'external' and z_mm < 5:
        console(tool, '$13=1')
    if change == 'external':
        fake.report_inches = not fake.report_inches      # an MPG or SD program wrote $13
    else:
        console(tool, change)
    fake.mm = (100.0, 100.0, z_mm)
    moves = resume_moves(tool, fake)
    xy = next(i for i, line in enumerate(moves) if line.startswith('G0 X20'))
    z = next(i for i, line in enumerate(moves) if line.startswith('G0 Z5'))
    assert (xy < z) is xy_first, moves


def test_failed_unit_read_blocks_resume():
    tool, fake = paused_at_m6(SlashSim())
    fake.replies['$$'] = ['error:8']
    assert resume_moves(tool, fake) == []
    assert tool._tool_pause is not None


@pytest.mark.parametrize('line', ['/$13=1', '$/13=1', '/$RST=*'])
def test_setting_line_with_a_slash_is_read_back(line):
    fake = SlashSim()
    tool = make_stream_tool(fake)
    console(tool, line)
    assert '$$' in fake.commands()


def status(tool, extra=''):
    tool._on_status_report(parse_grbl_status_report('<Idle|MPos:0.000,0.000,0.000|FS:0,0%s>' % extra))


@pytest.mark.parametrize('owned, released', [('|MPG:1', '|MPG:0'), ('|SD:10.0,job.nc', '')], ids=['mpg', 'sd'])
def test_owner_release_reads_the_report_units_and_work_goes_on(owned, released):
    fake = FakeGrbl()
    tool = make_stream_tool(fake)
    tool.grbl._grbl_report_inches = False
    status(tool, owned)
    assert '$$' not in fake.commands()
    fake.report_inches = True               # the owner wrote $13
    status(tool, released)
    assert '$$' in fake.commands()
    assert tool.grbl._grbl_report_inches is True
    tool.ui.jog_step_entry.get_value.return_value = 1.0
    tool.ui.jog_fr_entry.get_value.return_value = 100.0
    tool.on_grbl_jog(direction='xplus')
    tool.set_work_position({'X': 0.0})
    tool.on_start()
    sent = fake.commands()
    assert any(c.startswith('$J=') for c in sent)
    assert any(c.startswith('G10 L20') for c in sent)
    assert any(c.startswith('G1 X00') for c in sent)


def test_without_an_external_owner_a_status_report_reads_nothing():
    fake = FakeGrbl()
    tool = make_stream_tool(fake)
    status(tool)
    status(tool, '|MPG:0')
    assert fake.commands() == []


def test_release_during_a_native_tool_change_reads_the_units_for_the_recheck(monkeypatch):
    """The stream owns the port: the recheck of the Resume reads $13 through the stream reader."""
    tool = make_stream_tool(FakeGrbl())
    tool.grbl._grbl_report_inches = None
    replies = {'$$': '$13=1', '$G': '[GC:G0 G54 G21]', '$#': '[G54:0,0,0]', '?': '<Tool|MPos:0,0,0>'}
    tool._read_tool_report = replies.get
    tool._read_tool_reports()
    assert tool.grbl._grbl_report_inches is True


def test_the_tool_state_takes_the_settings_read():
    fake = NativeToolFake()
    tool = make_stream_tool(fake)
    tool.grbl._grbl_caps = {'manual_tool_change': True}
    tool.grbl._grbl_tool_change_pending = True
    tool.grbl._grbl_op = SimpleNamespace(cancel=threading.Event(), failed=False)
    assert tool._grbl_queue_tool_command('$$')
    assert [c for c, _guard in tool.grbl._grbl_tool_commands] == ['$$']


@pytest.mark.parametrize('boundary', ['read', 'profile check'])
@pytest.mark.parametrize('revoke', [True, False])
def test_pendant_native_resume_rechecks_async_authority(tmp_path, boundary, revoke):
    workflow = test_gcode_sender_workflow.SenderMachineProfileBlockTest()
    tool, fake = workflow.make_stream(str(tmp_path), False, workflow.TOOL_CHANGE, NativeToolFake)
    tool._pendant, tool._pendant_data = MagicMock(), {}
    tool.app.options['tools_grbl_pendant_motion'] = False

    def resume(tool):
        tool._pendant_set(connected=True, report_time=tool._pendant_now(), report_session=tool._pendant_session())
        args = {'seq': SenderPendant.PendantServer.state_number(), 'machine': tool._pendant_machine()}
        read = tool._read_tool_reports
        check = tool._tool_change_recheck

        def delayed_read():
            result = read()
            if boundary == 'read' and revoke:
                tool.app.options['tools_grbl_pendant_monitor_only'] = True
            return result

        def delayed_check(*check_args):
            result = check(*check_args)
            if boundary == 'profile check':
                args['seq'] -= 60000        # a long check alone does not end the accepted Resume
                if revoke:
                    tool.app.options['tools_grbl_pendant_monitor_only'] = True
            return result

        tool._read_tool_reports = delayed_read
        tool._tool_change_recheck = delayed_check
        tool._confirm_profile_resume = lambda *_args: True
        return workflow.gui_thread(lambda: tool._on_pendant_request(
            'resume', args, tool._pendant_generation, tool._pendant_session()))

    workflow.run_tool_change(tool, fake, 'G43.1 Z-2', resume)
    assert fake.written.count(b'~') == (0 if revoke else 1)
    assert ended_how(tool) == ('stopped' if revoke else 'finished')


def test_profile_start_reads_report_units_before_checking_bed(tmp_path):
    workflow = test_gcode_sender_workflow.SenderMachineProfileBlockTest()
    tool, fake = workflow.make_stream(str(tmp_path), False, 'G21 G90 G0 X90')
    fake.replies['$$'] = ['$13=1', 'ok']
    fake.replies['$#'][0] = '[G54:10,0,0]'
    tool.on_start()
    assert '$$' in fake.commands()
    assert not workflow.streamed(fake)


@pytest.mark.parametrize('changed', [False, True], ids=['unchanged', 'offset-changed-in-the-read'])
def test_recheck_that_has_to_read_the_report_units_resumes_in_1_press(tmp_path, changed):
    workflow = test_gcode_sender_workflow.SenderMachineProfileBlockTest()
    tool, fake = workflow.make_stream(str(tmp_path), False, workflow.TOOL_CHANGE, NativeToolFake)
    tool._confirm_profile_resume = MagicMock(return_value=True)
    fake.replies['$$'] = ['$0=10', '$13=0', '$20=0', 'ok']
    pressed = []

    def resume(tool):
        tool.grbl._grbl_report_inches = None        # an external owner released during the tool change
        if changed:
            read = tool._read_tool_reports

            def read_and_change():
                reports = read()
                tool._tool_resume['version'] += 1
                return reports

            tool._read_tool_reports = read_and_change
        pressed.append(True)
        return workflow.gui_thread(tool._on_resume_button)

    workflow.run_tool_change(tool, fake, 'G43.1 Z-2', resume)

    assert pressed and '$$' in fake.commands()
    assert fake.written.count(b'~') == (0 if changed else 1)
    assert ended_how(tool) == ('stopped' if changed else 'finished')


@pytest.mark.parametrize('text', ['G92:5.000,0.000,0.000]', 'TLO:1.000]', 'okG92:0,0,0]'])
def test_damaged_offset_record_fails_the_read(text):
    with pytest.raises(ValueError):
        parse_grbl_offsets('[G54:0,0,0]\n%s\nok' % text)


@pytest.mark.parametrize('text', [
    '[G54:0,0,0]\n[G92:1,2,3]\n[TLO:0.000]\n[PRB:0,0,0:0]',
    '[G54:0,0,0,0]\n[G59.3:0,0,0,0:90.0]\n[G28:0,0,0]\n[G92:1,2,3,4]\n[TLO:0,0,1,0]\n[HOME:0,0,0:7]',
    '[G54:0.000,0.000,0.000]\n[MSG:TLO: none]\n[G92:0.000,0.000,0.000]\n[TLO:0.000]'], ids=['grbl', 'grblhal', 'msg'])
def test_valid_offset_replies_are_read(text):
    assert 'G54' in parse_grbl_offsets(text + '\nok')


# combinations of paths

class HomingGrbl(ToolPauseFake):
    """$H moves the tool to the switches: another machine position."""

    def _answer(self, cmd):
        if cmd == '$H':
            self.mpos = (-100.0, -100.0, 30.0)
        super()._answer(cmd)


def stop_from_the_operator(tool):
    """Stop while a reply is due: the operator's thread waits for the port, which the writer still holds."""
    operator = threading.Thread(target=tool.on_grbl_stop, daemon=True)
    operator.start()
    operator.join(0.5)


def inject(tool, fake, at_line, event):
    """`event` when `at_line` is written: 'stop' by the operator, or 'error' of the controller. .append(index)"""
    at = []
    write = fake.write
    if event == 'error':
        fake.replies[at_line] = ['error:20']

    def hooked(data):
        result = write(data)
        if data == b'!':
            fake.state = 'Hold'
        elif data == b'\x18':
            fake.state = 'Idle'
        if data == (at_line + '\n').encode() and not at:
            at.append(len(fake.written))
            if event == 'stop':
                stop_from_the_operator(tool)
        return result

    fake.write = hooked
    return at


def moves(written):
    return [data for data in written if data.startswith((b'G0', b'G1', b'X', b'M3', b'$J'))]


PROGRAM = 'G21 G90\nG0 X10 Y10\nG1 Z-1 F300\nG1 X20\nX30\n'


@pytest.mark.parametrize('start_line', [1, 4], ids=['beginning', 'from line'])
def test_home_after_a_stop_then_a_new_start(start_line):
    fake = HomingGrbl()
    fake.mpos = (0.0, 0.0, 0.5)
    tool = make_stream_tool(fake, source=PROGRAM)
    tool.app.collection.get_by_name.return_value.z_move = 5.0
    tool._choose_start_line.return_value = start_line
    at = inject(tool, fake, 'G1 X20', 'stop')
    tool.on_start()
    assert at and ended_how(tool) == 'stopped'
    tool.on_grbl_reset()
    assert b'\x18' in fake.written[at[0]:]
    assert moves(fake.written[at[0]:]) == []
    refused = len(fake.written)
    tool.on_start()                             # the position is lost: not before a Home
    assert moves(fake.written[refused:]) == []
    tool.on_grbl_homing()
    before = len(fake.written)
    tool.on_start()
    sent = [data.decode().strip() for data in moves(fake.written[before:])]
    assert ended_how(tool) == 'finished'
    if start_line == 1:
        assert sent == ['G0 X10 Y10', 'G1 Z-1 F300', 'G1 X20', 'X30']
    else:
        # the return is planned from the new Z (above the travel height): XY first, then down
        xy = next(i for i, line in enumerate(sent) if line.startswith('G0 X10.0000'))
        assert xy < sent.index('G0 Z5.0000') < sent.index('G1 Z-1.0000 F300.0000') < sent.index('G1 X20')


@pytest.mark.parametrize('event', ['stop', 'error'])
@pytest.mark.parametrize('line', ['G0 X20.0000 Y10.0000', PLUNGE], ids=['first move', 'plunge'])
@pytest.mark.parametrize('path', ['resume after a tool change', 'start from line'])
def test_stop_or_error_in_the_preamble_runs_no_job_line(path, line, event):
    if path == 'start from line':
        fake = ToolPauseFake()
        tool = make_stream_tool(fake, source=PROGRAM)
        tool.app.collection.get_by_name.return_value.z_move = 5.0
        tool._choose_start_line.return_value = 5
        run = tool.on_start
    else:
        tool, fake = paused_at_m6(ToolPauseFake())
        run = tool._on_resume_button
    at = inject(tool, fake, line, event)
    before = len(fake.written)
    run()
    assert at, fake.written[before:]
    assert ended_how(tool) == ('stopped' if event == 'stop' else 'error')
    if event == 'stop':
        assert moves(fake.written[at[0]:]) == [] and b'X30\n' not in fake.written[before:]
    else:
        # the hold follows the error, and no Resume or second Start runs the rest
        assert fake.written[-1] == b'!'
        after = len(fake.written)
        run()
        assert moves(fake.written[after:]) == [] and b'~' not in fake.written[after:]


@pytest.mark.parametrize('line', ['G0 X20.0000 Y10.0000', 'G0 Z5.0000'], ids=['xy', 'lift'])
@pytest.mark.parametrize('path', ['resume after a tool change', 'start from line'])
def test_job_line_is_not_sent_before_the_preamble_is_accepted(path, line):
    if path == 'start from line':
        fake = ToolPauseFake()
        tool = make_stream_tool(fake, source=PROGRAM)
        tool.app.collection.get_by_name.return_value.z_move = 5.0
        tool._choose_start_line.return_value = 5
        run = tool.on_start
    else:
        tool, fake = paused_at_m6(ToolPauseFake())
        run = tool._on_resume_button
    fake.replies[line] = ['error:20']
    before = len(fake.written)
    run()
    sent = [data for data in fake.written[before:] if data not in (b'?', b'!')]
    assert sent[-1] == (line + '\n').encode()      # the refused line is the last line on the wire
    assert ended_how(tool) == 'error'


def test_only_the_preparation_lines_wait_for_their_ok():
    events, replies = [], []

    def write(data):
        if data != b'?':
            events.append(data.decode().strip())
            replies.append(b'ok\n')
        return 'ok'

    def readline():
        if not replies:
            return b''
        events.append('ok')
        return replies.pop(0)

    result = stream_lines(['P1', 'P2', 'J1', 'J2'], write, readline, ordered=2)

    assert result['status'] == 'finished' and result['done'] == 4
    assert events == ['P1', 'ok', 'P2', 'ok', 'J1', 'J2', 'ok', 'ok']      # the job stays character-counted


def returned(written):
    """The motion lines of a start from line."""
    return [data.decode().strip() for data in written if data.startswith((b'G0 ', b'G00', b'G1 ', b'G01'))]


LEVEL_JOB = ('G21\nG90\nG94\nF300\nM3 S1000\nG00 Z2\nG00 X0 Y10\nG01 Z0\nG01 X0 Y0\n'
             'G01 X4 Y0\nG00 Z2\nM5\n')


def test_start_from_line_of_a_levelled_job_compensates_each_z_once():
    height = lambda x, y: 0.01 * x + 0.02 * y      # the map of make_storage(), off its middle bump
    highest = height(10, 10)
    assert [value['height'] for value in make_storage().values()][:2] == [height(0, 0), height(0, 5)]
    fake = FakeGrbl()
    tool, target = make_levelled_stream_tool(fake, text=LEVEL_JOB)
    target.z_move = 5.0
    tool.on_start()
    full = list(tool.job_lines)
    start = next(i for i, line in enumerate(full) if line.startswith('G01 X0 Y0')) + 1
    tool._choose_start_line.return_value = start
    before = len(fake.written)
    tool.on_start()
    sent = returned(fake.written[before:])
    words = lambda line: {w[0]: float(w[1:]) for w in line.split()[1:] if w[0] in 'XYZ'}
    lift, back, plunge, cut = [words(line) for line in sent[:4]]
    assert lift == {'Z': pytest.approx(5.0 + highest)}                     # above the highest point, 1 time
    assert back == {'X': 0.0, 'Y': 10.0}
    assert plunge == {'Z': pytest.approx(height(0, 10))}                   # work Z0, 1 time
    assert sent[3] == full[start - 1] and cut['Z'] == pytest.approx(0.0)    # 0 at the probe point of the map


PROFILE_JOB = 'G21 G54 G17 G49 M9\nG90\nG94\nF100\nM3 S1000\nG0 Z5\nG0 X0 Y10\nG1 Z0\nG1 X0 Y20\nG1 X30 Y10\n'


def test_start_from_line_with_a_calibrated_profile_corrects_each_point_once(tmp_path):
    workflow = test_gcode_sender_workflow.SenderMachineProfileBlockTest()
    tool, fake = workflow.make_stream(str(tmp_path), True, PROFILE_JOB)        # X' = X + 0.01 * Y
    tool.app.collection.get_by_name.return_value.z_move = 5.0
    tool._choose_start_line = Mock(return_value=9)
    tool.on_start()
    sent = returned(fake.written)
    assert ended_how(tool) == 'finished'
    # the live Z (20) is above the travel height: XY first, then down to the lift
    assert sent[0] == 'G0 X0.1000 Y10.0000'                                 # the return: 0 + 0.1, not 0.2
    assert sent[1] == 'G0 Z5.0000'                                          # XY calibration: Z as it was
    assert sent[2] == 'G1 Z0.0000 F100.0000'                                # work Z0 stays 0
    assert sent[3:] == ['G1 X0.2000 Y20.0000', 'G1 X30.1000 Y10.0000']      # the cuts, as a full start sends them


@pytest.mark.parametrize('action, age, byte', [
    ('feed_ov', 0, b'\x91'), ('feed_ov', 60, None), ('hold', 60, b'!'), ('stop', 60, b'!'), ('estop', 60, b'!')])
def test_pendant_drops_an_old_override_but_never_an_old_stop_or_hold(action, age, byte):
    fake = FakeGrbl()
    tool = make_stream_tool(fake)
    tool._pendant, tool._pendant_data = MagicMock(), {}
    assert tool.grbl._grbl_reserve('stream', motion=True)
    fake.state = tool.grbl._controller_state = 'Run'

    tool._on_pendant_request(action, {'value': '+10', 'received': tool._pendant_now() - age},
                             tool._pendant_generation)

    if byte is None:
        assert b'\x91' not in fake.written
    else:
        assert byte in fake.written
