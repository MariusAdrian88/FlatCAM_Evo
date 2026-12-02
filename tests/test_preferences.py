from __future__ import annotations




# ======================================================================
# merged from tests/test_defaults_persistence.py
# ======================================================================
"""Tests for version-independent defaults persistence and safe .get() fallbacks.

Ensure defaults dict is no longer versioned, preferences survive app
version changes, and all reads use .get() with factory-default fallbacks.
"""


import json
import os
import re
import stat
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from copy import deepcopy
from unittest.mock import Mock

from PyQt6 import QtWidgets
import Bookmark as bookmark
from Bookmark import BookmarkManager
from defaults import AppDefaults, AppOptions, Excellon, Gerber, Geometry
import appDatabase
from appDatabase import initialize_tools_database, load_tools_database, write_tools_database
from appCommon import DataPath
import appMain


def _portable_root(tmp_path, monkeypatch, content='portable=False\n'):
    """A temporary Windows project: portable_dir() points into it, so the real configuration.txt stays untouched."""
    module_file = tmp_path / 'project' / 'appCommon' / 'DataPath.py'
    module_file.parent.mkdir(parents=True)
    monkeypatch.setattr(DataPath, '__file__', str(module_file))
    monkeypatch.delattr(sys, 'frozen', raising=False)
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.delenv(DataPath.DATA_PATH_ENV, raising=False)
    config_dir = tmp_path / 'project' / 'config'
    config_dir.mkdir()
    if content is not None:
        (config_dir / 'configuration.txt').write_bytes(content.encode('utf-8'))
    return config_dir


@pytest.mark.parametrize('frozen', [False, True], ids=['source', 'frozen'])
def test_portable_dir_follows_the_project_or_the_executable(tmp_path, monkeypatch, frozen):
    expected = _portable_root(tmp_path, monkeypatch)
    if frozen:
        monkeypatch.setattr(sys, 'frozen', True, raising=False)
        monkeypatch.setattr(sys, 'executable', str(tmp_path / 'FlatCAM' / 'flatcam.exe'))
        expected = tmp_path / 'FlatCAM' / 'config'
    monkeypatch.chdir(tmp_path)

    assert DataPath.portable_dir() == str(expected)


@pytest.mark.parametrize('content, expected', [
    ('portable=True\n', True),
    ('junk=1\nportable = True\nother=keep\n', True),
    ('﻿portable=True\n', True),         # Notepad writes a byte order mark
    ('portable=False\n', False),
    (None, False),
])
def test_is_portable_reads_the_configuration_file(tmp_path, monkeypatch, content, expected):
    _portable_root(tmp_path, monkeypatch, content)

    assert DataPath.is_portable() is expected


@pytest.mark.parametrize('before, after', [
    (None, 'portable=True\n'),
    ('first=1\n# keep\nportable=False\nlast = value\n', 'first=1\n# keep\nportable=True\nlast = value\n'),
    ('﻿portable=False\nlast=1\n', 'portable=True\nlast=1\n'),      # one portable line, no mark
])
def test_set_portable_keeps_the_other_configuration_lines(tmp_path, monkeypatch, before, after):
    config_dir = _portable_root(tmp_path, monkeypatch, before)

    DataPath.set_portable(True)

    assert (config_dir / 'configuration.txt').read_bytes() == after.encode('utf-8')
    assert DataPath.is_portable() is True


def test_data_path_is_the_environment_then_the_portable_folder_then_appdata(tmp_path, monkeypatch):
    config_dir = _portable_root(tmp_path, monkeypatch, 'portable=True\n')
    monkeypatch.setenv('APPDATA', str(tmp_path / 'roaming'))
    assert DataPath.default_data_path() == str(config_dir)

    monkeypatch.setenv(DataPath.DATA_PATH_ENV, str(tmp_path / 'override'))
    assert DataPath.default_data_path() == str(tmp_path / 'override')

    monkeypatch.delenv(DataPath.DATA_PATH_ENV)
    DataPath.set_portable(False)
    assert DataPath.default_data_path() == str(tmp_path / 'roaming' / 'FlatCAM')


