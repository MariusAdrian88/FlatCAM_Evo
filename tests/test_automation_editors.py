"""Native editor automation edits preserve geometry, feature data and history."""
from types import SimpleNamespace

import pytest

from appAutomation.EditorTargets import GeometryTarget, ExcellonTarget
from appEditors.grb_operations import shape_id
from test_automation import real_app  # noqa: F401


def target(kind):
    cls = GeometryTarget if kind == 'geometry' else ExcellonTarget
    storage = object.__new__(cls)
    storage.units = 'MM'
    storage.app = SimpleNamespace(options={})
    storage.editor = SimpleNamespace(app=storage.app, edited_obj=None)
    storage.apertures = {'geometry': {'geometry': []}} if kind == 'geometry' else {}
    storage.selected = []
    return storage


def run(storage, name, **params):
    return storage.operations[name](storage, dict(params, units='MM'))


def test_geometry_size_filters_resize_and_stamps():
    from math import pi

    storage = target('geometry')
    circle = run(storage, 'add_circle', center=[2, 3], radius=1)['created'][0]
    path = run(storage, 'add_path', points=[[0, 0], [3, 0]])['created'][0]
    rectangle = run(storage, 'add_rectangle', start=[10, 0], end=[12, 2])['created'][0]
    result = run(storage, 'select_by_size', ranges=dict(length=[2, 2 * pi]))
    assert set(result['selected']) == {circle, path}
    run(storage, 'resize_circles', ids=[circle, path], diameter=4)
    assert storage.selected[0].geo.bounds == pytest.approx((0, 1, 4, 5))
    assert shape_id(storage.selected[0]) == circle
    before = list(storage.apertures['geometry']['geometry'])
    with pytest.raises(ValueError):
        run(storage, 'resize_circles', ids=[rectangle], diameter=4)
    assert storage.apertures['geometry']['geometry'] == before
    result = run(storage, 'delete_by_size', ranges=dict(length=[2, 4]))
    assert result['deleted'] == [path]
    assert rectangle in [shape_id(shape) for shape in storage.apertures['geometry']['geometry']]
    stamped = run(storage, 'stamp_copies', id=circle, offsets=[[10, 0], [20, 0]])
    assert len(stamped['created']) == 2
    for shape, expected in zip(storage.apertures['geometry']['geometry'][-2:],
                               [(10, 1, 14, 5), (20, 1, 24, 5)]):
        assert shape.geo.bounds == pytest.approx(expected)
    with pytest.raises(ValueError):
        run(storage, 'select_by_size', ranges=dict(length=[4, 2]))
    before = list(storage.apertures['geometry']['geometry'])
    with pytest.raises(ValueError):
        run(storage, 'stamp_copies', id=circle, offsets=[[10, 0], [float('nan'), 0]])
    assert storage.apertures['geometry']['geometry'] == before


def test_geometry_polygonize_cut_and_retained_cutters():
    from shapely import Polygon

    storage = target('geometry')
    outline = run(storage, 'add_path', points=[[0, 0], [4, 0], [4, 4], [0, 4], [0, 0], [-1, 0]])[
        'created'][0]
    result = run(storage, 'polygonize', ids=[outline])
    assert result['deleted'] == [outline]
    shapes = storage.apertures['geometry']['geometry']
    polygon = next(shape for shape in shapes if isinstance(shape.geo, Polygon))
    assert polygon.geo.area == 16
    assert any(shape.geo.length == 1 for shape in shapes if not isinstance(shape.geo, Polygon))
    cutter = run(storage, 'add_rectangle', start=[1, 1], end=[3, 3])['created'][0]
    result = run(storage, 'subtract_keep', id=shape_id(polygon), against=[cutter])
    assert result['deleted'] == [shape_id(polygon)]
    polygon = shapes[-1]
    assert polygon.geo.area == 12 and len(polygon.geo.interiors) == 1
    path = run(storage, 'add_path', points=[[-1, 2], [5, 2]])['created'][0]
    result = run(storage, 'cut_path', id=path, against=[cutter])
    assert len(result['created']) == 2
    assert sum(shape.geo.length for shape in shapes if shape_id(shape) in result['created']) == 4
    assert cutter in [shape_id(shape) for shape in shapes]
    before = list(shapes)
    with pytest.raises(ValueError):
        run(storage, 'polygonize', ids=result['created'])
    with pytest.raises(ValueError):
        run(storage, 'cut_path', id=cutter, against=[cutter])
    assert shapes == before


