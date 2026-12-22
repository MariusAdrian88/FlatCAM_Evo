"""Program controls and real FlatCAM files, using the simulated USB board."""
import math
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest

from appPlugins.Common.ecut import EcutBoardConfig, EcutError, State, SignalPolarity
from appPlugins.Common.ecut import ecut_controller
from appPlugins.Common.ecut.ecut_controller import compile_program
from test_ecut_controller import make_api
from test_ecut_feed_hold import Clock, StreamBoard
from test_ecut_spindle import pwm_api, pwm_values


def test_m0_restore_policy_roundtrips_and_defaults_on():
    config = EcutBoardConfig()
    assert getattr(config.safety, 'restore_outputs_after_m0', None) is True
    config.safety.restore_outputs_after_m0 = False
    restored = EcutBoardConfig.from_dict(config.to_dict())
    assert restored.safety.restore_outputs_after_m0 is False


def test_g94_retains_feed_per_minute_in_inches():
    api = pwm_api()
    api.run_gcode(['G94 G20 G91', 'G1 X0.001 F1', 'G21'])
    assert api.position_mm[0] == pytest.approx(0.0254, abs=0.00002)
    assert api._feed_mm_min == pytest.approx(25.4)


def test_g4_seconds_waits_without_axis_motion_or_scaling_in_inches():
    api = pwm_api()
    start = time.monotonic()
    api.run_gcode(['G20', 'G4 P0.025'])
    assert time.monotonic() - start >= .025
    assert not any(event[0] == 'motion' for event in api._usb.events)


@pytest.mark.parametrize('line', ['G4', 'P1', 'G93', 'T1.5', 'M6', 'M0 M6', 'G28', 'N10 G0 X1'])
def test_invalid_program_controls_refuse_before_earlier_writes(line):
    api = pwm_api()
    with pytest.raises(EcutError):
        api.run_gcode(['G0 X1', line])
    assert api._usb.events == []


def test_t_selects_without_prompt_or_motion():
    api = pwm_api()
    api.run_gcode(['T2'])
    assert api.selected_tool == 2
    assert api.current_tool is None
    assert api._usb.events == []


def test_m6_requires_matching_confirmation_and_does_not_restart_spindle():
    api = pwm_api()
    pauses = []

    def operator(state):
        if state != State.PAUSED:
            return
        pauses.append((api.pause_reason, api.pending_tool_change, api._usb.outputs,
                       api.position_steps, pwm_values(api)[-1]))
        with pytest.raises(EcutError):
            api.resume()
        with pytest.raises(EcutError):
            api.confirm_tool_change(3)
        assert api.state == State.PAUSED and api.current_tool is None
        api.confirm_tool_change(2)

    api.on_state_change(operator)
    api.run_gcode(['M3 S6000', 'T2 M6', 'G0 X0.001'])
    assert pauses == [('M6', 2, 0, [0]*6, 0)]
    assert api.current_tool == api.selected_tool == 2
    assert api._usb.outputs == 0
    assert api.pause_reason is None and api.pending_tool_change is None


@pytest.mark.parametrize('restore', [True, False])
def test_m0_clears_outputs_and_restore_is_configurable(restore):
    api = pwm_api()
    api.config.safety.restore_outputs_after_m0 = restore
    api.configure_output('FLOOD', pin=2)
    api.push_config()
    api.flood_on()
    observations = []

    def operator(state):
        if state == State.PAUSED:
            observations.append((api.pause_reason, api._usb.outputs, pwm_values(api)[-1]))
            api.resume()

    api.on_state_change(operator)
    api.run_gcode(['M3 S6000', 'M0'])
    assert observations == [('M0', 0, 0)]
    assert api._usb.outputs == (5 if restore else 0)
    assert pwm_values(api)[-1] == (250 if restore else 0)


@pytest.mark.parametrize('operation', ['stop', 'estop', 'reset'])
def test_manual_wait_cancel_does_not_submit_following_motion(operation):
    api = pwm_api()

    def operator(state):
        if state == State.PAUSED:
            getattr(api, operation)()

    api.on_state_change(operator)
    try:
        api.run_gcode(['T1 M6', 'G0 X1'])
        assert operation != 'estop'   # an E-stop must not look like a completed line
    except EcutError:
        assert operation == 'estop'
    assert not any(event[0] == 'motion' for event in api._usb.events)
    assert api.pending_tool_change is None
    assert api._usb.outputs == 0


def test_resume_refuses_a_still_asserted_feed_hold():
    api = pwm_api()
    api._state = State.PAUSED
    api._input_values['FEED_HOLD'] = True
    with pytest.raises(EcutError):
        api.resume()
    assert api.state == State.PAUSED


def test_g4_pause_does_not_consume_dwell_time():
    api = pwm_api()
    original = api._usb.poll
    paused = False

    def pause_during_status():
        nonlocal paused
        frame = original()
        if not paused:
            paused = True
            api.pause()
            time.sleep(.04)
            api.resume()
        return frame

    api._usb.poll = pause_during_status
    start = time.monotonic()
    api.run_gcode(['G4 P0.025'])
    assert time.monotonic() - start >= .065


