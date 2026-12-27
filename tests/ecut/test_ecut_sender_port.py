"""Serial contract and worker ownership, without a physical E-Cut board."""

import contextlib
import dataclasses
import importlib
import json
import struct
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import serial

from appPlugins.Common.ecut import EcutError, SignalPolarity, State
from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
from appPlugins.Common.ecut.ecut_protocol import EcutUsbError


class FakeGcodeError(EcutError):
    code = 3


class FakeAPI:
    def __init__(self):
        self.connected = False
        self.state = State.IDLE
        self.hold_requested = False
        self.feed_override = 1.0    # the port reads it before a prepared job, as on the real EcutAPI
        self.calls = []
        self.callback = None
        self.fail_poll = False
        self.stop_pending = False
        self.stop_completed = False
        self._spindle_action_active = False
        self.fault_alarm = 1
        self.fault_reason = None

    def is_stationary(self, frame):
        return False

    def queue_state(self):
        return {'blocks_waiting': 0, 'blocks_active': 0, 'records_unsent': 0}

    def record(self, name):
        self.calls.append((name, threading.get_ident()))

    def connect(self):
        self.record('connect')
        self.connected = True
        return True

    def push_config(self):
        self.record('config')

    def on_rx_frame(self, callback):
        self.callback = callback

    def poll(self):
        self.record('poll')
        if self.fail_poll:
            raise EcutError('USB disconnected')
        if self.callback:
            self.callback(None)

    _poll_latest = poll

    def stop(self):
        self.record('stop')
        self.state = State.IDLE

    def disconnect(self):
        self.record('disconnect')
        self.connected = False


class FakeEngine:
    program_line = program_lines = 0

    def __init__(self, api):
        self.api = api
        self.lines = []
        self.controls = []
        self.pending_tool_change = None
        self.pause_reason = None
        self.entered = threading.Event()
        self.release = threading.Event()
        self.check_mode = False
        self.programs = []

    def run_startup(self):
        return []

    def prepare_program(self, lines):
        self.api.record('prepare')
        if 'SLOW' in lines:
            # a planner that never ends by itself; it only leaves through the checkpoint
            while not self.release.wait(0.002):
                self.api._planning_checkpoint()
        return tuple(lines)

    def execute_program(self, job):
        self.programs.append(job)
        for line in job:
            self.execute_line(line)

    def execute_line(self, line):
        self.api.record('execute')
        self.lines.append(line)
        if line == 'WAIT':
            self.api.state = State.RUNNING
            self.entered.set()
            while not self.release.is_set():
                self.api.poll()
                time.sleep(0.002)
            self.api.state = State.IDLE
        if line == 'T7M6':
            self.pending_tool_change = 7
            self.pause_reason = 'M6'
            while self.pending_tool_change is not None:
                self.api.poll()
                time.sleep(0.002)
            self.pause_reason = None
        if line == 'FAIL':
            raise EcutUsbError('lost board')
        if line == 'LIMIT':
            self.api.state = State.ESTOP
            self.api.fault_alarm = 10
            self.api.fault_reason = 'Emergency input'
            raise EcutError('stopped')
        if line == 'REFUSE':
            raise EcutError('refused by the controller')
        if line == 'M3 S2000':
            raise FakeGcodeError('Spindle run output SPINDLE_CW is not configured')
        return ['ok']

    def status_report(self, state=None):
        return '<%s|MPos:1.000,2.000,3.000|WCO:0.000,0.000,0.000>' % (state or 'Idle')

    def realtime(self, code):
        self.api.record('realtime')
        self.controls.append(code)
        if code == ord('!'):
            self.api.state = State.PAUSED
        elif code == ord('~'):
            if self.pending_tool_change is not None:
                raise FakeGcodeError('Tool confirmation required')
        elif code == 0xa0:
            raise EcutUsbError('USB failed during control')
            self.api.state = State.RUNNING
        elif code == 0x85:
            self.release.set()
            self.pending_tool_change = None
            self.api.stop()
        return []

    def reset(self):
        self.api.record('reset')
        self.release.set()
        self.pending_tool_change = None
        self.pause_reason = None
        return []

    def confirm_tool_change(self, tool):
        self.api.record('confirm')
        if tool != self.pending_tool_change:
            raise FakeGcodeError('Wrong tool')
        self.pending_tool_change = None




def new_connection():
    module = importlib.import_module('appPlugins.Common.ecut.ecut_sender_port')
    api = FakeAPI()
    engine = FakeEngine(api)
    port = module.EcutSenderPort(api=api, engine=engine, timeout=0.03)
    assert b'E-Cut host adapter' in port.readline()
    return port, api, engine


@pytest.fixture
def connection():
    port, api, engine = new_connection()
    yield port, api, engine
    engine.release.set()
    port.close()


def wait_for(predicate, timeout=1):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.002)


def test_partial_crlf_and_realtime_are_independent(connection):
    port, api, engine = connection
    assert port.write(b'G1 X?1\r') == 7
    assert port.write(b'\nG21\nG9') == 7
    wait_for(lambda: len(engine.lines) == 2)
    assert engine.lines == ['G1 X1', 'G21']
    port.write(b'0\n')
    wait_for(lambda: len(engine.lines) == 3)
    assert engine.lines[-1] == 'G90'
    assert b'MPos:1.000' in b''.join(port.readlines())
    assert {ident for _, ident in api.calls} == {port._worker.ident}


def test_ack_waits_for_execution_and_status_never_idle_with_work(connection):
    port, api, engine = connection
    port.write(b'WAIT\nG21\n')
    assert engine.entered.wait(1)
    assert port.readline() == b''
    port.write(b'?')
    assert port.readline().startswith(b'<Run|MPos:')
    engine.release.set()
    assert port.readline() == b'ok\r\n'
    assert port.readline() == b'ok\r\n'


def test_read_waits_to_deadline_and_buffer_can_be_cleared(connection):
    port, api, engine = connection
    started = time.monotonic()
    assert port.read(1) == b''
    assert time.monotonic() - started >= 0.02
    port.write(b'G21\n')
    wait_for(lambda: port.in_waiting == 4)
    assert port.read(2) == b'ok'
    port.reset_input_buffer()
    assert port.in_waiting == 0
    port.dtr = False
    port.dtr = True
    assert not any(name == 'reset' for name, _ in api.calls)


def test_read_timeout_none_wakes_when_closed(connection):
    port, api, engine = connection
    port.timeout = None
    result = []
    reader = threading.Thread(target=lambda: result.append(port.read(1)))
    reader.start()
    port.close()
    reader.join(1)
    assert result == [b'']


def test_close_cancels_worker_and_queued_commands(connection):
    port, api, engine = connection
    port.write(b'WAIT\nG1 X99\n')
    assert engine.entered.wait(1)
    port.close()
    assert not port.is_open
    assert not port._worker.is_alive()
    assert engine.lines == ['WAIT']
    assert [name for name, _ in api.calls][-1] == 'disconnect'
    with pytest.raises(serial.SerialException):
        port.write(b'G21\n')


def test_reset_cancels_old_epoch_and_banner_follows_reset(connection):
    port, api, engine = connection
    port.write(b'WAIT\nG1 X99\n')
    assert engine.entered.wait(1)
    port.write(b'\x18')
    assert b'E-Cut host adapter' in port.readline()
    wait_for(lambda: any(name == 'reset' for name, _ in api.calls))
    assert engine.lines == ['WAIT']
    assert port.readline() == b''
    port.write(b'G21\n')
    assert port.readline() == b'ok\r\n'


def test_usb_failures_surface_an_alarm_and_close_the_port(subtests):
    with subtests.test('failed command discards the host queue'):
        port, api, engine = new_connection()
        try:
            port.write(b'FAIL\nG1 X99\n')
            assert port.readline().startswith(b'ALARM:')
            wait_for(lambda: not port.is_open)
            assert engine.lines == ['FAIL']
        finally:
            port.close()
    with subtests.test('idle poll error is visible to the reader'):
        port, api, engine = new_connection()
        try:
            api.fail_poll = True
            assert port.readline().startswith(b'ALARM:')
            wait_for(lambda: not port.is_open)
        finally:
            port.close()
    with subtests.test('realtime USB error is fatal'):
        port, api, engine = new_connection()
        try:
            port.write(b'\xa0')
            assert port.readline().startswith(b'ALARM:')
            wait_for(lambda: not port.is_open)
        finally:
            port.close()


def test_coded_engine_error_tells_the_reason(connection):
    port, api, engine = connection
    port.write(b'M3 S2000\n')
    assert port.readline() == b'[MSG:E-Cut: Spindle run output SPINDLE_CW is not configured]\r\n'
    assert port.readline() == b'error:3\r\n'
    assert port.is_open


def test_oversize_write_is_atomic(connection):
    port, api, engine = connection
    with pytest.raises(serial.SerialException):
        port.write(b'G' * 70000)
    port.write(b'G21\n')
    assert port.readline() == b'ok\r\n'
    assert engine.lines == ['G21']


def test_startup_failure_is_raised_and_disconnected():
    module = importlib.import_module('appPlugins.Common.ecut.ecut_sender_port')
    api = FakeAPI()
    def fail():
        raise EcutError('Bad initialization readback')
    api.push_config = fail
    with pytest.raises(serial.SerialException, match='Bad initialization readback'):
        module.EcutSenderPort(api=api, engine=FakeEngine(api))
    assert [name for name, _ in api.calls][-1] == 'disconnect'


def test_crlf_never_inserts_banner_after_a_completed_command(connection):
    port, api, engine = connection
    port.write(b'G21\r')
    assert port.readline() == b'ok\r\n'
    port.write(b'\n')
    assert port.readline() == b''


def test_wake_after_initial_banner_is_cleared(connection):
    port, api, engine = connection
    port.reset_input_buffer()
    port.write(b'\r\n\r\n')
    assert b'E-Cut host adapter' in port.readline()
    assert port.readline() == b''


def test_stale_tool_confirmation_cannot_confirm_later_change(connection):
    port, api, engine = connection
    port.write(b'T7M6\n')
    assert port.readline() == b'[ECUT:TOOL:7]\r\n'
    token = port.tool_change_token
    port.confirm_tool_change(7, token=token)
    assert port.readline() == b'ok\r\n'
    port.write(b'T7M6\n')
    assert port.readline() == b'[ECUT:TOOL:7]\r\n'
    assert port.tool_change_token != token
    port.confirm_tool_change(7, token=token)
    assert port.readline().startswith(b'error:')
    assert port.pending_tool_change == 7
    port.confirm_tool_change(7, token=port.tool_change_token)
    assert port.readline() == b'ok\r\n'


def make_board_api():
    from appPlugins.Common.ecut import EcutAPI
    from test_ecut_verified import Board

    class SerialBoard(Board):
        def __init__(self):
            super().__init__()
            self.is_open = False
            self.threads = []

        def open(self):
            self.threads.append(threading.get_ident())
            self.is_open = True

        def close(self):
            self.threads.append(threading.get_ident())
            self.is_open = False

        def poll(self):
            self.threads.append(threading.get_ident())
            return super().poll()

        def cmd(self, opcode, params=b''):
            self.threads.append(threading.get_ident())
            return super().cmd(opcode, params)

        def send_motion(self, records):
            self.threads.append(threading.get_ident())
            return super().send_motion(records)

    api = EcutAPI()
    api._usb = SerialBoard()
    return api


def test_real_api_engine_motion_status_and_manual_tool_cycle():
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    api = make_board_api()
    board = api._usb
    port = EcutSenderPort(api=api, timeout=0.2)
    requested = []
    port.tool_change_callback = requested.append
    try:
        assert b'E-Cut host adapter' in port.readline()
        before = api.position_steps
        port.write(b'G91G1X0.01F60\n')
        assert port.readline() == b'ok\r\n'
        assert api.position_steps[0] > before[0]
        port.write(b'T7M6\n')
        assert port.readline() == b'[ECUT:TOOL:7]\r\n'
        assert port.pause_reason == 'M6'
        port.write(b'~')
        assert port.readline().startswith(b'[MSG:E-Cut real-time command refused')
        assert port.pending_tool_change == 7
        port.confirm_tool_change(7, token=port.tool_change_token)
        assert port.readline() == b'ok\r\n'
        assert requested == [7]
        port.write(b'M0\n')
        wait_for(lambda: port.pause_reason == 'M0')
        port.write(b'?')
        assert port.readline().startswith(b'<Hold:0|MPos:')
        port.write(b'~')
        assert port.readline() == b'ok\r\n'
    finally:
        port.close()
    assert set(board.threads) == {port._worker.ident}


def test_real_board_pipelined_move_after_a_rejected_modal_change_does_not_move():
    # S7-05: G21 G999 is rejected, so the machine stays in inches. The move
    # pipelined behind it (X0.1) must be discarded, not run as 0.1 inch = 2.54 mm.
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    api = make_board_api()
    port = EcutSenderPort(api=api, timeout=0.2)
    try:
        assert b'E-Cut host adapter' in port.readline()
        before = list(api.position_mm)
        port.write(b'G20 G91\nG21 G999\nG1 X0.1 F60\n')
        assert port.readline() == b'ok\r\n'
        assert port.readline().startswith(b'[MSG:E-Cut:')
        assert port.readline() == b'error:20\r\n'
        assert port.readline() == (b'[MSG:E-Cut: queued commands after a failed line '
                                   b'were discarded]\r\n')
        assert port.readline() == b'error:20\r\n'
        assert list(api.position_mm) == before
        # Control: a legitimate 0.1 mm move, sent after the failure is known, does move 0.1 mm.
        port.write(b'G21\n')
        assert port.readline() == b'ok\r\n'
        port.write(b'G1 X0.1 F60\n')
        assert port.readline() == b'ok\r\n'
        after = list(api.position_mm)
        assert after[0] - before[0] == pytest.approx(0.1, abs=0.01)
        assert abs(after[1] - before[1]) < 0.01
        assert abs(after[2] - before[2]) < 0.01
    finally:
        port.close()


