# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     10/17/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################
"""Tests of SenderView3d and of the Plot 3D part of the GRBL Sender (T19, A9)."""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
from vispy import scene
from vispy.gloo.context import FakeCanvas, set_current_canvas
from appGUI.VisPyVisuals import ShapeCollection

from tests.test_levelling_tool import FakeGrbl, make_audit_tool, sg_module
from tests.grbl_stream_helpers import make_stream_tool, make_levelled_stream_tool, make_storage, CheckFake
from appPlugins.Common.levelling_interp import build_bilinear_grid
from appPlugins.ToolGcodeSender import SenderView3d as view3d_module
from appPlugins.ToolGcodeSender.SenderView3d import SenderView3d, ACCEPTED_COLOR, CHORD_COLOR, CUT_COLOR


def fake_canvas():
    """A stand-in for the PlotCanvas3d: a real vispy scene node (no GL context needed) and fit_view()."""
    canvas = SimpleNamespace(view=SimpleNamespace(scene=scene.Node(), camera=MagicMock()), fit_view=MagicMock())
    canvas.gloo_canvas = FakeCanvas()
    set_current_canvas(canvas.gloo_canvas)
    canvas.new_shape_collection = lambda **kwargs: ShapeCollection(parent=canvas.view.scene, **kwargs)
    return canvas


LIVE_WIDGETS = []

SEGMENTS = [
    (0, (0.0, 0.0, 0.0), (1.0, 0.0, 0.0), True),
    (1, (1.0, 0.0, 0.0), (1.0, 1.0, 0.0), False),
    (2, (1.0, 1.0, 0.0), (0.0, 1.0, 0.0), False),
]


