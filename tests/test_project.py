


# ======================================================================
# merged from tests/test_project_file.py
# ======================================================================
import json
import lzma
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shapely.geometry import Point

from appCommon import ProjectFile
from appCommon.ProjectFile import ZSTD_MAGIC, load_project_file, open_project_stream, save_project_file
from camlib import to_dict, dict2obj, geometry_wkt_cache, project_json_default
from appHandlers.appIO import appIO
from types import SimpleNamespace
from unittest.mock import Mock
from tests.helpers_objects import (  # noqa: F401,E402
    app, assert_coords_close, assert_poly_equiv, assert_same_tools, _headless_qt, make_app, make_excellon,
    make_gerber, save_and_load,
)

try:
    import zstandard
except ImportError:
    zstandard = None


def project():
    return {"objs": [{"options": {"name": "a"}, "tools": {1: {"solid_geometry": [Point(1, 2).buffer(1)]}}}],
            "options": {"units": "MM"}, "version": 9.0}


class TestProjectFile(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.filename = os.path.join(self.tmp.name, 'p.FlatPrj')

    def check_round_trip(self, compression_level):
        save_project_file(self.filename, project(), default=to_dict, compression_level=compression_level)
        self.assertFalse(os.path.exists(self.filename + '.tmp'))
        loaded = load_project_file(self.filename, object_hook=dict2obj)
        geo = loaded['objs'][0]['tools']['1']['solid_geometry'][0]
        self.assertTrue(geo.equals_exact(Point(1, 2).buffer(1), 1e-9))
        self.assertEqual(loaded['options'], {"units": "MM"})
        return loaded


    def test_zstd_round_trip(self):
        self.check_round_trip(3)
        with open(self.filename, 'rb') as f:
            self.assertEqual(f.read(4), ZSTD_MAGIC)


    def test_legacy_lzma_project_loads(self):
        data = json.dumps(project(), default=to_dict, indent=2, sort_keys=True).encode('utf-8')
        with open(self.filename, 'wb') as f:
            f.write(lzma.compress(data, preset=3))
        loaded = load_project_file(self.filename, object_hook=dict2obj)
        self.assertEqual(loaded['options'], {"units": "MM"})

    def test_equal_geometries_are_saved_once_and_loaded_shared(self):
        circle = Point(1, 2).buffer(1)
        data = {"objs": [{"solid_geometry": [circle], "tools": {1: {"solid_geometry": [circle, Point(5, 5).buffer(1)]}},
                          "follow": [Point(1, 2).buffer(1)]}], "version": 9.0}
        for level in (None, 3):
            with self.subTest(level=level):
                save_project_file(self.filename, data, default=project_json_default(geometry_wkt_cache(data)),
                                  compression_level=level)
                with open_project_stream(self.filename) as stream:
                    raw = json.load(stream)
                self.assertEqual(len(raw['geometry_table']), 2)
                obj = load_project_file(self.filename, object_hook=dict2obj)['objs'][0]
                self.assertNotIn('geometry_table', obj)
                self.assertIs(obj['solid_geometry'][0], obj['tools']['1']['solid_geometry'][0])
                self.assertIs(obj['solid_geometry'][0], obj['follow'][0])
                self.assertTrue(obj['solid_geometry'][0].equals_exact(circle, 0))

    def test_project_over_the_decompressed_size_cap_is_refused(self):
        save_project_file(self.filename, project(), default=to_dict, compression_level=3)
        with patch.object(ProjectFile, 'MAX_DECOMPRESSED_BYTES', 50):
            with self.assertRaises(ProjectFile.ProjectTooLargeError):
                load_project_file(self.filename, object_hook=dict2obj)
        self.assertEqual(load_project_file(self.filename, object_hook=dict2obj)['version'], 9.0)

    def test_failed_save_keeps_the_old_file(self):
        save_project_file(self.filename, project(), default=to_dict, compression_level=3)
        with open(self.filename, 'rb') as f:
            old = f.read()
        for level in (None, 3):
            with self.subTest(level=level):
                # to_dict() returns the unknown object, so json reports a circular reference
                with self.assertRaises(ValueError):
                    save_project_file(self.filename, {"objs": [object()]}, default=to_dict, compression_level=level)
                with open(self.filename, 'rb') as f:
                    self.assertEqual(f.read(), old)
                self.assertFalse(os.path.exists(self.filename + '.tmp'))

    def test_bad_content_raises(self):
        with open(self.filename, 'wb') as f:
            f.write(b'not JSON')
        with self.assertRaises(ValueError):
            load_project_file(self.filename)
        with open(self.filename, 'wb') as f:
            f.write(ZSTD_MAGIC + b'broken')
        with self.assertRaises(Exception):
            load_project_file(self.filename)


def test_saved_project_has_only_project_options(tmp_path):
    from defaults import is_project_key, project_options
    from appObjects.GeometryObject import GeometryObject
    from shapely.geometry import LineString

    app = make_app()
    app.app_units = 'IN'
    app.options = AppOptions(version=1.0, defaults=AppDefaults())
    app.options.reset_from_defaults('IN')
    app.options['tools_cutout_z'] = -0.12345678912345678
    expected = project_options(app.options)
    destination = make_app()
    destination.options = AppOptions(version=1.0, defaults=destination.defaults)
    destination.options.reset_from_defaults('MM')
    destination.ui.grid_gap_x_entry = destination.ui.grid_gap_y_entry = None
    destination.preferencesUiManager = Mock(resolve_pending_edits=Mock(return_value=True))
    destination.headless = True
    plugin = Mock()
    destination.app_plugins = [plugin]
    destination.geo_editor = SimpleNamespace(editor_options={'global_gridx': 0.0, 'global_gridy': 0.0,
                                                             'global_snap_max': 0.0})
    assert destination.app_units == destination.options['units'] == 'MM'
    reader = appIO(destination)
    restored_objects = []
    destination.collection.get_list.return_value = restored_objects

    def new_object(kind, name, initialize, *args, **kwargs):
        assert kind == 'geometry'
        obj = GeometryObject(name, destination)
        if initialize(obj, destination) == 'fail':
            return 'fail'
        restored_objects.append(obj)
        return obj

    destination.app_obj.new_object.side_effect = new_object
    destination.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
    destination.restore_project_objects_sig = Mock()
    destination.restore_project_objects_sig.emit.side_effect = reader.restore_project_objects
    path = str(tmp_path / 'project.FlatPrj')
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        geo = GeometryObject('geo', app)
        geo.tools[1]['solid_geometry'] = [LineString([(0.12345678912345678, 0.25), (1.25, 0.75)])]
        geo.tools[1]['tooldia'] = 0.012345678912345678
        app.collection.get_list.return_value = [geo]
        app.collection.get_active.return_value = None
        appIO(app).save_project(path, silent=True)
        proj = load_project_file(path, object_hook=dict2obj)
        with patch.object(reader, 'on_file_new_project', return_value=None):
            assert reader._restore_project_handler(proj, path, False, True, True, False)
    (restored,) = restored_objects
    assert proj['options'] == expected
    assert project_options(destination.options) == expected
    assert destination.app_units == destination.options['units'] == 'IN'
    # opening a project with other units runs the units step: plugins told, snap grid of the editor follows
    plugin.units_changed.assert_called_once_with()
    assert all(destination.geo_editor.editor_options[key] == destination.options[key]
               for key in ('global_gridx', 'global_gridy', 'global_snap_max'))
    assert restored.units == geo.units == 'IN'
    assert restored.bounds() == geo.bounds()
    assert restored.tools == geo.tools
    assert 'global_save_compressed' not in proj['options']
    assert all(is_project_key(key) for key in proj['options'])


import pytest


def _check_gcode_motion_distinguishes_arcs_and_rapid_travel():
    from tests.helpers_objects import gcode_motion

    moves, _ = gcode_motion('G21 G90\nG0 X2 Y3\nG1 Z-1 F100\nG2 X4 I1\n'
                            'G90.1 G3 I3 J3 X2\nG91.1 G2 I1\nG3 X4 R-2', 'MM')
    assert moves == [(0, '', (2, 3, 0)), (1, '', (2, 3, -1)),
                     (2, 'IJ', (4, 3, -1, 1, 0)), (3, 'IJ', (2, 3, -1, -1, 0)),
                     (2, 'IJ', (2, 3, -1, 1, 0)), (3, 'R', (4, 3, -1, -2))]


@pytest.fixture(scope='module')
def unit_workflow_apps(qt_app, tmp_path_factory):
    """Keep one real app per unit system; rebuilding every panel leaves thousands of widgets alive.

    The apps get their own data folder: the folder of the worker is shared, and the inch app saves global_default_units
    'IN' there, which a later App of another module (any test file in the same worker) would load as its own units.
    """
    from appMain import App
    from defaults import AppDefaults

    apps = {}
    with pytest.MonkeyPatch.context() as env:
        env.setenv('FLATCAM_DATA_PATH', str(tmp_path_factory.mktemp('unit-workflow-data')))
        for units in ('MM', 'IN'):
            def load(defaults, *args, **kwargs):
                defaults['global_default_units'] = units
                defaults['tools_film_scale_x_entry'] = 2.54

            with patch.object(AppDefaults, 'load', load):
                apps[units] = App(qapp=qt_app, headless=True)
    return apps


def test_inch_project_output_equals_mm_output(unit_workflow_apps, monkeypatch, tmp_path, subtests):
    for workflow in ['isolate', 'ncc', 'paint', 'cutout', 'drillcncjob', 'cncjob', 'film_length_scale',
                     'text_pdf_margins', 'gerber_buffer_render']:
        with subtests.test(workflow):
            folder = tmp_path / workflow
            folder.mkdir()
            _check_inch_project_output_equals_mm_output(workflow, unit_workflow_apps, monkeypatch, folder)


def _check_inch_project_output_equals_mm_output(workflow, unit_workflow_apps, monkeypatch, tmp_path):
    from tests.helpers_objects import assert_inch_geometry, inch_twin

    if workflow == 'cncjob':
        _check_gcode_motion_distinguishes_arcs_and_rapid_travel()

    def app_factory(global_default_units):
        app = unit_workflow_apps[global_default_units]
        app.collection.delete_all()
        app.options.reset_from_defaults(global_default_units)
        return app

    board = tmp_path / 'board.gbr'
    # The outline needs room for the factory four tabs; the other paths only need one small pad.
    aperture, center = ('20.0X16.0', '150000') if workflow == 'cutout' else ('4.0X3.0', '050000')
    board.write_text(f'%FSLAX24Y24*%\n%MOMM*%\n%ADD10R,{aperture}*%\n'
                     f'D10*\nX{center}Y{center}D03*\nM02*\n', encoding='ascii')
    drills = tmp_path / 'drills.drl'
    drills.write_text('M48\nMETRIC,TZ\nT01C1.270\n%\nT01\nX5.000Y5.000\n'
                      'X8.000Y6.000G85X11.000Y6.000\nM30\n', encoding='ascii')
    mm, inch = inch_twin(app_factory, (('open_gerber', board, 'board'),
                                     ('open_excellon', drills, 'drills')))

    if workflow == 'film_length_scale':
        from shapely.ops import unary_union
        from appPlugins.ToolFilm.Film import Film

        def film_shape(app):
            film = Film(app)
            film.set_tool_ui()
            film.ui.film_scale_type_combo.set_value(0)
            film.ui.scale_ref_combo.set_value(0)
            film.ui.film_scale_cb.set_value(True)
            source = unary_union(film.film_shapes(app.collection.get_by_name('board')))
            return source.bounds, film.transform_geometry([source], **film.read_transform_params())[0]

        (xmin, ymin, xmax, ymax), metric_shape = film_shape(mm)
        _, inch_shape = film_shape(inch)
        metric_bounds, inch_bounds = metric_shape.bounds, inch_shape.bounds
        assert_inch_geometry(metric_shape, inch_shape)
        assert metric_bounds == pytest.approx((xmin - 1.27, ymin, xmax + 1.27, ymax), rel=1e-9, abs=0)
        assert [value * 25.4 for value in inch_bounds] == pytest.approx(metric_bounds, rel=1e-9, abs=0)
        return

    if workflow == 'gerber_buffer_render':
        import numpy as np
        from shapely.ops import unary_union
        from vispy.gloo.context import FakeCanvas
        from appEditors.grb_plugins.GrbCommon import DrawToolShape, gerber_quad
        from appEditors.grb_plugins.GrbTransformationPlugin import buffer_selection
        from appGUI.VisPyVisuals import GLUTess, ShapeCollectionVisual

        tessellate = GLUTess.triangulate

        def render_buffer(app):
            editor = app.grb_editor
            source = unary_union(app.collection.get_by_name('board').solid_geometry)
            shape = DrawToolShape({'solid': source})
            distance = app.options['gerber_editor_buff_f']
            buffer_selection([shape], distance, 'round', gerber_quad(app, distance))
            buffered = shape.geo['solid']
            vertices = []

            # Observe real mesh vertices before VisPy packs them into float32 GPU buffers.
            def collect_vertices(tess, polygon):
                triangles, points = tessellate(tess, polygon)
                vertices.extend(points[index] for index in triangles)
                return triangles, points

            canvas = FakeCanvas()
            with monkeypatch.context() as setup:
                collection = ShapeCollectionVisual(linewidth=1, layers=3, pool=None,
                                                   fcoptions={'global_graphic_engine_3d_no_mp': True})
                setup.setattr(editor, 'shapes', collection)
                setup.setattr(GLUTess, 'triangulate', collect_vertices)
                indexes = editor.plot_shape(buffered)
                assert all(collection.data[index]['mesh_tris'].size for index in indexes)
            assert vertices
            return source, buffered, np.unique(vertices, axis=0)

        source, metric_buffer, metric_vertices = render_buffer(mm)
        _, inch_buffer, inch_vertices = render_buffer(inch)
        assert metric_buffer.area > source.area
        assert len(metric_vertices) < len(metric_buffer.exterior.coords) - 1
        assert [value * 25.4 for value in inch_buffer.bounds] == pytest.approx(
            metric_buffer.bounds, rel=1e-9, abs=0)
        assert inch_vertices.shape == metric_vertices.shape
        assert_inch_geometry(metric_buffer, inch_buffer)
        from shapely.geometry import MultiPoint
        assert_inch_geometry(MultiPoint(metric_vertices), MultiPoint(inch_vertices))
        metric_bounds = (*metric_vertices.min(axis=0), *metric_vertices.max(axis=0))
        inch_bounds = (*inch_vertices.min(axis=0), *inch_vertices.max(axis=0))
        assert [value * 25.4 for value in inch_bounds] == pytest.approx(metric_bounds, rel=1e-9, abs=0)
        return

    if workflow == 'text_pdf_margins':
        from types import SimpleNamespace
        from reportlab.lib.units import mm as points_per_mm
        from appEditors import appTextEditor

        def pdf_layout(app):
            output = tmp_path / f'{app.app_units}.pdf'
            layout = {}
            writer = appTextEditor.SimpleDocTemplate

            def write_pdf(filename, **kwargs):
                layout.update(kwargs)
                return writer(filename, **kwargs)

            with monkeypatch.context() as setup:
                # The headless canvas has no workspace paper catalog. Supply the factory A4 entry.
                setup.setattr(app, 'plotcanvas', SimpleNamespace(pagesize_dict={'A4': (210, 297)}))
                setup.setattr(appTextEditor, 'SimpleDocTemplate', write_pdf)
                setup.setattr(appTextEditor.FCFileSaveDialog, 'get_saved_filename',
                              lambda **kwargs: (str(output), ''))
                editor = appTextEditor.AppTextEditor(app=app, plain_text=True)
                editor.code_editor.setPlainText('FlatCAM text export')
                editor.handleSaveGCode(name='board')

            assert output.read_bytes().startswith(b'%PDF-')
            return (*layout['pagesize'], layout['leftMargin'], layout['rightMargin'],
                    layout['topMargin'], layout['bottomMargin'])

        metric_layout = pdf_layout(mm)
        assert metric_layout == pytest.approx([v * points_per_mm for v in (210, 297, 20, 20, 15, 10)],
                                              rel=1e-9, abs=0)
        assert pdf_layout(inch) == pytest.approx(metric_layout, rel=1e-9, abs=0)
        return

    def run(app):
        tcl = app.shell.tcl
        source = 'drills' if workflow in ('cncjob', 'drillcncjob') else 'board'
        args = {'ncc': ('-all',), 'cutout': ('-type', 'rect'),
                'cncjob': ('-milling_type', 'both')}.get(workflow, ())
        tcl.call(workflow, source, *args, '-outname', 'result')
        result = app.collection.get_by_name('result')
        assert result is not None, workflow
        return result

    metric_output, inch_output = run(mm), run(inch)
    from shapely.ops import unary_union
    from tests.helpers_objects import parts, gcode_motion

    errors = []

    def compare(label, metric, inches, *, rel=1e-9, abs_tol=0):
        converted = [value * 25.4 for value in inches]
        if converted != pytest.approx(metric, rel=rel, abs=abs_tol):
            errors.append(f'{label}: MM {metric!r}; IN in mm {converted!r}')

    is_job = workflow in ('cncjob', 'drillcncjob')
    if not is_job:
        compare('geometry bounds', metric_output.bounds(), inch_output.bounds())
    if not metric_output.tools or inch_output.tools.keys() != metric_output.tools.keys():
        errors.append(f'tool IDs: MM {list(metric_output.tools)}; IN {list(inch_output.tools)}')
    for key in metric_output.tools.keys() & inch_output.tools.keys():
        tool, twin = metric_output.tools[key], inch_output.tools[key]
        compare(f'tool {key} diameter', [tool['tooldia']], [twin['tooldia']])
        assert_inch_geometry(tool['solid_geometry'], twin['solid_geometry'])
        if not is_job:
            continue
        # CNCJob.bounds() can reflect parsed, rounded toolpaths rather than source geometry.
        geometries = [unary_union(list(parts(t['solid_geometry']))) for t in (tool, twin)]
        if any(geometry.is_empty for geometry in geometries):
            errors.append(f'tool {key} missing pre-text geometry')
        else:
            compare(f'tool {key} pre-text bounds', *(geometry.bounds for geometry in geometries))
        prefix = 'tools_drill_' if workflow == 'drillcncjob' else 'tools_mill_'
        for name in ('cutz', 'travelz', 'endz', 'depthperpass'):
            setting = prefix + name
            compare(f'tool {key} {setting}', [tool['data'][setting]], [twin['data'][setting]])

        metric_moves, metric_feeds = gcode_motion(metric_output.gc_start + '\n' + tool['gcode'], 'MM')
        inch_moves, inch_feeds = gcode_motion(inch_output.gc_start + '\n' + twin['gcode'], 'IN')
        if workflow == 'cncjob':
            # The hole alone cannot produce a cut at the far end of the slot.
            assert any(mode and xyz[2] < 0 and xyz[0] >= 11 for mode, _, xyz in metric_moves)
        for label, left, right, decimals in (
            ('XYZ moves', metric_moves, inch_moves, 'cncjob_coords_decimals'),
            ('feeds', metric_feeds, inch_feeds, 'cncjob_fr_decimals'),
        ):
            if len(left) != len(right):
                errors.append(f'tool {key} {label} count: MM {len(left)}; IN {len(right)}')
            digits = mm.options[decimals]
            assert digits == inch.options[decimals]
            tolerance = 0.5 * 10 ** -digits * 25.4 + 0.5 * 10 ** -digits
            for index, (a, b) in enumerate(zip(left, right)):
                if label == 'XYZ moves':
                    assert a[:2] == b[:2], (key, index, 'motion mode or arc definition', a, b)
                    metric_values, inch_values = a[2], b[2]
                else:
                    metric_values, inch_values = [a], [b]
                previous_errors = len(errors)
                compare(f'tool {key} emitted {label} #{index + 1}', metric_values, inch_values,
                        rel=0, abs_tol=tolerance)
                if len(errors) != previous_errors:
                    break
    assert not errors, '\n' + '\n'.join(errors)


@pytest.fixture
def unit_conversion_project(app):
    return make_unit_conversion_project(app)


def make_unit_conversion_project(app):
    from shapely.geometry import LineString
    from appHandlers.appHistory import HistoryManager
    from appHandlers.appProjects import ProjectManager
    from appObjects.CNCJobObject import CNCJobObject
    from appObjects.GeometryObject import GeometryObject
    from defaults import AppOptions
    from preprocessors.default import default

    app.preprocessors = {'default': default()}
    app.options = AppOptions('test', baseline=app.options, defaults=app.defaults)
    app.options['units'] = 'MM'
    app.options['tools_cutout_z'] = -1.234567890123
    app.headless = True
    app.delete_selection_shape = Mock()
    # what the real App always has when the units step runs
    app.geo_editor = app.grb_editor = app.exc_editor = app.exc_areas = None
    app.app_plugins = []
    app.rel_point1, app.rel_point2, app.pos_jump = (0, 0), (0, 0), (0, 0)
    app._mouse_click_pos, app._mouse_pos = [0, 0], [0, 0]
    app.proc_container.get_procs_count.return_value = 0
    app.app_obj.load_batches = {}
    app.ui = SimpleNamespace(units_label=QtWidgets.QLabel('[mm]'),
                             grid_gap_x_entry=QtWidgets.QLineEdit(str(app.options['global_gridx'])),
                             grid_gap_y_entry=QtWidgets.QLineEdit(str(app.options['global_gridy'])))
    gerber = make_gerber(app)
    geo = GeometryObject('routing', app)
    exc = make_excellon(app)
    job = CNCJobObject('job', app)
    path = LineString([(1.234567890123, 2.345678901234), (12.345678901234, 9.876543210987)])
    dia = 0.81234567890123
    geo.tools = {1: {'tooldia': dia, 'solid_geometry': [path], 'data': {
        'tools_mill_cutz': -0.234567890123, 'tools_mill_feedrate': 123.4567890123,
        'tools_mill_toolchangexy': (3.4567890123, 4.5678901234)}}}
    job.gcode = 'G21\nG90\nG0 X1 Y2\nG1 X12 Y9 F123\n'
    job.gcode_parsed = [{'geom': path, 'kind': ['C', 'S']}]
    job.solid_geometry = path
    job.tools = {1: {'tooldia': dia, 'gcode': job.gcode, 'gcode_parsed': job.gcode_parsed,
                     'solid_geometry': path, 'data': {}}}
    objects = [gerber, exc, geo, job]
    app.collection = FakeCollection(objects)
    app.projects = ProjectManager(app)
    app.history.undo_stack.append({'label': 'Move'})
    app.history.redo_stack.append({'label': 'Rotate'})
    other_history = HistoryManager(app, FakeCollection())
    other_history.undo_stack.append({'label': 'Other project'})
    app.projects.contexts.append(SimpleNamespace(history=other_history))
    return app, objects, other_history


def test_convert_project_units_round_trip(unit_conversion_project, monkeypatch, subtests):
    from appHandlers.appPlotManager import AppPlotManager
    from appHandlers.appUnits import convert_project_units

    from shapely.geometry import box
    from appCommon.Common import ExclusionAreas

    app, objects, other_history = unit_conversion_project
    _, exc, geo, job = objects
    grid_keys = ('global_gridx', 'global_gridy', 'global_snap_max')
    bounds_keys = ('xmin', 'ymin', 'xmax', 'ymax')
    app.geo_editor = SimpleNamespace(editor_options={key: app.options[key] for key in grid_keys}, ui=SimpleNamespace())
    app.exc_areas = ExclusionAreas(app)
    app.exc_areas.exclusion_areas_storage.append(
        {'idx': 1, 'obj_type': 'geometry', 'shape': box(1, 2, 11, 7), 'strategy': 'over', 'overz': 2.5, 'owner': None})
    for obj in objects:
        obj.obj_options.update(zip(bounds_keys, obj.bounds()))
    grid_original = [app.options[key] for key in grid_keys]

    def dimensions():
        tool = geo.tools[1]
        data = tool['data']
        area = app.exc_areas.exclusion_areas_storage[0]
        return (
            *[coord for obj in objects for coord in obj.bounds()],
            *[obj.obj_options[key] for obj in objects for key in bounds_keys],
            *area['shape'].bounds, area['overz'], *app.geo_editor.editor_options.values(),
            tool['tooldia'], data['tools_mill_cutz'], data['tools_mill_feedrate'],
            *data['tools_mill_toolchangexy'],
            *[t['tooldia'] for t in exc.tools.values()],
            *[coord for t in exc.tools.values() for p in t['drills'] for coord in (p.x, p.y)],
            *[t['tooldia'] for t in job.tools.values()], app.options['tools_cutout_z'],
        )

    original = dimensions()
    defaults = dict(app.defaults.defaults)
    for units, factor, label in [('IN', 1 / 25.4, '[in]'), ('MM', 1, '[mm]')]:
        assert convert_project_units(app, units, interactive=False) == 'ok'
        assert dimensions() == pytest.approx([value * factor for value in original], rel=1e-12, abs=0)
        assert all(obj.units.upper() == units for obj in objects)
        assert app.options['units'] == app.app_units == units
        assert app.ui.units_label.text() == label
        assert app.should_we_save and not app.history.undo_stack and not app.history.redo_stack
        assert other_history.undo_stack == [{'label': 'Other project'}]
        assert app.defaults.defaults == defaults
        # R3: snap() reads the project grid; R5: the stored bounds are the real bounds
        assert [app.geo_editor.editor_options[key] for key in grid_keys] == [app.options[key] for key in grid_keys]
        assert [app.options[key] for key in grid_keys] == pytest.approx([value * factor for value in grid_original])
        for obj in objects:
            assert [obj.obj_options[key] for key in bounds_keys] == list(obj.bounds())
    app.plot_all.assert_not_called()

    app.headless = False
    app.ui.plugin_scroll_area = Mock(widget=Mock(return_value=None))
    app.tool_shapes = app.hover_shapes = None
    app.clear_pool = Mock()
    app.inform = MagicMock()
    app.plot_manager = AppPlotManager(app)
    app.plot_all = app.plot_manager.plot_all
    monkeypatch.setattr(QtWidgets.QMessageBox, 'question', lambda *args: QtWidgets.QMessageBox.StandardButton.Yes)
    rendered = []
    for obj in objects:
        obj.obj_options['plot'] = obj is geo

    def render():
        rendered.append(geo.bounds())
        return outcome != 'false'

    for units, outcome in [('IN', 'success'), ('MM', 'false'), ('IN', 'dispatch error')]:
        with subtests.test(outcome=outcome), monkeypatch.context() as patch_case:
            app.should_we_save = False
            app.history.undo_stack.append({'label': 'Move'})
            app.history.redo_stack.append({'label': 'Rotate'})
            app.inform.reset_mock()
            rendered.clear()
            patch_case.setattr(geo, 'plot', render)
            if outcome == 'dispatch error':
                patch_case.setattr(app.plot_manager, 'plot_all', Mock(side_effect=RuntimeError('dispatch failed')))
                patch_case.setattr(app, 'plot_all', app.plot_manager.plot_all)
            assert convert_project_units(app, units, interactive=True) == 'ok'
            assert app.app_units == app.options['units'] == units
            assert app.should_we_save and not app.history.undo_stack and not app.history.redo_stack
            assert other_history.undo_stack == [{'label': 'Other project'}]
            assert app.defaults.defaults == defaults
            if outcome != 'dispatch error':
                assert rendered == [geo.bounds()]
            warned = any('Project converted, redraw failed' in call.args[0] for call in app.inform.emit.call_args_list)
            assert warned == (outcome != 'success')


def test_units_change_tells_every_plugin_and_closes_the_open_panel(unit_conversion_project, monkeypatch):
    from appHandlers.appUnits import convert_project_units
    from appTool import AppTool

    class Plugin(AppTool):
        refuse = False

        def __init__(self, app):
            super().__init__(app)
            self.cached = [1.0]
            self.told = 0

        def units_changed(self):
            self.cached = []
            self.told += 1

        def confirm_panel_release(self, reason):
            return not self.refuse

    app, _, _ = unit_conversion_project
    app.headless = False
    area, notebook, tab = QtWidgets.QScrollArea(), QtWidgets.QTabWidget(), QtWidgets.QWidget()
    notebook.addTab(tab, 'Plugin')
    app.ui.plugin_scroll_area, app.ui.notebook, app.ui.plugin_tab = area, notebook, tab
    shown, closed, sender = Plugin(app), Plugin(app), Plugin(app)
    app.app_plugins = [shown, closed, sender]
    app.tool_shapes = app.hover_shapes = None

    area.setWidget(shown)
    assert convert_project_units(app, 'IN', interactive=False) == 'ok'
    assert area.widget() is None and notebook.indexOf(tab) < 0
    assert [p.told for p in app.app_plugins] == [1, 1, 1] and not any(p.cached for p in app.app_plugins)

    # a panel that refuses the release (a connected Sender) stays open
    sender.refuse = True
    notebook.addTab(tab, 'Plugin')
    area.setWidget(sender)
    assert convert_project_units(app, 'MM', interactive=False) == 'ok'
    assert area.widget() is sender and notebook.indexOf(tab) >= 0
    assert [p.told for p in app.app_plugins] == [2, 2, 2]

    # a conversion that fails and rolls back does not close the panel
    area.setWidget(shown)
    monkeypatch.setattr('appHandlers.appUnits.refresh_unit_views', Mock(side_effect=RuntimeError('view failed')))
    assert convert_project_units(app, 'IN', interactive=False) == 'fail'
    assert app.options['units'] == 'MM'
    assert area.widget() is shown and notebook.indexOf(tab) >= 0


def test_convert_project_units_failure_changes_nothing(unit_conversion_project, monkeypatch, subtests):
    from copy import deepcopy
    from appHandlers import appUnits
    from appHandlers.appUnits import convert_project_units
    from appGUI.GUIElements import FCDoubleSpinner
    from appGUI.ObjectUI import CNCObjectUI
    from appGUI.preferences.PreferencesUIManager import PreferencesUIManager

    app, objects, _ = unit_conversion_project
    gerber, exc, geo, job = objects
    follow_units = app.projects._follow_units
    app.ui.units_label.setToolTip('Original metric tooltip')
    app.ui.snap_max_dist_entry = QtWidgets.QLineEdit('0.0500')
    app.resource_location = 'assets/resources'
    app.dec_format = round
    job.obj_options['tooldia'] = 0.81234567890123
    job.set_ui(CNCObjectUI(app=app))
    job.ui.tooldia_entry.set_value(0.975)
    manager = PreferencesUIManager.__new__(PreferencesUIManager)
    app.headless = False  # This case exercises GUI rollback, including the pending Preferences form.
    manager.ui = SimpleNamespace(app=app,
                                 cncjob_pref_form=SimpleNamespace(cncjob_gen_group=SimpleNamespace(
                                     update_atc_external_xy_visibility=lambda: None)))
    manager.defaults = app.defaults
    manager.locked = manager.locked_values = {}
    manager.defaults_form_fields = {key: FCDoubleSpinner() for key in ('tools_cutout_z', 'global_gridx')}
    for widget in manager.defaults_form_fields.values():
        widget.set_range(-100, 100)
        widget.set_precision(4)
    app.preferencesUiManager = manager
    # R4/R7: the app-level exclusion areas and the editor grid are part of the rollback
    from shapely.geometry import box
    from appCommon.Common import ExclusionAreas
    app.exc_areas = ExclusionAreas(app)
    app.exc_areas.exclusion_areas_storage.append(
        {'idx': 1, 'obj_type': 'geometry', 'shape': box(1, 2, 11, 7), 'strategy': 'over', 'overz': 2.5, 'owner': None})
    app.geo_editor = SimpleNamespace(editor_options={key: app.options[key] for key in
                                                     ('global_gridx', 'global_gridy', 'global_snap_max')},
                                    ui=SimpleNamespace())
    app.rel_point1 = (3.0, 4.0)
    manager.defaults_write_form()
    z_field, grid_field = manager.defaults_form_fields.values()

    def prefs_state():
        return (z_field.get_value(), grid_field.get_value(), manager._shown_units, manager.has_pending_edits())

    def state():
        additional = (
            ('follow_geometry', 'export_as_regions', 'gerber_units'),
            ('default_data',), ('_photocarve_unit_change',),
            ('gcode', 'gcode_parsed', 'gc_start', 'source_file', 'edited_source_file', 'prepend_snippet',
             'append_snippet', 'xy_toolchange', 'xy_end', 'z_cut', 'z_move', 'feedrate', 'z_feedrate',
             'feedrate_rapid', 'tooldia', 'z_toolchange', 'z_end', 'z_depthpercut', 'units_text'),
        )
        stores = [{k: getattr(obj, k) for k in (*obj.ser_attrs, *extra, 'file_units_factor',
                   '_drawing_tolerance', '_drawing_tolerance_units') if hasattr(obj, k)}
                  for obj, extra in zip(objects, additional)]
        for obj, values in zip(objects, stores):
            values['obj_options'] = dict(obj.obj_options)
        stores[0]['tools'] = {
            uid: {**record, 'macro': record['macro'].to_dict()} if 'macro' in record else record
            for uid, record in gerber.tools.items()
        }
        stores[0]['aperture_macros'] = {name: macro.to_dict() for name, macro in gerber.aperture_macros.items()}
        stores[0]['exc_areas'] = [dict(area) for area in app.exc_areas.exclusion_areas_storage]
        stores[0]['editor_grid'] = dict(app.geo_editor.editor_options)
        stores[0]['rel_point1'] = app.rel_point1
        return (stores, app.options.copy(), dict(app.defaults.defaults), app.app_units, app.should_we_save,
                app.history.undo_stack, app.history.redo_stack, (app.ui.units_label.text(),
                app.ui.units_label.toolTip(), app.ui.grid_gap_x_entry.text(), app.ui.grid_gap_y_entry.text(),
                app.ui.snap_max_dist_entry.text()))

    def partial_follow(**kwargs):
        assert all(obj.units == 'IN' for obj in objects)
        app.projects._follow_units = follow_units
        follow_units(**kwargs)
        assert app.exc_areas.exclusion_areas_storage[0]['shape'].bounds != (1, 2, 11, 7)  # scaled before the failure
        raise RuntimeError('unit view refresh failed')

    def bad_options(*args, **kwargs):
        raise ValueError('option conversion failed')

    for case in ('bad second object', 'partial view', 'editor', 'measurement', 'markers_tool', 'busy', 'cancel',
                 'invalid units', 'bad options', 'partial preferences', 'pending preferences',
                 'broken recovery widget'):
        with subtests.test(case=case), monkeypatch.context() as patch_case:
            manager.defaults_write_form()
            job.ui.tooldia_entry.set_value(0.975)
            app.inform.reset_mock()
            if case == 'bad second object':
                # Excellon scales its drills and slots before rejecting malformed machining data.
                patch_case.setitem(exc.obj_options, 'toolchangexy', '1,2,3')
            elif case == 'partial view':
                patch_case.setattr(app.projects, '_follow_units', partial_follow)
            elif case == 'editor':
                patch_case.setattr(app, 'call_source', 'geo_editor')
            elif case in ('measurement', 'markers_tool'):
                patch_case.setattr(app, 'call_source', case)
            elif case == 'busy':
                patch_case.setattr(app.proc_container.get_procs_count, 'return_value', 1)
            elif case == 'cancel':
                patch_case.setattr(QtWidgets.QMessageBox, 'question', lambda *args: QtWidgets.QMessageBox.StandardButton.No)
            elif case == 'bad options':
                patch_case.setattr(appUnits, 'convert_options', bad_options)
            elif case in ('partial preferences', 'broken recovery widget'):
                def fail_second_field(value):
                    if app.app_units == 'IN':
                        assert z_field.get_value() != before_prefs[0]
                        assert job.ui.tooldia_entry.get_value() != 0.975
                        raise RuntimeError('partial Preferences write')
                    grid_write(value)

                grid_write = grid_field.set_value
                patch_case.setattr(grid_field, 'set_value', fail_second_field)
                if case == 'broken recovery widget':
                    label_write = app.ui.units_label.setText

                    def fail_label_recovery(text):
                        if text == '[mm]':
                            raise RuntimeError('could not restore status label')
                        label_write(text)

                    patch_case.setattr(app.ui.units_label, 'setText', fail_label_recovery)
            elif case == 'pending preferences':
                z_field.set_value(-2.3456)
                patch_case.setattr(app.projects, '_follow_units', partial_follow)
            before_prefs = prefs_state()
            baseline = deepcopy(state())
            errors = []
            assert convert_project_units(app, 'invalid' if case == 'invalid units' else 'IN', interactive=case == 'cancel',
                                         on_error=errors.append) == ('cancelled' if case == 'cancel' else 'fail')
            if case in ('editor', 'measurement', 'markers_tool'):
                shown = ' '.join(errors + [call.args[0] for call in app.inform.emit.call_args_list]).lower()
                assert 'editor' in shown if case == 'editor' else (
                    'tool is active' in shown and 'editor' not in shown)
            current = state()
            for obj, actual, expected in zip(objects, current[0], baseline[0]):
                assert actual.keys() == expected.keys()
                for key in actual:
                    assert actual[key] == expected[key], (obj.kind, key)
            if case == 'broken recovery widget':
                assert current[1:-1] == baseline[1:-1]
                assert current[-1] == ('[in]', *baseline[-1][1:])
                assert any('some views could not be restored' in call.args[0]
                           for call in app.inform.emit.call_args_list)
            else:
                assert current[1:] == baseline[1:]
            assert job.gcode_parsed is job.tools[1]['gcode_parsed']
            assert prefs_state() == before_prefs
            assert job.ui.tooldia_entry.get_value() == 0.975
    app.plot_all.assert_not_called()


def test_geometry_tool_defaults_exclude_private_options():
    from unittest.mock import patch
    from appObjects.GeometryObject import GeometryObject

    app = make_app()
    app.options.update({'tools_grbl_pendant_token': 'synthetic-token',
                        'tools_grbl_console_history': ['synthetic-command'], 'tools_mill_feedrate': 123})
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        geo = GeometryObject('geo', app)
    data = geo.tools[1]['data']
    assert 'tools_grbl_pendant_token' not in data
    assert 'tools_grbl_console_history' not in data
    assert data['tools_mill_feedrate'] == 123


def test_project_save_scrubs_existing_tool_data_without_changing_live_data(tmp_path):
    from unittest.mock import patch
    from appObjects.GeometryObject import GeometryObject

    app = make_app()
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        geo = GeometryObject('geo', app)
    private = {'tools_grbl_pendant_token': 'synthetic-token', 'tools_grbl_console_history': ['synthetic-command']}
    data = geo.tools[1]['data']
    data.update(private, tools_mill_feedrate=123, cutz=-0.5)

    proj, _restored = save_and_load(app, [geo], tmp_path)

    saved = proj['objs'][0]['tools']['1']['data']
    assert not private.keys() & saved.keys()
    assert saved['tools_mill_feedrate'] == 123 and saved['cutz'] == -0.5
    assert {key: data[key] for key in private} == private


def test_exclusion_zones_survive_save_and_load(tmp_path):
    from unittest.mock import patch
    from shapely.geometry import box
    from appObjects.GeometryObject import GeometryObject
    app = make_app()
    grb = make_gerber(app)
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        geo = GeometryObject('geo', app)
    geo.tools = {1: dict(geo.default_tool(), solid_geometry=[box(0, 0, 1, 1)])}
    store = {'isolation': [box(1, 2, 3, 4)], 'ncc': [box(10, 10, 12, 11)], 'paint': [box(5, 5, 6, 6)]}
    for obj in (grb, geo):
        obj.exclusion_zones = {key: list(zones) for key, zones in store.items()}
        obj.zones_always_drawn = True
    __, restored = save_and_load(app, [grb, geo], tmp_path)
    assert len(restored) == 2
    for obj in restored:
        assert {k: [z.wkb for z in v] for k, v in obj.exclusion_zones.items()} == \
               {k: [z.wkb for z in v] for k, v in store.items()}
        assert obj.zones_always_drawn is True
    # a project saved before the zones existed loads with none
    saved = geo.to_dict()
    saved.pop('exclusion_zones'), saved.pop('zones_always_drawn')
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        old = GeometryObject('old', app)
    old.from_dict(saved)
    assert old.exclusion_zones == {} and old.zones_always_drawn is False
    # a project with the flat list of NCC + Paint: both plugins keep the zones, Isolation has none
    saved['exclusion_zones'] = [box(1, 2, 3, 4)]
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        flat = GeometryObject('flat', app)
    flat.from_dict(saved)
    assert sorted(flat.exclusion_zones) == ['ncc', 'paint']
    assert flat.zones_of('ncc')[0].equals(box(1, 2, 3, 4)) and flat.zones_of('isolation') == []


def test_saved_geometry_and_cncjob_hold_the_keys_the_previous_release_reads(tmp_path):
    # The previous release can not run in this suite: it was checked by hand (it showed an empty Geometry without them).
    from unittest.mock import patch
    from shapely.geometry import LineString
    from appObjects.CNCJobObject import CNCJobObject
    from appObjects.GeometryObject import GeometryObject
    from tests.helpers_objects import make_app_0b
    app = make_app()
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        geo = GeometryObject('geo', app)
        job_app = make_app_0b()
        job = CNCJobObject('job', job_app)
        job_back = CNCJobObject('job_back', job_app)
    lines = {1: LineString([(0, 0), (1, 1)]), 2: LineString([(5, 5), (9, 5)])}
    geo.tools = {uid: dict(geo.default_tool(), solid_geometry=[line]) for uid, line in lines.items()}
    proj, restored = save_and_load(app, [geo], tmp_path)
    assert proj['objs'][0]['multigeo'] is True
    assert {uid: t['solid_geometry'] for uid, t in restored[0].tools.items()} == {uid: [line] for uid, line in lines.items()}

    job.tools = {uid: {'gcode': 'G1 X%d\n' % uid, 'gcode_parsed': [], 'solid_geometry': [], 'data': {}, 'tooldia': 0.5}
                 for uid in (1, 2)}
    saved = job.to_dict()
    assert saved['multitool'] is True
    job_back.from_dict(saved)
    assert {uid: t['gcode'] for uid, t in job_back.tools.items()} == {1: 'G1 X1\n', 2: 'G1 X2\n'}


def test_project_file_holds_the_machine_profile_name_and_hash_only_with_an_active_profile(tmp_path):
    from appCommon.ProjectFile import load_project_file
    from appCommon.machine_profile.profile import MachineProfile, content_hash, save_profile
    app = make_app()
    io = appIO(app)
    app.collection.get_list.return_value = []
    app.collection.get_active.return_value = None
    assert io.save_project(str(tmp_path / 'plain.FlatPrj'), silent=True) is True
    assert 'machine_profile' not in load_project_file(str(tmp_path / 'plain.FlatPrj'))
    profile = MachineProfile(name='bench', toolchange=(1.0, 2.0, 3.0))
    save_profile(profile, str(tmp_path / 'profiles'))
    app.options.update(global_machine_profile='bench', global_machine_profiles_folder=str(tmp_path / 'profiles'))
    assert io.save_project(str(tmp_path / 'with.FlatPrj'), silent=True) is True
    assert load_project_file(str(tmp_path / 'with.FlatPrj'))['machine_profile'] == {
        'name': 'bench', 'hash': content_hash(profile)}

def test_save_project_object_serialization_error_is_a_failure(tmp_path):
    app = make_app()
    io = appIO(app)
    app.collection.get_list.return_value = [SimpleNamespace(to_dict=Mock(side_effect=ValueError('bad object')))]
    app.collection.get_active.return_value = None
    path = tmp_path / 'bad_object.FlatPrj'
    assert io.save_project(str(path), silent=True) is False
    assert app.save_in_progress is False
    assert not path.exists()


class TestProjectRoundTrip:
    def test_cnc_selection_survives_project_restore(self, app, tmp_path):
        from copy import deepcopy
        from pathlib import Path
        from appObjects.CNCJobObject import CNCJobObject
        from appGUI.ObjectUI import CNCObjectUI
        from tests.test_cncjob_export_gcode import _ui_app

        app.__dict__.update(_ui_app().__dict__)
        app.collection.get_list.return_value = []
        fixture = Path(__file__).parent / 'data' / 'single_tool_model' / 'old_imported_cnc.json'
        # an object cut from a project that the previous application saved
        original = load_project_file(str(fixture), object_hook=dict2obj)['objs'][0]
        for alias in ('original', 'tools', 'cnc_tools', 'exc_cnc_tools'):
            for selected in ((None, [], ['1']) if alias == 'original' else (None, [], [3, '1'], ['1'])):
                entry = deepcopy(original)
                tool = deepcopy(next(iter(entry['tools'].values())))
                tool['gcode'] = entry['gcode']
                tool['gcode_parsed'] = entry['gcode_parsed']
                if alias != 'original':
                    tool.setdefault('data', {}).update({
                        'tools_mill_offset_value': 'Path', 'tools_mill_job_type': 0,
                        'tools_mill_tool_shape': 0})
                    entry['tools'] = {str(uid): deepcopy(tool) for uid in (1, 2, 3)}
                    if alias != 'tools':
                        entry[alias] = entry.pop('tools')
                if alias != 'original' or selected is not None:
                    entry.pop('used_tools', None)
                    if selected is not None:
                        entry['used_tools'] = selected
                path = tmp_path / 'cnc.FlatPrj'
                save_project_file(str(path), {'objs': [entry], 'options': {}, 'version': 9.0}, default=to_dict)
                project = load_project_file(str(path), object_hook=dict2obj)
                restored = []

                def new_object(kind, name, initialize, *args, **kwargs):
                    job = CNCJobObject(name, app)
                    assert initialize(job, app) != 'fail'
                    restored.append(job)
                    return job

                app.app_obj.new_object.side_effect = new_object
                app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
                appIO(app).restore_project_objects(project, str(path), True, False)
                assert len(restored) == 1
                job = restored[0]
                expected = [1, 2, 3] if selected is None else [int(uid) for uid in selected]
                if alias == 'original' and selected is None:
                    expected = [1]
                assert job.used_tools == expected, (alias, selected)
                assert list(job.tools) == ([1] if alias == 'original' else [1, 2, 3])
                for record in job.tools.values():
                    assert record['gcode'] == tool['gcode']
                    assert record['data'] == tool['data']
                    assert record['gcode_parsed'] == tool['gcode_parsed']
                job.set_ui(CNCObjectUI(app=app))
                if alias == 'exc_cnc_tools':
                    job.build_excellon_cnc_tools()
                    table = job.ui.exc_cnc_tools_table
                else:
                    job.build_cnc_tools_table()
                    table = job.ui.cnc_tools_table
                assert table.rowCount() == len(expected)
                assert all(table.item(row, 1) is not None for row in range(len(expected)))
                job.plot2 = Mock()
                job.shapes._indexes = []
                job.plot()
                assert job.plot2.call_count == len(expected)

        # an old single-tool job saved an empty selection: after the load its only tool is shown
        # (a job of the previous application saves its preprocessor as 'tools_mill_ppname_g'; one of FlatCAM 8.99 as
        # 'ppname_g')
        for key in ('tools_mill_ppname_g', 'ppname_g'):
            entry = load_project_file(str(fixture.parent / 'old_single_tool_cnc.json'),
                                      object_hook=dict2obj)['objs'][0]
            assert entry['used_tools'] == [] and entry['tools'] == {}
            options = {k: v for k, v in entry['obj_options'].items() if k != 'tools_mill_ppname_g'}
            entry.update(obj_options=dict(options, **{key: 'GRBL_11'}))
            path = tmp_path / 'old_cnc.FlatPrj'
            save_project_file(str(path), {'objs': [entry], 'options': {}, 'version': 9.0}, default=to_dict)
            restored.clear()
            appIO(app).restore_project_objects(load_project_file(str(path), object_hook=dict2obj), str(path),
                                               True, False)
            assert restored[0].used_tools == [1]
            # the preprocessor saved with the job makes the header, not the current preference
            assert restored[0].tools[1]['data']['tools_mill_ppname_g'] == 'GRBL_11', key

    def test_gerber_and_excellon_survive_save_and_restore(self, app, tmp_path):
        grb = make_gerber(app, name='grb')
        exc = make_excellon(app, name='exc')
        for t, data in ((1, {'cutz': -1.7, 'tag': 'a'}), (2, {'cutz': -2.0}), (3, {'cutz': -0.5, 'multidepth': True})):
            exc.tools[t]['data'] = data
        proj, restored = save_and_load(app, [grb, exc], tmp_path)
        assert [o['kind'] for o in proj['objs']] == ['gerber', 'excellon']
        assert len(restored) == 2
        grb2, exc2 = restored
        assert (grb2.kind, exc2.kind) == ('gerber', 'excellon')

        # Gerber
        assert grb2.units == grb.units == 'MM'
        assert (grb2.int_digits, grb2.frac_digits) == (4, 6)
        assert grb2.source_file == grb.source_file
        assert grb2.obj_options['name'] == 'grb'
        assert_poly_equiv(grb2.solid_geometry, grb.solid_geometry, rel=1e-6, abs_tol=1e-4, msg='gerber project')
        assert_coords_close(grb2.follow_geometry, grb.follow_geometry, atol=2e-6)
        assert set(grb2.aperture_macros) == {'OUTL', 'RING'}
        for name, macro in grb.aperture_macros.items():
            assert (grb2.aperture_macros[name].name, grb2.aperture_macros[name].raw) == (macro.name, macro.raw)
        assert_same_tools(grb.tools, grb2.tools, 'gerber')
        assert all(isinstance(k, int) for k in grb2.tools)

        # Excellon
        assert exc2.units == exc.units == 'MM'
        assert exc2.zeros == exc.zeros
        assert exc2.obj_options['name'] == 'exc'
        assert_same_tools(exc.tools, exc2.tools, 'excellon')
        assert exc2.tools[3]['data'] == {'cutz': -0.5, 'multidepth': True}
        assert exc2.tools[1]['data'] == {'cutz': -1.7, 'tag': 'a'}
        assert_poly_equiv(exc2.solid_geometry, exc.solid_geometry, rel=1e-6, abs_tol=1e-4, msg='excellon project')


# ======================================================================
# merged from tests/test_project_save_wkt.py
# ======================================================================
"""The project_m2 save makes the WKT of all the geometries at once (camlib.geometry_wkt_cache()).

The saved file must keep the format that older versions read (WKT in {"__class__": "Shply", "__inst__": ...}) and
read back to exactly the same coordinates. appIO.save_project() must not call shapely.wkt.dumps() once per
geometry.
"""

import json
import os
import sys
import tempfile
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shapely
from shapely import affinity
from shapely.geometry import GeometryCollection, LinearRing, LineString, MultiPolygon, Point, Polygon

from PyQt6 import QtWidgets

import camlib
from appCommon.ProjectFile import load_project_file, save_project_file
from appHandlers.appIO import appIO
from camlib import ApertureMacro, dict2obj, geometry_wkt_cache, project_json_default
from defaults import AppDefaults

# 16 fixed decimals keep only 15 significant digits of this number: shapely.wkt.dumps() loses its last bits
SMALL = 0.012345678901234567


def geometries():
    square = Polygon([(12.445678, 3.1), (13.2, 3.1), (13.2, 4.75), (12.445678, 4.75)],
                     holes=[[(12.6, 3.3), (12.9, 3.3), (12.9, 3.6)]])
    circle = Point(1.0 / 3.0, 2.0 / 7.0).buffer(0.1234567)
    return [
        square,
        circle,
        LineString([(SMALL, 0.2), (0.3, 0.4), (1e-9, 123456.789)]),
        LinearRing([(0, 0), (1, 0), (1, SMALL)]),
        MultiPolygon([square, circle.buffer(5).difference(circle.buffer(4))]),
        Polygon(),
        GeometryCollection([Point(1, 2), LineString([(0, 0), (2, 2)])]),
    ]


def project_m2(geoms):
    macro = ApertureMacro(name='M1')
    macro.raw = '21,1,0.5,0.5,0,0,0'
    return {
        "objs": [
            {"options": {"name": "a"}, "solid_geometry": geoms[:4],
             "tools": {1: {"solid_geometry": [geoms[1]]}}, "macros": {"M1": macro}},
            {"options": {"name": "b"}, "solid_geometry": geoms[4:], "value": 1.5},
        ],
        "options": {"units": "MM"},
        "version": 9.0,
    }


def read_back_geometries(loaded):
    return loaded['objs'][0]['solid_geometry'] + loaded['objs'][1]['solid_geometry']


class TestGeometryWktCache(unittest.TestCase):

    def setUp(self):
        self.geoms = geometries()
        self.data = project_m2(self.geoms)

    def test_geometry_replaced_during_the_save_is_written_as_it_is_now(self):
        # the save dict shares the tool dicts of the objects (to_dict() is a shallow copy) and the project_m2 can
        # change while it is saved: a rotate replaces the geometries, the freed ones leave their id() to new ones
        tool = {'solid_geometry': [LineString([(i, 0), (i, 1)]) for i in range(50)]}
        data = {'objs': [{'tools': {1: tool}}]}
        cache = geometry_wkt_cache(data)
        for _turn in range(2):
            tool['solid_geometry'] = [affinity.rotate(geo, 90, origin=(0, 0)) for geo in tool['solid_geometry']]

        text = json.dumps(data, default=project_json_default(cache))
        written = json.loads(text, object_hook=dict2obj)['objs'][0]['tools']['1']['solid_geometry']
        self.assertEqual(len(written), len(tool['solid_geometry']))
        for now, read in zip(tool['solid_geometry'], written):
            self.assertTrue(shapely.equals_exact(now, read, 0))


class TestProjectFileWithWktCache(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.filename = os.path.join(self.tmp.name, 'p.FlatPrj')
        self.geoms = geometries()
        self.data = project_m2(self.geoms)

    def save(self, data, compression_level):
        save_project_file(self.filename, data, default=project_json_default(geometry_wkt_cache(data)),
                          compression_level=compression_level)

    def test_round_trip_is_exact(self):
        for level in (None, 3):
            with self.subTest(level=level):
                self.save(self.data, level)
                loaded = load_project_file(self.filename, object_hook=dict2obj)
                got = read_back_geometries(loaded)
                self.assertEqual(len(got), len(self.geoms))
                for original, read in zip(self.geoms, got):
                    self.assertEqual(original.geom_type, read.geom_type)
                    self.assertTrue(shapely.equals_exact(original, read, 0), original.geom_type)
                tool_geo = loaded['objs'][0]['tools']['1']['solid_geometry'][0]
                self.assertTrue(shapely.equals_exact(tool_geo, self.geoms[1], 0))
                macro = loaded['objs'][0]['macros']['M1']
                self.assertIsInstance(macro, ApertureMacro)
                self.assertEqual(macro.raw, '21,1,0.5,0.5,0,0,0')

    def test_compressed_save_with_inf_keeps_the_geometries(self):
        # the second write (inf and nan replaced by null) copies the dicts and lists, not the geometries
        self.data['options']['bad'] = [float('inf'), 1.5]
        self.save(self.data, 3)
        loaded = load_project_file(self.filename, object_hook=dict2obj)
        self.assertEqual(loaded['options']['bad'], [None, 1.5])
        self.assertTrue(shapely.equals_exact(read_back_geometries(loaded)[2], self.geoms[2], 0))


class TestSaveProject(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.qt_app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.filename = os.path.join(self.tmp.name, 'p.FlatPrj')
        self.geoms = geometries()
        data = project_m2(self.geoms)
        defaults = AppDefaults()
        self.app = SimpleNamespace(
            log=Mock(), inform=Mock(), splash=None, worker_task=Mock(), options=dict(defaults.defaults),
            defaults=defaults, app_units='MM', version='test', new_project_signal=Mock(),
            proc_container=SimpleNamespace(new=lambda text: nullcontext()),
            collection=Mock(), save_in_progress=False, start_delayed_quit=Mock())
        self.app.collection.get_active.return_value = None
        self.app.collection.get_list.return_value = [SimpleNamespace(to_dict=lambda d=obj: d) for obj in data['objs']]
        self.io = appIO(self.app)


# ======================================================================
# merged from tests/test_project_load_cleanup.py
# ======================================================================
"""Project parse failures must clean up on the GUI thread."""

import json
import os
import tempfile
import threading
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from PyQt6 import QtCore, QtGui, QtWidgets, QtTest

from appHandlers.appIO import appIO
from defaults import AppOptions


class ProjectSignals(QtCore.QObject):
    new_project = QtCore.pyqtSignal()
    restore = QtCore.pyqtSignal(object, str, bool, bool, bool, bool)
    objects = QtCore.pyqtSignal(object, str, bool, bool)
    opened = QtCore.pyqtSignal(str, str)


class TestProjectLoadCleanup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.window = QtWidgets.QWidget()
        self.addCleanup(self.window.close)
        self.window.set_ui_title = Mock()
        self.signals = ProjectSignals()
        self.tasks = []
        self.app = SimpleNamespace(
            log=Mock(), inform=Mock(), splash=Mock(), app_units='MM', preferencesUiManager=Mock(), headless=False,
            options=AppOptions(version='test', baseline={}, defaults={}), defaults={},
            ui=self.window, new_project_signal=self.signals.new_project,
            restore_project=self.signals.restore, restore_project_objects_sig=self.signals.objects,
            worker_task=SimpleNamespace(emit=self.tasks.append),
            proc_container=SimpleNamespace(new=lambda text: nullcontext()),
            project_filename='previous.FlatPrj', resource_location='assets/resources',
            app_obj=SimpleNamespace(load_batches=set()), history=Mock())
        self.io = appIO(self.app)
        self.signals.restore.connect(self.io.restore_project_handler)
        self.io.on_file_new_project = Mock()
        # an interactive load shows a message box on a failure
        critical = patch.object(QtWidgets.QMessageBox, 'critical')
        self.critical = critical.start()
        self.addCleanup(critical.stop)
        warning = patch.object(QtWidgets.QMessageBox, 'warning')
        self.warning = warning.start()
        self.addCleanup(warning.stop)
        self.done = []
        self.io.project_load_done.connect(lambda ok, name, failed: self.done.append((ok, name, failed)))

    def wait_for(self, predicate):
        timer = QtCore.QElapsedTimer()
        timer.start()
        while not predicate() and timer.elapsed() < 2000:
            QtTest.QTest.qWait(1)
        self.assertTrue(predicate(), 'GUI completion timed out')

    def parse(self, text, unreadable=False, request_from_worker=False):
        filename = os.path.join(self.directory.name, 'project.FlatPrj')
        with open(filename, 'w') as stream:
            stream.write(text)
        if request_from_worker:
            request = threading.Thread(target=lambda: self.io.open_project(filename, cli=None))
            request.start()
            request.join(2)
            self.assertFalse(request.is_alive())
            self.assertFalse(self.tasks)
        else:
            self.io.open_project(filename)
        self.wait_for(lambda: bool(self.tasks))
        task = self.tasks.pop()
        errors = []

        def run():
            try:
                task['fcn'](*task['params'])
            except Exception as error:
                errors.append(error)

        if unreadable:
            with patch('builtins.open', side_effect=PermissionError('denied')):
                worker = threading.Thread(target=run)
                worker.start()
                worker.join(2)
        else:
            worker = threading.Thread(target=run)
            worker.start()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(errors)

    def test_bad_project_keeps_the_current_project_and_leaves_no_batch(self):
        cases = (('not JSON or LZMA', False), ('{}', True), ('[]', False), ('{}', False),
                 ('{"objs":null,"options":{}}', False), ('{"objs":[null],"options":{}}', False),
                 ('{"objs":[],"options":[]}', False))
        for text, unreadable in cases:
            with self.subTest(text=text, unreadable=unreadable):
                self.window.set_ui_title.reset_mock()
                self.parse(text, unreadable=unreadable)
                # the failure restores the title of the current project on the GUI thread
                self.wait_for(lambda: self.window.set_ui_title.call_args_list[-1:] == [call(name='previous.FlatPrj')])
                self.assertEqual(self.app.project_filename, 'previous.FlatPrj')
                self.assertFalse(self.app.app_obj.load_batches)
                # one result for each request, with the reason shown to the user
                self.assertEqual([item[0] for item in self.done], [False])
                self.assertEqual(self.critical.call_count, 1)
                self.done.clear()
                self.critical.reset_mock()


    def restore_objects(self, objs, object_factory=None):
        """Restore objects with a factory that builds simple objects. Non-interactive: no dialogs."""
        class Obj:
            def __init__(self, kind, name):
                self.kind = kind
                self.obj_options = {}
                if kind != 'script':
                    self.tools = {}

            def from_dict(self, d):
                if d.get('boom'):
                    raise ValueError('bad data')
                self.obj_options = dict(d['obj_options'])
                if hasattr(self, 'tools'):
                    self.tools = d.get('tools', {})

            def on_options_change(self, *args):
                pass

        created = []

        def new_object(kind, name, initialize, **kwargs):
            obj = object_factory(kind, name) if object_factory else Obj(kind, name)
            if initialize(obj, self.app) == 'fail':
                return 'fail'
            created.append((name, obj))
            return obj

        self.app.app_obj = SimpleNamespace(load_batches=set(), new_object=new_object)
        self.app.file_opened = self.signals.opened
        self.app.should_we_save = False
        self.app.project_filename = None
        self.io.restore_project_objects({'objs': objs, 'options': {}}, 'board.FlatPrj', True, False)
        task = self.tasks.pop()
        task['fcn'](*task['params'])
        return created

    def test_legacy_cnc_tool_aliases_restore_the_tools_that_are_exported_and_plotted(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from tests.test_cncjob_export_gcode import _ui_job, _ui_app
        from preprocessors.default import default

        path = LineString([(2, 3), (8, 9)])
        parsed = [{'geom': path, 'kind': ['C', 'S']}]
        for alias, key in (('cnc_tools', '7'), ('exc_cnc_tools', '0.8')):
            with self.subTest(alias=alias), TemporaryDirectory() as tmp:
                app = _ui_app()
                app.preprocessors = {'default': default()}
                job = _ui_job(app)
                saved = job.to_dict()
                # FlatCAM 8.994 saves both aliases and leaves the unused one empty (issue #87)
                saved.update(cnc_tools={}, exc_cnc_tools={})
                saved.update(tools=None, multitool=True, used_tools=[key], gcode='G1 X8 Y9\n',
                             **{alias: {key: {'data': {'tools_mill_feedrate': 42}, 'gcode': 'G1 X8 Y9\n',
                                              'gcode_parsed': parsed, 'solid_geometry': [path]}}})
                uid = int(key) if alias == 'cnc_tools' else float(key)
                if alias == 'cnc_tools':
                    saved[alias][key]['tooldia'] = 0.8
                for reopened in (False, True):
                    if reopened:
                        filename = str(Path(tmp) / 'upgraded.FlatPrj')
                        save_project_file(filename, {'objs': [job.to_dict()], 'options': {}, 'version': 9.0},
                                          default=to_dict)
                        saved = load_project_file(filename, object_hook=dict2obj)['objs'][0]
                        job = _ui_job(app)
                    created = self.restore_objects([saved], object_factory=lambda kind, name: job)
                    self.assertEqual(len(created), 1)
                    self.assertEqual(job.used_tools, [uid])
                    self.assertEqual(job.obj_options['type'], 'Geometry' if alias == 'cnc_tools' else 'Excellon')
                    self.assertEqual(job.gcode, 'G1 X8 Y9\n')
                    self.assertEqual(job.tools[uid]['tooldia'], 0.8)
                    self.assertEqual(job.tools[uid]['data'], {'tools_mill_feedrate': 42})
                    self.assertEqual(job.tools[uid]['solid_geometry'], [path])
                    job.plot2 = Mock()
                    job.mark_full_plot = Mock()
                    job.plot()
                    self.assertEqual(job.plot2.call_count, 1)
                    self.assertEqual(job.plot2.call_args.kwargs['gcode_parsed'], parsed)
                    self.assertIn('G1 X8 Y9', job.export_gcode(to_file=True).getvalue())

    def test_multitool_job_without_tools_loads(self):
        from tests.test_cncjob_export_gcode import _ui_job, _ui_app
        from preprocessors.default import default

        for gcode in ('G1 X8 Y9\n', ''):
            with self.subTest(gcode=gcode):
                app = _ui_app()
                app.preprocessors = {'default': default()}
                job = _ui_job(app)
                saved = job.to_dict()
                saved.pop('used_tools', None)
                saved.update(tools=None, multitool=True, cnc_tools={}, exc_cnc_tools={}, gcode=gcode)
                created = self.restore_objects([saved], object_factory=lambda kind, name: job)
                self.assertEqual(len(created), 1)
                if gcode:
                    self.assertEqual(job.used_tools, [1])
                    self.assertIn('G1 X8 Y9', job.export_gcode(to_file=True).getvalue())
                else:
                    self.assertEqual((job.tools, job.used_tools), ({}, []))

    def test_script_and_bad_objects_do_not_stop_the_load(self):
        opened = Mock()
        self.signals.opened.connect(opened)
        created = self.restore_objects([
            {'kind': 'script', 'obj_options': {'name': 'run'}},
            {'kind': 'gerber', 'boom': True, 'obj_options': {'name': 'broken'}},
            {'kind': 'gerber'},
            {'kind': 'document', 'obj_options': {'name': 'notes'}},
            {'kind': 'gerber', 'obj_options': {'name': 'top'}, 'tools': {'10': {}}},
        ])
        self.assertEqual([name for name, _obj in created], ['run', 'notes', 'top'])
        self.assertEqual(list(created[2][1].tools), [10])
        self.assertEqual(self.done, [(True, 'board.FlatPrj', ['broken', '#3'])])
        # the file is not the project file: a Save must ask for a path; the recent list still gets it
        self.assertIsNone(self.app.project_filename)
        self.assertTrue(self.app.should_we_save)
        self.assertEqual(opened.call_count, 1)


    def test_empty_project_parses_and_finishes_batch(self):
        from appObjects.AppObject import AppObject

        tree = QtWidgets.QTreeView()
        # An empty real selection model is enough; no object UI is constructed.
        model = QtGui.QStandardItemModel()
        tree.setModel(model)
        self.addCleanup(tree.close)
        self.app.collection = Mock()
        self.app.collection.view = tree
        self.app.collection.get_list.return_value = []
        self.app.collection.get_active.return_value = None
        self.app.regFK = Mock()
        self.app.flush_recent_items = Mock()
        self.app.on_notebook_tab_changed = Mock()
        self.app.on_zoom_fit = Mock()
        self.app.on_plots_updated = Mock()
        self.app.file_opened = self.signals.opened
        self.app.app_obj = AppObject(self.app)
        self.window.notebook = Mock()
        self.window.properties_tab = object()
        self.signals.objects.connect(self.io.restore_project_objects)
        opened = Mock()
        self.signals.opened.connect(opened)
        dialog = Mock()
        no = object()
        dialog.clickedButton.return_value = no
        with patch('appHandlers.appIO.FCMessageBox', return_value=dialog):
            dialog.addButton.side_effect = [object(), no]
            self.app.should_we_save = True
            self.parse(json.dumps({'objs': [], 'options': {}}))
            self.wait_for(lambda: bool(self.tasks))
            self.assertTrue(self.app.should_we_save)
            task = self.tasks.pop()
            worker = threading.Thread(target=lambda: task['fcn'](*task['params']))
            worker.start()
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.wait_for(lambda: not self.app.app_obj.load_batches)
            self.assertFalse(self.app.should_we_save)
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(self.app.flush_recent_items.call_count, 1)


# ======================================================================
# merged from tests/test_project_context.py
# ======================================================================
"""Tests for ProjectContext and its helper functions."""

import os
import unittest

from appObjects.ProjectContext import ProjectContext, name_from_filename


# ======================================================================
# merged from tests/test_project_context_menu.py
# ======================================================================
"""
The context menu of the Project tab shows the entries that apply to the selected objects, and View Source does not
open an empty Source Editor for an object without a source (a Geometry made by a tool).

    python tests/test_project_context_menu.py
"""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6 import QtCore, QtWidgets                        # noqa: E402

from appObjects.ObjectCollection import ObjectCollection   # noqa: E402

_qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def make_ui():
    """The entries of the Project tab context menu, as MainGUI builds them."""
    menu = QtWidgets.QMenu()
    ui = SimpleNamespace(menuproject=menu)
    ui.menuprojectenable = menu.addAction('Enable Plot')
    ui.menuprojectdisable = menu.addAction('Disable Plot')
    ui.menuprojectcolor = menu.addMenu('Set Color')
    ui.menuprojectcolor.addAction('Red')
    ui.menuprojectviewsource = menu.addAction('View Source')
    ui.menuprojectedit = menu.addAction('Edit')
    ui.menuprojectcopy = menu.addAction('Copy')
    ui.menuprojectdelete = menu.addAction('Delete')
    ui.menuprojectsave = menu.addAction('Save')
    ui.menuprojectproperties = menu.addAction('Properties')
    ui.menuprojectexport = menu.addMenu('Export')
    ui.menuprojectexport_dxf = ui.menuprojectexport.addAction('DXF')
    ui.menuprojectexport_svg = ui.menuprojectexport.addAction('SVG')
    ui.menuprojectexport_png = ui.menuprojectexport.addAction('PNG')
    ui.menuprojectexport_pdf = ui.menuprojectexport.addAction('PDF')
    ui.menuprojectjoin = menu.addMenu('Join')
    return ui


def make_collection():
    app = mock.MagicMock()
    app.resource_location = "."
    app.options = {
        "global_allow_edit_in_project_tab": False,
        "global_proj_item_color_dark": "#FFFFFFFF",
        "global_proj_item_dis_color_dark": "#808080FF",
        "global_proj_item_color_light": "#000000FF",
        "global_proj_item_dis_color_light": "#808080FF",
    }
    col = ObjectCollection(app)
    app.ui = make_ui()
    return col


def obj(kind, name='obj', plot=True, **attrs):
    return SimpleNamespace(kind=kind, obj_options={'name': name, 'plot': plot}, **attrs)


class TestMenuRequest(unittest.TestCase):

    def setUp(self):
        self.col = make_collection()
        self.ui = self.col.app.ui
        self.ui.menuproject.popup = mock.Mock()
        self.col.view.indexAt = lambda pos: QtCore.QModelIndex()

    def tearDown(self):
        self.ui.menuproject.deleteLater()

    def request(self, *selected):
        self.col.get_selected = lambda: list(selected)
        self.col.on_menu_request(QtCore.QPoint(0, 0))
        self.ui.menuproject.popup.assert_called()

    def shown(self):
        ui = self.ui
        names = {
            'enable': ui.menuprojectenable, 'disable': ui.menuprojectdisable,
            'color': ui.menuprojectcolor.menuAction(), 'view_source': ui.menuprojectviewsource,
            'edit': ui.menuprojectedit, 'copy': ui.menuprojectcopy, 'delete': ui.menuprojectdelete,
            'save': ui.menuprojectsave, 'properties': ui.menuprojectproperties
        }
        return {name for name, action in names.items() if action.isVisible()}

def shapes_of(tools, key):
    return [g for t in tools.values() for g in t.get(key) or []]


class TestJoinAs(unittest.TestCase):
    """Project context menu -> Join -> As Gerber / As Excellon / As Geometry on a mixed selection."""

    def join(self, kind, *selected):
        from appHandlers.appEdit import appEditor
        from appParsers.ParseExcellon import Excellon
        from tests.helpers_objects import make_app_0b

        app = make_app_0b(geometry_merge_fuse_tools=False, excellon_merge_fuse_tools=False)
        app.collection.get_selected = lambda: list(selected)
        made = {}

        def new_object(obj_kind, name, initialize, *args, **kwargs):
            if obj_kind == 'excellon':
                target = Excellon(app)
                target.obj_options = {}
            else:
                target = SimpleNamespace(kind=obj_kind, solid_geometry=None, tools={}, obj_options={})
            initialize(target, app)
            made.update(kind=obj_kind, obj=target)

        app.app_obj.new_object = new_object
        appEditor(app).on_join_as(kind)
        self.assertEqual(made.get('kind'), kind)
        return app, made['obj']

    def test_as_excellon(self):
        from shapely.geometry import LineString, Point, box

        grb = obj('gerber', 'grb', tools={
            10: {'type': 'C', 'size': 1.0, 'geometry': [
                {'solid': Point(0, 0).buffer(0.5), 'follow': Point(0, 0)},
                {'solid': LineString([(0, 5), (4, 5), (4, 9)]).buffer(0.5),
                 'follow': LineString([(0, 5), (4, 5), (4, 9)])}]},
            11: {'type': 'O', 'size': 0.8, 'geometry': [
                {'solid': LineString([(10, 0), (12, 0)]).buffer(0.4), 'follow': Point(11, 0)}]},
            0: {'type': 'REG', 'size': 0.0, 'geometry': [{'solid': box(20, 0, 22, 1)}]},
        })
        geo = obj('geometry', 'geo', tools={1: {'tooldia': 0.5, 'data': {},
                  'solid_geometry': [Point(30, 0).buffer(1.5), LineString([(40, 0), (42, 0)])]}})
        app, exc = self.join('excellon', grb, geo)

        drills = sorted((round(t['tooldia'], 3), round(p.x, 3), round(p.y, 3))
                        for t in exc.tools.values() for p in t['drills'])
        slots = sorted((round(t['tooldia'], 3), round(a.x, 3), round(a.y, 3), round(b.x, 3), round(b.y, 3))
                       for t in exc.tools.values() for a, b in t['slots'])
        self.assertEqual(drills, [(1.0, 0.0, 0.0), (3.0, 30.0, 0.0)])
        self.assertEqual(slots, [(0.5, 40.0, 0.0, 42.0, 0.0), (0.8, 10.0, 0.0, 12.0, 0.0),
                                 (1.0, 0.0, 5.0, 4.0, 5.0), (1.0, 4.0, 5.0, 4.0, 9.0)])
        # the rectangle is no drill and no slot: the user is told
        self.assertTrue(any('[WARNING' in c[0][0] for c in app.inform.emit.call_args_list))

    def test_as_gerber(self):
        from shapely.geometry import LineString, Point, box

        exc = obj('excellon', 'exc', tools={1: {'tooldia': 1.0, 'drills': [Point(0, 0)],
                                                'slots': [(Point(0, 2), Point(4, 2))],
                                                'solid_geometry': [Point(0, 0).buffer(0.5)]}})
        geo = obj('geometry', 'geo',
                  tools={1: {'tooldia': 0.2, 'data': {},
                             'solid_geometry': [LineString([(0, 10), (5, 10)]), box(20, 0, 22, 1)]}})
        grb = obj('gerber', 'grb', solid_geometry=[box(30, 0, 31, 1)], follow_geometry=[],
                  tools={10: {'type': 'C', 'size': 0.3, 'geometry': [{'solid': box(30, 0, 31, 1)}]}})
        __, res = self.join('gerber', exc, geo, grb)

        follows = sorted((ap['type'], round(ap['size'], 3), el['follow'].geom_type)
                         for ap in res.tools.values() for el in ap['geometry'] if 'follow' in el)
        self.assertIn(('C', 1.0, 'Point'), follows)
        self.assertIn(('C', 1.0, 'LineString'), follows)
        self.assertIn(('C', 0.2, 'LineString'), follows)
        self.assertTrue(any(ap['type'] == 'REG' for ap in res.tools.values()))
        for x, y in ((0, 0), (2, 2), (2.5, 10), (21, 0.5), (30.5, 0.5)):
            self.assertTrue(res.solid_geometry.contains(Point(x, y)), (x, y))

    def test_join_unions_the_exclusion_zones_without_duplicates(self):
        from shapely.geometry import box

        shared = box(0, 0, 1, 1)
        grb = obj('gerber', 'grb', solid_geometry=[box(30, 0, 31, 1)], follow_geometry=[], tools={},
                  exclusion_zones={'ncc': [shared, box(5, 5, 6, 6)], 'paint': [box(20, 20, 21, 21)]})
        geo = obj('geometry', 'geo', exclusion_zones={'ncc': [box(0, 0, 1, 1), box(8, 8, 9, 9)],
                                                      'isolation': [box(0, 0, 1, 1)]},
                  tools={1: {'tooldia': 0.5, 'data': {}, 'solid_geometry': [box(10, 0, 11, 1)]}})
        for kind in ('gerber', 'geometry'):
            __, res = self.join(kind, grb, geo)
            bounds = {key: sorted(z.bounds for z in zones) for key, zones in res.exclusion_zones.items()}
            self.assertEqual(bounds, {'ncc': [(0, 0, 1, 1), (5, 5, 6, 6), (8, 8, 9, 9)],
                                      'paint': [(20, 20, 21, 21)],
                                      'isolation': [(0, 0, 1, 1)]})

    def test_as_geometry_keeps_all_tool_shapes(self):
        from shapely.geometry import LineString, Point, box
        from shapely import unary_union

        data = {'tools_mill_job_type': 'Rough', 'tools_mill_tool_shape': 'C1'}
        single = obj('geometry', 'single',
                     tools={1: {'tooldia': 0.5, 'data': dict(data),
                                'solid_geometry': [LineString([(0, 0), (5, 0)])]}})
        multi = obj('geometry', 'multi',
                    tools={1: {'tooldia': 1.0, 'data': dict(data), 'solid_geometry': [box(10, 0, 11, 1)]}})
        grb = obj('gerber', 'grb', solid_geometry=[box(20, 0, 21, 1)], tools={})
        __, res = self.join('geometry', single, multi, grb)

        self.assertEqual(len(res.tools), 3)
        joined = unary_union(shapes_of(res.tools, 'solid_geometry'))
        for x, y in ((2.5, 0), (10.5, 0.5), (20.5, 0.5)):
            self.assertTrue(joined.intersects(Point(x, y)), (x, y))


class TestViewSource(unittest.TestCase):

    def view_source(self, selected):
        from appMain import App

        col = make_collection()
        col.get_active = lambda: selected
        app = mock.MagicMock()
        app.collection = col
        with mock.patch('appMain.AppTextEditor'):
            result = App.on_view_source(app)
        return app, result

# ======================================================================
# merged from tests/test_projects_appio.py
# ======================================================================
"""appIO follows the multiple projects rules: New, Open, Save and Save As."""

import os
import tempfile
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from PyQt6 import QtCore, QtWidgets

from appHandlers.appHistory import HistoryManager, HistoryStep
from appHandlers.appIO import appIO
from defaults import AppOptions


class ProjectSignals_m6(QtCore.QObject):
    new_project = QtCore.pyqtSignal()
    restore = QtCore.pyqtSignal(object, str, bool, bool, bool, bool)
    objects = QtCore.pyqtSignal(object, str, bool, bool)


class Defaults(dict):
    # on_file_save_project_as() reads app.defaults.factory_defaults
    factory_defaults = {}


class AppIOTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.window = QtWidgets.QWidget()
        self.addCleanup(self.window.close)
        self.window.set_ui_title = Mock()
        self.signals = ProjectSignals_m6()
        self.tasks = []
        self.projects = Mock()
        defaults = Defaults()
        self.app = SimpleNamespace(
            log=Mock(), inform=Mock(), splash=Mock(), defaults=defaults, app_units='MM', headless=False,
            options=AppOptions(version='test', baseline={}, defaults=defaults), preferencesUiManager=Mock(),
            ui=self.window, new_project_signal=self.signals.new_project,
            restore_project=self.signals.restore, restore_project_objects_sig=self.signals.objects,
            worker_task=SimpleNamespace(emit=self.tasks.append),
            proc_container=SimpleNamespace(new=lambda text: nullcontext()),
            project_filename=None, resource_location='assets/resources',
            app_obj=SimpleNamespace(load_batches=set()), projects=self.projects,
            file_opened=Mock(), file_saved=Mock(), should_we_save=True,
            get_last_save_folder=Mock(return_value=self.directory.name))
        self.io = appIO(self.app)

    def path(self, name):
        return os.path.join(self.directory.name, name)


class TestNewAndOpen(AppIOTestBase):
    def test_reset_clears_only_active_history_in_both_branches(self):
        for keep_scripts in (False, True):
            app = MagicMock()
            app.headless = False
            app.call_source = 'app'
            app.projects.active.settings_changed = True
            app.collection.get_list.return_value = []
            app.history = HistoryManager(app, app.collection)
            app.history.push(HistoryStep())
            inactive, _unused = __import__('test_app_history').manager()
            inactive.push(HistoryStep())
            io = appIO(app)
            io.on_file_new_project(cli=True, use_thread=True, keep_scripts=keep_scripts)
            self.assertFalse(app.history.can_undo())
            self.assertFalse(app.projects.active.settings_changed)
            self.assertTrue(inactive.can_undo())
            app.history_changed.emit.assert_called_with('', '')


class TestSave(AppIOTestBase):
    def run_queued_save(self, ok):
        """Run the queued save task with a save_project() that returns ok."""
        from unittest.mock import patch
        task = self.tasks[-1]
        with patch.object(appIO, 'save_project', return_value=ok):
            task['fcn'](*task['params'])

    def test_save_after_rename_writes_the_new_file(self):
        self.app.project_filename = self.path('Board_A.FlatPrj')
        self.projects.save_target.return_value = self.path('Board_B.FlatPrj')

        self.io.on_file_save_project()

        self.assertEqual(self.tasks[-1]['params'][0], self.path('Board_B.FlatPrj'))
        # the file name does not change before the save ends; the save blocks the exit
        self.assertEqual(self.app.project_filename, self.path('Board_A.FlatPrj'))
        self.assertTrue(self.app.save_in_progress)
        self.projects.adopt_filename.assert_not_called()
        self.app.file_saved.emit.assert_not_called()

        self.run_queued_save(True)

        self.assertEqual(self.app.project_filename, self.path('Board_B.FlatPrj'))
        self.projects.adopt_filename.assert_called_once_with(self.path('Board_B.FlatPrj'))
        self.assertFalse(self.app.should_we_save)
        self.app.file_saved.emit.assert_called_once_with('project', self.path('Board_B.FlatPrj'))

    def test_good_save_updates_the_recent_projects_whatever_the_open_behavior(self):
        from appMain import App

        self.app.recent = []
        self.app.flush_recent_items = Mock()
        self.app.register_recent = lambda kind, filename: App.register_recent(self.app, kind, filename)

        self.app.add_to_os_recent = Mock()

        def opened(kind, filename):     # the 3 listeners of App.file_opened
            self.app.register_recent(kind, filename)
            self.app.add_to_os_recent(kind, filename)
            App.register_folder(self.app, filename)

        self.app.file_opened.emit.side_effect = opened
        self.app.file_saved.emit.side_effect = lambda kind, filename: App.register_save_folder(self.app, filename)
        filename = self.path('Board.FlatPrj')
        open_folder = self.path('opened')
        self.app.project_filename = filename
        self.projects.save_target.return_value = filename

        for open_style in (False, True):
            with self.subTest(open_style=open_style):
                self.app.options.update({'global_recent_limit': 10, 'global_open_style': open_style,
                                         'global_last_folder': open_folder})
                self.app.recent_projects = [{'kind': 'project', 'filename': self.path('Old.FlatPrj')}]
                self.app.flush_recent_items.reset_mock()
                self.app.add_to_os_recent.reset_mock()

                self.io.on_file_save_project()
                self.run_queued_save(True)

                self.assertEqual(self.app.recent_projects[0]['filename'], filename)
                self.app.flush_recent_items.assert_called_once_with()
                self.app.add_to_os_recent.assert_called_once_with('project', filename)
                self.assertEqual(App.get_last_folder(self.app), open_folder if open_style else self.directory.name)
                self.assertEqual(self.app.options['global_last_save_folder'], self.directory.name)

    def test_failed_save_keeps_the_old_state(self):
        self.app.project_filename = self.path('Board_A.FlatPrj')
        self.projects.save_target.return_value = self.path('Board_B.FlatPrj')

        self.io.on_file_save_project()
        self.run_queued_save(False)

        self.assertEqual(self.app.project_filename, self.path('Board_A.FlatPrj'))
        self.projects.adopt_filename.assert_not_called()
        self.assertTrue(self.app.should_we_save)
        self.app.file_saved.emit.assert_not_called()
        self.app.file_opened.emit.assert_not_called()

    def test_save_copy_keeps_original_unsaved_changes(self):
        self.app.project_filename = self.path('Original.FlatPrj')
        self.io._queue_project_save(self.path('Copy.FlatPrj'), make_copy=True)
        self.run_queued_save(True)
        self.assertTrue(self.app.should_we_save)
        self.assertEqual(self.app.project_filename, self.path('Original.FlatPrj'))
        self.projects.adopt_filename.assert_not_called()

    def test_change_during_the_save_keeps_the_project_dirty(self):
        self.app.project_filename = self.path('Board_A.FlatPrj')
        self.projects.save_target.return_value = self.path('Board_A.FlatPrj')
        self.io.on_file_save_project()
        # the user deletes an object while the worker writes the earlier state
        self.app.should_we_save = True

        self.run_queued_save(True)

        self.assertTrue(self.app.should_we_save)
        self.app.file_saved.emit.assert_called_once_with('project', self.path('Board_A.FlatPrj'))

    def test_second_save_is_refused_while_the_first_is_running(self):
        self.app.project_filename = self.path('Board_A.FlatPrj')
        self.projects.save_target.return_value = self.path('Board_A.FlatPrj')
        self.io.on_file_save_project()
        self.io.on_file_save_project()
        self.assertEqual(len(self.tasks), 1)
        self.assertTrue(self.app.project_save_pending)

        self.run_queued_save(True)

        self.assertFalse(self.app.project_save_pending)
        self.io.on_file_save_project()
        self.assertEqual(len(self.tasks), 2)

    def test_save_after_rename_asks_before_overwrite(self):
        self.app.project_filename = self.path('Board_A.FlatPrj')
        with open(self.path('Board_B.FlatPrj'), 'w') as stream:
            stream.write('x')
        self.projects.save_target.return_value = self.path('Board_B.FlatPrj')
        self.projects.ask_yes_no.return_value = False

        self.io.on_file_save_project()

        self.assertEqual(self.tasks, [])
        self.assertEqual(self.app.project_filename, self.path('Board_A.FlatPrj'))

# ======================================================================
# merged from tests/test_restart_project_save.py
# ======================================================================
"""A restart (language, font size, preferences that need a restart) saves the projects first and waits for the save.

os.execl() ends the process at once, so a project save that still runs in a worker thread is lost. The tests drive
the real restart_program() with os.execl() replaced, the real save (appIO.save_project(), slowed down) and the real
ProjectManager, and check the state of the project file at the moment of the restart.
"""

import json
import os
import sys
import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PyQt6 import QtCore, QtWidgets

import appTranslation
import appHandlers.appIO as appio_module
from appGUI.GUIElements import FCFileSaveDialog
from appHandlers.appIO import appIO
from appHandlers.appLifecycle import AppLifecycle
from appHandlers.appProjects import ProjectManager
from defaults import AppOptions

YES = QtWidgets.QMessageBox.ButtonRole.YesRole
NO = QtWidgets.QMessageBox.ButtonRole.NoRole
CANCEL = QtWidgets.QMessageBox.ButtonRole.RejectRole


@pytest.fixture(scope='module')
def qt_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class FakeSettings:
    """QSettings without the registry or the settings file of the user."""
    values = {}

    def __init__(self, *args):
        pass

    def contains(self, key):
        return key in self.values

    def value(self, key, default=None, type=None):
        return self.values.get(key, default)

    def setValue(self, key, value):
        self.values[key] = value


class Defaults_m7(dict):
    factory_defaults = {}


class FakeCollection:
    def __init__(self, objects=()):
        self.view = QtWidgets.QWidget()
        self.objects = list(objects)

    def get_list(self):
        return list(self.objects)

    def get_active(self):
        return None

    def has_promises(self):
        return False

    def has_plot_promises(self):
        return False


class Board:
    """An object of a project; save_project() writes its dict."""

    def __init__(self, name):
        self.name = name

    def to_dict(self):
        return {'kind': 'geometry', 'obj_options': {'name': self.name}}


class Workers:
    """app.worker_task: runs each task in a thread, like the workers of the App."""

    def __init__(self):
        self.threads = []

    def emit(self, task):
        thread = threading.Thread(target=task['fcn'], args=task['params'], daemon=True)
        self.threads.append(thread)
        thread.start()

    def running(self):
        return any(thread.is_alive() for thread in self.threads)

    def join(self):
        for thread in self.threads:
            thread.join(10)


class Dialogs(QtCore.QObject):
    """Answers the modal message boxes with the button roles in self.answers, in order."""

    def __init__(self):
        super().__init__()
        self.answers = []
        self.asked = 0
        self.unexpected = []
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(10)
        self.timer.timeout.connect(self.poll)
        self.timer.start()

    def poll(self):
        box = QtWidgets.QApplication.activeModalWidget()
        if not isinstance(box, QtWidgets.QMessageBox) or not box.isVisible() or box.property('answered'):
            return
        box.setProperty('answered', True)
        self.asked += 1
        role = self.answers.pop(0) if self.answers else None
        button = next((b for b in box.buttons() if box.buttonRole(b) == role), None)
        if button is None:
            self.unexpected.append((role, [b.text() for b in box.buttons()]))
            box.done(0)
        else:
            button.click()


def project_names(filename):
    with open(filename, 'r') as stream:
        return [obj['obj_options']['name'] for obj in json.load(stream)['objs']]


@pytest.fixture
def restart(qt_app, tmp_path, monkeypatch):
    FakeSettings.values = {}
    monkeypatch.setattr(appTranslation, 'QSettings', FakeSettings)

    window = QtWidgets.QWidget()
    window.set_ui_title = Mock()
    window.general_pref_form = SimpleNamespace(general_app_group=SimpleNamespace(
        language_combo=SimpleNamespace(currentText=lambda: 'Deutsch')))
    from defaults import AppDefaults
    defaults = AppDefaults(beta=False)
    defaults.clear()
    defaults.update({'units': 'MM', 'global_systray_icon': True, 'global_save_compressed': False})
    workers = Workers()
    app = SimpleNamespace(
        log=Mock(), inform=Mock(), splash=Mock(), defaults=defaults, app_units='MM', version='test', headless=False,
        options=AppOptions(version='test', baseline=defaults, defaults=defaults), ui=window,
        new_project_signal=Mock(), worker_task=workers, workers=SimpleNamespace(pending_count=lambda: 0),
        proc_container=SimpleNamespace(new=lambda text: nullcontext(), get_procs_count=lambda: 0),
        call_source='app', app_obj=SimpleNamespace(load_batches=set()), plotcanvas=None,
        collection=FakeCollection([Board('Top')]), all_objects_list=[], project_filename=None,
        should_we_save=True, save_in_progress=False, project_save_pending=False, close_after_save=False,
        resource_location='assets/resources', file_opened=Mock(), file_saved=Mock(),
        get_last_save_folder=lambda: str(tmp_path), start_delayed_quit=Mock(), preferencesUiManager=Mock(),
        new_launch=Mock(), trayIcon=Mock())
    app.f_handlers = appIO(app)
    projects = ProjectManager(app, collection_factory=FakeCollection)
    # the steps that change the canvas and the plugins
    projects.before_switch = Mock()
    projects.deactivate = Mock()
    projects.activate = Mock()
    projects.reset_options = Mock()
    app.projects = projects

    # the Save As dialog
    chosen = {'path': str(tmp_path / 'Board.FlatPrj')}
    save_dialog = Mock(side_effect=lambda *args, **kwargs: (chosen['path'], ''))
    monkeypatch.setattr(FCFileSaveDialog, 'get_saved_filename', save_dialog)

    # a slow project write, as for a big project
    real_write = appio_module.save_project_file

    def slow_write(filename, *args, **kwargs):
        time.sleep(0.3)
        return real_write(filename, *args, **kwargs)

    monkeypatch.setattr(appio_module, 'save_project_file', slow_write)

    # the restart: the state of the save when os.execl() is called
    restarts = []

    def execl(*args):
        path = chosen['path']
        restarts.append(SimpleNamespace(
            args=args, saving=workers.running(), save_pending=app.project_save_pending,
            names=project_names(path) if os.path.exists(path) else None))

    monkeypatch.setattr(appTranslation, '_replace_process', execl)

    dialogs = Dialogs()
    yield SimpleNamespace(app=app, projects=projects, chosen=chosen, save_dialog=save_dialog, restarts=restarts,
                          dialogs=dialogs, workers=workers, tmp_path=tmp_path)
    dialogs.timer.stop()
    workers.join()
    QtWidgets.QApplication.processEvents()
    window.deleteLater()


def assert_no_restart(s):
    assert s.restarts == []
    # the app goes on: the listener of the second instances is not stopped, the settings file is not written
    s.app.new_launch.close.assert_not_called()
    s.app.preferencesUiManager.save_defaults.assert_not_called()
    assert s.app.inform.emit.call_args[0][0].startswith('[WARNING_NOTCL]')


@pytest.mark.parametrize('has_file', [False, True], ids=['save-as', 'save'])
def test_yes_restarts_only_after_the_project_file_is_written(restart, has_file):
    s = restart
    if has_file:
        # an older version of the project file; Save writes the same file without a dialog
        with open(s.chosen['path'], 'w') as stream:
            json.dump({'objs': [], 'options': {}, 'version': 'old'}, stream)
        s.app.project_filename = s.chosen['path']
        s.projects.adopt_filename(s.chosen['path'])
    s.dialogs.answers = [YES]

    appTranslation.restart_program(app=s.app)

    assert s.dialogs.asked == 1 and s.dialogs.unexpected == []
    assert len(s.restarts) == 1
    done = s.restarts[0]
    assert done.args[0] == sys.executable
    # the save had ended and the file holds the project when the process was replaced
    assert not done.saving and not done.save_pending
    assert done.names == ['Top']
    assert s.app.should_we_save is False
    assert s.app.project_filename == s.chosen['path']
    assert s.save_dialog.call_count == (0 if has_file else 1)


def test_failed_save_does_not_restart(restart, monkeypatch, subtests):
    s = restart
    chosen_path = s.chosen['path']

    with subtests.test('cancelled save dialog'):
        s.chosen['path'] = ''
        s.dialogs.answers = [YES]

        appTranslation.restart_program(app=s.app)

        assert s.dialogs.unexpected == []
        s.save_dialog.assert_called_once()
        assert_no_restart(s)
        assert s.app.should_we_save is True

    s.chosen['path'] = chosen_path
    s.save_dialog.reset_mock()

    def denied(*args, **kwargs):
        raise PermissionError('the file is open in another application')

    monkeypatch.setattr(appio_module, 'save_project_file', denied)
    s.dialogs.answers = [YES]

    appTranslation.restart_program(app=s.app)

    assert s.dialogs.unexpected == []
    s.workers.join()
    assert_no_restart(s)
    assert not os.path.exists(s.chosen['path'])
    assert s.app.should_we_save is True
    assert s.app.save_in_progress is False


def test_changed_inactive_project_is_saved_before_the_restart(restart):
    # the same rule as the exit of the app: each project with changes is asked about, not only the active one
    s = restart
    s.app.should_we_save = False
    start = s.projects.active
    other = s.projects.add_context('Board_B')
    other.collection.objects = [Board('Bottom')]
    other.should_we_save = True
    s.chosen['path'] = str(s.tmp_path / 'Board_B.FlatPrj')
    s.dialogs.answers = [YES]

    appTranslation.restart_program(app=s.app)

    assert s.dialogs.asked == 1 and s.dialogs.unexpected == []
    assert len(s.restarts) == 1
    assert s.restarts[0].names == ['Bottom']
    assert other.should_we_save is False
    # the canvas still shows the first project: it is the active one again
    assert s.projects.active is start
    assert s.app.collection is start.collection


def test_running_save_is_not_killed_by_a_restart(restart, monkeypatch, subtests):
    """Every caller of restart_program(): a save that runs (File -> Save, Save As) is never cut by a restart."""
    s = restart
    for entry, state in [('restart_program', 'worker'), ('restart_program', 'result'),
                         ('language', 'worker'), ('preferences', 'result')]:
        with subtests.test(entry=entry, state=state):
            s.restarts.clear()
            s.app.trayIcon.reset_mock()
            s.dialogs.asked = 0
            s.dialogs.unexpected.clear()
            s.app.new_launch.reset_mock()
            s.app.preferencesUiManager.reset_mock()
            s.save_dialog.reset_mock()
            # _queue_project_save() cleared the dirty flag, the worker writes the file
            s.app.should_we_save = False
            s.app.project_save_pending = True
            # the worker ended but the GUI does not have the result yet
            s.app.save_in_progress = state == 'worker'
            s.dialogs.answers = [YES]

            if entry == 'restart_program':
                appTranslation.restart_program(app=s.app)
            elif entry == 'language':
                FakeSettings.values['language'] = 'English'
                appTranslation.on_language_apply_click(app=s.app, restart=True)
                assert s.dialogs.asked == 1
                assert FakeSettings.values['language'] == 'Deutsch'
            elif entry == 'font_size':
                import appGUI.preferences.general.GeneralGUIPrefGroupUI as gui_prefs
                monkeypatch.setattr(gui_prefs, 'QSettings', FakeSettings)
                gui_prefs.GeneralGUIPrefGroupUI.handle_font_size(s.app, 12)
                assert FakeSettings.values['font_size'] == '12'
            else:
                # Preferences -> Save with a new appearance, style or title bar, and the icon color
                AppLifecycle(s.app).on_app_restart()
                s.app.trayIcon.hide.assert_called_once_with()

            assert s.dialogs.unexpected == []
            assert_no_restart(s)
            # the tray icon is shown again when the app does not restart
            s.app.trayIcon.show.assert_called_once_with()
            s.save_dialog.assert_not_called()


def test_project_unit_conversion_entrypoints(unit_conversion_project, monkeypatch, subtests, tmp_path):
    from tkinter import TclError
    from PyQt6 import QtCore
    from shapely.geometry import box
    from appGUI.MainGUI import MainGUI
    from appGUI.preferences.OptionsGroupUI import OptionsGroupUI
    from appHandlers.appSignalConnector import AppSignalConnector
    from appObjects.GeometryObject import GeometryObject
    from tests.test_cncjob_export_gcode import gcode_job
    from tests.test_isolation import _two_bodies, run_isolate
    from tests.test_tcl_small_commands import make_app as make_tcl_app
    from tclCommands import register_all_commands

    app, _, _ = unit_conversion_project
    objects = app.collection.objects
    app.options['cncjob_coords_decimals'] = 4
    source = make_gerber(app, name='voronoi_source')
    source.solid_geometry = _two_bodies()
    created, _, _ = run_isolate(app, source, strategy='voronoi', voronoi_spacing=0.1,
                                boundary=box(-2, -2, 12, 12))
    isolation, = created.values()
    objects.insert(-1, isolation)
    original = [obj.bounds() for obj in objects]
    defaults = dict(app.defaults.defaults)
    app.headless = False
    app.ui.plugin_scroll_area = Mock(widget=Mock(return_value=None))
    app.tool_shapes = app.hover_shapes = None
    app.plot_manager = Mock()
    monkeypatch.setattr(app.projects.contexts[-1], 'collection', FakeCollection(), raising=False)
    app.shell = make_tcl_app().shell
    commands = {}
    register_all_commands(app, commands)
    tcl = app.shell.tcl
    for name, command in commands.items():
        tcl.createcommand(name, command['fcn'])

    def assert_project(units, factor):
        assert app.options['units'] == app.app_units == units
        assert app.ui.units_label.text() == '[%s]' % units.lower()
        for obj, bounds in zip(objects, original):
            assert obj.units.upper() == units
            assert obj.bounds() == pytest.approx([coord * factor for coord in bounds], rel=1e-12)
        assert app.defaults.defaults == defaults

    def generate(obj, decimals=None):
        job = gcode_job('default')
        job.units = app.options['units']
        job.coords_decimals = app.options['cncjob_coords_decimals'] if decimals is None else decimals
        uid, = obj.tools
        result = job.geometry_tool_gcode_gen(uid, obj.tools, (0, 0), (0, 0), 0.005, is_first=True, is_last=True)
        return result, job.app.inform.emit.call_args_list

    with subtests.test(entry='Tcl'):
        result, messages = generate(isolation)
        assert result != 'fail', messages
        question = Mock(return_value=QtWidgets.QMessageBox.StandardButton.No)
        monkeypatch.setattr(QtWidgets.QMessageBox, 'question', question)
        original_data = dict(isolation.tools[1]['data'])
        attempted_grids = []

        def reject_after_isolation(units, exact):
            attempted_grids.append(isolation.tools[1]['data']['tools_iso_voronoi_coord_decimals'])
            return 'fail'

        with monkeypatch.context() as m:
            m.setattr(objects[-1], 'convert_units', reject_after_isolation)
            with pytest.raises(TclError):
                tcl.eval('convert_units -units IN')
        assert attempted_grids == [6]
        assert_project('MM', 1)
        assert isolation.tools[1]['data'] == original_data

        assert tcl.eval('convert_units -units IN') == 'ok'
        assert_project('IN', 1 / 25.4)
        assert generate(isolation, 5)[0] == 'fail'
        result, messages = generate(isolation, 6)
        assert result != 'fail', messages
        with pytest.raises(TclError):
            tcl.eval('convert_units -units CM')
        for invalid in ('convert_units', 'convert_units -units', 'convert_units -unit IN',
                        'convert_units -units MM extra'):
            with pytest.raises(TclError):
                tcl.eval(invalid)
        assert_project('IN', 1 / 25.4)
        path = str(tmp_path / 'voronoi-inch.FlatPrj')
        state = {'objs': [isolation.to_dict()], 'options': {'units': 'IN'}, 'version': 9.0}
        save_project_file(path, state, default=project_json_default(geometry_wkt_cache(state)))
        assert tcl.eval('convert_units -units MM') == 'ok'
        assert_project('MM', 1)
        assert app.options['cncjob_coords_decimals'] == 4
        result, messages = generate(isolation)
        assert result != 'fail', messages

        assert tcl.eval('convert_units -units IN') == 'ok'
        loaded = load_project_file(path, object_hook=dict2obj)
        restored_isolation = GeometryObject('restored', app)
        restored_isolation.from_dict(loaded['objs'][0])
        objects[-2] = restored_isolation
        result, messages = generate(restored_isolation, 6)
        assert result != 'fail', messages

        # Also start with a four-decimal grid certified natively in inches.
        source.units = 'IN'
        inch_created, _, _ = run_isolate(app, source, strategy='voronoi', voronoi_spacing=0.1,
                                        boundary=box(-2, -2, 12, 12))
        inch_isolation, = inch_created.values()
        result, messages = generate(inch_isolation)
        assert result != 'fail', messages
        # Older tool data may lack the unit stamp; conversion still knows the source object's units.
        inch_isolation.tools[1]['data'].pop('tools_iso_voronoi_units')
        objects.append(inch_isolation)
        assert tcl.eval('convert_units -units MM') == 'ok'
        assert_project('MM', 1)
        assert app.options['cncjob_coords_decimals'] == 4
        result, messages = generate(restored_isolation)
        assert result != 'fail', messages
        assert generate(inch_isolation, 2)[0] == 'fail'
        result, messages = generate(inch_isolation, 3)
        assert result != 'fail', messages
        assert tcl.eval('convert_units -units IN') == 'ok'
        result, messages = generate(inch_isolation)
        assert result != 'fail', messages
        objects.pop()
        assert tcl.eval('convert_units -units MM') == 'ok'
        assert_project('MM', 1)
        question.assert_not_called()
        app.plot_manager.plot_all.assert_not_called()
        app.plot_all.assert_not_called()

    with subtests.test(entry='Edit menu'):
        gui_host = MagicMock(resource_location='assets/resources', options=app.options, decimals=4)
        monkeypatch.setattr(OptionsGroupUI, 'app', gui_host)
        ui = MainGUI(gui_host)
        monkeypatch.setattr(app, 'ui', ui)
        try:
            for name in ('history_changed', 'edit_class', 'on_delete', 'on_copy_command',
                         'on_set_origin', 'on_jump_to', 'on_selectall', 'on_preferences'):
                if not hasattr(app, name):
                    monkeypatch.setattr(app, name, Mock(), raising=False)
            AppSignalConnector(app).connect_editmenu_signals()
            ui.units_label.setText('[mm]')
            actions = [action for action in ui.menuedit.actions() if action.text() == 'Convert Project Units…']
            app.should_we_save = False
            app.history.undo_stack[:] = [{'label': 'Move'}]
            question = Mock(return_value=QtWidgets.QMessageBox.StandardButton.No)
            monkeypatch.setattr(QtWidgets.QMessageBox, 'question', question)
            for action in actions:
                action.trigger()
            assert_project('MM', 1)
            assert not app.should_we_save and app.history.undo_stack == [{'label': 'Move'}]
            assert question.call_count == 1
            # the status bar menu: Inch asks, the answer No leaves Metric checked
            gui_host.app_units = 'MM'
            ui.units_inch_action.trigger()
            assert question.call_count == 2
            assert ui.units_metric_action.isChecked() and not ui.units_inch_action.isChecked()
            assert_project('MM', 1)
            question.return_value = QtWidgets.QMessageBox.StandardButton.Yes
            for action in actions:
                action.trigger()
            assert_project('IN', 1 / 25.4)
            assert app.should_we_save and not app.history.undo_stack
        finally:
            ui.deleteLater()
            QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete.value)


from tests.test_preferences import _pref_env, pref_app
from copy import deepcopy


def test_import_preferences_normalizes_to_defaults_without_changing_the_project(tmp_path, pref_app, monkeypatch):
    import pytest
    from appObjects.GeometryObject import GeometryObject
    from defaults import AppOptions
    from shapely.geometry import LineString

    from tests.test_preferences import _fake_settings
    _fake_settings(monkeypatch)
    app = pref_app
    app.projects = None
    app.app_units = 'IN'
    app.options = AppOptions(version=1.0, defaults=app.defaults)
    app.options.reset_from_defaults('IN')
    app.options['gerber_bboxmargin'] = 0.01                  # project option, inches
    app.options['global_gridx'] = 0.05                       # application option, inches
    manager = app.preferencesUiManager
    manager.defaults_write_form()
    project = deepcopy(dict(app.options.options))
    old_defaults = deepcopy(dict(app.defaults))
    app.data_path = str(tmp_path)
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        geo = GeometryObject('geo', app)
    geo.units = 'IN'
    geo.tools = {1: {'tooldia': 0.1, 'data': {},
                     'solid_geometry': [LineString([(0, 0), (1, 0)])]}}
    bounds = geo.bounds()
    app.collection = FakeCollection([geo])

    # A current export is canonical MM: the project label and the inch object do not change.
    config = tmp_path / 'preferences.FlatConfig'
    config.write_text(json.dumps({'units': 'MM', 'gerber_bboxmargin': 0.254, 'global_gridx': 0.508,
                                  'tools_film_scale_type': 0, 'tools_film_scale_x_entry': 25.4}))
    handler = appIO(app)
    with patch('PyQt6.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(config), '')):
        handler.on_import_preferences()

    assert app.options['units'] == app.app_units == 'IN'
    assert geo.units == 'IN' and geo.bounds() == bounds
    assert dict(app.options.options) == project
    assert dict(app.defaults) == old_defaults
    assert manager.defaults_form_fields['tools_film_scale_x_entry'].get_value() == 1.0

    # Importing the same file again does not scale a value that is already in the project units.
    with patch('PyQt6.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(config), '')):
        handler.on_import_preferences()
    assert app.options['units'] == app.app_units == 'IN'
    assert dict(app.options.options) == project

    # A partial file without units is read as the canonical MM, not as the project label.
    partial = tmp_path / 'partial.FlatConfig'
    partial.write_text(json.dumps({'gerber_bboxmargin': 0.123456789}))
    with patch('PyQt6.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(partial), '')):
        handler.on_import_preferences()
    assert app.options['units'] == app.app_units == 'IN'
    assert manager.on_save_button(save_to_file=False) == 'ok'
    assert dict(app.options.options) == project
    assert geo.units == 'IN' and geo.bounds() == bounds
    assert app.defaults['gerber_bboxmargin'] == 0.123456789
    assert app.defaults['tools_film_scale_x_entry'] == 25.4
    assert app.defaults['global_gridx'] == 0.508


def test_import_preferences_reads_a_legacy_inch_file_as_inches(tmp_path, pref_app, monkeypatch):
    import pytest
    from defaults import AppOptions

    from tests.test_preferences import _fake_settings
    _fake_settings(monkeypatch)
    app = pref_app
    app.projects = None
    app.app_units = 'IN'
    app.options = AppOptions(version=1.0, defaults=app.defaults)
    app.options.reset_from_defaults('IN')
    app.options['gerber_bboxmargin'] = 1.0
    manager = app.preferencesUiManager
    manager.defaults_write_form()
    project = deepcopy(dict(app.options.options))
    app.data_path = str(tmp_path)
    config = tmp_path / 'legacy.FlatConfig'
    config.write_text(json.dumps({'units': 'IN', 'gerber_bboxmargin': 0.01, 'global_gridx': 0.02}))
    handler = appIO(app)
    with patch('PyQt6.QtWidgets.QFileDialog.getOpenFileName', return_value=(str(config), '')):
        handler.on_import_preferences()

    assert app.options['units'] == app.app_units == 'IN'
    assert dict(app.options.options) == project
    assert manager.on_save_button(save_to_file=False) == 'ok'
    assert dict(app.options.options) == project
    assert app.defaults['gerber_bboxmargin'] == pytest.approx(0.254)
    assert app.defaults['global_gridx'] == pytest.approx(0.508)
    assert app.defaults['global_default_units'] == 'IN'


def test_hpgl2_import_converts_the_native_mm_records_once(tmp_path):
    for case in (('IN', 0.1, 1.0, 0.1), ('MM', 2.54, 25.4, 2.54)):
        try:
            _check_hpgl2_import(tmp_path, *case)
        except AssertionError as err:
            raise AssertionError('project units %s: %s' % (case[0], err)) from err


def _check_hpgl2_import(tmp_path, project_units, tooldia_option, expected_span, expected_tool):
    from PyQt6 import QtCore
    from appObjects.AppObject import AppObject
    from defaults import AppOptions

    app = make_app()
    app.app_units = project_units
    app.options = AppOptions(version=1.0, defaults=app.defaults)
    app.options.reset_from_defaults(project_units)
    app.options['tools_mill_tooldia'] = tooldia_option
    app.on_plots_updated = Mock()
    app.inform_shell = Mock()
    app.main_thread = QtCore.QThread.currentThread()
    app.app_obj = AppObject(app)
    app.app_obj.object_created.disconnect()
    created = []
    real_new_object = app.app_obj.new_object

    def capture(*args, **kwargs):
        result = real_new_object(*args, **kwargs)
        created.append(result)
        return result

    app.app_obj.new_object = capture
    # 1016 plotter units are 25.4 mm, 1 inch.
    path = tmp_path / 'plot.plt'
    path.write_text('IN;SP1;PU;PA0,0;PD;PA1016,0;PU;')

    handler = appIO(app)
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        handler.open_hpgl2(str(path))

    obj, = created
    assert obj.units == project_units
    xmin, _ymin, xmax, _ymax = obj.bounds()
    assert xmax - xmin == pytest.approx(expected_span, rel=1e-12)
    uid, = obj.tools
    assert obj.tools[uid]['tooldia'] == pytest.approx(expected_tool, rel=1e-12)
    # The project-initialized options are not converted a second time.
    assert obj.obj_options['tools_mill_cutz'] == app.options['tools_mill_cutz']
