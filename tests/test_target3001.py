"""Native TARGET manufacturing geometry and shared import workflow."""

from pathlib import Path
import struct
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from shapely.geometry import Point, box
from shapely.ops import unary_union


FIXTURES = Path(__file__).parent / 'fixtures' / 'boards' / 'target3001'
BOARD = FIXTURES / 'IRNAS IoT bank 1.2.T3001'
ADAPTER = FIXTURES / 'X12S_ELRS_Adapter.T3001'
PUMP = FIXTURES / 'circuits' / 'PumpControl_100x100' / 'ESP_PumpControl.T3001'


DEBOUNCER = FIXTURES / 'circuits' / 'INT_debouncer_v1' / 'debouncer.T3001'
THERMOSTAT = FIXTURES / 'project' / 'ESP8266_Thermostat.T3001'


def _board(path, primitives=False):
    """Parse a board once per session. The composed layers do not depend on the primitive
    records, and recording them is the slow part of a large board."""
    from appParsers.ParseTarget3001 import Target3001Parser
    key = (path, primitives)
    if key not in _CACHE:
        app = None if primitives else SimpleNamespace(options={'gerber_board_import_mode': 'regions'})
        _CACHE[key] = Target3001Parser(app=app, circle_steps=128).parse_file(path)
    return _CACHE[key]


def _export(path):
    """The union of a TARGET CAM export (Gerber), in mm."""
    from appParsers.ParseGerber import Gerber
    from shapely.affinity import scale
    from tests.test_sprint_layout import _app

    if path not in _CACHE:
        reference = Gerber(_app('MM'))
        assert reference.parse_file(str(path)) != 'fail'
        expected = unary_union(reference.solid_geometry)
        if reference.units == 'IN':
            expected = scale(expected, xfact=25.4, yfact=25.4, origin=(0, 0))
        _CACHE[path] = expected
    return _CACHE[path]


_CACHE = {}


@pytest.fixture(scope='module')
def parsed():
    return _board(BOARD)


@pytest.fixture(scope='module')
def adapter():
    return _board(ADAPTER, primitives=True)


@pytest.mark.boards
def test_adapter_newer_serialization_imports_saved_geometry(adapter):
    assert adapter.board_outline.bounds == pytest.approx((0, 0, 10.16, 20.955))
    assert {2, 4, 16, 18, 21, 23} == adapter.layers.keys()
    tools = adapter.drill_groups['PTH'].values()
    assert sorted((round(t['tooldia'], 6), len(t['drills'])) for t in tools) == [(0.8, 20), (1.0, 4)]
    assert adapter.serialization_warning is None
    # The PDF shows ELRS rotated up the middle of the adapter.
    lettering = unary_union(adapter.layers[21]['solid_geometry']).intersection(box(4.9, 6.5, 6.9, 14))
    assert lettering.area > 3


@pytest.mark.boards
def test_separate_component_names_and_values_are_included_by_default():
    parsed = _board(DEBOUNCER)
    selected = {parsed.layers[layer]['name']: unary_union(parsed.layers[layer]['solid_geometry'])
                for layer in parsed.default_layers}
    # TARGET keeps these labels separate from the package outlines on layer 21.
    # The normal import must include R1 and its 47K value, not just BSS138.
    assert selected['Component Names Top'].intersection(box(12, 10, 14, 12)).area > 0.1
    assert selected['Component Values Top'].intersection(box(12, 7, 14, 10)).area > 0.1
    assert selected['Component Values Bottom'].area > 10


