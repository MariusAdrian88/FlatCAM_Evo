"""Behaviour tests for the native LibrePCB project/board parser."""

import math
import uuid
import zipfile
from pathlib import Path

import pytest
from shapely.geometry import Point, box
from shapely.ops import unary_union

from appParsers.ParseLibrePCB import LibrePCBParseError, LibrePCBParser

FIXTURE = Path(__file__).parent / 'fixtures' / 'boards' / 'librepcb' / 'board.lp'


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


def _stroke_text(layer, uuid_value=None):
    return ('(stroke_text %s (layer %s) (height 1.0) (stroke_width 0.15)'
            ' (position 0 0) (rotation 0) (align left bottom) (value "X"))' %
            (uuid_value or _new_uuid(), layer))


@pytest.mark.parametrize('limit,value', [('MAX_ENTRIES', 2), ('MAX_ENTRY_BYTES', 8), ('MAX_TOTAL_BYTES', 16)])
def test_folder_resource_limits(tmp_path, monkeypatch, limit, value):
    import appParsers.ParseLibrePCB as native

    root = _write_project(tmp_path, [_board('Limited', polygons=[_outline_rect(0, 0, 10, 10)])])
    monkeypatch.setattr(native, limit, value)
    with pytest.raises(LibrePCBParseError, match='too (many|large)|limit'):
        LibrePCBParser().parse_file(root)


def test_board_uses_its_containing_project_not_an_unrelated_ancestor(tmp_path):
    package = _package([_pad(_new_uuid(), 'top', 'roundrect', 0, 0, 0, 2, 2)])
    device = _device('U1', package['uuid'])
    board = _board('Nested', devices=[
        '(device %s (lib_device %s) (lib_footprint %s) (position 0 0) (rotation 0) (flip false))' %
        (_new_uuid(), device['uuid'], package['footprint'])], polygons=[_outline_rect(-5, -5, 5, 5)])
    _write_project(tmp_path, [_board('Ancestor')], devices=[device], packages=[package])
    inner = _write_project(tmp_path / 'nested', [board], devices=[device], packages=[package])
    path = inner / 'boards' / board['dir'] / 'board.lp'
    parsed = LibrePCBParser().parse_file(path)
    assert unary_union(parsed.layers['top_cu']['solid_geometry']).area > 3
    orphan = tmp_path / 'unrelated' / 'board.lp'
    orphan.parent.mkdir()
    orphan.write_text(board['text'], encoding='utf-8')
    with pytest.raises(LibrePCBParseError, match='library'):
        LibrePCBParser().parse_file(orphan)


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


def _trace(uuid_value, layer, width, start, end):
    return ('(trace %s (layer %s) (width %s)\n  (from %s)\n  (to %s)\n)'
            % (uuid_value, layer, width, start, end))


def _segment(net, vias=(), junctions=(), traces=(), pads=()):
    lines = ['(netsegment %s' % _new_uuid(), ' (net %s)' % net]
    lines.extend(pads)
    lines.extend(vias)
    lines.extend(junctions)
    lines.extend(traces)
    lines.append(')')
    return '\n'.join(lines)


def _via(uuid_value, start='top_cu', end='bot_cu', x=0.0, y=0.0, drill=0.3, size=0.7):
    return ('(via %s (from %s) (to %s)\n  (position %s %s) (drill %s) (size %s) (exposure off)\n)'
            % (uuid_value, start, end, x, y, drill, size))


def _junction(uuid_value, x, y):
    return '(junction %s (position %s %s))' % (uuid_value, x, y)


def _plane(layer, net, x0, y0, x1, y1, uuid_value=None, priority=0,
           connect_style='thermal', keep_islands=False):
    points = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return ('(plane %s (layer %s)\n (net %s) (priority %s) (min_width 0.1)\n'
            ' (min_copper_clearance 0.2) (min_board_clearance 0.2) (min_npth_clearance 0.2)\n'
            ' (connect_style %s) (thermal_gap 0.2) (thermal_spoke 0.2)\n'
            ' (keep_islands %s) (lock false)\n%s)'
            % (uuid_value or _new_uuid(), layer, net, priority, connect_style,
               'true' if keep_islands else 'false',
               ''.join(' (vertex (position %s %s) (angle 0.0))\n' % point for point in points)))


def test_supplied_board_import_requires_the_project_library():
    # The supplied board is a standalone board.lp without its project library.
    # Importing only its traces/outline would silently drop every pad and drill,
    # so the parser must stop with an actionable error instead.
    parser = LibrePCBParser()
    with pytest.raises(LibrePCBParseError) as raised:
        parser.parse_file(str(FIXTURE))
    message = str(raised.value)
    assert 'library' in message.lower()
    assert '.lpp' in message and '.lppz' in message
    assert parser.layers == {} and parser.drill_groups == {}


def test_six_layer_stack_and_inner_via(tmp_path):
    package = _package([_pad(_new_uuid(), 'top', 'roundrect', 0.0, 0.0, 0.0, 1.0, 1.0)])
    device = _device('U1', package['uuid'])
    net = _new_uuid()
    via_id = _new_uuid()
    junction_id = _new_uuid()
    traces = [_trace(_new_uuid(), 'in%d_cu' % index, 0.2,
                     '(via %s)' % via_id, '(junction %s)' % junction_id)
              for index in range(1, 5)]
    segment = _segment(net, vias=[_via(via_id, x=5.0, y=5.0)],
                       junctions=[_junction(junction_id, 9.0, 5.0)],
                       traces=traces)
    blind = _segment(net, vias=[_via(_new_uuid(), start='top_cu', end='in2_cu', x=3.0, y=3.0)])
    board = _board('Six', inner=4,
                   devices=['(device %s (lib_device %s) (lib_footprint %s)'
                            ' (position 0 0) (rotation 0) (flip false))' %
                            (_new_uuid(), device['uuid'], package['footprint'])],
                   segments=[segment, blind],
                   polygons=[_outline_rect(-10.0, -10.0, 10.0, 10.0)])
    root = _write_project(tmp_path, [board], devices=[device], packages=[package])

    parser = LibrePCBParser().parse_file(str(root))

    assert parser.copper_layers == ['top_cu', 'in1_cu', 'in2_cu', 'in3_cu', 'in4_cu', 'bot_cu']
    for layer in parser.copper_layers:
        assert layer in parser.layers
        assert parser.layers[layer]['solid_geometry']
    # Every inner layer has its own trace.
    for layer in ('in1_cu', 'in2_cu', 'in3_cu', 'in4_cu'):
        assert any(line.length > 3.0 for line in parser.layers[layer]['follow_geometry']
                   if line.geom_type == 'LineString')
    # The through via drill is PTH and its copper appears on every layer.
    assert any(tool['drills'] for tool in parser.drill_groups['PTH'].values())
    for layer in parser.copper_layers:
        assert any(geo.contains(Point(5.0, 5.0)) for geo in parser.layers[layer]['solid_geometry'])
    # A blind via keeps its real span: it reaches in2_cu, never the layers below.
    assert 'PTH_top_cu-in2_cu' in parser.drill_groups
    for layer in ('top_cu', 'in1_cu', 'in2_cu'):
        assert any(geo.contains(Point(3.0, 3.0)) for geo in parser.layers[layer]['solid_geometry'])
    for layer in ('in3_cu', 'in4_cu', 'bot_cu'):
        assert not any(geo.contains(Point(3.0, 3.0)) for geo in parser.layers[layer]['solid_geometry'])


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

    # Footprint graphics follow the same flip: a top legend becomes a bottom legend.
    assert 'bot_legend' in parser.layers
    assert 'top_legend' not in parser.layers


