#!/usr/bin/env python
"""
Unit tests for the ToolLevelling methods that apply the probed height map
to a CNCJob's G-code (Task B of the autolevelling feature).

Run: python tests/test_levelling_tool.py
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tempfile
import threading
import re
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, mock_open, patch

from PyQt6 import QtWidgets

_qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

from shapely import Point, Polygon
from shapely.ops import unary_union

from appPlugins.ToolLevelling import ToolLevelling
from appPlugins.ToolLevelling.Levelling import PluginLevelling
from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
from appPlugins.ToolGcodeSender.SenderLevelling import SenderLevelling
from appPlugins.Common.grbl.grbl_client import GrblClient
from appPlugins.Common.levelling_interp import parse_height_map_line
from copy import deepcopy
import math
import random
import pytest
import appPlugins.Common.levelling_core as lc_module
import copy

import appPlugins.ToolLevelling  # noqa: F401
# appPlugins/__init__.py re-exports the class ToolLevelling under the module name,
# so take the module itself from sys.modules
tl_module = sys.modules['appPlugins.ToolLevelling']
import appPlugins.Common.grbl.grbl_client  # noqa: F401
# appPlugins/__init__.py also shadows the package name with the class ToolGcodeSender
sg_module = sys.modules['appPlugins.Common.grbl.grbl_client']
from appPlugins.Common import levelling_interp as li
from appPlugins.Common.grbl import grbl_protocol as gp
import collections
import time
import serial



# every console that a test dock gets stays alive to the end of the session: the garbage collector can run on a
# worker thread, and a Qt widget deleted there corrupts the heap
_LIVE_CONSOLES = []


def _keep_console(holder, widget):
    holder['w'] = widget
    _LIVE_CONSOLES.append(widget)


def make_audit_tool(units='MM', storage=None, heights_valid=False, cls=None):
    tool = (cls or ToolGCodeSender).__new__(cls or ToolGCodeSender)
    tool.app = MagicMock()
    tool.app.decimals = 4
    tool.app.app_units = units
    tool.app.options = {}
    if isinstance(tool, ToolGCodeSender):
        tool.grbl = GrblClient(tool)
        tool.levelling = SenderLevelling(tool)
        tool._session = {}
        tool._key_holds = {}
        tool._sender_keys_down = {}
    else:
        tool.levelling = PluginLevelling(tool)
    tool.app.inform_shell = MagicMock()
    # the dock keeps the console that _console() sets: no new parentless console per call
    holder = {}
    dock = tool.app.ui.grbl_console_dock
    dock.setWidget.side_effect = lambda w: _keep_console(holder, w)
    dock.widget.side_effect = lambda: holder.get('w')
    tool.ui = MagicMock()
    tool.ui.al_toolbar.indexOf.return_value = -1
    tool.ui.plot_probing_pts_cb.get_value.return_value = False
    tool.ui.avoid_exc_combo.currentIndex.return_value = 0
    tool.ui.avoid_exc_combo.count.return_value = 0
    tool.units = units
    tool.decimals = 4
    tool.levelling.al_voronoi_geo_storage = storage if storage is not None else {}
    tool.levelling._al_data_units = units if tool.levelling.al_voronoi_geo_storage else None
    tool.levelling.al_heights_valid = heights_valid
    if isinstance(tool, ToolGCodeSender):
        tool.grbl._grbl_caps = {}
    tool.levelling.old_selection_state = True
    tool.build_al_table_sig = MagicMock()
    tool.apply_autolevel_sig = MagicMock()
    tool.show_probing_geo_sig = MagicMock()
    tool.grbl_port_closed_sig = MagicMock()
    tool.op_changed_sig = MagicMock()
    tool.ecut_tool_change_sig = MagicMock()
    tool.ecut_motion_result_sig = MagicMock()
    tool.ecut_connect_result_sig = MagicMock()
    tool.connect_result_sig = MagicMock()
    tool.capabilities_applied_sig = MagicMock()
    tool.homing_failure_sig = MagicMock()
    tool.machine_reference_sig = MagicMock()
    if isinstance(tool, ToolGCodeSender):
        tool.machine_reference_sig.emit.side_effect = tool._machine_reference_changed
    if isinstance(tool, ToolGCodeSender):
        tool.connect_result_sig.emit.side_effect = tool._on_connect_result
    # publish results at once (in tests the worker runs inline, in the main thread)
    tool.al_result_ready_sig = MagicMock()
    tool.al_result_ready_sig.emit.side_effect = lambda result: tool.levelling._on_al_result_ready(result)
    tool._command_history = MagicMock()   # connect_signals_at_init does not run here
    tool._simulation = None     # read at aboutToQuit where a test connects the signals
    if isinstance(tool, ToolGCodeSender):
        # the idle poll gave a fresh Idle report
        tool.grbl._controller_state = 'Idle'
        tool.grbl._controller_state_time = time.monotonic()
    tool._al_core_signals_connected = False
    tool.console_line_sig = MagicMock()
    tool.job_map_generation = None
    tool.view3d = None
    tool._preview_generation = 0
    tool._probe_start_op = None
    tool.preview_ready_sig = MagicMock()
    if isinstance(tool, ToolGCodeSender):
        tool.preview_ready_sig.emit.side_effect = tool._on_preview_ready
    # the prepared job and the prepared restart are taken at once (the workers run inline in the tests)
    tool.job_prepared_sig = MagicMock()
    tool.restart_prepared_sig = MagicMock()
    if isinstance(tool, ToolGCodeSender):
        tool.job_prepared_sig.emit.side_effect = tool._on_job_prepared
        tool.restart_prepared_sig.emit.side_effect = tool._on_restart_prepared
    tool.probe_finished_sig = MagicMock()
    if isinstance(tool, ToolGCodeSender):
        tool.probe_finished_sig.emit.side_effect = tool._on_probe_finished
    tool.probe_checked_sig = MagicMock()
    if isinstance(tool, ToolGCodeSender):
        tool.probe_checked_sig.emit.side_effect = lambda resume: tool._on_probe_checked(resume)
    tool.stream_progress_sig = MagicMock()
    tool._console_pending = collections.deque(maxlen=5000)
    tool._progress_latest = None
    tool._progress_shown = None
    tool._stream_ui_timer = MagicMock()
    tool.status_report_sig = MagicMock()
    tool.spindle_state_sig = MagicMock()
    tool.stream_ended_sig = MagicMock()
    tool.frame_ready_sig = MagicMock()
    tool.edge_probe_result_sig = MagicMock()
    tool.work_zero_sent_sig = MagicMock()
    if isinstance(tool, ToolGCodeSender):
        tool.edge_probe_result_sig.emit.side_effect = tool._on_edge_probe_result
        tool.work_zero_sent_sig.emit.side_effect = tool._on_work_zero_sent
    return tool


def make_port(lines=None):
    """A MagicMock serial port. readline() returns the items of `lines` in
    order; after the last item it returns b''. reset_input_buffer() does nothing."""
    port = MagicMock()
    port.is_open = True
    port.in_waiting = 0
    queue = list(lines or [])
    port.readline.side_effect = lambda: queue.pop(0) if queue else b''
    return port


class FakeGrbl:
    """A fake GRBL 1.1 controller behind a fake serial port.

    write() answers each line at once. readline() returns the queued answer
    lines. reset_input_buffer() really drops the queued lines.
    A G38.2 move reports the X/Y of the last G0 move and the height from
    `heights`: {(x, y) in command units, rounded to 3 decimals: z in mm}.
    Reports are in mm, or in inches if report_inches is True ($13=1).
    `replies` maps a command prefix to a list of answer lines that replace
    the normal answer, for example {'G38.2': ['ALARM:4']}.
    `fail_probe_at`: the Nth G38.2 answers 'ALARM:4'.
    `read_hook`: called at the start of each readline()."""

    def __init__(self, heights=None, report_inches=False, state='Idle', replies=None,
                 has_report_setting=True, fail_probe_at=None, read_hook=None):
        self.is_open = True
        self.written = []
        self.rx = []
        self.x = 0.0
        self.y = 0.0
        self.z = 0.0
        self.offset = (0.0, 0.0, 0.0)
        self.units_word = 'G21'
        self.heights = heights or {}
        self.report_inches = report_inches
        self.has_report_setting = has_report_setting
        self.state = state
        self.replies = dict(replies or {})
        self.fail_probe_at = fail_probe_at
        self.probe_count = 0
        self.read_hook = read_hook

    def open(self):
        self.is_open = True

    def reset_input_buffer(self):
        self.rx.clear()

    @property
    def in_waiting(self):
        return sum(len(line) for line in self.rx)

    def read(self, size):
        data = b''.join(self.rx)
        self.rx = [data[size:]] if data[size:] else []
        return data[:size]

    def readline(self):
        if self.read_hook is not None:
            self.read_hook()
        return self.rx.pop(0) if self.rx else b''

    def readlines(self):
        lines, self.rx = self.rx, []
        return lines

    def close(self):
        self.is_open = False

    def commands(self):
        """The written lines as text, without the line end."""
        return [data.decode('utf-8', errors='replace').strip() for data in self.written]

    def write(self, data):
        self.written.append(data)
        self._answer(data.decode('utf-8', errors='replace').strip())

    def _send(self, *lines):
        for line in lines:
            self.rx.append(line.encode('utf-8') + b'\r\n')

    def _report(self, value_in_command_units):
        mm = value_in_command_units * (25.4 if self.units_word == 'G20' else 1.0)
        return mm / 25.4 if self.report_inches else mm

    def _answer(self, cmd):
        for prefix, lines in self.replies.items():
            if cmd.startswith(prefix):
                self._send(*lines)
                return
        if cmd == '?':
            machine = tuple(self._report(v + o) for v, o in zip((self.x, self.y, self.z), self.offset))
            coords = ','.join(format(v, '.4f' if self.report_inches else '.3f') for v in machine)
            self._send('<%s|MPos:%s|FS:0,0>' % (self.state, coords))
            return
        if cmd == '\x18':
            self._send("Grbl 1.1h ['$' for help]")
            return
        if cmd in ('!', '~', ''):
            return
        if cmd == '$N':
            self._send('$N0=', '$N1=', 'ok')
            return
        if cmd == '$$':
            if self.has_report_setting:
                self._send('$10=1', '$13=%d' % (1 if self.report_inches else 0), 'ok')
            else:
                self._send('$10=1', 'ok')
            return
        if cmd == '$G':
            self._send('[GC:G0 G54 G17 %s G90 G94 M5 M9 T0 F0 S0]' % self.units_word, 'ok')
            return
        if cmd == '$#':
            self._send('[G54:0.000,0.000,0.000]', '[G92:0.000,0.000,0.000]', '[TLO:0.000]', 'ok')
            return
        if cmd in ('G20', 'G21'):
            self.units_word = cmd
            self._send('ok')
            return
        if cmd.startswith('G0 '):
            for word in cmd.split()[1:]:
                if word[0] == 'X':
                    self.x = float(word[1:])
                elif word[0] == 'Y':
                    self.y = float(word[1:])
                elif word[0] == 'Z':
                    self.z = float(word[1:])
            self._send('ok')
            return
        if cmd.startswith('G38.2'):
            self.probe_count += 1
            if self.fail_probe_at == self.probe_count:
                self._send('ALARM:4')
                return
            z_mm = self.heights.get((round(self.x, 3), round(self.y, 3)), 0.0)
            self.z = z_mm / 25.4 if self.units_word == 'G20' else z_mm
            machine = tuple(self._report(v + o) for v, o in zip((self.x, self.y, self.z), self.offset))
            self._send('[PRB:%.4f,%.4f,%.4f:1]' % machine, 'ok')
            return
        self._send('ok')


class AxisFakeGrbl(FakeGrbl):
    """A FakeGrbl that reports a directional G38.2 contact on X or Y.

    `edges` maps 'xplus', 'xminus', 'yplus' or 'yminus' to the contact coordinate in
    command units; without an entry the commanded target is the contact.
    `machine_offset` is added to the PRB machine coordinates. The reported position
    is in the controller report units ($13).
    """

    def __init__(self, edges=None, machine_offset=(0.0, 0.0, 0.0), no_contact_at=None, **kwargs):
        super().__init__(**kwargs)
        self.edges = dict(edges or {})
        self.machine_offset = machine_offset
        self.no_contact_at = no_contact_at

    def _answer(self, cmd):
        words = {word[0]: word[1:] for word in cmd.split()[1:] if word and word[0] in 'XYF'}
        if cmd.startswith('G38.2') and ('X' in words or 'Y' in words):
            axis = 'x' if 'X' in words else 'y'
            target = float(words[axis.upper()])
            current = self.x if axis == 'x' else self.y
            direction = axis + ('plus' if target >= current else 'minus')
            contact = self.edges.get(direction, target)
            if axis == 'x':
                self.x = contact
            else:
                self.y = contact
            z_mm = self.heights.get((round(self.x, 3), round(self.y, 3)), 0.0)
            z = z_mm / 25.4 if self.report_inches else z_mm
            mx, my, mz = self.machine_offset
            self.probe_count += 1
            if self.fail_probe_at == self.probe_count:
                self._send('ALARM:4')
                return
            hit = 0 if self.no_contact_at == self.probe_count else 1
            self._send('[PRB:%.4f,%.4f,%.4f:%d]' % (
                self._report(self.x + mx), self._report(self.y + my), z + mz, hit), 'ok')
            return
        super()._answer(cmd)


class MovingAxisFakeGrbl(AxisFakeGrbl):
    """AxisFakeGrbl that reports its current work position in the status report."""

    def _answer(self, cmd):
        if cmd == '?':
            self._send('<Idle|MPos:%.4f,%.4f,%.4f|FS:0,0>' % (
                self._report(self.x), self._report(self.y), self._report(self.z)))
            return
        super()._answer(cmd)


class OffsetAxisFakeGrbl(AxisFakeGrbl):
    """AxisFakeGrbl with a nonzero active work offset, in command units."""

    def __init__(self, offset=(0.0, 0.0, 0.0), **kwargs):
        kwargs.setdefault('machine_offset', offset)
        super().__init__(**kwargs)
        self.offset = offset

    def _answer(self, cmd):
        if cmd == '$#':
            self._send('[G54:%.4f,%.4f,%.4f]' % tuple(self._report(value) for value in self.offset),
                       '[G92:0,0,0]', '[TLO:0]', 'ok')
            return
        super()._answer(cmd)


class ModalFakeGrbl(AxisFakeGrbl):
    """AxisFakeGrbl that tracks the distance/feed modes and can refuse 1 command."""

    def __init__(self, distance='G90', feed='G94', fail_on=None, **kwargs):
        super().__init__(**kwargs)
        self.distance = distance
        self.feed = feed
        self.fail_on = fail_on

    def _answer(self, cmd):
        if cmd == '$G':
            self._send('[GC:G0 G54 G17 %s %s %s M5]' % (self.units_word, self.distance, self.feed), 'ok')
            return
        if cmd in ('G90', 'G91'):
            self.distance = cmd
            self._send('ok')
            return
        if cmd in ('G93', 'G94'):
            self.feed = cmd
            self._send('ok')
            return
        if cmd == self.fail_on:
            self._send('error:9')
            return
        super()._answer(cmd)


def emitted(tool):
    """All texts sent to app.inform.emit, as 1 list."""
    return [c.args[0] for c in tool.app.inform.emit.call_args_list if c.args]


def run_worker(tool, index=-1):
    """Run the worker function of the app.worker_task.emit() call `index` (inline)."""
    tool.app.worker_task.emit.call_args_list[index].args[0]['fcn']()


def run_set_tool_ui(storage, heights_valid, loaded_obj=None, plot_points=False, owner=None,
                    real_radios=False, global_method='v'):
    """Run the real set_tool_ui() with a mocked UI. `owner` is (name, obj) or None."""
    tool = ToolLevelling.__new__(ToolLevelling)
    if real_radios:
        QtWidgets.QWidget.__init__(tool)
    tool.app = MagicMock()
    tool.app.app_units = 'MM'
    tool.app.options = {
        'global_app_level': 'a',
        'tools_al_plot_points': plot_points,
        'tools_al_avoid_exc_holes': False,
        'tools_al_method': global_method,
        'tools_al_mode': 'manual',
    }
    tool.levelling = PluginLevelling(tool)
    tool.app.collection.get_active.return_value = None
    tool.app.collection.get_by_name.return_value = loaded_obj
    tool.layout = MagicMock()
    tool.levelling.al_voronoi_geo_storage = storage
    tool.levelling.al_heights_valid = heights_valid
    tool.probing_gcode = MagicMock(return_value='')
    tool.clear_ui = MagicMock()
    tool.connect_signals_at_init = MagicMock()
    tool.to_form = MagicMock()
    tool.on_controller_change_alter_ui = MagicMock()
    tool.levelling.change_level = MagicMock()
    tool.levelling.build_tool_ui = MagicMock()
    tool.levelling.build_al_table = MagicMock()
    tool.levelling.show_probing_geo = MagicMock()
    tool.levelling.on_avoid_exc_holes = MagicMock()
    if owner is not None:
        tool.levelling._al_target_name, tool.levelling._al_target_obj = owner
    ui = MagicMock()
    if real_radios:
        from appGUI.GUIElements import RadioSet
        ui.al_mode_radio = RadioSet([{'label': v, 'value': v} for v in ('grid', 'manual')])
        ui.al_method_radio = RadioSet([{'label': v, 'value': v} for v in ('v', 'b')])
        tool.radio_events = MagicMock()
        ui.al_mode_radio.activated_custom.connect(tool.radio_events)
        ui.al_method_radio.activated_custom.connect(tool.radio_events)
        tool._al_core_signals_connected = True
        del tool.connect_signals_at_init
        del tool.to_form
    ui.plot_probing_pts_cb.get_value.return_value = plot_points
    ui.object_combo.get_value.return_value = loaded_obj.obj_options['name'] if loaded_obj is not None else ''
    with patch('appPlugins.ToolLevelling.LevelUI', return_value=ui), \
            patch('appPlugins.Common.levelling_core.ShapeCollection'):
        tool.set_tool_ui()
    return tool


def plane(x, y):
    return 0.01 * x - 0.02 * y + 0.1


def make_tool(units='MM', storage=None, heights_valid=True, cls=None):
    tool = (cls or ToolLevelling).__new__(cls or ToolLevelling)
    tool.app = MagicMock()
    tool.app.decimals = 4
    tool.app.inform = MagicMock()
    tool.app.log = MagicMock()
    tool.app.proc_container = MagicMock()
    tool.app.app_units = units
    tool.app.options = {}       # no active machine profile
    if isinstance(tool, ToolGCodeSender):
        tool.grbl = GrblClient(tool)
        tool.levelling = SenderLevelling(tool)
        tool._session = {}
        tool._sender_keys_down = {}
    else:
        tool.levelling = PluginLevelling(tool)
    tool.ui = MagicMock()
    tool.ui.plot_probing_pts_cb.get_value.return_value = False
    tool.units = units
    tool.levelling.al_voronoi_geo_storage = storage if storage is not None else {}
    tool.levelling._al_data_units = units if tool.levelling.al_voronoi_geo_storage else None
    tool.levelling.al_heights_valid = heights_valid
    tool.build_al_table_sig = MagicMock()
    tool.apply_autolevel_sig = MagicMock()
    tool.show_probing_geo_sig = MagicMock()
    tool.app.collection = MagicMock()
    tool.app.app_obj = MagicMock()
    tool.app.worker_task = MagicMock()
    # publish results at once (the worker runs inline in these tests)
    tool.al_result_ready_sig = MagicMock()
    tool.al_result_ready_sig.emit.side_effect = lambda result: tool.levelling._on_al_result_ready(result)
    tool.console_line_sig = MagicMock()
    tool.job_map_generation = None
    tool.view3d = None
    tool.stream_progress_sig = MagicMock()
    tool.status_report_sig = MagicMock()
    tool.spindle_state_sig = MagicMock()
    tool.stream_ended_sig = MagicMock()
    return tool


def fake_job(**values):
    """A SimpleNamespace CNCJob with the attributes that CNCjob and CNCJobObject set on every job."""
    job = dict(kind='cncjob', obj_options={'name': 'job'}, units='MM', coords_decimals=4, z_move=2.0, source_file='',
               tools={}, exc_tools={}, is_segmented_gcode=False, gcode_imported=False, gcode_encoding='utf-8',
               gcode_flow_blocked=lambda action: None, pp_geometry_name='default', pp_excellon_name='default',
               pp_solderpaste_name=None, seg_x=0.0, seg_y=0.0)
    job.update(values)
    return SimpleNamespace(**job)


def make_tool_target(tools_gcode_by_key, **overrides):
    """A minimal SimpleNamespace target for autolevell_gcode() (the
    per-tool API): tools_gcode_by_key maps tooluid -> raw gcode text."""
    kwargs = dict(
        is_segmented_gcode=True,
        coords_decimals=4,
        units='MM',
        tools={
            key: {'gcode': text, 'data': {}}
            for key, text in tools_gcode_by_key.items()
        },
    )
    kwargs.update(overrides)
    return fake_job(**kwargs)


def make_storage_grid(xs, ys):
    storage = {}
    idx = 0
    for x in xs:
        for y in ys:
            storage[idx] = {
                'point': Point(x, y),
                'geo': None,
                'height': plane(x, y),
            }
            idx += 1
    return storage


class TestHeightMapCoverage(unittest.TestCase):
    @staticmethod
    def warnings(tool):
        return [call.args[0] for call in tool.app.inform.emit.call_args_list
                if 'outside the measured height map' in call.args[0]]

    def test_bilinear_warns_once_across_tools_without_changing_clamped_values(self):
        tool = make_tool(storage=make_storage_grid([0, 10], [0, 10]))
        target = make_tool_target({1: 'G21 G90\nG0 X10 Y0 Z2\nG1 X20 Y0 Z-1\n',
                                   2: 'G1 X30 Y0\nG1 X40 Y0\n'}, level_segment=100.0)
        result = tool.levelling.autolevell_gcode(target, 'b')
        self.assertIn('Z-0.8000', result[1])
        self.assertEqual(result[2], 'G1 X30 Y0 Z-0.8000\nG1 X40 Y0 Z-0.8000\n')
        warnings = self.warnings(tool)
        self.assertEqual(len(warnings), 1)
        self.assertIn(': 3.', warnings[0])
        self.assertIn('reprobe', warnings[0])


class TestConcurrentLevelling(unittest.TestCase):
    def test_two_calls_at_once_each_use_their_own_map(self):
        tool = make_tool()
        heights = {'A': 0.1, 'B': 0.5}
        snapshots = {name: (((0.0, 0.0, h), (10.0, 0.0, h), (0.0, 10.0, h), (10.0, 10.0, h)), 'MM', 1e-3)
                     for name, h in heights.items()}
        first_inside = threading.Event()
        second_inside = threading.Event()
        real_prepare = tool.levelling._al_prepare_interp
        calls = []

        def prepare(target, method, snapshot=None):
            calls.append(snapshot)
            ok = real_prepare(target, method, snapshot=snapshot)
            if len(calls) == 1:
                first_inside.set()
                # the other call gets its chance to replace the state of this one
                second_inside.wait(0.3)
            else:
                second_inside.set()
            return ok
        tool.levelling._al_prepare_interp = prepare
        results = {}

        def run(name):
            target = make_tool_target({1: 'G21 G90\nG0 X5 Y5 Z2\nG1 X5 Y5 Z-1\n'})
            results[name] = tool.levelling.autolevell_gcode(target, 'b', snapshot=snapshots[name])

        first = threading.Thread(target=run, args=('A',))
        first.start()
        self.assertTrue(first_inside.wait(10))
        second = threading.Thread(target=run, args=('B',))
        second.start()
        first.join()
        second.join()
        for name, height in heights.items():
            self.assertIn('Z%.4f' % (-1 + height), results[name][1], name)


class TestFiniteLevellingInput(unittest.TestCase):
    def test_non_finite_height_map_rows_are_invalid(self):
        for row in ('0.0,0.0,nan', '0.0,0.0,inf', '0.0,0.0,-inf'):
            with self.subTest(row=row):
                self.assertIsNone(parse_height_map_line(row))


GCODE_SAMPLE = (
    "G21\n"
    "G90\n"
    "G0 Z2.0000\n"
    "G0 X0.0000 Y0.0000\n"
    "G1 Z-0.1000 F100\n"
    "G1 X10.0000 Y5.0000\n"
    "G1 X20.0000 Y10.0000\n"
    "G0 Z2.0000\n"
)


class TestAutolevellGcodeBilinear(unittest.TestCase):
    def setUp(self):
        self.storage = make_storage_grid([0, 10, 20], [0, 5, 10])
        self.tool = make_tool(storage=self.storage)
        # level_segment: the moves of this job count as split; these tests check the Z of each line
        self.target = make_tool_target({1: GCODE_SAMPLE}, level_segment=100.0)

    def test_g1_lines_get_height_compensated(self):
        result = self.tool.levelling.autolevell_gcode(self.target, 'b')
        self.assertIsNotNone(result)
        lines = result[1].splitlines()

        # G0 lines are untouched
        self.assertEqual(lines[2], "G0 Z2.0000")
        self.assertEqual(lines[3], "G0 X0.0000 Y0.0000")

        # first G1: Z-0.1 at (0, 0)
        expected_z0 = -0.1 + plane(0.0, 0.0)
        self.assertEqual(lines[4], "G1 Z{0:.4f} F100".format(expected_z0))

        # second G1: modal Z carried from -0.1, moved to (10, 5)
        expected_z1 = -0.1 + plane(10.0, 5.0)
        self.assertEqual(lines[5], "G1 X10.0000 Y5.0000 Z{0:.4f}".format(expected_z1))

        # third G1: (20, 10)
        expected_z2 = -0.1 + plane(20.0, 10.0)
        self.assertEqual(lines[6], "G1 X20.0000 Y10.0000 Z{0:.4f}".format(expected_z2))


class TestAutolevellGcodeErrors(unittest.TestCase):
    def setUp(self):
        self.storage = make_storage_grid([0, 10], [0, 10])

    def test_not_segmented_returns_none_and_errors(self):
        tool = make_tool(storage=self.storage)
        target = make_tool_target({1: "G1 X0 Y0 Z0\n"}, is_segmented_gcode=False)
        result = tool.levelling.autolevell_gcode(target, 'b')
        self.assertIsNone(result)
        tool.app.inform.emit.assert_called()
        self.assertIn('[ERROR_NOTCL]', tool.app.inform.emit.call_args.args[0])


    def test_heights_not_valid_returns_none(self):
        # storage has entries (with placeholder 'height': 0.0, as created
        # when probe points are added) but they were never actually probed
        tool = make_tool(storage=self.storage, heights_valid=False)
        target = make_tool_target({1: "G1 X0 Y0 Z0\n"})
        result = tool.levelling.autolevell_gcode(target, 'b')
        self.assertIsNone(result)
        self.assertIn('[ERROR_NOTCL]', tool.app.inform.emit.call_args.args[0])


class TestHeightmapSave(unittest.TestCase):
    def _save(self, storage, heights_valid=True):
        tool = make_tool(storage=storage, heights_valid=heights_valid, cls=ToolGCodeSender)
        tool.grbl.grbl_probe_result = 'ok\n[PRB:raw protocol]\n'
        tool.app.options = {'cncjob_line_ending': False}
        tool.app.get_last_save_folder.return_value = 'C:/tmp'
        output_file = mock_open()
        with patch(
                'appPlugins.ToolLevelling.FCFileSaveDialog.get_saved_filename',
                return_value=('C:/tmp/map.txt', '')
        ) as dialog, patch('builtins.open', output_file):
            tool.levelling.on_grbl_heightmap_save()
        return tool, dialog, output_file

    def test_saves_normalized_rows_in_storage_order(self):
        storage = {
            'first': {'point': Point(1.0, 2.0), 'height': -0.1},
            'second': {'point': Point(3.5, 4.25), 'height': 0.2},
        }
        _, _, output_file = self._save(storage)
        written = ''.join(call.args[0] for call in output_file().write.call_args_list)
        self.assertEqual(written, '(MP:HEIGHTMAP hash=none units=mm)\n1.0,2.0,-0.1\n3.5,4.25,0.2\n')
        self.assertNotIn('[PRB:', written)
        self.assertNotIn('ok', written)

        # an inch project refuses this mm map; a mm project reads it
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'map.txt')
            with open(path, 'w') as f:
                f.write(written)
            for units, accepted in (('IN', False), ('MM', True)):
                tool = make_tool(storage={}, heights_valid=False)
                tool.app.app_units = units
                tool.levelling.import_height_map(path)
                self.assertEqual(tool.levelling.al_heights_valid, accepted, units)
                self.assertIsNone(tool.levelling.al_map_calibration)


class TestLevelledStart(unittest.TestCase):
    def prepare(self, source, height, file_units='MM'):
        from appPlugins.ToolGcodeSender import SenderGen

        tool = make_tool(storage=make_storage_grid([0, 5, 10], [0, 5]))
        points = [(x, y, height(x)) for x in (0, 5, 10) for y in (0, 5)]
        target = fake_job(gcode_imported=True, obj_options={'gcode_units': file_units})
        level = SenderGen._LevelInput('b', (points, 'MM', 1e-6), 1.0, live_modes=('G17', 'G0'))
        inputs = SenderGen._StartInputs(None, target, source, False, True, 'split', 1.0, 'MM', 4,
                                       None, 100, 1, 1, level=level)
        return SenderGen.prepare_levelled_job(inputs, None, tool.levelling.autolevell_gcode, lambda lines: None)

    def test_deleted_inches_do_not_scale_metric_compensation(self):
        moves = 'G90 G54 G94\nG0 X0 Y0 Z2\nG1 Z-0.1 F10'
        deleted = self.prepare('/G20\n' + moves, lambda x: 0.254, 'IN')
        self.assertFalse(deleted.lines)
        metric = self.prepare('G21\n' + moves, lambda x: 0.254, 'IN')
        self.assertIn('Z0.154', '\n'.join(metric.lines))

    def test_first_diagonal_rapid_lifts_before_traversing(self):
        source = 'G21 G90\nG0 X20 Y0 Z2 F100\nG1 Z-0.1'
        result = self.prepare(source, lambda x: 1.0)
        self.assertEqual(result.lines[1:3], ['G0 Z2', 'G0 X20 Y0 Z2 F100'])
        self.assertIn('Z0.9000', result.lines[-1])

    def test_unsafe_moves_are_not_streamed(self):
        for moves in ('G0 Z0.1\nG1 X10 Y5 Z-0.1 F100',
                      'G0 X0 Y5 Z2\nG1 Z-0.1 F100\nG4 P0.1 X10',
                      'G0 X0 Y5 Z2\nG0 Z0.5\nG0 X10\nG1 Z-0.1 F100'):
            with self.subTest(moves=moves):
                result = self.prepare('G21 G90 G54 G94\n' + moves, lambda x: 0.8 if x == 5 else 0)
                self.assertFalse(result.lines)


class TestImportHeightMap(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def _write(self, name, content):
        path = os.path.join(self.tmpdir.name, name)
        with open(path, 'w') as f:
            f.write(content)
        return path


    def test_bad_map_header_or_missing_height_invalidates_the_file(self):
        for bad in ('(MP:HEIGHTMAP hash=none units=inch', '0,0,,-8,0,0', 'bad,10,1.5',
                    '10 20', '(MP: PROBE hash=abc units=inch frame=G54)',
                    '(MP: HEIGHTMAP hash=none units=inch)',
                    '(MP:HEIGHTMAP hash=none units=mm)\n(MP : HEIGHTMAP hash=none units=inch)'):
            with self.subTest(bad=bad):
                tool = make_tool(storage={}, heights_valid=False)
                tool.levelling.import_height_map(self._write('map.txt', bad + '\n10,0,0\n'))
                self.assertFalse(tool.levelling.al_heights_valid)

    def test_mach3_comma_format_empty_storage_creates_points(self):
        path = self._write('mach3.txt', "; probe,1,2\nX,Y,Z\n0.0,0.0,-0.010\n10.0,0.0,-0.020\n")
        tool = make_tool(storage={}, heights_valid=False)
        tool.levelling.import_height_map(path)

        self.assertTrue(tool.levelling.al_heights_valid)
        self.assertEqual(len(tool.levelling.al_voronoi_geo_storage), 2)
        self.assertAlmostEqual(tool.levelling.al_voronoi_geo_storage[1]['point'].x, 0.0)
        self.assertAlmostEqual(tool.levelling.al_voronoi_geo_storage[1]['height'], -0.010)
        self.assertAlmostEqual(tool.levelling.al_voronoi_geo_storage[2]['point'].x, 10.0)
        tool.build_al_table_sig.emit.assert_called_once()
        tool.apply_autolevel_sig.emit.assert_not_called()


    def test_storage_point_without_matching_row_errors_and_does_not_apply(self):
        storage = {
            'a': {'point': Point(0.0, 0.0), 'geo': None, 'height': None},
            'b': {'point': Point(10.0, 0.0), 'geo': None, 'height': None},
        }
        # only 1 row: point 'b' has no match
        path = self._write('missing.txt', "0.0,0.0,-0.01\n")
        tool = make_tool(storage=storage, heights_valid=False)
        tool.levelling.import_height_map(path)

        self.assertFalse(tool.levelling.al_heights_valid)
        tool.apply_autolevel_sig.emit.assert_not_called()
        error_calls = [
            c for c in tool.app.inform.emit.call_args_list
            if '[ERROR_NOTCL]' in c.args[0]
        ]
        self.assertTrue(error_calls)

    def test_a_file_that_contradicts_itself_is_refused_and_equal_rows_are_merged(self):
        two_headers = ('(MP:HEIGHTMAP hash=none units=mm)\n0,0,0\n'
                       '(MP:HEIGHTMAP hash=none units=inch)\n10,0,0.2\n')
        for text, named, count in (('0,0,0\n10,0,0\n10.004,0,-5\n', 'Lines 2 and 3', 0),
                                   (two_headers, 'headers', 0),
                                   ('0,0,0\n0.1,0,1\n0,0,0.000\n', None, 2)):
            with self.subTest(text=text):
                tool = make_tool(storage={}, heights_valid=False)
                tool.levelling.import_height_map(self._write('rows.txt', text))

                self.assertEqual(len(tool.levelling.al_voronoi_geo_storage), count)
                if named:
                    errors = [c.args[0] for c in tool.app.inform.emit.call_args_list if 'ERROR' in c.args[0]]
                    self.assertTrue([e for e in errors if named in e], errors)


SHEAR = ((1.0, 0.01), (0.0, 1.0))


def calibrated_options(folder, enabled=True, matrix=SHEAR):
    """Save the machine profile 'Cal' (a shear correction) in `folder`; the app options that make it active."""
    from appCommon.machine_profile.profile import MachineProfile, save_profile
    save_profile(MachineProfile(name='Cal', bed_x=300.0, bed_y=300.0, z_travel=40.0, work_offset=(0.0, 0.0, -20.0),
                                calibration={'matrix': [list(row) for row in matrix], 'enabled': enabled}), folder)
    return {'global_machine_profile': 'Cal', 'global_machine_profiles_folder': folder,
            'cncjob_line_ending': False}


class TestProbeRoundTripThroughTheCorrection(unittest.TestCase):
    """The probing program carries the points at C(p); the probe log is mapped back with C^-1 before it is matched."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.options = calibrated_options(self.tmpdir.name)
        from appCommon.machine_profile.facts import active_profile_of
        from appCommon.machine_profile.output import calibration_hash, map_point
        self.profile = active_profile_of(SimpleNamespace(options=self.options, data_path=''))
        self.hash = calibration_hash(self.profile)
        self.map_point = lambda x, y: map_point(self.profile, x, y)
        self.grid = [(x, y) for x in (0.0, 5.0, 10.0) for y in (0.0, 5.0, 10.0)]

    def _log(self, rows, header=None):
        path = os.path.join(self.tmpdir.name, 'probe.txt')
        header = '(MP:PROBE hash=%s units=mm frame=G54)\n' % self.hash if header is None else header
        with open(path, 'w') as f:
            f.write(header)
            for x, y, z in rows:
                f.write('%.4f,%.4f,%.4f\n' % (x, y, z))
        return path

    def _mapped_rows(self, skip=()):
        rows = [(self.map_point(x, y) + (plane(x, y),)) for x, y in self.grid if (x, y) not in skip]
        return list(reversed(rows))        # a log is not written in the order of the grid

    def _tool(self, cls=None, options=None):
        tool = make_tool(storage=make_storage_grid([0.0, 5.0, 10.0], [0.0, 5.0, 10.0]), heights_valid=False, cls=cls)
        tool.app.options = self.options if options is None else options
        tool.app.data_path = ''
        for value in tool.levelling.al_voronoi_geo_storage.values():
            value['height'] = 0.0
        return tool

    def _errors(self, tool):
        return [call.args[0] for call in tool.app.inform.emit.call_args_list if '[ERROR_NOTCL]' in call.args[0]]

    def test_each_row_maps_back_to_its_grid_point_and_the_map_keeps_the_calibration(self):
        tool = self._tool(cls=ToolGCodeSender)
        tool.levelling.import_height_map(self._log(self._mapped_rows()))
        self.assertTrue(tool.levelling.al_heights_valid, self._errors(tool))
        for value in tool.levelling.al_voronoi_geo_storage.values():
            self.assertAlmostEqual(value['height'], plane(value['point'].x, value['point'].y), places=4)
        self.assertEqual(tool._al_map_calibration, self.hash)

    def test_a_row_that_matches_no_grid_point_is_refused_and_named(self):
        tool = self._tool()
        rows = self._mapped_rows()
        rows[2] = (500.0, 500.0, 0.1)
        tool.levelling.import_height_map(self._log(rows))
        self.assertFalse(tool.levelling.al_heights_valid)
        self.assertTrue([e for e in self._errors(tool) if 'line 4' in e], self._errors(tool))

    def test_two_rows_for_one_grid_point_are_refused_and_named(self):
        tool = self._tool()
        rows = self._mapped_rows()
        rows.append(rows[0])
        tool.levelling.import_height_map(self._log(rows))
        self.assertFalse(tool.levelling.al_heights_valid)
        self.assertTrue([e for e in self._errors(tool) if 'lines 2 and 11' in e], self._errors(tool))

    def test_a_log_without_the_header_is_refused_with_the_correction_on(self):
        tool = self._tool()
        tool.levelling.import_height_map(self._log(self._mapped_rows(), header=''))
        self.assertFalse(tool.levelling.al_heights_valid)
        self.assertTrue([e for e in self._errors(tool) if 'MP:PROBE' in e], self._errors(tool))

    def test_a_log_of_another_calibration_or_other_units_is_refused(self):
        for header in ('(MP:PROBE hash=000000000000 units=mm frame=G54)\n',
                       '(MP:PROBE hash=%s units=inch frame=G54)\n' % self.hash):
            with self.subTest(header=header):
                tool = self._tool()
                tool.levelling.import_height_map(self._log(self._mapped_rows(), header=header))
                self.assertFalse(tool.levelling.al_heights_valid)
                self.assertTrue(self._errors(tool))

    def test_a_log_without_the_header_is_read_as_before_when_the_correction_is_off(self):
        tool = self._tool(options=calibrated_options(self.tmpdir.name, enabled=False))
        rows = [(x, y, plane(x, y)) for x, y in self.grid]
        tool.levelling.import_height_map(self._log(rows, header=''))
        self.assertTrue(tool.levelling.al_heights_valid, self._errors(tool))

    def test_a_saved_height_map_is_imported_again_under_the_same_calibration_only(self):
        tool = self._tool()
        tool.levelling.import_height_map(self._log(self._mapped_rows()))
        saved = os.path.join(self.tmpdir.name, 'map.txt')
        with patch('appPlugins.Common.levelling_core.FCFileSaveDialog.get_saved_filename',
                   return_value=(saved, '')):
            tool.levelling.on_grbl_heightmap_save()

        changed = os.path.join(self.tmpdir.name, 'changed')
        os.mkdir(changed)
        for options, accepted in ((self.options, True),
                                  (calibrated_options(changed, matrix=((1.0, 0.02), (0.0, 1.0))), False)):
            with self.subTest(accepted=accepted):
                other = self._tool(options=options)
                other.levelling.import_height_map(saved)
                self.assertEqual(other.levelling.al_heights_valid, accepted, self._errors(other))
                if accepted:
                    for value in other.levelling.al_voronoi_geo_storage.values():
                        self.assertAlmostEqual(value['height'], plane(value['point'].x, value['point'].y), places=4)

    def test_an_ambiguous_row_is_refused(self):
        from appPlugins.Common.levelling_interp import match_probe_rows
        points = {'a': (0.0, 0.0), 'b': (10.0, 0.0)}
        heights, errors = match_probe_rows(points, [(3, 5.0, 0.0, 0.1)], 6.0)
        self.assertEqual(heights, {})
        self.assertTrue(errors and 'line 3' in errors[0] and 'more than one' in errors[0])
        heights, errors = match_probe_rows(points, [(3, 0.1, 0.0, 0.1), (4, 10.0, 0.1, 0.2)], 1.0)
        self.assertEqual((heights, errors), ({'a': 0.1, 'b': 0.2}, []))

    def test_save_probing_gcode_writes_the_mapped_points_with_the_header(self):
        from unittest.mock import mock_open
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                tool = gcode_tool('MACH3')
                tool.app.options = calibrated_options(self.tmpdir.name, enabled=enabled)
                tool.app.data_path = ''
                tool.units = 'MM'
                tool.levelling.al_voronoi_geo_storage = {1: {'point': Point(5.0, 5.0), 'geo': None, 'height': 0.0}}
                text = tool.probing_gcode(storage=tool.levelling.al_voronoi_geo_storage)
                self.assertEqual('(MP:PROBE hash=%s units=mm frame=G54)' % self.hash in text, enabled)
                self.assertEqual('X5.05Y5.0' in text, enabled)
                self.assertEqual('X5.0Y5.0' in text, not enabled)
                tool.levelling.probing_gcode_text = text
                output = mock_open()
                with patch('appPlugins.ToolLevelling.FCFileSaveDialog.get_saved_filename',
                           return_value=('C:/tmp/probe.nc', '')), \
                        patch('appPlugins.ToolLevelling.Levelling.open', output, create=True):
                    # only the writer of the plugin is mocked: the profile gate reads the real profile file
                    tool.app.get_last_save_folder.return_value = 'C:/tmp'
                    self.assertNotEqual(tool.on_save_probing_gcode(), 'fail')
                written = ''.join(call.args[0] for call in output().write.call_args_list)
                self.assertEqual(written, text)


