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


def _pump_until(predicate):
    # Queued events are delivered before timers and a round delivers only a
    # snapshot, so pump until the condition holds instead of waiting by wall
    # clock, which can expire while the backlog is still draining.
    app = QtCore.QCoreApplication.instance()
    for _ in range(1000):
        if predicate():
            return True
        app.processEvents()
        QTest.qWait(1)
    return bool(predicate())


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
                # Wait for the paint itself: a backlog can delay it past the watchdog.
                _pump_until(lambda: bool(frames))
            runner.step()
            if advance == 'two rapid steps':
                runner.step()
            else:
                runner.resume()
        with subtests.test(advance):
            assert _pump_until(lambda: bool(completed))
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
    _pump_until(lambda: len(frames) >= 3)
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
    deadline = QtCore.QElapsedTimer()
    deadline.start()
    while (runner.running or not observed) and deadline.elapsed() < 2000:
        QTest.qWait(10)
    assert not runner.running and observed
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
    deadline.restart()
    while runner.running and deadline.elapsed() < 2000:
        QTest.qWait(10)
    assert not runner.running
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
    # no save and no project load runs
    editor.app.save_in_progress = editor.app.project_save_pending = False
    editor.app.f_handlers._load = None
    editor.app.app_obj.load_batches = set()
    runner = Automation(editor)
    editor.app.automation = runner
    return editor, runner


def test_panel_session_controls(subtests, monkeypatch):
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
        assert 'top' in tool.ui.info_button.toolTip()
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
    assert runner.paused and tool.pause_button.text() == 'Resume'
    tool.pause_button.click()
    assert not runner.paused and tool.pause_button.text() == 'Pause'
    tool.pause_button.click()
    assert runner.paused and tool.pause_button.text() == 'Resume'
    # Follow is opt-in: only then does the camera move to the new geometry.
    # The production canvas camera is canvas.view.camera (PlotCanvas).
    editor.canvas.view.camera.rect = [0, 0, 10, 10]
    tool.follow_cb.setChecked(True)
    tool.step_button.click()
    bounds = results[-1]['bounds']
    with subtests.test('follow moves the camera only when enabled'):
        assert runner.revision == 3
        assert list(editor.canvas.view.camera.rect) == pytest.approx(
            [bounds[0], bounds[1], bounds[2] - bounds[0], bounds[3] - bounds[1]])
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
    assert not tool.pause_button.isEnabled() and tool.pause_button.text() == 'Pause'
    monkeypatch.setattr(tool, '_confirm_dialog', lambda text: True)
    tool.rollback_button.click()
    with subtests.test('rollback removes the pending work'):
        assert runner.session is None and not editor.storage_dict
    runner.clear_outline()


def test_replay_baseline(tmp_path, monkeypatch):
    import json
    from PyQt6 import QtWidgets
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    runner.mode = 'instant'
    tool = ToolAutomation(editor.app)
    tool.run(toggle=False)
    path = tmp_path / 'macro.json'
    monkeypatch.setattr(QtWidgets.QFileDialog, 'getSaveFileName', lambda *args: (str(path), ''))
    monkeypatch.setattr(QtWidgets.QFileDialog, 'getOpenFileName', lambda *args: (str(path), ''))
    session = runner.begin('top')
    tool.ui.recording_button.click()
    monkeypatch.setattr(runner.capture, 'checkpoint', lambda policy: {'png': b'image-payload'})
    first = runner.execute(session, dict(example(session), token='private', capture={'batch_end': True}))
    identity = first[0]['created'][0]
    runner.execute(session, dict(example(session), expected_revision=3, units='in', operations=[
        {'op': 'move_shape', 'params': {'id': first[1]['created'][0], 'offset': [1, 0]}},
        {'op': 'delete_shape', 'params': {'id': identity}}]))
    assert runner.revision == 5
    expected = [s.geo['solid'].wkb for s in editor._rendered_geometry]
    tool.ui.save_recording_button.click()
    text = path.read_text(encoding='utf-8')
    assert identity not in text and 'private' not in text and 'image-payload' not in text
    macro = json.loads(text)
    assert macro['checkpoints'] == [2]
    runner.commit(session)
    with pytest.raises(ValueError, match='baseline'):
        runner.replay(macro, 'top')
    editor.undo()
    assert not editor.storage_dict
    runner.save_recording(path)
    assert path.read_text(encoding='utf-8') == text
    session = runner.begin('top')
    runner.execute(session, example(session))
    stale = tmp_path / 'stale.json'
    with pytest.raises(ValueError):
        runner.save_recording(stale)
    assert not stale.exists() and not tool.ui.save_recording_button.isEnabled()
    runner.rollback(session)
    for selected in (False, True):
        session = runner.begin('top')
        runner.execute(session, example(session))
        if selected:
            runner.record(session)
        with monkeypatch.context() as settings:
            settings.setitem(editor.app.options, 'gerber_circle_steps_mode', 'fixed')
            settings.setitem(editor.app.options, 'gerber_circle_steps', 176)
            track = example(session)['operations'][-1]
            result = runner.execute(session, dict(example(session), expected_revision=3, operations=[track]))
            assert result[0]['status'] == 'ok' and runner.revision == 4
        # Restoring preferences cannot make the already generated track reproducible.
        with pytest.raises(ValueError, match='resolution'):
            runner.record(session)
        runner.commit(session)
        if selected:
            with pytest.raises(ValueError, match='resolution'):
                runner.save_recording(path)
            assert path.read_text(encoding='utf-8') == text
        editor.undo()
        assert not editor.storage_dict
    runner.external = True
    with pytest.raises(ValueError):
        runner.replay(macro, 'top')
    runner.external = False
    with pytest.raises(ValueError, match='not permitted'):
        runner.replay(macro, 'top')
    for key in ('create', 'modify', 'remove_shape'):
        tool.ui.replay_permissions[key].click()
    with pytest.raises(ValueError, match='[Cc]apture'):
        runner.replay(macro, 'top')
    assert not runner.session and not editor.storage_dict
    tool.ui.replay_permissions['capture'].click()
    assert not any(runner.permissions.values())
    with monkeypatch.context() as settings:
        settings.setitem(editor.app.options, 'gerber_circle_steps_mode', 'fixed')
        settings.setitem(editor.app.options, 'gerber_circle_steps', 176)
        with pytest.raises(ValueError, match='baseline'):
            runner.replay(macro, 'top')
    runner.mode = 'animated'
    for revoked, count in (('capture', 2), ('remove_shape', 4)):
        results = runner.replay(macro, 'top')
        runner.pause()
        for _ in range(count):
            runner.step()
        tool.ui.replay_permissions[revoked].click()
        runner.step()
        assert results[-1]['code'] == 'permission_denied' and runner.revision == count
        runner.rollback(runner.session)
        tool.ui.replay_permissions[revoked].click()
    runner.mode = 'instant'
    for bad in (dict(macro, version=2),
                dict(macro, operations=macro['operations'] + [dict(macro['operations'][0], op='exec')]),
                dict(macro, operations=macro['operations'] + [
                    dict(op='move_shape', units='mm', params={'id': 'new1', 'offset': [0]})])):
        with pytest.raises(ValueError):
            runner.replay(bad, 'top')
        assert not runner.session and not editor.storage_dict
    tool.ui.replay_button.click()
    assert [s.geo['solid'].wkb for s in editor._rendered_geometry] == expected
    tool.ui.back_button.click()
    assert len(editor._rendered_geometry) == 3
    tool.step_button.click()
    assert [s.geo['solid'].wkb for s in editor._rendered_geometry] == expected
    runner.commit(runner.session)
    editor.undo()
    assert not editor.storage_dict

    # A separately built equivalent input layer has different runtime IDs.
    editor.redo()
    session = runner.begin('top')
    existing = ops.shape_id(next(iter(editor._rendered_geometry)))
    runner.execute(session, dict(example(session), operations=[{'op': 'delete_shape', 'params': {'id': existing}}]))
    deletion = runner.record(session)
    runner.rollback(session)
    editor.undo()
    runner.replay(macro, 'top')
    runner.commit(runner.session)
    assert existing != ops.shape_id(next(iter(editor._rendered_geometry)))
    runner.replay(deletion, 'top')
    assert len(editor._rendered_geometry) == 1
    runner.rollback(runner.session)
    assert [s.geo['solid'].wkb for s in editor._rendered_geometry] == expected

    # A recorded custom capture keeps its image size and storage-unit bounds on
    # replay (mm request against IN storage), and a tampered macro is refused
    # before any session or editor change.
    from PyQt6 import QtGui

    editor, runner = panel_editor()
    editor.units = 'IN'
    editor.gerber_obj = SimpleNamespace(obj_options={'name': 'top', 'plot': False})
    editor.app.collection.get_list.return_value = [editor.gerber_obj]
    canvas = editor.canvas
    canvas.translate_coords.side_effect = lambda p: (p[0] * 2 / 512, 2 - p[1] * 2 / 512)
    canvas.native.isVisible.return_value = True
    canvas.camera.rect = [0, 0, 5, 5]
    canvas.view.camera.rect = [0, 0, 5, 5]
    runner.mode = 'instant'
    session = runner.begin('top')
    runner.execute(session, {
        'session': session, 'target': 'top', 'expected_revision': 0, 'units': 'mm',
        'capture': {'checkpoints': [0], 'bounds': [0, 0, 50.8, 50.8], 'resolution': [320, 320]},
        'operations': [{'op': 'add_pad', 'params': {'shape': 'C', 'position': [25.4, 25.4], 'diameter': 1.6}}]})
    recording = runner.record(session)
    runner.rollback(session)
    assert not editor.storage_dict
    runner.replay_permissions.update(create=True, modify=True, remove_shape=True, capture=True)
    frame = runner.replay(recording, 'top')[0]['capture']
    assert frame['status'] == 'ok'
    image = QtGui.QImage.fromData(frame['png'])
    assert (image.width(), image.height()) == (320, 320)
    assert frame['bounds'] == pytest.approx((0, 0, 2, 2))
    assert frame['bounds_units'] == 'IN'
    runner.rollback(runner.session)

    def damaged(value, wanted, replacement):
        if isinstance(value, (list, tuple)):
            matches = len(value) == len(wanted) and all(
                abs(item - want) < 1e-9 if isinstance(item, (int, float)) and isinstance(want, (int, float))
                else item == want for item, want in zip(value, wanted))
            return replacement if matches else [damaged(item, wanted, replacement) for item in value]
        if isinstance(value, dict):
            return {key: damaged(item, wanted, replacement) for key, item in value.items()}
        return value

    for bad in (damaged(recording, [320, 320], [4097, 320]),
                damaged(recording, [0, 0, 2, 2], [0, 0, 0, 2])):
        with pytest.raises(ValueError):
            runner.replay(bad, 'top')
        assert not runner.session and not editor.storage_dict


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


@pytest.fixture(autouse=True)
def isolated_automation_settings(tmp_path, monkeypatch):
    monkeypatch.setenv('FLATCAM_DATA_PATH', str(tmp_path / 'data'))


def test_external_permissions_and_confirmation(subtests, tmp_path):
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    with subtests.test('external permissions default to denied'):
        assert runner.permissions == {'inspect': False, 'capture': False, 'create': False,
                                       'modify': False, 'remove_shape': False,
                                       'delete_object': False, 'save_file': False, 'read_file': False,
                                       'manage_project': False, 'settings': False, 'machine': False}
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
    # Refused confirmations change nothing (successful delete/disk paths: disposable project test).
    editor.app.call_source = 'app'
    target_obj = SimpleNamespace(obj_options={'name': 'victim'}, kind='gerber')
    editor.app.collection = SimpleNamespace(get_by_name=lambda name: target_obj)
    deleted = []
    editor.app.delete_objects_now = lambda objs: deleted.append(objs)
    messages = []
    runner.permissions['delete_object'] = True
    assert tool.delete_object('victim', confirm=lambda text: messages.append(text) or False) is False
    assert not deleted and messages and 'victim' in messages[0]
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


def check_remote_history_during_drawing(subtests):
    from appMCP.Gerber import Client

    for action in ('automation_undo', 'automation_redo'):
        with subtests.test(action=action):
            editor, runner = panel_editor()
            runner.permissions.update(inspect=True, create=True, modify=True)
            runner.mode = 'instant'
            client = Client(editor.app)
            session = client.begin('top')['session']
            request = example(session)
            request['operations'] = request['operations'][:1]
            assert client.call('automation_execute_batch', request)['status'] == 'ok'
            scope = dict(session=session, target='top', units='mm', expected_revision=1)
            client.call('automation_commit', scope)
            if action == 'automation_redo':
                scope['expected_revision'] = client.call('automation_undo', scope)['revision']
            drawing = [(3, 5), (4, 6)]
            editor.active_tool = SimpleNamespace(clean_up=drawing.clear)
            editor.in_action = True
            with pytest.raises(ValueError):
                client.call(action, scope)
            assert editor.in_action and drawing == [(3, 5), (4, 6)]
            editor.in_action = False
            assert client.call(action, scope)['status'] == 'ok'


def check_stale_disconnect(subtests):
    from vispy.util.event import EventEmitter
    from appMCP.Gerber import Client

    for changed in ('target', 'units'):
        with subtests.test(changed=changed):
            editor, runner = panel_editor()
            runner.permissions.update(inspect=True, create=True, capture=True)
            client = Client(editor.app)
            session = client.begin('top')['session']
            draw = EventEmitter(type='draw')
            editor.canvas.events.draw = draw
            client.call('automation_execute_batch', example(session))
            assert runner.revision == 1
            frame = runner.capture.capture_canvas(1)
            assert not frame.done()
            original_units = editor.units
            if changed == 'target':
                editor.gerber_obj.obj_options['name'] = 'renamed'
            else:
                editor.units = 'IN' if original_units.upper() == 'MM' else 'MM'
            client.close()
            assert frame.done() and frame.result()['status'] == 'error'
            editor.units = original_units
            editor.gerber_obj.obj_options['name'] = 'top'
            runner.permissions['create'] = False
            draw()
            runner.resume()
            QTest.qWait(20)
            assert runner.session == session and not runner.running and runner.revision == 1
            assert sum(len(t['geometry']) for t in editor.storage_dict.values()) == 1
            runner.rollback(session)
            assert not any(t['geometry'] for t in editor.storage_dict.values())


def check_mcp_editor_lifecycle(app, subtests):
    from contextlib import contextmanager

    from appMCP.Gerber import Client

    for source in ('grb_editor', 'app'):
        with subtests.test('expired save still pending', source=source):
            token = object()
            history = SimpleNamespace(pending=token, session=2)
            runner = SimpleNamespace(editor=SimpleNamespace(history=history))
            stalled = Client(SimpleNamespace(automation=runner, call_source=source))
            stalled.editor_session = 1
            stalled.finishing = (1, float('-inf'))
            with pytest.raises(ValueError, match='locally'):
                stalled.progress()
            assert history.pending is token and stalled.finishing is None

    client = Client(app)
    runner = app.automation
    runner.permissions.update(create=True)
    app.app_obj.new_gerber_object('existing')
    app.collection.set_active('existing')
    for name in ('remote', 'second', 'third'):
        if name == 'second':
            app.collection.set_all_inactive()
        elif name == 'third':
            app.collection.set_active('existing')
            app.collection.set_active('remote')
        app.ui.notebook.setCurrentWidget(app.ui.properties_tab)
        previous = app.collection.get_selected()
        widget = app.ui.properties_scroll_area.widget()
        client.call('flatcam_create_object', dict(name=name, kind='gerber'))
        with subtests.test('creation preserves Properties', name=name):
            assert app.collection.get_selected() == previous
            assert app.ui.notebook.currentWidget() is app.ui.properties_tab
            assert app.ui.properties_scroll_area.widget() is widget
    runner.permissions.update(inspect=True)
    runner.mode = 'instant'

    def call(name, args):
        response = client.call(name, args)
        # Loading and closing have their own deadlines in Client.progress().
        while response is None and (client.loading or client.finishing):
            QTest.qWait(10)
            response = client.progress()
        for _ in range(500):
            if response is not None:
                return response
            QTest.qWait(10)
            response = client.progress()
        pytest.fail('Editor did not complete')

    @contextmanager
    def editor_case():
        try:
            yield
        finally:
            if runner.session:
                runner.rollback(runner.session)
            if app.call_source == 'grb_editor':
                app.on_editing_finished(gerber_action='discard')
                for _ in range(500):
                    if app.call_source == 'app':
                        break
                    QTest.qWait(10)
                assert app.call_source == 'app'

    for opened in (False, True):
        with editor_case():
            if not opened:
                call('flatcam_select_object', dict(name='remote'))
                app.on_editing_start()
            assert client.begin('remote') is None
            editor = app.grb_editor
            editor.apply_load_result(dict(pending=editor.history.pending, error='Load failed'))
            for attempt in (client.progress, lambda: client.begin('remote'), lambda: runner.begin('remote')):
                with subtests.test('failed load blocks automation', opened=opened), pytest.raises(ValueError):
                    attempt()
                assert runner.session is None

    with subtests.test('a successful empty reload leaves the user editor open'), editor_case():
        call('flatcam_select_object', dict(name='remote'))
        app.on_editing_start()
        session = call('gerber_start_edit', dict(target='remote'))['session']
        call('gerber_cancel_edit', dict(session=session, target='remote', units='mm', expected_revision=0))
        assert app.call_source == 'grb_editor'

    for action in ('gerber_finish_edit', 'gerber_cancel_edit'):
        with subtests.test(action=action), editor_case():
            session = call('gerber_start_edit', dict(target='remote'))['session']
            scope = dict(session=session, target='remote', units='mm', expected_revision=0)
            call('gerber_add_pad', dict(scope, params=example(session)['operations'][0]['params']))
            call(action, dict(scope, expected_revision=1))
            assert app.call_source == 'app'
            call('flatcam_select_object', dict(name='existing'))
            obj = app.collection.get_by_name('remote')
            assert sum(len(t['geometry']) for t in obj.tools.values()) == 1


