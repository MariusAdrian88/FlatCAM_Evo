from types import SimpleNamespace

import pytest
from shapely import union_all
from shapely.geometry import Point, box

from appEditors import grb_operations as ops
from appEditors.appGerberEditor import AppGerberEditor, MoveEditorGrb, pad_flash
from appHandlers.appIO import appIO
from appObjects.GerberObject import GerberObject
from appParsers.ParseFont import ParseFont
from test_font_parser import build_cubic_font
from test_gerber_editor import grb_tool_editor_move_batch, make_editor
from tests.helpers_objects import _headless_qt, app, export_gerber_text, reparse_gerber


def save_layer(app, storage, native, source):
    app.f_handlers = appIO(app)
    editor = SimpleNamespace(app=app, gerber_obj=source, native_load=native, gerber_obj_options=source.obj_options)
    edited = GerberObject('edited', app)
    AppGerberEditor._fill_edited_gerber(editor, edited, app, 'edited', AppGerberEditor._save_storage(storage))
    return edited


def roundtrip(app, storage, tmp_path):
    edited = save_layer(app, storage, True, GerberObject('source', app))
    return reparse_gerber(app, export_gerber_text(app, edited), tmp_path)


def test_resize_with_clearance(app, tmp_path):
    from appAutomation.Automation import Automation
    from PyQt6.QtGui import QImage

    initial = {}
    for x in (0, 1.6):
        ops.add_pad(initial, dict(shape='C', diameter=1.2, position=[x, 0]))
    source = roundtrip(app, initial, tmp_path)
    tools, native, _ = AppGerberEditor.select_load_tools(source, 2)
    editor = make_editor()
    editor.native_load = native
    editor.canvas = editor.app.plotcanvas
    editor.app.call_source = 'grb_editor'
    editor.gerber_obj = source
    editor.storage_dict = {k: dict(a, geometry=[ops.DrawToolShape(dict(g)) for g in a['geometry']])
                           for k, a in tools.items()}
    runner = Automation(editor)
    runner.mode = 'instant'
    session = runner.begin(source.obj_options['name'])
    request = dict(session=session, target=runner.target, expected_revision=0, units='mm')
    pads = runner.query(session, dict(request, op='get_shapes'))['shapes']
    a, b = [pad['id'] for pad in pads if pad['kind'] == 'flash']
    edits = [dict(op='resize_pad', params=dict(id=i, diameter=1.5, against=[j], minimum=0.2))
             for i, j in [(a, b), (b, a)]]
    accepted, refused = runner.execute(session, dict(request, operations=edits))
    assert accepted['changed'] == [a] and refused['revision'] == 1
    assert refused['violations'][0]['distance'] == pytest.approx(0.1)
    request.update(expected_revision=1)
    check = runner.query(session, dict(request, units='in', op='check_clearance',
                                       params=dict(ids=[a], against=[b], minimum=0.2 / 25.4)))
    assert not check['violations'] and check['distance'] == pytest.approx(0.25 / 25.4)
    frame = runner.capture.capture_area([-1, -1, 3, 1], resolution=(400, 200))
    image = QImage.fromData(frame['png'])
    assert sum(image.pixelColor(x, 100).name() == '#ffffff' for x in range(170, 205)) == 25
    runner.commit(session)
    edited = save_layer(app, editor.storage_dict, native, source)
    for layer in (edited, reparse_gerber(app, export_gerber_text(app, edited), tmp_path)):
        left, right = sorted(union_all(layer.solid_geometry).geoms, key=lambda g: g.bounds)
        assert left.distance(right) == pytest.approx(0.25)
        assert right.bounds == pytest.approx((1, -0.6, 2.2, 0.6))
    assert editor.undo()
    assert len(editor.storage_dict[10]['geometry']) == 2
    assert editor.redo()
    assert len(editor.storage_dict[10]['geometry']) == 1


