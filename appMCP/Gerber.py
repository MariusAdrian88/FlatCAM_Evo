"""One authenticated connection's capabilities over the native editor."""
from time import monotonic

from appAutomation.Automation import OPERATION_PERMISSION
from appAutomation.Inspector import QUERIES
from appAutomation.Operations import OPERATIONS
from appMCP import Canvas, Excellon, Geometry


SCOPE = dict(session='string', target='string', expected_revision='integer', units='string')
BEGIN = ('automation_begin', 'gerber_start_edit')
COMMIT = ('automation_commit', 'gerber_finish_edit', 'geometry_finish_edit', 'excellon_finish_edit')
ROLLBACK = ('automation_rollback', 'gerber_cancel_edit', 'geometry_cancel_edit', 'excellon_cancel_edit')
HISTORY = ('automation_undo', 'automation_redo')
READS = set(QUERIES) | {'get_objects', 'get_selection'}
TYPES = dict(string=str, integer=int, boolean=bool, object=dict, array=list)
PARAMETERS = {
    'add_pad': 'shape position diameter width height', 'add_track': 'points width',
    'add_region': 'points polarity', 'add_polygon': 'points polarity',
    'add_rectangle': 'position width height polarity', 'add_arc': 'center radius start stop direction width',
    'add_text': 'position text font size style', 'delete_shape': 'id', 'delete_aperture': 'aperture',
    'move_shape': 'id offset', 'duplicate': 'id offset', 'resize_pad': 'id diameter width height',
    'change_track_width': 'id width', 'rotate': 'id angle origin', 'mirror': 'id axis origin',
    'get_shapes': 'ids', 'get_bounds': 'ids', 'find_at': 'position', 'find_in_area': 'bounds',
    'find_by_aperture': 'aperture', 'check_geometry': 'ids', 'check_intersections': 'ids against exclude',
    'check_clearance': 'ids against minimum exclude',
}


POINT = dict(type='array', items={'type': 'number'}, minItems=2, maxItems=2)
FIELDS = {
    'bounds': dict(POINT, minItems=4, maxItems=4),
    'resolution': dict(POINT, items=dict(type='integer', minimum=1, maximum=4096)),
    'timeout': dict(type='integer', minimum=1, maximum=60000),
    'names': dict(type='array', items=dict(type='string'), minItems=1),
    'kind': dict(type='string', enum=['gerber']),
    'units': dict(type='string', pattern='^([mM]{2}|[iI][nN]([cC][hH])?)$'),
    'expected_revision': dict(type='integer', minimum=0),
}
ENUMS = dict(shape=['C', 'R', 'O'], direction=['cw', 'ccw'], axis=['x', 'y'],
             style=['regular', 'bold', 'italic', 'bi'], polarity=['dark', 'clear'])


def parameter_schema(op):
    keys = PARAMETERS.get(op, '').split()
    optional = {'polarity', 'style', 'exclude'}
    if op in ('get_shapes', 'get_bounds'):
        optional.add('ids')
    if op == 'duplicate':
        optional.add('offset')
    if op in ('add_pad', 'resize_pad'):
        optional.update(('diameter', 'width', 'height'))
    required = [key for key in keys if key not in optional]
    guarded = 'id' in keys and op != 'delete_shape'
    if guarded:
        keys.extend(('minimum', 'against', 'exclude'))
    fields = {}
    for key in keys:
        if key in ('position', 'offset', 'origin', 'center'):
            fields[key] = POINT
        elif key == 'bounds':
            fields[key] = FIELDS[key]
        elif key == 'points':
            minimum = {'add_track': 2, 'add_polygon': 3, 'add_region': 4}[op]
            fields[key] = dict(type='array', items=POINT, minItems=minimum)
        elif key in ('ids', 'against', 'exclude'):
            fields[key] = dict(type='array', items=dict(type='string'), minItems=0 if key in optional else 1)
        elif key in ENUMS:
            fields[key] = dict(type='string', enum=ENUMS[key])
        elif key in ('id', 'text', 'font'):
            fields[key] = dict(type='string', minLength=1)
        elif key == 'aperture':
            fields[key] = dict(type=['integer', 'string'])
        elif key in ('start', 'stop', 'angle'):
            fields[key] = dict(type='number')
        else:
            fields[key] = dict(type='number', exclusiveMinimum=0)
    schema = dict(type='object', properties=fields, required=required, additionalProperties=False)
    if guarded:
        schema['dependentRequired'] = dict(minimum=['against'], against=['minimum'], exclude=['minimum', 'against'])
    if op in ('add_pad', 'resize_pad'):
        circle = dict(required=['diameter'], properties=dict(width=False, height=False))
        rectangle = dict(required=['width', 'height'], properties=dict(diameter=False))
        if op == 'add_pad':
            circle['properties']['shape'] = {'const': 'C'}
            rectangle['properties']['shape'] = {'enum': ['R', 'O']}
        schema['oneOf'] = [circle, rectangle]
    return schema