def check_mcp_requests(subtests):
    from appMCP.Gerber import Client

    editor, runner = panel_editor()
    editor.app.collection = SimpleNamespace(get_list=lambda: [])
    runner.permissions.update(inspect=True, create=True, capture=True)
    runner.mode = 'instant'
    client = Client(editor.app)
    opened = client.begin('top')
    assert 'add_pad' in opened['operations'] and 'delete_shape' not in opened['operations']
    session = opened['session']
    scope = dict(session=session, target='top', units='in', expected_revision=0)
    with subtests.test('parameterless aperture cleanup still checks deletion permission'):
        denied = client.call('gerber_delete_unused_apertures', scope)
        assert denied['code'] == 'permission_denied' and runner.revision == 0
    area = dict(scope, bounds=[0, 0, 1, 1], resolution=[64, 64])
    with subtests.test('external inches crop native millimetres'):
        frame = client.call('canvas_capture_area', area)
        assert frame['bounds'] == pytest.approx((0, 0, 25.4, 25.4))
        assert frame['bounds_units'].upper() == 'MM'
        runner.follow = True
        client.call('canvas_zoom_area', dict(scope, bounds=[1, 2, 3, 5]))
        assert editor.canvas.view.camera.rect == pytest.approx([25.4, 50.8, 50.8, 76.2])
        runner.follow = False
    for invalid, code in [(None, 'invalid_operation'), ({'op': []}, 'invalid_operation'),
                          ({'op': 'run_script', 'params': {}}, 'unsupported_operation')]:
        with subtests.test(invalid=invalid):
            request = example(session)
            request['operations'][1] = invalid
            response = client.call('automation_execute_batch', request)
            assert response['index'] == 1 and response['code'] == code and runner.revision == 0
    editor.in_action = True
    for name, args in [('gerber_get_bounds', scope), ('canvas_capture_area', area)]:
        with subtests.test(name=name), pytest.raises(ValueError):
            client.call(name, args)
    editor.in_action = False
    runner.mode = 'animated'
    runner.interval = 10
    finished = QSignalSpy(runner.finished)
    runner.completed.connect(lambda result: setattr(editor, 'in_action', True))
    try:
        with subtests.test('drawing interrupts queued operations'):
            client.call('automation_execute_batch', example(session))
            for _ in range(200):
                if finished:
                    break
                QTest.qWait(10)
            assert len(finished) == 1
            assert runner.revision == 1 and not runner.running and editor.in_action
            editor.in_action = False
            response = client.progress()
            assert response is not None and response['index'] == 1
            client.call('gerber_cancel_edit', dict(scope, expected_revision=runner.revision))
            assert editor.app.call_source == 'grb_editor'
            scope['session'] = client.begin('top')['session']
            client.call('gerber_finish_edit', scope)
            assert editor.app.call_source == 'grb_editor'
    finally:
        editor.in_action = False
        if runner.session:
            runner.rollback(runner.session)


def check_server_exit(subtests, monkeypatch):
    import threading
    from unittest.mock import MagicMock, Mock
    from PyQt6 import QtCore, QtWidgets
    from PyQt6.QtNetwork import QHostAddress, QTcpSocket
    from PyQt6.QtTest import QSignalSpy
    from appHandlers import appLifecycle
    from appMCP.Server import Server
    import flatcam

    def reachable(port):
        socket = QTcpSocket()
        socket.connectToHost(QHostAddress(QHostAddress.SpecialAddress.LocalHost), port)
        connected = socket.waitForConnected(500)
        socket.abort()
        return connected

    def quit_app(save_answer, at_hide):
        app = MagicMock()
        app.headless, app.call_source = False, 'app'
        app.preferencesUiManager.save_defaults_before_exit.return_value = save_answer
        app.ui.hide.side_effect = at_hide
        lifecycle = SimpleNamespace(app=app, inform=Mock(), log=Mock(), _confirm_tools_database=lambda: True)
        with monkeypatch.context() as patch:
            patch.setattr(appLifecycle, 'confirm_job_exit', lambda *args: True)
            patch.setattr(appLifecycle, 'stop_deferred_updates', Mock())
            patch.setattr(appLifecycle, 'stop_pool_logging', Mock())
            patch.setattr(QtCore, 'QSettings', MagicMock())
            patch.setattr(QtWidgets.QApplication, 'quit', Mock())
            patch.setattr(QtCore.QTimer, 'singleShot', Mock())
            return appLifecycle.AppLifecycle.quit_application(lifecycle, silent=True)

    class Box:
        """The critical error message box; the user presses "Return"."""
        def __init__(self):
            self.text = ''
            boxes.append(self)

        def __getattr__(self, name):
            return lambda *args: None

        def setText(self, text):
            self.text = text

        def addButton(self, label, role):
            return label

        def exec(self):
            self.open_port = server is not None and reachable(port)
            # the box can be the only window on screen: its close must not end the application
            self.quits_on_close = QtWidgets.QApplication.quitOnLastWindowClosed()

        def clickedButton(self):
            return 'Return'

    editor, runner = panel_editor()
    editor.app.projects = None
    server = Server(editor.app)
    stopped = QSignalSpy(server.stopped)
    client_socket = None

    def start_with_client():
        nonlocal client_socket
        server.start()
        client_socket, _ = _streamable_open_get(server, path='/sse')
        assert server.connected and reachable(server.port)
        return server.port

    def assert_closed(port, count):
        assert not reachable(port) and server.token == ''
        assert not server.connected and len(stopped) == count

    try:
        with subtests.test('a cancelled exit leaves the server running'):
            port, token = start_with_client(), server.token
            assert quit_app(False, None) is False
            assert server.connected and reachable(port) and server.token == token and len(stopped) == 0
        with subtests.test('an exit closes the server before the window hides'):
            seen = []
            assert quit_app(True, lambda: seen.append(reachable(port))) is True
            assert seen == [False]
            assert_closed(port, 1)
        with subtests.test('a client that fails to close does not keep the server open'):
            port = start_with_client()
            server.client.close = Mock(side_effect=OSError('broken'))
            server.stop()
            assert_closed(port, 2)
        boxes = []
        with subtests.test('a critical error closes the server before the message box'):
            port = start_with_client()
            before = QtWidgets.QApplication.quitOnLastWindowClosed()
            assert flatcam.critical_error_box('boom', Box) is False
            assert boxes[-1].quits_on_close is False
            assert QtWidgets.QApplication.quitOnLastWindowClosed() == before
            assert boxes[-1].open_port is False and 'MCP server was stopped' in boxes[-1].text
            assert_closed(port, 3)
            port = start_with_client()
            assert server.token and reachable(port)
            server.stop()
            flatcam.critical_error_box('boom', Box)
            assert 'MCP' not in boxes[-1].text
        with subtests.test('a stop from a worker thread'):
            port = start_with_client()
            count = len(stopped)
            worker = threading.Thread(target=flatcam.stop_mcp_servers, daemon=True)
            worker.start()
            worker.join(5)
            assert not worker.is_alive() and server.token == ''
            assert _streamable_wait(lambda: len(stopped) == count + 1)
            assert_closed(port, count + 1)
    finally:
        server.stop()


def test_disconnect_and_revocation(subtests, request, monkeypatch):
    import json
    from PyQt6.QtNetwork import QTcpSocket
    from appMCP.Server import Server

    check_external_revocation_mid_batch(subtests)
    check_remote_history_during_drawing(subtests)
    check_server_exit(subtests, monkeypatch)
    check_stale_disconnect(subtests)
    check_mcp_requests(subtests)
    check_mcp_editor_lifecycle(request.getfixturevalue('real_app'), subtests)
    editor, runner = panel_editor()
    editor.gerber_obj.kind = 'gerber'
    editor.app.collection = SimpleNamespace(get_list=lambda: [editor.gerber_obj],
                                            get_active=lambda: editor.gerber_obj)
    editor.app.projects = None
    server = Server(editor.app)
    server.start()

    def wait(predicate):
        for _ in range(2000):
            if predicate():
                return
            QTest.qWait(10)
        assert predicate()

    def send(path, data=None, token=None):
        socket = QTcpSocket()
        socket.connectToHost('127.0.0.1', server.port)
        body = json.dumps(data).encode() if data else b''
        header = '%s %s HTTP/1.1\r\nHost: 127.0.0.1:%s\r\nAuthorization: Bearer %s\r\n' % (
            'POST' if data else 'GET', path, server.port, token)
        socket.write((header + 'Content-Type: application/json\r\nContent-Length: %d\r\n\r\n' % len(body)).encode()
                     + body)
        wait(socket.bytesAvailable)
        return socket, bytes(socket.readAll())

    try:
        assert b'401' in send('/sse')[1]
        for disconnect in (False, True):
            with subtests.test(disconnect=disconnect):
                runner.permissions['create'] = True
                stream, greeting = send('/sse', token=server.token)
                path = greeting.split(b'data: ')[1].splitlines()[0].decode()
                assert b'401' in send(path, dict(jsonrpc='2.0', id=3, method='tools/list'))[1]

                def rpc(method, params, notification=False):
                    request = dict(jsonrpc='2.0', method=method, params=params)
                    if not notification:
                        request['id'] = 1
                    assert b'202' in send(path, request, server.token)[1]
                    if not notification:
                        received = bytearray()

                        # a long response comes in more than one read, and a change of the tool list
                        # can come before or after it
                        def responses():
                            received.extend(bytes(stream.readAll()))
                            events = bytes(received).split(b'\n\n')[:-1]
                            messages = (json.loads(event.split(b'data: ')[1]) for event in events)
                            return [message for message in messages if 'id' in message]

                        wait(responses)
                        return responses()[0]['result']

                rpc('initialize', dict(protocolVersion='2024-11-05', capabilities={},
                                       clientInfo=dict(name='test', version='1')))
                rpc('notifications/initialized', {}, True)
                # A local editor change (no MCP request) pushes exactly one
                # list_changed; idle polls and reconnects must stay silent.
                source = editor.app.call_source
                QTest.qWait(260)
                assert not stream.bytesAvailable()
                listed = {t['name'] for t in rpc('tools/list', {})['tools']}
                assert ('flatcam_create_object' in listed) == (source == 'app')
                editor.app.call_source = 'app' if source != 'app' else 'geo_editor'
                wait(stream.bytesAvailable)
                assert bytes(stream.readAll()).count(b'notifications/tools/list_changed') == 1
                QTest.qWait(450)
                assert not stream.bytesAvailable()
                changed = {t['name'] for t in rpc('tools/list', {})['tools']}
                assert changed != listed
                assert ('flatcam_create_object' in changed) == (editor.app.call_source == 'app')
                assert any(n.startswith('geometry_') for n in changed) == \
                    (editor.app.call_source == 'geo_editor')
                editor.app.call_source = source
                wait(stream.bytesAvailable)
                assert bytes(stream.readAll()).count(b'notifications/tools/list_changed') == 1
                if source != 'grb_editor':
                    editor.app.call_source = 'grb_editor'
                    wait(stream.bytesAvailable)
                    assert bytes(stream.readAll()).count(b'notifications/tools/list_changed') == 1
                listing = dict(name='flatcam_list_objects', arguments={})
                if not disconnect:
                    assert rpc('tools/call', listing)['isError']
                runner.permissions.update(inspect=True, create=True)
                if not disconnect:
                    wait(stream.bytesAvailable)
                    assert bytes(stream.readAll()).count(b'notifications/tools/list_changed') == 1
                objects = rpc('tools/call', listing)['structuredContent']['objects']
                assert objects == [dict(name='top', kind='gerber')]
                if disconnect:
                    # A reconnect cannot take over the previous client's provisional work.
                    previous = dict(scope, expected_revision=1)
                    assert rpc('tools/call', dict(name='automation_commit', arguments=previous))['isError']
                    assert runner.session and runner.revision == 1
                    runner.cancel()
                start = rpc('tools/call', dict(name='automation_begin', arguments=dict(target='top')))
                args = example(start['structuredContent']['session'])
                args['operations'].pop()
                scope = {k: v for k, v in args.items() if k != 'operations'}
                assert rpc('tools/call', dict(name='canvas_capture', arguments=scope))['isError']
                runner.mode = 'animated'
                # no operation starts by itself: the client is lost, or the right revoked, between two
                runner.interval = 60000
                send(path, dict(jsonrpc='2.0', id=2, method='tools/call',
                                params=dict(name='automation_execute_batch', arguments=args)), server.token)
                runner.step()
                runner.resume()
                assert runner.revision == 1 and runner.running
                if disconnect:
                    stream.abort()
                else:
                    runner.permissions['create'] = False
                    runner.interval = 10
                    runner.resume()
                wait(lambda: not runner.running)
                assert runner.revision == 1 and runner.session
                stream.abort()
                QTest.qWait(10)
                if disconnect:
                    runner.cancel()
                else:
                    # The editor closes while disconnected: the reconnect above
                    # must snapshot afresh, not replay the stale tool list.
                    wait(lambda: server.stream is None)
                    editor.app.call_source = 'app'
    finally:
        server.stop()


def check_external_revocation_mid_batch(subtests):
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
    with subtests.test('revoked creation is rechecked before the animated preview'):
        for _ in range(200):
            if not runner.running:
                break
            QTest.qWait(10)
        assert not runner.running and len(results) == 1
        assert results[0]['code'] == 'permission_denied' and runner.revision == 0
        assert editor.canvas.new_shape_collection.return_value.add.call_count == adds_before
    runner.rollback(session)


def test_delete_save_refusals_and_revalidation(subtests, tmp_path):
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    deleted = []
    state = {'obj': SimpleNamespace(obj_options={'name': 'victim'}, kind='gerber')}
    editor.app.collection = SimpleNamespace(get_by_name=lambda name: state['obj'])
    editor.app.delete_objects_now = lambda objs: deleted.append(objs)
    editor.app.object_ops = SimpleNamespace(sender_job_uses=lambda objs: False,
                                            delete_objects_now=lambda objs: deleted.append(objs))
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
        assert not calls and not deleted
    session = runner.begin('top')
    editor.app.call_source = 'app'
    confirm, calls = confirm_spy()
    with subtests.test('deletion is rejected during a pending session'):
        assert tool.delete_object('victim', confirm=confirm) is False
        assert not calls and not deleted
    runner.rollback(session)
    editor.app.call_source = 'app'

    def revoke_delete():
        runner.permissions['delete_object'] = False

    confirm, _calls = confirm_spy(side=revoke_delete)
    with subtests.test('deletion rechecks the permission after confirmation'):
        assert tool.delete_object('victim', confirm=confirm) is False and not deleted
    runner.permissions['delete_object'] = True
    confirm, _calls = confirm_spy(side=lambda: setattr(editor.app, 'call_source', 'grb_editor'))
    with subtests.test('deletion rechecks editing after confirmation'):
        assert tool.delete_object('victim', confirm=confirm) is False and not deleted
    editor.app.call_source = 'app'
    confirm, _calls = confirm_spy(
        side=lambda: state.__setitem__('obj', SimpleNamespace(obj_options={'name': 'victim'}, kind='gerber')))
    with subtests.test('deletion rechecks the exact object after confirmation'):
        assert tool.delete_object('victim', confirm=confirm) is False and not deleted
    state['obj'] = SimpleNamespace(obj_options={'name': 'victim'}, kind='gerber')

    writes = []
    editor.app.call_source = 'grb_editor'
    session = runner.begin('top')
    confirm, calls = confirm_spy()
    with subtests.test('save is rejected during a pending session'):
        assert tool.save_file(str(tmp_path / 'a.gbr'), confirm=confirm,
                              write=lambda p: writes.append(p)) is False
        assert not calls and not writes
    runner.rollback(session)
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
        side=lambda: state.__setitem__('obj', SimpleNamespace(obj_options={'name': 'top'}, kind='gerber')))
    with subtests.test('save rechecks the exact source after confirmation'):
        assert tool.save_file(str(tmp_path / 'a.gbr'), confirm=confirm,
                              write=lambda p: writes.append(p)) is False and not writes
    state['obj'] = exact


