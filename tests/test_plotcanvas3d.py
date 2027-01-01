"""Finite 3D workspace and camera interaction checks.

Run: .venv/Scripts/python.exe tests/test_plotcanvas3d.py
"""

import os
import sys
import unittest
from contextlib import ExitStack
from itertools import product
from types import SimpleNamespace
from unittest.mock import patch

if sys.platform != 'win32':
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
from PyQt6 import QtCore, QtWidgets
from vispy import app
from vispy.util import keys
from vispy.scene.node import Node
from vispy.scene.widgets.axis import AxisWidget
from vispy.visuals.axis import AxisVisual
from vispy.visuals.transforms import MatrixTransform
from vispy.visuals.visual import BaseVisual, CompoundVisual

_axis_update_subvisuals = AxisVisual._update_subvisuals
_axis_prepare_draw = AxisVisual._prepare_draw
_matrix_set_ortho = MatrixTransform.set_ortho
# the VisPy versions of the functions that the canvas patches replace around the axes and the camera step
_vispy_axes = ((AxisWidget, '_view_changed', AxisWidget._view_changed),
               (AxisVisual, 'domain', AxisVisual.__dict__['domain']),
               (Node, 'update', Node.update), (BaseVisual, 'update', BaseVisual.update),
               (BaseVisual, '_transform_changed', BaseVisual._transform_changed),
               (CompoundVisual, '_transform_changed', CompoundVisual._transform_changed))

app.use_app('pyqt6')

from appGUI.PlotCanvas3d import PlotCanvas3d
from appGUI.PlotCanvas import PlotCanvas


def grid_line_groups(image):
    """Count the vertical grid-line groups of a rendered frame (columns away from the background)."""
    bg = np.median(image.reshape(-1, 3), axis=0)
    diff = np.max(np.abs(image.astype(float) - bg), axis=2)
    col_strength = (diff > 10).sum(axis=0)
    margin = int(image.shape[1] * 0.05)
    view_cols = np.where(col_strength[margin:-margin] > (image.shape[0] * 0.20))[0] + margin
    groups = []
    for v in view_cols:
        v = int(v)
        if not groups or v != groups[-1][-1] + 1:
            groups.append([v])
        else:
            groups[-1].append(v)
    return groups


def has_color(img, cx, cy, pred, radius=2):
    """True when a pixel within radius of (cx, cy) satisfies pred."""
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            row = int(round(cy)) + dy
            col = int(round(cx)) + dx
            if 0 <= row < img.shape[0] and 0 <= col < img.shape[1] and pred(img[row, col]):
                return True
    return False


class CanvasApp(QtCore.QObject):
    inform = QtCore.pyqtSignal(str, bool)

    def __init__(self, units='MM', custom_cursor=True):
        super().__init__()
        self.ui = QtWidgets.QWidget()
        self.ui.axis_status_label = QtWidgets.QLabel()
        self.pool = None
        self.app_units = units
        self.defaults = {}
        self.log = __import__('logging').getLogger('test')
        self.options = {
            'global_cursor_color_enabled': custom_cursor,
            'global_cursor_color': '#FF0000',
        }


