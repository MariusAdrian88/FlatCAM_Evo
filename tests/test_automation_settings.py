import json
from types import SimpleNamespace

import pytest

from appCommon.machine_profile.profile import MachineProfile, save_profile
from appMCP import Settings
from appMCP.Records import Record


@pytest.fixture
def client(tmp_path):
    options = dict(units='MM', tools_iso_passes=2, tools_iso_overlap=10, gerber_solid=True,
                   global_machine_profiles_folder=str(tmp_path), global_token='secret')
    return SimpleNamespace(app=SimpleNamespace(options=options, preprocessors={'Mill': object()}), record=Record())


def test_preferences_are_scoped_and_reversible(client):
    def call(action, **args):
        return Settings.dispatch(client, 'flatcam_' + action, args)

    result = call('list_preferences', query='iso', limit=1)
    assert len(result['preferences']) == 1 and result['total'] == 2
    assert 'secret' not in json.dumps(call('list_preferences'))
    for key, value in [('global_token', 1), ('tools_iso_passes', True), ('tools_iso_passes', 0),
                       ('tools_iso_overlap', float('nan')), ('tools_iso_overlap', 100), ('gerber_solid', False)]:
        with pytest.raises(ValueError):
            call('override_preference', key=key, value=value)
    with pytest.raises(ValueError):
        call('get_preference', key='global_machine_profiles_folder')
    call('override_preference', key='tools_iso_passes', value=4)
    assert call('get_preference', key='tools_iso_passes')['value'] == 4
    assert client.app.options['tools_iso_passes'] == 2
    call('reset_preferences')
    assert call('get_preference', key='tools_iso_passes')['value'] == 2


def test_read_only_catalogs(client, tmp_path):
    save_profile(MachineProfile(name='Bench', bed_x=120, calibration={'token': 'secret'}), str(tmp_path))
    result = Settings.dispatch(client, 'flatcam_get_machine_profile', dict(name='Bench'))
    assert result['profile']['bed_x'] == 120
    assert 'secret' not in json.dumps(result)
    assert Settings.dispatch(client, 'flatcam_list_machine_profiles', {})['total'] == 1
    assert Settings.dispatch(client, 'flatcam_describe_preprocessor', dict(name='Mill'))['name'] == 'Mill'
    database = tmp_path / 'tools.json'
    data = dict(tool_target=0, token='secret', tools_mill_tool_shape=0, tools_mill_job_type=0,
                tools_mill_offset_type=0, tools_mill_offset_value=0.0, tools_cutout_gap_type=0)
    records = {'1': dict(name='Bit', tooldia=0.5, data=data)}
    database.write_text(json.dumps(records))
    client.app.tools_database_path = lambda: str(database)
    result = Settings.dispatch(client, 'flatcam_find_tools', dict(diameter=0.5))
    assert result['tools'][0]['name'] == 'Bit'
    assert 'secret' not in json.dumps(result)
    assert Settings.dispatch(client, 'flatcam_get_tool', dict(id='1'))['tool']['diameter'] == 0.5
    assert json.loads(database.read_text()) == records


