"""One authenticated connection's capabilities over the native editor."""
from time import monotonic

from appAutomation.Automation import OPERATION_PERMISSION
from appAutomation.Inspector import QUERIES
from appAutomation.Operations import OPERATIONS
from appMCP import Canvas


SCOPE = dict(session='string', target='string', expected_revision='integer', units='string')
BEGIN = ('automation_begin', 'gerber_start_edit')
COMMIT = ('automation_commit', 'gerber_finish_edit')
ROLLBACK = ('automation_rollback', 'gerber_cancel_edit')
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


def parameter_schema(op):
    keys = PARAMETERS.get(op, '').split()
    if 'id' in keys and op != 'delete_shape':
        keys.extend(('minimum', 'against', 'exclude'))
    fields = {}
    for key in keys:
        if key in ('position', 'offset', 'origin', 'center', 'bounds', 'points', 'ids', 'against', 'exclude'):
            kind = 'array'
        elif key in ('id', 'shape', 'polarity', 'direction', 'text', 'font', 'style', 'axis'):
            kind = 'string'
        elif key == 'aperture':
            kind = ['integer', 'string']
        else:
            kind = 'number'
        fields[key] = {'type': kind}
    return dict(type='object', properties=fields, additionalProperties=False)


def schemas():
    tools = {}

    def add(name, fields, required, description, scoped=True):
        if scoped:
            fields = {**SCOPE, **fields}
            required = [*SCOPE, *required]
        properties = {key: {'type': value} for key, value in fields.items()}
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
        add(name, {'target': 'string'}, ['target'], 'Open or attach to a Gerber editor and begin.', False)
    for name in COMMIT + ROLLBACK + HISTORY:
        add(name, {}, [], 'Finish commits to editor history only. Undo/redo use the committed session and revision.')
    for op in sorted(READS | set(OPERATIONS)):
        add('gerber_' + op, {'params': 'object'}, [] if op in READS else ['params'],
            'Native Gerber %s in request units (mm or in).' % op)
        tools['gerber_' + op]['inputSchema']['properties']['params'] = parameter_schema(op)
    add('automation_execute_batch', dict(operations='array', capture='object'), ['operations'],
        'Ordered [{op, params, as?}]. Optional capture {checkpoints, batch_end, bounds} in request units.')
    batch = tools['automation_execute_batch']['inputSchema']['properties']
    batch['operations']['items'] = dict(type='object', required=['op', 'params'], additionalProperties=False,
                                        properties={'op': dict(type='string', enum=sorted(OPERATIONS)),
                                                    'params': dict(type='object'), 'as': dict(type='string')})
    for name, (fields, required) in Canvas.TOOLS.items():
        add(name, fields, required, 'Canvas tool; bounds are native editor coordinates, not request units.')
    return tools


TOOLS = schemas()


class Client:
    def __init__(self, app):
        self.app = app
        self.runner = app.automation
        self.session = None
        self.entries = []
        self.categories = set()
        self.loading = None
        self.batch = None

    def require(self, category):
        if not self.runner.permissions.get(category):
            raise PermissionError('%s is not permitted.' % category)

    def close(self):
        r = self.runner
        if self.session and r.session == self.session:
            try:
                r.stop()
            finally:
                r.release_external()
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
            if app.app_obj.new_gerber_object(target) == 'fail':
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
        if self.app.call_source == 'app':
            if self.collection('flatcam_get_object', {'name': target})['kind'] != 'gerber':
                raise ValueError('Expected a Gerber object.')
            self.collection('flatcam_select_object', {'name': target})
            self.app.on_editing_start()
        if self.app.call_source != 'grb_editor':
            raise ValueError('Gerber editor unavailable.')
        self.loading = (target, monotonic() + 15)
        return self.loaded()

    def loaded(self):
        self.require('inspect')
        target, deadline = self.loading
        r = self.runner
        if r.editor.history.pending and monotonic() < deadline:
            return None
        self.loading = None
        self.session = r.begin(target)
        r.external_session = self.session
        r.external = True
        self.entries.clear()
        self.categories.clear()
        self.target = target
        self.source = r.source
        return dict(status='ok', session=self.session, target=target, revision=0, units=r.storage.units)

    def history(self, name, args):
        r = self.runner
        e = r.editor
        redo = name == 'automation_redo'
        stack = e.history.redo_stack if redo else e.history.undo_stack
        self.require('modify')
        for category in self.categories:
            self.require(category)
        if r.session or self.app.call_source != 'grb_editor' or e.gerber_obj is not self.source or \
                self.source.obj_options['name'] != self.target or not stack or \
                not any(step is stack[-1] for step in self.entries) or \
                args['expected_revision'] != self.revision or e.geometry_revision != self.geometry_revision:
            raise ValueError('No eligible automation history entry.')
        if not e.history.replay(redo=redo):
            raise ValueError('Editor history is busy.')
        self.geometry_revision = e.geometry_revision
        self.revision += 1
        return dict(status='ok', revision=self.revision)

    def call(self, name, args):
        if name not in TOOLS or not isinstance(args, dict):
            raise ValueError('Unknown tool or invalid arguments.')
        schema = TOOLS[name]['inputSchema']
        fields = schema['properties']
        if not set(schema['required']).issubset(args) or any(
                k not in fields or type(v) is not TYPES[fields[k]['type']] or
                (isinstance(v, str) and not v.strip()) for k, v in args.items()):
            raise ValueError('Check required fields and argument types.')
        if name.startswith('flatcam_'):
            return self.collection(name, args)
        if name in BEGIN:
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
            if name in COMMIT:
                for category in self.categories:
                    self.require(category)
                previous = list(r.editor.history.undo_stack)
                r.commit(self.session)
                self.entries = [step for step in r.editor.history.undo_stack
                                if step['label'] == 'Automation' and not any(step is old for old in previous)]
                self.geometry_revision = r.editor.geometry_revision
                self.revision = revision
            else:
                r.rollback(self.session)
                self.session = None
            return dict(status='ok', revision=revision)
        if name in Canvas.TOOLS:
            return Canvas.dispatch(r, name, {k: v for k, v in args.items() if k not in SCOPE})
        if name.startswith('gerber_'):
            op = name[7:]
            if op in READS:
                return r.query(self.session, dict(args, op=op))
            args = dict(args)
            args['operations'] = [dict(op=op, params=args.pop('params'))]
        if 'capture' in args:
            self.require('capture')
        for item in args['operations']:
            if not isinstance(item, dict) or not isinstance(item.get('op'), str):
                raise ValueError('Expected an operation name.')
        results = r.execute(self.session, args)
        self.batch = (results, len(args['operations']))
        return self.progress()

    def progress(self):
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
            response.update(status='error', code=results[-1]['code'], message=results[-1]['message'])
        elif len(results) != count:
            response.update(status='error', code='stopped', message='Batch stopped locally.')
        return response