class TestPlotCanvas3d(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from appGUI.VisPyPatches import apply_patches
        apply_patches()
        cls.qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_plot_shapes_survive_detach_and_reattach(self):
        from shapely.geometry import Polygon
        from appGUI.GUIElements import FCDetachableTab
        from appGUI.VisPyVisuals import ShapeCollection

        for canvas_type, title in ((PlotCanvas, 'Plot Area'), (PlotCanvas3d, 'Plot 3D Area')):
            with self.subTest(title=title):
                fcapp = CanvasApp()
                fcapp.options['global_axis_color'] = '#FF0000'
                fcapp.cursor_color_3D = '#FF0000'
                tabs = FCDetachableTab()
                self.addCleanup(tabs.deleteLater)
                self.addCleanup(tabs.close)
                layout = QtWidgets.QVBoxLayout(fcapp.ui)
                if canvas_type is PlotCanvas:
                    canvas = canvas_type(fcapp)
                    layout.addWidget(canvas.native)
                    canvas.view.camera.rect = (0, 0, 400, 400)
                else:
                    canvas = canvas_type(layout, fcapp)
                self.addCleanup(canvas.close)
                self.addCleanup(tabs.closeDetachedTabs)
                tabs.addTab(fcapp.ui, title)
                tabs.resize(800, 600)
                tabs.show()
                self.qapp.processEvents()
                shapes = ShapeCollection(parent=canvas.view.scene)

                def blue_pixels():
                    image = canvas.render()[:, :, :3].astype(int)
                    return np.count_nonzero((image[:, :, 2] - image[:, :, 0] > 150) &
                                            (image[:, :, 2] - image[:, :, 1] > 150))

                shapes.add(shape=Polygon([(50, 50), (150, 50), (150, 150), (50, 150)]),
                           color='blue', face_color='blue', update=True)
                self.assertGreater(blue_pixels(), 100)
                tabs.detachTab(tabs.indexOf(fcapp.ui), QtCore.QPoint(100, 100))
                self.qapp.processEvents()
                self.assertGreater(blue_pixels(), 100, 'Existing shapes disappeared after detaching')
                shapes.clear(update=True)
                self.assertEqual(blue_pixels(), 0)
                shapes.add(shape=Polygon([(200, 200), (300, 200), (300, 300), (200, 300)]),
                           color='blue', face_color='blue', update=True)
                self.assertGreater(blue_pixels(), 100, 'New shapes did not render in detached window')
                tabs.closeDetachedTabs()
                self.qapp.processEvents()
                self.assertGreater(blue_pixels(), 100, 'Shapes disappeared after reattaching')

    def make_canvas(self, units='MM', custom_cursor=True, camera_reference=None):
        fcapp = CanvasApp(units, custom_cursor)
        layout = QtWidgets.QVBoxLayout(fcapp.ui)
        options = {} if camera_reference is None else {'camera_reference': camera_reference}
        canvas = PlotCanvas3d(layout, fcapp, **options)
        self.addCleanup(fcapp.ui.deleteLater)
        self.addCleanup(canvas.close)
        canvas.size = (800, 600)
        canvas.central_widget.size = (800, 600)
        canvas.view.size = (800, 600)
        canvas.fit_view()
        return canvas

    @staticmethod
    def mouse_event(kind, pos=(400, 300), start=None, buttons=(), delta=(0, 0), modifiers=()):
        pos = np.array(pos, dtype=float)
        press = None if start is None else SimpleNamespace(pos=np.array(start, dtype=float))
        mouse = SimpleNamespace(pos=pos, press_event=press, modifiers=modifiers)
        return SimpleNamespace(
            type=kind, pos=pos, mouse_event=mouse, press_event=press,
            buttons=buttons, delta=delta, handled=False,
        )

    def make_2d_canvas(self):
        from appGUI.VisPyCanvas import VisPyCanvas

        canvas = VisPyCanvas()
        self.addCleanup(canvas.close)
        canvas.size = (800, 600)
        canvas.view.camera.aspect = 1
        canvas.view.camera.rect = (0, 0, 400, 300)
        canvas.render()
        return canvas

    def mouse_event_2d(self, kind, pos=(110, 105), last=(100, 100), button=2,
                       start=(100, 100), modifiers=(), delta=(0, 0)):
        event = self.mouse_event(kind, pos=pos, start=start, modifiers=modifiers,
                                 delta=np.array(delta, dtype=float))
        event.button = button
        event.last_event = SimpleNamespace(pos=np.array(last, dtype=float))
        return event

    def test_2d_rapid_pan_moves_keep_every_displacement_for_configured_buttons(self):
        canvas = self.make_2d_canvas()
        camera = canvas.view.camera
        for button in (1, 2, 3):
            with self.subTest(button=button):
                camera.interactive = True
                camera.rect = (0, 0, 400, 300)
                camera.pan_button_setting = str(button)
                point = (150, 150, 0, 1)
                before = camera._scene_transform.map(point)[:2]
                size = camera.rect.size
                with patch('appGUI.VisPyCanvas.time.time', return_value=1.0) as clock:
                    camera.viewbox_mouse_event(self.mouse_event_2d('mouse_press', button=button))
                    for step in range(1, 7):
                        clock.return_value = 1.0 + step * 0.001
                        camera.viewbox_mouse_event(self.mouse_event_2d(
                            'mouse_move', pos=(100 + step * 10, 100 + step * 5),
                            last=(90 + step * 10, 95 + step * 5), button=button
                        ))
                        camera.flush_pan()
                        after = camera._scene_transform.map(point)[:2]
                        np.testing.assert_allclose(after - before, (step * 10, step * 5), atol=1e-5)
                        np.testing.assert_allclose(camera.rect.size, size)
                    for handled, interactive in ((True, True), (False, False)):
                        camera.interactive = interactive
                        event = self.mouse_event_2d('mouse_move', button=button)
                        event.handled = handled
                        camera.viewbox_mouse_event(event)
                        camera.flush_pan()
                        np.testing.assert_allclose(camera._scene_transform.map(point)[:2], after)

    def test_2d_fast_pan_ends_at_the_cursor_and_wheel_zoom_uses_the_flushed_view(self):
        canvas = self.make_2d_canvas()
        camera = canvas.view.camera
        point = (150, 150, 0, 1)
        before = camera._scene_transform.map(point)[:2]
        with patch('appGUI.VisPyCanvas.time.time', return_value=1.0) as clock:
            camera.viewbox_mouse_event(self.mouse_event_2d('mouse_press'))
            for step in range(1, 41):  # many moves, no draw between them
                camera.viewbox_mouse_event(self.mouse_event_2d(
                    'mouse_move', pos=(100 + step * 3, 100 + step * 2), last=(97 + step * 3, 98 + step * 2)))
            clock.return_value = 1.1
            camera.viewbox_mouse_event(self.mouse_event_2d('mouse_release', pos=(220, 180)))
            np.testing.assert_allclose(camera._scene_transform.map(point)[:2] - before, (120, 80), atol=1e-4)

            # a second pan, then a wheel zoom before any draw; compared with the same input flushed after every move
            reference = self.make_2d_canvas().view.camera
            reference.viewbox_mouse_event(self.mouse_event_2d('mouse_press'))
            for step in range(1, 41):
                reference.viewbox_mouse_event(self.mouse_event_2d(
                    'mouse_move', pos=(100 + step * 3, 100 + step * 2), last=(97 + step * 3, 98 + step * 2)))
                reference.flush_pan()
            reference.viewbox_mouse_event(self.mouse_event_2d('mouse_release', pos=(220, 180)))
            clock.return_value = 1.2
            camera.viewbox_mouse_event(self.mouse_event_2d('mouse_press'))
            reference.viewbox_mouse_event(self.mouse_event_2d('mouse_press'))
            for step in range(41, 61):
                move = self.mouse_event_2d(
                    'mouse_move', pos=(100 + step * 3, 100 + step * 2), last=(97 + step * 3, 98 + step * 2))
                camera.viewbox_mouse_event(move)
                reference.viewbox_mouse_event(self.mouse_event_2d(
                    'mouse_move', pos=(100 + step * 3, 100 + step * 2), last=(97 + step * 3, 98 + step * 2)))
                reference.flush_pan()
            clock.return_value = 1.3
            for cam in (camera, reference):
                cam.viewbox_mouse_event(self.mouse_event_2d('mouse_wheel', pos=(400, 300), delta=(0, 1)))
            np.testing.assert_allclose(
                camera._scene_transform.map(point)[:2], reference._scene_transform.map(point)[:2], atol=1e-4)


    def test_fit_toolpath_bounds_with_canvas_padding(self):
        canvas = self.make_canvas()
        points = np.array(list(product((1000, 1020), (2000, 2010), (-3, 7))))
        canvas.view.camera.set_view('iso')
        canvas.fit_view(points=points, margin=0.1)
        projected = canvas.view.camera._scene_transform.map(points)
        screen = projected[:, :2] / projected[:, 3:]
        width, height = canvas.view.size
        self.assertGreaterEqual(screen[:, 0].min(), width * 0.1 - 1e-3)
        self.assertLessEqual(screen[:, 0].max(), width * 0.9 + 1e-3)
        self.assertGreaterEqual(screen[:, 1].min(), height * 0.1 - 1e-3)
        self.assertLessEqual(screen[:, 1].max(), height * 0.9 + 1e-3)
        self.assertTrue(np.any(np.isclose(np.ptp(screen, axis=0), (width * 0.8, height * 0.8))))

    def test_pan_zoom_resize_and_axis_styles_match_vispy_rendering(self):
        from vispy import scene

        def frames(canvas_type):
            fcapp = CanvasApp()
            fcapp.cursor_color_3D = '#FF0000'
            fcapp.options['global_axis_color'] = '#808080FF'
            layout = QtWidgets.QVBoxLayout(fcapp.ui)
            canvas = canvas_type(fcapp) if canvas_type is PlotCanvas else canvas_type(layout, fcapp)
            try:
                canvas.size = (800, 600)
                canvas.central_widget.size = canvas.size
                camera = canvas.view.camera
                if canvas_type is PlotCanvas:
                    camera.rect = (0, 0, 400, 400)
                scene.visuals.Line(pos=np.array([(20, 30, 0), (300, 200, 10), (150, 250, 0)]),
                                   color='#4070D0A0', antialias=True, parent=canvas.view.scene)
                images, mapped = [], []
                for step in range(12):
                    camera.center = tuple(np.array(camera.center) + (0.2 if step < 2 else 35, 0.1, 0))
                    if step == 2:
                        camera.zoom(0.45)
                    elif step == 3:
                        canvas.size = (900, 650)
                        canvas.central_widget.size = canvas.size
                    elif step == 4:
                        if canvas_type is PlotCanvas3d:
                            camera.set_view('iso')
                        for axis in (canvas.xaxis, canvas.yaxis):
                            axis = getattr(axis, 'axis', axis)
                            axis.axis_label = 'Distance (mm)'
                            axis.tick_font_size = 14
                            axis.axis_font_size = 16
                            axis.text_color = '#C04080'
                            axis.tick_direction = (1, -1)
                    elif step == 5:
                        canvas.xaxis.visible = False
                    elif step == 6:
                        canvas.xaxis.visible = True
                    elif step == 7:
                        for axis in (canvas.xaxis, canvas.yaxis):
                            axis = getattr(axis, 'axis', axis)
                            axis.tick_font_size = 10
                            axis.axis_font_size = 12
                            axis.text_color = '#208050'
                            axis.axis_width = 2
                            axis.tick_width = 1
                    elif step == 8:
                        axis = getattr(canvas.xaxis, 'axis', canvas.xaxis)
                        axis.axis_label = 'Changed distance'
                    elif canvas_type is PlotCanvas3d:
                        if step == 9:
                            canvas.view_cube.rotation_requested.emit(0.1, 0.15)
                        else:
                            camera.fov = 35 if step == 10 else 0
                    images.append(canvas.render())
                    transform = canvas.view.scene.transform
                    points = np.array([(20, 30, 0, 1), (300, 200, 10, 1)])
                    projected = transform.map(points)
                    inverse = transform.imap(projected)
                    mapped.append((projected, inverse))
                    # Perspective depth precision is checked against VisPy below, not an ideal inverse.
                    if canvas_type is PlotCanvas or camera.fov == 0:
                        np.testing.assert_allclose(inverse, points, atol=1e-5)
                return images, mapped
            finally:
                canvas.close()
                fcapp.ui.deleteLater()

        for canvas_type in (PlotCanvas, PlotCanvas3d):
            with self.subTest(canvas=canvas_type.__name__):
                actual_images, actual_mapped = frames(canvas_type)
                with ExitStack() as stack:
                    for owner, name, original in _vispy_axes:
                        stack.enter_context(patch.object(owner, name, original))
                    stack.enter_context(patch.object(AxisVisual, '_update_subvisuals', _axis_update_subvisuals))
                    stack.enter_context(patch.object(AxisVisual, '_prepare_draw', _axis_prepare_draw))
                    stack.enter_context(patch.object(MatrixTransform, 'set_ortho', _matrix_set_ortho))
                    expected_images, expected_mapped = frames(canvas_type)
                for actual, expected in zip(actual_images, expected_images):
                    np.testing.assert_array_equal(actual, expected)
                np.testing.assert_array_equal(actual_mapped, expected_mapped)


    def test_rectangular_grid_updates_both_axes_and_fits(self):
        for units, scale in (('MM', 1), ('IN', 1 / 25.4)):
            with self.subTest(units=units):
                canvas = self.make_canvas(units=units)
                canvas.set_grid_size(300, 150)
                np.testing.assert_allclose(canvas.get_grid_size(), (300, 150))
                np.testing.assert_allclose(canvas.grid.grid_bounds, (0, 300 * scale, 0, 150 * scale))
                np.testing.assert_allclose(canvas.workspace_line.bounds(0), (0, 300 * scale))
                np.testing.assert_allclose(canvas.workspace_line.bounds(1), (0, 150 * scale))
                np.testing.assert_allclose(canvas.xaxis.domain, (0, 300 * scale))
                np.testing.assert_allclose(canvas.yaxis.domain, (0, 150 * scale))
                points = canvas.view.camera._scene_transform.map(np.array([
                    (0, 0, 0), (300 * scale, 0, 0), (0, 150 * scale, 0), (300 * scale, 150 * scale, 0)
                ]))
                screen = points[:, :2] / points[:, 3:]
                self.assertGreaterEqual(screen[:, 0].min(), canvas.axis_padding - 1e-3)
                self.assertGreaterEqual(screen[:, 1].min(), 20 - 1e-3)
                self.assertLessEqual(screen[:, 0].max(), 800 - 20 + 1e-3)
                self.assertLessEqual(screen[:, 1].max(), 600 - canvas.axis_padding + 1e-3)
                canvas.set_grid_size(250)
                np.testing.assert_allclose(canvas.get_grid_size(), (250, 250))

    def test_3d_pan_tracks_pointer_across_viewport_shapes(self):
        for size in ((800, 600), (600, 800), (600, 600)):
            with self.subTest(size=size):
                canvas = self.make_canvas()
                canvas.size = size
                canvas.central_widget.size = size
                canvas.view.size = size
                camera = canvas.view.camera
                camera.set_view('iso')
                canvas.fit_view()
                point = (150, 150, 0, 1)
                for start in ((100, 100), (250, 200)):
                    before = camera._scene_transform.map(point)
                    before = before[:2] / before[3]
                    camera.viewbox_mouse_event(self.mouse_event('mouse_press', start))
                    for dx, dy in ((30, 15), (60, 30)):
                        end = (start[0] + dx, start[1] + dy)
                        camera.viewbox_mouse_event(self.mouse_event('mouse_move', end, start, (2,)))
                        after = camera._scene_transform.map(point)
                        np.testing.assert_allclose(after[:2] / after[3] - before, (dx, dy), atol=1e-4)
                    camera.viewbox_mouse_event(self.mouse_event('mouse_release', end))

    def test_3d_context_menu_opens_only_for_a_press_that_did_not_pan(self):
        canvas = self.make_canvas()
        camera = canvas.view.camera
        for move, menu in ((5, False), (2, True), (0, True)):
            with self.subTest(move=move), patch.object(canvas, 'show_context_menu') as popup:
                start = (100, 100)
                end = (100 + move, 100)
                camera.viewbox_mouse_event(self.mouse_event('mouse_press', start))
                if move:
                    camera.viewbox_mouse_event(self.mouse_event('mouse_move', end, start, (2,)))
                release = self.mouse_event_2d('mouse_release', pos=end, start=start)
                release.drag_events = lambda: []
                canvas.on_mouse_release(release)
                self.assertEqual(popup.called, menu)

    def test_wheel_matches_2d_and_keeps_the_cursor_anchor(self):
        canvas = self.make_canvas()
        camera = canvas.view.camera
        scale = camera.scale_factor
        center = camera.center
        point = np.array((250, 150, 0, 1), dtype=float)
        projected = camera._scene_transform.map(point)
        pos = projected[:2] / projected[3]
        event = self.mouse_event('mouse_wheel', pos=pos, delta=(0, 1))
        camera.viewbox_mouse_event(event)
        self.assertAlmostEqual(camera.scale_factor / scale, (1 + camera.zoom_factor) ** -30)
        after = camera._scene_transform.map(point)
        np.testing.assert_allclose(after[:2] / after[3], pos, atol=1e-5)
        self.assertTrue(event.handled)
        camera.viewbox_mouse_event(self.mouse_event('mouse_wheel', pos=pos, delta=(0, -1)))
        self.assertAlmostEqual(camera.scale_factor, scale)
        np.testing.assert_allclose(camera.center, center, atol=1e-5)
        # the fine zoom key (factory Alt+Wheel) makes the wheel step 10 times finer; some platforms send the Alt
        # wheel as a horizontal delta; another modifier does not zoom
        from appGUI import shortcuts
        registry = shortcuts.registry()
        self.addCleanup(registry.reset, 'app.fine_zoom')
        for key, mods, other in (('Alt+Wheel', (keys.ALT,), (keys.SHIFT,)),
                                 ('Ctrl+Shift+Wheel', (keys.CONTROL, keys.SHIFT), (keys.ALT,))):
            registry.set_key('app.fine_zoom', key)
            for delta in ((0, 1), (1, 0)):
                camera.viewbox_mouse_event(self.mouse_event('mouse_wheel', pos=pos, delta=delta, modifiers=mods))
                self.assertAlmostEqual(camera.scale_factor / scale, (1 + camera.zoom_factor) ** -3)
                after = camera._scene_transform.map(point)
                np.testing.assert_allclose(after[:2] / after[3], pos, atol=1e-5)
                camera.viewbox_mouse_event(self.mouse_event('mouse_wheel', pos=pos, delta=(0, -1), modifiers=mods))
                self.assertAlmostEqual(camera.scale_factor, scale)
            camera.viewbox_mouse_event(self.mouse_event('mouse_wheel', pos=pos, delta=(0, 1), modifiers=other))
            self.assertAlmostEqual(camera.scale_factor, scale)

    def test_2d_wheel_zoom_and_the_fine_zoom_key(self):
        from appGUI import shortcuts
        registry = shortcuts.registry()
        self.addCleanup(registry.reset, 'app.fine_zoom')
        camera = self.make_2d_canvas().view.camera
        width = camera.rect.width

        def wheel(t, delta, mods=()):
            with patch('appGUI.VisPyCanvas.time.time', return_value=t):
                camera.viewbox_mouse_event(self.mouse_event_2d('mouse_wheel', pos=(200, 150), delta=delta,
                                                               modifiers=mods))

        wheel(10.0, (0, 1))
        self.assertAlmostEqual(camera.rect.width / width, (1 + camera.zoom_factor) ** -30)
        wheel(10.1, (0, -1))
        self.assertAlmostEqual(camera.rect.width, width)
        for t, (key, mods, other) in enumerate((('Alt+Wheel', (keys.ALT,), (keys.SHIFT,)),
                                               ('Ctrl+Alt+Wheel', (keys.CONTROL, keys.ALT), (keys.ALT,)))):
            registry.set_key('app.fine_zoom', key)
            for step, delta in enumerate(((0, 1), (1, 0))):
                wheel(20.0 + t + step * 0.2, delta, mods)
                self.assertAlmostEqual(camera.rect.width / width, (1 + camera.zoom_factor) ** -3)
                wheel(20.1 + t + step * 0.2, (0, -1), mods)
                self.assertAlmostEqual(camera.rect.width, width)
            wheel(20.5 + t, (0, 1), other)
            self.assertAlmostEqual(camera.rect.width, width)


    def test_drag_tilts_in_screen_direction_from_any_start(self):
        canvas = self.make_canvas(camera_reference='lmb')
        camera = canvas.view.camera
        initial = camera.get_state()
        points = np.array([(200, 200, 0, 1), (200, 200, 40, 1)])
        for start in ((100, 100), (400, 300), (700, 500)):
            for dx, dy in ((-40, 0), (40, 0), (0, -40), (0, 40)):
                with self.subTest(start=start, delta=(dx, dy)):
                    camera.set_state(initial)
                    camera.viewbox_mouse_event(self.mouse_event('mouse_release'))
                    camera.viewbox_mouse_event(self.mouse_event(
                        'mouse_move', (start[0] + dx, start[1] + dy), start, (1,)
                    ))
                    projected = camera._scene_transform.map(points)
                    normal = projected[1, :2] / projected[1, 3] - projected[0, :2] / projected[0, 3]
                    self.assertGreater(np.dot(normal, (dx, dy)), 0)
                    self.assertAlmostEqual(normal[1 if dx else 0], 0, places=5)

    def test_trackball_tumbles_and_rolls_without_moving_the_pivot(self):
        canvas = self.make_canvas()
        camera = canvas.view.camera
        camera.set_view('top')
        canvas.content_bounds = ((0, 0, 0), (250, 250, 4))
        camera.center = np.array(camera.center) + (40, -20, 0)
        pivot = np.r_[canvas.geometry_center(), 1]
        points = np.array([pivot, pivot + (10, 0, 0, 0), pivot + (0, 0, 10, 0)])
        initial = camera.get_state()
        for start, end, roll in (((400, 300), (440, 300), False),
                                 ((760, 300), (650, 560), True)):
            with self.subTest(roll=roll):
                if roll:
                    canvas.camera_reference = 'lmb'
                    canvas.camera_reference = 'center_rotate'
                camera.set_state(initial)
                camera.viewbox_mouse_event(self.mouse_event('mouse_release'))
                projected = camera._scene_transform.map(points)
                before = projected[:, :2] / projected[:, 3:]
                camera.viewbox_mouse_event(self.mouse_event('mouse_move', end, start, (1,)))
                projected = camera._scene_transform.map(points)
                after = projected[:, :2] / projected[:, 3:]
                np.testing.assert_allclose(after[0], before[0], atol=1e-5)
                if roll:
                    self.assertGreater(abs(after[1, 1] - after[0, 1]), 1)
                    np.testing.assert_allclose(after[2], after[0], atol=1e-5)
                else:
                    self.assertGreater(np.linalg.norm(after[2] - after[0]), 1)
                camera.viewbox_mouse_event(self.mouse_event('mouse_move', start, start, (1,)))
                projected = camera._scene_transform.map(points)
                np.testing.assert_allclose(projected[:, :2] / projected[:, 3:], before, atol=1e-5)
                if roll:
                    canvas.camera_reference = 'center'
                    camera.set_state(initial)
                    camera.viewbox_mouse_event(self.mouse_event('mouse_move', end, start, (1,)))
                    projected = camera._scene_transform.map(points)
                    screen = projected[:, :2] / projected[:, 3:]
                    self.assertGreater(np.linalg.norm(screen[2] - screen[0]), 1)


    def test_center_reference_rotates_about_loaded_object_bounds_and_can_change(self):
        canvas = self.make_canvas(camera_reference='center')
        camera = canvas.view.camera
        bounds = [1000, 2000, 1200, 2100]
        canvas.fcapp.collection = SimpleNamespace(get_bounds=lambda: bounds)
        canvas.content_bounds = ((1000, 2000, -2), (1020, 2010, 4))
        camera.set_view('iso')
        canvas.fit_view()
        camera.center = np.array(camera.center) + (40, -20, 0)
        for reference in ('center', 'center_rotate', 'lmb', 'center'):
            with self.subTest(reference=reference):
                canvas.camera_reference = reference
                pivot = np.array(((bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2, 1, 1))
                before = camera._scene_transform.map(pivot)
                camera.viewbox_mouse_event(self.mouse_event('mouse_move', (160, 140), (100, 100), (1,)))
                after = camera._scene_transform.map(pivot)
                before, after = before[:2] / before[3], after[:2] / after[3]
                if reference != 'lmb':
                    np.testing.assert_allclose(after, before, atol=1e-5)
                    canvas.view_cube.rotation_requested.emit(0.1, 0.15)
                    after = camera._scene_transform.map(pivot)
                    np.testing.assert_allclose(after[:2] / after[3], before, atol=1e-5)
                else:
                    self.assertGreater(np.linalg.norm(after - before), 1)
                camera.viewbox_mouse_event(self.mouse_event('mouse_release'))
                bounds[2] += 100
        canvas.content_bounds = None
        camera.center = np.array(camera.center) + (0, 0, 99)
        pivot = ((bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2, 0, 1)
        before = camera._scene_transform.map(pivot)
        camera.viewbox_mouse_event(self.mouse_event('mouse_move', (160, 140), (100, 100), (1,)))
        after = camera._scene_transform.map(pivot)
        np.testing.assert_allclose(after[:2] / after[3], before[:2] / before[3], atol=1e-5)

    def test_2d_defaults_keep_the_1p0_canvas_look(self):
        """With every new option at its factory default the 2D canvas keeps the 1.0 appearance (S10)."""
        s = QtCore.QSettings("Open Source", "FlatCAM_EVO")
        old_theme, old_dark = s.value('theme', None), s.value('dark_canvas', None)
        s.setValue('theme', 'dark')
        s.setValue('dark_canvas', True)
        s.sync()
        try:
            fcapp = CanvasApp()
            fcapp.options['global_axis_color'] = '#808080FF'
            fcapp.options['global_gridx'] = 5.0
            fcapp.options['global_gridy'] = 5.0
            fcapp.cursor_color_3D = '#FF0000'
            layout = QtWidgets.QVBoxLayout(fcapp.ui)
            canvas = PlotCanvas(fcapp)
            layout.addWidget(canvas.native)
            self.addCleanup(canvas.close)
            self.addCleanup(fcapp.ui.deleteLater)
            canvas.size = (800, 600)
            canvas.view.camera.aspect = 1
            canvas.view.camera.rect = (0, 0, 50, 50)

            def lum(rgb):
                return float(0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2])

            vx, vy = int(canvas.view.pos[0]), int(canvas.view.pos[1])
            vw, vh = int(canvas.view.size[0]), int(canvas.view.size[1])
            col = vx + vw // 2

            # no gradient: the dark 1.0 background is the solid #202124, top to bottom
            canvas.grid.visible = False
            image = canvas.render()[:, :, :3].astype(np.float32)
            top = lum(image[vy + int(vh * 0.15), col])
            bot = lum(image[vy + int(vh * 0.85), col])
            self.assertLess(abs(top - bot), 1.0, "the default canvas must not have a gradient")
            np.testing.assert_allclose(image[vy + vh // 2, col], (0x20, 0x21, 0x24), atol=2.0)

            # legacy decimal grid path: the 5.0 snap step is ignored while snap sync is off
            canvas.grid.visible = True
            canvas.grid.border_width = 0
            canvas.grid.grid_bounds = (0, 50, 0, 50)
            legacy_groups = len(grid_line_groups(canvas.render()[:, :, :3].astype(np.float32)))
            fcapp.options['global_grid_snap_sync'] = True
            canvas.apply_grid_spacing()
            snap_groups = len(grid_line_groups(canvas.render()[:, :, :3].astype(np.float32)))
            self.assertGreaterEqual(snap_groups, 9, "snap sync on should draw the snap-step tiers")
            self.assertLess(legacy_groups, snap_groups,
                            "the default grid must keep the 1.0 decimal path")

            # no origin marker: the axes are on, but nothing new is drawn
            canvas.on_toggle_axis(state=True, silent=True)
            canvas._place_origin_marker()
            image = canvas.render()[:, :, :3].astype(np.float32)
            origin = canvas.translate_coords_2((0.0, 0.0, 0.0))[:2]
            ox, oy = float(origin[0]), float(origin[1])
            is_red = lambda p: float(p[0]) > float(p[1]) + 40 and float(p[0]) > float(p[2]) + 40
            is_green = lambda p: float(p[1]) > float(p[0]) + 20 and float(p[1]) > float(p[2]) + 20
            bg = np.median(image.reshape(-1, 3), axis=0)
            is_visible = lambda p: float(np.max(np.abs(p - bg))) > 20
            self.assertFalse(has_color(image, ox + 20, oy, is_red),
                             "the default canvas must not draw the origin stubs")
            self.assertFalse(has_color(image, ox, oy - 20, is_green),
                             "the default canvas must not draw the origin stubs")
            self.assertFalse(has_color(image, ox - 4, oy - 4, is_visible),
                             "the default canvas must not draw the origin ring")
        finally:
            if old_theme is None:
                s.remove('theme')
            else:
                s.setValue('theme', old_theme)
            if old_dark is None:
                s.remove('dark_canvas')
            else:
                s.setValue('dark_canvas', old_dark)
            s.sync()

    def test_2d_major_every_is_configurable(self):
        """global_grid_major_every sets how many minor steps separate the major lines (S12)."""
        fcapp = CanvasApp()
        fcapp.options['global_axis_color'] = '#808080FF'
        fcapp.options['global_grid_snap_sync'] = True
        fcapp.options['global_gridx'] = 5.0
        fcapp.options['global_gridy'] = 5.0
        fcapp.options['global_grid_major_every'] = 2
        fcapp.cursor_color_3D = '#FF0000'
        layout = QtWidgets.QVBoxLayout(fcapp.ui)
        canvas = PlotCanvas(fcapp)
        layout.addWidget(canvas.native)
        self.addCleanup(canvas.close)
        self.addCleanup(fcapp.ui.deleteLater)
        canvas.size = (800, 600)
        canvas.view.camera.aspect = 1
        canvas.view.camera.rect = (0, 0, 50, 50)
        canvas.grid.visible = True
        canvas.grid.border_width = 0
        canvas.grid.grid_bounds = (0, 50, 0, 50)
        canvas.apply_grid_spacing()

        def line_diff(doc_x):
            """Largest distance from the background of the vertical grid line at doc_x (theme independent)."""
            image = canvas.render()[:, :, :3].astype(np.float32)
            bg = np.median(image.reshape(-1, 3), axis=0)
            p = canvas.translate_coords_2((doc_x, 22.5, 0.0))[:2]
            row, col = int(round(p[1])), int(round(p[0]))
            box = image[max(0, row - 2):row + 3, max(0, col - 1):col + 2, :].reshape(-1, 3)
            return float(np.max(np.abs(box - bg)))

        # major every 2 minor steps: the 20-unit line is major, the 15- and 25-unit lines are minor
        self.assertGreater(line_diff(20.0), line_diff(15.0))
        self.assertGreater(line_diff(20.0), line_diff(25.0))

        # the default major every 10 leaves 15, 20 and 25 minor: the option changes the rendering
        fcapp.options['global_grid_major_every'] = 10
        canvas.apply_grid_spacing()
        self.assertLess(abs(line_diff(20.0) - line_diff(15.0)), 2.0)

    def test_2d_grid_contrast_multiplier_changes_the_rendered_grid(self):
        """global_grid_contrast scales the grid line alpha; 1.0 keeps the default look (S12)."""
        s = QtCore.QSettings("Open Source", "FlatCAM_EVO")
        old_theme, old_dark = s.value('theme', None), s.value('dark_canvas', None)
        s.setValue('theme', 'dark')
        s.setValue('dark_canvas', True)
        s.sync()
        try:
            fcapp = CanvasApp()
            fcapp.options['global_axis_color'] = '#808080FF'
            fcapp.options['global_grid_snap_sync'] = True
            fcapp.options['global_gridx'] = 5.0
            fcapp.options['global_gridy'] = 5.0
            fcapp.cursor_color_3D = '#FF0000'
            layout = QtWidgets.QVBoxLayout(fcapp.ui)
            canvas = PlotCanvas(fcapp)
            layout.addWidget(canvas.native)
            self.addCleanup(canvas.close)
            self.addCleanup(fcapp.ui.deleteLater)
            canvas.size = (800, 600)
            canvas.view.camera.aspect = 1
            canvas.view.camera.rect = (0, 0, 50, 50)
            canvas.grid.visible = True
            canvas.grid.border_width = 0
            canvas.grid.grid_bounds = (0, 50, 0, 50)
            canvas.apply_grid_spacing()

            def line_diff(doc_x):
                image = canvas.render()[:, :, :3].astype(np.float32)
                bg = np.median(image.reshape(-1, 3), axis=0)
                p = canvas.translate_coords_2((doc_x, 22.5, 0.0))[:2]
                row, col = int(round(p[1])), int(round(p[0]))
                box = image[max(0, row - 2):row + 3, max(0, col - 1):col + 2, :].reshape(-1, 3)
                return float(np.max(np.abs(box - bg)))

            base = line_diff(20.0)
            fcapp.options['global_grid_contrast'] = 2.0
            canvas.apply_grid_spacing()
            doubled = line_diff(20.0)
            self.assertGreater(doubled, base + 2.0, "contrast 2.0 should brighten the grid lines")
            self.assertLess(doubled, base * 3.0, "contrast 2.0 should not saturate the grid lines")

            fcapp.options['global_grid_contrast'] = 0.0
            canvas.apply_grid_spacing()
            self.assertLess(line_diff(20.0), 1.0, "contrast 0.0 should hide the grid lines")
        finally:
            if old_theme is None:
                s.remove('theme')
            else:
                s.setValue('theme', old_theme)
            if old_dark is None:
                s.remove('dark_canvas')
            else:
                s.setValue('dark_canvas', old_dark)
            s.sync()

    def test_2d_scaling_mode_one_two_five_changes_the_decimal_grid(self):
        """global_grid_scaling_mode 'one_two_five' selects the 1/2/5 step ladder (S12)."""
        fcapp = CanvasApp()
        fcapp.options['global_axis_color'] = '#808080FF'
        fcapp.options['global_gridx'] = 5.0
        fcapp.options['global_gridy'] = 5.0
        fcapp.cursor_color_3D = '#FF0000'
        layout = QtWidgets.QVBoxLayout(fcapp.ui)
        canvas = PlotCanvas(fcapp)
        layout.addWidget(canvas.native)
        self.addCleanup(canvas.close)
        self.addCleanup(fcapp.ui.deleteLater)
        canvas.size = (800, 600)
        canvas.view.camera.aspect = 1
        canvas.view.camera.rect = (0, 0, 50, 50)
        canvas.grid.visible = True
        canvas.grid.border_width = 0
        canvas.grid.grid_bounds = (0, 50, 0, 50)
        canvas.apply_grid_spacing()

        def line_diff(doc_x):
            image = canvas.render()[:, :, :3].astype(np.float32)
            bg = np.median(image.reshape(-1, 3), axis=0)
            p = canvas.translate_coords_2((doc_x, 22.5, 0.0))[:2]
            row, col = int(round(p[1])), int(round(p[0]))
            box = image[max(0, row - 2):row + 3, max(0, col - 1):col + 2, :].reshape(-1, 3)
            return float(np.max(np.abs(box - bg)))

        # at this zoom the decimal ladder's densest level is 10 units: no line at x=5;
        # the 1/2/5 ladder picks a 5-unit step: a line appears at x=5
        canvas.view.camera.rect = (0, 0, 150, 150)
        self.assertLess(line_diff(5.0), 2.0)
        fcapp.options['global_grid_scaling_mode'] = 'one_two_five'
        canvas.apply_grid_spacing()
        self.assertGreater(line_diff(5.0), 2.0,
                           "one_two_five should draw the 1/2/5 ladder step near x=5")

    def test_2d_origin_marker_option_controls_stubs_colors_and_dimensions(self):
        """global_origin_marker enables the stubs and ring; their colors and dimensions are configurable (S13)."""
        fcapp = CanvasApp()
        fcapp.options['global_axis_color'] = '#808080FF'
        fcapp.options['global_gridx'] = 1.0
        fcapp.options['global_gridy'] = 1.0
        fcapp.options['global_origin_marker'] = True
        fcapp.options['global_origin_stub_x_color'] = '#0000FFFF'
        fcapp.options['global_origin_stub_y_color'] = '#FF00FFFF'
        fcapp.options['global_origin_stub_length'] = 40
        fcapp.options['global_origin_ring_radius'] = 16
        fcapp.cursor_color_3D = '#FF0000'
        layout = QtWidgets.QVBoxLayout(fcapp.ui)
        canvas = PlotCanvas(fcapp)
        layout.addWidget(canvas.native)
        self.addCleanup(canvas.close)
        self.addCleanup(fcapp.ui.deleteLater)
        canvas.size = (800, 600)
        canvas.view.camera.aspect = 1
        canvas.view.camera.rect = (-20, -20, 100, 100)
        canvas.grid.visible = False
        canvas.on_toggle_axis(state=True, silent=True)
        canvas._place_origin_marker()
        image = canvas.render()[:, :, :3].astype(np.float32)

        origin = canvas.translate_coords_2((0.0, 0.0, 0.0))[:2]
        ox, oy = float(origin[0]), float(origin[1])
        bg = np.median(image.reshape(-1, 3), axis=0)
        is_visible = lambda p: float(np.max(np.abs(p - bg))) > 20
        is_red = lambda p: float(p[0]) > float(p[1]) + 40 and float(p[0]) > float(p[2]) + 40
        is_green = lambda p: float(p[1]) > float(p[0]) + 20 and float(p[1]) > float(p[2]) + 20
        is_blue = lambda p: float(p[2]) > float(p[0]) + 40 and float(p[2]) > float(p[1]) + 40
        is_magenta = lambda p: float(p[0]) > float(p[1]) + 40 and float(p[2]) > float(p[1]) + 40

        # the configured stub colors replace the defaults
        self.assertTrue(has_color(image, ox + 20, oy, is_blue), "missing blue +X origin stub")
        self.assertTrue(has_color(image, ox, oy - 20, is_magenta), "missing magenta +Y origin stub")
        self.assertFalse(has_color(image, ox + 20, oy, is_red), "default red stub still drawn")
        self.assertFalse(has_color(image, ox, oy - 20, is_green), "default green stub still drawn")

        # the stub length is configurable: 40 px stub, nothing at 60 px
        self.assertTrue(has_color(image, ox + 35, oy, is_blue), "missing stub near the configured 40 px length")
        self.assertFalse(has_color(image, ox + 60, oy, is_blue), "stub longer than the configured 40 px")

        # the ring radius is configurable: visible on the 16 px ring (diagonal, off the axes), nothing at 8 px
        self.assertTrue(has_color(image, ox - 11, oy - 11, is_visible), "missing ring near the configured radius")
        self.assertFalse(has_color(image, ox - 6, oy - 6, is_visible), "ring smaller than the configured radius")

    def test_2d_grid_snap_step_two_tiers_and_lod(self):
        fcapp = CanvasApp()
        fcapp.options['global_axis_color'] = '#808080FF'
        fcapp.options['global_gridx'] = 5.0
        fcapp.options['global_gridy'] = 5.0
        # opt-in two-tier snap grid (S11); the gradient background is what the group and strength
        # thresholds below were tuned against (minor lines sit just above the diff>10 cut)
        fcapp.options['global_grid_snap_sync'] = True
        fcapp.options['global_grid_major_every'] = 5
        fcapp.options['global_canvas_gradient'] = True
        fcapp.cursor_color_3D = '#FF0000'
        layout = QtWidgets.QVBoxLayout(fcapp.ui)
        canvas = PlotCanvas(fcapp)
        layout.addWidget(canvas.native)
        self.addCleanup(canvas.close)
        self.addCleanup(fcapp.ui.deleteLater)
        canvas.size = (800, 600)
        canvas.view.camera.aspect = 1
        canvas.view.camera.rect = (0, 0, 50, 50)
        canvas.grid.visible = True
        canvas.grid.border_width = 0
        canvas.grid.grid_bounds = (0, 50, 0, 50)
        canvas.apply_grid_spacing()
        image = canvas.render()[:, :, :3].astype(np.float32)

        groups = grid_line_groups(image)

        # snap step 5 over 0-50 => 11 lines per axis (0,5,...,50), minus edge/bounds clipping
        self.assertGreaterEqual(len(groups), 9, "minor grid lines missing at snap step")

        # major every 5 minor steps: 25-unit lines brighter than 20/30-unit neighbours
        interior = groups[1:-1] if len(groups) > 2 else groups
        bg = np.median(image.reshape(-1, 3), axis=0)
        diff = np.max(np.abs(image.astype(float) - bg), axis=2)
        col_strength = (diff > 10).sum(axis=0)
        strengths = [float(col_strength[int(np.mean(g))]) for g in interior]
        self.assertGreater(max(strengths), min(strengths) * 1.15,
                           "major grid line should be brighter than minor")

        # LOD: zoomed way out the grid keeps the background clean (no dense alias pattern)
        canvas.grid.grid_bounds = None
        canvas.grid.visible = True
        canvas.view.camera.rect = (0, 0, 100000, 100000)
        image_far = canvas.render()[:, :, :3].astype(np.float32)
        canvas.grid.visible = False
        image_far_off = canvas.render()[:, :, :3].astype(np.float32)
        canvas.grid.visible = True
        diff_far = np.max(np.abs(image_far - image_far_off), axis=2)
        self.assertLess(float((diff_far > 10).mean()), 0.30,
                        "zoomed-out grid should not form a dense alias pattern")

    def test_2d_grid_snap_step_rejects_nonfinite_and_nonpositive(self):
        canvas = self.make_2d_canvas()
        canvas.view.camera.aspect = 1
        canvas.view.camera.rect = (0, 0, 50, 50)
        canvas.grid.visible = True
        canvas.grid.border_width = 0
        canvas.grid.grid_bounds = (0, 50, 0, 50)
        # the gradient background keeps the minor lines above the group threshold (see two_tiers)
        canvas.view_bg.visible = True

        def line_group_count():
            return len(grid_line_groups(canvas.render()[:, :, :3].astype(np.float32)))

        legacy_groups = line_group_count()
        canvas.grid.set_snap_step(5.0, 5.0)
        snap_groups = line_group_count()
        self.assertGreaterEqual(snap_groups, 9)
        self.assertLess(legacy_groups, snap_groups)

        for bad_x, bad_y in ((float('inf'), 5.0), (5.0, float('nan')), (-1.0, 5.0)):
            canvas.grid.set_snap_step(bad_x, bad_y)
            self.assertEqual(line_group_count(), legacy_groups,
                             "invalid snap step %r,%r should fall back to legacy grid" % (bad_x, bad_y))

    def test_2d_canvas_background_vertical_gradient(self):
        s = QtCore.QSettings("Open Source", "FlatCAM_EVO")
        old_theme, old_dark = s.value('theme', None), s.value('dark_canvas', None)
        s.setValue('theme', 'dark')
        s.setValue('dark_canvas', True)
        s.sync()
        try:
            fcapp = CanvasApp()
            fcapp.options['global_axis_color'] = '#808080FF'
            fcapp.options['global_gridx'] = 5.0
            fcapp.options['global_gridy'] = 5.0
            fcapp.options['global_canvas_gradient'] = True
            fcapp.cursor_color_3D = '#FF0000'
            layout = QtWidgets.QVBoxLayout(fcapp.ui)
            canvas = PlotCanvas(fcapp)
            layout.addWidget(canvas.native)
            self.addCleanup(canvas.close)
            self.addCleanup(fcapp.ui.deleteLater)
            canvas.size = (800, 600)
            canvas.view.camera.aspect = 1
            canvas.view.camera.rect = (0, 0, 50, 50)
            canvas.grid.visible = False
            image = canvas.render()[:, :, :3].astype(np.float32)

            def lum(rgb):
                return float(0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2])

            vx, vy = int(canvas.view.pos[0]), int(canvas.view.pos[1])
            vw, vh = int(canvas.view.size[0]), int(canvas.view.size[1])
            col = vx + vw // 2
            top = lum(image[vy + int(vh * 0.15), col])
            mid = lum(image[vy + int(vh * 0.50), col])
            bot = lum(image[vy + int(vh * 0.85), col])
            self.assertGreater(top, bot + 2.0)
            self.assertGreater(mid, bot - 1.0)
            self.assertLess(mid, top + 1.0)

            # stays vertical after pan/zoom (screen space, not document space)
            canvas.view.camera.rect = (10, 10, 30, 30)
            image2 = canvas.render()[:, :, :3].astype(np.float32)
            top2 = lum(image2[vy + int(vh * 0.15), col])
            bot2 = lum(image2[vy + int(vh * 0.85), col])
            self.assertGreater(top2, bot2 + 2.0)
        finally:
            if old_theme is None:
                s.remove('theme')
            else:
                s.setValue('theme', old_theme)
            if old_dark is None:
                s.remove('dark_canvas')
            else:
                s.setValue('dark_canvas', old_dark)
            s.sync()

    def test_2d_grid_contrast_bands_dark_canvas(self):
        s = QtCore.QSettings("Open Source", "FlatCAM_EVO")
        old_theme, old_dark = s.value('theme', None), s.value('dark_canvas', None)
        s.setValue('theme', 'dark')
        s.setValue('dark_canvas', True)
        s.sync()
        try:
            fcapp = CanvasApp()
            fcapp.options['global_axis_color'] = '#808080FF'
            fcapp.options['global_gridx'] = 5.0
            fcapp.options['global_gridy'] = 5.0
            fcapp.options['global_grid_snap_sync'] = True
            # major every 5 minor steps puts a major line at the sampled x=25; the gradient
            # background is what the S8 luminance bands below were measured against
            fcapp.options['global_grid_major_every'] = 5
            fcapp.options['global_canvas_gradient'] = True
            fcapp.cursor_color_3D = '#FF0000'
            layout = QtWidgets.QVBoxLayout(fcapp.ui)
            canvas = PlotCanvas(fcapp)
            layout.addWidget(canvas.native)
            self.addCleanup(canvas.close)
            self.addCleanup(fcapp.ui.deleteLater)
            canvas.size = (800, 600)
            canvas.view.camera.aspect = 1
            canvas.view.camera.rect = (0, 0, 50, 50)
            canvas.grid.visible = True
            canvas.grid.border_width = 0
            canvas.grid.grid_bounds = (0, 50, 0, 50)
            canvas.apply_grid_spacing()
            canvas.grid.set_snap_step(5.0, 5.0)
            image = canvas.render()[:, :, :3].astype(np.float32)

            def lum(rgb):
                return float(0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2])

            def sample_max(doc_x, doc_y):
                p = canvas.translate_coords_2((doc_x, doc_y, 0.0))[:2]
                row = max(0, min(image.shape[0] - 1, int(round(p[1]))))
                col = max(0, min(image.shape[1] - 1, int(round(p[0]))))
                best = image[row, col]
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        r = max(0, min(image.shape[0] - 1, row + dy))
                        c = max(0, min(image.shape[1] - 1, col + dx))
                        if lum(image[r, c]) > lum(best):
                            best = image[r, c]
                return best

            def sample_min(doc_x, doc_y):
                p = canvas.translate_coords_2((doc_x, doc_y, 0.0))[:2]
                row = max(0, min(image.shape[0] - 1, int(round(p[1]))))
                col = max(0, min(image.shape[1] - 1, int(round(p[0]))))
                best = image[row, col]
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        r = max(0, min(image.shape[0] - 1, row + dy))
                        c = max(0, min(image.shape[1] - 1, col + dx))
                        if lum(image[r, c]) < lum(best):
                            best = image[r, c]
                return best

            major = lum(sample_max(25.0, 22.5))
            minor = lum(sample_max(20.0, 22.5))
            bg = lum(sample_min(22.5, 22.5))
            minor_delta = minor - bg
            major_delta = major - bg
            self.assertGreaterEqual(minor_delta, 6.0)
            self.assertLessEqual(minor_delta, 10.0)
            self.assertGreaterEqual(major_delta, 12.0)
            self.assertLessEqual(major_delta, 20.0)
            self.assertGreater(major, minor)
        finally:
            if old_theme is None:
                s.remove('theme')
            else:
                s.setValue('theme', old_theme)
            if old_dark is None:
                s.remove('dark_canvas')
            else:
                s.setValue('dark_canvas', old_dark)
            s.sync()

    def test_2d_origin_marker_hides_on_nonfinite_or_failed_transform(self):
        fcapp = CanvasApp()
        fcapp.options['global_axis_color'] = '#808080FF'
        fcapp.options['global_gridx'] = 1.0
        fcapp.options['global_gridy'] = 1.0
        fcapp.options['global_origin_marker'] = True
        fcapp.cursor_color_3D = '#FF0000'
        layout = QtWidgets.QVBoxLayout(fcapp.ui)
        canvas = PlotCanvas(fcapp)
        layout.addWidget(canvas.native)
        self.addCleanup(canvas.close)
        self.addCleanup(fcapp.ui.deleteLater)
        canvas.size = (800, 600)
        canvas.view.camera.aspect = 1
        canvas.view.camera.rect = (-20, -20, 100, 100)
        canvas.on_toggle_axis(state=True, silent=True)
        canvas._place_origin_marker()
        self.assertTrue(canvas.origin_stubs.visible)
        self.assertIsNotNone(canvas._origin_state)

        original = canvas.translate_coords_2
        canvas.translate_coords_2 = lambda pos: (float('inf'), 0.0, 0.0)
        canvas._place_origin_marker()  # must not raise
        self.assertFalse(canvas.origin_stubs.visible)
        self.assertFalse(canvas.origin_ring.visible)
        self.assertIsNone(canvas._origin_state)

        # a transform exception also hides a stale marker
        canvas.translate_coords_2 = original
        canvas.on_toggle_axis(state=True, silent=True)
        canvas._place_origin_marker()
        self.assertTrue(canvas.origin_stubs.visible)

        def boom(pos):
            raise RuntimeError("boom")

        canvas.translate_coords_2 = boom
        canvas._place_origin_marker()  # must not raise
        self.assertFalse(canvas.origin_stubs.visible)
        self.assertFalse(canvas.origin_ring.visible)
        self.assertIsNone(canvas._origin_state)

    def test_2d_origin_axes_stubs_and_ring_toggle(self):
        from appGUI.PlotCanvas import ORIGIN_STUB_PIXELS

        fcapp = CanvasApp()
        fcapp.options['global_axis_color'] = '#808080FF'
        fcapp.options['global_gridx'] = 1.0
        fcapp.options['global_gridy'] = 1.0
        fcapp.options['global_origin_marker'] = True
        fcapp.cursor_color_3D = '#FF0000'
        layout = QtWidgets.QVBoxLayout(fcapp.ui)
        canvas = PlotCanvas(fcapp)
        layout.addWidget(canvas.native)
        self.addCleanup(canvas.close)
        self.addCleanup(fcapp.ui.deleteLater)
        canvas.size = (800, 600)
        canvas.view.camera.aspect = 1
        canvas.view.camera.rect = (-20, -20, 100, 100)
        canvas.on_toggle_axis(state=True, silent=True)
        canvas._place_origin_marker()
        image = canvas.render()[:, :, :3].astype(np.float32)

        origin = canvas.translate_coords_2((0.0, 0.0, 0.0))[:2]
        ox, oy = float(origin[0]), float(origin[1])

        def sample(img, cx, cy, radius=2):
            for dy in range(-radius, radius + 1):
                for dx in range(-radius, radius + 1):
                    row = int(round(cy)) + dy
                    col = int(round(cx)) + dx
                    if 0 <= row < img.shape[0] and 0 <= col < img.shape[1]:
                        yield img[row, col]

        def has_color(img, cx, cy, pred, radius=2):
            return any(pred(p) for p in sample(img, cx, cy, radius))

        is_red = lambda p: float(p[0]) > float(p[1]) + 40 and float(p[0]) > float(p[2]) + 40
        is_green = lambda p: float(p[1]) > float(p[0]) + 20 and float(p[1]) > float(p[2]) + 20
        bg = np.median(image.reshape(-1, 3), axis=0)
        is_visible = lambda p: float(np.max(np.abs(p - bg))) > 20

        # +X stub is red (to the right of origin, outside the ring)
        self.assertTrue(has_color(image, ox + 20, oy, is_red), "missing red +X origin stub")
        # +Y stub is green (above origin in doc coords = smaller canvas y)
        self.assertTrue(has_color(image, ox, oy - 20, is_green), "missing green +Y origin stub")
        # ring is visible (diagonal point, off the axis lines and off the stubs)
        self.assertTrue(has_color(image, ox - 4, oy - 4, is_visible), "missing origin ring")
        # ring diameter about 16 px (radius 8)
        self.assertTrue(has_color(image, ox - 6, oy - 6, is_visible), "ring missing near radius 8")
        self.assertTrue(has_color(image, ox + 6, oy - 6, is_visible), "ring missing near radius 8")

        # constant screen length across zoom
        def red_stub_length(img, origin_x, origin_y):
            row0 = int(round(origin_y))
            start_col = int(round(origin_x)) + 1
            best = 0
            for row in range(row0 - 1, row0 + 2):
                length = 0
                gap = 0
                for col in range(start_col, min(img.shape[1], start_col + ORIGIN_STUB_PIXELS * 3)):
                    if 0 <= row < img.shape[0] and is_red(img[row, col]):
                        length += 1
                        gap = 0
                    elif length > 0:
                        gap += 1
                        if gap > 2:
                            break
                best = max(best, length)
            return best

        len_a = red_stub_length(image, ox, oy)

        canvas.view.camera.rect = (-5, -5, 20, 20)
        canvas._place_origin_marker()
        image_zoom = canvas.render()[:, :, :3].astype(np.float32)
        origin_z = canvas.translate_coords_2((0.0, 0.0, 0.0))[:2]
        ozx, ozy = float(origin_z[0]), float(origin_z[1])
        len_b = red_stub_length(image_zoom, ozx, ozy)
        for name, length in (('zoomed-out', len_a), ('zoomed-in', len_b)):
            self.assertGreaterEqual(length, ORIGIN_STUB_PIXELS - 6, name)
            self.assertLessEqual(length, ORIGIN_STUB_PIXELS + 6, name)

        # toggling axes off hides stubs and ring
        canvas.view.camera.rect = (-20, -20, 100, 100)
        canvas._place_origin_marker()
        image = canvas.render()[:, :, :3].astype(np.float32)
        origin = canvas.translate_coords_2((0.0, 0.0, 0.0))[:2]
        ox, oy = float(origin[0]), float(origin[1])
        canvas.on_toggle_axis(state=False, silent=True)
        image_off = canvas.render()[:, :, :3].astype(np.float32)
        self.assertFalse(has_color(image_off, ox + 20, oy, is_red), "+X stub still visible after axis off")
        self.assertFalse(has_color(image_off, ox, oy - 20, is_green), "+Y stub still visible after axis off")
        self.assertFalse(has_color(image_off, ox - 4, oy - 4, is_visible), "ring still visible after axis off")

        # toggling back on restores stubs and ring
        canvas.on_toggle_axis(state=True, silent=True)
        canvas._place_origin_marker()
        image_on = canvas.render()[:, :, :3].astype(np.float32)
        self.assertTrue(has_color(image_on, ox + 20, oy, is_red), "missing red +X stub after re-enable")
        self.assertTrue(has_color(image_on, ox, oy - 20, is_green), "missing green +Y stub after re-enable")
        self.assertTrue(has_color(image_on, ox - 4, oy - 4, is_visible), "missing ring after re-enable")

        # changing axis color updates the ring color
        is_gray = lambda p: abs(float(p[0]) - 128) < 30 and abs(float(p[1]) - 128) < 30 and abs(float(p[2]) - 128) < 30
        is_blue = lambda p: float(p[2]) > float(p[0]) + 40 and float(p[2]) > float(p[1]) + 40
        self.assertTrue(has_color(image_on, ox - 4, oy - 4, is_gray), "ring should start in axis (gray) color")
        canvas.fcapp.options['global_axis_color'] = '#0000FFFF'
        canvas.apply_axis_color()
        canvas._place_origin_marker()
        image_blue = canvas.render()[:, :, :3].astype(np.float32)
        self.assertTrue(has_color(image_blue, ox - 4, oy - 4, is_blue), "ring did not switch to new axis color")
        self.assertFalse(has_color(image_blue, ox - 4, oy - 4, is_gray), "ring kept old axis color")

if __name__ == '__main__':
    unittest.main()