class SenderView3dTest(unittest.TestCase):
    def test_dro_overlay_shows_work_and_machine(self):
        from PyQt6 import QtWidgets, QtCore
        transparent = QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents
        canvas = fake_canvas()
        canvas.native = QtWidgets.QWidget()
        LIVE_WIDGETS.append(canvas.native)      # a collected parentless widget corrupts the Qt heap later
        view = SenderView3d(canvas)
        self.addCleanup(view.clear)
        view.set_coordinates((9, 18, 27), (10, 20, 30), 'MM', wcs='G55', state='Idle')
        dro = view.dro
        self.assertIs(dro.parent(), canvas.native)
        self.assertEqual([dro.work[a].text() for a in 'XYZ'], ['9.000', '18.000', '27.000'])
        self.assertEqual([dro.machine[a].text() for a in 'XYZ'], ['10.000', '20.000', '30.000'])
        self.assertIn('G55', dro.header.text())
        self.assertTrue(dro.work['A'].isHidden())
        # the 3D view keeps its mouse; the Work values take clicks
        self.assertTrue(dro.header.testAttribute(transparent))
        self.assertFalse(dro.work['X'].testAttribute(transparent))
        clicks = []
        dro.dro_clicked.connect(clicks.append)
        dro.work['Y'].clicked.emit()
        self.assertEqual(clicks, ['Y'])
        point = dro.pos()
        canvas.view.camera.rotate_about(10, 20)
        self.assertEqual(dro.pos(), point)
        view._coordinate_timer.timeout.emit()
        self.assertIn('#808080', dro.work['X'].styleSheet())
        self.assertEqual(dro.work['X'].text(), '9.000')
        view.set_coordinates((1, 2, 3, 4), (1, 2, 3, 4), 'MM', state='Idle')
        self.assertFalse(dro.work['A'].isHidden())
        self.assertEqual(dro.work['A'].text(), '4.000°')     # the rotary A is in degrees
        self.assertNotIn('#808080', dro.work['X'].styleSheet())
        view.set_coordinates(None, None, None)
        self.assertTrue(dro.isHidden())


    def test_chord_lines_are_grey(self):
        view = SenderView3d(fake_canvas())
        view.set_toolpath(SEGMENTS, chord_lines={2})
        self.assertEqual(tuple(view.path.color[4]), CHORD_COLOR)
        self.assertEqual(tuple(view.path.color[2]), CUT_COLOR)

    def test_set_accepted(self):
        with self.subTest('marks the done lines and clears with -1'):
            view = SenderView3d(fake_canvas())
            view.set_toolpath(SEGMENTS)
            self.assertEqual(view.accepted.pos.shape, (0, 3))
            view.set_accepted(1)
            self.assertEqual(view.accepted.pos.dtype, np.float32)
            self.assertEqual(view.accepted.pos.shape, (4, 3))
            self.assertEqual(tuple(view.accepted.color), ACCEPTED_COLOR)
            view.set_accepted(-1)
            self.assertEqual(view.accepted.pos.shape, (0, 3))
        with self.subTest('counts the lines in stream order'):
            segments = [(0, (0, 0, 0), (1, 0, 0), True), (0, (1, 0, 0), (2, 0, 0), False),
                        (1, (2, 0, 0), (3, 0, 0), False), (3, (3, 0, 0), (4, 0, 0), False)]
            view = SenderView3d(fake_canvas())
            view.set_toolpath(segments)
            view.set_accepted(1)
            self.assertEqual(view.accepted.pos.shape, (6, 3))
            with patch.object(view.accepted, 'set_data') as set_data:
                view.set_accepted(1)
                set_data.assert_not_called()
                view.set_accepted(3)
                set_data.assert_called_once()
            # a new toolpath starts again
            view.set_toolpath(segments)
            view.set_accepted(1)
            self.assertEqual(view.accepted.pos.shape, (6, 3))

    def test_manual_selection_is_red_not_cumulative_and_flashes(self):
        with self.subTest('selects one line at a time and clears it'):
            view = SenderView3d(fake_canvas())
            view.set_toolpath(SEGMENTS)
            view.set_accepted(1)
            accepted = view.accepted.pos.copy()
            for index in (2, 0, 1):
                view.set_selected_line(index)
                np.testing.assert_allclose(view.selected.pos, SEGMENTS[index][1:3])
                np.testing.assert_allclose(view.selected.color, (0.9, 0.1, 0.1, 1.0))
                np.testing.assert_array_equal(view.accepted.pos, accepted)
            view.set_selected_line(10)
            self.assertEqual(view.selected.pos.shape, (0, 3))
            view.set_selected_line(0)
            view.set_toolpath(SEGMENTS)
            self.assertEqual(view.selected.pos.shape, (0, 3))
            view.clear()
            self.assertIsNone(view.selected.parent)
        with self.subTest('flashes until the selection or the toolpath changes'):
            view = SenderView3d(fake_canvas())
            self.addCleanup(view.clear)
            view.set_toolpath(SEGMENTS)
            view.set_accepted(1)
            accepted = view.accepted.pos.copy()
            view.set_selected_line(2)
            self.assertTrue(view.selected.visible)

            view._selection_timer.timeout.emit()
            self.assertFalse(view.selected.visible)
            view._selection_timer.timeout.emit()
            self.assertTrue(view.selected.visible)
            np.testing.assert_array_equal(view.accepted.pos, accepted)
            view.set_selected_line(0)
            self.assertTrue(view.selected.visible)
            view.set_selected_line(None)
            self.assertFalse(view._selection_timer.isActive())
            view.set_selected_line(1)
            view.set_toolpath(SEGMENTS)
            self.assertFalse(view._selection_timer.isActive())
            view.set_selected_line(1)
            view.clear()
            self.assertFalse(view._selection_timer.isActive())

    def test_height_map_faces(self):
        canvas = fake_canvas()
        view = SenderView3d(canvas)
        points = [(v['point'].x, v['point'].y, v['height']) for v in make_storage().values()]
        xs, ys, grid = build_bilinear_grid(points, 1e-3)
        view.set_height_map((xs, ys, grid), z_scale=5.0)
        self.assertIs(view.mesh.parent, canvas.view.scene)
        self.assertEqual(view.mesh.mesh_data.n_faces, 2 * (len(xs) - 1) * (len(ys) - 1))
        self.assertEqual(view.mesh.mesh_data.get_vertices().dtype, np.float32)
        self.assertAlmostEqual(float(view.mesh.mesh_data.get_vertices()[:, 2].max()), 5.0 * 0.3, places=5)
        old = view.mesh
        view.set_height_map(None)
        self.assertIsNone(view.mesh)
        self.assertIsNone(old.parent)

    def test_clear_twice(self):
        canvas = fake_canvas()
        view = SenderView3d(canvas)
        view.set_toolpath(SEGMENTS)
        view.set_tool_position((1.0, 2.0, 3.0))
        self.assertEqual(tuple(view.tool._data['a_position'][0]), (1.0, 2.0, 3.0))
        view.clear()
        view.clear()
        self.assertIsNone(view.path.parent)
        self.assertIsNone(view.accepted.parent)
        self.assertIsNone(view.tool.parent)


def status_tool(units='MM', inches=None):
    tool = make_audit_tool(units)
    tool.grbl._last_wco = None
    tool.grbl._grbl_report_inches = inches
    tool.job_lines = []
    tool.job_line_numbers = []
    tool.view3d = MagicMock()
    target = SimpleNamespace(kind='cncjob', units=units, source_file='', obj_options={'name': 'job'},
                             coords_decimals=4)
    tool.app.collection.get_by_name.return_value = target
    return tool


def wpos_report(x, y, z):
    return {'state': 'Run', 'wpos': (x, y, z)}


