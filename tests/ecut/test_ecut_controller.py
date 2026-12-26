"""E-Cut controller tests. No hardware: the USB layer is a fake, nothing opens a device."""

import struct
from types import SimpleNamespace

import pytest

from appPlugins.Common.ecut import (
    EcutAPI, EcutBoardConfig, AxisDirection, SignalPolarity,
    SpindleControl, State, EcutError, EcutConfigError, EcutRxFrame,
    encode_motion_record, decode_rx_report, ecut_crc60, Cmd,
)
from appPlugins.Common.ecut import ecut_controller


class FakeUsb:
    def __init__(self):
        self.is_open = False
        self.cmds = []
        self.motion_packets = []
        self.on_motion = None
        self.positions = [0] * 6
        self.pending = None

    @property
    def writes(self):
        return len(self.cmds) + len(self.motion_packets)

    def cmd(self, opcode, params=b''):
        self.cmds.append((opcode, params))

    def send_motion(self, records):
        self.motion_packets.append(list(records))
        for record in records:
            for i, delta in enumerate(struct.unpack_from('>6h', record, 4)):
                self.positions[i] += delta
        self.pending = len(self.motion_packets)

    def poll(self):
        if self.pending is not None:
            pending, self.pending = self.pending, None
            if self.on_motion:
                self.on_motion(pending)
        from test_ecut_verified import report
        return decode_rx_report(report(tuple(self.positions)))

    def open(self):
        self.is_open = True

    def close(self):
        self.is_open = False


def make_api(period=0.001, steps_per_mm=100.0, interpolation=3):
    api = EcutAPI()
    for i in range(6):
        api.configure_axis(i, steps_per_mm=steps_per_mm)
    api.set_interpolation(interpolation)  # 16x
    api.config.motion_period_s = period
    api._usb = FakeUsb()
    api._usb.is_open = True
    api._state = State.IDLE
    # Planner tests exercise alternate scaling entirely against the simulated board.
    # Captured hardware calibration/initialization is covered by test_ecut_verified.
    api._initialized = True
    api.encode_config = lambda: b''
    return api


def sent_deltas(api):
    out = []
    for packet in api._usb.motion_packets:
        for rec in packet:
            out.append(struct.unpack('>6h', rec[4:16]))
    return out


@pytest.mark.parametrize('field, value', [('method', 1)])
def test_enabled_mpg_refuses_a_setting_that_is_not_sent(field, value):
    from appPlugins.Common.ecut.ecut_config import EcutConfigError
    cfg = EcutBoardConfig()
    cfg.mpg.enabled = cfg.unverified.mpg = True
    cfg.mpg.port_select = 5
    ecut_controller.encode_config(cfg)           # port_select is sent
    setattr(cfg.mpg, field, value)
    with pytest.raises(EcutConfigError, match=field):
        ecut_controller.encode_config(cfg)
    cfg.mpg.enabled = False                      # a disabled MPG keeps its values
    ecut_controller.encode_config(cfg)


@pytest.mark.parametrize('value', ['5', 0x100000000])
def test_mpg_port_select_outside_the_wire_range_is_refused(value):
    from appPlugins.Common.ecut.ecut_config import EcutConfigError
    cfg = EcutBoardConfig()
    cfg.mpg.port_select = value
    with pytest.raises(EcutConfigError, match='port_select'):
        cfg.validate()
    cfg.mpg.port_select = 0xFFFFFFFF
    cfg.validate()


def test_mpg_switch_sends_config():
    cfg = EcutBoardConfig()
    cfg.mpg.enabled = True
    cfg.mpg.port_select = 5
    with pytest.raises(EcutError, match='MPG'):
        ecut_controller.encode_config(cfg)
    cfg.unverified.mpg = True
    packets = ecut_controller.encode_config(cfg)
    mpg = next(packets[n:n + 65] for n in range(0, len(packets), 65) if packets[n + 1] == Cmd.MPG_CONFIG)
    assert struct.unpack_from('>I', mpg, 36)[0] == 5   # wire 35..38: the selected counter index


def test_a_configuration_without_the_version_marker_loads_with_axis_a_off():
    old = EcutBoardConfig().to_dict()
    old.pop('config_version', None)               # saved by a version where all six axes were on
    old['axes'][3]['enabled'] = True
    config = EcutBoardConfig.from_dict(old)
    assert not config.axes[3].enabled and config.migrated_a_off
    old['config_version'] = 1
    assert not EcutBoardConfig.from_dict(old).axes[3].enabled


