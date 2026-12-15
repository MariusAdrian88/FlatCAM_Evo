


# ======================================================================
# merged from tests/test_affine_geometry.py
# ======================================================================
import os
import sys
import time
import unittest

import pytest
import shapely.affinity as affinity
from shapely.geometry import (Point, LineString, LinearRing, Polygon, MultiPolygon, MultiLineString,
                              GeometryCollection, MultiPoint)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import camlib  # noqa: E402
from camlib import (affine_geometry, affine_geometry_many, affine_rotate_matrix, affine_scale_matrix,  # noqa: E402
                    affine_skew_matrix, affine_mirror_matrix, affine_translate_matrix, map_geometry)

ORIGIN = (3.5, -2.25)

CASES = [
    ('rotate', lambda g: affinity.rotate(g, 37.0, origin=ORIGIN), affine_rotate_matrix(37.0, ORIGIN)),
    ('rotate90', lambda g: affinity.rotate(g, 90.0, origin=ORIGIN), affine_rotate_matrix(90.0, ORIGIN)),
    ('scale', lambda g: affinity.scale(g, 1.7, 0.4, origin=ORIGIN), affine_scale_matrix(1.7, 0.4, ORIGIN)),
    ('skew', lambda g: affinity.skew(g, 12.0, -7.0, origin=ORIGIN), affine_skew_matrix(12.0, -7.0, ORIGIN)),
    ('mirror_x', lambda g: affinity.scale(g, 1.0, -1.0, origin=ORIGIN), affine_mirror_matrix('X', ORIGIN)),
    ('mirror_y', lambda g: affinity.scale(g, -1.0, 1.0, origin=ORIGIN), affine_mirror_matrix('Y', ORIGIN)),
    ('translate', lambda g: affinity.translate(g, 4.0, -9.5), affine_translate_matrix(4.0, -9.5)),
]


def make_geoms():
    poly = Polygon([(0, 0), (10, 0), (10, 10), (0, 10)], [[(2, 2), (4, 2), (4, 4), (2, 4)]])
    return {
        'point': Point(1, 2),
        'line': LineString([(0, 0), (1, 1), (5, 2)]),
        'ring': LinearRing([(0, 0), (1, 0), (1, 1), (0, 0)]),
        'poly_holes': poly,
        'multipoly': MultiPolygon([poly, Polygon([(20, 20), (21, 20), (21, 21)])]),
        'multiline': MultiLineString([[(0, 0), (1, 1)], [(5, 5), (6, 7)]]),
        'multipoint': MultiPoint([(0, 0), (3, 4)]),
        'collection': GeometryCollection([Point(1, 1), LineString([(0, 0), (2, 2)]), poly]),
        'line3d': LineString([(0, 0, 5), (1, 1, 6), (5, 2, 7)]),
        'empty': Polygon(),
    }


class TestAffineGeometry(unittest.TestCase):

    def assert_same(self, got, exp):
        if exp is None:
            self.assertIsNone(got)
            return
        if isinstance(exp, list):
            self.assertIsInstance(got, list)
            self.assertEqual(len(got), len(exp))
            for g, e in zip(got, exp):
                self.assert_same(g, e)
            return
        if not hasattr(exp, 'geom_type'):
            self.assertIs(got, exp)
            return
        self.assertEqual(got.geom_type, exp.geom_type)
        self.assertEqual(got.has_z, exp.has_z)
        if exp.is_empty:
            self.assertTrue(got.is_empty)
        else:
            self.assertTrue(got.equals_exact(exp, 1e-9), '%s != %s' % (got.wkt, exp.wkt))
            if exp.has_z:
                self.assertEqual(got.wkt.count(' '), exp.wkt.count(' '))

    def test_single_geometries(self):
        for name, ref, matrix in CASES:
            for gname, g in make_geoms().items():
                with self.subTest(op=name, geom=gname):
                    self.assert_same(affine_geometry(g, matrix), ref(g))

    def test_nested_and_mixed_lists(self):
        g = make_geoms()
        obj = [g['poly_holes'], [g['line'], None, [g['point'], g['multipoly']]], None, 7, g['collection'], []]
        for name, ref, matrix in CASES:
            with self.subTest(op=name):
                self.assert_same(affine_geometry(obj, matrix), map_geometry(obj, ref))


# ======================================================================
# merged from tests/test_bounds_vectorized.py
# ======================================================================
"""Vectorized bounds() of Geometry / Gerber / Excellon must equal the old recursive walkers, edge cases included."""
import os
import sys
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402
from shapely import Point, Polygon, LineString, MultiPolygon, GeometryCollection, box  # noqa: E402

from camlib import Geometry, list_total_bounds  # noqa: E402
from appParsers.ParseExcellon import Excellon  # noqa: E402
from tests.helpers_objects import make_app_0b as make_app  # noqa: F401,E402

INF = (np.inf, np.inf, -np.inf, -np.inf)


def old_rec(obj):
    """The old recursive walker (Geometry flavour)."""
    if type(obj) is list:
        r = list(INF)
        for k in obj:
            subs = [old_rec(v) for v in k.values()] if type(k) is dict else (
                [] if getattr(k, 'is_empty', False) else [old_rec(k)])
            for s in subs:
                r = [min(r[0], s[0]), min(r[1], s[1]), max(r[2], s[2]), max(r[3], s[3])]
        return tuple(r)
    return obj.bounds


class ListTotalBoundsTest(unittest.TestCase):
    def test_matches_old_walker(self):
        cases = [
            [], [[], []], [Polygon()], [GeometryCollection()],
            [box(0, 0, 1, 2)],
            [Polygon(), [Polygon(), box(0, 0, 1, 2)], {'a': [box(-1, -1, 0, 0)], 'b': box(5, 5, 6, 7)}],
            [LineString([(0, 0), (5, -2)]), [LineString([(1, 1), (2, 9)])]],
            [GeometryCollection([box(0, 0, 1, 1), Point(9, 9)]), Point(-3, 2)],
            [MultiPolygon([box(0, 0, 1, 1), box(4, 4, 5, 5)])],
        ]
        for case in cases:
            got = list_total_bounds(case)
            self.assertEqual(got, old_rec(case), case)
            self.assertTrue(all(type(v) is float for v in got))

class ObjectBoundsTest(unittest.TestCase):
    def geometry(self):
        g = Geometry(make_app())
        g.tools = {}
        return g

    def test_geometry_single(self):
        g = self.geometry()
        expect = {None: (0, 0, 0, 0)}
        g.solid_geometry = None
        self.assertEqual(g.bounds(), expect[None])
        g.solid_geometry = []
        self.assertEqual(g.bounds(), INF)
        g.solid_geometry = box(0, 0, 3, 4)
        self.assertEqual(g.bounds(), (0.0, 0.0, 3.0, 4.0))
        g.solid_geometry = [Polygon(), [box(0, 0, 1, 2)], {'k': [box(5, 5, 6, 7)]}]
        self.assertEqual(g.bounds(), (0.0, 0.0, 6.0, 7.0))
        g.solid_geometry = [[], None]
        with self.assertRaises(AttributeError):
            g.bounds()

    def test_excellon(self):
        e = Excellon(make_app())
        self.assertEqual(e.bounds(), (0, 0, 0, 0))
        e.solid_geometry = []
        e.tools = {1: {'solid_geometry': [Point(1, 1).buffer(1), Polygon()]},
                   2: {'solid_geometry': [[Point(5, 5).buffer(2)], {'x': [box(9, 9, 10, 10)]}]}}
        self.assertEqual(e.bounds(), (0.0, 0.0, 10.0, 10.0))
        e.tools = {1: {'solid_geometry': []}}
        self.assertEqual(e.bounds(), INF)
        e.tools = {1: {'solid_geometry': [Point(1, 1).buffer(1), None]}}
        with self.assertRaises(AttributeError):
            e.bounds()


# ======================================================================
# merged from tests/test_rtree_storage_ties.py
# ======================================================================
"""AppRTreeStorage.nearest(): on ties the first inserted point wins, whatever way the index was built."""
import unittest

from shapely.geometry import LineString, Point

from camlib import AppRTreeStorage


def make_storage(objs, bulk):
    storage = AppRTreeStorage()
    storage.get_points = lambda g: [g.coords[0]]
    if bulk:
        storage.insert_many(objs)
    else:
        for o in objs:
            storage.insert(o)
    return storage


def walk(storage, start):
    order = []
    pt = start
    while True:
        try:
            pt, obj = storage.nearest(pt)
        except StopIteration:
            return order
        order.append(pt)
        storage.remove(obj)


class TestRTreeStorageTies(unittest.TestCase):

    def test_ties_give_lowest_id(self):
        # 4 points at distance 1 from the origin
        pts = [(1, 0), (0, 1), (-1, 0), (0, -1)]
        for bulk in (False, True):
            objs = [Point(p) for p in pts]
            storage = make_storage(objs, bulk)
            pt, obj = storage.nearest((0, 0))
            self.assertIs(obj, objs[0], 'bulk=%s' % bulk)
            self.assertEqual(pt, (1, 0))
            objs = [LineString([p, (p[0] + 5, p[1] + 5)]) for p in pts]
            storage = make_storage(objs, bulk)
            self.assertIs(storage.nearest((0, 0))[1], objs[0])

    def test_grid_walk_same_for_both_builds(self):
        pts = [(x * 1.0, y * 1.0) for y in range(30) for x in range(30)]
        orders = [walk(make_storage([Point(p) for p in pts], bulk), (0.0, 0.0)) for bulk in (False, True)]
        self.assertEqual(len(orders[0]), 900)
        self.assertEqual(orders[0], orders[1])


