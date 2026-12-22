"""Validated whole-object construction and non-destructive geometry processing."""

from copy import deepcopy
from functools import reduce
from math import isfinite
import re

from shapely import get_coordinates, make_valid
from shapely.affinity import scale
from shapely.geometry import Point, shape
from shapely.ops import unary_union

from appAutomation.Automation import _unit_factor
from appCommon.JobCause import JobCause
from appHandlers.appHistory import history_of
from appObjects.ExcellonObject import ExcellonObject
from appObjects.GeometryObject import GeometryObject
from appObjects.GerberObject import GerberObject
from camlib import flatten_shapely_geometry


TOOLS = {}
PERMISSIONS = {}
SPATIAL = ('geometry', 'gerber', 'excellon')
OPERATIONS = ('union', 'difference', 'intersection', 'xor', 'clip', 'buffer', 'simplify',
              'repair', 'hull', 'bounding_box', 'boundaries')
TEXT = dict(type='string', minLength=1)
UNITS = dict(type='string', enum=['mm', 'in', 'MM', 'IN', 'inch', 'INCH'])
NAMES = dict(type='array', items=TEXT, minItems=1, uniqueItems=True)
POINT = dict(type='array', items=dict(type='number'), minItems=2, maxItems=2)


def _tool(tool_name, permission, description, required=(), targeted=True, **fields):
    if targeted:
        fields = dict(names=NAMES, selected=dict(type='boolean'), **fields)
        description = 'Supply names or selected:true. ' + description
    TOOLS[tool_name] = dict(name=tool_name, description=description, inputSchema=dict(
        type='object', properties=fields, required=list(required), additionalProperties=False))
    PERMISSIONS[tool_name] = permission


_tool('flatcam_create_spatial_object', 'create',
      'Create Geometry/Gerber from GeoJSON Polygon or LineString shapes (Gerber requires polygons), '
      'or Excellon from tools with diameter, drills and slots. Empty objects are allowed. '
      'Coordinates and diameters use explicit units and are converted to project units. No arbitrary options.',
      required=('name', 'kind', 'units'), targeted=False, name=TEXT,
      kind=dict(type='string', enum=list(SPATIAL)), units=UNITS,
      shapes=dict(type='array', maxItems=10000, items=dict(type='object')),
      tools=dict(type='array', maxItems=1000, items=dict(
          type='object', properties=dict(
              diameter=dict(type='number', exclusiveMinimum=0),
              drills=dict(type='array', items=POINT, maxItems=10000),
              slots=dict(type='array', maxItems=10000, items=dict(
                  type='array', items=POINT, minItems=2, maxItems=2))),
          required=['diameter'], additionalProperties=False)))
_tool('flatcam_set_object_properties', 'modify',
      'Set only color (#RRGGBB), opacity (0..1), or visible on spatial objects; undoable.',
      required=('properties',), properties=dict(
          type='object', properties=dict(color=dict(type='string', pattern='^#[0-9A-Fa-f]{6}$'),
                                         opacity=dict(type='number', minimum=0, maximum=1),
                                         visible=dict(type='boolean')),
          minProperties=1, additionalProperties=False))
_tool('flatcam_delete_objects', 'delete_object',
      'Delete exact targets. One project undo restores them.')
_tool('flatcam_merge_objects', 'create',
      'Native merge of objects of the same kind and units into a new object; originals remain.',
      required=('outname',), outname=TEXT)
_tool('flatcam_split_objects', 'create',
      'Split Geometry into one output per tool (preserving machining parameters), or Gerber/Excellon '
      'into Geometry components. Up to 100 outputs; originals remain.',
      required=('outname',), outname=TEXT)
_tool('flatcam_convert_objects', 'create',
      'Convert spatial objects to Geometry, or polygonal Geometry/Excellon to Gerber regions. '
      'No inferred drill conversion; original objects remain. Multiple targets get numbered output names.',
      required=('outname', 'kind'), outname=TEXT, kind=dict(type='string', enum=['geometry', 'gerber']))
_tool('flatcam_geometry_operation', 'create',
      'Create a new Geometry from ordered target shapes. Difference subtracts all subsequent targets from '
      'the first; clip intersects the first with the union of subsequent targets. Intersection intersects '
      'all targets. Other operations process their union. Buffer distance and simplify tolerance use units. '
      'Repair explicitly repairs invalid input. Empty results are rejected, originals remain.',
      required=('operation', 'outname', 'units'), outname=TEXT, units=UNITS,
      operation=dict(type='string', enum=list(OPERATIONS)), distance=dict(type='number'),
      tolerance=dict(type='number', minimum=0))


