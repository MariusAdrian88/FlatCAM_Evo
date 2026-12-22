"""Offline machining checks, calculations and project views."""

from dataclasses import asdict
import json
import math
from threading import RLock

from shapely import Point, Polygon

from appCommon.ExclusionZones import ZONE_PLUGINS
from appCommon.JobCause import JobCause
from appMCP import Approvals
from appMCP.Inspection import POINT, _geometry
from appMCP.ProjectObjects import NAMES
from appPlugins.Common.levelling_interp import (
    bicubic_offset, bicubic_supported, bilinear_offset, build_bilinear_grid
)
from appPlugins.ToolCalculators import CalculatorGen as calc


TOOLS = {}
PERMISSIONS = {}
NUMBER = dict(type='number')
POSITIVE = dict(type='number', exclusiveMinimum=0)
NONNEGATIVE = dict(type='number', minimum=0)
UNITS = dict(type='string', enum=['mm', 'in'])
BOOL = dict(type='boolean')
TARGET = dict(names=NAMES, selected=BOOL)
POLYGON = dict(type='array', items=POINT, minItems=3, maxItems=256)
PLUGIN = dict(type='string', enum=list(ZONE_PLUGINS))
MEASUREMENTS = dict(type='array', minItems=4, maxItems=4096, items=dict(POINT, minItems=3, maxItems=3))
METHOD = dict(type='string', enum=['bilinear', 'bicubic'])


def _tool(name, description, optional=None, permission='inspect', **fields):
    schema = dict(type='object', properties={**fields, **(optional or {})}, required=list(fields),
                  additionalProperties=False)
    key = 'flatcam_' + name
    TOOLS[key] = dict(name=key, description=description, inputSchema=schema)
    PERMISSIONS[key] = permission


_tool('calculate_v_diameter', 'V-bit cut width at cut depth. Included angle in degrees.',
      units=UNITS, tip_diameter=NONNEGATIVE, tip_angle=NUMBER, cut_depth=NUMBER)
_tool('calculate_v_depth', 'V-bit Cut Z for a cut width. Included angle in degrees.',
      units=UNITS, tip_diameter=NONNEGATIVE, tip_angle=NUMBER, tool_diameter=NONNEGATIVE)
_tool('calculate_feeds_speeds', 'Solve feed, chip load, RPM from feed or surface speed, or surface speed. '
      'Feed in length/min, surface in m/min (mm) or ft/min (in). Supply known inputs.',
      target=dict(type='string', enum=['feed', 'chip', 'rpm_feed', 'rpm_surface', 'surface']),
      units=UNITS, diameter=POSITIVE, optional=dict(flutes=dict(type='integer', minimum=1),
                                                  rpm=POSITIVE, chip_load=POSITIVE, feed=POSITIVE, surface=POSITIVE))
_tool('calculate_plating', 'Plating current (A) and minutes from area per side, density (A/ft²) and growth (µm).',
      area_cm2=POSITIVE, sides=dict(type='integer', enum=[1, 2]), density=POSITIVE, growth=POSITIVE)
_tool('calculate_tinning', 'Tinning recipe quantities for a volume in mL.',
      solution_type=dict(type='string', enum=list(calc.TIN_RECIPES)), volume_ml=POSITIVE)
_tool('levelling_offsets', 'Offline height offsets at XY positions from a rectangular grid of measured XYZ rows. '
      'Does not probe or modify a CNCJob.',
      measurements=MEASUREMENTS,
      positions=dict(type='array', minItems=1, maxItems=1000, items=POINT),
      method=METHOD, units=UNITS)
_tool('level_cncjob', 'Create a separate corrected CNCJob from one imported or segmented job and measured XYZ '
      'grid in job units. Supply names or selected:true. No probing or transmission.',
      permission='create', optional=TARGET, measurements=MEASUREMENTS, method=METHOD, units=UNITS,
      outname=dict(type='string', minLength=1))
