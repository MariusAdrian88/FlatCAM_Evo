"""LibrePCB project/board importer safety net; the builders below are shared with test_startup and test_tcl_commands."""

import uuid
from pathlib import Path

import pytest
from shapely.geometry import Point, box
from shapely.ops import unary_union

from appParsers.ParseLibrePCB import LibrePCBParseError, LibrePCBParser


def _new_uuid():
    return str(uuid.uuid4())


def _write_project(root, boards, devices=None, packages=None, boards_order=None,
                   metadata_version='v1'):
    """Create a tiny but native LibrePCB project tree on disk."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / '.librepcb-project').write_text('2\n', encoding='utf-8')
    (root / 'MyProject.lpp').write_text('', encoding='utf-8')
    (root / 'project').mkdir(parents=True, exist_ok=True)
    (root / 'project' / 'metadata.lp').write_text(
        '(librepcb_project_metadata (version "%s"))\n' % metadata_version, encoding='utf-8')
    (root / 'boards').mkdir(parents=True, exist_ok=True)
    entries = []
    for board in boards:
        board_dir = root / 'boards' / board['dir']
        board_dir.mkdir(parents=True, exist_ok=True)
        (board_dir / 'board.lp').write_text(board['text'], encoding='utf-8')
        entries.append('"boards/%s/board.lp"' % board['dir'])
    order = boards_order if boards_order is not None else entries
    (root / 'boards' / 'boards.lp').write_text(
        '(librepcb_boards %s)\n' % ' '.join('(board %s)' % value for value in order), encoding='utf-8')
    for device in (devices or []):
        directory = root / 'library' / 'dev' / device['uuid']
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'device.lp').write_text(device['text'], encoding='utf-8')
    for package in (packages or []):
        directory = root / 'library' / 'pkg' / package['uuid']
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'package.lp').write_text(package['text'], encoding='utf-8')
    return root


def _device(name, package_uuid):
    device_uuid = _new_uuid()
    text = ('(librepcb_device %s (version "0.1") (name "%s")\n'
            ' (component %s) (package %s))\n' %
            (device_uuid, name, _new_uuid(), package_uuid))
    return {'uuid': device_uuid, 'text': text}


def _package(pads, footprint_uuid=None, polygons=(), stroke_texts=(), zones=()):
    package_uuid = _new_uuid()
    footprint_uuid = footprint_uuid or _new_uuid()
    text = ['(librepcb_package %s (version "0.1") (name "Package")' % package_uuid,
            ' (assembly_type auto) (grid_interval 2.54) (min_copper_clearance 0.0)',
            ' (footprint %s (name "default") (3d_position 0 0 0) (3d_rotation 0 0 0)' %
            footprint_uuid]
    text.extend('  ' + pad for pad in pads)
    text.extend('  ' + polygon for polygon in polygons)
    text.extend('  ' + stroke_text for stroke_text in stroke_texts)
    text.extend('  ' + zone for zone in zones)
    text.append(' )')
    text.append(')')
    return {'uuid': package_uuid, 'footprint': footprint_uuid,
            'text': '\n'.join(text) + '\n'}


def _pad(uuid_value, side, shape, x, y, rotation, w, h, holes=(), function='standard',
         radius=0.25, vertices='', stop_mask='auto', solder_paste='auto', clearance='0.0'):
    lines = ['(pad %s (side %s) (shape %s) (position %s %s) (rotation %s)' %
             (uuid_value, side, shape, x, y, rotation),
             ' (size %s %s) (radius %s) (stop_mask %s) (solder_paste %s)' %
             (w, h, radius, stop_mask, solder_paste),
             ' (clearance %s) (function %s) (package_pad none)' % (clearance, function)]
    if vertices:
        lines.append(vertices)
    for hole in holes:
        lines.append(' ' + hole)
    lines.append(')')
    return '\n'.join(lines)



def _hole(uuid_value, diameter, start=(0.0, 0.0), end=None):
    text = '(hole %s (diameter %s) (stop_mask auto)\n' % (uuid_value, diameter)
    text += '  (vertex (position %s %s) (angle 0.0))\n' % start
    if end is not None:
        text += '  (vertex (position %s %s) (angle 0.0))\n' % end
    return text + ')'


def _board(name, inner=0, devices=(), segments=(), planes=(), polygons=(), holes=(), stroke_texts=()):
    board_uuid = _new_uuid()
    lines = ['(librepcb_board %s' % board_uuid,
             ' (name "%s")' % name,
             ' (default_font "newstroke.bene")',
             ' (grid (interval 0.5) (unit millimeters))',
             ' (layers (inner %d))' % inner,
             ' (thickness 1.6)']
    for device in devices:
        lines.append(device)
    for segment in segments:
        lines.append(segment)
    for plane in planes:
        lines.append(plane)
    for polygon in polygons:
        lines.append(polygon)
    for stroke_text in stroke_texts:
        lines.append(stroke_text)
    for hole in holes:
        lines.append(hole)
    lines.append(')')
    return {'uuid': board_uuid, 'dir': 'board_' + board_uuid[:8], 'text': '\n'.join(lines) + '\n'}


def _outline_rect(x0, y0, x1, y1, layer='brd_outlines', uuid_value=None):
    points = [(x0, y0), (x0, y1), (x1, y1), (x1, y0), (x0, y0)]
    return ('(polygon %s (layer %s) (width 0.0) (fill false) (grab_area false) (lock false)\n'
            '%s)' % (uuid_value or _new_uuid(), layer,
                     ''.join(' (vertex (position %s %s) (angle 0.0))\n' % point for point in points)))



def test_rotated_mirrored_footprint_pads_and_drills(tmp_path):
    smt = _pad(_new_uuid(), 'top', 'roundrect', 2.0, 0.0, 0.0, 1.0, 1.0)
    tht = _pad(_new_uuid(), 'top', 'roundrect', 0.0, 3.0, 0.0, 2.0, 2.0,
               holes=[_hole(_new_uuid(), 1.0)])
    legend = ('(polygon %s (layer top_legend) (width 0.2) (fill false) (grab_area false) (lock false)\n'
              ' (vertex (position 0 0) (angle 0.0))\n (vertex (position 1 0) (angle 0.0))\n'
              ' (vertex (position 1 1) (angle 0.0))\n (vertex (position 0 1) (angle 0.0))\n'
              ' (vertex (position 0 0) (angle 0.0)))') % _new_uuid()
    package = _package([smt, tht], polygons=[legend])
    device = _device('U2', package['uuid'])
    board = _board('Flipped',
                   devices=['(device %s (lib_device %s) (lib_footprint %s)'
                            ' (position 10 20) (rotation 90) (flip true))' %
                            (_new_uuid(), device['uuid'], package['footprint'])],
                   polygons=[_outline_rect(-10.0, -10.0, 30.0, 40.0)])
    root = _write_project(tmp_path, [board], devices=[device], packages=[package])

    parser = LibrePCBParser().parse_file(str(root))

    # Flip mirrors local X, then the 90 degree rotation maps (2, 0) to (0, -2).
    smt_centre = Point(10.0, 18.0)
    assert any(geo.contains(smt_centre) for geo in parser.layers['bot_cu']['solid_geometry'])
    assert not any(geo.contains(smt_centre) for geo in parser.layers['top_cu']['solid_geometry'])

    # Mirror leaves (0, 3) on the Y axis; rotating by 90 maps it to (-3, 0).
    drill = next(drill for tool in parser.drill_groups['PTH'].values()
                 for drill in tool['drills'])
    assert drill.x == pytest.approx(7.0, abs=1e-6)
    assert drill.y == pytest.approx(20.0, abs=1e-6)

    copper = unary_union(parser.layers['bot_cu']['solid_geometry'])
    assert copper.intersection(box(9, 17, 11, 19)).bounds == pytest.approx((9.5, 17.5, 10.5, 18.5), abs=1e-6)

    # Footprint graphics follow the same flip: a top legend becomes a bottom legend.
    assert 'bot_legend' in parser.layers
    assert 'top_legend' not in parser.layers


def test_malformed_and_hostile_projects_raise(tmp_path, monkeypatch, subtests):
    import appParsers.ParseLibrePCB as native

    for limit, value in (('MAX_ENTRIES', 2), ('MAX_ENTRY_BYTES', 8), ('MAX_TOTAL_BYTES', 16)):
        with subtests.test('resource limit', limit=limit), monkeypatch.context() as patched:
            root = _write_project(tmp_path / limit, [_board('Limited', polygons=[_outline_rect(0, 0, 10, 10)])])
            patched.setattr(native, limit, value)
            with pytest.raises(LibrePCBParseError, match='too (many|large)|limit'):
                LibrePCBParser().parse_file(root)

    with pytest.raises(LibrePCBParseError):
        LibrePCBParser().parse_file(str(tmp_path / 'does-not-exist.lp'))

    package = _package([_pad(_new_uuid(), 'top', 'roundrect', 0.0, 0.0, 0.0, 1.0, 1.0)])
    device = _device('U1', package['uuid'])
    good = _board('Good',
                  devices=['(device %s (lib_device %s) (lib_footprint %s)'
                           ' (position 0 0) (rotation 0) (flip false))' %
                           (_new_uuid(), device['uuid'], package['footprint'])],
                  polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0)])
    parser = LibrePCBParser()
    parser.parse_file(str(_write_project(tmp_path / 'good', [good],
                                         devices=[device], packages=[package])))
    assert parser.layers

    broken = tmp_path / 'broken.lp'
    broken.write_text('(librepcb_board 123 (name "x"', encoding='utf-8')
    with pytest.raises(LibrePCBParseError):
        parser.parse_file(str(broken))
    assert parser.layers == {} and parser.drill_groups == {}

    # A device without its project library must stop the import, not silently
    # drop its pads, mask openings and drills while reporting success.
    board = _board('MissingLib',
                   devices=['(device %s (lib_device %s) (lib_footprint %s)'
                            ' (position 0 0) (rotation 0) (flip false))' %
                            (_new_uuid(), _new_uuid(), _new_uuid())],
                   polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0)])
    root = _write_project(tmp_path / 'missing', [board])
    with pytest.raises(LibrePCBParseError) as raised:
        LibrePCBParser().parse_file(str(root))
    assert 'library' in str(raised.value).lower()
    assert '.lpp' in str(raised.value) and '.lppz' in str(raised.value)
    assert parser.layers == {} and parser.drill_groups == {}
