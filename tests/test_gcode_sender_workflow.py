"""GCode sender startup, preview workers and probe-before-stream workflow."""
import math
import os
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt6 import QtGui, QtWidgets
from shapely import Point

from tests.grbl_stream_helpers import make_levelled_stream_tool, spy_reserve, JOB
from tests.test_grbl_sender_construct import make_app
from tests.test_grbl_view3d import show_tool, fake_canvas, SPLIT_ARC_JOB
from tests.test_levelling_tool import FakeGrbl
from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender


class SenderSelectionTest(unittest.TestCase):
    def test_excellon_holes_follow_checkbox_selection_and_loading(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                app = make_app()
                app.plotcanvas3d = fake_canvas()
                app.collection.setItem(1, QtGui.QStandardItem('Excellon'))
                root = app.collection.item(1)
                holes = Point(5, 5).buffer(0.5)
                other_holes = Point(8, 8).buffer(1.0)
                objects = {
                    'drills': SimpleNamespace(kind='excellon', solid_geometry=[holes]),
                    'other': SimpleNamespace(kind='excellon', solid_geometry=other_holes)
                }
                app.collection.get_by_name = objects.get
                if existing:
                    root.appendRow(QtGui.QStandardItem('drills'))
                tool = ToolGCodeSender(app)
                tool.build_ui()
                tool.ui.avoid_exc_holes_cb.setChecked(True)
                tool.on_show_3d()
                shapes = tool.view3d.excellon_shapes

                def assert_holes(geometry):
                    self.assertEqual(len(shapes.data), 1)
                    points = next(iter(shapes.data.values()))['line_pts']
                    self.assertEqual(tuple(points.min(axis=0)), geometry.bounds[:2])
                    self.assertEqual(tuple(points.max(axis=0)), geometry.bounds[2:])

                if not existing:
                    self.assertFalse(shapes.data)
                    root.appendRow(QtGui.QStandardItem('drills'))
                assert_holes(holes)
                tool.ui.avoid_exc_holes_cb.setChecked(False)
                self.assertFalse(shapes.data)
                tool.ui.avoid_exc_holes_cb.setChecked(True)
                assert_holes(holes)
                root.appendRow(QtGui.QStandardItem('other'))
                tool.ui.avoid_exc_combo.setCurrentIndex(1)
                assert_holes(other_holes)
                root.removeRow(1)
                assert_holes(holes)
                root.removeRow(0)
                self.assertFalse(shapes.data)
                root.appendRow(QtGui.QStandardItem('drills'))
                self.assertTrue(shapes.data)
                app.ui.plot_tab_area.indexOf.return_value = -1
                tool.on_plugin_cleanup()
                self.assertFalse(shapes.data)
                self.assertIsNone(shapes.parent)

    def test_existing_and_later_loaded_excellon_are_selected(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                app = make_app()
                app.collection.setItem(1, QtGui.QStandardItem('Excellon'))
                root = app.collection.item(1)
                if existing:
                    root.appendRow(QtGui.QStandardItem('drills'))
                tool = ToolGCodeSender(app)
                tool.build_ui()
                combo = tool.ui.avoid_exc_combo
                if not existing:
                    root.appendRow(QtGui.QStandardItem('drills'))
                self.assertEqual(combo.currentText(), 'drills')
                root.appendRow(QtGui.QStandardItem('other drills'))
                self.assertEqual(combo.currentText(), 'drills')
                root.removeRow(0)
                self.assertEqual(combo.currentText(), 'other drills')
                app.collection.clear()
                app.collection.insertRows(0, 5)
                app.collection.setItem(1, QtGui.QStandardItem('Excellon'))
                app.collection.item(1).appendRow(QtGui.QStandardItem('new project drills'))
                self.assertEqual(combo.count(), 1)
                self.assertEqual(combo.currentText(), 'new project drills')

    def test_reset_and_close_invalidate_map(self):
        tool = ToolGCodeSender(make_app())
        tool.build_ui()
        for action in ('reset', 'close'):
            with self.subTest(action=action):
                tool.levelling.al_heights_valid = True
                tool.levelling._al_map_imported = True
                tool.levelling._al_map_frame = ('G54', (0, 0, 0), False)
                with patch('appPlugins.Common.levelling_core.ShapeCollection'):
                    if action == 'reset':
                        tool.ui.reset_button.click()
                    else:
                        tool.on_plugin_cleanup()
                self.assertFalse(tool.levelling.al_heights_valid)
                self.assertIsNone(tool.levelling._al_map_frame)
                self.assertFalse(tool.levelling._al_map_imported)


class SenderStartWorkflowTest(unittest.TestCase):
    def test_program_end_before_arc_refuses_start_and_restart(self):
        from appPlugins.ToolGcodeSender import SenderGen
        from tests.grbl_stream_helpers import make_stream_tool
        source = 'G21 G90 G0 X90 Y0 Z5\nG91\nM3(end) 0\nG2 X-10 Y0 I-5 J0 F100'
        tool = make_stream_tool(FakeGrbl(), source=source)
        tool.app.options['tools_grbl_arc_mode'] = 'split'
        prepared = SenderGen.prepare_job(tool._start_inputs(None, apply_profile=False), None)
        self.assertTrue(prepared.error)
        self.assertFalse(prepared.lines)
        restart = SenderGen.prepare_restart(SenderGen.clean_lines(source), 4, 5, 'MM', 4)
        self.assertTrue(restart.error)

    def test_program_end_refuses_an_output_start_after_end(self):
        from appPlugins.ToolGcodeSender import SenderGen
        from tests.grbl_stream_helpers import make_stream_tool
        for end, tail in (('M30', 'M3 S9000'), ('M2', 'M8'), ('M02', 'M04 S12000'),
                          ('m30', 'm03 s9000'), ('M30', 'M7'), ('M30', 'M62 P1'),
                          ('M2', 'M64 P2'), ('M30', 'N10 M08'), ('M3/0', 'M/3 S9000'),
                          ('M2.0001', 'M8.0001'),
                          ('M30', 'M67 E0 Q0.5'), ('M2', 'M68 E1 Q-1')):
            with self.subTest(end=end, tail=tail):
                source = 'G21 G90\nG0 X0 Y0\nG1 X1 F100\n%s\n%s' % (end, tail)
                tool = make_stream_tool(FakeGrbl(), source=source)
                prepared = SenderGen.prepare_job(tool._start_inputs(None, apply_profile=False), None)
                self.assertTrue(prepared.error)
                self.assertFalse(prepared.lines)
                restart = SenderGen.prepare_restart(SenderGen.clean_lines(source), 4, 5, 'MM', 4)
                self.assertTrue(restart.error)

    def test_program_end_keeps_comments_and_output_stops_valid(self):
        from appPlugins.ToolGcodeSender import SenderGen
        from tests.grbl_stream_helpers import make_stream_tool
        for end, tail in (('M30', '(M3 S9000)'), ('M2', '; M8'), ('M30', 'M5 M9'),
                          ('M30', 'M05\nM09'), ('M30', 'M63 P1'), ('M30', 'M65 P2'),
                          ('M30', 'M30'), ('M30', 'M2'), ('M30', 'M67 E0 Q0'), ('M2', 'M68 E1 Q0.0')):
            with self.subTest(end=end, tail=tail):
                source = 'G21 G90\nG0 X0 Y0\nG1 X1 F100\n%s\n%s' % (end, tail)
                tool = make_stream_tool(FakeGrbl(), source=source)
                prepared = SenderGen.prepare_job(tool._start_inputs(None, apply_profile=False), None)
                self.assertFalse(prepared.error)
                restart = SenderGen.prepare_restart(SenderGen.clean_lines(source), 1, 5, 'MM', 4)
                self.assertFalse(restart.error)

    def test_restart_needs_a_line_for_the_spindle_dwell(self):
        from appPlugins.ToolGcodeSender import SenderGen
        head = ['G21 G90 G94 G17 G54 M5 M9 G49', 'G0 X0 Y0 Z5']
        for cut in ('M3 S10000 G1 X10 F100', 'M3 S10000 G2 I5 J0 F100'):
            with self.subTest(cut=cut):
                with self.assertRaisesRegex(ValueError, 'dwell'):
                    SenderGen.restart_preamble(head + [cut], 3, 5.0, 'MM', spindle_dwell=3.0)
        resumed = SenderGen.restart_preamble(head + ['M3 S10000', 'G1 X10 F100'], 3, 5.0, 'MM',
                                             spindle_dwell=3.0)[1]
        self.assertIn('M3 S10000 G4 P3', resumed)

    def test_linear_or_unknown_a_before_units_needs_start_confirmation(self):
        from appPlugins.ToolGcodeSender import SenderGen
        from tests.grbl_stream_helpers import make_stream_tool
        for mode in ('send', 'split'):
            for axes, settings, can_start in (
                    ('XYZA', {376: 0}, False), ('XYZA', {376: 1}, True),
                    ('XYZA', {}, False), ('XYZ', {}, True)):
                with self.subTest(mode=mode, axes=axes, settings=settings):
                    tool = make_stream_tool(FakeGrbl(), source='G0 A1\nG21')
                    tool.grbl._grbl_identity = {'firmware': 'grblHAL', 'axis_letters': axes}
                    tool._grbl_settings = settings
                    tool.app.options['tools_grbl_arc_mode'] = mode
                    inputs = tool._start_inputs(None, apply_profile=False)
                    start = SenderGen.JobStart(units='IN')
                    prepared = SenderGen.prepare_job(inputs, None, live_start=lambda: (start, None))
                    self.assertIsNone(prepared.error)
                    self.assertEqual(prepared.lines, ['G0 A1', 'G21'])
                    with patch('appPlugins.ToolGcodeSender.Sender.FCMessageBox'):
                        self.assertEqual(tool._confirm_units(prepared), can_start)
                        tool._target().units = 'IN'
                        # The simulator starts in mm but does not inherit the live controller's linear A.
                        self.assertTrue(tool.build_stream_job(apply_profile=False, rules=('native', (128, 80))))

    def test_check_changed_during_preparation_requires_fresh_start(self):
        for check in (False, True):
            with self.subTest(check=check):
                tool, target, fake = self.make_tool()
                tool.ui.autolevel_cb.get_value.return_value = False
                tool.ui.check_mode_cb.get_value.return_value = check
                queued = []
                tool.app.worker_task.emit.side_effect = queued.append
                tool.on_start()
                self.assertTrue(queued)
                tool.ui.check_mode_cb.get_value.return_value = not check
                while queued:
                    queued.pop(0)['fcn']()
                self.assertEqual(fake.written, [])

    def test_cancelled_export_preserves_active_program(self):
        from tests.grbl_stream_helpers import make_stream_tool
        from tests.test_grbl_toolchange import ToolPauseFake
        fake = ToolPauseFake()
        tool = make_stream_tool(fake, source='G21 G90\nG0 X0 Y0 Z5\nT2 M6\n/ G1 X30 F100')
        tool._target().z_move = 5
        tool.ui.block_delete_cb.get_value.return_value = False
        launch = []
        tool._start_stream_thread = launch.append
        tool.on_start()
        tool.ui.block_delete_cb.get_value.return_value = True
        with patch('appPlugins.ToolGcodeSender.Sender.FCFileSaveDialog.get_saved_filename', return_value=('', '')):
            tool.on_save_levelled_gcode()
        self.assertIn('G1 X30 F100', tool.job_lines)
        from tempfile import TemporaryDirectory
        from pathlib import Path
        original = tool._target().source_file
        tool._target().source_file = 'G21 G90\nG1 X99 F100'
        tool._reload_console_program(tool._target())
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'replacement.nc'
            with patch('appPlugins.ToolGcodeSender.Sender.FCFileSaveDialog.get_saved_filename',
                       return_value=(str(path), '')):
                tool.on_save_levelled_gcode()
            self.assertIn('G1 X99 F100', path.read_text())
        launch.pop()()
        self.assertNotIn('G1 X30 F100', fake.commands())
        tool._on_resume_button()
        self.assertEqual(launch, [])  # the selected source no longer matches the paused job
        tool._target().source_file = original
        tool._on_resume_button()
        launch.pop()()
        self.assertIn('G1 X30 F100', fake.commands())
        self.assertNotIn('G1 X99 F100', fake.commands())

    def test_edited_segmented_job_follows_midpoint_height(self):
        import tempfile
        from pathlib import Path
        from appPlugins.Common.gcode_segment import _words
        tool, target, fake = self.make_tool()
        text = 'G21\nG90\nG0 X0 Y5 Z2\nG1 Z-0.1 F100\nG1 X10 Y5'
        tool.app.options['tools_grbl_seg_len'] = 1.0
        tool._edited_program = dict(target=target, base=target.source_file, text=text)
        tool.on_start()
        tool.app.plotcanvas3d = fake_canvas()
        tool.preview_ready_sig.emit.side_effect = tool._on_preview_ready
        tool.on_show_3d()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'cut.nc'
            tool.grbl._grbl_connected = False
            with patch('appPlugins.ToolGcodeSender.Sender.FCFileSaveDialog.get_saved_filename', return_value=(str(path), '')):
                tool.on_save_levelled_gcode()
            for output in (fake.commands(), path.read_text().splitlines()):
                points = [dict(_words(line)) for line in output]
                self.assertTrue(any(p.get('X') == 5 and abs(p.get('Z', -99) - 0.1) < 0.001 for p in points), points)
        self.assertTrue(any(abs(x - 5) < 0.001 and abs(z - 0.1) < 0.001
                            for _, _, (x, y, z), _ in tool.view3d._segments))

    def test_console_edit_and_revert_use_operator_options(self):
        tool, target, _fake = self.make_tool()
        target.source_file = 'G0 X0\n/ G1 X2\nM1'
        tool.action_allowed = lambda action: None
        tool.ui.block_delete_cb.get_value.return_value = True
        tool.ui.optional_stop_cb.get_value.return_value = True
        for move, action in [('G0 X1', lambda: tool.on_program_applied(target.source_file.replace('X0', 'X1'))),
                             ('G0 X0', tool.on_program_reverted)]:
            action()
            self.assertEqual(tool._console().program_view.toPlainText().splitlines(), [move, 'M0'])

    def test_restart_inherited_full_circle(self):
        from appPlugins.ToolGcodeSender import SenderGen
        lines = ['G21 G90 G94 G17 G54 G49 M5 M9', 'G0 X0 Y0 Z2', 'G2 X2 I1 F100', 'I-1 J0']
        self.assertEqual(SenderGen.restart_preamble(lines, 4, 2, 'MM')[1], ['G2 I-1 J0'])

    def make_tool(self, **fake_options):
        fake = FakeGrbl(**fake_options)
        tool, target = make_levelled_stream_tool(fake)
        tool._choose_height_map = MagicMock(return_value='existing')
        tool.ui.ptravelz_entry.get_value.return_value = 2.0
        tool.ui.pdepth_entry.get_value.return_value = -1.0
        tool.ui.feedrate_probe_entry.get_value.return_value = 100.0
        tool.ui.precision_probe_cb.get_value.return_value = False
        return tool, target, fake

    def test_missing_map_probes_then_levels_and_streams(self):
        tool, target, fake = self.make_tool()
        tool.levelling.al_heights_valid = False
        operations = spy_reserve(tool)
        tool.on_start()
        self.assertEqual(operations, ['probe', 'frame', 'stream'])
        self.assertEqual(fake.probe_count, len(tool.levelling.al_voronoi_geo_storage))
        self.assertTrue(tool.levelling.al_heights_valid)
        self.assertEqual(tool.job_map_generation, tool.levelling._al_generation)
        commands = fake.commands()
        self.assertLess(max(i for i, cmd in enumerate(commands) if cmd.startswith('G38.2')),
                        next(i for i, cmd in enumerate(commands) if cmd.startswith('M03')))
        self.assertEqual(target.source_file, JOB)
        tool._choose_height_map.assert_not_called()

    def test_existing_map_choice_can_reuse_regenerate_or_cancel(self):
        for choice, expected in (('existing', ['frame', 'stream']),
                                 ('new', ['probe', 'frame', 'stream']), ('cancel', [])):
            with self.subTest(choice=choice):
                tool, _target, fake = self.make_tool()
                tool._choose_height_map.return_value = choice
                operations = spy_reserve(tool)
                tool.on_start()
                self.assertEqual(operations, expected)
                self.assertEqual(fake.probe_count > 0, choice == 'new')

    def test_failed_probe_never_streams(self):
        tool, _target, fake = self.make_tool(fail_probe_at=2)
        tool.levelling.al_heights_valid = False
        operations = spy_reserve(tool)
        tool.on_start()
        self.assertEqual(operations, ['probe'])
        self.assertFalse(tool.levelling.al_heights_valid)
        self.assertFalse(any(cmd.startswith('M03') for cmd in fake.commands()))

    def test_queued_probe_results_are_published_before_continuing(self):
        tool, _target, _fake = self.make_tool()
        tool.levelling.al_heights_valid = False
        events = []
        tool.al_result_ready_sig.emit.side_effect = lambda result: events.append(('result', result))
        tool.probe_finished_sig.emit.side_effect = lambda op, ctx: events.append(('finished', op, ctx))
        operations = spy_reserve(tool)
        tool.on_start()
        self.assertEqual(operations, ['probe'])
        self.assertIsNone(tool.grbl._grbl_op)
        self.assertEqual([event[0] for event in events], ['result', 'finished'])
        tool.levelling._on_al_result_ready(events[0][1])
        tool._on_probe_finished(events[1][1], events[1][2])
        self.assertEqual(operations, ['probe', 'frame', 'stream'])

    def test_height_map_dialog_has_explicit_choices(self):
        tool, _target, _fake = self.make_tool()
        for choice in ('new', 'existing', 'cancel'):
            with self.subTest(choice=choice):
                buttons = [object(), object(), object()]
                box = MagicMock()
                box.addButton.side_effect = buttons
                box.clickedButton.return_value = buttons[('new', 'existing', 'cancel').index(choice)]
                with patch('appPlugins.ToolGcodeSender.Sender.FCMessageBox', return_value=box):
                    self.assertEqual(ToolGCodeSender._choose_height_map(tool), choice)
                box.setDefaultButton.assert_called_once_with(buttons[2])

    def test_check_mode_without_a_map_and_source_change_while_choosing_never_start(self):
        for case in ('check mode without a map', 'source change while choosing'):
            with self.subTest(case=case):
                tool, _target, fake = self.make_tool()
                if case == 'check mode without a map':
                    tool.levelling.al_heights_valid = False
                    tool.ui.check_mode_cb.get_value.return_value = True
                else:
                    tool._choose_height_map.side_effect = lambda: (tool.levelling._clear_probe_data(), 'existing')[1]
                tool.on_start()
                self.assertEqual(fake.commands(), [])

    def test_close_during_probe_prevents_stream(self):
        tool, _target, fake = self.make_tool()
        tool.levelling.al_heights_valid = False
        def close_after_probe():
            if fake.probe_count:
                fake.read_hook = None
                tool.on_plugin_cleanup()

        fake.read_hook = close_after_probe
        operations = spy_reserve(tool)
        tool.on_start()
        self.assertEqual(operations, ['probe'])
        self.assertFalse(tool.levelling.al_heights_valid)


class SenderPreviewWorkerTest(unittest.TestCase):
    def test_preview_uses_project_units_and_operator_block_settings(self):
        source = 'g20\ng90\ng0 x0 y0 z0\ng1 x1 y0 z0 f10\n/ g1 x2\ng21\ng1 x60 y0 z0\nm1\n'
        for delete, stop, inch_end in ((False, True, 50.8), (True, False, 25.4)):
            with self.subTest(delete=delete, stop=stop):
                tool = show_tool(source.splitlines(), 'send')
                tool._target().gcode_imported = True
                tool._target().obj_options['gcode_units'] = 'IN'
                tool.ui.block_delete_cb.get_value.return_value = delete
                tool.ui.optional_stop_cb.get_value.return_value = stop
                tool.on_show_3d()
                self.assertEqual('m0' in [line.lower() for line in tool.job_lines], stop)
                self.assertEqual(any('x2' in line.lower() for line in tool.job_lines), not delete)
                ends = [segment[2][0] for segment in tool.view3d._segments]
                self.assertAlmostEqual(ends[-2], inch_end)
                self.assertAlmostEqual(ends[-1], 60.0)
                self.assertEqual(tool.job_line_numbers[-1], 8 if stop else 7)

    def test_imported_inch_levelling_uses_the_project_height_map_units(self):
        from appParsers.ParseGCode import convert_gcode_units
        from appPlugins.Common.gcode_segment import _words
        plain, _target = make_levelled_stream_tool(FakeGrbl())
        self.assertTrue(plain.build_stream_job())
        tool, target = make_levelled_stream_tool(FakeGrbl())
        target.source_file = convert_gcode_units(target.source_file, 1 / 25.4, 'IN', decimals=7)
        target.gcode_imported = True
        target.obj_options['gcode_units'] = 'IN'
        self.assertTrue(tool.build_stream_job(), tool.app.inform.emit.call_args_list)
        plain_z = next(v for line in plain.job_lines if line.startswith('G01 Z') for k, v in _words(line) if k == 'Z')
        inch_z = next(v for line in tool.job_lines if line.startswith('G01 Z') for k, v in _words(line) if k == 'Z')
        self.assertAlmostEqual(inch_z * 25.4, plain_z, delta=0.002)

    def test_inch_job_splits_moves_and_arcs_at_the_mm_lengths(self):
        from appPlugins.Common.gcode_segment import _words
        tool, target = make_levelled_stream_tool(FakeGrbl())
        target.units = tool.levelling._al_data_units = tool.app.app_units = 'IN'
        target.gcode_imported = True
        target.obj_options['gcode_units'] = 'IN'
        target.source_file = target.source_file.replace('G21', 'G20').replace(
            'G01 X9.0000 Y6.0000\n', 'G01 X9.0000 Y6.0000\nG03 X9.0000 Y0.0000 I0.0000 J-3.0000\n')
        self.assertTrue(tool.build_stream_job(), tool.app.inform.emit.call_args_list)
        x = y = 0.0
        cuts, arc_pieces = [], []
        in_arc = False
        for line in tool.job_lines:
            words = dict(_words(line))
            nx, ny = words.get('X', x), words.get('Y', y)
            # the moves after the Z plunge: the straight cuts up to (9, 6), then the arc
            if words.get('G') != 0 and (x, y) != (nx, ny):
                (arc_pieces if in_arc else cuts).append(math.hypot(nx - x, ny - y))
                in_arc = in_arc or (abs(nx - 9) < 1e-3 and abs(ny - 6) < 1e-3)
            x, y = nx, ny
        # the options are 1 mm (straight cuts) and 0.5 mm (arcs), also in an inch job
        self.assertTrue(cuts and arc_pieces)
        self.assertLess(max(cuts), 1.0 / 25.4 + 1e-3)
        self.assertLess(max(arc_pieces), 0.5 / 25.4 + 1e-3)

    def test_closed_plugin_discards_queued_preview(self):
        tool = show_tool(SPLIT_ARC_JOB, 'send')
        queued = []
        tool.app.worker_task.emit.side_effect = queued.append
        tool.on_show_3d()
        view = tool.view3d
        tool.app.ui.plot_tab_area.indexOf.return_value = -1
        tool.on_plugin_cleanup()
        queued[0]['fcn']()
        self.assertIsNone(tool.view3d)
        self.assertEqual(view._segments, [])


class SenderMachineProfileBlockTest(unittest.TestCase):
    """With an active profile the Sender checks (and, with the calibration on, corrects) the stream, the restart and
    Save levelled G-code; the live probe commands the points through the correction."""

    def make_tool(self, folder, correction, levelled=False, source=None, fake_cls=FakeGrbl, bed=300.0, heights=None):
        from appCommon.machine_profile.output import calibration_hash
        from appCommon.machine_profile.profile import MachineProfile, save_profile
        from tests.grbl_stream_helpers import make_stream_tool
        calibration = {'matrix': [[1.0, 0.01], [0.0, 1.0]], 'enabled': correction}
        profile = MachineProfile(name='Cal', bed_x=bed, bed_y=300.0, z_travel=40.0,
                                 work_offset=(0.0, 0.0, -20.0), calibration=calibration)
        save_profile(profile, folder)
        fake = fake_cls(heights=heights, replies={
            '$G': ['[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]', 'ok'],
            '$#': ['[G54:0.000,0.000,-20.000]', '[G55:0.000,0.000,0.000]', '[G56:0.000,0.000,0.000]',
                   '[G57:0.000,0.000,0.000]', '[G58:0.000,0.000,0.000]', '[G59:0.000,0.000,0.000]',
                   '[G28:0.000,0.000,0.000]', '[G30:0.000,0.000,0.000]', '[G92:0.000,0.000,0.000]',
                   '[TLO:0.000]', 'ok']})
        fake.offset = profile.work_offset
        fake.z = 20.0     # start at machine Z zero
        if levelled:
            tool = make_levelled_stream_tool(fake, **({} if source is None else {'text': source}))[0]
        else:
            tool = make_stream_tool(fake)
        # these tests are about the correction: the M6 lines go to the controller as they are
        tool.app.options.update({'global_machine_profile': 'Cal', 'global_machine_profiles_folder': folder,
                                 'tools_grbl_m6_policy': 'send'})
        if levelled:
            tool._al_map_calibration = calibration_hash(profile)       # the map was probed under this correction
        tool.grbl._grbl_report_inches = False        # $13 was read: the positions of the controller are in mm
        tool.ui.ptravelz_entry.get_value.return_value = 2.0
        tool.ui.pdepth_entry.get_value.return_value = -1.0
        tool.ui.feedrate_probe_entry.get_value.return_value = 100.0
        tool.ui.precision_probe_cb.get_value.return_value = False
        return tool, fake

    def refused(self, tool):
        return [m for m in tool.app.inform.emit.call_args_list if 'corrects XY' in str(m)]

    MARKED = ('G21\nG90\nG0 X10 Y10\n(MP:FIXED BEGIN toolchange)\nG0 X0 Y0\nM6\n(MP:FIXED END)\n'
              'G1 X20 Y10 F100\n')
    RESTART = 'G21 G54 G17 G49 M9\nG90\nG94\nF100\nM3 S1000\nG0 Z5\nG0 X10 Y10\nG1 Z-1\nG1 X20 Y10\nG1 X30 Y10\n'

    OUT_OF_BED = 'G21\nG90\nG0 Z-5\nG0 X10 Y10\nG0 X500 Y10\n'

    @staticmethod
    def streamed(fake):
        """The lines of the job that the fake controller got (not the status polls and the state queries)."""
        return [cmd for cmd in fake.commands() if cmd != '?' and not cmd.startswith('$')]

    def make_stream(self, folder, correction, source, fake_cls=FakeGrbl):
        from tests.grbl_stream_helpers import make_stream_tool
        tool, fake = self.make_tool(folder, correction, fake_cls=fake_cls)
        stream = make_stream_tool(fake, source=source)
        stream.app.options.update(tool.app.options)
        stream.grbl._grbl_report_inches = False
        stream._confirm_profile_stream = MagicMock(return_value=True)
        return stream, fake

    def test_stream_is_corrected_with_the_calibration_on_and_a_marked_station_stays(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            tool, fake = self.make_stream(folder, True, self.MARKED)
            tool.on_start()
            self.assertEqual(tool.job_lines, ['G21', 'G90', 'G0 X10.1000 Y10.0000', 'G0 X0 Y0', 'M6',
                                              'G1 X20.1000 Y10.0000 F100'])
            self.assertIn('G0 X10.1000 Y10.0000', fake.commands())
            self.assertIn('G0 X0 Y0', fake.commands())
        with tempfile.TemporaryDirectory() as folder:
            tool, fake = self.make_stream(folder, False, self.MARKED)
            tool.on_start()
            self.assertEqual(tool.job_lines, ['G21', 'G90', 'G0 X10 Y10', 'G0 X0 Y0', 'M6', 'G1 X20 Y10 F100'])

    def test_rejected_stream_and_declined_confirmation_do_not_start_the_stream(self):
        import tempfile
        for case in ('rejected stream', 'declined confirmation'):
            corrections = (True, False) if case == 'rejected stream' else (True,)
            for correction in corrections:
                with self.subTest(case=case, correction=correction), tempfile.TemporaryDirectory() as folder:
                    source = self.OUT_OF_BED if case == 'rejected stream' else self.MARKED
                    tool, fake = self.make_stream(folder, correction, source)
                    if case == 'rejected stream':
                        tool.on_start()
                        self.assertEqual(self.streamed(fake), [])
                        self.assertIsNone(tool.grbl._grbl_op)
                        self.assertTrue([m for m in tool.app.inform.emit.call_args_list if 'not started' in str(m)])
                    else:
                        tool._confirm_profile_stream.return_value = False
                        tool.on_start()
                        self.assertTrue(tool._confirm_profile_stream.called)
                        self.assertEqual(self.streamed(fake), [])
                        self.assertIsNone(tool.grbl._grbl_op)

    def test_start_checks_inherited_incremental_mode_and_keeps_unknown_modes_unverified(self):
        import tempfile
        from appCommon.machine_profile.facts import active_profile_of
        from appCommon.machine_profile.records import CheckStatus
        for modal, source, rejected in (
                ('G91', 'G0 X200 Y10\nG0 X200\n', True),
                ('G91', 'G90 G0 X200 Y10\nG0 X200\n', False)):
            with self.subTest(modal=modal, source=source), tempfile.TemporaryDirectory() as folder:
                tool, fake = self.make_stream(folder, False, source)
                fake.replies['$G'] = ['[GC:G0 G54 G17 G21 %s G94 M5 M9 T0 F0 S0]' % modal, 'ok']
                tool.on_start()
                self.assertEqual(not bool(self.streamed(fake)), rejected)
        with tempfile.TemporaryDirectory() as folder:
            tool, fake = self.make_stream(folder, False, 'G0 X10 Y10\n')
            fake.replies['$G'] = ['[GC:G54 G21]', 'ok']
            op = tool.grbl._grbl_reserve('stream', motion=True)
            outcome = tool._profile_compute('G0 X10 Y10\n', tool._target(), active_profile_of(tool.app), op)
            self.assertIsNot(outcome.result.status, CheckStatus.CHECKED)
            tool.grbl._grbl_release(op)
        # the feed mode is inherited too: in G93 the F word is not mm/min
        with tempfile.TemporaryDirectory() as folder:
            feed = 'G21\nG90\nG0 X10 Y10\nG1 X20 F20\n'
            tool, fake = self.make_stream(folder, False, feed)
            profile = active_profile_of(tool.app)
            op = tool.grbl._grbl_reserve('stream', motion=True)
            outcome = tool._profile_compute(feed, tool._target(), profile, op)
            self.assertIs(outcome.result.status, CheckStatus.CHECKED)
            fake.replies['$G'] = ['[GC:G0 G54 G17 G21 G90 G93 M5 M9 T0 F0 S0]', 'ok']
            # a changed feed mode refuses the Start
            self.assertTrue(tool.live_setup_changed(outcome.setup_key, op, profile, tool._target().pp_geometry_name))
            outcome = tool._profile_compute(feed, tool._target(), profile, op)
            self.assertIsNot(outcome.result.status, CheckStatus.CHECKED)
            tool.grbl._grbl_release(op)
            tool.grbl._grbl_release(op)

    def test_restart_keeps_the_prepared_program_and_is_not_corrected_again(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            tool, fake = self.make_stream(folder, True, self.RESTART)
            tool.app.collection.get_by_name.return_value.z_move = 5.0
            tool._choose_start_line = MagicMock(return_value=10)
            tool.on_start()
            commands = self.streamed(fake)
            self.assertIn('G0 X20.1000 Y10.0000', commands)       # the preamble position: corrected once
            self.assertNotIn('G0 X20.2010 Y10.0000', commands)
            self.assertEqual(commands[-1], 'G1 X30.1000 Y10.0000')
        with tempfile.TemporaryDirectory() as folder:
            tool, fake = self.make_stream(folder, True, self.RESTART.replace('G1 X30 Y10', 'G1 X900 Y10'))
            tool.app.collection.get_by_name.return_value.z_move = 5.0
            tool._choose_start_line = MagicMock(return_value=10)
            tool.on_start()
            self.assertEqual(self.streamed(fake), [])           # the resumed part is checked too

    def test_levelled_stream_is_corrected_after_the_levelling(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            plain = make_levelled_stream_tool(FakeGrbl())[0]
            plain.on_start()
            tool, fake = self.make_tool(folder, True, levelled=True)
            tool.levelling._al_map_frame = ('G54', (0.0, 0.0, -20.0), False)    # the work offset of the fake controller
            tool._confirm_profile_stream = MagicMock(return_value=True)
            tool.on_start()
            self.assertTrue(tool.job_lines, tool.app.inform.emit.call_args_list)
            self.assertEqual(len(tool.job_lines), len(plain.job_lines))
            self.assertNotEqual(tool.job_lines, plain.job_lines)
            self.assertIn('G00 X1.0100 Y1.0000', tool.job_lines)
            self.assertTrue(fake.commands())

    LEVELLED_MARKED = ('G21\nG90\nG94\nF300\nM03 S10000\nG00 Z2.0000\nG00 X1.0000 Y1.0000\n'
                       '(MP:FIXED BEGIN toolchange)\nG00 X4.0000 Y4.0000\nM6\n(MP:FIXED END)\n'
                       'G01 Z-0.1000 F300\nG01 X3.0000 Y1.0000\nG00 Z2.0000\nM05\nM2\n')

    def test_levelled_stream_keeps_the_fixed_station_and_corrects_the_cut(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            tool, _fake = self.make_tool(folder, True, levelled=True, source=self.LEVELLED_MARKED)
            tool.levelling._al_map_frame = ('G54', (0.0, 0.0, -20.0), False)
            tool._confirm_profile_stream = MagicMock(return_value=True)
            tool.on_start()
            self.assertTrue(tool.job_lines, tool.app.inform.emit.call_args_list)
            self.assertIn('G00 X4.0000 Y4.0000', tool.job_lines)         # the station keeps its machine position
            self.assertFalse([line for line in tool.job_lines if 'X4.04' in line])
            self.assertTrue([line for line in tool.job_lines if line.startswith('G01 X3.0100 Y1.0000')])
            self.assertFalse([line for line in tool.job_lines if 'MP:' in line])

    def test_corrected_plain_job_keeps_the_line_map_and_arc_chords_map_to_the_arc(self):
        import tempfile
        source = 'G21\nG90\nG91.1\nG17\nG0 X20 Y10\nG2 X10 Y20 I-10 J0 F100\nG1 X15 Y15\n'
        with tempfile.TemporaryDirectory() as folder:
            tool, _fake = self.make_stream(folder, True, source)
            tool.on_start()
            numbers = tool.job_line_numbers
            self.assertEqual(len(numbers), len(tool.job_lines))
            self.assertGreater(numbers.count(6), 2, (numbers, tool.job_lines, tool.app.inform.emit.call_args_list))
            self.assertEqual(numbers[:5], [1, 2, 3, 4, 5])
            self.assertEqual(set(numbers[4:-1]) - {5}, {6})
            self.assertEqual(numbers[-1], 7)

    # 30 mm below the work zero of the profile (Z -20): machine Z -30 without a tool length offset
    TOOL_CHANGE = 'G21\nG90\nG0 Z5\nM6\nG0 X10 Y10\nG0 Z-10\n'

    @staticmethod
    def run_tool_change(tool, fake, command, route, reply=None):
        """Stream TOOL_CHANGE: at the M6 queue the touch-off `command`, then press Resume through `route`. A refused
        Resume is followed by Stop (the fake controller would wait for ever). `reply`: the lines that the controller
        answers to `$#` from then on. A route that returns a thread (the GUI thread of the user, which waits for
        the stream worker) is waited for before the Stop."""
        state = {'queued': False, 'tried': False, 'thread': None}
        tool.grbl._grbl_caps = {**(tool.grbl._grbl_caps or {}), 'manual_tool_change': True}   # a native M6

        def operator():
            if (not (fake.tool_waiting and tool.grbl._grbl_tool_change_pending) or
                    tool.grbl._grbl_tool_command_busy):
                return
            tool.grbl._controller_state = 'Tool'     # the controller reports the Tool state while it waits
            if state['thread'] is not None and state['thread'].is_alive():
                return
            if not state['queued']:
                state['queued'] = True
                if reply is not None:
                    fake.replies['$#'] = reply
                tool._grbl_queue_tool_command(command)
            elif not state['tried']:
                state['tried'] = True
                state['thread'] = route(tool)
            elif b'~' not in fake.written:
                tool.on_grbl_stop()
        fake.read_hook = operator
        tool.on_start()

    RESUME_ROUTES = (('Hold/Resume button',
                      lambda tool: SenderMachineProfileBlockTest.gui_thread(tool._on_hold_resume_button)),)

    def test_native_tool_change_rechecks_fresh_jog_position_and_units(self):
        import tempfile
        from tests.test_grbl_job_control import ToolChangeFake
        from tests.grbl_stream_helpers import ended_how

        class JogFake(ToolChangeFake):
            def _answer(self, cmd):
                if cmd == '~':
                    self.replies.pop('?', None)
                if cmd.startswith('$J='):
                    self.replies['$G'] = ['[GC:G0 G54 G17 G20 G91 G94 M5 M9 T0 F0 S0]', 'ok']
                    factor = 25.4 if self.report_inches else 1.0
                    # $10=0: WPos, and most reports have no WCO (the G54 offset of make_tool is Z-20)
                    key, z = ('WPos', 10) if self.wpos else ('MPos', -10)
                    self.replies['?'] = ['<Tool|%s:%.6f,%.6f,%.6f|FS:0,0>' %
                                         (key, self.jog_x / factor, 10 / factor, z / factor)]
                super()._answer(cmd)

        for inches, x, rejected, wpos in ((False, 290.0, True, False), (True, 100.0, False, False),
                                          (False, 290.0, True, True), (False, 100.0, False, True),
                                          (True, 100.0, False, True)):
            with self.subTest(inches=inches, x=x, wpos=wpos), tempfile.TemporaryDirectory() as folder:
                source = 'G21\nG90\nG0 X10 Y10 Z5\nM6\nG91 G0 X1\n'
                tool, fake = self.make_stream(folder, False, source, JogFake)
                fake.jog_x = x
                fake.report_inches = inches
                fake.wpos = wpos
                tool.grbl._grbl_report_inches = inches
                if inches:
                    fake.replies['$#'][0] = '[G54:0,0,%.8f]' % (-20 / 25.4)
                tool._confirm_profile_resume = MagicMock(return_value=True)
                self.run_tool_change(tool, fake, '$J=G21 G91 X1 F100',
                                     lambda t: self.gui_thread(t._on_resume_button))
                self.assertEqual(b'~' not in fake.written, rejected,
                                 (fake.commands(), tool.app.inform.emit.call_args_list))
                if not rejected:
                    self.assertEqual(ended_how(tool), 'finished')

    def test_wpos_reports_without_wco_start_and_a_changed_offset_is_still_refused(self):
        """$10=0: WCO is in some reports only. The offsets of `$#` give the machine position in every read."""
        import tempfile

        class WposFake(FakeGrbl):
            pattern, change, polls = (False,), False, 0

            def _answer(self, cmd):
                if cmd == '?':
                    wco = self.pattern[min(self.polls, len(self.pattern) - 1)]
                    self.polls += 1
                    text = '<Idle|WPos:%.3f,%.3f,%.3f|FS:0,0' % (self.x, self.y, self.z)
                    self._send(text + ('|WCO:%.3f,%.3f,%.3f' % self.offset if wco else '') + '>')
                    return
                super()._answer(cmd)
                if cmd == '$#' and self.change:     # another sender or the pendant sets a new zero after the read
                    self.change = False
                    self.offset = (0.0, 0.0, -19.0)
                    self.z = 19.0       # the machine did not move
                    self.replies['$#'][0] = '[G54:0.000,0.000,-19.000]'

        job = 'G21\nG90\nG94\nF100\nG0 Z5\nG0 X10 Y10\nG1 Z-1\nG1 X20 Y10\nG0 Z5\n'
        for pattern, change in (((False,), False), ((True, False), False), ((False, True), False),
                                ((False,), True), ((True,), True)):
            with self.subTest(pattern=pattern, change=change), tempfile.TemporaryDirectory() as folder:
                tool, fake = self.make_tool(folder, False, fake_cls=WposFake)
                fake.pattern, fake.change = pattern, change
                tool.app.collection.get_by_name.return_value.source_file = job
                tool._confirm_profile_stream = MagicMock(return_value=False)
                tool.on_start()
                texts = [str(m) for m in tool.app.inform.emit.call_args_list]
                tool._confirm_profile_stream.assert_not_called()
                if change:
                    self.assertEqual(self.streamed(fake), [])
                    self.assertTrue([t for t in texts if 'changed after' in t], texts)
                else:
                    self.assertEqual(self.streamed(fake), job.strip().split('\n'), texts)

    def test_tool_change_resume_route_checks_the_tlo_against_the_z_travel(self):
        import tempfile
        from tests.test_grbl_job_control import ToolChangeFake
        from tests.grbl_stream_helpers import ended_how
        for situation, command in (('below travel', 'G43.1 Z-15'), ('safe', 'G43.1 Z-2')):
            for name, route in self.RESUME_ROUTES:
                with self.subTest(situation=situation, route=name), tempfile.TemporaryDirectory() as folder:
                    tool, fake = self.make_stream(folder, False, self.TOOL_CHANGE, ToolChangeFake)
                    tool._confirm_profile_resume = MagicMock(return_value=True)
                    # a TLO below the travel puts the machine Z at -45: travel is 40
                    self.run_tool_change(tool, fake, command, route)
                    if situation == 'below travel':
                        self.assertNotIn(b'~', fake.written)
                        self.assertNotIn(b'G0 Z-10\n', fake.written)
                        texts = [str(m) for m in tool.app.inform.emit.call_args_list]
                        self.assertTrue([t for t in texts if 'resume refused' in t and 'Line 6' in t and 'z_travel' in t], texts)
                        tool.ui.hold_button.setDisabled.assert_called_with(True)
                        tool._confirm_profile_resume.assert_not_called()
                    else:
                        self.assertEqual(fake.written.count(b'~'), 1)
                        self.assertIn(b'G0 Z-10\n', fake.written)
                        self.assertEqual(ended_how(tool), 'finished')

    def test_tool_change_resume_asks_when_the_recheck_has_warnings(self):
        import tempfile
        from tests.test_grbl_job_control import ToolChangeFake
        for answer in (True, False):
            with self.subTest(answer=answer), tempfile.TemporaryDirectory() as folder:
                tool, fake = self.make_stream(folder, False, self.TOOL_CHANGE, ToolChangeFake)
                tool._confirm_profile_resume = MagicMock(return_value=answer)
                # $TPW measures a tool length, and the controller does not report it: the TLO is unverified
                self.run_tool_change(tool, fake, '$TPW', lambda t: self.gui_thread(t._on_resume_button),
                                     reply=['[G54:0.000,0.000,0.000]', '[G92:0.000,0.000,0.000]', 'ok'])
                tool._confirm_profile_resume.assert_called_once()
                self.assertEqual(fake.written.count(b'~'), 1 if answer else 0)

    @staticmethod
    def gui_thread(function):
        """The Resume of the user: the GUI thread waits for the stream worker, which owns the port."""
        thread = threading.Thread(target=function)
        thread.start()
        return thread

    TPW_REPLY = '[G54:0.000,0.000,-20.000]', '[G92:0.000,0.000,0.000]', '[TLO:%.3f]', 'ok'

    def test_resume_after_a_probed_tool_change_uses_the_tlo_of_the_controller(self):
        import tempfile
        from tests.test_grbl_job_control import ToolChangeFake
        from tests.grbl_stream_helpers import ended_how
        for command in ('$TPW', '$TLR'):
            with self.subTest(command=command, tlo=-15.0), tempfile.TemporaryDirectory() as folder:
                tool, fake = self.make_stream(folder, False, self.TOOL_CHANGE, ToolChangeFake)
                tool._confirm_profile_resume = MagicMock(return_value=True)
                reply = [line % -15.0 if '%' in line else line for line in self.TPW_REPLY]
                self.run_tool_change(tool, fake, command, lambda t: self.gui_thread(t._on_resume_button), reply)
                self.assertNotIn(b'~', fake.written)
                self.assertNotIn(b'G0 Z-10\n', fake.written)
                texts = [str(m) for m in tool.app.inform.emit.call_args_list]
                self.assertTrue([t for t in texts if 'resume refused' in t and 'Line 6' in t and 'z_travel' in t], texts)
                tool._confirm_profile_resume.assert_not_called()
            with self.subTest(command=command, tlo=-2.0), tempfile.TemporaryDirectory() as folder:
                tool, fake = self.make_stream(folder, False, self.TOOL_CHANGE, ToolChangeFake)
                tool._confirm_profile_resume = MagicMock(return_value=True)
                reply = [line % -2.0 if '%' in line else line for line in self.TPW_REPLY]
                self.run_tool_change(tool, fake, command, lambda t: self.gui_thread(t._on_resume_button), reply)
                self.assertEqual(fake.written.count(b'~'), 1)
                self.assertIn(b'G0 Z-10\n', fake.written)
                self.assertEqual(ended_how(tool), 'finished')
                tool._confirm_profile_resume.assert_not_called()

    def test_tool_change_without_a_profile_resumes_without_a_check(self):
        from tests.test_grbl_job_control import ToolChangeFake
        from tests.grbl_stream_helpers import make_stream_tool, ended_how
        fake = ToolChangeFake()
        tool = make_stream_tool(fake, source=self.TOOL_CHANGE)
        tool._confirm_profile_resume = MagicMock()
        self.run_tool_change(tool, fake, 'G43.1 Z-15', lambda t: t._on_resume_button())
        self.assertEqual(fake.written.count(b'~'), 1)
        self.assertEqual(ended_how(tool), 'finished')
        tool._confirm_profile_resume.assert_not_called()

    def test_a_profile_that_cannot_be_loaded_refuses_macro_start_and_tool_change_resume(self):
        import tempfile
        from tests.test_grbl_job_control import ToolChangeFake
        from tests.grbl_stream_helpers import make_stream_tool
        with tempfile.TemporaryDirectory() as folder:
            # the job starts with a good profile; the selection is unusable at the Resume
            tool, fake = self.make_stream(folder, False, self.TOOL_CHANGE, ToolChangeFake)

            def resume(t):
                t.app.options['global_machine_profile'] = 'Missing'
                return self.gui_thread(t._on_resume_button)
            self.run_tool_change(tool, fake, 'G43.1 Z-2', resume)
            self.assertNotIn(b'~', fake.written)
            self.assertIn('cannot be loaded', str(tool.app.inform.emit.call_args_list))

            idle = FakeGrbl()
            tool = make_stream_tool(idle, source=self.TOOL_CHANGE)
            tool.app.options.update(global_machine_profile='Missing', global_machine_profiles_folder=folder)
            self.assertFalse(tool._macro_profile_gate(None, ['G0 X1']))
            tool.on_start()
            self.assertNotIn(b'G0 Z5\n', idle.written)

    def test_camera_verify_is_accepted_after_the_status_reports_show_a_move(self):
        from tests.test_camera_calibration import make_camera_tool, payload
        tool = make_camera_tool()
        tool._on_camera_capture(payload(tool, 'spindle'))
        tool._on_camera_capture(payload(tool, 'camera', report={'state': 'Idle', 'mpos': (70.0, 90.0, -5.0)}))
        verify = ((70.0, 90.0), -5.0, 'MM', 1, 'cam-A', 0, False)
        self.assertEqual(tool.camera_calibration.verify(*verify)[1], 'not_moved')
        self.assertIn('did not move', tool._camera_reason_text('not_moved'))

        # only the status path of the controller reports the jog away
        from tests.grbl_stream_helpers import make_stream_tool
        stream = make_stream_tool(FakeGrbl())
        stream.units = 'MM'
        stream.grbl._grbl_report_inches = False
        stream.camera_calibration = tool.camera_calibration
        stream._camera_refresh_ui = MagicMock()
        stream._on_status_report({'state': 'Idle', 'mpos': (20.0, 20.0, -5.0)})
        self.assertNotEqual(stream.camera_calibration.verify(*verify)[1], 'not_moved')

    def test_no_profile_leaves_the_job_lines_unchanged(self):
        from tests.grbl_stream_helpers import make_stream_tool
        tool = make_stream_tool(FakeGrbl(), source=self.MARKED)
        tool.app.options['tools_grbl_m6_policy'] = 'send'
        tool._confirm_profile_stream = MagicMock()
        tool.on_start()
        self.assertEqual(tool.job_lines, ['G21', 'G90', 'G0 X10 Y10', 'G0 X0 Y0', 'M6', 'G1 X20 Y10 F100'])
        tool._confirm_profile_stream.assert_not_called()

    def test_probe_commands_the_mapped_points_and_stores_the_heights_under_the_grid_points(self):
        import tempfile
        from appCommon.machine_profile.facts import active_profile_of
        from appCommon.machine_profile.output import calibration_hash
        for correction in (True, False):
            with self.subTest(correction=correction), tempfile.TemporaryDirectory() as folder:
                shift = 0.05 if correction else 0.0
                heights = {(round(5.0 + shift, 3), 5.0): 0.3, (round(10.0 + 2 * shift, 3), 10.0): 0.4}
                tool, fake = self.make_tool(folder, correction, levelled=True, heights=heights)
                tool.on_grbl_autolevel()
                self.assertEqual(fake.probe_count, 9)
                moves = [cmd for cmd in fake.commands() if cmd.startswith('G0 X')]
                self.assertIn('G0 X%.4f Y5.0000' % (5.0 + shift), moves)
                self.assertEqual('G0 X5.0000 Y5.0000' in moves, not correction)
                by_xy = {(v['point'].x, v['point'].y): v['height']
                     for v in tool.levelling.al_voronoi_geo_storage.values()}
                self.assertAlmostEqual(by_xy[(5.0, 5.0)], 0.3)       # under the grid point
                self.assertAlmostEqual(by_xy[(10.0, 10.0)], 0.4)
                self.assertTrue(tool.levelling.al_heights_valid)
                self.assertEqual(tool._al_map_calibration, calibration_hash(active_profile_of(tool.app)))
                self.assertEqual(tool._al_map_calibration is not None, correction)

    def test_probe_outside_the_bed_after_the_mapping_moves_nothing(self):
        import tempfile
        for correction in (True, False):
            with self.subTest(correction=correction), tempfile.TemporaryDirectory() as folder:
                tool, fake = self.make_tool(folder, correction, levelled=True, bed=8.0)
                tool.on_grbl_autolevel()
                self.assertEqual(fake.probe_count, 0)
                self.assertFalse([cmd for cmd in fake.commands() if cmd.startswith('G0')])
                self.assertTrue([m for m in tool.app.inform.emit.call_args_list if 'probe not started' in str(m)])
                self.assertIsNone(tool.grbl._grbl_op)

    def test_get_height_map_refuses_check_mode_and_a_home_cycle_allows_only_stop(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            tool, fake = self.make_tool(folder, False, levelled=True)
            tool.ui.check_mode_cb.get_value.return_value = True
            tool.on_grbl_autolevel()
            self.assertEqual(fake.probe_count, 0)
            # GRBL 1.1 sends no report while it homes: the state stays 'Alarm'
            tool.grbl._controller_state = 'Alarm'
            tool.grbl._grbl_reserve('home', motion=True)
            self.assertFalse(tool._action_ok('unlock'))
            self.assertTrue(tool._action_ok('stop'))

    def test_levelled_stream_refuses_a_map_of_another_calibration(self):
        import tempfile
        for correction, map_calibration, refused in ((True, 'aaaaaaaaaaaa', True), (False, 'aaaaaaaaaaaa', True),
                                                     (True, None, True), (False, None, False)):
            with self.subTest(correction=correction, map_calibration=map_calibration), \
                    tempfile.TemporaryDirectory() as folder:
                tool, fake = self.make_tool(folder, correction, levelled=True)
                tool.levelling._al_map_frame = ('G54', (0.0, 0.0, -20.0), False)
                tool._al_map_calibration = map_calibration
                tool._confirm_profile_stream = MagicMock(return_value=True)
                tool.on_start()
                self.assertEqual(self.streamed(fake) == [], refused)
                texts = [str(m) for m in tool.app.inform.emit.call_args_list]
                self.assertEqual(bool([t for t in texts if 'calibration' in t and 'Probe again' in t]), refused)

    def test_levelled_move_past_the_z_travel_is_refused(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            tool, fake = self.make_tool(folder, False, levelled=True)
            tool.levelling._al_map_frame = ('G54', (0.0, 0.0, -20.0), False)
            for value in tool.levelling.al_voronoi_geo_storage.values():
                if (value['point'].x, value['point'].y) == (10.0, 10.0):
                    value['height'] = -200.0
            tool._confirm_profile_stream = MagicMock(return_value=True)
            tool.on_start()
            self.assertEqual(self.streamed(fake), [])
            texts = [str(m) for m in tool.app.inform.emit.call_args_list]
            self.assertTrue([t for t in texts if 'not started' in t and 'outside the travel' in t], texts)

    def test_save_levelled_gcode_writes_the_corrected_checked_text(self):
        import tempfile
        for correction in (True, False):
            with self.subTest(correction=correction), tempfile.TemporaryDirectory() as folder:
                tool, _fake = self.make_stream(folder, correction, self.MARKED)
                target = os.path.join(folder, 'levelled.nc')
                with patch('appPlugins.ToolGcodeSender.Sender.FCFileSaveDialog.get_saved_filename',
                           return_value=(target, '')):
                    tool.on_save_levelled_gcode()
                with open(target) as f:
                    written = f.read()
                self.assertEqual('X10.1000' in written, correction)
                self.assertIn('M6', written)
        with tempfile.TemporaryDirectory() as folder:
            tool, _fake = self.make_stream(folder, True, self.OUT_OF_BED)
            target = os.path.join(folder, 'levelled.nc')
            with patch('appPlugins.ToolGcodeSender.Sender.FCFileSaveDialog.get_saved_filename',
                       return_value=(target, '')):
                tool.on_save_levelled_gcode()
            self.assertFalse(os.path.exists(target))

    def test_imported_corrected_output_is_checked_but_not_corrected_twice(self):
        import tempfile
        from appCommon.machine_profile.facts import active_profile_of
        from appCommon.machine_profile.output import _with_header
        for source, accepted in (('G21\nG90\nG0 X10.1 Y10\n', True),
                                 (self.OUT_OF_BED, False)):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as folder:
                tool, fake = self.make_stream(folder, True, source)
                target = tool._target()
                target.gcode_imported = True
                target.source_file = _with_header(source, active_profile_of(tool.app))
                tool.on_start()
                self.assertEqual(bool(self.streamed(fake)), accepted)
                if accepted:
                    self.assertIn('G0 X10.1 Y10', tool.job_lines)
        with tempfile.TemporaryDirectory() as folder:
            tool, fake = self.make_stream(folder, True, 'G21\nG90\nG0 X10 Y10\n')
            tool._target().gcode_imported = True
            tool.on_start()
            self.assertEqual(self.streamed(fake), [])

    def test_idle_preview_applies_the_active_profile_without_contacting_the_controller(self):
        import tempfile
        source = 'G21\nG90\nG0 X0 Y0 Z2\n/ G0 X15 Y10\nG1 X10 Y10 F100\n'
        for delete in (True, False):
            with self.subTest(delete=delete), tempfile.TemporaryDirectory() as folder:
                tool, fake = self.make_stream(folder, True, source)
                tool.app.plotcanvas3d = fake_canvas()
                tool.ui.block_delete_cb.get_value.return_value = delete
                tool.on_show_3d()
                self.assertIn('G1 X10.1000 Y10.0000 F100', tool.job_lines)
                self.assertEqual(any('X15.1000' in line for line in tool.job_lines), not delete)
                self.assertEqual(tool.view3d._segments[-1][2], (10.1, 10.0, 2.0))
                self.assertEqual(fake.commands(), [])

    def test_save_levelled_keeps_station_and_refuses_changed_calibration(self):
        import tempfile
        from appCommon.machine_profile.facts import active_profile_of
        from appCommon.machine_profile.output import calibration_hash
        with tempfile.TemporaryDirectory() as folder:
            tool, _fake = self.make_tool(folder, True, levelled=True, source=self.LEVELLED_MARKED)
            tool.levelling._al_map_frame = ('G54', (0.0, 0.0, -20.0), False)
            tool.save_frame_ready_sig = MagicMock()
            tool.save_frame_ready_sig.emit.side_effect = tool._on_save_frame_ready
            tool._confirm_profile_stream = MagicMock(return_value=True)
            target = os.path.join(folder, 'levelled.nc')
            with patch('appPlugins.ToolGcodeSender.Sender.FCFileSaveDialog.get_saved_filename',
                       return_value=(target, '')):
                tool.on_save_levelled_gcode()
            with open(target) as f:
                written = f.read()
            self.assertIn('X4.0000 Y4.0000', written)
            self.assertNotIn('X4.0400', written)
            self.assertIn('X3.0100 Y1.0000', written)
            os.remove(target)
            tool._al_map_calibration = 'old'
            with patch('appPlugins.ToolGcodeSender.Sender.FCFileSaveDialog.get_saved_filename',
                       return_value=(target, '')):
                tool.on_save_levelled_gcode()
            self.assertFalse(os.path.exists(target))

            tool._al_map_calibration = calibration_hash(active_profile_of(tool.app))
            tool.levelling._al_map_frame = ('G54', (1.0, 0.0, -20.0), False)
            with patch('appPlugins.ToolGcodeSender.Sender.FCFileSaveDialog.get_saved_filename',
                       return_value=(target, '')):
                tool.on_save_levelled_gcode()
            self.assertFalse(os.path.exists(target))

    def test_native_preparation_rejects_hpgl(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            tool, fake = self.make_stream(folder, False, 'IN;PA0,0;PD100,100;')
            tool._target().pp_geometry_name = 'hpgl'
            tool.on_start()
            self.assertEqual(self.streamed(fake), [])
            self.assertFalse(tool.build_job())

    def test_homing_and_jog_are_not_blocked_by_the_correction(self):
        import tempfile
        for action in ('homing', 'jog'):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as folder:
                tool, fake = self.make_tool(folder, True)
                if action == 'homing':
                    tool.on_grbl_homing()
                    self.assertIn('$H', fake.commands())
                else:
                    tool.ui.jog_step_entry.get_value.return_value = 1.0
                    tool.ui.jog_fr_entry.get_value.return_value = 100.0
                    tool.on_grbl_jog('xplus')
                    self.assertTrue(any(cmd.startswith('$J=') for cmd in fake.commands()), fake.commands())
                self.assertFalse(self.refused(tool))


class SenderSmallUiFixesTest(unittest.TestCase):
    def test_badges_and_coordinate_text_are_rendered_with_requested_shape(self):
        from PyQt6 import QtCore
        from appPlugins.ToolGcodeSender.SenderStatusUI import DroPanel, SenderStatusStrip

        with self.subTest('badges and coordinate text'):
            strip = SenderStatusStrip()
            panel = DroPanel()
            self.addCleanup(strip.deleteLater)
            self.addCleanup(panel.deleteLater)
            strip.show()
            panel.show()
            QtWidgets.QApplication.processEvents()
            for state in (None, 'Idle', 'Run', 'Hold', 'Alarm'):
                strip.set_state(state)
                QtWidgets.QApplication.processEvents()
                image = strip.grab().toImage()
                ratio = image.devicePixelRatio()
                label = strip.state_label
                x, y = int(label.x() * ratio), int(label.y() * ratio)
                self.assertNotEqual(image.pixelColor(x, y),
                                    image.pixelColor(x + int(label.width() * ratio / 2), y + 1))

            toggle = panel.coordinate_mode_button
            toggle.setFixedSize(toggle.size())
            toggle.clearFocus()
            text_image = toggle.grab().toImage()
            toggle.setText('')
            empty_image = toggle.grab().toImage()
            points = [(x, y) for x in range(text_image.width()) for y in range(text_image.height())
                      if text_image.pixel(x, y) != empty_image.pixel(x, y)]
            self.assertTrue(points)
            self.assertGreater(max(y for x, y in points) - min(y for x, y in points),
                               max(x for x, y in points) - min(x for x, y in points))

        with self.subTest('rounded HUD buttons'):
            tool = ToolGCodeSender(make_app())
            tool.build_ui()
            header = tool.ui.operate_header
            panel = DroPanel()
            self.addCleanup(header.deleteLater)
            self.addCleanup(panel.deleteLater)
            header.show()
            panel.show()
            QtWidgets.QApplication.processEvents()
            for parent, button in ((header, tool.ui.start_button), (header, tool.ui.hold_button),
                                   (panel, panel.coordinate_mode_button)):
                for checked in ((False, True) if button.isCheckable() else (False,)):
                    if button.isCheckable():
                        button.setChecked(checked)
                    QtWidgets.QApplication.processEvents()
                    image = parent.grab().toImage()
                    ratio = image.devicePixelRatio()
                    pos = button.mapTo(parent, QtCore.QPoint(0, 0))
                    x, y = round(pos.x() * ratio), round(pos.y() * ratio)
                    self.assertNotEqual(image.pixelColor(x, y),
                                        image.pixelColor(x + round(button.width() * ratio / 2), y + 1),
                                        (button.text(), checked))

    def test_jog_dock_hides_zero_controls_but_keeps_homing_and_wcs(self):
        tool = ToolGCodeSender(make_app())
        tool.build_ui()
        ui = tool.ui
        ui.jog_page.setParent(None)
        ui.jog_page.show()
        QtWidgets.QApplication.processEvents()
        tool.grbl._grbl_caps = {'axes': 'XYZA'}
        tool._apply_a_axis_ui(True)
        for button in (ui.zero_axs_wdg.grbl_zerox_button, ui.zero_axs_wdg.grbl_zeroy_button,
                       ui.zero_axs_wdg.grbl_zeroz_button, ui.zero_axs_wdg.grbl_zero_all_button):
            self.assertFalse(button.isVisible())
        ui.homing_popup.show()
        QtWidgets.QApplication.processEvents()
        self.assertTrue(ui.zero_axs_wdg.grbl_homing_button.isVisible())
        self.addCleanup(ui.homing_popup.hide)
        self.addCleanup(ui.jog_page.hide)

    def test_progress_overlay_uses_transparent_row_and_readable_time_in_both_themes(self):
        from PyQt6 import QtCore, QtTest
        import libs.qdarktheme as qdarktheme
        from libs.qdarktheme.themes.light import stylesheet as light_sheet
        from libs.qdarktheme.themes.dark import stylesheet as dark_sheet
        from appGUI.themes import light_style_sheet, dark_style_sheet
        from appPlugins.ToolGcodeSender.SenderUI import GcodeSenderUI
        from appPlugins.ToolGcodeSender.SenderStatusUI import DroPanel, set_overlay_theme, overlay_panel_css

        app = QtWidgets.QApplication.instance()
        original_style = app.styleSheet()
        self.addCleanup(set_overlay_theme, 'light')
        self.addCleanup(app.setStyleSheet, original_style)
        self.addCleanup(setattr, light_sheet, 'STYLE_SHEET', light_sheet.STYLE_SHEET)
        self.addCleanup(setattr, dark_sheet, 'STYLE_SHEET', dark_sheet.STYLE_SHEET)
        light_sheet.STYLE_SHEET = light_style_sheet.L_STYLE_SHEET
        dark_sheet.STYLE_SHEET = dark_style_sheet.D_STYLE_SHEET
        holder = QtWidgets.QWidget()
        ui = GcodeSenderUI(QtWidgets.QVBoxLayout(holder), make_app())
        viewport = QtWidgets.QWidget()
        viewport.setObjectName('senderTestViewport')
        # the plot behind the translucent overlay panel: a light plot in the light theme, a dark one in the dark theme
        plot_colors = {'light': '#d8e8ee', 'dark': '#0f1d22'}
        viewport.resize(800, 100)
        ui.progress_row.setParent(viewport)
        ui.progress_row.setGeometry(12, 12, 700, 42)
        ui.time_label.setFixedHeight(42)
        viewport.show()
        ui.progress_row.show()
        self.addCleanup(viewport.deleteLater)
        self.addCleanup(holder.deleteLater)
        dro = DroPanel()
        dro.show()
        self.addCleanup(dro.deleteLater)

        def luminance(color):
            channels = [v / 255 for v in (color.red(), color.green(), color.blue())]
            linear = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in channels]
            return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

        for theme in ('light', 'dark'):
            # the theme goes to the widgets of this test: an app-wide sheet restyles every widget that earlier
            # tests left alive (20000+ in a long run) and takes minutes
            sheet = qdarktheme.load_stylesheet(theme)
            for themed in (holder, viewport, dro):
                themed.setStyleSheet(sheet)
            QtWidgets.QApplication.processEvents()
            for checked in (False, True):
                dro.coordinate_mode_button.setChecked(checked)
                QtWidgets.QApplication.processEvents()
                button = dro.coordinate_mode_button
                self.assertLessEqual(button.width(), button.fontMetrics().height() + 20, theme)
            self.assertEqual(ui.spindle_box.height(), 42)
            for control in (ui.spindle_button, ui.spindle_rpm_entry):
                self.assertGreaterEqual(control.height(), control.minimumSizeHint().height(),
                                        (theme, control.geometry(), control.minimumSizeHint()))
                self.assertTrue(ui.spindle_box.rect().contains(control.geometry()))
            spin = ui.spindle_rpm_entry
            option = QtWidgets.QStyleOptionSpinBox()
            spin.initStyleOption(option)
            picture = spin.grab().toImage()
            ratio = picture.devicePixelRatio()
            spin.setValue(10000)
            for sub in (QtWidgets.QStyle.SubControl.SC_SpinBoxUp, QtWidgets.QStyle.SubControl.SC_SpinBoxDown):
                rect = spin.style().subControlRect(QtWidgets.QStyle.ComplexControl.CC_SpinBox, option, sub, spin)
                center = rect.center()
                color = picture.pixelColor(round(center.x() * ratio), round(center.y() * ratio))
                self.assertGreater(min(color.red(), color.green(), color.blue()), 225, (theme, sub, color.name()))
                QtTest.QTest.mouseClick(spin, QtCore.Qt.MouseButton.LeftButton, pos=center)
                self.assertEqual(spin.value(), 10500 if sub == QtWidgets.QStyle.SubControl.SC_SpinBoxUp else 10000)
            viewport.setStyleSheet(sheet + '#senderTestViewport { background: %s; }' % plot_colors[theme])
            set_overlay_theme(theme)
            label = ui.time_label
            label.setStyleSheet('QLabel { %s }' % overlay_panel_css())
            QtWidgets.QApplication.processEvents()
            image = viewport.grab().toImage()
            ratio = image.devicePixelRatio()
            gap = ui.spindle_box.geometry().right() + 2
            row_pixel = image.pixelColor(round((ui.progress_row.x() + gap) * ratio), round(14 * ratio))
            # the label is a translucent panel: read it over the plot, as the operator sees it
            region = QtCore.QRect(label.mapTo(viewport, QtCore.QPoint()), label.size())
            rendered = viewport.grab(region).toImage()
            label.setText('')
            blank = viewport.grab(region).toImage()
            label.setText(ui.time_placeholder)
            background = blank.pixelColor(round(10 * ratio), blank.height() // 2)
            bg_lum = luminance(background)
            contrasts = []
            for y in range(rendered.height()):
                for x in range(rendered.width()):
                    if rendered.pixel(x, y) != blank.pixel(x, y):
                        fg_lum = luminance(rendered.pixelColor(x, y))
                        contrasts.append((max(bg_lum, fg_lum) + 0.05) / (min(bg_lum, fg_lum) + 0.05))
            self.assertTrue(contrasts, theme)
            self.assertGreaterEqual(max(contrasts), 4.5, (theme, background.name()))
            self.assertEqual(row_pixel.name(), plot_colors[theme], theme)

    def test_time_box_stays_next_to_stop_when_progress_has_no_room(self):
        from PyQt6 import QtCore
        from appPlugins.ToolGcodeSender.SenderStatusUI import DroPanel, SenderOverlay

        tool = ToolGCodeSender(make_app())
        tool.build_ui()
        ui = tool.ui
        viewport = QtWidgets.QWidget()
        self.addCleanup(viewport.deleteLater)
        viewport.resize(800, 400)
        dro = DroPanel(viewport)
        header = ui.operate_header
        stop = ui.estop_button
        stop.setFixedHeight(42)
        overlay = SenderOverlay(viewport, dro)
        self.addCleanup(overlay.clear)
        overlay.mount_controls(header, stop, ui.progress_row)
        viewport.show()
        QtWidgets.QApplication.processEvents()
        self.assertLess(header.mapTo(viewport, header.rect().center()).x(),
                        dro.mapTo(viewport, dro.rect().center()).x())
        self.assertLess(dro.coordinate_mode_button.x(), dro.letters['X'].x())
        self.assertGreaterEqual(stop.width(), stop.fontMetrics().horizontalAdvance(stop.text()) + 24)
        self.assertTrue(ui.spindle_button.isVisible())
        self.assertEqual(ui.spindle_button.window(), viewport.window())
        self.assertTrue(ui.time_label.isVisible())
        self.assertEqual(stop.height(), 42)
        self.assertEqual(ui.time_label.text(), ui.time_placeholder)
        self.assertEqual(ui.time_label.text().count('\n'), 1)
        self.assertEqual(ui.progress_bar.alignment(), QtCore.Qt.AlignmentFlag.AlignCenter)
        self.assertLessEqual(abs(ui.progress_bar.geometry().center().y() - ui.progress_row.rect().center().y()), 1)
        label = ui.time_label
        label.setFixedWidth(label.width())
        rendered = label.grab().toImage()
        label.setText('')
        background = label.grab().toImage()
        rows = [y for y in range(rendered.height()) if any(
            rendered.pixel(x, y) != background.pixel(x, y) for x in range(rendered.width()))]
        label.setText(ui.time_placeholder)
        label.setMaximumWidth(16777215)
        self.assertTrue(rows)
        self.assertLessEqual(abs((rows[0] + rows[-1]) / 2 - (rendered.height() - 1) / 2),
                             3 * rendered.devicePixelRatio())
        for width in (800, ui.time_label.minimumWidth() + stop.width() + 40, stop.width() + 80):
            viewport.resize(width, 400)
            QtWidgets.QApplication.processEvents()
            time = ui.time_label
            pos = time.mapTo(viewport, time.rect().topLeft())
            self.assertTrue(time.isVisible())
            self.assertEqual(pos.y(), stop.y())
            self.assertEqual(time.height(), stop.height())
            self.assertEqual(pos.x() + time.width() + 12, stop.x(),
                             (ui.progress_row.geometry(), time.geometry(), ui.progress_bar.geometry()))
        self.assertTrue(ui.progress_bar.isHidden())

    def test_overlay_controls_receive_clicks_and_follow_viewport(self):
        from PyQt6 import QtCore, QtTest
        from appPlugins.ToolGcodeSender.SenderStatusUI import DroPanel, SenderOverlay

        viewport = QtWidgets.QWidget()
        self.addCleanup(viewport.deleteLater)
        viewport.resize(800, 500)
        dro = DroPanel(viewport)
        dro.move(12, 12)
        header = QtWidgets.QWidget()
        layout = QtWidgets.QHBoxLayout(header)
        button = QtWidgets.QPushButton('Run')
        layout.addWidget(button)
        estop = QtWidgets.QPushButton('Emergency Stop')
        estop.setMinimumHeight(56)
        clicked = []
        button.clicked.connect(lambda: clicked.append('run'))
        estop.clicked.connect(lambda: clicked.append('stop'))
        overlay = SenderOverlay(viewport, dro)
        self.addCleanup(overlay.clear)
        progress = QtWidgets.QProgressBar()
        overlay.mount_controls(header, estop, progress)
        dro.show()
        viewport.show()
        QtWidgets.QApplication.processEvents()
        card = header.parentWidget()
        self.assertIs(dro.parentWidget(), card)
        self.assertEqual(card.x(), 12)
        self.assertLessEqual(progress.geometry().right(), estop.x() - 13)
        QtTest.QTest.mouseClick(button, QtCore.Qt.MouseButton.LeftButton)
        QtTest.QTest.mouseClick(estop, QtCore.Qt.MouseButton.LeftButton)
        self.assertEqual(clicked, ['run', 'stop'])
        dro.hide()
        viewport.resize(600, 400)
        QtWidgets.QApplication.processEvents()
        self.assertEqual(card.x(), 12)
        self.assertEqual(estop.geometry().right(), viewport.width() - 13)
        self.assertEqual(estop.geometry().bottom(), viewport.height() - 13)
        self.assertGreaterEqual(estop.width(), estop.sizeHint().width())
        viewport.resize(100, 400)
        QtWidgets.QApplication.processEvents()
        self.assertTrue(progress.isHidden())
        viewport.resize(800, 500)
        QtWidgets.QApplication.processEvents()
        self.assertFalse(progress.isHidden())
        overlay.detach_controls()
        overlay.mount_controls(header, estop, progress)
        overlay.clear()
        self.assertTrue(header.isHidden())
        self.assertIsNone(header.parentWidget())
        self.assertTrue(estop.isHidden())
        self.assertIsNone(estop.parentWidget())
        self.assertIsNone(progress.parentWidget())
        self.assertIs(dro.parentWidget(), viewport)

    def test_coordinate_mode_switches_display_and_guards_axis_actions(self):
        from PyQt6 import QtCore, QtTest
        from appPlugins.ToolGcodeSender.SenderStatusUI import DroPanel

        panel = DroPanel()
        self.addCleanup(panel.deleteLater)
        panel.set_values([1, 2, 3, 4], [11, 12, 13, 14], 'MM')
        panel.show()
        QtWidgets.QApplication.processEvents()
        toggle = panel.coordinate_mode_button
        self.assertLess(toggle.geometry().right(), panel.letters['X'].x())
        self.assertGreater(toggle.height(), toggle.width())
        self.assertLessEqual(toggle.y(), panel.work['X'].y())
        self.assertGreaterEqual(toggle.geometry().bottom(), panel.work['A'].geometry().bottom())
        zeroed, edited = [], []
        panel.zero_requested.connect(zeroed.append)
        panel.dro_clicked.connect(edited.append)
        QtTest.QTest.keyClick(panel.letters['X'], QtCore.Qt.Key.Key_Return)
        QtTest.QTest.keyClick(panel.work['X'], QtCore.Qt.Key.Key_Return)
        self.assertEqual((zeroed, edited), (['X'], ['X']))
        panel.coordinate_mode_button.setChecked(True)
        self.assertTrue(panel.machine_mode)
        self.assertFalse(panel.machine['X'].isHidden())
        self.assertTrue(panel.work['X'].isHidden())
        QtTest.QTest.keyClick(panel.letters['X'], QtCore.Qt.Key.Key_Return)
        QtTest.QTest.keyClick(panel.work['X'], QtCore.Qt.Key.Key_Return)
        self.assertEqual((zeroed, edited), (['X'], ['X']))
        panel.set_values([5, 6, 7], [15, 16, 17], 'MM')
        self.assertTrue(panel.machine_mode)
        self.assertEqual(panel.machine['X'].text(), '15.000')
        panel.coordinate_mode_button.setChecked(False)
        self.assertEqual(panel.work['X'].text(), '5.000')

    def test_a_macro_without_lines_is_refused_at_save_and_explained_at_run(self):
        from appPlugins.ToolGcodeSender.SenderMacros import MacroDialog, MacroPage

        dialog = MacroDialog()
        self.addCleanup(dialog.deleteLater)
        dialog.name_entry.setText('Empty')
        with patch('appPlugins.ToolGcodeSender.SenderMacros.QtWidgets.QMessageBox.warning') as warned:
            dialog.accept()
        warned.assert_called_once()
        self.assertNotEqual(dialog.result(), QtWidgets.QDialog.DialogCode.Accepted)
        ran = []
        options = {'tools_grbl_user_buttons': [{'name': 'Old', 'tip': '', 'lines': []}]}
        page = MacroPage(SimpleNamespace(app=SimpleNamespace(options=options), run_macro=ran.append))
        self.addCleanup(page.deleteLater)
        with patch('appPlugins.ToolGcodeSender.SenderMacros.QtWidgets.QMessageBox.information') as told:
            page.run(0)
        told.assert_called_once()
        self.assertEqual(ran, [])

    def test_the_work_value_takes_the_focus_and_the_enter_key(self):
        from PyQt6 import QtCore, QtTest
        from appPlugins.ToolGcodeSender.SenderStatusUI import DroPanel

        panel = DroPanel()
        self.addCleanup(panel.deleteLater)
        label = panel.work['X']
        self.assertTrue(label.focusPolicy() & QtCore.Qt.FocusPolicy.TabFocus)
        self.assertTrue(label.accessibleName())
        clicked = []
        panel.dro_clicked.connect(clicked.append)
        QtTest.QTest.keyClick(label, QtCore.Qt.Key.Key_Return)
        self.assertEqual(clicked, ['X'])

    def test_tab_runs_the_panel_shortcut_only_where_it_keeps_no_focus_order(self):
        from PyQt6 import QtCore
        from appPlugins.ToolGcodeSender.SenderDock import GrblConsole as SenderDock

        widget = QtWidgets.QWidget()
        self.addCleanup(widget.deleteLater)
        button = QtWidgets.QPushButton(widget)
        ui = SimpleNamespace(grbl_console_dock=SimpleNamespace(window=lambda: widget),
                             notebook=SimpleNamespace(window=lambda: widget, currentWidget=lambda: 'plugin'),
                             plugin_tab='plugin')
        tool = SimpleNamespace(_plugin_active=True, app=SimpleNamespace(ui=ui))
        dock = SimpleNamespace(tool=tool, _is_editing=SenderDock._is_editing)
        event = SimpleNamespace(isAutoRepeat=lambda: False, key=lambda: QtCore.Qt.Key.Key_Tab)
        focus = 'PyQt6.QtWidgets.QApplication.focusWidget'
        with patch(focus, return_value=None):
            self.assertTrue(SenderDock._jog_shortcut(dock, widget, event))
        with patch(focus, return_value=button):      # a button is in the Tab order: Tab moves the focus
            self.assertFalse(SenderDock._jog_shortcut(dock, widget, event))

    def test_the_sender_preferences_keep_the_old_value_of_a_bad_entry(self):
        from appGUI.preferences.tools.ToolsGrblSenderPrefGroupUI import ToolsGrblSenderPrefGroupUI

        prefs = ToolsGrblSenderPrefGroupUI(SimpleNamespace(decimals=4, options={}))
        self.addCleanup(prefs.deleteLater)
        for entry, good, bad in ((prefs.network_host_entry, '192.168.1.5', 'http://host/x'),
                                 (prefs.jog_presets_entry, '0.1, 1, 10, 100', '1, two, 3')):
            entry.set_value(good)
            entry.setText(bad)
            self.assertEqual(entry.get_value(), good)
            self.assertIn('c0392b', entry.styleSheet())       # shown red
            self.assertTrue(entry.toolTip())
            entry.setText(good)
            self.assertEqual(entry.get_value(), good)
        # a travel Z of 0 would move the tool along the material surface
        prefs.jog_travelz_entry.set_value(0)
        self.assertGreater(prefs.jog_travelz_entry.get_value(), 0)

    def test_the_ecut_planner_preferences_reach_the_widgets_and_back(self):
        from appGUI.preferences.PreferencesUIManager import PreferencesUIManager
        from appGUI.preferences.tools.ToolsGrblSenderPrefGroupUI import ToolsGrblSenderPrefGroupUI
        from defaults import AppDefaults

        prefs = ToolsGrblSenderPrefGroupUI(SimpleNamespace(decimals=4, options={}))
        self.addCleanup(prefs.deleteLater)
        ui = MagicMock()
        ui.plugin_eng_pref_form.tools_grbl_group = prefs
        manager = PreferencesUIManager(AppDefaults(), '', ui, MagicMock(), MagicMock())
        stored = {'tools_grbl_ecut_accel_profile': 'scurve', 'tools_grbl_ecut_scurve_strength': 60.0,
                  'tools_grbl_ecut_rapid_accel': 40.0, 'tools_grbl_ecut_rapid_settle': 150.0}
        changed = {'tools_grbl_ecut_accel_profile': 'trapezoid', 'tools_grbl_ecut_scurve_strength': 25.0,
                   'tools_grbl_ecut_rapid_accel': 80.0, 'tools_grbl_ecut_rapid_settle': 0.0}
        manager.defaults_form_fields = {key: manager.defaults_form_fields[key] for key in stored}
        for key, value in stored.items():
            manager.defaults_write_form_field(key, defaults_dict=stored)
            self.assertEqual(manager.defaults_form_fields[key].get_value(), value)
        for key, value in changed.items():
            manager.defaults_form_fields[key].set_value(value)
        manager.defaults_read_form()
        self.assertEqual({key: manager.defaults[key] for key in changed}, changed)

    def test_the_scurve_strength_is_enabled_only_with_the_scurve_profile(self):
        from appGUI.preferences.tools.ToolsGrblSenderPrefGroupUI import ToolsGrblSenderPrefGroupUI

        prefs = ToolsGrblSenderPrefGroupUI(SimpleNamespace(decimals=4, options={}))
        self.addCleanup(prefs.deleteLater)
        self.assertFalse(prefs.ecut_scurve_strength_entry.isEnabled())
        for profile, enabled in (('scurve', True), ('trapezoid', False)):
            prefs.ecut_accel_profile_combo.set_value(profile)
            self.assertEqual(prefs.ecut_scurve_strength_entry.isEnabled(), enabled)

    def test_the_sender_settings_of_the_plugin_reach_the_preferences_and_back(self):
        import sys

        from appGUI.preferences.PreferencesUIManager import PreferencesUIManager
        from appGUI.preferences.tools.ToolsGrblSenderPrefGroupUI import ToolsGrblSenderPrefGroupUI
        from defaults import AppDefaults

        with patch.dict(sys.modules):
            sys.modules.pop('PyQt6.QtMultimedia', None)
            prefs = ToolsGrblSenderPrefGroupUI(SimpleNamespace(decimals=4, options={}))
            self.addCleanup(prefs.deleteLater)
            self.assertNotIn('PyQt6.QtMultimedia', sys.modules)     # issue #82
        ui = MagicMock()
        ui.plugin_eng_pref_form.tools_grbl_group = prefs
        manager = PreferencesUIManager(AppDefaults(), '', ui, MagicMock(), MagicMock())
        # key: (value shown, value typed)
        values = {
            'tools_grbl_spindle_rpm': (12000, 8000), 'tools_grbl_console_visible': (False, True),
            'tools_gcode_fit_view': (False, True), 'tools_grbl_pendant_enabled': (True, False),
            'tools_grbl_edge_distance': (6.0, 7.0), 'tools_grbl_edge_feed': (120.0, 90.0),
            'tools_grbl_edge_pulloff': (1.5, 2.5), 'tools_grbl_edge_travelz': (3.0, 4.0),
            'tools_camera_device': ('cam-1', 'cam-2'), 'tools_camera_rotation': (90, 270),
            'tools_camera_mirror': (True, False), 'tools_camera_verify_tolerance': (0.2, 0.3),
            'tools_camera_view_tolerance': (0.6, 0.7), 'tools_camera_alignment_tolerance': (0.4, 0.8)}
        stored = {key: shown for key, (shown, typed) in values.items()}
        manager.defaults_form_fields = {key: manager.defaults_form_fields[key] for key in values}
        for key, (shown, typed) in values.items():
            with self.subTest(key):
                manager.defaults_write_form_field(key, defaults_dict=stored)
                self.assertEqual(manager.defaults_form_fields[key].get_value(), shown)
                manager.defaults_form_fields[key].set_value(typed)
        manager.defaults_read_form()
        self.assertEqual({key: manager.defaults[key] for key in values},
                         {key: typed for key, (shown, typed) in values.items()})

        # values that the plugin stored in inches: shown in mm, and Apply stores mm
        manager.defaults['tools_grbl_edge_units'] = 'IN'
        manager.defaults['tools_grbl_edge_distance'] = 0.2
        manager.defaults['tools_grbl_edge_feed'] = 4.0
        for key in ('tools_grbl_edge_distance', 'tools_grbl_edge_feed'):
            manager.defaults_write_form_field(key)
        self.assertAlmostEqual(manager.defaults_form_fields['tools_grbl_edge_feed'].get_value(), 101.6)
        manager._shown_values = None
        manager.defaults_read_form()
        self.assertEqual(manager.defaults['tools_grbl_edge_units'], 'MM')
        self.assertAlmostEqual(manager.defaults['tools_grbl_edge_distance'], 5.08)

    def test_restart_refuses_a_tool_offset_set_before_the_units(self):
        from appPlugins.ToolGcodeSender import SenderGen
        lines = ['G43.1 Z1', 'G20 G90 G94 G17 G54 M5 M9', 'G0 X0 Y0 Z2', 'G1 X1 F100', 'G1 X2']
        with self.assertRaises(ValueError):
            SenderGen.restart_preamble(lines, 5, 2, 'MM')

    def test_a_macro_setting_behind_a_comment_asks_for_the_confirmation(self):
        from appPlugins.ToolGcodeSender.SenderMacros import MacroPage, clean_button

        self.assertEqual(clean_button({'name': 'N', 'lines': ['G0 X0\n$RST=*']})['lines'], ['G0 X0', '$RST=*'])
        ran = []
        tool = ToolGCodeSender(make_app())
        tool.app.options['tools_grbl_user_buttons'] = [{'name': 'Set', 'tip': '', 'lines': ['(note)$110=99999']}]
        tool.run_macro = ran.append
        page = MacroPage(tool)
        self.addCleanup(page.deleteLater)
        no = QtWidgets.QMessageBox.StandardButton.No
        with patch('appPlugins.ToolGcodeSender.SenderMacros.QtWidgets.QMessageBox.question', return_value=no) as asked:
            page.run(0)
        asked.assert_called_once()
        self.assertEqual(ran, [])

    def test_a_disabled_user_button_still_opens_its_menu(self):
        from PyQt6 import QtCore, QtGui
        from appPlugins.ToolGcodeSender.SenderMacros import MacroPage

        options = {'tools_grbl_user_buttons': [{'name': n, 'tip': '', 'lines': []} for n in ('A', 'B')]}
        page = MacroPage(SimpleNamespace(app=SimpleNamespace(options=options)))
        self.addCleanup(page.deleteLater)
        page.set_run_enabled(False)     # not connected
        widget = page.grid.itemAtPosition(0, 1).widget()
        pos = widget.rect().center()
        with patch.object(page, '_menu') as menu:
            QtWidgets.QApplication.sendEvent(widget, QtGui.QContextMenuEvent(
                QtGui.QContextMenuEvent.Reason.Mouse, pos, widget.mapToGlobal(pos)))
        self.assertEqual([c.args[0] for c in menu.call_args_list], [1])

    def test_the_pendant_with_an_empty_host_binds_the_loopback(self):
        from appPlugins.ToolGcodeSender.SenderPendant import PendantServer

        server = PendantServer(lambda: {}, lambda action, args: None, 'tok', lambda: False, lambda: 10.0,
                               host='  ', port=0)
        self.addCleanup(server.stop)
        server.start()
        self.assertEqual(server._httpd.server_address[0], '127.0.0.1')
        self.assertIn('127.0.0.1', server.url())


if __name__ == '__main__':
    unittest.main()
