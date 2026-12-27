"""Locally approved, typed operations of the configured native sender.

No transport, raw command, console or macro API is exposed here. Native handlers
retain responsibility for controller checks and asynchronous operation ownership.
"""

import builtins
from copy import deepcopy
import gettext
from math import isfinite
import time

from appGUI.MachineQuestion import ask_beside_stop
from appMCP import Approvals

if '_' not in builtins.__dict__:
    _ = gettext.gettext


TOOLS = {}
PERMISSIONS = {}
_DIRECTIONS = ('xplus', 'xminus', 'yplus', 'yminus', 'zplus', 'zminus')


def _tool(action, description, **fields):
    name = 'flatcam_machine_' + action
    TOOLS[name] = dict(
        name=name, description=description,
        inputSchema=dict(type='object', properties=fields, required=list(fields), additionalProperties=False))
    PERMISSIONS[name] = 'machine'


_tool('connect', 'Request the locally configured sender connection after local approval. No endpoint overrides.')
_tool('disconnect', 'Disconnect the idle native sender.')
_tool('start', 'Start the explicitly named, locally selected CNC job after profile checking and local approval. '
      'Native sender checks and dialogs still apply. Auto-probing is not exposed.',
      job=dict(type='string', minLength=1))
_tool('hold', 'Request immediate native feed hold without an approval dialog. Not a physical emergency stop.')
_tool('stop', 'Request immediate native Stop without an approval dialog. Not a physical emergency stop.')
_tool('resume', 'Resume through the native sender safety checks after local approval.')
_tool('jog', 'Request one incremental XYZ jog, at most 10 mm, at the locally configured feed after local approval.',
      direction=dict(type='string', enum=list(_DIRECTIONS)),
      step_mm=dict(type='number', exclusiveMinimum=0, maximum=10))
_tool('spindle', 'Switch spindle on at the locally configured RPM, after local approval, or off. While a job runs '
      'or is on hold, off needs local approval too.',
      enabled=dict(type='boolean'))


def _error(code, message):
    return dict(status='error', code=code, message=message)


def _number(value):
    return type(value) in (int, float) and isfinite(value)


def _checked_job(job, text):
    from appObjects.CNCJobObject import _profile_gate

    gate = _profile_gate(job, text)
    if not gate.ok or gate.ask_source or gate.result is None:
        raise ValueError(gate.error or gate.source_note or 'A checked machine profile is required for Start.')
    return deepcopy(gate)


def _permission(client, action):
    client.require('inspect')
    client.require('machine')
    app = client.app
    # a stop or a hold only makes the machine safer: it does not wait for a transaction or an editor
    if app.automation is not client.runner or action not in ('hold', 'stop') and (
            client.runner.session is not None or client.session is not None or app.call_source != 'app'
            or (client.workflow is not None and getattr(client.workflow, 'state', 'running') == 'running')):
        raise PermissionError('Machine actions are unavailable in workflows, transactions or editors.')


def _connection(sender):
    ui = sender.ui
    # Read the same locally configured fields as on_grbl_connect; never write them.
    return dict(controller=ui.controller_combo.currentData(), transport=ui.connection_combo.currentData(),
                port=ui.com_list_combo.currentText(), baud=ui.baudrates_list_combo.currentText(),
                host=ui.network_host_entry.get_value(), network_port=ui.network_port_entry.get_value())


