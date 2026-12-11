


# ======================================================================
# merged from tests/test_plot_visibility_toggle.py
# ======================================================================
"""
Tests for the fast plot toggle: show or hide the shapes of the last full plot without a new plot.

- ShapeGroup.visible and ShapeGroup.update_visibility() must update the canvas (the collection skips the
  update if it is not marked dirty).
- FlatCAMObj.show_plotted_shapes() must work only while the shapes of the last full plot are on the canvas.
"""

import sys
import os
import unittest
import pytest
from types import SimpleNamespace
from unittest.mock import Mock

from shapely.geometry import Polygon
from appCommon.Logging import configure_logging, flush_logging

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_fake_canvas = None


def setUpModule():
    # the collection update sets a GL state; gloo needs a current canvas for this, a fake one is enough
    global _fake_canvas
    from vispy.gloo.context import FakeCanvas
    _fake_canvas = FakeCanvas()


@pytest.mark.parametrize('solid, cache', [
    pytest.param(solid, cache, id='%s-%s' % (cache, solid)) for solid in (False, True)
    for cache in ('valid', 'uncached', 'deleted', 'mismatch', 'pending') if (solid, cache) != (True, 'deleted')])
def test_excellon_panel_cached_plot_matches_fresh(solid, cache):
    from copy import deepcopy
    from shapely.affinity import translate
    from tests.test_object_copy import plotted, assert_close_plot
    import appGUI.VisPyVisuals as visuals
    from unittest.mock import patch

    from vispy.gloo.context import FakeCanvas
    canvas = FakeCanvas()
    app = make_app()
    source = make_excellon(app)
    polygon = Polygon([(0, 0), (4, 0), (4, 4), (0, 4)],
                      holes=[[(1, 1), (1, 2), (2, 2), (2, 1)]])
    # 2 tools: the panel holds the copies tool after tool, not copy after copy
    drill = Polygon([(5, 0), (6, 0), (6, 1), (5, 1)])
    source.tools = {1: {'solid_geometry': [polygon], 'multicolor': (0.1, 0.2, 0.3, 1.0)},
                    2: {'solid_geometry': [drill], 'multicolor': (0.1, 0.2, 0.3, 1.0)}}
    source.solid_geometry = [polygon, drill]
    source.obj_options.update(solid=solid, multicolored=False, plot=True)
    source.shapes = ShapeGroup(_new_collection())
    source.plot()
    before = plotted(source)
    if cache == 'uncached':
        source.shapes.clear(update=True)
    elif cache == 'deleted':
        source.deleted = True
    elif cache == 'pending':
        source.shapes.snapshot = lambda: None
    panel = make_excellon(app)
    panel.tools = deepcopy(source.tools)
    panel.tools[1]['solid_geometry'] = [translate(polygon, xoff=x) for x in (0, 10)]
    panel.tools[1]['multicolor'] = (0.8, 0.4, 0.2, 1.0)
    panel.tools[2]['solid_geometry'] = [translate(drill, xoff=x) for x in (0, 10)]
    panel.tools[2]['multicolor'] = (0.8, 0.4, 0.2, 1.0)
    panel.solid_geometry = panel.tools[1]['solid_geometry'] + panel.tools[2]['solid_geometry']
    if cache == 'mismatch':
        panel.tools[1]['solid_geometry'][1] = translate(polygon.buffer(0.1), xoff=10)
    panel.obj_options.update(solid=solid, multicolored=False, plot=False)
    panel.shapes = ShapeGroup(_new_collection())
    panel.reuse_plot_of(source, offsets=[(0, 0), (10, 0)])
    with patch.object(visuals, '_update_shape_buffers', wraps=visuals._update_shape_buffers) as prepared:
        panel.plot()
    cached = plotted(panel)
    assert (prepared.call_count == 0) == (cache == 'valid')
    assert len(panel.shape_indexes_dict[1]) == (2 if solid else 4)
    assert all(not entry['visible'] for entry in cached)
    panel.shapes = ShapeGroup(_new_collection())
    panel.plot()
    assert_close_plot(cached, plotted(panel))
    if cache != 'uncached':
        assert_close_plot(before, plotted(source))
    assert panel.show_plotted_shapes(True)
    panel.shapes.update_visibility(False, indexes=panel.shape_indexes_dict[1] + panel.shape_indexes_dict[2])
    assert all(not entry['visible'] for entry in plotted(panel))


@pytest.mark.parametrize('kind,overflow', [('geometry', False), ('excellon', False),
                                         ('gerber', False), ('geometry', True)])
@pytest.mark.filterwarnings('error::RuntimeWarning')
def test_panel_cancellation_keeps_fresh_rendering_precision(kind, overflow):
    from shapely import LineString
    from shapely.affinity import translate
    from vispy.gloo.context import FakeCanvas
    from tests.test_object_copy import geometry_source, gerber_source, plotted, assert_close_plot
    canvas = FakeCanvas()
    app = make_app()
    polygon = translate(Polygon([(0, 0), (.02, 0), (.02, .01), (0, .01)]),
                        xoff=-1000.00003, yoff=-1000.00003)
    offset = (1000, 1000)
    if overflow:
        polygon = LineString([(-1e39, 0), (-1e39, 1)])
        offset = (1e39, 0)
    factory = {'geometry': geometry_source, 'excellon': make_excellon, 'gerber': gerber_source}[kind]
    source, panel = factory(app), factory(app)
    for obj, geometry in ((source, polygon), (panel, translate(polygon, *offset))):
        if kind != 'geometry':
            obj.solid_geometry = [geometry]
        obj.tools = {1: {'solid_geometry': [geometry], 'data': {}}}
        obj.obj_options.update(solid=True, multicolored=False, plot=True)
        obj.shapes = ShapeGroup(_new_collection())
    original = polygon.wkb
    with np.errstate(over='ignore', invalid='ignore'):
        source.plot()
    panel.reuse_plot_of(source, offsets=[offset])
    panel.plot()
    got = plotted(panel)
    panel.shapes = ShapeGroup(_new_collection())
    panel.plot()
    assert_close_plot(got, plotted(panel), atol=1e-6)
    assert float(got[0]['line_pts'][:, 0].min()) == pytest.approx(0 if overflow else -.00003, abs=1e-9)
    assert polygon.wkb == original


@pytest.mark.parametrize('change', ['none', 'diameter', 'resolution', 'style', 'tolerance'])
def test_rebuilt_excellon_panel_uses_destination_rendering(change):
    from shapely import Point
    from vispy.gloo.context import FakeCanvas
    from unittest.mock import patch
    import appGUI.VisPyVisuals as visuals
    from appParsers import panelize_core
    from tests.test_object_copy import plotted, assert_close_plot
    canvas = FakeCanvas()
    app = make_app()
    source, panel = make_excellon(app), make_excellon(app)
    source.tools = {1: {'tooldia': .8, 'drills': [Point(1, 2)],
                        'slots': [(Point(3, 2), Point(4, 3))]}}
    source.circle_steps = lambda radius: 16
    source.create_geometry()
    for obj in (source, panel):
        obj.obj_options.update(solid=True, multicolored=False, plot=True)
        obj.shapes = ShapeGroup(_new_collection())
    if change == 'style':
        source.fill_color = None
    source.plot()
    before = plotted(source)
    offsets = [(10, 0)]
    panel.tools = panelize_core.panelize_excellon(source.tools, offsets)
    panel.circle_steps = lambda radius: 32 if change == 'resolution' else 16
    if change == 'diameter':
        panel.tools[1]['tooldia'] = 1.2
    if change == 'tolerance':
        panel.drawing_tolerance = source.drawing_tolerance / 2
    panelize_core.create_panel_excellon_geometry(panel, source.tools, offsets)
    geometry = [shape.wkb for shape in panel.solid_geometry]
    panel.reuse_plot_of(source, offsets=offsets)
    with patch.object(visuals, '_update_shape_buffers', wraps=visuals._update_shape_buffers) as prepared:
        panel.plot()
    got = plotted(panel)
    assert (prepared.call_count == 0) == (change == 'none')
    panel.shapes = ShapeGroup(_new_collection())
    panel.plot()
    assert_close_plot(got, plotted(panel))
    assert_close_plot(before, plotted(source))
    assert [shape.wkb for shape in panel.solid_geometry] == geometry


@pytest.mark.parametrize('hidden', [False, True])
@pytest.mark.parametrize('no_mp', [False, True])
def test_excellon_outline_tools_match_individual_ring_rendering(hidden, no_mp):
    from vispy.gloo.context import FakeCanvas
    from tests.test_object_copy import plotted, assert_close_plot
    canvas = FakeCanvas()
    app = make_app()
    app.options['global_graphic_engine_3d_no_mp'] = no_mp
    obj = make_excellon(app)
    polygon = Polygon([(0, 0), (4, 0), (4, 4), (0, 4)],
                      holes=[[(1, 1), (1, 2), (2, 2), (2, 1)]])
    obj.tools = {1: {'solid_geometry': [polygon]},
                 2: {'solid_geometry': []},
                 3: {'solid_geometry': [polygon], 'multicolor': (0.1, 0.2, 0.3, 1.0)}}
    obj.obj_options.update(solid=False, multicolored=False, plot=not hidden)
    obj.shapes = ShapeGroup(_new_collection())
    obj.plot()
    expected = ShapeGroup(_new_collection())
    for color in (None, (0.1, 0.2, 0.3, 1.0)):
        expected.add(shape=polygon.exterior, color=color or 'red', visible=not hidden,
                     tolerance=obj.drawing_tolerance)
        expected.add(shape=polygon.interiors[0], color=color or 'orange', visible=not hidden,
                     tolerance=obj.drawing_tolerance)
    expected.redraw()
    assert_close_plot(plotted(obj), plotted(SimpleNamespace(shapes=expected)))
    keys = list(obj.shapes._indexes)
    assert obj.shape_indexes_dict == {1: keys[:2], 3: keys[2:]}
    obj.shapes.update_visibility(False, indexes=obj.shape_indexes_dict[1])
    obj.shapes.update_visibility(True, indexes=obj.shape_indexes_dict[3])
    assert [entry['visible'] for entry in plotted(obj)] == [False, False, True, True]
    obj.tools = {2: {'solid_geometry': []}}
    obj.plot()
    assert not obj.shapes._indexes
    assert obj.shape_indexes_dict == {}


@pytest.mark.parametrize('mode', ['single', 'multi', 'fused', 'shared_border',
                                 'uncached', 'deleted', 'stale', 'partial', 'selected', 'own'])
