#!/usr/bin/env python
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import unittest

from appPlugins.Common.grbl.grbl_protocol import (
    decode_grbl_accessory, decode_grbl_pins, grbl_capabilities, grbl_io_signals, parse_grbl_active_wcs, parse_grbl_identity, parse_grbl_offsets,
    parse_grbl_status_report, parse_grbl_work_offset, scale_position, single_axis_homing_axes, work_position)


class TestSingleAxisHoming(unittest.TestCase):
    def test_rules(self):
        hal = {'grblhal': True, 'axes': 'XYZA'}
        legacy_flags = {'opt_flags': 'VNH'}
        self.assertEqual(single_axis_homing_axes({22: 3.0}, {}, hal), 'XYZA')
        self.assertEqual(single_axis_homing_axes({22: '3'}, {}, hal), 'XYZA')
        self.assertEqual(single_axis_homing_axes({22: 1.0}, {}, hal), '')
        self.assertEqual(single_axis_homing_axes({22: 259.0}, {}, hal), '')
        self.assertEqual(single_axis_homing_axes({22: 1.0}, legacy_flags, {'grblhal': False, 'axes': None}), 'XYZ')
        self.assertEqual(single_axis_homing_axes({22: 1.0}, {'opt_flags': 'VN'}, {'grblhal': False}), '')
        self.assertEqual(single_axis_homing_axes({22: 0.0}, legacy_flags, {'grblhal': False}), '')
        self.assertEqual(single_axis_homing_axes({}, legacy_flags, {'grblhal': False}), '')
        self.assertEqual(single_axis_homing_axes(None, None, None), '')


class TestCodeText(unittest.TestCase):
    def test_code_text(self):
        from appPlugins.Common.grbl.grbl_messages import code_text
        for reply, number in (('error:20', '20'), ('ALARM:1', '1'), ('error:46', '46'), ('ALARM:22', '22')):
            text = code_text(reply)
            self.assertIn(number, text)
            self.assertGreater(len(text), len(reply) + 3)
        self.assertEqual(code_text('error:999'), 'error:999')
        self.assertEqual(code_text('ok'), 'ok')
        self.assertEqual(code_text('ALARM:abc'), 'ALARM:abc')
        self.assertIn('Homing fail', code_text('ALARM:10'))
        self.assertIn('EStop', code_text('ALARM:10', grblhal=True))
        self.assertNotIn('EStop', code_text('ALARM:10'))
        self.assertEqual(code_text('error:20', grblhal=True), code_text('error:20'))

    def test_setting_text_of_the_a_axis_and_the_names_of_grblhal_settings(self):
        from appPlugins.Common.grbl.grbl_messages import setting_text
        # Rotary settings must display degree-based units, not linear units.
        for number, expected_units in ((103, 'step/deg'), (113, 'deg/min'), (123, 'deg/sec^2'),
                                       (133, 'degrees'), (163, 'degrees')):
            with self.subTest(number=number):
                description, units = setting_text(number)
                self.assertTrue(description.strip())
                self.assertEqual(units, expected_units)
        for number in (173, 43, 65, 60, 9):
            with self.subTest(number=number):
                self.assertTrue(setting_text(number)[0].strip())


class TestParseModal(unittest.TestCase):
    def test_modal_words_of_the_gc_report(self):
        from appPlugins.Common.grbl.grbl_protocol import parse_grbl_modal
        modal = parse_grbl_modal('[GC:G1 G55 G18 G20 G91 G93 M5 M9 T0 F0 S0]')
        self.assertEqual(modal, {'distance_mode': 'G91', 'motion_mode': 'G1', 'plane': 'G18', 'feed_mode': 'G93',
                                 'arc_mode': None, 'units': 'inch', 'wcs': 'G55', 'spindle': 5, 'coolant': (),
                                 'feed': 0.0, 'speed': 0.0})
        modal = parse_grbl_modal('[GC:G0 G54 G17 G21 G90 G91.1 G94 M5]')
        self.assertEqual((modal['motion_mode'], modal['units'], modal['arc_mode'], modal['feed_mode']),
                         ('G0', 'mm', 'G91.1', 'G94'))
        self.assertEqual((modal['feed'], modal['speed'], modal['coolant']), (None, None, None))
        modal = parse_grbl_modal('[GC:G1 G54 G17 G21 G90 G94 M4 M7 M8 T1 F300.5 S12000]')
        self.assertEqual((modal['spindle'], modal['coolant'], modal['feed'], modal['speed']),
                         (4, (7, 8), 300.5, 12000.0))
        self.assertEqual(set(parse_grbl_modal('').values()), {None})


class TestStatusReport(unittest.TestCase):
    def test_ambiguous_status_cannot_confirm_a_safe_position_or_clear_probe(self):
        from appPlugins.Common.grbl.grbl_protocol import parse_grbl_status_state, parse_grbl_ownership_claim
        for fields in ('MPos:0,0,-5|WPos:0,0,15|WCO:0,0,0',
                       'MPos:0,0,-5|MPos:0,0,15|WCO:0,0,0',
                       'MPos:0,0,-5|WCO:0,0,0|WCO:0,0,-20',
                       'Pn:P|Pn:X', 'Pn:X|Pn:P', 'FS:100,1000|FS:0,0', 'F:100|F:0',
                       'FS:100,1000|F:0', 'Ov:100,100,100|Ov:0,0,0', 'Bf:15,127|Bf:0,0',
                       'Ln:1|Ln:2', 'T:1|T:2'):
            with self.subTest(fields=fields):
                self.assertIsNone(parse_grbl_status_report('<Idle|%s>' % fields))
                alarm = '<Alarm:1|%s|MPG:1>' % fields
                self.assertEqual(parse_grbl_status_state(alarm), 'Alarm')
                self.assertEqual(parse_grbl_ownership_claim(alarm), {'mpg': True})
        for fields in ('MPos:0,0,10|WCO:0,0,-5', 'WPos:0,0,15', 'Pn:P',
                       'MPos:0.000,0.000,10.000|WPos:0.000,0.000,15.001|WCO:0.000,0.000,-5.000',
                       'MPos:0.0000,0.0000,0.5000|WPos:0.0000,0.0000,0.5001|WCO:0.0000,0.0000,0.0000',
                       'MPos: 0.000, 0.000, 10.000 |WPos: 0.000, 0.000, 15.001 |WCO: 0.000, 0.000, -5.000 '):
            with self.subTest(fields=fields):
                self.assertIsNotNone(parse_grbl_status_report('<Idle|%s>' % fields))
        for state in ('Check0', 'Check,Idle', 'Check:0', 'Check:'):
            with self.subTest(state=state):
                self.assertIsNone(parse_grbl_status_state('<%s|MPos:0,0,0>' % state))
                self.assertIsNone(parse_grbl_status_report('<%s|MPos:0,0,0>' % state))
        # 2 reports with lost bytes between them confirm no state
        self.assertIsNone(parse_grbl_status_state('<Idle|MPos:0,0<Run|MPos:1,0,0>'))
        for state in ('Check', 'Hold:0', 'Door:3', 'Tool', 'Home'):
            self.assertIsNotNone(parse_grbl_status_report('<%s|MPos:0,0,0>' % state))

    def test_work_position_from_wco(self):
        self.assertEqual(work_position({'mpos': (10.0, 10.0, 0.0)}, last_wco=(1.0, 2.0, 3.0)),
                         (9.0, 8.0, -3.0))
        with self.subTest(case='unknown_position'):
            self.assertIsNone(work_position({'mpos': (1, 2, 3)}))

    def test_actual_spindle_alarm_substate_and_extra_axes(self):
        with self.subTest(case='run_mpos_fs_ov'):
            rep = parse_grbl_status_report(
                '<Run|MPos:1.000,2.000,-0.500|FS:500,10000|Ov:100,100,100|WCO:0.000,0.000,0.000>')
            self.assertEqual(rep['state'], 'Run')
            self.assertEqual(rep['mpos'], (1.0, 2.0, -0.5))
            self.assertEqual(rep['feed'], 500.0)
            self.assertEqual(rep['spindle'], 10000.0)
            self.assertEqual(rep['ov'], (100, 100, 100))
        with self.subTest(case='idle_wpos'):
            rep = parse_grbl_status_report('<Idle|WPos:0.000,0.000,0.000|FS:0,0>')
            self.assertEqual(rep['state'], 'Idle')
            self.assertEqual(rep['wpos'], (0.0, 0.0, 0.0))
        with self.subTest(case='hold_substate'):
            self.assertEqual(parse_grbl_status_report('<Hold:0|MPos:0,0,0>')['state'], 'Hold')
        with self.subTest(case='not_a_report'):
            for text in ('ok', '', None, '<Idle|MPos:1,2>'):
                self.assertIsNone(parse_grbl_status_report(text))
        with self.subTest(case='tool_state_with_the_tool_change_protocol'):
            rep = parse_grbl_status_report('<Tool|MPos:0.000,0.000,0.000|FS:0,0,0|A:T|MPG:0>')
            self.assertEqual(rep['state'], 'Tool')
            self.assertTrue(rep['tool_pending'])
            self.assertEqual(rep['spindle_actual'], 0.0)
            self.assertFalse(rep['mpg'])
        rep = parse_grbl_status_report('<Run|MPos:0,0,0|FS:500,10000,9800>')
        self.assertEqual((rep['spindle'], rep['spindle_actual']), (10000.0, 9800.0))
        rep = parse_grbl_status_report('<Alarm:4|MPos:0,0,0>')
        self.assertEqual((rep['state'], rep['substate']), ('Alarm', '4'))
        # a grblHAL with 5 or 6 axes: the state and X, Y, Z, A stay; the other axes are ignored
        rep = parse_grbl_status_report('<Run|MPos:1,2,3,4,5,6|WCO:0,0,0,0,0>')
        self.assertEqual((rep['state'], rep['mpos'], rep['wco']), ('Run', (1, 2, 3, 4), (0, 0, 0, 0)))
        # 1 odd optional field is dropped, the rest of the report stays
        for odd in ('FS:500', 'FS:1,2,3,4', 'Ov:100,100', 'Bf:15', 'Ln:1.5', 'T:x', 'FS:nan,0'):
            with self.subTest(field=odd):
                rep = parse_grbl_status_report('<Hold:0|MPos:1,2,3|%s|Pn:P>' % odd)
                self.assertEqual((rep['state'], rep['mpos'], rep['pins']), ('Hold', (1, 2, 3), 'P'))
        # a bad position is still no report
        for bad in ('<Idle|MPos:1,2|FS:0,0>', '<Idle|MPos:nan,0,0>', '<Idle|WPos:1,x,3>', '<Idle|MPos:0,0,0|WCO:0,0>',
                    '<|MPos:0,0,0>'):
            with self.subTest(report=bad):
                self.assertIsNone(parse_grbl_status_report(bad))

    def test_four_axis_status(self):
        rep = parse_grbl_status_report('<Idle|MPos:1,2,3,4|WCO:0,0,0,1>')
        self.assertEqual(work_position(rep), (1, 2, 3, 3))
        self.assertEqual(parse_grbl_status_report('<Idle|WPos:1,2,3,4>')['wpos'], (1, 2, 3, 4))
        offsets = parse_grbl_offsets('[G54:1,2,3,4]\n[TLO:0.000]')
        self.assertEqual(offsets['G54'], (1, 2, 3, 4))
        for text, blocked in (('[AXS:4:XYZA]\n', False), ('[AXS:3:XYZ]\n', False), ('[AXS:5:XYZAB]\n', True),
                              ('[AXS:4:XYZB]\n', True)):
            axes = grbl_capabilities(parse_grbl_identity(text))['axes']
            self.assertEqual(axes not in ('XYZ', 'XYZA'), blocked, text)


