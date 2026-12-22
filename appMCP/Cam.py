"""Typed, in-memory CAM operations; never enter the Tcl interpreter."""

from importlib import import_module
from math import isfinite

from PyQt6 import QtCore

from appAutomation.Automation import _unit_factor
from appCommon.JobCause import JobCause
from appHandlers.appHistory import history_of


TOOLS = {}
PERMISSIONS = {}
OPERATIONS = {}
MAX_TARGETS = 20
MAX_OUTPUTS = 100


def _number(minimum=None, maximum=None, positive=False, integer=False):
    schema = dict(type='integer' if integer else 'number')
    if minimum is not None:
        schema['minimum'] = minimum
    if maximum is not None:
        schema['maximum'] = maximum
    if positive:
        schema['exclusiveMinimum'] = 0
    return schema


def _enum(*values):
    return dict(type='string', enum=list(values))


def _array(items, minimum=1, maximum=20):
    return dict(type='array', items=items, minItems=minimum, maxItems=maximum)


BOOL = dict(type='boolean')
TEXT = dict(type='string', minLength=1, maxLength=200)
POSITIVE = _number(positive=True)
NONNEGATIVE = _number(0)
PERCENT = _number(0, 99.9999)
DIAMETERS = _array(POSITIVE)
REFERENCE = TEXT


def _operation(operation, handler, kinds, description, fields, lengths=(), required=()):
    name = 'flatcam_' + operation
    settings = dict(type='object', properties=fields, required=list(required), additionalProperties=False)
    schema = dict(type='object', properties=dict(
        names=_array(TEXT, maximum=MAX_TARGETS), selected=BOOL,
        outnames=_array(TEXT, maximum=MAX_TARGETS), units=_enum('mm', 'in', 'MM', 'IN'),
        settings=settings), required=['outnames', 'units', 'settings'], additionalProperties=False)
    TOOLS[name] = dict(name=name, description=(
        'Supply names or selected:true, and one available outname per target in outnames. '
        'Lengths use units (mm/in), except etch thickness/offset always microns. '
        'Unspecified settings use native preferences. Creates in-memory objects only; waits for completion. '
        + description), inputSchema=schema)
    PERMISSIONS[name] = 'create'
    OPERATIONS[name] = (handler, kinds, set(lengths))


_operation('isolate', 'Isolate', ('gerber',),
           'Isolation routing, including rest machining and Voronoi. Default: one combined pass, no pad passes. '
           'Multiple results use outname plus native suffixes; reserve an unused output prefix.', dict(
    dia=DIAMETERS, passes=_number(1, 100, integer=True), overlap=PERCENT, combine=BOOL,
    iso_type=dict(type='integer', enum=[0, 1, 2]), clear_leftovers=BOOL, boundary=REFERENCE,
    trace_boundary=BOOL, milling_type=_enum('cl', 'cv'), pad_passes=_number(0, 100, integer=True),
    tool_shape=_enum('C1', 'C2', 'C3', 'C4', 'B', 'V', 'L'), vtipdia=POSITIVE,
    vtipangle=_number(0.001, 179.999), cutz=_number(), simplify=NONNEGATIVE,
    except_obj=REFERENCE, use_zones=BOOL, rest=BOOL, forced_rest=BOOL, ref_obj=REFERENCE,
    area=_array(_number(), 4, 200), check_valid=BOOL, strategy=_enum('offset', 'voronoi'),
    voronoi_spacing=POSITIVE, pad_isolation=BOOL),
    lengths=('dia', 'vtipdia', 'cutz', 'simplify', 'area', 'voronoi_spacing'), required=('dia',))