# ======================================================================
# merged from tests/test_geometry_transforms.py
# ======================================================================
"""
camlib.Geometry / GeometryObject / CNCjob transforms (scale, mirror, rotate, skew): the vectorized versions give the
same coordinates as the shapely.affinity reference and keep the container shape.
"""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

import shapely
from shapely import affinity
from shapely.geometry import LinearRing, LineString, MultiPolygon, Point, Polygon, box

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from appObjects.GeometryObject import GeometryObject
from camlib import CNCjob, Geometry
from tests.helpers_objects import make_app_0b as make_app  # noqa: F401,E402


def sample():
    return [box(0, 0, 2, 3), None,
            [Polygon([(1, 1), (4, 1), (4, 5)]), [LineString([(0, 0, 1), (3, 4, 2)]), Point(2, 2)]],
            MultiPolygon([box(5, 5, 6, 6), box(7, 7, 9, 9)]),
            LineString([(0, 0, 5), (1, 1, 6), (2, 0, 7)])]


def reference(obj, fn, any_iterable):
    if type(obj) is list or (any_iterable and isinstance(obj, tuple)):
        return [reference(g, fn, any_iterable) for g in obj]
    if obj is None:
        return None
    return fn(obj)


def same(test, a, b):
    if isinstance(a, list):
        test.assertIsInstance(b, list)
        test.assertEqual(len(a), len(b))
        for x, y in zip(a, b):
            same(test, x, y)
    elif a is None:
        test.assertIsNone(b)
    else:
        test.assertEqual(type(a), type(b))
        test.assertEqual(shapely.has_z(a), shapely.has_z(b))
        test.assertTrue(shapely.equals_exact(a, b, tolerance=1e-9), (a.wkt, b.wkt))
        if shapely.has_z(a):
            test.assertEqual(shapely.get_coordinates(a, include_z=True).tolist().__len__(),
                             shapely.get_coordinates(b, include_z=True).tolist().__len__())
            for ca, cb in zip(shapely.get_coordinates(a, include_z=True), shapely.get_coordinates(b, include_z=True)):
                test.assertAlmostEqual(ca[2], cb[2], places=9)


def build():
    from unittest.mock import patch
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        geo = GeometryObject('paths', make_app())
    geo.tools = {1: {'solid_geometry': sample(), 'data': {}}, 2: {'solid_geometry': box(1, 1, 3, 3)},
                 3: {'solid_geometry': []}}
    return geo


OPS = {
    'rotate': (lambda g: g.rotate(30, (5, 7)), lambda s: affinity.rotate(s, 30, origin=(5, 7)), True),
    'skew': (lambda g: g.skew(10, 20, (3, 4)), lambda s: affinity.skew(s, 10, 20, origin=(3, 4)), True),
    'mirror_x': (lambda g: g.mirror('X', (2, 2)), lambda s: affinity.scale(s, 1, -1, origin=(2, 2)), False),
    'mirror_y': (lambda g: g.mirror('Y', (2, 2)), lambda s: affinity.scale(s, -1, 1, origin=(2, 2)), False),
    'obj_scale': (lambda g: GeometryObject.scale(g, 1.5, 0.5, (1, 2)),
                  lambda s: affinity.scale(s, 1.5, 0.5, origin=(1, 2)), False),
}


class TestGeometryTransforms(unittest.TestCase):

    def test_tools_match_shapely(self):
        for name, (op, ref, any_it) in OPS.items():
            with self.subTest(op=name):
                geo = build()
                op(geo)
                same(self, reference(sample(), ref, any_it), geo.tools[1]['solid_geometry'])
                same(self, ref(box(1, 1, 3, 3)), geo.tools[2]['solid_geometry'])
                self.assertEqual(geo.tools[3]['solid_geometry'], [])
                self.assertEqual(geo.tools[1]['data'], {})

    def test_cncjob_transforms(self):
        for name, method, ref in (
                ('rotate', lambda j: CNCjob.rotate(j, 30, (5, 7)), lambda s: affinity.rotate(s, 30, origin=(5, 7))),
                ('skew', lambda j: CNCjob.skew(j, 10, 20, (3, 4)),
                 lambda s: affinity.skew(s, 10, 20, origin=(3, 4))),
                ('mirror', lambda j: CNCjob.mirror(j, 'Y', (2, 2)),
                 lambda s: affinity.scale(s, -1, 1, origin=(2, 2)))):
            with self.subTest(op=name):
                geoms = [LineString([(0, 0), (3, 4)]), box(1, 1, 2, 2), Point(2, 2)]
                job = SimpleNamespace(
                    app=make_app(), gcode_parsed=[{'geom': g, 'kind': ['C', 'F']} for g in geoms],
                    create_geometry=lambda: None, _affine_gcode_parsed=CNCjob._affine_gcode_parsed,
                    tools={}, gcode='', steps_per_circle=16, xy_toolchange=None, xy_end=None,
                    gcode_imported=False)
                job.tools = {1: {'gcode_parsed': job.gcode_parsed}}
                job._fixed_points = lambda j=job: CNCjob._fixed_points(j)
                job._transform = lambda matrix, j=job: CNCjob._transform(j, matrix)
                job._transform_native = lambda matrix, j=job: CNCjob._transform_native(j, matrix)
                method(job)
                for d, g in zip(job.gcode_parsed, geoms):
                    same(self, ref(g), d['geom'])
                    self.assertEqual(d['kind'], ['C', 'F'])


# ------------------------------------------------------------------------------------------------------------
# CNCJob: the G-code text follows the geometry
# ------------------------------------------------------------------------------------------------------------

def _imported_job(tmp_path, units='MM'):
    from tests.test_cncjob_export_gcode import _open_gcode, MILL_FILE
    return _open_gcode(tmp_path, MILL_FILE, units=units)[1], MILL_FILE


def _native_job(gcode='G00 X10.0000 Y0.0000\nG01 X10.0000 Y5.0000\n'):
    from unittest.mock import patch
    from appObjects.CNCJobObject import CNCJobObject

    geo = [{'geom': LineString([(10, 0), (10, 5)]), 'kind': ['C', 'S']}]
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        job = CNCJobObject('job', make_app())
    job.obj_options['type'] = 'Geometry'
    job.tools = {1: {'gcode': gcode, 'gcode_parsed': geo, 'solid_geometry': [],
                     'data': {'tools_mill_ppname_g': 'default'}}}
    job.gcode_parsed = geo
    return job


def test_offset_of_an_imported_job_moves_the_text_and_the_plot_together(tmp_path):
    from appParsers.ParseGCode import parse_gcode

    job, original = _imported_job(tmp_path)
    job.gcode = ''

    job.offset((5.0, 2.0))

    # X10 has no decimal point and still moves; the line endings and the order of the lines are kept
    assert 'G1 X15.0000 Y3.0000 F200\r\n' in job.gcode
    assert job.gcode.count('\r\n') == original.count('\r\n')
    assert job.tools[1]['gcode'] + job.tools[2]['gcode'] == job.gcode
    assert job.gcode_parsed == job.tools[1]['gcode_parsed'] + job.tools[2]['gcode_parsed']
    reparsed = parse_gcode(job.gcode)['tools'][1]['solid_geometry']
    assert shapely.unary_union(reparsed).bounds == shapely.unary_union(job.tools[1]['solid_geometry']).bounds
    # the cutting moves of the file (1, 1)-(10, 1) and (3, 3)-(3, 9), moved
    plotted = shapely.unary_union([g['geom'] for g in job.gcode_parsed if g['kind'][0] == 'C']).bounds
    assert plotted == pytest.approx((1 + 5, 1 + 2, 10 + 5, 9 + 2))


def test_cncjob_bounds_include_every_stored_tool():
    job = _native_job()
    job.tools[1]['solid_geometry'] = [LineString([(-5, -2), (1, 1)])]
    job.tools[2] = {'solid_geometry': [LineString([(10, 3), (20, 8)])]}

    assert job.bounds() == (-5, -2, 20, 8)


def test_rotate_of_a_native_job_changes_the_exported_gcode_and_the_plot():
    job = _native_job()

    job.rotate(90, (0, 0))

    text = job.export_gcode(to_file=True).getvalue()
    assert 'G00 X0.0000 Y10.0000' in text and 'G01 X-5.0000 Y10.0000' in text
    assert job.gcode_parsed[0]['geom'].coords[:] == pytest.approx(np.array([(0, 10), (-5, 10)]))
    assert shapely.get_coordinates(job.solid_geometry[0]).ravel().tolist() == pytest.approx([0, 10, -5, 10])


