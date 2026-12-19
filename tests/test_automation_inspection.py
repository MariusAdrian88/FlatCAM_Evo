import json
from types import SimpleNamespace

import pytest
from shapely import Point, box

from test_automation import real_app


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
