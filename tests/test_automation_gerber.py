from copy import deepcopy

import pytest
from shapely.geometry import Point

from appAutomation.Operations import OPERATIONS
from appEditors import grb_operations as ops
from test_automation import _pump_until, real_app


def test_scale_simplify_and_unused_apertures():
    tools = {}
    identity = ops.add_rectangle(tools, dict(position=[1, 1], width=2, height=1))['created'][0]
    result = OPERATIONS['scale'](tools, dict(id=identity, xfactor=2, yfactor=3, origin=[0, 0]))
    assert result['status'] == 'ok', result
    shape = next(s for t in tools.values() for s in t['geometry'])
    assert shape.geo['solid'].bounds == pytest.approx([2, 3, 6, 6])
    before = shape.geo['solid'].wkb
    assert OPERATIONS['scale'](tools, dict(id=identity, xfactor=0, yfactor=1,
                                         origin=[0, 0]))['status'] == 'error'
    assert shape.geo['solid'].wkb == before
    result = OPERATIONS['simplify'](tools, dict(id=identity, tolerance=0.01))
    assert result['status'] == 'ok' and result['changed'] == [identity]
    assert shape.geo['solid'].equals(shape.geo['solid'].envelope)
    ops.add_aperture(tools, dict(aperture=41, shape='C', diameter=1))
    result = OPERATIONS['delete_unused_apertures'](tools, {})
    assert result['status'] == 'ok' and result['deleted_apertures'] == [41]
    assert len(tools) == 1 and shape in next(iter(tools.values()))['geometry']


@pytest.mark.parametrize('angle, expected', [
    (90, [(0, 0), (3, 0), (3, 2)]),
    (45, [(0, 0), (1, 0), (3, 2)]),
])
def test_native_elbows(angle, expected):
    tools = {}
    result = OPERATIONS['add_elbow'](tools, dict(start=[0, 0], end=[3, 2], width=0.4,
                                                angle=angle, lead='x'))
    assert result['status'] == 'ok', result
    shape, = next(iter(tools.values()))['geometry']
    assert list(shape.geo['follow'].coords) == expected
    assert shape.geo['solid'].is_valid and shape.geo['solid'].area > 0
    assert OPERATIONS['add_elbow'](tools, dict(start=[0, 0], end=[0, 0], width=0.4,
                                              angle=angle, lead='x'))['status'] == 'error'


def test_join_split_regions_and_size_selection():
    tools = {}
    first = ops.add_rectangle(tools, dict(position=[0, 0], width=1, height=1))['created'][0]
    second = ops.add_rectangle(tools, dict(position=[3, 0], width=2, height=1))['created'][0]
    result = OPERATIONS['select_by_size'](tools, dict(metric='area', minimum=1.5, maximum=3))
    assert result['status'] == 'ok' and result['selected'] == [second]
    result = OPERATIONS['join_shapes'](tools, dict(ids=[first, second]))
    assert result['status'] == 'ok' and result['deleted'] == [second]
    shape, = next(iter(tools.values()))['geometry']
    assert shape.geo['solid'].area == pytest.approx(3)
    assert shape.geo['solid'].geom_type == 'MultiPolygon'
    result = OPERATIONS['split_shape'](tools, dict(id=first))
    assert result['status'] == 'ok' and result['changed'] == [first]
    assert len(result['created']) == 1
    assert sorted(s.geo['solid'].area for s in next(iter(tools.values()))['geometry']) == [1, 2]
    before = [s.geo['solid'].wkb for s in next(iter(tools.values()))['geometry']]
    assert OPERATIONS['join_shapes'](tools, dict(ids=[first, 'missing']))['status'] == 'error'
    assert [s.geo['solid'].wkb for s in next(iter(tools.values()))['geometry']] == before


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


