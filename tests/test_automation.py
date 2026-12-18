from types import SimpleNamespace

import pytest
from PyQt6 import QtCore
from PyQt6.QtTest import QSignalSpy, QTest

from appEditors import grb_operations as ops
from appEditors.appGerberEditor import AppGerberEditor
from test_gerber_editor import make_editor
from tests.helpers_objects import _headless_qt


def example(session):
    return {'session': session, 'target': 'top', 'expected_revision': 0, 'units': 'mm',
            'operations': [
                {'op': 'add_pad', 'as': 'A', 'params': {'shape': 'C', 'position': [10, 15], 'diameter': 1.6}},
                {'op': 'add_pad', 'as': 'B', 'params': {'shape': 'C', 'position': [25, 20], 'diameter': 1.6}},
                {'op': 'add_track', 'as': 'T', 'params': {'points': [[10, 15], [20, 15], [25, 20]], 'width': 0.3}}
            ]}


def check_draw_frames(editor, runner, subtests):
    from vispy.util.event import EventEmitter

    # A canvas coalesces redraw requests until its next paint, not the next Qt tick.
    frames = []
    draw = EventEmitter(type='draw')
    draw.connect(lambda event: frames.append(len(editor._rendered_geometry)))
    paint = QtCore.QTimer(singleShot=True)
    paint.timeout.connect(lambda: draw())
    editor.canvas.events.draw = draw
    editor.shapes.redraw.side_effect = lambda **kwargs: paint.start(20)
    for advance in ('live', 'step and resume', 'step before first paint', 'two rapid steps'):
        frames.clear()
        session = runner.begin('top')
        completed = QSignalSpy(runner.finished)
        results = runner.execute(session, example(session))
        if advance != 'live':
            runner.pause()
            if advance == 'step and resume':
                QTest.qWait(60)
            runner.step()
            if advance == 'two rapid steps':
                runner.step()
            else:
                runner.resume()
        with subtests.test(advance):
            assert completed or completed.wait(1000)
            assert frames == [2, 3, 4]
            assert len(results) == 3
        runner.rollback(session)
        paint.stop()

    frames.clear()
    session = runner.begin('top')
    first = example(session)
    second = example(session)
    first['operations'] = first['operations'][:1]
    second['operations'] = second['operations'][1:]
    second['expected_revision'] = 1

    def continue_live():
        runner.finished.disconnect(continue_live)
        runner.execute(session, second)

    runner.finished.connect(continue_live)
    runner.execute(session, first)
    QTest.qWait(180)
    with subtests.test('finished starts another Live batch after final paint'):
        assert frames == [2, 3, 4]
    runner.rollback(session)
    paint.stop()
    editor.shapes.redraw.side_effect = None
    finished = []
    runner.finished.connect(lambda: finished.append(runner.revision))
    session = runner.begin('top')
    stopped = runner.execute(session, example(session))
    runner.step()
    runner.step()
    runner.stop()
    draw()
    QTest.qWait(30)
    assert len(stopped) == 1
    runner.cancel()

    session = runner.begin('top')
    first['session'] = session
    runner.execute(session, first)
    draw()
    runner.rollback(session)
    QTest.qWait(30)
    assert not finished and len(editor._rendered_geometry) == 1

    session = runner.begin('top')
    results = runner.execute(session, example(session))
    QTest.qWait(950)
    with subtests.test('a non-painting canvas cannot strand the batch'):
        assert len(results) == 3 and finished == [3]
    runner.cancel()

    runner.mode = 'instant'
    session = runner.begin('top')
    assert len(runner.execute(session, example(session))) == 3
    runner.cancel()
    editor.canvas.events.draw = None


def test_visible_grouped_undo(subtests):
    from appAutomation.Automation import Automation

    editor = make_editor()
    editor.canvas = editor.app.plotcanvas
    editor.app.call_source = 'grb_editor'
    editor.gerber_obj = SimpleNamespace(obj_options={'name': 'top'})
    editor.plot_all = AppGerberEditor.plot_all.__get__(editor)
    with editor.history.operation('manual'):
        ops.add_pad(editor.storage_dict, {'shape': 'C', 'position': [0, 0], 'diameter': 1.6})
    manual = next(iter(editor.storage_dict.values()))['geometry'][0]
    manual.geo.pop('seq')
    editor.selected = [manual]
    runner = Automation(editor)
    check_draw_frames(editor, runner, subtests)
    runner.mode = 'animated'
    runner.interval = 10
    states = []
    runner.completed.connect(lambda result: states.append(len(editor._rendered_geometry)))
    session = runner.begin('top')
    results = runner.execute(session, example(session))
    runner.pause()
    QTest.qWait(40)
    assert not states
    runner.step()
    QTest.qWait(40)
    assert states == [2]
    assert not editor.undo()
    runner.resume()
    QTest.qWait(150)
    assert states == [2, 3, 4]
    request = example(session)
    request['expected_revision'] = 3
    request['operations'][0] = {'op': 'delete_shape', 'params': {'id': results[-1]['created'][0]}}
    del request['operations'][1]
    runner.execute(session, request)
    runner.pause()
    runner.step()
    runner.stop()
    runner.rollback(session)
    QTest.qWait(50)
    assert list(editor._rendered_geometry) == [manual]
    assert editor.selected == [manual] and 'seq' not in manual.geo
    session = runner.begin('top')
    runner.mode = 'instant'
    results = runner.execute(session, example(session))
    request['session'] = session
    request['operations'][0]['params']['id'] = results[-1]['created'][0]
    request['operations'][1]['params']['points'][1] = [15, 20]
    replacement = runner.execute(session, request)
    assert replacement[0]['deleted'] == results[-1]['created']
    runner.commit(session)
    assert len(editor._rendered_geometry) == 4
    editor.undo()
    assert list(editor._rendered_geometry) == [manual] and 'seq' not in manual.geo
    editor.redo()
    assert {ops.shape_id(s) for s in editor._rendered_geometry} == {
        manual.automation_id, replacement[1]['created'][0], *(r['created'][0] for r in results[:2])}
    editor.undo()
    editor.undo()
    assert not editor.storage_dict


