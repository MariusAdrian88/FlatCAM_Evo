"""Project CNC jobs. No interpreter, sender operations or controller queries."""

import os
import re
import time
from copy import deepcopy
from difflib import unified_diff
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import SimpleNamespace

from appCommon.JobCause import JobCause
from appObjects.ProjectContext import unique_name


TOOLS = {}
PERMISSIONS = {}
PARAMETERS = dict(
    cut_z=dict(type='number', exclusiveMaximum=0), travel_z=dict(type='number', exclusiveMinimum=0),
    feedrate_xy=dict(type='number', exclusiveMinimum=0), feedrate_z=dict(type='number', exclusiveMinimum=0),
    feedrate_rapid=dict(type='number', exclusiveMinimum=0), spindle_rpm=dict(type='integer', minimum=1),
    depth_per_pass=dict(type='number', exclusiveMinimum=0), tool_diameter=dict(type='number', exclusiveMinimum=0))


def _tool(name, description, permission='inspect', **fields):
    if name != 'flatcam_machine_status':
        fields.update(names=dict(type='array', items=dict(type='string', minLength=1), minItems=1, maxItems=1),
                      selected=dict(type='boolean'))
        description = 'Supply one name in names or selected:true. ' + description
    schema = dict(type='object', properties=fields, additionalProperties=False)
    schema['required'] = [key for key in ('path', 'part', 'outname') if key in fields]
    TOOLS[name] = dict(name=name, description=description, inputSchema=schema)
    PERMISSIONS[name] = permission


_tool('flatcam_generate_gcode', 'Create a CNC job with optional per-job numeric machining parameters in source units. '
      'No global settings or preprocessor changes. XY feed and tool diameter are Geometry-only.', 'create',
      parameters=dict(type='object', properties=PARAMETERS, additionalProperties=False))
_tool('flatcam_inspect_gcode', 'Report job XY bounds, line count and available generation estimates in job units.')
_tool('flatcam_gcode_section', 'Read export lines, one-based, up to 500 lines and 32000 characters.',
      start=dict(type='integer', minimum=1), count=dict(type='integer', minimum=1, maximum=500))
_tool('flatcam_check_gcode', 'Check export against the active machine profile. Returns up to 100 violations; '
      'offset and limit give the other pages.',
      offset=dict(type='integer', minimum=0), limit=dict(type='integer', minimum=1, maximum=100))
_tool('flatcam_export_gcode', 'Write a new local G-code file. FlatCAM asks once for its folder. Never overwrites or sends.',
      'save_file', path=dict(type='string', minLength=1))
_tool('flatcam_machine_status', 'Cached sender connection and last reported state only; may be stale.')
_tool('flatcam_gcode_parts', 'Read native stored header/start, effective footer, or locally stored snippets. '
      'Imported programs have no manufactured header/footer. Paged like gcode_section.',
      part=dict(type='string', enum=['header', 'start', 'footer', 'prepend', 'append']),
      start=dict(type='integer', minimum=1), count=dict(type='integer', minimum=1, maximum=500))
_tool('flatcam_edit_gcode_copy', 'Create a new independently edited CNCJob; never overwrite. Requires a fully checked '
      'change under a machine profile and explicit local diff approval. Original unchanged initial-position '
      'uncertainty may remain; no new unchecked motion is allowed. Literal replacements must match the exact count. '
      'snippet inserts only the source job’s locally stored snippet before a one-based line (end is allowed). '
      'Only numeric RS-274 blocks supported by the checker, no scripts, macros, subprograms or unchecked motion.',
      'create', outname=dict(type='string', minLength=1, maxLength=128),
      replacements=dict(type='array', minItems=1, maxItems=20, items=dict(
          type='object', properties=dict(
              find=dict(type='string', minLength=1, maxLength=2000),
              replacement=dict(type='string', maxLength=2000),
              count=dict(type='integer', minimum=1, maximum=20)),
          required=['find', 'replacement', 'count'], additionalProperties=False)),
      snippet=dict(type='string', enum=['prepend', 'append']),
      before_line=dict(type='integer', minimum=1))