def test_geometry_panel_reuse_or_fallback_matches_fresh(mode):
    from shapely import LineString
    from vispy.gloo.context import FakeCanvas
    from tests.test_object_copy import geometry_source, plotted, assert_close_plot
    from appParsers import panelize_core
    import appGUI.VisPyVisuals as visuals
    from unittest.mock import patch
    canvas = FakeCanvas()
    app = make_app()
    source = geometry_source(app)
    if mode in ('single', 'shared_border'):
        source.tools = {1: source.tools[1]}
    paths = [LineString([(0, 0), (1, 0)]), LineString([(1, 0), (2, 0)])]
    for tool in source.tools.values():
        tool['solid_geometry'] = paths
    source.shapes = ShapeGroup(_new_collection())
    if mode != 'uncached':
        source.plot(plot_tool=1 if mode == 'partial' else None)
    if mode == 'deleted':
        source.deleted = True
    if mode == 'stale':
        source.tools[1]['solid_geometry'] = [LineString([(0, 0), (5, 1)])]
    panel = geometry_source(app)
    offsets = [(0, 0), (10, 0)]
    if mode == 'shared_border':
        offsets = [(0, 0), (1, 0)]
    if mode == 'own':
        # merged paths do not match the source, but every copy is the first copy moved
        offsets = [(10.0 * k, 3.0 * (k % 2)) for k in range(8)]
    builder = panelize_core.panelize_geometry_optimized if mode in ('fused', 'shared_border', 'own') \
        else panelize_core.panelize_geometry
    panel.tools, panel_geometry = builder(
        source.tools, source.solid_geometry, offsets)
    for tool in panel.tools.values():
        tool['data']['override_color'] = '#987654FF'
    panel.shapes = ShapeGroup(_new_collection())
    panel.reuse_plot_of(source, offsets=offsets)
    with patch.object(visuals, '_update_shape_buffers', wraps=visuals._update_shape_buffers) as prepared:
        panel.plot(plot_tool=1 if mode == 'selected' else None)
    got = plotted(panel)
    assert (prepared.call_count == 0) == (mode in ('single', 'multi'))
    if mode == 'own':
        assert prepared.call_count * len(offsets) == len(got)
    panel.shapes = ShapeGroup(_new_collection())
    panel.plot(plot_tool=1 if mode == 'selected' else None)
    assert_close_plot(got, plotted(panel))


def test_draw_waits_for_all_buffers_of_a_rebuild():
    # The deferred updater sets the buffers in its thread. A draw between the positions and the colors dropped the
    # frame ("All attributes must have the same size"): a draw must see all the new buffers or none.
    import threading
    import time
    from unittest.mock import patch
    from vispy.gloo.context import FakeCanvas
    canvas = FakeCanvas()
    collection = _new_collection()
    _add_squares(ShapeGroup(collection), 3)
    mesh_type, line_type = type(collection._meshes[0]), type(collection._lines[0])
    seen, drawing = [], {}

    def record_mesh(visual):
        seen.append(('mesh', len(visual.vertices), len(visual.vertex_colors)))

    def record_line(visual):
        seen.append(('line', len(visual._pos), len(visual._color)))

    real_set_data = mesh_type.set_data

    def set_data_then_draw(visual, *args, **kwargs):
        real_set_data(visual, *args, **kwargs)
        if 'thread' not in drawing and kwargs.get('vertices') is not None:
            # a draw from the GUI thread right after the positions of the first visual
            drawing['thread'] = threading.Thread(target=collection.draw)
            drawing['thread'].start()
            time.sleep(0.05)
            drawing['during'] = list(seen)

    with patch.object(mesh_type, 'draw', record_mesh), patch.object(line_type, 'draw', record_line), \
            patch.object(mesh_type, 'set_data', set_data_then_draw):
        collection._rebuild_visuals()
        drawing['thread'].join(2)
    assert drawing['during'] == []
    assert seen and all(positions == colors for _kind, positions, colors in seen)


def test_unpickled_pool_buffers_keep_one_vertex_per_point():
    # The process pool returns the buffers unpickled: their float32 dtype is not builtin, and gloo read a (N, 2)
    # array of such a dtype as 2N vertices (128 positions for 64 colors: the frame and the HUD were not drawn).
    import pickle
    from vispy.gloo.context import FakeCanvas
    canvas = FakeCanvas()
    collection = _new_collection()
    # one shape in the layer: a single chunk kept the dtype through np.concatenate
    _add_squares(ShapeGroup(collection), 1)
    for key, d in collection.data.items():
        collection.data[key] = pickle.loads(pickle.dumps(d))
    assert collection.data[key]['line_pts'].dtype.isbuiltin != 1
    collection._rebuild_visuals()
    mesh, line = collection._meshes[1], collection._lines[1]
    assert mesh._positions.size == mesh._colors.size == len(mesh.vertices) > 0
    assert line._pos_vbo.size == line._color_vbo.size == len(line._pos) > 0
    assert mesh._prepare_draw(mesh) is not False


def test_bad_mesh_buffers_never_drop_the_frame():
    # A mesh with 64 positions and 32 colors failed every draw of the canvas (the HUD was gone with it).
    from vispy.gloo.context import FakeCanvas
    canvas = FakeCanvas()
    collection = _new_collection()
    mesh = collection._meshes[0]
    square = np.array([(0, 0), (1, 0), (1, 1), (0, 1)], dtype=np.float32)
    faces = np.array([(0, 1, 2), (0, 2, 3)], dtype=np.uint32)
    mesh.set_data(vertices=square, faces=faces, vertex_colors=np.ones((4, 4)))
    assert mesh._colors.size == mesh._positions.size == 4
    # colors that do not fit: nothing changes
    mesh.set_data(vertices=np.vstack([square, square + 2]), faces=faces, vertex_colors=np.ones((4, 4)))
    assert mesh.vertices is None and mesh._prepare_draw(mesh) is False
    # buffers that differ anyway: the visual skips its draw, the other visuals still draw
    mesh.set_data(vertices=square, faces=faces, vertex_colors=np.ones((4, 4), dtype=np.float32))
    mesh._colors.set_data(np.ones((2, 4), dtype=np.float32))
    assert mesh._prepare_draw(mesh) is False
    line = collection._lines[0]
    line.set_data(pos=square, color=np.ones((4, 4), dtype=np.float32))
    line._color_vbo.set_data(np.ones((2, 4), dtype=np.float32))
    assert line._prepare_draw(line) is False


def _square(x):
    return Polygon([(x, 0), (x + 1, 0), (x + 1, 1), (x, 1)])


def _new_collection():
    from appGUI.VisPyVisuals import ShapeCollectionVisual
    return ShapeCollectionVisual(linewidth=1, layers=3, pool=None,
                                 fcoptions={"global_graphic_engine_3d_no_mp": True})


def _add_squares(group, n, start=0):
    return group.add_batch([{'shape': _square(start + i), 'color': '#FF0000FF', 'face_color': '#00FF00FF'}
                            for i in range(n)])


class TestShowPlottedShapes(unittest.TestCase):

    def test_toggle_of_a_cncjob_shows_and_hides_its_shapes(self):
        from appGUI.VisPyVisuals import ShapeGroup, TextCollectionVisual, TextGroup
        from appHandlers.appPlotManager import AppPlotManager
        from tests.helpers_objects import make_app_0b
        from tests.test_cncjob_export_gcode import _ui_job

        app = make_app_0b()
        app.clear_pool = Mock()
        app.resource_location = 'assets/resources'
        app.version = app.version_date = app.version_name = 'test'
        app.dec_format = round
        app.delete_selection_shape = Mock()
        app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
        obj = _ui_job(app)
        collection = _new_collection()
        obj.shapes = ShapeGroup(collection)
        obj.zone_shapes = ShapeGroup(collection)
        obj.text_col = TextCollectionVisual()
        obj.annotation = TextGroup(obj.text_col)
        obj.tools[1]['gcode_parsed'] = make_paths(4)
        obj.ui.annotation_cb.setChecked(True)
        app.collection.get_selected.return_value = [obj]
        app.collection.get_active.return_value = obj
        app.plotcanvas.shape_collection = collection
        manager = AppPlotManager(app)

        def check_visible(visible):
            collection.flush()
            self.assertEqual([collection.data[k]['visible'] for k in obj.shapes._indexes], [visible] * 4)
            self.assertEqual(collection._top_line.visible, visible)
            self.assertEqual(obj.obj_options['plot'], visible)
            self.assertEqual(obj.ui.plot_cb.isChecked(), visible)

        # a job of a loaded project: hidden and never plotted; the first enable shows its cuts
        obj.obj_options['plot'] = False
        obj.ui.plot_cb.setChecked(False)
        manager.toggle_plots([obj])
        self.assertEqual(len(obj.shapes._indexes), 4)
        check_visible(True)

        # a plotted job: the context menu and the selected-plots actions hide and show it again
        for action in (manager.toggle_plots, lambda objs: manager.on_disable_sel_plots()):
            action([obj])
            check_visible(False)
            manager.on_enable_sel_plots()
            check_visible(True)
        manager.toggle_plots([obj])
        check_visible(False)
        self.assertFalse(obj.text_col.visible and obj.text_col.text)

        # the plot checkbox click and the Space key use the same path; none of them zooms; the tool checkboxes follow
        from PyQt6 import QtCore, QtWidgets
        from appGUI.shortcut_actions import app_toggle_plot
        app.set_plot_visibility = manager.set_plot_visibility
        app.toggle_plots = manager.toggle_plots
        app.on_zoom_fit = Mock()
        app.plots_updated = Mock()
        table = obj.ui.exc_cnc_tools_table if obj.obj_options['type'].lower() == "excellon" else obj.ui.cnc_tools_table
        table.setRowCount(2)
        for row in range(2):
            table.setCellWidget(row, 6, QtWidgets.QCheckBox())
        tool_cbs = obj._tool_plot_checkboxes()
        self.assertEqual(len(tool_cbs), 2)

        def click_plot_checkbox(flag):
            with QtCore.QSignalBlocker(obj.ui.plot_cb):
                obj.ui.plot_cb.setChecked(flag)
            obj.on_plot_cb_click()

        for show in (True, False, True):
            click_plot_checkbox(show)
            check_visible(show)
            self.assertEqual([cb.isChecked() for cb in tool_cbs], [show] * len(tool_cbs))
        for show in (False, True):
            app_toggle_plot(SimpleNamespace(app=app), 'Space')
            check_visible(show)
            self.assertEqual([cb.isChecked() for cb in tool_cbs], [show] * len(tool_cbs))
        app.on_zoom_fit.assert_not_called()
        app.plots_updated.emit.assert_not_called()