class ReportUnitsTest(unittest.TestCase):
    def test_execution_view_guard_keeps_plot_without_locking_operator_controls(self):
        from PyQt6 import QtWidgets
        from appGUI.GUIElements import FCDetachableTab2
        tool = status_tool()
        QtWidgets.QWidget.__init__(tool)
        tabs = FCDetachableTab2(protect=False)
        other, plot = QtWidgets.QWidget(), QtWidgets.QWidget()
        tabs.addTab(other, 'Editor')
        tabs.addTab(plot, 'Plot 3D')
        tool.app.ui.plot_tab_area = tabs
        tool.app.area_3d_tab = plot
        tool.on_show_3d = lambda prepare=True: tabs.setCurrentWidget(plot)
        tool._lock_execution_view()
        self.assertIs(tabs.currentWidget(), plot)
        self.assertFalse(tabs.isTabEnabled(0))
        tool._on_status_report({'state': 'Hold:0'})
        tool._on_status_report({'state': 'Tool'})
        tool._on_status_report({'state': 'Idle'})
        tabs.setCurrentWidget(other)
        self.assertIs(tabs.currentWidget(), plot)
        self.assertTrue(tabs.isEnabled())
        new_editor = QtWidgets.QWidget()
        tabs.addTab(new_editor, 'New editor')
        tabs.setCurrentWidget(new_editor)
        self.assertIs(tabs.currentWidget(), plot)
        self.assertFalse(tabs.closeTab(tabs.indexOf(plot)))
        tool._unlock_execution_view()
        self.assertTrue(tabs.isTabEnabled(0))
        self.assertTrue(tabs.isTabEnabled(tabs.indexOf(new_editor)))
        tabs.setCurrentWidget(other)
        self.assertIs(tabs.currentWidget(), other)
        self.assertTrue(tabs.closeTab(tabs.indexOf(plot)))

    def test_overlay_uses_effective_wco_and_rejects_old_connection_report(self):
        tool = status_tool('IN', False)
        tool._on_status_report({'state': 'Idle', 'mpos': (50.8, 76.2, 101.6), 'wco': (25.4, 25.4, 25.4)})
        work, machine, units = tool.view3d.set_coordinates.call_args.args
        np.testing.assert_allclose(work, (1, 2, 3))
        np.testing.assert_allclose(machine, (2, 3, 4))
        self.assertEqual(units, 'IN')
        tool._on_status_report({'state': 'Idle', 'mpos': (50.8, 76.2, 101.6)})
        np.testing.assert_allclose(tool.view3d.set_coordinates.call_args.args[0], (1, 2, 3))
        tool._on_status_report({'state': 'Idle', 'wpos': (25.4, 50.8, 76.2)})
        np.testing.assert_allclose(tool.view3d.set_coordinates.call_args.args[1], (2, 3, 4))
        tool._invalidate_coordinates()
        tool._on_status_report({'state': 'Idle', 'mpos': (50.8, 76.2, 101.6)})
        self.assertIsNone(tool.view3d.set_coordinates.call_args.args[0])
        tool._on_status_report({'state': 'Idle', 'wpos': (25.4, 50.8, 76.2)})
        self.assertIsNone(tool.view3d.set_coordinates.call_args.args[1])
        tool.view3d.set_coordinates.reset_mock()
        tool._on_status_report({'state': 'Idle', '_sender_port': object(), '_sender_generation': -1,
                                'mpos': (0, 0, 0)})
        tool.view3d.set_coordinates.assert_not_called()
        tool._grbl_set_ui_connected(False)
        self.assertEqual(tool.view3d.set_coordinates.call_args.args, (None, None, None))


    def test_reported_units_are_converted_to_the_job_units(self):
        with self.subTest('an inches report on an mm job'):
            tool = status_tool('MM', True)
            tool._on_status_report(wpos_report(1.0, 2.0, 3.0))
            pos = tool.view3d.set_tool_position.call_args.args[0]
            self.assertAlmostEqual(pos[0], 25.4)
            self.assertAlmostEqual(pos[1], 50.8)
            self.assertAlmostEqual(pos[2], 76.2)
            work, _, units = tool.view3d.set_coordinates.call_args.args
            np.testing.assert_allclose(work, (25.4, 50.8, 76.2))
            self.assertEqual(units, 'MM')
            self.assertNotIn('X 25.400', tool.ui.status_label.setText.call_args.args[0])
        with self.subTest('an mm report on an inch job'):
            tool = status_tool('IN', False)
            tool._on_status_report(wpos_report(25.4, 0.0, 0.0))
            pos = tool.view3d.set_tool_position.call_args.args[0]
            self.assertAlmostEqual(pos[0], 1.0)
        with self.subTest('mpos minus wco is scaled'):
            tool = status_tool('MM', True)
            tool._on_status_report({'state': 'Idle', 'mpos': (3.0, 3.0, 3.0), 'wco': (1.0, 1.0, 1.0)})
            pos = tool.view3d.set_tool_position.call_args.args[0]
            self.assertAlmostEqual(pos[0], 2.0 * 25.4)

    def test_the_fourth_axis_is_degrees_and_never_scaled(self):
        tool = status_tool('MM', True)
        tool._on_status_report({'state': 'Idle', 'wpos': (1.0, 2.0, 3.0, 90.0), 'mpos': (1.0, 2.0, 3.0, 45.0)})
        self.assertEqual(len(tool.view3d.set_tool_position.call_args.args[0][:3]), 3)
        work, machine, _units = tool.view3d.set_coordinates.call_args.args[:3]
        self.assertAlmostEqual(work[0], 25.4)
        self.assertAlmostEqual(work[3], 90.0)        # degrees: an inch report does not scale A
        self.assertAlmostEqual(machine[3], 45.0)

    def test_unknown_setting_shows_no_position(self):
        tool = status_tool('MM', None)
        tool._on_status_report(wpos_report(1.0, 2.0, 3.0))
        tool.view3d.set_tool_position.assert_not_called()
        text = tool.ui.status_label.setText.call_args.args[0]
        self.assertNotIn('X ', text)
        self.assertIn('unknown', text)

    def test_unit_read_sets_state(self):
        for report_inches, expected in ((True, True), (False, False)):
            with self.subTest(report_inches=report_inches):
                tool = make_stream_tool(FakeGrbl(report_inches=report_inches))
                tool.on_start()
                self.assertEqual(tool.grbl._grbl_report_inches, expected)
        with self.subTest('no report setting'):
            fake = FakeGrbl(has_report_setting=False)
            tool = make_stream_tool(fake)
            tool.grbl._grbl_report_inches = True
            tool.on_start()
            self.assertIsNone(tool.grbl._grbl_report_inches)
            self.assertIn('$$', fake.commands())
        with self.subTest('a plain start reads 13 before C'):
            fake = CheckFake(report_inches=True)
            tool = make_stream_tool(fake, check_mode=True)
            tool.on_start()
            commands = fake.commands()
            self.assertIn('$$', commands)
            self.assertIn('$C', commands)
            self.assertLess(commands.index('$$'), commands.index('$C'))
            self.assertIs(tool.grbl._grbl_report_inches, True)
            self.assertIsNone(tool.grbl._grbl_op)