class TestCopyNewer:
    @staticmethod
    def _write(path, text, mtime=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if mtime is not None:
            os.utime(path, (mtime, mtime))

    @pytest.mark.parametrize('old_mtime, new_mtime, expected', [
        (None, None, 'new'),       # missing destination file
        (1000, 2000, 'new'),       # newer source
        (2000, 1000, 'old'),       # older source
    ], ids=['missing', 'newer-source', 'older-source'])
    def test_file_is_copied_only_when_missing_or_newer(self, tmp_path, old_mtime, new_mtime, expected):
        src = tmp_path / 'src'
        dst = tmp_path / 'dst'
        self._write(src / 'a.txt', 'new', new_mtime)
        dst.mkdir()
        if old_mtime is not None:
            self._write(dst / 'a.txt', 'old', old_mtime)

        assert DataPath.copy_newer(src, dst) is False
        assert (dst / 'a.txt').read_text() == expected

    def test_log_configuration_and_nested_downloads_are_skipped(self, tmp_path):
        src = tmp_path / 'src'
        dst = tmp_path / 'dst'
        self._write(src / 'log.txt', 'log')
        self._write(src / 'configuration.txt', 'portable=True')
        self._write(src / 'nested' / 'deep' / 'keep.txt', 'keep')
        self._write(src / 'update' / 'download.bin', 'download')
        self._write(src / 'update' / 'downloads' / 'download.bin', 'temporary')
        dst.mkdir()

        assert DataPath.copy_newer(src, dst) is False
        assert not (dst / 'log.txt').exists()
        assert not (dst / 'configuration.txt').exists()
        assert not (dst / 'update' / 'downloads').exists()
        assert (dst / 'update' / 'download.bin').read_text() == 'download'
        assert (dst / 'nested' / 'deep' / 'keep.txt').read_text() == 'keep'

    @pytest.mark.parametrize('source, destination, retained, kept', [
        (('same', 2000), ('same', 1000), False, 'same'),                  # identical contents are not a difference
        (('source', 2000), ('destination', 1000), False, 'source'),       # newer source replaces
        (('source', 2000), ('destination', 3000), True, 'destination'),   # newer destination is kept
        (('source', None), None, False, 'source'),                        # missing destination is copied
    ], ids=['identical', 'newer-source', 'newer-destination', 'missing-destination'])
    def test_tools_database_is_replaced_only_by_a_newer_one_and_a_kept_one_is_reported(
            self, tmp_path, source, destination, retained, kept):
        src = tmp_path / 'src'
        dst = tmp_path / 'dst'
        self._write(src / 'tools.sqlite3', *source)
        dst.mkdir()
        if destination is not None:
            self._write(dst / 'tools.sqlite3', *destination)

        assert DataPath.copy_newer(src, dst) is retained
        assert (dst / 'tools.sqlite3').read_text() == kept


def test_every_numeric_default_has_a_unit_kind():
    from appCommon.units_registry import UNIT_KINDS

    defaults = AppDefaults.factory_defaults
    candidates = {key for key, value in defaults.items()
                  if (isinstance(value, (int, float, list, tuple)) and not isinstance(value, bool))
                  or (isinstance(value, str) and re.search(r'\d', value))}
    assert not candidates - UNIT_KINDS.keys()
    assert not UNIT_KINDS.keys() - defaults.keys()


def test_convert_value_keeps_bad_strings():
    from appCommon.units_registry import convert_value

    factor = 1 / 25.4
    for value in ('', 'abc', '0.1,'):
        assert convert_value('length_list', value, factor) == value
    assert convert_value('length_list', '0.1, 0.2', factor) == f'{0.1 * factor!r}, {0.2 * factor!r}'
    assert convert_value('length_list', ' [2,  4,] ', 0.5) == ' [1.0,  2.0,] '
    point = convert_value('point', '25.4, 50.8', factor)
    assert isinstance(point, str)
    assert [float(part) for part in point.split(', ')] == pytest.approx([1.0, 2.0], rel=1e-12)
    assert convert_value('area', 645.16, factor) == pytest.approx(1.0, rel=1e-12)
    assert convert_value('fixed', 5, factor) == 5


class FakeSignal:
    def __init__(self):
        self.emissions = []

    def emit(self, *args):
        self.emissions.append(args)


class TestVersionIndependentPreferences:
    """Preferences must survive app version changes without orphaning or reset."""

    def test_saved_preferences_survive_version_change(self, tmp_path):
        """User preferences saved in version 1.0 load correctly in version 2.0."""
        defaults_v1 = AppDefaults(beta=False, version="1.0")
        defaults_v1["units"] = "IN"
        defaults_v1.defaults.pop("global_default_units")  # This snapshot predates the new setting.
        defaults_v1["global_version_check"] = False
        defaults_v1["global_update_url"] = "https://custom.example.com"
        milled = {'margin': 0, 'opens': False, 'marker_color': '#123456', 'highlight_color': '#654321'}
        for name, value in milled.items():
            defaults_v1['tools_milledcheck_' + name] = value

        filename = tmp_path / AppDefaults.defaults_filename
        defaults_v1.write(str(filename))

        defaults_v2 = AppDefaults(beta=False, version="2.0")
        inform = FakeSignal()
        defaults_v2.load(str(filename), inform)

        assert defaults_v2["units"] == "MM"
        assert defaults_v2["global_default_units"] == "IN"
        assert defaults_v2["global_version_check"] is False
        assert defaults_v2["global_update_url"] == "https://custom.example.com"
        for name, value in milled.items():
            assert defaults_v2['tools_milledcheck_' + name] == value, name

    def test_user_overrides_win_and_missing_keys_fall_back_to_factory_defaults(self, tmp_path):
        """Falsy user overrides (False, 0, '') are kept; keys missing from an old file get factory values."""
        filename = tmp_path / "current_defaults.FlatConfig"
        saved = {"global_version_check": False, "global_worker_number": 0, "global_last_folder": "",
                 "units": "IN", "global_gridx": 0.05, "tools_clearing_error": 2.0,
                 "tools_milledcheck_margin": 0.125, "tools_milledcheck_sliver_area": 0.25,
                 "custom_preference": {"value": 0.05}}
        filename.write_text(json.dumps(saved))

        defaults = AppDefaults(beta=False, version="2.0")
        defaults.load(str(filename), FakeSignal())

        assert defaults['tools_milledcheck_margin'] == pytest.approx(0.125 * 25.4)
        assert defaults['tools_milledcheck_sliver_area'] == pytest.approx(0.25 * 25.4**2)
        for key in ('tools_milledcheck_min_width', 'tools_milledcheck_cut_tolerance', 'tools_cutout_z'):
            assert defaults[key] == AppDefaults.factory_defaults[key]
        assert defaults['global_gridx'] == pytest.approx(1.27)
        assert defaults['tools_clearing_error'] == 2.0
        assert defaults['custom_preference'] == saved['custom_preference']
        assert defaults["global_version_check"] is False
        assert defaults["global_worker_number"] == 0
        assert defaults["global_last_folder"] == ""
        assert defaults["units"] == "MM"
        assert defaults["global_default_units"] == "IN"
        assert defaults["global_update_url"] == AppDefaults.factory_defaults["global_update_url"]

        defaults.write(str(filename))
        reloaded = AppDefaults()
        assert reloaded.load(str(filename), FakeSignal())
        assert dict(reloaded.defaults) == dict(defaults.defaults)

        saved['global_default_units'] = 'MM'
        filename.write_text(json.dumps(saved))
        assert reloaded.load(str(filename), FakeSignal())
        assert reloaded['global_default_units'] == 'MM'
        assert reloaded['global_gridx'] == pytest.approx(1.27)

    def test_old_preference_choices_are_migrated(self, tmp_path):
        """Old 'delete sources' becomes 'keep target' off and 'delete subtractors' on; the old PNG DPI 96 becomes 300."""
        filename = tmp_path / "current_defaults.FlatConfig"
        filename.write_text(json.dumps({"tools_sub_delete_sources": True, "tools_film_png_dpi": 96}))

        defaults = AppDefaults(beta=False, version="2.0")
        defaults.load(str(filename), FakeSignal())

        assert defaults["tools_sub_keep_target"] is False
        assert defaults["tools_sub_delete_subtractors"] is True
        assert defaults["tools_film_png_dpi"] == 300


class TestStartupDefaultsIsolation:
    @staticmethod
    def setup_paths(tmp_path, monkeypatch):
        import logging
        from appMain import App

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv('FLATCAM_DATA_PATH', str(tmp_path))
        app = SimpleNamespace(headless=True, beta=True, version='2.0', inform=FakeSignal(),
                              log=logging.getLogger('base'))
        for name in ('defaults_path', 'factory_defaults_path', 'preprocessors_path', 'tools_database_path',
                     'recent_files_path', 'recent_projects_path'):
            setattr(app, name, getattr(App, name).__get__(app))
        App._setup_paths_and_config(app)
        return app

    def test_startup_imports_8994_tools_behind_unusable_versioned_files(self, tmp_path, monkeypatch):
        (tmp_path / 'current_defaults.FlatConfig').write_text('{"version":"8.994","units":"IN"}')
        # 1.09 missed the 8.994 library and left an empty, unedited one; the next start must still import.
        self.setup_paths(tmp_path, monkeypatch)
        legacy = tmp_path / 'tools_db.FlatDB'
        source = b'{"7":{"name":"End mill","tooldia":0.125,"data":{"tool_target":1,"cutz":-0.03}}}'
        legacy.write_bytes(source)
        (tmp_path / 'tools_db_2.0.FlatDB').write_text('{}')
        (tmp_path / 'tools_db_1.0.FlatDB').write_text('{')

        app = self.setup_paths(tmp_path, monkeypatch)
        path = app.tools_database_path()
        defaults = AppDefaults().defaults
        records = load_tools_database(path, defaults, target=1, units='IN')
        assert records['7']['tooldia'] == 0.125
        assert records['7']['data']['tools_mill_cutz'] == -0.03
        assert legacy.read_bytes() == source

        write_tools_database(path, {}, units='IN')
        self.setup_paths(tmp_path, monkeypatch)
        assert load_tools_database(path, defaults) == {}

    def test_startup_migrates_a_metric_export_into_a_metric_library_despite_inch_preference(
            self, tmp_path, monkeypatch):
        legacy = {'7': {'name': 'Inch tool', 'tooldia': 0.125, 'data': {'tool_target': 1}}}
        (tmp_path / 'current_defaults.FlatConfig').write_text('{"version":"8.994","units":"IN"}')
        (tmp_path / 'tools_db.FlatDB').write_text(json.dumps(legacy))
        exported = {'format': 'flatcam-tools', 'version': 1, 'units': 'MM'}
        (tmp_path / 'tools_db_2.0.FlatDB').write_text(json.dumps({**exported, 'units': 'IN'}))
        wrong_units = {'8': {'name': 'Metric tool', 'tooldia': 3, 'data': {'tool_target': 1}}}
        (tmp_path / 'tools_db_1.0.FlatDB').write_text(json.dumps({**exported, 'tools': wrong_units}))

        app = self.setup_paths(tmp_path, monkeypatch)
        from appCommon.ToolDatabase import read_state
        path = app.tools_database_path()
        # the invalid file is skipped; the metric export keeps its units and records
        assert read_state(path)[1] == 'MM'
        records = load_tools_database(path, AppDefaults().defaults, units='MM')
        assert list(records) == ['8']
        assert records['8']['tooldia'] == 3

    def test_startup_copies_shared_preferences_and_recovers_readonly_factory(self, tmp_path, monkeypatch):
        legacy = tmp_path / 'current_defaults.FlatConfig'
        legacy_bytes = b'{"version": "8.994", "units": "IN", "global_version_check": false, "global_worker_number": 0}'
        legacy.write_bytes(legacy_bytes)
        (tmp_path / 'current_defaults_2.0.FlatConfig').write_text('{"units": "MM"}')
        factory = tmp_path / 'factory_defaults.FlatConfig'
        factory_bytes = b'{ "units": "MM" }\r\n'
        factory.write_bytes(factory_bytes)
        factory.chmod(stat.S_IREAD)

        database_units = []
        monkeypatch.setattr('appMain.initialize_tools_database',
                            lambda path, sources, defaults: database_units.append(defaults['global_default_units']))
        self.setup_paths(tmp_path, monkeypatch)

        evo = tmp_path / 'current_defaults_evo.FlatConfig'
        saved = json.loads(evo.read_text())
        assert saved['units'] == 'MM'
        assert saved['global_default_units'] == 'IN'
        assert saved['global_version_check'] is False
        assert saved['global_worker_number'] == 0
        assert 'version' not in saved
        assert database_units == ['IN']
        assert legacy.read_bytes() == legacy_bytes
        assert not factory.exists()
        assert 'version' not in json.loads((tmp_path / 'factory_defaults_evo.FlatConfig').read_text())
        backups = list(tmp_path.glob('factory_defaults.FlatConfig.*.bak'))
        assert [backup.read_bytes() for backup in backups] == [factory_bytes]

        factory.write_bytes(b'{"version": "8.994"}')
        evo.write_text('{}')
        self.setup_paths(tmp_path, monkeypatch)
        assert evo.read_text() == '{}'
        assert factory.read_bytes() == b'{"version": "8.994"}'
        assert list(tmp_path.glob('factory_defaults.FlatConfig.*.bak')) == backups

    @pytest.mark.parametrize('failure', ['read', 'publish'])
    def test_failed_import_leaves_preferences_and_tools_retryable(self, tmp_path, monkeypatch, failure):
        import builtins
        import appMain
        from appGUI.preferences.PreferencesUIManager import PreferencesUIManager

        legacy = tmp_path / 'current_defaults.FlatConfig'
        legacy_bytes = b'{"units": "IN", "global_version_check": false}'
        legacy.write_bytes(legacy_bytes)
        evo = tmp_path / AppDefaults.defaults_filename
        database_units = []
        initialize_database = appDatabase.initialize_tools_database
        open_file = builtins.open

        def initialize(path, sources, defaults):
            database_units.append(defaults['global_default_units'])
            initialize_database(path, sources, defaults)

        def locked_open(filename, *args, **kwargs):
            if filename == str(legacy):
                raise PermissionError('Cannot read legacy preferences')
            return open_file(filename, *args, **kwargs)

        publish_name = 'rename' if os.name == 'nt' else 'link'
        publish = getattr(os, publish_name)

        def fail_publish(source, destination):
            if destination == str(evo):
                raise PermissionError('Cannot publish migrated preferences')
            return publish(source, destination)

        def runtime_manager(app):
            for name in ('_apply_color_scheme', 'apply_dim_text', 'setup_obj_classes'):
                setattr(app, name, Mock())
            app.qapp = Mock()
            appMain.App._setup_defaults_and_preferences(app)
            return SimpleNamespace(ui=SimpleNamespace(app=app), defaults=app.defaults,
                                   data_path=app.data_path, inform=app.inform)

        for name in ('AppLifecycle', 'AppLogging', 'create_update_checker'):
            monkeypatch.setattr(appMain, name, Mock())
        monkeypatch.setattr(appMain.darkdetect, 'isDark', lambda: False)
        monkeypatch.setattr('appMain.initialize_tools_database', initialize)
        with monkeypatch.context() as blocked:
            if failure == 'read':
                blocked.setattr(builtins, 'open', locked_open)
            else:
                blocked.setattr(os, publish_name, fail_publish)
            app = self.setup_paths(tmp_path, monkeypatch)
            manager = runtime_manager(app)
            PreferencesUIManager.save_defaults(manager, silent=True)
            assert not evo.exists()
            assert not os.path.exists(app.tools_database_path())
            assert database_units == []
            assert PreferencesUIManager.save_defaults(manager) is False
            assert any(message.startswith('[ERROR') for (message,) in app.inform.emissions)

            portable_path = tmp_path / 'portable'
            portable_path.mkdir()
            PreferencesUIManager.save_defaults(manager, data_path=str(portable_path))
            assert (portable_path / evo.name).is_file()
            assert not evo.exists()

        app = self.setup_paths(tmp_path, monkeypatch)
        manager = runtime_manager(app)
        assert app.defaults['units'] == 'MM'
        assert app.defaults['global_default_units'] == app.app_units == 'IN'
        assert app.defaults['global_version_check'] is False
        assert database_units == ['IN']
        assert os.path.isfile(app.tools_database_path())
        assert PreferencesUIManager.save_defaults(manager) is None
        saved = json.loads(evo.read_text())
        assert saved['units'] == 'MM'
        assert saved['global_default_units'] == 'IN'
        assert legacy.read_bytes() == legacy_bytes

    @pytest.mark.parametrize('source,units', [('clean', 'MM'), ('fallback', 'IN'), ('concurrent', 'IN')])
    def test_startup_uses_persisted_units_after_import_or_clean_start(self, tmp_path, monkeypatch, source, units):
        import builtins

        legacy = tmp_path / 'current_defaults.FlatConfig'
        evo = tmp_path / AppDefaults.defaults_filename
        if source == 'fallback':
            legacy.write_text('{"units": "MM"}')
            (tmp_path / 'current_defaults_2.0.FlatConfig').write_text('{"units": "IN"}')
            open_file = builtins.open

            def locked_open(filename, *args, **kwargs):
                if filename == str(legacy):
                    raise PermissionError('Cannot read legacy preferences')
                return open_file(filename, *args, **kwargs)

            monkeypatch.setattr(builtins, 'open', locked_open)
        elif source == 'concurrent':
            legacy.write_text('{"units": "MM"}')
            publish_name = 'rename' if os.name == 'nt' else 'link'
            publish = getattr(os, publish_name)

            def publish_after_competitor(temp_path, destination):
                if destination == str(evo):
                    evo.write_text('{"units": "IN"}')
                publish(temp_path, destination)

            monkeypatch.setattr(os, publish_name, publish_after_competitor)

        database_units = []
        monkeypatch.setattr('appMain.initialize_tools_database',
                            lambda path, sources, defaults: database_units.append(defaults['global_default_units']))
        self.setup_paths(tmp_path, monkeypatch)
        saved = json.loads(evo.read_text())
        if source == 'clean':
            assert saved == {}
        elif source == 'fallback':
            assert saved['units'] == 'MM'
            assert saved['global_default_units'] == units
        else:
            assert saved['units'] == units
        assert database_units == [units]

    def test_migration_skips_invalid_sources_in_legacy_priority_order(self, tmp_path):
        (tmp_path / 'current_defaults.FlatConfig').write_text('{}')
        exact = tmp_path / 'current_defaults_2.0.FlatConfig'
        exact.write_text('not JSON')
        os.utime(exact, (3000, 3000))
        for version, units, mtime in [('1.7', 'MM', 1000), ('1.8', 'MM', 2000), ('1.9', 'IN', 2000)]:
            candidate = tmp_path / f'current_defaults_{version}.FlatConfig'
            candidate.write_text(json.dumps({'units': units}))
            os.utime(candidate, (mtime, mtime))
        evo = tmp_path / AppDefaults.defaults_filename
        defaults = AppDefaults(version='2.0')
        inform = FakeSignal()
        defaults.migrate_legacy_defaults(str(evo), inform)

        assert json.loads(evo.read_text())['units'] == 'MM'
        assert json.loads(evo.read_text())['global_default_units'] == 'IN'
        assert exact.read_text() == 'not JSON'
        assert inform.emissions
        assert AppDefaults.find_legacy_defaults_file(str(tmp_path), 'evo') == str(exact)

    @pytest.mark.parametrize('content', ['{}', '[]', 'not JSON'])
    def test_invalid_migration_source_does_not_create_preferences_snapshot(self, tmp_path, content):
        legacy = tmp_path / 'current_defaults.FlatConfig'
        legacy.write_text(content)
        evo = tmp_path / AppDefaults.defaults_filename
        AppDefaults().migrate_legacy_defaults(str(evo), FakeSignal())
        assert not evo.exists()
        assert legacy.read_text() == content

    def test_malformed_evo_preferences_are_not_replaced(self, tmp_path, monkeypatch):
        (tmp_path / 'current_defaults.FlatConfig').write_text('{"units": "IN"}')
        evo = tmp_path / 'current_defaults_evo.FlatConfig'
        evo.write_text('not JSON')
        self.setup_paths(tmp_path, monkeypatch)
        assert evo.read_text() == 'not JSON'

    @pytest.mark.parametrize('content', [b'{}', b'[]', b'not JSON'])
    def test_factory_recovery_leaves_unrecognized_snapshots_alone(self, tmp_path, content):
        factory = tmp_path / 'factory_defaults.FlatConfig'
        factory.write_bytes(content)
        AppDefaults.recover_legacy_factory_defaults(str(tmp_path))
        assert factory.read_bytes() == content
        assert list(tmp_path.iterdir()) == [factory]

    def test_failed_migration_publish_does_not_leave_a_partial_preferences_file(self, tmp_path, monkeypatch):
        legacy = tmp_path / 'current_defaults.FlatConfig'
        legacy.write_bytes(b'{"units": "IN"}')
        evo = tmp_path / AppDefaults.defaults_filename

        def fail_publish(*args):
            raise PermissionError('Cannot publish preferences')

        monkeypatch.setattr(os, 'rename' if os.name == 'nt' else 'link', fail_publish)
        with pytest.raises(PermissionError):
            AppDefaults().migrate_legacy_defaults(str(evo))
        assert legacy.read_bytes() == b'{"units": "IN"}'
        assert list(tmp_path.iterdir()) == [legacy]


class TestPreferencesFileWrite:
    """A save that fails keeps the old preferences file; a cut file would reset all preferences at the next start."""

    @staticmethod
    def _saved_preferences(tmp_path):
        filename = tmp_path / "current_defaults.FlatConfig"
        defaults = AppDefaults(beta=False, version="1.0")
        defaults["units"] = "IN"
        defaults.write(str(filename))
        defaults["units"] = "MM"
        return defaults, filename

    def test_value_that_cannot_be_saved_keeps_the_old_file(self, tmp_path):
        defaults, filename = self._saved_preferences(tmp_path)
        before = filename.read_bytes()
        defaults["zz_not_saveable"] = {1, 2}  # sorted last, so the save fails at the end of the file

        with pytest.raises((TypeError, ValueError)):
            defaults.write(str(filename))

        assert filename.read_bytes() == before
        assert [path.name for path in tmp_path.iterdir()] == [filename.name]
        loaded = AppDefaults(beta=False, version="1.0")
        inform = FakeSignal()
        loaded.load(str(filename), inform)
        assert inform.emissions == []
        assert loaded["units"] == "MM"


class TestSafeGetFallbacks:
    """All defaults/options reads must use .get() with factory-default fallbacks."""

    def test_nested_defaults_are_independent_from_factory_and_snapshot(self):
        """Runtime and restore snapshots must not share mutable factory values."""
        defaults = AppDefaults(beta=False, version="1.0")
        other_defaults = AppDefaults(beta=False, version="1.0")

        defaults["global_bookmarks"]["custom"] = {
            "title": "Custom",
            "url": "https://example.com",
        }
        defaults["document_font_sizes"].append("999")

        assert "custom" not in AppDefaults.factory_defaults["global_bookmarks"]
        assert "custom" not in other_defaults["global_bookmarks"]
        assert "999" not in AppDefaults.factory_defaults["document_font_sizes"]
        assert "999" not in other_defaults["document_font_sizes"]
        assert "custom" not in defaults.current_defaults["global_bookmarks"]


class TestLegacyCompatibility:
    """Legacy versioned files must be discovered and migrated."""

    @pytest.mark.parametrize('saved,apply_saved,units', [('{}', True, 'MM'), ('{"units": "IN"}', False, 'MM'),
                                                        ('{"units": "IN"}', True, 'IN')])
    def test_startup_applies_only_evo_preferences_when_enabled(self, tmp_path, monkeypatch, saved, apply_saved, units):
        import appMain

        (tmp_path / "current_defaults_8.995.FlatConfig").write_text(json.dumps({
            "units": "IN", "global_log_verbose": 1, "global_version_check": False}))
        evo = tmp_path / AppDefaults.defaults_filename
        evo.write_text(saved)
        app = MagicMock()
        app.version = "1.0"
        app.beta = False
        app.data_path = str(tmp_path)
        app.defaults_path.return_value = str(evo)
        for name in ("AppLifecycle", "AppLogging", "create_update_checker", "Pool", "QSettings"):
            monkeypatch.setattr(appMain, name, MagicMock())
        monkeypatch.setattr(appMain.darkdetect, "isDark", lambda: False)

        appMain.App._setup_defaults_and_preferences(app, user_defaults=apply_saved)
        assert app.app_units == app.options['units'] == units
        assert app.defaults['units'] == 'MM'
        assert app.defaults['global_default_units'] == units
        factor = 25.4 if units == 'IN' else 1
        assert [float(dia) for dia in app.options['tools_iso_tooldia'].split(',')] == pytest.approx(
            [float(dia) / factor for dia in app.defaults['tools_iso_tooldia'].split(',')])
        assert app.options['tools_cutout_z'] == pytest.approx(app.defaults['tools_cutout_z'] / factor)
        assert app.defaults["global_version_check"] is True


class TestExportPreferences:
    """File -> Export Preferences writes the preferences in effect, as the preferences file has them."""

    def test_export_writes_the_preferences(self, tmp_path, monkeypatch):
        from appHandlers.appIO import appIO

        defaults = AppDefaults(beta=False, version="1.0")
        defaults["global_gridx"] = 0.25
        defaults["tools_drill_cutz"] = -2.5
        target = tmp_path / "exported.FlatConfig"
        app = MagicMock(defaults=defaults, data_path=str(tmp_path))
        app.options = AppOptions(version="1.0", baseline=defaults, defaults=defaults)
        handler = SimpleNamespace(app=app, options=app.options, log=MagicMock(), inform=FakeSignal())
        monkeypatch.setattr("appHandlers.appIO.FCFileSaveDialog.get_saved_filename",
                            lambda **kwargs: (str(target), ""))

        appIO.on_export_preferences(handler)

        assert handler.inform.emissions[-1][0].startswith("[success]")
        app.file_saved.emit.assert_called_once_with("preferences", str(target))
        app.preferencesUiManager.defaults_read_form.assert_not_called()
        exported = AppDefaults(beta=False, version="1.0")
        exported.load(str(target), FakeSignal())
        assert exported["global_gridx"] == 0.25
        assert exported["tools_drill_cutz"] == -2.5


def test_bookmark_export_then_import_gives_the_same_bookmarks(tmp_path, monkeypatch):
    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    menu = QtWidgets.QMenu()
    app = SimpleNamespace(
        defaults=AppDefaults(beta=False), options=AppOptions(version="1.0"), install_bookmarks=lambda **kwargs: None,
        inform=Mock(), log=Mock(), resource_location="assets/resources", get_last_save_folder=lambda: str(tmp_path),
        ui=SimpleNamespace(menuhelp_bookmarks=menu, menuhelp_bookmarks_manager=menu.addAction("Bookmark Manager")))
    path = tmp_path / "bookmarks.txt"
    monkeypatch.setattr(bookmark.FCFileSaveDialog, "get_saved_filename", lambda **kwargs: (str(path), ""))
    monkeypatch.setattr(bookmark.QtWidgets.QFileDialog, "getOpenFileName", lambda **kwargs: (str(path), ""))

    exporter = BookmarkManager(app, {"1": ["FlatCAM", "http://flatcam.org"], "2": ["PCB Shop", "https://ex.com/pcb"]})
    importer = BookmarkManager(app, {"1": ["FlatCAM", "http://flatcam.org"]})
    try:
        exporter.on_export_bookmarks()
        assert path.read_text() == "FlatCAM:http://flatcam.org\nPCB Shop:https://ex.com/pcb\n"
        # a blank line (a list written by hand)
        path.write_text(path.read_text() + "\n")
        importer.on_import_bookmarks()
        assert importer.bm_dict == {"1": ["FlatCAM", "http://flatcam.org"], "2": ["PCB Shop", "https://ex.com/pcb"]}
    finally:
        for manager in (exporter, importer):
            manager.deleteLater()
        qapp.processEvents()


def test_propagation_uses_factory_for_missing_keys_and_keeps_falsy_override(monkeypatch):
    for cls in (Excellon, Gerber, Geometry):
        monkeypatch.setattr(cls, "defaults", deepcopy(cls.defaults))
    Excellon.defaults["excellon_format_lower_in"] = -1
    defaults = AppDefaults(beta=False)
    del defaults.defaults["excellon_format_lower_in"]
    defaults.propagate_defaults()
    assert Excellon.defaults["excellon_format_lower_in"] == defaults.factory_defaults["excellon_format_lower_in"]

    Geometry.defaults["multidepth"] = True
    defaults = AppDefaults(beta=False)
    defaults["excellon_format_lower_in"] = 0
    defaults.propagate_defaults()
    assert Excellon.defaults["excellon_format_lower_in"] == 0
    assert "use_buffer_for_union" not in Gerber.defaults
    assert Geometry.defaults["multidepth"] is True


@pytest.mark.parametrize("change", ["value", "unchanged"])
def test_factory_snapshot_matches_current_defaults(tmp_path, change):
    path = tmp_path / "factory_defaults.FlatConfig"
    saved = deepcopy(AppDefaults.factory_defaults)
    if change == "value":
        saved["global_version_check"] = not saved["global_version_check"]
        saved["obsolete_preference"] = True
    path.write_text(json.dumps(saved))
    os.utime(path, (1_700_000_000, 1_700_000_000))
    original_mtime = path.stat().st_mtime_ns
    path.chmod(stat.S_IREAD)
    try:
        AppDefaults.save_factory_defaults(str(path), "2.0")
        assert json.loads(path.read_text()) == AppDefaults.factory_defaults
        if change == "unchanged":
            assert path.stat().st_mtime_ns == original_mtime
        else:
            assert path.stat().st_mode & stat.S_IWRITE == 0
    finally:
        path.chmod(stat.S_IWRITE | stat.S_IREAD)


@pytest.mark.parametrize("saved, kept", [
    # the default from 2019-11 to 2025-10, as update_filters() left it after a .gtl export
    ("Gerber File .gtl (*.gtl);;Gerber File .gbr (*.gbr);;Gerber File .art (*.art)All Files (*.*)", False),
    ("Gerber File .gtl (*.gtl);;Gerber File .gbr (*.gbr);;All Files (*.*)", True),
], ids=["legacy", "valid"])
def test_load_replaces_the_broken_gerber_save_filters(tmp_path, saved, kept):
    path = tmp_path / "current_defaults.FlatConfig"
    path.write_text(json.dumps({"gerber_save_filters": saved, "units": "IN"}))
    defaults = AppDefaults(beta=False)
    defaults.load(str(path), SimpleNamespace(emit=lambda *args: None))
    expected = saved if kept else AppDefaults.factory_defaults["gerber_save_filters"]
    assert defaults["gerber_save_filters"] == expected
    assert "All Files (*.*)" in defaults["gerber_save_filters"].split(";;")
    assert defaults["units"] == "MM"
    assert defaults["global_default_units"] == "IN"


# ======================================================================
# merged from tests/test_app_option_fallback.py
# ======================================================================
"""Stage 1 (reduce unnecessary inheritance): the shared app_option function and the ser_attrs duplicates.

Everything is headless: objects are built with a SimpleNamespace app and the VisPy ShapeCollection patched out.
"""

import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock


sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


import camlib  # noqa: E402
from appParsers.ParseExcellon import Excellon  # noqa: E402
from appParsers.ParseGerber import Gerber  # noqa: E402
from camlib import Geometry, app_option  # noqa: E402
# fixtures and helpers of the characterization tests (a fixture imported here is collected as ours)
from tests.helpers_objects import (  # noqa: F401,E402
    _headless_qt,
)


class Defaults(dict):
    def __init__(self, data=None, factory=None):
        super().__init__(data or {})
        self.factory_defaults = factory or {}


def fake_app(options=None, defaults=None):
    return SimpleNamespace(options=options or {}, defaults=defaults)


class TestAppOptionFallbackOrder:
    def test_options_win_over_defaults_and_factory(self):
        a = fake_app({'k': 1}, Defaults({'k': 2}, {'k': 3}))
        assert app_option(a, 'k', 4) == 1

    def test_factory_value_is_the_last_step_and_warns_once(self, caplog):
        import camlib
        factory = AppDefaults.factory_defaults['global_cursor_size']
        camlib._FACTORY_WARNED.discard('global_cursor_size')
        defaults = AppDefaults(beta=False)
        del defaults.defaults['global_cursor_size']
        options = AppOptions(version='test', baseline=defaults, defaults=defaults)
        with caplog.at_level('WARNING', logger='base2'):
            assert app_option(fake_app({}, defaults), 'global_cursor_size') == factory
            assert options.get('global_cursor_size') == factory
            assert defaults.get('global_cursor_size') == factory
        warnings = [r for r in caplog.records if 'global_cursor_size' in r.getMessage()]
        assert len(warnings) == 1
        # a key that the Preferences hold never reads the factory, and Restore Defaults restores the factory value
        defaults['global_cursor_size'] = factory + 1
        assert app_option(fake_app({}, defaults), 'global_cursor_size') == factory + 1
        defaults.reset_to_factory_defaults()
        assert defaults['global_cursor_size'] == factory


# ======================================================================
# merged from tests/test_database_option_fallback.py
# ======================================================================
"""Regression tests for mutable factory fallbacks in the tools database."""

from types import SimpleNamespace
import unittest

from appDatabase import _database_option


class Defaults_m3:
    def __init__(self, values, factory_defaults):
        self.values = values
        self.factory_defaults = factory_defaults

    def get(self, key, default=None):
        return self.values.get(key, default)


class TestDatabaseOptionFallback(unittest.TestCase):
    def test_missing_mutable_values_are_independent_factory_copies(self):
        factory_value = {"colors": ["red"]}
        app = SimpleNamespace(
            defaults=Defaults_m3({}, {"mutable": factory_value}),
            options={},
        )

        first = _database_option(app, "mutable")
        second = _database_option(app, "mutable")

        self.assertEqual(first, factory_value)
        self.assertIsNot(first, factory_value)
        self.assertIsNot(first, second)
        first["colors"].append("blue")
        self.assertEqual(factory_value, {"colors": ["red"]})
        self.assertEqual(second, {"colors": ["red"]})


# ======================================================================
# merged from tests/test_options_split.py
# ======================================================================
"""Tests for the split of application settings and project options."""
import json
import os
import sys
import tempfile
import unittest
import threading
from types import MethodType, SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from appObjects.AppObject import AppObject
from defaults import AppDefaults, AppOptions, APP_TOOL_KEYS, PROJECT_KEYS, is_project_key, project_options


class TestAppOptionsMergedView(unittest.TestCase):
    def make(self):
        defaults = AppDefaults(beta=False)
        calls = []
        options = AppOptions(version='test', callback=calls.append, baseline=defaults, defaults=defaults)
        return defaults, options, calls

    def test_inch_project_converts_app_lengths_both_ways(self):
        defaults, options, _ = self.make()
        options['units'] = 'IN'
        defaults['global_gridx'] = 2.54
        for view in (options, dict(options.items()), options.copy()):
            assert view['global_gridx'] == pytest.approx(0.1, rel=1e-12)
        assert options.get('global_gridx') == pytest.approx(0.1, rel=1e-12)
        assert list(options.values()) == list(options.copy().values())
        assert options['tools_clearing_error'] is defaults['tools_clearing_error']
        options['global_gridx'] = 0.2
        assert defaults['global_gridx'] == pytest.approx(5.08, rel=1e-12)
        with pytest.raises(TypeError):
            options.pop('global_gridx', None, None)
        assert options['global_gridx'] == pytest.approx(0.2, rel=1e-12)
        assert defaults['global_gridx'] == pytest.approx(5.08, rel=1e-12)
        del options['tools_cutout_z']
        assert options.get('tools_cutout_z') == pytest.approx(defaults['tools_cutout_z'] / 25.4, rel=1e-12)

    def test_project_key_stays_in_own_storage(self):
        defaults, options, calls = self.make()
        before = defaults['gerber_bboxmargin']
        options['gerber_bboxmargin'] = before + 1.0
        self.assertEqual(options['gerber_bboxmargin'], before + 1.0)
        self.assertEqual(defaults['gerber_bboxmargin'], before)
        self.assertEqual(calls, ['gerber_bboxmargin'])

    def test_load_project_ignores_application_keys(self):
        defaults, options, _calls = self.make()
        appearance = defaults['global_appearance']
        options['gerber_bboxrounded'] = not defaults['gerber_bboxrounded']
        options.load_project({'global_appearance': 'not-a-theme', 'gerber_bboxmargin': 0.75,
                              'global_graphic_engine': '2D'})
        self.assertEqual(defaults['global_appearance'], appearance)
        self.assertEqual(options['gerber_bboxmargin'], 0.75)
        self.assertEqual(options['gerber_bboxrounded'], defaults['gerber_bboxrounded'])
        self.assertNotIn('global_graphic_engine', options)

        # Loading again also drops custom keys absent from the new project.
        options.load_project({'units': 'MM', 'tools_custom_board': 7})
        assert options['tools_custom_board'] == 7
        options.load_project({'units': 'MM'})
        assert 'tools_custom_board' not in options

    def test_load_project_converts_default_lengths_the_file_lacks(self):
        defaults, options, _calls = self.make()
        defaults['units'] = 'MM'
        # Offsets and diameters follow project units; clearing simplification preferences stay in mm.
        lengths = ('tools_ncc_offset_value', 'tools_mill_offset_value', 'tools_ncc_tipdia', 'tools_paint_newdia',
                   'tools_iso_vtipdia')
        fixed_mm = ('tools_ncc_simplification', 'tools_paint_simplification')
        for key in lengths + fixed_mm:
            defaults[key] = 2.54
        options.load_project({'units': 'IN', 'gerber_bboxmargin': 0.5, 'tools_milledcheck_opens': False})
        self.assertAlmostEqual(options['excellon_drill_tooldia'], 0.8 / 25.4)
        for key in lengths:
            self.assertAlmostEqual(options[key], 0.1, msg=key)
        for key in fixed_mm:
            self.assertEqual(options[key], 2.54, msg=key)
        self.assertIs(options['tools_iso_simplification'], defaults['tools_iso_simplification'])
        self.assertEqual(options['gerber_bboxmargin'], 0.5)
        self.assertEqual(options['tools_cutout_z'], defaults['tools_cutout_z'] * (1 / 25.4))
        metric = {'margin': 1.0, 'min_width': 0.1, 'cut_tolerance': 0.005, 'sliver_area': 0.05}
        assert options['units'] == 'IN'
        for name, value in metric.items():
            power = 2 if name == 'sliver_area' else 1
            assert options['tools_milledcheck_' + name] == pytest.approx(value / 25.4**power)
        assert options['tools_milledcheck_opens'] is False
        assert options['tools_milledcheck_marker_color'] == '#FF0000'
        options.load_project({'units': 'MM'})
        self.assertEqual(options['excellon_drill_tooldia'], 0.8)
        for name, value in metric.items():
            assert options['tools_milledcheck_' + name] == defaults['tools_milledcheck_' + name] == value

        self.assertEqual(defaults['global_default_units'], 'MM')
        defaults['global_default_units'] = 'IN'
        defaults['tools_iso_tooldia'] = '0.1, 0.2'
        options.reset_from_defaults(defaults['global_default_units'])
        self.assertEqual(options['units'], 'IN')
        self.assertEqual([float(value) for value in options['tools_iso_tooldia'].split(',')],
                         pytest.approx([0.1 / 25.4, 0.2 / 25.4]))
        self.assertEqual(options['tools_cutout_z'], defaults['tools_cutout_z'] * (1 / 25.4))

        # Saved modes control conversion of missing lengths; saved coordinates are already in project units.
        scale_x, scale_type = 'tools_film_scale_x_entry', 'tools_film_scale_type'
        skew_x, skew_type = 'tools_film_skew_x_entry', 'tools_film_skew_type'
        defaults[scale_x] = defaults[skew_x] = 2.54
        defaults[scale_type] = defaults[skew_type] = 1
        exact = 0.12345678912345678
        for scale_mode, skew_mode in ((0, 0), (1, 1), (1, 2)):
            with self.subTest(scale_mode=scale_mode, skew_mode=skew_mode):
                saved = {'units': 'IN', scale_type: scale_mode, skew_type: skew_mode, 'tools_cutout_z': exact,
                         'tools_film_scale_y_entry': 0.123456789, 'tools_film_skew_y_entry': 0.987654321}
                options.load_project(saved)
                assert options[scale_x] == pytest.approx(0.1 if scale_mode == 0 else 2.54)
                assert options[skew_x] == pytest.approx(0.1 if skew_mode == 0 else 2.54)
                assert {key: options[key] for key in saved} == saved
        options.load_project({'units': 'IN'})
        self.assertEqual(options[scale_x], 2.54)

    def test_load_keeps_only_project_keys_unless_asked(self):
        defaults, options, _calls = self.make()
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'prefs.FlatConfig')
            with open(path, 'w') as f:
                json.dump({'global_gridx': 42.0, 'gerber_bboxmargin': 0.5}, f)
            options.load(path, Mock())
            self.assertEqual(options['gerber_bboxmargin'], 0.5)
            self.assertNotEqual(defaults['global_gridx'], 42.0)
            options.load(path, Mock(), include_app_keys=True)
            self.assertEqual(defaults['global_gridx'], 42.0)
        self.assertTrue(all(is_project_key(key) for key in options.options))

    def test_import_resolves_the_effective_film_mode_for_missing_defaults(self):
        defaults, options, _calls = self.make()
        scale_x, scale_type = 'tools_film_scale_x_entry', 'tools_film_scale_type'
        defaults[scale_x] = 2.54
        defaults[scale_type] = 0  # length mode
        options.reset_from_defaults('IN')
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'prefs.FlatConfig')
            with open(path, 'w') as f:
                json.dump({'units': 'MM', scale_type: 1}, f)  # percent mode, the entry is omitted
            self.assertTrue(options.load(path, Mock(), baseline=defaults, include_app_keys=True,
                                         keep_project_units=True))
        self.assertEqual(options[scale_type], 1)
        # The file's mode wins over the default's: the missing length is not converted to the project inches.
        self.assertEqual(options[scale_x], pytest.approx(2.54))
        self.assertEqual(options['units'], 'IN')

    def test_import_normalizes_global_units_and_keeps_project_units(self):
        defaults, options, _calls = self.make()
        cases = ({'global_default_units': 'metric'}, 'MM'), ({'global_default_units': 'inches'}, 'IN'), \
                ({'global_default_units': 'bogus'}, 'MM'), ({'units': 'IN'}, 'IN')
        with tempfile.TemporaryDirectory() as folder:
            for saved, expected in cases:
                defaults['global_default_units'] = 'MM'
                options.reset_from_defaults('IN')
                path = os.path.join(folder, 'prefs.FlatConfig')
                with open(path, 'w') as f:
                    json.dump(saved, f)
                self.assertTrue(options.load(path, Mock(), baseline=defaults, include_app_keys=True,
                                             keep_project_units=True))
                self.assertEqual(defaults['global_default_units'], expected)
                self.assertEqual(options['units'], 'IN')


