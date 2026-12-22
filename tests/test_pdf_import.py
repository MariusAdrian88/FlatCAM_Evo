#!/usr/bin/env python
"""Minimal regression tests for PDF import geometry and stream extraction."""

import os
import sys
import zlib
from io import BytesIO
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from shapely import Point, Polygon, box
from shapely.ops import unary_union

from appParsers.ParsePDF import PdfParser
from appParsers.PdfStreamParser import PurePythonPdfParser, PikePdfParser, PdfParserError

# ponytail: tiny synthetic inputs cover the import path without full-board scans.


def _parse(stream, units='INCH'):
    return PdfParser(units=units, resolution=64, abort=False).parse_pdf(stream)


def _all_solids(data):
    geometries = [element['solid'] for layer_nr, layer in data.items() if layer_nr != 0
                  for aperture in layer.values() for element in aperture.get('geometry', [])
                  if 'solid' in element]
    return unary_union(geometries) if geometries else Polygon()


def _make_tool(units='MM'):
    from PyQt6 import QtWidgets

    global _QT_APP
    _QT_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    from appPlugins.ToolPdf.PdfImport import ToolPDF

    tool = ToolPDF.__new__(ToolPDF)
    rendered = []

    class Sink:
        def emit(self, *args):
            pass

    class Progress:
        def new(self, *args):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def new_object(kind, name, init, **kwargs):
        obj = SimpleNamespace(
            regenerate_source=lambda **kwargs: None,
            app=tool.app,
        )
        if kind == 'excellon':
            def add_tool(dia, drills, tool_id):
                obj.tools[tool_id] = {
                    'tooldia': dia,
                    'drills': drills,
                    'solid_geometry': [point.buffer(dia / 2) for point in drills],
                }

            obj.add_tool = add_tool
            obj.create_geometry = lambda: None

        init(obj, tool.app)
        rendered.append(obj)
        return obj

    tool.app = SimpleNamespace(
        app_obj=SimpleNamespace(new_object=new_object),
        proc_container=Progress(),
        file_opened=Sink(),
        inform=Sink(),
        app_units=units,
        log=SimpleNamespace(debug=lambda *args: None, error=lambda *args: None,
                           exception=lambda *args: None),
    )
    return tool, rendered


def test_parser_winding_and_nested_transforms(subtests):
    with subtests.test('even-odd and nonzero winding'):
        for operator, area in (('f*', 300.0), ('f', 400.0)):
            data = _parse('0 0 20 20 re 5 5 10 10 re ' + operator)
            assert _all_solids(data).area * 72 ** 2 == pytest.approx(area, abs=1e-6)

    with subtests.test('nested q/Q transforms'):
        stream = ('q 2 0 0 1 0 0 cm '
                  'q 1 0 0 1 10 0 cm 0 0 5 5 re f Q '
                  '0 0 5 5 re f Q')
        solid = _all_solids(_parse(stream))
        assert tuple(value * 72 for value in solid.bounds) == \
            pytest.approx((0.0, 0.0, 30.0, 5.0), abs=1e-6)
        assert solid.area * 72 ** 2 == pytest.approx(100.0, abs=1e-6)


def test_alternating_colors_make_one_layer_per_color():
    # red pad (drawn twice, as some CAD PDFs do), blue pad, white hole in both,
    # red island in the hole (the same shape as before the hole: it must stay)
    stream = ('1 0 0 rg 0 0 20 20 re f 8 8 4 4 re f 0 0 20 20 re f '
              '0 0 1 rg 30 0 20 20 re f '
              '1 1 1 rg 5 5 40 10 re f '
              '1 0 0 rg 8 8 4 4 re f')
    data = _parse(stream)
    layers = [layer for layer_nr, layer in data.items() if layer_nr != 0]
    assert len(layers) == 2
    solids = [element for layer in layers for aperture in layer.values()
              for element in aperture['geometry'] if 'solid' in element]
    assert len(solids) == 4

    def area(layer):
        painted = Polygon()
        elements = sorted((element for aperture in layer.values()
                           for element in aperture['geometry']), key=lambda element: element['order'])
        for element in elements:
            painted = painted.union(element['solid']) if 'solid' in element \
                else painted.difference(element['clear'])
        return painted.area * 72 ** 2

    red = next(layer for layer in layers if _all_solids({1: layer}).bounds[0] == 0)
    blue = next(layer for layer in layers if layer is not red)
    assert area(red) == pytest.approx(400 - 15 * 10 + 16, abs=1e-6)
    assert area(blue) == pytest.approx(400 - 15 * 10, abs=1e-6)


