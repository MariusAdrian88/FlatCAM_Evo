import json

import pytest
from shapely import LineString, Point

from test_automation import real_app


@pytest.mark.parametrize('kind', ['geometry', 'excellon'])
def test_generate_and_inspect_job(real_app, kind, monkeypatch, tmp_path):
    from appCommon.machine_profile.profile import MachineProfile, save_profile
    from appMCP import Files, Gcode
    from appMCP.Gerber import Client

    app = real_app
    client = Client(app)
    monkeypatch.setattr(client.runner, 'permissions', dict(inspect=True, create=True, save_file=True))
    monkeypatch.setitem(app.options, 'global_machine_profile', 'None')
    name = 'mcp_' + kind
    if kind == 'geometry':
        app.app_obj.new_geometry_object(name)
        obj = app.collection.get_by_name(name)
        obj.tools[1]['solid_geometry'] = [LineString([(1, 1), (4, 5)])]
    else:
        def initialize(obj, app_obj):
            obj.tools = {1: dict(tooldia=0.8, drills=[Point(2, 3)], slots=[], solid_geometry=[])}
            obj.create_geometry()

        app.app_obj.new_object(kind, name, initialize, plot=False)

    def call(tool, **args):
        result = Gcode.dispatch(client, 'flatcam_' + tool, args)
        json.dumps(result, allow_nan=False)
        return result

    generated = call('generate_gcode', names=[name])
    assert generated['status'] == 'ok', generated
    target = dict(names=[generated['name']])
    info = call('inspect_gcode', **target)
    assert info['line_count'] > 2 and info['units']
    section = call('gcode_section', **target, start=2, count=2)
    assert len(section['lines']) == 2
    assert call('gcode_section', **target, count=501)['status'] == 'error'
    assert call('check_gcode', **target)['check'] == 'not_checked'
    assert call('machine_status')['cached'] is True
    path = tmp_path / (name + '.nc')
    monkeypatch.setattr(Files, '_confirm', lambda *args: False)
    assert call('export_gcode', **target, path=str(path))['status'] == 'error'
    assert not path.exists()

    def revoke(*args):
        client.runner.permissions['save_file'] = False
        return True

    monkeypatch.setattr(Files, '_confirm', revoke)
    assert call('export_gcode', **target, path=str(path))['status'] == 'error'
    assert not path.exists()
    client.runner.permissions['save_file'] = True
    monkeypatch.setattr(Files, '_confirm', lambda *args: True)
    assert call('export_gcode', **target, path=str(path))['status'] == 'ok'
    assert path.read_text(encoding='utf-8').splitlines()[1:3] == section['lines']
    assert call('export_gcode', **target, path=str(path))['status'] == 'error'

    # a check that did not run says why
    assert 'No machine profile' in call('check_gcode', **target)['note']
    folder = str(tmp_path / 'profiles')
    save_profile(MachineProfile(name='small', bed_x=2.0, bed_y=2.0, z_travel=2.0), folder)
    monkeypatch.setitem(app.options, 'global_machine_profiles_folder', folder)
    monkeypatch.setitem(app.options, 'global_machine_profile', 'gone')
    assert '"gone" was not found' in call('check_gcode', **target)['note']
    assert '"gone" was not found' in call('check_gcode', **target)['note']

    monkeypatch.setitem(app.options, 'global_machine_profile', 'small')
    job = app.collection.get_by_name(generated['name'])
    job.source_file = 'G21\nG90\n' + ''.join('G1 X100 Y%d F100\n' % line for line in range(150)) + 'M30\n'
    job.edited_source_file = True
    plain = call('check_gcode', **target)
    total = plain['violation_count']
    assert total >= 150 and len(plain['violations']) == 100
    assert 'next_offset' not in plain and 'assumption_count' not in plain
    pages = [call('check_gcode', **target, offset=0)]
    while 'next_offset' in pages[-1] and len(pages) < 10:
        pages.append(call('check_gcode', **target, offset=pages[-1]['next_offset']))
    found = [violation for page in pages for violation in page['violations']]
    assert pages[0]['violations'] == plain['violations'] and len(found) == total
    assert {violation['line'] for violation in found} >= set(range(3, 153))
    assert sum((page['assumptions'] for page in pages), []) == plain['assumptions']
    assert pages[0]['assumption_count'] == len(plain['assumptions'])
    assert call('check_gcode', **target, limit=101)['status'] == 'error'