@pytest.mark.parametrize('inventory', [False, True])
def test_region_tools_replay_on_real_app(real_app, monkeypatch, tmp_path, inventory):
    app = real_app
    runner = app.automation
    monkeypatch.setattr(runner, 'mode', 'instant')
    monkeypatch.setattr(runner, 'grouped_undo', True)
    monkeypatch.setattr(runner, 'replay_permissions', dict(
        create=True, modify=True, remove_shape=True, capture=False))
    name = 'native_region_tools_' + str(inventory)
    app.app_obj.new_gerber_object(name)
    app.collection.set_all_inactive()
    app.collection.set_active(name)
    app.on_editing_start()
    editor = app.grb_editor
    assert _pump_until(lambda: editor.load_ready and editor.history.pending is None)
    session = runner.begin(name)
    runner.record(session)
    items = [
        dict(op='add_rectangle', params=dict(position=[0, 0], width=1, height=1), **{'as': 'a'}),
        dict(op='add_rectangle', params=dict(position=[3, 0], width=1, height=1), **{'as': 'b'}),
        dict(op='join_shapes', params=dict(ids=['a', 'b'])),
        dict(op='split_shape', params=dict(id='a')),
        dict(op='scale', params=dict(id='a', xfactor=2, yfactor=2, origin=[0, 0])),
        dict(op='simplify', params=dict(id='a', tolerance=0.01)),
        dict(op='add_elbow', params=dict(start=[0, 5], end=[3, 7], width=0.4, angle=45, lead='x'),
             **{'as': 'elbow'}),
        dict(op='add_aperture', params=dict(aperture=41, shape='C', diameter=1)),
        dict(op='delete_unused_apertures', params={}),
        dict(op='select_by_size', params=dict(metric='area', minimum=0, maximum=100)),
    ]
    if inventory:
        items = [
            dict(op='add_rectangle', params=dict(position=[0, 0], width=2, height=1), **{'as': 'a'}),
            dict(op='drawn_pads_to_flashes', params=dict(ids=['a'], tolerance=0.001)),
            dict(op='stretch', params=dict(bounds=[0, 0, 2, 1], offset=[1, 0])),
            dict(op='polygonize', params=dict(ids=['a'])),
            dict(op='erase', params=dict(ids=['a'], points=[[1, 0], [2, 0], [2, 1], [1, 1], [1, 0]])),
            dict(op='delete_marked_polygons', params=dict(ids=['a'])),
            dict(op='add_semidisc', params=dict(center=[0, 4], radius=1, start=0, stop=180, direction='ccw')),
            dict(op='add_pad', params=dict(shape='C', position=[6, 0], diameter=2.004), **{'as': 'round'}),
            dict(op='add_track', params=dict(points=[[6, 0], [10, 0]], width=0.4)),
            dict(op='snowman_fillets', params=dict(ids=['round'], size_percent=50, position_percent=0)),
            dict(op='round_sizes', params=dict(decimals=2)),
            dict(op='clip', params=dict(bounds=[8, -1, 9, 1])),
            dict(op='clip_replace_pad', params=dict(bounds=[8, -1, 9, 1])),
            dict(op='add_aperture', params=dict(aperture=41, shape='C', diameter=2)),
            dict(op='merge_duplicate_apertures', params={}),
            dict(op='renumber_apertures', params=dict(start=30)),
        ]
    try:
        results = runner.execute(session, dict(session=session, target=name, expected_revision=0,
                                               units='mm', operations=items))
        assert len(results) == len(items) and all(r['status'] == 'ok' for r in results), results
        path = tmp_path / 'region_tools.json'
        runner.save_recording(path)
        runner.commit(session)
        expected = sorted(s.geo['solid'].wkb for t in editor.storage_dict.values() for s in t['geometry'])
        assert len(expected) == (6 if inventory else 3) and 41 not in editor.storage_dict
        assert editor.undo()
        assert not any(t['geometry'] for t in editor.storage_dict.values())
        replayed = runner.replay(path, name)
        assert len(replayed) == len(items) and all(r['status'] == 'ok' for r in replayed), replayed
        runner.commit(runner.session)
        assert sorted(s.geo['solid'].wkb for t in editor.storage_dict.values()
                      for s in t['geometry']) == expected
    finally:
        if runner.session:
            runner.rollback(runner.session)
        app.on_editing_finished(gerber_action='discard')
        assert _pump_until(lambda: app.call_source == 'app')