class FakeNewCNCJob:
    """Minimal stand-in for a newly created CNCJobObject, enough for
    apply_autolevel()'s obj_init callback to run against."""

    def __init__(self):
        self.obj_options = {}
        self.tools = {}
        self.units = None
        self.used_tools = None
        self.gc_start = None
        self.prepend_snippet = None
        self.append_snippet = None
        self.is_segmented_gcode = None
        self.gcode = ''
        self.gcode_parsed = None
        self.geometry_created = False
        self.solid_geometry = None
        self.pp_geometry_name = None
        self.pp_excellon_name = None
        self.pp_solderpaste_name = None
        self.exc_tools = None

    def gcode_parse(self, tool_data=None):
        return list(self.gcode.splitlines())

    def create_geometry(self):
        # mirrors camlib.CNCjob.create_geometry(): builds solid_geometry
        # from self.gcode_parsed (must already hold every tool's geometry,
        # not just the last tool processed)
        self.geometry_created = True
        self.solid_geometry = list(self.gcode_parsed) if self.gcode_parsed else []


def make_apply_target(tools_gcode_by_key):
    return fake_job(
        kind='cncjob',
        obj_options={'name': 'job1', 'type': 'Geometry'},
        units='MM',
        used_tools=list(tools_gcode_by_key.keys()),
        gc_start='G21\nG90\n',
        prepend_snippet='',
        append_snippet='',
        is_segmented_gcode=True,
        coords_decimals=4,
        fr_decimals=2,
        text_pp_name=None,
        units_decimals={'MM': None, 'IN': None},
        tools={
            key: {'gcode': text, 'gcode_parsed': [], 'data': {}, 'tooldia': 1.0}
            for key, text in tools_gcode_by_key.items()
        },
    )


class TestApplyAutolevel(unittest.TestCase):
    def setUp(self):
        self.storage = make_storage_grid([0, 10, 20], [0, 5, 10])

    def _set_owner(self, tool, target):
        tool.levelling._al_target_name = target.obj_options['name']
        tool.levelling._al_target_obj = target
        tool.levelling._al_data_units = target.units.upper()
        tool.app.collection.get_by_name.return_value = target


    def test_units_mismatch_against_fresh_app_units_errors_and_creates_nothing(self):
        # target and self.units (stale) both say 'MM', but the app's *current*
        # units are 'IN'; AppObject.new_object() converts the new object's
        # units right after obj_init() runs (and CNCJobObject.convert_units()
        # does not scale G-code), so validating against a stale self.units
        # would let a units-mismatched height map through silently
        target = make_apply_target({1: "G1 X0 Y0 Z-0.1\n"})
        target.units = 'MM'
        tool = make_tool(units='MM', storage=self.storage)
        self._set_owner(tool, target)
        tool.app.app_units = 'IN'
        tool.app.collection.get_by_name.return_value = target
        tool.ui.al_method_radio.get_value.return_value = 'b'

        tool.apply_autolevel()
        tool.app.worker_task.emit.assert_not_called()

        tool.app.app_obj.new_object.assert_not_called()
        self.assertTrue(any('[ERROR_NOTCL]' in c.args[0] for c in tool.app.inform.emit.call_args_list))
        self.assertFalse(tool.levelling._al_apply_running)

    def _run_worker(self, tool, target, new_obj_factory=FakeNewCNCJob):
        """Trigger apply_autolevel(), capture the emitted worker_task, run
        it synchronously against a fake new object, and return that
        object (or None if new_object was never called)."""
        self._set_owner(tool, target)
        tool.ui.al_method_radio.get_value.return_value = 'b'

        captured = {}

        def fake_new_object(kind, name, obj_init, *args, **kwargs):
            captured['kind'] = kind
            captured['name'] = name
            new_obj = new_obj_factory()
            if obj_init(new_obj, tool.app) == 'fail':
                return 'fail'
            captured['new_obj'] = new_obj
            return 'success'

        tool.app.app_obj.new_object.side_effect = fake_new_object

        tool.apply_autolevel()
        self.assertTrue(tool.levelling._al_apply_running)

        worker_dict = tool.app.worker_task.emit.call_args.args[0]
        worker_dict['fcn']()

        return captured


    def test_apply_against_real_cncjob_preserves_all_tools_geometry(self):

        target = make_apply_target({
            1: 'G21\nG90\nG0 X0 Y0 Z2\nG1 Z-0.1\nG1 X5 Y0\n',
            2: 'G1 X10 Y0\n',
        })
        tool = make_tool(storage=self.storage)
        captured = self._run_worker(tool, target, new_obj_factory=make_real_cncjob)
        obj = captured['new_obj']

        self.assertNotEqual(obj.tools[1]['gcode'], target.tools[1]['gcode'])
        self.assertIn('Z0.1000', obj.tools[2]['gcode'])
        self.assertTrue(obj.tools[1]['gcode_parsed'])
        self.assertTrue(obj.tools[2]['gcode_parsed'])
        self.assertEqual(len(obj.gcode_parsed), sum(
            len(value['gcode_parsed']) for value in obj.tools.values()))
        self.assertTrue(obj.solid_geometry)
        self.assertEqual(obj.used_tools, target.used_tools)


    def test_apply_stops_for_unsupported_preprocessor(self):
        target = make_apply_target({1: "G1 X0 Y0 Z-0.1\n"})
        target.pp_geometry_name = 'Roland_test'
        tool = make_tool(storage=self.storage)
        self._set_owner(tool, target)
        tool.ui.al_method_radio.get_value.return_value = 'b'

        tool.apply_autolevel()
        tool.app.worker_task.emit.assert_not_called()

        tool.app.app_obj.new_object.assert_not_called()
        self.assertFalse(tool.levelling._al_apply_running)


class TestApplyInputFreshness(unittest.TestCase):
    def setUp(self):
        self.target = make_apply_target({
            1: 'G21\nG90\nG0 X0 Y0 Z2\nG1 X0 Y0 Z-0.1000\n',
            2: 'X10 Y0\n',
        })
        self.tool = make_tool(storage=make_storage_grid([0, 10], [0, 10]))
        self.tool.levelling._al_target_name = 'job1'
        self.tool.levelling._al_target_obj = self.target
        self.tool.app.collection.get_by_name.return_value = self.target
        self.tool.ui.al_method_radio.get_value.return_value = 'b'
        self.outputs = []

        def new_object(kind, name, initializer):
            obj = FakeNewCNCJob()
            if initializer(obj, self.tool.app) == 'fail':
                return 'fail'
            self.outputs.append(obj)
            return 'success'

        self.tool.app.app_obj.new_object.side_effect = new_object

    def schedule(self):
        self.tool.apply_autolevel(self.target)
        self.tool.app.worker_task.emit.assert_called_once()
        self.assertTrue(self.tool.levelling._al_apply_running)
        return self.tool.app.worker_task.emit.call_args.args[0]['fcn']

    def assert_original_map_or_refusal(self):
        for obj in self.outputs:
            self.assertIn('Z0.0000', obj.tools[1]['gcode'])
            self.assertIn('Z0.1000', obj.tools[2]['gcode'])
        self.assertFalse(self.tool.levelling._al_apply_running)


    def test_delayed_worker_never_reads_replaced_storage(self):
        worker = self.schedule()
        replacement = make_storage_grid([0, 10], [0, 10])
        for value in replacement.values():
            value['height'] = 5.0
        self.tool.levelling.al_voronoi_geo_storage = replacement
        worker()
        self.assert_original_map_or_refusal()


    def test_changed_project_units_reject_delayed_apply(self):
        worker = self.schedule()
        self.tool.app.app_units = 'IN'
        worker()
        self.tool.app.app_obj.new_object.assert_not_called()
        self.assertFalse(self.tool.levelling._al_apply_running)

    def test_same_name_target_replacement_rejects_delayed_apply(self):
        worker = self.schedule()
        replacement = make_apply_target({1: 'G1 X0 Y0 Z-0.1000\n'})
        self.tool.app.collection.get_by_name.return_value = replacement
        worker()
        self.tool.app.app_obj.new_object.assert_not_called()
        self.assertFalse(self.tool.levelling._al_apply_running)


