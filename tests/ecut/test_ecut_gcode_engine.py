"""Host G-code grammar and machine-coordinate translation using the simulated board."""
import importlib
import json
import math
import re
import struct
import pytest
from appPlugins.Common.ecut.ecut_config import EcutBoardConfig
from appPlugins.Common.grbl.grbl_protocol import grbl_capabilities, parse_grbl_identity
from test_ecut_spindle import pwm_api

def engine_api():
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    api = pwm_api()
    return module.EcutGcodeEngine(api), api


def test_prepared_spindle_manual_rpm_lasts_until_source_speed_and_stop(monkeypatch):
    engine, api = engine_api()
    seen = []
    execute = engine._execute

    def run(lines, coolant, marker):
        if any(line.startswith('M4 ') for line in lines):
            engine.manual_spindle('S11000')    # an edit after normalization, before the next source action
        execute(lines, coolant, marker)
        if any('G1 ' in line for line in lines) and api.position_mm[0] == pytest.approx(.01):
            engine.manual_spindle('S9000')
        seen.append((api._spindle_direction, api._spindle_rpm))

    monkeypatch.setattr(engine, '_execute', run)
    engine.execute_program(engine.prepare_program(['M3 S6000', 'G1 X.01 F60', 'M4', 'G1 X.02', 'S12000', 'M5']))
    assert seen == [('SPINDLE_CW', 6000), ('SPINDLE_CW', 9000), ('SPINDLE_CCW', 11000),
                    ('SPINDLE_CCW', 11000), ('SPINDLE_CCW', 12000), (None, 0)]


def test_modal_units_distance_and_feed_survive_separate_blocks():
    engine, api = engine_api()
    assert engine.execute_line('G20 G91 G1 X.01 F1') == ['ok']
    engine.execute_line('X.01')
    assert api.position_mm[0] == pytest.approx(.508, abs=.005)
    assert ' F1 ' in engine.execute_line('$G')[0]


def test_program_end_ignores_trailing_motion_and_outputs():
    engine, api = engine_api()
    engine.execute_program(engine.prepare_program(['G0 X1', 'M2', 'M3 S6000', 'G0 X2']))
    assert api.position_mm[0] == pytest.approx(1)
    assert not api.read_output('SPINDLE_CW')


def test_virtual_identity_inputs_and_check_probe():
    import time
    from serial import SerialException
    from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
    from appPlugins.Common.ecut.ecut_gcode_engine import GcodeError
    port = create_virtual_port('virtual_ecut')
    try:
        assert port.get_io_state()['inputs'] == 0
        deadline = time.monotonic() + 2
        while port.get_io_state()['busy'] and time.monotonic() < deadline:
            time.sleep(.005)
        with pytest.raises(SerialException, match='disabled axis'):
            port.reference_axes([3])
        assert port.is_open
        # refused operator requests keep the connection
        settings = port.get_motion_settings()
        with pytest.raises(SerialException, match='disabled axis'):
            port.calibration_move(3, 1, 60, settings['revision'])
        port.reset_input_buffer()
        port.start_jog(3, 0, 600)
        replies, deadline = b'', time.monotonic() + 2
        while b'error:3' not in replies and time.monotonic() < deadline:
            replies += port.read(port.in_waiting)
            time.sleep(.005)
        assert b'disabled axis' in replies and port.is_open
        payload = {key: settings[key] for key in ('revision', 'axes', 'motors', 'hardware')}
        payload['hardware']['inputs']['ESTOP'].update(enabled=True, port=1, pin=0)  # reads active
        with pytest.raises(SerialException, match='interlock.*previous settings are active'):
            port.save_motion_settings(payload)
        assert port.is_open
        assert not port.get_motion_settings()['hardware']['inputs']['ESTOP']['enabled']
        port.write(b'G91 G0 X1\n')
        replies, deadline = b'', time.monotonic() + 2
        while not replies.endswith((b'ok\r\n', b'\r\nerror:')) and time.monotonic() < deadline:
            replies += port.read(port.in_waiting)
            time.sleep(.005)
        assert replies.endswith(b'ok\r\n')
        port._api.config.axes[3].enabled = True
        port._api.config.unverified.probing = True
        assert '[AXS:4:XYZA]' in port._engine.execute_line('$I+')
        port._engine.execute_line('$C')
        with pytest.raises(GcodeError):
            port._engine.execute_line('G38.2 Z-1 F10')
    finally:
        port.close()

def test_virtual_estop_input_stops_motion_and_locks_out():
    import time
    from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
    port = create_virtual_port('virtual_ecut')

    def replies_until(marker):
        text, deadline = b'', time.monotonic() + 3
        while marker not in text and time.monotonic() < deadline:
            text += port.read(port.in_waiting)
            time.sleep(.005)
        return text
    try:
        deadline = time.monotonic() + 2
        while port.get_io_state()['busy'] and time.monotonic() < deadline:
            time.sleep(.005)
        port.set_virtual_inputs(0xffff)   # all pins high: the active-low inputs are released
        settings = port.get_motion_settings()
        payload = {key: settings[key] for key in ('revision', 'axes', 'motors', 'hardware')}
        payload['hardware']['inputs']['ESTOP'].update(enabled=True, port=1, pin=0)
        port.save_motion_settings(payload)
        replies_until(b'host adapter')
        port.write(b'G91 G1 X100 F600\n')
        time.sleep(.3)
        port.set_virtual_inputs(0xfffe)   # the E-stop pin goes low
        assert b'ALARM:10' in replies_until(b'ALARM')
        port.write(b'?')
        status = replies_until(b'>')
        assert status.startswith(b'<Alarm|')
        assert 0 < float(re.search(rb'MPos:([-\d.]+)', status)[1]) < 100   # stopped on the way
        port.write(b'G91 G0 X1\n')
        assert b'error:9' in replies_until(b'error')
        assert port.is_open
    finally:
        port.close()


def test_work_offsets_do_not_reset_raw_counts():
    engine, api = engine_api()
    engine.execute_line('G0 X1')
    original = list(api._usb.positions)
    engine.execute_line('G92 X0')
    assert api._usb.positions == original
    engine.execute_line('G0 X.1')
    assert api.position_mm[0] == pytest.approx(1.1, abs=.005)
    engine.execute_line('G53 G0 X0')
    assert api.position_mm[0] == pytest.approx(0)


def test_status_reports_logical_coolant_with_inverted_pin():
    engine, api = engine_api()
    api.configure_output('FLOOD', pin=2, inverted=True)
    api.push_config()
    assert '|A:' not in engine.status_report()
    engine.execute_line('M8')
    assert '|A:F>' in engine.status_report()
    engine.execute_line('M9')
    assert '|A:' not in engine.status_report()


def test_memory_board_refuses_malformed_packets_before_applying_counts():
    from appPlugins.ToolGcodeSender.SenderVirtual import MemoryEcutBoard
    from appPlugins.Common.ecut.ecut_protocol import Cmd, EcutError, encode_motion_record, MAX_TX_PARAMS_SIZE
    board = MemoryEcutBoard()
    board.open()
    with pytest.raises(EcutError):
        board.cmd(Cmd.MODE, bytes(MAX_TX_PARAMS_SIZE))
    assert not board.configured
    with pytest.raises(EcutError):
        board.cmd(Cmd.SET_POSITION, bytes(28))
    board.cmd(Cmd.MODE, (bytes(32) + b'\x00\x04').ljust(MAX_TX_PARAMS_SIZE, b'\0'))
    record = encode_motion_record(1, (10, 0, 0, 0, 0, 0))
    for bad in ([record, bytes(16)], [record, record[:-1]], [record] * 5):
        with pytest.raises(EcutError):
            board.send_motion(bad)
        assert board.positions == [0] * 6

def test_memory_board_capture37_fifo_then_endpoint_then_idle():
    from pathlib import Path
    from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
    from appPlugins.Common.ecut.ecut_protocol import Cmd, encode_motion_record, MAX_TX_PARAMS_SIZE

    now = 0.0
    port = create_virtual_port('virtual_ecut', clock=lambda: now)
    board = port._api._usb
    packet = [encode_motion_record(1, (1, 0, 0, 0, 0, 0))] * 4
    for _ in range(100):
        board.send_motion(packet)
    board.cmd(Cmd.END_STREAM)
    submitted = board.poll()
    assert submitted.axis_positions[0] == 0 and submitted.fifo_free < 12000
    assert board.poll() == submitted  # status reads don't clock motion

    frames = []
    for tick in range(1, 1001):
        now = tick / 1000
        frames.append(board.poll())
        if not frames[-1].motion_busy:
            break
    port.close()
    start, before, empty, after, tail = json.loads(
        Path(__file__).with_name('capture37_samples.json').read_text())['samples']
    # Align on moving X, not connect time: the physical test submitted bursts.
    # Compare elapsed time to cross X=318 against its neighboring USB reports.
    def crossing(x):
        return next(i for i, f in enumerate(frames) if f.axis_positions[0] >= x)

    interval = (crossing(empty[2]) - crossing(start[2])) / 1000
    assert before[1] - start[1] <= interval <= after[1] - start[1]
    first_empty = next(f for f in frames if f.fifo_free == empty[3])
    assert before[2] < first_empty.axis_positions[0] <= empty[2]
    for _, _, x, free, status in (empty, after, tail):
        frame = frames[crossing(x)]
        assert (frame.fifo_free, frame.status) == (free, status)
    # Capture 44 X cruise: first endpoint frame 3925 precedes idle frame 3929.
    assert any(f.axis_positions[0] == 400 and f.motion_busy for f in frames)
    assert (frames[-1].axis_positions, frames[-1].status, frames[-1].outputs) == ((400, 0, 0, 0, 0, 0), 1, 0)