def _eligible(sender, action, args):
    rule = 'connect' if action == 'disconnect' else action
    if action == 'spindle':
        rule = 'spindle' if args['enabled'] else 'spindle_off'
    reason = sender.action_allowed(rule)
    if reason is not None:
        raise ValueError(str(reason))
    cache = vars(sender)
    if action in ('connect', 'disconnect'):
        if (sender.grbl._grbl_op is not None or sender.grbl._grbl_close_pending
                or (sender.grbl._grbl_connect_attempt is not None and not sender.grbl._grbl_connected)
                or cache.get('_continuous_jog') is not None
                or cache.get('_connect_dialog_open')
                or (cache.get('_reconnect_timer') is not None and cache['_reconnect_timer'].isActive())):
            raise ValueError('Wait for the sender connection or operation to finish.')
        connected = sender.grbl.grbl_ser_port is not None
        if connected != (action == 'disconnect'):
            raise ValueError('Connection state does not match the requested action.')
    if action not in ('connect', 'disconnect', 'hold', 'stop'):
        stamp = sender.grbl._controller_state_time
        if (not sender.grbl._grbl_connected or not _number(stamp)
                or not 0 <= time.monotonic() - stamp <= 3):
            raise ValueError('A fresh connected controller state is required.')
    if action == 'jog':
        if sender.units not in ('MM', 'IN') or sender.app.app_units != sender.units:
            raise ValueError('Sender and application units must agree.')
        feed = sender.ui.jog_fr_entry.get_value()
        if not _number(feed) or feed <= 0:
            raise ValueError('Configure a positive finite jog feed locally.')
    if action == 'spindle' and args['enabled']:
        rpm = sender.ui.spindle_rpm_entry.get_value()
        if type(rpm) is not int or rpm <= 0:
            raise ValueError('Configure a positive integer spindle RPM locally.')


def _snapshot(client, sender, action, args):
    cache = vars(sender)
    # Keep identities separately: deepcopy must not replace ports, operations or jobs.
    identities = (sender, sender.grbl.grbl_ser_port, sender.grbl._grbl_op, cache.get('_tool_pause'),
                  sender.grbl._grbl_connect_attempt)
    values = dict(connection=_connection(sender), situation=sender._machine_situation(),
                  state=sender.grbl._controller_state, substate=cache.get('_hold_substate'),
                  seq=sender.grbl._start_seq, safety=sender.grbl._grbl_safety_generation,
                  connected=sender.grbl._grbl_connected, units=sender.units,
                  job_name=cache.get('job_target_name'), spindle=cache.get('_spindle_on'))
    port = sender.grbl.grbl_ser_port
    values['connected_target'] = getattr(port, 'port', None)
    if action == 'jog':
        values['feed'] = sender.ui.jog_fr_entry.get_value()
        scale = 25.4 if sender.units == 'IN' else 1
        values['decimals'] = client.app.decimals
        values['step'] = float('%.*f' % (client.app.decimals, args['step_mm'] / scale))
        if not 0 < values['step'] * scale <= 10:
            raise ValueError('The rounded native jog must be positive and no more than 10 mm.')
    if action == 'spindle':
        values['rpm'] = sender.ui.spindle_rpm_entry.get_value()
    if action == 'start':
        job = client.app.collection.get_by_name(args['job'])
        if (job is None or job.kind != 'cncjob' or job.obj_options['name'] != args['job']
                or sender._target() is not job):
            raise ValueError('The named CNC job must be selected locally in the sender.')
        inputs = sender._start_inputs(None)
        if inputs is None or inputs.target is not job or not inputs.source.strip():
            raise ValueError('No supported native sender job is ready.')
        if inputs.autolevel:
            raise ValueError('Auto-probing is not a machine Start action. Prepare the job locally first.')
        values['inputs'] = {key: value for key, value in vars(inputs).items() if key not in ('target', 'op')}
        values['check'] = _checked_job(job, inputs.source)
        identities += (job,)
    return identities, deepcopy(values)


