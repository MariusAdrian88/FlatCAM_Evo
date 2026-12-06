#!/usr/bin/env python
"""Regressions for GRBL recovery, controller resets, map visuals and the outcome gate."""
import os
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.grbl_stream_helpers import (
    CheckFake, FakeGrbl, ended_how, gcode, has_success, make_stream_tool, make_levelled_stream_tool,
)
from tests.test_grbl_sender_construct import make_app
from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
from appPlugins.Common.grbl.grbl_client import stream_lines


class TestResumeBypass(unittest.TestCase):
    def test_emergency_stop_cancels_motion_before_guarded_reset(self):
        tool, fake = self.make_button_tool()
        tool._grbl_set_ui_connected(True)
        self.assertTrue(tool.ui.estop_button.isEnabled())
        op = tool._grbl_reserve('probe', motion=True)
        callbacks = []
        with patch('appPlugins.ToolGcodeSender.Sender.QtCore.QTimer.singleShot',
                   side_effect=lambda delay, callback: callbacks.append((delay, callback))):
            tool.ui.estop_button.click()
        self.assertTrue(op.cancel.is_set())
        self.assertEqual(fake.written, [b'!'])
        tool._apply_machine_state()
        self.assertFalse(tool.ui.hold_button.isEnabled())
        tool.ui.hold_button.click()
        self.assertFalse(tool._on_resume_button())
        self.assertEqual(fake.written, [b'!'])
        # the probe never ends: the reset byte follows after the 2 s of retries (40 x 50 ms)
        self.assertEqual(callbacks[0][0], 50)
        with patch('appPlugins.ToolGcodeSender.Sender.QtCore.QTimer.singleShot',
                   side_effect=lambda delay, callback: callbacks.append((delay, callback))):
            while callbacks and b'\x18' not in fake.written:
                callbacks.pop(0)[1]()
        self.assertEqual(fake.written.count(b'\x18'), 1)
        tool.grbl_ser_port = None
        tool._grbl_set_ui_connected(False)
        # E-Stop stays enabled when not connected (it stops a simulation); the status bar button hides
        self.assertTrue(tool.ui.estop_button.isEnabled())

    @staticmethod
    def make_button_tool():
        tool = ToolGCodeSender(make_app())
        tool.build_ui()
        fake = FakeGrbl()
        tool.grbl_ser_port = fake
        tool._grbl_connected = True
        return tool, fake

    def test_resume_blocked_after_stop(self):
        tool, fake = self.make_button_tool()
        tool._grbl_stream_dirty = True
        tool.on_grbl_stop()
        tool._apply_machine_state()
        self.assertFalse(tool.ui.hold_button.isEnabled())
        tool.ui.hold_button.click()
        self.assertFalse(tool._on_resume_button())
        self.assertEqual(fake.written, [b'!'])

    def test_resume_blocked_pending_reset(self):
        tool, fake = self.make_button_tool()
        tool._grbl_reset_pending = True
        tool._apply_machine_state()
        self.assertFalse(tool.ui.hold_button.isEnabled())
        tool.ui.hold_button.click()
        self.assertFalse(tool._on_resume_button())
        self.assertEqual(fake.written, [])

    def test_healthy_active_hold_resume(self):
        tool, fake = self.make_button_tool()
        op = tool._grbl_reserve('stream', motion=True)
        self.assertIsNotNone(op)
        tool._grbl_stream_dirty = True
        tool._apply_machine_state()
        tool.ui.hold_button.click()
        tool._on_status_report({'state': 'Hold', 'substate': '0'})
        self.assertTrue(tool.ui.hold_button.isChecked())
        tool.ui.hold_button.click()
        self.assertEqual(fake.written, [b'!', b'~'])
        # no stream any more, the controller is still on hold
        tool._grbl_release(op)
        tool._grbl_stream_dirty = False
        tool._apply_machine_state()
        tool.ui.hold_button.click()
        self.assertEqual(fake.written, [b'!', b'~', b'~'])



