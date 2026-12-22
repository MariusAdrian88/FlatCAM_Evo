"""GUI-thread editor sessions. Live and animated execute return a growing result list.

Modes: live (default), animated (interval in milliseconds), instant.
The target is the name of the currently open editor object.
"""
from copy import deepcopy
from math import isfinite
from uuid import uuid4

from PyQt6 import QtCore
from shapely.geometry import Point, box
from vispy.util.event import EventEmitter

from appAutomation.CanvasCapture import CanvasCapture
from appAutomation.Inspector import QUERIES, get_shapes
from appAutomation.Operations import OPERATIONS, bind_outputs, capture_policy, resolve, shapes
from appAutomation.Recorder import EditDelta, Recorder, prepare, references, resolution
from appEditors.grb_operations import GerberStorage, shape_id
from appEditors.removed_object import edited_object_is_removed

PERMISSIONS = ('inspect', 'capture', 'create', 'modify', 'remove_shape', 'delete_object', 'save_file',
               'read_file', 'manage_project', 'settings', 'machine')
OPERATION_PERMISSION = {
    'snap_to_grid': 'modify', 'transcode_aperture': 'modify', 'difference_keep': 'modify',
    'clip': 'modify', 'clip_replace_pad': 'modify', 'stretch': 'modify', 'drawn_pads_to_flashes': 'modify',
    'renumber_apertures': 'modify', 'round_sizes': 'modify', 'delete_marked_polygons': 'remove_shape',
    'erase': 'modify', 'polygonize': 'modify', 'merge_duplicate_apertures': 'modify',
    'add_semidisc': 'create', 'snowman_fillets': 'create', 'delete_by_size': 'remove_shape',
    'resize_circles': 'modify', 'cut_path': 'modify', 'subtract_keep': 'modify', 'stamp_copies': 'create',
    'circular_array': 'create', 'paint': 'create',
    'delete_unused_apertures': 'remove_shape', 'join_shapes': 'modify', 'split_shape': 'modify',
    'add_elbow': 'create', 'select_by_size': 'modify', 'invert_selection': 'modify',
    'bend': 'modify', 'buffer': 'create', 'simplify': 'modify', 'explode': 'modify',
    'split_path': 'modify', 'join_paths': 'modify', 'union': 'modify', 'intersection': 'modify',
    'difference': 'modify',
    'add_aperture': 'create', 'edit_aperture': 'modify', 'buffer_shape': 'modify',
    'edit_slot': 'modify', 'select_features': 'modify',
    'add_circle': 'create', 'array': 'create', 'replace_path': 'modify',
    'edit_vertex': 'modify', 'insert_vertex': 'modify', 'delete_vertex': 'modify',
    'scale': 'modify', 'resize_feature': 'modify', 'resize_tool': 'modify', 'delete_tool': 'remove_shape',
    'add_path': 'create', 'select_shape': 'modify',
    'add_tool': 'create', 'add_drill': 'create', 'add_slot': 'create',
    'add_pad': 'create', 'add_track': 'create', 'add_region': 'create', 'add_polygon': 'create',
    'add_rectangle': 'create', 'add_arc': 'create', 'add_text': 'create', 'duplicate': 'create',
    'move_shape': 'modify', 'resize_pad': 'modify', 'change_track_width': 'modify',
    'rotate': 'modify', 'mirror': 'modify',
    'delete_shape': 'remove_shape', 'delete_aperture': 'remove_shape',
}


def operation_permissions(name):
    primary = OPERATION_PERMISSION[name]
    if name in ('join_shapes', 'merge_duplicate_apertures', 'difference_keep'):
        return primary, 'remove_shape'
    if name in ('split_shape', 'clip'):
        return primary, 'create'
    if name in ('join_paths', 'split_path', 'explode', 'union', 'intersection', 'difference',
                'erase', 'polygonize', 'clip_replace_pad', 'cut_path', 'subtract_keep'):
        return primary, 'remove_shape', 'create'
    return (primary,)


def _unit_factor(source_units, storage_units):
    # The grb_operations factor: multiply a request-unit value by this to get storage units.
    units = {'MM': 1.0, 'IN': 25.4, 'INCH': 25.4}
    return units[str(source_units).upper()] / units[str(storage_units).upper()]


def view_rect(bounds, units):
    """The camera rectangle [x, y, width, height] that shows the bounds."""
    left, bottom, right, top = bounds
    # a horizontal or vertical line has no height or width: the view needs a size, at least 1 mm
    least = max(0.1 * max(right - left, top - bottom), 1.0 if units.upper() == 'MM' else 1 / 25.4)
    width, height = max(right - left, least), max(top - bottom, least)
    return [(left + right - width) / 2, (bottom + top - height) / 2, width, height]


