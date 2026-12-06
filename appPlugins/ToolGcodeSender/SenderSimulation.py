"""Virtual GRBL transport and the sender's simulation controls."""

import builtins
import math
import re
import threading
import time
from collections import deque
import gettext

from PyQt6 import QtCore, QtWidgets

from appGUI.GUIElements import FCButton, FCLabel
from appPlugins.Common.gcode_segment import _words

import appTranslation as fcTranslate

fcTranslate.apply_language('strings')
_ = builtins.__dict__.get('_', gettext.gettext)


def speed_multiplier(value):
    if value <= 25:
        return 0.5 + value / 50.0
    if value <= 34:
        return value - 24
    return 10.0 + (value - 34) * 90.0 / 66.0


class BlockError(ValueError):
    """A refused line with the error number of the firmware; None: the line gets no answer (a locked controller)."""

    def __init__(self, status_code):
        super().__init__(status_code)
        self.status_code = status_code


class VirtualGrbl:
    """Execute queued blocks in virtual time; never owns a physical serial port."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.RLock()
        self.cancel = threading.Event()
        self.commands = deque()
        self.replies = deque()
        self.probe_heights = deque()
        self.probing = False
        self.position = (0.0, 0.0, 0.0)
        self.scale = 1.0
        self.absolute = True
        self.motion = 0
        self.feed = 0.0
        self.plane = 17
        self.inverse_time = False
        # ponytail: fixed rapid rate, add machine acceleration modelling if timing needs it.
        self.rapid = 3000.0
        self.speed = 1.0
        self.paused = False
        self.active = None
        self._active_acknowledged = False
        self.last_time = clock()

    def set_speed(self, value):
        with self.lock:
            self.advance()
            self.speed = speed_multiplier(value)

    def set_paused(self, paused):
        with self.lock:
            self.advance()
            self.paused = paused

    def stop(self):
        self.cancel.set()

    def write(self, data):
        with self.lock:
            if self.cancel.is_set():
                return 'cancelled'
            self.advance()
            if data == b'?':
                state = 'Hold:0' if self.paused else ('Run' if self.active or self.commands else 'Idle')
                self.replies.append(('<%s|MPos:%.6f,%.6f,%.6f|WCO:0,0,0>\n' %
                                     (state, *self.position)).encode())
            else:
                self.commands.extend(data.decode('utf-8').splitlines())
            return 'ok'

    def _begin(self, line):
        masked = re.sub(r'\([^)]*\)', '', line).split(';', 1)[0].strip().upper()
        words = _words(masked)
        values = dict(words)
        codes = [value for letter, value in words if letter == 'G']
        supported = (0, 1, 2, 3, 4, 17, 20, 21, 40, 49, 54, 80, 90, 91, 91.1, 94)
        if self.probe_heights:
            supported += (38.2,)
        if (any(code not in supported for code in codes) or
                any(not math.isfinite(value) for _, value in words) or masked.startswith('$')):
            raise ValueError('Unsupported virtual controller command')
        if 20 in codes:
            self.scale = 25.4
        if 21 in codes:
            self.scale = 1.0
        if 90 in codes:
            self.absolute = True
        if 91 in codes:
            self.absolute = False
        for code in codes:
            if code in (0, 1, 2, 3, 38.2, 80):
                self.motion = code
        self._plan_motion(values, dwell=4 in codes)
        return False  # The basic motion model replies on completion.

    def _plan_motion(self, values, *, dwell=False, checking=False):
        """Plan from parsed numeric words; never serialize a coordinate back to G-code."""
        if 'F' in values:
            self.feed = values['F'] * (1 if self.inverse_time else self.scale)
            if self.feed < 0 or not math.isfinite(self.feed):
                raise ValueError('Invalid feed')
        if self.motion == 80 and not dwell and any(axis in values for axis in 'XYZ'):
            raise BlockError(31)  # gnea: axis words without a motion mode, STATUS_GCODE_AXIS_COMMAND_CONFLICT
        start = self.position
        end = tuple((values[axis] * self.scale + (0 if self.absolute else start[i]))
                    if axis in values else start[i] for i, axis in enumerate('XYZ'))
        self.probing = self.motion in (38.2, 38.3, 38.4, 38.5) and any(a in values for a in 'XYZ') and not dwell
        if self.probing:
            end = self._probe_end(start, end, checking)
        seconds = 0.0
        arc = None
        if dwell:
            if 'P' not in values:
                raise BlockError(28)  # gnea gcode.c: "[P word missing]" STATUS_GCODE_VALUE_WORD_MISSING
            if values['P'] < 0:
                raise BlockError(4)
            seconds = values['P']
            end = start
        elif any(axis in values for axis in 'XYZ') or (self.motion in (2, 3) and
                                                       any(axis in values for axis in 'IJKR')):
            distance = math.dist(start, end)
            if self.motion in (2, 3):
                clockwise = self.motion == 2
                u, v, w = {17: (0, 1, 2), 18: (2, 0, 1), 19: (1, 2, 0)}[self.plane]
                x, y = start[u], start[v]
                dx, dy = end[u] - x, end[v] - y
                if 'R' in values:
                    radius = abs(values['R'] * self.scale)
                    chord = math.hypot(dx, dy)
                    if not chord:
                        raise BlockError(33)
                    if radius < chord / 2 - 1e-9 * max(1.0, chord):
                        raise BlockError(34)
                    height = math.sqrt(max(0.0, radius * radius - chord * chord / 4))
                    sign = (-1 if clockwise else 1) * (-1 if values['R'] < 0 else 1)
                    center = (x + dx / 2 - sign * dy * height / chord,
                              y + dy / 2 + sign * dx * height / chord)
                else:
                    center = (x + values.get('IJK'[u], 0) * self.scale,
                              y + values.get('IJK'[v], 0) * self.scale)
                    radius = math.hypot(x - center[0], y - center[1])
                delta = abs(math.hypot(end[u] - center[0], end[v] - center[1]) - radius)
                if not radius or delta > .5 or (delta > .005 and delta > .001 * radius):
                    raise BlockError(33)
                angle = math.atan2(y - center[1], x - center[0])
                finish = math.atan2(end[v] - center[1], end[u] - center[0])
                # gnea and grblHAL mc_arc: ARC_ANGULAR_TRAVEL_EPSILON 5E-7, an end this near the start is a full turn
                sweep = math.remainder(finish - angle, math.tau)
                if clockwise and sweep >= -5e-7:
                    sweep -= math.tau
                elif not clockwise and sweep <= 5e-7:
                    sweep += math.tau
                arc = (center, radius, angle, sweep, u, v)
                distance = math.hypot(radius * sweep, end[w] - start[w])
            rate = self.rapid if self.motion == 0 else self.feed
            if rate <= 0:
                raise BlockError(22)
            if self.inverse_time and self.motion != 0:
                if 'F' not in values:
                    raise BlockError(22)
                seconds = 60.0 / rate
            else:
                seconds = distance * 60.0 / rate
            seconds = self._limited_time(start, end, arc, seconds)
        if not math.isfinite(seconds) or not all(map(math.isfinite, end)):
            raise ValueError('Motion exceeds numeric range')
        self.active = [start, end, seconds, 0.0, arc]

    def _limited_time(self, start, end, arc, seconds):
        """The basic motion model has no axis limits."""
        return seconds

    def _probe_end(self, start, end, checking):
        """The end of a probe move: the injected contact height."""
        if end == start or (not checking and end[2] == start[2]):
            raise ValueError('Virtual contact height requires a move that crosses Z')
        if checking:
            return end
        if not self.probe_heights:
            raise ValueError('No virtual probe contact injected')
        height = self.probe_heights[0]
        fraction = (height - start[2]) / (end[2] - start[2])
        if not 0 <= fraction <= 1:
            raise ValueError('Invalid virtual probe contact')
        self.probe_heights.popleft()
        return (start[0] + (end[0] - start[0]) * fraction,
                start[1] + (end[1] - start[1]) * fraction, height)

    def _acknowledge(self, code):
        """Answer one line: 0 is `ok`, another number is `error:n`, None is no answer."""
        if code is not None:
            self.replies.append(b'error:%d\n' % code if code else b'ok\n')

    def _finished(self):
        """The active move has ended; True: the same line continues with a new active move."""
        return False

    def advance(self):
        with self.lock:
            now = self.clock()
            remaining = max(0.0, now - self.last_time) * self.speed
            self.last_time = now
            if self.paused or self.cancel.is_set():
                return
            while self.active is not None or self.commands:
                if self.active is None:
                    try:
                        self._active_acknowledged = self._begin(self.commands.popleft())
                        if self._active_acknowledged:
                            self._acknowledge(0)
                    except (ValueError, OverflowError) as error:
                        self._acknowledge(getattr(error, 'status_code', 20))
                        if self.paused:
                            break  # the line locked the controller (an alarm)
                        continue
                start, end, duration, elapsed, arc = self.active
                step = min(remaining, max(0.0, duration - elapsed))
                elapsed += step
                remaining -= step
                fraction = min(1.0, elapsed / duration) if duration else 1.0
                self.position = tuple(a + (b - a) * fraction for a, b in zip(start, end))
                if callable(arc) and fraction < 1:
                    self.position = arc(fraction)  # Two-leg G28/G30 rapid path.
                elif arc is not None and fraction < 1:
                    center, radius, angle, sweep, u, v = arc
                    angle += sweep * fraction
                    pos = list(self.position)
                    pos[u] = center[0] + radius * math.cos(angle)
                    pos[v] = center[1] + radius * math.sin(angle)
                    self.position = tuple(pos)
                self.active[3] = elapsed
                if fraction < 1:
                    break
                self.active = None
                if self.probing:
                    self._probe_done()
                if self._finished():
                    if self.paused:
                        break
                    continue
                if not self._active_acknowledged:
                    self._acknowledge(0)
                if self.paused:
                    break

    def _probe_done(self):
        self.last_probe = self.position
        self.replies.append(self._probe_reply())

    def _probe_reply(self):
        return ('[PRB:%.6f,%.6f,%.6f:1]\n' % self.position).encode()

    def readline(self):
        with self.lock:
            if self.cancel.is_set():
                return b''
            self.advance()
            if self.replies:
                return self.replies.popleft()
        self.cancel.wait(0.005)
        with self.lock:
            if self.cancel.is_set():
                return b''
            self.advance()
            return self.replies.popleft() if self.replies else b''


class SimulationController:
    """Private memory port with the same write-status adapter as the live streamer."""

    def __init__(self, backend):
        from .SenderVirtual import create_virtual_port
        # created on the GUI thread: a stuck E-Cut worker must not freeze the window for the 5 s of a connect
        self.port = create_virtual_port(backend, init_timeout=1.0)
        self._grbl = backend in ('virtual_grbl', 'virtual_grblhal')
        self._status_scales = deque()
        self._wco = None                # the last work offset of a report, mm: not every report has it
        self.cancel = threading.Event()
        self.position = (0.0, 0.0, 0.0)
        self.paused = False
        self.host_tool_change = False   # the Sender paused the job at an M6 (a controller with no tool change)
        self.speed_supported = callable(getattr(self.port, 'set_speed', None))
        self.probe_heights = getattr(self.port, 'probe_heights', None)
        self.port.reset_input_buffer()  # startup is not an unexpected reset in the job

    def write(self, data):
        if self.cancel.is_set():
            return 'cancelled'
        count = self.port.write(data)
        if self._grbl and data == b'?' and count == 1:
            self._status_scales.append(25.4 if self.port.settings[13] else 1.0)
        return 'ok' if count == len(data) else 'port_error'

    def readline(self):
        return b'' if self.cancel.is_set() else self.port.readline()

    def set_speed(self, value):
        if self.speed_supported:
            self.port.set_speed(value)

    def set_paused(self, paused):
        if self.cancel.is_set():
            return
        if not paused and self.host_tool_change:
            # the Resume of a host tool change: the worker writes the restart lines, nothing goes to the port here
            self.host_tool_change = False
        elif not paused and self.port.pending_tool_change is not None:
            self.port.confirm_tool_change(self.port.pending_tool_change,
                                          getattr(self.port, 'tool_change_token', None))
        elif not paused and self._grbl:
            self.port.resume_when_held()  # the firmware ignores ~ while it still brakes (Hold:1)
        else:
            self.write(b'!' if paused else b'~')
        self.paused = paused

    def stop(self):
        if not self.cancel.is_set():
            self.cancel.set()
            if self.port.is_open:
                self.port.write(b'\x18')

    def close(self):
        self.port.close()

    def parse_status(self, text):
        from appPlugins.Common.grbl.grbl_protocol import parse_grbl_status_report
        report = parse_grbl_status_report(text)
        if report is not None and self._grbl:
            # Use report units at poll time, even if a later block changed $13.
            scale = self._status_scales.popleft() if self._status_scales else (
                25.4 if self.port.settings[13] else 1.0)
            for key in ('mpos', 'wpos', 'wco'):
                if key in report:
                    report[key] = tuple(value * scale for value in report[key])
            if 'feed' in report:
                report['feed'] *= scale
        if report is not None:
            # a report has the machine or the work position ($10), and the offset only sometimes
            self._wco = report.get('wco', self._wco)
            if self._wco is not None:
                report['wco'] = self._wco
            if self._wco is not None and 'mpos' in report and 'wpos' not in report:
                report['wpos'] = tuple(a - b for a, b in zip(report['mpos'], self._wco))
            elif self._wco is not None and 'wpos' in report and 'mpos' not in report:
                report['mpos'] = tuple(a + b for a, b in zip(report['wpos'], self._wco))
        return report

    def transact(self, command, timeout=2.0):
        """Write one line (bytes with its line end) and read the answer up to its `ok`.

        :return: the text lines before the `ok`, or None for an error, an alarm, a stop or no answer.
        """
        if self.write(command) != 'ok':
            return None
        lines, deadline = [], time.monotonic() + timeout
        while not self.cancel.is_set() and time.monotonic() < deadline:
            raw = self.readline()
            if not raw:
                self.cancel.wait(.005)
                continue
            text = raw.decode('utf-8', errors='replace').strip()
            if text == 'ok':
                return '\n'.join(lines)
            if text.lower().startswith(('error:', 'alarm:')):
                return None
            lines.append(text)
        return None

    def job_start(self):
        """The JobStart of the virtual controller (`$G`, `$#` and `?`), as a real Start reads it; None if a read
        fails."""
        from appPlugins.Common.grbl.grbl_protocol import parse_grbl_modal, parse_grbl_work_offset
        from .SenderGen import JobStart
        modal_text, offsets_text = self.transact(b'$G\n'), self.transact(b'$#\n')
        if modal_text is None or offsets_text is None or self.write(b'?') != 'ok':
            return None
        report, deadline = None, time.monotonic() + 2.0
        while report is None and not self.cancel.is_set() and time.monotonic() < deadline:
            raw = self.readline()
            text = raw.decode('utf-8', errors='replace').strip() if raw else ''
            report = self.parse_status(text) if text.startswith('<') else None
            if not raw:
                self.cancel.wait(.005)
        modal = parse_grbl_modal(modal_text)
        units = {'inch': 'IN', 'mm': 'MM'}.get(modal['units'])
        if report is None or 'mpos' not in report or units is None or modal['wcs'] is None:
            return None
        try:
            offset = parse_grbl_work_offset(offsets_text, modal['wcs'])
        except ValueError:
            return None
        # parse_status() gives mm; the offsets are in the report units ($13)
        offset_scale = 25.4 if self._grbl and self.port.settings[13] else 1.0
        to_units = 1 / 25.4 if units == 'IN' else 1.0
        pos = tuple((m - o * offset_scale) * to_units for m, o in zip(report['mpos'][:3], offset))
        # as the Sender reads it at a real Start (_read_job_start): the F of `$G` in the report units
        feed = None if modal['feed'] is None else modal['feed'] * offset_scale * to_units
        return JobStart.from_live(pos, units, modal, feed=feed, spindle=modal['spindle'],
                                  speed=modal['speed'], coolant=modal['coolant'] or ())

    def exit_check(self):
        """$C is a reset boundary, not a program block with an ordinary ack."""
        self.port.reset_input_buffer()
        self._status_scales.clear()
        if self.write(b'$C\n') != 'ok':
            raise ValueError('Could not exit virtual Check mode')
        deadline = time.monotonic() + 2.0
        while not self.cancel.is_set() and time.monotonic() < deadline:
            self.write(b'?')
            while self.port.in_waiting and not self.cancel.is_set():
                text = self.readline().decode('ascii', errors='replace').strip()
                report = self.parse_status(text)
                if report and report['state'] == 'Idle':
                    return
                if text.lower().startswith(('alarm:', 'error:')):
                    raise ValueError(text)
            self.cancel.wait(.01)
        if not self.cancel.is_set():
            raise TimeoutError('Virtual controller did not return to Idle after Check')

    def wait_idle(self, event):
        """Upload acknowledgements are not execution completion (notably for E-Cut)."""
        last_reply = time.monotonic()
        next_poll = 0.0
        while not self.cancel.is_set():
            now = time.monotonic()
            if now >= next_poll:
                if self.write(b'?') != 'ok':
                    return False
                next_poll = now + .05
            raw = self.readline()
            if raw:
                last_reply = now
                text = raw.decode('utf-8', errors='replace').strip()
                report = self.parse_status(text)
                if report is not None:
                    self.position = tuple(report.get('mpos', self.position))
                    self.paused = report['state'].split(':')[0] in ('Hold', 'Door', 'Tool')
                    event('status', report)
                    queue = getattr(self.port, 'get_queue_state', None)
                    if report['state'] == 'Idle' and (not callable(queue) or queue()['idle']):
                        return True
                    if report['state'].split(':')[0] == 'Alarm':
                        raise ValueError(text)
                elif text.lower().startswith(('alarm:', 'error:')):
                    raise ValueError(text)
                else:
                    event('console', text)
            if now - last_reply > 5:
                raise TimeoutError('Virtual controller stopped replying')
            self.cancel.wait(.005)
        return False


class SimulationDialog(QtWidgets.QDialog):
    def __init__(self, tool):
        super().__init__(tool)
        self.setWindowTitle(_("G-code simulation"))
        self.setModal(False)
        selected = tool.ui.controller_combo.currentData()
        self.backend = selected if str(selected).startswith('virtual_') else 'virtual_' + str(selected)
        if self.backend not in ('virtual_grbl', 'virtual_grblhal', 'virtual_ecut'):
            self.backend = 'virtual_grbl'
        family = {'virtual_grbl': 'GRBL', 'virtual_grblhal': 'grblHAL', 'virtual_ecut': 'E-Cut'}[self.backend]
        self.setWindowTitle(_("G-code simulation") + ' — ' + family + ' (' + _("memory only") + ')')
        self.controller = None
        self.running = False
        self.closing = False
        self.height_map = self.units = None     # the 3D view can read these before the first Start
        self.preview, self.progress = ([], ()), 0
        self.saved_progress = None      # the progress bar value before the first run: it comes back at the close
        layout = QtWidgets.QVBoxLayout(self)
        self.speed_label = FCLabel(_("Speed") + ': 1.00×')
        layout.addWidget(self.speed_label)
        self.slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.slider.setRange(0, 100)
        self.slider.setValue(25)
        self.slider.setToolTip(_("Simulation speed from 0.5× to 100× of real time. "
                                 "It can be changed while the simulation runs."))
        speed_layout = QtWidgets.QHBoxLayout()
        speed_layout.addWidget(self.slider, 1)
        self.reset_speed_button = QtWidgets.QToolButton()
        self.reset_speed_button.setText(_("Reset"))
        self.reset_speed_button.setToolTip(_("Reset simulation speed to 1×."))
        self.reset_speed_button.setAutoRaise(True)
        self.reset_speed_button.clicked.connect(lambda: self.slider.setValue(25))
        if self.backend == 'virtual_ecut':
            self.slider.setEnabled(False)
            self.reset_speed_button.setEnabled(False)
            self.speed_label.setText(_("E-Cut: host execution speed (no speed scaling)"))
        speed_layout.addWidget(self.reset_speed_button)
        layout.addLayout(speed_layout)
        buttons = QtWidgets.QHBoxLayout()
        layout.addLayout(buttons)
        self.start_button = FCButton(_("Start"))
        self.stop_button = FCButton(_("Stop"))
        self.pause_button = FCButton(_("Pause"))
        self.close_button = FCButton(_("Close"))
        for button in (self.start_button, self.stop_button, self.pause_button, self.close_button):
            buttons.addWidget(button)
        self.start_button.setToolTip(_("Runs the loaded G-code on a virtual controller. "
                                       "No machine moves and nothing is sent to a serial port."))
        self.stop_button.setToolTip(_("Stops the running simulation."))
        self.pause_button.setToolTip(_("Pauses the simulation; click again to resume."))
        self.close_button.setToolTip(_("Stops the simulation and closes this window."))
        self.stop_button.setEnabled(False)
        self.pause_button.setEnabled(False)
        self.slider.valueChanged.connect(self.change_speed)
        self.start_button.clicked.connect(tool._start_simulation)
        self.stop_button.clicked.connect(self.stop)
        self.pause_button.clicked.connect(self.pause_resume)
        self.close_button.clicked.connect(self.close)

    def change_speed(self, value):
        if self.backend == 'virtual_ecut':
            return
        self.speed_label.setText(_("Speed") + ': %.2f×' % speed_multiplier(value))
        if self.controller is not None:
            self.controller.set_speed(value)

    def stop(self):
        if self.controller is not None:
            self.controller.stop()
        self.stop_button.setEnabled(False)
        self.pause_button.setEnabled(False)

    def pause_resume(self):
        if self.controller is not None:
            if self.controller.paused and self.controller.port.pending_tool_change is not None:
                answer = QtWidgets.QMessageBox.question(
                    self, _("Virtual tool change"),
                    _("Confirm the tool change in memory and continue? No physical tool is verified."),
                    QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                    QtWidgets.QMessageBox.StandardButton.No)
                if answer != QtWidgets.QMessageBox.StandardButton.Yes:
                    return
            self.controller.set_paused(not self.controller.paused)
            self.pause_button.setText(_("Resume") if self.controller.paused else _("Pause"))

    def closeEvent(self, event):
        self.closing = True
        self.stop()
        self.parent()._close_simulation()
        super().closeEvent(event)

    def reject(self):
        self.close()