class TestApplyCompatibility(unittest.TestCase):
    # Keep compatibility checks separate from the expected RED regressions.
    setUp = TestApplyInputFreshness.setUp
    schedule = TestApplyInputFreshness.schedule
    assert_original_map_or_refusal = TestApplyInputFreshness.assert_original_map_or_refusal

    def test_unchanged_apply_preserves_source_and_per_tool_modal_state(self):
        source = deepcopy(self.target.tools)
        worker = self.schedule()
        worker()
        self.assertEqual(len(self.outputs), 1)
        self.assert_original_map_or_refusal()
        self.assertEqual(self.target.tools, source)
        obj = self.outputs[0]
        self.assertEqual(obj.units, self.target.units)
        self.assertEqual(obj.used_tools, self.target.used_tools)
        self.assertTrue(obj.geometry_created)
        self.assertEqual(obj.gcode, ''.join(t['gcode'] for t in obj.tools.values()))


class TestDirectMapUnits(unittest.TestCase):
    setUp = TestApplyInputFreshness.setUp

    def test_direct_call_rejects_mm_map_for_in_target_despite_tool_units(self):
        self.assertEqual(self.tool.levelling._al_data_units, 'MM')
        self.tool.units = 'IN'
        self.target.units = 'IN'
        self.target.tools[1]['gcode'] = self.target.tools[1]['gcode'].replace('G21', 'G20')
        source = deepcopy(self.target.tools)

        result = self.tool.levelling.autolevell_gcode(self.target, 'b')

        self.assertIsNone(result)
        self.assertEqual(self.target.tools, source)
        self.assertTrue(any('[ERROR_NOTCL]' in call.args[0]
                            for call in self.tool.app.inform.emit.call_args_list))


#!/usr/bin/env python


_qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

# appParsers.ParseGerber (transitively) imports appMain, whose module-level
# code parses sys.argv with getopt; running this file as
# `python tests/test_levelling_journey.py -v` would otherwise blow up with a
# GetoptError on our own `-v` flag. Neutralize sys.argv for the duration of
# these FlatCAM imports only.
_saved_argv = sys.argv
sys.argv = [sys.argv[0]]
try:
    from shapely import Point
    from shapely.ops import unary_union

    from appParsers.ParseGerber import Gerber
    from appPlugins.ToolLevelling import ToolLevelling
    from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
    from appPlugins.Common.grbl.grbl_protocol import parse_grbl_work_offset
    import camlib

    # appParsers.ParseGerber.Gerber.__init__() itself does a *lazy*
    # `from appMain import App` the first time a Gerber() is constructed
    # (not at module import time), which would otherwise re-trigger the
    # sys.argv parsing later, well after this block has restored argv.
    # Force that import to happen now, once, while argv is still patched,
    # so it's cached in sys.modules for every Gerber() built by the tests.
    import appMain  # noqa: F401
finally:
    sys.argv = _saved_argv


TEST_FILES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'test_files')
SIMPLE_LINE_GBR = os.path.join(TEST_FILES_DIR, 'simple_line.gbr')
REGION_GBR = os.path.join(TEST_FILES_DIR, 'region_test.gbr')
FLASH_GBR = os.path.join(TEST_FILES_DIR, 'flash_test.gbr')
ALL_GERBERS = [SIMPLE_LINE_GBR, REGION_GBR, FLASH_GBR]


# ---------------------------------------------------------------------------
# Gerber -> toolpaths
# ---------------------------------------------------------------------------

