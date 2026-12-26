import json
from types import SimpleNamespace

import pytest
from shapely import Point, box

from test_automation import real_app


def test_offline_machining():
    from appMCP.Machining import dispatch

    def run(name, **args):
        return dispatch(None, 'flatcam_' + name, args)

    assert run('calculate_feeds_speeds', target='feed', units='mm', diameter=1, flutes=2,
               rpm=10000, chip_load=.02)['feed'] == 400
    assert run('calculate_v_depth', units='mm', tip_diameter=.1, tip_angle=90,
               tool_diameter=.5)['cut_depth'] == pytest.approx(-.2)
    with pytest.raises(ValueError):
        run('calculate_v_depth', units='mm', tip_diameter=.1, tip_angle=0, tool_diameter=.5)
    points = [[0, 0, 0], [1, 0, .1], [0, 1, .2], [1, 1, .3]]
    args = dict(units='mm', measurements=points, positions=[[.5, .5]], method='bilinear')
    assert run('levelling_offsets', **args)['offsets'] == pytest.approx([.15])
    with pytest.raises(ValueError):
        run('levelling_offsets', **dict(args, measurements=points[:-1]))
    with pytest.raises(ValueError):
        run('levelling_offsets', **dict(args, positions=[[2, 2]]))


def test_machining_project_queries(real_app):
    from appMCP.Machining import dispatch
    from test_milled_check import _job

    app = real_app
    app.app_obj.new_gerber_object('copper')
    copper = app.collection.get_by_name('copper')
    copper.solid_geometry = [box(0, 0, 2, 2)]
    client = SimpleNamespace(app=app, targets=lambda request: [copper], runner=SimpleNamespace(follow=False))
    with pytest.raises(ValueError, match='CNCJob'):
        dispatch(client, 'flatcam_milled_check', dict(names=['copper']))
    job = _job('G21\nG0 X-1 Y1 Z2\nG1 Z-0.1 F120\nG1 X3')
    client.targets = lambda request: [job, copper]
    check = dispatch(client, 'flatcam_milled_check', dict(names=['milling', 'copper'], margin=0))
    assert check['stats']['remaining_islands'] == 2
    assert check['total'] > 1 and 'next_offset' not in check
    pages = [dict(offset=0)]
    for _ in range(check['total']):
        page = dispatch(client, 'flatcam_milled_check', dict(names=['milling', 'copper'], margin=0, limit=1,
                                                           **pages[-1]))
        pages.append(dict(offset=page.get('next_offset')))
        assert page['items'] == [check['items'][len(pages) - 2]]
    assert 'next_offset' not in page
    with pytest.raises(PermissionError):
        dispatch(client, 'flatcam_open_3d_area', {})
    assert dispatch(client, 'flatcam_list_exclusion_zones', {})['items'] == []


def test_exclusion_approval_and_viewers(real_app, monkeypatch):
    from appMCP.Gerber import Client
    from appMCP.Machining import dispatch

    app = real_app
    client = Client(app)
    monkeypatch.setattr(client.runner, 'permissions', dict(inspect=True, modify=True))
    app.app_obj.new_geometry_object('paths')
    obj = app.collection.get_by_name('paths')
    obj.tools[1]['solid_geometry'] = [box(0, 0, 1, 1)]
    args = dict(names=['paths'], units='mm', polygon=[[2, 2], [4, 2], [4, 4], [2, 4]],
                strategy='around', overz=3)
    # only a removal asks
    monkeypatch.setattr(app.automation_tool, '_confirm_dialog', lambda text: False)
    with pytest.raises(ValueError):
        dispatch(client, 'flatcam_add_exclusion_zone', dict(args, polygon=[[0, 0], [1, 0], [1, 1]]))
    added = dispatch(client, 'flatcam_add_exclusion_zone', args)
    assert app.exc_areas.snapshot()[0]['shape'].equals(box(2, 2, 4, 4))
    with pytest.raises(PermissionError):
        dispatch(client, 'flatcam_delete_exclusion_zone', dict(idx=added['idx']))
    assert len(app.exc_areas.snapshot()) == 1
    monkeypatch.setattr(app.automation_tool, '_confirm_dialog', lambda text: True)
    dispatch(client, 'flatcam_delete_exclusion_zone', dict(idx=added['idx']))
    assert not app.exc_areas.snapshot()
    target = dict(names=['paths'], plugin='paint')
    client.project_action('flatcam_add_object_exclusion_zone', dict(target, units='mm', polygon=args['polygon']))
    assert obj.zones_of('paint')[0].equals(box(2, 2, 4, 4))
    client.project_action('flatcam_clear_object_exclusion_zones', target)
    assert not obj.zones_of('paint')

    def revoke(text):
        client.runner.permissions['modify'] = False
        return True

    added = dispatch(client, 'flatcam_add_exclusion_zone', args)
    monkeypatch.setattr(app.automation_tool, '_confirm_dialog', revoke)
    with pytest.raises(PermissionError):
        dispatch(client, 'flatcam_delete_exclusion_zone', dict(idx=added['idx']))
    assert len(app.exc_areas.snapshot()) == 1
    monkeypatch.setattr(client.runner, 'follow', False)
    with pytest.raises(PermissionError):
        dispatch(client, 'flatcam_view_geometry_3d', dict(names=['paths']))