def test_limit_input_reports_pin_and_alarm():
    import struct
    from appPlugins.Common.ecut import SignalPolarity, decode_rx_report, ecut_crc60
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    from test_ecut_verified import report
    api = make_board_api()
    api.configure_input('X_LIMIT_PLUS', pin=2, polarity=SignalPolarity.ACTIVE_HIGH)
    port = EcutSenderPort(api=api, timeout=0.2)
    try:
        assert b'E-Cut host adapter' in port.readline()
        data = bytearray(report(tuple(api.position_steps)))
        struct.pack_into('>H', data, 31, 4)
        struct.pack_into('>I', data, 61, ecut_crc60(data[1:61]))
        api._usb.poll = lambda: decode_rx_report(data)
        wait_for(lambda: api.state == State.ESTOP)
        port.write(b'?')
        lines = []
        wait_for(lambda: lines.extend(port.readlines()) or any(x.startswith(b'<') for x in lines))
        assert lines.count(b'ALARM:1\r\n') == 1
        assert any(x.startswith(b'[MSG:E-Cut: Limit input') for x in lines)
        assert b'|Pn:X|' in next(x for x in lines if x.startswith(b'<'))
        port.write(b'?')
        time.sleep(0.2)
        assert b'ALARM:1\r\n' not in port.readlines()
    finally:
        port.close()


def test_real_api_reset_unwinds_dwell_without_old_ack():
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    api = make_board_api()
    port = EcutSenderPort(api=api, timeout=0.2)
    try:
        port.readline()
        port.write(b'G4P5\nG91G1X10F60\n')
        wait_for(lambda: api.state == State.RUNNING)
        before = list(api._usb.positions)
        port.write(b'\x18')
        assert b'E-Cut host adapter' in port.readline()
        assert port.readline() == b''
        assert api._usb.positions == before
        port.write(b'G21\n')
        assert port.readline() == b'ok\r\n'
    finally:
        port.close()


def test_default_profile_has_only_sh9001_axes_pwm_and_no_output_roles(monkeypatch):
    from appPlugins.Common.ecut import SpindleControl
    from appPlugins.Common.ecut import ecut_sender_port
    api = make_board_api()
    monkeypatch.setattr(ecut_sender_port, 'EcutAPI', lambda: api)
    port = ecut_sender_port.EcutSenderPort()
    try:
        assert [axis.enabled for axis in api.config.axes] == [True] * 3 + [False] * 3
        assert api.config.spindle.control == SpindleControl.PWM
        assert api.config.spindle.pwm_period_counts == 1000
        assert not api.config.outputs['SPINDLE_CW'].enabled
        assert not api.config.outputs['SPINDLE_CCW'].enabled
    finally:
        port.close()


def test_spindle_stop_override_is_intercepted_without_line_terminator(connection):
    port, api, engine = connection
    port.write(b'\x9e')
    wait_for(lambda: 0x9e in engine.controls)
    assert not engine.lines


def test_reset_failure_never_emits_success_banner(connection):
    port, api, engine = connection
    def fail():
        raise EcutError('Reset readback failed')
    engine.reset = fail
    port.write(b'\x18')
    assert port.readline().startswith(b'ALARM:')
    assert b'E-Cut host adapter' not in b''.join(port.readlines())
    wait_for(lambda: not port.is_open)


def blocked_shutdown_port():
    """A real port whose worker cannot finish the shutdown until the gate opens."""
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    api = FakeAPI()
    gate = threading.Event()
    api.disconnect = lambda: gate.wait(10)
    port = EcutSenderPort(api=api, engine=FakeEngine(api))
    port.JOIN_TIMEOUT = 0.3
    return port, gate


def test_second_close_of_a_stuck_port_is_fast_and_raises():
    port, gate = blocked_shutdown_port()
    try:
        with pytest.raises(serial.SerialException, match='did not stop'):
            port.close()
        start = time.monotonic()
        with pytest.raises(serial.SerialException, match='did not stop'):
            port.close()
        assert time.monotonic() - start < port.JOIN_TIMEOUT / 2
    finally:
        gate.set()
        port._worker.join(2)
    port.close()


def test_shutdown_error_is_reported_once():
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    api = FakeAPI()
    port = EcutSenderPort(api=api, engine=FakeEngine(api))
    def fail():
        raise EcutError('Stop readback failed')
    api.stop = fail
    with pytest.raises(serial.SerialException, match='Stop readback failed'):
        port.close()
    assert not port._worker.is_alive()
    assert not api.connected
    port.close()  # the dead worker's old error must not block a reconnection forever


def test_reset_bypasses_a_full_realtime_queue(connection):
    port, api, engine = connection
    port.MAX_CONTROLS = 2
    with port._condition:
        port.write(b'??')
        assert port.write(b'\x18') == 1
    assert b'E-Cut host adapter' in port.readline()


def test_reset_discards_a_long_partial_line_in_same_write(connection):
    port, api, engine = connection
    port.write(b'G' * 4095)
    port.write(b'\x18G21\n')
    assert b'E-Cut host adapter' in port.readline()
    assert port.readline() == b'ok\r\n'
    assert engine.lines == ['G21']


def test_stored_startup_runs_on_worker_after_banner(tmp_path):
    from appPlugins.Common.ecut.ecut_gcode_engine import EcutGcodeEngine
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    api = make_board_api()
    path = tmp_path / 'sender.json'
    engine = EcutGcodeEngine(api, settings_path=path)
    assert engine.execute_line('$N0=G91G1X0.01F60') == ['ok']
    before = list(api._usb.positions)
    port = EcutSenderPort(api=api, settings_path=path, timeout=0.2)
    try:
        assert b'E-Cut host adapter' in port.readline()
        assert port.readline() == b'>G91G1X0.01F60:ok\r\n'
        assert api._usb.positions[0] > before[0]
        assert set(api._usb.threads) == {port._worker.ident}
        stopped = list(api._usb.positions)
        port.write(b'\x18')
        assert b'E-Cut host adapter' in port.readline()
        assert port.readline() == b''
        assert api._usb.positions == stopped
        port.write(b'$C\n')
        assert port.readline() == b'[MSG:Enabled]\r\n'
        assert port.readline() == b'ok\r\n'
        port.write(b'G91 G1 X1 F60\n$C\n')
        assert port.readline() == b'ok\r\n'
        assert port.readline() == b'[MSG:Disabled]\r\n'
        assert port.readline() == b'ok\r\n'
        assert b'E-Cut host adapter' in port.readline()
        assert api._usb.positions == stopped
        port.write(b'G91 G1 X0.01 F60\n')
        assert port.readline() == b'ok\r\n'
        assert api._usb.positions[0] > stopped[0]
    finally:
        port.close()


@pytest.mark.parametrize('tool_change', [True])
def test_sender_stream_lines_conforms_to_real_ecut_connection(tool_change):
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    from appPlugins.Common.grbl.grbl_protocol import parse_grbl_status_report
    from appPlugins.Common.grbl.grbl_client import stream_lines

    api = make_board_api()
    before = list(api._usb.positions)
    port = EcutSenderPort(api=api, timeout=0.01)
    reports, traffic, progress, tools = [], [], [], []

    def write(data):
        assert port.write(data) == len(data)
        return 'ok'

    def confirm(tool):
        tools.append(tool)
        port.confirm_tool_change(tool, token=port.tool_change_token)

    lines = ['G21', 'G91', 'G1X0.02Y-0.01F60', 'G4P0.03']
    if tool_change:
        lines += ['T7M6']
    lines += ['G1X-0.01Y0.01', 'G90']
    try:
        assert b'E-Cut host adapter' in port.readline()
        port.tool_change_callback = confirm
        result = stream_lines(
            lines, write, port.readline, rx_size=48,
            poll_status=True, poll_interval=0.001, stall_timeout=1.0,
            on_status=reports.append, on_line=traffic.append,
            on_progress=lambda done, total: progress.append((done, total)))

        assert result['status'] == 'finished'
        assert result['done'] == len(lines)
        assert result['in_flight'] == 0
        assert result['errors'] == []
        assert traffic.count('ok') == len(lines)
        assert progress == [(done, len(lines)) for done in range(1, len(lines) + 1)]
        assert reports and all(parse_grbl_status_report(text)['mpos'] is not None for text in reports)
        assert tools == ([7] if tool_change else [])
        assert ('[ECUT:TOOL:7]' in traffic) == tool_change
        scale = api.config.interpolation_factor
        assert api._usb.positions[0] == before[0] + round(0.01 * api.config.axes[0].steps_per_mm * scale)
        assert api._usb.positions[1] == before[1]

        while port.in_waiting:
            port.readline()
        port.write(b'?')
        final = parse_grbl_status_report(port.readline().decode('ascii').strip())
        assert final['state'] == 'Idle'
        measured = [steps / (axis.steps_per_mm * scale)
                    for steps, axis in zip(api._usb.positions[:3], api.config.axes[:3])]
        assert final['mpos'] == pytest.approx(measured, abs=0.0005)
        assert set(api._usb.threads) == {port._worker.ident}
    finally:
        port.close()


def test_fault_during_program_gives_one_alarm_line(connection):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    port.prepare_program(['G21', 'LIMIT'])
    for line in (b'G21\n', b'LIMIT\n'):
        port.write(line)
        assert port.readline() == b'ok\r\n'
    lines = []
    wait_for(lambda: lines.extend(port.readlines()) or any(x.startswith(b'[MSG:E-Cut program') for x in lines))
    time.sleep(0.2)
    lines.extend(port.readlines())
    alarms = [x for x in lines if x.startswith(b'ALARM')]
    assert alarms == [b'ALARM:10\r\n']


def test_a_new_prepared_job_does_not_report_the_progress_of_the_job_before(connection):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    engine.program_line = engine.program_lines = 9      # as the job before left them
    port.prepare_program(['G21'])
    state = port.get_queue_state()
    assert (state['program'], state['program_line'], state['program_lines']) == (True, 0, 0)


def test_prepared_upload_acks_acceptance_before_single_execution(connection):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    port.prepare_program(['G21', 'WAIT'])
    port.write(b'G21\n')
    assert port.readline() == b'ok\r\n'
    assert engine.lines == []
    port.write(b'?')
    assert port.readline().startswith(b'<Run|')
    port.write(b'WAIT\n')
    assert port.readline() == b'ok\r\n'
    assert engine.entered.wait(1)
    assert engine.programs == [('G21', 'WAIT')]
    assert port.readline() == b''
    engine.release.set()
    wait_for(lambda: not port._active and port._prepared_job is None)
    port.write(b'?')
    assert port.readline().startswith(b'<Idle|')
    assert {ident for _, ident in api.calls} == {port._worker.ident}


def test_prepared_upload_mismatch_discards_job_without_execution(connection):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    port.prepare_program(['G21', 'G90'])
    port.write(b'G91\nG90\n')
    assert port.readline().startswith(b'error:')
    assert engine.lines == []
    assert engine.programs == []
    with pytest.raises(serial.SerialException):
        port.write(b'G1X1\n')
    with pytest.raises(serial.SerialException):
        port.request_spindle('M3 S6000')
    port.write(b'\x85')
    with pytest.raises(serial.SerialException):
        port.write(b'G1X1\n')
    port.write(b'\x18')
    assert port.readline().startswith(port.BANNER.encode())
    port.write(b'G21\n')
    assert port.readline().strip() == b'ok'


@pytest.mark.parametrize('lines', [[], ['G21\n'], ['G1X?1'], ['M3!'], ['G21\ud800'],['G' * 4097]])
def test_prepare_rejects_invalid_source_framing(connection, lines):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    with pytest.raises((ValueError, serial.SerialException)):
        port.prepare_program(lines)
    assert not any(name == 'prepare' for name, _ in api.calls)


def test_prepare_rejects_check_mode_and_busy_connection(connection):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    engine.check_mode = True
    with pytest.raises(serial.SerialException):
        port.prepare_program(['G21'])
    engine.check_mode = False
    port.write(b'WAIT\n')
    assert engine.entered.wait(1)
    with pytest.raises(serial.SerialException):
        port.prepare_program(['G21'])


def test_reset_cancels_incomplete_prepared_upload(connection):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    port.prepare_program(['G21', 'WAIT'])
    port.write(b'G21\n')
    assert port.readline() == b'ok\r\n'
    port.write(b'\x18')
    assert b'E-Cut host adapter' in port.readline()
    assert engine.programs == []
    port.write(b'G90\n')
    assert port.readline() == b'ok\r\n'
    assert engine.lines == ['G90']


def test_reset_resolves_a_blocked_program_preparation(connection):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    entered, release = threading.Event(), threading.Event()
    errors = []
    def blocked(lines):
        entered.set()
        assert release.wait(1)
        return tuple(lines)
    engine.prepare_program = blocked
    def prepare():
        try:
            port.prepare_program(['G21'])
        except serial.SerialException as error:
            errors.append(str(error))
    caller = threading.Thread(target=prepare)
    caller.start()
    try:
        assert entered.wait(1)
        port.write(b'\x18')
        caller.join(0.2)
        assert not caller.is_alive()
        assert errors
    finally:
        release.set()
        caller.join(1)
    assert b'E-Cut host adapter' in port.readline()
    assert engine.programs == []


def test_prepared_sender_batches_real_engine_linear_motion():
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    from appPlugins.Common.grbl.grbl_client import stream_lines
    api = make_board_api()
    calls = []
    run_gcode = api.run_gcode
    def run(lines):
        calls.append(tuple(lines))
        return run_gcode(lines)
    api.run_gcode = run
    port = EcutSenderPort(api=api, timeout=0.01)
    lines = ['G21', 'G91', 'G1X0.01F60', 'G1X0.02', 'G1X-0.01']
    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        before = list(api._usb.positions)
        port.prepare_program(lines)
        assert not calls
        def write(data):
            assert port.write(data) == len(data)
            return 'ok'
        result = stream_lines(lines, write, port.readline, rx_size=32,
                              poll_status=True, poll_interval=0.001, stall_timeout=1)
        assert result['status'] == 'finished'
        assert result['done'] == len(lines)
        wait_for(lambda: port._prepared_job is None and not port._active)
        assert len(calls) == 1
        expected = round(0.02 * api.config.axes[0].steps_per_mm * api.config.interpolation_factor)
        assert api._usb.positions[0] == before[0] + expected
        assert b'ok' not in b''.join(port.readlines())
    finally:
        port.close()