def test_imported_job_with_a_subprogram_is_not_moved_and_tells_the_user(tmp_path):
    job, _ = _imported_job(tmp_path)
    job.gcode = job.gcode + 'M98 P1000\r\n'
    next(iter(job.tools.values()))['gcode'] += 'M98 P1000\r\n'
    text, plotted = job.gcode, [g['geom'].wkt for g in job.gcode_parsed]
    job.app.inform.reset_mock()

    job.rotate(90, (0, 0))
    job.offset((5.0, 0.0))

    # the text and the plot stay together, unchanged
    assert job.gcode == text and [g['geom'].wkt for g in job.gcode_parsed] == plotted
    errors = [c.args[0] for c in job.app.inform.emit.call_args_list if c.args[0].startswith('[ERROR_NOTCL]')]
    assert len(errors) == 2 and 'subprograms' in errors[0]


def _menu_job(history=False):
    """
    A native job selected in a stub app and the AppObjectOps of that app (Edit -> Flip / Rotate / Skew). The path is
    an L: (10, 0) -> (10, 5) -> (14, 5), bounding box center (12, 2.5), lower left corner (10, 0).
    """
    from unittest.mock import MagicMock
    from appHandlers.appHistory import HistoryManager
    from appHandlers.appObjectOps import AppObjectOps

    path = [(10, 0), (10, 5), (14, 5)]
    job = _native_job('G00 X10.0000 Y0.0000\nG01 X10.0000 Y5.0000\nG01 X14.0000 Y5.0000\n')
    job.gcode_parsed = job.tools[1]['gcode_parsed'] = [{'geom': LineString(path), 'kind': ['C', 'S']}]
    job.tools[1]['solid_geometry'] = [LineString(path)]
    job.plot = Mock()
    job.set_offset_values = Mock()
    assert job.regenerate_source() is True
    app = job.app
    app.collection = SimpleNamespace(get_selected=lambda: [job], get_list=lambda: [job])
    app.ui, app.resource_location = MagicMock(), ''
    if history:
        app.headless, app.projects = False, SimpleNamespace(is_busy=lambda: False)
        app.history = HistoryManager(app, collection=app.collection)
    return job, AppObjectOps(app)


def test_menu_flip_of_a_cncjob_updates_the_saved_gcode_also_after_undo_redo():
    # 'Save CNC Code' writes source_file: it must follow the flip, and the Undo step must keep the matching text
    job, ops = _menu_job(history=True)
    old = job.source_file

    ops.on_flipy()
    flipped = job.source_file
    assert 'G01 X14.0000 Y0.0000' in job.tools[1]['gcode']
    assert 'G01 X14.0000 Y0.0000' in flipped and flipped == job.regenerate_source(store=False)

    assert job.app.history.undo() and job.source_file == old
    assert job.app.history.redo() and job.source_file == flipped


def test_a_closed_contour_erosion_that_splits_keeps_every_piece():
    geo = Geometry(make_app())
    geo.kind = 'geometry'
    geo.geo_steps_per_circle = 64
    geo.solid_geometry = LinearRing([(0, 0), (4, 0), (4, 1), (6, 1), (6, 0), (10, 0), (10, 4),
                                     (6, 4), (6, 3), (4, 3), (4, 4), (0, 4)])
    assert geo.buffer(-1, 'mitre', None) is None
    assert len(geo.solid_geometry) == 2
    assert all(isinstance(part, LinearRing) for part in geo.solid_geometry)
    assert sorted(Polygon(part).area for part in geo.solid_geometry) == pytest.approx([4.0, 4.0])


def test_geometry_unit_conversion_preserves_each_tool_geometry_and_data(subtests):
    for exact in (False, True):
        with subtests.test(mode='exact' if exact else 'import'):
            _check_geometry_unit_conversion(exact)


def _check_geometry_unit_conversion(exact):
    from copy import deepcopy
    from unittest.mock import patch

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        geo = GeometryObject('board', make_app())
    geo.units = 'MM'
    if not exact:
        geo.ui_disconnect = Mock()
    geo.tools = {
        1: {'tooldia': 6.0, 'solid_geometry': [LineString([(0, 0), (25.4, 12.7)])],
            'data': {'tools_mill_tooldia': 6.0, 'tools_mill_vtipdia': 0.2,
                     'tools_mill_feedrate': 254.0, 'tools_mill_feedrate_z': 25.4,
                     'tools_mill_travelz': 5.0, 'tools_mill_startz': None,
                     'tools_mill_milling_advance': 0.254, 'tools_mill_milling_overlap': 10.0,
                     'tools_mill_milling_method': 'pocket',
                     'tools_mill_endxy': '25.4, 50.8', 'tools_mill_toolchangexy': '',
                     'cutz': -1.0, 'extra': {'preserve': [1]}}, 'custom': {'uid': 1}},
        2: {'tooldia': 3.0, 'solid_geometry': [Point(50.8, 25.4)],
            'data': {'tools_mill_cutz': -2.54, 'tools_mill_vtipangle': 60,
                     'tools_mill_endxy': '0.0, 0.0', 'tools_mill_toolchangexy': '(50.8, 25.4)'},
            'custom': {'uid': 2}},
    }
    original = deepcopy(geo.tools)
    conversion = {'exact': True} if exact else {}
    assert geo.convert_units('IN', **conversion) == pytest.approx(1 / 25.4)
    assert geo.tools[1]['tooldia'] == pytest.approx(
        6 / 25.4 if exact else round(6 / 25.4, geo.decimals), rel=1e-12)
    assert list(geo.tools) == [1, 2]
    assert geo.tools[1]['solid_geometry'][0].coords[:] == pytest.approx(np.array([(0, 0), (1, 0.5)]))
    assert geo.tools[2]['solid_geometry'][0].coords[:] == pytest.approx(np.array([(2, 1)]))
    first, second = geo.tools[1]['data'], geo.tools[2]['data']
    assert first['tools_mill_tooldia'] == pytest.approx(6 / 25.4)
    assert first['tools_mill_vtipdia'] == pytest.approx(0.2 / 25.4)
    assert first['tools_mill_feedrate'] == pytest.approx(10)
    assert first['tools_mill_feedrate_z'] == pytest.approx(1)
    assert first['tools_mill_travelz'] == pytest.approx(5 / 25.4)
    assert first['tools_mill_milling_advance'] == pytest.approx(0.254 / 25.4)
    assert first['tools_mill_milling_overlap'] == 10.0 and first['tools_mill_milling_method'] == 'pocket'
    assert first['cutz'] == pytest.approx(-1 / 25.4)
    assert first['tools_mill_startz'] is None and first['tools_mill_toolchangexy'] == ''
    assert [float(v) for v in first['tools_mill_endxy'].split(',')] == pytest.approx([1, 2])
    assert second['tools_mill_cutz'] == pytest.approx(-0.1)
    # a zero keeps its text, as in the registry
    assert second['tools_mill_vtipangle'] == 60 and second['tools_mill_endxy'] == '0.0, 0.0'
    assert [float(v) for v in second['tools_mill_toolchangexy'].strip('()').split(',')] == pytest.approx([2, 1])
    assert geo.tools[1]['custom'] == {'uid': 1} and geo.tools[2]['custom'] == {'uid': 2}
    first['extra']['preserve'].append(2)
    assert original[1]['data']['extra']['preserve'] == [1]


def test_geometry_exact_unit_conversion_scales_registry_lengths_and_lists():
    from unittest.mock import patch

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        geo = GeometryObject('board', make_app())
    geo.units = 'MM'
    geo.tools = {
        1: {'tooldia': 6.0, 'solid_geometry': [],
            'data': {'tools_mill_tooldia': '0.2, 0.4', 'tools_cutout_z': -1.8,
                     'tools_cutout_tooldia': 2.4, 'tools_mill_feedrate': 254.0}},
    }
    assert geo.convert_units('IN', exact=True) == pytest.approx(1 / 25.4)
    data = geo.tools[1]['data']
    # A valid length list keeps its container and each value is scaled once.
    assert [float(value) for value in data['tools_mill_tooldia'].split(',')] == \
        pytest.approx([0.2 / 25.4, 0.4 / 25.4])
    # Copied registry lengths follow the tool that owns them.
    assert data['tools_cutout_z'] == pytest.approx(-1.8 / 25.4)
    assert data['tools_cutout_tooldia'] == pytest.approx(2.4 / 25.4)
    # The registry path and the legacy names must not both scale the same value.
    assert data['tools_mill_feedrate'] == pytest.approx(10.0)

    # The 5 keys that were missing from the registry, the stored defaults and the units label follow too.
    geo.units = 'MM'
    data = geo.tools[1]['data']
    geo.obj_options.update({'tools_drill_job_offset_xy': '10, 10', 'tools_mill_startz': 5.0, 'seg_x': 2.54,
                            'tools_solderpaste_tools': '1.0, 0.3', 'tools_transform_ref_point': '0.0, 0.0'})
    geo.default_data = {'tools_mill_cutz': -2.4, 'tools_drill_array_pitch': '2.54, 5.08'}
    data.update({'tools_mill_startz': 5.0, 'tools_drill_startz': 4.0, 'tools_drill_mirror_point': (25.4, 50.8),
                 'units': 'MM', 'tools_mill_cutz': '-1.7', 'tools_mill_depthperpass': ' ',
                 'tools_mill_toolchangexy': [], 'tools_mill_endz': 'None'})
    assert geo.convert_units('IN', exact=True) == pytest.approx(1 / 25.4)
    assert geo.obj_options['tools_mill_startz'] == pytest.approx(5.0 / 25.4)
    assert geo.obj_options['seg_x'] == pytest.approx(0.1)
    assert geo.obj_options['tools_drill_job_offset_xy'] == repr(10 * (1 / 25.4)) + ', ' + repr(10 * (1 / 25.4))
    assert geo.default_data['tools_mill_cutz'] == pytest.approx(-2.4 / 25.4)
    data = geo.tools[1]['data']
    assert data['tools_mill_startz'] == pytest.approx(5.0 / 25.4)
    assert data['tools_drill_startz'] == pytest.approx(4.0 / 25.4)
    assert data['tools_drill_mirror_point'] == pytest.approx((1.0, 2.0))
    assert data['units'] == 'IN'
    assert data['tools_mill_cutz'] == repr(-1.7 * (1 / 25.4))    # a number stored as text stays text
    assert (data['tools_mill_depthperpass'], data['tools_mill_toolchangexy'], data['tools_mill_endz']) == \
        (' ', [], 'None')
    assert geo.convert_units('MM', exact=True) == pytest.approx(25.4)
    assert geo.tools[1]['data']['tools_mill_cutz'] == '-1.7'
    # A non-zero integer token gets '.0' after the round trip; a token with a point and a zero text are identical.
    assert geo.obj_options['tools_drill_job_offset_xy'] == '10.0, 10.0'
    assert geo.default_data['tools_drill_array_pitch'] == '2.54, 5.08'
    assert geo.obj_options['tools_solderpaste_tools'] == '1.0, 0.3'
    assert geo.obj_options['tools_transform_ref_point'] == '0.0, 0.0'
    geo.tools[1]['data']['tools_mill_cutz'] = 'abc'
    refusal = geo.convert_units('IN', exact=True)
    assert refusal == 'fail' and 'board' in refusal.reason and 'tools_mill_cutz' in refusal.reason