@pytest.mark.boards
def test_native_outline_and_manufacturing_layers(parsed):
    assert parsed.source_kind == 'target3001'
    assert {2, 16, 23, 4, 18, 5, 19, 7, 21} <= parsed.layers.keys()
    assert parsed.board_outline.bounds == pytest.approx((0, 0, 65, 72.08))
    assert parsed.board_outline.area == pytest.approx(65 * 72.08)
    assert all(unary_union(parsed.layers[layer]['solid_geometry']).area > 0
               for layer in (2, 16, 23, 4, 18, 5, 19, 7, 21))
    expected = _export(FIXTURES / 'Gerber' / 'IRNASIoTbank1.2.PosiTop')
    actual = unary_union(parsed.layers[21]['solid_geometry'])
    # IRNAS (plain) and IDC10 power (ALIGN_RIGHT) both start at their saved
    # baseline origin. Letter shapes are reconstructed, but origins, run
    # extents and the I stem's saved 0.26 mm thickness must match the CAM.
    for window in (box(17, 5.5, 26, 8.5), box(28, 12, 41.8, 14.95)):
        assert actual.intersection(window).bounds == pytest.approx(
            expected.intersection(window).bounds, abs=0.04)
    window = box(17.8, 6.6, 18.5, 6.9)
    assert actual.intersection(window).bounds == pytest.approx(
        expected.intersection(window).bounds, abs=0.001)


@pytest.mark.boards
def test_native_drills_keep_the_saved_diameters_and_positions(parsed):
    tools = parsed.drill_groups['PTH']
    assert sum(len(tool['drills']) for tool in tools.values()) == 433
    holes = {(round(tool['tooldia'], 6), round(point.x, 6), round(point.y, 6))
             for tool in tools.values() for point in tool['drills']}
    assert (0.3, 25.18, 49.0) in holes
    assert (3.1, 46.385, 68.68) in holes


@pytest.mark.boards
def test_planes_clear_mounting_holes_and_the_saved_keepout(parsed):
    for layer in (2, 16):
        copper = unary_union(parsed.layers[layer]['solid_geometry'])
        assert not copper.intersects(Point(46.385, 68.68).buffer(1.7))
        assert not copper.covers(Point(60, 65))


@pytest.mark.boards
@pytest.mark.parametrize('layer,extension', [(23, 'Outline'), (4, 'StopBot'), (5, 'PasteBot'), (21, 'PosiTop')])
def test_unchanged_artwork_matches_target_cam_exports(parsed, layer, extension):
    expected = _export(FIXTURES / 'Gerber' / ('IRNASIoTbank1.2.' + extension))
    actual = unary_union(parsed.layers[layer]['solid_geometry'])
    if layer == 21:
        # Filled circles include the three large discs, connector markers and
        # component polarity dots. They are artwork, not pad-number anchors.
        for x, y, radius in ((46.385, 68.68, 3), (61.785, 3.18, 3), (3.385, 3.18, 3),
                             (41.385, 1.48, 0.781025), (44.285, 14.18, 0.781025),
                             (10.185, 51.08, 0.781025), (42.785, 38.68, 0.781025),
                             (18.431646, 63.841581, 0.4), (43.2, 51, 0.3)):
            assert actual.covers(Point(x, y).buffer(radius - 0.003, quad_segs=32)), (x, y)
            # Clip small dots to their nominal discs to exclude touching text.
            window = Point(x, y).buffer(radius, quad_segs=32)
            if radius == 3:
                # The upper halves avoid adjacent text (C2 at the top disc).
                window = Point(x, y).buffer(3.1, quad_segs=32).intersection(
                    box(x - 3.1, y, x + 3.1, y + 3.1))
            observed = actual.intersection(window)
            wanted = expected.intersection(window)
            # Large discs are raster-filled in this CAM with a 0.150114 mm
            # pen, overshooting the saved radius by up to 0.038 mm. Small
            # flashes have coarser polygonisation than our 128 segments.
            tolerance = 0.04 if radius == 3 else 0.003
            assert observed.hausdorff_distance(wanted) < tolerance, (x, y)
        # The unchanged crystal capsule has four arcs with saved centres.
        window = box(36, 56.3, 48.3, 62)
        actual, expected = actual.intersection(window), expected.intersection(window)
        # TARGET exports these arcs as 14-19 straight chords (about 10 degrees
        # each). Allow 20 um for the chord approximation and its buffered joins.
        assert actual.hausdorff_distance(expected) < 0.02
        return
    # TARGET rounds inch coordinates/apertures to 1e-5 in (0.254 um),
    # and its circle polygonisation differs from FlatCAM's fixed 128 segments.
    tolerance = max(expected.length * 0.0003, expected.area * 0.001)
    assert actual.symmetric_difference(expected).area < tolerance


