"""Visible framebuffer capture and independent, axis-aligned Qt geometry views."""
import builtins
import gettext
from concurrent.futures import Future
from math import ceil, floor, isfinite, log10

from PyQt6 import QtCore, QtGui, QtWidgets, sip
from shapely import get_coordinates
from vispy.util.event import EventEmitter

from appEditors.appGerberEditor import is_clear_record
from defaults import AppDefaults

if '_' not in builtins.__dict__:
    _ = gettext.gettext



def _extent(bounds):
    rows = list(bounds)
    if not rows:
        raise ValueError('No geometry to frame.')
    return tuple(fn(values) for fn, values in zip((min, min, max, max), zip(*rows)))


def _parts(geometry):
    if isinstance(geometry, (list, tuple)):
        for item in geometry:
            yield from _parts(item)
    elif hasattr(geometry, 'geoms'):
        for item in geometry.geoms:
            yield from _parts(item)
    elif geometry is not None and not geometry.is_empty:
        yield geometry


def _kind(entry):
    kind = entry.get('kind')
    flag = kind[0] if isinstance(kind, (list, tuple, str)) and kind else None
    return 'travel' if flag == 'T' else 'cut' if flag == 'C' else None


def _color(app, key):
    for source in (getattr(app, 'options', None), getattr(app, 'defaults', None), AppDefaults.factory_defaults):
        try:
            value = source.get(key)
        except (AttributeError, TypeError):
            continue
        if isinstance(value, str) and len(value) in (7, 9) and value.startswith('#'):
            try:
                int(value[1:7], 16)
                alpha = int(value[7:9], 16) if len(value) == 9 else 255
            except ValueError:
                continue
            color = QtGui.QColor(value[:7])
            if color.isValid():
                color.setAlpha(alpha)
                return color
    return None


# Project pictures: filled areas first, lines and drills on top of them.
DRAW_ORDER = dict(gerber=0, geometry=1, cncjob=2, excellon=3)
# A refused picture tells an AI client what to do, so that it does not operate the window itself.
TELL_USER = ' If this is not enough, tell the user. Do not use the mouse.'
HIDDEN_CANVAS = 'The FlatCAM window is not visible. Use source "objects".' + TELL_USER + \
                ' Do not use source "canvas" again until the user shows the window.'
INTERRUPTED = 'The capture was interrupted. Try again.'
NO_CANVAS = 'The canvas cannot be captured. Use source "objects".'
NO_3D = 'The 3D view is not available on this computer.' + TELL_USER
JOB_VIEW = 'A machine job keeps the 3D view open. Use view "current" or source "objects".' + TELL_USER


def _png(image):
    buffer = QtCore.QBuffer()
    buffer.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, 'PNG'):
        raise ValueError('PNG encoding failed.')
    return bytes(buffer.data())


def _camera_bounds(canvas):
    left, top = canvas.translate_coords((0, 0))[:2]
    right, bottom = canvas.translate_coords(canvas.size)[:2]
    return tuple(map(float, (left, bottom, right, top)))


def _job_items(app, job):
    """Toolpath (geometry, color) pairs of a CNC job; None selects the default color."""
    parsed = [entry for tool in (getattr(job, 'tools', None) or {}).values()
              if isinstance(tool, dict) for entry in tool.get('gcode_parsed') or () if entry.get('geom')]
    if not parsed:
        parsed = [entry for entry in getattr(job, 'gcode_parsed', ()) or () if entry.get('geom')]
    items = []
    if parsed:
        colors = {'travel': _color(app, 'cncjob_travel_line'), 'cut': _color(app, 'cncjob_plot_line')}
        items = [(geo, colors.get(_kind(entry))) for entry in parsed for geo in _parts(entry['geom'])]
    return items or [(geo, None) for geo in _parts(getattr(job, 'solid_geometry', None))]


