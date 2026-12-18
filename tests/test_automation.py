from types import SimpleNamespace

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
    editor.canvas.camera.rect = [0, 0, 10, 10]
    tool.follow_cb.setChecked(True)
    tool.step_button.click()
    bounds = results[-1]['bounds']
    with subtests.test('follow moves the camera only when enabled'):
        assert runner.revision == 3
        assert list(editor.canvas.camera.rect) == [bounds[0], bounds[1], bounds[2] - bounds[0],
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


def test_external_permissions_and_confirmation(subtests, tmp_path):
    from unittest.mock import Mock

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
    target_obj = SimpleNamespace(obj_options={'name': 'victim'})
    editor.app.collection = SimpleNamespace(get_by_name=lambda name: target_obj)
    editor.app.delete_objects_now = Mock()
    messages = []
    runner.permissions['delete_object'] = True
    assert tool.delete_object('victim', confirm=lambda text: messages.append(text) or False) is False
    editor.app.delete_objects_now.assert_not_called()
    assert messages and 'victim' in messages[0]
    assert tool.delete_object('victim', confirm=lambda text: True) is True
    editor.app.delete_objects_now.assert_called_once_with([target_obj])
    runner.permissions['delete_object'] = False
    called = []
    assert tool.delete_object('victim', confirm=lambda text: called.append(text) or True) is False
    assert not called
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