class TestGrblHalIdentity(unittest.TestCase):
    ANSWER = ('[OPT:VN,35,128,3,0]\n'
              '[AXS:3:XYZ]\n'
              '[NEWOPT:ENUMS,RT-,TC,HOME,SD]\n'
              '[FIRMWARE:grblHAL]\n'
              '[SIGNALS:P,D,H,R,S]\n'
              'ok\n')

    def test_identity_tags_and_capabilities(self):
        with self.subTest(case='identity_tags_are_read'):
            identity = parse_grbl_identity(self.ANSWER)
            self.assertEqual(identity['firmware'], 'grblHAL')
            self.assertEqual(identity['axes'], 3)
            self.assertEqual(identity['axis_letters'], 'XYZ')
            self.assertIn('TC', identity['options'])
            self.assertIn('RT-', identity['options'])
            for text in ('', None, 'error:3', '[MSG:no report]\nok'):
                self.assertIsNone(parse_grbl_identity(text))
        with self.subTest(case='xyz_manual_tool_change_capabilities'):
            caps = grbl_capabilities(parse_grbl_identity(self.ANSWER))
            self.assertTrue(caps['grblhal'])
            self.assertTrue(caps['xyz_only'])
            self.assertTrue(caps['manual_tool_change'])
            self.assertFalse(caps['automatic_tool_change'])
            self.assertTrue(caps['probe'])
            self.assertTrue(caps['top_bit_realtime'])
        with self.subTest(case='extra_axes_no_probe_and_automatic_tool_change'):
            text = '[AXS:4:XYZU]\n[NEWOPT:RT+,NOPROBE,ATC=1]\n[FIRMWARE:grblHAL]\nok\n'
            caps = grbl_capabilities(parse_grbl_identity(text))
            self.assertFalse(caps['xyz_only'])
            self.assertFalse(caps['probe'])
            self.assertFalse(caps['top_bit_realtime'])
            self.assertFalse(caps['manual_tool_change'])
            self.assertTrue(caps['automatic_tool_change'])

    def test_identity_buffer_size(self):
        for text, expected in (('[OPT:VL,35,1024,3]', 1024), ('[OPT:V,15,128]', 128), ('[OPT:VN,35,128,3,0]', 128),
                               ('[NEWOPT:ENUMS]', None), ('[OPT:V,15,bad]', None), ('[OPT:V,15,0]', None)):
            with self.subTest(text=text):
                caps = grbl_capabilities(parse_grbl_identity(text))
                self.assertEqual(caps['rx_buffer'], expected)
        self.assertIsNone(grbl_capabilities(None)['rx_buffer'])
        self.assertEqual(grbl_capabilities(None)['max_line'], GRBL_MAX_LINE)
        self.assertEqual(grbl_capabilities(parse_grbl_identity('[FIRMWARE:grblHAL]'))['max_line'], 257)

    def test_opt_axis_fallback(self):
        for count, expected in (('3', True), ('4', False), ('2', False),
                                ('', None), ('bad', None), ('0', None), ('3.0', None)):
            with self.subTest(count=count):
                identity = parse_grbl_identity('[OPT:VN,35,128,%s,0]' % count)
                self.assertIs(grbl_capabilities(identity)['xyz_only'], expected)
                self.assertFalse(grbl_capabilities(identity)['grblhal'])
        self.assertIsNone(grbl_capabilities(parse_grbl_identity('[OPT:VN,35,128]'))['xyz_only'])
        # older builds do not report AXS: the axes are unknown, not 3
        caps = grbl_capabilities(parse_grbl_identity('[NEWOPT:RT+]\n[FIRMWARE:grblHAL]\nok\n'))
        self.assertIsNone(caps['xyz_only'])

    def test_malformed_or_conflicting_axis_records_are_not_safe_defaults(self):
        for text in ('[AXS:bad]\n[OPT:VN,35,128,3,0]',
                     '[OPT:VN,35,128,3,0]\n[OPT:VN,35,128,4,0]',
                     '[OPT:VN,35,128,4,0]\n[OPT:VN,35,128,3,0]',
                     '[OPT:VN,35,128,3,0]trailing',
                     '[OPT:VN,bad,128,3,0]', '[OPT:VN,35,128,3,bad]',
                     '[AXS:4:XYZU]\n[AXS:bad]'):
            with self.subTest(text=text):
                self.assertIsNot(grbl_capabilities(parse_grbl_identity(text))['xyz_only'], True)
        for text in ('[OPT:VN,35,128,3,0]\n[AXS:4:XYZU]', '[AXS:3:XYU]\n[OPT:VN,35,128,3,0]',
                     '[AXS:4:XYZU]\n[AXS:3:XYZ]'):
            with self.subTest(text=text):
                self.assertIs(grbl_capabilities(parse_grbl_identity(text))['xyz_only'], False)
        identity = parse_grbl_identity('[OPT:VN,35,128,4,0]\n[AXS:3:XYZ]')
        self.assertEqual((identity['axes'], identity['axis_letters']), (3, 'XYZ'))


class TestGrblIo(unittest.TestCase):
    def caps(self, text):
        return grbl_capabilities(parse_grbl_identity(text))

    def test_legacy_opt_and_signals_and_aux_io(self):
        with self.subTest(case='legacy_opt_letters'):
            caps = self.caps('[OPT:VM,15,128]\nok')
            self.assertIs(caps['mist'], True)
            self.assertIs(caps['spindle_dir'], True)
            caps = self.caps('[OPT:VD,15,128]\nok')
            self.assertIs(caps['mist'], False)
            self.assertIs(caps['spindle_dir'], False)
            caps = self.caps('[NEWOPT:RT+]\n[FIRMWARE:grblHAL]')
            self.assertIsNone(caps['mist'])
            self.assertIsNone(caps['spindle_dir'])
            self.assertIsNone(self.caps('[NEWOPT:RT+]')['control_signals'])
            self.assertEqual(grbl_capabilities(None)['aux_out'], 0)
        with self.subTest(case='signals_and_aux_io'):
            caps = self.caps('[SIGNALS:RHSD]\n[AUX IO:0,4,1,0]\n[FIRMWARE:grblHAL]')
            self.assertEqual(caps['control_signals'], {'R', 'H', 'S', 'D'})
            self.assertEqual(caps['aux_out'], 4)
            self.assertEqual(self.caps('[SIGNALS:P,D]')['control_signals'], {'P', 'D'})
            self.assertEqual(self.caps('[AUX IO:bad]\n[FIRMWARE:grblHAL]')['aux_out'], 0)

    def test_input_signal_list_and_a_limit_pin(self):
        with self.subTest(case='input_signal_list'):
            grbl = grbl_io_signals(self.caps('[OPT:V,15,128]'))
            self.assertEqual(grbl, ['X Limit', 'Y Limit', 'Z Limit', 'Probe', 'Door', 'Hold', 'Reset', 'Cycle Start'])
            hal = grbl_io_signals(self.caps('[SIGNALS:RHSD]\n[FIRMWARE:grblHAL]'))
            self.assertEqual(hal, ['X Limit', 'Y Limit', 'Z Limit', 'Probe', 'Door', 'Hold', 'Reset', 'Cycle Start'])
            hal = grbl_io_signals(self.caps('[SIGNALS:P,E,X]\n[NEWOPT:NOPROBE]\n[FIRMWARE:grblHAL]'))
            self.assertEqual(hal, ['X Limit', 'Y Limit', 'Z Limit', 'E-stop'])
        for ident, has_a in (('[AXS:4:XYZA]\n[FIRMWARE:grblHAL]', True), ('[AXS:3:XYZ]\n[FIRMWARE:grblHAL]', False)):
            with self.subTest(case='a_limit_pin_only_with_an_a_axis', has_a=has_a):
                signals = grbl_io_signals(self.caps(ident))
                self.assertEqual('A Limit' in signals, has_a)
                states, reason = decode_grbl_pins('<Idle|MPos:0,0,0,0|Pn:A>', signals, False)
                self.assertIsNone(reason)
                self.assertEqual([n for n, v in states.items() if v], ['A Limit'] if has_a else [])

    def test_pins_present_absent_and_unreported(self):
        signals = grbl_io_signals(self.caps('[SIGNALS:RHSD]\n[FIRMWARE:grblHAL]'))
        states, reason = decode_grbl_pins('<Idle|MPos:0,0,0|Pn:XP>', signals, False)
        self.assertIsNone(reason)
        self.assertEqual([n for n, v in states.items() if v], ['X Limit', 'Probe'])
        self.assertTrue(all(v is False for n, v in states.items() if n not in ('X Limit', 'Probe')))
        states, reason = decode_grbl_pins('<Idle|MPos:0,0,0>', signals, True)
        self.assertTrue(all(v is False for v in states.values()))
        states, reason = decode_grbl_pins('<Idle|MPos:0,0,0>', signals, False)
        self.assertTrue(all(v is None for v in states.values()))
        self.assertIn('$10', reason)

    def test_accessory_present_empty_and_absent(self):
        previous = {'Spindle CW': True, 'Spindle CCW': False, 'Flood': True, 'Mist': None}
        states = decode_grbl_accessory('<Idle|Ov:100,100,100|A:SF>', False, previous)
        self.assertEqual(states, {'Spindle CW': True, 'Spindle CCW': False, 'Flood': True, 'Mist': False})
        states = decode_grbl_accessory('<Idle|A:>', True, previous)
        self.assertTrue(all(v is False for v in states.values()))
        # absent: GRBL with Ov: all off, GRBL without Ov: and grblHAL keep
        self.assertTrue(all(v is False for v in
                            decode_grbl_accessory('<Idle|Ov:100,100,100>', False, previous).values()))
        self.assertEqual(decode_grbl_accessory('<Idle|MPos:0,0,0>', False, previous), previous)
        self.assertEqual(decode_grbl_accessory('<Idle|Ov:100,100,100>', True, previous), previous)
        self.assertTrue(all(v is None for v in decode_grbl_accessory('<Idle>', False).values()))


