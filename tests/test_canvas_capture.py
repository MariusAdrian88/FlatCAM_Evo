from types import SimpleNamespace

import pytest
from PyQt6 import QtCore, QtGui
from PyQt6.QtTest import QSignalSpy, QTest
from shapely.geometry import box
from vispy.util.event import EventEmitter

from appAutomation.Automation import Automation
from appEditors import grb_operations as ops
from test_gerber_editor import make_editor
from tests.helpers_objects import _headless_qt


def _drain_queued_events():
    # Queued events are delivered before timers, so drain earlier tests'
    # backlog before execute() arms this test's timers (a post-arm drain
    # could let the 250 ms frame watchdog expire). A round delivers only a
    # snapshot, so loop until processEvents reports nothing still pending.
    loop = QtCore.QEventLoop()
    for _ in range(200):
        if not loop.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents):
            break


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


def test_capture_revision_and_coordinates(subtests):
    editor = make_editor()
    editor.canvas = canvas = editor.app.plotcanvas
    editor.app.call_source = 'grb_editor'
    editor.gerber_obj = SimpleNamespace(obj_options={'name': 'top', 'plot': False})
    hidden = SimpleNamespace(obj_options={'name': 'bottom', 'plot': False}, solid_geometry=box(10, 15, 25, 30))
    editor.app.collection.get_list.return_value = [hidden, editor.gerber_obj]
    canvas.events.draw = draw = EventEmitter(type='draw')
    canvas.size = (512, 512)
    canvas.translate_coords.side_effect = lambda p: (10 + p[0] * 15 / 512, 30 - p[1] * 15 / 512)
    canvas.native.isVisible.return_value = True
    canvas.camera.rect = [10, 15, 15, 15]
    camera = tuple(canvas.camera.rect)
    runner = Automation(editor)
    session = runner.begin('top')
    track = {'op': 'add_track', 'params': {'points': [[11, 17], [23, 17]], 'width': 0.3}}
    bounds = (10, 15, 25, 30)

    def paint(event):
        rendered = runner.capture.capture_area(bounds)
        canvas.native.grabFramebuffer.return_value = QtGui.QImage.fromData(rendered['png'])

    draw.connect(paint)
    request = dict(session=session, target='top', expected_revision=0, units='mm', operations=[
        {'op': 'add_pad', 'params': {'shape': 'C', 'position': [13, 26], 'diameter': 0.4}}, track])
    _drain_queued_events()
    results = runner.execute(session, request)
    capture = runner.capture
    pending = capture.capture_canvas(1)
    assert not pending.done()
    before = capture.capture_area(bounds, (1024, 1024))
    assert capture.capture_layers(['bottom'], bounds=bounds)['png'] != before['png']
    completed = QSignalSpy(runner.completed)
    draw()
    assert _pump_until(lambda: bool(completed))
    frame = pending.result(timeout=0)
    assert frame['revision'] == 1 and frame['layers'] == ['top']
    assert frame['width'] == frame['height'] == 1024
    assert frame['dx'] == frame['dy'] == 15 / 1024
    image = QtGui.QImage.fromData(frame['png'])
    pixels = [(u, v) for u in range(180, 230) for v in range(250, 300)
              if image.pixelColor(u, v) != image.pixelColor(0, 0)]
    for axis, expected in enumerate((13, 26)):
        actual = sum(capture.pixel_to_world(frame, u, v)[axis] for u, v in pixels) / len(pixels)
        assert abs(actual - expected) < frame['dx']
    finished = QSignalSpy(runner.finished)
    draw()
    assert _pump_until(lambda: bool(finished))
    assert len(results) == 2
    editor.selected = [next(iter(editor.storage_dict.values()))['geometry'][0]]
    selection = editor.selected[:]
    assert capture.capture_selection()['bounds'] != capture.capture_object('top')['bounds']
    assert capture.capture_area(bounds, (800, 400))['bounds'] == (2.5, 15, 32.5, 30)
    runner.mode = 'instant'
    reroute = dict(request, expected_revision=2, capture={'checkpoints': [0], 'batch_end': True,
                                                         'validation_failure': True, 'bounds': bounds},
                   operations=[{'op': 'delete_shape', 'params': {'id': results[1]['created'][0]}},
                               {'op': 'add_track', 'params': {'points': [[11, 19], [23, 19]], 'width': 0.3}}])
    old = capture.capture_area(bounds, (1024, 1024))
    deleted, added = runner.execute(session, reroute)
    assert deleted['capture']['png'] == before['png']
    assert added['capture']['png'] != old['png']
    assert capture.capture_changes()['bounds'][1] < 17
    error, = runner.execute(session, dict(request, expected_revision=4, operations=[{'op': 'bad'}],
                                          capture={'validation_failure': True}))
    assert error['capture']['revision'] == 4
    assert editor.selected == selection and camera == tuple(canvas.camera.rect) and not hidden.obj_options['plot']
    assert capture.capture_canvas(1).result()['code'] == 'stale_revision'
    runner.mode = 'live'
    stalled = runner.execute(session, dict(request, expected_revision=4))
    pending = capture.capture_canvas(5, timeout=500)
    QTest.qWait(350)
    assert not pending.done() and len(stalled) == 1
    QTest.qWait(250)
    assert pending.result(timeout=0)['code'] == 'timeout'
    assert len(stalled) == 2
    runner.rollback(session)

    with subtests.test('native clear pad leaves a hole but later dark copper survives'):
        editor.native_load = True
        for seq, diameter in enumerate((8, 4, 1)):
            ops.add_pad(editor.storage_dict, dict(shape='C', position=[0, 0], diameter=diameter))
            pad = list(editor.storage_dict.values())[-1]['geometry'][0]
            pad.geo['seq'] = seq
            if seq == 1:
                pad.geo['clear'] = pad.geo.pop('solid')
        session = runner.begin('top')
        frame = capture.capture_area((-5, -5, 5, 5), (100, 100))
        runner.rollback(session)
        image = QtGui.QImage.fromData(frame['png'])
        assert image.pixelColor(60, 50) == image.pixelColor(0, 0)
        assert image.pixelColor(50, 50) == image.pixelColor(80, 50) != image.pixelColor(0, 0)

    with subtests.test('rollback rejects a batch submitted by capture cancellation'):
        session = runner.begin('top')
        attempts = []

        def retry(future):
            try:
                attempts.append(runner.execute(session, dict(request, session=session)))
            except ValueError:
                attempts.append('stale')

        pending = capture.capture_canvas(0)
        pending.add_done_callback(retry)
        runner.rollback(session)
        assert pending.result()['code'] == 'stale_revision'
        assert attempts == ['stale'] and not runner.running

    with subtests.test('unsupported visible backend leaves the independent view usable'):
        session = runner.begin('top')
        canvas.native.grabFramebuffer = None
        assert capture.capture_canvas(0).result()['code'] == 'canvas_unavailable'
        assert capture.capture_area(bounds)['status'] == 'ok'
        assert tuple(canvas.camera.rect) == camera
        runner.rollback(session)