def _error(code, message):
    return dict(status='error', code=code, message=message)


def _generate(app, source, parameters):
    from tclCommands.TclCommandCncjob import TclCommandCncjob
    from tclCommands.TclCommandDrillcncjob import TclCommandDrillcncjob

    name = source.obj_options['name']
    if source.kind not in ('geometry', 'excellon'):
        return _error('invalid_target', 'Expected Geometry or Excellon.')
    if app.collection.get_by_name(name, isCaseSensitive=False) is not source:
        return _error('invalid_target', 'Ambiguous source name.')
    mapping = dict(cut_z='z_cut', travel_z='z_move', feedrate_xy='feedrate', feedrate_z='feedrate_z',
                   feedrate_rapid='feedrate_rapid', spindle_rpm='spindlespeed', depth_per_pass='dpp',
                   tool_diameter='dia')
    if source.kind == 'excellon':
        if set(parameters).intersection(('feedrate_xy', 'tool_diameter')):
            return _error('invalid_parameters', 'XY feed and tool diameter are Geometry-only.')
        mapping.update(cut_z='drillz', travel_z='travelz')
    if 'tool_diameter' in parameters and len(source.tools) != 1:
        return _error('invalid_parameters', 'Tool diameter requires a single-tool Geometry.')
    if 'spindle_rpm' in parameters:
        key = 'tools_mill_ppname_g' if source.kind == 'geometry' else 'tools_drill_ppname_e'
        preprocessors = [app.options.get(key), source.obj_options.get(key)]
        preprocessors.extend(tool.get('data', {}).get(key) for tool in source.tools.values())
        if any('laser' in str(pp).lower() for pp in preprocessors if pp):
            return _error('invalid_parameters', 'Spindle RPM is not a laser-power parameter.')
    output = unique_name(name + '_cnc', {o.obj_options['name'] for o in app.collection.get_list()})
    command = TclCommandCncjob if source.kind == 'geometry' else TclCommandDrillcncjob
    # Call the Python handler directly with typed arguments, never a Tcl script.
    options = {mapping[key]: value for key, value in parameters.items()}
    with JobCause(app):
        result = command(app).execute(dict(name=name, outname=output, **options), [])
        job = app.collection.get_by_name(output)
        if result == 'fail' or job is None or job.kind != 'cncjob':
            return _error('generation_failed', JobCause.explain('No CNC job generated.'))
    return dict(status='ok', name=output, source=name)


def _raw_program(job):
    if job.edited_source_file:
        return job.source_file
    stream = job.export_gcode(preamble='', postamble='', to_file=True)
    text = stream.getvalue() if hasattr(stream, 'getvalue') else stream
    if not isinstance(text, str) or not text.strip() or text == 'fail':
        raise ValueError('No G-code available.')
    return text


def _program(job):
    from appObjects.CNCJobObject import _profile_gate

    text = _raw_program(job)
    gate = _profile_gate(job, text)
    return gate, text if gate.text is None else gate.text


def _parts(job, args):
    from camlib import text_preprocessor_name

    part = args['part']
    pp = job.app.preprocessors.get(text_preprocessor_name(job))
    included = not job.gcode_imported
    if part == 'header':
        included = included and getattr(pp, 'include_header', True)
        text = job.gc_header if included else ''
    elif part == 'start':
        text = job.gc_start if included else ''
    elif part == 'footer':
        included = included and (job._app_option('cncjob_footer') is True or getattr(pp, 'include_footer', False))
        text = job.gcode_footer() if included else ''
    else:
        included = job.snippets_enabled
        text = job.prepend_snippet if part == 'prepend' else job.append_snippet
    return dict(_section(text.splitlines(), args), part=part, included=bool(included))


def _copy_data(job):
    data = dict(job.to_dict())
    # LoudDict carries a bound Qt callback; clone the values, never the source QObject.
    data['obj_options'] = dict(job.obj_options)
    data.pop('history_uid', None)
    return deepcopy(data)