def test_cncjob_labels_reveal_whole_annotations_on_zoom():
    from vispy.scene import SceneCanvas, PanZoomCamera
    from appGUI.VisPyVisuals import TextCollection

    canvas = SceneCanvas(size=(240, 160), dpi=96, bgcolor='black', show=False)
    try:
        view = canvas.central_widget.add_view()
        view.camera = PanZoomCamera(rect=(0, 0, 240, 160))
        visual = TextCollection(parent=view.scene, color='white')
        visual.add(['1111', '2', '33'], [(100, 80), (110, 80), (145, 80)], color='white')
        canvas.render()
        assert visual._index_buffer.size // 6 == 7  # opt-out is the default
        visual.declutter = True
        crowded = canvas.render()
        assert visual._index_buffer.size // 6 == 6

        view.camera.rect = (94, 65, 60, 40)  # all three anchors remain in view
        canvas.render()
        assert visual._index_buffer.size // 6 == 7
        view.camera.rect = (0, 0, 240, 160)
        assert (canvas.render() == crowded).all()

        view.camera.rect = (1000, 1000, 240, 160)
        assert not canvas.render(alpha=False).any()
        visual.clear(update=True)
        view.camera.rect = (0, 0, 240, 160)
        assert not canvas.render(alpha=False).any()
        visual.add(['99'], [(100, 80)], color='white')
        assert canvas.render(alpha=False).any()
        assert visual._index_buffer.size // 6 == 2
    finally:
        canvas.close()


def test_cncjob_sparse_annotation_preference_updates_cached_plot():
    from vispy.scene import SceneCanvas, PanZoomCamera
    from appGUI.VisPyVisuals import TextCollection, TextGroup
    from camlib import CNCjob

    canvas = SceneCanvas(size=(240, 160), dpi=96, bgcolor='black', show=False)
    try:
        view = canvas.central_widget.add_view()
        view.camera = PanZoomCamera(rect=(0, 0, 240, 160))
        visual = TextCollection(parent=view.scene)
        options = {'cncjob_annotation_fontsize': 12, 'cncjob_annotation_fontcolor': '#ffffff',
                   'global_theme': 'light', 'cncjob_sparse_annotations': False}
        maker = SimpleNamespace(_app_option=options.get)
        job = SimpleNamespace(text_col=visual, annotation=TextGroup(visual), obj_options={'plot': True},
                              annotations_shown=None,
                              annotations_dict={1: {'pos': [(100, 80), (110, 80)], 'text': ['1111', '2']}})
        CNCjob.plot_annotations(maker, job)
        full = canvas.render()
        options['cncjob_sparse_annotations'] = True
        CNCjob.plot_annotations(maker, job)
        sparse = canvas.render()
        assert (full != sparse).any()

        options['cncjob_sparse_annotations'] = False
        CNCjob.plot_annotations(maker, job)
        assert (canvas.render() == full).all()
    finally:
        canvas.close()


class TestHiddenObjectAnnotation(unittest.TestCase):

    def test_hiding_an_object_hides_the_first_text_group_of_its_collection(self):
        # TextGroup.visible tested 'if self._index:', so the text group with key 0 (each CNCJob has its own text
        # collection) kept its texts: the path numbers of a CNCJob that a plugin hides (Levelling hides its source)
        from appGUI.VisPyVisuals import ShapeGroup, TextCollectionVisual, TextGroup
        from appObjects.AppObjectTemplate import FlatCAMObj
        texts = TextCollectionVisual()
        annotation = TextGroup(texts)
        annotation.set(text=['1', '2'], pos=[(0, 0), (1, 1)])
        app = SimpleNamespace(log=Mock(), worker_task=SimpleNamespace(emit=lambda job: job['fcn'](*job['params'])))
        obj = SimpleNamespace(app=app, shapes=ShapeGroup(_new_collection()), annotation=annotation)

        FlatCAMObj.visible.fset(obj, False)
        self.assertFalse(texts.data[0]['visible'])
        self.assertFalse(texts.text)
        FlatCAMObj.visible.fset(obj, True)
        self.assertTrue(texts.data[0]['visible'])
        self.assertEqual(list(texts.text), ['1', '2'])

# ======================================================================
# merged from tests/test_object_plot_state.py
# ======================================================================
"""Stage 5 item 1 (free parts): plot() reads its state from obj_options, not from UI widgets.

Set the environment variable STAGE5_OLD_CODE=1 to run the batch-equality tests on the code before the change: the
widgets then get real values (Mock widgets) instead of the stub that raises on any access.
"""
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PyQt6 import QtWidgets

from appGUI.VisPyVisuals import ShapeGroup
from appObjects.ExcellonObject import ExcellonObject
from tests.helpers_objects import _headless_qt, make_app, make_excellon  # noqa: F401,E402

OLD_CODE = os.environ.get('STAGE5_OLD_CODE') == '1'


class RaisingUI:
    """Any access to the UI is a failure: plot() must not need it."""

    def __getattr__(self, name):
        raise AssertionError('plot() touched the UI: %s' % name)


def _widget(value):
    w = Mock()
    w.get_value.return_value = value
    return w


def _ui_for(settings):
    """The UI of the object: a raising stub on the new code, real widget values on the old code."""
    if not OLD_CODE:
        return RaisingUI()
    ui = Mock()
    ui.multicolored_cb = _widget(settings.get('multicolored', False))
    ui.solid_cb = _widget(settings.get('solid', False))
    ui.plot_cb = _widget(settings.get('plot', True))
    ui.follow_cb = _widget(settings.get('follow', False))
    return ui


def _counter_colors():
    state = {'n': 0}

    def random_color():
        state['n'] += 1
        return 'c%d' % state['n']
    return random_color


def _valid_counter_colors():
    state = {'n': 0}

    def random_color():
        state['n'] += 1
        return (state['n'] / 255, 0.0, 0.0, 1.0)
    return random_color


def _prepare_excellon(settings, with_ui=True):
    obj = make_excellon(make_app())
    obj.obj_options.update(settings)
    obj.ui = _ui_for(settings) if with_ui else None
    obj.random_color = _counter_colors()
    obj.fill_color = '#fill'
    obj.outline_color = '#line'
    obj.add_shapes_batch = Mock(side_effect=lambda batch, **kw: list(range(100, 100 + len(batch))))
    counter = {'n': 0}

    def add_shape(**kw):
        counter['n'] += 1
        return counter['n']
    obj.add_shape = Mock(side_effect=add_shape)
    obj.shapes = Mock(_indexes=[])
    return obj


def _batch_of(obj):
    return [(d['shape'].wkt, d['color'], d['face_color'], d['layer']) for d in obj.add_shapes_batch.call_args.args[0]]


def test_a_tool_color_survives_a_full_plot_and_an_invalid_one_is_replaced():
    obj = _prepare_excellon({'solid': True, 'multicolored': True, 'plot': True})
    obj.random_color = _valid_counter_colors()
    selected = (0.1, 0.2, 0.3, 1.0)
    obj.tools[1]['multicolor'] = selected

    obj.plot()
    random_colors = {tool: data['multicolor'] for tool, data in obj.tools.items() if tool != 1}
    obj.plot()

    # a color chosen with the tool swatch (and a random color of the first plot) is kept by a full replot
    assert obj.tools[1]['multicolor'] == selected
    assert all(obj.tools[tool]['multicolor'] == color for tool, color in random_colors.items())
    assert selected in [entry[1] for entry in _batch_of(obj)]

    # an invalid stored value gets a new random color instead of breaking the plot
    obj.tools[1]['multicolor'] = (2.0, 0.0, 0.0, 1.0)
    obj.plot()
    assert obj.tools[1]['multicolor'] != (2.0, 0.0, 0.0, 1.0)
    assert ExcellonObject._valid_tool_color(obj.tools[1]['multicolor'])
    assert obj.tools[1]['multicolor'] in [entry[1] for entry in _batch_of(obj)]


# ---------------------------------------------------------------------------------------------------------------
# Gerber
# ---------------------------------------------------------------------------------------------------------------