@pytest.mark.boards
def test_rotated_polygon_pads_match_target_cam_export(parsed):
    expected = _export(FIXTURES / 'Gerber' / 'IRNASIoTbank1.2.StopTop')
    actual = unary_union(parsed.layers[18]['solid_geometry'])
    for x, y in ((26.895, 50.4), (26.895, 47.6), (14.83, 48.495), (14.83, 45.695)):
        window = box(x - 0.5, y - 0.5, x + 0.5, y + 0.5)
        assert actual.intersection(window).symmetric_difference(expected.intersection(window)).area < 0.002


@pytest.mark.parametrize('project,extension,layer_name,tolerance', [
    # Octagon pads chamfer a quarter of the SHORTER side on both axes (2.54 x 1.27 module pads):
    # copper, masks and paste all drew the long side wrong (7.3, 4.3, 7.2, 4.0 and 3.2 mm2).
    # Castellated module pads (SOLDERSTOP=1) are open on both mask sides: 38 openings, 2.58 mm2 each.
    ('circuits/PumpControl_100x100/ESP_PumpControl', 'Top', 'Copper Top', 1.5),
    ('circuits/PumpControl_100x100/ESP_PumpControl', 'Bot', 'Copper Bottom', 1.5),
    ('circuits/PumpControl_100x100/ESP_PumpControl', 'StopTop', 'Solder Mask Top', 1),
    ('circuits/PumpControl_100x100/ESP_PumpControl', 'StopBot', 'Solder Mask Bottom', 1),
    ('circuits/PumpControl_100x100/ESP_PumpControl', 'PasteTop', 'Solder Paste Top', 0.5),
    # Mirrored bottom text: the wide M of "Modul" shifts every following letter.
    ('circuits/INT_debouncer_v1/debouncer', 'ValuesBot', 'Component Values Bottom', 5),
    # A board saved and exported by TARGET 3001! v34 in one session (lowercase .t3001): the
    # signal records end in a net-name string, which shifted every following record.
    ('v34/pic', 'Top', 'Copper Top', 0.15),
    ('v34/pic', 'Bot', 'Copper Bottom', 0.1),
    ('v34/pic', 'StopTop', 'Solder Mask Top', 0.03),
    ('v34/pic', 'StopBot', 'Solder Mask Bottom', 0.03),
    # The silkscreen differs by the three help arrows of the sample board (the CAM export omits them).
    ('v34/pic', 'PosiTop', 'Silkscreen Top', 10.5)])
@pytest.mark.boards
def test_circuit_layers_match_their_target_cam_export(project, extension, layer_name, tolerance):
    board = _board(next((FIXTURES / Path(project).parent).glob(Path(project).name + '.[Tt]3001')))
    expected = _export(FIXTURES / Path(project).parent / 'XGerber' / (Path(project).name + '.' + extension))
    # The NC edition stamps a licence line outside the board into the export.
    xmin, ymin, xmax, ymax = board.board_outline.bounds
    inside = box(xmin - 0.3, ymin - 0.3, xmax + 0.3, ymax + 0.3)
    layer = next(v for v in board.layers.values() if v['name'] == layer_name)
    actual = unary_union(layer['solid_geometry']).intersection(inside)
    assert actual.symmetric_difference(expected.intersection(inside)).area < tolerance