def _numeric_program(text):
    if not isinstance(text, str) or not text.strip() or len(text) > 200000:
        raise ValueError('Expected a nonempty program of at most 200000 characters.')
    allowed_g = {0, 1, 2, 3, 4, 17, 18, 19, 20, 21, 40, 49, 54, 55, 56, 57, 58, 59, 80, 90, 91, 90.1, 91.1, 94}
    for line in text.splitlines():
        if any(ord(ch) < 32 and ch != '\t' for ch in line):
            raise ValueError('Control characters are not supported.')
        code = line.split(';', 1)[0]
        code = re.sub(r'\([^()]*\)', ' ', code).strip().upper()
        if code == '%':
            continue
        words = re.findall(r'([NGMXYZIJKRFPST])\s*([-+]?(?:\d+\.?\d*|\.\d+))', code)
        if re.sub(r'([NGMXYZIJKRFPST])\s*([-+]?(?:\d+\.?\d*|\.\d+))', '', code).strip():
            raise ValueError('Only plain numeric G-code is supported; no macros, scripts or controller commands.')
        for letter, value in words:
            number = float(value)
            if (not isfinite(number) or (letter == 'G' and number not in allowed_g)
                    or (letter == 'M' and number not in (0, 1, 2, 3, 4, 5, 7, 8, 9, 30))):
                raise ValueError('Unsupported or unchecked G-code block.')


def _unchanged_uncertainty(gate, baseline, candidate, original):
    """Only native uncertainty in an identical original command prefix can remain."""
    def evidence(text, violations):
        codes, indexes = [], {}
        for line, text_line in enumerate(text.splitlines(), 1):
            code = re.sub(r'\([^()]*\)', ' ', text_line.split(';', 1)[0])
            code = re.sub(r'\s+', '', code).upper()
            if code:
                codes.append(code)
            indexes[line] = len(codes)
        return codes, {(indexes[v.line], v.message) for v in violations}

    if any(v.kind.value != 'unverified' for v in gate.result.violations):
        return False
    if not gate.result.violations:
        return True
    if not baseline.ok or baseline.ask_source or baseline.result is None:
        return False
    old_codes, old = evidence(baseline.text if baseline.text is not None else original,
                              baseline.result.violations)
    codes, uncertain = evidence(gate.text if gate.text is not None else candidate, gate.result.violations)
    end = max(index for index, _message in uncertain)
    return uncertain.issubset(old) and codes[:end] == old_codes[:end]