def test_approved_settings_inventory(client, tmp_path, monkeypatch):
    from appMCP import Files, Projects
    from appGUI import machine_profile_ui

    granted = {'inspect', 'settings', 'read_file', 'save_file'}
    def require(permission):
        if permission not in granted:
            raise PermissionError(permission)

    client.require = require
    client.app.projects = SimpleNamespace(active=object())
    client.app.grbl_sender_tool = SimpleNamespace(machine_connected=lambda: False)
    client.app.version = '1.15'
    client.app.data_path = str(tmp_path)
    client.app.defaults = {}
    client.app.recent = ['file']
    client.app.recent_projects = ['project']
    client.app.flush_recent_items = lambda: None
    approved = []

    real_confirm = Projects._confirm

    def confirm(client, context, permissions, text, action, name, args):
        if name == 'flatcam_export_preferences':
            return real_confirm(client, context, permissions, text, action, name, args).result()
        approved.append((permissions, action))
        return 'pending'

    monkeypatch.setattr(Projects, '_confirm', confirm)
    monkeypatch.setattr(machine_profile_ui, 'on_selector_changed',
                        lambda app, name: app.options.update(global_machine_profile=name))
    monkeypatch.setattr(machine_profile_ui, 'refresh_profile_selector', lambda app: None)
    save_profile(MachineProfile(name='Bench', bed_x=120), str(tmp_path))
    assert Settings.dispatch(client, 'flatcam_select_machine_profile', {'name': 'Bench'}) == 'pending'
    assert 'global_machine_profile' not in client.app.options
    approved.pop()[1]()
    assert client.app.options['global_machine_profile'] == 'Bench'
    with pytest.raises(ValueError):
        Settings.dispatch(client, 'flatcam_select_machine_profile', {'name': '../Bench'})
    Settings.dispatch(client, 'flatcam_select_machine_profile', {'name': 'Bench'})
    client.app.grbl_sender_tool.machine_connected = lambda: True
    with pytest.raises(ValueError):
        approved.pop()[1]()
    client.app.grbl_sender_tool.machine_connected = lambda: False
    assert Settings.dispatch(client, 'flatcam_application_version', {})['version'] == '1.15'
    assert 'global_token' not in json.dumps(Settings.dispatch(client, 'flatcam_discover_options', {}))
    assert Settings.dispatch(client, 'flatcam_application_paths', {})['paths']['data'] == str(tmp_path)
    path = tmp_path / 'preferences.json'
    # an export asks for the folder, not for the call
    asked = []
    monkeypatch.setattr(Projects, '_ready', lambda client, context: None)
    monkeypatch.setattr(Files, '_confirm', lambda app, text: bool(asked.append(text)))
    client.app.ui = None
    declined = Settings.dispatch(client, 'flatcam_export_preferences', {'path': str(path)})
    assert declined['code'] == 'cancelled' and not path.exists()

    def during_question(app, text):
        (tmp_path / 'race.json').write_text('keep')
        return True

    monkeypatch.setattr(Files, '_confirm', during_question)
    result = Settings.dispatch(client, 'flatcam_export_preferences', {'path': str(tmp_path / 'race.json')})
    assert result['status'] == 'error' and (tmp_path / 'race.json').read_text() == 'keep'
    monkeypatch.setattr(Files, '_confirm', lambda app, text: True)
    assert Settings.dispatch(client, 'flatcam_export_preferences', {'path': str(path)})['status'] == 'ok'
    assert not approved
    assert 'secret' not in path.read_text()
    with pytest.raises(ValueError):
        Settings.dispatch(client, 'flatcam_export_preferences', {'path': str(path)})
    path.write_text(json.dumps({'tools_iso_passes': 8}))
    granted.remove('read_file')
    with pytest.raises(PermissionError):
        Settings.dispatch(client, 'flatcam_import_preferences', {'path': str(path)})
    granted.add('read_file')
    Settings.dispatch(client, 'flatcam_import_preferences', {'path': str(path)})
    permissions, action = approved.pop()
    assert 'read_file' in permissions
    action()
    assert client.settings_overrides['tools_iso_passes'] == 8
    assert client.app.options['tools_iso_passes'] == 2
    Settings.dispatch(client, 'flatcam_import_preferences', {'path': str(path)})
    permissions, action = approved.pop()
    path.write_text(json.dumps({'tools_iso_passes': 9}))
    with pytest.raises(ValueError):
        action()
    assert client.settings_overrides['tools_iso_passes'] == 8
    path.write_text(json.dumps({'global_token': 'bad'}))
    with pytest.raises(ValueError):
        Settings.dispatch(client, 'flatcam_import_preferences', {'path': str(path)})
    Settings.dispatch(client, 'flatcam_clear_recent', {'kind': 'files'})
    assert client.app.recent == ['file']
    action = approved.pop()[1]
    granted.remove('settings')
    with pytest.raises(PermissionError):
        action()
    assert client.app.recent == ['file']
    granted.add('settings')
    action()
    assert client.app.recent == [] and client.app.recent_projects == ['project']
    Settings.dispatch(client, 'flatcam_clear_recent', {'kind': 'projects'})
    approved.pop()[1]()
    assert client.app.recent_projects == []
    for unsafe in ('relative.json', str(tmp_path / '..' / 'escape.json'), str(tmp_path / 'script.py')):
        with pytest.raises(ValueError):
            Settings.dispatch(client, 'flatcam_export_preferences', {'path': unsafe})