def test_slot_and_board_cutout(tmp_path):
    slotted = _pad(_new_uuid(), 'top', 'roundrect', 0.0, 0.0, 0.0, 2.0, 2.0,
                   holes=[_hole(_new_uuid(), 0.5, start=(-1.0, 0.0), end=(1.0, 0.0))])
    custom = _pad(_new_uuid(), 'top', 'custom', 3.0, 0.0, 0.0, 0.0, 0.0,
                  vertices=('(vertex (position -0.5 -0.5) (angle 0.0))\n'
                            '(vertex (position 0.5 -0.5) (angle 0.0))\n'
                            '(vertex (position 0.0 0.5) (angle 0.0))'))
    package = _package([slotted, custom])
    device = _device('J1', package['uuid'])
    cutout = _outline_rect(-1.0, -1.0, 1.0, 1.0, layer='brd_cutouts')
    board = _board('Slots',
                   devices=['(device %s (lib_device %s) (lib_footprint %s)'
                            ' (position 0 0) (rotation 0) (flip false))' %
                            (_new_uuid(), device['uuid'], package['footprint'])],
                   polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0), cutout],
                   holes=[_hole(_new_uuid(), 1.0, start=(4.0, 4.0))])
    root = _write_project(tmp_path, [board], devices=[device], packages=[package])

    parser = LibrePCBParser().parse_file(str(root))

    slots = [slot for tool in parser.drill_groups['PTH'].values() for slot in tool['slots']]
    assert len(slots) == 1
    assert slots[0][0].distance(Point(-1.0, 0.0)) < 1e-6
    assert slots[0][1].distance(Point(1.0, 0.0)) < 1e-6
    assert len(parser.board_outline.interiors) == 1
    assert parser.board_outline.area == pytest.approx(100.0 - 4.0, rel=1e-6)
    assert any(geo.contains(Point(3.0, 0.0)) for geo in parser.layers['top_cu']['solid_geometry'])
    npth = [drill for tool in parser.drill_groups['NPTH'].values() for drill in tool['drills']]
    assert any(drill.distance(Point(4.0, 4.0)) < 1e-6 for drill in npth)


@pytest.mark.parametrize('mask,radius', [('auto', 0.6), ('0', 0.5), ('-0.6', None),
                                         ('off', None), ('none', None)])
def test_npth_slot_mask_sweeps_path_and_keeps_drills(tmp_path, mask, radius):
    slot = _hole(_new_uuid(), 1, start=(-2, 0), end=(2, 0)).replace(
        '(stop_mask auto)', '(stop_mask %s)' % mask)
    round_hole = _hole(_new_uuid(), 1, start=(6, 0)).replace(
        '(stop_mask auto)', '(stop_mask %s)' % mask)
    board = _board('NPTH', holes=[slot, round_hole])
    parsed = LibrePCBParser(circle_steps=256).parse_file(
        _write_project(tmp_path, [board]) / 'MyProject.lpp')
    tools = list(parsed.drill_groups['NPTH'].values())
    assert len(tools) == 1 and tools[0]['tooldia'] == 1
    assert [(tuple(a.coords)[0], tuple(b.coords)[0]) for a, b in tools[0]['slots']] == [
        ((-2, 0), (2, 0))]
    assert [tuple(p.coords)[0] for p in tools[0]['drills']] == [(6, 0)]
    for layer in ('top_stop_mask', 'bot_stop_mask'):
        if radius is None:
            assert layer not in parsed.layers
        else:
            opening = unary_union(parsed.layers[layer]['solid_geometry'])
            slot_mask = opening.intersection(box(-3, -1, 3, 1))
            assert slot_mask.covers(Point(0, 0))
            assert slot_mask.bounds == pytest.approx((-2-radius, -radius, 2+radius, radius))
            assert slot_mask.area == pytest.approx(8*radius + math.pi*radius**2, rel=1e-3)
            assert opening.intersection(box(5, -1, 7, 1)).area == pytest.approx(
                math.pi*radius**2, rel=1e-3)


def test_footprint_npth_slot_mask_follows_mirror_rotation_and_translation(tmp_path):
    slot = _hole(_new_uuid(), 1, start=(1, 0), end=(5, 0))
    package = _package([slot])
    device = _device('Mount', package['uuid'])
    board = _board('Transformed', devices=[
        '(device %s (lib_device %s) (lib_footprint %s)'
        ' (position 10 20) (rotation 90) (flip true))' %
        (_new_uuid(), device['uuid'], package['footprint'])])
    root = _write_project(tmp_path, [board], devices=[device], packages=[package])
    parsed = LibrePCBParser(circle_steps=256).parse_file(root / 'MyProject.lpp')
    slots = [slot for tool in parsed.drill_groups['NPTH'].values() for slot in tool['slots']]
    assert len(slots) == 1
    assert slots[0][0].distance(Point(10, 19)) < 1e-6
    assert slots[0][1].distance(Point(10, 15)) < 1e-6
    for layer in ('top_stop_mask', 'bot_stop_mask'):
        opening = unary_union(parsed.layers[layer]['solid_geometry'])
        assert opening.covers(Point(10, 17))
        assert opening.bounds == pytest.approx((9.4, 14.4, 10.6, 19.6))
        assert opening.area == pytest.approx(4.8 + math.pi*0.6**2, rel=1e-3)


