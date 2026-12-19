from test_automation import _pump_until, real_app

from appMCP import Files
from appMCP.Gerber import Client


def test_image_photo_and_film(real_app, monkeypatch, tmp_path):
    from PIL import Image

    app = real_app
    client = Client(app)
    monkeypatch.setattr(app.automation, 'permissions', dict(
        app.automation.permissions, inspect=True, create=True, read_file=True, save_file=True))
    monkeypatch.setattr(Files, '_confirm', lambda *args: True)
    image = tmp_path / 'art.png'
    Image.new('RGB', (32, 32), 'black').save(image)
    result = Files.dispatch(client, 'file_import', dict(path=str(image)))
    assert result['status'] == 'ok', result
    film = tmp_path / 'film.pdf'
    result = Files.dispatch(client, 'file_export_film', dict(path=str(film), name=image.name))
    assert result['status'] == 'ok' and film.read_bytes().startswith(b'%PDF'), result
    result = Files.dispatch(client, 'file_import', dict(path=str(film)))
    assert result['status'] == 'ok', result
    assert result['completed'][0]['objects'][0]['kind'] == 'gerber'
    result = Files.dispatch(client, 'file_import_photocarve', dict(path=str(image)))
    assert result['status'] == 'ok', result
    assert app.collection.get_by_name('art_photocarve').obj_options['photocarve']
    image.write_text('exit')
    assert Files.dispatch(client, 'file_import', dict(path=str(image)))['status'] == 'error'


def test_pcbwizard_pair(real_app, monkeypatch, tmp_path):
    client = Client(real_app)
    permissions = dict(real_app.automation.permissions, inspect=True, create=True, read_file=True)
    monkeypatch.setattr(real_app.automation, 'permissions', permissions)
    drill = tmp_path / 'wizard.drl'
    drill.write_text('M48\n%\nT01\nX1.000Y2.000\nM30\n')
    info = tmp_path / 'wizard.inf'
    info.write_text('3.3 format, metric, absolute\nT01 0.8\n')
    monkeypatch.setattr(Files, '_confirm', lambda app, text: str(info) in text and str(drill) in text)
    result = Files.dispatch(client, 'file_import_pcbwizard', dict(path=str(drill), inf_path=str(info)))
    assert result['status'] == 'ok', result
    assert real_app.collection.get_by_name(drill.name).tools[1]['tooldia'] == 0.8


def test_confirmed_file_round_trip(real_app, monkeypatch, tmp_path):
    app = real_app
    client = Client(app)
    permissions = dict(app.automation.permissions, inspect=True, create=True, read_file=True, save_file=True)
    monkeypatch.setattr(app.automation, 'permissions', permissions)
    monkeypatch.setattr(Files, '_confirm', lambda *args: True)
    source = tmp_path / 'holes.drl'
    source.write_text('M48\nMETRIC,TZ\nT01C0.8\n%\nT01\nX1.000Y2.000\nM30\n')
    (tmp_path / 'ignored.tcl').write_text('exit')
    assert Files.dispatch(client, 'file_identify', dict(path=str(source)))['format'] == 'excellon'
    monkeypatch.setattr(app.automation, 'mcp_profile', 'compact', raising=False)
    steps = [dict(name='file_import_folder', arguments=dict(path=str(tmp_path))),
             dict(name='flatcam_inspect_board', arguments=dict(names=['holes.drl'])),
             dict(name='flatcam_generate_gcode', arguments=dict(names=['holes.drl'])),
             dict(name='flatcam_inspect_gcode', arguments=dict(names=['holes.drl_cnc']))]
    request = dict(name='workflow_execute', arguments=dict(steps=steps))
    result = client.call('automation_execute', request)
    for _ in steps:
        if result is not None:
            break
        result = client.progress()
    assert result['state'] == 'completed' and result['completed'] == len(steps), result
    summary = client.call('automation_execute', dict(name='workflow_results'))
    assert summary['results'][-1]['line_count'] > 0
    obj = app.collection.get_by_name('holes.drl')
    assert obj.kind == 'excellon'
    monkeypatch.setitem(app.options, 'excellon_exp_units', 'METRIC')
    outputs = [dict(name='holes.drl', path=str(tmp_path / ('copy.' + ext))) for ext in ('drl', 'svg', 'pdf', 'png')]
    result = Files.dispatch(client, 'file_export_batch', dict(files=outputs))
    assert result['status'] == 'ok', result
    assert (tmp_path / 'copy.png').read_bytes().startswith(b'\x89PNG')
    assert (tmp_path / 'copy.pdf').read_bytes().startswith(b'%PDF')
    assert '<svg' in (tmp_path / 'copy.svg').read_text()
    assert Files.dispatch(client, 'file_export', outputs[0])['status'] == 'error'
    result = Files.dispatch(client, 'file_import', dict(path=outputs[0]['path']))
    assert result['status'] == 'ok', result
    assert app.collection.get_by_name('copy.drl').solid_geometry[0].equals(obj.solid_geometry[0])