def test_geometry_translated_eraser_and_text_outlines():
    from shapely import Polygon
    from appAutomation.EditorTargets import _geometry_shape

    storage = target('geometry')
    eraser = run(storage, 'add_rectangle', start=[0, 0], end=[2, 2])['created'][0]
    path = run(storage, 'add_path', points=[[9, 1], [13, 1]])['created'][0]
    result = run(storage, 'erase', ids=[eraser], offset=[10, 0])
    assert path in result['deleted'] and eraser not in result['deleted']
    assert len(result['created']) == 2
    assert sum(shape.geo.length for shape in storage.apertures['geometry']['geometry']
               if shape_id(shape) in result['created']) == pytest.approx(2, abs=1e-6)

    class Font:
        def font_to_geometry(self, text, font, style, size, units, x, y):
            return Polygon([(x, y), (x + 4, y), (x + 4, y + 4), (x, y + 4)],
                           [[(x + 1, y + 1), (x + 2, y + 1), (x + 2, y + 2), (x + 1, y + 2)]])

    storage.font = Font()
    result = run(storage, 'add_text', text='O', font='test', style='regular', size=12, position=[20, 0])
    outlines = [shape.geo for shape in storage.apertures['geometry']['geometry']
                if shape_id(shape) in result['created']]
    assert len(outlines) == 2
    assert sorted(Polygon(outline).area for outline in outlines) == [1, 16]
    solid = _geometry_shape(Polygon([(0, 0), (1, 0), (1, 1), (0, 1)]))
    storage.apertures['geometry']['geometry'].append(solid)
    selected = run(storage, 'select_by_size', ranges=dict(area=[1, 1], length=[3, 3]))
    assert shape_id(solid) in selected['selected']
    selected = storage.operations['select_by_size'](
        storage, dict(units='IN', ranges=dict(area=[0.9 / 25.4 ** 2, 1.1 / 25.4 ** 2])))
    assert selected['selected'] == [shape_id(solid)]


def test_geometry_native_text_recording_preflight(real_app):
    from appAutomation.Recorder import Recorder, prepare
    from appParsers.ParseFont import ParseFont

    parser = ParseFont(real_app)
    parser.get_fonts_by_types()
    font = next((name for name in ('Arial', 'DejaVu Sans', 'Liberation Sans') if name in parser.regular_f),
                next(iter(parser.regular_f)))
    storage = target('geometry')
    storage.app = real_app
    storage.font = parser
    recorder = Recorder(storage)
    params = dict(text='O', font=font, style='regular', size=12, position=[2, 3])
    result = run(storage, 'add_text', **params)
    assert len(result['created']) >= 2
    assert all(shape.geo.is_ring and shape.geo.is_valid for shape in storage.apertures['geometry']['geometry'])
    recorder.append('add_text', dict(params, units='MM'), result, False)
    baseline = target('geometry')
    baseline.app = real_app
    baseline.editor.app = real_app
    baseline.editor.units = 'MM'
    baseline.baseline = baseline.snapshot()
    items, _, _, _ = prepare(recorder.data, baseline.editor, lambda name: True, lambda: parser, adapter=baseline)
    assert items[0]['op'] == 'add_text'
    assert not baseline.apertures['geometry']['geometry']
    before = list(storage.apertures['geometry']['geometry'])
    with pytest.raises(ValueError):
        run(storage, 'add_text', **dict(params, font='nonexistent automation test font'))
    assert storage.apertures['geometry']['geometry'] == before


