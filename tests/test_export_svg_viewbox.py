"""
appIO.export_svg(): the viewBox of the SVG has to contain the drawing.

The exported shapes keep their FlatCAM coordinates and are put in a group with ``transform="scale(1,-1)"`` so that
the Y axis points up in Inkscape and similar programs. After the flip the drawing spans y from ``-ymax`` to ``-ymin``,
so the viewBox has to start at ``-ymax``. It started at ``ymin - height``, which is the same value only when
``ymin == 0``: for every other drawing the viewBox did not contain the drawing and a viewer showed an empty page.
"""

import re
import xml.etree.ElementTree as ET
from unittest.mock import MagicMock, Mock

import pytest
from PyQt6 import QtWidgets
from shapely.geometry import LineString, box
from shapely.ops import unary_union

from appHandlers.appIO import appIO
from appParsers.SVG.reader import svg_to_shapes
from camlib import Geometry
from tests.helpers_objects import make_app_0b as make_app  # noqa: F401,E402

NUMBER = re.compile(r'-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?')


@pytest.fixture(scope='module')
def qt_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _app_with_geometry(geometry, kind='geometry', units='MM', app_options=None):
    """A headless app whose collection holds one object named 'geo': a Geometry, or a Gerber for kind='gerber'."""
    app = make_app(**(app_options or {}))
    app.new_project_signal = Mock()
    app.file_opened = Mock()
    app.file_saved = Mock()
    app.proc_container = MagicMock()

    obj = Geometry(app)
    obj.kind = kind
    obj.units = units
    obj.solid_geometry = geometry
    if kind == 'geometry':
        obj.tools = {1: {'solid_geometry': geometry}}
    app.collection = Mock()
    app.collection.get_by_name.return_value = obj
    return app


def _export(qt_app, geometry, tmp_path, kind='geometry', units='MM', scale_stroke_factor=0.0, app_options=None):
    """Export a Geometry (or a Gerber) with appIO.export_svg() and return the path of the file."""
    app = _app_with_geometry(geometry, kind, units=units, app_options=app_options)
    path = tmp_path / 'out.svg'
    assert appIO(app).export_svg('geo', str(path), scale_stroke_factor=scale_stroke_factor) != 'fail'
    return path


def _view_box(path):
    root = ET.parse(str(path)).getroot()
    x, y, width, height = (float(v) for v in root.get('viewBox').split())
    return x, y, width, height


def _flipped_content_bounds(path):
    """The bounds of the drawing after the group transform scale(1,-1): what a viewer shows."""
    root = ET.parse(str(path)).getroot()
    group = [e for e in root.iter() if e.tag.endswith('}g') or e.tag == 'g'][0]
    assert group.get('transform') == 'scale(1,-1)'
    xs, ys = [], []
    for element in group.iter():
        data = element.get('d') or element.get('points') or ''
        numbers = [float(v) for v in NUMBER.findall(data)]
        xs += numbers[0::2]
        ys += numbers[1::2]
    return min(xs), -max(ys), max(xs), -min(ys)


# (xmin, ymin, xmax, ymax); the 2nd starts below y = 0
BOXES = [(-5, -30, 7, -10)]


@pytest.mark.parametrize('bounds', BOXES)
def test_the_exported_file_is_read_back_with_the_same_size_and_orientation(qt_app, tmp_path, bounds):
    # a rectangle with a small box at its lower left corner and one at its upper right corner: not symmetric, so a
    # mirrored or moved drawing is noticed
    original = box(*bounds).union(box(bounds[0], bounds[1], bounds[0] + 1, bounds[1] + 3))
    original = original.union(box(bounds[2] - 2, bounds[3] - 1, bounds[2], bounds[3]))
    path = _export(qt_app, [original], tmp_path)

    # a Geometry object is exported as its outlines
    imported = unary_union(svg_to_shapes(str(path), object_type='geometry', units='MM'))

    # a FlatCAM export keeps the position: the drawing comes back at its original place, not mirrored
    expected = original.boundary
    assert imported.bounds == pytest.approx(expected.bounds, abs=1e-6)
    assert imported.hausdorff_distance(expected) == pytest.approx(0, abs=1e-6)


@pytest.mark.parametrize('kind', ['gerber'])
def test_a_gerber_or_an_excellon_is_exported_as_black_fills_of_its_real_size(qt_app, tmp_path, kind):
    # a copper area with a hole and a pad (or a slot and a drill): they came out as thin pale green outlines
    copper = box(10, 20, 40, 30).difference(box(24, 24, 26, 26)).union(box(45, 20, 48, 23))
    path = _export(qt_app, [copper], tmp_path, kind=kind)

    text = path.read_text()
    assert 'fill="#000000"' in text
    assert 'fill="none"' not in text
    assert '#66cc99' not in text.lower()

    # read back as a Gerber: the same filled area with its hole, nothing added by a stroke
    imported = unary_union(svg_to_shapes(str(path), object_type='gerber', units='MM'))
    assert imported.symmetric_difference(copper).area == pytest.approx(0, abs=1e-3)