def machine_client():
    """Only Python fakes: no native transport or controller is instantiated."""
    import time
    from types import SimpleNamespace

    def field(value):
        return SimpleNamespace(get_value=lambda: value, currentText=lambda: str(value), currentData=lambda: value)

    job = SimpleNamespace(kind='cncjob', obj_options=dict(name='checked'), source_file='G21\nG1 X1 F100')
    calls = []
    sender = SimpleNamespace(
        grbl=SimpleNamespace(
            _grbl_connected=True, grbl_ser_port=object(), _grbl_connect_attempt=object(), _grbl_op=None, _start_seq=1,
            _grbl_safety_generation=1, _controller_state='Idle', _controller_state_time=time.monotonic(),
            _grbl_close_pending=False),
        units='MM', _target=lambda: job, _job_text=lambda target: target.source_file,
        action_allowed=lambda action: None, _machine_situation=lambda: 'idle',
        _start_inputs=lambda op: SimpleNamespace(
            target=job, op=op, source=job.source_file, autolevel=False, options=dict(start=1)),
        ui=SimpleNamespace(
            controller_combo=field('virtual_grbl'), connection_combo=field('serial'),
            com_list_combo=field('COM9'), baudrates_list_combo=field(115200),
            network_host_entry=field('localhost'), network_port_entry=field(23),
            jog_fr_entry=field(100), spindle_rpm_entry=field(1000)))
    for method in ('on_grbl_connect', 'on_start', '_on_hold_button', 'on_stream_stop',
                   '_on_resume_button', 'on_grbl_jog', 'on_spindle_button'):
        setattr(sender, method, lambda *args, _method=method, **kwargs: calls.append((_method, args, kwargs)))
    runner = SimpleNamespace(permissions=dict(machine=True, inspect=True), session=None)
    app = SimpleNamespace(
        grbl_sender_tool=sender, automation=runner, call_source='app', app_units='MM', decimals=4,
        collection=SimpleNamespace(get_by_name=lambda name: job if name == 'checked' else None),
        automation_tool=SimpleNamespace(_confirm_dialog=lambda text: True), ui=None)
    sender.app = app
    client = SimpleNamespace(app=app, runner=runner, closed=False, workflow=None, session=None)

    def require(permission):
        if client.closed or not runner.permissions.get(permission):
            raise PermissionError(permission)

    client.require = require
    return client, sender, job, calls


def test_machine_connection_reports_native_refusal(subtests):
    from types import SimpleNamespace

    from appMCP import Machine
    from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender

    for situation in ('held', 'idle', 'disconnected'):
        with subtests.test(situation):
            client, sender, job, calls = machine_client()
            sender._connect_dialog_open = sender._reconnect_ticking = False
            sender._reconnect_stop = lambda: False
            sender._continuous_jog = None
            sender._stream_job = None
            sender._spindle_unknown = False
            sender._stop_tried = (None, 0.0)     # no Stop or Reset before this Disconnect
            sender._controller_silent = lambda: ToolGCodeSender._controller_silent(sender)
            sender._grbl_stop_phase = sender.grbl._grbl_reset_pending = sender.grbl._grbl_stream_dirty = False
            sender.grbl._controller_state = 'Hold' if situation == 'held' else 'Idle'
            action = 'disconnect'
            if situation == 'disconnected':
                action = 'connect'
                sender.grbl._grbl_connected = False
                sender.grbl.grbl_ser_port = sender.grbl._grbl_connect_attempt = None
                sender._simulation = object()
            sender._spindle_on = situation == 'idle'
            sender._machine_situation = lambda: situation
            sender.app.inform = SimpleNamespace(emit=lambda text: None)
            sender.on_grbl_connect = lambda: ToolGCodeSender.on_grbl_connect(sender)
            assert Machine.dispatch(client, 'flatcam_machine_' + action, {})['code'] == 'sender_rejected'