def check_record_inspection():
    from appAutomation import Inspector
    from shapely.geometry import LineString, Polygon

    clear = box(1, 2, 3, 4)
    records = [ops.DrawToolShape(dict(solid=g, clear=clear)) for g in (None, Polygon())]
    records.extend(ops.DrawToolShape(dict(solid=g)) for g in (None, Polygon(), LineString([(0, 0), (1, 1)])))
    tools = {0: dict(type='REG', geometry=records)}
    ids = [ops.shape_id(s) for s in records]
    hits = Inspector.find_at(tools, dict(position=[2, 3]))['shapes']
    assert [row['polarity'] for row in hits] == ['clear', 'clear']
    assert Inspector.get_bounds(tools, dict(ids=ids[:2]))['bounds'] == [1, 2, 3, 4]
    assert len(Inspector.find_in_area(tools, dict(bounds=[1, 2, 3, 4]))['shapes']) == 2
    errors = Inspector.check_geometry(tools, dict(ids=ids))['violations']
    assert [e['ids'][0] for e in errors] == ids[2:]
    assert [e['reason'] for e in errors] == ['Missing geometry', 'Empty geometry', 'Zero-area geometry']


def check_rectangle_clearance():
    from appAutomation import Inspector

    tools = {}
    a, b = [ops.add_pad(tools, dict(shape='R', position=[x, 0], width=1.2, height=1.2))['created'][0]
            for x in (0, 1.6)]
    pair = dict(ids=[a], against=[b], minimum=0.4)
    result = Inspector.check_clearance(tools, pair)
    assert not result['violations'] and result['distance'] == pytest.approx(0.4, abs=1e-14)
    guard = dict(id=a, against=[b], minimum=0.4 / 25.4, units='in', height=1.2 / 25.4)
    assert ops.resize_pad(tools, dict(guard, width=1.2 / 25.4))['status'] == 'ok'
    refused = ops.resize_pad(tools, dict(guard, width=1.2000001 / 25.4))
    assert refused['violations'][0]['distance'] == pytest.approx(0.39999995 / 25.4, abs=1e-14)
    assert not Inspector.check_clearance(tools, pair)['violations']
    ops.move_shape(tools, dict(id=b, offset=[-0.00000005, 0]))
    assert Inspector.check_clearance(tools, pair)['violations'][0]['distance'] == pytest.approx(0.39999995, abs=1e-14)

    tools = {}
    plane = ops.add_rectangle(tools, dict(position=[-2, -2], width=4, height=4))['created'][0]
    ops.add_pad(tools, dict(shape='R', position=[0, 0], width=2, height=2))
    window = tools[10]['geometry'][0].geo
    window['clear'] = window.pop('solid')
    island = ops.add_pad(tools, dict(shape='C', position=[0, 0], diameter=1.2))['created'][0]
    pair = dict(ids=[island], against=[plane], minimum=0.4)
    result = Inspector.check_clearance(tools, pair)
    assert not result['violations'] and result['distance'] == pytest.approx(0.4, abs=1e-14)
    refused = ops.resize_pad(tools, dict(id=island, diameter=1.2000001, minimum=0.4, against=[plane]))
    assert refused['violations'][0]['distance'] == pytest.approx(0.39999995, abs=1e-14)


def check_rotated_flash():
    from shapely.affinity import rotate

    tools = {}
    pad = ops.add_pad(tools, dict(shape='R', position=[0, 0], width=4, height=2))['created'][0]
    shape = tools[10]['geometry'][0]
    rotated = rotate(shape.geo['solid'], 30)
    shape.geo['solid'] = rotated
    assert ops.resize_pad(tools, dict(id=pad, width=5, height=3))['status'] == 'error'
    assert shape.geo['solid'].equals(rotated) and len(tools) == 1

    pad = ops.add_pad(tools, dict(shape='C', position=[2, 3], diameter=1.2))['created'][0]
    assert ops.rotate(tools, dict(id=pad, origin=[2, 3], angle=17))['changed'] == [pad]
    assert ops.resize_pad(tools, dict(id=pad, diameter=1.5))['changed'] == [pad]


