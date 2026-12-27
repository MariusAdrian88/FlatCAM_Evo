#!/usr/bin/env python
"""
Behavior tests of the calibrated manual tool change (GRBL fixed or removable
touchplate). Run:

    .venv/Scripts/python.exe -m pytest tests/test_grbl_toolchange.py -q
"""
import os
import re
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
import serial
from PyQt6 import QtWidgets
from shapely import Point

_qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

from defaults import AppDefaults
from appPlugins.ToolGcodeSender.ToolChange import (
    PLATE_NONE, PLATE_FIXED, PLATE_REMOVABLE, ToolChangeSettings, ToolChangeMeasurement,
    probe_target, check_contact, STATE_OFF, STATE_REFERENCE, STATE_MEASURED,
    STATE_NEEDS_REMOVAL, STATE_READY)
from appPlugins.Common.grbl.grbl_protocol import parse_grbl_modal
from appPlugins.ToolGcodeSender import SenderGen
from tests.test_levelling_tool import FakeGrbl, fake_job, make_audit_tool
from tests.grbl_stream_helpers import make_levelled_stream_tool, make_stream_tool


def options(mode=PLATE_FIXED, **changes):
    data = dict(AppDefaults.factory_defaults)
    data.update({
        'tools_grbl_toolchange_plate': mode,
        'tools_grbl_toolchange_probe_distance': 50.0,
        'tools_grbl_toolchange_clearance': 2.0,
        'tools_grbl_toolchange_probe_feed': 50.0,
        'tools_grbl_toolchange_xy_tolerance': 1.0,
        'tools_grbl_toolchange_thickness': 1.5,
    })
    data.update(changes)
    return data


def make_settings(mode=PLATE_FIXED, **changes):
    settings = ToolChangeSettings.from_options(options(mode, **changes))
    assert settings is not None
    return settings


def map_frame(fake):
    """The height-map frame of `fake`: raw report units and report-unit flag."""
    scale = 25.4 if fake.report_inches else 1.0
    return fake.wcs, (fake.wcs_x / scale, fake.wcs_y / scale, fake.wcs_z / scale), fake.report_inches


def attach_map(tool, frame, height, units='MM'):
    tool.levelling.al_voronoi_geo_storage = {1: {'point': Point((0.0, 0.0)), 'geo': None, 'height': float(height)}}
    tool.levelling._al_data_units = units
    tool.levelling.al_heights_valid = True
    tool.levelling._al_map_imported = False
    tool.levelling._al_map_frame = frame
    tool.job_map_generation = 99
    tool.job_lines = ['G1 Z-1.0']
    tool.job_line_numbers = [1]
    tool.grbl._start_seq = 5


class TestToolChangeMath(unittest.TestCase):

    def test_invalid_imported_settings_are_rejected(self):
        for changes in ({'tools_grbl_toolchange_probe_distance': 0.0},
                        {'tools_grbl_toolchange_clearance': -1.0},
                        {'tools_grbl_toolchange_probe_feed': float('nan')},
                        {'tools_grbl_toolchange_probe_feed': float('inf')},
                        {'tools_grbl_toolchange_probe_distance': 'nonsense'}):
            data = options(**changes)
            self.assertIsNone(ToolChangeSettings.from_options(data), changes)
        self.assertIsNone(ToolChangeSettings.from_options(
            options(PLATE_FIXED, tools_grbl_toolchange_xy_tolerance=0.0)))
        self.assertIsNone(ToolChangeSettings.from_options(
            options(PLATE_REMOVABLE, tools_grbl_toolchange_thickness=0.0)))
        data = options('nonsense')
        self.assertIsNone(ToolChangeSettings.from_options(data))
        data = options(PLATE_REMOVABLE)
        mm = ToolChangeSettings.from_options(data, units='MM')
        inch = ToolChangeSettings.from_options(data, units='IN')
        for name in ('probe_distance', 'clearance', 'probe_feed', 'xy_tolerance', 'plate_thickness'):
            self.assertAlmostEqual(getattr(mm, name), getattr(inch, name) * 25.4)
        data['tools_grbl_toolchange_units'] = 'invalid'
        self.assertIsNone(ToolChangeSettings.from_options(data))

    def test_a_measurement_on_another_plate_or_frame_is_refused(self):
        settings = make_settings()
        measurement = ToolChangeMeasurement()
        measurement.configure(PLATE_FIXED, settings)
        measurement.start_session(1)
        measurement.record_reference(-40.0, (10.0, 20.0), -50.0, 'G54', 'MM', 1, settings)
        measurement.record_measurement(-38.0, (14.0, 20.0), -50.0, 'G54', 'MM', 1)
        self.assertEqual(measurement.fixed_delta(settings, 1, 'MM')[1:2], ('plate_moved',))
        measurement.record_measurement(-38.0, (10.0, 20.0), -49.0, 'G54', 'MM', 1)
        self.assertEqual(measurement.fixed_delta(settings, 1, 'MM')[1], 'frame_changed')
        measurement.record_measurement(-38.0, (10.0, 20.0), -50.0, 'G55', 'MM', 1)
        self.assertEqual(measurement.fixed_delta(settings, 1, 'MM')[1], 'frame_changed')
        with self.subTest(reference='MM', measurement='IN'):
            settings = ToolChangeSettings(10.0, 5.0, 25.0, 1.0, 1.0)
            measurement = ToolChangeMeasurement()
            measurement.configure(PLATE_FIXED, settings)
            measurement.start_session(1)
            measurement.record_reference(-40.0, (10.0, 20.0), -50.0, 'G54', 'MM', 1, settings)
            measurement.record_measurement(-38.0, (10.0, 20.0), -50.0, 'G54', 'IN', 1)
            ok, reason, delta = measurement.fixed_delta(settings, 1, 'IN')
            self.assertFalse(ok)
            self.assertIsNone(delta)

    def test_bounded_contact_checks(self):
        self.assertEqual(check_contact(10.0, 0.0, 5.0, (1.0, 2.0), (1.0, 2.0)), (True, 'ok'))
        self.assertEqual(check_contact(10.0, 0.0, 10.0, (1.0, 2.0), (1.0, 2.0)),
                         (False, 'already_triggered'))
        self.assertEqual(check_contact(10.0, 0.0, -1.0, (1.0, 2.0), (1.0, 2.0)),
                         (False, 'probe_invalid'))
        self.assertEqual(check_contact(10.0, 0.0, 5.0, (9.0, 2.0), (1.0, 2.0)),
                         (False, 'invalid_position'))
        self.assertEqual(check_contact(10.0, 0.0, float('nan'), (1.0, 2.0), (1.0, 2.0)),
                         (False, 'invalid_position'))
        self.assertAlmostEqual(probe_target(10.0, make_settings()), -40.0)


class ToolChangeFake(FakeGrbl):
    """FakeGrbl with the G10 L2 work-offset command and a configurable position."""

    def __init__(self, wcs_z=0.0, start_z=0.0, wcs_x=0.0, wcs_y=0.0, **kwargs):
        super().__init__(**kwargs)
        self.wcs_z = float(wcs_z)
        self.start_z = float(start_z)
        self.wcs_x = float(wcs_x)
        self.wcs_y = float(wcs_y)
        self.wcs = 'G54'
        self.pins = ''
        self.modal_extra = ''
        self.command_hook = None
        self.worker_threads = set()

    def _answer(self, cmd):
        if cmd not in ('!', '~', '\x18'):
            self.worker_threads.add(threading.get_ident())
        if self.command_hook is not None:
            self.command_hook(cmd)
        for prefix, lines in self.replies.items():
            if cmd.startswith(prefix):
                self._send(*lines)
                return
        scale = 25.4 if self.report_inches else 1.0
        command_scale = 25.4 if self.units_word == 'G20' else 1.0
        if cmd == '$G':
            self._send('[GC:G0 %s G17 %s G90 G94 M5 F0 %s]' %
                       (self.wcs, self.units_word, self.modal_extra), 'ok')
            return
        if cmd.startswith('G10'):
            p_word = 'P%d' % ({'G59.1': 7, 'G59.2': 8, 'G59.3': 9}.get(self.wcs) or int(self.wcs[1:]) - 53)
            if p_word not in cmd.split():
                self._send('error:20')
                return
            for word in cmd.split():
                if word.startswith('Z'):
                    self.wcs_z = float(word[1:]) * (25.4 if self.units_word == 'G20' else 1.0)
            self._send('ok')
            return
        if cmd == '$#':
            self._send('[%s:%.4f,%.4f,%.4f]' % ((self.wcs,) + tuple(v / scale for v in
                       (self.wcs_x, self.wcs_y, self.wcs_z))),
                       '[G92:0.000,0.000,0.000]', '[TLO:0.000]', 'ok')
            return
        if cmd == '?':
            self._send('<%s|MPos:%.4f,%.4f,%.4f|WCO:%.4f,%.4f,%.4f|FS:0,0|Pn:%s>' %
                       (self.state, self.x / scale, self.y / scale, self.start_z / scale,
                        self.wcs_x / scale, self.wcs_y / scale, self.wcs_z / scale, self.pins))
            return
        if cmd.startswith('G0 Z'):
            self.start_z = float(cmd.split('Z')[1]) * command_scale + self.wcs_z
            self._send('ok')
            return
        if cmd.startswith('G38.2'):
            self.probe_count += 1
            target = float(next(w[1:] for w in cmd.split() if w.startswith('Z'))) * command_scale + self.wcs_z
            hit = self.heights.get((round(self.x, 3), round(self.y, 3)), 0.0)
            success = target <= hit < self.start_z
            self.start_z = hit if success else target
            self._send('[PRB:%.4f,%.4f,%.4f:%d]' %
                       (self.x / scale, self.y / scale, self.start_z / scale, success), 'ok')
            return
        super()._answer(cmd)


def make_tool(fake, options_data, units='MM'):
    tool = make_audit_tool(units=units)
    tool.app.app_units = units
    tool.app.options = options_data
    tool.units = units
    tool.grbl.grbl_ser_port = fake
    tool.grbl._grbl_connected = True
    tool.grbl._grbl_report_inches = None
    tool._ecut_settings_capable = lambda port: False
    tool.toolchange = ToolChangeMeasurement()
    tool._toolchange_session_id = 1
    tool._toolchange_request_id = 0
    tool._toolchange_busy = False
    tool._toolchange_action = None
    tool.ui = MagicMock()
    tool.ui.toolchange_widget = MagicMock()
    tool.toolchange_result_sig = MagicMock()
    tool.toolchange_result_sig.emit.side_effect = tool._on_toolchange_result
    tool.app.worker_task.emit.side_effect = lambda task: task['fcn']()
    return tool