def test_memory_board_stop_discards_backlog_but_preserves_counts_and_output_echo():
    import struct
    from appPlugins.ToolGcodeSender.SenderVirtual import MemoryEcutBoard
    from appPlugins.Common.ecut.ecut_protocol import Cmd, EcutError, encode_motion_record, MAX_TX_PARAMS_SIZE

    now = 0.0
    board = MemoryEcutBoard(clock=lambda: now)
    board.open()
    board.cmd(Cmd.MODE, (bytes(32) + b'\x00\x04').ljust(MAX_TX_PARAMS_SIZE, b'\0'))
    board.cmd(Cmd.SET_OUTPUTS, struct.pack('>III', 0, 0xffff, 4))
    packet = [encode_motion_record(5501, (16, 0, 0, 0, 0, 0))] * 4
    for _ in range(187):
        board.send_motion(packet)
    with pytest.raises(EcutError):
        board.send_motion(packet)  # two records fit, not four: reject atomically
    assert board.poll().fifo_free == 32
    now += .1
    board.cmd(Cmd.STOP)
    stopped = board.poll()
    assert 0 < stopped.axis_positions[0] < 748 * 16
    assert (stopped.outputs, stopped.status, stopped.fifo_free) == (4, 1, 12000)
    now += 1
    assert board.poll() == stopped
    board.cmd(Cmd.SET_OUTPUTS, struct.pack('>III', 0, 4, 0))
    board.send_motion(packet)  # capture 06: four +16 records complete without E5
    now += 1
    frame = board.poll()
    assert frame.axis_positions[0] == stopped.axis_positions[0] + 64
    assert (frame.status, frame.outputs, frame.aux_u32) == (1, 0, 5501)


def test_memory_sender_drains_hold_and_resumes_to_idle_position():
    from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
    from test_ecut_sender_port import wait_for

    port = create_virtual_port('virtual_ecut')
    try:
        wait_for(lambda: not port.get_io_state()['busy'], 3)
        port.readline()  # startup banner
        port.write(b'G1 X1.5 F60\n')
        def report():
            port.write(b'?')
            return port.readline()

        wait_for(lambda: report().startswith(b'<Run|'), 3)
        port.write(b'!')
        wait_for(lambda: report().startswith(b'<Hold:0|'), 3)
        assert not port.get_queue_state()['idle']
        port.write(b'~')
        wait_for(lambda: report().startswith(b'<Idle|MPos:1.500,0.000,0.000'), 15)
    finally:
        port.close()

INVALID_COMPLETE_BLOCKS = [
    'M3 S6000 G1 X1', 'M3 S6000 G2 X1 R.1 F100',
    'M3 S6000 G0 X1 X2', 'M3 S6000 G0 G1 X1 F100',
    'M3 S6000 G38.2 Z-1 F10', 'G0 X1 P4',
    'M3 S6000 G0 X1 Q4', 'M3 S6000 G90.1',
    'G2 X.1 Y0 R.05 P0 F60', 'G2 X.1 Y0 R.05 P1.5 F60', 'G2 X.1 Y0 R.05 P-1 F60', 'G2 I.05 P1000000000 F60',
    'G1 X1 P2 F60',
]


def test_invalid_complete_block_has_no_effects(subtests):
    for line in INVALID_COMPLETE_BLOCKS:
        with subtests.test(line=line):
            engine, api = engine_api()
            with pytest.raises(Exception):
                engine.execute_line(line)
            assert api._usb.events == []
            assert api.position_mm[0] == 0

def test_wcs_g10_tlo_and_stored_position():
    engine, api = engine_api()
    engine.execute_line('G10 L2 P2 X1 Z2')
    engine.execute_line('G55 G0 X0')
    assert api.position_mm[0] == pytest.approx(1, abs=.005)
    engine.execute_line('G28.1')
    engine.execute_line('G43.1 Z.5')
    engine.execute_line('G0 Z0')
    assert api.position_mm[2] == pytest.approx(2.5, abs=.005)
    engine.execute_line('G49')
    engine.execute_line('G28')
    assert api.position_mm[:3] == pytest.approx([1, 0, 0], abs=.005)

def test_check_mode_has_no_usb_effects_and_restores_live_parser():
    engine, api = engine_api()
    engine.execute_line('$C')
    engine.execute_line('G91 G1 X1 F100 M3 S6000')
    engine.execute_line('X1')
    engine.execute_line('G10 L2 P1 X4')
    assert api._usb.events == []
    engine.execute_line('$C')
    engine.execute_line('G0 X.1')
    assert api.position_mm[0] == pytest.approx(.1, abs=.005)

def test_jog_does_not_change_program_modes():
    engine, api = engine_api()
    engine.execute_line('G20 G91')
    engine.execute_line('$J=G21 G90 X.1 F60')
    engine.execute_line('G0 X.01')
    assert api.position_mm[0] == pytest.approx(.354, abs=.005)

def test_status_uses_measured_counts_not_commanded_accumulator():
    engine, api = engine_api()
    api._acc.steps[0] = 999999
    assert '|MPos:0.000,0.000,0.000|' in engine.status_report()

@pytest.mark.parametrize('line', ['$H', '$SLP', '$32=1', '$100=80.5'])
def test_unverified_effects_are_refused_without_usb(line):
    engine, api = engine_api()
    with pytest.raises(Exception):
        engine.execute_line(line)
    assert api._usb.events == []

def test_inverse_time_requires_each_feed():
    engine, api = engine_api()
    engine.execute_line('G93 G1 X.1 F600')
    with pytest.raises(Exception):
        engine.execute_line('X.2')
    assert api.position_mm[0] == pytest.approx(.1, abs=.005)

def test_host_settings_and_offsets_persist(tmp_path):
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    api = pwm_api()
    path = tmp_path / 'host.json'
    engine = module.EcutGcodeEngine(api, path)
    engine.execute_line('$12=.001')
    engine.execute_line('G10 L2 P1 X2')
    restored = module.EcutGcodeEngine(api, path)
    assert restored.settings[12] == .001
    assert any('[G54:2.000,' in line for line in restored.execute_line('$#'))

def test_saved_machine_profile_without_unverified_section_loads_defaults(tmp_path):
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    api = pwm_api()
    path = tmp_path / 'host.json'
    module.EcutGcodeEngine(api, path).execute_line('$12=.001')
    data = json.loads(path.read_text())
    assert 'unverified' in data['machine']
    del data['machine']['unverified']
    path.write_text(json.dumps(data))
    restored = module.EcutGcodeEngine(api, path)
    assert restored.settings[12] == .001
    assert api.config.unverified.to_dict() == EcutBoardConfig().unverified.to_dict()


def test_refused_native_setting_leaves_host_and_board_equal():
    from appPlugins.Common.ecut.ecut_gcode_engine import GcodeError
    from appPlugins.Common.ecut.ecut_protocol import Cmd, EcutError
    engine, api = engine_api()
    board, real_cmd, refuse = api._usb, api._usb.cmd, [True]

    def cmd(opcode, params=b''):
        if opcode == Cmd.AXIS_CONFIG and refuse:
            refuse.clear()
            raise EcutError('board refused')
        return real_cmd(opcode, params)
    board.cmd = cmd
    api._backlash_offset[0] = 7   # the board counts include this lash
    with pytest.raises(GcodeError, match='previous settings are active again') as caught:
        engine.execute_line('$100=120')
    assert caught.value.code == 3
    assert api.config.axes[0].steps_per_mm == 800 and engine.settings[100] == 800
    assert api._backlash_offset[0] == 7   # the refused push must not forget the lash of the kept counts
    axis_packets = [params for opcode, params in board.commands if opcode == Cmd.AXIS_CONFIG]
    assert struct.unpack_from('>6i', axis_packets[-1], 4)[0] == 800   # the board holds the old scale again


def test_motion_limits_above_the_wire_fields_are_not_refused():
    engine, api = engine_api()   # 800 steps/mm x 64: 640 mm/s fill a 16-bit record, 1.28e6 mm/s2 fill the packet
    engine.execute_line('$110=%d' % (700 * 60))
    engine.execute_line('$120=2000000')
    assert api.config.axes[0].max_velocity_mm_s == 700 and api.config.axes[0].acceleration_mm_s2 == 2000000
    engine.execute_line('G0 X20')   # the planner stretches the records (more than one per ms) instead of refusing
    assert api._usb.positions[0] == 20 * 51200


def test_native_setting_updates_accumulator_scale():
    engine, api = engine_api()
    engine.execute_line('$100=120')
    engine.execute_line('G0 X1')
    assert api._usb.positions[0] == round(120 * api.config.interpolation_factor)
    assert api.position_mm[0] == pytest.approx(1, abs=.005)

def test_native_settings_persist_before_reconnect(tmp_path):
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    path = tmp_path / 'native.json'
    engine = module.EcutGcodeEngine(pwm_api(), path)
    engine.execute_line('$100=120')
    api = pwm_api()
    restored = module.EcutGcodeEngine(api, path)
    assert api.config.axes[0].steps_per_mm == 120
    assert restored.settings[100] == 120

def test_disabled_stationary_axis_does_not_prevent_enabled_axis_move():
    engine, api = engine_api()
    api.config.axes[2].enabled = False
    api.push_config()
    engine.execute_line('G0 X.1')
    assert api.position_mm[0] == pytest.approx(.1, abs=.005)

