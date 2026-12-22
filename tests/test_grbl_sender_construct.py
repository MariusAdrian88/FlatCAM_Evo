#!/usr/bin/env python
"""
The GRBL Sender plugin must construct with the real __init__ and fill its UI.

Run: .venv/Scripts/python.exe -m pytest tests/test_grbl_sender_construct.py -q
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PyQt6 import QtWidgets, QtGui, QtCore, QtTest
from shapely import Point, box

_qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

from defaults import AppDefaults
from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
from appGUI.GUIElements import VerticalScrollArea


class FakeCollection(QtGui.QStandardItemModel):
    """The object combo needs a real item model; the sender asks it for objects by name."""

    def __init__(self):
        super().__init__()
        self.insertRows(0, 5)

    def get_by_name(self, name):
        return None

    def get_active(self):
        return None


def make_app():
    app = MagicMock()
    app.collection = FakeCollection()
    app.decimals = 4
    app.options = dict(AppDefaults.factory_defaults)
    app.defaults = app.options
    app.resource_location = 'assets/resources'
    app.app_units = 'MM'
    return app


class TestGrblSenderConstruct(unittest.TestCase):
    def test_emergency_stop_is_outside_scroll_and_survives_ui_rebuild(self):
        from tests.test_grbl_view3d import fake_canvas

        app = make_app()
        workspace = QtWidgets.QWidget()
        self.addCleanup(workspace.deleteLater)
        self.addCleanup(workspace.close)
        layout = QtWidgets.QVBoxLayout(workspace)
        app.ui.plugin_tab_layout = layout
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        app.ui.plugin_scroll_area = scroll
        app.ui.notebook.indexOf.return_value = 0
        layout.addWidget(scroll)
        canvas = fake_canvas()
        canvas.native = QtWidgets.QWidget(workspace)
        canvas.native.setMinimumSize(600, 400)
        layout.addWidget(canvas.native)
        app.plotcanvas3d = canvas
        tool = ToolGCodeSender(app)
        tool.build_ui()
        scroll.setWidget(tool)
        workspace.resize(500, 400)
        workspace.show()
        _qapp.processEvents()
        for rebuild in (False, True):
            if rebuild:
                with patch('appPlugins.Common.levelling_core.ShapeCollection'):
                    tool.set_tool_ui()
            button = tool.ui.estop_button
            self.assertTrue(canvas.native.isAncestorOf(button))
            self.assertTrue(canvas.native.isAncestorOf(tool.ui.operate_header))
            position = button.mapTo(canvas.native, QtCore.QPoint())
            scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
            scroll.hide()
            _qapp.processEvents()
            self.assertTrue(button.isVisible(), 'rebuild=%s hidden=%s native=%s' %
                            (rebuild, button.isHidden(), canvas.native.isVisible()))
            self.assertTrue(tool.ui.hold_button.isVisible())
            self.assertEqual(button.mapTo(canvas.native, QtCore.QPoint()), position)

    def test_avoidance_combo_lists_only_excellon_and_follows_checkbox(self):
        app = make_app()
        app.collection.setItem(1, QtGui.QStandardItem('Excellon'))
        app.collection.setItem(3, QtGui.QStandardItem('CNCJob'))
        app.collection.item(1).appendRow(QtGui.QStandardItem('drills'))
        app.collection.item(3).appendRow(QtGui.QStandardItem('job'))
        tool = ToolGCodeSender(app)
        tool.build_ui()
        with patch('appPlugins.Common.levelling_core.ShapeCollection'):
            tool._populate_tool_ui()
        combo = tool.ui.avoid_exc_combo
        self.assertEqual([combo.itemText(i) for i in range(combo.count())], ['drills'])
        for checked in (True, False):
            tool.ui.avoid_exc_holes_cb.setChecked(checked)
            for widget in (combo, tool.ui.avoid_exc_label, tool.ui.avoid_exc_holes_size_entry):
                self.assertEqual(widget.isHidden(), not checked)
        app.collection.item(1).appendRow(QtGui.QStandardItem('other drills'))
        self.assertEqual(combo.count(), 2)

    def test_fit_view_state_restores_in_a_new_sender(self):
        app = make_app()
        app.defaults = dict(app.options)
        tool = ToolGCodeSender(app)
        tool.build_ui()
        with patch('appPlugins.Common.levelling_core.ShapeCollection'):
            tool._populate_tool_ui()
        self.assertTrue(tool.ui.fit_view_cb.isChecked())
        tool.ui.fit_view_cb.setChecked(False)
        self.assertFalse(app.defaults['tools_gcode_fit_view'])
        restarted_app = make_app()
        restarted_app.options.update(app.defaults)
        restarted = ToolGCodeSender(restarted_app)
        restarted.build_ui()
        with patch('appPlugins.Common.levelling_core.ShapeCollection'):
            restarted._populate_tool_ui()
        self.assertFalse(restarted.ui.fit_view_cb.isChecked())

    def test_run_choices_survive_a_ui_rebuild(self):
        """Check mode, levelling, spindle RPM and the edge probe values stay across Reset Tool."""
        tool = ToolGCodeSender(make_app())
        with patch('appPlugins.Common.levelling_core.ShapeCollection'):
            tool.set_tool_ui()
            self.assertFalse(tool.ui.check_mode_cb.isChecked())
            tool.ui.check_mode_cb.setChecked(True)
            tool.ui.autolevel_cb.setChecked(True)
            tool.ui.spindle_rpm_entry.set_value(12000)
            tool.ui.edge_probe_distance_entry.set_value(7.5)
            tool.set_tool_ui()
        self.assertTrue(tool.ui.check_mode_cb.isChecked())
        self.assertTrue(tool.ui.autolevel_cb.isChecked())
        self.assertFalse(tool.ui.al_frame.isHidden())
        self.assertEqual(tool.ui.spindle_rpm_entry.get_value(), 12000)
        self.assertEqual(tool.ui.edge_probe_distance_entry.get_value(), 7.5)

    def test_camera_starts_only_at_the_first_gui_run(self):
        """Issue #82: Qt Multimedia kept a headless run on Windows from exiting when a camera was connected."""
        cameras = 'appPlugins.ToolGcodeSender.SenderCameraUI.QMediaDevices.videoInputs'
        app = make_app()
        app.defaults = MagicMock()
        app.plugin_tab_locked = False
        with patch(cameras, return_value=[]) as video_inputs, \
                patch('appPlugins.Common.levelling_core.ShapeCollection'):
            tool = ToolGCodeSender(app)
            # the app signals that reach a never-run Sender must not fail or build the UI
            tool.on_reset_tool()
            tool._select_available_excellon()
            tool.on_object_selection_changed(MagicMock(), None)
            tool._update_sim_button()
            tool._toolchange_settings_changed()
            app.headless = True
            tool.run()
            video_inputs.assert_not_called()
            app.headless = False
            # Normal builds start on the virtual twin of the default, without camera/hardware discovery.
            with patch.dict('os.environ', {'FLATCAM_SENDER_DEV': '0'}):
                tool.run()
            self.assertIsNotNone(tool.ui)
            self.assertEqual(tool.ui.controller_combo.currentData(), 'virtual_grblhal')
            video_inputs.assert_not_called()
            app.options['tools_grbl_controller'] = 'grbl'
            tool.run(toggle=False)
            video_inputs.assert_called()


