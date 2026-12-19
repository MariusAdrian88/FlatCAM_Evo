"""One authenticated connection's capabilities over the native editor."""
import re
from collections import Counter
from math import isfinite
from time import monotonic

from shapely import Polygon

from appAutomation.Automation import OPERATION_PERMISSION, _unit_factor, operation_permissions
from appAutomation.Inspector import QUERIES
from appAutomation.Operations import OPERATIONS, resolve
from appEditors.grb_operations import _points
from appMCP import (Cam, Canvas, Documents, Excellon, Fabrication, Files, Gcode, Geometry, GeometryOps, GerberFeatures,
                    Inspection, Machine, Machining, ObjectDetails, Origin, ProjectObjects, Projects, Recovery, Settings,
                    Transforms, View, Workflows)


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
    if op in GerberFeatures.SCHEMAS:
        return GerberFeatures.SCHEMAS[op]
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


def valid_parameter(value, schema):
    """Check the argument constraints used by the Automation catalogs."""
    if schema is False:
        return False
    if schema is True:
        return True
    if 'enum' in schema and value not in schema['enum']:
        return False
    if 'const' in schema and value != schema['const']:
        return False
    kind = schema.get('type')
    if kind in ('number', 'integer'):
        try:
            if type(value) is not int and (kind == 'integer' or type(value) is not float):
                return False
            return (isfinite(value) and schema.get('minimum', value) <= value <= schema.get('maximum', value)
                    and ('exclusiveMinimum' not in schema or value > schema['exclusiveMinimum'])
                    and ('exclusiveMaximum' not in schema or value < schema['exclusiveMaximum']))
        except OverflowError:
            return False
    if isinstance(kind, list):
        return any(valid_parameter(value, dict(schema, type=t)) for t in kind)
    if kind and type(value) is not TYPES[kind]:
        return False
    if kind == 'array':
        if not schema.get('minItems', 0) <= len(value) <= schema.get('maxItems', len(value)):
            return False
        if not all(valid_parameter(item, schema.get('items', True)) for item in value):
            return False
        # The catalog uses uniqueItems for arrays of names.
        return not schema.get('uniqueItems') or len(set(value)) == len(value)
    if kind == 'string':
        return (len(value.strip()) >= schema.get('minLength', 0) and len(value) <= schema.get('maxLength', len(value))
                and ('pattern' not in schema or re.fullmatch(schema['pattern'], value) is not None))
    if 'properties' in schema:
        if not isinstance(value, dict) or len(value) < schema.get('minProperties', 0):
            return False
        fields = schema['properties']
        if not set(schema.get('required', ())) <= value.keys():
            return False
        if not schema.get('additionalProperties', True) and value.keys() - fields.keys():
            return False
        for key, required in schema.get('dependentRequired', {}).items():
            if key in value and not set(required) <= value.keys():
                return False
        if 'oneOf' in schema and sum(valid_parameter(value, option) for option in schema['oneOf']) != 1:
            return False
        return all(valid_parameter(value[key], fields[key]) for key in fields.keys() & value.keys())
    return True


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

    add('app_get_capabilities', {}, [], 'Count available operations by category for the current context.', False)
    add('flatcam_list_objects', {}, [], 'List project objects.', False)
    add('flatcam_get_objects', dict(names='array'), ['names'], 'Inspect objects by exact names.', False)
    add('flatcam_get_selection', {}, [], 'Inspect selected project objects.', False)
    add('flatcam_select_objects', dict(action='string', names='array'), ['action'],
        'Replace, add, remove or toggle names. Omit names for all, invert or clear.', False)
    tools['flatcam_select_objects']['inputSchema']['properties']['action']['enum'] = [
        'replace', 'add', 'remove', 'toggle', 'all', 'invert', 'clear']
    add('flatcam_edit_objects', dict(names='array', selected='boolean', units='string', operations='array'),
        ['units', 'operations'], 'Supply names or selected:true. Apply [{op, params, as?}] to each in order. '
        'Saves each object independently; stops on failure. Describe kind_op for params.', False)
    for action, field, description in [
            ('search', 'query', 'Search names and descriptions (* for all). Set kind for editor tools.'),
            ('describe', 'name', 'Get one exact tool’s input schema. Set kind for editor details.')]:
        add('automation_' + action, {field: 'string', 'kind': 'string'}, [field], description, False)
        tools['automation_' + action]['inputSchema']['properties']['kind'] = dict(
            type='string', enum=['gerber', 'geometry', 'excellon'])
    tools['automation_search']['inputSchema']['properties'].update(
        category=dict(type='string'), offset=dict(type='integer', minimum=0),
        limit=dict(type='integer', minimum=1, maximum=100))
    add('automation_execute', dict(name='string', arguments='object'), ['name'],
        'Run a discovered tool by name. Call app_get_capabilities for search categories. '
        'Use automation_begin before editor and canvas calls.', False)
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
    if kind in ('gerber', 'geometry'):
        add('automation_import_shapes', dict(source='string'), ['source'],
            'Copy paths or outlines from a named project object. Gerber accepts solid hole-free regions only. '
            'Import images into the project before opening the editor.')
    add('automation_set_snap', dict(mode='string', enabled='boolean'), ['mode', 'enabled'],
        'Set editor snapping without moving existing shapes.')
    modes = ['grid', 'corner'] if kind == 'geometry' else ['grid']
    tools['automation_set_snap']['inputSchema']['properties']['mode']['enum'] = modes
    if native:
        add(kind + '_diagnostics', {'params': 'object'}, [],
            'Inspect selected Geometry contours or all Excellon features. Optional tolerance in request units.')
        tools[kind + '_diagnostics']['inputSchema']['properties']['params'] = dict(
            type='object', additionalProperties=False, properties=dict(tolerance=dict(type='number', minimum=0)))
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
        'Ordered [{op, params, as?}]. Use alias for the first output, alias[1] for the second and so on. '
        'Optional capture {checkpoints, batch_end, bounds} in request units.')
    batch = tools['automation_execute_batch']['inputSchema']['properties']
    item = dict(type='object', required=['op', 'params'], additionalProperties=False, properties={
        'op': dict(type='string', enum=sorted(operations)), 'params': dict(type='object'),
        'as': dict(type='string', minLength=1, description='Unique creation alias except add_tool.')})
    batch['operations'].update(minItems=1, items=item, description='See %s_<op> for params.' % kind)
    tools['flatcam_edit_objects']['inputSchema']['properties']['operations'].update(
        minItems=1, items=dict(item, properties={**item['properties'], 'op': dict(type='string')}))
    options = {k: FIELDS.get(k, dict(type=v)) for k, v in Canvas.OPTIONS.items()}
    options.update(bounds=FIELDS['bounds'], batch_end=dict(type='boolean'), validation_failure=dict(type='boolean'),
                   checkpoints=dict(type='array', items=dict(type='integer', minimum=0)))
    batch['capture'].update(properties=options, additionalProperties=False)
    for name, (fields, required) in Canvas.TOOLS.items():
        add(name, fields, required, 'Canvas bounds use request units. Image metadata uses native bounds_units.')
    return tools