class TestGrblHalOffsets(unittest.TestCase):
    def test_scalar_and_vector_tlo_work_offsets(self):
        base = '[G54:10,20,30]\n[G92:1,2,3]\n'
        for record, tlo, combined in (('', 0.0, (11.0, 22.0, 33.0)),
                                      ('[TLO:4]', 4.0, (11.0, 22.0, 37.0)),
                                      ('[TLO:0,0,0]', (0.0, 0.0, 0.0), (11.0, 22.0, 33.0)),
                                      ('[TLO:4,-5,6]', (4.0, -5.0, 6.0), (15.0, 17.0, 39.0))):
            with self.subTest(record=record):
                parsed = parse_grbl_offsets(base + record)['TLO']
                self.assertEqual(parsed, tlo)
                self.assertIs(type(parsed), type(tlo))
                self.assertEqual(parse_grbl_work_offset(base + record), combined)

    def test_a_axis_tlo_rotated_wcs_and_linear_a(self):
        text = '[G54:1,2,3,4:%s]\n[G92:0,0,0,0]\n[TLO:0,0,10,5]\n'
        self.assertEqual(tuple(parse_grbl_work_offset(text % '0.000'))[:3], (1.0, 2.0, 13.0))
        with self.assertRaises(ValueError):     # a turned WCS would put the job at another place
            parse_grbl_work_offset(text % '5.000')
        self.assertEqual(scale_position((1.0, 2.0, 3.0, 4.0), 2.0), (2.0, 4.0, 6.0, 4.0))
        self.assertEqual(scale_position((1.0, 2.0, 3.0, 4.0), 2.0, True), (2.0, 4.0, 6.0, 8.0))
        self.assertEqual(scale_position((1.0, 2.0, 3.0, 4.0), 2.0, None), (2.0, 4.0, 6.0))

    def test_invalid_vector_tlo_and_combined_overflow_are_rejected(self):
        for record in ('[TLO:1,2]', '[TLO:1,2,3,4,5]', '[TLO:1,,3]', '[TLO:1,no,3]',
                       '[TLO:nan,0,0]', '[TLO:0,inf,0]', '[TLO:0,0,-inf]',
                       '[TLO:0,0,0', '[TLO:0,0,0]\n[TLO:0]', '[TLO:0]\n[TLO:0,0,0]'):
            with self.subTest(record=record), self.assertRaises(ValueError):
                parse_grbl_offsets(record)
        for tlo in ('1e308,0,0', '0,1e308,0', '0,0,1e308', '1e308'):
            with self.subTest(tlo=tlo), self.assertRaises(ValueError):
                parse_grbl_work_offset('[G54:1e308,1e308,1e308]\n[TLO:%s]' % tlo)

    def test_g59_1_to_3_are_work_coordinate_systems(self):
        self.assertEqual(parse_grbl_active_wcs('[GC:G0 G59.3 G17 G21 G90 G94 M5]'), 'G59.3')
        self.assertEqual(parse_grbl_active_wcs('[GC:G0 G59.1 G17 G21 G90 G94 M5]'), 'G59.1')
        records = parse_grbl_offsets('[G59.1:1.000,2.000,3.000]\n[G59.2:0.000,0.000,0.000]\n'
                                     '[G59.3:4.000,5.000,6.000]\n[G92:0.000,0.000,0.000]\n[TLO:7.000]\nok')
        self.assertEqual(records['G59.3'], (4.0, 5.0, 6.0))
        self.assertEqual(parse_grbl_work_offset(
            '[G59.1:1.000,2.000,3.000]\n[G92:0.000,0.000,0.000]\n[TLO:0.000]\nok', 'G59.1'),
            (1.0, 2.0, 3.0))


# ---- merged from test_grbl_bicubic.py ----
import sys
import os

import unittest

from appPlugins.Common.levelling_interp import (
    build_bilinear_grid, bicubic_offset, bicubic_supported, bilinear_offset)


def grid_points(fn, n=5, step=10.0):
    return [(i * step, j * step, fn(i * step, j * step)) for i in range(n) for j in range(n)]


class TestBicubic(unittest.TestCase):
    def test_exact_on_bilinear_grid(self):
        with self.subTest(case='hits_grid_nodes'):
            g = build_bilinear_grid(grid_points(lambda x, y: 0.01 * x * y))
            self.assertAlmostEqual(bicubic_offset(g, 20.0, 30.0), 0.01 * 20.0 * 30.0, places=9)
        with self.subTest(case='plane_is_exact'):
            g = build_bilinear_grid(grid_points(lambda x, y: 0.2 * x - 0.1 * y + 1.0))
            self.assertAlmostEqual(bicubic_offset(g, 13.0, 27.0), 0.2 * 13.0 - 0.1 * 27.0 + 1.0, places=9)
        with self.subTest(case='plane_exact_at_border'):
            g = build_bilinear_grid(grid_points(lambda x, y: x))
            self.assertAlmostEqual(bicubic_offset(g, 2.5, 20.0), 2.5, places=9)
            self.assertAlmostEqual(bicubic_offset(g, 37.5, 20.0), 37.5, places=9)
        with self.subTest(case='close_to_bilinear_on_smooth_surface'):
            g = build_bilinear_grid(grid_points(lambda x, y: 0.001 * (x - 20.0) ** 2))
            self.assertLess(abs(bicubic_offset(g, 15.0, 15.0) - bilinear_offset(g, 15.0, 15.0)), 0.05)

    def test_clamped_outside(self):
        g = build_bilinear_grid(grid_points(lambda x, y: x + y))
        self.assertAlmostEqual(bicubic_offset(g, -50.0, -50.0), bicubic_offset(g, 0.0, 0.0), places=9)
        self.assertAlmostEqual(bicubic_offset(g, 500.0, 500.0), bicubic_offset(g, 40.0, 40.0), places=9)

    def test_supported_needs_4x4(self):
        with self.subTest(case='4x4_supported'):
            self.assertTrue(bicubic_supported(build_bilinear_grid(grid_points(lambda x, y: 0.0, n=4))))
        with self.subTest(case='3x3_not_supported'):
            self.assertFalse(bicubic_supported(build_bilinear_grid(grid_points(lambda x, y: 0.0, n=3))))
        with self.subTest(case='none_not_supported'):
            self.assertFalse(bicubic_supported(None))
        with self.subTest(case='nonuniform_not_supported'):
            xs = [0.0, 1.0, 3.0, 6.0, 10.0]
            ys = [0.0, 10.0, 20.0, 30.0, 40.0]
            grid = [[0.0] * len(xs) for _ in ys]
            self.assertIs(bicubic_supported((xs, ys, grid)), False)


# ---- merged from test_grbl_toolpath.py ----
# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     10/15/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################
"""Tests of parse_toolpath(), the 3D toolpath with the line index."""

import os
import sys
import unittest


from appPlugins.Common.gcode_segment import parse_toolpath


class ParseToolpathTest(unittest.TestCase):

    def test_segments_from_known_start(self):
        with self.subTest(case='basic'):
            segs = parse_toolpath(['G0 X1 Y1', 'G1 Z-1', 'G1 X2'], start=(0, 0, 0))
            self.assertEqual([s[0] for s in segs], [0, 1, 2])
            self.assertEqual([s[3] for s in segs], [True, False, False])
            self.assertEqual(segs[-1][2], (2.0, 1.0, -1.0))
        with self.subTest(case='relative'):
            segs = parse_toolpath(['G91', 'G1 X1', 'G1 X1'], start=(0, 0, 0))
            self.assertEqual(segs[-1][2], (2.0, 0.0, 0.0))
        with self.subTest(case='arc_is_chord'):
            segs = parse_toolpath(['G2 X2 Y0 I1 J0'], start=(0, 0, 0))
            self.assertEqual(segs, [(0, (0.0, 0.0, 0.0), (2.0, 0.0, 0.0), False)])
        with self.subTest(case='segments_start_after_all_axes_known'):
            segs = parse_toolpath(['G1 X5 F100', 'G1 Y5', 'G1 Z2', 'G1 X9'])
            self.assertEqual([s[0] for s in segs], [3])
            self.assertEqual(segs[0][1:3], ((5.0, 5.0, 2.0), (9.0, 5.0, 2.0)))

    def test_no_segment_without_a_known_start(self):
        with self.subTest(case='no_move'):
            self.assertEqual(parse_toolpath(['G1 X0'], start=(0, 0, 0)), [])
        with self.subTest(case='skips_g28_g92'):
            self.assertEqual(parse_toolpath(['G92 X5', 'G28 X0'], start=(0, 0, 0)), [])
        with self.subTest(case='unknown_start'):
            self.assertEqual(parse_toolpath(['G1 X5 F100', 'G1 Y5', 'G1 X9']), [])
        with self.subTest(case='g92_then_unknown'):
            segs = parse_toolpath(['G1 X1 Y1 Z1', 'G92 X0', 'G1 X5'], start=(0, 0, 0))
            self.assertEqual([s[0] for s in segs], [0])
        with self.subTest(case='probe_then_unknown'):
            segs = parse_toolpath(['G38.2 Z-5 F10', 'G1 X5', 'G1 Y5'], start=(0, 0, 0))
            self.assertEqual(segs, [])


# ---- merged from test_grbl_sender_gen.py ----
import sys
import os

import unittest
from types import SimpleNamespace

from appPlugins.ToolGcodeSender import SenderGen


class TestCleanLines(unittest.TestCase):
    def test_clean_lines(self):
        with self.subTest(case='removes_comments'):
            self.assertEqual(SenderGen.clean_lines('G1 X1 (cut)\n; note\nG0 Z5 ;up\n%\n\n'), ['G1 X1', 'G0 Z5'])
        with self.subTest(case='numbered_keeps_source_line'):
            self.assertEqual(SenderGen.clean_lines_numbered('(a)\nG0 X1\n\n; c\nG1 X2\n'), [(2, 'G0 X1'), (5, 'G1 X2')])