def test_geometry_exact_unit_conversion_scales_registered_points_once():
    from ast import literal_eval
    from unittest.mock import patch

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        geo = GeometryObject('board', make_app())
    geo.units = 'MM'
    geo.obj_options['tools_transform_ref_point'] = [25.4, -50.8]
    geo.tools = {1: {'solid_geometry': [], 'tools_drill_toolchangexy': (50.8, 25.4),
                     'data': {'tools_solderpaste_xy_toolchange': '[25.4, -50.8,]',
                              'tools_mill_endxy': '(25.4 * 2, -25.4)'}}}
    assert geo.convert_units('IN', exact=True) == pytest.approx(1 / 25.4)
    point = geo.obj_options['tools_transform_ref_point']
    assert isinstance(point, list) and point == pytest.approx([1, -2])
    tool = geo.tools[1]
    point = tool['tools_drill_toolchangexy']
    assert isinstance(point, tuple) and point == pytest.approx((2, 1))
    point = literal_eval(tool['data']['tools_solderpaste_xy_toolchange'])
    assert isinstance(point, list) and point == pytest.approx([1, -2])
    assert tool['data']['tools_mill_endxy'] == '2, -1'


def test_gerber_exact_unit_conversion_scales_object_local_margins():
    from unittest.mock import patch
    from appObjects.GerberObject import GerberObject

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        gerber = GerberObject('copper', make_app())
    gerber.units = 'MM'
    gerber.conversion_done = True
    gerber.solid_geometry = Point(25.4, 0).buffer(1)
    gerber.tools = {10: {'type': 'C', 'size': 2.0, 'geometry': []}}
    gerber.obj_options['bboxmargin'] = 2.54
    gerber.obj_options['noncoppermargin'] = 1.27
    assert gerber.convert_units('IN', exact=True) == pytest.approx(1 / 25.4)
    assert gerber.obj_options['bboxmargin'] == pytest.approx(0.1)
    assert gerber.obj_options['noncoppermargin'] == pytest.approx(0.05)

    # The tools_* copies and the keys with a stripped prefix follow, once.
    gerber.units = 'MM'
    gerber.obj_options.update({'tools_mill_cutz': -2.4, 'tools_iso_tooldia': '0.1', 'editor_lin_pitch': 2.54,
                               'tools_drill_job_offset_xy': '10, 10', 'tools_mill_endz': 'None',
                               'tools_transform_ref_point': '0.0, 0.0'})
    assert gerber.convert_units('IN', exact=True) == pytest.approx(1 / 25.4)
    assert gerber.obj_options['tools_mill_cutz'] == pytest.approx(-2.4 / 25.4)
    assert gerber.obj_options['editor_lin_pitch'] == pytest.approx(0.1)
    assert gerber.obj_options['tools_mill_endz'] == 'None'
    assert gerber.convert_units('MM', exact=True) == pytest.approx(25.4)
    assert gerber.obj_options['tools_iso_tooldia'] == '0.1'
    assert gerber.obj_options['tools_drill_job_offset_xy'] == '10.0, 10.0'
    assert gerber.obj_options['tools_transform_ref_point'] == '0.0, 0.0'


def test_geometry_object_shows_in_place_changes_of_tool_shapes():
    from unittest.mock import patch

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        geo = GeometryObject('board', make_app())
    line = [LineString([(0, 0), (1, 0)]), LineString([(0, 1), (1, 1)])]
    geo.tools = {1: {'solid_geometry': line}, 2: {'solid_geometry': [LineString([(5, 5), (6, 6)])]}}
    assert len(geo.solid_geometry) == 3 and geo.bounds() == (0, 0, 6, 6)   # the first read fills any cache

    line.append(LineString([(0, 0), (0, 9)]))                              # append in place
    assert len(geo.solid_geometry) == 4 and geo.bounds() == (0, 0, 6, 9)
    line[0] = LineString([(-3, 0), (1, 0)])                                # replace in place
    assert geo.bounds() == (-3, 0, 6, 9)
    geo.tools[2]['solid_geometry'].clear()                                 # a tool loses its shapes
    assert len(geo.solid_geometry) == 3 and geo.bounds() == (-3, 0, 1, 9)
    geo.tools[2]['solid_geometry'] = Polygon([(10, 10), (12, 10), (12, 12)])   # a single shape, not in a list
    assert geo.bounds() == (-3, 0, 12, 12)
    del geo.tools[2]
    assert geo.bounds() == (-3, 0, 1, 9)
    geo.solid_geometry.append(Point(50, 50))                               # the returned list is a copy
    assert geo.bounds() == (-3, 0, 1, 9)


def test_cncjob_unit_conversion_scales_canonical_tool_metadata_and_round_trips(subtests):
    for exact in (False, True):
        with subtests.test(mode='exact' if exact else 'import'):
            _check_cncjob_unit_conversion(exact)