def test_geometry_primitives_vertices_and_array():
    storage = target('geometry')
    created = run(storage, 'add_rectangle', start=[0, 0], end=[4, 3])
    identity = created['created'][0]
    run(storage, 'select_shape', id=identity)
    run(storage, 'edit_vertex', id=identity, index=1, position=[5, 0])
    assert storage.selected[0].geo.bounds == (0, 0, 5, 3)
    assert shape_id(storage.selected[0]) == identity
    result = run(storage, 'array', id=identity, count=3, offset=[10, 0])
    assert len(result['created']) == 2
    assert len(storage.apertures['geometry']['geometry']) == 3
    circle = run(storage, 'add_circle', center=[0, 0], radius=2)
    assert circle['bounds'] == pytest.approx((-2, -2, 2, 2))
    before = list(storage.apertures['geometry']['geometry'])
    with pytest.raises(ValueError):
        run(storage, 'replace_path', id=identity, points=[[0, 0], [1, 1]])
    assert storage.apertures['geometry']['geometry'] == before


def test_geometry_arc_bend_split_join_and_selection():
    storage = target('geometry')
    arc = run(storage, 'add_arc', center=[0, 0], radius=2, start_angle=0,
              end_angle=90, direction='ccw')['created'][0]
    assert storage.apertures['geometry']['geometry'][0].geo.bounds == pytest.approx((0, 0, 2, 2))
    path = run(storage, 'add_path', points=[[0, 0], [4, 2]])['created'][0]
    run(storage, 'bend', id=path, index=0, mode=3)
    assert list(storage.apertures['geometry']['geometry'][1].geo.coords) == [(0, 0), (4, 0), (4, 2)]
    pieces = run(storage, 'split_path', id=path, position=[2, 0], tolerance=0)['created']
    assert len(pieces) == 2
    joined = run(storage, 'join_paths', ids=pieces, tolerance=0)['created'][0]
    run(storage, 'select_shape', id=joined)
    assert run(storage, 'invert_selection')['selected'] == [arc]
    before = list(storage.apertures['geometry']['geometry'])
    with pytest.raises(ValueError):
        run(storage, 'split_path', id=joined, position=[0, 0], tolerance=0)
    assert storage.apertures['geometry']['geometry'] == before


def test_geometry_boolean_preserves_area_and_holes(subtests):
    from shapely import Polygon

    for operation, area in [('union', 24), ('intersection', 8), ('difference', 8)]:
        with subtests.test(operation):
            storage = target('geometry')
            first = run(storage, 'add_rectangle', start=[0, 0], end=[4, 4])['created'][0]
            second = run(storage, 'add_rectangle', start=[2, 0], end=[6, 4])['created'][0]
            scratch = storage.detached()
            result = run(scratch, operation, ids=[first, second])
            assert result['deleted'] == [first, second]
            assert sum(shape.geo.area if isinstance(shape.geo, Polygon) else Polygon(shape.geo).area
                       for shape in scratch.apertures['geometry']['geometry']) == pytest.approx(area)
            assert len(storage.apertures['geometry']['geometry']) == 2
            inner = run(storage, 'add_rectangle', start=[1, 1], end=[3, 3])['created'][0]
            run(storage, 'difference', ids=[first, inner])
            polygon = storage.apertures['geometry']['geometry'][-1].geo
            assert polygon.area == 12 and len(polygon.interiors) == 1


def test_geometry_buffer_simplify_explode_and_invalid_join():
    storage = target('geometry')
    path = run(storage, 'add_path', points=[[0, 0], [1, 0.01], [2, 0]])['created'][0]
    run(storage, 'simplify', id=path, tolerance=0.1)
    assert len(storage.apertures['geometry']['geometry'][0].geo.coords) == 2
    buffered = run(storage, 'buffer', id=path, distance=1, join_style='round')
    assert buffered['created']
    assert storage.apertures['geometry']['geometry'][-1].geo.bounds == pytest.approx((-1, -1, 3, 1))
    rectangle = run(storage, 'add_rectangle', start=[0, 0], end=[2, 2])['created'][0]
    paths = run(storage, 'paint', id=rectangle, diameter=0.4, overlap=20, angle=0)
    assert len(paths['created']) >= 5
    for path in storage.selected:
        if shape_id(path) not in paths['created']:
            continue
        left, bottom, right, top = path.geo.bounds
        assert min(left, bottom) >= 0.2 and max(right, top) <= 1.8
    assert len(run(storage, 'explode', id=rectangle)['created']) == 4
    branch = [run(storage, 'add_path', points=points)['created'][0] for points in
              ([[0, 0], [1, 0]], [[1, 0], [2, 0]], [[1, 0], [1, 1]])]
    before = list(storage.apertures['geometry']['geometry'])
    with pytest.raises(ValueError):
        run(storage, 'join_paths', ids=branch, tolerance=0)
    assert storage.apertures['geometry']['geometry'] == before