class TestSplitArcs(unittest.TestCase):
    def test_arc_split_keeps_z(self):
        lines = ['G90', 'G21', 'G0 X0 Y0 Z-0.1', 'G2 X10 Y0 I5 J0']
        out, count, source_index, unsplit = SenderGen.split_arcs(lines, 'MM', 1.0)
        self.assertGreater(len(out), 5)
        self.assertEqual(count, 1)
        self.assertEqual(unsplit, [])
        new_lines = [line for line in out if line.startswith('G1')]
        self.assertTrue(new_lines)
        self.assertTrue(all('Z-0.1' in line for line in new_lines))
        # the first 3 lines are the source lines; every new line comes from the arc line
        self.assertEqual(source_index[:3], [0, 1, 2])
        self.assertEqual(set(source_index[3:]), {3})
        self.assertEqual(len(source_index), len(out))

    def test_split_arc_uses_controller_word_spacing_and_case(self):
        start = 'G0 X0 Y0 Z0'
        expected = SenderGen.split_arcs([start, 'G2 X10 I5 F100'], 'MM', 1.0)
        self.assertEqual(expected[1], 1)
        for arc in ('g2 x10 i5 f100', 'G2 X1 0 I5 F100'):
            self.assertEqual(SenderGen.split_arcs([start, arc], 'MM', 1.0), expected)

    def test_no_arcs(self):
        lines = ['G90', 'G21', 'G0 X0 Y0 Z5', 'G1 X10 Y0 Z-1 F100']
        out, count, source_index, unsplit = SenderGen.split_arcs(lines, 'MM', 1.0)
        self.assertEqual(out, lines)
        self.assertEqual(count, 0)
        self.assertEqual(source_index, list(range(len(lines))))
        self.assertEqual(unsplit, [])

    def test_modal_arc_split(self):
        # the second arc line is a bare modal line (no G word)
        lines = ['G0 X0 Y0 Z0', 'G2 X10 Y0 I5 J0 F100', 'X20 Y0 I5 J0']
        out, count, source_index, unsplit = SenderGen.split_arcs(lines, 'MM', 1.0)
        self.assertEqual(count, 2)
        self.assertEqual(unsplit, [])
        self.assertNotIn('X20 Y0 I5 J0', out)
        self.assertEqual(set(source_index), {0, 1, 2})

    def test_unsplit_modal_arc(self):
        # The parser (level_gcode_line) does not split an arc in the G18 plane: it counts both
        # arc lines (the 2nd is modal) in state['arcs'], and leaves them as they are. So both
        # source indexes are in `unsplit`, the count is 0 and the output is the source list.
        lines = ['G18', 'G0 X0 Y0 Z0', 'G2 X10 Z0 I5 K0', 'X20 Z0 I5 K0']
        out, count, source_index, unsplit = SenderGen.split_arcs(lines, 'MM', 1.0)
        self.assertEqual(unsplit, [2, 3])
        self.assertEqual(count, 0)
        self.assertEqual(out, lines)
        self.assertEqual(source_index, [0, 1, 2, 3])

    def test_line_numbered_arc_is_split(self):
        start = 'G0 X0 Y0 Z0'
        out, count, _index, unsplit = SenderGen.split_arcs([start, 'N10 G2 X10 Y0 I5 J0 F100'], 'MM', 1.0)
        self.assertEqual((count, unsplit), (1, []))
        self.assertEqual(out, SenderGen.split_arcs([start, 'G2 X10 Y0 I5 J0 F100'], 'MM', 1.0)[0])

    def test_arc_after_an_origin_write(self):
        tail = ['G90', 'G0 Z5', 'G0 X10 Y10', 'G1 Z0 F100', 'G2 X20 Y10 I5 J0']
        for write in ('G92 Z1', 'G92 X0 Y0', 'G10 L20 P1 Z0', 'G10 L2 P2 Z0', 'G10 L20 P1 X0 Y0', 'G92.1'):
            with self.subTest(write=write):
                lines = ['G90', 'G0 X0 Y0 Z5', write] + tail
                out, count, _index, unsplit = SenderGen.split_arcs(lines, 'MM', 1.0)
                self.assertEqual((count, unsplit), (1, []))
                self.assertEqual(out[:len(lines) - 1], lines[:-1])
                self.assertIn('Z0', out[-1])
                self.assertIn('X20', out[-1])
        # the position after the write is not set again, or a frame change that stays: no split
        for before in (['G92 X0 Y0'], ['G92.1'], ['G52 X5', 'G0 X0 Y0 Z0'], ['G51 X0 Y0 P2', 'G0 X0 Y0 Z0'],
                       ['G92 X0', 'G91', 'G1 X1'], ['o100 call', 'G0 X0 Y0 Z0']):
            with self.subTest(before=before):
                lines = ['G0 X0 Y0 Z0'] + before + ['G2 X10 Y0 I5 J0']
                self.assertEqual(SenderGen.split_arcs(lines, 'MM', 1.0)[3], [len(lines) - 1])

    def test_arc_with_a_axis_is_refused_with_its_cause(self):
        source = 'G21\nG17\nG0 X0 Y0\nG2 X10 Y0 I5 J0 A5\n'
        inputs = SenderGen._StartInputs(
            op=None, target=None, source=source, check_mode=False, autolevel=False,
            arc_mode='split', arc_segment=0.5, units='MM', decimals=4, profile=None, poll_ms=20, seq=0, generation=0)
        prepared = SenderGen.prepare_job(inputs, None)
        self.assertIn('A axis', prepared.error)
        self.assertIn('4', prepared.error)


# ---- merged from test_grbl_segment.py ----
import sys
import os

import unittest

from appPlugins.Common.gcode_segment import split_long_moves, _words


class TestSplitLongMoves(unittest.TestCase):
    def test_long_g1_is_split(self):
        lines = ['G90', 'G0 X0 Y0 Z1', 'G1 Z-0.1 F100', 'G1 X10 Y0']
        out, count = split_long_moves(lines, 2.5)
        self.assertEqual(count, 1)
        self.assertEqual(len(out), 3 + 4)
        self.assertEqual(out[:3], lines[:3])
        self.assertEqual(out[-1], 'G1 X10.0000 Y0.0000 Z-0.1000')

    def test_feed_on_first_piece_only(self):
        out, count = split_long_moves(['G20', 'G0 X0 Y0 Z0', 'G1 X.1 F.004', 'X.2'], 0.05)
        pieces = out[2:]
        self.assertEqual(count, 2)
        self.assertEqual(len(pieces), 4)
        self.assertEqual([float(word[1:]) for word in pieces[0].split() if word.startswith('F')], [0.004])
        for piece in pieces[1:]:
            self.assertNotIn('F', piece)

    def test_bad_max_len(self):
        with self.assertRaises(ValueError):
            split_long_moves(['G1 X1'], 0)


class TestSplitStateRules(unittest.TestCase):
    """The state rules of A6, the same as level_gcode_line()."""

    def _unchanged(self, lines, max_len=2):
        out, count = split_long_moves(lines, max_len)
        self.assertEqual(out, lines)
        self.assertEqual(count, 0)


    def test_split_long_moves_leaves_these_unchanged(self):
        for name, lines in (('short_g1', ['G0 X0 Y0 Z-0.1', 'G1 X1 Y0']),
                            ('g0', ['G0 X0 Y0 Z1', 'G0 X100']),
                            ('unknown_start', ['G1 X50 Y0']),
                            ('other_words', ['G0 X0 Y0 Z0', 'G1 X50 T1']),
                            ('tlo_g43_1', ['G0 X0 Y0 Z0', 'G43.1 Z1', 'G1 X10 Y0 F100']),
                            ('tlo_g49', ['G0 X0 Y0 Z0', 'G49', 'G1 X10 Y0 F100']),
                            ('g53', ['G0 X0 Y0 Z0', 'G53 G0 Z0', 'G1 X10 Y0 F100']),
                            ('g55', ['G0 X0 Y0 Z0', 'G55', 'G1 X10 Y0 F100']),
                            ('g59_1', ['G0 X0 Y0 Z0', 'G59.1', 'G1 X10 Y0 F100']),
                            ('unknown_g', ['G0 X0 Y0 Z0', 'G12 I5', 'G1 X10 Y0 F100']),
                            ('other_g_words_g61', ['G0 X0 Y0 Z0', 'G61 G1 X10 Y0 F100']),
                            ('program_end_m30', ['G0 X0 Y0 Z0', 'M30', 'G1 X10 Y0 F100']),
                            ('program_end_dollar', ['G0 X0 Y0 Z0', '$H', 'G1 X10 Y0 F100']),
                            ('axis_word_of_unknown_block', ['G1 X0 Y0 Z0 F100', 'G92 X0 Y0', 'G1 X10 Y0']),
                            ('axis_word_of_unknown_block_twice',
                             ['G1 X0 Y0 Z0 F100', 'G92 X0 Y0', 'G1 X10 Y0', 'G1 X20 Y0'])):
            with self.subTest(case=name):
                self._unchanged(lines)

    def test_same_block_g90_kept(self):
        # the G90 in the block of the move is the distance mode of the move
        lines = ['G90 G0 X0 Y0 Z0', 'G91', 'G90 G1 X10 Y0 F100']
        out, count = split_long_moves(lines, 2.5)
        self.assertEqual(count, 1)
        self.assertEqual(out[:2], lines[:2])
        pieces = out[2:]
        self.assertEqual(len(pieces), 4)
        # the non-motion G words stay on the first piece; the others start with G1
        self.assertEqual(pieces[0], 'G90 G1 X2.5000 Y0.0000 Z0.0000 F100.00')
        self.assertTrue(all(p.startswith('G1 ') for p in pieces[1:]))

    def test_probe_makes_position_unknown(self):
        self._unchanged(['G0 X0 Y0 Z0', 'G38.2 Z-5 F10', 'G1 X10 Y0 F100'])
        # the axis word of the probe does not make Z known; a later absolute move does, axis by axis
        lines = ['G0 X0 Y0 Z0', 'G38.2 Z-5 F10', 'G1 X10 Y0 F100', 'G1 X20 Y0 Z-1', 'G1 X30 Y0']
        out, count = split_long_moves(lines, 5)
        self.assertEqual(out[:3], lines[:3])
        self.assertEqual(out[3], lines[3])
        self.assertEqual(count, 1)
        self.assertEqual(len(out), 4 + 2)

    def test_units_change_makes_position_unknown(self):
        self._unchanged(['G21', 'G0 X0 Y0 Z0', 'G20', 'G1 X10 Y0 F100'])
        # the same units again keep the position
        out, count = split_long_moves(['G21', 'G0 X0 Y0 Z0', 'G21', 'G1 X10 Y0 F100'], 5)
        self.assertEqual(count, 1)

    def test_inverse_time_not_split(self):
        self._unchanged(['G0 X0 Y0 Z0', 'G93', 'G1 X10 Y0 F100'])
        # G94 allows the split again
        out, count = split_long_moves(['G0 X0 Y0 Z0', 'G93', 'G1 X10 Y0 F100', 'G94', 'G1 X20 Y0'], 5)
        self.assertEqual(count, 1)
        self.assertEqual(len(out), 4 + 2)

    def test_modal_g1_without_word_split(self):
        lines = ['G1 X0 Y0 Z0 F100', 'X50']
        out, count = split_long_moves(lines, 10)
        self.assertEqual(count, 1)
        self.assertEqual(out[0], lines[0])
        self.assertEqual(len(out), 1 + 5)
        self.assertEqual(out[-1], 'G1 X50.0000 Y0.0000 Z0.0000')