class MockGerberLog:
    def debug(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        pass

    def info(self, msg):
        pass


class MockGerberInform:
    def emit(self, msg):
        pass


class MockGerberApp:
    """Same pattern as tests/test_gerber_parser.py's MockApp."""

    def __init__(self):
        self.options = {
            'gerber_def_units': 'MM',
            'gerber_def_zeros': 'L',
            'gerber_circle_steps': 64,
            'gerber_simp_tolerance': 0.001,
            'gerber_simplification': True,
            'gerber_buffering': True,
            'gerber_extra_buffering': 0.0,
            'gerber_clean_apertures': True,
            'gerber_use_buffer_for_union': True,
            'global_tolerance': 0.01,
        }
        self.decimals = 4
        self.abort_flag = False
        self.log = MockGerberLog()
        self.inform = MockGerberInform()
        self.app_units = 'MM'

        class MockPlotCanvas:
            class new_shape_collection:
                def __init__(self, layers=1):
                    pass

            def __init__(self):
                pass

        self.plotcanvas = MockPlotCanvas()

        class MockProcContainer:
            def update_view_text(self, text):
                pass

        self.proc_container = MockProcContainer()


def gerber_toolpaths(path, tool_dia=1.0):
    """Parse a Gerber file and build isolation-routing toolpaths: the
    exterior/interior rings of solid_geometry buffered outward by
    tool_dia/2. Returns a list of coordinate paths (list of (x, y)
    tuples, closed rings), always in mm."""
    gbr = Gerber(MockGerberApp())
    gbr.parse_file(path)

    geoms = gbr.solid_geometry
    union = unary_union(geoms) if isinstance(geoms, list) else geoms
    outline = union.buffer(tool_dia / 2.0)

    polys = list(outline.geoms) if hasattr(outline, 'geoms') else [outline]

    paths = []
    for poly in polys:
        paths.append(list(poly.exterior.coords))
        for interior in poly.interiors:
            paths.append(list(interior.coords))

    if gbr.units == 'IN':
        paths = [[(x * 25.4, y * 25.4) for x, y in ring] for ring in paths]

    return paths


def paths_bounds(paths, pad_frac=0.1):
    xs = [x for ring in paths for x, y in ring]
    ys = [y for ring in paths for x, y in ring]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    padx = max((xmax - xmin) * pad_frac, 1.0)
    pady = max((ymax - ymin) * pad_frac, 1.0)
    return xmin - padx, xmax + padx, ymin - pady, ymax + pady


def make_grid_points(bounds, nx=4, ny=4):
    xmin, xmax, ymin, ymax = bounds
    xs = [xmin + i * (xmax - xmin) / (nx - 1) for i in range(nx)]
    ys = [ymin + j * (ymax - ymin) / (ny - 1) for j in range(ny)]
    return xs, ys


# ---------------------------------------------------------------------------
# G-code generation (FlatCAM/GRBL_11-style, segmented)
# ---------------------------------------------------------------------------

def _subdivide_path(points, max_len):
    if not points:
        return points
    out = [points[0]]
    for (x0, y0), (x1, y1) in zip(points[:-1], points[1:]):
        dist = math.hypot(x1 - x0, y1 - y0)
        if dist <= max_len or dist == 0:
            out.append((x1, y1))
            continue
        n = int(math.ceil(dist / max_len))
        for i in range(1, n + 1):
            t = i / n
            out.append((x0 + (x1 - x0) * t, y0 + (y1 - y0) * t))
    return out


def make_gcode(paths, cut_z=-0.1, travel_z=2.0, feed=300.0, segment_len=5.0,
               decimals=4, spindle=10000, include_arc=False):
    """Build FlatCAM/GRBL_11-style segmented G-code for a list of toolpaths.
    Guaranteed: no G01 cutting segment longer than segment_len (is_segmented
    semantics); at least 1 trailing inline comment; with include_arc, 1 G02
    arc line (at travel height). An arc is split into G1 lines by the
    levelling, so verify_levelling() (same line count) can not check a job
    with an arc: the arcs are checked in tests/test_levelling_arc_g91.py."""

    def f(v):
        return "{0:.{1}f}".format(v, decimals)

    lines = [
        "(FlatCAM Gcode Generator)",
        "(This is a Test)",
        "G21",
        "G90",
        "G94",
        "F" + f(feed),
        "M03 S%d" % spindle,
    ]

    last_x, last_y = 0.0, 0.0
    for idx, ring in enumerate(paths):
        pts = _subdivide_path(ring, segment_len)
        x0, y0 = pts[0]
        comment = " (start path %d)" % idx if idx == 0 else ""
        lines.append("G00 Z" + f(travel_z) + comment)
        lines.append("G00 X" + f(x0) + " Y" + f(y0))
        lines.append("G01 Z" + f(cut_z) + " F" + f(feed))
        for x, y in pts[1:]:
            lines.append("G01 X" + f(x) + " Y" + f(y))
        lines.append("G00 Z" + f(travel_z))
        last_x, last_y = x0, y0

    if include_arc:
        # Semicircle at travel height (Z already lifted above 0).
        cx, cy = last_x + 1.0, last_y
        x2, y2 = last_x + 2.0, last_y
        lines.append("G02 X" + f(x2) + " Y" + f(y2) + " I1.0 J0.0 (return arc)")

    lines.append("G00 Z" + f(travel_z))
    lines.append("G00 X0.0000 Y0.0000")

    lines += ["M05", "G00 X0.0000 Y0.0000", "M2"]

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Surfaces
# ---------------------------------------------------------------------------

def make_plane(a, b, c):
    def fn(x, y):
        return a * x + b * y + c
    return fn


def nearest_height_bruteforce(points, x, y):
    """points: list of (x, y, height). Independent re-implementation (does
    not call levelling_interp.nearest_offset)."""
    best = None
    best_d = None
    for px, py, pz in points:
        d = math.hypot(px - x, py - y)
        if best_d is None or d < best_d:
            best_d = d
            best = pz
    return best


# ---------------------------------------------------------------------------
# Height-map file writers (real files consumed by the real import_height_map)
# ---------------------------------------------------------------------------

def write_mach3(path, points, decimals=5):
    with open(path, 'w') as f:
        for x, y, z in points:
            f.write(("%.{0}f,%.{0}f,%.{0}f\n".format(decimals)) % (x, y, z))


def write_mach4_extra_columns(path, points, decimals=5):
    with open(path, 'w') as f:
        for x, y, z in points:
            f.write(("%.{0}f, %.{0}f, %.{0}f, 0.0, 0.0, 0.0\n".format(decimals)) % (x, y, z))


def write_linuxcnc(path, points, decimals=5):
    with open(path, 'w') as f:
        for x, y, z in points:
            f.write(("%.{0}f %.{0}f %.{0}f 0 0 0 0 0 0\n".format(decimals)) % (x, y, z))


def prefill_storage(grid_points):
    """Mimic on_add_grid_points(): storage pre-filled with the probe grid
    points (height 0.0, not yet probed) before the height-map file/probe
    result comes back. Used so import_height_map() must go through its
    "match existing storage points by nearest coordinate" branch instead of
    the "storage is empty, create points from file rows" branch."""
    return {
        i: {'point': Point(x, y), 'geo': None, 'height': 0.0}
        for i, (x, y, _z) in enumerate(grid_points)
    }


def shuffled_rows(points, seed=1234):
    """Return `points` in a different order than the canonical grid order,
    as a real probe-log file would not necessarily be written back in the
    same order the storage dict was built in."""
    rows = list(points)
    random.Random(seed).shuffle(rows)
    return rows


def make_grbl_offset_text(g54=(-100.0, -50.0, -20.0), g92=(0.0, 0.0, 0.0), tlo=0.0):
    return (
        "[G54:%.3f,%.3f,%.3f]\n" % g54 +
        "[G92:%.3f,%.3f,%.3f]\n" % g92 +
        "[TLO:%.3f]\n" % tlo +
        "ok\n"
    )


def make_grbl_probe_text(points, offset, noise=0.0125):
    ox, oy, oz = offset
    lines = []
    for x, y, z in points:
        mx = x + noise + ox
        my = y - noise + oy
        mz = z + oz
        lines.append("[PRB:%.4f,%.4f,%.4f:1]" % (mx, my, mz))
        lines.append("ok")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Independent G-code reader/verifier (does NOT call level_gcode_line/codes_split)
# ---------------------------------------------------------------------------

_WORD_RE = re.compile(r'([A-Z])([+\-]?\d*\.?\d+)')


def _line_words(line):
    code = line.split('(')[0]
    return {m.group(1): float(m.group(2)) for m in _WORD_RE.finditer(code)}


def verify_levelling(tc, original_text, levelled_text, decimals, offset_fn, tol=None):
    """Walk `original_text` and `levelled_text` line-by-line with an
    independent modal-state tracker and check:
      - same number of lines
      - every non-cut-move line is byte-identical
      - X/Y never change anywhere
      - every G1 cut line (any modal Z) got Z = original modal Z + offset_fn(x, y)
      - a line with no Z word originally now has one after levelling

    Returns (max_abs_dz, cut_points) where cut_points is the list of
    (x, y) at every cut line encountered (for range/sanity checks).
    """
    if tol is None:
        tol = 2 * 10 ** (-decimals)
    orig_lines = original_text.splitlines()
    lev_lines = levelled_text.splitlines()
    tc.assertEqual(len(orig_lines), len(lev_lines), "levelled line count differs from source")

    modal_g = None
    modal_x = 0.0
    modal_y = 0.0
    modal_z = 0.0
    max_abs_dz = 0.0
    cut_points = []

    for lineno, (orig_line, lev_line) in enumerate(zip(orig_lines, lev_lines)):
        ow = _line_words(orig_line)
        lw = _line_words(lev_line)

        has_xyz = ('X' in ow) or ('Y' in ow) or ('Z' in ow)

        if 'G' in ow and ow['G'] in (0.0, 1.0, 2.0, 3.0):
            modal_g = ow['G']

        if 'X' in ow:
            modal_x = ow['X']
        if 'Y' in ow:
            modal_y = ow['Y']
        if 'Z' in ow:
            modal_z = ow['Z']

        tc.assertEqual(ow.get('X'), lw.get('X'), "line %d: X changed (%r vs %r)" % (lineno, orig_line, lev_line))
        tc.assertEqual(ow.get('Y'), lw.get('Y'), "line %d: Y changed (%r vs %r)" % (lineno, orig_line, lev_line))

        # A G0 word on this exact line always means "rapid, never a cutting
        # move" regardless of Z, even if a bug elsewhere left modal_g stale;
        # checked explicitly (not just via modal_g == 1.0) so a mutant that
        # widens the cutting-move check to include G0 is caught even at a
        # rapid whose Z happens to be <= 0.
        is_g0_line = 'G' in ow and ow['G'] == 0.0
        is_cut_line = has_xyz and modal_g == 1.0 and not is_g0_line

        if not is_cut_line:
            tc.assertEqual(orig_line, lev_line, "line %d should be untouched: %r vs %r" % (lineno, orig_line, lev_line))
            continue

        tc.assertIn('Z', lw, "line %d: missing Z after levelling: %r" % (lineno, lev_line))
        expected_z = modal_z + offset_fn(modal_x, modal_y)
        tc.assertAlmostEqual(lw['Z'], expected_z, delta=tol,
                              msg="line %d: bad levelled Z (%r vs %r)" % (lineno, lev_line, orig_line))

        dz = lw['Z'] - modal_z
        max_abs_dz = max(max_abs_dz, abs(dz))
        cut_points.append((modal_x, modal_y))

    return max_abs_dz, cut_points


class LevellingJourneyTestCase(unittest.TestCase):
    """Common assertions shared by every journey test."""

    def assert_journey(self, tool, target, tooluid, al_method, offset_fn, expect_warning=None, tol=None):
        original = target.tools[tooluid]['gcode']
        # level_segment: the moves of this job count as split; these tests check the Z of each line
        target.level_segment = 1000.0
        result = tool.levelling.autolevell_gcode(target, al_method)
        self.assertIsNotNone(result, "autolevell_gcode() returned None")

        # source untouched
        self.assertEqual(target.tools[tooluid]['gcode'], original)

        max_abs_dz, cut_points = verify_levelling(
            self, original, result[tooluid], target.coords_decimals, offset_fn, tol=tol
        )

        # sanity check: levelling really happened (not a no-op)
        self.assertGreater(len(cut_points), 0, "no cut lines found to verify")
        expected_max_abs = max(abs(offset_fn(x, y)) for x, y in cut_points)
        range_tol = tol if tol is not None else 2 * 10 ** (-target.coords_decimals)
        self.assertAlmostEqual(max_abs_dz, expected_max_abs, delta=range_tol)
        self.assertGreater(max_abs_dz, 1e-6, "levelling produced no change at all")

        if expect_warning is not None:
            warning_calls = [
                c for c in tool.app.inform.emit.call_args_list
                if '[WARNING_NOTCL]' in c.args[0] and expect_warning in c.args[0]
            ]
            self.assertEqual(len(warning_calls), 1)

        return result


# ---------------------------------------------------------------------------
# Journey 1: each Gerber x each height-map source, tilted plane, method 'b'
# ---------------------------------------------------------------------------

class TestJourneyPlaneAllSources(LevellingJourneyTestCase):
    def test_plane_bilinear_all_gerbers_all_sources(self):
        # 'mach3_empty_storage' keeps import_height_map()'s "storage is empty,
        # create points straight from the file rows" branch covered. The
        # other 3 file-based sources pre-fill storage (as on_add_grid_points()
        # does before a real probe/import) and write rows out of order and
        # rounded to 3 decimals (as a controller log would), so
        # import_height_map() is forced through its "match an existing
        # storage point by nearest coordinate" branch instead.
        sources = ['mach3', 'mach3_empty_storage', 'mach4', 'linuxcnc', 'grbl']
        for gerber_path in ALL_GERBERS:
            paths = gerber_toolpaths(gerber_path)
            gcode_text = make_gcode(paths)
            bounds = paths_bounds(paths)
            xs, ys = make_grid_points(bounds, nx=4, ny=4)
            plane_fn = make_plane(0.0003, -0.0002, 0.05)
            grid_points = [(x, y, plane_fn(x, y)) for x in xs for y in ys]

            # Rows written with only 3 decimals of height precision (as a
            # controller log would) can be off from the exact plane value by
            # up to half a thousandth of a mm; the verifier's tolerance is
            # widened accordingly for those 3 sources.
            rounded_height_tol = 6e-4

            for source in sources:
                with self.subTest(gerber=os.path.basename(gerber_path), source=source):
                    with tempfile.TemporaryDirectory() as tmpdir:
                        target = make_tool_target({1: gcode_text}, units='MM')
                        tol = None

                        if source == 'mach3':
                            storage = prefill_storage(grid_points)
                            tool = make_tool(units='MM', storage=storage, heights_valid=False)
                            path = os.path.join(tmpdir, 'hm.txt')
                            write_mach3(path, shuffled_rows(grid_points), decimals=3)
                            tool.levelling.import_height_map(path)
                            tol = rounded_height_tol
                        elif source == 'mach3_empty_storage':
                            tool = make_tool(units='MM', storage={}, heights_valid=False)
                            path = os.path.join(tmpdir, 'hm.txt')
                            write_mach3(path, grid_points)
                            tool.levelling.import_height_map(path)
                        elif source == 'mach4':
                            storage = prefill_storage(grid_points)
                            tool = make_tool(units='MM', storage=storage, heights_valid=False)
                            path = os.path.join(tmpdir, 'hm.txt')
                            write_mach4_extra_columns(path, shuffled_rows(grid_points, seed=42), decimals=3)
                            tool.levelling.import_height_map(path)
                            tol = rounded_height_tol
                        elif source == 'linuxcnc':
                            storage = prefill_storage(grid_points)
                            tool = make_tool(units='MM', storage=storage, heights_valid=False)
                            path = os.path.join(tmpdir, 'hm.txt')
                            write_linuxcnc(path, shuffled_rows(grid_points, seed=99), decimals=3)
                            tool.levelling.import_height_map(path)
                            tol = rounded_height_tol
                        else:  # grbl
                            storage = prefill_storage(grid_points)
                            tool = make_tool(units='MM', storage=storage, heights_valid=False,
                                             cls=ToolGCodeSender)
                            offset_text = make_grbl_offset_text()
                            tool.grbl.grbl_work_offset = parse_grbl_work_offset(offset_text)
                            # each G38.2 reply goes through the real per-probe check, then the
                            # complete result is published through the real GUI-thread slot
                            probe_text = make_grbl_probe_text(grid_points, tool.grbl.grbl_work_offset)
                            replies = [r for r in probe_text.split('ok\n') if r.strip()]
                            points = {k: (v['point'].x, v['point'].y) for k, v in storage.items()}
                            tol = tool.levelling._al_match_tolerance(list(points.values()))
                            heights = {
                                key: tool.grbl._al_check_probe_reply('G38.2', reply, key, points, tol,
                                                                     tool.grbl.grbl_work_offset, 1.0)
                                for key, reply in zip(sorted(points), replies)
                            }
                            tool.levelling._on_al_result_ready(
                                {'kind': 'import', 'context': tool.levelling._al_capture_context(),
                                 'heights': heights})

                        self.assertTrue(tool.levelling.al_heights_valid)
                        self.assert_journey(tool, target, 1, 'b', plane_fn, tol=tol)


# ---------------------------------------------------------------------------
# Journey 2: saddle surface, method 'b'
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Journey 3: irregular grid falls back to nearest, method 'b' (1 warning)
# ---------------------------------------------------------------------------

class TestJourneyIrregularGridFallback(LevellingJourneyTestCase):
    def test_irregular_grid_falls_back_to_nearest(self):
        for gerber_path in ALL_GERBERS:
            with self.subTest(gerber=os.path.basename(gerber_path)):
                paths = gerber_toolpaths(gerber_path)
                gcode_text = make_gcode(paths)
                bounds = paths_bounds(paths)
                xs, ys = make_grid_points(bounds, nx=3, ny=3)
                plane_fn = make_plane(0.0004, 0.0001, 0.03)
                grid_points = [(x, y, plane_fn(x, y)) for x in xs for y in ys]

                # Break the regular grid: nudge 1 point off its column/row.
                bad_x, bad_y, bad_z = grid_points[-1]
                grid_points[-1] = (bad_x + 7.0, bad_y + 3.0, bad_z)

                with tempfile.TemporaryDirectory() as tmpdir:
                    tool = make_tool(units='MM', storage={}, heights_valid=False)
                    path = os.path.join(tmpdir, 'hm.txt')
                    write_mach3(path, grid_points)
                    tool.levelling.import_height_map(path)
                    self.assertTrue(tool.levelling.al_heights_valid)

                    target = make_tool_target({1: gcode_text}, units='MM')

                    def nearest_fn(x, y):
                        return nearest_height_bruteforce(grid_points, x, y)

                    self.assert_journey(
                        tool, target, 1, 'b', nearest_fn,
                        expect_warning="Probe points do not form a regular grid"
                    )


# ---------------------------------------------------------------------------
# Journey 4: bump map, method 'v' (nearest point, no grid requirement)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Journey 5: multi-tool, modal state carries across tools in dict order
# ---------------------------------------------------------------------------

class TestJourneyMultiTool(LevellingJourneyTestCase):
    def test_modal_state_carries_across_tools_from_two_gerbers(self):
        paths_a = gerber_toolpaths(SIMPLE_LINE_GBR)
        paths_b = gerber_toolpaths(REGION_GBR)
        ax0, ay0 = paths_a[0][0]
        bx0, by0 = paths_b[0][0]

        # Tool 9: a normal cut move that sets modal Z = -0.15 and leaves the
        # machine there (no rapid lift at the end).
        gcode_1 = (
            "G21\nG90\nG94\n"
            "G00 X{0:.4f} Y{1:.4f} Z2\n"
            "G01 Z-0.1500 F300\n"
        ).format(ax0, ay0)

        # Tool 3: no G/Z word at all on its only line - if the modal state
        # were reset between tools, this would not be recognized as a
        # cutting move and would be left untouched.
        gcode_2 = "X{0:.4f} Y{1:.4f}\n".format(bx0, by0)

        target = fake_job(
            is_segmented_gcode=True, coords_decimals=4, units='MM',
            tools={
                9: {'gcode': gcode_1, 'data': {}},
                3: {'gcode': gcode_2, 'data': {}},
            },
        )

        all_paths = paths_a + paths_b
        bounds = paths_bounds(all_paths)
        xs, ys = make_grid_points(bounds, nx=4, ny=4)
        plane_fn = make_plane(0.0002, -0.00015, 0.02)
        grid_points = [(x, y, plane_fn(x, y)) for x in xs for y in ys]

        with tempfile.TemporaryDirectory() as tmpdir:
            tool = make_tool(units='MM', storage={}, heights_valid=False)
            path = os.path.join(tmpdir, 'hm.txt')
            write_mach3(path, grid_points)
            tool.levelling.import_height_map(path)
            self.assertTrue(tool.levelling.al_heights_valid)

            result = tool.levelling.autolevell_gcode(target, 'b')
            self.assertIsNotNone(result)

            # tool 9's cut line got compensated
            z9 = _line_words(result[9].splitlines()[-1])['Z']
            self.assertAlmostEqual(z9, -0.15 + plane_fn(ax0, ay0), delta=1e-3)

            # tool 3's bare "X.. Y.." line inherited tool 9's modal G1/Z=-0.15
            # and got compensated too - proof the state carried across tools.
            lev_line_3 = result[3].strip()
            self.assertIn('Z', _line_words(lev_line_3))
            z3 = _line_words(lev_line_3)['Z']
            self.assertAlmostEqual(z3, -0.15 + plane_fn(bx0, by0), delta=1e-3)

            # source objects unchanged
            self.assertEqual(target.tools[9]['gcode'], gcode_1)
            self.assertEqual(target.tools[3]['gcode'], gcode_2)


# ---------------------------------------------------------------------------
# Real-object test (reviewer request): run apply_autolevel()'s obj_init
# against a REAL camlib.CNCjob-based object, not a fake, so that attribute
# bugs in obj_init are not hidden.
#
# A real appObjects.CNCJobObject.CNCJobObject is not used here: its
# __init__ (appObjects/CNCJobObject.py) calls build_ui()/build_cnc_tools_table()
# and friends, which need a live app.ui / FlatCAMObj plumbing far beyond what
# a headless unit test should stand up. camlib.CNCjob (the pure geometry/CNC
# base class CNCJobObject also inherits from) is used instead, with a
# minimal app double satisfying only what CNCjob.__init__()/gcode_parse()/
# create_geometry() actually read (see camlib.py Geometry.__init__/CNCjob.__init__).
# ---------------------------------------------------------------------------

def make_real_cncjob_app():
    return SimpleNamespace(
        decimals=4,
        app_units='MM',
        plotcanvas=SimpleNamespace(new_shape_collection=lambda layers=1: None),
        options={
            'cncjob_steps_per_circle': 64,
            'cncjob_coords_type': 'G90',
            'cncjob_bed_max_x': 0,
            'cncjob_bed_max_y': 0,
            'cncjob_bed_offset_x': 0,
            'cncjob_bed_offset_y': 0,
            'cncjob_bed_skew_x': 0,
            'cncjob_bed_skew_y': 0,
        },
        preprocessors={'default': object()},
        inform=MagicMock(),
        log=MagicMock(),
    )


def make_real_cncjob():
    app = make_real_cncjob_app()
    obj = camlib.CNCjob(
        app=app, units='MM', pp_geometry_name='default', pp_excellon_name='default',
        steps_per_circle=64,
    )
    obj.obj_options = {'type': 'Geometry', 'name': 'job1'}
    obj.tools = {}
    obj.used_tools = []
    obj.gc_start = ''
    obj.prepend_snippet = ''
    obj.append_snippet = ''
    obj.source_file = ''
    obj.gcode_encoding = 'utf-8'
    obj.is_segmented_gcode = True
    return obj


def import_tool():
    target = MagicMock()
    target.kind = 'cncjob'
    target.obj_options = {'name': 'job'}
    storage = {
        1: {'point': Point(0.0, 0.0), 'geo': None, 'height': 0.0},
        2: {'point': Point(10.0, 0.0), 'geo': None, 'height': 0.0},
    }
    tool = make_audit_tool(storage=storage, cls=ToolLevelling)
    tool.levelling._al_target_name = 'job'
    tool.levelling._al_target_obj = target
    tool.app.collection.get_by_name.return_value = target
    tool.apply_autolevel = MagicMock()
    return tool


def ctx_result(tool, kind, **extra):
    result = {'kind': kind, 'context': tool.levelling._al_capture_context()}
    result.update(extra)
    return result


# ---------------------------------------------------------------- defect 1


# ---------------------------------------------------------------- defect 2
GCODE_LINE = re.compile(r'^(\(.*\)|[GMO#%]\S*.*)$')


def gcode_tool(controller):
    tool = make_audit_tool(cls=ToolLevelling)
    target = MagicMock()
    target.obj_options = {'name': 'job'}
    target.coords_decimals = 4
    target.fr_decimals = 4
    tool.app.collection.get_by_name.return_value = target
    tool.app.dec_format.side_effect = lambda value, dec=4: round(value, 4)
    tool.app.version = '1'
    tool.app.version_date = 'x'
    tool.ui.al_method_radio.get_value.return_value = 'v'
    tool.ui.al_controller_combo.get_value.return_value = controller
    tool.ui.ptravelz_entry.get_value.return_value = 2.0
    tool.ui.feedrate_probe_entry.get_value.return_value = 50.0
    tool.ui.pdepth_entry.get_value.return_value = -1.0
    return tool


def storage():
    return {1: {'point': Point(1.0, 2.0), 'geo': None, 'height': 0.0}}


@pytest.mark.parametrize('controller', ['MACH3', 'LinuxCNC'])
def test_probing_code_has_no_bare_prose(controller):
    tool = gcode_tool(controller)
    text = tool.probing_gcode(storage=storage())
    for line in text.splitlines():
        if not line.strip():
            continue
        assert GCODE_LINE.match(line.strip()), 'prose line in G-code: %r' % line
        if line.startswith('('):
            assert '(' not in line[1:-1] and ')' not in line[1:-1]


# ---------------------------------------------------------------- defect 4
@pytest.mark.parametrize('new', ['LinuxCNC'])
def test_controller_change_drops_old_controller_code(new):
    tool = gcode_tool('MACH3')
    tool.on_controller_change_alter_ui = MagicMock()
    tool.ui.object_combo.get_value.return_value = 'job'
    tool.levelling.probing_gcode_text = tool.probing_gcode(storage=storage())
    assert 'G31' in tool.levelling.probing_gcode_text
    tool.levelling.al_voronoi_geo_storage = storage()
    tool.ui.al_controller_combo.get_value.return_value = new
    tool.on_controller_change()
    text = tool.levelling.probing_gcode_text
    if new == 'LinuxCNC':
        assert 'G38.2' in text
        assert 'G31' not in text and 'M40' not in text and 'M41' not in text
    else:
        assert 'G31' in text


def test_probing_gcode_travel_guard_and_positive_acceptance():
    for controller, command in [('MACH3', 'G31'), ('MACH4', 'G31'), ('LinuxCNC', 'G38.2')]:
        tool = gcode_tool(controller)
        text = tool.probing_gcode(storage=storage())
        assert command in text and 'G0 Z2.0' in text, controller
        for travel in (0.0, -1.0, float('inf'), float('nan'), 0.00004):
            tool = gcode_tool(controller)
            tool.ui.ptravelz_entry.get_value.return_value = travel
            assert not tool.probing_gcode(storage=storage()), (controller, travel)


def _save_probing(tool, during_dialog=None):
    tool.app.data_path = ''
    tool.app.get_last_save_folder.return_value = 'C:/tmp'
    output = mock_open()
    dialog = MagicMock(return_value=('C:/tmp/probe.nc', ''))
    if during_dialog:
        def choose_file(**kwargs):
            during_dialog()
            return dialog.return_value
        dialog.side_effect = choose_file
    with patch('appPlugins.ToolLevelling.FCFileSaveDialog.get_saved_filename', dialog), \
            patch('appPlugins.ToolLevelling.Levelling.open', output, create=True):
        result = tool.on_save_probing_gcode()
    written = ''.join(call.args[0] for call in output().write.call_args_list)
    return result, written, dialog


def test_save_regenerates_stale_probing_text():
    for change in (lambda: setattr(tool.ui.ptravelz_entry.get_value, 'return_value', 4.0),
                   lambda: setattr(tool.levelling, 'probing_gcode_text', 'G90\nG0 Z0')):
        tool = gcode_tool('MACH3')
        tool.levelling.probing_gcode_text = tool.probing_gcode(storage=storage())
        result, written, dialog = _save_probing(tool, during_dialog=change)
        assert dialog.called and result == 'fail' and not written

    for controller, command in [('MACH3', 'G31'), ('MACH4', 'G31'), ('LinuxCNC', 'G38.2')]:
        # generated text, then the travel field changed
        tool = gcode_tool(controller)
        tool.ui.object_combo.get_value.return_value = 'job'
        tool.levelling.al_voronoi_geo_storage = storage()
        tool.levelling.probing_gcode_text = tool.probing_gcode(storage=storage())
        tool.ui.ptravelz_entry.get_value.return_value = 4.0
        result, written, _dialog = _save_probing(tool)
        assert result != 'fail', controller
        assert 'G0 Z4.0' in written and 'G0 Z2.0' not in written and command in written, controller

        # legacy cached text with no generated snapshot, only the depth field changed;
        # its provenance cannot be confirmed, so it is always regenerated
        tool = gcode_tool(controller)
        tool.ui.object_combo.get_value.return_value = 'job'
        tool.levelling.al_voronoi_geo_storage = storage()
        tool.levelling.probing_gcode_text = \
            'G21\nG90\nG0 Z2.0\nG0 X1.0Y2.0\n%s Z-1.0 F50.0\nG0 Z2.0\nM2\n' % command
        tool.ui.pdepth_entry.get_value.return_value = -9.0
        result, written, _dialog = _save_probing(tool)
        assert result != 'fail', controller
        assert 'Z-9.0' in written and 'Z-1.0' not in written and 'G0 Z2.0' in written, controller

        # legacy cached zero-clearance text, travel field now 4 mm
        tool = gcode_tool(controller)
        tool.ui.object_combo.get_value.return_value = 'job'
        tool.levelling.al_voronoi_geo_storage = storage()
        tool.levelling.probing_gcode_text = \
            'G21\nG90\nG0 Z0.0\nG0 X1.0Y2.0\n%s Z-1.0 F50.0\nG0 Z0.0\nM2\n' % command
        tool.ui.ptravelz_entry.get_value.return_value = 4.0
        result, written, _dialog = _save_probing(tool)
        assert result != 'fail', controller
        assert 'G0 Z4.0' in written and 'Z0.0' not in written, controller


def _manual_tool(edited):
    tool = gcode_tool('MACH3')
    tool.ui.object_combo.get_value.return_value = 'job'
    tool.levelling.al_voronoi_geo_storage = storage()
    tool.levelling.probing_gcode_text = tool.probing_gcode(storage=storage())
    tool.gcode_viewer_tab = SimpleNamespace(
        code_editor=SimpleNamespace(toPlainText=lambda: edited(tool.levelling.probing_gcode_text)))
    tool.on_update_probing_gcode()
    return tool


def test_save_preserves_manual_probing_edit_and_refuses_after_parameter_change():
    for controller in ('MACH3', 'LinuxCNC'):
        tool = gcode_tool(controller)
        tool.ui.object_combo.get_value.return_value = 'job'
        tool.levelling.al_voronoi_geo_storage = storage()
        manual = tool.probing_gcode(storage=storage()).replace('(Name: job)', '(Name: job-edited)')
        tool.gcode_viewer_tab = SimpleNamespace(
            code_editor=SimpleNamespace(toPlainText=lambda: manual))
        tool.on_update_probing_gcode()
        assert tool.levelling.probing_gcode_text == manual, controller

        # unchanged parameters: the manual edit is exported as edited
        result, written, _dialog = _save_probing(tool)
        assert result != 'fail' and written == manual, controller

        tool.ui.ptravelz_entry.get_value.return_value = 4.0
        result, written, dialog = _save_probing(tool)
        assert result == 'fail', controller
        assert written == '' and not dialog.called
        assert tool.levelling.probing_gcode_text == manual, controller

    # changing the travel field before updating the editor must not adopt the new
    # setting for text generated with the old one
    tool = gcode_tool('MACH3')
    tool.ui.object_combo.get_value.return_value = 'job'
    tool.levelling.al_voronoi_geo_storage = storage()
    tool.levelling.probing_gcode_text = tool.probing_gcode(storage=storage())
    tool.ui.ptravelz_entry.get_value.return_value = 4.0
    manual = tool.levelling.probing_gcode_text.replace('(Name: job)', '(Name: job-edited)')
    tool.gcode_viewer_tab = SimpleNamespace(
        code_editor=SimpleNamespace(toPlainText=lambda: manual))
    tool.on_update_probing_gcode()
    result, written, dialog = _save_probing(tool)
    assert result == 'fail'
    assert written == '' and not dialog.called
    assert tool.levelling.probing_gcode_text == manual


def test_old_probe_viewer_cannot_submit_after_export_regenerates():
    tool = gcode_tool('MACH3')
    tool.levelling.al_voronoi_geo_storage = storage()
    original = tool.levelling.probing_gcode_text = tool.probing_gcode(storage=storage())
    with patch('appPlugins.ToolLevelling.Levelling.AppTextEditor') as editor:
        tool.on_edit_probing_gcode()
    viewer = editor.return_value
    tool.ui.ptravelz_entry.get_value.return_value = 4.0
    assert 'G0 Z4.0' in _save_probing(tool)[1]
    manual = original + '(edited)\n'
    viewer.code_editor.toPlainText.return_value = manual
    viewer.button_update_code.clicked.connect.call_args.args[0]()
    result, written, dialog = _save_probing(tool)
    assert result == 'fail' and not written and not dialog.called
    assert tool.levelling.probing_gcode_text == manual


def test_manual_probing_clearance_parsing():
    for motion in ('G0 X10\nG0 Z4', 'G0 Z4\nG31 Z-1 F10\nG0 X10\nG0 Z4',
                   'G0 Z4\nG31 Z-1 F10\nG0 X10 Z4', 'G0 Z4\nG31 Z-1 F10',
                   'G0 Z4\nG0 X' + '9' * 400, 'G0 Z4\nG31 Z-1 F' + '9' * 400 + '\nG0 Z4'):
        tool = _manual_tool(lambda text: 'G90\n' + motion)
        result, written, dialog = _save_probing(tool)
        assert result == 'fail' and not written and not dialog.called, motion

    # legitimate edits: compact travel words, and a comment mentioning an old unsafe Z
    for edited in (lambda text: text.replace('G0 Z2.0', 'G0Z4.0'),
                   lambda text: text.replace('\nM2', '\n(G0 Z0 removed) ; M98 P100\nN20 M30')):
        tool = _manual_tool(edited)
        manual = tool.levelling.probing_gcode_text
        result, written, _dialog = _save_probing(tool)
        assert result != 'fail' and written == manual, manual

    # unsafe compact or comment-separated travel moves are rejected even though the
    # generated G0 Z2.0 lines are also present
    for line in ('G0Z0', 'G00X1Z-1', 'G0 (comment) Z0', 'N10G0Z0\nG0 Z4',
                 'G0\nZ0\nG0 Z4', 'G0 Z#1', 'G91 G0 Z4', 'M98 P100\nG0 X10',
                 'N10M99', 'M6', 'O100', 'G0 A90', 'M2\nG0 X10'):
        tool = _manual_tool(lambda text, line=line: text.replace('\nM2', '\n%s\nM2' % line))
        manual = tool.levelling.probing_gcode_text
        result, written, dialog = _save_probing(tool)
        assert result == 'fail' and written == '' and not dialog.called, line
        assert tool.levelling.probing_gcode_text == manual, line


def test_save_refuses_zero_travel_instead_of_exporting_stale_generated_text():
    tool = gcode_tool('MACH3')
    tool.ui.object_combo.get_value.return_value = 'job'
    tool.levelling.al_voronoi_geo_storage = storage()
    tool.levelling.probing_gcode_text = tool.probing_gcode(storage=storage())
    tool.ui.ptravelz_entry.get_value.return_value = 0.0
    result, written, dialog = _save_probing(tool)
    assert result == 'fail'
    assert written == '' and not dialog.called
    assert 'G0 Z2.0' in tool.levelling.probing_gcode_text


# ---------------------------------------------------------------- defect 3
def grid_tool(step):
    tool = make_audit_tool()
    values = {
        'avoid_exc_holes_cb': True, 'avoid_exc_holes_size_entry': step,
        'probe_tip_dia_entry': 0.2, 'al_columns_entry': 3, 'al_rows_entry': 3,
    }
    for name, value in values.items():
        getattr(tool.ui, name).get_value.return_value = value
    tool.ui.al_method_radio.get_value.return_value = 'v'
    tool.levelling.solid_geo = Polygon([(0, 0), (10, 0), (10, 10), (0, 10)])
    tool.app.dec_format.side_effect = lambda value, dec=4: round(value, 4)
    tool.levelling.generate_voronoi_geometry = MagicMock()
    tool.levelling.plot_probing_geo = MagicMock()
    tool.levelling.plot_probing_geo = MagicMock()
    tool.probing_gcode = MagicMock(return_value='')
    hole = Polygon([(4, 4), (6, 4), (6, 6), (4, 6)])
    tool.levelling.check_point_over_excellon = lambda pol, check: pol.intersection(hole) if pol.intersects(hole) \
        else Polygon()
    return tool


def run_guarded(tool):
    counter = {'n': 0}
    real_contains = Polygon.contains

    def guard_contains(self, other):
        counter['n'] += 1
        if counter['n'] > 200000:
            raise RuntimeError('avoidance loop did not terminate')
        return real_contains(self, other)

    errors = []

    def run():
        try:
            with patch.object(lc_module, 'box', wraps=lc_module.box) as _b:
                tool.levelling.on_add_grid_points()
        except BaseException as err:
            errors.append(err)

    # limit by wrapping check_point_over_excellon, which runs once per iteration
    inner = tool.levelling.check_point_over_excellon

    def counting(pol, check):
        counter['n'] += 1
        if counter['n'] > 5000:
            raise RuntimeError('avoidance loop did not terminate')
        return inner(pol, check)

    tool.levelling.check_point_over_excellon = counting
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive(), 'on_add_grid_points hung'
    if errors:
        raise errors[0]


def test_zero_avoid_step_is_rejected_without_points():
    tool = grid_tool(0.0)
    run_guarded(tool)
    assert tool.levelling.al_voronoi_geo_storage == {}
    messages = [c.args[0] for c in tool.app.inform.emit.call_args_list]
    assert any(m.startswith('[ERROR_NOTCL]') for m in messages)


PLANE = make_plane(0.01, 0.02, 0.0)       # z = 0.01*x + 0.02*y
TOL = 3e-4
COLS, ROWS = 4, 3

CONTROLLERS = ['GRBL', 'MACH3', 'MACH4', 'LinuxCNC']
FIXTURES = {
    'simple_line': SIMPLE_LINE_GBR,
    'region': REGION_GBR,
    'flash': FLASH_GBR,
}

# controller -> (probe command, open command, close command)
PROBE_WORDS = {
    'MACH3': ('G31', 'M40', 'M41'),
    'MACH4': ('G31', 'M40', 'M41'),
    'LinuxCNC': ('G38.2', '(PROBEOPEN a_probing_points_file.txt)', '(PROBECLOSE)'),
}
HEIGHT_MAP_WRITERS = {
    'MACH3': write_mach3,                    # x,y,z
    'MACH4': write_mach4_extra_columns,      # x, y, z, 0.0, 0.0, 0.0
    'LinuxCNC': write_linuxcnc,              # x y z 0 0 0 0 0 0
}
# (controller, method, fixture): every controller, both methods, all 3 fixtures
FILE_CASES = [
    ('MACH3', 'b', 'simple_line'),
    ('LinuxCNC', 'v', 'simple_line'),
]
GRBL_CASES = [('b', 'simple_line')]

_TC = unittest.TestCase()   # reuse the independent G-code verifier of the journey tests


# --------------------------------------------------------------------------------------
# environment
# --------------------------------------------------------------------------------------

def make_source_job(gerber_path, name):
    """A real camlib.CNCjob with G-code made from a real Gerber file."""
    paths = gerber_toolpaths(gerber_path)
    # The synthetic PLANE reaches Z76.6 over the simple_line fixture.
    gcode = make_gcode(paths, travel_z=80.0, include_arc=False)
    job = make_real_cncjob()
    job.obj_options = {'name': name, 'type': 'Geometry'}
    job.kind = 'cncjob'
    job.units = 'MM'
    job.coords_decimals = 4
    job.fr_decimals = 2
    job.pp_geometry_name = 'default'
    job.pp_excellon_name = 'default'
    job.pp_solderpaste_name = None
    job.text_pp_name = 'default'
    job.units_decimals = {'MM': [4, 2], 'IN': [6, 4]}
    job.exc_tools = {}
    job.used_tools = [1]
    job.gcode = gcode
    # level_segment: the moves of this job count as split; these tests check the Z of each line
    job.level_segment = 1000.0
    parsed = job.gcode_parse(tool_data={})
    job.tools = {1: {'gcode': gcode, 'gcode_parsed': parsed, 'data': {}, 'tooldia': 1.0}}
    job.gcode_parsed = parsed
    job.create_geometry()
    return job


class Env:
    """The tool with a mocked UI/app around the real logic, plus a project registry."""

    def __init__(self, tmp_path, monkeypatch, cls=None):
        self.tmp_path = tmp_path
        self.objects = {}
        tool = make_audit_tool(units='MM', cls=cls or ToolLevelling)
        self.tool = tool
        app = tool.app
        app.defaults = {}
        app.options = {'cncjob_save_filters': 'Text (*.txt)', 'cncjob_line_ending': False}
        app.version = '9.9'
        app.version_date = '2026/10/12'
        app.get_last_save_folder.return_value = str(tmp_path)
        app.get_last_folder.return_value = str(tmp_path)
        app.dec_format.side_effect = lambda value, dec=4: round(value, dec)
        app.collection.get_by_name.side_effect = lambda n: self.objects.get(n)
        app.collection.get_list.return_value = []
        app.app_obj.new_object.side_effect = self._new_object
        # the worker runs inline
        app.worker_task.emit.side_effect = lambda d: d['fcn'](*d.get('params', []))
        # the apply step is the real one
        tool.apply_autolevel_sig = MagicMock()
        tool.levelling.plot_probing_geo = MagicMock()
        tool.on_grbl_search_ports = MagicMock()
        monkeypatch.setattr(lc_module, 'ShapeCollection', MagicMock())

        ui = tool.ui
        ui.al_mode_radio.get_value.return_value = 'grid'
        ui.avoid_exc_holes_cb.get_value.return_value = False
        ui.avoid_exc_holes_size_entry.get_value.return_value = 0.5
        ui.probe_tip_dia_entry.get_value.return_value = 0.2
        ui.al_columns_entry.get_value.return_value = COLS
        ui.al_rows_entry.get_value.return_value = ROWS
        ui.ptravelz_entry.get_value.return_value = 2.0
        ui.feedrate_probe_entry.get_value.return_value = 50.0
        ui.pdepth_entry.get_value.return_value = -1.0

        self.save_path = tmp_path / 'probing.nc'
        monkeypatch.setattr(
            tl_module, 'FCFileSaveDialog',
            SimpleNamespace(get_saved_filename=lambda **kw: (str(self.save_path), '')))

    def _new_object(self, kind, name, obj_init, *args, **kwargs):
        new_obj = make_real_cncjob()
        new_obj.obj_options = {'name': name, 'type': 'Geometry'}
        new_obj.kind = kind
        if obj_init(new_obj, self.tool.app) == 'fail':
            return 'fail'
        self.objects[name] = new_obj
        return 'success'

    # ---- user steps ----
    def load_cncjob(self, fixture, name):
        job = make_source_job(FIXTURES[fixture], name)
        self.objects[name] = job
        self.source_name = name
        self.snapshot = {
            'gcode': job.tools[1]['gcode'],
            'parsed_len': len(job.tools[1]['gcode_parsed']),
            'tools': copy.deepcopy({k: v['gcode'] for k, v in job.tools.items()}),
        }
        return job

    def select(self, name, controller, method):
        ui = self.tool.ui
        ui.object_combo.currentText.return_value = name
        ui.object_combo.get_value.return_value = name
        self.tool.on_object_changed()
        ui.al_method_radio.get_value.return_value = method
        self.tool.levelling.on_method_radio(method)
        if isinstance(self.tool, ToolGCodeSender):
            # the sender is always GRBL: it has no controller combo
            return
        ui.al_controller_combo.get_value.return_value = controller
        self.tool.on_controller_change()

    def add_points(self):
        assert self.tool.levelling.on_add_al_probepoints() != 'fail'
        storage = self.tool.levelling.al_voronoi_geo_storage
        assert len(storage) == COLS * ROWS
        return [(v['point'].x, v['point'].y) for v in storage.values()]

    def messages(self):
        return emitted(self.tool)

    def errors(self):
        return [m for m in self.messages() if '[ERROR_NOTCL]' in m]

    def levelled_name(self):
        return self.source_name + '_levelled'

    # ---- checks ----
    def assert_no_levelled(self):
        assert self.levelled_name() not in self.objects
        assert not any(n.endswith('_levelled') for n in self.objects)

    def assert_levelled(self, method, probe_points):
        """New '<source>_levelled' CNCJob; source untouched; Z = source Z + plane height."""
        name = self.levelled_name()
        assert name in self.objects, 'no levelled object; messages: %r' % self.messages()
        new, src = self.objects[name], self.objects[self.source_name]
        assert new is not src and new.obj_options['name'] == name
        assert new.kind == 'cncjob'

        # the source CNCJob is unchanged
        assert src.tools[1]['gcode'] == self.snapshot['gcode']
        assert src.gcode == self.snapshot['gcode']
        assert {k: v['gcode'] for k, v in src.tools.items()} == self.snapshot['tools']
        assert len(src.tools[1]['gcode_parsed']) == self.snapshot['parsed_len']

        if method == 'b':
            offset_fn = PLANE
        else:
            pts = [(x, y, PLANE(x, y)) for x, y in probe_points]

            def offset_fn(x, y):
                return nearest_height_bruteforce(pts, x, y)

        max_dz, cut_points = verify_levelling(
            _TC, self.snapshot['gcode'], new.tools[1]['gcode'], 4, offset_fn, tol=TOL)
        assert cut_points, 'no cut moves verified'
        assert max_dz > 1e-3, 'the levelled G-code is not changed'
        assert new.gcode == new.tools[1]['gcode']
        # the text of the new job was made from the text of the source: a units change of the new job uses the rule of
        # the same preprocessor and the decimals that the text has
        assert (new.text_pp_name, new.units_decimals, new.coords_decimals, new.fr_decimals) == (
            src.text_pp_name, src.units_decimals, src.coords_decimals, src.fr_decimals) == (
            'default', {'MM': [4, 2], 'IN': [6, 4]}, 4, 2)
        assert new.units_decimals is not src.units_decimals

        # parsed geometry exists
        parsed = new.tools[1]['gcode_parsed']
        assert len(parsed) > 0 and len(new.gcode_parsed) == len(parsed)
        assert all(g['geom'].geom_type == 'LineString' for g in parsed)
        assert new.solid_geometry is not None and len(new.solid_geometry) > 0
        assert any('[success]' in m for m in self.messages())
        return new


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


@pytest.fixture
def sender_env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch, cls=ToolGCodeSender)


# --------------------------------------------------------------------------------------
# G-code and height-map helpers
# --------------------------------------------------------------------------------------