def test_multi_board_metadata_and_selection(tmp_path):
    board_a = _board('Alpha', polygons=[_outline_rect(-1.0, -1.0, 1.0, 1.0)])
    board_b = _board('Beta', polygons=[_outline_rect(-2.0, -2.0, 2.0, 2.0)])
    root = _write_project(tmp_path, [board_a, board_b], boards_order=[
        '"boards/%s/board.lp"' % board_b['dir'], '"boards/%s/board.lp"' % board_a['dir']])

    metadata = LibrePCBParser().parse_file(str(root))
    assert metadata.pcbs == ['Beta', 'Alpha']
    assert metadata.default_pcb == 'Beta'
    assert metadata.pcb is None
    assert metadata.layers == {}

    chosen = LibrePCBParser().parse_file(str(root), pcb='Alpha')
    assert chosen.pcb == 'Alpha'
    assert chosen.board_outline.bounds == pytest.approx((-1.0, -1.0, 1.0, 1.0), abs=1e-6)

    # A .lppz is the same project in an archive, with a project-root prefix.
    archive = tmp_path / 'project.lppz'
    with zipfile.ZipFile(archive, 'w') as package:
        for path in root.rglob('*'):
            if path.is_file():
                package.write(path, 'project/' + path.relative_to(root).as_posix())
    archived = LibrePCBParser().parse_file(str(archive))
    assert archived.pcbs == ['Beta', 'Alpha']
    assert archived.pcb is None

    # The .lpp marker in a project directory opens that project.
    marker = LibrePCBParser().parse_file(str(root / 'MyProject.lpp'))
    assert marker.pcbs == ['Beta', 'Alpha']


def real_project_path():
    project = FIXTURE.parent / '2nd' / 'layer-colors-master' / 'layer-colors.lpp'
    if not project.is_file():
        pytest.skip('The optional public layer-colors project is not present in this checkout')
    return project


def test_real_multilayer_project_and_complete_archive(tmp_path):
    project = real_project_path()
    parsed = LibrePCBParser().parse_file(project)
    assert parsed.pcb == 'default'
    assert parsed.format_version == '2'
    assert parsed.copper_layers == ['top_cu'] + ['in%d_cu' % i for i in range(1, 11)] + ['bot_cu']
    assert parsed.board_outline.bounds == pytest.approx((0, 0, 60, 22))
    assert parsed.board_outline.area == pytest.approx(1320)
    assert len(parsed.layers) == 36
    for layer in ('top_legend', 'bot_legend', 'top_names', 'bot_names', 'top_values', 'bot_values',
                  'top_documentation', 'bot_documentation', 'top_courtyard', 'bot_courtyard',
                  'top_glue', 'bot_glue', 'brd_alignment', 'brd_comments', 'brd_documentation',
                  'brd_frames', 'brd_guide', 'brd_measures'):
        assert parsed.layers[layer]['solid_geometry'], layer
    assert parsed.warnings == []
    for layer in parsed.copper_layers:
        copper = unary_union(parsed.layers[layer]['solid_geometry'])
        assert copper.area > 4
        # Native labels occupy this region, away from pads and the via.
        label = box(46, 2, 60, 21) if layer.startswith('in') else box(15, 11, 44, 14)
        assert copper.intersection(label).area > 1
    top = unary_union(parsed.layers['top_cu']['solid_geometry'])
    bottom = unary_union(parsed.layers['bot_cu']['solid_geometry'])
    assert top.contains(Point(17.145 - 1.425, 1.905))
    assert bottom.contains(Point(33.02 + 1.425, 1.905))
    # The native NewStroke T begins with a 5.14-unit cap line, scaled by height/9.
    # "Top Copper" starts at (15.24, 12.065), height 1 mm, stroke width 0.2 mm.
    assert any(line.geom_type == 'LineString' and len(line.coords) == 2
        and tuple(line.coords[0]) == pytest.approx((15.24, 13.065))
        and tuple(line.coords[1]) == pytest.approx((15.24 + 5.14 / 9, 13.065))
        for line in parsed.layers['top_cu']['follow_geometry'])
    drills = [(tool['tooldia'], tuple(point.coords)[0]) for tools in parsed.drill_groups.values()
              for tool in tools.values() for point in tool['drills']]
    assert (2.0, (2.54, 1.905)) in drills
    assert (0.8, (12.7, 1.905)) in drills
    assert (0.9, (7.62, 1.905)) in drills
    assert len(drills) == 3
    archive = tmp_path / 'complete.lppz'
    with zipfile.ZipFile(archive, 'w') as package:
        for path in project.parent.rglob('*'):
            if path.is_file():
                package.write(path, 'Project with spaces/' + path.relative_to(project.parent).as_posix())
    archived = LibrePCBParser().parse_file(archive)
    wrapper = LibrePCBParser().parse_file(project.parent.parent)
    for other in (archived, wrapper):
        assert other.copper_layers == parsed.copper_layers
        assert other.board_outline.equals(parsed.board_outline)
        assert other.layers.keys() == parsed.layers.keys()
        for layer in parsed.layers:
            assert unary_union(other.layers[layer]['solid_geometry']).equals(
                unary_union(parsed.layers[layer]['solid_geometry']))
        assert [(tool['tooldia'], tuple(point.coords)[0]) for tools in other.drill_groups.values()
                for tool in tools.values() for point in tool['drills']] == drills