def test_native_edits_preserve_contacts_and_exposure_order(app, tmp_path, subtests):
    from appAutomation import Inspector

    for check in (check_record_inspection, check_rectangle_clearance, check_rotated_flash):
        with subtests.test(check.__name__):
            check()

    tools = {}
    pad = ops.add_pad(tools, dict(shape='R', position=[0, 0], width=4, height=2))['created'][0]
    ops.add_rectangle(tools, dict(position=[-0.5, -3], width=1, height=6, polarity='clear'))
    track = ops.add_track(tools, dict(points=[[0, -2], [0, 2]], width=0.1))['created'][0]
    assert ops.rotate(tools, dict(id=pad, origin=[0, 0], angle=90))['changed'] == [pad]
    assert ops.change_track_width(tools, dict(id=track, width=0.4))['changed'] == [track]
    assert ops.delete_aperture(tools, dict(aperture=10))['status'] == 'ok'
    active = Inspector.get_shapes(tools, dict(ids=[track]))['shapes'][0]['aperture']
    assert ops.delete_aperture(tools, dict(aperture=active))['code'] == 'in_use'
    pair = dict(ids=[pad], against=[track])
    assert Inspector.check_clearance(tools, dict(pair, minimum=0.2))['distance'] == pytest.approx(0.3)
    assert ops.move_shape(tools, dict(id=track, offset=[0.6, 0]))['changed'] == [track]
    assert Inspector.check_intersections(tools, pair)['violations'][0]['ids'] == [pad, track]
    assert not Inspector.check_intersections(tools, dict(pair, exclude=[track]))['violations']
    copy = ops.duplicate(tools, dict(id=track))['created'][0]
    assert copy != track
    hits = Inspector.find_at(tools, dict(position=[0.6, 0]))['shapes']
    assert {row['id'] for row in hits} == {pad, track, copy}
    assert ops.mirror(tools, dict(id=copy, origin=[0, 0], axis='y'))['changed'] == [copy]
    assert Inspector.get_bounds(tools, dict(ids=[pad]))['bounds'] == pytest.approx([-1, -2, 1, 2])
    copper = union_all(roundtrip(app, tools, tmp_path).solid_geometry)
    assert not copper.contains(Point(0, 0))
    assert all(copper.contains(Point(x, 0)) for x in (-0.45, 0.45, 0.9))


def test_queued_move_does_not_cross_object_switch():
    from appAutomation.Automation import Automation
    from PyQt6.QtTest import QSignalSpy

    editor = make_editor()
    editor.canvas = editor.app.plotcanvas
    editor.app.call_source = 'grb_editor'
    editor.gerber_obj = source = SimpleNamespace(obj_options={'name': 'top'})
    pad = ops.add_pad(editor.storage_dict, dict(shape='C', position=[0, 0], diameter=1))['created'][0]
    runner = Automation(editor)
    runner.mode = 'animated'
    runner.interval = 5
    session = runner.begin('top')
    completed = QSignalSpy(runner.completed)
    results = runner.execute(session, dict(session=session, target='top', expected_revision=0, units='mm',
                                           operations=[dict(op='move_shape', params=dict(id=pad, offset=[1, 0]))]))
    editor.gerber_obj = SimpleNamespace(obj_options={'name': 'top'})
    # No events have been pumped since execute(), so the queued tick has not run
    # yet. Emit the timer's timeout signal synchronously instead of waiting for
    # its delivery: after the automation suite that can take over a second,
    # which timed out the old wait without exercising the switch guard.
    runner.timer.timeout.emit()
    assert len(completed) == 1
    assert results[0]['status'] == 'error' and results[0]['revision'] == 0
    assert editor.storage_dict[10]['geometry'][0].geo['follow'].equals(Point(0, 0))
    editor.gerber_obj = source
    runner.rollback(session)


