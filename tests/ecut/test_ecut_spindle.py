"""Spindle wire fixtures verified against unloaded SH-9001 DAC measurements."""
import dataclasses
import struct
import time

import pytest

from appPlugins.Common.ecut import EcutBoardConfig, EcutError, SpindleControl
from appPlugins.Common.ecut import ecut_protocol
from appPlugins.Common.ecut import EcutAPI, EcutUsbError, State
from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
from test_ecut_capabilities import IoBoard
from test_ecut_sender_port import make_board_api, wait_for


def test_pwm_builder_matches_the_measured_half_scale_packet():
    builder = getattr(ecut_protocol, 'build_spindle_pwm_packet', None)
    assert callable(builder), 'Verified B0 PWM packet builder is missing'
    # Capture 31: 4.974 V; all step-drive and unused bytes zero.
    expected = bytes.fromhex(
        '00b0000000010000000000000000000000000000000000000000000000000000'
        '03e801f40000000000000000000000000000000000000000000000000000000000')
    assert builder(1000, 500) == expected


def test_raw_pwm_period_survives_configuration_roundtrip():
    config = EcutBoardConfig()
    config.spindle.pwm_period_counts = 2048
    restored = EcutBoardConfig.from_dict(config.to_dict())
    assert restored.spindle.to_dict().get('pwm_period_counts') == 2048


@pytest.mark.parametrize('field,value', [
    ('pwm_period_counts', 65536), ('speed_rpm_max', float('nan')),
    ('dwell_on_seconds', -1), ('pwm_frequency_hz', 2500),
])
def test_invalid_or_unverified_spindle_settings_are_rejected(field, value):
    config = EcutBoardConfig()
    config.spindle.control = SpindleControl.PWM
    setattr(config.spindle, field, value)
    with pytest.raises(EcutError):
        config.validate()


class SpindleBoard(IoBoard):
    def __init__(self):
        super().__init__()
        self.positions = [0] * 6
        self.events = []

    def cmd(self, opcode, params=b''):
        self.events.append(('cmd', int(opcode), bytes(params)))
        super().cmd(opcode, params)

    def send_motion(self, records):
        self.events.append(('motion',))
        super().send_motion(records)

    def close(self):
        self.is_open = False


def pwm_api():
    api = EcutAPI()
    api._usb = SpindleBoard()
    api._state = State.IDLE
    api.configure_spindle(SpindleControl.PWM, rpm_max=24000)
    for name, pin in [('SPINDLE_CW', 0), ('SPINDLE_CCW', 1)]:
        api.config.outputs[name].enabled = True
        api.config.outputs[name].pin = pin
    api.push_config()
    api._usb.commands.clear()
    api._usb.events.clear()
    return api


def pwm_values(api):
    return [struct.unpack_from('>H', params, 32)[0]
            for opcode, params in api._usb.commands if opcode == 0xb0]


def output_values(api):
    return [struct.unpack_from('>I', params, 8)[0]
            for opcode, params in api._usb.commands if opcode == 0xaf]


def test_start_uses_calibrated_duty_and_mapped_run_output():
    api = pwm_api()
    api.spindle_on_cw(6000)
    assert pwm_values(api)[-1] == 250
    assert api._usb.outputs == 1


def test_speed_word_is_pending_while_spindle_is_off():
    api = pwm_api()
    api.spindle_speed(6000)
    assert api._usb.commands == []
    api.spindle_on_cw(6000)
    api.spindle_speed(12000)
    assert pwm_values(api)[-1] == 500


def test_zero_speed_clears_run_and_dac_and_can_resume_selected_direction():
    api = pwm_api()
    api.spindle_on_cw(6000)
    api.spindle_speed(0)
    assert pwm_values(api)[-1] == 0
    assert api._usb.outputs == 0
    api.spindle_speed(12000)
    assert pwm_values(api)[-1] == 500
    assert api._usb.outputs == 1