def test_a_configuration_with_the_marker_keeps_axis_a_and_a_saved_one_keeps_the_marker():
    config = EcutBoardConfig()
    assert [a.enabled for a in config.axes] == [True, True, True, False, True, True]
    config.axes[3].enabled = True
    saved = config.to_dict()
    assert saved['config_version'] >= 2
    loaded = EcutBoardConfig.from_dict(saved)
    assert loaded.axes[3].enabled and not loaded.migrated_a_off
    assert loaded.to_dict()['config_version'] == saved['config_version']
    assert not EcutBoardConfig.from_dict({}).migrated_a_off      # nothing was on: nothing changed


def test_config_persistence(tmp_path):
    config = EcutBoardConfig()
    config.axes[0].steps_per_mm = 200.0
    config.axes[0].direction = AxisDirection.FORWARD
    config.inputs['PROBE'].enabled = True
    config.inputs['PROBE'].pin = 5
    config.inputs['X_LIMIT_PLUS'].polarity = SignalPolarity.ACTIVE_LOW
    config.spindle.control = SpindleControl.PWM
    config.motion_period_s = 0.004

    config2 = EcutBoardConfig.from_dict(config.to_dict())
    assert config2.axes[0].steps_per_mm == 200.0
    assert config2.inputs['PROBE'].pin == 5
    assert config2.spindle.control == SpindleControl.PWM
    assert config2.motion_period_s == 0.004
    assert EcutBoardConfig().motion_period_s == 0.001
    assert EcutBoardConfig.from_dict({}).motion_period_s == 0.001

    api = EcutAPI()
    api.configure_axis(0, steps_per_mm=200.0, direction=AxisDirection.REVERSE)
    api.config.soft_limit_tolerance_mm = 0.02
    api.config.output_labels[0] = 'Vacuum'
    path = tmp_path / 'machine.json'
    api.save_config(path)
    api2 = EcutAPI()
    api2.load_config(path)
    assert api2.config.axes[0].steps_per_mm == 200.0
    assert api2.config.axes[0].direction == AxisDirection.REVERSE
    assert api2.config.soft_limit_tolerance_mm == 0.02
    assert api2.config.output_labels[0] == 'Vacuum'


def test_config_load_refuses_a_quoted_bool_in_the_unverified_section(tmp_path):
    import json
    api = EcutAPI()
    path = tmp_path / 'machine.json'
    api.save_config(path)
    data = json.loads(path.read_text(encoding='utf-8'))
    data['unverified']['probing'] = 'false'
    path.write_text(json.dumps(data), encoding='utf-8')
    loaded = EcutAPI()
    with pytest.raises(ValueError, match='probing'):
        loaded.load_config(path)
    assert not any(loaded.config.unverified.to_dict().values())
    data['unverified']['probing'] = False
    path.write_text(json.dumps(data), encoding='utf-8')
    loaded.load_config(path)
    assert loaded.config.unverified.probing is False


def test_config_save_refuses_an_invalid_profile(tmp_path):
    api = EcutAPI()
    api.config.motion_period_s = 0.005
    path = tmp_path / 'machine.json'
    with pytest.raises(EcutError):
        api.save_config(path)
    assert not path.exists()


# ----------------------------------------------------------------------
# Audit fixes
# ----------------------------------------------------------------------

def test_long_move_is_not_clipped():
    """100 mm at 100 steps/mm x16 = 160000 steps: used to be clamped to 32767 (20.5 mm)."""
    api = make_api()
    api._exec_line("G1 X100 F6000")
    segs = sent_deltas(api)
    assert len(segs) > 1
    assert all(abs(v) <= 32767 for seg in segs for v in seg)
    assert sum(seg[0] for seg in segs) == 160000
    assert api._acc.steps[0] == 160000
    assert api.position_mm[0] == 100.0
    assert len(api._usb.motion_packets) > 1
    assert all(1 <= len(p) <= ecut_controller.MAX_MOTION_RECORDS_PER_PACKET for p in api._usb.motion_packets)


def test_long_jog_step_is_split():
    api = make_api()
    api.jog_step(0, 100.0)
    assert sum(seg[0] for seg in sent_deltas(api)) == 160000
    assert all(abs(seg[0]) <= 32767 for seg in sent_deltas(api))


def test_diagonal_move_keeps_direction():
    api = make_api()
    api.configure_axis(1, steps_per_mm=100.0)
    api._exec_line("G1 X100 Y-50 F6000")
    segs = sent_deltas(api)
    assert sum(s[0] for s in segs) == 160000
    assert sum(s[1] for s in segs) == -80000
    cum_x = cum_y = 0
    for s in segs:
        assert s[0] >= 0 and s[1] <= 0
        cum_x += s[0]
        cum_y += s[1]
        # same fraction on every axis, within one step of rounding
        assert abs(cum_y * 2 - -cum_x) <= 2 or abs(cum_y + cum_x / 2) <= 1