def test_clip_stretch_and_replace_pad():
    tools = {}
    identity = ops.add_track(tools, dict(points=[[-2, 0], [2, 0]], width=0.4))['created'][0]
    result = OPERATIONS['clip'](tools, dict(bounds=[-1, -1, 1, 1]))
    assert result['status'] == 'ok', result
    assert len(result['created']) == 2 and result['changed'] == [identity]
    shapes = [s for t in tools.values() for s in t['geometry']]
    assert len(shapes) == 3 and sum(s.geo['follow'].length for s in shapes) == pytest.approx(4)
    assert len(result['selected']) == 1
    before = [s.geo['solid'].wkb for s in shapes]
    assert OPERATIONS['stretch'](tools, dict(bounds=[1.9, -0.1, 2.1, 0.1],
                                           offset=[-1, 0]))['status'] == 'error'
    assert [s.geo['solid'].wkb for s in shapes] == before
    result = OPERATIONS['stretch'](tools, dict(bounds=[1.9, -0.1, 2.1, 0.1], offset=[1, 1]))
    assert result['status'] == 'ok', result
    assert any(list(s.geo['follow'].coords)[-1] == (3, 1) for s in shapes)
    before = [(ops.shape_id(s), s.geo['solid'].wkb) for s in shapes]
    assert OPERATIONS['stretch'](tools, dict(bounds=[-3, -1, 4, 2], offset=[0, 0]))['status'] == 'error'
    assert [(ops.shape_id(s), s.geo['solid'].wkb) for s in shapes] == before
    result = OPERATIONS['clip_replace_pad'](tools, dict(bounds=[-1, -1, 1, 1]))
    assert result['status'] == 'ok' and result['deleted']
    pad = next(s for t in tools.values() for s in t['geometry']
               if isinstance(s.geo['follow'], Point))
    assert pad.geo['solid'].bounds == pytest.approx([-1, -1, 1, 1])


def test_region_conversion_erase_and_marked_deletion():
    tools = {}
    identity = ops.add_rectangle(tools, dict(position=[0, 0], width=2, height=1))['created'][0]
    triangle = ops.add_polygon(tools, dict(points=[[4, 0], [5, 0], [4, 1]]))['created'][0]
    before = deepcopy(tools)
    result = OPERATIONS['drawn_pads_to_flashes'](tools, dict(ids=[identity, triangle], tolerance=0.001))
    assert result['status'] == 'error'
    assert list(tools) == list(before)
    assert all(t['type'] == 'REG' for t in tools.values())
    assert ops.delete_shape(tools, dict(id=triangle))['status'] == 'ok'
    result = OPERATIONS['drawn_pads_to_flashes'](tools, dict(ids=[identity], tolerance=0.001))
    assert result['status'] == 'ok' and result['changed'] == [identity]
    assert next(t for t in tools.values() if t['geometry'])['type'] == 'R'
    result = OPERATIONS['polygonize'](tools, dict(ids=[identity]))
    assert result['status'] == 'ok' and result['changed'] == [identity]
    shape = next(s for t in tools.values() for s in t['geometry'])
    result = OPERATIONS['erase'](tools, dict(ids=[identity],
                                           points=[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]))
    assert result['status'] == 'ok' and shape.geo['solid'].area == pytest.approx(1)
    result = OPERATIONS['delete_marked_polygons'](tools, dict(ids=[identity]))
    assert result['status'] == 'ok' and result['deleted'] == [identity]
    assert not any(t['geometry'] for t in tools.values())
    identity = ops.add_rectangle(tools, dict(position=[0, 0], width=1, height=1))['created'][0]
    result = OPERATIONS['erase'](tools, dict(ids=[identity],
                                           points=[[-1, -1], [2, -1], [2, 2], [-1, 2], [-1, -1]]))
    assert result['status'] == 'ok' and result['deleted'] == [identity]


