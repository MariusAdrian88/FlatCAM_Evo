"""One authenticated connection's capabilities over the native editor."""
import re
from collections import Counter
from concurrent.futures import Future
from difflib import get_close_matches
from math import isfinite
from time import monotonic

from shapely import Polygon

from appAutomation import ObjectShapes
from appAutomation.Automation import OPERATION_PERMISSION, _unit_factor, operation_permissions
from appAutomation.Inspector import QUERIES
from appAutomation.Operations import OPERATIONS, resolve
from appEditors.grb_operations import _points
from appEditors.removed_object import edited_object_is_removed
from appHandlers.appHistory import history_of, history_place
from appMCP import (Cam, Canvas, Documents, Excellon, Fabrication, Files, Gcode, Geometry, GeometryOps, GerberFeatures,
                    Inspection, Machine, Machining, Menu, ObjectDetails, Origin, ProjectObjects, Projects, Recovery,
                    Settings, Transforms, View, Workflows)
from appMCP import Records
from appMCP.Records import Record


SCOPE = dict(session='string', target='string', expected_revision='integer', units='string')
BEGIN = ('automation_begin', 'gerber_start_edit')
COMMIT = ('automation_commit', 'gerber_finish_edit', 'geometry_finish_edit', 'excellon_finish_edit')
ROLLBACK = ('automation_rollback', 'gerber_cancel_edit', 'geometry_cancel_edit', 'excellon_cancel_edit')
HISTORY = ('automation_undo', 'automation_redo')
QUERY_OPS = set(QUERIES) | {'get_objects', 'get_selection'}
# Tools that do not change the project, the selection, a file or the view. They also run while the user has an editor
# open. Add a tool only after a check of its code: the permission 'inspect' alone does not tell this.
READS = frozenset((
    'app_get_capabilities', 'app_get_state', 'project_list',
    'flatcam_list_objects', 'flatcam_get_objects', 'flatcam_get_selection', 'flatcam_get_object',
    'flatcam_object_bounds', 'flatcam_object_get_geometry_tools', 'flatcam_capture',
    'flatcam_object_get_properties', 'flatcam_object_get_statistics', 'flatcam_inspect_board',
    'flatcam_measure_distance', 'flatcam_measure_angle', 'flatcam_measure_clearance', 'flatcam_measure_area',
    'flatcam_measure_length', 'flatcam_inspect_holes', 'flatcam_inspect_nearest', 'flatcam_inspect_at',
    'flatcam_inspect_area', 'flatcam_inspect_overlap', 'flatcam_inspect_difference',
    'flatcam_inspect_connectivity', 'flatcam_check_drill_alignment', 'flatcam_check_drc', 'flatcam_find_optimal',
    'flatcam_list_tools', 'flatcam_find_tools', 'flatcam_get_tool', 'flatcam_list_preprocessors',
    'flatcam_describe_preprocessor', 'flatcam_list_machine_profiles', 'flatcam_get_machine_profile',
    'flatcam_list_preferences', 'flatcam_get_preference', 'flatcam_application_version',
    'flatcam_application_paths', 'flatcam_discover_options', 'flatcam_get_path', 'flatcam_list_aperture_library',
    'flatcam_document_read', 'flatcam_document_find', 'flatcam_gcode_read', 'flatcam_gcode_find',
    'flatcam_inspect_gcode', 'flatcam_gcode_section', 'flatcam_check_gcode', 'flatcam_gcode_parts',
    'flatcam_machine_status',
    'flatcam_calculate_v_diameter', 'flatcam_calculate_v_depth', 'flatcam_calculate_feeds_speeds',
    'flatcam_calculate_plating', 'flatcam_calculate_tinning', 'flatcam_levelling_offsets', 'flatcam_milled_check',
    'flatcam_list_exclusion_zones', 'flatcam_object_exclusion_zones',
    'workflow_status', 'workflow_results'))
# A machine must be stopped at any time that the permission is on.
URGENT = ('flatcam_machine_stop', 'flatcam_machine_hold')
# They tell or change nothing of the project, so they also run during a save or a load.
DURING_FILE_WORK = ('app_get_state', 'workflow_status', 'workflow_cancel')
# The values of call_source with which a tool reads clicks; nobody edits an object then.
CLICK_TOOLS = ('measurement', 'markers_tool', 'fiducials_tool', 'qrcode_tool', '2_sided_tool',
               'copper_thieving_tool', 'geometry')
WAITS_FOR_CLICK = 'A FlatCAM tool waits for a click on the canvas. Ask the user to finish or close it.'
# The names of the checkboxes of Automation > External permissions.
PERMISSION_LABELS = dict(
    inspect='Inspection', capture='Capture', create='Creation', modify='Modification',
    remove_shape='Shape removal', delete_object='Object deletion', save_file='File saving',
    read_file='File reading', manage_project='Project management', settings='Session settings',
    machine='Machine control')
KIND_NAMES = dict(gerber='Gerber', geometry='Geometry', excellon='Excellon')
EDITOR_KINDS = dict(grb_editor='gerber', geo_editor='geometry', exc_editor='excellon')
VIEW_TOOLS = ('flatcam_view', 'flatcam_open_3d_area', 'flatcam_view_pcb_3d', 'flatcam_view_geometry_3d')
TYPES = dict(string=str, integer=int, boolean=bool, object=dict, array=list, null=type(None))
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


class ArgumentError(ValueError):
    """An argument that the tool cannot accept."""
    code = 'invalid_arguments'


class UserEditing(ValueError):
    """A tool that must wait until the user leaves the editor."""
    code = 'user_editing'


class NoSession(ValueError):
    """An editor tool without an editor session."""
    code = 'no_session'


class EditStopped(NoSession):
    """The user ended the edit with the Stop button."""
    code = 'stopped_by_user'

    def __init__(self):
        super().__init__('The user stopped this edit. Ask the user before you continue.')


NOUNS = dict(number='a number', integer='an integer', string='a string', boolean='true or false',
             object='an object', array='a list', null='null')
PLURALS = dict(number='numbers', integer='integers', string='strings', boolean='true or false values',
               object='objects', array='lists')


def _cut(value):
    """Text that comes from the request, short enough for an error."""
    return str(value)[:40]


def _expected(schema):
    kind = schema.get('type')
    if isinstance(kind, list):
        return ' or '.join(NOUNS[item] for item in kind)
    items = schema.get('items')
    if kind == 'array' and isinstance(items, dict) and items.get('type') in PLURALS:
        return 'a list of ' + PLURALS[items['type']]
    return NOUNS.get(kind)