def test_apertures_manual_clear_before_dark(app, tmp_path):
    initial = {}
    ops.add_rectangle(initial, {'position': [0, 0], 'width': 12, 'height': 12})
    source = roundtrip(app, initial, tmp_path)
    tools, native, _ = AppGerberEditor.select_load_tools(source, 1)
    assert not native
    storage = {k: dict(a, geometry=[ops.DrawToolShape(dict(g)) for g in a['geometry']])
               for k, a in tools.items()}
    clear = box(4, 4, 10, 10)
    storage[0]['geometry'].append(ops.DrawToolShape({'clear': clear, 'follow': clear.exterior}))
    ops.add_rectangle(storage, {'position': [6, 6], 'width': 2, 'height': 2})
    edited = save_layer(app, storage, native, source)
    for obj in (edited, reparse_gerber(app, export_gerber_text(app, edited), tmp_path)):
        copper = union_all(obj.solid_geometry)
        assert not copper.contains(Point(5, 5))
        assert copper.contains(Point(7, 7))


def test_exposure_order_across_editor_and_operations(app, tmp_path, subtests):
    for mode in ('manual_dark', 'manual_clear', 'apertures', 'native'):
        with subtests.test(mode):
            check_exposure_order(app, tmp_path, mode)


def check_exposure_order(app, tmp_path, mode):
    initial = {}
    ops.add_rectangle(initial, {'position': [0, 0], 'width': 12, 'height': 12})
    source = roundtrip(app, initial, tmp_path)
    tools, native, _ = AppGerberEditor.select_load_tools(source, 1 if mode == 'apertures' else 2)
    assert native == (mode != 'apertures')
    storage = {k: dict(a, geometry=[ops.DrawToolShape(dict(g)) for g in a['geometry']])
               for k, a in tools.items()}
    records = storage[0]['geometry']
    if mode == 'manual_dark':
        records[0].geo.pop('seq')
    elif mode == 'manual_clear':
        clear = box(4, 4, 28, 8)
        records.append(ops.DrawToolShape({'clear': clear, 'follow': clear.exterior}))
    for x, y, w, h, polarity in [(20, 0, 12, 12, 'dark'), (4, 4, 24, 4, 'clear'), (8, 6, 16, 4, 'dark')]:
        ops.add_rectangle(storage, {'position': [x, y], 'width': w, 'height': h, 'polarity': polarity})
    last = box(6, 5, 7, 6)
    records.append(ops.DrawToolShape({'solid': last, 'follow': last.exterior}))
    edited = save_layer(app, storage, native, source)
    reopened = reparse_gerber(app, export_gerber_text(app, edited), tmp_path)
    probes = [(2, 2), (5, 5), (10, 7), (22, 5), (22, 7), (30, 2), (6.5, 5.5)]
    for obj in (edited, reopened):
        copper = union_all(obj.solid_geometry)
        assert [copper.contains(Point(p)) for p in probes] == [True, False, True, False, True, True, True]


def test_raw_gerber_tools_are_not_editor_storage():
    tools = {0: {'type': 'REG', 'size': 0, 'geometry': [{'solid': box(0, 0, 12, 12)}]}}
    result = ops.add_rectangle(tools, {'position': [2, 2], 'width': 1, 'height': 1})
    assert result['status'] == 'error' and result['message']
    assert tools == {0: {'type': 'REG', 'size': 0, 'geometry': [{'solid': box(0, 0, 12, 12)}]}}