def test_gerber_export_roundtrip_keeps_holes_and_islands(monkeypatch):
    from appObjects.GerberObject import GerberObject
    from appParsers import gerber_export_plan
    from appParsers.ParseGerber import Gerber
    from test_gerber_parser import MockApp

    stream = ('0 1 0 rg 0 0 20 20 re f '
              '1 1 1 rg 5 5 10 10 re f '
              '0 1 0 rg 7 7 6 6 re f '
              '1 1 1 RG 2 w 0 18 m 20 18 l S')
    data = _parse(stream, units='MM')
    assert [layer for layer in data if layer != 0] == [1]
    tool, rendered = _make_tool()
    tool.layer_rendering_as_gerber('test.pdf', data[1], 1)
    expected = unary_union(rendered[-1].solid_geometry)

    # the records of a PDF layer are its solid_geometry: the export does not compose and compare them (slow on a
    # real board), and writes the same text as the compare would
    composed = []
    real_compose = gerber_export_plan.compose
    monkeypatch.setattr(gerber_export_plan, 'compose', lambda images: composed.append(1) or real_compose(images))
    body = GerberObject.export_gerber(rendered[-1], 4, 6)
    assert not composed
    monkeypatch.setattr(gerber_export_plan, '_records_are_target', lambda images, target: False)
    assert GerberObject.export_gerber(rendered[-1], 4, 6) == body
    assert composed
    text = '%FSLAX46Y46*%\n%MOMM*%\nG01*\n%LPD*%\n' + body + 'M02*\n'
    parser = Gerber(MockApp())
    parser.parse_lines(text.splitlines())
    parsed = unary_union(parser.solid_geometry) if parser.solid_geometry else Polygon()

    assert parsed.symmetric_difference(expected).area == pytest.approx(0.0, abs=5e-3)
    assert parsed.covers(Point(1.0, 1.0))
    assert not parsed.covers(Point(2.0, 2.0))
    assert parsed.covers(Point(3.0, 3.0))
    assert not parsed.covers(Point(10 * 25.4 / 72, 18 * 25.4 / 72))


def test_excellon_filters_and_deduplicates_drills():
    tool, rendered = _make_tool()
    tool.layer_rendering_as_excellon('test.pdf', {0: {'geometry': [
        {'clear': Point(0, 0).buffer(5.0)},
        {'clear': Point(0.002, 0).buffer(0.5)},
        {'clear': Point(0.002, 0).buffer(0.5)},
        {'clear': Point(20, 0).buffer(2.5)},
        {'clear': Point(30, 0).buffer(1.0).envelope},
    ]}}, 0)
    tools = rendered[-1].tools
    counts = {round(spec['tooldia'], 3): len(spec['drills']) for spec in tools.values()}
    assert counts == {1.0: 1, 5.0: 1}
    small = next(spec for spec in tools.values() if spec['tooldia'] < 2)
    assert small['drills'][0].x == pytest.approx(0.002)


def _make_pdf(contents_refs, stream_objects):
    parts = [b'%PDF-1.4\n']
    parts.append(b'1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n')
    parts.append(b'2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n')
    if len(contents_refs) > 1:
        contents = b'[' + b' '.join(b'%d 0 R' % number for number in contents_refs) + b']'
    else:
        contents = b'%d 0 R' % contents_refs[0]
    parts.append(b'3 0 obj\n<< /Type /Page /Parent 2 0 R /Contents ' +
                 contents + b' >>\nendobj\n')
    for number, dictionary, data in stream_objects:
        parts.append(b'%d 0 obj\n<< ' % number + dictionary + b' /Length ' +
                     str(len(data)).encode() + b' >>\nstream\n' + data +
                     b'\nendstream\nendobj\n')
    parts.append(b'%%EOF\n')
    return b''.join(parts)


