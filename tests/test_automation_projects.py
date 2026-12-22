import os
import subprocess
import time
from types import SimpleNamespace

from PyQt6 import QtCore, QtWidgets
import pytest

from appMCP.Records import Record
from test_automation import real_app


def _client(app):
    return SimpleNamespace(app=app, runner=SimpleNamespace(session=None), require=lambda permission: None,
                           record=Record(), see_project=lambda accept=None: {})


@pytest.fixture(autouse=True)
def folder_permission(monkeypatch):
    from appMCP import Files

    monkeypatch.setattr(Files, '_confirm', lambda app, text: True)


def _answer(future, answer):
    future.confirmation.done(int(answer))
    return future.result(timeout=1)


def _done(future):
    return future.result(timeout=1)


def _approve_load(pending):
    loop = QtCore.QEventLoop()
    watchdog = QtCore.QTimer(loop)
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(loop.quit)
    pending.add_done_callback(lambda _: loop.quit())
    if not pending.done():
        watchdog.start(60000)
        loop.exec()
    assert pending.done(), 'Project load did not finish while processing Qt events.'
    return pending.result()


def _wait_idle(app):
    deadline = time.monotonic() + 15
    while app.projects.is_busy() and time.monotonic() < deadline:
        QtWidgets.QApplication.processEvents()
        time.sleep(0.01)
    assert not app.projects.is_busy()


def test_projects_preserve_work_and_require_local_approval(real_app):
    from appMCP.Projects import dispatch

    client = _client(real_app)
    original = real_app.projects.active
    assert _done(dispatch(client, 'project_new', {}))['status'] == 'ok'
    assert original in real_app.projects.contexts
    state = dispatch(client, 'app_get_state', {})
    assert state['active_project'] != original.name
    for name in ('one', 'two'):
        real_app.app_obj.new_object('geometry', name, lambda obj, app_obj: None, plot=False)
    real_app.collection.set_all_active()
    for tool, key in (('project_list', 'projects'), ('app_get_state', 'selection')):
        plain = dispatch(client, tool, {})
        assert len(plain[key]) == 2 and 'next_offset' not in plain
        first = dispatch(client, tool, {'limit': 1})
        second = dispatch(client, tool, {'offset': first['next_offset'], 'limit': 1})
        assert first[key] + second[key] == plain[key] and 'next_offset' not in second
        assert first['total'] == second['total'] == 2
        assert 'limit' in dispatch(client, tool, {'limit': 0})['message']
    real_app.projects.mark_settings_changed()
    assert dispatch(client, 'project_close', {})['code'] == 'unsaved_changes'
    unsaved = real_app.projects.active
    result = _answer(dispatch(client, 'project_close', {'discard': True}), QtWidgets.QMessageBox.StandardButton.No)
    assert result['code'] == 'cancelled'
    assert real_app.projects.active is unsaved
    result = _answer(dispatch(client, 'project_close', {'discard': True}),
                     QtWidgets.QMessageBox.StandardButton.Yes)
    assert result['status'] == 'ok'
    assert real_app.projects.active is original


def test_projects_recheck_permission_and_save_without_overwriting(real_app, tmp_path, monkeypatch, subtests):
    from appMCP import Files
    from appMCP.Projects import dispatch

    client = _client(real_app)
    path = tmp_path / 'project.FlatPrj'

    def denied(permission):
        raise PermissionError('revoked')

    def revoke(app, text):
        client.require = denied
        return True

    def expire(app, text):
        raise Files.ApprovalTimeout('expired')

    for answer, code, word in ((lambda app, text: False, 'cancelled', 'declined'),
                               (expire, 'cancelled', 'timed out'),
                               (revoke, 'permission_denied', 'revoked')):
        with subtests.test(word):
            monkeypatch.setattr(Files, '_confirm', answer)
            result = _done(dispatch(client, 'project_save_as', {'path': str(path)}))
            assert result['code'] == code and word in result['message']
            assert not path.exists()
    client.require = lambda permission: None
    monkeypatch.setattr(Files, '_confirm', lambda app, text: True)
    assert _done(dispatch(client, 'project_save_as', {'path': str(path)}))['status'] == 'ok'
    assert path.stat().st_size > 0
    content = path.read_bytes()
    assert dispatch(client, 'project_save_as', {'path': str(path)})['code'] == 'file_exists'
    assert path.read_bytes() == content


def test_projects_open_preserves_original_and_converts_geometry(real_app, tmp_path):
    from appMCP.Projects import dispatch
    from shapely.geometry import box

    client = _client(real_app)
    def initialize(obj, app):
        obj.tools = {1: dict(tooldia=1.0, data={}, solid_geometry=[box(0, 0, 25.4, 25.4)])}

    obj = real_app.app_obj.new_object('geometry', 'square', initialize, plot=False)
    assert obj != 'fail'
    original = real_app.projects.active
    path = tmp_path / 'square.FlatPrj'
    assert _done(dispatch(client, 'project_save_as', {'path': str(path)}))['status'] == 'ok'
    pending = dispatch(client, 'project_open', {'path': str(path)})
    assert _approve_load(pending)['status'] == 'ok'
    assert real_app.projects.active is not original
    assert original.collection.get_by_name('square') is obj
    # nothing to undo in the loaded project: no question
    result = _done(dispatch(client, 'project_convert_units', {'units': 'IN'}))
    assert result['status'] == 'ok'
    assert real_app.collection.get_by_name('square').bounds()[2:] == pytest.approx((1, 1))
    assert _done(dispatch(client, 'project_activate', {'name': original.name}))['status'] == 'ok'
    assert obj.bounds()[2:] == pytest.approx((25.4, 25.4))