def _check_cncjob_unit_conversion(exact):
    import re
    from unittest.mock import patch
    from appObjects.CNCJobObject import CNCJobObject

    mill_lengths = {'tools_mill_tooldia': 3.0, 'tools_mill_cutz': -2.0, 'tools_mill_depthperpass': 0.5,
                    'tools_mill_travelz': 2.0, 'tools_mill_endz': 15.0, 'tools_mill_toolchangez': 10.0,
                    'tools_mill_feedrate': 100.0, 'tools_mill_feedrate_z': 50.0,
                    'tools_mill_feedrate_rapid': 500.0, 'tools_mill_vtipdia': 0.2,
                    'tools_mill_milling_advance': 0.254,
                    'tools_mill_offset_value': 1.0, 'tools_mill_startz': None}
    drill_lengths = {'tools_drill_cutz': -1.7, 'tools_drill_depthperpass': 0.7, 'tools_drill_travelz': 2.0,
                     'tools_drill_endz': 15.0, 'tools_drill_toolchangez': 10.0, 'tools_drill_feedrate_z': 300.0,
                     'tools_drill_feedrate_rapid': 1500.0, 'tools_drill_peck_depth': 0.5,
                     'tools_drill_peck_retract': 0.2, 'tools_drill_spot_dia': 1.0,
                     'tools_drill_spot_cutz': -0.3, 'tools_drill_spot_feedrate_z': 200.0,
                     'tools_drill_offset': 0.5, 'tools_drill_startz': None}
    # percentages and the method identifier are not lengths: a change of the unit must leave them as they are
    unchanged = {'tools_drill_drill_overlap': 25.0, 'tools_mill_milling_overlap': 10.0,
                 'tools_mill_milling_method': 'pocket'}
    xy = {'tools_mill_endxy': '(25.4, 50.8)', 'tools_mill_toolchangexy': [12.7, -6.35],
          'tools_drill_job_offset_xy': [25.4, -12.7], 'tools_drill_mirror_point': '(50.8, 25.4)',
          'tools_drill_array_pitch': (25.4, 12.7),
          'tools_drill_toolchangexy': '0.0, 0.0'}
    # a value that cannot be read stays as it is: a conversion must not fail the job
    malformed = {} if exact else {'tools_drill_endxy': 'unknown'}

    def pair(value):
        if isinstance(value, str):
            value = value.replace('(', '').replace(')', '').replace('[', '').replace(']', '')
            value = value.split(',')
        return [float(part) for part in value]

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        job = CNCJobObject('job', make_app())
    job.units, job.gcode_parsed = 'MM', []
    job.tools = {
        1: {'tooldia': 3.0, 'offset': 0.5, 'gcode': 'G21\nG1 X10 Z-1 F100\n',
            'gcode_parsed': [], 'solid_geometry': [],
            'data': dict(mill_lengths, **unchanged, **{'tools_mill_vtipangle': 30,
                                                         'tools_mill_multidepth': True},
                         **{k: v for k, v in xy.items() if k.startswith('tools_mill_')},
                         **{k: v for k, v in malformed.items() if k.startswith('tools_mill_')})},
        2: {'tooldia': 1.0, 'offset': 'Path', 'gcode': '', 'gcode_parsed': [], 'solid_geometry': [],
            'data': dict(drill_lengths, **unchanged, **{'tools_drill_tool_order': 'no',
                                                          'tools_drill_dwelltime': 1},
                         **{k: v for k, v in xy.items() if k.startswith('tools_drill_')},
                         **{k: v for k, v in malformed.items() if k.startswith('tools_drill_')})},
    }
    job.obj_options['tooldia'] = 3.0
    factor = 1 / 25.4

    conversion = {'exact': True} if exact else {}
    job.convert_units('IN', **conversion)
    assert job.tools[1]['tooldia'] == pytest.approx(
        3 * factor if exact else round(3 * factor, job.decimals), rel=1e-12)

    assert job.units == 'IN'
    for key, value in mill_lengths.items():
        if value is None:
            assert job.tools[1]['data'][key] is None
        else:
            assert job.tools[1]['data'][key] == pytest.approx(value * factor)
    for key, value in drill_lengths.items():
        if value is None:
            assert job.tools[2]['data'][key] is None
        else:
            assert job.tools[2]['data'][key] == pytest.approx(value * factor)
    for key, value in xy.items():
        if value is None:
            assert job.tools[1 if key.startswith('tools_mill_') else 2]['data'][key] is None
        else:
            tool = job.tools[1 if key.startswith('tools_mill_') else 2]
            assert pair(tool['data'][key]) == pytest.approx([part * factor for part in pair(value)])
    for key, value in unchanged.items():
        assert job.tools[1 if key.startswith('tools_mill_') else 2]['data'][key] == value
    for key, value in malformed.items():
        assert job.tools[1 if key.startswith('tools_mill_') else 2]['data'][key] == value
    assert job.tools[1]['offset'] == pytest.approx(0.5 * factor)
    assert job.tools[2]['offset'] == 'Path'
    assert job.tools[1]['data']['tools_mill_vtipangle'] == 30
    assert job.tools[1]['data']['tools_mill_multidepth'] is True
    assert job.tools[2]['data']['tools_drill_tool_order'] == 'no'
    assert job.tools[2]['data']['tools_drill_dwelltime'] == 1
    words = dict(re.findall(r'([XYZF])([-+]?\d*\.?\d+)', job.tools[1]['gcode'].splitlines()[1]))
    assert 'G20' in job.tools[1]['gcode'] and float(words['X']) == pytest.approx(10 * factor, abs=1e-3)

    job.convert_units('MM', **conversion)
    if exact:
        assert job.tools[1]['tooldia'] == pytest.approx(3.0, rel=1e-12)

    assert job.units == 'MM'
    for key, value in mill_lengths.items():
        if value is None:
            assert job.tools[1]['data'][key] is None
        else:
            assert job.tools[1]['data'][key] == pytest.approx(value)
    for key, value in drill_lengths.items():
        if value is None:
            assert job.tools[2]['data'][key] is None
        else:
            assert job.tools[2]['data'][key] == pytest.approx(value)
    for key, value in xy.items():
        if value is not None:
            tool = job.tools[1 if key.startswith('tools_mill_') else 2]
            assert pair(tool['data'][key]) == pytest.approx(pair(value))
    for key, value in unchanged.items():
        assert job.tools[1 if key.startswith('tools_mill_') else 2]['data'][key] == value
    for key, value in malformed.items():
        assert job.tools[1 if key.startswith('tools_mill_') else 2]['data'][key] == value
    assert job.tools[1]['offset'] == pytest.approx(0.5)
    words = dict(re.findall(r'([XYZF])([-+]?\d*\.?\d+)', job.tools[1]['gcode'].splitlines()[1]))
    assert 'G21' in job.tools[1]['gcode'] and float(words['X']) == pytest.approx(10, abs=1e-3)


@pytest.mark.parametrize('kind', ['gerber', 'excellon'])
def test_board_unit_conversion_propagates_real_parser_failures(kind):
    from unittest.mock import patch
    from appObjects.ExcellonObject import ExcellonObject
    from appObjects.GerberObject import GerberObject

    if kind == 'excellon':
        with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
            excellon = ExcellonObject('holes', make_app())
        excellon.units = 'MM'
        excellon.tools = {1: {'tooldia': 1.0, 'drills': [Point(25.4, 0)], 'slots': []}}
        with patch('appParsers.ParseExcellon.shapely.buffer', side_effect=ValueError('cannot buffer drill')):
            assert excellon.convert_units('IN', exact=False) is None
            assert excellon.convert_units('MM', exact=True) == 'fail'
        return

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        gerber = GerberObject('copper', make_app())
    gerber.units = 'MM'
    gerber.conversion_done = True
    gerber.solid_geometry = Point(25.4, 0).buffer(1)
    gerber.tools = {10: {'type': 'C', 'size': 2.0, 'geometry': []}}
    assert gerber.convert_units('IN', exact=False) is None
    assert gerber.units == 'MM'
    gerber.convert_units('IN', exact=True)
    assert gerber.tools[10]['size'] == pytest.approx(2 / 25.4)
    gerber.tools[10]['size'] = 'bad diameter'
    assert gerber.convert_units('MM', exact=True) == 'fail'


@pytest.mark.parametrize('exact', [False, True], ids=['import', 'exact'])
def test_excellon_unit_conversion_scales_stored_drill_settings_only_in_exact_mode(exact, subtests):
    from unittest.mock import patch
    from appObjects.ExcellonObject import ExcellonObject

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        obj = ExcellonObject('holes', make_app())
    obj.units = 'MM'
    obj.obj_options['tools_drill_endz'] = 2.54
    blanks = {'tools_drill_endxy': '', 'tools_drill_mirror_point': '  ', 'tools_drill_array_pitch': '[ ]'}
    obj.obj_options.update(blanks)
    # The object options carry the application keys without their 'excellon_' prefix.
    obj.obj_options.update({'drill_tooldia': 0.8, 'slot_tooldia': 1.8, 'tools_mill_startz': 5.0})
    obj.tools = {1: {'tooldia': 1.23456789, 'drills': [Point(25.4, 0)],
                     'slots': [(Point(0, 0), Point(50.8, 0))],
                     'data': {'tools_drill_cutz': -2.54, 'tools_drill_feedrate_z': 25.4,
                              'tools_drill_travelz': '-1.7', 'tools_drill_toolchangez': 'None',
                              'tools_drill_array_pitch': '10, 10', 'tools_drill_mirror_point': '0.0, 0.0',
                              'tools_drill_toolchangexy': (25.4, 50.8), 'tools_drill_dwelltime': 2,
                              'tools_drill_job_offset_xy': (50.8, 25.4), 'tools_drill_startz': 12.7,
                              'tools_mill_milling_advance': 0.254, 'tools_mill_milling_overlap': 10.0,
                              'tools_mill_milling_method': 'pocket'}}}
    assert obj.convert_units('IN', exact=exact) != 'fail'
    tool = obj.tools[1]
    assert tool['tooldia'] == pytest.approx(1.23456789 / 25.4, rel=1e-12)
    assert tool['drills'][0].x == pytest.approx(1)
    assert tool['slots'][0][1].x == pytest.approx(2)
    assert len(tool['solid_geometry']) == 2
    factor = 1 / 25.4 if exact else 1
    assert obj.obj_options['tools_drill_endz'] == pytest.approx(2.54 * factor)
    assert tool['data']['tools_drill_cutz'] == pytest.approx(-2.54 * factor)
    assert tool['data']['tools_drill_feedrate_z'] == pytest.approx(25.4 * factor)
    assert tool['data']['tools_drill_toolchangexy'] == pytest.approx((25.4 * factor, 50.8 * factor))
    assert tool['data']['tools_drill_job_offset_xy'] == pytest.approx((50.8 * factor, 25.4 * factor))
    assert tool['data']['tools_drill_startz'] == pytest.approx(12.7 * factor)
    assert tool['data']['tools_drill_dwelltime'] == 2
    assert obj.obj_options['drill_tooldia'] == pytest.approx(0.8 * factor)
    assert obj.obj_options['slot_tooldia'] == pytest.approx(1.8 * factor)
    assert obj.obj_options['tools_mill_startz'] == pytest.approx(5.0 * factor)
    assert tool['data']['tools_mill_milling_advance'] == pytest.approx(0.254 * factor)
    assert tool['data']['tools_mill_milling_overlap'] == 10.0
    assert tool['data']['tools_mill_milling_method'] == 'pocket'
    assert tool['data']['tools_drill_toolchangez'] == 'None'
    if exact:
        assert tool['data']['tools_mill_milling_advance'] == pytest.approx(0.010)
        # A number stored as text stays text; text lists do not drift.
        assert tool['data']['tools_drill_travelz'] == repr(-1.7 * (1 / 25.4))
        assert tool['data']['tools_drill_array_pitch'] == ', '.join([repr(10 * (1 / 25.4))] * 2)
        assert {key: obj.obj_options[key] for key in blanks} == blanks
        assert obj.convert_units('MM', exact=True) != 'fail'
        assert obj.units == 'MM'
        assert obj.obj_options['tools_drill_endz'] == pytest.approx(2.54)
        assert tool['data']['tools_mill_milling_advance'] == pytest.approx(0.254)
        assert tool['data']['tools_mill_milling_overlap'] == 10.0
        assert tool['data']['tools_mill_milling_method'] == 'pocket'
        assert tool['data']['tools_drill_travelz'] == '-1.7'
        assert tool['data']['tools_drill_array_pitch'] == '10.0, 10.0'
        assert tool['data']['tools_drill_mirror_point'] == '0.0, 0.0'
        assert {key: obj.obj_options[key] for key in blanks} == blanks
        tool['data']['tools_drill_toolchangexy'] = '1,2,3'
        refusal = obj.convert_units('IN', exact=True)
        assert refusal == 'fail' and 'holes' in refusal.reason and 'tools_drill_toolchangexy' in refusal.reason

        for key, value in [('toolchangexy', '()'), ('endxy', []), ('startz', ''), ('tools_drill_startz', '')]:
            with subtests.test(key=key):
                with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
                    legacy = ExcellonObject('legacy holes', make_app())
                legacy.units = 'MM'
                legacy.obj_options.update({key: value, 'drillz': -2.54})
                legacy.default_data.update({key: value, 'travelz': 2.54})
                legacy.tools = {1: {'tooldia': 1.27, 'drills': [Point(25.4, 0)], 'slots': [],
                                    'data': {key: value, 'feedrate': 25.4}}}
                for units, length, feed in [('IN', 0.1, 1), ('MM', 2.54, 25.4)]:
                    assert legacy.convert_units(units, exact=True) != 'fail'
                    assert legacy.units == units
                    data = legacy.tools[1]['data']
                    for storage in (legacy.obj_options, legacy.default_data, data):
                        assert storage[key] == value
                        assert type(storage[key]) is type(value)
                    assert legacy.obj_options['drillz'] == pytest.approx(-length)
                    assert legacy.default_data['travelz'] == pytest.approx(length)
                    assert data['feedrate'] == pytest.approx(feed)
                legacy.tools[1]['data'][key] = '1,2,3' if key.endswith('xy') else 'bad'
                assert legacy.convert_units('IN', exact=True) == 'fail'