def test_panel_lifecycle_and_replay(subtests):
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    tool.run(toggle=False)
    tool.outline_cb.setChecked(True)
    with subtests.test('idle panel controls start disabled'):
        assert not tool.step_button.isEnabled()
    session = runner.begin('top')
    with subtests.test('session start enables the idle panel'):
        assert tool.step_button.isEnabled() and 'top' in tool.ui.info_button.toolTip()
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
    # A second batch (with a capture) and a third (with an error) run while closed:
    # reopening must reconcile activity, bounds, outline, preview and error.
    tool.on_panel_replaced()
    runner.mode = 'instant'
    captured = runner.execute(session, {'session': session, 'target': 'top', 'expected_revision': 3,
                                        'units': 'mm', 'capture': {'batch_end': True, 'bounds': (28, 13, 32, 17)},
                                        'operations': [{'op': 'add_pad', 'params': {
                                            'shape': 'C', 'position': [30, 15], 'diameter': 1.6}}]})
    assert captured[0]['status'] == 'ok'
    assert len(tool.activity) == 3
    tool.run(toggle=False)
    with subtests.test('reopen replays activity, bounds and capture from both batches'):
        assert len(tool.activity) == 4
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
    with subtests.test('session end disables the controls again'):
        assert not tool.step_button.isEnabled()
    session = runner.begin('top')
    with subtests.test('a new session clears the previous session panel state'):
        assert tool.activity == [] and tool.ui.activity_list.count() == 0
        assert tool.ui.error_label.text() == ''
        assert tool.ui.capture_label.pixmap().isNull()
        assert runner.outline_bounds is None
    runner.rollback(session)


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
    # these tests call the single tools, which the default Menu profile does not list
    profiles = app.automation_tool.ui.mcp_profile_combo
    profiles.setCurrentIndex(profiles.findData('full'))
    yield app
    profiles = app.automation_tool.ui.mcp_profile_combo
    profiles.setCurrentIndex(profiles.findData('menu'))
    tool = getattr(app, 'automation_tool', None)
    if tool is not None:
        tool.hide_editor_panel()
    runner = getattr(app, 'automation', None)
    if runner is not None and runner.session:
        try:
            runner.rollback(runner.session)
        except Exception:
            pass


def test_project_object_operations(real_app, monkeypatch):
    from shapely import LineString

    from appHandlers import appHistory
    from appMCP.Gerber import Client

    monkeypatch.setattr(appHistory, 'RECORD_IN_HEADLESS', True)
    app = real_app
    runner = app.automation
    monkeypatch.setattr(runner, 'permissions', dict(runner.permissions, inspect=True, create=True, modify=True))
    client = Client(app)
    names = ['layout_left', 'layout_right']
    for index, name in enumerate(names):
        app.app_obj.new_geometry_object(name)
        obj = app.collection.get_by_name(name)
        obj.tools[1]['solid_geometry'] = [LineString([(index * 10, 0), (index * 10 + 2, 2)])]
    client.call('flatcam_select_objects', dict(action='replace', names=names))
    assert 'flatcam_transform_objects' in client.tools
    monkeypatch.setattr(runner, 'mcp_profile', 'compact', raising=False)
    assert 'flatcam_transform_objects' in client.call('automation_search', dict(query='transform'))['tools']
    assert 'flatcam_transform_objects' not in client.tools

    def execute(tool, **args):
        return client.call('automation_execute', dict(name='flatcam_' + tool, arguments=args))

    def workflow(action, **args):
        return client.call('automation_execute', dict(name='workflow_' + action, arguments=args))

    page = client.call('automation_search', dict(query='*', category='workflow', limit=2))
    assert len(page['tools']) == 2 and page['next_offset'] == 2
    assert all(name.startswith('workflow_') for name in page['tools'])
    categories = client.call('automation_execute', dict(name='app_get_capabilities'))
    assert categories['categories']['cam'] > 0
    assert 'flatcam_isolate' in client.call('automation_search', dict(query='*', category='cam'))['tools']
    assert 'file_import' not in client.call('automation_search', dict(query='*', category='files'))['tools']
    assert 'flatcam_machine_stop' not in client.call('automation_search', dict(query='*'))['tools']
    with pytest.raises(PermissionError):
        execute('machine_stop')
    with monkeypatch.context() as granted:
        granted.setitem(runner.permissions, 'machine', True)
        assert 'flatcam_machine_stop' in client.call('automation_search', dict(query='*'))['tools']
        with pytest.raises(ValueError):
            workflow('validate', steps=[dict(name='flatcam_machine_stop')])
    with pytest.raises(ValueError):
        workflow('validate', steps=[dict(name='flatcam_edit_gcode_copy',
                                         arguments=dict(names=['job'], outname='review', snippet='prepend'))])
    steps = [dict(name='flatcam_select_objects', arguments=dict(action='clear')),
             dict(name='flatcam_select_objects', arguments=dict(action='replace', names=names))]
    with pytest.raises(ValueError):
        workflow('execute', steps=[steps[0], dict(name='flatcam_object_bounds', arguments=dict(units='bad'))])
    with monkeypatch.context() as grants:
        grants.setitem(runner.permissions, 'settings', True)
        with pytest.raises(ValueError):
            workflow('validate', steps=[dict(name='flatcam_grid_settings', arguments=dict(x=1))])
    for fields in (dict(names=names, properties={}), dict(names=names, properties=dict(color='blue')),
                   dict(names=names * 2, properties=dict(visible=False))):
        with pytest.raises(ValueError):
            workflow('execute', steps=[steps[0], dict(name='flatcam_set_object_properties', arguments=fields)])
    assert len(app.collection.get_selected()) == 2
    assert workflow('validate', steps=steps)['count'] == 2
    assert workflow('execute', steps=steps, pause_after=1)['state'] == 'paused'
    assert not app.collection.get_selected()
    assert workflow('resume')['state'] == 'completed'
    assert workflow('status')['completed'] == 2
    assert len(app.collection.get_selected()) == 2
    failed_steps = [steps[1], dict(name='flatcam_get_object', arguments=dict(name='missing')), steps[0]]
    assert workflow('execute', steps=failed_steps) is None
    failure = client.progress()
    assert failure['state'] == 'failed' and failure['failed_step'] == 1 and failure['completed'] == 1
    assert len(app.collection.get_selected()) == 2
    assert workflow('execute', steps=steps, pause_after=1)['state'] == 'paused'
    assert workflow('cancel')['state'] == 'cancelled'
    with pytest.raises(ValueError):
        workflow('resume')
    execute('select_objects', action='replace', names=names)
    with pytest.raises(ValueError):
        workflow('execute', steps=[dict(name='automation_execute', arguments=dict(name='workflow_replay'))])

    with pytest.raises(ValueError):
        execute('object_bounds', names=names, selected=True, units='mm')
    with pytest.raises(ValueError):
        execute('object_bounds', names=[names[0], 'missing'], units='mm')
    bounds = dict(selected=True, units='mm')
    assert execute('object_bounds', **bounds)['combined']['bounds'] == pytest.approx([0, 0, 12, 2])
    rotation = dict(bounds, operation='rotate', angle=90)
    runner.permissions['modify'] = False
    preview = execute('transform_objects', **rotation, preview=True)
    assert preview['combined']['bounds'] == pytest.approx([5, -5, 7, 7])
    with pytest.raises(PermissionError):
        execute('transform_objects', **rotation)
    assert execute('object_bounds', **bounds)['combined']['bounds'] == pytest.approx([0, 0, 12, 2])
    runner.permissions['modify'] = True
    rotated = execute('transform_objects', **rotation)
    assert rotated['objects'][0]['center'] == pytest.approx([6, 6]), rotated
    assert rotated['combined'] == preview['combined']
    assert execute('transform_undo')['status'] == 'ok'
    assert execute('object_bounds', **bounds)['combined']['bounds'] == pytest.approx([0, 0, 12, 2])
    assert execute('transform_redo')['status'] == 'ok'
    assert execute('object_bounds', **bounds)['combined']['bounds'] == pytest.approx([5, -5, 7, 7])
    execute('transform_undo')
    aligned = execute('layout_objects', **bounds, operation='align', edge='left')
    assert aligned['combined']['bounds'] == pytest.approx([0, 0, 2, 2])
    execute('transform_undo')
    monkeypatch.setattr(runner, 'follow', False)
    with pytest.raises(PermissionError):
        execute('view', action='zoom_in')
    with pytest.raises(PermissionError):
        execute('zoom_objects', selected=True)
    monkeypatch.setattr(runner, 'follow', True)
    assert execute('zoom_objects', selected=True)['bounds'] == pytest.approx([0, 0, 12, 2])
    from types import SimpleNamespace
    from vispy.scene.cameras import PanZoomCamera
    camera = PanZoomCamera(rect=(0, 0, 10, 10))
    with monkeypatch.context() as view:
        view.setattr(app, 'plotcanvas', SimpleNamespace(view=SimpleNamespace(camera=camera)))
        execute('view', action='locate', name=names[0], anchor='upper_right')
        assert tuple(camera.rect.center) == pytest.approx((2, 2))
        execute('view', action='jump', point=[1, 0], units='in')
        assert tuple(camera.rect.center) == pytest.approx((25.4, 0))
    original = app.grid_status()
    runner.permissions['settings'] = True
    assert execute('grid_snap', enabled=not original)['enabled'] != original
    assert execute('grid_snap', enabled=original)['enabled'] == original
    grid = execute('grid_settings')
    try:
        execute('grid_settings', units='in', x=0.1, y=0.05, magnet=0.01, linked=False)
        assert not app.ui.grid_gap_link_cb.isChecked()
        assert app.geo_editor.editor_options['global_gridx'] == pytest.approx(2.54)
        assert app.geo_editor.editor_options['global_gridy'] == pytest.approx(1.27)
        assert app.geo_editor.editor_options['global_snap_max'] == pytest.approx(0.254)
        linked = execute('grid_settings', units='mm', x=2, y=1, magnet=0.1, linked=True)
        assert linked['settings']['y'] == app.geo_editor.editor_options['global_gridx'] == 2
    finally:
        execute('grid_settings', **grid['settings'])
    execute('select_objects', action='invert')
    assert all(o.obj_options['name'] not in names for o in app.collection.get_selected())
    execute('select_objects', action='invert')
    original = [app.collection.get_by_name(n).obj_options['plot'] for n in names]
    assert execute('visibility', names=names[:1], action='isolate')['status'] == 'ok'
    assert [app.collection.get_by_name(n).obj_options['plot'] for n in names] == [True, False]
    assert execute('visibility', action='restore')['status'] == 'ok'
    assert [app.collection.get_by_name(n).obj_options['plot'] for n in names] == original
    execute('visibility', names=names, action='show')
    execute('visibility', names=names[:1], action='isolate')
    app.set_plot_visibility([], [app.collection.get_by_name(names[0])])
    execute('visibility', action='restore')
    assert [app.collection.get_by_name(n).obj_options['plot'] for n in names] == [False, True]
    copied = execute('duplicate_objects', names=names)
    assert copied['status'] == 'ok' and len(copied['created']) == 2, copied
    renamed = ['layout_copy_a', 'layout_copy_b']
    assert execute('rename_objects', names=copied['created'], new_names=renamed)['status'] == 'ok'
    array = execute('array_objects', names=renamed[:1], rows=2, columns=2, x_pitch=5, y_pitch=7, units='mm')
    assert array['status'] == 'ok' and len(array['created']) == 3, array
    assert sorted(tuple(app.collection.get_by_name(n).bounds()) for n in array['created']) == [
        (0, 7, 2, 9), (5, 0, 7, 2), (5, 7, 7, 9)]
    assert _pump_until(lambda: not app.projects.is_busy())
    # the client undoes what it made itself, but not a later step of the user
    assert execute('transform_undo')['status'] == 'ok'
    assert not any(app.collection.get_by_name(n) for n in array['created'])
    assert execute('transform_redo')['status'] == 'ok'
    assert all(app.collection.get_by_name(n) for n in array['created'])
    app.app_obj.new_geometry_object('layout_users')
    assert _pump_until(lambda: not app.projects.is_busy())
    with pytest.raises(ValueError, match='No matching'):
        execute('transform_undo')
    assert app.collection.get_by_name('layout_users') is not None
    moved = execute('transform_objects', names=renamed[:1], units='in', operation='move', dx=1, dy=0)
    assert moved['combined']['center'] == pytest.approx([1 + 1 / 25.4, 1 / 25.4])
    layout = execute('layout_objects', names=names + renamed[:1], units='mm',
                     operation='distribute', axis='x', spacing='gaps')
    assert layout['objects'][1]['center'] == pytest.approx([13.7, 1])
    app.app_obj.new_geometry_object('layout_empty')
    with pytest.raises(ValueError):
        execute('transform_objects', names=['layout_empty'], units='mm', operation='move', dx=1, dy=0, preview=True)