def test_capture_permissions_gate_direct_and_pending(subtests):
    editor = make_editor()
    editor.canvas = canvas = editor.app.plotcanvas
    editor.app.call_source = 'grb_editor'
    editor.gerber_obj = SimpleNamespace(obj_options={'name': 'top', 'plot': False})
    editor.app.collection.get_list.return_value = [editor.gerber_obj]
    canvas.events.draw = EventEmitter(type='draw')
    canvas.size = (512, 512)
    canvas.translate_coords.side_effect = lambda p: (p[0] * 30 / 512, 20 - p[1] * 20 / 512)
    canvas.native.isVisible.return_value = True
    canvas.native.grabFramebuffer.return_value = QtGui.QImage(4, 4, QtGui.QImage.Format.Format_ARGB32)
    runner = Automation(editor)
    session = runner.begin('top')
    runner.mode = 'instant'
    runner.execute(session, dict(session=session, target='top', expected_revision=0, units='mm',
                                 operations=[{'op': 'add_pad', 'params': {'shape': 'C',
                                                                           'position': [13, 10],
                                                                           'diameter': 0.4}}]))
    assert runner.revision == 1
    bounds = (0, 0, 30, 20)
    runner.external = True
    with subtests.test('direct independent captures are gated'):
        assert runner.capture.capture_area(bounds)['code'] == 'permission_denied'
        assert runner.capture.capture_layers(['top'], bounds=bounds)['code'] == 'permission_denied'
        assert runner.capture.capture_object('top', bounds=bounds)['code'] == 'permission_denied'
        assert runner.capture.capture_changes()['code'] == 'permission_denied'
        # Nothing is selected: selection capture must be denied before any geometry work
        # (ungated, computing the selection extent would raise instead).
        assert runner.capture.capture_selection()['code'] == 'permission_denied'
    with subtests.test('direct canvas capture is gated'):
        assert runner.capture.capture_canvas(1).result(timeout=1)['code'] == 'permission_denied'
    runner.permissions['capture'] = True
    with subtests.test('granted direct capture renders'):
        assert runner.capture.capture_area(bounds)['status'] == 'ok'
    outline = runner.outline_layer = SimpleNamespace(visible=True)
    highlight = runner.overlay = SimpleNamespace(visible=True, clear=lambda **kwargs: None)
    with subtests.test('clean capture waits for a draw without either overlay'):
        pending = runner.capture.capture_canvas(1)
        QTest.qWait(40)
        hidden = not outline.visible and not highlight.visible
        assert not pending.done()
        canvas.events.draw()
        QTest.qWait(40)
        assert hidden and pending.result(timeout=0)['status'] == 'ok'
        assert outline.visible and highlight.visible
    with subtests.test('exact visible capture keeps both overlays'):
        pending = runner.capture.capture_canvas(1, overlay=True)
        assert outline.visible and highlight.visible
        canvas.events.draw()
        QTest.qWait(40)
        assert pending.result(timeout=0)['status'] == 'ok'
    with subtests.test('timeout restores only previously visible layers'):
        highlight.visible = False
        pending = runner.capture.capture_canvas(1, timeout=20)
        QTest.qWait(60)
        assert pending.result(timeout=0)['code'] == 'timeout'
        assert outline.visible and not highlight.visible
        highlight.visible = True
    with subtests.test('an overlay added during capture requires another actual draw'):
        runner.outline_layer = None
        pending = runner.capture.capture_canvas(1)
        runner.outline_layer = outline
        canvas.events.draw()
        QTest.qWait(40)
        assert not pending.done() and not outline.visible
        canvas.events.draw()
        QTest.qWait(40)
        assert pending.result(timeout=0)['status'] == 'ok'
        assert outline.visible and highlight.visible
    pending = runner.capture.capture_canvas(1)
    assert not pending.done()
    runner.permissions['capture'] = False
    canvas.events.draw()
    QTest.qWait(80)
    with subtests.test('revocation before readback denies the pending capture'):
        assert pending.done() and pending.result(timeout=0)['code'] == 'permission_denied'
        assert outline.visible and highlight.visible
    runner.permissions['capture'] = True
    pending = runner.capture.capture_canvas(1)
    runner.rollback(session)
    with subtests.test('rollback cancels readback and restores visibility'):
        assert pending.result(timeout=0)['code'] == 'stale_revision'
        assert outline.visible and highlight.visible
    runner.permissions['capture'] = False
    session = runner.begin('top')
    with subtests.test('capture_changes is denied before the no-changes check'):
        assert runner.capture.capture_changes()['code'] == 'permission_denied'
    runner.rollback(session)