WORD_LINE = re.compile(r'([A-Z]\s*[-+]?\d+(\.\d+)?\s*)+')


def check_probing_file(path, controller, probe_points):
    text = path.read_text()
    probe_cmd, open_cmd, close_cmd = PROBE_WORDS[controller]
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    for ln in lines:
        if ln.startswith('('):
            assert ln.endswith(')'), 'broken comment: %r' % ln
        else:
            assert WORD_LINE.fullmatch(ln) or ln == '#', 'plain prose / not G-code: %r' % ln
    assert lines.count(open_cmd) == 1 and lines.count(close_cmd) == 1
    assert lines[-1] == 'M2'
    for other_cmd in {'G31', 'G38.2'} - {probe_cmd}:
        assert not any(ln.startswith(other_cmd + ' ') for ln in lines)

    # a probe move for every point, in order, right after the move to X/Y
    moves, probes = [], 0
    for i, ln in enumerate(lines):
        m = re.fullmatch(r'G0 X(-?[\d.]+)Y(-?[\d.]+)', ln)
        if m:
            nxt = lines[i + 1]
            assert re.fullmatch(re.escape(probe_cmd) + r' Z-[\d.]+ F[\d.]+', nxt), nxt
            moves.append((float(m.group(1)), float(m.group(2))))
            probes += 1
    assert probes == len(probe_points)
    for (mx, my), (px, py) in zip(moves, probe_points):
        assert mx == pytest.approx(px, abs=1e-4) and my == pytest.approx(py, abs=1e-4)
    return text


def write_height_map(path, controller, probe_points, drop_last=False, shuffle=False):
    rows = [(x, y, PLANE(x, y)) for x, y in probe_points]
    if shuffle:
        rows = shuffled_rows(rows, seed=7)
    if drop_last:
        rows = rows[:-1]
    HEIGHT_MAP_WRITERS[controller](str(path), rows, decimals=5)


def import_through_button(env, path):
    with patch.object(tl_module.QtWidgets.QFileDialog, 'getOpenFileName', return_value=(str(path), '')):
        env.tool.levelling.on_import_height_map()


# --------------------------------------------------------------------------------------
# MACH3 / MACH4 / LinuxCNC
# --------------------------------------------------------------------------------------

@pytest.mark.parametrize('controller,method,fixture', FILE_CASES)
def test_file_controller_full_journey(env, controller, method, fixture):
    """Gerber -> CNCJob -> select -> probing G-code -> export -> height map -> import -> levelled job."""
    env.load_cncjob(fixture, 'job_' + fixture)
    env.select('job_' + fixture, controller, method)
    points = env.add_points()

    # probing G-code through the real export path (dialog patched to a tmp file)
    assert env.tool.levelling.probing_gcode_text
    env.tool.on_save_probing_gcode()
    text = check_probing_file(env.save_path, controller, points)
    assert text == env.tool.levelling.probing_gcode_text

    # the controller writes a height map; the import button reads it
    hm = env.tmp_path / 'heights.txt'
    write_height_map(hm, controller, points, shuffle=(method == 'v'))
    env.assert_no_levelled()
    import_through_button(env, hm)

    assert env.tool.levelling.al_heights_valid
    assert not env.errors(), env.errors()
    env.assert_levelled(method, points)


@pytest.mark.parametrize('controller', ['MACH3'])
def test_file_controller_incomplete_height_map_makes_no_levelled_job(env, controller):
    env.load_cncjob('simple_line', 'job_neg')
    env.select('job_neg', controller, 'b')
    points = env.add_points()
    hm = env.tmp_path / 'heights_incomplete.txt'
    write_height_map(hm, controller, points, drop_last=True)
    import_through_button(env, hm)

    env.assert_no_levelled()
    env.tool.app.app_obj.new_object.assert_not_called()
    assert not env.tool.levelling.al_heights_valid
    assert any('no matching row' in m for m in env.errors()), env.messages()


ARC_G91_MARKER = '(ARC AND G91 BLOCK)'
ARC_G91_BLOCK = [
    ARC_G91_MARKER,
    'G00 Z80.0000',
    'G00 X1000.0000 Y1000.0000',
    'G01 Z-0.1000 F300.0000',
    'G03 X995.0000 Y1005.0000 I-5.0000 J0.0000',     # quarter arc around (995, 1000)
    'G91',
    'G01 X2.0000 Y1.0000 Z-0.0500',
    'G01 X1.0000',
    'G90',
    'G00 Z80.0000',
]


def test_file_controller_arc_and_g91_block_is_levelled(env):
    """A G2/G3 arc and a G91 block in the tool G-code: the machine follows the height map."""
    from tests.test_levelling_arc_g91 import Machine

    job = env.load_cncjob('simple_line', 'job_arc')
    gcode = job.tools[1]['gcode']
    assert '\nM05\n' in gcode
    gcode = gcode.replace('\nM05\n', '\n' + '\n'.join(ARC_G91_BLOCK) + '\nM05\n')
    job.tools[1]['gcode'] = gcode
    job.gcode = gcode
    env.snapshot['gcode'] = gcode
    env.snapshot['tools'] = {1: gcode}
    env.select('job_arc', 'MACH3', 'b')
    points = env.add_points()
    hm = env.tmp_path / 'heights_arc.txt'
    write_height_map(hm, 'MACH3', points)
    import_through_button(env, hm)

    assert env.tool.levelling.al_heights_valid
    assert not env.errors(), env.errors()
    new = env.objects[env.levelled_name()]
    assert env.objects[env.source_name].tools[1]['gcode'] == gcode
    levelled = new.tools[1]['gcode']
    assert 'G03' not in levelled and 'G3 ' not in levelled
    assert any(m.endswith('Arc moves split into line moves: 1') for m in env.messages()), env.messages()

    head, block = levelled.split(ARC_G91_MARKER, 1)
    machine = Machine()
    machine.feed(head)
    done = len(machine.trace)
    machine.feed(block.split('\nM05\n')[0])
    moves = machine.trace[done:]
    cuts = [m for m in moves if m[3] == 1]
    assert len(cuts) >= 12                                   # plunge + 9 or more arc segments + 2 relative
    programmed_z = [-0.1] * (len(cuts) - 2) + [-0.15] * 2
    for (x, y, z, _g), prog in zip(cuts, programmed_z):
        assert z == pytest.approx(prog + PLANE(x, y), abs=TOL), (x, y, z)
    for x, y, _z, _g in cuts[1:-2]:                          # the arc points are on the circle
        assert ((x - 995.0) ** 2 + (y - 1000.0) ** 2) ** 0.5 == pytest.approx(5.0, abs=2e-4)
    assert (cuts[-3][0], cuts[-3][1]) == (995.0, 1005.0)
    assert (cuts[-1][0], cuts[-1][1]) == pytest.approx((998.0, 1006.0), abs=1e-9)
    assert moves[-1][2] == 80.0                              # the final rapid is not compensated


# --------------------------------------------------------------------------------------
# GRBL
# --------------------------------------------------------------------------------------

class PlaneHeights(dict):
    """FakeGrbl.heights: the probe height of any (x, y) from the known plane."""

    def __bool__(self):
        return True     # FakeGrbl does `heights or {}`

    def get(self, key, default=None):
        return PLANE(*key)


def grbl_env(env):
    fake = FakeGrbl(heights=PlaneHeights())
    tool = env.tool
    tool.grbl.grbl_ser_port = fake
    tool.grbl._grbl_connected = True
    # the plane over these large boards leaves the default -1 to 2 probe range
    tool.ui.pdepth_entry.get_value.return_value = -100.0
    tool.ui.ptravelz_entry.get_value.return_value = 100.0
    return fake


@pytest.mark.parametrize('method,fixture', GRBL_CASES)
def test_grbl_full_journey(sender_env, method, fixture):
    env = sender_env
    fake = grbl_env(env)
    env.load_cncjob(fixture, 'job_grbl_' + fixture)
    env.select('job_grbl_' + fixture, 'GRBL', method)
    points = env.add_points()
    # GRBL has no probing G-code file: it probes through the serial port
    storage = env.tool.levelling.al_voronoi_geo_storage if method == 'v' else env.tool.levelling.al_bilinear_geo_storage
    assert not env.tool.probing_gcode(storage)
    env.assert_no_levelled()

    env.tool.levelling._al_on_height_map_ready = MagicMock()
    env.tool.on_grbl_autolevel()

    cmds = fake.commands()
    probes = [c for c in cmds if c.startswith('G38.2')]
    assert len(probes) == len(points)
    assert not env.errors(), env.messages()
    assert env.tool.levelling.al_heights_valid
    # each stored height is what the fake reported for that point
    for v in env.tool.levelling.al_voronoi_geo_storage.values():
        assert v['height'] == pytest.approx(PLANE(v['point'].x, v['point'].y), abs=1e-4)
    assert env.tool.grbl._grbl_op is None
    env.tool.levelling._al_on_height_map_ready.assert_called_once_with(env.objects[env.source_name], ANY)


def test_grbl_failed_probe_makes_no_levelled_job(sender_env):
    env = sender_env
    fake = grbl_env(env)
    fake.fail_probe_at = len(range(COLS * ROWS))     # the last probe answers ALARM:4
    env.load_cncjob('flash', 'job_grbl_neg')
    env.select('job_grbl_neg', 'GRBL', 'b')
    env.add_points()

    env.tool.levelling._al_on_height_map_ready = MagicMock()
    env.tool.on_grbl_autolevel()

    env.assert_no_levelled()
    env.tool.levelling._al_on_height_map_ready.assert_not_called()
    env.tool.app.app_obj.new_object.assert_not_called()
    assert not env.tool.levelling.al_heights_valid
    assert env.errors(), env.messages()


# --------------------------------------------------------------------------------------
# a job imported from a G-code file
# --------------------------------------------------------------------------------------

IMPORTED_INCH = ("G20\nG90\nT1\nG0 Z0.1\nG0 X0.5 Y0.5\nG1 Z-0.02 F10\nG1 X1.5 Y0.5\nG1 X1.5 Y1.5\nG0 Z0.1\n"
                 "T2\nG0 X0.5 Y0.5\nG1 Z-0.02 F10\nG1 X1.0 Y1.0\nG0 Z0.1\n")


def _imported_job(env, text, name):
    from appParsers.ParseGCode import parse_gcode

    job = make_real_cncjob()
    parsed = parse_gcode(text, target_units='MM')
    job.obj_options = {'name': name, 'type': 'Geometry', 'gcode_units': parsed['units'], 'tooldia': 1.0}
    job.kind, job.units, job.gcode_imported, job.is_segmented_gcode = 'cncjob', 'MM', True, False
    job.coords_decimals, job.fr_decimals = 4, 2
    job.pp_geometry_name = job.pp_excellon_name = 'default'
    job.pp_solderpaste_name = None
    job.exc_tools = {}
    job.tools = {k: {'tool': t['tool'], 'tooldia': 1.0, 'data': {}, 'gcode': t['gcode'],
                     'gcode_parsed': t['gcode_parsed'], 'solid_geometry': t['solid_geometry']}
                 for k, t in parsed['tools'].items()}
    job.used_tools = list(job.tools)
    job.gcode = text
    job.gcode_parsed = [g for t in job.tools.values() for g in t['gcode_parsed']]
    job.create_geometry()
    env.objects[name] = job
    env.source_name = name
    return job


def test_imported_gcode_with_macros_is_not_levelled(env):
    job = _imported_job(env, IMPORTED_INCH.replace("G1 X1.5 Y0.5\n", "#100=1.5\nG1 X#100 Y0.5\n"), 'job_macro')
    env.select('job_macro', 'MACH3', 'b')
    points = env.add_points()
    hm = env.tmp_path / 'heights.txt'
    write_height_map(hm, 'MACH3', points)
    import_through_button(env, hm)

    assert any('macro variables or subprograms' in e for e in env.errors()), env.errors()
    assert env.levelled_name() not in env.objects
    assert job.gcode.count('#100') == 2


def test_imported_gcode_in_inches_is_levelled_once_in_its_own_units(env):
    """Metric application, inch file: no duplicated program, the probe heights are written in inches."""
    job = _imported_job(env, IMPORTED_INCH, 'job_in')
    assert len(job.tools) == 2 and ''.join(t['gcode'] for t in job.tools.values()) == IMPORTED_INCH
    env.select('job_in', 'MACH3', 'b')
    points = env.add_points()
    hm = env.tmp_path / 'heights.txt'
    write_height_map(hm, 'MACH3', points)
    import_through_button(env, hm)

    assert not env.errors(), env.errors()
    new = env.objects[env.levelled_name()]
    assert new.gcode_imported is True and new.obj_options['gcode_units'] == 'IN'
    assert new.gcode.count('T1') == 1 and new.gcode.count('T2') == 1
    assert ''.join(t['gcode'] for t in new.tools.values()) == new.gcode
    assert len(new.gcode_parsed) == sum(len(t['gcode_parsed']) for t in new.tools.values()) > 0
    cuts = [m for m in re.finditer(r'G1 X([-\d.]+) Y([-\d.]+) Z([-\d.]+)', new.gcode)]
    # the 1 inch moves are not segmented in the file: they are split (1 mm pieces) and levelled between their ends
    assert len(cuts) > 50
    for m in cuts:
        x, y, z = (float(v) for v in m.groups())
        assert z == pytest.approx(-0.02 + PLANE(x * 25.4, y * 25.4) / 25.4, abs=1e-3)


@pytest.mark.parametrize('correction', [True, False])
def test_save_probing_gcode_writes_with_the_correction_on_or_off(env, tmp_path, correction):
    from appCommon.machine_profile.profile import MachineProfile, save_profile
    save_profile(MachineProfile(name='Cal', bed_x=300.0, bed_y=300.0, z_travel=40.0,
                                work_offset=(0.0, 0.0, -20.0),
                                calibration={'matrix': [[1.0, 0.01], [0.0, 1.0]], 'enabled': correction}),
                 str(tmp_path))
    env.tool.app.options.update({'global_machine_profile': 'Cal', 'global_machine_profiles_folder': str(tmp_path)})
    # hand-written probing code reaches the tool as a manual edit through the code viewer
    handwritten = 'G21\nG90\nG00 Z2.0000\nG00 X1.0000 Y1.0000\nG38.2 Z-1.0000 F50\nG00 Z2.0000\n'
    env.tool.gcode_viewer_tab = SimpleNamespace(
        code_editor=SimpleNamespace(toPlainText=lambda: handwritten))
    env.tool.on_update_probing_gcode()
    env.tool.on_save_probing_gcode()
    assert env.save_path.exists()
    assert not any('corrects XY' in m for m in env.messages())


class TestRadioSettings(unittest.TestCase):
    def open_tool(self, target, global_method='v', storage=None):
        return run_set_tool_ui(storage or {}, bool(storage), loaded_obj=target,
                               owner=(target.obj_options['name'], target), real_radios=True,
                               global_method=global_method)


    def test_user_edits_only_selected_target_and_a_b_a_restores(self):
        a = TestTargetOwnership.target('a', tools_al_mode='grid', tools_al_method='v')
        b = TestTargetOwnership.target('b', tools_al_mode='manual', tools_al_method='v')
        tool = self.open_tool(a)
        globals_before = dict(tool.app.options)
        tool.levelling._al_target_obj = b
        tool.ui.al_method_radio.set_value('b')
        self.assertEqual(a.obj_options['tools_al_method'], 'b')
        self.assertEqual(b.obj_options['tools_al_method'], 'v')
        tool.levelling._new_probing_shapes = MagicMock()
        for target, method in ((b, 'v'), (a, 'b')):
            tool.app.collection.get_by_name.return_value = target
            tool.ui.object_combo.currentText.return_value = target.obj_options['name']
            tool.ui.object_combo.get_value.return_value = target.obj_options['name']
            tool.on_object_changed()
            self.assertEqual(tool.ui.al_mode_radio.get_value(), target.obj_options['tools_al_mode'])
            self.assertEqual(tool.ui.al_method_radio.get_value(), method)
        self.assertEqual(tool.app.options, globals_before)


class TestWordRegex(unittest.TestCase):
    def test_trailing_dot_number_is_replaced_whole(self):
        state = li.new_levelling_state()
        out = li.level_gcode_line('G1 X1 Y1 Z-1.', state, lambda x, y: 0.5)
        self.assertEqual(out, 'G1 X1 Y1 Z-0.5000')


class TestCannedCycles(unittest.TestCase):
    def test_canned_cycle_stops_g1_modal_levelling(self):
        state = li.new_levelling_state()
        offset = lambda x, y: 0.5
        li.level_gcode_line('G1 Z-1', state, offset)
        self.assertEqual(li.level_gcode_line('G81 X3 Y3 Z-2 R1', state, offset), 'G81 X3 Y3 Z-2 R1')
        self.assertEqual(li.level_gcode_line('X4 Y4', state, offset), 'X4 Y4')


class TestDistanceMode(unittest.TestCase):
    @staticmethod
    def off(x, y):
        return 0.5


    def test_g91_moves_not_levelled_and_counted(self):
        state = li.new_levelling_state()
        li.level_gcode_line('G1 Z-1', state, self.off)
        li.level_gcode_line('G91', state, self.off)
        self.assertEqual(li.level_gcode_line('G1 X5 Y5', state, self.off), 'G1 X5 Y5')
        self.assertEqual(state['relative'], 1)


    def test_modal_setting_with_axis_words_under_modal_g1_is_levelled(self):
        state = li.new_levelling_state()
        li.level_gcode_line('G1 X0 Y0 Z-1', state, self.off)
        self.assertEqual(li.level_gcode_line('G90 X1 Y1', state, self.off), 'G90 X1 Y1 Z-0.5000')


class TestAllG1Compensated(unittest.TestCase):
    def _z(self, line):
        return float(line.split('Z')[-1])


    def test_no_discontinuity_around_zero(self):
        for nominal in ('-0.0001', '0', '0.0001', '0.3', '0.3001'):
            state = li.new_levelling_state()
            out = li.level_gcode_line('G1 X1 Y1 Z' + nominal, state, lambda x, y: 0.3)
            self.assertAlmostEqual(self._z(out), float(nominal) + 0.3, places=4)


class TestGrblConnect(unittest.TestCase):
    def _tool(self):
        tool = make_audit_tool()
        tool.ui.com_list_combo.currentText.return_value = 'COM3'
        tool.ui.baudrates_list_combo.currentText.return_value = '115200'
        tool.ui.al_toolbar.indexOf.return_value = -1
        return tool


    def test_reconnect_turns_needs_reset_into_needs_home(self):
        tool = self._tool()
        tool.grbl._grbl_recovery = 'needs_reset'
        port = make_port()
        answer = b"Grbl 1.1h ['$' for help]\r\n"
        port.in_waiting = len(answer)
        port.read.return_value = answer
        tool.grbl.grbl_ser_port = port
        tool.grbl._grbl_connect_attempt = object()
        tool._grbl_connect_finish('COM3', port, tool.grbl._grbl_connect_attempt)
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')


    def test_disconnect_during_operation_waits_and_holds(self):
        tool = self._tool()
        fake = FakeGrbl()
        tool.grbl.grbl_ser_port = fake
        tool.grbl._grbl_connected = True
        op = tool.grbl._grbl_reserve('probe', motion=True)
        tool.grbl._grbl_disconnect()
        self.assertTrue(op.cancel.is_set())
        self.assertEqual(fake.commands(), ['!'])
        self.assertTrue(fake.is_open)
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertEqual(tool.grbl._grbl_transact(op, 'G0 Z2', timeout=1.0)[1], 'cancelled')
        self.assertEqual(fake.commands(), ['!'])
        tool.grbl._grbl_release(op)
        self.assertFalse(fake.is_open)
        self.assertIsNone(tool.grbl.grbl_ser_port)
        self.assertFalse(tool.grbl._grbl_close_pending)


class TestGrblRealtime(unittest.TestCase):
    def _tool(self, port=None):
        tool = make_audit_tool()
        tool.grbl.grbl_ser_port = port if port is not None else FakeGrbl()
        tool.grbl._grbl_connected = True
        return tool

    def test_stop_during_operation_cancels_and_blocks_next_write(self):
        tool = self._tool()
        fake = tool.grbl.grbl_ser_port
        op = tool.grbl._grbl_reserve('probe', motion=True)
        tool.on_grbl_stop()
        self.assertTrue(op.cancel.is_set())
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertEqual(tool.grbl._grbl_transact(op, 'G0 X1', timeout=1.0)[1], 'cancelled')
        self.assertEqual(fake.commands(), ['!'])


    def test_reset_during_operation_needs_home(self):
        tool = self._tool()
        op = tool.grbl._grbl_reserve('probe', motion=True)
        tool._reset_now()
        self.assertTrue(op.cancel.is_set())
        self.assertEqual(tool.grbl.grbl_ser_port.commands(), ['\x18'])
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertTrue(tool.grbl._grbl_reset_pending)
        self.assertIsNone(tool.grbl._grbl_reserve('jog', motion=True))


class TestGrblCommands(unittest.TestCase):
    def _tool(self, port=None):
        tool = make_audit_tool()
        tool.grbl.grbl_ser_port = port if port is not None else FakeGrbl()
        tool.grbl._grbl_connected = True
        tool.ui.jog_step_entry.get_value.return_value = 1.0
        tool.ui.jog_fr_entry.get_value.return_value = 100.0
        tool.app.options = {'tools_grbl_travelz': 2.0}
        return tool


    def test_busy_port_blocks_every_command(self):
        tool = self._tool()
        tool.grbl._grbl_reserve('probe', motion=True)
        tool.ui.grbl_command_entry.get_value.return_value = '?'
        tool.on_grbl_jog(direction='xplus')
        tool.on_grbl_send_command()
        tool.on_grbl_report()
        tool.on_grbl_get_parameter('$10')
        tool.app.worker_task.emit.assert_not_called()
        self.assertEqual(tool.grbl.grbl_ser_port.commands(), [])


class TestGrblZero(unittest.TestCase):
    def test_zero_x_in_the_active_wcs(self):
        for wcs, slot in (('G55', 'P2'), ('G59.1', 'P7')):
            with self.subTest(wcs=wcs):
                fake = FakeGrbl(replies={'$G': ['[GC:G0 %s G17 G21 G90 G94 M5 M9 T0 F0 S0]' % wcs, 'ok']})
                tool = make_audit_tool()
                tool.grbl.grbl_ser_port = fake
                tool.grbl._grbl_connected = True
                tool.on_grbl_zero(axis='x')
                run_worker(tool)
                self.assertEqual(fake.commands(), ['$G', 'G10 L20 %s X0' % slot, '?'])

    def test_bad_wcs_reply_sends_no_g10(self):
        fake = FakeGrbl(replies={'$G': ['garbage', 'ok']})
        tool = make_audit_tool()
        tool.grbl.grbl_ser_port = fake
        tool.grbl._grbl_connected = True
        tool.on_grbl_zero(axis='z')
        run_worker(tool)
        self.assertEqual(fake.commands(), ['$G', '?'])
        self.assertTrue(any('[ERROR_NOTCL]' in t for t in emitted(tool)))


class TestGrblHoming(unittest.TestCase):
    def test_stop_reset_home_ends_recovery(self):
        tool = make_audit_tool()
        fake = FakeGrbl()
        tool.grbl.grbl_ser_port = fake
        tool.grbl._grbl_connected = True
        tool.on_grbl_stop()
        tool.on_grbl_reset()
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertTrue(tool.grbl._grbl_reset_pending)
        run_worker(tool)  # the reset worker reads the banner: the stop needs Home
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_home')
        self.assertFalse(tool.grbl._grbl_reset_pending)
        tool.on_grbl_homing()
        run_worker(tool)
        self.assertIn('$H', fake.commands())
        self.assertIsNone(tool.grbl._grbl_recovery)
        self.assertFalse(tool.grbl._grbl_reset_pending)
        self.assertEqual(fake.commands()[-1], '?')


class TestResultPublication(unittest.TestCase):
    def _tool(self):
        storage = {
            1: {'point': Point(0.0, 0.0), 'geo': None, 'height': 0.5},
            2: {'point': Point(10.0, 0.0), 'geo': None, 'height': 0.5},
        }
        tool = make_audit_tool(storage=storage, heights_valid=False, cls=ToolLevelling)
        target = fake_job(obj_options={'name': 'job'})
        tool.levelling._al_target_name = 'job'
        tool.levelling._al_target_obj = target
        tool.app.collection.get_by_name.return_value = target
        tool.apply_autolevel = MagicMock()
        return tool, target

    def test_stale_generation_is_discarded(self):
        tool, target = self._tool()
        ctx = tool.levelling._al_capture_context()
        tool.levelling._al_bump_generation()
        tool.levelling._on_al_result_ready({'kind': 'probe', 'context': ctx, 'heights': {1: -0.1, 2: 0.2}})
        self.assertEqual(tool.levelling.al_voronoi_geo_storage[1]['height'], 0.5)
        self.assertFalse(tool.levelling.al_heights_valid)
        tool.apply_autolevel.assert_not_called()
        self.assertTrue(any('[WARNING_NOTCL]' in t for t in emitted(tool)))


    def test_incomplete_heights_are_not_published(self):
        tool, target = self._tool()
        tool.levelling.al_heights_valid = True
        ctx = tool.levelling._al_capture_context()
        tool.levelling._on_al_result_ready({'kind': 'probe', 'context': ctx, 'heights': {1: -0.1}})
        self.assertEqual(tool.levelling.al_voronoi_geo_storage[1]['height'], 0.5)
        self.assertFalse(tool.levelling.al_heights_valid)
        tool.apply_autolevel.assert_not_called()


