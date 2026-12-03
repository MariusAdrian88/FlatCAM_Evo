"""Tests for the multiple projects feature: ProjectManager and the handlers that read app.collection."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PyQt6 import QtWidgets


class FakeCollection:
    def __init__(self, objects=None):
        self.view = QtWidgets.QWidget()
        self.objects = list(objects or [])

    def get_list(self):
        return list(self.objects)

    def has_promises(self):
        return False

    def has_plot_promises(self):
        return False


def make_app(collection=None):
    from defaults import AppOptions
    # a merged AppOptions, as in the App: it stores the project keys and sends the other keys to "defaults"
    defaults = {'units': 'MM', 'global_gridx': 1.0}
    return SimpleNamespace(
        collection=collection or FakeCollection(), defaults=defaults,
        options=AppOptions(version='test', baseline=defaults, defaults=defaults), project_filename=None,
        should_we_save=False, settings_changed=False, projects=None, all_objects_list=[], inform=Mock(), log=Mock(),
        ui=SimpleNamespace(set_ui_title=Mock(), plugin_scroll_area=Mock(widget=Mock(return_value=None))),
        headless=False, app_units='MM', app_plugins=[], delete_selection_shape=Mock(), tool_shapes=None, hover_shapes=None,
        geo_editor=None, grb_editor=None, exc_editor=None, exc_areas=None,
        preferencesUiManager=SimpleNamespace(resolve_pending_edits=Mock(return_value=True), project_changed=Mock(),
                                             has_pending_edits=lambda: False, defaults_write_form=Mock()),
        proc_container=SimpleNamespace(get_procs_count=Mock(return_value=0)),
        workers=SimpleNamespace(pending_count=Mock(return_value=0)), call_source='app',
        save_in_progress=False, project_save_pending=False, app_obj=SimpleNamespace(load_batches=set()), plotcanvas=None,
        keep_sender_on_reset=None, grbl_sender_tool=None, decide_machine_on_reset=Mock(return_value='replace'))


def make_manager(app=None):
    from appHandlers.appProjects import ProjectManager
    app = app or make_app()
    manager = ProjectManager(app, collection_factory=FakeCollection)
    manager.before_switch = Mock()
    manager.deactivate = Mock()
    manager.activate = Mock()
    manager.reset_options = Mock()
    return app, manager


class TestProjectManagerCore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def _check_layout_formats_inch_grid_and_snap_entries(self):
        from appHandlers.appLifecycle import AppLifecycle

        app = Mock()
        for name in ('grid_gap_x_entry', 'grid_gap_y_entry', 'snap_max_dist_entry'):
            setattr(app.ui, name, QtWidgets.QLineEdit())
        options = {'units': 'IN', 'global_gridx': '0.050000000000000003', 'global_gridy': 0.1 + 0.2,
                   'global_snap_max': 0.01 + 0.05}
        handler = SimpleNamespace(app=app, defaults=Mock(), log=Mock(), options=options)
        with patch('PyQt6.QtCore.QSettings'):
            AppLifecycle.on_layout(handler, 'compact')
        assert app.ui.grid_gap_x_entry.text() == '0.05'
        assert app.ui.grid_gap_y_entry.text() == '0.3'
        assert app.ui.snap_max_dist_entry.text() == '0.06'

    def test_running_script_keeps_its_project_active(self):
        app, manager = make_manager()
        first = manager.active
        second = manager.add_context('Board_B')
        app.script_state = 'running'
        self.assertFalse(manager.switch(second))
        self.assertIs(manager.active, first)
        self.assertIs(app.collection, first.collection)
        app.script_state = 'completed'
        self.assertTrue(manager.switch(second))

    def test_switch_swaps_the_app_state(self):
        from appGUI.GUIElements import FCEntry2

        with self.subTest(refresh='layout rebuild'):
            self._check_layout_formats_inch_grid_and_snap_entries()

        app, manager = make_manager()
        grid_x_mm, grid_y_mm = 1.27, 0.23456789123456789
        app.defaults['global_gridx'] = str(grid_x_mm)
        app.defaults['global_gridy'] = grid_y_mm
        app.ui.grid_gap_x_entry = FCEntry2()
        app.ui.grid_gap_y_entry = FCEntry2()
        app.defaults['global_snap_max'] = 0.05
        app.ui.snap_max_dist_entry = FCEntry2()
        app.app_units = 'MM'
        app.ui.units_label = QtWidgets.QLabel('[mm]')
        first = manager.active
        second = manager.add_context('Board_B')
        second.options = {'units': 'IN'}
        second.filename = 'b.FlatPrj'
        second.should_we_save = True
        app.project_filename = 'a.FlatPrj'
        app.should_we_save = False

        self.assertTrue(manager.switch(second))

        self.assertIs(manager.active, second)
        self.assertIs(app.collection, second.collection)
        self.assertEqual(app.options['units'], 'IN')
        self.assertEqual(app.ui.units_label.text(), '[in]')
        self.assertIn('inch', app.ui.units_label.toolTip())
        self.assertAlmostEqual(app.options['global_gridx'], grid_x_mm / 25.4)
        with self.subTest(switch='MM to IN'):
            self.assertEqual(app.ui.grid_gap_x_entry.text(), '0.05')
            self.assertEqual(app.ui.grid_gap_y_entry.text(), format(app.options['global_gridy'], '.15g'))
            self.assertAlmostEqual(float(app.ui.snap_max_dist_entry.text()), 0.05 / 25.4)
        self.assertEqual(app.project_filename, 'b.FlatPrj')
        self.assertTrue(app.should_we_save)
        self.assertEqual(app.all_objects_list, [])
        self.assertIs(manager.stack.currentWidget(), second.collection.view)
        # the old state is written back to the old context; only the project keys are kept
        self.assertEqual(first.options, {'units': 'MM'})
        self.assertEqual(first.filename, 'a.FlatPrj')
        self.assertFalse(first.should_we_save)
        manager.deactivate.assert_called_once_with(first)
        manager.activate.assert_called_once_with(second)
        app.ui.set_ui_title.assert_called_with(name='Board_B')

        self.assertTrue(manager.switch(first))
        self.assertEqual(app.options['units'], 'MM')
        self.assertEqual(app.ui.units_label.text(), '[mm]')
        self.assertIn('millimeter', app.ui.units_label.toolTip())
        with self.subTest(switch='IN to MM'):
            self.assertEqual(float(app.ui.grid_gap_x_entry.get_value()), grid_x_mm)
            self.assertEqual(float(app.ui.grid_gap_y_entry.get_value()), grid_y_mm)
            self.assertEqual(app.ui.snap_max_dist_entry.text(), '0.05')

class TestProjectManagerLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_rename_refuses_a_used_name(self):
        app, manager = make_manager()
        manager.new()
        self.assertFalse(manager.rename(manager.active, 'Project_1'))
        self.assertEqual(manager.active.name, 'Project_2')

    def test_saved_project_with_all_objects_deleted_is_dirty(self):
        # the deletion of all the objects of a saved project is a change that must be saved
        app, manager = make_manager()
        app.should_we_save = True
        self.assertFalse(manager.is_dirty(manager.active))
        app.project_filename = os.path.join('folder', 'Project_1.FlatPrj')
        self.assertTrue(manager.is_dirty(manager.active))
        # so the GUI close asks and the Tcl close needs -force
        self.assertFalse(manager.close(manager.active))
        self.assertTrue(manager.close(manager.active, force=True))

    def test_empty_settings_project_requires_save_before_close(self):
        app, manager = make_manager()
        ctx = manager.active
        manager.mark_settings_changed()
        self.assertTrue(manager.is_dirty(ctx))
        self.assertFalse(manager.close(ctx))
        manager.ask_save = Mock(return_value='cancel')
        self.assertFalse(manager.request_close(ctx))
        manager.ask_save = Mock(return_value='yes')
        manager.ask_save_path = Mock(return_value='settings.FlatPrj')
        app.f_handlers = SimpleNamespace(save_project_checked=Mock(return_value=False))
        self.assertFalse(manager.request_close(ctx))
        self.assertTrue(manager.is_dirty(ctx))
        app.f_handlers.save_project_checked.return_value = True
        self.assertTrue(manager.save_context(ctx))
        self.assertFalse(manager.is_dirty(ctx))
        self.assertTrue(ctx.settings_changed)
        self.assertTrue(manager.request_close(ctx))

    def test_tool_settings_changes_dirty_empty_project_only_when_changed(self):
        from appPlugins.ToolEtchCompensation.EtchCompensation import ToolEtchCompensation
        from appPlugins.ToolFollow.Follow import ToolFollow
        from appPlugins.ToolPhotoCarve.PhotoCarve import ToolPhotoCarve
        from appPlugins.ToolLevelling.Levelling import ToolLevelling

        cases = (
            (ToolEtchCompensation.store_values, {'thickness': 35, 'mode': 'factor', 'etchant': 'cucl2',
                                               'factor': 2, 'offset_um': 0}),
            (ToolFollow.store_values, {'simplify': True, 'tolerance': 0.1, 'union': False, 'merge': False,
                                      'dia_mode': 'default', 'select': 'all', 'area_shape': 'square'}),
            (ToolPhotoCarve.form_to_storage, None),
            (ToolLevelling.persist_probe_preference, 'tools_al_plot_points'),
            (ToolLevelling.persist_probe_preference, 'tools_al_avoid_exc_holes'),
        )
        for writer, values in cases:
            with self.subTest(writer=writer.__qualname__, values=values):
                app, manager = make_manager()
                app.projects = manager
                tool = SimpleNamespace(app=app, form_values=lambda: {'tools_photocarve_depth': 0.2})
                args = (values, True) if isinstance(values, str) else (() if values is None else (values,))
                writer(tool, *args)
                self.assertTrue(manager.is_dirty(manager.active))
                app.should_we_save = False
                writer(tool, *args)
                self.assertFalse(manager.is_dirty(manager.active))

    def test_tcl_project_setting_changes_require_save_but_application_settings_do_not(self):
        from tclCommands.TclCommandSetSys import TclCommandSetSys

        app, manager = make_manager()
        app.projects = manager
        app.defaults = SimpleNamespace(propagate_defaults=lambda: None)
        app.options['tools_mill_cutz'] = -1.0
        command = TclCommandSetSys(app)
        command.execute({'name': 'tools_mill_cutz', 'value': '-2'}, [])
        self.assertTrue(manager.is_dirty(manager.active))
        app.should_we_save = False
        command.execute({'name': 'tools_mill_cutz', 'value': '-2'}, [])
        self.assertFalse(manager.is_dirty(manager.active))
        command.execute({'name': 'global_gridx', 'value': '2'}, [])
        self.assertFalse(manager.is_dirty(manager.active))

    def test_update_refuses_unsaved_settings_in_inactive_project(self):
        from appMain import App

        app, manager = make_manager()
        app.projects = manager
        manager.mark_settings_changed()
        manager.new()
        self.assertFalse(app.should_we_save)
        self.assertFalse(App._updater_shutdown_preflight(app))

    def test_exit_without_manager_asks_about_empty_settings_project(self):
        from appHandlers.appLifecycle import AppLifecycle

        app = make_app()
        app.settings_changed = True
        app.should_we_save = True
        app.resource_location = 'assets/resources'
        app.ui = QtWidgets.QWidget()
        lifecycle = AppLifecycle(app)
        lifecycle.quit_application = Mock()
        cancel = object()
        with patch('appHandlers.appLifecycle.FCMessageBox') as box:
            box.return_value.addButton.side_effect = [object(), object(), cancel]
            box.return_value.clickedButton.return_value = cancel
            lifecycle.final_save()
        lifecycle.quit_application.assert_not_called()
        app.ui.close()

    def test_synchronous_save_keeps_changes_made_while_writing(self):
        app, manager = make_manager()
        manager.mark_settings_changed()
        manager.ask_save_path = Mock(return_value='settings.FlatPrj')

        def save(path, silent):
            manager.mark_settings_changed()
            return True

        app.f_handlers = SimpleNamespace(save_project_checked=save)
        manager.ask_save = Mock(return_value='yes')
        self.assertFalse(manager.request_close(manager.active))
        self.assertTrue(manager.is_dirty(manager.active))

    def test_empty_settings_project_close_all_quit_and_restart_answers(self):
        from appHandlers.appLifecycle import AppLifecycle
        from appTranslation import save_before_restart

        for action in ('close_all', 'quit', 'restart'):
            for answer, saved, allowed in (('yes', True, True), ('no', True, True),
                                           ('cancel', True, False), ('yes', False, False)):
                with self.subTest(action=action, answer=answer, saved=saved):
                    app, manager = make_manager()
                    app.projects = manager
                    manager.mark_settings_changed()
                    manager.ask_save = Mock(return_value=answer)
                    manager.ask_save_path = Mock(return_value='settings.FlatPrj')
                    app.f_handlers = SimpleNamespace(save_project_checked=Mock(return_value=saved))
                    if action == 'close_all':
                        self.assertEqual(manager.request_close_all(), allowed)
                    elif action == 'restart':
                        self.assertEqual(save_before_restart(app), allowed)
                    else:
                        lifecycle = AppLifecycle(app)
                        lifecycle.quit_application = Mock(return_value=True)
                        lifecycle.final_save()
                        self.assertEqual(lifecycle.quit_application.called, allowed)
                    if not allowed:
                        self.assertTrue(manager.is_dirty(manager.active))

    def test_close_last_project_leaves_one_empty_project(self):
        app, manager = make_manager()
        first = manager.active
        self.assertTrue(manager.close(first))
        self.assertEqual(len(manager.contexts), 1)
        self.assertIsNot(manager.active, first)
        self.assertEqual(manager.active.name, 'Project_2')

class TestProjectManagerDialogs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def path(self, name):
        return os.path.join(self.directory.name, name)

    def test_prepare_open_of_an_open_file_yes_reloads(self):
        app, manager = make_manager(make_app(FakeCollection([object()])))
        first = manager.active
        app.project_filename = self.path('Board.FlatPrj')
        manager.new()
        manager.ask_yes_no = Mock(return_value=True)
        self.assertTrue(manager.prepare_open(self.path('Board.FlatPrj')))
        self.assertIs(manager.active, first)
        manager.ask_yes_no.assert_called_once()

    def test_prepare_open_preserves_explicit_settings_but_reuses_untouched_project(self):
        app, manager = make_manager()
        first = manager.active
        self.assertTrue(manager.prepare_open(self.path('Board.FlatPrj')))
        self.assertIs(manager.active, first)
        manager.mark_settings_changed()
        # A saved copy can clear the dirty flag without making explicit settings untouched again.
        app.should_we_save = False
        self.assertTrue(manager.prepare_open(self.path('Other.FlatPrj')))
        self.assertIsNot(manager.active, first)

    def test_prepare_open_of_an_open_file_no_only_switches(self):
        app, manager = make_manager(make_app(FakeCollection([object()])))
        first = manager.active
        app.project_filename = self.path('Board.FlatPrj')
        manager.new()
        manager.ask_yes_no = Mock(return_value=False)
        self.assertFalse(manager.prepare_open(self.path('Board.FlatPrj')))
        self.assertIs(manager.active, first)

    def test_save_context_writes_the_target_file(self):
        app, manager = make_manager(make_app(FakeCollection([object()])))
        app.project_filename = self.path('Project_1.FlatPrj')
        app.should_we_save = True
        app.f_handlers = SimpleNamespace(save_project_checked=Mock(return_value=True))
        manager.rename(manager.active, 'Board_B')

        self.assertTrue(manager.save_context(manager.active))

        target = self.path('Board_B.FlatPrj')
        app.f_handlers.save_project_checked.assert_called_once_with(target, silent=True)
        self.assertEqual(app.project_filename, target)
        self.assertFalse(app.should_we_save)
        self.assertFalse(app.save_in_progress)

    def test_save_context_failure_keeps_the_project_dirty(self):
        app, manager = make_manager(make_app(FakeCollection([object()])))
        app.project_filename = self.path('Project_1.FlatPrj')
        app.should_we_save = True
        app.f_handlers = SimpleNamespace(save_project_checked=Mock(return_value=False))
        manager.rename(manager.active, 'Board_B')

        self.assertFalse(manager.save_context(manager.active))

        self.assertTrue(app.should_we_save)
        self.assertEqual(app.project_filename, self.path('Project_1.FlatPrj'))
        self.assertFalse(app.save_in_progress)

    def test_save_context_of_the_active_project_waits_for_a_pending_save(self):
        # switch() returns at once for the active project, so save_context() must check the pending save itself
        app, manager = make_manager(make_app(FakeCollection([object()])))
        app.project_filename = self.path('Project_1.FlatPrj')
        app.should_we_save = True
        app.project_save_pending = True
        app.f_handlers = SimpleNamespace(save_project_checked=Mock(return_value=True))

        self.assertFalse(manager.save_context(manager.active))

        app.f_handlers.save_project_checked.assert_not_called()
        self.assertTrue(app.should_we_save)
        app.inform.emit.assert_called_once()

class TestExitWithProjects(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # keep a reference: a QApplication without one is collected and the next QWidget aborts the process
        cls.qt_app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def make_lifecycle(self, dirty):
        from appHandlers.appLifecycle import AppLifecycle
        start = SimpleNamespace(name='Board_A')
        projects = SimpleNamespace(active=start, dirty_contexts=Mock(return_value=dirty),
                                   ask_save=Mock(), save_context=Mock(return_value=True),
                                   switch=Mock(return_value=True), return_to=Mock())
        app = SimpleNamespace(save_in_progress=False, projects=projects, trayIcon=Mock(),
                              inform=Mock(), log=Mock(), should_we_save=False, headless=False,
                              preferencesUiManager=SimpleNamespace(resolve_pending_edits=lambda: True))
        lifecycle = AppLifecycle.__new__(AppLifecycle)
        lifecycle.app = app
        lifecycle.inform = app.inform
        lifecycle.options, lifecycle.defaults = {}, {}
        lifecycle.quit_application = Mock(return_value=True)
        return lifecycle, projects, start

    def test_ask_save_off_quits_without_a_question(self):
        lifecycle, projects, start = self.make_lifecycle([SimpleNamespace(name='A')])
        lifecycle.options['global_ask_save_on_exit'] = False
        lifecycle.final_save()
        projects.ask_save.assert_not_called()
        projects.save_context.assert_not_called()
        lifecycle.quit_application.assert_called_once_with()

    def test_each_dirty_project_is_asked(self):
        first, second = SimpleNamespace(name='A'), SimpleNamespace(name='B')
        lifecycle, projects, start = self.make_lifecycle([first, second])
        projects.ask_save.side_effect = ['yes', 'no']
        lifecycle.final_save()
        self.assertEqual(projects.ask_save.call_count, 2)
        projects.save_context.assert_called_once_with(first, visuals=False)
        lifecycle.quit_application.assert_called_once_with()

    def test_cancel_stops_the_exit_and_restores_the_active_project(self):
        first = SimpleNamespace(name='A')
        lifecycle, projects, start = self.make_lifecycle([first])
        projects.ask_save.return_value = 'cancel'
        lifecycle.final_save()
        lifecycle.quit_application.assert_not_called()
        projects.return_to.assert_called_once_with(start)

    def test_failed_save_stops_the_exit(self):
        first = SimpleNamespace(name='A')
        lifecycle, projects, start = self.make_lifecycle([first])
        projects.ask_save.return_value = 'yes'
        projects.save_context.return_value = False
        lifecycle.final_save()
        lifecycle.quit_application.assert_not_called()

    def test_refused_quit_after_the_save_of_an_inactive_project_returns_to_the_start_project(self):
        from types import MethodType
        from appHandlers.appLifecycle import AppLifecycle
        # the real ProjectManager: Board_A is active and on the canvas, Board_B is not active and has changes
        app, manager = make_manager()
        first = manager.active
        second = manager.add_context('Board_B')
        second.filename = 'Board_B.FlatPrj'
        second.should_we_save = True
        app.projects = manager
        app.trayIcon = Mock()
        app.f_handlers = SimpleNamespace(save_project_checked=Mock(return_value=True))
        manager.ask_save = Mock(return_value='yes')
        lifecycle = AppLifecycle.__new__(AppLifecycle)
        lifecycle.app = app
        lifecycle.inform = app.inform
        lifecycle.options, lifecycle.defaults = {}, {}
        # the real quit_application(); only the answer of the Tools Database question is mocked
        lifecycle.quit_application = MethodType(AppLifecycle.quit_application, lifecycle)
        lifecycle._confirm_tools_database = Mock(return_value=False)

        lifecycle.final_save()

        # Board_B is saved, then the quit is refused
        app.f_handlers.save_project_checked.assert_called_once_with('Board_B.FlatPrj', silent=True)
        self.assertFalse(second.should_we_save)
        # the live state is Board_A again, the same project that the canvas shows
        self.assertIs(manager.active, first)
        self.assertIs(app.collection, first.collection)
        self.assertIs(manager.stack.currentWidget(), first.collection.view)
        self.assertIs(manager.displayed, first)
        app.trayIcon.hide.assert_not_called()


class TestProjectRendering(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_switch_retains_prepared_shapes_and_close_releases_them(self):
        from appHandlers.appProjects import ProjectManager
        from appHandlers.appPlotManager import AppPlotManager
        from appObjects.AppObjectTemplate import FlatCAMObj
        from appGUI.VisPyVisuals import ShapeCollectionVisual, ShapeGroup
        from shapely.geometry import Polygon
        from vispy.gloo.context import FakeCanvas
        from contextlib import nullcontext
        from unittest.mock import MagicMock

        canvas = FakeCanvas()
        for caching, disable in ((False, False), (True, False), (True, True)):
            with self.subTest(caching=caching, disable=disable):
                app, manager = make_manager()
                app.defaults['global_project_caching'] = caching
                app.setup_default_properties_tab = Mock()
                app.preferencesUiManager = SimpleNamespace(defaults_write_form=Mock(), has_pending_edits=lambda: False,
                    resolve_pending_edits=lambda **kwargs: True, project_changed=Mock())
                app.init_tools = Mock()
                app.ui.notebook, app.ui.plugin_tab = Mock(indexOf=Mock(return_value=-1)), Mock()
                app.plotcanvas = SimpleNamespace(redraw=Mock(), follow_units=Mock())
                app.proc_container.new = lambda *args: nullcontext()
                app.clear_pool = Mock()
                app.inform = MagicMock()
                app.worker_task = SimpleNamespace(emit=lambda task: task['fcn'](*task['params']))
                app.plot_manager = AppPlotManager(app)
                app.plot_all = app.plot_manager.plot_all
                manager.deactivate = ProjectManager.deactivate.__get__(manager)
                manager.activate = ProjectManager.activate.__get__(manager)
                shapes = ShapeCollectionVisual(pool=None, fcoptions={'global_graphic_engine_3d_no_mp': True})
                objects = []
                for visible in (True, False):
                    obj = SimpleNamespace(kind='geometry', obj_options={'plot': visible},
                                          shapes=ShapeGroup(shapes), _full_plot_sig=None)
                    for name in ('_shapes_signature', '_has_full_plot', 'mark_full_plot', 'show_plotted_shapes'):
                        setattr(obj, name, getattr(FlatCAMObj, name).__get__(obj))
                    obj.clear = lambda update=False, obj=obj: obj.shapes.clear(update=update)
                    def plot(obj=obj):
                        obj.clear()
                        obj.shapes.add(shape=Polygon([(0, 0), (1, 0), (0, 1)]), color='red',
                                       face_color='red', visible=obj.obj_options['plot'])
                        obj.mark_full_plot()
                    obj.plot = plot
                    obj.plot()
                    objects.append(obj)
                first = manager.active
                first.collection.objects = objects
                keys = list(objects[0].shapes._indexes)
                vertices = shapes.data[keys[0]]['mesh_vertices']
                second = manager.add_context('Other')
                self.assertTrue(manager.switch(second))
                app.defaults['global_stats'] = {'switch_project': 1}
                if caching:
                    self.assertIs(shapes.data[keys[0]]['mesh_vertices'], vertices)
                    self.assertFalse(shapes.data[keys[0]]['visible'])
                else:
                    self.assertFalse(shapes.data)
                self.assertTrue(manager.switch(first))
                if caching:
                    self.assertEqual(objects[0].shapes._indexes, keys)
                    self.assertIs(shapes.data[keys[0]]['mesh_vertices'], vertices)
                self.assertTrue(all(shapes.data[k]['visible'] for k in objects[0].shapes._indexes))
                self.assertTrue(all(not shapes.data[k]['visible'] for k in objects[1].shapes._indexes))
                if caching:
                    manager.switch(second)
                    app.defaults['geometry_plot_line'] = '#123456FF'
                    manager.switch(first)
                    self.assertNotEqual(objects[0].shapes._indexes, keys)
                    # A geometry edit/partial plot clears or replaces the old full plot's shapes.
                    manager.switch(second)
                    objects[0].clear()
                    manager.switch(first)
                    self.assertTrue(objects[0].shapes._indexes)
                    manager.switch(second)
                if disable:
                    app.defaults['global_project_caching'] = False
                    third = manager.add_context('Third')
                    manager.switch(third)
                    self.assertFalse(shapes.data)
                self.assertTrue(manager.close(first, force=True))
                self.assertFalse(shapes.data)


if __name__ == '__main__':
    unittest.main()