def test_real_librepcb_text_flashes_strokes_and_drills_export_roundtrip():
    from appParsers.ParseGerber import Gerber
    from appParsers.ParseExcellon import Excellon
    from tests.helpers_objects import pcb_import_stub

    parsed = LibrePCBParser().parse_file(real_project_path())
    app, handler, objects = pcb_import_stub()
    app.options.update(gerber_exp_units='MM', gerber_exp_integer=4, gerber_exp_decimals=6,
                       excellon_exp_units='METRIC', excellon_exp_integer=3,
                       excellon_exp_decimals=6, excellon_exp_format='dec')
    handler.import_pcbdoc_objects(str(real_project_path()), parsed,
                                  list(parsed.layers), list(parsed.drill_groups))
    assert len(objects) == len(parsed.layers) + len(parsed.drill_groups)
    for kind, name, obj in objects:
        if kind == 'gerber':
            layer = next(layer for layer in parsed.layers if name.endswith('_' + layer))
            reparsed = Gerber(app)
            assert reparsed.parse_lines(obj.source_file.splitlines()) != 'fail'
            expected = unary_union(parsed.layers[layer]['solid_geometry'])
            actual = unary_union(reparsed.solid_geometry)
            # The export grid is 1e-6 mm. Arc
            # tessellation and aperture reconstruction add a small area error.
            assert expected.symmetric_difference(actual).area < 0.01, layer
            assert actual.bounds == pytest.approx(expected.bounds, abs=0.003), layer
            # Native flashes and line strokes must keep their follow position
            # and aperture width, not merely appear somewhere in the image.
            for tool in parsed.layers[layer]['tools'].values():
                if tool['type'] != 'C':
                    continue
                for record in tool['geometry']:
                    assert any(other['type'] == 'C' and other['size'] == pytest.approx(tool['size'])
                               and any(g.get('follow') is not None
                                       and g['follow'].hausdorff_distance(record['follow']) < 0.003
                                       for g in other['geometry'])
                               for other in reparsed.tools.values())
        else:
            group = next(group for group in parsed.drill_groups if name.endswith('_' + group))
            reparsed = Excellon(app)
            assert reparsed.parse_lines(obj.source_file.splitlines()) != 'fail'
            expected = sorted((t['tooldia'], p.x, p.y) for t in parsed.drill_groups[group].values()
                              for p in t['drills'])
            actual = sorted((t['tooldia'], p.x, p.y) for t in reparsed.tools.values() for p in t['drills'])
            assert len(actual) == len(expected)
            for a, b in zip(actual, expected):
                assert a == pytest.approx(b, abs=1e-6)
            assert not any(t['slots'] for t in reparsed.tools.values())


def test_indexed_board_errors_and_ambiguous_wrapper(tmp_path):
    wrapper = tmp_path / 'Spaced ü project'
    first = _write_project(wrapper / 'first', [_board('First')])
    _write_project(wrapper / 'second', [_board('Second')])
    with pytest.raises(LibrePCBParseError, match='multiple|ambiguous'):
        LibrePCBParser().parse_file(wrapper)
    (first / 'boards' / 'boards.lp').write_text(
        '(librepcb_boards (board "boards/missing/board.lp"))', encoding='utf-8')
    with pytest.raises(LibrePCBParseError, match='boards/missing/board.lp'):
        LibrePCBParser().parse_file(first / 'MyProject.lpp')


@pytest.mark.parametrize('exposure,drill,expected_radius', [
    ('auto', 0.3, 0.6), ('off', 0.3, None), ('off', 0.8, 0.5), ('0.2', 0.3, 0.7)])
def test_via_exposure_uses_native_mask_config(tmp_path, exposure, drill, expected_radius):
    via = _via(_new_uuid(), drill=drill, size=1).replace('(exposure off)', '(exposure %s)' % exposure)
    board = _board('Mask', segments=[_segment(_new_uuid(), vias=[via])])
    parsed = LibrePCBParser().parse_file(_write_project(tmp_path, [board]))
    for layer in ('top_stop_mask', 'bot_stop_mask'):
        if expected_radius is None:
            assert layer not in parsed.layers
        else:
            assert unary_union(parsed.layers[layer]['solid_geometry']).bounds == pytest.approx(
                (-expected_radius, -expected_radius, expected_radius, expected_radius))


def test_circuit_net_connects_untraced_pad_to_plane(tmp_path):
    pad_id, package_pad, signal, component, net = [_new_uuid() for _ in range(5)]
    pad = _pad(pad_id, 'top', 'roundrect', 0, 0, 0, 2, 2, radius=0).replace(
        '(package_pad none)', '(package_pad %s)' % package_pad)
    package = _package([pad])
    device = _device('U1', package['uuid'])
    device['text'] = device['text'].rstrip()[:-1] + '\n(pad %s (signal %s)))' % (package_pad, signal)
    board = _board('Plane', devices=[
        '(device %s (lib_device %s) (lib_footprint %s) (position 0 0) (rotation 0) (mirror false))'
        % (component, device['uuid'], package['footprint'])],
        polygons=[_outline_rect(-5, -5, 5, 5)],
        planes=[_plane('top_cu', net, -5, -5, 5, 5, connect_style='solid')])
    root = _write_project(tmp_path, [board], devices=[device], packages=[package])
    (root / 'circuit').mkdir()
    (root / 'circuit' / 'circuit.lp').write_text(
        '(librepcb_circuit (component %s (signal %s (net %s))))' % (component, signal, net), encoding='utf-8')
    copper = unary_union(LibrePCBParser().parse_file(root).layers['top_cu']['solid_geometry'])
    assert copper.contains(box(-2, -2, 2, 2))


def test_malformed_and_missing_project_raise(tmp_path):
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

def test_obround_and_full_radius_pads_keep_their_geometry(tmp_path):
    obround = _pad(_new_uuid(), 'top', 'obround', -4.0, 0.0, 0.0, 3.0, 1.0)
    rounded = _pad(_new_uuid(), 'top', 'roundrect', 0.0, 0.0, 0.0, 3.0, 1.0, radius=1.0)
    circle = _pad(_new_uuid(), 'top', 'roundrect', 4.0, 0.0, 0.0, 1.0, 1.0, radius=1.0)
    package = _package([obround, rounded, circle])
    device = _device('U1', package['uuid'])
    board = _board('Pads',
                   devices=['(device %s (lib_device %s) (lib_footprint %s)'
                            ' (position 0 0) (rotation 0) (flip false))' %
                            (_new_uuid(), device['uuid'], package['footprint'])],
                   polygons=[_outline_rect(-10.0, -5.0, 10.0, 5.0)])
    root = _write_project(tmp_path, [board], devices=[device], packages=[package])

    copper = unary_union(LibrePCBParser(circle_steps=256).parse_file(str(root))
                         .layers['top_cu']['solid_geometry'])

    stadium_area = 2.0 + math.pi / 4.0
    left = copper.intersection(box(-5.5, -0.6, -2.5, 0.6))
    middle = copper.intersection(box(-1.5, -0.6, 1.5, 0.6))
    circle_area = copper.intersection(box(3.4, -0.6, 4.6, 0.6))
    assert left.area == pytest.approx(stadium_area, rel=1e-3)
    assert left.bounds == pytest.approx((-5.5, -0.5, -2.5, 0.5), abs=1e-6)
    assert middle.area == pytest.approx(stadium_area, rel=1e-3)
    assert middle.bounds == pytest.approx((-1.5, -0.5, 1.5, 0.5), abs=1e-6)
    assert circle_area.area == pytest.approx(math.pi / 4.0, rel=1e-3)