@pytest.mark.parametrize('operation', ['stop', 'estop'])
def test_g4_stop_aborts_before_following_motion(operation):
    api = pwm_api()
    original = api._usb.poll
    fired = False

    def stop_during_status():
        nonlocal fired
        frame = original()
        if not fired:
            fired = True
            getattr(api, operation)()
        return frame

    api._usb.poll = stop_during_status
    try:
        api.run_gcode(['G4 P1', 'G0 X1'])
    except EcutError:
        assert operation == 'estop'
    assert not any(event[0] == 'motion' for event in api._usb.events)


def test_manual_pause_status_loss_clears_pending_state():
    api = pwm_api()

    def lose_status(state):
        if state == State.PAUSED:
            api._wait_for_rx = lambda timeout: None

    api.on_state_change(lose_status)
    with pytest.raises(EcutError):
        api.run_gcode(['T1 M6', 'G0 X1'])
    assert api.state == State.ERROR
    assert api.pending_tool_change is None and api._usb.outputs == 0


def test_m0_continue_cannot_restart_after_estop():
    api = pwm_api()

    def cancel(state):
        if state == State.PAUSED:
            api.estop()
            api.resume()

    api.on_state_change(cancel)
    with pytest.raises(EcutError, match='ESTOP'):
        api.run_gcode(['M3 S6000', 'M0', 'G0 X1'])
    assert api.state == State.ESTOP
    assert api._usb.outputs == 0 and pwm_values(api)[-1] == 0
    assert not any(event[0] == 'motion' for event in api._usb.events)


def test_stop_from_continue_state_callback_cannot_restore_outputs():
    api = pwm_api()
    paused = False

    def cancel_resume(state):
        nonlocal paused
        if state == State.PAUSED:
            paused = True
            api.resume()
        elif state == State.RUNNING and paused:
            api.stop()

    api.on_state_change(cancel_resume)
    api.run_gcode(['M3 S6000', 'M0', 'G0 X1'])
    assert api._usb.outputs == 0 and pwm_values(api)[-1] == 0
    assert not any(event[0] == 'motion' for event in api._usb.events)


def test_stop_during_continue_status_cannot_restore_spindle():
    api = pwm_api()
    paused = False
    cancelled = False
    original = api._usb.poll

    def cancel_status():
        nonlocal cancelled
        frame = original()
        if paused and not cancelled and api.state == State.RUNNING:
            cancelled = True
            api.stop()
        return frame

    def resume(state):
        nonlocal paused
        if state == State.PAUSED:
            paused = True
            api.resume()

    api._usb.poll = cancel_status
    api.on_state_change(resume)
    try:
        api.run_gcode(['M3 S6000', 'M0', 'G0 X1'])
    except EcutError:
        pass
    assert api._usb.outputs == 0 and pwm_values(api)[-1] == 0


@pytest.mark.parametrize('command', ['M0', 'T1 M6'])
def test_manual_pause_clears_physical_coolant_despite_generic_alias(command):
    api = pwm_api()
    api.configure_output('FLOOD', pin=2)
    api.configure_output('OUTPUT_0', pin=2)
    api.push_config()
    api.set_output('OUTPUT_0', True)

    def confirm(state):
        if state == State.PAUSED:
            assert api._usb.outputs == 0
            if api.pending_tool_change is not None:
                api.confirm_tool_change(api.pending_tool_change)
            else:
                api.resume()

    api.on_state_change(confirm)
    api.run_gcode([command])
    assert api._usb.outputs == (4 if command == 'M0' else 0)


