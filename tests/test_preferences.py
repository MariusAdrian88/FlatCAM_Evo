from __future__ import annotations




# ======================================================================
# merged from tests/test_defaults_persistence.py
# ======================================================================
"""Tests for version-independent defaults persistence and safe .get() fallbacks.

Ensure defaults dict is no longer versioned, preferences survive app
version changes, and all reads use .get() with factory-default fallbacks.
"""


import json
import io
import logging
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

from PyQt6 import QtWidgets, QtGui
from appCommon.Logging import configure_logging, flush_logging
from appHandlers.appUIActions import AppUIActions
import Bookmark as bookmark
from Bookmark import BookmarkManager
from defaults import AppDefaults, AppOptions, Excellon, Gerber, Geometry, clean_project_options, \
    is_project_key, project_options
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


def test_is_portable_reads_the_configuration_file(tmp_path, monkeypatch):
    cases = [
        ('junk=1\nportable = True\nother=keep\n', True),
        ('﻿portable=True\n', True),         # Notepad writes a byte order mark
        ('portable=False\n', False),
        (None, False),
    ]
    for index, (content, expected) in enumerate(cases):
        _portable_root(tmp_path / str(index), monkeypatch, content)

        assert DataPath.is_portable() is expected, content


def test_set_portable_keeps_the_other_configuration_lines(tmp_path, monkeypatch):
    cases = [
        (None, 'portable=True\n'),
        ('first=1\n# keep\nportable=False\nlast = value\n', 'first=1\n# keep\nportable=True\nlast = value\n'),
        ('﻿portable=False\nlast=1\n', 'portable=True\nlast=1\n'),      # one portable line, no mark
    ]
    for index, (before, after) in enumerate(cases):
        config_dir = _portable_root(tmp_path / str(index), monkeypatch, before)

        DataPath.set_portable(True)

        assert (config_dir / 'configuration.txt').read_bytes() == after.encode('utf-8'), before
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

    def test_file_is_copied_only_when_missing_or_newer(self, tmp_path):
        cases = [
            ('newer-source', 1000, 2000, 'new'),
            ('older-source', 2000, 1000, 'old'),
        ]
        for case_id, old_mtime, new_mtime, expected in cases:
            src = tmp_path / case_id / 'src'
            dst = tmp_path / case_id / 'dst'
            self._write(src / 'a.txt', 'new', new_mtime)
            dst.mkdir()
            self._write(dst / 'a.txt', 'old', old_mtime)

            assert DataPath.copy_newer(src, dst) is False, case_id
            assert (dst / 'a.txt').read_text() == expected, case_id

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

    def test_tools_database_is_replaced_only_by_a_newer_one_and_a_kept_one_is_reported(self, tmp_path):
        cases = [
            ('identical', ('same', 2000), ('same', 1000), False, 'same'),    # identical contents are not a difference
            ('newer-source', ('source', 2000), ('destination', 1000), False, 'source'),  # newer source replaces
            ('newer-destination', ('source', 2000), ('destination', 3000), True, 'destination'),  # kept
        ]
        for case_id, source, destination, retained, kept in cases:
            src = tmp_path / case_id / 'src'
            dst = tmp_path / case_id / 'dst'
            self._write(src / 'tools.sqlite3', *source)
            dst.mkdir()
            self._write(dst / 'tools.sqlite3', *destination)

            assert DataPath.copy_newer(src, dst) is retained, case_id
            assert (dst / 'tools.sqlite3').read_text() == kept, case_id


def test_convert_value_keeps_bad_strings():
    from appCommon.units_registry import convert_value

    factor = 1 / 25.4
    for value in ('', 'abc', '0.1,'):
        assert convert_value('length_list', value, factor) == value
    assert convert_value('length_list', '0.1, 0.2', factor) == f'{0.1 * factor!r}, {0.2 * factor!r}'
    assert convert_value('length_list', ' [2,  4,] ', 0.5) == ' [1,  2,] '
    assert convert_value('length', 0.1, factor) == 0.1 * factor    # a number keeps its exact float result
    point = convert_value('point', '25.4, 50.8', factor)
    assert isinstance(point, str)
    assert [float(part) for part in point.split(', ')] == pytest.approx([1.0, 2.0], rel=1e-12)
    assert convert_value('area', 645.16, factor) == pytest.approx(1.0, rel=1e-12)
    assert convert_value('fixed', 5, factor) == 5

    # the registry has the drilling and photo carve lengths, and converts text stably
    from appCommon.units_registry import convert_dimension, convert_options

    to_in, to_mm = 1 / 25.4, 25.4
    lengths = {'tools_mill_startz': 5.0, 'tools_drill_startz': 4.0, 'tools_photocarve_blur': 2.54,
               'tools_photocarve_sharpen': 25.4, 'tools_drill_job_offset_xy': '10, 10',
               'tools_drill_mirror_point': (25.4, 50.8), 'tools_drill_array_pitch': [2.54, 5.08]}
    converted = convert_options(lengths, 'MM', 'IN')
    assert converted.keys() == lengths.keys()
    assert converted['tools_mill_startz'] == 5.0 * to_in
    assert converted['tools_drill_mirror_point'] == pytest.approx((1.0, 2.0))
    assert convert_options(lengths, 'MM', 'MM') == {}
    assert convert_options({'tools_drill_startz': None, 'tools_mill_startz': ''}, 'MM', 'IN') == {}

    # Text lists and points are the same after MM -> IN -> MM.
    texts = {'tools_iso_tooldia': '0.1', 'tools_ncc_tools': '0.5', 'tools_transform_ref_point': '0, 0',
             'tools_drill_job_offset_xy': '10.0, 10.0', 'tools_mill_tooldia': '0.2, 0.4'}
    for key, text in texts.items():
        there = convert_options({key: text}, 'MM', 'IN')
        assert convert_options(there, 'IN', 'MM') == {key: text}

    # The exact conversion accepts a number stored as text and keeps the blanks.
    assert convert_dimension('k', 'length', '-1.7', to_in) == repr(-1.7 * to_in)
    assert convert_dimension('k', 'length', 0.1, to_in) == 0.1 * to_in
    # The text of a converted number is the exact float product, not a 15-digit cut of it.
    assert float(convert_dimension('k', 'length', '0.5', to_in)) == 0.5 * to_in
    # Zero keeps its text in both directions; a token written with a point keeps the point, one without stays bare.
    for kind, text in (('length', '0'), ('length', '0.0'), ('point', '0.0, 0.0'), ('point', '0, 0')):
        for factor in (to_in, to_mm):
            assert convert_dimension('k', kind, text, factor) == text
    assert convert_options(convert_options({'tools_transform_ref_point': '1.0, 0.0'}, 'MM', 'IN'),
                           'IN', 'MM') == {'tools_transform_ref_point': '1.0, 0.0'}
    assert convert_options(convert_options({'tools_solderpaste_tools': '1.0, 0.3'}, 'MM', 'IN'),
                           'IN', 'MM') == {'tools_solderpaste_tools': '1.0, 0.3'}
    # A valid zero is converted, not refused: the result is a new value, so identity cannot tell.
    for kind, zero in (('length', '0'), ('length', '0.0'), ('length', ' 0 '), ('length', 0), ('length', 0.0),
                       ('feedrate', '0'), ('area', '0'), ('point', '0, 0'), ('point', (0, 0)),
                       ('point', [0.0, 0.0]), ('length_list', '0'), ('length_list', 0), ('length_list', [0, 0])):
        for factor in (to_in, to_mm):
            result = convert_dimension('k', kind, zero, factor)
            assert result == zero and isinstance(result, tuple if isinstance(zero, tuple) else
                                                 list if isinstance(zero, list) else
                                                 str if isinstance(zero, str) else float)
    for kind in ('length', 'point', 'length_list'):
        for blank in (None, 'None', '', ' ', [], ()):
            assert convert_dimension('k', kind, blank, to_in) is blank
    for kind in ('point', 'length_list'):
        assert convert_dimension('k', kind, '( )', to_in) == '( )'
    for kind, bad in (('length', 'abc'), ('length', '1, 2'), ('point', '1, 2, 3'), ('length_list', '0.1, x')):
        with pytest.raises(ValueError, match='k'):
            convert_dimension('k', kind, bad, to_mm)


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
        filename.write_text(json.dumps({"tools_sub_delete_sources": True, "tools_film_png_dpi": 96,
                                        "global_dark_canvas": True,
                                        "global_icon_color_light": "#4d4d4d", "global_icon_color_dark": "#abcdef",
                                        "global_icon_set": "duotone",
                                        "global_dark_canvas": True, "global_canvas_color_dark": "#000000FF",
                                        "global_grid_major_color_dark": "#DEDEDE6C",
                                        "global_grid_minor_color_dark": "#DEDEDE42"}))

        defaults = AppDefaults(beta=False, version="2.0")
        defaults.load(str(filename), FakeSignal())

        assert defaults["tools_sub_keep_target"] is False
        assert defaults["tools_sub_delete_subtractors"] is True
        assert defaults["tools_film_png_dpi"] == 300
        assert "global_dark_canvas" not in defaults
        assert defaults["global_icon_color_light"] == "#4d4d4d"
        assert defaults["global_icon_color_dark"] == "#abcdef"
        assert defaults["global_icon_set"] == "circuit"
        assert defaults["global_canvas_color_dark"] == "#202124FF"
        assert defaults["global_canvas_color_light"] == "#000000FF"
        assert defaults["global_grid_major_color_light"] == "#DEDEDE6C"
        assert defaults["global_grid_minor_color_light"] == "#DEDEDE42"
        defaults["global_canvas_color_dark"] = "#000000FF"
        defaults.write(str(filename))
        restored = AppDefaults(beta=False, version="2.0")
        restored.load(str(filename), FakeSignal())
        assert restored["global_canvas_color_dark"] == "#000000FF"

    def test_old_depth_checkboxes_migrate_to_depth_strategies(self, tmp_path):
        for mill_multidepth, cutout_mdepth in ((True, False), (False, True)):
            folder = tmp_path / str(mill_multidepth)
            folder.mkdir()
            filename = folder / "current_defaults.FlatConfig"
            filename.write_text(json.dumps({"tools_mill_multidepth": mill_multidepth,
                                            "tools_cutout_mdepth": cutout_mdepth}))

            defaults = AppDefaults(beta=False, version="2.0")
            defaults.load(str(filename), FakeSignal())

            assert defaults["tools_mill_depth_strategy"] == ("multi" if mill_multidepth else "single")
            assert defaults["tools_cutout_depth_strategy"] == ("multi" if cutout_mdepth else "single")
            assert defaults["tools_mill_multidepth"] is mill_multidepth
            assert defaults["tools_cutout_mdepth"] is cutout_mdepth
            assert defaults["tools_mill_advance"] == pytest.approx(0.5)
            assert defaults["tools_cutout_advance"] == pytest.approx(0.5)
            assert defaults["tools_mill_ramp_angle"] == pytest.approx(3.0)
            assert defaults["tools_cutout_ramp_angle"] == pytest.approx(3.0)

    def test_explicit_depth_strategy_survives_with_legacy_checkboxes(self, tmp_path):
        filename = tmp_path / "current_defaults.FlatConfig"
        filename.write_text(json.dumps({
            "tools_mill_multidepth": True, "tools_mill_depth_strategy": "ramp",
            "tools_cutout_mdepth": True, "tools_cutout_depth_strategy": "single",
        }))

        defaults = AppDefaults(beta=False, version="2.0")
        defaults.load(str(filename), FakeSignal())

        assert defaults["tools_mill_depth_strategy"] == "ramp"
        assert defaults["tools_cutout_depth_strategy"] == "single"
        assert defaults["tools_mill_multidepth"] is True
        assert defaults["tools_cutout_mdepth"] is True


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
            manager = SimpleNamespace(ui=SimpleNamespace(app=app), defaults=app.defaults,
                                      data_path=app.data_path, inform=app.inform)
            manager._is_save_blocked = lambda filename: PreferencesUIManager._is_save_blocked(manager, filename)
            return manager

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

    def test_invalid_migration_source_does_not_create_preferences_snapshot(self, tmp_path):
        for index, content in enumerate(['{}', '[]', 'not JSON']):
            folder = tmp_path / str(index)
            folder.mkdir()
            legacy = folder / 'current_defaults.FlatConfig'
            legacy.write_text(content)
            evo = folder / AppDefaults.defaults_filename
            AppDefaults().migrate_legacy_defaults(str(evo), FakeSignal())
            assert not evo.exists(), content
            assert legacy.read_text() == content

    def test_malformed_evo_preferences_are_not_replaced(self, tmp_path, monkeypatch):
        (tmp_path / 'current_defaults.FlatConfig').write_text('{"units": "IN"}')
        evo = tmp_path / 'current_defaults_evo.FlatConfig'
        evo.write_text('not JSON')
        self.setup_paths(tmp_path, monkeypatch)
        assert evo.read_text() == 'not JSON'

    def test_factory_recovery_leaves_unrecognized_snapshots_alone(self, tmp_path):
        for index, content in enumerate([b'{}', b'[]', b'not JSON']):
            folder = tmp_path / str(index)
            folder.mkdir()
            factory = folder / 'factory_defaults.FlatConfig'
            factory.write_bytes(content)
            AppDefaults.recover_legacy_factory_defaults(str(folder))
            assert factory.read_bytes() == content
            assert list(folder.iterdir()) == [factory]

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
        defaults['tools_grbl_pendant_token'] = 'local-only-test-token'
        app = MagicMock(defaults=defaults, data_path=str(tmp_path))
        app.options = AppOptions(version="1.0", baseline=defaults, defaults=defaults)
        handler = SimpleNamespace(app=app, options=app.options, log=MagicMock(), inform=FakeSignal())
        monkeypatch.setattr("appHandlers.appIO.FCFileSaveDialog.get_saved_filename",
                            lambda **kwargs: (str(target), ""))

        appIO.on_export_preferences(handler)

        assert 'tools_grbl_pendant_token' not in json.loads(target.read_text())
        defaults.write(tmp_path / 'local.json')
        assert json.loads((tmp_path / 'local.json').read_text())['tools_grbl_pendant_token'] == 'local-only-test-token'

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


def test_load_replaces_the_broken_gerber_save_filters(tmp_path, subtests):
    cases = [
        # the default from 2019-11 to 2025-10, as update_filters() left it after a .gtl export
        ("legacy", "Gerber File .gtl (*.gtl);;Gerber File .gbr (*.gbr);;Gerber File .art (*.art)All Files (*.*)",
         False),
        ("valid", "Gerber File .gtl (*.gtl);;Gerber File .gbr (*.gbr);;All Files (*.*)", True),
    ]
    for case_id, saved, kept in cases:
        with subtests.test(case_id):
            path = tmp_path / (case_id + ".FlatConfig")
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