class ResetDuringCheckFake(CheckFake):
    def __init__(self):
        super().__init__()
        self.g1_count = 0
        self.banner_seen = False
        self.writes_after_banner = []

    def _answer(self, cmd):
        if cmd.startswith('G1 '):
            self.g1_count += 1
            if self.g1_count == 3:
                self.rx.clear()
                self.in_check = False
                self.state = 'Idle'
                self._send("Grbl 1.1h ['$' for help]")
            if self.banner_seen:
                self.writes_after_banner.append(cmd)
        super()._answer(cmd)

    def readline(self):
        chunk = super().readline()
        if chunk.startswith(b'Grbl '):
            self.banner_seen = True
        return chunk


class TestUnexpectedReset(unittest.TestCase):
    def test_unexpected_reset_full_worker(self):
        fake = ResetDuringCheckFake()
        tool = make_stream_tool(fake, source=gcode(20), check_mode=True)

        def short_timeout(*args, **kwargs):
            return stream_lines(*args, **kwargs, stall_timeout=0.02)

        with patch('appPlugins.ToolGcodeSender.Sender.stream_lines', side_effect=short_timeout):
            tool.on_start()
        self.assertTrue(fake.banner_seen)
        self.assertEqual(fake.writes_after_banner, [])
        self.assertEqual(ended_how(tool), 'unexpected_reset')
        self.assertEqual(tool._grbl_recovery, 'needs_reset')
        self.assertTrue(tool._grbl_stream_dirty)
        self.assertFalse(has_success(tool))

    def test_fragmented_banner_stops_normal_stream(self):
        chunks = iter([b'Gr', b"bl 1.1h ['$' for help]\r\n"])
        writes = []

        def write(data):
            writes.append(data)
            return 'ok'

        result = stream_lines(['G1 X1 F100', 'G1 X2 F100'], write, lambda: next(chunks), rx_size=12)
        self.assertEqual(result['status'], 'unexpected_reset')
        self.assertEqual(writes, [b'G1 X1 F100\n'])

    def test_reset_after_check_preflight_prevents_first_job_write(self):
        class ResetAfterCheckReport(CheckFake):
            def _answer(self, cmd):
                was_check = self.in_check
                super()._answer(cmd)
                if cmd == '?' and was_check:
                    self.in_check = False
                    self.state = 'Idle'
                    self._send("Grbl 1.1h ['$' for help]")

        fake = ResetAfterCheckReport()
        tool = make_stream_tool(fake, check_mode=True)
        tool.on_start()
        self.assertFalse(any(cmd.startswith('G1 ') for cmd in fake.commands()))
        self.assertEqual(tool._grbl_recovery, 'needs_reset')
        self.assertTrue(tool._grbl_stream_dirty)
        self.assertFalse(has_success(tool))

    def test_reset_during_final_idle_query_is_not_success(self):
        class ResetAtCompletion(FakeGrbl):
            def _answer(self, cmd):
                if cmd == '?' and any(line.startswith('G1 ') for line in self.commands()):
                    self._send("Grbl 1.1h ['$' for help]")
                super()._answer(cmd)

        tool = make_stream_tool(ResetAtCompletion(), source='G1 X1 F100\n')
        tool.on_start()
        self.assertNotEqual(ended_how(tool), 'finished')
        self.assertEqual(tool._grbl_recovery, 'needs_reset')
        self.assertTrue(tool._grbl_stream_dirty)
        self.assertFalse(has_success(tool))