def schemas(kind='gerber'):
    tools = {}
    native = {'geometry': Geometry, 'excellon': Excellon}.get(kind)

    def add(name, fields, required, description, scoped=True):
        if scoped:
            fields = {**SCOPE, **fields}
            required = [*SCOPE, *required]
        properties = {key: FIELDS.get(key, {'type': value}) for key, value in fields.items()}
        tools[name] = dict(name=name, description=description, inputSchema=dict(
            type='object', properties=properties, required=required, additionalProperties=False))

    add('flatcam_list_objects', {}, [], 'List project objects.', False)
    for action in ('get', 'select', 'create'):
        fields = {'name': 'string'}
        if action == 'create':
            fields['kind'] = 'string'
        add('flatcam_%s_object' % action, fields, list(fields),
            '%s project object by exact name. Creation supports gerber only.' % action.capitalize(), False)
    for name in BEGIN:
        if native and name.startswith('gerber_'):
            continue
        add(name, {'target': 'string'}, ['target'], 'Open or attach to an editor and begin.', False)
    for name in COMMIT + ROLLBACK:
        if not name.startswith(('automation_', kind + '_')):
            continue
        description = 'Commit or roll back the transaction; leave the editor open.'
        if not name.startswith('automation_'):
            description = 'Finish or cancel the transaction and exit only an editor opened for this session.'
        add(name, {}, [], description)
    for name in HISTORY:
        add(name, {}, [], 'Undo/redo use the committed session and revision in the still-open editor.')
    fields = native.parameters(POINT) if native else None
    if native:
        for query in ('get_shapes', 'get_selection'):
            add(kind + '_' + query, {}, [], 'Inspect native IDs and bounds in request units.')
    operations = fields if native else OPERATIONS
    for op in sorted(fields if native else READS | set(OPERATIONS)):
        params = dict(type='object', properties=fields[op], required=list(fields[op]),
                      additionalProperties=False) if native else parameter_schema(op)
        name = kind + '_' + op
        add(name, {'params': 'object'}, ['params'] if params['required'] else [],
            'Native %s %s in request units (mm or in).' % (kind, op))
        tools[name]['inputSchema']['properties']['params'] = params
    add('automation_execute_batch', dict(operations='array', capture='object'), ['operations'],
        'Ordered [{op, params, as?}]. Optional capture {checkpoints, batch_end, bounds} in request units.')
    batch = tools['automation_execute_batch']['inputSchema']['properties']
    variants = []
    for op in sorted(operations):
        properties = dict(op={'const': op}, params=tools[kind + '_' + op]['inputSchema']['properties']['params'])
        if op != 'add_tool' and (op.startswith('add_') or op == 'duplicate'):
            properties['as'] = dict(type='string', minLength=1)
        variants.append(dict(type='object', required=['op', 'params'], properties=properties,
                             additionalProperties=False))
    batch['operations'].update(minItems=1, items=dict(oneOf=variants))
    options = {k: FIELDS.get(k, dict(type=v)) for k, v in Canvas.OPTIONS.items()}
    options.update(bounds=FIELDS['bounds'], batch_end=dict(type='boolean'), validation_failure=dict(type='boolean'),
                   checkpoints=dict(type='array', items=dict(type='integer', minimum=0)))
    batch['capture'].update(properties=options, additionalProperties=False)
    for name, (fields, required) in Canvas.TOOLS.items():
        add(name, fields, required, 'Canvas bounds use request units. Image metadata uses native bounds_units.')
    return tools