# ---- merged from test_grbl_stream.py ----
import sys
import os

import unittest

import serial

from appPlugins.Common.grbl.grbl_client import (
    stream_lines, validate_stream_lines, dwell_seconds, GRBL_RX_BUFFER, GRBL_MAX_LINE, StepGate)


class FakeStreamPort:
    """Each written line gets 'ok' after 1 readline(); the receive buffer must never overflow."""

    def __init__(self, rx_size=127, errors=None, alarm_at=None):
        self.rx_size = rx_size
        self.pending = []           # byte counts in the GRBL buffer
        self.replies = []
        self.written = []
        self.polls = 0
        self.max_used = 0
        self.errors = errors or {}  # line index -> 'error:N'
        self.alarm_at = alarm_at
        self.count = 0
        self.status_sent = False

    def write(self, data):
        if data == b'?':
            self.polls += 1
            # answer the first '?' only; more answers would keep readline() busy for ever
            if not self.status_sent:
                self.status_sent = True
                self.replies.append(b'<Run|MPos:0.000,0.000,0.000|FS:0,0>\r\n')
            return 'ok'
        self.written.append(data)
        self.pending.append(len(data))
        used = sum(self.pending)
        self.max_used = max(self.max_used, used)
        assert used <= self.rx_size, "GRBL receive buffer overflow"
        return 'ok'

    def readline(self):
        if self.replies:
            return self.replies.pop(0)
        if not self.pending:
            return b''
        self.pending.pop(0)
        index = self.count
        self.count += 1
        if self.alarm_at == index:
            return b'ALARM:1\r\n'
        return (self.errors.get(index, 'ok') + '\r\n').encode()


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class TimedPort(FakeStreamPort):
    """
    A GRBL fake with a fake clock. Each readline() advances the clock by `step` s, so no test sleeps.
    The oldest line gets 'ok' when the clock reaches `ack_at` (never if None). Each '?' is answered with
    report(now). A test that never times out fails at `limit` s instead of looping for ever.
    """

    def __init__(self, clock, ack_at=None, report=None, step=1.0, limit=1000.0, **kwargs):
        super().__init__(**kwargs)
        self.clock = clock
        self.ack_at = ack_at
        self.report = report
        self.step = step
        self.limit = limit
        self.queue = []

    def write(self, data):
        if data == b'?':
            self.polls += 1
            if self.report is not None:
                self.queue.append((self.report(self.clock.now) + '\r\n').encode())
            return 'ok'
        return super().write(data)

    def readline(self):
        self.clock.now += self.step
        assert self.clock.now <= self.limit, "the streamer did not time out"
        if self.ack_at is not None and self.clock.now >= self.ack_at and self.pending:
            self.pending.pop(0)
            return b'ok\r\n'
        if self.queue:
            return self.queue.pop(0)
        return b''


def run(port, lines, **kwargs):
    return stream_lines(lines, port.write, port.readline, **kwargs)