_CLEARING = dict(tooldia=DIAMETERS, overlap=PERCENT, order=_enum('no', 'fwd', 'rev'),
                 method=_enum('standard', 'seed', 'lines', 'combo', 'crosshatch'),
                 angle=_number(), connect=BOOL, contour=BOOL, offset=NONNEGATIVE, rest=BOOL,
                 all=BOOL, ref=REFERENCE, box=REFERENCE, area=_array(_number(), 4, 4),
                 single=_array(_number(), 2, 2), exclude=REFERENCE, use_zones=BOOL,
                 final_cleanup=BOOL, clear_milling=_enum('none', 'climb', 'conv'), simplification=NONNEGATIVE)
_operation('copper_clear', 'CopperClear', ('gerber', 'geometry'), 'Non-copper clearing (NCC).',
           dict(_CLEARING, margin=_number(), iso_tooldia=DIAMETERS, milling_type=_enum('cl', 'cv')),
           lengths=('tooldia', 'margin', 'offset', 'area', 'single', 'iso_tooldia', 'simplification'),
           required=('tooldia',))
_operation('paint', 'Paint', ('gerber', 'geometry'), 'Fill polygon interiors with milling paths.',
           dict(_CLEARING, rest_offset=_number(),
                method=_enum('standard', 'seed', 'lines', 'laser_lines', 'combo', 'crosshatch')),
           lengths=('tooldia', 'offset', 'area', 'single', 'rest_offset', 'simplification'),
           required=('tooldia',))
_operation('cutout', 'Cutout', ('gerber', 'geometry'), 'Board cutout geometry with optional holding tabs.', dict(
    type=_enum('rect', 'any'), dia=POSITIVE, margin=_number(), gapsize=NONNEGATIVE,
    gaps=_enum('None', 'TB', 'LR', '2TB', '2LR', '4', '8')),
    lengths=('dia', 'margin', 'gapsize'), required=('dia',))
for _op, _handler in (('mill_drills', 'MillDrills'), ('mill_slots', 'MillSlots')):
    _operation(_op, _handler, ('excellon',), 'Mill Excellon holes or slots into Geometry; no G-code.', dict(
        tooldia=POSITIVE, milled_dias=DIAMETERS, diatol=_number(0, 100)),
        lengths=('tooldia', 'milled_dias'), required=('tooldia',))
_operation('panelize', 'Panelize', ('gerber', 'geometry', 'excellon'),
           'Combine a rectangular array into one object per target, at most 100 cells.', dict(
               rows=_number(1, 100, integer=True), columns=_number(1, 100, integer=True),
               spacing_columns=NONNEGATIVE, spacing_rows=NONNEGATIVE, box=REFERENCE),
           lengths=('spacing_columns', 'spacing_rows'), required=('rows', 'columns'))
_operation('follow', 'Follow', ('gerber',), 'Follow Gerber centerlines.', dict(
    union=BOOL, simplify=BOOL, tolerance=NONNEGATIVE, merge=BOOL,
    box=_array(_number(), 4, 4), apertures=_array(TEXT),
    dia_mode=_enum('default', 'aperture'), tooldia=POSITIVE),
    lengths=('tolerance', 'box', 'tooldia'))
_operation('extract', 'Extract', ('gerber', 'geometry'),
           'Extract drill/slot Excellon, soldermask Gerber or cutout Gerber. Geometry supports drills only.', dict(
               type=_enum('drills', 'soldermask', 'cutout'), method=_enum('fixed', 'ring', 'prop'),
               dia=POSITIVE, ring=NONNEGATIVE, factor=_number(0.001, 100),
               apertures=_array(TEXT), kinds=_array(_enum('circular', 'oblong', 'square', 'rectangular', 'other')),
               slots=BOOL, regions=BOOL, clearance=_number(), margin=_number(), thickness=POSITIVE,
               shape=_enum('rect', 'convex')),
           lengths=('dia', 'ring', 'clearance', 'margin', 'thickness'), required=('type',))
_operation('etch_compensate', 'EtchCompensate', ('gerber',), 'Create etch-compensated copper.', dict(
    thickness=POSITIVE, mode=_enum('factor', 'etchant', 'manual'), factor=POSITIVE,
    etchant=_enum('cucl2', 'fecl3', 'alkaline'), offset=_number()))


