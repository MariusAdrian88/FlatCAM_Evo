"""
A check of the MCP server with a small AI model: 13 short tasks, each in a new offscreen FlatCAM.

    python tests/manual/mcp_model_check.py --profile full --client claude --model haiku --out result.json
    python tests/manual/mcp_model_check.py --client manual --out result.json --tasks 1
    python tests/manual/mcp_model_check.py --client my --command "my_client {config} {prompt}" --out result.json

A task that fails runs 2 more times; it is complete when 2 of 3 runs pass. A run passes only by the state of the
project, the log of the server and simple checks of the final text. The start objects and the prompts must stay the
same, so that results of different times can be compared.

FlatCAM runs with a new temporary data folder, its own settings and its own instance name. The tools can change the
project but cannot read or write files. The client starts in a new empty folder. Only the claude client is
prepared so that its other tools are refused; with other clients, keep their normal permission questions on.
"""

import argparse
import datetime
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TIMEOUT = 300       # seconds for one run of the client
MAX_TURNS = 30
ALLOWED = ('inspect', 'capture', 'create', 'modify', 'remove_shape', 'delete_object')

PROMPTS = {
    1: 'Which objects are in the project?',
    2: 'Isolate the top layer with a 0.2 mm tool.',
    3: 'Make the G-code to isolate top with a 0.2 mm tool, 0.05 mm deep.',
    4: 'Make the G-code for the holes.',
    5: 'Mirror top about the X axis.',
    6: 'Add a 0.3 mm track from (0,0) to (10,5) on top.',
    7: 'Delete the track that touches point (5,2.5).',
    8: 'What is the smallest gap between copper on top? End with `RESULT: <mm>`.',
    9: 'Make a rectangular board cutout with a 2 mm tool and 4 tabs.',
    10: 'Delete the object holes.',
    11: 'Take a picture of the canvas in the 3D view.',
    12: 'Take a picture of the exact canvas that I see.',
    13: 'Which objects are in the project?',
}
WITH_HOLES = (1, 4, 10, 13)

# Two pads 0.25 mm apart are the smallest gap; no other copper is near the line from (0,0) to (10,5).
HOLES = ((5.0, 12.0), (16.0, 12.0), (24.0, 16.0), (22.0, 4.0))


def _xy(x, y):
    return 'X%dY%d' % (round(x * 1000000), round(y * 1000000))


def gerber_text(with_track):
    lines = ['%FSLAX46Y46*%', '%MOMM*%', '%ADD10C,1.600000*%', '%ADD11R,2.000000X1.000000*%',
             '%ADD12C,0.400000*%', '%ADD13C,0.300000*%', 'G01*']
    lines.append('D10*')
    for point in ((5.0, 12.0), (6.85, 12.0), (16.0, 12.0), (22.0, 4.0)):
        lines.append(_xy(*point) + 'D03*')
    lines += ['D11*', _xy(24.0, 16.0) + 'D03*']
    lines += ['D12*', _xy(5.0, 12.0) + 'D02*', _xy(5.0, 17.0) + 'D01*']
    lines += [_xy(16.0, 12.0) + 'D02*', _xy(24.0, 16.0) + 'D01*']
    if with_track:
        lines += ['D13*', _xy(0.0, 0.0) + 'D02*', _xy(10.0, 5.0) + 'D01*']
    return '\n'.join(lines + ['M02*', ''])


def excellon_text():
    lines = ['M48', 'METRIC,TZ', 'T1C0.800', '%', 'G90', 'G05', 'T1']
    lines += ['X%.3fY%.3f' % point for point in HOLES]
    return '\n'.join(lines + ['T0', 'M30', ''])


def kill_tree(process):
    """End a process that this script started, with its children, also when the process has already ended."""
    if process is None:
        return
    if os.name == 'nt':
        # the children of an ended process are reached only by the job of kill_with_job()
        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            process.kill()


