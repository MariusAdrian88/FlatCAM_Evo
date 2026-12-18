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
from test_gerber_editor import grb_tool_editor_move_batch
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


@pytest.mark.parametrize('mode', ['manual_dark', 'manual_clear', 'apertures', 'native'])
def test_exposure_order_across_editor_and_operations(app, tmp_path, mode):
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
