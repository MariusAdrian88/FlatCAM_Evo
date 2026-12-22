import struct
import zipfile

import pytest
from shapely import Point
from shapely.ops import unary_union

from appParsers.ParseProteus import ProteusParseError, ProteusParser


"""Proteus importer safety net: a saved pour with an island, and damaged or unsupported projects."""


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


def test_damaged_and_unsupported_projects_raise_the_parse_error(tmp_path, subtests):
    release = '<PROJECT><TIMESTAMP RELEASE="8.16"/></PROJECT>'

    def archive(name, members):
        path = tmp_path / name
        with zipfile.ZipFile(path, 'w') as handle:
            for member, data in members.items():
                handle.writestr(member, data)
        return path

    not_a_zip = tmp_path / 'plain.pdsprj'
    not_a_zip.write_bytes(b'this is not a zip archive')
    cases = {
        'not a zip': not_a_zip,
        'no project xml': archive('no_xml.pdsprj', {'BOARD1.LYT': b'x'}),
        'entity declaration': archive('entity.pdsprj', {
            'PROJECT.XML': '<!DOCTYPE PROJECT [<!ENTITY a "b">]><PROJECT><TIMESTAMP RELEASE="8.16"/></PROJECT>'}),
        'no boards': archive('no_boards.pdsprj', {'PROJECT.XML': release}),
        'undecodable board': archive('garbage.pdsprj', {'PROJECT.XML': release, 'BOARD1.LYT': b'not a board'}),
    }
    for name, path in cases.items():
        with subtests.test(name):
            parser = ProteusParser()
            with pytest.raises(ProteusParseError):
                parser.parse_file(path)
            assert parser.boards == []