def _edit_copy(client, job, args):
    from appCommon.machine_profile.profile import active_profile, resolve_profiles_folder
    from appObjects.CNCJobObject import _ask_uncorrected_source, _profile_gate
    from appObjects.ProjectContext import is_valid_name
    from appParsers.ParseGCode import parse_gcode

    app = client.app
    output = args['outname']
    if not is_valid_name(output):
        raise ValueError('Expected a valid new object name.')
    snapshot = _copy_data(job)
    context = app.projects.active

    def profile_state():
        name = job._app_option('global_machine_profile')
        folder = resolve_profiles_folder(job._app_option('global_machine_profiles_folder') or '', app.data_path)
        return name, folder, active_profile(name, folder)

    profile_before = deepcopy(profile_state())
    raw = job.source_file or _raw_program(job)
    candidate = raw
    if not args.get('replacements') and 'snippet' not in args:
        raise ValueError('Supply bounded replacements or a locally stored snippet.')
    for edit in args.get('replacements', []):
        if candidate.count(edit['find']) != edit['count']:
            raise ValueError('Literal replacement count does not match the program.')
        candidate = candidate.replace(edit['find'], edit['replacement'])
        if len(candidate) > 200000:
            raise ValueError('Edited program exceeds 200000 characters.')
    if 'snippet' in args:
        snippet = job.prepend_snippet if args['snippet'] == 'prepend' else job.append_snippet
        if not snippet.strip() or len(snippet) > 8000:
            raise ValueError('Configure a nonempty local job snippet of at most 8000 characters.')
        lines = candidate.splitlines(keepends=True)
        before = args.get('before_line', 1 if args['snippet'] == 'prepend' else len(lines) + 1)
        if before > len(lines) + 1:
            raise ValueError('Snippet line is outside the program.')
        head, tail = ''.join(lines[:before - 1]), ''.join(lines[before - 1:])
        candidate = head + ('\n' if head and not head.endswith(('\n', '\r')) else '') + snippet + '\n' + tail
    elif 'before_line' in args:
        raise ValueError('before_line requires a local snippet.')
    _numeric_program(candidate)
    diff = ''.join(unified_diff(raw.splitlines(keepends=True), candidate.splitlines(keepends=True),
                                fromfile=job.obj_options['name'], tofile=output))
    if not diff or len(diff) > 32000:
        raise ValueError('Expected a nonempty review diff of at most 32000 characters.')
    proxy = SimpleNamespace(
        app=app, _app_option=job._app_option, text_pp_name=job.text_pp_name, tools=job.tools,
        obj_options=dict(job.obj_options), edited_source_file=candidate, gcode_imported=job.gcode_imported,
        units=job.units, coords_decimals=job.coords_decimals)

    def current():
        client.require('inspect')
        client.require('create')
        client.require_idle('flatcam_edit_gcode_copy')
        if (app.automation is not client.runner or client.runner.session or client.session
                or (client.workflow is not None and client.workflow.state == 'running')
                or client.loading or client.finishing or client.batch
                or app.projects.active is not context or app.projects.is_busy()
                or profile_state() != profile_before
                or app.collection.get_by_name(job.obj_options['name']) is not job or _copy_data(job) != snapshot
                or (job.source_file or _raw_program(job)) != raw):
            raise ValueError('Source or project changed during review.')
        if any(obj.obj_options['name'].casefold() == output.casefold() for obj in app.collection.get_list()):
            raise ValueError('Output name already exists; copies never overwrite.')

    current()
    gate = _profile_gate(proxy, candidate)
    if gate.ask_source:
        _ask_uncorrected_source(proxy)  # local native provenance choice, never written to the original
        current()
        gate = _profile_gate(proxy, candidate)
    baseline = _profile_gate(proxy, raw)
    if (not gate.ok or gate.ask_source or gate.result is None
            or not _unchanged_uncertainty(gate, baseline, candidate, raw)):
        return dict(_error('profile_rejected', gate.error or gate.source_note or
                           'A machine profile must check every changed motion; no new uncertainty is allowed.'),
                    profile=_check(gate, profile_before[0], {}))
    check = gate.result.status.value
    prompt = ('Review edited CNCJob copy %r -> %r.\nNo original will change and nothing will be sent.\n'
              'Machine profile: %r (%s). All changed motion is checked; original unchanged positioning uncertainty '
              'may remain.\n%s\nApprove this exact diff?\n\n%s' %
              (job.obj_options['name'], output, profile_before[0], check, gate.note or '', diff))
    if not app.automation_tool._confirm_dialog(prompt.replace('<', r'\x3c')):
        return _error('cancelled', 'Edited copy declined.')
    current()
    if _profile_gate(proxy, candidate) != gate:
        raise ValueError('Machine profile changed during review.')
    parsed = parse_gcode(candidate, steps_per_circle=job.steps_per_circle,
                         default_tooldia=float(job.obj_options.get('tooldia') or 0.4), target_units=job.units)
    if parsed['warnings']:
        original_parse = parse_gcode(raw, steps_per_circle=job.steps_per_circle,
                                    default_tooldia=float(job.obj_options.get('tooldia') or 0.4),
                                    target_units=job.units)
        if not set(parsed['warnings']).issubset(original_parse['warnings']):
            raise ValueError('Edited program introduces native parser warnings: %s' %
                             '; '.join(parsed['warnings'][:5]))
    if len(snapshot['tools']) != len(parsed['tools']):
        raise ValueError('Edited program changes tool-block mapping; use the local G-code editor.')
    moves = [move for tool in parsed['tools'].values() for move in tool['gcode_parsed']]
    data = deepcopy(snapshot)
    data['obj_options'].update(name=output)
    if 'uncorrected_source' in proxy.obj_options:
        data['obj_options']['uncorrected_source'] = proxy.obj_options['uncorrected_source']
    data.update(source_file=candidate, edited_source_file=candidate)

    def initialize(obj, app_obj):
        obj.from_dict(data)
        obj.is_loaded_from_project = True  # restore saved header/snippets, not creation-time app defaults
        obj.gcode_parsed = deepcopy(moves)
        # Retain the native regeneration baseline; edited_source_file keeps its discard guard.
        blocks = list(parsed['tools'].values())
        if len(obj.tools) != len(blocks):
            return 'fail'
        for tool, block in zip(obj.tools.values(), blocks):
            tool['gcode_parsed'] = deepcopy(block['gcode_parsed'])
            tool['solid_geometry'] = deepcopy(block['solid_geometry'])
        obj.create_geometry()
        obj.obj_options.update(zip(('xmin', 'ymin', 'xmax', 'ymax'), obj.bounds()))

    current()
    with JobCause(app):
        copied = app.app_obj.new_object('cncjob', output, initialize, plot=False, autoselected=False)
        if copied is None or isinstance(copied, str):
            raise ValueError(JobCause.explain('Could not create an independently edited CNCJob.'))
    return dict(status='ok', name=copied.obj_options['name'], source=job.obj_options['name'], check=check,
                unchanged_unverified=len(gate.result.violations))