class TestStaleHeightMesh(unittest.TestCase):
    @staticmethod
    def make_display_tool():
        tool, _target = make_levelled_stream_tool(FakeGrbl())
        canvas = MagicMock()
        tool.app.plotcanvas3d = canvas
        tool.view3d = SimpleNamespace(canvas=canvas, set_height_map=MagicMock(), set_toolpath=MagicMock(),
                                      probing_shapes=MagicMock(), excellon_shapes=MagicMock())
        tool._update_3d_height_map()
        tool.view3d.set_height_map.reset_mock()
        return tool

    def test_clear_probe_data_clears_mesh(self):
        tool = self.make_display_tool()
        tool._clear_probe_data()
        self.assertFalse(tool.al_heights_valid)
        tool.view3d.set_height_map.assert_called_once_with(None)

    def test_on_show_3d_failed_build_clears_mesh(self):
        tool = self.make_display_tool()
        tool.al_heights_valid = False
        tool.app.collection.get_by_name.return_value = None
        tool.on_show_3d()
        tool.view3d.set_toolpath.assert_called_once_with([])
        tool.view3d.set_height_map.assert_called_once_with(None)

    def test_replacement_start_clears_mesh(self):
        tool = self.make_display_tool()
        self.assertIsNotNone(tool._al_capture_context(replacement=True))
        self.assertFalse(tool.al_heights_valid)
        tool.view3d.set_height_map.assert_called_once_with(None)


