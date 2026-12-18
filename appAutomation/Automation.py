"""GUI-thread Gerber sessions. Live and animated execute return a growing result list.

Modes: live (default), animated (interval in milliseconds), instant.
The target is the name of the currently open Gerber editor object.
"""
from copy import deepcopy
from math import isfinite
from uuid import uuid4

from PyQt6 import QtCore
from shapely.geometry import Point, box
from vispy.util.event import EventEmitter

from appAutomation.CanvasCapture import CanvasCapture
from appAutomation.Inspector import QUERIES, get_shapes
from appAutomation.Operations import OPERATIONS, capture_policy, resolve, shapes
from appEditors.grb_operations import GerberStorage, shape_id


class Automation(QtCore.QObject):
    completed = QtCore.pyqtSignal(dict)
    finished = QtCore.pyqtSignal()
    colors = {'created': '#00CC00FF', 'deleted': '#FF0000FF', 'changed': '#FF8800FF',
              'inspection': '#00FFFFFF', 'error': '#FF0000FF'}

    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor
        self.session = None
        self._stopping = False
        self.epoch = 0
        self.font = None
        editor.history_changed.connect(self._history_changed)
        self.mode = 'live'
        self.interval = 250
        self.highlight = True
        self.overlay = None
        self.timer = QtCore.QTimer(self, singleShot=True)
        self.timer.timeout.connect(self._advance)
        self._draw = None
        self._pending_steps = 0
        self._finishing = False
        self._draw_timeout = QtCore.QTimer(self, singleShot=True)
        self._draw_timeout.timeout.connect(self._frame_ready)
        self.fade = QtCore.QTimer(self, singleShot=True)
        self.fade.timeout.connect(self._clear)
        self.capture = CanvasCapture(self)

    def _history_changed(self):
        if self.session and self.editor.history.pending is not self.pending:
            self._stop()
            self.session = None
            self._release()

    def _await_frame(self):
        # A zero timer can run several times before Qt delivers a paint. Wait
        # for VisPy's draw as well as the playback interval, in either order.
        draw = getattr(getattr(self.editor.canvas, 'events', None), 'draw', None)
        if isinstance(draw, EventEmitter):
            self._draw = draw
            draw.connect(self._frame_ready, position='last')
            # A hidden or suspended canvas may never draw. This is a watchdog,
            # not the playback clock; a normal frame releases the wait directly.
            self._draw_timeout.start(250)
            self.editor.canvas.update()

    def _disconnect_draw(self):
        self._draw_timeout.stop()
        if self._draw is not None:
            self._draw.disconnect(self._frame_ready)
            self._draw = None

    def _frame_ready(self, event=None):
        if self._draw is None:
            return
        self._disconnect_draw()
        # Never mutate the scene inside a draw callback.
        if self.running and not self.capture.pending and not self.timer.isActive() and (
                self._finishing or not self.paused or self._pending_steps):
            self.timer.start(0)

    def _release(self):
        self.storage = self.baseline = self.before = self.original = self.source = None
        self.items = self.results = self.aliases = None

    def _thread(self):
        if QtCore.QThread.currentThread() != self.editor.thread():
            raise RuntimeError('Automation requires the editor GUI thread.')

    def begin(self, target):
        self._thread()
        e = self.editor
        if self._stopping or self.session or e.app.call_source != 'grb_editor' or e.in_action or e.gerber_obj is None or \
                not isinstance(target, str) or not target or target != e.gerber_obj.obj_options['name']:
            raise ValueError('Expected an idle, open Gerber target.')
        self.pending = e.history.reserve()
        if self.pending is None:
            raise RuntimeError('Gerber editor is busy.')
        self.source = e.gerber_obj
        self.target = target
        self.baseline = e.storage_dict
        self.before = e.history.state()
        self.original = {}
        for shape in shapes(self.baseline):
            shape_id(shape)
            self.original[shape] = shape.geo
        # Native edits replace record dictionaries rather than mutating them.
        # Retain the original lists for prior history entries and editor tool references.
        e.storage_dict = {key: dict(tool, geometry=list(tool['geometry'])) for key, tool in self.baseline.items()}
        self.storage = GerberStorage(e.storage_dict, e.app, e.units)
        self.session = uuid4().hex
        self.revision = 0
        self.capture.changes = None
        self.epoch += 1
        self.running = self.paused = False
        self._needs_plot = False
        return self.session

    def _check(self, session, restoring=False):
        self._thread()
        e = self.editor
        if self._stopping or not self.session or session != self.session or e.history.pending is not self.pending or \
                e.gerber_obj is not self.source or e.storage_dict is not self.storage.apertures or \
                self.pending[1:] != (e.history.session, e.geometry_revision):
            raise ValueError('Stale automation session or editor target.')
        if not restoring and (e.app.call_source != 'grb_editor' or e.units != self.storage.units or
                              self.source.obj_options['name'] != self.target):
            raise ValueError('Stale automation session or editor target.')

    def query(self, session, request):
        self._check(session)
        if not isinstance(request, dict) or request.get('session') != session or \
                request.get('target') != self.target or type(request.get('expected_revision')) is not int or \
                request['expected_revision'] != self.revision or not isinstance(request.get('units'), str) or \
                request['units'].upper() not in ('MM', 'IN', 'INCH') or not isinstance(request.get('op'), str):
            return dict(status='error', code='invalid_request', message='Check session, target, revision and units.',
                        revision=self.revision)
        name = request['op']
        params = request.get('params', {})
        if not isinstance(params, dict) or 'units' in params:
            result = dict(status='error', code='invalid_params', message='Supply units at request level only.')
        elif name == 'get_selection' and not params:
            result = get_shapes(self.storage, dict(ids=[shape_id(s) for s in self.editor.selected],
                                                   units=request['units']))
        elif name == 'get_objects' and not params:
            objects = self.editor.app.collection.get_list()
            result = dict(status='ok', objects=[obj.obj_options['name'] for obj in objects])
        elif name in QUERIES:
            result = QUERIES[name](self.storage, dict(params, units=request['units']))
        else:
            result = dict(status='error', code='invalid_query', message='Unsupported Gerber query.')
        return dict(result, target=self.target, revision=self.revision, units=request['units'])

    def execute(self, session, request):
        self._check(session)
        if self.running or self.capture.pending:
            raise RuntimeError('A batch is already running.')
        if self.mode not in ('live', 'animated', 'instant') or not isinstance(request, dict) or \
                request.get('session') != session or request.get('target') != self.target or \
                type(request.get('expected_revision')) is not int or request['expected_revision'] != self.revision or \
                not isinstance(request.get('units'), str) or request['units'].upper() not in ('MM', 'IN', 'INCH') or \
                not isinstance(request.get('operations'), list) or not request['operations']:
            return [self._error(0, 'invalid_request', 'Check mode, session, target, revision, units and operations.')]
        try:
            self.policy = capture_policy(request)
            self.capture.validate(self.policy)
        except ValueError as exc:
            return [self._error(0, 'invalid_request', str(exc))]
        self.capture.changes = None
        self.epoch += 1
        self.items = deepcopy(request['operations'])
        self.units = request['units']
        self.aliases = {}
        self.results = results = []
        self._index = 0
        self._batch_mode = self.mode
        self.frame = 0
        self.running = True
        self.paused = False
        if self._batch_mode == 'animated':
            self.timer.start(self.interval)
        elif self._batch_mode == 'live':
            self._tick()
        else:
            self._run_instant()
        return results

    def _advance(self):
        if self._batch_mode == 'instant' and not self.paused:
            self._run_instant()
        else:
            self._tick()

    def _run_instant(self):
        epoch = self.epoch
        while self.running and not self.paused and not self.capture.pending and epoch == self.epoch:
            self._tick()

    def _flush(self):
        if self._needs_plot and self.editor.history.pending is self.pending:
            self._needs_plot = False
            self.editor.plot_all()

    def _error(self, index, code, message):
        self._clear()
        self.editor.app.inform.emit('[ERROR_NOTCL] ' + message)
        return dict(status='error', index=index, code=code, message=message, revision=self.revision)

    def _clear(self):
        self.fade.stop()
        if self.overlay is not None:
            self.overlay.clear(update=True)

    def _show(self, geometry, kind, preview=False):
        self._clear()
        if geometry is None or not (self.highlight or preview):
            return
        if self.overlay is None:
            self.overlay = self.editor.canvas.new_shape_collection(layers=1)
        color = self.colors[kind]
        self.overlay.add(shape=geometry, color=color, face_color=color[:7] + '66', layer=0, update=True)
        if not preview:
            self.fade.start(350)

    def inspect(self, session, identity, kind='inspection'):
        self._check(session)
        for shape in shapes(self.storage.apertures):
            if shape_id(shape) == identity:
                self._show(shape.geo.get('solid', shape.geo.get('clear')), kind)
                return
        raise ValueError('Shape not found in this layer.')

    def _preview(self, name, params):
        if name == 'delete_shape' and not self.frame and self.highlight:
            self.inspect(self.session, params.get('id'), 'deleted')
            self.frame = 1
            return True
        if name != 'add_track':
            return False
        points = params.get('points')
        if not isinstance(points, (list, tuple)) or len(points) < 2:
            return False
        # A single segment has no shorter prefix: preview it before insertion.
        if self.frame >= max(1, len(points) - 2):
            return False
        scratch = GerberStorage({}, self.editor.app, self.storage.units)
        segment = dict(params, points=points[:self.frame + 2])
        if OPERATIONS[name](scratch, segment)['status'] != 'ok':
            return False
        self._show(next(shapes(scratch.apertures)).geo['solid'], 'created', preview=True)
        self.frame += 1
        return True

    def _mark_failure(self, params):
        """Only mark a known location; never blame the previous successful shape."""
        xy = params.get('position', params.get('center'))
        if not isinstance(xy, (list, tuple)) or len(xy) != 2:
            return
        scale = (1 if self.units.upper() == 'MM' else 25.4) / (1 if self.storage.units == 'MM' else 25.4)
        try:
            if all(type(v) in (float, int) and isfinite(v * scale) for v in xy):
                self._show(Point(xy[0] * scale, xy[1] * scale).buffer(0.5 * scale), 'error')
        except OverflowError:
            return

    def _finish(self):
        self._finishing = False
        self._pending_steps = 0
        self.running = False
        self.finished.emit()

    def _tick(self, stepping=False):
        if not self.running:
            return
        if stepping:
            self._pending_steps += 1
        if self._draw is not None or self.capture.pending:
            return
        if self._finishing:
            self._finish()
            return
        stepping = self._pending_steps > 0
        if stepping:
            self._pending_steps -= 1
        elif self.paused:
            return
        index = self._index
        epoch = self.epoch
        params = {}
        try:
            self._check(self.session)
            name, params, alias = resolve(self.items[index], self.aliases, self.units)
            if self._batch_mode == 'animated' and not stepping and self._preview(name, params):
                self._await_frame()
                self.timer.start(self.interval)
                return
            if name == 'add_text':
                if self.font is None:
                    from appParsers.ParseFont import ParseFont
                    self.font = ParseFont(self.editor.app)
                    self.font.get_fonts_by_types()
                self.storage.font = self.font
            result = OPERATIONS[name](self.storage, params)
        except ValueError as exc:
            result = dict(status='error', code='invalid_operation', message=str(exc))
        self._clear()
        self.frame = 0
        failed = result['status'] != 'ok'
        if failed:
            result.update(self._error(index, result['code'], result['message']))
            self._mark_failure(params)
        else:
            self.revision += 1
            if result['bounds'] is not None:
                self.capture.include(result['bounds'])
            result.update(index=index, revision=self.revision)
            if alias:
                self.aliases[alias] = result['created'][0]
            if result['deleted']:
                self.editor.selected = [s for s in self.editor.selected if shape_id(s) not in result['deleted']]
            if self._batch_mode == 'instant':
                self._needs_plot = True
            else:
                self.editor.plot_all()
                if result['created']:
                    self.inspect(self.session, result['created'][0], 'created')
                elif result['changed']:
                    self.inspect(self.session, result['changed'][0], 'changed')
                elif result['deleted']:
                    self._show(box(*result['bounds']), 'deleted')
        self.results.append(result)
        self._index += 1
        done = failed or self._index == len(self.items)
        # A finished slot can immediately submit another batch. Its first
        # mutation must not overtake this batch's last visible frame.
        self._finishing = done
        if not failed and self._batch_mode != 'instant':
            self._await_frame()
        if done or stepping:
            self._flush()
        if index in self.policy.get('checkpoints', ()) or (done and self.policy.get('batch_end')) or (
                failed and self.policy.get('validation_failure')):
            result['capture'] = self.capture.checkpoint(self.policy)
        self.completed.emit(result)
        if epoch != self.epoch or not self.running:
            return
        if done:
            if self._draw is None and not self.capture.pending:
                self._finish()
        elif not self.paused and self._batch_mode != 'instant':
            self.timer.start(self.interval if self._batch_mode == 'animated' else 0)

    def pause(self):
        self._check(self.session)
        if self._finishing:
            return
        self.timer.stop()
        self._pending_steps = 0
        self.paused = True
        self._clear()
        self._flush()

    def step(self):
        self._check(self.session)
        if self._finishing:
            return
        if not self.paused:
            self.pause()
        self._tick(stepping=True)

    def resume(self):
        self._check(self.session)
        if self._finishing:
            return
        self.paused = False
        if self.running:
            if self._batch_mode == 'instant':
                self._run_instant()
            else:
                self.timer.start(self.interval if self._batch_mode == 'animated' else 0)

    def stop(self):
        self._check(self.session)
        self._stop()
        self._flush()

    def _stop(self):
        self.timer.stop()
        self._disconnect_draw()
        self._pending_steps = 0
        self._finishing = False
        self.epoch += 1
        self.running = False
        self._clear()
        # Future callbacks run synchronously, before the caller can restore storage.
        self._stopping = True
        try:
            self.capture.cancel()
        finally:
            self._stopping = False

    def _restore(self, session):
        self._check(session, restoring=True)
        self._stop()
        e = self.editor
        e.storage_dict = self.baseline
        for shape, geo in self.original.items():
            shape.geo = geo
        e.history.restore_state(self.before)
        e.history.pending = None
        self.session = None
        self.original.clear()

    def rollback(self, session):
        self._restore(session)
        self._release()
        self.editor.history.refresh()
        self.editor.history.notify()

    def cancel(self):
        self.rollback(self.session)

    def commit(self, session):
        self._check(session)
        if self.running:
            raise RuntimeError('Finish or stop the batch before committing.')
        e = self.editor
        updated = {shape: shape.geo for shape, old in self.original.items() if shape.geo is not old}
        selected = list(e.selected)
        self._restore(session)
        with e.history.operation('Automation') as accepted:
            if not accepted:
                raise RuntimeError('Gerber editor is busy.')
            e.history.capture(e.storage_dict, updated)
            for shape, geo in updated.items():
                shape.geo = geo
            for key in e.storage_dict.keys() - self.storage.apertures.keys():
                del e.storage_dict[key]
            for key, tool in self.storage.apertures.items():
                if key in e.storage_dict and e.storage_dict[key].keys() == tool.keys() and all(
                        e.storage_dict[key][k] == v for k, v in tool.items() if k != 'geometry'):
                    e.storage_dict[key]['geometry'][:] = tool['geometry']
                else:
                    e.storage_dict[key] = tool
            e.selected = selected
        self._release()
        e.history.refresh()