class StartReadsReportUnitsTest(unittest.TestCase):

    def test_levelled_phase_reads_13(self):
        from tests.grbl_stream_helpers import make_levelled_stream_tool
        fake = CheckFake(report_inches=True)
        tool, _target = make_levelled_stream_tool(fake)
        tool.on_start()
        self.assertIs(tool.grbl._grbl_report_inches, True)


class ConnectReadsReportUnitsTest(unittest.TestCase):

    def test_connect_finish_reads_13_in_a_non_motion_operation(self):
        # the connect needs the identity of the controller ($I): without [VER:]/[OPT:] it fails closed
        fake = FakeGrbl(report_inches=True, replies={'$I': ['[VER:1.1h.20190825:]', '[OPT:V,15,128]', 'ok']})
        tool = make_audit_tool()
        tool.io_discovery_sig = MagicMock()
        tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
        attempt = object()
        tool.grbl.grbl_ser_port = fake
        tool.grbl._grbl_connect_attempt = attempt
        tool.grbl._last_wco = (1.0, 1.0, 1.0)
        tool.grbl._grbl_report_inches = None
        fake.rx.clear()
        fake.rx.append(b'ok\r\n')
        timers = []
        with patch('appPlugins.ToolGcodeSender.Sender.QtCore.QTimer.singleShot',
                   side_effect=lambda delay, callback: timers.append((delay, callback))):
            tool._grbl_connect_finish('COM3', fake, attempt)
        self.assertTrue(tool.grbl._grbl_connected)
        self.assertIsNone(tool.grbl._last_wco)
        self.assertEqual(len(timers), 1)
        self.assertIsNone(tool.grbl._grbl_op)
        timers[0][1]()
        self.assertIn('$$', fake.commands())
        self.assertIs(tool.grbl._grbl_report_inches, True)
        self.assertIsNone(tool.grbl._grbl_op)

    def test_connect_read_is_skipped_when_dirty(self):
        tool = make_audit_tool()
        tool.grbl.grbl_ser_port = FakeGrbl()
        tool.grbl._grbl_connected = True
        tool.grbl._grbl_stream_dirty = True
        tool._grbl_read_units_after_connect()
        tool.app.worker_task.emit.assert_not_called()
        self.assertIsNone(tool.grbl._grbl_op)


class WcoResetTest(unittest.TestCase):
    OLD = (1.0, 2.0, 3.0)

    @staticmethod
    def connected_tool():
        # the entry points need a connected, idle machine
        tool = status_tool()
        tool.grbl.grbl_ser_port = FakeGrbl()
        tool.grbl._grbl_connected = True
        return tool

    def test_every_entry_point_resets_the_wco(self):
        with self.subTest('start'):
            tool = self.connected_tool()
            tool.grbl._last_wco = self.OLD
            tool.build_stream_job = MagicMock(return_value=False)
            tool.ui.autolevel_cb.get_value.return_value = False
            tool.on_start()
            self.assertIsNone(tool.grbl._last_wco)
        with self.subTest('zero'):
            tool = self.connected_tool()
            tool.grbl._last_wco = self.OLD
            tool.grbl._grbl_start_op = MagicMock()
            tool.on_grbl_zero('x')
            self.assertIsNone(tool.grbl._last_wco)
        with self.subTest('reset'):
            tool = self.connected_tool()
            tool.grbl._last_wco = self.OLD
            tool.on_grbl_reset()
            self.assertIsNone(tool.grbl._last_wco)
        with self.subTest('connect click'):
            tool = status_tool()
            tool.grbl._last_wco = self.OLD
            tool.grbl._grbl_report_inches = True
            tool.ui.com_list_combo.currentText.return_value = 'COM3'
            tool.ui.baudrates_list_combo.currentText.return_value = '115200'
            with patch.object(sg_module.serial, 'serial_for_url', side_effect=OSError('no port')):
                tool.on_grbl_connect()
            self.assertIsNone(tool.grbl._last_wco)
            self.assertIsNone(tool.grbl._grbl_report_inches)
        with self.subTest('port close'):
            tool = status_tool()
            tool.grbl.grbl_ser_port = FakeGrbl()
            tool.grbl._grbl_connected = True
            tool.grbl._last_wco = self.OLD
            tool.grbl._grbl_report_inches = False
            tool.grbl._grbl_close_port()
            self.assertIsNone(tool.grbl._last_wco)
            self.assertIsNone(tool.grbl._grbl_report_inches)