def test_machine_approved_native_actions(monkeypatch, subtests):
    from appMCP import Machine

    monkeypatch.setattr(Machine, '_checked_job', lambda job, text: ('checked', text))
    cases = [
        ('connect', {}, 'on_grbl_connect'), ('disconnect', {}, 'on_grbl_connect'),
        ('start', dict(job='checked'), 'on_start'), ('hold', {}, '_on_hold_button'),
        ('stop', {}, 'on_stream_stop'), ('resume', {}, '_on_resume_button'),
        ('jog', dict(direction='xplus', step_mm=2), 'on_grbl_jog'),
        ('spindle', dict(enabled=True), 'on_spindle_button'),
        ('spindle', dict(enabled=False), 'on_spindle_button'),
    ]
    for action, args, method in cases:
        with subtests.test(action + str(args)):
            client, sender, job, calls = machine_client()
            if action == 'connect':
                sender.grbl._grbl_connected, sender.grbl.grbl_ser_port = False, None
                sender.grbl._grbl_connect_attempt = None
            prompts = []
            client.app.automation_tool._confirm_dialog = lambda text: prompts.append(text) or True
            result = Machine.dispatch(client, 'flatcam_machine_' + action, args)
            assert result['status'] == 'ok', result
            assert len(calls) == 1 and calls[0][0] == method
            assert bool(prompts) == (action not in ('hold', 'stop', 'disconnect') and args != dict(enabled=False))
            if action == 'jog':
                assert calls[0][2] == dict(direction='xplus', step=2)
            if prompts:
                assert action in prompts[0] and 'virtual_grbl' in prompts[0]

    # spindle off asks while a job runs, also on hold; a refusal changes nothing
    for situation in ('stream', 'stream_hold', 'stream_step', 'held', 'tool_pause', 'idle', 'alarm', 'needs_reset'):
        with subtests.test('spindle off: ' + situation):
            client, sender, job, calls = machine_client()
            sender._machine_situation = lambda: situation
            client.app.automation_tool._confirm_dialog = lambda text: pytest.fail('This question blocks Stop')
            asked, answer = [], False
            monkeypatch.setattr(Machine, 'ask_beside_stop',
                                lambda parent, title, text: asked.append(text) or answer)
            result = Machine.dispatch(client, 'flatcam_machine_spindle', dict(enabled=False))
            if situation in ('idle', 'alarm', 'needs_reset'):
                assert result['status'] == 'ok' and len(calls) == 1 and not asked
                continue
            assert result.get('code') == 'cancelled' and not calls, result
            assert 'A job runs' in asked[0] and 'break' in asked[0]
            answer = True
            assert Machine.dispatch(client, 'flatcam_machine_spindle', dict(enabled=False))['status'] == 'ok'
            assert len(asked) == 2 and [call[0] for call in calls] == ['on_spindle_button']


def test_machine_approval_rejects_changed_context(monkeypatch):
    from appMCP import Machine

    monkeypatch.setattr(Machine, '_checked_job', lambda job, text: ('checked', text))

    for change in ('decline', 'permission', 'inspect', 'connection', 'state', 'eligibility',
                   'job', 'options', 'session'):
        client, sender, job, calls = machine_client()

        def confirm(text):
            if change in ('permission', 'inspect'):
                client.runner.permissions['machine' if change == 'permission' else 'inspect'] = False
            elif change == 'connection':
                sender.grbl.grbl_ser_port = object()
            elif change == 'state':
                sender.grbl._controller_state = 'Run'
            elif change == 'eligibility':
                sender.action_allowed = lambda action: 'blocked'
            elif change == 'job':
                job.source_file += '\nG1 X2'
            elif change == 'options':
                sender._start_inputs = lambda op: None
            elif change == 'session':
                client.runner.session = object()
            return change != 'decline'

        client.app.automation_tool._confirm_dialog = confirm
        result = Machine.dispatch(client, 'flatcam_machine_start', dict(job='checked'))
        assert result['status'] == 'error', (change, result)
        assert not calls


def test_machine_approval_jog_start_recheck_session_and_permission(monkeypatch, subtests):
    from appMCP import Machine

    monkeypatch.setattr(Machine, '_checked_job', lambda job, text: ('checked', text))

    for action, args, method in (('jog', dict(direction='xplus', step_mm=2), 'on_grbl_jog'),
                                  ('start', dict(job='checked'), 'on_start')):
        for change, code in (('current', None), ('connection_session', 'stale_approval'),
                             ('session', 'permission_denied'), ('permission', 'permission_denied')):
            with subtests.test(action + ': ' + change):
                client, sender, job, calls = machine_client()

                def confirm(text):
                    if change == 'connection_session':
                        sender.grbl._start_seq += 1
                    elif change == 'session':
                        client.runner.session = object()
                    elif change == 'permission':
                        client.runner.permissions['machine'] = False
                    return True

                client.app.automation_tool._confirm_dialog = confirm
                result = Machine.dispatch(client, 'flatcam_machine_' + action, args)
                if code is None:
                    assert result['status'] == 'ok', result
                    assert [call[0] for call in calls] == [method]
                else:
                    assert result.get('code') == code, (change, result)
                    assert not calls


def test_machine_rejects_unsafe_requests():
    from appMCP import Machine

    client, sender, job, calls = machine_client()
    client.app.automation_tool._confirm_dialog = lambda text: pytest.fail('Invalid request prompted')
    for action, args in (
            ('connect', dict(endpoint='tcp://remote:23')), ('start', dict(job='other')),
            ('jog', dict(direction='origin', step_mm=1)), ('jog', dict(direction='xplus', step_mm=11)),
            ('jog', dict(direction='xplus', step_mm=float('nan'))), ('spindle', dict(enabled='yes')),
            ('command', dict(command='M3'))):
        assert Machine.dispatch(client, 'flatcam_machine_' + action, args)['status'] == 'error'
        assert not calls