@pytest.mark.boards
def test_v34_board_holes_and_dinfont_labels_match_the_target_cam_export():
    import re
    board = _board(FIXTURES / 'v34' / 'pic.t3001')
    assert board.serialization_warning is None
    assert board.board_outline.bounds == pytest.approx((0, 0, 50.165, 29.845))
    diameters, tool, expected = {}, None, set()
    for line in (FIXTURES / 'v34' / 'XGerber' / 'pic.Drill').read_text().splitlines():
        if match := re.match(r'(T\d+)F\d+S\d+C([\d.]+)', line):
            diameters[match.group(1)] = float(match.group(2))
        elif re.match(r'T\d+$', line):
            tool = diameters[line]
        elif match := re.match(r'X([\d.]+)Y([\d.]+)', line):
            expected.add((tool, round(float(match.group(1)), 3), round(float(match.group(2)), 3)))
    actual = {(round(t['tooldia'], 3), round(p.x, 3), round(p.y, 3))
              for g in board.drill_groups.values() for t in g.values() for p in t['drills']}
    assert len(expected) == 68 and actual == expected
    # DIN labels with the digit 1, the letters R and K: TARGET draws the 1 without a foot (stem on the
    # right, flag at 45 degrees), the R bowl as a half circle down to half the cap height, the K arms from
    # a third of the cap height. The export also holds help arrows of the sample board; windows avoid them.
    export = _export(FIXTURES / 'v34' / 'XGerber' / 'pic.PosiTop')
    names = unary_union([v['solid_geometry'] for v in board.layers.values() if v['name'] == 'Silkscreen Top'])
    names = unary_union(list(names.geoms) if hasattr(names, 'geoms') else [names])
    for window in (box(4.4, 20.2, 6.2, 22.0), box(43.9, 17.1, 45.7, 19.0), box(13.4, 26.9, 15.2, 28.8)):
        assert names.intersection(window).symmetric_difference(export.intersection(window)).area < 0.1, window
    # A text with language variants shows the English one ("Die verschiedenen Farben repraesentieren"
    # is "Different colors represent"), also outside the board; the name texts (IC1 stores '0' as variant)
    # keep their saved text. Letters follow the DIN pitch (a gap of a tenth of the height) and shapes.
    for window, limit in ((box(28.3, -3.4, 43, -2.3), 1.3), (box(28.3, -4.8, 43, -3.5), 1.3),
                          (box(15.5, 7.4, 18.5, 9.4), 0.2)):
        assert names.intersection(window).symmetric_difference(export.intersection(window)).area < limit, window


def test_umlauts_and_sharp_s_are_drawn_in_stroke_text():
    from appParsers.ParseTarget3001 import Target3001Parser, _Item

    parser = Target3001Parser(circle_steps=32)

    def shape(text):
        item = _Item(8, 0, 0, 0.0, 0.0, 21, {}, (text, 1000000, 500000, 0.0, 15, 0, 0, 0, 'DIN-ISO-ANSI'))
        return parser._text_shape(item)[0]

    for letter, base in (('ä', 'a'), ('ö', 'o'), ('ü', 'u'), ('Ä', 'A'), ('Ö', 'O'), ('Ü', 'U')):
        # The two dots sit above the base letter and nothing else moves.
        assert shape(letter).bounds[3] > shape(base).bounds[3] + 0.1, letter
        assert shape(letter).bounds[2] == pytest.approx(shape(base).bounds[2], abs=0.01), letter
    assert shape('ß').area > 0.2
    assert not parser._text_issues