class TestSelectedExcellonAvoidance(unittest.TestCase):

    def make_tool(self):
        from tests.test_levelling_tool import make_audit_tool

        tool = make_audit_tool()
        selected = SimpleNamespace(kind='excellon', obj_options={'plot': False},
                                   solid_geometry=Point(5, 5).buffer(0.5))
        other = SimpleNamespace(kind='excellon', obj_options={'plot': True},
                                solid_geometry=Point(8, 8).buffer(0.5))
        tool.app.collection.get_list.return_value = [selected, other]
        tool.app.collection.get_by_name.side_effect = {'drills': selected, 'other': other}.get
        tool.ui.avoid_exc_combo.get_value.return_value = 'drills'
        tool.ui.avoid_exc_holes_cb.get_value.return_value = True
        tool.ui.probe_tip_dia_entry.get_value.return_value = 0.2
        tool.solid_geo = box(0, 0, 10, 10)
        tool.mouse_events_connected = True
        tool.plot_probing_geo = MagicMock()
        return tool

    def test_only_selected_object_is_checked_even_when_not_plotted(self):
        tool = self.make_tool()
        self.assertFalse(tool.check_point_over_excellon(Point(5, 5).buffer(0.1), True).is_empty)
        self.assertTrue(tool.check_point_over_excellon(Point(8, 8).buffer(0.1), True).is_empty)
        tool.ui.avoid_exc_combo.get_value.return_value = 'other'
        self.assertFalse(tool.check_point_over_excellon(Point(8, 8).buffer(0.1), True).is_empty)
        self.assertTrue(tool.check_point_over_excellon(Point(5, 5).buffer(0.1), True).is_empty)
        self.assertTrue(tool.check_point_over_excellon(Point(8, 8).buffer(0.1), False).is_empty)

    def test_manual_and_grid_points_use_selected_object(self):
        with self.subTest('manual points'):
            tool = self.make_tool()
            for xy, expected_count in (((5, 5), 0), ((8, 8), 1)):
                tool.app.plotcanvas.translate_coords.return_value = xy
                tool.app.geo_editor.snap.return_value = xy
                tool.on_mouse_click_release(SimpleNamespace(pos=xy, button=1))
                self.assertEqual(len(tool.al_voronoi_geo_storage), expected_count)
        with self.subTest('grid points'):
            tool = self.make_tool()
            tool.ui.avoid_exc_holes_size_entry.get_value.return_value = 0.5
            tool.ui.al_columns_entry.get_value.return_value = 11
            tool.ui.al_rows_entry.get_value.return_value = 11
            tool.ui.al_method_radio.get_value.return_value = 'b'
            tool.app.dec_format.side_effect = lambda value, decimals: round(value, decimals)
            tool.generate_bilinear_geometry = MagicMock()
            tool.probing_gcode = MagicMock(return_value='')
            tool.on_add_grid_points()
            points = [(v['point'].x, v['point'].y) for v in tool.al_voronoi_geo_storage.values()]
            self.assertNotIn((5, 5), points)
            self.assertIn((8, 8), points)

    def test_missing_or_wrong_object_blocks_generation_and_manual_clicks(self):
        for name in ('', 'deleted', 'job'):
            with self.subTest(name=name):
                tool = self.make_tool()
                tool.ui.avoid_exc_combo.get_value.return_value = name
                tool.ui.object_combo.get_value.return_value = 'job'
                job = SimpleNamespace(kind='cncjob', gcode_parsed=[{'kind': ['C'], 'geom': tool.solid_geo}])
                tool.app.collection.get_by_name.side_effect = lambda n: job if n == 'job' else None
                tool.al_voronoi_geo_storage = {1: {'point': Point(1, 1), 'geo': None, 'height': 0.0}}
                tool.on_add_grid_points = MagicMock()
                tool.on_add_manual_points = MagicMock()
                self.assertEqual(tool.on_add_al_probepoints(), 'fail')
                tool.on_add_grid_points.assert_not_called()
                tool.on_add_manual_points.assert_not_called()
                tool.app.plotcanvas.translate_coords.return_value = (5, 5)
                tool.app.geo_editor.snap.return_value = (5, 5)
                tool.mouse_events_connected = True
                tool.on_mouse_click_release(SimpleNamespace(pos=(5, 5), button=1))
                self.assertEqual(len(tool.al_voronoi_geo_storage), 1)
                self.assertIn('Excellon', str(tool.app.inform.emit.call_args))


class TestBaudratePersists(unittest.TestCase):

    def populate(self, app):
        app.options['tools_grbl_controller'] = 'grbl'
        tool = ToolGCodeSender(app)
        tool.build_ui()
        with patch('appPlugins.Common.levelling_core.ShapeCollection'):
            tool._populate_tool_ui()
        return tool

    def test_baudrate_is_added_selected_and_saved(self):
        with self.subTest('a custom rate is added and selected'):
            app = make_app()
            app.options["tools_grbl_baudrate"] = '256000'
            tool = self.populate(app)
            combo = tool.ui.baudrates_list_combo
            self.assertEqual(combo.currentText(), '256000')
            self.assertEqual([combo.itemText(i) for i in range(combo.count())].count('256000'), 1)
        with self.subTest('the selection and an added rate are saved'):
            app = make_app()
            tool = self.populate(app)
            tool.ui.baudrates_list_combo.setCurrentText('9600')
            self.assertEqual(app.options["tools_grbl_baudrate"], '9600')
            # 250000 is not in the default list, so the menu action adds it
            tool.on_grbl_add_baudrate(250000)
            self.assertEqual(app.options["tools_grbl_baudrate"], '250000')


if __name__ == '__main__':
    unittest.main()