def test_direction_reversal_breaks_old_run_output_before_new_one():
    api = pwm_api()
    api.spindle_on_cw(6000)
    api._usb.commands.clear()
    api.spindle_on_ccw(12000)
    values = output_values(api)
    assert 0 in values and values[-1] == 2
    assert 3 not in values


def test_spindle_off_preserves_coolant():
    api = pwm_api()
    api.config.outputs['FLOOD'].enabled = True
    api.config.outputs['FLOOD'].pin = 2
    api.push_config()
    api.flood_on()
    api.spindle_on_cw(6000)
    api.spindle_off()
    assert pwm_values(api)[-1] == 0
    assert api._usb.outputs == 4


@pytest.mark.parametrize('operation', ['stop', 'estop', 'reset', 'disconnect'])
def test_shutdown_paths_zero_the_dac_and_run_output(operation):
    api = pwm_api()
    api.spindle_on_cw(6000)
    api._usb.commands.clear()
    getattr(api, operation)()
    assert pwm_values(api)[-1] == 0
    assert output_values(api)[-1] == 0


def test_stop_uses_previous_polarity_even_if_configuration_is_mutated():
    api = pwm_api()
    api.spindle_on_cw(6000)
    api.config.outputs['SPINDLE_CW'].inverted = True
    api.config.spindle.pwm_period_counts = 0
    api.stop()
    assert pwm_values(api)[-1] == 0
    assert api._usb.outputs == 0


def test_stop_still_attempts_dac_and_run_off_if_motion_stop_write_fails():
    api = pwm_api()
    api.spindle_on_cw(6000)
    api._usb.commands.clear()
    original = api._usb.cmd

    def fail_stop(opcode, params=b''):
        original(opcode, params)
        if int(opcode) == 0xc8:
            raise EcutUsbError('injected stop failure')

    api._usb.cmd = fail_stop
    with pytest.raises(EcutError):
        api.stop()
    assert pwm_values(api)[-1] == 0
    assert output_values(api)[-1] == 0
    assert api.state == State.ERROR


def test_failed_run_activation_clears_dac_before_returning_error():
    api = pwm_api()
    original = api._usb.cmd

    def fail_active_output(opcode, params=b''):
        if int(opcode) == 0xaf and struct.unpack_from('>I', params, 8)[0] == 1:
            raise EcutUsbError('injected output failure')
        original(opcode, params)

    api._usb.cmd = fail_active_output
    with pytest.raises(EcutError):
        api.spindle_on_cw(6000)
    assert pwm_values(api)[-1] == 0
    assert api._usb.outputs == 0
    assert api.state == State.ERROR


@pytest.mark.parametrize('rpm', [24001])
def test_invalid_rpm_is_rejected_before_any_writes(rpm):
    api = pwm_api()
    with pytest.raises(EcutError):
        api.spindle_on_cw(rpm)
    assert api._usb.commands == []


@pytest.mark.parametrize('lines', [
    ['S6000', 'M3', 'S12000', 'M5', 'M30'],
    ['M3 S6000', 'M3 S12000', 'M5', 'M30'],
])
def test_gcode_spindle_words_execute_verified_packets(lines):
    api = pwm_api()
    api.run_gcode(lines)
    values = pwm_values(api)
    assert 250 in values and 500 in values and values[-1] == 0
    assert api._usb.outputs == 0


@pytest.mark.parametrize('line', ['M3 S25000', 'M3 M4 S6000', 'S1000 S2000'])
def test_invalid_spindle_program_is_rejected_before_earlier_motion(line):
    api = pwm_api()
    with pytest.raises(EcutError):
        api.run_gcode(['G0 X1', line])
    assert api._usb.events == []


def test_unconfigured_reverse_is_rejected_before_any_program_writes():
    api = pwm_api()
    api.config.outputs['SPINDLE_CCW'].enabled = False
    api.push_config()
    api._usb.events.clear()
    with pytest.raises(EcutError):
        api.run_gcode(['G0 X1', 'M4 S6000'])
    assert api._usb.events == []