class TestStopResets(unittest.TestCase):
    """Stop = feed hold, then a soft reset (it stops the spindle); an idle machine keeps its position."""

    @staticmethod
    def make_tool():
        tool = make_stream_tool(FakeGrbl())
        tool.grbl_ser_port.written.clear()
        tool.grbl_port_closed_sig = MagicMock()
        return tool, tool.grbl_ser_port

    def stop(self, tool):
        with patch('appPlugins.ToolGcodeSender.Sender.QtCore.QTimer.singleShot', side_effect=lambda _ms, fn: fn()):
            tool.on_stream_stop()

    def test_stop_when_idle_resets_and_keeps_the_position(self):
        tool, fake = self.make_tool()
        self.stop(tool)
        self.assertEqual(fake.written[:2], [b'!', b'\x18'])
        self.assertIsNone(tool._grbl_recovery)
        self.assertFalse(tool._grbl_reset_pending)
        self.assertIsNone(tool._grbl_op)

    def test_stop_during_motion_resets_and_needs_home(self):
        tool, fake = self.make_tool()
        op = tool._grbl_reserve('command', motion=True)
        self.assertIsNotNone(op)
        with patch('appPlugins.ToolGcodeSender.Sender.QtCore.QTimer.singleShot') as timer:
            tool.on_stream_stop()
        # waits for the port, then for the end of the feed hold (the GUI watchdog timers have other delays)
        retries = [call.args[1] for call in timer.call_args_list if call.args[0] == 50]
        self.assertEqual(len(retries), 1)
        tool._grbl_release(op)
        retries[0]()
        self.assertIn(b'\x18', fake.written)
        self.assertEqual(tool._grbl_recovery, 'needs_home')

    def test_reported_motion_or_no_fresh_report_never_keeps_the_position(self):
        # motion that the sender did not start (pendant, SD card, an accepted jog): only the report shows it
        cases = [(action, 'Run', None) for action in ('on_stream_stop', 'on_emergency_stop', 'on_grbl_reset')]
        cases.append(('on_grbl_reset', 'Idle', float('-inf')))  # an old Idle report is not evidence
        for action, state, report_time in cases:
            with self.subTest(action=action, state=state):
                tool, fake = self.make_tool()
                tool._controller_state = state
                if action == 'on_grbl_reset':
                    fake.state = state      # a refusal asks the controller first
                if report_time is not None:
                    tool._controller_state_time = report_time
                with patch('appPlugins.ToolGcodeSender.Sender.QtCore.QTimer.singleShot',
                           side_effect=lambda _ms, fn: fn()):
                    getattr(tool, action)()
                if action == 'on_grbl_reset' and state == 'Run':
                    # During external motion the operator can Stop or E-stop, but not Reset.
                    self.assertEqual(set(fake.written), {b'?'})
                    self.assertIsNone(tool._grbl_recovery)
                    continue
                self.assertIn(b'\x18', fake.written)
                self.assertIsNotNone(tool._grbl_recovery)
                if action != 'on_grbl_reset':
                    # the hold wait read a status report before the reset byte
                    self.assertLess(fake.written.index(b'?'), fake.written.index(b'\x18'))

    def test_reset_button_does_not_take_checked_as_keep_position(self):
        tool, fake = self.make_tool()
        tool.on_grbl_reset()
        self.assertIsNone(tool._grbl_recovery)

    def test_plugin_close_resets_and_disconnects(self):
        tool, fake = self.make_tool()
        tool._grbl_recovery = 'needs_reset'
        tool._grbl_shutdown()
        self.assertEqual(fake.written[:2], [b'!', b'\x18'])
        self.assertFalse(fake.is_open)
        self.assertIsNone(tool.grbl_ser_port)
        self.assertFalse(tool._grbl_connected)
        # no banner and no Home confirmed the reset: a second close keeps that too
        tool._grbl_shutdown()
        self.assertEqual(tool._grbl_recovery, 'needs_reset')

    def test_a_new_project_keeps_the_reset_need_and_the_plate_on_the_board(self):
        app = make_app()
        old = ToolGCodeSender(app)
        old._grbl_recovery = 'needs_reset'
        old._plate_on_board = True
        old.uninstall()
        new = ToolGCodeSender(app)
        self.addCleanup(new.deleteLater)
        self.assertEqual(new._grbl_recovery, 'needs_reset')
        self.assertTrue(new._plate_on_board)
        # a healthy machine hands over nothing
        new._grbl_recovery, new._plate_on_board = None, False
        new.uninstall()
        last = ToolGCodeSender(app)
        self.addCleanup(last.deleteLater)
        self.assertIsNone(last._grbl_recovery)
        self.assertFalse(last._plate_on_board)

    def test_plugin_close_lets_the_stop_bytes_leave_and_never_hangs(self):
        class SlowPort(FakeGrbl):
            """The output buffer empties after 3 looks; `stuck`: it never empties (a dead port)."""
            looks = 0
            stuck = False
            closed_after = None

            @property
            def out_waiting(self):
                self.looks += 1
                return 2 if self.stuck or self.looks <= 3 else 0

            def close(self):
                self.closed_after = self.looks
                super().close()
        for stuck in (False, True):
            with self.subTest(stuck=stuck):
                port = SlowPort()
                port.stuck = stuck
                tool = make_stream_tool(port)
                tool.grbl_port_closed_sig = MagicMock()
                started = time.monotonic()
                tool._grbl_shutdown()
                self.assertLess(time.monotonic() - started, 2.0)
                self.assertFalse(port.is_open)
                self.assertEqual(port.written[-2:], [b'!', b'\x18'])
                if not stuck:
                    self.assertGreater(port.closed_after, 3)

    def test_plugin_close_during_motion_leaves_needs_home(self):
        tool, fake = self.make_tool()
        self.assertIsNotNone(tool._grbl_reserve('command', motion=True))
        tool._grbl_shutdown()
        self.assertIn(b'\x18', fake.written)
        self.assertEqual(tool._grbl_recovery, 'needs_home')

    def test_manual_reference_of_xyz_ends_needs_home(self):
        tool, fake = self.make_tool()
        tool._grbl_recovery = 'needs_home'
        fake.reference_axes = MagicMock(return_value=None)
        tool.ecut_motion_result_sig = MagicMock()
        for axes, expected in (([0, 1], 'needs_home'), ([0, 1, 2], None)):
            op = tool._grbl_reserve('E-Cut settings')
            tool._ecut_settings_task(op, None, 'reference', (axes,))
            self.assertEqual(tool._grbl_recovery, expected)


class TestWaitIdle(unittest.TestCase):
    def test_tool_state_is_a_wait_and_an_unknown_state_still_fails_safe(self):
        from tests.test_levelling_safety import motion_tool, wait_idle_result
        # a grblHAL M6 from the console: the controller waits for the tool change, then runs on
        tool, op = motion_tool()
        self.assertTrue(wait_idle_result(tool, op, ['Run', 'Tool', 'Tool', 'Run', 'Idle']))
        self.assertIsNone(tool._grbl_recovery)
        tool, op = motion_tool()
        self.assertFalse(wait_idle_result(tool, op, ['Run', 'Bogus']))
        self.assertEqual(tool._grbl_recovery, 'needs_reset')