def test_import_batch_and_board(real_app, monkeypatch, tmp_path):
    client = Client(real_app)
    permissions = dict(real_app.automation.permissions, inspect=True, read_file=True, create=True, save_file=True)
    monkeypatch.setattr(real_app.automation, 'permissions', permissions)
    monkeypatch.setattr(Files, '_confirm', lambda *args: True)
    svg = tmp_path / 'shape.svg'
    svg.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="10mm" height="10mm" viewBox="0 0 10 10">'
                   '<rect x="1" y="1" width="5" height="4"/></svg>')
    nc = tmp_path / 'cut.nc'
    nc.write_text('G21\nG90\nG00 X1 Y1\nG01 Z-1 F100\nG01 X5 Y5\nG00 Z2\nM30\n')
    files = [dict(path=str(path)) for path in (svg, nc)]
    result = Files.dispatch(client, 'file_import_batch', dict(files=files))
    assert result['status'] == 'ok', result
    assert real_app.collection.get_by_name(nc.name).kind == 'cncjob'
    for extension, marker in [('dxf', 'ENTITIES'), ('svg', '<svg')]:
        target = tmp_path / ('toolpath.' + extension)
        exported = client.call('file_export', dict(name=nc.name, path=str(target)))
        assert exported['status'] == 'ok', exported
        assert marker in target.read_text(encoding='utf-8')
    dxf = tmp_path / 'shape.dxf'
    result = Files.dispatch(client, 'file_export', dict(name=svg.name, path=str(dxf)))
    assert result['status'] == 'ok', result
    assert Files.dispatch(client, 'file_import', dict(path=str(dxf)))['status'] == 'ok'
    board = tmp_path / 'board.kicad_pcb'
    board.write_text('(kicad_pcb (version 20240108) (generator pcbnew) '
                     '(layers (0 "F.Cu" signal) (31 "B.Cu" signal)) '
                     '(segment (start 1 1) (end 5 5) (width 0.4) (layer "F.Cu") (net 0)))')
    from appCommon.machine_profile.profile import MachineProfile, save_profile

    monkeypatch.setattr(real_app.automation, 'mcp_profile', 'compact', raising=False)

    def run(name, **args):
        return client.call('automation_execute', dict(name=name, arguments=args))

    result = run('file_import_board', path=str(board))
    assert result['status'] == 'ok', result
    copper = result['completed'][0]['objects'][0]
    assert copper['kind'] == 'gerber'
    output = tmp_path / 'copper.gbr'
    result = Files.dispatch(client, 'file_export', dict(name=copper['name'], path=str(output)))
    assert result['status'] == 'ok' and 'M02' in output.read_text()
    paths = run('flatcam_isolate', names=[copper['name']], outnames=['board_iso'], units='mm',
                settings=dict(dia=[0.2], check_valid=False))
    assert paths['status'] == 'ok', paths
    job = run('flatcam_generate_gcode', names=paths['created'])
    assert job['status'] == 'ok', job
    folder = str(tmp_path / 'profiles')
    save_profile(MachineProfile(name='small', bed_x=2.0, bed_y=2.0, z_travel=2.0), folder)
    monkeypatch.setitem(real_app.options, 'global_machine_profiles_folder', folder)
    monkeypatch.setitem(real_app.options, 'global_machine_profile', 'small')
    target = dict(names=[job['name']])
    check = run('flatcam_check_gcode', **target)
    assert check['violation_count'] > 0, check
    destination = tmp_path / 'unsafe.nc'
    assert run('flatcam_export_gcode', path=str(destination), **target)['status'] == 'error'
    assert not destination.exists()
    assert run('workflow_execute', steps=[dict(name='flatcam_check_gcode', arguments=target)])['state'] == 'completed'
    summary = run('workflow_results')['results'][0]
    assert summary['check'] == check['check'] and summary['violation_count'] == check['violation_count']


def test_file_access_guards(real_app, monkeypatch, tmp_path):
    client = Client(real_app)
    permissions = dict(real_app.automation.permissions, inspect=True, read_file=True, create=True)
    monkeypatch.setattr(real_app.automation, 'permissions', permissions)
    monkeypatch.setattr(Files, '_confirm', lambda *args: False)
    source = tmp_path / 'top.gbr'
    source.write_text('%FSLAX24Y24*%\n%MOMM*%\n%ADD10C,1*%\nD10*\nX010000Y010000D03*\nM02*\n')
    request = dict(path=str(source))
    assert Files.dispatch(client, 'file_import', request)['status'] == 'error'

    def revoke(*args):
        permissions['create'] = False
        return True

    monkeypatch.setattr(Files, '_confirm', revoke)
    assert Files.dispatch(client, 'file_import', request)['status'] == 'error'
    assert real_app.collection.get_by_name(source.name) is None
    permissions['create'] = True
    original = real_app.projects.active

    def switch_project(*args):
        return real_app.projects.new(interactive=False) is not None

    monkeypatch.setattr(Files, '_confirm', switch_project)
    assert _pump_until(lambda: not real_app.projects.is_busy())
    outcome = Files.dispatch(client, 'file_import', request)
    assert real_app.projects.active is not original
    assert outcome['status'] == 'error'
    assert real_app.collection.get_by_name(source.name) is None
    assert _pump_until(lambda: not real_app.projects.is_busy())
    assert real_app.projects.close(real_app.projects.active, force=True, interactive=False)
    monkeypatch.setattr(Files, '_confirm', lambda *args: True)
    script = tmp_path / 'bad.tcl'
    script.write_text('exit')
    assert Files.dispatch(client, 'file_import', dict(path=str(script)))['status'] == 'error'
    assert Files.dispatch(client, 'file_import', request)['status'] == 'ok'
