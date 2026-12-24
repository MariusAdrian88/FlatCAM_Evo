"""Focused Tools Database regression checks using temporary databases only."""

import importlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PyQt6 import QtCore, QtWidgets
from appDatabase import ToolsDB2
import appDatabase
from appDatabase import initialize_tools_database, load_tools_database
from appCommon.ToolDatabase import read_state
from defaults import AppDefaults


def test_loaded_app_resolves_tool_dimensions_and_nullable_values(monkeypatch):
    from appMain import App
    from camlib import app_option

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    app = App(qapp=qapp, headless=True)
    key = 'geometry_seg_x'
    missing = object()

    class UnreadableFactory(dict):
        def get(self, key, default=None):
            raise AssertionError(f'Unexpected factory lookup: {key}')

    app.options['units'] = 'IN'
    app.defaults[key] = 50.8
    with monkeypatch.context() as patcher:
        patcher.setattr(AppDefaults, 'factory_defaults', UnreadableFactory())
        app.options[key] = 3
        assert app_option(app, key, units='MM') == 3 * 25.4
        for value in (False, '', None, 0):
            app.options[key] = value
            assert appDatabase._database_option(app, key) is value
        del app.options[key]
        assert app.options.get(key, missing) is missing
        assert math.isclose(appDatabase._database_option(app, key), 2)
        assert math.isclose(app.options.get(key), 2)
        app.defaults[key] = None
        assert appDatabase._database_option(app, key) is None

    del app.defaults[key]
    monkeypatch.setattr(AppDefaults, 'factory_defaults', {key: 76.2})
    assert math.isclose(appDatabase._database_option(app, key), 3)
    assert app_option(app, 'unknown_tool_setting', missing) is missing


def record(target=0, diameter=2.4):
    options = AppDefaults().defaults
    data = {key: deepcopy(value) for key, value in options.items()
            if key.startswith('tools_')}
    data.update(tool_target=target, tol_min=0.0, tol_max=0.0)
    return {'name': 'fixture', 'tooldia': diameter, 'data': data}


class Tabs(QtWidgets.QTabWidget):
    def __init__(self):
        super().__init__()
        self.tabBar = super().tabBar()


class DatabaseCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'tools.FlatDB'
        self.path.write_text('{}', encoding='utf-8')
        self.tabs = Tabs()
        self.addCleanup(self.tabs.deleteLater)
        self.app = SimpleNamespace(
            decimals=4, app_units='MM', resource_location=str(ROOT / 'assets/resources'),
            options=AppDefaults().defaults, defaults=MagicMock(), inform=MagicMock(),
            log=MagicMock(), tools_db_changed_flag=False,
            tools_database_path=lambda: str(self.path),
            dec_format=lambda value, decimals: round(value, decimals),
            ui=SimpleNamespace(plot_tab_area=self.tabs))
        self.slot_errors = []
        hook = patch.object(sys, 'excepthook', lambda *error: self.slot_errors.append(error))
        hook.start()
        self.addCleanup(hook.stop)

    def database(self, contents=None):
        if contents is not None:
            self.path.write_text(json.dumps(contents), encoding='utf-8')
        db = ToolsDB2(self.app, callback_on_tool_request=MagicMock())
        self.addCleanup(db.deleteLater)
        self.tabs.addTab(db, 'Tools Database')
        self.app.tools_db_tab = db
        return db

    def actions_handler(self, tabs=None):
        tabs = tabs or self.tabs
        tabs.plot_tab_area = tabs
        tabs.coords_toolbar = MagicMock()
        tabs.delta_coords_toolbar = MagicMock()
        return SimpleNamespace(app=self.app, ui=tabs, log=self.app.log,
                               inform=self.app.inform,
                               on_geometry_tool_add_from_db_executed=MagicMock())