# ======================================================================
# merged from tests/test_vispy_batch.py
# ======================================================================
#!/usr/bin/env python
"""
Automated tests for VisPy batch processing optimizations (Phase 2).

Tests cover:
1. add_batch() functionality
2. Synchronous add() behavior
3. Backface culling configuration
4. redraw() batch result collection
5. _collect_elements() method
6. Edge cases (empty batches, missing fc_options, etc.)

Run: python tests/test_vispy_batch.py
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import unittest
import numpy as np
from unittest.mock import patch
from shapely.geometry import Polygon, LineString


class TestAddCopy(unittest.TestCase):
    """add_copy() reuses the position buffers of a shape and makes new color buffers."""

    def setUp(self):
        from appGUI.VisPyVisuals import ShapeCollectionVisual
        options = {"global_graphic_engine_3d_no_mp": True, "global_backface_culling": True}
        self.source = ShapeCollectionVisual(linewidth=1, layers=1, pool=None, fcoptions=options)
        self.target = ShapeCollectionVisual(linewidth=1, layers=1, pool=None, fcoptions=options)
        # no GL canvas in the tests
        patcher = patch('appGUI.VisPyVisuals.set_state')
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_two_shapes_get_their_own_color_per_vertex(self):
        collection = self.source
        line = LineString([(0, 0), (1, 1), (2, 0)])
        square = Polygon([(5, 0), (6, 0), (6, 1), (5, 1)])
        collection.add(shape=line, color='#FF0000FF', layer=0)
        collection.add(shape=square, color='#0000FFFF', face_color='#00FF00FF', layer=0)
        collection.redraw([])
        colors = collection._lines[0]._color
        n_line = 4
        self.assertEqual(colors.dtype.name, 'float32')
        self.assertEqual(colors.shape, (n_line + 8, 4))
        self.assertTrue(np.all(colors[:n_line] == (1.0, 0.0, 0.0, 1.0)))
        self.assertTrue(np.all(colors[n_line:] == (0.0, 0.0, 1.0, 1.0)))
        mesh = collection._meshes[0]
        mesh_colors = mesh.vertex_colors
        self.assertEqual(len(mesh_colors), len(mesh.vertices))
        self.assertEqual(mesh_colors.dtype.name, 'float32')
        self.assertEqual(mesh.faces.shape, (2, 3))
        self.assertLess(mesh.faces.max(), len(mesh.vertices))
        self.assertTrue(np.all(mesh_colors == (0.0, 1.0, 0.0, 1.0)))

def _box(x, y, size=1.0):
    return Polygon([(x, y), (x + size, y), (x + size, y + size), (x, y + size)])


def _reference(c):
    """From-scratch join of the visible shapes in the order of c.data, per layer (the old rebuild)."""
    layers = len(c._meshes) + 1
    out = []
    for layer in range(layers):
        pts, cols, verts, tris, mcols = [], [], [], [], []
        count = 0
        for key, d in c.data.items():
            if not d['visible'] or 'line_pts' not in d:
                continue
            if (layers - 1 if key in c._top_keys else d['layer']) != layer:
                continue
            pts.append(d['line_pts'])
            cols.append(np.broadcast_to(d['line_rgba'], (len(d['line_pts']), 4)))
            if len(d['mesh_tris']) and len(d['mesh_vertices']):
                tris.append(d['mesh_tris'] + count)
                verts.append(d['mesh_vertices'])
                mcols.append(np.broadcast_to(d['mesh_rgba'], (len(d['mesh_vertices']), 4)))
                count += len(d['mesh_vertices'])
        line = (np.concatenate(pts), np.concatenate(cols)) if pts and len(np.concatenate(pts)) else None
        mesh = (np.concatenate(verts), np.concatenate(tris).reshape(-1, 3), np.concatenate(mcols)) if verts else None
        out.append((line, mesh))
    return out


def _submitted(c):
    """What the visuals got from the last rebuild, per layer."""
    out = []
    for line, mesh in zip(c._lines + [c._top_line], c._meshes + [c._top_mesh]):
        sub_line = (np.asarray(line._pos), np.asarray(line._color)) if line.visible else None
        sub_mesh = None
        if mesh.visible:
            sub_mesh = (mesh.vertices, mesh.faces, mesh.vertex_colors)
        out.append((sub_line, sub_mesh))
    return out


class TestBlockCache(unittest.TestCase):
    """The rebuild joins only the changed groups; the result is the same as a join of all the shapes."""

    def setUp(self):
        from appGUI.VisPyVisuals import ShapeCollectionVisual, ShapeGroup
        self.options = {"global_graphic_engine_3d_no_mp": True, "global_backface_culling": True}
        self.c = ShapeCollectionVisual(linewidth=1, layers=2, pool=None, fcoptions=self.options)
        self.groups = [ShapeGroup(self.c) for _ in range(3)]
        patcher = patch('appGUI.VisPyVisuals.set_state')
        patcher.start()
        self.addCleanup(patcher.stop)

    def fill(self, group, x0, layers=(0, 1)):
        for i, layer in enumerate(layers):
            group.add(shape=_box(x0 + 2 * i, 0), color='#FF0000FF', face_color='#00FF00FF', layer=layer)
        group.add(shape=LineString([(x0, 5), (x0 + 1, 6), (x0 + 2, 5)]), color='#0000FFFF', layer=layers[0])

    def check(self):
        self.c.redraw([])
        for layer, (got, want) in enumerate(zip(_submitted(self.c), _reference(self.c))):
            for g, w in zip(got, want):
                self.assertEqual(g is None, w is None, "layer %d" % layer)
                if w is not None:
                    for a, b in zip(g, w):
                        np.testing.assert_array_equal(a, b, err_msg="layer %d" % layer)

    def test_mixed_operations_equal_a_full_join(self):
        a, b, c3 = self.groups
        self.fill(a, 0)
        self.fill(b, 10)
        self.fill(c3, 20)
        self.check()
        b.visible = False
        self.check()
        b.visible = True
        a.move_to_top()
        self.check()
        c3.transform((1, 0, 0, -1, 3, 4))      # a mirror: the triangles are flipped
        self.check()
        b.redraw(update_colors=('#112233FF', '#445566FF'))
        self.check()
        c3.move_to_top()                        # the selection changes: a is normal again
        self.check()
        b.remove(b._indexes[1])
        self.check()
        a.clear()
        self.check()
        self.fill(a, 30)                        # a again, after the others
        self.check()
        a.update_visibility(False, indexes=a._indexes[:2])
        self.check()

    def test_hidden_then_recolored_then_shown(self):
        a, b, _ = self.groups
        self.fill(a, 0)
        self.fill(b, 10)
        self.check()
        a.visible = False
        self.check()
        a.redraw(update_colors=('#AA0000FF', '#00AA00FF'))
        a.visible = True
        self.check()
        mesh = self.c._meshes[0].vertex_colors
        np.testing.assert_allclose(mesh[0], (2 / 3, 0.0, 0.0, 1.0), atol=1e-6)

    def test_update_color_without_rebuild_changes_only_the_color_buffer(self):
        a, b, _ = self.groups
        self.fill(a, 0)
        self.fill(b, 10)
        self.check()
        mesh = self.c._meshes[0]
        positions, faces = mesh.vertices, mesh.faces
        self.c.update_color(new_mesh_color='#0000FFFF', indexes=b._indexes)
        colors = mesh.vertex_colors
        self.assertIs(mesh.vertices, positions)
        self.assertIs(mesh.faces, faces)
        self.assertEqual(len(colors), len(positions))
        in_b = positions[:, 0] >= 10
        self.assertTrue(np.all(colors[in_b] == (0.0, 0.0, 1.0, 1.0)))
        self.assertTrue(np.all(colors[~in_b] == (0.0, 1.0, 0.0, 1.0)))
        # the outlines too: new colors for the shapes of b, the positions are the same arrays
        line = self.c._lines[0]
        pos = line._pos
        self.c.update_color(new_line_color='#FF00FFFF', indexes=b._indexes)
        self.assertIs(line._pos, pos)
        in_b = pos[:, 0] >= 10
        self.assertTrue(np.all(line._color[in_b] == (1.0, 0.0, 1.0, 1.0)))
        self.assertFalse(np.any(np.all(line._color[~in_b] == (1.0, 0.0, 1.0, 1.0), axis=1)))
        self.check()

    def test_failed_rebuild_is_repaired_by_the_next_one(self):
        from appGUI.VisPyVisuals import ShapeCollectionVisual
        a, b, c3 = self.groups
        for g, x in zip(self.groups, (0, 10, 20)):
            self.fill(g, x)
        self.check()
        # no rebuild yet: two blocks are dirty
        self.c.update_visibility(False, indexes=a._indexes + b._indexes)
        real = ShapeCollectionVisual._join_block
        calls = []

        def flaky(self_, block):
            calls.append(block)
            if len(calls) == 2:
                raise RuntimeError("join failed")
            return real(self_, block)

        with patch.object(ShapeCollectionVisual, '_join_block', flaky):
            with self.assertRaises(RuntimeError):
                self.c.redraw([])
        self.check()


# ======================================================================
# merged from tests/test_vispy_only_settings.py
# ======================================================================
"""Retired renderer selection must not survive persistence boundaries."""
import json
from unittest.mock import MagicMock, patch

import pytest

from defaults import AppDefaults, AppOptions


@pytest.mark.parametrize(('stored_units', 'units'), [('MM', 'MM'), pytest.param('inch', 'IN', id='False')])
def test_project_open_loads_only_project_options(stored_units, units):
    from PyQt6 import QtWidgets
    from appHandlers.appIO import appIO

    QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    defaults = AppDefaults(beta=False)
    defaults['global_appearance'] = 'light'
    app = MagicMock()
    app.defaults = defaults
    app.options = AppOptions(version='test', baseline=defaults, defaults=defaults)
    app.ui.grid_gap_x_entry = None
    app.ui.grid_gap_y_entry = None
    app.resource_location = 'assets/resources'
    app.app_units = 'MM'
    app.preferencesUiManager.has_pending_edits.return_value = False
    app.ui.plugin_scroll_area.widget.return_value = None    # no open plugin panel
    plugin = MagicMock()
    app.app_plugins = [plugin]
    handler = appIO(app)
    handler.on_file_new_project = MagicMock()
    project = {'objs': [], 'options': {'global_graphic_engine': '2D', 'global_appearance': 'dark',
                                     'gerber_bboxmargin': 0.75, 'units': stored_units}}
    with patch('appHandlers.appIO.FCMessageBox') as message:
        assert handler._restore_project_handler(project, 'board.FlatPrj', True, True, False, False) is True
    message.assert_not_called()
    # the units of the project become the units of the app
    assert app.options['units'] == app.app_units == units
    if units == 'MM':
        app.preferencesUiManager.defaults_write_form.assert_not_called()
    else:
        plugin.units_changed.assert_called_once_with()    # the units step ran
    assert defaults['global_appearance'] == 'light'
    assert app.options['global_appearance'] == 'light'
    assert app.options['gerber_bboxmargin'] == 0.75
    assert app.options['gerber_bboxrounded'] == defaults['gerber_bboxrounded']
    assert 'global_graphic_engine' not in list(defaults)
    assert project['options']['global_graphic_engine'] == '2D'


# ======================================================================
# merged from tests/test_vispy_png_export.py
# ======================================================================
"""PNG export keeps the VisPy pixels without requiring a GPU or backend flag."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest
from PIL import Image

from appHandlers.appIO import appIO


def make_handler(open_style=False):
    app = SimpleNamespace(
        options={'global_open_style': open_style}, defaults={},
        get_last_save_folder=lambda: 'saved', file_opened=Mock(), file_saved=Mock())
    return SimpleNamespace(app=app, log=Mock(), inform=Mock())


@pytest.mark.parametrize('channels,open_style', [(3, False), (4, True)])
def test_export_preserves_pixels_without_backend_flag(tmp_path, channels, open_style):
    handler = make_handler(open_style)
    pixels = np.array([[[255, 0, 31, 255], [0, 255, 63, 128]],
                       [[17, 32, 255, 0], [91, 73, 55, 64]]], dtype=np.uint8)[:, :, :channels]
    filename = str(tmp_path / 'capture.png')
    with patch('appHandlers.appIO._screenshot', return_value=pixels) as screenshot, \
            patch('appHandlers.appIO.FCFileSaveDialog.get_saved_filename',
                  return_value=(filename, '')) as dialog:
        appIO.on_file_export_png(handler)
    screenshot.assert_called_once_with(alpha=False)
    assert dialog.call_args.kwargs['directory'].startswith('saved/png_')
    with Image.open(filename) as image:
        np.testing.assert_array_equal(np.asarray(image), pixels)
    handler.app.file_saved.emit.assert_called_once_with('png', filename)
    if open_style:
        handler.app.file_opened.emit.assert_not_called()
    else:
        handler.app.file_opened.emit.assert_called_once_with('png', filename)




# ======================================================================
# merged from tests/test_cncjob_plot_checkboxes.py
# ======================================================================
"""CNCJobObject: the object 'Plot' checkbox and the plot checkboxes of the tool table follow each other."""
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from appObjects.CNCJobObject import CNCJobObject
from tests.helpers_objects import _headless_qt, make_app_0b  # noqa: F401,E402


class FakeCheckBox:
    def __init__(self, checked):
        self.checked = checked
        self.clicked = Mock()
        self.stateChanged = Mock()

    def isChecked(self):
        return self.checked

    def setChecked(self, val):
        self.checked = bool(val)