def test_feed_override_ramps_both_ways():
    from appPlugins.Common.ecut.ecut_controller import _HoldableRecords
    from test_ecut_feed_hold import make_path, speeds
    config = EcutBoardConfig()
    for axis in config.axes:
        axis.acceleration_mm_s2 = 200.0
    path = make_path(config, target=(200.0, 100.0))
    total = [sum(r[i] for r in path) for i in range(6)]
    rate = [1.0]
    records = _HoldableRecords(path, config, lambda: False, lambda: rate[0])
    out = list(records.take(len(path) // 4))
    planned = speeds(out, config)[-1]
    limit = 200.0 * math.hypot(2, 1) / 2 * 0.001  # mm/s per record along the path
    noise = 2 / (config.axes[0].steps_per_mm * config.interpolation_factor) * 1000 * 1000

    def ramp(goal, steps):
        start = len(out)
        for _ in range(steps):
            out.extend(records.take(1))
        v = speeds(out[start - 1:], config)
        assert all(abs(b - a) <= limit + noise for a, b in zip(v, v[1:]))
        assert abs(sum(v[-50:]) / 50 - goal) <= 0.05 * planned
        return v

    rate[0] = 0.5
    down = ramp(planned * 0.5, 3000)
    assert down[-1] < down[0]
    rate[0] = 1.0
    up = ramp(planned, 3000)
    assert up[-1] > up[0]
    while not records.done:
        out.extend(records.take(100))
    assert [sum(r[i] for r in out) for i in range(6)] == total

    from appPlugins.Common.ecut.ecut_gcode_engine import EcutGcodeEngine
    engine = EcutGcodeEngine(pwm_api())
    engine._program_running = True
    assert engine.realtime(0x92) == []
    assert '|Ov:90,' in engine.status_report()
    answer = engine.realtime(0x91) + engine.realtime(0x91)
    assert answer == ['[MSG:E-Cut: feed override above 100 % is not available during a program]']
    assert '|Ov:100,' in engine.status_report()

    # a reduced rate does not survive the program: the next one starts at the planned speed
    engine.realtime(0x92)
    assert engine.api.rate_limit == pytest.approx(0.9)
    engine._program_running = False
    engine.execute_program(engine.prepare_program(['G1 X.01 F60']))
    assert engine.api.rate_limit == 1.0


@pytest.mark.parametrize('rate,factor', [(0.1, 10)])
def test_feed_override_scales_the_time_of_a_slow_feed(rate, factor):
    # 0.03 mm at 0.6 mm/min: about half of the planned records move no count at all
    from appPlugins.Common.ecut.ecut_controller import _HoldableRecords
    from test_ecut_feed_hold import make_path
    config = EcutBoardConfig()

    def run(share):
        records = _HoldableRecords(make_path(config, target=(0.03, 0.0), feed=0.6), config, lambda: False, lambda: share)
        out = []
        while not records.done:
            out.extend(records.take(1000))
        return out

    full, slow = run(1.0), run(rate)
    assert [sum(r[i] for r in slow) for i in range(6)] == [sum(r[i] for r in full) for i in range(6)]
    assert len(slow) == pytest.approx(len(full) * factor, rel=.05)


def test_last_move_with_slow_fifo_ends_idle(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(ecut_controller, 'time', clock.module)
    api = ecut_controller.EcutAPI()

    class SlowBoard(StreamBoard):
        def cmd(self, opcode, params=b''):
            super().cmd(opcode, params)
            if self.stream_end is not None:  # with the queue run after it: over the plain 2 s drain wait
                self.busy_until = self.stream_end + 1.8

    board = api._usb = SlowBoard(clock)
    board.is_open = True
    api.push_config()
    states = []
    api.on_state_change(states.append)
    api.run_gcode(['G1 X50 F3000', 'M30'])
    assert api.state == State.IDLE
    assert State.ERROR not in states


def test_unmodified_supplied_file_executes_with_explicit_test_operator(monkeypatch):
    path = Path(__file__).resolve().parents[2] / 'docs/mach3/gcode' / 'cutout.txt'
    if not path.exists():
        pytest.skip('the supplied file is not in the repository')
    lines = path.read_text(encoding='utf-8-sig').splitlines()
    assert compile_program(lines)
    api = pwm_api()
    # The config is static here; re-encoding it for every motion packet is what made this slow.
    api.encode_config = lambda encoded=api.encode_config(): encoded
    clock = [1000.0]

    def advance(seconds):
        clock[0] += seconds
        return clock[0]

    # Fake clock inside the controller only: the file's 1 s dwell and the pacing sleeps cost no real time.
    monkeypatch.setattr(ecut_controller, 'time', SimpleNamespace(monotonic=lambda: advance(1e-4), sleep=advance))
    pauses = []
    api.on_state_change(lambda state: pauses.append(state) if state == State.PAUSED else None)
    api.run_gcode(lines)
    assert not pauses
    assert api.position_mm[:3] == pytest.approx([0, 0, 2])
    assert api._usb.outputs == 0 and pwm_values(api)[-1] == 0


def _later(delay, fn):
    t = threading.Timer(delay, fn)
    t.start()
    return t


def test_pause_blocks_submission_until_resume():
    api = make_api()
    at_resume = []

    def on_motion(n):
        if n == 1:
            api.pause()

            def resume():
                at_resume.append(len(api._usb.motion_packets))
                api.resume()
            _later(0.15, resume)

    api._usb.on_motion = on_motion
    api.run_gcode(["G0 X1", "G0 X2"])
    # the hold sends 1 braking packet along the path, then nothing until resume
    assert at_resume == [2]
    assert len(api._usb.motion_packets) > 1
    assert api._acc.steps[0] == 2 * 100 * 16
    assert api.state == State.IDLE


def test_stop_while_paused_ends_run():
    api = make_api()

    def on_motion(n):
        if n == 1:
            api.pause()
            _later(0.1, api.stop)

    api._usb.on_motion = on_motion
    api.run_gcode(["G0 X1", "G0 X2"])
    assert len(api._usb.motion_packets) == 2  # the packet in flight and its braking tail
    assert api.state == State.IDLE


def test_estop_while_paused_stays_estop():
    api = make_api()

    def on_motion(n):
        if n == 1:
            api.pause()
            _later(0.1, api.estop)

    api._usb.on_motion = on_motion
    with pytest.raises(EcutError):
        api.run_gcode(["G0 X1", "G0 X2"])
    assert api.state == State.ESTOP
    assert len(api._usb.motion_packets) == 2  # the packet in flight and its braking tail