def test_machine_safety_guards():
    from appMCP import Machine

    for action, change in (
            ('connect', 'endpoint'), ('jog', 'feed'), ('jog', 'units'), ('spindle', 'rpm'),
            ('resume', 'stale'), ('hold', 'permission'), ('stop', 'permission')):
        client, sender, job, calls = machine_client()
        args = dict(direction='xplus', step_mm=1) if action == 'jog' else {}
        if action == 'spindle':
            args['enabled'] = True
        if action == 'connect':
            sender.grbl._grbl_connected, sender.grbl.grbl_ser_port = False, None
            sender.grbl._grbl_connect_attempt = None

        def alter(text=None):
            if change == 'endpoint':
                sender.ui.network_host_entry.get_value = lambda: 'other-host'
            elif change == 'feed':
                sender.ui.jog_fr_entry.get_value = lambda: 200
            elif change == 'units':
                client.app.app_units = 'IN'
            elif change == 'rpm':
                sender.ui.spindle_rpm_entry.get_value = lambda: 2000
            elif change == 'stale':
                sender.grbl._controller_state_time = 0
            else:
                client.runner.permissions['machine'] = False
            return True

        if action in ('hold', 'stop'):
            alter()
        client.app.automation_tool._confirm_dialog = alter
        assert Machine.dispatch(client, 'flatcam_machine_' + action, args)['status'] == 'error'
        assert not calls

    # a running workflow does not hold back a stop
    client, sender, job, calls = machine_client()
    client.workflow = object()
    assert Machine.dispatch(client, 'flatcam_machine_stop', {})['status'] == 'ok'
    assert [call[0] for call in calls] == ['on_stream_stop']


def test_machine_start_requires_profile_check(monkeypatch):
    from appMCP import Machine
    from appCommon.machine_profile.writer import FileGate
    from appObjects import CNCJobObject
    from types import SimpleNamespace

    client, sender, job, calls = machine_client()
    gate = FileGate()
    monkeypatch.setattr(CNCJobObject, '_profile_gate', lambda target, text: gate)
    client.app.automation_tool._confirm_dialog = lambda text: pytest.fail('Unchecked job prompted')
    assert Machine.dispatch(client, 'flatcam_machine_start', dict(job='checked'))['status'] == 'error'
    assert not calls
    gate = FileGate(result=SimpleNamespace(status='checked'))
    client.app.automation_tool._confirm_dialog = lambda text: True
    assert Machine.dispatch(client, 'flatcam_machine_start', dict(job='checked'))['status'] == 'ok'
    assert calls[0][0] == 'on_start'


def test_machine_jog_inch_rounding_stays_bounded():
    from appMCP import Machine

    client, sender, job, calls = machine_client()
    sender.units = client.app.app_units = 'IN'
    client.app.decimals = 3
    assert Machine.dispatch(client, 'flatcam_machine_jog', dict(direction='xplus', step_mm=10))[
        'status'] == 'error'
    assert not calls
    assert Machine.dispatch(client, 'flatcam_machine_jog', dict(direction='xplus', step_mm=2))[
        'status'] == 'ok'
    assert calls[0][2] == dict(direction='xplus', step=0.079)