def _check(gate, profile, args):
    result = gate.result
    violations = result.violations if result else []
    assumptions = result.assumptions if result else []
    note = gate.note
    # no check ran. A gate with an error and a note: the selected profile can not be loaded.
    # An error without a note: the profile is good, but the correction of this text is refused.
    if result is None and (gate.error is None or gate.note):
        reason = ('Machine profile "%s" was not found or can not be loaded' % profile
                  if profile and profile != 'None' else 'No machine profile is selected')
        note = reason + ': ask the user to select one in FlatCAM, then check again.'
    offset, limit = args.get('offset', 0), args.get('limit', 100)
    end = offset + limit
    report = dict(status='ok', check=result.status.value if result else 'not_checked',
                  note=note, source_note=gate.source_note, error=gate.error,
                  assumptions=assumptions[offset:end],
                  violation_count=len(violations),
                  violations=[dict(line=v.line, kind=v.kind.value, severity=v.severity, message=v.message)
                              for v in violations[offset:end]])
    if 'offset' in args or 'limit' in args:
        report['assumption_count'] = len(assumptions)
        if end < max(len(violations), len(assumptions)):
            report['next_offset'] = end
    return report


def _section(lines, args):
    start, count = args.get('start', 1), args.get('count', 100)
    if type(start) is not int or start < 1 or type(count) is not int or not 1 <= count <= 500:
        return _error('invalid_range', 'Expected start >= 1 and count from 1 to 500.')
    remaining = 32000
    page = []
    for line in lines[start - 1:start - 1 + count]:
        if len(line) > remaining:
            if not page:
                return _error('line_too_long', 'Line exceeds 32000 characters.')
            break
        page.append(line)
        remaining -= len(line)
    end = start + len(page)
    return dict(status='ok', lines=page, line_count=len(lines), next_start=end if end <= len(lines) else None)