def test_geometry_recording_preflight_does_not_change_baseline():
    from appAutomation.Recorder import Recorder, prepare

    storage = target('geometry')
    identity = run(storage, 'add_path', points=[[0, 0], [4, 2]])['created'][0]
    recorder = Recorder(storage)
    for name, params in [
            ('bend', dict(id=identity, index=0, mode=3)),
            ('simplify', dict(id=identity, tolerance=0.01)),
            ('split_path', dict(id=identity, position=[2, 0], tolerance=0))]:
        result = run(storage, name, **params)
        recorder.append(name, dict(params, units='MM'), result, False)
    baseline = target('geometry')
    run(baseline, 'add_path', points=[[0, 0], [4, 2]])
    baseline.baseline = baseline.snapshot()
    baseline.editor.units = 'MM'
    original = baseline.apertures['geometry']['geometry'][0]
    items, units, _, _ = prepare(recorder.data, baseline.editor, lambda name: True, None, adapter=baseline)
    assert [item['op'] for item in items] == ['bend', 'simplify', 'split_path']
    assert units == ['MM'] * 3
    assert baseline.apertures['geometry']['geometry'] == [original]
    assert list(original.geo.coords) == [(0, 0), (4, 2)]


@pytest.mark.parametrize('operation, params, points', [
    ('split_path', dict(position=[2, 0], tolerance=0), [[0, 0], [4, 0]]),
    ('array', dict(count=4, offset=[2, 0]), [[0, 0], [2, 0]]),
    ('explode', {}, [[0, 0], [2, 0], [4, 0], [6, 0]]),
])
def test_geometry_multiple_outputs_record_replay_and_truncate(operation, params, points):
    from copy import deepcopy
    from appAutomation.Operations import bind_outputs, resolve
    from appAutomation.Recorder import Recorder, prepare, references

    storage = target('geometry')
    identity = run(storage, 'add_path', points=points)['created'][0]
    recorder = Recorder(storage)

    def record(name, **arguments):
        result = run(storage, name, **arguments)
        recorder.append(name, dict(arguments, units='MM'), result, False)
        return result

    created = record(operation, id=identity, **params)['created']
    record('move_shape', id=created[-1], offset=[0, 1])
    record('move_shape', id=created[-1], offset=[0, -1])
    record('join_paths', ids=created, tolerance=0)
    recording = deepcopy(recorder.data)
    assert recording['operations'][0]['as'] == 'new0'
    assert recording['operations'][1]['params']['id'] == 'new0[%d]' % (len(created) - 1)
    assert recording['operations'][3]['params']['ids'] == [
        'new0', *['new0[%d]' % index for index in range(1, len(created))]]

    baseline = target('geometry')
    run(baseline, 'add_path', points=points)
    baseline.baseline = baseline.snapshot()
    baseline.editor.units = 'MM'
    before = [shape.geo.wkb for shape in baseline.apertures['geometry']['geometry']]
    items, units, _, _ = prepare(recording, baseline.editor, lambda name: True, None, adapter=baseline)
    assert [shape.geo.wkb for shape in baseline.apertures['geometry']['geometry']] == before
    aliases = references(baseline.apertures)
    for item, unit in zip(items, units):
        name, arguments, alias = resolve(item, aliases, unit, baseline.operations)
        result = baseline.operations[name](baseline, arguments)
        bind_outputs(aliases, alias, result)
    assert [shape.geo.wkb for shape in baseline.apertures['geometry']['geometry']] == [
        shape.geo.wkb for shape in storage.apertures['geometry']['geometry']]

    recorder.truncate(1)
    assert recorder.names[created[-1]] == 'new0[%d]' % (len(created) - 1)
    recorder.truncate(0)
    assert all(identity not in recorder.names for identity in created)

    invalid = deepcopy(recording)
    invalid['operations'][1]['params']['id'] = 'new0[999]'
    untouched = target('geometry')
    run(untouched, 'add_path', points=points)
    untouched.baseline = untouched.snapshot()
    untouched.editor.units = 'MM'
    before = [shape.geo.wkb for shape in untouched.apertures['geometry']['geometry']]
    with pytest.raises(ValueError):
        prepare(invalid, untouched.editor, lambda name: True, None, adapter=untouched)
    assert [shape.geo.wkb for shape in untouched.apertures['geometry']['geometry']] == before