def test_feed_override_after_upload_ready_does_not_discard_prepared_motion(monkeypatch):
    from threading import Event

    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort

    api = make_board_api()
    port = EcutSenderPort(api=api, timeout=0.01)
    ready, release = Event(), Event()
    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        line = 'G91 G1 X.01 F60'
        before = api._usb.positions[0]
        port.prepare_program([line])
        service = port._service_controls

        def service_after_upload():
            if port._prepared_ready and not ready.is_set():
                ready.set()
                assert release.wait(2)
            service()

        monkeypatch.setattr(port, '_service_controls', service_after_upload)
        port.write((line + '\n').encode('ascii'))
        assert ready.wait(2)
        assert api._usb.positions[0] == before
        port.write(b'\x92?')
        release.set()
        replies = []
        wait_for(lambda: replies.extend(port.readlines()) or any(b'|Ov:90,' in row for row in replies))
        wait_for(lambda: port._prepared_job is None and not port._active)
        scale = api.config.axes[0].steps_per_mm * api.config.interpolation_factor
        assert api._usb.positions[0] == before + round(.01 * scale)
    finally:
        release.set()
        port.close()


def test_prepared_job_tells_that_an_override_above_100_runs_at_100():
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort

    api = make_board_api()
    port = EcutSenderPort(api=api, timeout=0.01)
    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        api.feed_override = 1.5
        line = 'G91 G1 X.01 F60'
        port.prepare_program([line])
        port.write((line + '\n').encode('ascii'))
        replies = []
        wait_for(lambda: replies.extend(port.readlines()) or (port._prepared_job is None and not port._active))
        replies.extend(port.readlines())
        assert any(b'feed override above 100 %' in row for row in replies)
        assert api.feed_override == 1.5
    finally:
        port.close()


@pytest.mark.parametrize('first, running', [(['G91', 'G1X0.01F60', 'G4P5'], lambda api: api.state == State.RUNNING),
                                            (['G91', 'G1X5F60'], lambda api: api._streaming)])
def test_a_graceful_stop_of_a_prepared_job_leaves_the_next_job_runnable(first, running):
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    from appPlugins.Common.grbl.grbl_client import stream_lines
    api = make_board_api()
    port = EcutSenderPort(api=api, timeout=0.03)

    def send(lines):
        port.prepare_program(lines)

        def write(data):
            assert port.write(data) == len(data)
            return 'ok'
        return stream_lines(lines, write, port.readline, rx_size=32,
                            poll_status=True, poll_interval=0.001, stall_timeout=1)
    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        api.reference_axes([0])
        homed, homed_x = api.homed_axes, api._usb.positions[0]
        assert send(first)['status'] == 'finished'
        wait_for(lambda: running(api), timeout=3)
        port.write(b'\x85')                  # the graceful stop of the host
        wait_for(lambda: not port._active and port._prepared_job is None, timeout=6)
        port.readlines()
        before = api._usb.positions[0]
        full = 5 * api.config.axes[0].steps_per_mm * api.config.interpolation_factor
        assert before - homed_x < full       # the first job was cut, not finished
        assert send(['G91', 'G1X0.01F60'])['status'] == 'finished'
        wait_for(lambda: api._usb.positions[0] != before and not port._active, timeout=3)
        text = b''.join(port.readlines())
        assert b'error' not in text and b'ALARM' not in text
        assert api.homed_axes == homed
    finally:
        port.close()


def test_prepared_real_job_preserves_m6_confirmation_and_reset():
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    from appPlugins.Common.grbl.grbl_client import stream_lines
    api = make_board_api()
    port = EcutSenderPort(api=api, timeout=0.03)
    lines = ['G91', 'G1X0.01F60', 'T7M6', 'G4P5', 'G1X10']
    requested = []
    port.tool_change_callback = requested.append
    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        port.prepare_program(lines)
        def write(data):
            assert port.write(data) == len(data)
            return 'ok'
        result = stream_lines(lines, write, port.readline, rx_size=32,
                              poll_status=True, poll_interval=0.001, stall_timeout=1)
        assert result['status'] == 'finished'
        wait_for(lambda: port.pending_tool_change == 7)
        assert requested == [7]
        assert port.pause_reason == 'M6'
        port.reset_input_buffer()
        port.write(b'?')
        assert port.readline().startswith(b'<Hold:0|MPos:')
        port.confirm_tool_change(7, token=port.tool_change_token)
        wait_for(lambda: port.pending_tool_change is None and api.state == State.RUNNING)
        before = list(api._usb.positions)
        port.write(b'\x18')
        assert b'E-Cut host adapter' in port.readline()
        wait_for(lambda: not port._active and port._prepared_job is None)
        assert api._usb.positions == before
        assert b'ok' not in b''.join(port.readlines())
    finally:
        port.close()


def test_extra_partial_source_cancels_prepared_job_without_execution(connection):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    port.prepare_program(['G21'])
    port.write(b'G21\nG')
    assert port.readline() == b'ok\r\n'
    assert port.readline().startswith(b'error:')
    assert not engine.programs


def test_prepared_runtime_failure_reports_alarm_after_source_ack(connection):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    port.prepare_program(['FAIL'])
    port.write(b'FAIL\n')
    assert port.readline() == b'ok\r\n'
    assert port.readline().startswith(b'ALARM:')
    wait_for(lambda: not port.is_open)


def test_preparation_timeout_discards_late_worker_result(connection):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    port.PREPARE_TIMEOUT = 0.02
    release = threading.Event()
    def blocked(lines):
        assert release.wait(1)
        return tuple(lines)
    engine.prepare_program = blocked
    try:
        with pytest.raises(serial.SerialException, match='timed out'):
            port.prepare_program(['G21'])
    finally:
        release.set()
    wait_for(lambda: not port._active)
    assert port._prepared_job is None
    assert not engine.programs
    port.prepare_program(['G21'])    # the timeout freed the worker: the next preparation works


@pytest.mark.parametrize('state', [State.RUNNING])
def test_program_preparation_requires_worker_verified_idle_state(connection, state):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    api.state = state
    with pytest.raises(serial.SerialException):
        port.prepare_program(['G21'])
    assert not any(name == 'prepare' for name, _ in api.calls)


def test_hold_reports_draining_until_fresh_fifo_and_measured_target_are_idle():
    from appPlugins.Common.ecut import decode_rx_report
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    from test_ecut_verified import report
    api = make_board_api()
    board = api._usb
    status = {'busy': False, 'fifo': 12000, 'offset': 0, 'silent': False}
    def poll():
        board.threads.append(threading.get_ident())
        if status['silent']:
            return None
        positions = list(board.positions)
        positions[0] += status['offset']
        return decode_rx_report(report(tuple(positions), status=0x81 if status['busy'] else 1,
                                       fifo=status['fifo']))
    board.poll = poll
    port = EcutSenderPort(api=api, timeout=0.2)
    try:
        port.readline()
        port.write(b'G4P5\n')
        wait_for(lambda: api.state == State.RUNNING)
        status.update(busy=True, fifo=11900)
        port.write(b'!')
        wait_for(lambda: api.state == State.PAUSED)
        port.write(b'?')
        assert port.readline().startswith(b'<Hold:1|MPos:')
        status['busy'] = False
        port.write(b'?')
        assert port.readline().startswith(b'<Hold:1|MPos:')
        status.update(fifo=12000, offset=1)
        time.sleep(0.02)
        port.write(b'?')
        assert port.readline().startswith(b'<Hold:1|MPos:')
        status['offset'] = 0
        time.sleep(0.02)
        port.write(b'?')
        assert port.readline().startswith(b'<Hold:0|MPos:')
    finally:
        status.update(busy=False, fifo=12000, offset=0, silent=False)
        port.close()


def test_unknown_or_moving_board_is_not_idle_and_silence_ends_in_an_alarm(monkeypatch):
    from appPlugins.Common.ecut import EcutAPI, decode_rx_report
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    from test_ecut_verified import report
    monkeypatch.setattr(EcutAPI, 'SILENCE_LIMIT_S', 1.2)
    api = make_board_api()
    board = api._usb
    status = {'busy': False, 'silent': False}
    board.poll = lambda: None if status['silent'] else decode_rx_report(
        report(tuple(board.positions), status=0x81 if status['busy'] else 1))
    port = EcutSenderPort(api=api, timeout=0.2)
    def state():
        port.write(b'?')
        return port.readline()
    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        assert state().startswith(b'<Idle')
        status['busy'] = True
        wait_for(lambda: port.get_queue_state()['board_queued'] is True)
        assert state().startswith(b'<Run')
        status['busy'] = False
        wait_for(lambda: port.get_queue_state()['board_queued'] is False)
        assert state().startswith(b'<Idle')
        # the host stood still for longer than the limit (a sleep of the PC): no poll of that time counts as silence
        api._silent_since, api._silent_last, api._silent_polls = time.monotonic() - 9, time.monotonic() - 8, 60
        status['silent'] = True
        time.sleep(.7)
        assert state().startswith(b'<Run') and not port.get_queue_state()['idle']
        wait_for(lambda: api.state == State.ERROR, 3)
        reply = b''
        for _ in range(8):
            try:
                reply += port.readline()
            except serial.SerialException:
                break
        assert b'ALARM:' in reply and b'No status report from the board' in reply
    finally:
        with pytest.raises(serial.SerialException, match='shutdown failed'):
            port.close()   # the board is still silent: its stop is not confirmed


def test_available_overrides_follow_the_prepared_program():
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    port = EcutSenderPort(api=make_board_api(), timeout=0.2)
    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        assert port.available_overrides() == {'feed', 'rapid', 'spindle', 'coolant'}
        port.prepare_program(['G91', 'G1X0.01F60'])
        assert port.available_overrides() == set()
    finally:
        port.close()
    assert port.available_overrides() == set()


def test_interlock_during_refill_gives_no_ok_and_alarm_comes_before_hold():
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    api = make_board_api()
    board = api._usb
    wait_for_space, checks = api._wait_for_stream_space, []
    def refill(*args):
        checks.append(1)
        if len(checks) == 3:
            poll_latest = api._poll_latest
            def interlock():
                frame = poll_latest()
                api.estop()
                return frame
            api._poll_latest = interlock
            try:
                return wait_for_space(*args)
            finally:
                api._poll_latest = poll_latest
        return wait_for_space(*args)
    api._wait_for_stream_space = refill
    port = EcutSenderPort(api=api, timeout=0.2)
    try:
        port.readline()
        port.write(b'G91G1X1F60\n')
        reply = b''.join(port.readline() for _ in range(6))
        assert b'ALARM:' in reply and b'error:' in reply and b'ok' not in reply
        port._held = True
        port.write(b'?')
        assert port.readline().startswith(b'<Alarm')
    finally:
        port._held = False
        port.close()


def test_hold_without_a_fresh_rx_frame_is_conservatively_draining(connection):
    port, api, engine = connection
    port.write(b'!')
    port.write(b'?')
    assert port.readline().startswith(b'<Hold:1|MPos:')
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    api = make_board_api()
    poll = api._usb.poll
    port = EcutSenderPort(api=api, timeout=0.2)
    try:
        port.readline()
        wait_for(lambda: not port._active and not port._startup_pending)
        port.HOLD_STATUS_MAX_AGE = 0.01
        api._usb.poll = lambda: None
        port.write(b'!')
        time.sleep(0.03)
        port.write(b'?')
        assert port.readline().startswith(b'<Hold:1|MPos:')
    finally:
        api._usb.poll = poll
        port.close()


@pytest.mark.parametrize('control', [0x18, 0x85, 'close'])
def test_planning_checkpoint_cancels_preparation_before_it_completes(connection, control):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    entered, finished = threading.Event(), threading.Event()
    errors = []
    def preflight(lines):
        entered.set()
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            api._planning_checkpoint()
            time.sleep(0.001)
        finished.set()
        return tuple(lines)
    engine.prepare_program = preflight
    def prepare():
        try:
            port.prepare_program(['G21'])
        except serial.SerialException as error:
            errors.append(str(error))
    caller = threading.Thread(target=prepare)
    caller.start()
    assert entered.wait(1)
    if control == 'close':
        port.close()
    else:
        port.write(bytes([control]))
    caller.join(1)
    assert not caller.is_alive()
    assert errors
    assert not finished.is_set()
    wait_for(lambda: not port._active)
    assert not finished.is_set()
    assert port._prepared_job is None
    assert not engine.programs
    expected = 'reset' if control == 0x18 else 'stop'
    assert any(name == expected for name, _ in api.calls)


def test_partial_real_upload_refuses_overrides_and_output_toggles():
    import struct
    from appPlugins.Common.ecut import Cmd, decode_rx_report
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    from test_ecut_verified import report
    api = make_board_api()
    api.configure_output('FLOOD', enabled=True, pin=2)
    board = api._usb
    outputs = [0]
    command = board.cmd
    def cmd(opcode, params=b''):
        command(opcode, params)
        if opcode == Cmd.SET_OUTPUTS:
            outputs[0] = struct.unpack_from('>I', params, 8)[0]
    def poll():
        board.threads.append(threading.get_ident())
        return decode_rx_report(report(tuple(board.positions), outputs=outputs[0]))
    board.cmd, board.poll = cmd, poll
    port = EcutSenderPort(api=api, timeout=0.1)
    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        port.prepare_program(['G91', 'G1X0.01F60'])
        port.write(b'G91\n')
        assert port.readline() == b'ok\r\n'
        before_commands = list(board.commands)
        before_position = list(board.positions)
        before_override = api.feed_override
        port.write(b'\x91\xa0')
        assert port.readline().startswith(b'[MSG:E-Cut real-time command refused')
        assert port.readline().startswith(b'[MSG:E-Cut real-time command refused')
        assert api.feed_override == before_override
        assert board.commands == before_commands
        assert outputs[0] == 0
        assert board.positions == before_position
        port.write(b'G1X0.01F60\n')
        assert port.readline() == b'ok\r\n'
        wait_for(lambda: not port._active and port._prepared_job is None)
        assert board.positions[0] > before_position[0]
        assert b'ALARM:' not in b''.join(port.readlines())
        assert outputs[0] == 0
    finally:
        port.close()