def test_invalid_custom_pad_is_rejected(tmp_path):
    custom = _pad(_new_uuid(), 'top', 'custom', 0.0, 0.0, 0.0, 0.0, 0.0,
                  vertices='(vertex (position 0 0) (angle 0.0))\n'
                           '(vertex (position 1 0) (angle 0.0))')
    package = _package([custom])
    device = _device('U1', package['uuid'])
    board = _board('Custom',
                   devices=['(device %s (lib_device %s) (lib_footprint %s)'
                            ' (position 0 0) (rotation 0) (flip false))' %
                            (_new_uuid(), device['uuid'], package['footprint'])],
                   polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0)])
    root = _write_project(tmp_path, [board], devices=[device], packages=[package])

    parser = LibrePCBParser()
    with pytest.raises(LibrePCBParseError, match='custom pad'):
        parser.parse_file(str(root))
    assert parser.layers == {} and parser.drill_groups == {}


def test_zero_offset_openings_and_tht_paste_follow_native_rules(tmp_path):
    zero = _pad(_new_uuid(), 'top', 'rect', -5.0, 0.0, 0.0, 3.0, 1.0,
                radius=0.0, stop_mask='0.0', solder_paste='0.0')
    custom = _pad(_new_uuid(), 'top', 'custom', 0.0, 0.0, 0.0, 0.0, 0.0,
                  vertices='(vertex (position -0.5 -0.5) (angle 0.0))\n'
                           '(vertex (position 0.5 -0.5) (angle 0.0))\n'
                           '(vertex (position 0.0 0.5) (angle 0.0))',
                  stop_mask='0.0', solder_paste='auto')
    tht = _pad(_new_uuid(), 'top', 'roundrect', 5.0, 0.0, 0.0, 2.0, 2.0,
               holes=[_hole(_new_uuid(), 0.8)], radius=0.0,
               stop_mask='0.0', solder_paste='0.0')
    collapsed = _pad(_new_uuid(), 'top', 'rect', 9.0, 0.0, 0.0, 1.0, 1.0,
                     radius=0.0, stop_mask='0.0', solder_paste='1.0')
    package = _package([zero, custom, tht, collapsed])
    device = _device('U1', package['uuid'])
    board = _board('Openings',
                   devices=['(device %s (lib_device %s) (lib_footprint %s)'
                            ' (position 0 0) (rotation 0) (flip false))' %
                            (_new_uuid(), device['uuid'], package['footprint'])],
                   polygons=[_outline_rect(-12.0, -5.0, 12.0, 5.0)])
    root = _write_project(tmp_path, [board], devices=[device], packages=[package])

    parsed = LibrePCBParser().parse_file(str(root))

    top_mask = unary_union(parsed.layers['top_stop_mask']['solid_geometry'])
    top_paste = unary_union(parsed.layers['top_solder_paste']['solid_geometry'])
    bottom_paste = unary_union(parsed.layers['bot_solder_paste']['solid_geometry'])

    zero_mask = top_mask.intersection(box(-6.6, -0.6, -3.4, 0.6))
    zero_paste = top_paste.intersection(box(-6.6, -0.6, -3.4, 0.6))
    assert zero_mask.area == pytest.approx(3.0, rel=1e-6)
    assert zero_paste.area == pytest.approx(3.0, rel=1e-6)
    assert zero_mask.bounds == pytest.approx((-6.5, -0.5, -3.5, 0.5), abs=1e-6)

    custom_paste = top_paste.intersection(box(-0.6, -0.6, 0.6, 0.6))
    assert custom_paste.area == pytest.approx(0.5, rel=1e-6)

    assert top_mask.intersection(box(4.0, -1.0, 6.0, 1.0)).area == pytest.approx(4.0, rel=1e-6)
    assert bottom_paste.intersection(box(4.0, -1.0, 6.0, 1.0)).area == pytest.approx(4.0, rel=1e-6)
    assert not top_paste.contains(Point(5.0, 0.0))
    assert not top_paste.contains(Point(9.0, 0.0))


def test_unfilled_polygons_do_not_become_solid_fills(tmp_path):
    legend = _outline_rect(-2.0, -2.0, 2.0, 2.0, layer='top_legend')
    hollow = _outline_rect(-2.0, -2.0, 2.0, 2.0, layer='top_cu')
    hollow = hollow.replace('(width 0.0)', '(width 0.2)')
    dot = ('(polygon %s (layer brd_comments) (width 0.4) (fill false) (grab_area false)'
           ' (vertex (position 3 3) (angle 0)))' % _new_uuid())
    board = _board('Shapes', polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0), legend, hollow, dot])
    root = _write_project(tmp_path, [board])

    parsed = LibrePCBParser().parse_file(str(root))

    assert parsed.layers['top_legend']['follow_geometry'][0].is_closed
    assert sum(shape.area for shape in parsed.layers['top_legend']['solid_geometry']) < 0.0001
    assert unary_union(parsed.layers['brd_comments']['solid_geometry']).bounds == pytest.approx((2.8, 2.8, 3.2, 3.2))
    copper = unary_union(parsed.layers['top_cu']['solid_geometry'])
    assert not copper.contains(Point(0.0, 0.0))
    assert 2.5 < copper.area < 4.0