def test_spindle_is_started_before_motion_in_the_same_block():
    api = pwm_api()
    api.run_gcode(['G0 X0.01 M3 S6000', 'M30'])
    events = api._usb.events
    on = next(i for i, item in enumerate(events) if item[:2] == ('cmd', 0xb0)
              and struct.unpack_from('>H', item[2], 32)[0] == 250)
    motion = next(i for i, item in enumerate(events) if item[0] == 'motion')
    assert on < motion


def test_step_dir_spindle_is_refused_before_initialization_writes():
    api = pwm_api()
    api.config.spindle.control = SpindleControl.STEP_DIR
    with pytest.raises(EcutError):
        api.push_config()
    assert api._usb.commands == []


def test_spindle_run_pin_cannot_be_held_by_an_enabled_alias():
    api = pwm_api()
    api.config.outputs['OUTPUT_0'].enabled = True
    api.config.outputs['OUTPUT_0'].pin = 0
    with pytest.raises(EcutError):
        api.push_config()
    assert api._usb.commands == []


def test_inverted_run_output_and_minimum_rpm_are_respected():
    api = pwm_api()
    api.config.outputs['SPINDLE_CW'].inverted = True
    api.config.spindle.speed_rpm_min = 3000
    api.push_config()
    assert api._usb.outputs == 1
    api.spindle_on_cw(6000)
    assert api._usb.outputs == 0
    api.spindle_off()
    assert api._usb.outputs == 1
    before = len(api._usb.commands)
    with pytest.raises(EcutError):
        api.spindle_on_cw(2999)
    assert len(api._usb.commands) == before


def test_status_loss_before_start_forces_all_outputs_off():
    api = pwm_api()
    api._wait_for_rx = lambda timeout: None
    with pytest.raises(EcutError):
        api.spindle_on_cw(6000)
    assert not any(pwm_values(api))
    assert api._usb.outputs == 0
    assert api.state == State.ERROR


def test_native_estop_status_clears_running_spindle():
    from test_ecut_verified import report
    from appPlugins.Common.ecut import decode_rx_report
    api = pwm_api()
    api.spindle_on_cw(6000)
    api._usb.poll = lambda: decode_rx_report(report(tuple(api._usb.positions), status=9, outputs=1))
    api.poll()
    assert api.state == State.ESTOP
    assert pwm_values(api)[-1] == 0
    assert output_values(api)[-1] == 0


def test_interlock_during_run_readback_cannot_return_success():
    from test_ecut_verified import report
    from appPlugins.Common.ecut import decode_rx_report
    api = pwm_api()
    original = api._usb.poll
    api._usb.poll = lambda: (decode_rx_report(report(tuple(api._usb.positions), status=9, outputs=1))
                            if api._usb.outputs == 1 else original())
    with pytest.raises(EcutError):
        api.spindle_on_cw(6000)
    assert api.state == State.ESTOP
    assert pwm_values(api)[-1] == 0
    assert output_values(api)[-1] == 0


def test_estop_during_dwell_aborts_and_clears_spindle():
    api = pwm_api()
    api.config.spindle.dwell_on_seconds = 0.1
    api.push_config()
    original = api._wait_for_rx

    def status_with_estop(timeout):
        if api._usb.outputs == 1:
            api.estop()
        return original(timeout)

    api._wait_for_rx = status_with_estop
    with pytest.raises(EcutError):
        api.spindle_on_cw(6000)
    assert api.state == State.ESTOP
    assert pwm_values(api)[-1] == 0
    assert api._usb.outputs == 0


def test_short_dwell_accepts_status_at_the_normal_report_interval():
    api = pwm_api()
    api.config.spindle.dwell_on_seconds = 0.005
    api.push_config()
    original = api._usb.poll
    next_report = time.monotonic()

    def periodic_status():
        nonlocal next_report
        if time.monotonic() < next_report:
            return None
        next_report = time.monotonic() + 0.01
        return original()

    api._usb.poll = periodic_status
    api.spindle_on_cw(6000)
    assert api._usb.outputs == 1
    assert api.state == State.IDLE