@pytest.mark.boards
def test_arial_text_runs_on_its_width_and_text_variables_are_filled_or_skipped():
    from appParsers.ParseTarget3001 import Target3001Parser

    board = _board(PUMP)
    export = _export(PUMP.parent / 'XGerber' / 'ESP_PumpControl.PosiBot')
    names = unary_union([unary_union(layer['solid_geometry']) for layer in board.layers.values()
                         if layer['name'] in ('Silkscreen Bottom', 'Component Names Bottom',
                                              'Component Values Bottom')])
    # The mirrored title is "!PROJEKT" (the project file name) in ARIAL, 2 x 2 mm: the CAM
    # prints "ESP_PumpControl" 37 mm long, from x = 54.9 down to 18.2.
    band = box(17, 71.6, 56, 74.5)
    assert names.intersection(band).bounds == pytest.approx(export.intersection(band).bounds, abs=1.0)
    # A DIN text runs on its height: "ESP32 C3 Super Mini" (ALIGN_RIGHT) stores a run of 18.67 mm.
    value = unary_union(board.layers[next(k for k, v in board.layers.items()
                                           if v['name'] == 'Component Values Top')]['solid_geometry'])
    assert value.intersection(box(14, 70.5, 40, 74)).bounds[2] == pytest.approx(33.5, abs=0.15)
    # Without a file name the variable has no value: it is skipped with a warning, never drawn as "!PROJEKT".
    anonymous = Target3001Parser(app=SimpleNamespace(options={'gerber_board_import_mode': 'regions'}),
                                 circle_steps=32).parse_bytes(PUMP.read_bytes())
    assert any('!PROJEKT' in warning for warning in anonymous.warnings)


@pytest.mark.boards
def test_copper_text_in_an_unavailable_font_is_drawn_and_text_outside_the_board_is_imported():
    # The thermostat holds a zero-radius arc (a dot), the copper text "PCB v2" in the TARGET font and
    # a licence line outside the board.
    board = _board(THERMOSTAT)
    # The text issues make one warning with a list, not one warning per text.
    issues = [warning for warning in board.warnings if 'texts changed on import' in warning]
    assert len(issues) == 1
    assert '"PCB v2"' in issues[0] and 'Copper Top' in issues[0]
    assert 'outside' not in issues[0]
    assert not any('lies outside the board outline' in warning or 'is not available' in warning
                   for warning in board.warnings)
    top = next(layer for layer in board.layers.values() if layer['name'] == 'Copper Top')
    assert unary_union(top['solid_geometry']).intersects(board.board_outline)
    limit = board.board_outline.buffer(0.3)
    # The licence line outside the board is imported with the other texts.
    bottom = next(layer for layer in board.layers.values() if layer['name'] == 'Copper Bottom')
    assert not unary_union(bottom['solid_geometry']).difference(limit).is_empty
    # Every other layer stays inside the board (the silkscreen keeps text at the corner notches; the
    # bottom mask opens over the licence line).
    for layer in board.layers.values():
        if not layer['name'].startswith(('Silkscreen', 'Copper Bottom', 'Solder Mask Bottom')):
            assert unary_union(layer['solid_geometry']).difference(limit).is_empty, layer['name']


@pytest.mark.boards
@pytest.mark.parametrize('damage', ['truncated', 'record'])
def test_invalid_board_does_not_publish_partial_geometry(damage):
    from appParsers.ParseTarget3001 import Target3001ParseError, Target3001Parser
    data = bytearray(BOARD.read_bytes())
    if damage == 'truncated':
        data = data[:100000]
    else:
        data[827] = 99
    parser = Target3001Parser()
    with pytest.raises(Target3001ParseError):
        parser.parse_bytes(data)
    assert parser.layers == {}
    assert parser.drill_groups == {}


@pytest.fixture(scope='module')
def untested():
    from appParsers.ParseTarget3001 import Target3001Parser

    data = BOARD.read_bytes()
    original = struct.pack('<I', 3) + b'FR4'
    assert data.count(original) == 1
    renamed = data.replace(original, struct.pack('<I', 12) + b'FR4 laminate')
    renamed = bytearray(renamed)
    struct.pack_into('<I', renamed, 0, 10032)
    return Target3001Parser(app=SimpleNamespace(options={'gerber_board_import_mode': 'regions'}),
                            circle_steps=128).parse_bytes(renamed)


@pytest.mark.boards
def test_untested_serialization_and_material_name_keep_manufacturing_geometry(parsed, untested):
    assert any('10032' in warning and '10031' in warning for warning in untested.warnings)
    assert untested.board_outline.equals(parsed.board_outline)
    assert untested.layers.keys() == parsed.layers.keys()
    assert unary_union(untested.layers[2]['solid_geometry']).equals(
        unary_union(parsed.layers[2]['solid_geometry']))