def test_aperture_maintenance_and_semidisc_snowman():
    tools = {}
    pad = ops.add_pad(tools, dict(shape='C', position=[0, 0], diameter=2.004))['created'][0]
    ops.add_track(tools, dict(points=[[0, 0], [4, 0]], width=0.4))
    result = OPERATIONS['snowman_fillets'](tools, dict(ids=[pad], size_percent=50, position_percent=0))
    assert result['status'] == 'ok' and len(result['created']) == 1
    result = OPERATIONS['round_sizes'](tools, dict(decimals=2))
    assert result['status'] == 'ok', result
    assert any(t['size'] == 2 for t in tools.values())
    code = max(tools) + 1
    ops.add_aperture(tools, dict(aperture=code, shape='C', diameter=2))
    source = next(t for k, t in tools.items() if k != code and t['size'] == 2)
    tools[code]['geometry'].append(source['geometry'].pop())
    result = OPERATIONS['merge_duplicate_apertures'](tools, {})
    assert result['status'] == 'ok' and code in result['merged_apertures']
    assert result['changed'] == [pad]
    result = OPERATIONS['renumber_apertures'](tools, dict(start=30))
    assert result['status'] == 'ok' and min(tools) == 30
    assert pad in result['changed']
    result = OPERATIONS['add_semidisc'](tools, dict(center=[0, 4], radius=1, start=0, stop=180,
                                                 direction='ccw'))
    assert result['status'] == 'ok', result
    shape = next(s for t in tools.values() for s in t['geometry']
                 if ops.shape_id(s) == result['created'][0])
    assert shape.geo['solid'].area == pytest.approx(3.14159 / 2, rel=0.01)


def test_bend_and_join_open_tracks():
    tools = {}
    first = ops.add_track(tools, dict(points=[[0, 0], [1, 0], [2, 0], [2, 2]], width=0.4))['created'][0]
    shape = next(s for t in tools.values() for s in t['geometry'])
    result = OPERATIONS['bend'](tools, dict(id=first, index=2, position=[3, 1]))
    assert result['status'] == 'ok' and result['changed'] == [first]
    assert list(shape.geo['follow'].coords) == [(0, 0), (1.5, 0.5), (3, 1), (2, 2)]
    second = ops.add_track(tools, dict(points=[[2, 2], [4, 2]], width=0.4))['created'][0]
    result = OPERATIONS['bend'](tools, dict(id=first, index=3, position=[2, 3]))
    assert result['status'] == 'ok' and result['changed'] == [first, second]
    assert list(shape.geo['follow'].coords)[-1] == (2, 3)
    before = shape.geo['solid'].union(next(s.geo['solid'] for t in tools.values()
                                         for s in t['geometry'] if ops.shape_id(s) == second))
    result = OPERATIONS['join_paths'](tools, dict(ids=[first, second]))
    assert result['status'] == 'ok', result
    assert result['deleted'] == [first, second] and len(result['created']) == 1
    shape, = next(t for t in tools.values() if t['geometry'])['geometry']
    assert shape.geo['solid'].equals(before) and shape.geo['follow'].is_simple
    third = ops.add_track(tools, dict(points=[[1.5, 0.5], [1.5, 3]], width=0.4))['created'][0]
    before = shape.geo['solid'].wkb
    assert OPERATIONS['join_paths'](tools, dict(ids=[ops.shape_id(shape), third]))['status'] == 'error'
    assert OPERATIONS['bend'](tools, dict(id=ops.shape_id(shape), index=2, position=[3.2, 1.2]))['status'] == 'error'
    assert shape.geo['solid'].wkb == before