def test_poll_transport_fault_clears_a_running_spindle():
    api = pwm_api()
    api.spindle_on_cw(6000)

    def failed_status():
        raise EcutUsbError('injected CRC/transport failure')

    api._usb.poll = failed_status
    with pytest.raises(EcutError):
        api.poll()
    assert api.state == State.ERROR
    assert pwm_values(api)[-1] == 0
    assert api._usb.outputs == 0


def test_load_config_cannot_replace_an_open_transport(tmp_path):
    api = pwm_api()
    api.spindle_on_cw(6000)
    transport = api._usb
    with pytest.raises(EcutError, match='disconnect'):
        api.load_config(tmp_path / 'not_read_while_connected.json')
    assert api._usb is transport


def test_connect_cannot_replace_an_open_transport():
    api = pwm_api()
    with pytest.raises(EcutError, match='connected'):
        api.connect()


def test_feed_hold_arriving_during_startup_clears_spindle():
    from test_ecut_verified import report
    from appPlugins.Common.ecut import decode_rx_report, ecut_crc60, SignalPolarity
    api = pwm_api()
    api.configure_input('FEED_HOLD', pin=2, polarity=SignalPolarity.ACTIVE_HIGH, debounce_ms=0)
    api.push_config()

    def hold_after_run_assertion():
        raw = bytearray(report(tuple(api._usb.positions), outputs=api._usb.outputs))
        struct.pack_into('>H', raw, 31, 4 if api._usb.outputs == 1 else 0)
        struct.pack_into('>I', raw, 61, ecut_crc60(raw[1:61]))
        return decode_rx_report(raw)

    api._usb.poll = hold_after_run_assertion
    with pytest.raises(EcutError):
        api.spindle_on_cw(6000)
    assert pwm_values(api)[-1] == 0
    assert api._usb.outputs == 0
    assert (api.state, api._initialized) == (State.IDLE, True)     # refused, no fault


def reporting_outputs(api):
    """Let the fake board of the port tests report its output bitmap; returns the current bitmap."""
    board, bits = api._usb, [0]
    command, poll = board.cmd, board.poll

    def cmd(opcode, params=b''):
        if opcode == ecut_protocol.Cmd.SET_OUTPUTS:
            _unused, mask, value = struct.unpack('>III', params[:12])
            bits[0] = (bits[0] & ~mask) | (value & mask)
        return command(opcode, params)

    board.cmd = cmd
    board.poll = lambda: dataclasses.replace(poll(), field_778=bits[0])
    return bits


@pytest.mark.parametrize('how', ['hold_in_dwell', 'input_before_start'])
def test_a_hold_during_a_spindle_command_pauses_the_job_until_resume(how):
    api = pwm_api()
    api.config.spindle.dwell_on_seconds = 0.05
    api.push_config()
    original = api._usb.poll
    paused = []
    if how == 'input_before_start':
        api._input_values['FEED_HOLD'] = True

    def poll():
        if api.state == State.PAUSED:
            paused.append(api._usb.outputs)
            if len(paused) == 100:
                api._input_values['FEED_HOLD'] = False
                api.resume()
        elif how == 'hold_in_dwell' and api._usb.outputs == 1 and not paused:
            api.pause()
        return original()

    api._usb.poll = poll
    api.run_gcode(['M3 S6000', 'G1 X1 F600'])
    assert len(paused) == 100
    if how == 'input_before_start':
        assert not any(paused)      # the spindle does not start while the input holds
    assert (api.state, api._initialized, api._usb.outputs) == (State.IDLE, True, 1)


@pytest.mark.parametrize('byte', [b'\x18', b'!'])
def test_reset_and_hold_act_during_the_dwell_of_a_manual_spindle_command(byte):
    api = make_board_api()
    bits = reporting_outputs(api)
    api.configure_spindle(SpindleControl.PWM, rpm_max=24000.0)
    api.config.spindle.pwm_period_counts = 1000
    api.config.spindle.dwell_on_seconds = 3.0
    api.configure_output('SPINDLE_CW', enabled=True, pin=0)
    port = EcutSenderPort(api=api, timeout=0.2)
    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        port.request_spindle('M3 S1000')
        wait_for(lambda: bits[0] & 1)
        port.reset_input_buffer()
        port.write(byte)
        if byte == b'!':
            port.write(b'?')
            wait_for(lambda: port.in_waiting, timeout=0.5)
            assert port.readline().startswith(b'<Hold')
        else:
            wait_for(lambda: not bits[0] & 1 and port.in_waiting, timeout=0.5)
            assert api.state == State.IDLE
    finally:
        port.close()