def _number(value):
    if type(value) not in (int, float) or not isfinite(value):
        raise ValueError('Expected finite numbers.')
    return float(value)


def _units(value):
    if not isinstance(value, str) or value.upper() not in ('MM', 'IN', 'INCH'):
        raise ValueError('Expected mm or in units.')
    return 'MM' if value.upper() == 'MM' else 'IN'


def _point(value, factor):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError('Expected a two-coordinate point.')
    return Point(*[_number(_number(v) * factor) for v in value])


def _leaves(geometry, valid=True):
    leaves = flatten_shapely_geometry(geometry)
    if any(g.geom_type not in ('Polygon', 'LineString', 'LinearRing') or g.has_z or
           not all(isfinite(float(v)) for xy in get_coordinates(g) for v in xy) or
           (valid and not g.is_valid) for g in leaves):
        raise ValueError('Expected finite, valid two-dimensional polygon or line geometry.')
    return leaves


def _fresh_names(app, base, count=1):
    if not isinstance(base, str) or not base.strip() or count < 1 or count > 100:
        raise ValueError('Expected a nonempty output name and 1 to 100 outputs.')
    names = [base] if count == 1 else [base + '_' + str(i + 1) for i in range(count)]
    existing = {o.obj_options['name'] for o in app.collection.get_list()}
    if any(n in existing for n in names):
        raise ValueError('Output name already exists.')
    return names


def _new(app, kind, name, initialize):
    def checked(obj, app_obj):
        result = initialize(obj, app_obj)
        if result == 'fail':
            return 'fail'
        if obj.solid_geometry and obj.regenerate_source() is False:
            return 'fail'

    with JobCause(app):
        obj = app.app_obj.new_object(kind, name, checked, plot=False, autoselected=False)
        if obj is None or isinstance(obj, str):
            raise ValueError(JobCause.explain('Object creation failed: ' + name))
    if obj.obj_options.get('plot') and not app.headless:
        obj.plot()
    return obj


def _shape_initializer(kind, geometries):
    if kind == 'gerber' and any(g.geom_type != 'Polygon' for g in geometries):
        raise ValueError('Gerber output requires polygons; buffer lines first.')

    def initialize(obj, app):
        if kind == 'geometry':
            tool = obj.default_tool()
            tool['solid_geometry'] = list(geometries)
            obj.tools = {1: tool}
        else:
            obj.solid_geometry = list(geometries)
            obj.tools = {0: dict(type='REG', size=0.0, geometry=[
                dict(solid=g, follow=g.exterior) for g in geometries])}
            obj.follow_geometry = [g.exterior for g in geometries]

    return initialize


def _create(client, args):
    app = client.app
    name = _fresh_names(app, args['name'])[0]
    kind = args['kind']
    if kind not in SPATIAL:
        raise ValueError('Unsupported object kind.')
    factor = _unit_factor(_units(args['units']), _units(app.app_units))
    if kind == 'excellon':
        if 'shapes' in args:
            raise ValueError('Excellon takes tools, not shapes.')
        values = args.get('tools', [])
        if not isinstance(values, list) or len(values) > 1000:
            raise ValueError('Expected at most 1000 drill tools.')
        tools = {}
        for index, value in enumerate(values, 1):
            if not isinstance(value, dict) or set(value) - {'diameter', 'drills', 'slots'}:
                raise ValueError('Unsupported drill tool field.')
            diameter = _number(_number(value['diameter']) * factor)
            if diameter <= 0:
                raise ValueError('Drill diameter must be positive.')
            drills, slots = value.get('drills', []), value.get('slots', [])
            if not isinstance(drills, list) or not isinstance(slots, list) or len(drills) + len(slots) > 10000:
                raise ValueError('Expected at most 10000 drills and slots per tool.')
            slot_points = []
            for slot in slots:
                if not isinstance(slot, (list, tuple)) or len(slot) != 2:
                    raise ValueError('Expected two slot endpoints.')
                start, stop = [_point(p, factor) for p in slot]
                if start.equals(stop):
                    raise ValueError('Slot endpoints must differ.')
                slot_points.append((start, stop))
            tools[index] = dict(tooldia=diameter, drills=[_point(p, factor) for p in drills], slots=slot_points)

        def initialize(obj, app_obj):
            obj.tools = deepcopy(tools)
            if obj.create_geometry() == 'fail':
                return 'fail'
    else:
        if 'tools' in args:
            raise ValueError('Geometry and Gerber take shapes, not drill tools.')
        values = args.get('shapes', [])
        if not isinstance(values, list) or len(values) > 10000:
            raise ValueError('Expected at most 10000 GeoJSON shapes.')
        geometries = []
        for value in values:
            if not isinstance(value, dict) or set(value) - {'type', 'coordinates'} or value.get('type') not in (
                    'Polygon', 'MultiPolygon', 'LineString', 'MultiLineString'):
                raise ValueError('Expected GeoJSON polygons or lines.')
            geometry = shape(value)
            _leaves(geometry)
            converted = scale(geometry, xfact=factor, yfact=factor, origin=(0, 0))
            geometries.extend(_leaves(converted))
        initialize = _shape_initializer(kind, geometries)
    client.require('create')
    obj = _new(app, kind, name, initialize)
    return dict(status='ok', created=[obj.obj_options['name']], kind=kind, units=obj.units)