def test_gerber_multiple_split_outputs_replay_with_ids():
    from appAutomation.Operations import OPERATIONS, bind_outputs, resolve
    from appAutomation.Recorder import Recorder, prepare, references
    from appEditors.grb_operations import GerberStorage

    app = SimpleNamespace(options={})

    def regions():
        storage = GerberStorage({}, app, 'MM')
        identities = [OPERATIONS['add_rectangle'](storage, dict(position=[x, 0], width=1, height=1))[
            'created'][0] for x in (0, 3, 6)]
        return storage, identities

    storage, identities = regions()
    recorder = Recorder(storage)

    def record(name, **arguments):
        result = OPERATIONS[name](storage, dict(arguments, units='MM'))
        assert result['status'] == 'ok', result
        recorder.append(name, dict(arguments, units='MM'), result, False)
        return result

    record('join_shapes', ids=identities)
    created = record('split_shape', id=identities[0])['created']
    assert len(created) == 2
    record('move_shape', id=created[1], offset=[0, 2])
    record('join_shapes', ids=[identities[0], *created])
    assert recorder.data['operations'][2]['params']['id'] == 'new1[1]'
    baseline, _ = regions()
    editor = SimpleNamespace(storage_dict=baseline.apertures, app=app, units='MM')
    before = [shape.geo['solid'].wkb for tool in baseline.apertures.values() for shape in tool['geometry']]
    items, units, _, _ = prepare(recorder.data, editor, lambda name: True, None)
    assert [shape.geo['solid'].wkb for tool in baseline.apertures.values() for shape in tool['geometry']] == before
    aliases = references(baseline.apertures)
    for item, unit in zip(items, units):
        name, arguments, alias = resolve(item, aliases, unit)
        result = OPERATIONS[name](baseline, arguments)
        assert result['status'] == 'ok', result
        bind_outputs(aliases, alias, result)
    expected, = [shape.geo['solid'] for tool in storage.apertures.values() for shape in tool['geometry']]
    actual, = [shape.geo['solid'] for tool in baseline.apertures.values() for shape in tool['geometry']]
    assert actual.equals(expected)


def test_excellon_circular_array_preserves_slot_direction():
    storage = target('excellon')
    run(storage, 'add_tool', diameter=1)
    slot = run(storage, 'add_slot', diameter=1, start=[2, 0], end=[4, 0])['created'][0]
    result = run(storage, 'circular_array', id=slot, count=4, origin=[0, 0], angle=90)
    assert len(result['created']) == 3
    assert [s.exc_slot for s in storage.apertures[1]['geometry']] == [
        ((2, 0), (4, 0)), ((0, 2), (0, 4)), ((-2, 0), (-4, 0)), ((0, -2), (0, -4))]


def test_excellon_native_edits_and_tools():
    from appEditors.appExcEditor import GENERATED_DRILLS, TO_ID

    storage = target('excellon')
    run(storage, 'add_tool', diameter=1)
    drill = run(storage, 'add_drill', diameter=1, position=[0, 0])['created'][0]
    slot = run(storage, 'add_slot', diameter=1, start=[2, 0], end=[5, 0])['created'][0]
    run(storage, 'select_shape', id=slot)
    setattr(storage.selected[0], GENERATED_DRILLS, True)
    setattr(storage.selected[0], TO_ID, 17)
    run(storage, 'move_shape', id=slot, offset=[1, 2])
    assert storage.selected[0].exc_slot == ((3, 2), (6, 2))
    assert getattr(storage.selected[0], GENERATED_DRILLS)
    assert getattr(storage.selected[0], TO_ID) == 17
    run(storage, 'edit_slot', id=slot, start=[3, 2], end=[8, 2])
    assert storage.selected[0].exc_slot == ((3, 2), (8, 2))
    run(storage, 'select_features', kind='drill')
    assert [shape_id(shape) for shape in storage.selected] == [drill]
    run(storage, 'select_shape', id=slot)
    run(storage, 'resize_feature', id=slot, diameter=2)
    assert shape_id(storage.selected[0]) == slot
    assert storage.selected[0] in storage.apertures[2]['geometry']
    run(storage, 'resize_tool', diameter=1, new_diameter=0.8)
    assert 1 not in storage.apertures
    assert shape_id(storage.apertures[0.8]['geometry'][0]) == drill
    run(storage, 'delete_shape', id=drill)
    assert not storage.apertures[0.8]['geometry']
    deleted = run(storage, 'delete_tool', diameter=2)
    assert deleted['deleted'] == [slot]
    assert not storage.selected