class EditorChecks(DatabaseCase):
    def test_isolation_strategy_and_spacing_can_be_edited_saved_and_reset_for_legacy(self):
        db = self.database({'7': record(3)})
        db.select_tool('7')
        db.ui.iso_strategy_combo.set_value('voronoi')
        db.ui.iso_voronoi_spacing_entry.set_value(0.2)
        db.ui.iso_voronoi_spacing_entry.returnPressed.emit()
        db.ui.iso_voronoi_pads_cb.set_value(True)
        self.assertTrue(db.on_save_tools_db())
        saved = appDatabase.load_tools_database(self.path, self.app.options)
        self.assertEqual('voronoi', saved['7']['data']['tools_iso_strategy'])
        self.assertEqual(0.2, saved['7']['data']['tools_iso_voronoi_spacing'])
        self.assertTrue(saved['7']['data']['tools_iso_voronoi_pads'])
        legacy = record(3)
        legacy['data'].pop('tools_iso_strategy')
        legacy['data'].pop('tools_iso_voronoi_spacing')
        legacy['data'].pop('tools_iso_voronoi_pads')
        db.storage_to_form(legacy)
        self.assertEqual('offset', db.ui.iso_strategy_combo.get_value())
        self.assertEqual(0.05, db.ui.iso_voronoi_spacing_entry.get_value())
        self.assertFalse(db.ui.iso_voronoi_pads_cb.get_value())
        self.assertEqual([], self.slot_errors)

    def test_milling_depth_strategy_fields_visibility_sync_and_save(self):
        db = self.database({'7': record(0)})
        db.select_tool('7')
        self.assertEqual('single', db.ui.mill_depth_strategy_combo.get_value())
        self.assertFalse(db.ui.mill_multidepth_entry.isVisibleTo(db.ui.milling_box))
        self.assertFalse(db.ui.mill_advance_entry.isVisibleTo(db.ui.milling_box))
        self.assertFalse(db.ui.mill_ramp_angle_entry.isVisibleTo(db.ui.milling_box))

        db.ui.mill_depth_strategy_combo.set_value('ramp')
        self.assertEqual('ramp', db.db_tool_dict['7']['data']['tools_mill_depth_strategy'])
        self.assertFalse(db.db_tool_dict['7']['data']['tools_mill_multidepth'])
        self.assertTrue(db.ui.mill_multidepth_entry.isVisibleTo(db.ui.milling_box))
        self.assertTrue(db.ui.mill_ramp_angle_entry.isVisibleTo(db.ui.milling_box))
        self.assertFalse(db.ui.mill_advance_entry.isVisibleTo(db.ui.milling_box))
        db.ui.mill_ramp_angle_entry.set_value(12.5)
        db.ui.mill_ramp_angle_entry.returnPressed.emit()
        db.ui.mill_advance_entry.set_value(0.75)
        db.ui.mill_advance_entry.returnPressed.emit()

        db.ui.mill_depth_strategy_combo.set_value('multi')
        self.assertTrue(db.db_tool_dict['7']['data']['tools_mill_multidepth'])
        db.ui.mill_depth_strategy_combo.set_value('helical')
        self.assertTrue(db.db_tool_dict['7']['data']['tools_mill_multidepth'])
        self.assertTrue(db.ui.mill_advance_entry.isVisibleTo(db.ui.milling_box))
        self.assertTrue(db.ui.mill_multidepth_entry.isVisibleTo(db.ui.milling_box))
        self.assertFalse(db.ui.mill_ramp_angle_entry.isVisibleTo(db.ui.milling_box))

        # toggling the legacy checkbox keeps the Helical strategy and drives the Excellon depth visibility
        db.ui.mill_multidepth_cb.set_value(False)
        self.assertEqual('helical', db.db_tool_dict['7']['data']['tools_mill_depth_strategy'])
        self.assertFalse(db.ui.mill_multidepth_entry.isVisibleTo(db.ui.milling_box))
        db.ui.mill_multidepth_cb.set_value(True)
        self.assertEqual('helical', db.db_tool_dict['7']['data']['tools_mill_depth_strategy'])
        self.assertTrue(db.ui.mill_multidepth_entry.isVisibleTo(db.ui.milling_box))
        db.ui.mill_multidepth_entry.set_value(0.25)
        db.ui.mill_multidepth_entry.returnPressed.emit()

        # a legacy record without a strategy shows it from the Multi-Depth checkbox
        legacy = record(0)
        legacy['data'].pop('tools_mill_depth_strategy')
        legacy['data']['tools_mill_multidepth'] = True
        db.storage_to_form(legacy)
        self.assertEqual('multi', db.ui.mill_depth_strategy_combo.get_value())

        # the Ramp Angle spinner is strictly inside (0, 90) at its own precision
        entry = db.ui.mill_ramp_angle_entry
        self.assertTrue(0 < entry.minimum() < 0.01)
        self.assertTrue(89.99 < entry.maximum() < 90)

        # the same guard for Ramp Entry, then back to Helical for the saved round-trip
        db.ui.mill_depth_strategy_combo.set_value('ramp')
        db.ui.mill_multidepth_cb.set_value(False)
        self.assertEqual('ramp', db.db_tool_dict['7']['data']['tools_mill_depth_strategy'])
        db.ui.mill_multidepth_cb.set_value(True)
        self.assertEqual('ramp', db.db_tool_dict['7']['data']['tools_mill_depth_strategy'])
        self.assertTrue(db.ui.mill_multidepth_entry.isVisibleTo(db.ui.milling_box))
        db.ui.mill_depth_strategy_combo.set_value('helical')
        self.assertTrue(db.on_save_tools_db())
        saved = appDatabase.load_tools_database(self.path, self.app.options)
        self.assertEqual('helical', saved['7']['data']['tools_mill_depth_strategy'])
        self.assertTrue(saved['7']['data']['tools_mill_multidepth'])
        self.assertEqual(0.25, saved['7']['data']['tools_mill_depthperpass'])
        self.assertEqual(0.75, saved['7']['data']['tools_mill_advance'])
        self.assertEqual(12.5, saved['7']['data']['tools_mill_ramp_angle'])
        self.assertEqual([], self.slot_errors)

    def test_cutout_db_bridge_uses_milling_depth_strategy_and_params(self):
        from appPlugins.ToolCutOut.CutOut import CutOut, _complete_db_settings

        cutout = SimpleNamespace(app=self.app, decimals=4, default_data={}, cut_tool_dict={}, update_ui=MagicMock())
        general, dedicated = record(0), record(6)
        general['data'].update(tools_mill_depth_strategy='helical', tools_cutout_depth_strategy='multi')
        dedicated['data'].update(tools_cutout_depth_strategy='multi')
        db = self.database({'7': general, '8': dedicated})
        for key, strategy in (('7', 'helical'), ('8', 'ramp'), ('8', 'single')):
            db.select_tool(key)
            db.ui.mill_depth_strategy_combo.set_value(strategy)
            self.assertTrue(db.on_save_tools_db())
            saved = load_tools_database(self.path, self.app.options)[key]
            self.assertTrue(CutOut.on_cutout_tool_add_from_db_executed(cutout, saved))
            self.assertEqual(strategy, cutout.update_ui.call_args.args[0]['tools_cutout_depth_strategy'])

        legacy = record(6)
        legacy['data'] = {'tool_target': 6, 'tools_cutout_mdepth': True, 'tools_cutout_depthperpass': 0.35}
        self.path.write_text(json.dumps({'9': legacy}), encoding='utf-8')
        saved = load_tools_database(self.path, self.app.options)['9']
        self.assertTrue(CutOut.on_cutout_tool_add_from_db_executed(cutout, saved))
        transferred = cutout.update_ui.call_args.args[0]
        self.assertEqual('multi', transferred['tools_cutout_depth_strategy'])
        self.assertEqual(0.35, transferred['tools_cutout_depthperpass'])

        app = SimpleNamespace(options=deepcopy(AppDefaults().defaults))
        selected = {'tools_mill_depth_strategy': 'ramp', 'tools_mill_advance': 0.7,
                    'tools_mill_ramp_angle': 12.0, 'tools_mill_multidepth': False,
                    'tools_mill_cutz': -2.0, 'tools_mill_depthperpass': 0.4}
        data = dict(selected)
        _complete_db_settings(app, data, selected)
        self.assertEqual('ramp', data['tools_cutout_depth_strategy'])
        self.assertEqual(0.7, data['tools_cutout_advance'])
        self.assertEqual(12.0, data['tools_cutout_ramp_angle'])

        # an explicit CutOut strategy/Advance is kept when the record has no Milling Advance;
        # the Ramp Angle still bridges from Milling
        selected = dict(selected, tools_cutout_depth_strategy='single', tools_cutout_advance=0.2)
        selected.pop('tools_mill_advance')
        data = dict(selected)
        _complete_db_settings(app, data, selected)
        self.assertEqual('single', data['tools_cutout_depth_strategy'])
        self.assertEqual(0.2, data['tools_cutout_advance'])
        self.assertEqual(12.0, data['tools_cutout_ramp_angle'])

    def test_clearing_direction_is_saved_loaded_and_defaults_to_none_for_old_records(self):
        for target, key, radio in ((5, 'tools_ncc_clear_milling', 'ncc_clear_dir_radio'),
                                   (4, 'tools_paint_clear_milling', 'paint_clear_dir_radio')):
            with self.subTest(parameter=key):
                db = self.database({'7': record(target)})
                db.select_tool('7')
                self.assertEqual('none', getattr(db.ui, radio).get_value())
                getattr(db.ui, radio).set_value('conv')
                getattr(db.ui, radio).activated_custom.emit('conv')
                self.assertTrue(db.on_save_tools_db())
                self.assertEqual('conv', appDatabase.load_tools_database(self.path, self.app.options)['7']['data'][key])
                old = record(target)
                old['data'].pop(key)
                self.path.write_text(json.dumps({'7': old}), encoding='utf-8')
                self.assertEqual('none', appDatabase.load_tools_database(self.path, self.app.options)['7']['data'][key])

    def test_legacy_crosshatch_angle_does_not_inherit_the_previous_record_and_is_saved_when_edited(self):
        for target, key, entry in ((5, 'tools_ncc_crosshatch_angle', 'ncc_crosshatch_angle_entry'),
                                   (4, 'tools_paint_crosshatch_angle', 'paint_crosshatch_angle_entry')):
            with self.subTest(parameter=key):
                db = self.database({'7': record(target)})
                legacy = record(target)
                legacy['data'].pop(key)
                getattr(db.ui, entry).set_value(75.0)
                db.storage_to_form(legacy)
                self.assertEqual(0.0, getattr(db.ui, entry).get_value())
                # an old DB tool without the key: editing the angle writes it
                db.db_tool_dict['7']['data'].pop(key, None)
                db.select_tool('7')
                getattr(db.ui, entry).set_value(135.0)
                getattr(db.ui, entry).returnPressed.emit()
                self.assertEqual(135.0, db.db_tool_dict['7']['data'][key])

    def test_typed_cutting_parameters_with_units_are_saved_without_changing_values(self):
        from PyQt6.QtTest import QTest
        db = self.database({'7': record()})
        db.resize(1100, 800)
        db.show()
        cases = (
            (1, 'tools_mill_cutz', '-0.6', -0.6),
            (1, 'tools_mill_travelz', '3.2', 3.2),
            (1, 'tools_mill_feedrate', '150', 150.0),
            (1, 'tools_mill_spindlespeed', '12000', 12000.0),
            (2, 'tools_drill_spindlespeed', '14000', 14000),
            (4, 'tools_paint_overlap', '32.5', 32.5),
            (4, 'tools_paint_crosshatch_angle', '135', 135.0),
            (5, 'tools_ncc_crosshatch_angle', '45', 45.0))
        # the angle spinners accept input for the Crosshatch method only
        db.ui.paint_method_combo.set_value(5)
        db.ui.ncc_method_combo.set_value(4)
        for target, key, text, expected in cases:
            with self.subTest(parameter=key):
                db.ui.properties_combo.setCurrentIndex(db.ui.properties_combo.findData(target))
                self.qapp.processEvents()
                widget = db.form_fields[key]
                widget.setFocus()
                widget.selectAll()
                QTest.keyClicks(widget, text)
                # the spinners commit the typed text on Enter or focus out; the test window never gets the focus
                QTest.keyClick(widget, QtCore.Qt.Key.Key_Return)
                self.assertEqual(expected, db.db_tool_dict['7']['data'][key])
        for target, key, expected in ((1, 'tools_mill_feedrate', 150.0),
                                      (2, 'tools_drill_spindlespeed', 14000)):
            with self.subTest(invalid_parameter=key):
                db.ui.properties_combo.setCurrentIndex(db.ui.properties_combo.findData(target))
                widget = db.form_fields[key]
                widget.setFocus()
                widget.selectAll()
                QTest.keyClicks(widget, 'invalid')
                QTest.keyClick(widget, QtCore.Qt.Key.Key_Tab)
                self.assertEqual(expected, db.db_tool_dict['7']['data'][key])
        self.assertTrue(db.on_save_tools_db())
        saved = appDatabase.load_tools_database(self.path, self.app.options)
        for target, key, text, expected in cases:
            self.assertEqual(expected, saved['7']['data'][key])
        self.assertEqual([], self.slot_errors)

    def test_manual_import_recovers_8994_cutting_parameters(self):
        from appDatabase import initialize_tools_database, load_tools_database

        legacy = self.path
        old_tool = {'name': 'V-bit', 'tooldia': 0.8, 'offset': 'Custom', 'offset_value': -0.12,
                    'type': 'Iso', 'tool_type': 'V', 'data': {
                        'tool_target': 3, 'cutz': -0.18, 'feedrate': 123, 'vtipdia': 0.1,
                        'vtipangle': 60, 'multidepth': True, 'depthperpass': 0.06, 'f_plunge': 1.0,
                        'ppname_g': 'grbl_11', 'tools_iso_passes': 4, 'vendor_note': 'keep'}}
        mixed = deepcopy(old_tool)
        mixed['data'].update(tools_mill_feedrate=245, tools_mill_offset_type=0, tools_mill_offset_value=0.0,
                             tools_mill_job_type=1, tools_mill_tool_shape=2, job='Isolation')
        source = json.dumps({'7': old_tool, '8': mixed}).encode('utf-8')
        legacy.write_bytes(source)
        self.path = legacy.with_suffix('.sqlite3')
        initialize_tools_database(self.path, [], self.app.options)
        db = self.database()
        with patch.object(QtWidgets.QFileDialog, 'getOpenFileName', return_value=(str(legacy), '')):
            self.assertTrue(db.on_import_tools_db_file())
        self.assertTrue(db.on_save_tools_db())

        tools = load_tools_database(self.path, self.app.options, target=3, units='MM')
        expected = {'tools_mill_cutz': -0.18, 'tools_mill_feedrate': 123, 'tools_mill_vtipdia': 0.1,
                    'tools_mill_vtipangle': 60, 'tools_mill_multidepth': True, 'tools_mill_depthperpass': 0.06,
                    'tools_mill_f_plunge': True, 'tools_mill_ppname_g': 'GRBL_11', 'tools_mill_tool_shape': 5,
                    'tools_mill_job_type': 2, 'tools_mill_offset_type': 3, 'tools_mill_offset_value': -0.12,
                    'tools_iso_passes': 4, 'vendor_note': 'keep'}
        self.assertEqual(expected, {key: tools['7']['data'][key] for key in expected})
        expected.update(tools_mill_feedrate=245, tools_mill_offset_type=0, tools_mill_offset_value=0.0,
                        tools_mill_job_type=1, tools_mill_tool_shape=2)
        self.assertEqual(expected, {key: tools['8']['data'][key] for key in expected})
        self.assertEqual(source, legacy.read_bytes())

    def test_sqlite_migration_preserves_legacy_and_unknown_fields(self):
        import appDatabase
        source = {'7': record(4), '42': record(2)}
        source['7']['vendor_note'] = {'keep': True}
        self.path.write_text(json.dumps(source), encoding='utf-8')
        original = self.path.read_bytes()
        destination = self.path.with_suffix('.sqlite3')
        appDatabase.initialize_tools_database(destination, self.path, self.app.options)
        self.assertEqual(original, self.path.read_bytes())
        self.assertEqual(b'SQLite format 3\x00', destination.read_bytes()[:16])
        loaded = appDatabase.load_tools_database(destination, self.app.options, units='MM')
        self.assertEqual(source, loaded)
        # Reopening must never re-import the legacy file over subsequent edits.
        loaded['7']['name'] = 'saved'
        appDatabase.write_tools_database(destination, loaded, units='MM')
        appDatabase.initialize_tools_database(destination, self.path, self.app.options)
        self.assertEqual('saved', appDatabase.load_tools_database(destination, self.app.options)['7']['name'])
        self.path = destination
        db = self.database()
        db.select_tool('7')
        db.ui.name_entry.set_value('edited in library')
        self.assertTrue(db.on_save_tools_db())
        saved = appDatabase.load_tools_database(destination, self.app.options)
        self.assertEqual(source['42'], saved['42'])
        self.assertEqual('edited in library', saved['7']['name'])

    def test_sqlite_rolls_back_failed_save_and_rejects_stale_editor(self):
        import sqlite3
        destination = self.path.with_suffix('.sqlite3')
        source = {'7': record(4)}
        appDatabase.write_tools_database(destination, source, units='MM')
        with closing(sqlite3.connect(destination)) as connection, connection:
            connection.execute('PRAGMA user_version = 1')  # Same tables in the previous library format.
            connection.execute("CREATE TRIGGER reject_update BEFORE UPDATE ON tools "
                               "BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
        changed = deepcopy(source)
        changed['7']['name'] = 'changed'
        with self.assertRaises(OSError):
            appDatabase.write_tools_database(destination, changed, units='MM')
        self.assertEqual(source, appDatabase.load_tools_database(destination, self.app.options))
        with closing(sqlite3.connect(destination)) as connection, connection:
            self.assertEqual(1, connection.execute('PRAGMA user_version').fetchone()[0])
            connection.execute('DROP TRIGGER reject_update')
        appDatabase.write_tools_database(destination, changed, units='MM', expected_revision=1)
        with closing(sqlite3.connect(destination)) as connection:
            self.assertEqual(2, connection.execute('PRAGMA user_version').fetchone()[0])
        with self.assertRaises(ValueError):
            appDatabase.write_tools_database(destination, source, units='MM', expected_revision=1)
        self.assertEqual('changed', appDatabase.load_tools_database(destination, self.app.options)['7']['name'])

        self.path = destination
        db = self.database()
        changed['7']['name'] = 'external edit'
        appDatabase.write_tools_database(destination, changed, units='MM')
        db.ui.name_entry.set_value('local edit')
        self.assertFalse(db.on_save_tools_db())
        self.assertTrue(self.app.tools_db_changed_flag)
        self.assertEqual('external edit', appDatabase.load_tools_database(destination, self.app.options)['7']['name'])

    def test_failed_first_write_leaves_no_file_and_migration_retries(self):
        from appCommon.ToolDatabase import read_state, write_database
        destination = self.path.with_suffix('.sqlite3')
        with self.assertRaises(OSError):
            write_database(destination, {'7': {'name': 'x', 'tooldia': -1.0, 'data': {'tool_target': 1}}},
                           units='MM')
        self.assertFalse(destination.exists())
        from defaults import AppOptions
        for preference, units, opposite in (('MM', 'MM', 'IN'), ('IN', 'IN', 'MM'),
                                             ('INCH', 'IN', 'MM'), (None, 'MM', 'IN'), ('invalid', 'MM', 'IN')):
            with self.subTest(first_library_preference=preference):
                first = destination.with_name(f'first-{preference}.sqlite3')
                defaults = dict(self.app.options, global_default_units=preference)
                appDatabase.initialize_tools_database(first, [], defaults)
                initial_state = read_state(first)
                self.assertEqual(units, initial_state[1])
                self.assertEqual({}, appDatabase.load_tools_database(first, defaults, units=units))

                saved = first.with_suffix('.FlatConfig')
                saved.write_text(json.dumps({'global_default_units': preference}), encoding='utf-8')
                app_defaults = AppDefaults()
                self.assertTrue(app_defaults.load(str(saved), inform=None))
                options = AppOptions(version=app_defaults.version, baseline=app_defaults, defaults=app_defaults)
                options.reset_from_defaults(app_defaults['global_default_units'])
                self.assertEqual(initial_state[1], options['units'])

                defaults['global_default_units'] = opposite
                legacy = first.with_suffix('.FlatDB')
                legacy.write_text('invalid JSON', encoding='utf-8')
                appDatabase.initialize_tools_database(first, [legacy], defaults)
                self.assertEqual(initial_state, read_state(first))

                source = {'7': record(4)}
                legacy.write_text(json.dumps({'format': 'flatcam-tools', 'version': 1, 'units': units,
                                              'tools': source}), encoding='utf-8')
                appDatabase.initialize_tools_database(first, [legacy], defaults)
                self.assertEqual(source, appDatabase.load_tools_database(first, defaults, units=units))

        # An empty file from an older failed start must not block the migration.
        destination.write_bytes(b'')
        self.path.write_text(json.dumps({'7': record(4)}), encoding='utf-8')
        appDatabase.initialize_tools_database(destination, self.path, self.app.options)
        self.assertEqual(['7'], list(appDatabase.load_tools_database(destination, self.app.options)))

    def test_editor_skips_bad_record_and_saves_the_rest(self):
        import sqlite3
        destination = self.path.with_suffix('.sqlite3')
        appDatabase.write_tools_database(destination, {'7': record(4), '8': record(2)}, units='MM')
        bad = record(2)
        bad['tooldia'] = 'wide'
        with closing(sqlite3.connect(destination)) as connection, connection:
            connection.execute('UPDATE tools SET record=? WHERE id=8', (json.dumps(bad),))
        self.path = destination
        db = self.database()
        db.select_tool('8')
        self.assertTrue(db.ui.status_label.text())
        self.assertFalse(db.ui.param_area.widget().isEnabled())
        self.assertTrue(db.ui.save_db_btn.isEnabled())
        db.select_tool('7')
        db.ui.name_entry.set_value('kept edit')
        self.assertTrue(db.on_save_tools_db())
        self.assertEqual('kept edit', appDatabase.load_tools_database(destination, self.app.options)['7']['name'])
        with closing(sqlite3.connect(destination)) as connection:
            stored = connection.execute('SELECT record FROM tools WHERE id=8').fetchone()[0]
        self.assertEqual(bad, json.loads(stored))

    def test_lookup_exact_precedes_tolerance_and_supports_general_tools(self):
        source = {'7': record(4), '8': record(4, 2.5), '9': record(2)}
        source['8']['data'].update(tol_min=2.0, tol_max=3.0)
        self.path.write_text(json.dumps(source), encoding='utf-8')
        for path in (self.path, self.path.with_suffix('.sqlite3')):
            with self.subTest(path=path.suffix):
                if path.suffix == '.sqlite3':
                    appDatabase.write_tools_database(path, source, units='MM')
                found = appDatabase.load_tools_database(path, self.app.options, target=4, diameter=2.4)
                self.assertEqual(['7'], list(found))
                found = appDatabase.load_tools_database(path, self.app.options, target=4, diameter=2.6)
                self.assertEqual(['8'], list(found))
        source = {'7': record(0), '8': record(2)}
        self.path.write_text(json.dumps(source), encoding='utf-8')
        self.assertEqual(['7'], list(appDatabase.load_tools_database(
            self.path, self.app.options, target=4, diameter=2.4)))

    def test_mm_library_in_inch_project_converts_on_read(self):
        destination = self.path.with_suffix('.sqlite3')
        source = {'7': record(4, 0.1)}
        source['7']['data'].update(tol_min=0.05, tol_max=0.2, tools_mill_cutz=-1.5, tools_mill_vtipangle=30.0)
        appDatabase.write_tools_database(destination, source, units='MM')
        before = destination.read_bytes()
        tool = appDatabase.load_tools_database(destination, self.app.options, units='IN')['7']
        self.assertAlmostEqual(0.1 / 25.4, tool['tooldia'], delta=0.1 / 25.4 * 1e-12)
        self.assertAlmostEqual(-1.5 / 25.4, tool['data']['tools_mill_cutz'], delta=1.5 / 25.4 * 1e-12)
        self.assertAlmostEqual(0.05 / 25.4, tool['data']['tol_min'], delta=1e-15)
        self.assertAlmostEqual(0.2 / 25.4, tool['data']['tol_max'], delta=1e-15)
        self.assertEqual(30.0, tool['data']['tools_mill_vtipangle'])
        self.assertEqual(source['7']['data']['tools_ncc_overlap'], tool['data']['tools_ncc_overlap'])
        self.assertEqual(before, destination.read_bytes())

        self.check_legacy_length_aliases()
        self.check_invalid_segments()

    def test_sparse_inch_migration_fills_defaults_in_library_units_without_scaling(self):
        from appCommon.units_registry import convert_options
        destination = self.path.with_suffix('.sqlite3')
        legacy = self.path.with_name('sparse-inch.FlatDB')
        legacy.write_text(json.dumps({'7': {'name': 'End mill', 'tooldia': 0.125,
                                            'data': {'tool_target': 1, 'tools_mill_feedrate': 40.0}}}),
                          encoding='utf-8')
        defaults = dict(AppDefaults().defaults, global_default_units='IN')
        initialize_tools_database(destination, [legacy], defaults)
        tool = load_tools_database(destination, defaults, units='IN')['7']
        self.assertAlmostEqual(convert_options(defaults, 'MM', 'IN')['tools_mill_cutz'],
                               tool['data']['tools_mill_cutz'], delta=1e-12)
        self.assertAlmostEqual(40.0, tool['data']['tools_mill_feedrate'], delta=1e-12)
        self.assertAlmostEqual(0.125, tool['tooldia'], delta=1e-12)

    def _check_text_library_export_units_and_bare_import(self):
        source = {'7': record(1, 25.4)}
        for suffix in ('.FlatDB', '.TXT', '.json'):
            with self.subTest(suffix=suffix):
                path = self.path.with_suffix(suffix)
                path.write_text(json.dumps(source), encoding='utf-8')
                self.assertIsNone(appDatabase.tools_database_units(path))
                self.assertEqual(25.4, load_tools_database(path, self.app.options, units='IN')['7']['tooldia'])
                appDatabase.write_tools_database(path, source, units='MM')
                self.assertEqual('MM', appDatabase.tools_database_units(path))
                self.assertEqual(2, json.loads(path.read_text())['version'])
                self.assertAlmostEqual(1, load_tools_database(path, self.app.options, units='IN')['7']['tooldia'])

    def check_legacy_length_aliases(self):
        tool = record(1)
        tool['data'].update(cutz=-1, tools_mill_cutz=-2.54, z_pdepth=-1, tools_mill_z_p_depth=-5.08)
        tool.update(offset_value=1)
        tool['data']['tools_mill_offset_value'] = 7.62
        for suffix in ('.json', '.sqlite3'):
            with self.subTest(suffix=suffix):
                path = self.path.with_suffix(suffix)
                appDatabase.write_tools_database(path, {'7': tool}, units='MM')
                native = load_tools_database(path, self.app.options, units='MM')['7']
                self.assertEqual(-1, native['data']['cutz'])
                self.assertEqual(-1, native['data']['z_pdepth'])
                self.assertEqual(1, native['offset_value'])
                loaded = load_tools_database(path, self.app.options, units='IN')['7']
                self.assertAlmostEqual(-0.1, loaded['data']['cutz'])
                self.assertAlmostEqual(-0.2, loaded['data']['z_pdepth'])
                self.assertAlmostEqual(0.3, loaded['offset_value'])

    def check_invalid_segments(self):
        source = {'7': record(1), '8': record(1), '9': record(1)}
        source['7']['data'].update(seg_x='12.7', seg_y='25.4')
        source['8']['data']['seg_y'] = 'abc'
        source['10'] = record(1)
        source['10']['data']['seg_x'] = 10 ** 400
        source['11'] = record(1)
        source['11']['data'].update(seg_x='nan', seg_y='inf')
        for suffix in ('.json', '.sqlite3'):
            with self.subTest(suffix=suffix):
                path = self.path.with_suffix(suffix)
                appDatabase.write_tools_database(path, source, units='MM')
                skipped = {}
                warnings = []
                loaded = load_tools_database(path, self.app.options, units='IN', skipped=skipped,
                                             warnings=warnings)
                # an invalid segment length keeps the record and means no segmentation
                self.assertEqual({'7', '8', '9', '10', '11'}, set(loaded))
                self.assertFalse(skipped)
                self.assertEqual(0, loaded['8']['data']['seg_y'])
                self.assertEqual(0, loaded['10']['data']['seg_x'])
                self.assertEqual((0, 0), (loaded['11']['data']['seg_x'], loaded['11']['data']['seg_y']))
                self.assertEqual(4, len(warnings))
                self.assertTrue(any('seg_y' in text and 'abc' in text for text in warnings))
                self.assertAlmostEqual(0.5, loaded['7']['data']['seg_x'])
                self.assertAlmostEqual(1, loaded['7']['data']['seg_y'])

    def test_library_segments_convert_on_read_and_new_tool_seeds_library_units(self):
        destination = self.path.with_suffix('.sqlite3')
        source = {'7': record(1, 0.1)}
        source['7']['data'].update(seg_x=0.5, seg_y=0.25)
        appDatabase.write_tools_database(destination, source, units='MM')
        tool = appDatabase.load_tools_database(destination, self.app.options, units='IN')['7']
        self.assertAlmostEqual(0.5 / 25.4, tool['data']['seg_x'], delta=1e-12)
        self.assertAlmostEqual(0.25 / 25.4, tool['data']['seg_y'], delta=1e-12)

        self.path = destination
        self.app.app_units = 'IN'
        self.app.options = dict(self.app.options, units='IN', geometry_seg_x=0.5)
        self.app.options.pop('geometry_seg_y', None)
        self.app.defaults.get = {'geometry_seg_y': 6.35}.get
        db = self.database()
        db.on_tool_add()
        added = db.db_tool_dict[str(db.current_toolid)]['data']
        self.assertAlmostEqual(12.7, added['seg_x'], delta=1e-12)
        self.assertAlmostEqual(6.35, added['seg_y'], delta=1e-12)

    def test_atc_tool_number_survives_save_reload_and_unit_conversion(self):
        destination = self.path.with_suffix('.sqlite3')
        source = {'7': record(2, 0.8)}
        source['7']['data']['atc_tool_number'] = 12
        appDatabase.write_tools_database(destination, source, units='MM')
        for units in ('MM', 'IN'):
            with self.subTest(units=units):
                tool = appDatabase.load_tools_database(destination, self.app.options, units=units)['7']
                self.assertEqual(12, tool['data']['atc_tool_number'])
                self.assertIs(int, type(tool['data']['atc_tool_number']))
        # a copy is another cutter: automatic (0) in the storage and in the shown form; the original keeps its number
        db = self.database(source)
        db.select_tool('7')
        db.on_tool_copy()
        self.assertEqual((0, 0, 12), (db.ui.atc_tool_entry.get_value(),
                                      db.db_tool_dict[str(db.current_toolid)]['data']['atc_tool_number'],
                                      db.db_tool_dict['7']['data']['atc_tool_number']))

    def test_reopened_library_lists_the_atc_numbers_before_a_tool_is_selected(self):
        source = {str(key): record(2, 0.8) for key in range(1, 6)}
        for key, value in (('2', 12), ('3', '7'), ('5', 4)):
            source[key]['data']['atc_tool_number'] = value
        self.path = self.path.with_suffix('.sqlite3')
        appDatabase.write_database(self.path, source, units='MM')
        # an unreadable record must not stop the load of the other tools
        connection = sqlite3.connect(self.path)
        connection.execute("UPDATE tools SET record = '{bad' WHERE id = 4")
        connection.commit()
        connection.close()
        self.app.options = dict(self.app.options, cncjob_atc=True)
        db = self.database()
        shown = {}
        for row in range(db.proxy.rowCount()):
            index = db.proxy.index(row, 1)
            option = QtWidgets.QStyleOptionViewItem()
            db.ui.tree_widget.itemDelegateForColumn(1).initStyleOption(option, index)
            shown[str(index.siblingAtColumn(0).data())] = option.text.rsplit('[', 1)[1]
        self.assertEqual({'1': 'Auto]', '2': 'ATC 12]', '3': 'Auto]', '4': 'Auto]', '5': 'ATC 4]'}, shown)

    def test_old_record_without_atc_tool_number_shows_automatic_and_keeps_an_edit(self):
        numbered, old = record(2, 0.8), record(2, 1.0)
        numbered['data']['atc_tool_number'] = 12
        db = self.database({'7': numbered, '8': old})
        db.select_tool('7')
        db.select_tool('8')
        # the old record shows automatic (0), not the number of the tool shown before it
        self.assertEqual(0, db.ui.atc_tool_entry.get_value())
        db.ui.atc_tool_entry.set_value(5)
        self.assertTrue(db.on_save_tools_db())
        saved = appDatabase.load_tools_database(self.path, self.app.options)
        self.assertEqual((12, 5), (saved['7']['data']['atc_tool_number'], saved['8']['data']['atc_tool_number']))
        self.assertEqual([], self.slot_errors)

    def test_cutter_edit_keeps_the_atc_number_and_warns_once(self):
        numbered, automatic = record(1, 0.8), record(1, 1.0)
        numbered['data']['atc_tool_number'] = 12
        db = self.database({'7': numbered, '8': automatic})
        self.app.options = dict(self.app.options, cncjob_atc=True)
        for tool_id, number, warnings in (('7', 12, 1), ('8', 0, 0)):
            with self.subTest(tool=tool_id):
                db.select_tool(tool_id)
                self.app.inform.reset_mock()
                db.ui.dia_entry.set_value(1.2)
                self.assertEqual(1.2, db.db_tool_dict[tool_id]['tooldia'])
                self.assertEqual(number, db.db_tool_dict[tool_id]['data'].get('atc_tool_number', 0))
                warned = [call.args[0] for call in self.app.inform.emit.call_args_list
                          if 'ATC Tool number' in call.args[0]]
                self.assertEqual(warnings, len(warned))
                if warned:
                    self.assertIn('T12', warned[0])
        db.select_tool('7')
        db.ui.atc_tool_entry.set_value(3)
        db.ui.name_entry.set_value('Renamed cutter')
        self.assertEqual('Renamed cutter', db.db_tool_dict['7']['name'])
        self.assertTrue(db.on_save_tools_db())
        saved = appDatabase.load_tools_database(self.path, self.app.options)
        self.assertEqual(('Renamed cutter', 3), (saved['7']['name'], saved['7']['data']['atc_tool_number']))
        self.assertEqual([], self.slot_errors)

    def test_invalid_atc_tool_number_becomes_automatic_and_keeps_the_tool(self):
        for value in ('5', -1, 10000, True, 2.5):
            with self.subTest(value=value):
                source = {'7': record(2, 0.8)}
                source['7']['data']['atc_tool_number'] = value
                skipped, warnings = {}, []
                tools = appDatabase.normalize_tools_database(
                    source, self.app.options, skipped=skipped, warnings=warnings)
                self.assertEqual({}, skipped)
                self.assertEqual(0, tools['7']['data']['atc_tool_number'])
                self.assertEqual(1, len(warnings))

    def test_unsupported_explicit_library_units_are_rejected_not_treated_as_unlabelled(self):
        tool = dict(record(1, .8), units='MM')
        tool['data']['tools_mill_cutz'] = -.1
        self.path.write_text(json.dumps({'1': tool}))
        converted = load_tools_database(self.path, self.app.options, units='IN')['1']
        self.assertAlmostEqual(.8 / 25.4, converted['tooldia'])
        self.assertAlmostEqual(-.1 / 25.4, converted['data']['tools_mill_cutz'])
        self.assertEqual('IN', converted['units'])
        for other in (record(), dict(tool, units='IN'), dict(tool, units='mils'), dict(tool, units='')):
            self.path.write_text(json.dumps({'1': tool, '2': other}))
            with self.assertRaises(ValueError):
                load_tools_database(self.path, self.app.options, units='MM')
        self.path.write_text(json.dumps(dict(format='flatcam-tools', version=1, units='IN', tools={'1': tool})))
        with self.assertRaises(ValueError):
            load_tools_database(self.path, self.app.options, units='MM')

        import sqlite3
        destination = self.path.with_suffix('.sqlite3')
        appDatabase.write_tools_database(destination, {'7': record(4)}, units='MM')
        with closing(sqlite3.connect(destination)) as connection, connection:
            connection.execute("UPDATE metadata SET value='MILS' WHERE key='units'")
        with self.assertRaises(ValueError):
            appDatabase.load_tools_database(destination, self.app.options, units='MM')
        with self.assertRaises(ValueError):
            appDatabase.tools_database_units(destination)

        legacy = self.path.with_name('legacy-units.FlatDB')
        legacy.write_text(json.dumps({'format': 'flatcam-tools', 'version': 1, 'units': 'MILS',
                                      'tools': {'7': record(4)}}), encoding='utf-8')
        with self.assertRaises(ValueError):
            appDatabase.load_tools_database(legacy, self.app.options, units='MM')
        with self.assertRaises(ValueError):
            appDatabase.tools_database_units(legacy)

        unlabelled = self.path.with_name('legacy-unlabelled.FlatDB')
        unlabelled.write_text(json.dumps({'7': record(4)}), encoding='utf-8')
        self.assertIsNone(appDatabase.tools_database_units(unlabelled))
        self.assertIn('7', appDatabase.load_tools_database(unlabelled, self.app.options, units='MM'))

    def test_editor_keeps_library_units_in_inch_project(self):
        destination = self.path.with_suffix('.sqlite3')
        source = {'7': record(4, 0.1)}
        appDatabase.write_tools_database(destination, source, units='MM')
        self.path = destination
        self.app.app_units = 'IN'
        db = self.database()
        self.assertEqual('MM', db.library_units)
        self.assertTrue(db.on_save_tools_db())
        self.assertEqual('MM', read_state(destination)[1])
        self.assertEqual(source, appDatabase.load_tools_database(destination, self.app.options))
        db.select_tool('7')
        db.ui.dia_entry.set_value(0.25)
        self.assertTrue(db.on_save_tools_db())
        self.assertEqual('MM', read_state(destination)[1])
        self.assertEqual(0.25, appDatabase.load_tools_database(destination, self.app.options)['7']['tooldia'])

    def test_import_inch_file_into_mm_library_converts_once(self):
        db = self.database({'7': record(4)})
        imported = self.path.with_name('inch.json')
        source = {'8': record(4, 0.1)}
        source['8']['data'].update(tol_min=0.01, tol_max=0.02)
        appDatabase.write_tools_database(imported, source, units='IN')
        with patch('appDatabase.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(imported), '')):
            self.assertTrue(db.on_import_tools_db_file())
        tool = db.db_tool_dict['8']
        self.assertAlmostEqual(2.54, tool['tooldia'], delta=1e-12)
        self.assertAlmostEqual(0.254, tool['data']['tol_min'], delta=1e-12)
        self.assertEqual('MM', db.library_units)

    def test_normalization_preserves_input_and_repairs_aliases(self):
        normalize = getattr(appDatabase, 'normalize_tools_database', None)
        self.assertTrue(callable(normalize))
        if not callable(normalize):
            return

        source = {'7': record(4)}
        source['7']['data']['tool_target'] = 'Paint'
        # Model a legacy record with aliases instead of the corresponding modern fields.
        del source['7']['data']['tools_mill_job_type']
        del source['7']['data']['tools_mill_offset_value']
        source['7']['data']['job'] = 'Finishing'
        source['7']['tools_mill_offset_value'] = 0.75
        source['7']['data']['tools_cutout_gap_type'] = 'mb'
        source['7']['vendor_note'] = {'keep': True}
        before = deepcopy(source)

        result = normalize(source, self.app.options)

        self.assertEqual(before, source)
        self.assertEqual(4, result['7']['data']['tool_target'])
        self.assertEqual(1, result['7']['data']['tools_mill_job_type'])
        self.assertEqual(0.75, result['7']['data']['tools_mill_offset_value'])
        self.assertEqual(2, result['7']['data']['tools_cutout_gap_type'])
        self.assertEqual({'keep': True}, result['7']['vendor_note'])

    def preferences_after_apply(self):
        # an Apply evaluates these fields: '0.1' -> 0.1, '0.0, 0.0' -> (0.0, 0.0), 'no' -> 0, None -> (10.0, 10.0)
        applied = dict(self.app.options)
        applied.update(tools_iso_tooldia=0.1, tools_mill_toolchangexy=(0.0, 0.0), tools_drill_toolchangexy=(0.0, 0.0),
                       tools_drill_tool_order=0, tools_mill_endxy=(10.0, 10.0), tools_mill_startz=5.0)
        return applied

    def test_records_load_after_a_preferences_apply_changes_the_option_types(self):
        applied = self.preferences_after_apply()
        records = {'1': record(1), '2': record(2), '3': record(3)}  # saved before the Apply
        for tool_id in ('4', '5', '6'):  # saved after the Apply (the tuples are lists in the file)
            records[tool_id] = record(int(tool_id) - 3)
            records[tool_id]['data'].update((key, applied[key]) for key in applied
                                            if applied[key] != self.app.options[key])
        records['7'] = record(2)
        records['7']['data']['tools_drill_tool_order'] = 'sideways'
        destination = self.path.with_suffix('.sqlite3')
        appDatabase.write_tools_database(destination, records, units='MM')

        for options in (applied, self.app.options):
            with self.subTest(applied=options is applied):
                skipped = {}
                loaded = appDatabase.load_tools_database(destination, options, skipped=skipped)
                self.assertEqual(['1', '2', '3', '4', '5', '6'], sorted(loaded))
                self.assertEqual(['7'], list(skipped))
                self.assertEqual('0.1', loaded['3']['data']['tools_iso_tooldia'])
                self.assertEqual([10.0, 10.0], loaded['6']['data']['tools_mill_endxy'])

    def test_load_accepts_utf8_bom_and_rejects_import_transactionally(self):
        valid = {'7': record(4)}
        self.path.write_bytes(b'\xef\xbb\xbf' + json.dumps(valid).encode('utf-8'))
        loaded = appDatabase.load_tools_database(self.path, self.app.options)
        self.assertEqual(4, loaded['7']['data']['tool_target'])

        db = self.database({'1': record()})
        before_state = deepcopy(db.db_tool_dict)
        before_bytes = self.path.read_bytes()
        self.app.tools_db_changed_flag = True
        invalid_path = self.path.parent / 'invalid.FlatDB'
        invalid_path.write_text('[]', encoding='utf-8')
        with patch('appDatabase.QtWidgets.QFileDialog.getOpenFileName',
                   return_value=(str(invalid_path), '')):
            self.assertFalse(db.on_import_tools_db_file())
        self.assertEqual(before_state, db.db_tool_dict)
        self.assertTrue(self.app.tools_db_changed_flag)
        self.assertEqual(before_bytes, self.path.read_bytes())

        incoming = record(2)
        incoming['name'] = 'Imported drill'
        bad = record(2)
        bad['tooldia'] = 0
        invalid_path.write_text(json.dumps({'1': incoming, '5': bad}), encoding='utf-8')
        for _attempt in range(2):
            # A second import of the same file adds no duplicates.
            with patch('appDatabase.QtWidgets.QFileDialog.getOpenFileName',
                       return_value=(str(invalid_path), '')):
                self.assertTrue(db.on_import_tools_db_file())
            self.assertEqual({'1', '2'}, set(db.db_tool_dict))
        self.assertEqual('Imported drill', db.db_tool_dict['2']['name'])
        self.assertEqual(before_bytes, self.path.read_bytes())
        before_state = deepcopy(db.db_tool_dict)
        with patch('appDatabase.QtWidgets.QFileDialog.getOpenFileName',
                   return_value=(str(invalid_path), '')), patch.object(db, 'confirm_close', return_value=False):
            self.assertFalse(db.on_import_tools_db_file(replace=True))
        self.assertEqual(before_state, db.db_tool_dict)

    def test_v_tool_diameter_calculation_uses_numeric_shape_id(self):
        db = self.database()
        db.ui.mill_shape_combo.set_value(5)
        db.ui.mill_vdia_entry.set_value(0.2)
        db.ui.mill_vangle_entry.set_value(60)
        for cut_z in (-0.1, 0.1):
            with self.subTest(cut_z=cut_z):
                db.ui.mill_cutz_entry.set_value(cut_z)
                db.on_calculate_tooldia()
                self.assertAlmostEqual(0.3155, db.ui.dia_entry.get_value(), places=4)

        db.ui.mill_shape_combo.set_value(0)
        diameter = db.ui.dia_entry.get_value()
        db.ui.mill_cutz_entry.set_value(-4.0)
        db.on_calculate_tooldia()
        self.assertEqual(diameter, db.ui.dia_entry.get_value())

    def test_json_export_preserves_units_and_failed_export_preserves_file(self):
        self._check_text_library_export_units_and_bare_import()
        path = self.path.with_suffix('.json')
        source = {'7': record(4)}
        appDatabase.write_tools_database(path, source, units='MM')
        self.assertEqual(source, appDatabase.load_tools_database(path, self.app.options, units='MM'))
        before = path.read_bytes()
        source['7']['vendor_note'] = float('nan')
        with self.assertRaises(ValueError):
            appDatabase.write_tools_database(path, source, units='MM')
        self.assertEqual(before, path.read_bytes())
        db = self.database({'7': record(4)})
        self.app.app_units = 'IN'
        self.app.get_last_save_folder = lambda: str(self.path.parent)
        with patch('appDatabase.FCFileSaveDialog.get_saved_filename', return_value=(str(path), '')):
            self.assertTrue(db.on_export_tools_db_file())
        self.assertEqual({'7': record(4)}, appDatabase.load_tools_database(path, self.app.options, units='MM'))

class ConsumerChecks(DatabaseCase):
    def test_numeric_targets_automatic_lookup(self):
        cases = [
            ('appPlugins.ToolPaint.Paint', 'ToolPaint', 4, 'paint_tools', 'tools_paint_overlap'),
            ('appPlugins.ToolNCC.Ncc', 'ToolNcc', 5, 'ncc_tools', 'tools_ncc_overlap'),
            ('appPlugins.ToolIsolation', 'ToolIsolation', 3, 'iso_tools', 'tools_iso_overlap'),
            ('appPlugins.ToolCutOut', 'CutOut', 6, 'cut_tool_dict', 'tools_cutout_margin')]
        for module, class_name, target, storage, parameter in cases:
            with self.subTest(tool=class_name):
                tool = record(target)
                tool['data'][parameter] = 23.0
                tool['data']['tools_mill_feedrate'] = 321.0
                self.path.write_text(json.dumps({'1': tool}), encoding='utf-8')
                cls = getattr(importlib.import_module(module), class_name)
                table = MagicMock()
                table.rowCount.return_value = 0
                stub = SimpleNamespace(
                    app=self.app, decimals=4, default_data=deepcopy(record()['data']),
                    blockSignals=MagicMock(), ui_disconnect=MagicMock(), ui_connect=MagicMock(),
                    build_ui=MagicMock(), update_ui=MagicMock(), on_tool_default_add=MagicMock(),
                    ui=SimpleNamespace(tools_table=table))
                setattr(stub, storage, {})
                cls.on_tool_add(stub, custom_dia=2.4)
                stub.on_tool_default_add.assert_not_called()
                result = getattr(stub, storage)
                data = result['data'] if target == 6 else result[1]['data']
                self.assertEqual(23.0, data[parameter])
                self.assertEqual(321.0, data['tools_mill_feedrate'])

                # A library in other units adds a default tool and says why on the status bar.
                self.path.write_text(json.dumps({'format': 'flatcam-tools', 'version': 1, 'units': 'IN',
                                                 'tools': {'1': tool}}), encoding='utf-8')
                self.app.inform.reset_mock()
                setattr(stub, storage, {})
                cls.on_tool_add(stub, custom_dia=2.4)
                stub.on_tool_default_add.assert_called_once()
                stub.on_tool_default_add.reset_mock()
                self.assertIn('IN', self.app.inform.emit.call_args[0][0])

    def test_paint_tolerance_boundaries_no_match_and_ambiguity(self):
        from appPlugins.ToolPaint.Paint import ToolPaint

        def run(records):
            self.path.write_text(json.dumps(records), encoding='utf-8')
            table = MagicMock()
            table.rowCount.return_value = 0
            stub = SimpleNamespace(
                app=self.app, decimals=4, default_data=deepcopy(record()['data']), paint_tools={},
                blockSignals=MagicMock(), build_ui=MagicMock(), update_ui=MagicMock(),
                on_tool_default_add=MagicMock(), ui=SimpleNamespace(
                    new_tooldia_entry=MagicMock(), tools_table=table),
                on_row_selection_change=MagicMock())
            stub.ui.new_tooldia_entry.get_value.return_value = 2.4
            ToolPaint.on_tool_add(stub, custom_dia=2.4)
            return stub

        for bounds in ((2.4, 2.6), (2.2, 2.4)):
            with self.subTest(bounds=bounds):
                tool = record(4, 2.5)
                tool['data']['tol_min'], tool['data']['tol_max'] = bounds
                result = run({'1': tool})
                result.on_tool_default_add.assert_not_called()
                self.assertIn(1, result.paint_tools)

        tool = record(4, 2.5)
        tool['data']['tol_min'], tool['data']['tol_max'] = (2.5, 2.6)
        result = run({'1': tool})
        result.on_tool_default_add.assert_called_once()
        self.assertEqual({}, result.paint_tools)

        first = record(4, 2.5)
        second = record(4, 2.6)
        for tool in (first, second):
            tool['data']['tol_min'], tool['data']['tol_max'] = (2.2, 2.6)
        result = run({'1': first, '2': second})
        result.on_tool_default_add.assert_not_called()
        self.assertEqual({}, result.paint_tools)

    def test_drilling_tolerance_merges_tools_with_the_same_db_diameter(self):
        from contextlib import nullcontext
        from shapely import Point
        from appPlugins.ToolDrilling import ToolDrilling
        tool = record(2, 0.8)
        tool['data']['tol_min'], tool['data']['tol_max'] = (0.75, 0.85)
        stub = SimpleNamespace(
            app=self.app, excellon_obj=object(), tools_are_object_tools=False,
            history_step=lambda label: nullcontext(),
            _sync_toolchange_with_tool_count=lambda: None,
            excellon_tools={
                1: {'tooldia': 0.8, 'drills': [Point(0, 0)], 'slots': [],
                    'solid_geometry': [Point(0, 0).buffer(0.4)], 'data': {}},
                2: {'tooldia': 1.0, 'drills': [Point(5, 5)], 'slots': [],
                    'solid_geometry': [Point(5, 5).buffer(0.5)], 'data': {}},
                3: {'tooldia': 0.82, 'drills': [Point(1, 1), Point(2, 2)], 'slots': [((3, 3), (4, 3))],
                    'solid_geometry': [Point(1, 1).buffer(0.41), Point(2, 2).buffer(0.41)], 'data': {}},
            },
            tools_db_dict={'1': tool}, build_tool_ui=MagicMock(), update_ui=MagicMock(), blockSignals=MagicMock())
        object_tools = stub.excellon_tools

        ToolDrilling.replace_tools(stub)

        self.assertEqual([1, 2], sorted(stub.excellon_tools))
        merged, other = stub.excellon_tools[1], stub.excellon_tools[2]
        self.assertEqual(0.8, merged['tooldia'])
        self.assertEqual([(0, 0), (1, 1), (2, 2)], [(p.x, p.y) for p in merged['drills']])
        self.assertEqual([((3, 3), (4, 3))], merged['slots'])
        self.assertEqual(3, len(merged['solid_geometry']))
        self.assertEqual(tool['data']['tools_drill_feedrate_z'], merged['data']['tools_drill_feedrate_z'])
        self.assertEqual(1.0, other['tooldia'])
        self.assertEqual(1, len(other['drills']))
        # A combined multi-object working copy must not change its source tools.
        self.assertEqual([0.8, 1.0, 0.82], [t['tooldia'] for t in object_tools.values()])
        self.assertEqual([1, 1, 2], [len(t['drills']) for t in object_tools.values()])

    def test_cutout_picker_does_not_mutate_database_record(self):
        from appPlugins.ToolCutOut import CutOut
        tool = record(6)
        before = deepcopy(tool)
        stub = SimpleNamespace(app=self.app, decimals=self.app.decimals, default_data=deepcopy(tool['data']),
                               cut_tool_dict={}, update_ui=MagicMock(),
                               ui=SimpleNamespace(dia=MagicMock()))
        CutOut.on_cutout_tool_add_from_db_executed(stub, tool)
        self.assertEqual(before, tool)


if __name__ == '__main__':
    unittest.main(verbosity=2)