def test_a_metric_export_rounds_the_physical_size_to_two_decimals_and_the_rest_to_four(qt_app, tmp_path):
    # issue #111: LaserPecker Design Space misreads a physical size with more than two decimals; the other
    # numbers (viewBox, coordinates, stroke widths) keep four decimals, trailing zeros are stripped
    geometry = box(0.4755000025, 1.23456789, 25.5745, 39.33356789)
    path = _export(qt_app, [geometry], tmp_path, scale_stroke_factor=0.123456789)

    text = path.read_text()
    root = ET.parse(str(path)).getroot()
    # 25.098999... x 38.099 mm at two decimals, with the trailing zero stripped
    assert root.get('width') == '25.1mm'
    assert root.get('height') == '38.1mm'
    assert root.get('viewBox') == '0.4755 -39.3336 25.099 38.099'
    # a coordinate and the stroke width (2 x the scale factor) at four decimals
    assert '25.5745,1.2346' in text
    assert 'stroke-width="0.2469"' in text
    assert '25.0989999' not in text
    # nothing else in the document changes: the flip group, the outline style and the opacity stay as they were
    assert 'transform="scale(1,-1)"' in text
    assert '#66cc99' in text
    assert 'opacity="0.8"' in text

    # the rounded text still reads back as the same outline: within the two-decimal rounding of the physical
    # size, which scales the viewBox on re-import, and the four-decimal rounding of the coordinates
    imported = unary_union(svg_to_shapes(str(path), object_type='geometry', units='MM'))
    assert imported.hausdorff_distance(geometry.boundary) < 5e-3


def test_an_imperial_export_rounds_the_physical_size_to_four_and_the_rest_to_five(qt_app, tmp_path):
    # issue #111: by default the physical size of an inch export has four decimals and the viewBox,
    # the coordinates and the stroke widths five; trailing zeros are stripped
    geometry = box(0.123456, 0.111111, 2.345678, 3.456789)
    path = _export(qt_app, [geometry], tmp_path, units='IN', scale_stroke_factor=0.123456789)

    text = path.read_text()
    root = ET.parse(str(path)).getroot()
    assert root.get('width') == '2.2222in'
    assert root.get('height') == '3.3457in'
    assert root.get('viewBox') == '0.12346 -3.45679 2.22222 3.34568'
    assert '2.34568,0.11111' in text
    assert 'stroke-width="0.24691"' in text


@pytest.mark.parametrize('units, geometry, width, viewbox', [
    # a nonzero size smaller than one step of the physical precision is kept at one step, not rounded to zero
    ('MM', box(0, 0, 0.004, 10), '0.01mm', '0 -10 0.004 10'),
    ('IN', box(0, 0, 0.000001, 10), '0.0001in', '0 -10 0.00001 10'),
])
def test_a_tiny_nonzero_size_is_not_rounded_to_zero(qt_app, tmp_path, units, geometry, width, viewbox):
    path = _export(qt_app, [geometry], tmp_path, units=units)

    root = ET.parse(str(path)).getroot()
    assert root.get('width') == width
    assert root.get('viewBox') == viewbox


# (units, preference overrides, geometry, width, height, viewBox)
CUSTOM_DECIMALS = [
    # more decimals than the defaults, in both unit systems
    ('MM', {'svg_export_physical_decimals_mm': 3, 'svg_export_geometry_decimals_mm': 6},
     box(0.4755000025, 1.23456789, 25.5745, 39.33356789), '25.099mm', '38.099mm',
     '0.4755 -39.333568 25.099 38.099'),
    ('IN', {'svg_export_physical_decimals_in': 2, 'svg_export_geometry_decimals_in': 3},
     box(0.123456, 0.111111, 2.345678, 3.456789), '2.22in', '3.35in', '0.123 -3.457 2.222 3.346'),
    # zero decimals is a real value, not a missing one: whole numbers, no decimal point
    ('MM', {'svg_export_physical_decimals_mm': 0, 'svg_export_geometry_decimals_mm': 0},
     box(0.4755000025, 1.23456789, 25.5745, 39.33356789), '25mm', '38mm', '0 -39 25 38'),
]


@pytest.mark.parametrize('units, app_options, geometry, width, height, viewbox', CUSTOM_DECIMALS)
def test_custom_svg_export_decimals(qt_app, tmp_path, units, app_options, geometry, width, height, viewbox):
    path = _export(qt_app, [geometry], tmp_path, units=units, app_options=app_options)

    root = ET.parse(str(path)).getroot()
    assert root.get('width') == width
    assert root.get('height') == height
    assert root.get('viewBox') == viewbox