def test_worker_preflight_refuses_realtime_override_without_invalidating_job(connection):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    entered, release = threading.Event(), threading.Event()
    errors = []
    def preflight(lines):
        entered.set()
        while not release.is_set():
            api._planning_checkpoint()
            time.sleep(0.001)
        return tuple(lines)
    engine.prepare_program = preflight
    def prepare():
        try:
            port.prepare_program(['G21'])
        except serial.SerialException as error:
            errors.append(str(error))
    caller = threading.Thread(target=prepare)
    caller.start()
    try:
        assert entered.wait(1)
        port.write(b'\x91\xa0')
        assert port.readline().startswith(b'[MSG:E-Cut real-time command refused')
        assert port.readline().startswith(b'[MSG:E-Cut real-time command refused')
        assert engine.controls == []
    finally:
        release.set()
        caller.join(1)
    assert not errors
    assert not caller.is_alive()
    port.write(b'G21\n')
    assert port.readline() == b'ok\r\n'
    wait_for(lambda: engine.programs == [('G21',)])


def test_utf8_comment_bytes_are_text_not_realtime_commands(connection):
    port, api, engine = connection
    # 'ș' = c8 99 (spindle override), 'à' = c3 a0 (flood toggle), 'Å' = c3 85 (jog cancel)
    line = '(Plăcuță ș à Å)G21\n'.encode('utf-8')
    port.write(line[:3])
    port.write(line[3:])
    assert port.readline() == b'ok\r\n'
    assert engine.controls == []
    assert engine.lines == ['(Plăcuță ș à Å)G21']


def test_reset_rejects_a_write_waiting_for_queue_space(connection):
    port, api, engine = connection
    port.MAX_PENDING_BYTES = 4
    port.write(b'G1 X')
    waiting = threading.Event()
    errors = []

    def writer():
        with port._condition:
            waiting.set()
            try:
                port.write(b'1\n')
            except serial.SerialException as exc:
                errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    assert waiting.wait(1)
    port.write(b'\x18')
    thread.join(1)
    assert errors and not engine.lines


def test_soft_reset_wins_over_jog_cancel_in_one_write(connection):
    _assert_soft_reset_wins_over_jog_cancel(connection, (b'\x18\x85',))


def test_soft_reset_wins_over_jog_cancel_in_separate_writes(connection):
    _assert_soft_reset_wins_over_jog_cancel(connection, (b'\x18', b'\x85'))


def _assert_soft_reset_wins_over_jog_cancel(connection, writes):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    with port._condition:
        for data in writes:
            port.write(data)
    wait_for(lambda: any(name == 'reset' for name, _ in api.calls))


def test_refused_line_keeps_connection_open(connection):
    port, api, engine = connection
    port.write(b'REFUSE\nG21\n')
    assert port.readline().startswith(b'[MSG:E-Cut: refused by the controller')
    assert port.readline() == b'error:20\r\n'
    # G21 was already queued behind the refused line: it must not run on the
    # unchecked modal state, but it still owes the sender a reply.
    assert port.readline() == (b'[MSG:E-Cut: queued commands after a failed line '
                               b'were discarded]\r\n')
    assert port.readline() == b'error:20\r\n'
    assert port.is_open
    assert engine.lines == ['REFUSE']
    port.write(b'G21\n')     # a new command, sent after the failure is known
    assert port.readline() == b'ok\r\n'
    assert engine.lines == ['REFUSE', 'G21']


def test_failure_discards_queued_lines_but_keeps_realtime_controls(connection):
    port, api, engine = connection
    port.write(b'REFUSE\nG21\n')
    port.write(b'?')         # realtime status queued while the failure is processed
    replies = []
    for _ in range(10):
        line = port.readline()
        assert line
        replies.append(line)
        if (any(reply.startswith(b'<') for reply in replies)
                and b'error:20\r\n' in replies
                and any(b'were discarded' in reply for reply in replies)):
            break
    assert any(reply.startswith(b'<') for reply in replies)
    assert b'error:20\r\n' in replies
    assert engine.lines == ['REFUSE']       # the queued G21 never executed
    port.write(b'!')                        # hold still works after the discard
    wait_for(lambda: port._held)
    port.write(b'~')
    wait_for(lambda: not port._held)
    port.write(b'\x18')                     # and so does a soft reset
    wait_for(lambda: any(name == 'reset' for name, _ in api.calls))
    assert b'E-Cut host adapter' in port.readline()
    port.write(b'G21\n')
    assert port.readline() == b'ok\r\n'
    assert engine.lines == ['REFUSE', 'G21']


def test_a_line_that_is_not_utf8_discards_the_lines_behind_it(connection):
    port, _api, engine = connection
    port.write(b'G1 \xc3(\nG21\n')
    assert port.readline() == b'error:1\r\n'
    assert b'were discarded' in port.readline()
    assert port.readline() == b'error:1\r\n'
    assert engine.lines == []               # G21 must not run behind a line that was not read


def test_partial_line_started_before_a_failure_is_discarded(connection):
    port, api, engine = connection
    port.write(b'REFUSE\nG2')               # G21 only partly written when REFUSE fails
    assert port.readline().startswith(b'[MSG:E-Cut: refused by the controller')
    assert port.readline() == b'error:20\r\n'
    port.write(b'1\n')                      # completing it must not execute it
    assert port.readline() == (b'[MSG:E-Cut: queued commands after a failed line '
                               b'were discarded]\r\n')
    assert port.readline() == b'error:20\r\n'
    assert engine.lines == ['REFUSE']
    port.write(b'G21\n')
    assert port.readline() == b'ok\r\n'
    assert engine.lines == ['REFUSE', 'G21']


def test_failure_discards_do_not_block_a_later_prepared_program(connection):
    port, api, engine = connection
    port.write(b'REFUSE\nG21\n')
    assert port.readline().startswith(b'[MSG:E-Cut: refused by the controller')
    assert port.readline() == b'error:20\r\n'
    assert port.readline() == (b'[MSG:E-Cut: queued commands after a failed line '
                               b'were discarded]\r\n')
    assert port.readline() == b'error:20\r\n'
    wait_for(lambda: not port._startup_pending and not port._active and not port._lines)
    port.prepare_program(['G21', 'G91'])
    port.write(b'G21\nG91\n')
    assert port.readline() == b'ok\r\n'
    assert port.readline() == b'ok\r\n'
    wait_for(lambda: engine.programs == [('G21', 'G91')])
    assert engine.lines == ['REFUSE', 'G21', 'G91']   # the prepared program then ran


def test_writer_blocked_on_queue_space_before_a_failure_is_cancelled(connection):
    port, api, engine = connection
    port.write_timeout = 5.0
    filler = b'G1 X0.1 F60\n' * 4000
    port.write(b'WAIT\nREFUSE\n' + filler)
    assert engine.entered.wait(1)
    started, errors = threading.Event(), []

    def writer():
        with port._condition:
            started.set()
            try:
                port.write(b'G91\n' + b'G1 X0.1 F60\n' * 2000)
            except serial.SerialException as exc:
                errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    assert started.wait(1)          # the writer holds the condition until it waits for space
    engine.release.set()            # WAIT ends, REFUSE fails, the filler is discarded
    thread.join(2)
    assert not thread.is_alive()
    assert errors and 'cancelled' in str(errors[0])
    assert not isinstance(errors[0], serial.SerialTimeoutException)
    replies = []
    for _ in range(5000):
        line = port.readline()
        if not line:
            break
        replies.append(line)
    assert replies.count(b'ok\r\n') == 1                       # WAIT only
    assert replies.count(b'error:20\r\n') == 4001              # REFUSE + discarded filler
    assert engine.lines == ['WAIT', 'REFUSE']                  # no stale G91/moves ran
    port.write(b'G21\n')                                       # a fresh write still works
    assert port.readline() == b'ok\r\n'
    assert engine.lines == ['WAIT', 'REFUSE', 'G21']


def test_commands_queued_during_a_failed_startup_are_discarded():
    api = FakeAPI()
    engine = FakeEngine(api)
    entered, gate = threading.Event(), threading.Event()

    def startup():
        entered.set()
        gate.wait(5)
        raise EcutError('startup refused')

    engine.run_startup = startup
    port = EcutSenderPort(api=api, engine=engine, timeout=0.03)
    try:
        assert b'E-Cut host adapter' in port.readline()
        assert entered.wait(1)
        port.write(b'G21\nG1 X0.1 F60\n')   # queued while the startup blocks run
        gate.set()
        assert port.readline().startswith(b'[MSG:E-Cut: startup refused')
        assert port.readline() == b'error:20\r\n'
        assert port.readline() == (b'[MSG:E-Cut: queued commands after a failed line '
                                   b'were discarded]\r\n')
        assert port.readline() == b'error:20\r\n'
        assert port.readline() == b'error:20\r\n'
        assert engine.lines == []
        port.write(b'G21\n')                 # a fresh command after the failure runs
        assert port.readline() == b'ok\r\n'
        assert engine.lines == ['G21']
    finally:
        gate.set()
        engine.release.set()
        port.close()


def test_partial_line_after_a_coded_failure_carries_that_error_code(connection):
    port, api, engine = connection
    port.write(b'M3 S2000\nG2')              # coded failure (error:3), partial G21 begun
    assert port.readline().startswith(b'[MSG:E-Cut: Spindle run output')
    assert port.readline() == b'error:3\r\n'
    port.write(b'1\n')
    assert port.readline() == (b'[MSG:E-Cut: queued commands after a failed line '
                               b'were discarded]\r\n')
    assert port.readline() == b'error:3\r\n'     # the original code, not generic error:20
    assert engine.lines == ['M3 S2000']
    port.write(b'G21\n')
    assert port.readline() == b'ok\r\n'
    assert engine.lines == ['M3 S2000', 'G21']


def test_prepare_accepts_utf8_comment():
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    api = make_board_api()
    port = EcutSenderPort(api=api, timeout=0.2)
    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        port.prepare_program(['(Plăcuță ș)', 'G21'])
        with pytest.raises((ValueError, serial.SerialException)):
            port.prepare_program(['G21 X1é'])
    finally:
        port.close()


def test_reference_axes_runs_on_the_worker_and_reports_homed_axes():
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    api = make_board_api()
    port = EcutSenderPort(api=api, timeout=0.2)
    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        assert port.reference_axes([0, 2]) == {'homed_axes': [0, 2]}
        assert api._usb.positions[0] == 0 and api._usb.positions[2] == 0
        assert port.get_io_state()['homed_axes'] == [0, 2]
        with pytest.raises(serial.SerialException):
            port.reference_axes([5])
    finally:
        port.close()


class GatedBoard:
    """Blocks the first motion packet so a test can read the queue state in the middle of a stream."""

    def __init__(self, api, fifo=12000):
        from test_ecut_verified import report
        from appPlugins.Common.ecut import decode_rx_report
        self.reached = threading.Event()
        self.proceed = threading.Event()
        board = api._usb
        send = board.send_motion

        def gated(records):
            if not self.reached.is_set():
                self.reached.set()
                assert self.proceed.wait(5)
            return send(records)
        board.send_motion = gated
        self.fifo = fifo
        board.poll = lambda: decode_rx_report(report(tuple(board.positions), fifo=self.fifo))


QUEUE_PROGRAM = ['G21', 'G91', 'G1X0.5F600', 'G4P0.001', 'G1Y0.5', 'G4P0.001', 'G1X-0.5']


def test_api_queue_state_counts_down_to_idle_and_resets_on_abort():
    api = make_board_api()
    gate = GatedBoard(api)
    api.connect()
    api.push_config()
    assert api.queue_state() == {'blocks_waiting': 0, 'blocks_active': 0, 'records_unsent': 0}
    runner = threading.Thread(target=api.run_gcode, args=(QUEUE_PROGRAM,))
    runner.start()
    try:
        assert gate.reached.wait(2)
        first = api.queue_state()
        assert (first['blocks_active'], first['blocks_waiting']) == (1, 2)
        assert first['records_unsent'] > 0
        seen = []
        gate.proceed.set()
        while runner.is_alive():
            seen.append(api.queue_state())
            time.sleep(0.0005)
        seen.append(api.queue_state())
        remaining = [s['records_unsent'] for s in seen]
        assert remaining == sorted(remaining, reverse=True) and remaining[0] <= first['records_unsent']
        assert api.queue_state() == {'blocks_waiting': 0, 'blocks_active': 0, 'records_unsent': 0}
    finally:
        gate.proceed.set()
        runner.join(5)
    # abort in the middle: nothing stays queued
    api = make_board_api()
    gate = GatedBoard(api)
    api.connect()
    api.push_config()
    runner = threading.Thread(target=api.run_gcode, args=(QUEUE_PROGRAM,))
    runner.start()
    try:
        assert gate.reached.wait(2)
        assert api.queue_state()['blocks_active'] == 1
        api.stop()
        gate.proceed.set()
        runner.join(5)
        assert api.queue_state() == {'blocks_waiting': 0, 'blocks_active': 0, 'records_unsent': 0}
    finally:
        gate.proceed.set()
    # an empty program and a refused one leave nothing queued
    api = make_board_api()
    api.connect()
    api.push_config()
    api.run_gcode([])
    assert api.queue_state()['blocks_waiting'] == 0
    with pytest.raises(EcutError):
        api.run_gcode(['G1X1', 'G999'])
    assert api.queue_state() == {'blocks_waiting': 0, 'blocks_active': 0, 'records_unsent': 0}


