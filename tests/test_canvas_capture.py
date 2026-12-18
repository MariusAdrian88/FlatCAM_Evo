from types import SimpleNamespace

from PyQt6 import QtGui
from PyQt6.QtTest import QSignalSpy, QTest
from shapely.geometry import box
from vispy.util.event import EventEmitter

from appAutomation.Automation import Automation
from appEditors import grb_operations as ops
from test_gerber_editor import make_editor
from tests.helpers_objects import _headless_qt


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
    results = runner.execute(session, request)
    capture = runner.capture
    pending = capture.capture_canvas(1)
    assert not pending.done()
    before = capture.capture_area(bounds, (1024, 1024))
    assert capture.capture_layers(['bottom'], bounds=bounds)['png'] != before['png']
    completed = QSignalSpy(runner.completed)
    draw()
    assert completed.wait(1000)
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
    assert finished.wait(1000)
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
    pending = runner.capture.capture_canvas(1)
    assert not pending.done()
    runner.permissions['capture'] = False
    canvas.events.draw()
    QTest.qWait(80)
    with subtests.test('revocation before readback denies the pending capture'):
        assert pending.done() and pending.result(timeout=0)['code'] == 'permission_denied'
    runner.rollback(session)
    session = runner.begin('top')
    with subtests.test('capture_changes is denied before the no-changes check'):
        assert runner.capture.capture_changes()['code'] == 'permission_denied'
    runner.rollback(session)