def test_live_failure_and_cancel_during_track_preview(subtests):
    from appAutomation.Automation import Automation

    editor = make_editor()
    editor.app.call_source = 'grb_editor'
    editor.gerber_obj = SimpleNamespace(obj_options={'name': 'top'})
    editor.canvas = editor.app.plotcanvas
    runner = Automation(editor)
    session = runner.begin('top')
    request = example(session)
    request['operations'].insert(1, {'op': 'delete_shape', 'params': {'id': 'A'}})
    request['operations'][2]['params']['diameter'] = -1
    observed = []
    runner.completed.connect(lambda r: QtCore.QTimer.singleShot(0, lambda: observed.append(runner.revision)))
    results = runner.execute(session, request)
    QTest.qWait(60)
    with subtests.test('Live yields to Qt between operations'):
        assert observed[0] == 1
    assert results[1]['deleted'] == results[0]['created']
    assert results[2]['status'] == 'error' and results[2]['revision'] == 2
    assert len(results) == 3 and not editor.history.undo_stack
    assert runner.execute(session, request)[0]['code'] == 'invalid_request'
    runner.mode = 'animated'
    runner.interval = 20
    request['expected_revision'] = 2
    request['operations'] = request['operations'][-1:]
    results = runner.execute(session, request)
    QtCore.QTimer.singleShot(30, runner.cancel)
    QTest.qWait(120)
    assert not results and not editor.storage_dict and editor.history.ready()
    check_batch_controls(editor, subtests)


def check_batch_controls(editor, subtests):
    from appAutomation.Automation import Automation

    editor.plot_all = AppGerberEditor.plot_all.__get__(editor)
    runner = Automation(editor)
    runner.mode = 'animated'
    runner.interval = 10
    session = runner.begin('top')
    results = runner.execute(session, example(session))
    results.append({})
    runner.step()
    with subtests.test('appending output cannot skip the first pad'):
        assert results[-1]['index'] == 0
    results.clear()
    runner.step()
    with subtests.test('clearing output cannot repeat the first pad'):
        assert results[-1]['index'] == 1
    runner.cancel()

    session = runner.begin('top')
    results = runner.execute(session, example(session))
    runner.mode = 'instant'
    QTest.qWait(150)
    with subtests.test('mode change only affects the next batch'):
        assert len(results) == 3 and len(editor._rendered_geometry) == 3
    runner.cancel()

    session = runner.begin('top')
    runner.completed.connect(runner.stop)
    runner.execute(session, example(session))
    runner.completed.disconnect(runner.stop)
    with subtests.test('stopped Instant batch displays completed pad'):
        assert len(editor._rendered_geometry) == 1
    runner.cancel()

    session = runner.begin('top')
    runner.mode = 'animated'
    request = example(session)
    request['operations'] = request['operations'][-1:]
    request['operations'][0]['params']['points'].pop()
    frames = []
    editor.canvas.new_shape_collection.return_value.add.side_effect = (
        lambda **kw: frames.append((kw['shape'].area, len(editor.storage_dict))))
    results = runner.execute(session, request)
    QTest.qWait(100)
    with subtests.test('two-point preview precedes the single stored track'):
        assert frames[0][0] > 0 and frames[0][1] == 0
        assert len(results) == len(editor._rendered_geometry) == 1
    runner.cancel()


def panel_editor():
    from appAutomation.Automation import Automation

    editor = make_editor()
    editor.canvas = editor.app.plotcanvas
    editor.app.call_source = 'grb_editor'
    editor.gerber_obj = SimpleNamespace(obj_options={'name': 'top'})
    editor.plot_all = AppGerberEditor.plot_all.__get__(editor)
    runner = Automation(editor)
    editor.app.automation = runner
    return editor, runner