def test_machine_real_app_virtual_controller(monkeypatch, tmp_path):
    """Exercise Client.call and native workers; deny every external transport."""
    from appPlugins.ToolAutomation import Tool as AutomationTool
    import dataclasses
    import socket
    import serial
    import time
    from PyQt6 import QtCore, QtWidgets
    from PyQt6.QtTest import QTest
    from appMain import App
    from appMCP.Gerber import Client
    from appPlugins.ToolGcodeSender.Sender import GrblStartDialog, ToolGCodeSender
    from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
    from appCommon.machine_profile.profile import MachineProfile, save_profile

    def forbidden(*args, **kwargs):
        pytest.fail('A physical, serial or network operation was attempted')

    monkeypatch.setenv('FLATCAM_SENDER_DEV', '0')
    monkeypatch.setattr(serial, 'Serial', forbidden)
    monkeypatch.setattr(serial, 'serial_for_url', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket.socket, 'connect_ex', forbidden)
    for method in ('_serial_connect_start', '_network_connect_start', '_ecut_connect_start',
                   '_connect_worker_start'):
        monkeypatch.setattr(ToolGCodeSender, method, forbidden)

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    app = App(qapp=qapp, headless=True)
    sender = app.grbl_sender_tool
    client = Client(app)
    monkeypatch.setattr(client.runner, 'permissions', dict(inspect=True, machine=True))
    monkeypatch.setattr(client.runner, 'mcp_profile', 'full', raising=False)
    prompts = []
    answer = QtWidgets.QMessageBox.StandardButton.No
    revoke_permission = None

    def question(parent, title, text, buttons, default):
        assert default == QtWidgets.QMessageBox.StandardButton.No
        prompts.append(text)
        if revoke_permission:
            client.runner.permissions[revoke_permission] = False
        return answer

    monkeypatch.setattr(QtWidgets.QMessageBox, 'question', question)
    monkeypatch.setattr(AutomationTool, 'ask_beside_stop', lambda parent, title, text: question(
        parent, title, text, None, QtWidgets.QMessageBox.StandardButton.No) == QtWidgets.QMessageBox.StandardButton.Yes)
    def unexpected_dialog(dialog):
        pytest.fail('Unexpected native dialog: ' + dialog.windowTitle())

    monkeypatch.setattr(QtWidgets.QDialog, 'exec', unexpected_dialog)
    monkeypatch.setattr(QtWidgets.QMessageBox, 'exec', unexpected_dialog)
    native_start_answer = QtWidgets.QDialog.DialogCode.Rejected
    native_starts = []

    def start_dialog(dialog):
        assert dialog.start_radio.get_value() == 'beginning'
        native_starts.append(native_start_answer)
        return native_start_answer

    monkeypatch.setattr(GrblStartDialog, 'exec', start_dialog)

    def wait(predicate):
        deadline = QtCore.QDeadlineTimer(10000)
        while not predicate() and not deadline.hasExpired():
            qapp.processEvents()
            QTest.qWait(5)
        assert predicate(), (sender._machine_situation(), sender.grbl._controller_state, sender.grbl._grbl_op)

    def call(action, **args):
        if action in ('start', 'jog', 'spindle', 'resume') and sender.grbl._grbl_connected:
            wait(lambda: time.monotonic() - sender.grbl._controller_state_time < 1)
        result = client.call('flatcam_machine_' + action, args)
        json.dumps(result, allow_nan=False)
        return result

    try:
        app.options['tools_grbl_controller'] = 'virtual_grbl'
        # Open the native panel lifecycle (run intentionally no-ops for a headless App).
        with monkeypatch.context() as panel:
            panel.setattr(app, 'headless', False)
            sender.run(toggle=False)
        sender.ui.controller_combo.setCurrentIndex(sender.ui.controller_combo.findData('virtual_grbl'))
        client.runner.permissions['machine'] = False
        with pytest.raises(PermissionError):
            call('connect')
        assert not prompts and sender.grbl.grbl_ser_port is None
        client.runner.permissions['machine'] = True
        assert call('connect')['code'] == 'cancelled'
        assert sender.grbl.grbl_ser_port is None
        answer = QtWidgets.QMessageBox.StandardButton.Yes
        assert call('connect')['status'] == 'ok'
        wait(lambda: sender.grbl._grbl_connected and sender.grbl._grbl_op is None)
        assert isinstance(sender.grbl.grbl_ser_port, VirtualGrblPort)
        wait(lambda: sender.action_allowed('jog') is None)
        sender.ui.jog_fr_entry.set_value(600)
        port = sender.grbl.grbl_ser_port
        position = tuple(port.position)
        for permission in ('inspect', 'machine'):
            revoke_permission = permission
            assert call('jog', direction='xplus', step_mm=1)['status'] == 'error'
            assert tuple(port.position) == position
            client.runner.permissions[permission] = True
        revoke_permission = None
        result = call('jog', direction='xplus', step_mm=1)
        assert result['status'] == 'ok', result
        wait(lambda: sender.grbl._grbl_op is None and sender.grbl._controller_state == 'Idle')
        assert port.position[0] == pytest.approx(position[0] + 1)
        sender.ui.spindle_rpm_entry.set_value(1000)
        assert call('spindle', enabled=True)['status'] == 'ok'
        wait(lambda: sender.grbl._grbl_op is None and sender._spindle_on)
        assert port.rpm == 1000 and port.spindle == 3
        assert call('spindle', enabled=False)['status'] == 'ok'
        wait(lambda: sender.grbl._grbl_op is None and not sender._spindle_on)
        assert port.spindle == 5
        result = call('disconnect')
        assert result['status'] == 'ok', result
        wait(lambda: sender.grbl.grbl_ser_port is None)
        assert call('connect')['status'] == 'ok'
        wait(lambda: sender.grbl._grbl_connected and sender.grbl._grbl_op is None)

        profile = MachineProfile(name='MCP virtual', bed_x=100, bed_y=100, z_travel=20)
        save_profile(profile, str(tmp_path))
        app.options.update(global_machine_profile=profile.name, global_machine_profiles_folder=str(tmp_path))
        name = 'mcp_virtual_checked'

        def initialize(job, app_obj):
            job.units = 'MM'
            job.gcode_imported = True
            job.obj_options['uncorrected_source'] = True

        app.app_obj.new_object('cncjob', name, initialize, plot=False)
        wait(lambda: app.collection.get_by_name(name) is not None)
        sender.ui.object_combo.set_value(name)
        job = app.collection.get_by_name(name)
        assert sender._target() is job, (sender.ui.object_combo.get_value(), sender.ui.object_combo.count())
        sender.on_program_applied('G21 G90 G94\nG0 X1 Y1 Z1\nG1 X20 F60\nG1 X1\nM2\n')
        inputs = sender._start_inputs(None)
        assert dataclasses.is_dataclass(inputs) and inputs.target is job and inputs.source == sender._job_text(job)
        before_rejection = len(prompts)
        assert call('start', job=name)['status'] == 'error'  # native profile rejects positive machine Z
        assert len(prompts) == before_rejection
        sender.on_program_applied('G21 G90 G94\nG0 X1 Y1 Z-1\nG1 X20 F60\nG1 X1\nM2\n')
        result = call('start', job=name)
        assert result['status'] == 'ok', result
        wait(lambda: bool(native_starts) and sender.grbl._grbl_op is None)
        assert sender.grbl._controller_state == 'Idle'  # native Start dialog can still decline MCP's request
        native_start_answer = QtWidgets.QDialog.DialogCode.Accepted
        assert call('start', job=name)['status'] == 'ok'
        wait(lambda: sender.grbl._grbl_op is not None and sender.grbl._controller_state == 'Run')
        before_hold = len(prompts)
        report = client.call('workflow_execute', dict(steps=[dict(name='flatcam_machine_status')]))
        assert report['state'] == 'completed'
        assert call('hold')['status'] == 'ok'
        assert len(prompts) == before_hold
        wait(lambda: sender.action_allowed('resume') is None)
        assert call('resume')['status'] == 'ok'
        wait(lambda: sender.grbl._controller_state == 'Run')
        # the spindle off question of a running job leaves the window usable and a stop of the AI runs
        buttons = QtWidgets.QMessageBox.StandardButton

        def press(button, meanwhile, seen, tries=500):
            boxes = [widget for widget in qapp.topLevelWidgets()
                     if isinstance(widget, QtWidgets.QMessageBox) and widget.isVisible()]
            if not boxes:
                if tries:
                    QtCore.QTimer.singleShot(10, lambda: press(button, meanwhile, seen, tries - 1))
                return
            seen.append((boxes[0].text(), qapp.activeModalWidget(), meanwhile()))
            boxes[0].button(button).click()

        seen = []
        QtCore.QTimer.singleShot(0, lambda: press(buttons.No, lambda: None, seen))
        assert call('spindle', enabled=False)['code'] == 'cancelled'
        assert seen[0][1] is None and 'A job runs' in seen[0][0]
        assert sender.grbl._grbl_op is not None and sender.grbl._controller_state == 'Run'
        before_stop = len(prompts)
        seen = []
        QtCore.QTimer.singleShot(0, lambda: press(buttons.Yes, lambda: call('stop'), seen))
        assert call('spindle', enabled=False)['status'] == 'error'  # the machine changed during the question
        assert seen[0][2]['status'] == 'ok'
        assert len(prompts) == before_stop
        wait(lambda: sender.grbl._grbl_op is None and not sender.grbl._grbl_reset_pending)
        assert call('resume')['status'] == 'error'
        # Native recovery can refuse disconnect: do not bypass its policy.
        if sender.action_allowed('connect') is None:
            assert call('disconnect')['status'] == 'ok'
            wait(lambda: sender.grbl.grbl_ser_port is None)
    finally:
        client.close()
        # Cleanup only the verified in-process port, never a physical transport.
        port = sender.grbl.grbl_ser_port
        if port is not None:
            assert isinstance(port, VirtualGrblPort)
            sender.grbl._grbl_disconnect()
        qapp.processEvents()