def test_first_page_contents_are_extracted_in_order(tmp_path):
    first = b'0 0 10 10 re f'
    second = b'100 100 10 10 re f\n(endobj endstream 5 0 obj) Tj'
    pdf = _make_pdf([5, 4], [
        (4, b'/Filter /FlateDecode', zlib.compress(first)),
        (5, b'', second),
        (6, b'', b'unreferenced stream'),
    ])
    path = tmp_path / 'ordered.pdf'
    path.write_bytes(pdf)
    assert PurePythonPdfParser().extract_content_streams(str(path)) == \
        (second + b'\n' + first).decode('ascii')


def _stream(dictionary, data):
    return b'<<' + dictionary + b'/Length %d>>\nstream\n' % len(data) + data + b'\nendstream'


def _xref_pdf(direct, in_stream=None):
    """A PDF 1.5 file with a cross-reference stream (pikepdf needs one); the root is object 1.

    direct: {number: body}; in_stream: {number: (object stream number, index)}.
    """
    in_stream = in_stream or {}
    pdf, offsets = b'%PDF-1.5\n', {}
    for number, body in sorted(direct.items()):
        offsets[number] = len(pdf)
        pdf += b'%d 0 obj\n' % number + body + b'\nendobj\n'
    xref_number = max(list(direct) + list(in_stream)) + 1
    offsets[xref_number] = len(pdf)
    # W [1 4 2]: type 1 = offset in the file, type 2 = index in an object stream
    xref = b'\x00' + bytes(6)
    for number in range(1, xref_number + 1):
        if number in offsets:
            xref += b'\x01' + offsets[number].to_bytes(4, 'big') + bytes(2)
        elif number in in_stream:
            stream_number, index = in_stream[number]
            xref += b'\x02' + stream_number.to_bytes(4, 'big') + index.to_bytes(2, 'big')
        else:
            xref += b'\x00' + bytes(6)
    return pdf + b'%d 0 obj\n' % xref_number + _stream(
        b'/Type /XRef/Root 1 0 R/Size %d/W [1 4 2]' % (xref_number + 1), xref) + \
        b'\nendobj\nstartxref\n%d\n%%%%EOF\n' % offsets[xref_number]


def _square_font():
    """A TrueType font with 1 glyph (gid 1, char 'A'): a square of 400 units, advance 500."""
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.ttGlyphPen import TTGlyphPen

    def glyph(size):
        pen = TTGlyphPen(None)
        if size:
            pen.moveTo((0, 0))
            pen.lineTo((0, size))
            pen.lineTo((size, size))
            pen.lineTo((size, 0))
            pen.closePath()
        return pen.glyph()

    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(['.notdef', 'A'])
    builder.setupCharacterMap({ord('A'): 'A'})
    builder.setupGlyf({'.notdef': glyph(0), 'A': glyph(400)})
    builder.setupHorizontalMetrics({'.notdef': (500, 0), 'A': (500, 0)})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({'familyName': 'Square', 'styleName': 'Regular'})
    builder.setupOS2()
    builder.setupPost()
    output = BytesIO()
    builder.save(output)
    return output.getvalue()