def test_offline_levelled_copy(real_app, monkeypatch):
    from appMCP.Gerber import Client
    from appMCP.Machining import dispatch
    from appPlugins.ToolLevelling.Levelling import ToolLevelling

    app = real_app
    client = Client(app)
    monkeypatch.setattr(client.runner, 'permissions', dict(create=True, inspect=True))
    program = 'G21\nG90\nG0 X0 Y0 Z2\nG1 Z-0.2 F120\nG1 X1 Y1\nG0 Z2\n'

    def initialize(obj, app_obj):
        data = dict(tools_mill_offset_value=0, tools_mill_job_type=0, tools_mill_tool_shape=0)
        obj.tools = {1: dict(tooldia=.2, data=data, tool=1)}
        obj.used_tools = [1]
        obj.obj_options['type'] = 'Geometry'
        ToolLevelling._al_imported_result(obj, obj, {1: program})
        obj.regenerate_source()

    job = app.app_obj.new_object('cncjob', 'original', initialize, plot=False, autoselected=False)
    original = job.source_file
    args = dict(names=['original'], outname='corrected', units='mm', method='bilinear',
                measurements=[[0, 0, 0], [1, 0, .1], [0, 1, 0], [1, 1, .1]])
    workflow = client.call('workflow_execute', dict(steps=[dict(name='flatcam_level_cncjob', arguments=args)]))
    assert workflow['state'] == 'completed', workflow
    result = app.collection.get_by_name('corrected')
    assert 'Z-0.1' in result.source_file and result.source_file != original
    assert job.source_file == original and job.tools[1]['gcode'] == program
    with pytest.raises(ValueError):
        dispatch(client, 'flatcam_level_cncjob', dict(args, outname='original'))
    # the cut to X1 Y1 leaves this measured grid
    with pytest.raises(ValueError):
        dispatch(client, 'flatcam_level_cncjob', dict(args, outname='partial', measurements=[
            [0, 0, 0], [.5, 0, .1], [0, .5, 0], [.5, .5, .1]]))
    assert app.collection.get_by_name('partial') is None


def test_inspection(real_app):
    from appMCP.Inspection import dispatch

    app = real_app
    app.app_obj.new_geometry_object('islands')
    app.app_obj.new_gerber_object('mask')
    app.app_obj.new_excellon_object('bores')
    islands, mask, bores = [app.collection.get_by_name(n) for n in ('islands', 'mask', 'bores')]
    shapes = [box(0, 0, 2, 2), box(4, 0, 5, 1)]
    islands.tools[1]['solid_geometry'] = shapes
    mask.solid_geometry = [box(1, 0, 3, 2)]
    bores.tools = {1: dict(tooldia=1, drills=[Point(2, 1), Point(3, 1)], slots=[])}
    bores.create_geometry()

    def inspect(name, *objects, **args):
        client = SimpleNamespace(targets=lambda request: objects)
        result = dispatch(client, 'flatcam_' + name, args)
        json.dumps(result, allow_nan=False)
        return result

    assert inspect('measure_distance', start=[0, 0], end=[3, 4], units='mm')['distance'] == 5
    assert inspect('measure_angle', start=[0, 1], vertex=[0, 0], end=[1, 0], units='mm')['degrees'] == 90
    assert inspect('object_get_properties', islands)['items'][0]['kind'] == 'geometry'
    assert inspect('object_get_statistics', islands)['items'][0]['primitives'] == 2
    assert inspect('inspect_board', islands, mask)['bounds'] == [0, 0, 5, 2]
    assert inspect('measure_area', islands, units='in')['area'] == pytest.approx(5 / 25.4 ** 2)
    assert inspect('measure_length', islands)['length'] == 12
    assert inspect('inspect_connectivity', islands)['component_count'] == 2
    assert inspect('inspect_overlap', islands, mask)['area'] == 2
    assert inspect('inspect_difference', islands, mask)['area'] == 3
    assert inspect('measure_clearance', islands, mask)['clearance'] == 0
    assert inspect('check_drc', islands, mask, minimum=0.1)['violations'] == 1
    assert inspect('inspect_at', islands, point=[0, 0])['total'] == 1
    assert inspect('inspect_area', islands, bounds=[3, 0, 6, 2])['total'] == 1
    assert inspect('inspect_nearest', islands, point=[6, 1])['items'][0]['distance'] == 1
    assert inspect('inspect_holes', bores, limit=1)['truncated']
    assert inspect('check_drill_alignment', bores, mask)['violations'] == 1
    assert islands.tools[1]['solid_geometry'] == shapes
    with pytest.raises(ValueError):
        inspect('inspect_at', islands, point=[float('nan'), 1])
    with pytest.raises(ValueError):
        inspect('inspect_holes', bores, limit=0)