def test_a_manual_spindle_start_while_the_machine_moves_is_refused_and_the_motion_goes_on():
    api = make_board_api()
    bits = reporting_outputs(api)
    api.configure_spindle(SpindleControl.PWM, rpm_max=24000.0)
    api.config.spindle.pwm_period_counts = 1000
    api.config.spindle.dwell_on_seconds = 1.0
    api.configure_output('SPINDLE_CW', enabled=True, pin=0)
    port = EcutSenderPort(api=api, timeout=0.2)
    lines = []

    def refused():
        port.refresh_jog()
        lines.extend(port.readlines())
        return any(b'refused while the machine moves' in line for line in lines)

    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        port.start_jog(0, 0, 600)
        wait_for(lambda: api.jogging)
        port.request_spindle('M3 S1000')
        wait_for(refused)
        assert api.jogging and port.is_open and not bits[0] & 1
        port.stop_jog()
        wait_for(lambda: api.state == State.IDLE and not port.jogging)
        port.request_spindle('M3 S1000')
        wait_for(lambda: api._spindle_rpm, timeout=3)     # the spin-up is over
        port.start_jog(0, 0, 600)
        wait_for(lambda: api.jogging)
        lines.clear()
        port.request_spindle('M5')                  # a stop is refused too: the spindle stays on
        wait_for(refused)
        assert api.jogging and bits[0] & 1
        port.stop_jog()
        wait_for(lambda: api.state == State.IDLE and not port.jogging)
    finally:
        port.close()


def test_a_manual_spindle_stop_waits_for_a_hold_and_resume_spins_up_before_the_motion():
    api = make_board_api()
    bits = reporting_outputs(api)
    board = api._usb
    queued, drained, sent, started = [0.0], [time.monotonic()], [], []
    poll, send, command = board.poll, board.send_motion, board.cmd

    def fifo_poll():    # the board runs one record per millisecond
        now = time.monotonic()
        queued[0], drained[0] = max(0.0, queued[0] - (now - drained[0]) * 1000), now
        return dataclasses.replace(poll(), field_790=12000 - int(queued[0]))

    def send_motion(records):
        fifo_poll()
        queued[0] += len(records)
        sent.append(time.monotonic())
        send(records)

    def cmd(opcode, params=b''):
        was_on = bits[0] & 1
        result = command(opcode, params)
        if bits[0] & 1 and not was_on:
            started.append(time.monotonic())
        return result

    board.poll, board.send_motion, board.cmd = fifo_poll, send_motion, cmd
    api.configure_spindle(SpindleControl.PWM, rpm_max=24000.0)
    api.config.spindle.pwm_period_counts = 1000
    api.config.spindle.dwell_on_seconds = 0.5
    api.configure_output('SPINDLE_CW', enabled=True, pin=0)
    port = EcutSenderPort(api=api, timeout=0.2)
    replies = bytearray()

    def said(text):
        replies.extend(port.read(port.in_waiting))
        return text in replies

    def still():
        return sent and time.monotonic() - sent[-1] > 0.3 and not fifo_poll().fifo_free < 12000

    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        port.request_spindle('M3 S1000')
        wait_for(lambda: bits[0] & 1)
        lines = ['G21 G91', 'G4 P0.5', 'G1 X20 F600']
        port.prepare_program(lines)
        for line in lines:
            port.write((line + '\n').encode())
        wait_for(lambda: api.state == State.RUNNING, timeout=5)
        port.request_spindle('M5')                      # the job runs, a move follows the dwell: refused
        wait_for(lambda: said(b'hold the job first'))
        assert bits[0] & 1 and not sent
        wait_for(lambda: sent, timeout=5)
        port.write(b'!')
        wait_for(lambda: api.state == State.PAUSED and still(), timeout=8)
        port.request_spindle('M5')
        wait_for(lambda: not bits[0] & 1)
        port.request_spindle('M3 S1000')                # a start in the hold is permitted
        wait_for(lambda: bits[0] & 1)
        port.request_spindle('M5')
        wait_for(lambda: not bits[0] & 1)
        held_records = len(sent)
        port.write(b'~')                                # the program says M3: on again, then the motion
        wait_for(lambda: len(sent) > held_records, timeout=5)
        assert bits[0] & 1 and sent[held_records] - started[-1] >= 0.5
        wait_for(lambda: api.state == State.IDLE, timeout=8)
        assert bits[0] & 1
    finally:
        port.close()


