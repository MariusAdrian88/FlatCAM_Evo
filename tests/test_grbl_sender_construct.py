#!/usr/bin/env python
"""
The GRBL Sender plugin must construct with the real __init__ and fill its UI.

Run: .venv/Scripts/python.exe -m pytest tests/test_grbl_sender_construct.py -q
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tempfile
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
        self.assertTrue(app.defaults['tools_gcode_fit_view'])     # for this session only
        restarted = ToolGCodeSender(app)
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

    def test_the_mouse_wheel_changes_no_value_without_the_focus(self):
        """A scroll over the panel must not change a feed, a speed, steps/mm, a jog step or the tab."""
        from appGUI.preferences.tools.ToolsGrblSenderPrefGroupUI import ToolsGrblSenderPrefGroupUI
        from appPlugins.Common.ecut.ecut_config import EcutBoardConfig
        from appPlugins.ToolGcodeSender.SenderMotion import EcutMotionDialog
        from appPlugins.ToolGcodeSender.SenderSimulation import SimulationDialog

        app = make_app()
        tool = ToolGCodeSender(app)
        tool.build_ui()
        with patch('appPlugins.Common.levelling_core.ShapeCollection'):
            tool._populate_tool_ui()
        axis = dict(steps_per_mm=400, max_velocity_mm_s=5, acceleration_mm_s2=40, deceleration_mm_s2=None,
                    soft_limits_enabled=False, soft_limit_negative_mm=-100, soft_limit_positive_mm=100,
                    backlash_mm=0.0, backlash_compensation_enabled=False)
        motion = EcutMotionDialog({'revision': 'r1', 'interpolation_factor': 64, 'axes': [dict(axis)] * 4,
                                   'hardware': EcutBoardConfig().to_dict()})
        roots = [motion, SimulationDialog(tool), ToolsGrblSenderPrefGroupUI(app)]
        # some pages of the panel (camera, registration) are not children of the tool until they are shown
        roots += [w for w in vars(tool.ui).values() if isinstance(w, QtWidgets.QWidget)]

        def state(widget):
            if isinstance(widget, (QtWidgets.QComboBox, QtWidgets.QTabBar)):
                return widget.currentIndex()
            return widget.value()

        kinds = (QtWidgets.QAbstractSpinBox, QtWidgets.QComboBox, QtWidgets.QAbstractSlider, QtWidgets.QTabBar)
        widgets = [w for root in roots for kind in kinds for w in root.findChildren(kind)
                   if not isinstance(w, QtWidgets.QScrollBar)
                   and not (isinstance(w, QtWidgets.QTabBar) and w.isHidden())]    # no pointer over a hidden bar
        widgets += [w for w in vars(tool.ui).values() if isinstance(w, kinds)]
        self.assertTrue(widgets)
        changed = []
        for widget in dict.fromkeys(widgets):
            for delta in (120, -120):
                event = QtGui.QWheelEvent(
                    QtCore.QPointF(2, 2), QtCore.QPointF(2, 2), QtCore.QPoint(), QtCore.QPoint(0, delta),
                    QtCore.Qt.MouseButton.NoButton, QtCore.Qt.KeyboardModifier.NoModifier,
                    QtCore.Qt.ScrollPhase.NoScrollPhase, False)
                before = state(widget)
                # not sendEvent() or event(): a parent would accept the ignored event, a disabled widget would skip it
                widget.wheelEvent(event)
                if event.isAccepted() or state(widget) != before:
                    changed.append('%s %r in %s' % (type(widget).__name__, widget.toolTip()[:40],
                                                    type(widget.parentWidget()).__name__))
                    break
        self.assertEqual(changed, [], '\n' + '\n'.join(changed))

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
        tool.levelling.solid_geo = box(0, 0, 10, 10)
        tool.levelling.mouse_events_connected = True
        tool.levelling.plot_probing_geo = MagicMock()
        return tool

    def test_only_selected_object_is_checked_even_when_not_plotted(self):
        tool = self.make_tool()
        self.assertFalse(tool.levelling.check_point_over_excellon(Point(5, 5).buffer(0.1), True).is_empty)
        self.assertTrue(tool.levelling.check_point_over_excellon(Point(8, 8).buffer(0.1), True).is_empty)
        tool.ui.avoid_exc_combo.get_value.return_value = 'other'
        self.assertFalse(tool.levelling.check_point_over_excellon(Point(8, 8).buffer(0.1), True).is_empty)
        self.assertTrue(tool.levelling.check_point_over_excellon(Point(5, 5).buffer(0.1), True).is_empty)
        self.assertTrue(tool.levelling.check_point_over_excellon(Point(8, 8).buffer(0.1), False).is_empty)

    def test_manual_and_grid_points_use_selected_object(self):
        with self.subTest('manual points'):
            tool = self.make_tool()
            for xy, expected_count in (((5, 5), 0), ((8, 8), 1)):
                tool.app.plotcanvas.translate_coords.return_value = xy
                tool.app.geo_editor.snap.return_value = xy
                tool.levelling.on_mouse_click_release(SimpleNamespace(pos=xy, button=1))
                self.assertEqual(len(tool.levelling.al_voronoi_geo_storage), expected_count)
        with self.subTest('grid points'):
            tool = self.make_tool()
            tool.ui.avoid_exc_holes_size_entry.get_value.return_value = 0.5
            tool.ui.al_columns_entry.get_value.return_value = 11
            tool.ui.al_rows_entry.get_value.return_value = 11
            tool.ui.al_method_radio.get_value.return_value = 'b'
            tool.app.dec_format.side_effect = lambda value, decimals: round(value, decimals)
            tool.levelling.generate_bilinear_geometry = MagicMock()
            tool.probing_gcode = MagicMock(return_value='')
            tool.levelling.on_add_grid_points()
            points = [(v['point'].x, v['point'].y) for v in tool.levelling.al_voronoi_geo_storage.values()]
            self.assertNotIn((5, 5), points)
            self.assertIn((8, 8), points)

    def test_missing_or_wrong_object_blocks_generation_and_manual_clicks(self):
        for name in ('', 'deleted', 'job'):
            with self.subTest(name=name):
                tool = self.make_tool()
                tool.ui.avoid_exc_combo.get_value.return_value = name
                tool.ui.object_combo.get_value.return_value = 'job'
                job = SimpleNamespace(kind='cncjob', gcode_parsed=[{'kind': ['C'], 'geom': tool.levelling.solid_geo}])
                tool.app.collection.get_by_name.side_effect = lambda n: job if n == 'job' else None
                tool.levelling.al_voronoi_geo_storage = {1: {'point': Point(1, 1), 'geo': None, 'height': 0.0}}
                tool.levelling.on_add_grid_points = MagicMock()
                tool.levelling.on_add_manual_points = MagicMock()
                self.assertEqual(tool.levelling.on_add_al_probepoints(), 'fail')
                tool.levelling.on_add_grid_points.assert_not_called()
                tool.levelling.on_add_manual_points.assert_not_called()
                tool.app.plotcanvas.translate_coords.return_value = (5, 5)
                tool.app.geo_editor.snap.return_value = (5, 5)
                tool.levelling.mouse_events_connected = True
                tool.levelling.on_mouse_click_release(SimpleNamespace(pos=(5, 5), button=1))
                self.assertEqual(len(tool.levelling.al_voronoi_geo_storage), 1)
                self.assertIn('Excellon', str(tool.app.inform.emit.call_args))


class TestSessionSettings(unittest.TestCase):
    """A plugin widget changes a setting for this session only; Preferences hold the permanent value."""

    def make_tool(self):
        from appHandlers.appLifecycle import AppLifecycle
        from defaults import AppOptions

        app = make_app()
        app.defaults = AppDefaults()
        app.options = AppOptions(version='test', defaults=app.defaults)
        tool = ToolGCodeSender(app)
        app.grbl_sender_tool = tool
        app.options.set_change_callback(AppLifecycle(app).on_options_value_changed)
        with patch('appPlugins.Common.levelling_core.ShapeCollection'):
            tool.set_tool_ui()
        return tool

    def apply_preference(self, tool, key, value):
        """What Preferences Apply does with a changed key."""
        tool.app.defaults[key] = value
        tool.app.options.options.callback(key)

    def test_a_camera_setting_stays_in_the_session_until_preferences_replace_it(self):
        with patch.dict(os.environ, {'FLATCAM_SENDER_DEV': '1'}), \
                patch('appPlugins.ToolGcodeSender.SenderCameraUI.QMediaDevices.videoInputs', return_value=[]):
            tool = self.make_tool()
            tool.ui.camera_widget.mirror_cb.set_value(True)
            with patch('appPlugins.Common.levelling_core.ShapeCollection'):
                tool.set_tool_ui()
            self.assertTrue(tool.ui.camera_widget.mirror())
            self.assertFalse(tool.app.defaults['tools_camera_mirror'])
            self.apply_preference(tool, 'tools_camera_rotation', 180)
            self.assertEqual(tool.ui.camera_widget.rotation(), 180)
            self.assertTrue(tool.ui.camera_widget.mirror())     # not changed in Preferences

    def test_closing_the_console_dock_keeps_the_preferences_value(self):
        from appGUI.MainGUI import MainGUI

        app = make_app()
        app.defaults = AppDefaults()
        app.grbl_sender_tool = None
        MainGUI.on_grbl_console_closed(MagicMock(app=app))
        self.assertTrue(app.defaults['tools_grbl_console_visible'])
        tool = ToolGCodeSender(app)     # the plugin that is made later sees the closed dock
        self.assertFalse(tool.session_option('tools_grbl_console_visible'))

    def test_the_console_history_is_saved_and_loaded(self):
        tool = self.make_tool()
        tool._command_history.add('$$')
        path = os.path.join(tempfile.mkdtemp(), 'defaults.json')
        tool.app.defaults.write(path)
        loaded = AppDefaults()
        loaded.load(path, MagicMock())
        self.assertEqual(loaded['tools_grbl_console_history'], ['$$'])

    def test_widget_changes_stay_in_the_session_until_preferences_replace_them(self):
        tool = self.make_tool()
        ui = tool.ui
        keys = ('tools_grbl_controller', 'tools_grbl_network_host', 'tools_grbl_jog_step',
                'tools_grbl_spindle_rpm', 'tools_grbl_edge_distance')
        permanent = {key: tool.app.defaults[key] for key in keys}

        ui.controller_combo.setCurrentIndex(ui.controller_combo.findData('virtual_ecut'))
        ui.network_host_entry.set_value('10.0.0.7')
        ui.network_host_entry.editingFinished.emit()
        ui.jog_step_entry.set_value(0.25)
        ui.jog_step_entry.spinner.editingFinished.emit()
        ui.spindle_rpm_entry.set_value(12000)
        ui.edge_probe_distance_entry.set_value(7.5)
        with patch('appPlugins.Common.levelling_core.ShapeCollection'):
            tool.set_tool_ui()
        ui = tool.ui
        self.assertEqual({key: tool.app.defaults[key] for key in keys}, permanent)
        self.assertEqual(ui.controller_combo.currentData(), 'virtual_ecut')
        self.assertEqual(ui.jog_step_entry.get_value(), 0.25)
        self.assertEqual(ui.spindle_rpm_entry.get_value(), 12000)
        self.assertEqual(ui.edge_probe_distance_entry.get_value(), 7.5)

        self.apply_preference(tool, 'tools_grbl_jog_step', 2.0)
        self.apply_preference(tool, 'tools_grbl_spindle_rpm', 9000)
        self.assertEqual(ui.jog_step_entry.get_value(), 2.0)
        self.assertEqual(tool.session_option('tools_grbl_jog_step'), 2.0)
        self.assertEqual(ui.spindle_rpm_entry.get_value(), 9000)
        self.assertEqual(ui.edge_probe_distance_entry.get_value(), 7.5)     # not saved in Preferences: it stays

    def test_a_connection_setting_of_preferences_shows_when_the_connection_ends(self):
        tool = self.make_tool()
        tool.app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
        combo = tool.ui.controller_combo
        combo.setCurrentIndex(combo.findData('virtual_grbl'))
        tool.ui.com_connect_button.click()
        self.assertTrue(tool.machine_connected())

        self.apply_preference(tool, 'tools_grbl_controller', 'virtual_ecut')
        self.assertEqual(combo.currentData(), 'virtual_grbl')      # the widgets show the open connection
        tool.ui.com_connect_button.click()
        self.assertFalse(tool.machine_connected())
        self.assertEqual(combo.currentData(), 'virtual_ecut')


class TestBaudratePersists(unittest.TestCase):

    def populate(self, app):
        app.options['tools_grbl_controller'] = 'grbl'
        tool = ToolGCodeSender(app)
        tool.build_ui()
        with patch('appPlugins.Common.levelling_core.ShapeCollection'):
            tool._populate_tool_ui()
        return tool

    def test_baudrate_is_added_selected_and_kept_for_the_session(self):
        with self.subTest('a custom rate is added and selected'):
            app = make_app()
            app.options["tools_grbl_baudrate"] = '256000'
            tool = self.populate(app)
            combo = tool.ui.baudrates_list_combo
            self.assertEqual(combo.currentText(), '256000')
            self.assertEqual([combo.itemText(i) for i in range(combo.count())].count('256000'), 1)
        with self.subTest('the selection and an added rate are kept for the session'):
            app = make_app()
            tool = self.populate(app)
            tool.ui.baudrates_list_combo.setCurrentText('9600')
            self.assertEqual(tool.session_option("tools_grbl_baudrate"), '9600')
            # 250000 is not in the default list, so the menu action adds it
            tool.on_grbl_add_baudrate(250000)
            self.assertEqual(tool.session_option("tools_grbl_baudrate"), '250000')
            self.assertEqual(app.options["tools_grbl_baudrate"], '115200')


if __name__ == '__main__':
    unittest.main()