def _export(client, job, path, gate, text):
    from appMCP import Approvals, Files
    from appObjects.CNCJobObject import gcode_file_options

    if not gate.ok or gate.ask_source:
        return _error('profile_rejected', gate.error or gate.source_note or 'Resolve source provenance locally.')
    if not isinstance(path, str) or path.replace('\\', '/').startswith('//') or not path.isprintable():
        return _error('invalid_path', 'Expected a local absolute path.')
    destination = Path(path)
    if (not destination.is_absolute() or destination.suffix.lower() not in ('.nc', '.gcode', '.ngc', '.tap', '.cnc')
            or ':' in path[len(destination.drive):] or '..' in destination.parts or destination.exists()):
        return _error('invalid_path', 'Choose a new absolute .nc, .gcode, .ngc, .tap or .cnc file.')
    def linked():
        return os.path.normcase(os.path.realpath(destination)) != os.path.normcase(str(destination))

    try:
        Files._path(path)
    except ValueError as exc:
        return _error('invalid_path', str(exc))
    if linked() or not destination.parent.is_dir():
        return _error('invalid_path', 'Expected an existing folder without links.')
    app = client.app
    name = job.obj_options['name']
    check = gate.result.status.value if gate.result else 'not_checked'
    try:
        Approvals.asks(client, 'export_gcode', dict(path=str(destination)))
    except Files.ApprovalTimeout:
        return _error('cancelled', 'Export approval timed out.')
    except Approvals.Declined:
        return _error('cancelled', 'Export declined.')
    client.require('inspect')
    client.require('save_file')
    client.require_idle('flatcam_export_gcode')
    if (client.closed or app.automation is not client.runner
            or app.collection.get_by_name(name) is not job or _program(job) != (gate, text)):
        return _error('source_changed', 'Project or G-code changed during confirmation.')
    if linked():
        return _error('invalid_path', 'The destination folder changed during confirmation.')
    if job.gcode_imported:
        options = dict(newline='', encoding=getattr(job, 'gcode_encoding', 'utf-8'))
    else:
        options, text = gcode_file_options(job, text)
    stream = NamedTemporaryFile(mode='w', dir=destination.parent, delete=False, **options)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        # Windows rename and POSIX link both fail if another writer won the race.
        if os.name == 'nt':
            temporary.rename(destination)
        else:
            os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return dict(status='ok', path=str(destination), check=check, note=gate.note)


def dispatch(client, name, args):
    from appMCP.Gerber import UserEditing, explain_parameter

    try:
        if name not in TOOLS:
            return _error('invalid_arguments', 'Unknown tool.')
        problem = explain_parameter(args, TOOLS[name]['inputSchema'])
        if problem:
            return _error('invalid_arguments', problem)
        args = deepcopy(args)
        if name == 'flatcam_machine_status':
            sender = client.app.grbl_sender_tool
            if sender is None:
                return dict(status='ok', cached=True, connected=None, state=None, age_seconds=None)
            stamp = sender.grbl._controller_state_time
            age = time.monotonic() - stamp if isfinite(stamp) else None
            return dict(status='ok', cached=True, connected=sender.grbl._grbl_connected,
                        state=sender.grbl._controller_state if age is not None else None, age_seconds=age)
        objects = client.targets(args)
        if len(objects) != 1:
            return _error('invalid_target', 'Select exactly one object.')
        job = objects[0]
        if name == 'flatcam_generate_gcode':
            return _generate(client.app, job, args.get('parameters', {}))
        if job.kind != 'cncjob':
            return _error('invalid_target', 'Expected a CNC job.')
        if name == 'flatcam_gcode_parts':
            return _parts(job, args)
        if name == 'flatcam_edit_gcode_copy':
            return _edit_copy(client, job, args)
        gate, text = _program(job)
        if name == 'flatcam_check_gcode':
            return _check(gate, job._app_option('global_machine_profile'), args)
        if name == 'flatcam_export_gcode':
            return _export(client, job, args.get('path'), gate, text)
        lines = text.splitlines()
        if name == 'flatcam_gcode_section':
            return _section(lines, args)
        bounds = [float(value) for value in job.bounds()]
        info = dict(status='ok', units=job.units, line_count=len(lines),
                    xy_bounds=bounds if all(map(isfinite, bounds)) else None)
        if not job.gcode_imported and not job.edited_source_file:
            for key, value in (('travel_distance', job.travel_distance), ('routing_minutes', job.routing_time)):
                if value and isfinite(value):
                    info[key] = float(value)
        return info
    except PermissionError as exc:
        return _error('permission_denied', str(exc))
    except UserEditing as exc:
        return _error(exc.code, str(exc))
    except Exception as exc:
        return _error('gcode_failed', str(exc))
