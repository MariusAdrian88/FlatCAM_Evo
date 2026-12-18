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