@pytest.mark.parametrize('photocarve', [False, True])
def test_cncjob_unit_conversion_rejects_malformed_dimensions_only_in_exact_mode(photocarve, subtests):
    from unittest.mock import patch
    from appObjects.CNCJobObject import CNCJobObject

    cases = [('tools_mill_toolchangexy', '1,2,3'), ('tools_mill_feedrate', 'bad feed')]
    for key, value in cases:
        for exact in (False, True) if not photocarve or key.endswith('xy') else (True,):
            with subtests.test(key=key, exact=exact):
                with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
                    job = CNCJobObject('job', make_app())
                job.units, job.gcode_parsed = 'MM', []
                job.obj_options['tooldia'] = 1.0
                if photocarve:
                    job.obj_options['photocarve'] = {'xy_err': 0.01, 'tools': {}}
                job.tools = {1: {'tooldia': 1.0, 'data': {key: value}}}
                if exact:
                    with pytest.raises(ValueError, match=key):
                        job.convert_units('IN', exact=True)
                else:
                    job.convert_units('IN', exact=False)
                    assert job.units == 'IN'
                    assert job.tools[1]['data'][key] == ('0.03937007874015748, 0.07874015748031496, '
                                                        '0.11811023622047244' if key.endswith('xy') else value)

    with subtests.test(case='unset milling start Z round trip'):
        with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
            job = CNCJobObject('job', make_app())
        job.units, job.gcode_parsed = 'MM', []
        job.obj_options['tooldia'] = 2.54
        if photocarve:
            job.obj_options['photocarve'] = {'xy_err': 0.01, 'tools': {}}
        job.tools = {1: {'tooldia': 2.54, 'data': {'tools_mill_startz': '', 'tools_mill_cutz': -2.54}}}
        for units, depth in [('IN', -0.1), ('MM', -2.54)]:
            job.convert_units(units, exact=True)
            assert job.units == units
            assert job.tools[1]['data']['tools_mill_startz'] == ''
            assert job.tools[1]['data']['tools_mill_cutz'] == pytest.approx(depth)

    for key, value in [('tools_mill_cutz', 'bad'), ('tools_mill_tooldia', 'bad'),
                       ('tools_mill_startz', 'bad'), ('tools_drill_endxy', 'bad')]:
        with subtests.test(key=key, value=value):
            job.tools[1]['data'] = {key: value}
            target = 'IN' if job.units == 'MM' else 'MM'
            with pytest.raises(ValueError, match=key):
                job.convert_units(target, exact=True)

    for store, key, value in [
        ('attribute', 'xy_toolchange', '()'), ('attribute', 'xy_end', ' \t'),
        ('options', 'xy_toolchange', ()), ('options', 'toolchangexy', ' [ ] '),
        ('options', 'endxy', []), ('options', 'startz', ''),
        ('data', 'tools_drill_startz', ''), ('data', 'tools_mill_endxy', '[]'),
        ('data', 'tools_mill_toolchangexy', ()),
    ]:
        with subtests.test(store=store, key=key):
            with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
                legacy = CNCJobObject('legacy job', make_app())
            legacy.units, legacy.gcode_parsed = 'MM', []
            legacy.obj_options.update({'type': 'Excellon', 'tooldia': 2.54, 'tools_drill_endz': 2.54})
            if photocarve:
                legacy.obj_options['photocarve'] = {'xy_err': 0.01, 'tools': {}}
            data = {'tools_drill_cutz': -2.54}
            legacy.tools = {1: {'tooldia': 2.54, 'data': data}}
            if store == 'attribute':
                setattr(legacy, key, value)
            else:
                (legacy.obj_options if store == 'options' else data)[key] = value
            for units, length in [('IN', 0.1), ('MM', 2.54)]:
                assert legacy.convert_units(units, exact=True) != 'fail'
                assert legacy.units == units
                data = legacy.tools[1]['data']
                storage = legacy.obj_options if store == 'options' else data
                actual = getattr(legacy, key) if store == 'attribute' else storage[key]
                assert actual == value
                assert type(actual) is type(value)
                assert legacy.obj_options['tools_drill_endz'] == pytest.approx(length)
                assert data['tools_drill_cutz'] == pytest.approx(-length)
            if store == 'attribute':
                setattr(legacy, key, '1,2,3')
            else:
                storage[key] = 'bad'
            with pytest.raises(ValueError, match='Invalid'):
                legacy.convert_units('IN', exact=True)


# camlib.map_geometry, the shared coordinate walker of the Gerber / Excellon transforms


# Geometry draws on the top canvas layer (above the filled Gerber) and keeps the visible flag