def test_panel_session_controls(subtests):
    from PyQt6 import QtGui

    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    assert tool.pluginName == 'Automation'
    runner.mode = 'animated'
    runner.interval = 60000
    session = runner.begin('top')
    results = runner.execute(session, example(session))
    # The panel opens while the Gerber editor is active and the session is pending.
    tool.run(toggle=False)
    with subtests.test('panel is placed during Gerber editing'):
        placed = editor.app.ui.plugin_scroll_area.setWidget.call_args
        assert placed is not None and placed.args[0] is tool
        assert tool.step_button.isEnabled()
        assert 'top' in tool.target_label.text()
    tool.step_button.click()
    with subtests.test('first step executes exactly one operation'):
        assert runner.revision == 1 and len(results) == 1 and len(tool.activity) == 1
    # Closing the panel neither commits nor loses the pending session.
    tool.on_panel_replaced()
    with subtests.test('close leaves pending work recoverable'):
        assert runner.session == session and runner.revision == 1 and not editor.history.undo_stack
    tool.run(toggle=False)
    tool.run(toggle=False)
    tool.step_button.click()
    with subtests.test('reopen does not duplicate the step connection'):
        assert runner.revision == 2 and len(results) == 2 and len(tool.activity) == 2
    # Mode, speed and highlight controls bind to the runner.
    tool.mode_combo.setCurrentText('Animated')
    tool.speed_spin.setValue(1234)
    tool.highlight_cb.setChecked(False)
    with subtests.test('mode speed and highlight bind to the runner'):
        assert runner.mode == 'animated' and runner.interval == 1234 and runner.highlight is False
    tool.highlight_cb.setChecked(True)
    tool.speed_spin.setValue(60000)
    tool.pause_button.click()
    assert runner.paused
    tool.resume_button.click()
    assert not runner.paused
    tool.pause_button.click()
    # Follow is opt-in: only then does the camera move to the new geometry.
    # The production canvas camera is canvas.view.camera (PlotCanvas).
    editor.canvas.view.camera.rect = [0, 0, 10, 10]
    tool.follow_cb.setChecked(True)
    tool.step_button.click()
    bounds = results[-1]['bounds']
    with subtests.test('follow moves the camera only when enabled'):
        assert runner.revision == 3
        assert list(editor.canvas.view.camera.rect) == [bounds[0], bounds[1], bounds[2] - bounds[0],
                                                        bounds[3] - bounds[1]]
    # The inspection outline is shown on the editor but excluded from clean captures.
    runner.set_outline((0, 0, 5, 5))
    frame = runner.capture.capture_area((0, 0, 5, 5), resolution=(4, 4))
    image = QtGui.QImage()
    assert image.loadFromData(frame['png'])
    with subtests.test('outline stays out of an independent capture'):
        assert frame['status'] == 'ok'
        assert all(image.pixelColor(x, y).name() == '#ffffff' for x in range(4) for y in range(4))
    tool.show_capture(frame)
    assert tool.ui.capture_label.pixmap() is not None
    tool.stop_button.click()
    assert not runner.running
    tool.rollback_button.click()
    with subtests.test('rollback removes the pending work'):
        assert runner.session is None and not editor.storage_dict
    runner.clear_outline()


def test_grouped_and_per_operation_undo(subtests):
    editor, runner = panel_editor()
    assert runner.grouped_undo is True
    runner.mode = 'instant'
    session = runner.begin('top')
    results = runner.execute(session, example(session))
    created = {r['created'][0] for r in results}
    runner.commit(session)
    with subtests.test('grouped commit is one undo step'):
        assert len(editor.history.undo_stack) == 1
        assert {ops.shape_id(s) for s in editor._rendered_geometry} == created
    editor.undo()
    assert not editor.storage_dict
    editor.redo()
    assert len(editor._rendered_geometry) == 3
    editor.undo()
    assert not editor.storage_dict
    # Per-operation undo is chosen before execution; rollback still restores the baseline.
    runner.grouped_undo = False
    session = runner.begin('top')
    before = len(editor.history.undo_stack)
    results = runner.execute(session, example(session))
    created = {r['created'][0] for r in results}
    runner.commit(session)
    with subtests.test('per-operation commit is three undo steps with stable ids'):
        assert len(editor.history.undo_stack) == before + 3
        assert {ops.shape_id(s) for s in editor._rendered_geometry} == created
    editor.undo()
    with subtests.test('first per-operation undo removes only the track'):
        assert len(editor._rendered_geometry) == 2
    editor.undo()
    editor.undo()
    assert not editor.storage_dict
    session = runner.begin('top')
    runner.execute(session, example(session))
    steps = len(editor.history.undo_stack)
    runner.rollback(session)
    with subtests.test('per-operation rollback restores the complete baseline'):
        assert not editor.storage_dict and len(editor.history.undo_stack) == steps