_tool('milled_check', 'Check one Gerber against Geometry CNCJobs. Supply names or selected:true. '
      'Dimensions in app units. Set uncorrected only for known program provenance.',
      optional=dict(names=NAMES, selected=BOOL, uncorrected=BOOL, margin=NONNEGATIVE, min_width=POSITIVE,
                    sliver_area=NONNEGATIVE, cut_tolerance=NONNEGATIVE, shorts=BOOL, opens=BOOL, cuts=BOOL,
                    necks=BOOL, slivers=BOOL, offset=dict(type='integer', minimum=0),
                    limit=dict(type='integer', minimum=1, maximum=100)))
_tool('list_exclusion_zones', 'List project job exclusion areas, not permanent machine-profile zones.')
_tool('add_exclusion_zone', 'Add a job travel exclusion. Supply one Geometry or Excellon '
      'via names or selected:true, polygon and overz in project units.', permission='modify', optional=TARGET,
      units=UNITS, polygon=POLYGON,
      strategy=dict(type='string', enum=['around', 'over']), overz=POSITIVE)
_tool('delete_exclusion_zone', 'Remove one job travel exclusion by current index after local approval.',
      permission='modify', idx=dict(type='integer', minimum=1))
_tool('object_exclusion_zones', 'List stored plugin zones on one source via names or selected:true.',
      optional=TARGET, plugin=PLUGIN)
_tool('add_object_exclusion_zone', 'Add a plugin exclusion to one source in object units.',
      optional=TARGET, permission='modify', plugin=PLUGIN, polygon=POLYGON, units=UNITS)
_tool('clear_object_exclusion_zones', 'Clear one plugin’s zones on one source with local approval.',
      optional=TARGET, permission='modify', plugin=PLUGIN)
_tool('open_3d_area', 'Open the experimental 3D Area. Requires Follow the AI view.')
_tool('view_pcb_3d', 'Open PCB Viewer for one Gerber or Excellon via names or selected:true. Requires Follow.',
      optional=TARGET)
_tool('view_geometry_3d', 'Open Geometry Viewer for one selected Geometry. Requires Follow.', optional=TARGET)


def _idle(client, permission, name):
    client.require('inspect')
    client.require(permission)
    client.require_idle('flatcam_' + name)
    if client.app.automation is not client.runner or client.session:
        raise PermissionError('An editor session is active. Finish or cancel it first.')


def _one(client, args, *kinds):
    objects = client.targets(args)
    if len(objects) != 1 or objects[0].kind not in kinds:
        raise ValueError('Expected one ' + ' or '.join(kinds) + '.')
    return objects[0]


def _polygon(args):
    polygon = Polygon(args['polygon'])
    if not polygon.is_valid or not math.isfinite(polygon.area) or polygon.area <= 0:
        raise ValueError('Expected a valid nonempty polygon.')
    return polygon


def _object_zones(client, name, args):
    plugin = args['plugin']
    kinds = ('gerber',) if plugin == 'isolation' else ('gerber', 'geometry')
    source = _one(client, args, *kinds)
    units = source.units.lower()
    before = source.zones_of(plugin)
    if name == 'object_exclusion_zones':
        return dict(units=units, items=[list(map(list, shape.exterior.coords)) for shape in before])
    _idle(client, 'modify', name)
    target = source.obj_options['name']
    if 'polygon' in args:
        polygon = _polygon(args)
        if units != args['units'] or polygon in before:
            raise ValueError('Expected a new polygon in object units.')
        action = f'Add {polygon.wkt}'
    else:
        if not before:
            raise ValueError('No exclusions to clear.')
        action = f'Clear all {len(before)} zones'
    prompt = f'{action} ({units}) for {plugin} on {target}?'
    if (Approvals.asks(client, name, args)
            and not client.app.automation_tool._confirm_dialog(prompt.replace('<', r'\x3c'))):
        raise PermissionError('Exclusion change declined.')
    _idle(client, 'modify', name)
    if (client.targets(args) != [source] or source.obj_options['name'] != target
            or source.units.lower() != units or source.zones_of(plugin) != before):
        raise ValueError('Project changed during confirmation.')
    if 'polygon' in args:
        source.add_exclusion_zones(plugin, [polygon])
    else:
        source.clear_exclusion_zones(plugin)
    return dict(count=len(source.zones_of(plugin)), units=units)