# ======================================================================
# merged from tests/test_localized_geometry_fixes.py
# ======================================================================
"""Behavioral regressions for milling, isolation, deletion, export and editor cuts."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from PyQt6 import QtWidgets
from shapely.geometry import LineString, LinearRing, MultiLineString, MultiPolygon, Polygon, box
from shapely.ops import unary_union

from appEditors.appGeoEditor import AppGeoEditor
from appPlugins.ToolIsolation import ToolIsolation
from camlib import CNCjob, Geometry
from defaults import AppDefaults
from tclCommands.TclCommandInteriors import TclCommandInteriors
from tests.helpers_objects import make_app_0b as make_app  # noqa: F401,E402


class TestLocalizedGeometryFixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_milling_uses_current_tool_depths(self):
        app = make_app()
        job = CNCjob(app)
        job.obj_options = {'name': 'job'}
        job.z_cut, job.z_move, job.z_depthpercut = 0, 0, 99
        job.doformat = Mock(return_value='')
        job.create_gcode_single_pass = Mock(return_value='cut\n')
        job.create_gcode_multi_pass = Mock(side_effect=lambda geo, *a, **k: ('cut\n', geo))
        data = dict(AppDefaults().defaults)
        data.update(tools_mill_tooldia=1, tools_mill_offset_value=0,
                    tools_mill_optimization_type='R', tools_mill_cutz=0.8,
                    tools_mill_travelz=-2, tools_mill_depthperpass=2,
                    tools_mill_multidepth=True)
        tools = {1: {'data': data, 'solid_geometry': [LineString([(0, 0), (2, 0)])]}}

        def generate(tool=1):
            return job.geometry_tool_gcode_gen(tool, tools, (0, 0), (0, 0), 0.001)

        self.assertNotEqual(generate(), 'fail')
        self.assertEqual((job.z_cut, job.z_move, job.z_depthpercut), (-0.8, 2, 0.8))
        job.create_gcode_multi_pass.assert_called_once()
        self.assertEqual(job.create_gcode_multi_pass.call_args.kwargs['z_move'], 2)
        data = dict(data)
        tools[2] = {'data': data, 'solid_geometry': tools[1]['solid_geometry']}
        data.update(tools_mill_cutz=-0.3, tools_mill_travelz=3, tools_mill_depthperpass=0.1)
        self.assertNotEqual(generate(2), 'fail')
        self.assertEqual((job.z_cut, job.z_move, job.z_depthpercut), (-0.3, 3, 0.1))
        tools[1]['data'] = data
        data['tools_mill_travelz'] = 0
        self.assertEqual(generate(), 'fail')
        data.update(tools_mill_travelz=2, tools_mill_cutz=0)
        self.assertEqual(generate(), 'fail')
        data['tools_mill_ppname_g'] = 'default_laser'
        self.assertNotEqual(generate(), 'fail')
        data['tools_mill_cutz'] = None
        self.assertNotEqual(generate(), 'fail')
        data['tools_mill_ppname_g'] = 'default'
        self.assertEqual(generate(), 'fail')
        data.update(tools_mill_cutz=-1, tools_mill_travelz=None)
        self.assertEqual(generate(), 'fail')

    def test_interiors_and_isolation_direction(self):
        geo = Geometry(make_app())
        polygon = Polygon(box(0, 0, 10, 10).exterior,
                          [box(1, 1, 2, 2).exterior.coords, box(5, 5, 7, 7).exterior.coords])
        geo.solid_geometry = [polygon, box(20, 20, 21, 21)]
        rings = geo.get_interiors()
        self.assertEqual(len(rings), 2)
        self.assertTrue(all(isinstance(ring, LinearRing) for ring in rings))
        self.assertEqual(geo.get_interiors(box(0, 0, 1, 1)), [])
        self.assertEqual(len(geo.get_interiors(MultiPolygon(geo.solid_geometry))), 2)
        tool = SimpleNamespace(app=geo.app)
        normal = ToolIsolation.generate_envelope(tool, geo, 0, False, env_iso_type=1)
        reversed_geo = ToolIsolation.generate_envelope(tool, geo, 0, True, env_iso_type=1)
        self.assertEqual(len(reversed_geo.geoms), 2)
        for ring, poly in zip(normal, reversed_geo.geoms):
            self.assertEqual(list(ring.coords)[::-1], list(poly.exterior.coords))
        geo.app.collection.get_by_name.return_value = geo
        output = SimpleNamespace(tools={1: {}})
        geo.app.app_obj.new_object.side_effect = lambda kind, name, init, **kwargs: init(output, geo.app)
        TclCommandInteriors.execute(SimpleNamespace(app=geo.app), {'name': 'source'}, [])
        self.assertTrue(all(isinstance(ring, LinearRing) for ring in output.tools[1]['solid_geometry']))
        self.assertEqual(len(output.tools[1]['solid_geometry']), 2)

    def cut(self, target, cutter):
        shapes = [SimpleNamespace(geo=target), SimpleNamespace(geo=cutter)]
        app = make_app()
        app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
        editor = SimpleNamespace(app=app, selected=shapes, get_selected=lambda: shapes,
                                 delete_shape=Mock(), plot_changes=Mock(),
                                 build_ui_sig=Mock(), flat_geo=[])
        editor.flatten = lambda *a, **k: AppGeoEditor.flatten(editor, *a, **k)
        editor._collect_shape = lambda shape, dest: AppGeoEditor._collect_shape(editor, shape, dest)
        AppGeoEditor.cutpath(editor)
        editor.delete_shape.assert_called_once()
        self.assertIs(editor.delete_shape.call_args.args[0], shapes[0])
        self.assertEqual(shapes[1].geo, cutter)
        return [shape.geo for shape in editor.delete_shape.call_args.kwargs['inserted']]

    def test_cut_closed_masks_and_multipart_results(self):
        target = LineString([(-2, 0), (2, 0)])
        mask = box(-1, -1, 1, 1)
        for cutter in (mask, mask.exterior, LineString(mask.exterior.coords)):
            result = self.cut(target, cutter)
            self.assertEqual(len(result), 2)
            self.assertTrue(all(isinstance(part, LineString) for part in result))
            self.assertTrue(unary_union(result).equals(target.difference(mask)))
        multi = MultiLineString([target, LineString([(-2, 0.5), (2, 0.5)])])
        self.assertTrue(unary_union(self.cut(multi, mask.exterior)).equals(multi.difference(mask)))
    def test_circle_steps_count_the_whole_circle(self):
        steps = 32
        geo = Geometry(make_app(), geo_steps_per_circle=steps)
        geo.tools = {1: {'solid_geometry': []}}
        geo.add_circle((0, 0), 1.0)
        self.assertAlmostEqual(len(geo.solid_geometry[0].exterior.coords) - 1, steps, delta=2)

        geo.solid_geometry = [LineString([(0, 0), (4, 0)])]
        geo.buffer(1.0, 'round', None)
        # a buffered line is two round caps: about one full circle of vertices, not four
        self.assertLessEqual(len(geo.solid_geometry[0].exterior.coords) - 1, steps + 4)


# ======================================================================
# merged from tests/test_feature_access.py
# ======================================================================
"""Tests of the Stage 2 read accessors (``appParsers/feature_access.py``) on the unification fixtures.