def test_a_spindle_stop_in_the_held_spin_up_of_a_program_is_accepted_and_resume_spins_up_again():
    api = make_board_api()
    bits = reporting_outputs(api)
    board = api._usb
    sent, started, stopped = [], [], []
    send, command = board.send_motion, board.cmd

    def send_motion(records):
        sent.append(time.monotonic())
        send(records)

    def cmd(opcode, params=b''):
        was_on = bits[0] & 1
        result = command(opcode, params)
        if bits[0] & 1 and not was_on:
            started.append(time.monotonic())
        elif was_on and not bits[0] & 1:
            stopped.append(time.monotonic())
        return result

    board.send_motion, board.cmd = send_motion, cmd
    api.configure_spindle(SpindleControl.PWM, rpm_max=24000.0)
    api.config.spindle.pwm_period_counts = 1000
    api.config.spindle.dwell_on_seconds = 0.5
    api.config.spindle.dwell_off_seconds = 0.15
    api.configure_output('SPINDLE_CW', enabled=True, pin=0)
    port = EcutSenderPort(api=api, timeout=0.2)
    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        lines = ['G21 G91', 'M3 S1000', 'G1 X1 F600']
        port.prepare_program(lines)
        for line in lines:
            port.write((line + '\n').encode())
        wait_for(lambda: bits[0] & 1, timeout=5)
        port.write(b'!')                                # hold during the spin-up
        wait_for(lambda: api.state == State.PAUSED)
        port.request_spindle('M5')
        port.write(b'~')
        wait_for(lambda: stopped, timeout=0.25)
        assert not sent
        wait_for(lambda: sent, timeout=5)
        assert started[1] - stopped[0] >= 0.15
        assert len(started) == 2 and bits[0] & 1 and sent[0] - started[-1] >= 0.5
        wait_for(lambda: api.state == State.IDLE, timeout=8)
    finally:
        port.close()


def test_prepared_tool_change_waits_for_stop_and_keeps_m5():
    """The pause owns the outputs: no output of the board stays on (spindle and coolant)."""
    from appPlugins.Common.ecut.ecut_gcode_engine import EcutGcodeEngine
    api = pwm_api()
    api.config.spindle.dwell_off_seconds = .08
    api.configure_output('FLOOD', enabled=True, pin=3)
    api.push_config()
    engine = EcutGcodeEngine(api)
    job = engine.prepare_program(['M8', 'M3 S12000', 'T2 M6', 'G4 P.01'])
    poll = api._usb.poll
    stopped, prompted = [], []

    def confirm():
        if pwm_values(api) and pwm_values(api)[-1] == 0 and 500 in pwm_values(api) and not api._usb.outputs:
            stopped.append(time.monotonic())
        if api.pending_tool_change == 2 and not prompted:
            prompted.append(time.monotonic())
            engine.confirm_tool_change(2)
        return poll()

    api._usb.poll = confirm
    engine.execute_program(job)
    assert ' M5 M9 ' in engine.execute_line('$G')[0]
    assert prompted[0] - stopped[0] >= .08