def test_check_mode_native_and_host_configuration_is_read_only():
    engine, api = engine_api()
    engine.execute_line('$C')
    for line in ('$100=120', '$12=.1', '$N0=G0X1', '$RST=*'):
        with pytest.raises(Exception):
            engine.execute_line(line)
    assert api._usb.events == []


def test_disabled_axis_request_is_refused_before_spindle_or_coolant():
    engine, api = engine_api()
    api.config.axes[2].enabled = False
    api.push_config()
    api._usb.events.clear()
    with pytest.raises(Exception):
        engine.execute_line('M3 S6000 G0 Z1')
    assert api._usb.events == []


def test_rounded_target_outside_limit_refused_before_flood():
    engine, api = engine_api()
    api.configure_output('FLOOD', pin=2)
    axis = api.config.axes[0]
    axis.steps_per_mm = 51200 / api.config.interpolation_factor
    axis.soft_limits_enabled, axis.soft_limit_positive_mm = True, 1.003
    api.config.soft_limit_tolerance_mm = 0
    api.push_config()
    api._usb.events.clear()
    line = 'M8 G1 X1.003 F100'
    with pytest.raises(Exception):
        engine.prepare_program([line])
    with pytest.raises(Exception):
        engine.execute_line(line)
    assert not api.read_output('FLOOD')
    assert api._usb.events == []


REJECTED_BLOCKS = [
    'G2 X.1 Y.1 I0 J0 F60', 'G18 G2 X.1 I.1 J.2 F60',
    'G1 X.1 F0', 'G10 L2 P7 X1', 'G10 L3 P1 X1',
    'G43.1 X1', 'G80 X1', 'G49 G0 X1', 'G93 G1 X1',
    'G43.1 G28 Z1', 'G43.1 G30 Z1', 'G43.1 G92 Z1', 'G43.1 G10 L20 P1 Z1', 'G43.1 G53 Z1',
    'N10000001', 'T256', 'T1.5', 'G0 X1 S-1', 'M6',
]


def test_rejected_blocks_leave_parser_and_usb_unchanged(subtests):
    for line in REJECTED_BLOCKS:
        with subtests.test(line=line):
            engine, api = engine_api()
            modal = engine.execute_line('$G')
            with pytest.raises(Exception):
                engine.execute_line(line)
            assert api._usb.events == []
            assert engine.execute_line('$G') == modal

def test_program_end_resets_only_gcode_specified_modal_groups():
    engine, api = engine_api()
    engine.execute_line('G92 X1')
    engine.execute_line('G43.1 Z.5')
    engine.execute_line('G20 G91 F2 S6000 T2')
    engine.execute_line('M30')
    modal = engine.execute_line('$G')[0]
    assert 'G1 G54 G17 G20 G90 G94' in modal
    assert 'T2 F2 S6000' in modal
    assert '[G92:-1.000,0.000,0.000]' in engine.execute_line('$#')
    assert '[TLO:0.500]' in engine.execute_line('$#')

def test_dwell_is_seconds_and_does_not_change_modal_motion():
    engine, api = engine_api()
    engine.execute_line('G91 G0 X.01')
    engine.execute_line('G4 P0')
    engine.execute_line('X.01')
    assert api.position_mm[0] == pytest.approx(.02, abs=.005)

def test_helical_radius_arc_and_offset_arc_end_at_requested_target():
    engine, api = engine_api()
    engine.execute_line('G3 X.1 Y.1 Z.05 R.1 F60')
    assert api.position_mm[:3] == pytest.approx([.1, .1, .05], abs=.005)
    engine.execute_line('G2 X.2 Y0 I0 J-.1 F60')
    assert api.position_mm[:3] == pytest.approx([.2, 0, .05], abs=.005)

def test_g10_l20_sets_work_coordinate_at_current_machine_position():
    engine, api = engine_api()
    engine.execute_line('G0 X1')
    engine.execute_line('G10 L20 P1 X.2')
    engine.execute_line('G0 X.3')
    assert api.position_mm[0] == pytest.approx(1.1, abs=.005)


def test_arc_through_disabled_axis_is_refused_before_any_motion():
    engine, api = engine_api()
    api.config.axes[2].enabled = False
    api.push_config()
    api._usb.events.clear()
    with pytest.raises(Exception):
        engine.execute_line('G18 G2 I.05 F60')
    assert api._usb.events == []


@pytest.mark.parametrize('code,expected', [(0x95, 100), (0x97, 25)])
def test_rapid_override_reports_and_applies_to_following_move(code, expected):
    engine, api = engine_api()
    engine.realtime(code)
    assert f',%d,100>' % expected in engine.status_report()
    lines = []
    original = api.run_gcode
    api.run_gcode = lambda block: (lines.extend(block), original(block))[-1]
    engine.execute_line('G0 X.1')
    if expected != 100:
        assert any('G1 ' in line and ' F' in line for line in lines)
    assert api.position_mm[0] == pytest.approx(.1, abs=.005)

def test_spindle_override_changes_dac_but_keeps_programmed_speed():
    engine, api = engine_api()
    engine.execute_line('M3 S6000')
    engine.realtime(0x9A)
    assert api._spindle_rpm == pytest.approx(6600)
    assert 'S6000]' in engine.execute_line('$G')[0]
    assert ',100,110|A:S>' in engine.status_report()
    engine.execute_line('S12000')
    assert api._spindle_rpm == pytest.approx(13200)

def test_override_and_coolant_cannot_energize_at_manual_confirmation():
    engine, api = engine_api()
    api._pause_reason, api._pending_tool_change = 'M6', 2
    for code in (0x9A, 0xA0, 0xA1):
        with pytest.raises(Exception):
            engine.realtime(code)
    assert api._usb.events == []

def test_coolant_realtime_toggle_uses_configured_output():
    engine, api = engine_api()
    api.config.outputs['FLOOD'].enabled = True
    api.config.outputs['FLOOD'].pin = 2
    api.push_config()
    engine.realtime(0xA0)
    assert api.read_output('FLOOD')
    engine.realtime(0xA0)
    assert not api.read_output('FLOOD')
    with pytest.raises(Exception):
        engine.realtime(0xA1)

def test_startup_blocks_execute_and_retain_modal_state():
    engine, api = engine_api()
    engine.execute_line('$N0=G21G91G0X.01')
    engine.execute_line('$N1=G0X.01')
    assert engine.run_startup() == ['>G21G91G0X.01:ok', '>G0X.01:ok']
    assert api.position_mm[0] == pytest.approx(.02, abs=.005)
    assert 'G91' in engine.execute_line('$G')[0]

@pytest.mark.parametrize('line', ['$N0=M0'])
def test_startup_cannot_wait_for_unavailable_operator_confirmation(line):
    engine, api = engine_api()
    with pytest.raises(Exception):
        engine.execute_line(line)
    assert api._usb.events == []



def test_reset_discards_virtual_check_coordinate_updates():
    engine, api = engine_api()
    engine.execute_line('G10 L2 P1 X2')
    engine.execute_line('$C')
    engine.execute_line('G10 L2 P1 X4')
    engine.reset()
    assert '[G54:2.000,0.000,0.000]' in engine.execute_line('$#')
    assert not engine.check_mode

def test_native_reinitialization_reports_outputs_stopped():
    engine, api = engine_api()
    engine.execute_line('M3 S6000')
    engine.execute_line('$100=120')
    assert 'M5 M9' in engine.execute_line('$G')[0]
    assert api._spindle_direction is None

def test_invalid_config_and_spindle_raise_parser_error_before_usb():
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    engine, api = engine_api()
    for line in ('$30=-1', '$31=25000', 'M3 S6000 G2 X1 R.1 F100'):
        with pytest.raises(module.GcodeError):
            engine.execute_line(line)
    assert api._usb.events == []


@pytest.mark.parametrize('data', [
    {'settings': [], 'wcs': [], 'stored': [], 'startup': []},
    {'settings': {'10': 1, '12': .002, '13': 0, '32': 0}, 'wcs': [[0,0,0]]*6,
     'stored': [[0,0,0]]*2, 'startup': ['', ''], 'native': []},
    {'settings': {'10': 1, '12': .002, '13': 0, '32': 0}, 'wcs': [[0,0,0]]*6,
     'stored': [[0,0,0]]*2, 'startup': ['M0', '']},
])
def test_corrupt_host_settings_fail_as_clear_parser_error(tmp_path, data):
    import json
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    path = tmp_path / 'corrupt.json'
    path.write_text(json.dumps(data))
    api = pwm_api()
    with pytest.raises(module.GcodeError):
        module.EcutGcodeEngine(api, path)
    assert api._usb.events == []


@pytest.mark.parametrize('selector', ['$', '*'])
def test_restore_refuses_to_silently_keep_native_overrides(selector):
    engine, api = engine_api()
    engine.execute_line('$100=120')
    api._usb.events.clear()
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    with pytest.raises(module.GcodeError):
        engine.execute_line('$RST=' + selector)
    assert engine.settings[100] == 120
    assert api._usb.events == []


def test_spindle_override_during_block_uses_that_blocks_programmed_speed():
    engine, api = engine_api()
    original = api._usb.send_motion
    applied = []
    def send(records):
        original(records)
        if not applied:
            applied.append(True)
            engine.realtime(0x9A)
    api._usb.send_motion = send
    engine.execute_line('M3 S6000 G1 X.01 F60')
    assert api._spindle_rpm == pytest.approx(6600)