def _object_layer(app, obj):
    """The legend color of a project object and the (geometry, color) pairs that draw it."""
    color = QtGui.QColor(str(obj.fill_color)[:7]) if obj.kind != 'cncjob' else _color(app, 'cncjob_plot_line')
    if color is None or not color.isValid():
        color = QtGui.QColor('#885533')
    color.setAlpha(255)
    if obj.kind == 'cncjob':
        items = []
        for geo, selected in _job_items(app, obj):
            if selected is not None:
                selected.setAlpha(255)
            items.append((geo, selected))
        return color, items
    shapes = list(_parts(obj.solid_geometry))
    if obj.kind != 'gerber':
        # Geometry is cut along its outlines. A drill also gets one, to stay visible when it is tiny.
        rings = [ring for geo in shapes if geo.geom_type == 'Polygon' for ring in (geo.exterior, *geo.interiors)]
        if obj.kind == 'geometry':
            shapes = [geo for geo in shapes if geo.geom_type != 'Polygon']
        shapes += rings
    return color, [(geo, None) for geo in shapes]


def _paint(painter, geo, color):
    path = QtGui.QPainterPath()
    polygon = geo.geom_type == 'Polygon'
    for ring in [geo.exterior, *geo.interiors] if polygon else [geo]:
        points = QtGui.QPolygonF([QtCore.QPointF(x, y) for x, y in get_coordinates(ring).tolist()])
        if polygon:
            path.addPolygon(points)
        elif len(points) == 1:
            painter.drawPoint(points[0])
        else:
            painter.drawPolyline(points)
    if polygon:
        painter.fillPath(path, color)


def _render(layers, bounds, resolution, background='white', grid=False, axes=False, changes=None, line_width=0):
    """Paint (default color, [(geometry, color)]) layers; return the image and the framed bounds."""
    left, bottom, right, top = bounds
    w, h = resolution
    scale = max((right - left) / w, (top - bottom) / h)
    if not scale or not isfinite(scale):
        raise ValueError('Invalid view extent.')
    left += (right - left - scale * w) / 2
    bottom += (top - bottom - scale * h) / 2
    right, top = left + scale * w, bottom + scale * h
    image = QtGui.QImage(w, h, QtGui.QImage.Format.Format_ARGB32)
    image.fill(QtGui.QColor(background))
    with QtGui.QPainter(image) as painter:
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.scale(1 / scale, -1 / scale)
        painter.translate(-left, -top)
        if grid:
            spacing = 10 ** ceil(log10(32 * scale))
            painter.setPen(QtGui.QPen(QtGui.QColor('lightgray'), 0))
            for i in range(ceil(left / spacing), floor(right / spacing) + 1):
                painter.drawLine(QtCore.QLineF(i * spacing, bottom, i * spacing, top))
            for i in range(ceil(bottom / spacing), floor(top / spacing) + 1):
                painter.drawLine(QtCore.QLineF(left, i * spacing, right, i * spacing))
        if axes:
            painter.setPen(QtGui.QPen(QtGui.QColor('gray'), 0))
            painter.drawLine(QtCore.QLineF(left, 0, right, 0))
            painter.drawLine(QtCore.QLineF(0, bottom, 0, top))
        for default, items in layers:
            color = None
            for geo, selected in items:
                selected = default if selected is None else selected
                if selected != color:
                    color = selected
                    pen = QtGui.QPen(color, line_width)
                    pen.setCosmetic(True)
                    painter.setPen(pen)
                _paint(painter, geo, color)
        if changes:
            x, y, x1, y1 = changes
            painter.setPen(QtGui.QPen(QtGui.QColor('orange'), 0))
            painter.drawRect(QtCore.QRectF(x, y, x1 - x, y1 - y))
    return image, (left, bottom, right, top)