def _queue_port(fifo=12000):
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    api = make_board_api()
    gate = GatedBoard(api, fifo)
    port = EcutSenderPort(api=api, timeout=0.05)
    port.readline()
    wait_for(lambda: not port._startup_pending and not port._active)
    return port, api, gate


def _stream_program(port, lines):
    from appPlugins.Common.grbl.grbl_client import stream_lines
    port.prepare_program(lines)

    def write(data):
        assert port.write(data) == len(data)
        return 'ok'
    threading.Thread(target=stream_lines, args=(lines, write, port.readline),
                     kwargs=dict(rx_size=32, poll_status=True, poll_interval=0.001, stall_timeout=2),
                     daemon=True).start()


def test_port_queue_state_shows_work_then_idle_and_clears_on_soft_reset():
    port, api, gate = _queue_port()
    try:
        assert port.get_queue_state()['idle'] is True
        _stream_program(port, QUEUE_PROGRAM)
        assert gate.reached.wait(3)
        state = port.get_queue_state()
        assert state['idle'] is False and state['blocks_active'] == 1 and state['records_unsent'] > 0
        port.write(b'\x18')
        gate.proceed.set()
        wait_for(lambda: port.get_queue_state()['idle'], 3)
        state = port.get_queue_state()
        assert (state['lines_waiting'], state['blocks_waiting'], state['blocks_active']) == (0, 0, 0)
        # a second run after the reset counts again
        gate2 = GatedBoard(api)
        port.write(b'G91G1X0.5F600\n')
        assert gate2.reached.wait(3)
        assert port.get_queue_state()['idle'] is False
        gate2.proceed.set()
        wait_for(lambda: port.get_queue_state()['idle'], 3)
    finally:
        gate.proceed.set()
        port.close()
    assert port.get_queue_state()['idle'] is False    # a closed port is never idle


def test_port_queue_state_stays_busy_during_feed_hold_and_ends_idle():
    port, api, gate = _queue_port()
    try:
        port.write(b'G91G1X0.5F600\nG1Y0.5F600\n')
        assert gate.reached.wait(3)
        port.write(b'!')
        gate.proceed.set()
        wait_for(lambda: api.state == State.PAUSED)
        held = port.get_queue_state()
        assert held['idle'] is False and held['blocks_active'] == 1
        port.write(b'~')
        wait_for(lambda: port.get_queue_state()['idle'], 5)
    finally:
        gate.proceed.set()
        port.close()


def test_port_queue_state_queued_lines_and_board_fifo():
    port, api, gate = _queue_port()
    gate.fifo = 9000
    try:
        port.write(b'G91G1X0.5F600\nG1Y0.5F600\nG1X-0.5\n')
        assert gate.reached.wait(3)
        wait_for(lambda: port.get_queue_state()['lines_waiting'] == 2)
        state = port.get_queue_state()
        assert state['board_queued'] is True
        gate.fifo = 12000
        gate.proceed.set()
        wait_for(lambda: port.get_queue_state()['lines_waiting'] == 0, 5)
        wait_for(lambda: port.get_queue_state()['idle'], 5)
        assert port.get_queue_state()['board_queued'] is False
    finally:
        gate.fifo = 12000
        gate.proceed.set()
        port.close()


def _io_config():
    from appPlugins.Common.ecut.ecut_config import EcutBoardConfig, InputSignal, OutputSignal, SignalPolarity
    cfg = EcutBoardConfig()
    cfg.inputs = {'PROBE': InputSignal(True, 3, SignalPolarity.ACTIVE_HIGH, 0),
                  'DOOR': InputSignal(True, 4, SignalPolarity.ACTIVE_LOW, 0),
                  'FEED_HOLD': InputSignal(True, 5, SignalPolarity.ACTIVE_HIGH, 0, port=2),
                  'CYCLE_START': InputSignal(True, 20, SignalPolarity.ACTIVE_HIGH, 0)}
    cfg.outputs = {'FLOOD': OutputSignal(True, 1, False), 'MIST': OutputSignal(True, 1, False),
                   'LASER': OutputSignal(True, 2, True), 'STEP_X': OutputSignal(True, 3, False),
                   'SPINDLE_PWM': OutputSignal(True, 4, False), 'OFF': OutputSignal(False, 5, False),
                   'HIGH': OutputSignal(True, 9, False)}
    return cfg


def test_ecut_io_decode_inputs_outputs_and_gray_cases():
    from appPlugins.Common.ecut.ecut_controller import decode_ecut_io, effective_inputs, effective_outputs
    cfg = _io_config()
    cfg.safety.estop_input_enabled = True
    cfg.safety.estop_input_pin = 7
    ins, outs = effective_inputs(cfg), effective_outputs(cfg)
    assert [e['names'] for e in outs] == [['FLOOD', 'MIST'], ['LASER']]
    state = {'fresh': True, 'configured': True, 'inputs': 1 << 3 | 1 << 7, 'outputs': 1 << 1}
    got = decode_ecut_io(state, ins, outs)
    assert got['PROBE'] == (True, '')
    assert got['DOOR'][0] is True          # active low, pin low
    assert got['ESTOP'][0] is not None    # safety override shows the E-stop
    assert got['FEED_HOLD'][0] is None and 'port/pin' in got['FEED_HOLD'][1]
    assert got['CYCLE_START'][0] is None
    assert got['FLOOD'] == got['MIST'] == (True, '')
    assert got['LASER'] == (True, '')       # inverted output, pin low
    assert 'STEP_X' not in got and 'HIGH' not in got
    for bad in ({**state, 'fresh': False}, {**state, 'configured': False}):
        assert all(v[0] is None for v in decode_ecut_io(bad, ins, outs).values())


def test_io_tab_reads_only_the_cached_state_and_writes_through_the_port_worker():
    import os
    import sys
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from PyQt6 import QtWidgets
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from appPlugins.Common.ecut.ecut_controller import effective_inputs, effective_outputs
    from tests.grbl_stream_helpers import make_stream_tool
    from tests.test_levelling_tool import FakeGrbl
    QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    cfg = _io_config()
    cfg.safety.estop_input_enabled = True
    cfg.safety.estop_input_pin = 7

    class Port(FakeGrbl):
        @staticmethod
        def effective_inputs():
            return effective_inputs(cfg)

        @staticmethod
        def effective_outputs():
            return effective_outputs(cfg)

        def __init__(self):
            super().__init__()
            self.calls = []
            self.io = {'fresh': True, 'configured': True, 'connected': True, 'busy': False, 'inputs': 1 << 3 | 1 << 7,
                       'outputs': 0}

        def get_motion_settings(self):
            return {'revision': 7}

        save_motion_settings = calibration_move = lambda self, *args: None

        def get_io_state(self):
            self.calls.append('io')
            return dict(self.io)

        def set_manual_output(self, pin, active, revision):
            self.calls.append(('set', pin, active, revision))
            self.io['outputs'] = self.io['outputs'] | (1 << pin) if active else self.io['outputs'] & ~(1 << pin)
            return dict(self.io)

    port = Port()
    tool = make_stream_tool(port)
    tool._status_poll_timer = MagicMock()
    tool.io_discovery_sig = MagicMock()
    tool.ecut_motion_result_sig.emit.side_effect = tool._on_ecut_motion_result
    io = tool.sender_io
    io._page_shown = lambda: True
    page = io.new_page()
    io.discover(port)
    try:
        assert port.calls == []
        io.tick()
        assert port.calls == ['io']                              # only the cached state, no other request
        assert page.inputs['PROBE'].state is True
        assert page.inputs['DOOR'].state is True                 # active low, pin low
        assert page.inputs['ESTOP'].state is not None           # the safety E-stop shows
        assert page.inputs['FEED_HOLD'].state is None            # port 2: not readable
        assert page.outputs['FLOOD'].state is False and page.outputs['LASER'].state is True
        assert 'FLOOD / MIST' in page.outputs['FLOOD'].toolTip()
        io.on_output_requested('LASER', False)                   # inverted: Off is the physical high level
        assert port.calls[-1] == ('set', 2, True, 7)
        assert io.pending is None and page.outputs['LASER'].state is False
        io.on_output_requested('FLOOD', True)
        assert port.calls[-1] == ('set', 1, True, 7)
        assert page.outputs['FLOOD'].state is True               # the readback of the write
        port.io['busy'] = True                                   # a busy board takes no write
        io.tick()
        io.on_output_requested('FLOOD', False)
        assert port.calls[-1] == 'io'
    finally:
        page.deleteLater()
        if io._timer is not None:
            io._timer.stop()


def test_io_tab_follows_a_saved_settings_config_pins_and_revision_together():
    import os
    import sys
    from unittest.mock import MagicMock
    from PyQt6 import QtWidgets
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from appPlugins.Common.ecut.ecut_controller import effective_inputs, effective_outputs
    from appPlugins.Common.ecut.ecut_config import InputSignal, OutputSignal, SignalPolarity
    from tests.grbl_stream_helpers import make_stream_tool
    from tests.test_levelling_tool import FakeGrbl
    QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    cfg = _io_config()

    class Port(FakeGrbl):
        effective_inputs = staticmethod(lambda: effective_inputs(cfg))
        effective_outputs = staticmethod(lambda: effective_outputs(cfg))
        save_motion_settings = calibration_move = lambda self, *args: None

        def __init__(self):
            super().__init__()
            self.calls = []
            self.io = {'fresh': True, 'configured': True, 'connected': True, 'busy': False, 'inputs': 0, 'outputs': 0}

        def get_motion_settings(self):
            return {'revision': 7}

        def get_io_state(self):
            return dict(self.io)

        def set_manual_output(self, pin, active, revision):
            self.calls.append(('set', pin, active, revision))
            return dict(self.io)

    port = Port()
    tool = make_stream_tool(port)
    tool._status_poll_timer = MagicMock()
    tool.io_discovery_sig = MagicMock()
    tool.ecut_motion_result_sig.emit.side_effect = tool._on_ecut_motion_result
    io = tool.sender_io
    io._page_shown = lambda: True
    page = io.new_page()
    io.discover(port)
    try:
        io.revision = 7
        assert 'O1' in page.outputs['FLOOD'].text()
        cfg.outputs['FLOOD'] = OutputSignal(True, 6, False)
        cfg.outputs['MIST'] = OutputSignal(True, 6, False)
        cfg.inputs['PROBE'] = InputSignal(True, 8, SignalPolarity.ACTIVE_HIGH, 0)
        port.io['inputs'] = 1 << 8
        dialog = MagicMock()
        tool._ecut_motion_dialog = dialog
        tool._refresh_ecut_motion_io = MagicMock()
        tool._on_ecut_motion_result((port, dialog, 'save', {'revision': 8}, None))
        assert 'O6' in page.outputs['FLOOD'].text()
        io.tick()
        assert page.inputs['PROBE'].state is True              # the new pin, not the old one
        io.on_output_requested('FLOOD', True)
        assert port.calls[-1] == ('set', 6, True, 8)
    finally:
        page.deleteLater()
        if io._timer is not None:
            io._timer.stop()


def test_feed_override_reaches_the_engine_while_a_prepared_program_runs(connection):
    port, api, engine = connection
    wait_for(lambda: not port._startup_pending and not port._active)
    port.prepare_program(['G21', 'WAIT'])
    port.write(b'G21\nWAIT\n')
    wait_for(engine.entered.is_set)
    port.write(bytes([0x91]))
    wait_for(lambda: 0x91 in engine.controls)
    port.write(bytes([0x95]))
    lines = []
    wait_for(lambda: lines.extend(port.readlines()) or any(x.startswith(b'[MSG:E-Cut real-time command refused') for x in lines))
    assert 0x95 not in engine.controls


@pytest.mark.parametrize('motion', ['jog', 'line', 'connect'])
def test_a_tripped_limit_keeps_the_adapter_connected_in_alarm_until_release_and_reset(motion):
    api = make_board_api()
    api.configure_input('X_LIMIT_PLUS', pin=2, polarity=SignalPolarity.ACTIVE_HIGH)
    poll, pressed = api._usb.poll, [motion == 'connect']

    def switch():
        frame = poll()
        return dataclasses.replace(frame, inputs_0_15=frame.inputs_0_15 | 4) if pressed[0] else frame

    api._usb.poll = switch
    port = EcutSenderPort(api=api, timeout=0.2)
    lines = []

    def received(prefix):
        lines.extend(port.readlines())
        return any(line.startswith(prefix) for line in lines)

    try:
        if motion != 'connect':
            wait_for(lambda: not port._startup_pending and not port._active)
            if motion == 'jog':
                port.start_jog(0, 0, 600)
                for _ in range(10):
                    port.refresh_jog()
                    time.sleep(0.02)
            else:
                port.write(b'G21 G91 G1 X20 F600\n')
                time.sleep(0.2)
            pressed[0] = True
        wait_for(lambda: received(b'ALARM:1'))
        wait_for(lambda: not port._active)
        lines.clear()
        port.write(b'\x18')                    # the switch is still pressed: a confirmed reset, and Alarm
        wait_for(lambda: received(b'E-Cut host adapter'))
        port.write(b'?')
        wait_for(lambda: received(b'<Alarm'))
        assert not received(b'ALARM:') and received(b'[MSG:E-Cut: Limit input')
        stopped_at = list(api.position_steps)
        port.write(b'G21 G91 G1 X-1 F600\n')
        wait_for(lambda: received(b'error:9'))
        assert port.is_open and list(api.position_steps) == stopped_at
        pressed[0] = False
        lines.clear()
        port.write(b'\x18')
        wait_for(lambda: received(b'E-Cut host adapter'))
        port.write(b'?')
        wait_for(lambda: received(b'<Idle'))
    finally:
        port.close()