class TestGrblProbeRun(unittest.TestCase):
    POINTS = {1: (0.0, 0.0), 2: (10.0, 0.0)}

    def _tool(self, fake, units='MM', heights_valid=False, old_height=0.0):
        storage = {k: {'point': Point(x, y), 'geo': None, 'height': old_height}
                   for k, (x, y) in self.POINTS.items()}
        tool = make_audit_tool(units=units, storage=storage, heights_valid=heights_valid)
        tool.grbl.grbl_ser_port = fake
        tool.grbl._grbl_connected = True
        target = fake_job(obj_options={'name': 'job'})
        tool.levelling._al_target_name = 'job'
        tool.levelling._al_target_obj = target
        tool.app.collection.get_by_name.return_value = target
        tool.ui.ptravelz_entry.get_value.return_value = 2.0
        tool.ui.feedrate_probe_entry.get_value.return_value = 600.0
        tool.ui.pdepth_entry.get_value.return_value = -1.0
        tool.levelling._al_on_height_map_ready = MagicMock()
        return tool, target

    def _run(self, tool):
        tool.on_grbl_autolevel()
        run_worker(tool)

    def _after_last_probe(self, fake):
        cmds = fake.commands()
        last = max(i for i, c in enumerate(cmds) if c.startswith('G38.2'))
        return cmds[last + 1:]

    # ---- success ----
    def test_success_publishes_heights_and_applies(self):
        fake = FakeGrbl(heights={(0.0, 0.0): -0.1, (10.0, 0.0): 0.2})
        tool, target = self._tool(fake)
        self._run(tool)
        self.assertAlmostEqual(tool.levelling.al_voronoi_geo_storage[1]['height'], -0.1)
        self.assertAlmostEqual(tool.levelling.al_voronoi_geo_storage[2]['height'], 0.2)
        self.assertTrue(tool.levelling.al_heights_valid)
        tool.levelling._al_on_height_map_ready.assert_called_once_with(target, ANY)
        self.assertIsNone(tool.grbl._grbl_op)
        self.assertIsNone(tool.grbl._grbl_recovery)
        after = [cmd for cmd in self._after_last_probe(fake) if not cmd.startswith('$')]
        self.assertEqual(after, ['?', 'G0 Z2.0000', 'G4 P0', '?'])
        self.assertNotIn('M2', fake.commands())


    # ---- preconditions: no motion ----
    def _assert_no_motion(self, fake):
        self.assertFalse(any(c.startswith('G0') or c.startswith('G38') for c in fake.commands()))

    def test_not_idle_sends_no_motion(self):
        fake = FakeGrbl(state='Alarm')
        tool, target = self._tool(fake)
        self._run(tool)
        self.assertEqual(fake.commands(), ['?'])
        self.assertTrue(any('Alarm' in t for t in emitted(tool)))


    def test_unconfirmed_modes_send_no_motion(self):
        for gc, message in (('G91 G94 M5', ''), ('G90 G94 M3', 'Stop the spindle'),
                            ('G90 G94', 'Stop the spindle'), ('G90 G91 G94 M5', ''),
                            ('G20 G90 G94 M5', ''), ('G90 G93 G94 M5', ''),
                            ('G90 G95 G94 M5', ''), ('G55 G90 G94 M5', '')):
            with self.subTest(gc=gc):
                fake = FakeGrbl(replies={'$G': ['[GC:G0 G54 G17 G21 %s]' % gc, 'ok']})
                tool, target = self._tool(fake)
                self._run(tool)
                self._assert_no_motion(fake)
                self.assertTrue(any(message in t for t in emitted(tool)))

    def test_grblhal_retracts_after_a_refused_probe(self):
        class BlockOnError(FakeGrbl):     # grblHAL: after an error each G-code line until an empty or $ line fails
            blocked = False
            refused = []

            def _answer(self, cmd):
                if cmd == '' or cmd.startswith('$'):
                    self.blocked = False
                    if cmd == '':
                        return self._send('ok')
                elif cmd != '?' and (self.blocked or cmd.startswith('G38.2')):
                    self.blocked = True
                    self.refused.append(cmd)
                    return self._send('error:9')
                super()._answer(cmd)

        fake = BlockOnError()
        tool, target = self._tool(fake)
        tool.grbl._grbl_grblhal = True
        self._run(tool)
        self.assertEqual(len(fake.refused), 1)
        self.assertIsNone(tool.grbl._grbl_recovery)

    def test_invalid_inputs_schedule_nothing(self):
        for field, value in (('pdepth_entry', float('nan')), ('feedrate_probe_entry', 'abc'),
                             ('pdepth_entry', 0.0), ('feedrate_probe_entry', 0.0),
                             ('ptravelz_entry', 0.0), ('ptravelz_entry', float('inf'))):
            fake = FakeGrbl()
            tool, target = self._tool(fake)
            getattr(tool.ui, field).get_value.return_value = value
            tool.on_grbl_autolevel()
            tool.app.worker_task.emit.assert_not_called()
            self.assertIsNone(tool.grbl._grbl_op)


    # ---- errors after the modes are confirmed ----
    def test_refused_move_retracts(self):
        fake = FakeGrbl(replies={'G0 X10': ['error:9']})
        tool, target = self._tool(fake)
        self._run(tool)
        self.assertEqual(fake.commands()[-3:], ['G0 Z2.0000', 'G4 P0', '?'])
        self.assertTrue(any('error:9' in t for t in emitted(tool)))
        self.assertIsNone(tool.grbl._grbl_recovery)
        tool.levelling._al_on_height_map_ready.assert_not_called()

    def test_recovery_after_an_error_never_lowers_z(self):
        fake = FakeGrbl(replies={'G0 X10': ['error:9']})
        original = fake._answer

        def answer(cmd):
            original(cmd)
            if cmd.startswith('G0 X10'):
                fake.z = 3.0        # above the clearance of 2

        fake._answer = answer
        tool, target = self._tool(fake)
        self._run(tool)
        after = fake.commands()[fake.commands().index('G0 X10.0000 Y0.0000') + 1:]
        self.assertFalse(any(c.startswith('G0 ') for c in after))
        self.assertIsNotNone(tool.grbl._grbl_recovery)

    def test_failed_retract_is_reported_and_needs_recovery(self):
        fake = FakeGrbl(replies={'G0 Z2': ['error:9']})
        tool, target = self._tool(fake)
        self._run(tool)
        self.assertEqual(fake.commands().count('G0 Z2.0000'), 2)
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertTrue(any('retract' in t.lower() for t in emitted(tool)))

    # ---- each probe must prove success ----
    def _assert_stopped_at_probe(self, tool, fake, probes=1):
        self.assertEqual(len([c for c in fake.commands() if c.startswith('G38.2')]), probes)
        self.assertEqual([c for c in self._after_last_probe(fake) if c != '!'], [])
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertFalse(tool.levelling.al_heights_valid)
        tool.levelling._al_on_height_map_ready.assert_not_called()

    def test_alarm_on_probe_stops(self):
        fake = FakeGrbl(replies={'G38.2': ['ALARM:4']})
        tool, target = self._tool(fake)
        self._run(tool)
        self._assert_stopped_at_probe(tool, fake)


    def test_probe_record_at_wrong_position_stops(self):
        fake = FakeGrbl(replies={'G38.2': ['[PRB:0.000,0.000,0.100:1]', 'ok']})

        def contact():
            if fake.commands()[-1].startswith('G38.2'):
                fake.z = 0.1

        fake.read_hook = contact
        tool, target = self._tool(fake)
        self._run(tool)
        self._assert_stopped_at_probe(tool, fake, probes=2)

    def test_stopped_position_behind_the_contact_is_not_published(self):
        # Downward probe to a contact at -0.8: stopping above it (+0.6) can not be
        # deceleration past the contact, but stopping below it (-0.9) can.
        for stopped, valid in ((0.6, False), (-0.9, True)):
            with self.subTest(stopped=stopped):
                fake = FakeGrbl(heights={(0.0, 0.0): -0.8, (10.0, 0.0): -0.8})
                original = fake._answer

                def answer(cmd):
                    original(cmd)
                    if cmd.startswith('G38.2') and fake.probe_count == 1:
                        fake.z = stopped

                fake._answer = answer
                tool, target = self._tool(fake)
                self._run(tool)
                if valid:
                    self.assertEqual(fake.probe_count, 2)
                    self.assertTrue(tool.levelling.al_heights_valid)
                    tool.levelling._al_on_height_map_ready.assert_called_once()
                else:
                    # the stopped position is read back ($G/$$/$#/?) before the hold
                    self.assertEqual(fake.probe_count, 1)
                    self.assertFalse([c for c in self._after_last_probe(fake)
                                      if c.startswith(('G0 ', 'G38'))])
                    self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
                    self.assertFalse(tool.levelling.al_heights_valid)
                    tool.levelling._al_on_height_map_ready.assert_not_called()

    def test_stopped_position_uses_the_report_resolution(self):
        # Reports in inches: 1 report step is 0.00254 mm, not the 0.001 mm step.
        for stopped, valid in ((-0.798, True), (0.6, False)):
            with self.subTest(stopped=stopped):
                fake = FakeGrbl(heights={(0.0, 0.0): -0.8, (10.0, 0.0): -0.8},
                                report_inches=True)
                original = fake._answer

                def answer(cmd):
                    original(cmd)
                    if cmd.startswith('G38.2') and fake.probe_count == 1:
                        fake.z = stopped

                fake._answer = answer
                tool, target = self._tool(fake)
                self._run(tool)
                if valid:
                    self.assertEqual(fake.probe_count, 2)
                    self.assertTrue(tool.levelling.al_heights_valid)
                    self.assertAlmostEqual(
                        tool.levelling.al_voronoi_geo_storage[1]['height'], -0.8, delta=0.0026)
                else:
                    self.assertEqual(fake.probe_count, 1)
                    self.assertFalse([c for c in self._after_last_probe(fake)
                                      if c.startswith(('G0 ', 'G38'))])
                    self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
                    self.assertFalse(tool.levelling.al_heights_valid)
                    tool.levelling._al_on_height_map_ready.assert_not_called()

    def test_a_contact_outside_the_probe_range_is_not_published(self):
        for z in (-99.0, 2.5):     # depth -1, travel Z 2
            with self.subTest(z=z):
                fake = FakeGrbl(replies={'G38.2': ['[PRB:0.000,0.000,%.3f:1]' % z, 'ok']})
                tool, target = self._tool(fake)
                self._run(tool)
                self._assert_stopped_at_probe(tool, fake)

    def test_timeout_holds_and_needs_recovery(self):
        fake = FakeGrbl(replies={'G38.2': []})
        tool, target = self._tool(fake)
        with patch('appPlugins.ToolGcodeSender.Sender.probe_timeout_s', return_value=0.05):
            self._run(tool)
        self._assert_stopped_at_probe(tool, fake)
        self.assertIn('!', fake.commands())


    # ---- recovery and ownership ----

    def test_cancel_between_steps_writes_nothing_after_stop(self):
        def hook():
            cmds = fake.commands()
            if cmds and cmds[-1].startswith('G0 X10') and '!' not in cmds:
                tool.on_grbl_stop()
        fake = FakeGrbl(read_hook=hook)
        tool, target = self._tool(fake)
        self._run(tool)
        cmds = fake.commands()
        self.assertEqual(cmds[cmds.index('!') + 1:], [])
        tool.levelling._al_on_height_map_ready.assert_not_called()


class TestGrblEdgeProbe(unittest.TestCase):
    def test_unreliable_report_units_prevent_motion(self):
        for settings in (['$13=1abc'], ['$13=1', '$13=0']):
            fake = AxisFakeGrbl(replies={'$$': settings + ['ok']})
            tool = self._tool(fake)
            tool.on_grbl_edge_probe()
            run_worker(tool)
            self.assertIn('$$', fake.commands())
            self.assertFalse(any(c.startswith(('G0', 'G38')) for c in fake.commands()))
            self.assertEqual(self._result(tool)['kind'], 'failed')

    def _tool(self, fake, units='MM'):
        tool = make_audit_tool(units=units)
        tool.grbl.grbl_ser_port = fake
        tool.grbl._grbl_connected = True
        tool.ui.check_mode_cb.get_value.return_value = False
        tool.ui.edge_probe_axis_radio.get_value.return_value = 'xplus'
        tool.ui.edge_probe_distance_entry.get_value.return_value = 5.0
        tool.ui.edge_probe_feed_entry.get_value.return_value = 100.0
        tool.ui.edge_probe_pulloff_entry.get_value.return_value = 1.0
        tool.ui.edge_probe_travelz_entry.get_value.return_value = 2.0
        return tool

    def _result(self, tool):
        return tool.edge_probe_result_sig.emit.call_args.args[0]

    def test_spindle_must_be_explicitly_off_before_motion(self):
        for spindle in ('M3 S10000', 'M4 S10000', '', 'M5.1', 'M5 M3', 'M5 M4', 'M5 M03', 'M5 M04'):
            with self.subTest(spindle=spindle):
                fake = AxisFakeGrbl(replies={
                    '$G': ['[GC:G0 G54 G17 G21 G90 G94 %s]' % spindle, 'ok']})
                tool = self._tool(fake)
                tool.on_grbl_edge_probe()
                run_worker(tool)
                self.assertEqual([c for c in fake.commands() if c.startswith(('G0', 'G38'))], [])
                self.assertEqual(self._result(tool)['kind'], 'failed')
                self.assertTrue(any('spindle' in text.lower() for text in emitted(tool)))


    def test_unit_change_while_queued_or_running_stops_subsequent_motion(self):
        for boundary in ('queued', 'G94', 'G38.2', 'G4 P0'):
            for owner in ('project', 'sender'):
                with self.subTest(boundary=boundary, owner=owner):
                    fake = AxisFakeGrbl()
                    tool = self._tool(fake)
                    changed_at = []

                    def change():
                        if owner == 'project':
                            tool.app.app_units = 'IN'
                        else:
                            tool.units = 'IN'
                        changed_at.append(len(fake.commands()))

                    def hook():
                        if not changed_at and fake.commands()[-1].startswith(boundary):
                            change()

                    tool.on_grbl_center_probe()
                    if boundary == 'queued':
                        change()
                    else:
                        fake.read_hook = hook
                    run_worker(tool)
                    self.assertTrue(changed_at)
                    subsequent = fake.commands()[changed_at[0]:]
                    self.assertEqual([c for c in subsequent if c.startswith(('G0', 'G38'))], [])
                    self.assertEqual(self._result(tool)['kind'], 'failed')
                    self.assertIsNone(tool.grbl._grbl_op)
                    self.assertTrue(any('units' in text.lower() for text in emitted(tool)))

    def test_initial_contact_or_incremental_mode_blocks_edge_motion(self):
        for initial in (True, False):
            with self.subTest(initial=initial):
                fake = AxisFakeGrbl()
                original = fake._answer

                def answer(cmd):
                    if initial and cmd == '?':
                        fake._send('<Idle|MPos:0,0,0|Pn:P>')
                    elif cmd == '$G' and any(c.startswith('G38') for c in fake.commands()):
                        fake._send('[GC:G0 G54 G17 G21 G91 G94 M5]', 'ok')
                    else:
                        original(cmd)

                fake._answer = answer
                tool = self._tool(fake)
                tool.on_grbl_edge_probe()
                run_worker(tool)
                moves = [c for c in fake.commands() if c.startswith(('G0 ', 'G38'))]
                self.assertEqual(moves, [] if initial else ['G38.2 X5.0000 F100.0000'])
                self.assertEqual(self._result(tool)['kind'], 'failed')

    def test_directional_contact_is_published_in_work_units(self):
        fake = AxisFakeGrbl()
        tool = self._tool(fake)
        tool.on_grbl_edge_probe()
        run_worker(tool)
        result = self._result(tool)
        self.assertEqual(result['kind'], 'edge')
        self.assertEqual(result['contact'], (5.0, 0.0, 0.0))
        self.assertIn('G38.2 X5.0000 F100.0000', fake.commands())
        self.assertIn('G0 X4.0000', fake.commands())
        self.assertIsNone(tool.grbl._grbl_recovery)


    def test_horizontal_contact_must_keep_z_within_report_resolution(self):
        for z, kind in ((0.001, 'edge'), (1.0, 'failed')):
            with self.subTest(z=z):
                fake = AxisFakeGrbl(machine_offset=(0.0, 0.0, z))
                tool = self._tool(fake)
                tool.on_grbl_edge_probe()
                run_worker(tool)
                self.assertEqual(self._result(tool)['kind'], kind)

    def test_centre_is_the_midpoint_of_opposed_contacts(self):
        fake = AxisFakeGrbl(edges={'xplus': 3.2, 'xminus': -3.8, 'yplus': 2.5, 'yminus': -1.5})
        tool = self._tool(fake)
        tool.on_grbl_center_probe()
        run_worker(tool)
        result = self._result(tool)
        self.assertEqual(result['kind'], 'center')
        self.assertAlmostEqual(result['center'][0], -0.3, places=4)
        self.assertAlmostEqual(result['center'][1], 0.5, places=4)
        self.assertEqual(set(result['contacts']), {'xplus', 'xminus', 'yplus', 'yminus'})
        self.assertEqual(fake.commands().count('G38.2 X5.0000 F100.0000'), 1)
        self.assertEqual(fake.commands().count('G38.2 X-5.0000 F100.0000'), 1)
        self.assertEqual(fake.commands().count('G38.2 Y5.0000 F100.0000'), 1)
        self.assertEqual(fake.commands().count('G38.2 Y-5.0000 F100.0000'), 1)

    def test_unattained_lift_stops_before_the_lateral_return(self):
        fake = AxisFakeGrbl(edges={'xplus': 3.0, 'xminus': -3.0, 'yplus': 3.0, 'yminus': -3.0})
        original = fake._answer

        def answer(cmd):
            original(cmd)
            if cmd.startswith('G0 Z'):
                fake.z = 0.0        # the lift is acknowledged but never attained

        fake._answer = answer
        tool = self._tool(fake)
        tool.on_grbl_center_probe()
        run_worker(tool)
        result = self._result(tool)
        self.assertEqual(result['kind'], 'failed')
        self.assertNotIn('center', result)
        self.assertEqual(fake.probe_count, 1)
        self.assertNotIn('G0 X0.0000 Y0.0000', fake.commands())

    def test_stopped_position_behind_the_contact_is_not_published(self):
        # xplus contact at 3.0: stopping at 2.5 is behind it, stopping at 3.4 is
        # ordinary deceleration past it in the probing direction.
        for stopped, valid in ((2.5, False), (3.4, True)):
            with self.subTest(stopped=stopped):
                fake = AxisFakeGrbl(edges={'xplus': 3.0})
                original = fake._answer

                def answer(cmd):
                    original(cmd)
                    if cmd.startswith('G38.2'):
                        fake.x = stopped

                fake._answer = answer
                tool = self._tool(fake)
                tool.on_grbl_edge_probe()
                run_worker(tool)
                result = self._result(tool)
                if valid:
                    self.assertEqual(result['kind'], 'edge')
                    self.assertEqual(result['contact'], (3.0, 0.0, 0.0))
                else:
                    self.assertEqual(result['kind'], 'failed')
                    self.assertEqual(fake.probe_count, 1)
                    self.assertNotIn('G0 X2.0000', fake.commands())

    def test_cancel_between_contacts_publishes_no_partial_result(self):
        fake = AxisFakeGrbl(edges={'xplus': 3.2, 'xminus': -3.8, 'yplus': 2.5, 'yminus': -1.5})
        tool = self._tool(fake)

        def hook():
            cmds = fake.commands()
            if cmds and cmds[-1].startswith('G4 P0') and any(c.startswith('G38.2') for c in cmds) \
                    and '!' not in cmds:
                tool.on_grbl_stop()

        fake.read_hook = hook
        tool.on_grbl_center_probe()
        run_worker(tool)
        result = self._result(tool)
        self.assertEqual(result['kind'], 'failed')
        self.assertNotIn('center', result)
        self.assertEqual(fake.commands()[fake.commands().index('!') + 1:], [])


    def test_off_centre_start_pulls_off_to_the_start_not_the_opposite_wall(self):
        fake = MovingAxisFakeGrbl(edges={'xplus': 0.4})
        fake.x = 0.2
        tool = self._tool(fake)
        tool.on_grbl_edge_probe()
        run_worker(tool)
        self.assertEqual(self._result(tool)['kind'], 'edge')
        self.assertIn('G0 X0.2000', fake.commands())
        self.assertNotIn('G0 X-0.8000', fake.commands())


    def test_nonzero_wcs_and_inch_report_convert_to_work_units(self):
        fake = OffsetAxisFakeGrbl(edges={'xplus': 3.2}, offset=(10.0, 20.0, 0.0),
                                  report_inches=True)
        tool = self._tool(fake)
        tool.on_grbl_edge_probe()
        run_worker(tool)
        result = self._result(tool)
        self.assertEqual(result['kind'], 'edge')
        # GRBL's four-place inch report is quantized to 0.00254 mm.
        self.assertAlmostEqual(result['contact'][0], 3.2, delta=0.0026)
        self.assertAlmostEqual(result['contact'][1], 0.0, delta=0.0026)
        self.assertAlmostEqual(result['contact'][2], 0.0, delta=0.0026)
        self.assertIn('G21', fake.commands())
        self.assertTrue(any(c.startswith('G0 X2.2') for c in fake.commands()))

    def test_a_recoverable_failure_restores_the_original_modes_after_the_retract(self):
        fake = ModalFakeGrbl(distance='G91', feed='G93', fail_on='G0 X4.0000')
        fake.units_word = 'G20'
        tool = self._tool(fake)
        tool.on_grbl_edge_probe()
        run_worker(tool)
        commands = fake.commands()
        self.assertEqual(self._result(tool)['kind'], 'failed')
        self.assertIsNone(tool.grbl._grbl_recovery)
        self.assertEqual([c for c in commands if c in ('G20', 'G21', 'G90', 'G91', 'G93', 'G94')],
                         ['G21', 'G90', 'G94', 'G20', 'G91', 'G93'])
        self.assertLess(commands.index('G0 Z2.0000'), commands.index('G20'))

    def test_an_alarm_with_changed_modes_requires_reset_and_restores_nothing(self):
        fake = ModalFakeGrbl(distance='G91', feed='G93', fail_probe_at=1)
        fake.units_word = 'G20'
        tool = self._tool(fake)
        tool.on_grbl_edge_probe()
        run_worker(tool)
        self.assertEqual(self._result(tool)['kind'], 'failed')
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertEqual([c for c in fake.commands() if c in ('G20', 'G91', 'G93')], [])
        self.assertTrue(any('not restored' in text and 'Reset' in text for text in emitted(tool)))


class TestSignalsOnce(unittest.TestCase):

    def test_machine_safety_stops_every_controller(self):
        from appCommon import MachineSafety
        tool = make_audit_tool()
        fake = FakeGrbl()
        tool.grbl.grbl_ser_port = fake
        tool.grbl._grbl_connected = True
        failing = MagicMock(side_effect=RuntimeError('broken controller'))
        for stopper in (failing, tool.stop_machine):
            MachineSafety.register(stopper)
            self.addCleanup(MachineSafety.unregister, stopper)
        MachineSafety.stop_all()  # a failing stop function does not stop the others
        self.assertEqual(fake.written[-2:], [b'!', b'\x18'])
        self.assertFalse(fake.is_open)


class TestTargetOwnership(unittest.TestCase):
    @staticmethod
    def target(name='job_a', **options):
        opts = {'type': 'Geometry', 'name': name}
        opts.update(options)
        return fake_job(is_segmented_gcode=True, obj_options=opts)

    def _tool(self, owner_name, owner_obj, new_name, new_obj):
        storage = {1: {'point': Point(0.0, 0.0), 'geo': None, 'height': 0.3}}
        tool = make_audit_tool(storage=storage, heights_valid=True)
        tool.levelling.al_bilinear_geo_storage = [(0.0, 0.0, 0.0)]
        tool.levelling.probing_gcode_text = 'OLD'
        tool.levelling._al_target_name = owner_name
        tool.levelling._al_target_obj = owner_obj
        tool.ui.object_combo.currentText.return_value = new_name
        tool.app.collection.get_by_name.return_value = new_obj
        tool.levelling._new_probing_shapes = MagicMock()
        tool.levelling._update_mode_radio_ui = MagicMock()
        tool.levelling._update_method_radio_ui = MagicMock()
        tool.levelling.show_probing_geo = MagicMock()
        return tool

    def test_other_object_clears_probe_data(self):
        a = self.target('job_a')
        tool = self._tool('job_a', a, 'job_b', self.target('job_b'))
        tool.on_object_changed()
        self.assertEqual(tool.levelling.al_voronoi_geo_storage, {})
        self.assertEqual(tool.levelling.al_bilinear_geo_storage, [])
        self.assertFalse(tool.levelling.al_heights_valid)
        self.assertEqual(tool.levelling.probing_gcode_text, '')
        self.assertIsNone(tool.levelling._al_target_name)
        self.assertEqual(tool.levelling._al_generation, 1)


class TestPolygonsAndAdd(unittest.TestCase):

    def test_excellon_single_polygon_is_checked(self):
        tool = make_audit_tool()
        hole = Point(0.0, 0.0).buffer(0.5)
        exc = SimpleNamespace(kind='excellon', obj_options={'plot': True}, solid_geometry=hole)
        tool.app.collection.get_list.return_value = [exc]
        tool.ui.avoid_exc_combo.get_value.return_value = 'drills'
        tool.app.collection.get_by_name.return_value = exc
        result = tool.levelling.check_point_over_excellon(Point(0.0, 0.0).buffer(0.1), True)
        self.assertFalse(result.is_empty)


