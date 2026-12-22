import math

import pytest
from shapely.ops import unary_union

from appParsers.ParseIPC2581 import IPC2581ParseError, IPC2581Parser


NS = 'http://webstds.ipc.org/2581'


def doc(features='', function='CONDUCTOR', polarity='POSITIVE', units='MILLIMETER', revision='C', dictionaries='',
        layers='', profile='', steps_extra='', layer_features=None):
    """A minimal IPC-2581 board: the layer 'L1' with the given LayerFeature content."""
    if layer_features is None:
        layer_features = '<LayerFeature layerRef="L1">%s</LayerFeature>' % features
    return ('<?xml version="1.0" encoding="UTF-8"?><IPC-2581 revision="%s" xmlns="%s"><Content roleRef="Owner">'
            '<StepRef name="S"/>%s</Content><Ecad name="D"><CadHeader units="%s"/><CadData>'
            '<Layer name="L1" layerFunction="%s" polarity="%s" side="TOP"/>%s'
            '<Step name="S" type="BOARD"><Datum x="0" y="0"/>%s%s%s</Step></CadData></Ecad></IPC-2581>'
            % (revision, NS, dictionaries, units, function, polarity, layers, profile, layer_features, steps_extra))


def parse(xml, **kwargs):
    return IPC2581Parser(circle_steps=64).parse_bytes(xml.encode('utf-8'), **kwargs)


def layer_geometry(parsed, name='L1'):
    return unary_union(parsed.layers[name]['solid_geometry'])


def pad(shape, at=(0, 0), xform=''):
    return '<Set><Pad>%s<Location x="%s" y="%s"/>%s</Pad></Set>' % (xform, at[0], at[1], shape)


def test_board_import_has_copper_profile_and_holes():
    profile = ('<Profile><Polygon><PolyBegin x="0" y="0"/><PolyStepSegment x="20" y="0"/>'
               '<PolyStepSegment x="20" y="10"/><PolyStepSegment x="0" y="10"/><PolyStepSegment x="0" y="0"/>'
               '</Polygon><Cutout><PolyBegin x="2" y="2"/><PolyStepSegment x="4" y="2"/>'
               '<PolyStepSegment x="4" y="4"/><PolyStepSegment x="2" y="4"/><PolyStepSegment x="2" y="2"/>'
               '</Cutout></Profile>')
    drill = ('<Set><Hole name="H1" diameter="0.8" platingStatus="PLATED" plusTol="0" minusTol="0" x="1" y="1"/></Set>')
    xml = doc(pad('<Circle diameter="1"/>', (10, 5)), profile=profile,
              layers='<Layer name="D" layerFunction="DRILL" polarity="POSITIVE" side="ALL"/>',
              layer_features='<LayerFeature layerRef="L1">%s</LayerFeature><LayerFeature layerRef="D">%s'
                             '</LayerFeature>' % (pad('<Circle diameter="1"/>', (10, 5)), drill))
    parsed = parse(xml)
    copper = layer_geometry(parsed)
    assert copper.area == pytest.approx(math.pi / 4, rel=0.01)
    assert copper.bounds == pytest.approx((9.5, 4.5, 10.5, 5.5), abs=0.01)
    assert parsed.board_profile.area == pytest.approx(196.0)
    assert len(parsed.board_profile.interiors) == 1
    assert 'profile' in parsed.layers and 'profile' in parsed.default_layers
    pth = {t['tooldia']: t for t in parsed.drill_groups['D PTH'].values()}
    assert [(p.x, p.y) for p in pth[0.8]['drills']] == [(1, 1)]


def test_malformed_and_hostile_input_raises_ipc2581_parse_error(tmp_path, subtests):
    cases = [
        ('<IPC-2581 revision="C" xmlns="%s"><Content>' % NS, 'Malformed XML'),
        ('<Other/>', 'Not an IPC-2581'),
        ('<IPC-2581 revision="C" xmlns="%s"><Bom name="x"/></IPC-2581>' % NS, 'no Ecad'),
        (doc(pad('<Circle diameter="x"/>')), 'not a number'),
        (doc(pad('<StandardPrimitiveRef id="missing"/>')), 'Unknown StandardPrimitiveRef'),
    ]
    for text, message in cases:
        with subtests.test(message):
            with pytest.raises(IPC2581ParseError, match=message):
                IPC2581Parser(circle_steps=64).parse_bytes(text.encode('utf-8'))

    secret = tmp_path / 'secret.txt'
    secret.write_text('TOP-SECRET-VALUE')
    external = ('<?xml version="1.0"?><!DOCTYPE IPC-2581 [<!ENTITY xxe SYSTEM "%s">]><IPC-2581 revision="C" '
                'xmlns="%s"><Content roleRef="&xxe;"/></IPC-2581>' % (secret.as_uri(), NS))
    bomb = ('<?xml version="1.0"?><!DOCTYPE IPC-2581 [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;">'
            '<!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;">]><IPC-2581 revision="C" xmlns="%s"><Content roleRef="&c;"/>'
            '</IPC-2581>' % NS)
    for name, text in (('external entity', external), ('entity bomb', bomb)):
        with subtests.test(name):
            path = tmp_path / 'board.xml'
            path.write_text(text)
            with pytest.raises(IPC2581ParseError, match='entities') as info:
                IPC2581Parser().parse_file(path)
            assert 'TOP-SECRET-VALUE' not in str(info.value)
