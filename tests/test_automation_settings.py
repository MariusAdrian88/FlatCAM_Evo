import json
from types import SimpleNamespace

import pytest

from appCommon.machine_profile.profile import MachineProfile, save_profile
from appMCP import Settings


@pytest.fixture
def client(tmp_path):
    options = dict(units='MM', tools_iso_passes=2, tools_iso_overlap=10, gerber_solid=True,
                   global_machine_profiles_folder=str(tmp_path), global_token='secret')
    return SimpleNamespace(app=SimpleNamespace(options=options, preprocessors={'Mill': object()}))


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