class CanvasCapture:
    def __init__(self, runner):
        self.runner = runner
        self.pending = None
        self.changes = None
        self.expired = None
        self.restore = None
        self.timeout = QtCore.QTimer(runner, singleShot=True)
        self.timeout.timeout.connect(lambda: self._resolve(self.expired))
        self.readback = QtCore.QTimer(runner, singleShot=True)
        self.readback.timeout.connect(self._grab)

    def include(self, bounds):
        self.changes = _extent([self.changes, bounds]) if self.changes else tuple(bounds)

    @staticmethod
    def pixel_to_world(frame, u, v):
        left, _, _, top = frame['bounds']
        return left + (u + 0.5) * frame['dx'], top - (v + 0.5) * frame['dy']

    def _result(self, image, bounds, layers, *, inspect=False):
        w, h = image.width(), image.height()
        result = dict(status='ok', png=_png(image), target=self.runner.target,
                      revision=self.runner.revision, units=self.runner.storage.units,
                      bounds=bounds, bounds_units=self.runner.storage.units,
                      width=w, height=h, layers=layers,
                      dx=(bounds[2] - bounds[0]) / w, dy=(bounds[3] - bounds[1]) / h)
        # A framebuffer grab updates the preview, not the area under inspection.
        return self._publish(result, bounds if inspect else None)

    def _publish(self, result, inspect=None):
        try:
            self.runner.latest_capture = result
        except AttributeError:
            pass
        if inspect is not None:
            self.runner._inspect_bounds(inspect)
        signal = getattr(self.runner, 'captured', None)
        if signal is not None:
            signal.emit(result)
        return result

    def _objects(self):
        return {obj.obj_options['name']: obj for obj in self.runner.editor.app.collection.get_list()
                if obj is not self.runner.source}

    def _visible(self):
        return [self.runner.target] + [name for name, obj in self._objects().items()
                                       if obj.obj_options.get('plot')]

    def _permitted(self):
        permitted = getattr(self.runner, 'permitted', None)
        return True if permitted is None else bool(permitted('capture'))

    def _denied(self):
        return dict(status='error', code='permission_denied', message='Capture is not permitted.',
                    target=getattr(self.runner, 'target', None),
                    revision=getattr(self.runner, 'revision', None))

    def capture_canvas(self, revision, timeout=1000, *, overlay=False):
        """Return a clean frame Future, or the exact visible canvas with overlay=True."""
        r = self.runner
        r._check(r.session)
        future = Future()
        if type(revision) is not int or revision != r.revision:
            future.set_result(dict(status='error', code='stale_revision'))
            return future
        if not self._permitted():
            future.set_result(self._denied())
            return future
        if self.pending:
            raise RuntimeError('Capture already pending.')
        if type(timeout) is not int or not 0 < timeout <= 60000:
            raise ValueError('Expected capture timeout in milliseconds (1–60000).')
        canvas = r.editor.canvas
        draw = getattr(getattr(canvas, 'events', None), 'draw', None)
        native = getattr(canvas, 'native', None)
        if not isinstance(draw, EventEmitter) or not callable(getattr(native, 'grabFramebuffer', None)):
            future.set_result(dict(status='error', code='canvas_unavailable'))
            return future
        r._flush()
        self.revision = revision
        self.session = r.session
        return self._wait_frame(canvas, timeout, overlay, self._editor_frame,
                                dict(status='error', code='timeout'))

    def _wait_frame(self, canvas, timeout, overlay, frame, expired, restore=None, **interrupted):
        """Return a Future for the result of frame(), called after the next canvas paint until it is not None."""
        future = Future()
        self.pending = future
        self.canvas = canvas
        self.draw = canvas.events.draw
        self.frame = frame
        self.expired = expired
        self.restore = restore
        self.interrupted = dict(status='error', code='stale_revision', **interrupted)
        self.overlay = overlay
        self.hidden = []
        self.timeout.start(timeout)
        try:
            self._hide_overlays()
            self.draw.connect(self._painted, position='last')
            canvas.update()
        except (ValueError, RuntimeError, AttributeError, TypeError):
            self._resolve(dict(status='error', code='canvas_unavailable'))
        return future

    def _hide_overlays(self):
        if self.overlay:
            return False
        changed = False
        for layer in (self.runner.outline_layer, self.runner.overlay):
            if layer is not None and layer.visible:
                self.hidden.append(layer)
                layer.visible = False
                changed = True
        return changed

    def _painted(self, event):
        self.draw.disconnect(self._painted)
        self.readback.start(0)

    def _grab(self):
        try:
            result = self.frame()
        except (ValueError, RuntimeError, AttributeError, TypeError):
            result = dict(status='error', code='canvas_unavailable')
        if result is not None:
            self._resolve(result)

    def _editor_frame(self):
        r = self.runner
        canvas = r.editor.canvas
        if self.session != r.session or self.revision != r.revision:
            return dict(status='error', code='stale_revision')
        r._check(self.session)
        if not self._permitted():
            return self._denied()
        if not canvas.native.isVisible():
            return None
        # A query may have created an overlay since the draw request.
        if self._hide_overlays():
            self.draw.connect(self._painted, position='last')
            canvas.update()
            return None
        image = canvas.native.grabFramebuffer()
        return self._result(image, self._camera_bounds(), self._visible())

    def _camera_bounds(self):
        return _camera_bounds(self.runner.editor.canvas)

    def _editing(self):
        """The editor in which the user has an object open now, or None."""
        app = self.runner.editor.app
        editing = app.call_source
        if editing == 'measurement':
            editing = app.distance_tool.original_call_source
        return editing if editing in ('grb_editor', 'geo_editor', 'exc_editor', 'gcode_editor') else None

    def capture_project(self, names=None, bounds=None, size=512, source='objects', allowed=None, view='current'):
        """A picture of the project, with or without an editor. Bounds are in application units.

        'objects' returns a dict painted from the object geometry; 'canvas' returns a Future of the
        canvas that the user sees, only if allowed() is still true when the canvas is read. A view
        '2d' or '3d' shows that tab for the picture and then the earlier tab again.
        """
        if not self._permitted():
            return self._denied()
        if source not in ('objects', 'canvas'):
            raise ValueError('Expected source "objects" or "canvas".')
        if type(size) is not int or not 0 < size <= 1024:
            raise ValueError('Expected a picture size in 1\u20131024.')
        if view not in ('current', '2d', '3d'):
            raise ValueError('Expected view "current", "2d" or "3d".')
        if source != 'canvas' and view != 'current':
            raise ValueError('Argument view is only for source "canvas".')
        if source == 'canvas':
            if names is not None or bounds is not None:
                raise ValueError('Source "canvas" shows the current view; omit names and bounds.')
            return self._project_canvas(size, allowed, view)
        if bounds is not None:
            self.validate(dict(bounds=bounds))
        app = self.runner.editor.app
        objects = {obj.obj_options['name']: obj for obj in app.collection.get_list()}
        edited = app.collection.get_active() if self._editing() else None
        if names is None:
            names = [name for name, obj in objects.items()
                     if obj.kind in DRAW_ORDER and (obj.obj_options.get('plot') or obj is edited)]
            if not names:
                raise ValueError('No visible objects to capture.')
        elif not isinstance(names, (list, tuple)) or not names or len(set(names)) != len(names) or any(
                name not in objects for name in names):
            raise ValueError('Expected unique, existing object names.')
        layers, empty = {}, []
        for name in sorted(names, key=lambda key: DRAW_ORDER.get(objects[key].kind, len(DRAW_ORDER))):
            if objects[name].kind not in DRAW_ORDER:
                raise ValueError('No picture for this object kind: %s' % name)
            color, items = _object_layer(app, objects[name])
            if items:
                layers[name] = (color, items)
            else:
                empty.append(name)
        if not layers:
            raise ValueError('No geometry to capture.')
        if bounds is None:
            left, bottom, right, top = _extent(geo.bounds for _, items in layers.values() for geo, _ in items)
            margin = 0.03 * max(right - left, top - bottom) or 1.0
            bounds = (left - margin, bottom - margin, right + margin, top + margin)
        image, framed = _render(layers.values(), bounds, (size, size), line_width=2)
        extra = dict(legend={name: color.name() for name, (color, _) in layers.items()})
        if empty:
            extra['empty'] = empty
        if edited is not None:
            extra['unsaved'] = edited.obj_options['name']
        return self._project_result(image, framed, **extra)

    def _show_view(self, flat):
        """Make the 2D or the 3D tab current. Returns (restore, error); restore gives the user's view back."""
        app = self.runner.editor.app
        tabs = app.ui.plot_tab_area
        target = app.ui.plot_tab if flat else app.area_3d_tab
        exists = flat or app.plotcanvas3d is not None
        index = tabs.indexOf(target)
        detached = index == -1 and target.window() not in (target, tabs.window())
        if exists and (detached or (index != -1 and tabs.currentWidget() is target)):
            return None, None
        if self._editing():
            edited = app.collection.get_active()
            # view "current" is offered only if its canvas can give a picture now
            canvas = app.plotcanvas3d if app.plotcanvas3d is not None and tabs.currentWidget() is app.area_3d_tab \
                else app.plotcanvas
            native = getattr(canvas, 'native', None)
            now = 'view "current", or ' if native is not None and native.isVisible() and not app.ui.isMinimized() \
                else ''
            return None, dict(status='error', code='user_editing', message=
                              'The user edits \'%s\' now, so the view cannot change. Use %ssource "objects" without '
                              'view.' % (edited.obj_options['name'] if edited else '', now) + TELL_USER)
        if QtWidgets.QApplication.mouseButtons() != QtCore.Qt.MouseButton.NoButton:
            return None, dict(status='error', code='user_editing',
                              message='The user is working on the canvas now. Try again.' + TELL_USER)

        earlier, focus = tabs.currentWidget(), QtWidgets.QApplication.focusWidget()
        bars = [(bar, bar.isHidden()) for bar in (app.ui.coords_toolbar, app.ui.delta_coords_toolbar)]
        added = flat and index == -1
        moved, taken = [], [None]

        def give_focus():
            if focus is None:
                current = QtWidgets.QApplication.focusWidget()
                if current is not None:
                    current.clearFocus()
            elif not sip.isdeleted(focus) and focus.isVisible():
                focus.setFocus()

        def watch(_index):
            moved.append(True)

        def show_earlier():
            untouched = QtWidgets.QApplication.focusWidget() is taken[0]
            if earlier is not None and not sip.isdeleted(earlier) and tabs.indexOf(earlier) != -1:
                tabs.setCurrentWidget(earlier)
            if added:
                tabs.removeTab(tabs.indexOf(target))
            for bar, was_hidden in bars:
                bar.setVisible(not was_hidden)
            if untouched:
                give_focus()

        if added:
            tabs.insertTab(0, target, _("Plot Area"))
            tabs.protectTab(0)
        elif not exists:
            try:
                app.on_3d_area()
            except Exception as err:
                app.log.error('CanvasCapture._show_view() 3D area --> %s' % err)
            target = app.area_3d_tab
            if app.plotcanvas3d is None:
                if tabs.indexOf(target) != -1:
                    # no canvas: drop the empty tab, as its close button does
                    tabs.removeTab(tabs.indexOf(target))
                    target.deleteLater()
                    app.area_3d_tab = QtWidgets.QWidget()
                show_earlier()
                return None, dict(status='error', code='canvas_unavailable', message=NO_3D)
        elif index == -1:
            tabs.addTab(target, _("Plot 3D"))
        tabs.setCurrentWidget(target)
        if tabs.currentWidget() is not target:
            # a running machine job switches back to the 3D tab
            show_earlier()
            return None, dict(status='error', code='busy', message=JOB_VIEW)
        give_focus()
        taken[0] = QtWidgets.QApplication.focusWidget()
        count = tabs.count()
        tabs.currentChanged.connect(watch)

        def restore():
            tabs.currentChanged.disconnect(watch)
            # a tab that the user selected or closed in the meantime stays
            if not moved and tabs.count() == count and not self._editing():
                show_earlier()
            elif added and tabs.currentWidget() is not target and tabs.indexOf(target) != -1:
                tabs.removeTab(tabs.indexOf(target))

        return restore, None

    def _project_canvas(self, size, allowed=None, view='current'):
        app = self.runner.editor.app
        hidden = dict(status='error', code='canvas_unavailable', message=HIDDEN_CANVAS)
        future = Future()
        restore = None
        if view == 'current':
            flat = not (app.plotcanvas3d is not None and
                        app.ui.plot_tab_area.currentWidget() is app.area_3d_tab)
        else:
            flat = view == '2d'
            if app.ui.isMinimized():
                future.set_result(hidden)
                return future
            if self.pending:
                raise RuntimeError('Capture already pending.')
            restore, error = self._show_view(flat)
            if error:
                future.set_result(error)
                return future
        canvas = app.plotcanvas if flat else app.plotcanvas3d
        draw = getattr(getattr(canvas, 'events', None), 'draw', None)
        native = getattr(canvas, 'native', None)
        # the first frame of a tab that was hidden can be empty or old: take the next one
        settle = [restore is not None]

        def shown():
            return native.isVisible() and not app.ui.isMinimized()

        def frame():
            if not self._permitted() or (allowed is not None and not allowed()):
                return self._denied()
            if not shown():
                return hidden
            if settle[0]:
                settle[0] = False
                self.draw.connect(self._painted, position='last')
                canvas.update()
                return None
            image = native.grabFramebuffer()
            if image.isNull():
                return dict(status='error', code='canvas_unavailable', message=NO_CANVAS)
            if max(image.width(), image.height()) > size:
                image = image.scaled(size, size, QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                                     QtCore.Qt.TransformationMode.SmoothTransformation)
            return self._project_result(image, _camera_bounds(canvas) if flat else None,
                                        view='2d' if flat else '3d')

        error = None
        if not isinstance(draw, EventEmitter) or not callable(getattr(native, 'grabFramebuffer', None)):
            error = dict(status='error', code='canvas_unavailable', message=NO_CANVAS)
        elif not shown():
            error = hidden
        if error:
            if restore:
                restore()
            future.set_result(error)
            return future
        if self.pending:
            raise RuntimeError('Capture already pending.')
        tabs = app.ui.plot_tab_area
        current, view_restore = tabs.currentWidget(), restore

        def changed(_index):
            if tabs.currentWidget() is not current:
                self._resolve(dict(status='error', code='stale_revision', message=INTERRUPTED))

        def finish():
            tabs.currentChanged.disconnect(changed)
            if view_restore:
                view_restore()

        # a tab of the user hides the canvas: end the wait now
        tabs.currentChanged.connect(changed)
        # The user's view is taken as it is, overlays included.
        return self._wait_frame(canvas, 5000, True, frame, hidden, restore=finish, message=INTERRUPTED)

    def _project_result(self, image, bounds, **extra):
        w, h = image.width(), image.height()
        units = self.runner.editor.app.app_units
        result = dict(status='ok', png=_png(image), units=units, width=w, height=h, **extra)
        if bounds is not None:
            result.update(bounds=bounds, bounds_units=units,
                          dx=(bounds[2] - bounds[0]) / w, dy=(bounds[3] - bounds[1]) / h)
        return self._publish(result)

    def cancel(self):
        if self.pending:
            self._resolve(self.interrupted)

    def discard(self, future):
        """Cancel the capture of this Future only; the capture of another caller stays."""
        if future is not None and self.pending is future:
            self.cancel()

    def _resolve(self, result):
        self.timeout.stop()
        self.readback.stop()
        self.draw.disconnect(self._painted)
        for layer in self.hidden:
            try:
                layer.visible = True
            except (ValueError, RuntimeError, TypeError, AttributeError):
                pass
        self.hidden.clear()
        future, self.pending = self.pending, None
        restore, self.restore = self.restore, None
        if restore:
            try:
                restore()
            except (RuntimeError, TypeError) as err:
                self.runner.editor.app.log.error('CanvasCapture._resolve() view --> %s' % err)
        r = self.runner
        if r.running and not r.timer.isActive() and (r._finishing or not r.paused or r._pending_steps):
            r.timer.start(0)
        if not future.cancelled():
            future.set_result(result)

    @staticmethod
    def validate(options):
        resolution = options.get('resolution', (1024, 1024))
        if not isinstance(resolution, (tuple, list)) or len(resolution) != 2 or any(
                type(v) is not int or not 0 < v <= 4096 for v in resolution):
            raise ValueError('Expected pixel width and height in 1–4096.')
        bounds = options.get('bounds')
        if bounds is not None and (not isinstance(bounds, (tuple, list)) or len(bounds) != 4 or
                                   any(type(v) not in (int, float) or not -float('inf') < v < float('inf')
                                       for v in bounds) or
                                   bounds[0] >= bounds[2] or bounds[1] >= bounds[3]):
            raise ValueError('Expected finite, increasing world bounds.')
        color = options.get('background', 'white')
        if not isinstance(color, str) or not QtGui.QColor.isValidColorName(color):
            raise ValueError('Invalid background color.')

    def checkpoint(self, policy):
        options = {k: v for k, v in policy.items() if k not in ('checkpoints', 'batch_end', 'validation_failure')}
        options.pop('_automatic_bounds', None)
        try:
            if options.get('bounds') is None:
                options['bounds'] = self.changes or self._camera_bounds()
                return self._capture_layers(self._visible(), _automatic_bounds=True, **options)
            return self.capture_layers(self._visible(), **options)
        except (ValueError, RuntimeError, AttributeError, TypeError, OverflowError) as exc:
            return dict(status='error', code='independent_render_unavailable', message=str(exc))

    def capture_area(self, bounds, resolution=(1024, 1024), **options):
        """Direct captures take bounds in native storage units (no conversion)."""
        self.runner._check(self.runner.session)
        if not self._permitted():
            return self._denied()
        return self.capture_layers(self._visible(), bounds=bounds, resolution=resolution, **options)

    def capture_object(self, name, **options):
        self.runner._check(self.runner.session)
        if not self._permitted():
            return self._denied()
        return self.capture_layers([name], **options)

    def capture_selection(self, **options):
        r = self.runner
        r._check(r.session)
        if not self._permitted():
            return self._denied()
        shown = {s: s.geo for s in r.editor.selected} if getattr(r, 'adapter', None) else r.editor.shown_geometries()
        bounds = _extent(g.bounds for s in r.editor.selected for g in _parts(shown.get(s)))
        options.pop('_automatic_bounds', None)
        return self._capture_layers(self._visible(), bounds=bounds, _automatic_bounds=True, **options)

    def capture_changes(self, **options):
        self.runner._check(self.runner.session)
        if not self._permitted():
            return self._denied()
        if self.changes is None:
            raise ValueError('No changes in this batch.')
        options.pop('_automatic_bounds', None)
        return self._capture_layers(self._visible(), bounds=self.changes, _automatic_bounds=True, **options)

    def capture_layers(self, names, bounds=None, resolution=(1024, 1024), grid=False, axes=False,
                       background='white', overlay=False):
        """Direct captures take bounds in native storage units (no conversion)."""
        return self._capture_layers(names, bounds=bounds, resolution=resolution, grid=grid, axes=axes,
                                     background=background, overlay=overlay)

    def _capture_layers(self, names, bounds=None, resolution=(1024, 1024), grid=False, axes=False,
                        background='white', overlay=False, *, _automatic_bounds=False):
        # Internal framing shared by the public strict capture_layers and the
        # inferred-bounds captures (selection/changes/checkpoint). Inferred
        # bounds come from geometry, so a horizontal/vertical path may have
        # equality on one axis; the aspect expansion below frames it. Public
        # callers never reach this with _automatic_bounds=True.
        r = self.runner
        r._check(r.session)
        if not self._permitted():
            return self._denied()
        if _automatic_bounds and bounds is not None:
            self.validate(dict(resolution=resolution, background=background))
            if (not isinstance(bounds, (tuple, list)) or len(bounds) != 4 or
                    any(type(v) not in (int, float) or not -float('inf') < v < float('inf')
                        for v in bounds) or bounds[0] > bounds[2] or bounds[1] > bounds[3]):
                raise ValueError('Expected finite, increasing world bounds.')
        else:
            self.validate(dict(bounds=bounds, resolution=resolution, background=background))
        objects = self._objects()
        if not isinstance(names, (list, tuple)) or not names:
            raise ValueError('Expected layer names.')
        layers = {}
        for name in names:
            if name == r.target and getattr(r, 'adapter', None):
                geometry = [s.geo for tool in r.storage.apertures.values() for s in tool['geometry']]
                layer = [(geo, None) for geo in _parts(geometry)]
            elif name == r.target:
                # The editor already subtracts later clears from dark records.
                # Clear outlines remain in the mapping but are not copper.
                geometry = [geo for shape, geo in r.editor.shown_geometries().items()
                            if not is_clear_record(shape.geo)]
                layer = [(geo, None) for geo in _parts(geometry)]
            elif name in objects and getattr(objects[name], 'kind', None) == 'cncjob':
                layer = _job_items(r.editor.app, objects[name])
            elif name in objects and hasattr(objects[name], 'solid_geometry'):
                layer = [(geo, None) for geo in _parts(objects[name].solid_geometry)]
            else:
                return dict(status='error', code='independent_render_unavailable', layer=name)
            layers[name] = layer
        if bounds is None:
            bounds = _extent(g.bounds for layer in layers.values() for g, _ in layer)
        painted = [(QtGui.QColor('#116644' if name == r.target else '#885533'), layer)
                   for name, layer in layers.items()]
        image, framed = _render(painted, bounds, resolution, background, grid, axes,
                                self.changes if overlay else None)
        return self._result(image, framed, list(layers), inspect=True)
