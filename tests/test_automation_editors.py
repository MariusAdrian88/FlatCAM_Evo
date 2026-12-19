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
def test_native_editor_replacement_history(real_app, kind, grouped):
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