def test_external_permissions_and_confirmation(subtests, tmp_path, monkeypatch):
    from importlib import import_module
    from unittest.mock import Mock

    tool_module = import_module('appPlugins.ToolAutomation.Tool')
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    with subtests.test('external permissions default to denied'):
        assert runner.permissions == {'inspect': False, 'capture': False, 'create': False,
                                       'modify': False, 'remove_shape': False,
                                       'delete_object': False, 'save_file': False}
    runner.external = True
    runner.mode = 'instant'
    session = runner.begin('top')
    denied = runner.execute(session, example(session))
    with subtests.test('denied external creation changes nothing'):
        assert denied[0]['status'] == 'error' and denied[0]['code'] == 'permission_denied'
        assert runner.revision == 0 and not editor.storage_dict
    query = runner.query(session, {'session': session, 'target': 'top', 'expected_revision': 0,
                                   'units': 'mm', 'op': 'get_shapes', 'params': {}})
    assert query['code'] == 'permission_denied'
    tool.create_cb.setChecked(True)
    assert runner.permissions['create'] is True
    created = runner.execute(session, example(session))
    assert [r['status'] for r in created] == ['ok'] * 3
    removal = {'session': session, 'target': 'top', 'expected_revision': 3, 'units': 'mm',
               'operations': [{'op': 'delete_shape', 'params': {'id': created[-1]['created'][0]}}]}
    refused = runner.execute(session, removal)
    with subtests.test('denied shape removal keeps the shape'):
        assert refused[0]['code'] == 'permission_denied'
        assert runner.revision == 3
    tool.remove_shape_cb.setChecked(True)
    assert runner.execute(session, removal)[0]['status'] == 'ok'
    runner.rollback(session)
    # Object deletion and file saving always need local confirmation, even when permitted.
    # Deletion uses the normal project-history path (record_delete before delete_objects_now).
    editor.app.call_source = 'app'
    events = []
    recorder = SimpleNamespace(record_delete=Mock(side_effect=lambda *a: events.append('record')))
    monkeypatch.setattr(tool_module, 'history_of', lambda app: recorder, raising=False)
    target_obj = SimpleNamespace(obj_options={'name': 'victim'})
    editor.app.collection = SimpleNamespace(get_by_name=lambda name: target_obj)
    editor.app.delete_objects_now = Mock(side_effect=lambda objs: events.append('delete'))
    messages = []
    runner.permissions['delete_object'] = True
    assert tool.delete_object('victim', confirm=lambda text: messages.append(text) or False) is False
    editor.app.delete_objects_now.assert_not_called()
    assert messages and 'victim' in messages[0]
    assert tool.delete_object('victim', confirm=lambda text: True) is True
    editor.app.delete_objects_now.assert_called_once_with([target_obj])
    assert events == ['record', 'delete']
    assert recorder.record_delete.call_args.args[1] == [target_obj]
    assert 'victim' in recorder.record_delete.call_args.args[0]
    runner.permissions['delete_object'] = False
    called = []
    assert tool.delete_object('victim', confirm=lambda text: called.append(text) or True) is False
    assert not called
    tool.ui.object_combo.addItem('top')
    destination = tmp_path / 'out.gbr'
    destination.write_text('keep')
    seen = []
    runner.permissions['save_file'] = True
    saved = tool.save_file(str(destination), confirm=lambda text: seen.append(text) or False,
                           write=lambda path: destination.write_text('new'))
    with subtests.test('refused save leaves the disk unchanged'):
        assert saved is False and destination.read_text() == 'keep'
        assert seen and str(destination) in seen[0]
    assert tool.save_file(str(destination), confirm=lambda text: True,
                          write=lambda path: destination.write_text('new')) is True
    assert destination.read_text() == 'new'
    runner.permissions['save_file'] = False
    assert tool.save_file(str(destination), confirm=lambda text: True,
                          write=lambda path: destination.write_text('bad')) is False
    assert destination.read_text() == 'new'


def test_external_revocation_mid_batch(subtests):
    editor, runner = panel_editor()
    runner.external = True
    runner.permissions['create'] = True
    runner.mode = 'animated'
    runner.interval = 60000
    session = runner.begin('top')
    results = runner.execute(session, example(session))
    runner.step()
    assert runner.revision == 1 and len(results) == 1
    runner.permissions['create'] = False
    runner.step()
    with subtests.test('revoked creation is rechecked before the stepped mutation'):
        assert results[1]['status'] == 'error' and results[1]['code'] == 'permission_denied'
        assert runner.revision == 1
        assert sum(len(t['geometry']) for t in editor.storage_dict.values()) == 1
    runner.rollback(session)
    # The same recheck runs before an animated track preview draws anything.
    runner.permissions['create'] = True
    runner.interval = 10
    session = runner.begin('top')
    request = {'session': session, 'target': 'top', 'expected_revision': 0, 'units': 'mm',
               'operations': [{'op': 'add_track',
                               'params': {'points': [[0, 0], [10, 0], [20, 0]], 'width': 0.3}}]}
    results = runner.execute(session, request)
    adds_before = editor.canvas.new_shape_collection.return_value.add.call_count
    runner.permissions['create'] = False
    QTest.qWait(100)
    with subtests.test('revoked creation is rechecked before the animated preview'):
        assert results[0]['code'] == 'permission_denied' and runner.revision == 0
        assert editor.canvas.new_shape_collection.return_value.add.call_count == adds_before
    runner.rollback(session)