def test_prepare_program_is_pure_and_batches_adjacent_linear_moves(tmp_path):
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    api = pwm_api()
    path = tmp_path / 'not-created.json'
    engine = module.EcutGcodeEngine(api, path)
    before = engine.execute_line('$G')
    calls = []
    original = api.run_gcode
    api.run_gcode = lambda lines: (calls.append(list(lines)), original(lines))[-1]
    job = engine.prepare_program(['G21 G90', 'G1 X.01 F60', 'X.02', 'X.03'])
    assert api._usb.events == []
    assert engine.execute_line('$G') == before
    assert not path.exists()
    assert engine.execute_program(job) is None
    assert len(calls) == 1
    assert api.position_mm[0] == pytest.approx(.03, abs=.005)

def test_prepare_program_advances_virtual_incremental_coordinates():
    engine, api = engine_api()
    job = engine.prepare_program(['G91 G1 X.01 F60', 'X.01', 'X.01'])
    engine.execute_program(job)
    assert api.position_mm[0] == pytest.approx(.03, abs=.005)
    assert 'G91' in engine.execute_line('$G')[0]

@pytest.mark.parametrize('lines', [
    ['M3 S6000', 'G2 X1 R.1 F100'],
    ['G0 X.1', '$H'], ['G0 X.1', 'G1X1?F100'],
    ['G0 X.1', 'G0X1é'],
])
def test_whole_program_rejection_has_no_effects_and_source_index(lines):
    engine, api = engine_api()
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    with pytest.raises(module.GcodeError) as caught:
        engine.prepare_program(lines)
    assert caught.value.source_index == 1
    assert api._usb.events == []
    assert api.position_mm[0] == 0

def test_prepared_job_refuses_changed_machine_or_parser():
    engine, api = engine_api()
    job = engine.prepare_program(['G0 X.1'])
    engine.execute_line('G91')
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    with pytest.raises(module.GcodeError):
        engine.execute_program(job)
    assert api._usb.events == []

def test_prepared_job_has_coordinate_barriers_and_retains_only_reached_changes():
    engine, api = engine_api()
    job = engine.prepare_program(['G0 X.01', 'G10 L2 P1 X1', 'G0 X0',
                                  'G10 L2 P1 X2', 'G0 X0'])
    original = api.run_gcode
    calls = []
    def run(lines):
        calls.append(list(lines))
        if len(calls) == 2:
            raise RuntimeError('injected batch failure')
        original(lines)
    api.run_gcode = run
    with pytest.raises(RuntimeError):
        engine.execute_program(job)
    assert '[G54:1.000,0.000,0.000]' in engine.execute_line('$#')

def test_prepared_job_refuses_realtime_overrides_but_allows_status():
    engine, api = engine_api()
    original = api._usb.send_motion
    seen = []
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    def send(records):
        original(records)
        if not seen:
            seen.append(engine.realtime(ord('?')))
            for code in (0x96, 0x9A, 0xA0):
                with pytest.raises(module.GcodeError):
                    engine.realtime(code)
    api._usb.send_motion = send
    engine.execute_program(engine.prepare_program(['G1 X.01 F60', 'X.02']))
    assert seen

def test_prepared_job_reset_invalidates_job_before_writes():
    engine, api = engine_api()
    job = engine.prepare_program(['G0 X.1'])
    engine.reset()
    api._usb.events.clear()
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    with pytest.raises(module.GcodeError):
        engine.execute_program(job)
    assert api._usb.events == []


@pytest.mark.parametrize('boundary', ['validated', 'wait', 'flood', 'mist_off', 'planning', 'prepared', 'save'])
def test_stop_before_motion_cancels_remaining_block(boundary):
    engine, api = engine_api()
    api.configure_output('FLOOD', pin=2)
    api.configure_output('MIST', pin=3)
    api.push_config()
    modal = engine.execute_line('$G')
    line = ('M9' if boundary == 'mist_off' else 'M8') + ' M3 S6000 G1 X.1 F100'
    job = engine.prepare_program([line]) if boundary in ('prepared', 'save') else None
    wait, write = api.wait_for_hold_release, api.set_output
    writes = []

    def release(on):
        wait(on)
        if boundary == 'wait':
            engine.realtime(0x85)

    def stop_planning():
        api._planning_checkpoint = None
        engine.realtime(0x85)

    def output(name, on):
        write(name, on)
        writes.append(name)
        if boundary == 'planning':
            api._planning_checkpoint = stop_planning
        elif boundary in ('flood', 'mist_off', 'prepared'):
            engine.realtime(0x85)

    if boundary in ('validated', 'save'):
        method = '_validated_plan' if boundary == 'validated' else '_save'
        original = getattr(engine, method)

        def interrupt_once(*args):
            setattr(engine, method, original)
            result = original(*args)
            engine.realtime(0x85)
            return result

        setattr(engine, method, interrupt_once)

    api.wait_for_hold_release, api.set_output = release, output
    with pytest.raises(Exception):
        if job is not None:
            engine.execute_program(job)
        else:
            engine.execute_line(line)
    if boundary in ('validated', 'wait', 'save'):
        assert not writes
    else:
        assert writes == ['MIST' if boundary == 'mist_off' else 'FLOOD']
    assert ('motion',) not in api._usb.events and not api.spindle_spinning
    assert api.state.name == 'IDLE' and not api.stop_pending
    assert not api.read_output('FLOOD') and not api.read_output('MIST')
    assert engine.execute_line('$G') == modal


def test_realtime_stop_requires_explicit_spindle_restart():
    engine, api = engine_api()
    engine.execute_line('M3 S6000')
    engine.realtime(0x85)
    engine.execute_line('S7000')
    engine.execute_line('G1 X.1 F100')
    assert ' M5 ' in engine.execute_line('$G')[0]
    assert not api.spindle_spinning


def test_prepared_program_stop_does_not_continue_later_batches():
    engine, api = engine_api()
    engine.execute_line('M3 S6000')
    job = engine.prepare_program(['G1 X.01 F60', 'G10 L2 P1 X2', 'G0 X0'])
    original = api._usb.send_motion
    stopped = []
    def send(records):
        original(records)
        if not stopped:
            stopped.append(True)
            engine.realtime(0x85)
    api._usb.send_motion = send
    with pytest.raises(Exception):
        engine.execute_program(job)
    assert ' M5 ' in engine.execute_line('$G')[0]
    assert not api.spindle_spinning
    assert '[G54:0.000,0.000,0.000]' in engine.execute_line('$#')

@pytest.mark.parametrize('tool', [None, 2])
def test_prepared_program_manual_pause_and_tool_change(tool):
    import threading
    import time
    engine, api = engine_api()
    job = engine.prepare_program(['G1 X.01 F60', 'M0' if tool is None else 'T2M6', 'X.02'])
    errors = []
    def run():
        try:
            engine.execute_program(job)
        except Exception as error:
            errors.append(error)
    worker = threading.Thread(target=run)
    worker.start()
    try:
        # the controller sets the reason first and the PAUSED state after it: wait for both
        deadline = time.monotonic() + 2
        while (api.pause_reason is None or api.state.name != 'PAUSED') and time.monotonic() < deadline:
            time.sleep(.001)
        assert api.pause_reason == ('M0' if tool is None else 'M6')
        if tool is None:
            engine.realtime(ord('~'))
        else:
            engine.confirm_tool_change(tool)
        worker.join(2)
        assert not worker.is_alive()
        assert not errors
        assert api.position_mm[0] == pytest.approx(.02, abs=.005)
    finally:
        if worker.is_alive():
            api.stop()
            worker.join(2)

def test_junction_setting_is_host_only_and_persists(tmp_path):
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    api = pwm_api()
    path = tmp_path / 'junction.json'
    engine = module.EcutGcodeEngine(api, path)
    engine.execute_line('$11=.025')
    assert engine.settings[11] == .025
    assert api.config.junction_deviation_mm == .025
    assert api._usb.events == []
    engine.execute_line('G1 X.01 F60')
    restored = module.EcutGcodeEngine(pwm_api(), path)
    assert restored.settings[11] == .025

    data = json.loads(path.read_text(encoding='utf-8'))
    del data['native']['11']
    path.write_text(json.dumps(data), encoding='utf-8')
    restored = module.EcutGcodeEngine(pwm_api(), path)
    assert restored.settings[11] == .025

def test_negative_junction_setting_is_refused_before_effects():
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    engine, api = engine_api()
    with pytest.raises(module.GcodeError):
        engine.execute_line('$11=-.1')
    assert api._usb.events == []


def test_prepared_job_is_bound_to_its_engine():
    first, api = engine_api()
    second, _ = engine_api()
    job = first.prepare_program(['G0 X.01'])
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    with pytest.raises(module.GcodeError):
        second.execute_program(job)

def test_prepared_check_program_stays_isolated_from_usb():
    engine, api = engine_api()
    engine.execute_line('$C')
    engine.execute_program(engine.prepare_program(['G91 G1 X1 F60', 'X1',
                                                    'G10 L2 P1 X4']))
    assert api._usb.events == []
    engine.execute_line('$C')
    assert '[G54:0.000,0.000,0.000]' in engine.execute_line('$#')
    engine.execute_line('G0 X.01')
    assert api.position_mm[0] == pytest.approx(.01, abs=.005)


def test_arc_point_checkpoint_propagates_baseexception_without_live_effects():
    engine, api = engine_api()
    before_state = engine._program_state()
    class PlanningStopped(BaseException):
        pass
    calls = []
    def checkpoint():
        calls.append(True)
        if len(calls) == 3:
            raise PlanningStopped()
    api._planning_checkpoint = checkpoint
    with pytest.raises(PlanningStopped):
        engine.prepare_program(['G2 I.5 F60'])
    assert engine._program_state() == before_state
    assert api._usb.events == []