@pytest.mark.parametrize('parser_class', [PurePythonPdfParser])
@pytest.mark.parametrize('font_type', ['TrueType', 'not embedded'])
def test_text_is_imported_as_glyph_outlines(tmp_path, parser_class, font_type):
    parser = parser_class()
    if not parser.is_available():
        pytest.skip('pikepdf is not installed')
    program = _square_font()
    descriptor = b'<</Type /FontDescriptor/FontName /Square/Flags 4/FontBBox [0 0 400 400]' + \
        (b'/FontFile2 7 0 R>>' if font_type != 'not embedded' else b'>>')
    if font_type == 'TrueType':
        font = b'<</Type /Font/Subtype /TrueType/BaseFont /Square/FirstChar 65/LastChar 65' \
               b'/Widths [500]/FontDescriptor 6 0 R>>'
        codes = b'(AA)'
    else:
        font = b'<</Type /Font/Subtype /Type0/BaseFont /Square/Encoding /Identity-H' \
               b'/DescendantFonts [<</Type /Font/Subtype /CIDFontType2/BaseFont /Square' \
               b'/CIDSystemInfo <</Registry (Adobe)/Ordering (Identity)/Supplement 0>>' \
               b'/FontDescriptor 6 0 R/CIDToGIDMap /Identity/W [1 [500]]>>]>>'
        codes = b'<00010001>'
    # 2 glyphs of 4 pt at 10 pt size, a second line invisible (Tr 3)
    page = b'BT /F1 10 Tf 1 0 0 1 20 30 Tm ' + codes + b' Tj 3 Tr 0 -20 Td ' + codes + b' Tj ET'
    pdf = _xref_pdf({
        1: b'<</Type /Catalog/Pages 2 0 R>>',
        2: b'<</Type /Pages/Count 1/Kids [3 0 R]>>',
        3: b'<</Type /Page/Parent 2 0 R/MediaBox [0 0 100 100]'
           b'/Resources <</Font <</F1 5 0 R>>>>/Contents 4 0 R>>',
        4: _stream(b'', page),
        5: font,
        6: descriptor,
        7: _stream(b'/Length1 %d' % len(program), program),
    })
    path = tmp_path / 'text.pdf'
    path.write_bytes(pdf)

    pdf_parser = PdfParser(units='INCH', resolution=64, abort=False)
    solid = _all_solids(pdf_parser.parse_pdf(parser.extract_content_streams(str(path))))

    if font_type == 'not embedded':
        assert solid.is_empty
        assert 'text' in pdf_parser.unsupported_features
    else:
        assert tuple(value * 72 for value in solid.bounds) == \
            pytest.approx((20.0, 30.0, 29.0, 34.0), abs=1e-6)
        assert solid.area * 72 ** 2 == pytest.approx(32.0, abs=1e-6)


@pytest.mark.parametrize('parser_class', [PurePythonPdfParser, PikePdfParser])
def test_object_stream_page_with_form_xobject_is_extracted(tmp_path, parser_class):
    parser = parser_class()
    if not parser.is_available():
        pytest.skip('pikepdf is not installed')
    # PDF 1.5 layout: the catalog, the page tree and the page live in a compressed
    # object stream, and the page draws its artwork through a Form XObject. The line
    # width of the trace comes only from an ExtGState (/LW), with no 'w' operator.
    bodies = [
        (1, b'<</Type /Catalog/Pages 2 0 R>>'),
        (2, b'<</Type /Pages/Count 1/Kids [3 0 R]>>'),
        (3, b'<</Type /Page/Parent 2 0 R/Resources 6 0 R/Contents 5 0 R>>'),
        (6, b'<</XObject <</P0 4 0 R>>/ExtGState <</G1 8 0 R>>>>'),
        (8, b'<</CA 1/LW 2/LC 0>>'),
    ]
    header, data = [], b''
    for number, body in bodies:
        header.append(b'%d %d' % (number, len(data)))
        data += body + b'\n'
    header = b' '.join(header) + b'\n'
    objstm = zlib.compress(header + data)
    form = zlib.compress(b'0 0 10 10 re f /G1 gs 0 20 m 10 20 l S')
    page = b'q /P0 Do Q'
    direct = {
        4: _stream(b'/Type /XObject/Subtype /Form/BBox [0 0 10 10]/Matrix [1 0 0 1 5 5]'
                   b'/Filter /FlateDecode', form),
        5: _stream(b'', page),
        7: _stream(b'/Type /ObjStm/N 5/First %d/Filter /FlateDecode' % len(header), objstm),
    }
    in_stream = {number: (7, index) for index, (number, _) in enumerate(bodies)}
    path = tmp_path / 'objstm.pdf'
    path.write_bytes(_xref_pdf(direct, in_stream))

    content = parser.extract_content_streams(str(path))

    # pad 5..15 x 5..15 and the 2 pt wide trace along y = 25
    solid = _all_solids(_parse(content))
    min_y, max_y = solid.bounds[1] * 72, solid.bounds[3] * 72
    assert (min_y, max_y) == pytest.approx((5.0, 26.0), abs=1e-6)


def test_encrypted_pdf_is_rejected(tmp_path):
    pdf = _make_pdf([4], [(4, b'', b'0 0 10 10 re\nf')])
    pdf = pdf.replace(b'%%EOF', b'trailer\n<< /Encrypt 9 0 R >>\n%%EOF')
    path = tmp_path / 'encrypted.pdf'
    path.write_bytes(pdf)
    with pytest.raises(PdfParserError, match='Encrypted'):
        PurePythonPdfParser().extract_content_streams(str(path))