TOOLS = schemas()
EDITOR_TOOLS = {'geo_editor': schemas('geometry'), 'exc_editor': schemas('excellon')}
BY_KIND = {'gerber': TOOLS, 'geometry': EDITOR_TOOLS['geo_editor'], 'excellon': EDITOR_TOOLS['exc_editor']}
COMPACT = {name: TOOLS[name] for name in ('automation_search', 'automation_describe', 'automation_execute')}
PROJECT_HANDLERS = {name: module for module in (ProjectObjects, Transforms) for name in module.TOOLS}
TOOLS.update(ProjectObjects.TOOLS)
TOOLS.update(Transforms.TOOLS)
PROJECT_ONLY = ('flatcam_create_object', 'flatcam_select_object', 'flatcam_select_objects', 'flatcam_edit_objects',
                *PROJECT_HANDLERS)
PROJECT_MODULES = (Projects, Origin, Recovery, Files, GeometryOps, Inspection, Settings, Cam, Fabrication,
                   Documents, ObjectDetails, Gcode, Machine, Machining, View, Workflows)
SERVICES = {name: module for module in PROJECT_MODULES for name in module.TOOLS}
EXTRA_PERMISSIONS = {'project_open': 'manage_project', 'project_restore_checkpoint': 'manage_project',
                     'project_convert_units': 'modify', 'project_set_origin': 'modify',
                     'flatcam_import_preferences': 'read_file', 'flatcam_export_preferences': 'save_file',
                     'flatcam_document_import': 'create',
                     'flatcam_document_import_pdf': 'create',
                     'flatcam_save_sys': 'save_file', 'flatcam_save': 'save_file',
                     'flatcam_use_project_settings_as_preferences': 'save_file',
                     **{name: 'create' for name in Files.TOOLS if name.startswith('file_import')}}


