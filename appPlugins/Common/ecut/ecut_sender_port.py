# ##########################################################
# FlatCAM Evo: E-Cut host sender connection                #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     10/20/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################
"""In-process serial facade; one worker owns every E-Cut board operation."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import copy
import math
import struct
import threading
import time

import serial

from .ecut_config import PLANNER_TUNING_FIELDS, SpindleControl, check_planner_tuning
from .ecut_controller import EcutAPI, EcutInterlocked, State
from .ecut_protocol import Cmd, EcutError, EcutUsbError


class _Interrupted(BaseException):
    """Unwind a synchronous planner after close, stop or a session reset."""


@dataclass
class _ProgramRequest:
    epoch: int
    lines: tuple
    event: threading.Event = field(default_factory=threading.Event)
    error: Exception | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)


@dataclass
class _JogRequest:
    epoch: int
    axis: int
    direction: int
    feed_mm_min: float
    deadline: float
    stop: threading.Event = field(default_factory=threading.Event)


@dataclass
class _MotionRequest:
    epoch: int
    operation: str
    arguments: tuple
    deadline: float
    event: threading.Event = field(default_factory=threading.Event)
    error: Exception | None = None
    result: dict | None = None


class EcutSenderPort:
    # The G-code Sender detects the adapter by this banner (its banner check).
    BANNER = "E-Cut host adapter 1.0 ['$' for help]"
    MAX_PENDING_BYTES = 65536
    MAX_LINE_BYTES = 4096
    MAX_CONTROLS = 256
    MAX_PROGRAM_BYTES = 32 * 1024 * 1024
    MAX_PROGRAM_LINES = 1000000
    PREPARE_TIMEOUT = 30.0
    HOLD_STATUS_MAX_AGE = 0.5
    INIT_TIMEOUT = 5.0
    JOIN_TIMEOUT = 5.0
    JOG_LEASE_SECONDS = 0.25
    MOTION_REQUEST_TIMEOUT = 40.0
    CALIBRATION_WATCHDOG = 35.0
    REALTIME = frozenset((ord('?'), ord('!'), ord('~'), 0x18, 0x84, 0x85,
                          *range(0x90, 0x9f), 0xa0, 0xa1))

    def __init__(self, api=None, settings_path=None, timeout=0.1, write_timeout=1.0, *, engine=None,
                 planner_tuning=None, machine_values=None, on_machine_values=None, on_save_failed=None):
        """``planner_tuning``: the 4 values of set_planner_tuning() as a dict; they act also on the startup blocks.
        ``machine_values``: see EcutGcodeEngine; the host stores these parts, not the settings file.
        ``on_machine_values``: called on the worker thread with the new machine values after a change of them.
        ``on_save_failed``: called with the reason when the settings file cannot be written, also on the worker."""
        if planner_tuning is not None:
            check_planner_tuning(**planner_tuning)
            planner_tuning = dict(planner_tuning)
        self._planner_tuning = planner_tuning
        self._machine_values = machine_values
        self._on_machine_values = on_machine_values
        self._on_save_failed = on_save_failed
        self.timeout = timeout
        self.write_timeout = write_timeout
        self.dtr = True
        self.tool_change_callback = None
        self._api = api
        self._engine = engine
        self._settings_path = settings_path
        self._condition = threading.Condition()
        self._rx = bytearray()
        self._partial = bytearray()
        self._partial_discard_code = None
        self._lines = deque()
        self._controls = deque()
        self._queued_bytes = 0
        self._epoch = 0
        self._discard_generation = 0
        self._closing = False
        self._open = True
        self._active = False
        self._held = False
        self._stop_wait = False
        self._servicing = False
        self._pending_tool_change = None
        self._pause_reason = None
        self._announced_tool = None
        self._tool_change_token = None
        self._wake_banner = True
        self._utf8_remaining = 0
        self._startup_pending = True
        self._prepare_request = None
        self._preparing = None  # the request that the worker plans now
        self._jog_request = None
        self._motion_request = None
        self._motion_settings_snapshot = None
        self._prepared_job = None
        self._prepared_lines = ()
        self._prepared_index = 0
        self._prepared_ready = False
        self._program_failed = False
        self._alarm_announced = False
        self._status_frame = None
        self._status_frame_at = 0.0
        self._startup_error = None
        self._close_error = None
        self._ready = threading.Event()
        self._worker = threading.Thread(target=self._run, name='EcutSenderPort', daemon=True)
        self._worker.start()
        if not self._ready.wait(self.INIT_TIMEOUT):
            self.close()
            raise serial.SerialException('E-Cut initialization timed out')
        if self._startup_error is not None:
            self._worker.join(self.JOIN_TIMEOUT)
            raise serial.SerialException(str(self._startup_error)) from self._startup_error

    @property
    def is_open(self):
        with self._condition:
            return self._open and not self._closing

    @property
    def in_waiting(self):
        with self._condition:
            return len(self._rx)

    @property
    def pending_tool_change(self):
        with self._condition:
            return self._pending_tool_change

    @property
    def pause_reason(self):
        with self._condition:
            return self._pause_reason

    @property
    def tool_change_token(self):
        with self._condition:
            return self._tool_change_token

    @property
    def probe_retract_mm(self):
        """After a probe contact the adapter lifts the tool this far (mm) by itself, at most to the probe start."""
        return self._api.config.probe.retract_mm

    @property
    def jogging(self):
        with self._condition:
            return self._jog_request is not None

    def start_jog(self, axis, direction=0, feed_mm_min=None):
        """Lease a jog to the board worker; callers must refresh while held."""
        if type(axis) is not int or not 0 <= axis < 6:
            raise ValueError('Jog axis must be an integer from 0 to 5')
        if type(direction) is not int or direction not in (0, 1):
            raise ValueError('Jog direction must be 0 or 1')
        if (not isinstance(feed_mm_min, (int, float)) or isinstance(feed_mm_min, bool)
                or not math.isfinite(feed_mm_min) or feed_mm_min <= 0):
            raise ValueError('Jog feed must be finite and positive')
        with self._condition:
            self._require_open()
            if (self._active or self._held or self._startup_pending or self._lines or self._partial
                    or self._controls or self._pending_tool_change is not None or self._program_failed
                    or self._prepare_request is not None or self._prepared_job is not None
                    or self._jog_request is not None or self._motion_request is not None or self._engine.check_mode
                    or self._api.hold_requested
                    or not (self._api.state == State.IDLE
                            or (self._api.state == State.ESTOP and self._api.limits_triggered))):
                raise serial.SerialException('E-Cut is busy or in check mode; cannot jog')
            self._jog_request = _JogRequest(self._epoch, axis, direction, feed_mm_min,
                                            time.monotonic() + self.JOG_LEASE_SECONDS)
            self._condition.notify_all()

    def single_axis_homing_axes(self):
        return self._engine.single_axis_homing_axes()

    def get_motion_settings(self):
        with self._condition:
            if self._motion_settings_snapshot is None:
                raise serial.SerialException('E-Cut machine settings are not ready')
            return copy.deepcopy(self._motion_settings_snapshot)

    def _cache_motion_settings(self):
        getter = getattr(self._engine, 'get_motion_settings', None)
        if getter is not None:
            snapshot = getter()
            with self._condition:
                previous, self._motion_settings_snapshot = self._motion_settings_snapshot, snapshot
            # a refused request leaves the values as they were, so only a real change is reported
            if self._on_machine_values is not None and previous is not None:
                values = self._machine_parts(snapshot)
                if values != self._machine_parts(previous):
                    self._on_machine_values(copy.deepcopy(values))

    @staticmethod
    def _machine_parts(snapshot):
        """The machine values of a motion settings snapshot, in the form of ``machine_values``."""
        return {'machine': {key: value for key, value in snapshot['hardware'].items()
                            if key not in PLANNER_TUNING_FIELDS},
                'motor_setup': snapshot['motors']}

    def save_motion_settings(self, payload):
        return self._request_motion('save_motion_settings', copy.deepcopy(payload))

    def set_planner_tuning(self, profile, scurve_strength, rapid_acceleration_percent, rapid_settle_ms):
        """The planner settings of the application, for the next planned path. Not stored by the driver.

        Raises ValueError for a value out of range and serial.SerialException while the E-Cut is not idle;
        nothing changes then.
        """
        values = (profile, scurve_strength, rapid_acceleration_percent, rapid_settle_ms)
        check_planner_tuning(*values)
        self._request_motion('set_planner_tuning', *values)

    def get_planner_tuning(self):
        """The present values, with the keys of EcutBoardConfig (no USB; safe from the GUI thread)."""
        hardware = self.get_motion_settings()['hardware']
        return {name: hardware[name] for name in PLANNER_TUNING_FIELDS}

    def calibration_move(self, axis, distance, feed, revision):
        """XYZ: mm and mm/min; A: degrees and degrees/min."""
        return self._request_motion('calibration_move', axis, distance, feed, revision)

    def reference_axes(self, axes):
        """Manual machine home of the axes (0..3) at the current position."""
        return self._request_motion('reference_axes', list(axes))

    def set_manual_output(self, pin, active, revision):
        if type(pin) is not int or not 0 <= pin < 8 or type(active) is not bool:
            raise ValueError('Manual output requires pin 0..7 and a boolean physical level')
        return self._request_motion('set_manual_output', pin, active, revision)

    def effective_inputs(self):
        """The input map of the present config (no USB; safe from the GUI thread)."""
        return self._api.effective_inputs()

    def effective_outputs(self):
        """The output map of the present config (no USB; safe from the GUI thread)."""
        return self._api.effective_outputs()

    def get_io_state(self):
        """Read the last worker status without accessing USB on the caller thread."""
        with self._condition:
            frame = self._status_frame
            age = max(0.0, time.monotonic() - self._status_frame_at) if frame is not None else None
            connected = self._open and not self._closing
            busy = (self._active or self._held or self._startup_pending or bool(self._lines)
                    or bool(self._partial) or self._pending_tool_change is not None
                    or self._prepare_request is not None or self._prepared_job is not None
                    or self._jog_request is not None or self._motion_request is not None
                    or self._program_failed or self._engine.check_mode or self._api.state != State.IDLE)
            return {'connected': connected, 'fresh': bool(connected and age is not None and age <= .5),
                    'age_s': age, 'configured': bool(frame is not None and frame.configured),
                    'inputs': int(frame.inputs_0_15) & 0xffff if frame is not None else 0,
                    'outputs': int(frame.outputs) & 0xff if frame is not None else 0, 'busy': bool(busy),
                    'homed_axes': list(self._api.homed_axes),
                    'logical_inputs': self._api.logical_inputs}

    def request_spindle(self, command, *, guard=None):
        """Queue a spindle-only command. A widget-free guard returns a refusal reason at board dispatch."""
        with self._condition:
            self._require_open()
            if self._program_failed and not command.startswith('M5'):
                raise serial.SerialException('E-Cut program requires reset')
            if len(self._controls) >= self.MAX_CONTROLS:
                raise serial.SerialTimeoutException('E-Cut control queue is full')
            self._controls.append(('spindle', (self._epoch, command, guard)))
            self._condition.notify_all()

    def available_overrides(self):
        """The overrides that the worker accepts now: a set of 'feed', 'rapid', 'spindle' and 'coolant' (for the UI).

        A prepared program takes only the feed override, and only while it runs. A jog takes none.
        """
        with self._condition:
            if not self._open or self._closing or self._motion_request is not None or self._jog_request is not None:
                return set()
            if self._prepare_request is not None or self._prepared_job is not None:
                return {'feed'} if self._prepared_ready else set()
            if self._engine.check_mode or self._api.state not in (State.IDLE, State.RUNNING, State.PAUSED):
                return set()
            if self._held or self._api.state == State.PAUSED or self._engine.pause_reason is not None:
                return {'feed', 'rapid'}
            return {'feed', 'rapid', 'spindle', 'coolant'}

    def get_queue_state(self):
        """Host-side queue for the Sender, readable from the GUI thread; O(1), no USB access.

        lines_waiting: complete lines accepted from the Sender, not yet started by the worker.
        blocks_waiting / blocks_active / records_unsent: motion of the running G-code call (a prepared
        program runs in batches, so later batches are not counted; 'program' says one is running).
        board_queued: True/False from a fresh board report (FIFO not empty or motion busy), else None.
        The board reports free FIFO units, not records, so no count of records on the board exists.
        """
        with self._condition:
            lines = len(self._lines)
            busy = bool(self._active or self._held or lines or self._pending_tool_change is not None
                        or self._prepare_request is not None or self._prepared_job is not None
                        or self._jog_request is not None or self._motion_request is not None
                        or self._api.state in (State.RUNNING, State.PAUSED))
            program = self._prepared_job is not None
            line, total = (self._engine.program_line, self._engine.program_lines) if program else (0, 0)
            frame = self._status_frame
            fresh = (self._open and not self._closing and frame is not None and frame.configured
                     and time.monotonic() - self._status_frame_at <= self.HOLD_STATUS_MAX_AGE)
            board = bool(frame.motion_busy or frame.fifo_free != 12000) if fresh else None
            motion = self._api.queue_state()
        # an unknown board is not idle
        return {'idle': not busy and board is False, 'lines_waiting': lines, 'program': program,
                'program_line': line, 'program_lines': total,
                'blocks_waiting': motion['blocks_waiting'], 'blocks_active': motion['blocks_active'],
                'records_unsent': motion['records_unsent'], 'board_queued': board}

    def _request_motion(self, operation, *arguments):
        if threading.current_thread() is self._worker:
            raise serial.SerialException('Motion settings cannot block the E-Cut worker')
        with self._condition:
            self._require_open()
            if (self._active or self._held or self._startup_pending or self._lines or self._partial
                    or self._controls or self._pending_tool_change is not None or self._program_failed
                    or self._prepare_request is not None or self._prepared_job is not None
                    or self._jog_request is not None or self._motion_request is not None
                    or self._engine.check_mode or self._api.hold_requested or self._api.state != State.IDLE):
                raise serial.SerialException('E-Cut is busy or in check mode; cannot tune motion or outputs')
            request = _MotionRequest(self._epoch, operation, arguments,
                                      time.monotonic() + self.MOTION_REQUEST_TIMEOUT)
            self._motion_request = request
            self._condition.notify_all()
        if not request.event.wait(self.MOTION_REQUEST_TIMEOUT):
            with self._condition:
                if not request.event.is_set():
                    request.error = serial.SerialTimeoutException('E-Cut motion request timed out; inspect machine state')
                    request.event.set()
                    self._condition.notify_all()
        if request.error is not None:
            raise serial.SerialException(str(request.error)) from request.error
        return request.result

    def _manual_output_on_worker(self, pin, active, revision):
        self._engine._require_tuning_idle(revision)
        frame = self._api._wait_for_rx(.5)
        if frame is None or not frame.configured or frame.motion_busy or self._api.state != State.IDLE:
            raise ValueError('Fresh configured idle board status required for manual output')
        if not self._api._initialized or self._api.config.to_dict() != self._api._initialized_config:
            raise ValueError('Manual output requires initialization with the current configuration')
        # The interlock is about what the output does: an inverted output starts its load at the low level.
        energize = any(sig.enabled and sig.pin == pin and bool(active) != bool(sig.inverted)
                       for sig in self._api.config.outputs.values())
        if not any(sig.enabled and sig.pin == pin for sig in self._api.config.outputs.values()):
            energize = bool(active)
        if energize:
            self._api._check_resume_inputs()
        mask = frame.outputs | (1 << pin) if active else frame.outputs & ~(1 << pin)
        logical = {name: bool(mask & (1 << sig.pin)) != bool(sig.inverted)
                   for name, sig in self._api.config.outputs.items()
                   if sig.enabled and not name.startswith(('STEP_', 'DIR_'))}
        if logical.get('SPINDLE_CW') and logical.get('SPINDLE_CCW'):
            raise ValueError('Conflicting spindle directions; stop the spindle before reversing')
        stopping = self._api.spindle_spinning and not logical.get(self._api._spindle_direction)
        self._api._usb.cmd(Cmd.SET_OUTPUTS, struct.pack('>III', 0, 0xffff, mask & 0xffff))
        self._api._expected_outputs = mask & 0xffff
        self._api._logical_outputs = logical
        # Keep a nonzero DAC speed guarded until an explicit M5 clears it.
        if any(sig.enabled and sig.pin == pin for name, sig in self._api.config.outputs.items()
               if name in ('SPINDLE_CW', 'SPINDLE_CCW', 'SPINDLE_PWM')):
            direction = next((name for name in ('SPINDLE_CW', 'SPINDLE_CCW')
                              if self._api._logical_outputs.get(name)), None)
            self._api._spindle_direction = direction
            self._engine._parser.spindle = {'SPINDLE_CW': 3, 'SPINDLE_CCW': 4}.get(direction, 5)
        self._engine._parser.coolant = {code for name, code in (('MIST', 7), ('FLOOD', 8))
                                       if self._api._logical_outputs.get(name, False)}
        self._api._drain_rx()
        end = time.monotonic() + 1.0
        while time.monotonic() < end:
            frame = self._api.poll()
            if energize and self._api.state in (State.ESTOP, State.ERROR, State.PAUSED):
                raise serial.SerialException('Manual output activation interrupted by interlock')
            if frame is not None and frame.outputs == mask & 0xffff:
                if stopping:
                    self._api._spindle_dwell(self._api.config.spindle.dwell_off_seconds)
                return self.get_io_state()
            time.sleep(.001)
        self._api._initialized = False
        self._api._set_state(State.ERROR)
        raise serial.SerialException('Timeout verifying manual output readback')

    def _motion_on_worker(self, request):
        try:
            self._service_controls()
            if request.epoch != self._epoch or request.event.is_set():
                raise _Interrupted()
            if request.operation == 'calibration_move':
                request.deadline = time.monotonic() + self.CALIBRATION_WATCHDOG
            if request.operation == 'set_manual_output':
                request.result = self._manual_output_on_worker(*request.arguments)
            else:
                request.result = getattr(self._engine, request.operation)(*request.arguments)
        except _Interrupted:
            if request.error is None:
                request.error = serial.SerialException('E-Cut motion request cancelled; inspect machine state')
            raise
        except Exception as error:
            request.error = error
            # a refused request keeps the connection, as a refused G-code line does (_error_replies);
            # a USB failure or a program defect still closes the adapter
            if not hasattr(error, 'code') and not isinstance(error, ValueError) and (
                    isinstance(error, EcutUsbError) or not isinstance(error, EcutError)):
                raise
        finally:
            self._cache_motion_settings()
            with self._condition:
                if self._motion_request is request:
                    self._motion_request = None
                self._active = False
                request.event.set()
                self._condition.notify_all()

    def refresh_jog(self):
        with self._condition:
            request = self._jog_request
            if request is None or not self._jog_continue(request):
                return False
            request.deadline = time.monotonic() + self.JOG_LEASE_SECONDS
            return True

    def stop_jog(self):
        with self._condition:
            if self._jog_request is not None:
                self._jog_request.stop.set()
            self._condition.notify_all()

    def _jog_continue(self, request):
        with self._condition:
            live = (self._jog_request is request and request.epoch == self._epoch
                    and not self._closing and not request.stop.is_set()
                    and time.monotonic() < request.deadline)
            if not live:
                request.stop.set()
            return live

    def _jog_on_worker(self, request):
        try:
            if self._jog_continue(request):
                if self._api.state == State.ESTOP and self._api.limits_triggered and not self._engine.check_mode:
                    self._jog_off_limit(request)
                    return
                if self._api.state != State.IDLE or self._engine.check_mode:
                    self._emit(['error:3', '[MSG:E-Cut is not idle; cannot jog]'])
                    return
                self._api.jog_start(request.axis, request.direction, request.feed_mm_min,
                                    should_continue=lambda: self._jog_continue(request))
        except ValueError as error:
            self._emit(['error:3', '[MSG:%s]' % error])
        except EcutError as error:
            # refused before any motion (for example a disabled axis): the connection stays
            # ESTOP: a limit or E-stop input stopped the jog; the run loop reports the alarm
            if isinstance(error, EcutUsbError) or self._api.state not in (State.IDLE, State.ESTOP):
                raise
            if self._api.state == State.IDLE:
                self._emit(['error:3', '[MSG:E-Cut: %s]' % error])
        finally:
            with self._condition:
                if self._jog_request is request:
                    self._jog_request = None
                self._condition.notify_all()

    def _jog_off_limit(self, request):
        try:
            self._api.jog_off_limit(request.axis, request.direction, request.feed_mm_min,
                                    should_continue=lambda: self._jog_continue(request))
        except EcutError as error:
            if isinstance(error, EcutUsbError) or self._api.state != State.ESTOP:
                raise
            self._emit(['error:9', '[MSG:E-Cut: %s]' % error])
        else:
            self._emit(['[MSG:E-Cut: %s]' % self._api.fault_reason])

    def _require_open(self):
        if not self._open or self._closing:
            raise serial.SerialException('E-Cut connection is closed')

    def _clear_commands(self):
        self._startup_pending = False  # cancellation also cancels startup that has not run yet
        self._lines.clear()
        self._partial.clear()
        self._partial_discard_code = None
        self._utf8_remaining = 0
        self._queued_bytes = 0
        self._controls.clear()
        if self._jog_request is not None:
            self._jog_request.stop.set()
            self._jog_request = None
        self._tool_change_token = None
        if self._prepare_request is not None:
            self._prepare_request.error = serial.SerialException('E-Cut program preparation cancelled')
            self._prepare_request.event.set()
            self._prepare_request = None
        if self._motion_request is not None:
            self._motion_request.error = serial.SerialException('E-Cut motion request cancelled; inspect machine state')
            self._motion_request.event.set()
            self._motion_request = None
        self._prepared_job = None
        self._prepared_lines = ()
        self._prepared_index = 0
        self._prepared_ready = False
        self._epoch += 1
        self._condition.notify_all()

    @staticmethod
    def _reply_error_code(replies):
        """The last error:N code of a reply block, or None when it has none."""
        failed = [reply for reply in replies if reply.startswith('error:')]
        if not failed:
            return None
        try:
            return int(failed[-1].split(':')[1])
        except (IndexError, ValueError):
            return 20

    def _discard_queued_lines(self, code, dropped_self=False):
        """Drop ordinary lines already queued behind a failed line. The caller holds
        the condition and emits the returned replies: an explanation, then one error
        per dropped line, so the sender's reply accounting stays intact. A rejected
        modal change (e.g. units) must not let the next pipelined move run on the old
        state. Realtime controls are kept, and writes after the caller releases the
        condition are legitimate subsequent commands again. The discard generation
        also cancels writers that were already blocked waiting for queue space when
        the failure happened: their bytes were submitted before the failure, so they
        must not resume into the freed space and run as stale moves. (A separate
        counter, not ``_epoch``, so prepared/motion/tool lifecycle is untouched.)
        ``dropped_self`` counts the already-popped line that is being discarded
        itself (a partial line that was started before the failure); a partial line
        still being written carries ``code`` through its completion."""
        if self._prepared_job is not None or self._prepare_request is not None:
            return []       # a prepared upload is not ordinary pipelined commands
        self._discard_generation += 1
        dropped = 1 if dropped_self else 0
        while self._lines:
            _, raw, _discard_code = self._lines.popleft()
            self._queued_bytes -= len(raw)
            dropped += 1
        if self._partial:
            self._partial_discard_code = code
        self._condition.notify_all()        # queue space, and blocked writers recheck
        if not dropped:
            return []
        return (['[MSG:E-Cut: queued commands after a failed line were discarded]']
                + ['error:%d' % code] * dropped)

    def prepare_program(self, lines):
        """Preflight on the board worker, then accept an exact source upload."""
        if threading.current_thread() is self._worker:
            raise serial.SerialException('Program preparation cannot block the E-Cut worker')
        expected = []
        total = 0
        for line in lines:
            if not isinstance(line, str) or not line or '\r' in line or '\n' in line:
                raise ValueError('Program requires nonempty source lines without line endings')
            try:
                raw = line.encode('utf-8')
            except UnicodeEncodeError as error:
                raise ValueError('E-Cut program source must be UTF-8 text') from error
            # In encoded text every byte >= 0x80 is part of a character, so only ASCII bytes can be commands.
            if len(raw) > self.MAX_LINE_BYTES or any(value in self.REALTIME for value in raw if value < 0x80):
                raise ValueError('Program source contains a real-time byte or an oversized line')
            total += len(raw) + 1
            if total > self.MAX_PROGRAM_BYTES or len(expected) >= self.MAX_PROGRAM_LINES:
                raise ValueError('E-Cut program exceeds the bounded host program capacity')
            expected.append(raw)
        if not expected:
            raise ValueError('E-Cut program is empty')
        with self._condition:
            self._require_open()
            if (self._active or self._held or self._startup_pending or self._lines or self._partial
                    or self._controls or self._pending_tool_change is not None or self._program_failed
                    or self._prepare_request is not None or self._prepared_job is not None
                    or self._jog_request is not None or self._motion_request is not None):
                raise serial.SerialException('E-Cut is busy; cannot prepare a program')
            request = _ProgramRequest(self._epoch, tuple(expected))
            self._prepare_request = request
            self._condition.notify_all()
        if not request.event.wait(max(self.PREPARE_TIMEOUT, len(expected) / 5000.0)):
            with self._condition:
                if not request.event.is_set():
                    request.cancelled.set()  # the planning checkpoint ends the planner
                    request.error = serial.SerialTimeoutException('E-Cut program preparation timed out')
                    if self._prepare_request is request:
                        self._prepare_request = None
                    request.event.set()
        if request.error is not None:
            raise serial.SerialException(str(request.error)) from request.error

    def _prepare_on_worker(self, request):
        self._preparing = request
        try:
            if self._api.state != State.IDLE:
                raise serial.SerialException('E-Cut board is not idle; cannot prepare a program')
            if self._engine.check_mode:
                raise serial.SerialException('Whole-program upload is unavailable in check mode')
            job = self._engine.prepare_program([raw.decode('utf-8') for raw in request.lines])
            if job is None:
                raise serial.SerialException('E-Cut program preparation returned no job')
            with self._condition:
                if self._prepare_request is request and request.epoch == self._epoch and not self._closing:
                    self._prepared_job = job
                    self._prepared_lines = request.lines
                    self._prepared_index = 0
                    self._prepared_ready = False
                    self._engine.program_line = self._engine.program_lines = 0  # not the job before
        except _Interrupted:
            if request.error is None:
                request.error = serial.SerialException('E-Cut program preparation interrupted')
            raise
        except Exception as error:
            request.error = error
        finally:
            self._preparing = None
            with self._condition:
                if self._prepare_request is request:
                    self._prepare_request = None
                request.event.set()

    def _accept_prepared_line(self, raw):
        with self._condition:
            if self._prepared_job is None:
                return False
            if (self._prepared_index >= len(self._prepared_lines)
                    or raw != self._prepared_lines[self._prepared_index]):
                self._clear_commands()
                self._program_failed = True
                self._emit(['error:3', '[MSG:E-Cut program upload mismatch; reset required]'])
                return True
            self._prepared_index += 1
            self._prepared_ready = self._prepared_index == len(self._prepared_lines)
            self._emit(['ok'])
            return True

    def _error_replies(self, error):
        """Sender protocol replies for a refused line. A USB failure or a program defect still closes the adapter."""
        if hasattr(error, 'code'):
            # the message tells the operator why, e.g. a spindle output without a role
            return ['[MSG:E-Cut: %s]' % error, 'error:%d' % error.code]
        if isinstance(error, EcutUsbError) or not isinstance(error, EcutError):
            raise error
        # error:9 = locked out during an alarm; the operator clears it with reset, as in the sender protocol
        code = 9 if self._api.state in (State.ESTOP, State.ERROR) else 20
        return ['[MSG:E-Cut: %s]' % error, 'error:%d' % code]

    def _classify(self, data):
        """Mark the real-time bytes. A byte inside a UTF-8 character (a comment) is text, not a command."""
        flags, remaining = [], self._utf8_remaining
        for value in data:
            if remaining and 0x80 <= value <= 0xbf:
                remaining -= 1
                flags.append(False)
                continue
            remaining = 3 if 0xf0 <= value <= 0xf4 else 2 if 0xe0 <= value <= 0xef else 1 if 0xc2 <= value <= 0xdf else 0
            flags.append(value in self.REALTIME)
        return flags, remaining

    def write(self, data):
        data = bytes(data)
        size = len(data)
        flags, utf8_remaining = self._classify(data)
        # A soft reset is stronger than a jog cancel in the same write.
        cancel = max((i for i, value in enumerate(data) if flags[i] and value == 0x18), default=-1)
        if cancel < 0:
            cancel = max((i for i, value in enumerate(data) if flags[i] and value == 0x85), default=-1)
        emergency = data[cancel] if cancel >= 0 else None
        if emergency is not None:
            data, flags = data[cancel + 1:], flags[cancel + 1:]
        normal = bytes(value for i, value in enumerate(data) if not flags[i])
        controls = [value for i, value in enumerate(data) if flags[i]]
        deadline = None if self.write_timeout is None else time.monotonic() + self.write_timeout
        with self._condition:
            self._require_open()
            if emergency is not None:
                # Reset/stop must remain available even when ordinary queues are full.
                if emergency == 0x85 and self._jog_request is not None:
                    self.stop_jog()
                else:
                    reset_pending = emergency == 0x85 and ('realtime', 0x18) in self._controls
                    self._clear_commands()
                    if reset_pending:
                        self._controls.append(('realtime', 0x18))
                    self._rx.clear()
                self._controls.append(('realtime', emergency))
            epoch = self._epoch
            discard_generation = self._discard_generation
            while True:
                # The Sender's standalone Off still needs its ordinary line acknowledgement.
                stop_only = not self._partial and data in (b'M5\n', b'M5\r', b'M5\r\n')
                if normal and ((self._program_failed and not stop_only)
                               or self._prepare_request is not None or self._prepared_ready
                               or self._jog_request is not None or self._motion_request is not None):
                    raise serial.SerialException('E-Cut program is preparing, executing or requires reset')
                if len(normal) > self.MAX_PENDING_BYTES:
                    raise serial.SerialTimeoutException('E-Cut host queue capacity exceeded')
                if self._queued_bytes + len(normal) <= self.MAX_PENDING_BYTES:
                    break
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise serial.SerialTimeoutException('E-Cut host queue is full')
                self._condition.wait(remaining)
                self._require_open()
                if epoch != self._epoch:
                    raise serial.SerialException('E-Cut write cancelled while waiting for queue space')
                if discard_generation != self._discard_generation:
                    # submitted before a failed line: do not resume into the freed space
                    raise serial.SerialException('E-Cut write cancelled while waiting for queue space '
                                                 'after a failed line')
            candidate = self._partial + normal
            if any(len(line) > self.MAX_LINE_BYTES for line in candidate.replace(b'\r', b'\n').split(b'\n')):
                raise serial.SerialException('E-Cut command line is too long')
            if len(self._controls) + len(controls) > self.MAX_CONTROLS:
                raise serial.SerialTimeoutException('E-Cut real-time queue is full')
            rejected_jog = False
            for i, value in enumerate(data):
                if flags[i]:
                    if value in (0x18, 0x85):
                        # a queued soft reset must survive a later jog cancel
                        resets = [item for item in self._controls if item == ('realtime', 0x18)]
                        self._clear_commands()
                        self._controls.extend(resets)
                        self._rx.clear()
                    self._controls.append(('realtime', value))
                elif value in (10, 13):
                    if self._partial:
                        code = self._partial_discard_code
                        if code is None and self._partial.strip()[:3].upper() == b'$J=' and self._hold_active():
                            code = 8    # as GRBL: no jog in a hold, and none after Resume
                        if code == 8 and not (self._lines or self._active or rejected_jog):
                            self._queued_bytes -= len(self._partial)    # nothing waits before it: reply now
                            self._emit(['error:8'])
                            rejected_jog = True
                        else:
                            self._lines.append((self._epoch, bytes(self._partial), code))
                        self._partial.clear()
                        self._partial_discard_code = None
                        self._wake_banner = False
                    # Empty CR/LF wakes the host adapter after the sender clears its banner.
                    elif self._wake_banner:
                        self._controls.append(('wake', None))
                        self._wake_banner = False
                else:
                    if not self._partial:
                        self._partial_discard_code = None
                    self._partial.append(value)
                    self._queued_bytes += 1
            if rejected_jog:
                self._emit(self._discard_queued_lines(8))
            # after the loop: a reset inside the loop clears the state
            self._utf8_remaining = utf8_remaining
            self._condition.notify_all()
        return size

    def _hold_active(self):
        """A feed hold holds the lines, also one that still waits for the worker. The caller holds the condition."""
        held = self._held or self._api.hold_requested or self._api.state == State.PAUSED
        for item in self._controls:
            if item in (('realtime', ord('!')), ('realtime', 0x84)):
                held = True
            elif item == ('realtime', ord('~')):
                held = False
        return held

    def read(self, size=1):
        return self._read(size, False)

    def readline(self, size=-1):
        return self._read(size, True)

    def _read(self, size, line):
        if size == 0:
            return b''
        deadline = None if self.timeout is None else time.monotonic() + self.timeout
        result = bytearray()
        with self._condition:
            while size < 0 or len(result) < size:
                available = len(self._rx)
                if available:
                    count = available if size < 0 else min(available, size - len(result))
                    if line:
                        newline = self._rx.find(b'\n', 0, count)
                        if newline >= 0:
                            count = newline + 1
                    result.extend(self._rx[:count])
                    del self._rx[:count]
                    if line and result.endswith(b'\n'):
                        break
                    if size < 0 and not line:
                        break
                if not self._open or self._closing:
                    break
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    break
                self._condition.wait(remaining)
        return bytes(result)

    def readlines(self):
        result = []
        while True:
            line = self.readline()
            if not line:
                return result
            result.append(line)

    def reset_input_buffer(self):
        with self._condition:
            self._rx.clear()

    def confirm_tool_change(self, tool, token=None):
        if type(tool) is not int or tool < 0:
            raise ValueError('Tool number must be a nonnegative integer')
        with self._condition:
            self._require_open()
            if len(self._controls) >= self.MAX_CONTROLS:
                raise serial.SerialTimeoutException('E-Cut real-time queue is full')
            self._controls.append(('tool', (tool, self._tool_change_token if token is None else token)))
            self._condition.notify_all()

    def close(self):
        with self._condition:
            was_closing = self._closing
            self._closing = True
            self._clear_commands()
            self._condition.notify_all()
        if threading.current_thread() is self._worker:
            return
        # a repeated close must not block the GUI thread again for the full timeout
        self._worker.join(0.01 if was_closing else self.JOIN_TIMEOUT)
        if self._worker.is_alive():
            raise serial.SerialException('E-Cut worker did not stop; reconnection is unsafe')
        error, self._close_error = self._close_error, None  # reported once
        if error is not None:
            raise serial.SerialException('E-Cut shutdown failed: %s' % error) from error

    def _emit(self, lines):
        with self._condition:
            if self._closing:
                return
            for line in lines:
                self._rx.extend((line.rstrip('\r\n') + '\r\n').encode('ascii', errors='replace'))
            self._condition.notify_all()

    def _snapshot(self):
        tool = self._engine.pending_tool_change
        with self._condition:
            self._pending_tool_change = tool
            self._pause_reason = self._engine.pause_reason
            if tool != self._announced_tool:
                self._tool_change_token = object() if tool is not None else None
        if tool != self._announced_tool:
            self._announced_tool = tool
            if tool is not None:
                self._emit(['[ECUT:TOOL:%d]' % tool])
                callback = self.tool_change_callback
                if callback is not None:
                    callback(tool)

    def _announce_alarm(self):
        """One ALARM line per change to ESTOP/ERROR. Only the limit and E-stop inputs have their own code;
        a soft limit, homing or probe fault reports ALARM:1 because the controller does not track that cause."""
        if self._api.state not in (State.ESTOP, State.ERROR):
            self._alarm_announced = False
            return
        with self._condition:
            if not self._alarm_announced:
                self._emit(self._alarm_lines())
            if self._held:
                # the controller ended its hold with the fault; the lines that wait for Resume never run
                self._held = False
                self._emit(self._discard_queued_lines(9))

    def _alarm_lines(self, *extra):
        """The ALARM line of a fault, once per fault: after it, _announce_alarm stays quiet."""
        if self._api.state not in (State.ESTOP, State.ERROR):
            return ['ALARM:1', *extra]
        self._alarm_announced = True
        lines = ['ALARM:%d' % self._api.fault_alarm]
        if self._api.fault_reason:
            lines.append('[MSG:E-Cut: %s]' % self._api.fault_reason)
        return [*lines, *extra]

    def _status(self):
        with self._condition:
            busy = (self._active or bool(self._lines) or bool(self._partial)
                    or self._prepare_request is not None or self._prepared_job is not None
                    or self._motion_request is not None)
            frame, age = self._status_frame, time.monotonic() - self._status_frame_at
        state = None
        if self._api.state in (State.ESTOP, State.ERROR, State.DISCONNECTED):
            pass  # a fault comes before a hold or a jog: the engine reports Alarm
        elif self.jogging:
            state = 'Jog'
        elif self._held or self._api.hold_requested or self._api.state == State.PAUSED:
            stationary = age <= self.HOLD_STATUS_MAX_AGE and self._api.is_stationary(frame)
            state = 'Hold:0' if stationary else 'Hold:1'
        elif busy or self._api.state == State.RUNNING:
            state = 'Run'
        elif frame is not None and (age > self.HOLD_STATUS_MAX_AGE or frame.motion_busy or frame.fifo_free != 12000):
            # the board moves, or it is silent and its state is not known: not Idle. After 3 s of silence the API
            # reports a lost link (EcutAPI._check_silence).
            state = 'Run'
        self._emit([self._engine.status_report(state=state)])

    def _on_rx(self, frame):
        if frame is not None:
            with self._condition:
                self._status_frame = frame
                self._status_frame_at = time.monotonic()
        if self._servicing:
            return
        self._snapshot()
        self._service_controls()

    def _service_controls(self):
        if self._servicing:
            return
        self._servicing = True
        deferred = []
        try:
            while True:
                if self._stop_wait and self._api.stop_completed:
                    # the decelerated stop is over (0x85): end the program
                    self._stop_wait = False
                    self._held = False
                    raise _Interrupted()
                if self._preparing is not None and self._preparing.cancelled.is_set():
                    raise _Interrupted()
                with self._condition:
                    if self._closing:
                        raise _Interrupted()
                    request = self._motion_request
                    if request is not None and (request.event.is_set() or time.monotonic() >= request.deadline):
                        request.error = serial.SerialTimeoutException('E-Cut motion request watchdog expired; machine stopped')
                        self._api.stop()
                        if not self._active:
                            self._motion_request = None
                            request.event.set()
                        raise _Interrupted()
                    if not self._controls:
                        return
                    kind, value = self._controls.popleft()
                try:
                    if kind == 'wake':
                        self._emit([self.BANNER])
                    elif kind == 'spindle':
                        epoch, command, guard = value
                        if epoch != self._epoch:
                            continue
                        if self._program_failed and not command.startswith('M5'):
                            self._emit(['[MSG:E-Cut spindle request refused: program requires reset]'])
                            continue
                        if guard is not None:
                            try:
                                reason = guard()
                            except (PermissionError, ValueError) as error:
                                reason = str(error) or 'Spindle approval expired'
                            if reason:
                                self._emit(['[MSG:E-Cut spindle request refused: %s]' % reason])
                                continue
                        if command.startswith('M5') and self._api.program_spindle_held:
                            self._api.stop_held_program_spindle()
                            self._emit(['[MSG:E-Cut: spindle stopped in the hold; Resume starts it again]'])
                        elif (self._api._spindle_action_active or
                                (self._motion_request is not None and
                                 self._motion_request.operation == 'set_manual_output') or
                                ((self._prepare_request is not None or self._prepared_job is not None)
                                 and not self._engine._program_running)):
                            # Do not change the prepared start snapshot before execute_program validates it.
                            deferred.append((kind, value))
                            continue
                        else:
                            self._engine.manual_spindle(command)
                    elif kind == 'tool':
                        tool, token = value
                        with self._condition:
                            valid = (token is not None and token is self._tool_change_token
                                     and tool == self._pending_tool_change)
                        if not valid:
                            self._emit(['error:3'])
                            continue
                        self._engine.confirm_tool_change(tool)
                    elif value == ord('?'):
                        self._status()
                    elif self._motion_request is not None and value != 0x18:
                        if value in (ord('!'), 0x84, 0x85):
                            self._api.stop()
                            raise _Interrupted()
                        self._emit(['[MSG:E-Cut real-time command refused (error 20)]'])
                    elif self.jogging and value in (ord('!'), ord('~'), 0x85):
                        if value != ord('~'):
                            self.stop_jog()
                            self._api.jog_stop()
                        # A held jog always brakes; resume never restarts it.
                    elif self.jogging and (0x90 <= value <= 0x9e or value in (0xa0, 0xa1)):
                        self._emit(['[MSG:E-Cut real-time command refused (error 20)]'])
                    elif value == 0x18:
                        interlock = []
                        try:
                            self._engine.reset()
                        except EcutInterlocked:
                            # The board is stopped and set up again. A limit that is still active is the known alarm
                            # of the status report, as after a connect: a new ALARM line would refuse the reset, and
                            # with it the jog off that switch. An E-stop is reported again.
                            self._alarm_announced = self._api.fault_alarm != 10
                            interlock = ['[MSG:E-Cut: %s]' % self._api.fault_reason]
                        with self._condition:
                            self._program_failed = False
                        self._held = False
                        self._stop_wait = False
                        # Stop/reset must not replay persisted motion or output commands.
                        self._startup_pending = False
                        self._snapshot()
                        self._emit([self.BANNER, *interlock])
                        raise _Interrupted()
                    else:
                        with self._condition:
                            prepared = self._prepare_request is not None or self._prepared_job is not None
                            ready = self._prepared_ready
                        # the feed override (0x90-0x94) reaches the engine once the prepared program runs
                        if prepared and (0x90 <= value <= 0x9e or value in (0xa0, 0xa1)) and not (
                                ready and 0x90 <= value <= 0x94):
                            self._emit(['[MSG:E-Cut real-time command refused (error 20)]'])
                            continue
                        replies = self._engine.realtime(value)
                        if value == 0x85 and self._api.stop_pending:
                            # the streaming loop brakes; the entry check above ends the program
                            self._stop_wait = True
                        elif value == ord('!'):
                            self._held = True
                        elif value in (ord('~'), 0x85):
                            self._held = False
                        self._emit(replies)
                        if value == 0x85 and not self._stop_wait:
                            raise _Interrupted()
                except Exception as error:
                    # Rejected controls are visible but must not discard a pending M6.
                    if hasattr(error, 'code'):
                        code = error.code
                    elif (isinstance(error, EcutError) and not isinstance(error, EcutUsbError)
                            and (kind, value) != ('realtime', 0x18)
                            and self._api.state not in (State.ERROR, State.DISCONNECTED)):
                        # refused, nothing changed; in ESTOP an input stopped the machine and the alarm stays
                        code = 9 if self._api.state == State.ESTOP else 20
                    else:
                        raise
                    self._emit(['[MSG:E-Cut real-time command refused (error %d): %s]' % (code, error)])
                    if kind == 'tool':
                        self._announced_tool = None     # the tool change is still pending: ask again
                self._snapshot()
        finally:
            with self._condition:
                for kind, value in reversed(deferred):
                    if value[0] == self._epoch and not self._closing:
                        self._controls.appendleft((kind, value))
            self._servicing = False

    def _service_urgent(self):
        """A spindle dwell that a control started: the control loop is inside it and cannot serve its queue.

        Hold and status act here. True: a reset, stop or close is queued; the dwell ends and the loop serves it.
        """
        if not self._servicing:
            return False    # `_on_rx` serves the queue
        with self._condition:
            controls = list(self._controls)
            holds = [i for i, item in enumerate(controls) if item in (('realtime', ord('!')), ('realtime', 0x84))]
            keep = [item for i, item in enumerate(controls)
                    if item != ('realtime', ord('?')) and i not in holds
                    and not (holds and i < holds[-1] and item == ('realtime', ord('~')))]
            self._controls.clear()
            self._controls.extend(keep)
            stop = self._closing or ('realtime', 0x18) in keep or ('realtime', 0x85) in keep
        if holds:
            self._api.pause()
            self._held = True
        if ('realtime', ord('?')) in controls:
            self._status()
        return stop

    def _initialize(self):
        if self._api is None:
            self._api = EcutAPI()
            for axis in range(6):
                self._api.configure_axis(axis, enabled=axis < 3)
            self._api.configure_spindle(SpindleControl.PWM, rpm_max=24000.0)
            self._api.config.spindle.pwm_period_counts = 1000
            # No output has a role by default: the operator assigns SPINDLE_CW/CCW to O0..O7.
            self._api.configure_output('SPINDLE_CW', enabled=False)
            self._api.configure_output('SPINDLE_CCW', enabled=False)
        if self._engine is None:
            from .ecut_gcode_engine import EcutGcodeEngine
            self._engine = EcutGcodeEngine(self._api, settings_path=self._settings_path,
                                           machine_values=self._machine_values)
        self._engine.on_save_failed = self._on_save_failed
        if self._planner_tuning is not None:
            # after the engine loaded its file, before the board is initialized
            self._api.set_planner_tuning(**self._planner_tuning)
        self._api.on_rx_frame(self._on_rx)
        self._api._planning_checkpoint = self._service_controls
        self._api._dwell_service = self._service_urgent
        if not self._api.connect():
            raise serial.SerialException('Could not connect to E-Cut USB board')
        try:
            self._api.push_config()
        except EcutInterlocked:
            pass  # connected in alarm: the run loop reports the input; reset after its release
        self._api.poll()
        self._cache_motion_settings()
        self._emit([self.BANNER])

    def _run(self):
        initialized = False
        try:
            self._initialize()
            initialized = True
            self._ready.set()
            while not self._closing:
                try:
                    self._service_controls()
                    self._api._poll_latest()  # one report per 10 ms would fall behind the board (one per 7 ms)
                    self._announce_alarm()
                    with self._condition:
                        if self._closing:
                            break
                        if self._prepared_ready and self._partial:
                            self._accept_prepared_line(bytes(self._partial))
                            continue
                        if self._held or not (self._startup_pending or self._lines
                                              or self._prepare_request is not None or self._prepared_ready
                                              or self._jog_request is not None or self._motion_request is not None):
                            self._condition.wait(0.01)
                            continue
                        jog = None
                        motion = None
                        if self._startup_pending:
                            self._startup_pending = False
                            startup = True
                            request = job = None
                        elif self._jog_request is not None:
                            jog = self._jog_request
                            startup = False
                            request = job = None
                        elif self._motion_request is not None:
                            motion = self._motion_request
                            startup = False
                            request = job = None
                        elif self._prepare_request is not None:
                            request = self._prepare_request
                            startup = False
                            job = None
                        elif self._prepared_ready and not (self._lines or self._partial):
                            job = self._prepared_job
                            startup = False
                            request = None
                        else:
                            startup = False
                            request = job = None
                            epoch, raw, discard_code = self._lines.popleft()
                            self._queued_bytes -= len(raw)
                            self._condition.notify_all()
                        epoch = self._epoch
                        self._active = True
                    if startup:
                        try:
                            replies = self._engine.run_startup()
                        except Exception as error:
                            # The sender protocol reports a bad startup block and stays connected
                            replies = self._error_replies(error)
                        self._cache_motion_settings()
                        with self._condition:
                            if epoch == self._epoch and not self._closing:
                                self._emit(replies)
                                code = self._reply_error_code(replies)
                                if code is not None:
                                    # commands queued behind a failed startup run on its state
                                    self._emit(self._discard_queued_lines(code))
                        continue
                    if jog is not None:
                        self._jog_on_worker(jog)
                        continue
                    if motion is not None:
                        self._motion_on_worker(motion)
                        continue
                    if request is not None:
                        self._prepare_on_worker(request)
                        continue
                    if job is not None:
                        failure = None
                        if not self._engine.check_mode and self._engine.api.feed_override > 1 + 1e-9:
                            # the job runs at 100 %; the engine restores the override after the job
                            self._emit(['[MSG:E-Cut: feed override above 100 % is not available during a program]'])
                        try:
                            self._engine.execute_program(job)
                        except Exception as error:
                            self._error_replies(error)  # raises for a USB failure or a program defect
                            failure = ['[MSG:E-Cut program stopped: %s]' % error,
                                       '[MSG:E-Cut stopped in the block from sent line %d]'
                                       % self._engine.program_line]
                        with self._condition:
                            if epoch == self._epoch:
                                self._prepared_job = None
                                self._prepared_lines = ()
                                self._prepared_ready = False
                                if failure is not None:
                                    # the upload lines are already acknowledged: report an alarm, require reset
                                    self._program_failed = True
                                    self._emit(self._alarm_lines(*failure))
                        self._snapshot()
                        continue
                    if self._accept_prepared_line(raw):
                        continue
                    if discard_code is not None:
                        # started before a failure: discard it (with the failure's
                        # own error code) and everything queued behind it
                        with self._condition:
                            if epoch == self._epoch and not self._closing:
                                self._emit(self._discard_queued_lines(discard_code, dropped_self=True))
                        continue
                    try:
                        line = raw.decode('utf-8')
                    except UnicodeDecodeError:
                        with self._condition:
                            if epoch == self._epoch and not self._closing:
                                self._emit(['error:1'])
                                self._emit(self._discard_queued_lines(1))
                        continue
                    try:
                        replies = self._engine.execute_line(line)
                        if line.strip().upper() == '$C' and '[MSG:Disabled]' in replies:
                            # The shared Sender confirms check exit with an adapter banner.
                            # The engine restored its check snapshot; do not run startup blocks.
                            replies = [*replies, self.BANNER]
                    except Exception as error:
                        replies = self._error_replies(error)
                    self._cache_motion_settings()
                    with self._condition:
                        if epoch == self._epoch and not self._closing:
                            self._emit(replies)
                            code = self._reply_error_code(replies)
                            if code is not None:
                                self._emit(self._discard_queued_lines(code))
                    self._snapshot()
                except _Interrupted:
                    continue
                finally:
                    self._active = False
        except _Interrupted:
            if not initialized:
                self._startup_error = serial.SerialException('E-Cut startup cancelled')
        except Exception as error:
            if not initialized:
                self._startup_error = error
            else:
                with self._condition:
                    self._clear_commands()
                self._emit(self._alarm_lines('[MSG:E-Cut error: %s]' % error))
        finally:
            self._servicing = True
            if self._api is not None:
                try:
                    if self._api.connected:
                        self._api.stop()
                except Exception as error:
                    self._close_error = error
                try:
                    self._api.disconnect()
                except Exception as error:
                    self._close_error = error
            with self._condition:
                self._open = False
                self._clear_commands()
                self._pending_tool_change = None
                self._pause_reason = None
                self._condition.notify_all()
            self._ready.set()
