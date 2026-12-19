from PyQt6 import QtWidgets
from shapely.geometry import box

from test_automation import real_app
from test_automation_projects import _answer, _approve_load, _client


def test_checkpoint_preserves_dirty_project_and_restores_separately(real_app, tmp_path):
    from appMCP.Recovery import dispatch

    def initialize(obj, app):
        obj.tools = {1: dict(tooldia=1.0, data={}, solid_geometry=[box(0, 0, 4, 5)])}

    client = _client(real_app)
    original = real_app.projects.active
    filename = real_app.project_filename
    obj = real_app.app_obj.new_object('geometry', 'board', initialize, plot=False)
    real_app.should_we_save = True
    path = tmp_path / 'snapshot.FlatPrj'
    args = {'path': str(path)}
    yes = QtWidgets.QMessageBox.StandardButton.Yes
    pending = dispatch(client, 'project_checkpoint', args)
    assert not path.exists()
    path.write_bytes(b'other work')
    assert _answer(pending, yes)['status'] == 'error'
    assert path.read_bytes() == b'other work'
    path.unlink()
    assert _answer(dispatch(client, 'project_checkpoint', args), yes)['status'] == 'ok'
    assert real_app.projects.active is original
    assert real_app.project_filename == filename
    assert real_app.should_we_save
    assert dispatch(client, 'project_checkpoint', args)['code'] == 'file_exists'
    pending = dispatch(client, 'project_restore_checkpoint', args)
    assert _approve_load(pending)['status'] == 'ok'
    assert real_app.projects.active is not original
    assert original.collection.get_by_name('board') is obj
    assert real_app.projects.is_dirty(original)
    assert real_app.collection.get_by_name('board').bounds() == (0, 0, 4, 5)