def test_planner_tuning_acts_on_the_next_move_and_the_driver_file_does_not_override_it(tmp_path):
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    keys = ('acceleration_profile', 'scurve_strength', 'rapid_acceleration_percent', 'rapid_settle_ms')
    path = tmp_path / 'ecut.json'

    def connect(**kwargs):
        api = make_board_api()
        records = []
        send = api._usb.send_motion
        api._usb.send_motion = lambda batch: (records.extend(batch), send(batch))[1]
        port = EcutSenderPort(api=api, settings_path=path, timeout=0.5, **kwargs)
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        return api, port, records

    def move(port, records, text):
        del records[:]
        port.write(text)
        assert port.readline() == b'ok\r\n'
        return len(records)

    api, port, records = connect()
    try:
        trapezoid = move(port, records, b'G91G0X5\n')
        port.set_planner_tuning('scurve', 100, 100, 0)
        assert move(port, records, b'G91G0X5\n') > trapezoid
        for bad in (('round', 100, 100, 0), ('scurve', 101, 100, 0), ('scurve', 100, 0, 0), ('scurve', 100, 100, True)):
            with pytest.raises(ValueError):
                port.set_planner_tuning(*bad)
        port.write(b'G4P0.3\n')
        wait_for(lambda: api.state == State.RUNNING)
        with pytest.raises(serial.SerialException, match='busy'):
            port.set_planner_tuning('trapezoid', 0, 50, 10)
        assert port.readline() == b'ok\r\n'
        wait_for(lambda: not port._active)
        assert port.get_planner_tuning() == dict(zip(keys, ('scurve', 100, 100, 0)))
    finally:
        port.close()
    data = json.loads(path.read_text(encoding='utf-8'))
    assert not set(keys) & set(data['machine'])
    data['machine'].update(dict(zip(keys, ('trapezoid', 10.0, 20.0, 30.0))))   # a file that holds the 4 keys
    path.write_text(json.dumps(data), encoding='utf-8')
    api, port, records = connect(planner_tuning=dict(zip(keys, ('scurve', 80, 70, 5))))
    try:
        assert port.get_planner_tuning() == dict(zip(keys, ('scurve', 80, 70, 5)))
    finally:
        port.close()


def test_settle_pause_only_between_a_stopped_rapid_and_the_next_feed_move():
    from appPlugins.Common.ecut.ecut_controller import MotionLine

    def run(settle, *programs):
        api = make_board_api()
        records, pauses = [], []
        send = api._usb.send_motion
        api._usb.send_motion = lambda batch: (records.extend(batch), send(batch))[1]
        dwell = api._dwell
        api._dwell = lambda seconds: (pauses.append((seconds, *(round(v, 2) for v in api.position_mm[:3]))),
                                      dwell(seconds))[1]
        assert api.connect()
        try:
            api.push_config()
            api.config.rapid_settle_ms = api._initialized_config['rapid_settle_ms'] = settle
            start = api.position_mm[:3]
            for program in programs:
                api.run_gcode(program)
            # relative to the start: the fake board does not stand at 0
            pauses[:] = [(seconds, *(round(value - origin, 2) for value, origin in zip(at, start)))
                         for seconds, *at in pauses]
            return (pauses, [record[4:] for record in records],
                    [value - origin for value, origin in zip(api.position_mm[:3], start)])
        finally:
            api.disconnect()

    # XY -> Z is a blended corner: no pause
    pauses, _, end = run(100, ['G91', 'G0Z2', 'G0X1', 'G1Z-3F300', 'G0Z3', 'G0X1'])
    assert pauses == [] and end == pytest.approx([2, 0, 2])
    # a reversal stops the path: the pause is at the end of the rapid; between 2 rapids and after the last none
    pauses, _, end = run(100, ['G91', 'G0Z2', 'G1Z-3F300', 'G0Z3', 'G0X2'])
    assert pauses == [(0.1, 0, 0, 2)] and end == pytest.approx([2, 0, 2])
    exact = ['G91', MotionLine('G0X1', 0.0), MotionLine('G1Z-1F300', 0.0)]   # G61
    assert run(100, exact)[0] == [(0.1, 1, 0, 0)]
    assert run(100, ['G91', 'G0X1'], ['G91', 'G1X1F300'])[0] == [(0.1, 1, 0, 0)]   # 2 lines of a streamed program
    assert run(100, ['G91', 'G0X1'], ['G91', 'G0X1'])[0] == []
    assert run(0, exact)[:2] == ([], run(100, exact)[1])              # the pause adds no record


@pytest.mark.parametrize('control', [b'\x18', b'\x85'])
def test_reset_or_stop_ends_the_settle_pause_at_once(control):
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    api = make_board_api()
    pausing = threading.Event()
    dwell = api._dwell
    api._dwell = lambda seconds: (pausing.set(), dwell(seconds))[1]
    port = EcutSenderPort(api=api, timeout=0.5)
    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        port.set_planner_tuning('trapezoid', 100, 100, 2000)
        port.write(b'G91G0X1\n')
        assert port.readline() == b'ok\r\n'
        before = list(api._usb.positions)
        port.write(b'G91G1X1F600\n')
        assert pausing.wait(2)
        started = time.monotonic()
        port.write(control)
        wait_for(lambda: api.state == State.IDLE and not port._active)
        assert time.monotonic() - started < 1
        assert api._usb.positions == before
    finally:
        port.close()


def connect_with_preferences(monkeypatch, folder, options, session=None, tool=None):
    """The Sender's E-Cut connect with a RAM board; ``folder`` stands for the AppData folder, ``session`` for the
    plugin's session store, ``tool`` for a Sender of the caller. -> (port, error)"""
    from types import MethodType, SimpleNamespace
    from unittest.mock import MagicMock
    from PyQt6 import QtCore
    from appPlugins.Common.ecut import ecut_protocol, ecut_sender_port
    from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender

    real_port = EcutSenderPort      # the class of the module import: a second call meets the patch
    monkeypatch.setattr(QtCore.QStandardPaths, 'writableLocation', lambda *args: str(folder))
    monkeypatch.setattr(ecut_protocol, 'find_boards', lambda *args: [object()])
    monkeypatch.setattr(ecut_sender_port, 'EcutSenderPort',
                        lambda **kwargs: real_port(api=make_board_api(), **kwargs))
    results = []
    run_at_once = SimpleNamespace(emit=lambda task: task['fcn']())
    if tool is None:
        tool = SimpleNamespace(app=SimpleNamespace(log=MagicMock(), inform=MagicMock()), _ecut_prefs_serial=0,
                               _ecut_board_serial=0)
        for name in ('session_option', 'set_session_option', '_ecut_machine_values', '_ecut_keep_machine_values'):
            setattr(tool, name, MethodType(getattr(ToolGCodeSender, name), tool))
    tool.app.options, tool.app.worker_task = options, run_at_once
    tool._physical_connection_allowed = lambda: True
    tool._ecut_planner_tuning = lambda: {'acceleration_profile': 'trapezoid', 'scurve_strength': 100.0,
                                         'rapid_acceleration_percent': 100.0, 'rapid_settle_ms': 0.0}
    tool.ecut_connect_result_sig = SimpleNamespace(emit=results.append)
    tool._session = {} if session is None else session
    ToolGCodeSender._ecut_connect_start(tool, 'USB', object())
    port, error = results[0][2:]
    if port is not None:
        port.test_tool = tool
        port.timeout = 5.0      # a reply takes longer than the 0.1 s of the Sender when the PC is busy
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
    return port, error


def tuned_settings_file(folder):
    """A settings file of the driver with 640 steps/mm on X."""
    from appPlugins.Common.ecut.ecut_gcode_engine import EcutGcodeEngine
    path = folder / 'ecut' / 'grbl_settings.json'
    api = make_board_api()
    api.connect()
    try:
        EcutGcodeEngine(api, settings_path=path).execute_line('$100=640')
    finally:
        api.disconnect()
    return path


def test_a_tuned_settings_file_is_taken_over_into_empty_preferences(monkeypatch, tmp_path):
    path = tuned_settings_file(tmp_path)
    before = path.read_bytes()
    options = {'tools_grbl_ecut_machine': {}}
    port, error = connect_with_preferences(monkeypatch, tmp_path, options)
    assert error is None
    try:
        assert port.get_motion_settings()['axes'][0]['steps_per_mm'] == 640
    finally:
        port.close()
    assert options['tools_grbl_ecut_machine']['machine']['axes'][0]['steps_per_mm'] == 640
    assert path.read_bytes() == before


def test_the_preferences_machine_values_act_and_the_settings_file_keeps_its_own(monkeypatch, tmp_path):
    path = tuned_settings_file(tmp_path)
    stored = json.loads(path.read_text(encoding='utf-8'))
    machine = json.loads(json.dumps(stored['machine']))
    machine['axes'][0]['steps_per_mm'] = 400
    port, error = connect_with_preferences(monkeypatch, tmp_path, {'tools_grbl_ecut_machine': {'machine': machine}})
    assert error is None
    try:
        assert port.get_motion_settings()['axes'][0]['steps_per_mm'] == 400   # also over the file's $100
        port.write(b'$100=500\n')
        assert port.readline() == b'ok\r\n'
        assert port.get_motion_settings()['axes'][0]['steps_per_mm'] == 500
    finally:
        port.close()
    assert json.loads(path.read_text(encoding='utf-8'))['machine'] == stored['machine']


def test_no_settings_file_gives_driver_defaults_and_bad_preferences_refuse_the_connect(monkeypatch, tmp_path):
    options = {'tools_grbl_ecut_machine': {}}
    port, error = connect_with_preferences(monkeypatch, tmp_path, options)
    assert error is None
    try:
        assert port.get_motion_settings()['axes'][0]['steps_per_mm'] == 800
    finally:
        port.close()
    assert options == {'tools_grbl_ecut_machine': {}}
    port, error = connect_with_preferences(monkeypatch, tmp_path, {'tools_grbl_ecut_machine': {'machine': {}}})
    assert port is None and 'Preferences' in str(error)
    # a new install: a change is for the session, the settings file does not hand it to the next application start
    port = connect_with_preferences(monkeypatch, tmp_path, options)[0]
    try:
        port.write(b'$100=400\n')
        assert port.readline() == b'ok\r\n'
    finally:
        port.close()
    port = connect_with_preferences(monkeypatch, tmp_path, options)[0]
    try:
        assert port.get_motion_settings()['axes'][0]['steps_per_mm'] == 800
    finally:
        port.close()
    assert options == {'tools_grbl_ecut_machine': {}}


def test_a_settings_file_that_cannot_be_written_reaches_the_operator_one_time(monkeypatch, tmp_path):
    port, error = connect_with_preferences(monkeypatch, tmp_path, {'tools_grbl_ecut_machine': {}})
    assert error is None
    told = port.test_tool.app.inform.emit
    try:
        (tmp_path / 'ecut' / 'grbl_settings.json.tmp').mkdir(parents=True)     # every write of the file fails now
        for line in (b'$10=0\n', b'$10=1\n'):
            port.write(line)
            wait_for(lambda: b'ok' in port.readline())
        port.reset_input_buffer()       # the replies are gone, as after a drain
        assert [call.args[0] for call in told.call_args_list if 'not saved' in call.args[0]] == [
            call.args[0] for call in told.call_args_list] and told.call_count == 1
    finally:
        port.close()


def test_a_change_of_the_machine_values_lasts_for_the_session(monkeypatch, tmp_path):
    tuned_settings_file(tmp_path)
    options, session = {'tools_grbl_ecut_machine': {}}, {}
    port = connect_with_preferences(monkeypatch, tmp_path, options, session)[0]
    stored = json.dumps(options)
    try:
        port.write(b'$100=-1\n')                                            # a refused write
        assert port.readline().startswith(b'[MSG:') and port.readline().startswith(b'error:')
        with pytest.raises(Exception):                                      # a refused Apply
            port.save_motion_settings(dict(port.get_motion_settings(), revision='old'))
        assert session == {}
        port.write(b'$100=500\n')
        assert port.readline() == b'ok\r\n'
        assert session['tools_grbl_ecut_machine']['machine']['axes'][0]['steps_per_mm'] == 500
        settings = port.get_motion_settings()
        settings['axes'][1]['steps_per_mm'] = 320
        port.save_motion_settings(settings)                                 # the Apply of the dialog
    finally:
        port.close()
    for values, expected in ((session, [500, 320]), ({}, [640, 800])):      # same session, new application start
        port = connect_with_preferences(monkeypatch, tmp_path, options, values)[0]
        try:
            assert [axis['steps_per_mm'] for axis in port.get_motion_settings()['axes'][:2]] == expected
        finally:
            port.close()
    assert json.dumps(options) == stored


def test_the_preferences_field_keeps_an_empty_option_and_returns_edited_machine_values(monkeypatch, tmp_path):
    from PyQt6 import QtWidgets
    from appPlugins.Common.ecut.ecut_gcode_engine import factory_machine_values
    from appPlugins.ToolGcodeSender.SenderMotion import EcutMachineField

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    field = EcutMachineField()
    edits = []
    field.valueChanged.connect(lambda: edits.append(True))
    try:
        x = field.editor.motion_fields[0]
        assert x['steps_per_mm'].value() == 800 and field.get_value() == {}
        pages = field.editor.hardware_book
        assert 'Live I/O' not in [pages.tabText(i) for i in range(pages.count())]
        tuned = factory_machine_values()
        tuned['machine']['axes'][0]['steps_per_mm'] = 400
        tuned['machine']['homing'][0]['retract_mm'] = 3.5              # a value with no widget
        field.set_value(tuned)
        assert field.get_value() == tuned and not edits
        x['acceleration_mm_s2'].setValue(123)
        value = field.get_value()
        assert edits and value['machine']['axes'][0]['acceleration_mm_s2'] == 123
        assert value['machine']['homing'][0]['retract_mm'] == 3.5
        sections = field.editor.hardware_tabs
        sections.homing_fields[1]['retract_mm'].setValue(4.5)
        sections.section_fields['safety']['feed_hold_on_door_open'].setChecked(True)
        value = field.get_value()
        assert (value['machine']['homing'][1]['retract_mm'], value['machine']['safety']['feed_hold_on_door_open']) == (
            4.5, True)
        x['soft_limits_enabled'].setChecked(True)                       # minimum above maximum: not taken
        x['soft_limit_negative_mm'].setValue(500)
        assert field.get_value() == value and field.status_label.text()
        field.set_value({})
        assert field.get_value() == {} and x['steps_per_mm'].value() == 800
    finally:
        field.deleteLater()
        app.processEvents()
    port, error = connect_with_preferences(monkeypatch, tmp_path, {'tools_grbl_ecut_machine': value})
    assert error is None
    try:
        axis = port.get_motion_settings()['axes'][0]
        assert (axis['steps_per_mm'], axis['acceleration_mm_s2']) == (400, 123)
        assert port.get_motion_settings()['hardware']['homing'][1]['retract_mm'] == 4.5
    finally:
        port.close()