class StaleVisualsTest(unittest.TestCase):

    def test_object_changed_clears_job_and_toolpath(self):
        with self.subTest('with a view'):
            tool = status_tool()
            tool.job_lines = ['G0 X1']
            tool.job_line_numbers = [1]
            tool.job_map_generation = 3
            other = SimpleNamespace(kind='geometry')
            tool.app.collection.get_by_name.return_value = other
            tool.levelling._al_target_name = 'job'
            tool.levelling._al_target_obj = other
            tool.ui.object_combo.currentText.return_value = 'job'
            tool.on_object_changed()
            self.assertEqual(tool.job_lines, [])
            self.assertEqual(tool.job_line_numbers, [])
            self.assertIsNone(tool.job_map_generation)
            tool.view3d.set_toolpath.assert_called_once_with([])
        with self.subTest('without a view'):
            tool = status_tool()
            tool.view3d = None
            tool.job_lines = ['G0 X1']
            other = SimpleNamespace(kind='geometry')
            tool.app.collection.get_by_name.return_value = other
            tool.levelling._al_target_name = 'job'
            tool.levelling._al_target_obj = other
            tool.ui.object_combo.currentText.return_value = 'job'
            tool.on_object_changed()
            self.assertEqual(tool.job_lines, [])


ARC_JOB = ['G21', 'G90', 'G18', 'G0 X0 Y0 Z0', 'G2 X10 Z0 I5 K0 F100', 'X20 Z0 I5 K0', 'G17', 'G1 X30',
           'G1 X40']
SPLIT_ARC_JOB = ['G21', 'G90', 'G0 X0 Y0 Z0', 'G2 X10 Y0 I5 J0 F100', 'G1 X12 Y0']


def show_tool(lines, arc_mode):
    tool = make_stream_tool(FakeGrbl(), source='\n'.join(lines) + '\n')
    tool.app.options = {'tools_grbl_arc_mode': arc_mode, 'tools_grbl_arc_segment': 2.0}
    tool.ui.autolevel_cb.get_value.return_value = False
    tool.ui.object_combo.get_value.return_value = 'job'
    tool.app.plotcanvas3d = fake_canvas()
    tool.app.collection.get_by_name.return_value.source_file = '\n'.join(lines) + '\n'
    return tool