def test_delete_and_save_revalidate_after_confirmation(subtests, tmp_path, monkeypatch):
    from importlib import import_module
    from unittest.mock import Mock

    tool_module = import_module('appPlugins.ToolAutomation.Tool')
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    events = []
    recorder = SimpleNamespace(record_delete=Mock(side_effect=lambda *a: events.append('record')))
    monkeypatch.setattr(tool_module, 'history_of', lambda app: recorder, raising=False)
    state = {'obj': SimpleNamespace(obj_options={'name': 'victim'})}
    editor.app.collection = SimpleNamespace(get_by_name=lambda name: state['obj'])
    editor.app.delete_objects_now = Mock(side_effect=lambda objs: events.append('delete'))
    editor.app.object_ops = SimpleNamespace(sender_job_uses=lambda objs: False)
    tool.ui.object_combo.addItem('top')
    runner.permissions['delete_object'] = True
    runner.permissions['save_file'] = True

    def confirm_spy(side=None):
        calls = []

        def confirm(text):
            calls.append(text)
            if side is not None:
                side()
            return True

        return confirm, calls

    editor.app.call_source = 'grb_editor'
    confirm, calls = confirm_spy()
    with subtests.test('deletion is rejected while editing'):
        assert tool.delete_object('victim', confirm=confirm) is False
        assert not calls and not events
    session = runner.begin('top')
    editor.app.call_source = 'app'
    confirm, calls = confirm_spy()
    with subtests.test('deletion is rejected during a pending session'):
        assert tool.delete_object('victim', confirm=confirm) is False
        assert not calls and not events
    runner.rollback(session)
    editor.app.call_source = 'app'

    def revoke_delete():
        runner.permissions['delete_object'] = False

    confirm, _calls = confirm_spy(side=revoke_delete)
    with subtests.test('deletion rechecks the permission after confirmation'):
        assert tool.delete_object('victim', confirm=confirm) is False and not events
    runner.permissions['delete_object'] = True
    confirm, _calls = confirm_spy(side=lambda: setattr(editor.app, 'call_source', 'grb_editor'))
    with subtests.test('deletion rechecks editing after confirmation'):
        assert tool.delete_object('victim', confirm=confirm) is False and not events
    editor.app.call_source = 'app'
    confirm, _calls = confirm_spy(
        side=lambda: state.__setitem__('obj', SimpleNamespace(obj_options={'name': 'victim'})))
    with subtests.test('deletion rechecks the exact object after confirmation'):
        assert tool.delete_object('victim', confirm=confirm) is False and not events
    state['obj'] = SimpleNamespace(obj_options={'name': 'victim'})

    writes = []
    editor.app.call_source = 'grb_editor'
    session = runner.begin('top')
    confirm, calls = confirm_spy()
    with subtests.test('save is rejected during a pending session'):
        assert tool.save_file(str(tmp_path / 'a.gbr'), confirm=confirm,
                              write=lambda p: writes.append(p)) is False
        assert not calls and not writes
    runner.rollback(session)
    confirm, calls = confirm_spy()
    with subtests.test('save is rejected while editing'):
        assert tool.save_file(str(tmp_path / 'a.gbr'), confirm=confirm,
                              write=lambda p: writes.append(p)) is False
        assert not calls and not writes
    editor.app.call_source = 'app'

    def revoke_save():
        runner.permissions['save_file'] = False

    confirm, _calls = confirm_spy(side=revoke_save)
    with subtests.test('save rechecks the permission after confirmation'):
        assert tool.save_file(str(tmp_path / 'a.gbr'), confirm=confirm,
                              write=lambda p: writes.append(p)) is False and not writes
    runner.permissions['save_file'] = True
    exact = state['obj']
    confirm, _calls = confirm_spy(
        side=lambda: state.__setitem__('obj', SimpleNamespace(obj_options={'name': 'top'})))
    with subtests.test('save rechecks the exact source after confirmation'):
        assert tool.save_file(str(tmp_path / 'a.gbr'), confirm=confirm,
                              write=lambda p: writes.append(p)) is False and not writes
    state['obj'] = exact
    editor.app.f_handlers = SimpleNamespace(export_gerber=Mock(return_value='ok'))
    destination = str(tmp_path / 'exact.gbr')
    with subtests.test('save exports the exact revalidated object'):
        assert tool.save_file(destination, confirm=lambda text: True) is True
        args, kwargs = editor.app.f_handlers.export_gerber.call_args
        assert args[0] == 'top' and args[1] == destination
        assert kwargs.get('local_use') is exact and kwargs.get('use_thread') is False


def test_panel_lifecycle_activity_and_session_start(subtests):
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    tool.run(toggle=False)
    with subtests.test('idle panel controls start disabled'):
        assert not tool.step_button.isEnabled()
    session = runner.begin('top')
    with subtests.test('session start enables the idle panel'):
        assert tool.step_button.isEnabled() and 'top' in tool.target_label.text()
    runner.mode = 'animated'
    runner.interval = 60000
    results = runner.execute(session, example(session))
    tool.step_button.click()
    assert runner.revision == 1 and len(tool.activity) == 1
    tool.on_panel_replaced()
    finished = QSignalSpy(runner.finished)
    runner.interval = 10
    runner.resume()
    assert finished.wait(1000)
    with subtests.test('operations finish while the panel is closed'):
        assert runner.revision == 3 and len(tool.activity) == 1
    tool.run(toggle=False)
    with subtests.test('reopen replays the intervening activity'):
        assert len(tool.activity) == 3 and tool.ui.progress_bar.value() == 3
    runner.rollback(session)
    with subtests.test('session end disables the controls again'):
        assert not tool.step_button.isEnabled()


def test_panel_outline_uses_capture_bounds(subtests):
    from PyQt6 import QtCore, QtGui

    from appPlugins.ToolAutomation.Tool import ToolAutomation

    def png_bytes():
        buffer = QtCore.QBuffer()
        buffer.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
        image = QtGui.QImage(4, 4, QtGui.QImage.Format.Format_ARGB32)
        assert image.save(buffer, 'PNG')
        return bytes(buffer.data())

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    tool.run(toggle=False)
    tool.outline_cb.setChecked(True)
    runner.mode = 'instant'
    session = runner.begin('top')
    results = runner.execute(session, example(session))
    with subtests.test('outline follows the last edit bounds without a capture'):
        assert runner.outline_bounds == tuple(float(v) for v in results[-1]['bounds'])
    tool.show_capture({'png': png_bytes(), 'bounds': (0, 0, 5, 5)})
    with subtests.test('a direct capture moves the outline to its actual bounds'):
        assert runner.outline_bounds == (0.0, 0.0, 5.0, 5.0)
    runner.completed.emit({'index': 0, 'status': 'ok', 'revision': 3, 'bounds': (9, 9, 10, 10),
                           'capture': {'status': 'ok', 'bounds': (1, 2, 3, 4), 'png': png_bytes()}})
    with subtests.test('checkpoint capture bounds win over the edit bounds'):
        assert runner.outline_bounds == (1.0, 2.0, 3.0, 4.0)
    runner.rollback(session)