def test_preferences_apply_reaches_an_idle_ecut_and_else_acts_at_the_next_connect(monkeypatch, tmp_path):
    from appCommon.Common import LoudDict
    from appPlugins.Common.ecut.ecut_gcode_engine import factory_machine_values
    from tests.test_levelling_tool import make_audit_tool

    key, session = 'tools_grbl_ecut_machine', {}
    tool = make_audit_tool()
    tuned_settings_file(tmp_path)
    options = LoudDict({key: {}})
    options.set_change_callback(lambda name: tool.ecut_machine_preferences_changed())   # as the application
    port = connect_with_preferences(monkeypatch, tmp_path, options, session, tool)[0]
    port.write(b'$101=320\n')                               # the import into Preferences is no missed change
    wait_for(lambda: port.readline() == b'ok\r\n')
    assert session.pop(key)['machine']['axes'][1]['steps_per_mm'] == 320
    tool.app.options = dict(options)
    tool.grbl.grbl_ser_port = tool._ecut_machine_port = port
    tool.grbl._grbl_connected = True
    tool.ecut_motion_result_sig.emit.side_effect = tool._on_ecut_motion_result
    tool._grbl_read_after_connect = lambda op: 'ok'               # the discovery after a save

    def apply_preferences(steps, deviation=0.01):
        values = factory_machine_values()
        values['machine']['axes'][0]['steps_per_mm'] = steps
        values['machine']['junction_deviation_mm'] = deviation
        tool.app.options[key] = values
        session.pop(key, None)                  # as preferences_option_changed does
        tool.app.inform.emit.reset_mock()
        tool.ecut_machine_preferences_changed()
        return ' '.join(call.args[0] for call in tool.app.inform.emit.call_args_list)

    def command(line):
        port.write(line + b'\n')
        wait_for(lambda: port.readline() == b'ok\r\n')      # $C also sends the banner again

    def on_board():
        settings = port.get_motion_settings()
        return settings['axes'][0]['steps_per_mm'], settings['hardware']['junction_deviation_mm']

    try:
        assert 'has the new machine settings' in apply_preferences(400, 0.03)
        assert on_board() == (400, 0.03)

        # an open motion dialog shows the new values; one with an edit keeps the edit and says so
        from PyQt6 import QtWidgets
        from appPlugins.ToolGcodeSender.SenderMotion import EcutMotionDialog
        qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        dialog = EcutMotionDialog(port.get_motion_settings())
        tool._ecut_motion_dialog, tool._ecut_motion_port = dialog, port
        apply_preferences(450, 0.03)
        assert dialog.values()['axes'][0]['steps_per_mm'] == 450 and not dialog.is_dirty()
        dialog.motion_fields[0]['steps_per_mm'].setValue(600)
        apply_preferences(400, 0.03)
        assert dialog.values()['axes'][0]['steps_per_mm'] == 600
        assert 'edits are kept' in dialog.status_label.text()
        tool._ecut_motion_dialog = None
        dialog.deleteLater()

        port.save_motion_settings(port.get_motion_settings())         # the dialog sends the value unchanged
        command(b'$C')                                                # check mode: the driver refuses the push
        message = apply_preferences(500)
        assert 'check mode' in message and 'next connect' in message, message
        assert on_board() == (400, 0.03)
        command(b'$C')
        command(b'$100=320')                                          # must not hide the Preferences value
    finally:
        port.close()
    options = tool.app.options
    port = connect_with_preferences(monkeypatch, tmp_path, options, session)[0]
    try:
        assert port.get_motion_settings()['axes'][0]['steps_per_mm'] == 500
    finally:
        port.close()


@pytest.mark.parametrize('motion', ['continuous', 'step'])
def test_a_limit_alarm_permits_only_a_jog_away_from_the_switch(motion):
    api = make_board_api()
    api.configure_input('X_LIMIT_PLUS', pin=2, polarity=SignalPolarity.ACTIVE_HIGH)
    poll, pressed = api._usb.poll, [True]

    def switch():
        frame = poll()
        return dataclasses.replace(frame, inputs_0_15=frame.inputs_0_15 | 4) if pressed[0] else frame

    api._usb.poll = switch
    port = EcutSenderPort(api=api, timeout=0.2)
    lines = []

    def received(text):
        lines.extend(port.readlines())
        return any(text in line for line in lines)

    def jog(axis, sign):
        lines.clear()
        if motion == 'step':
            port.write(b'$J=G91 G21 %s%s F600\n' % (b'XY'[axis:axis + 1], b'-0.5' if sign < 0 else b'0.5'))
            return
        wait_for(lambda: not port._active and port._jog_request is None)
        port.start_jog(axis, 0 if sign > 0 else 1, 600)
        for _ in range(8):
            port.refresh_jog()
            time.sleep(0.02)
        port.stop_jog()

    try:
        wait_for(lambda: received(b'ALARM:1'))
        start = list(api.position_steps)
        for axis, sign in ((0, 1), (1, -1)):     # into the switch, another axis
            jog(axis, sign)
            wait_for(lambda: received(b'error:9'))
            assert list(api.position_steps) == start
        records, send_motion = [], api._usb.send_motion
        api._usb.send_motion = lambda values: (records.extend(values), send_motion(values))[1]
        if motion == 'step':
            lines.clear()
            port.write(b'$J=G20 G21 G91 X-0.1 F2\n')     # 2 unit words
            wait_for(lambda: received(b'error:21'))
            assert list(api.position_steps) == start
            api.feed_override = 2.0
        jog(0, -1)
        wait_for(lambda: received(b'still active'))
        assert api.position_steps[0] < start[0] and api.position_steps[1:] == start[1:]
        if motion == 'step':                             # 1 record = 1 ms: the override does not pass the cap
            assert len(records) * 0.001 >= 0.5 / (api.LIMIT_OFF_FEED_MM_MIN / 60)
        pressed[0] = False
        port.write(b'?')
        wait_for(lambda: received(b'<Alarm'))    # only a reset ends the alarm
        port.write(b'\x18')
        wait_for(lambda: received(b'E-Cut host adapter'))
        port.write(b'?')
        wait_for(lambda: received(b'<Idle'))
    finally:
        port.close()


@pytest.mark.parametrize('motion', ['continuous', 'step'])
def test_the_backlash_take_up_of_a_limit_jog_stays_within_the_cap(motion):
    import struct
    api = make_board_api()
    api.configure_input('X_LIMIT_PLUS', pin=2, polarity=SignalPolarity.ACTIVE_HIGH)
    api.config.axes[0].backlash_mm = 0.5
    api.config.axes[0].backlash_compensation_enabled = True
    api.config.unverified.backlash = True
    poll, pressed = api._usb.poll, [False]

    def switch():
        frame = poll()
        return dataclasses.replace(frame, inputs_0_15=frame.inputs_0_15 | 4) if pressed[0] else frame

    api._usb.poll = switch
    port = EcutSenderPort(api=api, timeout=0.2)
    lines, records, send_motion = [], [], api._usb.send_motion
    api._usb.send_motion = lambda values: (records.extend(values), send_motion(values))[1]
    scale = api.config.axes[0].steps_per_mm * api.config.interpolation_factor
    cap = api.LIMIT_OFF_FEED_MM_MIN / 60 * scale / 1000             # counts per 1 ms record

    def received(text):
        lines.extend(port.readlines())
        return any(text in line for line in lines)

    def counts():
        return [abs(struct.unpack_from('>6h', record, 4)[0]) for record in records]

    def step(distance):
        lines.clear()
        records.clear()
        port.write(b'$J=G91 G21 X%.1f F600\n' % distance)
        wait_for(lambda: received(b'ok'))
        wait_for(lambda: not port._active and api.state == State.IDLE)

    try:
        wait_for(lambda: received(b'E-Cut host adapter'))
        step(1)
        step(-.5)                                                   # a reversal away from any switch
        assert max(counts()) > 2 * cap                              # keeps the rapid take-up
        step(.5)
        pressed[0] = True                                           # the next jog off it reverses again
        wait_for(lambda: received(b'ALARM:1'))
        api.feed_override = 2.0
        records.clear()
        start = api.logical_position_mm()[0]
        if motion == 'step':
            port.write(b'$J=G91 G21 X-0.5 F600\n')
        else:
            port.start_jog(0, 1, 600)
            for _ in range(40):
                port.refresh_jog()
                time.sleep(0.02)
            port.stop_jog()
        wait_for(lambda: received(b'still active'))
        moved = counts()
        # the board travels the take-up of 0.5 mm on top of the tool travel
        assert sum(moved) / scale - (start - api.logical_position_mm()[0]) == pytest.approx(0.5, abs=1e-3)
        assert max(sum(moved[i:i + 50]) for i in range(len(moved) - 49)) <= 50 * cap + 2
    finally:
        port.close()


@pytest.mark.parametrize('ramp', [200, 1, .1])
def test_a_jog_off_a_stuck_limit_switch_stays_within_the_cap(monkeypatch, ramp):
    from types import SimpleNamespace
    from appPlugins.Common.ecut import ecut_controller

    clock = [0.0]       # the controller paces the jog on this clock: no real waits
    monkeypatch.setattr(ecut_controller, 'time', SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)))
    api = make_board_api()
    api.configure_input('X_LIMIT_PLUS', pin=2, polarity=SignalPolarity.ACTIVE_HIGH)
    axis = api.config.axes[0]
    axis.acceleration_mm_s2 = axis.deceleration_mm_s2 = ramp
    scale = axis.steps_per_mm * api.config.interpolation_factor
    poll = api._usb.poll

    def stuck():
        frame = poll()
        return dataclasses.replace(frame, inputs_0_15=frame.inputs_0_15 | 4)

    api._usb.poll = stuck
    port = EcutSenderPort(api=api, timeout=0.2)
    port.JOG_LEASE_SECONDS = 60
    lines = []

    def received(text):
        lines.extend(port.readlines())
        return any(text in line for line in lines)

    try:
        wait_for(lambda: received(b'ALARM:1'))
        start = api.position_steps[0]
        wait_for(lambda: not port._active and port._jog_request is None)
        port.start_jog(0, 1, 100)
        wait_for(lambda: received(b'still active'), timeout=20)
        assert 4.99 <= abs(api.position_steps[0] - start) / scale <= 5
    finally:
        port.close()


def test_the_sender_jog_works_in_a_limit_alarm_and_a_refusal_is_shown():
    from unittest.mock import MagicMock
    from appPlugins.Common.grbl.grbl_protocol import parse_grbl_status_report
    from tests.test_levelling_tool import make_audit_tool

    api = make_board_api()
    api.configure_input('X_LIMIT_PLUS', pin=2, polarity=SignalPolarity.ACTIVE_HIGH)
    poll = api._usb.poll

    def switch():
        frame = poll()
        return dataclasses.replace(frame, inputs_0_15=frame.inputs_0_15 | 4)

    api._usb.poll = switch
    port = EcutSenderPort(api=api, timeout=0.2)
    tool = make_audit_tool()
    tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
    tool.ui.jog_fr_entry.get_value.return_value = 600.0
    tool.ui.jog_step_entry.get_value.return_value = 0.5
    lines = []

    def received(text):
        lines.extend(port.readlines())
        return any(text in line for line in lines)

    def report():
        lines.clear()
        port.write(b'?')
        wait_for(lambda: received(b'<Alarm'))
        status = next(line for line in lines if line.startswith(b'<'))
        tool._on_status_report(parse_grbl_status_report(status.decode()))

    def jog(direction):
        tool.app.inform.emit.reset_mock()
        tool.on_grbl_jog(direction)
        return ' '.join(call.args[0] for call in tool.app.inform.emit.call_args_list)

    try:
        wait_for(lambda: received(b'ALARM:1'))
        tool.grbl.grbl_ser_port, tool.grbl._grbl_connected = port, True
        tool.grbl._grbl_recovery = 'needs_home'          # as after the reset of the operator
        start = list(api.position_steps)
        report()
        message = jog('xplus')                      # into the switch: the driver refuses
        assert 'Jog failed' in message and 'active limit X_LIMIT_PLUS' in message, message
        assert list(api.position_steps) == start and tool.grbl._grbl_op is None
        report()
        message = jog('xminus')
        assert api.position_steps[0] < start[0] and 'still active' in message, message
        # another controller in Alarm with the same report takes no jog
        tool.grbl.grbl_ser_port, tool.grbl._grbl_recovery = MagicMock(), None
        tool._on_status_report(parse_grbl_status_report('<Alarm|MPos:0.000,0.000,0.000|Pn:X>'))
        assert 'alarm' in jog('xminus')
    finally:
        port.close()


@pytest.mark.parametrize('action, after', [
    ('on_stream_stop', 'active'), ('_on_hold_button', 'active'), ('on_stream_stop', 'released'),
    ('on_stream_stop', 'no stop')])