@pytest.mark.parametrize('block', ['T1 M6 G2 I.1 F240', 'T1 M6 I.1', 'G4 P2 G3 X.1 Y.1 J.1 F240',
                                   'T1 M6 G28', 'T1 M6 G30'])
def test_block_conflicts_before_motion(block):
    from appPlugins.Common.ecut.ecut_gcode_engine import GcodeError
    engine, api = engine_api()
    with pytest.raises(GcodeError):
        engine.prepare_program(['G2 I.1 F240', block])
    assert api._usb.events == []
    assert engine.execute_line('G2 I.1 F240') == ['ok']
    events = list(api._usb.events)
    with pytest.raises(GcodeError):
        engine.execute_line(block)
    assert api._usb.events == events


def test_overflow_preserves_coordinates_and_modes(subtests):
    from appPlugins.Common.ecut.ecut_gcode_engine import GcodeError
    prefixes = ['G10 L2 P1 X', 'G10 L20 P1 X', 'G92 Y', 'G43.1 Z', 'F', 'G64 P']
    cases = [([], 'G20 ' + prefix + '9' * 307) for prefix in prefixes]
    large = '1' + '0' * 308
    for mode, command in [('G92 Z0', 'G92.1'), ('G55', 'G54'), ('G55', 'M30')]:
        cases.append((['G10 L2 P1 Z' + large, mode, 'G43.1 Z' + large], command))
    for setup, command in cases:
        with subtests.test(command=command):
            engine, api = engine_api()
            for line in setup:
                assert engine.execute_line(line) == ['ok']
            before = engine.execute_line('$#'), engine.execute_line('$G')
            with pytest.raises(GcodeError):
                engine.execute_line(command)
            assert (engine.execute_line('$#'), engine.execute_line('$G')) == before
            assert api._usb.events == []


def test_tiny_distinct_arc_endpoint_is_not_a_full_turn(subtests):
    from appPlugins.Common.ecut.ecut_gcode_engine import GcodeError
    engine, _api = engine_api()
    short = _arc_points(engine, 'G91 G3 X.0000000001 J.1 F240')
    assert all(y < .01 for x, y, z in short)
    assert max(y for x, y, z in _arc_points(engine, 'G91 G3 X0 J.1 F240')) > .19
    with subtests.test(start=1):
        assert engine.execute_line('G0 X1') == ['ok']
        with pytest.raises(GcodeError):
            _arc_points(engine, 'G91 G3 X.00000000000000001 J.1 F240')
        assert max(y for x, y, z in _arc_points(engine, 'G91 G3 J.1 F240')) > .19


def _arc_points(engine, line):
    """XYZ end points of the host's 1 ms-path arc segments for one G-code line."""
    batches = engine.prepare_program([line]).batches
    points = []
    for text in (l for batch in batches for l in batch.lines):
        words = {w[0]: float(w[1:]) for w in text.split() if w[0] in 'XYZ'}
        points.append((words.get('X', 0.0), words.get('Y', 0.0), words.get('Z', 0.0)))
    return points


@pytest.mark.parametrize('code,sign,turns,form', [
    ('G3', 1, 3, 'radius'), ('G2', -1, 3, 'center')])
def test_arc_p_word_adds_full_helical_turns(code, sign, turns, form):
    import math
    engine, api = engine_api()
    geometry = 'I.05 J0' if form == 'center' else 'R.05'
    points = _arc_points(engine, f'{code} X.1 Y0 Z.3 {geometry} P{turns} F600')
    angles, last = [], math.pi
    total = 0.0
    for x, y, z in points:
        angle = math.atan2(y, x - .05)
        step = (angle - last + math.pi) % (2 * math.pi) - math.pi
        total += step
        last = angle
        angles.append(total)
        assert math.hypot(x - .05, y) == pytest.approx(.05, abs=1e-6)
        assert z == pytest.approx(.3 * abs(total) / (math.pi * (2 * turns - 1)), abs=1e-6)
    assert total == pytest.approx(sign * math.pi * (2 * turns - 1), abs=1e-6)
    assert points[-1] == pytest.approx((.1, 0, .3), abs=1e-9)
    # chord tolerance holds on every turn
    assert max(abs(b - a) for a, b in zip([0] + angles, angles)) <= 2 * math.acos(1 - .002 / .05) + 1e-9


@pytest.mark.parametrize('plane,axes,radius', [('G17', 'XYIJ', .1), ('G18', 'ZXKI', .0021), ('G19', 'YZJK', .1)])
def test_only_an_end_on_the_start_count_is_a_full_circle(plane, axes, radius):
    engine, api = engine_api()
    count = [1 / abs(api._axis_scale('XYZ'.index(name))) for name in axes[:2]]
    for code in ('G2', 'G3'):
        for da in (-1, 0, 1):
            for db in (-1, 0, 1):
                # the arc centre is up: a step to the right is a short G3 arc, a step to the left a short G2 arc
                points = _arc_points(engine, f'{plane} {code} {axes[0]}{da * count[0]:.9f} {axes[1]}'
                                             f'{db * count[1]:.9f} {axes[2]}0 {axes[3]}{radius} F600')
                top = max(point['XYZ'.index(axes[1])] for point in points)
                full = (da, db) == (0, 0) or da == (1 if code == 'G2' else -1)
                assert (top > radius) == full, (code, da, db)


def test_arc_p_word_full_circle_and_other_plane():
    import math
    engine, api = engine_api()
    points = _arc_points(engine, 'G18 G2 I.05 P2 F600')
    angles = [math.atan2(x - .05, z) for x, y, z in points]  # G18 plane: a=Z, b=X
    assert sum((b - a + math.pi) % (2 * math.pi) - math.pi for a, b in zip([-math.pi / 2] + angles, angles)) == pytest.approx(-4 * math.pi)
    assert points[-1] == pytest.approx((0, 0, 0), abs=1e-9)


@pytest.mark.parametrize('lines,expected', [
    (['G61'], 0.0), (['G61', 'G64'], None),
    (['G20 G64 P.0002'], .00508), (['G20 G64 P.001'], .01),    # P is in the current units and can only tighten the junction setting
    (['G64 P.005', 'G1 X1 F60'], .005),
])
def test_path_control_modes_set_corner_deviation(lines, expected):
    engine, api = engine_api()
    assert engine.path_deviation_mm() is None
    for line in lines:
        engine.execute_line(line)
    got = engine.path_deviation_mm()
    assert got is None if expected is None else got == pytest.approx(expected)


def test_path_control_mode_survives_program_end_but_not_reset():
    engine, api = engine_api()
    engine.execute_line('G61')
    engine.execute_line('M30')
    assert engine.path_deviation_mm() == 0.0
    engine.reset()
    assert engine.path_deviation_mm() is None


def test_prepared_program_applies_path_mode_only_when_executed():
    engine, api = engine_api()
    prepared = engine.prepare_program(['G61', 'G1 X1 F60'])
    assert engine.path_deviation_mm() is None
    engine.execute_program(prepared)
    assert engine.path_deviation_mm() == 0.0


INVALID_PATH_CONTROL_BLOCKS = [
    'G64 P0', 'G64 P-.1', 'G61 P.01', 'G61 G64', 'G64 P.01 G4 P1', 'G64 P.01 G2 I.05 F60', 'G64 P.01 G2 I.05 P2 F60',
    'G61.1', 'G1 X1 F60 P.01',
]


def test_invalid_path_control_blocks_have_no_effects(subtests):
    for line in INVALID_PATH_CONTROL_BLOCKS:
        with subtests.test(line=line):
            engine, api = engine_api()
            with pytest.raises(Exception):
                engine.execute_line(line)
            assert engine.path_deviation_mm() is None
            assert api._usb.events == []


def _record_path(api):
    """Cumulative positions (counts) after every 1 ms record the board received."""
    positions = [(0, 0)]
    for delta in api.sent_deltas:
        positions.append((positions[-1][0] + delta[0], positions[-1][1] + delta[1]))
    return positions


def _corner_speed(api, corner_mm):
    """Speed through a programmed corner as a fraction of the fastest record (0 = the path stops there)."""
    scale = api.config.axes[0].steps_per_mm * api.config.interpolation_factor
    path = _record_path(api)
    nearest = min(range(len(path)), key=lambda i: math.dist(path[i], (corner_mm[0] * scale, corner_mm[1] * scale)))
    speeds = [math.hypot(*delta[:2]) for delta in api.sent_deltas]
    return max(speeds[max(0, nearest - 1):nearest + 1]) / max(speeds)


def _run_prepared(lines):
    engine, api = engine_api()
    for axis in api.config.axes[:2]:
        axis.acceleration_mm_s2 = axis.deceleration_mm_s2 = 1e4
        axis.max_velocity_mm_s = 200
    api.config.junction_deviation_mm = .05
    api.push_config()
    api.sent_deltas = []
    send = api._usb.send_motion

    def record(records):
        api.sent_deltas.extend(struct.unpack_from('>6h', record, 4) for record in records)
        send(records)
    api._usb.send_motion = record
    engine.execute_program(engine.prepare_program(lines))
    return api


SQUARE = ['G1 X1 F6000', 'Y1', 'X0', 'Y0']


def test_path_control_mode_sets_speed_through_corners():
    speed = {}
    for mode in ('G61', 'G64', 'G64 P.001'):
        api = _run_prepared([mode] + SQUARE)
        speed[mode] = [_corner_speed(api, corner) for corner in ((1, 0), (1, 1), (0, 1))]
    assert max(speed['G61']) < .1                                  # exact path: stops at every corner
    assert min(speed['G64']) > .3                                   # the junction deviation carries speed
    assert all(p < g for p, g in zip(speed['G64 P.001'], speed['G64']))   # P tightens it
    assert min(speed['G64 P.001']) > max(speed['G61'])