@pytest.mark.boards
@pytest.mark.parametrize('entry,units', [('welcome', 'MM'), ('import', 'IN')])
def test_choosers_import_selected_layers_and_drills_in_project_units(parsed, untested, entry, units):
    from PyQt6 import QtCore, QtWidgets
    from appGUI.ImportDialog import ImportDialog
    from appGUI.WelcomeDialog import WelcomeDialog, recent_files
    from appHandlers.appIO import appIO
    from tests.test_sprint_layout import _app

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    if entry == 'welcome':
        parsed = untested
    app = _app(units)
    app.resource_location = 'assets/resources'
    app.ui = QtWidgets.QWidget()
    app.pdf_tool = app.image_tool = None
    app.get_last_folder = Mock(return_value='')
    app.projects = SimpleNamespace(is_busy=lambda: False,
                                  active=SimpleNamespace(collection=SimpleNamespace(get_list=lambda: [])))
    app.project_filename, app.should_we_save = None, False
    io = app.f_handlers = appIO(app)
    objects = []

    def create(kind, name, initialize, **kwargs):
        obj = SimpleNamespace(obj_options={'name': name}, create_geometry=Mock())
        assert initialize(obj, app) != 'fail'
        objects.append((kind, obj))
        return obj

    app.app_obj.new_object.side_effect = create
    io.export_gerber = Mock(return_value='G04*\nM02*\n')
    io.export_excellon = Mock(return_value='M48\nM30\n')
    dialog = WelcomeDialog(app) if entry == 'welcome' else ImportDialog(app)
    assert dialog.select('target3001') is not False
    assert dialog.selected_key() == 'target3001'
    filename = str(BOARD)
    if entry == 'welcome':
        dialog.open_file(filename)
    else:
        dialog.accept()
        with patch.object(QtWidgets.QFileDialog, 'getOpenFileName', return_value=(filename, '')):
            dialog.run_selected()
    job = app.worker_task.emit.call_args.args[0]
    with patch('appParsers.ParseTarget3001.Target3001Parser.parse_file', return_value=parsed), \
            patch.object(io, 'pcbdoc_parsed') as signal:
        job['fcn'](*job['params'])
    source, result, request = signal.emit.call_args.args

    def choose(selection):
        assert selection.windowTitle() == 'Import Target3001 PCB'
        for checkbox in selection.findChildren(QtWidgets.QCheckBox):
            checkbox.setChecked(checkbox.text() in ('Copper Bottom (2)', 'PTH'))
        selection.accept()
        return QtWidgets.QDialog.DialogCode.Accepted

    messages = []

    def dismiss_warning():
        popup = qapp.activeModalWidget()
        if isinstance(popup, QtWidgets.QMessageBox):
            messages.append(popup.text())
            popup.accept()

    if entry == 'welcome':
        QtCore.QTimer.singleShot(0, dismiss_warning)
    with patch.object(QtWidgets.QDialog, 'exec', choose):
        io.on_pcbdoc_parsed(source, result, request)
    job = app.worker_task.emit.call_args.args[0]
    job['fcn'](*job['params'])
    assert [kind for kind, _ in objects] == ['gerber', 'excellon']
    copper, drills = [obj for _, obj in objects]
    assert copper.obj_options['name'].endswith('_2_Copper Bottom')
    assert all(obj.units == units and obj.source_file for _, obj in objects)
    factor = 1 if units == 'MM' else 1 / 25.4
    assert unary_union(copper.solid_geometry).area == pytest.approx(
        unary_union(parsed.layers[2]['solid_geometry']).area * factor ** 2)
    assert sum(len(t['drills']) for t in drills.tools.values()) == 433
    assert max(t['tooldia'] for t in drills.tools.values()) == pytest.approx(3.1 * factor)
    qapp.processEvents()
    if entry == 'welcome':
        assert len(messages) == 1
        assert '10032' in messages[0] and '10031' in messages[0]
    else:
        assert messages == []
    app.file_opened.emit.assert_called_once_with('target3001', filename)
    app.recent = [{'kind': 'target3001', 'filename': filename}]
    assert recent_files(app, 'target3001') == [filename]
    dialog.close()