@pytest.mark.parametrize('kind', ['geometry', 'excellon'])
def test_native_transforms_and_detached_preflight(kind):
    storage = target(kind)
    if kind == 'geometry':
        identity = run(storage, 'add_path', points=[[0, 0], [2, 0]])['created'][0]
    else:
        run(storage, 'add_tool', diameter=1)
        identity = run(storage, 'add_drill', diameter=1, position=[2, 0])['created'][0]
    scratch = storage.detached()
    run(scratch, 'rotate', id=identity, origin=[0, 0], angle=90)
    run(scratch, 'mirror', id=identity, origin=[0, 0], axis='x')
    run(scratch, 'scale', id=identity, origin=[0, 0], factor=2)
    run(scratch, 'array', id=identity, count=3, offset=[2, 0])
    assert sum(len(tool['geometry']) for tool in storage.apertures.values()) == 1
    transformed = [shape for tool in scratch.apertures.values() for shape in tool['geometry']]
    assert len(transformed) == 3
    if kind == 'geometry':
        assert transformed[0].geo.bounds == pytest.approx((0, -4, 0, 0))
    else:
        assert transformed[0].geo.centroid.coords[0] == pytest.approx((0, -4))
        assert [shape.geo.centroid.x for shape in transformed] == pytest.approx([0, 2, 4])
        assert len(scratch.apertures[2]['geometry']) == 3