def test_exact_path_passes_collinear_moves_and_stops_rapid_corners():
    stopped = _run_prepared(['G61 G1 X1 F6000', 'X2', 'X3'])
    assert _corner_speed(stopped, (1, 0)) > .9 and _corner_speed(stopped, (2, 0)) > .9
    api = _run_prepared(['G61 G0 X1', 'Y1', 'X0'])
    assert max(_corner_speed(api, corner) for corner in ((1, 0), (1, 1))) < .1


@pytest.mark.parametrize('command, mode, deviation', [('G28', 'G61', 0), ('G30', 'G64 P.001', .001)])
def test_stored_position_rapid_respects_path_control(command, mode, deviation):
    engine, api = engine_api()
    engine.execute_line('G0 X2')
    engine.execute_line(command + '.1')
    engine.execute_line('G0 X0 Y1')
    blocks = _planned_paths(engine, api, f'{mode} {command} X2 Y1')[0].segments.blocks
    assert [block.corner_deviation_mm for block in blocks] == [deviation, deviation]


def test_exact_path_arc_does_not_stop_at_chord_vertices():
    arc = ['G1 X.5 F3000', 'G2 X.5 Y0 I-.25 J0']
    exact = len(_record_path(_run_prepared(['G61'] + arc)))
    free = len(_record_path(_run_prepared(['G64'] + arc)))
    assert exact < free * 1.2          # a stop at each of the chords would multiply the time


def test_path_mode_change_mid_program_affects_only_later_moves():
    api = _run_prepared(['G61 G1 X1 F6000', 'Y1', 'G64', 'X0', 'Y0'])
    assert _corner_speed(api, (1, 0)) < .1
    assert _corner_speed(api, (0, 1)) > .3


def test_a_axis_move():
    engine, api = engine_api()
    api.config.axes[3].enabled = True
    api.config.axes[3].steps_per_mm = 100          # steps per degree
    api.push_config()
    assert engine.execute_line('G1 X10 A5 F600') == ['ok']
    factor = api.config.interpolation_factor
    assert api._usb.positions[0] == round(10 * 800 * factor)
    assert api._usb.positions[3] == round(5 * 100 * factor)
    assert '|MPos:10.000,0.000,0.000,5.000|' in engine.status_report()
    identity = parse_grbl_identity('\n'.join(engine.execute_line('$I')))
    assert grbl_capabilities(identity)['axes'] == 'XYZA'
    assert engine.execute_line('$13=1') == ['ok']
    engine.execute_line('G10 L2 P2 X-10 A5')
    engine.execute_line('G43.1 Z10')
    # GRBL prints inches with 4 decimals; A stays in degrees
    status = engine.status_report()
    assert '|MPos:0.3937,0.0000,0.0000,5.000|' in status and '|WCO:0.0000,0.0000,0.3937,0.000|' in status
    rows = engine.execute_line('$#')
    assert {'[G55:-0.3937,0.0000,0.0000,5.000]', '[TLO:0.3937]', '[PRB:0.0000,0.0000,0.0000,0.000:0]'} <= set(rows)
    assert engine.execute_line('$13=0') == ['ok']
    assert {'[G55:-10.000,0.000,0.000,5.000]', '[TLO:10.000]'} <= set(engine.execute_line('$#'))
    engine.execute_line('G49')
    engine.execute_line('G92 A0')
    assert '|WCO:0.000,0.000,0.000,5.000|' in engine.status_report()
    api.config.axes[3].enabled = False
    api.push_config()
    with pytest.raises(Exception) as error:
        engine.execute_line('G1 A6 F600')
    assert error.value.code == 20
    assert '|MPos:10.000,0.000,0.000|' in engine.status_report()
    identity = parse_grbl_identity('\n'.join(engine.execute_line('$I')))
    assert grbl_capabilities(identity)['axes'] == 'XYZ'


def a_engine():
    engine, api = engine_api()
    api.config.axes[3].enabled = True
    api.config.axes[3].steps_per_mm = 100          # steps per degree
    api.push_config()
    return engine, api


def _planned_moves(engine, text):
    """(feed, [x, y, z, a] end points) of the G1 records of a block."""
    import re
    moves, point = [], [0.0] * 4
    for line in engine._plan(text)[3]:
        if ' G1 ' in line:
            for name, value in re.findall(r'([XYZA])(-?[\d.]+)', line):
                point['XYZA'.index(name)] = float(value)
            moves.append((float(re.search(r'F(-?[\d.]+)', line).group(1)), list(point)))
    return moves


def test_stored_position_return_ends_at_stored_a_with_axes_and_bare():
    engine, api = a_engine()
    for stored, go in (('G28.1', 'G28'), ('G30.1', 'G30')):
        engine.execute_line('G1 A0 F600')
        engine.execute_line(stored)
        engine.execute_line(go + ' A10')
        assert api._usb.positions[3] == 0, go
        engine.execute_line('G1 A7 F600')
        engine.execute_line(go)
        assert api._usb.positions[3] == 0, go


@pytest.mark.parametrize('line, feed', [('G20 G1 A10 F60', 60), ('G20 G1 X.0000001 A10 F60', 60),
                                        ('G20 G1 X1 A10 F60', 1524), ('G91 G20 G1 X0 A10 F60', 60)])
def test_inch_feed_scales_only_moves_with_a_linear_part(line, feed):
    engine, api = a_engine()
    assert _planned_moves(engine, line)[0][0] == pytest.approx(feed)


def test_prepared_feed_override_applies_before_and_during_execution(monkeypatch):
    engine, api = engine_api()
    job = engine.prepare_program(['G1 X.01 F60'])
    engine.realtime(0x92)
    assert '|Ov:90,' in engine.status_report()
    run = api.run_gcode

    def run_with_override(lines):
        assert '|Ov:90,' in engine.status_report()
        assert api.feed_override * api.rate_limit == pytest.approx(.9)
        engine.realtime(0x92)
        assert '|Ov:80,' in engine.status_report()
        assert api.feed_override * api.rate_limit == pytest.approx(.8)
        return run(lines)

    monkeypatch.setattr(api, 'run_gcode', run_with_override)
    engine.execute_program(job)
    assert '|Ov:80,' in engine.status_report()
    engine.realtime(0x91)
    assert '|Ov:90,' in engine.status_report()


def test_prepared_job_runs_an_override_above_100_at_100_and_restores_it(monkeypatch):
    engine, api = engine_api()
    api.feed_override = 1.5
    job = engine.prepare_program(['G1 X.01 F60'])
    run, seen = api.run_gcode, []

    def run_with_status(lines):
        seen.append((engine.status_report().split('|Ov:')[1].split(',')[0], api.feed_override * api.rate_limit))
        return run(lines)

    monkeypatch.setattr(api, 'run_gcode', run_with_status)
    engine.execute_program(job)
    assert seen == [('100', 1.0)]
    assert '|Ov:150,' in engine.status_report()


@pytest.mark.parametrize('line, feed', [('G20 G1 X.0000001 A10 F60', 60), ('G20 G1 X1 A10 F60', 1524)])
def test_controller_inch_feed_follows_the_board_counts_of_xyz(line, feed):
    # the G-code of the controller API itself (the engine sends G21): no X count = an A-only move in deg/min
    from appPlugins.Common.ecut.ecut_controller import compile_program
    engine, api = a_engine()
    (_lineno, path), = api._plan_program_actions(compile_program([line]))
    assert path.feed_mm_min == pytest.approx(feed)


def test_a_returns_to_zero_after_a_continuous_jog_moved_it_off_the_parser_position():
    engine, api = a_engine()
    assert engine.execute_line('$J=G91 G21 A0.98 F60') == ['ok']
    engine._parser.position = [0.0] * 4   # a continuous jog moves the board without telling the parser
    assert '|MPos:0.000,0.000,0.000,0.980|' in engine.status_report()
    assert engine.execute_line('G90 G0 A0') == ['ok']
    assert '|MPos:0.000,0.000,0.000,0.000|' in engine.status_report()


@pytest.mark.parametrize('set_units, move_units', [('G20', 'G21'), ('G21', 'G20')])
def test_rotary_feed_ignores_a_units_change_for_console_and_prepared_program(set_units, move_units):
    engine, api = a_engine()
    engine.execute_line(f'{set_units} F60')
    assert _planned_moves(engine, f'{move_units} G1 A10')[0][0] == pytest.approx(60)
    engine, api = a_engine()
    job = engine.prepare_program([f'{set_units} F60', f'{move_units} G1 A10'])
    lines = [line for batch in job.batches for line in batch.lines if ' G1 ' in line]
    assert float(re.search(r'F(-?[\d.]+)', lines[-1]).group(1)) == pytest.approx(60)


@pytest.mark.parametrize('units', ['G21', 'G20'])
def test_jog_accepts_a_in_degrees_at_the_written_feed(units):
    engine, api = a_engine()
    planned = [str(line) for line in engine._plan(f'G91 {units} A1.000 F60', True)[3]]
    assert 'A1.000' in planned[0] and float(re.search(r'F(-?[\d.]+)', planned[0]).group(1)) == pytest.approx(60)
    api._usb.events.clear()
    assert engine.execute_line(f'$J=G91 {units} A1.000 F60') == ['ok']
    assert api._usb.positions[3] == round(100 * api.config.interpolation_factor)   # 1 degree, not 25.4
    assert '|MPos:0.000,0.000,0.000,1.000|' in engine.status_report()
    assert engine.execute_line('$J=G90 G53 A0 F60') == ['ok']
    assert api._usb.positions[3] == 0
    assert engine.execute_line('$J=G91 G21 X1 A1 F60') == ['ok']
    assert '|MPos:1.000,0.000,0.000,1.000|' in engine.status_report()


