import itertools
import time
import unittest

from appPlugins.ToolGcodeSender.SenderSimulation import speed_multiplier
from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
from tests.test_levelling_tool import fake_job


class TestVirtualGrbl(unittest.TestCase):

    def make_port(self, clock=lambda: 0.0):
        port = VirtualGrblPort(clock=clock)
        self.addCleanup(port.close)
        port.reset_input_buffer()       # the banner
        return port

    def test_speed_uses_integer_steps_then_a_linear_upper_range(self):
        self.assertEqual([speed_multiplier(n) for n in range(25, 35)], list(range(1, 11)))
        self.assertEqual(speed_multiplier(67), 55)
        self.assertAlmostEqual(speed_multiplier(35) - speed_multiplier(34),
                               speed_multiplier(100) - speed_multiplier(99))

    def test_motion_pause_speed_and_replies(self):
        now = [0.0]
        controller = self.make_port(lambda: now[0])
        controller.write(b'G21 G90 G1 X60 F60\n')
        controller.advance()
        now[0] = 10
        controller.advance()
        self.assertAlmostEqual(controller.position[0], 10)
        controller.set_paused(True)
        now[0] = 20
        controller.advance()
        held = controller.position[0]
        self.assertAlmostEqual(held, 10, delta=0.01)    # the braking distance
        now[0] = 25
        controller.advance()
        self.assertEqual(controller.position[0], held)
        controller.set_speed(100)
        controller.set_paused(False)
        now[0] = 25.5
        controller.advance()
        self.assertAlmostEqual(controller.position[0], 60)
        self.assertEqual(controller.readline(), b'ok\n')
        controller.write(b'?')
        self.assertIn(b'<Idle|MPos:60.000,0.000,0.000', controller.readline())

    def test_stop_cancels_pending_motion(self):
        now = [0.0]
        controller = self.make_port(lambda: now[0])
        controller.write(b'G1 X100 F1\n')
        controller.stop()
        now[0] = 60
        controller.advance()
        self.assertEqual(controller.position, (0, 0, 0))
        self.assertEqual(controller.readline(), b'')

    def test_arc_interpolates_and_unsupported_motion_is_rejected(self):
        import math
        with self.subTest(case='arc_interpolation_and_unsupported_motion'):
            now = [0.0]
            controller = self.make_port(lambda: now[0])
            controller.write(b'G2 X2 Y0 I1 J0 F60\n')
            controller.advance()
            now[0] = math.pi / 2
            controller.advance()
            self.assertAlmostEqual(controller.position[0], 1)
            self.assertAlmostEqual(controller.position[1], 1)
            now[0] = math.pi
            controller.advance()
            self.assertEqual(controller.readline(), b'ok\n')
            controller.write(b'G5 X1\n')
            self.assertEqual(controller.readline(), b'error:20\n')
        with self.subTest(case='units_relative_arc_and_dwell'):
            now = [0.0]
            controller = self.make_port(lambda: now[0])
            for command, seconds in ((b'G20 G91 G1 X1 F60\n', 1),
                                     (b'G21 G90 G3 X0 Y25.4 I-25.4 J0 F60\n', 40),
                                     (b'G4 P2\n', 2)):
                controller.write(command)
                controller.advance()
                now[0] += seconds
                controller.advance()
                self.assertEqual(controller.readline(), b'ok\n')
            self.assertAlmostEqual(controller.position[0], 0)
            self.assertAlmostEqual(controller.position[1], 25.4)

    def test_streamer_uses_virtual_replies(self):
        from appPlugins.Common.grbl.grbl_client import stream_lines
        from appPlugins.ToolGcodeSender.SenderSimulation import SimulationController
        for backend in ('virtual_grbl', 'virtual_grblhal'):
            controller = SimulationController(backend)
            self.addCleanup(controller.close)
            now = [0.0]
            controller.port.clock = lambda: now[0]
            program = ['G0 X50', 'G1 X60 F60', 'G2 X62 I1', 'G3 X64 I1']
            def read():
                line = controller.readline()
                if not line:
                    now[0] += 1
                return line
            accepted = []
            result = stream_lines(program, controller.write, read, clock=lambda: now[0],
                                  on_progress=lambda done, total: accepted.append(now[0]))
            self.assertEqual(result['status'], 'finished')
            self.assertEqual(result['done'], 4)
            # GRBL: an arc has 24 chords, its ok comes when the last one is in the 15 blocks; grblHAL has 100 blocks
            self.assertEqual(accepted, [0, 0, 13, 16] if backend == 'virtual_grbl' else [0] * 4)
            states = []
            def observe(kind, report):
                if kind == 'status':
                    states.append(report['state'])
                    now[0] += 10
            self.assertTrue(controller.wait_idle(observe))
            self.assertEqual([state for i, state in enumerate(states) if state not in states[:i]], ['Run', 'Idle'])
            self.assertEqual(controller.position, (64, 0, 0))
            # a job longer than the queue, with lines that wait for its end
            program = ['G91 F600'] + ['G1 X1', 'G1 Y.5'] * 30 + ['M3 S100', 'G1 Z-1', 'G4 P1', 'G92 X0', 'M5'] + [
                'G1 X-.5'] * 40
            result = stream_lines(program, controller.write, read, clock=lambda: now[0])
            self.assertEqual((result['status'], result['done']), ('finished', len(program)))
            self.assertTrue(controller.wait_idle(observe))
            self.assertEqual(controller.position, (74, 15, -1))

    def test_virtual_probe_reports_contact_in_mm_for_inch_commands(self):
        from collections import deque
        now = [0.0]
        controller = self.make_port(lambda: now[0])
        controller.position = (0, 0, 1)
        controller.probe_heights = deque([0.25])
        controller.write(b'G20 G90 G38.2 Z-0.1 F6\n')
        controller.advance()
        now[0] = 10
        controller.advance()
        self.assertEqual(controller.last_probe, (0, 0, 0.25))
        self.assertEqual(controller.readline(), b'[PRB:0.000,0.000,0.250:1]\n')
        self.assertEqual(controller.readline(), b'ok\n')

    def test_axis_words_after_g80_are_error_31(self):
        controller = self.make_port()
        controller.write(b'G80\n')
        controller.advance()
        controller.write(b'X10\n')
        controller.advance()
        replies = [controller.readline(), controller.readline()]
        self.assertIn(b'error:31\n', replies)
        self.assertEqual(controller.position, (0, 0, 0))