class ShowIn3dTest(unittest.TestCase):

    def test_fit_view_disabled_preserves_camera_on_reloads(self):
        tool = show_tool(SPLIT_ARC_JOB, 'send')
        tool.app.options['tools_gcode_fit_view'] = False
        for _load in range(2):
            tool.on_show_3d()
        tool.app.plotcanvas3d.fit_view.assert_not_called()
        # the sender view starts in the isometric view 1 time; a reload does not change the camera
        tool.app.plotcanvas3d.view.camera.set_view.assert_called_once_with('iso')
        tool.on_fit_view()
        self.assertEqual(tool.app.plotcanvas3d.view.camera.set_view.call_count, 2)
        args = tool.app.plotcanvas3d.fit_view.call_args.kwargs
        np.testing.assert_equal(args['points'], tool.view3d.path.pos)
        self.assertEqual(args['margin'], 0.1)

    def test_probe_shapes_follow_toggle_refresh_and_reopen(self):
        tool = show_tool(SPLIT_ARC_JOB, 'send')
        tool.levelling.probing_shapes = ShapeCollection(layers=1)
        tool.drawing_tolerance = 0.001
        tool.levelling.al_voronoi_geo_storage = make_storage()
        tool.ui.al_method_radio.get_value.return_value = 'b'
        tool.ui.probe_tip_dia_entry.get_value.return_value = 0.5
        tool.ui.plot_probing_pts_cb.get_value.return_value = True
        tool.on_show_3d()
        shapes = tool.view3d.probing_shapes
        self.assertTrue(shapes.data)
        self.assertEqual(len(shapes.data), len(tool.levelling.probing_shapes.data))
        for key, data in tool.levelling.probing_shapes.data.items():
            for field in ('mesh_vertices', 'mesh_rgba', 'line_pts', 'line_rgba'):
                np.testing.assert_equal(data[field], shapes.data[key][field])
        count = len(shapes.data)
        tool.levelling.show_probing_geo(True, reset=True)
        self.assertEqual(len(shapes.data), count)
        tool.levelling.show_probing_geo(False)
        self.assertFalse(shapes.data)
        tool.levelling.show_probing_geo(True)
        self.assertEqual(len(shapes.data), count)
        tool.levelling.plot_probing_geo(None, False)
        self.assertFalse(shapes.data)
        tool.on_show_3d()
        self.assertEqual(len(shapes.data), count)
        tool.levelling._clear_probe_data()
        self.assertFalse(shapes.data)
        tool.view3d.clear()
        self.assertIsNone(shapes.parent)

    def test_send_mode_unsplit_lines_are_grey_chords(self):
        tool = show_tool(ARC_JOB, 'send')
        tool.on_show_3d()
        view = tool.view3d
        # the stream keeps the arcs
        self.assertEqual(tool.job_lines, ARC_JOB)
        segments = view._segments
        # the 2 arcs of the G18 plane are not split: 1 chord each, in grey
        self.assertEqual([s[0] for s in segments if s[0] in (4, 5)], [4, 5])
        colors = {s[0]: tuple(view.path.color[2 * i]) for i, s in enumerate(segments)}
        self.assertEqual(colors[4], CHORD_COLOR)
        self.assertEqual(colors[5], CHORD_COLOR)
        self.assertEqual(colors[7], CUT_COLOR)
        self.assertEqual(view.path.pos.dtype, np.float32)
        tool.app.plotcanvas3d.fit_view.assert_called_once()

    def test_send_mode_split_arc_maps_to_its_stream_line(self):
        tool = show_tool(SPLIT_ARC_JOB, 'send')
        tool.on_show_3d()
        view = tool.view3d
        indexes = [s[0] for s in view._segments]
        # the arc (stream line 3) is drawn with many pieces; the pieces carry the stream line index
        self.assertGreater(indexes.count(3), 2)
        self.assertEqual(indexes[-1], 4)
        self.assertEqual(set(indexes), {3, 4})
        for color_index in range(0, len(view._segments)):
            self.assertNotEqual(tuple(view.path.color[2 * color_index]), CHORD_COLOR)
        # accepted: done counts stream lines
        tool._on_stream_progress(4, 5)
        self.assertEqual(view.accepted.pos.shape[0], 2 * indexes.count(3))
        tool._on_stream_progress(5, 5)
        self.assertEqual(view.accepted.pos.shape[0], 2 * len(indexes))

    def test_split_mode_uses_the_stream_lines(self):
        tool = show_tool(SPLIT_ARC_JOB, 'split')
        tool.on_show_3d()
        self.assertNotEqual(tool.job_lines, SPLIT_ARC_JOB)
        self.assertEqual(tool.view3d._segments[-1][0], len(tool.job_lines) - 1)

    def test_failed_build_clears_the_toolpath(self):
        tool = show_tool(SPLIT_ARC_JOB, 'send')
        tool.on_show_3d()
        self.assertTrue(tool.view3d._segments)
        tool.app.collection.get_by_name.return_value.source_file = '\n'.join(ARC_JOB)
        tool.app.options['tools_grbl_arc_mode'] = 'split'
        tool.on_show_3d()
        self.assertEqual(tool.view3d._segments, [])

    def test_an_incomplete_path_is_told_and_a_failed_stream_path_is_cleared(self):
        from appPlugins.ToolGcodeSender.SenderView3d import incomplete_note

        # G92 makes the position unknown: the next move is not drawn
        self.assertIsNone(incomplete_note(['G0 X0 Y0 Z5', 'G1 X1 Y1 Z0 F100']))
        self.assertIsNotNone(incomplete_note(['G0 X0 Y0 Z5', 'G92 X0 Y0', 'G1 X1 Y1 Z0 F100']))
        # the G18 arcs of ARC_JOB are drawn as chords: the operator is told
        tool = show_tool(ARC_JOB, 'send')
        tool.on_show_3d()
        warnings = [str(c) for c in tool.app.inform.emit.call_args_list if 'WARNING' in str(c)]
        self.assertTrue(any('not complete' in text for text in warnings), warnings)
        self.assertTrue(tool.view3d._segments)
        # the stream path of a started job failed: the old path is not left on the screen
        tool._on_preview_ready({'stream': True, 'op': tool.grbl._grbl_op, 'generation': tool._preview_generation,
                                'view': tool.view3d, 'target': tool._target(), 'error': 'bad line'})
        self.assertEqual(tool.view3d._segments, [])
        # a program that is too long is not drawn, and the operator is told
        tool = show_tool(SPLIT_ARC_JOB, 'send')
        with patch('appPlugins.ToolGcodeSender.SenderView3d.MAX_LINES', 1):
            tool.on_show_3d()
        self.assertEqual(tool.view3d._segments, [])
        self.assertTrue(any('too long' in str(c) for c in tool.app.inform.emit.call_args_list))
        self.assertTrue(tool.job_lines)

    def test_opens_the_3d_tab_if_needed(self):
        with self.subTest('opens the tab'):
            tool = show_tool(SPLIT_ARC_JOB, 'send')
            canvas = tool.app.plotcanvas3d
            tool.app.plotcanvas3d = None

            def open_tab():
                tool.app.plotcanvas3d = canvas
            tool.app.on_3d_area.side_effect = open_tab
            tool.on_show_3d()
            tool.app.on_3d_area.assert_called_once()
            self.assertIs(tool.view3d.canvas, canvas)
        with self.subTest('no canvas leaves no view'):
            tool = show_tool(SPLIT_ARC_JOB, 'send')
            tool.app.plotcanvas3d = None
            tool.on_show_3d()
            self.assertIsNone(tool.view3d)

    def test_height_map_hook_updates_the_mesh(self):
        tool = show_tool(SPLIT_ARC_JOB, 'send')
        tool.on_show_3d()
        tool.levelling.al_voronoi_geo_storage = make_storage()
        tool.levelling.al_heights_valid = True
        tool.levelling._al_on_height_map_ready(None, {'kind': 'probe', 'frame': ('G54', (0.0, 0.0, 0.0), False)})
        self.assertIsNotNone(tool.view3d.mesh)
        tool.levelling.al_heights_valid = False
        tool._update_3d_height_map()
        self.assertIsNone(tool.view3d.mesh)


