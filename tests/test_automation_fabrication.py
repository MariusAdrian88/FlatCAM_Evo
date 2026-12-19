import pytest
from shapely import Point, unary_union

from test_automation import real_app


def test_fabrication_outputs(real_app):
    from appMCP.Fabrication import dispatch
    from appMCP.Gerber import Client

    client = Client(real_app)
    collection = real_app.collection

    def create(tool, outname, **args):
        result = dispatch(client, 'flatcam_' + tool, dict(outname=outname, **args))
        assert result['status'] == 'ok', result
        assert result['created'] == [outname]
        obj = collection.get_by_name(outname)
        if obj.kind == 'gerber':
            assert obj.source_file
        return obj

    qr = create('qrcode', 'mark', data='[literal]', units='in', x=0, y=0, module_size=0.01)
    original = unary_union(qr.solid_geometry)
    assert original.bounds[2] - original.bounds[0] == pytest.approx(21 * 0.254)
    target = dict(names=['mark'], units='in', margin=0.1)
    inverse = create('invert_gerber', 'negative', **target)
    regions = create('noncopper_regions', 'spaces', **target)
    assert inverse.bounds()[0] == pytest.approx(original.bounds[0] - 2.54)
    assert unary_union(regions.tools[1]['solid_geometry']).area == pytest.approx(
        unary_union(inverse.solid_geometry).area)
    marked = create('fiducials', 'registration', names=['mark'], units='mm', diameter=1,
                    points=[[-5, 0], [20, 0]])
    assert marked.bounds()[0] == pytest.approx(-5.5)
    before = collection.get_list()
    for bad in (dict(outname='mark'), dict(units='mil'), dict(margin=True), dict(margin=float('inf')),
                dict(names=['spaces']), dict(names=['mark', 'negative']), dict(script='exit')):
        args = dict(target, outname='invalid') | bad
        assert dispatch(client, 'flatcam_invert_gerber', args)['status'] == 'error'
    assert collection.get_list() == before
    assert unary_union(qr.solid_geometry).equals(original)

    pads = dict(names=['registration'], units='mm')
    copper = unary_union(marked.solid_geometry)
    punched = create('punch_gerber', 'holes', **pads, diameter=0.1)
    assert not unary_union(punched.solid_geometry).covers(Point(-5, 0))
    filled = create('copper_thieving', 'fill', **pads, clearance=0.2, margin=1)
    assert unary_union(filled.solid_geometry).area > copper.area
    paste = create('solder_paste', 'paths', **pads, diameter=0.3, margin_percent=0)
    assert unary_union(paste.tools[1]['solid_geometry']).distance(Point(-5, 0)) < 0.001
    holes = create('two_sided_alignment', 'pins', **pads, diameter=1, offset=3, turn='L-R', failsafe=True)
    assert holes.source_file and len(next(iter(holes.tools.values()))['drills']) == 3
    crosses = create('markers', 'crosses', **pads, points=[[-3, 0]], thickness=0.15, half_length=2)
    assert unary_union(crosses.solid_geometry).covers(Point(-3, 1))
    drops = create('teardrops', 'drops', names=['crosses'], units='mm', curved=False)
    assert unary_union(drops.solid_geometry).area > unary_union(crosses.solid_geometry).area

    def spaced_pads(obj, app_obj):
        obj.solid_geometry = [Point(0, 0).buffer(1), Point(4.54, 0).buffer(1)]

    real_app.app_obj.new_object('gerber', 'spaced', spaced_pads, plot=False, autoselected=False)
    before = collection.get_list()
    gap = dispatch(client, 'flatcam_find_optimal', dict(names=['spaced'], units='in'))
    assert gap['minimum_gap'] == pytest.approx(0.1)
    assert 0 < gap['safe_diameter'] < gap['minimum_gap']
    assert collection.get_list() == before
    assert unary_union(marked.solid_geometry).equals(copper)