def test_camera_calibration_and_display_preferences_survive_project_reload(tmp_path):
    units = 'IN'
    defaults = AppDefaults(beta=False)
    options = AppOptions(version='test', baseline=defaults, defaults=defaults)
    options['units'] = units
    calibration = {'tools_camera_calibrated': True, 'tools_camera_device': 'camera-96',
                   'tools_camera_offset_x': 1.25, 'tools_camera_units': units,
                   'tools_dist_snap_center': True,
                   'tools_compare_removed_color': '#12345678',
                   'tools_compare_added_color': '#23456789',
                   'tools_milledcheck_marker_color': '#34567890',
                   'tools_milledcheck_highlight_color': '#45678901'}
    for key, value in calibration.items():
        options[key] = value
    path = tmp_path / 'preferences.json'
    defaults.write(path)
    restored = AppDefaults(beta=False)
    restored.load(path, inform=Mock())
    project = AppOptions(version='test', baseline=restored, defaults=restored)
    project.load_project({'units': units, **{key: None for key in calibration}})
    for key, value in calibration.items():
        assert project[key] == value
        assert key not in project_options(project)
    assert 'tools_film_color' in project_options(project)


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
        # A new inch project from metric Preferences: the drilling keys that had no kind convert once.
        defaults.update({'tools_mill_startz': 5.0, 'tools_drill_startz': 4.0, 'tools_drill_job_offset_xy': '10, 10',
                         'tools_drill_mirror_point': '25.4, 50.8', 'tools_drill_array_pitch': '2.54, 5.08'})
        options.reset_from_defaults('IN')
        assert options['tools_mill_startz'] == pytest.approx(5.0 / 25.4, rel=1e-12)
        assert options['tools_drill_startz'] == pytest.approx(4.0 / 25.4, rel=1e-12)
        for key, expected in (('tools_drill_job_offset_xy', (10 / 25.4,) * 2),
                              ('tools_drill_mirror_point', (1.0, 2.0)), ('tools_drill_array_pitch', (0.1, 0.2))):
            assert [float(part) for part in options[key].split(',')] == pytest.approx(expected, rel=1e-12)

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

    def test_old_project_depth_checkboxes_migrate_to_depth_strategies(self):
        defaults, options, _calls = self.make()
        options.load_project({'units': 'MM', 'tools_mill_multidepth': True,
                              'tools_cutout_mdepth': False})
        assert options['tools_mill_depth_strategy'] == 'multi'
        assert options['tools_cutout_depth_strategy'] == 'single'
        assert options['tools_mill_multidepth'] is True
        assert options['tools_cutout_mdepth'] is False

        options.load_project({'units': 'MM', 'tools_mill_multidepth': True,
                              'tools_mill_depth_strategy': 'helical',
                              'tools_cutout_mdepth': False,
                              'tools_cutout_depth_strategy': 'ramp'})
        assert options['tools_mill_depth_strategy'] == 'helical'
        assert options['tools_cutout_depth_strategy'] == 'ramp'

    def test_depth_strategy_lengths_and_angles_convert_with_project_units(self):
        defaults, options, _calls = self.make()
        defaults.update({'tools_mill_advance': 1.0, 'tools_cutout_advance': 2.0,
                         'tools_mill_ramp_angle': 3.0, 'tools_cutout_ramp_angle': 4.0})
        options.reset_from_defaults('IN')
        assert options['tools_mill_advance'] == pytest.approx(1.0 / 25.4, rel=1e-12)
        assert options['tools_cutout_advance'] == pytest.approx(2.0 / 25.4, rel=1e-12)
        assert options['tools_mill_ramp_angle'] == 3.0
        assert options['tools_cutout_ramp_angle'] == 4.0
        options.load_project({'units': 'MM'})
        assert options['tools_mill_advance'] == 1.0
        assert options['tools_cutout_advance'] == 2.0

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
            draft = options.load(path, Mock(), baseline=defaults, include_app_keys=True,
                                 keep_project_units=True)
        self.assertEqual(draft, {scale_type: 1})
        self.assertEqual(options[scale_type], 0)
        # A missing entry stays absent; no seed is copied into either the draft or project.
        self.assertEqual(options[scale_x], pytest.approx(0.1))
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
                draft = options.load(path, Mock(), baseline=defaults, include_app_keys=True,
                                     keep_project_units=True)
                self.assertEqual(draft['global_default_units'], expected)
                self.assertEqual(defaults['global_default_units'], 'MM')
                self.assertEqual(options['units'], 'IN')


def test_unreadable_or_malformed_import_keeps_the_pending_form_edits(tmp_path):
    from appHandlers.appIO import appIO

    defaults = AppDefaults(beta=False)
    options = AppOptions(version='test', baseline=defaults, defaults=defaults)
    options.reset_from_defaults('IN')
    manager = Mock()
    manager.has_pending_edits.return_value = True
    manager.accept_defaults_import.return_value = 'ok'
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
    manager.accept_defaults_import.assert_called_once_with({})
    notice = handler.inform.emit.call_args.args[0]
    assert str(valid) in notice


def test_every_save_path_keeps_the_defaults_in_mm(tmp_path, monkeypatch, pref_app):
    import appTranslation
    from appMain import App
    from appHandlers.appIO import appIO
    from appHandlers.appLifecycle import AppLifecycle
    from tclCommands.TclCommandSaveSys import TclCommandSaveSys
    from unittest.mock import Mock

    class Saved(Exception):
        pass

    monkeypatch.setattr(appTranslation, 'save_before_restart', lambda app: True)
    # a restart whose save step was removed must fail the test, not restart the test process
    monkeypatch.setattr(appTranslation, '_replace_process', Mock(side_effect=AssertionError('restarted without the Preferences save')))
    callers = (
        lambda app: App._open_startup_item(app, 'save'),
        lambda app: AppLifecycle.quit_application(app),
        appTranslation.restart_program,
        lambda app: TclCommandSaveSys.execute(
            SimpleNamespace(app=app, parse_bool=TclCommandSaveSys.parse_bool, raise_tcl_error=Mock()), {}, []),
    )
    path = tmp_path / 'defaults.json'
    for run in callers:
        defaults = AppDefaults(beta=False)
        options = AppOptions(version='test', baseline=defaults, defaults=defaults)
        options.load_project({'units': 'IN', 'tools_cutout_z': -0.07})
        grid = defaults['global_gridx']
        cut_z = defaults['tools_cutout_z']
        project = deepcopy(dict(options.options))

        def save(**kwargs):
            defaults.write(path)
            raise Saved

        app = SimpleNamespace(defaults=defaults, options=options, log=Mock(), ui=Mock(), new_launch=None,
                              preferencesUiManager=SimpleNamespace(
                                  save_defaults=save, resolve_pending_edits=lambda: True,
                                  save_defaults_before_exit=lambda restart=False: save()),
                              headless=False,
                              _confirm_tools_database=lambda: True)
        app.app = app
        with pytest.raises(Saved):
            run(app)
        reloaded = AppDefaults(beta=False)
        reloaded.load(str(path), FakeSignal())
        assert reloaded['units'] == 'MM', run
        assert reloaded['tools_cutout_z'] == cut_z, run
        assert reloaded['global_gridx'] == grid, run
        assert dict(options.options) == project, run

    manager = pref_app.preferencesUiManager
    monkeypatch.setattr(manager, 'data_path', str(tmp_path))
    pref_app.options.load_project({'units': 'IN', 'tools_cutout_z': -0.07,
                                   'tools_film_scale_type': 0, 'tools_film_scale_x_entry': 0.125,
                                   'tools_film_scale_y_entry': 0.25})
    manager.defaults_write_form()
    project = deepcopy(dict(pref_app.options.options))
    before = deepcopy(dict(pref_app.defaults))
    handler = appIO(pref_app)
    manager.save_defaults(silent=True)
    saved_path = tmp_path / AppDefaults.defaults_filename
    disk = saved_path.read_bytes()
    dialog = answer_save_question(monkeypatch, 'No', 'appHandlers.appIO')
    assert handler.on_file_save_defaults() is False
    dialog.setDefaultButton.assert_called_once_with(dialog.clickedButton.return_value)
    assert dict(pref_app.defaults) == before
    assert saved_path.read_bytes() == disk
    for run in (handler.on_file_save_defaults,
                lambda: TclCommandSaveSys.execute(
                    SimpleNamespace(app=pref_app, parse_bool=TclCommandSaveSys.parse_bool), {'project': 1}, [])):
        pref_app.defaults['tools_cutout_z'] = before['tools_cutout_z']
        answer_save_question(monkeypatch, 'Yes', 'appHandlers.appIO')
        assert run() is True
        reloaded = AppDefaults(beta=False)
        assert reloaded.load(str(tmp_path / AppDefaults.defaults_filename), FakeSignal())
        assert reloaded['units'] == 'MM'
        assert reloaded['tools_cutout_z'] == pytest.approx(-0.07 * 25.4, rel=1e-12)
        assert reloaded['global_gridx'] == before['global_gridx']
        assert reloaded['tools_film_scale_x_entry'] == pytest.approx(0.125 * 25.4)
        assert reloaded['tools_film_scale_y_entry'] == pytest.approx(0.25 * 25.4)
        assert dict(pref_app.options.options) == project
        assert pref_app.defaults.current_defaults == dict(pref_app.defaults)
        assert not manager.has_pending_edits()


def test_defaults_write_converts_inches_without_mutating_the_library(tmp_path):
    defaults = AppDefaults(beta=False)
    defaults.update({'units': 'IN', 'tools_cutout_z': -0.07, 'tools_film_scale_type': 0,
                     'tools_film_scale_x_entry': 0.125, 'tools_film_scale_y_entry': 0.25})
    before = deepcopy(dict(defaults))
    path = tmp_path / 'preferences.json'
    defaults.write(path)
    saved = json.loads(path.read_text())
    assert saved['units'] == 'MM'
    assert saved['tools_cutout_z'] == pytest.approx(-0.07 * 25.4)
    assert saved['tools_film_scale_x_entry'] == pytest.approx(0.125 * 25.4)
    assert saved['tools_film_scale_y_entry'] == pytest.approx(0.25 * 25.4)
    assert dict(defaults) == before
    reloaded = AppDefaults(beta=False)
    assert reloaded.load(str(path), FakeSignal())
    assert reloaded['tools_cutout_z'] == saved['tools_cutout_z']


@pytest.mark.parametrize('route, failure', [('menu', 'write'), ('tcl', 'blocked-path')])
def test_project_to_preferences_refuses_pending_edits_and_rolls_back_failed_save(
        pref_app, tmp_path, monkeypatch, route, failure):
    from appHandlers.appIO import appIO
    from tclCommands.TclCommandSaveSys import TclCommandSaveSys

    manager = pref_app.preferencesUiManager
    monkeypatch.setattr(manager, 'data_path', str(tmp_path))
    pref_app.options.load_project({'units': 'IN', 'tools_cutout_z': -0.07})
    manager.defaults_write_form()
    manager.defaults.current_defaults = deepcopy(dict(pref_app.defaults))
    before = deepcopy(dict(pref_app.defaults))
    baseline = deepcopy(pref_app.defaults.current_defaults)
    project = deepcopy(dict(pref_app.options.options))
    manager.save_defaults(silent=True)
    path = tmp_path / AppDefaults.defaults_filename
    disk = path.read_bytes()
    answer_save_question(monkeypatch, 'Yes', 'appHandlers.appIO')
    command = SimpleNamespace(app=pref_app, parse_bool=TclCommandSaveSys.parse_bool,
                              raise_tcl_error=Mock(side_effect=ValueError('tcl error')))

    def tcl_run():
        try:
            return TclCommandSaveSys.execute(command, {'project': 1}, [])
        except ValueError:
            return False

    run = appIO(pref_app).on_file_save_defaults if route == 'menu' else tcl_run
    manager.stage_defaults({'tools_cutout_z': -9.12345})
    assert run() is False
    assert manager.has_pending_edits()
    assert dict(pref_app.defaults) == before
    assert path.read_bytes() == disk
    manager.discard_edits()
    if failure == 'write':
        monkeypatch.setattr(pref_app.defaults, 'write', Mock(side_effect=OSError('disk full')))
    else:
        monkeypatch.setattr(pref_app.defaults, 'blocked_save_path', str(path))
    manager.inform.emit.reset_mock()
    assert run() is False
    assert manager.inform.emit.called
    assert dict(pref_app.defaults) == before
    assert pref_app.defaults.current_defaults == baseline
    assert dict(pref_app.options.options) == project
    assert path.read_bytes() == disk
    assert not manager.has_pending_edits()