def _validate(value, schema, label):
    kind = schema['type']
    valid = {
        'object': type(value) is dict, 'array': type(value) is list,
        'boolean': type(value) is bool, 'string': type(value) is str,
        'number': type(value) in (int, float), 'integer': type(value) is int,
    }[kind]
    if not valid:
        raise ValueError('Invalid ' + label + ': expected ' + kind)
    if kind == 'object':
        fields = schema['properties']
        if set(value) - fields.keys() or set(schema.get('required', ())) - value.keys():
            raise ValueError('Unknown or missing fields in ' + label)
        for key, item in value.items():
            _validate(item, fields[key], label + '.' + key)
    elif kind == 'array':
        if not schema.get('minItems', 0) <= len(value) <= schema.get('maxItems', MAX_OUTPUTS):
            raise ValueError('Invalid list size: ' + label)
        for item in value:
            _validate(item, schema['items'], label)
    elif kind in ('number', 'integer'):
        if not isfinite(value) or value < schema.get('minimum', -float('inf')) or (
                value > schema.get('maximum', float('inf'))) or (
                'exclusiveMinimum' in schema and value <= schema['exclusiveMinimum']):
            raise ValueError('Number out of range: ' + label)
    elif kind == 'string':
        if not value.strip() or len(value) > schema.get('maxLength', 200):
            raise ValueError('Invalid text: ' + label)
    if 'enum' in schema and value not in schema['enum']:
        raise ValueError('Unsupported value: ' + label)


def _output_name(name):
    if name != name.strip() or any(ord(char) < 32 or char in '/\\,;' for char in name):
        raise ValueError('Output names must be plain project object names.')


def _settings(app, operation, settings, lengths, factor):
    result = {}
    for key, value in settings.items():
        if key in lengths:
            value = [item * factor for item in value] if isinstance(value, list) else value * factor
            values = value if isinstance(value, list) else [value]
            if not all(isfinite(item) for item in values):
                raise ValueError('Converted length out of range.')
        if isinstance(value, list):
            value = ','.join(str(item) for item in value)
        result[key] = value
    reference_keys = ['boundary', 'except_obj', 'ref_obj', 'exclude', 'ref']
    if operation in ('flatcam_copper_clear', 'flatcam_paint', 'flatcam_panelize'):
        reference_keys.append('box')
    for key in reference_keys:
        if key in settings:
            obj = app.collection.get_by_name(settings[key])
            if obj is None or obj.kind not in ('gerber', 'geometry') or (
                    _unit_factor(obj.units, app.app_units) != 1):
                raise ValueError('Expected an existing Gerber/Geometry reference in project units: ' + key)
    if operation in ('flatcam_copper_clear', 'flatcam_paint'):
        modes = sum(key in settings for key in ('ref', 'box', 'area', 'single'))
        if not modes and 'all' not in settings:
            result['all'] = True
        elif modes + int(settings.get('all', False)) != 1:
            raise ValueError('Choose exactly one clearing area selection.')
    if 'area' in settings:
        values = settings['area']
        if len(values) % 2:
            raise ValueError('Area needs coordinate pairs.')
    if operation == 'flatcam_panelize':
        if settings['rows'] * settings['columns'] > 100:
            raise ValueError('Panel is limited to 100 cells.')
        result['use_thread'] = False
    if operation == 'flatcam_isolate':
        dias = settings['dia']
        if any(value == 0 for value in dias) or len({value < 0 for value in dias}) > 1:
            raise ValueError('Isolation diameters must be nonzero with the same sign.')
        result.setdefault('combine', True)
        result.setdefault('passes', 1)
        result.setdefault('pad_passes', 0)
        if result['passes'] + result['pad_passes'] > 100:
            raise ValueError('Isolation is limited to 100 passes.')
    return result