def _choices(values, given=None):
    values = [str(item) for item in values]
    if len(values) == 1:
        return values[0]
    if len(values) <= 20:
        return 'one of ' + ', '.join(values)
    close = get_close_matches(given, values, 1) if isinstance(given, str) else []
    return 'a listed value, for example %s' % (close[0] if close else values[0])


def _one_of(options):
    """The sets of fields of which exactly 1 must be given."""
    texts = []
    for option in options:
        text = ' and '.join(option.get('required', ()))
        for key, field in option.get('properties', {}).items():
            if isinstance(field, dict):
                allowed = field.get('enum', [field.get('const')])
                text += ' (%s %s)' % (key, ' or '.join(map(str, allowed)))
        texts.append(text)
    return ', or '.join(texts)


def explain_parameter(value, schema, path=''):
    """Return None for a value that the schema accepts, else a short text with the path and the reason."""
    label = path or 'arguments'
    if schema is False:
        return label + ': not allowed here.'
    if schema is True:
        return None
    if 'enum' in schema and value not in schema['enum']:
        return '%s: expected %s.' % (label, _choices(schema['enum'], value))
    if 'const' in schema and value != schema['const']:
        return '%s: expected %s.' % (label, schema['const'])
    kind = schema.get('type')
    if kind in ('number', 'integer'):
        try:
            if type(value) is not int and (kind == 'integer' or type(value) is not float):
                return '%s: expected %s.' % (label, NOUNS[kind])
            if not isfinite(value):
                return label + ': expected a finite number.'
        except OverflowError:
            return label + ': the number is too large.'
        if 'minimum' in schema and value < schema['minimum']:
            return '%s: minimum is %s.' % (label, schema['minimum'])
        if 'maximum' in schema and value > schema['maximum']:
            return '%s: maximum is %s.' % (label, schema['maximum'])
        if 'exclusiveMinimum' in schema and value <= schema['exclusiveMinimum']:
            return '%s: must be more than %s.' % (label, schema['exclusiveMinimum'])
        if 'exclusiveMaximum' in schema and value >= schema['exclusiveMaximum']:
            return '%s: must be less than %s.' % (label, schema['exclusiveMaximum'])
        return None
    if isinstance(kind, list):
        reason = None
        for item in kind:
            problem = explain_parameter(value, dict(schema, type=item), path)
            if problem is None:
                return None
            # The reason of the matching type is more exact than the list of types.
            if type(value) is TYPES.get(item) or (item == 'number' and type(value) in (int, float)):
                reason = problem
        return reason or '%s: expected %s.' % (label, _expected(schema))
    # a prepared workflow step carries its arguments in a kind of dict
    if kind and type(value) is not TYPES[kind] and not (kind == 'object' and isinstance(value, dict)):
        return '%s: expected %s.' % (label, _expected(schema))
    if kind == 'array':
        if len(value) < schema.get('minItems', 0):
            return '%s: needs at least %d items.' % (label, schema['minItems'])
        if len(value) > schema.get('maxItems', len(value)):
            return '%s: at most %d items.' % (label, schema['maxItems'])
        for index, item in enumerate(value):
            problem = explain_parameter(item, schema.get('items', True), '%s[%d]' % (path, index))
            if problem:
                return problem
        # The catalog uses uniqueItems for arrays of names.
        if schema.get('uniqueItems') and len(set(value)) != len(value):
            return label + ': the items must be different.'
        return None
    if kind == 'string':
        if len(value.strip()) < schema.get('minLength', 0):
            if schema['minLength'] == 1:
                return label + ': must not be empty.'
            return '%s: needs at least %d characters.' % (label, schema['minLength'])
        if len(value) > schema.get('maxLength', len(value)):
            return '%s: at most %d characters.' % (label, schema['maxLength'])
        if 'pattern' in schema and re.fullmatch(schema['pattern'], value) is None:
            if path.rpartition('.')[2] == 'units':
                return label + ': expected mm or in.'
            return label + ': wrong form.'
        return None
    if 'properties' not in schema:
        return None
    if not isinstance(value, dict):
        return label + ': expected an object.'
    if len(value) < schema.get('minProperties', 0):
        return '%s: needs at least %d fields.' % (label, schema['minProperties'])
    fields = schema['properties']
    prefix = path + '.' if path else ''
    for key in schema.get('required', ()):
        if key not in value:
            field = fields.get(key) or {}
            if key == 'units':
                hint = ' Use mm or in.'
            elif 'enum' in field:
                hint = ' Use %s.' % _choices(field['enum'])
            else:
                hint = ' Expected %s.' % _expected(field) if _expected(field) else ''
            return '%s%s: missing.%s' % (prefix, key, hint)
    for key, required in schema.get('dependentRequired', {}).items():
        for other in required:
            if key in value and other not in value:
                return '%s%s: missing. %s needs it.' % (prefix, other, key)
    if not schema.get('additionalProperties', True):
        for key in value:
            if key not in fields:
                close = get_close_matches(str(key), fields, 1)
                hint = ' Did you mean %s?' % close[0] if close else ''
                return '%s%s: unknown.%s' % (prefix, _cut(key), hint)
    for key, item in value.items():
        if key in fields:
            problem = explain_parameter(item, fields[key], prefix + key)
            if problem:
                return problem
    if 'oneOf' in schema and sum(valid_parameter(value, option) for option in schema['oneOf']) != 1:
        return '%s: use %s.' % (label, _one_of(schema['oneOf']))
    return None


def valid_parameter(value, schema):
    """Check the argument constraints used by the Automation catalogs."""
    return explain_parameter(value, schema) is None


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
    add('flatcam_edit_objects', dict(names='array', selected='boolean', units='string', operations='array',
                                     tool='integer'),
        ['units', 'operations'], 'Supply names or selected:true. Apply [{op, params, as?}] to each in order. '
        'Saves each object independently as 1 undo step; stops on failure. Describe kind_op for params. A shape '
        'is named by a ref: results give the refs of new and changed shapes, ops get_shapes or find_at read them. '
        'Pass params.ref in place of id (refs for ids) and duplicates one|all for equal shapes. tool: the '
        'Geometry tool when the tools differ. Excellon/Geometry get_shapes: params offset, limit, at [x,y], '
        'tolerance, area [xmin,ymin,xmax,ymax], diameter (Excellon); next_offset if there are more rows.', False)
    for action, field, description in [
            ('search', 'query', 'Find tools by plain words (* for all). Set kind to search 1 editor only.'),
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
            '%s project object by exact name.%s' % (
                action.capitalize(), ' Creation supports gerber only.' if action == 'create' else ''), False)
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
    for op in sorted(fields if native else QUERY_OPS | set(OPERATIONS)):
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
                   Documents, ObjectDetails, Gcode, Machine, Machining, View, Workflows, Canvas.PROJECT)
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