def test_pad_track_roundtrip(app, tmp_path):
    storage = {}
    points = [[10, 15], [20, 15], [25, 20]]
    for position in (points[0], points[-1]):
        ops.add_pad(storage, {'shape': 'C', 'position': position, 'diameter': 1.6})
    result = ops.add_track(storage, {'points': points, 'width': 0.3})
    pads, track = storage.values()
    assert pads['size'] == 1.6 and len(pads['geometry']) == 2
    assert track['size'] == 0.3
    assert list(track['geometry'][0].geo['follow'].coords) == list(map(tuple, points))
    copper = union_all([s.geo['solid'] for a in storage.values() for s in a['geometry']])
    reopened = roundtrip(app, storage, tmp_path)
    assert union_all(reopened.solid_geometry).hausdorff_distance(copper) < 2e-6
    for operation, params in [
        (ops.add_track, {'points': points, 'width': -1}),
        (ops.add_track, {'points': [[1, 1], [1, 1]], 'width': 1}),
        (ops.add_pad, {'shape': 'C', 'diameter': 2, 'position': [0, float('nan')]}),
        (ops.delete_shape, {'id': 'stale'}),
    ]:
        assert operation(storage, params)['status'] == 'error'
        assert len(storage) == 2 and [len(a['geometry']) for a in storage.values()] == [2, 1]
    grb_tool_editor_move_batch(MoveEditorGrb, storage, list(track['geometry']), [11]).make()
    removed = ops.delete_shape(storage, {'id': result['created'][0]})
    assert removed['deleted'] == result['created']
    assert removed['bounds'] == pytest.approx([v + d for v, d in zip(result['bounds'], [2, -1, 2, -1])])
    assert not track['geometry']


def test_clear_region_roundtrip(app, tmp_path):
    storage = {}
    ops.add_rectangle(storage, {'position': [0, 0], 'width': 10, 'height': 10})
    ring = [[2, 2], [4, 2], [4, 4], [2, 4], [2, 2]]
    assert ops.add_region(storage, {'points': ring[:-1]})['status'] == 'error'
    assert ops.add_region(storage, {'points': ring, 'polarity': 'clear'})['status'] == 'ok'
    copper = union_all(roundtrip(app, storage, tmp_path).solid_geometry)
    assert copper.symmetric_difference(box(0, 0, 10, 10) - box(2, 2, 4, 4)).area < 1e-5


def test_arc_polygon_and_text(app, tmp_path):
    build_cubic_font(tmp_path)
    font = ParseFont(app)
    font.get_fonts_by_types([str(tmp_path)])
    target = ops.GerberStorage({}, app, font=font)
    for direction in ('cw', 'ccw'):
        ops.add_arc(target, {'center': [0, 0], 'radius': 1, 'width': 0.1,
                             'start': 0, 'stop': 180, 'direction': direction})
    lower, upper = target.apertures[10]['geometry']
    assert lower.geo['follow'].bounds[3] < 1e-6 and upper.geo['follow'].bounds[1] > -1e-6
    ops.add_polygon(target, {'points': [[0, 0], [1, 0], [1, 1]]})
    assert target.apertures[0]['geometry'][0].geo['follow'].is_ring
    result = ops.add_text(target, {'text': 'o', 'font': 'CubicTest', 'size': 100, 'position': [5, 6]})
    x, y, right, top = result['bounds']
    assert (right - x, top - y) == pytest.approx((60 * 25.4 / 72,) * 2, rel=1e-4)


@pytest.mark.parametrize('kind', ['R', 'O'])
def test_pad_matches_editor_on_empty_and_reopened_layer(app, tmp_path, kind):
    target = ops.GerberStorage({}, app)
    params = {'shape': kind, 'width': 2.54, 'height': 5.08, 'position': [25.4, 0]}
    ops.add_pad(target, params)
    aperture = target.apertures[10]
    editor = SimpleNamespace(app=app, storage_dict={10: dict(aperture, geometry=[])}, last_aperture_selected=10,
                             geometry_revision=0, history=SimpleNamespace(session=1), selected=[], units='MM')
    expected = pad_flash(editor, [25.4, 0])
    assert expected['solid'].equals(aperture['geometry'][0].geo['solid'])
    reopened = roundtrip(app, target.apertures, tmp_path)
    editor.storage_dict = {k: dict(a, geometry=[ops.DrawToolShape(g) for g in a['geometry']])
                           for k, a in reopened.tools.items()}
    expected = pad_flash(editor, [50.8, 0])
    ops.add_pad(ops.GerberStorage(editor.storage_dict, app),
                dict(params, units='inch', width=0.1, height=0.2, position=[2, 0]))
    actual = editor.storage_dict[10]['geometry'][-1].geo
    assert actual['follow'].equals(expected['follow'])
    assert actual['solid'].hausdorff_distance(expected['solid']) < 1e-6