def test_stop_and_hold_end_a_running_jog_off_a_limit_switch(action, after):
    """After a confirmed stop the axis can be jogged further off the switch, else a reset stays necessary."""
    from PyQt6 import QtCore
    from appPlugins.Common.grbl.grbl_protocol import parse_grbl_status_report
    from tests.test_levelling_tool import make_audit_tool

    api = make_board_api()
    api.configure_input('X_LIMIT_PLUS', pin=2, polarity=SignalPolarity.ACTIVE_HIGH)
    poll = api._usb.poll
    pressed = [True]
    api._usb.poll = lambda: (dataclasses.replace(frame := poll(), inputs_0_15=frame.inputs_0_15 | 4)
                             if pressed[0] else poll())
    port = EcutSenderPort(api=api, timeout=0.2)
    tool = make_audit_tool()
    threads = []
    tool.app.worker_task.emit.side_effect = lambda task: (
        threads.append(threading.Thread(target=task['fcn'], daemon=True)), threads[-1].start())
    tool.ui.jog_fr_entry.get_value.return_value = 60.0      # 5 mm take 5 s
    tool.ui.jog_step_entry.get_value.return_value = 5.0
    lines = []

    def received(text):
        lines.extend(port.readlines())
        return any(text in line for line in lines)

    def ended():
        QtCore.QCoreApplication.processEvents()
        return (tool.grbl._grbl_op is None and tool._grbl_stop_phase is None and not tool.grbl._grbl_reset_pending)

    def report():
        lines.clear()
        port.write(b'?')
        wait_for(lambda: received(b'<'))
        status = next(line for line in lines if line.startswith(b'<'))
        tool._on_status_report(parse_grbl_status_report(status.decode()))

    try:
        wait_for(lambda: received(b'ALARM:1'))
        tool.grbl.grbl_ser_port, tool.grbl._grbl_connected = port, True
        tool.grbl._grbl_recovery = 'needs_home'
        report()
        # nothing moves: the home-needed rule stands
        assert tool.action_allowed('stop') and tool.action_allowed('hold')
        start = api.position_steps[0]
        tool.on_grbl_jog('xminus')
        wait_for(lambda: api.position_steps[0] != start)
        assert tool.action_allowed('stop') is None and tool.action_allowed('hold') is None
        pressed[0] = after != 'released'
        if after == 'no stop':
            def no_idle(interlock=False):
                raise EcutError('timeout waiting for stopped board with inactive outputs')
            api._wait_idle = no_idle
        getattr(tool, action)()
        time.sleep(0.3)
        stopped = api.position_steps[0]
        time.sleep(0.3)
        assert api.position_steps[0] == stopped
        assert abs(stopped - start) < 2.0 * api.config.axes[0].steps_per_mm * api.config.interpolation_factor
        if after == 'no stop':
            wait_for(lambda: (ended(), tool.grbl._grbl_reset_pending)[1], timeout=8)      # the reset byte went out
            time.sleep(0.5)
            assert tool.grbl._grbl_recovery == 'needs_reset' and tool.action_allowed('jog')
            return
        wait_for(ended, timeout=12)
        assert tool.grbl._grbl_recovery == 'needs_home'
        report()
        assert all(tool.action_allowed(name) for name in ('start', 'zero', 'probe', 'macro', 'console'))
        assert (tool.action_allowed('jog') is None) == (after == 'active')
        if after == 'active':
            tool.on_grbl_jog('xplus')       # into the switch: the driver refuses it
            wait_for(ended)
            assert api.position_steps[0] == stopped and tool.grbl._grbl_recovery == 'needs_home'
            tool.on_grbl_jog('xminus')
            wait_for(lambda: api.position_steps[0] < stopped)
            tool.on_stream_stop()
            wait_for(ended, timeout=12)
    finally:
        if after == 'no stop':
            with contextlib.suppress(serial.SerialException):      # the driver ended with that error
                port.close()
        for thread in threads:
            thread.join(6)
        port.close()


@pytest.mark.parametrize('when', ['connect', 'reset'])
def test_the_estop_bit_of_the_board_keeps_the_adapter_connected_in_alarm(when):
    api = make_board_api()
    poll, pressed = api._usb.poll, [when == 'connect']

    def button():
        frame = poll()
        return dataclasses.replace(frame, status=frame.status | 8) if pressed[0] else frame

    api._usb.poll = button
    port = EcutSenderPort(api=api, timeout=0.2)
    lines = []

    def received(text):
        lines.extend(port.readlines())
        return any(text in line for line in lines)

    try:
        if when == 'reset':
            wait_for(lambda: not port._startup_pending and not port._active)
            pressed[0] = True
        wait_for(lambda: received(b'ALARM:10'))
        lines.clear()
        port.write(b'\x18')                      # the button is still pressed
        wait_for(lambda: received(b'ALARM:10'), timeout=6)
        port.write(b'G21 G91 G1 X-1 F600\n')
        wait_for(lambda: received(b'error:9'))
        assert port.is_open
        pressed[0] = False
        lines.clear()
        port.write(b'\x18')
        wait_for(lambda: received(b'E-Cut host adapter'))
        port.write(b'?')
        wait_for(lambda: received(b'<Idle'))
    finally:
        port.close()

def read_until(port, lines, predicate):
    wait_for(lambda: lines.extend(port.readlines()) or predicate())


def errors_and_oks(lines):
    return [line.strip() for line in lines if line.startswith((b'ok', b'error:'))]


@pytest.mark.parametrize('queued', [False, True], ids=['nothing-queued', 'move-queued'])
def test_alarm_ends_a_feed_hold_and_unlock_gets_its_reply(queued):
    import struct
    from appPlugins.Common.ecut import decode_rx_report, ecut_crc60
    from test_ecut_verified import report
    api = make_board_api()
    api.configure_input('X_LIMIT_PLUS', pin=2, polarity=SignalPolarity.ACTIVE_HIGH)
    port = EcutSenderPort(api=api, timeout=0.05)
    try:
        port.readline()
        before = list(api.position_mm)
        port.write(b'!')
        wait_for(lambda: port._held)
        if queued:
            port.write(b'G91G1X1F60\n')
        data = bytearray(report(tuple(api.position_steps)))
        struct.pack_into('>H', data, 31, 4)
        struct.pack_into('>I', data, 61, ecut_crc60(data[1:61]))
        api._usb.poll = lambda: decode_rx_report(data)
        wait_for(lambda: api.state == State.ESTOP)
        port.write(b'$X\n')
        replies = []
        count = 2 if queued else 1
        read_until(port, replies, lambda: len(errors_and_oks(replies)) >= count)
        assert errors_and_oks(replies) == [b'error:9'] * count
        port.write(b'~')
        time.sleep(0.05)
        assert list(api.position_mm) == before
    finally:
        port.close()


@pytest.mark.parametrize('queued', [False, True], ids=['nothing-queued', 'line-queued'])
def test_jog_line_during_a_feed_hold_is_refused_and_never_runs(queued):
    api = make_board_api()
    port = EcutSenderPort(api=api, timeout=0.05)
    try:
        port.readline()
        wait_for(lambda: not port._active and not port._startup_pending)
        before = list(api.position_mm)
        port.write(b'!')
        if queued:
            port.write(b'G21\n')
        port.write(b'$J=G91 X1 F100\nG91G0X2\n')
        replies = []
        expected = ([b'ok'] if queued else []) + [b'error:8', b'error:8']
        if not queued:      # nothing waits before it: both replies come during the hold
            read_until(port, replies, lambda: len(errors_and_oks(replies)) >= len(expected))
            assert errors_and_oks(replies) == expected
        port.write(b'~')
        read_until(port, replies, lambda: len(errors_and_oks(replies)) >= len(expected))
        assert errors_and_oks(replies) == expected
        assert list(api.position_mm) == before
        # after Resume a jog is taken
        port.write(b'$J=G91 X1 F600\n')
        replies = []
        read_until(port, replies, lambda: errors_and_oks(replies))
        assert errors_and_oks(replies) == [b'ok']
        assert api.position_mm[0] > before[0]
    finally:
        port.close()


COUNTS_PER_MM = 51200


def walled_api(walls, retract_mm):
    """An EcutAPI on a memory board whose probe touches `walls`: {axis: (contact in mm, ...)}."""
    from test_ecut_sensors import SensorBoard, sensor_api

    class WallBoard(SensorBoard):
        def cmd(self, opcode, params=b''):
            if int(opcode) != 0xae:
                return super().cmd(opcode, params)
            self.commands.append((opcode, params))
            self.active = False
            for axis, offset in enumerate((4, 12, 20)):
                low, high = struct.unpack_from('>II', params, offset)
                target = (high << 32) | low
                target = (target - (1 << 64) if target >= 1 << 63 else target) // 65536
                for wall in (round(contact * COUNTS_PER_MM) for contact in walls.get(axis, ())):
                    if (target < wall <= self.positions[axis] if wall < 0 else
                            target > wall >= self.positions[axis]):
                        target, self.active = wall, True
                self.positions[axis] = target

    api = sensor_api()
    api._usb = WallBoard()
    api.config.probe.max_travel_mm = 5.0
    api.config.probe.retract_mm = retract_mm
    api.config.probe.fast_velocity_mm_s = 5.0
    api.config.probe.slow_velocity_mm_s = 2.0
    api.push_config()
    api._usb.is_open = False
    api._usb.open = lambda: setattr(api._usb, 'is_open', True)
    api._usb.close = lambda: setattr(api._usb, 'is_open', False)
    return api


@contextlib.contextmanager
def probing_sender(api, units, monkeypatch):
    """A Sender (mocked UI: the dock is slow to build) on the adapter, with 1 reserved probe operation."""
    from PyQt6 import QtWidgets
    from grbl_stream_helpers import make_stream_tool

    monkeypatch.setattr(QtWidgets.QMessageBox, 'question',
                        lambda *args, **kwargs: QtWidgets.QMessageBox.StandardButton.Yes)
    port = EcutSenderPort(api=api, timeout=.02)
    tool = make_stream_tool(port)
    op = None
    try:
        tool.grbl._grbl_identity_pending = True
        tool.app.app_units = tool.units = units
        op = tool.grbl._grbl_reserve('discovery')
        port.reset_input_buffer()
        assert tool._grbl_read_after_connect(op) == 'ok'
        tool.grbl._grbl_release(op)
        op = tool.grbl._grbl_reserve('probe', motion=True)
        results = []
        for name in ('al_result_ready_sig', 'edge_probe_result_sig'):
            signal = MagicMock()
            signal.emit.side_effect = results.append
            setattr(tool, name, signal)
        yield tool, op, results
    finally:
        if op is not None:
            tool.grbl._grbl_release(op)
        tool.grbl.grbl_ser_port = None
        port.close()


# the automatic retract of the adapter, the safe Z and the precision retract of the Sender, all in mm
@pytest.mark.parametrize('units, retract, travel_z, precision', [
    ('MM', 1.0, 2.0, 0.5), ('MM', 0.2, 2.0, 0.5),    # the adapter's retract above and below the precision retract
    ('IN', 2.0, 0.5, None),                         # the adapter stops at the probe start
])
def test_grid_probe_accepts_the_automatic_retract_of_the_adapter(units, retract, travel_z, precision, monkeypatch):
    scale = 1.0 if units == 'MM' else 1.0 / 25.4
    with probing_sender(walled_api({2: (-1.0,)}, retract), units, monkeypatch) as (tool, op, results):
        if precision:
            op.precision_inputs = (round(300.0 * scale, 4), round(precision * scale, 4))
        tool.grbl._grbl_probe_run(op, SimpleNamespace(units=units), {0: (0.0, 0.0)}, 0.1,
                                  round(travel_z * scale, 4), round(-2.9 * scale, 4), round(600.0 * scale, 4),
                                  'G21' if units == 'MM' else 'G20', 20.0)
        assert results[-1]['kind'] == 'probe', tool.app.inform.emit.call_args_list[-3:]
        assert results[-1]['heights'][0] == pytest.approx(-1.0 * scale, abs=1e-3)
        assert tool.grbl._grbl_recovery is None


@pytest.mark.parametrize('units, retract, pulloff, directions', [
    ('MM', 1.0, 0.5, ('xminus',)), ('IN', 0.2, 0.5, ('yplus',)),
])
def test_edge_probe_accepts_the_automatic_retract_of_the_adapter(units, retract, pulloff, directions, monkeypatch):
    scale = 1.0 if units == 'MM' else 1.0 / 25.4
    api = walled_api({0: (-1.0, 1.0), 1: (-1.0, 1.0)}, retract)
    with probing_sender(api, units, monkeypatch) as (tool, op, results):
        tool.grbl._grbl_edge_probe_run(op, units, directions, round(2.0 * scale, 4), round(3.0 * scale, 4),
                                       round(600.0 * scale, 4), round(pulloff * scale, 4),
                                       'G21' if units == 'MM' else 'G20', 20.0)
        assert results[-1]['kind'] == 'edge', tool.app.inform.emit.call_args_list[-3:]
        direction = directions[0]
        contact = results[-1]['contact']['xy'.index(direction[0])]
        assert contact == pytest.approx((1.0 if direction.endswith('plus') else -1.0) * scale, abs=1e-3)


@pytest.mark.parametrize('kind', ['grid', 'edge'])
def test_probe_refuses_a_stop_beyond_the_automatic_retract(kind, monkeypatch):
    # the tool stands 1 mm back from the contact, 2 times the retract that the adapter states
    monkeypatch.setattr(EcutSenderPort, 'probe_retract_mm', property(lambda self: 0.5), raising=False)
    api = walled_api({0: (-1.0,), 2: (-1.0,)}, 1.0)
    with probing_sender(api, 'MM', monkeypatch) as (tool, op, results):
        if kind == 'grid':
            tool.grbl._grbl_probe_run(op, SimpleNamespace(units='MM'), {0: (0.0, 0.0)}, 0.1, 2.0, -2.9, 60.0,
                                      'G21', 20.0)
        else:
            tool.grbl._grbl_edge_probe_run(op, 'MM', ('xminus',), 2.0, 3.0, 60.0, 0.5, 'G21', 20.0)
        assert results[-1]['kind'] == 'failed'