class TestToolChangeSender(unittest.TestCase):

    def test_measure_and_apply_refuse_running_spindle_before_changing_modes(self):
        for apply in (False, True):
            fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
            tool = make_tool(fake, options(PLATE_REMOVABLE))
            if apply:
                tool.on_toolchange_measure()
            fake.replies['$G'] = ['[GC:G0 G54 G17 G20 G91 G94 M3 F0]', 'ok']
            before = len(fake.commands())
            (tool.on_toolchange_apply if apply else tool.on_toolchange_measure)()
            commands = fake.commands()[before:]
            self.assertIn('$G', commands)
            self.assertFalse(any(c.startswith('G') for c in commands))
            self.assertIsNone(tool.grbl._grbl_recovery)

    def test_invalid_frame_after_forcing_modes_requires_recovery(self):
        for apply in (False, True):
            fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
            tool = make_tool(fake, options(PLATE_REMOVABLE))
            if apply:
                tool.on_toolchange_measure()
            fake.replies['$G'] = ['[GC:G0 G54 G17 G20 G91 G94 M5 F0]', 'ok']
            fake.replies['G91'] = ['error:20']
            before = len(fake.commands())
            (tool.on_toolchange_apply if apply else tool.on_toolchange_measure)()
            self.assertIn('G90', fake.commands()[before:])
            self.assertIsNotNone(tool.grbl._grbl_recovery)

    def test_apply_requires_idle_before_g10(self):
        for state in ('Run', 'Hold'):
            fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
            tool = make_tool(fake, options(PLATE_REMOVABLE))
            tool.on_toolchange_measure()
            fake.state = state
            before = len(fake.commands())
            tool.on_toolchange_apply()
            self.assertFalse(any(c.startswith('G') for c in fake.commands()[before:]), state)

    def test_measure_refuses_feed_per_revolution_before_changing_modes(self):
        fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
        fake.replies['$G'] = ['[GC:G1 G54 G17 G21 G90 G95 M5 F0.1]', 'ok']
        tool = make_tool(fake, options(PLATE_REMOVABLE))
        tool.on_toolchange_measure()
        self.assertIn('$G', fake.commands())
        self.assertFalse(any(c.startswith('G') for c in fake.commands()))

    def test_measure_and_apply_restore_the_modes_of_the_console(self):
        fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
        typed = ['[GC:G1 G54 G17 G21 G91 G93 M5 F12.5]', 'ok']
        fake.replies['$G'] = typed
        fake.replies['$$'] = ['$13=0 (report inches, bool)', 'ok']

        def follow(cmd):
            if cmd == 'G90':
                fake.replies.pop('$G', None)
            elif cmd == 'G91':
                fake.replies['$G'] = typed
        fake.command_hook = follow
        tool = make_tool(fake, options(PLATE_REMOVABLE))
        tool.on_toolchange_measure()
        self.assertEqual(fake.commands()[-3:], ['G91', 'G93', 'G1 F12.5'])
        tool.on_toolchange_apply()
        self.assertTrue(any(c.startswith('G10') for c in fake.commands()))
        self.assertEqual(fake.commands()[-3:], ['G91', 'G93', 'G1 F12.5'])

    def test_clearance_below_command_resolution_refuses_probe(self):
        for units, clearance_mm in (('MM', 0.00001), ('IN', 0.001)):
            fake = ToolChangeFake(start_z=1.0)
            settings = options(PLATE_REMOVABLE)
            settings['tools_grbl_toolchange_clearance'] = clearance_mm
            tool = make_tool(fake, settings, units=units)
            tool.on_toolchange_measure()
            self.assertEqual(fake.probe_count, 0, units)
            self.assertIsNone(tool.toolchange.measurement)

    def test_minimum_clearance_retracts_one_command_step(self):
        fake = ToolChangeFake(start_z=2.0, heights={(0.0, 0.0): 1.001})
        settings = options(PLATE_REMOVABLE)
        settings['tools_grbl_toolchange_clearance'] = 0.0001
        tool = make_tool(fake, settings)
        tool.on_toolchange_measure()
        self.assertIn('G0 Z1.0011', fake.commands())
        self.assertIsNotNone(tool.toolchange.measurement)

    def test_initial_probe_contact_blocks_measurement_even_if_pin_clears(self):
        fake = ToolChangeFake(start_z=1.0)
        tool = make_tool(fake, options(PLATE_REMOVABLE))

        def initial_contact(cmd):
            fake.pins = 'P' if fake.commands().count('?') == 1 else ''

        fake.command_hook = initial_contact
        tool.on_toolchange_measure()
        self.assertIn('?', fake.commands())
        self.assertFalse(any(c.startswith('G38') for c in fake.commands()))
        self.assertIsNone(tool.toolchange.measurement)

    def test_probe_still_triggered_after_retract_invalidates_measurement(self):
        fake = ToolChangeFake(start_z=1.0)
        tool = make_tool(fake, options(PLATE_REMOVABLE))

        def stuck(cmd):
            if cmd.startswith('G0 Z'):
                fake.pins = 'P'

        fake.command_hook = stuck
        tool.on_toolchange_measure()
        self.assertIn('G0 Z1.0000', fake.commands())
        self.assertIsNone(tool.toolchange.measurement)

    def test_changed_frame_after_contact_never_retracts(self):
        for word in ('G91', 'M3'):
            with self.subTest(word):
                self._check_changed_frame_after_contact(word)

    def _check_changed_frame_after_contact(self, word):
        fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
        tool = make_tool(fake, options(PLATE_REMOVABLE))
        def change(cmd):
            if cmd.startswith('G38.2'):
                fake.modal_extra = word
        fake.command_hook = change
        tool.on_toolchange_measure()
        self.assertFalse(any(c.startswith('G0 Z') for c in fake.commands()))
        self.assertIsNone(tool.toolchange.measurement)
        count = fake.probe_count
        fake.command_hook = None
        fake.modal_extra = ''
        tool.on_toolchange_measure()
        self.assertEqual(fake.probe_count, count)

    def test_probe_pin_spindle_tlo_and_invalid_report_units_refuse_motion(self):
        for fault in ('pin', 'M3', 'M4', 'G43.1', 'report_units', 'missing_spindle', 'tlo_x', 'tlo_y',
                      'tlo_scalar'):
            fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
            if fault.startswith('tlo_'):
                value = {'tlo_x': '1,0,0', 'tlo_y': '0,1,0', 'tlo_scalar': '2.000'}[fault]
                fake.replies['$#'] = ['[G54:0,0,0]', '[G92:0,0,0]', '[TLO:%s]' % value, 'ok']
            elif fault == 'pin':
                fake.pins = 'P'
            elif fault == 'report_units':
                fake.replies['$$'] = ['$13=2', 'ok']
            elif fault == 'missing_spindle':
                fake.replies['$G'] = ['[GC:G0 G54 G17 G21 G90 G94]', 'ok']
            else:
                fake.modal_extra = fault
            tool = make_tool(fake, options(PLATE_REMOVABLE))
            tool.on_toolchange_measure()
            self.assertFalse(any(c.startswith('G38') for c in fake.commands()), fault)

    def test_off_mode_unit_mismatch_ecut_and_height_map_refuse_the_measurement(self):
        fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
        tool = make_tool(fake, options(PLATE_NONE))
        self.assertEqual(tool.toolchange.state(), STATE_OFF)
        tool.on_toolchange_measure()
        self.assertEqual(fake.commands(), [])

        fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
        tool = make_tool(fake, options(PLATE_REMOVABLE))
        tool.app.app_units = 'IN'
        tool.on_toolchange_measure()
        self.assertEqual(fake.commands(), [])
        tool.app.app_units = 'MM'
        tool._ecut_settings_capable = lambda port: True
        tool.on_toolchange_measure()
        self.assertEqual(fake.commands(), [])
        tool._ecut_settings_capable = lambda port: False
        tool.levelling.al_heights_valid = True
        tool.on_toolchange_measure()
        self.assertEqual(fake.commands(), [])

    def test_ecut_with_probe_capability_is_not_refused_by_the_toolchange_probe(self):
        fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
        tool = make_tool(fake, options(PLATE_REMOVABLE))
        tool._ecut_settings_capable = lambda port: True
        for caps, refused in (({'probe': True}, False), ({'probe': None}, True)):
            tool.grbl._grbl_caps = caps
            with patch.object(tool, '_toolchange_message') as message:
                tool._toolchange_ready()
            texts = [str(call.args[0]) for call in message.call_args_list]
            self.assertEqual(any('E-Cut' in text for text in texts), refused, caps)

    def test_retract_never_goes_above_the_start_height(self):
        fake = ToolChangeFake(heights={(0.0, 0.0): -0.1})
        tool = make_tool(fake, options(PLATE_REMOVABLE))
        tool.on_toolchange_measure()
        self.assertLessEqual(fake.start_z, 0.0)
        self.assertIsNotNone(tool.toolchange.measurement)

    def test_unacknowledged_probe_or_retract_is_not_accepted(self):
        for replies, retract_allowed in (({'G38.2': ['[PRB:0,0,-5:1]']}, False),
                                         ({'G0 Z': ['ok']}, True)):
            with self.subTest(replies=list(replies)):
                fake = ToolChangeFake(heights={(0.0, 0.0): -5.0}, replies=replies)
                tool = make_tool(fake, options(PLATE_REMOVABLE))
                with patch('appPlugins.ToolGcodeSender.Sender.probe_timeout_s', return_value=0.02):
                    tool.on_toolchange_measure()
                self.assertIsNone(tool.toolchange.measurement)
                self.assertNotEqual(tool.toolchange.state(), STATE_MEASURED)
                if not retract_allowed:
                    self.assertFalse(any(c.startswith('G0 Z') for c in fake.commands()))

    def test_malformed_prb_evidence_is_not_a_toolchange_measurement(self):
        cases = {
            'mixed_valid_and_bad': ['[PRB:0,0,-5:1]', '[PRB:bad:1]', 'ok'],
            'merged': ['[PRB:0,0,-5:1][PRB:bad:1]', 'ok'],
            'empty_axis': ['[PRB:0,,-5:1]', 'ok'],
            'missing_axis': ['[PRB:0,-5:1]', 'ok'],
            'nonfinite_extra_axis': ['[PRB:0,0,-5,nan:1]', 'ok'],
        }
        for name, lines in cases.items():
            with self.subTest(case=name):
                fake = ToolChangeFake(heights={(0.0, 0.0): -5.0},
                                      replies={'G38.2': lines})
                tool = make_tool(fake, options(PLATE_REMOVABLE))
                tool.on_toolchange_measure()
                self.assertIsNone(tool.toolchange.measurement, name)
                self.assertNotEqual(tool.toolchange.state(), STATE_MEASURED, name)
                self.assertFalse(any(c.startswith('G0 Z') for c in fake.commands()), name)

    def test_wrong_fixed_xy_is_refused_before_probe(self):
        fake = ToolChangeFake(wcs_z=-50, heights={(0.0, 0.0): -40})
        tool = make_tool(fake, options())
        tool.on_toolchange_calibrate()
        count = fake.probe_count
        fake.x = 10.0
        fake.start_z = 0.0
        generation = tool.grbl._grbl_safety_generation
        tool.on_toolchange_measure()
        self.assertEqual(fake.probe_count, count)
        # refused before any motion: no hold, no recovery, and the reference stays
        self.assertNotIn('!', fake.commands())
        self.assertIsNone(tool.grbl._grbl_recovery)
        self.assertEqual(tool.grbl._grbl_safety_generation, generation)
        fake.x = 0.0
        tool.on_toolchange_measure()
        self.assertEqual(tool.toolchange.state(), STATE_MEASURED)

    def test_probe_overshoot_past_the_contact_is_accepted_and_prb_is_the_length(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
        port = create_virtual_port('virtual_grbl')
        self.addCleanup(port.close)
        port.reset_input_buffer()       # the start banner
        port.settings[122] = 10.0
        port.probe_heights.append(-0.5)
        tool = make_tool(port, options(tools_grbl_toolchange_probe_feed=100.0))
        tool.on_toolchange_calibrate()
        self.assertIsNone(tool.grbl._grbl_recovery)
        self.assertAlmostEqual(tool.toolchange.reference['contact_machine_z'], -0.5, places=3)

    def test_apply_readback_failures_retire_measurement_and_cached_coordinates(self):
        for fault in ('malformed', 'moved', 'stale_wco', 'unacknowledged'):
            fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
            tool = make_tool(fake, options(PLATE_REMOVABLE))
            tool.on_toolchange_measure()
            tool.grbl._last_wco = (0.0, 0.0, 0.0)
            def fail(cmd):
                if cmd.startswith('G10'):
                    if fault == 'malformed':
                        fake.replies['$#'] = ['[G54:bad]', 'ok']
                    elif fault == 'moved':
                        fake.start_z += 1.0
                    elif fault == 'stale_wco':
                        fake.replies['?'] = ['<Idle|MPos:0,0,-3|WCO:0,0,0>']
                    else:
                        fake.replies['G10'] = ['error:20']
            fake.command_hook = fail
            tool.on_toolchange_apply()
            self.assertIsNone(tool.toolchange.measurement, fault)
            self.assertNotEqual(tool.toolchange.state(), STATE_NEEDS_REMOVAL, fault)
            before = len(fake.commands())
            tool.on_toolchange_apply()
            self.assertEqual(len(fake.commands()), before)

    def test_fixed_calibration_and_correction_apply_verified_g10(self):
        fake = ToolChangeFake(wcs_z=-50.0, start_z=0.0, heights={(0.0, 0.0): -40.0})
        tool = make_tool(fake, options(PLATE_FIXED,
                                       tools_grbl_toolchange_probe_distance=50.0))
        tool.on_toolchange_calibrate()
        self.assertIsNotNone(tool.toolchange.reference)
        self.assertAlmostEqual(tool.toolchange.reference['offset_z'], -50.0)
        self.assertAlmostEqual(tool.toolchange.reference['contact_machine_z'], -40.0)

        fake.heights = {(0.0, 0.0): -38.0}
        fake.start_z = 0.0  # operator raises and replaces the tool
        tool.on_toolchange_measure()
        self.assertEqual(tool.toolchange.state(), STATE_MEASURED)
        tool.on_toolchange_apply()

        self.assertIn('G10 L2 P1 Z-48.0000', fake.commands())
        self.assertAlmostEqual(fake.wcs_z, -48.0)
        self.assertAlmostEqual(tool.toolchange.reference['offset_z'], -48.0)
        self.assertAlmostEqual(tool.toolchange.reference['contact_machine_z'], -38.0)
        g10 = [command for command in fake.commands() if command.startswith('G10')]
        self.assertEqual(len(g10), 1)
        self.assertNotIn('X', g10[0])
        self.assertNotIn('Y', g10[0])
        for contact, expected in ((-37.0, -47.0), (-41.0, -51.0)):
            fake.start_z = 0.0
            fake.heights = {(0.0, 0.0): contact}
            tool.on_toolchange_measure()
            tool.on_toolchange_apply()
            self.assertAlmostEqual(fake.wcs_z, expected)

    def test_supported_height_map_survives_fixed_plate_correction_and_is_reused(self):
        fake = ToolChangeFake(wcs_z=-50.0, start_z=0.0, heights={(0.0, 0.0): -40.0})
        tool = make_tool(fake, options(PLATE_FIXED, tools_grbl_toolchange_probe_distance=50.0))
        tool.on_toolchange_calibrate()
        self.assertIsNotNone(tool.toolchange.reference)

        # the map was probed in the calibrated frame; its height is a work-coordinate contact
        attach_map(tool, map_frame(fake), 0.2)
        target = fake_job(is_segmented_gcode=True,
                          tools={1: {'gcode': 'G21 G54\nG0 X0 Y0 Z5\nG1 X0 Y0 Z-0.1 F100\n'}})
        for contact, expected_offset in ((-38.0, -48.0), (-37.0, -47.0), (-41.0, -51.0)):
            fake.heights = {(0.0, 0.0): contact}
            fake.start_z = 0.0
            tool.on_toolchange_measure()
            self.assertEqual(tool.toolchange.state(), STATE_MEASURED)
            tool.on_toolchange_apply()
            self.assertAlmostEqual(fake.wcs_z, expected_offset)
            self.assertTrue(tool.levelling.al_heights_valid)
            self.assertEqual(tool.levelling._al_map_frame, ('G54', (0.0, 0.0, expected_offset), False))
            result = tool.levelling.autolevell_gcode(target, 'v', strict=True)
            self.assertIsNotNone(result)
            cut = result[1].splitlines()[-1]
            commanded_work_z = float(cut.split('Z')[1].split()[0])
            # The board contact and WCS both follow the tool-length change.
            board_machine_z = -49.8 + (contact - (-40.0))
            self.assertAlmostEqual(commanded_work_z + fake.wcs_z - board_machine_z, -0.1)
            self.assertEqual(tool.job_map_generation, tool.levelling._al_generation)  # the job stays on the kept map
            self.assertNotEqual(tool.grbl._start_seq, 5)
            self.assertAlmostEqual(tool.toolchange.reference['offset_z'], expected_offset)
            self.assertAlmostEqual(tool.toolchange.reference['contact_machine_z'], contact)

    def test_removable_plate_with_a_map_refuses_an_unprovable_board_zero(self):
        fake = ToolChangeFake(wcs_z=0.0, start_z=0.0, heights={(0.0, 0.0): -5.0})
        tool = make_tool(fake, options(PLATE_REMOVABLE,
                                       tools_grbl_toolchange_thickness=1.5,
                                       tools_grbl_toolchange_probe_distance=50.0))
        # the map was probed on the board surface, 1.5 below the top of the plate
        attach_map(tool, map_frame(fake), -6.5)
        tool.on_toolchange_measure()
        tool.on_toolchange_apply()
        self.assertEqual(fake.commands(), [])
        self.assertIsNone(tool.toolchange.measurement)
        self.assertTrue(tool.levelling.al_heights_valid)
        self.assertEqual(tool.levelling._al_map_frame, ('G54', (0.0, 0.0, 0.0), False))
        self.assertTrue(any('removable' in str(call).lower() and 'map' in str(call).lower()
                            for call in tool.ui.toolchange_widget.set_message.call_args_list))

    def test_height_map_with_unknown_provenance_or_another_frame_refuses_the_measurement(self):
        variants = {
            'imported': lambda tool: setattr(tool.levelling, '_al_map_imported', True),
            'no_frame': lambda tool: setattr(tool.levelling, '_al_map_frame', None),
            'units': lambda tool: setattr(tool.levelling, '_al_data_units', 'IN'),
            'other_wcs': lambda tool: setattr(
                tool.levelling, '_al_map_frame',
                ('G55', tool.levelling._al_map_frame[1], tool.levelling._al_map_frame[2])),
            'other_offset': lambda tool: setattr(
                tool.levelling, '_al_map_frame', (tool.levelling._al_map_frame[0],
                                                  (tool.levelling._al_map_frame[1][0],
                                                   tool.levelling._al_map_frame[1][1],
                                                   tool.levelling._al_map_frame[1][2] + 1.0),
                                                  tool.levelling._al_map_frame[2])),
            'other_report_units': lambda tool: setattr(
                tool.levelling, '_al_map_frame', (tool.levelling._al_map_frame[0], tool.levelling._al_map_frame[1],
                                                  not tool.levelling._al_map_frame[2])),
            'incomplete': lambda tool: tool.levelling.al_voronoi_geo_storage[1].__setitem__('height', None),
            'live_wcs': lambda tool: setattr(fake, 'wcs', 'G55'),
            'live_report_units': lambda tool: setattr(fake, 'report_inches', True),
        }
        for name, mutate in variants.items():
            with self.subTest(variant=name):
                fake = ToolChangeFake(wcs_z=-50.0, start_z=0.0, heights={(0.0, 0.0): -40.0})
                tool = make_tool(fake, options(PLATE_FIXED, tools_grbl_toolchange_probe_distance=50.0))
                tool.on_toolchange_calibrate()
                attach_map(tool, map_frame(fake), 10.0)
                mutate(tool)
                fake.heights = {(0.0, 0.0): -38.0}
                fake.start_z = 0.0
                count = fake.probe_count
                tool.on_toolchange_measure()
                self.assertEqual(fake.probe_count, count, name)
                self.assertIsNone(tool.toolchange.measurement, name)
                self.assertFalse(any(command.startswith('G10') for command in fake.commands()), name)

    def test_failed_contact_or_offset_readback_leaves_no_usable_map(self):
        for fault in ('contact', 'readback'):
            with self.subTest(fault=fault):
                fake = ToolChangeFake(wcs_z=-50.0, start_z=0.0, heights={(0.0, 0.0): -40.0})
                tool = make_tool(fake, options(PLATE_FIXED, tools_grbl_toolchange_probe_distance=50.0))
                tool.on_toolchange_calibrate()
                attach_map(tool, map_frame(fake), 10.0)
                if fault == 'contact':
                    fake.heights = {}
                    fake.start_z = 0.0
                    tool.on_toolchange_measure()
                else:
                    fake.heights = {(0.0, 0.0): -38.0}
                    fake.start_z = 0.0
                    tool.on_toolchange_measure()
                    def fail(cmd):
                        if cmd.startswith('G10'):
                            fake.start_z += 1.0
                    fake.command_hook = fail
                    tool.on_toolchange_apply()
                    self.assertTrue(any(command.startswith('G10') for command in fake.commands()))

                self.assertIsNone(tool.toolchange.measurement, fault)
                self.assertFalse(tool.levelling.al_heights_valid, fault)
                self.assertIsNone(tool.levelling._al_map_frame, fault)
                self.assertIsNone(tool.job_map_generation, fault)
                before = len(fake.commands())
                tool.on_toolchange_measure()
                self.assertEqual(len(fake.commands()), before, fault)

    def test_stop_zero_and_reset_invalidate_the_height_map(self):
        for action in ('stop', 'zero'):
            with self.subTest(map='active', action=action):
                fake = ToolChangeFake(wcs_z=-50.0, start_z=0.0, heights={(0.0, 0.0): -40.0})
                tool = make_tool(fake, options(PLATE_FIXED, tools_grbl_toolchange_probe_distance=50.0))
                tool.on_toolchange_calibrate()
                attach_map(tool, map_frame(fake), 10.0)
                if action == 'stop':
                    tool.__dict__['_toolchange_busy'] = True
                    tool.__dict__['_toolchange_action'] = 'measure'
                    tool.on_grbl_stop()
                else:
                    tool.on_grbl_zero('z')
                self.assertFalse(tool.levelling.al_heights_valid, action)
                self.assertIsNone(tool.levelling._al_map_frame, action)
                self.assertIsNone(tool.job_map_generation, action)
        for action in ('zero', 'reset'):
            for imported in (True, False):
                with self.subTest(map='imported_or_unbound', action=action, imported=imported):
                    fake = ToolChangeFake(wcs_z=-50.0, start_z=0.0, heights={(0.0, 0.0): -40.0})
                    tool = make_tool(fake, options(PLATE_FIXED))
                    attach_map(tool, None, 10.0)
                    tool.levelling._al_map_imported = imported
                    start_seq = tool.grbl._start_seq
                    if action == 'zero':
                        tool.on_grbl_zero('z')
                    else:
                        tool._toolchange_new_session('reset')
                    self.assertFalse(tool.levelling.al_heights_valid, action)
                    self.assertIsNone(tool.levelling._al_map_frame, action)
                    self.assertFalse(tool.levelling._al_map_imported, action)
                    self.assertIsNone(tool.job_map_generation, action)
                    self.assertNotEqual(tool.grbl._start_seq, start_seq, action)

    def test_a_repeated_apply_result_does_not_shift_the_map_twice(self):
        fake = ToolChangeFake(wcs_z=-50.0, start_z=0.0, heights={(0.0, 0.0): -40.0})
        tool = make_tool(fake, options(PLATE_FIXED, tools_grbl_toolchange_probe_distance=50.0))
        tool.on_toolchange_calibrate()
        attach_map(tool, map_frame(fake), 10.0)
        fake.heights = {(0.0, 0.0): -38.0}
        fake.start_z = 0.0
        tool.on_toolchange_measure()
        payloads = []
        tool.toolchange_result_sig.emit.side_effect = lambda payload: (
            payloads.append(payload), tool._on_toolchange_result(payload))
        tool.on_toolchange_apply()
        applied = [payload for payload in payloads if payload.get('action') == 'apply'][0]
        height = tool.levelling.al_voronoi_geo_storage[1]['height']
        frame = tool.levelling._al_map_frame

        tool._on_toolchange_result(applied)
        self.assertEqual(tool.levelling.al_voronoi_geo_storage[1]['height'], height)
        self.assertEqual(tool.levelling._al_map_frame, frame)
        self.assertAlmostEqual(height, 10.0)

    def test_inch_report_units_convert_and_preserve_the_wcs_xy(self):
        # report in inches, work offset -2 in; contact -1 in for the reference tool
        fake = ToolChangeFake(wcs_z=-2.0 * 25.4, start_z=0.0, wcs_x=1.0, wcs_y=2.0,
                              report_inches=True, heights={(0.0, 0.0): -25.4})
        tool = make_tool(fake, options(PLATE_FIXED, tools_grbl_toolchange_probe_distance=25.4), units='IN')
        tool.on_toolchange_calibrate()
        self.assertAlmostEqual(tool.toolchange.reference['offset_z'], -2.0)
        self.assertAlmostEqual(tool.toolchange.reference['contact_machine_z'], -1.0)

        fake.heights = {(0.0, 0.0): -22.86}  # -0.9 in, the replacement protrudes 0.1 in farther
        fake.start_z = 0.0
        tool.on_toolchange_measure()
        tool.on_toolchange_apply()
        self.assertIn('G10 L2 P1 Z-1.9000', fake.commands())
        self.assertAlmostEqual(fake.wcs_z, -1.9 * 25.4)
        self.assertAlmostEqual(fake.wcs_x, 1.0)
        self.assertAlmostEqual(fake.wcs_y, 2.0)
        g10 = [command for command in fake.commands() if command.startswith('G10')][0]
        self.assertNotIn('X', g10)
        self.assertNotIn('Y', g10)

    def test_nondefault_wcs_is_adjusted_without_selecting_another_frame(self):
        for wcs, expected_line, check_xy in (('G59.1', 'G10 L2 P7 Z-48.0000', False),
                                             ('G55', 'G10 L2 P2 Z-48.0000', True)):
            with self.subTest(wcs=wcs):
                fake = ToolChangeFake(wcs_z=-50, wcs_x=2, wcs_y=3, heights={(0.0, 0.0): -40})
                fake.wcs = wcs
                tool = make_tool(fake, options())
                tool.on_toolchange_calibrate()
                fake.start_z = 0.0
                fake.heights = {(0.0, 0.0): -38}
                tool.on_toolchange_measure()
                tool.on_toolchange_apply()
                self.assertIn(expected_line, fake.commands())
                self.assertAlmostEqual(fake.wcs_z, -48)
                if check_xy:
                    self.assertEqual((fake.wcs_x, fake.wcs_y), (2, 3))
                    self.assertFalse(any(c in ('G54', 'G55') for c in fake.commands()))
                else:
                    self.assertNotEqual(tool.grbl._grbl_recovery, 'needs_reset')

    def test_removable_measurement_sets_the_board_zero_and_needs_removal(self):
        fake = ToolChangeFake(wcs_z=0.0, start_z=0.0, heights={(0.0, 0.0): -5.0})
        tool = make_tool(fake, options(PLATE_REMOVABLE,
                                       tools_grbl_toolchange_thickness=1.5,
                                       tools_grbl_toolchange_probe_distance=50.0))
        tool.on_toolchange_measure()
        self.assertEqual(tool.toolchange.state(), STATE_MEASURED)
        tool.on_toolchange_apply()
        self.assertIn('G10 L2 P1 Z-6.5000', fake.commands())
        self.assertAlmostEqual(fake.wcs_z, -6.5)
        self.assertEqual(tool.toolchange.state(), STATE_NEEDS_REMOVAL)
        tool.on_toolchange_acknowledge()
        self.assertEqual(tool.toolchange.state(), STATE_READY)
        # a probe that fails leaves the plate on the board too: the next Start asks
        self.assertFalse(tool._plate_on_board)
        fake.replies = {'G38.2': ['ALARM:4']}
        tool.on_toolchange_measure()
        self.assertTrue(tool._plate_on_board)

    def measure_after_retract(self, ecut, live):
        """The measurement of a contact at Z-5 (start Z0) after the controller reported the live position `live`."""
        fake = ToolChangeFake(wcs_z=0.0, start_z=0.0, heights={(0.0, 0.0): -5.0})
        tool = make_tool(fake, options(PLATE_REMOVABLE))
        tool._ecut_settings_capable = lambda port: ecut
        tool.grbl._grbl_caps = {'probe': True}
        moved = []

        def retract(cmd):
            # the first position report after the contact: the controller already retracted on its own
            if cmd == '?' and fake.probe_count == 1 and not moved:
                moved.append(True)
                fake.start_z, fake.x = live[2], live[0]
        fake.command_hook = retract
        tool.on_toolchange_measure()
        return tool

    def test_ecut_native_retract_after_the_contact_keeps_the_measurement(self):
        for live in ((0.0, 0.0, -5.0), (0.0, 0.0, -4.999), (0.0, 0.0, -4.0)):
            with self.subTest(live=live):
                tool = self.measure_after_retract(True, live)
                self.assertIsNotNone(tool.toolchange.measurement)
                self.assertAlmostEqual(tool.toolchange.measurement['contact_machine_z'], -5.0)
        for live in ((0.0, 0.0, 0.5), (0.1, 0.0, -5.0)):
            with self.subTest(refused=live):
                self.assertIsNone(self.measure_after_retract(True, live).toolchange.measurement)
        with self.subTest(grbl=True):
            # stock GRBL keeps the equality: the live position is the contact (within 2 report quanta)
            self.assertIsNone(self.measure_after_retract(False, (0.0, 0.0, -4.0)).toolchange.measurement)


class TestToolChangeWidget(unittest.TestCase):
    """The real Qt buttons, the real signals and the real worker round trip."""

    def setUp(self):
        self.tool = None

    def tearDown(self):
        if self.tool is not None:
            self.tool.grbl._grbl_port_ready = lambda: False
            self.tool.on_plugin_cleanup()
            self.tool.app.ui.grbl_console_dock.close()
            self.tool.app.ui.grbl_console_dock.deleteLater()
            self.tool.close()
            self.tool.deleteLater()
            from tests.grbl_stream_helpers import drop_console_event_filters
            drop_console_event_filters()
            QtWidgets.QApplication.processEvents()

    def make_tool(self, options_data):
        from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
        from tests.test_camera_calibration import make_public_app

        app = make_public_app()
        app.ui.grbl_console_dock = QtWidgets.QDockWidget()
        app.options = options_data
        app.options['tools_grbl_console_visible'] = True
        tool = ToolGCodeSender(app)
        with patch('appPlugins.Common.levelling_core.ShapeCollection'), \
                patch('appPlugins.ToolGcodeSender.SenderCameraUI.QMediaDevices.videoInputs',
                      return_value=[]):
            tool.run()
        self.tool = tool
        return tool

    def wire(self, tool, fake):
        self.fake = fake
        tool.grbl.grbl_ser_port = fake
        tool.grbl._grbl_connected = True
        tool.grbl._grbl_report_inches = False
        tool._toolchange_new_session('test')
        tool._grbl_set_ui_connected(True)
        jobs = []

        tool.app.worker_task.emit.side_effect = lambda task: jobs.append(task['fcn'])
        tool._status_poll_timer.stop()
        return jobs

    def run_job(self, jobs):
        port = self.fake
        errors = []
        def run():
            try:
                jobs.pop(0)()
            except BaseException as err:
                errors.append(err)
        worker = threading.Thread(target=run)
        worker.start()
        deadline = time.monotonic() + 10.0
        while worker.is_alive() and time.monotonic() < deadline:
            QtWidgets.QApplication.processEvents()
            time.sleep(0.001)
        worker.join(1.0)
        self.assertFalse(worker.is_alive(), 'worker did not finish')
        self.assertEqual(errors, [])
        QtWidgets.QApplication.processEvents()
        self.assertNotIn(threading.get_ident(), port.worker_threads)

    def test_real_buttons_calibrate_measure_and_apply(self):
        fake = ToolChangeFake(wcs_z=-50.0, start_z=0.0, heights={(0.0, 0.0): -40.0})
        tool = self.make_tool(options(PLATE_FIXED, tools_grbl_toolchange_probe_distance=50.0))
        jobs = self.wire(tool, fake)
        widget = tool.ui.toolchange_widget

        widget.calibrate_button.click()
        self.assertEqual(len(jobs), 1)
        self.run_job(jobs)
        self.assertIsNotNone(tool.toolchange.reference)

        fake.heights = {(0.0, 0.0): -38.0}
        fake.start_z = 0.0
        widget.measure_button.click()
        self.run_job(jobs)
        self.assertEqual(tool.toolchange.state(), STATE_MEASURED)
        widget.apply_button.click()
        self.run_job(jobs)
        self.assertAlmostEqual(fake.wcs_z, -48.0)
        self.assertEqual(tool.toolchange.state(), STATE_REFERENCE)
        self.assertTrue(widget.apply_button.isEnabled() is False)

    def test_queued_work_is_retired_by_clear_stop_and_settings(self):
        for action in ('clear', 'stop', 'disable', 'settings', 'units', 'home', 'reset', 'ui_reset', 'close'):
            with self.subTest(action=action):
                fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
                tool = self.make_tool(options(PLATE_REMOVABLE))
                jobs = self.wire(tool, fake)
                tool.ui.toolchange_widget.measure_button.click()
                if action == 'clear':
                    tool.on_toolchange_clear()
                elif action == 'stop':
                    tool.ui.toolchange_widget.stop_button.click()
                elif action == 'disable':
                    tool.app.options['tools_grbl_toolchange_plate'] = 'disabled'
                elif action == 'settings':
                    tool.app.options['tools_grbl_toolchange_probe_feed'] = 20.0
                elif action == 'units':
                    tool.app.app_units = 'IN'
                elif action == 'home':
                    # Home is refused during an operation: its session change is tested directly
                    tool._toolchange_new_session('home')
                elif action == 'ui_reset':
                    with patch('appPlugins.Common.levelling_core.ShapeCollection'), \
                            patch('appPlugins.ToolGcodeSender.SenderCameraUI.QMediaDevices.videoInputs',
                                  return_value=[]):
                        tool.set_tool_ui()
                elif action == 'close':
                    tool.on_plugin_cleanup()
                else:
                    tool._reset_now()
                self.run_job(jobs)
                self.assertFalse(any(c.startswith(('G38', 'G10')) for c in fake.commands()))
                self.assertIsNone(tool.toolchange.measurement)
                self.tearDown()
                self.tool = None

    def test_stop_during_probe_immediately_retires_measurement_before_worker_finishes(self):
        fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
        tool = self.make_tool(options(PLATE_REMOVABLE))
        jobs = self.wire(tool, fake)
        tool.ui.toolchange_widget.measure_button.click()
        self.run_job(jobs)
        self.assertTrue(tool.ui.toolchange_widget.apply_button.isEnabled())
        entered, release = threading.Event(), threading.Event()
        def pause():
            if fake.commands()[-1].startswith('G38'):
                entered.set()
                release.wait(5.0)
        fake.read_hook = pause
        tool.ui.toolchange_widget.measure_button.click()
        worker = threading.Thread(target=jobs.pop(0))
        worker.start()
        try:
            self.assertTrue(entered.wait(2.0))
            tool.ui.toolchange_widget.stop_button.click()
            self.assertFalse(tool.ui.toolchange_widget.apply_button.isEnabled())
            self.assertIsNone(tool.toolchange.measurement)
        finally:
            release.set()
            worker.join(5.0)
        QtWidgets.QApplication.processEvents()
        self.assertFalse(worker.is_alive())
        self.assertFalse(any(c.startswith('G10') for c in fake.commands()))
        self.assertIsNone(tool.toolchange.measurement)

    def test_live_options_callback_retires_fixed_reference(self):
        from appHandlers.appLifecycle import AppLifecycle
        from appCommon.Common import LoudDict
        fake = ToolChangeFake(heights={(0.0, 0.0): -5.0})
        tool = self.make_tool(options())
        jobs = self.wire(tool, fake)
        tool.ui.toolchange_widget.calibrate_button.click()
        self.run_job(jobs)
        tool.app.grbl_sender_tool = tool
        tool.app.options = LoudDict(tool.app.options)
        lifecycle = AppLifecycle(tool.app)
        tool.app.options.set_change_callback(lifecycle.on_options_value_changed)
        tool.app.options['tools_grbl_toolchange_plate'] = 'disabled'
        self.assertIsNone(tool.toolchange.reference)
        self.assertFalse(tool.ui.toolchange_widget.apply_button.isEnabled())

    def test_imported_inch_preferences_restore_in_mm_and_persist_physical_values(self):
        from appGUI.preferences.PreferencesUIManager import PreferencesUIManager
        from appGUI.preferences.tools.ToolsGrblSenderPrefGroupUI import ToolsGrblSenderPrefGroupUI
        from tests.test_grbl_sender_construct import make_app
        app = make_app()
        group = ToolsGrblSenderPrefGroupUI(app)
        manager = PreferencesUIManager.__new__(PreferencesUIManager)
        manager.ui = SimpleNamespace(app=app)
        manager.defaults = AppDefaults()
        manager.alpha_color_keys = set()
        manager.defaults_form_fields = {'tools_grbl_toolchange_thickness': group.toolchange_thickness_entry}
        manager.defaults_write_form_field('tools_grbl_toolchange_thickness', defaults_dict={
            'tools_grbl_toolchange_thickness': 0.1, 'tools_grbl_toolchange_units': 'IN'})
        self.assertAlmostEqual(group.toolchange_thickness_entry.get_value(), 2.54)
        manager.defaults_read_form()
        self.assertEqual(manager.defaults['tools_grbl_toolchange_units'], 'MM')
        self.assertAlmostEqual(manager.defaults['tools_grbl_toolchange_thickness'], 2.54)
        manager.defaults_form_fields = {'tools_grbl_toolchange_plate': group.toolchange_plate_radio}
        for legacy in ('none', None, 'disabled'):
            manager.defaults_write_form_field('tools_grbl_toolchange_plate',
                                              defaults_dict={'tools_grbl_toolchange_plate': legacy})
            self.assertEqual(group.toolchange_plate_radio.get_value(), 'disabled')
            manager.defaults_read_form()
            self.assertEqual(manager.defaults['tools_grbl_toolchange_plate'], 'disabled')


class TestHostToolChangePreamble(unittest.TestCase):
    """The pure resume build of a host tool change (pause policy): preamble and the rest of the stream."""

    @staticmethod
    def start(**changes):
        data = dict(pos=(0.0, 0.0, 5.0), units='MM', dist=90, motion=0, feed_mode=94, plane=17, wcs=54,
                    feed=None, spindle=5, speed=0.0, coolant=())
        data.update(changes)
        return SenderGen.JobStart(**data)

    def resume(self, lines, m6_index, next_index=None, dwell=0.0, **changes):
        preamble, tail = SenderGen.tool_change_resume(
            lines, m6_index, m6_index + 1 if next_index is None else next_index, 5.0, 'MM', 4, dwell,
            self.start(**changes))
        # '10.0000' -> '10'
        return [re.sub(r'(?<=\d)\.0+\b', '', line) for line in preamble], tail

    def test_tool_digits_do_not_join_the_preceding_move(self):
        for units, mode, tool in [('MM', 'G21', 'T1 2'), ('IN', 'G20', 'T1(comment) 2')]:
            lines = [mode + ' G90 G0 X0 Y0 Z5', 'G0 Z-1 ' + tool + ' M6', 'G1 X5 F100']
            preamble, tail = SenderGen.tool_change_resume(lines, 1, 2, 5, units, 4, 0, self.start(units=units))
            self.assertEqual(SenderGen.clean_lines(preamble[-1]), ['G0 Z-1'])
            self.assertEqual(tail, lines[2:])

    def test_preamble_and_tail_of_the_cases(self):
        absolute = ['G21 G90', 'G0 X10 Y10', 'G1 Z-1 F300', 'G1 X20']
        cases = [
            # name, lines, m6 index, next index, JobStart changes, tail of the preamble, tail
            ('a mixed block', absolute + ['T2 M6 G0 X0', 'M0', 'X30'], 4, 6, {},
             ['G1 Z-1 F300', 'G90', 'G1', 'G0 X0'], ['X30']),
            ('b G91 prefix', ['G0 Z10', 'G91', 'G1 X5 F300', 'T2 M6', 'X5'], 3, 4, dict(pos=(5.0, 5.0, 10.0)),
             ['G0 Z10', 'G0 X10 Y5', 'M5 S0', 'G1 Z10 F300', 'G91', 'G1'], ['X5']),
            ('i G91 at the job start', ['G1 X10 F300', 'T2 M6', 'G90 G0 Z5', 'G91', 'X5'], 1, 2,
             dict(pos=(100.0, 0.0, 5.0), dist=91),
             ['G0 X110 Y0', 'M5 S0', 'F300', 'G91', 'G1'], ['G90 G0 Z5', 'G91', 'X5']),
            ('h M6 first block', ['T2 M6', 'G1 Z-1 F300', 'G1 X20'], 0, 1, dict(pos=(5.0, 5.0, 10.0)),
             ['G0 Z10', 'G0 X5 Y5', 'M5 S0', 'G90', 'G0'], ['G1 Z-1 F300', 'G1 X20']),
            ('j G1 inherited, F word first', ['G1 Z5', 'X1', 'T2 M6', 'F300 X2'], 2, 3, dict(motion=1), ['G90', 'G1'],
             ['F300 X2']),
            ('g G2 in the M6 block', ['G17', 'G0 X10 Y0 Z5', 'G1 F300', 'G2 X0 Y10 I-10 J0',
                                      'T2 M6 X0 Y0 I-5 J0', 'M0', 'G1 X1'], 4, 6, {},
             ['G1 Z5 F300', 'G90', 'G2 X0 Y0 I-5 J0'], ['G1 X1']),
            ('g G3 after the M6', ['G17', 'G0 X10 Y0 Z5', 'G1 F300', 'G3 X0 Y10 I-10 J0',
                                   'T2 M6', 'M0', 'X5 Y5 I1 J0'], 4, 6, {},
             ['G1 Z5 F300', 'G90'], ['G3 X5 Y5 I1 J0']),
        ]
        for name, lines, m6, nxt, changes, end, tail in cases:
            with self.subTest(name):
                preamble, rest = self.resume(lines, m6, nxt, **changes)
                self.assertEqual(preamble[-len(end):], end)
                self.assertEqual(rest, tail)
                self.assertFalse([line for line in preamble + rest if 'M6' in line or 'T2' in line])

    def test_states_that_the_program_does_not_set(self):
        # the initial plane and WCS are always written, the program's own ones win
        preamble, _rest = self.resume(['G0 X1 Y1 Z5', 'T2 M6'], 1, plane=18, wcs=55)
        self.assertEqual(preamble[8:10], ['G18', 'G55'])
        preamble, _rest = self.resume(['G19 G56', 'G0 X1 Y1 Z5', 'T2 M6'], 2, plane=18, wcs=55)
        self.assertEqual(preamble[8:10], ['G19', 'G56'])
        # the tool length offset line is not written
        preamble, _rest = self.resume(['G43.1 Z1', 'G0 X1 Y1 Z5', 'T2 M6'], 2)
        self.assertFalse([line for line in preamble if line.startswith(('G43', 'G49'))])

    def test_spindle_and_coolant_are_restored_from_the_program(self):
        on = ['G0 X1 Y1 Z5', 'M3 S10000', 'M8', 'T2 M6', 'G1 X2 F100']
        preamble, _rest = self.resume(on, 3, dwell=3.0)
        self.assertEqual(preamble[:2], ['M5', 'M9'])
        index = preamble.index('M3 S10000')
        self.assertEqual(preamble[index:index + 3], ['M3 S10000', 'G4 P3', 'M8'])
        off = ['G0 X1 Y1 Z5', 'M3 S10000', 'M5', 'M9', 'T2 M6']
        preamble, _rest = self.resume(off, 4, dwell=3.0, spindle=3, coolant=(7,))
        self.assertEqual(preamble[:2], ['M5', 'M9'])
        self.assertFalse([line for line in preamble if line.split()[0] in ('M3', 'M4', 'M7', 'M8', 'G4')])

    def test_replacement_speed_across_rapid_positioning(self):
        head = ['G21 G90 G54 G17 G94', 'G0 X0 Y0 Z5', 'M3 S12000', 'T2 M6']
        cut = ['G1 Z-1 F80']
        with self.assertRaisesRegex(ValueError, 'speed'):
            self.resume(head + ['G0 X1', 'M3 S0'] + cut + ['S9000'], 3, dwell=0.0)
        # S is modal: a bare M3/M4 takes the speed that the program set before the M6
        _preamble, rest = self.resume(head + ['X1', 'M4'] + cut, 3, dwell=0.0)
        self.assertEqual(rest[:2], ['X1', 'M4 S12000.0000'])
        for setup in (['S9000', 'G0 X1', 'M3'], ['M3', 'X1', 'S9000'], ['G0 X1', 'M5']):
            with self.subTest(setup):
                preamble, rest = self.resume(head + setup + cut, 3, dwell=0.0)
                self.assertFalse(any(line.startswith(('M3', 'M4')) for line in preamble))
                self.assertEqual(rest, setup + cut)
        preamble, _rest = self.resume(head + ['G0 X1', 'G1', 'Z-1 F80', 'M5'], 3)
        self.assertIn('M3 S12000', preamble)

    def test_replacement_starts_at_first_speed_before_reentry(self):
        head = ['G21 G90', 'G0 X10 Y10 Z5', 'M3 S12000']
        tail = ['S3000', 'G4 P10', 'S18000', 'G1 X20 F200']
        for plunge in ([], ['G1 Z-1 F80']):
            with self.subTest(plunge=plunge):
                lines = head + plunge + ['T2 M6']
                preamble, rest = self.resume(lines + tail, len(lines) - 1)
                self.assertIn('M3 S3000', preamble)
                self.assertNotIn('M3 S18000', preamble)
                self.assertEqual(rest[-2:], tail[-2:])
                self.assertEqual((preamble + rest).count('G4 P10'), 1)
                if plunge:
                    self.assertLess(preamble.index('G4 P10'), preamble.index(plunge[0]))
        numbered = ['N90 S3000', 'N100 G4 P10', 'N110 S18000', 'N120 G1 X20 F200']
        preamble, rest = self.resume(head + ['G1 Z-1 F80', 'T2 M6'] + numbered, 4)
        self.assertLess(preamble.index('G4 P10'), preamble.index('G1 Z-1 F80'))
        self.assertEqual(rest, ['N90 S3000', 'N100 G4 P0'] + numbered[2:])

    def test_reentry_does_not_move_a_dwell_across_other_commands(self):
        head = ['G21 G90', 'G0 X10 Y10 Z5', 'M3 S12000', 'G1 Z-1 F80', 'T2 M6']
        for setup in (['S3000', 'M8'], ['S3000', 'G0 Z6'], ['M8 S3000'], ['M8', 'S3000']):
            with self.subTest(setup=setup):
                tail = setup + ['G4 P10', 'G1 X20 F200']
                preamble, rest = self.resume(head + tail, 4, dwell=3.0)
                start = preamble.index('M3 S3000')
                self.assertEqual(preamble[start:start + 3], ['M3 S3000', 'G4 P3', 'G1 Z-1 F80'])
                self.assertEqual(rest, tail)

    def test_probe_needs_program_feed_after_restart_or_tool_change(self):
        head = ['G21 G90', 'G0 X10 Y10 Z5']
        for probe in ('G38.2', 'G38.3', 'G38.4', 'G38.5'):
            with self.subTest(probe=probe):
                tail = [probe + ' Z-5', 'G0 Z10']
                with self.assertRaisesRegex(ValueError, 'positive feed'):
                    self.resume(head + ['T2 M6'] + tail, 2, feed=0)
                with self.assertRaisesRegex(ValueError, 'positive feed'):
                    SenderGen.restart_preamble(head + tail, 3, 5.0, 'MM', initial=self.start(feed=0),
                                               confirmed_tlo=0)
                tail[0] += ' F20'
                self.assertEqual(self.resume(head + ['T2 M6'] + tail, 2, feed=0)[1], tail)
                self.assertEqual(SenderGen.restart_preamble(head + tail, 3, 5.0, 'MM', initial=self.start(feed=0),
                                                            confirmed_tlo=0)[1], tail)

    def test_the_spindle_start_of_the_job_after_the_resume_waits_once_before_the_first_cut(self):
        lines = ['M3 S20000', 'G1 Z6 F200', 'T2 M6', 'G43.1 Z1', 'M3 S2000', 'G1 Z-1 F80']
        preamble, rest = self.resume(lines, 2, dwell=3.0)
        self.assertFalse(any(line.startswith(('M3', 'M4')) for line in preamble))
        self.assertEqual(rest[1], 'M3 S2000 G4 P3')
        for first, last in (('M3', 'S2000'), ('S2000', 'M3')):
            with self.subTest(first=first):
                tail = [first, 'G43.1 Z1', last, 'G1 Z-1 F80']
                preamble, rest = self.resume(lines[:3] + tail, 2, dwell=3.0)
                self.assertFalse(any(line.startswith(('M3', 'M4')) for line in preamble))
                self.assertEqual(rest, [first, 'G43.1 Z1', last + ' G4 P3', 'G1 Z-1 F80'])
        head = ['G0 Z5', 'M3 S20000 F100', 'T2 M6 M5']
        with self.subTest('no replacement speed'), self.assertRaisesRegex(ValueError, 'speed'):
            self.resume(['G0 Z5', 'F100', 'T2 M6 M5', 'M3', 'G1 Z-1 F80'], 2, dwell=3.0)
        with self.subTest('speed before stop'):
            preamble, _rest = self.resume(head[:2] + ['T2 M6', 'S2000', 'M5'], 2, dwell=3.0)
            self.assertFalse(any(line.startswith(('M3', 'M4')) for line in preamble))
        preamble, rest = self.resume(head + ['M3 S2000', 'G1 Z-1 F80'], 2, dwell=3.0)
        self.assertFalse(any('S20000' in line for line in preamble))
        self.assertEqual(rest[0], 'M3 S2000 G4 P3')
        head = ['G0 Z5', 'M5 S0', 'T2 M6']
        self.assertEqual(self.resume(head + ['M3', 'S12000', 'G1 Z-1 F80'], 2, dwell=3.0)[1],
                         ['M3', 'S12000 G4 P3', 'G1 Z-1 F80'])
        head = ['G0 X1 Y1 Z5', 'M5', 'T2 M6']
        drill = ['G81 X5 Y5 Z-2 R1 F100', 'G80']
        for tail, expected in (
                (['M3 S10000'] + drill, ['M3 S10000 G4 P3'] + drill),
                (['M3 S9000', 'G2 I1 F100', 'M5'], ['M3 S9000 G4 P3', 'G2 I1 F100', 'M5']),
                (['G18 G3 X3 I1 F100', 'M3 S9000', 'G43.1 Z1', 'K1', 'S6000', 'M5'],
                 ['G18 G3 X3 I1 F100', 'M3 S9000 G4 P3', 'G43.1 Z1', 'K1', 'S6000', 'M5']),
                (['N10 M3 S12000', 'N20 G4 P0', 'N30 G1 Z-1 F100'],
                 ['N10 M3 S12000 G4 P3', 'N20 G4 P0', 'N30 G1 Z-1 F100']),
                (['M3 S9000', 'G0 X2', 'G1 Z-1 F100'], ['M3 S9000 G4 P3', 'G0 X2', 'G1 Z-1 F100']),
                (['M3 S9000 X2', 'S9000', 'G1 Z-1 F100'], ['M3 S9000 X2', 'S9000 G4 P3', 'G1 Z-1 F100']),
                (['M3 S9000', 'G0 X2', 'G4 P1', 'G1 Z-1 F100'], None),     # the dwell of the job
                (['T3 M6', 'M3 S9000', 'G1 Z-1 F100'], None)):             # its own Resume starts the spindle
            with self.subTest(tail):
                self.assertEqual(self.resume(head + tail, 2, dwell=3.0)[1], tail if expected is None else expected)
        for tail in (['M3 S9000 G1 Z-1 F100'], ['M3 G0 X12', 'G1 Z-1 F100'], ['M3 S10000 G0 X5'] + drill):
            with self.subTest(tail), self.assertRaisesRegex(ValueError, 'dwell'):
                self.resume(head + tail, 2, dwell=3.0)
        # one dwell only: the preamble has it already
        preamble, rest = self.resume(['G0 X1 Y1 Z5', 'M3 S9000', 'T2 M6', 'M3 S9000', 'G1 Z-1 F100'], 2, dwell=3.0)
        self.assertEqual(sum('G4 ' in line for line in preamble + rest), 1)
        # the re-entry never goes into the material before the M3 of the job
        with self.assertRaisesRegex(ValueError, 'spindle off'):
            self.resume(['G1 X1 Z-1 F100', 'M5', 'T2 M6', 'M3 S9000', 'G1 X2'], 2, dwell=3.0)

    def test_unknown_modes_refuse_with_the_mode_name(self):
        with self.subTest(case='unknown_feed_before_inherited_feed_move'):
            with self.assertRaisesRegex(ValueError, 'A positive feed rate is needed'):
                self.resume(['G1 Z5', 'X1', 'T2 M6', 'X2'], 2, 3, motion=1)
        lines = ['G21 X1', 'T2 M6']    # G21 sets no group of these modes
        for field, value, word in (('feed_mode', None, 'feed mode'), ('feed_mode', 93, 'G93'),
                                   ('dist', None, 'distance mode'), ('motion', None, 'motion mode'),
                                   ('plane', None, 'plane'), ('wcs', None, 'work coordinate'),
                                   ('spindle', None, 'spindle')):
            with self.subTest(field, value=value):
                with self.assertRaises(ValueError) as caught:
                    self.resume(lines, 1, **{field: value})
                self.assertIn(word, str(caught.exception))
        # a mode that the program sets itself is not needed from the controller
        self.resume(['G90 G0 G17 G54 G94 M5', 'G0 X1 Y1 Z5', 'T2 M6'], 2, dist=None, motion=None, feed_mode=None,
                    plane=None, wcs=None, spindle=None)

    def test_check_at_start(self):
        numbers = [10, 11, 12, 13]
        ok = ['G0 X1 Y1 Z5', 'M3 S1000', 'T2 M6', 'G1 X2 F100']
        self.assertIsNone(SenderGen.check_tool_change_job(ok, numbers, 5.0, 'MM', 4, 0.0, self.start()))
        probe = ['G0 X1 Y1 Z5', 'G38.2 Z-5 F10', 'T2 M6', 'G1 X2 F100']
        message = SenderGen.check_tool_change_job(probe, numbers, 5.0, 'MM', 4, 0.0, self.start())
        self.assertIn('12', message)
        message = SenderGen.check_tool_change_job(ok, numbers, 5.0, 'MM', 4, 0.0, self.start(feed_mode=None))
        self.assertIn('feed mode', message)

    def test_from_live_reads_the_modal_answer(self):
        modal = parse_grbl_modal('[GC:G1 G55 G18 G21 G91 G94 M5 T0 F100 S0]')
        start = SenderGen.JobStart.from_live((1.0, 2.0, 3.0), 'MM', modal, coolant=(8,))
        self.assertEqual((start.pos, start.units, start.dist, start.motion, start.feed_mode, start.plane, start.wcs),
                         ((1.0, 2.0, 3.0), 'MM', 91, 1, 94, 18, 55))
        self.assertEqual((start.feed, start.spindle, set(start.coolant)), (None, None, {8}))
        start = SenderGen.JobStart.from_live((0, 0, 0), 'MM', parse_grbl_modal('[GC:G21]'))
        self.assertEqual((start.dist, start.motion, start.feed_mode, start.plane, start.wcs),
                         (None, None, None, None, None))


class ToolPauseFake(FakeGrbl):
    """A FakeGrbl whose $G answer, G92 offset and machine position the test sets."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gc = None
        self.g92 = (0.0, 0.0, 0.0)
        self.mpos = (0.0, 0.0, 0.0)
        self.g54 = (0.0, 0.0, 0.0)
        self.tlo = 0.0

    def _answer(self, cmd):
        if cmd == '$G' and self.gc is not None:
            self._send(self.gc, 'ok')
        elif cmd == '$#':
            self._send('[G54:%.3f,%.3f,%.3f]' % self.g54, '[G55:0,0,-20]',
                       '[G92:%.3f,%.3f,%.3f]' % self.g92, '[TLO:%.3f]' % self.tlo, 'ok')
        elif cmd == '?':
            self._send('<%s|MPos:%.3f,%.3f,%.3f|FS:0,0>' % ((self.state,) + self.mpos))
        else:
            super()._answer(cmd)


class TestHostToolChangePolicy(unittest.TestCase):
    """The M6 policy of a controller with no tool change (stock GRBL), through the real Start."""
    PROGRAM = 'G21 G90\nG0 X10 Y10\nG1 Z-1 F300\nG1 X20\nT2 M6\nM0\nX30\n'

    def start(self, policy, program=None, fake=None):
        from tests.grbl_stream_helpers import make_stream_tool
        fake = fake or ToolPauseFake()
        tool = make_stream_tool(fake, source=program or self.PROGRAM)
        tool.app.collection.get_by_name.return_value.z_move = 5.0
        tool.app.options['tools_grbl_m6_policy'] = policy
        tool.on_start()
        return tool, fake

    def resume(self, tool, fake):
        """Press Resume; the lines that the port got from it."""
        before = len(fake.written)
        tool._on_resume_button()
        return [c for c in fake.commands()[before:] if c != '?']

    def test_host_m6_prompts_for_tool_selected_on_previous_line(self):
        tool, _fake = self.start('pause', self.PROGRAM.replace('T2 M6', 'T1\nT2.0 M6'))
        self.assertIn('T2', tool.ui.status_strip.set_recovery.call_args.args[0])
        tool, fake = self.start('pause', self.PROGRAM.replace('T2 M6', 'T1\nT2.5 M6'))
        self.assertNotIn('G0 X10 Y10', fake.commands())
        tool, _fake = self.start('pause', self.PROGRAM.replace('T2 M6', 'N10T7\nM6'))
        self.assertEqual(tool.stream_ended_sig.emit.call_args.args[0], 'tool_change')
        self.assertIn('T7', tool.ui.status_strip.set_recovery.call_args.args[0])

    def test_host_tool_change_pauses_and_resumes(self):
        tool, fake = self.start('pause')
        commands = [c for c in fake.commands() if c != '?']
        self.assertEqual(tool.stream_ended_sig.emit.call_args.args[0], 'tool_change')
        self.assertFalse([c for c in commands if 'M6' in c or c.strip() == 'M0'])
        self.assertNotIn('X30', commands)
        self.assertEqual(commands[-1], 'M5')
        self.assertEqual(commands[-2], 'G1 X20')
        self.assertEqual(tool._tool_pause.index, 6)
        self.assertEqual(tool._tool_pause.lines[tool._tool_pause.index], 'X30')
        self.assertEqual(tool._stream_result['done'], 6)
        self.assertIn('T2', tool.ui.status_strip.set_recovery.call_args.args[0])
        self.assertIsNone(tool.action_allowed('jog'))

        # the probe and a jog: the controller is in other modes, at another position
        fake.gc = '[GC:G0 G54 G17 G20 G91 G94 M5 M9 T0 F0 S0]'
        fake.mpos = (100.0, 100.0, 0.0)
        written = self.resume(tool, fake)
        at = written.index('X30')
        self.assertEqual(written[:3], ['$#', '$$', '$G'])
        steps = ['G21', 'G90', 'G0 Z5.0000', 'G0 X20.0000 Y10.0000', 'G1 Z-1.0000 F300.0000']
        positions = [written.index(step) for step in steps]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('G1', written[positions[-1] + 1:at])
        self.assertTrue(all(w not in written[:at] for w in ('G1 X20', 'G0 X10 Y10')))
        self.assertEqual(tool._stream_result['done'], 7)
        self.assertIsNone(tool._tool_pause)

    def test_resume_never_lowers_z_into_an_unknown_place(self):
        # the operator left the tool above the clearance (travel Z 5) at a tool setter: XY first, then Z
        tool, fake = self.start('pause')
        fake.gc = '[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]'
        fake.mpos = (100.0, 100.0, 40.0)
        written = self.resume(tool, fake)
        self.assertLess(written.index('G0 X20.0000 Y10.0000'), written.index('G0 Z5.0000'))
        # below the clearance: raise first, as before
        tool, fake = self.start('pause')
        fake.gc = '[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]'
        fake.mpos = (100.0, 100.0, 0.0)
        written = self.resume(tool, fake)
        self.assertLess(written.index('G0 Z5.0000'), written.index('G0 X20.0000 Y10.0000'))

    def test_incomplete_offsets_cannot_establish_clearance_from_mpos(self):
        class PartialOffsets(ToolPauseFake):
            records = None

            def _answer(self, cmd):
                if cmd == '$#' and self.records is not None:
                    self._send('[G54:0,0,0]', self.records, 'ok')
                else:
                    super()._answer(cmd)

        for record in ('[G92:0,0,0]', '[TLO:0]'):
            with self.subTest(record=record):
                fake = PartialOffsets()
                fake.records = record
                tool, fake = self.start('pause', fake=fake)
                self.assertFalse([c for c in fake.commands() if c.startswith(('G0', 'G1', 'M'))])
                self.assertIsNone(tool._tool_pause)

                tool, fake = self.start('pause', fake=PartialOffsets())
                fake.mpos = (100.0, 100.0, 10.0)
                fake.records = record
                written = self.resume(tool, fake)
                self.assertFalse([c for c in written if c.startswith(('G0', 'G1', 'X'))], written)
                self.assertIsNotNone(tool._tool_pause)

    def test_resume_raises_before_xy_with_the_new_tool_offset(self):
        tool, fake = self.start('pause', 'G49\n' + self.PROGRAM)
        fake.gc = '[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]'
        fake.tlo = 10.0
        fake.mpos = (100.0, 100.0, 10.0)  # work Z is zero with the new tool
        written = self.resume(tool, fake)
        self.assertNotIn('G49', written)
        self.assertLess(written.index('G0 Z5.0000'), written.index('G0 X20.0000 Y10.0000'))

    def test_resume_raises_in_the_restored_work_frame_before_xy(self):
        tool, fake = self.start('pause')
        fake.gc = '[GC:G0 G55 G17 G21 G90 G94 M5 M9 T0 F0 S0]'
        written = self.resume(tool, fake)
        self.assertLess(written.index('G0 Z5.0000'), written.index('G0 X20.0000 Y10.0000'))

    def test_resume_refused_when_the_live_z_cannot_be_read(self):
        tool, fake = self.start('pause')
        fake.gc = '[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]'
        # the position is in the report, but its work offset is not known
        with patch('appPlugins.ToolGcodeSender.Sender.parse_grbl_work_offset', side_effect=ValueError):
            written = self.resume(tool, fake)
        self.assertFalse([c for c in written if c.startswith(('G0', 'G1', 'X'))], written)
        self.assertIsNotNone(tool._tool_pause)

    def test_resume_rejected_by_the_profile_recheck_writes_nothing(self):
        tool, fake = self.start_with_profile()
        tool._profile_compute = MagicMock(return_value=SenderGen._ProfileOutcome(out='', refused=SimpleNamespace()))
        tool._profile_present = MagicMock(return_value=False)
        written = self.resume(tool, fake)
        self.assertEqual(written, ['$#', '$$', '$G'])
        self.assertIs(tool._profile_compute.call_args.kwargs['correct'], False)
        tool._profile_present.assert_called_once()
        self.assertIsNotNone(tool._tool_pause)
        self.assertIsNone(tool.grbl._grbl_op)

    def test_resume_of_a_machine_that_is_not_idle_sends_nothing_and_keeps_the_pause(self):
        for case in ('motion that ends after the position read', 'motion that starts before the stream worker'):
            with self.subTest(case=case):
                tool, fake = self.start('pause')
                prepare, verify = tool._prepare_tool_resume, tool._verify_live_setup
                if case.startswith('motion that ends'):
                    def prepare_in_motion(*args):
                        fake.state = 'Jog'
                        try:
                            return prepare(*args)
                        finally:
                            fake.state = 'Idle'
                    tool._prepare_tool_resume = prepare_in_motion
                else:
                    def verify_then_move(context, then):
                        fake.state = 'Jog'
                        verify(context, then)
                    tool._verify_live_setup = verify_then_move
                written = self.resume(tool, fake)
                self.assertFalse([c for c in written if c.startswith(('G0', 'G1', 'X'))], written)
                self.assertIsNotNone(tool._tool_pause)
                self.assertIsNone(tool.grbl._grbl_op)
                tool._prepare_tool_resume, tool._verify_live_setup = prepare, verify
                fake.state = 'Idle'
                self.assertIn('X30', self.resume(tool, fake))

    def test_resume_refused_by_the_final_setup_read_keeps_the_pause(self):
        tool, fake = self.start_with_profile()
        tool._stream_setup_key = 'k0'
        tool._profile_compute = MagicMock(return_value=SimpleNamespace(setup_key='k0'))
        tool._profile_present = MagicMock(return_value=True)
        tool.live_setup_changed = MagicMock(side_effect=[True, False])
        written = self.resume(tool, fake)
        self.assertNotIn('X30', written)
        self.assertFalse([c for c in written if c.startswith(('G0', 'G1', 'G21', 'G90'))], written)
        self.assertIsNotNone(tool._tool_pause)
        self.assertIsNone(tool.grbl._grbl_op)
        self.assertIsNone(tool.action_allowed('resume'))
        written = self.resume(tool, fake)
        self.assertIn('X30', written)
        self.assertIsNone(tool._tool_pause)

    def start_with_profile(self):
        import tempfile
        from appCommon.machine_profile.profile import MachineProfile, save_profile
        from tests.grbl_stream_helpers import make_stream_tool
        folder = self.enterContext(tempfile.TemporaryDirectory())
        save_profile(MachineProfile(name='Small', bed_x=100.0, bed_y=100.0), folder)
        fake = ToolPauseFake()
        fake.gc = '[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]'
        tool = make_stream_tool(fake, source=self.PROGRAM)
        tool.app.collection.get_by_name.return_value.z_move = 5.0
        tool.app.options.update({'tools_grbl_m6_policy': 'pause', 'global_machine_profile': 'Small',
                                 'global_machine_profiles_folder': folder})
        tool.grbl._grbl_report_inches = False
        tool._confirm_profile_stream = MagicMock(return_value=True)
        tool._confirm_profile_resume = MagicMock(return_value=True)
        tool.on_start()
        self.assertIsNotNone(tool._tool_pause)
        return tool, fake

    def test_resume_requires_the_original_profile_even_after_confirmation(self):
        tool, fake = self.start_with_profile()
        tool.app.options['global_machine_profile'] = 'None'
        self.assertEqual(self.resume(tool, fake), [])
        self.assertIsNotNone(tool._tool_pause)
        tool.app.options['global_machine_profile'] = 'Small'

        def change_profile(*args, **kwargs):
            tool.app.options['global_machine_profile'] = 'None'
            return True

        tool._profile_present = change_profile
        written = self.resume(tool, fake)
        self.assertEqual(tool.app.options['global_machine_profile'], 'None')
        self.assertFalse([c for c in written if c.startswith(('G0', 'G1', 'X'))], written)
        self.assertIsNotNone(tool._tool_pause)
        self.assertIsNone(tool.grbl._grbl_op)

    def test_resume_checks_the_offsets_that_the_operator_set_during_the_pause(self):
        tool, fake = self.start_with_profile()
        # G10 L2 P1 X250 of the operator: the work X moves 250 mm out of the 100 mm bed
        fake.g54 = (250.0, 0.0, 0.0)
        written = self.resume(tool, fake)
        self.assertFalse([c for c in written if c.startswith(('G0', 'G1', 'X'))], written)
        self.assertIsNotNone(tool._tool_pause)
        self.assertIsNone(tool.grbl._grbl_op)

    def test_levelled_job_resumes_only_with_its_height_map_and_frame(self):
        from tests.grbl_stream_helpers import make_levelled_stream_tool
        text = ('G21\nG90\nG94\nG00 Z2.0000\nG00 X1.0000 Y1.0000\nG01 Z-0.1000 F300.0000\nG01 X3.0000 Y1.0000\n'
                'T2 M6\nM0\nG01 X5.0000 Y2.0000\nM05\nM2\n')
        # (name, the controller or the map changes during the pause, the Resume is refused)
        for name, change, refuse in (('same', None, False), ('zero', 'zero', True), ('g54_x', (3.0, 0.0, 0.0), True),
                                     ('g54_y', (0.0, 3.0, 0.0), True), ('g54_z', (0.0, 0.0, -4.0), False)):
            with self.subTest(name):
                fake = ToolPauseFake()
                tool, target = make_levelled_stream_tool(fake, text=text)
                target.z_move = 5.0
                tool.app.options['tools_grbl_m6_policy'] = 'pause'
                tool.on_start()
                self.assertIsNotNone(tool._tool_pause, [str(c) for c in tool.app.inform.emit.call_args_list])
                if change == 'zero':
                    tool.on_grbl_zero('x')
                    self.assertFalse(tool.levelling.al_heights_valid)
                elif change is not None:
                    fake.g54 = change       # G10 L2 P1 of the operator in the console
                written = self.resume(tool, fake)
                moves = [c for c in written if c.startswith(('G0', 'G1', 'X'))]
                if refuse:
                    self.assertEqual(moves, [], written)
                    self.assertIsNotNone(tool._tool_pause)
                    self.assertIsNone(tool.grbl._grbl_op)
                    self.assertIn('height map', str(tool.app.inform.emit.call_args.args[0]))
                else:
                    self.assertTrue(moves, written)
                    self.assertIsNone(tool._tool_pause)

    def test_fixed_plate_apply_keeps_the_levelled_job_resumable(self):
        from appPlugins.ToolGcodeSender.ToolChange import PLATE_FIXED
        from tests.grbl_stream_helpers import make_levelled_stream_tool
        text = ('G21\nG90\nG94\nG00 Z2.0000\nG00 X1.0000 Y1.0000\nG01 Z-0.1000 F300.0000\nG01 X3.0000 Y1.0000\n'
                'T2 M6\nM0\nG01 X5.0000 Y2.0000\nM05\nM2\n')
        for name, later_change in (('apply', None), ('apply then new map', 'map'), ('apply then clear', 'clear')):
            with self.subTest(name):
                fake = ToolPauseFake()
                tool, target = make_levelled_stream_tool(fake, text=text)
                target.z_move = 5.0
                tool.app.options['tools_grbl_m6_policy'] = 'pause'
                tool.on_start()
                self.assertIsNotNone(tool._tool_pause, [str(c) for c in tool.app.inform.emit.call_args_list])
                tool.levelling.al_voronoi_geo_storage = {1: {'height': 0.1}}
                tool._toolchange_mode = MagicMock(return_value=PLATE_FIXED)
                tool._update_3d_height_map = MagicMock()
                self.assertTrue(tool._toolchange_reconcile_map(10.0, 12.0))
                self.assertTrue(tool.levelling.al_heights_valid)
                if later_change == 'map':
                    tool.levelling._al_on_height_map_ready(target)
                elif later_change == 'clear':
                    tool._toolchange_invalidate_map()
                written = self.resume(tool, fake)
                moves = [c for c in written if c.startswith(('G0', 'G1', 'X'))]
                if later_change is None:
                    self.assertTrue(moves, written)
                    self.assertIsNone(tool._tool_pause)
                else:
                    self.assertEqual(moves, [], written)
                    self.assertIsNotNone(tool._tool_pause)

    def test_host_tool_change_cases(self):
        spindle_on = 'G21 G90\nG0 X10 Y10\nM3 S10000\nG1 Z-1 F300\nG1 X20\nT2 M6\nM0\nX30\n'
        probe = 'G21 G90\nG0 X10 Y10\nG38.2 Z-5 F50\nG1 X20\nT2 M6\nM0\nX30\n'
        no_feed_mode = '[GC:G0 G54 G17 G21 G90 M5 M9 T0 F0 S0]'
        for name, program, fake_state, refused in (
                ('g92_at_resume', None, {}, None),
                ('spindle_on', spindle_on, {}, None),
                ('probe_line', probe, {}, 'Line 5'),
                ('no_feed_mode', None, {'gc': no_feed_mode}, 'feed mode'),
                ('g92_at_start', None, {'g92': (1.0, 0.0, 0.0)}, 'G92')):
            with self.subTest(name):
                fake = ToolPauseFake()
                for key, value in fake_state.items():
                    setattr(fake, key, value)
                tool, fake = self.start('pause', program, fake)
                if refused is not None:
                    texts = ' '.join(str(call.args[0]) for call in tool.app.inform.emit.call_args_list)
                    self.assertIn(refused.lower(), texts.lower())
                    self.assertIsNone(tool._tool_pause)
                    self.assertFalse([c for c in fake.commands() if c.startswith(('G0', 'G1', 'M'))])
                    self.assertIsNone(tool.grbl._grbl_op)
                    self.assertEqual(tool.ui.start_button.setEnabled.call_args.args[0], True)
                    continue
                if name == 'g92_at_resume':
                    fake.g92 = (5.0, 0.0, 0.0)
                    self.assertEqual(self.resume(tool, fake), ['$#'])
                    self.assertIn('Clear G92', str(tool.app.inform.emit.call_args.args[0]))
                    self.assertIsNotNone(tool._tool_pause)
                    self.assertIsNone(tool.grbl._grbl_op)
                else:
                    written = self.resume(tool, fake)
                    at = next(i for i, c in enumerate(written) if c.startswith('M3 S10000'))
                    self.assertRegex(written[at + 1], r'^G4 P3')
                    plunge = written.index('G1 Z-1.0000 F300.0000')
                    self.assertLess(at, plunge)
                    self.assertLess(plunge, written.index('X30'))

    def test_resume_restores_the_initial_a_position(self):
        class FourAxisFake(ToolPauseFake):
            def _answer(self, cmd):
                if cmd == '$#':
                    self._send('[G54:0.000,0.000,0.000,0.000]', '[G92:0.000,0.000,0.000,0.000]', '[TLO:0.000]', 'ok')
                elif cmd == '?':
                    self._send('<%s|MPos:%.3f,%.3f,%.3f,%.3f|FS:0,0>' % ((self.state,) + self.mpos))
                else:
                    super()._answer(cmd)

        from tests.grbl_stream_helpers import make_stream_tool
        for name, extra, expected in (('plain', '', 'G0 X20.0000 Y10.0000 A90.0000'),
                                      ('relative', 'G91\nG0 A10\nG90\n', 'G0 X20.0000 Y10.0000 A100.0000')):
            with self.subTest(name):
                fake = FourAxisFake()
                fake.mpos = (0.0, 0.0, 0.0, 90.0)
                tool = make_stream_tool(fake, source='G21 G90\nG0 X10 Y10\nG1 Z-1 F300\n' + extra + 'G1 X20\nT2 M6\nX30\n')
                tool.grbl._grbl_caps = {'axes': 'XYZA'}
                tool.app.collection.get_by_name.return_value.z_move = 5.0
                tool.app.options['tools_grbl_m6_policy'] = 'pause'
                tool.on_start()
                self.assertIsNotNone(tool._tool_pause, [str(c) for c in tool.app.inform.emit.call_args_list])
                fake.mpos = (100.0, 100.0, 0.0, 180.0)      # the operator jogged during the pause
                written = self.resume(tool, fake)
                self.assertIn(expected, written)

    def test_stop_or_object_change_before_a_pause_completion_retires_the_tool_change(self):
        from tests.grbl_stream_helpers import make_stream_tool
        for case in ('stop', 'object_change'):
            with self.subTest(case=case):
                fake = ToolPauseFake()
                tool = make_stream_tool(fake, source=self.PROGRAM)
                tool.app.collection.get_by_name.return_value.z_move = 5.0
                tool.app.options['tools_grbl_m6_policy'] = 'pause'
                delivered = []
                tool.stream_ended_sig.emit.side_effect = delivered.append      # the GUI completion is queued
                tool.on_start()
                self.assertEqual(delivered, ['tool_change'])
                if case == 'stop':
                    tool._hold_now()                                                # Stop, before the completion runs
                    tool._on_stream_ended(delivered[0])
                    before = len(fake.written)
                    tool._on_resume_button()
                    sent = [c for c in fake.commands()[before:] if c != '?']
                    self.assertIsNone(tool._tool_pause)
                    self.assertFalse([c for c in sent if c.startswith(('G0', 'G1', 'X'))], sent)
                else:
                    tool.levelling._invalidate_start_requests()  # another object selected, before the completion
                    before = tool.app.inform.emit.call_count
                    tool._on_stream_ended(delivered[0])
                    self.assertIsNone(tool._tool_pause)
                    # the job can not continue: the operator is told, with the line to start from (X30 is source line 7)
                    texts = [str(call.args[0]) for call in tool.app.inform.emit.call_args_list[before:]]
                    self.assertTrue([t for t in texts if 'WARNING' in t and '7' in t], texts)

    def test_resume_keeps_the_units_of_the_controller_at_the_start(self):
        # an MM object, the controller in G20: the program runs in inch; the Resume stays in inch
        fake = ToolPauseFake()
        fake.gc = '[GC:G0 G54 G17 G20 G90 G94 M5 M9 T0 F0 S0]'
        from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
        with patch.object(ToolGCodeSender, '_confirm_units', return_value=True) as confirm:
            tool, fake = self.start('pause', 'G90\nG0 Z1\nG1 X1 F10\nT2 M6\nX2\n', fake)
        # the user is asked with the units and the size of the program
        prepared = confirm.call_args.args[0]
        self.assertEqual((prepared.no_units, prepared.live_start.units), (True, 'IN'))
        self.assertIsNotNone(tool._tool_pause, [str(c) for c in tool.app.inform.emit.call_args_list])
        written = self.resume(tool, fake)
        self.assertIn('G20', written)
        self.assertNotIn('G21', written)
        self.assertIn('G0 X1.0000 Y0.0000', written)
        self.assertIn('X2', written)

    def test_the_elapsed_time_of_a_job_goes_on_across_the_tool_change_pause(self):
        tool, fake = self.start('pause')
        self.assertIsNotNone(tool._tool_pause)
        tool._stream_clock = MagicMock(elapsed=lambda: 60000)      # one minute since the Start, the pause included
        self.assertEqual(tool._elapsed_text(), '00:01:00')
        self.resume(tool, fake)
        self.assertEqual(tool._elapsed_text(), '00:01:00')
        self.assertTrue(any('00:01:00' in str(c) for c in tool.app.inform.emit.call_args_list))

    def test_live_f0_needs_a_feed_only_where_the_re_entry_has_a_feed_move(self):
        program = 'G21 G90\nG0 Z%s\nT2 M6\nG0 X10 Y10\nG1 Z-1 F300\nX20\n'
        for name, z, starts in (('travel z', 5, True), ('plunge needed', 0, False)):
            with self.subTest(name):
                fake = ToolPauseFake()
                fake.gc = '[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]'
                fake.mpos = (0.0, 0.0, float(z))
                tool, fake = self.start('pause', program % z, fake)
                if starts:
                    self.assertIsNotNone(tool._tool_pause, [str(c) for c in tool.app.inform.emit.call_args_list])
                    written = self.resume(tool, fake)
                    self.assertFalse([c for c in written if 'F0' in c.split()])
                    self.assertIn('G1 Z-1 F300', written)
                else:
                    self.assertIsNone(tool._tool_pause)
                    self.assertIn('A positive feed rate is needed', str(tool.app.inform.emit.call_args_list))

    def test_m6_number_forms_follow_the_policy(self):
        for policy, expected in (('skip', ['T2', 'M0']), ('send', ['T2 M6', 'M0'])):
            with self.subTest(policy=policy):
                tool, fake = self.start(policy)
                commands = [c for c in fake.commands() if c != '?']
                at = commands.index(expected[0])
                self.assertEqual(commands[at:at + 2], expected)
                self.assertIsNone(tool._tool_pause)
        for word in ('M6.0', 'M06.0', 'm6.0', 'M06'):
            program = 'G21 G90\nG0 X10 Y10\nG1 Z-1 F300\nG1 X20\nT2 %s\nX30\n' % word
            with self.subTest(word=word, policy='pause'):
                tool, fake = self.start('pause', program)
                commands = [c for c in fake.commands() if c != '?']
                self.assertFalse([c for c in commands if 'M6' in c.upper() or 'M06' in c.upper()])
                self.assertIsNotNone(tool._tool_pause)
            with self.subTest(word=word, policy='skip'):
                tool, fake = self.start('skip', program)
                commands = [c for c in fake.commands() if c != '?']
                self.assertFalse([c for c in commands if 'M6' in c.upper() or 'M06' in c.upper()])
                self.assertIn('T2', commands)
                self.assertIsNone(tool._tool_pause)
        # M60 and M61 are other codes
        from appPlugins.Common.grbl.grbl_client import is_tool_change_line
        for word in ('M60', 'M61', 'M6.1', 'M16'):
            self.assertFalse(is_tool_change_line('G1 X1 %s' % word))
        for word in ('M6', 'M06', 'M6.0', 'M06.0', 'm6.0'):
            self.assertTrue(is_tool_change_line('G1 X1 %s' % word))


class TestRefusedToolResume(unittest.TestCase):
    def test_resume_needs_consistent_modes_and_current_tool_commands(self):
        from appPlugins.ToolGcodeSender import Sender as sender_module
        fake = FakeGrbl()
        tool = make_stream_tool(fake)
        op = SimpleNamespace(name='stream', cancel=MagicMock(), failed=False)
        op.cancel.is_set.return_value = False
        tool.grbl._grbl_op = op
        tool.grbl._grbl_tool_change_pending = True
        tool.grbl._grbl_recovery = None
        tool.grbl._grbl_report_inches = False
        tool._tool_resume = {'version': 0, 'text': '', 'numbers': [], 'setup': SimpleNamespace(dialect=None, axes=None)}
        tool._action_ok = MagicMock(return_value=True)
        tool._hold_decelerating = MagicMock(return_value=False)
        tool._machine_situation = MagicMock(return_value='tool')
        result = SimpleNamespace(status=sender_module.CheckStatus.PARTIAL, violations=[])

        def resume(modes):
            c = SimpleNamespace(op=op, generation=tool.grbl._grbl_safety_generation,
                                version=tool._tool_resume['version'],
                                tool_reports=('[GC:G0 G54 G21 %s]' % modes, '[G54:0,0,0]', '<Tool|MPos:0,0,0>'))
            tool._tool_resume['version'] += 2  # $G and $#
            tool._on_tool_reports_read(c)

        def accept_after_tool_command(note):
            tool._tool_resume['version'] += 1
            return True

        def approve(note):
            profile.return_value = None if bed is None else SimpleNamespace(name='p', bed_x=bed)
            error.return_value = problem
            return True

        with patch.object(sender_module, 'active_profile_of') as profile, \
                patch.object(sender_module, 'active_profile_problem', return_value=None) as error, \
                patch.object(sender_module, 'setup_from_controller'), \
                patch.object(sender_module.dataclasses, 'replace'), \
                patch.object(sender_module, 'prepare_output', return_value=('', result)), \
                patch.object(sender_module, 'report_gate'):
            profile.return_value = SimpleNamespace(name='p', bed_x=200)
            tool._confirm_profile_resume = MagicMock(return_value=True)
            resume('G90 G91')
            self.assertNotIn(b'~', fake.written)
            tool._confirm_profile_resume.assert_not_called()
            tool._confirm_profile_resume.side_effect = accept_after_tool_command
            resume('G90')
            self.assertNotIn(b'~', fake.written)
            tool._confirm_profile_resume.side_effect = approve
            for bed, problem in ((100, None), (None, None), (200, 'broken'), (200, None)):
                with self.subTest(bed=bed, problem=problem):
                    profile.return_value = SimpleNamespace(name='p', bed_x=200)
                    error.return_value = None
                    starts = fake.written.count(b'~')
                    resume('G90')
                    self.assertEqual(fake.written.count(b'~') - starts, int(bed == 200 and not problem))

    def test_a_refused_resume_stays_refused_after_a_status_report(self):
        from appPlugins.ToolGcodeSender import Sender as sender_module
        tool = make_stream_tool(FakeGrbl())
        tool.grbl._grbl_tool_change_pending = True
        tool.grbl._grbl_recovery = None
        tool._tool_resume = {'version': 1, 'text': '', 'numbers': [], 'setup': SimpleNamespace(dialect=None, axes=None)}
        tool.grbl._grbl_report_inches = False

        def read(_cmd):
            tool._tool_resume['version'] += 1       # a tool command that was only a read
            return '[GC:G0 G54 G21]\n[G54:0,0,0]\n<Idle|MPos:0,0,0>'

        tool._read_tool_report = read
        profile = SimpleNamespace(name='p')
        violation = SimpleNamespace(severity='reject', line=1, kind=SimpleNamespace(value='k'), message='m')
        result = SimpleNamespace(violations=[violation], status=None)
        with patch.object(sender_module, 'active_profile_of', return_value=profile), \
                patch.object(sender_module, 'parse_grbl_status_report', return_value={'state': 'Idle'}), \
                patch.object(sender_module, 'parse_grbl_modal', return_value={
                    'units': 'mm', 'wcs': 'G54', 'distance_mode': 'G90', 'motion_mode': 'G0', 'plane': 'G17',
                    'arc_mode': 'G91.1', 'feed_mode': 'G94'}), \
                patch.object(sender_module, 'parse_grbl_offsets', return_value={}), \
                patch.object(sender_module, 'setup_from_controller', return_value=SimpleNamespace()), \
                patch.object(sender_module.dataclasses, 'replace', return_value=SimpleNamespace()), \
                patch.object(sender_module, 'prepare_output', return_value=('', result)), \
                patch.object(sender_module, 'has_reject', return_value=True), \
                patch.object(sender_module, 'report_gate'), \
                patch.object(tool, '_report_machine_position', return_value=(0, 0, 0)):
            self.assertFalse(tool._tool_change_recheck())
        tool.ui.hold_button.setDisabled.reset_mock()
        tool._on_status_report({'state': 'Tool'})
        tool.ui.hold_button.setDisabled.assert_not_called()


class OffsetBench(FakeGrbl):
    """A GRBL with G54 and G55 and a tool of a given length. Tool tip Z = spindle Z - length (mm)."""
    SURFACE = -60.0     # tool tip on the board surface, machine Z
    THICK = 1.5         # removable plate

    def __init__(self, job_wcs):
        super().__init__()
        self.length = 30.0
        self.pos = [0.0, 0.0, 0.0]
        self.offsets = {'G54': -5.0, 'G55': -20.0, job_wcs: self.SURFACE + self.length}
        self.active = 'G54'

    def _answer(self, cmd):
        words = dict(re.findall(r'([A-Z])(-?\d+\.?\d*)', cmd))
        if cmd == '?':
            self._send('<Idle|MPos:%.3f,%.3f,%.3f|FS:0,0|WCO:0,0,%.3f>' %
                       (tuple(self.pos) + (self.offsets[self.active],)))
        elif cmd == '$G':
            self._send('[GC:G0 %s G17 G21 G90 G94 M5 M9 T0 F0 S0]' % self.active, 'ok')
        elif cmd == '$#':
            self._send(*(['[%s:0,0,%.3f]' % item for item in self.offsets.items()] +
                         ['[G92:0,0,0]', '[TLO:0]', 'ok']))
        elif cmd.startswith('$') or cmd in ('!', '~', '\x18', ''):
            super()._answer(cmd)
        elif cmd.startswith('G10'):
            z = float(words['Z'])
            self.offsets['G%d' % (53 + int(words['P']))] = self.pos[2] - z if words['L'] == '20' else z
            self._send('ok')
        elif cmd.startswith('G38.2'):
            self.pos[2] = self.SURFACE + self.THICK + self.length
            self._send('[PRB:%.3f,%.3f,%.3f:1]' % tuple(self.pos), 'ok')
        else:
            found = re.search(r'G5[45]', cmd)
            if found:
                self.active = found.group()
            if 'Z' in words and words.get('G') != '4':
                self.pos[2] = float(words['Z']) + self.offsets[self.active]
            self._send('ok')


@pytest.mark.parametrize('action', ['measure', 'apply', 'zero', 'dro'])
@pytest.mark.parametrize('job_wcs, other', [('G54', 'G55'), ('G55', 'G54')])
def test_tool_pause_sets_work_z_only_in_the_offset_of_the_job(action, job_wcs, other):
    """Resume restores the offset of the job: a Z written to another one leaves the Z of the old tool."""
    fake = OffsetBench(job_wcs)
    program = 'G21 G90 %s\nG0 Z5\nG0 X0 Y0\nG1 Z-1 F100\nG0 Z5\nT2 M6\nG0 X10\nG1 Z-1\nM30\n' % job_wcs
    tool = make_stream_tool(fake, source=program)
    tool.app.app_units = tool.units = 'MM'
    tool.app.options = options(PLATE_REMOVABLE if action in ('measure', 'apply') else PLATE_NONE,
                               tools_grbl_status_ms=20, tools_grbl_m6_policy='pause',
                               tools_grbl_toolchange_thickness=OffsetBench.THICK)
    tool.app.collection.get_by_name.return_value.z_move = 5.0
    tool._ecut_settings_capable = lambda port: False
    tool.toolchange = ToolChangeMeasurement()
    tool._toolchange_session_id, tool._toolchange_request_id = 1, 0
    tool._toolchange_busy, tool._toolchange_action = False, None
    tool.ui.toolchange_widget = MagicMock()
    tool.toolchange_result_sig = MagicMock()
    tool.toolchange_result_sig.emit.side_effect = tool._on_toolchange_result
    tool.on_start()
    assert tool._tool_pause is not None, tool.app.inform.emit.call_args_list
    fake.length = 37.0
    fake.pos[2] = -2.0 if action in ('measure', 'apply') else fake.SURFACE + fake.length

    def set_z():
        if action == 'zero':
            tool.on_grbl_zero('z')
        elif action == 'dro':
            tool.set_work_position({'Z': 0.0})
        else:
            if action == 'measure':
                tool.on_toolchange_measure()
            tool.on_toolchange_apply()

    if action == 'apply':
        tool.on_toolchange_measure()
    fake.active = other      # typed in the console; the Sender has not read it
    before, offsets = len(fake.written), dict(fake.offsets)
    set_z()
    assert not [c for c in fake.commands()[before:] if c.startswith(('G10', 'G38', 'G0', 'G1 '))]
    assert fake.offsets == offsets
    told = [str(call) for call in tool.app.inform.emit.call_args_list + tool.ui.toolchange_widget.mock_calls]
    assert any(job_wcs in text and other in text for text in told), told

    fake.active = job_wcs
    set_z()
    if action in ('measure', 'apply'):
        tool.on_toolchange_acknowledge()
    tool._on_resume_button()
    assert tool._tool_pause is None
    assert fake.pos[2] - fake.length - fake.SURFACE == pytest.approx(-1.0)


def pause_bench(program, job_wcs='G54', mode=PLATE_NONE, action_tool=True):
    """A job of OffsetBench paused at its M6, with a tool 7 mm longer put in."""
    fake = OffsetBench(job_wcs)
    tool = make_stream_tool(fake, source=program)
    tool.app.app_units = tool.units = 'MM'
    tool.app.options = options(mode, tools_grbl_status_ms=20, tools_grbl_m6_policy='pause',
                               tools_grbl_toolchange_thickness=OffsetBench.THICK)
    tool.app.collection.get_by_name.return_value.z_move = 5.0
    tool._ecut_settings_capable = lambda port: False
    tool.toolchange = ToolChangeMeasurement()
    tool._toolchange_session_id, tool._toolchange_request_id = 1, 0
    tool._toolchange_busy, tool._toolchange_action = False, None
    tool.ui.toolchange_widget = MagicMock()
    tool.toolchange_result_sig = MagicMock()
    tool.toolchange_result_sig.emit.side_effect = tool._on_toolchange_result
    tool.on_start()
    assert tool._tool_pause is not None, tool.app.inform.emit.call_args_list
    fake.length = 37.0
    fake.pos[2] = -2.0 if mode == PLATE_REMOVABLE else fake.SURFACE + fake.length
    return tool, fake


def told(tool):
    return [str(call) for call in tool.app.inform.emit.call_args_list + tool.ui.toolchange_widget.mock_calls]


@pytest.mark.parametrize('action', ['zero', 'dro', 'measure'])
def test_tool_pause_z_in_an_offset_that_the_rest_of_the_job_selects(action):
    """The job goes on in G54 and then selects G55: G55 needs the new Z too. A plate sets 1 Z, so it stays refused."""
    program = 'G21 G90 G54\nG0 Z5\nG0 X0 Y0\nG1 Z-1 F100\nG0 Z5\nT2 M6\nG1 Z-1\nG0 Z5\nG55\nG1 Z-1\nM30\n'
    tool, fake = pause_bench(program, mode=PLATE_REMOVABLE if action == 'measure' else PLATE_NONE)
    fake.active, before = 'G55', len(fake.written)
    if action == 'zero':
        tool.on_grbl_zero('z')
    elif action == 'dro':
        tool.set_work_position({'Z': 0.0})
    else:
        tool.on_toolchange_measure()
    written = [c for c in fake.commands()[before:] if c.startswith(('G10', 'G38'))]
    if action == 'measure':
        assert written == []
    else:
        assert written == ['G10 L20 P2 Z0']
        assert any('G55' in text and 'G54' in text and 'WARNING' in text for text in told(tool)), told(tool)


@pytest.mark.parametrize('case', ['unknown_offset', 'error_reply', 'sent', 'lost_reply'])
def test_a_refused_zero_keeps_the_height_map_the_plate_reference_and_the_session(case):
    replies = {'$G': ['[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]', 'ok']}
    if case == 'unknown_offset':
        replies['$G'] = ['error:9']
    elif case == 'error_reply':
        replies['G10'] = ['error:9']
    fake = FakeGrbl(replies=replies)
    tool, target = make_levelled_stream_tool(fake)
    tool.app.options = options(PLATE_FIXED, tools_grbl_status_ms=20)
    tool.toolchange = ToolChangeMeasurement()
    tool.toolchange.reference = {'x': 0.0}
    tool._toolchange_session_id, tool._toolchange_request_id = 1, 0
    tool._toolchange_busy, tool._toolchange_action = False, None
    tool.ui.toolchange_widget = MagicMock()
    if case == 'lost_reply':
        write = fake.write

        def lose(data):
            if data.startswith(b'G10'):
                raise serial.SerialException('gone')
            write(data)

        fake.write = lose
    tool.set_work_position({'Z': 0.0})
    dropped = case in ('sent', 'lost_reply')
    assert tool.levelling.al_heights_valid is not dropped
    assert (tool.toolchange.reference is None) is dropped
    if not dropped:
        assert tool._toolchange_session_id == 1


def test_a_refused_apply_keeps_the_measurement():
    program = 'G21 G90 G54\nG0 Z5\nG0 X0 Y0\nG1 Z-1 F100\nG0 Z5\nT2 M6\nG1 Z-1\nM30\n'
    tool, fake = pause_bench(program, mode=PLATE_REMOVABLE)
    tool.on_toolchange_measure()
    query = tool.grbl._grbl_query_status
    tool.grbl._grbl_query_status = lambda op: '<Hold:0|MPos:0,0,0|FS:0,0>'
    before = len(fake.written)
    tool.on_toolchange_apply()
    assert not [c for c in fake.commands()[before:] if c.startswith('G10')]
    tool.grbl._grbl_query_status = query
    tool.on_toolchange_apply()
    assert [c for c in fake.commands()[before:] if c.startswith('G10 L2 P1')]


def map_height(x, y):
    """The bilinear height of make_storage() in mm."""
    ix, iy = int(x >= 5), int(y >= 5)
    u, v = x / 5.0 - ix, y / 5.0 - iy

    def h(i, j):
        return 0.05 * i + 0.1 * j + (0.05 if i == j == 1 else 0.0)

    return ((h(ix, iy) * (1 - u) + h(ix + 1, iy) * u) * (1 - v) +
            (h(ix, iy + 1) * (1 - u) + h(ix + 1, iy + 1) * u) * v)


@pytest.mark.parametrize('route', ['button', 'dro', 'error_reply', 'no_offsets_after'])
def test_z_zero_at_the_tool_pause_of_a_levelled_job(route):
    """A new tool needs a new Z zero; the shape of the board stays. Without proof of the offset the map is retired."""
    text = ('G21\nG90\nG94\nG00 Z2.0000\nG00 X1.0000 Y1.0000\nG01 Z-0.1000 F300.0000\nG01 X3.0000 Y1.0000\n'
            'G00 Z2.0000\nT2 M6\nM0\nG00 X5.0000 Y2.0000\nG01 Z-0.1000\nG01 X7.0000 Y4.0000\n'
            'G01 X9.0000 Y6.0000\nM05\nM2\n')
    fake = OffsetBench('G54')
    tool, target = make_levelled_stream_tool(fake, text=text, frame=('G54', (0.0, 0.0, -30.0), False))
    target.z_move = 5.0
    tool.grbl._grbl_report_inches = False
    tool.app.options['tools_grbl_m6_policy'] = 'pause'
    tool.ui.toolchange_widget = MagicMock()
    tool.on_start()
    assert tool._tool_pause is not None, told(tool)
    fake.length = 37.0
    fake.pos[2] = fake.SURFACE + fake.length      # touch off at X0 Y0, where the map is 0
    answer = fake._answer
    if route == 'error_reply':
        fake._answer = lambda cmd: fake._send('error:9') if cmd.startswith('G10') else answer(cmd)
    elif route == 'no_offsets_after':
        fake._answer = lambda cmd: (fake._send('error:9') if cmd == '$#' and any(
            c.startswith('G10') for c in fake.commands()) else answer(cmd))
    if route == 'dro':
        tool.set_work_position({'Z': 0.0})
    else:
        tool.on_grbl_zero('z')
    fake._answer = answer
    if route in ('error_reply', 'no_offsets_after'):
        assert tool.levelling.al_heights_valid is (route == 'error_reply')
        return
    assert any('WARNING' in line and 'height map' in line for line in told(tool)), told(tool)
    before = len(fake.written)
    tool._on_resume_button()
    assert tool._tool_pause is None, told(tool)
    position, cuts = {}, {}
    for line in fake.commands()[before:]:
        words = {k: float(v) for k, v in re.findall(r'([XYZ])(-?\d+\.?\d*)', line)}
        position.update(words)
        if line.startswith(('G01', 'G1')) and {'X', 'Y'} & set(words):
            x, y = position['X'], position['Y']
            tip = position['Z'] + fake.offsets['G54'] - fake.length - fake.SURFACE
            cuts[(x, y)] = tip - map_height(x, y)
    assert {(7.0, 4.0), (9.0, 6.0)} <= set(cuts), fake.commands()[before:]
    assert all(depth == pytest.approx(-0.1, abs=1e-3) for depth in cuts.values()), cuts
    z_down = [line for line in fake.commands()[before:] if line.startswith(('G01 Z', 'G1 Z'))]
    plunge = float(re.search(r'Z(-?[\d.]+)', z_down[-1]).group(1))
    assert plunge + fake.offsets['G54'] - fake.length - fake.SURFACE - map_height(5, 2) == pytest.approx(-0.1, abs=1e-3)


@pytest.mark.parametrize('case, at, typed, accepted', [
    ('zero', (10, 0), None, False),
    ('all', (10, 0), None, False),
    ('dro 0', (10, 0), 0.0, False),
    ('outside the map', (20, 0), None, False),
    ('no position', (0, 0), None, False),
    ('dro h', (10, 0), 0.1, True),
    ('dro other', (10, 0), 0.5, True),
])
def test_z_zero_where_the_height_map_of_a_levelled_job_is_not_zero(case, at, typed, accepted):
    """The levelled cuts are Z + h(x, y) - reference: a Zero where that is not 0 moves every cut by it."""
    text = ('G21\nG90\nG94\nG00 Z2.0000\nG00 X1.0000 Y1.0000\nG01 Z-0.1000 F300.0000\n'
            'G01 X3.0000 Y1.0000\nG00 Z2.0000\nT2 M6\nM0\nG00 X5.0000 Y2.0000\nG01 Z-0.1000\n'
            'G01 X7.0000 Y4.0000\nG01 X9.0000 Y6.0000\nM05\nM2\n')
    fake = OffsetBench('G54')
    tool, target = make_levelled_stream_tool(fake, text=text, frame=('G54', (0.0, 0.0, -30.0), False))
    target.z_move = 5.0
    tool.grbl._grbl_report_inches = False
    tool.app.options['tools_grbl_m6_policy'] = 'pause'
    tool.ui.toolchange_widget = MagicMock()
    tool.on_start()
    assert tool._tool_pause is not None, told(tool)
    fake.length = 37.0
    height = map_height(*at) if at[0] <= 10 else 0.0
    fake.pos = [float(at[0]), float(at[1]), fake.SURFACE + fake.length + height]     # the tool touches the board
    if case == 'no position':
        answer = fake._answer
        fake._answer = lambda cmd: fake._send('<Idle|FS:0,0>') if cmd == '?' else answer(cmd)
    offset, before = fake.offsets['G54'], len(fake.written)
    tool.app.inform.emit.reset_mock()
    if typed is not None:
        tool.set_work_position({'Z': typed})
    else:
        tool.on_grbl_zero('all' if case == 'all' else 'z')
    errors = [line for line in told(tool) if 'ERROR' in line]
    if not accepted:
        assert not any(c.startswith('G10') for c in fake.commands()[before:]) and fake.offsets['G54'] == offset
        assert tool.levelling.al_heights_valid and tool._tool_pause is not None
        wanted = {'outside the map': 'outside', 'no position': 'not known'}.get(case, '0.1000')
        assert any(wanted in line for line in errors), told(tool)
        return
    assert not errors and tool.levelling.al_heights_valid, told(tool)
    assert any('0.1000' in line for line in told(tool)) is (case == 'dro other'), told(tool)
    before = len(fake.written)
    tool._on_resume_button()
    position, cuts = {}, {}
    for line in fake.commands()[before:]:
        words = {k: float(v) for k, v in re.findall(r'([XYZ])(-?\d+\.?\d*)', line)}
        position.update(words)
        if line.startswith(('G01', 'G1')) and {'X', 'Y'} & set(words):
            x, y = position['X'], position['Y']
            tip = position['Z'] + fake.offsets['G54'] - fake.length - fake.SURFACE
            cuts[(x, y)] = tip - map_height(x, y)
    # the plunge at (5, 2) and 2 cuts
    plunge = [line for line in fake.commands()[before:] if line.startswith(('G01 Z', 'G1 Z'))][-1]
    cuts[(5.0, 2.0)] = (float(re.search(r'Z(-?[\d.]+)', plunge).group(1)) + fake.offsets['G54'] - fake.length -
                        fake.SURFACE - map_height(5, 2))
    assert {(7.0, 4.0), (9.0, 6.0)} <= set(cuts), fake.commands()[before:]
    wrong = 0.1 - (typed or 0.0) if at == (10, 0) else 0.0       # the typed value moves all cuts
    assert all(depth == pytest.approx(-0.1 + wrong, abs=1e-3) for depth in cuts.values()), cuts


@pytest.mark.parametrize('case', ['same map', 'high touch', 'new map', 'new frame'])
def test_the_next_tool_pause_after_a_kept_height_map(case):
    """The map that a Zero keeps is the map of the rest of the job: the next M6 checks Z and resumes with it."""
    text = ('G21\nG90\nG94\nG00 Z2.0000\nG00 X1.0000 Y1.0000\nG01 Z-0.1000 F300.0000\nG01 X3.0000 Y1.0000\n'
            'G00 Z2.0000\nT2 M6\nM0\nG00 X5.0000 Y2.0000\nG01 Z-0.1000\nG00 Z2.0000\nT3 M6\nM0\n'
            'G00 X7.0000 Y4.0000\nG01 Z-0.1000\nM05\nM2\n')
    fake = OffsetBench('G54')
    tool, target = make_levelled_stream_tool(fake, text=text, frame=('G54', (0.0, 0.0, -30.0), False))
    target.z_move = 5.0
    tool.grbl._grbl_report_inches = False
    tool.app.options['tools_grbl_m6_policy'] = 'pause'
    tool.ui.toolchange_widget = MagicMock()
    tool.on_start()
    fake.length = 37.0
    fake.pos = [0.0, 0.0, fake.SURFACE + fake.length]
    tool.on_grbl_zero('z')
    tool._on_resume_button()
    pause = tool._tool_pause
    assert pause is not None and pause.index > 10, told(tool)
    fake.length = 25.0
    if case == 'high touch':
        fake.pos = [10.0, 0.0, fake.SURFACE + fake.length + 0.1]
        offset = fake.offsets['G54']
        tool.on_grbl_zero('z')
        assert fake.offsets['G54'] == offset and any('ERROR' in t and '0.1000' in t for t in told(tool)), told(tool)
    elif case == 'new map':
        tool.levelling._al_on_height_map_ready(target)
    elif case == 'new frame':
        tool.levelling._al_map_frame = ('G54', (1.0, 0.0, -23.0), False)
    if case in ('new map', 'new frame'):
        before = len(fake.written)
        tool._on_resume_button()
        assert tool._tool_pause is pause
        assert not [c for c in fake.commands()[before:] if c.startswith('G')]
        return
    fake.pos = [0.0, 0.0, fake.SURFACE + fake.length]
    tool.on_grbl_zero('z')
    before = len(fake.written)
    tool._on_resume_button()
    assert tool._tool_pause is None, told(tool)
    plunge = [c for c in fake.commands()[before:] if c.startswith(('G01 Z', 'G1 Z'))][-1]
    tip = float(re.search(r'Z(-?[\d.]+)', plunge).group(1)) + fake.offsets['G54'] - fake.length - fake.SURFACE
    assert tip - map_height(7, 4) == pytest.approx(-0.1, abs=1e-3)


def test_resume_after_a_refused_measure_asks_for_the_plate_without_a_false_claim():
    program = 'G21 G90 G54\nG0 Z5\nG0 X0 Y0\nG1 Z-1 F100\nG0 Z5\nT2 M6\nG1 Z-1\nM30\n'
    tool, fake = pause_bench(program, mode=PLATE_REMOVABLE)
    tool.grbl._grbl_query_status = MagicMock(return_value='<Idle|MPos:0,0,0|FS:0,0|Pn:P>')
    tool.on_toolchange_measure()
    tool._machine_question = MagicMock(return_value=False)
    tool._on_resume_button()
    question = tool._machine_question.call_args.args[1]
    assert 'plate' in question and 'was measured' not in question, question
    assert tool._tool_pause is not None


if __name__ == '__main__':
    unittest.main()