def test_project_selection_and_sequential_edits(real_app, monkeypatch):
    from appAutomation import ObjectShapes
    from appMCP.Gerber import Client

    app = real_app
    monkeypatch.setattr('appHandlers.appHistory.RECORD_IN_HEADLESS', True)
    runner = app.automation
    runner.permissions.update(inspect=True, create=True)
    runner.mode = 'instant'
    client = Client(app)
    names = ['batch_first', 'batch_second', 'batch_third']
    for name in names:
        app.app_obj.new_geometry_object(name)
    assert 'flatcam_edit_objects' in client.tools
    assert 'canvas_capture' not in client.tools

    def select(action, targets=None):
        args = dict(action=action)
        if targets:
            args['names'] = targets
        return [o['name'] for o in client.call('flatcam_select_objects', args)['objects']]

    assert not select('clear')
    assert select('replace', names[:1]) == names[:1]
    with pytest.raises(ValueError):
        select('replace', [names[1], 'unknown'])
    assert client.call('flatcam_get_selection', {})['objects'] == [dict(name=names[0], kind='geometry')]
    assert select('add', names[1:2]) == names[:2]
    assert select('remove', names[1:2]) == names[:1]
    assert select('toggle', names[:2]) == names[1:2]
    assert len(select('all')) == len(app.collection.get_list())
    assert select('replace', names) == names
    monkeypatch.setattr(runner, 'mcp_profile', 'compact', raising=False)
    startup = client.tools
    assert len(startup) <= 5 and 'geometry_add_path' not in startup
    assert 'geometry_add_path' in client.call('automation_search', dict(query='path', kind='geometry'))['tools']
    detail = client.call('automation_describe', dict(name='geometry_add_path', kind='geometry'))
    assert 'points' in detail['inputSchema']['properties']['params']['properties']
    request = dict(units='mm', operations=[dict(op='add_path', params=dict(points=[[1, 1], [2, 2]]))])
    execute = dict(name='flatcam_edit_objects', arguments=dict(request, selected=True))
    with pytest.raises(ValueError):
        client.call('automation_execute', dict(execute, arguments=dict(request, names=[names[0], 'unknown'])))
    assert app.call_source == 'app'
    original = ObjectShapes.load

    def revoke_second(application, obj, tool=None):
        if obj.obj_options['name'] == names[1]:
            runner.permissions['create'] = False
        return original(application, obj, tool)

    def finish(result):
        for _ in range(500):
            if result is not None:
                return result
            QTest.qWait(10)
            if runner.mcp_profile == 'compact':
                assert client.tools == startup
            result = client.progress()
        pytest.fail('Sequential editing timed out.')

    monkeypatch.setattr(ObjectShapes, 'load', revoke_second)
    result = finish(client.call('automation_execute', execute))
    assert result['status'] == 'error' and result['completed'] == names[:1], result
    assert result['code'] == 'permission_denied'
    assert result['failed'] == names[1] and result['remaining'] == names[2:]
    assert app.collection.get_by_name(names[0]).solid_geometry
    assert not app.collection.get_by_name(names[2]).solid_geometry
    assert app.call_source == 'app' and not runner.session
    assert len(client.call('automation_execute', dict(name='flatcam_get_selection'))['objects']) == 3
    runner.mcp_profile = 'full'
    assert 'flatcam_edit_objects' not in client.tools
    monkeypatch.setattr(ObjectShapes, 'load', original)
    runner.permissions['create'] = True
    result = finish(client.call('flatcam_edit_objects', dict(request, names=names[1:])))
    assert result['status'] == 'ok' and result['completed'] == names[1:]
    assert all(app.collection.get_by_name(n).solid_geometry for n in names)
    arc = dict(op='add_arc', params=dict(center=[4, 4], radius=2, start_angle=0, end_angle=90, direction='ccw'))
    result = finish(client.call('flatcam_edit_objects', dict(units='mm', names=names[:1], operations=[arc])))
    assert result['status'] == 'ok', result
    with monkeypatch.context() as grants:
        grants.setitem(runner.permissions, 'modify', True)
        grants.setitem(runner.permissions, 'remove_shape', False)
        assert 'geometry_union' not in client.catalog('geometry')
        assert 'gerber_join_shapes' not in client.catalog('gerber')
        grants.setitem(runner.permissions, 'remove_shape', True)
        assert 'geometry_union' in client.catalog('geometry')
        assert 'gerber_join_shapes' in client.catalog('gerber')
    opened = finish(client.call('automation_begin', dict(target=names[1])))
    scope = dict(session=opened['session'], target=names[1], expected_revision=0, units='in')
    result = finish(client.call('automation_import_shapes', dict(scope, source=names[0])))
    assert result['status'] == 'ok' and len(result['results']) == 2, result
    bounds = client.call('geometry_get_shapes', dict(scope, expected_revision=result['revision'], units='mm'))
    assert len(bounds['shapes']) == 3
    assert max(row['bounds'][2] for row in bounds['shapes']) == pytest.approx(6)
    finish(client.call('geometry_cancel_edit', dict(scope, expected_revision=result['revision'])))
    assert select('replace', names) == names

    layers = ['batch_top', 'batch_bottom', 'batch_mask']
    for layer in layers:
        app.app_obj.new_gerber_object(layer, autoselected=False)
    pad = example(None)['operations'][0]
    invalid_pads = [dict(shape='X'), dict(shape='R'), dict(width=1, height=2), dict(position=[1]),
                    dict(position=[1, '2']), dict(diameter=True), dict(diameter=0), dict(diameter=float('inf'))]
    invalid = [dict(op='add_pad', params=dict(pad['params'], **changes)) for changes in invalid_pads]
    invalid.append(dict(op='add_track', params=dict(points=[[1, 2], [1, 2]], width=1)))
    for bad in invalid:
        with pytest.raises(ValueError):
            client.call('flatcam_edit_objects', dict(units='mm', names=layers, operations=[pad, bad]))
        assert app.call_source == 'app' and not runner.session
        assert [o.obj_options['name'] for o in app.collection.get_selected()] == names

    result = finish(client.call('flatcam_edit_objects', dict(units='mm', names=layers, operations=[pad])))
    assert result['status'] == 'ok' and result['completed'] == layers, result
    assert [sum(len(t['geometry']) for t in app.collection.get_by_name(n).tools.values())
            for n in layers] == [1, 1, 1]
    assert app.call_source == 'app' and not runner.session

    holes = ['batch_drill', 'batch_vias']
    for name in holes:
        app.app_obj.new_excellon_object(name)
    drills = [dict(op='add_tool', params=dict(diameter=1.35)),
              dict(op='add_drill', params=dict(diameter=1.35, position=[3, 1]))]
    slot = dict(op='add_slot', params=dict(diameter=1.35, start=[1, 1], end=[1, 1]))
    with pytest.raises(ValueError):
        client.call('flatcam_edit_objects', dict(units='mm', names=holes, operations=[*drills, slot]))
    result = finish(client.call('flatcam_edit_objects', dict(units='mm', names=holes, operations=drills)))
    assert result['status'] == 'ok' and result['completed'] == holes, result
    for name in holes:
        assert sum(len(t['drills']) for t in app.collection.get_by_name(name).tools.values()) == 1
    app.collection.set_all_inactive()


def _wait_geometry_load(editor):
    for _ in range(500):
        if not editor._history_worker_pending and editor._history_lock.acquire(blocking=False):
            editor._history_lock.release()
            return
        QTest.qWait(10)
    pytest.fail('Geometry load did not complete')


