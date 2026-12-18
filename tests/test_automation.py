from types import SimpleNamespace

from PyQt6 import QtCore
from PyQt6.QtTest import QTest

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


def test_visible_grouped_undo():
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


def test_live_failure_and_cancel_during_track_preview():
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
    results = runner.execute(session, request)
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