def test_gcode_native_parts_and_parameters(real_app, monkeypatch):
    from copy import deepcopy
    from appMCP.Gerber import Client

    app = real_app
    client = Client(app)
    monkeypatch.setattr(client.runner, 'permissions', dict(inspect=True, create=True))
    for kind in ('geometry', 'excellon'):
        name = 'parameter_' + kind
        if kind == 'geometry':
            app.app_obj.new_geometry_object(name)
            source = app.collection.get_by_name(name)
            source.tools[1]['solid_geometry'] = [LineString([(1, 1), (3, 3)])]
        else:
            def initialize(obj, app_obj):
                obj.tools = {1: dict(tooldia=0.8, drills=[Point(2, 3)], slots=[], solid_geometry=[])}
                obj.create_geometry()

            app.app_obj.new_object('excellon', name, initialize, plot=False)
            source = app.collection.get_by_name(name)
        before = deepcopy(source.tools)
        params = dict(cut_z=-0.7, travel_z=3.0, feedrate_z=77.0, spindle_rpm=5000)
        if kind == 'geometry':
            params['feedrate_xy'] = 123.0
        result = client.call('flatcam_generate_gcode', dict(names=[name], parameters=params))
        assert result['status'] == 'ok', result
        job = app.collection.get_by_name(result['name'])
        assert source.tools == before
        text = client.call('flatcam_gcode_section', dict(names=[result['name']], count=500))
        assert any('77' in line for line in text['lines'])
        assert any('5000' in line for line in text['lines'])
        for part, expected in (('header', job.gc_header), ('start', job.gc_start)):
            read = client.call('flatcam_gcode_parts', dict(names=[result['name']], part=part, count=500))
            assert read['lines'] == expected.splitlines()
        footer = client.call('flatcam_gcode_parts', dict(names=[result['name']], part='footer'))
        assert footer['status'] == 'ok'
        for invalid in (dict(feedrate_z=float('inf')), dict(pp='script'), dict(cut_z=True),
                        dict(cut_z=1), dict(feedrate_z=0)):
            with pytest.raises(ValueError):
                client.call('flatcam_generate_gcode', dict(names=[name], parameters=invalid))