@pytest.fixture(scope='module')
def real_app():
    # A real App (headless, conftest-isolated settings/data): the stub-editor tests above
    # cannot prove the panel is reachable inside the real editing lifecycle.
    from PyQt6 import QtWidgets

    from appMain import App

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    app = App(qapp=qapp, headless=True)
    yield app
    tool = getattr(app, 'automation_tool', None)
    if tool is not None:
        tool.hide_editor_panel()
    runner = getattr(app, 'automation', None)
    if runner is not None and runner.session:
        try:
            runner.rollback(runner.session)
        except Exception:
            pass


def test_editor_local_panel_on_real_app(real_app, subtests):
    app = real_app
    tool = app.automation_tool
    app.app_obj.new_gerber_object('top')
    assert app.collection.get_by_name('top') is not None
    active = app.collection.get_active()
    if active is None or active.obj_options.get('name') != 'top':
        for candidate in app.collection.get_list():
            if candidate.obj_options.get('name') == 'top':
                app.collection.set_active('top')
                break
    app.on_editing_start()
    with subtests.test('editing keeps the ordinary plugin restrictions'):
        assert app.call_source == 'grb_editor'
        assert not app.ui.menu_plugins.isEnabled()
        assert app.ui.notebook.currentWidget() is app.ui.properties_tab
    box = app.grb_editor.ui.custom_box

    def box_widgets():
        return [box.itemAt(i).widget() for i in range(box.count()) if box.itemAt(i).widget() is not None]

    def stored():
        return sum(len(t['geometry']) for t in app.grb_editor.storage_dict.values())

    def execute_pad(session, x=10):
        app.automation.mode = 'instant'
        return app.automation.execute(session, {'session': session, 'target': 'top',
                                                'expected_revision': app.automation.revision, 'units': 'mm',
                                                'operations': [{'op': 'add_pad', 'params': {
                                                    'shape': 'C', 'position': [x, 15], 'diameter': 1.6}}]})

    with subtests.test('the editor widget carries the Automation text button'):
        assert tool._editor_button is not None and tool._editor_button in box_widgets()
        assert tool._editor_button.text()
    # Even with a measurement tool owning call_source, the open editor is detected.
    app.call_source = 'measurement'
    tool._editor_button.click()
    app.call_source = 'grb_editor'
    with subtests.test('the panel shows inside the persistent editor widget'):
        assert box.indexOf(tool) >= 0
        assert app.ui.notebook.currentWidget() is app.ui.properties_tab
        assert app.ui.properties_scroll_area.widget() is app.grb_editor.ui.grb_edit_widget
        assert not app.ui.menu_plugins.isEnabled()
    # Entering the editor loads the layer asynchronously and holds the history pending
    # token until the load lands; wait for that condition (bounded), then begin.
    for _ in range(200):
        if app.grb_editor.history.pending is None:
            break
        QTest.qWait(10)
    assert app.grb_editor.history.pending is None
    session = app.automation.begin('top')
    with subtests.test('session start enables the editor panel controls'):
        assert tool.step_button.isEnabled()
    results = execute_pad(session)
    with subtests.test('the editor panel observes session activity'):
        assert results[0]['status'] == 'ok' and tool.activity
        # The editor refresh after the operation reseats its widget; the panel rides along.
        assert box.indexOf(tool) >= 0
    tool.accept_button.click()
    with subtests.test('accept commits deterministically while the panel stays open'):
        assert app.automation.session is None
        assert stored() == 1
        assert box.indexOf(tool) >= 0
    app.grb_editor.undo()
    assert stored() == 0
    session = app.automation.begin('top')
    execute_pad(session, x=20)
    tool.rollback_button.click()
    with subtests.test('rollback restores the baseline while the panel stays open'):
        assert app.automation.session is None and stored() == 0 and box.indexOf(tool) >= 0
    session = app.automation.begin('top')
    with subtests.test('normal editor exit blocks while a session is pending'):
        assert app.on_editing_finished() == 'fail'
        assert app.call_source == 'grb_editor' and app.automation.session == session
    tool.rollback_button.click()
    assert app.automation.session is None
    session = app.automation.begin('top')
    tool.hide_editor_panel()
    with subtests.test('hiding the panel preserves the pending session'):
        assert box.indexOf(tool) == -1 and app.automation.session == session
        assert tool._editor_button in box_widgets()
    tool._editor_button.click()
    with subtests.test('the text button shows the panel again'):
        assert box.indexOf(tool) >= 0 and tool.step_button.isEnabled()
    execute_pad(session, x=25)
    app.grb_editor.deactivate_grb_editor()
    with subtests.test('forced deactivation restores the pending baseline'):
        assert app.automation.session is None
        assert stored() == 0
        assert box.indexOf(tool) == -1 and not tool._editor_shown
    index = app.ui.notebook.indexOf(app.ui.plugin_tab)
    if index >= 0:
        app.ui.notebook.removeTab(index)
    tool.run(toggle=False)
    with subtests.test('normal launch restores the detached plugin tab'):
        assert app.ui.notebook.indexOf(app.ui.plugin_tab) >= 0
        assert app.ui.notebook.currentWidget() is app.ui.plugin_tab
        assert app.ui.plugin_scroll_area.widget() is tool