class FakeTable:
    def __init__(self, rows):
        # rows: list of (diameter text, tool id text, checkbox or None)
        self.rows = rows

    def rowCount(self):
        return len(self.rows)

    def item(self, row, col):
        dia, tid, _cb = self.rows[row]
        return Mock(text=Mock(return_value=dia if col == 1 else tid))

    def cellWidget(self, row, col):
        return self.rows[row][2] if col == 6 else None


def make_job(kind, rows, plot=True):
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        job = CNCJobObject('job', make_app_0b())
    job.obj_options['type'] = kind
    job.obj_options['plot'] = plot
    job.muted_ui = False
    job.read_form_item = Mock()
    job.show_plotted_shapes = Mock(return_value=True)
    job.plot = Mock()
    job.plot2 = Mock()
    job.shapes = Mock()
    table = FakeTable(rows)
    empty = FakeTable([])
    job.ui = SimpleNamespace(
        plot_cb=FakeCheckBox(plot), cncplot_method_combo=Mock(get_value=Mock(return_value='all')),
        exc_cnc_tools_table=table if kind == 'excellon' else empty,
        cnc_tools_table=empty if kind == 'excellon' else table)
    job.tools = {int(tid): {'tooldia': float(dia), 'gcode_parsed': ['x']} for dia, tid, _cb in rows}
    return job, table


def test_tool_without_diameter_or_cut_z_does_not_break_the_plot_checkbox_or_the_drill_table():
    rows = [('0.8000', '1', FakeCheckBox(True))]
    job, _ = make_job('geometry', rows)
    job.tools = {1: {'gcode_parsed': ['x']}}
    job.on_plot_cb_click_table()
    job.plot2.assert_called_once()

    job, table = make_job('excellon', rows)
    job.app.dec_format = round
    job.used_tools = [1]
    job.z_cut = -1.5
    job.tools = {1: {'tooldia': 0.8, 'data': {}, 'gcode_parsed': []}}
    job.ui.exc_cnc_tools_table = MagicMock()
    job.build_excellon_cnc_tools()
    cut_z_item = job.ui.exc_cnc_tools_table.setItem.call_args_list[-1].args[2]
    assert float(cut_z_item.text()) == pytest.approx(-1.5)


# ======================================================================
# merged from tests/test_cncjob_plot_preparation.py
# ======================================================================
"""Plot preparation regressions and a repeatable CPU plotting benchmark.

Run from the repository root:
    .venv/Scripts/python tests/test_cncjob_plot_preparation.py
    .venv/Scripts/python tests/test_cncjob_plot_preparation.py --benchmark --buffers

The benchmark includes real tessellation and VisPy buffer submission with --buffers.
It doesn't measure GPU drawing or application startup. Input construction isn't timed.
"""
import argparse
import ast
import cProfile
import hashlib
import json
from pathlib import Path
import statistics
import subprocess
import sys
from time import perf_counter
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shapely import LineString, Polygon

from camlib import CNCjob


COLORS = {'T': ['#F0C0404C', '#B080304C'], 'C': ['#4080FFFF', '#204080FF']}


def make_job_m7(paths, source='geometry'):
    job = SimpleNamespace(
        gcode_parsed=paths, tooldia=0.8, steps_per_circle=16,
        obj_options={'type': source}, annotations_dict={}, batch=[])
    job._app_option = lambda key: 'G90'
    job.add_shapes_batch = lambda batch, **kwargs: job.batch.extend(batch)
    return job


def make_paths(count):
    paths = []
    for i in range(count):
        x, y = (i % 200) * 2.0, (i // 200) * 2.0
        coords = [(x, y), (x + 0.3, y + 0.2), (x + 0.8, y + 0.1), (x + 1, y + 0.5)]
        paths.append({'geom': LineString(coords), 'kind': ['T' if i % 2 == 0 else 'C', 'F']})
    return paths


def plot(job, dia=0.8, kind='all'):
    return CNCjob.plot2(job, tooldia=dia, obj=job, visible=True, kind=kind, color=COLORS)


def fingerprint(job):
    digest = hashlib.sha256()
    for item in job.batch:
        digest.update(item['shape'].wkb)
        digest.update(repr({k: v for k, v in item.items() if k != 'shape'}).encode())
    digest.update(json.dumps(job.annotations_dict, sort_keys=True).encode())
    return digest.hexdigest()


class TestCNCJobPlotPreparation(unittest.TestCase):

    def test_native_tessellation_preserves_holes_and_counterclockwise_faces(self):
        import numpy as np
        import shapely
        from appGUI.VisPyTesselators import GLUTess

        if not hasattr(shapely, 'constrained_delaunay_triangles'):
            self.skipTest('Native constrained triangulation requires Shapely 2.1+')
        polygon = Polygon([(0, 0), (0, 6), (6, 6), (6, 0), (3, 2)],
                          holes=[[(1, 2), (1, 3), (2, 3), (2, 2)]])
        with patch('appGUI.VisPyTesselators.GLU.gluNewTess',
                   side_effect=AssertionError('Valid polygons should avoid Python GLU callbacks')):
            indices, vertices = GLUTess().triangulate(polygon)
        triangles = np.asarray(vertices)[np.asarray(indices).reshape(-1, 3)]
        a, b = triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0]
        cross = a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0]
        self.assertTrue((cross > 0).all())
        self.assertAlmostEqual(cross.sum() / 2, polygon.area)
        for triangle in triangles:
            self.assertTrue(polygon.covers(Polygon(triangle)))

    def test_geometry_colors_layers_and_annotations(self):
        paths = make_paths(12)
        for source in ('geometry', 'excellon'):
            if source == 'excellon':
                paths = [dict(p, geom=LineString(list(p['geom'].coords) + [p['geom'].coords[0]]))
                         if p['kind'][0] == 'C' else p for p in paths]
            for kind in ('all', 'travel', 'cut'):
                for dia in (0, 0.8):
                    with self.subTest(source=source, kind=kind, dia=dia):
                        job = make_job_m7(paths, source)
                        plot(job, dia, kind)
                        selected = [p for p in paths if kind == 'all' or p['kind'][0] == kind[0].upper()]
                        self.assertEqual(len(job.batch), len(selected))
                        for item, path in zip(job.batch, selected):
                            code = path['kind'][0]
                            expected = path['geom']
                            if dia:
                                expected = (Polygon(expected) if source == 'excellon' and code == 'C'
                                            else expected.buffer(dia / 1.99999999, 16 // 4))
                                expected = expected.simplify(0.0005)
                                self.assertEqual(item['face_color'], COLORS[code][0])
                                self.assertEqual(item['layer'], 1 if code == 'C' else 2)
                            self.assertTrue(item['shape'].equals_exact(expected, 0))
                            self.assertEqual(item['color'], COLORS[code][1])
                        positions = [pos for p in paths if p['kind'][0] == 'T'
                                     for pos in (p['geom'].coords[0], p['geom'].coords[-1])]
                        if dia:
                            self.assertEqual(job.annotations_dict[dia]['pos'], positions)
                            self.assertEqual(job.annotations_dict[dia]['text'],
                                             [str(i + 1) for i in range(len(positions))])
                        else:
                            self.assertEqual(job.annotations_dict, {})

def benchmark(args):
    plot_method = CNCjob.plot2
    if args.buffers:
        import appGUI.VisPyVisuals as visuals
        from appGUI.VisPyVisuals import ShapeCollectionVisual
        from vispy.gloo.context import FakeCanvas
    if args.baseline_ref:
        import camlib
        import appGUI.VisPyTesselators as tessellators

        def historical_symbols(path, names, namespace):
            source = subprocess.check_output(['git', 'show', f'{args.baseline_ref}:{path}'],
                                             cwd=Path(__file__).resolve().parents[1], encoding='utf-8')
            tree = ast.parse(source)
            nodes = [node for node in ast.walk(tree)
                     if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names]
            exec(compile(ast.Module(body=nodes, type_ignores=[]), path, 'exec'), namespace)
            return namespace

        namespace = historical_symbols('camlib.py', {'plot2'}, dict(vars(camlib)))
        plot_method = namespace['plot2']
        if args.buffers:
            old_tess = historical_symbols('appGUI/VisPyTesselators.py', {'GLUTess'}, dict(vars(tessellators)))
            namespace = dict(vars(visuals), GLUTess=old_tess['GLUTess'])
            historical_symbols('appGUI/VisPyVisuals.py',
                               {'_update_shape_buffers', '_linearring_to_segments', '_linestring_to_segments'}, namespace)
            visuals._update_shape_buffers = namespace['_update_shape_buffers']
    rows = []
    for count in args.sizes:
        paths = make_paths(count)
        for dia, kind in ((0.8, 'all'), (0.8, 'travel'), (0.8, 'cut'), (0, 'all')):
            times = []
            for repeat in range(args.repeat + 1):
                job = make_job_m7(paths)
                if args.buffers:
                    # Don't accumulate submission commands between independent repetitions.
                    canvas = FakeCanvas()
                start = perf_counter()
                plot_method(job, tooldia=dia, obj=job, visible=True, kind=kind, color=COLORS)
                prepared = perf_counter()
                if args.buffers:
                    collection = ShapeCollectionVisual(fcoptions={'global_graphic_engine_3d_no_mp': True})
                    collection.add_batch(job.batch, tolerance=0.001, visible=True)
                buffered = perf_counter()
                if args.buffers:
                    collection.redraw()
                end = perf_counter()
                if repeat:
                    times.append((prepared - start, buffered - prepared, end - buffered, end - start))
            row = dict(paths=count, diameter=dia, kind=kind, shapes=len(job.batch), fingerprint=fingerprint(job))
            row.update(zip(('prepare_s', 'buffers_s', 'submit_s', 'total_s'),
                           (statistics.median(t[i] for t in times) for i in range(4))))
            rows.append(row)
            print(json.dumps(row), flush=True)
    if args.output:
        Path(args.output).write_text(json.dumps(rows, indent=2), encoding='utf-8')
    if args.profile:
        job = make_job_m7(make_paths(max(args.sizes)))
        profiler = cProfile.Profile()
        profiler.runcall(plot_method, job, tooldia=0.8, obj=job, visible=True, color=COLORS)
        profiler.print_stats(sort='cumulative')


# ======================================================================
# merged from tests/test_plot_manager_color_action.py
# ======================================================================
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6 import QtCore, QtWidgets

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from appHandlers.appPlotManager import AppPlotManager


# ======================================================================
# merged from tests/test_shape_collection_layer_check.py
# ======================================================================
"""ShapeCollectionVisual.add / add_batch reject a layer outside 0..len(meshes)-1 with ValueError.

A rejected call changes nothing: data, last_key and the line width stay as they were and key_lock stays free.
"""

import pytest
from shapely.geometry import Polygon

from appGUI.VisPyVisuals import ShapeCollectionVisual

SQUARE = Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])


