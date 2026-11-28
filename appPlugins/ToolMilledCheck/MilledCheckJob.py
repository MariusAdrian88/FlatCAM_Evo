"""Submit-thread preparation and publication for Milled Check."""

import math
import pickle
from collections.abc import Mapping
from hashlib import sha256

from shapely import union_all
from shapely.affinity import scale
from shapely.errors import GEOSException

from appCommon.machine_profile.facts import active_profile_of
from appObjects.CNCJobObject import _ask_uncorrected_source, _profile_gate
from appParsers.feature_access import fused_solid
from appPlugins.ToolMilledCheck.MilledCheckGen import CheckParams, CheckResult, CopperRecord, Cutter, Program, Snapshot, compute


def _fingerprint(value):
    return sha256(pickle.dumps(value)).digest()


def source_fingerprints(app, gerber, cncjobs):
    """Stamp live inputs without preparing output or asking the profile question again."""
    settings = (app.options.get('geometry_circle_steps', 64), app.options.get('global_machine_profile'),
                active_profile_of(app))
    artwork = None
    if gerber is not None:
        records = tuple((r.get('seq'), r.get('to'), r.get('solid'), r.get('clear'))
                        for tool in gerber.tools.values() for r in tool.get('geometry') or ())
        artwork = (gerber.kind, gerber.obj_options['name'], gerber.units, gerber.solid_geometry,
                   gerber.to_attributes, records)
    programs = []
    answers = []
    for job in cncjobs:
        tools = tuple((key, tool.get('tool'), tool.get('tooldia'),
                       tuple((tool.get('data') or {}).get(field) for field in (
                           'tools_mill_tooldia', 'tools_mill_tool_shape', 'tools_mill_vtipdia',
                           'tools_mill_vtipangle', 'tools_mill_ppname_g')))
                      for key, tool in job.tools.items())
        programs.append(_fingerprint((job.kind, job.obj_options['name'], job.obj_options.get('type'),
                                      job.source_file, job.units, job.coords_decimals, bool(job.edited_source_file),
                                      job.gcode_imported, job.obj_options.get('machine_profile'), job.used_tools, tools)))
        answers.append(job.obj_options.get('uncorrected_source'))
    return (_fingerprint(settings), _fingerprint(artwork), *programs), tuple(answers)


def _dimension(value, label, *, allow_zero=False):
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f'Invalid {label}') from None
    if not math.isfinite(value) or value < 0 or (value == 0 and not allow_zero):
        raise ValueError(f'Invalid {label}')
    return value


def prepare_program(job, *, interactive=False, uncorrected=None):
    """Copy the text that Save would write and the cutter dimensions; no parsing or writes."""
    name = job.obj_options.get('name', 'CNCJob')
    if job.kind != 'cncjob' or str(job.obj_options.get('type', '')).lower() != 'geometry':
        raise ValueError(f'{name}: expected a Geometry CNCJob')
    if not job.source_file:
        raise ValueError(f'{name}: empty executable program')
    if uncorrected is not None and uncorrected not in (0, 1):
        raise ValueError('-uncorrected must be 0 or 1')
    if uncorrected is None:
        gate = _profile_gate(job, job.source_file)
    else:
        gate = _profile_gate(job, job.source_file, uncorrected_source=bool(uncorrected))
    if gate.ask_source and interactive and uncorrected is None:
        _ask_uncorrected_source(job)
        gate = _profile_gate(job, job.source_file)
    if gate.ask_source:
        raise ValueError(f'{name}: unknown program provenance; specify -uncorrected 0 or 1')
    if not gate.ok:
        raise ValueError(f'{name}: {gate.error}')
    text = job.source_file if gate.text is None else gate.text
    if not isinstance(text, str) or not text.strip():
        raise ValueError(f'{name}: empty executable program')

    units = job.units.upper()
    if units not in ('MM', 'IN'):
        raise ValueError(f'{name}: unknown cutter units')
    cutters = {}
    # Generated Milling jobs emit their tool UID as T. Imported jobs store a
    # sequential block key and preserve the program's T separately as 'tool'.
    for key in job.used_tools or job.tools:
        entry = job.tools.get(key)
        if entry is None:
            entry = job.tools.get(str(key))
        if entry is None:
            raise ValueError(f'{name}: no tool data for {key}')
        number = int(entry.get('tool', key) if job.gcode_imported else key)
        data = entry.get('data', {})
        diameter = _dimension(data.get('tools_mill_tooldia', entry.get('tooldia')), f'{name}: T{number} diameter')
        tip = angle = None
        if str(data.get('tools_mill_tool_shape', '')).lower() in ('5', 'v'):
            tip = _dimension(data.get('tools_mill_vtipdia'), f'{name}: T{number} V tip', allow_zero=True)
            angle = _dimension(data.get('tools_mill_vtipangle'), f'{name}: T{number} V angle')
            if angle >= 180:
                raise ValueError(f'{name}: T{number} V angle must be below 180 degrees')
        cutter = Cutter(number, diameter, tip, angle)
        if number in cutters and cutters[number] != cutter:
            raise ValueError(f'{name}: conflicting cutter data for T{number}')
        cutters[number] = cutter
    if not cutters:
        raise ValueError(f'{name}: no usable cutter')
    return Program(name, text, units, tuple(cutters.values()), (gate.note,) if gate.note else ())