def test_mode_combo_uses_canonical_data(subtests):
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    tool.run(toggle=False)
    combo = tool.mode_combo
    for index, text in enumerate(('Direct', 'Animé', 'Instantané')):
        combo.setItemText(index, text)
    combo.setCurrentIndex(1)
    with subtests.test('translated display text still selects the canonical mode'):
        assert runner.mode == 'animated' and combo.currentData() == 'animated'
    runner.mode = 'instant'
    tool.refresh()
    with subtests.test('refresh syncs the combo by data, not by text'):
        assert combo.currentData() == 'instant'


def test_query_outline_reflects_inspected_area(subtests):
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    tool.outline_cb.setChecked(True)
    assert runner.outline_enabled is True
    runner.mode = 'instant'
    session = runner.begin('top')
    results = runner.execute(session, example(session))

    def query(op, params, units='mm'):
        return runner.query(session, {'session': session, 'target': 'top', 'expected_revision': 3,
                                      'units': units, 'op': op, 'params': params})

    found = query('find_in_area', {'bounds': [40, 40, 45, 45]})
    with subtests.test('find_in_area outlines the requested empty area'):
        assert found['status'] == 'ok' and found['shapes'] == []
        assert runner.outline_bounds == (40.0, 40.0, 45.0, 45.0)
    query('find_in_area', {'bounds': [2, 2, 2.5, 2.5]}, units='in')
    with subtests.test('find_in_area converts request units to storage coordinates'):
        assert runner.outline_bounds == pytest.approx((50.8, 50.8, 63.5, 63.5))
    empty_at = query('find_at', {'position': [0, 0]})
    with subtests.test('find_at outlines the inspected point when nothing is there'):
        assert empty_at['status'] == 'ok' and empty_at['shapes'] == []
        assert runner.outline_bounds == (-0.5, -0.5, 0.5, 0.5)
    shapes = query('get_shapes', {'ids': [results[0]['created'][0]]})
    with subtests.test('get_shapes outlines the returned shape bounds'):
        assert runner.outline_bounds == tuple(shapes['shapes'][0]['bounds'])
    runner.set_outline((0, 0, 1, 1))
    runner.external = True
    denied = query('find_in_area', {'bounds': [40, 40, 45, 45]})
    with subtests.test('a denied inspection does not move the outline'):
        assert denied['code'] == 'permission_denied'
        assert runner.outline_bounds == (0.0, 0.0, 1.0, 1.0)
    runner.external = False
    runner.rollback(session)


def test_save_uses_selected_committed_object(subtests, tmp_path):
    from unittest.mock import Mock

    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    runner.permissions['save_file'] = True
    editor.app.call_source = 'app'
    obj_top = SimpleNamespace(obj_options={'name': 'top'})
    obj_second = SimpleNamespace(obj_options={'name': 'second'})
    objects = {'top': obj_top, 'second': obj_second}
    editor.app.collection = SimpleNamespace(get_by_name=lambda name: objects[name],
                                            get_names=lambda: list(objects))
    # No session has ever begun: the combo selection alone names the source.
    tool.ui.object_combo.addItem('second')
    writes = []
    with subtests.test('save before any session exports the combo selection'):
        assert tool.save_file(str(tmp_path / 'a.gbr'), confirm=lambda text: True,
                              write=lambda p: writes.append(p)) is True
        assert writes == [str(tmp_path / 'a.gbr')]
    # A stale runner target must never silently replace the combo selection.
    runner.mode = 'instant'
    editor.app.call_source = 'grb_editor'
    session = runner.begin('top')
    runner.rollback(session)
    editor.app.call_source = 'app'
    runner.target = 'top'
    editor.app.f_handlers = SimpleNamespace(export_gerber=Mock(return_value='ok'))
    assert tool.save_file(str(tmp_path / 'b.gbr'), confirm=lambda text: True) is True
    args, kwargs = editor.app.f_handlers.export_gerber.call_args
    with subtests.test('the exact combo object is exported, not runner.target'):
        assert args[0] == 'second' and kwargs.get('local_use') is obj_second
    tool.ui.object_combo.clear()
    confirm_calls = []
    with subtests.test('missing selection is reported and saves nothing'):
        assert tool.save_file(str(tmp_path / 'c.gbr'),
                              confirm=lambda text: confirm_calls.append(text) or True,
                              write=lambda p: writes.append(p)) is False
        assert not confirm_calls and len(writes) == 1
        assert 'Select' in tool.ui.error_label.text()
    tool.ui.object_combo.addItem('second')
    with subtests.test('a failed export is visibly reported'):
        assert tool.save_file(str(tmp_path / 'd.gbr'), confirm=lambda text: True,
                              write=lambda p: False) is False
        assert 'Export failed' in tool.ui.error_label.text()
    editor.app.call_source = 'grb_editor'
    confirm_calls = []
    with subtests.test('editor-busy save is visibly reported'):
        assert tool.save_file(str(tmp_path / 'e.gbr'),
                              confirm=lambda text: confirm_calls.append(text) or True,
                              write=lambda p: writes.append(p)) is False
        assert not confirm_calls and 'editing' in tool.ui.error_label.text()