class _FakeBatch:
    """Stands in for the pool AsyncResult. The worker runs when the batch is submitted, on copies, like a pickled call.

    forbid_block: wait() and get() fail the test, so a method that must not block shows up as an error.
    """

    def __init__(self, results, forbid_block=False):
        self._results = results
        self._forbid_block = forbid_block
        self._ready = False

    def ready(self):
        return self._ready

    def finish(self):
        self._ready = True

    def wait(self, timeout=None):
        assert not self._forbid_block, 'wait() blocks the GUI thread'
        self._ready = True

    def get(self, timeout=None):
        assert not self._forbid_block, 'get() blocks the GUI thread'
        return self._results


class _FakePool:
    def __init__(self, forbid_block=False):
        self.forbid_block = forbid_block
        self.batches = []

    def map_async(self, fn, items):
        batch = _FakeBatch([fn(dict(d)) for d in items], self.forbid_block)
        self.batches.append(batch)
        return batch


def _pooled(pool):
    return ShapeCollectionVisual(linewidth=1, layers=3, pool=pool, fcoptions={'global_backface_culling': True})


def test_shape_hidden_while_its_batch_is_pending_stays_hidden_after_collect():
    c = _pooled(_FakePool())
    keys = c.add_batch([{'shape': SQUARE, 'color': '#000000', 'face_color': '#ff0000'}], visible=True)
    c.update_visibility(False, indexes=keys)
    assert c.data[keys[0]]['visible'] is False

    c._collect_results()

    assert 'geometry' not in c.data[keys[0]], 'the batch result did not replace the record'
    assert c.data[keys[0]]['visible'] is False


def test_failed_render_results_are_persisted_without_flooding_and_next_plot_works(tmp_path):
    configure_logging(tmp_path, headless=True)

    class FailedBatch(_FakeBatch):
        def get(self, timeout=None):
            raise RuntimeError('render preparation failed')

    pool = _FakePool()
    pool.map_async = lambda fn, items: FailedBatch([])
    collection = _pooled(pool)
    for _ in range(2):
        collection.add_batch([{'shape': SQUARE, 'color': '#000000', 'face_color': '#ff0000'}])
        collection.redraw([])
    flush_logging()
    text = (tmp_path / 'log.txt').read_text(encoding='utf-8')
    assert text.count('Traceback (most recent call last)') == 1
    assert 'render preparation failed' in text
    assert 'geometry' not in text and 'Indexes =' not in text
    collection.clear()
    collection.pool = _FakePool()
    keys = collection.add_batch([{'shape': SQUARE, 'color': '#000000', 'face_color': '#ff0000'}])
    collection.redraw([])
    assert len(collection.data[keys[0]]['mesh_vertices']) == 4


# ======================================================================
# merged from tests/test_shape_transform.py
# ======================================================================
#!/usr/bin/env python
"""
Tests for ShapeCollectionVisual.transform_keys(): the plot of a transformed object is made by mapping the stored
vertex arrays, with the same result as a new triangulation of the transformed geometry.
"""

import os
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
from shapely import affinity
from shapely.geometry import Polygon, LineString

from appGUI.VisPyVisuals import ShapeCollectionVisual, ShapeGroup
from tests.helpers_objects import make_app, make_same_diameter_excellon

OPTS = {"global_graphic_engine_3d_no_mp": True, "global_backface_culling": True}


def new_collection():
    return ShapeCollectionVisual(linewidth=1, layers=3, pool=None, fcoptions=OPTS)


def sample_shapes():
    holed = Polygon([(0, 0), (10, 0), (10, 8), (0, 8)], [[(2, 2), (4, 2), (4, 4), (2, 4)]])
    tri = Polygon([(12, 1), (15, 1), (13, 5)])
    line = LineString([(0, 0), (3, 4), (6, 1)])
    return [holed, tri, line]


def to_affine(matrix, geo):
    return affinity.affine_transform(geo, matrix)


def sorted_pts(arr):
    arr = np.round(np.asarray(arr, dtype=np.float64), 3)
    return arr[np.lexsort((arr[:, 1], arr[:, 0]))]


def tri_area_signed(verts, tris):
    t = tris.reshape(-1, 3)
    p0, p1, p2 = verts[t[:, 0]], verts[t[:, 1]], verts[t[:, 2]]
    cross = (p1[:, 0] - p0[:, 0]) * (p2[:, 1] - p0[:, 1]) - (p1[:, 1] - p0[:, 1]) * (p2[:, 0] - p0[:, 0])
    return cross / 2.0


class TestTransformKeys(unittest.TestCase):
    def setUp(self):
        # the merge of the buffers into the GL visuals needs a canvas; only the stored arrays are tested here
        p = patch.object(ShapeCollectionVisual, '_ShapeCollectionVisual__update')
        p.start()
        self.addCleanup(p.stop)

    MATRICES = {
        'rotate': (0.0, -1.0, 1.0, 0.0, 0.0, 0.0),
        'rotate30': (np.cos(0.5236), -np.sin(0.5236), np.sin(0.5236), np.cos(0.5236), 3.0, -2.0),
        'mirror_x': (1.0, 0.0, 0.0, -1.0, 0.0, 20.0),
        'mirror_y': (-1.0, 0.0, 0.0, 1.0, 20.0, 0.0),
        'skew': (1.0, 0.5, 0.2, 1.0, 0.0, 0.0),
        'scale': (2.0, 0.0, 0.0, 3.0, 0.0, 0.0),
        'offset': (1.0, 0.0, 0.0, 1.0, 100.0, -50.0),
    }

    def build(self):
        c = new_collection()
        keys = c.add_batch([{'shape': s, 'color': 'red', 'face_color': 'blue'} for s in sample_shapes()])
        c.redraw([])
        return c, keys

    def test_matches_fresh_triangulation(self):
        for name, m in self.MATRICES.items():
            with self.subTest(name):
                c, keys = self.build()
                self.assertTrue(c.transform_keys(keys, m))

                ref = new_collection()
                rkeys = ref.add_batch([{'shape': to_affine(m, s), 'color': 'red', 'face_color': 'blue'}
                                       for s in sample_shapes()])
                ref.redraw([])

                for k, rk, shape in zip(keys, rkeys, sample_shapes()):
                    d, r = c.data[k], ref.data[rk]
                    self.assertEqual(d['line_pts'].dtype, np.float32)
                    self.assertEqual(d['line_pts'].shape, r['line_pts'].shape)
                    np.testing.assert_allclose(sorted_pts(d['line_pts']), sorted_pts(r['line_pts']), atol=2e-3)
                    if len(r['mesh_vertices']):
                        np.testing.assert_allclose(sorted_pts(d['mesh_vertices']), sorted_pts(r['mesh_vertices']),
                                                   atol=2e-3)
                        area = to_affine(m, shape).area
                        areas = tri_area_signed(d['mesh_vertices'].astype(np.float64), d['mesh_tris'])
                        ref_areas = tri_area_signed(r['mesh_vertices'].astype(np.float64), r['mesh_tris'])
                        # the winding is the same as that of a fresh triangulation: all the same sign
                        self.assertEqual(np.sign(areas.sum()), np.sign(ref_areas.sum()))
                        self.assertTrue(np.all(np.sign(areas) == np.sign(areas.sum())))
                        self.assertAlmostEqual(abs(areas.sum()), area, delta=1e-3 * max(1.0, area))
                    # colors are kept
                    np.testing.assert_array_equal(d['mesh_rgba'], r['mesh_rgba'])
                    np.testing.assert_array_equal(d['line_rgba'], r['line_rgba'])


    def test_excellon_scale_replots_round_holes_in_the_cached_shapes(self):
        # the cached plot of a scaled Excellon must be made again from the rebuilt geometry, not mapped:
        # a 1 mm hole at x=10 keeps the 9.5 .. 10.5 bounds instead of becoming 9 .. 11
        app = make_app()
        obj = make_same_diameter_excellon(app)
        collection = new_collection()
        obj.shapes = ShapeGroup(collection)

        obj.scale(2, 1, point=(0, 0))
        self.assertFalse(obj.plot_transformed((2.0, 0.0, 0.0, 1.0, 0.0, 0.0)))

        hole = collection.data[0]['line_pts']
        self.assertAlmostEqual(float(hole[:, 0].min()), 9.5, delta=0.02)
        self.assertAlmostEqual(float(hole[:, 0].max()), 10.5, delta=0.02)
        self.assertAlmostEqual(float(hole[:, 1].min()), 4.5, delta=0.02)
        self.assertAlmostEqual(float(hole[:, 1].max()), 5.5, delta=0.02)

        slot = collection.data[3]['line_pts']
        self.assertAlmostEqual(float(slot[:, 0].min()), 39.5, delta=0.02)
        self.assertAlmostEqual(float(slot[:, 0].max()), 52.5, delta=0.02)
        self.assertAlmostEqual(float(slot[:, 1].min()), 4.5, delta=0.02)
        self.assertAlmostEqual(float(slot[:, 1].max()), 5.5, delta=0.02)


class TestPlotTransformedMany(unittest.TestCase):
    MATRIX = (1.0, 0.0, 0.0, 1.0, 3.0, -2.0)

    @classmethod
    def setUpClass(cls):
        # the merge of the buffers into the GL visuals needs a canvas; a fake one is enough
        from vispy.gloo.context import FakeCanvas
        cls._canvas = FakeCanvas()

    def test_cncjob_with_annotations_is_mapped_without_a_new_plot(self):
        from collections import defaultdict
        from unittest.mock import Mock
        from appGUI.VisPyVisuals import TextCollectionVisual, TextGroup
        from appObjects.CNCJobObject import CNCJobObject

        app = make_app()
        app.preprocessors = defaultdict(Mock)
        job = CNCJobObject('job', app)
        paths = [Polygon([(0, 0), (4, 0), (4, 3), (3.8, 3), (3.8, 0.2), (0, 0.2)]), Polygon([(8, 1), (8.4, 1), (9, 5)])]
        collection = new_collection()
        job.shapes = ShapeGroup(collection)
        job.shapes.add_batch([{'shape': p, 'color': '#FF0000FF', 'face_color': '#00FF00FF'} for p in paths])
        job.mark_full_plot()
        positions = [(0.0, 0.0), (4.0, 3.0), (8.0, 1.0)]
        job.annotation = TextGroup(TextCollectionVisual())
        job.annotation.set(text=['1', '2', '3'], pos=list(positions))
        job.annotations_dict = {0.2: {'pos': list(positions), 'text': ['1', '2', '3']}}
        job.plot = Mock()

        self.assertTrue(job.plot_transformed(self.MATRIX))
        job.plot.assert_not_called()

        ref = new_collection()
        ref.add_batch([{'shape': to_affine(self.MATRIX, p), 'color': '#FF0000FF', 'face_color': '#00FF00FF'}
                       for p in paths])
        for k, rk in zip(sorted(collection.data), sorted(ref.data)):
            np.testing.assert_allclose(sorted_pts(collection.data[k]['mesh_vertices']),
                                       sorted_pts(ref.data[rk]['mesh_vertices']), atol=2e-3)
        want = [(x + 3.0, y - 2.0) for x, y in positions]
        np.testing.assert_allclose(job.annotation._collection.data[0]['pos'], want)
        np.testing.assert_allclose(job.annotations_dict[0.2]['pos'], want)


