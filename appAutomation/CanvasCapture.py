"""Visible framebuffer capture and independent, axis-aligned Qt geometry views."""
from concurrent.futures import Future
from math import ceil, floor, isfinite, log10

from PyQt6 import QtCore, QtGui
from vispy.util.event import EventEmitter

from appEditors.appGerberEditor import is_clear_record
from defaults import AppDefaults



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


class CanvasCapture:
    def __init__(self, runner):
        self.runner = runner
        self.pending = None
        self.changes = None
        self.timeout = QtCore.QTimer(runner, singleShot=True)
        self.timeout.timeout.connect(lambda: self._resolve(dict(status='error', code='timeout')))
        self.readback = QtCore.QTimer(runner, singleShot=True)
        self.readback.timeout.connect(self._grab)

    def include(self, bounds):
        self.changes = _extent([self.changes, bounds]) if self.changes else tuple(bounds)

    @staticmethod
    def pixel_to_world(frame, u, v):
        left, _, _, top = frame['bounds']
        return left + (u + 0.5) * frame['dx'], top - (v + 0.5) * frame['dy']

    def _result(self, image, bounds, layers, *, inspect=False):
        buffer = QtCore.QBuffer()
        buffer.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
        if not image.save(buffer, 'PNG'):
            raise ValueError('PNG encoding failed.')
        w, h = image.width(), image.height()
        result = dict(status='ok', png=bytes(buffer.data()), target=self.runner.target,
                      revision=self.runner.revision, units=self.runner.storage.units,
                      bounds=bounds, bounds_units=self.runner.storage.units,
                      width=w, height=h, layers=layers,
                      dx=(bounds[2] - bounds[0]) / w, dy=(bounds[3] - bounds[1]) / h)
        # A framebuffer grab updates the preview, not the area under inspection.
        try:
            self.runner.latest_capture = result
        except AttributeError:
            pass
        if inspect:
            self.runner._inspect_bounds(bounds)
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
        self.pending = future
        self.revision = revision
        self.session = r.session
        self.draw = draw
        self.overlay = overlay
        self.hidden = []
        self.timeout.start(timeout)
        try:
            self._hide_overlays()
            draw.connect(self._painted, position='last')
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
        r = self.runner
        canvas = r.editor.canvas
        try:
            if self.session != r.session or self.revision != r.revision:
                self.cancel()
                return
            r._check(self.session)
            if not self._permitted():
                self._resolve(self._denied())
                return
            if not canvas.native.isVisible():
                return
            # A query may have created an overlay since the draw request.
            if self._hide_overlays():
                self.draw.connect(self._painted, position='last')
                canvas.update()
                return
            image = canvas.native.grabFramebuffer()
            result = self._result(image, self._camera_bounds(), self._visible())
        except (ValueError, RuntimeError, AttributeError, TypeError):
            result = dict(status='error', code='canvas_unavailable')
        self._resolve(result)

    def _camera_bounds(self):
        canvas = self.runner.editor.canvas
        left, top = canvas.translate_coords((0, 0))[:2]
        right, bottom = canvas.translate_coords(canvas.size)[:2]
        return tuple(map(float, (left, bottom, right, top)))

    def cancel(self):
        if self.pending:
            self._resolve(dict(status='error', code='stale_revision'))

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
                job = objects[name]
                parsed = [entry for tool in (getattr(job, 'tools', None) or {}).values()
                          if isinstance(tool, dict) for entry in tool.get('gcode_parsed') or () if entry.get('geom')]
                if not parsed:
                    parsed = [entry for entry in getattr(job, 'gcode_parsed', ()) or () if entry.get('geom')]
                layer = []
                if parsed:
                    colors = {'travel': _color(r.editor.app, 'cncjob_travel_line'),
                              'cut': _color(r.editor.app, 'cncjob_plot_line')}
                    layer = [(geo, colors.get(_kind(entry))) for entry in parsed
                             for geo in _parts(entry['geom'])]
                if not layer:
                    layer = [(geo, None) for geo in _parts(getattr(job, 'solid_geometry', None))]
            elif name in objects and hasattr(objects[name], 'solid_geometry'):
                layer = [(geo, None) for geo in _parts(objects[name].solid_geometry)]
            else:
                return dict(status='error', code='independent_render_unavailable', layer=name)
            layers[name] = layer
        if bounds is None:
            bounds = _extent(g.bounds for layer in layers.values() for g, _ in layer)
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
            for name, layer in layers.items():
                default = QtGui.QColor('#116644' if name == r.target else '#885533')
                color = None
                for geo, selected in layer:
                    selected = default if selected is None else selected
                    if selected != color:
                        color = selected
                        painter.setPen(QtGui.QPen(color, 0))
                    self._paint(painter, geo, color)
            if overlay and self.changes:
                x, y, x1, y1 = self.changes
                painter.setPen(QtGui.QPen(QtGui.QColor('orange'), 0))
                painter.drawRect(QtCore.QRectF(x, y, x1 - x, y1 - y))
        return self._result(image, (left, bottom, right, top), list(layers), inspect=True)

    @staticmethod
    def _paint(painter, geo, color):
        path = QtGui.QPainterPath()
        polygon = geo.geom_type == 'Polygon'
        for ring in [geo.exterior, *geo.interiors] if polygon else [geo]:
            points = QtGui.QPolygonF([QtCore.QPointF(*p[:2]) for p in ring.coords])
            if polygon:
                path.addPolygon(points)
            elif len(points) == 1:
                painter.drawPoint(points[0])
            else:
                painter.drawPolyline(points)
        if polygon:
            painter.fillPath(path, color)