def tool_category(name):
    module = SERVICES.get(name) or PROJECT_HANDLERS.get(name)
    if module:
        return module.__name__.rsplit('.', 1)[-1].lower()
    return name.partition('_')[0]


class Client:
    @property
    def tools(self):
        if getattr(self.runner, 'mcp_profile', 'full') == 'compact':
            return COMPACT
        return {**self.catalog(), **COMPACT}

    def permitted_operations(self, operations):
        return sorted(op for op in operations if all(self.runner.permissions.get(p) for p in operation_permissions(op)))

    def catalog(self, kind=None):
        source = self.app.call_source
        tools = BY_KIND[kind] if kind else EDITOR_TOOLS.get(source, TOOLS)
        project = source == 'app' and not kind
        allowed = self.runner.permissions.get
        result = {}
        for name, tool in tools.items():
            if name in COMPACT or (not project and name in PROJECT_ONLY):
                continue
            if project and not name.startswith('flatcam_') and name not in BEGIN and name != 'app_get_capabilities':
                continue
            if name in PROJECT_HANDLERS:
                if not allowed('inspect') or (name == 'flatcam_zoom_objects' and not self.runner.follow):
                    continue
                category = PROJECT_HANDLERS[name].PERMISSIONS[name]
                if not allowed(category) and name in ('flatcam_transform_objects', 'flatcam_layout_objects'):
                    schema = tool['inputSchema']
                    fields = dict(schema['properties'], preview=dict(type='boolean', const=True))
                    tool = dict(tool, inputSchema=dict(schema, properties=fields,
                                                       required=[*schema['required'], 'preview']))
                    category = 'inspect'
            elif name == 'flatcam_create_object':
                category = 'create'
            elif name in ('automation_set_snap', 'automation_import_shapes'):
                if not allowed('inspect'):
                    continue
                category = 'settings' if name == 'automation_set_snap' else 'create'
            elif name.startswith('canvas_capture'):
                category = 'capture'
            elif name in HISTORY:
                category = 'modify'
            else:
                operation = name.partition('_')[2]
                if operation in OPERATION_PERMISSION and not all(allowed(p) for p in operation_permissions(operation)):
                    continue
                category = OPERATION_PERMISSION.get(operation, 'inspect')
            if not allowed(category):
                continue
            if name.startswith('canvas_zoom') and not self.runner.follow:
                continue
            if name in ('automation_execute_batch', 'flatcam_edit_objects'):
                schema = tool['inputSchema']
                fields = dict(schema['properties'])
                operations = fields['operations']
                item = operations['items']
                props = item['properties']
                ops = self.permitted_operations(props['op'].get('enum', OPERATION_PERMISSION))
                if not ops:
                    continue
                fields['operations'] = dict(operations, items=dict(item, properties=dict(
                    props, op=dict(type='string', enum=ops))))
                if not allowed('capture'):
                    fields.pop('capture', None)
                tool = dict(tool, inputSchema=dict(schema, properties=fields))
            result[name] = tool
        if project and allowed('inspect'):
            for name, module in SERVICES.items():
                if name in ('flatcam_view', 'flatcam_open_3d_area', 'flatcam_view_pcb_3d',
                            'flatcam_view_geometry_3d') and not self.runner.follow:
                    continue
                if allowed(module.PERMISSIONS[name]) and allowed(EXTRA_PERMISSIONS.get(name, 'inspect')):
                    result[name] = module.TOOLS[name]
        return result

    def __init__(self, app):
        self.app = app
        self.runner = app.automation
        self.session = None
        self.entries = []
        self.categories = set()
        self.loading = None
        self.finishing = None
        self.batch = None
        self.sequence = None
        self.closed = False
        self.workflow = None

    def require(self, category):
        if self.closed:
            raise PermissionError('Client disconnected.')
        if not self.runner.permissions.get(category):
            raise PermissionError('%s is not permitted.' % category)

    def close(self):
        self.closed = True
        Settings.close(self)
        if self.workflow is not None:
            self.workflow.cancel()
            self.workflow = None
        self.runner.disconnect_external(self.session)
        self.session = None
        self.entries.clear()
        self.loading = self.batch = self.finishing = self.sequence = None

    def collection(self, name, args):
        app = self.app
        self.require('create' if name == 'flatcam_create_object' else 'inspect')
        objects = {o.obj_options['name']: o for o in app.collection.get_list()}
        if name == 'flatcam_list_objects':
            return dict(status='ok', objects=[dict(name=k, kind=o.kind) for k, o in objects.items()])
        if name in ('flatcam_get_objects', 'flatcam_get_selection', 'flatcam_select_objects', 'flatcam_edit_objects'):
            names = args.get('names')
            if 'names' in args and (not names or any(not isinstance(n, str) or n not in objects for n in names)
                                    or len(set(names)) != len(names)):
                raise ValueError('Expected unique, existing object names.')
            if name == 'flatcam_get_objects':
                return dict(status='ok', objects=[dict(name=n, kind=objects[n].kind) for n in names])
            selected = [o.obj_options['name'] for o in app.collection.get_selected()]
            if name == 'flatcam_edit_objects':
                if bool(names) == args.get('selected', False):
                    raise ValueError('Supply names or selected:true.')
                return self.edit_objects(args, objects, names or selected, selected)
            if name == 'flatcam_select_objects':
                action = args['action']
                if action == 'invert' and names is None:
                    wanted = [key for key in objects if key not in selected]
                elif action in ('all', 'clear') and names is None:
                    wanted = list(objects) if action == 'all' else []
                elif action in ('replace', 'add', 'remove', 'toggle') and names:
                    wanted = [] if action == 'replace' else selected.copy()
                    for target in names:
                        if target in wanted and action in ('remove', 'toggle'):
                            wanted.remove(target)
                        elif target not in wanted and action != 'remove':
                            wanted.append(target)
                else:
                    raise ValueError('Invalid selection action or names.')
                self.select(wanted, objects)
                selected = [o.obj_options['name'] for o in app.collection.get_selected()]
            return dict(status='ok', objects=[dict(name=n, kind=objects[n].kind) for n in selected])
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

    def targets(self, args):
        collection = self.app.collection
        if ('names' in args) == args.get('selected', False):
            raise ValueError('Supply names or selected:true.')
        if 'names' in args:
            names = args['names']
            objects = {o.obj_options['name']: o for o in collection.get_list()}
            if not isinstance(names, list) or any(not isinstance(n, str) or n not in objects for n in names) or \
                    len(set(names)) != len(names):
                raise ValueError('Expected unique, existing object names.')
            targets = [objects[n] for n in names]
        else:
            targets = list(collection.get_selected())
        if not targets or any(getattr(obj, 'deleted', False) for obj in targets):
            raise ValueError('Expected at least one live project object.')
        return targets

    def project_action(self, name, args):
        if self.app.call_source != 'app' or self.runner.session or self.loading or self.finishing or self.batch:
            raise ValueError('Expected an idle project.')
        self.require('inspect')
        if name in SERVICES:
            module = SERVICES[name]
            self.require(module.PERMISSIONS[name])
            if name in EXTRA_PERMISSIONS:
                self.require(EXTRA_PERMISSIONS[name])
            return module.dispatch(self, name, args)
        handler = PROJECT_HANDLERS[name]
        if name not in ('flatcam_transform_objects', 'flatcam_layout_objects') or args.get('preview') is not True:
            self.require(handler.PERMISSIONS[name])
        if name == 'flatcam_zoom_objects' and not self.runner.follow:
            raise PermissionError('Enable Follow before zooming.')
        targets = []
        if name in ('flatcam_transform_undo', 'flatcam_transform_redo') or (
                name == 'flatcam_visibility' and args.get('action') == 'restore'):
            if 'names' in args or 'selected' in args:
                raise ValueError('This action takes no targets.')
        else:
            targets = self.targets(args)
        return handler.dispatch(self, name, args, targets)

    def select(self, names, objects):
        collection = self.app.collection
        collection.set_all_inactive()
        for target in names:
            collection.set_active(target)
        if {id(o) for o in collection.get_selected()} != {id(objects[n]) for n in names}:
            raise ValueError('Could not set project selection.')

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
        if self.closed:
            raise ValueError('Client disconnected.')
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
                    operations=self.permitted_operations(r.operations))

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

    def edit_objects(self, args, objects, names, selected):
        units, operations = args['units'], args['operations']
        if self.runner.session or not names or not operations or units.upper() not in ('MM', 'IN', 'INCH'):
            raise ValueError('Expected idle project, targets, operations and mm or in units.')
        categories = {'inspect'}
        checked = set()
        for target in names:
            kind = objects[target].kind
            if kind not in BY_KIND:
                raise ValueError('Not editable: %s' % target)
            if kind in checked:
                continue
            checked.add(kind)
            fields = BY_KIND[kind]['automation_execute_batch']['inputSchema']['properties']
            supported = fields['operations']['items']['properties']['op']['enum']
            aliases = {}
            for item in operations:
                op, _, alias = resolve(item, aliases, units, supported)
                schema = BY_KIND[kind][kind + '_' + op]['inputSchema']['properties']['params']
                params = item['params']
                if not valid_parameter(params, schema):
                    raise ValueError('Check %s parameters for %s.' % (op, target))
                if op == 'add_arc':
                    if kind == 'geometry':
                        if abs(params['end_angle'] - params['start_angle']) > 360:
                            raise ValueError('Expected a sweep of at most one turn.')
                    elif not 0 < abs(params['stop'] - params['start']) <= 360:
                        raise ValueError('Expected a nonzero sweep of at most one turn.')
                if op == 'add_slot' and params['start'] == params['end']:
                    raise ValueError('Slot endpoints must be distinct.')
                if 'points' in params:
                    points = _points(params, 1)
                    if op == 'add_region' and points[0] != points[-1]:
                        raise ValueError('Region requires a closed ring.')
                    if op in ('add_polygon', 'add_region') and not Polygon(points).is_valid:
                        raise ValueError('Expected a valid polygon.')
                if alias:
                    aliases[alias] = alias
                categories.update(operation_permissions(op))
        for category in categories:
            self.require(category)
        self.sequence = self._edit_each(objects, names, selected, units, operations, categories)
        return self.operation_progress()

    def _wait(self, response):
        # Native load, batch and save each have their own pending state.
        # Yield to the server's GUI timer rather than running a nested event loop.
        while response is None:
            yield
            response = self._progress()
        if self.closed:
            raise ValueError('Client disconnected.')
        return response

    def _edit_each(self, objects, names, selected, units, operations, categories):
        completed = []
        report = dict(status='ok', completed=completed, remaining=[])
        r = self.runner
        for index, target in enumerate(names):
            session = None
            try:
                if self.app.call_source != 'app' or r.session or \
                        self.app.collection.get_by_name(target) is not objects[target]:
                    raise ValueError('Project or target changed.')
                for category in categories:
                    self.require(category)
                opened = yield from self._wait(self.begin(target))
                session = opened['session']
                if self.source is not objects[target] or not self.opened:
                    raise ValueError('Target changed during loading.')
                scope = dict(target=target, session=session, expected_revision=0, units=units)
                request = dict(scope, operations=operations)
                result = yield from self._wait(self._call('automation_execute_batch', request))
                if result['status'] != 'ok':
                    report.update(code=result['code'], index=result.get('index', len(result['results'])))
                    raise ValueError(result['message'])
                scope['expected_revision'] = result['revision']
                if self.app.collection.get_by_name(target) is not objects[target]:
                    raise ValueError('Project target changed before save.')
                yield from self._wait(self._call(objects[target].kind + '_finish_edit', scope))
                completed.append(target)
            except Exception as exc:
                report.update(status='error', message=str(exc), failed=target, remaining=names[index + 1:])
                if isinstance(exc, PermissionError):
                    report['code'] = 'permission_denied'
                self.batch = self.loading = None
                if not self.closed and session and session == self.session == r.session == r.external_session and r.external:
                    try:
                        self._check_exit()
                        cancel = dict(target=target, session=session, expected_revision=r.revision, units=units)
                        name = objects[target].kind + '_cancel_edit'
                        yield from self._wait(self._call(name, cancel, cleanup=True))
                    except Exception as cleanup:
                        report['cleanup_error'] = str(cleanup)
                break
            if index + 1 < len(names):
                yield
        if not self.closed and self.app.call_source == 'app' and not r.session and all(
                self.app.collection.get_by_name(n) is objects[n] for n in selected):
            try:
                self.select(selected, objects)
            except Exception as exc:
                report['selection_error'] = str(exc)
        return report

    def call(self, name, args):
        if self.workflow is not None and self.workflow.state == 'running':
            raise ValueError('Workflow in progress.')
        if self.sequence is not None:
            raise ValueError('Object edits are in progress.')
        if self.closed or not isinstance(name, str):
            raise ValueError('Inactive client or invalid tool name.')
        if getattr(self.runner, 'mcp_profile', 'full') == 'compact' and name not in COMPACT:
            raise ValueError('Use automation_execute.')
        return self._call(name, args)

    def _call(self, name, args, cleanup=False):
        if isinstance(name, str) and name in SERVICES:
            if not isinstance(args, dict) or not valid_parameter(args, SERVICES[name].TOOLS[name]['inputSchema']):
                raise ValueError('Check project tool fields and argument types.')
            return self.project_action(name, args)
        tools = EDITOR_TOOLS.get(self.app.call_source, TOOLS)
        if not isinstance(name, str) or name not in tools or not isinstance(args, dict) or (
                self.app.call_source != 'app' and name in PROJECT_ONLY):
            raise ValueError('Unknown tool or invalid arguments.')
        schema = tools[name]['inputSchema']
        if name in PROJECT_HANDLERS:
            if not valid_parameter(args, schema):
                raise ValueError('Check project tool fields and argument types.')
            return self.project_action(name, args)
        fields = schema['properties']
        if not set(schema['required']).issubset(args) or any(
                k not in fields or type(v) is not TYPES[fields[k]['type']] or
                (isinstance(v, str) and not v.strip()) for k, v in args.items()):
            raise ValueError('Check required fields and argument types.')
        if name == 'automation_execute':
            if args['name'] in COMPACT:
                raise ValueError('Specify an executable tool.')
            return self._call(args['name'], args.get('arguments', {}))
        if name in COMPACT:
            kind = args.get('kind')
            if kind and kind not in BY_KIND:
                raise ValueError('Unknown editor kind.')
            catalog = self.catalog(kind)
            if name == 'automation_search':
                if not valid_parameter(args, schema):
                    raise ValueError('Invalid discovery parameters.')
                query = args['query'].casefold()
                name_query = query.replace(' ', '_')
                category = args.get('category', '').casefold().rstrip('_')
                if category == 'workflow':
                    category = 'workflows'
                matches = [key for key, tool in catalog.items()
                           if (not category or tool_category(key) == category) and (
                               query == '*' or name_query in key or query in tool['description'].casefold())]
                offset, limit = args.get('offset', 0), args.get('limit', len(matches))
                result = dict(tools=matches[offset:offset + limit])
                if offset + limit < len(matches):
                    result['next_offset'] = offset + limit
                return result
            if args['name'] not in catalog:
                raise ValueError('Unknown or unavailable tool.')
            return catalog[args['name']]
        if name == 'app_get_capabilities':
            self.require('inspect')
            catalog = self.catalog()
            return dict(status='ok', context=self.app.call_source, total=len(catalog),
                        categories=dict(Counter(tool_category(key) for key in catalog)))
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
        if name == 'automation_import_shapes':
            self.require('inspect')
            self.require('create')
            source, = self.targets(dict(names=[args['source']]))
            if source is self.source:
                raise ValueError('Choose a different source object.')
            operations = []
            for part in Inspection._geometry(source, _unit_factor(source.units, args['units'])):
                if self.call_source == 'grb_editor':
                    if not isinstance(part, Polygon) or part.interiors:
                        raise ValueError('Gerber import requires hole-free polygons.')
                    paths = [part.exterior]
                    op = 'add_region'
                else:
                    paths = [part.exterior, *part.interiors] if isinstance(part, Polygon) else [part]
                    op = 'add_path'
                for path in paths:
                    if path.geom_type not in ('LineString', 'LinearRing') or len(operations) >= 1000:
                        raise ValueError('Expected at most 1000 contours or paths.')
                    points = [[x, y] for x, y in path.coords]
                    operations.append(dict(op=op, params=dict(points=points)))
            args = dict(args, operations=operations)
            del args['source']
        if name == 'automation_set_snap':
            self.require('inspect')
            self.require('settings')
            if not valid_parameter(args, schema) or r.running or r.editor.in_action:
                raise ValueError('Expected a supported snap mode and an idle editor.')
            button = self.app.ui.grid_snap_btn if args['mode'] == 'grid' else self.app.ui.corner_snap_btn
            if button.isChecked() != args['enabled']:
                button.trigger()
            if button.isChecked() != args['enabled']:
                raise ValueError('Snap control unavailable.')
            return dict(status='ok', revision=r.revision, enabled=button.isChecked())
        if name in COMMIT + ROLLBACK:
            # Only internal cancellation of this sequence's provisional edits
            # may run after inspection permission was withdrawn.
            if not cleanup or name not in ROLLBACK:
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
                if self.closed:
                    raise ValueError('Client disconnected before editor exit.')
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
            if op in READS or op == 'diagnostics':
                return r.query(self.session, dict(args, op=op))
            args = dict(args)
            args['operations'] = [dict(op=op, params=args.pop('params', {}))]
        if 'capture' in args:
            self.require('capture')
        results = r.execute(self.session, args)
        self.batch = (results, len(args['operations']))
        return self._progress()

    def progress(self):
        if self.workflow is not None and self.workflow.state == 'running':
            return self.workflow.advance(self)
        return self.operation_progress()

    def operation_progress(self):
        if self.sequence is None:
            return self._progress()
        try:
            return next(self.sequence)
        except StopIteration as done:
            self.sequence = None
            return done.value
        except Exception:
            self.sequence = None
            raise

    def _progress(self):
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
                self.categories.update(operation_permissions(result['op']))
        response = dict(status='ok', revision=r.revision, results=results)
        if results and results[-1]['status'] == 'error':
            response.update(status='error', index=results[-1]['index'], code=results[-1]['code'],
                            message=results[-1]['message'])
        elif len(results) != count:
            response.update(status='error', code='stopped', message='Batch stopped locally.')
        return response