def _fail(message):
    # Native handlers normally report through the shell. Keep this boundary entirely Python.
    raise ValueError(str(message))


def dispatch(client, name, args):
    created = []
    completed = []
    try:
        if name not in TOOLS:
            raise ValueError('Unknown CAM operation.')
        _validate(args, TOOLS[name]['inputSchema'], 'arguments')
        handler_name, kinds, lengths = OPERATIONS[name]
        app = client.app
        if QtCore.QThread.currentThread() != app.app_obj.thread():
            raise ValueError('CAM dispatch must run on the application thread.')
        units = args['units'].upper()
        factor = _unit_factor(units, app.app_units)
        objects = client.targets(args)
        if not objects or len(objects) > MAX_TARGETS or any(obj is None or obj.kind not in kinds for obj in objects):
            raise ValueError('Expected 1 to 20 targets of kind: ' + ', '.join(kinds))
        if any(_unit_factor(obj.units, app.app_units) != 1 for obj in objects):
            raise ValueError('Convert targets to project units before CAM generation.')
        if name == 'flatcam_isolate' and any(',' in obj.obj_options['name'] for obj in objects):
            raise ValueError('Isolation source names cannot contain commas.')
        outnames = args['outnames']
        existing = {obj.obj_options['name'] for obj in app.collection.get_list()}
        if len(outnames) != len(objects) or len(set(outnames)) != len(outnames):
            raise ValueError('Supply one distinct output name per target.')
        for output in outnames:
            _output_name(output)
            if output in existing:
                raise ValueError('Output name already exists: ' + output)
            if name == 'flatcam_isolate' and any(
                    item != output and item.startswith(output + '_')
                    for item in existing | set(outnames)):
                raise ValueError('Isolation needs distinct, unused output name prefixes.')
        settings = args['settings']
        if name == 'flatcam_isolate' and getattr(client, 'settings_overrides', None):
            client.require('settings')
            defaults = {key.removeprefix('tools_iso_'): value for key, value in client.settings_overrides.items()}
            settings = {**defaults, **settings}
        if name == 'flatcam_extract' and any(obj.kind == 'geometry' for obj in objects) and settings['type'] != 'drills':
            raise ValueError('Geometry targets support drill extraction only.')
        options = _settings(app, name, settings, lengths, factor)
        outputs_per_target = 1
        if name == 'flatcam_isolate':
            outputs_per_target = len(settings['dia'])
            if not options['combine'] and not options.get('rest'):
                outputs_per_target *= options['passes']
        if outputs_per_target * len(objects) > MAX_OUTPUTS:
            raise ValueError('Operation is limited to 100 output objects.')
        handler_type = getattr(import_module('tclCommands.TclCommand' + handler_name), 'TclCommand' + handler_name)
        with history_of(app).group(name):
            for obj, output in zip(objects, outnames):
                handler = handler_type(app)
                handler.raise_tcl_error = _fail
                source_key = 'object' if name == 'flatcam_extract' else 'name'
                native_args = dict(options, outname=output, **{source_key: obj.obj_options['name']})
                before = {id(item) for item in app.collection.get_list()}
                with JobCause(app):
                    try:
                        result = handler.execute(native_args, [])
                    finally:
                        new_objects = [item for item in app.collection.get_list() if id(item) not in before]
                        created.extend(item.obj_options['name'] for item in new_objects)
                    if result == 'fail' or not new_objects:
                        raise ValueError(JobCause.explain('CAM operation did not complete object creation.'))
                if len(created) > MAX_OUTPUTS:
                    raise ValueError('CAM output limit exceeded.')
                completed.append(obj.obj_options['name'])
        return dict(status='ok', created=created, completed=completed)
    except Exception as exc:
        return dict(status='error', code='cam_failed', message=str(exc)[:1000],
                    created=created[:MAX_OUTPUTS], completed=completed)