def test_g1_without_feed_refused():
    api = make_api()
    with pytest.raises(EcutError):
        api._exec_line("G1 X10")
    assert api._usb.writes == 0


def test_no_motion_period_refuses_with_zero_writes():
    api = make_api(period=None)
    with pytest.raises(EcutError, match='motion timing is not configured/verified'):
        api._exec_line("G1 X10 F500")
    with pytest.raises(EcutError, match='motion timing is not configured/verified'):
        api._exec_line("G0 X10")
    assert api._usb.writes == 0
    assert api._acc.steps == [0] * 6


def test_failed_stream_write_loses_reference_despite_idle_report():
    api = make_api()
    api._homed_axes.update({0, 1})
    send = api._usb.send_motion

    def fail_second(records):
        if api._usb.motion_packets:
            raise EcutError('motion write failed')
        send(records)

    api._usb.send_motion = fail_second
    with pytest.raises(EcutError, match='motion write failed'):
        api.run_gcode(['G1 X1 F600'])
    assert api.homed_axes == ()


def test_stop_deadline_replaces_long_stream_drain_timeout(monkeypatch):
    from test_ecut_verified import report

    api = make_api()
    api._homed_axes.update({0, 1})
    now = 0.0
    requested = stopped = None
    cmd, poll = api._usb.cmd, api._usb.poll

    def sleep(seconds):
        nonlocal now
        now += seconds

    def command(opcode, params=b''):
        nonlocal requested, stopped
        cmd(opcode, params)
        if opcode == Cmd.END_STREAM:
            requested = now
            api.request_stop()
        elif opcode == Cmd.STOP and requested is not None and stopped is None:
            stopped = now

    def status():
        if requested is not None and stopped is None:
            return decode_rx_report(report(tuple(api._usb.positions), status=0x81))
        return poll()

    monkeypatch.setattr(ecut_controller, 'time', SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    api._usb.cmd = command
    api._usb.poll = status
    api.run_gcode(["G1 X44.5 F600"])  # 4500 records, including the acceleration ramps
    assert stopped - requested == pytest.approx(5.0, abs=0.002)
    assert api.homed_axes == ()
    assert api.state == State.IDLE


def test_estop_mid_program_stops_writes_and_stays_estop():
    api = make_api()
    # the E-stop arrives (e.g. from the UI) after the 2nd motion packet of the first move
    api._usb.on_motion = lambda n: api.estop() if n == 2 else None
    program = ["G1 X100 F600", "G1 X200 F600", "G0 Z5"]
    with pytest.raises(EcutError):
        api.run_gcode(program)
    assert api.state == State.ESTOP
    writes_at_estop = api._usb.writes
    # no motion after the E-stop, from any path
    for call in (lambda: api._exec_line("G1 X5 F100"), lambda: api.jog_step(0, 1.0),
                 lambda: api.run_gcode(["G0 X1"])):
        with pytest.raises(EcutError):
            call()
    assert [c for c in api._usb.cmds if c[0] not in (Cmd.ESTOP, Cmd.SET_OUTPUTS)] == []
    assert api._usb.writes == writes_at_estop
    assert api.state == State.ESTOP
    api.stop()
    assert api.state == State.ESTOP
    api.reset()
    assert api.state == State.IDLE
    api._exec_line("G0 X1")
    assert api._usb.writes > writes_at_estop


def test_connect_does_not_push_config(monkeypatch):
    api = EcutAPI()
    fake = FakeUsb()
    api._usb = fake
    assert api.connect() is True
    assert api.state == State.IDLE
    assert fake.cmds == [] and fake.motion_packets == []


def test_unverified_configuration_refused_before_usb_writes():
    api = EcutAPI()
    api._usb = FakeUsb()
    api._usb.is_open = True
    api.configure_axis(0, steps_per_mm=100.0)
    api.config.axes[0].backlash_compensation_enabled = True
    with pytest.raises(EcutError, match='not yet verified'):
        api.push_config()
    assert api._usb.writes == 0


def test_set_position_rounds_like_target_conversion():
    api = make_api(steps_per_mm=100.0, interpolation=3)  # 1600 steps/mm
    api._usb.is_open = False
    api.set_position(0, 0.0009999)  # 1.5998 steps
    assert api.position_steps[0] == 2
    assert api._acc.to_steps([0.0009999, None, None, None, None, None])[0] == 2


def dwell_api(monkeypatch, state=State.RUNNING):
    """Dwell-ready API on a fake clock: every sleep takes 15 ms, status always arrives."""
    api = make_api()
    api._running = True
    api._state = state
    polls = [0]

    def wait_for_rx(timeout=0.5):
        polls[0] += 1
        assert polls[0] < 1000, 'dwell does not end'
        return object()
    api._wait_for_rx = wait_for_rx
    clock = [0.0]

    def sleep(seconds):
        clock[0] += 0.015
    monkeypatch.setattr(ecut_controller, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    return api, clock


def test_dwell_uses_deadline(monkeypatch):
    api, clock = dwell_api(monkeypatch, State.RUNNING)
    api._dwell(0.1)
    assert 0.100 <= clock[0] <= 0.115


def test_dwell_ends_when_the_stop_is_requested(monkeypatch):
    api, clock = dwell_api(monkeypatch)
    api._stop_requested = True
    api._dwell(5.0)
    assert clock[0] < 0.1


def test_comments_and_blank_lines_are_skipped():
    api = make_api()
    api.run_gcode(["", "   ", "; comment", "(comment)", "G1 X1 (inline) F600 ; tail", "G0 Y1"])
    assert api._acc.steps[:2] == [1600, 1600]


def test_g20_inches_and_g91_incremental():
    api = make_api()
    api.run_gcode(["G20", "G0 X1", "G91", "G0 X1", "G21", "G0 X10", "G90", "G0 X0"])
    assert api._acc.steps[0] == 0
    api2 = make_api()
    api2.run_gcode(["G20", "G0 X1"])
    assert api2.position_mm[0] == pytest.approx(25.4, abs=1e-3)
    api3 = make_api()
    api3.run_gcode(["G0 X5", "G91", "G0 X2", "G0 X-1"])
    assert api3.position_mm[0] == pytest.approx(6.0, abs=1e-3)


@pytest.mark.parametrize('bad, word', [("M3", 'M3')])
def test_unsupported_word_refused_before_anything_is_sent(bad, word):
    api = make_api()
    with pytest.raises(EcutError) as e:
        api.run_gcode(["G0 X1", "G0 X2", bad])
    assert 'line 3' in str(e.value) and word in str(e.value)
    assert api._usb.writes == 0
    assert api._acc.steps == [0] * 6
    assert api.state == State.IDLE


@pytest.mark.parametrize('program, msg', [
    (["X5"], 'motion mode'), (["G0 X1 X2"], 'duplicate'),
    (["G0 G1 X1"], 'conflicting'), (["G20 G21"], 'conflicting'), (["G0 X1 $"], 'cannot parse'),
])
def test_program_validation_errors(program, msg):
    api = make_api()
    with pytest.raises(EcutError, match=msg):
        api.run_gcode(program)
    assert api._usb.writes == 0


def test_m2_stops():
    api = make_api()
    api.run_gcode(["G0 X1", "M2", "G0 X2"])
    assert api._acc.steps[0] == 1600
    assert (Cmd.STOP, b'') in api._usb.cmds



def test_unverified_dro_access_refused_without_writes():
    api = make_api()
    calls = (lambda: api.get_dro(0), lambda: api.set_dro(0, 1.0))
    for call in calls:
        with pytest.raises(EcutError):
            call()
    assert api._usb.writes == 0


def test_read_inputs_still_decodes_confirmed_input_bank():
    api = make_api()
    api.configure_input('PROBE', enabled=True, pin=3, polarity=SignalPolarity.ACTIVE_HIGH)
    frame = EcutRxFrame(0, (0,) * 6, 0, 0, 0b1000, 0, 0, 0, 0, (), 0, True)
    api._usb.poll = lambda: frame
    assert api.read_inputs()['PROBE'] is True



@pytest.mark.parametrize('bad', [10, True])
def test_interpolation_index_validated(bad):
    with pytest.raises(EcutConfigError):
        EcutBoardConfig(interpolation_index=bad)
    with pytest.raises(EcutConfigError):
        EcutBoardConfig.from_dict({'interpolation_index': bad})


def test_interpolation_index_direct_assignment_caught_on_use():
    cfg = EcutBoardConfig()
    cfg.interpolation_index = 99
    with pytest.raises(EcutConfigError):
        cfg.interpolation_factor
    assert EcutBoardConfig.from_dict({'interpolation_index': 9}).interpolation_factor == 1024




def test_old_json_with_removed_fields_still_loads():
    cfg = EcutBoardConfig.from_dict({'cycle_time_ms': 25.0, 'rapid_feedrate_mm_min': 1.0,
                                     'default_feedrate_mm_min': 2.0, 'interpolation_index': 2})
    assert cfg.interpolation_index == 2
    assert 'cycle_time_ms' not in cfg.to_dict()
    assert 'Cycle time' not in cfg.summary()