def _edit_zone(client, args):
    _idle(client, 'modify', 'add_exclusion_zone')
    app = client.app
    areas = app.exc_areas
    before = areas.snapshot()
    units = app.app_units.lower()
    source = None
    if 'polygon' in args:
        source = _one(client, args, 'geometry', 'excellon')
        if units != args['units'] or units != source.units.lower():
            raise ValueError('Expected project and object units to match.')
        polygon = _polygon(args)
        geometry = _geometry(source, 1)
        if any(polygon.intersects(part) for part in geometry):
            raise ValueError('Exclusion zone intersects object geometry.')
        idx = areas.next_idx()
        owner = 'drilling' if source.kind == 'excellon' else None
        zone = dict(idx=idx, shape=polygon, obj_type=source.kind, owner=owner,
                    strategy=args['strategy'], overz=args['overz'])
        after = before + [zone]
        target = source.obj_options['name']
        action = 'Add for ' + target
    else:
        idx = args['idx']
        matches = [area for area in before if area['idx'] == idx]
        if len(matches) != 1:
            raise ValueError('Expected an existing exclusion zone index.')
        zone = matches[0]
        after = [area for area in before if area['idx'] != idx]
        action = 'Delete'
    prompt = (f"{action}: job exclusion #{idx} ({units}), {zone['strategy']}, over Z {zone['overz']}\n"
              f"{zone['shape'].wkt}\nThis changes travel planning for future jobs. Allow?")
    name = 'add_exclusion_zone' if 'polygon' in args else 'delete_exclusion_zone'
    if Approvals.asks(client, name, args) and not app.automation_tool._confirm_dialog(prompt.replace('<', r'\x3c')):
        raise PermissionError('Exclusion change declined.')
    _idle(client, 'modify', 'add_exclusion_zone')
    if (app.exc_areas is not areas or app.app_units.lower() != units or areas.snapshot() != before
            or source is not None and (client.targets(args) != [source] or source.obj_options['name'] != target
                                       or source.units.lower() != units
                                       or _geometry(source, 1) != geometry)):
        raise ValueError('Project changed during confirmation.')
    try:
        areas.restore(after)
        areas.renumber()
        areas.e_shape_modified.emit()
    except Exception:
        areas.restore(before)
        raise
    return dict(idx=len(after) if source is not None else idx, count=len(after))


