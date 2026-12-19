from copy import deepcopy

import pytest

from appAutomation.Operations import OPERATIONS
from appEditors import grb_operations as ops
from test_automation import _pump_until, real_app


def test_native_apertures_and_track_edits():
    tools = {}
    created = OPERATIONS['add_aperture'](tools, dict(aperture=41, shape='C', diameter=0.02, units='in'))
    assert created['status'] == 'ok'
    assert tools[41]['size'] == pytest.approx(0.508)
    track = ops.add_track(tools, dict(points=[[0, 0], [3, 0]], width=0.508))['created'][0]
    assert len(tools[41]['geometry']) == 1
    for operation, params in [
            ('insert_vertex', dict(index=1, position=[1, 1])),
            ('edit_vertex', dict(index=1, position=[2, 1])),
            ('delete_vertex', dict(index=1)),
            ('replace_path', dict(points=[[0, 0], [1, 2], [3, 0]]))]:
        result = OPERATIONS[operation](tools, dict(id=track, **params))
        assert result['status'] == 'ok', result
        assert result['changed'] == [track]
    result = OPERATIONS['edit_aperture'](tools, dict(aperture=41, shape='C', diameter=1))
    assert result['status'] == 'ok', result
    shape, = tools[41]['geometry']
    assert shape.geo['follow'].coords[:] == [(0, 0), (1, 2), (3, 0)]
    assert shape.geo['solid'].bounds == pytest.approx([-0.5, -0.5, 3.5, 2.5], abs=0.005)
    assert ops.shape_id(shape) == track
    assert tools[41]['size'] == 1
    before = deepcopy(shape.geo)
    assert OPERATIONS['delete_vertex'](tools, dict(id=track, index=True))['status'] == 'error'
    assert OPERATIONS['replace_path'](tools, dict(id=track, points=[[0, 0], [0, 0]]))['status'] == 'error'
    assert shape.geo['solid'].equals(before['solid'])
    result = OPERATIONS['buffer_shape'](tools, dict(id=track, distance=0.2))
    assert result['status'] == 'ok', result
    assert result['changed'] == [track]
    assert next(t for t in tools.values() if shape in t['geometry'])['type'] == 'REG'
    assert shape.geo['solid'].bounds == pytest.approx([-0.7, -0.7, 3.7, 2.7], abs=0.01)
    assert OPERATIONS['edit_vertex'](tools, dict(id=track, index=0, position=[1, 1]))['status'] == 'error'


def test_aperture_edit_is_atomic_and_preserves_flashes():
    tools = {}
    for point in ([0, 0], [5, 0]):
        ops.add_pad(tools, dict(shape='R', position=point, width=2, height=1))
    key, = tools
    shapes = list(tools[key]['geometry'])
    identities = [ops.shape_id(s) for s in shapes]
    result = OPERATIONS['edit_aperture'](tools, dict(aperture=key, shape='R', width=3, height=2))
    assert result['status'] == 'ok', result
    assert result['changed'] == identities
    assert shapes[0].geo['solid'].bounds == pytest.approx([-1.5, -1, 1.5, 1])
    before = [deepcopy(s.geo) for s in shapes]
    # A moved vertex makes the second flash no longer a native aperture.
    from shapely import affinity
    shapes[1].geo['solid'] = affinity.rotate(shapes[1].geo['solid'], 20)
    result = OPERATIONS['edit_aperture'](tools, dict(aperture=key, shape='R', width=4, height=2))
    assert result['status'] == 'error'
    assert tools[key]['width'] == 3
    assert shapes[0].geo['solid'].equals(before[0]['solid'])
    assert OPERATIONS['add_aperture'](tools, dict(aperture=key, shape='C', diameter=1))['status'] == 'error'


@pytest.mark.parametrize('grouped', [True, False])
def test_gerber_feature_history_on_real_app(real_app, monkeypatch, tmp_path, grouped):
    app = real_app
    runner = app.automation
    monkeypatch.setattr(runner, 'mode', 'instant')
    monkeypatch.setattr(runner, 'grouped_undo', grouped)
    monkeypatch.setattr(runner, 'replay_permissions', dict(create=True, modify=True, remove_shape=True, capture=False))
    name = 'native_gerber_features_' + str(grouped)
    app.app_obj.new_gerber_object(name)
    app.collection.set_all_inactive()
    app.collection.set_active(name)
    app.on_editing_start()
    editor = app.grb_editor
    assert _pump_until(lambda: editor.load_ready and editor.history.pending is None)
    session = runner.begin(name)
    runner.record(session)
    request = dict(session=session, target=name, expected_revision=0, units='mm', operations=[
        dict(op='add_aperture', params=dict(aperture=42, shape='C', diameter=0.5)),
        dict(op='add_track', params=dict(points=[[0, 0], [3, 0]], width=0.5), **{'as': 'track'}),
        dict(op='insert_vertex', params=dict(id='track', index=1, position=[1, 2])),
        dict(op='edit_aperture', params=dict(aperture=42, shape='C', diameter=1)),
    ])
    try:
        results = runner.execute(session, request)
        assert len(results) == 4 and all(r['status'] == 'ok' for r in results), results
        path = tmp_path / 'gerber_features.json'
        runner.save_recording(path)
        runner.commit(session)
        shape, = editor.storage_dict[42]['geometry']
        identity = ops.shape_id(shape)
        assert shape.geo['follow'].coords[:] == [(0, 0), (1, 2), (3, 0)]
        assert editor.undo()
        if not grouped:
            assert editor.storage_dict[42]['size'] == 0.5
            assert editor.redo()
            assert editor.storage_dict[42]['size'] == 1
            for _ in range(4):
                assert editor.undo()
        assert 42 not in editor.storage_dict
        for _ in range(1 if grouped else 4):
            assert editor.redo()
        shape, = editor.storage_dict[42]['geometry']
        assert ops.shape_id(shape) == identity
        assert editor.storage_dict[42]['size'] == 1
        expected = shape.geo['solid'].wkb
        for _ in range(1 if grouped else 4):
            assert editor.undo()
        replayed = runner.replay(path, name)
        assert len(replayed) == 4 and all(r['status'] == 'ok' for r in replayed), replayed
        runner.commit(runner.session)
        assert editor.storage_dict[42]['geometry'][0].geo['solid'].wkb == expected
        assert editor.storage_dict[42]['size'] == 1
    finally:
        if runner.session:
            runner.rollback(runner.session)
        app.on_editing_finished(gerber_action='discard')
        assert _pump_until(lambda: app.call_source == 'app')
