"""Client-local sequences of existing, permission-checked project operations."""

from concurrent.futures import Future
from copy import deepcopy


STEP = dict(type='object', required=['name'], additionalProperties=False,
            properties=dict(name=dict(type='string', minLength=1), arguments=dict(type='object')))
STEPS = dict(type='array', minItems=1, maxItems=100, items=STEP)
PAUSE = dict(type='integer', minimum=1, maximum=100)


def _tool(name, description, **properties):
    return dict(name=name, description=description, inputSchema=dict(
        type='object', properties=properties, required=['steps'] if 'steps' in properties else [],
        additionalProperties=False))


TOOLS = {tool['name']: tool for tool in (
    _tool('workflow_validate', 'Check project tool availability and argument schemas without executing.', steps=STEPS),
    _tool('workflow_execute', 'Run ordered project calls, stop on error. Earlier changes remain. '
          'Use pause_after to review between groups. No nested workflows or editor sessions.', steps=STEPS,
          pause_after=PAUSE),
    _tool('workflow_resume', 'Continue the paused workflow in the same project.', pause_after=PAUSE),
    _tool('workflow_status', 'Get state, completed count and failed step for this connection.'),
    _tool('workflow_results', 'Read compact summaries of completed steps for this connection.'),
    _tool('workflow_cancel', 'Cancel the remaining steps of a paused workflow.'),
    _tool('workflow_replay', 'Repeat the last completed workflow in the same project.', pause_after=PAUSE),
)}
PERMISSIONS = dict.fromkeys(TOOLS, 'inspect')


class Prepared(dict):
    """
    The native arguments of a menu step, with the step as the client sent it. The run prepares it again if the
    project has other units then; units None: it always does. A client cannot send one.
    """

    def __init__(self, arguments, sent, units):
        super().__init__(arguments)
        self.sent, self.units = sent, units


def _active(client):
    return getattr(getattr(client.app, 'projects', None), 'active', None)


def _validate(client, steps):
    from appMCP.Gerber import BEGIN, ArgumentError, explain_parameter
    from appMCP import Machine

    catalog = client.catalog()
    for index, step in enumerate(steps):
        name = step['name']
        if (name in TOOLS or name in BEGIN or name in Machine.TOOLS
                or name in ('flatcam_edit_gcode_copy', 'flatcam_capture')):
            raise ValueError('Step %d: unavailable project operation %s.' % (index, name))
        if name not in catalog:
            reason = client.unavailable(name)
            raise type(reason)('Step %d: %s' % (index, reason))
        arguments = step.get('arguments', {})
        # a step that only the run can prepare gets its arguments, and their checks, then
        if isinstance(arguments, Prepared) and arguments.units is None:
            continue
        problem = explain_parameter(arguments, catalog[name]['inputSchema'])
        if problem:
            raise ArgumentError('Step %d: %s' % (index, problem))


class Workflow:
    def __init__(self, client, steps):
        self.steps = deepcopy(steps)
        self.project = _active(client)
        self.state = 'paused'
        self.completed = 0
        self.results = []
        self.pending = None
        self.failure = None

    def report(self):
        result = dict(status='ok', state=self.state, completed=self.completed, count=len(self.steps))
        if self.failure:
            result.update(self.failure)
        return result

    def cancel(self):
        self.state = 'cancelled'
        if isinstance(self.pending, Future):
            self.pending.cancel()
        self.pending = None

    def start(self, client, pause_after):
        if self.project is not _active(client):
            raise ValueError('The active project changed.')
        _validate(client, self.steps[self.completed:])
        self.stop_at = self.completed + pause_after
        self.state = 'running'
        return self.advance(client)

    def advance(self, client):
        step = self.steps[self.completed]
        try:
            client.require('inspect')
            if isinstance(self.pending, Future):
                if not self.pending.done():
                    return None
                result = self.pending.result()
            elif self.pending:
                result = client.operation_progress()
            else:
                if self.project is not _active(client):
                    raise ValueError('The active project changed.')
                _validate(client, [step])
                arguments = deepcopy(step.get('arguments', {}))
                if isinstance(arguments, Prepared):
                    from appMCP.MenuRouter import _project_units, prepare_step
                    if arguments.units != _project_units(client):
                        arguments = prepare_step(client, **arguments.sent)
                    else:
                        arguments = dict(arguments)
                result = client._call(step['name'], arguments)
            if result is None or isinstance(result, Future):
                self.pending = result if result is not None else True
                return None
            self.pending = None
            if result.get('status') == 'error':
                self.failure = result.copy()
                if 'completed' in self.failure:
                    self.failure['completed_objects'] = self.failure.pop('completed')
        except Exception as exc:
            from appMCP.Gerber import ArgumentError, UserEditing

            if isinstance(exc, PermissionError):
                code = 'permission_denied'
            else:
                code = exc.code if isinstance(exc, (ArgumentError, UserEditing)) else 'operation_failed'
            self.failure = dict(status='error', code=code, message=str(exc))
        if self.failure:
            self.state = 'failed'
            self.failure.update(failed_step=self.completed, tool=step['name'])
        else:
            summary = dict(tool=step['name'])
            for key in ('name', 'output', 'source', 'line_count', 'count', 'units', 'revision', 'state',
                        'check', 'violation_count'):
                value = result.get(key)
                if isinstance(value, (str, int, float)):
                    summary[key] = value
            # the names of the new objects; an import gives them for each file
            created = result.get('created') or [o['name'] for item in result.get('completed', ())
                                                if isinstance(item, dict) for o in item.get('objects', ())]
            if created:
                summary['created'] = list(created)
            self.results.append(summary)
            self.completed += 1
            self.project = _active(client)
            if self.completed == len(self.steps):
                self.state = 'completed'
            elif self.completed == self.stop_at:
                self.state = 'paused'
            else:
                # The server timer resumes the next step on a later GUI turn.
                return None
        return self.report()


def dispatch(client, name, args):
    workflow = client.workflow
    if name == 'workflow_validate':
        _validate(client, args['steps'])
        return dict(status='ok', count=len(args['steps']))
    if name == 'workflow_status':
        return workflow.report() if workflow else dict(status='ok', state='idle', completed=0)
    if name == 'workflow_results':
        return dict(status='ok', results=workflow.results if workflow else [])
    if name == 'workflow_execute':
        if workflow and workflow.state in ('paused', 'running'):
            raise ValueError('Finish or cancel the current workflow first.')
        _validate(client, args['steps'])
        client.workflow = workflow = Workflow(client, args['steps'])
    elif name == 'workflow_replay':
        if not workflow or workflow.state != 'completed' or workflow.project is not _active(client):
            raise ValueError('No completed workflow in the active project.')
        client.workflow = workflow = Workflow(client, workflow.steps)
    elif not workflow or workflow.state != 'paused':
        raise ValueError('No paused workflow.')
    elif name == 'workflow_cancel':
        workflow.cancel()
        return workflow.report()
    return workflow.start(client, args.get('pause_after', 100))