def _level(client, args):
    from appMCP.Cam import _output_name
    from appObjects.ProjectContext import is_valid_name
    from appPlugins.Common.levelling_core import LevellingCoreMixin
    from appPlugins.ToolLevelling.Levelling import ToolLevelling
    from camlib import deepcopy_keep_geometry

    _idle(client, 'create', 'level_cncjob')
    app = client.app
    job = _one(client, args, 'cncjob')
    outname = args['outname']
    _output_name(outname)
    if not is_valid_name(outname) or any(o.obj_options['name'].casefold() == outname.casefold()
                                         for o in app.collection.get_list()):
        raise ValueError('Expected an unused project object name.')
    if job.edited_source_file or not job.source_file or job.regenerate_source(store=False) != job.source_file:
        raise ValueError('Expected CNCJob source matching the stored tool program.')
    if job.snippets_enabled and (job.prepend_snippet or job.append_snippet):
        raise ValueError('Cannot safely level independent program snippets.')
    # Keep temporary interpolation and lock state isolated from the interactive probe tools.
    core = LevellingCoreMixin()
    core.app = app
    core._al_lock = RLock()
    core.al_voronoi_geo_storage = {i: dict(point=Point(x, y), height=z)
                                   for i, (x, y, z) in enumerate(args['measurements'])}
    core.al_heights_valid = True
    snapshot = core._al_capture_apply_input(job, units=args['units'].upper())
    if snapshot is None:
        raise ValueError('CNCJob or measurements failed native levelling validation.')
    grid = build_bilinear_grid(snapshot[0], snapshot[2])
    if grid is None or args['method'] == 'bicubic' and not bicubic_supported(grid):
        raise ValueError('Unsupported grid for requested interpolation.')
    diagnostics = []
    method = 'b' if args['method'] == 'bilinear' else 'c'
    corrected = core.autolevell_gcode(job, method, snapshot=snapshot, diagnostics=diagnostics, strict=True)
    if not corrected or diagnostics or not any(corrected.values()):
        raise ValueError('Cannot compensate the complete program with this measurement grid.')

    def initialize(obj, app_obj):
        obj.obj_options.update({k: deepcopy_keep_geometry(v) for k, v in job.obj_options.items()
                                if k not in ('name', 'source_path', 'plot')})
        for field in ('units', 'used_tools', 'gc_start', 'is_segmented_gcode', 'pp_geometry_name',
                      'pp_excellon_name', 'pp_solderpaste_name', 'text_pp_name', 'coords_decimals',
                      'fr_decimals', 'units_decimals', 'exc_tools', 'tools'):
            setattr(obj, field, deepcopy_keep_geometry(getattr(job, field)))
        obj.snippets_enabled = False
        if job.gcode_imported:
            ToolLevelling._al_imported_result(obj, job, corrected)
        else:
            parsed = []
            for uid, text in corrected.items():
                tool = obj.tools[uid]
                obj.gcode = tool['gcode'] = text
                tool['gcode_parsed'] = obj.gcode_parse(tool_data=tool.get('data', {}))
                parsed.extend(tool['gcode_parsed'])
            obj.gcode = ''.join(corrected.values())
            obj.gcode_parsed = parsed
            obj.create_geometry()
        if not obj.gcode_parsed or not obj.regenerate_source() or not obj.source_file:
            return 'fail'

    with JobCause(app):
        obj = app.app_obj.new_object('cncjob', outname, initialize, plot=False, autoselected=False)
        if obj is None or isinstance(obj, str) or app.collection.get_by_name(outname) is not obj:
            raise ValueError(JobCause.explain('Could not create corrected CNCJob.'))
    return dict(created=[outname], kind='cncjob', units=args['units'])


def _offsets(args):
    grid = build_bilinear_grid(args['measurements'])
    if grid is None:
        raise ValueError('Expected a complete rectangular measurement grid.')
    interpolate = bilinear_offset
    if args['method'] == 'bicubic':
        if not bicubic_supported(grid):
            raise ValueError('Grid does not support bicubic interpolation.')
        interpolate = bicubic_offset
    xs, ys, _ = grid
    offsets = []
    for x, y in args['positions']:
        if not (xs[0] <= x <= xs[-1] and ys[0] <= y <= ys[-1]):
            raise ValueError('Position outside the measured grid.')
        offsets.append(interpolate(grid, x, y))
    return dict(units=args['units'], offsets=offsets)


def _milled_check(client, args):
    from appPlugins.ToolMilledCheck.MilledCheckJob import run_headless

    objects = client.targets(args)
    sources = [obj for obj in objects if obj.kind == 'gerber']
    jobs = [obj for obj in objects if obj.kind == 'cncjob']
    if len(sources) != 1 or not jobs or len(jobs) + 1 != len(objects):
        raise ValueError('Expected one Gerber and at least one Geometry CNCJob.')
    params = {k: v for k, v in args.items() if k not in ('names', 'selected', 'uncorrected', 'offset', 'limit')}
    result = run_headless(client.app, sources[0], jobs, params, uncorrected=args.get('uncorrected'))
    if result.error:
        raise ValueError(result.error)
    offset = args.get('offset', 0)
    end = offset + args.get('limit', 100)
    items = [dict(kind=v.kind, x=v.x, y=v.y, value=v.value, unit=v.unit,
                  identities=[list(identity) for identity in v.identities])
             for v in result.violations[offset:end]]
    report = dict(units=result.units.lower(), verification=result.status_text, warnings=list(result.warnings),
                  reasons=list(result.reasons), stats=asdict(result.stats), total=len(result.violations),
                  offset=offset, items=items)
    if end < len(result.violations) and ('offset' in args or 'limit' in args):
        report['next_offset'] = end
    return report