def test_stop_cancels_a_long_pdf_parse(tmp_path):
    # the parser of the plugin kept the value of the abort flag at the plugin install (False): Stop could not cancel
    # a long parse
    from PyQt6 import QtCore, QtWidgets
    from appCommon.Common import GracefulException
    from appHandlers.appIO import appIO
    from appPlugins.ToolPdf.PdfImport import ToolPDF
    from tests.helpers_objects import make_app_0b

    global _QT_APP
    _QT_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    app = make_app_0b()
    tool = ToolPDF(app)
    path = tmp_path / 'board.pdf'
    path.write_bytes(b'%PDF-1.4')

    def extract(filename, stop):
        app.abort_flag = stop     # the user presses Stop while the file is read
        return '0 0 10 10 re f\n' * 2000

    for stop in (True, False):
        app.abort_flag = False    # (the application resets it when it is idle again)
        tool.pdf_stream_parser = SimpleNamespace(name='test', is_available=lambda: True,
                                                 extract_page_streams=lambda filename: [extract(filename, stop)])
        if stop:
            with pytest.raises(GracefulException):
                tool.open_pdf(str(path))
        else:
            tool.open_pdf(str(path))
            page = tool.pdf_parsed['board.pdf']['pages'][0]
            assert _all_solids(page).area == pytest.approx(100 * (25.4 / 72) ** 2)
        # the promise is gone: the rendering of the files (also of a next import) can start
        assert tool.parsing_promises == []

    # a Stop after the file is read and before its layers are made: the flag is cleared by then
    class Signals(QtCore.QObject):
        cleanup = QtCore.pyqtSignal()

    signals, jobs = Signals(), []
    app.cleanup = signals.cleanup
    app.worker_task = SimpleNamespace(emit=jobs.append)
    app.pdf_tool = tool
    tool.periodic_check = lambda period: None
    for pressed in (True, False):
        appIO.import_pdf(SimpleNamespace(app=app, worker_task=app.worker_task), str(path))
        job = jobs.pop()
        job['fcn'](*job['params'])
        if pressed:
            app.cleanup.emit()
        tool.periodic_check_handler()
        assert bool(jobs) is not pressed
        jobs.clear()


def _reportlab_pdf(path, kinds):
    """A 200 x 200 pt PDF with one page per kind: 'rect' (red), 'circle' (green at 100, 100, r 20) or 'blank'."""
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=(200, 200))
    for kind in kinds:
        if kind == 'rect':
            c.setFillColorRGB(1, 0, 0)
            c.rect(10, 10, 50, 50, fill=1, stroke=0)
        elif kind == 'circle':
            c.setFillColorRGB(0, 1, 0)
            c.circle(100, 100, 20, fill=1, stroke=0)
        c.showPage()
    c.save()
    return str(path)


def _open_pdf(filename, parser=None, options=None):
    """Open and render a PDF with the stub app of _make_tool; returns {object name: object}."""
    tool, _ = _make_tool()
    named = {}
    orig_new_object = tool.app.app_obj.new_object

    def new_object(kind, name, init, **kwargs):
        obj = orig_new_object(kind, name, init, **kwargs)
        named[name] = obj
        return obj

    from appParsers.ParsePDF import PdfParser

    tool.app.app_obj.new_object = new_object
    tool.app.abort_flag = False
    tool.app.worker_task = SimpleNamespace(emit=lambda d: d['fcn'](*d['params']))
    tool.parsing_promises = []
    tool.pdf_parsed = {}
    tool.pdf_decompressed = {}
    tool.parser = PdfParser(units='MM', resolution=64, abort=False, options=options)
    tool.pdf_stream_parser = parser or PurePythonPdfParser()
    tool.check_thread = SimpleNamespace(stop=lambda: None)
    tool.open_pdf(filename)
    tool.periodic_check_handler()
    return named


