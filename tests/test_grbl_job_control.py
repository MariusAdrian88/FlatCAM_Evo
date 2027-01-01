#!/usr/bin/env python
"""Check mode for 1 job, and the exit from it (A5.4, A5.5)."""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import collections
import functools
import time
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from tests.test_grbl_protocol import FakeClock
from tests.test_levelling_tool import emitted, fake_job, FakeGrbl
from tests.grbl_stream_helpers import (
    make_stream_tool, make_levelled_stream_tool, ended_how, has_success, CheckFake, gcode)
from tests.test_grbl_sender_construct import make_app
from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
from appPlugins.Common.grbl.grbl_client import stream_lines


def fast_timeouts(tool):
    """The exit from check mode waits for the banner and the status: shorten the waits (< 1 s)."""
    real_confirm = tool.grbl._grbl_confirm_reset
    real_state = tool.grbl._grbl_post_reset_state
    tool.grbl._grbl_confirm_reset = lambda op: real_confirm(op, timeout=0.3)
    tool.grbl._grbl_post_reset_state = lambda op: real_state(op, timeout=0.3)


def record_exit(tool):
    """Record the results of _grbl_exit_check_mode()."""
    results = []
    real_exit = tool.grbl._grbl_exit_check_mode

    def exit_check_mode(op):
        results.append(real_exit(op))
        return results[-1]
    tool.grbl._grbl_exit_check_mode = exit_check_mode
    return results


def exit_tool(fake):
    """A tool with an operation that has just finished a validation in check mode."""
    tool = make_stream_tool(fake)
    fast_timeouts(tool)
    op = tool.grbl._grbl_reserve('stream', motion=True)
    tool.grbl._grbl_stream_dirty = True
    return tool, op


class TestExitCheckMode(unittest.TestCase):
    def test_exit_separate_replies(self):
        fake = CheckFake(in_check=True)
        tool, op = exit_tool(fake)
        self.assertEqual(tool.grbl._grbl_exit_check_mode(op), 'idle')
        self.assertIsNone(tool.grbl._grbl_recovery)
        self.assertFalse(op.failed)
        tool.grbl._grbl_release(op)
        self.assertIsNotNone(tool.grbl._grbl_reserve('stream', motion=True))

    def test_exit_alarm(self):
        fake = CheckFake(in_check=True)
        fake.after_exit_state = 'Alarm'      # the real _grbl_post_reset_state reads <Alarm|...>
        tool, op = exit_tool(fake)
        self.assertEqual(tool.grbl._grbl_exit_check_mode(op), 'alarm')
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')
        self.assertFalse(op.failed)
        tool.grbl._grbl_release(op)
        self.assertIsNone(tool.grbl._grbl_reserve('stream', motion=True))
        self.assertIsNotNone(tool.grbl._grbl_reserve('home', motion=True, allow_in_recovery=True))

    def test_exit_real_alarm_line(self):
        fake = CheckFake(in_check=True, replies={'?': ['ALARM:1']})
        tool, op = exit_tool(fake)
        self.assertEqual(tool.grbl._grbl_exit_check_mode(op), 'failed')
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertTrue(op.failed)

    def test_exit_without_banner_or_status_fails(self):
        with self.subTest('no banner'):
            fake = CheckFake()
            fake.exit_lines = ['[MSG:Disabled]', 'ok']
            tool = make_stream_tool(fake, check_mode=True)
            fast_timeouts(tool)
            results = record_exit(tool)
            tool.on_start()
            self.assertEqual(results, ['failed'])
            self.assertEqual(ended_how(tool), 'check_exit_failed')
            self.assertFalse(has_success(tool))
            self.assertIn('needs_reset', (tool.grbl._grbl_recovery,))
        with self.subTest('no status'):
            fake = CheckFake()
            fake.mute_status_after_exit = True
            tool = make_stream_tool(fake, check_mode=True)
            fast_timeouts(tool)
            results = record_exit(tool)
            tool.on_start()
            self.assertEqual(results, ['failed'])
            self.assertEqual(ended_how(tool), 'check_exit_failed')
            self.assertFalse(has_success(tool))
            self.assertIsNotNone(tool.grbl._grbl_recovery)

    def test_exit_cancelled(self):
        fake = CheckFake()
        tool = make_stream_tool(fake, check_mode=True)
        fast_timeouts(tool)
        results = record_exit(tool)
        stop = {}

        def hook():
            # the user presses Stop while the worker waits for the banner
            if fake.exiting and 'generation' not in stop:
                stop['generation'] = tool.grbl._grbl_safety_generation + 1
                tool.on_grbl_stop()
        fake.read_hook = hook
        tool.on_start()
        self.assertEqual(results, ['failed'])
        self.assertNotEqual(ended_how(tool), 'check_passed')
        self.assertFalse(has_success(tool))
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertEqual(tool.grbl._grbl_safety_generation, stop['generation'])
        self.assertFalse(tool.grbl._grbl_reset_pending)
        self.assertTrue(tool.grbl._grbl_stream_dirty)


class TestStoppedLine(unittest.TestCase):
    def stopped_job(self, backend, source, stop_at, buffer_report=True):
        """Stream `source`, press Stop when the tool is at X `stop_at`."""
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
        port = create_virtual_port(backend)
        self.addCleanup(port.close)
        port.readlines()
        port.settings[10] = 3 if buffer_report else 1
        now = [0.0]
        port.clock, port.last_time = (lambda: now[0]), 0.0
        tool = make_stream_tool(port, source)
        tool.grbl._grbl_grblhal = backend == 'virtual_grblhal'
        readline = port.readline
        cut = []

        def read(size=-1):
            if not port.in_waiting:
                now[0] += .05
                if port.position[0] >= stop_at and not cut:
                    cut.append(port.position[0])
                    tool.on_grbl_stop()
            return readline(size) if port.in_waiting else b''
        port.readline = read
        tool.on_start()
        self.assertEqual(ended_how(tool), 'stopped', emitted(tool))
        return tool, cut[0]

    def test_a_stopped_job_marks_no_line_that_was_not_cut(self):
        header = ['G21', 'G90', 'G94', 'G1 X0 F600']
        dense = header + ['G1 X%d' % i for i in range(1, 301)]
        # lines that make no move: they take no planner block
        sparse = header + [line for i in range(1, 301) for line in ('G1 X%d' % i, 'F600', 'G1 X%d' % i)]
        for backend, buffer_report in (('virtual_grbl', False), ('virtual_grbl', True), ('virtual_grblhal', True)):
            for source, per_move in ((dense, 1), (sparse, 3)):
                with self.subTest(backend=backend, buffer_report=buffer_report, per_move=per_move):
                    tool, x = self.stopped_job(backend, '\n'.join(source), 60.5, buffer_report)
                    last_cut = len(header) + per_move * int(x)      # the line of the last complete move
                    result = tool._stream_result
                    self.assertGreater(result['acknowledged'], last_cut)
                    self.assertLessEqual(result['done'], last_cut)
                    # at most the segment buffer (6 or 10 moves) and 3 moves for the time of the last report earlier
                    self.assertGreaterEqual(result['done'], last_cut - per_move * 13)
                    self.assertEqual(tool._progress_latest, (result['done'], len(source)))
                    self.assertTrue(any('line %d is the last' % result['done'] in text for text in emitted(tool)),
                                    emitted(tool))