class Automation(QtCore.QObject):
    completed = QtCore.pyqtSignal(dict)
    captured = QtCore.pyqtSignal(dict)
    finished = QtCore.pyqtSignal()
    started = QtCore.pyqtSignal(str)
    ended = QtCore.pyqtSignal()
    colors = {'created': '#00CC00FF', 'deleted': '#FF0000FF', 'changed': '#FF8800FF',
              'inspection': '#00FFFFFF', 'error': '#FF0000FF'}

    def __init__(self, editor):
        super().__init__(editor)
        self.editor = editor
        self.gerber_editor = editor
        self.adapter = None
        self.operations = OPERATIONS
        self.session = None
        self._stopping = False
        self.running = self.paused = False
        self.epoch = 0
        self.font = None
        self.recording = None
        self.replay_units = None
        editor.history_changed.connect(self._history_changed)
        self.mode = 'live'
        self.interval = 250
        self.highlight = True
        self.permissions = {key: False for key in PERMISSIONS}
        self.replay_permissions = dict(create=False, modify=False, remove_shape=False, capture=False)
        self.external = False
        self.external_session = None
        self.ended.connect(self.release_external)
        self.grouped_undo = True
        self._session_grouped = True
        self._snapshots = []
        self.follow = False
        self.outline_enabled = False
        self.inspection_bounds = None
        self.completed.connect(self._inspect_result)
        self.outline_bounds = None
        self.outline_layer = None
        self.completed_log = []
        self.latest_capture = None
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

    def release_external(self):
        if self.external_session:
            self.external_session = None
            self.external = False

    def _history_changed(self):
        if self.session and not self.adapter and self.editor.history.pending is not self.pending:
            self._stop()
            self.session = None
            self._release()
            self.ended.emit()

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
        self.replay_units = None
        self._review_selection = []
        self._review_tools = self._review_geos = None
        self._log = None
        self.storage = self.baseline = self.before = self.original = self.source = None
        self.items = self.results = self.aliases = None
        self._snapshots = []

    def _thread(self):
        if QtCore.QThread.currentThread() != self.editor.thread():
            raise RuntimeError('Automation requires the editor GUI thread.')

    def _target_adapter(self):
        app = self.gerber_editor.app
        if app.call_source == 'geo_editor':
            from appAutomation.EditorTargets import GeometryTarget
            return GeometryTarget(app.geo_editor)
        if app.call_source == 'exc_editor':
            from appAutomation.EditorTargets import ExcellonTarget
            return ExcellonTarget(app.exc_editor)
        return None

    def begin(self, target):
        self._thread()
        if self._stopping or self.session:
            raise ValueError('An automation session is already active.')
        adapter = self._target_adapter()
        if adapter:
            if adapter.editor.in_action or adapter.source is None or not isinstance(target, str) or not target or \
                    target != adapter.source.obj_options['name']:
                raise ValueError('Expected an idle, open editor target.')
            log = Recorder(adapter)
            adapter.reserve()
            self.editor = adapter.editor
            self.adapter = adapter
            self.operations = adapter.operations
            self.source = adapter.source
            self.target = target
            self.baseline = adapter.baseline
            self.original = {shape: shape.geo for shape in shapes(self.baseline)}
            self.storage = adapter
        else:
            log = self._begin_gerber(target)
        return self._start_session(log)

    def _begin_gerber(self, target):
        e = self.editor
        if self._stopping or self.session or e.app.call_source != 'grb_editor' or e.in_action or e.gerber_obj is None or \
                not isinstance(target, str) or not target or target != e.gerber_obj.obj_options['name']:
            raise ValueError('Expected an idle, open Gerber target.')
        if not getattr(e, 'load_ready', True):
            raise ValueError('Gerber load incomplete or failed. Wait for completion or reopen the layer.')
        log = Recorder(GerberStorage(e.storage_dict, e.app, e.units))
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
        return log

    def _start_session(self, log):
        self._log = log
        self.recording = None
        self._review_tools = self._review_geos = None
        self.replay_units = None
        self.session = uuid4().hex
        self.revision = 0
        self._session_grouped = bool(self.grouped_undo)
        self._snapshots = []
        # Session-scoped activity: the log and the retained preview reset per session.
        self.completed_log.clear()
        self.latest_capture = None
        self.inspection_bounds = None
        self.clear_outline()
        self.capture.changes = None
        self.epoch += 1
        self.running = self.paused = False
        self._needs_plot = False
        self.started.emit(self.session)
        return self.session

    def _check(self, session, restoring=False):
        self._thread()
        e = self.editor
        # a removed object has no options left to compare
        if not restoring and self.source is not None and edited_object_is_removed(e.app):
            raise ValueError('Stale automation session or editor target.')
        if self.adapter:
            if self._stopping or not self.session or session != self.session or not self.adapter.current() or \
                    self.source is not self.adapter.source or not restoring and (
                        e.app.call_source != self.adapter.call_source or e.units != self.storage.units or
                        self.source.obj_options['name'] != self.target or e.in_action):
                raise ValueError('Stale automation session or editor target.')
            return
        if self._stopping or not self.session or session != self.session or e.history.pending is not self.pending or \
                e.gerber_obj is not self.source or e.storage_dict is not self.storage.apertures or \
                self.pending[1:] != (e.history.session, e.geometry_revision):
            raise ValueError('Stale automation session or editor target.')
        if not restoring and (e.app.call_source != 'grb_editor' or e.units != self.storage.units or
                              self.source.obj_options['name'] != self.target):
            raise ValueError('Stale automation session or editor target.')
        if not restoring and self.external_session and e.in_action:
            raise ValueError('Finish the active drawing before continuing automation.')

    def permitted(self, category):
        return not self.external or bool(self.permissions.get(category, False))

    def _denied(self, category, message):
        return dict(status='error', code='permission_denied', message=message, revision=self.revision)

    def _query_outline_bounds(self, name, params, result, units):
        # The inspected area in storage coordinates: the request itself for area/point
        # queries (even when empty), otherwise the returned bounds converted back.
        if result.get('status') != 'ok':
            return None
        scale = _unit_factor(units, getattr(self.storage, 'units', 'MM'))

        def convert(bounds):
            if not isinstance(bounds, (list, tuple)) or len(bounds) != 4 or \
                    any(type(v) not in (int, float) or not isfinite(v) for v in bounds):
                return None
            return tuple(float(v) * scale for v in bounds)

        def extent(boxes):
            boxes = [box for box in boxes if box]
            if not boxes:
                return None
            return convert((min(b[0] for b in boxes), min(b[1] for b in boxes),
                            max(b[2] for b in boxes), max(b[3] for b in boxes)))

        if name == 'find_in_area':
            return convert(params.get('bounds'))
        if name == 'find_at':
            found = extent([shape.get('bounds') for shape in result.get('shapes', [])])
            if found is not None:
                return found
            point = params.get('position')
            if isinstance(point, (list, tuple)) and len(point) == 2 and \
                    all(type(v) in (int, float) and isfinite(v) for v in point):
                return convert((point[0] - 0.5, point[1] - 0.5, point[0] + 0.5, point[1] + 0.5))
            return None
        found = convert(result.get('bounds'))
        return found if found is not None else extent(
            [shape.get('bounds') for shape in result.get('shapes', [])])

    def query(self, session, request):
        self._check(session)
        if not self.permitted('inspect'):
            units = request.get('units') if isinstance(request, dict) else None
            # Never echo unvalidated units back to an unauthorized caller.
            echo = units if isinstance(units, str) and units.upper() in ('MM', 'IN', 'INCH') else None
            result = self._denied('inspect', 'Inspection is not permitted.')
            return dict(result, target=self.target, units=echo, bounds_units=echo)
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
        elif self.adapter:
            result = self.adapter.inspect(name, params, _unit_factor(self.storage.units, request['units']))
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
        if self.permitted('inspect'):
            bounds = self._query_outline_bounds(name, params, result, request['units'])
            self._inspect_bounds(bounds)
        # Inspector coordinates (bounds, violations distances) are in request units.
        extra = {'violations_units': request['units']} if 'violations' in result else {}
        return dict(result, target=self.target, revision=self.revision, units=request['units'],
                    bounds_units=request['units'], **extra)

    def record(self, session):
        """Select the whole session for saving and return a snapshot through the current step."""
        self._check(session)
        self._log.validate_resolution()
        self.recording = self._log
        return deepcopy(self.recording.data)

    def save_recording(self, path):
        self._thread()
        if self.recording is None:
            raise ValueError('Select Record during a session first.')
        self.recording.save_recording(path)

    def _font(self):
        if self.font is None:
            from appParsers.ParseFont import ParseFont
            self.font = ParseFont(self.editor.app)
            self.font.get_fonts_by_types()
        return self.font

    def _replay_permitted(self, name):
        if self.external or (name != 'capture' and name not in OPERATION_PERMISSION):
            return False
        categories = ('capture',) if name == 'capture' else operation_permissions(name)
        return all(self.replay_permissions.get(category, False) for category in categories)

    def _checkpoint_policy(self, index):
        policy = dict(self.policy)
        options = policy.pop('checkpoint_options', {}).get(index)
        if options:
            policy.update(options)
        return policy

    def replay(self, recording, target):
        self._thread()
        if self.session or self.external or self.editor.in_action or self.mode not in ('instant', 'live', 'animated'):
            raise ValueError('Replay requires an idle local editor.')
        adapter = self._target_adapter()
        editor = adapter.editor if adapter else self.gerber_editor
        items, units, checkpoints, checkpoint_options = prepare(
            recording, editor, self._replay_permitted, self._font, adapter)
        # Stored bounds are already in storage units and prepare() checked the recording
        # units against this editor, so validate the macro's options only, never convert again.
        for options in checkpoint_options.values():
            self.capture.validate(options)
        self.begin(target)
        self.policy = {'checkpoints': checkpoints, 'checkpoint_options': checkpoint_options}
        self._review_selection = list(self.editor.selected)
        return self._start(items, units[0], units)

    def step_back(self):
        self._check(self.session)
        if self.replay_units is None or not self._snapshots or self.external:
            raise ValueError('No previous replay step.')
        self._stop()
        delta = self._snapshots.pop()
        delta.apply(self.storage.apertures, False)
        delta.apply(self._review_tools, False, self._review_geos)
        if self.adapter:
            self.adapter.selected = delta.previous_selection
            self.adapter.sync()
        else:
            self.editor.selected = [shape for shape in self._review_selection if shape in self._review_geos]
        self._index = len(self._snapshots)
        self.revision += 1
        del self.results[self._index:]
        del self.completed_log[self._index:]
        self._log.truncate(self._index)
        self.aliases = references(self.baseline)
        for i, result in enumerate(self.results):
            bind_outputs(self.aliases, self.items[i].get('as'), result)
        self.frame = 0
        self.capture.changes = None
        self.latest_capture = None
        self.inspection_bounds = None
        self.clear_outline()
        self.running = self.paused = True
        self.editor.plot_all()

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
        if self.external:
            aliases = {}
            for index, item in enumerate(request['operations']):
                name = item.get('op') if isinstance(item, dict) else None
                if isinstance(name, str) and name not in self.operations:
                    return [self._error(index, 'unsupported_operation', 'Unsupported operation for this target.')]
                try:
                    name, _, alias = resolve(item, aliases, request['units'], self.operations)
                except ValueError as exc:
                    return [self._error(index, 'invalid_operation', str(exc))]
                if alias:
                    aliases[alias] = alias
                if name not in OPERATION_PERMISSION or not all(self.permitted(p) for p in operation_permissions(name)):
                    return [self._error(index, 'permission_denied',
                                        'Operation %s is not permitted.' % (name or 'unknown'))]
        try:
            self.policy = capture_policy(request)
            self.capture.validate(self.policy)
        except ValueError as exc:
            return [self._error(0, 'invalid_request', str(exc))]
        if self.policy.get('bounds') is not None:
            # Request capture bounds are in request units; checkpoints crop in native
            # storage units, so convert exactly once here (internal bounds stay native).
            # The converted bounds are validated again BEFORE anything is queued or
            # mutated: a finite request bound can overflow to infinity in conversion.
            factor = _unit_factor(request['units'], self.storage.units)
            converted = tuple(float(v) * factor for v in self.policy['bounds'])
            try:
                self.capture.validate({'bounds': converted})
            except (ValueError, OverflowError) as exc:
                return [self._error(0, 'invalid_request', str(exc))]
            self.policy['bounds'] = converted
        if self.replay_units is not None and self._session_grouped:
            self._snapshots.clear()
        return self._start(deepcopy(request['operations']), request['units'])

    def _start(self, items, units, replay_units=None):
        self.capture.changes = None
        self.epoch += 1
        self.items = items
        self.units = units
        self.replay_units = replay_units
        if (replay_units or not self._session_grouped) and self._review_tools is None:
            self._review_tools = {key: dict(tool, geometry=list(tool['geometry']))
                                  for key, tool in self.baseline.items()}
            self._review_geos = dict(self.original)
        self.aliases = references(self.baseline) if replay_units else {}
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
            # Keep instant rendering coalesced, but let Qt deliver transport loss
            # and local stop/revocation between external writes.
            if self.external_session and self.running and epoch == self.epoch:
                self.timer.start(0)
                return

    def _flush(self):
        if self._needs_plot and (self.adapter.current() if self.adapter else self.editor.history.pending is self.pending):
            self._needs_plot = False
            self.editor.plot_all()

    def _error(self, index, code, message):
        self._clear()
        self.editor.app.inform.emit('[ERROR_NOTCL] ' + message)
        return dict(status='error', index=index, code=code, message=message, revision=self.revision,
                    bounds_units=getattr(getattr(self, 'storage', None), 'units', None))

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
                self._show(shape.geo if self.adapter else shape.geo.get('solid', shape.geo.get('clear')), kind)
                return
        raise ValueError('Shape not found in this layer.')

    def _follow(self, bounds):
        canvas = getattr(self.editor, 'canvas', None)
        # The production PlotCanvas camera is canvas.view.camera; fall back to canvas.camera.
        camera = getattr(getattr(canvas, 'view', None), 'camera', None) or \
            getattr(canvas, 'camera', None)
        if camera is None:
            return
        try:
            camera.rect = view_rect(bounds, self.editor.app.app_units)
        except (TypeError, AttributeError):
            return

    def _inspect_result(self, result):
        capture = result.get('capture') or {}
        self._inspect_bounds(capture.get('bounds') or result.get('bounds'))

    def _inspect_bounds(self, bounds):
        if self.session and bounds is not None:
            self.inspection_bounds = bounds
            if self.outline_enabled:
                try:
                    self.set_outline(bounds)
                except (ValueError, TypeError):
                    pass

    def set_outline(self, bounds):
        if not isinstance(bounds, (list, tuple)) or len(bounds) != 4 or \
                any(type(v) not in (int, float) or not isfinite(v) for v in bounds) or \
                bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
            raise ValueError('Expected finite, increasing outline bounds.')
        self.outline_bounds = tuple(float(v) for v in bounds)
        if self.outline_layer is None:
            self.outline_layer = self.editor.canvas.new_shape_collection(layers=1)
        else:
            self.outline_layer.clear(update=True)
        self.outline_layer.add(shape=box(*self.outline_bounds), color='#00FFFFFF',
                               face_color='#00FFFF00', layer=0, update=True)

    def clear_outline(self):
        self.outline_bounds = None
        if self.outline_layer is not None:
            try:
                self.outline_layer.clear(update=True)
            except (TypeError, AttributeError):
                pass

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
        scale = _unit_factor(self.units, self.storage.units)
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
        name = None
        try:
            self._check(self.session)
            if self.replay_units is not None:
                self.units = self.replay_units[index]
            name, params, alias = resolve(self.items[index], self.aliases, self.units, self.operations)
            resolution_changed = resolution(self.editor.app.options, self.adapter) != self._log.data['resolution']
            if self.replay_units is not None and resolution_changed:
                result = dict(status='error', code='invalid_operation', message='Replay resolution changed.')
            elif self.replay_units is not None and index in self.policy['checkpoints'] and \
                    not self._replay_permitted('capture'):
                result = dict(status='error', code='permission_denied', message='Replay capture is not permitted.')
            elif name not in OPERATION_PERMISSION or not all(self.permitted(p) for p in operation_permissions(name)) or (
                    self.replay_units is not None and not self._replay_permitted(name)):
                # Permissions can be revoked while an animated batch is queued:
                # recheck before any preview or mutation, not only at execute().
                result = dict(status='error', code='permission_denied',
                              message='Operation %s is not permitted.' % name)
            else:
                if self._batch_mode == 'animated' and not stepping and self._preview(name, params):
                    self._await_frame()
                    self.timer.start(self.interval)
                    return
                if name == 'add_text':
                    self.storage.font = self._font()
                if self.adapter:
                    previous_selection = self.adapter.selected
                result = self.operations[name](self.storage, params)
                if self.adapter:
                    self.adapter.sync()
        except (ValueError, OverflowError) as exc:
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
            bind_outputs(self.aliases, alias, result)
            if result['deleted']:
                self.editor.selected = [s for s in self.editor.selected if shape_id(s) not in result['deleted']]
            if not self.adapter and 'selected' in result:
                selected = set(result['selected'])
                self.editor.selected = [shape for tool in self.storage.apertures.values()
                                        for shape in tool['geometry'] if shape_id(shape) in selected]
            checkpoint = index in self.policy.get('checkpoints', ()) or (
                index == len(self.items) - 1 and self.policy.get('batch_end'))
            # Record can be selected after execution. Keep drift sticky even if preferences are restored.
            if resolution_changed:
                self._log.resolution_changed = True
            self._log.append(name, params, result, checkpoint,
                             self._checkpoint_policy(index) if checkpoint else None)
            if not self._session_grouped or self.replay_units is not None:
                delta = EditDelta(self._review_tools, self.storage.apertures, self._review_geos, result)
                if self.adapter:
                    delta.previous_selection = previous_selection
                    delta.selection = self.adapter.selected
                delta.apply(self._review_tools, True, self._review_geos)
                self._snapshots.append(delta)
            if self.follow and result['bounds'] is not None:
                self._follow(result['bounds'])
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
        if name:
            result['op'] = name
        # Operation bounds stay native (storage units); clearance violation details
        # from the ops guard are in request units.
        result.setdefault('bounds_units', self.storage.units)
        if 'violations' in result:
            result['violations_units'] = self.units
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
            if self.permitted('capture') and (self.replay_units is None or (
                    not failed and self._replay_permitted('capture'))):
                result['capture'] = self.capture.checkpoint(self._checkpoint_policy(index))
            else:
                result['capture'] = dict(status='error', code='permission_denied',
                                         message='Capture is not permitted.', revision=self.revision)
        # Lightweight log copy (no PNG bytes retained): returned results keep theirs.
        entry = dict(result)
        capture = result.get('capture')
        if isinstance(capture, dict):
            entry['capture'] = {key: value for key, value in capture.items() if key != 'png'}
        self.completed_log.append(entry)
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

    def disconnect_external(self, session):
        self._thread()
        if not session or session != self.external_session or session != self.session:
            return
        # A stale target prevents rendering, not cancellation. Capture callbacks
        # run synchronously in _stop while external restrictions still apply.
        self._stop()
        self.release_external()
        try:
            self._check(session)
        except ValueError:
            return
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
        self.inspection_bounds = None
        self.clear_outline()
        e = self.editor
        e.storage_dict = self.baseline
        for shape, geo in self.original.items():
            shape.geo = geo
        e.history.restore_state(self.before)
        e.history.pending = None
        self.session = None
        self.original.clear()
        self.ended.emit()

    def rollback(self, session):
        if self.adapter:
            self._finish_editor(session, False)
            return
        self._restore(session)
        self._release()
        # the editor of a removed object has nothing to show again; its exit follows
        if edited_object_is_removed(self.editor.app):
            return
        self.editor.history.refresh()
        self.editor.history.notify()

    def cancel(self):
        self.rollback(self.session)

    def _finish_editor(self, session, accept):
        self._check(session, restoring=not accept)
        self._stop()
        self.clear_outline()
        self.inspection_bounds = None
        adapter = self.adapter
        if accept:
            with adapter.accepting():
                if self._session_grouped:
                    adapter.commit(adapter.apertures, adapter.selected)
                else:
                    tools = {key: dict(tool, geometry=list(tool['geometry'])) for key, tool in self.baseline.items()}
                    for delta in self._snapshots:
                        delta.apply(tools, True)
                        adapter.commit(tools, delta.selection)
        else:
            adapter.restore()
        self.session = None
        self._release()
        self.adapter = None
        self.operations = OPERATIONS
        removed = not accept and edited_object_is_removed(adapter.editor.app)
        self.editor = self.gerber_editor
        self.ended.emit()
        if not removed:
            adapter.refresh()

    def _commit_steps(self, session):
        e = self.editor
        snapshots = list(self._snapshots)
        selected = list(e.selected)
        self._restore(session)
        for delta in snapshots:
            with e.history.operation('Automation') as accepted:
                if not accepted:
                    raise RuntimeError('Gerber editor is busy.')
                mutable = [shape for shape, (old, new) in delta.records.items() if old is not None and new is not None]
                e.history.capture(e.storage_dict, mutable)
                delta.apply(e.storage_dict, True)
        if snapshots:
            present = set(shapes(e.storage_dict))
            e.selected = [shape for shape in selected if shape in present]
        self._release()
        e.history.refresh()

    def commit(self, session):
        self._check(session)
        if self.running:
            raise RuntimeError('Finish or stop the batch before committing.')
        if self.adapter:
            self._finish_editor(session, True)
            return
        if not self._session_grouped and self._snapshots:
            self._commit_steps(session)
            return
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