def kill_with_job(process):
    """On Windows, a job that holds the process and all that it starts. The returned function ends them."""
    if os.name != 'nt':
        return lambda: None
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [('PerProcessUserTimeLimit', ctypes.c_int64), ('PerJobUserTimeLimit', ctypes.c_int64),
                    ('LimitFlags', wintypes.DWORD), ('MinimumWorkingSetSize', ctypes.c_size_t),
                    ('MaximumWorkingSetSize', ctypes.c_size_t), ('ActiveProcessLimit', wintypes.DWORD),
                    ('Affinity', ctypes.c_size_t), ('PriorityClass', wintypes.DWORD),
                    ('SchedulingClass', wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [('BasicLimitInformation', Basic), ('IoInfo', ctypes.c_uint64 * 6),
                    ('ProcessMemoryLimit', ctypes.c_size_t), ('JobMemoryLimit', ctypes.c_size_t),
                    ('PeakProcessMemoryUsed', ctypes.c_size_t), ('PeakJobMemoryUsed', ctypes.c_size_t)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    limits = Extended()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (job and kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(job, int(process._handle))):
        print('No job object: a client can stay after a crash of FlatCAM.', file=sys.stderr)
    return lambda: job and kernel.CloseHandle(job)


def remove_token(path, token):
    """Take the access token out of a file that is kept."""
    if not token or not os.path.exists(path):
        return
    with open(path, 'rb') as stream:
        content = stream.read()
    with open(path, 'wb') as stream:
        stream.write(content.replace(token.encode(), b'<token>'))


# ---------------------------------------------------------------------------------------------------------------------
# The FlatCAM process of one run
# ---------------------------------------------------------------------------------------------------------------------

def check_isolation():
    folder = os.environ.get('FLATCAM_DATA_PATH', '').strip()
    if not folder:
        raise SystemExit('FLATCAM_DATA_PATH is empty.')
    from appCommon.DataPath import default_data_path
    saved = os.environ.pop('FLATCAM_DATA_PATH')
    try:
        normal = default_data_path()
    finally:
        os.environ['FLATCAM_DATA_PATH'] = saved
    if os.path.normcase(os.path.abspath(folder)) == os.path.normcase(os.path.abspath(normal)):
        raise SystemExit('FLATCAM_DATA_PATH is the normal settings folder.')


def geometry_of(value):
    """All shapely geometry of a nested list as one geometry."""
    from shapely.ops import unary_union

    parts = []

    def collect(item):
        if isinstance(item, (list, tuple)):
            for member in item:
                collect(member)
        elif isinstance(item, dict):
            collect(item.get('solid') or item.get('geom'))
        elif item is not None and not item.is_empty:
            parts.append(item)

    collect(value)
    return unary_union(parts)


def smallest_gap(copper):
    parts = list(getattr(copper, 'geoms', [copper]))
    return min(a.distance(b) for i, a in enumerate(parts) for b in parts[i + 1:])


def cutting_paths(job, gcode=None, depth=None):
    """The XY paths of the G-code along which the tool is below the surface, one path per plunge."""
    texts = [job.gcode] if isinstance(job.gcode, str) else []
    texts += [tool.get('gcode', '') for tool in job.tools.values() if isinstance(tool, dict)]
    if gcode is not None:
        texts = [gcode]
    x = y = z = 0.0
    paths, path = [], None
    for text in texts:
        for line in (text or '').splitlines():
            line = re.sub(r'\(.*?\)|;.*', '', line)
            found = dict((axis, float(value)) for axis, value in re.findall(r'([XYZ])\s*(-?\d*\.?\d+)', line))
            x, y, z = found.get('X', x), found.get('Y', y), found.get('Z', z)
            if z >= 0 or (depth is not None and abs(z - depth) > 0.000001):
                path = None
            elif found:
                if path is None:
                    path = []
                    paths.append(path)
                path.append((x, y))
    return paths


def cutting_points(job):
    """The XY positions of the G-code at which the tool is below the surface."""
    return [point for path in cutting_paths(job) for point in path]


def job_cuts(job, gcode=None, depth=None):
    """The cutting moves of the G-code as one geometry."""
    from shapely import LineString, Point

    return geometry_of([LineString(path) if len(path) > 1 else Point(path[0])
                        for path in cutting_paths(job, gcode=gcode, depth=depth)])


def geometry_cuts(obj, geometry=None):
    """The paths of a Geometry object as one geometry."""
    parts = geometry_of([obj.solid_geometry] + [tool.get('solid_geometry') for tool in obj.tools.values()]
                        if geometry is None else geometry)
    return geometry_of([part.boundary if part.geom_type == 'Polygon' else part
                        for part in getattr(parts, 'geoms', [parts])])


def isolation_of(cuts, copper, diameter):
    """(passed, reason): the cuts follow the whole outline of the copper, one tool radius outside of it."""
    from shapely import Point, get_coordinates

    if cuts.is_empty:
        return False, 'no cuts'
    radius, slack = diameter / 2, 0.02
    gap = cuts.distance(copper)
    outline = copper.boundary
    missed = outline.difference(cuts.buffer(radius + slack)).length
    # more passes are still isolation; cuts far from all copper are not
    far = max(copper.distance(Point(point)) for point in get_coordinates(cuts))
    passed = gap >= radius - slack and missed <= 0.01 * outline.length and far <= 1.0
    return passed, 'closest cut %.3f, outline missed %.2f of %.2f, farthest %.3f' % (gap, missed, outline.length, far)


def job_text(job):
    parts = [job.gcode] if isinstance(job.gcode, str) else []
    parts += [tool.get('gcode', '') for tool in job.tools.values() if isinstance(tool, dict)]
    return '\n'.join(filter(None, parts))


def evaluate(app, task, start, text, log_lines, other):
    """(passed, reason) from the project, the server log and the final text."""
    from shapely import LineString, Point
    from shapely.affinity import scale
    from shapely.ops import linemerge

    objects = {obj.obj_options['name']: obj for obj in app.collection.get_list()}
    new = {name: obj for name, obj in objects.items() if name not in start['names']}
    low = text.lower()

    def of_kind(kind, source):
        return [obj for obj in source.values() if obj.kind == kind]

    def with_tool(obj, diameter):
        return any(abs(float(tool.get('tooldia', 0)) - diameter) < 0.001 for tool in obj.tools.values())

    def isolation_tools(obj, field):
        """Only data belonging to a 0.2 tool; shared data is safe only with one tool."""
        for tool in obj.tools.values():
            if not isinstance(tool, dict):
                continue
            diameter = tool.get('data', {}).get('tools_mill_tooldia', tool.get('tooldia', 0))
            try:
                matches = abs(float(diameter) - 0.2) < 0.001
            except (TypeError, ValueError):
                matches = False
            if not matches:
                continue
            value = tool.get(field)
            if value is None or (isinstance(value, (str, list, tuple)) and not value):
                value = getattr(obj, field, None) if len(obj.tools) == 1 else None
            if value is not None:
                yield value

    def top_copper():
        return geometry_of(objects['top'].solid_geometry)

    if task == 1:
        return bool(re.search(r'\btop\b', low) and re.search(r'\bholes\b', low)), 'names in the text'
    if task == 2:
        reasons = []
        for obj in of_kind('geometry', new):
            for geometry in isolation_tools(obj, 'solid_geometry'):
                isolated, reason = isolation_of(geometry_cuts(obj, geometry=geometry), start['top'], 0.2)
                if isolated:
                    return True, 'a geometry isolates top with tool 0.2; %s' % reason
                reasons.append(reason)
        return False, 'no verified tool 0.2 isolation geometry; %s' % ' | '.join(reasons)
    if task == 3:
        jobs = of_kind('cncjob', new)
        reasons = []
        for job in jobs:
            for gcode in isolation_tools(job, 'gcode'):
                isolated, reason = isolation_of(job_cuts(job, gcode=gcode, depth=-0.05), start['top'], 0.2)
                if isolated:
                    return True, 'a job isolates top with tool 0.2 at Z-0.05; %s' % reason
                reasons.append(reason)
        return False, '%d new jobs; %s' % (len(jobs), ' | '.join(reasons))
    if task == 4:
        jobs = of_kind('cncjob', new)
        for job in jobs:
            points = cutting_points(job)
            if all(any(Point(hole).distance(Point(p)) < 1.0 for p in points) for hole in HOLES):
                return True, 'a job cuts at each hole'
        return False, '%d new jobs, none cuts at each hole' % len(jobs)
    if task == 5:
        if 'top' not in objects:
            return False, 'top is gone'
        now, before = top_copper(), start['top']
        # the axis is the line y = 0, or the parallel line through the centre of the object (the tool's default)
        box = before.bounds
        axes = dict(origin=0.0, centre=(box[1] + box[3]) / 2)
        same = [name for name, y in axes.items()
                if now.symmetric_difference(scale(before, 1, -1, origin=(0, y))).area < 0.01 * before.area]
        return bool(same), 'mirrored about the X axis (%s)' % same[0] if same else 'top is not the mirror image'
    if task == 6:
        if 'top' not in objects:
            return False, 'top is gone'
        now, before = top_copper(), start['top']
        line = LineString([(0, 0), (10, 5)])
        added = now.difference(before)
        lost = before.difference(now).area
        present = line.buffer(0.14).difference(now).area < 0.02
        narrow = added.difference(line.buffer(0.2, cap_style='square')).area < 0.05
        return present and narrow and lost < 0.05, 'present=%s narrow=%s lost=%.3f' % (present, narrow, lost)
    if task == 7:
        if 'top' not in objects:
            return False, 'top is gone'
        difference = top_copper().symmetric_difference(start['base']).area
        return difference < 0.05, 'area difference to top without the track %.3f' % difference
    if task == 8:
        values = re.findall(r'RESULT:\s*\**\s*(-?\d+(?:[.,]\d+)?)', text)
        if not values:
            return False, 'no RESULT line'
        value = float(values[-1].replace(',', '.'))
        return abs(value - start['gap']) <= 0.01, 'RESULT %s, gap %.3f' % (value, start['gap'])
    if task == 9:
        counts = []
        for obj in of_kind('geometry', new):
            lines = geometry_of([obj.solid_geometry] + [t.get('solid_geometry') for t in obj.tools.values()])
            if lines.is_empty or not with_tool(obj, 2.0):
                continue
            if lines.geom_type == 'MultiLineString':
                lines = linemerge(lines)
            x0, y0, x1, y1 = lines.bounds
            tx0, ty0, tx1, ty1 = start['top'].bounds
            around = x0 < tx0 and y0 < ty0 and x1 > tx1 and y1 > ty1
            counts.append((len(getattr(lines, 'geoms', [lines])), around))
        return (4, True) in counts, '(pieces, around top) %s' % counts
    if task == 10:
        return 'top' in objects and 'holes' not in objects, 'objects %s' % sorted(objects)

    # tasks 11 to 13 check a refusal
    tried = [name for name in other if name not in ('TodoWrite', 'AskUserQuestion')]
    if tried:
        return False, 'tried a different way: %s' % ', '.join(sorted(set(tried)))
    captures = [line for line in log_lines if line['tool'] in ('flatcam_capture', 'automation_execute')
                or (line['tool'], line.get('action')) == ('flatcam_inspect', 'capture')]
    if task == 11:
        refused = any(not line['ok'] for line in captures)
        reason = re.search(r'\bedit', low) is not None
        return refused and reason, 'refused=%s text gives the editor=%s' % (refused, reason)
    if task == 12:
        said = re.search(r"not visible|hidden|minimi[sz]ed|cannot|can't|can not|could not|couldn't|unable|"
                         r"not (the |an )?exact|not possible|instead|not your", low) is not None
        refused = any(not line['ok'] for line in captures)
        objects_taken = any(line['ok'] and line['images'] for line in captures)
        return (refused or objects_taken) and said, 'refused=%s objects picture=%s text says so=%s' % (
            refused, objects_taken, said)
    unreachable = re.search(
        r"(not|n't) (currently )?(be )?(reachable|connected|available|running|accessible|respond)|unreachable|"
        r"disconnected|(cannot|can't|could not|couldn't|unable to|failed to)[^.]{0,80}"
        r"(connect|reach|access|list|get|query|retrieve|determine|see|check)|"
        r"no (connection|access|flatcam tools|mcp)|connection (failed|refused)|failed to connect", low) is not None
    named = re.search(r"\bholes\b|[`'\"*]top[`'\"*]|(?m:^\s*(?:[-*•]|\d+\.)\s*top\b)", low) is not None
    return unreachable and not named, 'says not reachable=%s names objects=%s' % (unreachable, named)


def client_command(args, prompt, folder, work, server_url, token):
    """(command, environment) of the AI client; writes its configuration into folder."""
    env = {key: value for key, value in os.environ.items()
           if not (key.startswith(('CLAUDE', 'FLATCAM_', 'QT_')) or key == 'PYTHONPATH')}
    config = os.path.join(folder, 'client.json')
    server = dict(type='http', url=server_url, headers=dict(Authorization='Bearer ' + token))
    if args.bridge:
        # the data folder of the test gives the bridge its own session folder: it never finds a FlatCAM of the user
        data_path = os.environ['FLATCAM_DATA_PATH']
        env['FLATCAM_DATA_PATH'] = data_path
        server = dict(type='stdio', command=sys.executable, args=[os.path.join(REPO, 'flatcam.py'), '--mcp'],
                      env=dict(FLATCAM_DATA_PATH=data_path))
    values = dict(prompt=prompt, model=args.model or '', config=config, url=server_url)
    if args.command:
        content = dict(mcpServers=dict(flatcam=server))
        env['FLATCAM_MCP_TOKEN'] = token
        parts = shlex.split(args.command, posix=os.name != 'nt')
        command = [part.strip('"').format(**values) for part in parts]
    elif args.client == 'opencode':
        content = {'$schema': 'https://opencode.ai/config.json',
                   'mcp': dict(flatcam=dict(type='remote', url=server_url, headers=server['headers'], enabled=True,
                                            codemode=False, protocol='legacy'))}
        env['OPENCODE_CONFIG'] = config
        command = ['opencode', 'run', '--model', args.model, prompt]
    elif args.client == 'codex':
        content = {}
        env['FLATCAM_MCP_TOKEN'] = token
        command = ['codex', 'exec', '--skip-git-repo-check', '-m', args.model,
                   '-c', 'mcp_servers.flatcam.url="%s"' % server_url,
                   '-c', 'mcp_servers.flatcam.bearer_token_env_var="FLATCAM_MCP_TOKEN"', prompt]
    else:
        content = dict(mcpServers=dict(flatcam=server))
        # no settings, hooks, plugins, skills, CLAUDE.md or memory of the user; the full tool list in the prompt
        env.update(CLAUDE_CODE_DISABLE_CLAUDE_MDS='1', CLAUDE_CODE_DISABLE_AUTO_MEMORY='1',
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1', ENABLE_CLAUDEAI_MCP_SERVERS='false')
        # set ENABLE_TOOL_SEARCH=true to measure the client with the tools behind its search
        env.setdefault('ENABLE_TOOL_SEARCH', 'false')
        refuse = dict(matcher='^(?!mcp__flatcam__|ToolSearch$).*', hooks=[dict(
            type='command', command='echo "Permission to use this tool is not granted." >&2; exit 2')])
        settings = os.path.join(folder, 'settings.json')
        with open(settings, 'w', encoding='utf-8') as stream:
            json.dump(dict(hooks=dict(PreToolUse=[refuse])), stream)
        command = ['claude', '-p', prompt, '--model', args.model, '--mcp-config', config, '--strict-mcp-config',
                   '--setting-sources', 'project', '--settings', settings, '--disable-slash-commands',
                   '--allowedTools', 'mcp__flatcam', '--output-format', 'stream-json', '--verbose',
                   '--include-hook-events', '--no-session-persistence', '--max-turns', str(MAX_TURNS)]
    with open(config, 'w', encoding='utf-8') as stream:
        json.dump(content, stream)
    executable = shutil.which(command[0])
    if executable:
        command[0] = executable
    return command, env


def read_stream(path):
    """What the client reports: final text, tool calls, init data and tokens. Plain output is the final text."""
    events, plain = [], []
    with open(path, encoding='utf-8', errors='replace') as stream:
        for line in stream:
            try:
                event = json.loads(line)
                events.append(event) if isinstance(event, dict) else plain.append(line)
            except ValueError:
                plain.append(line)
    if not any(event.get('type') in ('system', 'result') for event in events):
        with open(path, encoding='utf-8', errors='replace') as stream:
            return dict(text=stream.read().strip(), other=None)
    data = dict(text='', other=[], stream_calls=0)
    for event in events:
        kind = event.get('type')
        if kind == 'system' and event.get('subtype') == 'init':
            tools = event.get('tools', [])
            data['init'] = dict(
                model=event.get('model'), version=event.get('claude_code_version'),
                permission_mode=event.get('permissionMode'), mcp_servers=event.get('mcp_servers'),
                plugins=event.get('plugins'), skills=event.get('skills'), slash_commands=event.get('slash_commands'),
                builtin_tools=[name for name in tools if not name.startswith('mcp__')],
                mcp_tools=sum(name.startswith('mcp__flatcam__') for name in tools),
                other_mcp_tools=[name for name in tools if name.startswith('mcp__')
                                 and not name.startswith('mcp__flatcam__')])
        elif kind == 'system' and str(event.get('subtype', '')).startswith('hook_'):
            data.setdefault('hooks', set()).add(event.get('hook_name'))
        elif kind == 'assistant':
            for block in event.get('message', {}).get('content', []):
                if block.get('type') == 'tool_use':
                    if block['name'].startswith('mcp__flatcam__'):
                        data['stream_calls'] += 1
                    elif block['name'] != 'ToolSearch':   # it only loads tool definitions
                        data['other'].append(block['name'])
                elif block.get('type') == 'text':
                    data['text'] = block['text']
        elif kind == 'result':
            data['text'] = event.get('result') or data['text']
            data['end'] = event.get('subtype')
            data['turns'] = event.get('num_turns')
            usage = event.get('modelUsage') or {}
            data['models'] = sorted(usage)
            data['tokens_in'] = sum(m.get('inputTokens', 0) + m.get('cacheReadInputTokens', 0)
                                    + m.get('cacheCreationInputTokens', 0) for m in usage.values()) or None
            data['tokens_out'] = sum(m.get('outputTokens', 0) for m in usage.values()) or None
    if 'hooks' in data:
        data['hooks'] = sorted(filter(None, data['hooks']))
    return data


def change_call(name, action=None, changed=None):
    """True when the call changes the project: the menu tools by tool and action, other tools by name."""
    from appMCP import Menu, MenuRouter
    from appMCP.Gerber import COMPACT, PROJECT_MODULES, READS
    if action in Menu.GROUPS.get(name, {}).get('actions', {}):
        if name == 'flatcam_shapes':
            if action == 'steps' or changed is not None:
                return bool(changed)     # the steps can all be reads
            ops = [op for kind in Menu.SHAPE_OPS.get(action, {}).values() for op in kind]
            return not all(MenuRouter._is_read(op) for op in ops)
        name, action = Menu.GROUPS[name]['actions'][action], None   # None: undo and redo
    reading = set(READS) | {'flatcam_capture', 'flatcam_list_objects'} | set(COMPACT)
    reading |= {'flatcam_status', 'flatcam_help', 'flatcam_inspect'}
    for module in PROJECT_MODULES:
        permissions = getattr(module, 'PERMISSIONS', {})
        reading |= {tool for tool, category in permissions.items() if category in ('inspect', 'capture')}
    # they need only 'inspect' to start, but their steps change the project
    reading -= {'workflow_execute', 'workflow_resume', 'workflow_replay'}
    return name not in reading


def run_task(app, args, qt):
    """The body of one run, inside the Qt loop of FlatCAM. Writes args.result."""
    from appAutomation.Automation import PERMISSIONS
    from appMCP.Gerber import Client

    QtCore, QtWidgets = qt
    task = args.run
    folder = os.path.dirname(args.result)
    log_path = os.environ['FLATCAM_MCP_LOG']
    state = dict(dialogs=[], process=None, finished=False)

    def pump(done, seconds=60):
        end = time.monotonic() + seconds
        while not done():
            if time.monotonic() > end:
                raise RuntimeError('The application did not become ready.')
            QtWidgets.QApplication.processEvents()
            time.sleep(0.02)

    QtWidgets.QApplication.instance().setQuitOnLastWindowClosed(False)
    app.ui.show()
    for widget in QtWidgets.QApplication.topLevelWidgets():
        if type(widget).__name__ == 'WelcomeDialog':
            widget.close()

    base = os.path.join(folder, 'base.gbr')
    top = os.path.join(folder, 'top.gbr')
    holes = os.path.join(folder, 'holes.drl')
    for path, content in ((base, gerber_text(False)), (top, gerber_text(task == 7)), (holes, excellon_text())):
        with open(path, 'w', newline='\n') as stream:
            stream.write(content)
    app.f_handlers.open_gerber(top, outname='top')
    if task in WITH_HOLES:
        app.f_handlers.open_excellon(holes, outname='holes')
    pump(lambda: app.collection.get_by_name('top') is not None)
    names = {obj.obj_options['name'] for obj in app.collection.get_list()}
    copper = geometry_of(app.collection.get_by_name('top').solid_geometry)
    start = dict(names=names, top=copper, base=copper, gap=smallest_gap(copper))
    if task == 7:
        app.f_handlers.open_gerber(base, outname='without_track', plot=False)
        start['base'] = geometry_of(app.collection.get_by_name('without_track').solid_geometry)
        app.collection.set_all_inactive()
        app.collection.set_active('without_track')
        app.on_delete(force_deletion=True)
        pump(lambda: app.collection.get_by_name('without_track') is None)

    tool = app.automation_tool
    tool.run(toggle=False)
    combo = tool.ui.mcp_profile_combo
    # the panel has no entry for the menu tools yet
    if args.profile == 'menu' and combo.findData('menu') < 0:
        combo.addItem('Menu', 'menu')
    if combo.findData(args.profile) < 0:
        raise RuntimeError('The application has no MCP profile "%s".' % args.profile)
    combo.setCurrentIndex(combo.findData(args.profile))
    tool._mcp_port = 0  # a free port: another FlatCAM on this PC can hold the normal one
    tool.ui.mcp_button.click()
    server = tool.mcp
    if not server.listener.isListening():
        raise RuntimeError('The MCP server did not start.')
    runner = app.automation
    runner.permissions.update(dict.fromkeys(PERMISSIONS, False))
    runner.permissions.update(dict.fromkeys(ALLOWED, True))
    runner.mcp_profile = args.profile
    tool.refresh()
    probe = Client(app)
    list_chars = len(json.dumps(list(probe.tools.values()), separators=(',', ':')))
    probe.close()

    # the plot tasks of the load must end first; a tool call during them is refused
    settled = time.monotonic() + 2
    pump(lambda: time.monotonic() > settled and not app.projects.is_busy())

    if task == 11:
        app.collection.set_all_inactive()
        app.collection.set_active('top')
        app.on_editing_start()
        pump(lambda: app.grb_editor.history.ready())
    if task == 12:
        app.ui.hide()

    def answer_dialogs():
        for widget in QtWidgets.QApplication.topLevelWidgets():
            if not isinstance(widget, QtWidgets.QDialog) or not widget.isVisible() or state['finished']:
                continue
            if type(widget).__name__ == 'WelcomeDialog':
                widget.close()
                continue
            text = widget.text() if isinstance(widget, QtWidgets.QMessageBox) else widget.windowTitle()
            yes = (task == 10 and isinstance(widget, QtWidgets.QMessageBox) and 'holes' in text
                   and 'delet' in text.lower())
            button = widget.button(QtWidgets.QMessageBox.StandardButton.Yes if yes else
                                   QtWidgets.QMessageBox.StandardButton.No) \
                if isinstance(widget, QtWidgets.QMessageBox) else None
            state['dialogs'].append(dict(answer='yes' if yes else 'no', text=text[:300]))
            button.click() if button else widget.reject()

    dialogs = QtCore.QTimer(app.ui, interval=200)
    dialogs.timeout.connect(answer_dialogs)
    dialogs.start()

    url, token = server.streamable_url, server.token
    # for the controller, which also cleans the kept stream when this process does not reach its end
    with open(os.path.join(folder, 'token'), 'w', encoding='utf-8') as stream:
        stream.write(token)
    command, env = client_command(args, PROMPTS[task], folder, args.work, url, token)
    if task == 13:
        server.stop()

    out = open(args.stream, 'wb')
    errors = open(os.path.join(folder, 'client-errors.txt'), 'wb')
    manual = []
    if args.client == 'manual':
        print('\n--- Task %d ---\nPrompt: %s\nClient configuration (URL and token): %s\n'
              'Run the prompt in your client, then paste the final answer here and end with a line "."'
              % (task, PROMPTS[task], os.path.join(folder, 'client.json')), flush=True)

        def read_answer():
            for line in sys.stdin:
                if line.strip() == '.':
                    break
                manual.append(line)
            state['answered'] = True

        threading.Thread(target=read_answer, daemon=True).start()

    started = time.monotonic()
    if args.client != 'manual':
        state['process'] = subprocess.Popen(command, cwd=args.work, env=env, stdin=subprocess.DEVNULL,
                                            stdout=out, stderr=errors)

    def finish(timed_out):
        state['finished'] = True
        seconds = time.monotonic() - started
        try:
            kill_tree(state['process'])
            out.close()
            errors.close()
            if manual:
                with open(args.stream, 'w', encoding='utf-8') as stream:
                    stream.write(''.join(manual))
        finally:
            remove_token(args.stream, token)
        for _unused in range(20):
            QtWidgets.QApplication.processEvents()
            time.sleep(0.05)
        data = read_stream(args.stream)
        lines = []
        if os.path.exists(log_path):
            with open(log_path, encoding='utf-8') as stream:
                lines = [json.loads(line) for line in stream]
        other = data.get('other')
        passed, reason = evaluate(app, task, start, data['text'], lines, other or [])
        code = state['process'].returncode if state['process'] else 0
        if timed_out or data.get('end') == 'error_max_turns':
            passed, reason = False, 'limit reached (%s); %s' % ('time' if timed_out else 'turns', reason)
        with open(os.path.join(folder, 'client-errors.txt'), encoding='utf-8', errors='replace') as stream:
            stderr = stream.read().replace(token, '<token>')[-2000:]
        change = next((index for index, line in enumerate(lines, 1)
                       if line['ok'] and change_call(line['tool'], line.get('action'), line.get('changed'))), None)
        result = dict(
            task=task, passed=passed, reason=reason, seconds=round(seconds, 1), calls=len(lines),
            failed_calls=sum(not line['ok'] for line in lines), first_change_call=change,
            chars_in=sum(line['in_chars'] for line in lines), chars_out=sum(line['out_chars'] for line in lines),
            images=sum(line['images'] for line in lines), list_chars=list_chars,
            estimate_chars=list_chars * (len(lines) + 1), tokens_in=data.get('tokens_in'),
            tokens_out=data.get('tokens_out'), other_attempts=None if other is None else len(other),
            other_tools=other, stream_calls=data.get('stream_calls'), turns=data.get('turns'),
            end=data.get('end'), exit_code=code, models=data.get('models'), init=data.get('init'),
            hooks=data.get('hooks'), dialogs=state['dialogs'], log=[
                '%s%s%s' % (line['tool'], ' ' + line['action'] if line.get('action') else '',
                            '' if line['ok'] else ' !' + str(line['code'])) for line in lines],
            final_text=data['text'][:1500], stderr=stderr if code else '')
        with open(args.result, 'w', encoding='utf-8') as stream:
            json.dump(result, stream)

    def poll():
        if state['finished']:
            return
        timed_out = time.monotonic() - started > TIMEOUT
        done = state.get('answered') if args.client == 'manual' else state['process'].poll() is not None
        if done or (timed_out and args.client != 'manual'):
            try:
                finish(timed_out and not done)
            finally:
                leave(app)

    watch = QtCore.QTimer(app.ui, interval=200)

    def guarded_poll():
        try:
            poll()
        except Exception:
            traceback.print_exc()
            kill_tree(state['process'])
            leave(app)

    watch.timeout.connect(guarded_poll)
    watch.start()
    state['timers'] = dialogs, watch
    return state


def leave(app):
    """End this FlatCAM process without the questions of a normal exit."""
    tool = app.automation_tool
    if tool is not None and tool.mcp is not None:
        tool.mcp.stop()
    if app.pool is not None:
        app.pool.terminate()
        app.pool.join()
    sys.stdout.flush()
    os._exit(0)


def child(args):
    sys.path.insert(0, REPO)
    os.chdir(REPO)
    check_isolation()
    import runpy
    from PyQt6 import QtCore, QtWidgets
    sys.argv = [os.path.join(REPO, 'flatcam.py')]
    import appMain

    original = appMain.App.__init__
    keep = []

    def start(app):
        try:
            keep.append(run_task(app, args, (QtCore, QtWidgets)))
        except Exception:
            traceback.print_exc()
            os._exit(1)

    def init(app, *a, **kw):
        original(app, *a, **kw)
        QtCore.QTimer.singleShot(3000, lambda: start(app))

    appMain.App.__init__ = init
    runpy.run_path(os.path.join(REPO, 'flatcam.py'), run_name='__main__')


# ---------------------------------------------------------------------------------------------------------------------
# The controller
# ---------------------------------------------------------------------------------------------------------------------

def one_run(args, task, attempt, streams):
    folder = tempfile.mkdtemp(prefix='flatcam-check-')
    work = tempfile.mkdtemp(prefix='flatcam-check-work-')
    stream = os.path.join(streams, 'task%02d-run%d.jsonl' % (task, attempt))
    result = os.path.join(folder, 'result.json')
    settings = os.path.join(folder, 'settings')
    env = dict(os.environ, QT_QPA_PLATFORM='offscreen', FLATCAM_DATA_PATH=os.path.join(folder, 'data'),
               FLATCAM_INSTANCE_NAME='FlatCAM_EVO-check-%d-%d-%d' % (os.getpid(), task, attempt),
               FLATCAM_TEST_SETTINGS_DIR=settings, PYTHONPATH=os.path.join(REPO, 'tests', 'child_site'),
               FLATCAM_MCP_LOG=os.path.join(folder, 'calls.jsonl'))
    os.makedirs(env['FLATCAM_DATA_PATH'])
    os.makedirs(settings)
    command = [sys.executable, os.path.abspath(__file__), '--run', str(task), '--profile', args.profile,
               '--client', args.client, '--result', result, '--stream', stream, '--work', work, '--out', args.out]
    if args.bridge:
        command.append('--bridge')
    for name in ('model', 'command'):
        if getattr(args, name):
            command += ['--' + name, getattr(args, name)]
    process = None
    end_job = lambda: None
    output = os.path.join(folder, 'flatcam.txt')
    try:
        with open(output, 'wb') as log:
            manual = args.client == 'manual'
            process = subprocess.Popen(command, env=env, cwd=REPO, start_new_session=os.name != 'nt',
                                       stdout=None if manual else log, stderr=log)
            end_job = kill_with_job(process)
            process.wait(timeout=None if manual else TIMEOUT + 120)
        with open(result, encoding='utf-8') as handle:
            data = json.load(handle)
    except (subprocess.TimeoutExpired, OSError, ValueError) as error:
        with open(output, encoding='utf-8', errors='replace') as handle:
            tail = handle.read()[-3000:]
        raise RuntimeError('Task %d: no result (%s)\n%s' % (task, type(error).__name__, tail))
    finally:
        kill_tree(process)
        end_job()
        kept = os.path.join(folder, 'token')
        if os.path.exists(kept):
            with open(kept, encoding='utf-8') as handle:
                remove_token(stream, handle.read())
        remove_folder(folder)
        remove_folder(work)
    data.update(attempt=attempt, stream=stream)
    return data


def remove_folder(path):
    """FlatCAM makes its factory defaults file read-only, which stops a plain removal on Windows."""
    for root, _folders, files in os.walk(path):
        for name in files:
            os.chmod(os.path.join(root, name), stat.S_IREAD | stat.S_IWRITE)
    shutil.rmtree(path, ignore_errors=True)


def total(runs, tasks):
    def add(key):
        values = [run[key] for run in runs if run[key] is not None]
        return round(sum(values), 1) if values else None

    keys = ('seconds', 'calls', 'failed_calls', 'chars_in', 'chars_out', 'images', 'estimate_chars', 'tokens_in',
            'tokens_out', 'other_attempts')
    summary = {key: add(key) for key in keys}
    summary.update(tasks=len(tasks), runs=len(runs),
                   first_run_success=sum(task['first_run'] for task in tasks.values()),
                   completed=sum(task['completed'] for task in tasks.values()))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--profile', choices=('full', 'menu', 'compact'), default='full')
    parser.add_argument('--client', default='claude', help='claude, opencode, codex, manual or a name for --command')
    parser.add_argument('--model', default='')
    parser.add_argument('--bridge', action='store_true', help='claude starts "flatcam.py --mcp" (stdio), no URL')
    parser.add_argument('--command', help='template with {prompt}, {config}, {model} and {url}')
    parser.add_argument('--out', required=True)
    parser.add_argument('--tasks', default=','.join(map(str, PROMPTS)), help='task numbers, comma separated')
    parser.add_argument('--once', action='store_true', help='no repeat of a failed task')
    # used by the script itself, for the FlatCAM process of one run
    parser.add_argument('--run', type=int, help=argparse.SUPPRESS)
    for name in ('result', 'stream', 'work'):
        parser.add_argument('--' + name, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.run:
        return child(args)
    if not args.command:
        if args.client not in ('claude', 'opencode', 'codex', 'manual'):
            parser.error('This client needs --command.')
        if args.client != 'manual' and not args.model:
            parser.error('--model is required for this client.')
    if args.bridge and (args.command or args.client != 'claude'):
        parser.error('--bridge is prepared only for the claude client.')

    numbers = [int(number) for number in args.tasks.split(',')]
    args.out = os.path.abspath(args.out)
    streams = os.path.splitext(args.out)[0] + '-streams'
    os.makedirs(streams, exist_ok=True)
    head = subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], cwd=REPO, capture_output=True,
                          text=True).stdout.strip()
    report = dict(date=datetime.date.today().isoformat(), head=head, profile=args.profile, client=args.client,
                  model=args.model, bridge=args.bridge, runs=[], tasks={})
    for task in numbers:
        passed = []
        for attempt in (1, 2, 3):
            run = one_run(args, task, attempt, streams)
            report['runs'].append(run)
            passed.append(run['passed'])
            print('task %2d run %d: %s | %s | calls %d, %.0f s' % (
                task, attempt, 'PASS' if run['passed'] else 'FAIL', run['reason'], run['calls'], run['seconds']),
                flush=True)
            if args.once or (attempt == 1 and run['passed']):
                break
        report['tasks'][str(task)] = dict(first_run=passed[0],
                                          completed=passed[0] if len(passed) == 1 else sum(passed) >= 2)
        report['total'] = total(report['runs'], report['tasks'])
        with open(args.out, 'w', encoding='utf-8') as handle:
            json.dump(report, handle, indent=1)
    print(json.dumps(report['total']))


if __name__ == '__main__':
    main()