def _run(client, name, args):
    if name == 'calculate_v_diameter':
        width = calc.v_shape_diameter(args['tip_diameter'], args['tip_angle'], args['cut_depth'])
        return dict(units=args['units'], tool_diameter=width)
    if name == 'calculate_v_depth':
        depth = calc.v_shape_depth(args['tip_diameter'], args['tip_angle'], args['tool_diameter'])
        return dict(units=args['units'], cut_depth=depth)
    if name == 'calculate_feeds_speeds':
        values = calc.solve_feeds_speeds(args['target'], args['diameter'], args.get('flutes'), args.get('rpm'),
                                         args.get('chip_load'), args.get('feed'), args.get('surface'),
                                         args['units'].upper())
        return dict(units=args['units'], **values)
    if name == 'calculate_plating':
        return dict(current_a=calc.plating_current(args['area_cm2'], args['sides'], args['density']),
                    minutes=calc.plating_time(args['growth'], args['density']))
    if name == 'calculate_tinning':
        return dict(quantities=calc.tinning_quantities(args['solution_type'], args['volume_ml']))
    if name == 'levelling_offsets':
        return _offsets(args)
    if name == 'level_cncjob':
        return _level(client, args)
    if name in ('add_exclusion_zone', 'delete_exclusion_zone'):
        return _edit_zone(client, args)
    if name in ('object_exclusion_zones', 'add_object_exclusion_zone', 'clear_object_exclusion_zones'):
        return _object_zones(client, name, args)
    if name == 'milled_check':
        return _milled_check(client, args)
    if name == 'list_exclusion_zones':
        items = [dict(idx=area['idx'], owner=area.get('owner'), strategy=area['strategy'],
                      overz=area.get('overz'), polygon=[list(p) for p in area['shape'].exterior.coords])
                 for area in client.app.exc_areas.snapshot()]
        return dict(units=client.app.app_units.lower(), items=items)
    if name in ('open_3d_area', 'view_pcb_3d', 'view_geometry_3d'):
        if not client.runner.follow:
            raise PermissionError('Enable Follow the AI view to open the 3D Area.')
        if name != 'open_3d_area':
            app = client.app
            _idle(client, 'inspect', name)
            if app.plugin_tab_locked:
                raise ValueError('Plugin tab is locked.')
            if name == 'view_geometry_3d':
                from appPlugins.ToolGeometryViewer.GeometryViewerGen import has_geometry

                source = _one(client, args, 'geometry')
                if source not in app.collection.get_selected() or not has_geometry(source):
                    raise ValueError('Select a nonempty Geometry object first.')
                viewer = app.geometry_viewer_tool
                viewer.run(source=source)
            else:
                source = _one(client, args, 'gerber', 'excellon')
                viewer = app.pcb_viewer_tool
                viewer.run(toggle=False, source=source)
            if app.ui.plugin_scroll_area.widget() is not viewer or app.plotcanvas3d is None:
                raise ValueError('3D preview unavailable.')
            return dict(opened=True, source=source.obj_options['name'])
        client.app.on_3d_area()
        if client.app.plotcanvas3d is None:
            raise ValueError('3D Area unavailable.')
        return dict(opened=True)
    raise ValueError('Unknown machining operation.')


def dispatch(client, name, args):
    from appMCP.Gerber import ArgumentError, explain_parameter

    if name not in TOOLS:
        raise ValueError('Unknown machining operation.')
    problem = explain_parameter(args, TOOLS[name]['inputSchema'])
    if problem:
        raise ArgumentError(problem)
    try:
        report = dict(status='ok', **_run(client, name.removeprefix('flatcam_'), args))
        json.dumps(report, allow_nan=False)
        return report
    except (ArithmeticError, TypeError, KeyError) as exc:
        raise ValueError('Invalid machining inputs or result.') from exc
