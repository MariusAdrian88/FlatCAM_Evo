"""E-Cut connection selection and manual confirmation in the existing sender."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import sys

from PyQt6 import QtWidgets
import pytest

from tests.test_grbl_sender_construct import make_app
from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender


def make_sender():
    tool = ToolGCodeSender(make_app())
    tool.build_ui()
    tool._sim_ui_timer.stop()
    return tool


@pytest.fixture(autouse=True)
def confirm_bench_connection(monkeypatch):
    monkeypatch.setattr(QtWidgets.QMessageBox, 'question',
                        lambda *args, **kwargs: QtWidgets.QMessageBox.StandardButton.Yes)



def test_ecut_connection_uses_python_adapter_without_dtr_or_serial_port():
    tool = make_sender()
    tool.ui.controller_combo.setCurrentIndex(tool.ui.controller_combo.findData('ecut'))
    assert tool.ui.controller_combo.currentData() == 'ecut'
    connection = MagicMock()
    factory = MagicMock(return_value=connection)
    module = SimpleNamespace(EcutSenderPort=factory)
    with patch.dict(sys.modules, {'appPlugins.Common.ecut.ecut_sender_port': module}), \
            patch('appPlugins.Common.ecut.ecut_protocol.find_boards', return_value=[{'path': b'p'}]), \
            patch('appPlugins.ToolGcodeSender.Sender.serial.serial_for_url') as serial_factory, \
            patch('appPlugins.ToolGcodeSender.Sender.QtCore.QTimer.singleShot'):
        tool.on_grbl_connect()
        tool.app.worker_task.emit.call_args.args[0]['fcn']()  # the port is created in a worker
    factory.assert_called_once()
    serial_factory.assert_not_called()
    connection.reset_input_buffer.assert_not_called()
    assert tool.grbl.grbl_ser_port is connection
    assert callable(connection.tool_change_callback)


@pytest.mark.parametrize('accept', [True, False])
def test_manual_tool_dialog_confirms_matching_request_or_cancels_job(accept):
    token = object()
    port = SimpleNamespace(is_open=True,pending_tool_change=2,tool_change_token=token,
                           confirm_tool_change=MagicMock())
    tool = SimpleNamespace(grbl=SimpleNamespace(grbl_ser_port=port),app=SimpleNamespace(ui=None),
                           _reset_now=MagicMock())
    result = QtWidgets.QMessageBox.StandardButton.Yes if accept else QtWidgets.QMessageBox.StandardButton.Cancel
    with patch('appPlugins.ToolGcodeSender.Sender.QtWidgets.QMessageBox.question',return_value=result):
        ToolGCodeSender._on_ecut_tool_change(tool, port, 2, token)
    if accept:
        port.confirm_tool_change.assert_called_once_with(2,token=token)
    else:
        port.confirm_tool_change.assert_not_called()
        tool._reset_now.assert_called_once()


def test_stale_tool_confirmation_cannot_confirm_replacement_connection():
    token = object()
    old = SimpleNamespace(is_open=True,pending_tool_change=2,tool_change_token=token,
                          confirm_tool_change=MagicMock())
    replacement = SimpleNamespace(is_open=True,pending_tool_change=2,tool_change_token=object())
    tool = SimpleNamespace(grbl=SimpleNamespace(grbl_ser_port=old),app=SimpleNamespace(ui=None),
                           on_grbl_reset=MagicMock())

    def replace_connection(*args):
        tool.grbl.grbl_ser_port = replacement
        return QtWidgets.QMessageBox.StandardButton.Yes

    with patch('appPlugins.ToolGcodeSender.Sender.QtWidgets.QMessageBox.question',side_effect=replace_connection):
        ToolGCodeSender._on_ecut_tool_change(tool, old, 2, token)
    old.confirm_tool_change.assert_not_called()
import threading


@pytest.mark.parametrize('ecut,check_mode', [(True,False),(True,True)])
def test_whole_job_preparation_is_only_for_ecut_and_preserves_completion(ecut,check_mode):
    port = SimpleNamespace()
    if ecut:
        port.prepare_program = MagicMock()
    op = SimpleNamespace(port=port,cancel=threading.Event(),failed=False)
    grbl = SimpleNamespace(_grbl_op_lock=threading.RLock(),_grbl_active_locked=lambda op:True,
                           _grbl_op=op,grbl_ser_port=port,_grbl_caps=None,_grbl_grblhal=False,
                           _grbl_query_status=lambda op:'<Idle|MPos:0,0,0>',
                           _grbl_prepare_locked=lambda op,port:('',None),
                           _grbl_realtime_byte=lambda data:data)
    tool = SimpleNamespace(grbl=grbl,_line_limits=lambda:(127,80),
                           _step_gate=None,_on_step_wait=lambda index:None,_m6_policy='native',
                           _stream_setup=None,
                           _grbl_read_report_units=lambda op:'ok',
                           _grbl_enter_check_mode=lambda op:None,
                           _grbl_stream_io=lambda op,req:(lambda data:'ok',lambda:b''),
                           _grbl_stream_control=lambda op,data:'ok',
                           _grbl_stream_finish=MagicMock(return_value='finished'), op_changed_sig=MagicMock(),
                           _start_option_changed=lambda op: False,
                           stream_progress_sig=MagicMock(),console_line_sig=MagicMock(),
                           status_report_sig=MagicMock())
    lines = ['G21','G1 X1 F60','X0']
    response = dict(status='finished',done=3,errors=[],last_text='ok',in_flight=0)
    with patch('appPlugins.ToolGcodeSender.Sender.stream_lines',return_value=response) as stream:
        result = ToolGCodeSender._grbl_stream_run(tool, op, lines, [1, 2, 3], check_mode, .1)
    assert result == 'finished'
    tool._grbl_stream_finish.assert_called_once_with(op,response,check_mode)
    if ecut and not check_mode:
        port.prepare_program.assert_called_once_with(lines)
    elif ecut:
        port.prepare_program.assert_not_called()
    assert stream.call_args.args[0] == lines


@pytest.mark.parametrize('command,check_mode', [('$H', True), ('\x18', False)])
def test_job_control_in_source_is_refused_before_any_controller_write(command, check_mode):
    tool = make_sender()
    port = MagicMock(is_open=True)
    tool.grbl.grbl_ser_port = port
    op = SimpleNamespace(port=port, cancel=threading.Event(), failed=False)
    tool.grbl._grbl_op = op
    try:
        with patch.object(tool.grbl, '_grbl_query_status', return_value='<Alarm|MPos:0,0,0>'), \
                patch.object(tool, '_grbl_start_refused', return_value='controller_accessed'):
            result = tool._grbl_stream_run(op, ['G21', command, 'G1 X1 F60'], [1, 2, 3], check_mode, .1)
        assert result == 'rejected'
        port.write.assert_not_called()
        port.prepare_program.assert_not_called()
    finally:
        tool.grbl._grbl_op = None
        tool.grbl.grbl_ser_port = None
        tool._continuous_jog_timer.stop()
        tool._ecut_motion_io_timer.stop()
        tool.close()
        tool.deleteLater()


def test_ecut_discovery_reads_opted_in_probe_and_enabled_axes():
    from test_ecut_sender_port import make_board_api
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
    api = make_board_api()
    api.config.axes[3].enabled = False
    api.config.unverified.probing = True
    api.configure_input('PROBE', pin=5)
    port = EcutSenderPort(api=api, timeout=.02)
    tool = make_sender()
    tool.grbl.grbl_ser_port = port
    tool.grbl._grbl_connected = True
    tool.grbl._grbl_identity_pending = True
    op = tool.grbl._grbl_reserve('discovery')
    try:
        port.reset_input_buffer()
        assert tool._grbl_read_after_connect(op) == 'ok'
        assert tool.grbl._grbl_caps['probe'] is True
        assert tool.grbl._grbl_caps['axes'] == 'XYZ'
        assert not tool.grbl._grbl_identity_pending
        before = list(api._usb.positions)
        tool._step_gate = None
        tool._m6_policy = 'native'
        assert tool._grbl_stream_run(op, ['G21', 'G91 G1 X1 F60'], [1, 2], True, .02) == 'check_passed'
        assert api._usb.positions == before
        assert tool.grbl._grbl_recovery is None and not tool.grbl._grbl_reset_pending
        tool.grbl._grbl_release(op)
        op = None
        tool._on_ecut_motion_result((port, None, 'load', port.get_motion_settings(), None))
        dialog = tool._ecut_motion_dialog
        payload = dialog.values()
        payload['hardware']['inputs']['PROBE']['enabled'] = False
        dialog.apply_requested.emit(payload)
        task = tool.app.worker_task.emit.call_args.args[0]
        task['fcn'](*task['params'])
        assert tool.grbl._grbl_caps['probe'] is False
        assert not tool.grbl._grbl_identity_pending
        assert dialog.values()['revision'] == port.get_motion_settings()['revision']
    finally:
        if op is not None:
            tool.grbl._grbl_release(op)
        tool.grbl.grbl_ser_port = None
        port.close()
        tool._continuous_jog_timer.stop()
        tool._ecut_motion_io_timer.stop()
        tool.close()
        tool.deleteLater()


def test_virtual_ecut_without_home_switches_leaves_needs_home_by_reference():
    import time
    from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
    port = create_virtual_port('virtual_ecut')
    tool = make_sender()
    try:
        deadline = time.monotonic() + 2
        while port.get_io_state()['busy'] and time.monotonic() < deadline:
            time.sleep(.005)
        # Home ($H) is refused and names the control to use
        port.write(b'$H\n')
        replies, deadline = b'', time.monotonic() + 2
        while b'error:' not in replies and time.monotonic() < deadline:
            replies += port.read(port.in_waiting)
            time.sleep(.005)
        assert b'Reference all' in replies
        tool.grbl.grbl_ser_port = port
        tool.grbl._grbl_connected = True
        tool.grbl._grbl_recovery = 'needs_home'
        assert tool.action_allowed('start') is not None
        tool._on_ecut_motion_result((port, None, 'load', port.get_motion_settings(), None))
        dialog = tool._ecut_motion_dialog
        # the test move offers only the enabled axes (A is off)
        assert not dialog.calibration_axis.model().item(3).isEnabled()
        tool._refresh_ecut_motion_io()
        QtWidgets.QApplication.processEvents()
        dialog.home_buttons[4].click()   # Reference all
        task = tool.app.worker_task.emit.call_args.args[0]
        task['fcn'](*task['params'])
        assert port.get_io_state()['homed_axes'] == [0, 1, 2]
        assert tool.action_allowed('start') is None
    finally:
        tool.grbl.grbl_ser_port = None
        port.close()
        tool._continuous_jog_timer.stop()
        tool._ecut_motion_io_timer.stop()
        tool.close()
        tool.deleteLater()
