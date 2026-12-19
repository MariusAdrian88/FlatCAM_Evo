import json

import pytest
from shapely import LineString, Point

from test_automation import real_app


@pytest.mark.parametrize('kind', ['geometry', 'excellon'])
def test_generate_and_inspect_job(real_app, kind, monkeypatch, tmp_path):
    from appMCP import Gcode
    from appMCP.Gerber import Client

    app = real_app
    client = Client(app)
    monkeypatch.setattr(client.runner, 'permissions', dict(inspect=True, create=True, save_file=True))
    name = 'mcp_' + kind
    if kind == 'geometry':
        app.app_obj.new_geometry_object(name)
        obj = app.collection.get_by_name(name)
        obj.tools[1]['solid_geometry'] = [LineString([(1, 1), (4, 5)])]
    else:
        def initialize(obj, app_obj):
            obj.tools = {1: dict(tooldia=0.8, drills=[Point(2, 3)], slots=[], solid_geometry=[])}
            obj.create_geometry()

        app.app_obj.new_object(kind, name, initialize, plot=False)

    def call(tool, **args):
        result = Gcode.dispatch(client, 'flatcam_' + tool, args)
        json.dumps(result, allow_nan=False)
        return result

    generated = call('generate_gcode', names=[name])
    assert generated['status'] == 'ok', generated
    target = dict(names=[generated['name']])
    info = call('inspect_gcode', **target)
    assert info['line_count'] > 2 and info['units']
    section = call('gcode_section', **target, start=2, count=2)
    assert len(section['lines']) == 2
    assert call('gcode_section', **target, count=501)['status'] == 'error'
    assert call('check_gcode', **target)['check'] == 'not_checked'
    assert call('machine_status')['cached'] is True
    path = tmp_path / (name + '.nc')
    monkeypatch.setattr(app.automation_tool, '_confirm_dialog', lambda text: False)
    assert call('export_gcode', **target, path=str(path))['status'] == 'error'
    assert not path.exists()

    def revoke(text):
        client.runner.permissions['save_file'] = False
        return True

    monkeypatch.setattr(app.automation_tool, '_confirm_dialog', revoke)
    assert call('export_gcode', **target, path=str(path))['status'] == 'error'
    assert not path.exists()
    client.runner.permissions['save_file'] = True
    monkeypatch.setattr(app.automation_tool, '_confirm_dialog', lambda text: True)
    assert call('export_gcode', **target, path=str(path))['status'] == 'ok'
    assert path.read_text(encoding='utf-8').splitlines()[1:3] == section['lines']
    assert call('export_gcode', **target, path=str(path))['status'] == 'error'