# ======================================================================
# exclusion zones drawn by their object
# ======================================================================
ZONE_PLOT_OPTS = {"global_graphic_engine_3d_no_mp": True, "global_backface_culling": True}


@pytest.mark.parametrize('engine', [None, '2D'])
def test_settings_migration(tmp_path, engine):
    payload = {'global_graphic_engine_3d_no_mp': True, 'unrelated_setting': {'value': 7}}
    if engine is not None:
        payload['global_graphic_engine'] = engine
    filename = tmp_path / 'settings.FlatConfig'
    filename.write_text(json.dumps(payload))
    inform = MagicMock()
    defaults = AppDefaults(beta=False)
    defaults.load(str(filename), inform)
    options = AppOptions(version='test', baseline=payload)
    for snapshot in (AppDefaults.factory_defaults, defaults.defaults, defaults.current_defaults,
                     options.baseline, options.options, options.current_options):
        assert 'global_graphic_engine' not in snapshot
    options.load(str(filename), inform, baseline=payload)
    for snapshot in (defaults.defaults, defaults.current_defaults, options.baseline,
                     options.options, options.current_options):
        assert 'global_graphic_engine' not in snapshot
        assert snapshot['global_graphic_engine_3d_no_mp'] is True
        assert snapshot['unrelated_setting'] == {'value': 7}
    assert ('global_graphic_engine' in payload) is (engine is not None)
    options.load(str(filename), inform)
    assert 'global_graphic_engine' not in options.current_options
    assert 'global_graphic_engine' not in AppOptions(version='test').baseline


@pytest.fixture
def zone_gerber():
    from vispy.gloo.context import FakeCanvas
    from shapely.geometry import box
    from appGUI.VisPyVisuals import ShapeCollectionVisual, ShapeGroup
    from tests.helpers_objects import make_app, make_gerber
    canvas = FakeCanvas()  # noqa: F841  gloo needs a current canvas
    app = make_app()
    collection = ShapeCollectionVisual(linewidth=1, layers=3, pool=None, fcoptions=ZONE_PLOT_OPTS)
    app.plotcanvas.new_shape_group.side_effect = lambda *a, **k: ShapeGroup(collection)
    obj = make_gerber(app)
    obj.obj_options['plot'] = True
    obj.exclusion_zones = {'ncc': [box(1, 1, 2, 2), box(5, 5, 7, 6)]}
    obj.collection = collection
    return obj


def _zones_drawn(obj):
    """[(visible, bounds of the drawn outline)] of the zone shapes of the object."""
    data = obj.zone_shapes._collection.data
    return [(data[k]['visible'], tuple(np.asarray(data[k]['line_pts']).min(axis=0)[:2].round(6)) +
             tuple(np.asarray(data[k]['line_pts']).max(axis=0)[:2].round(6))) for k in obj.zone_shapes._indexes]


def _plot(obj):
    obj.plot(color='#112233FF', face_color='#44556677')


def test_zones_of_a_source_are_drawn_only_while_the_panel_is_open(zone_gerber):
    obj = zone_gerber
    _plot(obj)
    assert _zones_drawn(obj) == []
    obj.set_zones_panel_open('ncc')
    assert [b for _v, b in _zones_drawn(obj)] == [(1, 1, 2, 2), (5, 5, 7, 6)]
    _plot(obj)                                  # a replot keeps them (and does not double them)
    assert len(_zones_drawn(obj)) == 2
    obj.set_zones_panel_open(False)
    assert _zones_drawn(obj) == []


def test_zones_of_an_output_follow_the_plot_option_and_the_visibility(zone_gerber):
    from appObjects.AppObjectTemplate import FlatCAMObj
    obj = zone_gerber
    obj.zones_always_drawn = True
    obj.obj_options['plot'] = False
    _plot(obj)
    assert _zones_drawn(obj) == []
    obj.obj_options['plot'] = True
    _plot(obj)
    assert len(_zones_drawn(obj)) == 2

    assert obj.show_plotted_shapes(False)
    assert _zones_drawn(obj) == []
    assert obj.show_plotted_shapes(True)
    assert len(_zones_drawn(obj)) == 2

    FlatCAMObj.visible.fset(obj, False, False)  # the visible setter, not threaded
    assert _zones_drawn(obj) == []
    FlatCAMObj.visible.fset(obj, True, False)
    assert len(_zones_drawn(obj)) == 2 and all(v for v, _b in _zones_drawn(obj))


def test_zones_are_drawn_where_the_object_moved_and_leave_with_the_object(zone_gerber):
    obj = zone_gerber
    obj.zones_always_drawn = True
    _plot(obj)
    obj.offset((3.0, -1.0))
    assert obj.plot_transformed((1.0, 0.0, 0.0, 1.0, 3.0, -1.0))
    assert [b for _v, b in _zones_drawn(obj)] == [(4, 0, 5, 1), (8, 4, 10, 5)]
    obj.clear()                                 # the delete / project close path
    assert _zones_drawn(obj) == []
    obj.deleted = True
    obj.plot_zones()
    assert _zones_drawn(obj) == []


def test_zones_can_be_plotted_from_a_worker_thread(zone_gerber):
    import threading
    obj = zone_gerber
    obj.zones_always_drawn = True
    worker = threading.Thread(target=lambda: _plot(obj))
    worker.start()
    worker.join(10)
    assert len(_zones_drawn(obj)) == 2


@pytest.mark.parametrize('blocking', [True, False])
def test_fit_view_uses_the_bounds_of_a_pending_deferred_redraw(blocking):
    # Move to Origin fits the view after a threaded move: the deferred redraw of the moved shapes is still pending.
    import threading
    from appGUI.PlotCanvas import PlotCanvas

    class Collection:
        def __init__(self):
            self.update_lock = threading.Lock()
            self.box = ((50.0, 150.0), (50.0, 150.0))

        def flush(self):
            assert not self.update_lock.locked()
            self.box = ((0.0, 100.0), (0.0, 100.0))

        def bounds(self, axis):
            return self.box[axis]

        def lock_updates(self):
            self.update_lock.acquire()

        def unlock_updates(self):
            self.update_lock.release()

    canvas = SimpleNamespace(shape_collection=Collection(), view=SimpleNamespace(camera=SimpleNamespace(rect=None)))
    PlotCanvas.fit_view(canvas, blocking=blocking)
    rect = canvas.view.camera.rect
    assert (rect.left, rect.bottom, rect.right, rect.top) == pytest.approx((-2.0, -2.0, 102.0, 102.0))
    assert not canvas.shape_collection.update_lock.locked()


@pytest.mark.parametrize('anchor_x,anchor_y', [('center', 'center'), ('left', 'top'), ('right', 'bottom')])
def test_label_layout_matches_the_vispy_layout(monkeypatch, anchor_x, anchor_y):
    # The CNCJob path numbers are laid out for all the labels at once (VisPy lays out one label at a time: 1.3 s for
    # 20000 labels). The glyph quads must stay the same, with the kerning and the anchors.
    import vispy.visuals.text.text as vispy_text
    import appGUI.VisPyVisuals as VV
    rng = np.random.default_rng(3)
    chars = '0123456789AVTo-ÅÉÑŐjgpqy '

    class Font:
        ratio, slop = 2.0, 1.5

        def __init__(self):
            self.glyphs = {c: {'offset': tuple(rng.uniform(-3, 12, 2)), 'size': tuple(rng.uniform(1, 14, 2)),
                               'texcoords': tuple(rng.random(4)), 'advance': float(rng.uniform(4, 16)),
                               'kerning': {p: float(rng.uniform(-2, 1)) for p in 'AVTo1'}} for c in chars}

        def __getitem__(self, char):
            return self.glyphs[char]

    canvas = SimpleNamespace(context=SimpleNamespace(flush_commands=lambda: None, get_viewport=lambda: None))
    monkeypatch.setattr(vispy_text.context, 'get_current_canvas', lambda: canvas)
    font = Font()
    # characters above and below the reference characters of the vertical alignment
    font.glyphs['-'].update(offset=(1.0, -30.0), size=(4.0, 6.0))
    font.glyphs['V'].update(offset=(1.0, 40.0), size=(9.0, 12.0))
    labels = ['1', '42', '', 'AVTo', 'To-1', '1234567890', 'gjy', 'V'] + [str(i) for i in range(95, 130)]
    expected = np.concatenate([vispy_text._text_to_vbo(t, font, anchor_x, anchor_y, 7.0, 1.2) for t in labels])
    got = VV._labels_to_vbo(labels, font, anchor_x, anchor_y, 7.0)
    np.testing.assert_allclose(got['a_position'], expected['a_position'], rtol=1e-5, atol=1e-5)
    np.testing.assert_array_equal(got['a_texcoord'], expected['a_texcoord'])
    # a label with a line break keeps the VisPy layout
    assert VV._labels_to_vbo(['1\n2'], font, anchor_x, anchor_y, 7.0) is None


@pytest.mark.parametrize('mode,results,expected', [
    ('hardware', [True], 'hardware'),
    ('hardware', [False, True], 'software'),
    ('hardware', [False, False], None),
    ('software', [True], 'software'),
])
def test_graphics_startup_selection(monkeypatch, tmp_path, mode, results, expected):
    from appCommon import GraphicsRuntime as runtime
    monkeypatch.setattr(runtime.os, 'environ', os.environ.copy())
    monkeypatch.setenv('QT_OPENGL', 'unchanged')
    monkeypatch.setattr(runtime.sys, 'platform', 'win32')
    monkeypatch.setattr(runtime, '_cache_key', lambda: 'key')
    monkeypatch.setattr(runtime, '_backend_environment',
                        lambda backend: {'QT_OPENGL': 'desktop' if backend == 'hardware' else 'software'})
    probes = []

    def probe(backend, environment):
        probes.append(backend)
        return results[len(probes) - 1], 'test driver'

    monkeypatch.setattr(runtime, '_probe', probe)
    assert runtime.prepare_graphics(mode, tmp_path, Mock()) is (expected is not None)
    assert probes == (['software'] if mode == 'software' else ['hardware', 'software'][:len(results)])
    if expected:
        assert os.environ['QT_OPENGL'] == ('desktop' if expected == 'hardware' else 'software')
    else:
        assert os.environ['QT_OPENGL'] == 'unchanged'