TOOLS = schemas()
EDITOR_TOOLS = {'geo_editor': schemas('geometry'), 'exc_editor': schemas('excellon')}


class Client:
    @property
    def tools(self):
        if self.app.call_source == 'app':
            return TOOLS
        tools = EDITOR_TOOLS.get(self.app.call_source, TOOLS)
        return {key: value for key, value in tools.items()
                if key not in ('flatcam_create_object', 'flatcam_select_object')}

    def __init__(self, app):
        self.app = app
        self.runner = app.automation
        self.session = None
        self.entries = []
        self.categories = set()
        self.loading = None
        self.finishing = None
        self.batch = None

    def require(self, category):
        if not self.runner.permissions.get(category):
            raise PermissionError('%s is not permitted.' % category)

    def close(self):
        self.runner.disconnect_external(self.session)
        self.session = None
        self.entries.clear()
        self.loading = self.batch = None

    def collection(self, name, args):
        app = self.app
        self.require('create' if name == 'flatcam_create_object' else 'inspect')
        objects = {o.obj_options['name']: o for o in app.collection.get_list()}
        if name == 'flatcam_list_objects':
            return dict(status='ok', objects=[dict(name=k, kind=o.kind) for k, o in objects.items()])
        target = args['name']
        if name == 'flatcam_create_object':
            if app.call_source != 'app' or target in objects or args['kind'] != 'gerber':
                raise ValueError('Expected a new Gerber name and an idle project.')
            if app.app_obj.new_gerber_object(target, autoselected=False) == 'fail':
                raise ValueError('Could not create Gerber.')
            return dict(status='ok', name=target, kind='gerber')
        if target not in objects:
            raise ValueError('Unknown object.')
        if name == 'flatcam_select_object':
            if app.call_source != 'app':
                raise ValueError('Cannot change selection while editing.')
            app.collection.set_all_inactive()
            app.collection.set_active(target)
            if app.collection.get_active() is not objects[target]:
                raise ValueError('Could not select object.')
        return dict(status='ok', name=target, kind=objects[target].kind)

    def begin(self, target):
        self.require('inspect')
        r = self.runner
        if r.session:
            raise ValueError('An edit session is already active.')
        self.opened = self.app.call_source == 'app'
        if self.opened:
            if self.collection('flatcam_get_object', {'name': target})['kind'] not in ('gerber', 'geometry', 'excellon'):
                raise ValueError('Expected an editable object.')
            self.collection('flatcam_select_object', {'name': target})
            self.app.on_editing_start()
            if self.app.call_source == 'geo_editor':
                editor = self.app.geo_editor
                self.source = editor.fcgeometry
                self.editor_session = editor._history_session
                self.load_worker = editor._history_worker_token
                self.loading = (target, monotonic() + 15, editor)
                return self.loaded()
        if self.app.call_source in EDITOR_TOOLS:
            return self._attach(target)
        if self.app.call_source != 'grb_editor':
            raise ValueError('Gerber editor unavailable.')
        # A successful asynchronous Gerber load resets history once. A failed
        # load only clears its pending token; never edit that empty fallback.
        self.editor_session = r.editor.history.session
        if r.editor.history.pending and not r.editor.load_ready:
            self.editor_session += 1
        self.source = r.editor.gerber_obj
        self.loading = (target, monotonic() + 15, None)
        return self.loaded()

    def loaded(self):
        target, deadline, geometry = self.loading
        self.loading = None
        self.require('inspect')
        r = self.runner
        if geometry is not None:
            if self.app.call_source != 'geo_editor' or self.app.geo_editor is not geometry or \
                    geometry._history_session != self.editor_session or geometry.fcgeometry is not self.source or \
                    self.app.collection.get_active() is not self.source or r.session:
                raise ValueError('Geometry editor changed during loading.')
            if monotonic() >= deadline:
                raise ValueError('Geometry load timed out. Review the editor locally.')
            worker = geometry._history_worker_token
            if worker is not None and worker is not self.load_worker:
                raise ValueError('Geometry editor is busy.')
            # The worker clears its pending flag just before releasing the lock.
            if geometry._history_worker_pending or not geometry._history_lock.acquire(blocking=False):
                self.loading = (target, deadline, geometry)
                return None
            try:
                if geometry._history_undo or geometry._history_redo:
                    raise ValueError('Geometry editor changed during loading.')
                return self._attach(target)
            finally:
                geometry._history_lock.release()
        if r.editor.history.pending and monotonic() < deadline:
            self.loading = (target, deadline, None)
            return None
        if self.editor_session != r.editor.history.session or self.source is not r.editor.gerber_obj or (
                self.opened and (r.editor.history.undo_stack or r.editor.history.redo_stack)):
            raise ValueError('Gerber editor changed during loading.')
        return self._attach(target)

    def _attach(self, target):
        r = self.runner
        self.session = r.begin(target)
        r.external_session = self.session
        r.external = True
        self.entries.clear()
        self.categories.clear()
        self.target = target
        self.source = r.source
        self.editor = r.editor
        self.call_source = self.app.call_source
        self.editor_session = self._editor_session()
        return dict(status='ok', session=self.session, target=target, revision=0, units=r.storage.units,
                    operations=sorted(r.operations))

    def _stack(self, redo=False):
        e = self.editor
        if self.call_source == 'geo_editor':
            return e._history_redo if redo else e._history_undo
        return e.history.redo_stack if redo else e.history.undo_stack

    def _editor_session(self):
        return self.editor._history_session if self.call_source == 'geo_editor' else self.editor.history.session

    def _check_exit(self):
        if self.app.call_source != self.call_source or self.app.collection.get_active() is not self.source or \
                self.editor_session != self._editor_session():
            raise ValueError('Editor changed before exit.')

    def _revision(self):
        if self.call_source == 'geo_editor':
            return self.editor._history_revision
        if self.call_source == 'exc_editor':
            return self.editor.history.revision
        return self.editor.geometry_revision

    def history(self, name, args):
        r = self.runner
        e = self.editor
        redo = name == 'automation_redo'
        stack = self._stack(redo)
        self.require('modify')
        for category in self.categories:
            self.require(category)
        field = {'geo_editor': 'fcgeometry', 'exc_editor': 'edited_obj'}.get(self.call_source, 'gerber_obj')
        if r.session or e.in_action or self.app.call_source != self.call_source or getattr(e, field) is not self.source or \
                self.source.obj_options['name'] != self.target or not stack or \
                not any(step is stack[-1] for step in self.entries) or \
                args['expected_revision'] != self.revision or self._revision() != self.geometry_revision:
            raise ValueError('No eligible automation history entry.')
        if self.call_source == 'grb_editor':
            replayed = e.history.replay(redo=redo)
        else:
            replayed = e.redo() if redo else e.undo()
        if not replayed:
            raise ValueError('Editor history is busy.')
        self.geometry_revision = self._revision()
        self.revision += 1
        return dict(status='ok', revision=self.revision)

    def call(self, name, args):
        if name not in self.tools or not isinstance(args, dict):
            raise ValueError('Unknown tool or invalid arguments.')
        schema = self.tools[name]['inputSchema']
        fields = schema['properties']
        if not set(schema['required']).issubset(args) or any(
                k not in fields or type(v) is not TYPES[fields[k]['type']] or
                (isinstance(v, str) and not v.strip()) for k, v in args.items()):
            raise ValueError('Check required fields and argument types.')
        if name.startswith('flatcam_'):
            return self.collection(name, args)
        if name in BEGIN:
            if name == 'gerber_start_edit' and self.app.call_source == 'app' and \
                    self.collection('flatcam_get_object', {'name': args['target']})['kind'] != 'gerber':
                raise ValueError('Expected a Gerber object.')
            return self.begin(args['target'])
        if args['session'] != self.session or args['target'] != self.target or \
                args['units'].upper() not in ('MM', 'IN', 'INCH'):
            raise PermissionError('Invalid session, target or units.')
        if name in HISTORY:
            return self.history(name, args)
        r = self.runner
        r._check(self.session)
        if not r.external or r.external_session != self.session or args['expected_revision'] != r.revision:
            raise ValueError('Stale revision or inactive client.')
        if name in COMMIT + ROLLBACK:
            self.require('inspect')
            revision = r.revision
            exit_editor = self.opened and not name.startswith('automation_')
            if exit_editor:
                self._check_exit()
            if name in COMMIT:
                for category in self.categories:
                    self.require(category)
                previous = list(self._stack())
                r.commit(self.session)
                self.entries = [step for step in self._stack()
                                if (step[-1] if isinstance(step, tuple) else step['label']) == 'Automation'
                                and not any(step is old for old in previous)]
                self.geometry_revision = self._revision()
                self.revision = revision
            else:
                r.rollback(self.session)
                self.session = None
            if exit_editor:
                # Ending the session emits synchronous UI callbacks. They must
                # not cause an editor opened in the meantime to be closed.
                self._check_exit()
                # Inspection alone must not rewrite the object through a round trip.
                action = 'save' if name in COMMIT and revision else 'discard'
                self.session = None
                self.entries.clear()
                keyword = 'gerber_action' if self.call_source == 'grb_editor' else 'editor_action'
                if self.app.on_editing_finished(**{keyword: action}) == 'fail':
                    raise ValueError('Editor could not exit. Review the editor locally.')
                self.finishing = (revision, monotonic() + 15)
                return None
            return dict(status='ok', revision=revision, editor_open=True)
        if name in Canvas.TOOLS:
            options = {k: v for k, v in args.items() if k not in SCOPE}
            return Canvas.dispatch(r, name, dict(options, units=args['units']))
        if name.startswith(('gerber_', 'geometry_', 'excellon_')):
            op = name.split('_', 1)[1]
            if op in READS:
                return r.query(self.session, dict(args, op=op))
            args = dict(args)
            args['operations'] = [dict(op=op, params=args.pop('params'))]
        if 'capture' in args:
            self.require('capture')
        results = r.execute(self.session, args)
        self.batch = (results, len(args['operations']))
        return self.progress()

    def progress(self):
        if self.finishing is not None:
            revision, deadline = self.finishing
            editor = getattr(self, 'editor', self.runner.editor)
            source = getattr(self, 'call_source', 'grb_editor')
            # Deactivation resets history; the queued post_edit_sig restores
            # project mode on a later GUI turn, even for a synchronous discard.
            if source == 'geo_editor':
                pending = getattr(editor, '_source_save_pending', False)
                generation = editor._history_session
            else:
                pending = editor.history.pending is not None
                generation = editor.history.session
            waiting = pending or (generation != self.editor_session and self.app.call_source == source)
            if waiting and monotonic() < deadline:
                return None
            self.finishing = None
            if waiting:
                raise ValueError('Editor exit timed out. Review the editor locally before retrying.')
            if self.app.call_source != 'app':
                raise ValueError('Editor did not exit. Review the editor locally.')
            return dict(status='ok', revision=revision, editor_open=False)
        if self.loading:
            return self.loaded()
        results, count = self.batch
        r = self.runner
        if r.session != self.session or (r.running and r.results is not results):
            raise ValueError('Session changed locally.')
        if r.running:
            return None
        self.batch = None
        for result in results:
            if result['status'] == 'ok':
                self.categories.add(OPERATION_PERMISSION[result['op']])
        response = dict(status='ok', revision=r.revision, results=results)
        if results and results[-1]['status'] == 'error':
            response.update(status='error', index=results[-1]['index'], code=results[-1]['code'],
                            message=results[-1]['message'])
        elif len(results) != count:
            response.update(status='error', code='stopped', message='Batch stopped locally.')
        return response