STOP_WORDS = frozenset('a an and at be can do flatcam for from how i in into is it my of on or the this to tool with'.split())
# other words that a user has for a word of a tool name
SYNONYMS = dict(screenshot=('capture',), picture=('capture',), image=('capture',), draw=('add',), create=('add',),
                load=('import',), open=('import',), remove=('delete',), trace=('track',))
# words that mean 1 tool
PHRASES = {
    'open gerber': 'file_import', 'gerber file': 'file_import', 'load gerber': 'file_import',
    'ncc': 'copper_clear', 'non copper clear': 'copper_clear', 'drill hole': 'generate_gcode',
    'gcode': 'generate_gcode', 'board outline': 'cutout', 'isolation': 'isolate',
}


def _words(text):
    """The words of a search text or a tool name, without the plural "s"."""
    return [word[:-1] if len(word) > 3 and word.endswith('s') and not word.endswith('ss') else word
            for word in re.findall(r'[a-z0-9]+', text.casefold())]


def rank_tools(query, tools):
    """The names of the tools that match the words of the query, the best first."""
    words = list(dict.fromkeys(word for word in _words(query) if word not in STOP_WORDS))[:12]
    text = ' %s ' % ' '.join(words)
    targets = {target for phrase, target in PHRASES.items() if ' %s ' % phrase in text}
    ranked = []
    for name, tool in tools.items():
        parts = [part for part in _words(name) if part != 'flatcam']
        description = ' %s ' % ' '.join(_words(tool['description']))
        matched, score, used = 0, 0, set()
        for word in words:
            found = (word, *SYNONYMS.get(word, ()))
            hits = set(found).intersection(parts)
            points = 10 if hits else 5 if any(len(w) > 2 and w in name for w in found) else \
                1 if any(' %s ' % w in description for w in found) else 0
            used.update(hits)
            matched += bool(points)
            score += points
        phrase = name in targets or name.removeprefix('flatcam_') in targets
        if matched or phrase:
            exact = query.strip().casefold().replace(' ', '_') == name
            ranked.append(((exact, phrase, matched, score, len(used) / len(parts)), name))
    return [name for key, name in sorted(ranked, key=lambda item: item[0], reverse=True)]


def _signature(schema):
    """The arguments of a tool in 1 line. "?" marks an optional one."""
    parts = []
    for key, field in schema['properties'].items():
        text = key if key in schema['required'] else key + '?'
        if key == 'params' and field.get('properties'):
            text += '{%s}' % _signature(dict(field, required=field.get('required', ())))
        parts.append(text)
    return ', '.join(parts)