@pytest.mark.parametrize('enabled', [None, False])
def test_circle_to_drill_keeps_smallest_bores_and_artwork(tmp_path, enabled):
    from reportlab.pdfgen import canvas

    path = tmp_path / 'circles.pdf'
    c = canvas.Canvas(str(path), pagesize=(200, 200))
    c.setFillColorRGB(0, 0, 1)
    c.circle(40, 40, 10, fill=1, stroke=0)
    c.setFillColorRGB(0.7, 0.5, 0)
    c.circle(40.001, 40, 3, fill=1, stroke=0)
    # A duplicate in another colour must not add another drill.
    c.setFillColorRGB(1, 0, 0)
    c.circle(40.001, 40, 3, fill=1, stroke=0)
    c.setStrokeColorRGB(0, 1, 0)
    c.setLineWidth(2)
    c.circle(100, 40, 4, fill=0, stroke=1)
    c.setFillColorRGB(1, 1, 1)
    c.circle(150, 40, 2, fill=1, stroke=0)
    c.setFillColorRGB(0, 0, 0)
    c.rect(20, 100, 10, 10, fill=1, stroke=0)
    c.ellipse(80, 100, 100, 110, fill=1, stroke=0)
    c.save()

    options = None if enabled is None else {'pdf_circle_to_drill': enabled}
    named = _open_pdf(str(path), options=options)
    drills = named['circles.pdf_0'].tools
    diameters = sorted(tool['tooldia'] for tool in drills.values())
    scale = 25.4 / 72
    expected = [4, 6, 8] if enabled is None else [4]
    assert diameters == pytest.approx([dia * scale for dia in expected], abs=0.001)
    assert all(len(tool['drills']) == 1 for tool in drills.values())
    # Enabling circle conversion adds drills without removing the copper pads.
    artwork = unary_union([geometry for obj in named.values() if hasattr(obj, 'solid_geometry')
                           for geometry in obj.solid_geometry])
    assert artwork.covers(Point(40 * scale, 40 * scale))


def test_circle_to_drill_respects_clips_and_keeps_intersecting_holes(tmp_path):
    from reportlab.pdfgen import canvas

    path = tmp_path / 'clipped.pdf'
    c = canvas.Canvas(str(path), pagesize=(200, 200))
    c.circle(40, 40, 5, fill=1, stroke=1)
    c.circle(48, 40, 5, fill=1, stroke=0)
    c.saveState()
    clip = c.beginPath()
    clip.rect(100, 0, 100, 200)
    c.clipPath(clip, stroke=0)
    c.circle(90, 40, 3, fill=1, stroke=0)
    c.circle(100, 80, 5, fill=1, stroke=0)
    c.restoreState()
    c.save()

    drills = _open_pdf(str(path))['clipped.pdf_0'].tools
    assert len(drills) == 1
    tool = next(iter(drills.values()))
    assert tool['tooldia'] == pytest.approx(10 * 25.4 / 72, abs=0.001)
    assert sorted(point.x for point in tool['drills']) == pytest.approx([40 * 25.4 / 72, 48 * 25.4 / 72])


def test_page_suffixes_blank_page_and_failing_page(subtests,tmp_path):
    with subtests.test('each page gets its suffix and a blank page gives nothing'):
        named = _open_pdf(_reportlab_pdf(tmp_path / 'three.pdf', ['rect', 'blank', 'circle']))
        assert any('_p1' in name for name in named)
        assert any('_p3' in name for name in named)
        assert not any('_p2' in name for name in named)
        page3 = [obj for name, obj in named.items() if '_p3' in name and hasattr(obj, 'solid_geometry')]
        assert len(page3) == 1
        drills = named['three.pdf_0_p3'].tools
        assert next(iter(drills.values()))['tooldia'] == pytest.approx(40 * 25.4 / 72, abs=0.001)
        # the circle of page 3 (80..120 pt on both axes) in mm
        assert unary_union(page3[0].solid_geometry).bounds == pytest.approx(
            (80 * 25.4 / 72, 80 * 25.4 / 72, 120 * 25.4 / 72, 120 * 25.4 / 72), abs=0.05)

    with subtests.test('a failing page does not stop the other pages'):
        class FailingFirstPage(PurePythonPdfParser):
            def extract_page_streams(self, filename):
                pages = super().extract_page_streams(filename)
                pages[0] = PdfParserError('boom')
                return pages

        named = _open_pdf(_reportlab_pdf(tmp_path / 'three.pdf', ['rect', 'blank', 'circle']), FailingFirstPage())
        assert any('_p3' in name for name in named)
        assert not any('_p1' in name for name in named)


