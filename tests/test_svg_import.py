"""Tests of the clean-room SVG importer (appParsers/SVG). Run: python tests/test_svg_import.py"""
import io
import math
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shapely
from lxml import etree

from appParsers.SVG import SvgImportError, svg_to_shapes

DOC = 'width="100mm" height="50mm" viewBox="0 0 200 100"'


def svg(body, attrs=DOC):
    return '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" %s>%s</svg>' % (
        attrs, body)


def run(body, attrs=DOC, **kw):
    return svg_to_shapes(svg(body, attrs), **kw)


def raw(body, **kw):
    """User-unit import without flip."""
    kw.setdefault('user_units', True)
    kw.setdefault('flip', False)
    attrs = 'viewBox="0 0 20 20"' if kw.pop('attrs_vb', False) else ''
    return svg_to_shapes(svg(body, attrs), **kw)


def total_area(geoms):
    return sum(g.area for g in geoms)


def bounds(geoms):
    return shapely.union_all(geoms).bounds


class TestShapes(unittest.TestCase):
    def test_rect_in_mm(self):
        g = run('<rect x="10" y="10" width="40" height="20"/>')
        self.assertEqual(len(g), 1)
        self.assertAlmostEqual(g[0].area, 200.0, places=6)
        for a, b in zip(g[0].bounds, (5.0, 35.0, 25.0, 45.0)):
            self.assertAlmostEqual(a, b, places=6)


    def test_gerber_object_has_the_outlines_as_follow_paths(self):
        from appParsers.ParseGerber import Gerber
        from tests.helpers_objects import make_app_0b
        gerber = Gerber(make_app_0b())
        gerber.import_svg(svg('<rect x="10" y="10" width="40" height="20"/>'), units='MM')
        self.assertEqual([round(path.length, 6) for path in gerber.follow_geometry], [60.0])

    def test_units(self):
        for attrs in ('width="96px" height="96px"', 'width="1in" height="1in" viewBox="0 0 96 96"',
                      'width="72pt" height="72pt" viewBox="0 0 10 10"'):
            vb = 10.0 if 'pt' in attrs else 96.0
            g = run('<rect width="%s" height="%s"/>' % (vb, vb), attrs)
            self.assertAlmostEqual(g[0].area, 25.4 ** 2, places=4, msg=attrs)


class TestPath(unittest.TestCase):
    def one(self, d, **kw):
        g = raw('<path d="%s"/>' % d, **kw)
        self.assertEqual(len(g), 1, d)
        return g[0]


    def test_arc_semicircle_and_flags(self):
        a = self.one('M0 0 A10 10 0 0 1 20 0 Z', resolution=360)
        self.assertAlmostEqual(a.area, math.pi * 100 / 2, delta=0.1)
        b = self.one('M0 0 a10 10 0 0120 0 z', resolution=360)
        self.assertAlmostEqual(b.area, math.pi * 100 / 2, delta=0.1)
        big = self.one('M0 0 A10 10 0 1 1 10 10 Z', resolution=360)
        small = self.one('M0 0 A10 10 0 0 1 10 10 Z', resolution=360)
        self.assertGreater(big.area, small.area)
        self.assertAlmostEqual(big.area + small.area, math.pi * 100 + 0.0, delta=0.5)

class TestFillRules(unittest.TestCase):
    SAME = 'M0 0H20V20H0Z M5 5H15V15H5Z'
    OPPOSITE = 'M0 0H20V20H0Z M5 5V15H15V5Z'

    def area(self, d, rule):
        return total_area(raw('<path d="%s" fill-rule="%s"/>' % (d, rule)))

    def test_evenodd_makes_hole(self):
        self.assertAlmostEqual(self.area(self.SAME, 'evenodd'), 300.0)