class _ResumeApproval:
    """
    The guard of a Resume, as the one of the web pendant: the sender asks it before the question about the plate,
    after it and at the write. No age limit: a slow preparation with no change is still approved.
    """

    def __init__(self, client, sender):
        self.client, self.sender = client, sender
        self.approved = self._session()
        self.refused = None

    def _session(self):
        grbl = self.sender.grbl
        return grbl.grbl_ser_port, grbl._grbl_safety_generation, grbl._start_seq, self.sender.units

    def __call__(self, aged=True):
        """:return: None, or why nothing may be written. Also called in a worker: no widget is read."""
        try:
            _permission(self.client, 'resume')
            if self.client.app.grbl_sender_tool is not self.sender or self._session() != self.approved:
                raise PermissionError('The machine session changed.')
        except PermissionError as exc:
            if self.refused is None:
                self.refused = str(exc)
                self.client.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_('Automation Resume refused'), exc))
            return str(exc)
        return None


class _SpindleApproval:
    """GUI validation plus a widget-free guard for the last asynchronous write."""

    def __init__(self, client, sender, args):
        self.client, self.sender, self.args = client, sender, args
        self.approved = _snapshot(client, sender, 'spindle', args)
        self.rpm_generation = vars(sender).get('_spindle_approval_generation', 0)
        self.readiness = self._readiness()
        self.plate_on_board = getattr(sender, '_plate_on_board', None)

    def _readiness(self):
        # Cached Python state only. The native operation identity is checked by _grbl_transact;
        # reserving that operation is expected, but Hold and other interruptions are not.
        sender, grbl = self.sender, self.sender.grbl
        state, op = grbl._controller_state, grbl._grbl_op
        if state == 'Idle' and op is not None and op.name == 'stream':
            state = 'Run'   # a running job reports Idle in a dwell and between 2 blocks
        native = (state,) + tuple(getattr(grbl, key, None) for key in (
            '_grbl_motion_blocked', '_grbl_identity_pending', '_grbl_close_pending',
            '_grbl_reset_pending', '_grbl_recovery', '_grbl_mpg_owned', '_grbl_sd_owned'))
        local = tuple(getattr(sender, key, None) for key in (
            '_grbl_brake_request', '_grbl_stop_phase', '_hold_requested', '_hold_requested_time', '_hold_substate',
            '_toolchange_session_id', '_toolchange_request_id', '_position_generation'))
        return native, local

    def __call__(self):
        _permission(self.client, 'spindle')
        if self.client.app.grbl_sender_tool is not self.sender:
            return False
        _eligible(self.sender, 'spindle', self.args)
        current = _snapshot(self.client, self.sender, 'spindle', self.args)
        valid = (all(a is b for a, b in zip(self.approved[0], current[0]))
                 and self.approved[1] == current[1] and self._readiness() == self.readiness)
        if valid:
            # The plate question can legitimately clear plate_on_board. Bind the final dispatch
            # state only after that question; no worker is allowed to refresh this approval.
            self.plate_on_board = getattr(self.sender, '_plate_on_board', None)
        return valid

    def transaction_guard(self):
        # Called under the native operation lock, possibly in a worker. Never inspect Qt here.
        try:
            _permission(self.client, 'spindle')
        except PermissionError as exc:
            return str(exc)
        sender, grbl = self.sender, self.sender.grbl
        identities, values = self.approved
        stamp = grbl._controller_state_time
        if (self.client.app.grbl_sender_tool is not sender
                or grbl.grbl_ser_port is not identities[1]
                or vars(sender).get('_tool_pause') is not identities[3]
                or grbl._grbl_connect_attempt is not identities[4]
                or grbl._grbl_safety_generation != values['safety']
                or grbl._start_seq != values['seq']
                or grbl._grbl_connected != values['connected']
                or sender.units != values['units']
                or vars(sender).get('_spindle_approval_generation', 0) != self.rpm_generation
                or self._readiness() != self.readiness
                or getattr(sender, '_plate_on_board', None) != self.plate_on_board
                or not _number(stamp) or not 0 <= time.monotonic() - stamp <= 3):
            return 'Spindle approval expired. Request again.'
        return None