def test_jog_a_past_the_soft_limit_is_refused_and_a_disabled_is_an_error():
    engine, api = a_engine()
    axis = api.config.axes[3]
    axis.soft_limits_enabled, axis.soft_limit_negative_mm, axis.soft_limit_positive_mm = True, 0, 2
    api.push_config()
    api._usb.events.clear()
    with pytest.raises(Exception, match='Soft limit'):
        engine.execute_line('$J=G91 G21 A2.5 F60')
    assert api._usb.events == []
    axis.enabled = False
    api.push_config()
    with pytest.raises(Exception) as error:
        engine.execute_line('$J=G91 G21 A1 F60')
    assert error.value.code in (16, 20)


def test_retained_a_count_does_not_block_xyz_moves_when_a_is_disabled():
    engine, api = engine_api()
    api._usb.positions[3] = 500
    api.poll()
    assert not api.config.axes[3].enabled
    assert not any('A' in line for line in engine._plan('G1 X1 F600')[3])
    assert engine.execute_line('G1 X1 F600') == ['ok']   # the wait for the target ignores the disabled A
    assert api.position_mm[0] == pytest.approx(1, abs=.005)


def test_inverse_time_arc_with_a_word_takes_the_requested_time():
    engine, api = a_engine()
    moves = _planned_moves(engine, 'G93 G3 X1 Y1 I0 J1 A90 F60')
    previous, seconds = [0.0, 0.0, 0.0, 0.0], 0.0
    for feed, point in moves:
        seconds += math.dist(previous[:3], point[:3]) / feed * 60   # F is the speed along the XYZ path
        previous = point
    assert seconds == pytest.approx(1.0, rel=.02)


def _planned_paths(engine, api, text, limit=100):
    """The planned paths that the block would send, with the velocity limit (acceleration 1000x) on X Y Z A."""
    from appPlugins.Common.ecut.ecut_controller import compile_program, _PlannedPathAction
    for axis in api.config.axes[:4]:
        axis.max_velocity_mm_s, axis.acceleration_mm_s2, axis.deceleration_mm_s2 = limit, limit * 1000, limit * 1000
    api.push_config()
    planned = api._plan_program_actions(compile_program(engine._plan(text)[3]))
    return [p for _, p in planned if isinstance(p, _PlannedPathAction)]


def _planned_seconds(engine, api, text, limit=100):
    """Planned time of a block: the 1 ms records of the paths that the program would send."""
    return sum(len(p.segments) for p in _planned_paths(engine, api, text, limit)) / 1000.0


@pytest.mark.parametrize('a_word', ['', ' A1'])
def test_g64_arc_is_one_blended_path_with_or_without_a(a_word):
    engine, api = a_engine()
    paths = _planned_paths(engine, api, f'G64 G3 X10 Y10 I0 J10{a_word} F600')
    assert len(paths) == 1
    assert max(b.exit_speed_mm_s for b in paths[0].segments.blocks[:-1]) > 0   # no stop at the chord joints


def _joint_speed_steps(lines):
    """Speed step (mm/s, deg/s) per axis X Y Z A at the joint of the 2 blocks of the planned path."""
    from appPlugins.Common.ecut.ecut_controller import compile_program, _PlannedPathAction
    engine, api = a_engine()
    planned = api._plan_program_actions(compile_program(lines))
    paths = [p for _, p in planned if isinstance(p, _PlannedPathAction)]
    assert len(paths) == 1
    first, second = paths[0].segments.blocks
    scale = [a.steps_per_mm * api.config.interpolation_factor for a in api.config.axes]

    def velocity(block, speed):
        delta = [(t - s) / k for s, t, k in zip(block.start_steps, block.target_steps, scale)]
        length = math.hypot(*delta)
        return [speed * d / length for d in delta[:4]]
    return [abs(b - a) for a, b in zip(velocity(first, first.exit_speed_mm_s), velocity(second, second.entry_speed_mm_s))]


@pytest.mark.parametrize('a_end', [20])
def test_joined_xyz_a_path_has_the_xyz_junction_speed_of_the_same_corner_without_a(a_end):
    without = _joint_speed_steps(['G21 G90 G1 X10 F3000 ', 'G21 G90 G1 X10 Y10 F3000 '])
    with_a = _joint_speed_steps([f'G21 G90 G1 X10 A{a_end} F3000 ', f'G21 G90 G1 X10 Y10 A{2 * a_end} F3000 '])
    assert max(with_a[:3]) <= max(without[:3]) * 1.01
    # the speed step of A (the rate of A per mm of XYZ path stays the same here): within the acceleration of A
    assert with_a[3] <= 200.0 * math.sqrt(2 * 0.01 / 200.0) + 1e-6


def test_joined_xyz_a_path_stops_at_an_xyz_reversal_and_bounds_the_a_step():
    reversal = _joint_speed_steps(['G21 G90 G1 X10 A10 F3000 ', 'G21 G90 G1 X0 A20 F3000 '])
    assert reversal == [0.0, 0.0, 0.0, 0.0]
    change = _joint_speed_steps(['G21 G90 G1 X10 A20 F3000 ', 'G21 G90 G1 X20 A400 F3000 '])
    assert change[3] <= 200.0 * math.sqrt(2 * 0.01 / 200.0) + 1e-6   # the A acceleration times the corner time


def test_g61_moves_with_a_stop_at_each_corner():
    engine, api = a_engine()
    from appPlugins.Common.ecut.ecut_controller import compile_program, _PlannedPathAction
    lines = ['G21 G90 G1 X10 A1 F600 ', 'G21 G90 G1 Y10 A2 F600 ']
    for corner, expected in ((0.0, 0), (None, 1)):   # G61 gives MotionLine corner 0; G64 blends the corner
        from appPlugins.Common.ecut.ecut_controller import MotionLine
        program = [lines[0] if corner is None else MotionLine(lines[0], 0.0), lines[1]]
        planned = api._plan_program_actions(compile_program(program))
        paths = [p for _, p in planned if isinstance(p, _PlannedPathAction)]
        assert len(paths) == 1
        assert (paths[0].segments.blocks[0].exit_speed_mm_s == 0) == (expected == 0)


@pytest.mark.parametrize('x', ['.000005', '.000029'])
def test_rotary_timing_uses_quantized_linear_travel(x):
    engine, api = a_engine()
    assert _planned_seconds(engine, api, f'G93 G1 X{x} A1 F60') == pytest.approx(1, abs=.002)
    engine.realtime(0x96)
    assert _planned_seconds(engine, api, f'G0 X{x} A1') == _planned_seconds(engine, api, 'G0 A1')


def test_inverse_time_mixed_xyz_and_a_move_takes_the_requested_time():
    engine, api = a_engine()
    xyz = _planned_seconds(engine, api, 'G93 G1 X1 F6')
    mixed = _planned_seconds(engine, api, 'G93 G1 X1 A9 F6')
    assert xyz == pytest.approx(10, rel=.02)
    assert mixed == pytest.approx(10, rel=.02)


@pytest.mark.parametrize('text,code,factor', [('G0 X10 A90', 0x96, 2), ('G0 X10', 0x97, 4)])
def test_reduced_rapid_takes_the_selected_share_of_the_speed(text, code, factor):
    engine, api = a_engine()
    full = _planned_seconds(engine, api, text)
    engine.realtime(code)
    assert _planned_seconds(engine, api, text) == pytest.approx(full * factor, rel=.05)


def test_unverified_switches_are_writable():
    engine, api = engine_api()
    payload = engine.get_motion_settings()
    payload['hardware']['unverified']['homing'] = True
    assert engine.save_motion_settings(payload)['hardware']['unverified']['homing'] is True


@pytest.mark.parametrize('programmed', [False, True])
def test_subcount_arc_endpoint_preserves_helical_direction(programmed):
    engine, api = engine_api()
    if programmed:
        engine.execute_line('G0 X0 Y0')
    step = .4 / abs(api._axis_scale(1))
    line = f'X0 Y{step:.9f} Z-5 I10 J0 F120'
    long = _arc_points(engine, 'G3 ' + line)
    assert min(y for x, y, z in long) < -9
    assert max(x for x, y, z in long if -3 < z < -2) > 19
    assert max(x for x, y, z in _arc_points(engine, 'G2 ' + line)) < .01


def test_g64_arc_chords_leave_room_for_blending():
    engine, api = engine_api()
    engine.execute_line('G64 P0.001')
    line = 'G3 X0 Y0 I10 J0 F120'
    points = [(0, 0, 0), *_arc_points(engine, line)]
    error = max(10 - math.hypot((a[0] + b[0]) / 2 - 10, (a[1] + b[1]) / 2)
                for a, b in zip(points, points[1:]))
    blocks = _planned_paths(engine, api, line)[0].segments.blocks
    assert error + max(block.corner_deviation_mm for block in blocks[:-1]) <= .001


def test_an_arc_shorter_than_a_count_from_a_programmed_start_is_not_a_full_circle():
    engine, api = engine_api()
    step = .3 / abs(api._axis_scale(0))
    engine.execute_line('G0 X0 Y0')
    assert min(point[1] for point in _arc_points(engine, f'G2 X{step:.9f} Y0 I0 J-.1 F600')) > -.01
    assert min(point[1] for point in _arc_points(engine, 'G2 X0 Y0 I0 J-.1 F600')) < -.19