class ConnectionPort(FakeGrbl):
    def __init__(self, replies=(), fail_dtr=False):
        super().__init__()
        self.handshake = list(replies)
        self.fail_dtr = fail_dtr
        self.read_hook = None
        self.read_count = 0
        self.reset_count = 0
        self.close_count = 0

    def open(self):
        self.is_open = True

    def write(self, data):
        # Handshake responses are supplied explicitly, including silent/no-answer cases.
        if data in (b'?', b'\x80') and not self.read_count:
            self.written.append(data)
            return
        super().write(data)

    @property
    def dtr(self):
        return True

    @dtr.setter
    def dtr(self, value):
        if self.fail_dtr:
            raise OSError('DTR unavailable')

    @property
    def in_waiting(self):
        return sum(len(line) for line in self.handshake) if not self.read_count else super().in_waiting

    def read(self, size):
        if self.read_count:
            return super().read(size)
        self.read_count += 1
        if self.read_hook is not None:
            self.read_hook()
        data = b''.join(self.handshake)
        self.handshake = []
        self.rx.insert(0, data[size:])
        return data[:size]

    def reset_input_buffer(self):
        self.reset_count += 1
        super().reset_input_buffer()

    def close(self):
        self.close_count += 1
        super().close()


def connect(tool, port, callbacks):
    tool.ui.com_list_combo.currentText.return_value = 'COM3'
    tool.ui.baudrates_list_combo.currentText.return_value = '115200'
    with patch.object(sg_module.serial, 'serial_for_url', return_value=port) as opened, \
            patch('appPlugins.ToolGcodeSender.Sender.QtCore.QTimer.singleShot',
                  side_effect=lambda delay, callback: callbacks.append(callback)):
        tool.on_grbl_connect()
        ticks = iter(range(10000))  # the 1.0 s read loop of the connect worker runs on a fake clock
        with patch('appPlugins.ToolGcodeSender.Sender.time.monotonic', side_effect=lambda: next(ticks) * 0.25):
            tool.app.worker_task.emit.call_args.args[0]['fcn']()
    return opened


class TestConnectionRed:
    def test_failed_handshake_read_blocks_motion_after_reconnect(self):
        tool = make_audit_tool()
        callbacks = []
        port = ConnectionPort([b'ok\r\n'])
        port.read_hook = MagicMock(side_effect=OSError('handshake read failed'))
        connect(tool, port, callbacks)
        connect(tool, ConnectionPort([b'ok\r\n']), callbacks)
        tool.grbl._grbl_identity_pending = False
        assert tool.grbl._grbl_port_ready()
        assert tool.grbl._grbl_reserve('move', motion=True) is None


    def test_handshake_alarm_latches_recovery_even_after_ok(self):
        tool = make_audit_tool()
        callbacks = []
        connect(tool, ConnectionPort([b'ok\r\n', b'ALARM:4\r\n']), callbacks)
        assert tool.grbl._grbl_recovery is not None
        assert tool.grbl._grbl_reserve('probe', motion=True) is None


def run_home(tool):
    if tool.grbl._grbl_identity_pending:
        op = tool.grbl._grbl_reserve('units')
        tool._grbl_read_after_connect(op)
        tool.grbl._grbl_release(op)
    tool.on_grbl_homing()
    if not tool.app.worker_task.emit.call_args_list:
        return
    ticks = iter(range(100000))
    with patch('appPlugins.Common.grbl.grbl_client.time.monotonic', side_effect=lambda: next(ticks) / 10), \
            patch('appPlugins.Common.grbl.grbl_client.time.sleep'):
        run_worker(tool)


class TestFragmentedHandshake:
    BANNER = b"Grbl 1.1h ['$' for help]\r\n"

    def test_banner_retires_dirty_stream_for_home(self):
        tool = make_audit_tool()
        tool.grbl._grbl_recovery = 'needs_reset'
        tool.grbl._grbl_stream_dirty = True
        port = ConnectionPort([self.BANNER])
        port.replies['$I'] = ['[VER:1.1h]', '[OPT:V,15,128]', 'ok']
        connect(tool, port, [])
        run_home(tool)
        assert '$H' in port.commands()
        assert not tool.grbl._grbl_stream_dirty
        assert tool.grbl._grbl_recovery is None

    def test_clean_handshake_alarm_offers_home(self):
        tool = make_audit_tool()
        connect(tool, ConnectionPort([b'<Alarm|MPos:0,0,0>\r\n']), [])
        assert tool.grbl._grbl_recovery == 'needs_home'

    def test_fragmented_alarm_after_banner_blocks_home(self):
        tool = make_audit_tool()
        tool.grbl._grbl_recovery = 'needs_reset'
        port = ConnectionPort([self.BANNER, b'AL'])
        callbacks = []
        connect(tool, port, callbacks)
        assert tool.grbl._grbl_rx_buffer == b'AL'
        assert tool.grbl._grbl_rx_port is port
        port.handshake = []
        port.rx.append(b'ARM:9\r\n')
        run_home(tool)
        assert '$H' not in port.commands()
        assert tool.grbl._grbl_recovery == 'needs_reset'


class TestNetworkConnection:
    def make_tool(self):
        tool = make_audit_tool()
        tool.ui.controller_combo.currentData.return_value = 'grblhal'
        tool.ui.connection_combo.currentData.return_value = 'network'
        tool.ui.network_host_entry.get_value.return_value = ' localhost '
        tool.ui.network_port_entry.get_value.return_value = 23
        tool.connect_result_sig = MagicMock()
        return tool


    def test_invalid_network_endpoints_never_schedule_open(self):
        for host, port in (('', 23), ('host/path', 23), ('host?x', 23), ('user@host', 23),
                           ('host\n', 23), ('socket://host', 23), ('host', 0), ('host', 65536),
                           ('host', '1.5'), ('::1%eth0?logging=debug', 23)):
            tool = self.make_tool()
            tool.ui.network_host_entry.get_value.return_value = host
            tool.ui.network_port_entry.get_value.return_value = port
            tool.on_grbl_connect()
            tool.app.worker_task.emit.assert_not_called()


class PrecisionGrbl(FakeGrbl):
    def __init__(self, offset=(0.0, 0.0, 0.0), coarse=-0.1, fine=-0.12, **kwargs):
        super().__init__(**kwargs)
        self.offset = offset
        self.coarse = coarse
        self.fine = fine

    def _answer(self, cmd):
        if cmd == '$#':
            self._send('[G54:%.4f,%.4f,%.4f]' % tuple(self._report(v) for v in self.offset),
                       '[G92:0,0,0]', '[TLO:0]', 'ok')
        elif cmd.startswith('G38.2') and self.fail_probe_at != self.probe_count + 1:
            self.probe_count += 1
            z = self.coarse if self.probe_count % 2 else self.fine
            self.z = z
            self._send('[PRB:%.4f,%.4f,%.4f:1]' % (
                self._report(self.x + self.offset[0]), self._report(self.y + self.offset[1]),
                self._report(z + self.offset[2])), 'ok')
        else:
            super()._answer(cmd)


class TestPrecisionProbing(unittest.TestCase):
    def tool(self, fake=None, units='MM'):
        fake = fake or PrecisionGrbl()
        tool, target = TestGrblProbeRun()._tool(fake, units=units)
        tool.ui.precision_probe_cb.get_value.return_value = True
        tool.ui.precision_feed_entry.get_value.return_value = 10.0
        tool.ui.precision_retract_entry.get_value.return_value = 0.5
        return tool, target, fake

    def run_probe(self, tool):
        tool.on_grbl_autolevel()
        run_worker(tool)

    def test_probe_accounts_for_motor_steps_only_when_known(self):
        for x, setting, actual, safe in (
                (10.0018, ['$100=250'], 10.000, True),
                (10.0022, ['$100=250'], 10.004, True),
                (10.0018, [], 10.000, False),
                (10.0018, ['$100=250', '$100=500'], 10.000, False),
                (10.0018, ['$100=250'], 10.008, False)):
            with self.subTest(x=x, setting=setting, actual=actual):
                fake = FakeGrbl(replies={'$$': ['$13=0', *setting, 'ok']})
                original = fake._answer

                def answer(cmd):
                    if cmd == '?':
                        fake._send('<Idle|MPos:%.3f,0,%.3f|WCO:0,0,0>' % (fake.x, fake.z))
                    else:
                        original(cmd)
                        if cmd.startswith('G0 X'):
                            fake.x = actual

                fake._answer = answer
                run = TestGrblProbeRun()
                run.POINTS = {1: (x, 0.0)}
                tool, target = run._tool(fake)
                self.run_probe(tool)
                if safe:
                    tool.levelling._al_on_height_map_ready.assert_called_once()
                else:
                    self.assertEqual(fake.probe_count, 0)
                    self.assertIn('!', fake.commands())

    def test_changed_motor_steps_stop_the_run(self):
        tool, target, fake = self.tool()
        fake.replies['$$'] = ['$13=0', '$100=250', 'ok']
        original = fake._answer

        def answer(cmd):
            original(cmd)
            if cmd.startswith('G38.2'):
                fake.replies['$$'] = ['$13=0', '$100=100', 'ok']

        fake._answer = answer
        self.run_probe(tool)
        self.assertEqual(fake.probe_count, 1)
        self.assertNotIn('G0 X10.0000 Y0.0000', fake.commands())
        tool.levelling._al_on_height_map_ready.assert_not_called()

    def test_precision_retract_must_lift(self):
        for case, retract, settings, z_after_contact in (
                ('the tool is already above the retract height', 0.5, [], 1.0),
                ('the retract did not move the tool up', 0.04, ['$102=10'], None)):
            with self.subTest(case):
                tool, target, fake = self.tool()
                tool.ui.precision_retract_entry.get_value.return_value = retract
                fake.replies['$$'] = ['$13=0', *settings, 'ok']
                original = fake._answer

                def answer(cmd):
                    before = fake.z
                    original(cmd)
                    if cmd.startswith('G38.2') and z_after_contact is not None:
                        fake.z = z_after_contact
                    elif cmd == 'G0 Z-0.0600':
                        fake.z = before

                fake._answer = answer
                self.run_probe(tool)
                self.assertEqual(fake.probe_count, 1)
                if z_after_contact is not None:
                    self.assertNotIn('G0 Z0.4000', fake.commands())
                else:
                    self.assertIn('G0 Z-0.0600', fake.commands())
                tool.levelling._al_on_height_map_ready.assert_not_called()

    def test_stopped_position_behind_the_contact_is_not_published(self):
        # Stopping at 0 is above both contacts (-0.1 coarse, -0.12 fine) but below
        # the retract and clearance heights the old checks compared against.
        for stage, probes in ((1, 1), (2, 2)):
            with self.subTest(stage=stage):
                tool, target, fake = self.tool()
                original = fake._answer

                def answer(cmd):
                    original(cmd)
                    if cmd.startswith('G38.2') and fake.probe_count == stage:
                        fake.z = 0.0

                fake._answer = answer
                self.run_probe(tool)
                self.assertEqual(fake.probe_count, probes)
                if stage == 1:
                    self.assertNotIn('G0 Z0.4000', fake.commands())
                self.assertEqual(fake.commands().count('G0 Z2.0000'), 1)
                self.assertNotIn('G0 X10.0000 Y0.0000', fake.commands())
                self.assertFalse(tool.levelling.al_heights_valid)
                tool.levelling._al_on_height_map_ready.assert_not_called()

    def test_active_probe_pin_blocks_the_move_and_the_map(self):
        for case in ('before the XY move', 'after the last retract'):
            with self.subTest(case):
                tool, target, fake = self.tool()
                tool.ui.precision_probe_cb.get_value.return_value = False
                original, send = fake._answer, fake._send
                pin = []

                def answer(cmd):
                    original(cmd)
                    lifts = fake.commands().count('G0 Z2.0000')
                    if case == 'before the XY move' and cmd == '$G' and lifts == 1:
                        pin.append(True)
                    elif case == 'after the last retract' and cmd == 'G0 Z2.0000' and fake.probe_count == 2:
                        pin.append(True)

                def report(*lines):
                    if pin and lines[0].startswith('<'):
                        lines = (lines[0][:-1] + '|Pn:P>',)
                    send(*lines)

                fake._answer, fake._send = answer, report
                self.run_probe(tool)
                if case == 'before the XY move':
                    self.assertFalse(any(c.startswith('G0 X') for c in fake.commands()))
                else:
                    self.assertEqual(fake.probe_count, 2)
                tool.levelling._al_on_height_map_ready.assert_not_called()

    def test_two_modal_reports_refuse_probing(self):
        fake = PrecisionGrbl(replies={'$G': ['[GC:G0 G54 G17 G21 G90 G94 M5]', '[GC:G91]', 'ok']})
        tool, target, fake = self.tool(fake)
        self.run_probe(tool)
        self.assertEqual(fake.probe_count, 0)
        self.assertFalse(any(c.startswith('G0 ') for c in fake.commands()))

    def test_report_offset_that_contradicts_the_stored_one_moves_nothing(self):
        fake = PrecisionGrbl(replies={'?': ['<Idle|MPos:0,0,2|WCO:0,0,1>']})
        tool, target, fake = self.tool(fake)
        self.run_probe(tool)
        self.assertIn('$#', fake.commands())
        self.assertFalse(any(c.startswith(('G0 ', 'G38')) for c in fake.commands()))

    def test_independently_rounded_probe_offsets(self):
        # Each of G54, G92 and TLO rounds to zero; their sum does not.
        for inches, offset, extra, safe in (
                (True, 3 * 0.00004 * 25.4, '', True),
                (True, 3 * 0.00004 * 25.4, '|WCO:0,0,0.0001|WPos:0,0,0.0787', True),
                (False, 3 * 0.00049, '|WCO:0,0,0.001', True),
                (True, 3 * 0.00004 * 25.4, '|WCO:0,0,0.0000', False),
                (True, 3 * 0.00004 * 25.4, '|WPos:0,0,0.0786', False),
                (True, 0.0003 * 25.4, '', False)):
            with self.subTest(inches=inches, offset=offset, extra=extra):
                fake = FakeGrbl(report_inches=inches)
                fake.offset = (0, 0, offset)
                original = fake._send

                def send(*lines):
                    if lines[0].startswith('<Idle') and fake.z == 2 and fake.x == 0:
                        lines = (lines[0][:-1] + extra + '>',)
                    original(*lines)

                fake._send = send
                tool, target = TestGrblProbeRun()._tool(fake)
                self.run_probe(tool)
                if safe:
                    self.assertEqual(fake.probe_count, 2)
                    tool.levelling._al_on_height_map_ready.assert_called_once()
                else:
                    self.assertFalse(any(c.startswith('G0 X') for c in fake.commands()))
                    self.assertIn('!', fake.commands())

    def test_unconfirmed_motion_stops_before_dependent_move(self):
        for move, contacts, report in (
                ('G0 Z2', 0, 'WPos:0,0,0.1'),
                ('G0 X10', 1, 'WPos:4,0,2'),
                ('G0 X0', 0, 'WPos:0,0,1'),
                ('G0 X0', 0, 'FS:0,0'),
                ('G0 X0', 0, 'WPos:0,0,2|MPos:4,0,2'),
                ('G0 X0', 0, 'MPos:4,0,2|MPos:0,0,2'),
                ('G0 X0', 0, 'MPos:0,0,2|WCO:0,0,1'),
                ('G0 Z0.4000', 1, 'WPos:0,0,0.1'),
                ('G0 Z2', 2, 'WPos:10,0,0.1')):
            with self.subTest(move=move, contacts=contacts, report=report):
                tool, target, fake = self.tool()
                tool.ui.precision_probe_cb.get_value.return_value = move == 'G0 Z0.4000'
                fake.replies['$$'] = ['$13=0', '$102=5', 'ok']       # the coarsest motor steps that probing accepts
                original = fake._answer

                def answer(cmd):
                    original(cmd)
                    if cmd.startswith(move) and fake.probe_count == contacts:
                        fake.replies['?'] = ['<Idle|%s>' % report]

                fake._answer = answer
                self.run_probe(tool)
                self.assertEqual(fake.probe_count, contacts)
                self.assertIn('!', fake.commands())
                if move == 'G0 Z2' and not contacts:
                    self.assertFalse(any(c.startswith('G0 X') for c in fake.commands()))
                tool.levelling._al_on_height_map_ready.assert_not_called()

    def test_ordinary_probe_requires_clearance_before_next_point(self):
        # the last case: a contact at the clearance, and the machine stops 1 report step below it
        for contact, stopped in ((2.0, 2.0), (2.01, 2.01), (2.0, 1.999)):
            fake = PrecisionGrbl(coarse=contact)
            original = fake._answer

            def answer(cmd):
                original(cmd)
                if cmd.startswith('G38.2'):
                    fake.z = stopped

            fake._answer = answer
            tool, target = TestGrblProbeRun()._tool(fake)
            self.run_probe(tool)
            self.assertEqual(fake.probe_count, 1)
            self.assertNotIn('G0 X10.0000 Y0.0000', fake.commands())
            tool.levelling._al_on_height_map_ready.assert_not_called()

    def test_stuck_probe_blocks_next_contact_and_lateral_motion(self):
        for precision, contact in ((False, 1), (True, 1), (True, 2)):
            with self.subTest(precision=precision, contact=contact):
                tool, target, fake = self.tool()
                tool.ui.precision_probe_cb.get_value.return_value = precision
                original = fake._answer

                def answer(cmd):
                    if cmd == '?' and fake.probe_count >= contact:
                        fake._send('<Idle|MPos:0,0,1|Pn:P>')
                    else:
                        original(cmd)

                fake._answer = answer
                self.run_probe(tool)
                self.assertEqual(fake.probe_count, contact)
                self.assertNotIn('G0 X10.0000 Y0.0000', fake.commands())
                tool.levelling._al_on_height_map_ready.assert_not_called()

    def test_sequence_publishes_only_fine_after_final_retract(self):
        tool, target, fake = self.tool()
        self.run_probe(tool)
        commands = fake.commands()
        self.assertEqual(fake.probe_count, 4)
        probes = [c for c in commands if c.startswith('G38.2')]
        self.assertEqual(probes, ['G38.2 Z-1.0000 F600.0000', 'G38.2 Z-1.0000 F10.0000'] * 2)
        first = commands.index(probes[0])
        fine = commands.index(probes[1])
        self.assertIn('G0 Z0.4000', commands[first + 1:fine])
        self.assertEqual(commands[fine - 2:fine], ['G4 P0', '?'])
        lateral = commands.index('G0 X10.0000 Y0.0000')
        self.assertIn('G0 Z2.0000', commands[fine + 1:lateral])
        self.assertNotIn('G91', commands)
        self.assertTrue(tool.levelling.al_heights_valid)
        self.assertEqual([v['height'] for v in tool.levelling.al_voronoi_geo_storage.values()], [-0.12, -0.12])
        tool.levelling._al_on_height_map_ready.assert_called_once_with(target, ANY)
        self.assertEqual(sum(c.args[0]['kind'] == 'probe'
                             for c in tool.al_result_ready_sig.emit.call_args_list), 1)
        self.assertEqual(commands[-3:], ['G0 Z2.0000', 'G4 P0', '?'])

    def test_work_offset_is_removed_before_contact_relative_retract(self):
        tool, target, fake = self.tool(PrecisionGrbl(offset=(10, 20, 30)))
        self.run_probe(tool)
        self.assertIn('G0 Z0.4000', fake.commands())
        self.assertNotIn('G0 Z30.4000', fake.commands())
        self.assertTrue(tool.levelling.al_heights_valid)
        self.assertAlmostEqual(tool.levelling.al_voronoi_geo_storage[1]['height'], -0.12)


    def test_precision_retract_must_exceed_report_step_after_rounding(self):
        for units, inches, retract, probes in (('MM', False, 0.0002, 0), ('MM', False, 0.001, 0),
                                              ('MM', False, 0.00104, 0), ('MM', True, 0.002, 0),
                                              ('IN', False, 0.0001, 4), ('IN', True, 0.0001, 0)):
            with self.subTest(units=units, inches=inches, retract=retract):
                tool, target, fake = self.tool(PrecisionGrbl(report_inches=inches), units)
                tool.ui.precision_retract_entry.get_value.return_value = retract
                self.run_probe(tool)
                self.assertEqual(fake.probe_count, probes)
                self.assertEqual(tool.levelling.al_heights_valid, probes == 4)

    def test_inch_units_and_inch_reports(self):
        for units, report_inches in (('MM', True), ('IN', False), ('IN', True)):
            with self.subTest(units=units, report_inches=report_inches):
                tool, target, fake = self.tool(PrecisionGrbl(report_inches=report_inches), units)
                self.run_probe(tool)
                self.assertTrue(tool.levelling.al_heights_valid)
                # GRBL's four-place inch report is quantized to 0.00254 mm.
                resolution = 0.00254 if report_inches and units == 'MM' else 0.0001
                self.assertAlmostEqual(tool.levelling.al_voronoi_geo_storage[1]['height'], -0.12, delta=resolution / 2)

    def test_fast_or_fine_failure_never_publishes_or_moves_laterally(self):
        for stage in (1, 2):
            with self.subTest(stage=stage):
                tool, target, fake = self.tool(PrecisionGrbl(fail_probe_at=stage))
                self.run_probe(tool)
                self.assertFalse(tool.levelling.al_heights_valid)
                self.assertEqual(fake.probe_count, stage)
                self.assertNotIn('G0 X10.0000 Y0.0000', fake.commands())
                self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
                tool.levelling._al_on_height_map_ready.assert_not_called()


    def test_invalid_precision_settings_schedule_no_motion(self):
        for field, value in (
                ('precision_feed_entry', 0), ('precision_feed_entry', -1),
                ('precision_feed_entry', 601), ('precision_feed_entry', float('nan')),
                ('precision_feed_entry', 'bad'), ('precision_feed_entry', 0.00001),
                ('precision_retract_entry', 0), ('precision_retract_entry', -1),
                ('precision_retract_entry', float('inf')), ('precision_retract_entry', 4),
                ('precision_retract_entry', 0.00001)):
            with self.subTest(field=field, value=value):
                tool, target, fake = self.tool()
                getattr(tool.ui, field).get_value.return_value = value
                tool.on_grbl_autolevel()
                tool.app.worker_task.emit.assert_not_called()
                self.assertEqual(fake.commands(), [])

    def test_contact_bounds_prevent_unsafe_intermediate_retract(self):
        for coarse in (-1.1, 1.8, 2.1):
            with self.subTest(coarse=coarse):
                tool, target, fake = self.tool(PrecisionGrbl(coarse=coarse))
                self.run_probe(tool)
                self.assertEqual(fake.probe_count, 1)
                self.assertFalse(tool.levelling.al_heights_valid)
                self.assertNotIn('G0 X10.0000 Y0.0000', fake.commands())
                self.assertTrue(any('clearance' in text.lower() or 'probe_invalid' in text
                                    for text in emitted(tool)))

    def test_changed_frame_between_touches_holds_without_guessed_retract(self):
        tool, target, fake = self.tool()
        original = fake._answer

        def answer(cmd):
            if cmd == '$G' and fake.probe_count:
                fake._send('[GC:G0 G55 G17 G21 G90 G94]', 'ok')
            else:
                original(cmd)

        fake._answer = answer
        self.run_probe(tool)
        self.assertEqual(fake.probe_count, 1)
        self.assertNotIn('G0 Z0.4000', fake.commands())
        self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
        self.assertFalse(tool.levelling.al_heights_valid)


    def test_invalid_fine_measurements_never_publish(self):
        for record in ('[PRB:0,0,-0.12:0]', '[PRB:nan,0,0:1]', '[PRB:0,0,-2:1]',
                       '[PRB:0,0,0.8:1]', '[PRB:10,0,-0.12:1]', '',
                       '[PRB:0,0,-0.12:1]\n[PRB:0,0,-0.12:1]'):
            with self.subTest(record=record):
                tool, target, fake = self.tool()
                original = fake._answer

                def answer(cmd):
                    if cmd.startswith('G38.2') and fake.probe_count == 1:
                        fake.probe_count += 1
                        fake._send(record, 'ok')
                    else:
                        original(cmd)

                fake._answer = answer
                self.run_probe(tool)
                self.assertFalse(tool.levelling.al_heights_valid)
                self.assertEqual(fake.probe_count, 2)
                self.assertNotIn('G0 X10.0000 Y0.0000', fake.commands())
                tool.levelling._al_on_height_map_ready.assert_not_called()


    def test_unknown_modes_or_offset_after_touch_require_recovery(self):
        for precision, command, reply in (
                (True, '$G', ['error:9']), (False, '$G', ['[GC:G0 G54 G17 G21 G91 G94 M5]', 'ok']),
                (True, '$G', ['[GC:G0 G54 G17 G21 G90 G94 M3]', 'ok']),
                (False, '$G', ['[GC:G0 G54 G17 G21 G90 G94 M3]', 'ok']),
                (True, '$#', ['ok']), (True, '$#', ['[G54:0,0,1]', '[G92:0,0,0]', '[TLO:0]', 'ok'])):
            with self.subTest(precision=precision, command=command, reply=reply):
                tool, target, fake = self.tool()
                tool.ui.precision_probe_cb.get_value.return_value = precision
                original = fake._answer

                def answer(cmd):
                    if cmd == command and fake.probe_count:
                        fake._send(*reply)
                    else:
                        original(cmd)

                fake._answer = answer
                self.run_probe(tool)
                coarse = fake.commands().index('G38.2 Z-1.0000 F600.0000')
                self.assertFalse(any(c.startswith('G0') for c in fake.commands()[coarse + 1:]))
                self.assertEqual(tool.grbl._grbl_recovery, 'needs_reset')
                self.assertFalse(tool.levelling.al_heights_valid)