def dispatch(client, name, args):
    try:
        schema = TOOLS.get(name, {}).get('inputSchema')
        if (schema is None or not isinstance(args, dict)
                or set(args) != set(schema['required'])):
            return _error('invalid_arguments', 'Unknown tool, missing or unexpected arguments.')
        args = deepcopy(args)  # approval binds values even if a nested event loop mutates the caller's dict
        action = name[len('flatcam_machine_'):]
        if action == 'start' and (not isinstance(args['job'], str) or not args['job']):
            return _error('invalid_arguments', 'Supply one exact CNC job name.')
        if action == 'jog' and (args['direction'] not in _DIRECTIONS or not _number(args['step_mm'])
                                or not 0 < args['step_mm'] <= 10):
            return _error('invalid_arguments', 'Supply an XYZ direction and a positive step of at most 10 mm.')
        if action == 'spindle' and type(args['enabled']) is not bool:
            return _error('invalid_arguments', 'enabled must be a boolean.')
        _permission(client, action)
        sender = client.app.grbl_sender_tool
        if sender is None:
            return _error('sender_unavailable', 'The native sender is not available.')
        _eligible(sender, action, args)
        if Approvals.asks(client, name, args):
            before = _snapshot(client, sender, action, args)
            details = before[1]
            prompt = ('Machine action: %s\nValues: %r\nConfigured target: %r\n'
                      'Connected endpoint: %r; connection session: %s\nState: %s / %s\nJob: %s\n' % (
                          action, args, details['connection'], details['connected_target'], details['seq'],
                          details['situation'], details['state'],
                          args.get('job', details['job_name'])))
            if action == 'jog':
                prompt += 'Native increment: %g %s; feed: %g %s/min\n' % (
                    details['step'], details['units'], details['feed'], details['units'])
            stops_spindle = action == 'spindle' and not args['enabled']
            if stops_spindle:
                prompt += 'A job runs on the machine: if the spindle stops in the material, the tool can break.\n'
            elif action == 'spindle':
                prompt += 'Configured RPM: %s\n' % details['rpm']
            prompt += 'Approve this action only? Native safety checks still apply.'
            prompt = prompt.replace('<', r'\x3c')
            if not (ask_beside_stop(client.app.ui, 'FlatCAM Automation', prompt) if stops_spindle
                    else client.app.automation_tool._confirm_dialog(prompt)):
                return _error('cancelled', 'Machine action declined.')
            _permission(client, action)
            if client.app.grbl_sender_tool is not sender:
                return _error('stale_approval', 'The sender changed during approval.')
            _eligible(sender, action, args)
            after = _snapshot(client, sender, action, args)
            if (len(before[0]) != len(after[0]) or any(a is not b for a, b in zip(before[0], after[0]))
                    or before[1] != after[1]):
                return _error('stale_approval', 'Machine target, state, job or settings changed. Request again.')
        # Never toggle Start/Hold; call the specific native handler requested.
        if action in ('connect', 'disconnect'):
            result = sender.on_grbl_connect()
        elif action == 'start':
            result = sender.on_start()
        elif action == 'hold':
            result = sender._on_hold_button()
        elif action == 'stop':
            result = sender.on_stream_stop()
        elif action == 'resume':
            approval = _ResumeApproval(client, sender)
            result = sender._on_resume_button(pendant_guard=approval)
            if result is False and approval.refused:
                return _error('stale_approval', approval.refused)
        elif action == 'jog':
            result = sender.on_grbl_jog(direction=args['direction'], step=before[1]['step'])
        else:
            approval_valid = _SpindleApproval(client, sender, args)
            result = sender.on_spindle_button(args['enabled'], approval_valid=approval_valid)
        if result is False:
            message = 'The native sender rejected the action.'
            if action in ('hold', 'stop') and sender.stop_not_sent:
                message += ' The machine can still move: use its emergency stop.'
            return _error('sender_rejected', message)
        return dict(status='ok', action=action, requested=True, completed=False)
    except PermissionError as exc:
        return _error('permission_denied', str(exc))
    except Exception as exc:
        return _error('machine_rejected', str(exc))