def test_graphics_cached_software_and_preference_are_respected(monkeypatch, tmp_path):
    from appCommon import GraphicsRuntime as runtime
    monkeypatch.setattr(runtime.os, 'environ', os.environ.copy())
    monkeypatch.setenv('QT_OPENGL', 'unchanged')
    monkeypatch.setattr(runtime.sys, 'platform', 'win32')
    monkeypatch.setattr(runtime, '_cache_path', lambda: tmp_path / 'graphics.json')
    with monkeypatch.context() as context:
        context.setitem(sys.modules, 'winreg',
                        SimpleNamespace(HKEY_LOCAL_MACHINE=0, OpenKey=Mock(side_effect=OSError)))
        context.setenv('SESSIONNAME', 'Console')
        console = runtime._cache_key()
        context.setenv('SESSIONNAME', 'RDP-Tcp#7')
        assert runtime._cache_key() != console
    with monkeypatch.context() as context:
        context.setattr(runtime.sys, 'platform', 'linux')
        context.setattr(runtime.sys, 'frozen', True, raising=False)
        artifact = tmp_path / 'FlatCAM.AppImage'
        artifact.write_bytes(b'original')
        context.setenv('APPIMAGE', str(artifact))
        context.setenv('DISPLAY', ':0')
        keys = []
        for mount in ('/tmp/.mount_first', '/tmp/.mount_second'):
            context.setattr(runtime.sys, 'executable', mount + '/usr/bin/FlatCAM')
            context.setattr(runtime, '__file__', mount + '/lib/appCommon/GraphicsRuntime.py')
            context.setenv('APPDIR', mount)
            context.setenv('QT_PLUGIN_PATH', mount + '/plugins')
            keys.append(runtime._cache_key())
        assert keys[0] == keys[1]
        context.setenv('DISPLAY', ':1')
        assert runtime._cache_key() != keys[1]
        context.setenv('DISPLAY', ':0')
        artifact.write_bytes(b'updated application')
        assert runtime._cache_key() != keys[1]
    with monkeypatch.context() as context:
        # the folder of the program files (drive letter, mount) is not part of the key
        context.setattr(runtime.sys, 'frozen', False, raising=False)
        context.delenv('APPIMAGE', raising=False)
        import shutil
        for folder in ('E', 'F'):
            (tmp_path / folder).mkdir()
        (tmp_path / 'E/app.exe').write_bytes(b'program')
        shutil.copy2(tmp_path / 'E/app.exe', tmp_path / 'E/code.py')
        shutil.copy2(tmp_path / 'E/app.exe', tmp_path / 'F/app.exe')
        shutil.copy2(tmp_path / 'E/app.exe', tmp_path / 'F/code.py')
        by_folder = []
        for folder in ('E', 'F'):
            context.setattr(runtime.sys, 'executable', str(tmp_path / folder / 'app.exe'))
            context.setattr(runtime, '__file__', str(tmp_path / folder / 'code.py'))
            by_folder.append(runtime._cache_key())
        assert by_folder[0] == by_folder[1]
        (tmp_path / 'F/app.exe').write_bytes(b'program, updated')
        assert runtime._cache_key() != by_folder[1]
    machine = ['A']
    monkeypatch.setattr(runtime, '_cache_key', lambda: machine[0])
    monkeypatch.setattr(runtime, '_backend_environment', lambda backend: {'QT_OPENGL': backend})
    clock = iter(range(1, 1000))
    monkeypatch.setattr(runtime, 'time', SimpleNamespace(time=lambda: next(clock)))
    cache = tmp_path / 'lru'
    # alternating machines: one probe each, then both hit
    probes = []
    monkeypatch.setattr(runtime, '_probe', lambda backend, env: (probes.append(backend) or True, 'ok'))
    for name in 'ABAB':
        machine[0] = name
        assert runtime.prepare_graphics('hardware', cache, Mock())
    assert probes == ['hardware', 'hardware']
    # the 9th key drops the least recently used one (A was used last before the 9th)
    for number in range(7):
        machine[0] = 'K%d' % number
        assert runtime.prepare_graphics('hardware', cache, Mock())
    assert len(runtime._read_cache(cache / 'graphics.json')) == 8
    machine[0] = 'A'
    assert runtime.prepare_graphics('hardware', cache, Mock())    # refresh A
    machine[0] = 'K7'
    assert runtime.prepare_graphics('hardware', cache, Mock())
    kept = runtime._read_cache(cache / 'graphics.json')
    assert len(kept) == 8 and 'A:hardware' in kept and 'B:hardware' not in kept
    # invalidate removes only the active entry
    runtime.invalidate_graphics_cache()
    left = runtime._read_cache(cache / 'graphics.json')
    assert len(left) == 7 and 'K7:hardware' not in left
    runtime.invalidate_graphics_cache()
    assert len(runtime._read_cache(cache / 'graphics.json')) == 7
    monkeypatch.setattr(runtime, '_cache_key', lambda: 'machine-driver')
    monkeypatch.setattr(runtime, '_backend_environment', lambda backend: {'QT_OPENGL': backend})
    (tmp_path / 'graphics.json').write_text('[]')
    probes = []
    monkeypatch.setattr(runtime, '_probe', lambda backend, env: (probes.append(backend) or True, 'ok'))
    assert runtime.prepare_graphics('hardware', None, Mock())
    assert runtime.prepare_graphics('software', None, Mock())
    assert probes == ['hardware', 'software']
    probes.clear()
    log = Mock()
    assert runtime.prepare_graphics('software', None, log)
    assert not probes
    assert os.environ['QT_OPENGL'] == 'software'
    assert runtime.prepare_graphics('hardware', None, Mock())
    assert not probes    # both modes keep their own entry
    runtime.invalidate_graphics_cache()
    # a portable copy keeps its own cache file and skips the probe on the next start
    probes.clear()
    portable = tmp_path / 'portable'
    assert runtime.prepare_graphics('hardware', portable, Mock())
    assert runtime.prepare_graphics('hardware', portable, Mock())
    assert probes == ['hardware']
    assert (portable / 'graphics.json').is_file()
    assert set(runtime._read_cache(tmp_path / 'graphics.json')) == {'machine-driver:software'}
    runtime.invalidate_graphics_cache()
    probes.clear()

    def fallback(backend, env):
        probes.append(backend)
        return backend == 'software', 'driver unavailable'

    monkeypatch.setattr(runtime, '_probe', fallback)
    assert runtime.prepare_graphics('hardware', None, Mock())
    assert probes == ['hardware', 'software']
    probes.clear()
    assert runtime.prepare_graphics('hardware', None, log)
    assert not probes
    assert os.environ['QT_OPENGL'] == 'software'
    runtime.invalidate_graphics_cache()
    assert set(runtime._read_cache(tmp_path / 'graphics.json')) == {'machine-driver:software'}


@pytest.mark.parametrize('staged,limit', [(True, '_RENDER_TIMEOUT'), (False, '_IMPORT_TIMEOUT')])
def test_graphics_hung_probe_is_killed_at_stage_limit(monkeypatch, staged, limit):
    from appCommon import GraphicsRuntime as runtime
    monkeypatch.setattr(runtime, limit, 0.2)
    process = Mock()
    process.poll.return_value = None

    def popen(command, **kwargs):
        if staged:
            Path(command[-1] + '.stage').write_text('render')
        return process

    monkeypatch.setattr(runtime.subprocess, 'Popen', popen)
    ok, detail = runtime._probe('hardware', os.environ.copy())
    assert not ok
    process.kill.assert_called_once()


def test_graphics_probe_passes_when_child_crashes_after_good_render(monkeypatch):
    # Xvfb + llvmpipe (AppImage catalog test): the render passed, then Qt/GL teardown crashed the child.
    import json
    from appCommon import GraphicsRuntime as runtime
    process = Mock()
    process.poll.return_value = -11
    process.returncode = -11

    def popen(command, **kwargs):
        Path(command[-1]).write_text(json.dumps({'ok': True, 'detail': 'llvmpipe; fill=5776 outline=636'}))
        return process

    monkeypatch.setattr(runtime.subprocess, 'Popen', popen)
    assert runtime._probe('software', os.environ.copy())[0]


def test_graphics_requires_desktop_context_and_correct_renderer(monkeypatch):
    from appCommon import GraphicsRuntime as runtime
    from appCommon.GraphicsRuntime import _validate_context
    _validate_context('2.1', 'AMD Radeon', False, 'hardware')
    with monkeypatch.context() as context:
        # macOS has no fallback: its software renderer is accepted so the app starts
        context.setattr(runtime.sys, 'platform', 'darwin')
        _validate_context('2.1', 'Apple Software Renderer', False, 'hardware')
    _validate_context('3.0 Mesa', 'llvmpipe', False, 'software')
    for version, renderer, is_es, backend in [
        ('2.0', 'AMD Radeon', False, 'hardware'),
        ('OpenGL ES 3.2', 'AMD Radeon', False, 'hardware'),
        ('3.2', 'AMD Radeon', True, 'hardware'),
        ('3.0 Mesa', 'llvmpipe', False, 'hardware'),
        ('3.0 Mesa', 'softpipe', False, 'hardware'),
        ('4.6', 'AMD Radeon', False, 'software'),
    ]:
        with pytest.raises(RuntimeError):
            _validate_context(version, renderer, is_es, backend)


def test_graphics_frozen_qt_software_dll_fallback(monkeypatch, tmp_path):
    from PyQt6.QtCore import QLibraryInfo
    from appCommon import GraphicsRuntime as runtime
    monkeypatch.setattr(QLibraryInfo, 'path', lambda location: str(tmp_path / 'missing'))
    monkeypatch.setattr(runtime.sys, 'executable', str(tmp_path / 'FlatCAM.exe'))
    dll = tmp_path / 'lib/PyQt6/Qt6/bin/opengl32sw.dll'
    dll.parent.mkdir(parents=True)
    dll.touch()
    assert runtime._software_dll() == str(dll.resolve())
    dll.unlink()
    with pytest.raises(RuntimeError, match='lib.PyQt6.Qt6.bin.opengl32sw.dll'):
        runtime._software_dll()