def result_tool(units='MM'):
    fake = FakeGrbl(heights={(0.0, 0.0): 0.1, (10.0, 0.0): 0.2})
    tool, _ = TestGrblProbeRun()._tool(fake, units=units)
    QtWidgets.QWidget.__init__(tool)
    del tool.al_result_ready_sig
    tool.connect_signals_at_init()
    tool.ui.object_combo.get_value.return_value = 'job'
    # Create the points through production publication, rather than inventing
    # the name of the units metadata that GREEN will introduce.
    tool.levelling.al_voronoi_geo_storage.clear()
    tool.al_result_ready_sig.emit({
        'kind': 'import_points', 'context': tool.levelling._al_capture_context(),
        'points': [(0.0, 0.0, 0.5), (10.0, 0.0, 0.5)],
    })
    tool.build_al_table_sig.reset_mock()
    tool.show_probing_geo_sig.reset_mock()
    # the setup import applies the map (import now applies); tests count only their own applies
    tool.levelling._al_on_height_map_ready.reset_mock()
    return tool, fake


def in_worker(callback):
    errors = []

    def run():
        try:
            callback()
        except BaseException as err:
            errors.append(err)

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(timeout=5.0)
    assert not worker.is_alive(), 'worker did not finish'
    if errors:
        raise errors[0]


def drain_results():
    _qapp.processEvents()
    _qapp.processEvents()


def heights(tool):
    return {key: value['height'] for key, value in tool.levelling.al_voronoi_geo_storage.items()}


def start_import(tool, path):
    with patch('appPlugins.ToolLevelling.QtWidgets.QFileDialog.getOpenFileName',
               return_value=(str(path), '')):
        tool.levelling.on_import_height_map()
    task = tool.app.worker_task.emit.call_args
    return task.args[0] if task is not None else None


def run_import(task):
    in_worker(lambda: task['fcn'](*task['params']))


@pytest.mark.parametrize('old_kind,complete_b', [('failed', True)], ids=['failed-b_completed'])
def test_old_import_result_cannot_change_replacement(tmp_path, old_kind, complete_b):
    """Expected RED: same-point replacement must retire both success and failure A."""
    tool, _ = result_tool()
    path = tmp_path / 'map.txt'
    path.write_text('0,0,0.3\n10,0,0.4\n')
    a = start_import(tool, path)
    old_context = a['params'][1]
    b = start_import(tool, path)
    if complete_b:
        run_import(b)
        drain_results()
        assert heights(tool) == {1: 0.3, 2: 0.4}
        assert tool.levelling.al_heights_valid
    before = heights(tool), tool.levelling.al_heights_valid
    publications = tool.build_al_table_sig.emit.call_count
    result = {'kind': old_kind, 'context': old_context, 'heights': {1: 9.0, 2: 9.0}}
    in_worker(lambda: tool.al_result_ready_sig.emit(result))
    drain_results()
    assert (heights(tool), tool.levelling.al_heights_valid) == before
    assert tool.build_al_table_sig.emit.call_count == publications


@pytest.mark.parametrize('action', ['reset', 'cancel'])
def test_released_probe_evidence_is_checked_before_gui_storage_update(action):
    """Expected RED: cancellation/safety evidence survives serial ownership release."""
    tool, _ = result_tool()
    tool.on_grbl_autolevel()
    op = tool.grbl._grbl_op
    assert op is not None
    in_worker(lambda: run_worker(tool))
    assert tool.grbl._grbl_op is None
    assert heights(tool) == {1: 0.5, 2: 0.5}, 'worker must not publish directly'
    if action == 'cancel':
        op.cancel.set()
    else:
        getattr(tool, 'on_grbl_' + action)()
        assert tool.grbl._grbl_safety_generation != op.safety_generation
    drain_results()
    assert heights(tool) == {1: 0.5, 2: 0.5}
    assert not tool.levelling.al_heights_valid
    tool.levelling._al_on_height_map_ready.assert_not_called()
    tool.build_al_table_sig.emit.assert_not_called()
    tool.show_probing_geo_sig.emit.assert_not_called()


def test_released_current_probe_publishes_atomically_on_gui_thread():
    """Expected PASS: no active operation is required for queued publication."""
    tool, _ = result_tool()
    seen = []
    tool.build_al_table_sig.emit.side_effect = lambda: seen.append(
        (threading.current_thread() is threading.main_thread(), heights(tool)))
    tool.on_grbl_autolevel()
    in_worker(lambda: run_worker(tool))
    assert tool.grbl._grbl_op is None
    assert not seen
    assert heights(tool) == {1: 0.5, 2: 0.5}
    drain_results()
    assert seen == [(True, {1: 0.1, 2: 0.2})]
    assert tool.levelling.al_heights_valid
    tool.levelling._al_on_height_map_ready.assert_called_once_with(tool.levelling._al_target_obj, ANY)


def test_height_map_of_a_worker_is_published_on_the_gui_thread(tmp_path):
    """The real signal of the plugin: its slot is a method of the levelling part, which is not a QObject."""
    import threading
    from tests.test_grbl_sender_construct import make_app

    path = tmp_path / 'map.txt'
    path.write_text('0,0,0.1\n10,0,0.2\n0,10,0.3\n10,10,0.4\n')
    tool = ToolGCodeSender(make_app())
    tool.build_ui()
    tool._populate_tool_ui()
    ready = []
    tool.app.inform.emit.side_effect = lambda text: ready.append(
        threading.current_thread()) if 'height map is ready' in text else None
    worker = threading.Thread(target=tool.levelling.import_height_map, args=(str(path),))
    worker.start()
    worker.join(10)
    assert not worker.is_alive()
    assert ready == [] and not tool.levelling.al_heights_valid      # nothing is published in the worker
    _qapp.processEvents()
    assert ready == [threading.main_thread()]
    assert [v['height'] for v in tool.levelling.al_voronoi_geo_storage.values()] == [0.1, 0.2, 0.3, 0.4]
    assert tool.ui.al_probe_points_table.rowCount() == 4


@pytest.mark.parametrize('entry', ['probe', 'gui_import'])
def test_existing_point_units_cannot_be_reinterpreted(tmp_path, entry):
    """Expected RED: points created in MM cannot be reused as IN coordinates."""
    tool, fake = result_tool()
    tool.app.app_units = 'IN'
    tool.units = 'IN'
    tool.app.worker_task.emit.reset_mock()
    if entry == 'probe':
        tool.on_grbl_autolevel()
        assert tool.grbl._grbl_op is None, 'The refused probe must release the port at once'
        scheduled = tool.app.worker_task.emit.call_args
        if scheduled:
            in_worker(lambda: run_worker(tool))
            drain_results()
        assert not any(cmd.startswith(('G0', 'G38.2')) for cmd in fake.commands())
        tool.app.worker_task.emit.assert_not_called()
    else:
        path = tmp_path / 'map.txt'
        path.write_text('0,0,0.3\n10,0,0.4\n')
        if entry == 'gui_import':
            start_import(tool, path)
            tool.app.worker_task.emit.assert_not_called()
        else:
            tool.levelling.import_height_map(str(path))
        assert not tool.levelling.al_heights_valid
        assert heights(tool) != {1: 0.3, 2: 0.4}


@pytest.mark.parametrize('removal', ['delete_by_name', 'delete_all'])
def test_probe_data_is_forgotten_when_the_project_removes_the_target(removal):
    """New / Close project and delete-by-name must forget the probe map of the removed CNCJob."""
    from PyQt6 import QtCore
    from appObjects.ObjectCollection import ObjectCollection, TreeItem
    from types import SimpleNamespace
    QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    cls = ToolLevelling
    tool = make_audit_tool(cls=cls, storage={1: {'height': 0.1}}, heights_valid=True)
    tool.app.resource_location = "."
    tool.app.options = {"global_project_autohide": False, "global_allow_edit_in_project_tab": False,
                        "global_proj_item_color_dark": "#FFFFFFFF", "global_proj_item_dis_color_dark": "#808080FF",
                        "global_proj_item_color_light": "#000000FF", "global_proj_item_dis_color_light": "#808080FF"}
    tool.app.levelling_tool = tool if cls is ToolLevelling else None
    tool.app.grbl_sender_tool = tool if cls is ToolGCodeSender else None
    col = ObjectCollection(tool.app)
    group = col.group_items['cncjob']
    gidx = col.index(col.root_item.child_items.index(group), 0, QtCore.QModelIndex())
    job = fake_job(obj_options={'name': 'job', 'plot': True}, clear=lambda *a: None, delete=lambda: None)
    other = fake_job(obj_options={'name': 'other', 'plot': True}, clear=lambda *a: None, delete=lambda: None)
    for obj in (job, other):
        col.beginInsertRows(gidx, group.child_count(), group.child_count())
        obj.item = TreeItem([obj.obj_options['name']], col.icons['cncjob'], obj=obj, parent_item=group)
        col.endInsertRows()
    tool.levelling._al_target_name, tool.levelling._al_target_obj = 'job', job

    getattr(col, removal)(*(['other'] if removal == 'delete_by_name' else []))
    if removal == 'delete_by_name':
        assert tool.levelling._al_target_obj is job and tool.levelling.al_heights_valid  # another object: the map stays
        col.delete_by_name('job')
    assert tool.levelling._al_target_obj is None
    assert not tool.levelling.al_heights_valid and not tool.levelling.al_voronoi_geo_storage


class SafetyGrbl(FakeGrbl):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.on_line = None
        self.fail_hold = False

    def readline(self):
        line = super().readline()
        if self.on_line is not None:
            self.on_line(line)
        return line

    def write(self, data):
        if self.fail_hold and data == b'!':
            raise serial.SerialException('hold write failed')
        return super().write(data)


def probe_tool(fake, units='MM'):
    tool, _ = TestGrblProbeRun()._tool(fake, units=units)
    # Keep worker emission distinct from GUI publication (owned by another task).
    tool.al_result_ready_sig.emit.side_effect = None
    return tool


@pytest.mark.parametrize('action', ['reset'])
def test_home_cancel_inside_final_read(action):
    fake = SafetyGrbl()
    tool = make_audit_tool()
    tool.grbl.grbl_ser_port = fake
    tool.grbl._grbl_connected = True
    tool.grbl._grbl_recovery = 'needs_home'
    fake.on_line = lambda line: getattr(tool, 'on_grbl_' + action)() if line == b'ok\r\n' else None
    tool.on_grbl_homing()
    run_worker(tool)
    assert tool.grbl._grbl_recovery == 'needs_reset'
    assert not any('[success]' in c.args[0] for c in tool.app.inform.emit.call_args_list)


@pytest.mark.parametrize('action', ['reset'])
def test_probe_cancel_inside_final_read(action):
    fake = SafetyGrbl()
    tool = probe_tool(fake)

    def cancel(line):
        if fake.probe_count == 2 and fake.commands()[-1] == 'G0 Z2.0000' and line == b'ok\r\n':
            tool._reset_now()   # the Reset button is refused during a probe: Stop is the way

    fake.on_line = cancel
    tool.on_grbl_autolevel()
    run_worker(tool)
    assert not any(c.args[0]['kind'] == 'probe' for c in tool.al_result_ready_sig.emit.call_args_list)


@pytest.mark.parametrize('entry,failure', [('typed', 'timeout'), ('jog', 'alarm'), ('home', 'port_error')])
def test_motion_failure_blocks_next_motion(entry, failure):
    prefix = {'typed': 'G0', 'jog': '$J=', 'home': '$H'}[entry]
    fake = SafetyGrbl(replies={prefix: [] if failure == 'timeout' else ['ALARM:9']})
    tool = make_audit_tool()
    tool.grbl.grbl_ser_port = fake
    tool.grbl._grbl_connected = True
    tool.ui.grbl_command_entry.get_value.return_value = 'G0 X1'
    tool.ui.jog_step_entry.get_value.return_value = 1.0
    tool.ui.jog_fr_entry.get_value.return_value = 100.0
    if failure == 'port_error':
        fake.readline = lambda: (_ for _ in ()).throw(serial.SerialException('read failed'))
    if entry == 'typed':
        tool.on_grbl_send_command()
    elif entry == 'jog':
        tool.on_grbl_jog('xplus')
    else:
        tool.on_grbl_homing()
    # Advance real transaction deadlines without waiting 10/30/120 seconds.
    clock = iter(range(0, 10000, 200))
    with patch('appPlugins.Common.grbl.grbl_client.time.monotonic', side_effect=lambda: next(clock)):
        run_worker(tool)
    assert tool.grbl._grbl_recovery == 'needs_reset'
    assert tool.grbl._grbl_reserve('next motion', motion=True) is None
    if failure != 'alarm':
        assert '!' in fake.commands(), 'Uncertain motion requires feed hold'


def test_queued_alarm_between_transactions_is_not_flushed():
    fake = SafetyGrbl()
    tool = make_audit_tool()
    tool.grbl.grbl_ser_port = fake
    tool.grbl._grbl_connected = True
    op = tool.grbl._grbl_reserve('motion', motion=True)
    assert tool.grbl._grbl_transact(op, 'G90')[1] == 'ok'
    fake._send('ALARM:1')
    text, status = tool.grbl._grbl_transact(op, 'G0 X1')
    assert status != 'ok', 'An asynchronous alarm must not disappear in an input flush'
    assert tool.grbl._grbl_recovery == 'needs_reset'


@pytest.mark.parametrize('record', ['[PRB:bad,0,0:1]'])
def test_uncertain_probe_record_sends_hold(record):
    fake = SafetyGrbl(replies={'G38.2': [record, 'ok']})
    tool = probe_tool(fake)
    tool.on_grbl_autolevel()
    run_worker(tool)
    assert '!' in fake.commands(), 'Invalid numeric records are uncertainty, not confirmed Alarm'
    assert tool.grbl._grbl_recovery == 'needs_reset'


def test_duplicate_probe_records_require_recovery():
    fake = SafetyGrbl(replies={'G38.2': ['[PRB:0,0,0:1]', '[PRB:0,0,0:1]', 'ok']})
    tool = probe_tool(fake)
    tool.on_grbl_autolevel()
    run_worker(tool)
    assert '!' in fake.commands()
    assert tool.grbl._grbl_recovery == 'needs_reset'
    assert not any(c.args[0]['kind'] == 'probe' for c in tool.al_result_ready_sig.emit.call_args_list)


@pytest.mark.parametrize('report,reason', [
    ('<Idle|MPos:0.000,0.000,5.000|WCO:0.000,0.000,0.000|Pn:P>', 'already_triggered'),
    ('<Idle|MPos:0.000,0.000,-1.500|WCO:0.000,0.000,0.000>', 'below_depth'),
    ('<Idle|MPos:0.000,0.000,-3.000>', 'below_depth'),     # no WCO: the position comes from $#
])
def test_probe_refused_when_pin_is_active(report, reason):
    fake = SafetyGrbl(replies={'?': [report]})
    tool = probe_tool(fake)
    tool.on_grbl_autolevel()
    run_worker(tool)
    assert not any(c.startswith('G38.2') or c.startswith('G0') for c in fake.commands())
    assert not any(c.args[0]['kind'] == 'probe' for c in tool.al_result_ready_sig.emit.call_args_list)
    errors = ' '.join(c.args[0] for c in tool.app.inform.emit.call_args_list)
    assert ('touching' if reason == 'already_triggered' else 'probe depth') in errors


def test_captured_units_drive_probe_scaling():
    fake = SafetyGrbl(heights={(0.0, 0.0): 2.54, (10.0, 0.0): 2.54})
    tool = probe_tool(fake, units='IN')
    tool.on_grbl_autolevel()
    tool.units = 'MM'
    run_worker(tool)
    payload = tool.al_result_ready_sig.emit.call_args.args[0]
    assert payload['kind'] == 'probe'
    assert payload['heights'][1] == pytest.approx(0.1)


def test_nonzero_wcs_g92_tlo_offsets():
    fake = SafetyGrbl(replies={
        '$#': ['[G54:1,2,3]', '[G92:4,5,6]', '[TLO:7]', 'ok'],
    }, heights={(0, 0): 0.25})
    fake.offset = (5, 7, 16)
    tool = probe_tool(fake)
    # One point makes a fixed controller record unambiguous.
    tool.levelling.al_voronoi_geo_storage.pop(2)
    tool.on_grbl_autolevel()
    run_worker(tool)
    payload = tool.al_result_ready_sig.emit.call_args.args[0]
    assert payload['kind'] == 'probe'
    assert payload['heights'][1] == pytest.approx(0.25)


@pytest.mark.parametrize('entry', ['typed', 'jog'])
def test_motion_waits_through_run_until_idle(entry):
    fake = SafetyGrbl(state='Run' if entry == 'typed' else 'Jog')
    tool = make_audit_tool()
    tool.grbl.grbl_ser_port = fake
    tool.grbl._grbl_connected = True
    tool.ui.grbl_command_entry.get_value.return_value = 'G0 X1'
    tool.ui.jog_step_entry.get_value.return_value = 1.0
    tool.ui.jog_fr_entry.get_value.return_value = 100.0
    states = []

    def status_read(line):
        if line.startswith(b'<'):
            assert tool.grbl._grbl_op is not None and tool.grbl._grbl_op.motion
            assert tool.grbl._grbl_reserve('other motion', motion=True) is None
            states.append(line)
            if len(states) == 2:
                fake.state = 'Idle'

    fake.on_line = status_read
    if entry == 'typed':
        tool.on_grbl_send_command()
    else:
        tool.on_grbl_jog('xplus')
    with patch('appPlugins.Common.grbl.grbl_client.time.sleep'):
        run_worker(tool)
    assert len(states) == 3
    assert states[-1].startswith(b'<Idle')
    assert tool.grbl._grbl_op is None
    assert tool.grbl._grbl_recovery is None


def test_alarm_queued_after_final_ok_blocks_home_success():
    fake = SafetyGrbl(replies={'$H': ['ok', 'ALARM:9']})
    tool = make_audit_tool()
    tool.grbl.grbl_ser_port = fake
    tool.grbl._grbl_connected = True
    tool.grbl._grbl_recovery = 'needs_home'
    tool.on_grbl_homing()
    run_worker(tool)
    assert tool.grbl._grbl_recovery == 'needs_reset'
    assert not any('[success]' in c.args[0] for c in tool.app.inform.emit.call_args_list)


@pytest.mark.parametrize('raises', [True])
def test_motion_port_replacement_blocks_without_writing_replacement(raises):
    fake = SafetyGrbl()
    replacement = SafetyGrbl()
    tool = make_audit_tool()
    tool.grbl.grbl_ser_port = fake
    tool.grbl._grbl_connected = True
    op = tool.grbl._grbl_reserve('motion', motion=True)

    def replace(line):
        tool.grbl.grbl_ser_port = replacement
        tool.grbl._grbl_connected = True
        if raises:
            raise serial.SerialException('old port failed')

    fake.on_line = replace
    assert tool.grbl._grbl_transact(op, 'G0 X1')[1] != 'ok'
    assert tool.grbl._grbl_recovery == 'needs_reset'
    assert replacement.commands() == []


class ResetConfirmationGrbl(SafetyGrbl):
    """Reset replies arrive during reads, independently of the subsequent $H reply."""
    BANNER = b"Grbl 1.1h ['$' for help]\r\n"

    def __init__(self, reset_lines=(), home_reply=True):
        super().__init__(replies={'G0': []})
        self.reset_lines = list(reset_lines)
        self.pending_reset_lines = []
        self.home_reply = home_reply
        self.banner_seen = False
        self.read_commands = []
        self.status_count = 0

    def _answer(self, cmd):
        if cmd == '\x18':
            self.pending_reset_lines = list(self.reset_lines)
            return
        if cmd == '$H':
            self.state = 'Run'
            if self.home_reply:
                self._send('ok')
            return
        if cmd == '?':
            self.status_count += 1
            self.state = 'Run' if self.status_count < 3 else 'Idle'
        super()._answer(cmd)

    def readline(self):
        line = self.pending_reset_lines.pop(0) if self.pending_reset_lines else FakeGrbl.readline(self)
        self.read_commands.append((line, list(self.commands())))
        if line == self.BANNER:
            self.banner_seen = True
        if self.on_line is not None:
            self.on_line(line)
        return line


def reset_confirmation_tool(fake):
    tool = make_audit_tool()
    tool.grbl.grbl_ser_port = fake
    tool.grbl._grbl_connected = True
    old = tool.grbl._grbl_reserve('old motion', motion=True)
    # A real unacknowledged transaction leaves reply_pending and recovery evidence.
    assert tool.grbl._grbl_transact(old, 'G0 X1', timeout=0.0)[1] == 'timeout'
    tool.on_grbl_reset()
    tool.grbl._grbl_release(old)
    return tool


def run_reset_home(tool):
    ticks = iter(range(10000))
    with patch('appPlugins.Common.grbl.grbl_client.time.monotonic', side_effect=lambda: next(ticks)), \
            patch('appPlugins.Common.grbl.grbl_client.time.sleep'):
        if tool.grbl._grbl_op is not None and tool.grbl._grbl_op.name == 'reset':
            run_worker(tool)  # the reset worker reads the banner before Home
    # Home while the reset waits for its banner: the rules refuse it; the reservation layer under test does not
    with patch.object(tool, 'action_allowed', return_value=None):
        tool.on_grbl_homing()
    with patch('appPlugins.Common.grbl.grbl_client.time.monotonic', side_effect=lambda: next(ticks)), \
            patch('appPlugins.Common.grbl.grbl_client.time.sleep'):
        run_worker(tool)


def test_delayed_old_ok_without_banner_cannot_acknowledge_home():
    fake = ResetConfirmationGrbl(reset_lines=[b'ok\r\n'], home_reply=False)
    tool = reset_confirmation_tool(fake)
    run_reset_home(tool)
    assert tool.grbl._grbl_recovery == 'needs_reset', 'A delayed old ok must not clear recovery while Run'
    assert '$H' not in fake.commands(), 'Home must not write motion before reset confirmation'
    assert tool.grbl._grbl_reply_pending
    assert not any('[success]' in c.args[0] for c in tool.app.inform.emit.call_args_list)


@pytest.mark.parametrize('reset_lines', [[], [b'ALARM:9\r\n']])
def test_alarm_or_missing_banner_sends_no_home(reset_lines):
    fake = ResetConfirmationGrbl(reset_lines=reset_lines, home_reply=False)
    tool = reset_confirmation_tool(fake)
    run_reset_home(tool)
    assert '$H' not in fake.commands()
    assert tool.grbl._grbl_recovery == 'needs_reset'
    assert not any('[success]' in c.args[0] for c in tool.app.inform.emit.call_args_list)


def fake_time(step=1.0):
    """Patches for a clock that advances `step` seconds per monotonic() call and a sleep that waits not."""
    ticks = iter(i * step for i in range(100000))
    return (patch('appPlugins.Common.grbl.grbl_client.time.monotonic', side_effect=lambda: next(ticks)),
            patch('appPlugins.Common.grbl.grbl_client.time.sleep'))


def status_replies(*states):
    return ['<%s|MPos:0.000,0.000,0.000|FS:0,0>' % state for state in states]


def wait_idle_result(tool, op, states, step=10.0):
    monotonic, sleep = fake_time(step)
    with monotonic, sleep, patch.object(tool.grbl, '_grbl_query_status', side_effect=status_replies(*states)):
        return tool.grbl._grbl_wait_idle(op)


def motion_tool():
    tool = make_audit_tool()
    tool.grbl.grbl_ser_port = SafetyGrbl()
    tool.grbl._grbl_connected = True
    return tool, tool.grbl._grbl_reserve('motion', motion=True)


def test_long_run_past_two_minutes_is_not_a_timeout():
    tool, op = motion_tool()
    assert wait_idle_result(tool, op, ['Run'] * 40 + ['Idle']) is True
    assert tool.grbl._grbl_recovery is None


@pytest.mark.parametrize('answer', [False, True])
def test_outside_samples_need_a_confirmation(answer):
    from unittest.mock import MagicMock
    from tests.grbl_stream_helpers import CheckFake, JOB, ended_how, make_levelled_stream_tool

    # a cut 10 mm beyond the height map (0..10)
    text = JOB.replace("G00 Z2.0000\nG00 X0.0000", "G01 X20.0000 Y6.0000\nG00 Z2.0000\nG00 X0.0000")
    fake = CheckFake()
    tool, _target = make_levelled_stream_tool(fake, text=text)
    tool._confirm_outside_map = MagicMock(return_value=answer)
    tool.on_start()
    tool._confirm_outside_map.assert_called_once()
    assert tool._confirm_outside_map.call_args.args[0] > 0
    # the saved file asks the same question
    with patch('appPlugins.ToolGcodeSender.Sender.FCFileSaveDialog.get_saved_filename',
               return_value=('', '')) as file_dialog:
        tool._write_levelled_gcode()
    assert tool._confirm_outside_map.call_count == 2
    assert file_dialog.called is answer
    if answer:
        assert ended_how(tool) == 'finished'
        assert [c for c in fake.commands() if c.startswith(('G01 X', 'G1 X'))]
    else:
        assert [c for c in fake.commands() if c.startswith('G0')] == []
        assert tool.grbl._grbl_op is None
        assert tool.action_allowed('start') is None
