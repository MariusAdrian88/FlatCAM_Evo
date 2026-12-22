import math
import os
import struct
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from shapely.geometry import Point
from shapely.ops import unary_union

from appParsers.ParseSprintLayout import SprintLayoutParseError, SprintLayoutParser
from defaults import AppDefaults


"""Sprint Layout importer safety net: one through-hole pad board, and damaged files; _app is shared with test_pcbdoc."""


# Synthetic Sprint Layout 6 files, built byte by byte from the layout in the ParseSprintLayout docstring.
# Units: file units are 1e-4 mm. The stored Y is negated and measured from the board top, so a Gerber-frame
# point (x, y) on a board of height H is stored as (x, (y - H) * 1e4).

def u32(value):
    return struct.pack('<I', value)


def fixed(kind, x=0.0, y=0.0, rout=0.0, rin=0.0, width=0, layer=1, shape=1, gdist=0, thermal=0,
          cutoff=0, plated=1, mask=0, flag=1, comp=0):
    """The 77-byte fixed part of one object."""
    return (struct.pack('<B', kind) + struct.pack('<4f', x, y, rout, rin) + u32(width)
            + bytes([0, layer, shape]) + u32(0) + struct.pack('<H', comp) + bytes([0])
            + bytes(4) + bytes(5) + bytes([flag])
            + u32(gdist) + u32(0) + bytes([0, thermal, 0, cutoff]) + u32(0) + bytes([plated, mask])
            + bytes(18))


def points(pts):
    return u32(len(pts)) + b''.join(struct.pack('<ff', x, y) for x, y in pts)


def obj(kind, pts=(), children=(), text=b'', **fields):
    data = fixed(kind, **fields) + u32(len(text)) + text + u32(0) + u32(0)
    if kind == 5:
        return data
    if kind == 7:
        data += u32(len(children)) + b''.join(children)
        if fields.get('shape', 1) == 1:
            data += bytes(9) + bytes(8) + u32(0) + u32(0) + bytes(1)
        return data
    return data + points(pts)


def board(items, name=b'Test', w=200000, h=200000, plane=(0, 0, 0, 0, 0, 0, 0), multilayer=0):
    """items: list of (kind, bytes). Pads (kinds 2 and 8) get their empty connection list after the objects."""
    data = bytes([len(name)]) + name.ljust(30, b'\0')
    data += u32(0) + u32(w) + u32(h)
    data += bytes(plane) + bytes(24) + bytes([1]) + bytes(3) + bytes(7)
    data += bytes(2 + 201 + 201) + bytes(40) + bytes([multilayer])
    data += u32(len(items)) + b''.join(blob for _, blob in items)
    for kind, _ in items:
        if kind in (2, 8):
            data += u32(0)
    return data


def sprint_file(boards):
    return b'\x06\x33\xaa\xff' + u32(len(boards)) + b''.join(boards)


def fu(mm):
    """mm -> file units."""
    return round(mm * 1e4)


def fy(y_mm, height_mm):
    """Gerber-frame y (mm) -> stored file y."""
    return (y_mm - height_mm) * 1e4


BOARD_MM = 20.0
PAD_AT = (10.0, 10.0)


def pad_at(x_mm, y_mm, rout=5000, rin=3500, plated=1, mask=1, gdist=0, height=BOARD_MM, **fields):
    return obj(2, x=float(fu(x_mm)), y=float(fy(y_mm, height)), rout=rout, rin=rin,
               plated=plated, mask=mask, gdist=gdist, **fields)


def one_pad_file(**fields):
    pad = pad_at(*PAD_AT, **fields)
    return sprint_file([board([(2, pad)], w=fu(BOARD_MM), h=fu(BOARD_MM))])


def geo(parser, key):
    return unary_union(parser.layers[key]['solid_geometry'])


def test_tht_pad_is_copper_on_both_sides_with_pth_drill():
    parser = SprintLayoutParser().parse_bytes(one_pad_file())
    assert list(parser.layers) == ['C1', 'C2', 'M1', 'M2']
    top = geo(parser, 'C1')
    assert top.area == pytest.approx(math.pi * 0.5 ** 2, abs=0.01)
    assert top.bounds == pytest.approx((9.5, 9.5, 10.5, 10.5), abs=1e-3)
    assert geo(parser, 'C2').symmetric_difference(top).area < 1e-9
    assert list(parser.drill_groups) == ['PTH']
    tool = parser.drill_groups['PTH'][1]
    assert tool['tooldia'] == pytest.approx(0.7, abs=1e-4)
    assert len(tool['drills']) == 1
    assert (tool['drills'][0].x, tool['drills'][0].y) == pytest.approx((10.0, 10.0))
    assert tool['slots'] == []


def test_damaged_files_raise_a_parse_error_and_clear_results(subtests):
    def refuses(fragment, data):
        with pytest.raises(SprintLayoutParseError) as context:
            SprintLayoutParser().parse_bytes(data)
        assert fragment in str(context.value)

    with subtests.test('bad signature'):
        refuses('bad signature', b'JUNK' + bytes(50))
        refuses('bad signature', b'\x06\x33\xaa\xfe' + bytes(50))
    with subtests.test('non-finite and huge coordinates'):
        for x in (float('nan'), 2e9):
            data = sprint_file([board([(2, obj(2, x=x, y=0.0, rout=5000, rin=3500))],
                                      w=fu(BOARD_MM), h=fu(BOARD_MM))])
            refuses('Invalid x coordinate', data)
    with subtests.test('truncated file'):
        valid = one_pad_file()
        parser = SprintLayoutParser()
        parser.parse_bytes(valid)
        assert 'C1' in parser.layers and 'PTH' in parser.drill_groups
        with pytest.raises(SprintLayoutParseError):
            parser.parse_bytes(valid[:-3])
        assert parser.layers == {} and parser.drill_groups == {} and parser.default_layers == []


sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _app(units):
    # the app stand-in of the import tests; test_cadstar.py and test_pcbdoc.py use it too
    defaults = AppDefaults()
    options = dict(defaults.defaults)
    plotcanvas = Mock()
    plotcanvas.new_shape_collection.return_value = Mock()
    options.update({
        'gerber_exp_units': units,
        'gerber_exp_integer': 2,
        'gerber_exp_decimals': 4,
        'gerber_exp_zeros': 'L',
        'excellon_exp_units': 'METRIC' if units == 'MM' else 'INCH',
        'excellon_exp_integer': 2,
        'excellon_exp_decimals': 4,
        'excellon_exp_format': 'dec',
        'excellon_exp_slot_type': 'routing',
    })
    return SimpleNamespace(
        log=Mock(), inform=Mock(), splash=None, worker_task=Mock(),
        options=options, app_units=units, new_project_signal=Mock(),
        abort_flag=False, app_obj=Mock(), plot_all=Mock(),
        register_folder=Mock(), defaults=defaults, decimals=4,
        version='test', version_date='test',
        proc_container=Mock(), plotcanvas=plotcanvas, pool=Mock(),
        collection=Mock(), file_opened=Mock(), file_saved=Mock(),
    )
