import threading
from io import StringIO
from types import SimpleNamespace

from PyQt6 import QtCore
from PyQt6.QtTest import QTest
from shapely.geometry import LineString, box
from test_automation import _pump_until, real_app

import camlib
from appCommon.Common import GracefulException
from appCommon.TclExecution import catch_tcl
from appMCP import Files
from appMCP.Gerber import Client
from appParsers import ParseExcellon
from appParsers.ParsePDF import PdfParser
from appWorkerStack import StopRequest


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
    monkeypatch.setattr(Files, '_confirm', lambda app, text: str(tmp_path) in text)
    result = Files.dispatch(client, 'file_import_pcbwizard', dict(path=str(drill), inf_path=str(info)))
    assert result['status'] == 'ok', result
    assert real_app.collection.get_by_name(drill.name).tools[1]['tooldia'] == 0.8


def test_confirmed_file_round_trip(real_app, monkeypatch, tmp_path, subtests):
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

    (tmp_path / 'stop.gbr').write_text('%FSLAX34Y34*%\n%MOMM*%\n%ADD10C,1.0*%\nD10*\nX0Y0D03*\nM02*\n')
    (tmp_path / 'stop.plt').write_text('IN;SP1;PU0,0;PD400,400;PU;')
    said = []
    app.inform.connect(said.append)
    for opener, path in (('open_gerber', tmp_path / 'stop.gbr'), ('open_excellon', source),
                         ('open_hpgl2', tmp_path / 'stop.plt')):
        with subtests.test('a cancelled load says only that it was cancelled', opener=opener):
            said.clear()
            with app.proc_container.new('load'):
                app.abort_all_tasks()
                getattr(app.f_handlers, opener)(str(path), outname='stopped')
            assert app.collection.get_by_name('stopped') is None
            assert [text for text in said if 'ERROR' in text or 'ailed' in text] == [], said
            assert any('Aborted. The object was not created.' in text for text in said), said

    (tmp_path / 'stop.inf').write_text('3.3 format, metric, absolute\nT01 0.8\n')
    wizard = dict(path=str(source), inf_path=str(tmp_path / 'stop.inf'), outname='stopped')
    def spawn(go):
        return app.workers.submit(lambda: go.wait(30) and app.abort_flag)

    def pressing(owner, method):
        real = getattr(owner, method)

        def press_then_run(*args, **kwargs):
            monkeypatch.setattr(owner, method, real)
            app.abort_all_tasks()
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, method, press_then_run)

    def stopped(tool, request):
        result = Files.dispatch(client, tool, request)
        assert (result['status'], result.get('code')) == ('error', 'cancelled'), result
        assert result['completed'] == [], result
        assert [text for text in said if 'ERROR' in text or 'ailed' in text] == [], said
        assert _pump_until(lambda: app.workers.pending_count() == 0 and not app.abort_flag)

    for tool, request in (('file_import', dict(path=str(source), outname='stopped')),
                          ('file_import_pcbwizard', wizard)):
        with subtests.test('a cancel during an import is told to the AI client', tool=tool):
            said.clear()
            pressing(ParseExcellon.Excellon, 'parse_lines')     # inside the process of the load
            stopped(tool, request)
            assert app.collection.get_by_name('stopped') is None
    both = dict(files=[dict(path=str(source), outname='first'), dict(path=str(source), outname='second')])
    for case in ('idle', 'old task'):
        with subtests.test('a cancel between 2 steps stops the next steps', case=case):
            said.clear()
            QTest.qWait(300)
            go = threading.Event()
            if case == 'old task':
                app.workers.submit(lambda: go.wait(30), report=False)
            # before the load has a process; without other work the flag is not set
            pressing(app.f_handlers, 'open_excellon')
            QtCore.QTimer.singleShot(0, go.set)
            stopped('file_import_batch', both)
            assert app.collection.get_by_name('second') is None
            go.set()
    with subtests.test('a cancel between the read and the rendering of a PDF renders nothing'):
        said.clear()
        QTest.qWait(300)
        before = app.collection.get_names()
        pressing(PdfParser, 'parse_pdf')
        stopped('file_import', dict(path=str(tmp_path / 'copy.pdf'), outname='stopped'))
        assert app.collection.get_names() == before
    with subtests.test('a cancel of an older task does not stop a later import'):
        go = threading.Event()
        old = spawn(go)
        app.abort_all_tasks()
        result = Files.dispatch(client, 'file_import', dict(path=str(tmp_path / 'stop.gbr'), outname='later'))
        still = app.abort_flag
        go.set()
        assert result['status'] == 'ok', result
        assert still is True and _pump_until(lambda: app.workers.pending_count() == 0)
        assert old.result() is True and app.abort_flag is False
    with subtests.test('an import keeps an older cancel and cancels no newer task'):
        go = threading.Event()
        old = spawn(go)
        app.abort_all_tasks()
        newer = spawn(go)
        seen = []
        real = app.f_handlers.open_gerber

        def look(*args, **kwargs):
            seen.append((app.workers.cancelled_count(), app.abort_flag))
            return real(*args, **kwargs)

        monkeypatch.setattr(app.f_handlers, 'open_gerber', look)
        result = Files.dispatch(client, 'file_import', dict(path=str(tmp_path / 'stop.gbr'), outname='newer'))
        monkeypatch.setattr(app.f_handlers, 'open_gerber', real)
        go.set()
        assert result['status'] == 'ok' and seen == [(1, False)], (result, seen)
        assert _pump_until(lambda: app.workers.pending_count() == 0 and not app.abort_flag)
        assert (old.result(), newer.result()) == (True, False)
    with subtests.test('a job of the GUI thread sees only a press made while it runs'):
        app.shell.tcl.createcommand('stop_probe', lambda: str(int(app.abort_flag)))
        go = threading.Event()
        old = spawn(go)
        app.abort_all_tasks()
        assert catch_tcl(app, app.shell.tcl, 'set seen [stop_probe]', 'result', 'options') == 0
        assert app.shell.tcl.eval('set seen') == '0'
        with app.proc_container.new('later'):
            before = app.abort_flag
            app.abort_all_tasks()
            with app.proc_container.new('next step'):
                pressed = app.abort_flag
        go.set()
        assert (before, pressed) == (False, True)
        assert _pump_until(lambda: app.workers.pending_count() == 0 and not app.abort_flag)
        assert old.result() is True
        with app.proc_container.new('alone'):
            app.abort_all_tasks()
            assert app.abort_flag is True
        assert app.abort_flag is False
    with subtests.test('a PDF check that fails does not stop the later renderings'):
        tool = app.pdf_tool
        stop = StopRequest(app.cleanup)
        monkeypatch.setattr(tool, 'parsing_promises', [])
        monkeypatch.setattr(tool, 'pdf_parsed', {'a.pdf': dict(
            filename='a.pdf', pages=[{1: {'0': 1}}], page_count=1, stop=stop)})
        sent, fails = [], [RuntimeError('dictionary changed size during iteration')]

        def emit(task):
            if fails:
                raise fails.pop()
            sent.append(task)

        with monkeypatch.context() as patch:
            patch.setattr(app, 'worker_task', SimpleNamespace(emit=emit))
            tool.periodic_check_handler()
            tool.periodic_check_handler()
        assert len(sent) == 1 and not tool.pdf_parsed
    with subtests.test('a cancelled PcbWizard import says only that it was cancelled'):
        said.clear()
        plugin = app.pcb_wizard_tool
        monkeypatch.setattr(plugin, 'process_finished', True)
        monkeypatch.setattr(plugin, 'outname', 'stopped')
        with app.proc_container.new('load'):
            app.abort_all_tasks()
            plugin.on_import_excellon(StringIO(source.read_text()))
        assert app.collection.get_by_name('stopped') is None
        assert [text for text in said if 'ERROR' in text or 'ailed' in text] == [], said
        assert any('Aborted. The object was not created.' in text for text in said), said

    with subtests.test('a cancel of a task without a process ends with that task'):
        QTest.qWait(300)  # the loads above end their processes
        go = threading.Event()
        running = spawn(go)
        app.abort_all_tasks()
        go.set()
        assert _pump_until(lambda: app.workers.pending_count() == 0)
        assert running.result() is True
        assert app.abort_flag is False
    with subtests.test('a late check sees the cancel, a later task does not'):
        go, later_go = threading.Event(), threading.Event()
        running = spawn(go)
        app.abort_all_tasks()
        with app.proc_container.new('short'):
            pass
        QTest.qWait(300)
        later = spawn(later_go)
        later_go.set()
        assert _pump_until(later.done)
        go.set()
        assert _pump_until(lambda: app.workers.pending_count() == 0)
        assert (running.result(), later.result()) == (True, False)
        assert app.abort_flag is False
    with subtests.test('a second cancel reaches the newer task'):
        go, later_go = threading.Event(), threading.Event()
        running = spawn(go)
        app.abort_all_tasks()
        later = spawn(later_go)
        app.abort_all_tasks()
        go.set()
        later_go.set()
        assert _pump_until(lambda: app.workers.pending_count() == 0)
        assert (running.result(), later.result()) == (True, True)
    with subtests.test('a task made by a cancelled task is cancelled too'):
        go = threading.Event()
        parent = app.workers.submit(lambda: go.wait(30) and app.workers.submit(lambda: app.abort_flag))
        app.abort_all_tasks()
        go.set()
        assert _pump_until(lambda: app.workers.pending_count() == 0 and parent.done() and parent.result().done())
        assert parent.result().result() is True
        assert app.abort_flag is False

    def helpers():      # both make their own threads
        camlib.PassBuffers(box(0, 0, 1, 1), [0.1, 0.2], 4, abort=lambda: app.abort_flag).get(0)
        camlib.simplify_paths([LineString([(i, 0), (i, 1)]) for i in range(64)], 0.1, app=app)

    with subtests.test('the helper threads of a task have the request of that task'):
        go = threading.Event()
        running = app.workers.submit(lambda: go.wait(30) and helpers(), report=False)
        app.abort_all_tasks()
        later = app.workers.submit(helpers, report=False)
        assert _pump_until(later.done)
        go.set()
        assert _pump_until(lambda: app.workers.pending_count() == 0)
        assert later.exception() is None
        assert isinstance(running.exception(), GracefulException)
    with subtests.test('a task sent through the signal by a cancelled task is cancelled too'):
        go, seen = threading.Event(), []
        app.workers.submit(lambda: go.wait(30) and app.worker_task.emit(
            {'fcn': lambda: seen.append(app.abort_flag), 'params': []}))
        app.abort_all_tasks()
        go.set()
        assert _pump_until(lambda: seen and app.workers.pending_count() == 0)
        assert seen == [True]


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

    def job_ends(*args):
        # a job of the user selects its new object while the question is open: the import does not depend on it
        real_app.app_obj.new_geometry_object('users result')
        return True

    monkeypatch.setattr(Files, '_confirm', job_ends)
    outcome = Files.dispatch(Client(real_app), 'file_import', request)
    assert outcome['status'] == 'ok', outcome
    real_app.collection.delete_all()

    def switch_project(*args):
        return real_app.projects.new(interactive=False) is not None

    monkeypatch.setattr(Files, '_confirm', switch_project)
    client = Client(real_app)  # without the folder permission, so FlatCAM asks again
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