def test_native_paths_and_preference_persistence(client, tmp_path, monkeypatch):
    from appMCP import Projects

    granted = {'inspect', 'settings', 'save_file'}
    pending = []
    saved = []
    dirty = [False]
    cwd = []

    def require(permission):
        if permission not in granted:
            raise PermissionError(permission)

    client.require = require
    client.runner = SimpleNamespace(permissions=dict(settings=True, save_file=True))
    client.app.projects = SimpleNamespace(active=object())
    client.app.shell = SimpleNamespace(tcl=SimpleNamespace(call=lambda *args: cwd.append(args)))
    client.app.options['global_tcl_path'] = ''
    client.app.preferencesUiManager = SimpleNamespace(
        has_pending_edits=lambda: dirty[0], save_defaults=lambda: saved.append('defaults'),
        use_project_settings=lambda: saved.append('project'))
    monkeypatch.setattr(Projects, '_confirm',
                        lambda client, context, permissions, text, action, name, args: pending.append(action))
    assert Settings.dispatch(client, 'flatcam_get_path', {})['path'] == ''
    Settings.dispatch(client, 'flatcam_set_path', {'path': str(tmp_path)})
    assert not cwd and client.app.options['global_tcl_path'] == ''
    pending.pop()()
    assert Settings.dispatch(client, 'flatcam_get_path', {})['path'] == str(tmp_path)
    assert cwd == [('cd', str(tmp_path))]
    for path in ('relative', str(tmp_path / 'missing'), str(tmp_path / '..')):
        with pytest.raises(ValueError):
            Settings.dispatch(client, 'flatcam_set_path', {'path': path})
    vanished = tmp_path / 'vanished'
    vanished.mkdir()
    Settings.dispatch(client, 'flatcam_set_path', {'path': str(vanished)})
    vanished.rmdir()
    with pytest.raises(ValueError):
        pending.pop()()
    assert client.app.options['global_tcl_path'] == str(tmp_path)
    for tool, expected in (('save_sys', 'defaults'), ('save', 'defaults'),
                           ('use_project_settings_as_preferences', 'project')):
        Settings.dispatch(client, 'flatcam_' + tool, {})
        assert saved == []
        action = pending.pop()
        granted.remove('save_file')
        with pytest.raises(PermissionError):
            action()
        granted.add('save_file')
        dirty[0] = True
        with pytest.raises(ValueError):
            action()
        dirty[0] = False
        action()
        assert saved.pop() == expected
        assert client.runner.permissions == dict(settings=True, save_file=True)
    dirty[0] = True
    with pytest.raises(ValueError):
        Settings.dispatch(client, 'flatcam_save_sys', {})
    assert pending == [] and saved == []
    dirty[0] = False
    client.app.preferencesUiManager.save_defaults = lambda: False
    Settings.dispatch(client, 'flatcam_save', {})
    with pytest.raises(ValueError):
        pending.pop()()


def test_read_only_aperture_library(client, tmp_path):
    from appCommon.ToolDatabase import write_database, write_apertures

    path = tmp_path / 'library.sqlite'
    write_database(str(path), {}, units='MM')
    write_apertures(str(path), {10: dict(type='C', units='MM', size=0.5, autoload=True)}, expected={})
    client.app.tools_database_path = lambda: str(path)
    client.require = lambda permission: None
    before = path.read_bytes()
    result = Settings.dispatch(client, 'flatcam_list_aperture_library', {})
    assert result['apertures'] == [dict(name='10', type='C', units='MM', size=0.5, autoload=True)]
    assert path.read_bytes() == before
