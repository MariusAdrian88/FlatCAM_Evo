import pytest
from shapely import unary_union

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