Everything is headless. The helpers come from ``tests.helpers_objects``.
"""

import pytest
import shapely
from shapely.errors import GEOSException
from shapely.geometry import (
    GeometryCollection, LineString, MultiPolygon, Point, Polygon, box,
)
from shapely.ops import unary_union

from appObjects.ExcellonObject import ExcellonObject
from appObjects.GerberObject import GerberObject
from appParsers.feature_access import (
    FeatureRecord, fused_solid, is_empty, iter_features, iter_items, normalize_polygonal,
)

from tests.helpers_objects import (  # noqa: F401,E402
    app, assert_poly_equiv, excellon, gerber, _headless_qt, make_excellon, make_same_diameter_excellon,
    sym_diff_area,
)


def feats(obj):
    return list(iter_features(obj))


def of_item(obj, key):
    return [f for f in iter_features(obj) if f.item_key == key]


# ---------------------------------------------------------------------------------------------------------------
# Gerber
# ---------------------------------------------------------------------------------------------------------------

class TestGerberFeatures:

    def test_aperture_10_flash_track_clear_track(self, gerber):
        got = of_item(gerber, 10)
        assert [(f.kind, f.polarity) for f in got] == [('flash', 'dark'), ('route', 'dark'), ('route', 'clear')]
        assert isinstance(got[0].follow, Point) and isinstance(got[1].follow, LineString)
        # the clear feature carries its 'clear' geometry as solid
        assert got[2].solid is gerber.tools[10]['geometry'][2]['clear']
        assert 'solid' not in gerber.tools[10]['geometry'][2]


    def test_region(self, gerber):
        got = of_item(gerber, 0)
        assert [(f.kind, f.polarity) for f in got] == [('region', 'dark')]
        assert isinstance(got[0].solid, Polygon) and got[0].solid.area == pytest.approx(80.0)


# ---------------------------------------------------------------------------------------------------------------
# Excellon
# ---------------------------------------------------------------------------------------------------------------

class TestExcellonFeatures:
    def test_solids_equal_tool_solid_geometry(self, excellon):
        for t, tool in excellon.tools.items():
            got = [f.solid for f in of_item(excellon, t)]
            assert len(got) == len(tool['solid_geometry']) == 3
            for mine, parsed in zip(got, tool['solid_geometry']):
                assert mine.equals_exact(parsed, 0.0), 'solid of tool %s differs from create_geometry' % t


# ---------------------------------------------------------------------------------------------------------------
# normalize_polygonal
# ---------------------------------------------------------------------------------------------------------------

def bowtie():
    return Polygon([(0, 0), (4, 4), (4, 0), (0, 4)])


class TestNormalizePolygonal:
    def test_bowtie_with_overlapping_rectangle(self):
        bad = bowtie()
        rect = box(1, -1, 3, 5)
        assert not bad.is_valid
        # meaningful only if the plain union is broken: it raises or returns an invalid result
        try:
            plain = unary_union([bad, rect])
            plain_broken = (not plain.is_valid)
        except GEOSException:
            plain_broken = True
        assert plain_broken, 'plain unary_union handled the bow-tie, the test would prove nothing'

        result = normalize_polygonal([bad, rect])
        assert isinstance(result, (Polygon, MultiPolygon)) and result.is_valid and not result.is_empty
        expected = unary_union([shapely.make_valid(bad), rect])
        assert result.symmetric_difference(expected).area < 1e-9
        assert result.contains(Point(2, 4.5))   # the rectangle
        assert result.contains(Point(0.5, 2))  # a lobe of the bow-tie

    def test_only_lines_gives_empty_polygon(self):
        result = normalize_polygonal([LineString([(0, 0), (1, 1)]), Point(1, 1)])
        assert isinstance(result, Polygon) and result.is_empty


# ---------------------------------------------------------------------------------------------------------------
# fused_solid, is_empty
# ---------------------------------------------------------------------------------------------------------------

class TestFusedSolid:
    def test_dark_clear_dark_equals_composed_geometry(self, gerber):
        fused = fused_solid(gerber)
        assert isinstance(fused, (Polygon, MultiPolygon)) and fused.is_valid
        composed = unary_union([shapely.make_valid(g) for g in gerber.solid_geometry])
        assert fused.symmetric_difference(composed).area < 1e-6
        assert_poly_equiv(fused, gerber.solid_geometry, msg='fused vs parser')
        # the clear gap is applied: a union of the dark records would cover it
        assert not fused.contains(Point(15, 33))
        assert fused.contains(Point(15, 35))     # the dark flash after the clear
        assert fused.contains(Point(8, 35))      # the track away from the gap
        dark_union = unary_union([f.solid for f in iter_features(gerber) if f.polarity == 'dark'])
        assert dark_union.contains(Point(15, 33))

    def test_excellon(self, excellon):
        fused = fused_solid(excellon)
        assert isinstance(fused, (Polygon, MultiPolygon)) and fused.is_valid
        parts = [g for t in excellon.tools.values() for g in t['solid_geometry']]
        assert fused.symmetric_difference(unary_union(parts)).area < 1e-9
        assert fused.contains(Point(5, 5)) and not fused.contains(Point(1, 1))


class TestIsEmpty:
    def test_new_objects_are_empty(self, app):
        grb = GerberObject('g', app)
        exc = ExcellonObject('e', app)
        assert grb.tools == {} and is_empty(grb) is True
        assert is_empty(exc) is True


from tests.test_app_history import fc as geometry_factory_app


def test_generic_factory_geometry_has_default_tool_before_initializer(geometry_factory_app):
    app = geometry_factory_app
    previous = app.options['tools_mill_tooldia']
    seen = {}

    def initialize(obj, app):
        seen['tools'] = list(obj.tools)
        obj.tools[1]['solid_geometry'] = [LineString([(0, 0), (1, 0)])]

    try:
        app.options['tools_mill_tooldia'] = '0.3, 1.0'
        obj = app.app_obj.new_object('geometry', 'factory_paths', initialize, plot=False)
        assert seen['tools'] == [1]
        assert obj.tools[1]['tooldia'] == 0.3
        assert len(obj.solid_geometry) == 1
    finally:
        app.options['tools_mill_tooldia'] = previous


def test_geometry_shapes_live_only_in_the_tools():
    from unittest.mock import patch

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        geo = GeometryObject('paths', make_app())
    a, b = LineString([(0, 0), (1, 0)]), LineString([(0, 1), (1, 1)])
    geo.tools = {1: dict(geo.default_tool(), solid_geometry=[a]),
                 2: dict(geo.default_tool(), solid_geometry=[[b]])}
    assert geo.solid_geometry == [a, b]
    assert geo.bounds() == (0, 0, 1, 1)
    with pytest.raises(AttributeError):
        geo.solid_geometry = []
    geo.add_polyline([(2, 1), (3, 1)], tool=2)
    assert geo.tools[1]['solid_geometry'] == [a]
    assert len(geo.solid_geometry) == 3
    geo.offset((5, 2))
    assert geo.bounds() == (5, 2, 8, 3)
    saved = geo.to_dict()
    assert 'solid_geometry' not in saved


def test_geometry_svg_union_subtraction_and_buffer_keep_tool_shapes(tmp_path):
    from unittest.mock import patch

    svg = tmp_path / 'outline.svg'
    svg.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="20mm" height="10mm" '
                   'viewBox="0 0 20 10"><rect x="2" y="2" width="10" height="5"/></svg>', encoding='utf-8')
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        geo = GeometryObject('outline', make_app())
    geo.import_svg(str(svg), 'geometry', flip=False, units='MM')
    geo.union()
    before = geo.bounds()
    geo.subtract_polygon(box(-1, -1, 5, 20))
    assert geo.tools[1]['solid_geometry'] and geo.bounds() != before
    assert geo.bounds()[0] == pytest.approx(5)
    assert '<' in geo.export_svg()
    before = geo.bounds()
    assert geo.buffer(0.1, 'round', None) != 'fail'
    assert geo.bounds()[0] < before[0]


def test_film_geometry_reload_plots_filled_colors_holes_and_world_strokes():
    import json
    from unittest.mock import patch
    from camlib import dict2obj, to_dict
    from appPlugins.ToolFilm import FilmGen
    from tests.helpers_objects import make_app
    from tests.test_film import TestExportFilm

    source = Polygon([(2, 2), (8, 2), (8, 8), (2, 8)], [[(4, 4), (6, 4), (6, 6), (4, 6)]])
    snapshot = TestExportFilm.snapshot(source, box(0, 0, 10, 10), negative=True)
    snapshot.update(color='#123456', stroke=0.2)
    artifact = FilmGen.generate_film(snapshot)
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        original = GeometryObject('film', make_app())
        restored = GeometryObject('reloaded', make_app())
    original.tools[1]['solid_geometry'] = artifact['geometry']
    # a project saved before the slim film options still carries the SVG text and the per-shape styles
    original.obj_options['film'] = {'svg': artifact['data'], 'layers': [
        dict(layer, styles=[{'fill': layer['color'], 'stroke_width': 0}]) for layer in artifact['film']['layers']]}
    restored.from_dict(json.loads(json.dumps(original.to_dict(), default=to_dict), object_hook=dict2obj))
    restored.add_shapes_batch = Mock()
    restored.shapes._indexes = []
    restored.plot()
    batch = restored.add_shapes_batch.call_args.args[0]
    painted = {color: unary_union([item['shape'] for item in batch if item['face_color'] == color])
               for color in ('#123456', '#EDCBA9')}
    assert painted['#123456'].contains(Point(5, 5))
    assert not painted['#EDCBA9'].contains(Point(5, 5))
    assert painted['#EDCBA9'].contains(Point(1.81, 5))
    assert not painted['#EDCBA9'].contains(Point(1.79, 5))
    assert all(item['color'] is None and item['tolerance'] == 0 for item in batch)
    assert restored.bounds() == original.bounds()


def test_film_object_with_edited_geometry_plots_all_its_shapes():
    from unittest.mock import patch
    from tests.helpers_objects import make_app

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        obj = GeometryObject('film', make_app())
    shapes = [box(i * 3, 0, i * 3 + 2, 2) for i in range(5)]
    obj.tools[1]['solid_geometry'] = shapes
    obj.obj_options['film'] = {'layers': [{'color': '#123456'}, {'color': '#EDCBA9'}]}
    obj.add_shapes_batch = Mock()
    obj.shapes._indexes = []
    obj.plot()
    batch = obj.add_shapes_batch.call_args.args[0]
    assert unary_union([item['shape'] for item in batch]).equals(unary_union(shapes))


def test_geometry_provenance_records_a_rename_and_persists_the_source_name():
    from unittest.mock import patch
    from tests.helpers_objects import make_app

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        app = make_app()
        source = GeometryObject('Copper', app)
        child = GeometryObject('Iso', app)
    app.collection.get_list = lambda: [source, child]
    child.record_source(source)
    assert child.get_source_name() == 'Copper'
    assert child.obj_options['source_name'] == 'Copper'
    # A rename writes obj_options directly (on_name_activate).
    source.obj_options['name'] = 'Copper renamed'
    assert child.get_source_name() == 'Copper renamed'
    saved = child.to_dict()
    assert saved['obj_options']['source_name'] == 'Copper renamed'
    assert '_source_ref' not in saved
    restored = GeometryObject('Iso copy', app)
    restored.from_dict(saved)
    assert restored.get_source_name() == 'Copper renamed'


def test_geometry_provenance_survives_source_deletion_without_becoming_a_new_object():
    from unittest.mock import patch
    from tests.helpers_objects import make_app

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        app = make_app()
        source = GeometryObject('Copper', app)
        child = GeometryObject('Iso', app)
    child.record_source(source)
    # deleted from the project but still alive in the undo history: it is no longer a live source
    source.obj_options['name'] = 'Copper renamed'
    app.collection.get_list = lambda: [child]
    assert child.get_source_object() is None
    assert child.to_dict()['obj_options']['source_name'] == 'Copper renamed'
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        replacement = GeometryObject('Copper renamed', app)
    app.collection.get_list = lambda: [child, replacement]
    assert child.get_source_object() is None
    replacement.obj_options['name'] = 'Unrelated rename'
    assert child.get_source_name() == 'Copper renamed'


def test_geometry_provenance_does_not_keep_the_source_alive():
    import gc
    import weakref
    from unittest.mock import patch
    from tests.helpers_objects import make_app

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        app = make_app()
        source = GeometryObject('Copper', app)
        child = GeometryObject('Iso', app)
    app.collection.get_list = lambda: [child]
    child.record_source(source)
    source_ref = weakref.ref(source)
    source.obj_options['name'] = 'Copper renamed'
    del source
    gc.collect()
    assert source_ref() is None
    assert child.get_source_name() == 'Copper renamed'

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        source = GeometryObject('Other copper', app)
    app.collection.get_list = lambda: [source]
    child.record_source(source)
    child_ref = weakref.ref(child)
    del child
    gc.collect()
    assert child_ref() is None


def test_deleted_geometry_ignores_a_name_change_of_its_source():
    # Issue #105: the save of a project raised AttributeError in a deleted Geometry
    from unittest.mock import patch
    from tests.helpers_objects import make_app

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        app = make_app()
        source = GeometryObject('Copper', app)
        child = GeometryObject('Iso', app)
    app.collection.get_list = lambda: [source]
    child.record_source(source)
    child.delete()
    source.optionChanged.emit('name')