def test_plane_spokes_are_clipped_to_the_allowed_plane_region(tmp_path):
    net = _new_uuid()
    pad = _pad(_new_uuid(), 'top', 'roundrect', 4.5, 0.0, 0.0, 0.7, 0.7, radius=1.0)
    board = _board('Edge',
                   segments=[_segment(net, pads=[pad])],
                   planes=[_plane('top_cu', net, -6.0, -6.0, 6.0, 6.0)],
                   polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0)])
    root = _write_project(tmp_path, [board])

    parsed = LibrePCBParser().parse_file(str(root))
    copper = unary_union(parsed.layers['top_cu']['solid_geometry'])

    assert copper.bounds[2] <= 4.85 + 1e-6
    assert copper.difference(box(-5.0, -5.0, 5.0, 5.0)).area == pytest.approx(0.0, abs=1e-9)
    assert not copper.contains(Point(4.82, 0.35))
    # Native circular pads use diagonal thermal spokes, not cardinal ones.
    assert not copper.contains(Point(4.5, 0.45))
    assert copper.contains(Point(4.22, 0.28))
    assert not copper.contains(Point(4.78, 0.28))  # This spoke cannot reach the clipped plane.


def test_plane_spokes_do_not_bridge_foreign_net_clearance(tmp_path):
    plane_net = _new_uuid()
    foreign_net = _new_uuid()
    first, second = _new_uuid(), _new_uuid()
    pad = _pad(_new_uuid(), 'top', 'roundrect', 0.0, 0.0, 0.0, 1.0, 3.0, radius=0.0)
    foreign = _segment(foreign_net,
                       junctions=[_junction(first, 1.2, -2.0), _junction(second, 1.2, 2.0)],
                       traces=[_trace(_new_uuid(), 'top_cu', 0.2,
                                      '(junction %s)' % first, '(junction %s)' % second)])
    board = _board('Foreign',
                   segments=[_segment(plane_net, pads=[pad]), foreign],
                   planes=[_plane('top_cu', plane_net, -5.0, -5.0, 5.0, 5.0)],
                   polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0)])
    root = _write_project(tmp_path, [board])

    parsed = LibrePCBParser().parse_file(str(root))
    copper = unary_union(parsed.layers['top_cu']['solid_geometry'])

    assert copper.contains(Point(1.2, 1.0))
    assert copper.contains(Point(0.8, 0.0))
    for y in (-1.0, 0.0, 1.0):
        assert not copper.contains(Point(0.95, y))


def test_plane_islands_connectivity_and_priority_clearance(tmp_path):
    empty_net = _new_uuid()
    empty = _board('NoAnchor',
                   planes=[_plane('top_cu', empty_net, -4.0, -4.0, 4.0, 4.0)],
                   polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0)])
    parsed = LibrePCBParser().parse_file(str(_write_project(tmp_path / 'empty', [empty])))
    assert 'top_cu' not in parsed.layers

    high_net, low_net = _new_uuid(), _new_uuid()
    priority = _board('Priority',
                      planes=[_plane('top_cu', high_net, -5.0, -5.0, 0.0, 5.0,
                                     priority=1, keep_islands=True),
                              _plane('top_cu', low_net, -5.0, -5.0, 5.0, 5.0,
                                     priority=0, keep_islands=True)],
                      polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0)])
    parsed = LibrePCBParser().parse_file(str(_write_project(tmp_path / 'priority', [priority])))
    copper = unary_union(parsed.layers['top_cu']['solid_geometry'])
    assert copper.contains(Point(2.0, 0.0))
    assert copper.contains(Point(-2.0, 0.0))
    assert not copper.contains(Point(0.1, 0.0))

    none_net = _new_uuid()
    pad = _pad(_new_uuid(), 'top', 'rect', 0.0, 0.0, 0.0, 2.0, 1.0,
               radius=0.0, stop_mask='off', solder_paste='off')
    none = _board('None',
                  segments=[_segment(none_net, pads=[pad])],
                  planes=[_plane('top_cu', none_net, -4.0, -4.0, 4.0, 4.0,
                                 connect_style='none')],
                  polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0)])
    parsed = LibrePCBParser().parse_file(str(_write_project(tmp_path / 'none', [none])))
    copper = unary_union(parsed.layers['top_cu']['solid_geometry'])
    assert copper.area == pytest.approx(2.0, rel=1e-3)
    assert not copper.contains(Point(3.0, 0.0))


def test_standalone_board_pads_and_text_or_zone_errors(tmp_path):
    net = _new_uuid()
    pad_id, junction_id = _new_uuid(), _new_uuid()
    pad = _pad(pad_id, 'top', 'rect', 0.0, 0.0, 0.0, 2.0, 1.0, radius=0.0)
    board = _board('BoardPad',
                   segments=[_segment(net, pads=[pad], junctions=[_junction(junction_id, 3.0, 0.0)],
                                      traces=[_trace(_new_uuid(), 'top_cu', 0.2,
                                                     '(pad %s)' % pad_id,
                                                     '(junction %s)' % junction_id)])],
                   polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0)])
    parsed = LibrePCBParser().parse_file(str(_write_project(tmp_path / 'pad', [board])))
    copper = unary_union(parsed.layers['top_cu']['solid_geometry'])
    assert copper.contains(Point(0.0, 0.0))
    assert copper.contains(Point(3.0, 0.0))

    copper_text = _board('CopperText', stroke_texts=[_stroke_text('top_cu')],
                         polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0)])
    with pytest.raises(LibrePCBParseError, match='text'):
        LibrePCBParser().parse_file(str(_write_project(tmp_path / 'copper_text', [copper_text])))

    technical_text = _board('TechnicalText', stroke_texts=[_stroke_text('top_legend')],
                            polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0)])
    with pytest.raises(LibrePCBParseError, match='text'):
        LibrePCBParser().parse_file(str(_write_project(tmp_path / 'technical_text', [technical_text])))

    package = _package([_pad(_new_uuid(), 'top', 'roundrect', 0.0, 0.0, 0.0, 1.0, 1.0)],
                       zones=['(zone %s (layer top_cu))' % _new_uuid()])
    device = _device('U1', package['uuid'])
    zoned = _board('Zone',
                   devices=['(device %s (lib_device %s) (lib_footprint %s)'
                            ' (position 0 0) (rotation 0) (flip false))' %
                            (_new_uuid(), device['uuid'], package['footprint'])],
                   polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0)])
    with pytest.raises(LibrePCBParseError, match='zone'):
        LibrePCBParser().parse_file(str(_write_project(tmp_path / 'zone', [zoned],
                                                       devices=[device], packages=[package])))

    too_many = _board('Layers', inner=63, polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0)])
    with pytest.raises(LibrePCBParseError, match='inner layer'):
        LibrePCBParser().parse_file(str(_write_project(tmp_path / 'layers', [too_many])))

    nan_pad = _pad(_new_uuid(), 'top', 'roundrect', 0.0, 0.0, 0.0, 'nan', 1.0)
    package = _package([nan_pad])
    device = _device('U1', package['uuid'])
    finite = _board('Finite',
                    devices=['(device %s (lib_device %s) (lib_footprint %s)'
                             ' (position 0 0) (rotation 0) (flip false))' %
                             (_new_uuid(), device['uuid'], package['footprint'])],
                    polygons=[_outline_rect(-5.0, -5.0, 5.0, 5.0)])
    with pytest.raises(LibrePCBParseError, match='pad width'):
        LibrePCBParser().parse_file(str(_write_project(tmp_path / 'finite', [finite],
                                                       devices=[device], packages=[package])))