def _properties(client, args, objects):
    properties = args['properties']
    if not isinstance(properties, dict) or not properties or set(properties) - {'color', 'opacity', 'visible'}:
        raise ValueError('Only color, opacity and visible may be changed.')
    color = properties.get('color')
    if 'color' in properties and (not isinstance(color, str) or re.fullmatch(r'#[0-9a-fA-F]{6}', color) is None):
        raise ValueError('Expected #RRGGBB color.')
    opacity = properties.get('opacity')
    if 'opacity' in properties and not 0 <= _number(opacity) <= 1:
        raise ValueError('Opacity must be between zero and one.')
    if 'visible' in properties and type(properties['visible']) is not bool:
        raise ValueError('Visibility must be boolean.')
    history = history_of(client.app)
    with history.group('Object properties'):
        for obj in objects:
            client.require('modify')
            with history.snapshot('Object properties', [obj]):
                alpha = '%02X' % round(opacity * 255) if opacity is not None else obj.fill_color[7:9]
                if color is not None or opacity is not None:
                    obj.fill_color = (color or obj.fill_color[:7]).upper() + alpha
                    obj.outline_color = (color or obj.outline_color[:7]).upper() + alpha
                    obj.alpha_level = alpha
                if 'visible' in properties:
                    obj.obj_options['plot'] = properties['visible']
                    obj.visible = properties['visible']
            if not client.app.headless:
                obj.plot()
            client.app.collection.update_view(obj)
    return dict(status='ok', completed=[obj.obj_options['name'] for obj in objects])


def _geometry_operation(args, objects):
    operation = args['operation']
    if operation not in OPERATIONS:
        raise ValueError('Unknown geometry operation.')
    factor = _unit_factor(_units(args['units']), objects[0].units)
    if 'distance' in args and operation != 'buffer' or 'tolerance' in args and operation != 'simplify':
        raise ValueError('Distance is for buffer; tolerance is for simplify.')
    distance = _number(_number(args['distance']) * factor) if operation == 'buffer' else None
    tolerance = _number(_number(args['tolerance']) * factor) if operation == 'simplify' else None
    if tolerance is not None and tolerance < 0:
        raise ValueError('Simplify tolerance must be nonnegative.')
    geometries = []
    for obj in objects:
        leaves = _leaves(obj.solid_geometry, valid=operation != 'repair')
        if not leaves:
            raise ValueError('Targets must contain shapes.')
        geometries.append(unary_union([make_valid(g) for g in leaves]) if operation == 'repair'
                          else unary_union(leaves))
    if operation in ('difference', 'intersection', 'xor', 'clip') and len(geometries) < 2:
        raise ValueError('This operation requires at least two targets.')
    if operation in ('difference', 'clip'):
        other = unary_union(geometries[1:])
        result = geometries[0].difference(other) if operation == 'difference' else geometries[0].intersection(other)
    elif operation == 'intersection':
        result = reduce(lambda a, b: a.intersection(b), geometries)
    elif operation == 'xor':
        result = reduce(lambda a, b: a.symmetric_difference(b), geometries)
    else:
        result = unary_union(geometries)
        if operation == 'buffer':
            result = result.buffer(distance)
        elif operation == 'simplify':
            result = result.simplify(tolerance, preserve_topology=True)
        elif operation == 'hull':
            result = result.convex_hull
        elif operation == 'bounding_box':
            result = result.envelope
        elif operation == 'boundaries':
            result = result.boundary
    leaves = _leaves(result)
    if not leaves:
        raise ValueError('Operation produced no supported shapes.')
    return leaves


