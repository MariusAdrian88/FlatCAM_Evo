#!/usr/bin/env python
"""Program display in the sender dock follows GRBL acknowledgements, not execution."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import unittest
import queue
import random
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from PyQt6 import QtCore, QtGui, QtWidgets, QtTest

import operator

from appPlugins.ToolGcodeSender.Sender import GrblConsole, WIDGET_ACTIONS
import appPlugins.Common.grbl.grbl_client  # noqa: F401
from tests.grbl_stream_helpers import CheckFake, make_stream_tool, make_levelled_stream_tool, \
    drop_console_event_filters
from tests import test_levelling_tool as levelling_fake
from tests.test_levelling_tool import FakeGrbl, fake_job
from tests.test_grbl_sender_construct import make_app
from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender

# appPlugins/__init__.py shadows the package name with a class, so take the module from sys.modules
grbl_client_module = sys.modules['appPlugins.Common.grbl.grbl_client']


_qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def idle_tool():
    """A fake Sender of a dock without an open plugin."""
    tool = MagicMock(_plugin_active=False, _simulation=None, _edited_program=None, _sender_keys_down={})
    tool.app.options = {}
    return tool


class TestGrblConfiguration(unittest.TestCase):
    def make_configuration(self):
        from tests.test_grbl_sender_construct import make_app
        from tests.test_levelling_tool import FakeGrbl
        from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender

        class SettingsPort(FakeGrbl):
            def __init__(self):
                super().__init__()
                self.settings = {'13': '0', '100': '250', '101': '250', '700': 'router.local'}

            def _answer(self, cmd):
                if cmd == '$$':
                    self._send(*['$%s=%s' % pair for pair in self.settings.items()], 'ok')
                elif cmd.startswith('$') and '=' in cmd:
                    number, value = cmd[1:].split('=', 1)
                    number = str(int(float(number.replace('(units)', '').replace(' ', ''))))
                    if number == '101':
                        self._send('error:3')
                    else:
                        self.settings[number] = value
                        self._send('ok')
                else:
                    super()._answer(cmd)

        tool = ToolGCodeSender(make_app())
        tool.build_ui()
        port = SettingsPort()
        tool.grbl.grbl_ser_port = port
        tool.grbl._grbl_connected = True
        tool._grbl_set_ui_connected(True)
        dock = QtWidgets.QDockWidget()
        self.addCleanup(dock.deleteLater)
        tool.app.ui.grbl_console_dock = dock
        tool._console()
        page = tool.ui.configuration
        tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
        self.addCleanup(drop_console_event_filters)
        return tool, port, page

    def test_console_rejects_native_realtime_bytes_even_in_comments(self):
        tool, port, page = self.make_configuration()
        for char in ('\u00a0', '\u2011', '!', '~', '?', '\x18', '\x7f'):
            with self.subTest(char=char):
                tool.ui.grbl_command_entry.set_value('G90 (a%sb)' % char)
                tool.on_grbl_send_command()
                self.assertEqual(port.written, [])

    def test_console_accepts_adapter_text_but_never_a_second_line(self):
        tool, port, page = self.make_configuration()
        for adapter in (None, lambda: None):
            port.prepare_program = adapter
            for separator in ('\r', '\n'):
                tool.ui.grbl_command_entry.set_value('G5000%sG91' % separator)
                tool.on_grbl_send_command()
                self.assertEqual(port.written, [])
        tool.ui.grbl_command_entry.set_value('G90 (café)')
        tool.on_grbl_send_command()
        self.assertEqual([cmd for cmd in port.commands() if cmd != '?'], ['G90 (café)'])

    def test_console_status_uses_negotiated_byte_and_displays_reply(self):
        tool, port, page = self.make_configuration()
        tool.grbl._grbl_top_bit_realtime = True
        port.replies['\ufffd'] = ['<Idle|MPos:1,2,3>']
        replies = []
        tool.console_line_sig.connect(replies.append)
        tool.ui.grbl_command_entry.set_value(' ? ')
        tool.on_grbl_send_command()
        self.assertEqual(port.written, [b'\x80'])
        self.assertIn('<Idle|MPos:1,2,3>', replies)

    def test_padded_console_and_macro_settings_are_read_back(self):
        tool, port, page = self.make_configuration()
        for command in ('$ 013=1', '$0 13=1', '$01(units)3 =1', '$+13=1', '$13.0=1'):
            with self.subTest(command=command):
                tool.grbl._grbl_report_inches = False
                tool.ui.grbl_command_entry.set_value(command)
                tool.on_grbl_send_command()
                self.assertIn(command, port.commands())
                self.assertIs(tool.grbl._grbl_report_inches, True)
        port.written.clear()
        tool.run_macro(['$13.75=0'])
        self.assertIs(tool.grbl._grbl_report_inches, False)
        port.written.clear()
        from appPlugins.ToolGcodeSender.SenderMacros import MacroPage
        buttons = MacroPage(tool)
        self.addCleanup(buttons.deleteLater)
        buttons.buttons()[:] = [{'name': 'Steps', 'tip': '', 'lines': ['$00 1 00=300']}]
        with patch.object(QtWidgets.QMessageBox, 'question', return_value=QtWidgets.QMessageBox.StandardButton.No):
            buttons.run(0)
        self.assertEqual(port.written, [])
        with patch.object(QtWidgets.QMessageBox, 'question', return_value=QtWidgets.QMessageBox.StandardButton.Yes):
            buttons.run(0)
        self.assertIn('$$', port.commands())
        self.assertEqual(tool._grbl_settings[100], 300)
        port.written.clear()
        tool.run_macro(['$0 10=3'])
        self.assertIn('$$', port.commands())

    def test_homing_setting_tracks_console_and_macro(self):
        tool, port, page = self.make_configuration()
        tool.ui.grbl_command_entry.set_value('$22=1')
        tool.on_grbl_send_command()
        self.assertEqual(tool._grbl_settings[22], 1)
        tool.run_macro(['$22=0'])
        self.assertEqual(tool._grbl_settings[22], 0)

    def test_hold_spindle_requires_confirmed_milling_mode(self):
        tool, port, page = self.make_configuration()

        def can_stop():
            tool.grbl._controller_state = 'Hold'
            tool._spindle_on = True
            try:
                return tool._held_spindle_allowed('spindle_off')
            finally:
                tool.grbl._controller_state = 'Idle'

        self.assertFalse(can_stop())
        port.settings['32'] = '0'
        page.refresh_button.click()
        self.assertTrue(can_stop())
        tool.run_macro(['$32=1'])
        self.assertFalse(can_stop())
        tool.ui.grbl_command_entry.set_value('$32=0')
        tool.on_grbl_send_command()
        self.assertTrue(can_stop())
        tool.run_macro(['$32=1', '$101=400'])
        self.assertFalse(can_stop())

    def test_explicit_apply_reads_back_partial_success_and_preserves_string_setting(self):
        tool, port, page = self.make_configuration()
        page.refresh_button.click()
        self.assertEqual(page.table.rowCount(), 4)
        self.assertEqual(page.table.item(3, 2).text(), 'router.local')
        port.written.clear()
        original = port._answer

        def reset_notice(cmd):
            if cmd == '$100=300':
                port._send('[MSG:Reboot required]')
            original(cmd)
        port._answer = reset_notice
        page.table.item(1, 3).setText('300')
        page.table.item(2, 3).setText('400')
        self.assertEqual(port.written, [])
        page.apply_changes()
        self.assertEqual(port.commands(), ['?', '$100=300', '$101=400', '$$'])
        self.assertEqual(page.table.item(1, 2).text(), '300')
        self.assertIn('Reboot required', page.table.item(1, 4).text())
        self.assertEqual(page.table.item(2, 2).text(), '250')
        self.assertIn('error:3', page.table.item(2, 4).text())

    def test_configuration_file_round_trip(self):
        import tempfile
        tool, port, page = self.make_configuration()
        page.refresh_button.click()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, 'settings.txt')
        page.save_to_file(path)
        with open(path, encoding='utf-8') as handle:
            text = handle.read()
        self.assertIn('$100=250', text)
        self.assertIn('$700=router.local', text)
        lines = text.replace('$100=250', '$100=300').replace('$13=0', '$13=1').splitlines()
        lines.sort(key=lambda line: not line.startswith('$100='))
        # an editor that writes a byte-order mark: the changed setting is the first line, right after it
        with open(path, 'w', encoding='utf-8-sig') as handle:
            handle.write('\n'.join(lines) + '\n')
        port.written.clear()
        page.load_from_file(path)
        differing = {page.table.item(row, 0).text() for row in range(page.table.rowCount())
                     if page.table.item(row, 3).text() != page.table.item(row, 2).text()}
        self.assertEqual(differing, {'$100', '$13'})
        self.assertEqual(port.written, [])

    def test_file_access_errors_keep_the_table(self):
        import tempfile
        tool, port, page = self.make_configuration()
        page.refresh_button.click()
        page.table.item(0, 3).setText('77')
        before = [[page.table.item(row, col).text() for col in range(5)] for row in range(page.table.rowCount())]
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        bad = os.path.join(folder.name, 'bad.txt')
        with open(bad, 'wb') as handle:
            handle.write(b'$100=\xff\xfe\n')
        with patch.object(QtWidgets.QMessageBox, 'warning') as warning:
            with patch('builtins.open', side_effect=PermissionError('denied')):
                page.save_to_file(os.path.join(folder.name, 'out.txt'))
            page.load_from_file(bad)
            page.load_from_file(os.path.join(folder.name, 'missing.txt'))
        self.assertEqual(warning.call_count, 3)
        after = [[page.table.item(row, col).text() for col in range(5)] for row in range(page.table.rowCount())]
        self.assertEqual(before, after)

    def test_busy_injection_and_replaced_connection_cannot_write(self):
        tool, port, page = self.make_configuration()
        page.refresh_button.click()
        port.written.clear()
        page.table.item(1, 3).setText('300\n$H')
        page.apply_changes()
        self.assertEqual(port.written, [])
        page.table.item(1, 3).setText('300')
        op = tool.grbl._grbl_reserve('home', motion=True)
        page.apply_changes()
        page.refresh_button.click()
        self.assertEqual(port.written, [])
        tool.grbl._grbl_release(op)
        tool.grbl.grbl_ser_port = type(port)()
        page.apply_changes()
        self.assertEqual(tool.grbl.grbl_ser_port.written, [])

    def test_old_read_result_is_discarded_on_reconnect(self):
        tool, port, page = self.make_configuration()
        tasks = []
        tool.app.worker_task.emit.side_effect = tasks.append
        page.refresh_button.click()
        tool._grbl_set_ui_connected(False)
        tool.grbl.grbl_ser_port = type(port)()
        tool._grbl_set_ui_connected(True)
        tasks[0]['fcn']()
        self.assertEqual(page.table.rowCount(), 0)
        self.assertEqual(tool.grbl.grbl_ser_port.written, [])

    def test_readback_failure_does_not_confirm_or_retry_acknowledged_write(self):
        tool, port, page = self.make_configuration()
        page.refresh_button.click()
        port.written.clear()
        page.table.item(1, 3).setText('300')
        original = port._answer

        def fail_readback(command):
            if command == '$$':
                port._send('error:3')
            else:
                original(command)
        port._answer = fail_readback
        page.apply_changes()
        self.assertEqual(port.settings['100'], '300')
        self.assertEqual(page.table.item(1, 2).text(), '250')
        self.assertIn('Readback failed', page.table.item(1, 4).text())
        port.written.clear()
        page.apply_changes()
        self.assertEqual(port.written, [])

    def test_failed_readback_after_a_report_units_change_never_shows_old_units(self):
        tool, port, page = self.make_configuration()
        page.refresh_button.click()
        original = port._answer

        def fail_readback(command):
            if command == '$$':
                port._send('error:3')
            else:
                original(command)
        port._answer = fail_readback
        page.table.item(0, 3).setText('1')              # $13 = 1: inch reports
        page.apply_changes()
        self.assertEqual(port.settings['13'], '1')
        tool.units = 'MM'
        from appPlugins.Common.grbl.grbl_protocol import parse_grbl_status_report
        tool._on_status_report(parse_grbl_status_report('<Idle|MPos:1.000,2.000,3.000|WCO:0.000,0.000,0.000>'))
        shown = tool.ui.status_label.text()
        self.assertNotIn('X 1.000', shown)
        self.assertIn('position unknown', shown)

    def test_focus_the_command_line_shows_the_console_page(self):
        from appPlugins.ToolGcodeSender import SenderKeys
        tool, port, page = self.make_configuration()
        console = tool._console()
        console.show_page('program')
        self.assertFalse(console.is_page_current(console.page('console')))
        action = next(a for a in SenderKeys.actions() if a.id == 'sender.console_focus')
        action.run(tool, True)
        self.assertTrue(console.is_page_current(console.page('console')))
        entry = tool.ui.grbl_command_entry
        self.assertIs(entry.window().focusWidget(), entry)

    def test_unknown_string_edit_and_external_motion_ownership(self):
        tool, port, page = self.make_configuration()
        self.assertEqual(port.written, [])
        page.refresh_button.click()
        port.written.clear()
        page.table.item(3, 3).setText('new-router.local')
        port.state = 'Run'
        page.apply_changes()
        self.assertEqual(port.commands(), ['?'])
        port.state = 'Idle'
        from appPlugins.Common.grbl.grbl_protocol import parse_grbl_status_report
        tool._on_status_report(parse_grbl_status_report('<Idle|MPos:0,0,0|FS:0,0>'))
        page.update_controls()
        page.refresh_button.click()
        port.written.clear()
        page.apply_changes()
        self.assertEqual(port.commands(), ['?', '$700=new-router.local', '$$'])
        self.assertEqual(page.table.item(3, 2).text(), 'new-router.local')
        tool.grbl._grbl_report_inches = False
        tool.ui.grbl_command_entry.set_value('$13=1')
        tool.on_grbl_send_command()
        self.assertIs(tool.grbl._grbl_report_inches, True)

    def test_acknowledged_value_missing_from_readback_remains_unverified(self):
        tool, port, page = self.make_configuration()
        page.refresh_button.click()
        page.table.item(1, 3).setText('300')
        original = port._answer

        def missing_setting(command):
            original(command)
            if command == '$100=300':
                del port.settings['100']
        port._answer = missing_setting
        page.apply_changes()
        self.assertIn('not reported', page.table.item(1, 4).text().lower())
        self.assertNotEqual(page.table.item(1, 2).text(), '300')


class TestGrblConsole(unittest.TestCase):

    def make_console(self, tool=None):
        if tool is None:
            tool = idle_tool()
        console = GrblConsole(tool)
        self.addCleanup(drop_console_event_filters)
        self.addCleanup(console.deleteLater)
        self.addCleanup(console.close)
        return console

    def selected_lines(self, console):
        return [s.cursor.blockNumber() for s in console.program_view.extraSelections()]

    def attach_console(self, tool):
        dock = QtWidgets.QDockWidget()
        self.addCleanup(dock.deleteLater)
        tool.app.ui.grbl_console_dock = dock
        console = self.make_console(tool)
        dock.setWidget(console)
        tool.stream_progress_sig.emit.side_effect = tool._on_stream_progress
        tool.console_line_sig.emit.side_effect = console.append
        return console

    def test_progress_highlights_acknowledged_line_and_follow_can_be_disabled(self):
        console = self.make_console()
        console.resize(600, 250)
        console.show()
        console.set_program(['G1 X%d' % i for i in range(1000)])
        _qapp.processEvents()
        console.follow_cb.setChecked(False)
        cursor = console.program_view.textCursor()
        cursor.movePosition(QtGui.QTextCursor.MoveOperation.Start)
        console.program_view.setTextCursor(cursor)
        scroll = console.program_view.verticalScrollBar().value()

        console.update_progress(800)
        self.assertEqual(self.selected_lines(console), [799])
        self.assertIn('800 / 1000', console.program_status.text())
        self.assertEqual(console.program_view.textCursor().blockNumber(), 799)
        self.assertEqual(console.program_view.textCursor().selectedText(), 'G1 X799')
        self.assertEqual(console.program_view.verticalScrollBar().value(), scroll)

        console.follow_cb.setChecked(True)
        self.assertEqual(console.program_view.textCursor().blockNumber(), 799)
        self.assertEqual(console.program_view.textCursor().selectedText(), 'G1 X799')
        self.assertGreater(console.program_view.verticalScrollBar().value(), scroll)

    def test_program_page_loads_in_blocks(self):
        console = self.make_console()
        console.set_program(['G1 X%d' % i for i in range(50000)])
        self.assertLessEqual(console.program_view.document().blockCount(), 20000)
        console.update_progress(30000)
        self.assertIn('30000 / 50000', console.program_status.text())
        for _ in range(100):
            if console.program_view.document().blockCount() >= 50000:
                break
            _qapp.processEvents()
        self.assertEqual(console.program_view.document().blockCount(), 50000)
        self.assertEqual(self.selected_lines(console), [29999])
        self.assertEqual(console.program_view.textCursor().selectedText(), 'G1 X29999')

        console.set_program(['G1 X%d' % i for i in range(50000)])
        console.set_program(['G90', 'G91'])
        for _ in range(20):
            _qapp.processEvents()
        self.assertEqual(console.program_view.toPlainText(), 'G90\nG91')

    def test_replace_from_document_change_during_queued_append(self):
        console = self.make_console()
        console.PROGRAM_BLOCK = 1
        console.set_program(['G21', 'G91', 'M30'])
        console.update_progress(1)
        document = console.program_view.document()

        def replace():
            document.contentsChanged.disconnect(replace)
            console.set_program(['G90', 'G0 X5', 'M5'])

        document.contentsChanged.connect(replace)
        for _ in range(4):
            QtCore.QCoreApplication.sendPostedEvents(console, QtCore.QEvent.Type.MetaCall)
        self.assertEqual(console.program_view.toPlainText(), 'G90\nG0 X5\nM5')

    def test_close_during_program_load_and_reopen(self):
        tool = idle_tool()
        dock = QtWidgets.QDockWidget()
        dock.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        old = GrblConsole(tool, parent=dock)
        dock.setWidget(old)
        dock.show()
        old.PROGRAM_BLOCK = 1
        old.set_program(['G1 X1', 'M30'])
        self.assertEqual(old.program_view.toPlainText(), 'G1 X1')

        with patch.object(sys, 'excepthook') as callback_error:
            dock.close()
            QtCore.QCoreApplication.sendPostedEvents(dock, QtCore.QEvent.Type.DeferredDelete)
            reopened = self.make_console(tool)
            reopened.show()
            reopened.PROGRAM_BLOCK = 1
            reopened.set_program(['G90', 'M5'])
            _qapp.processEvents()
        self.assertEqual(reopened.program_view.toPlainText(), 'G90\nM5')
        callback_error.assert_not_called()


    def test_ctrl_and_shift_selection_flash_all_selected_moves(self):
        import numpy as np
        from PyQt6 import QtCore, QtTest
        from tests.test_grbl_view3d import show_tool, SPLIT_ARC_JOB

        tool = show_tool(SPLIT_ARC_JOB, 'send')
        console = self.attach_console(tool)
        tool._console = MagicMock(return_value=console)
        tool.on_show_3d()
        self.addCleanup(tool.view3d.clear)
        dock = tool.app.ui.grbl_console_dock
        dock.resize(600, 300)
        dock.show()
        _qapp.processEvents()

        def click(index, expected, modifier=QtCore.Qt.KeyboardModifier.NoModifier):
            cursor = QtGui.QTextCursor(console.program_view.document().findBlockByNumber(index))
            point = console.program_view.cursorRect(cursor).center() + QtCore.QPoint(2, 0)
            QtTest.QTest.mouseClick(console.program_view.viewport(), QtCore.Qt.MouseButton.LeftButton,
                                   modifier, pos=point)
            self.assertEqual(set(self.selected_lines(console)), expected)
            points = [p for i, a, b, rapid in tool.view3d._segments if i in expected for p in (a, b)]
            np.testing.assert_allclose(tool.view3d.selected.pos, np.array(points).reshape(-1, 3), atol=1e-6)
            self.assertEqual(tool.view3d._selection_timer.isActive(), bool(points))

        ctrl = QtCore.Qt.KeyboardModifier.ControlModifier
        shift = QtCore.Qt.KeyboardModifier.ShiftModifier
        click(3, {3})
        click(4, {3, 4}, ctrl)
        tool.view3d._flash_selection()
        self.assertFalse(tool.view3d.selected.visible)
        click(3, {4}, ctrl)
        self.assertTrue(tool.view3d.selected.visible)
        click(4, {3, 4}, shift)
        click(1, {1, 2, 3}, shift)
        click(4, {4})
        click(4, set(), ctrl)
        click(0, {0})
        click(4, {0, 1, 2, 3, 4}, shift)
        console.clear_program_selection()
        self.assertEqual(self.selected_lines(console), [])
        self.assertFalse(tool.view3d._selection_timer.isActive())

        tool._program_paused = True
        click(3, {3})
        click(4, {3, 4}, ctrl)
        console.update_progress(1, [1])
        self.assertEqual(set(self.selected_lines(console)), {0, 1, 3, 4})
        self.assertEqual(console.program_view.extraSelections()[-1].format.background().color(),
                         QtGui.QColor('#c62828'))
        tool._on_status_report({'state': 'Run'})
        self.assertEqual(set(self.selected_lines(console)), {0, 1})
        self.assertFalse(tool.view3d._selection_timer.isActive())
        console.set_program(['G90'])
        self.assertEqual(self.selected_lines(console), [])

    def test_preview_console_and_manual_plot_selection_share_prepared_lines(self):
        import numpy as np
        from tests.test_grbl_view3d import show_tool, SPLIT_ARC_JOB

        for mode in ('send', 'split'):
            with self.subTest(mode=mode):
                tool = show_tool(SPLIT_ARC_JOB, mode)
                console = self.attach_console(tool)
                tool._console = MagicMock(return_value=console)
                tool.on_show_3d()
                self.assertEqual(console.program_view.toPlainText().splitlines(), tool.job_lines)
                index = tool.view3d._segments[0][0]
                console.program_line_selected.emit(index)
                expected = [p for i, a, b, rapid in tool.view3d._segments if i == index for p in (a, b)]
                np.testing.assert_allclose(tool.view3d.selected.pos, expected)
                console.program_line_selected.emit(len(tool.job_lines) - 1)
                self.assertEqual(tool.view3d.selected.pos.shape, (2, 3))
                console.program_line_selected.emit(0)
                self.assertEqual(tool.view3d.selected.pos.shape, (0, 3))

    def test_paused_selection_preserves_green_progress_and_resume_clears_red(self):
        from tests.test_grbl_view3d import show_tool, SPLIT_ARC_JOB

        tool = show_tool(SPLIT_ARC_JOB, 'send')
        console = self.attach_console(tool)
        tool._console = MagicMock(return_value=console)
        tool.on_show_3d()
        op = tool.grbl._grbl_reserve('stream', motion=True)
        self.addCleanup(tool.grbl._grbl_release, op)
        tool._on_status_report({'state': 'Run'})
        tool._on_stream_progress(4, 5)
        console.program_line_selected.emit(4)
        self.assertEqual(tool.view3d.selected.pos.shape, (0, 3))
        self.assertEqual(console.program_view.textCursor().blockNumber(), 3)
        tool._on_status_report({'state': 'Hold:0'})
        console.program_line_selected.emit(4)
        self.assertEqual(tool.view3d.selected.pos.shape, (2, 3))
        accepted = tool.view3d.accepted.pos.copy()
        console.program_line_selected.emit(3)
        self.assertGreater(tool.view3d.selected.pos.shape[0], 2)
        tool._on_preview_ready(tool.preview_ready_sig.emit.call_args.args[0])
        self.assertEqual(tool.view3d.selected.pos.shape, accepted.shape)
        self.assertEqual(tool.view3d.accepted.pos.shape, accepted.shape)
        tool._on_stream_progress(5, 5)
        self.assertEqual(tool.view3d.selected.pos.shape, accepted.shape)
        self.assertEqual(tuple(tool.view3d.accepted.color), (0.1, 0.7, 0.3, 1.0))
        tool._on_status_report({'state': 'Run'})
        self.assertEqual(tool.view3d.selected.pos.shape, (0, 3))
        self.assertEqual(console.program_view.textCursor().blockNumber(), 4)

    def test_start_rebuilds_plot_from_stream_program_and_clears_manual_selection(self):
        from appPlugins.Common.gcode_segment import parse_toolpath
        from tests.test_grbl_view3d import show_tool, SPLIT_ARC_JOB

        tool = show_tool(SPLIT_ARC_JOB, 'split')
        console = self.attach_console(tool)
        tool._console = MagicMock(return_value=console)
        tool.on_show_3d()
        tool.view3d.set_toolpath([(0, (100, 100, 0), (200, 200, 0), False)])
        tool.view3d.set_selected_line(0)
        tool._program_paused = True
        tool.on_start()
        self.assertEqual(tool.view3d._segments, parse_toolpath(tool.job_lines))
        self.assertEqual(tool.view3d.selected.pos.shape, (0, 3))
        self.assertFalse(tool._program_paused)
        self.assertEqual(console.program_view.toPlainText().splitlines(), tool.job_lines)

    def test_a_hidden_console_of_an_inactive_plugin_filters_no_app_event(self):
        class Counting(GrblConsole):
            calls = 0

            def eventFilter(self, obj, event):
                if obj is other:
                    Counting.calls += 1
                return super().eventFilter(obj, event)

        other = QtWidgets.QWidget()
        self.addCleanup(other.deleteLater)
        tool = idle_tool()
        console = Counting(tool)
        self.addCleanup(console.deleteLater)
        self.addCleanup(drop_console_event_filters)
        QtWidgets.QApplication.sendEvent(other, QtCore.QEvent(QtCore.QEvent.Type.User))
        self.assertEqual(Counting.calls, 0)
        # the active plugin needs the filter (the Tab jog shortcut works with the dock hidden)
        tool.__dict__['_plugin_active'] = True
        console.sync_event_filter()
        QtWidgets.QApplication.sendEvent(other, QtCore.QEvent(QtCore.QEvent.Type.User))
        self.assertEqual(Counting.calls, 1)
        tool.__dict__['_plugin_active'] = False
        console.sync_event_filter()
        QtWidgets.QApplication.sendEvent(other, QtCore.QEvent(QtCore.QEvent.Type.User))
        self.assertEqual(Counting.calls, 1)

    def test_program_stays_read_only_with_editor_shortcuts(self):
        from PyQt6 import QtCore, QtTest

        console = self.make_console()
        console.set_program(['G21', 'G1 X2'])
        console.program_view.selectAll()
        QtTest.QTest.keyClicks(console.program_view, '(edited)')
        QtTest.QTest.keyClick(console.program_view, QtCore.Qt.Key.Key_Slash,
                             QtCore.Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(console.program_view.toPlainText(), 'G21\nG1 X2')

    def test_outside_click_clears_manual_selection_and_flashing(self):
        from PyQt6 import QtCore, QtTest
        from tests.test_grbl_view3d import show_tool, SPLIT_ARC_JOB

        tool = show_tool(SPLIT_ARC_JOB, 'send')
        console = self.attach_console(tool)
        tool._console = MagicMock(return_value=console)
        tool.on_show_3d()
        self.addCleanup(tool.view3d.clear)
        dock = tool.app.ui.grbl_console_dock
        dock.resize(600, 300)
        dock.show()
        outside = QtWidgets.QLabel('Outside the program')
        self.addCleanup(outside.deleteLater)
        _qapp.processEvents()
        index = tool.view3d._segments[0][0]
        for paused in (False, True):
            tool._program_paused = paused
            tool._on_stream_progress(4, len(tool.job_lines))
            for target in (console.follow_cb, outside):
                cursor = QtGui.QTextCursor(console.program_view.document().findBlockByNumber(index))
                point = console.program_view.cursorRect(cursor).center() + QtCore.QPoint(2, 0)
                QtTest.QTest.mouseClick(console.program_view.viewport(), QtCore.Qt.MouseButton.LeftButton,
                                       pos=point)
                self.assertTrue(console.program_view.textCursor().hasSelection())
                self.assertGreater(tool.view3d.selected.pos.size, 0)
                accepted = tool.view3d.accepted.pos.copy()
                QtTest.QTest.mouseClick(target, QtCore.Qt.MouseButton.LeftButton)
                _qapp.processEvents()
                self.assertFalse(console.program_view.textCursor().hasSelection())
                self.assertEqual(tool.view3d.selected.pos.shape, (0, 3))
                self.assertFalse(tool.view3d._selection_timer.isActive())
                self.assertEqual(tool.view3d.accepted.pos.tolist(), accepted.tolist())

        console.program_line_selected.emit(index)
        dock.hide()
        self.assertFalse(tool.view3d._selection_timer.isActive())

    def test_new_program_clears_progress_and_errors_but_keeps_log(self):
        console = self.make_console()
        console.append('error:20')
        console.set_program(['G21', 'G1 X1'])
        console.update_progress(2, [1])
        self.assertIn(1, self.selected_lines(console))
        console.set_program(['G90'])
        self.assertEqual(self.selected_lines(console), [])
        self.assertIn('0 / 1', console.program_status.text())
        self.assertEqual(console.log_view.toPlainText(), 'error:20')

    def test_stream_loads_prepared_lines_before_worker_and_tracks_replies(self):
        tool = make_stream_tool(CheckFake(), source='(header)\nG21\nG90\nG1 X2\nM2\n')
        console = self.attach_console(tool)
        run_worker = tool.app.worker_task.emit.side_effect

        def worker(task):
            self.assertEqual(console.program_view.toPlainText().splitlines(), tool.job_lines)
            self.assertEqual(self.selected_lines(console), [])
            run_worker(task)

        tool.app.worker_task.emit.side_effect = worker
        tool.on_start()
        self.assertEqual(self.selected_lines(console), [len(tool.job_lines) - 1])
        self.assertIn('4 / 4', console.program_status.text())
        self.assertIn('ok', console.log_view.toPlainText())

    def test_source_changes_reload_program_and_clear_missing_source(self):
        from tests.test_grbl_frame import patch_object_changed

        tool = make_stream_tool(CheckFake())
        patch_object_changed(tool)
        console = self.attach_console(tool)
        for source, expected in (('(header)\nG21\nG1 X3\n', ['G21', 'G1 X3']),
                                 ('G90\nG1 X8\n', ['G90', 'G1 X8']), ('', []), (None, [])):
            with self.subTest(source=source):
                target = fake_job(source_file=source)
                tool.app.collection.get_by_name.return_value = target if source is not None else None
                console.tabs.setCurrentIndex(1)
                tool.on_object_changed()
                self.assertEqual(console.program_view.toPlainText().splitlines(), expected)
                self.assertEqual(console.tabs.currentIndex(), 1)     # a new program does not change the page
                self.assertEqual(self.selected_lines(console), [])

    def edit_program(self, console, old, new):
        console.edit_button.click()
        console.program_view.setPlainText(console.program_view.toPlainText().replace(old, new))
        console.apply_button.click()

    def test_edited_program_is_streamed(self):
        from tests.test_grbl_frame import patch_object_changed

        fake = CheckFake()
        tool = make_stream_tool(fake, source='G21\nG1 X1 F100\n')
        patch_object_changed(tool)
        console = self.attach_console(tool)
        tool.on_object_changed()
        target = tool.app.collection.get_by_name.return_value

        def streamed():
            before = len(fake.commands())
            tool.on_start()
            return ' '.join(fake.commands()[before:])

        self.edit_program(console, 'G1 X1', 'G1 X5')
        self.assertIn('Edited', console.edit_status.text())
        self.assertEqual(target.source_file, 'G21\nG1 X1 F100\n')           # the object is not changed
        sent = streamed()
        self.assertIn('G1 X5', sent)
        self.assertNotIn('G1 X1', sent)
        console.revert_button.click()
        sent = streamed()
        self.assertIn('G1 X1', sent)
        self.assertNotIn('G1 X5', sent)
        # a new G-code of the object drops the edit
        self.edit_program(console, 'G1 X1', 'G1 X5')
        target.source_file = 'G21\nG1 X2 F100\n'
        tool.on_object_changed()
        sent = streamed()
        self.assertIn('G1 X2', sent)
        self.assertNotIn('G1 X5', sent)

        # an edit that is not applied refuses the Start and stays in the view, also after an option change
        console.edit_button.click()
        console.program_view.setPlainText('G21\nG1 X7 F100\n')
        tool._job_preview_options_changed()
        tool.app.inform.emit.reset_mock()
        self.assertEqual(streamed(), '')
        self.assertIn('not applied', str(tool.app.inform.emit.call_args_list))
        self.assertIn('G1 X7', console.program_view.toPlainText())
        with patch('appPlugins.ToolGcodeSender.Sender.FCFileSaveDialog.get_saved_filename') as ask_file:
            tool._write_levelled_gcode()
        ask_file.assert_not_called()                                # no file of the text that is not shown
        console.edit_button.click()

        # the same for the G-code editor of the object
        editor = MagicMock(gcode_obj=target)
        editor.ui.gcode_editor_tab.code_editor.toPlainText.return_value = 'G21\nG1 X9 F100\n'
        tool.app.call_source, tool.app.gcode_editor = 'gcode_editor', editor
        tool.app.inform.emit.reset_mock()
        self.assertEqual(streamed(), '')
        self.assertIn('G-code editor', str(tool.app.inform.emit.call_args_list))
        tool.app.call_source = 'app'

        # an edit does not stay over a new G-code of the object: the view shows the new text
        console.edit_button.click()
        console.program_view.setPlainText('G21\nG1 X7 F100\n')
        target.source_file = 'G21\nG1 X3 F100\n'
        tool._on_object_source_changed(target)
        self.assertFalse(console.edit_button.isChecked())
        self.assertEqual(console.program_view.toPlainText().splitlines(), ['G21', 'G1 X3 F100'])

        # during an operation a refused object change keeps the object of the program view
        tool.job_target_name = 'stale'
        op = tool.grbl._grbl_reserve('home', motion=True)
        self.addCleanup(tool.grbl._grbl_release, op)
        tool.on_object_changed()
        tool.ui.object_combo.set_value.assert_called_with(target.obj_options['name'])

    def test_apply_without_edits_keeps_raw_source_not_the_preview(self):
        source = '(header)\nG21\n\n/ G1 X2 F100\n(MP:FIXED BEGIN toolchange)\nG0 X4 Y4\n(MP:FIXED END)\nM1\n'
        tool = make_stream_tool(CheckFake(), source=source)
        console = self.attach_console(tool)
        console.set_program(['G21', 'G1 X999 Y999'])
        console.edit_button.click()
        self.assertEqual(console.program_view.toPlainText(), source)
        console.apply_button.click()
        self.assertEqual(tool._job_text(tool._target()), source)

    def test_edit_waits_for_a_program_that_is_still_loading(self):
        tool = make_stream_tool(CheckFake())
        tool._target().source_file = '\n'.join('G1 X%d' % i for i in range(50000))
        console = self.attach_console(tool)
        console.update_edit_controls()
        console.set_program(['G1 X%d' % i for i in range(50000)])
        loaded = console.program_view.document().blockCount()
        self.assertLess(loaded, 50000)
        console.edit_button.click()
        # no synchronous bulk load: the click loads at most 1 more block
        self.assertLessEqual(console.program_view.document().blockCount(), loaded + console.PROGRAM_BLOCK)
        self.assertTrue(console.program_view.isReadOnly())
        self.assertFalse(console.apply_button.isEnabled())
        self.assertIn('Loading the program', console.edit_status.text())
        for _ in range(100):
            if not console.program_view.isReadOnly():
                break
            _qapp.processEvents()
        self.assertFalse(console.program_view.isReadOnly())
        self.assertEqual(console.program_view.document().blockCount(), 50000)
        self.assertTrue(console.apply_button.isEnabled())
        self.assertEqual(console.edit_status.text(), '')

    def test_edit_is_refused_during_an_operation(self):
        tool = make_stream_tool(CheckFake())
        console = self.attach_console(tool)
        console.update_edit_controls()
        self.assertTrue(console.edit_button.isEnabled())
        op = tool.grbl._grbl_reserve('stream', motion=True)
        self.addCleanup(tool.grbl._grbl_release, op)
        console.update_edit_controls()
        self.assertFalse(console.edit_button.isEnabled())

    def test_click_in_edit_mode_places_the_cursor(self):
        from PyQt6 import QtCore, QtTest

        tool = make_stream_tool(CheckFake(), source='G21\nG1 X10 Y20 F100\n')
        console = self.attach_console(tool)
        console.set_program(['G21', 'G1 X10 Y20 F100'])
        console.resize(600, 250)
        console.show()
        _qapp.processEvents()
        console.edit_button.click()
        self.assertFalse(console.program_view.isReadOnly())
        cursor = QtGui.QTextCursor(console.program_view.document().findBlockByNumber(1))
        cursor.setPosition(cursor.position() + 4)                  # before the X10 digits
        point = console.program_view.cursorRect(cursor).center()
        QtTest.QTest.mouseClick(console.program_view.viewport(), QtCore.Qt.MouseButton.LeftButton, pos=point)
        QtTest.QTest.keyClicks(console.program_view, '9')
        self.assertEqual(console.program_view.toPlainText().split('\n')[1], 'G1 X910 Y20 F100')

    def test_edited_program_is_levelled(self):
        tool, target = make_levelled_stream_tool(CheckFake())
        console = self.attach_console(tool)
        tool._reload_console_program(target)
        self.edit_program(console, 'G01 X3.0000 Y1.0000', 'G01 X3.0000 Y2.5000')
        tool.on_start()
        edited = [line for line in tool.job_lines if 'Y2.5' in line]
        self.assertTrue(edited)
        self.assertTrue(all('Z' in line for line in edited))

    def test_source_change_does_not_replace_a_running_stream_display(self):
        from tests.test_grbl_frame import patch_object_changed

        tool = make_stream_tool(CheckFake())
        patch_object_changed(tool)
        console = self.attach_console(tool)
        console.set_program(['G21', 'G1 X2'])
        console.update_progress(1)
        op = tool.grbl._grbl_reserve('stream', motion=True)
        self.assertIsNotNone(op)
        self.addCleanup(tool.grbl._grbl_release, op)
        tool.on_object_changed()
        self.assertEqual(console.program_view.toPlainText(), 'G21\nG1 X2')
        self.assertEqual(self.selected_lines(console), [0])

    def test_errors_highlight_stream_rows_instead_of_source_line_numbers(self):
        for check_mode in (False, True):
            with self.subTest(check_mode=check_mode):
                fake = CheckFake(replies={'G1': ['error:20']})
                tool = make_stream_tool(fake, source='(header)\nG21\nG90\nG1 X1\nG1 X2\nM2\n',
                                        check_mode=check_mode)
                console = self.attach_console(tool)
                tool.on_start()
                rows = self.selected_lines(console)
                error_rows = [s.cursor.blockNumber() for s in console.program_view.extraSelections()
                              if s.format.background().color() == QtGui.QColor('#c62828')]
                self.assertEqual(error_rows, [2, 3] if check_mode else [2])
                self.assertIn(2, rows)
                self.assertIn('error:20', console.log_view.toPlainText())

    def test_ecut_dialog_sensor_home_sends_the_home_command(self):
        from tests.test_levelling_tool import make_audit_tool, run_worker

        class Dialog(QtWidgets.QDialog):
            apply_requested = QtCore.pyqtSignal(dict)
            calibration_requested = QtCore.pyqtSignal(str, float, float, int)
            output_requested = QtCore.pyqtSignal(int, bool)
            stop_requested = QtCore.pyqtSignal()
            reference_requested = QtCore.pyqtSignal(list)
            sensor_home_requested = QtCore.pyqtSignal()

            def __init__(self, result, parent=None):
                super().__init__()

            def set_machine_profile(self, profile):
                pass

        tool = make_audit_tool()
        fake = FakeGrbl()
        tool.grbl.grbl_ser_port = fake
        tool.grbl._grbl_connected = True
        tool._ecut_motion_io_timer = MagicMock()
        tool._refresh_ecut_motion_io = MagicMock()
        with patch('appPlugins.ToolGcodeSender.SenderMotion.EcutMotionDialog', Dialog):
            tool._on_ecut_motion_result((fake, None, 'load', {'revision': 1}, None))
        dialog = tool._ecut_motion_dialog
        self.addCleanup(dialog.deleteLater)
        dialog.sensor_home_requested.emit()
        run_worker(tool)
        self.assertIn('$H', fake.commands())


class DockJogFake:
    """A connected controller with native continuous jog, without a serial port."""

    def __init__(self):
        self.is_open = True
        self.started = []
        self.stopped = 0
        self.refreshed = 0
        self.written = []

    def start_jog(self, axis, direction, feed):
        self.started.append((axis, direction, feed))

    def refresh_jog(self):
        self.refreshed += 1
        return True

    def stop_jog(self):
        self.stopped += 1

    def write(self, data):
        self.written.append(data)
        return len(data)

    def close(self):
        self.is_open = False

    def reset_input_buffer(self):
        pass


class NativeJogFake:
    """Serial-only GRBL: ok accepts motion; only a later status confirms completion."""

    def __init__(self, banner=b"Grbl 1.1h ['$' for help]\n"):
        self.is_open = True
        self.banner = banner
        self.written = []
        self.replies = queue.Queue()
        self.replies.put(banner)
        self._read_buffer = b''
        self.busy_until = 0
        self.overlap = False
        self.silent = False
        self.alarm = False

    def readlines(self):
        return self.read(self.in_waiting).splitlines(keepends=True)

    @property
    def in_waiting(self):
        with self.replies.mutex:
            return len(self._read_buffer) + sum(len(reply) for reply in self.replies.queue)

    def read(self, size=1):
        data = b''
        while len(data) < size:
            if not self._read_buffer:
                try:
                    self._read_buffer = self.replies.get(timeout=0.01)
                except queue.Empty:
                    break
            count = min(size - len(data), len(self._read_buffer))
            data += self._read_buffer[:count]
            self._read_buffer = self._read_buffer[count:]
        return data

    def readline(self):
        data = b''
        while not data.endswith(b'\n'):
            byte = self.read(1)
            if not byte:
                break
            data += byte
        return data

    def write(self, data):
        self.written.append(data)
        if data.startswith(b'$J'):
            self.overlap |= time.monotonic() < self.busy_until
            self.busy_until = time.monotonic() + 0.2
            if not self.silent:
                reply = b'error:15\n' if getattr(self, 'refuse', False) else b'ok\n'
                self.replies.put(b'ALARM:1\n' if self.alarm else reply)
        elif data == b'?':
            if not self.silent:
                state = 'Jog' if time.monotonic() < self.busy_until else 'Idle'
                self.replies.put(('<%s|MPos:0,0,0>\n' % state).encode())
        elif data == b'\x85':
            self.busy_until = 0
        return len(data)

    def close(self):
        self.is_open = False

    def reset_input_buffer(self):
        self._read_buffer = b''
        while not self.replies.empty():
            self.replies.get_nowait()


class TestDockedJogPage(unittest.TestCase):
    """The Sender's one set of jog controls, mounted in the console dock and reached with Tab."""

    def setUp(self):
        from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
        from tests.test_camera_calibration import make_public_app

        self.app = make_public_app()
        self.window = QtWidgets.QMainWindow()
        self.addCleanup(self.window.deleteLater)
        self.dock = QtWidgets.QDockWidget(self.window)
        self.window.addDockWidget(QtCore.Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
        self.app.ui.grbl_console_dock = self.dock
        self.app.ui.notebook = QtWidgets.QTabWidget(self.window)
        self.app.ui.plugin_tab = QtWidgets.QWidget(self.app.ui.notebook)
        self.app.ui.notebook.addTab(self.app.ui.plugin_tab, 'Plugin')
        for index in range(2):
            self.app.ui.notebook.addTab(QtWidgets.QWidget(self.app.ui.notebook), 'page %d' % index)
        self.app.ui.notebook.setCurrentWidget(self.app.ui.plugin_tab)
        self.window.setCentralWidget(self.app.ui.notebook)
        self.app.options['tools_grbl_console_visible'] = True
        self.tool = ToolGCodeSender(self.app)
        with patch('appPlugins.Common.levelling_core.ShapeCollection'), \
                patch('appPlugins.ToolGcodeSender.SenderCameraUI.QMediaDevices.videoInputs',
                      return_value=[]):
            self.tool.run()
        self.tool._status_poll_timer.stop()
        self.tool.app.worker_task.emit.side_effect = lambda task: None
        self.window.show()
        _qapp.processEvents()

    def tearDown(self):
        tool = self.tool
        tool.grbl._grbl_port_ready = lambda: False
        if tool.grbl._grbl_op is not None:
            tool.grbl._grbl_release(tool.grbl._grbl_op)
        tool.on_plugin_cleanup()
        tool.close()
        tool.deleteLater()
        drop_console_event_filters()
        _qapp.processEvents()

    def console(self):
        return self.dock.widget()

    def show_jog_page(self):
        self.dock.show()
        self.dock.raise_()
        self.console().expand_jog()
        if self.tool.view3d is None:
            self.show_plot()    # the jog pad is a section of the Plot 3D overlay

    def fresh_tool(self):
        """Tear the current panel down and build a fresh one for the next subtest."""
        self.tearDown()
        self.window.hide()
        self.setUp()

    def test_dock_is_visible_after_run_and_follows_the_machine_panel_checkbox(self):
        cb = self.tool.ui.console_cb
        self.assertTrue(self.dock.isVisible())
        self.assertTrue(cb.isVisible())
        cb.set_value(False)
        self.assertFalse(self.dock.isVisible())
        cb.set_value(True)
        self.assertTrue(self.dock.isVisible())
        self.assertTrue(self.console().jog_block_visible())
        self.dock.hide()
        self.assertFalse(cb.isChecked())
        self.assertFalse(self.tool.session_option('tools_grbl_console_visible'))
        self.dock.show()
        self.assertTrue(cb.isChecked())
        self.assertTrue(self.tool.session_option('tools_grbl_console_visible'))

    def test_a_normal_build_offers_only_virtual_controllers_and_keeps_a_saved_physical_one(self):
        self.app.options['tools_grbl_controller'] = 'grblhal'
        with patch.dict(os.environ), patch('appPlugins.Common.levelling_core.ShapeCollection'):
            os.environ.pop('FLATCAM_SENDER_DEV', None)
            self.tool.set_tool_ui()
            ui = self.tool.ui
            combo = ui.controller_combo
            self.assertEqual(combo.currentData(), 'virtual_grblhal')
            for value in ('grbl', 'grblhal', 'ecut'):
                self.assertFalse(combo.model().item(combo.findData(value)).isEnabled(), value)
            self.assertFalse(ui.virtual_only_label.isHidden())
            # a worker thread asks the stored choice: it can not open a physical port in this build either
            import threading
            self.tool._physical_connection_selected = True
            allowed = []
            worker = threading.Thread(target=lambda: allowed.append(self.tool._physical_connection_allowed()))
            worker.start()
            worker.join(5)
            self.assertEqual(allowed, [False])
            self.assertFalse(ui.camera_widget.preview_controls.isEnabled())
            self.assertIn('FLATCAM_SENDER_DEV', ui.camera_widget.preview_controls.toolTip())
            self.tool._save_connection_settings()
            combo.setCurrentIndex(combo.findData('virtual_ecut'))
            self.assertEqual(self.tool.session_option('tools_grbl_controller'), 'virtual_ecut')
            self.assertEqual(self.app.options['tools_grbl_controller'], 'grblhal')     # a developer's choice stays
        with patch('appPlugins.Common.levelling_core.ShapeCollection'):
            self.tool.set_tool_ui()
        self.assertTrue(self.tool.ui.virtual_only_label.isHidden())
        self.assertTrue(self.tool.ui.controller_combo.model().item(0).isEnabled())

    def test_a_running_job_keeps_its_panel_object_and_units_and_the_quit_asks(self):
        from appMain import App
        from appHandlers.appLifecycle import AppLifecycle
        from appHandlers.appUnits import convert_project_units
        from tests.test_levelling_tool import FakeGrbl

        self.connect(FakeGrbl())
        self.assertIsNotNone(self.tool.grbl._grbl_reserve('stream', motion=True))
        app = self.app
        app.grbl_sender_tool = self.tool
        app.headless = False
        ui = self.tool.ui
        self.tool.job_lines = ['G1 X1 F100']
        # the panel with Hold, Resume and Stop does not close (run() toggle, tab close, another plugin)
        self.assertEqual(App.decide_machine(app, 'panel'), 'cancel')
        # "Open in G-code Sender" of another object and a new object in the combo keep the job
        self.tool.run(toggle=False, cncjob=MagicMock())
        self.tool.on_object_changed()
        self.assertIs(self.tool.ui, ui)
        self.assertEqual(self.tool.job_lines, ['G1 X1 F100'])
        self.assertTrue(self.dock.isVisible())
        # another panel took the tab: the job keeps its height map and pendant, and reopening keeps the UI
        self.tool.levelling.al_heights_valid = True
        pendant = self.tool._pendant = MagicMock()
        self.app.ui.plugin_scroll_area.takeWidget()
        self.tool.on_plugin_cleanup()
        self.assertTrue(self.tool.levelling.al_heights_valid)
        pendant.stop.assert_not_called()
        self.tool._pendant = None
        with patch('appPlugins.Common.levelling_core.ShapeCollection'):
            self.tool.run(toggle=False)
        self.assertIs(self.tool.ui, ui)
        self.assertEqual(self.tool.job_lines, ['G1 X1 F100'])
        self.assertIs(self.app.ui.plugin_scroll_area.widget(), self.tool)
        # no units conversion under a running job
        app.call_source = 'app'
        app.projects.is_busy.return_value = False
        app.options['units'] = 'MM'
        refusals = []
        self.assertEqual(convert_project_units(app, 'IN', interactive=False, on_error=refusals.append), 'fail')
        self.assertIn('job', refusals[0])
        # the quit stops the machine: it asks first, and No (the default) keeps the application open
        no = QtWidgets.QMessageBox.StandardButton.No
        with patch('PyQt6.QtWidgets.QMessageBox.question', return_value=no) as ask:
            self.assertIs(AppLifecycle(app).quit_application(), False)
        self.assertEqual(ask.call_args.args[4], no)
        # a restart and the updater stop the machine too: same question, default No
        with patch('PyQt6.QtWidgets.QMessageBox.question', return_value=no) as ask, \
                patch('appTranslation.restart_program') as restart:
            self.assertIs(AppLifecycle(app).on_app_restart(), False)
            restart.assert_not_called()
            self.assertIs(App._updater_shutdown_preflight(app), False)
        self.assertEqual(ask.call_count, 2)
        # a Tcl command or a project switch asks nobody: a running job still refuses the reset
        self.assertEqual(App.decide_machine(app, 'project', ask=False), 'cancel')
        self.assertEqual(App.decide_machine(app, 'reset', ask=False, final=True), 'keep')
        # the CNCJob of the job is neither deleted nor renamed
        from appHandlers.appObjectOps import AppObjectOps
        ops = SimpleNamespace(app=app)
        self.tool.job_target_name = 'job1'
        job = SimpleNamespace(kind='cncjob', obj_options={'name': 'job1'})
        other = SimpleNamespace(kind='cncjob', obj_options={'name': 'job2'})
        self.assertTrue(AppObjectOps.sender_job_uses(ops, [job]))
        self.assertFalse(AppObjectOps.sender_job_uses(ops, [other]))

    def test_a_running_job_stops_a_restart_setting_and_every_delete_or_rename_of_its_object(self):
        from appObjects.ObjectCollection import ObjectCollection
        from appHandlers.appObjectOps import AppObjectOps
        from appGUI.preferences.general.GeneralGUIPrefGroupUI import GeneralGUIPrefGroupUI
        from tests.test_levelling_tool import FakeGrbl

        self.connect(FakeGrbl())
        self.assertIsNotNone(self.tool.grbl._grbl_reserve('stream', motion=True))
        app = self.app
        app.grbl_sender_tool = self.tool
        app.headless = False
        self.tool.job_target_name = 'job1'
        no = QtWidgets.QMessageBox.StandardButton.No
        yes = QtWidgets.QMessageBox.StandardButton.Yes
        # the font size asks before it stores the setting, and No stores nothing and restarts nothing
        with patch('PyQt6.QtWidgets.QMessageBox.question', return_value=no) as ask, \
                patch('appGUI.preferences.general.GeneralGUIPrefGroupUI.QSettings') as settings, \
                patch('appGUI.preferences.general.GeneralGUIPrefGroupUI.restart_program') as restart:
            GeneralGUIPrefGroupUI.handle_font_size(app, 12)
            settings.assert_not_called()
            restart.assert_not_called()
        with patch('PyQt6.QtWidgets.QMessageBox.question', return_value=yes) as ask, \
                patch('appGUI.preferences.general.GeneralGUIPrefGroupUI.QSettings'), \
                patch('appGUI.preferences.general.GeneralGUIPrefGroupUI.restart_program') as restart:
            GeneralGUIPrefGroupUI.handle_font_size(app, 12)
            self.assertEqual(ask.call_count, 1)
            restart.assert_called_once_with(app=app, confirmed=True)
        # the Project tree rename and the delete paths of the collection refuse the CNCJob of the job
        job = SimpleNamespace(kind='cncjob', obj_options={'name': 'job1'})
        collection = SimpleNamespace(app=SimpleNamespace(
            object_ops=SimpleNamespace(sender_job_uses=lambda objects: AppObjectOps.sender_job_uses(
                SimpleNamespace(app=app), objects)),
            inform=MagicMock()), get_by_name=lambda name: job, get_list=lambda: [job])
        collection._refuse_job_object = lambda objects: ObjectCollection._refuse_job_object(collection, objects)
        self.assertEqual(ObjectCollection.rename_object(collection, job, 'other'), 'job1')
        self.assertEqual(job.obj_options['name'], 'job1')
        self.assertEqual(ObjectCollection.delete_by_name(collection, 'job1'), 'fail')
        self.assertEqual(ObjectCollection.delete_all(collection), 'fail')
        ops = SimpleNamespace(app=app, inform=MagicMock())
        ops.sender_job_uses = lambda objects: AppObjectOps.sender_job_uses(ops, objects)
        self.assertEqual(AppObjectOps.delete_objects_now(ops, [job]), 'fail')
        # an undo or redo of a rename as well
        from appHandlers.appHistory import HistoryError, HistoryManager
        with self.assertRaises(HistoryError):
            HistoryManager.rename(SimpleNamespace(app=SimpleNamespace(object_ops=ops), collection=collection),
                                  SimpleNamespace(kind='cncjob', obj_options={'name': 'job1'}), 'other')

    def test_an_uploaded_ecut_program_shows_the_line_that_runs_and_plot_3d_stays_open(self):
        from tests.test_levelling_tool import FakeGrbl

        fake = FakeGrbl()
        # all 4 lines get 'ok' at the upload; the controller still runs the 2nd one
        fake.prepare_program = lambda lines: None
        fake.get_queue_state = lambda: {
            'idle': False, 'program': True, 'program_line': 2, 'program_lines': 4, 'lines_waiting': 0,
            'blocks_waiting': 0, 'blocks_active': 1, 'records_unsent': 0, 'board_queued': True}
        self.connect(fake)
        self.app.area_3d_tab = QtWidgets.QWidget(self.window)
        self.show_plot()
        op = self.tool.grbl._grbl_reserve('stream', motion=True)
        # the tab with Stop and E-Stop does not close during a job, also outside of the stream lock
        self.assertFalse(self.app.area_3d_tab.confirm_close())
        lines = ['G1 X1 F100', 'G1 X2', 'G1 X3', 'G1 X4']
        self.tool._grbl_stream_run(op, lines, [1, 2, 3, 4], False, .01)
        self.tool._flush_stream_ui(drain=True)
        self.assertEqual(self.tool.ui.progress_bar.value(), 25)
        self.tool.grbl._grbl_release(op)
        self.assertTrue(self.app.area_3d_tab.confirm_close())

    def test_tab_shortcut_toggles_the_panel_without_changing_the_jog_section(self):
        from appPlugins.ToolGcodeSender import SenderKeys

        self.connect(DockJogFake())
        action = next(action for action in SenderKeys.actions() if action.default == 'Tab')
        self.show_jog_page()
        action.run(self.tool, True)
        self.assertFalse(self.dock.isVisible())
        self.assertFalse(self.tool.ui.console_cb.isChecked())
        action.run(self.tool, True)
        self.assertTrue(self.dock.isVisible())
        self.assertTrue(self.tool.ui.console_cb.isChecked())

    def test_plugin_hide_and_a_virtual_controller_keep_the_saved_settings(self):
        options = self.app.options
        self.tool.hide_console()
        _qapp.processEvents()
        self.assertTrue(self.tool.session_option('tools_grbl_console_visible'))
        options.update(tools_grbl_controller='virtual_grbl', tools_grbl_network_host='192.168.7.9',
                       tools_grbl_network_port=8023, tools_grbl_connection='network')
        self.tool._restore_connection_settings()
        self.tool.ui.controller_combo.setCurrentIndex(self.tool.ui.controller_combo.findData('grblhal'))
        self.tool._save_connection_settings()
        self.assertEqual(tuple(self.tool.session_option('tools_grbl_' + key)
                               for key in ('network_host', 'network_port', 'connection')),
                         ('192.168.7.9', 8023, 'network'))

    def test_simulation_shows_the_work_position_and_the_line_that_failed(self):
        tool = self.tool
        self.show_plot()
        dro = tool.view3d.dro
        dialog = SimpleNamespace(controller=SimpleNamespace(paused=False, position=(0, 0, 0)), wco=None, units='IN',
                                 pause_button=MagicMock(), start_button=MagicMock(), stop_button=MagicMock(),
                                 numbers=[7], backend='virtual_grbl', running=True, closing=False)
        tool._simulation = dialog
        try:
            tool._on_simulation_event(dialog, 'status', {'state': 'Run', 'wpos': (25.4, 0.0, 0.0)})
            self.assertFalse(dro.isHidden())
            self.assertEqual(dro.work['X'].text(), '1.0000')
            self.assertEqual(dro.machine['X'].text(), '---')
            self.assertEqual(tool.ui.status_label.text(), 'Simulation')
            dro.coordinate_mode_button.setChecked(True)
            tool._on_simulation_event(dialog, 'status', {'state': 'Run', 'mpos': (25.4, 0.0, 0.0)})
            self.assertTrue(dro.machine_mode)
            self.assertEqual(dro.machine['X'].text(), '1.0000')
            self.assertEqual(dro.work['X'].text(), '---')
            self.assertIn('unknown', tool.ui.status_label.text())
            tool._on_simulation_event(dialog, 'status', {'state': 'Hold', 'mpos': (50.8, 0.0, 0.0, 45.0),
                                                        'wco': (25.4, 0.0, 0.0, 5.0)})
            self.assertEqual(dro.machine['X'].text(), '2.0000')
            self.assertEqual(dro.work['X'].text(), '1.0000')
            self.assertEqual(dro.machine['A'].text(), '45.000°')
            self.assertEqual(dro.work['A'].text(), '40.000°')
            self.assertEqual(tool.ui.status_label.text(), 'Simulation')
            tool._on_simulation_event(dialog, 'position', (76.2, 0.0, 0.0, 50.0))
            self.assertEqual(dro.machine['X'].text(), '3.0000')
            self.assertEqual(dro.work['X'].text(), '2.0000')
            tool._on_simulation_event(dialog, 'finished', {'status': 'error', 'last_text': 'ok', 'done': 1,
                                                           'error': (0, 'error:20')})
            self.assertIn('Line 7: error:20', tool.ui.status_label.text())
        finally:
            tool._simulation = None

    def test_simulation_starts_at_the_chosen_line_and_refuses_an_open_edit(self):
        tool = self.tool
        source = 'G21 G90 G94 G17\nG0 X0 Y0 Z2\nM3 S1000\nG0 X1 Y1\nG1 Z-0.1 F100\nG1 X5 F100\nG1 X6\nG0 Z2\n'
        target = fake_job(source_file=source, is_segmented_gcode=True)
        tool._target = lambda: target
        tool.app.options['tools_grbl_spindle_dwell'] = 0.0
        tool.ui.controller_combo.setCurrentIndex(tool.ui.controller_combo.findData('virtual_grbl'))
        tool.on_simulation()
        dialog = tool._simulation
        try:
            dialog.slider.setValue(100)
            tool.app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
            sent = []
            from appPlugins.ToolGcodeSender.SenderSimulation import SimulationController
            real = SimulationController.write

            def write(controller, data):
                sent.append(data)
                return real(controller, data)
            with patch.object(SimulationController, 'write', write):
                dialog.start_line_entry.set_value(6)
                console = self.console()
                console.edit_button.setChecked(True)
                console.program_view.setPlainText('G21\n')
                tool._start_simulation()
                self.assertEqual(sent, [])
                console.edit_button.setChecked(False)
                tool._start_simulation()
            text = b''.join(sent).decode()
            self.assertIn('Finished', tool.ui.status_label.text())
            self.assertNotIn('G0 X0 Y0 Z2', text)                   # a skipped line
            self.assertLess(text.index('M3 S1000'), text.index('G1 X5 F100'))
        finally:
            tool._close_simulation()

    def test_collapsed_jog_block_is_remembered_and_stops_continuous_jog(self):
        from PyQt6 import QtTest

        port = DockJogFake()
        self.connect(port)
        self.tool.ui.continuous_jog_cb.setChecked(True)
        self.show_jog_page()
        console = self.console()
        button = self.tool.ui.jog_wdg.jog_right_button
        QtTest.QTest.mousePress(button, QtCore.Qt.MouseButton.LeftButton)
        _qapp.processEvents()
        self.assertEqual(len(port.started), 1)
        console.jog_collapse_button.click()
        self.assertEqual(port.stopped, 1)
        self.assertIsNone(self.tool._continuous_jog)
        self.assertFalse(self.tool.ui.jog_step_entry.isVisible())     # the settings column of the dock block
        self.assertTrue(self.tool.app.options['global_grbl_jog_collapsed'])
        console.jog_collapse_button.click()
        self.assertTrue(self.tool.ui.jog_step_entry.isVisible())
        self.assertFalse(self.tool.app.options['global_grbl_jog_collapsed'])

    def full_mode(self):
        with patch('appPlugins.Common.levelling_core.ShapeCollection'):
            self.tool.set_tool_ui()
        _qapp.processEvents()
        return self.console()

    def show_plot(self):
        from tests.test_grbl_view3d import fake_canvas
        canvas = fake_canvas()
        canvas.native = QtWidgets.QWidget(self.window)
        canvas.native.resize(800, 600)
        canvas.native.show()
        self.app.plotcanvas3d = canvas
        self.tool._mount_emergency_stop()
        return canvas

    def test_homing_panel_opens_without_motion_and_hides_with_view(self):
        canvas = self.show_plot()
        port = DockJogFake()
        self.connect(port)
        before = list(port.written)
        self.tool.ui.home_status_button.click()
        _qapp.processEvents()
        popup = self.tool.ui.homing_popup
        self.assertTrue(popup.isVisible())
        self.assertFalse(popup.isModal())
        self.assertEqual(port.written, before)
        canvas.native.hide()
        _qapp.processEvents()
        self.assertFalse(popup.isVisible())

    def test_homing_panel_shows_notification_only_failure(self):
        self.show_plot()
        self.connect(DockJogFake())
        tool = self.tool
        tool._on_status_report({'state': 'Idle'})
        tasks = []
        results = []
        tool.homing_failure_sig.connect(results.append)
        tool.app.worker_task.emit.side_effect = tasks.append
        tool.ui.home_status_button.click()
        with patch.object(tool.grbl, '_grbl_transact', return_value=('error:9', 'error')):
            tool.ui.zero_axs_wdg.grbl_homing_button.click()
            tasks.pop()['fcn']()
        _qapp.processEvents()
        self.assertIn('Home cycle failed: error:9', tool.ui.homing_status_label.text())
        self.assertTrue(tool.ui.homing_popup.isVisible())
        tool.ui.homing_popup.hide()
        tool.ui.home_status_button.click()
        self.assertIn('Home cycle failed: error:9', tool.ui.homing_status_label.text())
        tool.ui.status_strip.set_alarm('Alarm detail')
        tool._apply_machine_state()
        self.assertIn('Alarm detail', tool.ui.homing_status_label.text())
        tool.ui.status_strip.set_alarm(None)
        tool.ui.zero_axs_wdg.grbl_homing_button.click()
        self.assertNotIn('error:9', tool.ui.homing_status_label.text())
        tool.homing_failure_sig.emit(results[0])
        self.assertNotIn('error:9', tool.ui.homing_status_label.text())

    def test_homing_panel_uses_supported_controls_and_tracks_state(self):
        self.show_plot()
        self.connect(DockJogFake())
        tool = self.tool
        tool._grbl_settings = {22: 1}
        tool._on_status_report({'state': 'Idle'})
        self.assertEqual(tool.ui.home_status_button.text(), 'Home needed')
        with patch.object(tool, '_single_axis_homing_axes', return_value='X'), \
                patch.object(tool, '_start_homing') as home:
            tool._apply_machine_state()
            tool.ui.home_status_button.click()
            tool.ui.zero_axs_wdg.grbl_homing_button.click()
            tool.ui.axis_home_buttons['X'].click()
            self.assertEqual([entry.args for entry in home.call_args_list], [(), ('X',)])
            self.assertFalse(tool.ui.axis_home_buttons['Y'].isHidden())
            self.assertFalse(tool.ui.axis_home_buttons['Y'].isEnabled())
            self.assertTrue(tool.ui.axis_home_buttons['Y'].toolTip())
            tool.ui.axis_home_buttons['Y'].click()
            self.assertEqual([entry.args for entry in home.call_args_list], [(), ('X',)])
            self.assertTrue(tool.ui.homing_popup.isVisible())
            self.assertEqual(tool.ui.home_status_button.text(), 'Home needed')
        tool._homed_this_session = True
        tool._apply_machine_state()
        self.assertEqual(tool.ui.home_status_button.text(), 'Homed')
        op = tool.grbl._grbl_reserve('probe', motion=True)
        tool._apply_machine_state()
        self.assertFalse(tool.ui.home_status_button.isEnabled())
        self.assertFalse(tool.ui.zero_axs_wdg.grbl_homing_button.isEnabled())
        tool.grbl._grbl_release(op)
        tool.grbl._grbl_recovery = 'needs_home'
        tool._apply_machine_state()
        self.assertEqual(tool.ui.home_status_button.text(), 'Home needed')
        tool.grbl._grbl_recovery = None
        tool._apply_machine_state()
        self.assertNotEqual(tool.ui.home_status_button.text(), 'Homed')
        tool._homed_this_session = True
        tool.grbl._controller_state_time = 0
        tool._apply_machine_state()
        self.assertEqual(tool.ui.home_status_button.text(), 'Home status unknown')

    def test_homing_popup_closes_for_jobs_and_cannot_reopen(self):
        self.show_plot()
        self.connect(DockJogFake())
        tool = self.tool
        tool._on_status_report({'state': 'Idle'})
        tool.ui.home_status_button.click()
        self.assertTrue(tool.ui.homing_popup.isVisible())
        tool._on_status_report({'state': 'Run'})
        self.assertFalse(tool.ui.home_status_button.isEnabled())
        self.assertFalse(tool.ui.homing_popup.isVisible())
        tool._show_homing_popup()
        self.assertFalse(tool.ui.homing_popup.isVisible())
        tool._on_status_report({'state': 'Hold:0'})
        self.assertFalse(tool.ui.home_status_button.isEnabled())
        tool._show_homing_popup()
        self.assertFalse(tool.ui.homing_popup.isVisible())

    def test_homing_success_closes_popup_after_idle(self):
        self.show_plot()
        self.connect(DockJogFake())
        tool = self.tool
        tool._on_status_report({'state': 'Idle'})
        tasks = []
        results = []
        tool.homing_failure_sig.connect(results.append)
        tool.app.worker_task.emit.side_effect = tasks.append
        with patch.object(tool, '_single_axis_homing_axes', return_value='X'), \
                patch.object(tool.grbl, '_grbl_transact', return_value=('ok', 'ok')) as transact, \
                patch.object(tool.grbl, '_grbl_wait_idle', return_value=True):
            for axis, button in ((None, tool.ui.zero_axs_wdg.grbl_homing_button),
                                 ('X', tool.ui.axis_home_buttons['X'])):
                tool._apply_machine_state()
                tool.ui.home_status_button.click()
                if results:
                    tool.homing_failure_sig.emit(results[-1])
                    self.assertTrue(tool.ui.homing_popup.isVisible())
                button.click()
                self.assertTrue(tool.ui.homing_popup.isVisible())
                tasks.pop()['fcn']()
                _qapp.processEvents()
                self.assertFalse(tool.ui.homing_popup.isVisible())
                self.assertEqual(transact.call_args.args[1], '$H' + (axis or ''))

    def test_overlay_keeps_reported_offsets_until_coordinates_are_invalidated(self):
        from unittest.mock import MagicMock
        tool = self.tool
        tool.view3d = MagicMock()
        tool.grbl._grbl_report_inches = False
        tool.units = 'MM'
        for report in (
                {'mpos': (10, 20, 30), 'wco': (1, 2, 3)},
                {'mpos': (10, 20, 30)},
                {'wpos': (9, 18, 27)}):
            tool._on_status_report(dict(state='Idle', **report))
            work, machine, _ = tool.view3d.set_coordinates.call_args.args
            self.assertEqual(tuple(work), (9, 18, 27))
            self.assertEqual(tuple(machine), (10, 20, 30))
        tool._invalidate_coordinates()
        tool._on_status_report({'state': 'Idle', 'mpos': (10, 20, 30)})
        self.assertIsNone(tool.view3d.set_coordinates.call_args.args[0])
        tool.view3d = None

    def test_job_buttons_stay_visible_when_another_notebook_tab_is_current(self):
        canvas = self.show_plot()
        self.app.ui.notebook.setCurrentIndex(1)     # not the Plugin tab
        self.dock.hide()
        _qapp.processEvents()
        ui = self.tool.ui
        self.assertFalse(self.app.ui.plugin_tab.isVisible())
        for widget in (ui.hold_button, ui.start_button, ui.estop_button):
            self.assertTrue(widget.isVisible(), widget)
            self.assertTrue(canvas.native.isAncestorOf(widget))
        self.assertEqual(ui.estop_button.height(), 42)
        self.assertIn('border-radius: 6px', ui.estop_button.styleSheet())
        canvas.native.hide()
        self.assertFalse(ui.estop_button.isVisible())
        canvas.native.show()
        self.tool._on_overlay_tab_closed('3D_area_tab', 0)
        self.assertIs(ui.estop_button.parentWidget(), self.tool)
        canvas = self.show_plot()
        _qapp.processEvents()
        self.assertTrue(canvas.native.isAncestorOf(ui.operate_header))
        self.assertTrue(ui.estop_button.isVisible())
        port = FakeGrbl()
        self.connect(port)
        op = self.tool.grbl._grbl_reserve('stream', motion=True)
        self.tool.grbl._grbl_stream_dirty = True
        self.tool._apply_machine_state()
        self.assertIn('border-radius: 6px', ui.start_button.styleSheet())
        self.assertEqual(ui.start_button.text(), 'Stop')
        ui.hold_button.click()
        ui.hold_button.click()  # a second click before the status must not resume
        self.assertEqual(port.written, [b'!'])
        self.tool._on_status_report({'state': 'Hold', 'substate': '1'})
        self.assertEqual(ui.hold_button.text(), 'Holding...')
        self.assertFalse(ui.hold_button.isEnabled())
        self.tool._on_status_report({'state': 'Hold', 'substate': '0'})
        self.assertTrue(ui.hold_button.isChecked())
        ui.hold_button.click()
        self.assertEqual(port.written, [b'!', b'~'])
        with patch('appPlugins.ToolGcodeSender.Sender.QtCore.QTimer.singleShot'):
            ui.start_button.click()
            self.assertTrue(op.cancel.is_set())
            ui.estop_button.click()
        self.assertEqual(port.written, [b'!', b'~', b'!', b'!'])

    def test_resume_sources_wait_for_hold_to_settle(self):
        from appPlugins.ToolGcodeSender import SenderKeys

        port = FakeGrbl()
        self.connect(port)
        self.tool.grbl._grbl_reserve('stream', motion=True)
        self.tool.grbl._grbl_stream_dirty = True
        self.tool._on_status_report({'state': 'Run'})
        before_hold = time.monotonic()
        self.tool._on_hold_resume_button()
        self.assertFalse(self.tool._on_resume_button())
        self.assertEqual(port.written, [b'!'])
        self.tool._on_status_report({'state': 'Hold', 'substate': '0', '_sender_port': port,
                                     '_sender_generation': self.tool.grbl._grbl_safety_generation,
                                     '_sender_time': before_hold})
        self.assertFalse(self.tool._on_resume_button())
        self.assertEqual(port.written, [b'!'])
        self.tool._on_status_report({'state': 'Hold', 'substate': '1'})
        SenderKeys._hold_resume(self.tool)
        self.assertFalse(self.tool._on_resume_button())
        self.assertEqual(port.written, [b'!'])
        self.tool._on_status_report({'state': 'Hold', 'substate': '0', '_sender_port': port,
                                     '_sender_generation': self.tool.grbl._grbl_safety_generation,
                                     '_sender_time': time.monotonic() - 10})
        self.assertFalse(self.tool._on_resume_button())
        self.assertEqual(port.written, [b'!'])
        self.tool._on_status_report({'state': 'Hold', 'substate': '0'})
        SenderKeys._hold_resume(self.tool)
        self.assertEqual(port.written, [b'!', b'~'])
        self.tool._on_status_report({'state': 'Run'})
        before_hold = time.monotonic()
        SenderKeys._hold_resume(self.tool)
        self.tool._on_status_report({'state': 'Hold', 'substate': '0', '_sender_port': port,
                                     '_sender_generation': self.tool.grbl._grbl_safety_generation,
                                     '_sender_time': before_hold})
        self.assertFalse(self.tool._on_resume_button())
        self.assertEqual(port.written, [b'!', b'~', b'!'])

    def test_running_simulation_controls_ignore_live_recovery(self):
        for connected, recovery in ((True, 'needs_home'), (True, None), (False, None)):
            with self.subTest(connected=connected, recovery=recovery):
                port = FakeGrbl()
                if connected:
                    self.connect(port)
                else:
                    self.tool.grbl.grbl_ser_port = None
                    self.tool.grbl._grbl_connected = False
                self.tool.grbl._grbl_recovery = recovery
                controller = SimpleNamespace(paused=False)
                dialog = SimpleNamespace(running=True, controller=controller, stop=MagicMock())
                dialog.pause_resume = lambda: setattr(controller, 'paused', not controller.paused)
                self.tool._simulation = dialog
                self.tool._simulation_stop_requested = False
                self.tool._apply_machine_state()
                self.assertEqual(self.tool.ui.start_button.text(), 'Stop')
                self.assertTrue(self.tool.ui.start_button.isEnabled())
                self.tool.ui.hold_button.click()
                self.assertTrue(controller.paused)
                self.tool.ui.hold_button.click()
                self.assertFalse(controller.paused)
                self.tool.ui.start_button.click()
                dialog.stop.assert_called_once_with()
                self.assertEqual(self.tool.ui.start_button.text(), 'Stopping...')
                self.tool.ui.start_button.click()
                dialog.stop.assert_called_once_with()
                self.assertEqual(port.written, [])
                self.tool._simulation = None
        self.tool.grbl._grbl_recovery = None

    def test_check_mode_is_shown_in_the_header(self):
        self.full_mode()
        self.show_plot()
        ui = self.tool.ui
        ui.job_row.show()
        ui.check_mode_cb.setChecked(True)
        _qapp.processEvents()
        self.assertTrue(ui.check_badge.isVisible())
        self.assertEqual(ui.start_button.text(), "Start (check)")
        ui.check_mode_cb.setChecked(False)
        _qapp.processEvents()
        self.assertFalse(ui.check_badge.isVisible())
        self.assertEqual(ui.start_button.text(), "Start")

    def test_dro_zero_requires_fresh_idle_work_position_and_no_job(self):
        self.show_plot()
        self.connect(FakeGrbl())
        self.tool._on_status_report({'state': 'Idle', 'wpos': (1.0, 2.0, 3.0)})
        dro = self.tool.view3d.dro
        with patch.object(self.tool, 'set_work_position') as zero:
            dro.zero_requested.emit('X')
            zero.assert_called_once_with({'X': 0.0})
            zero.reset_mock()
            dro.coordinate_mode_button.setChecked(True)
            dro.zero_requested.emit('X')
            zero.assert_not_called()
            dro.coordinate_mode_button.setChecked(False)
            op = self.tool.grbl._grbl_reserve('stream', motion=True)
            dro.zero_requested.emit('X')
            zero.assert_not_called()
            self.tool.grbl._grbl_release(op)
            self.tool.grbl._controller_state_time = float('-inf')
            dro.zero_requested.emit('X')
            zero.assert_not_called()

    def test_stop_can_abort_home_during_recovery(self):
        self.show_plot()
        port = FakeGrbl()
        self.connect(port)
        self.tool.grbl._grbl_recovery = 'needs_home'
        op = self.tool.grbl._grbl_reserve('home', motion=True, allow_in_recovery=True)
        self.tool._apply_machine_state()
        self.assertEqual(self.tool.ui.start_button.text(), 'Stop')
        with patch('appPlugins.ToolGcodeSender.Sender.QtCore.QTimer.singleShot'):
            self.tool.ui.start_button.click()
        self.assertTrue(op.cancel.is_set())
        self.assertIn(b'!', port.written)

    def test_new_project_leaves_no_widget_of_the_old_ui_in_the_dock(self):
        console = self.full_mode()
        canvas = self.show_plot()
        old_ui = self.tool.ui
        old_parts = [old_ui.jog_page, old_ui.command_row, old_ui.camera_page,
                     old_ui.overrides_page]
        self.assertTrue(canvas.native.isAncestorOf(old_ui.jog_wdg))     # the pad is on Plot 3D, not in the dock
        self.assertTrue(all(console.isAncestorOf(part) for part in old_parts))
        self.tool.detach_for_reset()
        _qapp.processEvents()
        self.assertFalse(canvas.native.isAncestorOf(old_ui.operate_header))
        self.assertFalse(canvas.native.isAncestorOf(old_ui.estop_button))
        self.assertFalse(canvas.native.isAncestorOf(old_ui.progress_row))
        self.assertFalse(canvas.native.isAncestorOf(old_ui.jog_wdg))
        self.assertFalse(self.app.ui.grbl_console_dock.isVisible())
        for part in old_parts:
            try:
                self.assertFalse(console.isAncestorOf(part))
            except RuntimeError:
                pass    # already deleted
        self.assertIsNone(console.page('camera'))
        # the next UI mounts its own parts (run() ends the kept state first)
        self.tool._kept_across_reset = False
        self.tool.set_tool_ui()
        _qapp.processEvents()
        self.assertFalse(console.isAncestorOf(self.tool.ui.operate_header))
        self.assertTrue(canvas.native.isAncestorOf(self.tool.ui.operate_header))
        self.assertTrue(canvas.native.isAncestorOf(self.tool.ui.estop_button))
        self.assertTrue(canvas.native.isAncestorOf(self.tool.ui.progress_row))
        self.assertTrue(canvas.native.isAncestorOf(self.tool.ui.jog_wdg))
        self.assertTrue(console.isAncestorOf(self.tool.ui.camera_page))

    def test_open_jog_presets_show_the_steps_they_select_after_preferences_change(self):
        from tests.test_levelling_tool import FakeGrbl

        self.connect(FakeGrbl())
        self.tool.grbl._grbl_caps = {'axes': 'XYZA'}
        self.tool._grbl_apply_capabilities()
        ui = self.tool.ui
        for key, buttons, entry in (
                ('tools_grbl_jog_presets', ui.jog_preset_buttons, ui.jog_step_entry),
                ('tools_grbl_jog_presets_a', ui.jog_a_preset_buttons, ui.jog_a_step_entry)):
            self.app.options[key] = '2,3,4,5'
            self.tool.preferences_option_changed(key)
            for value, button in enumerate(buttons, 2):
                self.assertEqual(float(button.text()), value)
                button.click()
                self.assertEqual(entry.get_value(), value)

            self.app.options[key] = '0.000001,600,123.45678,2'
            self.tool.preferences_option_changed(key)
            self.assertEqual(entry.get_value(), 5)
            for button, value in zip(buttons, (entry.spinner.minimum(), entry.spinner.maximum(), 123.4568, 2)):
                self.assertEqual(button.text(), str(value).removesuffix('.0'))
                button.click()
                self.assertEqual(entry.get_value(), value)

        self.tool.units = self.app.app_units = 'IN'
        self.app.options['tools_grbl_jog_presets'] = '0.000001,25.4,1,2'
        self.tool.preferences_option_changed('tools_grbl_jog_presets')
        for button, value in zip(ui.jog_preset_buttons, (ui.jog_step_entry.spinner.minimum(), 1, 0.0394, 0.0787)):
            self.assertEqual(float(button.text()), value)
            button.click()
            self.assertEqual(ui.jog_step_entry.get_value(), value)

    def test_plate_blocks_spindle_and_console_motion_but_not_queries_or_stop(self):
        from tests.test_levelling_tool import FakeGrbl

        self.connect(FakeGrbl())
        with patch.object(self.tool, '_plate_removal_pending', return_value=True), \
                patch.object(self.tool.grbl, '_grbl_start_op') as send:
            self.tool.on_spindle_button(True)
            for command in ('M3', 'G1 X2', 'M5 M4', '$J=G91 X1 F100'):
                self.tool.ui.grbl_command_entry.set_value(command)
                self.tool.on_grbl_send_command()
            send.assert_not_called()
            for command in ('$G', 'M5'):
                self.tool.ui.grbl_command_entry.set_value(command)
                self.tool.on_grbl_send_command()
                send.assert_called_once()
                send.reset_mock()
            self.tool.on_spindle_button(False)
            send.assert_called_once()

    def test_preferences_changed_for_a_kept_sender_show_after_the_next_run(self):
        self.full_mode()
        self.connect(DockJogFake())
        self.tool.detach_for_reset()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        _qapp.processEvents()
        values = {'tools_grbl_jog_step': 3.0, 'tools_grbl_jog_fr': 321.0, 'tools_grbl_controller': 'grbl',
                  'tools_grbl_baudrate': '57600', 'tools_camera_mirror': True,
                  'tools_camera_alignment_tolerance': 0.3, 'tools_grbl_pendant_enabled': True}
        with patch('appPlugins.ToolGcodeSender.SenderPendant.PendantServer') as server:
            for key, value in values.items():
                self.app.options[key] = value
                self.tool.preferences_option_changed(key)
            server.return_value.start.assert_called_once_with()
            self.app.options['tools_grbl_pendant_enabled'] = False
            self.tool.preferences_option_changed('tools_grbl_pendant_enabled')
            server.return_value.stop.assert_called_once_with()
        self.tool._toolchange_settings_changed()
        self.tool.ecut_planner_preferences_changed()
        self.tool.ecut_machine_preferences_changed()
        self.tool._kept_across_reset = False    # run() ends the kept state first
        self.full_mode()
        self.assertEqual(self.tool.ui.jog_step_entry.get_value(), 3.0)
        self.assertEqual(self.tool.ui.jog_fr_entry.get_value(), 321.0)
        self.assertEqual(self.tool.ui.baudrates_list_combo.currentText(), '57600')
        self.assertTrue(self.tool.ui.camera_widget.mirror())

    def test_the_send_button_runs_the_typed_command_and_clears_the_entry(self):
        self.full_mode()
        ui = self.tool.ui
        # Send runs the typed command through the controller path and clears the entry
        with patch.object(self.tool.grbl, '_grbl_start_op') as start_op, \
                patch.object(self.tool, 'action_allowed', return_value=None):
            self.tool._apply_machine_state()
            ui.grbl_command_entry.set_value('  $G  ')
            ui.grbl_send_button.click()
        start_op.assert_called_once()
        self.assertEqual(ui.grbl_command_entry.get_value(), '')

    def test_disconnected_job_keeps_offline_actions_available(self):
        self.tool._grbl_set_ui_connected(False)
        for button in (self.tool.ui.start_button, self.tool.ui.hold_button,
                       self.tool.ui.spindle_button,
                       self.tool.ui.unlock_button):
            self.assertFalse(button.isEnabled())
        for button in (self.tool.ui.sim_button, self.tool.ui.save_levelled_button,
                       self.tool.ui.view3d_button):
            self.assertTrue(button.isEnabled())
        ui, bar = self.tool.ui, self.tool.ui.al_toolbar
        pages = (ui.probing_tab, ui.toolchange_tab, ui.config_tab)
        for page in pages:
            self.assertFalse(bar.isTabEnabled(bar.indexOf(page)))
        self.connect(DockJogFake())
        for page in pages:
            self.assertTrue(bar.isTabEnabled(bar.indexOf(page)))

    def test_focused_stop_space_never_resumes(self):
        from PyQt6 import QtTest

        self.connect(DockJogFake())
        self.tool._on_resume_button = MagicMock()
        self.tool.action_allowed = lambda action: None if action == 'resume' else 'held'
        for button in (self.tool.ui.estop_button,
                       self.tool.ui.start_button, self.tool.ui.stop_probing_button):
            with self.subTest(button=button):
                activated = MagicMock()
                button.clicked.disconnect()
                button.clicked.connect(activated)
                button.setEnabled(True)
                QtTest.QTest.keyClick(button, QtCore.Qt.Key.Key_Space)
                activated.assert_called_once()
                self.tool._on_resume_button.assert_not_called()

    def test_panel_rebuild_keeps_single_block_wait(self):
        self.tool.ui.single_block_cb.setChecked(True)
        self.tool._step_waiting = True
        self.tool.set_tool_ui()
        self.assertTrue(self.tool.ui.single_block_cb.isChecked())
        self.assertTrue(self.tool._step_gate.enabled and self.tool._step_waiting)

    def test_pending_connection_excludes_simulation(self):
        self.tool.grbl._grbl_connect_attempt = object()
        self.tool.on_simulation()
        self.assertIsNone(self.tool._simulation)
        # a job that waits at a tool change
        self.tool.grbl._grbl_connect_attempt = None
        self.tool._tool_pause = SimpleNamespace(tool=2)
        self.app.inform.emit.reset_mock()
        self.tool.on_simulation()
        self.assertIsNone(self.tool._simulation)
        self.assertIn('tool change', self.app.inform.emit.call_args.args[0])
        self.tool._tool_pause = None

    def test_offline_estop_leaves_next_connection_out_of_recovery(self):
        self.tool.on_emergency_stop()
        self.assertIsNone(self.tool.grbl._grbl_recovery)

    def test_idle_sim_does_not_intercept_machine_stop_or_disconnect_and_cancel(self):
        with self.subTest(case='machine_stop'):
            port = DockJogFake()
            self.connect(port)
            self.tool.on_simulation()
            self.assertIsNotNone(self.tool._simulation)
            self.tool.on_stream_stop()
            self.assertIn(b'!', port.written)
        self.fresh_tool()
        with self.subTest(case='disconnect_or_cancel'):
            port = DockJogFake()
            self.connect(port)
            self.tool.on_simulation()
            self.assertIsNotNone(self.tool._simulation)
            self.tool.on_grbl_connect()
            self.assertFalse(port.is_open)
            self.tool.grbl._grbl_connect_attempt = object()
            self.tool.on_grbl_connect()
            self.assertIsNone(self.tool.grbl._grbl_connect_attempt)
            self.assertEqual(self.tool.ui.status_strip.state_label.text(), _('Disconnected'))

    def test_controller_without_probe_disables_edge_finding(self):
        self.connect(DockJogFake())
        self.tool.grbl._grbl_caps = {'probe': False}
        self.tool._apply_machine_state()
        self.assertFalse(self.tool.ui.edge_probe_button.isEnabled())

    def test_prepared_port_clears_step_controls(self):
        port = DockJogFake()
        port.prepare_program = MagicMock()
        self.tool.ui.single_block_cb.setChecked(True)
        self.connect(port)
        self.assertFalse(self.tool.ui.single_block_cb.isEnabled())
        self.assertFalse(self.tool.ui.single_block_cb.isChecked())
        self.assertTrue(self.tool.ui.step_badge.isHidden())
        self.assertTrue(self.tool.ui.step_button.isHidden())

    def test_cncjob_handoff_reopens_closed_dock_on_program(self):
        job = fake_job()
        self.tool.ui.console_cb.setChecked(False)
        self.assertFalse(self.dock.isVisible())
        with patch('appPlugins.Common.levelling_core.ShapeCollection'), \
                patch.object(self.tool, '_schedule_3d_preview'):
            self.tool.run(toggle=False, cncjob=job)
        _qapp.processEvents()
        self.assertTrue(self.dock.isVisible())
        self.assertTrue(self.tool.ui.console_cb.isChecked())
        self.assertTrue(self.console().is_page_current(self.console().page('program')))

    def test_estop_key_works_in_a_text_field_and_a_detached_tab_window(self):
        from appGUI.MainGUI import MainGUI
        from appGUI.GUIElements import FCDetachableTab
        with self.subTest(case='text_field'):
            self.connect(DockJogFake())
            self.tool.on_emergency_stop = MagicMock()
            self.app.grbl_sender_tool = self.tool
            window = SimpleNamespace(app=self.app, isAncestorOf=lambda widget: True,
                                     app_focus_in_text=MainGUI.app_focus_in_text)
            field = QtWidgets.QLineEdit(self.window)

            def press(key):
                event = QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, key, QtCore.Qt.KeyboardModifier.NoModifier)
                with patch.object(QtWidgets.QApplication, 'focusWidget', return_value=field):
                    return MainGUI.eventFilter(window, field, event)

            self.assertTrue(press(QtCore.Qt.Key.Key_Pause))
            self.tool.on_emergency_stop.assert_called_once_with()
            self.tool.grbl._grbl_connected = False           # no port: the key does nothing
            press(QtCore.Qt.Key.Key_Pause)
            self.tool.on_emergency_stop.assert_called_once_with()
            self.app.grbl_sender_tool = None            # no Sender tool: nothing happens
            press(QtCore.Qt.Key.Key_Pause)
        self.fresh_tool()
        with self.subTest(case='detached_tab_window'):
            self.connect(DockJogFake())
            self.tool.on_emergency_stop = MagicMock()
            self.app.grbl_sender_tool = self.tool
            window = SimpleNamespace(app=self.app, isAncestorOf=lambda widget: False,
                                     app_focus_in_text=MainGUI.app_focus_in_text)
            content = QtWidgets.QWidget()
            detached = FCDetachableTab.FCDetachedTab('FlatCAM Plot', content)
            self.addCleanup(detached.deleteLater)

            def press(key, modifier=QtCore.Qt.KeyboardModifier.NoModifier):
                event = QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, key, modifier)
                return MainGUI.eventFilter(window, content, event)

            self.assertTrue(press(QtCore.Qt.Key.Key_Pause))
            self.tool.on_emergency_stop.assert_called_once_with()
            # the other global keys keep their main-window-only rule
            self.assertFalse(press(QtCore.Qt.Key.Key_H, QtCore.Qt.KeyboardModifier.ShiftModifier))

    def test_work_position_identifies_converted_job_units_and_reported_spindle(self):
        self.connect(DockJogFake())
        self.tool._target = lambda: MagicMock(units='IN')
        self.tool._on_status_report({'state': 'Idle', 'wpos': (25.4, 50.8, 76.2),
                                    'ov': (100, 100, 100), 'accessory': 'S',
                                    'spindle': 12000, 'spindle_actual': 11950})
        text = self.tool.ui.status_label.text()
        self.assertIn('Work position (in)', text)
        self.assertIn('X 1.000', text)
        self.assertEqual(self.tool.ui.spindle_button.text(), 'Spindle ON')
        self.assertTrue(self.tool.ui.spindle_button.isChecked())
        self.assertEqual(self.tool.ui.spindle_rpm_entry.get_value(), 11950)
        self.assertIn('Measured RPM: 11950', self.tool.ui.spindle_rpm_entry.toolTip())
        self.tool._on_status_report({'state': 'Idle', 'ov': (100, 100, 100)})
        self.assertEqual(self.tool.ui.spindle_button.text(), 'Spindle OFF')

    def test_paused_console_keeps_job_controls_available(self):
        from tests.test_levelling_tool import FakeGrbl

        self.connect(FakeGrbl())
        self.tool.grbl._controller_state = 'Tool'
        self.assertTrue(self.tool.job_active())
        self.tool.grbl._controller_state = 'Idle'
        op = self.tool.grbl._grbl_reserve('command')
        try:
            self.tool.grbl._controller_state = 'Hold'
            self.assertTrue(self.tool.job_active())
        finally:
            self.tool.grbl._grbl_release(op)

    def test_linear_a_uses_display_step_and_feed_and_unknown_type_cannot_jog(self):
        from tests.test_levelling_tool import FakeGrbl

        port = FakeGrbl()
        self.connect(port)
        tool = self.tool
        tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
        tool.grbl._grbl_caps = {'axes': 'XYZA'}
        tool.grbl._grbl_identity = {'firmware': 'grblHAL', 'axis_letters': 'XYZA'}
        tool.units = tool.app.app_units = 'IN'
        tool._grbl_settings = {}
        tool.on_grbl_jog('aplus')
        # a grblHAL banner with no identity: the A type is unknown too
        identity, tool.grbl._grbl_identity = tool.grbl._grbl_identity, None
        tool.grbl._grbl_caps = {'axes': 'XYZA', 'grblhal': True}
        tool.on_grbl_jog('aplus')
        self.assertFalse(any(cmd.startswith('$J') for cmd in port.commands()))
        tool.grbl._grbl_identity, tool.grbl._grbl_caps = identity, {'axes': 'XYZA'}
        tool._grbl_settings = {376: 2}
        tool._grbl_apply_capabilities()
        self.assertTrue(tool.ui.jog_a_step_entry.isHidden())
        tool.ui.jog_step_entry.set_value(0.125)
        tool.ui.jog_fr_entry.set_value(12)
        tool.app.options['tools_grbl_keyboard_jog'] = True
        tool.ui.continuous_jog_cb.setChecked(False)
        tool.key_jog('aminus', True)
        self.assertEqual([cmd.split() for cmd in port.commands() if cmd.startswith('$J')],
                         [['$J=G91', 'G20', 'A-%.*f' % (tool.app.decimals, 0.125),
                           'F%s' % tool.ui.jog_fr_entry.get_value()]])

    def test_spindle_stays_on_until_the_reset_is_confirmed(self):
        from tests.test_levelling_tool import FakeGrbl

        port = FakeGrbl(replies={'\x18': []})       # no start banner: the reset is not confirmed
        self.connect(port)
        self.tool._on_status_report({'state': 'Idle', 'accessory': 'S', 'spindle': 12000})
        self.tool.on_grbl_reset()
        self.assertIn(b'\x18', port.written)
        self.assertEqual(self.tool.ui.spindle_button.text(), 'Spindle ON')
        self.assertTrue(self.tool.ui.spindle_button.isChecked())

    def test_cancelled_connect_asks_no_second_time(self):
        tool = self.tool
        attempt = tool.grbl._grbl_connect_attempt = object()
        tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
        clock = [0.0]

        def read(size):
            # the operator cancels while the first answer is awaited, and the first second ends
            tool.grbl._grbl_connect_attempt = None
            clock[0] += 2.0
            return b''

        port = MagicMock(in_waiting=0)
        port.read.side_effect = read
        with patch.object(tool, '_physical_connection_allowed', return_value=True), \
                patch('appPlugins.ToolGcodeSender.Sender.time.monotonic', lambda: clock[0]):
            tool._connect_worker_start('COM3', attempt, lambda: port)
        self.assertEqual([c.args[0] for c in port.write.call_args_list], [b'?', b'\x80'])
        port.close.assert_called()

    def test_a_axis_controls(self):
        from tests.test_levelling_tool import FakeGrbl

        port = FakeGrbl()
        self.connect(port)
        self.tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
        ui = self.tool.ui
        a_widgets = (ui.status_strip.dro.work['A'], ui.jog_wdg.jog_a_plus_button, ui.jog_wdg.jog_a_minus_button,
                     ui.zero_axs_wdg.grbl_zeroa_button, ui.jog_a_step_entry, ui.jog_a_fr_entry,
                     ui.jog_a_presets_wdg)
        self.tool.grbl._grbl_caps = {'axes': 'XYZ'}
        self.tool._grbl_apply_capabilities()
        self.assertTrue(all(widget.isHidden() for widget in a_widgets))
        self.tool.grbl._grbl_caps = {'axes': 'XYZA'}
        self.tool._grbl_apply_capabilities()
        self.assertFalse(any(widget.isHidden() for widget in a_widgets))
        ui.jog_a_step_entry.set_value(5)
        ui.jog_a_fr_entry.set_value(1000)
        for units, word in (('MM', 'G21'), ('IN', 'G20')):
            self.tool.units = units
            self.tool.app.app_units = units
            self.tool.on_grbl_jog('aplus')
        self.tool.on_grbl_jog('aminus')
        jogs = [cmd for cmd in port.commands() if cmd.startswith('$J')]
        self.assertEqual(jogs, ['$J=G91 G21 A5.000 F1000', '$J=G91 G21 A5.000 F1000', '$J=G91 G21 A-5.000 F1000'])
        self.tool._grbl_set_ui_connected(False)
        self.assertTrue(all(widget.isHidden() for widget in a_widgets))

    def test_continuous_a_jog_needs_an_a_axis(self):
        port = DockJogFake()
        self.connect(port)
        self.tool.ui.continuous_jog_cb.setChecked(True)
        button = QtWidgets.QPushButton()
        for axes, started in (('XYZ', []), ('XYZA', [(3, 0, self.tool.ui.jog_a_fr_entry.get_value())])):
            with self.subTest(axes=axes):
                self.tool.grbl._grbl_caps = {'axes': axes}
                self.tool._on_jog_pressed(button, 'aplus')
                self.assertEqual(port.started, started)
                self.tool._stop_continuous_jog()
                if self.tool.grbl._grbl_op is not None:
                    self.tool.grbl._grbl_release(self.tool.grbl._grbl_op)

    def test_unlock_result_is_handled_once_and_late_results_are_dropped(self):
        with self.subTest(case='handled_once_after_rebuilds'):
            self.full_mode()
            self.full_mode()
            self.tool.ui.status_strip.set_alarm = MagicMock()
            self.tool.unlock_result_sig.emit(True, self.tool.grbl._grbl_safety_generation, self.tool.grbl.grbl_ser_port)
            self.tool.ui.status_strip.set_alarm.assert_called_once_with(None)
        self.fresh_tool()
        with self.subTest(case='late_result_for_an_old_generation_or_a_deleted_strip'):
            self.connect(DockJogFake())
            strip = self.tool.ui.status_strip
            strip.set_alarm('ALARM:1')
            old = self.tool.grbl._grbl_safety_generation
            self.tool.grbl._grbl_safety_generation += 1      # a Stop or reset came after the $X was sent
            port = self.tool.grbl.grbl_ser_port
            self.tool.unlock_result_sig.emit(True, old, port)
            self.assertFalse(strip.alarm_frame.isHidden())
            new_port = object()     # a disconnect and a reconnect: a new port, the same safety generation
            self.tool.grbl.grbl_ser_port = new_port
            try:
                self.tool.unlock_result_sig.emit(True, self.tool.grbl._grbl_safety_generation, port)
                self.assertFalse(strip.alarm_frame.isHidden())
                self.tool.unlock_result_sig.emit(True, self.tool.grbl._grbl_safety_generation, new_port)
                self.assertTrue(strip.alarm_frame.isHidden())
            finally:
                self.tool.grbl.grbl_ser_port = port
            strip.set_alarm('ALARM:1')
            dead =QtWidgets.QLabel()       # stands for the deleted strip (the real one is needed by the teardown)
            dead.set_alarm = lambda text: dead.text()
            dead.deleteLater()
            QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
            self.tool.ui.status_strip = dead
            try:
                # no RuntimeError
                self.tool.unlock_result_sig.emit(True, self.tool.grbl._grbl_safety_generation, port)
            finally:
                self.tool.ui.status_strip = strip

    def test_kept_sender_delivers_no_status_to_the_deleted_dock_widgets(self):
        self.full_mode()
        self.connect(DockJogFake())
        self.tool.detach_for_reset()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        _qapp.processEvents()
        with patch.object(self.tool.grbl, '_grbl_start_op') as start_op:
            self.tool._poll_idle_status()
        start_op.assert_not_called()
        self.tool._on_status_report({'state': 'Idle', 'wpos': (1.0, 2.0, 3.0)})
        # the other slots that a kept, connected Sender can still run
        self.tool.op_changed_sig.emit()
        self.tool._apply_machine_state()
        self.tool._on_stream_progress(1, 10)
        self.tool._flush_stream_ui(drain=True)
        self.tool.console_line_sig.emit('ok')
        self.tool._stream_result = {'done': 1, 'last_text': 'ok', 'errors': []}
        self.tool._on_stream_ended('done')
        self.tool._on_capabilities_applied()
        self.tool._set_estop_enabled(True)
        # Stop and E-Stop (the pendant, the status bar button) still reach the controller
        port = self.tool.grbl.grbl_ser_port
        self.tool._pendant = MagicMock()
        self.tool._pendant_data = {}
        self.tool._on_pendant_request('stop', {}, self.tool._pendant_generation)
        self.tool._pendant = None
        self.assertIn(b'!', port.written)
        del port.written[:]
        self.tool.on_emergency_stop()
        self.assertIn(b'!', port.written)
        self.tool.grbl.grbl_ser_port = None
        self.tool._on_grbl_port_closed()
        self.full_mode()    # run() builds the UI again

    def test_enabled_pendant_starts_with_the_ui(self):
        options = self.tool.app.options
        options.update(tools_grbl_pendant_enabled=True, tools_grbl_pendant_port=0, tools_grbl_pendant_token='')
        self.addCleanup(self.tool._pendant_stop)
        self.full_mode()
        self.assertIsNotNone(self.tool._pendant)
        self.tool.ui.level.setChecked(False)    # Beginner: a running pendant can still be seen and switched off
        self.tool.levelling.on_level_changed(False)
        self.assertFalse(self.tool.ui.pendant_section.isHidden())
        self.assertTrue(self.tool.ui.pendant_cb.isChecked())
        self.assertTrue(options['tools_grbl_pendant_token'])
        self.tool.ui.pendant_cb.setChecked(False)
        self.assertIsNone(self.tool._pendant)
        self.assertFalse(self.tool.session_option('tools_grbl_pendant_enabled'))

    def test_abort_banner_stays_until_recovery_ends(self):
        self.connect(DockJogFake())
        strip = self.tool.ui.status_strip
        self.tool.on_grbl_reset = MagicMock()
        self.tool.grbl._grbl_recovery = 'needs_reset'
        self.tool._stream_result = {'last_text': 'error:20', 'line': 5}
        self.tool._on_stream_ended('error')
        self.assertFalse(strip.recovery_frame.isHidden())
        self.assertIn('Unsupported', strip.recovery_label.text())
        with patch.object(self.tool.app.inform, 'emit') as inform:
            self.tool._stream_result = {'last_text': 'error:9', 'line': 5, 'command': 'M3 S9000'}
            self.tool._on_stream_ended('error')
        self.assertIn('M3 S9000', inform.call_args.args[0])
        self.assertNotIn('line 5', inform.call_args.args[0])
        for state in ('Hold', 'Hold', 'Hold', 'Idle', 'Idle', 'Idle'):
            self.tool._on_status_report({'state': state})
            self.assertFalse(strip.recovery_frame.isHidden())
        self.tool.ui.recovery_button.click()
        self.tool.on_grbl_reset.assert_called_once_with()
        self.tool.grbl._grbl_recovery = None
        self.tool._on_status_report({'state': 'Idle'})
        self.assertTrue(strip.recovery_frame.isHidden())

    def test_unlock_clears_alarm_on_gui_thread_after_ok(self):
        self.connect(DockJogFake())
        strip = self.tool.ui.status_strip
        tasks = []
        self.tool.grbl._grbl_start_op = lambda name, task, **kwargs: tasks.append(task)
        replies = [('error:8', 'error'), ('ok', 'ok')]
        self.tool.grbl._grbl_transact = lambda op, command, timeout=None: replies.pop(0)
        strip.set_alarm('ALARM:1')
        self.tool.on_unlock()
        self.assertFalse(strip.alarm_frame.isHidden())      # not cleared before the result
        tasks[-1](None)
        self.assertFalse(strip.alarm_frame.isHidden())      # a failed $X keeps the alarm row
        self.tool.on_unlock()
        tasks[-1](None)
        self.assertTrue(strip.alarm_frame.isHidden())

    def test_status_strip_state_alarm_position_and_disconnect(self):
        self.connect(DockJogFake())
        strip = self.tool.ui.status_strip
        self.tool._on_status_report({'state': 'Alarm'})
        self.assertEqual(strip.state_label.text(), 'Alarm')
        self.tool._stream_result = {'last_text': 'ALARM:3'}
        self.tool._on_stream_ended('alarm')
        self.assertFalse(strip.alarm_frame.isHidden())
        self.assertIn('ALARM:3', strip.alarm_label.text())
        self.tool._on_status_report({'state': 'Idle'})
        self.assertTrue(strip.alarm_frame.isHidden())
        self.tool._on_status_report({'state': 'Idle', 'wpos': (1.0, 2.5, -0.25)})
        self.assertEqual([strip.dro.work[a].text() for a in 'XYZ'], ['1.000', '2.500', '-0.250'])
        self.tool._report_scale = lambda: None
        self.tool._on_status_report({'state': 'Idle', 'wpos': (1.0, 2.5, -0.25)})
        self.assertEqual([strip.dro.work[a].text() for a in 'XYZ'], ['---'] * 3)
        self.tool._grbl_set_ui_connected(False)
        self.assertEqual(strip.state_label.text(), 'Disconnected')
        self.assertEqual(strip.dro.work['X'].text(), '---')

    def test_ecut_queue_is_shown_only_for_an_ecut_port_and_ends_idle(self):
        class QueuePort(DockJogFake):
            state = {'idle': False, 'lines_waiting': 2, 'program': False, 'blocks_waiting': 3,
                     'blocks_active': 1, 'records_unsent': 4500, 'board_queued': True}

            def get_queue_state(self):
                return dict(self.state)

        self.connect(DockJogFake())
        self.tool._on_status_report({'state': 'Run'})
        self.assertNotIn('Queue', self.tool.ui.status_label.text())
        port = QueuePort()
        self.connect(port)
        self.tool._on_status_report({'state': 'Run'})
        text = self.tool.ui.status_label.text()
        for number in ('2 lines', '3 blocks', '4500 records'):
            self.assertIn(number, text)
        port.state = dict(port.state, idle=True, lines_waiting=0, blocks_waiting=0, blocks_active=0,
                          records_unsent=0, board_queued=False)
        self.tool._on_status_report({'state': 'Idle'})
        text = self.tool.ui.status_label.text()
        self.assertIn('idle', text)
        self.assertNotIn('4500', text)

    def test_connection_action_explains_pending_and_cancelled_attempt(self):
        self.tool.grbl._grbl_connect_attempt = object()
        self.tool._grbl_set_ui_connected(False)
        self.assertIn('Cancel', self.tool.ui.com_connect_button.text())
        self.assertTrue(self.tool.ui.com_connect_button.isEnabled())
        self.tool.ui.com_connect_button.click()
        self.assertIsNone(self.tool.grbl._grbl_connect_attempt)
        self.assertEqual(self.tool.ui.com_connect_button.text(), 'Connect')
        self.tool.grbl._grbl_connect_attempt = object()
        self.connect(DockJogFake())
        self.assertEqual(self.tool.ui.com_connect_button.text(), 'Disconnect')

    def connect(self, port):
        self.tool.grbl.grbl_ser_port = port
        self.tool.grbl._grbl_connected = True
        self.tool.grbl._grbl_report_inches = False
        self.tool.grbl._grbl_recovery = None
        self.tool.grbl._grbl_stream_dirty = False
        self.tool._grbl_set_ui_connected(True)

    def send_tab(self, target, modifiers=QtCore.Qt.KeyboardModifier.NoModifier, autorepeat=False):
        event = QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, QtCore.Qt.Key.Key_Tab, modifiers,
                                '', autorepeat, 1)
        with patch.object(QtWidgets.QApplication, 'focusWidget', return_value=target):
            QtWidgets.QApplication.sendEvent(target, event)

    def test_fixed_step_click_sends_one_bounded_jog(self):
        from PyQt6 import QtTest
        from tests.test_levelling_tool import FakeGrbl

        port = FakeGrbl()
        self.connect(port)
        self.tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
        self.tool.ui.jog_step_entry.set_value(1.5)
        self.tool.ui.jog_fr_entry.set_value(200)
        self.show_jog_page()
        QtTest.QTest.mouseClick(self.tool.ui.jog_wdg.jog_right_button,
                                QtCore.Qt.MouseButton.LeftButton)
        _qapp.processEvents()
        jogs = [cmd for cmd in port.commands() if cmd.startswith('$J')]
        self.assertEqual(jogs, ['$J=G91 G21 X1.5000 F200.0'])

    def test_console_history(self):
        from PyQt6 import QtTest

        entry = self.tool.ui.grbl_command_entry
        with patch.object(self.tool.grbl, '_grbl_start_op'), \
                patch.object(self.tool, 'action_allowed', return_value=None):
            for command in ('$$', '$G', '$G'):
                entry.set_value(command)
                self.tool.on_grbl_send_command()
        self.assertEqual(self.tool.app.options['tools_grbl_console_history'], ['$$', '$G'])
        for key, shown in ((QtCore.Qt.Key.Key_Up, '$G'), (QtCore.Qt.Key.Key_Up, '$$'),
                           (QtCore.Qt.Key.Key_Down, '$G')):
            QtTest.QTest.keyClick(entry, key)
            self.assertEqual(entry.get_value(), shown)

    def test_diagonal_jog_command(self):
        from tests.test_levelling_tool import FakeGrbl

        port = FakeGrbl()
        self.connect(port)
        self.tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
        self.tool.ui.jog_step_entry.set_value(1)
        self.tool.ui.jog_fr_entry.set_value(1500)
        self.tool.on_grbl_jog('xplus_yminus')
        self.tool.on_grbl_jog('xminus_yplus')
        jogs = [cmd for cmd in port.commands() if cmd.startswith('$J')]
        self.assertEqual(jogs, ['$J=G91 G21 X1.0000 Y-1.0000 F1500.0', '$J=G91 G21 X-1.0000 Y1.0000 F1500.0'])

    def test_native_tool_jogs_require_one_axis(self):
        from tests.test_levelling_tool import FakeGrbl

        self.connect(FakeGrbl())
        grbl = self.tool.grbl
        grbl._grbl_tool_change_pending = True
        grbl._grbl_op = MagicMock(failed=False)
        grbl._grbl_op.cancel.is_set.return_value = False
        self.tool._action_ok = lambda action: True
        self.tool.on_grbl_jog('xplus_yminus')
        self.assertFalse(grbl._grbl_tool_commands)
        for command in ('$J=G91 X1  Y2 F100', '$j=g91x1z-1f100'):
            self.assertTrue(self.tool._grbl_queue_tool_command(command))
            self.assertFalse(grbl._grbl_tool_commands)
        self.tool.on_grbl_jog('xplus')
        self.assertEqual(len(grbl._grbl_tool_commands), 1)

    def test_origin_jog_sends_xy_only_with_z_at_travel_height(self):
        from tests.test_levelling_tool import FakeGrbl

        self.tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
        # 5: a hardware feed hold cancelled the Z jog, the controller reports Idle below the travel height
        for units, travelz, reached, xy_jogs in (
                ('MM', 15, 5, 0), ('MM', 15, 15, 1), ('MM', 0.010, -0.009, 0), ('IN', 0.0127, 0, 0)):
            with self.subTest(reached=reached):
                self.tool.units = self.app.app_units = units
                self.app.decimals = 4
                self.app.options['tools_grbl_travelz'] = travelz
                port = FakeGrbl(replies={'?': ['<Idle|MPos:0.000,0.000,%.3f|WCO:0.000,0.000,0.000>' % reached]})
                self.connect(port)
                self.app.inform.emit.reset_mock()
                self.tool.on_grbl_jog('origin')
                self.assertEqual(sum('X0.0 Y0.0' in c for c in port.commands()), xy_jogs, port.commands())
                self.assertEqual(any('travel height' in str(c) for c in self.app.inform.emit.call_args_list),
                                 not xy_jogs)
        for travelz in (0, -1, float('nan'), None):
            with self.subTest(travelz=travelz):
                self.app.options['tools_grbl_travelz'] = travelz
                port = FakeGrbl()
                self.connect(port)
                self.app.inform.emit.reset_mock()
                self.tool.on_grbl_jog('origin')
                self.assertEqual(port.commands(), [])
                self.assertIn('Travel Z', self.app.inform.emit.call_args.args[0])

    def test_origin_jog_rejects_conflicting_clearance_evidence(self):
        from tests.test_levelling_tool import FakeGrbl

        self.tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
        self.tool.units = self.app.app_units = 'MM'
        for fields, inches, travel, allowed in (
                ('MPos:0,0,-5|WPos:0,0,15|WCO:0,0,0', False, 15, False),
                ('MPos:0,0,-5|MPos:0,0,15|WCO:0,0,0', False, 15, False),
                ('MPos:0,0,-5|WCO:0,0,0|WCO:0,0,-20', False, 15, False),
                ('MPos:0,0,-5|WCO:0,0,0', False, 15, False),
                ('MPos:0,0,10|WCO:0,0,-5', False, 15, True),
                ('MPos:0.000,0.000,10.000|WPos:0.000,0.000,15.001|WCO:0.000,0.000,-5.000',
                 False, 15, True),
                ('MPos:0,0,-0.5000|WPos:0,0,0.5000|WCO:0,0,0', True, 12.7, False),
                ('MPos:0,0,0.5000|WCO:0,0,0', True, 12.7, True),
                ('MPos:0,0,0.5000|WCO:0,0,0', False, 12.7, False)):
            with self.subTest(fields=fields):
                port = FakeGrbl(replies={'?': ['<Idle|%s>' % fields]})
                self.connect(port)
                self.tool.grbl._grbl_report_inches = inches
                self.app.options['tools_grbl_travelz'] = travel
                self.tool.on_grbl_jog('origin')
                self.assertEqual(any('X0.0 Y0.0' in c for c in port.commands()), allowed, port.commands())

    def test_check_mode_refusal_does_not_jog_on_release(self):
        from PyQt6 import QtTest
        port = self.native_ready()
        self.tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
        self.tool.ui.check_mode_cb.setChecked(True)
        QtTest.QTest.mouseClick(self.tool.ui.jog_wdg.jog_right_button, QtCore.Qt.MouseButton.LeftButton)
        self.assertFalse(any(data.startswith(b'$J') for data in port.written))

    def test_keyboard_jog_disconnect_brakes_but_keeps_spindle_control(self):
        port = DockJogFake()
        self.connect(port)
        self.tool.ui.continuous_jog_cb.setChecked(True)
        self.app.options['tools_grbl_keyboard_jog'] = True
        self.show_jog_page()
        with patch.object(QtWidgets.QWidget, 'isActiveWindow', return_value=True):
            self.tool.key_jog('xplus', True)
        self.assertTrue(port.started)
        self.tool._spindle_on = True
        self.tool.on_grbl_connect()
        self.assertEqual(port.stopped, 1)
        self.tool.grbl._grbl_release(self.tool.grbl._grbl_op)
        self.assertIs(self.tool.grbl.grbl_ser_port, port)

    def test_refused_continuous_jog_shows_the_reason_once(self):
        class RefusingEcut(NativeJogFake):
            def start_jog(self, axis, direction, feed):
                self.replies.put(b'error:3\n[MSG:E-Cut: soft limit]\n')

            def refresh_jog(self):
                return False

            def stop_jog(self):
                pass

        for port, reason in ((NativeJogFake(), 'error:15'), (RefusingEcut(), 'soft limit')):
            with self.subTest(reason=reason):
                port.refuse = True
                self.tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
                self.native_ready(port)
                if reason == 'soft limit':
                    self.tool._native_jog_port = None
                self.app.inform.emit.reset_mock()
                self.tool._on_jog_pressed(self.tool.ui.jog_wdg.jog_right_button, 'xplus')
                self.wait_native(lambda: self.tool.grbl._grbl_op is None)
                shown = [c.args[0] for c in self.app.inform.emit.call_args_list if reason in c.args[0]]
                self.assertEqual(len(shown), 1, self.app.inform.emit.call_args_list)
                self.tool._stop_continuous_jog()

    def test_jog_defaults_in_inch(self):
        from appPlugins.ToolGcodeSender.Sender import AppDefaults
        from tests.test_levelling_tool import FakeGrbl

        tool = self.tool
        tool.units = tool.app.app_units = 'IN'
        tool.app.decimals = 4
        tool.ui.jog_step_entry.set_precision(4)  # the dock was built with the decimals of the test app
        tool.ui.jog_step_entry.slider.set_precision(4)
        tool.ui.jog_step_entry.set_range(0.0001, 20)
        tool.app.options.update({'tools_grbl_jog_step': 5, 'tools_grbl_jog_fr': 600, 'tools_grbl_travelz': 15})
        port = FakeGrbl(replies={'?': ['<Idle|MPos:0.000,0.000,15.000|WCO:0.000,0.000,0.000>']})
        self.connect(port)
        tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
        tool._jog_defaults_to_form(AppDefaults.factory_defaults)
        self.assertAlmostEqual(tool.ui.jog_step_entry.get_value(), 0.1969, places=4)
        tool.on_grbl_jog('origin')
        self.assertTrue(any('Z0.5906' in c for c in port.commands()))
        # a rebuild without an edit keeps the stored value exactly
        tool._jog_defaults_to_form(AppDefaults.factory_defaults)
        self.assertEqual(tool.session_option('tools_grbl_jog_step'), 5)
        tool.ui.jog_step_entry.set_value(0.5)
        tool.ui.jog_step_entry.spinner.editingFinished.emit()
        self.assertEqual(tool.session_option('tools_grbl_jog_step'), 12.7)
        self.assertEqual(tool.session_option('tools_grbl_jog_fr'), 600)
        # the jog word has no exponent form and a step below the resolution is refused
        tool.ui.jog_step_entry.set_value(0.0001)
        tool.on_grbl_jog('xplus')
        self.assertTrue(any('X0.0001' in c for c in port.commands()))
        sent = len(port.commands())
        with patch.object(tool.ui.jog_step_entry, 'get_value', return_value=0.00004):
            tool.on_grbl_jog('xplus')
        self.assertEqual(len(port.commands()), sent)
        self.assertIn('resolution', tool.app.inform.emit.call_args.args[0])
        self.assertFalse(any('e-' in c.lower() for c in port.commands() if c.startswith('$J')))

    def test_connected_memory_jog_moves_while_held_and_brakes_on_release(self):
        from PyQt6 import QtTest
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port

        port = create_virtual_port('virtual_grbl')
        self.addCleanup(port.close)
        port.written = []
        self.native_ready(port)
        del self.tool.CONTINUOUS_JOG_LEASE_S    # exercise the production lease with real Qt timer refreshes
        self.tool.grbl._grbl_report_inches = False
        self.tool.ui.continuous_jog_cb.setChecked(False)
        writes = []
        original_write = port.write

        def write(data):
            writes.append(data)
            return original_write(data)

        port.write = write
        button = self.tool.ui.jog_wdg.jog_right_button
        QtTest.QTest.mousePress(button, QtCore.Qt.MouseButton.LeftButton)
        try:
            # Hold through the lease refresh, then allow queued position reports to arrive under load.
            QtTest.QTest.qWait(500)
            self.wait_native(lambda: self.tool._last_work is not None and self.tool._last_work[0] > 0)
        finally:
            QtTest.QTest.mouseRelease(button, QtCore.Qt.MouseButton.LeftButton)
        count = sum(data.startswith(b'$J') for data in writes)
        self.wait_native(lambda: self.tool.grbl._grbl_op is None)
        QtTest.QTest.qWait(200)
        self.assertEqual(sum(data.startswith(b'$J') for data in writes), count)
        self.tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
        self.tool._poll_idle_status()
        stopped = self.tool._last_work[0]
        QtTest.QTest.qWait(250)
        self.tool._poll_idle_status()
        self.assertEqual(self.tool._last_work[0], stopped)
        self.assertIn(b'\x85', writes)
        self.tool.ui.jog_step_entry.set_value(.25)
        QtTest.QTest.mouseClick(button, QtCore.Qt.MouseButton.LeftButton)
        self.tool._poll_idle_status()
        self.assertAlmostEqual(self.tool._last_work[0] - stopped, .25, places=3)
        self.assertEqual(sum(data.startswith(b'$J') for data in writes), count + 1)

    def test_running_memory_spindle_edits_follow_source_priority(self):
        import threading
        from PyQt6 import QtTest
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port

        self.show_plot()
        field = self.tool.ui.spindle_rpm_entry
        parent = field.parentWidget()
        field.setParent(None)
        self.addCleanup(field.setParent, parent)
        # Keep the editor out of the desktop focus competition between gate workers.
        field.setAttribute(QtCore.Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.addCleanup(field.setAttribute, QtCore.Qt.WidgetAttribute.WA_DontShowOnScreen, False)
        field.show()
        commands = self.enterContext(patch.object(self.tool, '_send_spindle_command',
                                                  wraps=self.tool._send_spindle_command))
        for backend in ('virtual_grbl', 'virtual_grblhal', 'virtual_ecut'):
            with self.subTest(backend=backend):
                port = create_virtual_port(backend)
                try:
                    self.tool.grbl._controller_state = 'Idle'
                    self.tool.grbl._grbl_recovery = None
                    self.tool.grbl._grbl_grblhal = backend == 'virtual_grblhal'
                    self.connect(port)
                    self.tool.grbl._grbl_rx_port = port
                    self.tool.grbl._grbl_rx_buffer = b''
                    self.tool.grbl._grbl_reply_pending = False
                    self.tool.grbl._grbl_identity_pending = False
                    port.reset_input_buffer()
                    self.tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
                    self.tool._poll_idle_status()
                    self.tool.ui.spindle_rpm_entry.set_value(6000)
                    self.tool.ui.spindle_button.click()
                    def spindle_started():
                        self.tool._poll_idle_status()
                        return self.tool._spindle_on

                    self.wait_native(spindle_started)
                    self.tool.ui.spindle_rpm_entry.set_value(7000)
                    def edited_rpm_reported():
                        self.tool._poll_idle_status()
                        return '7000' in self.tool.ui.spindle_rpm_entry.toolTip()

                    self.wait_native(edited_rpm_reported)
                    self.tool.ui.spindle_button.click()
                    self.assertFalse(self.tool._spindle_on)
                    self.tool.ui.spindle_rpm_entry.set_value(6000)
                    # a grblHAL accepts 100 blocks and 1024 bytes ahead: an edit acts about 210 lines later
                    count, step = (1100, .01) if backend == 'virtual_grblhal' else (120, .03)
                    # Keep the queues full, but traverse at 3 mm/s. The shortest tail still runs for a second.
                    lines = ['M3 S6000', 'G1 X0 F180'] + ['G1 X%.3f' % (step * i) for i in range(1, count + 1)]
                    lines += ['S12000'] + ['G1 X%.3f' % (step * (count + 10 + i)) for i in range(min(count, 300))]
                    lines += ['M5']
                    op = self.tool.grbl._grbl_reserve('stream', motion=True)
                    self.assertIsNotNone(op)
                    result = []

                    def stream():
                        try:
                            result.append(self.tool._grbl_stream_run(op, lines, list(range(1, len(lines) + 1)),
                                                                    False, .01))
                        finally:
                            self.tool.grbl._grbl_release(op)

                    worker = threading.Thread(target=stream)
                    worker.start()
                    self.wait_native(lambda: self.tool.__dict__.get('_spindle_on') is True)
                    self.assertTrue(self.tool.ui.spindle_button.isEnabled())
                    field = self.tool.ui.spindle_rpm_entry
                    count = len(commands.call_args_list)
                    QtWidgets.QApplication.setActiveWindow(field)
                    field.setFocus()
                    field.clearFocus()
                    field.editingFinished.emit()
                    self.assertEqual(len(commands.call_args_list), count)
                    QtWidgets.QApplication.setActiveWindow(field)
                    field.setFocus()
                    self.assertTrue(field.hasFocus() or field.lineEdit().hasFocus())
                    self.tool.ui.spindle_rpm_entry.set_value(9000)
                    self.wait_native(lambda: '9000' in self.tool.ui.spindle_rpm_entry.toolTip())
                    self.assertEqual(self.tool.ui.spindle_rpm_entry.get_value(), 9000)
                    self.wait_native(lambda: '12000' in self.tool.ui.spindle_rpm_entry.toolTip())
                    self.assertEqual(field.get_value(), 9000)
                    count = len(commands.call_args_list)
                    field.clearFocus()
                    field.editingFinished.emit()
                    self.assertEqual(len(commands.call_args_list), count)
                    field.setFocus()
                    field.lineEdit().selectAll()
                    QtTest.QTest.keyClicks(field.lineEdit(), '9000')
                    QtTest.QTest.keyClick(field.lineEdit(), QtCore.Qt.Key.Key_Return)
                    self.assertEqual(len(commands.call_args_list), count + 1)
                    self.assertEqual(commands.call_args_list[-1].args[0], 'S9000')
                    # a manual stop is refused while the job moves, the spindle stays on
                    replies = self.enterContext(patch.object(port, '_emit', wraps=port._emit))
                    self.tool.app.inform.emit.reset_mock()
                    self.tool.ui.spindle_button.click()
                    if backend == 'virtual_ecut':
                        self.wait_native(lambda: any('refused' in str(call.args) for call in replies.call_args_list))
                    else:
                        self.assertIn('Press Hold first', str(self.tool.app.inform.emit.call_args_list))
                    QtTest.QTest.qWait(200)     # status reports after the refusal
                    self.assertTrue(self.tool._spindle_on)
                    self.assertTrue(self.tool.ui.spindle_button.isChecked())
                    # in hold the button stops the spindle and starts it again
                    self.tool._on_hold_button()
                    self.wait_native(lambda: self.tool._machine_situation() == 'stream_hold'
                                     and not self.tool._hold_decelerating())
                    for running in (False, True, False):
                        def switched():
                            if self.tool._spindle_on is running:
                                return True
                            if self.tool.ui.spindle_button.isChecked() is not running:
                                self.assertTrue(self.tool.ui.spindle_button.isEnabled())
                                self.tool.ui.spindle_button.click()     # refused while it still brakes
                                QtTest.QTest.qWait(100)
                            return False

                        self.wait_native(switched)
                        if backend != 'virtual_ecut':
                            # the controller really switched it, in the hold
                            QtTest.QTest.qWait(100)
                            self.assertIs(port._spindle_stopped, not running)
                            self.assertIs(self.tool._spindle_on, running)
                    self.tool._on_resume_button()
                    if backend != 'virtual_ecut':
                        self.wait_native(lambda: self.tool._spindle_on)
                        self.assertFalse(port._spindle_stopped)
                    self.wait_native(lambda: not worker.is_alive())
                    worker.join()
                    _qapp.processEvents()
                    self.assertEqual(result, ['finished'])

                    def spindle_stopped():
                        # GRBL leaves Ov: (the spindle state) out of a report that carries WCO:, also out of the last one
                        self.tool._poll_idle_status()
                        return not self.tool._spindle_on

                    self.wait_native(spindle_stopped)
                    self.assertEqual(self.tool._progress_latest, (len(lines), len(lines)))
                    self.assertNotIn('S12000', [call.args[0] for call in commands.call_args_list])
                finally:
                    if self.tool.grbl._grbl_op is not None:
                        self.tool.grbl._grbl_op.cancel.set()
                    port.close()
                    if 'worker' in locals():
                        worker.join(3)
                    self.tool.grbl._grbl_op = None
                    QtTest.QTest.qWait(20)

    def test_applied_planner_preferences_reach_the_idle_ecut(self):
        from appHandlers.appLifecycle import AppLifecycle
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port

        port = create_virtual_port('virtual_ecut')
        self.addCleanup(port.close)
        self.connect(port)
        self.assertNotEqual(port.get_planner_tuning()['rapid_settle_ms'], 25)
        self.tool.app.options.update({
            'tools_grbl_ecut_accel_profile': 'scurve', 'tools_grbl_ecut_scurve_strength': 50,
            'tools_grbl_ecut_rapid_accel': 80, 'tools_grbl_ecut_rapid_settle': 25})
        self.tool.app.grbl_sender_tool = self.tool
        AppLifecycle.on_options_value_changed(SimpleNamespace(app=self.tool.app), 'tools_grbl_ecut_rapid_settle')
        self.assertEqual(port.get_planner_tuning()['rapid_settle_ms'], 25)

    def native_hold(self, port=None):
        from PyQt6 import QtTest

        port = self.native_ready(port)
        button = self.tool.ui.jog_wdg.jog_right_button
        QtTest.QTest.mousePress(button, QtCore.Qt.MouseButton.LeftButton)
        return port, button

    def native_ready(self, port=None):
        from PyQt6 import QtTest

        # a GUI stall under load must not end the held jog here: test_a_stalled_gui_stops_the_held_jog has the real limit
        self.tool.CONTINUOUS_JOG_LEASE_S = 60
        # a port of an earlier round can leave 'Jog': no disconnect ran here
        self.tool.grbl._controller_state = 'Idle'
        port = port or NativeJogFake()
        self.tool.grbl.grbl_ser_port = port
        self.tool.grbl._grbl_rx_port = port
        self.tool.grbl._grbl_rx_buffer = b''
        self.tool.grbl._grbl_reply_pending = False
        self.tool.grbl._grbl_safety_generation += 1
        attempt = object()
        self.tool.grbl._grbl_connect_attempt = attempt
        self.tool._grbl_read_units_after_connect = MagicMock()
        self.tool._grbl_connect_finish('fake', port, attempt)
        # This fixture bypasses the discovery worker; model its successful completion.
        self.tool.grbl._grbl_identity_pending = False
        self.tool._apply_machine_state()
        self.tool.ui.jog_fr_entry.set_value(120)
        self.tool.ui.jog_step_entry.set_value(1)
        self.tool.ui.continuous_jog_cb.setChecked(True)
        self.show_jog_page()
        self.window.activateWindow()
        if _qapp.platformName() == 'offscreen':
            # Offscreen has no desktop activation; model the held jog's active application.
            self.enterContext(patch.object(QtWidgets.QApplication, 'applicationState',
                                           return_value=QtCore.Qt.ApplicationState.ApplicationActive))
            QtWidgets.QApplication.setActiveWindow(self.window)
        QtTest.QTest.qWait(30)
        self.assertEqual(port.written, [])
        return port

    def send_key(self, target, key, kind=QtCore.QEvent.Type.KeyPress, modifiers=QtCore.Qt.KeyboardModifier.NoModifier,
                 scan=0):
        if scan:
            event = QtGui.QKeyEvent(kind, key, modifiers, scan, 0, 0, '', False, 1)
        else:
            event = QtGui.QKeyEvent(kind, key, modifiers, '', False, 1)
        with patch.object(QtWidgets.QApplication, 'focusWidget', return_value=target):
            consumed = self.console().eventFilter(target, event)
        return consumed, event

    def test_sender_keys(self):
        from appGUI import shortcuts
        Key = QtCore.Qt.Key
        self.connect(DockJogFake())
        self.tool._plugin_active = True
        self.app.ui.notebook.setCurrentWidget(self.app.ui.plugin_tab)
        self.show_jog_page()
        self.addCleanup(shortcuts.registry().set_key, 'sender.jog_x_plus', 'Right')
        with patch.object(self.tool, 'on_grbl_jog') as jog:
            self.assertTrue(self.send_key(self.dock, Key.Key_Right)[0])
            jog.assert_called_once_with('xplus')
            jog.reset_mock()
            entry = self.tool.ui.grbl_command_entry
            self.assertFalse(self.send_key(entry, Key.Key_Right)[0])
            jog.assert_not_called()
            shortcuts.registry().set_key('sender.jog_x_plus', 'D')
            self.assertTrue(self.send_key(self.dock, Key.Key_D)[0])
            jog.assert_called_once_with('xplus')
            jog.reset_mock()
            self.assertFalse(self.send_key(self.dock, Key.Key_Right)[0])
            jog.assert_not_called()
            # the Keyboard jog box off: the key moves nothing, and the choice is kept
            self.assertTrue(self.send_key(self.dock, Key.Key_D, QtCore.QEvent.Type.KeyRelease)[0])
            self.app.options['tools_grbl_keyboard_jog'] = False
            self.send_key(self.dock, Key.Key_D)
            jog.assert_not_called()
            # Continuous jog with a hidden jog pad: the next tick would cancel it, so the key does 1 step
            self.app.options['tools_grbl_keyboard_jog'] = True
            self.tool.ui.continuous_jog_cb.setChecked(True)
            with patch.object(self.tool, '_continuous_jog_capable', return_value=True), \
                    patch.object(self.tool, '_jog_pad_visible', return_value=False), \
                    patch.object(self.tool, '_on_jog_pressed') as continuous:
                self.send_key(self.dock, Key.Key_D)
            jog.assert_called_once_with('xplus')
            continuous.assert_not_called()

    def test_key_release_stops_continuous_jog(self):
        Key = QtCore.Qt.Key
        Release = QtCore.QEvent.Type.KeyRelease
        port = self.native_ready()
        self.tool._plugin_active = True
        self.app.ui.notebook.setCurrentWidget(self.app.ui.plugin_tab)
        # A previous window's deactivation can still be queued when the new key arrives.
        import threading
        previous = QtWidgets.QWidget()
        deactivate = QtCore.QEvent.Type.WindowDeactivate
        _qapp.postEvent(previous, QtCore.QEvent(deactivate))
        with patch.object(threading.Thread, 'start', autospec=True) as start:
            self.assertTrue(self.send_key(self.dock, Key.Key_Right)[0])
        thread, = start.call_args.args
        _qapp.sendPostedEvents(previous, deactivate)
        thread.start()
        self.wait_native(lambda: self.tool.grbl._grbl_op is None or any(d.startswith(b'$J') for d in port.written))
        self.assertTrue(any(d.startswith(b'$J') for d in port.written), port.written)
        # the release goes through, whatever the focus is now
        self.assertTrue(self.send_key(self.tool.ui.grbl_command_entry, Key.Key_Right, Release)[0])
        self.wait_native(lambda: self.tool.grbl._grbl_op is None)
        self.assertIn(b'\x85', port.written)
        # the reports of the jog thread are queued signals: 'Idle' must arrive, else the next press is refused as busy
        self.wait_native(lambda: self.tool.ui.jog_fr_entry.isEnabled()
                         and self.tool.grbl._controller_state == 'Idle')
        # the window loses the focus while the key is down: no release will come
        port.written.clear()
        self.send_key(self.dock, Key.Key_Right)
        self.wait_native(lambda: len([d for d in port.written if d.startswith(b'$J')]) >= 1)
        self.console().eventFilter(self.dock, QtCore.QEvent(QtCore.QEvent.Type.WindowDeactivate))
        self.wait_native(lambda: self.tool.grbl._grbl_op is None)
        self.assertIn(b'\x85', port.written)

    def test_held_jog_key_ends_on_release_on_a_tab_button_and_on_tool_change(self):
        Key = QtCore.Qt.Key
        Release = QtCore.QEvent.Type.KeyRelease
        self.connect(DockJogFake())
        self.tool._plugin_active = True
        self.app.ui.notebook.setCurrentWidget(self.app.ui.plugin_tab)
        self.show_jog_page()
        strip = self.console()._tab_strip
        button = next(b for b in strip.findChildren(QtWidgets.QToolButton) if b.parent() is strip)
        with patch.object(self.tool, 'key_jog') as jog:
            self.assertTrue(self.send_key(self.dock, Key.Key_Right)[0])
            self.send_key(button, Key.Key_Right, Release)       # the focus moved to a dock tab button
            self.assertEqual(jog.call_args_list[-1].args, ('xplus', False))
            jog.reset_mock()
            # replacing the tool while a key is down ends the jog of the old tool
            self.assertTrue(self.send_key(self.dock, Key.Key_Left)[0])
            self.addCleanup(self.console().set_tool, self.tool)
            self.console().set_tool(MagicMock())
            self.assertEqual(jog.call_args_list[-1].args, ('xminus', False))

    def test_shifted_key_release_ends_the_jog_of_its_press(self):
        Key = QtCore.Qt.Key
        self.connect(DockJogFake())
        self.tool._plugin_active = True
        self.app.ui.notebook.setCurrentWidget(self.app.ui.plugin_tab)
        self.show_jog_page()
        with patch.object(self.tool, 'key_jog') as jog:
            self.assertTrue(self.send_key(self.dock, Key.Key_Period, scan=52)[0])
            self.assertEqual(jog.call_args_list[-1].args, ('aplus', True))
            # Shift went down while the key was held: Qt reports another key code, the same physical key
            self.send_key(self.dock, Key.Key_Greater, QtCore.QEvent.Type.KeyRelease,
                          QtCore.Qt.KeyboardModifier.ShiftModifier, scan=52)
            self.assertEqual(jog.call_args_list[-1].args, ('aplus', False))

    def wait_native(self, predicate, timeout=10000):
        # the jog thread runs in the background; under the parallel load of the gate 2 s was too short
        from PyQt6 import QtTest

        deadline = time.monotonic() + timeout / 1000
        while not predicate() and time.monotonic() < deadline:
            QtTest.QTest.qWait(10)
        self.assertTrue(predicate(), [call.args for call in self.app.inform.emit.call_args_list[-4:]])

    def test_native_background_jog_is_bounded_and_release_is_only_cancel(self):
        from PyQt6 import QtTest

        reports = []
        self.tool.status_report_sig.connect(
            lambda report: reports.append((report, QtCore.QThread.currentThread())),
            QtCore.Qt.ConnectionType.QueuedConnection)
        port, button = self.native_hold()
        self.wait_native(lambda: len([d for d in port.written if d.startswith(b'$J')]) >= 2)
        self.assertFalse(port.overlap)
        self.wait_native(lambda: bool(reports))
        self.assertTrue(all(thread is _qapp.thread() for report, thread in reports))
        jogs = [d for d in port.written if d.startswith(b'$J')]
        self.assertTrue(all(d == b'$J=G91 G21 X0.400000000 F120.000000000\n' for d in jogs))
        self.assertFalse(self.tool.ui.jog_fr_entry.isEnabled())
        QtTest.QTest.mouseRelease(button, QtCore.Qt.MouseButton.LeftButton)
        self.wait_native(lambda: self.tool.grbl._grbl_op is None)
        self.assertIn(b'\x85', port.written)
        self.assertNotIn(b'!', port.written)
        cancel = port.written.index(b'\x85')
        self.assertFalse(any(d.startswith(b'$J') for d in port.written[cancel:]))
        # the release of the operation reaches the GUI thread as a queued signal
        self.wait_native(lambda: self.tool.ui.jog_fr_entry.isEnabled())

    def test_invalid_jog_values_never_write_motion(self):
        from PyQt6 import QtTest

        self.connect(NativeJogFake())
        self.tool._native_jog_port = self.tool.grbl.grbl_ser_port
        self.tool._grbl_set_ui_connected(True)
        button = self.tool.ui.jog_wdg.jog_right_button
        for entry, value in ((self.tool.ui.jog_step_entry, float('nan')),
                             (self.tool.ui.jog_fr_entry, float('inf')),
                             (self.tool.ui.jog_fr_entry, 0)):
            with patch.object(entry, 'get_value', return_value=value):
                for continuous in (False, True):
                    self.tool.ui.continuous_jog_cb.setChecked(continuous)
                    QtTest.QTest.mouseClick(button, QtCore.Qt.MouseButton.LeftButton)
        self.assertEqual(self.tool.grbl.grbl_ser_port.written, [])
        self.assertIsNone(self.tool.grbl._grbl_op)

    def test_live_units_mismatch_refuses_initial_jog(self):
        for continuous in (False, True):
            for units, live_units in (('MM', 'IN'), ('IN', 'MM'), ('MM', None), ('MM', 'bad')):
                with self.subTest(continuous=continuous, units=units, live_units=live_units):
                    port = NativeJogFake()
                    self.connect(port)
                    self.tool._native_jog_port = port
                    self.tool.units = units
                    self.app.app_units = live_units
                    self.tool.ui.continuous_jog_cb.setChecked(continuous)
                    if continuous:
                        self.tool._on_jog_pressed(self.tool.ui.jog_wdg.jog_right_button, 'xplus')
                    else:
                        self.tool.on_grbl_jog('xplus')
                    self.assertIsNone(self.tool.grbl._grbl_op)
                    self.assertEqual(port.written, [])

    def test_queued_fixed_jog_rejects_changed_context_and_can_retry(self):
        from tests.test_levelling_tool import FakeGrbl

        for change in ('units', 'session', 'port'):
            with self.subTest(change=change):
                port = FakeGrbl()
                self.connect(port)
                self.app.app_units = self.tool.units = 'MM'
                self.tool.on_grbl_jog('xplus')
                task = self.app.worker_task.emit.call_args.args[0]
                if change == 'units':
                    self.app.app_units = 'IN'
                elif change == 'session':
                    self.tool.grbl._start_seq += 1
                else:
                    self.tool.grbl.grbl_ser_port = FakeGrbl()
                task['fcn'](*task['params'])
                self.assertFalse(any(cmd.startswith('$J') for cmd in port.commands()))
                self.assertIsNone(self.tool.grbl._grbl_op)
                self.app.app_units = 'MM'
                self.connect(port)
                self.tool.on_grbl_jog('xplus')
                task = self.app.worker_task.emit.call_args.args[0]
                task['fcn'](*task['params'])
                self.assertEqual(sum(cmd.startswith('$J') for cmd in port.commands()), 1)

    def test_native_hold_all_ui_exits_cancel_without_a_later_segment(self):
        from PyQt6 import QtTest

        for exit_name in ('hide', 'collapse', 'close', 'focus', 'mode', 'units', 'feed',
                          'disconnect', 'stop', 'rebuild', 'cleanup', 'reset'):
            with self.subTest(exit=exit_name):
                port, button = self.native_hold()
                self.wait_native(lambda: any(d.startswith(b'$J') for d in port.written))
                if exit_name == 'hide':
                    self.dock.hide()
                elif exit_name == 'collapse':
                    self.console().jog_collapse_button.setChecked(True)
                elif exit_name == 'close':
                    self.dock.close()
                elif exit_name == 'focus':
                    self.tool.event(QtCore.QEvent(QtCore.QEvent.Type.WindowDeactivate))
                elif exit_name == 'mode':
                    self.tool.ui.continuous_jog_cb.setChecked(False)
                elif exit_name == 'units':
                    self.tool.units = 'IN'
                elif exit_name == 'feed':
                    self.tool.ui.jog_fr_entry.set_value(240)
                elif exit_name == 'disconnect':
                    self.tool.on_grbl_connect()
                elif exit_name == 'stop':
                    self.tool.on_grbl_stop()
                elif exit_name == 'reset':
                    self.tool._reset_now()      # the Reset button is refused during a jog: Stop is the way
                elif exit_name == 'rebuild':
                    with patch('appPlugins.Common.levelling_core.ShapeCollection'), patch(
                            'appPlugins.ToolGcodeSender.SenderCameraUI.QMediaDevices.videoInputs',
                            return_value=[]):
                        self.tool.set_tool_ui()
                else:
                    self.tool.on_plugin_cleanup()
                self.wait_native(lambda: self.tool.grbl._grbl_op is None)
                self.assertIn(b'\x85', port.written)
                if exit_name == 'disconnect':
                    self.assertFalse(port.is_open)
                index = port.written.index(b'\x85')
                QtTest.QTest.qWait(60)
                self.assertFalse(any(d.startswith(b'$J') for d in port.written[index:]))
                self.tool._stop_continuous_jog()
                self.tool.grbl._grbl_recovery = None
                self.tool.grbl._grbl_reset_pending = False
                self.tool.grbl._grbl_stream_dirty = False
                self.tool.units = 'MM'
                self.tool._plugin_active = True
                if exit_name != 'rebuild':
                    button.setDown(False)

    def test_a_stalled_gui_stops_the_held_jog(self):
        port = self.native_ready()
        del self.tool.CONTINUOUS_JOG_LEASE_S    # the real limit
        button = self.tool.ui.jog_wdg.jog_right_button
        button.setDown(True)
        button.pressed.emit()
        deadline = time.monotonic() + 5.0
        while b'\x85' not in port.written and time.monotonic() < deadline:
            time.sleep(0.02)                    # no Qt event: the GUI does not renew the limit
        self.assertIn(b'\x85', port.written)
        self.assertFalse(any(d.startswith(b'$J') for d in port.written[port.written.index(b'\x85'):]))
        self.wait_native(lambda: self.tool.grbl._grbl_op is None)
        button.setDown(False)

    def test_held_linear_a_converts_inch_feed_to_metric_segments(self):
        port = self.native_ready()
        tool = self.tool
        tool.grbl._grbl_caps = {'axes': 'XYZA'}
        tool.grbl._grbl_identity = {'firmware': 'grblHAL', 'axis_letters': 'XYZA'}
        tool._grbl_settings = {376: 0}
        tool.units = tool.app.app_units = 'IN'
        tool.ui.jog_fr_entry.set_value(10)
        button = tool.ui.jog_wdg.jog_a_plus_button
        button.setVisible(True)
        button.setDown(True)
        button.pressed.emit()
        try:
            self.wait_native(lambda: any(d.startswith(b'$J') for d in port.written))
            command = next(d for d in port.written if d.startswith(b'$J'))
            self.assertEqual(command.strip(), b'$J=G91 G21 A0.846666667 F254.000000000')
        finally:
            button.setDown(False)
            tool._stop_continuous_jog()
            self.wait_native(lambda: tool.grbl._grbl_op is None)

    def test_held_a_button_stays_enabled_and_refresh_keeps_the_jog(self):
        from PyQt6 import QtTest

        port = self.native_ready()
        self.tool.grbl._grbl_caps = dict(self.tool.grbl._grbl_caps or {}, axes='XYZA')
        button = self.tool.ui.jog_wdg.jog_a_plus_button
        button.setVisible(True)
        button.setDown(True)
        button.pressed.emit()
        self.wait_native(lambda: any(d.startswith(b'$J') for d in port.written))
        self.assertEqual(self.tool.grbl._grbl_op.name, 'continuous jog')
        self.tool._apply_machine_state()
        self.assertTrue(button.isEnabled())
        self.assertTrue(button.isDown())
        self.assertFalse(self.tool.ui.zero_axs_wdg.grbl_zeroa_button.isEnabled())
        self.tool._refresh_continuous_jog()
        self.assertIsNotNone(self.tool._continuous_jog)     # the refresh did not stop the held jog
        self.assertFalse(self.tool._native_jog['stopped'])
        button.setDown(False)
        self.tool._refresh_continuous_jog()
        self.wait_native(lambda: self.tool.grbl._grbl_op is None)
        self.assertIn(b'\x85', port.written)

    def test_native_alarm_and_lost_ack_latch_recovery(self):
        for alarm in (True, False):
            with self.subTest(alarm=alarm):
                port = NativeJogFake()
                port.alarm = alarm
                port, button = self.native_hold(port)
                if not alarm:
                    port.silent = True
                self.wait_native(lambda: self.tool.grbl._grbl_op is None)
                self.assertEqual(self.tool.grbl._grbl_recovery, 'needs_reset')
                self.assertIn(b'\x85', port.written)
                self.assertIsNone(self.tool.grbl._grbl_reserve('jog', motion=True))
                self.tool._stop_continuous_jog()
                button.setDown(False)
                self.tool.grbl._grbl_recovery = None

    def test_unidentified_or_old_grbl_cannot_offer_continuous(self):
        for banner in (b'ok\n', b"Grbl 0.9j ['$' for help]\n"):
            port = NativeJogFake(banner)
            self.tool.grbl.grbl_ser_port = port
            attempt = object()
            self.tool.grbl._grbl_connect_attempt = attempt
            self.tool._grbl_read_units_after_connect = MagicMock()
            self.tool._grbl_connect_finish('fake', port, attempt)
            self.assertFalse(self.tool.ui.continuous_jog_cb.isEnabled())
            self.assertTrue(self.tool.ui.continuous_jog_cb.toolTip())
            self.assertEqual(port.written, [])

    def test_continuous_press_release_hide_switch_focus_and_stop_all_brake(self):
        from PyQt6 import QtTest

        # the guard timer (50 ms) may fire inside processEvents; the OS focus of the test run must not decide
        for focus in (patch.object(QtWidgets.QApplication, 'applicationState',
                                   return_value=QtCore.Qt.ApplicationState.ApplicationActive),
                      patch.object(QtWidgets.QWidget, 'isActiveWindow', return_value=True)):
            focus.start()
            self.addCleanup(focus.stop)
        port = DockJogFake()
        self.connect(port)
        self.tool.ui.jog_fr_entry.set_value(150)
        self.tool.ui.continuous_jog_cb.setChecked(True)
        self.show_jog_page()
        button = self.tool.ui.jog_wdg.jog_right_button

        def press():
            # a hidden button keeps its pressed state; each press here is a fresh hold
            if button.isDown():
                button.setDown(False)
            QtTest.QTest.mousePress(button, QtCore.Qt.MouseButton.LeftButton)
            _qapp.processEvents()

        def release_op():
            # the queued wait_for_stop is not run here; free the port for the next press
            if self.tool.grbl._grbl_op is not None:
                self.tool.grbl._grbl_release(self.tool.grbl._grbl_op)

        press()
        self.assertEqual(port.started, [(0, 0, 150.0)])
        self.assertTrue(self.tool._continuous_jog_timer.isActive())
        self.assertFalse(any(b'$J' in data or b'G1' in data for data in port.written))
        QtTest.QTest.mouseRelease(button, QtCore.Qt.MouseButton.LeftButton)
        _qapp.processEvents()
        self.assertEqual(port.stopped, 1)
        self.assertIsNone(self.tool._continuous_jog)
        self.assertEqual(len(port.started), 1)  # a release is never a fixed step
        release_op()

        press()
        self.dock.hide()
        _qapp.processEvents()
        self.assertEqual(port.stopped, 2)
        self.assertIsNone(self.tool._continuous_jog)
        release_op()

        self.dock.show()
        press()
        self.console().jog_collapse_button.setChecked(True)
        self.assertEqual(port.stopped, 3)
        self.assertIsNone(self.tool._continuous_jog)
        release_op()

        self.console().expand_jog()
        press()
        with patch.object(QtWidgets.QApplication, 'applicationState',
                          return_value=QtCore.Qt.ApplicationState.ApplicationInactive):
            self.tool._refresh_continuous_jog()
        self.assertEqual(port.stopped, 4)
        self.assertIsNone(self.tool._continuous_jog)
        release_op()

        press()
        self.tool._grbl_set_ui_connected(False)
        self.assertEqual(port.stopped, 5)
        self.assertIsNone(self.tool._continuous_jog)
        release_op()

        self.connect(port)
        self.tool.ui.continuous_jog_cb.setChecked(True)
        press()
        self.tool.ui.estop_button.click()
        _qapp.processEvents()
        self.assertEqual(port.stopped, 6)
        self.assertIn(b'!', port.written)

    def test_release_all_releases_every_key_even_when_one_action_fails(self):
        from appPlugins.ToolGcodeSender import SenderKeys

        class HeldAction:
            def __init__(self, fails):
                self.fails = fails

            def run(self, tool, pressed):
                self.pressed = pressed
                if self.fails and not pressed:
                    raise RuntimeError('release failed')

        held = HeldAction(False)
        broken = HeldAction(True)
        tool = SimpleNamespace(_sender_keys_down={1: broken, 2: held})
        broken.run(tool, True)
        held.run(tool, True)
        SenderKeys.release_all(tool)      # focus loss: no key release will come later
        self.assertFalse(broken.pressed)
        self.assertFalse(held.pressed)
        SenderKeys.release_all(SimpleNamespace())     # a tool without held keys is fine too

    def test_dispatch_key_release_ends_the_action_even_when_it_fails(self):
        from appPlugins.ToolGcodeSender import SenderKeys

        class HeldAction:
            def run(self, tool, pressed):
                tool.jogging = pressed
                if not pressed:
                    raise RuntimeError('release failed')

        tool = SimpleNamespace(jogging=False, _sender_keys_down={})
        key = QtCore.Qt.Key.Key_Right
        press = QtGui.QKeyEvent(QtCore.QEvent.Type.KeyPress, key, QtCore.Qt.KeyboardModifier.NoModifier)
        release = QtGui.QKeyEvent(QtCore.QEvent.Type.KeyRelease, key, QtCore.Qt.KeyboardModifier.NoModifier)
        with patch.object(SenderKeys.shortcuts, 'registry') as registry:
            registry.return_value.match.return_value = [HeldAction()]
            for attempt in range(2):
                with self.subTest(attempt=attempt):
                    self.assertTrue(SenderKeys.dispatch(tool, press))
                    self.assertTrue(tool.jogging)
                    self.assertTrue(SenderKeys.dispatch(tool, release))
                    self.assertFalse(tool.jogging)
                    self.assertFalse(SenderKeys.dispatch(tool, release))

    def _press_continuous_jog(self, port):
        from PyQt6 import QtTest

        # the guard timer (50 ms) may fire inside processEvents; the OS focus must not decide
        for focus in (patch.object(QtWidgets.QApplication, 'applicationState',
                                   return_value=QtCore.Qt.ApplicationState.ApplicationActive),
                      patch.object(QtWidgets.QWidget, 'isActiveWindow', return_value=True)):
            focus.start()
            self.addCleanup(focus.stop)
        self.connect(port)
        self.tool.ui.jog_fr_entry.set_value(150)
        self.tool.ui.continuous_jog_cb.setChecked(True)
        self.show_jog_page()
        button = self.tool.ui.jog_wdg.jog_right_button
        QtTest.QTest.mousePress(button, QtCore.Qt.MouseButton.LeftButton)
        _qapp.processEvents()
        self.assertEqual(port.started, [(0, 0, 150.0)])
        self.addCleanup(self._release_jog_op)
        return button

    def _release_jog_op(self):
        # the queued wait_for_stop is not run here; free the port after the test
        if self.tool.grbl._grbl_op is not None:
            self.tool.grbl._grbl_release(self.tool.grbl._grbl_op)

    def test_continuous_jog_refresh_failure_stops_the_jog(self):
        port = DockJogFake()
        self._press_continuous_jog(port)
        port.refresh_jog = Mock(side_effect=OSError('port gone'))
        self.tool._refresh_continuous_jog()       # an unreadable port state stops the jog
        self.assertIsNone(self.tool._continuous_jog)
        self.assertFalse(self.tool._continuous_jog_timer.isActive())
        self.assertEqual(port.stopped, 1)

    def test_stop_continuous_jog_failure_latches_recovery_on_the_same_port(self):
        port = DockJogFake()
        self._press_continuous_jog(port)
        op = self.tool.grbl._grbl_op
        port.stop_jog = Mock(side_effect=OSError('port gone'))
        self.tool._continuous_jog_timer.stop()
        with patch.object(self.tool, '_continuous_jog_timer') as timer:
            timer.stop.side_effect = RuntimeError('timer destroyed')
            self.tool._stop_continuous_jog()
        port.stop_jog.assert_called_once_with()
        self.assertIsNone(self.tool._continuous_jog)
        self.assertFalse(self.tool._continuous_jog_timer.isActive())
        # the stop is unconfirmed: no new motion on this port until Reset/Home clears the recovery
        self.assertEqual(self.tool.grbl._grbl_recovery, 'needs_reset')
        self.assertTrue(op.failed)

    def test_stop_continuous_jog_failure_on_a_stale_port_latches_nothing(self):
        stale, current = DockJogFake(), DockJogFake()
        stale.stop_jog = Mock(side_effect=OSError('port gone'))
        op = SimpleNamespace(port=current)
        grbl = SimpleNamespace(_grbl_op_lock=threading.Lock(), grbl_ser_port=current,
                               _grbl_op=op, _grbl_recovery=None, _grbl_failure_locked=Mock())
        tool = SimpleNamespace(_jog_hold_pending=None, _jog_hold_ready=None,
                               _continuous_jog=(stale, object()), _continuous_jog_timer=Mock(),
                               _native_jog=None, grbl=grbl)
        tool._continuous_jog_timer.stop.side_effect = RuntimeError('timer destroyed')
        ToolGCodeSender._stop_continuous_jog(tool)
        stale.stop_jog.assert_called_once_with()
        self.assertIsNone(tool._continuous_jog)
        self.assertIsNone(grbl._grbl_recovery)    # the replacement port's machine is unaffected
        grbl._grbl_failure_locked.assert_not_called()

        # an internal state error is not masked by the adapter-failure handling
        stale.stop_jog = Mock(side_effect=KeyError('jog state'))
        tool._continuous_jog = (stale, object())
        with self.assertRaises(KeyError):
            ToolGCodeSender._stop_continuous_jog(tool)

    def test_release_held_jog_stops_the_button_when_a_key_release_fails(self):
        port = DockJogFake()

        class BrokenAction:
            def run(self, _tool, _pressed):
                raise KeyError('jog state')

        tool = SimpleNamespace(_jog_hold_pending=None, _jog_hold_ready=None,
                               _sender_keys_down={1: BrokenAction()},
                               _continuous_jog=(port, object()), _continuous_jog_timer=Mock(),
                               _native_jog=None,
                               grbl=SimpleNamespace(grbl_ser_port=port))
        tool._stop_continuous_jog = lambda: ToolGCodeSender._stop_continuous_jog(tool)
        tool.release_held_jog = lambda: ToolGCodeSender.release_held_jog(tool)
        tool._reconnect_stop = Mock()
        tool._ecut_motion_dialog = None
        tool.grbl._grbl_shutdown = Mock()
        with self.assertRaises(KeyError):
            ToolGCodeSender.stop_machine(tool)
        tool.grbl._grbl_shutdown.assert_called_once_with()
        self.assertEqual(port.stopped, 1)       # ...but the held button was released anyway

        tool._continuous_jog = (port, object())
        tool._reconnect_stop.side_effect = RuntimeError('reconnect timer destroyed')
        tool._ecut_motion_dialog = dialog = Mock()
        with self.assertRaises(RuntimeError):
            ToolGCodeSender.stop_machine(tool)
        self.assertEqual(port.stopped, 2)
        dialog.close.assert_called_once_with()
        self.assertEqual(tool.grbl._grbl_shutdown.call_count, 2)

    def test_native_continuous_jog_stop_survives_failing_write_and_a_destroyed_entry(self):
        port = DockJogFake()
        entries = [Mock(), Mock()]
        entries[0].setEnabled.side_effect = RuntimeError('entry destroyed')
        native = {'op': object(), 'stopped': False, 'entries': entries}
        grbl = SimpleNamespace(_grbl_op_lock=threading.Lock(), grbl_ser_port=port,
                               _grbl_write_realtime_locked=Mock(side_effect=OSError('dead')),
                               _grbl_failure_locked=Mock())
        tool = SimpleNamespace(_jog_hold_pending=object(), _jog_hold_ready=object(),
                               _continuous_jog=(port, object()), _continuous_jog_timer=Mock(),
                               _native_jog=native, grbl=grbl)
        tool._continuous_jog_timer.stop.side_effect = RuntimeError('timer destroyed')
        ToolGCodeSender._stop_continuous_jog(tool)
        grbl._grbl_write_realtime_locked.assert_called_once_with(b'\x85')
        self.assertIsNone(tool._continuous_jog)
        self.assertIsNone(tool._native_jog)
        self.assertTrue(native['stopped'])
        # the write failed: the operation is marked failed instead of vanishing silently
        grbl._grbl_failure_locked.assert_called_once_with(native['op'], 'port_error')
        entries[0].setEnabled.assert_called_once_with(True)
        entries[1].setEnabled.assert_called_once_with(True)


class TestDockTabWrap(unittest.TestCase):
    TITLES = {'camera': 'Camera calibration', 'io': 'Inputs and outputs of the machine',
              'overrides': 'Feed and spindle overrides'}

    def setUp(self):
        tool = idle_tool()
        self.console = GrblConsole(tool)
        self.addCleanup(drop_console_event_filters)
        self.addCleanup(self.console.deleteLater)
        self.addCleanup(self.console.close)
        for key, title in self.TITLES.items():
            self.console.set_page(key, title, QtWidgets.QWidget())
        self.console.show()
        self.strip = self.console._tab_strip
        self.buttons = self.strip._buttons
        # the dock cannot get narrower than the strip
        self.assertGreaterEqual(self.console.minimumSizeHint().width(), self.strip.minimumSizeHint().width())
        # alone, the strip can be sized freely (the other dock content has its own minimum width)
        self.strip.setParent(None)
        self.addCleanup(self.strip.deleteLater)
        self.strip.show()

    def at(self, width):
        self.strip.resize(width, self.strip.heightForWidth(width))
        _qapp.processEvents()
        self.assertEqual(self.strip.width(), width)
        return [b for b in self.buttons if b.isVisibleTo(self.strip)]

    @staticmethod
    def rows(buttons):
        return sorted({b.y() for b in buttons})

    def assert_inside(self, buttons, width):
        for b in buttons:
            self.assertTrue(0 <= b.x() and b.x() + b.width() <= width, (b.text(), b.geometry()))
        for a in buttons:
            for b in buttons:
                if a is not b and a.y() == b.y():
                    self.assertFalse(a.geometry().intersects(b.geometry()), (a.text(), b.text()))

    def test_hidden_and_disabled_tabs(self):
        self.console.set_page_visible('camera', False)
        self.console.set_page_enabled('console', False)
        shown = self.at(self.strip.sizeHint().width())
        self.assertEqual(len(shown), len(self.buttons) - 1)
        index = self.console.tab_index('console')
        self.assertFalse(self.buttons[index].isEnabled())
        before = self.console.tabs.currentIndex()
        QtTest.QTest.mouseClick(self.buttons[index], QtCore.Qt.MouseButton.LeftButton)
        self.assertEqual(self.console.tabs.currentIndex(), before)

    def test_camera_is_last_and_current_page_survives_insertion(self):
        camera = self.console.page('camera')
        self.console.show_page('camera')
        macros = QtWidgets.QWidget()
        self.console.set_page('macros', 'Buttons', macros)
        self.assertIs(self.console.tabs.currentWidget(), camera)
        self.assertEqual([self.console.tabs.widget(i) for i in range(self.console.tabs.count())],
                         [self.console.page(key) for key in ('program', 'console', 'macros', 'io', 'overrides', 'camera')])

    def test_every_tab_button_selects_its_page(self):
        selector = self.buttons[-1]
        self.assertEqual(selector.focusPolicy(), QtCore.Qt.FocusPolicy.StrongFocus)
        selector.setFocus()
        QtTest.QTest.keyClick(selector, QtCore.Qt.Key.Key_Space)      # the keyboard activates a tab button
        self.assertEqual(self.console.tabs.currentIndex(), len(self.buttons) - 1)
        self.strip.setLayoutDirection(QtCore.Qt.LayoutDirection.RightToLeft)     # reflow on a direction change
        _qapp.processEvents()
        for i, button in enumerate(self.buttons):
            QtTest.QTest.mouseClick(button, QtCore.Qt.MouseButton.LeftButton)
            self.assertEqual(self.console.tabs.currentIndex(), i)
            self.assertTrue(button.isChecked())


ALL_ACTIONS = ('connect', 'start', 'hold', 'resume', 'next_block', 'stop', 'estop', 'reset', 'unlock', 'home', 'jog',
               'zero', 'wcs', 'spindle', 'spindle_off', 'override', 'rapid_override', 'console', 'macro', 'probe', 'edit', 'config')
IDLE_NO = ('resume', 'next_block', 'hold')


class TestActionRules(unittest.TestCase):
    """Which action the machine situation permits (the rows of ACTION_RULES)."""

    def make(self):
        fake = FakeGrbl()
        tool = make_stream_tool(fake)
        tool._plugin_active = True
        tool.op_changed_sig.emit.side_effect = tool._apply_machine_state
        fake.written.clear()
        return tool, fake

    def test_macro_stops_on_error_after_ok(self):
        for timing in ('buffered', 'fragmented', 'before_next_write'):
            with self.subTest(timing=timing):
                tool, fake = self.make()
                fake.replies['G91'] = ['ok', 'error:20']
                if timing == 'fragmented':
                    def fragment():
                        if fake.written[-1] == b'G91\n' and fake.rx:
                            fake.rx[:] = [b'ok\n', b'err']
                        elif not fake.rx:
                            fake.rx.append(b'or:20\n')
                            fake.read_hook = None

                    fake.read_hook = fragment
                elif timing == 'before_next_write':
                    fake.replies['G91'] = ['ok']
                    transact = tool.grbl._grbl_transact

                    def delayed(op, command, *args, **kwargs):
                        result = transact(op, command, *args, **kwargs)
                        if command == 'G91':
                            fake.rx.append(b'error:20\n')
                        return result

                    tool.grbl._grbl_transact = delayed
                tool.run_macro(['G91', 'G0 X1'])
                self.assertIn(b'G91\n', fake.written)
                self.assertNotIn(b'G0 X1\n', fake.written)

    def test_contradicted_probe_ack_blocks_recovery_retract(self):
        idle = b'<Idle|MPos:0,0,0>\n'
        for response in (None, [b'error:20\n' + idle], [b'err', b'or:20\n', idle]):
            with self.subTest(response=response):
                tool, fake = self.make()
                client = tool.grbl
                op = client._grbl_reserve('probe', motion=True)
                fake.replies['G91'] = ['ok', 'error:20'] if response is None else ['ok']
                _, status = client._grbl_transact(op, 'G91')
                if response is not None:
                    self.assertEqual(status, 'ok')

                    def status_reply():
                        fake.rx[:] = response
                        fake.read_hook = None

                    fake.read_hook = status_reply
                    report = client._grbl_query_status(op)
                client._grbl_transact(op, 'G0 Z1')
                self.assertNotIn(b'G0 Z1\n', fake.written)
                self.assertIn(b'!', fake.written)
                self.assertEqual(client._grbl_recovery, 'needs_reset')
                if response is not None:
                    self.assertIsNone(report)

    def situation(self, tool, name):
        if name == 'not_connected':
            tool.grbl.grbl_ser_port = None
            tool.grbl._grbl_connected = False
        elif name == 'needs_reset':
            tool.grbl._grbl_recovery = 'needs_reset'
        elif name == 'braking':
            tool._grbl_stop_phase = 'braking'
        elif name == 'reset_pending':
            tool.grbl._grbl_reset_pending = True
        elif name == 'needs_home':
            tool.grbl._grbl_recovery = 'needs_home'
        elif name == 'alarm':
            tool.grbl._controller_state = 'Alarm'
        elif name == 'held':
            tool.grbl._controller_state = 'Hold'
        elif name == 'probe':
            tool.grbl._grbl_reserve('probe', motion=True)
        elif name == 'console_tool':
            tool.grbl._grbl_reserve('command', motion=True)      # a console M6 that waits for the operator
            tool._console_tool_op = tool.grbl._grbl_op
        elif name == 'tool_pause':
            tool._tool_pause = SimpleNamespace(tool=2)
        elif name == 'tool_pause_probe':
            tool._tool_pause = SimpleNamespace(tool=2)
            tool.grbl._grbl_reserve('probe', motion=True)
        elif name.startswith('stream'):
            tool.grbl._grbl_reserve('stream', motion=True)
            tool.grbl._controller_state = {'stream_check': 'Check', 'stream_hold': 'Hold', 'stream_door': 'Door',
                                           'stream_tool': 'Tool', 'stream_step': 'Idle', 'stream_run': 'Run'}[name]
            tool._step_waiting = name == 'stream_step'

    def test_reconnect_keeps_the_recovery_of_its_own_controller_and_start_tells_why(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
        tool, _fake = self.make()
        tool._grbl_read_units_after_connect = MagicMock()

        def connect(port):
            if isinstance(port, FakeGrbl):
                port._send("Grbl 1.1h ['$' for help]")
            tool.grbl.grbl_ser_port = port
            attempt = tool.grbl._grbl_connect_attempt = object()
            tool._grbl_connect_finish('port', port, attempt)
        # a real machine that needs Home still needs it after a reconnect, and Start says why it is off
        tool.grbl._grbl_recovery = 'needs_home'
        connect(FakeGrbl())
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')
        tool._apply_machine_state()
        self.assertFalse(tool.ui.start_button.setEnabled.call_args.args[0])
        self.assertIn(tool.action_allowed('start'), tool.ui.start_button.setToolTip.call_args.args[0])
        # each new virtual port is a new controller in memory: no recovery of the controller before it
        for backend in ('virtual_grbl', 'virtual_grblhal'):
            port = create_virtual_port(backend)
            self.addCleanup(port.close)
            connect(port)
            self.assertIsNone(tool.grbl._grbl_recovery, backend)
            tool.grbl._grbl_recovery = 'needs_reset'       # a Stop on the virtual controller
        # back on the real machine: its own recovery is back
        connect(FakeGrbl())
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')

    ROWS = (
        ('not_connected', ('connect', 'estop', 'edit')),
        ('needs_reset', ('reset', 'stop', 'estop', 'spindle_off')),
        ('braking', ('reset', 'stop', 'estop', 'spindle_off')),
        ('reset_pending', ('reset', 'stop', 'estop', 'spindle_off')),
        ('held', ('resume', 'stop', 'estop', 'reset', 'spindle_off', 'console')),
        ('needs_home', ('home', 'reset', 'unlock', 'estop', 'spindle_off')),
        ('alarm', ('unlock', 'home', 'reset', 'stop', 'estop', 'console', 'spindle_off')),
        ('probe', ('stop', 'estop')),
        ('console_tool', ('resume', 'stop', 'estop')),
        ('tool_pause_probe', ('stop', 'estop')),
        ('tool_pause', ('resume', 'stop', 'estop', 'reset', 'jog', 'probe', 'zero', 'console', 'spindle',
                        'macro', 'home', 'spindle_off')),
        ('stream_check', ('stop', 'estop')),
        ('stream_hold', ('resume', 'stop', 'estop', 'override', 'rapid_override')),
        ('stream_door', ('resume', 'stop', 'estop', 'override', 'rapid_override')),
        ('stream_tool', ('jog', 'console', 'resume', 'stop', 'estop')),
        ('stream_step', ('next_block', 'hold', 'stop', 'estop', 'override', 'rapid_override', 'spindle', 'spindle_off')),
        ('stream_run', ('hold', 'stop', 'estop', 'override', 'rapid_override', 'spindle', 'spindle_off')),
        ('idle', tuple(name for name in ALL_ACTIONS if name not in IDLE_NO)),
    )

    def test_action_rules(self):
        for name, allowed in self.ROWS:
            with self.subTest(situation=name):
                tool, _fake = self.make()
                self.situation(tool, name)
                for action in ALL_ACTIONS:
                    reason = tool.action_allowed(action)
                    if action in allowed:
                        self.assertIsNone(reason, action)
                    else:
                        self.assertTrue(reason, action)
                # each operator widget is enabled exactly when its action is allowed
                tool.ui.spindle_button.isChecked.return_value = False
                tool._apply_machine_state()
                for path, action in WIDGET_ACTIONS.items():
                    widget = operator.attrgetter(path)(tool.ui)
                    self.assertEqual(widget.setEnabled.call_args.args[0], action in allowed, path)
                self.assertEqual(tool.ui.jog_wdg.setEnabled.call_args.args[0], 'jog' in allowed)
                for button, byte in tool.ui.ov_buttons.values():
                    action = 'rapid_override' if byte in (b'\x95', b'\x96', b'\x97') else 'override'
                    self.assertEqual(button.setEnabled.call_args.args[0], action in allowed)

    def test_resume_of_a_console_tool_change_acknowledges_then_cycle_starts(self):
        tool, fake = self.make()
        self.situation(tool, 'console_tool')
        self.assertTrue(tool._on_resume_button())
        self.assertEqual([b for b in fake.written if b in (b'\xa3', b'~')], [b'\xa3', b'~'])
        # a typed M6 opens the Resume while its line waits for the answer, and closes it after it
        tool, fake = self.make()
        tool.grbl._grbl_caps = {'manual_tool_change': True}
        tool._invalidate_coordinates = tool._invalidate_configuration = MagicMock()
        tool._command_history = MagicMock()
        tool.op_changed_sig = MagicMock()
        tool.ui.grbl_command_entry.get_value = lambda: 'M6 T1'
        op, seen = SimpleNamespace(name='command', motion=True), []
        tool.grbl._grbl_transact = lambda *a, **k: (seen.append(tool._console_tool_op), ('', 'ok'))[1]
        tool.grbl._grbl_start_op = lambda name, task, **k: task(op)
        tool._grbl_queue_tool_command = lambda cmd: False
        tool._setting_lines_done = lambda *a: 'ok'
        tool.on_grbl_send_command()
        self.assertEqual(seen, [op])
        self.assertIsNone(tool._console_tool_op)
        # no flag, no Resume: another console operation stays Stop only
        tool, fake = self.make()
        tool.grbl._grbl_reserve('command', motion=True)
        self.assertTrue(tool.action_allowed('resume'))
        # the controller waits in Tool with no operation (the `ok` of the M6 came): Resume is there as well
        tool, fake = self.make()
        tool.grbl._controller_state = 'Tool'
        self.assertIsNone(tool.action_allowed('resume'))
        # a machine that moves by itself (Run, no operation of ours): Stop holds, then resets
        tool, fake = self.make()
        tool.grbl._controller_state = 'Run'
        fake.state = 'Hold:0'
        self.assertIsNone(tool.action_allowed('stop'))
        tool._hold_now()
        self.assertIn(b'!', fake.written)
        self.assertIsNone(tool.action_allowed('reset'))     # Stop holds; Reset is then the way on

    def test_rapid_override_refused_for_an_ecut_stream(self):
        tool, fake = self.make()
        fake.prepare_program = MagicMock()
        self.situation(tool, 'stream_run')
        self.assertIsNone(tool.action_allowed('override'))
        self.assertTrue(tool.action_allowed('rapid_override'))
        tool.on_grbl_override(b'\x96')
        tool.on_grbl_override(b'\x91')
        self.assertNotIn(b'\x96', b''.join(fake.written))
        self.assertIn(b'\x91', b''.join(fake.written))
        # a held program takes only what the port names
        fake.available_overrides = lambda: {'feed', 'rapid'}
        button = MagicMock()
        button.toolTip.return_value = ''
        tool.ui.ov_buttons = {'s': (button, b'\x9a')}
        tool._apply_machine_state()
        self.assertFalse(button.setEnabled.call_args.args[0])
        self.assertIn('E-Cut', button.setToolTip.call_args.args[0])
        tool.on_grbl_override(b'\x9a')
        self.assertNotIn(b'\x9a', b''.join(fake.written))

    def test_wcs_selector(self):
        from appPlugins.ToolGcodeSender.SenderStatusUI import SenderStatusStrip
        tool, fake = self.make()
        strip = tool.ui.status_strip = SenderStatusStrip()
        self.addCleanup(strip.deleteLater)
        fake.replies['$G'] = ['[GC:G0 G55 G17 G21 G90 G94 M5 M9 T0 F0 S0]', 'ok']
        tool.on_wcs_selected('G55')
        self.assertEqual(fake.commands()[:2], ['G55', '$G'])
        tool._on_status_report({'state': 'Idle'})
        self.assertEqual(strip.wcs_label.text(), 'G55')
        # the active WCS changed on the controller: the next report shows it
        tool._active_wcs = 'G57'
        tool._on_status_report({'state': 'Idle'})
        self.assertEqual(strip.wcs_label.text(), 'G57')
        # in a job the menu does not open and a selection writes nothing
        self.situation(tool, 'stream_run')
        tool._apply_machine_state()
        fake.written.clear()
        with patch('PyQt6.QtWidgets.QMenu.exec') as menu_exec:
            tool._on_wcs_label_clicked()
        menu_exec.assert_not_called()
        tool.on_wcs_selected('G58')
        self.assertEqual(fake.written, [])

    def test_overlay_not_homed_and_wcs_after_console_command(self):
        tool, fake = self.make()
        tool.view3d = MagicMock()
        tool.app.options = {}
        tool._report_scale = lambda: 1.0
        tool._grbl_settings = {22: 1.0}
        tool._on_status_report({'state': 'Idle', 'mpos': (1, 2, 3), 'wco': (0, 0, 0)})
        self.assertTrue(tool.view3d.set_coordinates.call_args.kwargs['not_homed'])
        tool.on_grbl_homing()
        tool._on_status_report({'state': 'Idle', 'mpos': (1, 2, 3), 'wco': (0, 0, 0)})
        self.assertFalse(tool.view3d.set_coordinates.call_args.kwargs['not_homed'])
        tool._grbl_settings = {22: 0.0}
        tool._homed_this_session = False
        tool._on_status_report({'state': 'Idle', 'mpos': (1, 2, 3), 'wco': (0, 0, 0)})
        self.assertFalse(tool.view3d.set_coordinates.call_args.kwargs['not_homed'])
        # a console G55 reads the active WCS after it
        fake.replies['$G'] = ['[GC:G0 G55 G17 G21 G90 G94 M5 M9 T0 F0 S0]', 'ok']
        fake.written.clear()
        tool.ui.grbl_command_entry.get_value.return_value = 'G55'
        tool.on_grbl_send_command()
        self.assertEqual([c for c in fake.commands() if c != '?'][:2], ['G55', '$G'])
        self.assertEqual(tool._active_wcs, 'G55')

    def test_work_position_requires_one_modal_frame_and_unit(self):
        for modal, expected in (('G55 G20', ['G10 L20 P2 X1']), ('G55', []), ('G55 G20 G21', []),
                                ('G54 G55 G21', []), ('G21', []), ('G59.3 g20', ['G10 L20 P9 X1']),
                                ('G54 G21 G55X', []), ('G54 G21 G20X', [])):
            with self.subTest(modal=modal):
                tool, fake = self.make()
                tool.units = 'MM'
                fake.replies['$G'] = ['[MSG:using G54]', '[GC:G0 %s G90]' % modal, 'ok']
                tool.set_work_position({'X': 25.4})
                self.assertEqual([cmd for cmd in fake.commands() if cmd.startswith('G10')], expected)

    def test_set_work_position(self):
        tool, fake = self.make()
        tool.app.decimals = 4
        tool.units = 'MM'
        fake.replies['$G'] = ['[GC:G0 G55 G17 G21 G90 G94 M5 M9 T0 F0 S0]', 'ok']
        tool.set_work_position({'X': 12.5})
        self.assertEqual([c for c in fake.commands() if c != '?'], ['$G', 'G10 L20 P2 X12.5'])
        # the DRO shows an inch job in inches: the typed value is an inch value, also in a mm application
        fake.written.clear()
        tool._target = lambda: SimpleNamespace(units='IN')
        tool._last_work = (0.5, 0.0, 0.0)
        with patch.object(QtWidgets.QInputDialog, 'getDouble', return_value=(0.5, True)) as ask:
            tool.on_dro_clicked('X')
        self.assertEqual(ask.call_args.args[3], 0.5)
        self.assertEqual([c for c in fake.commands() if c != '?'], ['$G', 'G10 L20 P2 X12.7'])

    def test_get_report_keeps_home_possible_after_a_reset(self):
        tool, fake = self.make()
        tool.grbl._grbl_recovery = 'needs_home'
        fake.replies['?'] = ['<Alarm|MPos:0.000,0.000,0.000|FS:0,0>']
        tool.on_grbl_report()
        tool.on_grbl_homing()
        self.assertIn('$H', fake.commands())

    def test_edge_result_sets_zero(self):
        frame = ('G54', (0.0, 0.0, 0.0), False)
        base = {'units': 'MM', 'safety_generation': 0, 'frame': frame}
        cases = [
            (dict(base, kind='edge', contacts={'xplus': (10.0, 0.0, 0.0)}, contact=(10.0, 0.0, 0.0)),
             'G10 L20 P1 X-3'),
            (dict(base, kind='edge', contacts={'xminus': (10.0, 0.0, 0.0)}, contact=(10.0, 0.0, 0.0)),
             'G10 L20 P1 X-1'),
            (dict(base, kind='center', center=(6.0, 1.0)), 'G10 L20 P1 X2 Y-1'),
        ]
        for result, expected in cases:
            with self.subTest(case='edge_or_center_result', expected=expected):
                tool, fake = self.zero_tool(result, mpos=(8.0, 0.0, 0.0))
                tool.ui.edge_tool_dia_entry.get_value.return_value = 2.0
                tool.on_edge_set_zero()
                self.assertEqual(self.zero_writes(fake), [expected])
        with self.subTest(case='wpos_reports_with_the_offset_in_some_of_them'):
            tool, fake = self.zero_tool(cases[0][0], mpos=(8.0, 0.0, 0.0))
            tool.ui.edge_tool_dia_entry.get_value.return_value = 2.0
            write, asked = fake.write, []

            def wpos_only(data):
                if data == b'?':
                    asked.append(data)
                    wco = '|WCO:1.000,0.000,0.000' if len(asked) % 3 == 0 else ''
                    fake.replies['?'] = ['<Idle|WPos:7.000,0.000,0.000|FS:0,0%s>' % wco]
                return write(data)

            fake.write = wpos_only
            tool.on_edge_set_zero()
            self.assertEqual(self.zero_writes(fake), [cases[0][1]])
        with self.subTest(case='changed_wcs_uses_machine_position'):
            # probed at machine X20 in G54 (origin X0); G55 (origin X10) selected; at machine X25 the click makes
            # the machine X25 the zero of G55's X... the edge at machine X20 is X5 away
            result = {'units': 'MM', 'safety_generation': 0, 'frame': ('G54', (0.0, 0.0, 0.0), False),
                      'kind': 'edge', 'contacts': {'xplus': (20.0, 0.0, 0.0)}, 'contact': (20.0, 0.0, 0.0)}
            tool, fake = self.zero_tool(result, mpos=(25.0, 0.0, 0.0), wcs='G55',
                                        offsets=('10.000,0.000,0.000', '0.000,0.000,0.000'))
            tool.on_edge_set_zero()
            self.assertEqual(self.zero_writes(fake), ['G10 L20 P2 X5'])
        with self.subTest(case='refused_after_reset_or_with_g92'):
            result = {'units': 'MM', 'safety_generation': 0, 'frame': ('G54', (0.0, 0.0, 0.0), False),
                      'kind': 'edge', 'contacts': {'xplus': (20.0, 0.0, 0.0)}, 'contact': (20.0, 0.0, 0.0)}
            tool, fake = self.zero_tool(dict(result), mpos=(25.0, 0.0, 0.0))
            tool.grbl._grbl_safety_generation += 1       # a Stop or reset after the probe
            tool.on_edge_set_zero()
            self.assertEqual(self.zero_writes(fake), [])
            tool, fake = self.zero_tool(dict(result), mpos=(25.0, 0.0, 0.0),
                                        offsets=('0.000,0.000,0.000', '1.000,0.000,0.000'))
            tool.on_edge_set_zero()
            self.assertEqual(self.zero_writes(fake), [])
        with self.subTest(case='refused_after_the_report_units_changed'):
            result = {'units': 'MM', 'safety_generation': 0, 'frame': ('G54', (0.0, 0.0, 0.0), False),
                      'kind': 'edge', 'contacts': {'xplus': (10.0, 0.0, 0.0)}, 'contact': (10.0, 0.0, 0.0),
                      'report_inches': False}
            tool, fake = self.zero_tool(dict(result), mpos=(1.0, 0.0, 0.0))
            tool.grbl._grbl_report_inches = True         # $13=1 after the probe: the machine reports X1 inch
            tool.on_edge_set_zero()
            self.assertEqual(self.zero_writes(fake), [])
            self.assertIn('Probe again', str(tool.app.inform.emit.call_args))

    def zero_tool(self, result, mpos, wcs='G54', offsets=('0.000,0.000,0.000', '0.000,0.000,0.000')):
        tool, fake = self.make()
        tool.app.decimals = 4
        tool.app.app_units = 'MM'
        tool.units = 'MM'
        fake.replies['$G'] = ['[GC:G0 %s G17 G21 G90 G94 M5 M9 T0 F0 S0]' % wcs, 'ok']
        fake.replies['$#'] = ['[G54:0.000,0.000,0.000]', '[G55:%s]' % offsets[0], '[G92:%s]' % offsets[1],
                              '[TLO:0.000]', 'ok']
        fake.replies['?'] = ['<Idle|MPos:%.3f,%.3f,%.3f|FS:0,0>' % mpos]
        tool.ui.edge_tool_dia_entry.get_value.return_value = 0.0
        origin = [float(v) for v in offsets[0].split(',')]
        tool._last_work = tuple(m - o for m, o in zip(mpos, origin))
        tool._edge_result = result
        return tool, fake

    @staticmethod
    def zero_writes(fake):
        return [c for c in fake.commands() if c.startswith('G10')]

    def pendant_state(self, tool):
        """Exercise the request handlers in-process; collect queued GUI calls separately."""
        import json
        from io import BytesIO
        from appPlugins.ToolGcodeSender.SenderPendant import PendantServer
        tool.app.options.update(tools_grbl_pendant_enabled=True, tools_grbl_pendant_port=0,
                                tools_grbl_pendant_token='tok', tools_grbl_pendant_motion=True)
        posted = []
        tool.pendant_request_sig = MagicMock()
        tool.pendant_request_sig.emit.side_effect = lambda action, args, generation, session: posted.append(
            (action, args, generation))
        with patch.object(PendantServer, 'start'):
            tool._pendant_start()
        self.addCleanup(tool._pendant_stop)
        tool._pendant_set(connected=True, report_time=tool._pendant_now(), report_session=tool._pendant_session())

        def call(path='/state', body=None):
            cls = tool._pendant._handler()
            handler = object.__new__(cls)
            if body is not None:
                body = dict(self.pendant_args(tool, {}), **body)
            data = json.dumps(body).encode()
            handler.path = path + '?t=tok'
            handler.client_address = ('127.0.0.1', 50000)
            handler.headers = {'Content-Length': str(len(data))}
            handler.rfile = BytesIO(data)
            replies = []
            handler._json = lambda code, payload: replies.append(payload)
            (handler.do_GET if body is None else handler.do_POST)()
            return replies.pop()
        return call, posted

    @staticmethod
    def pendant_args(tool, args):
        from appPlugins.ToolGcodeSender.SenderPendant import PendantServer
        return dict(args, seq=PendantServer.state_number(), machine=tool._pendant_machine())

    def test_pendant_state_ages_shows_recovery_and_units(self):
        from appPlugins.Common.grbl.grbl_protocol import parse_grbl_status_report
        with self.subTest(case='ages_and_goes_not_fresh'):
            tool, fake = self.make()
            call, posted = self.pendant_state(tool)
            clock = [0.0]
            tool._pendant_now = lambda: clock[0]
            report = parse_grbl_status_report('<Idle|MPos:1.000,2.000,3.000|Ov:90,100,110>')
            tool._pendant_report(report)
            state = call()
            self.assertTrue(state['fresh'])
            self.assertEqual(state['report_age'], 0.0)
            self.assertEqual(state['feed_ov'], 90)
            clock[0] = 60.5         # 2 query timeouts later: no report came
            state = call()
            self.assertFalse(state['fresh'])
            self.assertIsNone(state['feed_ov'])
            self.assertEqual(state['available'], [])
            self.assertGreaterEqual(state['report_age'], 60.0)
            self.assertNotIn('report_time', state)
            tool._pendant_report({k: v for k, v in report.items() if k != 'ov'})
            self.assertIsNone(call()['feed_ov'])
            tool._pendant_set(connected=False)
            self.assertFalse(call()['fresh'])
        with self.subTest(case='coordinates_and_units_agree'):
            tool, fake = self.make()
            call, posted = self.pendant_state(tool)
            tool.units = 'MM'
            tool._target().units = 'IN'             # the selected CNCJob is in inch, the Sender (and its jog) in mm
            tool.grbl._grbl_report_inches = False
            tool._pendant_report(parse_grbl_status_report('<Idle|MPos:25.400,50.800,76.200|FS:0,0>'))
            state = call()
            self.assertEqual(state['units'], 'MM')
            self.assertEqual([round(v, 3) for v in state['mpos']], [25.4, 50.8, 76.2])
        with self.subTest(case='shows_the_recovery_need'):
            tool, fake = self.make()
            call, posted = self.pendant_state(tool)
            self.assertIsNone(call()['recovery'])
            tool.grbl._grbl_recovery = 'needs_reset'     # the E-Stop latch
            tool._pendant_report(parse_grbl_status_report('<Idle|MPos:0.000,0.000,0.000|FS:0,0>'))
            state = call()
            self.assertEqual((state['state'], state['recovery'], state['recovery_text']),
                             ('Idle', 'reset', 'Reset needed'))
            tool.grbl._grbl_recovery = 'needs_home'
            tool._pendant_report(parse_grbl_status_report('<Idle|MPos:0.000,0.000,0.000|FS:0,0>'))
            self.assertEqual((call()['recovery'], call()['recovery_text']), ('home', 'Home needed'))

    def test_pendant_refused_request_is_reported_to_the_browser(self):
        tool, fake = self.make()
        call, posted = self.pendant_state(tool)
        self.situation(tool, 'stream_run')
        tool._pendant_set(report_time=tool._pendant_now(), report_session=tool._pendant_session())
        self.assertIsNone(call()['last_refusal'])
        receipt = call('/cmd', {'action': 'home'})
        self.assertEqual(receipt['status'], 'queued')
        action, args, generation = posted.pop()
        tool._on_pendant_request(action, args, generation)       # the slot, on the GUI thread
        refusal = call()['last_refusal']
        self.assertEqual(call()['results'][receipt['id']]['status'], 'refused')
        self.assertEqual((refusal['action'], refusal['seq']), ('home', 1))
        self.assertTrue(refusal['reason'])
        tool._on_pendant_request('home', {}, tool._pendant_generation)
        self.assertEqual(call()['last_refusal']['seq'], 2)
        self.assertEqual(fake.written, [])
        receipt = call('/cmd', {'action': 'hold'})
        tool._on_pendant_request(*posted.pop())
        self.assertEqual(call()['results'][receipt['id']]['status'], 'dispatched')
        self.assertIn(b'!', fake.written)

    def test_pendant_display_is_bound_at_receipt_and_dispatch(self):
        for boundary in ('receipt', 'dispatch'):
            for change in ('machine', 'report', None):
                with self.subTest(boundary=boundary, change=change):
                    tool, fake = self.make()
                    tool.ui.jog_fr_entry.get_value.return_value = 100.0
                    call, posted = self.pendant_state(tool)
                    shown = call()
                    body = dict(action='jog', direction='xplus', step=1, units='MM',
                                seq=shown['seq'], machine=shown['machine'])
                    if boundary == 'dispatch':
                        receipt = call('/cmd', body)
                        self.assertEqual(receipt['status'], 'queued')
                    replacement = FakeGrbl()
                    if change == 'machine':
                        tool.grbl.grbl_ser_port = replacement
                    elif change == 'report':
                        tool._pendant_set(report_time=tool._pendant_now() - 10)
                    if boundary == 'receipt':
                        receipt = call('/cmd', body)
                        if change is not None:
                            self.assertIn('error', receipt)
                    if posted:
                        tool._on_pendant_request(*posted.pop())
                    writes = fake.written + replacement.written
                    self.assertEqual(any(data.startswith(b'$J') for data in writes), change is None)

    def test_pendant_refuses_late_or_other_unit_motion(self):
        tool, fake = self.make()
        call, posted = self.pendant_state(tool)
        jog = {'action': 'jog', 'direction': 'xplus', 'step': 1, 'units': 'MM'}
        for case in ('late', 'other_units'):
            with self.subTest(case=case):
                receipt = call('/cmd', dict(jog, seq=call()['seq'], **({'units': 'IN'} if case == 'other_units' else {})))
                later = time.monotonic() + (10 if case == 'late' else 0)
                with patch.object(tool, '_pendant_now', return_value=later):
                    tool._on_pendant_request(*posted.pop())
                self.assertEqual(call()['results'][receipt['id']]['status'], 'refused')
                self.assertEqual(fake.written, [])

    def test_ecut_dialog_output_is_refused_while_the_controller_needs_recovery(self):
        tool, fake = self.make()
        dialog = MagicMock()
        tool._ecut_motion_dialog, tool._ecut_motion_port = dialog, tool.grbl.grbl_ser_port
        tool.grbl._grbl_recovery = 'needs_home'
        tool._ecut_motion_action(dialog, 'output', (0, True, 'r1'))
        dialog.show_error.assert_called_once()
        self.assertIsNone(tool.grbl._grbl_op)

    def test_a_controller_message_of_a_status_query_reaches_the_console(self):
        tool, fake = self.make()
        tool.console_line_sig = MagicMock()
        op = tool.grbl._grbl_reserve('report')
        readings = iter([b'[MSG:command refused]\n<Idle|MPos:0.000,0.000,0.000>\n'])
        with patch.object(tool.grbl, '_grbl_readline', side_effect=lambda *_args: next(readings, b'')):
            self.assertIsNotNone(tool.grbl._grbl_query_status(op, timeout=0.5))
        tool.grbl._grbl_release(op)
        tool.console_line_sig.emit.assert_any_call('[MSG:command refused]')

    def test_pendant_monitor_only_blocks_even_queued_commands(self):
        tool, fake = self.make()
        call, posted = self.pendant_state(tool)
        receipt = call('/cmd', {'action': 'resume'})
        tool.app.options['tools_grbl_pendant_monitor_only'] = True
        self.assertIn('error', call('/cmd', {'action': 'stop'}))
        tool._on_pendant_request(*posted.pop())
        self.assertEqual(call()['results'][receipt['id']]['status'], 'refused')
        self.assertEqual(posted, [])
        self.assertEqual(fake.written, [])

    def test_pendant_replace_link_drops_old_queue(self):
        from appPlugins.ToolGcodeSender.SenderPendant import PendantServer
        tool, fake = self.make()
        call, posted = self.pendant_state(tool)
        call('/cmd', {'action': 'estop'})
        with patch.object(PendantServer, 'start'):
            tool._on_pendant_replace()
        self.assertIn('error', call())  # helper still has the old link
        self.assertNotEqual(tool.app.options['tools_grbl_pendant_token'], 'tok')
        self.assertEqual(tool._pendant.token, tool.app.options['tools_grbl_pendant_token'])
        tool._on_pendant_request(*posted.pop())
        self.assertEqual(fake.written, [])

    def test_handlers_refuse_without_widgets(self):
        for name in ('probe', 'stream_run', 'needs_reset'):
            with self.subTest(situation=name):
                tool, fake = self.make()
                self.situation(tool, name)
                tool.app.worker_task.emit.reset_mock()
                tool.on_grbl_homing()
                tool.on_grbl_jog('xplus')
                tool.on_grbl_zero('x')
                tool.on_start()
                self.assertEqual(tool.app.worker_task.emit.call_count, 0)
                self.assertEqual(fake.written, [])

    def test_macro_runs_lines_in_order_and_stops_on_error(self):
        tool, fake = self.make()
        fake.replies['BAD'] = ['error:1']
        tool.run_macro(['G0 X1', 'BAD', 'G0 X2'])
        self.assertEqual([c for c in fake.commands() if c not in ('?', '!')], ['G0 X1', 'BAD'])
        self.assertIn(b'!', fake.written)
        self.assertIsNotNone(tool.action_allowed('start'))
        self.assertIsNotNone(tool.action_allowed('jog'))
        tool.on_grbl_reset()
        tool.on_grbl_homing()
        self.assertIsNone(tool.grbl._grbl_recovery)
        tool.grbl._controller_state = 'Run'
        self.assertIsNotNone(tool.action_allowed('start'))
        # a refusal needs a fresh report: the old Run of a machine that stopped does not block
        self.assertTrue(tool._action_ok('start'))
        fake.state = 'Run'
        tool.grbl._controller_state = 'Run'
        self.assertFalse(tool._action_ok('start'))
        self.assertIsNone(tool.grbl._grbl_reserve('jog', motion=True))
        fake.state = 'Jog'
        # the last report of a jog that ended says Jog until the Idle report is delivered: a new jog is taken,
        # a home is not, and a continuous jog is not (its cancel would cut the jog in flight)
        tool.grbl._controller_state = 'Jog'
        tool.op_changed_sig = MagicMock()
        self.assertIsNone(tool.grbl._grbl_reserve('home', motion=True))
        self.assertIsNone(tool.grbl._grbl_reserve('continuous jog', motion=True))
        self.assertIsNotNone(tool.grbl._grbl_reserve('jog', motion=True))
        tool, fake = self.make()
        self.situation(tool, 'stream_run')
        tool.run_macro(['G0 X1'])
        self.assertEqual(fake.written, [])
        # a real-time byte in a button line: nothing is sent
        tool, fake = self.make()
        for bad in ('G0 X10 !', '~', 'G0 X1\x18', 'G0 X1 \u00c5'):
            tool.run_macro(['G0 X1', bad])
        self.assertEqual(fake.written, [])
        # a macro M6 on a grblHAL with a manual tool change offers Resume, as a typed one does
        tool, fake = self.make()
        tool.grbl._grbl_caps = {'manual_tool_change': True}
        offered = []
        tool.grbl._grbl_transact = lambda *a, **k: (
            offered.append(tool.action_allowed('resume') is None), ('', 'ok'))[1]
        tool.run_macro(['M6 T2'])
        self.assertEqual(offered, [True])
        self.assertIsNone(tool._console_tool_op)

    def test_a_late_reply_follows_the_controller_state(self):
        class Slow(FakeGrbl):
            """The `ok` of the line comes after `after` s; each read takes 1 s; '?' reports `busy`."""
            def __init__(self, line, busy, after):
                super().__init__()
                self.line, self.busy, self.after, self.now = line, busy, after, 0.0
                self.replies[line] = []

            def clock(self):
                return self.now

            def write(self, data):
                if data == b'?' and self.after is not None:
                    self.state = self.busy
                return super().write(data)

            def readline(self):
                self.now += 1.0
                if self.after is not None and self.now >= self.after and self.line in self.commands():
                    self.after, self.state = None, 'Idle'
                    self.rx.append(b'ok\r\n')
                return super().readline()

        # line, state while it runs, time of the `ok`, the machine is stopped
        for line, busy, after, stopped in (('G1 X200 F100', 'Run', 100, False), ('M0', 'Hold:0', 2000, False),
                                           ('G4 P45', 'Idle', 60, False), ('M5', 'Run', 5000, True)):
            with self.subTest(line=line):
                fake = Slow(line, busy, after)
                tool = make_stream_tool(fake)
                tool.reply_overdue_sig = MagicMock()
                tool.io_result_sig = MagicMock()
                clock = SimpleNamespace(monotonic=fake.clock, sleep=lambda _s: None)
                seen = []
                tool.app.proc_container.new.side_effect = None
                publish = tool.grbl._grbl_publish_status

                def watch(report, op):
                    result = publish(report, op)
                    tool.grbl._controller_state = result['state'].split(':')[0]     # the GUI slot
                    seen.append(tool.action_allowed('resume') is None)
                    return result

                tool.grbl._grbl_publish_status = watch
                fake.written.clear()
                with patch('appPlugins.Common.grbl.grbl_client.time', clock):
                    tool.run_macro([line])
                self.assertEqual(tool.reply_overdue_sig.emit.called, stopped)
                self.assertEqual(b'!' in fake.written, stopped)
                self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset' if stopped else None)
                if line == 'M0':
                    self.assertIn(True, seen)       # Resume is offered during the program pause

    def test_status_poll_does_not_block_actions(self):
        tool, fake = self.make()
        tool.app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
        tool.app.app_units = tool.units = 'MM'
        tool.ui.jog_step_entry.get_value.return_value = 1.0
        tool.ui.jog_fr_entry.get_value.return_value = 100.0
        poll = tool.grbl._grbl_reserve(grbl_client_module.STATUS_POLL, read_only=True)
        self.assertIsNotNone(poll)
        self.assertIsNone(tool.action_allowed('start'))
        self.assertIsNone(tool.action_allowed('jog'))
        tool.grbl._grbl_release(poll)
        for _poll in range(3):
            poll = tool.grbl._grbl_reserve(grbl_client_module.STATUS_POLL, read_only=True)
            tool.grbl._grbl_release(poll)
        # no operator widget changed during the polls
        self.assertEqual(tool.op_changed_sig.emit.call_count, 0)
        tool.on_grbl_jog('xplus')
        self.assertEqual(sum(cmd.startswith('$J=') for cmd in fake.commands()), 1)
        tool, fake = self.make()
        self.situation(tool, 'probe')
        self.assertTrue(tool.action_allowed('start'))
        self.assertTrue(tool.action_allowed('jog'))

    def test_ui_rebuild_keeps_machine_state(self):
        from tests.test_grbl_sender_construct import make_app
        from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
        tool = ToolGCodeSender(make_app())
        tool.build_ui()
        self.addCleanup(drop_console_event_filters)
        tool.grbl.grbl_ser_port = FakeGrbl()
        tool.grbl._grbl_connected = True
        tool._plugin_active = True
        self.assertIsNotNone(tool.grbl._grbl_reserve('stream', motion=True))
        tool.build_ui()
        self.assertTrue(tool.ui.start_button.isEnabled())
        self.assertEqual(tool.ui.start_button.text(), 'Stop')
        self.assertFalse(tool.ui.jog_wdg.isEnabled())
        self.assertTrue(tool.ui.estop_button.isEnabled())
        self.assertFalse(tool.ui.reset_button.isEnabled())
        # app.cleanup during the job does not rebuild the UI
        ui = tool.ui
        tool.on_reset_tool()
        self.assertIs(tool.ui, ui)

    PENDANT_REQUESTS = (
        ('hold', {}), ('resume', {}), ('stop', {}), ('estop', {}), ('feed_ov', {'value': '+10'}),
        ('jog', {'direction': 'xplus', 'step': 1.0}), ('zero', {'axis': 'x'}), ('home', {}))

    def test_pendant_linear_a_limits_and_stale_units(self):
        import json
        from appPlugins.ToolGcodeSender.SenderPendant import PendantServer, _BadRequest

        tool, fake = self.make()
        tool.app.options['tools_grbl_pendant_motion'] = True
        tool.app.app_units = tool.units = 'IN'
        tool.ui.jog_fr_entry.get_value.return_value = 10.0
        tool.grbl._grbl_caps = {'axes': 'XYZA'}
        tool.grbl._grbl_identity = {'firmware': 'grblHAL', 'axis_letters': 'XYZA'}
        tool._grbl_settings = {376: 0}
        tool._pendant_data = {'a_linear': True}
        server = PendantServer(tool._pendant_snapshot, None, 'tok', lambda: True, lambda: 20.0)
        tool._pendant = server
        tool._pendant_set(connected=True, report_time=tool._pendant_now(), report_session=tool._pendant_session())
        request = self.pendant_args(tool, dict(action='jog', direction='aplus', step=21, units='IN', a_linear=True))
        with self.assertRaises(_BadRequest):
            server.checked_command(json.dumps(request).encode())
        request['step'] = 0.125
        action, args = server.checked_command(json.dumps(request).encode())
        for stale in (dict(units='MM'), dict(step=21), dict(a_linear=False)):
            tool._on_pendant_request(action, {**args, **stale}, tool._pendant_generation)
        self.assertFalse(fake.written)
        tool._on_pendant_request(action, args, tool._pendant_generation)
        self.assertTrue(any(data.startswith(b'$J=G91 G20 A0.125') for data in fake.written), fake.written)

    def test_pendant_requests_follow_action_rules(self):
        """The pendant has no policy of its own: a request writes exactly when the S7 rules allow its action."""
        names = {'feed_ov': 'override'}
        for situation in ('idle', 'stream_run', 'held', 'alarm', 'needs_home'):
            for action, args in self.PENDANT_REQUESTS:
                with self.subTest(situation=situation, action=action):
                    tool, fake = self.make()
                    tool.app.options['tools_grbl_pendant_motion'] = True
                    tool.app.app_units = tool.units = 'MM'
                    tool.ui.jog_fr_entry.get_value.return_value = 100.0
                    self.situation(tool, situation)
                    allowed = tool.action_allowed(names.get(action, action)) is None
                    tool._pendant = MagicMock()
                    tool._pendant_data = {}
                    tool._pendant_set(connected=True, report_time=tool._pendant_now(),
                                      report_session=tool._pendant_session())
                    tool._on_pendant_request(action, self.pendant_args(tool, args), tool._pendant_generation)
                    self.assertEqual(bool(fake.written), allowed)
        # named cases
        for situation, action, args, motion, expected in (
                ('stream_run', 'home', {}, True, False),
                ('needs_home', 'home', {}, True, True),
                ('alarm', 'jog', {'direction': 'xplus', 'step': 1.0}, True, False),
                ('stream_run', 'hold', {}, True, True),
                ('stream_run', 'stop', {}, True, True),
                ('idle', 'jog', {'direction': 'xplus', 'step': 1.0}, False, False)):
            with self.subTest(situation=situation, action=action, motion=motion):
                tool, fake = self.make()
                fake.replies['$N'] = ['$N0=', '$N1=', 'ok']
                tool.app.options['tools_grbl_pendant_motion'] = motion
                tool.app.app_units = tool.units = 'MM'
                tool.ui.jog_fr_entry.get_value.return_value = 100.0
                self.situation(tool, situation)
                tool._pendant = MagicMock()
                tool._pendant_data = {}
                tool._pendant_set(connected=True, report_time=tool._pendant_now(),
                                  report_session=tool._pendant_session())
                tool._on_pendant_request(action, self.pendant_args(tool, args), tool._pendant_generation)
                self.assertEqual(bool(fake.written), expected)
                if situation == 'needs_home' and action == 'home':
                    self.assertIn('$H', fake.commands())

    def pendant_jog_tool(self):
        tool, fake = self.make()
        tool.app.options['tools_grbl_pendant_motion'] = True
        tool.app.app_units = tool.units = 'MM'
        tool.ui.jog_fr_entry.get_value.return_value = 100.0
        self.situation(tool, 'idle')
        tool._pendant = MagicMock()
        tool._pendant_data = {'connected': True, 'report_time': tool._pendant_now(),
                              'report_session': tool._pendant_session()}
        return tool, fake

    def test_a_pendant_request_writes_nothing_after_its_link_or_machine_session_is_replaced(self):
        with self.subTest(case='switched_off'):
            tool, fake = self.make()
            tool.app.options['tools_grbl_pendant_motion'] = True
            tool.app.app_units = tool.units = 'MM'
            tool.ui.jog_fr_entry.get_value.return_value = 100.0
            self.situation(tool, 'idle')
            tool._pendant = MagicMock()
            tool._pendant_data = {}
            generation = tool._pendant_generation
            tool.grbl._grbl_start_op = MagicMock()
            tool._pendant_stop()        # the operator clears the box while the request waits for the GUI thread
            tool._on_pendant_request('jog', {'direction': 'xplus', 'step': 1.0}, generation)
            self.assertEqual(fake.written, [])
            tool.grbl._grbl_start_op.assert_not_called()
        with self.subTest(case='older_machine_session'):
            for change in (lambda tool: setattr(tool.grbl, 'grbl_ser_port', MagicMock()),
                           lambda tool: setattr(tool.grbl, '_grbl_safety_generation',
                                                tool.grbl._grbl_safety_generation + 1)):
                tool, fake = self.pendant_jog_tool()
                session = tool._pendant_session()           # at the receipt of the request
                change(tool)                                # a disconnect + new connection, or a Stop/reset
                tool._on_pendant_request('jog', {'direction': 'xplus', 'step': 1.0}, tool._pendant_generation, session)
                self.assertEqual(fake.written, [])

    def test_tool_jog_rechecks_pendant_permission_after_dequeue(self):
        from tests.test_grbl_job_control import ToolChangeFake
        from tests.grbl_stream_helpers import ended_how
        from appPlugins.Common.grbl import grbl_client

        for revoke in (False, True):
            with self.subTest(revoke=revoke):
                fake = ToolChangeFake()
                tool = make_stream_tool(fake, source='G21\nM6\nG1 X1\n')
                tool.grbl._grbl_caps = {'manual_tool_change': True}
                tool.app.options['tools_grbl_pendant_motion'] = True
                tool.app.app_units = tool.units = 'MM'
                tool.ui.jog_fr_entry.get_value.return_value = 100.0
                tool._pendant = MagicMock()
                tool._pendant_data = {}
                queued = False

                def operator():
                    nonlocal queued
                    if not (fake.tool_waiting and tool.grbl._grbl_tool_change_pending):
                        return
                    if not queued:
                        queued = True
                        tool.grbl._controller_state = 'Tool'
                        tool._pendant_set(connected=True, report_time=tool._pendant_now(),
                                          report_session=tool._pendant_session())
                        tool._on_pendant_request('jog', self.pendant_args(tool, {'direction': 'xplus', 'step': 1.0}),
                                                 tool._pendant_generation)
                    elif not tool.grbl._grbl_tool_command_busy:
                        tool._on_resume_button()

                validate = grbl_client.validate_stream_lines

                def validate_after_dequeue(lines, *args):
                    if revoke and lines[0].startswith('$J'):
                        tool.app.options['tools_grbl_pendant_motion'] = False
                    return validate(lines, *args)

                fake.read_hook = operator
                with patch.object(grbl_client, 'validate_stream_lines', validate_after_dequeue):
                    tool.on_start()
                self.assertEqual(ended_how(tool), 'finished')
                self.assertEqual(any(data.startswith(b'$J') for data in fake.written), not revoke)

    def test_queued_pendant_motion_rechecks_authorization(self):
        for action, args, change in (
                ('jog', {'direction': 'xplus', 'step': 1.0}, 'expired'),
                ('jog', {'direction': 'xplus', 'step': 1.0}, 'stopped'),
                ('zero', {'axis': 'x'}, 'motion_off'), ('home', {}, 'monitor')):
            with self.subTest(change=change):
                tool, fake = self.pendant_jog_tool()
                fake.replies['$G'] = ['[GC:G54 G21]', 'ok']
                queued = []
                tool.app.worker_task.emit.side_effect = queued.append
                tool._pendant_now = lambda: 10.0
                tool._pendant_set(report_time=10.0)
                tool._on_pendant_request(action, self.pendant_args(tool, dict(args, received=10.0)),
                                         tool._pendant_generation)
                self.assertTrue(queued)
                if change == 'expired':
                    tool._pendant_now = lambda: 40.0
                elif change == 'stopped':
                    tool._pendant_stop()
                elif change == 'motion_off':
                    tool.app.options['tools_grbl_pendant_motion'] = False
                else:
                    tool.app.options['tools_grbl_pendant_monitor_only'] = True
                queued[0]['fcn']()
                self.assertFalse(any(cmd.startswith(('$J', 'G10', '$H')) for cmd in fake.commands()))

    def pendant_zero_tool(self, axes):
        from appPlugins.Common.grbl.grbl_protocol import parse_grbl_status_report
        tool, fake = self.zero_tool({}, mpos=(1.0, 2.0, 3.0))
        tool.grbl._grbl_caps = {'axes': axes}
        tool.app.options['tools_grbl_pendant_motion'] = True
        self.situation(tool, 'idle')
        tool._pendant = MagicMock()
        tool._pendant_data = {}
        mpos = '1.000,2.000,3.000' + (',4.000' if axes == 'XYZA' else '')
        tool._pendant_report(parse_grbl_status_report('<Idle|MPos:%s|FS:0,0>' % mpos))
        return tool, fake

    def test_pendant_zero_a_needs_an_a_axis(self):
        tool, fake = self.pendant_zero_tool('XYZ')
        self.assertNotIn('A', tool._pendant_snapshot()['axes'])
        for axis in ('a', 'all'):
            tool._on_pendant_request('zero', self.pendant_args(tool, {'axis': axis}), tool._pendant_generation)
        writes = self.zero_writes(fake)
        self.assertEqual(1, len(writes))        # 'all' zeroes XYZ; 'a' writes nothing
        self.assertNotIn('A', writes[0].replace('G10', ''))
        tool, fake = self.pendant_zero_tool('XYZA')
        self.assertIn('A', tool._pendant_snapshot()['axes'])
        tool._on_pendant_request('zero', self.pendant_args(tool, {'axis': 'a'}), tool._pendant_generation)
        writes = self.zero_writes(fake)
        self.assertEqual(1, len(writes))
        self.assertIn('A0', writes[0])



class TestIOPage(unittest.TestCase):
    def test_output_click_requests_the_toggled_state_and_input_click_does_nothing(self):
        from appPlugins.ToolGcodeSender.SenderIOUI import IOPage
        page = IOPage()
        self.addCleanup(page.deleteLater)
        page.set_signals([('limit_x', 'X', 'X limit')], [('flood', 'F', 'Flood'), ('mist', 'M', 'Mist')])
        page.set_outputs_enabled(True)
        page.show()
        page.set_states({'flood': (True, '', 'readback'), 'mist': (None, 'no report', ''),
                     'limit_x': (False, '', 'readback')})
        requests = []
        page.output_requested.connect(lambda name, wanted: requests.append((name, wanted)))
        QtTest.QTest.mouseClick(page.outputs['flood'], QtCore.Qt.MouseButton.LeftButton)
        QtTest.QTest.mouseClick(page.outputs['mist'], QtCore.Qt.MouseButton.LeftButton)
        QtTest.QTest.mouseClick(page.inputs['limit_x'], QtCore.Qt.MouseButton.LeftButton)
        self.assertEqual(requests, [('flood', False), ('mist', True)])


class MonitorFake(FakeGrbl):
    """
    A FakeGrbl for the IO status monitor. Only the real-time status byte `rt_byte` (b'?', or b'\\x80'
    on a grblHAL with RT-) gets a report; the other byte is ignored. Each report has other inputs.
    `$H` answers its ok after `home_delay` s. `state`/`extra` set the state and the extra report fields.
    """

    def __init__(self, rt_byte=b'?', home_delay=0.0, extra='', **kwargs):
        super().__init__(**kwargs)
        self.rt_byte = rt_byte
        self.home_delay = home_delay
        self.extra = extra
        self.queries = 0
        self.home_due = None
        self.on_ok = None
        self.full_report = None         # the answer to the grblHAL real-time 0x87

    def write(self, data):
        if data == b'\x87' and self.full_report is not None:
            self.written.append(data)
            self._send(self.full_report)
            return
        if data in (b'?', b'\x80'):
            self.written.append(data)
            if data == self.rt_byte:
                self.queries += 1
                self._send('<%s|MPos:0.000,0.000,0.000|Pn:%s%s>' % (
                    self.state, 'XP' if self.queries % 2 else 'Z', self.extra))
            return
        super().write(data)

    def readline(self):
        if self.home_due is not None and time.monotonic() >= self.home_due:
            self.home_due = None
            if self.on_ok is not None:
                self.on_ok()
            self._send('ok')
        if not self.rx:
            time.sleep(0.005)
        return super().readline()

    def _answer(self, cmd):
        if cmd == '$H' and self.home_delay:
            self.home_due = time.monotonic() + self.home_delay
            return
        super()._answer(cmd)


class TestIOStatusMonitor(unittest.TestCase):
    def make(self, **kwargs):
        fake = MonitorFake(**kwargs)
        tool = make_stream_tool(fake)
        tool._plugin_active = True
        tool.grbl._io_monitor_active = True
        tool.grbl.grbl_ser_port.written.clear()
        return tool, fake

    @staticmethod
    def reports(tool):
        return [call.args[0] for call in tool.status_report_sig.emit.call_args_list]

    @staticmethod
    def wait_idle(tool):
        deadline = time.monotonic() + 3.0
        while tool.grbl._grbl_op is not None and time.monotonic() < deadline:
            time.sleep(0.005)

    def read_status(self, tool):
        op = tool.grbl._grbl_reserve('IO status', read_only=True)
        self.assertIsNotNone(op)
        try:
            return tool.grbl._grbl_query_status(op, timeout=1.0, observe=True)
        finally:
            tool.grbl._grbl_release(op)

    def test_alarm_in_recovery_and_a_new_alarm_are_latched(self):
        with self.subTest(case='alarm_in_recovery_updates_inputs_and_home_still_runs'):
            tool, fake = self.make(state='Alarm')
            fake.rx.append(b'<Alarm|MPos:0.000,0.000,0.000>\r\n')
            tool.grbl._grbl_recovery = 'needs_home'
            tool.grbl._grbl_stream_dirty = True
            generation = tool.grbl._grbl_safety_generation
            for _ in range(3):
                self.assertTrue(self.read_status(tool).startswith('<Alarm'))
            self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')
            self.assertEqual(tool.grbl._grbl_safety_generation, generation)
            # the queued report is published too (no pins), then the 3 answers
            self.assertEqual([r.get('pins') for r in self.reports(tool)], [None, 'XP', 'Z', 'XP'])
            # the same polls through the timer slot
            tool._poll_idle_status()
            self.wait_idle(tool)
            self.assertEqual(fake.queries, 4)
            self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')
            # Home is not blocked by the monitor
            tool.grbl._grbl_stream_dirty = False
            fake.state = 'Home'
            op = tool.grbl._grbl_reserve('home', motion=True, allow_in_recovery=True)
            self.assertIsNotNone(op)
            self.assertEqual(tool.grbl._grbl_transact(op, '$H')[1], 'ok')
            tool.grbl._grbl_release(op)
        with self.subTest(case='new_alarm_without_recovery_is_still_latched'):
            tool, fake = self.make(state='Alarm')
            self.read_status(tool)
            self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
            self.assertEqual(tool.grbl._grbl_safety_generation, 1)

    def test_unterminated_serial_input_yields_to_cancellation(self):
        import serial

        class NoisyPort(serial.Serial):
            @property
            def in_waiting(self):
                return 1

            def read(self, size=1):
                if op.cancel.is_set():
                    raise AssertionError('continued reading after cancellation')
                op.cancel.set()
                return b'x' * size

        tool, fake = self.make()
        port = NoisyPort(timeout=0.1)
        port.is_open = True
        tool.grbl.grbl_ser_port = port
        op = tool.grbl._grbl_reserve('command')
        try:
            self.assertEqual(tool.grbl._grbl_readline(op, port), b'x')
            self.assertEqual(tool.grbl._grbl_readline(op, port), b'')
        finally:
            port.is_open = False
            tool.grbl._grbl_release(op)

    def test_merged_status_cannot_confirm_idle(self):
        for separator in ('', '\r'):
            with self.subTest(separator=separator):
                tool, fake = self.make(extra='|FS:0,0>' + separator + '<Run|MPos:1,2,3|FS:100,1000')
                op = tool.grbl._grbl_reserve('macro', motion=True)
                self.assertFalse(tool.grbl._grbl_wait_idle(op))

    def test_alarm_before_ok_requires_reset(self):
        for alarm in (b' ALARM:1', b'\tALARM:1', b'<Idle|FS:0,0><Alarm:1|FS:0,0>'):
            with self.subTest(alarm=alarm):
                tool, fake = self.make()
                tool.grbl._io_monitor_active = False
                fake._answer = lambda cmd: fake.rx.append(alarm + b'\nok\n')
                op = tool.grbl._grbl_reserve('macro', motion=True)
                self.assertEqual(tool.grbl._grbl_transact(op, 'G0 X2')[1], 'error')
                self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')

    def test_buffered_external_owner_stops_next_macro_move(self):
        for field in ('MPG:1', 'SD:Pending', 'MPG:1|MPG:0', 'SD:Pending|SD:Mounted',
                      'MPG:1><Idle|MPG:0', 'SD:Pending><Idle|SD:Mounted', 'MPG:1>\r<Idle|MPG:0'):
            with self.subTest(field=field):
                tool, fake = self.make()
                op = tool.grbl._grbl_reserve('macro', motion=True)
                fake.rx.append(('<Idle|MPos:0,0,0|%s>\r\n' % field).encode())
                self.assertEqual(tool.grbl._grbl_transact(op, 'G0 X2')[1], 'error')
                self.assertNotIn(b'G0 X2\n', fake.written)
                tool.grbl._grbl_release(op)

    def test_delayed_port_loss_does_not_close_replacement(self):
        tool, replacement = self.make()
        self.assertFalse(tool.grbl._grbl_close_port(port=MonitorFake()))
        self.assertIs(tool.grbl.grbl_ser_port, replacement)
        self.assertTrue(self.read_status(tool).startswith('<Idle'))

    def test_reply_pending_does_not_stop_the_query_but_stops_a_command(self):
        tool, fake = self.make()
        tool.grbl._grbl_rx_port = fake                       # the port of the earlier command
        tool.grbl._grbl_reply_pending = True
        self.assertTrue(self.read_status(tool).startswith('<Idle'))
        self.assertEqual(fake.queries, 1)
        self.assertTrue(tool.grbl._grbl_reply_pending)       # a report is not the acknowledgement
        tool.grbl._grbl_stale_notified = True                # the user was told: no wait for the old reply
        op = tool.grbl._grbl_reserve('command')
        self.assertEqual(tool.grbl._grbl_transact(op, 'G4 P0')[1], 'timeout')
        tool.grbl._grbl_release(op)
        self.assertNotIn(b'G4 P0\n', fake.written)
        fake.rx.append(b'ok\r\n')                       # the earlier ok
        self.read_status(tool)
        self.assertFalse(tool.grbl._grbl_reply_pending)      # consumed once
        op = tool.grbl._grbl_reserve('command')
        self.assertEqual(tool.grbl._grbl_transact(op, 'G4 P0')[1], 'ok')
        tool.grbl._grbl_release(op)
        self.assertEqual(fake.rx, [])

    def test_external_owner_does_not_stop_the_monitor_and_its_release_is_seen(self):
        tool, fake = self.make(extra='|MPG:1')
        self.read_status(tool)
        self.assertTrue(tool.grbl._grbl_mpg_owned)
        self.assertEqual(self.reports(tool)[-1]['pins'], 'XP')
        self.assertIsNone(tool.grbl._grbl_reserve('command', motion=True))
        fake.extra = '|MPG:0'
        self.read_status(tool)
        self.assertFalse(tool.grbl._grbl_mpg_owned)
        self.assertEqual(len(self.reports(tool)), 2)
        op = tool.grbl._grbl_reserve('command', motion=True)
        self.assertIsNotNone(op)
        tool.grbl._grbl_release(op)

    def test_long_home_publishes_inputs_and_the_status_is_not_its_acknowledgement(self):
        for rt_byte, top_bit in ((b'?', False), (b'\x80', True)):
            with self.subTest(rt_byte=rt_byte):
                tool, fake = self.make(rt_byte=rt_byte, home_delay=0.5, state='Home')
                tool.grbl._grbl_top_bit_realtime = top_bit
                seen = []
                fake.on_ok = lambda: seen.append(len(self.reports(tool)))
                op = tool.grbl._grbl_reserve('home', motion=True, allow_in_recovery=True)
                started = time.monotonic()
                with patch.object(grbl_client_module, 'IO_STATUS_PERIOD', 0.05):
                    text, status = tool.grbl._grbl_transact(op, '$H', timeout=5.0)
                self.assertEqual(status, 'ok')
                self.assertGreaterEqual(time.monotonic() - started, 0.45)
                self.assertGreaterEqual(seen[0], 3)         # the inputs changed before $H ended
                self.assertEqual(fake.written[:2], [b'$N\n', b'$H\n'])
                self.assertEqual(set(fake.written[2:]), {rt_byte})
                self.assertNotIn('<', text)
                self.assertIs(tool.grbl._grbl_op, op)            # no other operation, no second reader
                tool.grbl._grbl_release(op)

    def test_transact_without_monitor_sends_no_status_request(self):
        tool, fake = self.make(home_delay=0.3)
        tool.grbl._io_monitor_active = False
        # an operation with no motion: a motion operation follows the machine state with its own requests
        op = tool.grbl._grbl_reserve('home', allow_in_recovery=True)
        with patch.object(grbl_client_module, 'IO_STATUS_PERIOD', 0.05):
            self.assertEqual(tool.grbl._grbl_transact(op, '$H', timeout=5.0)[1], 'ok')
        self.assertEqual(fake.written, [b'$N\n', b'$H\n'])
        tool.grbl._grbl_release(op)

    def test_guard_reason_writes_nothing(self):
        tool, fake = self.make()
        op = tool.grbl._grbl_reserve('IO output', motion=True)
        self.assertEqual(tool.grbl._grbl_transact(op, 'M3 S100', guard=lambda: 'Alarm'), ('Alarm', 'error'))
        self.assertEqual(fake.written, [])
        self.assertFalse(tool.grbl._grbl_reply_pending)
        self.assertEqual(tool.grbl._grbl_transact(op, 'M3 S100', guard=lambda: None)[1], 'ok')
        self.assertEqual(fake.written, [b'M3 S100\n'])
        tool.grbl._grbl_release(op)

    def test_a_command_waits_at_most_for_one_query_and_the_timer_follows_the_monitor(self):
        tool, fake = self.make()
        tool._poll_idle_status()
        op = tool.grbl._grbl_reserve('command', motion=True)
        self.assertIsNotNone(op)
        tool.grbl._grbl_release(op)
        self.assertLessEqual(fake.written.count(b'?'), 1)
        tool._status_poll_timer = MagicMock()
        tool.set_io_monitor(True)
        tool._status_poll_timer.setInterval.assert_called_with(500)
        tool.set_io_monitor(False)
        tool._status_poll_timer.setInterval.assert_called_with(1000)
        self.assertFalse(tool.grbl._io_monitor_active)


class TestIOTab(unittest.TestCase):
    """The IO tab: discovery, input and accessory states, requests, the output enable rule and the timers."""

    IDENT = ['[VER:1.1h.20190825:]', '[OPT:VM,15,128]']

    def make(self, ident=None, hal=False, **fake_args):
        from appPlugins.Common.grbl.grbl_protocol import parse_grbl_identity, grbl_capabilities
        fake = MonitorFake(**fake_args)
        tool = make_stream_tool(fake)
        tool._plugin_active = True
        tool._status_poll_timer = MagicMock()
        tool.set_io_monitor = MagicMock()
        tool.ui.spindle_rpm_entry.get_value.return_value = 1000
        tool.grbl._grbl_grblhal = hal
        tool.grbl._grbl_caps = grbl_capabilities(parse_grbl_identity('\n'.join(ident or self.IDENT)))
        tool.io_discovery_sig = MagicMock()
        tool.io_result_sig = MagicMock()
        io = tool.sender_io
        tool.io_result_sig.emit.side_effect = io.on_result
        self.clock = [0.0]
        io.clock = lambda: self.clock[0]
        io._page_shown = lambda: True
        self.page = io.new_page()
        self.addCleanup(self.page.deleteLater)
        self.addCleanup(lambda: io._timer is not None and io._timer.stop())
        io.discover(fake)
        self.discovery_written = list(fake.written)
        fake.written.clear()
        return tool, fake, io

    def feed(self, io, text):
        from appPlugins.Common.grbl.grbl_protocol import parse_grbl_status_report
        io.on_status_report(parse_grbl_status_report(text))

    @staticmethod
    def shown(page, name):
        indicator = page.outputs.get(name) or page.inputs[name]
        return indicator.state

    def test_unknown_accessory_state_stays_disabled_after_a_global_enable(self):
        from appPlugins.ToolGcodeSender.SenderIO import ACCESSORY
        tool, fake, io = self.make()
        io.refresh()
        names = [name for name in ACCESSORY if name in self.page.outputs]
        self.assertTrue(names)
        self.page.set_outputs_enabled(True)
        self.page.set_output_supported(names[0], True)
        for name in names:
            self.assertFalse(self.page.outputs[name].isEnabled(), name)
        self.page.set_output_blocked(names[0], '')
        self.assertTrue(self.page.outputs[names[0]].isEnabled())

    def test_discovery_falls_back_to_plain_i_and_reads_the_pin_report(self):
        fake = MonitorFake(replies={'$I+': ['error:3'], '$I': self.IDENT + ['ok']})
        tool = make_stream_tool(fake)
        tool.grbl._grbl_grblhal = False
        op = tool.grbl._grbl_reserve('units')
        tool._grbl_read_after_connect(op)
        tool.grbl._grbl_release(op)
        self.assertEqual(fake.commands()[:2], ['$I+', '$I'])
        self.assertIs(tool.grbl._grbl_caps['mist'], True)
        for hal, setting, expected in ((True, '$10=3', False), (True, '$10=19', True), (False, '$10=3', True)):
            with self.subTest(hal=hal, setting=setting):
                fake = MonitorFake(replies={'$$': [setting, '$13=0', 'ok']})
                tool = make_stream_tool(fake)
                tool.grbl._grbl_grblhal = hal
                op = tool.grbl._grbl_reserve('units')
                tool._grbl_read_report_units(op)
                tool.grbl._grbl_release(op)
                self.assertIs(tool.sender_io.pin_report, expected)

    def test_initial_alarm_and_interrupted_reconnect_recover_without_opening_motion_early(self):
        class RecoveryFake(MonitorFake):
            def _answer(self, cmd):
                if cmd == '$H':
                    self.state = 'Idle'
                super()._answer(cmd)

        for interrupted, discovery_error in ((False, False), (True, False), (False, True)):
            with self.subTest(interrupted=interrupted, discovery_error=discovery_error):
                fake = RecoveryFake(state='Alarm', replies={'$I+': self.IDENT + ['ok']})
                if discovery_error:
                    fake.replies['$$'] = ['error:1']
                tool = make_stream_tool(fake)
                tool.io_discovery_sig = MagicMock()     # the stub has no Qt base: the home task emits it
                tool.grbl._grbl_identity_pending = True
                tool.grbl._grbl_mpg_owned = tool.grbl._grbl_sd_owned = False
                if interrupted:
                    tool.grbl._grbl_stream_dirty = True
                    tool.grbl._grbl_recovery = 'needs_reset'
                    self.assertIsNone(tool.grbl._grbl_reserve('jog', motion=True))
                    with tool.grbl._grbl_op_lock:
                        self.assertEqual(tool._grbl_send_reset_locked(fake), (True, True))
                    op = tool.grbl._grbl_reserve('reset', allow_in_recovery=True)
                    self.assertTrue(tool.grbl._grbl_confirm_reset(op))
                    tool.grbl._grbl_release(op)
                else:
                    op = tool.grbl._grbl_reserve('units')
                    self.assertEqual(tool._grbl_read_after_connect(op), 'error' if discovery_error else 'ok')
                    tool.grbl._grbl_release(op)
                self.assertIsNone(tool.grbl._grbl_reserve('jog', motion=True))
                tool._start_homing()
                if discovery_error:
                    self.assertNotIn(b'$H\n', fake.written)
                    self.assertTrue(tool.grbl._grbl_identity_pending)
                    continue
                self.assertIn(b'$H\n', fake.written)
                self.assertFalse(tool.grbl._grbl_identity_pending)
                self.assertIsNone(tool.grbl._grbl_recovery)

    def test_reset_waits_for_old_status_read_before_establishing_banner_boundary(self):
        import threading
        entered, finish_read, resetting, reset_written = (threading.Event() for _ in range(4))

        class BlockingFake(MonitorFake):
            def readline(self):
                if not entered.is_set():
                    entered.set()
                    finish_read.wait(2.0)
                return super().readline()

        fake = BlockingFake()
        tool = make_stream_tool(fake)
        op = tool.grbl._grbl_reserve('status poll', read_only=True)
        reader = threading.Thread(target=lambda: tool.grbl._grbl_query_status(op))
        reader.start()
        self.assertTrue(entered.wait(1.0))

        def reset():
            with tool.grbl._grbl_op_lock:
                op.cancel.set()
                tool.grbl._grbl_safety_generation += 1
                resetting.set()
                tool._grbl_send_reset_locked(fake)
                reset_written.set()

        worker = threading.Thread(target=reset)
        worker.start()
        try:
            self.assertTrue(resetting.wait(1.0))
            self.assertFalse(reset_written.wait(0.05))
        finally:
            finish_read.set()
            reader.join(2.0)
            worker.join(2.0)
        self.assertFalse(reader.is_alive() or worker.is_alive())
        tool.grbl._grbl_release(op)
        recovery = tool.grbl._grbl_reserve('reset', allow_in_recovery=True)
        self.assertTrue(tool.grbl._grbl_confirm_reset(recovery, timeout=0.2))
        tool.grbl._grbl_release(recovery)
        self.assertNotIn(b'$H\n', fake.written)

    def test_signals_follow_the_capabilities_and_a_new_port_replaces_a_stale_one(self):
        tool, fake, io = self.make(ident=['[VER:1.1f:]', '[OPT:VD,15,128]', '[SIGNALS:RHSD]', '[AUX IO:0,2,0,0]',
                                          '[FIRMWARE:grblHAL]'], hal=True)
        self.assertEqual(list(self.page.inputs), ['X Limit', 'Y Limit', 'Z Limit', 'Probe', 'Door', 'Hold', 'Reset',
                                                  'Cycle Start'])
        # D: the direction pin is the enable pin: no CCW; M is absent: no Mist
        self.assertEqual(list(self.page.outputs), ['Spindle CW', 'Flood', 'Aux 0', 'Aux 1'])
        before = dict(self.page.outputs)
        io.discover(MonitorFake())          # not the port of the tool
        self.assertEqual(self.page.outputs, before)
        tool.grbl._grbl_caps = {'probe': None, 'mist': True, 'spindle_dir': True, 'control_signals': None, 'aux_out': 0}
        tool.grbl._grbl_grblhal = False
        io.discover(fake)                   # a reconnect with other capabilities rebuilds the page
        self.assertEqual(list(self.page.outputs), ['Spindle CW', 'Spindle CCW', 'Flood', 'Mist'])
        tool.grbl._grbl_connected = False
        io.on_disconnect()
        self.assertEqual((list(self.page.inputs), list(self.page.outputs)), ([], []))
        self.assertIn('Not connected', self.page.message.text())

    def test_pins_are_evidence_only_when_reported_and_the_feed_goes_stale(self):
        tool, fake, io = self.make(hal=True)
        io.pin_report = False
        self.feed(io, '<Idle|MPos:0.000,0.000,0.000>')
        self.assertIsNone(self.shown(self.page, 'X Limit'))         # pin reporting off: gray, not red
        self.assertIn('pin reporting off', self.page.inputs['X Limit'].toolTip())
        self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Pn:XP>')
        self.assertEqual([self.shown(self.page, n) for n in ('X Limit', 'Y Limit', 'Probe')], [True, False, True])
        for second in (0.5, 1.0, 2.0, 2.5):                         # a healthy 500 ms feed never flickers
            self.clock[0] = second
            io.tick()
            self.assertTrue(self.shown(self.page, 'X Limit'))
        io.aux['Aux 0'] = True
        self.clock[0] = 2.6                                         # no report for more than 2.5 s
        io.tick()
        self.assertIsNone(self.shown(self.page, 'X Limit'))
        self.assertIsNone(self.shown(self.page, 'Flood'))

    def test_activation_makes_all_unknown_then_the_first_report_with_ov_gives_red_not_gray(self):
        tool, fake, io = self.make()
        io.evaluate()
        tool.set_io_monitor.assert_called_with(True)
        self.assertIsNone(self.shown(self.page, 'Flood'))
        self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Pn:X>')          # no Ov: no accessory evidence
        self.assertIsNone(self.shown(self.page, 'Flood'))
        self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Pn:X|Ov:100,100,100>')   # GRBL: Ov without A: = all off
        self.assertEqual([self.shown(self.page, n) for n in ('Spindle CW', 'Flood', 'Mist')], [False] * 3)
        io._page_shown = lambda: False                                # the dock hides: the monitor stops
        io.evaluate()
        tool.set_io_monitor.assert_called_with(False)
        io._page_shown = lambda: True                                 # and shows again: a new sync starts
        io.evaluate()
        tool.set_io_monitor.assert_called_with(True)
        self.assertIsNone(self.shown(self.page, 'Flood'))

    def test_grblhal_activation_asks_for_a_full_report(self):
        tool, fake, io = self.make(hal=True)        # the discovery activates the visible IO tab
        self.assertIn(b'\x87', self.discovery_written)
        # its reply reaches the page through the preparation of the next transaction, before any idle poll
        io.pin_report = True
        fake.full_report = '<Idle|MPos:0.000,0.000,0.000|Pn:X|A:F>'
        tool.status_report_sig.emit.side_effect = io.on_status_report
        io.request_full_report()
        op = tool.grbl._grbl_reserve('read')
        with tool.grbl._grbl_op_lock:
            tool.grbl._grbl_prepare_locked(op, fake)
        tool.grbl._grbl_release(op)
        self.assertEqual([self.shown(self.page, n) for n in ('Flood', 'Mist', 'Spindle CW')], [True, False, False])
        self.assertIs(self.shown(self.page, 'X Limit'), True)

    def test_a_status_report_drained_before_a_guarded_write_sets_the_owner_and_blocks_it(self):
        tool, fake, io = self.make()
        io.evaluate()
        self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Ov:100,100,100>')
        fake.rx.extend([b'<Idle|MPos:0,0,0>\r\n', b'<Idle|MPos:0,0,0|MPG:1>\r\n'])
        # socket:// reports readability, not a byte count. readline ends at the first LF.
        with patch.object(type(fake), 'in_waiting', property(lambda p: int(bool(p.rx)))), \
                patch.object(fake, 'readline', side_effect=lambda: fake.read(
                    b''.join(fake.rx).index(b'\n') + 1) if fake.rx else b''):
            io.on_output_requested('Spindle CW', True)
        self.assertTrue(tool.grbl._grbl_mpg_owned)
        self.assertEqual(fake.commands(), [])
        # A queued GUI delivery of an earlier report must not hand ownership back.
        tool._on_status_report(dict(state='Idle', mpg=False, _sender_port=fake,
                                    _sender_generation=tool.grbl._grbl_safety_generation))
        self.assertTrue(tool.grbl._grbl_mpg_owned)

    def test_unfinished_socket_drain_refuses_output(self):
        tool, fake, io = self.make()
        io.evaluate()
        self.feed(io, '<Idle|MPos:0,0,0|Ov:100,100,100>')
        with patch.object(type(fake), 'in_waiting', property(lambda p: 1)), \
                patch.object(fake, 'read', return_value=b'\n'):
            io.on_output_requested('Spindle CW', True)
        self.assertNotIn('M3 S1000', fake.commands())

    def test_a_queued_output_request_writes_nothing_after_its_page_or_controller_changes(self):
        for replace_name, replace in (('detach_then_new_page', lambda io: (io.detach(), io.new_page())),
                                      ('new_page', lambda io: io.new_page())):
            with self.subTest(case='replaced_page', replace=replace_name):
                tool, fake, io = self.make()
                io.evaluate()
                self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Ov:100,100,100>')
                tasks = []
                tool.grbl._grbl_start_op = lambda name, task, **kwargs: tasks.append(task) or True
                io.on_output_requested('Spindle CW', True)
                replace(io)
                self.assertIsNone(io.pending)
                op = tool.grbl._grbl_reserve('IO output', motion=True)
                tasks[0](op)
                tool.grbl._grbl_release(op)
                self.assertEqual(fake.written, [])
        with self.subTest(case='retired_ecut_page'):
            tool, fake, io = self.make()
            fake.set_manual_output = MagicMock(return_value={})
            io.kind, io.revision = 'ecut', 1
            io.ecut_state = {'fresh': True, 'configured': True, 'inputs': 0, 'outputs': 0}
            io.ecut_outputs = [{'names': ['FLOOD'], 'pin': 3, 'inverted': False}]
            io.inputs_spec, io.outputs_spec = [], [('FLOOD', 'O3', 'FLOOD')]
            io._build_page()
            tasks = []
            tool.app.worker_task.emit.side_effect = tasks.append
            io.on_output_requested('FLOOD', True)
            self.assertEqual(len(tasks), 1, self.page.message.text())
            io.detach()                                       # the page is retired, the worker has not run yet
            tasks[0]['fcn']()
            fake.set_manual_output.assert_not_called()
        with self.subTest(case='blocked_before_the_write'):
            tool, fake, io = self.make()
            io.evaluate()
            self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Ov:100,100,100>')
            tasks = []
            tool.grbl._grbl_start_op = lambda name, task, **kwargs: tasks.append(task) or True
            io.on_output_requested('Spindle CW', True)
            tool.grbl._controller_state = 'Alarm'                              # the Alarm comes before the write
            op = tool.grbl._grbl_reserve('IO output', motion=True)
            tasks[0](op)
            tool.grbl._grbl_release(op)
            self.assertEqual(fake.written, [])
            io.on_disconnect()                                            # a disconnect drops the old request
            self.assertIsNone(io.pending)

    def test_an_unread_or_reread_grblhal_pin_reporting_mode_is_unknown(self):
        with self.subTest(case='unread_mode_stays_unknown'):
            tool, fake, io = self.make(hal=True)
            io.pin_report = True                                        # the value of an older connection
            fake.replies = {'$$': ['error:3']}
            op = tool.grbl._grbl_reserve('units')
            tool._grbl_read_report_units(op)
            tool.grbl._grbl_release(op)
            self.assertIsNone(io.pin_report)
            self.feed(io, '<Idle|MPos:0.000,0.000,0.000>')
            self.assertIsNone(self.shown(self.page, 'X Limit'))
            self.assertIn('unknown', self.page.inputs['X Limit'].toolTip())
            self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Pn:XP>')
            self.assertEqual([self.shown(self.page, n) for n in ('X Limit', 'Y Limit', 'Probe')], [True, False, True])
        with self.subTest(case='configuration_change_is_read_again'):
            tool, fake, io = self.make(hal=True)
            io.pin_report = True
            fake.replies = {'$$': ['$10=0', '$13=0', 'ok']}
            tool.configuration_result_sig = MagicMock()
            tool.grbl._grbl_mpg_owned = tool.grbl._grbl_sd_owned = False
            tool.app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
            page = SimpleNamespace(tool=tool, identity=(tool.grbl.grbl_ser_port, tool.grbl._grbl_safety_generation),
                                   values={'10': '16'}, epoch=1, status=MagicMock())
            tool._configuration_request(page, {'10': '0'})
            self.assertEqual(io.pin_report, False)
            self.feed(io, '<Idle|MPos:0.000,0.000,0.000>')
            self.assertIsNone(self.shown(self.page, 'X Limit'))         # unknown, not Off

    def test_coolant_sends_one_toggle_and_an_unconfirmed_change_is_not_retried(self):
        tool, fake, io = self.make()
        io.evaluate()
        self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Ov:100,100,100|A:FM>')
        self.assertEqual([self.shown(self.page, n) for n in ('Flood', 'Mist')], [True, True])
        io.on_output_requested('Flood', False)
        self.assertEqual(fake.written, [b'\xa0'])                      # only the flood toggle
        io.on_output_requested('Mist', False)                         # 1 request at a time
        self.assertEqual(fake.written, [b'\xa0'])
        self.clock[0] = 11.0
        io.tick()
        self.assertIsNotNone(io.pending)
        self.clock[0] = 13.0
        io.tick()
        self.assertIsNone(io.pending)
        self.assertIsNone(self.shown(self.page, 'Flood'))              # gray: not yet confirmed
        self.assertEqual(fake.written, [b'\xa0'])                      # no retry
        self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Ov:100,100,100|A:M>')   # a late report still sets the color
        self.assertIs(self.shown(self.page, 'Flood'), False)

    def test_spindle_ok_is_not_on_and_a_readback_must_match_before_the_timeout(self):
        with self.subTest(case='error_keeps_the_output'):
            tool, fake, io = self.make()
            io.evaluate()
            self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Ov:100,100,100>')
            fake.replies = {'M3': ['error:9']}
            io.on_output_requested('Spindle CW', True)
            self.assertEqual(fake.commands(), ['M3 S1000'])
            self.assertIsNone(io.pending)
            self.assertIs(self.shown(self.page, 'Spindle CW'), False)     # unchanged
            fake.replies = {}
            io.on_output_requested('Spindle CW', True)                    # a later valid request works
            self.assertIsNotNone(io.pending)
            self.assertIs(self.shown(self.page, 'Spindle CW'), False)     # ok is "accepted", not "On"
            io.on_output_requested('Spindle CW', True)
            self.assertEqual(fake.commands(), ['M3 S1000', 'M3 S1000'])   # the 2nd click sends nothing
            self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Ov:100,100,100|A:S>')   # the matching readback clears it
            self.assertIsNone(io.pending)
            self.assertEqual([self.shown(self.page, n) for n in ('Spindle CW', 'Spindle CCW')], [True, False])
        with self.subTest(case='opposite_readback_waits_for_the_timeout'):
            tool, fake, io = self.make()
            io.evaluate()
            self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Ov:100,100,100>')
            io.on_output_requested('Spindle CW', True)
            self.assertIsNotNone(io.pending)
            self.clock[0] = 1.0
            self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Ov:100,100,100|A:>')    # the spindle is still off
            self.assertIsNotNone(io.pending)
            self.clock[0] = 13.0
            io.tick()
            self.assertIsNone(io.pending)
            self.assertIn('Spindle change not confirmed', self.page.message.text())

    def test_coolant_click_after_the_freshness_deadline_writes_nothing(self):
        tool, fake, io = self.make()
        io.evaluate()
        self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Ov:100,100,100|A:F>')
        self.clock[0] = 3.0         # the status feed stopped; no tick refreshed the UI yet
        io.on_output_requested('Flood', False)
        self.assertEqual(fake.written, [])
        self.assertIsNone(io.pending)
        self.assertIn('no fresh status', self.page.message.text())

    def test_error_20_marks_the_output_not_supported(self):
        tool, fake, io = self.make(ident=self.IDENT + ['[FIRMWARE:grblHAL]', '[AUX IO:0,1,0,0]'], hal=True)
        io.evaluate()
        self.feed(io, '<Idle|MPos:0.000,0.000,0.000|A:>')
        fake.replies = {'M64': ['error:20']}
        io.on_output_requested('Aux 0', True)
        self.assertFalse(self.page.outputs['Aux 0'].isEnabled())
        fake.replies = {}
        io.on_output_requested('Flood', True)                           # the other outputs go on working
        self.assertIsNotNone(io.pending)

    def test_aux_output_is_commanded_and_cleared_by_a_job_a_reset_an_alarm_and_an_owner(self):
        tool, fake, io = self.make(ident=self.IDENT + ['[FIRMWARE:grblHAL]', '[AUX IO:0,1,0,0]'], hal=True)
        for clear in (io.on_job_start, io.clear_commanded,
                      lambda: self.feed(io, '<Alarm|MPos:0.000,0.000,0.000>'),
                      lambda: (setattr(tool.grbl, '_grbl_mpg_owned', True),
                               self.feed(io, '<Idle|MPos:0.000,0.000,0.000|MPG:1>'))):
            io.evaluate()
            self.feed(io, '<Idle|MPos:0.000,0.000,0.000|A:>')
            tool.grbl._controller_state = 'Idle'
            tool.grbl._grbl_mpg_owned = False
            io.on_output_requested('Aux 0', True)
            self.assertEqual(self.page.outputs['Aux 0'].source, 'commanded')
            self.assertIs(self.shown(self.page, 'Aux 0'), True)
            clear()
            self.assertIsNone(self.shown(self.page, 'Aux 0'))

    def test_a_macro_with_an_output_word_clears_the_aux_state_and_a_failed_one_keeps_it_unknown(self):
        for line, clears in (('M64 P0', True), ('M064 P0', True), ('G4P0M64P0', True), ('G1X2M8', True),
                             ('S1000M03', True), ('M30', False), ('M6', False), ('G0 X1 (M64)', False)):
            with self.subTest(case='output_word', line=line):
                tool, fake, io = self.make(ident=self.IDENT + ['[FIRMWARE:grblHAL]', '[AUX IO:0,1,0,0]'], hal=True)
                io.evaluate()
                self.feed(io, '<Idle|MPos:0.000,0.000,0.000|A:>')
                tool.grbl._controller_state = 'Idle'
                io.on_output_requested('Aux 0', False)
                self.assertIs(self.shown(self.page, 'Aux 0'), False)
                self.assertTrue(tool.run_macro([line]))
                self.assertIs(self.shown(self.page, 'Aux 0'), None if clears else False)
        with self.subTest(case='partly_failed_macro'):
            tool, fake, io = self.make(ident=self.IDENT + ['[FIRMWARE:grblHAL]', '[AUX IO:0,1,0,0]'], hal=True)
            io.evaluate()
            self.feed(io, '<Idle|MPos:0.000,0.000,0.000|A:>')
            tool.grbl._controller_state = 'Idle'
            io.on_output_requested('Aux 0', False)
            self.assertIs(self.shown(self.page, 'Aux 0'), False)
            fake.replies = {'BAD': ['error:3']}
            tool.run_macro(['M64 P0', 'BAD', 'M65 P0'])
            self.assertIsNone(self.shown(self.page, 'Aux 0'))

    def test_macro_that_sets_the_report_units_reads_them_back(self):
        tool, fake, io = self.make()
        tool.grbl._grbl_report_inches = False
        fake.replies['$$'] = ['$13=1', 'ok']
        self.assertTrue(tool.run_macro(['$13=1']))
        self.assertIs(tool.grbl._grbl_report_inches, True)

    def test_outputs_are_disabled_and_write_nothing_during_a_job_a_pause_an_alarm_or_recovery(self):
        def running(tool):
            tool.grbl._grbl_op = SimpleNamespace(name='stream')

        def paused(tool):
            tool._program_paused = True

        def alarm(tool):
            tool.grbl._controller_state = 'Alarm'

        def recovery(tool):
            tool.grbl._grbl_recovery = 'needs_home'

        for block in (running, paused, alarm, recovery):
            with self.subTest(block=block.__name__):
                tool, fake, io = self.make()
                io.evaluate()
                self.feed(io, '<Idle|MPos:0.000,0.000,0.000|Ov:100,100,100|A:F>')
                self.assertTrue(self.page.outputs['Flood'].isEnabled())
                block(tool)
                io.refresh()
                self.assertFalse(self.page.outputs['Flood'].isEnabled())
                io.on_output_requested('Flood', False)
                self.assertEqual(fake.written, [])

    def test_spindle_click_is_refused_in_hold_and_as_a_reversal(self):
        for state, click, wanted, sent in (('Hold:0', 'Spindle CW', True, []),
                                           ('Idle', 'Spindle CCW', True, []),   # CW is on: no direct reversal
                                           ('Idle', 'Spindle CW', False, ['M5'])):
            with self.subTest(state=state, click=click, wanted=wanted):
                tool, fake, io = self.make()
                io.evaluate()
                self.feed(io, '<Idle|MPos:0,0,0|Ov:100,100,100%s>' % ('|A:S' if state == 'Idle' else ''))
                tool.grbl._controller_state = state
                io.on_output_requested(click, wanted)
                self.assertEqual(fake.commands(), sent)
                self.assertEqual(bool(self.page.message.text()), not sent)

    def test_ecut_spindle_relay_is_not_energized_while_the_other_direction_is_on(self):
        tool, _fake, io = self.make()
        io.kind, io.revision = 'ecut', 1
        io.ecut_state = {'fresh': True, 'configured': True, 'inputs': 0, 'outputs': 1}      # CW is on
        io.ecut_outputs = [{'names': ['SPINDLE_CW'], 'pin': 0, 'inverted': False},
                           {'names': ['SPINDLE_CCW'], 'pin': 1, 'inverted': False}]
        io.inputs_spec, io.outputs_spec = [], [('SPINDLE_CCW', 'O1', 'SPINDLE_CCW')]
        io._build_page()
        tasks = []
        tool.app.worker_task.emit.side_effect = tasks.append
        io.on_output_requested('SPINDLE_CCW', True)
        self.assertEqual(tasks, [])
        self.assertTrue(self.page.message.text())

    def test_energizing_an_output_waits_for_the_open_tool_setup(self):
        def open_setup(tool, case):
            from appPlugins.ToolGcodeSender.ToolChange import ToolChangeMeasurement
            tool.toolchange = ToolChangeMeasurement()
            tool._plate_on_board = False
            if case == 'measured':
                tool.toolchange.mode = 'removable'
                tool.toolchange.measurement = 1.0
            elif case == 'needs_removal':
                tool.toolchange.mode = 'removable'
                tool.toolchange.measurement = 1.0
                tool.toolchange.applied = True
            elif case == 'retained_plate':
                tool.toolchange.mode = 'removable'
                tool._plate_on_board = True

        for case in ('measured', 'needs_removal', 'retained_plate'):
            with self.subTest(case=case, output='spindle on'):
                tool, fake, io = self.make()
                io.evaluate()
                self.feed(io, '<Idle|MPos:0,0,0|Ov:100,100,100|A:>')
                open_setup(tool, case)
                io.on_output_requested('Spindle CW', True)
                self.assertEqual(fake.commands(), [])
                self.assertTrue(self.page.message.text())
            with self.subTest(case=case, output='spindle off'):
                tool, fake, io = self.make()
                io.evaluate()
                self.feed(io, '<Idle|MPos:0,0,0|Ov:100,100,100|A:S>')
                open_setup(tool, case)
                io.on_output_requested('Spindle CW', False)
                self.assertEqual(fake.commands(), ['M5'])
            with self.subTest(case=case, output='coolant on'):
                tool, fake, io = self.make()
                io.evaluate()
                self.feed(io, '<Idle|MPos:0,0,0|Ov:100,100,100|A:>')
                open_setup(tool, case)
                io.on_output_requested('Flood', True)
                self.assertEqual(fake.written, [])
            with self.subTest(case=case, output='coolant off'):
                tool, fake, io = self.make()
                io.evaluate()
                self.feed(io, '<Idle|MPos:0,0,0|Ov:100,100,100|A:F>')
                open_setup(tool, case)
                io.on_output_requested('Flood', False)
                self.assertEqual(fake.written, [b'\xa0'])

    def test_aux_on_waits_for_the_open_tool_setup_but_aux_off_is_allowed(self):
        tool, fake, io = self.make(ident=self.IDENT + ['[FIRMWARE:grblHAL]', '[AUX IO:0,1,0,0]'], hal=True)
        io.evaluate()
        self.feed(io, '<Idle|MPos:0.000,0.000,0.000|A:>')
        from appPlugins.ToolGcodeSender.ToolChange import ToolChangeMeasurement
        tool.toolchange = ToolChangeMeasurement()
        tool.toolchange.mode = 'removable'
        tool.toolchange.measurement = 1.0
        io.on_output_requested('Aux 0', True)
        self.assertEqual(fake.commands(), [])
        self.assertTrue(self.page.message.text())

    def test_spindle_start_after_the_status_aged_writes_nothing_but_m5_is_allowed(self):
        tool, fake, io = self.make()
        io.evaluate()
        self.feed(io, '<Idle|MPos:0,0,0|Ov:100,100,100|A:>')
        self.clock[0] = 10.0
        io.on_output_requested('Spindle CW', True)
        self.assertEqual(fake.commands(), [])
        self.assertIn('no fresh status', self.page.message.text())

        tool, fake, io = self.make()
        io.evaluate()
        self.feed(io, '<Idle|MPos:0,0,0|Ov:100,100,100|A:S>')
        self.clock[0] = 10.0
        io.on_output_requested('Spindle CW', False)
        self.assertEqual(fake.commands(), ['M5'])

    def test_a_queued_spindle_start_is_refused_when_the_setup_opens_before_the_write(self):
        tool, fake, io = self.make()
        io.evaluate()
        self.feed(io, '<Idle|MPos:0,0,0|Ov:100,100,100|A:>')
        tasks = []
        tool.grbl._grbl_start_op = lambda name, task, **kwargs: tasks.append(task) or True
        io.on_output_requested('Spindle CW', True)
        from appPlugins.ToolGcodeSender.ToolChange import ToolChangeMeasurement
        tool.toolchange = ToolChangeMeasurement()
        tool.toolchange.mode = 'removable'
        tool.toolchange.measurement = 1.0
        op = tool.grbl._grbl_reserve('IO output', motion=True)
        tasks[0](op)
        tool.grbl._grbl_release(op)
        self.assertEqual(fake.commands(), [])

    def test_ecut_mapped_output_waits_for_setup_fresh_state_and_the_plate(self):
        def make_ecut(self, outputs=0):
            tool, fake, io = self.make()
            io.kind, io.revision = 'ecut', 1
            io.ecut_state = {'fresh': True, 'configured': True, 'inputs': 0, 'outputs': outputs}
            io.ecut_outputs = [{'names': ['SPINDLE_CW', 'ENABLE1'], 'pin': 0, 'inverted': True}]
            io.inputs_spec = []
            io.outputs_spec = [('SPINDLE_CW', 'O0', 'SPINDLE_CW / ENABLE1')]
            io._build_page()
            tasks = []
            tool.app.worker_task.emit.side_effect = tasks.append
            return tool, fake, io, tasks

        def open_setup(tool, case):
            from appPlugins.ToolGcodeSender.ToolChange import ToolChangeMeasurement
            tool.toolchange = ToolChangeMeasurement()
            tool._plate_on_board = False
            if case == 'measured':
                tool.toolchange.mode = 'removable'
                tool.toolchange.measurement = 1.0
            elif case == 'retained_plate':
                tool.toolchange.mode = 'removable'
                tool._plate_on_board = True

        for case in ('measured', 'retained_plate'):
            with self.subTest(case=case, output='on'):
                tool, fake, io, tasks = make_ecut(self)
                open_setup(tool, case)
                io.on_output_requested('SPINDLE_CW', True)
                self.assertEqual(tasks, [])
                self.assertTrue(self.page.message.text())
            with self.subTest(case=case, output='off'):
                tool, fake, io, tasks = make_ecut(self, outputs=1)
                open_setup(tool, case)
                fake.set_manual_output = MagicMock(return_value={})
                io.on_output_requested('SPINDLE_CW', False)
                self.assertEqual(len(tasks), 1, self.page.message.text())

        with self.subTest(case='stale'):
            tool, fake, io, tasks = make_ecut(self)
            io.ecut_state = {'fresh': False, 'configured': True, 'inputs': 0, 'outputs': 0}
            io.on_output_requested('SPINDLE_CW', True)
            self.assertEqual(tasks, [])


def test_pendant_rules():
    import json
    import urllib.error
    import urllib.request
    from appPlugins.ToolGcodeSender.SenderPendant import PendantServer

    posted = []
    motion = [False]
    server = PendantServer(lambda: {'state': 'Idle', 'connected': True, 'fresh': True, 'machine': 'first'},
                           lambda action, args: posted.append((action, args)),
                           'tok', lambda: motion[0], lambda: 10.0, port=0)
    server.start()

    def call(path, body=None, token='tok'):
        url = 'http://127.0.0.1:%d%s' % (server.port, path)
        if token:
            url += ('&' if '?' in url else '?') + 't=' + token
        data = None if body is None else json.dumps(
            dict({'seq': server.state_number(), 'machine': 'first'}, **body)).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=5) as reply:
                return reply.status, reply.headers.get('Content-Type', ''), reply.read()
        except urllib.error.HTTPError as err:
            return err.code, '', b''

    try:
        assert call('/state', token='')[0] == 403
        status, _kind, raw = call('/state')
        assert status == 200 and 'state' in json.loads(raw)
        status, kind, raw = call('/')
        assert status == 200 and kind.startswith('text/html') and b'<html' in raw.lower()
        assert call('/other')[0] == 404
        assert call('/cmd', {'action': 'start'})[0] == 400
        assert call('/cmd', {'action': 'jog', 'direction': 'xplus', 'step': 1})[0] == 403
        motion[0] = True
        assert call('/cmd', {'action': 'jog', 'direction': 'xplus', 'step': 1e9})[0] == 400
        assert call('/cmd', {'action': 'jog', 'direction': 'up', 'step': 1})[0] == 400
        assert call('/cmd', {'action': 'jog', 'direction': 'xplus', 'step': 10 ** 400})[0] == 400
        assert call('/state')[0] == 200         # the server still answers
        assert call('/cmd', {'action': 'jog', 'direction': 'xplus', 'step': 1})[0] == 400     # no units
        assert posted == []
        seq = json.loads(call('/state')[2])['seq']
        assert call('/cmd', {'action': 'jog', 'direction': 'xplus', 'step': 1, 'units': 'MM', 'seq': seq})[0] == 200
        assert call('/cmd', {'action': 'stop'})[0] == 200
        assert call('/cmd', {'action': 'feed_ov', 'value': '+50'})[0] == 400
        assert posted == [('jog', {'direction': 'xplus', 'step': 1.0, 'units': 'MM',
                                    'seq': seq, 'machine': 'first'}), ('stop', {})]
        assert call('/', token='')[0] == 200        # a reload has no token in the URL

        # the port in use is refused, and a restart serves the same port again
        second = PendantServer(lambda: {}, lambda action, args: None, 'tok', lambda: False, lambda: 10.0,
                               port=server.port)
        with unittest.TestCase().assertRaises(OSError):
            second.start()
        second.stop()
        port = server.port
        server.stop()
        server.start()
        assert server.port == port and call('/state')[0] == 200
    finally:
        server.stop()


def test_pendant_refuses_a_foreign_site_and_locks_a_guessing_client():
    import http.client
    import appPlugins.ToolGcodeSender.SenderPendant as pendant
    posted = []
    server = pendant.PendantServer(lambda: {'state': 'Idle'}, lambda action, args: posted.append(action) or 1,
                                   'tok', lambda: False, lambda: 10.0, port=0)
    server.start()

    def call(headers, path='/cmd', token='tok'):
        conn = http.client.HTTPConnection('127.0.0.1', server.port, timeout=5)
        try:
            conn.putrequest('POST', path, skip_host=True)
            for key, value in dict({'Host': '127.0.0.1:%d' % server.port, 'X-Token': token,
                                    'Content-Length': '17'}, **headers).items():
                conn.putheader(key, value)
            conn.endheaders(b'{"action":"stop"}')
            return conn.getresponse().status
        finally:
            conn.close()

    try:
        assert call({}) == 200
        assert call({'Host': 'evil.example:%d' % server.port}) == 403       # DNS rebinding
        assert call({'Origin': 'http://evil.example'}) == 403               # a page of another site
        assert call({'Origin': 'http://127.0.0.1:%d' % server.port}) == 200     # the pendant page itself
        assert call({'Origin': 'null'}) == 403                              # a sandboxed page
        assert call({'Host': 'LOCALHOST:%d' % server.port, 'Origin': 'HTTP://localhost:%d' % server.port}) == 200
        assert call({'Host': '[::1]:%d' % server.port}) == 200              # an IPv6 literal is an address
        assert call({'Host': 'localhost.:%d' % server.port}) == 200         # the absolute name of localhost
        assert posted == ['stop'] * 5
        with patch.object(pendant, 'FAILURE_DELAY_S', 0):
            for _n in range(pendant.FAILURE_LIMIT):
                assert call({}, token='guess') == 403
            assert call({}) == 200          # the address is locked, the right token still passes at once (Stop)
            assert call({}, token='guess') == 403 and server.locked_out('127.0.0.1')
    finally:
        server.stop()


def _pendant_server():
    from appPlugins.ToolGcodeSender.SenderPendant import PendantServer
    server = PendantServer(lambda: {'state': 'Idle'}, lambda action, args: None, 'tok',
                           lambda: False, lambda: 10.0, port=0)
    server.start()
    return server


def _incomplete(server):
    import socket
    sock = socket.create_connection(('127.0.0.1', server.port), timeout=5)
    sock.sendall(b'GET /state HTTP/1.1\r\nHost: x\r\n')       # no blank line: the request never ends
    return sock


def _request_threads():
    import threading
    return [t for t in threading.enumerate() if 'process_request_thread' in t.name]


def test_pendant_incomplete_requests_time_out():
    import urllib.request
    import appPlugins.ToolGcodeSender.SenderPendant as pendant
    with patch.object(pendant, 'CLIENT_TIMEOUT', 0.3, create=True), \
            patch.object(pendant, 'MAX_CONNECTIONS', 2, create=True):
        server = _pendant_server()
        socks = [_incomplete(server) for _n in range(2)]
        try:
            deadline = time.monotonic() + 8
            while _request_threads() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert _request_threads() == []
            url = 'http://127.0.0.1:%d/state?t=tok' % server.port
            with urllib.request.urlopen(url, timeout=5) as reply:
                assert reply.status == 200
        finally:
            for sock in socks:
                sock.close()
            server.stop()


def test_pendant_closes_connections_over_the_limit():
    import socket
    import appPlugins.ToolGcodeSender.SenderPendant as pendant
    with patch.object(pendant, 'MAX_CONNECTIONS', 4, create=True), \
            patch.object(pendant, 'MAX_PER_ADDRESS', 2, create=True):    # one address cannot hold every slot
        server = _pendant_server()
        socks = [_incomplete(server) for _n in range(2)]
        extra = None
        try:
            extra = socket.create_connection(('127.0.0.1', server.port), timeout=5)
            extra.settimeout(3)
            assert extra.recv(1) == b''                 # closed at once
        finally:
            for sock in socks + ([extra] if extra else []):
                sock.close()
            started = time.monotonic()
            server.stop()
            assert time.monotonic() - started < 2


class TestMacroButtons(unittest.TestCase):
    def test_confirm_settings_and_motion_after_program_end(self):
        from appPlugins.ToolGcodeSender.SenderMacros import MacroPage

        tool = ToolGCodeSender(make_app())
        ran = []
        tool.run_macro = ran.append
        page = MacroPage(tool)
        self.addCleanup(page.deleteLater)
        yes, no = QtWidgets.QMessageBox.StandardButton.Yes, QtWidgets.QMessageBox.StandardButton.No
        for lines in (['$+100=300'], ['$1(comment)00.5=300'], ['$R ST=*'], ['$N+0=G0X1'], ['$N0.0=G0X1'],
                      ['M2', 'X2'], ['M3(end)0', 'G0 Z5']):
            with self.subTest(lines=lines):
                page.buttons()[:] = [{'name': 'Test', 'tip': '', 'lines': lines}]
                ran.clear()
                with patch.object(QtWidgets.QMessageBox, 'question', return_value=no) as ask:
                    page.run(0)
                self.assertEqual(ran, [])
                self.assertEqual(ask.call_args.args[4], no)
                with patch.object(QtWidgets.QMessageBox, 'question', return_value=yes):
                    page.run(0)
                self.assertEqual(ran, [lines])

        def reconnect(*args):
            tool.grbl._grbl_safety_generation += 1
            return yes

        ran.clear()
        with patch.object(QtWidgets.QMessageBox, 'question', side_effect=reconnect):
            page.run(0)
        self.assertEqual(ran, [])
        page.buttons()[0]['lines'] = ['$N', '(M2) G0 X1', 'M30']
        with patch.object(QtWidgets.QMessageBox, 'question', return_value=no):
            page.run(0)
        self.assertEqual(ran, [['$N', '(M2) G0 X1', 'M30']])

    def test_import_and_a_settings_macro_ask_first(self):
        import json
        import tempfile
        from appPlugins.ToolGcodeSender.SenderMacros import MacroPage

        yes, no = QtWidgets.QMessageBox.StandardButton.Yes, QtWidgets.QMessageBox.StandardButton.No
        ran = []
        options = {'tools_grbl_user_buttons': [{'name': 'Reset', 'tip': '', 'lines': ['$RST=*', '$110=500', 'G0 X0']},
                                               {'name': 'Park', 'tip': '', 'lines': ['G0 Z5']}]}
        tool = ToolGCodeSender(make_app())
        tool.app.options = options
        tool.run_macro = ran.append
        page = MacroPage(tool)
        self.addCleanup(page.deleteLater)
        box = 'PyQt6.QtWidgets.QMessageBox.question'
        with patch(box, return_value=no) as ask:
            page.run(0)                     # No (the default) sends nothing
            page.run(1)                     # no settings line: no question
        self.assertEqual(ask.call_count, 1)
        self.assertIn('$RST=*', ask.call_args.args[2])
        self.assertIn('$110=500', ask.call_args.args[2])
        self.assertEqual(ask.call_args.args[4], no)
        self.assertEqual(ran, [['G0 Z5']])
        with patch(box, return_value=yes):
            page.run(0)
        self.assertEqual(ran[-1], ['$RST=*', '$110=500', 'G0 X0'])
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'buttons.json')
            with open(path, 'w', encoding='utf-8') as f:
                json.dump([{'name': 'New', 'lines': ['G0 X1']}], f)
            with patch(box, return_value=no):
                self.assertFalse(page.import_file(path))
            self.assertEqual(len(options['tools_grbl_user_buttons']), 2)
            with patch(box, return_value=yes):
                self.assertTrue(page.import_file(path))
            self.assertEqual([b['name'] for b in options['tools_grbl_user_buttons']], ['New'])