class Client:
    @property
    def profile(self):
        # a bridge lists the tools of the menu, whatever the panel shows for Direct HTTP
        return 'menu' if self.bridge else getattr(self.runner, 'mcp_profile', 'full')

    @property
    def tools(self):
        profile = self.profile
        if profile == 'menu':
            return {tool['name']: tool for tool in Menu.catalog()}
        if profile == 'compact':
            return COMPACT
        return {**self.catalog(), **COMPACT}

    def permitted_operations(self, operations):
        return sorted(op for op in operations if all(self.runner.permissions.get(p) for p in operation_permissions(op)))

    def catalog(self, kind=None):
        source = self.app.call_source
        tools = BY_KIND[kind] if kind else EDITOR_TOOLS.get(source, TOOLS)
        project = source == 'app' and not kind
        editing = source != 'app' and not kind and not self.runner.session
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
                if name == 'flatcam_edit_objects' and allowed('inspect'):
                    ops = ops + list(ObjectShapes.QUERY_NAMES)
                fields['operations'] = dict(operations, items=dict(item, properties=dict(
                    props, op=dict(type='string', enum=ops))))
                if not allowed('capture'):
                    fields.pop('capture', None)
                tool = dict(tool, inputSchema=dict(schema, properties=fields))
            result[name] = tool
        if (project or editing) and allowed('inspect'):
            for name, module in SERVICES.items():
                if (editing and name not in READS) or (name in VIEW_TOOLS and not self.runner.follow):
                    continue
                if allowed(module.PERMISSIONS[name]) and allowed(EXTRA_PERMISSIONS.get(name, 'inspect')):
                    result[name] = module.TOOLS[name]
            for name, module in PROJECT_HANDLERS.items():
                if editing and name in READS and allowed(module.PERMISSIONS[name]):
                    result[name] = module.TOOLS[name]
        if allowed('inspect') and allowed('machine'):
            result.update((name, SERVICES[name].TOOLS[name]) for name in URGENT)
        return result

    def __init__(self, app, record=None):
        self.app = app
        self.runner = app.automation
        # what stays for this client after the connection
        self.record = record or Record()
        # only a connection has to see a project before it changes it
        self.bound_check = record is not None
        # the server sets these from the headers: a bridge, and one that accepted another FlatCAM process
        self.bridge = self.foreign = False
        # True until the reply that tells the acceptance; the project of a read that is not the bound one
        self.accepted_now = False
        self.read_of = None
        self.session = None
        self.picture = None
        self.entries = []
        self.categories = set()
        self.loading = None
        self.finishing = None
        self.removed = False
        self.batch = None
        self.sequence = None
        self.closed = False
        # True from the Stop button until the client got the message
        self.stopped = False
        # the editor session and revision that this client left in an editor that it opened itself
        self.own = None
        self.own_changes = self.fresh = False
        self.workflow = None
        # the undo steps that this client made, each with the permissions that its Undo / Redo needs
        self.steps = self.record.steps
        # the permissions that the running project call asks for, a result that comes later and its last words
        self.used = None
        self.awaited = self.finisher = None
        # the objects that the running menu call made
        self.made = []

    def require(self, category):
        if self.used is not None:
            self.used.add(category)
        if self.closed:
            raise PermissionError('Client disconnected.')
        if not self.runner.permissions.get(category):
            raise PermissionError(self.blocked(category))

    def search(self, args, kind, catalog):
        source = self.app.call_source
        permitted = dict(catalog)
        if kind:
            known = dict(BY_KIND[kind])
        else:
            known = dict(EDITOR_TOOLS.get(source, TOOLS))
            if source == 'app':
                known = {name: tool for name, tool in known.items()
                         if name.startswith('flatcam_') or name in BEGIN or name == 'app_get_capabilities'}
                for name, module in {**SERVICES, **PROJECT_HANDLERS}.items():
                    known[name] = module.TOOLS[name]
                # the shape tools need an editor session, but a search from the project must find them
                for word, tools in BY_KIND.items():
                    shapes = [name for name in tools if name.startswith(word + '_') and
                              name not in BEGIN + COMMIT + ROLLBACK]
                    known.update((name, tools[name]) for name in shapes)
                    allowed = self.catalog(word)
                    permitted.update((name, allowed[name]) for name in shapes if name in allowed)
        known = {name: tool for name, tool in {**known, **permitted}.items() if name not in COMPACT}

        category = args.get('category', '').casefold().rstrip('_')
        if category == 'workflow':
            category = 'workflows'
        if category:
            known = {name: tool for name, tool in known.items() if tool_category(name) == category}
        query = args['query'].strip()
        ranked = list(known) if query == '*' else rank_tools(query, known)
        matches = [name for name in ranked if name in permitted]
        offset = args.get('offset', 0)
        limit = args.get('limit', len(matches) if query == '*' else 10)

        result = dict(tools=matches[offset:offset + limit])
        signatures = {name: _signature(permitted[name]['inputSchema']) for name in result['tools'][:10]}
        if signatures:
            result['signatures'] = signatures
        if query != '*' and not offset:
            blocked = {}
            for name in ranked[:10]:
                needed = None if name in permitted else self.missing_permission(name)
                if needed:
                    blocked[name] = PERMISSION_LABELS.get(needed, needed)
            if blocked:
                result['blocked'] = blocked
        if offset + limit < len(matches):
            result.update(total=len(matches), next_offset=offset + limit)
        if not ranked:
            result['hint'] = ('No tool matches. Try 1 or 2 plain words, such as "add track", "import", "cutout" or '
                              '"capture". Or use query "*" with a category from app_get_capabilities.')
        return result

    @staticmethod
    def blocked(category):
        return 'Blocked. Ask the user to tick "%s" in Automation > External permissions.' % (
            PERMISSION_LABELS.get(category, category))

    def edited_name(self):
        """The object that the editor of the user holds, or None when the user edits nothing."""
        source = self.app.call_source
        # an open editor disables the project tree, also while a tool in it waits for a click
        if source == 'app' or self.runner.session or \
                (source in CLICK_TOOLS and self.app.ui.project_frame.isEnabled()):
            return None
        active = self.app.collection.get_active()
        return str(self.app.call_source) if active is None else active.obj_options['name']

    def require_idle(self, name):
        """Refuse the tool during a session, a save or a load; while the user edits, only READS run."""
        if name in URGENT:
            return
        app = self.app
        if self.runner.session or self.loading or self.finishing or self.batch:
            raise ValueError('An editor session is active. Finish or cancel it first.')
        if name not in DURING_FILE_WORK and (
                app.save_in_progress or app.project_save_pending or app.f_handlers._load is not None
                or app.app_obj.load_batches or getattr(app.geo_editor, '_source_save_pending', False) is True):
            raise ValueError('A project save or load is running. Try again when it ends.')
        if app.call_source != 'app' and name not in READS:
            raise UserEditing(self.editing_text())

    def editing_text(self):
        """Why a change cannot run while call_source is not 'app', and what ends this state."""
        source = self.app.call_source
        if source in CLICK_TOOLS:
            return WAITS_FOR_CLICK
        name = self.edited_name()
        if self.owns_editor():
            begin = 'automation_begin, then ' if self.session is None else ''
            return "The editor of '%s' is open. Save and close it with %s%s_finish_edit." % (
                name, begin, EDITOR_KINDS[source])
        if self.session is not None and self.call_source == source and \
                self.app.collection.get_active() is self.source:
            return "The editor of '%s' is open. Only the user can save or close it. Ask the user." % name
        return "The user edits '%s' now. Ask the user to save or close it." % name

    def owns_editor(self):
        """True while the editor that this client opened holds only what this client left in it."""
        return (self.own is not None and self.app.call_source == self.call_source
                and (edited_object_is_removed(self.app) or self.app.collection.get_active() is self.source)
                and self.own == (self._editor_session(), self._revision()))

    def with_unsaved(self, result):
        """Tell the client that a read shows the last saved state of the object that the user edits."""
        name = self.edited_name()
        if name is None or result is None:
            return result
        if not isinstance(result, Future):
            return dict(result, unsaved=name)

        def mark(done):
            if not done.cancelled() and done.exception() is None:
                done.result()['unsaved'] = name

        result.add_done_callback(mark)
        return result

    def missing_permission(self, name):
        if name in SERVICES:
            needed = ('inspect', SERVICES[name].PERMISSIONS[name], EXTRA_PERMISSIONS.get(name, 'inspect'))
        elif name in PROJECT_HANDLERS:
            needed = ('inspect', PROJECT_HANDLERS[name].PERMISSIONS[name])
        elif name == 'flatcam_create_object':
            needed = ('create',)
        elif name in ('automation_set_snap', 'automation_import_shapes'):
            needed = ('inspect', 'settings' if name == 'automation_set_snap' else 'create')
        elif name.startswith('canvas_capture'):
            needed = ('capture',)
        elif name in HISTORY:
            needed = ('modify',)
        else:
            operation = name.partition('_')[2]
            needed = operation_permissions(operation) if operation in OPERATION_PERMISSION else ('inspect',)
        return next((c for c in needed if not self.runner.permissions.get(c)), None)

    def unavailable(self, name, kind=None):
        """The error for a tool that this context cannot run. It says what the client must do."""
        if not isinstance(name, str):
            return ArgumentError('name: expected a string.')
        kinds = [key for key in BY_KIND if name in BY_KIND[key]]
        project = (name in SERVICES or name in PROJECT_HANDLERS or name in BEGIN or name == 'app_get_capabilities'
                   or (name.startswith('flatcam_') and name in TOOLS))
        if not project and not kinds:
            every = set(SERVICES).union(*BY_KIND.values())
            close = get_close_matches(name, every, 1)
            hint = "Did you mean '%s'?" % close[0] if close else 'Find one with automation_search.'
            return ArgumentError("No tool has the name '%s'. %s" % (_cut(name), hint))
        if project:
            if self.app.call_source != 'app' and name not in READS:
                try:
                    self.require_idle(name)
                except ValueError as exc:
                    return exc
        elif kind not in kinds and EDITOR_KINDS.get(self.app.call_source) not in kinds:
            if len(kinds) > 1:
                return ValueError('%s is only available in an editor session. Start it with automation_begin.' % name)
            word = KIND_NAMES[kinds[0]]
            return ValueError('%s is only available in a %s editor session. Start it with automation_begin on a '
                              '%s object.' % (name, word, word))
        category = self.missing_permission(name)
        if category:
            return PermissionError(self.blocked(category))
        if (name in VIEW_TOOLS or name == 'flatcam_zoom_objects' or name.startswith('canvas_zoom')) \
                and not self.runner.follow:
            return PermissionError('Ask the user to enable Follow the AI view.')
        return ValueError('%s is not available now.' % name)

    @staticmethod
    def check_names(names, objects):
        if not isinstance(names, list):
            raise ArgumentError('names: expected a list of object names.')
        seen = set()
        for name in names:
            if not isinstance(name, str) or name not in objects:
                raise ValueError("names: no object has the name '%s'. Call flatcam_list_objects." % _cut(name))
            if name in seen:
                raise ValueError("names: '%s' is in the list twice." % _cut(name))
            seen.add(name)

    def busy(self):
        """True while work of this client runs, also work that goes on after the answer of its call."""
        return (self.workflow is not None and self.workflow.state == 'running') or self.sequence is not None \
            or (self.awaited is not None and not self.awaited.done())

    def editing(self):
        """True while the edit session of this client is open."""
        return self.session is not None and self.runner.session == self.session

    def roll_back(self):
        """Roll back the open edit session, and close an editor that this client opened and did not commit in."""
        if not self.editing():
            return
        self.runner.rollback(self.session)
        self.session = None
        if self.opened and not self.own_changes and self.app.call_source == self.call_source:
            self._check_exit()
            self._exit_editor('discard', self.runner.revision)

    def stop_edit(self):
        """The Stop button: end only the open edit, with a rollback. The client stays and is told."""
        if not self.editing():
            return
        self.stopped = True
        if self.workflow is not None:
            self.workflow.cancel()
        if self.awaited is not None:
            self.awaited.cancel()
        self.workflow = self.awaited = self.finisher = None
        self.loading = self.batch = self.sequence = None
        try:
            self.roll_back()
        finally:
            # no call waits for the end of the editor exit
            self.finishing = None

    def _tell_stopped(self):
        if self.stopped:
            self.stopped = False
            raise EditStopped()

    def close(self):
        self.closed = True
        Settings.close(self)
        if self.workflow is not None:
            self.workflow.cancel()
            self.workflow = None
        self.runner.capture.discard(self.picture)
        self.runner.disconnect_external(self.session)
        self.session = None
        self.entries.clear()
        self.loading = self.batch = self.finishing = self.sequence = None
        if self.awaited is not None:
            self.awaited.cancel()
        self.awaited = self.finisher = None

    def collection(self, name, args):
        app = self.app
        self.require('create' if name == 'flatcam_create_object' else 'inspect')
        if name in READS and not self.runner.session:
            self.require_idle(name)
        objects = {o.obj_options['name']: o for o in app.collection.get_list()}
        if name == 'flatcam_list_objects':
            return self.with_unsaved(dict(status='ok', objects=[dict(name=k, kind=o.kind)
                                                                for k, o in objects.items()]))
        if name in ('flatcam_get_objects', 'flatcam_get_selection', 'flatcam_select_objects', 'flatcam_edit_objects'):
            names = args.get('names')
            if 'names' in args:
                if not names:
                    raise ArgumentError('names: needs at least 1 name.')
                self.check_names(names, objects)
            if name == 'flatcam_get_objects':
                return self.with_unsaved(dict(status='ok', objects=[dict(name=n, kind=objects[n].kind)
                                                                    for n in names]))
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
                elif names:
                    raise ArgumentError('names: action %s takes no names.' % action)
                else:
                    raise ArgumentError('names: missing. Action %s needs names.' % action)
                self.select(wanted, objects)
                selected = [o.obj_options['name'] for o in app.collection.get_selected()]
            report = dict(status='ok', objects=[dict(name=n, kind=objects[n].kind) for n in selected])
            return self.with_unsaved(report) if name in READS else report
        target = args['name']
        if name == 'flatcam_create_object':
            self.require_idle(name)
            if target in objects:
                raise ValueError("name: an object has the name '%s' already." % _cut(target))
            if args['kind'] != 'gerber':
                raise ArgumentError('kind: expected gerber.')
            before = list(objects.values())
            if app.app_obj.new_gerber_object(target, autoselected=False) == 'fail':
                raise ValueError('Could not create Gerber.')
            self._note_made(before, None)
            return dict(status='ok', name=target, kind='gerber')
        if target not in objects:
            raise ValueError("name: no object has the name '%s'. Call flatcam_list_objects." % _cut(target))
        if name == 'flatcam_select_object':
            self.require_idle(name)
            app.collection.set_all_inactive()
            app.collection.set_active(target)
            if app.collection.get_active() is not objects[target]:
                raise ValueError('Could not select object.')
        report = dict(status='ok', name=target, kind=objects[target].kind)
        return self.with_unsaved(report) if name in READS else report

    def targets(self, args):
        collection = self.app.collection
        if ('names' in args) == args.get('selected', False):
            raise ValueError('Supply names or selected:true.')
        if 'names' in args:
            names = args['names']
            objects = {o.obj_options['name']: o for o in collection.get_list()}
            self.check_names(names, objects)
            targets = [objects[n] for n in names]
        else:
            targets = list(collection.get_selected())
        if not targets or any(getattr(obj, 'deleted', False) for obj in targets):
            raise ValueError('Expected at least one live project object.')
        return targets

    def project_action(self, name, args):
        """
        Run a project tool. The undo steps that it makes go to self.steps, with the permissions that it used. A step
        of another thread, or from inside a dialog, is the user's.
        """
        objects = self.app.collection.get_list()
        history = history_of(self.app)
        before = list(history.undo_stack) if history.is_recording() else None
        outer, self.used = self.used, set()
        try:
            result = self._project_action(name, args)
        finally:
            used, self.used = self.used, outer
        self._note_made(objects, result)
        if before is not None and not isinstance(result, Future) and history_of(self.app) is history:
            here = history_place()
            for step in history.undo_stack:
                if not any(step is old for old in before) and all(
                        part.origin == here for part in (step, *getattr(step, 'steps', ()))):
                    self.steps.setdefault(step, frozenset(used))
        return result

    def _note_made(self, before, result):
        """
        Keep in self.made the new objects that this call made. An object of a job of the user that arrived during the
        call is taken out of the names in the result.
        """
        here = history_place()
        theirs = set()
        for obj in self.app.collection.get_list():
            if obj not in before:
                if getattr(obj, 'made_at', None) == here:
                    self.made.append(obj)
                else:
                    theirs.add(obj.obj_options['name'])
        if not theirs or not isinstance(result, dict):
            return
        if 'created' in result:
            result['created'] = [name for name in result['created'] if name not in theirs]
        # an import: the objects of each file
        for item in result.get('completed', ()):
            if isinstance(item, dict) and 'objects' in item:
                item['objects'] = [o for o in item['objects'] if o['name'] not in theirs]

    def _project_action(self, name, args):
        # first: the refusal of a busy editor names the object of the user
        self.require('inspect')
        self.require_idle(name)
        if name in SERVICES:
            module = SERVICES[name]
            self.require(module.PERMISSIONS[name])
            if name in EXTRA_PERMISSIONS:
                self.require(EXTRA_PERMISSIONS[name])
            result = module.dispatch(self, name, args)
            return self.with_unsaved(result) if name in READS else result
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
        result = handler.dispatch(self, name, args, targets)
        return self.with_unsaved(result) if name in READS else result

    def select(self, names, objects):
        collection = self.app.collection
        collection.set_all_inactive()
        for target in names:
            collection.set_active(target)
        if {id(o) for o in collection.get_selected()} != {id(objects[n]) for n in names}:
            raise ValueError('Could not set project selection.')

    def begin(self, target):
        self.require('inspect')
        if self.app.call_source in CLICK_TOOLS:
            raise UserEditing(WAITS_FOR_CLICK)
        r = self.runner
        if r.session:
            raise ValueError('An edit session is already active.')
        self.fresh = self.app.call_source == 'app'
        self.opened = self.fresh or self.owns_editor()
        if self.fresh:
            self.own, self.own_changes = None, False
        if self.fresh:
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
                self.fresh and (r.editor.history.undo_stack or r.editor.history.redo_stack)):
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
        self._mark_own()
        return dict(status='ok', session=self.session, target=target, revision=0, units=r.storage.units,
                    operations=self.permitted_operations(r.operations))

    def _stack(self, redo=False):
        e = self.editor
        if self.call_source == 'geo_editor':
            return e._history_redo if redo else e._history_undo
        return e.history.redo_stack if redo else e.history.undo_stack

    def _mark_own(self):
        self.own = (self._editor_session(), self._revision()) if self.opened else None

    def _exit_editor(self, action, revision):
        self.session = None
        self.entries.clear()
        keyword = 'gerber_action' if self.call_source == 'grb_editor' else 'editor_action'
        # read before the exit, which releases the editor
        self.removed = edited_object_is_removed(self.app)
        if self.app.on_editing_finished(**{keyword: action}) == 'fail':
            raise ValueError('Editor could not exit. Review the editor locally.')
        # a refused exit leaves the editor of this client its own, so it can try again
        self.own = None
        self.finishing = (revision, monotonic() + 15)

    def _without_session(self, name, args):
        """An editor tool when no session is active. Only the finish of the client's own editor can run."""
        source = self.app.call_source
        # a removed object: nothing is saved, so an open or a cancelled session of this client can end too
        removed = ((self.own is not None or self.session is not None) and source == self.call_source
                   and edited_object_is_removed(self.app))
        finish = name.endswith('_finish_edit') and (self.session is not None or removed) or \
            removed and name.endswith('_cancel_edit')
        if finish and removed and (self.owns_editor() or (
                self.session is not None and self.runner.session == self.session and self.opened
                and self.editor_session == self._editor_session())):
            self.require('inspect')
            return self._exit_editor('discard', args['expected_revision'])
        if finish and self.owns_editor():
            if args['expected_revision'] != self.revision:
                raise ValueError('Stale revision or inactive client.')
            self.require('inspect')
            for category in self.categories:
                self.require(category)
            self._check_exit()
            return self._exit_editor('save' if self.own_changes else 'discard', self.revision)
        if finish and source in EDITOR_KINDS:
            raise UserEditing(self.editing_text())
        error = self.unavailable(name)
        if isinstance(error, PermissionError):
            raise error
        if source in EDITOR_KINDS:
            error = "No editor session. Call automation_begin with the target '%s'." % self.edited_name()
        raise NoSession(str(error))

    def _editor_session(self):
        return self.editor._history_session if self.call_source == 'geo_editor' else self.editor.history.session

    def _check_exit(self):
        if self.app.call_source != self.call_source or self.editor_session != self._editor_session() or \
                not (edited_object_is_removed(self.app) or self.app.collection.get_active() is self.source):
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
        if self.own is not None:
            self.own = (self.own[0], self.geometry_revision)
        return dict(status='ok', revision=self.revision)

    def edit_objects(self, args, objects, names, selected):
        units, operations = args['units'], args['operations']
        self.require_idle('flatcam_edit_objects')
        if not names:
            raise ArgumentError('names: select at least 1 object.')
        if not operations:
            raise ArgumentError('operations: needs at least 1 item.')
        if units.upper() not in ('MM', 'IN', 'INCH'):
            raise ArgumentError('units: expected mm or in.')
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
            queries = ObjectShapes.QUERY_NAMES if kind == 'gerber' else ('get_shapes',)
            supported = [*supported, *queries]
            aliases = {}
            for index, item in enumerate(operations):
                try:
                    op, alias = self._check_operation(kind, self._without_refs(item), aliases, units, supported)
                except ValueError as exc:
                    what = _cut(item.get('op')) if isinstance(item, dict) else '?'
                    raise ArgumentError('operations[%d] (%s) for %s: %s' % (index, what, target, exc)) from exc
                if alias:
                    aliases[alias] = alias
                if op not in ObjectShapes.QUERY_NAMES:
                    categories.update(operation_permissions(op))
        for category in categories:
            self.require(category)
        self.sequence = self._edit_shapes(objects, names, units, operations, categories, args.get('tool'))
        return self.operation_progress()

    @staticmethod
    def _without_refs(item):
        """The operation with 'ref' / 'refs' under the names of the schema ('id' / 'ids'), for its check."""
        params = item.get('params') if isinstance(item, dict) else None
        if not isinstance(params, dict):
            return item
        params = dict(params)
        if params.pop('duplicates', None) not in (None, 'one', 'all'):
            raise ValueError('duplicates: expected "one" or "all".')
        for given, name in (('ref', 'id'), ('refs', 'ids')):
            if given in params:
                if name in params:
                    raise ValueError('%s: supply %s or %s.' % (given, given, name))
                params[name] = params.pop(given)
        return dict(item, params=params)

    @staticmethod
    def _check_operation(kind, item, aliases, units, supported):
        op, _, alias = resolve(item, aliases, units, supported)
        params = item['params']
        schema = BY_KIND[kind][kind + '_' + op]['inputSchema']['properties'].get(
            'params', dict(type='object', additionalProperties=False))
        if op == 'get_shapes' and kind != 'gerber':
            schema = ObjectShapes.GET_SHAPES_SCHEMAS[kind]
        problem = explain_parameter(params, schema, 'params')
        if problem:
            raise ValueError(problem)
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
        return op, alias

    def _edit_shapes(self, objects, names, units, operations, categories, tool):
        completed, details = [], {}
        report = dict(status='ok', completed=completed, remaining=[], objects=details)
        for index, target in enumerate(names):
            try:
                if self.app.call_source != 'app' or self.runner.session or \
                        self.app.collection.get_by_name(target) is not objects[target]:
                    editing = self.app.call_source != 'app' or self.runner.session
                    report['code'] = 'user_editing' if editing else 'object_changed'
                    raise ValueError('Project or target changed.')
                for category in categories:
                    self.require(category)
                shapes = ObjectShapes.load(self.app, objects[target], tool)
                results = ObjectShapes.run(shapes, operations, units)
                if results[-1]['status'] != 'ok':
                    failure = results[-1]
                    report.update(code=failure.get('code', 'invalid_operation'), index=failure['index'])
                    raise ValueError('operations[%d] (%s): %s'
                                     % (failure['index'], failure['op'], failure['message']))
                found = [{k: v for k, v in r.items() if k not in ('status', 'index')}
                         for r in results if r['op'] in ObjectShapes.QUERY_NAMES]
                if len(found) == len(results):
                    detail = dict(changed=False)
                    if shapes.warnings:
                        detail['warning'] = ' '.join(shapes.warnings)
                else:
                    saving = ObjectShapes.save(self, shapes, 'MCP edit', categories)
                    while not saving.done():
                        yield
                    if saving.cancelled():
                        report['code'] = 'cancelled'
                        raise ValueError('The call was cancelled. The object did not change.')
                    detail = saving.result()
                    if detail.pop('status') != 'ok':
                        report['code'] = detail['code']
                        raise ValueError(detail['message'])
                if found:
                    detail['found'] = found
                details[target] = detail
                completed.append(target)
            except Exception as exc:
                report.update(status='error', message=str(exc), failed=target, remaining=names[index + 1:])
                if isinstance(exc, PermissionError):
                    report['code'] = 'permission_denied'
                elif isinstance(exc, ObjectShapes.ShapeError):
                    report['code'] = exc.code
                elif isinstance(exc, ValueError):
                    # the load refused the object, unless a step above gave its own code
                    report.setdefault('code', 'invalid_target')
                break
            if index + 1 < len(names):
                yield
        return report

    @staticmethod
    def urgent(name, args):
        """True for a stop or a hold of the machine, direct or through automation_execute."""
        if name == 'automation_execute' and isinstance(args, dict):
            name = args.get('name')
        elif name == 'flatcam_machine' and Menu.urgent_action(args):
            return True
        return name in URGENT

    def _active_project(self):
        projects = self.app.projects
        return None if projects is None else projects.active

    def _foreign(self):
        return self.foreign and not self.record.accepted

    def _status_tool(self):
        return 'flatcam_status' if self.profile == 'menu' else 'app_get_state'

    def _changed_text(self, project):
        wanted = "'%s'" % project.name
        if self._foreign():
            start = ("This is a different FlatCAM: the one that you used is closed. The active project here is %s."
                     % wanted)
        elif self.record.saw(project):
            start = "The project %s was emptied after you saw it." % wanted
            wanted = 'what it holds now'
        else:
            start = "The active project is now %s, not '%s'." % (wanted, self.record.name)
        return ("%s Stop. If the user's request is for %s, call %s with accept_project \"%s\". If you are not "
                "sure, ask the user." % (start, wanted, self._status_tool(), Records.key_of(project)))

    def see_project(self, accept=None):
        """
        The status call: bind the active project, or tell why not. `accept` is the key that the client sends back.

        :return:    the keys that the status result gets
        """
        project = self._active_project()
        if not self.bound_check or project is None:
            return {}
        if accept == Records.key_of(project):
            self.record.accepted = self.accepted_now = True
        elif self._foreign() or (self.record.project is not None and not self.record.holds(project)):
            return dict(project_changed=self._changed_text(project), accept=Records.key_of(project))
        self.record.bind(project)
        return {}

    def binding_refusal(self, name):
        """None, or the refusal of the change `name`: a client can change only the project that it saw."""
        project = self._active_project()
        # without the permission the tool refuses by itself, and says so
        if not self.bound_check or project is None or self.record.holds(project) or self.missing_permission(name):
            return None
        if name in SERVICES or name in PROJECT_HANDLERS:
            self.require_idle(name)
        if self.record.project is None:
            return dict(status='error', code='status_needed',
                        message='Call %s before the first change.' % self._status_tool())
        return dict(status='error', code='project_changed', message=self._changed_text(project))

    def _changes(self, name, args):
        """True for a tool that changes something: not a read, a query of shapes, a stop or a catalog call."""
        if not isinstance(name, str) or name in READS or name in URGENT + DURING_FILE_WORK or name in COMPACT:
            return False
        if name not in SERVICES and name not in PROJECT_HANDLERS and \
                name not in EDITOR_TOOLS.get(self.app.call_source, TOOLS):
            return False
        if name.startswith(('gerber_', 'geometry_', 'excellon_')):
            op = name.split('_', 1)[1]
            return op not in QUERY_OPS and op != 'diagnostics'
        if name in ('flatcam_edit_objects', 'automation_execute_batch'):
            from appMCP import MenuRouter

            operations = args.get('operations') if isinstance(args, dict) else None
            return not (isinstance(operations, list) and operations and all(
                isinstance(item, dict) and isinstance(item.get('op'), str) and MenuRouter._is_read(item['op'])
                for item in operations))
        return True

    def call(self, name, args):
        urgent = self.urgent(name, args)
        # a stop beside a running read keeps what the read gets
        if not urgent:
            self.read_of = None
            self._tell_stopped()
        if self.bound_check and not self.closed and isinstance(name, str):
            tool = args.get('name') if name == 'automation_execute' and isinstance(args, dict) else name
            status = tool in ('flatcam_status', 'flatcam_help', 'app_get_state',
                              'automation_search', 'automation_describe')
            # the other FlatCAM gets nothing, also no stop: its machine is not the one that the client used
            if self._foreign() and not status:
                return dict(status='error', code='project_changed',
                            message='Nothing was sent to the machine. The FlatCAM that you used is closed.')
            project = self._active_project()
            if not status and not urgent and project is not None and self.record.project is not None \
                    and not self.record.holds(project):
                self.read_of = project.name
        if not urgent and self.workflow is not None and self.workflow.state == 'running':
            raise ValueError('Workflow in progress.')
        if not urgent and self.sequence is not None:
            raise ValueError('Object edits are in progress.')
        if not urgent and self.awaited is not None and not self.awaited.done():
            raise ValueError('Another tool is running.')
        if self.closed or not isinstance(name, str):
            raise ValueError('Inactive client or invalid tool name.')
        if not urgent:
            self.made = []
        if name in Menu.GROUPS:
            from appMCP import MenuRouter

            return MenuRouter.dispatch(self, name, args)
        if self.profile == 'compact' and name not in COMPACT:
            raise ValueError('Use automation_execute.')
        return self._call(name, args)

    def _call(self, name, args, cleanup=False):
        if not cleanup and self._changes(name, args):
            refusal = self.binding_refusal(name)
            if refusal:
                return refusal
        if isinstance(name, str) and (name in SERVICES or name in PROJECT_HANDLERS):
            tool = SERVICES[name].TOOLS[name] if name in SERVICES else TOOLS[name]
            problem = explain_parameter(args, tool['inputSchema'])
            if problem:
                raise ArgumentError(problem)
            return self.project_action(name, args)
        tools = EDITOR_TOOLS.get(self.app.call_source, TOOLS)
        if not isinstance(name, str) or name not in tools or (
                self.app.call_source != 'app' and name in PROJECT_ONLY):
            raise self.unavailable(name)
        schema = tools[name]['inputSchema']
        # Only the fields and their types: the tools check the values with their own, exact errors.
        fields = {key: dict(type=field['type'], **(dict(minLength=1) if field['type'] == 'string' else {}))
                  for key, field in schema['properties'].items()}
        problem = explain_parameter(args, dict(schema, properties=fields, additionalProperties=False))
        if problem:
            raise ArgumentError(problem)
        if name == 'automation_execute':
            if args['name'] in COMPACT:
                raise ArgumentError('name: call %s directly, not through automation_execute.' % args['name'])
            return self._call(args['name'], args.get('arguments', {}))
        if name in COMPACT:
            kind = args.get('kind')
            if kind and kind not in BY_KIND:
                raise ArgumentError('kind: expected %s.' % _choices(BY_KIND))
            catalog = self.catalog(kind)
            if name == 'automation_search':
                problem = explain_parameter(args, schema)
                if problem:
                    raise ArgumentError(problem)
                return self.search(args, kind, catalog)
            if args['name'] not in catalog:
                raise self.unavailable(args['name'], kind)
            return catalog[args['name']]
        if name == 'app_get_capabilities':
            self.require('inspect')
            catalog = self.catalog()
            return self.with_unsaved(dict(status='ok', context=self.app.call_source, total=len(catalog),
                                          categories=dict(Counter(tool_category(key) for key in catalog))))
        if name.startswith('flatcam_'):
            return self.collection(name, args)
        if name in BEGIN:
            if name == 'gerber_start_edit' and self.app.call_source == 'app' and \
                    self.collection('flatcam_get_object', {'name': args['target']})['kind'] != 'gerber':
                raise ValueError('Expected a Gerber object.')
            return self.begin(args['target'])
        if self.app.call_source in CLICK_TOOLS:
            raise UserEditing(WAITS_FOR_CLICK)
        if self.session is None:
            return self._without_session(name, args)
        if args['session'] != self.session:
            raise PermissionError('session: wrong ID. Use the session from automation_begin.')
        if args['target'] != self.target:
            raise PermissionError("target: the session edits '%s'." % self.target)
        if args['units'].upper() not in ('MM', 'IN', 'INCH'):
            raise PermissionError('units: expected mm or in.')
        if name in HISTORY:
            return self.history(name, args)
        r = self.runner
        if not r.session or name.endswith(('_finish_edit', '_cancel_edit')) and edited_object_is_removed(self.app):
            return self._without_session(name, args)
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
            problem = explain_parameter(args, schema)
            if problem:
                raise ArgumentError(problem)
            if r.running or r.editor.in_action:
                raise ValueError('The editor is busy. Try again.')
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
            # the cancel of a later session must not discard what an earlier commit left in the editor
            exit_editor = self.opened and not name.startswith('automation_') and (
                name in COMMIT or not self.own_changes)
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
                self.own_changes = self.own_changes or bool(revision)
                self._mark_own()
            else:
                r.rollback(self.session)
                self.session = None
                self._mark_own()
            if exit_editor:
                # Ending the session emits synchronous UI callbacks. They must
                # not cause an editor opened in the meantime to be closed.
                self._check_exit()
                if self.closed:
                    raise ValueError('Client disconnected before editor exit.')
                # Inspection alone must not rewrite the object through a round trip.
                return self._exit_editor('save' if name in COMMIT and self.own_changes else 'discard', revision)
            return dict(status='ok', revision=revision, editor_open=True)
        if name in Canvas.TOOLS:
            options = {k: v for k, v in args.items() if k not in SCOPE}
            return Canvas.dispatch(r, name, dict(options, units=args['units']))
        if name.startswith(('gerber_', 'geometry_', 'excellon_')):
            op = name.split('_', 1)[1]
            if op in QUERY_OPS or op == 'diagnostics':
                return r.query(self.session, dict(args, op=op))
            args = dict(args)
            args['operations'] = [dict(op=op, params=args.pop('params', {}))]
        if 'capture' in args:
            self.require('capture')
        results = r.execute(self.session, args)
        self.batch = (results, len(args['operations']))
        return self._progress()

    def progress(self):
        self._tell_stopped()
        if self.awaited is not None:
            if not self.awaited.done():
                return None
            future, self.awaited = self.awaited, None
            result = future.result()
        elif self.workflow is not None and self.workflow.state == 'running':
            result = self.workflow.advance(self)
        else:
            result = self.operation_progress()
        if result is not None and self.finisher is not None:
            finisher, self.finisher = self.finisher, None
            result = finisher(result)
        return result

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
            response = dict(status='ok', revision=revision, editor_open=False)
            if self.removed:
                response.update(message='The edited object no longer exists, so nothing was saved.',
                                next='Call flatcam_list_objects.')
            return response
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