@pytest.mark.parametrize('operation', ['project_save_as', 'project_save'])
def test_project_save_rejects_file_created_or_changed_during_serialization(
        real_app, tmp_path, monkeypatch, operation):
    from appMCP.Projects import dispatch

    _wait_idle(real_app)
    client = _client(real_app)
    original = tmp_path / 'original.FlatPrj'
    assert _done(dispatch(client, 'project_save_as', {'path': str(original)}))['status'] == 'ok'
    real_app.projects.mark_settings_changed()
    context = real_app.projects.active
    before = (context.name, context.filename, real_app.project_filename, real_app.should_we_save)
    destination = tmp_path / 'new.FlatPrj' if operation == 'project_save_as' else original
    saved = []

    def on_save(kind, path):
        saved.append(path)

    real_app.file_saved.connect(on_save)
    native_save = real_app.f_handlers.save_project_checked

    def raced_save(path, **kwargs):
        destination.write_bytes(b'other writer must survive')
        return native_save(path, **kwargs)

    monkeypatch.setattr(real_app.f_handlers, 'save_project_checked', raced_save)
    args = {'path': str(destination)} if operation == 'project_save_as' else {}
    result = _done(dispatch(client, operation, args))
    real_app.file_saved.disconnect(on_save)
    assert result['status'] == 'error'
    assert destination.read_bytes() == b'other writer must survive'
    assert (context.name, context.filename, real_app.project_filename, real_app.should_we_save) == before
    assert not real_app.save_in_progress
    assert not real_app.project_save_pending
    assert saved == []
    assert sorted(p.name for p in tmp_path.iterdir()) == (
        ['new.FlatPrj', 'original.FlatPrj'] if operation == 'project_save_as' else ['original.FlatPrj'])


def test_projects_refuse_nonlocal_or_special_paths(real_app, subtests):
    from appMCP.Projects import dispatch

    for path in (r'\\server\share\project.FlatPrj', r'C:\project.FlatPrj:stream.FlatPrj', r'\\?\C:\project.FlatPrj'):
        with subtests.test(path):
            assert dispatch(_client(real_app), 'project_save_as', {'path': path})['status'] == 'error'


def test_projects_refuse_reparse_directory(real_app, tmp_path):
    from appMCP.Projects import dispatch

    target = tmp_path / 'target'
    target.mkdir()
    link = tmp_path / 'link'
    if os.name == 'nt':
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)
    result = dispatch(_client(real_app), 'project_save_as', {'path': str(link / 'project.FlatPrj')})
    assert result['status'] == 'error'
    assert not list(target.iterdir())


@pytest.mark.parametrize('outcome', ['success', 'serialize_failure', 'publish_failure'])
def test_project_save_publishes_only_final_path_and_restores_state(
        real_app, tmp_path, monkeypatch, outcome):
    from appMCP import Projects

    _wait_idle(real_app)
    app = real_app
    context = app.projects.active
    app.projects.mark_settings_changed()
    previous = (context.name, context.filename, app.project_filename)
    path = tmp_path / 'published.FlatPrj'
    saved = []

    def on_save(kind, filename):
        saved.append(filename)

    app.file_saved.connect(on_save)
    if outcome == 'serialize_failure':
        monkeypatch.setattr(app.f_handlers, 'save_project_checked', lambda *args, **kwargs: False)
    elif outcome == 'publish_failure':
        def claim_destination(copy, destination):
            path.write_bytes(b'claimed immediately before publication')
            raise FileExistsError('claimed')

        monkeypatch.setattr(Projects.os, 'link', claim_destination)
    result = _done(Projects.dispatch(_client(app), 'project_save_as', {'path': str(path)}))
    app.file_saved.disconnect(on_save)
    assert app.projects.active is context
    assert not app.save_in_progress
    assert not app.project_save_pending
    if outcome == 'success':
        assert result['status'] == 'ok'
        assert context.filename == app.project_filename == str(path)
        assert saved == [str(path)]
        assert not app.should_we_save
        assert path.stat().st_size > 0
    else:
        assert result['status'] == 'error'
        assert (context.name, context.filename, app.project_filename) == previous
        assert app.should_we_save
        assert saved == []
        if outcome == 'publish_failure':
            assert path.read_bytes() == b'claimed immediately before publication'
        else:
            assert not path.exists()
    assert list(tmp_path.iterdir()) == ([path] if path.exists() else [])