class TestOldGrblConnect(unittest.TestCase):
    def test_grbl_09_gets_a_clear_message_and_no_motion(self):
        fake = FakeGrbl(replies={'$I+': ['error:3'], '$I': ['[0.9j:]', 'ok']})
        tool = make_stream_tool(fake)
        tool.grbl._grbl_identity_pending = True
        tool.grbl._grbl_mpg_owned = tool.grbl._grbl_sd_owned = False
        tool.op_changed_sig = MagicMock()
        op = tool.grbl._grbl_reserve('units')
        self.assertEqual(tool._grbl_read_after_connect(op), 'error')
        tool.grbl._grbl_release(op)
        texts = [str(c.args[0]) for c in tool.app.inform.emit.call_args_list]
        self.assertTrue([t for t in texts if '0.9' in t and 'GRBL 1.1' in t], texts)
        # the motion buttons say why (not "discovery is incomplete"), and Stop and Disconnect stay possible
        tool.app.inform.emit.reset_mock()
        self.assertIsNone(tool.grbl._grbl_reserve('jog', motion=True))
        self.assertIn('0.9', str(tool.app.inform.emit.call_args.args[0]))
        self.assertIsNone(tool.action_allowed('stop'))


class TestSpindleButton(unittest.TestCase):
    """The Spindle button sends M3 S<RPM> / M5 and follows the spindle state."""

    def test_spindle_state_of_line(self):
        from appPlugins.Common.grbl.grbl_client import spindle_state_of_line
        for line, expected in (('M3 S1000', True), ('m4s200', True), ('G1 X1 M5', False), ('M30', False),
                               ('M2', False), ('G0 X3', None), ('(M3) G0 X1', None), ('G0 ; M3', None),
                               ('M03 S10', True), ('M13', None), ('$H', None)):
            with self.subTest(line=line):
                self.assertIs(spindle_state_of_line(line), expected)

    def test_button_sends_m3_only_after_ok_and_m5_is_allowed_in_recovery(self):
        for case in ('m3', 'm5'):
            with self.subTest(case=case):
                tool = make_stream_tool(FakeGrbl())
                tool.spindle_state_sig = MagicMock()
                if case == 'm3':
                    tool._spindle_on = False
                    tool.ui.spindle_rpm_entry.get_value.return_value = 12000
                    tool.on_spindle_button(True)
                    tool.ui.spindle_button.setChecked.assert_called_with(False)  # not yet: the controller must accept it
                    self.assertIn('M3 S12000', tool.grbl.grbl_ser_port.commands())
                    tool.spindle_state_sig.emit.assert_called_with(True)
                else:
                    tool.grbl._grbl_recovery = 'needs_home'
                    tool.on_spindle_button(True)
                    self.assertNotIn('M3 S0', ' '.join(tool.grbl.grbl_ser_port.commands()))
                    self.assertFalse(any(c.startswith('M3') for c in tool.grbl.grbl_ser_port.commands()))
                    tool.on_spindle_button(False)
                    self.assertIn('M5', tool.grbl.grbl_ser_port.commands())
                    tool.spindle_state_sig.emit.assert_called_with(False)

    @staticmethod
    def poll_tool():
        tool = make_stream_tool(FakeGrbl())
        tool._plugin_active = True
        tool.grbl.grbl_ser_port.written.clear()
        return tool

    def test_idle_poll_reads_the_status(self):
        tool = self.poll_tool()
        tool.app.worker_task.emit.reset_mock()
        tool._poll_idle_status()
        deadline = time.monotonic() + 2.0
        while tool.grbl._grbl_op is not None and time.monotonic() < deadline:
            time.sleep(0.005)
        tool.app.worker_task.emit.assert_not_called()  # its own thread, not the app worker pool
        self.assertEqual(tool.grbl.grbl_ser_port.written, [b'?'])
        report = tool.status_report_sig.emit.call_args.args[0]
        self.assertEqual(report['state'], 'Idle')
        self.assertIsNone(tool.grbl._grbl_op)

    def test_idle_poll_waits_in_recovery_and_during_operations(self):
        for case, setup in (('recovery', lambda t: setattr(t.grbl, '_grbl_recovery', 'needs_home')),
                            ('inactive', lambda t: setattr(t, '_plugin_active', False)),
                            ('operation', lambda t: t.grbl._grbl_reserve('command', motion=True)),
                            ('reset_pending', lambda t: (setattr(t.grbl, '_io_monitor_active', True),
                                                         setattr(t.grbl, '_grbl_reset_pending', True)))):
            with self.subTest(case=case):
                tool = self.poll_tool()
                setup(tool)
                tool._poll_idle_status()
                self.assertEqual(tool.grbl.grbl_ser_port.written, [])

    def test_ecut_status_reports_the_spindle(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ecut'))
        from test_ecut_gcode_engine import engine_api
        engine, api = engine_api()
        self.assertNotIn('|A:', engine.status_report())
        api._spindle_direction = 'SPINDLE_CW'
        self.assertTrue(engine.status_report().endswith('|A:S>'))


class TestDeletedQtObjects(unittest.TestCase):
    """A new project deletes the plugins and the Plot 3D tab; the old objects must not raise."""

    def test_close_port_of_a_deleted_plugin_closes_the_port(self):
        tool = make_stream_tool(FakeGrbl())
        fake = tool.grbl.grbl_ser_port
        tool.grbl_port_closed_sig = MagicMock()
        tool.grbl_port_closed_sig.emit.side_effect = RuntimeError('wrapped C/C++ object has been deleted')
        self.assertTrue(tool.grbl._grbl_close_port())
        self.assertFalse(fake.is_open)

    def test_a_port_that_did_not_stop_blocks_a_new_connection_until_released(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ecut'))
        from test_ecut_sender_port import FakeAPI, FakeEngine
        from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
        import serial
        for case in ('port_did_not_stop', 'outdated_connect_result'):
            with self.subTest(case=case):
                api = FakeAPI()
                gate = threading.Event()
                api.disconnect = lambda: gate.wait(10)
                port = EcutSenderPort(api=api, engine=FakeEngine(api))
                port.JOIN_TIMEOUT = 0.2
                tool = ToolGCodeSender(make_app())
                tool.build_ui()
                if case == 'port_did_not_stop':
                    tool.grbl.grbl_ser_port = port
                    tool.grbl._grbl_connected = True
                try:
                    if case == 'port_did_not_stop':
                        tool.grbl._grbl_disconnect()
                        self.assertIsNone(tool.grbl.grbl_ser_port)
                        tool.app.worker_task.emit.call_args.args[0]['fcn']()  # the worker closes the E-Cut port
                        messages = [call.args[0] for call in tool.app.inform.emit.call_args_list]
                        self.assertTrue(any(m.startswith('[ERROR_NOTCL]') for m in messages))
                        self.assertFalse(any('Port disconnected' in m for m in messages))
                    else:
                        # the connect result of an attempt that a Disconnect or a new Connect already replaced
                        tool._on_ecut_connect_result(('COM9', object(), port, None))
                        task = tool.app.worker_task.emit.call_args.args[0]
                        task['fcn']()
                        messages = [call.args[0] for call in tool.app.inform.emit.call_args_list]
                        self.assertTrue(any(m.startswith('[ERROR_NOTCL]') for m in messages))

                    tool.app.inform.emit.reset_mock()
                    with patch('appPlugins.ToolGcodeSender.Sender.serial.serial_for_url',
                               side_effect=serial.SerialException('no port')) as make_port:
                        tool.on_grbl_connect()
                        make_port.assert_not_called()
                        if case == 'port_did_not_stop':
                            self.assertIsNone(tool.grbl._grbl_connect_attempt)
                        self.assertTrue(tool.app.inform.emit.call_args.args[0].startswith('[ERROR_NOTCL]'))

                        gate.set()
                        port._worker.join(2)
                        tool.on_grbl_connect()
                        tool.app.worker_task.emit.call_args.args[0]['fcn']()  # the connect worker opens the port
                        make_port.assert_called_once()
                finally:
                    gate.set()
                    port._worker.join(2)

    def test_stop_all_runs_then_removes_the_stop_of_a_deleted_plugin(self):
        from PyQt6 import QtCore, sip
        from appCommon import MachineSafety

        class Owner(QtCore.QObject):
            stops = 0

            def stop(self):
                Owner.stops += 1

        owner = Owner()
        stop = owner.stop
        # only this stop: the Sender tools that earlier tests left registered have deleted widgets
        with patch.object(MachineSafety, '_stoppers', []):
            MachineSafety.register(stop)
            sip.delete(owner)
            MachineSafety.stop_all()  # the port of a deleted plugin can be open: its stop still runs
            self.assertEqual(Owner.stops, 1)
            self.assertNotIn(stop, MachineSafety._stoppers)


class TestJogAndZeroInput(unittest.TestCase):
    def test_continuous_jog_click_in_the_tool_state_still_jogs_by_the_step(self):
        tool = make_stream_tool(FakeGrbl())
        tool.ui.continuous_jog_cb.isChecked.return_value = True
        tool.grbl._grbl_tool_change_pending = True
        tool._action_ok = MagicMock(return_value=True)
        tool.on_grbl_jog = MagicMock()
        button = MagicMock()
        tool._on_jog_pressed(button, 'xplus')
        tool._on_jog_clicked(button, 'xplus')
        tool.on_grbl_jog.assert_called_once_with(direction='xplus')

    def test_zero_of_a_linear_a_axis_is_scaled_like_xyz(self):
        fake = FakeGrbl()
        tool = make_stream_tool(fake)
        tool.units = 'MM'
        tool._gc_inches = True      # the controller reads inches: A of 25.4 mm is 1 in
        tool._a_axis_linear = MagicMock(return_value=True)
        tool._action_ok = MagicMock(return_value=True)
        tool._grbl_read_active_wcs = MagicMock(return_value='G54')
        tool._active_wcs = 'G54'
        tool.set_work_position({'A': 25.4, 'X': 0.0})
        self.assertIn('G10 L20 P1 A1 X0', fake.commands())


# Only as much of a browser as the pendant page script touches while it shows a status.
_PENDANT_BROWSER = """
var elements = {}, buttons = BUTTONS.map(function (a) {
  return { dataset: { a: a['data-a'], j: a['data-j'], z: a['data-z'] }, inside: a.inside,
           id: a.id, disabled: false, style: {} };
});
var document = {
  getElementById: function (id) {
    var own = buttons.filter(function (b) { return b.id === id; })[0];
    return own || (elements[id] = elements[id] || { style: {}, dataset: {} });
  },
  querySelectorAll: function (selector) {
    if (selector === 'button') { return buttons; }
    if (selector === '#controls button') { return buttons.filter(function (b) { return b.inside; }); }
    return [];
  },
  addEventListener: function () {}
};
function URLSearchParams() { this.get = function () { return 'tok'; }; }
var location = { search: '', pathname: '/' };
var sessionStorage = { setItem: function () {}, getItem: function () { return 'tok'; } };
var performance = { now: function () { return 0; } };
function setInterval() {}
function setTimeout() {}
function clearTimeout() {}
function AbortController() { this.abort = function () {}; }
var never = {};      // a request that is never answered
never.then = never['catch'] = never['finally'] = function () { return never; };
function fetch() { return never; }
var Promise = function () { return never; };
Promise.race = fetch;
function usable(a) {
  var b = buttons.filter(function (x) { return x.dataset.a === a; })[0];
  return !b.disabled && !(b.inside && elements.controls.disabled);
}
"""


class TestPendantPage(unittest.TestCase):

    def test_stop_and_estop_stay_usable_without_live_status(self):
        import json
        from html.parser import HTMLParser
        from PyQt6.QtQml import QJSEngine
        from appPlugins.ToolGcodeSender.SenderPendantPage import PAGE_HTML

        class Buttons(HTMLParser):
            """The buttons of the page and whether each one is inside a fieldset."""
            fieldsets = 0

            def __init__(self):
                super().__init__()
                self.buttons = []

            def handle_starttag(self, tag, attrs):
                self.fieldsets += tag == 'fieldset'
                if tag == 'button':
                    self.buttons.append(dict(attrs, inside=self.fieldsets > 0))

            def handle_endtag(self, tag):
                self.fieldsets -= tag == 'fieldset'

        page = PAGE_HTML.decode('utf-8')
        parser = Buttons()
        parser.feed(page.split('<script>')[0])
        script = page.split('<script>')[1].split('</script>')[0]
        for after in ("show({connected: true, fresh: false, available: []})",
                      "show({connected: true, fresh: true, available: ['hold']})",
                      "markStatusUnavailable()"):
            with self.subTest(after=after):
                engine = QJSEngine()
                for source in (_PENDANT_BROWSER.replace('BUTTONS', json.dumps(parser.buttons)), script, after):
                    result = engine.evaluate(source)
                    self.assertFalse(result.isError(), result.toString())
                self.assertTrue(engine.evaluate("usable('stop') && usable('estop')").toBool())
                # monitor only: no commands at all, also while the status is lost
                engine.evaluate("show({connected: true, fresh: true, monitor_only: true}); markStatusUnavailable()")
                self.assertFalse(engine.evaluate("usable('stop') || usable('estop')").toBool())


class StepProbeGrbl(FakeGrbl):
    """GRBL 1.1 that moves in whole motor steps and rounds every report like the firmware.

    The probed hole is 3 mm to each side of work zero. `drift` (mm) moves the other axis of the PRB
    record of the second probe.
    """

    def __init__(self, offset, spm, report_inches, drift=0.0):
        super().__init__(report_inches=report_inches)
        self.spm, self.offset, self.drift = spm, offset, drift
        self.steps = [0, 0, 0]

    def move(self, axis, mm):
        self.steps[axis] = int(round(mm * self.spm))

    def report(self, mm):
        return ','.join(('%.4f' % (v / 25.4)) if self.report_inches else ('%.3f' % v) for v in mm)

    def position(self):
        return [steps / self.spm for steps in self.steps]

    def _answer(self, cmd):
        scale = 25.4 if self.units_word == 'G20' else 1.0
        words = {word[0]: word[1:] for word in cmd.split()[1:]}
        if cmd == '?':
            self._send('<Idle|MPos:%s|FS:0,0>' % self.report(self.position()))
        elif cmd == '$$':
            self._send('$13=%d' % self.report_inches, *['$%d=%.3f' % (n, self.spm) for n in (100, 101, 102)], 'ok')
        elif cmd == '$G':
            self._send('[GC:G0 G54 G17 %s G90 G94 M5 M9 T0 F0 S0]' % self.units_word, 'ok')
        elif cmd == '$#':
            self._send('[G54:%s]' % self.report(self.offset), '[G92:%s]' % self.report((0, 0, 0)),
                       '[TLO:%s]' % self.report((0,)), 'ok')
        elif cmd in ('G20', 'G21'):
            self.units_word = cmd
            self._send('ok')
        elif cmd.startswith('G0 '):
            for index, axis in enumerate('XYZ'):
                if axis in words:
                    self.move(index, float(words[axis]) * scale + self.offset[index])
            self._send('ok')
        elif cmd.startswith('G38.2'):
            index = 0 if 'X' in words else 1
            axis = 'XY'[index]
            sign = 1 if float(words[axis]) * scale + self.offset[index] > self.position()[index] else -1
            self.move(index, self.offset[index] + 3.0 * sign)
            contact = self.position()
            self.probe_count += 1
            if self.probe_count == 2:
                contact[1 - index] += self.drift
            self._send('[PRB:%s:1]' % self.report(contact), 'ok')
        else:
            self._send('ok')


def centre_probe(units, spm, report_inches, seed, drift=0.0):
    rnd = random.Random(seed)
    offset = tuple(rnd.randrange(-200 * spm, -10 * spm) / spm for _ in range(3))
    fake = StepProbeGrbl(offset, spm, report_inches, drift)
    for index, work in enumerate((rnd.uniform(-.5, .5), rnd.uniform(-.5, .5), rnd.uniform(-2, -1))):
        fake.move(index, work + offset[index])
    tool = levelling_fake.TestGrblEdgeProbe()._tool(fake, units)
    tool.on_grbl_center_probe()
    levelling_fake.run_worker(tool)
    return tool.edge_probe_result_sig.emit.call_args.args[0]['kind']


@pytest.mark.parametrize('units, spm, report_inches, first_seed', [
    ('IN', 400, False, 1), ('IN', 800, False, 9), ('IN', 1600, False, 16), ('IN', 800, True, 0),
    ('MM', 320, False, 0)])
def test_centre_probe_accepts_a_return_that_was_rounded_to_the_job_units(units, spm, report_inches, first_seed):
    seeds = range(first_seed, first_seed + 6)
    assert [centre_probe(units, spm, report_inches, seed) for seed in seeds] == ['center'] * 6


@pytest.mark.parametrize('units, report_inches', [('IN', False), ('MM', False), ('MM', True)])
def test_centre_probe_refuses_a_contact_off_the_probed_axis(units, report_inches):
    # 2 report steps and the rounding of 4 inch decimals
    drift = 2 * (0.00254 if report_inches else 0.001) + 0.00127
    assert centre_probe(units, 3200, report_inches, 1, drift) == 'failed'


if __name__ == '__main__':
    unittest.main()