@pytest.mark.boards
@pytest.mark.parametrize('units,board', [('MM', ADAPTER), ('IN', ADAPTER), ('MM', PUMP)])
def test_native_artwork_and_drills_survive_export_reimport(adapter, units, board, tmp_path):
    from PyQt6 import QtWidgets
    from appHandlers.appIO import appIO
    from appParsers.ParseExcellon import Excellon
    from appParsers.ParseGerber import Gerber
    from shapely.affinity import scale
    from tests.test_sprint_layout import _app, NativeGerberObject, NativeExcellonObject

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    if board == ADAPTER:
        parsed = adapter
    elif board == PUMP:
        parsed = _board(board, primitives=True)
        # Saved schematic and PCB design-check markers must not prevent CAM
        # import or turn into manufacturing artwork on the error layer (34).
        assert parsed.board_outline.bounds == pytest.approx((0, 0, 70, 85))
        assert 34 not in parsed.layers
        assert sum(len(t['drills']) for t in parsed.drill_groups['PTH'].values()) == 177
    app = _app(units)
    app.options.update({'gerber_circle_steps_mode': 'fixed', 'gerber_circle_steps': 128})
    io = appIO(app)
    objects = {}

    def create(kind, name, initialize, **kwargs):
        obj = NativeGerberObject(name, app) if kind == 'gerber' else NativeExcellonObject(name, app)
        assert initialize(obj, app) != 'fail'
        objects[name] = obj
        return obj

    app.app_obj.new_object.side_effect = create
    app.collection.get_by_name.side_effect = objects.__getitem__
    layers = [2, 16, 4, 18, 23, 5, 19, 7, 21] if units == 'MM' else [16, 18]
    layers = [layer for layer in layers if layer in parsed.layers]
    if board == PUMP:
        layers = parsed.default_layers
    assert io.import_pcbdoc_objects(str(board), parsed, layers, ['PTH']) is None
    factor = 1 if units == 'MM' else 1 / 25.4
    for layer in layers:
        name = '%s_%s_%s' % (board.stem, layer, parsed.layers[layer]['name'])
        filename = tmp_path / ('%s.gbr' % layer)
        io.export_gerber(name, str(filename), local_use=None, use_thread=False)
        reference = Gerber(app)
        assert reference.parse_file(str(filename)) != 'fail'
        assert reference.units == units
        expected = scale(unary_union(parsed.layers[layer]['solid_geometry']),
                         xfact=factor, yfact=factor, origin=(0, 0))
        actual = unary_union(reference.solid_geometry)
        # The standard export rounds vertices/apertures to four decimals.
        tolerance = max(expected.area * 0.0001, expected.length * 0.5e-4)
        assert actual.symmetric_difference(expected).area < tolerance, layer

    filename = tmp_path / 'holes.drl'
    io.export_excellon(board.stem + '_PTH', str(filename), local_use=None, use_thread=False)
    reference = Excellon(app)
    assert reference.parse_file(str(filename)) != 'fail'
    assert reference.units == units
    assert sum(len(tool['drills']) for tool in reference.tools.values()) == sum(
        len(tool['drills']) for tool in parsed.drill_groups['PTH'].values())
    for tool in parsed.drill_groups['PTH'].values():
        actual = min(reference.tools.values(), key=lambda t: abs(t['tooldia'] - tool['tooldia'] * factor))
        assert actual['tooldia'] == pytest.approx(tool['tooldia'] * factor, abs=1e-4)
        assert len(actual['drills']) == len(tool['drills'])
        for point in tool['drills']:
            expected = Point(point.x * factor, point.y * factor)
            assert min(expected.distance(p) for p in actual['drills']) < 1e-4
    qapp.processEvents()