@pytest.mark.parametrize('kind', ['geometry', 'excellon'])
@pytest.mark.parametrize('grouped', [True, False])
def test_native_editor_replacement_history(real_app, kind, grouped, subtests):
    from PyQt6.QtTest import QTest

    app = real_app
    name = 'native_edits_%s_%s' % (kind, grouped)
    if kind == 'geometry':
        app.app_obj.new_geometry_object(name)
    else:
        app.app_obj.new_excellon_object(name)
    app.collection.set_active(name)
    app.on_editing_start()
    editor = app.geo_editor if kind == 'geometry' else app.exc_editor
    if kind == 'geometry':
        for _ in range(500):
            if not editor._history_worker_pending and editor._history_lock.acquire(blocking=False):
                editor._history_lock.release()
                break
            QTest.qWait(10)
        else:
            pytest.fail('Geometry load did not finish.')
    runner = app.automation
    runner.mode = 'instant'
    runner.grouped_undo = grouped
    runner.replay_permissions.update(create=True, modify=True, remove_shape=True)

    def batch(operations, units='MM'):
        results = runner.execute(runner.session, dict(session=runner.session, target=name,
                                 expected_revision=runner.revision, units=units, operations=operations))
        assert all(result['status'] == 'ok' for result in results), results
        return results

    def all_shapes():
        if kind == 'geometry':
            return list(editor.storage.get_objects())
        return [shape for store in editor.storage_dict.values() for shape in store.get_objects()]

    try:
        runner.begin(name)
        if kind == 'geometry':
            batch([dict(op='add_rectangle', params=dict(start=[0, 0], end=[4, 3]), **{'as': 'base'})])
        else:
            batch([dict(op='add_tool', params=dict(diameter=1.35)),
                   dict(op='add_slot', params=dict(diameter=1.35, start=[0, 0], end=[4, 0]), **{'as': 'base'})])
        runner.commit(runner.session)
        original = all_shapes()[0]
        original_bounds = original.geo.bounds
        identity = shape_id(original)
        runner.begin(name)
        batch([dict(op='select_shape', params=dict(id=identity)),
               dict(op='move_shape', params=dict(id=identity, offset=[1, 2]))], units='IN')
        assert editor.selected[0].geo.bounds[0] == pytest.approx(original_bounds[0] + 25.4)
        if kind == 'geometry':
            report = runner.query(runner.session, dict(op='diagnostics', session=runner.session, target=name,
                                                       expected_revision=runner.revision, units='mm'))
            assert report['issues']['invalid'] == 0
        assert runner.capture.capture_selection()['png']
        recording = runner.record(runner.session)
        runner.commit(runner.session)
        moved_bounds = all_shapes()[0].geo.bounds
        editor.undo()
        assert all_shapes()[0].geo.bounds == original_bounds
        assert all_shapes()[0] is original
        editor.redo()
        assert all_shapes()[0].geo.bounds == moved_bounds
        editor.undo()
        assert runner.replay(recording, name)[-1]['status'] == 'ok'
        assert all_shapes()[0].geo.bounds == moved_bounds
        runner.step_back()
        assert all_shapes()[0].geo.bounds == original_bounds
        runner.rollback(runner.session)
        assert all_shapes()[0] is original
        runner.begin(name)
        batch([dict(op='delete_shape', params=dict(id=identity))])
        assert not all_shapes()
        runner.commit(runner.session)
        editor.undo()
        assert all_shapes()[0] is original
        if kind == 'geometry' and grouped:
            runner.begin(name)
            batch([dict(op='array', params=dict(id=identity, count=3, offset=[10, 0]), **{'as': 'copies'}),
                   dict(op='move_shape', params=dict(id='copies[1]', offset=[0, 5]))])
            assert len(all_shapes()) == 3
            expected = [shape.geo.bounds for shape in all_shapes()]
            recording = runner.record(runner.session)
            runner.commit(runner.session)
            editor.undo()
            assert all_shapes() == [original]
            editor.redo()
            assert [shape.geo.bounds for shape in all_shapes()] == expected
            editor.undo()
            assert runner.replay(recording, name)[-1]['status'] == 'ok'
            assert [shape.geo.bounds for shape in all_shapes()] == expected
            runner.step_back()
            assert len(all_shapes()) == 3
            assert all_shapes()[-1].geo.bounds[1] == original_bounds[1]
            runner.step_back()
            assert all_shapes() == [original]
            runner.rollback(runner.session)
        if kind == 'excellon':
            assert len(editor.slot_points_edit[1.35]) == 1
            runner.begin(name)
            batch([dict(op='resize_tool', params=dict(diameter=1.35, new_diameter=2))])
            assert 1.35 not in editor.storage_dict and len(editor.slot_points_edit[2]) == 1
            runner.commit(runner.session)
            editor.undo()
            assert 1.35 in editor.storage_dict and 2 not in editor.storage_dict
            runner.begin(name)
            batch([dict(op='delete_tool', params=dict(diameter=1.35))])
            assert 1.35 not in editor.storage_dict
            runner.rollback(runner.session)
            assert all_shapes()[0] is original
    finally:
        if runner.session:
            runner.rollback(runner.session)
        app.on_editing_final_action()
        app.qapp.processEvents()
    if kind == 'geometry' and grouped:
        _check_removed_object(app, subtests)