def test_realtime_coolant_interlocks_allow_switching_off():
    from appPlugins.Common.ecut.ecut_gcode_engine import EcutGcodeEngine
    api = pwm_api()
    api.configure_output('FLOOD', enabled=True, pin=3)
    api.config.safety.feed_hold_on_door_open = True
    api.push_config()
    engine = EcutGcodeEngine(api)
    engine.realtime(0xa0)
    api._input_values['DOOR'] = True
    engine.realtime(0xa0)
    with pytest.raises(Exception):
        engine.realtime(0xa0)
    assert not api._usb.outputs
    api._input_values['DOOR'] = False
    api.pause()
    with pytest.raises(Exception):
        engine.realtime(0xa0)
    assert not api._usb.outputs


def test_sender_spindle_off_after_upload_mismatch():
    import serial
    from grbl_stream_helpers import make_stream_tool

    api = make_board_api()
    bits = reporting_outputs(api)
    api.configure_spindle(SpindleControl.PWM, rpm_max=24000.0)
    api.config.spindle.pwm_period_counts = 1000
    api.configure_output('SPINDLE_CW', enabled=True, pin=0)
    port = EcutSenderPort(api=api, timeout=0.2)
    tool = make_stream_tool(port)
    tasks = []
    tool.app.worker_task.emit.side_effect = tasks.append
    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        port.write(b'M3 S6000\n')
        assert port.readline().strip() == b'ok'
        assert bits[0] & 1
        port.prepare_program(['G21'])
        port.write(b'G91\n')
        assert port.readline().startswith(b'error:')
        port.readline()
        with pytest.raises(serial.SerialException):
            port.write(b'M5\nG91G0X2\n')
        tool._spindle_on = True
        assert tool.on_spindle_button(False)
        tasks.pop(0)['fcn']()
        assert not bits[0] & 1
        port.write(b'M5\n')
        assert port.readline().strip() == b'ok'
        with pytest.raises(serial.SerialException):
            port.write(b'G91G0X2\n')
    finally:
        port.close()


@pytest.mark.parametrize('path', ['idle', 'stream'])
def test_queued_spindle_approval_expires_before_board_dispatch_and_fresh_retry(path):
    from grbl_stream_helpers import make_stream_tool

    api = make_board_api()
    bits = reporting_outputs(api)
    api.configure_spindle(SpindleControl.PWM, rpm_max=24000.0)
    api.config.spindle.pwm_period_counts = 1000
    api.configure_output('SPINDLE_CW', enabled=True, pin=0)
    port = EcutSenderPort(api=api, timeout=0.2)
    tool = make_stream_tool(port)
    tasks = []
    tool.app.worker_task.emit.side_effect = tasks.append
    # Keep the board queue locked until revocation; status waiting is not the boundary under test.
    tool.grbl._grbl_wait_idle = lambda op: None
    allowed = [True]
    lines = []

    def guard():
        return None if allowed[0] else 'Spindle approval expired'

    class Approval:
        def __call__(self):
            return True

        transaction_guard = staticmethod(guard)

    def refused():
        lines.extend(port.readlines())
        return any(b'Spindle approval expired' in line for line in lines)

    def submit():
        assert tool._send_spindle_command('M3 S1000', True, approval_valid=Approval())
        if path == 'idle':
            tasks.pop(0)['fcn']()

    try:
        port.readline()
        wait_for(lambda: not port._startup_pending and not port._active)
        if path == 'stream':
            assert tool.grbl._grbl_reserve('stream', motion=True) is not None
        with port._condition:  # hold only the in-memory queue until permission has been revoked
            submit()
            allowed[0] = False
        wait_for(lambda: bits[0] & 1 or refused())
        assert not bits[0] & 1 and port.is_open, 'the expired MAIN spindle request reached the board'
        allowed[0] = True
        submit()
        wait_for(lambda: bits[0] & 1)
        port.request_spindle('M5')  # the established local Off does not acquire an approval lease
        wait_for(lambda: not bits[0] & 1)
    finally:
        if tool.grbl._grbl_op is not None:
            tool.grbl._grbl_release(tool.grbl._grbl_op)
        port.close()