def _check_params(options, params, factor):
    if isinstance(params, CheckParams):
        return params
    if params is None:
        params = {}
    if not isinstance(params, Mapping):
        raise ValueError('Expected Milled Check parameters')
    values = {}
    for field, default in (('margin', factor), ('min_width', .1 * factor),
                           ('sliver_area', .05 * factor**2), ('cut_tol', .005 * factor)):
        key = 'cut_tolerance' if field == 'cut_tol' else field
        value = params.get(key, params.get(field, options.get('tools_milledcheck_' + key, default)))
        values[field] = _dimension(value, key, allow_zero=field != 'min_width')
    for key in ('shorts', 'opens', 'cuts', 'necks', 'slivers'):
        value = params.get(key, options.get('tools_milledcheck_' + key, True))
        if value not in (0, 1):
            raise ValueError(f'{key} must be 0 or 1')
        values[key] = bool(value)
    return CheckParams(**values)


def make_snapshot(app, gerber, cncjobs, params=None, *, interactive=False, uncorrected=None) -> Snapshot:
    """Copy all worker inputs before dispatch; numbers supplied by the caller are already in app units."""
    units = app.app_units.upper()
    if units not in ('MM', 'IN'):
        raise ValueError('Unknown app units')
    if gerber is None or gerber.kind != 'gerber':
        raise ValueError('Expected a source Gerber')
    source_units = gerber.units.upper()
    if source_units not in ('MM', 'IN'):
        raise ValueError('Unknown Gerber units')
    check_params = _check_params(app.options, params, 1 if units == 'MM' else 1 / 25.4)
    factor = 1 if source_units == units else (25.4 if units == 'MM' else 1 / 25.4)

    def convert(geom):
        return geom if geom is None or factor == 1 else scale(geom, factor, factor, origin=(0, 0))

    copper = convert(fused_solid(gerber))
    if copper.is_empty:
        raise ValueError('No source copper to check')
    # Project JSON may preserve attribute IDs as strings. Missing IDs do not
    # supply net evidence; an explicit empty .N is a separate reserved name.
    states = {str(key): state for key, state in gerber.to_attributes.items()}
    raw = [record for tool in gerber.tools.values() for record in tool.get('geometry') or ()]
    raw.sort(key=lambda record: (0, record['seq']) if type(record.get('seq')) is int else (1, 0))
    records = []
    for record in raw:
        solid, clear = record.get('solid'), record.get('clear')
        if solid is None and clear is None:
            continue
        state = states.get(str(record.get('to')), {})
        nets = state.get('.N', ())
        if '.N' in state and not nets:
            nets = ('',)
        records.append(CopperRecord(convert(solid), convert(clear), nets))
    programs = tuple(prepare_program(job, interactive=interactive, uncorrected=uncorrected) for job in cncjobs)
    if not programs:
        raise ValueError('Select at least one Geometry CNCJob')
    return Snapshot(copper, records, programs, units, check_params, app.options.get('geometry_circle_steps', 64))


def prepare_snapshot(app, gerber, cncjobs, params=None, *, interactive=False, uncorrected=None):
    """Return a Snapshot for dispatch, or an error result suitable for the same result handler."""
    try:
        return make_snapshot(app, gerber, cncjobs, params, interactive=interactive, uncorrected=uncorrected)
    except (ValueError, TypeError, ArithmeticError, GEOSException) as exc:
        return CheckResult(error=str(exc) or type(exc).__name__, units=app.app_units.upper())


def run_headless(app, gerber, cncjobs, params=None, *, uncorrected=None, cancelled=lambda: False) -> CheckResult:
    """Run synchronously and without publishing or plotting (Tcl chooses whether to publish)."""
    prepared = prepare_snapshot(app, gerber, cncjobs, params, uncorrected=uncorrected)
    return prepared if isinstance(prepared, CheckResult) else compute(prepared, cancelled)


def make_output(app, result, name, plot):
    """Publish nonempty remaining copper using the standard single-create history path."""
    if result.error is not None or result.remaining is None or result.remaining.is_empty:
        return None

    def initialize(obj, _app):
        obj.units = result.units
        obj.obj_options['plot'] = plot
        obj.solid_geometry = result.remaining
        obj.tools = obj.region_export_tools()
        if not obj.tools[0]['geometry']:
            return 'fail'

    return app.app_obj.new_object('gerber', name, initialize, plot=plot)


def make_findings_output(app, result, name, plot):
    """Publish all finding regions; give point and line markers a visible width."""
    if result.error is not None or not result.violations:
        return None
    radius = 0.1 / (25.4 if result.units == 'IN' else 1)
    regions = []
    for finding in result.violations:
        geometry = finding.geometry
        if geometry is None or geometry.is_empty:
            geometry = finding.marker
        if geometry.area == 0:
            geometry = geometry.buffer(radius, quad_segs=6)
        regions.append(geometry)
    output = CheckResult(remaining=union_all(regions), units=result.units)
    return make_output(app, output, name, plot)