def _text_project(root, value, layer='top_legend', font_extra=''):
    text = ('(stroke_text %s (layer %s) (height 9) (stroke_width 0.2)'
            ' (position 0 0) (rotation 0) (align left bottom)'
            ' (letter_spacing 0) (line_spacing 1) (value "%s"))' %
            (_new_uuid(), layer, value))
    board = _board('Text', stroke_texts=[text], polygons=[_outline_rect(-10, -10, 50, 20)])
    root = _write_project(root, [board])
    directory = root / 'resources' / 'fontobene'
    directory.mkdir(parents=True)
    (directory / 'newstroke.bene').write_text(
        'format=FontoBene\nformat_version=1.0.0\n' + font_extra + '\n---\n'
        '[0020]\n~3\n[0041]\n0,0;3,9;6,0\n[0049]\n0,0;0,9\n'
        '[0031]\n0,0;0,9\n[006B]\n0,0;3,9\n[03A9]\n0,0;3,9;6,0\n'
        '[007B]\n0,0;0,9\n[007D]\n0,0;0,9\n', encoding='utf-8')
    return root


def _assert_layer_roundtrip(parsed, layer):
    from appParsers.ParseGerber import Gerber
    from tests.helpers_objects import pcb_import_stub

    app, handler, objects = pcb_import_stub()
    app.options.update(gerber_exp_units='MM', gerber_exp_integer=4, gerber_exp_decimals=6)
    handler.import_pcbdoc_objects('test.lpp', parsed, [layer], [])
    reparsed = Gerber(app)
    assert reparsed.parse_lines(objects[0][2].source_file.splitlines()) != 'fail'
    expected = unary_union(parsed.layers[layer]['solid_geometry'])
    assert expected.symmetric_difference(unary_union(reparsed.solid_geometry)).area < 0.001


def test_technical_text_substitution_and_monospace_geometry(tmp_path):
    root = _text_project(tmp_path, "{{UNKNOWN or 'AI'}} A", font_extra='monospace_width=8')
    parsed = LibrePCBParser().parse_file(root / 'MyProject.lpp')
    follow = parsed.layers['top_legend']['follow_geometry']
    assert len(follow) == 3
    for line, bounds in zip(follow, [(1, 0, 7, 9), (12, 0, 12, 9), (25, 0, 31, 9)]):
        assert line.bounds == pytest.approx(bounds)
    assert 'top_cu' not in parsed.layers
    assert not parsed.warnings
    assert any(tool['type'] == 'C' for tool in parsed.layers['top_legend']['tools'].values())
    _assert_layer_roundtrip(parsed, 'top_legend')
    unresolved = LibrePCBParser().parse_file(_text_project(
        tmp_path / 'unresolved', 'A {{MISSING}} I', font_extra='monospace_width=8'))
    follow = unresolved.layers['top_legend']['follow_geometry']
    assert len(follow) == 2
    assert follow[1].bounds == pytest.approx((28, 0, 28, 9))
    multiline = LibrePCBParser().parse_file(_text_project(
        tmp_path / 'multiline', 'AI\\nI', font_extra='monospace_width=8'))
    for line, bounds in zip(multiline.layers['top_legend']['follow_geometry'],
                            [(1, 9, 7, 18), (12, 9, 12, 18), (4, 0, 4, 9)]):
        assert line.bounds == pytest.approx(bounds)
    escaped = LibrePCBParser().parse_file(_text_project(
        tmp_path / 'escaped', "{{'{{'}}A{{ '}}' }} {{MISSING}} I"))
    assert len(escaped.layers['top_legend']['follow_geometry']) == 6
    missing_font = _text_project(tmp_path / 'missing_font', 'A')
    (missing_font / 'resources' / 'fontobene' / 'newstroke.bene').unlink()
    with pytest.raises(LibrePCBParseError, match='missing embedded font'):
        LibrePCBParser().parse_file(missing_font)


def test_zone_only_blocks_generated_planes_on_selected_layers(tmp_path):
    net = _new_uuid()
    via = _via(_new_uuid(), x=2, y=2)
    zone = ('(zone %s (layer top_cu) (no_planes true) (no_copper true)'
            ' (no_exposure false) (no_devices false) (lock false)'
            ' (vertex (position 1 1) (angle 0)) (vertex (position 4 1) (angle 0))'
            ' (vertex (position 4 4) (angle 0)) (vertex (position 1 4) (angle 0)))' % _new_uuid())
    board = _board('Zones', segments=[_segment(net, vias=[via])],
                   planes=[_plane(layer, net, 0, 0, 10, 10, keep_islands=True)
                           for layer in ('top_cu', 'bot_cu')],
                   polygons=[_outline_rect(0, 0, 10, 10), zone])
    parsed = LibrePCBParser().parse_file(_write_project(tmp_path, [board]))
    top = unary_union(parsed.layers['top_cu']['solid_geometry'])
    bottom = unary_union(parsed.layers['bot_cu']['solid_geometry'])
    assert not top.contains(Point(3, 3))
    assert top.contains(Point(2, 2))  # Keep the authored via inside the zone.
    assert bottom.contains(Point(3, 3))
    assert len(parsed.zones) == 1
    _assert_layer_roundtrip(parsed, 'top_cu')