class TestStream(unittest.TestCase):
    def test_running_spindle_request_keeps_reply_order_and_source_progress(self):
        port = FakeStreamPort(rx_size=24)
        pending = []
        progress = []
        original_read = port.readline

        def read():
            if not pending and port.count == 0:
                pending.append('M3 S9000')
            return original_read()

        lines = ['G1 X1 F100', 'G1 X2 F100', 'S12000', 'M5']
        result = stream_lines(lines, port.write, read, rx_size=24,
                              spindle_command=lambda: pending.pop(0) if pending else None,
                              on_progress=lambda done, total: progress.append((done, total)))
        self.assertEqual(result['status'], 'finished')
        self.assertEqual(result['done'], len(lines))
        self.assertEqual(progress, [(i, len(lines)) for i in range(1, len(lines) + 1)])
        self.assertEqual(port.written, [b'G1 X1 F100\n', b'G1 X2 F100\n', b'M3 S9000\n', b'S12000\n', b'M5\n'])

        # a refused spindle command is named: it is no line of the program
        port = FakeStreamPort(errors={0: 'error:9'})
        pending = ['M3 S9000']
        result = run(port, lines, spindle_command=lambda: pending.pop(0) if pending else None)
        self.assertEqual((result['status'], result['command'], result['errors']), ('error', 'M3 S9000', []))

    def test_check_host_m6_validates_remaining_words_but_native_m6_is_unchanged(self):
        for host in (True, False):
            with self.subTest(host=host):
                port = FakeStreamPort(errors={1: 'error:20'})
                result = run(port, ['M6', 'T2M0 6G1X2', 'G1 X3'], check_mode=True, host_tool_change=host)
                self.assertEqual(port.written, [b'G4 P0\n', b'T2 G1X2\n', b'G1 X3\n'] if host else
                                 [b'M6\n', b'T2M0 6G1X2\n', b'G1 X3\n'])
                self.assertEqual(result['errors'], [(1, 'error:20')])
                self.assertEqual(result['done'], 3)

    def test_m6_delayed_reply_is_separated_by_temporary_stream_fence(self):
        for reply in (b'ok\n', b'error:20\n'):
            with self.subTest(reply=reply):
                clock = FakeClock()
                written, queue, progress, completed = [], [], [], []
                marker_seen = fence_acked = resumed = False

                def write(data):
                    nonlocal resumed
                    written.append(data)
                    if data == b'?':
                        queue.append(b'<Idle>\n' if resumed else b'<Tool|A:T>\n')
                    elif data == b'\xa3':
                        queue.extend([b'', b'', reply])
                    elif data == b'$G\n':
                        queue.extend([b'[GC:G0 G54 G17 G21 G90 G94 M5]\n', b'ok\n'])
                    elif data == b'~':
                        resumed = True
                    elif data != b'M6\n':
                        queue.append(b'ok\n')
                    return 'ok'

                def readline():
                    nonlocal marker_seen, fence_acked
                    clock.now += 1
                    self.assertLess(clock.now, 60)
                    chunk = queue.pop(0) if queue else b''
                    if chunk.startswith(b'[GC:'):
                        marker_seen = True
                    elif marker_seen and chunk == b'ok\n':
                        fence_acked = True
                    return chunk

                def tool_command():
                    self.assertTrue(fence_acked, 'operator command requested before the reply fence')
                    self.assertEqual(written.count(b'$G\n'), 1)
                    return 'G10 L20 P1 Z0' if not completed else None

                def command_done(text):
                    completed.append(text)
                    self.assertEqual(progress, [(1, 2)])
                    write(b'~')

                res = stream_lines(['M6', 'G1 X2'], write, readline, tool_change_ack=True,
                                   poll_status=True, poll_interval=5, clock=clock, stall_timeout=15,
                                   on_tool_change=lambda: self.assertTrue(fence_acked),
                                   tool_command=tool_command, on_tool_command_done=command_done,
                                   on_progress=lambda d, t: progress.append((d, t)))
                self.assertEqual(res['status'], 'finished' if reply == b'ok\n' else 'error')
                self.assertEqual(completed, ['ok'] if reply == b'ok\n' else [])
                if reply.startswith(b'error:'):
                    self.assertNotIn(b'G10 L20 P1 Z0\n', written)
                    self.assertNotIn(b'G1 X2\n', written)

    def test_temporary_stream_fence_failure_never_enables_operator_commands(self):
        for answer, expected in ((b'error:20\n', 'error'),
                                 (b'[GC:G0 G54 G21 G90 G94]\nerror:20\n', 'error'),
                                 (b'ok\nok\n', 'error'),
                                 (b'[GC:G0]\n[GC:G0]\nok\n', 'error'),
                                 (b'[GC:G0', 'timeout'),
                                 (b'[GC:G0]\n', 'timeout')):
            with self.subTest(answer=answer):
                clock = FakeClock()
                written, queue, notified, completed = [], [], [], []

                def write(data):
                    written.append(data)
                    if data == b'?':
                        queue.append(b'<Tool|A:T>\n')
                    elif data == b'$G\n':
                        queue.append(answer)
                    return 'ok'

                def readline():
                    clock.now += 1
                    return b'ALARM:1\n' if clock.now > 40 else (queue.pop(0) if queue else b'')

                res = stream_lines(['M6', 'G1 X2'], write, readline, tool_change_ack=True,
                                   poll_status=True, poll_interval=5, clock=clock, stall_timeout=10,
                                   reply_timeout=60.0,
                                   on_tool_change=lambda: notified.append(True),
                                   tool_command=lambda: 'G10 L20 P1 Z0',
                                   on_tool_command_done=completed.append)
                self.assertEqual(res['status'], expected)
                self.assertEqual(res.get('tool_command'), '$G')
                self.assertEqual(notified, [])
                self.assertEqual(completed, [])
                self.assertNotIn(b'G10 L20 P1 Z0\n', written)
                self.assertNotIn(b'G1 X2\n', written)

    def test_temporary_command_error_does_not_unblock_resume(self):
        clock = FakeClock()
        written, queue, completed = [], [], []

        def write(data):
            written.append(data)
            if data == b'?':
                queue.append(b'<Tool|A:T>\n')
            elif data == b'$G\n':
                queue.append(b'[GC:G0 G54 G17 G21 G90 G94 M5]\nok\n')
            elif data == b'G10 L20 P1 Z0\n':
                queue.append(b'error:33\n')
            return 'ok'

        def readline():
            clock.now += 1
            return b'ALARM:1\n' if clock.now > 30 else (queue.pop(0) if queue else b'')

        res = stream_lines(['M6', 'G1 X2'], write, readline, tool_change_ack=True,
                           poll_status=True, poll_interval=5, clock=clock, stall_timeout=10,
                           tool_command=lambda: 'G10 L20 P1 Z0',
                           on_tool_command_done=lambda text: (completed.append(text), write(b'~')))
        self.assertEqual(res['status'], 'error')
        self.assertEqual(res['last_text'], 'error:33')
        self.assertEqual(res.get('tool_command'), 'G10 L20 P1 Z0')
        self.assertEqual(res['done'], 0)
        self.assertEqual(completed, [])
        self.assertNotIn(b'~', written)
        self.assertNotIn(b'G1 X2\n', written)

    def test_m6_temporary_commands_before_cycle_start(self):
        for ack_timing in ('after_resume', 'before_tool', 'after_a3', 'missing'):
            with self.subTest(ack_timing=ack_timing):
                early_ack = ack_timing in ('before_tool', 'after_a3')
                missing_ack = ack_timing == 'missing'
                clock = FakeClock()
                written, queue, progress, completed = [], [], [], []
                commands = ['$J=G91 G21 Z1 F100', 'G10 L20 P1 Z0']
                changing = False
                resumed = False
                notified = []

                def write(data):
                    nonlocal changing, resumed
                    written.append(data)
                    if data == b'?':
                        state = 'Tool' if changing and not resumed else 'Idle'
                        queue.append(('<%s|MPos:0,0,0>\n' % state).encode())
                    elif data == b'\xa3':
                        self.assertTrue(changing)
                        if ack_timing == 'after_a3':
                            queue.extend([b'o', b'k\n'])
                    elif data == b'$G\n':
                        queue.extend([b'[GC:G0 G54 G17 G21 G90 G94 M5]\n', b'o', b'k\n'])
                    elif data == b'~':
                        resumed = True
                        if not early_ack and not missing_ack:
                            queue.extend([b'o', b'k\n'])
                    elif data == b'M6\n':
                        self.assertEqual(progress, [(1, 3)])
                        changing = True
                        if ack_timing == 'before_tool':
                            queue.extend([b'o', b'k\n'])
                    else:
                        if data == b'G1 X2\n':
                            self.assertTrue(resumed)
                            self.assertFalse(missing_ack)
                        elif changing:
                            self.assertIn(b'\xa3', written)
                            self.assertFalse(resumed)
                            if data.startswith(b'$J='):
                                queue.extend([b'<Jog|MPos:0,0,1|A:T>\n', b'<Tool|A:T>\n'])
                            else:
                                queue.append(b'<Idle|MPos:0,0,1|A:T>\n')
                        queue.extend([b'o', b'k\n'])
                    return 'ok'

                def readline():
                    clock.now += 1
                    if clock.now > 80:
                        return b'ALARM:1\n'
                    return queue.pop(0) if queue else b''

                def tool_command():
                    self.assertEqual(len(notified), 1)
                    return commands.pop(0) if commands else None

                def command_done(text):
                    completed.append(text)
                    self.assertEqual(progress, [(1, 3), (2, 3)] if early_ack else [(1, 3)])
                    if len(completed) == 2:
                        write(b'~')

                res = stream_lines(['G1 X1', 'M6', 'G1 X2'], write, readline,
                                   tool_change_ack=True, poll_status=True, poll_interval=5,
                                   clock=clock, stall_timeout=10, tool_command=tool_command,
                                   on_tool_change=lambda: notified.append(True),
                                   on_tool_command_done=command_done,
                                   on_progress=lambda d, t: progress.append((d, t)))
                self.assertEqual(completed, ['ok', 'ok'])
                self.assertEqual(written.count(b'\xa3'), 1)
                self.assertEqual(res['status'], 'timeout' if missing_ack else 'finished')
                self.assertEqual(res['done'], 1 if missing_ack else 3)
                if missing_ack:
                    self.assertNotIn(b'G1 X2\n', written)

    def test_m6_drains_earlier_lines_and_waits_after_early_ok(self):
        clock = FakeClock()
        changes = []
        written, queue = [], []
        pending = []
        acknowledged = False

        def write(data):
            nonlocal acknowledged
            written.append(data)
            if data == b'?':
                if b'T2 M0 6\n' in written:
                    state = 'Tool' if clock.now < 12 else 'Idle'
                    queue.append(('<%s|MPos:0,0,0>\n' % state).encode())
                else:
                    queue.append(b'<Run|MPos:0,0,0>\n')
            elif data == b'\xa3':
                acknowledged = True
            elif data == b'$G\n':
                queue.append(b'[GC:G0 G54 G17 G21 G90 G94 M5]\nok\n')
            else:
                if data == b'T2 M0 6\n':
                    self.assertFalse(pending)
                if data == b'G1 X2\n':
                    self.assertTrue(acknowledged)
                    self.assertGreaterEqual(clock.now, 12)
                pending.append(data)
            return 'ok'

        def readline():
            clock.now += 1
            self.assertLess(clock.now, 50)
            if pending and (pending[0] != b'G1 X1\n' or clock.now >= 8):
                pending.pop(0)
                return b'ok\n'
            return queue.pop(0) if queue else b''

        res = stream_lines(['G1 X1', 'T2 M0 6', 'G1 X2'], write, readline,
                           tool_change_ack=True, poll_status=True, clock=clock, on_manual_tool_change=changes.append)
        self.assertEqual(changes, [1])
        self.assertEqual(res['status'], 'finished')
        self.assertEqual(written.count(b'\xa3'), 1)

    def test_single_block(self):
        lines = ['G0 X1', 'G0 X2', 'G0 X3']

        def stream(gate, release_at, **kwargs):
            clock = FakeClock()
            times, waits = [], []

            def report(now):
                for moment in list(release_at):
                    if now >= moment:
                        release_at.remove(moment)
                        gate.release()
                return '<Idle|MPos:0.000,0.000,0.000|FS:0,0>'

            port = TimedPort(clock, ack_at=0, report=report, step=1.0)
            write = port.write

            def timed_write(data):
                if data not in (b'?', b'G4 P0\n'):
                    times.append(clock.now)
                return write(data)

            res = stream_lines(lines, timed_write, port.readline, poll_status=True, poll_interval=0.2,
                               clock=clock, step_gate=gate, on_step_wait=waits.append, **kwargs)
            return res, times, waits

        # nothing is written for 100 s (no stall timeout); each release lets exactly 1 line go
        gate = StepGate()
        res, times, waits = stream(gate, [100.0, 120.0, 140.0])
        self.assertEqual(res['status'], 'finished')
        self.assertEqual(len(times), 3)
        self.assertTrue(100.0 <= times[0] < 120.0 <= times[1] < 140.0 <= times[2])
        self.assertEqual(waits, [0, 1, 2])

        # a failed write keeps the token
        gate = StepGate()
        gate.release()
        port = FakeStreamPort()
        res = stream_lines(lines, lambda data: 'port_error' if data != b'?' else 'ok', port.readline,
                           poll_status=True, step_gate=gate)
        self.assertEqual(res['status'], 'port_error')
        self.assertTrue(gate.ready())

        # off: all the lines go without a release
        gate = StepGate()
        gate.enabled = False
        res, times, waits = stream(gate, [])
        self.assertEqual((res['status'], len(times), waits), ('finished', 3, []))

        # Check mode: the controller does not move and reports Check; the gate does not apply
        clock = FakeClock()
        port = TimedPort(clock, ack_at=0, report=lambda now: '<Check|MPos:0.000,0.000,0.000|FS:0,0>', step=1.0)
        res = stream_lines(lines, port.write, port.readline, poll_status=True, poll_interval=0.2, clock=clock,
                           step_gate=StepGate(), check_mode=True)
        self.assertEqual((res['status'], res['done']), ('finished', 3))

    def test_check_reports_are_link_liveness_not_progress(self):
        def check(now):
            return '<Check|MPos:0.000,0.000,0.000|FS:0,0>'

        # a lost acknowledgement: regular Check reports must not extend the stall time
        clock = FakeClock()
        port = TimedPort(clock, ack_at=None, report=check, step=1.0, limit=100.0)
        res = run(port, ['G1 X1'], check_mode=True, poll_status=True, poll_interval=0.2, clock=clock,
                  stall_timeout=30.0)
        self.assertEqual(res['status'], 'timeout')
        self.assertLessEqual(clock.now, 40.0)

        # acknowledgements with Check reports still finish
        clock = FakeClock()
        port = TimedPort(clock, ack_at=10.0, report=check, step=1.0, limit=100.0)
        res = run(port, ['G1 X1', 'G1 X2'], check_mode=True, poll_status=True, poll_interval=0.2, clock=clock,
                  stall_timeout=30.0)
        self.assertEqual(res['status'], 'finished')

        # Acknowledging the last line is not a final confirmation of Check. Missing status must
        # time out without the reset that would otherwise discard a delayed controller error.
        clock = FakeClock()
        port = TimedPort(clock, ack_at=1.0, step=1.0, limit=20.0)
        res = run(port, ['G1 X1'], check_mode=True, poll_status=True, clock=clock, reply_timeout=3.0)
        self.assertEqual((res['status'], res['done']), ('timeout', 1))
        self.assertLessEqual(clock.now, 6.0)

    def test_a_status_report_with_a_bad_field_still_gives_the_state(self):
        def job(report, check_mode=True):
            clock = FakeClock()
            # 1 line fits the receive buffer: the 2nd line waits for the 1st `ok`
            port = TimedPort(clock, ack_at=5.0, report=report, step=1.0, limit=100.0, rx_size=8)
            res = run(port, ['G1 X1', 'G1 X2'], rx_size=8, check_mode=check_mode, poll_status=True,
                      poll_interval=0.2, clock=clock, stall_timeout=30.0)
            return res['status'], len(port.written)

        self.assertEqual(job(lambda now: '<Idle|MPos:nan,0,0>'), ('error', 1))
        self.assertEqual(job(lambda now: '<Check|MPos:0,0,-5|WPos:0,0,15|WCO:0,0,0>'), ('error', 1))
        self.assertEqual(job(lambda now: '<Check|Pn:P|Pn:X>'), ('error', 1))
        for check_mode in (True, False):
            self.assertEqual(job(lambda now: '<Alarm|MPos:nan,0,0>', check_mode), ('alarm', 1))
        # no readable state in check mode: nothing more is written until a Check report comes
        self.assertEqual(job(lambda now: '<?|MPos:nan,0,0>'), ('timeout', 1))
        self.assertEqual(job(lambda now: '<?|MPos:nan,0,0>' if now < 10 else '<Check|MPos:0,0,0>'), ('finished', 2))

    def test_single_block_waits_for_the_dwell_sync(self):
        # the controller reports Idle and acknowledges the block before the motion ends; only the
        # `ok` of the sync line (G4 P0, held by the controller until the motion ends) completes the block.
        # Single block switched off while the sync waits: the next line still waits for the `ok` of the sync,
        # so the acknowledgements stay in order.
        for switch_off in (False, True):
            with self.subTest(switch_off=switch_off):
                clock = FakeClock()
                motion_end = 40.0
                gate = StepGate()
                gate.release()
                written, waits, progress, replies = [], [], [], []
                pending = []

                def write(data):
                    if data == b'?':
                        replies.append(b'<Idle|MPos:0.000,0.000,0.000|FS:0,0>\r\n')
                        if clock.now >= 5.0:
                            if switch_off:
                                gate.enabled = False
                            else:
                                gate.release()
                    else:
                        written.append((data, clock.now))
                        pending.append(data)
                    return 'ok'

                def readline():
                    clock.now += 1.0
                    assert clock.now < 500.0, 'the streamer did not finish'
                    if pending and not (pending[0] == b'G4 P0\n' and clock.now < motion_end):
                        pending.pop(0)
                        return b'ok\r\n'
                    return replies.pop(0) if replies else b''

                res = stream_lines(['G1 X1', 'G1 X2'], write, readline, poll_status=True, poll_interval=0.2,
                                   clock=clock, step_gate=gate, on_step_wait=lambda i: waits.append((i, clock.now)),
                                   on_progress=lambda d, t: progress.append((d, t)), stall_timeout=100.0)
                self.assertEqual(res['status'], 'finished')
                self.assertEqual([d for d, _ in written], [b'G1 X1\n', b'G4 P0\n', b'G1 X2\n'])
                self.assertGreaterEqual(written[2][1], motion_end)
                self.assertEqual(waits, [])     # the token was there when the sync completed: no wait announced
                self.assertEqual(progress, [(1, 2), (2, 2)])
                self.assertEqual(res['done'], 2)
                self.assertFalse(pending)       # every acknowledgement was read before the end

    def test_a_lost_ok_never_moves_the_reported_line_after_the_real_one(self):
        # the ok of line 0 is lost: the ok of line 1 retires line 0, and the error of line 2 is reported at line 1.
        # The reply order is the only evidence: the reported index is never above the real one.
        written = []
        replies = [b'ok\r\n', b'error:20\r\n']

        def write(data):
            written.append(data)
            return 'ok'

        def readline():
            return replies.pop(0) if replies and len(written) >= 3 else b''
        res = stream_lines(['G1 X1', 'G1 X2', 'G1 X3'], write, readline)
        self.assertEqual(res['status'], 'error')
        self.assertEqual(res['errors'], [(1, 'error:20')])
        self.assertLessEqual(res['done'], 2)
        self.assertLessEqual(res['errors'][-1][0], 2)

    def test_external_owner_cannot_be_cancelled_in_same_report(self):
        for fields in (b'MPG:1|MPG:0', b'MPG:0|MPG:0', b'MPG:1x|MPG:0', b'SD:Pending|SD:Mounted'):
            with self.subTest(fields=fields):
                writes = []
                replies = [b'ok\n<Run|MPos:0,0,0|' + fields + b'>\n', b'ok\n']
                result = stream_lines(['G0 X1', 'G0 X2'], lambda data: writes.append(data) or 'ok',
                                      lambda: replies.pop(0), rx_size=6)
                self.assertEqual(result['status'], 'error')
                self.assertEqual(writes, [b'G0 X1\n'])

    def test_only_explicit_mpg_zero_allows_the_next_move(self):
        for value in (b'0', b'1', b'1x', b'1\x00', b'', b'0x'):
            for position in (b'0', b'nan'):
                with self.subTest(value=value, position=position):
                    writes = []
                    replies = [b'ok\n<Run|MPos:' + position + b',0,0|MPG:', value + b'>\n', b'ok\n']
                    result = stream_lines(['G0 X1', 'G0 X2'], lambda data: writes.append(data) or 'ok',
                                          lambda: replies.pop(0), rx_size=6)
                    if value == b'0':
                        self.assertEqual(writes, [b'G0 X1\n', b'G0 X2\n'])
                    else:
                        self.assertEqual(result['status'], 'error')
                        self.assertEqual(writes, [b'G0 X1\n'])

    def test_host_m6_waits_for_latest_status_to_be_idle(self):
        idle = b'<Idle|MPos:0,0,0>\n'
        for report in (b'<Run|MPos:0,0,0>', b'<Hold:0|MPos:0,0,0>', b'<Run|MPos:1,2>', b'<'):
            with self.subTest(report=report):
                replies = [b'ok\n' + idle + report + b'\n', idle]
                result = stream_lines(['G0 X1', 'M6'], lambda data: 'ok', lambda: replies.pop(0),
                                      host_tool_change=True)
                self.assertEqual(result['status'], 'tool_change')
                self.assertFalse(replies)

    def test_lost_ok_times_out_while_a_host_m6_waits(self):
        for lines in (['G0 X1', 'G0 X2'], ['G0 X1', 'M6', 'G0 X2']):
            with self.subTest(lines=lines):
                clock = FakeClock()
                port = TimedPort(clock, ack_at=None, report=lambda now: '<Idle|MPos:0.000,0.000,0.000|FS:0,0>',
                                 step=1.0, limit=200.0)
                res = stream_lines(lines, port.write, port.readline, poll_status=True, poll_interval=0.2,
                                   clock=clock, host_tool_change=True)
                self.assertEqual(res['status'], 'timeout')
                self.assertLess(clock.now, 60.0)

    def test_a_lost_status_reply_does_not_stop_polling(self):
        clock = FakeClock()
        written, queue, dropped = [], [], []

        def write(data):
            written.append(data)
            if data == b'?':
                if not dropped:
                    dropped.append(True)  # the first status reply never arrives
                else:
                    queue.append(b'<Idle|MPos:0,0,0>\n')
            else:
                queue.append(b'ok\n')
            return 'ok'

        def readline():
            clock.now += 0.1
            self.assertLess(clock.now, 100)
            return queue.pop(0) if queue else b''

        res = stream_lines(['G1 X1', 'M6'], write, readline, poll_status=True, poll_interval=0.2,
                           clock=clock, stall_timeout=5, tool_change_ack=True)
        self.assertEqual(res['status'], 'finished')
        self.assertIn(b'M6\n', written)

    def test_a_tool_state_without_a_manual_ack_clears_on_idle(self):
        clock = FakeClock()
        written, queue, notified = [], [], []

        def write(data):
            written.append(data)
            if data == b'?':
                if notified:
                    queue.append(b'<Idle|MPos:0,0,0>\n')
                    queue.append(b'ok\n')  # the M6 is acknowledged after the change
                else:
                    queue.append(b'<Tool|MPos:0,0,0>\n')
            elif data != b'M6\n':
                queue.append(b'ok\n')
            return 'ok'

        def readline():
            clock.now += 0.1
            self.assertLess(clock.now, 100)
            return queue.pop(0) if queue else b''

        res = stream_lines(['M6', 'G1 X2'], write, readline, poll_status=True, poll_interval=0.2,
                           clock=clock, stall_timeout=5,
                           on_tool_change=lambda: notified.append(True))
        self.assertEqual(res['status'], 'finished')
        self.assertEqual(notified, [True])
        self.assertIn(b'G1 X2\n', written)

    def test_all_lines_sent_in_order(self):
        lines = ['G1 X%d Y%d F100' % (i, i) for i in range(200)]
        port = FakeStreamPort()
        res = run(port, lines)
        self.assertEqual(res['status'], 'finished')
        self.assertEqual(res['done'], 200)
        self.assertEqual(res['in_flight'], 0)
        self.assertEqual([d.decode().strip() for d in port.written], lines)

    def test_buffer_is_used_and_fills_to_the_last_byte(self):
        with self.subTest(case='never_overflows_and_is_used'):
            lines = ['G1 X%d.123456 Y%d.654321 F1000' % (i, i) for i in range(100)]
            port = FakeStreamPort()
            run(port, lines)
            self.assertLessEqual(port.max_used, 127)
            self.assertGreater(port.max_used, 60)
        with self.subTest(case='fills_to_the_last_byte'):
            # 2 lines of 10 bytes fit in 20 bytes: the fill condition is 'used + len > rx_size'
            port = FakeStreamPort(rx_size=20)
            res = run(port, ['G1 X1 Y12'] * 6, rx_size=20)
            self.assertEqual(res['status'], 'finished')
            self.assertEqual(port.max_used, 20)

    def test_error_and_alarm_stop(self):
        with self.subTest(case='error_stops'):
            port = FakeStreamPort(errors={5: 'error:20', 8: 'error:33'})
            res = run(port, ['G1 X%d' % i for i in range(20)])
            self.assertEqual(res['status'], 'error')
            self.assertEqual(res['errors'], [(5, 'error:20')])
        with self.subTest(case='alarm_stops'):
            port = FakeStreamPort(alarm_at=3)
            res = run(port, ['G1 X%d' % i for i in range(10)])
            self.assertEqual(res['status'], 'alarm')

    def test_check_mode_counts_errors(self):
        port = FakeStreamPort(errors={2: 'error:20', 7: 'error:33'})
        res = run(port, ['G1 X%d' % i for i in range(10)], check_mode=True)
        self.assertEqual(res['status'], 'finished')
        self.assertEqual([e[0] for e in res['errors']], [2, 7])

    def test_check_mode_error_on_a_long_line_marks_only_that_line(self):
        bad = 'G1 X' + '1' * 122        # 127 bytes with the line end

        class LatchPort(FakeStreamPort):
            """grblHAL: after an error each line is refused until an empty line comes."""
            latched = False
            lines = []

            def write(self, data):
                for line in data.splitlines(keepends=True):
                    self.lines.append(line)
                    super().write(line)
                return 'ok'

            def readline(self):
                if not self.pending:
                    return b''
                self.pending.pop(0)
                line = self.lines.pop(0)
                if line == b'\n':
                    self.latched = False
                elif line.startswith(bad.encode()):
                    self.latched = True
                return b'error:20\r\n' if self.latched else b'ok\r\n'

        for rx_size in (127, 128):
            with self.subTest(rx_size=rx_size):
                port = LatchPort(rx_size=rx_size)       # asserts that the bytes in flight fit
                res = run(port, [bad, 'G90'], rx_size=rx_size, max_line=127, check_mode=True, error_reset=True)
                self.assertEqual((res['status'], res['done']), ('finished', 2))
                self.assertEqual([e[0] for e in res['errors']], [0])

    def test_stop_request_and_stale_at_the_first_write(self):
        with self.subTest(case='stop_request'):
            port = FakeStreamPort()
            calls = []

            def write(data):
                calls.append(data)
                if len(calls) > 3:
                    return 'cancelled'
                return port.write(data)

            res = stream_lines(['G1 X%d' % i for i in range(500)], write, port.readline)
            self.assertEqual(res['status'], 'cancelled')
            # nothing is written after the status 'cancelled'
            self.assertEqual(len(calls), 4)
            self.assertEqual(len(port.written), 3)
        with self.subTest(case='stale_at_the_first_write'):
            calls = []

            def write(data):
                calls.append(data)
                return 'stale'

            def readline():
                raise AssertionError("nothing was written, so nothing is read")

            res = stream_lines(['G1 X1', 'G1 X2'], write, readline, poll_status=True)
            self.assertEqual(res['status'], 'stale')
            self.assertEqual(res['done'], 0)
            self.assertEqual(res['in_flight'], 0)
            self.assertEqual(len(calls), 1)

    def test_port_errors_are_reported(self):
        with self.subTest(case='after_writes'):
            port = FakeStreamPort()
            calls = []

            def write(data):
                calls.append(data)
                if len(calls) == 4:
                    return 'port_error'
                return port.write(data)

            res = stream_lines(['G1 X%d' % i for i in range(20)], write, port.readline)
            self.assertEqual(res['status'], 'port_error')
            self.assertEqual(len(calls), 4)
            self.assertEqual(res['in_flight'], 3)
        with self.subTest(case='on_poll_write'):
            port = FakeStreamPort()

            def write(data):
                return 'port_error' if data == b'?' else port.write(data)

            res = stream_lines(['G1 X1'], write, port.readline, poll_status=True)
            self.assertEqual(res['status'], 'port_error')
        with self.subTest(case='readline_exception'):
            port = FakeStreamPort()

            def readline():
                raise serial.SerialException("device lost")

            self.assertEqual(stream_lines(['G1 X1'], port.write, readline)['status'], 'port_error')

            def readline_os():
                raise OSError("device lost")

            self.assertEqual(stream_lines(['G1 X1'], port.write, readline_os)['status'], 'port_error')

    def test_progress_status_and_on_line(self):
        with self.subTest(case='progress_and_status'):
            progress, status = [], []
            port = FakeStreamPort()
            run(port, ['G1 X1', 'G1 X2'], on_progress=lambda d, t: progress.append((d, t)),
                poll_status=True, poll_interval=0.0, on_status=status.append)
            self.assertEqual(progress[-1], (2, 2))
            self.assertTrue(status)
            self.assertGreaterEqual(port.polls, 1)
        with self.subTest(case='on_line_has_job_lines_and_replies_only'):
            seen = []
            port = FakeStreamPort()
            run(port, ['G1 X1', 'G1 X2'], on_line=seen.append, poll_status=True, poll_interval=0.0)
            self.assertEqual(seen.count('G1 X1'), 1)
            self.assertEqual(seen.count('G1 X2'), 1)
            self.assertEqual(seen.count('ok'), 2)
            self.assertEqual(len(seen), 4)

    def test_a_report_with_a_bad_position_still_claims_the_controller(self):
        # a bad field, and 2 reports merged by a lost line end
        for line in (b'<Run|MPos:nan,0,0|MPG:1>\r\n', b'<Run|MPos:0,0,0|MPG:1<Idle|MPos:0,0,0>\r\n'):
            class Port(FakeStreamPort):
                def write(self, data):
                    if data == b'?' and not self.status_sent:
                        self.status_sent = True
                        self.replies.append(line)
                    return super().write(data)

            with self.subTest(line=line):
                port = Port(rx_size=10)
                res = run(port, ['G1 X%d' % i for i in range(1, 7)], rx_size=10, poll_status=True)
                self.assertEqual(res['status'], 'error')
                self.assertLess(len(port.written), 6)

    def test_long_line_rejected(self):
        lines =['G1 X%d' % i for i in range(10)]
        lines[5] = 'G1 X1 ' + 'Y' * 80
        port = FakeStreamPort()
        res = run(port, lines)
        self.assertEqual(res['status'], 'line_too_long')
        self.assertEqual(res['line_index'], 5)
        # the check is before the first write
        self.assertEqual(port.written, [])
        self.assertEqual(port.polls, 0)

    def test_validate_stream_lines(self):
        self.assertIsNone(validate_stream_lines(['G1 X1', 'G' * 79]))
        self.assertEqual(validate_stream_lines(['G1 X1', 'G' * 80, 'G' * 90]), 1)
        # the limit is min(rx_size, GRBL_MAX_LINE)
        self.assertEqual(validate_stream_lines(['G1 X1 Y1'], rx_size=8), 0)
        self.assertIsNone(validate_stream_lines(['G1 X1 Y1'], rx_size=9))
        self.assertEqual(validate_stream_lines(['G' * 80], rx_size=500), 0)
        # encoded bytes, not characters
        self.assertEqual(validate_stream_lines(['(' + '\u00e9' * 40 + ')']), 0)
        self.assertEqual((GRBL_RX_BUFFER, GRBL_MAX_LINE), (127, 80))

    def test_dwell_seconds(self):
        self.assertEqual(dwell_seconds('G4 P60'), 60.0)
        self.assertEqual(dwell_seconds('G04 P0.5'), 0.5)
        self.assertEqual(dwell_seconds('g4p2.5 (wait)'), 2.5)
        self.assertEqual(dwell_seconds('G4'), 0.0)
        self.assertEqual(dwell_seconds('G1 X1 P60'), 0.0)
        self.assertEqual(dwell_seconds('G41 P60'), 0.0)
        self.assertEqual(dwell_seconds('M3 S1000'), 0.0)
        self.assertEqual(dwell_seconds('(G4 P60)'), 0.0)

    def test_dwell_when_polled(self):
        with self.subTest(case='long_dwell_polled'):
            clock = FakeClock()
            port = TimedPort(clock, ack_at=70.0, report=lambda now: '<Idle|MPos:0.000,0.000,0.000|FS:0,0>')
            res = run(port, ['G4 P60'], clock=clock, stall_timeout=30.0, poll_status=True)
            self.assertEqual(res['status'], 'finished')
        with self.subTest(case='dwell_extension_is_set_once_when_polled'):
            clock = FakeClock()
            port = TimedPort(clock, report=lambda now: '<Idle|MPos:0.000,0.000,0.000|FS:0,0>')
            res = run(port, ['G4 P60'], clock=clock, stall_timeout=30.0, poll_status=True)
            self.assertEqual(res['status'], 'timeout')
            self.assertGreater(clock.now, 90.0)
            self.assertLessEqual(clock.now, 93.0)

    def test_dwell_when_not_polled(self):
        with self.subTest(case='long_dwell_not_polled'):
            clock = FakeClock()
            port = TimedPort(clock, ack_at=70.0)
            res = run(port, ['G4 P60'], clock=clock, stall_timeout=30.0, poll_status=False)
            self.assertEqual(res['status'], 'finished')
            self.assertEqual(port.polls, 0)
            clock = FakeClock()
            port = TimedPort(clock, ack_at=100.0)
            res = run(port, ['G4 P60'], clock=clock, stall_timeout=30.0, poll_status=False)
            self.assertEqual(res['status'], 'timeout')
            self.assertGreater(clock.now, 90.0)
            self.assertLessEqual(clock.now, 92.0)
        with self.subTest(case='dwell_starts_when_the_g4_is_the_oldest_line'):
            # not polled: line 0 is acknowledged at 20 s, then the G4 gets its 60 s from that time
            clock = FakeClock()

            class Port(TimedPort):
                def readline(self):
                    self.clock.now += self.step
                    assert self.clock.now <= self.limit, "the streamer did not time out"
                    if self.pending and self.clock.now in (20.0, 100.0):
                        self.pending.pop(0)
                        return b'ok\r\n'
                    return b''

            res = run(Port(clock), ['G1 X1', 'G4 P60'], clock=clock, stall_timeout=30.0, poll_status=False)
            self.assertEqual(res['status'], 'finished')