class TestOldGrblConnect(unittest.TestCase):
    def test_grbl_09_gets_a_clear_message_and_no_motion(self):
        fake = FakeGrbl(replies={'$I+': ['error:3'], '$I': ['[0.9j:]', 'ok']})
        tool = make_stream_tool(fake)
        tool._grbl_identity_pending = True
        tool._grbl_mpg_owned = tool._grbl_sd_owned = False
        tool.op_changed_sig = MagicMock()
        op = tool._grbl_reserve('units')
        self.assertEqual(tool._grbl_read_after_connect(op), 'error')
        tool._grbl_release(op)
        texts = [str(c.args[0]) for c in tool.app.inform.emit.call_args_list]
        self.assertTrue([t for t in texts if '0.9' in t and 'GRBL 1.1' in t], texts)
        # the motion buttons say why (not "discovery is incomplete"), and Stop and Disconnect stay possible
        tool.app.inform.emit.reset_mock()
        self.assertIsNone(tool._grbl_reserve('jog', motion=True))
        self.assertIn('0.9', str(tool.app.inform.emit.call_args.args[0]))
        self.assertIsNone(tool.action_allowed('stop'))


class TestSpindleButton(unittest.TestCase):
    """The Spindle button sends M3 S<RPM> / M5 and follows the spindle state."""

    def test_spindle_state_of_line(self):
        from appPlugins.Common.grbl.grbl_client import spindle_state_of_line
        for line, expected in (('M3 S1000', True), ('m4s200', True), ('G1 X1 M5', False), ('M30', False),
                               ('M2', False), ('G0 X3', None), ('(M3) G0 X1', None), ('G0 ; M3', None),
                               ('M03 S10', True), ('M13', None), ('$H', None)):
            with self.subTest(line=line):
                self.assertIs(spindle_state_of_line(line), expected)

    def test_button_sends_m3_and_turns_on_only_after_ok(self):
        tool = make_stream_tool(FakeGrbl())
        tool.spindle_state_sig = MagicMock()
        tool._spindle_on = False
        tool.ui.spindle_rpm_entry.get_value.return_value = 12000
        tool.on_spindle_button(True)
        tool.ui.spindle_button.setChecked.assert_called_with(False)  # not yet: the controller must accept it
        self.assertIn('M3 S12000', tool.grbl_ser_port.commands())
        tool.spindle_state_sig.emit.assert_called_with(True)

    def test_button_m5_is_allowed_in_recovery(self):
        tool = make_stream_tool(FakeGrbl())
        tool.spindle_state_sig = MagicMock()
        tool._grbl_recovery = 'needs_home'
        tool.on_spindle_button(True)
        self.assertNotIn('M3 S0', ' '.join(tool.grbl_ser_port.commands()))
        self.assertFalse(any(c.startswith('M3') for c in tool.grbl_ser_port.commands()))
        tool.on_spindle_button(False)
        self.assertIn('M5', tool.grbl_ser_port.commands())
        tool.spindle_state_sig.emit.assert_called_with(False)

    def test_status_report_sets_the_button(self):
        tool = make_stream_tool(FakeGrbl())
        report = {'state': 'Run', 'ov': (100, 100, 100), 'accessory': 'S'}
        tool._on_status_report(report)
        tool.ui.spindle_button.setChecked.assert_called_with(True)
        tool._on_status_report({'state': 'Run', 'ov': (100, 100, 100)})
        tool.ui.spindle_button.setChecked.assert_called_with(False)
        tool.ui.spindle_button.setChecked.reset_mock()
        tool._on_status_report({'state': 'Run'})  # no 'Ov': the accessory state is unknown
        tool.ui.spindle_button.setChecked.assert_not_called()

        tool._grbl_grblhal = True
        tool._on_status_report({'state': 'Run', 'accessory': 'C'})
        tool.ui.spindle_button.setChecked.assert_called_with(True)
        tool._on_status_report({'state': 'Run', 'ov': (100, 100, 100)})
        self.assertTrue(tool._spindle_on)
        tool._on_status_report({'state': 'Run', 'accessory': ''})
        self.assertFalse(tool._spindle_on)

    @staticmethod
    def poll_tool():
        tool = make_stream_tool(FakeGrbl())
        tool._plugin_active = True
        tool.grbl_ser_port.written.clear()
        return tool

    def test_idle_poll_reads_the_status(self):
        tool = self.poll_tool()
        tool.app.worker_task.emit.reset_mock()
        tool._poll_idle_status()
        deadline = time.monotonic() + 2.0
        while tool._grbl_op is not None and time.monotonic() < deadline:
            time.sleep(0.005)
        tool.app.worker_task.emit.assert_not_called()  # its own thread, not the app worker pool
        self.assertEqual(tool.grbl_ser_port.written, [b'?'])
        report = tool.status_report_sig.emit.call_args.args[0]
        self.assertEqual(report['state'], 'Idle')
        self.assertIsNone(tool._grbl_op)

    def test_idle_poll_waits_in_recovery_and_during_operations(self):
        for setup in (lambda t: setattr(t, '_grbl_recovery', 'needs_home'),
                      lambda t: setattr(t, '_plugin_active', False),
                      lambda t: t._grbl_reserve('command', motion=True)):
            tool = self.poll_tool()
            setup(tool)
            tool._poll_idle_status()
            self.assertEqual(tool.grbl_ser_port.written, [])


    def test_ecut_status_reports_the_spindle(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ecut'))
        from test_ecut_gcode_engine import engine_api
        engine, api = engine_api()
        self.assertNotIn('|A:', engine.status_report())
        api._spindle_direction = 'SPINDLE_CW'
        self.assertTrue(engine.status_report().endswith('|A:S>'))


class TestDeletedQtObjects(unittest.TestCase):
    """A new project deletes the plugins and the Plot 3D tab; the old objects must not raise."""

    def test_view3d_of_a_deleted_canvas_is_none(self):
        from PyQt6 import QtCore, sip
        tool = make_stream_tool(FakeGrbl())
        native = QtCore.QObject()
        tool.view3d = SimpleNamespace(canvas=SimpleNamespace(native=native))
        self.assertIsNotNone(tool.view3d)
        sip.delete(native)
        self.assertIsNone(tool.view3d)  # was: RuntimeError in the console click handler

    def test_close_port_of_a_deleted_plugin_closes_the_port(self):
        tool = make_stream_tool(FakeGrbl())
        fake = tool.grbl_ser_port
        tool.grbl_port_closed_sig = MagicMock()
        tool.grbl_port_closed_sig.emit.side_effect = RuntimeError('wrapped C/C++ object has been deleted')
        self.assertTrue(tool._grbl_close_port())
        self.assertFalse(fake.is_open)

    def test_port_that_did_not_stop_blocks_a_new_connection_until_released(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ecut'))
        from test_ecut_sender_port import FakeAPI, FakeEngine
        from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
        import serial
        api = FakeAPI()
        gate = threading.Event()
        api.disconnect = lambda: gate.wait(10)
        port = EcutSenderPort(api=api, engine=FakeEngine(api))
        port.JOIN_TIMEOUT = 0.2
        tool = ToolGCodeSender(make_app())
        tool.build_ui()
        tool.grbl_ser_port = port
        tool._grbl_connected = True
        try:
            tool._grbl_disconnect()
            self.assertIsNone(tool.grbl_ser_port)
            tool.app.worker_task.emit.call_args.args[0]['fcn']()  # the worker closes the E-Cut port
            messages = [call.args[0] for call in tool.app.inform.emit.call_args_list]
            self.assertTrue(any(m.startswith('[ERROR_NOTCL]') for m in messages))
            self.assertFalse(any('Port disconnected' in m for m in messages))

            tool.app.inform.emit.reset_mock()
            with patch('appPlugins.ToolGcodeSender.Sender.serial.serial_for_url',
                       side_effect=serial.SerialException('no port')) as make_port:
                tool.on_grbl_connect()
                make_port.assert_not_called()
                self.assertIsNone(tool._grbl_connect_attempt)
                self.assertTrue(tool.app.inform.emit.call_args.args[0].startswith('[ERROR_NOTCL]'))

                gate.set()
                port._worker.join(2)
                tool.on_grbl_connect()
                tool.app.worker_task.emit.call_args.args[0]['fcn']()  # the connect worker opens the port
                make_port.assert_called_once()
        finally:
            gate.set()
            port._worker.join(2)

    def test_outdated_connect_result_whose_port_did_not_stop_blocks_a_new_connection(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ecut'))
        from test_ecut_sender_port import FakeAPI, FakeEngine
        from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
        import serial
        api = FakeAPI()
        gate = threading.Event()
        api.disconnect = lambda: gate.wait(10)
        port = EcutSenderPort(api=api, engine=FakeEngine(api))
        port.JOIN_TIMEOUT = 0.2
        tool = ToolGCodeSender(make_app())
        tool.build_ui()
        try:
            # the connect result of an attempt that a Disconnect or a new Connect already replaced
            tool._on_ecut_connect_result(('COM9', object(), port, None))
            task = tool.app.worker_task.emit.call_args.args[0]
            task['fcn']()
            messages = [call.args[0] for call in tool.app.inform.emit.call_args_list]
            self.assertTrue(any(m.startswith('[ERROR_NOTCL]') for m in messages))

            tool.app.inform.emit.reset_mock()
            with patch('appPlugins.ToolGcodeSender.Sender.serial.serial_for_url',
                       side_effect=serial.SerialException('no port')) as make_port:
                tool.on_grbl_connect()
                make_port.assert_not_called()
                self.assertTrue(tool.app.inform.emit.call_args.args[0].startswith('[ERROR_NOTCL]'))

                gate.set()
                port._worker.join(2)
                tool.on_grbl_connect()
                tool.app.worker_task.emit.call_args.args[0]['fcn']()  # the connect worker opens the port
                make_port.assert_called_once()
        finally:
            gate.set()
            port._worker.join(2)

    def test_stop_all_runs_then_removes_the_stop_of_a_deleted_plugin(self):
        from PyQt6 import QtCore, sip
        from appCommon import MachineSafety

        class Owner(QtCore.QObject):
            stops = 0

            def stop(self):
                Owner.stops += 1

        owner = Owner()
        stop = owner.stop
        MachineSafety.register(stop)
        self.addCleanup(MachineSafety.unregister, stop)
        sip.delete(owner)
        MachineSafety.stop_all()  # the port of a deleted plugin can be open: its stop still runs
        self.assertEqual(Owner.stops, 1)
        self.assertNotIn(stop, MachineSafety._stoppers)


class TestSenderAuditFixes(unittest.TestCase):
    def test_continuous_jog_click_in_the_tool_state_still_jogs_by_the_step(self):
        tool = make_stream_tool(FakeGrbl())
        tool.ui.continuous_jog_cb.isChecked.return_value = True
        tool._grbl_tool_change_pending = True
        tool._action_ok = MagicMock(return_value=True)
        tool.on_grbl_jog = MagicMock()
        button = MagicMock()
        tool._on_jog_pressed(button, 'xplus')
        tool._on_jog_clicked(button, 'xplus')
        tool.on_grbl_jog.assert_called_once_with(direction='xplus')

    def test_zero_of_a_linear_a_axis_is_scaled_like_xyz(self):
        fake = FakeGrbl()
        tool = make_stream_tool(fake)
        tool.units = 'MM'
        tool._gc_inches = True      # the controller reads inches: A of 25.4 mm is 1 in
        tool._a_axis_linear = MagicMock(return_value=True)
        tool._action_ok = MagicMock(return_value=True)
        tool._grbl_read_active_wcs = MagicMock(return_value='G54')
        tool._active_wcs = 'G54'
        tool.set_work_position({'A': 25.4, 'X': 0.0})
        self.assertIn('G10 L20 P1 A1 X0', fake.commands())

    def test_a_simulation_error_is_reported_with_its_line(self):
        from appPlugins.ToolGcodeSender import Sender as sender_module
        tool = make_stream_tool(FakeGrbl())
        controller = MagicMock()
        controller.cancel = threading.Event()
        controller.port = SimpleNamespace()
        controller.wait_idle.return_value = True
        controller.position = (0, 0, 0)
        tool.simulation_event_sig = MagicMock()
        target = SimpleNamespace(units='mm', coords_decimals=4)
        failed = {'status': 'error', 'done': 0, 'errors': [(1, 'error:20')], 'last_text': 'error:20'}
        with patch.object(sender_module, 'stream_lines', return_value=failed), \
                patch.object(tool, '_console', MagicMock()):
            tool._run_simulation(MagicMock(), controller, target, ['G0 X1', 'G1 X2'], [], [], [], False,
                                 'ignore', {}, 128, 80)
        results = [call.args[2] for call in tool.simulation_event_sig.emit.call_args_list
                   if call.args[1] == 'finished']
        self.assertEqual(results[0]['status'], 'error')
        self.assertEqual(results[0]['error'][1], 'error:20')
        self.assertNotIn('NameError', str(results[0].get('last_text', '')))

    def test_a_refused_resume_stays_refused_after_a_status_report(self):
        from appPlugins.ToolGcodeSender import Sender as sender_module
        tool = make_stream_tool(FakeGrbl())
        tool._grbl_tool_change_pending = True
        tool._grbl_recovery = None
        tool._tool_resume = {'version': 1, 'text': '', 'numbers': [], 'setup': SimpleNamespace(dialect=None, axes=None)}
        tool._grbl_report_inches = False

        def read(_cmd):
            tool._tool_resume['version'] += 1       # a tool command that was only a read
            return '[GC:G0 G54 G21]\n[G54:0,0,0]\n<Idle|MPos:0,0,0>'

        tool._read_tool_report = read
        profile = SimpleNamespace(name='p')
        violation = SimpleNamespace(severity='reject', line=1, kind=SimpleNamespace(value='k'), message='m')
        result = SimpleNamespace(violations=[violation], status=None)
        with patch.object(sender_module, 'active_profile_of', return_value=profile), \
                patch.object(sender_module, 'parse_grbl_status_report', return_value={'state': 'Idle'}), \
                patch.object(sender_module, 'parse_grbl_modal', return_value={
                    'units': 'mm', 'wcs': 'G54', 'distance_mode': 'G90', 'motion_mode': 'G0', 'plane': 'G17',
                    'arc_mode': 'G91.1'}), \
                patch.object(sender_module, 'parse_grbl_offsets', return_value={}), \
                patch.object(sender_module, 'setup_from_controller', return_value=SimpleNamespace()), \
                patch.object(sender_module.dataclasses, 'replace', return_value=SimpleNamespace()), \
                patch.object(sender_module, 'prepare_output', return_value=('', result)), \
                patch.object(sender_module, 'has_reject', return_value=True), \
                patch.object(sender_module, 'report_gate'), \
                patch.object(tool, '_report_machine_position', return_value=(0, 0, 0)):
            self.assertFalse(tool._tool_change_recheck())
        tool.ui.hold_button.setDisabled.reset_mock()
        tool._on_status_report({'state': 'Tool'})
        tool.ui.hold_button.setDisabled.assert_not_called()


if __name__ == '__main__':
    unittest.main()