def _check_removed_object(app, subtests):
    """The edited object is deleted while its editor is open: every way out ends the session and the editor."""
    from PyQt6.QtTest import QTest

    from appMCP.Gerber import Client
    from test_automation import example

    runner = app.automation
    runner.mode = 'instant'
    runner.permissions.update(inspect=True, create=True)
    pad = example('')['operations'][0]
    kinds = dict(gerber=pad, geometry=dict(op='add_rectangle', params=dict(start=[0, 0], end=[4, 3])),
                 excellon=dict(op='add_tool', params=dict(diameter=1.5)))

    def pump(client, response):
        for _ in range(500):
            if response is not None:
                return response
            QTest.qWait(10)
            response = client.progress()
        pytest.fail('Editor did not complete')

    def call(client, tool, **args):
        return pump(client, client.call(tool, args))

    def create(kind, name):
        getattr(app.app_obj, 'new_%s_object' % kind)(name)
        for _ in range(500):
            if app.collection.get_by_name(name) is not None:
                return
            QTest.qWait(10)
        pytest.fail('No object')

    def closed():
        for _ in range(500):
            if app.call_source == 'app':
                return True
            QTest.qWait(10)
        return False

    def start(kind, name, edit=True, commit=False):
        """A client with the editor that it opened, 1 change in its session, committed or not."""
        create(kind, name)
        client = Client(app)
        session = call(client, 'automation_begin', target=name)['session']
        scope = dict(session=session, target=name, units='mm', expected_revision=0)
        if edit:
            done = call(client, 'automation_execute_batch', operations=[kinds[kind]], **scope)
            assert done['status'] == 'ok', done
            scope['expected_revision'] = done['revision']
        if commit:
            call(client, 'automation_commit', **scope)
        return client, scope

    def check_finished(client, result, name):
        assert result['status'] == 'ok' and result['editor_open'] is False
        assert result['message'] == 'The edited object no longer exists, so nothing was saved.'
        assert result['next'] == 'Call flatcam_list_objects.'
        assert app.call_source == 'app' and not runner.session
        assert app.collection.get_by_name(name) is None

    def discard():
        if runner.session:
            runner.rollback(runner.session)
        if app.call_source != 'app':
            app.on_editing_finished(gerber_action='discard', editor_action='discard')
        assert closed()
        # the queued end of the last exit must not close the next editor
        QTest.qWait(200)

    for kind in kinds:
        finish = kind + '_finish_edit'
        for state in ('open session', 'committed', 'cancelled session'):
            with subtests.test('the client finishes', kind=kind, state=state):
                name = 'gone_%s_%s' % (kind, state.split()[0])
                try:
                    client, scope = start(kind, name, commit=state == 'committed')
                    if state == 'cancelled session':
                        call(client, 'automation_commit', **scope)
                        second = call(client, 'automation_begin', target=name)
                        scope.update(session=second['session'], expected_revision=0)
                        call(client, kind + '_cancel_edit', **scope)
                    app.collection.delete_by_name(name)
                    check_finished(client, call(client, finish, **scope), name)
                finally:
                    discard()
        with subtests.test('the client cancels', kind=kind):
            name = 'gone_%s_cancel' % kind
            try:
                client, scope = start(kind, name)
                app.collection.delete_by_name(name)
                check_finished(client, call(client, kind + '_cancel_edit', **scope), name)
            finally:
                discard()

    with subtests.test('another client is refused'):
        try:
            client, scope = start('gerber', 'gone_other')
            app.collection.delete_by_name('gone_other')
            with pytest.raises((ValueError, PermissionError)):
                Client(app).call('gerber_finish_edit', scope)
            assert app.call_source == 'grb_editor' and runner.session
        finally:
            discard()

    for kind in kinds:
        with subtests.test('an editor of the user stays with the user', kind=kind):
            name = 'gone_user_' + kind
            try:
                create(kind, name)
                app.collection.set_all_inactive()
                app.collection.set_active(name)
                app.on_editing_start()
                QTest.qWait(200)
                assert app.call_source != 'app'
                client = Client(app)
                session = call(client, 'automation_begin', target=name)['session']
                app.collection.delete_by_name(name)
                with pytest.raises((ValueError, PermissionError)):
                    call(client, kind + '_finish_edit', session=session, target=name, units='mm', expected_revision=0)
                assert app.call_source != 'app'
            finally:
                discard()

        for way in ('rollback', 'cancel', 'disconnect'):
            with subtests.test('the session ends without an error', kind=kind, way=way):
                name = 'gone_%s_%s' % (kind, way)
                try:
                    client, scope = start(kind, name)
                    app.collection.delete_by_name(name)
                    if way == 'disconnect':
                        client.close()
                        runner.cancel()
                    elif way == 'rollback':
                        runner.rollback(runner.session)
                    else:
                        runner.cancel()
                    assert not runner.session and not runner.external
                finally:
                    discard()