class TestStallDetection(unittest.TestCase):
    def test_stall_times_out(self):
        with self.subTest(case='timeout_waits_for_stall_timeout'):
            clock = FakeClock()
            port = TimedPort(clock)
            res = run(port, ['G1 X1'], clock=clock, stall_timeout=30.0)
            self.assertEqual(res['status'], 'timeout')
            self.assertEqual(res['in_flight'], 1)
            self.assertGreater(clock.now, 30.0)
            self.assertLessEqual(clock.now, 32.0)
        with self.subTest(case='idle_status_does_not_refresh_stall'):
            # an Idle report is not progress
            for report in (lambda now: '<Idle|MPos:0.000,0.000,0.000|FS:0,0>',):
                clock = FakeClock()
                port = TimedPort(clock, report=report)
                res = run(port, ['G1 X1'], clock=clock, stall_timeout=30.0, poll_status=True)
                self.assertEqual(res['status'], 'timeout')
                self.assertLessEqual(clock.now, 33.0)
        with self.subTest(case='silent_port_times_out_early'):
            # a silent port: no line of any kind for reply_timeout s gives a timeout, long before stall_timeout
            clock = FakeClock()
            port = TimedPort(clock)
            res = run(port, ['G1 X1'], clock=clock, stall_timeout=30.0, poll_status=True)
            self.assertEqual(res['status'], 'timeout')
            self.assertGreater(clock.now, 5.0)
            self.assertLessEqual(clock.now, 7.0)

    def test_stream_activity_keeps_it_alive(self):
        with self.subTest(case='run_without_motion_is_not_a_stall'):
            # a status report with the state Run means the controller is alive, also if the position is the same
            clock = FakeClock()
            port = TimedPort(clock, ack_at=60.0, report=lambda now: '<Run|MPos:5.000,0.000,0.000|FS:500,0>')
            res = run(port, ['G1 X1'], clock=clock, stall_timeout=30.0, poll_status=True)
            self.assertEqual(res['status'], 'finished')
            self.assertGreaterEqual(clock.now, 60.0)
        with self.subTest(case='moving_run_refreshes_stall'):
            clock = FakeClock()
            port = TimedPort(clock, ack_at=100.0, report=lambda now: '<Run|MPos:%.3f,0.000,0.000|FS:500,0>' % now)
            res = run(port, ['G1 X500'], clock=clock, stall_timeout=30.0, poll_status=True)
            self.assertEqual(res['status'], 'finished')
        with self.subTest(case='hold_refreshes_stall'):
            for state in ('Hold:0', 'Door:1', 'Jog', 'Home'):
                clock = FakeClock()
                port = TimedPort(clock, ack_at=100.0, report=lambda now, s=state: '<%s|MPos:0.000,0.000,0.000>' % s)
                res = run(port, ['G1 X1'], clock=clock, stall_timeout=30.0, poll_status=True)
                self.assertEqual(res['status'], 'finished', state)


if __name__ == '__main__':
    unittest.main()