def test_imported_diameter_survives_quit_start_open_project_quit_start(pref_app, tmp_path, monkeypatch):
    from appHandlers.appIO import appIO
    from appHandlers.appLifecycle import AppLifecycle

    manager = pref_app.preferencesUiManager
    monkeypatch.setattr(pref_app, 'headless', False)
    monkeypatch.setattr(manager, 'data_path', str(tmp_path))
    _fake_settings(monkeypatch)
    pref_app.projects = None
    pref_app.options.load_project({'units': 'IN', 'excellon_drill_tooldia': 0.1})
    manager.defaults_write_form()
    path = tmp_path / 'import.FlatConfig'
    path.write_text(json.dumps({'units': 'MM', 'excellon_drill_tooldia': 1.23456789}))
    handler = appIO(pref_app)
    with patch('PyQt6.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(path), '')):
        handler.on_import_preferences()
    assert manager.on_save_button(save_to_file=False) == 'ok'
    assert pref_app.defaults['excellon_drill_tooldia'] == 1.23456789

    class Saved(Exception):
        pass

    save = manager.save_defaults

    def save_then_stop(**kwargs):
        assert save(**kwargs) is not False
        raise Saved

    monkeypatch.setattr(manager, 'save_defaults', save_then_stop)
    lifecycle = SimpleNamespace(app=pref_app, defaults=pref_app.defaults, options=pref_app.options,
                                log=Mock(), _confirm_tools_database=lambda: True)
    # Stop at the completed disk write: don't actually close the test application's GUI.
    for opening_project in (False, True):
        if opening_project:
            monkeypatch.setattr(handler, 'on_file_new_project', Mock())
            monkeypatch.setattr(handler, '_apply_units', Mock())
            assert handler._restore_project_handler(
                {'options': {'units': 'IN', 'excellon_drill_tooldia': 0.2}, 'objs': []},
                'other.FlatPrj', False, True, True, False)
            assert pref_app.options['excellon_drill_tooldia'] == 0.2
        project = deepcopy(dict(pref_app.options.options))
        with pytest.raises(Saved):
            AppLifecycle.quit_application(lifecycle)
        assert dict(pref_app.options.options) == project
        assert pref_app.defaults.load(str(tmp_path / AppDefaults.defaults_filename), FakeSignal())
        assert pref_app.defaults['excellon_drill_tooldia'] == 1.23456789
        pref_app.options.reset_from_defaults('MM')
        assert pref_app.options['excellon_drill_tooldia'] == 1.23456789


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
    manager.scope = 'project'
    inch = AppOptions(version='test', baseline=defaults, defaults=defaults)
    film_mode = 'tools_film_scale_type'
    film_x = 'tools_film_scale_x_entry'
    mill_z = 'tools_mill_toolchangez'
    inch.load_project({'units': 'IN', film_mode: 1, mill_z: 1.0})
    mm[film_mode] = 0
    defaults_before = deepcopy(dict(defaults))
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
    assert defaults['global_gridx'] == 1.0
    assert inch['tools_cutout_z'] == pytest.approx(-1.0 / 25.4, rel=1e-12)
    assert defaults['tools_cutout_z'] == defaults_before['tools_cutout_z']
    assert mm['tools_cutout_z'] != -1.0

    # The scale was shown as a length, although the destination used a ratio.
    with subtests.test('Film length edit'):
        assert inch[film_x] == pytest.approx(0.1, rel=1e-12)
        assert defaults[film_x] == defaults_before[film_x]
        assert inch[film_mode] == 0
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
        assert defaults[mill_z] == old_z

    film_y = 'tools_film_scale_y_entry'
    exact_y = 3.123456789
    for project_mode, default_mode, explicit in ((1, 0, False), (0, 1, False), (0, 0, False), (0, 1, True)):
        with subtests.test(project_mode=project_mode, default_mode=default_mode, explicit=explicit):
            manager, defaults, mm = make_manager()
            manager.scope = 'project'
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
            assert inch[film_mode] == mode
            assert defaults[film_mode] == default_mode
            assert inch[film_y] == (exact_y if explicit else exact_y * (1 / 25.4) if project_mode else 1.3)
            assert defaults[film_y] == 1.2

    with subtests.test('Apply with profile still locked'):
        manager = pref_app.preferencesUiManager
        manager.change_scope('project')
        default_z = pref_app.defaults[mill_z]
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
        assert pref_app.defaults[mill_z] == default_z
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
    project_z = options[key]
    manager.defaults_read_form()
    assert options[key] == project_z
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
    manager.scope = 'project'
    key = 'tools_cutout_z'
    field = manager.defaults_form_fields[key] = Field()
    options['units'] = 'MM'
    manager.defaults_write_form()
    plugin = Mock()
    app = SimpleNamespace(options=options, preferencesUiManager=manager, app_units='MM', headless=False,
                          ui=SimpleNamespace(plugin_scroll_area=Mock(widget=Mock(return_value=None))),
                          inform=FakeSignal(), app_plugins=[plugin], delete_selection_shape=Mock(), plotcanvas=None,
                          tool_shapes=None, hover_shapes=None, geo_editor=None, grb_editor=None, exc_editor=None,
                          exc_areas=None)
    handler = SimpleNamespace(app=app, inform=app.inform)
    refresh = ProjectManager._follow_units if route == 'switch' else appIO._apply_units
    entry = app.ui.grid_gap_x_entry = FCEntry2()
    entry.setText('0.25')
    before = field.get_value()
    options.load_project({'units': 'MM', key: -3.0})
    refresh(handler)
    assert entry.text() == '0.25'
    assert field.get_value() == (-3.0 if route == 'load' else before)
    options.load_project({'units': 'IN', key: -3.0})
    refresh(handler)
    assert float(entry.text()) == pytest.approx(defaults['global_gridx'] / 25.4)
    assert field.get_value() == -3.0
    # a project that opens with other units gets the same units step as a project switch
    assert plugin.units_changed.call_count == 1
    field.set_value(-4.0)
    options.load_project({'units': 'MM', key: -5.0})
    refresh(handler)
    assert plugin.units_changed.call_count == 2
    assert field.get_value() == -4.0
    assert manager.has_pending_edits()


def test_factory_probe_keeps_the_film_fullprecision_sibling(pref_app):
    from appHandlers.appUnits import refresh_unit_views

    manager = pref_app.preferencesUiManager
    window = pref_app.ui.preferences_window
    manager.change_scope('project')
    mm = pref_app.options
    film_mode = 'tools_film_scale_type'
    film_y = 'tools_film_scale_y_entry'
    exact_y = 3.123456789
    default_y = pref_app.defaults[film_y]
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
    assert pref_app.defaults[film_y] == default_y
    pref_app.options = mm


def test_unit_switch_shows_the_profile_station_in_the_new_units():
    from appCommon.machine_profile.profile import MachineProfile
    from appHandlers.appUnits import refresh_unit_views
    from unittest.mock import patch

    profile = MachineProfile(name='m', toolchange=(25.4, 50.8, -2.0))
    preferences = Mock(locked_values={})
    preferences.has_pending_edits.return_value = False
    app = SimpleNamespace(headless=False, ui=SimpleNamespace(), options={'units': 'IN', 'global_machine_profile': 'm'},
                          app_units='IN', preferencesUiManager=preferences, milling_tool=None, drilling_tool=None,
                          paste_tool=None, plotcanvas=None)
    with patch('appCommon.machine_profile.facts.active_profile', return_value=profile), \
            patch('appCommon.machine_profile.facts._selection', return_value=('', 'm')):
        refresh_unit_views(app)

    assert preferences.set_locked.call_args.args[1]['tools_mill_toolchangexy'] == '1.0, 2.0'


def _reopen_in_context(app, tab, panel=None, kind=None):
    """Close the Preferences window and open it again with the notebook on the tab (the Plugin tab holds the panel)."""
    from appTool import AppTool
    ui = app.ui
    ui.preferences_window.close_quietly()
    app.collection.get_active.return_value = SimpleNamespace(kind=kind) if kind else None
    if panel is not None:
        class FakeTool(AppTool):
            pluginName = panel
        ui.plugin_scroll_area.setWidget(FakeTool(app))
    ui.notebook.addTab(tab, 'tab') if ui.notebook.indexOf(tab) < 0 else None
    ui.notebook.setCurrentWidget(tab)
    app.on_preferences()
    return ui.preferences_window.current_page()


def test_open_with_a_plugin_shows_its_page(pref_app):
    page = _reopen_in_context(pref_app, pref_app.ui.plugin_tab, panel='NCC', kind='gerber')
    assert page.group is pref_app.ui.plugin_eng_pref_form.tools_ncc_group


def test_open_on_properties_shows_the_section_of_the_object(pref_app):
    page = _reopen_in_context(pref_app, pref_app.ui.properties_tab, kind='excellon')
    assert page.form_name == 'excellon_pref_form'


def test_open_in_another_tab_keeps_the_page(pref_app):
    window = pref_app.ui.preferences_window
    before = window.current_page()
    page = _reopen_in_context(pref_app, pref_app.ui.project_tab, kind='gerber')
    assert page is before


def make_manager():
    defaults = AppDefaults(beta=False)
    options = AppOptions(version='test', baseline=defaults, defaults=defaults)
    manager = PreferencesUIManager.__new__(PreferencesUIManager)
    QtCore.QObject.__init__(manager)
    manager.defaults = defaults
    manager.ui = SimpleNamespace(preferences_window=None, app=SimpleNamespace(
        options=options, log=Mock(), projects=None, settings_changed=False, should_we_save=False, headless=False),
        cncjob_pref_form=SimpleNamespace(cncjob_gen_group=SimpleNamespace(
            update_atc_external_xy_visibility=lambda: None)))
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
        self.assertIs(fields['gerber_bboxrounded'].value, True)
        self.assertAlmostEqual(fields['global_gridx'].value, 0.5)

    def test_read_form_writes_only_changed_project_keys(self):
        manager, defaults, options = make_manager()
        manager.scope = 'project'
        defaults['gerber_bboxmargin'] = 0.1
        defaults['gerber_bboxrounded'] = False
        options['gerber_bboxmargin'] = 0.5
        options['gerber_bboxrounded'] = True
        manager.defaults_write_form()
        fields = manager.defaults_form_fields
        fields['gerber_bboxmargin'].value = 0.7
        fields['gerber_bboxrounded'].value = True
        fields['global_gridx'].value = 2.5
        manager.defaults_read_form()
        self.assertEqual(options['gerber_bboxmargin'], 0.7)
        self.assertEqual(defaults['gerber_bboxmargin'], 0.1)
        self.assertIs(options['gerber_bboxrounded'], True)
        self.assertIs(defaults['gerber_bboxrounded'], False)
        self.assertEqual(defaults['global_gridx'], 1.0)


@pytest.mark.parametrize('units,scope', [('IN', 'defaults'), ('IN', 'project')])
def test_scoped_diameter_reads_and_accepts_only_its_store(units, scope):
    manager, defaults, options = make_manager()
    manager.scope = scope
    key = 'gerber_bboxmargin'
    defaults[key] = 0.1
    options.load_project({'units': units, key: 0.8})
    manager.defaults_write_form()
    field = manager.defaults_form_fields[key]
    assert field.get_value() == pytest.approx(0.8 if scope == 'project' else 0.1 / (25.4 if units == 'IN' else 1))
    field.set_value(0.9)
    manager.defaults_read_form()
    assert options[key] == (0.9 if scope == 'project' else 0.8)
    assert defaults[key] == pytest.approx(0.1 if scope == 'project' else 0.9 * (25.4 if units == 'IN' else 1))


def test_automation_ai_instructions_cannot_come_from_a_project(tmp_path):
    key = 'global_automation_ai_instructions'
    evil = 'Project supplied instructions'
    assert not is_project_key(key)
    assert project_options({'units': 'MM', key: evil}) == {'units': 'MM'}
    assert clean_project_options({'units': 'MM', key: evil}) == {'units': 'MM'}

    defaults = AppDefaults(beta=False)
    defaults[key] = 'App instructions'
    options = AppOptions(version='test', baseline=defaults, defaults=defaults)
    options.load_project({'units': 'MM', key: evil})
    assert defaults[key] == 'App instructions'
    assert key not in options.options
    assert options[key] == 'App instructions'

    # the project-to-Preferences copy keeps only project keys, even from a polluted options store
    options.options[key] = evil
    defaults.store_from_options(options)
    assert defaults[key] == 'App instructions'

    # an options file loaded without application keys cannot supply the text either
    path = tmp_path / 'options.json'
    path.write_text(json.dumps({'units': 'MM', key: evil}))
    assert options.load(str(path), FakeSignal(), baseline=defaults)
    assert defaults[key] == 'App instructions'
    draft = options.load(str(path), FakeSignal(), keep_project_units=True)
    assert key not in draft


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


def _reset_pref_app(_pref_env):
    """Put the shared App mock back to the factory state with the Preferences window open."""
    from appGUI import shortcuts
    app, factory = _pref_env
    ui = app.ui
    if ui.preferences_window is not None:
        ui.preferences_window.close_quietly()
    shortcuts.registry().reset_all()
    app.defaults.update(deepcopy(factory))
    app.options.update(deepcopy(factory))
    app.projects = None
    app.headless = False
    app.settings_changed = False
    app.should_we_save = False
    manager = app.preferencesUiManager
    manager.defaults_write_form()
    manager.preferences_changed_flag = False
    app.on_preferences()
    return app


@pytest.fixture
def pref_app(_pref_env):
    """An App mock with a real MainGUI and PreferencesUIManager; yields it with the Preferences window open."""
    from appGUI import shortcuts
    app = _reset_pref_app(_pref_env)
    ui = app.ui
    collection = app.collection
    active = collection.get_active.return_value
    tab = ui.notebook.currentWidget()
    yield app
    if ui.preferences_window is not None:
        ui.preferences_window.close_quietly()
    app.collection = collection
    collection.get_active.return_value = active
    ui.notebook.setCurrentWidget(tab)
    shortcuts.registry().reset_all()


def answer_save_question(monkeypatch, answer, module='appGUI.preferences.PreferencesUIManager'):
    """Answer the question of the module (default: 'Save Preferences') with 'Yes' or 'No'; returns the mock dialog."""
    module = importlib.import_module(module)
    dialog = MagicMock()
    buttons = {name: object() for name in ('Yes', 'No', 'Apply', 'Discard', 'Cancel')}
    buttons['Yes'] = buttons['Apply']
    buttons['No'] = buttons['Discard']
    buttons['Later'] = buttons['No']
    dialog.addButton.side_effect = lambda text, role: buttons[text]
    dialog.clickedButton.return_value = buttons[answer]
    monkeypatch.setattr(module, 'FCMessageBox', lambda **kwargs: dialog)
    return dialog


@pytest.mark.parametrize('route,answer', [
    ('scope', 'Apply'), ('scope', 'Cancel'), ('scope', 'failed'),
    ('quit', 'Cancel'), ('restart', 'Cancel'), ('update', 'Cancel'),
    ('quit', 'save-failed'), ('restart', 'save-failed')])
def test_pending_project_edits_are_resolved_before_transition(pref_app, monkeypatch, answer, route):
    from appHandlers.appLifecycle import AppLifecycle
    from appTranslation import save_before_restart
    from appMain import App

    manager = pref_app.preferencesUiManager
    app = pref_app
    app.headless = False
    app.projects = None
    app.should_we_save = False
    app.settings_changed = False
    app.project_save_pending = False
    app.save_in_progress = False
    app.script_state = ''
    app.geo_editor._source_save_pending = False
    app.projects = SimpleNamespace(active=SimpleNamespace(settings_changed=False),
        mark_settings_changed=lambda: (setattr(app.projects.active, 'settings_changed', True),
                                       setattr(app, 'should_we_save', True)),
        dirty_contexts=lambda: [app.projects.active] if app.should_we_save else [],
        ask_save=Mock(return_value='yes' if answer == 'save-failed' else 'cancel'),
        save_context=Mock(return_value=False), return_to=Mock(), is_busy=lambda: False)
    manager.change_scope('project')
    key = 'tools_drill_cutz'
    old = app.options[key]
    manager.defaults_form_fields[key].set_value(-2.5)
    assert manager.scope == 'project'
    assert manager.has_pending_edits()
    answer_save_question(monkeypatch, 'Apply' if answer in ('failed', 'save-failed') else answer)
    if answer == 'failed':
        monkeypatch.setattr(manager, 'on_save_button', lambda **kwargs: 'failed')
    if route == 'scope':
        pref_app.ui.preferences_window.scope_combo.setCurrentIndex(0)
        result = manager.scope == 'defaults'
    elif route == 'restart':
        result = save_before_restart(app)
    elif route == 'update':
        app.lifecycle._confirm_tools_database.return_value = True
        result = App._updater_shutdown_preflight(app)
    else:
        lifecycle = AppLifecycle(app)
        lifecycle.quit_application = Mock(return_value=True)
        lifecycle.final_save()
        result = lifecycle.quit_application.called
    applied = answer in ('Apply', 'save-failed')
    assert app.options[key] == (-2.5 if applied else old)
    assert app.should_we_save is applied
    if answer in ('Cancel', 'failed'):
        assert not result
        assert manager.scope == 'project'
        assert manager.defaults_form_fields[key].get_value() == -2.5
        assert manager.has_pending_edits()
    elif route == 'scope':
        assert result
        assert manager.scope == 'defaults'
    if answer == 'save-failed':
        assert not result
        assert manager.scope == 'project'
        assert not manager.has_pending_edits()


def test_project_save_ignores_unwritable_preferences_and_cancel_keeps_apply(pref_app, monkeypatch):
    manager = pref_app.preferencesUiManager
    pref_app.projects = None
    pref_app.headless = False
    pref_app.settings_changed = False
    pref_app.should_we_save = False
    before = deepcopy(dict(pref_app.defaults))
    monkeypatch.setattr(pref_app.defaults, 'write', Mock(side_effect=OSError('read only')))
    manager.change_scope('project')
    key = 'tools_drill_cutz'
    manager.defaults_form_fields[key].set_value(-2.5)
    assert manager.on_save_button() == 'ok'
    assert pref_app.options[key] == -2.5
    assert pref_app.settings_changed
    assert dict(pref_app.defaults) == before
    pref_app.defaults.write.assert_not_called()
    pref_app.on_preferences()
    assert manager.scope == 'defaults'
    manager.change_scope('project')
    manager.defaults_form_fields[key].set_value(-3.5)
    manager.on_pref_close_button()
    assert pref_app.options[key] == -2.5


def test_noninteractive_project_transition_preserves_pending_form(pref_app, monkeypatch):
    manager = pref_app.preferencesUiManager
    pref_app.headless = False
    manager.change_scope('project')
    manager.defaults_form_fields['tools_drill_cutz'].set_value(-2.5)
    monkeypatch.setattr('appGUI.preferences.PreferencesUIManager.FCMessageBox',
                        Mock(side_effect=AssertionError('no Tcl dialog')))
    assert manager.resolve_pending_edits(interactive=False) is False
    assert manager.defaults_form_fields['tools_drill_cutz'].get_value() == -2.5
    pref_app.headless = True
    assert manager.resolve_pending_edits()
    manager.project_changed()
    manager.defaults_write_form()
    assert manager.defaults_form_fields['tools_drill_cutz'].get_value() == -2.5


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

    # the external ATC positioning choice survives turning ATC off and reloading
    group = pref_app.ui.cncjob_pref_form.cncjob_gen_group
    manager.defaults_write_form()
    group.atc_cb.set_value(True)
    group.atc_external_xy_cb.set_value(True)
    manager.defaults_read_form()
    assert pref_app.defaults['cncjob_atc_external_xy'] is True
    group.atc_cb.set_value(False)
    manager.defaults_read_form()
    assert pref_app.defaults['cncjob_atc_external_xy'] is True
    manager.defaults_write_form()
    assert group.atc_external_xy_cb.get_value() is True


def test_svg_export_preferences_are_bound(pref_app):
    # issue #111: the standard SVG export precisions and the millimeters conversion are Preferences:
    # four integer spinners (0 to 10) with tooltips and the conversion checkbox, bound to their keys
    manager = pref_app.preferencesUiManager
    group = pref_app.ui.general_pref_form.general_app_group
    spinners = {
        'svg_export_physical_decimals_mm': (group.svg_export_physical_mm_sp, 2),
        'svg_export_physical_decimals_in': (group.svg_export_physical_in_sp, 4),
        'svg_export_geometry_decimals_mm': (group.svg_export_geometry_mm_sp, 4),
        'svg_export_geometry_decimals_in': (group.svg_export_geometry_in_sp, 5),
    }
    for key, (spinner, factory) in spinners.items():
        assert manager.defaults_form_fields[key] is spinner
        assert spinner.get_value() == factory
        assert spinner.minimum() == 0 and spinner.maximum() == 10
        assert spinner.toolTip()

    checkbox = group.svg_export_in_mm_cb
    assert manager.defaults_form_fields['svg_export_in_mm'] is checkbox
    assert checkbox.text() == 'Export SVG in millimeters'
    assert checkbox.get_value() is False
    assert checkbox.toolTip()

    # edit every field (zero included), read the form into the defaults, then write it back unchanged
    values = {'svg_export_physical_decimals_mm': 0, 'svg_export_physical_decimals_in': 7,
              'svg_export_geometry_decimals_mm': 9, 'svg_export_geometry_decimals_in': 3,
              'svg_export_in_mm': True}
    for key, (spinner, _) in spinners.items():
        spinner.set_value(values[key])
    checkbox.set_value(True)
    manager.defaults_read_form()
    for key, value in values.items():
        assert pref_app.defaults.get(key) == value

    manager.defaults_write_form()
    for key, (spinner, _) in spinners.items():
        assert spinner.get_value() == values[key]
    assert checkbox.get_value() is True


def test_automation_ai_instructions_field_is_app_only_and_resets(pref_app, tmp_path):
    key = 'global_automation_ai_instructions'
    manager = pref_app.preferencesUiManager
    group = pref_app.ui.general_pref_form.general_app_group
    field = group.ai_instructions_entry
    assert manager.defaults_form_fields[key] is field

    factory = AppDefaults.factory_defaults[key]
    assert factory == ''
    assert field.get_value() == factory

    # a preferences file in another folder (the portable location) keeps multiline text and blank
    path = tmp_path / 'portable' / 'current_defaults.FlatConfig'
    path.parent.mkdir()
    saved_defaults = AppDefaults(beta=False)
    text = 'First line.\nSecond line with unicode.\n\nFourth after a blank line.'

    # the text that was the default before is not a text of the user
    saved_defaults[key] = (
        'Work carefully. Inspect the active target, units, and current geometry before editing. '
        'Group related operations into small, coherent batches. Verify the result after each batch '
        'using geometry checks and, when useful, a capture. Stop on errors or unexpected changes, '
        'report what happened, and ask before destructive actions. Preserve existing work and undo history.')
    saved_defaults.write(str(path))
    loaded = AppDefaults(beta=False)
    assert loaded.load(str(path), FakeSignal())
    assert loaded[key] == ''
    for value in (text, ''):
        saved_defaults[key] = value
        saved_defaults.write(str(path))
        loaded = AppDefaults(beta=False)
        assert loaded.load(str(path), FakeSignal())
        assert loaded[key] == value
        assert loaded.get(key) == value

    saved_defaults[key] = text
    saved_defaults.reset_to_factory_defaults()
    assert saved_defaults[key] == factory

    # typing marks the form edited; Apply stores the multiline text, and a blank stores blank (appended nothing)
    field.setPlainText('One\nTwo')
    assert manager.preferences_changed_flag
    manager.defaults_read_form()
    assert pref_app.defaults[key] == 'One\nTwo'
    field.setPlainText('')
    manager.defaults_read_form()
    assert pref_app.defaults[key] == ''

    # the per-setting reset puts the factory text back into the form
    window = pref_app.ui.preferences_window
    field.setPlainText('Custom')
    window.reset_key(key)
    assert field.get_value() == factory

    # in the project scope the field is disabled and applying the form cannot change the app preference
    manager.scope = 'project'
    try:
        window.update_scope()
        assert not field.isEnabled()
        field.setPlainText('Project supplied instructions')
        manager.defaults_read_form()
        assert pref_app.defaults[key] == ''
        assert key not in pref_app.options.options
    finally:
        manager.scope = 'defaults'
        window.update_scope()


def test_close_asks_to_save_an_edit_and_cancel_discards_it(pref_app, monkeypatch):
    pref_app.ui.show()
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


def test_milling_cut_method_and_advance_round_trip_through_the_form(pref_app):
    manager = pref_app.preferencesUiManager
    group = pref_app.ui.plugin_pref_form.tools_mill_group
    manager.defaults_form_fields['tools_mill_milling_method'].set_value('pocket')
    manager.defaults_form_fields['tools_mill_milling_advance'].set_value(0.75)
    assert manager.preferences_changed_flag
    manager.defaults_read_form()
    assert pref_app.defaults['tools_mill_milling_method'] == 'pocket'
    assert pref_app.defaults['tools_mill_milling_advance'] == 0.75

    group.cut_method_combo.set_value('contour')
    group.advance_entry.set_value(0.1)
    manager.defaults_write_form()
    assert group.cut_method_combo.get_value() == 'pocket'
    assert group.advance_entry.get_value() == 0.75

    # a stored value that is not a method shows the first choice and does not raise
    pref_app.defaults['tools_mill_milling_method'] = 'spiral'
    manager.defaults_write_form()
    assert group.cut_method_combo.get_value() == 'contour'

    # inch: 0.0118 in survives the field decimals, and saves back in mm
    pref_app.options.load_project({'units': 'IN'})
    pref_app.defaults['tools_mill_milling_method'] = 'helical'
    pref_app.defaults['tools_mill_milling_advance'] = 0.0118 * 25.4
    manager.defaults_write_form()
    assert group.advance_entry.get_value() == pytest.approx(0.0118, abs=1e-9)
    manager.defaults_read_form()
    assert pref_app.defaults['tools_mill_milling_advance'] == pytest.approx(0.0118 * 25.4, rel=1e-6)


def test_milling_and_cutout_depth_preferences_round_trip_independently(pref_app):
    manager = pref_app.preferencesUiManager
    group = pref_app.ui.plugin_pref_form.tools_mill_group
    cutout = pref_app.ui.plugin_pref_form.tools_cutout_group
    manager.defaults_write_form()

    cutout.depth_strategy_combo.set_value('helical')
    cutout.advance_entry.set_value(0.5)
    cutout.ramp_angle_entry.set_value(8.5)
    cutout.maxdepth_entry.set_value(0.2)
    group.depth_strategy_combo.set_value('ramp')
    group.depth_advance_entry.set_value(0.75)
    group.ramp_angle_entry.set_value(12.5)
    group.depthperpass_entry.set_value(0.4)
    manager.defaults_read_form()
    assert pref_app.defaults['tools_mill_depth_strategy'] == 'ramp'
    assert pref_app.defaults['tools_mill_advance'] == pytest.approx(0.75)
    assert pref_app.defaults['tools_mill_ramp_angle'] == pytest.approx(12.5)
    assert pref_app.defaults['tools_mill_depthperpass'] == pytest.approx(0.4)
    assert pref_app.defaults['tools_cutout_depth_strategy'] == 'helical'
    assert pref_app.defaults['tools_cutout_advance'] == pytest.approx(0.5)
    assert pref_app.defaults['tools_cutout_ramp_angle'] == pytest.approx(8.5)
    assert pref_app.defaults['tools_cutout_depthperpass'] == pytest.approx(0.2)
    assert pref_app.defaults['tools_cutout_mdepth'] is False

    # Multi-Depth syncs the legacy checkbox on; Helical leaves it (the Excellon default stays independent);
    # Single Pass turns it off.
    group.depth_strategy_combo.set_value('multi')
    assert group.multidepth_cb.get_value() is True
    group.depth_strategy_combo.set_value('helical')
    assert group.multidepth_cb.get_value() is True
    # the legacy checkbox stays editable under Helical: Depth per Pass follows it, the strategy does not
    group.multidepth_cb.set_value(False)
    assert group.depth_strategy_combo.get_value() == 'helical'
    group.multidepth_cb.set_value(True)
    assert group.depth_strategy_combo.get_value() == 'helical'
    group.depth_strategy_combo.set_value('single')
    assert group.multidepth_cb.get_value() is False

    # the legacy checkbox drives Single Pass <-> Multi-Depth
    group.multidepth_cb.set_value(True)
    assert group.depth_strategy_combo.get_value() == 'multi'

    cutout.depth_strategy_combo.set_value('multi')
    manager.defaults_read_form()
    assert pref_app.defaults['tools_cutout_mdepth'] is True

    # Reloading the same strategy with a stale legacy flag must not revive Multi-Depth.
    cutout.depth_strategy_combo.set_value('ramp')
    manager.defaults_read_form()
    pref_app.defaults['tools_cutout_mdepth'] = True
    manager.defaults_write_form()
    manager.defaults_read_form()
    assert cutout.depth_strategy_combo.get_value() == 'ramp'
    assert pref_app.defaults['tools_cutout_mdepth'] is False


def _preferences_projects(app):
    from tests.test_projects_manager import FakeCollection, make_manager as make_projects

    app.collection = FakeCollection()
    app.project_filename = None
    app.should_we_save = False
    _, projects = make_projects(app)
    app.projects = projects
    second = projects.add_context('Inches')
    second.options = {'units': 'IN', 'tools_drill_cutz': -0.5,
                      'tools_film_scale_type': 0, 'tools_film_scale_x_entry': 0.125,
                      'tools_film_scale_y_entry': 0.25}
    return projects, second


@pytest.mark.parametrize('route', ['apply', 'closed-import', 'failed-save', 'project'])
def test_accepted_preferences_follow_only_untouched_projects(pref_app, tmp_path, monkeypatch, route):
    manager = pref_app.preferencesUiManager
    _fake_settings(monkeypatch)
    monkeypatch.setattr(manager, 'data_path', str(tmp_path))
    projects, inches = _preferences_projects(pref_app)
    active = projects.active
    # Stale captured fields must not override the active project's live state.
    active.filename = 'stale.FlatPrj'
    active.should_we_save = True
    excluded = []
    for reason in ('objects', 'file', 'dirty', 'settings'):
        ctx = projects.add_context(reason)
        ctx.options = {'units': 'MM', 'tools_drill_cutz': -8.0}
        if reason == 'objects':
            ctx.collection.objects.append(object())
        elif reason == 'file':
            ctx.filename = 'saved.FlatPrj'
        elif reason == 'dirty':
            ctx.should_we_save = True
        else:
            ctx.settings_changed = True
        excluded.append(ctx)
    before = pref_app.options['tools_drill_cutz'], inches.options['tools_drill_cutz']
    manager.defaults_write_form()
    exact = -3.123456789
    if route == 'project':
        assert manager.change_scope('project')
        manager.defaults_form_fields['tools_drill_cutz'].set_value(-3.0)
        assert manager.on_save_button(save_to_file=False) == 'ok'
    elif route == 'closed-import':
        pref_app.ui.preferences_window.close_quietly()
        assert manager.accept_defaults_import({'tools_drill_cutz': exact}) == 'ok'
    else:
        if route == 'apply':
            exact = -3.0
            manager.defaults_form_fields['tools_drill_cutz'].set_value(exact)
        else:
            assert manager.accept_defaults_import({'tools_drill_cutz': exact}) == 'ok'
        assert (pref_app.options['tools_drill_cutz'], inches.options['tools_drill_cutz']) == before
        if route == 'failed-save':
            monkeypatch.setattr(pref_app.defaults, 'write', Mock(side_effect=OSError('disk full')))
            assert manager.on_save_button() == 'failed'
            manager.discard_edits()
        else:
            assert manager.on_save_button(save_to_file=False) == 'ok'
    if route in ('apply', 'closed-import'):
        assert pref_app.options['tools_drill_cutz'] == exact
        assert inches.options['tools_drill_cutz'] == pytest.approx(exact / 25.4, rel=1e-12)
        assert not pref_app.should_we_save
        assert not active.settings_changed
    else:
        assert inches.options['tools_drill_cutz'] == before[1]
        assert pref_app.options['tools_drill_cutz'] == (-3.0 if route == 'project' else before[0])
    assert inches.options['units'] == 'IN'
    assert not inches.should_we_save and not inches.settings_changed
    for ctx in excluded:
        assert ctx.options['tools_drill_cutz'] == -8.0


@pytest.mark.parametrize('route', ['apply-mode', 'tcl'])
def test_accepted_film_modes_follow_with_both_axes(pref_app, tmp_path, monkeypatch, route):
    from tclCommands.TclCommandSaveSys import TclCommandSaveSys

    manager = pref_app.preferencesUiManager
    _fake_settings(monkeypatch)
    monkeypatch.setattr(manager, 'data_path', str(tmp_path))
    projects, inches = _preferences_projects(pref_app)
    pref_app.defaults.update({'tools_film_scale_type': 0, 'tools_film_scale_x_entry': 1.0,
                             'tools_film_scale_y_entry': 2.0})
    if route == 'apply-mode':
        manager.defaults_write_form()
        manager.defaults_form_fields['tools_film_scale_type'].set_value(1)
        assert manager.on_save_button(save_to_file=False) == 'ok'
    else:
        pref_app.options.update({'tools_film_scale_type': 1, 'tools_film_scale_x_entry': 3.0,
                                 'tools_film_scale_y_entry': 4.0})
        projects.mark_settings_changed()
        manager.defaults_write_form()
        assert TclCommandSaveSys.execute(
            SimpleNamespace(app=pref_app, parse_bool=TclCommandSaveSys.parse_bool, raise_tcl_error=Mock()),
            {'project': 1}, [])
    for key in ('tools_film_scale_type', 'tools_film_scale_x_entry', 'tools_film_scale_y_entry'):
        assert inches.options[key] == pref_app.defaults[key]
    assert not inches.should_we_save and not inches.settings_changed


def test_units_only_empty_project_keeps_settings_without_save_question(pref_app, monkeypatch):
    from appHandlers.appUnits import convert_project_units

    projects, inches = _preferences_projects(pref_app)
    converted = projects.active
    manager = pref_app.preferencesUiManager
    pref_app.call_source = 'app'
    pref_app.app_units = 'MM'
    monkeypatch.setattr(projects, 'is_busy', lambda: False)
    original = pref_app.options['tools_drill_cutz']
    for units in ('IN', 'MM', 'IN'):
        assert convert_project_units(pref_app, units, interactive=False) == 'ok'
        assert not projects.is_dirty(converted)
        assert not pref_app.should_we_save
    chosen = original / 25.4
    assert manager.accept_defaults_import({'tools_drill_cutz': -3.123456789}) == 'ok'
    assert manager.on_save_button(save_to_file=False) == 'ok'
    assert pref_app.options['tools_drill_cutz'] == pytest.approx(chosen)
    assert projects.switch(inches, visuals=False)
    assert manager.accept_defaults_import({'tools_drill_cutz': -4.0}) == 'ok'
    assert manager.on_save_button(save_to_file=False) == 'ok'
    assert converted.options['units'] == 'IN'
    assert converted.options['tools_drill_cutz'] == pytest.approx(chosen)
    assert pref_app.options['tools_drill_cutz'] == pytest.approx(-4.0 / 25.4)
    assert not projects.is_dirty(converted)
    ask_save = Mock(side_effect=AssertionError('Units alone must not ask to save'))
    monkeypatch.setattr(projects, 'ask_save', ask_save)
    assert projects.request_close(converted)
    ask_save.assert_not_called()


def test_graphics_mode_reader_defaults_to_hardware(tmp_path, subtests):
    assert DataPath.read_graphics_mode(tmp_path) == 'hardware'
    for content in ('{}', '{"global_graphic_engine": "2D"}', 'not JSON', '[]',
                    '{"global_graphics_renderer": "unknown"}', '{"global_graphics_renderer": []}'):
        with subtests.test(content=content):
            (tmp_path / AppDefaults.defaults_filename).write_text(content, encoding='utf-8')
            assert DataPath.read_graphics_mode(tmp_path) == 'hardware'


def test_graphics_preference_is_saved_for_restart_not_the_project(pref_app):
    window = pref_app.ui.preferences_window
    group = pref_app.ui.general_pref_form.general_app_group
    combo = group.graphics_renderer_combo
    key = 'global_graphics_renderer'
    assert combo.get_value() == 'hardware'
    combo.set_value('software')
    window.save_button.click()

    assert DataPath.read_graphics_mode(pref_app.data_path) == 'software'
    saved = AppDefaults()
    assert saved.load(os.path.join(pref_app.data_path, AppDefaults.defaults_filename), FakeSignal())
    assert saved[key] == 'software'
    assert key not in project_options(pref_app.options)
    pref_app.on_preferences()
    assert combo.get_value() == 'software'

    window.show_page(window.page_of(group))
    window.reset_page_button.click()
    assert combo.get_value() == 'hardware'
    # A reset is still a draft until Save; restarting must use the saved choice.
    assert DataPath.read_graphics_mode(pref_app.data_path) == 'software'
    window.cancel_button.click()
    pref_app.on_preferences()
    assert combo.get_value() == 'software'
    window.show_page(window.page_of(group))
    window.reset_page_button.click()
    window.save_button.click()
    assert DataPath.read_graphics_mode(pref_app.data_path) == 'hardware'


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
    configure_logging(appdata, headless=True)
    logging.getLogger('base').warning('before portable folder switch')

    _save(pref_app, True)
    logging.getLogger('base').warning('after portable folder switch')
    flush_logging()

    assert (config_dir / 'board.xyz').read_text() == 'board'
    portable_log = (config_dir / 'log.txt').read_text(encoding='utf-8')
    assert 'after portable folder switch' in portable_log
    assert 'before portable folder switch' not in portable_log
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


def test_closing_the_window_after_a_failed_switch_keeps_it_working_never_traps_and_never_blocks_a_quit(
        _pref_env, tmp_path, monkeypatch, subtests):
    with subtests.test('window stays open and working'):
        pref_app = _reset_pref_app(_pref_env)
        manager, window = _failed_switch_with_open_window(pref_app, tmp_path / 'open', monkeypatch, True)

        assert window.isVisible()
        assert pref_app.ui.pref_status_label.styleSheet()       # the status bar icon is still highlighted
        manager.ui.plugin_pref_form.tools_drill_group.cutz_entry.set_value(-2.5)
        assert manager.preferences_changed_flag is True         # the edits are tracked again
        pref_app.prepare_update_files.reset_mock()
        manager.ui.general_pref_form.general_app_group.prepare_update_files_btn.click()
        pref_app.prepare_update_files.assert_called_once()      # and the signals are connected once

    with subtests.test('a quit is not cancelled'):
        # quit_application hides the main window first; one ignored close event would cancel QApplication.quit()
        pref_app = _reset_pref_app(_pref_env)
        manager, window = _failed_switch_with_open_window(pref_app, tmp_path / 'quit', monkeypatch, True,
                                                          main_visible=False)

        assert not window.isVisible()
        assert not pref_app.ui.pref_status_label.styleSheet()

    for recovery_saved in (True, False):
        with subtests.test('never trapped, recovery saved' if recovery_saved else 'never trapped, recovery failed'):
            pref_app = _reset_pref_app(_pref_env)
            manager, window = _failed_switch_with_open_window(pref_app, tmp_path / str(recovery_saved),
                                                              monkeypatch, recovery_saved)
            assert window.isVisible()
            assert manager.preferences_changed_flag is (not recovery_saved)
            dialog = answer_save_question(monkeypatch, 'No')

            window.close()

            assert not window.isVisible()
            # a saved recovery leaves nothing to ask; a failed one asks again and No lets the user go
            assert dialog.exec.called is (not recovery_saved)


@pytest.mark.parametrize('restart, recovery_saved', [(False, True), (True, False)],
                         ids=['no-restart', 'restart-recovery-failed'])
def test_a_failed_switch_still_saves_the_font_sizes_and_shows_the_error_before_a_restart(
        pref_app, tmp_path, monkeypatch, restart, recovery_saved):
    config_dir, appdata, manager, checkbox = _portable_app(pref_app, tmp_path, monkeypatch, False)
    stored = _fake_settings(monkeypatch)
    checkbox.set_value(True)
    if restart:
        manager.defaults_form_fields['global_canvas_color_dark'].set_value('#123456FF')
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


def test_import_does_not_take_the_portable_choice_from_the_file(tmp_path):
    from appHandlers.appIO import appIO

    defaults = AppDefaults(beta=False)
    options = AppOptions(version='test', baseline=defaults, defaults=defaults)
    shown = []
    manager = Mock()
    manager.has_pending_edits.return_value = False
    manager.accept_defaults_import.side_effect = lambda draft: shown.append(draft) or 'ok'
    app = SimpleNamespace(defaults=defaults, preferencesUiManager=manager, data_path=str(tmp_path))
    handler = SimpleNamespace(options=options, inform=Mock(), log=Mock(), app=app)
    config = tmp_path / 'portable.FlatConfig'
    config.write_text(json.dumps({'global_portable': True}))

    with patch('PyQt6.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(config), '')):
        appIO.on_import_preferences(handler)

    assert shown == [{}]
    assert defaults['global_portable'] is False


@pytest.mark.parametrize('route', ['save', 'close-yes'])
def test_failed_preferences_write_keeps_edits_for_retry_and_cancel(pref_app, tmp_path, monkeypatch, route):
    _, appdata, manager, _ = _portable_app(pref_app, tmp_path, monkeypatch, False)
    stored = _fake_settings(monkeypatch)
    pref_app.ui.show()
    pref_app.on_app_restart.reset_mock()
    window = pref_app.ui.preferences_window
    field = manager.defaults_form_fields['tools_drill_cutz']
    old = field.get_value()
    saved_defaults = deepcopy(dict(pref_app.defaults))
    saved_options = deepcopy(dict(pref_app.options))
    field.set_value(-2.5)
    manager.defaults_form_fields['global_grid_major_color_light'].set_value('#12345678')
    write = pref_app.defaults.write
    monkeypatch.setattr(pref_app.defaults, 'write', Mock(side_effect=OSError('disk full')))
    dialog = answer_save_question(monkeypatch, 'Yes')
    # Window-close Yes can also ask about an appearance restart.
    dialog.addButton.side_effect = lambda text, role: dialog.clickedButton.return_value if text == 'Yes' else object()

    if route == 'save':
        assert manager.on_save_button() == 'failed'
    else:
        window.close()
    assert window.isVisible()
    assert manager.preferences_changed_flag
    assert field.get_value() == -2.5
    assert dict(pref_app.defaults) == saved_defaults
    assert dict(pref_app.options) == saved_options
    assert not stored
    pref_app.on_app_restart.assert_not_called()

    window.cancel_button.click()
    assert field.get_value() == old
    pref_app.on_preferences()
    field.set_value(-2.5)
    assert manager.on_save_button() == 'failed'
    monkeypatch.setattr(pref_app.defaults, 'write', write)
    assert manager.on_save_button() == 'ok'
    assert not window.isVisible()
    saved = AppDefaults(beta=False)
    saved.load(str(appdata / AppDefaults.defaults_filename), FakeSignal())
    assert saved['tools_drill_cutz'] == -2.5


@pytest.mark.parametrize('route', ['cancel', 'close-no', 'restore-cancel'])
def test_discard_preferences_keeps_the_last_successful_apply(pref_app, monkeypatch, route):
    _fake_settings(monkeypatch)
    manager = pref_app.preferencesUiManager
    window = pref_app.ui.preferences_window
    field = manager.defaults_form_fields['tools_drill_cutz']
    project_before = pref_app.options['tools_drill_cutz']
    field.set_value(-2.5)
    assert manager.on_save_button(save_to_file=False) == 'ok'
    field.set_value(-3.5)
    manager.set_locked({'tools_drill_cutz': 'Machine profile'}, {'tools_drill_cutz': -4.5})

    if route == 'restore-cancel':
        manager.on_restore_defaults_preferences()
        window.cancel_button.click()
    elif route == 'cancel':
        window.cancel_button.click()
    else:
        answer_save_question(monkeypatch, 'No')
        window.close()

    assert not manager.preferences_changed_flag
    manager.set_locked({})
    assert field.get_value() == -2.5
    assert pref_app.options['tools_drill_cutz'] == project_before
    assert pref_app.defaults['tools_drill_cutz'] == -2.5


def test_import_draft_is_sparse_metric_and_leaves_live_values_untouched(tmp_path):
    defaults = AppDefaults(beta=False)
    options = AppOptions(version='test', defaults=defaults)
    options.reset_from_defaults('IN')
    defaults['global_gridx'] = 42.0
    baseline = deepcopy(options.baseline)
    before = deepcopy(dict(options.options)), deepcopy(dict(defaults))
    path = tmp_path / 'inch.FlatConfig'
    path.write_text(json.dumps({'units': 'IN', 'tools_drill_cutz': -0.123456789,
                                'tools_film_scale_type': 1, 'tools_film_scale_x_entry': 2.0,
                                'global_portable': True, 'global_update_url': 'ignored'}))
    draft = options.load(str(path), FakeSignal(), baseline=defaults,
                         include_app_keys=True, keep_project_units=True)
    assert (dict(options.options), dict(defaults)) == before
    assert options.baseline == baseline
    assert draft == {'tools_drill_cutz': pytest.approx(-0.123456789 * 25.4),
                     'tools_film_scale_type': 1, 'tools_film_scale_x_entry': 2.0,
                     'global_default_units': 'IN'}


@pytest.mark.parametrize('route', ['apply', 'save', 'cancel', 'failed-save'])
def test_defaults_draft_acceptance_and_discard_preserve_project_and_disk(pref_app, tmp_path, monkeypatch, route):
    _, appdata, manager, _ = _portable_app(pref_app, tmp_path, monkeypatch, False)
    _fake_settings(monkeypatch)
    pref_app.projects = None
    manager.defaults.current_defaults = deepcopy(dict(pref_app.defaults))
    assert manager.save_defaults(silent=True) is not False
    project = deepcopy(dict(pref_app.options.options))
    old = pref_app.defaults['tools_drill_cutz']
    exact = -3.123456789
    manager.stage_defaults({'tools_drill_cutz': exact, 'tools_mill_cutz': -4.123456789})
    manager.stage_defaults({'gerber_bboxmargin': 0.123456789})
    assert manager.has_pending_edits()
    assert pref_app.defaults['tools_drill_cutz'] == old
    assert dict(pref_app.options.options) == project
    # Independent live changes must survive Discard; no old whole-defaults snapshot may undo them.
    pref_app.defaults['tools_compare_added_color'] = '#123456FF'
    manager.defaults_form_fields['tools_mill_cutz'].set_value(-5.0)
    if route in ('apply', 'save'):
        assert manager.on_save_button(save_to_file=route == 'save') == 'ok'
        assert pref_app.defaults['tools_drill_cutz'] == exact
        assert pref_app.defaults['tools_mill_cutz'] == -5.0
        assert pref_app.defaults['gerber_bboxmargin'] == 0.123456789
    else:
        if route == 'failed-save':
            write = pref_app.defaults.write
            monkeypatch.setattr(pref_app.defaults, 'write', Mock(side_effect=OSError('disk full')))
            assert manager.on_save_button() == 'failed'
            assert manager.has_pending_edits()
            assert pref_app.defaults['tools_drill_cutz'] == old
            monkeypatch.setattr(pref_app.defaults, 'write', write)
        if route == 'cancel':
            pref_app.ui.preferences_window.cancel_button.click()
        else:
            manager.discard_edits()
        assert pref_app.defaults['tools_drill_cutz'] == old
        assert pref_app.defaults['tools_compare_added_color'] == '#123456FF'
        # The quit-time save reads accepted values, not the rejected form.
        assert manager.save_defaults(silent=True) is not False
    assert dict(pref_app.options.options) == project
    loaded = AppDefaults(beta=False)
    assert loaded.load(str(appdata / AppDefaults.defaults_filename), FakeSignal())
    assert loaded['tools_drill_cutz'] == (exact if route == 'save' else old)


@pytest.mark.parametrize('draft_kind', ['import', 'restore'])
def test_waiting_defaults_never_leak_through_independent_saves(pref_app, tmp_path, monkeypatch, draft_kind):
    from appHandlers.appIO import appIO
    from appPlugins.ToolCompare.Compare import ToolCompare
    from tclCommands.TclCommandSaveSys import TclCommandSaveSys
    from PyQt6 import QtGui

    _, appdata, manager, _ = _portable_app(pref_app, tmp_path, monkeypatch, False)
    pref_app.defaults['tools_drill_cutz'] = -8.7654321
    pref_app.options['tools_drill_cutz'] = -8.7654321
    manager.defaults.current_defaults = deepcopy(dict(pref_app.defaults))
    manager.defaults_write_form()
    if draft_kind == 'restore':
        manager.on_restore_defaults_preferences()
    else:
        manager.stage_defaults({'tools_drill_cutz': -3.123456789})
    # Also leave a manual edit waiting, so workspace must not read the entire form.
    manager.defaults_form_fields['tools_mill_cutz'].set_value(-6.0)
    old_mill = pref_app.defaults['tools_mill_cutz']
    pref_app.ui_actions.on_workspace()
    pref_app.ui_actions.on_workspace_modified()
    assert pref_app.defaults['tools_drill_cutz'] == -8.7654321
    assert pref_app.defaults['tools_mill_cutz'] == old_mill
    assert manager.has_pending_edits()

    tool = QtWidgets.QWidget()
    tool.app = pref_app
    tool._colors = lambda kind: {'swatch': '#000000'}
    tool.ui = SimpleNamespace(added_swatch=object(), set_swatch=Mock())
    tool._want = {'added': True}
    tool._set_want = Mock()
    monkeypatch.setattr(QtWidgets.QColorDialog, 'getColor', lambda **kwargs: QtGui.QColor('#123456'))
    ToolCompare.on_color(tool, 'added')
    TclCommandSaveSys.execute(SimpleNamespace(app=pref_app), {}, [])
    exported = tmp_path / 'export.FlatConfig'
    monkeypatch.setattr('appHandlers.appIO.FCFileSaveDialog.get_saved_filename',
                        lambda **kwargs: (str(exported), ''))
    appIO(pref_app).on_export_preferences()
    for path in (exported, appdata / AppDefaults.defaults_filename):
        saved = json.loads(path.read_text())
        assert saved['tools_drill_cutz'] == -8.7654321
        assert saved['tools_mill_cutz'] == old_mill
        assert saved['tools_compare_added_color'] == '#123456FF'
    manager.discard_edits()
    manager.save_defaults(silent=True)
    saved = AppDefaults(beta=False)
    assert saved.load(str(appdata / AppDefaults.defaults_filename), FakeSignal())
    assert saved['tools_drill_cutz'] == -8.7654321
    assert saved['tools_compare_added_color'] == '#123456FF'
    tool.deleteLater()


def test_icon_preferences_are_saved_only_after_confirming_restart(pref_app, monkeypatch):
    window = pref_app.ui.preferences_window
    fields = pref_app.preferencesUiManager.defaults_form_fields
    assert fields['global_icon_set'].get_value() == 'classic'
    assert fields['global_icon_color_light'].get_value() == '#4d4d4d'
    assert fields['global_icon_color_dark'].get_value().lower() == '#9aa0a6'
    for theme in ('light', 'dark'):
        entry = fields[f'global_icon_secondary_{theme}']
        assert entry.button.isEnabled()
        assert entry.get_value() == fields[f'global_icon_color_{theme}'].get_value()
    changes = {
        'global_icon_set': 'circuit',
        'global_icon_color_light': '#345678',
        'global_icon_color_dark': '#abcdef',
        'global_icon_secondary_light': '#123456',
        'global_icon_secondary_dark': '#fedcba',
    }
    _fake_settings(monkeypatch)
    restart = pref_app.on_app_restart
    restart.reset_mock(side_effect=True)
    original = {key: fields[key].get_value() for key in changes}
    from PyQt6 import QtGui, QtWidgets
    combo = fields['global_icon_set']
    combo.set_value('circuit')
    combo.activated.emit(combo.currentIndex())
    for theme, primary, secondary in [('light', '#4d5157', '#0081db'), ('dark', '#e4e7eb', '#8ab4f7')]:
        entry = fields[f'global_icon_secondary_{theme}']
        assert entry.button.isEnabled()
        with monkeypatch.context() as patch:
            patch.setattr(QtWidgets.QColorDialog, 'exec', lambda dialog: 1)
            patch.setattr(QtWidgets.QColorDialog, 'selectedColor', lambda dialog: QtGui.QColor('#112233'))
            before = entry.get_value()
            entry.button.click()
            assert entry.get_value().lower().startswith('#112233')
            entry.set_value(before)
        assert fields[f'global_icon_color_{theme}'].get_value() == primary
        assert entry.get_value() == secondary
    combo.set_value('classic')
    combo.activated.emit(combo.currentIndex())
    assert fields['global_icon_color_light'].get_value() == '#4d4d4d'
    assert fields['global_icon_color_dark'].get_value().lower() == '#9aa0a6'
    for key, value in changes.items():
        fields[key].set_value(value)
    answer_save_question(monkeypatch, 'No')
    window.apply_button.click()
    restart.assert_not_called()
    for key, value in original.items():
        assert fields[key].get_value() == value
        assert pref_app.options[key] == value

    for key, value in changes.items():
        fields[key].set_value(value)
    answer_save_question(monkeypatch, 'Yes')
    window.save_button.click()
    restart.assert_called_once()
    saved = AppDefaults()
    assert saved.load(os.path.join(pref_app.data_path, AppDefaults.defaults_filename), FakeSignal())
    for key, value in changes.items():
        assert saved[key].lower() == value


@pytest.mark.parametrize('fail_save', [False, True])
def test_closed_preferences_import_saves_immediately_or_rolls_back(pref_app, tmp_path, monkeypatch, fail_save):
    from appHandlers.appIO import appIO

    _, appdata, manager, _ = _portable_app(pref_app, tmp_path, monkeypatch, False)
    _fake_settings(monkeypatch)
    pref_app.projects = None
    pref_app.ui.preferences_window.close_quietly()
    project = deepcopy(dict(pref_app.options.options))
    old = pref_app.defaults['tools_drill_cutz']
    manager.save_defaults(silent=True)
    if fail_save:
        monkeypatch.setattr(pref_app.defaults, 'write', Mock(side_effect=OSError('disk full')))
    path = tmp_path / 'import.FlatConfig'
    path.write_text(json.dumps({'units': 'IN', 'tools_drill_cutz': -0.123456789}))
    with patch('PyQt6.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(path), '')):
        appIO(pref_app).on_import_preferences()
    assert dict(pref_app.options.options) == project
    expected = old if fail_save else -0.123456789 * 25.4
    assert pref_app.defaults['tools_drill_cutz'] == expected
    saved = AppDefaults(beta=False)
    assert saved.load(str(appdata / AppDefaults.defaults_filename), FakeSignal())
    assert saved['tools_drill_cutz'] == expected
    assert not manager.has_pending_edits()


def test_workspace_signals_during_draft_display_do_not_accept_the_draft(pref_app):
    manager = pref_app.preferencesUiManager
    group = pref_app.ui.general_pref_form.general_app_set_group
    old = pref_app.defaults['global_workspace']
    group.workspace_cb.stateChanged.connect(pref_app.ui_actions.on_workspace)
    try:
        manager.stage_defaults({'global_workspace': not old})
        assert pref_app.defaults['global_workspace'] == old
        assert manager.has_pending_edits()
    finally:
        group.workspace_cb.stateChanged.disconnect(pref_app.ui_actions.on_workspace)
        manager.discard_edits()


@pytest.mark.parametrize('scope', ['defaults', 'project'])
def test_scoped_restore_and_output_colors_wait_for_apply(pref_app, monkeypatch, scope):
    manager = pref_app.preferencesUiManager
    _fake_settings(monkeypatch)
    pref_app.options.load_project({'units': 'IN'})
    manager.defaults_write_form()
    assert manager.change_scope(scope)
    keys = ('tools_film_color', 'tools_qrcode_fill_color', 'tools_qrcode_back_color')
    defaults_before = deepcopy(dict(pref_app.defaults))
    project_before = deepcopy(dict(pref_app.options.options))
    for key in keys:
        manager.defaults_form_fields[key].set_value('#123456')
        manager.defaults_form_fields[key].editingFinished.emit()
    assert dict(pref_app.defaults) == defaults_before
    assert dict(pref_app.options.options) == project_before
    assert manager.on_save_button(save_to_file=False) == 'ok'
    for key in keys:
        assert manager._source(key)[key] == '#123456'
        assert (pref_app.defaults if scope == 'project' else pref_app.options)[key] != '#123456'
    manager.on_restore_defaults_preferences()
    assert manager.has_pending_edits()
    pref_app.defaults['tools_compare_added_color'] = '#234567FF'
    assert manager.on_save_button(save_to_file=False) == 'ok'
    assert pref_app.defaults['tools_compare_added_color'] == '#234567FF'
    for key in keys:
        assert manager._source(key)[key] == pref_app.defaults.factory_defaults[key]
    assert manager._source('tools_drill_cutz')['tools_drill_cutz'] == pytest.approx(
        pref_app.defaults.factory_defaults['tools_drill_cutz'] / (25.4 if scope == 'project' else 1), rel=1e-12)


@pytest.mark.parametrize('scope', ['defaults', 'project'])
def test_scoped_film_modes_and_locked_precision(pref_app, monkeypatch, scope):
    manager = pref_app.preferencesUiManager
    _fake_settings(monkeypatch)
    pref_app.options.load_project({'units': 'IN', 'tools_film_scale_type': 1,
                                  'tools_film_scale_y_entry': 3.123456789})
    pref_app.defaults.update({'tools_film_scale_type': 0, 'tools_film_scale_y_entry': 1.23456789})
    manager.defaults_write_form()
    assert manager.change_scope(scope)
    source = manager._source('tools_film_scale_type')
    other = deepcopy(dict(pref_app.defaults if scope == 'project' else pref_app.options.options))
    y = source['tools_film_scale_y_entry']
    mode = source['tools_film_scale_type']
    manager.defaults_form_fields['tools_film_scale_type'].set_value(1 - mode)
    z_key = 'tools_mill_toolchangez'
    z = manager.defaults_form_fields[z_key]
    z.set_value(0.8765)
    manager.set_locked({z_key: 'Profile'}, {z_key: 10.0})
    assert manager.on_save_button(save_to_file=False) == 'ok'
    assert source['tools_film_scale_y_entry'] == pytest.approx(y / 25.4 if scope == 'defaults' else y)
    assert not z.isEnabled()
    manager.set_locked({})
    assert manager.on_save_button(save_to_file=False) == 'ok'
    assert source[z_key] == pytest.approx(0.8765 * (25.4 if scope == 'defaults' else 1))
    assert dict(pref_app.defaults if scope == 'project' else pref_app.options.options) == other


@pytest.mark.parametrize('answer', ['Discard', 'Cancel'])
def test_import_scope_resolution_keeps_cancelled_project_edits(pref_app, monkeypatch, answer):
    manager = pref_app.preferencesUiManager
    _fake_settings(monkeypatch)
    assert manager.change_scope('project')
    manager.defaults_form_fields['tools_drill_cutz'].set_value(-2.5)
    answer_save_question(monkeypatch, answer)
    result = manager.accept_defaults_import({'tools_drill_cutz': -3.123456789})
    assert result == ('cancelled' if answer == 'Cancel' else 'ok')
    assert manager.scope == ('project' if answer == 'Cancel' else 'defaults')
    assert manager.defaults_form_fields['tools_drill_cutz'].get_value() == pytest.approx(
        -2.5 if answer == 'Cancel' else -3.1235)
    if answer != 'Cancel':
        assert pref_app.options['tools_drill_cutz'] == -1.7


@pytest.mark.parametrize('route, answer', [
    (route, 'Cancel') for route in ('switch', 'new', 'load', 'close', 'close-all')
] + [('switch', 'Apply'), ('close', 'Apply')])
def test_project_transitions_resolve_edits_before_changing_context(pref_app, monkeypatch, route, answer):
    from tests.test_projects_manager import make_app, make_manager as make_projects

    preferences, defaults, options = make_manager()
    app = make_app()
    app.defaults, app.options = defaults, options
    app.preferencesUiManager = preferences
    preferences.ui.app = app
    preferences.inform = FakeSignal()
    _, projects = make_projects(app)
    app.projects = projects
    first = projects.active
    second = projects.add_context('Second')
    second.options = {'units': 'MM', 'gerber_bboxmargin': 0.8}
    preferences.scope = 'project'
    preferences.defaults_write_form()
    field = preferences.defaults_form_fields['gerber_bboxmargin']
    field.set_value(0.7)
    projects.ask_save = Mock(return_value='cancel')
    answer_save_question(monkeypatch, answer)
    if route == 'switch':
        result = projects.switch(second)
    elif route == 'new':
        result = projects.new()
    elif route == 'load':
        result = projects.prepare_open('board.FlatPrj')
    elif route == 'close':
        result = projects.request_close(first)
    else:
        result = projects.request_close_all()
    if answer == 'Cancel':
        assert not result
        assert projects.active is first
        assert field.get_value() == 0.7
        assert not app.should_we_save
    elif answer == 'Apply':
        if route in ('close', 'close-all'):
            assert not result
            assert app.options['gerber_bboxmargin'] == 0.7
            assert projects.is_dirty(first)
        else:
            assert result
            assert first.options['gerber_bboxmargin'] == 0.7
    assert defaults['gerber_bboxmargin'] != 0.7


def test_tcl_switch_rejects_project_edits_and_reloads_only_clean_form(pref_app, monkeypatch):
    from tests.test_projects_manager import make_app, make_manager as make_projects

    preferences, defaults, options = make_manager()
    app = make_app()
    app.defaults, app.options = defaults, options
    app.preferencesUiManager = preferences
    preferences.ui.app = app
    preferences.inform = FakeSignal()
    _, projects = make_projects(app)
    app.projects = projects
    first = projects.active
    second = projects.add_context('Second')
    second.options = {'units': 'MM', 'gerber_bboxmargin': 0.8}
    preferences.scope = 'project'
    preferences.defaults_write_form()
    field = preferences.defaults_form_fields['gerber_bboxmargin']
    field.set_value(0.7)
    monkeypatch.setattr('appGUI.preferences.PreferencesUIManager.FCMessageBox',
                        Mock(side_effect=AssertionError('no Tcl question')))
    assert not projects.switch(second, interactive=False)
    assert projects.active is first
    assert field.get_value() == 0.7
    preferences.discard_edits()
    assert projects.switch(second, interactive=False)
    assert field.get_value() == 0.8
    assert not app.should_we_save
    assert preferences.change_scope('defaults')
    field.set_value(0.6)
    assert projects.switch(first, interactive=False)
    assert field.get_value() == 0.6


def test_canvas_colors_require_restart_confirmation(pref_app, monkeypatch):
    fields = pref_app.preferencesUiManager.defaults_form_fields
    stored = _fake_settings(monkeypatch)
    colors = {
        'canvas_color_light': '#FFFFFFFF', 'grid_major_color_light': '#69696996',
        'grid_minor_color_light': '#69696942', 'canvas_color_dark': '#202124FF',
        'grid_major_color_dark': '#DEDEDE6C', 'grid_minor_color_dark': '#DEDEDE42',
    }
    window = pref_app.ui.preferences_window
    pref_app.on_app_restart.reset_mock(side_effect=True)
    for key, color in colors.items():
        entry = fields['global_' + key]
        assert entry.get_value() == color
        entry.set_value('#12345678')
    answer_save_question(monkeypatch, 'No')
    window.apply_button.click()
    pref_app.on_app_restart.assert_not_called()
    for index, (key, color) in enumerate(colors.items()):
        entry = fields['global_' + key]
        assert entry.get_value() == color
        assert pref_app.defaults['global_' + key] == color
        entry.set_value(f'#1234567{index}')
    answer_save_question(monkeypatch, 'Yes')
    window.save_button.click()
    pref_app.on_app_restart.assert_called_once()
    saved = AppDefaults()
    assert saved.load(os.path.join(pref_app.data_path, AppDefaults.defaults_filename), FakeSignal())
    for index, key in enumerate(colors):
        assert stored[key] == saved['global_' + key] == f'#1234567{index}'


def test_resolving_appearance_edits_applies_for_next_start_without_restart(pref_app, monkeypatch):
    manager = pref_app.preferencesUiManager
    stored = _fake_settings(monkeypatch)
    dark = manager.defaults_form_fields['global_grid_minor_color_dark']
    requested = '#12345678'
    dark.set_value(requested)
    dialog = answer_save_question(monkeypatch, 'Apply')
    pref_app.on_app_restart.reset_mock()
    assert manager.resolve_pending_edits()
    assert pref_app.defaults['global_grid_minor_color_dark'] == requested
    assert stored['grid_minor_color_dark'] == requested
    pref_app.on_app_restart.assert_not_called()
    dialog.exec.assert_called_once()


# ======================================================================
# issue #96 review fixes: import vs typed edits, locked keys, failed saves, exit
# ======================================================================

def _error_messages(manager):
    return [call for call in manager.inform.emit.call_args_list if str(call.args[0]).startswith('[ERROR')]


def test_import_keeps_typed_edits_of_other_keys(pref_app):
    manager = pref_app.preferencesUiManager
    manager.inform = Mock()
    form = manager.defaults_form_fields
    form['tools_cutout_z'].set_value(-1.234)
    form['tools_drill_travelz'].set_value(7.5)
    manager.accept_defaults_import({'tools_drill_cutz': -3.0, 'tools_drill_travelz': 9.0})
    manager.accept_defaults_import({'tools_drill_cutz': -4.0})
    assert form['tools_cutout_z'].get_value() == pytest.approx(-1.234)
    assert form['tools_drill_cutz'].get_value() == pytest.approx(-4.0)
    assert form['tools_drill_travelz'].get_value() == pytest.approx(9.0)
    warnings = [call for call in manager.inform.emit.call_args_list if 'tools_drill_travelz' in str(call.args[0])]
    assert len(warnings) == 1
    assert manager.on_save_button(save_to_file=False) == 'ok'
    assert pref_app.defaults['tools_cutout_z'] == pytest.approx(-1.234)
    assert pref_app.defaults['tools_drill_cutz'] == pytest.approx(-4.0)
    form['tools_cutout_z'].set_value(-2.5)
    manager.accept_defaults_import({'tools_drill_cutz': -5.0})
    assert manager.has_pending_edits()
    manager.discard_edits()
    assert form['tools_cutout_z'].get_value() == pytest.approx(-1.234)
    assert not manager.has_pending_edits()


def test_import_keeps_a_typed_film_entry_with_its_mode(pref_app):
    manager = pref_app.preferencesUiManager
    manager.inform = Mock()
    form = manager.defaults_form_fields
    form['tools_film_scale_x_entry'].set_value(5.0)
    manager.accept_defaults_import({'tools_film_scale_y_entry': 3.0})
    assert form['tools_film_scale_x_entry'].get_value() == pytest.approx(5.0)
    assert form['tools_film_scale_type'].get_value() == 0
    manager.accept_defaults_import({'tools_film_scale_type': 1})
    assert form['tools_film_scale_type'].get_value() == 1
    assert form['tools_film_scale_x_entry'].get_value() != pytest.approx(5.0)
    assert any('tools_film_scale_x_entry' in str(call.args[0]) for call in manager.inform.emit.call_args_list)


def test_import_stores_a_locked_key_and_ignores_its_hidden_edit(pref_app):
    manager = pref_app.preferencesUiManager
    field = manager.defaults_form_fields['tools_drill_cutz']
    field.set_value(-5.5)
    manager.set_locked({'tools_drill_cutz': 'profile'}, {'tools_drill_cutz': -9.0})
    manager.accept_defaults_import({'tools_drill_cutz': -3.0})
    assert field.get_value() == pytest.approx(-9.0)
    assert manager.on_save_button(save_to_file=False) == 'ok'
    assert pref_app.defaults['tools_drill_cutz'] == pytest.approx(-3.0)
    manager.set_locked({})
    assert field.get_value() == pytest.approx(-3.0)
    assert manager.on_save_button(save_to_file=False) == 'ok'
    assert pref_app.defaults['tools_drill_cutz'] == pytest.approx(-3.0)


def test_failed_apply_shows_one_error_and_restores_the_class_defaults(pref_app, monkeypatch):
    manager = pref_app.preferencesUiManager
    manager.inform = Mock()
    manager.defaults_form_fields['tools_cutout_z'].set_value(-1.2)
    blocked = os.path.join(manager.data_path, AppDefaults.defaults_filename)
    manager.defaults.blocked_save_path = blocked
    try:
        assert manager.on_save_button(save_to_file=True) == 'failed'
    finally:
        manager.defaults.blocked_save_path = None
    assert len(_error_messages(manager)) == 1
    manager.inform.reset_mock()
    before = manager.defaults['excellon_zeros']
    manager.accept_defaults_import({'excellon_zeros': 'T' if before == 'L' else 'L'})
    monkeypatch.setattr(manager.defaults, 'write', Mock(side_effect=OSError('read only')))
    assert manager.on_save_button(save_to_file=True) == 'failed'
    assert len(_error_messages(manager)) == 1
    assert manager.defaults['excellon_zeros'] == before
    assert Excellon.defaults['zeros'] == before
    manager.inform.reset_mock()
    monkeypatch.setattr(manager, 'defaults_read_form', Mock(side_effect=RuntimeError('bad form')))
    assert manager.on_save_button(save_to_file=False) == 'failed'
    assert len(_error_messages(manager)) == 1
    manager.inform.reset_mock()
    pref_app.options.options['units'] = 'MM'
    manager.scope = 'project'
    assert manager.on_save_button(save_to_file=False) == 'failed'
    assert len(_error_messages(manager)) == 1


def _exit_dialog(monkeypatch, answers):
    answers = iter(answers)
    buttons = {}
    dialog = MagicMock()
    dialog.addButton.side_effect = lambda text, role: buttons.setdefault(text, object())
    dialog.clickedButton.side_effect = lambda: buttons[next(answers)]
    monkeypatch.setattr('appGUI.preferences.PreferencesUIManager.FCMessageBox', lambda **kwargs: dialog)
    return dialog, buttons


def test_exit_save_failure_asks_retry_leave_or_cancel(pref_app, monkeypatch):
    manager = pref_app.preferencesUiManager
    write = Mock(side_effect=OSError('read only'))
    monkeypatch.setattr(manager.defaults, 'write', write)
    dialog, buttons = _exit_dialog(monkeypatch, ['Retry', 'Cancel'])
    assert manager.save_defaults_before_exit() is False
    assert write.call_count == 2
    dialog.setDefaultButton.assert_called_with(buttons['Retry'])
    _exit_dialog(monkeypatch, ['Quit without saving'])
    assert manager.save_defaults_before_exit() is True
    _exit_dialog(monkeypatch, ['Restart without saving'])
    assert manager.save_defaults_before_exit(restart=True) is True
    write.side_effect = [OSError('read only'), None]
    _exit_dialog(monkeypatch, ['Retry'])
    assert manager.save_defaults_before_exit() is True
    monkeypatch.setattr('appGUI.preferences.PreferencesUIManager.FCMessageBox',
                        Mock(side_effect=AssertionError('no question')))
    write.side_effect = OSError('read only')
    pref_app.headless = True
    assert manager.save_defaults_before_exit() is False
    pref_app.headless = False
    manager.defaults.blocked_save_path = os.path.join(manager.data_path, AppDefaults.defaults_filename)
    write.reset_mock()
    try:
        assert manager.save_defaults_before_exit() is True
    finally:
        manager.defaults.blocked_save_path = None
    write.assert_not_called()


PROFILE_KEY = 'tools_drill_cutz'


def _switch_units(pref_app, units):
    """Change the project units without refreshing the form (a pending edit keeps the form in its old units)."""
    pref_app.options.options['units'] = units


@pytest.mark.parametrize('order', ['lock-import', 'import-lock'])
def test_unlock_shows_the_waiting_import_in_display_units(pref_app, order):
    manager = pref_app.preferencesUiManager
    pref_app.options.load_project({'units': 'IN'})
    manager.defaults_write_form()
    field = manager.defaults_form_fields[PROFILE_KEY]
    live = pref_app.defaults[PROFILE_KEY]
    incoming = -3.123456789
    if order == 'lock-import':
        manager.set_locked({PROFILE_KEY: 'Profile'}, {PROFILE_KEY: -9.0})
        manager.stage_defaults({PROFILE_KEY: incoming})
    else:
        manager.stage_defaults({PROFILE_KEY: incoming})
        manager.set_locked({PROFILE_KEY: 'Profile'}, {PROFILE_KEY: -9.0})
    manager.set_locked({})
    assert field.get_value() == pytest.approx(incoming / 25.4, abs=1e-4)
    assert PROFILE_KEY not in manager._edited_values()
    assert pref_app.defaults[PROFILE_KEY] == live
    assert manager.on_save_button(save_to_file=False) == 'ok'
    assert pref_app.defaults[PROFILE_KEY] == incoming
    assert not manager.has_pending_edits()


def test_unlock_with_a_waiting_import_keeps_typed_edits_and_discard(pref_app):
    manager = pref_app.preferencesUiManager
    field = manager.defaults_form_fields[PROFILE_KEY]
    live = pref_app.defaults[PROFILE_KEY]
    lock = lambda: manager.set_locked({PROFILE_KEY: 'Profile'}, {PROFILE_KEY: -9.0})

    # typed after the unlock wins
    lock()
    manager.stage_defaults({PROFILE_KEY: -3.0})
    manager.set_locked({})
    field.set_value(-4.0)
    manager.on_save_button(save_to_file=False)
    assert pref_app.defaults[PROFILE_KEY] == -4.0

    # typed after the import, hidden by the lock, still wins on unlock
    manager.stage_defaults({PROFILE_KEY: -3.0})
    field.set_value(-6.0)
    lock()
    manager.set_locked({})
    manager.on_save_button(save_to_file=False)
    assert pref_app.defaults[PROFILE_KEY] == -6.0

    # typed before the import and replaced by it does not come back
    field.set_value(-5.5)
    lock()
    manager.stage_defaults({PROFILE_KEY: -3.0})
    manager.set_locked({})
    manager.on_save_button(save_to_file=False)
    assert pref_app.defaults[PROFILE_KEY] == -3.0

    # discard: the live value shows after the unlock
    live = pref_app.defaults[PROFILE_KEY]
    lock()
    manager.stage_defaults({PROFILE_KEY: -1.0})
    manager.discard_edits()
    manager.set_locked({})
    assert field.get_value() == live
    assert not manager.has_pending_edits()


def test_unlock_shows_the_waiting_film_pair(pref_app):
    manager = pref_app.preferencesUiManager
    pref_app.options.load_project({'units': 'IN'})
    manager.defaults_write_form()
    entry = manager.defaults_form_fields['tools_film_scale_x_entry']
    manager.set_locked({'tools_film_scale_x_entry': 'Profile'}, {'tools_film_scale_x_entry': 1.0})
    manager.stage_defaults({'tools_film_scale_type': 0, 'tools_film_scale_x_entry': 3.1234})
    manager.set_locked({})
    assert entry.get_value() == pytest.approx(3.1234 / 25.4, abs=1e-4)
    manager.on_save_button(save_to_file=False)
    assert pref_app.defaults['tools_film_scale_x_entry'] == 3.1234
    assert pref_app.defaults['tools_film_scale_type'] == 0


def test_an_import_warns_about_a_replaced_hidden_edit_only(pref_app):
    manager = pref_app.preferencesUiManager
    field = manager.defaults_form_fields[PROFILE_KEY]
    replaced = lambda: [str(call) for call in manager.inform.emit.call_args_list if 'import replaced' in str(call)]
    field.set_value(-5.5)
    manager.set_locked({PROFILE_KEY: 'Profile'}, {PROFILE_KEY: -9.0})
    manager.inform.emit.reset_mock()
    manager.stage_defaults({'tools_drill_travelz': 7.0})
    assert not replaced()
    manager.stage_defaults({PROFILE_KEY: -3.0})
    assert len(replaced()) == 1 and PROFILE_KEY in replaced()[0]
    manager.set_locked({})
    manager.discard_edits()
    field.set_value(-5.5)
    manager.set_locked({PROFILE_KEY: 'Profile'}, {PROFILE_KEY: -9.0})
    manager.inform.emit.reset_mock()
    manager.on_restore_defaults_preferences()
    assert not replaced()
    manager.set_locked({})      # the lock state leaks into the next test


@pytest.mark.parametrize('key, typed, mode', [(PROFILE_KEY, -5.123, None), ('tools_film_scale_x_entry', 3.1234, 0)])
def test_a_typed_value_survives_a_units_change_exactly(pref_app, key, typed, mode):
    manager = pref_app.preferencesUiManager
    field = manager.defaults_form_fields[key]
    original = pref_app.defaults[key]

    def begin():
        manager.discard_edits()
        _switch_units(pref_app, 'MM')
        pref_app.defaults[key] = original
        manager.discard_edits()
        if mode is not None:
            manager.defaults_form_fields['tools_film_scale_type'].set_value(mode)
        field.set_value(typed)

    try:
        # the units change while the number waits; an import of another key rewrites the form in inches
        begin()
        _switch_units(pref_app, 'IN')
        manager.stage_defaults({'tools_drill_travelz': 7.0})
        assert field.get_value() != typed
        manager.on_save_button(save_to_file=False)
        assert pref_app.defaults[key] == pytest.approx(typed, abs=1e-12)
        assert not manager.has_pending_edits()

        # a second import after another units change and a lock/unlock cycle keep the original number
        begin()
        _switch_units(pref_app, 'IN')
        manager.stage_defaults({'tools_drill_travelz': 7.0})
        _switch_units(pref_app, 'MM')
        manager.stage_defaults({'tools_drill_travelz': 8.0})
        manager.set_locked({'tools_cutout_z': 'Profile'}, {'tools_cutout_z': -1.0})
        manager.set_locked({})
        manager.on_save_button(save_to_file=False)
        assert pref_app.defaults[key] == pytest.approx(typed, abs=1e-12)

        # a retyped field wins, also over a later units change
        begin()
        _switch_units(pref_app, 'IN')
        manager.stage_defaults({'tools_drill_travelz': 7.0})
        field.set_value(0.5)
        manager.on_save_button(save_to_file=False)
        assert pref_app.defaults[key] == pytest.approx(0.5 * 25.4, abs=1e-12)
        begin()
        _switch_units(pref_app, 'IN')
        manager.stage_defaults({'tools_drill_travelz': 7.0})
        field.set_value(0.5)
        _switch_units(pref_app, 'MM')
        manager.stage_defaults({'tools_drill_travelz': 8.0})
        manager.on_save_button(save_to_file=False)
        assert pref_app.defaults[key] == pytest.approx(0.5 * 25.4, abs=1e-12)
    finally:
        _switch_units(pref_app, 'MM')
        manager.discard_edits()

def test_a_hidden_edit_made_after_an_import_survives_an_apply_while_locked(pref_app):
    manager = pref_app.preferencesUiManager
    field = manager.defaults_form_fields[PROFILE_KEY]
    manager.stage_defaults({PROFILE_KEY: -3.0})
    field.set_value(-5.123)
    manager.set_locked({PROFILE_KEY: 'Profile'}, {PROFILE_KEY: -9.0})
    assert manager.on_save_button(save_to_file=False) == 'ok'
    assert pref_app.defaults[PROFILE_KEY] == -3.0
    manager.set_locked({})
    assert field.get_value() == -5.123
    assert manager.on_save_button(save_to_file=False) == 'ok'
    assert pref_app.defaults[PROFILE_KEY] == -5.123


def test_quit_application_follows_the_preferences_save(pref_app, monkeypatch):
    from appHandlers.appLifecycle import AppLifecycle

    class Reached(Exception):
        pass

    manager = pref_app.preferencesUiManager
    monkeypatch.setattr(pref_app, 'headless', False)
    app = SimpleNamespace(preferencesUiManager=manager, log=Mock(), script_state='', geo_editor=None, headless=False,
                          inform=Mock(), call_source='app', new_launch=None, ui=Mock())
    app.ui.hide.side_effect = Reached
    lifecycle = SimpleNamespace(app=app, inform=app.inform, defaults=manager.defaults, options=pref_app.options,
                                log=Mock(), _confirm_tools_database=lambda: True)
    # a file that a failed legacy import blocks: the quit goes on
    monkeypatch.setattr(manager.defaults, 'blocked_save_path',
                        os.path.join(manager.data_path, AppDefaults.defaults_filename))
    with pytest.raises(Reached):
        AppLifecycle.quit_application(lifecycle)
    monkeypatch.setattr(manager.defaults, 'blocked_save_path', None)
    app.ui.hide.reset_mock()
    # an ordinary write failure and Cancel: the app stays open and visible
    monkeypatch.setattr(manager.defaults, 'write', Mock(side_effect=OSError('read only')))
    _exit_dialog(monkeypatch, ['Cancel'])
    assert AppLifecycle.quit_application(lifecycle) is False
    app.ui.hide.assert_not_called()
    # the quit for the updater asked and saved before the launch: it neither asks nor depends on the save
    monkeypatch.setattr('appGUI.preferences.PreferencesUIManager.FCMessageBox',
                        Mock(side_effect=AssertionError('no question')))
    with pytest.raises(Reached):
        AppLifecycle.quit_application(lifecycle, mode='updater')


def test_restart_that_stops_shows_the_tray_icon_again(monkeypatch):
    import appTranslation
    tray = Mock()
    manager = Mock()
    manager.save_defaults_before_exit.return_value = False
    app = SimpleNamespace(trayIcon=tray, options={'global_systray_icon': True}, defaults={}, preferencesUiManager=manager)
    monkeypatch.setattr(appTranslation, 'save_before_restart', lambda _app: True)
    assert appTranslation.restart_program(app) is False
    tray.show.assert_called_once()


def test_save_sys_reports_failures_to_tcl(pref_app, monkeypatch):
    from tclCommands.TclCommandSaveSys import TclCommandSaveSys
    manager = pref_app.preferencesUiManager
    raised = Mock(side_effect=ValueError)
    command = SimpleNamespace(app=pref_app, parse_bool=TclCommandSaveSys.parse_bool, raise_tcl_error=raised)
    monkeypatch.setattr(manager.defaults, 'write', Mock(side_effect=OSError('read only')))
    with pytest.raises(ValueError):
        TclCommandSaveSys.execute(command, {}, [])
    with pytest.raises(ValueError):
        TclCommandSaveSys.execute(command, {'project': '1'}, [])
    assert raised.call_count == 2
    raised.reset_mock()
    manager.defaults_form_fields['tools_cutout_z'].set_value(-1.234)
    with pytest.raises(ValueError):
        TclCommandSaveSys.execute(command, {'project': 'true'}, [])
    assert 'pending' in raised.call_args.args[0]
    manager.discard_edits()
    monkeypatch.undo()
    assert TclCommandSaveSys.execute(command, {'project': '0'}, []) is None


def test_app_log_persists_unicode_once_and_rotates_without_removing_other_handlers(tmp_path):
    stream = io.StringIO()
    external = logging.StreamHandler(stream)
    logger = logging.getLogger('base')
    logger.addHandler(external)
    try:
        configure_logging(tmp_path, headless=True, max_bytes=1024, backup_count=2)
        configure_logging(tmp_path, headless=True)
        logger.warning('persisted Ω warning')
        logging.getLogger('vispy').error('persisted rendering error')
        logging.getLogger('appPlugins.Common.ecut.ecut_controller').warning('persisted E-Cut warning')
        logging.getLogger('services.updater.common').error('persisted updater error')
        flush_logging()
        text = (tmp_path / 'log.txt').read_text(encoding='utf-8')
        assert text.count('persisted Ω warning') == 1
        assert text.count('persisted rendering error') == 1
        assert text.count('persisted E-Cut warning') == 1
        assert text.count('persisted updater error') == 1
        assert 'persisted Ω warning' in stream.getvalue()
        for i in range(50):
            logger.warning('rotation %d %s', i, 'x' * 100)
        flush_logging()
        files = list(tmp_path.glob('log.txt*'))
        assert len(files) == 3
        assert all(path.stat().st_size < 1300 for path in files)
    finally:
        logger.removeHandler(external)


@pytest.mark.parametrize('failure', ['open', 'rotate'])
def test_unwritable_app_log_keeps_console_and_reports_failure(tmp_path, capsys, monkeypatch, failure):
    if failure == 'open':
        blocked = tmp_path / 'not-a-folder'
        blocked.write_text('occupied')
        configure_logging(blocked, headless=True)
    else:
        configure_logging(tmp_path, headless=True, max_bytes=128)
        logging.getLogger('base').warning('first warning')
        monkeypatch.setattr(os, 'rename', Mock(side_effect=PermissionError('log backup is locked')))
    logging.getLogger('base').warning('console survives file failure')
    error = capsys.readouterr().err
    assert 'console survives file failure' in error
    assert 'log' in error.lower()


def test_show_app_log_reports_real_open_result(tmp_path, monkeypatch, subtests):
    for outcome in ('missing', 'unreadable', 'rejected', 'opened'):
        with subtests.test(outcome):
            folder = tmp_path / outcome
            folder.mkdir()
            path = folder / 'a space Ω.txt'
            if outcome == 'unreadable':
                path.mkdir()
            elif outcome != 'missing':
                path.write_text('error', encoding='utf-8')
            opened = []
            monkeypatch.setattr(QtGui.QDesktopServices, 'openUrl',
                                lambda url: opened.append(url) or outcome == 'opened')
            messages = []
            action = SimpleNamespace(app=SimpleNamespace(log_path=lambda: str(path)),
                                     inform=SimpleNamespace(emit=messages.append))
            AppUIActions.on_show_log(action)
            assert ('[success]' in messages[-1]) == (outcome == 'opened')
            if opened:
                assert opened[0].isLocalFile()
                assert os.path.normpath(opened[0].toLocalFile()) == str(path)


def test_canvas_grid_options_round_trip_with_1p0_defaults(tmp_path):
    """The opt-in canvas options (issue #114) keep the 1.0 defaults and survive a save/load round trip."""
    defaults = AppDefaults(beta=False, version="1.0")
    # the factory defaults keep the 1.0 appearance and behaviour
    assert defaults['global_axis_color'] == '#AA0000FF'
    assert defaults['global_grid_snap_sync'] is False
    assert defaults['global_grid_major_every'] == 10
    assert defaults['global_grid_contrast'] == pytest.approx(1.0)
    assert defaults['global_grid_scaling_mode'] == 'decimal'
    assert defaults['global_origin_marker'] is False
    assert defaults['global_origin_stub_x_color'] == '#D23B2E'
    assert defaults['global_origin_stub_y_color'] == '#8DC63F'
    assert defaults['global_origin_stub_length'] == 90
    assert defaults['global_origin_ring_radius'] == 8
    assert defaults['global_canvas_gradient'] is False
    assert defaults['global_canvas_gradient_top_color'] == ''
    assert defaults['global_canvas_gradient_bottom_color'] == ''

    values = {'global_grid_snap_sync': True, 'global_grid_major_every': 4, 'global_grid_contrast': 1.5,
              'global_grid_scaling_mode': 'one_two_five', 'global_origin_marker': True,
              'global_origin_stub_x_color': '#123456FF', 'global_origin_stub_y_color': '#654321FF',
              'global_origin_stub_length': 120, 'global_origin_ring_radius': 12,
              'global_canvas_gradient': True, 'global_canvas_gradient_top_color': '#112233FF',
              'global_canvas_gradient_bottom_color': '#445566FF'}
    for key, value in values.items():
        defaults[key] = value
    filename = tmp_path / 'current_defaults.FlatConfig'
    defaults.write(str(filename))

    loaded = AppDefaults(beta=False, version="2.0")
    loaded.load(str(filename), FakeSignal())
    for key, value in values.items():
        assert loaded[key] == value, key
    # an untouched option keeps its factory value after the round trip
    assert loaded['global_axis_color'] == '#AA0000FF'