def _outputs(client, name, args, objects):
    app = client.app
    kinds = {obj.kind for obj in objects}
    if len({_units(obj.units) for obj in objects}) != 1 or _units(objects[0].units) != _units(app.app_units):
        raise ValueError('Normalize target units to project units before processing.')
    plans = []
    if name == 'flatcam_merge_objects':
        if len(objects) < 2 or len(kinds) != 1:
            raise ValueError('Merge requires at least two objects of the same kind.')
        kind = objects[0].kind

        def initialize(obj, app_obj):
            if kind == 'geometry':
                return GeometryObject.merge(objects, obj, fuse_tools=False, log=app.log)
            if kind == 'gerber':
                return GerberObject.merge(objects, obj, log=app.log)
            return ExcellonObject.merge(objects, obj, decimals=app.decimals, fuse_tools=True,
                                        log=app.log, inform=app.inform)

        plans.append((kind, initialize))
    elif name == 'flatcam_geometry_operation':
        plans.append(('geometry', _shape_initializer('geometry', _geometry_operation(args, objects))))
    elif name == 'flatcam_convert_objects':
        kind = args['kind']
        if kind not in ('geometry', 'gerber'):
            raise ValueError('Conversion supports Geometry or polygonal Gerber outputs.')
        for obj in objects:
            if obj.kind == kind:
                raise ValueError('Target already has the requested kind.')
            leaves = _leaves(obj.solid_geometry)
            if not leaves:
                raise ValueError('Conversion requires shapes.')
            plans.append((kind, _shape_initializer(kind, leaves)))
    elif name == 'flatcam_split_objects':
        for obj in objects:
            if obj.kind == 'geometry':
                for uid, tool in obj.tools.items():
                    if not _leaves(tool.get('solid_geometry', [])):
                        continue

                    def initialize(new_obj, app_obj, uid=uid, tool=tool):
                        new_obj.tools = {uid: deepcopy(tool)}

                    plans.append(('geometry', initialize))
            else:
                for geometry in _leaves(obj.solid_geometry):
                    plans.append(('geometry', _shape_initializer('geometry', [geometry])))
    names = _fresh_names(app, args['outname'], len(plans))
    report = dict(status='ok', created=[], units=app.app_units)
    with history_of(app).group(name):
        for output, (kind, initialize) in zip(names, plans):
            try:
                client.require('create')
                obj = _new(app, kind, output, initialize)
                report['created'].append(obj.obj_options['name'])
            except Exception as exc:
                report.update(status='error', code='permission_denied' if isinstance(exc, PermissionError)
                              else 'operation_failed', message=str(exc), failed=output)
                break
    return report


def dispatch(client, name, args):
    """Return JSON-safe results; all validation precedes project mutations."""
    from appMCP.Gerber import UserEditing

    try:
        if name not in TOOLS or not isinstance(args, dict):
            raise ValueError('Unknown tool or invalid arguments.')
        schema = TOOLS[name]['inputSchema']
        if set(args) - set(schema['properties']) or any(key not in args for key in schema['required']):
            raise ValueError('Unexpected or missing arguments.')
        client.require('inspect')
        client.require(PERMISSIONS[name])
        client.require_idle(name)
        if getattr(client.app, '_script_event_pump', False):
            raise ValueError('A script runs. Try again when it ends.')
        if name == 'flatcam_create_spatial_object':
            return _create(client, args)
        objects = client.targets(args)
        if not objects or any(obj is None or getattr(obj, 'deleted', False) for obj in objects):
            raise ValueError('Expected live project targets.')
        if name == 'flatcam_delete_objects':
            report = dict(status='ok', completed=[])
            names = [obj.obj_options['name'] for obj in objects]
            tool = client.app.automation_tool
            with history_of(client.app).group('Delete objects'):
                for target, obj in zip(names, objects):
                    client.require('delete_object')
                    if client.app.collection.get_by_name(target) is not obj:
                        report.update(status='error', code='target_changed',
                                      message='Target changed before deletion.', failed=target)
                        break
                    # no question: one undo restores all of them
                    if not tool.delete_object(target, confirm=lambda _text: True):
                        report.update(status='error', code='delete_refused',
                                      message='Deletion refused.', failed=target)
                        break
                    report['completed'].append(target)
            return report
        if any(obj.kind not in SPATIAL for obj in objects):
            raise ValueError('Expected Geometry, Gerber or Excellon objects.')
        if name == 'flatcam_set_object_properties':
            return _properties(client, args, objects)
        return _outputs(client, name, args, objects)
    except PermissionError as exc:
        return dict(status='error', code='permission_denied', message=str(exc))
    except UserEditing as exc:
        return dict(status='error', code=exc.code, message=str(exc))
    except Exception as exc:
        return dict(status='error', code='invalid_request', message=str(exc))
