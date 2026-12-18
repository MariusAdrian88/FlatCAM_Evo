from types import SimpleNamespace

import pytest
from shapely import union_all
from shapely.geometry import box

from appEditors import grb_operations as ops
from appEditors.appGerberEditor import AppGerberEditor, MoveEditorGrb, pad_flash
from appHandlers.appIO import appIO
from appObjects.GerberObject import GerberObject
from appParsers.ParseFont import ParseFont
from test_font_parser import build_cubic_font
from test_gerber_editor import grb_tool_editor_move_batch
from tests.helpers_objects import _headless_qt, app, export_gerber_text, reparse_gerber


def roundtrip(app, storage, tmp_path):
    app.f_handlers = appIO(app)
    source = GerberObject('source', app)
    editor = SimpleNamespace(app=app, gerber_obj=source, native_load=True, gerber_obj_options=source.obj_options)
    edited = GerberObject('edited', app)
    AppGerberEditor._fill_edited_gerber(editor, edited, app, 'edited', storage)
    return reparse_gerber(app, export_gerber_text(app, edited), tmp_path)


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
