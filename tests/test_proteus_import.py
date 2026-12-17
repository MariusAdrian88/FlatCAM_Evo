import struct
import zipfile

import pytest
from shapely import Point
from shapely.ops import unary_union

from appParsers.ParseProteus import ProteusParser
from camlib import circle_quad_segs, gerber_circle_steps


"""Native expectations, deliberately independent of the later CAM exports."""




def unit_disc():
    # The parser follows the Gerber circle preference (adaptive by default) for a 1 mm radius.
    return Point(0, 0).buffer(1, quad_segs=circle_quad_segs(gerber_circle_steps(None, 1)))


@pytest.mark.parametrize('layer,hollow', [(59, 1)])
def test_only_hollow_board_circles_become_drills_anywhere(layer, hollow):
    from appParsers.ParseProteus8 import Proteus8Parser, _Reader

    board = Proteus8Parser()
    # Native circle encoding; deliberately non-corner centre, rotated and reflected placement.
    primitive = struct.pack('<IBBIBiIBIIBB', 48, 2, 2, 32, 0, 10160, 0, hollow, 0, 0, 2, 127)
    primitive += b'DEFAULT\0' + struct.pack('<iii', 200000, 300000, 150000)
    for _ in range(2):
        board._primitive(_Reader(primitive, 'circle.LYT'), layer, board._matrix(40, 20, 900, 1))
    board._finish()
    if layer == 59 and hollow:
        tool, = board.drill_groups['NPTH'].values()
        assert tool['tooldia'] == 3
        assert len(tool['drills']) == 1
        assert tool['drills'][0].equals_exact(Point(37, 18), 1e-9)
        assert board.layers.keys() == {'Board Outline.GKO'}
        assert not unary_union(board.layers['Board Outline.GKO']['solid_geometry']).covers(Point(37, 18))
    else:
        assert not board.drill_groups


def island_project(path, extra_stack=(), graphics=(), region_layer=0, net='GND'):
    def number(value):
        return struct.pack('<I', value)

    def text(value):
        encoded = value.encode('cp1252')
        return bytes([len(encoded)]) + encoded

    def ring(points):
        return number(len(points)) + b''.join(struct.pack('<ii', int(x * 100000), int(y * 100000))
                                             for x, y in points)

    outer = [(0, 0), (10, 0), (10, 10), (0, 10)]
    hole = [(2, 2), (8, 2), (8, 8), (2, 8)]
    island = [(4, 4), (6, 4), (6, 6), (4, 6)]
    editable = ring(outer + [outer[0]])
    editable = editable[:4] + struct.pack('<iiii', 0, 0, 1000000, 1000000) + bytes(2) + editable[4:] + bytes(10)
    board = b'PCB LAYOUT FILE\x1a' + bytes(116) + b'LAYOUT TECHNOLOGY DATA\x1a'
    stack = [(1, 0, 'Top Copper')] + list(extra_stack) + [(1, 15, 'Bottom Copper')]
    board += b'\0' + number(1) + bytes(1088) + text('FR4') + bytes(24) + number(len(stack))
    for kind, layer, name in stack:
        board += bytes([kind]) + text('Copper' if kind == 1 else 'Resist')
        board += number(1800) + bytes([layer]) + text(name) + bytes(8)
    board += number(0) + bytes(4)  # no spans, graphic styles or text styles
    board += b';PS\nPAD,CPAD,1mm,1mm,0,0,0,0,0,0\n*\n;TS\nDEFAULT,10th\nRELIEF,10th\n*\n'
    board += bytes(8) + b'\xfe\xff\0\xfe\xff\0' + bytes(7)
    board += b'\0\1' + bytes([region_layer]) + number(len(editable) + 4) + editable
    board += text(net) + text('DEFAULT') + text('RELIEF') + bytes(26) + number(2)
    board += ring(outer) + number(1) + ring(hole) + ring(island) + number(0)
    board += bytes(16)
    for layer in graphics:
        primitive = struct.pack('<IBBIBiIBIIBB', 48, 2, 2, 32, 0, 1000, 0, 0, 0, 0, 2, 127)
        primitive += b'DEFAULT\0' + struct.pack('<iii', 0, 0, 100000)
        board += b'\0\3' + struct.pack('<IIiiiI', layer, 0, 0, 0, 0, len(primitive) + 4) + primitive
    board += b'\0\xff' + bytes(4 + 64 * 4 + 8)
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('PROJECT.XML', '<PROJECT><TIMESTAMP RELEASE="8.16"/></PROJECT>')
        archive.writestr('BOARD1.LYT', board)
    return path


def test_saved_pour_island_inside_a_hole_is_not_flooded_or_erased(tmp_path):
    result = ProteusParser().parse_file(island_project(tmp_path / 'island.pdsprj')).boards[0]
    polygons = result.layers['Top Copper.GTL']['solid_geometry']
    copper = unary_union(polygons)
    assert len(polygons) == 2
    assert copper.area == pytest.approx(68)
    assert copper.covers(Point(1, 1))
    assert not copper.covers(Point(3, 3))
    assert copper.covers(Point(5, 5))