class TestCheckModeJob(unittest.TestCase):
    def test_check_entry_requires_an_unambiguous_check_state(self):
        for state, allowed in (('Check0', False), ('Check,Idle', False), ('Check:0', False),
                               ('Idle', False), ('Check', True),
                               ('Check|MPos:0,0,-5|WPos:0,0,15|WCO:0,0,0', False),
                               ('Check|Pn:P|Pn:X', False)):
            class EntryFake(CheckFake):
                def _answer(self, cmd):
                    if cmd == '?' and self.in_check:
                        self._send('<%s|MPos:0,0,0>' % state)
                        return
                    super()._answer(cmd)
            with self.subTest(state=state):
                fake = EntryFake(replies={'$N': ['$N0=', '$N1=', 'ok']})
                tool = make_stream_tool(fake, source='G1 X1 F100', check_mode=True)
                fast_timeouts(tool)
                tool.on_start()
                self.assertEqual('G1 X1 F100' in fake.commands(), allowed, fake.commands())
                self.assertEqual(ended_how(tool) == 'check_passed', allowed)

    def test_check_terminal_contradiction_cannot_be_hidden_by_the_last_ok(self):
        for replies, passed in (([b'ok\r\n'], True), ([b'error:20\r\n'], False),
                                ([b'ok\r\nerror:20\r\n'], False),
                                ([b'ok\r\nerr', b'or:20\r\n'], False),
                                ([b'ok\r\n<Check0|MPos:0,0,0>\r\n'], False),
                                ([b'ok\r\n', b'error:20\r\n'], False),
                                ([b'ok\r\n', b'err', b'or:20\r\n'], False),
                                ([b'ok\r\n', b'<Check0|MPos:0,0,0>\r\n'], False),
                                ([b'ok\r\n', b'<Idle|MPos:0,0,0>\r\n'], False),
                                ([b'ok\r\n<Check|MPos:0,0,-5|WPos:0,0,15|WCO:0,0,0>\r\n'], False),
                                ([b'ok\r\n<Check|Pn:P|Pn:X>\r\n'], False),
                                ([b'ok\r\n', b'<Check|MPos:0,0,-5|WPos:0,0,15|WCO:0,0,0>\r\n'], False),
                                ([b'ok\r\n', b'<Check|Pn:P|Pn:X>\r\n'], False),
                                ([b'ok\r\n<Check|MPos:0,0,0>\r\n'], True)):
            class ReplyFake(CheckFake):
                def _answer(self, cmd):
                    if cmd == 'G1 X1 F100':
                        self.rx.extend(replies)
                        return
                    super()._answer(cmd)
            with self.subTest(replies=replies):
                fake = ReplyFake(replies={'$N': ['$N0=', '$N1=', 'ok']})
                tool = make_stream_tool(fake, source='G1 X1 F100', check_mode=True)
                fast_timeouts(tool)
                tool.on_start()
                self.assertIn('G1 X1 F100', fake.commands())
                self.assertEqual(ended_how(tool) == 'check_passed', passed, emitted(tool))
                if not passed:
                    self.assertFalse(has_success(tool))
                    self.assertNotEqual(ended_how(tool), 'port_error')
                    if replies != [b'error:20\r\n']:
                        self.assertEqual(fake.commands().count('$C'), 1, fake.commands())

    def test_check_job_on_the_virtual_controllers_passes_and_leaves_check_mode(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
        for backend in ('virtual_grbl', 'virtual_grblhal'):
            with self.subTest(backend=backend):
                port = create_virtual_port(backend)
                self.addCleanup(port.close)
                port.readlines()                # the startup banner
                tool = make_stream_tool(port, check_mode=True)
                fast_timeouts(tool)
                tool.on_start()
                self.assertEqual(ended_how(tool), 'check_passed', emitted(tool))
                self.assertFalse(port.check_mode)
                self.assertIsNone(tool.grbl._grbl_recovery)
                self.assertTrue(any('[success]' in t and 'no error' in t for t in emitted(tool)))
                self.assertFalse(tool.grbl._grbl_stream_dirty)

        # grblHAL refuses all G-code after an error: only the bad line is reported
        with self.subTest(case='grblhal_error'):
            port = create_virtual_port('virtual_grblhal')
            self.addCleanup(port.close)
            port.readlines()
            tool = make_stream_tool(port, 'G1 X1 F100\nG5000\nG1 X2\nG1 X3', check_mode=True)
            tool.grbl._grbl_grblhal = True
            fast_timeouts(tool)
            tool.on_start()
            self.assertEqual(ended_how(tool), 'check_failed', emitted(tool))
            self.assertEqual(tool._stream_result['errors'], [2])

    def test_a_refused_check_mode_tells_the_reason(self):
        fake = FakeGrbl(replies={'$C': ['error:9']})
        tool = make_stream_tool(fake, check_mode=True)
        tool.on_start()
        self.assertEqual(ended_how(tool), 'error')
        self.assertTrue(any('error:9' in text for text in emitted(tool)), emitted(tool))

    def test_only_physical_execution_restricts_plot_selection_and_completion_releases_it(self):
        from PyQt6 import QtWidgets
        from unittest.mock import MagicMock

        for check_mode, worker_failure in ((False, False), (True, False), (False, True)):
            with self.subTest(check_mode=check_mode, worker_failure=worker_failure):
                fake = CheckFake()
                tool = make_stream_tool(fake, check_mode=check_mode)
                QtWidgets.QWidget.__init__(tool)
                tabs = QtWidgets.QTabWidget()
                editor, plot = QtWidgets.QWidget(), QtWidgets.QWidget()
                tabs.addTab(editor, 'Editor')
                tabs.addTab(plot, 'Plot 3D')
                tool.app.ui.plot_tab_area = tabs
                tool.app.area_3d_tab = plot
                tool.view3d = MagicMock()
                tool.on_show_3d = lambda prepare=True: tabs.setCurrentWidget(plot)
                during = []

                def observe():
                    if any(command.startswith('G1') for command in fake.commands()):
                        during.append((tabs.isTabEnabled(0), tabs.currentWidget() is plot))
                fake.read_hook = observe
                if worker_failure:
                    def no_thread(_fn):
                        raise RuntimeError('worker unavailable')
                    tool._start_stream_thread = no_thread
                    with self.assertRaises(RuntimeError):
                        tool.on_start()
                    self.assertFalse(any(command.startswith('G1') for command in fake.commands()))
                else:
                    tool.on_start()
                    self.assertTrue(during)
                    self.assertTrue(all(enabled == check_mode and selected != check_mode
                                        for enabled, selected in during))
                self.assertTrue(tabs.isTabEnabled(0))
                tabs.setCurrentWidget(editor)
                self.assertIs(tabs.currentWidget(), editor)

    def test_start_pipeline_runs_off_gui_thread(self):
        import threading
        from types import SimpleNamespace
        from unittest.mock import patch
        from appCommon.machine_profile.records import CheckResult, Violation, ViolationKind
        from appCommon.machine_profile.records import Setup
        from appPlugins.ToolGcodeSender import Sender as sender_module, SenderGen

        main = threading.main_thread()
        for stop in (False, True):
            with self.subTest(stop=stop):
                fake = CheckFake()
                tool = make_stream_tool(fake, source='G21 G90\n' + gcode(10))
                tool._profile_setup = lambda op, profile, target, **kwargs: (Setup(), [], None)
                tool._confirm_profile_stream = MagicMock(return_value=True)
                seen = collections.defaultdict(list)

                def recorder(name, real):
                    def call(*args, **kwargs):
                        seen[name].append(threading.current_thread())
                        return real(*args, **kwargs)
                    return call

                def fake_output(text, *args, **kwargs):
                    seen['prepare_output'].append(threading.current_thread())
                    warning = Violation(ViolationKind.FEED, 1, 'too fast')
                    return text, CheckResult(violations=[warning])

                confirm = tool._confirm_profile_stream
                confirm.side_effect = lambda note: seen['confirm'].append(threading.current_thread()) or True
                prepared = []
                tool.job_prepared_sig.emit.side_effect = prepared.append

                def run_in_thread(task):
                    thread = threading.Thread(target=task['fcn'])
                    thread.start()
                    thread.join()
                tool.app.worker_task.emit.side_effect = run_in_thread
                with patch.object(sender_module, 'active_profile_of', return_value=SimpleNamespace(name='P', rapid_max=None)), \
                        patch.object(sender_module, 'prepare_output', fake_output), \
                        patch.object(sender_module, 'report_gate',
                                     recorder('report_gate', lambda *a, **k: None)), \
                        patch.object(SenderGen, 'clean_lines_numbered',
                                     recorder('clean', SenderGen.clean_lines_numbered)), \
                        patch.object(SenderGen, 'split_arcs', recorder('split', SenderGen.split_arcs)):
                    tool.on_start()
                    # the worker is done; the GUI slot did not run yet
                    self.assertEqual(len(prepared), 1)
                    for name in ('clean', 'split', 'prepare_output'):
                        self.assertTrue(seen[name], name)
                        self.assertNotIn(main, seen[name], name)
                    self.assertNotIn('report_gate', seen)
                    self.assertEqual(fake.commands(), [])
                    if stop:
                        tool.on_grbl_stop()
                    tool._on_job_prepared(prepared[0])
                    if stop:
                        self.assertEqual([c for c in fake.commands() if c.startswith('G')], [])
                        self.assertIsNone(tool.grbl._grbl_op)
                        self.assertEqual(seen['report_gate'], [])
                    else:
                        self.assertEqual(seen['report_gate'], [main])
                        self.assertEqual(seen['confirm'], [main])
                        self.assertTrue([c for c in fake.commands() if c.startswith('G')])

        # a levelled Start with an existing height map
        with self.subTest(levelled=True):
            fake = CheckFake()
            tool, _target = make_levelled_stream_tool(fake)
            tool._profile_setup = lambda op, profile, target, **kwargs: (Setup(), [], None)
            tool._confirm_profile_stream = MagicMock(
                side_effect=lambda note: seen['confirm'].append(threading.current_thread()) or True)
            seen = collections.defaultdict(list)
            real_level = tool.levelling.autolevell_gcode

            def level(*args, **kwargs):
                seen['level'].append(threading.current_thread())
                return real_level(*args, **kwargs)
            tool.levelling.autolevell_gcode = level
            prepared = []
            frames = []
            tool.job_prepared_sig.emit.side_effect = prepared.append
            tool.frame_ready_sig.emit.side_effect = lambda req, result: frames.append((req, result))

            def run_in_thread(task):
                thread = threading.Thread(target=task['fcn'])
                thread.start()
                thread.join()
            tool.app.worker_task.emit.side_effect = run_in_thread

            def fake_output(text, *args, **kwargs):
                seen['prepare_output'].append(threading.current_thread())
                return text, CheckResult(violations=[Violation(ViolationKind.FEED, 1, 'too fast')])

            with patch.object(sender_module, 'active_profile_of', return_value=SimpleNamespace(name='P', rapid_max=None)), \
                    patch.object(sender_module, 'calibration_hash', return_value=tool._al_map_calibration), \
                    patch.object(sender_module, 'prepare_output', fake_output), \
                    patch.object(sender_module, 'report_gate', recorder('report_gate', lambda *a, **k: None)):
                tool.on_start()
                self.assertEqual(len(frames), 1)
                tool._on_frame_ready(*frames[0])
                self.assertEqual(len(prepared), 1)
                for name in ('level', 'prepare_output'):
                    self.assertTrue(seen[name], name)
                    self.assertNotIn(main, seen[name], name)
                self.assertNotIn('report_gate', seen)
                self.assertEqual([c for c in fake.commands() if c.startswith('G0')], [])
                tool._on_job_prepared(prepared[0])
                self.assertEqual(seen['report_gate'], [main])
                self.assertEqual(seen['confirm'], [main])
                self.assertTrue([c for c in fake.commands() if c.startswith('G0')])

    def test_a_controller_that_leaves_check_mode_gets_no_more_lines(self):
        fake = CheckFake()
        tool = make_stream_tool(fake, source='G21\n' + gcode(60), check_mode=True)

        def leave():
            time.sleep(0.002)       # the status period is 20 ms
            if len([text for text in fake.commands() if text.startswith('G1')]) >= 5:
                fake.state, fake.in_check = 'Idle', False
        fake.read_hook = leave
        tool.on_start()
        self.assertLess(len([text for text in fake.commands() if text.startswith('G1')]), 60)
        self.assertFalse(has_success(tool))
        self.assertIsNotNone(tool.grbl._grbl_recovery)

    def test_check_passed_needs_home(self):
        fake = CheckFake()
        fake.after_exit_state = 'Alarm'
        tool = make_stream_tool(fake, check_mode=True)
        tool.on_start()
        self.assertEqual(ended_how(tool), 'check_passed_needs_home')
        self.assertFalse(has_success(tool))
        self.assertTrue(any('[WARNING_NOTCL]' in t and 'Press Home' in t for t in emitted(tool)))
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')

    def test_stop_during_check_stream(self):
        fake = CheckFake()
        tool = make_stream_tool(fake, check_mode=True)
        stop = {}

        def hook():
            if 'done' not in stop and sum(1 for t in fake.commands() if t.startswith('G1')) >= 3:
                stop['done'] = True
                tool.on_grbl_stop()
        fake.read_hook = hook
        tool.on_start()
        self.assertTrue(stop)
        self.assertEqual(ended_how(tool), 'stopped')
        commands = fake.commands()
        self.assertEqual(commands.count('$C'), 1)                 # no $C after the Stop
        self.assertIn(b'!', fake.written)
        self.assertTrue(fake.in_check)
        self.assertFalse(has_success(tool))
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertTrue(tool.grbl._grbl_stream_dirty)

    def test_check_errors_no_success(self):
        fake = CheckFake(replies={'T2 G1 X01': ['error:20']})
        tool = make_stream_tool(fake, source='M6\nG1 X00.000 Y0.000 F100\nT2M6 G1 X01.000 Y0.000 F100\nG1 X02.000 Y0.000 F100\n',
                                check_mode=True)
        tool.on_start()
        self.assertEqual(ended_how(tool), 'check_failed')
        self.assertFalse(has_success(tool))
        self.assertEqual(tool._stream_result['errors'], [3])
        self.assertTrue(any('[ERROR_NOTCL]' in t and '3' in t for t in emitted(tool)))
        self.assertFalse(any('M6' in command for command in fake.commands()))
        self.assertIsNone(tool.grbl._grbl_recovery)
        self.assertFalse(fake.in_check)

    def test_enter_rejected_in_check(self):
        fake = CheckFake(in_check=True)
        tool = make_stream_tool(fake, check_mode=True)
        tool.on_start()
        self.assertEqual(ended_how(tool), 'rejected')
        self.assertFalse([t for t in fake.commands() if t.startswith('G1')])
        self.assertNotIn('$C', fake.commands())
        self.assertTrue(any('GRBL is in check mode' in t for t in emitted(tool)))
        self.assertFalse(has_success(tool))
        self.assertFalse(tool.grbl._grbl_stream_dirty)
        self.assertIsNone(tool.grbl._grbl_recovery)
        self.assertIsNone(tool.grbl._grbl_op)

    def test_levelled_check_order(self):
        # GRBL refuses $# in Check: a levelled check-mode Start must read the frame before $C
        class NoHashInCheck(CheckFake):
            def _answer(self, cmd):
                if cmd == '$#' and self.in_check:
                    self._send('error:8')
                    return
                super()._answer(cmd)

        fake = NoHashInCheck()
        tool, _target = make_levelled_stream_tool(fake, check_mode=True)
        tool.on_start()
        commands = fake.commands()
        first_check = commands.index('$C')
        self.assertTrue([i for i, c in enumerate(commands) if c == '$#'])
        self.assertTrue(all(i < first_check for i, c in enumerate(commands) if c == '$#'))
        self.assertEqual(commands.count('$#'), 2)               # phase 1 and phase 2
        self.assertEqual(commands.count('$C'), 2)               # enter and exit
        self.assertEqual(len([c for c in commands if c.startswith('G01 X')]), 4)   # the job streamed
        self.assertEqual(ended_how(tool), 'check_passed')
        self.assertFalse(fake.in_check)


# ---- merged from test_grbl_stream_abort.py ----
"""The abort of a GRBL stream and the stream epoch (A5.2, A5.3)."""
import sys
import os

import unittest

import serial

from tests.test_levelling_tool import FakeGrbl, emitted
from PyQt6 import QtWidgets
from tests.grbl_stream_helpers import make_stream_tool, make_levelled_stream_tool, ended_how, has_success, gcode


class HookedPending(collections.deque):
    """The console queue of the stream worker, with a hook that runs when the reader gets a line."""

    def __init__(self, hook):
        super().__init__(maxlen=5000)
        self.hook = hook

    def append(self, text):
        super().append(text)
        self.hook(text)


class TestProgressCoalescing(unittest.TestCase):
    @staticmethod
    def console_of(tool):
        shown = []
        tool._console = lambda: MagicMock(append=lambda text: shown.extend(text.split('\n')))
        return shown

    def test_progress_is_coalesced(self):
        self.progress_updates_per_flush()
        self.pending_console_lines_are_all_shown_at_the_end()
        self.check_summary_names_the_errors_the_queue_dropped()

    def progress_updates_per_flush(self):
        # 5000 acknowledged lines: 1 progress update per flush, the last one is complete
        tool = make_stream_tool(CheckFake(), source=gcode(5000))
        tool._on_stream_progress = MagicMock()
        self.console_of(tool)
        tool.on_start()
        self.assertEqual(ended_how(tool), 'finished')
        self.assertEqual(tool._on_stream_progress.call_count, 1)
        self.assertEqual(tool._on_stream_progress.call_args.args, (5000, 5000))
        tool._flush_stream_ui()
        self.assertEqual(tool._on_stream_progress.call_count, 1)

    def test_time_label_follows_the_clock_and_the_override_without_new_progress(self):
        tool = make_stream_tool(CheckFake(), source=gcode(5))
        self.console_of(tool)
        now = [1000]
        tool._stream_clock = MagicMock(elapsed=lambda: now[0])
        tool.job_cumulative = [(10.0, 0.0, 0.0), (100.0, 0.0, 0.0)]
        tool._feed_override_pct = 100
        tool._progress_latest = (1, 2)
        tool._progress_shown = None
        tool._flush_stream_ui()
        self.assertEqual(tool.ui.time_label.setText.call_args.args[0], 'Elapsed: 00:00:01\nEstimated remaining: ≈ 00:01:30')
        now[0] = 11000          # 10 s later, the feed override at 50 %: no new line was acknowledged
        tool._feed_override_pct = 50
        tool._flush_stream_ui()
        self.assertEqual(tool.ui.time_label.setText.call_args.args[0], 'Elapsed: 00:00:11\nEstimated remaining: ≈ 00:03:00')

    def pending_console_lines_are_all_shown_at_the_end(self):
        tool = make_stream_tool(CheckFake())
        shown = self.console_of(tool)
        tool._console_pending.extend('line %d' % i for i in range(1199))
        tool._console_pending.append('error:20')
        tool._stream_result = {}
        tool._on_stream_ended('error')
        self.assertEqual(len(shown), 1200)
        self.assertEqual(shown[-1], 'error:20')
        # a new Start begins with an empty queue
        tool._console_pending.extend(['stale 1', 'stale 2'])
        tool.on_start()
        self.assertFalse([line for line in shown if line.startswith('stale')])

    def check_summary_names_the_errors_the_queue_dropped(self):
        fake = CheckFake(replies={'G1 X10.000': ['error:20'], 'G1 X7000.000': ['error:33']})
        tool = make_stream_tool(fake, source=gcode(8000), check_mode=True)
        shown = self.console_of(tool)
        tool.on_start()
        self.assertEqual(ended_how(tool), 'check_failed')
        self.assertLessEqual(len(shown), 5010)
        summary = shown[-3:]
        self.assertIn('2', summary[0])
        self.assertIn('11: error:20 - ', summary[1])
        self.assertIn('7001: error:33 - ', summary[2])


class RaisingGrbl(FakeGrbl):
    """The port raises a SerialException from the `fail_at`-th write on."""

    def __init__(self, fail_at, **kwargs):
        super().__init__(**kwargs)
        self.fail_at = fail_at
        self.count = 0

    def write(self, data):
        self.count += 1
        if self.count >= self.fail_at:
            raise serial.SerialException('gone')
        super().write(data)


def job_lines_written(fake):
    return [text for text in fake.commands() if text.startswith('G1')]


class TestStreamAbort(unittest.TestCase):
    def _error_run(self):
        # line 0 of 10 gets error:20; 5 lines (23 bytes each) are in flight
        fake = FakeGrbl(replies={'G1 X00': ['error:20']})
        tool = make_stream_tool(fake)
        tool.on_start()
        return tool, fake

    def test_normal_job_finishes(self):
        fake = FakeGrbl()
        tool = make_stream_tool(fake)
        tool.on_start()
        self.assertEqual(ended_how(tool), 'finished')
        self.assertEqual(len(job_lines_written(fake)), 10)
        self.assertTrue(has_success(tool))
        self.assertFalse(tool.grbl._grbl_stream_dirty)
        self.assertIsNone(tool.grbl._grbl_recovery)
        self.assertIsNone(tool.grbl._grbl_op)
        self.assertIsNotNone(tool.grbl._grbl_reserve('stream', motion=True))

    def test_split_arcs_start_in_the_modes_of_the_controller(self):
        fake = FakeGrbl(replies={'$G': ['[GC:G0 G54 G17 G21 G91 G94 M5 M9 T0 F0 S0]', 'ok']})
        tool = make_stream_tool(fake, source='G21\nG2 X2 Y0 I1 J0 F100\nG2 X2 Y0 I1 J0\n')
        tool.on_start()
        pieces = [text for text in fake.commands() if 'X' in text]
        self.assertGreater(len(pieces), 10)
        # G91: each arc goes 2 mm on
        total = sum(float(word[1:]) for text in pieces for word in text.split() if word[0] == 'X')
        self.assertAlmostEqual(total, 4.0, places=3)

    def test_arc_after_a_change_of_the_units_starts_at_the_converted_position(self):
        from appPlugins.Common.gcode_arcs import split_arcs
        lines, count, _index, unsplit = split_arcs(
            ['G90 G17 G94', 'G20', 'G1 X1 Y0 Z0 F10', 'G21', 'G2 X27.4 Y0 I1 J0 F100'], 'MM', 0.1)
        xs = [float(word[1:]) for text in lines[4:] for word in text.split() if word[0] == 'X']
        self.assertEqual((count, unsplit), (1, []))
        self.assertTrue(all(25.39 <= x <= 27.41 for x in xs), xs)

    def test_a_move_before_the_units_and_distance_mode_needs_the_live_modes(self):
        from appPlugins.Common.gcode_arcs import arcs_need_live_modes
        arc = ['G90', 'G3 X20 Y0 I5 J0 F100']
        self.assertTrue(arcs_need_live_modes(['G21 G17 G94', 'G0 X10 Y0 Z1'] + arc))
        self.assertFalse(arcs_need_live_modes(['G17 G94', 'G21 G90 G0 X10 Y0 Z1'] + arc))
        self.assertFalse(arcs_need_live_modes(['G0 X10 Y0 Z1', 'G1 X0']))

    def test_finished_lines_use_the_steps_per_mm_of_the_controller(self):
        from appPlugins.ToolGcodeSender import SenderGen
        from appPlugins.ToolGcodeSender.Sender import ESTIMATE_SETTINGS
        from appPlugins.Common.grbl.grbl_client import parse_grbl_setting
        report = '$100=20.000\n$101=20.000\n$102=20.000\nok\n'
        settings = {number: parse_grbl_setting(report, number) for number in ESTIMATE_SETTINGS}
        lines = ['G21 G90', 'G1 X0 F10'] + ['G1 X%.3f' % (i * .03) for i in range(1, 101)]
        # line 68 is the first one whose motion can still be in the planner or the segment buffer
        finished = SenderGen.FinishedLines(lines, 15, 6, settings).count(len(lines), 0)
        self.assertTrue(0 < finished < 68, finished)
        # no live start and no G90/G91: the controller can be in G91, no line counts as a move
        self.assertEqual(SenderGen.FinishedLines(['G21'] + lines[1:], 15, 6, settings).count(len(lines) - 1, 0), 0)
        # an unknown resolution gives no move: no line is marked
        self.assertEqual(SenderGen.FinishedLines(lines, 15, 6, {}).count(len(lines), 0), 0)
        for tail in (['X10 0', 'X100'] * 30, ['G91', 'M30'] + ['X100'] * 60):
            lines = ['G21 G90', 'G1 X100 F600'] + tail
            self.assertEqual(SenderGen.FinishedLines(lines, 15, 6, settings).count(len(lines), 0), 0)

    def test_an_option_changed_in_the_start_dialog_sends_no_job(self):
        fake = FakeGrbl()
        tool = make_stream_tool(fake, source='G21\n' + gcode(3))

        def dialog(*_args, **_kwargs):
            tool.app.options['tools_grbl_m6_policy'] = 'send'
            return 1
        tool._choose_start_line = dialog
        tool.on_start()
        self.assertEqual(job_lines_written(fake), [])
        self.assertIsNone(tool.grbl._grbl_op)
        # after the launch, in the last moment before the first line: the same
        for change in (lambda tool: tool._on_start_option_toggled(),
                       lambda tool: tool.app.options.update(tools_grbl_arc_mode='send')):
            fake = FakeGrbl()
            tool = make_stream_tool(fake, source='G21\n' + gcode(3))
            tool._start_stream_thread = lambda fn: (change(tool), fn())
            tool.on_start()
            self.assertEqual(job_lines_written(fake), [])
            self.assertIsNone(tool.grbl._grbl_op)
            self.assertIsNone(tool.grbl._grbl_recovery)

    def test_a_program_without_units_asks_when_the_controller_has_other_units(self):
        for answer in (False, True):
            with self.subTest(answer=answer):
                fake = FakeGrbl()
                fake.units_word = 'G20'
                tool = make_stream_tool(fake, source='G90 G17 G94\nG1 X0 Y0 Z1 F100\nG1 X10 Y5\n')
                with patch('appPlugins.ToolGcodeSender.Sender.FCMessageBox') as box:
                    dialog = box.return_value
                    yes, no = object(), object()
                    dialog.addButton.side_effect = [yes, no]
                    dialog.clickedButton.return_value = yes if answer else no
                    tool.on_start()
                self.assertIs(dialog.setDefaultButton.call_args.args[0], no)
                self.assertIn('254 x 127', dialog.setInformativeText.call_args.args[0])
                self.assertEqual(len(job_lines_written(fake)), 2 if answer else 0)

    def test_a_plate_on_the_board_refuses_the_start(self):
        fake = FakeGrbl()
        tool = make_stream_tool(fake, source='G21\n' + gcode(3))
        state = ['needs_removal']
        tool.__dict__['toolchange'] = SimpleNamespace(state=lambda: state[0])
        tool.on_start()
        self.assertEqual(fake.written, [])
        self.assertIsNotNone(tool.action_allowed('macro'))
        self.assertIsNone(tool.action_allowed('stop'))
        # the measurement was discarded: the plate is still there, so the user is asked
        state[0] = 'off'
        tool._plate_on_board = True
        with patch('appPlugins.ToolGcodeSender.Sender.ask_beside_stop', side_effect=[False, True]):
            tool.on_start()
            self.assertEqual(fake.written, [])
            tool.on_start()
        self.assertEqual(len(job_lines_written(fake)), 3)

    def test_an_external_owner_in_the_job_stops_the_lines(self):
        fake = FakeGrbl()
        tool = make_stream_tool(fake, source='G21\n' + gcode(30))

        def pendant():
            if len(job_lines_written(fake)) >= 3:
                tool.grbl._grbl_mpg_owned = True
        fake.read_hook = pendant
        tool.on_start()
        self.assertEqual(ended_how(tool), 'error')
        self.assertLess(len(job_lines_written(fake)), 30)
        self.assertIn('External', str(tool.app.inform.emit.call_args_list) +
                      str(tool.ui.status_strip.set_recovery.call_args_list))

    def test_a_hold_that_the_port_did_not_take_needs_a_reset(self):
        class ShortWrite(FakeGrbl):
            def write(self, data):
                return 0
        tool = make_stream_tool(ShortWrite())
        self.assertIsNotNone(tool.grbl._grbl_reserve('command', motion=True))
        self.assertFalse(tool._grbl_realtime(b'!'))
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')

    def test_a_newer_report_beats_an_older_idle(self):
        fake = FakeGrbl(replies={'?': ['<Idle|MPos:0,0,0|FS:0,0>', '<Run|MPos:1,0,0|FS:10,0>']})
        tool = make_stream_tool(fake)
        op = tool.grbl._grbl_reserve('frame')
        self.assertIn('<Run', tool.grbl._grbl_query_status(op, timeout=0.3))

    def test_the_late_end_of_an_older_job_does_not_touch_the_new_one(self):
        from appPlugins.ToolGcodeSender.Sender import _StreamEnd
        tool = make_stream_tool(FakeGrbl())
        tool._stream_job = object()
        tool._on_stream_ended(_StreamEnd('finished', object(), {'done': 3}))
        self.assertFalse(has_success(tool))
        tool.ui.progress_bar.setValue.assert_not_called()

    def test_the_last_profile_check_runs_off_the_gui_thread(self):
        import threading
        tool = make_stream_tool(FakeGrbl())
        op = tool.grbl._grbl_reserve('stream', motion=True)
        seen, prepared, launched = [], [], []
        tool.live_setup_changed = lambda *args: seen.append(threading.current_thread()) or True
        tool._stream_setup_key = 'k0'
        tool.restart_prepared_sig = MagicMock()
        tool.restart_prepared_sig.emit.side_effect = prepared.append

        def run_in_thread(task):
            thread = threading.Thread(target=task['fcn'])
            thread.start()
            thread.join()
        tool.app.worker_task.emit.side_effect = run_in_thread
        target = tool._target()
        context = SimpleNamespace(op=op, target=target, source=tool._job_text(target), seq=tool.grbl._start_seq,
                                  generation=tool.grbl._grbl_safety_generation, profile=object(), resume=None)
        tool._verify_live_setup(context, lambda: launched.append(1))
        self.assertEqual(len(seen), 1)
        self.assertIsNot(seen[0], threading.main_thread())
        tool._on_restart_prepared(prepared[0])
        self.assertEqual(launched, [])
        self.assertIsNone(tool.grbl._grbl_op)

    def test_a_silent_link_shows_an_unknown_state(self):
        from appPlugins.Common.grbl.grbl_client import STATUS_POLL
        tool = make_stream_tool(FakeGrbl())
        tool._plugin_active = True
        tool.grbl._controller_state_time = time.monotonic() - 6.0
        # homing answers no status request: its silence is no fault, also not in the moment after it
        tool.grbl._grbl_op = SimpleNamespace(name='home', motion=True)
        tool._poll_idle_status()
        tool.grbl._grbl_op = SimpleNamespace(name='poll', motion=False)
        tool._show_stale_link()
        tool.ui.status_label.setText.assert_not_called()
        tool._link_watch_from = float('-inf')
        tool.grbl._grbl_op = SimpleNamespace(name=STATUS_POLL, motion=False)     # no new poll
        tool._poll_idle_status()
        self.assertIn('unknown', tool.ui.status_label.setText.call_args.args[0])
        self.assertEqual(tool.ui.status_strip.set_position.call_args.args[0], None)

    def test_a_new_ecut_reference_retires_the_map_and_the_camera_session(self):
        tool, _target = make_levelled_stream_tool(FakeGrbl())
        session = tool.__dict__.get('_camera_session_id', 0)
        # the error of one axis does not bring the old reference of the others back
        tool._on_ecut_motion_result((tool.grbl.grbl_ser_port, None, 'reference', None, 'axis 2'))
        self.assertGreater(tool._camera_session_id, session)
        self.assertFalse(tool.levelling.al_heights_valid)

    def test_an_ecut_fault_stops_the_job_and_is_not_called_a_hard_limit(self):
        for reply in ('ALARM:1', 'error:9'):
            fake = FakeGrbl(replies={'G1 X03': [reply]})
            fake.prepare_program = MagicMock()
            tool = make_stream_tool(fake, source='G21\n' + gcode(6))
            tool.on_start()
            self.assertFalse(has_success(tool))
            self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
            self.assertNotIn('Hard limit', ' '.join(emitted(tool)))

    def test_error_latches(self):
        tool, fake = self._error_run()
        self.assertEqual(ended_how(tool), 'error')
        self.assertEqual(len(job_lines_written(fake)), 5)
        self.assertIn(b'!', fake.written)
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertTrue(tool.grbl._grbl_stream_dirty)
        self.assertIsNone(tool.grbl._grbl_op)
        self.assertIsNone(tool.grbl._grbl_reserve('stream', motion=True))
        self.assertFalse(has_success(tool))

    def test_port_exception_latches(self):
        # write 1 is the status query, writes 2 and 3 are job lines, write 4 raises
        fake = RaisingGrbl(4)
        tool = make_stream_tool(fake, source='G21\n' + gcode(10))
        at_release = {}
        real_release = tool.grbl._grbl_release

        def release(op):
            at_release['recovery'] = tool.grbl._grbl_recovery
            at_release['failed'] = op.failed
            real_release(op)
        tool.grbl._grbl_release = release
        tool.on_start()
        self.assertEqual(ended_how(tool), 'port_error')
        self.assertEqual(at_release, {'recovery': 'needs_reset', 'failed': True})
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertIsNone(tool.grbl._grbl_reserve('stream', motion=True))
        self.assertFalse(has_success(tool))

    def test_old_ok_not_consumed(self):
        tool, fake = self._error_run()
        self.assertGreaterEqual(len(fake.rx), 3)       # the ok of the lines in flight are still there
        before = list(fake.written)
        self.assertIsNone(tool.grbl._grbl_reserve('param'))
        self.assertEqual(fake.written, before)
        self.assertTrue(any('lines of the stopped job' in text for text in emitted(tool)))

    def test_home_is_permitted_after_a_job_error_and_reset(self):
        with self.subTest('the reset clears the dirty stream'):
            tool, fake = self._error_run()
            self.assertTrue(tool.grbl._grbl_stream_dirty)
            tool.on_grbl_reset()
            # the reset worker (inline here) reads the banner that the fake sends for the reset byte
            self.assertFalse(tool.grbl._grbl_stream_dirty)
            self.assertFalse(tool.grbl._grbl_reset_pending)
            self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')
        with self.subTest('home is then permitted'):
            # the last report of the job said Run; after the reset GRBL is in Alarm (homing lock)
            tool, fake = self._error_run()
            self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
            tool.status_report_sig.emit.side_effect = tool._on_status_report
            tool._on_status_report({'state': 'Run', 'mpos': (1.0, 0.0, 0.0)})
            fake.state = 'Alarm'
            tool.on_grbl_reset()
            self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')
            self.assertIn('Alarm', tool.ui.status_label.setText.call_args.args[0])
            self.assertIsNotNone(tool.grbl._grbl_reserve('home', motion=True, allow_in_recovery=True))

    def test_reset_during_final_wait_kept(self):
        fake = FakeGrbl()
        tool = make_stream_tool(fake)
        state = {'all_acknowledged': False, 'reset': False}
        real_query = tool.grbl._grbl_query_status

        def query(op, *args, **kwargs):
            # the final wait for Idle: the user presses Reset here
            latest = tool._progress_latest
            state['all_acknowledged'] = latest is not None and tool._progress_acked == latest[1]
            if state['all_acknowledged'] and not state['reset']:
                state['reset'] = True
                state['generation'] = tool.grbl._grbl_safety_generation + 1
                tool._reset_now()
            return real_query(op, *args, **kwargs)
        tool.grbl._grbl_query_status = query
        tool.on_start()
        self.assertTrue(state['reset'])
        self.assertEqual(ended_how(tool), 'stopped')
        self.assertTrue(tool.grbl._grbl_reset_pending)
        self.assertEqual(tool.grbl._grbl_safety_generation, state['generation'])
        self.assertTrue(tool.grbl._grbl_stream_dirty)
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertFalse(has_success(tool))

    def test_long_line_is_refused_before_start(self):
        # a line that the corrections made too long reaches the stream start: nothing is written, no latch
        fake = FakeGrbl()
        tool = make_stream_tool(fake)
        op = tool.grbl._grbl_reserve('stream', motion=True)
        long_line = 'G1 X1.0 ' + 'Y1.0 ' * 20
        self.assertGreater(len(long_line), 80)
        how = tool._grbl_stream_run(op, ['G21', long_line], [1, 2], False, 0.02)
        self.assertEqual(how, 'rejected')
        self.assertEqual(fake.written, [])
        self.assertFalse(tool.grbl._grbl_stream_dirty)
        self.assertIsNone(tool.grbl._grbl_recovery)
        self.assertTrue(any('Line 2' in text for text in emitted(tool)))
        how = tool._grbl_stream_run(op, ['G21', 'G1 X１'], [1, 2], False, 0.02)
        self.assertEqual(how, 'rejected')
        self.assertEqual(fake.written, [])
        # the restart: the profile corrected preamble + resumed part is checked as well
        how = tool._grbl_stream_run(op, ['G21'], [1], False, 0.02, restart=(['G21'], 1, [long_line]))
        self.assertEqual(how, 'rejected')
        self.assertEqual(fake.written, [])
        self.assertIsNone(tool.grbl._grbl_recovery)

    def test_split_arc_that_gets_too_long_is_refused_in_prepare(self):
        from appPlugins.ToolGcodeSender import SenderGen
        long_line = 'G1 X1.0 ' + 'Y1.0 ' * 20
        inputs = SenderGen._StartInputs(
            op=None, target=None, source='G21\nG2 X1 Y1 I1 J0\n', check_mode=False, autolevel=False,
            arc_mode='split', arc_segment=0.5, units='MM', decimals=4, profile=None, poll_ms=20, seq=0, generation=0)
        with patch.object(SenderGen, 'split_arcs', return_value=(['G21', long_line], 1, [0, 1], [])):
            prepared = SenderGen.prepare_job(inputs, None)
        self.assertIsNotNone(prepared.error)
        self.assertEqual(prepared.lines, [])


# ---- merged from test_grbl_restart.py ----
"""Restart uses the preceding program position, never the selected move's endpoint."""
import os
import sys

import unittest
from unittest.mock import MagicMock

from appPlugins.ToolGcodeSender import SenderGen


PROGRAM = ['G21 G94 G49 M9', 'G90', 'G17', 'G54', 'F100', 'M3 S12000', 'G0 Z3',
           'G0 X1 Y2', 'G1 Z-0.2', 'G2 X5 Y2 I2 J0', 'M5', 'M2']


class TestRestartPreamble(unittest.TestCase):

    def preamble(self, lines=PROGRAM, start=10, travel=3, units='MM'):
        return SenderGen.restart_preamble(lines, start, travel, units)[0]

    def test_restart_plunge_requires_a_feed_in_units_per_minute(self):
        lines = ['G21 G90 G17 G94', 'M3 S12000', 'G0 X1 Y2 Z3', 'G1 Z-0.2', 'X5']
        for mode in (93, 95, 94):
            initial = SenderGen.JobStart(pos=(3, 4, 5), units='MM', dist=90, motion=0, feed_mode=mode,
                                         plane=17, wcs=54, feed=2300, spindle=5, speed=0, coolant=())
            with self.subTest(mode=mode):
                if mode != 94:
                    with self.assertRaisesRegex(ValueError, 'feed'):
                        SenderGen.restart_preamble(lines, 5, 5, 'MM', initial=initial, confirmed_tlo=0)
                else:
                    out, _tail = SenderGen.restart_preamble(lines, 5, 5, 'MM', initial=initial, confirmed_tlo=0)
                    self.assertIn('G1 Z-0.2000 F2300.0000', out)

    def test_restart_incremental_intermediate_moves_require_fixed_axes(self):
        initial = SenderGen.JobStart(pos=(3, 4, 5), units='MM', dist=90, motion=0, feed_mode=94,
                                     plane=17, wcs=54, feed=None, spindle=5, speed=0, coolant=())
        for move in ('G91 G28 X10', 'G91 G30 X0 Y-2', 'G0 X1 Y2\nG91 G28 A10', 'G0 X1 Y2\nG91 G0 A1'):
            lines = ['G90 G0 Z5', 'M3 S500'] + move.splitlines()
            with self.subTest(move=move), self.assertRaisesRegex(ValueError, 'G91'):
                SenderGen.restart_preamble(lines, 2, 3, 'MM', initial=initial, confirmed_tlo=0)

        lines = ['G90 G0 Z5', 'M3 S500', 'G91 G0 Z1', 'G28 X0 Z2', 'G30 Y0 A0']
        self.assertEqual(SenderGen.restart_preamble(lines, 2, 3, 'MM', initial=initial, confirmed_tlo=0)[1],
                         lines[1:])

    def test_clearance_xy_spindle_plunge_then_restore_arc_mode(self):
        result = self.preamble()
        lift = result.index('G0 Z3.0000')
        xy = result.index('G0 X1.0000 Y2.0000')
        spindle = result.index('M3 S12000.0000')
        plunge = result.index('G1 Z-0.2000 F100.0000')
        self.assertLess(lift, xy)
        self.assertLess(xy, spindle)
        self.assertLess(spindle, plunge)
        self.assertEqual(result[-1], 'G1')
        self.assertNotIn(PROGRAM[9], result)
        self.assertNotIn('M2', result)

    def test_optional_stop_and_block_delete(self):
        for enabled in (False, True):
            self.assertEqual(SenderGen.clean_lines_numbered('G0 X10 M1 0', optional_stop=enabled),
                             [(1, 'G0 X10 M1 0')])
        text = '/G1 X1\nM1\nG1 X2 M1'
        numbered = SenderGen.clean_lines_numbered(text, optional_stop=False, block_delete=True)
        self.assertEqual(numbered, [(3, 'G1 X2')])
        numbered = SenderGen.clean_lines_numbered(text, optional_stop=True, block_delete=False)
        self.assertEqual(numbered, [(1, 'G1 X1'), (2, 'M0'), (3, 'G1 X2 M0')])
        # compact blocks: the M word follows a number
        compact = 'N10M1\nG1X2M01\nG1X3'
        self.assertEqual(SenderGen.clean_lines_numbered(compact, optional_stop=True),
                         [(1, 'N10M0'), (2, 'G1X2M0'), (3, 'G1X3')])
        self.assertEqual(SenderGen.clean_lines_numbered(compact, optional_stop=False), [(1, 'N10'), (2, 'G1X2'), (3, 'G1X3')])

    def start_inputs(self, source, **kwargs):
        return SenderGen._StartInputs(
            op=None, target=None, source=source, check_mode=False, autolevel=False, arc_mode='off', arc_segment=0.5,
            units='MM', decimals=4, profile=None, poll_ms=20, seq=0, generation=0, **kwargs)

    def test_m6_skip_policy_removes_compact_m6_words(self):
        source = 'G1X2\nT2M0 6\nM06\nm6\nN10M6 T3\nG1X3'
        prepared = SenderGen.prepare_job(self.start_inputs(source, m6_policy='skip'), None)
        self.assertEqual(prepared.lines, ['G1X2', 'T2', 'N10 T3', 'G1X3'])

    def test_text_of_other_cam_programs_makes_clean_lines_or_a_clear_refusal(self):
        # a TAB and a no-break space are white space; a nested comment goes as a whole; a program-name line goes
        source = '%O1234\nG1\tX1 Y2\nG1 X1 (a (b) c) Y2 ; d (e\n%'
        prepared = SenderGen.prepare_job(self.start_inputs(source), None)
        self.assertIsNone(prepared.error)
        self.assertEqual(prepared.lines, ['G1 X1 Y2', 'G1 X1  Y2'])
        for broken in ('G1 X1 (open Y2', 'G1 X1 ) Y2', '%G1 X1'):
            with self.subTest(broken):
                prepared = SenderGen.prepare_job(self.start_inputs('G0 Z1\n' + broken), None)
                self.assertEqual(prepared.lines, [])
                self.assertIn('2', prepared.error)

    def test_split_refuses_ambiguous_blocks_at_source_line_without_profile(self):
        from dataclasses import replace

        source = '(header)\nG21 G90 G17 G94\nG0 X0 Y0 Z1\n'
        for block in ('G2 X200 X10 Y0 I5 F100', 'G3 G2 X10 Y0 I5 F100', 'G0 A1 A2', 'T1 T2',
                      'G2 X10 Y0 I5 F100 G4 G53'):
            with self.subTest(block=block):
                inputs = replace(self.start_inputs(source + block), arc_mode='split')
                prepared = SenderGen.prepare_job(inputs, None)
                self.assertEqual(prepared.lines, [])
                self.assertIn('4', prepared.error)
        inputs = replace(self.start_inputs(source + 'M3 M8\nG2 X10 Y0 I5 F100\nG53 G0 X0'), arc_mode='split')
        prepared = SenderGen.prepare_job(inputs, None)
        self.assertIsNone(prepared.error)
        self.assertEqual(prepared.split_count, 1)

    def test_split_chord_tool_edge_enters_exclusion_clear_of_the_arc(self):
        from dataclasses import replace
        from appCommon.machine_profile.output import setup_from_profile, prepare_output, has_reject
        from appCommon.machine_profile.profile import MachineProfile
        from appCommon.machine_profile.records import Purpose

        profile = MachineProfile(name='mill', bed_x=100, bed_y=100, end=(10, 20, 0), exclusions=[
            dict(name='clamp', polygon=[(10.15, 19.1), (12, 19.1), (12, 19.2), (10.15, 19.2)],
                 strategy='forbid', over_z=None)])
        setup = setup_from_profile(profile, 'grbl', 'mm')

        def compute(text, target, profile, op, line_map):
            out, result = prepare_output(text, Purpose.STREAM, setup, profile, line_map=line_map)
            return SenderGen._ProfileOutcome(out=out, result=result, setup=setup)

        source = '(Tool diameter: 0.2 MM)\nG21 G90 G17 G94 G91.1\nG0 X10 Y20 Z0\nG3 X30 Y20 I10 F90'
        inputs = replace(self.start_inputs(source), profile=profile, arc_segment=2)
        self.assertFalse(has_reject(SenderGen.prepare_job(inputs, compute).profile.result))
        split = SenderGen.prepare_job(replace(inputs, arc_mode='split'), compute)
        self.assertEqual([(v.line, v.area) for v in split.profile.result.violations if v.severity == 'reject'],
                         [(4, 'clamp')])

    def test_block_delete_applies_before_the_profile_check(self):
        seen = []

        def compute(text, target, profile, op, line_map):
            seen.append(text)
            return SenderGen._ProfileOutcome(out=text)

        inputs = self.start_inputs('/G0 X500\nG1 X1', block_delete=True)
        from dataclasses import replace
        inputs = replace(inputs, profile=object())
        prepared = SenderGen.prepare_job(inputs, compute)
        self.assertNotIn('X500', seen[0])
        self.assertEqual((prepared.lines, prepared.numbers), (['G1 X1'], [2]))

    def test_restart_preamble_dwells_after_spindle_start(self):
        on = [line.replace('S12000', 'S10000') for line in PROGRAM]
        result = SenderGen.restart_preamble(on, 10, 3, 'MM', 4, 3.0)[0]
        dwell = result.index('G4 P3')
        self.assertEqual(result[dwell - 1], 'M3 S10000.0000')
        self.assertLess(dwell, result.index('G1 Z-0.2000 F100.0000'))
        self.assertIn('G4 P1.5', SenderGen.restart_preamble(on, 10, 3, 'MM', 4, 1.5)[0])
        off = ['M5' if line.startswith('M3') else line for line in PROGRAM]
        self.assertFalse([s for s in SenderGen.restart_preamble(off, 10, 3, 'MM', 4, 3.0)[0] if s.startswith('G4 ')])

    def test_restart_preamble_with_a_axis(self):
        program = ['G21 G94 G17 G54 G49 M5 M9', 'G90', 'G1 X1 Y0 Z5 A90 F100', 'G1 X2 A10']
        out = SenderGen.restart_preamble(program, 4, 3, 'MM', 4)[0]
        self.assertIn('G0 X1.0000 Y0.0000 A90.0000', out)
        # the A position is in degrees: no inch conversion
        out = SenderGen.restart_preamble(['G20 G94 G17 G54 G49 M5 M9', 'G90', 'G1 X1 Y0 Z1 A90 F10', 'G1 X2'], 4, 0.1, 'IN', 4)[0]
        self.assertIn('G0 X1.0000 Y0.0000 A90.0000', out)
        out = SenderGen.restart_preamble(['G21 G94 G17 G54 G49 M5 M9', 'G90', 'G1 X1 Y0 Z5 F100', 'G1 X2'], 4, 3, 'MM', 4)[0]
        self.assertIn('G0 X1.0000 Y0.0000', out)
        # an A word whose position is not known (incremental from unknown) refuses
        with self.assertRaises(ValueError):
            SenderGen.restart_preamble(['G21', 'G91', 'G1 X1 A5 F100', 'G90', 'G1 X2 Y0 Z5'], 5, 3, 'MM', 4)

    def test_incremental_and_implicit_moves_reconstruct_the_preceding_position(self):
        lines = PROGRAM[:9] + ['G91', 'G1 X2 Y3 Z-0.1', 'X1', 'X2']
        result = self.preamble(lines, len(lines))
        self.assertIn('G0 X4.0000 Y5.0000', result)
        self.assertIn('G1 Z-0.3000 F100.0000', result)
        self.assertEqual(result[-2:], ['G91', 'G1'])

    def test_modal_arc_is_restored_after_the_synthetic_linear_plunge(self):
        result = self.preamble(PROGRAM[:10] + ['X1 Y2 I-2 J0'], 11)
        self.assertIn('G0 X5.0000 Y2.0000', result)
        self.assertNotIn('G2', result)

    def test_beginning_does_not_require_a_position_or_travel_height(self):
        self.assertEqual(self.preamble(['G1 X1'], 1, None), [])

    def test_unknown_position_and_invalid_reentry_are_refused(self):
        cases = [(['G21', 'G90', 'G1 X1', 'G1 X2'], 4),
                 (['G21', 'G1 X1 Y2 Z3 F100', 'G1 X2'], 3),
                 (['G90', 'G1 X1 Y2 Z3 F100', 'G1 X2'], 3),
                 (PROGRAM[:9] + ['G92 X0', 'G1 X2'], 11),
                 (PROGRAM[:9] + ['G38.2 Z-3 F50', 'G1 X2'], 11),
                 (PROGRAM[:9] + ['M6 T2', 'G1 X2'], 11),
                 (PROGRAM[:9] + ['M2', 'G1 X2'], 11),
                 (PROGRAM[:9] + ['$H', 'G1 X2'], 11)]
        for lines, start in cases:
            with self.subTest(lines=lines):
                with self.assertRaises(ValueError):
                    self.preamble(lines, start)
        for start, travel in ((0, 3), (13, 3), (10, float('nan')), (10, -1)):
            with self.subTest(start=start, travel=travel):
                with self.assertRaises(ValueError):
                    self.preamble(start=start, travel=travel)
        with self.subTest('undeclared work frame'):
            lines = [s for s in PROGRAM if s != 'G54']
            with self.assertRaises(ValueError):
                self.preamble(lines, 9)

    def test_spindle_and_coolant_use_final_state_without_replaying_stops(self):
        lines = PROGRAM[:9] + ['M5', 'M3 S9000', 'M8', 'M9', 'M7', 'G1 X2']
        result = self.preamble(lines, len(lines))
        self.assertEqual([s for s in result if s.startswith('M3')], ['M3 S9000.0000'])
        self.assertNotIn('M8', result)
        self.assertIn('M7', result)

    def test_units_change_converts_travel_height_feed_and_tool_length_offset(self):
        with self.subTest('travel height and modal feed'):
            lines = PROGRAM[:9] + ['G20', 'G0 X1 Y2 Z0.1', 'G1 X2']
            result = self.preamble(lines, len(lines), 25.4)
            self.assertIn('G20', result)
            self.assertIn('G0 Z1.0000', result)
            self.assertIn('G1 Z0.1000 F3.9370', result)
        with self.subTest('tool length offset'):
            lines = PROGRAM[:9] + ['G43.1 Z25.4', 'G20', 'G0 X1 Y2 Z0.1', 'G1 X2']
            result = self.preamble(lines, len(lines), 25.4)
            self.assertIn('G43.1 Z1.0000', result)

    def test_first_cut_can_supply_its_own_feed_when_no_reentry_plunge_is_needed(self):
        lines = ['G21 G94 G17 G54 G49 M9', 'G90', 'M3 S12000', 'G0 X1 Y2 Z3', 'G1 Z-0.2 F100']
        result = self.preamble(lines, len(lines))
        self.assertIn('G0 X1.0000 Y2.0000', result)
        self.assertFalse(any(s.startswith('G1 Z') for s in result))
        self.assertEqual(result[-1], 'G0')


class TestStartDialog(unittest.TestCase):

    def test_new_height_map_and_start_dialog_return_the_selected_line_or_none(self):
        from PyQt6 import QtCore, QtWidgets
        from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
        from tests.grbl_stream_helpers import CheckFake, make_stream_tool
        with self.subTest('new height map offers only beginning and can cancel'):
            tool = make_stream_tool(CheckFake())
            tool.app.ui = QtWidgets.QMainWindow()
            self.addCleanup(tool.app.ui.deleteLater)
            observed = []
            for accepted in (True, False):
                def finish():
                    dialog = QtWidgets.QApplication.activeModalWidget()
                    observed.append(dialog.start_radio.isEnabled())
                    observed.append(dialog.line_entry.isVisible())
                    dialog.accept() if accepted else dialog.reject()

                QtCore.QTimer.singleShot(0, finish)
                result = ToolGCodeSender._choose_start_line(tool, 10, beginning_only=True)
                self.assertEqual(result, 1 if accepted else None)
            self.assertEqual(observed, [False, False, False, False])
        with self.subTest('ok and cancel'):
            tool = make_stream_tool(CheckFake())
            tool.app.ui = QtWidgets.QMainWindow()
            self.addCleanup(tool.app.ui.deleteLater)
            for choice, expected in (('beginning', 1), ('line', 7), ('cancel', None)):
                def finish(choice=choice):
                    dialog = QtWidgets.QApplication.activeModalWidget()
                    if choice == 'cancel':
                        dialog.reject()
                    else:
                        dialog.start_radio.set_value(choice)
                        dialog.line_entry.set_value(7)
                        dialog.accept()

                QtCore.QTimer.singleShot(0, finish)
                self.assertEqual(ToolGCodeSender._choose_start_line(tool, 10), expected)


    def test_start_dialog_says_what_happens_to_the_tool_changes(self):
        from PyQt6 import QtCore, QtWidgets
        from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
        from tests.grbl_stream_helpers import CheckFake, make_stream_tool
        for policy, source, expected in (('skip', 'G1 X1\nT2 M6\nG1 X2', 'removed'),
                                         ('send', 'G1 X1\nT2 M6\nG1 X2', 'sent'),
                                         ('skip', 'G1 X1\nG1 X2', None)):
            with self.subTest(policy=policy, expected=expected):
                tool = make_stream_tool(CheckFake(), source)
                tool.app.options['tools_grbl_m6_policy'] = policy
                tool.app.ui = QtWidgets.QMainWindow()
                self.addCleanup(tool.app.ui.deleteLater)
                texts = []

                def finish():
                    dialog = QtWidgets.QApplication.activeModalWidget()
                    texts.extend(label.text() for label in dialog.findChildren(QtWidgets.QLabel))
                    dialog.reject()

                QtCore.QTimer.singleShot(0, finish)
                ToolGCodeSender._choose_start_line(tool, 3)
                notes = [text for text in texts if 'M6' in text]
                if expected is None:
                    self.assertEqual(notes, [])
                else:
                    self.assertEqual(len(notes), 1)
                    self.assertIn(expected, notes[0])

class TestSenderRestart(unittest.TestCase):

    def make_tool(self, start=10, check_mode=False):
        from tests.grbl_stream_helpers import CheckFake, make_stream_tool
        fake = CheckFake()
        tool = make_stream_tool(fake, '\n'.join(PROGRAM), check_mode=check_mode)
        tool.app.options['tools_grbl_arc_mode'] = 'send'
        tool._target().z_move = 3
        tool._choose_start_line = MagicMock(return_value=start)
        return tool, fake

    def test_restart_streams_preamble_and_selected_arc_with_original_console_numbering(self):
        from PyQt6 import QtWidgets
        from appPlugins.ToolGcodeSender.Sender import GrblConsole
        tool, fake = self.make_tool()
        dock = QtWidgets.QDockWidget()
        console = GrblConsole(tool)
        dock.setWidget(console)
        self.addCleanup(dock.deleteLater)
        tool.app.ui.grbl_console_dock = dock
        tool.stream_progress_sig.emit.side_effect = tool._on_stream_progress
        tool.on_start()
        commands = fake.commands()
        self.assertNotIn('G0 X1 Y2', commands)
        self.assertIn('G0 X1.0000 Y2.0000', commands)
        self.assertLess(commands.index('G1 Z-0.2000 F100.0000'), commands.index(PROGRAM[9]))
        self.assertEqual(commands.count(PROGRAM[9]), 1)
        self.assertEqual(console.program_view.toPlainText().splitlines(), PROGRAM)
        self.assertEqual(tool._stream_result['done'], len(PROGRAM))
        self.assertEqual(console._acknowledged, len(PROGRAM))

    def restart_with_profile_dialog(self, change_during_dialog):
        """A restart with a machine profile whose check dialog (stubbed) can change the controller setup."""
        from types import SimpleNamespace
        tool, fake = self.make_tool()
        state = {'key': 'k0'}

        calls = []

        def accept_check(profile, result):
            calls.append(result)
            # the 1st is the check of the job, the 2nd the final check of the restart
            if change_during_dialog and len(calls) == 2:
                state['key'] = 'k1'
            return True

        tool._accept_check = accept_check
        # Match the fake controller's metric reports and zero tool length offset.
        setup = SimpleNamespace(report_inches=False, tlo=0.0)
        tool._profile_compute = lambda text, *args, **kwargs: SimpleNamespace(
            setup_key='k0', setup=setup, refused=None, out=text, result=None)
        tool.live_setup_changed = lambda old, op, profile, dialect=None: state['key'] != old
        with patch('appPlugins.ToolGcodeSender.Sender.active_profile_of', return_value=SimpleNamespace(name='P', rapid_max=1000.0)):
            tool.on_start()
        return tool, fake

    def test_restart_refuses_a_setup_that_changed_during_the_final_dialog(self):
        tool, fake = self.restart_with_profile_dialog(True)
        self.assertTrue(all(cmd in ('?', '$$', '$G', '$#') for cmd in fake.commands()))
        self.assertIsNone(tool.grbl._grbl_op)
        self.assertIn('Press Start again', str(tool.app.inform.emit.call_args_list[-1]))
        tool, fake = self.restart_with_profile_dialog(False)
        self.assertIn('G0 X1.0000 Y2.0000', fake.commands())

    def test_restart_of_the_default_header_takes_the_missing_modes_from_the_controller(self):
        from tests.grbl_stream_helpers import ended_how
        # the header of the default GRBL preprocessor: no WCS, TLO, spindle or coolant word before the line
        program = ['G21 G90 G17 G94', 'F100', 'M3 S12000', 'G0 Z3', 'G0 X1 Y2', 'G1 Z-0.2', 'G1 X5', 'M5', 'M2']
        for modal, started in (('[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]', True),
                               ('[GC:G0 G17 G21 G90 G94 M5 M9 T0 F0 S0]', False)):
            with self.subTest(started=started):
                tool, fake = self.make_tool(7)
                fake.replies['$G'] = [modal, 'ok']
                tool._target().source_file = '\n'.join(program)
                tool.on_start()
                commands = fake.commands()
                if started:
                    self.assertEqual(ended_how(tool), 'finished')
                    self.assertIn('G54', commands)
                    self.assertLess(commands.index('G0 X1.0000 Y2.0000'), commands.index('G1 Z-0.2000 F100.0000'))
                else:
                    # the WCS is in neither the job nor the controller report: refused, only the reads written
                    self.assertTrue(all(cmd in ('?', '$$', '$G', '$#') for cmd in commands))
                    self.assertIn('ERROR', str(tool.app.inform.emit.call_args_list[-1]))

    def test_restart_above_the_clearance_moves_xy_before_z_and_never_uses_the_cutting_feed_to_plunge(self):
        cases = (
            # (status report, $# TLO) of a tool above the clearance, in the work frame of the preamble
            ('<Idle|MPos:50.000,60.000,20.000|FS:0,0>', '[TLO:0.000]'),
            # the preamble writes G49: the live Z -5 is Z 5 after it
            ('<Idle|MPos:50.000,60.000,5.000|FS:0,0>', '[TLO:10.000]'),
        )
        for report, tlo in cases:
            with self.subTest(report=report):
                tool, fake = self.make_tool()
                fake.replies['?'] = [report]
                fake.replies['$#'] = ['[G54:0,0,0]', '[G92:0,0,0]', tlo, 'ok']
                tool.on_start()
                commands = fake.commands()
                self.assertLess(commands.index('G0 X1.0000 Y2.0000'), commands.index('G0 Z3.0000'))
        with self.subTest('plunge feed, then the modal feed again'):
            lines = PROGRAM[:8] + ['G1 Z-1 F60', 'G1 X10 F300', 'G1 Y10']
            out = SenderGen.restart_preamble(lines, len(lines), 3, 'MM')[0]
            self.assertEqual(out[out.index('G1 Z-1.0000 F60.0000') + 1], 'F300.0000')

    def test_restart_of_a_relative_program_without_a_program_start_position_is_refused(self):
        tool, fake = self.make_tool(3)
        tool._target().source_file = 'G21 G90 G17 G94\nG0 Z3\nM3 S12000\nG0 X1 Y2\nG91 G1 X5 F100'
        tool.on_start()
        self.assertIn('G91 G1 X5 F100', fake.commands())

        for start in (3, 4):
            tool, fake = self.make_tool(start)
            tool._target().source_file = 'G21 G90 G17 G94\nG0 Z3\nM3 S12000\nG91 G1 X5 F100\nZ-3.1 F10'
            tool.on_start()
            self.assertTrue(all(cmd in ('?', '$$', '$G', '$#') for cmd in fake.commands()))
            self.assertIn('G91', str(tool.app.inform.emit.call_args_list[-1]))

        tool, fake = self.make_tool(5)
        tool._target().source_file = '\n'.join(
            ['G21 G94 G17 M5 M9', 'G91', 'G0 Z5', 'G0 X10 Y10', 'G1 X5 F100'])
        tool.on_start()
        self.assertTrue(all(cmd in ('?', '$$', '$G', '$#') for cmd in fake.commands()))
        self.assertIn('G91', str(tool.app.inform.emit.call_args_list[-1]))

    def test_a_cancelled_or_unknown_restart_writes_nothing(self):
        tool, fake = self.make_tool()
        fake.replies['?'] = ['<Idle|MPos:50,60,-5|WCO:0,0,-10|FS:0,0>']
        fake.replies['$#'] = ['[G54:0,0,0]', '[G92:0,0,0]', 'ok']
        tool.on_start()
        self.assertTrue(all(cmd in ('?', '$$', '$G', '$#') for cmd in fake.commands()))
        lines = PROGRAM[:8] + ['M3 S12000', 'G1 Z-1 F60', 'M5', 'G0 Z3']
        with self.assertRaisesRegex(ValueError, 'spindle off'):
            SenderGen.restart_preamble(lines, len(lines), 3, 'MM')
        initial = SenderGen.JobStart(pos=(0, 0, 5), units='MM', dist=90, motion=0, feed_mode=94,
                                     plane=17, wcs=54, feed=None, spindle=3, speed=12000, coolant=())
        lines = ['G0 X2 Y3 Z5', 'G1 Z-1 F80', 'M5', 'G0 Z3']
        with self.assertRaisesRegex(ValueError, 'spindle off'):
            SenderGen.restart_preamble(lines, 4, 3, 'MM', initial=initial, confirmed_tlo=0)

        with self.subTest('cancel releases the reserved operation'):
            tool, fake = self.make_tool(None)
            tool.on_start()
            self.assertEqual(fake.written, [])
            self.assertIsNone(tool.grbl._grbl_op)
            self.assertIsNone(tool.action_allowed('start'))
        with self.subTest('source edit while the dialog is open drops the request'):
            tool, fake = self.make_tool()

            def choose(count):
                tool._target().source_file += '\nG0 X99'
                return 10

            tool._choose_start_line.side_effect = choose
            tool.on_start()
            self.assertEqual(fake.written, [])
            self.assertIsNone(tool.grbl._grbl_op)
        with self.subTest('unknown position refuses the restart'):
            tool, fake = self.make_tool(3)
            tool.on_start()
            # only the reads of the controller state: no motion
            self.assertTrue(all(cmd in ('?', '$$', '$G', '$#') for cmd in fake.commands()))
            self.assertIsNone(tool.grbl._grbl_op)
        with self.subTest('cancel precedes automatic probing'):
            tool, fake = self.make_tool(None)
            tool.ui.autolevel_cb.get_value.return_value = True
            tool.levelling.al_heights_valid = False
            tool._queue_probe = MagicMock()
            tool.on_start()
            tool._queue_probe.assert_not_called()
            self.assertEqual(fake.written, [])

    def test_restart_error_highlights_the_selected_console_row(self):
        tool, fake = self.make_tool()
        fake.replies['G2 X'] = ['error:20']
        tool.on_start()
        self.assertEqual(tool._stream_result['error_indices'], [9])
        self.assertEqual(tool._stream_result['line'], 10)

    def test_arc_mode_is_attached_to_the_first_inherited_move_not_sent_alone(self):
        from tests.grbl_stream_helpers import ended_how
        for tail, expected in ((['X1 Y2 I-2 J0'], 'G2 X1 Y2 I-2 J0'),
                               (['F80', 'X1 Y2 I-2 J0'], 'G2 X1 Y2 I-2 J0'),
                               (['F80', 'G1 X8', 'X9'], 'G1 X8')):
            with self.subTest(tail=tail):
                tool, fake = self.make_tool(11)
                tool._target().source_file = '\n'.join(PROGRAM[:10] + tail + ['M2'])
                answer = fake._answer

                def grbl_answer(command, answer=answer):
                    if command in ('G2', 'G3'):
                        fake._send('error:26')
                    else:
                        answer(command)

                fake._answer = grbl_answer
                tool.on_start()
                self.assertEqual(ended_how(tool), 'finished')
                self.assertIn(expected, fake.commands())
                self.assertNotIn('G2', fake.commands())

    def test_check_mode_checks_the_restart_sequence(self):
        from tests.grbl_stream_helpers import ended_how
        tool, fake = self.make_tool(check_mode=True)
        tool.on_start()
        self.assertEqual(ended_how(tool), 'check_passed')
        commands = fake.commands()
        self.assertIn('G0 X1.0000 Y2.0000', commands)
        self.assertLess(commands.index('$C'), commands.index('G0 Z3.0000'))

    def test_levelled_restart_clears_the_ridge_between_live_and_target_xy(self):
        source = ('G21 G90 G54 G94 G17\nG0 Z2\nG0 X10 Y5\nM3 S12000\nG1 Z-0.1 F100\n'
                  'G1 X9 Y5\nG0 Z2\nM2')
        fake = CheckFake(replies={'?': ['<Idle|MPos:0,5,0.2|FS:0,0>']})
        tool, target = make_levelled_stream_tool(fake, text=source)
        for sample in tool.levelling.al_voronoi_geo_storage.values():
            sample['height'] = 0.80001 if sample['point'].x == 5 else 0.0
        target.z_move = 0.5
        tool._choose_start_line.return_value = 6
        tool.on_start()
        self.assertEqual(ended_how(tool), 'finished')
        commands = fake.commands()
        xy = commands.index('G0 X10.0000 Y5.0000')
        self.assertGreaterEqual(float(commands[xy - 1].split('Z')[1]), 1.30001)

    def test_levelled_restart_uses_the_preceding_compensated_z(self):
        from tests.grbl_stream_helpers import CheckFake, make_levelled_stream_tool, ended_how, JOB
        # A nonzero TLO and an opposing fixture offset leave the map's combined offset at zero.
        fake = CheckFake(replies={'$#': ['[G54:0,0,-2]', '[G92:0,0,0]', '[TLO:2]', 'ok']})
        tool, target = make_levelled_stream_tool(fake, text=JOB.replace('G21', 'G21 G17 G54 M9'))
        target.z_move = 3
        tool._choose_start_line = MagicMock(return_value=10)
        tool.on_start()
        self.assertEqual(ended_how(tool), 'finished')
        commands = tool.grbl.grbl_ser_port.commands()
        self.assertIn('G1 Z-0.0440 F300.0000', commands)
        self.assertFalse(any(cmd.startswith(('G49', 'G43')) for cmd in commands))
        self.assertNotIn(tool.job_lines[7], commands)

    def test_levelled_restart_refuses_missing_or_changed_tlo(self):
        from tests.grbl_stream_helpers import HookFake, make_levelled_stream_tool, JOB
        for changed in (False, True):
            with self.subTest(changed=changed):
                reply = ['[G54:0,0,0]', '[G92:0,0,0]', 'ok']
                fake = HookFake(replies={'$#': reply})
                if changed:
                    reply.insert(-1, '[TLO:0]')
                    # Preserve the combined offset when the stream rechecks the frame.
                    fake.actions['$#', 1] = lambda: fake.replies.update(
                        {'$#': ['[G54:0,0,-1]', '[G92:0,0,0]', '[TLO:1]', 'ok']})
                tool, target = make_levelled_stream_tool(fake, text=JOB.replace('G21', 'G21 G17 G54 M9'))
                target.z_move = 3
                tool._choose_start_line.return_value = 10
                tool.on_start()
                # 1 read of the levelled Start, 1 of the start from a line, 1 recheck of a changed frame
                self.assertEqual(fake.commands().count('$#'), 3 if changed else 2)
                self.assertTrue(all(cmd in ('?', '$$', '$G', '$#') for cmd in fake.commands()))


class ToolChangeFake(CheckFake):
    """A grblHAL at M6: the M6 waits in the Tool state for the 0xA3 acknowledge, then for a Cycle Start (~)."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.acknowledged = False
        self.tool_waiting = False

    def write(self, data):
        self.written.append(data)
        if data == b'\xa3':
            self.acknowledged = True
            return
        self._answer(data.decode('utf-8', errors='replace').strip())

    def _answer(self, cmd):
        if cmd in ('M6', 'T2 M0 6'):
            # the M6 line is not acknowledged until the tool change is done
            self.tool_waiting = True
            self.state = 'Tool'
            return
        if cmd == '~' and self.tool_waiting:
            self.tool_waiting = False
            self.state = 'Idle'
            self._send('ok')
            return
        if cmd.startswith('G43.1 Z') or cmd == 'G49':
            value = float(cmd.split('Z')[1]) if cmd.startswith('G43.1') else 0.0
            if self.units_word == 'G20':
                value *= 25.4
            if self.report_inches:
                value /= 25.4
            offsets = self.replies.get('$#', ['[G54:0,0,0]', '[G92:0,0,0]', '[TLO:0]', 'ok'])
            self.replies['$#'] = ['[TLO:%.6f]' % value if line.startswith('[TLO:') else line
                                  for line in offsets]
        super()._answer(cmd)


class HighBitRealtimeFake(CheckFake):
    """An RT- grblHAL: the printable real-time commands are ignored, only the top-bit-set forms answer."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.unknown = []

    def write(self, data):
        self.written.append(data)
        if data == b'\x80':
            self._send('<Idle|MPos:0.000,0.000,0.000|FS:0,0>')
            return
        if data in (b'?', b'!', b'~'):
            self.unknown.append(data)
            return
        self._answer(data.decode('utf-8', errors='replace').strip())


class TestGrblHalController(unittest.TestCase):
    def test_automatic_tool_wait_refuses_operator_commands_without_claiming_touch_off(self):
        fake = CheckFake()
        tool = make_stream_tool(fake, source='M6\n')
        tool.grbl._grbl_caps = {'automatic_tool_change': True}
        answer = fake._answer
        polls = []
        attempted = []

        def automatic(command):
            if command == 'M6':
                fake.state = 'Tool'
            elif command == '?' and fake.state == 'Tool':
                polls.append(True)
                if len(polls) < 4:
                    fake._send('<Tool|MPos:0,0,0>')
                else:
                    fake.state = 'Idle'
                    fake._send('<Idle|MPos:0,0,0>')
                    fake._send('ok')
            else:
                answer(command)

        def operator():
            if tool.grbl._grbl_tool_change_pending and not attempted:
                attempted.append(True)
                tool.ui.grbl_command_entry.get_value.return_value = '$J=G91 X1 F100'
                tool.on_grbl_send_command()

        fake._answer = automatic
        fake.read_hook = operator
        tool.on_start()
        self.assertTrue(attempted)
        self.assertTrue(any('unavailable' in text.lower() for text in emitted(tool)))
        self.assertEqual(ended_how(tool), 'finished')
        self.assertNotIn(b'$J=G91 X1 F100\n', fake.written)
        self.assertNotIn(b'\xa3', fake.written)
        self.assertFalse(any('jog/touch off' in text for text in emitted(tool)))

    def test_external_sd_and_mpg_preflight_refuse_even_when_idle(self):
        for field in ('SD:Pending', 'SD:10.0,job.nc', 'MPG:1'):
            with self.subTest(field=field):
                fake = CheckFake(replies={'?': ['<Idle|MPos:0,0,0|%s>' % field]})
                tool = make_stream_tool(fake, source='G1 X1\n')
                tool.on_start()
                self.assertNotIn(b'G1 X1\n', fake.written)
                self.assertTrue(any('SD' in text or 'MPG' in text for text in emitted(tool)))

    def test_m6_waits_for_the_acknowledge_and_a_cycle_start(self):
        fake = ToolChangeFake()
        tool = make_stream_tool(fake, source='G21\nM6\nG1 X1.000 Y1.000\n')
        tool.grbl._grbl_caps = {'manual_tool_change': True}

        def operator():
            if (fake.tool_waiting and tool.grbl._grbl_tool_change_pending and
                    not tool.grbl._grbl_tool_command_busy):
                tool.grbl._controller_state = 'Tool'
                tool._on_resume_button()
        fake.read_hook = operator
        tool.on_start()

        self.assertEqual(ended_how(tool), 'finished')
        written = fake.written
        ack, start, motion = written.index(b'\xa3'), written.index(b'~'), written.index(b'G1 X1.000 Y1.000\n')
        self.assertLess(written.index(b'M6\n'), ack)
        # no job line is written while the controller waits for the new tool
        self.assertTrue(all(line in (b'?', b'$G\n') for line in written[ack + 1:start]), written)
        self.assertEqual(written[ack + 1:start].count(b'$G\n'), 1)
        self.assertLess(written.index(b'$$\n'), written.index(b'M6\n'))
        self.assertLess(start, motion)
        self.assertTrue(any('Cycle Start' in text for text in emitted(tool)))

    def test_manual_m6_rechecks_immediate_move_in_either_ack_order(self):
        for early in (False, True):
            with self.subTest(early=early):
                fake = ToolChangeFake()
                change = 'T2 M0 6' if early else 'M6'
                tool = make_stream_tool(fake, source=f'G21\n{change}\nG0 Z10\nG0 X1\n')
                tool.grbl._grbl_caps = {'manual_tool_change': True}
                write = fake.write

                def reply(data):
                    if early and data == b'~' and fake.tool_waiting:
                        fake.written.append(data)
                        fake.tool_waiting = False
                        fake.state = 'Idle'
                    else:
                        write(data)
                        if early and data == b'\xa3':
                            fake._send('ok')

                checked = []

                def operator():
                    if fake.tool_waiting and tool.grbl._grbl_tool_change_pending and not checked:
                        checked.append(tool._tool_resume['text'].splitlines()[0])
                        tool.grbl._controller_state = 'Tool'
                        tool._on_resume_button()

                fake.write = reply
                fake.read_hook = operator
                # Set the setup before Sender builds its stream callbacks, not inside stream_lines.
                prepare = tool._grbl_stream_run
                def with_setup(*args, **kwargs):
                    tool._stream_setup = type('Setup', (), {'tlo': 0.0})()
                    return prepare(*args, **kwargs)
                tool._grbl_stream_run = with_setup
                tool.on_start()
                self.assertEqual(checked, ['G0 Z10'])

    def test_work_position_preserves_mm_precision_in_inch_mode(self):
        fake = CheckFake(replies={'$G': ['[GC:G0 G54 G17 G20 G90 G94 M5 M9 T0 F0 S0]', 'ok']})
        tool = make_stream_tool(fake)
        tool.units = 'MM'
        tool.app.decimals = 2
        tool.set_work_position({'X': 0.10})
        cmd = next(cmd for cmd in fake.commands() if cmd.startswith('G10 L20 '))
        self.assertAlmostEqual(float(cmd.split('X')[1]) * 25.4, 0.10, places=3)

    def test_macro_displays_acknowledged_wcs_even_after_error(self):
        for select, fails in (('N10G55', False), ('G55', True)):
            with self.subTest(select=select, fails=fails):
                fake = CheckFake(replies={'G1 X1': ['error:2']})
                tool = make_stream_tool(fake)
                commands = fake._answer

                def reply(cmd):
                    if cmd == select:
                        fake.replies['$G'] = ['[GC:G0 G55 G17 G21 G90 G94 M5 M9 T0 F0 S0]', 'ok']
                    commands(cmd)

                fake._answer = reply
                tool.run_macro([select, 'G1 X1'] if fails else [select])
                tool._show_active_wcs()
                tool.ui.status_strip.set_wcs.assert_called_with('G55')

    def test_single_block_rapid_toggle_reoffers_same_line(self):
        fake = CheckFake()
        tool = make_stream_tool(fake, source='G1 X1\n')
        tool._on_single_block(True)
        polls = []

        def operator():
            if not polls and tool._step_waiting:
                polls.append(True)
                tool._on_single_block(False)
                tool._on_single_block(True)
            elif polls and tool._step_waiting:
                tool.grbl._controller_state = 'Idle'
                tool.on_next_block()
            elif polls and 'G1 X1' not in fake.commands():
                fake._send('ALARM:1')

        fake.read_hook = operator
        tool.on_start()
        self.assertEqual(ended_how(tool), 'finished')

    def test_single_block_and_hold_are_separate(self):
        # (a) Hold, then Next block: nothing is written; Resume writes ~; then Next block writes 1 line
        # (b) an M0 line: the controller is in Hold; Resume writes ~, Next block writes the next line
        for source in ('G1 X1\nG1 X2\n', 'M0\nG1 X1\n'):
            with self.subTest(source=source):
                fake = CheckFake()
                tool = make_stream_tool(fake, source=source)
                tool.grbl._grbl_caps = {'manual_tool_change': True}
                tool._on_single_block(True)
                stage = [0]

                def operator():
                    if not tool._step_waiting:
                        return
                    if stage[0] > 0:
                        tool.on_next_block()
                        return
                    stage[0] = 1
                    tool.grbl._controller_state = 'Hold'
                    written = len(fake.written)
                    tool.on_next_block()
                    self.assertEqual(len(fake.written), written)
                    self.assertTrue(any('hold' in text.lower() for text in emitted(tool)))
                    self.assertTrue(tool._on_resume_button())
                    self.assertEqual(fake.written[-1], b'~')
                    tool.grbl._controller_state = 'Idle'
                    tool.on_next_block()
                fake.read_hook = operator
                tool.on_start()
                self.assertEqual(ended_how(tool), 'finished')
                self.assertEqual(fake.written.count(b'~'), 1)
                self.assertEqual(sum(1 for data in fake.written if data.startswith((b'G1', b'M0'))),
                                 len(source.split('\n')) - 1)

        # (c) a native M6: the tool change runs as with single block off
        fake = ToolChangeFake()
        tool = make_stream_tool(fake, source='G21\nM6\nG1 X1.000 Y1.000\n')
        tool.grbl._grbl_caps = {'manual_tool_change': True}
        tool._on_single_block(True)
        releases = []

        def operator_m6():
            if fake.tool_waiting and tool.grbl._grbl_tool_change_pending and \
                    not tool.grbl._grbl_tool_command_busy:
                tool.grbl._controller_state = 'Tool'
                tool._on_resume_button()
                tool.grbl._controller_state = 'Idle'
            elif tool._step_waiting:
                releases.append(True)
                tool.on_next_block()
        fake.read_hook = operator_m6
        tool.on_start()
        self.assertEqual(ended_how(tool), 'finished')
        written = fake.written
        self.assertLess(written.index(b'M6\n'), written.index(b'\xa3'))
        self.assertLess(written.index(b'~'), written.index(b'G1 X1.000 Y1.000\n'))
        # the M6 line is synced too: the G4 P0 goes out after the tool change ended, before the next job line
        between = written[written.index(b'~'):written.index(b'G1 X1.000 Y1.000\n')]
        self.assertIn(b'G4 P0\n', between)
        self.assertEqual(len(releases), 3)

    def test_next_block_press_of_an_ended_stream_does_not_release_the_next_job(self):
        fake = CheckFake()
        tool = make_stream_tool(fake, source='G1 X1\nG1 X2\n')
        tool.grbl._grbl_caps = {'manual_tool_change': True}
        tool._on_single_block(True)
        tool._step_gate.release()       # a press whose stream ended (Stop, error reply) before the line write
        written_at_first_wait = []

        def operator():
            if tool._step_waiting:
                if not written_at_first_wait:
                    written_at_first_wait.append(sum(1 for data in fake.written if data.startswith(b'G1')))
                tool.on_next_block()
        fake.read_hook = operator
        tool.on_start()
        self.assertEqual(ended_how(tool), 'finished')
        self.assertEqual(written_at_first_wait, [0])    # no line went without a new press

    def test_line_limits_reach_the_stream(self):
        long_line = 'G1 X1.' + '0' * 114
        tool_command = '$J=G91 X' + '0' * 110
        self.assertEqual((len(long_line), len(tool_command)), (120, 118))
        caps = {'grblhal': True, 'manual_tool_change': True, 'rx_buffer': 1024, 'max_line': 257}
        fake = ToolChangeFake()
        tool = make_stream_tool(fake, source='G21\nM6\n%s\n' % long_line)
        tool.grbl._grbl_caps = caps
        queued = []

        def operator():
            if not (fake.tool_waiting and tool.grbl._grbl_tool_change_pending):
                return
            if not queued:
                tool.grbl._controller_state = 'Tool'
                queued.append(tool._grbl_queue_tool_command(tool_command))
            elif not tool.grbl._grbl_tool_command_busy:
                tool._on_resume_button()
        fake.read_hook = operator
        tool.on_start()
        self.assertEqual(ended_how(tool), 'finished')
        self.assertIn((long_line + '\n').encode(), fake.written)
        self.assertIn((tool_command + '\n').encode(), fake.written)

        stock = ToolChangeFake()
        tool = make_stream_tool(stock, source='G21\n%s\n' % long_line)
        tool.on_start()
        self.assertNotIn((long_line + '\n').encode(), stock.written)

    def test_adjacent_manual_m6_requires_a_fresh_second_reply_fence(self):
        for fail_second in (False, True):
            with self.subTest(fail_second=fail_second):
                fake = ToolChangeFake()
                tool = make_stream_tool(fake, source='M6\nM6\nG1 X1\n')
                tool.grbl._grbl_caps = {'manual_tool_change': True}
                answer = fake._answer
                premature = []
                stages = []

                def controller(command):
                    if command == '$G' and fake.written.count(b'\xa3') == 2 and fail_second:
                        fake._send('error:20')
                    else:
                        answer(command)

                def try_resume():
                    before = len(fake.written)
                    tool.grbl._controller_state = 'Tool'
                    tool._on_resume_button()
                    premature.extend(fake.written[before:])

                def operator():
                    if fake.commands().count('M6') == 2 and fake.written.count(b'\xa3') < 2:
                        return  # let the second Tool report reach the stream reader first
                    if (fake.tool_waiting and fake.written.count(b'\xa3') == 2 and
                            len(stages) < (1 if fail_second else 2)):
                        # Pause before the second fence's [GC:] marker and terminal ok.
                        stages.append(len(stages))
                        try_resume()
                    elif fake.tool_waiting and tool.grbl._grbl_tool_change_pending:
                        tool.grbl._controller_state = 'Tool'
                        tool._on_resume_button()

                def reply(text):
                    if text == 'error:20':
                        try_resume()  # the caller hasn't latched recovery yet

                fake._answer = controller
                fake.read_hook = operator
                tool._console_pending = HookedPending(reply)
                tool.on_start()
                self.assertNotIn(b'~', premature)
                self.assertEqual(len(stages), 1 if fail_second else 2)
                self.assertEqual(fake.written.count(b'\xa3'), 2)
                self.assertEqual(fake.written.count(b'~'), 1 if fail_second else 2)
                if fail_second:
                    self.assertEqual(ended_how(tool), 'error')
                    self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
                    self.assertNotIn(b'G1 X1\n', fake.written)
                else:
                    self.assertEqual(ended_how(tool), 'finished')
                    second_start = len(fake.written) - 1 - fake.written[::-1].index(b'~')
                    self.assertLess(second_start, fake.written.index(b'G1 X1\n'))

    def test_manual_m6_fence_and_temporary_errors_never_release_resume(self):
        for command in ('$G', 'G49'):
            with self.subTest(command=command):
                fake = ToolChangeFake(replies={command: ['error:20']})
                tool = make_stream_tool(fake, source='G21\nM6\nG1 X1\n')
                tool.grbl._grbl_caps = {'manual_tool_change': True}
                attempted = []
                errors = []

                def reply(text):
                    if text == 'error:20':
                        errors.append(text)
                        # The reader has the error, but its caller hasn't latched recovery yet.
                        tool._on_resume_button()

                def operator():
                    if fake.acknowledged:
                        if tool.grbl._grbl_tool_change_pending and not attempted:
                            attempted.append(tool._grbl_queue_tool_command('G49'))
                        tool._on_resume_button()

                fake.read_hook = operator
                tool._console_pending = HookedPending(reply)
                tool.on_start()
                tool._on_resume_button()
                self.assertNotIn(b'~', fake.written)
                self.assertNotIn(b'G1 X1\n', fake.written)
                self.assertEqual(ended_how(tool), 'error')
                self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
                self.assertEqual(b'G49\n' in fake.written, command == 'G49')
                self.assertTrue(errors)

    def test_rt_minus_uses_the_top_bit_realtime_commands(self):
        fake = HighBitRealtimeFake()
        tool = make_stream_tool(fake)
        tool.grbl._grbl_top_bit_realtime = True
        op = tool.grbl._grbl_reserve('frame')
        self.assertIsNotNone(op)
        line = tool.grbl._grbl_query_status(op, timeout=0.2)
        tool._grbl_realtime(b'!')
        tool.grbl._grbl_release(op)

        self.assertTrue(line and line.startswith('<Idle'))
        self.assertIn(b'\x80', fake.written)
        self.assertIn(b'\x82', fake.written)
        self.assertEqual(fake.unknown, [])

    def test_a_four_axis_grblhal_is_refused(self):
        fake = CheckFake(replies={'$I+': ['[OPT:VN,35,128,4,0]', '[AXS:4:XYZU]', '[NEWOPT:RT+,TC]',
                                         '[FIRMWARE:grblHAL]', 'ok']})
        tool = make_stream_tool(fake)
        tool.grbl._grbl_grblhal = True
        op = tool.grbl._grbl_reserve('units')
        tool._grbl_read_after_connect(op)
        tool.grbl._grbl_release(op)

        self.assertTrue(tool.grbl._grbl_motion_blocked)
        self.assertTrue(any('X, Y, Z and A' in text for text in emitted(tool)))
        self.assertIsNone(tool.grbl._grbl_reserve('stream', motion=True))
        self.assertIsNotNone(tool.grbl._grbl_reserve('status', motion=False))
        tool.grbl._grbl_op = None
        for action in ('start', 'jog', 'home', 'probe'):
            self.assertIn('X, Y, Z and A', tool.action_allowed(action) or '', action)


class BrakeFake(FakeGrbl):
    """
    A moving controller. The report is Hold:1 for the first `holds` reports, then Hold:0. Report number
    `banner_at` is a startup banner instead. Each '?' takes 1 s of the fake clock.
    """

    def __init__(self, clock, holds=3, banner_at=None, stopped_at=None, stopped='Alarm:1', silent=False, **kwargs):
        super().__init__(**kwargs)
        self.silent = silent
        self.stopped_at = stopped_at
        self.stopped = stopped
        self.clock = clock
        self.holds = holds
        self.banner_at = banner_at
        self.queries = 0
        self.reset_at = None

    def _answer(self, cmd):
        if cmd == '?':
            self.clock.now += 1.0
            self.queries += 1
            if self.silent:
                return
            if self.queries == self.banner_at:
                self._send("Grbl 1.1h ['$' for help]")
            elif self.queries == self.stopped_at:
                self._send('<%s|MPos:0.000,0.000,0.000|FS:0,0>' % self.stopped)
            else:
                self._send('<Hold:%s|MPos:0.000,0.000,0.000|FS:0,0>' % ('1' if self.queries <= self.holds else '0'))
            return
        if cmd == '\x18':
            self.reset_at = self.clock.now
        super()._answer(cmd)


class TestStopResetsAfterHold(unittest.TestCase):
    """Stop = feed hold, wait for the hold to complete (an operation), then the reset byte."""

    def setUp(self):
        self.clock = FakeClock()
        self.queue = []
        self.payloads = []
        self.auto_deliver = True
        # only the Sender module sees the fake clock; the reads of the port keep the real one
        fake_time = MagicMock(wraps=time)
        fake_time.monotonic = self.clock
        patcher = patch('appPlugins.ToolGcodeSender.Sender.time', fake_time)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.due = {}       # id(fn) -> the fake time at which a timer fires; the others are due at once

        def single_shot(delay, fn):
            self.due[id(fn)] = self.clock.now + delay / 1000.0
            self.queue.append((delay, fn))
        patcher = patch('appPlugins.ToolGcodeSender.Sender.QtCore.QTimer.singleShot', side_effect=single_shot)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_tool(self, fake):
        tool = make_stream_tool(fake)
        tool.grbl._controller_state = 'Run'      # a moving machine: the Stop waits for the hold
        # the scheduled work runs only when the test steps: workers and the callback of the hold wait
        tool.app.worker_task.emit.side_effect = lambda task: self.queue.append((0, task['fcn']))
        tool.brake_ended_sig = MagicMock()
        tool.brake_ended_sig.emit.side_effect = self.on_brake_ended
        self.tool = tool
        return tool

    def on_brake_ended(self, payload):
        self.payloads.append(payload)
        if self.auto_deliver:
            self.queue.append((0, lambda: self.tool._on_brake_ended(payload)))

    def step(self):
        index = min(range(len(self.queue)), key=lambda i: self.due.get(id(self.queue[i][1]), 0.0))
        delay, fn = self.queue.pop(index)
        self.clock.now = max(self.clock.now, self.due.pop(id(fn), 0.0))
        fn()

    def pump(self, limit=1000):
        while self.queue and limit:
            self.step()
            limit -= 1
        self.assertFalse(self.queue)

    def test_disconnect_between_stream_release_and_brake_keeps_reset(self):
        fake = BrakeFake(self.clock)
        tool = self.make_tool(fake)
        op = tool.grbl._grbl_reserve('stream', motion=True)
        fake.written.clear()
        tool.on_stream_stop()
        tool.grbl._grbl_release(op)
        self.assertEqual(fake.written, [b'!'])
        tool.on_grbl_connect()
        self.assertIs(tool.grbl.grbl_ser_port, fake)
        self.pump()
        self.assertIn(b'\x18', fake.written)

    def test_disconnect_during_recovery_keeps_pending_reset_or_held_motion(self):
        for state, pending, dirty in (('Idle', True, False), ('Hold', False, False), ('Run', False, True)):
            with self.subTest(state=state):
                fake = BrakeFake(self.clock)
                tool = self.make_tool(fake)
                tool.grbl._controller_state = state
                tool.grbl._grbl_reset_pending = pending
                tool.grbl._grbl_stream_dirty = dirty
                tool.grbl._grbl_recovery = 'needs_reset'
                tool.on_grbl_connect()
                self.assertIs(tool.grbl.grbl_ser_port, fake)

    def test_stop_resets_after_hold_complete(self):
        # Hold:1 three times, then Hold:0: the reset byte is written after the Hold:0 report only
        fake = BrakeFake(self.clock, holds=3)
        tool = self.make_tool(fake)
        tool.on_stream_stop()
        self.assertEqual(fake.written, [b'!'])
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.pump()
        # 4 hold reports, the reset, then the state after the reset
        self.assertEqual(fake.written, [b'!', b'?', b'?', b'?', b'?', b'\x18', b'?'])
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')
        self.assertFalse(tool.grbl._grbl_reset_pending)
        self.assertIsNone(tool._grbl_stop_phase)
        self.assertIsNone(tool.grbl._grbl_op)

    def test_recovery_sequence(self):
        # moving job, Stop, confirmed reset, position not kept: only Home works; a good home cycle frees the rest
        fake = BrakeFake(self.clock, holds=1)
        tool = self.make_tool(fake)
        tool.op_changed_sig.emit.side_effect = tool._apply_machine_state
        tool.ui.spindle_button.isChecked.return_value = False
        tool.on_stream_stop()
        self.assertEqual(tool.ui.status_strip.set_state.call_args.args[0], 'Reset needed')
        self.assertFalse(tool.ui.start_button.setEnabled.call_args.args[0])
        self.pump()
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')
        self.assertEqual(tool.ui.status_strip.set_state.call_args.args[0], 'Home needed')
        self.assertTrue(tool.ui.zero_axs_wdg.grbl_homing_button.setEnabled.call_args.args[0])
        self.assertFalse(tool.ui.start_button.setEnabled.call_args.args[0])
        self.assertIn('Home', tool.ui.status_strip.set_recovery.call_args.args[0])
        self.assertFalse(tool.ui.status_strip.set_recovery.call_args.kwargs['button'])
        # a good home cycle ends the recovery (on_grbl_homing); the controller reports Idle
        tool.grbl._grbl_recovery = None
        tool.grbl._controller_state = 'Idle'
        tool._apply_machine_state()
        for button in (tool.ui.start_button, tool.ui.zero_axs_wdg.grbl_homing_button, tool.ui.spindle_button,
                       tool.ui.zero_axs_wdg.grbl_zerox_button, tool.ui.jog_wdg):
            self.assertTrue(button.setEnabled.call_args.args[0])
        self.assertFalse(tool.ui.hold_button.setEnabled.call_args.args[0])
        self.assertIsNone(tool.ui.status_strip.set_recovery.call_args.args[0])

    def test_stop_during_homing_resets_at_once(self):
        # GRBL and grblHAL ignore a feed hold in a home cycle: the reset byte cannot wait for one
        for case in ('home_button', 'console_home', 'reported_home', 'emergency_stop'):
            with self.subTest(case=case):
                self.setUp()
                sent = threading.Event()

                class Homing(BrakeFake):
                    def _answer(self, cmd):
                        if cmd.upper().startswith('$H'):
                            sent.set()      # no ok while the machine homes
                            return
                        super()._answer(cmd)

                fake = Homing(self.clock, holds=float('inf'))
                tool = self.make_tool(fake)
                tool.grbl._grbl_stale_notified = False
                tool.grbl._controller_state = 'Home' if case == 'reported_home' else 'Idle'
                thread = None
                if case == 'console_home':
                    tool.ui.grbl_command_entry.get_value.return_value = '$hx'
                    tool.on_grbl_send_command()
                    thread = threading.Thread(target=self.queue.pop(0)[1])
                    thread.start()
                    self.assertTrue(sent.wait(30))
                elif case != 'reported_home':
                    self.assertIsNotNone(tool.grbl._grbl_reserve('home', motion=True))
                getattr(tool, 'on_emergency_stop' if case == 'emergency_stop' else 'on_stream_stop')()
                self.assertIn(b'\x18', fake.written)
                self.assertNotIn(b'?', fake.written)
                self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
                if thread is not None:
                    thread.join(30)
                    self.assertFalse(thread.is_alive())

    def test_stop_with_no_ok_yet_or_a_silent_controller_resets_early_and_shows_no_error(self):
        for silent in (False, True):
            with self.subTest(silent=silent):
                self.setUp()

                def tick():
                    self.clock.now += 0.01      # time goes on also while nothing is asked
                    return self.clock.now
                sys.modules[ToolGCodeSender.__module__].time.monotonic = tick
                fake = BrakeFake(self.clock, holds=1, silent=silent)
                tool = self.make_tool(fake)
                # a probe move or G4 waits for ok
                tool.grbl._grbl_rx_port, tool.grbl._grbl_reply_pending = fake, True
                tool.grbl._grbl_stale_notified = False
                tool.on_stream_stop()
                self.pump()
                self.assertLess(fake.reset_at, 3.0)
                self.assertFalse(any('did not answer' in text for text in emitted(tool)))

    def test_stop_resets_after_5_s_of_hold(self):
        fake = BrakeFake(self.clock, holds=float('inf'))
        tool = self.make_tool(fake)
        tool.on_stream_stop()
        self.pump()
        self.assertEqual(fake.written[:fake.written.index(b'\x18')].count(b'?'), 5)
        self.assertEqual(fake.reset_at, 5.0)
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')

    def test_alarm_or_door_report_ends_the_hold_wait_before_5_s(self):
        for stopped in ('Alarm:1', 'Door:0'):
            with self.subTest(report=stopped):
                self.setUp()
                fake = BrakeFake(self.clock, holds=float('inf'), stopped_at=3, stopped=stopped)
                tool = self.make_tool(fake)
                tool.on_stream_stop()
                self.pump()
                self.assertEqual(fake.written.count(b'\x18'), 1)
                self.assertLess(fake.reset_at, 5.0)
                self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')

    def test_banner_in_the_hold_wait_ends_the_brake_and_a_new_reset_follows(self):
        fake = BrakeFake(self.clock, holds=float('inf'), banner_at=2)
        tool = self.make_tool(fake)
        ops = []
        real_reserve = tool.grbl._grbl_reserve

        def reserve(*args, **kwargs):
            op = real_reserve(*args, **kwargs)
            ops.append(op)
            return op
        tool.grbl._grbl_reserve = reserve
        tool.on_stream_stop()
        self.step()             # the brake task: report, then the banner
        brake_op = ops[-1]
        self.assertTrue(brake_op.failed)
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertIsNone(tool._grbl_stop_phase)
        self.assertNotIn(b'\x18', fake.written)
        self.assertEqual(len(self.payloads), 1)
        self.step()             # the callback: an ordinary reset, in a new operation
        self.assertEqual(fake.written.count(b'\x18'), 1)
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.pump()
        reset_op = ops[-1]
        self.assertIsNot(reset_op, brake_op)
        self.assertEqual(reset_op.name, 'reset')
        self.assertEqual(reset_op.safety_generation, tool.grbl._grbl_safety_generation)
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')

    def test_stuck_operation_does_not_delay_the_reset_past_2_s(self):
        fake = BrakeFake(self.clock)
        tool = self.make_tool(fake)
        tool.grbl._controller_state = 'Idle'
        self.assertIsNotNone(tool.grbl._grbl_reserve('command', motion=True))     # never ends
        tool.grbl._controller_state = 'Run'
        tool.on_stream_stop()
        self.assertNotIn(b'\x18', fake.written)
        self.pump()
        self.assertAlmostEqual(fake.reset_at, 2.0)
        self.assertNotIn(b'?', fake.written)    # no hold wait ran: it never held the port

    def take(self, delay):
        """Run the first queued item that was scheduled with this delay (a timer of the GUI thread)."""
        index = [i for i, item in enumerate(self.queue) if item[0] == delay][0]
        self.step_at(index)

    def step_at(self, index):
        delay, fn = self.queue.pop(index)
        self.clock.now = max(self.clock.now, self.pressed_at + delay / 1000.0)
        fn()

    def test_stop_resets_at_2_s_when_the_worker_never_starts_the_brake_task(self):
        fake = BrakeFake(self.clock, holds=float('inf'))
        tool = self.make_tool(fake)
        self.pressed_at = self.clock.now
        tool.on_stream_stop()
        self.assertEqual(fake.written, [b'!'])
        held = self.queue.pop(0)[1]         # the worker queue is busy: the brake task does not start
        self.take(2000)
        self.assertEqual(fake.written, [b'!', b'\x18'])
        self.assertAlmostEqual(fake.reset_at, self.pressed_at + 2.0)
        held()                              # dispatch released: the task sees the reset and writes nothing
        self.pump()
        # the brake task wrote nothing; the 1 '?' reads the state after the reset
        self.assertEqual(fake.written, [b'!', b'\x18', b'?'])

    def test_stop_resets_at_7_s_when_the_brake_task_never_ends_its_hold_wait(self):
        import threading
        fake = BrakeFake(self.clock, holds=float('inf'))
        tool = self.make_tool(fake)
        tool.brake_ended_sig = MagicMock()      # the task runs in a real thread
        self.pressed_at = self.clock.now
        started, release = threading.Event(), threading.Event()
        real_read = tool.grbl._grbl_readline
        worker = []

        def blocked_read(op, port):
            # the '?' is sent and the task is between two reads when the watchdog writes its reset
            if threading.current_thread() in worker and not started.is_set():
                started.set()
                release.wait(30)
            return real_read(op, port)
        tool.grbl._grbl_readline = blocked_read
        tool.on_stream_stop()
        thread = threading.Thread(target=self.queue.pop(0)[1])
        worker.append(thread)
        thread.start()
        try:
            self.assertTrue(started.wait(30))
            self.take(2000)                     # the task holds the port: no reset yet
            self.assertNotIn(b'\x18', fake.written)
            self.take(7000)
            self.assertEqual(fake.written.count(b'\x18'), 1)
            self.assertLessEqual(fake.reset_at, self.pressed_at + 7.0)
        finally:
            release.set()
            thread.join(30)
        self.assertFalse(thread.is_alive())
        self.pump()
        # the task did not take the banner of that reset for an unexpected one: no 2nd Reset is needed
        self.assertIn(tool.grbl._grbl_recovery, (None, 'needs_home'))
        self.assertEqual(fake.written.count(b'\x18'), 1)

    def test_old_brake_result_writes_nothing_after_reconnect_or_a_newer_reset(self):
        self.auto_deliver = False
        fake = BrakeFake(self.clock, holds=float('inf'), banner_at=2)
        tool = self.make_tool(fake)
        tool.on_stream_stop()
        self.pump()
        (result,) = self.payloads
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        # a disconnect and a reconnect: another port, the same state
        other = BrakeFake(self.clock)
        tool.grbl.grbl_ser_port = other
        tool.grbl._grbl_connected = True
        tool._on_brake_ended(result)
        self.assertEqual(other.written, [])
        self.assertFalse(self.queue)
        # a newer Reset press
        tool.grbl.grbl_ser_port = fake
        tool.on_grbl_reset()
        self.pump()
        before = list(fake.written)
        tool._on_brake_ended(result)
        self.assertEqual(fake.written, before)
        self.assertFalse(self.queue)
        self.assertEqual(before.count(b'\x18'), 1)

    def test_newer_stop_owns_the_phase_and_the_next_reset_byte(self):
        fake = BrakeFake(self.clock, holds=3)
        tool = self.make_tool(fake)
        pressed = []

        def press_b():
            if not pressed:
                pressed.append(True)
                tool.on_stream_stop()
        fake.read_hook = press_b
        tool.on_stream_stop()
        self.step()             # brake task A: Stop B comes while A reads its first report
        self.assertEqual(tool._grbl_stop_phase, 'braking')          # the phase of B, not cleared by A
        self.assertEqual(self.payloads, [])
        self.assertNotIn(b'\x18', fake.written)
        self.pump()             # B waits for its own hold
        self.assertEqual(self.payloads, [])
        self.assertEqual(fake.written.count(b'\x18'), 1)
        # 4 hold reports before the reset; then only the state after the reset
        self.assertEqual(fake.written[-3:], [b'?', b'\x18', b'?'])
        self.assertEqual(fake.written.count(b'?'), 5)
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')
        self.assertIsNone(tool._grbl_stop_phase)


class TestEstopEverywhere(unittest.TestCase):
    def test_estop_works_in_every_recovery_phase(self):
        from tests.grbl_stream_helpers import make_stream_tool
        for name in ('needs_reset', 'braking', 'reset_sent', 'needs_home'):
            with self.subTest(phase=name):
                fake = FakeGrbl()
                tool = make_stream_tool(fake)
                fake.written.clear()
                if name == 'needs_home':
                    tool.grbl._grbl_recovery = 'needs_home'
                elif name == 'needs_reset':
                    tool.grbl._grbl_recovery = 'needs_reset'
                else:
                    tool.grbl._grbl_recovery = 'needs_reset'
                    tool._grbl_stop_phase = name
                    tool.grbl._grbl_reset_pending = name == 'reset_sent'
                self.assertIsNone(tool.action_allowed('estop'))
                tool.on_emergency_stop()
                self.assertIn(b'!', fake.written)


class TestAAxisRule(unittest.TestCase):
    """The rule of the time estimate for a move with A: what the Sender knows of the controller."""

    @staticmethod
    def make(identity='[FIRMWARE:grblHAL]\n[AXS:4:XYZA]\n[NEWOPT:ENUMS,RF]', replies=None, source=None):
        from appPlugins.Common.grbl.grbl_protocol import parse_grbl_identity
        fake = CheckFake(replies=replies)
        tool = make_stream_tool(fake, source=source)
        tool.grbl._grbl_identity = parse_grbl_identity(identity)
        return tool, fake

    @staticmethod
    def read(tool, full=True):
        op = tool.grbl._grbl_reserve('units')
        status = tool._grbl_read_report_units(op, full=full)
        tool.grbl._grbl_release(op)
        return status

    SETTINGS = {'$$': ['$13=0', '$110=3000', '$113=500', 'ok'], '$+': ['$113=500', '$376=1', '$701=1', 'ok']}

    def test_a_failed_write_of_the_rule_keeps_the_report_units(self):
        tool, fake = self.make(replies=dict(self.SETTINGS, **{'$113=': ['error:3']}))
        self.read(tool)
        self.assertIsNotNone(tool._a_axis_rule())
        lines = ['$113=100']
        changed = tool._setting_lines_begin(lines)
        self.assertTrue(changed)
        self.assertFalse(tool.grbl._grbl_report_inches)
        self.assertIsNotNone(tool.grbl._grbl_report_inches)
        self.assertIsNone(tool._a_axis_rule())          # unknown until a read-back
        op = tool.grbl._grbl_reserve('command')
        tool.grbl._grbl_transact(op, lines[0], timeout=5.0, echo=False)
        tool.grbl._grbl_release(op)
        self.assertIsNotNone(tool.grbl._grbl_report_inches)

    def test_a_new_operation_clears_the_grblhal_error(self):
        # grblHAL refuses each G-code line after an error, M5 too, until an empty line
        for grblhal, sent in ((True, [b'\n', b'M5\n']), (False, [b'M5\n'])):
            with self.subTest(grblhal=grblhal):
                tool, fake = self.make(replies={'G1 X1 F': ['error:2']})
                tool.grbl._grbl_grblhal = grblhal
                write = fake.write

                def answer_empty_line(data):
                    write(data)
                    if data == b'\n':
                        fake.rx[:] = [b'ok\r\n']

                fake.write = answer_empty_line
                op = tool.grbl._grbl_reserve('command')
                tool.grbl._grbl_transact(op, 'G1 X1 F', timeout=5.0, echo=False)
                fake.written.clear()
                tool.grbl._grbl_transact(op, 'G1 X2', timeout=5.0, echo=False)
                self.assertNotIn(b'\n', fake.written)       # the failed operation does not go on
                tool.grbl._grbl_release(op)
                fake.written.clear()
                op = tool.grbl._grbl_reserve('spindle')
                if grblhal:
                    tool.grbl._controller_state = 'Hold'         # a controller in Hold takes no line: no empty line now
                    tool.grbl._grbl_transact(op, 'M8', timeout=5.0, echo=False)
                    self.assertEqual(fake.written, [b'M8\n'])
                    tool.grbl._controller_state = 'Idle'
                    fake.written.clear()
                self.assertEqual(tool.grbl._grbl_transact(op, 'M5', timeout=5.0, echo=False)[1], 'ok')
                tool.grbl._grbl_release(op)
                self.assertEqual(fake.written, sent)

    def test_a_write_of_the_rule_asks_for_the_full_listing_and_a_start_does_not(self):
        tool, fake = self.make(replies=self.SETTINGS, source='G21\nG1 A90 F600\n')
        tool._console = lambda: MagicMock()
        self.read(tool)
        rule = tool._a_axis_rule()
        self.read(tool, full=False)
        self.assertEqual(fake.commands().count('$+'), 1)
        self.assertEqual(tool._a_axis_rule(), rule)         # 376 and 701 keep their values
        tool.on_start()
        self.assertEqual(fake.commands().count('$+'), 1)
        self.assertEqual(tool._a_axis_rule(), rule)

    def test_a_configuration_write_updates_the_rule_or_leaves_it_unknown(self):
        with self.subTest('failed readback leaves the rule unknown'):
            tool, fake = self.make(replies=dict(self.SETTINGS))
            self.read(tool)
            self.assertEqual(tool._a_axis_rule().a_max_deg_min, 500.0)
            fake.replies['$$'] = ['error:3']
            tool.configuration_result_sig = MagicMock()
            tool.grbl._grbl_mpg_owned = tool.grbl._grbl_sd_owned = False
            tool.grbl._grbl_identity_pending = False
            tool.app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
            page = SimpleNamespace(tool=tool, identity=(tool.grbl.grbl_ser_port, tool.grbl._grbl_safety_generation),
                                   values={'113': '500'}, epoch=1, status=MagicMock())
            tool._configuration_request(page, {'113': '250'})
            self.assertIn('$113=250', fake.commands())
            self.assertIsNone(tool._grbl_settings[113])
            self.assertIsNone(tool._a_axis_rule())
        with self.subTest('the readback updates the rule values'):
            tool, fake = self.make(replies=dict(self.SETTINGS))
            self.read(tool)
            self.assertEqual((tool._grbl_settings[110], tool._grbl_settings[113]), (3000.0, 500.0))
            fake.replies['$$'] = ['$13=0', '$110=1200', '$113=250', 'ok']
            tool.configuration_result_sig = MagicMock()
            tool.grbl._grbl_mpg_owned = tool.grbl._grbl_sd_owned = False
            tool.grbl._grbl_identity_pending = False
            tool.app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
            page = SimpleNamespace(tool=tool, identity=(tool.grbl.grbl_ser_port, tool.grbl._grbl_safety_generation),
                                   values={'113': '500', '110': '3000'}, epoch=1, status=MagicMock())
            tool._configuration_request(page, {'113': '250', '110': '1200'})
            self.assertEqual((tool._grbl_settings[110], tool._grbl_settings[113]), (1200.0, 250.0))
            self.assertEqual((tool._grbl_settings[376], tool._grbl_settings[701]), (1.0, 1.0))
            self.assertEqual(tool._a_axis_rule().a_max_deg_min, 250.0)

    def test_rule_of_a_grblhal_follows_the_settings(self):
        tool, _fake = self.make()
        tool._grbl_settings = {113: 500.0, 376: 1.0}
        rule = tool._a_axis_rule()
        self.assertEqual((rule.kind, rule.a_max_deg_min, rule.a_rapid_deg_min, rule.rotary_fix, rule.revert),
                         ('grblhal', 500.0, 500.0, True, None))         # RF in $I, no $701
        tool._grbl_settings = {113: 500.0, 376: 1.0, 701: 2.0}
        rule = tool._a_axis_rule()
        self.assertEqual((rule.rotary_fix, rule.revert), (False, True))     # $701 wins over RF
        for settings in ({113: 500.0, 376: 0.0}, {376: 1.0}, {113: 500.0}, {113: 0.0, 376: 1.0}, None):
            tool._grbl_settings = settings
            self.assertIsNone(tool._a_axis_rule(), settings)

    def test_ecut_rule_has_the_limits_of_the_config(self):
        tool, fake = self.make()
        settings = {'axes': [{}, {}, {}, {'max_velocity_mm_s': 10.0}], 'interpolation_factor': 32,
                    'hardware': {'axes': [{'steps_per_mm': 80.0}, {'steps_per_mm': 100.0}, {'steps_per_mm': 400.0},
                                          {'enabled': True}]}}
        for name in ('save_motion_settings', 'calibration_move', 'get_io_state', 'set_manual_output'):
            setattr(fake, name, MagicMock())
        fake.get_motion_settings = lambda: settings
        rule = tool._a_axis_rule()
        self.assertEqual((rule.kind, rule.a_max_deg_min, rule.a_rapid_deg_min, rule.xyz_counts_per_mm),
                         ('ecut', 600.0, 600.0, (2560.0, 3200.0, 12800.0)))
        settings['hardware']['axes'][3]['enabled'] = False
        self.assertIsNone(tool._a_axis_rule())

    def test_the_full_listing_is_only_asked_of_a_fourth_axis_grblhal(self):
        with self.subTest('a failed full listing leaves the keys unknown'):
            tool, fake = self.make(replies={'$$': ['$13=0', '$113=500', 'ok'], '$+': ['error:3']})
            self.assertEqual(self.read(tool), 'ok')
            self.assertEqual(tool.grbl._grbl_report_inches, False)
            self.assertEqual((tool._grbl_settings[113], tool._grbl_settings[376], tool._grbl_settings[701]),
                             (500.0, None, None))
            self.assertIsNone(tool._a_axis_rule())
        for identity in ('[VER:1.1h:]\n[OPT:V,15,128]', '[FIRMWARE:grblHAL]\n[AXS:3:XYZ]'):
            with self.subTest('no full listing asked', identity=identity):
                tool, fake = self.make(identity=identity)
                self.assertEqual(self.read(tool), 'ok')
                self.assertNotIn('$+', fake.commands())

    def test_a_console_setting_of_the_rule_is_read_back(self):
        tool, fake = self.make(replies={'$$': ['$13=0', '$113=500', 'ok'],
                                        '$+': ['$113=500', '$376=1', '$701=3', 'ok']})
        self.read(tool)
        self.assertEqual((tool._a_axis_rule().rotary_fix, tool._a_axis_rule().revert), (True, True))
        fake.replies['$+'] = ['$113=500', '$376=1', '$701=0', 'ok']
        lines = ['$701=0']
        changed = tool._setting_lines_begin(lines)
        self.assertTrue(changed)
        op = tool.grbl._grbl_reserve('command')
        self.assertEqual(tool._setting_lines_done(op, lines, changed, 'ok'), 'ok')
        tool.grbl._grbl_release(op)
        self.assertEqual((tool._a_axis_rule().rotary_fix, tool._a_axis_rule().revert), (False, False))
        # the rates and the accelerations of the time estimate are read back too
        for line in ('$11=0.02', '$110=900', '$122=50'):
            self.assertTrue(tool._setting_lines_begin([line]), line)

    def test_start_of_a_job_with_a_has_an_estimate(self):
        from appPlugins.ToolGcodeSender.SenderEstimate import line_parts, cumulative
        lines = ['G21', 'G1 X10 A90 F600', 'G1 A0 F600']
        tool, fake = self.make(replies={'$$': ['$13=0', '$113=500', 'ok'],
                                        '$+': ['$113=500', '$376=1', '$701=1', 'ok']},
                               source='\n'.join(lines) + '\n')
        tool._console = lambda: MagicMock()
        self.assertEqual(self.read(tool), 'ok')         # the read of the connect
        seen = []
        apply_prepared = tool._apply_prepared
        tool._apply_prepared = lambda prepared: (seen.append(prepared.cumulative), apply_prepared(prepared))[1]
        tool.on_start()
        self.assertEqual(len(seen), 1)
        self.assertIsNotNone(seen[0])
        expected = cumulative(line_parts(lines, 3000, 'MM', tool._a_axis_rule()))
        self.assertAlmostEqual(sum(seen[0][-1]), sum(expected[-1]))
        self.assertGreater(sum(expected[-1]), 9.0)


class TestJobEstimate(unittest.TestCase):
    def test_the_accelerations_of_the_controller_count(self):
        from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
        from appPlugins.ToolGcodeSender.SenderEstimate import line_parts, motion_of
        settings = {11: 0.01, 120: 10.0, 121: 10.0, 122: 10.0}
        motion = motion_of(settings)
        self.assertIsNone(motion_of({**settings, 122: None}))
        # an E-Cut board: the lower of its acceleration and deceleration
        port = SimpleNamespace(get_motion_settings=lambda: {
            'axes': [{'acceleration_mm_s2': 50.0, 'deceleration_mm_s2': 10.0}] * 4,
            'hardware': {'junction_deviation_mm': 0.01}})
        tool = SimpleNamespace(grbl=SimpleNamespace(grbl_ser_port=port), _ecut_settings_capable=lambda port: True)
        self.assertEqual(ToolGCodeSender._estimate_motion(tool), motion)

        def seconds(lines, units='MM'):
            return [sum(part) for part in line_parts(lines, 3000, units, None, motion)]

        # 10 mm/s with 10 mm/s^2: 1 s and 5 mm up, 1 s and 5 mm down, 50 mm at 10 mm/s
        self.assertAlmostEqual(seconds(['G21', 'G1 X60 F600'])[1], 7.0)
        # too short for the speed: 2 * sqrt(2.5 / 10)
        self.assertAlmostEqual(seconds(['G21', 'G1 X2.5 F6000'])[1], 1.0)
        self.assertAlmostEqual(seconds(['G20', 'G1 X1 F23.6220472'])[1], 25.4 / 10 + 1.0, delta=1e-6)
        # a straight line in 60 parts takes the time of 1 line; a reversal or a dwell stops the machine
        self.assertAlmostEqual(sum(seconds(['G21'] + ['G1 X%d F600' % x for x in range(1, 61)])), 7.0)
        self.assertAlmostEqual(sum(seconds(['G21', 'G1 X60 F600', 'G1 X0'])), 14.0)
        self.assertAlmostEqual(sum(seconds(['G21', 'G1 X60 F600', 'G4 P2', 'G1 X120'])), 16.0)
        # a 90 degree corner: v^2 = a * deviation * s / (1 - s), s = sin(45 deg), a = 10 * sqrt(2)
        corner = 10 * 2 ** 0.5 * 0.01 * 0.5 ** 0.5 / (1 - 0.5 ** 0.5)
        expected = 2 * (7.0 - (corner ** 0.5 / 10 - corner / (2 * 10 * 10)))
        self.assertAlmostEqual(sum(seconds(['G21', 'G1 X60 F600', 'G1 Y60'])), expected, delta=1e-6)
        # an arc that leaves along the line before it does not stop the machine
        self.assertAlmostEqual(sum(seconds(['G21', 'G1 X60 F600', 'G3 X70 Y10 I0 J10'])), 6 + 1.5708 + 1.0, delta=1e-3)

    def test_line_seconds_with_native_arc_planes_and_turns(self):
        import math
        from appPlugins.ToolGcodeSender.SenderEstimate import line_seconds
        with self.subTest('line seconds'):
            self.assertAlmostEqual(line_seconds(['G21', 'G1 X60 F600'], 3000, 'MM')[1], 6.0)
            self.assertAlmostEqual(line_seconds(['G21', 'G1 X60 F600', 'G0 X0'], 3000, 'MM')[2], 1.2)
            self.assertAlmostEqual(line_seconds(['G4 P2'], 3000, 'MM')[0], 2.0)
            self.assertAlmostEqual(line_seconds(['G20', 'G1 X1 F10'], 3000, 'MM')[1], 6.0)
            self.assertAlmostEqual(line_seconds(['G21', 'G2 X20 I10 F600'], 3000, 'MM')[1], 3.14159, delta=0.01)
            # inverse time: 60 / F seconds for each feed block, rapids keep the rapid rate, G94 returns
            seconds = line_seconds(['G21', 'G93 G1 X10 F2', 'G0 X20', 'G94 G1 X30 F600'], 3000, 'MM')
            self.assertAlmostEqual(seconds[1], 30.0)
            self.assertAlmostEqual(seconds[2], 0.2)
            self.assertAlmostEqual(seconds[3], 1.0)
            self.assertIsNone(line_seconds(['G21', 'G1 X1 A90 F100'], 3000, 'MM'))
            # a native full circle has no axis word
            self.assertAlmostEqual(line_seconds(['G21', 'G2 I-10 J0 F600'], 3000, 'MM')[1], 6.2832, delta=0.01)
            # the modal feed keeps its physical value when the units change
            self.assertAlmostEqual(line_seconds(['G21', 'G1 X25.4 F600', 'G20', 'G1 X0'], 3000, 'MM')[3], 2.54)
        with self.subTest('native arcs follow the selected plane'):
            # a full circle of radius 10 in the ZX plane (center words I, K), then in the YZ plane (J, K)
            seconds = line_seconds(['G21 G90', 'G18', 'G0 X0 Y0 Z0', 'G2 I0 K10 F600'], 3000, 'MM')
            self.assertAlmostEqual(seconds[3], 6.2832, delta=0.01)
            seconds = line_seconds(['G21 G90', 'G19', 'G0 X0 Y0 Z0', 'G3 J0 K10 F600'], 3000, 'MM')
            self.assertAlmostEqual(seconds[3], 6.2832, delta=0.01)
            # a half circle in the ZX plane with a helix of 10 mm in Y: hypot(10 pi, 10) at 600 mm/min
            seconds = line_seconds(['G21 G90', 'G18', 'G0 X0 Y0 Z0', 'G2 X0 Y10 Z20 K10 F600'], 3000, 'MM')
            self.assertAlmostEqual(seconds[3], math.hypot(10 * math.pi, 10.0) / 10.0, delta=0.01)
        with self.subTest('arc turns add full circles'):
            # a full circle of radius 1 mm at F60: 2 pi s per turn; a P that is not a whole number >= 1 is not read
            for turns, seconds in (('', 2 * math.pi), (' P1', 2 * math.pi), (' P3', 6 * math.pi), (' P2.5', 0.0)):
                self.assertAlmostEqual(self.total(['G21', 'G2 X0 Y0 I1 J0%s F60' % turns], None), seconds, places=3,
                                       msg=turns)

    @staticmethod
    def hal(a_max=100000.0, fix=True, revert=None):
        from appPlugins.ToolGcodeSender.SenderEstimate import ARule
        return ARule('grblhal', a_max, a_max, fix, revert)

    @staticmethod
    def total(lines, rule, rapid=3000.0, units='MM'):
        from appPlugins.ToolGcodeSender.SenderEstimate import line_seconds
        seconds = line_seconds(lines, rapid, units, rule)
        return None if seconds is None else sum(seconds)

    def test_grblhal_rotary_fix_and_revert_rules(self):
        with self.subTest('rotary fix times the xyz path'):
            rule = self.hal(fix=True)
            self.assertAlmostEqual(self.total(['G21', 'G1 X10 A90 F600'], rule), 1.0)
            self.assertAlmostEqual(self.total(['G21', 'G1 A90 F600'], rule), 9.0)
            self.assertAlmostEqual(self.total(['G20', 'G1 X1 A90 F60'], rule), 1.0)
        with self.subTest('without rotary fix xyz and a are timed together'):
            self.assertAlmostEqual(self.total(['G21', 'G1 X10 A90 F600'], self.hal(fix=False)),
                                   (100 + 8100) ** 0.5 / 600 * 60, places=4)
        with self.subTest('inch a only follows the revert flag'):
            lines = ['G20', 'G1 A90 F60']
            self.assertAlmostEqual(self.total(lines, self.hal(revert=False)), 90 / (60 * 25.4) * 60, places=4)
            self.assertAlmostEqual(self.total(lines, self.hal(revert=True)), 90.0, places=3)
            self.assertIsNone(self.total(lines, self.hal(revert=None)))
            self.assertAlmostEqual(self.total(['G21', 'G1 A90 F60'], self.hal(revert=None)), 90.0)
        with self.subTest('unknown rotary fix only matters for xyz with a'):
            rule = self.hal(fix=None)
            self.assertIsNone(self.total(['G21', 'G1 X10 A90 F600'], rule))
            self.assertAlmostEqual(self.total(['G21', 'G1 A90 F600'], rule), 9.0)
            self.assertAlmostEqual(self.total(['G21', 'G1 X10 F600'], rule), 1.0)

    def test_a_speed_cap_and_unit_change(self):
        with self.subTest('a speed caps a move'):
            self.assertAlmostEqual(self.total(['G21', 'G1 A90 F6000'], self.hal(a_max=500.0)), 10.8)
            self.assertAlmostEqual(self.total(['G21', 'G93', 'G1 A90 F60'], self.hal(a_max=500.0)), 10.8)
        with self.subTest('a is not scaled by a unit change'):
            seconds = self.total(['G21', 'G1 A90 F600', 'G20', 'G1 A180 F600'], self.hal(revert=False))
            self.assertAlmostEqual(seconds, 9.0 + 90 / (600 * 25.4) * 60, places=4)

    def test_rapid_with_a_takes_the_slower_axis_and_follows_the_rapid_override(self):
        from appPlugins.ToolGcodeSender.SenderEstimate import cumulative, line_parts, remaining
        parts = line_parts(['G21', 'G0 X60 A90'], 3000, 'MM', self.hal(a_max=500.0))
        self.assertAlmostEqual(parts[1][1], 10.8)
        self.assertEqual((parts[1][0], parts[1][2]), (0.0, 0.0))
        self.assertAlmostEqual(remaining(cumulative(parts), 0, 100, 50), 21.6)

    def test_ecut_rule_matches_the_engine(self):
        # the times that the E-Cut engine plans (records of 1 ms, no acceleration), measured on the simulated board
        from appPlugins.ToolGcodeSender.SenderEstimate import ARule
        rule = ARule('ecut', 60000.0, 60000.0)
        for lines, engine in ((['G21', 'G1 X10 A90 F600'], 1.0), (['G21', 'G1 A90 F600'], 9.0),
                              (['G20', 'G1 A90 F600'], 9.0), (['G20', 'G1 X1 A90 F60'], 1.0),
                              (['G21', 'G0 X60 A90'], 0.09)):
            self.assertAlmostEqual(self.total(lines, rule, rapid=60000.0), engine, delta=engine * 0.02, msg=lines)
        # an A speed of 10 deg/s: the engine takes 9 s for each of these
        slow = ARule('ecut', 600.0, 600.0)
        for lines in (['G21', 'G1 A90 F6000'], ['G21', 'G1 X10 A90 F60000'], ['G21', 'G0 X60 A90'], ['G21', 'G0 A90']):
            self.assertAlmostEqual(self.total(lines, slow, rapid=60000.0), 9.0, delta=0.18, msg=lines)
        # an X move below half a board count changes no count: the engine moves A alone, F in deg/min
        counted = ARule('ecut', 60000.0, 60000.0, xyz_counts_per_mm=(2560.0, 2560.0, 2560.0))
        for lines, engine in ((['G20', 'G1 X.0000001 A90 F600'], 9.0), (['G20', 'G1 X1 A90 F60'], 1.0)):
            self.assertAlmostEqual(self.total(lines, counted, rapid=60000.0), engine, delta=engine * 0.02, msg=lines)

    def test_time_label_and_end_message(self):
        tool = make_stream_tool(CheckFake(), source=gcode(5))
        tool._console = lambda: MagicMock()
        tool.on_start()
        self.assertEqual(ended_how(tool), 'finished')
        texts = [call.args[0] for call in tool.ui.time_label.setText.call_args_list]
        self.assertTrue(any('Estimated remaining:' in text and '≈' in text for text in texts))
        self.assertTrue(any('Time elapsed' in text for text in emitted(tool)))

    def test_lower_case_program_has_the_upper_case_estimate(self):
        from appPlugins.ToolGcodeSender.SenderEstimate import line_seconds
        upper = line_seconds(['G21 G90', 'G1 X10 F60'], 3000, 'MM')
        lower = line_seconds(['g21 g90', 'g1 x10 f60'], 3000, 'MM')
        self.assertAlmostEqual(sum(lower), 10.0)
        self.assertEqual(lower, upper)
        commented = line_seconds(['g21 (Tool CHANGE g1 x99)', 'g1 x10 f60 ; Move x500'], 3000, 'MM')
        self.assertAlmostEqual(sum(commented), 10.0)
        # a line that is not read gives no estimate, not a silent 0
        self.assertIsNone(line_seconds(['G21', 'G1 X[#1+5] F60'], 3000, 'MM'))

    def test_bom_is_not_part_of_the_program(self):
        from appPlugins.ToolGcodeSender import SenderGen, SenderEstimate
        self.assertEqual(SenderGen.clean_lines('\ufeffG21 G90\nG1 X10 F600\n')[0], 'G21 G90')
        self.assertEqual(SenderGen.clean_lines('G21\nG1\ufeff X10\n'), ['G21', 'G1 X10'])
        for arc_mode in ('off', 'split'):
            with self.subTest('bom', arc_mode=arc_mode):
                inputs = SenderGen._StartInputs(
                    op=None, target=None, source='\ufeffG21 G90\nG1 X10 F600\n', check_mode=False, autolevel=False,
                    arc_mode=arc_mode, arc_segment=0.5, units='MM', decimals=4, profile=None, poll_ms=20, seq=0,
                    generation=0)
                prepared = SenderGen.prepare_job(inputs, None)
                self.assertFalse(any('\ufeff' in line for line in prepared.lines), arc_mode)
                self.assertAlmostEqual(SenderEstimate.remaining(prepared.cumulative, 0, 100), 1.0, msg=arc_mode)
        for arc_mode in ('off', 'split'):
            with self.subTest('lower case start path', arc_mode=arc_mode):
                inputs = SenderGen._StartInputs(
                    op=None, target=None, source='g21 g90\ng1 x10 f60\n', check_mode=False, autolevel=False,
                    arc_mode=arc_mode, arc_segment=0.5, units='MM', decimals=4, profile=None, poll_ms=20, seq=0,
                    generation=0)
                prepared = SenderGen.prepare_job(inputs, None)
                self.assertAlmostEqual(SenderEstimate.remaining(prepared.cumulative, 0, 100), 10.0, msg=arc_mode)

    def test_overrides_scale_only_their_time_and_the_remaining_clock(self):
        from appPlugins.ToolGcodeSender.SenderEstimate import cumulative, line_parts, remaining, clock_text
        with self.subTest('feed override scales only the feed time'):

            def left(lines, pct, done=0):
                return remaining(cumulative(line_parts(lines, 3000, 'MM')), done, pct)

            self.assertAlmostEqual(left(['G4 P60'], 200), 60.0)
            self.assertAlmostEqual(left(['G21', 'G0 X100'], 200), 2.0)
            job = ['G21', 'G1 X60 F60', 'G4 P60', 'G0 X0']       # 60 s feed + 60 s dwell + 1.2 s rapid
            self.assertAlmostEqual(left(job, 100), 121.2)
            self.assertAlmostEqual(left(job, 200), 91.2)
            self.assertAlmostEqual(left(job, 200, done=2), 61.2)
            # G93 blocks are feed controlled
            self.assertAlmostEqual(left(['G21', 'G93 G1 X10 F2'], 200), 15.0)
        with self.subTest('rapid override scales only the rapid time'):
            parts = cumulative(line_parts(['G21', 'G1 X60 F600', 'G0 X0', 'G4 P2'], 3000, 'MM'))     # 6 s, 1.2 s, 2 s
            self.assertAlmostEqual(remaining(parts, 0, 100, 100), 9.2)
            self.assertAlmostEqual(remaining(parts, 0, 100, 25), 6.0 + 4.8 + 2.0)
            self.assertAlmostEqual(remaining(parts, 0, 50, 100), 12.0 + 1.2 + 2.0)
            self.assertAlmostEqual(remaining(parts, 0, 100, None), 9.2)
            self.assertAlmostEqual(remaining(parts, 0, 100), 9.2)
        with self.subTest('remaining and clock'):
            feed_only = [(1.0, 0.0, 0.0), (3.0, 0.0, 0.0), (6.0, 0.0, 0.0)]
            self.assertAlmostEqual(remaining(feed_only, 1, 100), 5.0)
            self.assertAlmostEqual(remaining(feed_only, 1, 200), 2.5)
            self.assertEqual(clock_text(3723), '01:02:03')
            self.assertEqual(clock_text(None), '--:--:--')


class TestJobTextAndReplies(unittest.TestCase):
    def test_a_controller_command_in_the_job_text_is_never_streamed(self):
        fake = FakeGrbl()
        tool = make_stream_tool(fake, source='G1 X01.000 Y0.000 F100\n$SLP\nG1 X02.000 Y0.000 F100\n')
        tool.on_start()
        self.assertEqual(fake.commands(), [])
        self.assertTrue([text for text in emitted(tool) if 'controller command' in text])

    def test_an_error_that_belongs_to_no_line_of_the_job_stops_it(self):
        from appPlugins.Common.grbl.grbl_client import stream_lines
        replies = [b'ok\nerror:3\n', b'ok\n', b'ok\n']
        written = []

        def readline():
            return replies.pop(0) if replies else b''

        result = stream_lines(['G1 X01.000 Y0.000 F100', 'G1 X02.000 Y0.000 F100'],
                              lambda data: written.append(data) or 'ok', readline, rx_size=25, stall_timeout=1.0,
                              reply_timeout=1.0)
        self.assertEqual(result['status'], 'error')
        self.assertEqual(len([line for line in written if line.startswith(b'G1')]), 1)


class TestResumeBypass(unittest.TestCase):
    def test_emergency_stop_cancels_motion_before_guarded_reset(self):
        tool, fake = self.make_button_tool()
        tool._grbl_set_ui_connected(True)
        self.assertTrue(tool.ui.estop_button.isEnabled())
        op = tool.grbl._grbl_reserve('probe', motion=True)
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
        tool.grbl.grbl_ser_port = None
        tool._grbl_set_ui_connected(False)
        # E-Stop stays enabled when not connected (it stops a simulation); the status bar button hides
        self.assertTrue(tool.ui.estop_button.isEnabled())

    @staticmethod
    def make_button_tool():
        tool = ToolGCodeSender(make_app())
        tool.build_ui()
        fake = FakeGrbl()
        tool.grbl.grbl_ser_port = fake
        tool.grbl._grbl_connected = True
        return tool, fake

    def test_resume_blocked_after_a_stop_or_a_pending_reset(self):
        for case in ('after_stop', 'pending_reset'):
            with self.subTest(case=case):
                tool, fake = self.make_button_tool()
                if case == 'after_stop':
                    tool.grbl._grbl_stream_dirty = True
                    tool.on_grbl_stop()
                else:
                    tool.grbl._grbl_reset_pending = True
                tool._apply_machine_state()
                self.assertFalse(tool.ui.hold_button.isEnabled())
                tool.ui.hold_button.click()
                self.assertFalse(tool._on_resume_button())
                self.assertEqual(fake.written, [b'!'] if case == 'after_stop' else [])

    def test_healthy_active_hold_resume(self):
        tool, fake = self.make_button_tool()
        op = tool.grbl._grbl_reserve('stream', motion=True)
        self.assertIsNotNone(op)
        tool.grbl._grbl_stream_dirty = True
        tool._apply_machine_state()
        tool.ui.hold_button.click()
        tool._on_status_report({'state': 'Hold', 'substate': '0'})
        self.assertTrue(tool.ui.hold_button.isChecked())
        tool.ui.hold_button.click()
        self.assertEqual(fake.written, [b'!', b'~'])
        # no stream any more, the controller is still on hold
        tool.grbl._grbl_release(op)
        tool.grbl._grbl_stream_dirty = False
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
    def test_reset_during_check_preflight_stops_writes_and_needs_reset(self):
        for case in ('full_worker', 'after_check_preflight'):
            with self.subTest(case=case):
                if case == 'full_worker':
                    fake = ResetDuringCheckFake()
                    tool = make_stream_tool(fake, source=gcode(20), check_mode=True)

                    def short_timeout(*args, **kwargs):
                        return stream_lines(*args, **kwargs, stall_timeout=0.02)

                    with patch('appPlugins.ToolGcodeSender.Sender.stream_lines', side_effect=short_timeout):
                        tool.on_start()
                    self.assertTrue(fake.banner_seen)
                    self.assertEqual(fake.writes_after_banner, [])
                    self.assertEqual(ended_how(tool), 'unexpected_reset')
                else:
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
                self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
                self.assertTrue(tool.grbl._grbl_stream_dirty)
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

    def test_ack_cannot_pass_a_partial_controller_record(self):
        for record, status in ((b"Grbl 1.1h ['$' for help]\r\n", 'unexpected_reset'),
                               (b'<Check|MPos:0,0,0|MPG:1>\r\n', 'error'),
                               (b'<Check|MPos:0,0,0>\r\n', 'finished')):
            for count in (1, 2):
                for split in range(1, len(record) + 1):
                    with self.subTest(record=record, split=split, count=count):
                        writes = []
                        chunks = iter([b'ok\r\n' + record[:split], record[split:], b'ok\r\n'])
                        result = stream_lines(['G1 X1'] * count, lambda data: writes.append(data) or 'ok',
                                              lambda: next(chunks, b''), rx_size=6, check_mode=True)
                        self.assertEqual(len(writes), count if status == 'finished' else 1)
                        self.assertEqual(result['status'], status)

    def test_partial_record_after_last_ack_times_out(self):
        ticks = iter(range(100))
        chunks = iter([b'ok\r\nGr'])
        result = stream_lines(['G1 X1'], lambda data: 'ok', lambda: next(chunks, b''),
                              clock=lambda: next(ticks), reply_timeout=5)
        self.assertEqual(result['status'], 'timeout')

    def test_stop_does_not_wait_for_the_manual_tool_fence(self):
        writes = []
        replies = iter([b'<Tool|MPos:0,0,0>\r\n', b''])
        result = stream_lines(['M6', 'G1 X1'], lambda data: writes.append(data) or 'ok',
                              lambda: next(replies), tool_change_ack=True, poll_status=True,
                              cancelled=lambda: b'$G\n' in writes)
        self.assertEqual(result['status'], 'cancelled')
        self.assertEqual(writes[-1], b'$G\n')

    def test_status_arriving_after_check_confirmation_blocks_first_move(self):
        for report in ('<Idle|MPos:0,0,0>', '<Check|MPos:0,0>'):
            with self.subTest(report=report):
                fake = CheckFake()
                tool = make_stream_tool(fake, check_mode=True)
                enter = tool._grbl_enter_check_mode

                def confirm(op):
                    self.assertIsNone(enter(op))
                    fake._send(report)

                tool._grbl_enter_check_mode = confirm
                tool.on_start()
                self.assertIn('$C', fake.commands())
                self.assertFalse(any(cmd.startswith('G1 ') for cmd in fake.commands()))
                self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')

    def test_failed_macro_cannot_disconnect_before_hold(self):
        fake = CheckFake(replies={'G1 X2': ['error:2']})
        tool = make_stream_tool(fake)
        tool.run_macro(['G1 X1 F1', 'G1 X2'])
        self.assertIn('G1 X1 F1', fake.commands())
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        tool.on_grbl_connect()
        self.assertTrue(fake.is_open)

    def test_hold_during_start_preflight_keeps_the_first_line_back(self):
        fake = CheckFake()
        tool = make_stream_tool(fake, source='G21 G90 G0 X12')
        read = tool._grbl_read_report_units

        def hold(op):
            status = read(op)
            tool._on_hold_button()
            return status

        tool._grbl_read_report_units = hold
        tool.on_start()
        self.assertIn('!', fake.commands())
        self.assertNotIn('G21 G90 G0 X12', fake.commands())

    def test_disconnect_after_unanswered_spindle_start(self):
        fake = CheckFake()
        fake.replies['M3'] = []
        tool = make_stream_tool(fake)
        transact = tool.grbl._grbl_transact

        def short_wait(op, cmd, **kwargs):
            return transact(op, cmd, **dict(kwargs, timeout=0.01))

        with patch.object(tool.grbl, '_grbl_transact', short_wait):
            tool._send_spindle_command('M3', motion=True)
        self.assertIn('M3', fake.commands())
        tool.on_grbl_connect()
        self.assertTrue(fake.is_open)

    def test_disconnect_requires_confirmed_spindle_stop_after_job(self):
        for mode, reset in (('M3', False), ('', False), ('M5', False), ('M3', True)):
            with self.subTest(mode=mode, reset=reset):
                fake = CheckFake()
                answer = fake._answer

                def reply(cmd):
                    if 'G0 X1' in fake.commands():
                        if cmd == '?':
                            fake._send('<Idle|MPos:0,0,0|FS:0,1000>')
                            return
                        if cmd == '$G':
                            fake._send('[GC:G0 G54 G17 G21 G90 G94 %s M9 T0 F0 S1000]' % mode)
                            fake._send('ok')
                            return
                    answer(cmd)

                fake._answer = reply
                tool = make_stream_tool(fake, source='M3 S1000\nG0 X1\n' + ('M5\n' if mode == 'M5' else ''))
                tool.stream_ended_sig.emit.side_effect = None
                tool.on_start()
                self.assertEqual(ended_how(tool), 'finished')
                tool.on_grbl_connect()
                self.assertTrue(fake.is_open)
                if reset:
                    tool.spindle_state_sig.emit.side_effect = tool._on_spindle_state
                    with patch.object(tool.grbl, '_grbl_write_realtime_locked', return_value=False):
                        tool.on_grbl_reset()
                    self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
                    tool._on_stream_ended(ended_how(tool))
                    tool.on_grbl_connect()
                    self.assertTrue(fake.is_open)
                    tool.on_grbl_reset()
                    tool.on_grbl_connect()
                    self.assertFalse(fake.is_open)
                    continue
                tool._on_stream_ended(ended_how(tool))
                if mode != 'M5':
                    tool.on_grbl_connect()
                    self.assertTrue(fake.is_open)
                    report = {'state': 'Idle', 'ov': (100, 100, 100)}
                    for status in (dict(report, spindle=1000), report):
                        tool._on_status_report(status)
                        tool.on_grbl_connect()
                        self.assertTrue(fake.is_open)
                    tool._on_status_report(dict(report, spindle=0))
                tool.on_grbl_connect()
                self.assertFalse(fake.is_open)

        for state in ('Jog', 'Home', 'Tool', 'Run', 'Hold', 'Door'):
            with self.subTest(controller_state=state):
                fake = CheckFake()
                tool = make_stream_tool(fake)
                tool._on_status_report({'state': state, 'ov': (100, 100, 100), 'spindle': 0})
                self.assertTrue(tool.job_active())
                writes = list(fake.written)
                tool.on_grbl_connect()
                self.assertTrue(fake.is_open)
                self.assertEqual(fake.written, writes)
        fake = CheckFake()
        tool = make_stream_tool(fake)
        tool._on_status_report({'state': 'Idle', 'ov': (100, 100, 100), 'spindle': 0})
        self.assertFalse(tool.job_active())
        tool.on_grbl_connect()
        self.assertFalse(fake.is_open)

    def test_disconnect_from_a_controller_that_does_not_answer(self):
        class DeafFake(CheckFake):
            deaf = ()

            def _answer(self, cmd):
                if cmd not in self.deaf and 'all' not in self.deaf:
                    super()._answer(cmd)

        silent, no_banner = ('all',), ('\x18',)
        for state, deaf, tried, answer, asked, closed in (
                ('Jog', silent, 'on_stream_stop', True, True, True),
                ('Home', silent, 'on_grbl_stop', True, True, True),
                ('Idle', silent, 'on_grbl_reset', True, True, True),        # the spindle is on
                ('Jog', silent, 'on_grbl_stop', False, True, False),
                ('Jog', silent, None, True, False, False),                  # no Stop or Reset was tried
                ('Run', no_banner, 'on_grbl_stop', True, False, False),    # it answers: it still moves
                ('Idle', no_banner, 'on_grbl_reset', True, False, False),   # it answers: spindle not confirmed off
                ('Sleep', (), None, True, False, True)):
            with self.subTest(state=state, deaf=deaf, tried=tried, answer=answer):
                fake = DeafFake()
                tool = make_stream_tool(fake)
                tool.STALE_LINK_S = 0.0
                tool._on_spindle_state(True)
                tool._on_status_report({'state': state, 'ov': (100, 100, 100)})
                fake.state, fake.deaf = state, deaf
                confirm = functools.partial(tool.grbl._grbl_confirm_reset, timeout=0.1)
                with patch.object(tool.grbl, '_grbl_confirm_reset', confirm):
                    if tried:
                        getattr(tool, tried)()
                time.sleep(0.02)    # the silence, on a coarse clock
                with patch('appPlugins.ToolGcodeSender.Sender.ask_beside_stop', return_value=answer) as question:
                    tool.on_grbl_connect()
                self.assertEqual(question.called, asked)
                self.assertEqual(fake.is_open, not closed)

    def test_malformed_idle_supersedes_check_before_the_first_move(self):
        for position in ('nan,0,0', '0,0'):
            with self.subTest(position=position):
                class LostCheck(CheckFake):
                    def _answer(self, cmd):
                        super()._answer(cmd)
                        if cmd == '?' and self.in_check:
                            self.in_check = False
                            self.state = 'Idle'
                            self._send('<Idle|MPos:%s>' % position)

                fake = LostCheck()
                tool = make_stream_tool(fake, check_mode=True)
                tool.on_start()
                self.assertIn('$C', fake.commands())
                self.assertFalse(any(cmd.startswith('G1 ') for cmd in fake.commands()))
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
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertTrue(tool.grbl._grbl_stream_dirty)
        self.assertFalse(has_success(tool))


class TestStopResets(unittest.TestCase):
    """Stop = feed hold, then a soft reset (it stops the spindle); an idle machine keeps its position."""

    @staticmethod
    def make_tool():
        tool = make_stream_tool(FakeGrbl())
        tool.grbl.grbl_ser_port.written.clear()
        tool.grbl_port_closed_sig = MagicMock()
        return tool, tool.grbl.grbl_ser_port

    def stop(self, tool):
        with patch('appPlugins.ToolGcodeSender.Sender.QtCore.QTimer.singleShot', side_effect=lambda _ms, fn: fn()):
            tool.on_stream_stop()

    def test_stop_when_idle_or_the_reset_button_never_keeps_the_position(self):
        for case in ('stop_when_idle', 'reset_button'):
            with self.subTest(case=case):
                tool, fake = self.make_tool()
                if case == 'stop_when_idle':
                    self.stop(tool)
                    self.assertEqual(fake.written[:2], [b'!', b'\x18'])
                    self.assertIsNone(tool.grbl._grbl_recovery)
                    self.assertFalse(tool.grbl._grbl_reset_pending)
                    self.assertIsNone(tool.grbl._grbl_op)
                else:
                    tool.on_grbl_reset()
                    self.assertIsNone(tool.grbl._grbl_recovery)

    def test_stop_during_motion_resets_and_needs_home(self):
        tool, fake = self.make_tool()
        op = tool.grbl._grbl_reserve('command', motion=True)
        self.assertIsNotNone(op)
        with patch('appPlugins.ToolGcodeSender.Sender.QtCore.QTimer.singleShot') as timer:
            tool.on_stream_stop()
        # waits for the port, then for the end of the feed hold (the GUI watchdog timers have other delays)
        retries = [call.args[1] for call in timer.call_args_list if call.args[0] == 50]
        self.assertEqual(len(retries), 1)
        tool.grbl._grbl_release(op)
        retries[0]()
        self.assertIn(b'\x18', fake.written)
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')

    def test_reported_motion_or_no_fresh_report_never_keeps_the_position(self):
        # motion that the sender did not start (pendant, SD card, an accepted jog): only the report shows it
        cases = [(action, 'Run', None) for action in ('on_stream_stop', 'on_emergency_stop', 'on_grbl_reset')]
        cases.append(('on_grbl_reset', 'Idle', float('-inf')))  # an old Idle report is not evidence
        for action, state, report_time in cases:
            with self.subTest(action=action, state=state):
                tool, fake = self.make_tool()
                tool.grbl._controller_state = state
                if action == 'on_grbl_reset':
                    fake.state = state      # a refusal asks the controller first
                if report_time is not None:
                    tool.grbl._controller_state_time = report_time
                with patch('appPlugins.ToolGcodeSender.Sender.QtCore.QTimer.singleShot',
                           side_effect=lambda _ms, fn: fn()):
                    getattr(tool, action)()
                if action == 'on_grbl_reset' and state == 'Run':
                    # During external motion the operator can Stop or E-stop, but not Reset.
                    self.assertEqual(set(fake.written), {b'?'})
                    self.assertIsNone(tool.grbl._grbl_recovery)
                    continue
                self.assertIn(b'\x18', fake.written)
                self.assertIsNotNone(tool.grbl._grbl_recovery)
                if action != 'on_grbl_reset':
                    # the hold wait read a status report before the reset byte
                    self.assertLess(fake.written.index(b'?'), fake.written.index(b'\x18'))

    def test_simulation_blocks_normal_writes_but_not_physical_shutdown(self):
        for hold in (1, 0):
            with self.subTest(hold=hold):
                tool, fake = self.make_tool()
                with patch.object(tool.grbl.host, 'simulation_open', return_value=True), \
                        patch.object(fake, 'write', side_effect=[hold, 1]) as write:
                    with tool.grbl._grbl_op_lock:
                        self.assertFalse(tool.grbl._grbl_write_realtime_locked(b'~'))
                    tool.grbl._grbl_shutdown()
                self.assertEqual([call.args[0] for call in write.call_args_list], [b'!', b'\x18'])
                self.assertFalse(fake.is_open)
                if not hold:
                    self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
                    self.assertTrue(any('[ERROR' in text for text in emitted(tool)))

    def test_plugin_close_resets_and_leaves_the_controller_state(self):
        for case in ('resets_and_disconnects', 'during_motion'):
            with self.subTest(case=case):
                tool, fake = self.make_tool()
                if case == 'resets_and_disconnects':
                    tool.grbl._grbl_recovery = 'needs_reset'
                    tool.stop_machine()
                    self.assertEqual(fake.written[:2], [b'!', b'\x18'])
                    self.assertFalse(fake.is_open)
                    self.assertIsNone(tool.grbl.grbl_ser_port)
                    self.assertFalse(tool.grbl._grbl_connected)
                    # no banner and no Home confirmed the reset: a second close keeps that too
                    tool.stop_machine()
                    self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
                else:
                    self.assertIsNotNone(tool.grbl._grbl_reserve('command', motion=True))
                    tool.stop_machine()
                    self.assertIn(b'\x18', fake.written)
                    self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')

    def test_a_new_project_keeps_the_reset_need_and_the_plate_on_the_board(self):
        app = make_app()
        old = ToolGCodeSender(app)
        old.grbl._grbl_recovery = 'needs_reset'
        old._plate_on_board = True
        old.uninstall()
        new = ToolGCodeSender(app)
        self.addCleanup(new.deleteLater)
        self.assertEqual(new.grbl._grbl_recovery, 'needs_reset')
        self.assertTrue(new._plate_on_board)
        # a healthy machine hands over nothing
        new.grbl._grbl_recovery, new._plate_on_board = None, False
        new.uninstall()
        last = ToolGCodeSender(app)
        self.addCleanup(last.deleteLater)
        self.assertIsNone(last.grbl._grbl_recovery)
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
                tool.stop_machine()
                self.assertLess(time.monotonic() - started, 2.0)
                self.assertFalse(port.is_open)
                self.assertEqual(port.written[-2:], [b'!', b'\x18'])
                if not stuck:
                    self.assertGreater(port.closed_after, 3)

    def test_plugin_close_during_an_operation_writes_nothing_after_the_reset(self):
        class BusyPort(FakeGrbl):
            """The worker of the operation acts while the stop bytes leave the output buffer."""
            hook = None

            @property
            def out_waiting(self):
                if self.hook is not None:
                    hook, self.hook = self.hook, None
                    hook()
                return 0
        port = BusyPort()
        tool = make_stream_tool(port)
        tool.grbl_port_closed_sig = MagicMock()
        op = tool.grbl._grbl_reserve('command', motion=True)
        port.hook = lambda: tool.grbl._grbl_transact(op, 'G0 X10', timeout=0.05)
        tool.stop_machine()
        self.assertIn(b'\x18', port.written)
        self.assertNotIn(b'G0 X10\n', port.written)

    def test_abort_current_task_and_disconnect_leave_a_working_machine_alone(self):
        from tests.test_grbl_console import drop_console_event_filters
        tool = ToolGCodeSender(make_app())
        tool.build_ui()
        self.addCleanup(drop_console_event_filters)
        port = FakeGrbl()
        tool.grbl.grbl_ser_port = port
        tool.grbl._grbl_connected = True
        tool.levelling.al_heights_valid = True
        # Ctrl+Alt+X: the application emits cleanup
        for connected in tool.app.cleanup.connect.call_args_list:
            connected.args[0]()
        self.assertTrue(port.is_open)
        self.assertEqual(port.written, [])
        self.assertTrue(tool.levelling.al_heights_valid)
        # Disconnect with the spindle on
        tool._spindle_on = True
        tool.on_grbl_connect()
        self.assertTrue(port.is_open)
        tool._spindle_on = False
        tool._spindle_unknown = True
        tool.build_ui()
        tool.on_grbl_connect()
        self.assertTrue(port.is_open)
        tool._on_spindle_state(False)
        tool.on_grbl_connect()
        self.assertFalse(port.is_open)

    def test_manual_reference_of_xyz_ends_needs_home(self):
        tool, fake = self.make_tool()
        tool.grbl._grbl_recovery = 'needs_home'
        fake.reference_axes = MagicMock(return_value=None)
        tool.ecut_motion_result_sig = MagicMock()
        for axes, expected in (([0, 1], 'needs_home'), ([0, 1, 2], None)):
            op = tool.grbl._grbl_reserve('E-Cut settings')
            tool._ecut_settings_task(op, None, 'reference', (axes,))
            self.assertEqual(tool.grbl._grbl_recovery, expected)


class TestWaitIdle(unittest.TestCase):
    def test_tool_state_is_a_wait_and_an_unknown_state_still_fails_safe(self):
        from tests.test_levelling_tool import motion_tool, wait_idle_result
        # a grblHAL M6 from the console: the controller waits for the tool change, then runs on
        tool, op = motion_tool()
        self.assertTrue(wait_idle_result(tool, op, ['Run', 'Tool', 'Tool', 'Run', 'Idle']))
        self.assertIsNone(tool.grbl._grbl_recovery)
        tool, op = motion_tool()
        self.assertFalse(wait_idle_result(tool, op, ['Run', 'Bogus']))
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')


class TestSimulationErrorReport(unittest.TestCase):
    def test_a_simulation_error_is_reported_with_its_line(self):
        from appPlugins.ToolGcodeSender import Sender as sender_module
        tool = make_stream_tool(FakeGrbl())
        controller = MagicMock()
        controller.cancel = threading.Event()
        controller.port = SimpleNamespace()
        controller.wait_idle.return_value = True
        controller.position = (0, 0, 0)
        tool.simulation_event_sig = MagicMock()
        target = fake_job(units='mm')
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


class TcpGrbl(FakeGrbl):
    """socket:// reports only that there is data (0 or 1), not how much. `flood`: the data never ends."""

    report = b'<Idle|MPos:0.000,0.000,0.000|FS:0,0>\r\n'

    def __init__(self, waiting_lines, flood=False):
        super().__init__()
        self.rx = [self.report * waiting_lines] if waiting_lines else []     # [b""] would end the flood
        self.flood = flood

    @property
    def in_waiting(self):
        return 1 if self.rx or self.flood else 0

    def read(self, size):
        if self.flood and not self.rx:
            self.rx = [self.report]
        return super().read(size)


class SlowFlood(TcpGrbl):
    """Endless data that arrives slowly: 1 byte per millisecond."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.reading = threading.Event()

    def read(self, size):
        self.reading.set()
        time.sleep(0.001)
        return super().read(size)


class TestTcpBacklog(unittest.TestCase):
    def jog(self, port):
        tool = make_stream_tool(port)
        op = tool.grbl._grbl_reserve('command', motion=True)
        return tool.grbl._grbl_transact(op, '$J=G91 G21 X1 F100')[1]

    def test_unread_reports_over_tcp_are_read_before_a_command(self):
        port = TcpGrbl(waiting_lines=50)       # 1.9 kB
        self.assertEqual(self.jog(port), 'ok')
        self.assertIn('$J=G91 G21 X1 F100', port.commands())

    def test_data_that_never_ends_stops_the_command_without_a_write(self):
        port = TcpGrbl(waiting_lines=0, flood=True)
        started = time.monotonic()
        self.assertEqual(self.jog(port), 'timeout')
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertNotIn('$J=G91 G21 X1 F100', port.commands())

    def test_a_hold_or_stop_does_not_wait_for_the_read_of_endless_data(self):
        for action, byte in (('hold', b'!'), ('estop', b'!')):
            with self.subTest(action=action):
                port = SlowFlood(waiting_lines=0, flood=True)
                tool = make_stream_tool(port)
                tool._action_ok = lambda name: True
                op = tool.grbl._grbl_reserve('command', motion=True)
                worker = threading.Thread(target=tool.grbl._grbl_transact, args=(op, '$J=G91 G21 X1 F100'))
                worker.start()
                self.assertTrue(port.reading.wait(2.0))
                started = time.monotonic()
                {'hold': tool._on_hold_button, 'estop': tool.on_emergency_stop}[action]()
                waited = time.monotonic() - started
                worker.join(5.0)
                self.assertLess(waited, 0.2)
                self.assertIn(byte, port.written)
                self.assertNotIn('$J=G91 G21 X1 F100', port.commands())


class SlowBacklog:
    """A finite backlog of reports that takes 40 ms to read; `inside()` runs in another thread during the read."""

    inside = thread = None
    partial = False
    bytes_read = 0

    def backlog(self):
        lines = [TcpGrbl.report] * 40
        # the last line arrives in 2 parts: the read of its end gives the lock away too
        self.rx = lines + [TcpGrbl.report[:5]] if self.partial else lines

    def read(self, size):
        if self.rx:
            if self.inside is not None and (not self.partial or sum(map(len, self.rx)) <= 5):
                self.thread, self.inside = threading.Thread(target=self.inside), None
                self.thread.start()
                if self.partial:
                    later = threading.Timer(0.05, lambda: self.rx.append(TcpGrbl.report[5:]))
                    later.start()
        data = super().read(size)
        # 1 ms for each report line, also for a socket that is read byte by byte
        lines = self.bytes_read // len(TcpGrbl.report)
        self.bytes_read += len(data)
        if self.bytes_read // len(TcpGrbl.report) > lines:
            time.sleep(0.001)
        return data


class SlowSerial(SlowBacklog, FakeGrbl):
    @property
    def in_waiting(self):
        return min(len(TcpGrbl.report), super().in_waiting)      # 1 line for each read


class SlowTcp(SlowBacklog, TcpGrbl):
    def __init__(self):
        super().__init__(waiting_lines=0)


class TestStopInsideTheDrain(unittest.TestCase):
    CASES = (('command', '$J=G91 G21 X1 F100'), ('jog', '$J=G91 G21 X1 F100'), ('command', 'G0 X5'),
             ('home', '$H'), ('probe', 'G38.2 Z-1 F10'))

    def run_command(self, port, name, command, hold_inside=False, hold_before=False):
        tool = make_stream_tool(port)
        tool._action_ok = lambda rule: True
        if hold_before:
            tool._grbl_realtime(b'!')
        op = tool.grbl._grbl_reserve(name, motion=True)
        port.replies.update({'$H': ['ok'], 'G38.2': ['[PRB:0.000,0.000,-0.500:1]', 'ok']})
        port.backlog()
        if hold_inside:
            port.inside = tool._on_hold_button     # '!', or the jog cancel 0x85 for a jog
        transact = tool.grbl._grbl_transact
        if command == '$H':
            tool.grbl._grbl_verify_startup = lambda *args, **kwargs: True
        status = transact(op, command)[1]
        if port.thread is not None:
            port.thread.join(5.0)
        return tool, status

    def test_a_hold_during_the_read_keeps_the_command_from_the_controller(self):
        for port_class in (SlowSerial, SlowTcp):
            for name, command in self.CASES:
                for partial in (False, True):
                    with self.subTest(port=port_class.__name__, command=command, name=name, partial=partial):
                        port = port_class()
                        port.partial = partial
                        tool, status = self.run_command(port, name, command, hold_inside=True)
                        self.assertEqual(status, 'cancelled')
                        self.assertIn(b'\x85' if name == 'jog' else b'!', port.written)
                        self.assertNotIn(command, port.commands())
                        self.assertIsNone(tool.grbl._grbl_recovery)

    def test_a_hold_before_the_command_does_not_block_it(self):
        for port_class in (SlowSerial, SlowTcp):
            for name, command in self.CASES:
                for held in (False, True):
                    with self.subTest(port=port_class.__name__, command=command, name=name, held=held):
                        port = port_class()
                        status = self.run_command(port, name, command, hold_before=held)[1]
                        self.assertEqual(status, 'ok')
                        self.assertIn(command, port.commands())

    def test_a_hold_during_the_read_of_a_start_sends_no_job_line(self):
        for hold, check in ((True, False), (False, False), (True, True)):
            with self.subTest(hold=hold, check=check):
                class StartBacklog(SlowSerial):
                    filled = False

                    @property
                    def in_waiting(port):
                        # the first read after the stream is marked dirty: the drain before the first line
                        if not port.filled and tool.grbl._grbl_stream_dirty:
                            port.filled = True
                            port.backlog()
                            if hold:
                                port.inside = tool._on_hold_button
                        return super().in_waiting

                port = StartBacklog()
                port.replies['$C'] = ['[MSG:Enabled]', 'ok']
                tool = make_stream_tool(port, source=gcode(3), check_mode=check)
                if check:       # the hold lands in the read before $C
                    transact = tool.grbl._grbl_transact

                    def before_check(op, command, *args, **kwargs):
                        if command == '$C':
                            port.backlog()
                            port.filled, port.inside = True, tool._on_hold_button
                        return transact(op, command, *args, **kwargs)

                    tool.grbl._grbl_transact = before_check
                tool._action_ok = lambda rule: True
                tool.on_start()
                if port.thread is not None:
                    port.thread.join(5.0)
                self.assertTrue(port.filled)
                self.assertEqual(any(line.startswith('G1 X') for line in port.commands()), not hold)
                self.assertNotIn('$C', port.commands())
                if hold:
                    self.assertIsNone(tool.grbl._grbl_recovery)
                    self.assertFalse(tool.grbl._grbl_stream_dirty)


if __name__ == '__main__':
    unittest.main()