def test_native_plane_clearance_disable_and_zero_distance(tmp_path):
    net = _new_uuid()
    for clearance, outside, in_hole in [('0', True, True), ('0.000001', False, False)]:
        plane = _plane('top_cu', net, -5, -5, 5, 5, keep_islands=True)
        plane = plane.replace('(min_board_clearance 0.2)', '(min_board_clearance %s)' % clearance)
        plane = plane.replace('(min_npth_clearance 0.2)', '(min_npth_clearance %s)' % clearance)
        board = _board('Clearance', planes=[plane], holes=[_hole(_new_uuid(), 1)],
                       polygons=[_outline_rect(-3, -3, 3, 3)])
        parsed = LibrePCBParser().parse_file(_write_project(tmp_path / clearance, [board]))
        copper = unary_union(parsed.layers['top_cu']['solid_geometry'])
        assert copper.contains(Point(4, 0)) == outside
        assert copper.contains(Point(0, 0)) == in_hole


def test_device_attribute_scopes_and_absolute_overridden_text(tmp_path):
    root = _text_project(tmp_path, 'A')
    text_id = _new_uuid()
    text = ('(stroke_text %s (layer top_names) (height 9) (stroke_width 0.2)'
            ' (position 0 0) (rotation 0) (align left bottom) (letter_spacing 0)'
            ' (value "{{NAME}} {{VALUE}} {{CUSTOM}} {{MPN}} {{BOARD}} {{PROJECT}} {{DEVICE}} {{R}}"))' % text_id)
    package = _package([], stroke_texts=[text.replace('top_names', 'bot_names')])
    device = _device('I', package['uuid'])
    device['text'] = device['text'].replace('(name "I")', '(name "I") (name (locale de_DE) "A")')
    component_id = _new_uuid()
    component = ('(component %s (name "A") (value "{{OTHER}}")'
                 ' (attribute OTHER (type string) (unit none) (value "I"))'
                 ' (attribute CUSTOM (type string) (unit none) (value "A"))'
                 ' (attribute DEVICE (type string) (unit none) (value "I"))'
                 ' (attribute R (type resistance) (unit kiloohm) (value "1"))'
                 ' (device %s (part "I" (manufacturer "A")'
                 ' (attribute CUSTOM (type string) (unit none) (value "I")))))' %
                 (component_id, device['uuid']))
    (root / 'circuit').mkdir()
    (root / 'circuit' / 'circuit.lp').write_text('(librepcb_circuit %s)' % component, encoding='utf-8')
    board = _board('A', devices=[
        '(device %s (lib_device %s) (lib_footprint %s) (position 10 10) (rotation 90)'
        ' (flip true) %s)' % (component_id, device['uuid'], package['footprint'], text)])
    _write_project(root, [board], devices=[device], packages=[package])
    (root / 'project' / 'metadata.lp').write_text(
        '(librepcb_project_metadata (name "I") (version "v1")'
        ' (attribute BOARD (type string) (unit none) (value "I")))', encoding='utf-8')
    (root / 'project' / 'settings.lp').write_text(
        '(librepcb_project_settings (library_locale_order (locale de_DE)))', encoding='utf-8')
    parsed = LibrePCBParser().parse_file(root)
    reference = LibrePCBParser().parse_file(_text_project(tmp_path / 'reference', 'A I I I A I A 1kΩ'))
    assert unary_union(parsed.layers['top_names']['solid_geometry']).equals(
        unary_union(reference.layers['top_legend']['solid_geometry']))
    assert 'bot_names' not in parsed.layers


def test_footprint_zone_mirror_rotation_and_design_only_rules(tmp_path):
    outline = ('(vertex (position 1 1) (angle 0)) (vertex (position 3 1) (angle 0))'
               ' (vertex (position 3 2) (angle 0)) (vertex (position 1 2) (angle 0))')
    zone = ('(zone %s (top true) (inner true) (bottom false) (no_planes true)'
            ' (no_copper false) (no_devices false) (no_exposure false) %s)' % (_new_uuid(), outline))
    placement = ('(zone %s (top false) (inner false) (bottom true) (no_planes false)'
                 ' (no_copper true) (no_devices true) (no_exposure true) %s)' % (_new_uuid(), outline))
    package = _package([], zones=[zone, placement])
    device = _device('U1', package['uuid'])
    board = _board('Zone', inner=1, devices=[
        '(device %s (lib_device %s) (lib_footprint %s) (position 10 10) (rotation 90) (flip true))' %
        (_new_uuid(), device['uuid'], package['footprint'])],
        planes=[_plane(layer, _new_uuid(), 0, 0, 20, 20, keep_islands=True)
                for layer in ('top_cu', 'in1_cu', 'bot_cu')],
        polygons=[_outline_rect(0, 0, 20, 20)])
    parsed = LibrePCBParser().parse_file(_write_project(tmp_path, [board],
                                                       devices=[device], packages=[package]))
    for layer in ('bot_cu', 'in1_cu'):
        assert not unary_union(parsed.layers[layer]['solid_geometry']).contains(Point(8.5, 8))
    assert unary_union(parsed.layers['top_cu']['solid_geometry']).contains(Point(8.5, 8))
    assert parsed.zones[0]['geometry'].bounds == pytest.approx((8, 7, 9, 9))


def test_filled_footprint_circle_includes_stroke_width(tmp_path):
    package = _package([])
    circle = ('(circle %s (layer top_legend) (diameter 2) (width 0.4)'
              ' (fill true) (grab_area false) (position 0 0))' % _new_uuid())
    package['text'] = package['text'].replace('\n )\n)', '\n ' + circle + '\n )\n)')
    device = _device('U1', package['uuid'])
    board = _board('Circle', devices=[
        '(device %s (lib_device %s) (lib_footprint %s) (position 5 5) (rotation 0) (flip false))' %
        (_new_uuid(), device['uuid'], package['footprint'])])
    parsed = LibrePCBParser().parse_file(_write_project(tmp_path, [board],
                                                       devices=[device], packages=[package]))
    assert unary_union(parsed.layers['top_legend']['solid_geometry']).bounds == pytest.approx(
        (3.8, 3.8, 6.2, 6.2))
    _assert_layer_roundtrip(parsed, 'top_legend')