class TestVirtualBackends(unittest.TestCase):
    def test_predefined_machine_positions_and_intermediate_rapid(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
        for hal in (False, True):
            now = [0.0]
            port = VirtualGrblPort(grblhal=hal, clock=lambda: now[0])
            self.addCleanup(port.close)
            port.readlines()
            port.write(b'G0 X10 Y5\nG28.1\nG0 X0 Y2\nG30.1\nG92 X-10\n')
            now[0] += 10
            self.assertEqual(port.readlines(), [b'ok\n'] * 5)
            # Work X10 is machine X20. At 3000 mm/min the first leg takes .4 s.
            port.write(b'G28 X10\n')
            now[0] += .4
            self.assertEqual(port.readlines(), [b'ok\n'])
            self.assertAlmostEqual(port.position[0], 20)
            now[0] += 1
            self.assertEqual(port.readlines(), [])
            self.assertEqual(port.position, (10, 2, 0))
            for block, end in ((b'G28', (10, 5, 0)), (b'G30', (0, 2, 0))):
                port.write(block + b'\n')
                now[0] += 1
                self.assertEqual(port.readlines(), [b'ok\n'])
                self.assertEqual(port.position, end)

    def test_rejected_axis_blocks_do_not_move_or_change_modes(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
        now = [0.0]
        port = VirtualGrblPort(clock=lambda: now[0])
        self.addCleanup(port.close)
        port.readlines()
        for cmd in (b'G2 Z1 I1 F60', b'G49 G0 X4', b'G92', b'G1', b'$J=X1 F60 S99',
                    b'G80 G10 L2 P1 X4', b'G2 I1 F60', b'G0 X1 T256'):
            with self.subTest(cmd=cmd):
                port.write(cmd + b'\n$G\n')
                now[0] += 100
                reply = b''.join(port.readlines())
                self.assertIn(b'error:', reply)
                self.assertIn(b'G0 G54 G17 G21 G90 G94', reply)
                self.assertEqual(port.position, (0, 0, 0))

    def test_tool_feed_and_machine_override_transcript(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
        now = [0.0]
        port = VirtualGrblPort(clock=lambda: now[0])
        self.addCleanup(port.close)
        port.write(b'T7.9\n$G\nG93 G1 X2 F2\nM5\n$G\nG91 G53 G0 X3\nX2\n')
        now[0] += 100
        reply = b''.join(port.readlines())
        self.assertNotIn(b'error:', reply)
        self.assertIn(b'T7 F0', reply)
        self.assertIn(b'T0 F0', reply)
        self.assertEqual(port.position, (5, 0, 0))

    def test_probe_interpolates_all_axes_at_injected_contact(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
        now = [0.0]
        port = VirtualGrblPort(clock=lambda: now[0])
        self.addCleanup(port.close)
        port.probe_heights.append(-1)
        port.write(b'G38.2 X4 Y2 Z-4 F60\n')
        now[0] += 10
        replies = b''.join(port.readlines())
        self.assertIn(b'[PRB:1.000,0.500,-1.000:1]', replies)
        for value, expected in zip(port.position, (1.002222, .501111, -1.002222)):  # it brakes past the contact
            self.assertAlmostEqual(value, expected, places=5)

    def test_grblhal_settings_dump_matches_blackpill_excerpt(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
        # Literal $$ rows from https://github.com/grblHAL/STM32F4xx/issues/15
        # Set the differing sample values in RAM; they aren't virtual defaults.
        port = VirtualGrblPort(grblhal=True)
        self.addCleanup(port.close)
        port.readlines()
        port.write(b'$30=1000\n$100=250\n$110=500\n$120=10\n')
        self.assertEqual(port.readlines(), [b'ok\n'] * 4)
        port.write(b'$$\n')
        rows = b''.join(port.readlines()).splitlines()
        observed = b'''$0=10.0
$1=25
$11=0.010
$12=0.002
$24=25.0
$25=500.0
$26=250
$27=1.000
$30=1000.000
$31=0.000
$100=250.000
$110=500.000
$120=10.000
$130=200.000'''.splitlines()
        keys = {row.partition(b'=')[0] for row in observed}
        self.assertEqual([row for row in rows if row.partition(b'=')[0] in keys], observed)

    def test_virtual_identity_and_system_errors(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
        for hal in (False, True):
            with self.subTest(hal=hal):
                port = VirtualGrblPort(grblhal=hal)
                self.addCleanup(port.close)
                self.assertIn(b'virtual', port.readline())
                port.write(b'$I\n')
                info = b''.join(port.readlines())
                self.assertIn(b'1.1f.20261129:' if hal else b'1.1h.20190825:', info)
                self.assertIn(b'virtual', info)
                self.assertEqual(b'[AXS:' in info, hal)
                port.write(b'$I+\n')
                extended = port.readlines()
                if hal:
                    self.assertIn(b'[AXS:3:XYZ]\n', extended)
                    self.assertIn(b'[FIRMWARE:grblHAL]\n', extended)
                    self.assertNotIn(b'PROBE', b''.join(extended))
                else:
                    self.assertEqual(extended, [b'error:3\n'])
                port.write(b'$13=bad\n$13=-1\n$22=0\n$H\n$G\n')
                replies = port.readlines()
                self.assertEqual(replies[:4], [b'error:2\n', b'error:4\n', b'ok\n', b'error:5\n'])
                self.assertEqual(replies[-1], b'ok\n')
                port.write(b'$\n$13\n')
                replies = port.readlines()
                self.assertTrue(replies[0].startswith(b'[HLP:'))
                self.assertEqual(replies[2:], [b'$13=0\n', b'ok\n'] if hal else [b'error:3\n'])
                port.write(b'G92 X1\nG28.1\nG30.1\n$#\n')
                params = port.readlines()
                # Shapeoko 1, Uno Rev 3, stock 1.1h.20190825 (OPT:V,15,128), $13=0:
                # https://github.com/winder/Universal-G-Code-Sender/issues/2598#issuecomment-2329573798
                # The operator's $# ends with these fixed-width metric records, then ok.
                if not hal:
                    self.assertEqual(params[-3:], [b'[TLO:0.000]\n', b'[PRB:0.000,0.000,0.000:0]\n', b'ok\n'])
                for code in (28, 30):
                    zero = b'0.000000' if hal else b'0.000'
                    self.assertIn(b'[G%d:%s,%s,%s]\n' % (code, zero, zero, zero), params)

    def test_sparse_status_and_realtime_framing(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
        for hal in (False, True):
            with self.subTest(hal=hal):
                port = VirtualGrblPort(grblhal=hal)
                self.addCleanup(port.close)
                port.readline()
                port.write(b'G10 L2 P1 X2\n$10=' + (b'104' if hal else b'0') + b'\n')
                self.assertEqual(port.readlines(), [b'ok\n'] * 2)
                port.write(b'???')
                reports = port.readlines()
                self.assertTrue(all(b'|WPos:-2.' in row for row in reports))
                self.assertNotIn(b'|Ov:', reports[-1])
                self.assertNotIn(b'|WCO:', reports[-1])
                port.write(b'$\xb7G\n')
                gc, ack = port.readlines()
                self.assertTrue(gc.startswith(b'[GC:'))
                self.assertEqual(ack, b'ok\n')
                port.write(b'\x91\x98\x87' if hal else b'\x91?')
                report, = port.readlines()
                self.assertIn(b'Ov:110,5,100' if hal else b'Ov:110,100,100', report)
                if hal:
                    self.assertIn(b'|WCO:', report)
                    port.write(b'$10=0\n')
                    port.readlines()
                    port.write(b'\x80')
                    self.assertNotIn(b'|FS:', port.readline())

    def test_inch_report_tool_offset_and_check_cleanup(self):
        from appPlugins.ToolGcodeSender.SenderSimulation import SimulationController
        controller = SimulationController('virtual_grbl')
        self.addCleanup(controller.close)
        controller.set_speed(100)
        controller.write(b'$13=1\nG43.1 Z25.4\nG0 Z0\n')
        reports = []
        self.assertTrue(controller.wait_idle(lambda kind, data: reports.append((kind, data))))
        self.assertAlmostEqual(controller.position[2], 25.4)
        offsets = [data['wco'] for kind, data in reports if kind == 'status' and 'wco' in data]
        self.assertAlmostEqual(offsets[-1][2], 25.4)
        controller.write(b'$C\nG49\nG38.2 Z-1 F10\n')
        self.assertNotIn(b'error:', b''.join(controller.port.readlines()))
        controller.exit_check()
        controller.write(b'?')
        self.assertIn(b'<Idle|MPos:0.0000,0.0000,1.0000|', controller.readline())

        # Recreate the -2 mm work offset in https://github.com/gnea/grbl/issues/909.
        controller.write(b'G49\nG21 G10 L2 P1 X-2 Y-2 Z-2\nG0 X-100 Y0 Z0\n')
        self.assertTrue(controller.wait_idle(lambda kind, data: None))
        controller.write(b'?')
        self.assertIn(b'|MPos:-4.0158,-0.0787,-0.0787|', controller.readline())
        controller.write(b'G20 G10 L2 P2 X0.03125 Y-0.03125\n$#\n')
        params = controller.port.readlines()
        # Synthetic halfway case: stock printFloat rounds the magnitude up.
        self.assertIn(b'[G55:0.0313,-0.0313,0.0000]\n', params)
        # Woodpecker $# tail: https://github.com/Denvi/Candle/issues/227#issuecomment-383334456
        self.assertEqual(params[-3:], [b'[TLO:0.0000]\n', b'[PRB:0.0000,0.0000,0.0000:0]\n', b'ok\n'])
        controller.write(b'$13=0\nG20 G43.1 Z1\n$#\n')
        self.assertIn(b'[TLO:25.400]\n', controller.port.readlines())

    def test_numeric_motion_validation_and_planes(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
        now = [0.0]
        port = VirtualGrblPort(clock=lambda: now[0])
        self.addCleanup(port.close)
        def block(text, seconds=100):
            port.write(text.encode() + b'\n')
            now[0] += seconds
            port.advance()
            return port.readlines()
        self.assertIn(b'error:22\n', block('G1 X1'))   # gnea gcode.c: undefined feed rate
        self.assertIn(b'error:28\n', block('G4'))      # P word missing
        self.assertIn(b'error:4\n', block('G4 P-1'))   # negative value
        self.assertIn(b'ok\n', block('F0'))
        self.assertIn(b'error:22\n', block('G1 Z1'))
        self.assertIn(b'ok\n', block('G61 G0 X.000001'))
        self.assertEqual(port.position[0], .000001)
        block('G0 X0')
        self.assertIn(b'error:33\n', block('G3 X2.009 I1 F60'))
        self.assertIn(b'ok\n', block('G3 X200.02 I100 F600'))
        block('G0 X0')
        self.assertIn(b'ok\n', block('G18 G93 G2 Z2 K1 F2', 15))
        self.assertAlmostEqual(port.position[0], 1)
        self.assertAlmostEqual(port.position[2], 1)
        now[0] += 15
        self.assertNotIn(b'ok\n', port.readlines())
        self.assertEqual(port.position, (0, 0, 2))
        self.assertIn(b'error:22\n', block('G1 Z0'))

    def test_check_probe_reset_and_program_end(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
        now = [0.0]
        port = VirtualGrblPort(clock=lambda: now[0])
        self.addCleanup(port.close)
        port.probe_heights.extend((-.25, -.75))
        port.write(b'G10 L2 P2 X3\nG20 G91 G55\n$C\nG21 G38.2 Z-1 F10\nZ-1\n$C\n')
        replies = b''.join(port.readlines())
        port.write(b'$G\n')   # the exit of $C is a reset: lines behind it in the buffer are lost
        replies += b''.join(port.readlines())
        self.assertNotIn(b'error:', replies)
        self.assertIn(b'G0 G54 G17 G21 G90 G94', replies)
        self.assertEqual(port.position, (0, 0, 0))
        port.write(b'G38.2 Z-1 F60\nZ-1\n')
        now[0] += 2
        self.assertEqual(b''.join(port.readlines()).count(b'[PRB:'), 2)
        self.assertAlmostEqual(port.position[2], -.755)    # 0.005 mm of braking past the contact
        for end in (b'M2', b'M30'):
            port.write(b'G20 G91 G55 G18 G93 M3 M8\n' + end + b'\n$G\n$#\n')
            replies = b''.join(port.readlines())
            self.assertIn(b'G1 G54 G17 G20 G90 G94 M5 M9', replies)
            self.assertIn(b'[G55:3.000,', replies)
        for hal in (False, True):
            with self.subTest(check_mode_stored_positions_hal=hal):
                port, send = self._ports(hal)
                send('G10 L2 P1 X3')
                send('$C')
                send('G0 X7')
                send('G10 L2 P2 X5')
                send('G28.1')
                send('$C')
                reply = send('$#')
                self.assertRegex(reply, r'\[G55:5\.0+,')
                self.assertRegex(reply, r'\[G28:10\.0+,')

    def test_grbl_protocol_motion_and_rejection_are_memory_only(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
        for backend in ('virtual_grbl', 'virtual_grblhal'):
            with self.subTest(backend=backend):
                now = [0.0]
                port = create_virtual_port(backend, clock=lambda: now[0])
                self.addCleanup(port.close)
                self.assertIn(b'Grbl', port.readline())
                port.write(b'$I\n')
                identity = port.readlines()
                self.assertTrue(any(b'[VER:' in line for line in identity))
                port.write(b'G10 L2 P1 X10\nG20 G90 G1 X')
                port.write(b'1 F60\n')
                port.advance()
                now[0] = 2
                port.advance()
                self.assertAlmostEqual(port.position[0], 35.4)
                port.readlines()
                port.write(b'G21 G91 G999 X100\n')
                self.assertTrue(any(b'error:' in line for line in port.readlines()))
                port.write(b'$G\n')
                self.assertTrue(any(b'G20 G90' in line for line in port.readlines()))
                port.write(b'IN;PA100,200;\n')
                self.assertTrue(any(b'error:' in line for line in port.readlines()))
                port.write(b'\nG21 G91 G1 X100 F60\n')     # the empty line ends the error block of grblHAL
                port.advance()
                port.write(b'!')
                now[0] += 10
                port.advance()
                # braking from 1 mm/s at $120 = 100 mm/s2: 0.01 s, 0.005 mm
                self.assertAlmostEqual(port.position[0], 35.405)
                port.write(b'~')
                now[0] += 1
                port.advance()
                self.assertAlmostEqual(port.position[0], 36.405)
                port.write(b'\x18')
                self.assertFalse(port.commands)
                self.assertIsNone(port.active)
                port.readlines()
                port.write(b'$H\n')
                now[0] += 60
                port.write(b'$J=G21 G91 Z2 F600\n')
                port.write(b'?')
                self.assertIn(b'<Jog|', b''.join(port.readlines()))
                now[0] += 1
                port.advance()
                self.assertEqual(port.position, (-1, -1, 1))   # homing ends at the pull-off ($27)
                port.readlines()
                port.probe_heights.append(0.25)
                port.write(b'G21 G91 G38.2 Z-2 F600\n')
                now[0] += 1
                port.advance()
                self.assertEqual(port.position, (-1, -1, -.25))    # 0.5 mm of braking past the contact
                expected = (b'[PRB:-1.000,-1.000,0.250:1]\n' if backend == 'virtual_grbl' else
                            b'[PRB:-1.000000,-1.000000,0.250000:1]\n')
                self.assertIn(expected, port.readlines())
                fresh = create_virtual_port(backend)
                self.addCleanup(fresh.close)
                self.assertEqual(fresh.position, (0, 0, 0))

    def test_grblhal_tool_change_and_live_override(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
        now = [0.0]
        port = create_virtual_port('virtual_grblhal', clock=lambda: now[0])
        self.addCleanup(port.close)
        port.readline()
        port.write(b'T2 M6 M64 P9\n')
        rejected = b''.join(port.readlines())
        self.assertIn(b'error:', rejected)
        self.assertNotIn(b'Confirm virtual tool', rejected)
        port.write(b'\n')
        port.readlines()
        port.write(b'T2 M6\n')
        self.assertIn(b'ok\n', port.readlines())
        port.write(b'?')
        self.assertIn(b'<Tool|', port.readline())
        port.write(b'\xa3$G\n')
        self.assertTrue(any(b'[GC:' in line for line in port.readlines()))
        port.write(b'~M64 P1\nG1 X60 F60\n')
        now[0] = 10
        port.advance()
        self.assertAlmostEqual(port.position[0], 10)
        port.write(b'\x91')
        now[0] = 20
        port.advance()
        self.assertAlmostEqual(port.position[0], 21)
        self.assertTrue(port.outputs[1])
        port.write(b'\x18\x87')
        self.assertIn(b'<Alarm:3|', b''.join(port.readlines()))     # report.c: 0x87 shows the alarm number
        port.write(b'G0 X0\n')
        self.assertIn(b'error:', b''.join(port.readlines()))
        port.write(b'$X\n$C\nG90 G1 X1 Y0 F60\nG3 X0 Y1 I-1 J0\n$C\n')
        self.assertEqual(port.position[0], 21)
        replies = port.readlines()
        port.write(b'$G\n')
        replies += port.readlines()
        self.assertFalse(any(b'error:' in line for line in replies))
        self.assertTrue(any(b'G21 G90' in line for line in replies))

    def test_soft_reset_alarm_only_in_motion_and_before_banner(self):
        # GRBL 1.1: mc_reset raises ALARM:3 only in motion (not after a complete hold);
        # protocol.c prints the alarm, then main.c prints the banner.
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
        for backend in ('virtual_grbl', 'virtual_grblhal'):
            for hold in (False, True):
                with self.subTest(backend=backend, hold=hold):
                    now = [0.0]
                    port = create_virtual_port(backend, clock=lambda: now[0])
                    self.addCleanup(port.close)
                    banner = port.readline()
                    port.write(b'G1 X100 F600\n')
                    now[0] += 1
                    if hold:
                        port.write(b'!')
                        now[0] += 1     # the deceleration ends: Hold:0
                    port.readlines()
                    port.write(b'\x18')
                    replies = port.readlines()
                    if hold:
                        self.assertEqual(replies, [banner])
                    else:
                        self.assertEqual(replies[:2], [b'ALARM:3\n', banner])
                        port.write(b'G0 X0\n')
                        self.assertTrue(any(b'error:' in line for line in port.readlines()))
                        port.write(b'$H\n')
                        now[0] += 60
                        self.assertEqual(port.readlines(), [b'ok\n'])
                    port.write(b'G1 X1 F600\n')
                    now[0] += 1
                    port.write(b'?')
                    replies = b''.join(port.readlines())
                    self.assertIn(b'ok\n', replies)
                    self.assertIn(b'<Idle|', replies)

    def test_lines_sent_in_feed_hold_run_after_resume(self):
        # GRBL 1.1 protocol.c: a hold suspends the main program; lines wait, no error.
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
        for backend in ('virtual_grbl', 'virtual_grblhal'):
            with self.subTest(backend=backend):
                now = [0.0]
                port = create_virtual_port(backend, clock=lambda: now[0])
                self.addCleanup(port.close)
                port.readline()
                port.write(b'G21 G90 G1 X10 F600\n')
                now[0] += .5
                port.write(b'!')
                port.write(b'G1 X20\n$G\n?')
                held = b''.join(port.readlines())
                self.assertNotIn(b'error:', held)
                self.assertIn(b'<Hold:1', held)
                now[0] += 1
                port.write(b'~')
                now[0] += 5
                port.write(b'?')
                replies = port.readlines()
                self.assertNotIn(b'error:', b''.join(replies))
                self.assertEqual(held.count(b'ok\n') + replies.count(b'ok\n'), 3)
                self.assertIn(b'<Idle|MPos:20.000', replies[-1])

    def test_grblhal_tool_state_allows_jog_and_touch_off_after_ack(self):
        # grblHAL: $J allowed in STATE_TOOL_CHANGE; $TLR no state check; $TPW needs $341=1 (else
        # Status_InvalidStatement 3); motion other than jog gives 40. Before 0xA3 no line is read.
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
        now = [0.0]
        port = create_virtual_port('virtual_grblhal', clock=lambda: now[0])
        self.addCleanup(port.close)
        port.readline()
        port.write(b'G21 G90\nT2 M6\nG1 X5 F600\n')
        now[0] += 1
        port.write(b'?')
        self.assertIn(b'<Tool|', port.readlines()[-1])
        port.write(b'$G\n')
        self.assertEqual(port.readlines(), [])      # it waits with the job lines
        port.write(b'\x83')
        self.assertTrue(port.readline().startswith(b'[GC:'))
        port.write(b'\xa3$J=G91 X1 F600\n')
        now[0] += 1
        port.write(b'$TLR\n$TPW\n\nG43.1 Z1\nG0 X3\n$#\n')
        replies = port.readlines()
        self.assertEqual([line for line in replies if line.startswith(b'error:')],
                         [b'error:3\n', b'error:40\n'])
        self.assertIn(b'[TLO:1]\n', replies)
        port.write(b'?')
        self.assertIn(b'<Tool|MPos:1.000000,', port.readline())
        port.write(b'$J=G91 X10 F600\n')
        now[0] += 0.5
        port.write(b'~?')                           # Cycle Start does not end a jog
        self.assertIn(b'<Jog|', b''.join(port.readlines()))
        now[0] += 2
        port.write(b'?')
        self.assertIn(b'<Tool|MPos:11.000000,', port.readline())
        port.write(b'~')
        now[0] += 5
        port.write(b'?')
        replies = port.readlines()
        self.assertEqual(replies[0], b'ok\n')
        self.assertIn(b'<Idle|MPos:5.000000,', replies[-1])

    def _ports(self, hal):
        from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
        now = [0.0]
        port = VirtualGrblPort(grblhal=hal, clock=lambda: now[0])
        port.readlines()

        def send(text, seconds=0.0):
            port.write(text if isinstance(text, bytes) else (text + '\n').encode())
            now[0] += seconds
            return b''.join(port.readlines()).decode()
        return port, send

    def test_axis_rate_spindle_range_and_reported_feed(self):
        for hal in (False, True):
            port, send = self._ports(hal)
            send('$110=60')
            send('$30=1000')
            send('M3 S8000')
            send('G1 X10 F6000', 5)
            self.assertAlmostEqual(port.position[0], 5)
            self.assertIn('FS:60,1000', send(b'?'))
            send(b'\x91\x91', 1)                        # 120 % stays at the axis limit
            self.assertAlmostEqual(port.position[0], 6)
            send('', 10)
            send('G20 F10')
            self.assertIn(' F254 S8000]', send('$G'))   # the report units, not G20
            send('$13=1')
            self.assertIn(' F10 ', send('$G'))
            send('$13=0')
            send('G93')
            send('G94 F10')                             # gnea does not convert this F from inches, grblHAL does
            self.assertIn(' F254 ' if hal else ' F10 ', send('$G'))
            self.assertEqual(send(b'G4\x01 P0\n'), 'ok\n')  # a control byte is dropped
            send(b'!')
            self.assertIn(',1000', send(b'?'))
            send(b'\x9e')                               # spindle stop, in a hold only
            self.assertIn('FS:0,0', send(b'?'))
            send(b'~', 5)
            self.assertIn('FS:0,1000', send(b'?'))
            send('$J=G91 X1 F600')
            send(b'\xa0')                               # grblHAL: no coolant toggle in Jog
            self.assertEqual(' M8 ' in send('$G'), not hal)
            send('M9', 30)
            self.assertEqual(send('$2=1'), 'ok\n')
            self.assertEqual(send('/G4 P0'), 'ok\n')
            # gnea and grblHAL mc_arc: an end within 5E-7 rad of the start is a full turn
            send('G21 G90 G0 X0 Y0', 100)
            send('G3 X0 Y0.000001 I-10 F600')
            send('', 10)
            self.assertLess(port.position[0], -5)

    def test_grblhal_stop_bytes_m61_and_warm_reset(self):
        port, send = self._ports(True)
        self.assertEqual(send('M61 Q5'), 'ok\n')
        self.assertIn(' T5 ', send('$G'))
        send('T7')
        self.assertIn(' T5 ', send('$G'))               # T only prepares the tool
        self.assertIn('$110=', send('$+'))
        send('G43.1 Z2')
        send('G92 X4')
        send(b'\x18')
        self.assertEqual((port.tlo, port.g92[0]), (2.0, -4.0))
        send('M3 S100 G1 X100 F600', 1)
        send('G0 X0')
        send('T9')
        self.assertIn('[MSG:Stop]', send(b'\x19', .5))
        self.assertEqual(port.selected_tool, 5)         # the prepared tool is forgotten
        self.assertIn('<Idle', send(b'?'))
        self.assertTrue(5 < port.position[0] < 15)
        self.assertIn(' M5 ', send('$G'))               # the next line is answered
        send('G1 X100 F600', 1)
        self.assertIn('ALARM:10', send(b'\x9f'))
        place = port.position
        self.assertIn('error:', send('G0 X0', 5))
        self.assertEqual(port.position, place)
        self.assertIn('Grbl', send(b'\x18'))

    def test_work_position_reports_give_the_machine_position(self):
        from appPlugins.ToolGcodeSender.SenderSimulation import SimulationController
        controller = SimulationController('virtual_grbl')
        self.addCleanup(controller.close)
        self.assertNotIn('mpos', controller.parse_status('<Idle|WPos:1,2,3|FS:0,0>'))
        self.assertEqual(controller.parse_status('<Idle|WPos:1,2,3|FS:0,0|WCO:10,0,0>')['mpos'], (11, 2, 3))
        report = controller.parse_status('<Idle|WPos:2,2,3|FS:0,0>')
        self.assertEqual((report['mpos'], report['wco']), ((12, 2, 3), (10, 0, 0)))

    def test_optional_stop_m1(self):
        # GRBL 1.1 gcode.c: "Optional stop not supported. Ignore."; grblHAL pauses only when
        # optional stop is on (realtime toggle 0x88, off at power-up).
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
        for backend, toggle, pauses in (('virtual_grbl', b'\x88', False), ('virtual_grblhal', b'', False),
                                        ('virtual_grblhal', b'\x88', True)):
            with self.subTest(backend=backend, toggle=toggle):
                now = [0.0]
                port = create_virtual_port(backend, clock=lambda: now[0])
                self.addCleanup(port.close)
                port.readline()
                port.write(toggle + b'M1\nG1 X1 F600\n')
                now[0] += 1
                port.write(b'?')
                replies = b''.join(port.readlines())
                self.assertNotIn(b'error:', replies)
                self.assertEqual(b'<Hold' in replies, pauses)
                if pauses:
                    port.write(b'\x18')     # a reset turns the optional stop off again
                    port.write(b'M1\n')
                    port.write(b'?')
                    self.assertNotIn(b'<Hold', b''.join(port.readlines()))

    def test_ecut_uses_shared_engine_and_ram_settings(self):
        from unittest.mock import patch
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
        from appPlugins.Common.grbl.grbl_client import stream_lines
        with patch('appPlugins.Common.ecut.ecut_protocol.EcutUsb.open',
                   side_effect=AssertionError('Physical USB must not open')):
            port = create_virtual_port('virtual_ecut')
        self.addCleanup(port.close)
        self.assertIn(b'E-Cut', port.readline())

        def write(data):
            port.write(data)
            return 'ok'

        result = stream_lines(['G21 G90', 'M3 S12000', 'M8', 'G1 X0.1 F600',
                               'G92 X0', 'G1 X0.1'],
                              write, port.readline, poll_status=True)
        self.assertEqual(result['status'], 'finished')
        port.write(b'?')
        self.assertIn(b'MPos:0.200', port.readline())
        self.assertEqual(port.get_io_state()['outputs'] & 5, 5)
        import struct
        from appPlugins.ToolGcodeSender.SenderVirtual import MemoryEcutBoard
        board = MemoryEcutBoard()
        board.open()
        board.cmd(0xaf, struct.pack('>III', 0, 0xffff, 0x8001))
        board.cmd(0xaf, struct.pack('>III', 0, 1, 0))       # captured: a partial mask clears the other outputs too
        self.assertEqual(board.poll().outputs, 0)
        port.write(b'$100=250\n')
        self.assertEqual(port.readline().strip(), b'ok')
        fresh = create_virtual_port('virtual_ecut')
        self.addCleanup(fresh.close)
        self.assertNotEqual(port.get_motion_settings(), fresh.get_motion_settings())
        port.write(b'IN;PA100,200;\n')
        replies = [port.readline(), port.readline()]
        self.assertTrue(any(b'error:' in line for line in replies))
        port.close()
        self.assertFalse(port.is_open)
        with self.assertRaises(ValueError):
            create_virtual_port('physical_ecut')


class TestSimulationControls(unittest.TestCase):
    def test_normal_build_virtual_choices_connect_without_physical_access(self):
        from unittest.mock import patch
        from PyQt6 import QtWidgets
        from appGUI.preferences.tools.ToolsGrblSenderPrefGroupUI import ToolsGrblSenderPrefGroupUI
        backends = ('virtual_grbl', 'virtual_grblhal', 'virtual_ecut')
        with patch.dict('os.environ', {'FLATCAM_SENDER_DEV': '0'}), \
                patch('serial.serial_for_url', side_effect=AssertionError('physical serial/TCP')), \
                patch('serial.tools.list_ports.comports', side_effect=AssertionError('discovery')), \
                patch('appPlugins.Common.ecut.ecut_protocol.EcutUsb.open', side_effect=AssertionError('USB')), \
                patch('appPlugins.Common.ecut.ecut_protocol.find_boards', side_effect=AssertionError('USB discovery')), \
                patch('appPlugins.ToolGcodeSender.SenderPendant.PendantServer.start',
                      side_effect=AssertionError('network server')):
            tool = self.make_tool()
            self.addCleanup(tool.deleteLater)
            self.assertEqual(tool.ui.controller_combo.currentData(), 'virtual_grblhal')
            tool.app.options.update(tools_grbl_controller='ecut', tools_grbl_serial_port='COM99',
                                    tools_grbl_network_host='stale.invalid', tools_grbl_auto_reconnect=True,
                                    tools_grbl_pendant_enabled=True)
            physical = {key: value for key, value in tool.app.options.items()
                        if key.startswith('tools_grbl_') and key != 'tools_grbl_controller'}
            tool._restore_connection_settings()
            self.assertEqual(tool.ui.controller_combo.currentData(), 'virtual_ecut')
            prefs =ToolsGrblSenderPrefGroupUI(tool.app)
            self.addCleanup(prefs.deleteLater)
            self.assertEqual(prefs.controller_radio.get_value(), 'grblhal')
            tool.app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
            for backend in backends:
                prefs.controller_radio.set_value(backend)
                self.assertEqual(prefs.controller_radio.get_value(), backend)
                tool.ui.controller_combo.setCurrentIndex(tool.ui.controller_combo.findData(backend))
                tool.ui.com_connect_button.click()
                port = tool.grbl.grbl_ser_port
                self.assertIsNotNone(port)
                self.assertEqual(port.virtual_backend_id, backend)
                self.assertTrue(tool.machine_connected())
                tool._grbl_read_units_after_connect()
                self.assertFalse(tool.grbl._grbl_identity_pending)
                self.assertEqual(tool.grbl._grbl_caps['grblhal'], backend == 'virtual_grblhal')
                self.assertFalse(tool.grbl._grbl_caps['probe'])
                checks = []

                def check(op):
                    checks.append(tool.grbl._grbl_transact(op, '$C', echo=False)[1])
                    checks.append(tool.grbl._grbl_exit_check_mode(op))

                tool.grbl._grbl_start_op('parameter', check)
                self.assertEqual(checks, ['ok', 'idle'])
                self.assertEqual(tool.session_option('tools_grbl_controller'), backend)
                tool.on_grbl_search_ports()
                tool._pendant_start()
                tool._reconnect_start()
                self.assertFalse(tool._reconnect_active())
                tool.grbl._grbl_close_port()
                self.assertFalse(port.is_open)
                self.assertFalse(tool.machine_connected())
                QtWidgets.QApplication.processEvents()
                tool._restore_connection_settings()
                self.assertEqual(tool.ui.controller_combo.currentData(), backend)
            tool.ui.controller_combo.setCurrentIndex(tool.ui.controller_combo.findData('grblhal'))
            self.assertEqual(tool.session_option('tools_grbl_controller'), 'grblhal')
            tool._restore_connection_settings()
            self.assertEqual(tool.ui.controller_combo.currentData(), 'virtual_grblhal')
            self.assertEqual({key: tool.app.options[key] for key in physical}, physical)
            # A stale physical selection shows as its virtual twin: Connect opens the virtual port only.
            tool.ui.controller_combo.setCurrentIndex(tool.ui.controller_combo.findData('ecut'))
            self.assertEqual(tool.ui.controller_combo.currentData(), 'virtual_ecut')
            tool.on_grbl_connect()
            port = tool.grbl.grbl_ser_port
            self.assertIsNotNone(port)
            self.assertEqual(port.virtual_backend_id, 'virtual_ecut')
            tool.grbl._grbl_close_port()
            self.assertIsNone(tool.grbl.grbl_ser_port)
            # Direct worker calls cannot bypass the release gate.
            tool._ecut_connect_start('USB', object())
            tool._serial_connect_start('COM99', 115200, object())
            tool._network_connect_start('socket://stale.invalid:23', object())
            self.assertIsNone(tool.grbl.grbl_ser_port)

    def test_selected_model_simulation_validates_and_closes_private_port(self):
        from unittest.mock import MagicMock, patch
        for backend, program, succeeds in (
                ('virtual_grbl', 'G21 G90\nG1 X0.01 F600\n', True),
                ('virtual_grbl', 'M64 P1\n', False),
                ('virtual_grblhal', 'M64 P1\nG21 G90\nG1 X0.01 F600\n', True),
                ('virtual_ecut', 'G21 G90\nG1 X0.01 F600\n', True),
                ('virtual_ecut', 'G38.2 Z-1 F10\n', False)):
            with self.subTest(backend=backend, succeeds=succeeds), \
                    patch.dict('os.environ', {'FLATCAM_SENDER_DEV': '0'}), \
                    patch('serial.serial_for_url', side_effect=AssertionError('physical port')):
                tool = self.make_tool()
                self.addCleanup(tool.deleteLater)
                tool._console = MagicMock()
                tool._target = lambda: fake_job(
                    coords_decimals=6, obj_options={'name': 'memory'},
                    is_segmented_gcode=True, source_file=program)
                tool.ui.controller_combo.setCurrentIndex(tool.ui.controller_combo.findData(backend))
                tool.on_simulation()
                dialog = tool._simulation
                self.addCleanup(dialog.close)
                self.assertEqual(dialog.slider.isEnabled(), backend != 'virtual_ecut')
                dialog.slider.setValue(100)
                tool.app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
                dialog.start_button.click()
                self.assertFalse(dialog.running)
                self.assertFalse(dialog.controller.port.is_open)
                self.assertEqual('Finished' in tool.ui.status_label.text(), succeeds, tool.ui.status_label.text())
                self.assertIsNone(tool.grbl.grbl_ser_port)

    def test_return_from_virtual_shows_the_preferences_changed_meanwhile(self):
        from unittest.mock import patch
        with patch.dict('os.environ', {'FLATCAM_SENDER_DEV': '1'}), \
                patch('serial.serial_for_url', side_effect=AssertionError('physical port')), \
                patch('appPlugins.ToolGcodeSender.Sender.list_serial_ports', return_value=['COM3', 'COM7']), \
                patch('appPlugins.ToolGcodeSender.SenderCameraUI.QMediaDevices.videoInputs', return_value=[]):
            tool = self.make_tool()
            self.addCleanup(tool.deleteLater)

            def pick(controller):
                tool.ui.controller_combo.setCurrentIndex(tool.ui.controller_combo.findData(controller))

            def save_preference(key, value):
                tool.app.options[key] = value
                tool.preferences_option_changed(key)

            save_preference('tools_grbl_serial_port', 'COM3')
            pick('virtual_grbl')
            pick('grbl')
            self.assertEqual(tool.ui.com_list_combo.currentText(), 'COM3')
            # back to physical by a pick in the plugin, then by a change in Preferences
            for port, back in (('COM7', lambda: pick('grbl')),
                               ('COM3', lambda: save_preference('tools_grbl_controller', 'grblhal'))):
                pick('virtual_grbl')
                mirror = not tool.ui.camera_widget.mirror()
                save_preference('tools_grbl_serial_port', port)
                save_preference('tools_camera_mirror', mirror)
                back()
                self.assertEqual(tool.ui.com_list_combo.currentText(), port)
                self.assertEqual(tool.session_option('tools_grbl_serial_port'), port)
                self.assertEqual(tool.ui.camera_widget.mirror(), mirror)

    TUNING = {'tools_grbl_ecut_accel_profile': 'scurve', 'tools_grbl_ecut_scurve_strength': 60.0,
              'tools_grbl_ecut_rapid_accel': 40.0, 'tools_grbl_ecut_rapid_settle': 500.0}
    APPLIED = {'acceleration_profile': 'scurve', 'scurve_strength': 60.0, 'rapid_acceleration_percent': 40.0,
               'rapid_settle_ms': 500.0}

    def connect_virtual_ecut(self, **options):
        from PyQt6 import QtWidgets
        tool = self.make_tool()
        self.addCleanup(tool.deleteLater)
        tool.app.options.update(options)
        tool.app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
        tool.ui.controller_combo.setCurrentIndex(tool.ui.controller_combo.findData('virtual_ecut'))
        tool.on_grbl_connect()
        self.addCleanup(tool.grbl._grbl_close_port)
        # the controller discovery ends on timers of the GUI thread
        deadline = time.monotonic() + 3
        while (tool.grbl._grbl_identity_pending or tool.grbl._grbl_op is not None) and time.monotonic() < deadline:
            QtWidgets.QApplication.processEvents()
            time.sleep(.005)
        return tool

    def test_the_ecut_gets_the_planner_preferences_at_connect(self):
        import tempfile
        from unittest.mock import patch
        from PyQt6 import QtCore
        with patch.dict('os.environ', {'FLATCAM_SENDER_DEV': '0'}):
            tool = self.connect_virtual_ecut(**self.TUNING)
            self.assertEqual(tool.grbl.grbl_ser_port.get_planner_tuning(), self.APPLIED)

        given = []

        def board_port(**kwargs):
            given.append(kwargs.get('planner_tuning'))
            raise OSError('no board in the test')

        with patch.dict('os.environ', {'FLATCAM_SENDER_DEV': '1'}), \
                patch('appPlugins.Common.ecut.ecut_protocol.find_boards', return_value=[object()]), \
                patch('appPlugins.Common.ecut.ecut_sender_port.EcutSenderPort', board_port), \
                tempfile.TemporaryDirectory() as app_data, \
                patch.object(QtCore.QStandardPaths, 'writableLocation', return_value=app_data):
            # not the real settings file of the user
            tool.grbl._grbl_close_port()
            tool.ui.controller_combo.addItem('E-Cut board', 'ecut')
            tool.ui.controller_combo.setCurrentIndex(tool.ui.controller_combo.count() - 1)
            tool._ecut_connect_start('USB', object())
        self.assertEqual(given, [self.APPLIED])

    def test_new_planner_preferences_of_a_busy_ecut_act_before_the_next_job(self):
        from unittest.mock import MagicMock, patch
        with patch.dict('os.environ', {'FLATCAM_SENDER_DEV': '0'}):
            tool = self.connect_virtual_ecut()
            port = tool.grbl.grbl_ser_port
            before = port.get_planner_tuning()

            def check_mode(on):
                port.write(b'$C\n')
                deadline = time.monotonic() + 3
                while port._engine.check_mode is not on and time.monotonic() < deadline:
                    time.sleep(.005)
                port.reset_input_buffer()

            check_mode(True)
            tool.app.options.update(self.TUNING)
            tool.ecut_planner_preferences_changed()
            self.assertEqual(port.get_planner_tuning(), before)
            check_mode(False)
            tool._console = MagicMock()
            tool._target = lambda: fake_job(
                coords_decimals=6, z_move=1.0, is_segmented_gcode=True, source_file='G21 G90\nG1 X0.01 F600\n')
            tool._start_stream_thread = lambda task: None
            tool.on_start()
            self.assertEqual(port.get_planner_tuning(), self.APPLIED)

    def test_ecut_time_estimate_grows_with_scurve_and_settle_and_grbl_does_not(self):
        from unittest.mock import patch
        from appPlugins.ToolGcodeSender.SenderEstimate import line_parts

        def seconds(tool):
            lines = ['G21 G90', 'G0 X50', 'G1 X40 F600', 'G0 X0']     # a reversal: the corner is a stop
            parts = line_parts(lines, 3000.0, 'MM', motion=tool._estimate_motion())
            return sum(sum(part) for part in parts)

        def change(tool, **values):
            tool.app.options.update(values)
            tool.ecut_planner_preferences_changed()
            return seconds(tool)

        with patch.dict('os.environ', {'FLATCAM_SENDER_DEV': '0'}):
            tool = self.connect_virtual_ecut()
            base = seconds(tool)
            scurve = change(tool, tools_grbl_ecut_accel_profile='scurve')
            self.assertGreater(scurve, base)
            soft = change(tool, tools_grbl_ecut_rapid_accel=40.0)
            self.assertGreater(soft, scurve)
            # 1 feed move follows a rapid: 1 pause
            self.assertAlmostEqual(change(tool, tools_grbl_ecut_rapid_settle=500.0) - soft, 0.5, delta=0.05)

        tool = self.make_tool()
        self.addCleanup(tool.deleteLater)
        tool._grbl_settings = {11: 0.01, 120: 100.0, 121: 100.0, 122: 100.0}
        base = seconds(tool)
        self.assertEqual(change(tool, **self.TUNING), base)

    def make_tool(self):
        from tests.test_grbl_sender_construct import make_app
        from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
        tool = ToolGCodeSender(make_app())
        tool.build_ui()
        return tool

    def test_model_pause_tool_confirmation_stop_and_check_are_memory_only(self):
        import threading
        import time
        from unittest.mock import MagicMock, patch
        from PyQt6 import QtWidgets

        def wait_until(predicate):
            deadline = time.monotonic() + 3
            while not predicate() and time.monotonic() < deadline:
                QtWidgets.QApplication.processEvents()
                time.sleep(.005)
            self.assertTrue(predicate())

        # stock GRBL has no M6: with the default policy 'pause' the Sender pauses the job (as at a real Start)
        for backend, pause_line in (('virtual_grbl', 'M0'), ('virtual_grbl', 'T2 M6'), ('virtual_grblhal', 'T2 M6'),
                                    ('virtual_ecut', 'T2 M6'), ('virtual_grbl', 'T2\nM6'),
                                    ('virtual_grblhal', 'T2\nM6'), ('virtual_ecut', 'T2\nM6')):
            with self.subTest(backend=backend, pause_line=pause_line), \
                    patch.dict('os.environ', {'FLATCAM_SENDER_DEV': '0'}):
                tool = self.make_tool()
                self.addCleanup(tool.deleteLater)
                tool._console = MagicMock()
                target = fake_job(coords_decimals=6, z_move=1.0, obj_options={'name': 'pause'},
                                  is_segmented_gcode=True,
                                  source_file='G21 G90\nG0 Z1\n' + pause_line + '\nG1 X0.01 F600\n')
                tool._target = lambda: target
                # the capabilities of an earlier live grblHAL: the Simulation follows the simulated family
                tool.grbl._grbl_caps = {'manual_tool_change': True}
                tool.ui.controller_combo.setCurrentIndex(tool.ui.controller_combo.findData(backend))
                tool.on_simulation()
                dialog = tool._simulation
                self.addCleanup(dialog.close)
                threads = []

                def start(task):
                    thread = threading.Thread(target=task['fcn'], args=task['params'], daemon=True)
                    threads.append(thread)
                    thread.start()

                tool.app.worker_task.emit.side_effect = start
                dialog.start_button.click()
                try:
                    wait_until(lambda: dialog.controller.paused or not dialog.running)
                    self.assertTrue(dialog.running, tool.ui.status_label.text())
                    if backend != 'virtual_grbl':
                        self.assertEqual(dialog.controller.port.pending_tool_change, 2)
                    with patch.object(QtWidgets.QMessageBox, 'question',
                                      return_value=QtWidgets.QMessageBox.StandardButton.Yes):
                        dialog.pause_button.click()
                    wait_until(lambda: not dialog.running)
                    self.assertIn('Finished', tool.ui.status_label.text())
                    self.assertFalse(dialog.controller.port.is_open)
                    # Check mode validates the same program without pausing or moving.
                    tool.ui.check_mode_cb.setChecked(True)
                    if backend == 'virtual_grbl':
                        target.source_file = 'G21 G90\nG1 X10 F60\n'
                    dialog.start_button.click()
                    wait_until(lambda: not dialog.running)
                    self.assertIn('Finished', tool.ui.status_label.text())
                    self.assertEqual(dialog.controller.position, (0, 0, 0))
                    tool.ui.check_mode_cb.setChecked(False)
                    target.source_file = 'G21 G90\nG4 P100\n'
                    dialog.start_button.click()
                    dialog.pause_button.click()
                    dialog.stop_button.click()
                    wait_until(lambda: not dialog.running)
                    self.assertIn('Stopped', tool.ui.status_label.text())
                    self.assertFalse(dialog.controller.port.is_open)
                finally:
                    dialog.stop()
                    for thread in threads:
                        thread.join(3)
                        self.assertFalse(thread.is_alive())
                    QtWidgets.QApplication.processEvents()

    def test_simulated_probing_compensates_without_changing_real_map(self):
        from unittest.mock import MagicMock, patch
        from shapely import Point
        for units, scale in (('MM', 1), ('IN', 25.4)):
            with self.subTest(units=units):
                tool = self.make_tool()
                target = fake_job(units=units, coords_decimals=6,
                                  obj_options={'name': 'simulation'}, is_segmented_gcode=True,
                                  source_file=('G20' if units == 'IN' else 'G21') +
                                  '\nG90\nG0 Z1\nG0 X0 Y0\nG1 Z-0.01 F600\nG1 X0.01\n')
                tool._target = lambda: target
                tool.ui.al_method_radio.set_value('b')
                tool.ui.autolevel_cb.setChecked(True)
                tool.ui.ptravelz_entry.set_value(1 / scale)
                tool.ui.pdepth_entry.set_value(-1 / scale)
                tool.ui.feedrate_probe_entry.set_value(600 / scale)
                tool.levelling.al_voronoi_geo_storage = {
                    i: {'point': Point(x, y), 'height': -0.3}
                    for i, (x, y) in enumerate(((0, 0), (0.01, 0), (0, 0.01), (0.01, 0.01)))}
                tool.levelling._al_data_units = units
                tool.levelling.al_heights_valid = units == 'MM'
                valid = tool.levelling.al_heights_valid
                tool.levelling._al_points = ('real interpolation cache',)
                original = {i: dict(v) for i, v in tool.levelling.al_voronoi_geo_storage.items()}
                tool.grbl.grbl_ser_port = MagicMock()
                tool.grbl._grbl_connected = True
                tool._console = MagicMock()
                tool.view3d = MagicMock()
                tool.on_simulation()
                dialog = tool._simulation
                dialog.slider.setValue(100)
                tool.app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
                with patch('random.Random.uniform', side_effect=[0.1, 0.2, 0.15, 0.25]) as detected:
                    tool._start_simulation()
                self.assertEqual(detected.call_count, 4)
                self.assertTrue(all(call.args == (0.0, 0.25) for call in detected.call_args_list))
                logged = '\n'.join(call.args[0] for call in tool._console().append.call_args_list)
                self.assertEqual(logged.count('[PRB:'), 4)
                self.assertEqual(tool.levelling.al_voronoi_geo_storage, original)
                self.assertEqual(tool.levelling.al_heights_valid, valid)
                self.assertEqual(tool.levelling._al_points, ('real interpolation cache',))
                self.assertEqual(target.source_file.splitlines()[-2], 'G1 Z-0.01 F600')
                self.assertFalse(dialog.running)
                self.assertIn('Finished', tool.ui.status_label.text())
                program = tool._console().set_program.call_args.args[0]
                from appPlugins.Common.gcode_segment import _words
                zs = [dict(_words(line))['Z'] for line in program
                      if line.startswith('G1') and 'Z' in dict(_words(line))]
                self.assertAlmostEqual(zs[0], -0.01 + 0.1 / scale, places=6)
                self.assertAlmostEqual(zs[-1], -0.01 + 0.2 / scale, places=6)
                tool.grbl.grbl_ser_port.write.assert_not_called()
                self.assertTrue(tool.view3d.set_height_map.called)
                # A cancelled probe pass must never publish a map or start the cutting program.
                tool.app.worker_task.emit.side_effect = None
                tool._console().reset_mock()
                tool.view3d.reset_mock()
                tool._start_simulation()
                task = tool.app.worker_task.emit.call_args.args[0]
                dialog.stop()
                task['fcn'](*task['params'])
                self.assertIn('Stopped', tool.ui.status_label.text())
                self.assertEqual(tool._console().set_program.call_count, 1)
                self.assertIsNone(tool.view3d.set_height_map.call_args.args[0])
                self.assertEqual(tool.levelling.al_voronoi_geo_storage, original)
                dialog.close()

    def test_simulated_autolevelling_requires_probe_points(self):
        tool = self.make_tool()
        tool.ui.autolevel_cb.setChecked(True)
        tool._target = lambda: fake_job()
        tool.build_job = lambda **kwargs: True
        tool.job_lines = ['G21 G90', 'G0 X0 Y0 Z1']
        tool.on_simulation()
        dialog = tool._simulation
        self.addCleanup(dialog.close)
        tool._start_simulation()
        self.assertFalse(dialog.running)
        tool.app.worker_task.emit.assert_not_called()
        self.assertIn('Add probe points', tool.app.inform.emit.call_args.args[0])

    def test_height_map_checkbox_toggles_real_and_simulated_maps(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from tests.grbl_stream_helpers import make_storage
        from appPlugins.Common.levelling_interp import build_bilinear_grid
        tool = self.make_tool()
        tool.view3d = MagicMock()
        tool.levelling.al_voronoi_geo_storage = make_storage()
        tool.levelling.al_heights_valid = True
        checkbox = tool.ui.plot_height_map_cb
        self.assertTrue(checkbox.isChecked())
        self.assertTrue(checkbox.toolTip())
        tool._update_3d_height_map()
        self.assertIsNotNone(tool.view3d.set_height_map.call_args.args[0])
        checkbox.setChecked(False)
        self.assertIsNone(tool.view3d.set_height_map.call_args.args[0])
        checkbox.setChecked(True)
        self.assertIsNotNone(tool.view3d.set_height_map.call_args.args[0])
        grid = build_bilinear_grid([(0, 0, 0.1), (1, 0, 0.2), (0, 1, 0), (1, 1, 0.25)])
        dialog = SimpleNamespace(height_map=None, running=True)
        tool._target = lambda: fake_job(coords_decimals=6)
        tool._simulation = dialog
        tool._console = MagicMock()
        checkbox.setChecked(False)
        tool._on_simulation_event(dialog, 'program', (['G21 G90', 'G1 X1 Y1 Z0.2'],
                                                       [(0, 0, 0.1), (1, 0, 0.2),
                                                        (0, 1, 0), (1, 1, 0.25)]))
        self.assertIsNone(tool.view3d.set_height_map.call_args.args[0])
        self.assertEqual(dialog.height_map, grid)
        for running in (True, False):
            dialog.running = running
            checkbox.setChecked(True)
            self.assertIs(tool.view3d.set_height_map.call_args.args[0], dialog.height_map)
            checkbox.setChecked(False)
            self.assertIsNone(tool.view3d.set_height_map.call_args.args[0])
        tool._simulation = None

    def test_autolevel_simulation_keeps_cutting_path_and_draws_probe_contacts_in_3d(self):
        from unittest.mock import MagicMock, patch
        from shapely import Point
        from tests.test_grbl_view3d import fake_canvas
        from appPlugins.ToolGcodeSender.SenderView3d import SenderView3d
        tool = self.make_tool()
        target = fake_job(coords_decimals=6, obj_options={'name': 'simulation'}, is_segmented_gcode=True,
                          source_file='G21\nG90\nG0 X0 Y0 Z1\nG1 Z-0.01 F600\nG1 X1\n')
        tool._target = lambda: target
        tool.ui.al_method_radio.set_value('b')
        tool.ui.autolevel_cb.setChecked(True)
        tool.ui.ptravelz_entry.set_value(1)
        tool.ui.pdepth_entry.set_value(-1)
        tool.ui.feedrate_probe_entry.set_value(600)
        tool.levelling.al_voronoi_geo_storage = {
            i: {'point': Point(x, y), 'height': None}
            for i, (x, y) in enumerate(((0, 0), (1, 0), (0, 1), (1, 1)))}
        tool.levelling._al_data_units = 'MM'
        tool.levelling.al_heights_valid = False
        tool._console = MagicMock()
        canvas = fake_canvas()
        tool.app.plotcanvas3d = canvas
        tool.view3d = SenderView3d(canvas)
        self.addCleanup(tool.view3d.clear)
        tool.on_simulation()
        dialog = tool._simulation
        self.addCleanup(dialog.close)
        dialog.slider.setValue(100)
        with patch('random.Random.uniform', side_effect=[0.1, 0.2, 0.15, 0.25]):
            tool._start_simulation()
        task = tool.app.worker_task.emit.call_args.args[0]
        probe_program = tool._console().set_program.call_args.args[0]
        self.assertGreater(len(tool.view3d.path.pos), 0)
        contacts = [segment for segment in tool.view3d._segments
                    if segment[0] < len(probe_program) and not segment[3]]
        self.assertEqual([round(segment[2][2], 6) for segment in contacts], [0.1, 0.2, 0.15, 0.25])
        cutting = [segment for segment in tool.view3d._segments if segment[0] >= len(probe_program)]
        self.assertTrue(cutting)
        tool._on_simulation_event(dialog, 'progress', (4, len(probe_program)))
        self.assertGreater(len(tool.view3d.accepted.pos), 0)
        segments = list(tool.view3d._segments)
        # Opening Plot 3D during probing must retain the simulation instead of queuing a source preview.
        tool.on_show_3d()
        self.assertEqual(tool.view3d._segments, segments)
        self.assertGreater(len(tool.view3d.accepted.pos), 0)
        self.assertEqual(tool.app.worker_task.emit.call_count, 1)
        task['fcn'](*task['params'])
        self.assertFalse(dialog.running)
        self.assertGreater(len(tool.view3d.path.pos), 0)
        self.assertGreater(len(tool.view3d.accepted.pos), 0)
        self.assertIsNotNone(tool.view3d.mesh)
        self.assertTrue(any(not segment[3] and segment[2][0] == 1 for segment in tool.view3d._segments))
        dialog.close()
        tool.view3d.clear()
        tool.view3d = None
        tool.app.plotcanvas3d = None
        tool.app.worker_task.emit.reset_mock()

    def test_reset_speed_button_restores_slider_and_live_controller(self):
        tool = self.make_tool()
        tool.on_simulation()
        dialog = tool._simulation
        self.addCleanup(dialog.close)
        dialog.controller = VirtualGrblPort()
        dialog.slider.setValue(100)
        self.assertEqual(dialog.controller.speed, 100)
        dialog.reset_speed_button.click()
        self.assertEqual(dialog.slider.value(), 25)
        self.assertEqual(dialog.controller.speed, 1)
        self.assertIn('1.00', dialog.speed_label.text())

    def test_fast_simulation_batches_gui_updates_without_dropping_console_lines(self):
        from unittest.mock import MagicMock
        tool = self.make_tool()
        tool.on_simulation()
        dialog = tool._simulation
        self.addCleanup(dialog.close)
        dialog.slider.setValue(100)
        tool.job_lines = ['G1 X0 F600'] * 1000
        tool.build_stream_job = lambda **kwargs: True
        tool._target = lambda: fake_job()
        tool._console = MagicMock()
        events = []
        tool.simulation_event_sig.disconnect(tool._on_simulation_event)
        tool.simulation_event_sig.connect(lambda _dialog, kind, value: events.append((kind, value)))
        tool.app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
        tool._start_simulation()
        progress = [value for kind, value in events if kind == 'progress']
        console = [value for kind, value in events if kind == 'console']
        tool._on_simulation_event(dialog, 'finished', events[-1][1])
        self.assertLess(len(progress), 100)
        self.assertLess(len(console), 100)
        self.assertEqual(progress[-1], (1000, 1000))
        logged = '\n'.join(console).splitlines()
        self.assertEqual(logged.count('G1 X0 F600'), 1000)
        self.assertEqual(logged.count('ok'), 1000)


    def test_offline_simulation_and_physical_isolation(self):
        from unittest.mock import MagicMock
        tool = self.make_tool()
        tool.grbl.grbl_ser_port = MagicMock()
        tool.grbl._grbl_connected = True
        tool.on_simulation()
        dialog = tool._simulation
        self.assertIsNotNone(dialog)
        self.assertEqual(dialog.slider.value(), 25)
        tool.job_lines = ['G21 G90', 'G1 X0.01 F600']
        tool.build_stream_job = lambda **kwargs: True
        tool._target = lambda: fake_job()
        tool._console = MagicMock()
        tool.app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
        self.assertIsNone(tool.grbl._grbl_reserve('stream', motion=True))
        with tool.grbl._grbl_op_lock:
            self.assertFalse(tool.grbl._grbl_write_realtime_locked(b'~'))
        tool._start_simulation()
        self.assertFalse(dialog.running)
        self.assertEqual(tool.ui.progress_bar.value(), 100)
        self.assertEqual(tool.ui.status_strip.units_label.text(), 'mm')
        tool.grbl.grbl_ser_port.write.assert_not_called()
        dialog.close()
        self.assertIsNone(tool._simulation)
        self.assertNotIn('Simulation', tool.ui.status_label.text())
        self.assertEqual(tool.ui.status_strip.units_label.text(), '')

    def test_emergency_stop_finishes_simulation_cleanup(self):
        from unittest.mock import MagicMock
        tool = self.make_tool()
        self.addCleanup(tool.deleteLater)
        tool.grbl.grbl_ser_port = MagicMock()
        tool.grbl._grbl_connected = True
        tool._stop_now = MagicMock()
        tool.on_simulation()
        dialog = tool._simulation
        self.addCleanup(dialog.close)
        tool.job_lines = ['G21 G90', 'G1 X60 F60']
        tool.build_stream_job = lambda **kwargs: True
        tool._target = lambda: fake_job()
        tool._start_simulation()
        task = tool.app.worker_task.emit.call_args.args[0]
        tool.on_emergency_stop()
        tool._stop_now.assert_called_once_with()
        # A delayed physical reset must still reach the port while cancellation finishes.
        with tool.grbl._grbl_op_lock:
            self.assertTrue(tool.grbl._grbl_write_realtime_locked(b'\x18'))
        tool.grbl.grbl_ser_port.write.assert_called_with(b'\x18')
        task['fcn'](*task['params'])
        self.assertFalse(dialog.controller.port.is_open)
        self.assertTrue(tool.ui.object_combo.isEnabled())
        self.assertTrue(tool.ui.sim_button.isEnabled())
        self.assertNotIn('Simulation', tool.ui.status_label.text())

    def test_offline_pause_stop_and_close_wait_for_worker(self):
        tool = self.make_tool()
        tool.on_simulation()
        dialog = tool._simulation
        tool.job_lines = ['G21 G90', 'G1 X60 F60']
        tool.build_stream_job = lambda **kwargs: True
        tool._target = lambda: fake_job()
        tool.ui.progress_bar.setValue(40)       # the progress of the last real job
        tool._start_simulation()
        self.assertTrue(dialog.running)
        # Connect while the Simulation window is open: the operator is told why nothing happens
        tool.on_grbl_connect()
        self.assertIn('Close the simulation first', str(tool.app.inform.emit.call_args.args[0]))
        dialog.pause_button.click()
        self.assertTrue(dialog.controller.paused)
        self.assertEqual(dialog.pause_button.text(), 'Resume')
        dialog.pause_button.click()
        self.assertFalse(dialog.controller.paused)
        task = tool.app.worker_task.emit.call_args.args[0]
        dialog.close()
        self.assertTrue(dialog.controller.cancel.is_set())
        self.assertIs(tool._simulation, dialog)
        task['fcn'](*task['params'])
        self.assertIsNone(tool._simulation)
        self.assertEqual(tool.ui.progress_bar.value(), 40)


    @staticmethod
    def _talk(port, data, until=('ok', 'error'), wait=4.0):
        """Write bytes; return the text lines up to the first line that starts with one of `until`."""
        import time
        port.write(data)
        lines, end = [], time.monotonic() + wait
        while time.monotonic() < end:
            raw = port.readline()
            if raw:
                lines.append(raw.decode().strip())
                if lines[-1].startswith(until):
                    break
        return lines

    def _status(self, port):
        import time
        from appPlugins.Common.grbl.grbl_protocol import parse_grbl_status_report
        port.write(b'?')
        end = time.monotonic() + 2
        while time.monotonic() < end:
            raw = port.readline()
            if raw.startswith(b'<'):
                return parse_grbl_status_report(raw.decode().strip())
        self.fail('no status report')

    def _until_state(self, port, state):
        import time
        end = time.monotonic() + 6
        while time.monotonic() < end:
            report = self._status(port)
            if report['state'].startswith(state):
                return report
            time.sleep(.01)
        self.fail('state %s not reached' % state)

    def test_reply_contract_is_the_same_on_the_three_virtual_controllers(self):
        """The same command list on each controller: what the real Sender code parses must hold on all three."""
        import time
        from appPlugins.Common.grbl.grbl_protocol import (
            grbl_capabilities, parse_grbl_identity, parse_grbl_modal, parse_grbl_offsets, parse_grbl_setting)
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
        for backend in ('virtual_grbl', 'virtual_grblhal', 'virtual_ecut'):
            with self.subTest(backend=backend):
                port = create_virtual_port(backend)
                self.addCleanup(port.close)
                banner = port.readline().decode()
                self.assertIn('virtual', banner)
                info = '\n'.join(self._talk(port, b'$I\n'))
                self.assertRegex(info, r'\[VER:[^\]]+\]')
                self.assertRegex(info, r'\[OPT:[^\]]+\]')
                caps = grbl_capabilities(parse_grbl_identity(info))
                self.assertEqual(caps['grblhal'], backend == 'virtual_grblhal')
                modal = parse_grbl_modal('\n'.join(self._talk(port, b'$G\n')))
                self.assertEqual((modal['units'], modal['wcs'], modal['distance_mode']), ('mm', 'G54', 'G90'))
                offsets = parse_grbl_offsets('\n'.join(self._talk(port, b'$#\n')))
                self.assertEqual(offsets['G54'], (0.0, 0.0, 0.0))
                self.assertIn('G92', offsets)
                self.assertIsNotNone(parse_grbl_setting('\n'.join(self._talk(port, b'$$\n', wait=8)), 10))
                report = self._status(port)
                self.assertEqual(report['state'], 'Idle')
                self.assertEqual(len(report['mpos']), 3)
                # a move: feed hold keeps the position, resume finishes it; one ok for the line, no error
                port.write(b'G21 G90\nG1 X1.5 F40\n')
                self._until_state(port, 'Run')
                port.write(b'!')
                held = self._until_state(port, 'Hold')
                for _ in range(40):      # the E-Cut brakes along its deceleration ramp first
                    time.sleep(.05)
                    braked, held = held, self._status(port)
                    if held['mpos'] == braked['mpos']:
                        break
                time.sleep(.2)
                self.assertEqual(self._status(port)['mpos'], held['mpos'])
                self.assertLess(held['mpos'][0], 1.5)
                port.write(b'~')
                self.assertEqual(self._until_state(port, 'Idle')['mpos'][0], 1.5)
                rest = []
                while port.in_waiting:
                    rest.append(port.readline().decode().strip())
                self.assertFalse([line for line in rest if line.startswith(('error', 'ALARM'))], rest)
                # a reset prints the banner again and keeps the controller usable
                port.write(b'\x18')
                self.assertIn('virtual', port.readline().decode())
                self.assertEqual(self._until_state(port, 'Idle')['mpos'][0], 1.5)
                # check mode: nothing moves, leaving it is announced
                self.assertIn('[MSG:Enabled]', self._talk(port, b'$C\n'))
                self.assertEqual(self._until_state(port, 'Check')['state'], 'Check')
                self.assertEqual(self._talk(port, b'G1 X0 F600\n')[-1], 'ok')
                self.assertEqual(self._status(port)['mpos'][0], 1.5)
                self.assertIn('[MSG:Disabled]', self._talk(port, b'$C\n'))
                time.sleep(.1)
                port.reset_input_buffer()
                self.assertEqual(self._until_state(port, 'Idle')['state'], 'Idle')
                # jog and its cancel (0x85): the jog is cancelled and the controller is idle again
                port.write(b'$J=G91 X20 F300\n')
                time.sleep(.2)
                port.write(b'\x85')
                time.sleep(.2)
                port.reset_input_buffer()
                stopped = self._until_state(port, 'Idle')
                self.assertTrue(0 < stopped['mpos'][0] < 21.5, stopped['mpos'])
                # T alone is accepted; M6 is refused by stock GRBL and waits for the operator elsewhere
                self.assertEqual(self._talk(port, b'T1\n')[-1], 'ok')
                lines = self._talk(port, b'M6\n', until=('ok', 'error', '[ECUT:TOOL'))
                if backend == 'virtual_grbl':
                    self.assertEqual(lines[-1], 'error:20')
                else:
                    state = self._until_state(port, 'Tool' if backend == 'virtual_grblhal' else 'Hold')
                    self.assertTrue(state)
                    port.confirm_tool_change(1, getattr(port, 'tool_change_token', None))
                    self._until_state(port, 'Idle')

    def test_error_codes_and_alarm_lock_follow_the_firmware(self):
        import time
        from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
        for hal in (False, True):
            with self.subTest(hal=hal):
                port = VirtualGrblPort(grblhal=hal)
                self.addCleanup(port.close)
                port.readlines()
                self.assertEqual(self._talk(port, b'G1 X1\n'), ['error:22'])     # no feed rate
                # grblHAL protocol.c: "Block if error is active", until an empty or a $ line
                self.assertEqual(self._talk(port, b'F100\n'), ['error:22' if hal else 'ok'])
                self.assertEqual(self._talk(port, b'\n'), ['ok'])
                self.assertEqual(self._talk(port, b'F100\n'), ['ok'])
                self.assertEqual(self._talk(port, b'$J=G91 X1\n'), ['error:22'])  # a jog needs its own F, not the modal one
                self.assertEqual(self._talk(port, b'\n'), ['ok'])
                if not hal:
                    self.assertEqual(self._talk(port, b'T256\n'), ['error:38'])  # MAX_TOOL_NUMBER 255
                    self.assertEqual(self._talk(port, b'T255\n'), ['ok'])
                port.write(b'G1 X50 F60\n')
                time.sleep(.1)
                port.reset_input_buffer()                # a reset does not delete the unread ok of the move
                port.write(b'\x18')                      # reset in motion: ALARM:3, then the lock
                self.assertEqual(port.readline().strip(), b'ALARM:3')
                port.readlines()
                self.assertEqual(self._talk(port, b'G0 X1\n'), ['error:9'])
                self.assertEqual(self._talk(port, b'$C\n'), ['error:8'])        # system.c: check mode needs no alarm
                self.assertEqual(self._talk(port, b'$X\n'), ['[MSG:Caution: Unlocked]', 'ok'])
                for line, code in (
                        (b'%', 1), (b'GX', 2), (b'F-1', 4), (b'$0=1', 6), (b'X' + b'0' * 300, 11),
                        (b'$J=X1 F9 M3', 16), (b'G999', 20), (b'M3 M4', 21), (b'G1.5', 23),
                        (b'G0 G10 L2 P1 X1', 24), (b'X1 X2', 25), (b'G92', 26), (b'G10 X1', 28),
                        (b'G10 L2 P10 X1', 29), (b'G53 G2 X1 I1 F9', 30), (b'G80 X1', 31), (b'G2 Z1 I1 F9', 32),
                        (b'G2 X1 R.1 F9', 34), (b'G2 X1 F9', 35), (b'G0 X1 P2', 36), (b'G43.1 X1', 37)):
                    self.assertEqual(self._talk(port, line + b'\n'), ['error:%d' % code], line)
                    self.assertEqual(self._talk(port, b'\n'), ['ok'])
                if hal:
                    self.assertEqual(self._talk(port, b'M64 P9\n'), ['error:39'])
                    self.assertEqual(self._talk(port, b'\n'), ['ok'])
                self.assertEqual(self._talk(port, b'G0 X1\n')[-1], 'ok')
                self._until_state(port, 'Idle')
                self._talk(port, b'$C\n')
                self._talk(port, b'M3 S1000\n')                                 # spindle_sync returns in check mode
                port.write(b'?')
                report = next(line for line in iter(lambda: port.readline().decode(), None) if line.startswith('<'))
                self.assertNotIn('A:S', report)
                self.assertIn('FS:0,0', report)

    def test_receive_buffer_of_127_bytes_loses_what_does_not_fit(self):
        from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
        for hal, lines in ((False, 21), (True, 170)):   # 127 bytes; grblHAL stream.h: 1024, one byte stays free
            now = [0.0]
            port = VirtualGrblPort(grblhal=hal, clock=lambda: now[0])
            self.addCleanup(port.close)
            port.readlines()
            port.write(b'!')                       # in a hold the lines wait in the receive buffer
            port.write(b'G0 X1\n' * 200)           # 6 bytes each
            port.write(b'~')
            now[0] += 100
            port.advance()
            replies = port.readlines()
            self.assertEqual(replies.count(b'ok\n'), lines, replies)
            if hal:     # the size that the Sender reads is the size of the model
                port.write(b'\n$I\n')               # the first line end closes the cut line
                self.assertIn(b',1024,', b''.join(port.readlines()))

    def _grbl(self, hal):
        """A virtual GRBL on a test clock, and talk(bytes, seconds): write, let the time run, return the lines."""
        from appPlugins.ToolGcodeSender.SenderVirtual import VirtualGrblPort
        now = [0.0]
        port = VirtualGrblPort(grblhal=hal, clock=lambda: now[0])
        self.addCleanup(port.close)
        port.readlines()

        def talk(data, seconds=0.0):
            port.write(data)
            now[0] += seconds
            return [line.decode().strip() for line in port.readlines()]
        return port, talk

    def test_soft_and_hard_limits_lock_until_reset(self):
        for hal in (False, True):
            with self.subTest(hal=hal):
                port, talk = self._grbl(hal)
                self.assertEqual(talk(b'$22=0\n$20=1\n'), ['ok', 'error:10'])   # soft limits need homing
                self.assertEqual(talk(b'$22=1\n$20=1\n$H\n', 60), ['ok'] * 3)
                port.position = (5, -1, -1)
                self.assertEqual(talk(b'G4 P1\n', 2), ['ok'])       # only moves are checked
                self.assertEqual(talk(b'$J=X5 F100\n'), ['error:15'])
                self.assertEqual(talk(b'\nG0 X-10\n', 10), ['ok', 'ok'])
                self.assertEqual(talk(b'G1 X-199 F2000\n', 60), ['ok'])
                # the arc leaves the travel, its end does not
                self.assertEqual(talk(b'G0 X-10 Y-10\n', 60), ['ok'])
                lines = talk(b'G2 X-9 Y-10 R-20 F600\n', 60) + talk(b'', 60)
                self.assertEqual(lines[0], 'ALARM:2')
                self.assertNotIn('ok', lines)
                # GRBL checks each chord when it is planned; grblHAL checks the whole arc at its start
                self.assertEqual(port.position == (-10, -10, -1), hal)
                self.assertTrue(all(-200 <= value <= 0 for value in port.position))
                self.assertEqual(talk(b'$$\nG0 X-1\n'), ['error:79', 'error:9'] if hal else [])
                self.assertEqual(talk(b'\x18')[-1], "[MSG:'$H'|'$X' to unlock]")
                self.assertEqual(talk(b'$X\n$21=1\n')[-1], 'ok')
                port.set_pins('X')
                self.assertEqual(talk(b'')[0], 'ALARM:1')
                self.assertTrue(talk(b'\x18')[-1].startswith('[MSG:'))
                self.assertIn('|Pn:X', talk(b'?')[0])
                port.set_pins('')
                self.assertIn('ok', talk(b'$X\n'))
                # a queued line that leaves the travel: the running move brakes, ALARM:2, no ok for the line
                port.position = (-100, -1, -1)
                lines = talk(b'G1 X-90 F600\nX-80\nX5\nX-70\n', 1)
                self.assertEqual(lines[:3], ['ok', 'ok', 'ALARM:2'])
                self.assertNotIn('ok', lines[3:])
                self.assertAlmostEqual(port.position[0], -99.5)

    def test_planner_queue_acknowledges_lines_ahead_of_the_motion(self):
        for hal, size in ((False, 15), (True, 100)):
            with self.subTest(hal=hal):
                port, talk = self._grbl(hal)
                talk(b'$10=7\n' if hal else b'$10=3\n')
                lines = b'G91 G1 X1 F60\n' + b'N7 G1 X1\n' * (size + 1)
                accepted = []
                for start in range(0, len(lines), 90):
                    accepted += talk(lines[start:start + 90])
                self.assertEqual(accepted, ['ok'] * size)       # the first move still stands at its start
                report = talk(b'?')[0]
                # one line waits for room in the queue, the last one (9 bytes) waits in the receive buffer
                self.assertIn('|Bf:0,%d' % ((1024 if hal else 128) - 9), report)
                self.assertNotIn('Ln:7', report)                # the line that runs, not the last accepted one
                self.assertEqual(talk(b'', 1.5), ['ok'])
                self.assertEqual('Ln:7' in talk(b'?')[0], hal)
                self.assertAlmostEqual(port.position[0], 1.5)
                talk(b'\x91')                                   # +10 % also for the queued blocks
                talk(b'', 2)
                self.assertAlmostEqual(port.position[0], 3.7)
                # an error and the parser state come at once, ahead of the motion
                port, talk = self._grbl(hal)
                lines = talk(b'G1 X10 F60\nG20 X1\nG4\n$G\n')
                self.assertEqual(lines[:3] + lines[4:], ['ok', 'ok', 'error:28', 'ok'])
                self.assertIn(' G20 ', lines[3])

    def test_synchronized_lines_wait_for_the_queued_motion(self):
        for hal in (False, True):
            for line in (b'G4 P0', b'M0', b'M5', b'S50', b'M8', b'G92 X0', b'G55', b'G10 L2 P1 X1', b'G38.3 Z-1'):
                with self.subTest(hal=hal, line=line):
                    port, talk = self._grbl(hal)
                    self.assertEqual(talk(b'M3 S100\nG1 X1 F60\nX2\n' + line + b'\nX3\n', .5), ['ok'] * 3)
                    self.assertEqual(talk(b'', 1.4), [])
                    self.assertEqual((port.spindle, port.rpm, port.wco), (3, 100, (0, 0, 0)))
                    self.assertIn('ok', talk(b'', .2))
                    self.assertGreaterEqual(port.position[0], 2)

    def test_hold_keeps_the_planner_queue_and_a_reset_drops_it(self):
        for hal in (False, True):
            with self.subTest(hal=hal):
                port, talk = self._grbl(hal)
                free = '|Bf:%d,' % (100 if hal else 15)
                talk(b'$10=3\n')
                self.assertEqual(talk(b'G91 G1 X.02 F600\n' + b'X.02\n' * 3 + b'X9\n', .001), ['ok'] * 5)
                talk(b'!', 1)
                report = talk(b'?')[0]
                self.assertTrue(report.startswith('<Hold:0|'))
                # it brakes through the short blocks: v*v/2a = 0.5 mm
                self.assertAlmostEqual(port.position[0], .51)
                self.assertIn('|Bf:%d,' % (99 if hal else 14), report)
                self.assertEqual(talk(b'X1\n', 1), [])          # the main loop waits too
                self.assertEqual(talk(b'~', 5), ['ok'])
                self.assertAlmostEqual(port.position[0], 10.08)
                talk(b'X5\nX5\nX5\n', .1)
                talk(b'!', 1)
                stopped = port.position
                self.assertFalse([row for row in talk(b'\x18', 9) if row.startswith('ALARM')])
                report = talk(b'?', 9)[0]
                self.assertTrue(report.startswith('<Idle|'))
                self.assertIn(free, report)
                self.assertEqual(port.position, stopped)

    def test_homing_result_lock_and_abort(self):
        for hal in (False, True):
            with self.subTest(hal=hal):
                port, talk = self._grbl(hal)
                self.assertEqual(talk(b'$23=1\n'), ['ok'])
                self.assertEqual(talk(b'$H\n', 1), [])
                self.assertEqual(talk(b'?', 1), [])          # the homing cycle does not answer
                lines = talk(b'', 200)
                self.assertTrue(lines[0].startswith('<Home|'))
                self.assertEqual(lines[-1], 'ok')
                self.assertEqual(port.position, (-199, -1, -1))
                self.assertEqual(talk(b'$HX\n'), ['error:5' if hal else 'error:3'])
                talk(b'$H\n', 1)
                self.assertEqual(talk(b'\x18')[0], 'ALARM:6')
                for code in (8, 9):     # the switch stays pressed, or is not found: no ok, a reset and the lock
                    port.homing_fault = code
                    lines = talk(b'$H\n', 100) + talk(b'', 100)
                    self.assertEqual(lines[0], 'ALARM:%d' % code)
                    self.assertNotIn('ok', lines)
                    self.assertEqual(talk(b'G0 X1\n'), ['error:9'])
                port.homing_fault = None
                self.assertEqual(talk(b'$X\n$N0=G21\n')[-1], 'ok')
                # system_execute_startup() runs before the ok of $H
                self.assertEqual((talk(b'$H\n', 100) + talk(b'', 100))[-2:], ['>G21:ok', 'ok'])
                self.assertEqual(talk(b'$N0=\n'), ['ok'])
                talk(b'$H\n', 1)
                talk(b'\x18')
                if hal:
                    self.assertEqual(talk(b'$X\n$22=7\n')[-1], 'ok')
                    self.assertEqual(talk(b'\x18')[-2:], ['ALARM:11', '[MSG:Homing cycle required]'])
                    self.assertEqual(talk(b'$X\n'), ['error:46'])
                    self.assertEqual(talk(b'$HX\n$HY\n$HZ\n', 300), ['ok'] * 3)
                    self.assertTrue(talk(b'?')[0].startswith('<Idle|'))

    def test_hold_jog_and_door_states(self):
        from appPlugins.ToolGcodeSender.SenderSimulation import SimulationController
        for hal in (False, True):
            with self.subTest(hal=hal):
                port, talk = self._grbl(hal)
                self.assertEqual(talk(b'M3 S1000 M8\nG1 X100 F600\n', 1), ['ok', 'ok'])
                self.assertEqual(talk(b'$$\n$C\n$H\n$J=X1 F9\n'), ['error:8'] * 4)   # refused while it runs
                self.assertTrue(talk(b'!?')[0].startswith('<Hold:1|'))
                talk(b'~', 1)                                   # ignored while it brakes
                self.assertTrue(talk(b'?')[0].startswith('<Hold:0|'))
                self.assertAlmostEqual(port.position[0], 10.5)  # 10 mm/s at 100 mm/s2
                talk(b'~', 1)
                self.assertIn('[MSG:Check Door]', talk(b'\x84', 1))
                report = talk(b'?')[0]
                self.assertTrue(report.startswith('<Door:0|'))
                self.assertIn('FS:0,0', report)
                self.assertTrue(talk(b'~?', 4)[0].startswith('<Door:3|'))
                talk(b'', 1.5)                                  # 4 s spindle and 1 s coolant, then the motion
                self.assertTrue(talk(b'?')[0].startswith('<Run|'))
                talk(b'!')
                self.assertEqual(talk(b'\x18')[0], 'ALARM:3')   # a reset in Hold:1 loses the position
                self.assertEqual(talk(b'$X\n$J=G91 X50 F600\n', .5)[-1], 'ok')
                self.assertTrue(talk(b'?')[0].startswith('<Jog|'))
                self.assertEqual(talk(b'G0 X1\n'), ['error:9'])
                # a jog behind a jog has its ok at once, the first one still runs
                self.assertEqual(talk(b'\x85', 1), [])
                x = port.position[0]
                self.assertEqual(talk(b'$J=G91 X10 F600\n' * 3), ['ok'] * 3)
                talk(b'', 1.5)
                self.assertAlmostEqual(port.position[0], x + 15)
                self.assertEqual(talk(b'\x85', 1), [])                  # the cancel drops all of them
                self.assertTrue(talk(b'?')[0].startswith('<Idle|'))
                stopped = port.position
                self.assertEqual(talk(b'$J=G91 X1 F600\n', 60), ['ok'])
                port.advance()
                self.assertAlmostEqual(port.position[0], stopped[0] + 1)    # nothing of the old jogs is left
                self.assertEqual(talk(b'$J=F60000\n', 9), ['ok'])       # gcode.c: no axis word is machine 0 0 0
                port.advance()
                self.assertEqual(port.position, (0, 0, 0))
                self.assertEqual(talk(b'$J=G91 X50 F600\n', .5)[-1], 'ok')
                talk(b'!', 1)                                 # GRBL cancels the jog, grblHAL goes on
                self.assertTrue(talk(b'?')[0].startswith('<Jog|' if hal else '<Idle|'))
        # a fast Pause + Resume of the Simulation window does not leave the model in Hold
        controller = SimulationController('virtual_grbl')
        self.addCleanup(controller.close)
        now = [0.0]
        controller.port.clock = lambda: now[0]
        controller.port.last_time = 0.0
        controller.write(b'G1 X20 F3000\n')
        now[0] = .1
        controller.set_paused(True)
        controller.set_paused(False)
        now[0] += 5
        controller.port.readlines()
        self.assertEqual(controller.port.position[0], 20)

    def test_probe_cycles_on_the_virtual_plate(self):
        for hal in (False, True):
            with self.subTest(hal=hal):
                port, talk = self._grbl(hal)
                probe = lambda line: talk(line, 30)
                self.assertEqual(probe(b'G38.2 Z-5 F100\n'), ['ALARM:4', 'ok'])      # it touches at the start
                self.assertEqual(talk(b'$X\nG0 Z5\n', 9)[-1], 'ok')
                self.assertTrue(probe(b'G38.2 Z4\n')[0] == 'ALARM:5')                 # no contact
                talk(b'$X\n')
                lines = probe(b'G38.3 Z4.5\n')
                self.assertRegex(lines[0], r'\[PRB:.*,4\.50*:0\]')
                self.assertEqual(lines[1:], ['ok'])
                self.assertRegex(probe(b'G38.3 Z-5\n')[0], r'\[PRB:.*,0\.0+:1\]')
                talk(b'G0 Z-2\n', 9)
                self.assertRegex(probe(b'G38.4 Z5\n')[0], r'\[PRB:.*,0\.0+:1\]')      # released
                self.assertEqual(talk(b'G0 Z2\n', 9), ['ok'])
                self.assertEqual(probe(b'G38.5 Z3\n')[0], 'ALARM:4')
                # the dwell of the block comes before its probe move
                self.assertEqual(talk(b'$X\nG4 P5 G38.3 Z1 F600\n', 4)[-1], 'ok')
                port.advance()
                self.assertEqual(port.position[2], 2)
                self.assertRegex(talk(b'', 5)[0], r'\[PRB:.*,1\.0+:0\]')

    def test_sleep_startup_lines_and_restore(self):
        port, talk = self._grbl(False)
        self.assertEqual(talk(b'$N0=G20\n$N1=G999\n$N\n'), ['ok', 'error:20', '$N0=G20', '$N1=', 'ok'])
        self.assertEqual(talk(b'\x18')[-1], '>G20:ok')
        self.assertIn('G20', talk(b'$G\n')[0])
        self.assertEqual(talk(b'$SLP\n'), ['ok', '[MSG:Sleeping]'])
        self.assertTrue(talk(b'G0 X5\n~?', 5)[0].startswith('<Sleep|'))
        self.assertEqual(talk(b'\x18')[-1], "[MSG:'$H'|'$X' to unlock]")
        self.assertEqual(talk(b'$X\n$130=50\nG10 L2 P1 X3\n')[-1], 'ok')
        lines = talk(b'$RST=*\n')
        self.assertEqual(lines[:2], ['[MSG:Restoring defaults]', 'ok'])
        self.assertIn('virtual', lines[2])
        self.assertIn('$130=200', talk(b'$$\n'))
        self.assertIn('[G54:0.000,0.000,0.000]', talk(b'$#\n'))
        self.assertEqual(talk(b'$RST=x\n'), ['error:3'])
        self.assertEqual(self._grbl(True)[1](b'$SLP\n'), ['error:3'])   # grblHAL: sleep is off ($62)

    def test_grblhal_touch_off_tool_change(self):
        port, talk = self._grbl(True)
        self.assertEqual(talk(b'$341=1\nT1 M6\n'), ['ok', 'error:46'])       # Z is not homed
        talk(b'$H\n', 60)
        self.assertEqual(talk(b'G10 L20 P1 Z40\nG0 X-9 Z30\nM3 S100\n', 20), ['ok'] * 3)
        self.assertEqual(talk(b'T3 M6\nG0 X-8\n', 20)[-1], 'ok')
        self.assertTrue(talk(b'\xa3?')[0].startswith('<Tool|'))
        self.assertEqual(port.position[2], -1)
        self.assertIn('$TPW first', talk(b'~')[0])
        self.assertEqual(talk(b'$TPW\n', 90)[-1], 'error:47')                # the plate is 40 mm away, $342 = 30
        self.assertEqual(talk(b'$J=G91 Z-5 F3000\n', 9), ['ok'])
        port.advance()
        self.assertEqual(talk(b'$TPW\n', 90)[-1], 'ok')
        self.assertEqual(port.last_probe[2], -41)
        self.assertEqual(talk(b'$TLR\n~', 20), ['ok', 'ok'])
        self.assertEqual(port.position, (-8, -1, -11))
        self.assertIn('S100', talk(b'$G\n')[0])
        self.assertEqual(port.spindle, 3)
        self.assertEqual(talk(b'M6\n$341=0\nM6 X-7\n', 9), ['ok'] * 3)       # the tool in the spindle is not changed
        self.assertEqual(port.position[0], -7)
        # $341=2 measures at G59.3, $341=3 does it by itself on Resume
        talk(b'G10 L2 P9 X-50 Y-60 Z-30\n')
        for mode, tool in ((2, 4), (3, 5)):
            self.assertEqual(talk(b'$341=%d\nG0 X-5 Y-5\n' % mode, 9), ['ok', 'ok'])
            before = port.position
            if mode == 3:
                port.probe_heights.append(-43)      # a tool that is 2 mm shorter
            talk(b'T%d M6\n\xa3' % tool, 60)
            self.assertEqual(port.position, (-50, -60, -30) if mode == 2 else before[:2] + (-1,))
            lines = talk(b'\xa3~', 60)
            if mode == 2:
                self.assertIn('$TPW first', lines[0])
                self.assertIn('[MSG:Press cycle start to continue.]', talk(b'$TPW\n', 60))
                lines = talk(b'~', 60)
            lines += talk(b'', 60)
            self.assertEqual(port.position, before[:2] + (before[2] - (2 if mode == 3 else 0),))
            self.assertTrue(talk(b'?')[0].startswith('<Idle|'))
        self.assertEqual((port.last_probe, port.tlo), ((-50, -60, -43), -2))

    def test_grblhal_coordinate_systems_drill_cycles_and_outputs(self):
        port, talk = self._grbl(True)
        self.assertEqual(talk(b'G10 L2 P9 X7\nG59.3 G0 X1\n', 9), ['ok', 'ok'])
        self.assertEqual(port.position[0], 8)
        self.assertIn(' G59.3 ', talk(b'$G\n')[0])
        self.assertIn('[G59.3:7.000000,0.000000,0.000000]', talk(b'$#\n'))
        self.assertEqual(talk(b'M62 P1\n'), ['ok'])
        self.assertFalse(port.outputs[1])           # it goes with the next motion
        self.assertEqual(talk(b'G54 G0 X0 Z5\n', 9), ['ok'])
        self.assertTrue(port.outputs[1])
        self.assertEqual(talk(b'G99 G81 X5 Z-3 R1 F600\n', 9), ['ok'])
        self.assertEqual(port.position, (5, 0, 1))
        self.assertEqual(talk(b'G98 G83 X6 Z-3 R0 Q1\n', 60), ['ok'])
        self.assertEqual(port.position, (6, 0, 1))  # G98: back to the Z before the cycle
        self.assertEqual(talk(b'G91 G81 X2 Z-2 R-4 L3\n', 60), ['ok'])
        self.assertEqual(port.position, (12, 0, 1))
        for line, code in ((b'G90 G82 X0 Z-1 R1', 28), (b'G81 Z3 R1', 54), (b'G81 Z-1 R1 L0', 19),
                           (b'G73 Z-1 R1 Q0', 4), (b'G84 Z-1 R1', 20), (b'M66 P0 L0', 20), (b'M67 E0 Q1', 20),
                           (b'G43 H1', 20), (b'G59.4', 20), (b'G0 X1 Q1', 36)):
            self.assertEqual(talk(line + b'\n\n'), ['error:%d' % code, 'ok'], line)
        # G49 is no axis command on grblHAL: the block moves, with the old offset
        self.assertEqual(talk(b'G90 G43.1 Z1\nG49 G0 Z3\n', 9), ['ok', 'ok'])
        self.assertEqual((port.position[2], port.tlo), (4, 0))

    def test_grblhal_lists_and_override_codes(self):
        port, talk = self._grbl(True)
        self.assertIn('[SETTING:110|45|X-axis maximum rate|mm/min|6|#####0.000|||0|0]', talk(b'$ES\n'))
        everything = talk(b'$E*\n')
        self.assertEqual(everything[-1], 'ok')
        for line in ('[ALARMCODE:10||EStop asserted. Clear and reset]', '[ERRORCODE:0||]', '[SETTINGGROUP:45|44|X-axis]'):
            self.assertIn(line, everything)
        self.assertEqual(len(talk(b'$ESH\n')), len(port.settings) + 2)
        self.assertEqual(talk(b'$SED=110\n$ES=1\n\n'), ['[SETTINGDESCR:110|]', 'ok', 'error:3', 'ok'])
        talk(b'M3 S1000\nM50 P0\n\x91\x9a')                 # feed 110 %, spindle 110 %; the feed override is off
        talk(b'G1 X10 F600\n', .5)
        self.assertAlmostEqual(port.position[0], 5)
        self.assertIn('FS:600,1100', talk(b'?')[0])
        talk(b'', 9)
        talk(b'M49\nM53 P0\nG1 X0\n', .5)
        talk(b'!', .1)                                      # no feed hold
        self.assertTrue(talk(b'?')[0].startswith('<Run|'))
        self.assertIn('FS:600,1000', talk(b'?')[0])
        talk(b'', 9)
        talk(b'M48\nG1 X10\n', .5)
        self.assertAlmostEqual(port.position[0], 5.5)
        talk(b'', 9)
        self.assertEqual(talk(b'M48 M49\n\nM51 P-1\n\nM56\n\n'), ['error:21', 'ok', 'error:4', 'ok', 'error:20', 'ok'])

    def test_grblhal_status_bits(self):
        port, talk = self._grbl(True)
        self.assertEqual(talk(b'$10=12\nN5 G1 X9 F600\n', 60)[-1], 'ok')
        port.advance()
        self.assertIn('|Ln:5|', talk(b'?')[0])      # also when the machine stands
        self.assertEqual(talk(b'G0 Z5\nG38.3 Z-1\n', 9), ['ok', 'ok'])      # bit 7 off: no [PRB:]
        talk(b'$10=16383\nG90 G1 X0\n', .4)
        lines = talk(b'?')
        self.assertIn('|DTG:-5.0', lines[0])
        self.assertTrue(lines[1].startswith('[GC:G1 '))
        talk(b'', 9)
        talk(b'G0 Z5\n', 9)
        talk(b'G38.2 Z1 F60\n', 1)
        self.assertTrue(talk(b'?')[0].startswith('<Run:2|'))
        talk(b'', 60)
        self.assertTrue(talk(b'?')[0].startswith('<Alarm:5|'))

    def test_laser_mode_power(self):
        for hal in (False, True):
            with self.subTest(hal=hal):
                port, talk = self._grbl(hal)

                def power():
                    return talk(b'?')[0].partition('FS:')[2].partition('|')[0].partition(',')[2].rstrip('>')
                self.assertEqual(talk(b'$32=1\nM3 S500\n'), ['ok', 'ok'])
                self.assertEqual(power(), '0')              # G0 is no cutting mode
                talk(b'G1 X10 F600\n', .5)
                self.assertEqual(power(), '500')
                talk(b'!', 1)
                self.assertEqual(power(), '0')              # DISABLE_LASER_DURING_HOLD
                talk(b'~', 5)
                self.assertEqual(power(), '500')            # M3: constant power, also when the machine stands
                talk(b'G0 X0\n', .1)
                self.assertEqual(power(), '0')
                talk(b'', 9)
                talk(b'M4\nG1 X10 F600\n\x92', .5)
                self.assertEqual(power(), '450')            # M4: the power follows the speed
                talk(b'', 9)
                self.assertEqual(power(), '0')

    def test_simulation_reports_a_stuck_ecut_worker_quickly(self):
        import threading
        import time
        from unittest.mock import patch
        from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
        from appPlugins.ToolGcodeSender.SenderSimulation import SimulationController
        from appPlugins.ToolGcodeSender.SenderVirtual import create_virtual_port
        release = threading.Event()
        self.addCleanup(release.set)
        # the limits are far above the 1 s of the simulation and below the 5 s of a real connect
        with patch.object(EcutSenderPort, 'get_io_state', lambda self: {'busy': True}):
            started = time.monotonic()
            with self.assertRaises(RuntimeError):
                SimulationController('virtual_ecut')
            self.assertLess(time.monotonic() - started, 4.5)
        with patch.object(EcutSenderPort, '_initialize', lambda self: release.wait(8)):
            started = time.monotonic()
            with self.assertRaises(Exception):
                SimulationController('virtual_ecut')
            self.assertLess(time.monotonic() - started, 4.5)
            release.set()
        # a worker that runs late, but within the given time, opens the port
        run = EcutSenderPort._run

        def late(port):
            time.sleep(1.7)
            run(port)

        with patch.object(EcutSenderPort, '_run', late):
            create_virtual_port('virtual_ecut', init_timeout=3.0).close()


class TestStartupSafety(unittest.TestCase):
    def sender(self, hal=False, startup=''):
        from unittest.mock import MagicMock
        from tests.grbl_stream_helpers import make_stream_tool

        class PoweredLink:
            """Closing the host does not switch off the controller."""
            def __init__(self):
                self.peer = VirtualGrblPort(grblhal=hal)
                self.peer.settings[22] = 0
                self.peer.startup_lines[0] = startup
                self.peer.readlines()
                self.is_open = True
                self.written = []

            def __getattr__(self, name):
                return getattr(self.peer, name)

            def write(self, data):
                self.written.append(data)
                return self.peer.write(data)

            def close(self):
                self.is_open = False

        port = PoweredLink()
        self.addCleanup(port.peer.close)
        tool = make_stream_tool(port, source='G1 X1 F100', check_mode=True)
        tool.io_result_sig = MagicMock()
        return tool, port

    def test_home_and_check_refuse_hazardous_resident_startup(self):
        for hal in (False, True):
            for startup in ('G91G0X1', 'M3S9000', 'G10L2P1X4'):
                for command in ('$H', '$C'):
                    with self.subTest(hal=hal, startup=startup, command=command):
                        tool, port = self.sender(hal, startup)
                        if command == '$H':
                            port.peer.settings[22] = 1
                        op = tool.grbl._grbl_reserve('command', motion=True)
                        self.assertEqual(tool.grbl._grbl_transact(op, command)[1], 'error')
                        self.assertNotIn((command + '\n').encode(), port.written)
                        self.assertEqual(port.peer.position, (0, 0, 0))
                        self.assertEqual(port.peer.startup_lines[0], startup)

    def test_unverified_check_exit_does_not_reset_hazardous_peer(self):
        for hal in (False, True):
            with self.subTest(hal=hal):
                tool, port = self.sender(hal, 'M3S9000')
                port.peer.write(b'$C\n')
                port.peer.readlines()
                op = tool.grbl._grbl_reserve('command', motion=True)
                port.written.clear()
                self.assertEqual(tool.grbl._grbl_exit_check_mode(op), 'failed')
                self.assertNotIn(b'$C\n', port.written)
                self.assertNotIn(b'\x18', port.written)

    def test_unsafe_startup_write_is_not_executed_by_console_or_macro_transaction(self):
        for hal in (False, True):
            with self.subTest(hal=hal):
                tool, port = self.sender(hal)
                op = tool.grbl._grbl_reserve('command', motion=True)
                for command in ('$N0=M3S9000', ' / $ n 1 = G91 G0 X1 (move)', '$N+0=G0X1', '$N1.0=M3S9000'):
                    self.assertEqual(tool._typed_transact(op, command, 5)[1], 'error')
                self.assertEqual(port.written, [])
                self.assertEqual(port.peer.startup_lines, ['', ''])

    def test_idle_shutdown_does_not_run_startup_on_powered_peer(self):
        for hal in (False, True):
            for startup in ('G91G0X1', 'M3S9000', ''):
                with self.subTest(hal=hal, startup=startup):
                    tool, port = self.sender(hal, startup)
                    port.peer.write(b'M3S3000M8\n')
                    port.peer.readlines()
                    self.assertEqual(tool.grbl._grbl_refresh_state()['state'], 'Idle')
                    tool.stop_machine()
                    port.peer.advance()
                    self.assertNotIn(b'\x18', port.written)
                    self.assertEqual(port.peer.position, (0, 0, 0))
                    port.peer.write(b'$G\n')
                    modes = b''.join(port.peer.readlines())
                    self.assertIn(b'M5', modes)
                    self.assertIn(b'M9', modes)

    def test_uncertain_shutdown_still_resets_without_discovery(self):
        tool, port = self.sender(startup='M3S9000')
        tool.grbl._controller_state_time = float('-inf')
        tool.stop_machine()
        self.assertIn(b'\x18', port.written)
        self.assertNotIn(b'$N\n', port.written)

    def test_idle_report_before_an_accepted_move_cannot_suppress_shutdown(self):
        tool, port = self.sender()
        clock = [0.0]
        port.peer.clock = lambda: clock[0]
        port.peer.last_time = 0.0
        self.assertEqual(tool.grbl._grbl_refresh_state()['state'], 'Idle')
        op = tool.grbl._grbl_reserve('command', motion=True)
        self.assertEqual(tool.grbl._grbl_transact(op, 'G1 X30 F60')[1], 'ok')
        tool.grbl._grbl_release(op)
        clock[0] = 0.5
        port.peer.advance()
        tool.stop_machine()
        clock[0] = 50.0
        port.peer.advance()
        self.assertLess(port.peer.position[0], 30.0)
        self.assertIn(b'\x18', port.written)

    def test_rejected_idle_controller_cannot_start_on_later_shutdown(self):
        tool, port = self.sender(startup='M3S9000')
        port.peer.write(b'M3S3000M8\n')
        port.peer.readlines()
        tool.grbl._grbl_identity_pending = True
        op = tool.grbl._grbl_reserve('units')
        self.assertEqual(tool._grbl_read_after_connect(op), 'error')
        tool.grbl._grbl_release(op)
        tool.grbl._controller_state_time = float('-inf')
        tool.stop_machine()
        port.peer.write(b'$G\n')
        modes = b''.join(port.peer.readlines())
        self.assertIn(b'M5', modes)
        self.assertIn(b'M9', modes)
        self.assertNotIn(b'\x18', port.written)

    def test_benign_startup_allows_motion_free_check_and_discovery(self):
        for hal in (False, True):
            for startup in ('', 'G21 G90 G17 M5 M9', 'G0 G54 G17 G21 G90 G94 F500 S1000'):
                with self.subTest(hal=hal, startup=startup):
                    tool, port = self.sender(hal, startup)
                    op = tool.grbl._grbl_reserve('command', motion=True)
                    self.assertEqual(tool.grbl._grbl_transact(op, '$C')[1], 'ok')
                    self.assertEqual(tool.grbl._grbl_transact(op, 'G1 X1 F100')[1], 'ok')
                    self.assertEqual(tool.grbl._grbl_exit_check_mode(op), 'idle')
                    self.assertEqual(port.peer.position, (0, 0, 0))
                    self.assertEqual(port.peer.startup_lines[0], startup)
                    port.peer.write(b'$G\n')
                    modes = b''.join(port.peer.readlines())
                    self.assertIn(b'M5', modes)
                    self.assertIn(b'M9', modes)

    def test_connection_discovery_requires_complete_benign_startup_report(self):
        for hal in (False, True):
            for blocks, accepted in ((['', ''], True), (['G21G90M5M9', ''], True),
                                     (['M3S9000', ''], False), ([''], False)):
                with self.subTest(hal=hal, blocks=blocks):
                    tool, port = self.sender(hal)
                    port.peer.startup_lines = blocks[:]
                    tool.grbl._grbl_identity_pending = True
                    op = tool.grbl._grbl_reserve('discovery')
                    self.assertEqual(tool._grbl_read_after_connect(op), 'ok' if accepted else 'error')
                    self.assertEqual(tool.grbl._grbl_identity_pending, not accepted)
                    if not accepted:
                        self.assertTrue(tool.grbl._grbl_motion_blocked)
                    self.assertIn(b'$N\n', port.written)
                    self.assertFalse(any(b'$N0=' in data or b'$N1=' in data for data in port.written))
                    self.assertEqual(port.peer.startup_lines, blocks)

    def test_refused_check_admission_does_not_create_reset_recovery(self):
        tool, port = self.sender(startup='M3S9000')
        op = tool.grbl._grbl_reserve('stream', motion=True)
        self.assertEqual(tool._grbl_enter_check_mode(op), 'rejected')
        self.assertIsNone(tool.grbl._grbl_recovery)
        self.assertFalse(tool.grbl._grbl_stream_dirty)
        self.assertNotIn(b'!', port.written)
        self.assertNotIn(b'\x18', port.written)

    def spindle_sender(self, hal, startup, spindle):
        """A homing machine after unlock, with the spindle line `spindle` sent."""
        tool, port = self.sender(hal)
        # each clock read is 1 s: the home cycle ends at once
        port.peer.clock = itertools.count(port.peer.last_time).__next__
        port.peer.settings[22] = 1
        port.peer.startup_lines[0] = startup
        for line in ('$X', spindle):
            port.peer.write(line.encode() + b'\n')
        port.peer.readlines()
        return tool, port

    def test_startup_speed_is_refused_while_the_spindle_turns(self):
        for hal in (False, True):
            for command in ('$H', '$C'):
                with self.subTest(hal=hal, command=command):
                    tool, port = self.spindle_sender(hal, 'S12000', 'M3 S500')
                    op = tool.grbl._grbl_reserve('command', motion=True)
                    text, status = tool.grbl._grbl_transact(op, command)
                    self.assertEqual(status, 'error')
                    self.assertIn('Stop the spindle first: the startup line $N0', text)
                    self.assertNotIn(command.encode() + b'\n', port.written)
                    self.assertEqual(port.peer.rpm, 500)

    def test_startup_speed_with_the_spindle_off_and_other_startup_lines_still_home(self):
        for hal in (False, True):
            for startup, spindle in (('S12000', 'M5'), ('G21 G90', 'M3 S500')):
                for command in ('$H', '$C'):
                    with self.subTest(hal=hal, startup=startup, command=command):
                        tool, port = self.spindle_sender(hal, startup, spindle)
                        op = tool.grbl._grbl_reserve('command', motion=True)
                        self.assertEqual(tool.grbl._grbl_transact(op, command)[1], 'ok')

    def test_running_spindle_does_not_block_connect_or_quit_with_a_startup_speed(self):
        for hal in (False, True):
            with self.subTest(hal=hal):
                tool, port = self.spindle_sender(hal, 'S12000', 'M3 S500')
                tool.grbl._grbl_identity_pending = True
                op = tool.grbl._grbl_reserve('units')
                self.assertEqual(tool._grbl_read_after_connect(op), 'ok')
                tool.grbl._grbl_release(op)
                tool.stop_machine()
                port.peer.write(b'$G\n')
                self.assertIn(b'M5', b''.join(port.peer.readlines()))

    def test_console_can_leave_a_verified_check_from_a_later_operation(self):
        for hal in (False, True):
            with self.subTest(hal=hal):
                tool, port = self.sender(hal)
                op = tool.grbl._grbl_reserve('command', motion=True)
                self.assertEqual(tool._typed_transact(op, '$C', 5)[1], 'ok')
                tool.grbl._grbl_release(op)
                op = tool.grbl._grbl_reserve('command', motion=True)
                self.assertEqual(tool._typed_transact(op, '$C', 5)[1], 'ok')
                self.assertFalse(port.peer.check_mode)
                self.assertEqual(port.peer.position, (0, 0, 0))


if __name__ == '__main__':
    unittest.main()