class TestPaint(unittest.TestCase):
    def test_gerber_only_polygons(self):
        body = ('<circle cx="10" cy="10" r="5"/><path d="M0 0 H10" stroke="black" stroke-width="2"/>'
                '<path d="M0 0 H10 V10" fill="none"/><line x1="0" y1="0" x2="5" y2="5" stroke="red"/>')
        g = raw(body, object_type='gerber')
        self.assertTrue(g)
        self.assertTrue(all(p.geom_type == 'Polygon' for p in g))

    def test_fill_and_stroke_union(self):
        g = raw('<rect width="10" height="10" stroke="black" stroke-width="2"/>', object_type='gerber')
        self.assertEqual(len(g), 1)
        self.assertAlmostEqual(g[0].bounds[0], -1.0)
        self.assertGreater(g[0].area, 140.0)

class TestStructure(unittest.TestCase):
    def test_nested_group_rotate_translate(self):
        g = raw('<g transform="translate(10 0)"><g transform="rotate(90)"><rect width="10" height="5"/></g></g>')
        for a, b in zip(g[0].bounds, (5.0, 0.0, 10.0, 10.0)):
            self.assertAlmostEqual(a, b, places=6)

    def test_defs_not_drawn_and_use(self):
        body = ('<defs><rect id="r" width="10" height="10"/></defs>'
                '<use xlink:href="#r" x="20" y="5"/><use href="#r" x="40"/>')
        g = raw(body)
        self.assertEqual(len(g), 2)
        self.assertEqual(sorted(p.bounds[0] for p in g), [20.0, 40.0])

class TestStyle(unittest.TestCase):
    def test_css_class_id_tag_rules(self):
        body = ('<style>rect{fill:none;stroke:#000;stroke-width:2} .thick{stroke-width:4} #one{stroke-width:6}'
                '</style><rect class="thick" width="10" height="10"/><rect id="one" width="10" height="10"/>'
                '<rect width="10" height="10"/>')
        g = raw(body, object_type='gerber')
        self.assertEqual(len(g), 3)
        areas = sorted(p.area for p in g)
        self.assertTrue(areas[0] < areas[1] < areas[2])
        self.assertAlmostEqual(areas[0], 12 * 12 - 8 * 8, places=3)


class TestModern(unittest.TestCase):

    def test_errors(self):
        for bad in ('<svg><rect></svg>', '<html/>', '', 'not a file at all.svg', b'\x00\x01'):
            with self.assertRaises(SvgImportError, msg=repr(bad)):
                svg_to_shapes(bad)
        with self.assertRaises(SvgImportError):
            svg_to_shapes(12345)


def near(geoms, x, y, tol=0.05):
    return [g for g in geoms if abs(g.centroid.x - x) < tol and abs(g.centroid.y - y) < tol]


DRILL_BOARD = (
    '<rect x="0" y="0" width="50" height="40" fill="black"/>'
    '<circle cx="5" cy="5" r="0.5" fill="#fff" stroke="#000" stroke-width="0.1"/>'
    '<circle cx="10" cy="5" r="0.5" fill="white" stroke="black" stroke-width="0.1"/>'
    '<circle cx="15" cy="5" r="1.0" fill="rgb(255,255,255)" stroke="#111" stroke-width="0.1"/>'
    '<ellipse cx="20" cy="5" rx="1" ry="0.5" fill="#fff" stroke="#000" stroke-width="0.1"/>'
    '<circle cx="25" cy="5" r="0.7" fill="#000" stroke="#000" stroke-width="0.1"/>'
    '<circle cx="30" cy="5" r="0.7" fill="#fff"/>'
    '<circle cx="35" cy="5" r="10" fill="#fff" stroke="#000" stroke-width="0.1"/>'
    '<path d="M 40 10 m -0.8 0 a 0.8 0.8 0 1 0 1.6 0 a 0.8 0.8 0 1 0 -1.6 0 z" '
    'fill="#fff" stroke="#000" stroke-width="0.1"/>')
DRILL_DOC = 'width="50mm" height="40mm" viewBox="0 0 50 40"'