def test_gcode_reviewed_edit_copy(real_app, monkeypatch, tmp_path):
    from copy import deepcopy
    from types import SimpleNamespace
    from appCommon.machine_profile.profile import MachineProfile, save_profile
    from appMCP import Files
    from appMCP.Gerber import Client
    from appParsers.ParseGCode import parse_gcode

    app = real_app
    client = Client(app)
    monkeypatch.setattr(client.runner, 'permissions', dict(inspect=True, create=True, save_file=True))
    profile = MachineProfile(name='edit copy', bed_x=100, bed_y=100, z_travel=20, work_offset=(0, 0, -5))
    save_profile(profile, str(tmp_path))
    monkeypatch.setitem(app.options, 'global_machine_profile', profile.name)
    monkeypatch.setitem(app.options, 'global_machine_profiles_folder', str(tmp_path))
    raw = 'G21 G90 G94\nG0 X1 Y1 Z0\nG1 X2 F100\nM2\n'
    parsed = parse_gcode(raw, target_units='MM')

    def initialize(obj, app_obj):
        obj.units = 'MM'
        obj.gcode_imported = True
        obj.obj_options['uncorrected_source'] = True
        obj.tools = deepcopy(parsed['tools'])
        obj.gcode_parsed = [move for tool in obj.tools.values() for move in tool['gcode_parsed']]
        obj.gcode = raw
        obj.prepend_snippet = '(Locally configured review snippet)'
        obj.create_geometry()

    app.app_obj.new_object('cncjob', 'edit_original', initialize, plot=False)
    source = app.collection.get_by_name('edit_original')
    source.prepend_snippet = '(Locally configured review snippet)'
    original = dict(source.to_dict())
    original['obj_options'] = dict(source.obj_options)
    original = deepcopy(original)
    args = dict(names=['edit_original'], outname='reviewed_copy',
                replacements=[dict(find='X2', replacement='X3', count=1)])
    assert client.call('flatcam_gcode_parts', dict(names=['edit_original'], part='header'))['lines'] == []
    assert client.call('flatcam_gcode_parts', dict(names=['edit_original'], part='footer'))['lines'] == []
    monkeypatch.setattr(app.automation_tool, '_confirm_dialog', lambda text: False)
    assert client.call('flatcam_edit_gcode_copy', args)['status'] == 'error'
    assert app.collection.get_by_name('reviewed_copy') is None

    def revoke(text):
        client.runner.permissions['create'] = False
        return True

    monkeypatch.setattr(app.automation_tool, '_confirm_dialog', revoke)
    assert client.call('flatcam_edit_gcode_copy', args)['status'] == 'error'
    client.runner.permissions['create'] = True
    client.workflow = SimpleNamespace(state='completed')
    prompts = []
    monkeypatch.setattr(app.automation_tool, '_confirm_dialog', lambda text: prompts.append(text) or True)
    result = client.call('flatcam_edit_gcode_copy', args)
    assert result['status'] == 'ok', json.dumps(result)
    assert result['check'] == 'partial' and result['unchanged_unverified'] == 1
    copied = app.collection.get_by_name('reviewed_copy')
    assert copied is not source and source.to_dict() == original
    assert copied.gcode_imported and copied.edited_source_file == copied.source_file
    assert 'X3' in copied.source_file and 'X2' not in copied.source_file
    assert copied.bounds()[2] == pytest.approx(3)
    assert copied.tools is not source.tools and copied.tools[1] is not source.tools[1]
    assert '-G1 X2' in prompts[-1] and '+G1 X3' in prompts[-1]
    section = client.call('flatcam_gcode_section', dict(names=['reviewed_copy']))
    assert any('X3' in line for line in section['lines'])
    output = tmp_path / 'reviewed.nc'
    monkeypatch.setattr(Files, '_confirm', lambda *args: True)
    assert client.call('flatcam_export_gcode', dict(names=['reviewed_copy'], path=str(output)))['status'] == 'ok'
    assert 'X3' in output.read_text()
    snippet = client.call('flatcam_edit_gcode_copy', dict(
        names=['reviewed_copy'], outname='snippet_copy', snippet='prepend', before_line=2))
    assert snippet['status'] == 'ok', snippet
    assert 'Locally configured review snippet' in app.collection.get_by_name('snippet_copy').source_file
    for find, replacement, code, cause in (
            ('X2', 'X300', 'profile_rejected', 'Line 3'),
            ('X2', '#1=3', 'gcode_failed', 'Only plain numeric G-code'),
            ('G0 X1', 'G0 X9', 'profile_rejected', 'no new uncertainty'),
            ('missing', 'X3', 'gcode_failed', 'replacement count does not match')):
        invalid = dict(args, outname='invalid_copy', replacements=[dict(find=find, replacement=replacement, count=1)])
        refused = client.call('flatcam_edit_gcode_copy', invalid)
        assert refused['code'] == code, refused
        assert cause in refused['message'] + json.dumps(refused.get('profile')), refused
        assert app.collection.get_by_name('invalid_copy') is None
    with monkeypatch.context() as many:
        many.setattr(source, 'source_file', raw.replace('M2\n', 'G1 X300\nG1 X4\n' * 150 + 'M2\n'))
        flood = client.call('flatcam_edit_gcode_copy', dict(args, outname='invalid_copy'))
        assert flood['code'] == 'profile_rejected', flood
        assert len(flood['profile']['violations']) == 100 < flood['profile']['violation_count'], flood
    assert client.call('flatcam_edit_gcode_copy', dict(args, outname='edit_original'))['status'] == 'error'
    with monkeypatch.context() as missing:
        missing.setitem(app.options, 'global_machine_profile', 'None')
        refused = client.call('flatcam_edit_gcode_copy', dict(args, outname='unchecked_copy'))
        assert refused['code'] == 'profile_rejected' and refused['profile']['check'] == 'not_checked', refused
        assert 'No machine profile is selected' in refused['profile']['note'], refused
        assert app.collection.get_by_name('unchecked_copy') is None
    saved = source.prepend_snippet

    def stale(text):
        source.prepend_snippet = '(Changed locally during review)'
        return True

    monkeypatch.setattr(app.automation_tool, '_confirm_dialog', stale)
    assert client.call('flatcam_edit_gcode_copy', dict(args, outname='stale_copy'))['status'] == 'error'
    assert app.collection.get_by_name('stale_copy') is None
    source.prepend_snippet = saved
    assert source.to_dict() == original

    def changed_profile(text):
        changed = deepcopy(profile)
        changed.bed_x += 1
        save_profile(changed, str(tmp_path))
        return True

    monkeypatch.setattr(app.automation_tool, '_confirm_dialog', changed_profile)
    assert client.call('flatcam_edit_gcode_copy', dict(args, outname='profile_changed_copy'))['status'] == 'error'
    assert app.collection.get_by_name('profile_changed_copy') is None
    save_profile(profile, str(tmp_path))
    monkeypatch.setattr(app.automation_tool, '_confirm_dialog', lambda text: True)
    monkeypatch.setitem(app.options, 'tools_mill_endz', 2.0)
    app.app_obj.new_geometry_object('edited_generation_source')
    geometry = app.collection.get_by_name('edited_generation_source')
    geometry.tools[1]['solid_geometry'] = [LineString([(1, 1), (3, 3)])]
    generated = client.call('flatcam_generate_gcode', dict(
        names=['edited_generation_source'], parameters=dict(cut_z=-0.5, travel_z=2, feedrate_xy=123)))
    assert generated['status'] == 'ok', generated
    generated_job = app.collection.get_by_name(generated['name'])
    from PyQt6 import QtWidgets

    generated_job.obj_options.pop('uncorrected_source', None)
    provenance_questions = []

    def provenance(parent, title, text, buttons, default):
        assert default == QtWidgets.QMessageBox.StandardButton.No
        provenance_questions.append(text)
        return QtWidgets.QMessageBox.StandardButton.No

    monkeypatch.setattr(QtWidgets.QMessageBox, 'question', provenance)
    generated_job.prepend_snippet = '(Locally reviewed generated copy)'
    edited = client.call('flatcam_edit_gcode_copy', dict(
        names=[generated['name']], outname='edited_generated_copy', snippet='prepend', before_line=1))
    assert edited['status'] == 'ok', json.dumps(edited)
    generated_copy = app.collection.get_by_name('edited_generated_copy')
    assert not generated_copy.gcode_imported and generated_copy.edited_source_file == generated_copy.source_file
    assert not provenance_questions  # no correction calibration: native provenance does not need a decision
    assert 'uncorrected_source' not in generated_job.obj_options
    for state in ('cancelled', 'failed'):
        client.workflow = SimpleNamespace(state=state)
        name = 'after_' + state
        result = client.call('flatcam_edit_gcode_copy', dict(args, outname=name))
        assert result['status'] == 'ok', result