@pytest.mark.parametrize('kind', ['geometry', 'excellon'])
def test_native_automation_recovery_and_exit(real_app, kind, monkeypatch, subtests):
    from threading import Event
    from shapely import LineString
    from appEditors import appGeoEditor
    from appMCP.Gerber import Client

    app = real_app
    runner, client = app.automation, Client(app)
    runner.permissions.update(inspect=True, create=True)
    runner.mode = 'instant'
    name = 'remote_' + kind
    if kind == 'geometry':
        app.app_obj.new_geometry_object(name)
        editor, tool = app.geo_editor, 'path'
        operations = [dict(op='add_path', params=dict(points=[[x, 1], [x, 2]])) for x in (3, 5)]
    else:
        app.app_obj.new_excellon_object(name)
        editor, tool = app.exc_editor, 'drill_add'
        operations = [dict(op='add_tool', params=dict(diameter=1.35)),
                      dict(op='add_drill', params=dict(diameter=1.35, position=[3, 1]))]
    obj = app.collection.get_by_name(name)
    project_tools = {'flatcam_create_object', 'flatcam_select_object'}

    def begin(delay=False):
        if delay:
            release = Event()
            load = appGeoEditor.load_geometry_shapes

            def delayed(*args, **kwargs):
                assert release.wait(5)
                return load(*args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(appGeoEditor, 'load_geometry_shapes', delayed)
                try:
                    response = client.call('automation_begin', dict(target=name))
                    assert response is None and client.progress() is None
                    assert not runner.session
                    with pytest.raises(ValueError):
                        Client(app).call('automation_begin', dict(target=name))
                finally:
                    release.set()
                    _wait_geometry_load(editor)
        else:
            response = client.call('automation_begin', dict(target=name))
        session = complete(response)['session']
        return dict(session=session, target=name, units='mm', expected_revision=0)

    def draw(scope):
        for i, item in enumerate(operations):
            args = dict(scope, expected_revision=i, params=item['params'])
            assert client.call(kind + '_' + item['op'], args)['status'] == 'ok'
        scope['expected_revision'] = len(operations)

    def finish(action, scope):
        return complete(client.call(kind + '_' + action + '_edit', scope))

    def complete(response):
        for _ in range(500):
            if response is not None:
                return response
            QTest.qWait(10)
            response = client.progress()
        pytest.fail('Native editor transition did not complete')

    try:
        assert project_tools <= client.tools.keys()
        runner.grouped_undo = False
        app.collection.set_active(name)
        app.on_editing_start()
        manual = LineString([(10, 0), (12, 1)])
        if kind == 'geometry':
            _wait_geometry_load(editor)
            editor.add_shape(manual)
        else:
            editor.on_tool_add(0.935)
        scope = begin()
        with subtests.test('editor capabilities'):
            assert not project_tools.intersection(client.tools)
        with subtests.test('drawing tools cannot take the session'):
            active = editor.active_tool
            editor.select_tool(tool)
            assert editor.active_tool is active
            editor.on_canvas_click(SimpleNamespace(button=1, pos=(5, 6)))
            assert not editor.in_action
            monkeypatch.setattr(runner, 'follow', True)
            assert client.call('canvas_zoom_area', dict(scope, bounds=[0, 0, 10, 10]))['status'] == 'ok'
        draw(scope)
        if kind == 'excellon':
            from appGUI.shortcut_actions import editor_from_selection
            editor.selected = list(editor.storage_dict[1.35].get_objects())
            move = editor_from_selection('exc_editor', 'drill_move', 'move_drill_btn', 'Move')
            move(app.ui, None)
            assert editor.active_tool is active and not editor.in_action
        commit = runner.adapter.commit
        attempts = 0

        def fail_second(tools, selection):
            nonlocal attempts
            commit(tools, selection)
            attempts += 1
            if attempts == 2:
                raise RuntimeError('accept failed')

        with monkeypatch.context() as patch:
            patch.setattr(runner.adapter, 'commit', fail_second)
            with pytest.raises(RuntimeError, match='accept failed'):
                client.call('automation_commit', scope)
        with subtests.test('failed acceptance remains reversible'):
            assert client.call('automation_rollback', scope)['editor_open']
            if kind == 'geometry':
                assert [s.geo for s in editor.storage.get_objects()] == [manual]
                editor.undo()
                assert not list(editor.storage.get_objects())
            else:
                assert 1.35 not in editor.storage_dict and 0.935 in editor.storage_dict
                editor.undo()
                assert 0.935 not in editor.storage_dict
        app.on_editing_finished(cleanup=True)
        app.qapp.processEvents()
        for action in ('cancel', 'finish'):
            scope = begin(delay=kind == 'geometry' and action == 'cancel')
            draw(scope)
            if action == 'finish':
                runner.permissions['create'] = False
                with pytest.raises(PermissionError):
                    finish(action, scope)
                assert runner.session == scope['session']
                runner.permissions['create'] = True
            assert not finish(action, scope)['editor_open']
            assert app.call_source == 'app' and project_tools <= client.tools.keys()
            assert bool(obj.solid_geometry) == (action == 'finish')
        if kind == 'geometry':
            source = obj.source_file
            failed = Event()

            def fail_load(*args, **kwargs):
                failed.set()
                raise ValueError('Geometry load failed')

            with monkeypatch.context() as patch:
                patch.setattr(appGeoEditor, 'load_geometry_shapes', fail_load)
                with pytest.raises(ValueError):
                    begin()
                _wait_geometry_load(editor)
            assert failed.is_set() and not list(editor.storage.get_objects())
            with pytest.raises(ValueError):
                begin()
            client.close()
            client = Client(app)
            with pytest.raises(ValueError):
                begin()
            with pytest.raises(ValueError):
                runner.begin(name)
            assert not runner.session and app.call_source == 'geo_editor'
            assert editor.fcgeometry is obj and obj.source_file == source
            app.on_editing_finished(cleanup=True)
            app.qapp.processEvents()
            assert app.call_source == 'app'
        app.collection.set_active(name)
        app.on_editing_start()
        if kind == 'geometry':
            _wait_geometry_load(editor)
            assert [list(s.geo.coords) for s in editor.storage.get_objects()] == [
                [(3, 1), (3, 2)], [(5, 1), (5, 2)]]
        else:
            drill, = editor.storage_dict[1.35].get_objects()
            assert drill.geo.centroid.coords[0] == pytest.approx((3, 1))
        assert finish('cancel', begin())['editor_open']
        assert finish('finish', begin())['editor_open']
        assert app.call_source != 'app'
    finally:
        if runner.session:
            runner.rollback(runner.session)
        if app.call_source != 'app':
            app.on_editing_finished(cleanup=True)
            app.qapp.processEvents()
        runner.grouped_undo = True
        runner.permissions.update(inspect=False, create=False)


def test_geometry_path_replay(real_app, monkeypatch):
    import io
    import json
    import ezdxf
    from shapely import LineString
    from appParsers.DXF import dxf_to_shapes
    from appMCP.Gerber import Client

    app = real_app
    app.app_obj.new_geometry_object('outline')
    app.collection.get_by_name('outline').tools[1]['solid_geometry'] = [LineString([(0, 0), (4, 4)])]

    def preview(job, app_obj):
        job.gcode_parsed = [dict(geom=LineString([(5, 6), (9, 10)]), kind=['C', 'S'])]

    app.app_obj.new_object('cncjob', 'preview', preview, plot=False)
    app.app_obj.new_geometry_object('paths')
    app.collection.set_active('paths')
    app.on_editing_start()
    editor, runner = app.geo_editor, app.automation
    _wait_geometry_load(editor)
    tool = app.automation_tool
    tool._editor_button.click()
    assert editor.ui.geo_edit_widget.isAncestorOf(tool)
    manual = LineString([(10, 10), (11, 12)])
    editor.add_shape(manual)
    runner.mode = 'instant'
    session = runner.begin('paths')
    request = dict(session=session, target='paths', expected_revision=0, units='mm', operations=[
        {'op': 'add_path', 'as': 'line', 'params': {'points': [[0, 0], [3, 4]]}},
        {'op': 'select_shape', 'params': {'id': 'line'}},
        {'op': 'move_shape', 'params': {'id': 'line', 'offset': [2, 1]}}])
    response = json.loads(app.shell.tcl.call('automation_batch', json.dumps(request)))
    assert [r['status'] for r in response['results']] == ['ok'] * 3
    assert editor.selected[0].geo.bounds == (2, 1, 5, 5)
    assert runner.capture.capture_selection()['png']
    assert runner.capture.capture_object('outline')['bounds'] == (0, 0, 4, 4)
    assert runner.capture.capture_object('preview')['bounds'] == (5, 6, 9, 10)

    # Valid horizontal/vertical paths have degenerate automatic bounds: the
    # selection, changes and checkpoint captures must frame them by expanding
    # the zero axis, keep the storage units, and paint visible pixels on the
    # line. Explicit degenerate bounds stay rejected.
    from PyQt6 import QtGui as _QtGui

    def line_points(frame, horizontal):
        image = _QtGui.QImage()
        assert image.loadFromData(frame['png'])
        white = _QtGui.QColor('white')
        points = []
        for v in range(image.height()):
            for u in range(image.width()):
                if image.pixelColor(u, v) == white:
                    continue
                x, y = runner.capture.pixel_to_world(frame, u, v)
                if horizontal and abs(y) <= frame['dy'] and -frame['dx'] <= x <= 4 + frame['dx']:
                    points.append((x, y))
                elif not horizontal and abs(x) <= frame['dx'] and -frame['dy'] <= y <= 4 + frame['dy']:
                    points.append((x, y))
        return points

    selected = editor.selected[0]
    original_geo, original_changes = selected.geo, runner.capture.changes
    outline = app.collection.get_by_name('outline')
    original_outline = outline.tools[1]['solid_geometry']
    try:
        for line, bounds, horizontal in ((LineString([(0, 0), (4, 0)]), (0, 0, 4, 0), True),
                                         (LineString([(0, 0), (0, 4)]), (0, 0, 0, 4), False)):
            selected.geo = line
            runner.capture.changes = bounds
            expected = (0, -2, 4, 2) if horizontal else (-2, 0, 2, 4)
            frames = [runner.capture.capture_selection(resolution=(128, 128)),
                      runner.capture.capture_changes(resolution=(128, 128)),
                      runner.capture.checkpoint(dict(resolution=(128, 128)))]
            try:
                outline.tools[1]['solid_geometry'] = [line]
                frames.append(runner.capture.capture_object('outline', resolution=(128, 128)))
            finally:
                outline.tools[1]['solid_geometry'] = original_outline
            for frame in frames:
                assert frame['status'] == 'ok', frame
                assert frame['bounds'] == expected
                assert frame['units'] == frame['bounds_units'] == runner.storage.units
                assert frame['dx'] == (frame['bounds'][2] - frame['bounds'][0]) / frame['width']
                assert frame['dy'] == (frame['bounds'][3] - frame['bounds'][1]) / frame['height']
                points = line_points(frame, horizontal)
                assert len(points) > 100
                if horizontal:
                    assert max(x for x, _ in points) - min(x for x, _ in points) > 3.9
                else:
                    assert max(y for _, y in points) - min(y for _, y in points) > 3.9
    finally:
        selected.geo = original_geo
        runner.capture.changes = original_changes
        outline.tools[1]['solid_geometry'] = original_outline
    with pytest.raises(ValueError, match='finite, increasing'):
        runner.capture.capture_area((0, 0, 4, 0))
    with pytest.raises(ValueError, match='finite, increasing'):
        runner.capture.capture_layers(['paths'], bounds=(0, 0, 0, 4))
    rejected = runner.capture.checkpoint(dict(bounds=(0, 0, 4, 0)))
    assert rejected['status'] == 'error' and rejected['code'] == 'independent_render_unavailable'
    assert 'finite, increasing' in rejected['message']
    recording = runner.record(session)
    identity = response['results'][0]['created'][0]
    changed = runner.execute(session, dict(request, expected_revision=3, operations=[
        {'op': 'rotate', 'params': {'id': identity, 'angle': 90, 'origin': [2, 1]}},
        {'op': 'mirror', 'params': {'id': identity, 'axis': 'x', 'origin': [0, 0]}},
        {'op': 'delete_shape', 'params': {'id': identity}},
        {'op': 'add_polygon', 'params': {'points': [[0, 0], [1, 0], [0, 1]]}}]))
    assert changed[2]['deleted'] == [identity] and changed[2]['bounds'] == (-2, -4, 2, -1)
    assert list(editor.storage.get_objects())[-1].geo.geom_type == 'LinearRing'
    monkeypatch.setattr(tool, '_confirm_dialog', lambda text: True)
    tool.rollback_button.click()
    assert [s.geo for s in editor.storage.get_objects()] == [manual]
    runner.replay_permissions.update(create=True, modify=True)
    assert runner.replay(recording, 'paths')[-1]['status'] == 'ok'
    tool.accept_button.click()
    assert list(editor.storage.get_objects())[-1].geo.length == 5
    editor.undo()
    assert [s.geo for s in editor.storage.get_objects()] == [manual]
    editor.undo()
    assert not list(editor.storage.get_objects())
    editor.redo()
    editor.redo()
    assert list(editor.storage.get_objects())[-1].geo.bounds == (2, 1, 5, 5)

    def starts():
        return [s.geo.coords[0] for s in editor.storage.get_objects()]

    session = runner.begin('paths')
    first, second = [ops.shape_id(s) for s in editor.storage.get_objects()]
    moves = [dict(op='move_shape', params=dict(id=identity, offset=[1, 0])) for identity in (second, first)]
    runner.execute(session, dict(request, session=session, operations=moves))
    both = runner.record(session)
    runner.commit(session)
    assert starts() == [(11, 10), (3, 1)]
    session = runner.begin('paths')
    runner.execute(session, dict(request, session=session, operations=moves[:1]))
    followup = runner.record(session)
    runner.rollback(session)
    editor.undo()
    assert starts() == [(10, 10), (2, 1)]
    runner.grouped_undo = False
    runner.replay(both, 'paths')
    assert starts() == [(11, 10), (3, 1)]
    runner.commit(runner.session)
    assert starts() == [(11, 10), (3, 1)]
    editor.undo()
    assert starts() == [(10, 10), (3, 1)]
    editor.redo()
    assert starts() == [(11, 10), (3, 1)]
    runner.replay(followup, 'paths')
    assert starts() == [(11, 10), (4, 1)]
    runner.rollback(runner.session)
    editor.undo()
    editor.undo()
    runner.grouped_undo = True
    client = Client(app)
    runner.permissions['modify'] = True
    assert 'geometry_rotate' in client.tools and 'gerber_add_pad' not in client.tools
    obj = editor.fcgeometry
    editor.update_editor_geometry(obj)
    paths = dxf_to_shapes(ezdxf.read(io.StringIO(obj.source_file)))
    assert any(g.equals(LineString([(2, 1), (5, 5)])) for g in paths)
    app.on_editing_final_action()
    app.qapp.processEvents()


def test_excellon_slot_undo(real_app, tmp_path, monkeypatch):
    from tests.helpers_objects import reparse_excellon
    from appMCP.Gerber import Client

    app = real_app
    app.app_obj.new_excellon_object('holes')
    app.collection.set_active('holes')
    app.on_editing_start()
    editor, runner = app.exc_editor, app.automation
    app.automation_tool._editor_button.click()
    assert editor.ui.exc_edit_widget.isAncestorOf(app.automation_tool)
    runner.mode = 'instant'
    client = Client(app)
    runner.permissions.update(inspect=True, create=False, capture=True, modify=True)
    session = client.call('automation_begin', dict(target='holes'))['session']
    assert 'excellon_add_slot' not in client.tools and 'geometry_add_path' not in client.tools
    request = dict(session=session, target='holes', expected_revision=0, units='mm', operations=[
        {'op': 'add_tool', 'params': {'diameter': 1.25}},
        {'op': 'add_drill', 'params': {'diameter': 1.25, 'position': [1, 2]}},
        {'op': 'add_slot', 'params': {'diameter': 1.25, 'start': [3, 4], 'end': [7, 4]}}])
    assert client.call('automation_execute_batch', request)['code'] == 'permission_denied'
    assert 1.25 not in editor.storage_dict
    runner.permissions['create'] = True
    assert 'excellon_add_slot' in client.tools
    scope = dict(session=session, target='holes', units='mm')
    with monkeypatch.context() as granted:
        granted.setitem(runner.permissions, 'settings', True)
        grid = app.grid_status()
        for enabled in (not grid, grid):
            snap = client.call('automation_set_snap', dict(scope, expected_revision=0, mode='grid', enabled=enabled))
            assert snap['enabled'] == enabled and app.grid_status() == enabled
    for index, item in enumerate(request['operations']):
        response = client.call('excellon_' + item['op'], dict(scope, expected_revision=index, params=item['params']))
        assert response['status'] == 'ok'
    assert runner.capture.capture_object('holes')['png']
    records = client.call('excellon_get_shapes', dict(scope, expected_revision=3))['shapes']
    assert [row['diameter'] for row in records] == [1.25, 1.25]
    diagnostics = client.call('excellon_diagnostics', dict(scope, expected_revision=3))
    assert diagnostics['drills'] == diagnostics['slots'] == 1
    assert not diagnostics['issues']['invalid']
    recording = runner.record(session)
    client.call('automation_commit', dict(scope, expected_revision=3))
    client.call('automation_undo', dict(scope, expected_revision=3))
    assert 1.25 not in editor.storage_dict
    runner.replay_permissions['create'] = True
    assert runner.replay(recording, 'holes')[-1]['status'] == 'ok'
    assert len(editor.slot_points_edit[1.25]) == 1
    runner.step_back()
    assert not editor.slot_points_edit.get(1.25)
    runner.rollback(runner.session)
    client.call('automation_redo', dict(scope, expected_revision=4))
    drill, slot = editor.storage_dict[1.25].get_objects()
    assert drill.geo.bounds == (0.375, 1.375, 1.625, 2.625)
    assert slot.exc_slot == ((3, 4), (7, 4))
    assert slot.geo.bounds == pytest.approx((2.375, 3.375, 7.625, 4.625))
    runner.permissions.update(inspect=False, create=False, capture=False, modify=False)
    source = editor.edited_obj
    monkeypatch.setitem(app.options, 'excellon_exp_units', 'METRIC')
    assert editor.update_fcexcellon(source, in_place=True, on_complete=app.on_editing_final_action) == 'pending'
    for _ in range(500):
        if app.call_source == 'app':
            break
        QTest.qWait(10)
    assert app.call_source == 'app'
    again = reparse_excellon(app, source.source_file, tmp_path)
    tool, = again.tools.values()
    assert tool['tooldia'] == pytest.approx(1.25)
    assert tuple(tool['drills'][0].coords[0]) == pytest.approx((1, 2))
    assert [p.coords[0] for p in tool['slots'][0]] == [(3, 4), (7, 4)]
    app.qapp.processEvents()


def test_editor_local_panel_on_real_app(real_app, subtests, monkeypatch):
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

    def panel_in_editor():
        return app.grb_editor.ui.grb_edit_widget.isAncestorOf(tool)

    def stored():
        return sum(len(t['geometry']) for t in app.grb_editor.storage_dict.values())

    def execute_pad(session, x=10):
        app.automation.mode = 'instant'
        return app.automation.execute(session, {'session': session, 'target': 'top',
                                                'expected_revision': app.automation.revision, 'units': 'mm',
                                                'operations': [{'op': 'add_pad', 'params': {
                                                    'shape': 'C', 'position': [x, 15], 'diameter': 1.6}}]})

    with subtests.test('the editor widget carries the Automation text button'):
        assert tool._editor_button is not None
        assert app.grb_editor.ui.grb_edit_widget.isAncestorOf(tool._editor_button)
        assert tool._editor_button.text()
    # Even with a measurement tool owning call_source, the open editor is detected.
    app.call_source = 'measurement'
    tool._editor_button.click()
    app.call_source = 'grb_editor'
    with subtests.test('the panel shows inside the persistent editor widget'):
        assert panel_in_editor()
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
        assert panel_in_editor()
    tool.accept_button.click()
    with subtests.test('accept commits deterministically while the panel stays open'):
        assert app.automation.session is None
        assert stored() == 1
        assert panel_in_editor()
    app.grb_editor.undo()
    assert stored() == 0
    session = app.automation.begin('top')
    execute_pad(session, x=20)
    monkeypatch.setattr(tool, '_confirm_dialog', lambda text: True)
    tool.rollback_button.click()
    with subtests.test('rollback restores the baseline while the panel stays open'):
        assert app.automation.session is None and stored() == 0 and panel_in_editor()
    session = app.automation.begin('top')
    with subtests.test('normal editor exit blocks while a session is pending'):
        assert app.on_editing_finished() == 'fail'
        assert app.call_source == 'grb_editor' and app.automation.session == session
    tool.rollback_button.click()
    assert app.automation.session is None
    session = app.automation.begin('top')
    tool.hide_editor_panel()
    with subtests.test('hiding the panel preserves the pending session'):
        assert not panel_in_editor() and app.automation.session == session
        assert app.grb_editor.ui.grb_edit_widget.isAncestorOf(tool._editor_button)
    tool._editor_button.click()
    with subtests.test('the text button shows the panel again'):
        assert panel_in_editor() and tool.step_button.isEnabled()
    tool.run(toggle=False)
    with subtests.test('launch while embedded keeps the panel in the editor'):
        assert panel_in_editor()
        assert app.ui.notebook.currentWidget() is app.ui.properties_tab
    execute_pad(session, x=25)
    app.grb_editor.deactivate_grb_editor()
    with subtests.test('forced deactivation restores the pending baseline'):
        assert app.automation.session is None
        assert stored() == 0
        assert not panel_in_editor()
    index = app.ui.notebook.indexOf(app.ui.plugin_tab)
    if index >= 0:
        app.ui.notebook.removeTab(index)
    tool.run(toggle=False)
    with subtests.test('normal launch restores the detached plugin tab'):
        assert app.ui.notebook.indexOf(app.ui.plugin_tab) >= 0
        assert app.ui.notebook.currentWidget() is app.ui.plugin_tab
        assert app.ui.plugin_scroll_area.widget() is tool

    def tab_named_automation():
        # The plugin tab is present, current, named for this plugin, and the
        # sidebar pane is open again.
        notebook_index = app.ui.notebook.indexOf(app.ui.plugin_tab)
        return (notebook_index >= 0 and app.ui.notebook.tabText(notebook_index) == 'Automation'
                and app.ui.notebook.currentWidget() is app.ui.plugin_tab
                and app.ui.splitter.sizes()[0] > 0)

    index = app.ui.notebook.indexOf(app.ui.plugin_tab)
    if index >= 0:
        app.ui.notebook.removeTab(index)
    app.ui.splitter.setSizes([0, 1])
    tool.run(toggle=False)
    with subtests.test('detached launch names the tab Automation and opens the sidebar'):
        assert _pump_until(tab_named_automation)

    for other in ('Markers', 'Etch Compensation'):
        index = app.ui.notebook.indexOf(app.ui.plugin_tab)
        app.ui.notebook.setTabText(index, other)
        app.ui.notebook.setCurrentWidget(app.ui.properties_tab)
        app.ui.splitter.setSizes([0, 1])
        tool.run(toggle=False)
        with subtests.test('reuse after %s renames the tab and opens the sidebar' % other):
            assert _pump_until(tab_named_automation)

    _check_exit_of_removed_object(app, subtests, monkeypatch)
    _check_finish_with_other_object_active(app, subtests, monkeypatch)


def _check_exit_of_removed_object(app, subtests, monkeypatch):
    """An editor whose object was removed from the project can always be left, and nothing is saved."""
    import appMain

    messages = []
    app.inform.connect(messages.append)
    dialog = {'during': lambda: None}
    # nobody answers the save dialog: it closes without a clicked button
    monkeypatch.setattr(appMain.FCMessageBox, 'exec', lambda self: dialog['during']())

    def pump():
        for _ in range(30):
            app.qapp.processEvents()
            QTest.qWait(1)

    def wait_loaded():
        if app.call_source == 'geo_editor':
            _wait_geometry_load(app.geo_editor)
        elif app.call_source == 'grb_editor':
            assert _pump_until(lambda: app.grb_editor.history.pending is None)
        pump()

    def create(kind, name):
        if kind == 'cncjob':
            def init(obj, app_obj):
                obj.source_file = 'G21\nG0 X1 Y1\n'

            app.app_obj.new_object('cncjob', name, init, plot=False)
        else:
            getattr(app.app_obj, 'new_%s_object' % kind)(name)
        pump()
        return app.collection.get_by_name(name)

    def open_editor(name):
        app.collection.set_all_inactive()
        app.collection.set_active(name)
        app.on_editing_start()
        assert app.call_source != 'app'
        wait_loaded()

    def names():
        return app.collection.get_names()

    # how the object is removed, what else is in the project, how the user leaves the editor
    cases = {
        'another object selected, save dialog': ('delete_by_name', 'other', {}),
        'empty project, cancel button': ('delete_all', None, {'force_cancel': True}),
        'same name created again, explicit save': ('delete_by_name', 'same', 'save'),
        'another object selected, explicit discard': ('delete_by_name', 'other', 'discard'),
        'removed while the save dialog is open': ('dialog', 'other', {}),
        'forced close': ('delete_all', None, {'cleanup': True}),
    }
    try:
        for kind in ('gerber', 'geometry', 'excellon', 'cncjob'):
            for case, (removal, extra, finish) in cases.items():
                if kind == 'cncjob' and isinstance(finish, str):
                    continue
                with subtests.test('leave the editor of a removed object', kind=kind, case=case):
                    if isinstance(finish, str):
                        finish = {'gerber_action' if kind == 'gerber' else 'editor_action': finish}
                    app.collection.delete_all()
                    pump()
                    other = create(kind, 'other') if extra == 'other' else None
                    create(kind, 'edited')
                    open_editor('edited')

                    def remove():
                        if removal == 'delete_all':
                            app.collection.delete_all()
                        else:
                            app.collection.delete_by_name('edited')

                    if removal == 'dialog':
                        dialog['during'] = remove
                    else:
                        remove()
                    if extra == 'same':
                        other = create(kind, 'edited')
                    if other is not None:
                        app.collection.set_all_inactive()
                        app.collection.set_active(other.obj_options['name'])
                        before = other.source_file, other.solid_geometry, getattr(other, 'tools', None)
                    left = [n for n in names() if removal != 'dialog' or n != 'edited']
                    messages.clear()
                    assert app.on_editing_finished(**finish) != 'fail'
                    pump()
                    dialog['during'] = lambda: None
                    assert app.call_source == 'app'
                    assert app.ui.project_frame.isEnabled() and app.ui.menu_plugins.isEnabled()
                    assert not app.ui.menueditok.isEnabled()
                    assert names() == left
                    assert len([m for m in messages if 'no longer exists' in m]) == 1, messages
                    assert not [m for m in messages if 'success' in m and 'saved' in m]
                    if other is not None:
                        assert (other.source_file, other.solid_geometry, getattr(other, 'tools', None)) == before
                    create(kind, 'next')
                    open_editor('next')
                    app.on_editing_finished(cleanup=True)
                    pump()
                    assert app.call_source == 'app'

            if kind == 'cncjob':
                continue
            with subtests.test('object removed while the save is still running', kind=kind):
                app.collection.delete_all()
                pump()
                create(kind, 'edited')
                open_editor('edited')
                messages.clear()
                key = 'gerber_action' if kind == 'gerber' else 'editor_action'
                result = app.on_editing_finished(**{key: 'save'})
                app.collection.delete_all()
                pump()
                if app.call_source != 'app':
                    app.on_editing_finished(cleanup=True)
                    pump()
                assert app.call_source == 'app', (result, messages)
                assert names() == []
                create(kind, 'next')
                open_editor('next')
                app.on_editing_finished(cleanup=True)
                pump()
                assert app.call_source == 'app'

        with subtests.test('a pending automation session ends with the editor'):
            app.collection.delete_all()
            pump()
            create('gerber', 'edited')
            open_editor('edited')
            app.automation.begin('edited')
            app.collection.delete_all()
            assert app.on_editing_finished() != 'fail'
            pump()
            assert app.call_source == 'app' and app.automation.session is None
    finally:
        dialog['during'] = lambda: None
        app.inform.disconnect(messages.append)
        app.collection.delete_all()
        pump()


def _check_finish_with_other_object_active(app, subtests, monkeypatch):
    """An editor saves into the object that it opened, whatever object is active when the user finishes."""
    import appMain
    from shapely import LineString, Point

    from appHandlers import appHistory

    monkeypatch.setattr(appHistory, 'RECORD_IN_HEADLESS', True)
    clicked = {}

    def answer(box):
        clicked['button'] = next((b for b in box.buttons() if b.text().replace('&', '') in clicked['texts']), None)

    monkeypatch.setattr(appMain.FCMessageBox, 'exec', answer)
    monkeypatch.setattr(appMain.FCMessageBox, 'clickedButton', lambda self: clicked['button'])

    def pump():
        for _ in range(30):
            app.qapp.processEvents()
            QTest.qWait(2)

    def create(kind, name, x):
        def init(obj, app_obj):
            point = Point(x, 0)
            if kind == 'gerber':
                obj.tools = {10: {'type': 'C', 'size': 2.0,
                                  'geometry': [{'solid': point.buffer(1), 'follow': point}]}}
                obj.solid_geometry = [point.buffer(1)]
            elif kind == 'geometry':
                obj.tools[1]['solid_geometry'] = [LineString([(x, 0), (x + 1, 1)])]
            elif kind == 'excellon':
                obj.tools = {1: {'tooldia': 1.0, 'drills': [point], 'slots': [], 'data': {},
                                 'solid_geometry': [point.buffer(0.5)]}}
                obj.solid_geometry = [point.buffer(0.5)]
            obj.source_file = 'G21\nG0 X%d Y1\n' % x

        app.app_obj.new_object(kind, name, init, plot=False)
        pump()
        return app.collection.get_by_name(name)

    def state(obj):
        return obj.source_file, str(obj.solid_geometry), str(getattr(obj, 'tools', None)), dict(obj.obj_options)

    def select(*names):
        app.collection.set_all_inactive()
        for name in names:
            app.collection.set_active(name)

    other_kind = {'gerber': 'excellon', 'geometry': 'gerber', 'excellon': 'geometry', 'cncjob': 'gerber'}
    # how another object gets active, the button of the save dialog
    cases = [('same kind', 'Save'), ('other kind', 'Save'), ('nothing active', 'Save'), ('two selected', 'Save'),
             ('new object', 'Save'), ('other kind', 'No'), ('nothing active', 'No'), ('same kind', 'cleanup'),
             ('same kind', 'Cancel'), ('same kind', 'Save as New')]
    try:
        for kind in ('gerber', 'geometry', 'excellon', 'cncjob'):
            for how, button in cases:
                if kind == 'cncjob' and button in ('Cancel', 'Save as New'):
                    continue
                with subtests.test('finish with another object active', kind=kind, how=how, button=button):
                    app.collection.delete_all()
                    pump()
                    edited = create(kind, 'edited', 1)
                    other = create(other_kind[kind] if how == 'other kind' else kind, 'other', 50)
                    select('edited')
                    app.on_editing_start()
                    assert app.call_source != 'app'
                    if app.call_source == 'geo_editor':
                        _wait_geometry_load(app.geo_editor)
                    elif app.call_source == 'grb_editor':
                        # the first load also starts the worker pool
                        for _ in range(2000):
                            if app.grb_editor.history.pending is None:
                                break
                            QTest.qWait(10)
                        assert app.grb_editor.history.pending is None
                    pump()
                    if kind == 'cncjob':
                        app.gcode_editor.ui.gcode_editor_tab.code_editor.setPlainText('G21\nG0 X7\n')

                    if how == 'nothing active':
                        select()
                    elif how == 'two selected':
                        app.collection.set_active('other')
                    elif how == 'new object':
                        other = create(kind, 'created', 90)
                    else:
                        select('other')
                    pump()
                    source = edited.source_file
                    before = state(other)
                    names = app.collection.get_names()

                    clicked['texts'] = ('Save', 'Yes') if button == 'Save' else (button,)
                    finish = {'cleanup': True} if button == 'cleanup' else {}
                    assert app.on_editing_finished(**finish) != 'fail'
                    if button == 'Cancel':
                        assert app.call_source != 'app'
                        clicked['texts'] = ('No',)
                        assert app.on_editing_finished() != 'fail'
                    assert _pump_until(lambda: app.call_source == 'app')
                    pump()

                    assert state(other) == before
                    if button == 'Save':
                        assert edited.source_file != source
                        assert app.collection.get_selected() == [edited]
                        app.history.undo()
                        pump()
                        assert edited.source_file == source
                        assert state(other) == before
                    else:
                        assert edited.source_file == source
                        if button == 'Save as New':
                            added = [n for n in app.collection.get_names() if n not in names]
                            assert len(added) == 1 and added[0].startswith('edited'), added
                        else:
                            assert app.collection.get_selected() == [edited]
                if app.call_source != 'app':
                    select('edited')
                    app.on_editing_finished(cleanup=True)
                    _pump_until(lambda: app.call_source == 'app')
    finally:
        app.collection.delete_all()
        pump()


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
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    runner.permissions['save_file'] = True
    editor.app.call_source = 'app'
    obj_top = SimpleNamespace(obj_options={'name': 'top'}, kind='gerber')
    obj_second = SimpleNamespace(obj_options={'name': 'second'}, kind='gerber')
    objects = {'top': obj_top, 'second': obj_second}
    fetched = []

    def fetch(name):
        fetched.append(name)
        return objects[name]

    editor.app.collection = SimpleNamespace(get_by_name=fetch, get_names=lambda: list(objects))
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
    fetched.clear()
    assert tool.save_file(str(tmp_path / 'b.gbr'), confirm=lambda text: True,
                          write=lambda p: writes.append(p)) is True
    with subtests.test('only the combo object is fetched, never runner.target'):
        assert fetched and set(fetched) == {'second'}
    tool.ui.object_combo.clear()
    confirm_calls = []
    written_before = len(writes)
    with subtests.test('missing selection is reported and saves nothing'):
        assert tool.save_file(str(tmp_path / 'c.gbr'),
                              confirm=lambda text: confirm_calls.append(text) or True,
                              write=lambda p: writes.append(p)) is False
        assert not confirm_calls and len(writes) == written_before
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
    # Reverse direction: MM storage, IN request — including capture bounds that
    # overflow to infinity when converted, which must be rejected before mutation.
    editor, runner = panel_editor()
    runner.mode = 'instant'
    session = runner.begin('top')
    overflow = runner.execute(session, {
        'session': session, 'target': 'top', 'expected_revision': 0, 'units': 'in',
        'capture': {'batch_end': True, 'bounds': [0, 0, 1e308, 1e308]},
        'operations': [{'op': 'add_pad', 'params': {'shape': 'C', 'position': [1, 1], 'diameter': 0.1}}]})
    with subtests.test('overflowing converted capture bounds are rejected before mutation'):
        assert overflow[0]['status'] == 'error' and overflow[0]['code'] == 'invalid_request'
        assert runner.revision == 0 and not editor.storage_dict
    placed = runner.execute(session, {
        'session': session, 'target': 'top', 'expected_revision': 0, 'units': 'in',
        'operations': [{'op': 'add_pad', 'params': {'shape': 'C', 'position': [1, 1], 'diameter': 0.1}}]})
    with subtests.test('reverse conversion keeps operation bounds native MM'):
        assert placed[0]['bounds_units'] == 'MM'
        assert placed[0]['bounds'] == pytest.approx([25.4 - 1.27, 25.4 - 1.27, 25.4 + 1.27, 25.4 + 1.27])
    runner.external = True
    denied = runner.query(session, {'session': session, 'target': 'top', 'expected_revision': 1,
                                     'units': 'bogus', 'op': 'get_shapes', 'params': {}})
    with subtests.test('a denied query does not echo unvalidated units'):
        assert denied['code'] == 'permission_denied'
        assert denied.get('bounds_units') is None and denied.get('units') is None
    runner.external = False
    runner.rollback(session)


@pytest.fixture
def disposable_app():
    from PyQt6 import QtWidgets

    import appHandlers.appHistory as appHistory
    from appMain import App

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    # The history records nothing in headless mode unless this is set (test_app_history pattern).
    appHistory.RECORD_IN_HEADLESS = True
    app = App(qapp=qapp, headless=True)
    app.options['gerber_exp_units'] = 'MM'
    try:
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
    finally:
        appHistory.RECORD_IN_HEADLESS = False


def test_delete_and_save_on_disposable_project(disposable_app, subtests, tmp_path):
    from appObjects.GerberObject import GerberObject
    from appObjects.GeometryObject import GeometryObject
    from tests.helpers_objects import assert_poly_equiv

    app = disposable_app
    tool = app.automation_tool
    runner = app.automation
    runner.permissions['delete_object'] = True
    runner.permissions['save_file'] = True
    assert app.call_source == 'app'
    source = tmp_path / 'in.gbr'
    source.write_text('%FSLAX24Y24*%\n%MOMM*%\n%ADD10C,1.0*%\nD10*\n'
                      'X10000Y10000D03*\nX20000Y10000D02*\nX30000Y10000D01*\nM02*\n')
    copper = GerberObject('copper', app)
    assert copper.parse_file(str(source)) is None
    victim = GerberObject('victim', app)
    geometry = GeometryObject('geo', app)
    for obj in (copper, victim, geometry):
        app.collection.append(obj)
    tool.ui.object_combo.addItems(['copper', 'victim', 'geo'])

    def names():
        return sorted(obj.obj_options['name'] for obj in app.collection.get_list())

    def depth():
        return len(app.history.undo_stack)

    tool.ui.object_combo.setCurrentText('copper')
    out = tmp_path / 'copper_out.gbr'
    messages = []
    with subtests.test('save writes a real Gerber file that reimports to the same copper'):
        assert tool.save_file(str(out), confirm=lambda text: messages.append(text) or True) is True
        assert out.exists() and 'copper' in messages[0]
        back = GerberObject('copper_back', app)
        assert back.parse_file(str(out)) is None
        assert_poly_equiv(back.solid_geometry, copper.solid_geometry)
    with subtests.test('save rejects a non-Gerber selection and writes nothing'):
        tool.ui.object_combo.setCurrentText('geo')
        rejected = tmp_path / 'geo.gbr'
        asked = []
        assert tool.save_file(str(rejected), confirm=lambda text: asked.append(text) or True) is False
        assert not rejected.exists() and not asked
        assert 'Gerber' in tool.ui.error_label.text()
    with subtests.test('a failed disk export is visibly reported'):
        tool.ui.object_combo.setCurrentText('copper')
        assert tool.save_file(str(tmp_path / 'missing_dir' / 'x.gbr'),
                              confirm=lambda text: True) is False
        assert 'Export failed' in tool.ui.error_label.text()
    before = depth()
    app._script_event_pump = True
    with subtests.test('script-pump refusal records no history and deletes nothing'):
        assert tool.delete_object('victim', confirm=lambda text: True) is False
        assert names() == ['copper', 'geo', 'victim'] and depth() == before
        assert tool.ui.error_label.text()
    app._script_event_pump = False
    with subtests.test('deletion removes only the confirmed object and undo restores it'):
        assert tool.delete_object('victim', confirm=lambda text: True) is True
        assert names() == ['copper', 'geo'] and depth() == before + 1
        assert app.history.undo()
        assert names() == ['copper', 'geo', 'victim']


def test_direct_capture_notifies_panel(subtests):
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    tool.run(toggle=False)
    tool.outline_cb.setChecked(True)
    runner.mode = 'instant'
    session = runner.begin('top')
    runner.execute(session, example(session))
    frame = runner.capture.capture_area((0, 0, 30, 20))
    with subtests.test('a direct capture reaches the panel without manual show_capture'):
        assert frame['status'] == 'ok'
        assert tool.ui.capture_label.pixmap() is not None
        assert runner.outline_bounds == tuple(float(v) for v in frame['bounds'])
    batch = dict(session=session, target='top', expected_revision=3, units='mm',
                 operations=[{'op': 'add_pad', 'params': {
                     'shape': 'C', 'position': [35, 15], 'diameter': 1.6}}])
    tool.on_panel_replaced()
    assert runner.execute(session, batch)[0]['status'] == 'ok'
    inspected = runner.query(session, {'session': session, 'target': 'top', 'expected_revision': 4,
                                       'units': 'mm', 'op': 'find_in_area',
                                       'params': {'bounds': [40, 40, 45, 45]}})
    assert inspected['status'] == 'ok'
    assert runner.outline_bounds == (40.0, 40.0, 45.0, 45.0)
    tool.run(toggle=False)
    with subtests.test('reopen restores the preview without reverting the inspected outline'):
        assert tool.ui.capture_label.pixmap() is not None
        assert runner.outline_bounds == (40.0, 40.0, 45.0, 45.0)
    tool.on_panel_replaced()
    assert runner.execute(session, dict(batch, expected_revision=4))[0]['status'] == 'ok'
    runner.rollback(session)
    assert runner.outline_bounds is None
    tool.run(toggle=False)
    with subtests.test('reopen after rollback does not resurrect the cleared outline'):
        assert runner.outline_bounds is None
    with subtests.test('a historical preview cannot be outlined after rollback'):
        tool.outline_cb.setChecked(False)
        tool.outline_cb.setChecked(True)
        assert runner.outline_bounds is None


def test_completed_log_is_lightweight_and_session_bounded(subtests):
    editor, runner = panel_editor()
    runner.mode = 'instant'
    session = runner.begin('top')
    results = runner.execute(session, {'session': session, 'target': 'top', 'expected_revision': 0,
                                       'units': 'mm', 'capture': {'batch_end': True},
                                       'operations': [{'op': 'add_pad', 'params': {
                                           'shape': 'C', 'position': [10, 15], 'diameter': 1.6}}]})
    with subtests.test('returned results keep the PNG while the log stays lightweight'):
        assert results[0]['capture']['png']
        assert runner.completed_log[-1]['capture']['bounds'] is not None
        assert 'png' not in runner.completed_log[-1]['capture']
        assert runner.latest_capture['png']
    runner.rollback(session)
    session = runner.begin('top')
    with subtests.test('a new session starts with an empty log and no retained preview'):
        assert runner.completed_log == [] and runner.latest_capture is None
    runner.rollback(session)


class _FakeMCP(QtCore.QObject):
    identity = QtCore.pyqtSignal(str)
    error = QtCore.pyqtSignal(str)
    stopped = QtCore.pyqtSignal()

    def __init__(self):
        super().__init__()
        self.listening = False
        self.listener = SimpleNamespace(isListening=lambda: self.listening)
        self.token = ''
        self.streamable_url = ''
        self.client = SimpleNamespace(session=None)
        self.disconnects = 0
        self.started_port = None
        self.session_file = 'session.json'
        self._connected = False

    @property
    def connected(self):
        return self._connected

    @connected.setter
    def connected(self, value):
        self._connected = bool(value)

    def start(self, port=0):
        self.started_port = port
        self.listening = True
        self.token = 'secret-token'
        self.streamable_url = 'http://127.0.0.1:%s/mcp' % port

    def stop(self):
        self.listening = False
        self.token = ''
        self.stopped.emit()

    def disconnect_client(self, reason='user'):
        self.disconnects += 1
        self.reason = reason
        self._connected = False


class _FakeClipboard:
    def __init__(self):
        self.text_value = 'sentinel'

    def setText(self, text):
        self.text_value = text

    def text(self):
        return self.text_value

    def clear(self):
        self.text_value = ''


def test_automation_status_tooltip_port_and_disconnect(subtests, tmp_path, monkeypatch):
    import json

    from PyQt6 import QtGui, QtWidgets

    import importlib

    tool_module = importlib.import_module('appPlugins.ToolAutomation.Tool')
    ToolAutomation = tool_module.ToolAutomation
    from appMCP.Gerber import Client

    def rendered(widget):
        document = QtGui.QTextDocument()
        document.setHtml(widget.toolTip())
        return document.toPlainText()

    data_dir = tmp_path / 'data'
    (data_dir / 'mcp').mkdir(parents=True)
    descriptor = data_dir / 'mcp' / 'connection.json'
    descriptor.write_text(json.dumps({'port': 9877, 'endpoint': 'http://evil.example:1111/mcp'}),
                          encoding='utf-8')
    monkeypatch.setenv('FLATCAM_DATA_PATH', str(data_dir))
    clipboard = _FakeClipboard()
    monkeypatch.setattr(QtWidgets.QApplication, 'clipboard', staticmethod(lambda: clipboard))
    monkeypatch.setattr(QtWidgets.QInputDialog, 'getInt', staticmethod(lambda *args: (9876, True)))

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    fake = _FakeMCP()
    tool.mcp = fake
    session = runner.begin('top')
    tool.run(toggle=False)
    tool._client_changed('<script>evil</script>')

    with subtests.test('the rendered tooltip shows values literally, breaks lines and ignores the descriptor host'):
        plain = rendered(tool.ui.info_button)
        assert 'Target: top' in plain and '<script>evil</script>' in plain
        assert 'http://127.0.0.1:9877/mcp' in plain and 'evil.example' not in plain
        assert '<br>' in tool.ui.info_button.toolTip()
        assert 'Click to change the MCP port' in plain
        assert 'Click to change' not in rendered(tool.ui.title_label)
        assert 'Click to change' in tool.ui.info_button.accessibleDescription()

    import builtins

    original_gettext = builtins._
    monkeypatch.setattr(builtins, '_', lambda text: '<b>%s</b>' % text)
    tool.refresh()
    with subtests.test('translated markup is escaped too'):
        assert '<b>Target</b>: top' in rendered(tool.ui.info_button)
    monkeypatch.setattr(builtins, '_', original_gettext)
    tool.refresh()

    tool.ui.info_button.click()
    tool.ui.mcp_button.click()
    with subtests.test('starting uses the chosen port; while running the hint and description change'):
        assert fake.started_port == 9876 and json.loads(descriptor.read_text(encoding='utf-8'))['port'] == 9876
        assert 'secret-token' not in descriptor.read_text(encoding='utf-8')
        assert 'Click to change' not in rendered(tool.ui.info_button)
        assert 'Stop MCP' in tool.ui.info_button.accessibleDescription()
        assert fake.streamable_url in rendered(tool.ui.info_button)

    fake.connected = True
    tool.ui.inspect_cb.setChecked(True)
    tool.ui.inspect_cb.setChecked(False)
    with subtests.test('revoking a permission disconnects the client'):
        assert fake.disconnects == 1 and not fake.connected

    fake.connected = False
    tool._client_changed('')
    with subtests.test('Disconnect is active only with a client'):
        assert not tool.ui.disconnect_button.isEnabled()

    fake.connected = True
    tool._client_changed('Some <b>client</b>')
    with subtests.test('the panel shows the client and Disconnect refuses it'):
        assert 'Some <b>client</b>' in tool.ui.client_label.text()
        assert 'until the next Start MCP' in tool.ui.disconnect_button.toolTip()
        tool.ui.disconnect_button.click()
        assert fake.disconnects == 2 and fake.reason == 'user' and not tool.ui.disconnect_button.isEnabled()

    client = fake.client = Client(editor.app)
    client.session, client.opened = session, False
    client.batch = ([], 1)
    fake.connected = True
    tool._stop()
    with subtests.test('Stop ends only the edit of the client: rolled back, connected, and the AI is told once'):
        assert fake.disconnects == 2 and fake.connected and not runner.session
        with pytest.raises(ValueError, match='The user stopped this edit. Ask the user before you continue.'):
            client.progress()
        assert client.call('flatcam_help', {})

    session = runner.begin('top')
    client.session = session
    tool._stop()
    with subtests.test('without a pending call the next call gets the message'):
        with pytest.raises(ValueError, match='The user stopped this edit'):
            client.call('flatcam_help', {})
        assert client.call('flatcam_help', {})

    with subtests.test('a saved compact profile stays; every other user gets Menu'):
        assert tool.ui.mcp_profile_combo.currentData() == 'menu'
        for saved, shown in (({'profile': 'compact'}, 'compact'), ({'profile': 'full'}, 'menu'),
                             ({'profile': 'full', 'profile_choice': True}, 'full')):
            descriptor.write_text(json.dumps(dict(saved, port=9877)), encoding='utf-8')
            assert ToolAutomation(editor.app).ui.mcp_profile_combo.currentData() == shown


def _streamable_wait(predicate, rounds=300):
    for _ in range(rounds):
        if predicate():
            return True
        QTest.qWait(10)
    return predicate()


def _streamable_request(server, method='POST', path='/mcp', body=None, raw=None, token=None,
                        session=None, extra=(), host=None):
    import json

    from PyQt6.QtNetwork import QTcpSocket

    socket = QTcpSocket()
    socket.connectToHost('127.0.0.1', server.port)
    assert _streamable_wait(lambda: socket.state() == QTcpSocket.SocketState.ConnectedState)
    payload = raw if raw is not None else (json.dumps(body).encode() if body is not None else b'')
    lines = ['%s %s HTTP/1.1' % (method, path),
             'Host: %s' % (host or '127.0.0.1:%d' % server.port),
             'Authorization: Bearer %s' % (server.token if token is None else token),
             'Accept: application/json, text/event-stream',
             'Content-Length: %d' % len(payload)]
    if session is not None:
        lines.append('Mcp-Session-Id: %s' % session)
    lines.extend('%s: %s' % header for header in extra)
    socket.write(('\r\n'.join(lines) + '\r\n\r\n').encode() + payload)
    data = b''
    for _ in range(3000):  # each request gets an answer; under the parallel load of the gate 3 s was too short
        data += bytes(socket.readAll())
        if socket.state() != QTcpSocket.SocketState.ConnectedState:
            break
        head, separator, rest = data.partition(b'\r\n\r\n')
        if separator:
            lengths = [line.split(b':', 1)[1].strip() for line in head.split(b'\r\n')
                       if line.lower().startswith(b'content-length:')]
            if lengths and len(rest) >= int(lengths[0]):
                break
        QTest.qWait(10)
    data += bytes(socket.readAll())
    socket.close()
    socket.deleteLater()
    head, _, rest = data.partition(b'\r\n\r\n')
    headers = {}
    for line in head.split(b'\r\n')[1:]:
        if b':' in line:
            key, value = line.split(b':', 1)
            headers[key.strip().lower().decode()] = value.strip().decode()
    return int(head.split()[1]), headers, rest


def _streamable_open_get(server, session=None, path='/mcp'):
    from PyQt6.QtNetwork import QTcpSocket

    socket = QTcpSocket()
    socket.connectToHost('127.0.0.1', server.port)
    assert _streamable_wait(lambda: socket.state() == QTcpSocket.SocketState.ConnectedState)
    lines = ['GET %s HTTP/1.1' % path, 'Host: 127.0.0.1:%d' % server.port,
             'Authorization: Bearer %s' % server.token, 'Accept: text/event-stream',
             'Content-Length: 0']
    if session is not None:
        lines.append('Mcp-Session-Id: %s' % session)
    socket.write(('\r\n'.join(lines) + '\r\n\r\n').encode())
    assert _streamable_wait(socket.bytesAvailable)
    return socket, bytes(socket.readAll())


def test_streamable_http_raw_protocol(subtests, monkeypatch, tmp_path):
    import json

    from PyQt6.QtNetwork import QHostAddress, QTcpServer, QTcpSocket

    from appMCP.Bridge import DISCONNECTED
    from appMCP.Server import Server

    editor, runner = panel_editor()
    editor.gerber_obj.kind = 'gerber'
    editor.app.collection = SimpleNamespace(get_list=lambda: [editor.gerber_obj],
                                            get_active=lambda: editor.gerber_obj)
    editor.app.call_source = 'app'
    runner.permissions['inspect'] = False

    blocker = QTcpServer()
    assert blocker.listen(QHostAddress.SpecialAddress.LocalHost, 0)
    busy_port = blocker.serverPort()
    editor.app.projects = None
    other = Server(editor.app)
    with subtests.test('a busy chosen port fails to bind instead of falling back'):
        with pytest.raises(RuntimeError):
            other.start(port=busy_port)
        assert not other.listener.isListening()
        with pytest.raises(ValueError):
            other.start(port=70000)
    blocker.close()
    with subtests.test('the chosen localhost port is used when it is free'):
        other.start(port=busy_port)
        assert other.port == busy_port
        assert other.url == 'http://127.0.0.1:%d/sse' % busy_port
        assert other.streamable_url == 'http://127.0.0.1:%d/mcp' % busy_port
        other.stop()

    call_log = tmp_path / 'calls.jsonl'
    monkeypatch.setenv('FLATCAM_MCP_LOG', str(call_log))
    server = Server(editor.app)
    server.start()
    stream_socket = None
    try:
        with subtests.test('ephemeral start keeps the legacy URL and adds the streamable URL'):
            assert not server.connected
            assert server.port > 0
            assert server.url == 'http://127.0.0.1:%d/sse' % server.port
            assert server.streamable_url == 'http://127.0.0.1:%d/mcp' % server.port

        def rpc(method, params=None, session=None, request_id=1, **kwargs):
            body = dict(jsonrpc='2.0', method=method, params=params or {})
            if request_id is not None:
                body['id'] = request_id
            return _streamable_request(server, body=body, session=session, **kwargs)

        with subtests.test('every streamable request needs the bearer token, loopback Host and no Origin'):
            initialize = dict(protocolVersion='2025-11-25', capabilities={}, clientInfo=dict(name='raw', version='1'))
            status, headers, _ = rpc('initialize', initialize, token='wrong')
            assert status == 401 and headers.get('www-authenticate') == 'Bearer'
            assert rpc('initialize', initialize, host='evil.example:%d' % server.port)[0] == 400
            assert rpc('initialize', initialize, extra=(('Origin', 'http://127.0.0.1'),))[0] == 403

        with subtests.test('an invalid initialize is rejected without leaking the sole session'):
            status, headers, body = rpc('initialize', dict(protocolVersion='2025-11-25', capabilities={},
                                                           clientInfo=dict(name='', version='1')))
            assert status == 200 and 'mcp-session-id' not in headers and not server.connected
            assert json.loads(body)['error']['code'] == -32602

        status, headers, body = rpc('initialize', dict(protocolVersion='2025-11-25', capabilities={},
                                                       clientInfo=dict(name='raw', version='1')))
        session = headers.get('mcp-session-id', '')
        with subtests.test('initialize returns one JSON response carrying the session id'):
            assert server.connected
            assert status == 200 and headers.get('content-type') == 'application/json'
            assert session
            result = json.loads(body)['result']
            assert result['protocolVersion'] == '2025-11-25'
            assert result['capabilities']['tools']['listChanged'] is True
            assert result['serverInfo'] == dict(name='FlatCAM', version='1')

        with subtests.test('a second client is refused while the streamable session owns the server'):
            again = dict(protocolVersion='2025-11-25', capabilities={}, clientInfo=dict(name='raw2', version='1'))
            assert rpc('initialize', again)[0] == 409
            assert _streamable_request(server, method='GET', path='/sse')[0] == 409

        with subtests.test('notifications are accepted with 202 and no body'):
            status, _, body = rpc('notifications/initialized', session=session, request_id=None)
            assert status == 202 and body == b''

        with subtests.test('session ids and the protocol version header are validated'):
            assert rpc('tools/list', session=None)[0] == 400
            assert rpc('tools/list', session='0' * 48)[0] == 404
            assert rpc('tools/list', session=session,
                       extra=(('MCP-Protocol-Version', '1999-01-01'),))[0] == 400
            assert rpc('tools/list', session=session,
                       extra=(('MCP-Protocol-Version', '2024-11-05'),))[0] == 400
            assert _streamable_request(server, method='GET', path='/mcp')[0] == 400
            assert _streamable_request(server, method='GET', path='/mcp', session='0' * 48)[0] == 404
            assert _streamable_request(server, method='DELETE', path='/mcp', session='0' * 48)[0] == 404

        with subtests.test('malformed and duplicate-header bodies are rejected'):
            assert _streamable_request(server, raw=b'{nope', session=session)[0] == 400
            assert _streamable_request(server, body=dict(jsonrpc='2.0', id=9, method='ping'),
                                       session=session, extra=(('X-Dup', 'a'), ('X-Dup', 'b')))[0] == 400

        status, _, body = rpc('tools/list', dict(cursor=None), session=session,
                              extra=(('MCP-Protocol-Version', '2025-11-25'),))
        with subtests.test('tools/list answers over the POST response'):
            assert status == 200
            names = {tool['name'] for tool in json.loads(body)['result']['tools']}
            assert 'flatcam_list_objects' not in names and 'flatcam_create_object' not in names

        with subtests.test('permissions are rechecked on every tool call'):
            call = dict(name='flatcam_list_objects', arguments={})
            denied = json.loads(rpc('tools/call', call, session=session)[2])['result']
            assert denied['isError'] and denied['structuredContent']['code'] == 'permission_denied'
            runner.permissions['inspect'] = True
            granted = json.loads(rpc('tools/call', call, session=session)[2])['result']
            assert not granted['isError']
            assert granted['structuredContent']['objects'] == [dict(name='top', kind='gerber')]
            runner.mcp_profile = 'compact'
            try:
                for name, arguments, field in (
                        ('automation_search', dict(query='object'), 'tools'),
                        ('automation_describe', dict(name='flatcam_object_bounds'), 'inputSchema')):
                    call_info = dict(name=name, arguments=arguments)
                    result = json.loads(rpc('tools/call', call_info, session=session)[2])['result']
                    assert not result['isError'] and field in result['structuredContent']
                steps = [dict(name='app_get_capabilities'), dict(name='flatcam_list_objects')]
                request = dict(name='automation_execute', arguments=dict(
                    name='workflow_execute', arguments=dict(steps=steps)))
                reply = json.loads(rpc('tools/call', request, session=session)[2])['result']
                assert not reply['isError'] and reply['structuredContent']['completed'] == 2
            finally:
                runner.mcp_profile = 'full'
            runner.permissions['inspect'] = False
            revoked = json.loads(rpc('tools/call', call, session=session)[2])['result']
            assert revoked['isError'] and revoked['structuredContent']['code'] == 'permission_denied'
            runner.permissions['inspect'] = True

        with subtests.test('the call log has one line for each call, without arguments or token'):
            text = call_log.read_text(encoding='utf-8')
            rows = [json.loads(line) for line in text.splitlines()]
            assert [row['tool'] for row in rows] == [
                'flatcam_list_objects', 'flatcam_list_objects', 'automation_search', 'automation_describe',
                'automation_execute', 'flatcam_list_objects']
            assert (rows[0]['ok'], rows[0]['code']) == (False, 'permission_denied')
            assert rows[1]['ok'] and rows[1]['out_chars'] > 0 and rows[1]['images'] == 0
            assert 'object_bounds' not in text and server.token not in text
            assert rows[0]['action'] is None and all(row['in_chars'] >= 2 for row in rows)
            call_log.unlink()
            call_log.mkdir()  # the log cannot be written now; the call still answers
            assert not json.loads(rpc('tools/call', call, session=session)[2])['result']['isError']
            call_log.rmdir()

        # Change editors while there is no notification stream. The next GET
        # must still announce the difference from the last tools/list.
        rpc('tools/list', session=session)
        editor.app.call_source = 'geo_editor'
        QTest.qWait(450)
        stream_socket, greeting = _streamable_open_get(server, session)
        with subtests.test('GET opens one SSE stream for server notifications'):
            assert b'200' in greeting and b'text/event-stream' in greeting
            assert _streamable_request(server, method='GET', path='/mcp', session=session)[0] == 409

        with subtests.test('pending and live tool changes reach the GET stream exactly once'):
            if b'notifications/tools/list_changed' not in greeting:
                assert _streamable_wait(stream_socket.bytesAvailable, rounds=1000)
            assert (greeting + bytes(stream_socket.readAll())).count(b'notifications/tools/list_changed') == 1
            QTest.qWait(450)
            assert not stream_socket.bytesAvailable()
            editor.app.call_source = 'app'
            assert _streamable_wait(stream_socket.bytesAvailable, rounds=1000)
            assert bytes(stream_socket.readAll()).count(b'notifications/tools/list_changed') == 1

        with subtests.test('DELETE terminates the session and its GET stream'):
            assert _streamable_request(server, method='DELETE', path='/mcp', session=session)[0] == 200
            assert _streamable_wait(lambda: stream_socket.state() != QTcpSocket.SocketState.ConnectedState)
            stream_socket.deleteLater()
            stream_socket = None
            assert rpc('tools/list', session=session)[0] == 404
            assert _streamable_request(server, method='GET', path='/mcp', session=session)[0] == 404

        with subtests.test('the menu list announces no change and sends none'), monkeypatch.context() as patch:
            patch.setattr(runner, 'mcp_profile', 'menu', raising=False)
            _status, headers, body = rpc('initialize', dict(protocolVersion='2025-11-25', capabilities={},
                                                            clientInfo=dict(name='raw', version='1')))
            session = headers['mcp-session-id']
            assert json.loads(body)['result']['capabilities'] == {'tools': {}}
            assert rpc('notifications/initialized', session=session, request_id=None)[0] == 202
            rpc('tools/list', session=session)
            patch.setattr(runner, 'mcp_profile', 'full')  # the user picks another list in the panel
            listener, greeting = _streamable_open_get(server, session)
            QTest.qWait(450)
            assert b'list_changed' not in greeting + bytes(listener.readAll())
            assert _streamable_request(server, method='DELETE', path='/mcp', session=session)[0] == 200
            listener.deleteLater()

        status, headers, body = rpc('initialize', dict(protocolVersion='2024-11-05', capabilities={},
                                                       clientInfo=dict(name='raw', version='1')))
        with subtests.test('a fresh initialize reconnects negotiating the latest supported HTTP version'):
            assert status == 200
            session = headers.get('mcp-session-id', '')
            assert session and session != '0' * 48
            assert json.loads(body)['result']['protocolVersion'] == '2025-11-25'
            assert rpc('notifications/initialized', session=session, request_id=None)[0] == 202

        with subtests.test('disconnect_client ends either transport, pending included, and a new client reconnects'):
            stream_socket, _ = _streamable_open_get(server, session)
            editor.app.call_source = 'grb_editor'
            begun = json.loads(rpc('tools/call', dict(name='automation_begin', arguments=dict(target='top')),
                                   session=session)[2])['result']
            runner.mode, runner.interval = 'animated', 60000
            runner.permissions['create'] = True
            pending_socket = QTcpSocket()
            pending_socket.connectToHost('127.0.0.1', server.port)
            assert _streamable_wait(lambda: pending_socket.state() == QTcpSocket.SocketState.ConnectedState)
            payload = json.dumps(dict(jsonrpc='2.0', id=7, method='tools/call', params=dict(
                name='automation_execute_batch',
                arguments=example(begun['structuredContent']['session'])))).encode()
            pending_socket.write(('POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nAuthorization: Bearer %s\r\n'
                                  'Content-Type: application/json\r\nMcp-Session-Id: %s\r\n'
                                  'Content-Length: %d\r\n\r\n'
                                  % (server.port, server.token, session, len(payload))).encode() + payload)
            assert _streamable_wait(lambda: runner.running)
            server.http_idle_timeout = 0.2
            QTest.qWait(800)
            server.http_idle_timeout = 600.0
            assert server.connected and runner.running
            stopped_jobs = []
            editor.app.grbl_sender_tool = SimpleNamespace(
                action_allowed=lambda rule: None, on_stream_stop=lambda: stopped_jobs.append(True))
            runner.permissions['machine'] = True
            stop = dict(name='flatcam_machine_stop', arguments={})
            reply = json.loads(rpc('tools/call', stop, session=session, request_id=8)[2])
            assert not reply['result']['isError'] and stopped_jobs and runner.running
            runner.permissions['machine'] = False
            pending_socket.abort()
            assert _streamable_wait(lambda: not runner.running)
            assert not server.connected
            dropped = json.loads(call_log.read_text(encoding='utf-8').splitlines()[-1])
            assert (dropped['tool'], dropped['ok'], dropped['code'], dropped['action']) == (
                'automation_execute_batch', False, 'cancelled', None) and dropped['in_chars'] > 2
            token = server.token
            server.disconnect_client()
            assert not server.connected and server.listener.isListening() and server.token == token
            assert not runner.running
            assert _streamable_wait(lambda: stream_socket.state() != QTcpSocket.SocketState.ConnectedState)
            assert _streamable_wait(lambda: pending_socket.state() != QTcpSocket.SocketState.ConnectedState)
            stream_socket.deleteLater()
            pending_socket.deleteLater()
            stream_socket = None
            assert rpc('tools/list', session=session)[0] == 404
            runner.cancel()
            runner.mode, runner.permissions['create'] = 'instant', False
            editor.app.call_source = 'app'
            legacy_socket, greeting = _streamable_open_get(server, path='/sse')
            assert b'event: endpoint' in greeting and server.connected
            server.disconnect_client()
            assert not server.connected and server.listener.isListening()
            assert _streamable_wait(lambda: legacy_socket.state() != QTcpSocket.SocketState.ConnectedState)
            legacy_socket.deleteLater()
            raw = dict(protocolVersion='2025-06-18', capabilities={}, clientInfo=dict(name='raw', version='1'))
            other = dict(raw, clientInfo=dict(name='other', version='1'))
            assert rpc('initialize', raw)[0] == 200
            server.disconnect_client('permission')  # not a refusal of the user
            assert rpc('initialize', raw)[0] == 200
            server.disconnect_client()
            # a client without a bridge is refused by its name; another name can still connect
            status, _, body = rpc('initialize', raw)
            assert (status, body.decode()) == (403, DISCONNECTED) and not server.connected
            status, headers, _ = rpc('initialize', other)
            assert status == 200 and server.connected
            assert _streamable_request(server, method='DELETE', session=headers.get('mcp-session-id'))[0] == 200
            server.stop()
            server.start()  # Start MCP forgets the refused clients
            status, headers, _ = rpc('initialize', raw)
            session = headers.get('mcp-session-id', '')
            assert status == 200 and session and server.connected
            assert rpc('notifications/initialized', session=session, request_id=None)[0] == 202

        with subtests.test('no takeover during active editor work without a GET stream; idle expiry after its end'):
            editor.app.call_source = 'grb_editor'
            begun = json.loads(rpc('tools/call', dict(name='automation_begin', arguments=dict(target='top')),
                                   session=session)[2])['result']
            work = dict(session=begun['structuredContent']['session'], target='top',
                        expected_revision=0, units='mm')
            other = dict(protocolVersion='2025-06-18', capabilities={}, clientInfo=dict(name='other', version='1'))
            server.takeover_timeout = 0.3
            QTest.qWait(800)
            assert rpc('initialize', other)[0] == 409 and server.connected
            stream_socket, _ = _streamable_open_get(server, session)
            stream_socket.close()
            assert _streamable_wait(lambda: server.http_stream is None)
            stream_socket.deleteLater()
            stream_socket = None
            QTest.qWait(800)
            assert rpc('initialize', other)[0] == 409 and server.connected
            server.takeover_timeout = 60.0
            rolled = json.loads(rpc('tools/call', dict(name='automation_rollback', arguments=work),
                                    session=session)[2])['result']
            assert not rolled['isError']
            editor.app.call_source = 'app'
            server.http_idle_timeout = 0.3
            expired = _streamable_wait(lambda: not server.connected)
            server.http_idle_timeout = 600.0
            assert expired and server.listener.isListening()
            status, headers, _ = rpc('initialize', dict(protocolVersion='2025-06-18', capabilities={},
                                                        clientInfo=dict(name='raw', version='1')))
            session = headers.get('mcp-session-id', '')
            assert status == 200 and session and server.connected
            assert rpc('notifications/initialized', session=session, request_id=None)[0] == 202

        with subtests.test('stop revokes the token, the session and idle connections; restart mints a new token'):
            stream_socket, greeting = _streamable_open_get(server, session)
            idle = QTcpSocket()
            idle.connectToHost('127.0.0.1', server.port)
            assert _streamable_wait(lambda: idle.state() == QTcpSocket.SocketState.ConnectedState)
            old_token, old_session = server.token, session
            stopped = QSignalSpy(server.stopped)
            server.stop()
            assert len(stopped) == 1 and not server.connected
            assert server.token == '' and not server.listener.isListening()
            assert _streamable_wait(lambda: stream_socket.state() != QTcpSocket.SocketState.ConnectedState)
            assert _streamable_wait(lambda: idle.state() != QTcpSocket.SocketState.ConnectedState)
            stream_socket.deleteLater()
            idle.deleteLater()
            stream_socket = None
            server.start()
            assert server.token and server.token != old_token
            initialize = dict(protocolVersion='2025-06-18', capabilities={}, clientInfo=dict(name='raw', version='1'))
            assert rpc('initialize', initialize, token=old_token)[0] == 401
            status, headers, _ = rpc('initialize', initialize)
            assert status == 200 and headers.get('mcp-session-id')
            assert _streamable_request(server, method='DELETE', path='/mcp',
                                       session=headers['mcp-session-id'])[0] == 200
    finally:
        if stream_socket is not None:
            stream_socket.deleteLater()
        server.stop()


def _stub_client_setup(monkeypatch):
    import sys
    from types import ModuleType

    stub = ModuleType('appPlugins.ToolAutomation.ClientSetup')
    stub.CLIENTS = [('any', 'Any client'), ('http', 'Direct HTTP')]
    stub.client_setup = lambda client, url='', token='': 'setup %s %s %s' % (client, url, token)
    stub.config_place = lambda client: 'place of %s' % client
    monkeypatch.setitem(sys.modules, stub.__name__, stub)


def _connect_dialog(tool, monkeypatch):
    from PyQt6 import QtWidgets

    dialogs = []
    monkeypatch.setattr(QtWidgets.QDialog, 'exec', lambda dialog: dialogs.append(dialog))
    tool.ui.connect_ai_button.click()
    return dialogs[-1]


def test_automation_connect_dialog(subtests, tmp_path, monkeypatch):
    from PyQt6 import QtWidgets

    from appPlugins.ToolAutomation.Tool import ToolAutomation

    monkeypatch.setenv('FLATCAM_DATA_PATH', str(tmp_path / 'data'))
    clipboard = _FakeClipboard()
    monkeypatch.setattr(QtWidgets.QApplication, 'clipboard', staticmethod(lambda: clipboard))
    _stub_client_setup(monkeypatch)

    editor, runner = panel_editor()
    tool = ToolAutomation(editor.app)
    fake = _FakeMCP()
    tool.mcp = fake
    tool.run(toggle=False)

    dialog = _connect_dialog(tool, monkeypatch)
    with subtests.test('a client without a token needs no running server'):
        assert dialog.text.isReadOnly() and dialog.text.toPlainText().startswith('setup any')
        assert dialog.place_label.text() == 'place of any'
        assert dialog.note_label.text() == 'You do this once. The text has no secret.'
        assert dialog.token_button.isHidden() and not dialog.copy_button.isHidden()
        dialog.copy_button.click()
        assert clipboard.text() == dialog.text.toPlainText()

    dialog.client_combo.setCurrentIndex(dialog.client_combo.findData('http'))
    with subtests.test('Direct HTTP without the server says to start it and copies nothing'):
        assert 'Start MCP' in dialog.text.toPlainText()
        assert not dialog.token_button.isEnabled() and dialog.copy_button.isHidden()

    tool.ui.mcp_button.click()
    dialog = _connect_dialog(tool, monkeypatch)
    dialog.client_combo.setCurrentIndex(dialog.client_combo.findData('http'))
    with subtests.test('Direct HTTP warns and copies the token with its own button'):
        assert dialog.note_label.text() == (
            'This text contains the token of the current server start. Do not share it. It stops working when you '
            'press Stop, and you must copy it again after each start.')
        assert dialog.token_button.text() == 'Copy with token' and dialog.copy_button.isHidden()
        dialog.token_button.click()
        assert fake.streamable_url in clipboard.text() and 'secret-token' in clipboard.text()

    fake.stop()
    with subtests.test('the server stopped signal clears the identical copied setup'):
        assert clipboard.text() == ''


def test_automation_instructions_field_shows_nontext_as_blank():
    from appGUI.preferences.general.GeneralAppPrefGroupUI import AutomationInstructionsTextArea

    field = AutomationInstructionsTextArea()
    field.set_value(123)
    assert field.get_value() == ''
    field.set_value(['text'])
    assert field.get_value() == ''
    field.set_value('keep\nme')
    assert field.get_value() == 'keep\nme'


def test_client_setup_texts(subtests, monkeypatch, tmp_path):
    import json
    import sys
    import tomllib

    from appPlugins.ToolAutomation import ClientSetup

    exe = 'C:\\Program Files\\Fl\u00e4t\\FlatCAM-cli.exe'
    args = ['C:\\my files\\\u00fc\\flatcam.py', '--mcp']
    data = 'D:\\data \u00f6\\cfg'
    monkeypatch.setattr(ClientSetup, 'bridge_command', lambda: [exe] + args)
    monkeypatch.setenv('FLATCAM_DATA_PATH', data)
    monkeypatch.setattr(ClientSetup, 'data_path_from_env', lambda: data)

    def text_of(client):
        return ClientSetup.client_setup(client, url='http://127.0.0.1:8765/mcp', token='secret-token')

    def server(client):
        text = text_of(client)
        return json.loads(text[text.index('\n{') + 1:] if client == 'any' else text)

    with subtests.test('each client has a place and only http has the token'):
        assert [key for key, _label in ClientSetup.CLIENTS] == [
            'any', 'opencode', 'codex', 'claude', 'windsurf', 'antigravity', 'http']
        for key, _label in ClientSetup.CLIENTS:
            assert ClientSetup.config_place(key) and '\n' not in ClientSetup.config_place(key)
            assert ('secret-token' in text_of(key)) == (key == 'http'), key
            # a file that can have other servers must not be replaced by the text
            keeps = 'add only the "flatcam" part' in ClientSetup.config_place(key)
            assert keeps == (key not in ('codex', 'claude')), key
        assert dict(ClientSetup.CLIENTS)['opencode'] == 'OpenCode (version 2)'

    for client in ('any', 'windsurf', 'antigravity'):
        with subtests.test(client):
            entry = server(client)['mcpServers']['flatcam']
            assert (entry['command'], entry['args']) == (exe, args)
            assert entry['env'] == {'FLATCAM_DATA_PATH': data}

    with subtests.test('opencode'):
        entry = server('opencode')['mcp']['servers']['flatcam']
        assert entry['command'] == [exe] + args and entry['codemode'] is False and entry['type'] == 'local'
        assert entry['environment'] == {'FLATCAM_DATA_PATH': data}

    with subtests.test('codex'):
        entry = tomllib.loads(text_of('codex'))['mcp_servers']['flatcam']
        assert (entry['command'], entry['args'], entry['tool_timeout_sec']) == (exe, args, 600)
        assert entry['env'] == {'FLATCAM_DATA_PATH': data}

    with subtests.test('http'):
        entry = server('http')['mcpServers']['flatcam']
        assert entry['url'] == 'http://127.0.0.1:8765/mcp'
        assert entry['headers'] == {'Authorization': 'Bearer secret-token'}

    with subtests.test('claude: one command line for every shell'):
        # "--" is quoted because PowerShell removes a bare one in front of a script
        assert text_of('claude') == (
            f'claude mcp add --scope user --env "FLATCAM_DATA_PATH={data}" --transport stdio flatcam "--" '
            f'"{exe}" "{args[0]}" "--mcp"')

    for unsafe in ('C:\\a$b\\f.exe', '\\\\nas\\share\\f.exe', 'C:\\100%\\f.exe'):
        with subtests.test('claude: JSON when no shell-safe line exists', path=unsafe):
            monkeypatch.setattr(ClientSetup, 'bridge_command', lambda: [unsafe, '--mcp'])
            assert server('claude')['mcpServers']['flatcam']['command'] == unsafe
            assert '.claude.json' in ClientSetup.config_place('claude')
            assert 'add only the "flatcam" part' in ClientSetup.config_place('claude')

    with subtests.test('no variable set'):
        monkeypatch.setattr(ClientSetup, 'data_path_from_env', lambda: None)
        for key, _label in ClientSetup.CLIENTS:
            assert 'FLATCAM_DATA_PATH' not in text_of(key), key

    monkeypatch.undo()
    python = str(tmp_path / 'python')
    image = tmp_path / 'Fl\u00e4t CAM.AppImage'
    image.write_bytes(b'')
    build = str(tmp_path / 'my build' / 'FlatCAM.exe')
    cases = [
        ('windows build', True, 'win32', build, '', [str(tmp_path / 'my build' / 'FlatCAM-cli.exe'), '--mcp']),
        ('AppImage', True, 'linux', python, str(image), [str(image), '--mcp']),
        ('other build', True, 'darwin', python, str(image), [python, '--mcp']),
        ('source', False, 'linux', python, str(image), None),
    ]
    for name, frozen, platform, executable, appimage, expected in cases:
        with subtests.test('bridge command', case=name), monkeypatch.context() as patch:
            patch.setattr(sys, 'frozen', frozen, raising=False)
            patch.setattr(sys, 'platform', platform)
            patch.setattr(sys, 'executable', executable)
            patch.setenv('APPIMAGE', appimage)
            command = ClientSetup.bridge_command()
            if expected is None:
                assert command[0] == python and command[2] == '--mcp'
                assert command[1].endswith('flatcam.py') and ClientSetup.os.path.isfile(command[1])
            else:
                assert command == expected
