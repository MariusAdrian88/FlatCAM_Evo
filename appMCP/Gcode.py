"""Project CNC jobs. No interpreter, sender operations or controller queries."""

import os
import time
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile

from appObjects.ProjectContext import unique_name


TOOLS = {}
PERMISSIONS = {}


def _tool(name, description, permission='inspect', **fields):
    if name != 'flatcam_machine_status':
        fields.update(names=dict(type='array', items=dict(type='string', minLength=1), minItems=1, maxItems=1),
                      selected=dict(type='boolean'))
        description = 'Supply one name in names or selected:true. ' + description
    schema = dict(type='object', properties=fields, additionalProperties=False)
    if 'path' in fields:
        schema['required'] = ['path']
    TOOLS[name] = dict(name=name, description=description, inputSchema=schema)
    PERMISSIONS[name] = permission


_tool('flatcam_generate_gcode', 'Create a CNC job from Geometry or Excellon drills using project defaults.', 'create')
_tool('flatcam_inspect_gcode', 'Report job XY bounds, line count and available generation estimates in job units.')
_tool('flatcam_gcode_section', 'Read export lines, one-based, up to 500 lines and 32000 characters.',
      start=dict(type='integer', minimum=1), count=dict(type='integer', minimum=1, maximum=500))
_tool('flatcam_check_gcode', 'Check export against the active machine profile. Returns up to 100 violations.')
_tool('flatcam_export_gcode', 'Write a new local G-code file after confirmation. Never overwrites or sends.',
      'save_file', path=dict(type='string', minLength=1))
_tool('flatcam_machine_status', 'Cached sender connection and last reported state only; may be stale.')


def _error(code, message):
    return dict(status='error', code=code, message=message)


def _generate(app, source):
    from tclCommands.TclCommandCncjob import TclCommandCncjob
    from tclCommands.TclCommandDrillcncjob import TclCommandDrillcncjob

    name = source.obj_options['name']
    if source.kind not in ('geometry', 'excellon'):
        return _error('invalid_target', 'Expected Geometry or Excellon.')
    if app.collection.get_by_name(name, isCaseSensitive=False) is not source:
        return _error('invalid_target', 'Ambiguous source name.')
    output = unique_name(name + '_cnc', {o.obj_options['name'] for o in app.collection.get_list()})
    command = TclCommandCncjob if source.kind == 'geometry' else TclCommandDrillcncjob
    # Call the Python handler directly with typed arguments, never a Tcl script.
    result = command(app).execute(dict(name=name, outname=output), [])
    job = app.collection.get_by_name(output)
    if result == 'fail' or job is None or job.kind != 'cncjob':
        return _error('generation_failed', 'No CNC job generated.')
    return dict(status='ok', name=output, source=name)


def _program(job):
    from appObjects.CNCJobObject import _profile_gate

    stream = job.export_gcode(preamble='', postamble='', to_file=True)
    text = stream.getvalue() if hasattr(stream, 'getvalue') else stream
    if not isinstance(text, str) or not text.strip() or text == 'fail':
        raise ValueError('No G-code available.')
    gate = _profile_gate(job, text)
    return gate, text if gate.text is None else gate.text


def _check(gate):
    result = gate.result
    violations = result.violations if result else []
    return dict(status='ok', check=result.status.value if result else 'not_checked',
                note=gate.note, source_note=gate.source_note, error=gate.error,
                assumptions=result.assumptions[:100] if result else [],
                violation_count=len(violations),
                violations=[dict(line=v.line, kind=v.kind.value, severity=v.severity, message=v.message)
                            for v in violations[:100]])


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
    from appObjects.CNCJobObject import gcode_file_options

    if not gate.ok or gate.ask_source:
        return _error('profile_rejected', gate.error or gate.source_note or 'Resolve source provenance locally.')
    if not isinstance(path, str) or path.replace('\\', '/').startswith('//') or not path.isprintable():
        return _error('invalid_path', 'Expected a local absolute path.')
    destination = Path(path)
    if (not destination.is_absolute() or destination.suffix.lower() not in ('.nc', '.gcode', '.ngc', '.tap', '.cnc')
            or ':' in path[len(destination.drive):] or '..' in destination.parts or destination.exists()):
        return _error('invalid_path', 'Choose a new absolute .nc, .gcode, .ngc, .tap or .cnc file.')
    app = client.app
    name = job.obj_options['name']
    check = gate.result.status.value if gate.result else 'not_checked'
    prompt = "Export CNC job %r to %s?\nProfile: %s\n%s" % (name, destination, check, gate.note or '')
    prompt = prompt.replace('<', r'\x3c')
    if not app.automation_tool._confirm_dialog(prompt):
        return _error('cancelled', 'Export declined.')
    client.require('inspect')
    client.require('save_file')
    if (client.closed or app.automation is not client.runner or client.runner.session or app.call_source != 'app'
            or app.collection.get_by_name(name) is not job or _program(job) != (gate, text)):
        return _error('source_changed', 'Project or G-code changed during confirmation.')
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
    try:
        if name not in TOOLS or set(args).difference(TOOLS[name]['inputSchema']['properties']):
            return _error('invalid_arguments', 'Unknown tool or arguments.')
        if name == 'flatcam_machine_status':
            sender = client.app.grbl_sender_tool
            cache = vars(sender) if sender is not None else {}
            stamp = cache.get('_controller_state_time', float('-inf'))
            age = time.monotonic() - stamp if isfinite(stamp) else None
            return dict(status='ok', cached=True, connected=cache.get('_grbl_connected'),
                        state=cache.get('_controller_state') if age is not None else None, age_seconds=age)
        objects = client.targets(args)
        if len(objects) != 1:
            return _error('invalid_target', 'Select exactly one object.')
        job = objects[0]
        if name == 'flatcam_generate_gcode':
            return _generate(client.app, job)
        if job.kind != 'cncjob':
            return _error('invalid_target', 'Expected a CNC job.')
        gate, text = _program(job)
        if name == 'flatcam_check_gcode':
            return _check(gate)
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
    except Exception as exc:
        return _error('gcode_failed', str(exc))