def test_difference_keep_and_invert_selection():
    tools = {}
    target = ops.add_rectangle(tools, dict(position=[0, 0], width=2, height=2))['created'][0]
    cutter = ops.add_rectangle(tools, dict(position=[1, 0], width=2, height=2))['created'][0]
    shape, cut = next(iter(tools.values()))['geometry']
    before = cut.geo['solid'].wkb
    result = OPERATIONS['difference_keep'](tools, dict(ids=[target, cutter]))
    assert result['status'] == 'ok' and result['changed'] == [target] and not result['deleted']
    assert shape.geo['solid'].area == pytest.approx(2) and cut.geo['solid'].wkb == before
    result = OPERATIONS['invert_selection'](tools, dict(ids=[target]))
    assert result['status'] == 'ok' and result['selected'] == [cutter]
    assert OPERATIONS['invert_selection'](tools, dict(ids=['missing']))['status'] == 'error'
    assert len(OPERATIONS['invert_selection'](tools, dict(ids=[]))['selected']) == 2
    result = OPERATIONS['difference_keep'](tools, dict(ids=[target, target]))
    assert result['status'] == 'error' and shape.geo['solid'].area == pytest.approx(2)
    larger = ops.add_rectangle(tools, dict(position=[-1, -1], width=5, height=5))['created'][0]
    result = OPERATIONS['difference_keep'](tools, dict(ids=[target, larger]))
    assert result['status'] == 'ok' and result['deleted'] == [target]
    assert cut.geo['solid'].wkb == before


def test_snap_and_transcode_aperture():
    tools = {}
    pad = ops.add_pad(tools, dict(shape='C', position=[0.24, 0.26], diameter=0.4))['created'][0]
    track = ops.add_track(tools, dict(points=[[0.24, 0.26], [2.26, 1.24]], width=0.4))['created'][0]
    result = OPERATIONS['snap_to_grid'](tools, dict(ids=[pad, track], grid_x=0.5, grid_y=0.5))
    assert result['status'] == 'ok', result
    flash, stroke = next(iter(tools.values()))['geometry']
    assert flash.geo['follow'].coords[:] == [(0, 0.5)]
    assert stroke.geo['follow'].coords[:] == [(0, 0.5), (2.5, 1)]
    before = [s.geo['solid'].wkb for s in (flash, stroke)]
    assert OPERATIONS['snap_to_grid'](tools, dict(ids=[pad, track], grid_x=100, grid_y=100))['status'] == 'error'
    assert [s.geo['solid'].wkb for s in (flash, stroke)] == before
    ops.add_aperture(tools, dict(aperture=42, shape='R', width=1, height=0.5))
    result = OPERATIONS['transcode_aperture'](tools, dict(ids=[pad, track], aperture=42))
    assert result['status'] == 'error' and not tools[42]['geometry']
    assert [s.geo['solid'].wkb for s in (flash, stroke)] == before
    for code in (40, 41):
        ops.add_aperture(tools, dict(aperture=code, shape='C', diameter=0.8))
    result = OPERATIONS['transcode_aperture'](tools, dict(ids=[pad, track], aperture=41))
    assert result['status'] == 'ok' and result['changed'] == [pad, track]
    assert tools[41]['geometry'] == [flash, stroke] and not tools[40]['geometry']
    assert flash.geo['solid'].bounds == pytest.approx([-0.4, 0.1, 0.4, 0.9], abs=0.005)
    assert stroke.geo['follow'].coords[:] == [(0, 0.5), (2.5, 1)]
    ops.add_aperture(tools, dict(aperture=43, shape='C', diameter=0.8))
    result = OPERATIONS['transcode_aperture'](tools, dict(ids=[pad, track], aperture=43))
    assert result['status'] == 'ok' and tools[43]['geometry'] == [flash, stroke]
    assert not tools[40]['geometry'] and not tools[41]['geometry']