def _mm(*values_pt):
    return tuple(value * 25.4 / 72 for value in values_pt)


def test_stroke_is_cut_to_the_clip_rectangle():
    # a 100 mm line under a clip rectangle that spans the 40..60 mm band
    stream = '0 0 0 RG 2 w q 113.3858 -20 56.6929 40 re W n 0 0 m 283.4646 0 l S Q'
    min_x, _, max_x, _ = _all_solids(_parse(stream, units='MM')).bounds
    assert (min_x, max_x) == pytest.approx((40.0, 60.0), abs=1e-3)


@pytest.mark.parametrize('parser_class', [PurePythonPdfParser])
def test_form_xobject_clip_is_scoped_to_the_form(tmp_path, parser_class):
    parser = parser_class()
    if not parser.is_available():
        pytest.skip('pikepdf is not installed')
    # P0 is painted under a clip set outside it; P1 sets its own clip, which must end with P1
    page = b'q 0 0 10 10 re W n /P0 Do Q /P1 Do 60 60 10 10 re f'
    pdf = _xref_pdf({
        1: b'<</Type/Catalog/Pages 2 0 R>>',
        2: b'<</Type/Pages/Count 1/Kids [3 0 R]>>',
        3: b'<</Type/Page/Parent 2 0 R/MediaBox [0 0 100 100]'
           b'/Resources <</XObject <</P0 5 0 R/P1 6 0 R>>>>/Contents 4 0 R>>',
        4: _stream(b'', page),
        5: _stream(b'/Type/XObject/Subtype/Form/BBox [0 0 100 100]', b'0 0 30 30 re f'),
        6: _stream(b'/Type/XObject/Subtype/Form/BBox [0 0 100 100]',
                   b'50 50 5 5 re W n 50 50 8 8 re f'),
    })
    path = tmp_path / 'form_clip.pdf'
    path.write_bytes(pdf)
    solid = _all_solids(_parse(parser.extract_content_streams(str(path))))
    # 10 x 10 of P0 + 5 x 5 of P1 + the 10 x 10 square after both forms
    assert solid.area * 72 ** 2 == pytest.approx(225.0, abs=1e-6)


def _layered_pdf(path, content, config, props=b'', xobjects=b'', extra=None):
    """One page with the OCGs Top (5 0 R) and Notes (6 0 R); config is the body of the /D dictionary."""
    direct = {
        1: b'<</Type/Catalog/Pages 2 0 R/OCProperties <</OCGs [5 0 R 6 0 R]/D ' + config + b'>>>>',
        2: b'<</Type/Pages/Count 1/Kids [3 0 R]>>',
        3: b'<</Type/Page/Parent 2 0 R/MediaBox [0 0 100 100]/Contents 4 0 R'
           b'/Resources <</Properties <</Top 5 0 R/Notes 6 0 R' + props + b'>>' + xobjects + b'>>>>',
        4: _stream(b'', content),
        5: b'<</Type/OCG/Name (Top)>>',
        6: b'<</Type/OCG/Name (Notes)>>',
    }
    direct.update(extra or {})
    path.write_bytes(_xref_pdf(direct))
    return str(path)


def _drawn(named):
    geometries = []
    for obj in named.values():
        geometries.extend(obj.solid_geometry if isinstance(obj.solid_geometry, list) else [obj.solid_geometry])
    return unary_union(geometries)


@pytest.mark.parametrize('config', [
    b'<</BaseState/ON/OFF [6 0 R]>>',
], ids=['notes-off'])
def test_hidden_layer_content_is_not_imported(tmp_path, config):
    content = b'/OC /Top BDC 10 10 30 30 re f EMC /OC /Notes BDC 60 60 20 20 re f EMC'
    named = _open_pdf(_layered_pdf(tmp_path / 'layers.pdf', content, config))
    assert _drawn(named).bounds == pytest.approx(_mm(10, 10, 40, 40), abs=1e-3)


if __name__ == '__main__':
    sys.exit(pytest.main([__file__]))