def test_unreadable_or_malformed_import_keeps_the_pending_form_edits(tmp_path):
    from appHandlers.appIO import appIO

    defaults = AppDefaults(beta=False)
    options = AppOptions(version='test', baseline=defaults, defaults=defaults)
    options.reset_from_defaults('IN')
    manager = Mock()
    manager.has_pending_edits.return_value = True
    app = SimpleNamespace(defaults=defaults, preferencesUiManager=manager, data_path=str(tmp_path))
    handler = SimpleNamespace(options=options, inform=Mock(), log=Mock(), app=app)

    bad = tmp_path / 'bad.FlatConfig'
    bad.write_text('not JSON')
    unreadable = tmp_path / 'unreadable.FlatConfig'
    unreadable.mkdir()
    non_object = tmp_path / 'non_object.FlatConfig'
    defaults['global_gridx'] = 42.0  # distinguish the incoming baseline from the active one
    before = dict(options.baseline), dict(options.options), dict(options.current_options), dict(defaults)
    for payload in ('[]', '"text"', '3', 'true', 'null'):
        non_object.write_text(payload)
        inform = FakeSignal()
        assert options.load(str(non_object), inform, baseline=defaults, include_app_keys=True,
                            keep_project_units=True) is False
        assert inform.emissions[-1][0].startswith('[ERROR')
        assert (options.baseline, options.options, options.current_options, dict(defaults)) == before
    for path in (bad, unreadable, non_object):
        with patch('PyQt6.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(path), '')):
            appIO.on_import_preferences(handler)
    manager.defaults_write_form.assert_not_called()
    manager.on_preferences_edited.assert_not_called()
    assert options['units'] == 'IN'

    valid = tmp_path / 'valid.FlatConfig'
    valid.write_text('{}')
    with patch('PyQt6.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(valid), '')):
        appIO.on_import_preferences(handler)
    manager.defaults_write_form.assert_called_once()
    manager.on_preferences_edited.assert_called_once()
    notice = handler.inform.emit.call_args.args[0]
    assert str(valid) in notice and 'discarded' in notice.lower()


def test_every_save_path_keeps_the_defaults_in_mm(tmp_path, monkeypatch):
    import appTranslation
    from appMain import App
    from appHandlers.appIO import appIO
    from appHandlers.appLifecycle import AppLifecycle
    from tclCommands.TclCommandSaveSys import TclCommandSaveSys
    from unittest.mock import Mock

    class Saved(Exception):
        pass

    monkeypatch.setattr(appTranslation, 'save_before_restart', lambda app: True)
    callers = (
        lambda app: App._open_startup_item(app, 'save'),
        lambda app: AppLifecycle.quit_application(app),
        appTranslation.restart_program,
        lambda app: appIO.on_file_save_defaults(app),
        lambda app: TclCommandSaveSys.execute(app, {}, []),
    )
    path = tmp_path / 'defaults.json'
    for run in callers:
        defaults = AppDefaults(beta=False)
        options = AppOptions(version='test', baseline=defaults, defaults=defaults)
        options.load_project({'units': 'IN', 'tools_cutout_z': -0.07})
        grid = defaults['global_gridx']

        def save(**kwargs):
            defaults.write(path)
            raise Saved

        app = SimpleNamespace(defaults=defaults, options=options, log=Mock(), ui=Mock(), new_launch=None,
                              preferencesUiManager=SimpleNamespace(save_defaults=save),
                              _confirm_tools_database=lambda: True)
        app.app = app
        with pytest.raises(Saved):
            run(app)
        reloaded = AppDefaults(beta=False)
        reloaded.load(str(path), FakeSignal())
        assert reloaded['units'] == 'MM', run
        assert reloaded['tools_cutout_z'] == pytest.approx(-0.07 * 25.4, rel=1e-12), run
        assert reloaded['global_gridx'] == grid, run


def test_unit_switches_keep_the_defaults_file_identical(tmp_path):
    from appCommon.units_registry import CONVERTED_KINDS, convert_options, kind_of

    defaults = AppDefaults(beta=False)
    defaults['global_gridx'] = 3.141592653589793
    defaults['tools_cutout_z'] = -0.1234567891234567
    original = dict(defaults)
    mm = AppOptions(version='test', baseline=defaults, defaults=defaults)
    project = project_options(mm)
    inch = AppOptions(version='test', baseline=defaults, defaults=defaults)
    inch.load_project({**project, **convert_options(project, 'MM', 'IN'), 'units': 'IN'})
    path = tmp_path / 'defaults.json'
    defaults.write(path)
    initial_bytes = path.read_bytes()
    manager, _, _ = make_manager()
    manager.defaults = defaults
    manager.defaults_form_fields = {'global_gridx': RoundedField(), 'tools_cutout_z': RoundedField()}
    for options in (mm, inch) * 25:
        manager.ui.app.options = options
        manager.defaults_write_form()
        manager.defaults_read_form()
        for key, value in options.items():
            if not is_project_key(key):
                options[key] = value
        defaults.store_from_options(options)
        defaults.write(path)
        saved = json.loads(path.read_bytes())
        assert saved['units'] == 'MM'
        for key in original:
            if kind_of(key, original) in CONVERTED_KINDS:
                assert saved[key] == original[key]
    assert path.read_bytes() == initial_bytes


class TestNewObjectOptionFill(unittest.TestCase):
    def fill(self, project_units, provided=None):
        defaults = AppDefaults(beta=False)
        options = AppOptions(version='test', baseline=defaults, defaults=defaults)
        options['units'] = project_units
        app = SimpleNamespace(options=options, defaults=defaults, log=Mock(), inform_shell=Mock(), inform=Mock())
        owner = SimpleNamespace(app=app, load_context=threading.local())
        owner._app_option = MethodType(AppObject._app_option, owner)
        made = []

        class FakeObject:
            tool_option_prefix = ''
            inherits_mill_options = False

            def __init__(self, name, app=None):
                self.obj_options = {}
                self.units = None
                made.append(self)

        def initialize(obj, _app):
            return False
        if provided is not None:
            initialize.provided_options = provided
        with patch('appObjects.AppObject.GerberObject', FakeObject), patch('appObjects.AppObject.CNCJobObject', FakeObject):
            for kind in ('gerber', 'cncjob'):
                AppObject._new_object(owner, kind, 'name', initialize)
        return defaults, made

    def test_application_lengths_follow_the_units_of_the_project(self):
        defaults, made = self.fill('IN')
        self.assertAlmostEqual(made[1].obj_options['tooldia'], defaults['cncjob_tooldia'] / 25.4)
        defaults, made = self.fill('MM')
        self.assertEqual(made[1].obj_options['tooldia'], defaults['cncjob_tooldia'])


# ======================================================================
# merged from tests/test_preferences_project_keys.py
# ======================================================================
"""The Preferences form shows and saves the project keys of the active project, and the values it keeps valid."""
import os
import sys
import importlib
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from PyQt6 import QtCore, QtWidgets

from appGUI.preferences.OptionsGroupUI import OptionsGroupUI
from appGUI.preferences.PreferencesUIManager import PreferencesUIManager
from defaults import AppDefaults, AppOptions


class Field:
    def __init__(self, value=None):
        self.value = value

    def get_value(self):
        return self.value

    def set_value(self, value):
        self.value = value


class RoundedField(Field):
    def set_value(self, value):
        super().set_value(round(value, 4))


def test_preferences_save_with_no_edit_keeps_every_value(tmp_path, subtests):
    for units in ('MM', 'IN'):
        with subtests.test(units=units):
            manager, defaults, options = make_manager()
            options.load_project({'units': units})
            defaults['global_gridx'] = 0.123456789
            manager.defaults_form_fields['global_gridx'] = RoundedField()
            before = deepcopy(dict(defaults))
            manager.defaults_write_form()
            manager.defaults_read_form()
            defaults.store_from_options(options)
            path = tmp_path / 'defaults.json'
            defaults.write(path)
            assert dict(defaults) == before


def test_preferences_save_writes_only_changed_fields_in_mm():
    manager, defaults, options = make_manager()
    options.load_project({'units': 'IN'})
    before = deepcopy(dict(defaults))
    manager.defaults_write_form()
    field = manager.defaults_form_fields['global_gridx']
    field.set_value(0.0039)
    manager.defaults_read_form()
    assert defaults['global_gridx'] == pytest.approx(0.0039 * 25.4, rel=1e-12)
    assert all(defaults[key] == value for key, value in before.items() if key != 'global_gridx')
    manager.defaults_write_form()
    assert field.get_value() == pytest.approx(0.0039, rel=1e-12)


def test_pending_preferences_edits_survive_a_units_switch(subtests, pref_app):
    from appHandlers.appUnits import refresh_unit_views

    manager, defaults, mm = make_manager()
    inch = AppOptions(version='test', baseline=defaults, defaults=defaults)
    film_mode = 'tools_film_scale_type'
    film_x = 'tools_film_scale_x_entry'
    mill_z = 'tools_mill_toolchangez'
    inch.load_project({'units': 'IN', film_mode: 1, mill_z: 1.0})
    mm[film_mode] = 0
    app = manager.ui.app
    app.ui = manager.ui
    app.inform = FakeSignal()
    app.preferencesUiManager = manager
    grid = manager.defaults_form_fields['global_gridx']
    cut = manager.defaults_form_fields['tools_cutout_z'] = Field()
    z = manager.defaults_form_fields[mill_z] = LockField()
    scale = manager.defaults_form_fields[film_x] = Field()
    manager.defaults_form_fields[film_mode] = Field()
    manager.set_locked({mill_z: 'Profile'}, {mill_z: 10.0})
    manager.defaults_write_form()
    grid.set_value(2.0)
    cut.set_value(-1.0)
    scale.set_value(2.54)
    app.options = inch
    refresh_unit_views(app)
    assert grid.get_value() == 2.0
    assert cut.get_value() == -1.0
    manager.defaults_read_form()
    assert defaults['global_gridx'] == 2.0
    assert inch['tools_cutout_z'] == pytest.approx(-1.0 / 25.4, rel=1e-12)
    assert defaults['tools_cutout_z'] == -1.0
    assert mm['tools_cutout_z'] != -1.0

    # The scale was shown as a length, although the destination used a ratio.
    with subtests.test('Film length edit'):
        assert inch[film_x] == pytest.approx(0.1, rel=1e-12)
        assert defaults[film_x] == 2.54
        assert inch[film_mode] == defaults[film_mode] == 0
        assert mm[film_x] != 2.54

    # Unlock on the retained MM form. A reload is not an edit.
    with subtests.test('profile unlock'):
        old_z = defaults[mill_z]
        manager.set_locked({})
        manager.defaults_read_form()
        assert (z.get_value(), inch[mill_z], defaults[mill_z]) == (25.4, 1.0, old_z)
        z.set_value(50.8)
        manager.set_locked({mill_z: 'Profile'}, {mill_z: 10.0})
        assert manager.has_pending_edits()
        manager.defaults_read_form()
        assert inch[mill_z] == 1.0
        manager.set_locked({})
        manager.defaults_read_form()
        assert inch[mill_z] == 50.8 * (1 / 25.4)
        assert defaults[mill_z] == 50.8

    film_y = 'tools_film_scale_y_entry'
    exact_y = 3.123456789
    for project_mode, default_mode, explicit in ((1, 0, False), (0, 1, False), (0, 0, False), (0, 1, True)):
        with subtests.test(project_mode=project_mode, default_mode=default_mode, explicit=explicit):
            manager, defaults, mm = make_manager()
            defaults.update({film_mode: default_mode, film_y: 1.2})
            mm[film_mode], mm[film_y] = 0, exact_y
            inch.load_project({'units': 'IN', film_mode: project_mode, film_y: 1.3})
            manager.defaults_form_fields.update({film_mode: Field(), film_x: Field(), film_y: RoundedField()})
            manager.defaults_write_form()
            manager.ui.app.options = inch
            if explicit:
                manager.defaults_form_fields[film_mode].set_value(1)
            else:
                manager.defaults_form_fields[film_x].set_value(2.54)
            manager.defaults_read_form()
            mode = int(explicit)
            assert inch[film_mode] == defaults[film_mode] == mode
            assert inch[film_y] == (exact_y if explicit else exact_y * (1 / 25.4) if project_mode else 1.3)
            assert defaults[film_y] == (exact_y if default_mode != mode else 1.2)

    with subtests.test('Apply with profile still locked'):
        manager = pref_app.preferencesUiManager
        mm = pref_app.options
        mm.load_project({'units': 'MM'})
        inch = AppOptions(version='test', defaults=pref_app.defaults)
        inch.load_project({'units': 'IN', mill_z: 1.0})
        z = manager.defaults_form_fields[mill_z]
        manager.defaults_write_form()
        z.set_value(50.8123)
        draft = z.get_value()
        manager.set_locked({mill_z: 'Profile'}, {mill_z: 10.0})
        pref_app.options = inch
        refresh_unit_views(pref_app)
        window = pref_app.ui.preferences_window
        window.apply_button.click()
        assert not z.isEnabled()
        assert z.get_value() == 10.0
        assert inch[mill_z] == 1.0
        manager.set_locked({})
        window.apply_button.click()
        assert inch[mill_z] == draft * (1 / 25.4)
        assert pref_app.defaults[mill_z] == draft
        pref_app.options = mm


def test_restore_defaults_drops_a_locked_draft(pref_app):
    manager = pref_app.preferencesUiManager
    key = 'tools_mill_toolchangez'
    z = manager.defaults_form_fields[key]
    manager.defaults_write_form()
    factory = AppDefaults(beta=False)[key]
    z.set_value(50.8123)
    manager.set_locked({key: 'Profile'}, {key: 10.0})
    manager.defaults_read_form()
    manager.on_restore_defaults_preferences()
    manager.set_locked({})
    manager.defaults_read_form()
    assert z.get_value() == factory
    assert pref_app.defaults[key] == factory


def test_new_project_reset_keeps_a_pending_draft_and_refreshes_a_clean_form(subtests):
    from appHandlers.appLifecycle import AppLifecycle

    key = 'tools_cutout_z'
    manager, defaults, options = make_manager()
    field = manager.defaults_form_fields[key] = Field()
    options['units'] = 'MM'
    options['global_default_units'] = 'IN'
    manager.defaults_write_form()
    field.set_value(-1.0)
    assert manager.has_pending_edits()
    app = SimpleNamespace(options=options, preferencesUiManager=manager, log=Mock())
    AppLifecycle.on_defaults2options(SimpleNamespace(options=options, app=app))
    assert field.get_value() == -1.0
    assert options['units'] == 'IN'
    manager.defaults_read_form()
    assert options[key] == pytest.approx(-1.0 / 25.4, rel=1e-12)
    assert defaults[key] == pytest.approx(-1.0, rel=1e-12)

    # a clean form still follows the new project's units
    manager, defaults, options = make_manager()
    field = manager.defaults_form_fields[key] = Field()
    options['units'] = 'MM'
    options['global_default_units'] = 'IN'
    manager.defaults_write_form()
    assert not manager.has_pending_edits()
    app = SimpleNamespace(options=options, preferencesUiManager=manager, log=Mock())
    AppLifecycle.on_defaults2options(SimpleNamespace(options=options, app=app))
    assert options['units'] == 'IN'
    assert field.get_value() == pytest.approx(options[key], rel=1e-12)
    assert not manager.has_pending_edits()


    for route in ('switch', 'load'):
        with subtests.test(same_unit_route=route):
            _check_same_unit_form_refresh(route)


def _check_same_unit_form_refresh(route):
    from appGUI.GUIElements import FCEntry2
    from appHandlers.appIO import appIO
    from appHandlers.appProjects import ProjectManager

    manager, defaults, options = make_manager()
    key = 'tools_cutout_z'
    field = manager.defaults_form_fields[key] = Field()
    options['units'] = 'MM'
    manager.defaults_write_form()
    app = SimpleNamespace(options=options, preferencesUiManager=manager, app_units='MM', ui=SimpleNamespace(),
                          inform=FakeSignal())
    handler = SimpleNamespace(app=app, inform=app.inform)
    refresh = ProjectManager._follow_units if route == 'switch' else appIO._apply_units
    entry = app.ui.grid_gap_x_entry = FCEntry2()
    entry.setText('0.25')
    before = field.get_value()
    options.load_project({'units': 'MM', key: -3.0})
    refresh(handler)
    assert entry.text() == '0.25'
    assert field.get_value() == before
    options.load_project({'units': 'IN', key: -3.0})
    refresh(handler)
    assert float(entry.text()) == pytest.approx(defaults['global_gridx'] / 25.4)
    assert field.get_value() == -3.0
    field.set_value(-4.0)
    options.load_project({'units': 'MM', key: -5.0})
    refresh(handler)
    assert field.get_value() == -4.0
    assert manager.has_pending_edits()


def test_factory_probe_keeps_the_film_fullprecision_sibling(pref_app):
    from appHandlers.appUnits import refresh_unit_views

    manager = pref_app.preferencesUiManager
    window = pref_app.ui.preferences_window
    mm = pref_app.options
    film_mode = 'tools_film_scale_type'
    film_y = 'tools_film_scale_y_entry'
    exact_y = 3.123456789
    mm['units'] = 'MM'
    manager.defaults_write_form()
    assert not manager.has_pending_edits()
    inch = AppOptions(version='test', baseline=pref_app.defaults, defaults=pref_app.defaults)
    inch.load_project({'units': 'IN', film_mode: 0, film_y: exact_y})
    pref_app.options = inch
    refresh_unit_views(pref_app)
    window.probe_factory_values()
    assert not manager.has_pending_edits()
    manager.defaults_form_fields[film_mode].set_value(1)     # Length -> Factor; Y untouched and unlocked
    manager.defaults_read_form()
    assert inch[film_y] == pytest.approx(exact_y, rel=1e-12)
    assert pref_app.defaults[film_y] == pytest.approx(exact_y, rel=1e-12)
    pref_app.options = mm


def make_manager():
    defaults = AppDefaults(beta=False)
    options = AppOptions(version='test', baseline=defaults, defaults=defaults)
    manager = PreferencesUIManager.__new__(PreferencesUIManager)
    QtCore.QObject.__init__(manager)
    manager.defaults = defaults
    manager.ui = SimpleNamespace(app=SimpleNamespace(options=options, log=Mock()))
    manager.preferences_changed_flag = False
    manager.defaults_form_fields = {
        'gerber_bboxmargin': Field(), 'gerber_bboxrounded': Field(), 'global_gridx': Field()}
    return manager, defaults, options


class TestPreferencesProjectKeys(unittest.TestCase):
    def test_sparse_inch_project_displays_loaded_metric_preferences(self):
        manager, defaults, _ = make_manager()
        manager.ui.app.options = {'units': 'IN', 'gerber_bboxrounded': False, 'global_gridx': 100.0}
        defaults['gerber_bboxmargin'] = 25.4
        defaults['gerber_bboxrounded'] = True
        defaults['global_gridx'] = 12.7
        manager.defaults_write_form()
        fields = manager.defaults_form_fields
        self.assertAlmostEqual(fields['gerber_bboxmargin'].value, 1.0)
        self.assertIs(fields['gerber_bboxrounded'].value, False)
        self.assertAlmostEqual(fields['global_gridx'].value, 0.5)

    def test_read_form_writes_only_changed_project_keys(self):
        manager, defaults, options = make_manager()
        defaults['gerber_bboxmargin'] = 0.1
        defaults['gerber_bboxrounded'] = False
        options['gerber_bboxmargin'] = 0.5
        options['gerber_bboxrounded'] = True
        fields = manager.defaults_form_fields
        fields['gerber_bboxmargin'].value = 0.7
        fields['gerber_bboxrounded'].value = True
        fields['global_gridx'].value = 2.5
        manager.defaults_read_form()
        self.assertEqual(options['gerber_bboxmargin'], 0.7)
        self.assertEqual(defaults['gerber_bboxmargin'], 0.7)
        self.assertIs(options['gerber_bboxrounded'], True)
        self.assertIs(defaults['gerber_bboxrounded'], False)
        self.assertEqual(defaults['global_gridx'], 2.5)


class LockField(Field):
    def __init__(self, value=None):
        super().__init__(value)
        self.enabled, self.tip = True, 'own tip'

    def setEnabled(self, enabled):
        self.enabled = enabled

    def setToolTip(self, tip):
        self.tip = tip

    def toolTip(self):
        return self.tip


class TestPreferencesMachineProfileLock(unittest.TestCase):
    def _manager(self):
        manager, defaults, options = make_manager()
        manager.defaults_form_fields = {'tools_mill_endz': LockField(), 'tools_mill_cutz': LockField()}
        for storage in (defaults, options):
            storage['tools_mill_endz'] = 1.0
            storage['tools_mill_cutz'] = -0.1
        manager.defaults_write_form()
        return manager, defaults

    def test_locked_key_shows_profile_value_and_is_not_saved(self):
        manager, defaults = self._manager()
        field = manager.defaults_form_fields['tools_mill_endz']
        manager.set_locked({'tools_mill_endz': 'Set by machine profile "B"'}, {'tools_mill_endz': 9.0})
        assert field.value == 9.0 and not field.enabled and field.tip == 'Set by machine profile "B"'
        manager.defaults_form_fields['tools_mill_cutz'].value = -0.5
        manager.defaults_read_form()
        assert defaults['tools_mill_endz'] == 1.0 and defaults['tools_mill_cutz'] == -0.5
        manager.defaults_write_form()       # a reload of the form keeps the profile value
        assert field.value == 9.0

    def test_unlock_restores_the_stored_value(self):
        manager, defaults = self._manager()
        field = manager.defaults_form_fields['tools_mill_endz']
        manager.set_locked({'tools_mill_endz': 'note'}, {'tools_mill_endz': 9.0})
        manager.set_locked({})
        assert field.value == 1.0 and field.enabled and field.tip == 'own tip'
        field.value = 2.0
        manager.defaults_read_form()
        assert defaults['tools_mill_endz'] == 2.0


class TestPreferencesColors(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_save_keeps_the_alpha_of_a_colour(self):
        manager, defaults, _options = make_manager()
        defaults['gerber_plot_fill'] = '#BBF26880'
        manager.defaults_form_fields = {
            'gerber_plot_fill': Field('#FF0000'), 'excellon_plot_fill': Field('#FF00'),
            'global_sel_line': Field('#00FF0040'), 'global_draw_color': Field('#FF0000')}
        manager.defaults_read_form()
        self.assertEqual(defaults['gerber_plot_fill'], '#FF000080')
        self.assertEqual(defaults['excellon_plot_fill'], defaults.factory_defaults['excellon_plot_fill'])
        self.assertEqual(defaults['global_sel_line'], '#00FF0040')
        self.assertEqual(defaults['global_draw_color'], '#FF0000')

class TestExcellonPreferences(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

# ------------------------------------------------------------------------------------------------------------------
# The Preferences window: the real forms of MainGUI, the real PreferencesUIManager, opened as the menu opens it
# ------------------------------------------------------------------------------------------------------------------

@pytest.fixture(scope='module')
def _pref_env(tmp_path_factory):
    """One real MainGUI (1.7 s to build) for the module; pref_app puts it back to the factory state for each test."""
    from appGUI.MainGUI import MainGUI
    from appHandlers.appUIActions import AppUIActions
    tmp_path = tmp_path_factory.mktemp('prefs')
    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    defaults = AppDefaults(beta=False)
    app = MagicMock(decimals=4, resource_location='assets/resources', data_path=str(tmp_path))
    app.defaults = defaults
    app.options = AppOptions(version='test', baseline=defaults, defaults=defaults)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(OptionsGroupUI, 'app', app)
    ui = MainGUI(app)
    app.ui = ui
    app.preferencesUiManager = PreferencesUIManager(defaults, str(tmp_path), ui, MagicMock(), app.options)
    app.ui_actions = AppUIActions(app)
    app.on_preferences = app.ui_actions.on_preferences
    app.on_toggle_preferences = app.ui_actions.on_toggle_preferences
    factory = deepcopy(dict(defaults))
    yield app, factory
    if ui.preferences_window is not None:
        ui.preferences_window.close_quietly()
    # a full MainGUI left to the interpreter exit crashes the process
    ui.close()
    ui.deleteLater()
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete.value)
    qapp.processEvents()
    monkeypatch.undo()


@pytest.fixture
def pref_app(_pref_env):
    """An App mock with a real MainGUI and PreferencesUIManager; yields it with the Preferences window open."""
    from appGUI import shortcuts
    app, factory = _pref_env
    ui = app.ui
    if ui.preferences_window is not None:
        ui.preferences_window.close_quietly()
    shortcuts.registry().reset_all()
    app.defaults.update(deepcopy(factory))
    app.options.update(deepcopy(factory))
    manager = app.preferencesUiManager
    manager.defaults_write_form()
    manager.preferences_changed_flag = False
    app.on_preferences()
    yield app
    if ui.preferences_window is not None:
        ui.preferences_window.close_quietly()
    shortcuts.registry().reset_all()


def answer_save_question(monkeypatch, answer, module='appGUI.preferences.PreferencesUIManager'):
    """Answer the question of the module (default: 'Save Preferences') with 'Yes' or 'No'; returns the mock dialog."""
    module = importlib.import_module(module)
    dialog = MagicMock()
    yes, no = object(), object()
    dialog.addButton.side_effect = [yes, no]
    dialog.clickedButton.return_value = yes if answer == 'Yes' else no
    monkeypatch.setattr(module, 'FCMessageBox', lambda **kwargs: dialog)
    return dialog


def test_every_key_writes_and_reads_its_widget_through_the_window(pref_app):
    window = pref_app.ui.preferences_window
    manager = pref_app.preferencesUiManager
    for page in window.pages:
        window.show_page(page)
        assert window.stack.currentWidget().isAncestorOf(page.group)
    fields = manager.defaults_form_fields
    assert len(fields) > 600
    assert [key for key, field in fields.items() if window.page_of(field) is None] == []
    # the form normalizes some factory values (a tuple written as text, a combo index): write, read, then the next
    # round trip must keep every value
    manager.defaults_write_form()
    manager.defaults_read_form()
    shown = {key: deepcopy(pref_app.defaults.get(key)) for key in fields}
    for key, field in fields.items():     # the form is written by key, not by tab
        manager.defaults_write_form_field(key)
    manager.defaults_read_form()
    assert {key: pref_app.defaults.get(key) for key in fields} == shown


def test_close_asks_to_save_an_edit_and_cancel_discards_it(pref_app, monkeypatch):
    window = pref_app.ui.preferences_window
    manager = pref_app.preferencesUiManager
    cutz = pref_app.ui.plugin_pref_form.tools_drill_group.cutz_entry
    factory = pref_app.defaults['tools_drill_cutz']

    cutz.set_value(-2.5)        # an edit: valueChanged marks the Preferences as edited
    assert manager.preferences_changed_flag
    dialog = answer_save_question(monkeypatch, 'No')
    window.close()
    dialog.exec.assert_called_once()
    assert not window.isVisible()
    assert pref_app.defaults['tools_drill_cutz'] == factory

    pref_app.on_preferences()
    assert cutz.get_value() == factory
    cutz.set_value(-2.5)
    window.cancel_button.click()
    assert not window.isVisible()
    assert pref_app.defaults['tools_drill_cutz'] == factory
    pref_app.on_preferences()
    assert cutz.get_value() == factory


def test_cncjob_sparse_annotations_can_be_applied_saved_and_reset(pref_app):
    window = pref_app.ui.preferences_window
    group = pref_app.ui.cncjob_pref_form.cncjob_adv_opt_group
    checkbox = group.sparse_annotations_cb
    key = 'cncjob_sparse_annotations'
    assert checkbox.text() == 'Sparse Annotations'
    assert checkbox.isChecked()
    checkbox.setChecked(False)
    window.apply_button.click()
    assert pref_app.options[key] is False

    window.save_button.click()
    saved = AppDefaults()
    saved.load(os.path.join(pref_app.data_path, AppDefaults.defaults_filename), FakeSignal())
    assert saved[key] is False
    pref_app.on_preferences()
    assert not checkbox.isChecked()

    window.show_page(window.page_of(group))
    window.reset_page_button.click()
    assert checkbox.isChecked()


def test_keyboard_shortcuts_page_reports_a_key_in_use_before_it_is_assigned(pref_app, tmp_path):
    from PyQt6.QtTest import QTest
    from appGUI import shortcuts
    registry = shortcuts.registry()
    window = pref_app.ui.preferences_window
    editor = pref_app.ui.general_pref_form.general_shortcuts_group.shortcuts_editor
    page = window.page_of(editor)
    assert (page.section, page.name) == ('Application', 'Keyboard Shortcuts')
    window.show_page(page)
    try:
        # search by name and by key
        editor.search_entry.setText('new gerber')
        assert editor.visible_ids() == ['app.new_gerber']
        editor.search_entry.clear()
        QTest.keyClick(editor.find_key_entry, QtCore.Qt.Key.Key_S, QtCore.Qt.KeyboardModifier.ControlModifier)
        assert {'app.save_project', 'geo_editor.exit', 'grb_editor.exit'} <= set(editor.visible_ids())
        assert all(registry.key(aid) == 'Ctrl+S' for aid in editor.visible_ids())
        editor.find_key_entry.clear()

        # Ctrl+S for New Gerber: the modifier combo box and the key field; it is reported, not assigned
        editor.select('app.new_gerber')
        editor.modifier_combo.setCurrentIndex(editor.modifier_combo.findData('Ctrl'))
        QTest.keyClick(editor.key_entry, QtCore.Qt.Key.Key_S)
        assert not editor.assign()
        assert 'Ctrl+S' in editor.conflict_text() and 'Save Project' in editor.conflict_text()
        assert editor.get_value() == {}
        editor.cancel()

        # a free key is assigned; the page and its row are marked, the factory key is shown
        QTest.keyClick(editor.key_entry, QtCore.Qt.Key.Key_B,
                       QtCore.Qt.KeyboardModifier.ControlModifier | QtCore.Qt.KeyboardModifier.ShiftModifier)
        assert editor.modifier_combo.currentData() == 'Ctrl+Shift'
        assert editor.assign()
        window.refresh_markers()
        assert window.changed_keys(page) == ['global_shortcuts'] and not page.item.icon(1).isNull()
        assert window.marker_rows(page) == []       # the row of the table is marked, not the whole page
        row = editor.rows['app.new_gerber']
        assert not editor.table.item(row, editor.COLUMN_COMMAND).icon().isNull()

        # "Assign it here and clear the other"
        editor.select('app.jump')
        assert not editor.request('app.jump', 'Ctrl+Shift+B')
        editor.confirm()
        assert editor.get_value() == {'app.jump': 'Ctrl+Shift+B', 'app.new_gerber': ''}

        # reset one, export, reset all, import
        editor.reset('app.new_gerber')
        assert editor.get_value() == {'app.jump': 'Ctrl+Shift+B'}
        path = str(tmp_path / 'keys.json')
        assert editor.export_file(path)
        editor.reset_all()
        assert editor.get_value() == {}
        assert editor.import_file(path)
        assert editor.get_value() == {'app.jump': 'Ctrl+Shift+B'}

        # the keys work after Apply; the F3 list and the menu show the new key
        assert registry.key('app.jump') == 'J'
        pref_app.preferencesUiManager.on_save_button(save_to_file=False)
        assert registry.key('app.jump') == 'Ctrl+Shift+B'
        assert 'Ctrl+Shift+B' in pref_app.ui.shortcuts_tab.sh_app.toPlainText()
        assert pref_app.ui.menueditjump.text().endswith('\tCtrl+Shift+B')

        # the fine zoom: the key is the wheel and only its modifiers change; Shift+Wheel pans, the plain wheel zooms
        assert 'Alt+Wheel' in pref_app.ui.shortcuts_tab.sh_app.toPlainText()
        editor.select('app.fine_zoom')
        assert editor.key_entry.sequence == 'Wheel' and not editor.key_entry.isEnabled()
        for taken in ('Shift', ''):
            editor.modifier_combo.setCurrentIndex(editor.modifier_combo.findData(taken))
            assert not editor.assign() and not editor.replace_button.isVisibleTo(editor)
            editor.cancel()
        editor.modifier_combo.setCurrentIndex(editor.modifier_combo.findData('Ctrl+Alt'))
        assert editor.assign()
        pref_app.preferencesUiManager.on_save_button(save_to_file=False)
        assert shortcuts.wheel_modifiers('app.fine_zoom') == {'Control', 'Alt'}
        assert 'Ctrl+Alt+Wheel' in pref_app.ui.shortcuts_tab.sh_app.toPlainText()

        # Reset must ask before taking a factory key that was assigned to another command.
        editor.reset_all()
        assert not editor.request('app.jump', 'B')
        editor.confirm()
        editor.reset('app.new_gerber')
        assert editor.get_value() == {'app.jump': 'B', 'app.new_gerber': ''}
        assert editor.conflict_text()
        editor.confirm()
        assert editor.get_value() == {'app.jump': ''}

        # A main-phase key must not take a fixed key used while drawing.
        assert not editor.request('geo_editor.undo', 'T')
        assert 'Corner Modes' in editor.conflict_text()
        assert not editor.replace_button.isVisibleTo(editor)
    finally:
        registry.reset_all()


@pytest.mark.parametrize('overrides', [
    {'app.jump': 'B'},
    {'app.jump': 'not a key'},
])
def test_shortcut_import_rejects_conflicts_and_invalid_keys_without_losing_edits(pref_app, tmp_path, monkeypatch,
                                                                              overrides):
    import json
    editor = pref_app.ui.general_pref_form.general_shortcuts_group.shortcuts_editor
    assert editor.request('app.jump', 'Ctrl+Shift+B')
    saved = editor.get_value()
    path = tmp_path / 'keys.json'
    path.write_text(json.dumps({'shortcuts': overrides}), encoding='utf-8')
    monkeypatch.setattr(QtWidgets.QMessageBox, 'warning', Mock())
    assert not editor.import_file(str(path))
    assert editor.get_value() == saved


def test_changed_shortcuts_survive_a_restart(tmp_path):
    from appGUI import shortcuts
    registry = shortcuts.registry()
    defaults = AppDefaults(beta=False)
    assert defaults['global_shortcuts'] == {}       # factory: every action has its factory key
    # only the changed keys are saved; an id that no longer exists is ignored
    defaults['global_shortcuts'] = {'app.new_gerber': 'Ctrl+Shift+B', 'app.no_such_action': 'F9'}
    path = str(tmp_path / 'current_defaults.FlatConfig')
    defaults.write(filename=path)
    restarted = AppDefaults(beta=False)
    restarted.load(filename=path, inform=Mock())
    try:
        shortcuts.apply_options(SimpleNamespace(defaults=restarted))
        assert registry.key('app.new_gerber') == 'Ctrl+Shift+B'
        assert registry.overrides() == {'app.new_gerber': 'Ctrl+Shift+B'}
    finally:
        registry.reset_all()


# ======================================================================
# merged from tests/test_factory_snapshot_atomic.py
# ======================================================================
"""Transactional-write guarantees for AppDefaults.save_factory_defaults.

Verifies that the factory snapshot is written atomically: existing bytes
survive serialization or replacement failure, temp artifacts are cleaned,
and Windows read-only mode is restored on failure.
"""

import json
import os
import stat
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from defaults import AppDefaults


OLD_VALUES = {"global_version_check": False, "obsolete_preference": True}


def _write_read_only_snapshot(path, data):
    """Write *data* as a read-only factory snapshot."""
    path.write_text(json.dumps(data))
    path.chmod(stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)


# -- dump failure with existing read-only snapshot --------------------------

class TestDumpFailurePreservesExisting:
    """If json.dump raises, the existing read-only snapshot survives intact."""

    def test_existing_bytes_survive_dump_failure(self, tmp_path):
        dest = tmp_path / "factory_defaults.FlatConfig"
        _write_read_only_snapshot(dest, OLD_VALUES)
        original_bytes = dest.read_bytes()

        with patch("defaults.json.dump", side_effect=RuntimeError("disk full")):
            AppDefaults.save_factory_defaults(str(dest), "2.0")

        assert dest.read_bytes() == original_bytes
        assert json.loads(dest.read_text()) == OLD_VALUES

# -- missing destination failure --------------------------------------------

class TestMissingDestinationFailure:
    """If no file exists and writing fails, no truncated destination is left."""

    def test_no_destination_after_dump_failure(self, tmp_path):
        dest = tmp_path / "factory_defaults.FlatConfig"

        with patch("defaults.json.dump", side_effect=RuntimeError("disk full")):
            AppDefaults.save_factory_defaults(str(dest), "2.0")

        assert not dest.exists()


# ======================================================================
# Portable mode: Save switches the settings folder, Apply does not
# ======================================================================

def _portable_app(pref_app, tmp_path, monkeypatch, portable):
    config_dir = _portable_root(tmp_path, monkeypatch, 'portable=%s\n' % bool(portable))
    appdata = tmp_path / 'AppData' / 'FlatCAM'
    appdata.mkdir(parents=True)
    manager = pref_app.preferencesUiManager
    session_path = config_dir if portable else appdata
    monkeypatch.setattr(manager, 'data_path', str(session_path))
    monkeypatch.setattr(pref_app, 'data_path', str(session_path))
    pref_app.defaults['global_portable'] = portable
    pref_app.defaults.current_defaults['global_portable'] = portable
    manager.defaults_write_form()
    return config_dir, appdata, manager, manager.ui.general_pref_form.general_app_group.portability_cb


def _emitted(manager):
    return [str(call.args[0]) for call in manager.inform.emit.call_args_list if call.args]


def _save(pref_app, portable=None):
    """Save in the window (a Save closed it, so it opens again first), with the portable checkbox set."""
    pref_app.on_preferences()
    if portable is not None:
        pref_app.ui.general_pref_form.general_app_group.portability_cb.set_value(portable)
    pref_app.ui.preferences_window.save_button.click()


def _failing_copy(monkeypatch):
    monkeypatch.setattr('appGUI.preferences.PreferencesUIManager.copy_newer', Mock(side_effect=OSError('copy failed')))


def _fail_recovery_save(manager, monkeypatch):
    """The second save (the one that puts the old portable value back) fails."""
    real_save = manager.save_defaults
    calls = []

    def save(*args, **kwargs):
        calls.append(args)
        return False if len(calls) == 2 else real_save(*args, **kwargs)

    monkeypatch.setattr(manager, 'save_defaults', save)


def test_enabling_portable_copies_the_data_and_later_saves_stay_portable(pref_app, tmp_path, monkeypatch):
    config_dir, appdata, manager, checkbox = _portable_app(pref_app, tmp_path, monkeypatch, False)
    (appdata / 'board.xyz').write_text('board')
    (appdata / 'log.txt').write_text('log')

    _save(pref_app, True)

    assert (config_dir / 'board.xyz').read_text() == 'board'
    assert not (config_dir / 'log.txt').exists()
    assert DataPath.is_portable() is True
    assert manager.data_path == pref_app.data_path == str(config_dir)
    assert pref_app.defaults['global_portable'] is True
    old_file = appdata / AppDefaults.defaults_filename
    assert old_file.exists()
    old_file.unlink()

    _save(pref_app)

    assert (config_dir / AppDefaults.defaults_filename).exists()
    assert not old_file.exists()


def test_a_newer_portable_database_defers_the_switch_to_the_restart_and_the_request_stays_on(
        pref_app, tmp_path, monkeypatch):
    config_dir, appdata, manager, checkbox = _portable_app(pref_app, tmp_path, monkeypatch, False)
    (config_dir / 'tools.sqlite3').write_text('newer')
    os.utime(config_dir / 'tools.sqlite3', (3000, 3000))
    (appdata / 'tools.sqlite3').write_text('older')
    os.utime(appdata / 'tools.sqlite3', (1000, 1000))

    _save(pref_app, True)
    _save(pref_app)     # the second save uses the old folder for the session but keeps the request

    assert DataPath.is_portable() is True
    assert manager.data_path == pref_app.data_path == str(appdata)
    assert (config_dir / 'tools.sqlite3').read_text() == 'newer'
    assert DataPath.default_data_path() == str(config_dir)      # the next start uses the portable folder


def test_disabling_portable_keeps_the_session_folder_and_uses_appdata_next_start(pref_app, tmp_path, monkeypatch):
    config_dir, appdata, manager, checkbox = _portable_app(pref_app, tmp_path, monkeypatch, True)
    (config_dir / 'board.xyz').write_text('board')
    monkeypatch.setenv('APPDATA', str(tmp_path / 'roaming'))

    _save(pref_app, False)

    assert DataPath.is_portable() is False
    assert manager.data_path == pref_app.data_path == str(config_dir)
    assert list(appdata.iterdir()) == [] and not (tmp_path / 'roaming').exists()     # nothing is copied back
    assert DataPath.default_data_path() == str(tmp_path / 'roaming' / 'FlatCAM')

    # on again before the restart: the folder in use is the portable one already
    manager.inform.reset_mock()
    _save(pref_app, True)

    assert DataPath.is_portable() is True
    assert manager.data_path == str(config_dir)
    assert not any(message.startswith('[ERROR') for message in _emitted(manager))


def test_apply_does_not_change_portable_mode_or_folder(pref_app, tmp_path, monkeypatch):
    config_dir, appdata, manager, checkbox = _portable_app(pref_app, tmp_path, monkeypatch, False)
    checkbox.set_value(True)

    manager.on_save_button(save_to_file=False)

    assert DataPath.is_portable() is False
    assert manager.data_path == pref_app.data_path == str(appdata)
    assert not (config_dir / AppDefaults.defaults_filename).exists()


@pytest.mark.parametrize('failure', ['copy', 'flag'])
def test_a_failed_switch_restores_the_old_portable_state(pref_app, tmp_path, monkeypatch, failure):
    config_dir, appdata, manager, checkbox = _portable_app(pref_app, tmp_path, monkeypatch, False)
    checkbox.set_value(True)
    if failure == 'copy':
        _failing_copy(monkeypatch)
    else:
        monkeypatch.setattr('appGUI.preferences.PreferencesUIManager.set_portable',
                            Mock(side_effect=OSError('flag failed')))

    pref_app.ui.preferences_window.save_button.click()

    assert DataPath.is_portable() is False
    assert manager.data_path == pref_app.data_path == str(appdata)
    assert checkbox.get_value() is False
    assert pref_app.defaults['global_portable'] is False
    assert pref_app.defaults.current_defaults['global_portable'] is False
    saved = AppDefaults(beta=False)
    saved.load(str(appdata / AppDefaults.defaults_filename), FakeSignal())
    assert saved['global_portable'] is False
    assert any(failure in message for message in _emitted(manager))


def _failed_switch_with_open_window(pref_app, tmp_path, monkeypatch, recovery_saved, main_visible=True):
    """Save with a failing portable switch and answer Yes when the closing window asks to save."""
    config_dir, appdata, manager, checkbox = _portable_app(pref_app, tmp_path, monkeypatch, False)
    checkbox.set_value(True)
    _failing_copy(monkeypatch)
    if not recovery_saved:
        _fail_recovery_save(manager, monkeypatch)
    answer_save_question(monkeypatch, 'Yes')
    window = pref_app.ui.preferences_window
    pref_app.ui.setVisible(main_visible)
    window.close()
    return manager, window


def test_closing_after_a_failed_switch_keeps_the_window_open_and_working(pref_app, tmp_path, monkeypatch):
    manager, window = _failed_switch_with_open_window(pref_app, tmp_path, monkeypatch, True)

    assert window.isVisible()
    assert pref_app.ui.pref_status_label.styleSheet()       # the status bar icon is still highlighted
    manager.ui.plugin_pref_form.tools_drill_group.cutz_entry.set_value(-2.5)
    assert manager.preferences_changed_flag is True         # the edits are tracked again
    pref_app.prepare_update_files.reset_mock()
    manager.ui.general_pref_form.general_app_group.prepare_update_files_btn.click()
    pref_app.prepare_update_files.assert_called_once()      # and the signals are connected once


def test_a_quit_is_not_cancelled_by_the_preferences_window_after_a_failed_switch(pref_app, tmp_path, monkeypatch):
    # quit_application hides the main window first; one ignored close event would cancel QApplication.quit()
    manager, window = _failed_switch_with_open_window(pref_app, tmp_path, monkeypatch, True, main_visible=False)

    assert not window.isVisible()
    assert not pref_app.ui.pref_status_label.styleSheet()


@pytest.mark.parametrize('recovery_saved', [True, False], ids=['recovery-saved', 'recovery-failed'])
def test_the_user_is_never_trapped_in_the_window_after_a_failed_switch(
        pref_app, tmp_path, monkeypatch, recovery_saved):
    manager, window = _failed_switch_with_open_window(pref_app, tmp_path, monkeypatch, recovery_saved)
    assert window.isVisible()
    assert manager.preferences_changed_flag is (not recovery_saved)
    dialog = answer_save_question(monkeypatch, 'No')

    window.close()

    assert not window.isVisible()
    # a saved recovery leaves nothing to ask; a failed one asks again and No lets the user go
    assert dialog.exec.called is (not recovery_saved)


@pytest.mark.parametrize('restart, recovery_saved', [(False, True), (True, True), (True, False)],
                         ids=['no-restart', 'restart', 'restart-recovery-failed'])
def test_a_failed_switch_still_saves_the_font_sizes_and_shows_the_error_before_a_restart(
        pref_app, tmp_path, monkeypatch, restart, recovery_saved):
    config_dir, appdata, manager, checkbox = _portable_app(pref_app, tmp_path, monkeypatch, False)
    stored = _fake_settings(monkeypatch)
    checkbox.set_value(True)
    dark_canvas = manager.ui.general_pref_form.general_gui_group.dark_canvas_cb
    if restart:
        dark_canvas.set_value(not dark_canvas.get_value())
    _failing_copy(monkeypatch)
    if not recovery_saved:
        _fail_recovery_save(manager, monkeypatch)
    order = []
    boxes = []

    def make_box(**kwargs):
        box = MagicMock()
        box.clickedButton.side_effect = lambda: box.addButton.return_value     # every question is answered Yes
        box.exec.side_effect = lambda: order.append('box')
        boxes.append(box)
        return box

    monkeypatch.setattr('appGUI.preferences.PreferencesUIManager.FCMessageBox', make_box)
    pref_app.on_app_restart.side_effect = lambda: order.append('restart')
    window = pref_app.ui.preferences_window

    window.save_button.click()

    assert 'notebook_font_size' in stored
    if not restart:
        assert order == [] and window.isVisible()
        return
    # the question about the restart, then the error, then the restart
    assert order == ['box', 'box', 'restart']
    text = boxes[-1].setInformativeText.call_args.args[0]
    assert 'copy failed' in text
    assert ('restored' in text) is (not recovery_saved)


def test_portable_startup_flag_comes_from_the_configuration_file(tmp_path, monkeypatch):
    _portable_root(tmp_path, monkeypatch, 'portable=True\n')
    defaults = AppDefaults(beta=False)
    defaults['global_portable'] = False
    defaults.current_defaults['global_portable'] = False
    app = SimpleNamespace(defaults=defaults, ui=SimpleNamespace(general_pref_form=SimpleNamespace(
        general_app_group=SimpleNamespace(portability_cb=Mock()))))

    appMain.App._apply_portable_startup_state(app)

    assert defaults['global_portable'] is True
    assert defaults.current_defaults['global_portable'] is True


def test_environment_override_disables_the_portable_checkbox(tmp_path, monkeypatch):
    _portable_root(tmp_path, monkeypatch, 'portable=True\n')
    monkeypatch.setenv(DataPath.DATA_PATH_ENV, str(tmp_path / 'override'))
    checkbox = Mock()
    app = SimpleNamespace(defaults=AppDefaults(beta=False), ui=SimpleNamespace(general_pref_form=SimpleNamespace(
        general_app_group=SimpleNamespace(portability_cb=checkbox))))

    appMain.App._apply_portable_startup_state(app)

    checkbox.setEnabled.assert_called_once_with(False)


def test_startup_uses_the_portable_config_folder_without_writing_the_workspace(tmp_path, monkeypatch):
    from tests.test_startup import SetupStub

    expected = _portable_root(tmp_path, monkeypatch, 'portable=True\n')
    monkeypatch.setenv('APPDATA', str(tmp_path / 'roaming'))
    monkeypatch.setattr(appMain, 'InstanceServer', MagicMock())
    workspace_config = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                    'config', 'configuration.txt')
    before = open(workspace_config, 'rb').read() if os.path.exists(workspace_config) else None

    app = SetupStub()
    appMain.App._setup_paths_and_config(app)

    assert app.data_path == str(expected)
    assert not (tmp_path / 'roaming').exists()
    assert (open(workspace_config, 'rb').read() if os.path.exists(workspace_config) else None) == before


def test_closing_with_yes_keeps_the_result_of_the_save(pref_app, tmp_path, monkeypatch):
    config_dir, appdata, manager, checkbox = _portable_app(pref_app, tmp_path, monkeypatch, False)
    pref_app.ui.plugin_pref_form.tools_drill_group.cutz_entry.set_value(-2.5)
    answer_save_question(monkeypatch, 'Yes')
    manager.inform.reset_mock()
    pref_app.ui.preferences_window.close()
    assert _emitted(manager)[-1] == '[success] Preferences saved.'

    # the portable message of the switch is not covered by a second "saved" message
    pref_app.on_preferences()
    checkbox.set_value(True)
    answer_save_question(monkeypatch, 'Yes')
    manager.inform.reset_mock()
    pref_app.ui.preferences_window.close()
    assert 'Portable is on' in _emitted(manager)[-1]


def _fake_settings(monkeypatch):
    """Keep the QSettings of the tests out of the registry; returns the dict of the stored values."""
    stored = {}

    class FakeSettings:
        def __init__(self, *args):
            pass

        def contains(self, key):
            return False

        def value(self, key, default=None, type=None):
            return default

        def setValue(self, key, value):
            stored[key] = value

    monkeypatch.setattr(QtCore, 'QSettings', FakeSettings)
    monkeypatch.setattr('appGUI.preferences.PreferencesUIManager.QSettings', FakeSettings)
    return stored


def test_import_does_not_take_the_portable_choice_from_the_file(tmp_path, monkeypatch):
    from appHandlers.appIO import appIO

    defaults = AppDefaults(beta=False)
    options = AppOptions(version='test', baseline=defaults, defaults=defaults)
    shown = []
    manager = Mock()
    manager.has_pending_edits.return_value = False
    manager.defaults_write_form.side_effect = lambda: shown.append(defaults['global_portable'])
    app = SimpleNamespace(defaults=defaults, preferencesUiManager=manager, data_path=str(tmp_path))
    handler = SimpleNamespace(options=options, inform=Mock(), log=Mock(), app=app)
    monkeypatch.setattr('appHandlers.appIO.is_portable', lambda: False)
    config = tmp_path / 'portable.FlatConfig'
    config.write_text(json.dumps({'global_portable': True}))

    with patch('PyQt6.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(config), '')):
        appIO.on_import_preferences(handler)

    assert shown == [False]
    assert defaults['global_portable'] is False