def test_capture_mixed_units_crop_and_scaling(subtests):
    # Storage is inches, the execute request (and its capture bounds) is millimetres.
    # The checkpoint crop must land on the storage-area (0,0,2,2) IN, not (0,0,50.8,50.8).
    editor = make_editor()
    editor.units = 'IN'
    editor.canvas = canvas = editor.app.plotcanvas
    editor.app.call_source = 'grb_editor'
    editor.gerber_obj = SimpleNamespace(obj_options={'name': 'top', 'plot': False})
    editor.app.collection.get_list.return_value = [editor.gerber_obj]
    canvas.events.draw = EventEmitter(type='draw')
    canvas.size = (512, 512)
    canvas.translate_coords.side_effect = lambda p: (p[0] * 2 / 512, 2 - p[1] * 2 / 512)
    canvas.native.isVisible.return_value = True
    canvas.native.grabFramebuffer.return_value = QtGui.QImage(4, 4, QtGui.QImage.Format.Format_ARGB32)
    canvas.camera.rect = [0, 0, 5, 5]
    canvas.view.camera.rect = [0, 0, 5, 5]
    runner = Automation(editor)
    session = runner.begin('top')
    runner.set_outline((0, 0, 1, 1))
    runner.mode = 'instant'
    results = runner.execute(session, {
        'session': session, 'target': 'top', 'expected_revision': 0, 'units': 'mm',
        'capture': {'batch_end': True, 'bounds': [0, 0, 50.8, 50.8]},
        'operations': [{'op': 'add_pad', 'params': {'shape': 'C', 'position': [25.4, 25.4], 'diameter': 1.6}}]})

    def landmark(frame):
        image = QtGui.QImage.fromData(frame['png'])
        pixels = [(u, v) for u in range(frame['width']) for v in range(frame['height'])
                  if image.pixelColor(u, v) != image.pixelColor(0, 0)]
        assert pixels
        return tuple(sum(runner.capture.pixel_to_world(frame, u, v)[axis] for u, v in pixels) / len(pixels)
                     for axis in (0, 1))

    with subtests.test('operation bounds stay native with explicit bounds_units'):
        assert results[0]['bounds_units'] == 'IN'
        assert results[0]['bounds'] == pytest.approx(
            [1 - 0.8 / 25.4, 1 - 0.8 / 25.4, 1 + 0.8 / 25.4, 1 + 0.8 / 25.4])
    frame = results[0]['capture']
    with subtests.test('request capture bounds are converted once to storage units'):
        assert frame['status'] == 'ok'
        assert frame['bounds'] == pytest.approx((0, 0, 2, 2))
        assert frame['bounds_units'] == 'IN' and frame['units'] == 'IN'
        assert frame['dx'] == pytest.approx(2 / frame['width'])
        assert frame['dy'] == pytest.approx(2 / frame['height'])
    with subtests.test('the known landmark lands at (1, 1) IN within one pixel'):
        at = landmark(frame)
        assert abs(at[0] - 1) < frame['dx'] and abs(at[1] - 1) < frame['dy']
    direct = runner.capture.capture_area((0, 0, 2, 2))
    with subtests.test('direct capture_area takes native bounds and reports their units'):
        assert direct['bounds'] == pytest.approx((0, 0, 2, 2))
        assert direct['bounds_units'] == 'IN'
        at = landmark(direct)
        assert abs(at[0] - 1) < direct['dx'] and abs(at[1] - 1) < direct['dy']
    with subtests.test('native camera and outline stay unchanged'):
        assert list(canvas.camera.rect) == [0, 0, 5, 5]
        assert list(canvas.view.camera.rect) == [0, 0, 5, 5]
        assert runner.outline_bounds == (0.0, 0.0, 1.0, 1.0)
    runner.outline_enabled = True
    previews = []
    runner.captured.connect(previews.append)
    for overlay in (False, True):
        with subtests.test('canvas preview preserves the current inspection', overlay=overlay):
            area = (0, 0, 1, 1)
            runner.capture.capture_area(area)
            pending = runner.capture.capture_canvas(runner.revision, overlay=overlay)
            if overlay:
                area = (0.5, 0.5, 1.5, 1.5)
                runner.capture.capture_area(area)
            canvas.events.draw()
            QTest.qWait(40)
            screenshot = pending.result(timeout=0)
            assert screenshot['bounds'] == (0, 0, 2, 2)
            assert previews[-1] == runner.latest_capture == screenshot
            assert runner.inspection_bounds == runner.outline_bounds == area
    runner.rollback(session)