def test_panel_reopen_reconciles_intervening_results(subtests):
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    tool.run(toggle=False)
    tool.outline_cb.setChecked(True)
    runner.mode = 'animated'
    runner.interval = 60000
    session = runner.begin('top')
    runner.execute(session, example(session))
    tool.step_button.click()
    assert len(tool.activity) == 1
    tool.on_panel_replaced()
    finished = QSignalSpy(runner.finished)
    runner.interval = 10
    runner.resume()
    assert finished.wait(1000)
    runner.mode = 'instant'
    captured = runner.execute(session, {'session': session, 'target': 'top', 'expected_revision': 3,
                                        'units': 'mm', 'capture': {'batch_end': True, 'bounds': (28, 13, 32, 17)},
                                        'operations': [{'op': 'add_pad', 'params': {
                                            'shape': 'C', 'position': [30, 15], 'diameter': 1.6}}]})
    assert captured[0]['status'] == 'ok'
    assert len(tool.activity) == 1
    tool.run(toggle=False)
    with subtests.test('reopen replays activity, bounds and capture from both batches'):
        assert len(tool.activity) == 4
        assert tool._last_bounds == (28, 13, 32, 17)
        assert runner.outline_bounds == (28.0, 13.0, 32.0, 17.0)
        assert tool.ui.capture_label.pixmap() is not None
    tool.on_panel_replaced()
    bad = runner.execute(session, {'session': session, 'target': 'top', 'expected_revision': 4,
                                   'units': 'mm',
                                   'operations': [{'op': 'add_pad', 'params': {
                                       'shape': 'C', 'position': [35, 15], 'diameter': -1}}]})
    assert bad[0]['status'] == 'error'
    tool.run(toggle=False)
    with subtests.test('reopen surfaces the intervening error'):
        assert len(tool.activity) == 5
        assert tool._error_text == bad[0]['message']
    runner.rollback(session)


def test_mixed_units_bounds_and_clearance_units(subtests):
    # Storage inches, requests in millimetres: operation bounds stay native (IN),
    # query bounds/violations are labelled with the request units (mm).
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    editor.units = 'IN'
    tool = ToolAutomation(editor.app)
    tool.outline_cb.setChecked(True)
    runner.mode = 'instant'
    session = runner.begin('top')
    results = runner.execute(session, {
        'session': session, 'target': 'top', 'expected_revision': 0, 'units': 'mm',
        'operations': [
            {'op': 'add_pad', 'as': 'A', 'params': {'shape': 'C', 'position': [25.4, 25.4], 'diameter': 1.2}},
            {'op': 'add_pad', 'as': 'B', 'params': {'shape': 'C', 'position': [27.0, 25.4], 'diameter': 1.2}}]})
    first, second = (r['created'][0] for r in results)

    def query(op, params, rev=2):
        return runner.query(session, {'session': session, 'target': 'top', 'expected_revision': rev,
                                      'units': 'mm', 'op': op, 'params': params})

    with subtests.test('operation bounds are native IN with bounds_units'):
        assert [r['bounds_units'] for r in results] == ['IN', 'IN']
        assert results[0]['bounds'] == pytest.approx(
            [1 - 0.6 / 25.4, 1 - 0.6 / 25.4, 1 + 0.6 / 25.4, 1 + 0.6 / 25.4])
    bounds = query('get_bounds', {'ids': [first, second]})
    with subtests.test('query bounds are request units with bounds_units'):
        assert bounds['bounds_units'] == 'mm'
        assert bounds['bounds'] == pytest.approx([24.8, 24.8, 27.6, 26.0])
    query('find_in_area', {'bounds': [0, 0, 50.8, 50.8]})
    with subtests.test('query outline converts request bounds to storage coordinates'):
        assert runner.outline_bounds == pytest.approx((0, 0, 2, 2))
    clearance = query('check_clearance', {'ids': [first], 'against': [first, second], 'minimum': 0.2})
    with subtests.test('clearance distances are labelled in request units'):
        assert clearance['violations_units'] == 'mm'
        assert clearance['violations'] == []
        assert clearance['distance'] == pytest.approx(0.4)
    accepted = runner.execute(session, {
        'session': session, 'target': 'top', 'expected_revision': 2, 'units': 'mm',
        'operations': [{'op': 'resize_pad', 'params': {'id': first, 'diameter': 1.5,
                                                        'minimum': 0.2, 'against': [first, second]}}]})
    assert accepted[0]['status'] == 'ok'
    rejected = runner.execute(session, {
        'session': session, 'target': 'top', 'expected_revision': 3, 'units': 'mm',
        'operations': [{'op': 'resize_pad', 'params': {'id': second, 'diameter': 1.5,
                                                        'minimum': 0.2, 'against': [first, second]}}]})
    with subtests.test('rejected clearance reports request-unit violations before mutation'):
        assert rejected[0]['status'] == 'error' and rejected[0]['code'] == 'clearance'
        assert rejected[0]['violations_units'] == 'mm'
        assert rejected[0]['bounds_units'] == 'IN'
        assert rejected[0]['violations'][0]['distance'] == pytest.approx(0.1)
        shapes = query('get_shapes', {'ids': [second]}, rev=3)['shapes']
        assert shapes[0]['diameter'] == pytest.approx(1.2)
    runner.rollback(session)