def test_an_exact_semicircle_in_r_format_is_accepted():
    engine, api = engine_api()
    engine.execute_line('G0 X6.01 Y0')
    assert _arc_points(engine, 'G2 X16.01 Y0 R5 F600')[-1][:2] == pytest.approx((16.01, 0))


def test_feed_override_slows_a_running_single_line_and_stays_for_the_next(monkeypatch):
    engine, api = engine_api()
    run = api.run_gcode

    def run_with_override(lines):
        engine.realtime(0x92)
        assert '|Ov:90,' in engine.status_report()
        assert api.rate_limit == pytest.approx(.9)
        return run(lines)

    monkeypatch.setattr(api, 'run_gcode', run_with_override)
    engine.execute_line('G1 X.01 F60')
    assert (api.feed_override, api.rate_limit) == pytest.approx((.9, 1))


def test_a_prepared_program_reports_the_sent_line_that_runs(monkeypatch):
    engine, api = engine_api()
    run, seen = api.run_gcode, []

    def run_and_note(lines):
        seen.append((engine.program_line, engine.program_lines))
        return run(lines)

    monkeypatch.setattr(api, 'run_gcode', run_and_note)
    engine.execute_program(engine.prepare_program(['G1 X.01 F60', 'G1 X.02', 'G0 X0']))
    assert seen == [(1, 3), (3, 3)]


@pytest.mark.parametrize('command', ['$J=G91 {} A90.000 F360', '$J=G91 {} A-1.000 F60'])
def test_rotary_jog_in_g21_moves_as_in_g20(command):
    """The Sender writes G21 in a jog of a rotary A also for an inch job: same distance, feed and modes."""
    engine, api = a_engine()
    engine.execute_line('G20')
    plans = [[str(line) for line in engine._plan(command.format(units)[3:], True)[3]] for units in ('G20', 'G21')]
    assert plans[0] == plans[1]
    assert engine.execute_line(command.format('G21')) == ['ok']
    assert ' G20 ' in engine.execute_line('$G')[0]


@pytest.mark.parametrize('radius, error, accepted', [
    (600, 0.55, False), (600, 0.4, True),     # above 0.5 mm: refused at each radius
    (100, 0.11, False), (100, 0.09, True),    # above 0.1 % of the radius
    (2, 0.006, False), (2, 0.004, True),      # 0.005 mm is always accepted
])
def test_arc_end_radius(radius, error, accepted):
    from appPlugins.Common.ecut.ecut_gcode_engine import GcodeError
    engine, _api = engine_api()
    lines = [f'G17 G2 X{radius} Y{radius + error} I{radius} J0 F600']
    if accepted:
        assert any('G1 ' in line for batch in engine.prepare_program(lines).batches for line in batch.lines)
    else:
        with pytest.raises(GcodeError) as refused:
            engine.prepare_program(lines)
        assert refused.value.code == 33


def _homing_engine(order, with_a=False, a_switch=True):
    """E-Cut with home switches on X, Y, Z (and A); order: the configured Order of X, Y, Z, A."""
    from appPlugins.Common.ecut import AxisDirection, SignalPolarity
    from appPlugins.Common.ecut.ecut_gcode_engine import EcutGcodeEngine
    from test_ecut_sensors import home_switch_api
    api = home_switch_api()
    if with_a:
        if a_switch:
            api.configure_input('A_HOME', pin=5, polarity=SignalPolarity.ACTIVE_HIGH, debounce_ms=0)
        api.config.axes[3].enabled = True
        home = api.config.homing[3]
        home.enabled = a_switch
        home.direction = AxisDirection.REVERSE
        home.max_travel_mm = home.retract_mm = .005
    for axis, sequence in enumerate(order):
        api.config.homing[axis].sequence = sequence
    api.push_config()
    api._usb.commands.clear()
    return EcutGcodeEngine(api), api


def _homed_order(api):
    """The axes in the order of their search moves on the board."""
    from appPlugins.Common.ecut.ecut_protocol import Cmd
    return [2 if int(opcode) == 0xae else int.from_bytes(params[32:34], 'big')
            for opcode, params in api._usb.commands if int(opcode) == int(Cmd.HOME)]


@pytest.mark.parametrize('order, moved', [
    ((1, 2, 0, 0), [2, 0, 1]),    # Z, X, Y
    ((0, 1, 2, 0), [0, 1, 2]),    # X, Y, Z
    ((0, 0, 0, 0), [2, 0, 1]),    # no order set: Z goes first
])
def test_home_obeys_the_order(order, moved):
    engine, api = _homing_engine(order)
    assert engine.execute_line('$H') == ['ok']
    assert _homed_order(api) == moved


def test_home_with_axis_a():
    engine, api = _homing_engine((1, 2, 0, 0), with_a=True)   # A is First, as Z: Z goes before A
    assert engine.execute_line('$H') == ['ok']
    assert _homed_order(api) == [2, 3, 0, 1]
    assert api.homed_axes == (0, 1, 2, 3)
    # A without a home switch: X, Y and Z home, and the reply says that A did not
    engine, api = _homing_engine((0, 0, 0, 0), with_a=True, a_switch=False)
    reply = engine.execute_line('$H')
    assert reply[-1] == 'ok' and any('A axis was not homed' in line for line in reply[:-1])
    assert api.homed_axes == (0, 1, 2)
    # a home switch on an input that home_axes does not accept: the same
    engine, api = _homing_engine((0, 0, 0, 0), with_a=True)
    api.config.inputs['A_HOME'].port = 0
    api.push_config()
    reply = engine.execute_line('$H')
    assert reply[-1] == 'ok' and any('A axis was not homed' in line for line in reply[:-1])
    assert api.homed_axes == (0, 1, 2)


def test_home_from_the_limit_alarm_of_a_shared_switch_homes_that_axis_first():
    from appPlugins.Common.ecut.ecut_gcode_engine import EcutGcodeEngine
    from appPlugins.Common.ecut.ecut_controller import EcutError
    from test_ecut_sensors import sensor_api
    api = sensor_api()
    api.config.inputs['PROBE'].enabled = False
    api.config.inputs['Z_LIMIT_MINUS'].enabled = True
    api.config.homing[0].enabled = api.config.axes[0].enabled = True
    api.configure_input('X_HOME', pin=7, polarity=api.config.inputs['Z_HOME'].polarity, debounce_ms=0)
    api.config.homing[0].max_travel_mm = api.config.homing[0].retract_mm = .005
    api.push_config()
    api._usb.positions[2], api._usb.active = -128, True      # Z stands on its home / limit switch
    api.poll()
    engine = EcutGcodeEngine(api)
    # X has no switch on the fake board: its search fails, after Z left its switch and was homed
    with pytest.raises(EcutError, match='(?i)contact|switch|home'):
        engine.execute_line('$H')
    assert api.homed_axes == (2,)


def test_a_failed_home_moves_no_later_axis():
    from appPlugins.Common.ecut.ecut_controller import EcutError
    from appPlugins.Common.ecut.ecut_gcode_engine import EcutGcodeEngine
    from test_ecut_sensors import home_switch_api
    api = home_switch_api(contact=False)    # Z goes first and its switch never closes
    api._usb.commands.clear()
    with pytest.raises(EcutError):
        EcutGcodeEngine(api).execute_line('$H')
    assert _homed_order(api) == [2] and api.homed_axes == ()


@pytest.mark.parametrize('line', ['G0 X1 (a;b)', '(a;b) G0 X1', 'G0 X1 ; (tool', 'G0 X1 (ok) ; x (y;'])
def test_a_semicolon_inside_a_comment_does_not_cut_the_line(line):
    engine, api = engine_api()
    assert engine.execute_line(line) == ['ok']
    assert api.position_mm[0] == pytest.approx(1, abs=.01)


def test_an_unclosed_comment_stays_refused():
    from appPlugins.Common.ecut.ecut_gcode_engine import GcodeError
    engine, api = engine_api()
    with pytest.raises(GcodeError):
        engine.execute_line('G0 X1 (a;b')
    assert api.position_mm[0] == 0


@pytest.mark.parametrize('job', [False, True])
def test_a_settings_file_that_cannot_be_written_does_not_stop_the_work(tmp_path, job):
    module = importlib.import_module('appPlugins.Common.ecut.ecut_gcode_engine')
    path = tmp_path / 'ecut.json'
    api = pwm_api()
    engine = module.EcutGcodeEngine(api, path)
    told = []
    engine.on_save_failed = told.append
    lines = ['G10 L2 P1 X-1', 'G0 X1', 'G0 X2']
    lock = tmp_path / 'ecut.json.tmp'
    lock.mkdir()                                     # every write of the file fails now
    if job:
        engine.execute_program(engine.prepare_program(lines))
    else:
        assert [engine.execute_line(line) for line in lines] == [['ok']] * 3
    assert api.position_mm[0] == pytest.approx(1, abs=.01)
    assert len(told) == 1                            # told at once, not with a reply that a drain can drop
    engine.execute_line('G0 X3')
    assert len(told) == 1
    lock.rmdir()
    engine.execute_line('G0 X2')                     # the next save writes what is in memory
    assert module.EcutGcodeEngine(pwm_api(), path).execute_line('$#')[0].startswith('[G54:-1.000,')
    assert len(told) == 1
    lock.mkdir()
    engine.execute_line('$10=0')
    assert len(told) == 2                            # a new failure is told again