class TestDrillMarkers(unittest.TestCase):
    ACCEPTED = [(5.0, 5.0, 1.0), (10.0, 5.0, 1.0), (15.0, 5.0, 2.0), (40.0, 10.0, 1.6)]
    # (x, y, area) of the shapes that must stay in the output
    REJECTED = [(20.0, 5.0, math.pi * 1.0 * 0.5), (25.0, 5.0, math.pi * 0.49),
                (30.0, 5.0, math.pi * 0.49), (35.0, 5.0, math.pi * 100.0)]

    def test_drill_markers_taken_out_and_rest_kept(self):
        drills = []
        shapes = run(DRILL_BOARD, DRILL_DOC, flip=False, drills=drills)
        self.assertEqual(len(drills), len(self.ACCEPTED))
        for got, exp in zip(sorted(drills), self.ACCEPTED):
            for a, b in zip(got, exp):
                self.assertAlmostEqual(a, b, places=3)
        for x, y, _ in self.ACCEPTED:
            self.assertEqual(near(shapes, x, y), [], (x, y))
        for x, y, area in self.REJECTED:
            found = near(shapes, x, y)
            self.assertEqual(len(found), 1, (x, y))
            self.assertAlmostEqual(found[0].area, area, delta=0.02 * area)

XMP_NS = ('xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
          'xmlns:xmpTPg="http://ns.adobe.com/xap/1.0/t/pg/" xmlns:stDim="http://ns.adobe.com/xap/1.0/sType/Dimensions#"')


def illustrator(w='200', h='100', unit='Millimeters', with_xmp=True):
    """Illustrator-like SVG without width/height; the page size is only in the XMP metadata."""
    meta = ''
    if with_xmp:
        meta = ('<metadata><x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF><rdf:Description>'
                '<xmpTPg:MaxPageSize rdf:parseType="Resource"><stDim:w>%s</stDim:w><stDim:h>%s</stDim:h>'
                '<stDim:unit>%s</stDim:unit></xmpTPg:MaxPageSize></rdf:Description></rdf:RDF>'
                '</x:xmpmeta></metadata>' % (w, h, unit))
    return ('<svg xmlns="http://www.w3.org/2000/svg" %s viewBox="0 0 100 50">%s'
            '<rect x="0" y="0" width="100" height="50"/></svg>' % (XMP_NS, meta))


class TestPageSizeFromXmp(unittest.TestCase):
    def test_xmp_page_size_sets_the_scale_and_malformed_falls_back(self):
        g = svg_to_shapes(illustrator(), 'geometry', units='MM', flip=False)
        for a, b in zip(bounds(g), (0.0, 0.0, 200.0, 100.0)):
            self.assertAlmostEqual(a, b, places=3)
        old = svg_to_shapes(illustrator(with_xmp=False), 'geometry', units='MM', flip=False)
        bad = svg_to_shapes(illustrator(w='abc'), 'geometry', units='MM', flip=False)
        for a, b in zip(bounds(bad), bounds(old)):
            self.assertAlmostEqual(a, b, places=6)


class TestSvgDrills(unittest.TestCase):
    @staticmethod
    def import_drills(drills):
        from types import SimpleNamespace
        from appHandlers.appIO import appIO
        made = {}

        def new_object(kind, name, init, **kw):
            obj = SimpleNamespace(tools={}, create_geometry=lambda: None,
                                  regenerate_source=lambda name=None: True)
            init(obj, None)
            made[name] = obj
            return name

        app = SimpleNamespace(app_units='MM', decimals=4, app_obj=SimpleNamespace(new_object=new_object))
        io = SimpleNamespace(app=app, inform=SimpleNamespace(emit=lambda msg: None))
        return appIO.import_svg_drills(io, drills, 'board.svg', plot=False), made

    def test_drills_grouped_by_diameter_in_one_excellon(self):
        name, made = self.import_drills([(5, 35, 1.00001), (10, 35, 1.0), (15, 35, 2.0)])
        self.assertEqual(name, 'board.svg_drills')
        tools = sorted((round(t['tooldia'], 4), len(t['drills'])) for t in made[name].tools.values())
        self.assertEqual(tools, [(1.0, 2), (2.0, 1)])

if __name__ == '__main__':
    unittest.main()