# (units, convert to millimeters, geometry, width, height, viewBox, a coordinate, the stroke width)
IN_MILLIMETERS = [
    # unchecked: an inch export stays in inches throughout
    ('IN', False, box(0, 0, 1.234567, 2), '1.2346in', '2in', '0 -2 1.23457 2', '1.23457,0', '0.24691'),
    # checked: one unit system only, everything converted by 25.4 and rounded with the metric precision
    ('IN', True, box(0, 0, 1.234567, 2), '31.36mm', '50.8mm', '0 -50.8 31.358 50.8', '31.358,0', '6.2716'),
    # checked on a metric object: already millimeters, nothing is converted twice
    ('MM', True, box(0, 0, 10, 20), '10mm', '20mm', '0 -20 10 20', '10,0', '0.2469'),
]


@pytest.mark.parametrize('units, in_mm, geometry, width, height, viewbox, coordinate, stroke', IN_MILLIMETERS)
def test_export_svg_in_millimeters_converts_the_whole_document(qt_app, tmp_path, units, in_mm,
                                                               geometry, width, height, viewbox, coordinate, stroke):
    bounds_before = geometry.bounds
    path = _export(qt_app, [geometry], tmp_path, units=units, scale_stroke_factor=0.123456789,
                   app_options={'svg_export_in_mm': in_mm})

    text = path.read_text()
    root = ET.parse(str(path)).getroot()
    assert root.get('width') == width
    assert root.get('height') == height
    assert root.get('viewBox') == viewbox
    assert coordinate in text
    # the stroke width is a length too: converted with the rest, at the geometry precision of its units
    assert 'stroke-width="%s"' % stroke in text
    # dimensionless values are never converted
    assert 'opacity="0.8"' in text
    # the object itself is not changed by the conversion
    assert geometry.bounds == bounds_before


def _render(geometry, tmp_path, ftype):
    """Render a Geometry object with appIO.export_object_image() and return the path of the file."""
    return _render_kind(geometry, tmp_path, ftype, 'geometry')


def _render_kind(geometry, tmp_path, ftype, kind):
    """Render an object of the kind with appIO.export_object_image() and return the path of the file."""
    path = tmp_path / f'out.{ftype}'
    appIO(_app_with_geometry(geometry, kind)).export_object_image('geo', str(path), ftype, use_thread=False)
    return path


def test_png_export_draws_filled_dark_shapes_on_white_at_300_dpi_and_real_size(qt_app, tmp_path):
    # a 30 x 10 mm copper area with a hole: the image has to show the area filled, the hole and the space around it
    # white; it showed only a thin pale outline in an image of 113 x 38 pixels at 96 DPI
    copper = box(10, 20, 40, 30).difference(box(24, 24, 26, 26))
    path = _render([copper], tmp_path, 'png')

    assert path.read_bytes().startswith(b'\x89PNG')
    Image = pytest.importorskip('PIL.Image')
    image = Image.open(str(path))
    dpi = image.info.get('dpi')
    image = image.convert('L')
    width, height = image.size
    # the file records its DPI: the 30 x 10 mm area plus the margin of 1 mm on each side is shown at its real size
    assert dpi is not None
    assert dpi[0] == pytest.approx(300, abs=0.1)
    assert width / dpi[0] * 25.4 == pytest.approx(32.0, abs=0.2)
    assert height / dpi[1] * 25.4 == pytest.approx(12.0, abs=0.2)
    assert image.getpixel((width // 2, height // 2)) > 200                  # the hole
    assert image.getpixel((width // 4, height // 2)) < 50                   # the copper
    assert image.getpixel((1, 1)) > 200                                     # the margin


def test_png_export_keeps_a_narrow_clearance_between_gerber_traces_open(qt_app, tmp_path):
    # 2 traces with a clearance of 0.2 mm (2.4 pixels at 300 DPI): a stroke around the copper closed the clearance
    traces = [box(0, 0, 20, 1), box(0, 1.2, 20, 2.2)]
    path = _render_kind(traces, tmp_path, 'png', 'gerber')

    Image = pytest.importorskip('PIL.Image')
    image = Image.open(str(path)).convert('L')
    dpi = 300 / 25.4
    x = int((1 + 10) * dpi)                         # the margin of 1 mm, then the middle of the traces
    # the PNG has y down: the clearance at y = 1.1 mm is 1 mm + 2.2 mm - 1.1 mm below the top
    y = int((1 + 2.2 - 1.1) * dpi)
    assert image.getpixel((x, y)) > 200
    assert image.getpixel((x, int((1 + 0.5) * dpi))) < 50               # the upper trace