def test_identified_manufacturing_layers_are_default_but_unknown_graphics_are_not(tmp_path):
    # Native IDs/stack kinds carry identity; editable display labels do not.
    stack = ((0, 38, 'Front coating'), (1, 7, 'Internal signal'), (0, 39, 'Rear coating'))
    path = island_project(tmp_path / 'layers.pdsprj', extra_stack=stack,
                          graphics=(7, 38, 39, 59, 36, 37, 40, 41, 25))
    board = ProteusParser().parse_file(path).boards[0]
    assert {'Top Copper.GTL', 'Internal signal.G1', 'Front coating.GTS', 'Rear coating.GBS'} <= board.layers.keys()
    assert board.layers['Internal signal.G1']['name'] == 'Internal signal'
    assert board.default_layers[:2] == ['Top Copper.GTL', 'Internal signal.G1']
    expected = {'Front coating.GTS', 'Rear coating.GBS', 'Board Outline.GKO',
                'Top Silk Screen.GTO', 'Bottom Silk Screen.GBO', 'Top SMT Paste.GTP', 'Bottom SMT Paste.GBP'}
    assert expected <= set(board.default_layers)
    for name in expected:
        assert board.layers[name]['solid_geometry'][0].area == pytest.approx(unit_disc().area)
        assert board.layers[name]['name'] == name.rsplit('.', 1)[0]
    assert 'Mechanical 1.GM1' in board.layers
    assert 'Mechanical 1.GM1' not in board.default_layers


@pytest.mark.parametrize('span,kind,mask_extensions,paste_extension', [
    (0, 'RSMPAD', {'GTS'}, 'GTP'),
    (0x800000000000ffff, 'CPAD', {'GTS', 'GBS'}, None),
    (0x1000000000000000, 'RSMPAD', set(), None)])
@pytest.mark.parametrize('mode', ['regions', 'primitives'])
def test_ordinary_native_pad_openings_follow_actual_side_and_radial_guard(span, kind, mask_extensions, paste_extension, mode):
    from types import SimpleNamespace
    from appParsers.ParseProteus8 import Proteus8Parser, _Reader

    board = Proteus8Parser(app=SimpleNamespace(options={'gerber_board_import_mode': mode}))
    board._copper = [0, 15]
    board._remember_layer(0, 'Top Copper')
    board._remember_layer(15, 'Bottom Copper')
    board._pad_styles = [(['PAD', kind, '1mm', '2mm', '0', '5th', '0', '0', '0', '0'], [])]
    data = struct.pack('<QHBiihH', span, 0, 0, 1000000, 2000000, -900, 0) + bytes(15)
    board._pad(_Reader(data, 'pad.LYT'))
    board._finish()
    masks = {name.rsplit('.', 1)[1]: unary_union(layer['solid_geometry'])
             for name, layer in board.layers.items() if name.endswith(('.GTS', '.GBS'))}
    assert masks.keys() == mask_extensions
    for mask in masks.values():
        # Adaptive circles keep every chord within the 2 um "gerber_circle_tolerance".
        assert mask.bounds == pytest.approx((8.873, 19.373, 11.127, 20.627), abs=0.002)
        assert mask.covers(Point(11.1, 20))
        if kind == 'RSMPAD':
            assert not mask.covers(Point(11.12, 20.62))  # rounded expansion, not a larger sharp box
    pastes = [name for name in board.layers if name.endswith(('.GTP', '.GBP'))]
    assert len(pastes) == (1 if paste_extension else 0)
    if paste_extension:
        assert pastes[0].endswith('.' + paste_extension)
        paste = unary_union(board.layers[pastes[0]]['solid_geometry'])
        assert paste.bounds == pytest.approx((9, 19.5, 11, 20.5))
        expected_area = 2 if kind == 'RSMPAD' else unit_disc().area / 2
        assert paste.area == pytest.approx(expected_area)
        if mode == 'primitives':
            assert any(t['type'] == 'R' for t in board.layers[pastes[0]]['tools'].values())
    if mode == 'primitives':
        for name, layer in board.layers.items():
            flashes = [r for t in layer['tools'].values() for r in t['geometry']
                       if isinstance(r.get('follow'), Point)]
            assert len(flashes) == 1
            assert flashes[0]['follow'].equals(Point(10, 20))
            if name.endswith(('.GTS', '.GBS')) or kind == 'CPAD':
                assert {t['type'] for t in layer['tools'].values()} == {'AB'}
            represented = unary_union([r['solid'] for t in layer['tools'].values() for r in t['geometry']])
            assert represented.symmetric_difference(unary_union(layer['solid_geometry'])).area < 1e-10