class SenderLifecycle3dTest(unittest.TestCase):

    def make_tool(self, source=True):
        from PyQt6 import QtWidgets
        from appTool import AppTool
        from appGUI.GUIElements import FCDetachableTab2, FCCheckBox

        tool = show_tool(SPLIT_ARC_JOB, 'send')
        AppTool.__init__(tool, tool.app)
        tool.pluginName = 'GCode sender'
        tool.app.plugin_tab_locked = False
        target = tool.app.collection.get_by_name.return_value
        tool.app.collection.get_by_name.side_effect = lambda name: target if name == 'job' else None
        tool.ui.object_combo.get_value.return_value = ''
        # the dock visibility slot blocks the signals of this checkbox: it must be a Qt object
        tool.ui.console_cb = FCCheckBox()
        tool.set_tool_ui = MagicMock(side_effect=lambda: tool.ui.object_combo.get_value.configure_mock(
            return_value='job' if source else ''))
        tool.show_console_if_wanted = MagicMock()
        tool.hide_console = MagicMock()

        window = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(window)
        notebook = QtWidgets.QTabWidget()
        layout.addWidget(notebook)
        project, properties, plugin = (QtWidgets.QWidget() for _ in range(3))
        plugin.setObjectName('plugin_tab')
        for widget, name in ((project, 'Project'), (properties, 'Properties'), (plugin, 'Plugin')):
            notebook.addTab(widget, name)
        scroll = QtWidgets.QScrollArea()
        QtWidgets.QVBoxLayout(plugin).addWidget(scroll)
        plots = FCDetachableTab2()
        layout.addWidget(plots)
        plots.addTab(QtWidgets.QWidget(), 'Plot Area')
        tool.app.ui = SimpleNamespace(
            notebook=notebook, plugin_tab=plugin, properties_tab=properties,
            plugin_scroll_area=scroll, plot_tab_area=plots, splitter=MagicMock(),
            grbl_console_dock=QtWidgets.QDockWidget(window))
        tool.app.plotcanvas3d = None

        def open_tab():
            if tool.app.plotcanvas3d is None:
                tool.app.area_3d_tab = QtWidgets.QWidget()
                tool.app.area_3d_tab.setObjectName('3D_area_tab')
                plots.addTab(tool.app.area_3d_tab, 'Plot 3D')
                tool.app.plotcanvas3d = fake_canvas()
            plots.setCurrentWidget(tool.app.area_3d_tab)

        def closed_tab(name, index):
            if name == '3D_area_tab':
                tool.app.plotcanvas3d = None

        tool.app.on_3d_area.side_effect = open_tab
        plots.tab_closed_signal.connect(closed_tab)
        window.show()
        QtWidgets.QApplication.processEvents()
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        self.addCleanup(tool.on_plugin_cleanup)
        return tool

    def process_events(self):
        from PyQt6 import QtWidgets
        QtWidgets.QApplication.processEvents()

    def test_run_opens_and_loads_source_after_ui_setup(self):
        with self.subTest('with a source'):
            tool = self.make_tool()
            tool.run()
            self.process_events()
            self.assertIsNotNone(tool.view3d)
            self.assertTrue(tool.view3d._segments)
            self.assertEqual(tool.job_lines, SPLIT_ARC_JOB)
            self.assertIs(tool.app.ui.plot_tab_area.currentWidget(), tool.app.area_3d_tab)
        with self.subTest('without a source'):
            tool = self.make_tool(source=False)
            tool.run()
            self.process_events()
            self.assertIsNotNone(tool.view3d)
            self.assertEqual(tool.view3d._segments, [])
            self.assertFalse(any('[ERROR' in str(c) for c in tool.app.inform.emit.call_args_list))

    def test_deferred_plot_is_dropped_when_the_sender_closes_or_is_replaced(self):
        with self.subTest('closed before the deferred plot'):
            tool = self.make_tool()
            tool.run()
            tool.on_plugin_cleanup()
            self.process_events()
            self.assertIsNone(tool.view3d)
            tool.app.on_3d_area.assert_not_called()
        with self.subTest('replaced before the deferred plot'):
            from appTool import AppTool

            tool = self.make_tool()
            tool.run()
            tool.levelling.al_heights_valid = True
            other = AppTool(tool.app)
            other.pluginName = 'Other plugin'
            other.run()
            self.process_events()
            self.assertIsNone(tool.view3d)
            self.assertFalse(tool.levelling.al_heights_valid)
            tool.app.on_3d_area.assert_not_called()

    def test_cleanup_clears_visuals_and_closes_tab_once(self):
        tool = self.make_tool()
        tool.run()
        self.process_events()
        view = tool.view3d
        self.assertIsNotNone(view)
        tool.on_plugin_cleanup()
        tool.on_plugin_cleanup()
        self.assertIsNone(tool.view3d)
        self.assertIsNone(tool.app.plotcanvas3d)
        self.assertEqual(tool.app.ui.plot_tab_area.count(), 1)
        self.assertIsNone(view.path.parent)
        self.assertIsNone(view.accepted.parent)
        self.assertIsNone(view.tool.parent)
        # a run after the cleanup builds a view on a new canvas
        tool.run(toggle=False)
        self.process_events()
        self.assertIsNotNone(tool.view3d)
        self.assertIsNot(tool.view3d.canvas, view.canvas)
        self.assertTrue(tool.view3d._segments)

    def test_switching_notebook_pages_keeps_console_open_until_cleanup(self):
        from PyQt6 import QtWidgets
        from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender

        tool = self.make_tool()
        dock = QtWidgets.QDockWidget(tool.app.ui.notebook.window())
        tool.app.ui.grbl_console_dock = dock
        tool.hide_console = ToolGCodeSender.hide_console.__get__(tool)
        tool.show_console_if_wanted = ToolGCodeSender.show_console_if_wanted.__get__(tool)
        tool._console = MagicMock()
        tool.app.options['tools_grbl_console_visible'] = True
        tool.run()
        self.process_events()
        self.assertTrue(dock.isVisible())
        view = tool.view3d

        for index in (1, 2, 0, 2):
            tool.app.ui.notebook.setCurrentIndex(index)
            self.process_events()
            self.assertIs(tool.view3d, view)        # the 3D view stays open too
            self.assertIs(tool.app.plotcanvas3d, view.canvas)
            self.assertTrue(dock.isVisible())
            self.assertTrue(tool.app.options['tools_grbl_console_visible'])

        tool.on_plugin_cleanup()
        self.assertFalse(dock.isVisible())
        self.assertTrue(tool.app.options['tools_grbl_console_visible'])

    def test_replacing_visible_or_hidden_sender_closes_view(self):
        from PyQt6 import QtWidgets
        from appTool import AppTool

        for hidden in (False, True):
            with self.subTest(hidden=hidden):
                tool = self.make_tool()
                tool.run()
                self.process_events()
                self.assertIsNotNone(tool.view3d)
                if hidden:
                    tool.app.ui.notebook.setCurrentWidget(tool.app.ui.properties_tab)
                    self.process_events()
                other = AppTool(tool.app)
                other.pluginName = 'Other plugin'
                other.run()
                QtWidgets.QApplication.processEvents()
                self.assertIsNone(tool.view3d)
                self.assertIsNone(tool.app.plotcanvas3d)

    def test_toggle_off_closes_view_without_reopening_sender(self):
        tool = self.make_tool()
        tool.run()
        self.process_events()
        self.assertIsNotNone(tool.view3d)
        tool.run()
        self.process_events()
        self.assertEqual(tool.app.ui.notebook.indexOf(tool.app.ui.plugin_tab), -1)
        self.assertIsNone(tool.view3d)
        self.assertIsNone(tool.app.plotcanvas3d)
        tool.set_tool_ui.assert_called_once()

    def test_cleanup_after_manual_3d_close_keeps_replacement_canvas(self):
        tool = self.make_tool()
        tool.run()
        self.process_events()
        self.assertIsNotNone(tool.view3d)
        plots = tool.app.ui.plot_tab_area
        plots.closeTab(plots.indexOf(tool.app.area_3d_tab))
        tool.app.on_3d_area()
        canvas = tool.app.plotcanvas3d
        tool.on_plugin_cleanup()
        self.assertIsNone(tool.view3d)
        self.assertIs(tool.app.plotcanvas3d, canvas)
        self.assertEqual(plots.count(), 2)

    def test_locked_plugin_tab_does_not_open_3d(self):
        tool = self.make_tool()
        tool.app.plugin_tab_locked = True
        tool.run()
        tool.app.on_3d_area.assert_not_called()
        tool.set_tool_ui.assert_not_called()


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

    def test_the_stale_mesh_is_cleared_by_probe_clear_failed_3d_build_and_replacement(self):
        for case in ('probe_clear', 'failed_3d_build', 'replacement'):
            with self.subTest(case=case):
                tool = self.make_display_tool()
                if case == 'probe_clear':
                    tool.levelling._clear_probe_data()
                    self.assertFalse(tool.levelling.al_heights_valid)
                    tool.view3d.set_height_map.assert_called_once_with(None)
                elif case == 'failed_3d_build':
                    tool.levelling.al_heights_valid = False
                    tool.app.collection.get_by_name.return_value = None
                    tool.on_show_3d()
                    tool.view3d.set_toolpath.assert_called_once_with([])
                    tool.view3d.set_height_map.assert_called_once_with(None)
                else:
                    self.assertIsNotNone(tool.levelling._al_capture_context(replacement=True))
                    self.assertFalse(tool.levelling.al_heights_valid)
                    tool.view3d.set_height_map.assert_called_once_with(None)


if __name__ == '__main__':
    unittest.main()
