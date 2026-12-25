"""Memory-only Sender ports. No discovery, device opening, or hardware fallback.

``create_virtual_port(id)`` returns a fresh, already-open port with a startup
banner. Close it in a finally block. IDs are virtual_grbl, virtual_grblhal and
virtual_ecut. GRBL ports retain VirtualGrbl's clock, speed and pause controls;
the lightweight dialog can assign one to ``dialog.controller`` after draining
its banner. E-Cut uses the normal worker/engine and runs at host execution speed,
not the dialog's virtual clock. Its hold/resume/reset are the normal realtime
bytes, and close joins its worker. No settings path is ever supplied.
All ports have serial-style write(bytes) -> byte count, readline() -> bytes,
read(), readlines(), in_waiting, is_open and close(). For stream_lines, use the
Sender's write adapter returning 'ok' after write and 'cancelled' when closed;
do not pass the numeric serial-style write result as the streamer's status.
The E-Cut dialog integrator must disable playback speed and use !/~ for pause,
close() for stop. It must not route any virtual operation through a real port.

These are deliberately bounded host models, not firmware emulators. GRBL models
XYZ, three arc planes, offsets, spindle/coolant, overrides, soft limits, the homing
cycle, feed hold, safety door, sleep and startup lines. G38.2 to G38.5 meet an injected
contact (probe_heights) or else a plate at work Z0 without the tool offset.
grblHAL adds manual tool change, G59.1-G59.3, drill cycles and digital outputs. E-Cut
uses the project's shared interpreter, planner and API over a synchronous RAM
board. Sensor homing/probing, electrical timing, FIFO timing,
HPGL and unknown commands are not simulated. E-Cut manual reference is available
through reference_axes(), but is not evidence of physical switch homing.
GRBL $H ends at the pull-off from ideal switches at the ends of the travel. Its settings
are RAM values; the acceleration brakes a hold or a jog cancel and stops a probe beyond its contact, moves have no
ramps.
GRBL ports have a planner queue of 15 blocks (grblHAL: 100): a motion line has its ok when it enters the queue, an arc
when its last chord does. The modal state is the one of the parser, ahead of the tool. Lines that the firmware
synchronizes (dwell, probe, M0, spindle, coolant and offset changes, ...) wait until the queue is empty. The queue
has no lookahead: each block runs at its own speed.
grblHAL tool changes support the Tool/0x83/0xA3/~ confirmation flow or explicit
confirm_tool_change(tool); before 0xA3 lines wait unread; after it, $J, $TLR, G43.1 and
G49 work in Tool, other motion gives error:40, and $TPW needs $341=1 or 2.
"""

import copy
from ctypes import c_float
import math
import re
import struct
import time

from collections import deque

from .SenderSimulation import BlockError as _SystemError, VirtualGrbl


VIRTUAL_BACKENDS = ('virtual_grbl', 'virtual_grblhal', 'virtual_ecut')
_WORD = re.compile(r'([A-Z])([-+]?(?:\d+(?:\.\d*)?|\.\d+))')
_MOTIONS = (0, 1, 2, 3, 38.2, 38.3, 38.4, 38.5)
_CANNED = (73, 81, 82, 83, 85, 86, 89)      # grblHAL drill cycles; G84 needs a spindle at-speed signal
_WCS = (54, 55, 56, 57, 58, 59, 59.1, 59.2, 59.3)
# gnea gcode.c: the modal groups (two words of one group in a block: error:21)
_G_GROUPS = {**dict.fromkeys(_MOTIONS + (80,), 'G1'), **dict.fromkeys((20, 21), 'G6'),
             **dict.fromkeys((90, 91), 'G3'), **dict.fromkeys(range(54, 60), 'G12'),
             **dict.fromkeys((4, 10, 28, 28.1, 30, 30.1, 53, 92, 92.1), 'G0'),
             **dict.fromkeys((17, 18, 19), 'G2'), **dict.fromkeys((93, 94), 'G5'),
             **dict.fromkeys((43.1, 49), 'G8'), 40: 'G7', 61: 'G13', 91.1: 'G4'}
_M_GROUPS = {**dict.fromkeys((0, 1, 2, 30), 'M4'), **dict.fromkeys((3, 4, 5), 'M7'),
             **dict.fromkeys((7, 8, 9), 'M8'), 6: 'M6'}
# grblHAL gcode.c only
_HAL_G_GROUPS = {**_G_GROUPS, **dict.fromkeys(_CANNED, 'G1'), **dict.fromkeys(_WCS[6:], 'G12'), 98: 'G10', 99: 'G10'}
_HAL_M_GROUPS = {**_M_GROUPS, 61: 'M6', **dict.fromkeys((62, 63, 64, 65), 'M5'),
                 **dict.fromkeys((48, 49, 50, 51, 53), 'M9')}
# grblHAL settings.c and settings.h, the settings of this model: number: (group, name, unit, type, format, min, max);
# the types: 0 bool, 1 bitfield, 2 exclusive bitfield, 3 radio buttons, 4 axis mask, 5 integer, 6 decimal
_HAL_TYPES = ('bool', 'bitfield', 'xbitfield', 'radiobuttons', 'bitfield', 'integer', 'float')
_HAL_GROUPS = ((0, 0, 'Root'), (1, 0, 'General'), (3, 0, 'Limits'), (6, 0, 'Spindle'), (9, 0, 'Tool change'),
               (11, 0, 'Homing'), (12, 0, 'Probing'), (36, 0, 'Stepper'), (44, 0, 'Axis'), (45, 44, 'X-axis'),
               (46, 44, 'Y-axis'), (47, 44, 'Z-axis'))
_HAL_SETTINGS = {
    0: (36, 'Step pulse time', 'microseconds', 6, '#0.0', '2.0', ''),
    1: (36, 'Step idle delay', 'milliseconds', 5, '####0', '', '65535'),
    2: (36, 'Step pulse invert', '', 4, '', '', ''), 3: (36, 'Step direction invert', '', 4, '', '', ''),
    4: (36, 'Invert stepper enable output(s)', '', 4, '', '', ''), 5: (3, 'Invert limit inputs', '', 4, '', '', ''),
    6: (12, 'Invert probe inputs', '', 1, 'Probe', '', ''),
    10: (1, 'Status report options', '', 1,
         'Position in machine coordinate,Buffer state,Line numbers,Feed & speed,Pin state,Work coordinate offset,'
         'Overrides,Probe coordinates,Buffer sync on WCO change,Parser state,Alarm substatus,Run substatus,'
         'Enable when homing,Distance-to-go,Extended', '', ''),
    11: (1, 'Junction deviation', 'mm', 6, '#####0.000', '', ''),
    12: (1, 'Arc tolerance', 'mm', 6, '#####0.000', '', ''), 13: (1, 'Report in inches', '', 0, '', '', ''),
    20: (3, 'Soft limits enable', '', 0, '', '', ''),
    21: (3, 'Hard limits enable', '', 2, 'Enable,Strict mode', '', ''),
    22: (11, 'Homing cycle', '', 2,
         'Enable,Enable single axis commands,Homing on startup required,Set machine origin to 0,'
         'Two switches shares one input,Allow manual,Override locks,N/A,Use limit switches,Per axis feedrates,'
         'Run startup scripts only on homing completed', '', ''),
    23: (11, 'Homing direction invert', '', 4, '', '', ''),
    24: (11, 'Homing locate feed rate', 'mm/min', 6, '#####0.0', '', ''),
    25: (11, 'Homing search seek rate', 'mm/min', 6, '#####0.0', '', ''),
    26: (11, 'Homing switch debounce delay', 'milliseconds', 5, '##0', '', ''),
    27: (11, 'Homing switch pull-off distance', 'mm', 6, '#####0.000', '', ''),
    28: (1, 'G73 Retract distance', 'mm', 6, '#####0.000', '', ''),
    30: (6, 'Maximum spindle speed', 'RPM', 6, '#####0.000', '', ''),
    31: (6, 'Minimum spindle speed', 'RPM', 6, '#####0.000', '', ''),
    32: (1, 'Mode of operation', '', 3, 'Normal,Laser mode,Lathe mode', '', ''),
    **{100 + 10 * row + i: (45 + i, 'XYZ'[i] + name, unit, 6, form, '', '')
       for row, (name, unit, form) in enumerate((
           ('-axis travel resolution', 'step/mm', '#####0.000##'), ('-axis maximum rate', 'mm/min', '#####0.000'),
           ('-axis acceleration', 'mm/sec^2', '#####0.000'), ('-axis maximum travel', 'mm', '#####0.000')))
       for i in range(3)},
    341: (9, 'Tool change mode', '', 3,
          'Normal,Manual touch off,Manual touch off @ G59.3,Automatic touch off @ G59.3,Ignore M6', '', ''),
    342: (9, 'Tool change probing distance', 'mm', 6, '#####0.0', '', ''),
    343: (9, 'Tool change locate feed rate', 'mm/min', 6, '#####0.0', '', ''),
    344: (9, 'Tool change search seek rate', 'mm/min', 6, '#####0.0', '', ''),
    345: (9, 'Tool change probe pull-off rate', 'mm/min', 6, '#####0.0', '', '')}
_RETRACT = 2.0      # grblHAL tool_change.c TOOL_CHANGE_PROBE_RETRACT_DISTANCE


class _StartupLine(str):
    """A $N line that the controller itself runs; its answer is `>line:ok`."""


class _SoftLimit(ValueError):
    """The target of a move is outside the machine travel ($20)."""


class _Block:
    """An accepted motion line in the planner queue."""
    __slots__ = ('line', 'state', 'size', 'acknowledged')

    def __init__(self, line, state, size):
        self.line = line
        self.state = state          # the values of _RUN_STATE when the block runs
        self.size = size            # planner blocks: the chords of an arc
        self.acknowledged = False   # only the last block of a full queue waits for its ok


# what belongs to the block that runs; all other modal values belong to the parser
_RUN_STATE = ('active', '_legs', '_times', '_active_rapid', '_line_number', '_laser_power', '_laser_dynamic')
_MOVE_STATE = _RUN_STATE + ('position', '_at_end', '_dwelling', 'probing', '_probe_state', '_probe_target',
                            '_probe_stop')
# what a refused block must not change
_BLOCK_STATE = ('scale', 'absolute', 'motion', 'feed', 'wcs', 'offsets', 'g92',
                'spindle', 'rpm', 'coolant', 'selected_tool', 'pending_tool_change',
                'outputs', 'probing', 'probe_heights', 'paused', 'check_mode',
                '_jogging', '_dwelling', '_active_rapid', '_tool_acknowledged', '_check_position',
                'plane', 'inverse_time', 'tlo', '_tlo_mode', '_times', 'home_positions', '_probe_state', '_line_number',
                '_homing', '_tool_return', '_tool_measured', 'canned', 'retract_mode', '_synced_outputs',
                '_laser_power', '_laser_dynamic', '_loaded_tool', 'disabled')


class VirtualGrblPort(VirtualGrbl):
    """Serial-shaped protocol layer over the existing timed virtual motion model."""

    def __init__(self, *, grblhal=False, clock=time.monotonic):
        super().__init__(clock=clock)
        self.grblhal = grblhal
        self.planner_size = 100 if grblhal else 15      # DEFAULT_PLANNER_BUFFER_BLOCKS; BLOCK_BUFFER_SIZE 16 - 1
        self.home_positions = {28: (0.0, 0.0, 0.0), 30: (0.0, 0.0, 0.0)}
        self.virtual_backend_id = 'virtual_grblhal' if grblhal else 'virtual_grbl'
        self.timeout = .005
        self.write_timeout = 1.0
        self.dtr = True
        self._partial = bytearray()
        self._read_buffer = bytearray()
        self.optional_stop = False  # grblHAL M1 optional stop, toggled by 0x88; off at power-up.
        self.settings = {0: 10, 1: 25, 10: 511 if grblhal else 1, 11: .01, 12: .002, 13: 0,
                         20: 0, 21: 0, 22: 1, 23: 0, 24: 25, 25: 500,
                         26: 250, 27: 1, 30: 24000, 31: 0, 32: 0,
                         **{100 + i: 200 for i in range(3)},
                         **{110 + i: 3000 for i in range(3)},
                         **{120 + i: 100 for i in range(3)},
                         **{130 + i: 200 for i in range(3)}}
        if grblhal:
            self.settings.update({2: 0, 3: 0, 4: 7, 5: 0, 6: 0, 28: .1, 341: 0, 342: 30, 343: 25, 344: 200, 345: 200})  # tool change (M6, $TPW)
        else:
            self.settings.update(dict.fromkeys(range(2, 7), 0))     # masks and inverts of the pins: values only
        self._factory_settings = dict(self.settings)
        self.startup_lines = ['', '']       # $N0, $N1
        self.pins = ''                      # the input pins of the status (Pn), see set_pins()
        self.homed = set()                  # grblHAL checks the soft limits of homed axes only
        self._homing_required = False       # grblHAL $22 bit 2: $X is refused until the machine is homed
        self._tlo_reference = None          # grblHAL $TLR
        self._last_eol = None
        self._loaded_tool = 0
        self.homing_fault = None            # test hook: the alarm (8 or 9) that ends the next homing cycles
        self._alarm_code = 0                # grblHAL sys.alarm
        self._reset_modes()
        self.replies.append(self._banner())

    def _banner(self):
        return (b"GrblHAL 1.1f ['$' or '$HELP' for help] [virtual memory controller]\n" if self.grblhal else
                b"Grbl 1.1h ['$' for help] [virtual memory controller]\n")

    def _reset_modes(self):
        self.scale, self.absolute, self.motion, self.feed = 1.0, True, 0, 0.0
        self.plane, self.inverse_time, self.tlo = 17, False, 0.0
        self._tlo_mode = False              # grblHAL: G43.1, else G49
        self._times = None                  # (programmed, shortest) seconds of the planned move: $110-$112
        self._stopping = False              # grblHAL 0x19 brakes the move
        self.alarm = False
        self.offsets = [[0.0] * 3 for _ in range(9 if self.grblhal else 6)]
        self.wcs = 0
        self.canned = {}                    # grblHAL: the sticky words of the drill cycle
        self.retract_mode = 98
        self._last_error = 0                # grblHAL protocol.c: an error blocks the G-code after it
        self._synced_outputs = []           # M62/M63: set when the next motion starts
        self._laser_power = 0.0             # $32=1: the programmed power of the last motion or sync
        self._laser_dynamic = False         # M4: the power follows the speed, 0 when the machine stands
        self._limit_stop = False            # the brake before ALARM:2 in an arc
        self._reported_modes = None
        self.g92 = [0.0] * 3
        self.spindle, self.rpm, self.coolant = 5, 0.0, set()
        self.feed_override, self.rapid_override, self.spindle_override = 100, 100, 100
        self.disabled = set()               # grblHAL M48 to M53: 'feed', 'spindle' and 'hold'
        self._wco_reports = self._override_reports = 0
        self._reported_wco = self._reported_overrides = None
        self.check_mode = False
        self._check_position = self.position
        self.pending_tool_change = None
        self._tool_acknowledged = False
        self._tool_backup = []
        self._jogging = False
        self._dwelling = False
        self._active_rapid = False
        self._spindle_stopped = False
        self.selected_tool = 0
        self.outputs = [False] * 4
        self.probing = False
        self.last_probe = None
        self.probe_ok = False
        self._probe_state = None            # None (contact), 'miss' or 'initial'
        self._probe_target = self._probe_stop = None  # the programmed end; where the braking after a contact ends
        self.paused = False
        self.sleeping = False
        self._locked = False                # a critical alarm: only a reset leaves it
        self._homing = False
        self._status_due = False            # a ? that waits for the end of the homing cycle
        self.door = False
        self._restore = 0.0                 # Door:3: the seconds until the spindle and the coolant run again
        self._brake = None                  # Hold:1: [elapsed, total] seconds of the deceleration
        self._cancel_jog = False
        self._resume_on_hold = False
        self._plan = deque()                # the _Block queue behind the active move; empty when nothing moves
        self._head_waits = False            # commands[0] is out of RX and waits for the end of the queue
        self._words = ([], [], False)       # G codes, M codes and "it has a move" of the last block
        self._legs = deque()                # the next moves of the same line: (active, dwelling, rapid, start call)
        self._at_end = None                 # called at the end of the line; True: it started a new move
        self._end_code = 0
        self._after_ack = None
        self._startup = None
        self._line_number = 0
        self._tool_return = None            # grblHAL tool change mode 1: what ~ restores
        self._tool_measured = False

    @property
    def is_open(self):
        return not self.cancel.is_set()

    @property
    def in_waiting(self):
        with self.lock:
            self.advance()
            return len(self._read_buffer) + sum(map(len, self.replies))

    @property
    def pause_reason(self):
        return 'tool_change' if self.pending_tool_change is not None else None

    @property
    def wco(self):
        return tuple(a + b + (self.tlo if i == 2 else 0)
                     for i, (a, b) in enumerate(zip(self.offsets[self.wcs], self.g92)))

    def advance(self):
        with self.lock:
            now = self.clock()
            budget = max(0.0, now - self.last_time) * self.speed
            if self._brake is not None:
                before, total = self._brake
                after = min(total, before + budget)
                # constant deceleration: the speed factor falls from 1 to 0
                self.last_time = now - (after - before - (after ** 2 - before ** 2) / (2 * total)) / self.speed
                self._brake[0] = after
                super().advance()
                if self._brake is not None and after >= total:
                    self._hold_complete()
                    if not self.paused:     # resumed at once: the rest of the time belongs to the move
                        self.last_time = now - (budget - (after - before)) / self.speed
                        super().advance()
            elif self._restore > 0:
                self._restore -= budget
                if self._restore <= 0:
                    self.last_time = now + self._restore / self.speed   # the rest of the time belongs to the move
                    self._restore = 0.0
                    self.door = self.paused = self._spindle_stopped = False
                else:
                    self.last_time = now
                super().advance()
            else:
                super().advance()
            if self.active is None:
                self._jogging = False
            self._service()

    def _service(self):
        """The main loop of the firmware behind a running move: it reads lines until the planner is full or a line
        needs the end of the motion."""
        while self.active is not None and not self.paused and self._brake is None and self._ok_given():
            if not self.commands or isinstance(self.commands[0], _StartupLine):
                return
            line = self.commands.popleft()
            text = self._stripped(line)
            try:
                if text.startswith('$J='):
                    if not self._jogging:
                        raise _SystemError(8)  # gnea system.c: a jog needs Idle or Jog
                    self._queue_line(line)
                elif text.startswith('$'):
                    self._system(text)
                    self._acknowledge(0)
                elif self._jogging:
                    if text:
                        raise _SystemError(9)
                    self._acknowledge(0)
                elif self._head_waits or self._legs or self._at_end is not None or not self._queue_line(line):
                    self.commands.appendleft(line)
                    self._head_waits = True
                    return
            except (ValueError, OverflowError) as error:
                self._acknowledge(getattr(error, 'status_code', 20))

    def _ok_given(self):
        """False while the last accepted line still waits for its ok: a full planner, or a line that is no plain move."""
        if self._plan:
            if not self._plan[-1].acknowledged:
                if self._planned() > self.planner_size:
                    return False
                self._plan[-1].acknowledged = True
                self._acknowledge(0)
        elif not self._active_acknowledged:
            if not self._plain_move() or self._planned() > self.planner_size:
                return False
            self._active_acknowledged = True
            self._acknowledge(0)
        return True

    def _plain_move(self):
        """The active move is the last thing that its line does."""
        return (self.active[2] > 0 and not self._dwelling and not self.probing and not self._homing and
                not self._legs and self._at_end is None)

    def _chords(self, path):
        """The planner blocks of a move; gnea and grblHAL mc_arc cut an arc into chords ($12), G28 and G30 have 2."""
        if path is None:
            return 1
        if callable(path):
            return 2
        radius, sweep, tolerance = path[1], path[3], self.settings[12]
        return max(1, int(abs(0.5 * sweep * radius) / math.sqrt(max(1e-9, tolerance * (2 * radius - tolerance)))))

    def _planned(self):
        """The planner blocks in use."""
        if self.active is None or self._dwelling:
            return 0
        _, _, duration, elapsed, path = self.active
        left = self._chords(path)
        if duration > 0:
            left = max(1, math.ceil(left * (1 - elapsed / duration)))
        return left + sum(block.size for block in self._plan)

    def _queue_line(self, line):
        """Parse a line behind the running move, from the end of the queue. A move goes to the queue.

        :return: False when the firmware runs the line only after the queue: nothing is changed.
        """
        before = self._snapshot()
        running = {name: getattr(self, name) for name in _MOVE_STATE}
        last = self._plan[-1].state if self._plan else running
        self.position = last['_legs'][-1][0][1] if last['_legs'] else last['active'][1]
        self.active = self._at_end = None
        self._legs = deque()
        self._dwelling = self.probing = False
        state, waits, limit = None, False, False
        try:
            self._block(line)
            waits = not self._jogging and self._synchronizes(before)
            if not waits and self.active[2] > 0:
                state = {name: getattr(self, name) for name in _RUN_STATE}
        except _SoftLimit:
            limit = True
        except (ValueError, OverflowError) as error:
            self._go_back(before)
            raise self._explained(error) from error
        finally:
            for name, value in running.items():
                setattr(self, name, value)
        if waits or limit:
            self._go_back(before)
        if waits:
            return False
        if limit:
            # gnea limits.c limits_soft_check: a feed hold, then ALARM:2; the line gets no answer
            self._limit_stop = True
            if not self._start_brake():
                self._hold_complete()
        elif state is None:
            self._acknowledge(0)
        else:
            # an arc that leaves the travel has 2 legs: it ends in ALARM:2 and never has its ok
            self._plan.append(_Block(line, state, math.inf if state['_legs'] else self._chords(state['active'][4])))
        return True

    def _synchronizes(self, before):
        """The block calls protocol_buffer_synchronize() in the firmware: it acts after the queued motion.

        gnea gcode.c, STEP 4, with the FORCE_BUFFER_SYNC defines of config.h. Words of grblHAL that are not certain
        wait too.
        """
        codes, mcodes, moving = self._words
        cutting = (1, 2, 3)
        if (self._at_end is not None or self._dwelling or self.probing or
                (self._legs and self.motion not in (2, 3))):    # M0 M2 M30 M6, G4, G38, drill cycles
            return True
        if any(c in (10, 28.1, 30.1, 92, 92.1) for c in codes) or self.tlo != before['tlo']:
            return True
        if self.spindle != before['spindle'] or self.coolant != before['coolant']:
            return True
        if self.rpm != before['rpm'] and before['spindle'] != 5 and not (self._laser() and moving):
            return True
        if self._laser() and before['spindle'] == 3 and not moving and (
                (self.motion in cutting) != (before['motion'] in cutting)):
            return True  # GC_PARSER_LASER_FORCE_SYNC
        if not self.grblhal:
            return self.wcs != before['wcs']
        if any(c in _WCS for c in codes) and int(self.settings[10]) & 256:
            return True  # system.c: sync_on_wco_change
        return (any(c in (43.1, 49) for c in codes) or any(c not in (0, 1, 2, 3, 4, 5, 30) for c in mcodes) or
                (moving and bool(before['_synced_outputs'])))

    def _next_block(self):
        block = self._plan.popleft()
        for name, value in block.state.items():
            setattr(self, name, value)
        self._active_acknowledged = block.acknowledged

    def _snapshot(self):
        return {name: copy.deepcopy(getattr(self, name)) for name in _BLOCK_STATE}

    def _go_back(self, snapshot):
        for name, value in snapshot.items():
            if name == 'probe_heights':     # the simulation holds this deque
                self.probe_heights.clear()
                self.probe_heights.extend(value)
            else:
                setattr(self, name, value)

    def _explained(self, error):
        """The error of a refused block; a limit of this model has no number, so it prints its reason."""
        if isinstance(error, _SystemError):
            return error
        self._emit('[MSG:Virtual controller: %s]' % str(error).replace('\n', ' '))
        return ValueError(str(error))

    def _acknowledge(self, code):
        if code == 0:
            code, self._end_code = self._end_code, 0
        if code is not None:
            self._last_error = code
        if self._startup is not None and code is not None:
            # gnea report.c report_execute_startup_message: '>' line ':' and the status
            self._emit('>%s:%s' % (self._startup, 'error:%d' % code if code else 'ok'))
            self._startup = None
        else:
            super()._acknowledge(code)
        then, self._after_ack = self._after_ack, None
        if then is not None and not code:
            then()

    def _finished(self):
        if self._brake is not None and (self._limit_stop or not self._plan):
            self._hold_complete()   # else the braking goes on in the next block
        if self._legs and not self._cancel_jog:
            self._next_leg()
            return True
        if self._plan:
            self._next_block()
            self._service()         # there is room for a line
            return True
        self._dwelling = False
        then, self._at_end = self._at_end, None
        return bool(then is not None and then())

    def _next_leg(self):
        self.active, self._dwelling, self._active_rapid, start = self._legs.popleft()
        if start is not None:
            start()

    def _hold_complete(self):
        self._brake = None
        if self._stopping:
            self._stopped()
            return
        if self._limit_stop:
            self._limit_stop = False
            self._active_acknowledged = True  # gnea: mc_reset and ALARM:2, the line gets no answer
            self._critical(2)
            return
        if self._laser():
            self._spindle_stopped = True  # gnea config.h DISABLE_LASER_DURING_HOLD; grblHAL the same default
        if self._cancel_jog:
            self._cancel_jog = self._jogging = self._spindle_stopped = False
            self.active = None
            # The jog cancel empties the planner; the queued jogs had their ok already. gnea keeps the RX buffer,
            # so the jogs that wait there move next. grblHAL cancel_read_buffer drops them without a reply.
            if self._plan and not self._plan[-1].acknowledged and not self.grblhal:
                self.commands.appendleft(self._plan[-1].line)
            self._plan.clear()
            while self.grblhal and self.commands and self._stripped(self.commands[0]).startswith('$J='):
                self.commands.popleft()
            self.paused = self.door
            return
        self.paused = self.door or not self._resume_on_hold
        self._resume_on_hold = False
        if not self.paused:
            self._spindle_stopped = False

    def _start_brake(self):
        """True when the move needs time to stop (Hold:1): the speed and the $120-$122 acceleration of its axes."""
        if self.active is None or self._dwelling or self._brake is not None:
            return False
        start, end, duration, _, path = self.active
        if duration <= 0:
            return False
        if path is None or callable(path):
            length = math.dist(start, end)
            parts = [abs(b - a) / length if length else 0 for a, b in zip(start, end)]
        else:
            length = math.hypot(path[1] * path[3], end[({0, 1, 2} - set(path[4:])).pop()] -
                                start[({0, 1, 2} - set(path[4:])).pop()])
            parts = [1 if i in path[4:] else 0 for i in range(3)]
        rates = [self.settings[120 + i] / part for i, part in enumerate(parts) if part > 1e-9]
        if not rates or not length:
            return False
        self._brake = [0.0, length / duration / min(rates)]
        return True

    def set_paused(self, paused):
        with self.lock:
            self.advance()
            if self.sleeping or self._locked or self._homing or self.pending_tool_change is not None:
                return
            if paused:
                if self.alarm or self.check_mode or self.paused or self._brake is not None or self._restore > 0:
                    return  # gnea protocol.c: no hold in Alarm and Check
                if 'hold' in self.disabled and not self._jogging:
                    return  # grblHAL state_machine.c, STATE_HOLD: M53 P0 switched the feed hold off
                if self._jogging:
                    if not self.grblhal:
                        self._stop_jog()  # gnea protocol.c: a feed hold in Jog cancels the jog
                    return
                if not self._start_brake():
                    self.paused = True
                    self._spindle_stopped = self._spindle_stopped or self._laser()
            elif self._brake is None:  # gnea: a cycle start needs SUSPEND_HOLD_COMPLETE
                if self.door:
                    # gnea protocol.c: "When in laser mode, ignore spindle spin-up delay."
                    self._restore = ((4.0 if self.spindle != 5 and not self._laser() else 0.0) +  # ..._SPINDLE_DELAY
                                     (1.0 if self.coolant else 0.0))         # SAFETY_DOOR_COOLANT_DELAY
                    if self._restore:
                        return
                elif self.paused and self._spindle_stopped and self.spindle != 5 and not self.grblhal:
                    self._emit('[MSG:Restoring spindle]')  # gnea: SPINDLE_STOP_OVR_RESTORE_CYCLE
                self.door = self.paused = self._spindle_stopped = False

    def resume_when_held(self):
        """Resume now, or as soon as the braking ends."""
        with self.lock:
            self.advance()
            if self._brake is not None and not self._cancel_jog and not self.door:
                self._resume_on_hold = True
            else:
                self.write(b'~')

    def _laser(self):
        return bool(self.settings[32])

    def _stop_jog(self):
        self._cancel_jog = True
        if not self._start_brake() and self._brake is None:
            self._hold_complete()

    def _open_door(self):
        if self.alarm or self.check_mode or self.sleeping or self._locked:
            return
        if self.door:
            if self._restore > 0 and not self.grblhal:
                self._restore = 0.0  # gnea protocol.c SUSPEND_RESTART_RETRACT: back to the door state
                self._emit('[MSG:Check Door]')
            return
        if self._homing:
            self._homing = False
            self._critical(7)  # gnea limits.c: EXEC_ALARM_HOMING_FAIL_DOOR
            return
        self._emit('[MSG:Check Door]')
        self.door = True
        if self._jogging:
            self._stop_jog()
        elif self._brake is None and not self.paused and not self._start_brake():
            self.paused = True

    def set_pins(self, pins):
        """Test hook: the active inputs of the status (the letters of Pn). A limit switch (X, Y, Z) with $21 on
        stops the machine with ALARM:1."""
        with self.lock:
            self.advance()
            self.pins = pins
            if int(self.settings[21]) & 1 and set(pins) & set('XYZ') and not self.alarm and not self._homing:
                self._critical(1)

    def _critical(self, code):
        """gnea protocol.c, hard and soft limits: the controller is blocked until a reset."""
        if self.active is not None:
            self.homed.clear()
        self.active = self._brake = self._at_end = None
        self._legs.clear()
        self._plan.clear()
        self._head_waits = False
        self.probing = self.door = self._jogging = False
        self.spindle = 5
        self.coolant.clear()
        self.alarm = self._locked = True
        self._alarm_code = code
        self._emit('ALARM:%d' % code)
        if code in (1, 2):
            self._emit('[MSG:Reset to continue]')
            # stock GRBL waits in an empty loop: no line and no ? is answered. grblHAL answers.
            self.paused = not self.grblhal
        elif code == 10:
            self.paused = False  # grblHAL: no message, the soft E-stop has no pin
        else:
            self._locked = False
            self._soft_reset()

    def _stop_now(self):
        """grblHAL 0x19, protocol.c EXEC_STOP: the input is emptied, the move brakes, the spindle and the coolant stop
        and the modes start again. Homing is not stopped. An alarm is left, but not a required homing."""
        self.commands.clear()
        self._partial.clear()
        if self._homing or self._locked:
            return
        self.pending_tool_change = self._tool_return = None
        self._tool_backup = []
        standing = self.paused
        self._stopping = True
        self.paused = self._resume_on_hold = False
        self._at_end = None
        self._legs.clear()
        if standing or (self._brake is None and not self._start_brake()):
            self._stopped()

    def _stopped(self):
        waiting = self.active is not None and not self._active_acknowledged
        self.active = self._brake = None
        wcs, offsets, g92, tlo, tlo_mode = self.wcs, self.offsets, self.g92, self.tlo, self._tlo_mode
        alarm = self.alarm and self._homing_required
        overrides = self.feed_override, self.rapid_override, self.spindle_override, self.disabled
        self._reset_modes()
        self.wcs, self.offsets, self.g92, self.tlo, self._tlo_mode = wcs, offsets, g92, tlo, tlo_mode  # gc_init(true)
        self.feed_override, self.rapid_override, self.spindle_override, self.disabled = overrides
        self.selected_tool = self._loaded_tool
        self.alarm = alarm
        self.last_time = self.clock()
        if waiting:
            self._end_code = 0
            self._acknowledge(0)
        if not alarm:
            self._emit('[MSG:Stop]')

    def _soft_reset(self, alarm=0):
        # gnea gcode.c writes G10, G28.1 and G30.1 to the EEPROM in the check mode too: a reset does not undo them.
        # grblHAL gc_init (COMPATIBILITY_LEVEL 0): the G92 and the tool offset survive a warm reset.
        offsets, g92, tlo = self.offsets, self.g92, self.tlo
        locked = bool(self.alarm or alarm or self.sleeping)
        if alarm:
            self.homed.clear()  # the position is lost
        self.active = None
        self.commands.clear()
        self._partial.clear()  # the replies stay: they are on the wire already
        self._reset_modes()
        self.offsets = offsets
        if self.grblhal:
            self.g92, self.tlo = g92, tlo       # $G prints G49 until the next G43.1: only the mode is cleared
            self.selected_tool = self._loaded_tool  # gc_state.tool_pending = gc_state.tool->tool_id
        # grblHAL main: memset(&sys, 0, offsetof(system_t, homed)), the switch starts off again
        self.optional_stop = False
        self.last_time = self.clock()
        if alarm:
            self._alarm_code = alarm
            self._emit('ALARM:%d' % alarm)  # Printed before the banner, as GRBL does.
        self.replies.append(self._banner())
        bits = int(self.settings[22]) if self.grblhal else 0
        self._homing_required = bits & 69 == 5 and len(self.homed) < 3  # bits 0 and 2 on, bit 6 off
        self.alarm = locked or self._homing_required
        if self._homing_required:
            self._alarm_code = 11
            self._emit('ALARM:11')
            self._emit('[MSG:Homing cycle required]')
        elif locked:
            self._emit("[MSG:'$H'|'$X' to unlock]")
        else:
            self._run_startup()

    def _run_startup(self):
        self.commands.extendleft(_StartupLine(line) for line in reversed(self.startup_lines) if line)

    def _stripped(self, line):
        text = re.sub(r'\([^)]*\)', '', line).split(';', 1)[0].strip().upper()
        # gnea protocol.c drops each `/`; grblHAL gcode.c a leading one (block delete is off)
        return (text[1:].strip() if text.startswith('/') else text) if self.grblhal else text.replace('/', '')

    def close(self):
        with self.lock:
            self.stop()
            self.commands.clear()
            self.active = None
            self._plan.clear()
            self.replies.clear()
            self._partial.clear()
            self._read_buffer.clear()

    def reset_input_buffer(self):
        with self.lock:
            self.replies.clear()
            self._read_buffer.clear()

    def _emit(self, text):
        self.replies.append((text + '\n').encode('ascii', errors='replace'))

    def _coordinates(self, values, fmt='.6f'):
        if self.settings[13] and not self.grblhal:
            # Stock AVR printFloat_CoordValue uses INCH_PER_MM and binary32
            # intermediates. Dividing -102 by 25.4 misses the observed -4.0158.
            fields = []
            for value in values:
                inches = c_float(c_float(value).value * c_float(0.0393701).value).value
                scaled = c_float(abs(inches) * 100).value
                scaled = c_float(scaled * 100).value
                whole, fraction = divmod(int(c_float(scaled + 0.5).value), 10000)
                sign = '-' if inches < 0 else ''
                fields.append(f'{sign}{whole}.{fraction:04d}')
            return ','.join(fields)
        unit = 25.4 if self.settings[13] else 1
        if not self.grblhal and not self.settings[13]:
            fmt = '.3f'
        return ','.join(format(value / unit, fmt) for value in values)

    def _probe_reply(self):
        return ('[PRB:%s:%d]\n' % (self._coordinates(self.last_probe or (0, 0, 0)), self.probe_ok)).encode('ascii')

    def _probe_done(self):
        state, self._probe_state = self._probe_state, None
        self.probing = False
        self.probe_ok = state is None
        if state == 'initial':
            # gnea motion_control.c: EXEC_ALARM_PROBE_FAIL_INITIAL, no probe report
            self.alarm = True
            self._alarm_code = 4
            self._emit('ALARM:4')
            return
        if state is None:
            self.last_probe = self.position
            # gnea and grblHAL mc_probe_cycle: PRB is latched at the contact, then the move brakes
            self.position = self._probe_stop or self.position
        elif self.motion in (38.2, 38.4):
            self.alarm = True
            self._alarm_code = 5
            self._emit('ALARM:5')  # EXEC_ALARM_PROBE_FAIL_CONTACT
            if self.grblhal:
                self.last_probe = self.position
        else:
            self.last_probe = self.position
        self._report_probe()

    def _report_probe(self):
        if not self.grblhal or int(self.settings[10]) & 128:
            self.replies.append(self._probe_reply())

    def _contact_height(self):
        """The machine Z of the virtual touch plate: an injected contact, else work Z0 without the tool offset.

        The plate does not follow the TLO, so each tool measures the same height and the work zero stays valid.
        """
        if self.probe_heights:
            return self.probe_heights.popleft()
        return self.offsets[self.wcs][2] + self.g92[2]

    def _probe_end(self, start, end, checking):
        if end == start:
            raise _SystemError(33)  # gnea gcode.c: "[Target same as current]"
        self._check_travel(end)
        self._probe_state = None
        self._probe_target, self._probe_stop = end, None
        if checking:
            return end
        contact = self._contact_height()
        away = self.motion in (38.4, 38.5)
        if (start[2] <= contact) != away:
            self._probe_state = 'initial'
            return start
        fraction = (contact - start[2]) / (end[2] - start[2]) if end[2] != start[2] else 2
        if not 0 <= fraction <= 1:
            self._probe_state = 'miss'
            return end
        return tuple(a + (b - a) * fraction for a, b in zip(start[:2], end[:2])) + (contact,)

    def _limited_time(self, start, end, arc, seconds):
        """gnea and grblHAL planner: limit_value_by_axis_maximum, the $110-$112 rate of each axis. An arc is a row of
        chords, each one with the limit of its direction."""
        if arc is None:
            moves = [tuple(b - a for a, b in zip(start, end))]
        else:
            _, radius, angle, sweep, u, v = arc
            w = ({0, 1, 2} - {u, v}).pop()
            moves = []
            for n in range(64):
                place = angle + sweep * (n + .5) / 64
                move = [0.0, 0.0, 0.0]
                move[u], move[v] = -math.sin(place) * radius * sweep / 64, math.cos(place) * radius * sweep / 64
                move[w] = (end[w] - start[w]) / 64
                moves.append(move)
        shortest = [max(abs(part) * 60 / self.settings[110 + i] for i, part in enumerate(move)) for move in moves]
        if self.motion == 0:
            return sum(shortest)
        self._times = (seconds, sum(shortest))
        if not all(limit <= seconds / len(moves) for limit in shortest):
            seconds = sum(max(seconds / len(moves), limit) for limit in shortest)
        if self.probing and self._probe_state is None:
            self._probe_stop = self._braked_probe(start, end, seconds)
        return seconds

    def _braked_probe(self, start, contact, seconds):
        """v*v / (2*a) beyond the contact with the $120-$122 acceleration, never beyond the programmed target."""
        length = math.dist(start, self._probe_target)
        travel = math.dist(start, contact)
        if not travel or not seconds:
            return contact
        parts = [(b - a) / length for a, b in zip(start, self._probe_target)]
        rate = min(self.settings[120 + i] / abs(part) for i, part in enumerate(parts) if abs(part) > 1e-9)
        distance = min((travel / seconds) ** 2 / (2 * rate), length - travel)
        return tuple(c + part * distance for c, part in zip(contact, parts))

    @staticmethod
    def _override_ratio(times, rapid, old, new):
        """The change of the duration by an override; the feed of a move stays below its axis limits."""
        if times is None or rapid:
            return old / new
        seconds, shortest = times
        before, after = max(seconds * 100 / old, shortest), max(seconds * 100 / new, shortest)
        return after / before if before else 1.0

    def _speed(self):
        """The present speed of the active move, mm/min."""
        start, end, duration, elapsed, path = self.active
        if duration <= 0:
            return 0.0
        if callable(path):
            part = min(elapsed / duration, 1 - 1e-6)
            return math.dist(path(part), path(part + 1e-6)) / 1e-6 / duration * 60
        if path is None:
            return math.dist(start, end) / duration * 60
        w = ({0, 1, 2} - set(path[4:])).pop()
        return math.hypot(path[1] * path[3], end[w] - start[w]) / duration * 60

    def _check_travel(self, *points):
        """gnea system_check_travel_limits: the travel is -$130..0; grblHAL checks the homed axes only."""
        if not self.settings[20]:
            return
        for i in range(3):
            low, high = -self.settings[130 + i], 0.0
            if self.grblhal:
                if i not in self.homed:
                    continue
                if int(self.settings[22]) & 8 and int(self.settings[23]) & 1 << i:
                    low, high = 0.0, self.settings[130 + i]
                margin = self.settings[27] if int(self.settings[21]) & 1 else 0.0
                low, high = low + margin, high - margin
            if any(not low - 1e-6 <= point[i] <= high + 1e-6 for point in points):
                raise _SoftLimit('Soft limit')

    def _limit_arc(self):
        """gnea mc_arc: each chord is one move of the 15-block planner; the check is at the queue of the chord.

        :return: True when the arc starts to run and the limit stops it later; False: ALARM:2 without motion.
        """
        start, end, seconds, _, path = self.active
        if path is None or callable(path) or self.grblhal:
            return False  # grblHAL check_arc_travel_limits: the whole arc is checked before it starts
        center, radius, angle, sweep, u, v = path
        count = self._chords(path)

        def point(n):
            if n >= count:
                return end
            place = [a + (b - a) * n / count for a, b in zip(start, end)]
            place[u] = center[0] + radius * math.cos(angle + sweep * n / count)
            place[v] = center[1] + radius * math.sin(angle + sweep * n / count)
            return tuple(place)
        for bad in range(1, count + 1):
            try:
                self._check_travel(point(bad))
            except _SoftLimit:
                break
        else:
            return False
        if bad <= 15:
            return False  # the planner is not full: no cycle start yet
        first, last = (bad - 15) / count, (bad - 1) / count

        def cut(a, b):
            return [point(round(a * count)), point(round(b * count)), seconds * (b - a), 0.0,
                    (center, radius, angle + sweep * a, sweep * (b - a), u, v)]

        def stop():
            self._limit_stop = True
            if not self._start_brake():
                self._hold_complete()
        self.active = cut(0, first)
        self._legs.append((cut(first, last), False, False, stop))
        return True

    def _check_active(self):
        start, end, _, _, path = self.active
        points = [end]
        if path is not None and not callable(path):
            center, radius, angle, sweep, u, v = path
            for n in range(1, 64):
                point = list(end)
                point[u] = center[0] + radius * math.cos(angle + sweep * n / 64)
                point[v] = center[1] + radius * math.sin(angle + sweep * n / 64)
                points.append(point)
        self._check_travel(*points)

    def _state(self):
        if self.sleeping:
            return 'Sleep'
        if self._homing:
            return 'Home'
        if self.alarm:
            return 'Alarm'
        if self.pending_tool_change is not None:
            return 'Jog' if self._jogging else 'Tool'
        if self.check_mode:
            return 'Check'
        if self.door and not self._cancel_jog:
            return 'Door:3' if self._restore > 0 else 'Door:2' if self._brake is not None else 'Door:0'
        if self.paused or (self._brake is not None and not self._cancel_jog):
            return 'Hold:1' if self._brake is not None else 'Hold:0'
        if self._jogging:
            return 'Jog'
        return 'Run' if self.active or self.commands else 'Idle'

    def _status(self, full=False):
        if self._homing and not (self.grblhal and int(self.settings[10]) & 4096):
            self._status_due = True  # the homing cycle does not answer; one report at its end
            return
        if self._locked and not self.grblhal:
            return
        state = self._state()
        unit = 25.4 if self.settings[13] else 1
        mask = int(self.settings[10])
        if self.grblhal:  # report.c: the sub-states
            if state == 'Alarm' and (full or mask & 1024) and self._alarm_code:
                state = 'Alarm:%d' % self._alarm_code
            elif state == 'Run' and mask & 2048 and self.probing:
                state = 'Run:2'
        wco = self.wco
        if mask & 1:
            fields = [state, 'MPos:' + self._coordinates(self.position)]
        else:
            fields = [state, 'WPos:' + self._coordinates(a - b for a, b in zip(self.position, wco))]
        if mask & 2:
            used = len(self._partial) + self._rx_lines()
            size = 1024 if self.grblhal else 128
            fields.append(f'Bf:{max(0, self.planner_size - self._planned())},{max(0, size - used)}')
        if self.grblhal and mask & 4 and self._line_number:
            fields.append('Ln:%d' % self._line_number)
        if self.grblhal and mask & 8192 and self.active and not self._dwelling:
            fields.append('DTG:' + self._coordinates(a - b for a, b in zip(self.active[1], self.position)))
        feed = round(self._speed(), 3) if self.active and not self.paused and not self._dwelling else 0
        rpm = self.rpm
        if self._laser():
            rpm = self._laser_power
            if self._laser_dynamic:  # gnea stepper.c: rpm *= current speed / programmed rate; off at the end
                rpm *= (self._factors()[0] / 100 if self.active and not self.paused and not self._dwelling else 0)
        rpm = rpm * self._factors()[2] / 100 if self.spindle != 5 and not self._spindle_stopped else 0
        if rpm:
            # gnea spindle_compute_pwm_value, grblHAL spindle_set_rpm: the range $31 to $30; $G keeps the S word
            rpm = self.settings[30] if self.settings[31] >= self.settings[30] else max(
                self.settings[31], min(self.settings[30], rpm))
        accessory = ('S' if self.spindle == 3 else 'C' if self.spindle == 4 else '')
        if self._laser() and not rpm and not self.grblhal:
            accessory = ''  # gnea spindle_get_state reads the PWM output: no power is no S
        if self._spindle_stopped:
            accessory = ''
        accessory += ('F' if 8 in self.coolant else '') + ('M' if 7 in self.coolant else '')
        if self.check_mode or (self.door and self._restore <= 0):
            # spindle_sync/coolant_sync return in STATE_CHECK_MODE (gnea spindle_control.c; grblHAL
            # spindle_set_state): the pins never move, so report.c prints no A: and FS shows rpm 0.
            accessory, rpm = '', 0
        if not self.grblhal or mask & 8:
            fields.append(f'FS:{feed / unit:g},{rpm:g}')
        if self.pins and (not self.grblhal or mask & 16):
            fields.append('Pn:' + self.pins)
        offsets = (wco, unit)
        overrides = (self.feed_override, self.rapid_override, self.spindle_override, accessory)
        busy = state.split(':')[0] in ('Run', 'Jog', 'Hold', 'Door', 'Home')
        show_wco = (not self.grblhal or mask & 32) and (
            full or offsets != self._reported_wco or self._wco_reports <= 0)
        show_ov = (not self.grblhal or mask & 64) and (
            full or overrides != self._reported_overrides or self._override_reports <= 0)
        if show_wco and show_ov and not full:
            if self.grblhal:
                show_wco = False
            else:
                show_ov = False
        if show_wco:
            fields.append('WCO:' + self._coordinates(wco))
            self._reported_wco = offsets
            self._wco_reports = 30 if busy else 10
        if show_ov:
            fields.append('Ov:%d,%d,%d' % overrides[:3])
            # grblHAL report.c: spindle or coolant on or just changed, a tool change, or a full report
            if accessory or (self.grblhal and (full or self.pending_tool_change is not None or (
                    self._reported_overrides is not None and self._reported_overrides[3] != accessory))):
                fields.append('A:' + accessory + ('T' if self.pending_tool_change is not None else ''))
            self._reported_overrides = overrides
            self._override_reports = 20 if busy else 10
        self._wco_reports -= 1
        self._override_reports -= 1
        self._emit('<' + '|'.join(fields) + '>')
        if self.grblhal and mask & 512:  # report.c EXEC_GCODE_REPORT: $G after a report when a mode changed
            modes = self._modes()
            if modes != self._reported_modes:
                self._reported_modes = modes
                self._emit(modes)

    def _rx_lines(self):
        """The bytes of the lines in the receive buffer; a line that waits for the planner has left it."""
        used = sum(len(line) + 1 for line in self.commands)
        return used - len(self.commands[0]) - 1 if self._head_waits and self.commands else used

    def write(self, data):
        with self.lock:
            if not self.is_open:
                raise OSError('Virtual controller is closed')
            if len(data) + len(self._partial) + sum(len(line) for line in self.commands) > 65536:
                raise ValueError('Virtual controller command queue is full')
            self.advance()
            for byte in bytes(data):
                # an idle main loop takes the bytes out of the buffer at once; a line that is too long gives error:11
                waiting = len(self._partial) if self.commands or self.active or self.paused else 0
                if byte < 128 and byte not in (0x3f, 0x21, 0x7e, 0x18, 0x19) and (
                        waiting + self._rx_lines() >=
                        (1023 if self.grblhal else 127)):  # RX_BUFFER_SIZE 1024 (grblHAL stream.h), 128 (gnea)
                    continue  # gnea serial.c: "Write data to buffer unless it is full." The byte is lost.
                if byte == ord('?') or (self.grblhal and byte in (0x80, 0x87)):
                    self._status(full=byte == 0x87)
                elif self.grblhal and byte == 0x83:
                    self._system('$G')
                elif byte == ord('!') or (self.grblhal and byte == 0x82):
                    self.set_paused(True)
                elif byte == ord('~') or (self.grblhal and byte == 0x81):
                    # grblHAL: a jog takes no cycle start
                    if self.pending_tool_change is not None and self._tool_acknowledged and not self._jogging:
                        if self.settings[341] == 3 and self._tool_return is not None:
                            if self.active is None:
                                self._probe_toolsetter()
                        elif self._tool_return is not None and not self._tool_measured:
                            self._emit('[MSG:Warning: Perform a probe with $TPW first!]')
                        else:
                            self._end_tool_change()
                    if self.pending_tool_change is None:
                        self.set_paused(False)
                elif byte == 0xa3 and self.grblhal:
                    if self.pending_tool_change is not None and not self._tool_acknowledged:
                        # grblHAL stream.c: the ack restores input; the job lines wait until ~.
                        self._tool_backup = list(self.commands)
                        self.commands.clear()
                        self.paused = False
                        self.last_time = self.clock()
                    self._tool_acknowledged = self.pending_tool_change is not None
                elif byte == 0x88 and self.grblhal:
                    self.optional_stop = not self.optional_stop
                elif byte == 0x18:
                    # mc_reset raises ALARM:3 only in motion (cycle, jog, Hold:1) and ALARM:6 in the homing
                    # cycle; a complete hold (Hold:0) or a dwell does not. A prior Alarm survives the reset.
                    interrupted = self.active is not None and not self._dwelling and not self.paused
                    self._soft_reset(6 if self._homing else 3 if interrupted else 0)
                elif byte == 0x19 and self.grblhal:
                    self._stop_now()
                elif byte == 0x9f and self.grblhal:
                    # protocol.c CMD_SOFT_ESTOP: mc_reset with Alarm_EStop, then only a reset is taken
                    if not self._locked:
                        self.commands.clear()
                        self._partial.clear()
                        self.pending_tool_change = None
                        self._tool_backup = []
                        self._homing = False
                        self._critical(10)
                elif byte == 0x84:
                    self._open_door()
                elif byte == 0x85:
                    # Jog cancellation is deliberately restricted to an active jog.
                    if self._jogging and not self._cancel_jog:
                        self._stop_jog()
                elif 0x90 <= byte <= 0x97 or (self.grblhal and byte == 0x98):
                    old = self._factors()
                    if byte <= 0x94:
                        deltas = {0x90: 0, 0x91: 10, 0x92: -10, 0x93: 1, 0x94: -1}
                        self.feed_override = (100 if byte == 0x90 else
                                              max(10, min(200, self.feed_override + deltas[byte])))
                    else:
                        self.rapid_override = {0x95: 100, 0x96: 50, 0x97: 25, 0x98: 5}[byte]
                    new = self._factors()
                    # no override in a homing, jog or probe move (gnea PL_COND_FLAG_NO_FEED_OVERRIDE)
                    if self.active is not None and not (self._dwelling or self._homing or self._jogging or self.probing):
                        for active, times, rapid in [(self.active, self._times, self._active_rapid)] + [
                                (block.state['active'], block.state['_times'], block.state['_active_rapid'])
                                for block in self._plan]:
                            ratio = self._override_ratio(times, rapid, old[rapid], new[rapid])
                            active[2] *= ratio
                            active[3] *= ratio
                elif 0x99 <= byte <= 0x9d:
                    delta = {0x99: 0, 0x9a: 10, 0x9b: -10, 0x9c: 1, 0x9d: -1}[byte]
                    self.spindle_override = (100 if byte == 0x99 else
                                             max(10, min(200, self.spindle_override + delta)))
                elif byte == 0x9e:
                    # both: only in the HOLD state
                    if self._state() == 'Hold:0' and self.spindle != 5:
                        self._spindle_stopped = not self._spindle_stopped
                elif byte in (0xa0, 0xa1):
                    # gnea: Idle, Run, Hold and Jog; grblHAL: not in Jog
                    if self._state().split(':')[0] not in (('Idle', 'Run', 'Hold') if self.grblhal else
                                                           ('Idle', 'Run', 'Hold', 'Jog')):
                        continue
                    code = 8 if byte == 0xa0 else 7
                    self.coolant.symmetric_difference_update({code})
                elif byte in (10, 13):
                    # grblHAL protocol.c: the second byte of a CR LF pair is no line of its own
                    pair = self.grblhal and not self._partial and self._last_eol not in (None, byte)
                    self._last_eol = None if pair else byte
                    if not pair:
                        # A feed hold suspends the main loop: the line waits for the resume. In the Tool state
                        # before 0xA3 the lines wait too (stream.c: hal.stream.read = stream_get_null).
                        self.commands.append(self._partial.decode('ascii', errors='replace'))
                        self._partial.clear()
                elif byte >= 128 or byte < 32:
                    continue  # Reserved realtime bytes do not acknowledge a queued line; control bytes are dropped.
                else:
                    self._last_eol = None
                    self._partial.append(byte)
                    if len(self._partial) > 4096:
                        self._partial.clear()
                        raise ValueError('Virtual command exceeds 4096 bytes')
            self.advance()
            return len(data)

    def read(self, size=1):
        with self.lock:
            self.advance()
            while self.replies:
                self._read_buffer.extend(self.replies.popleft())
            result = bytes(self._read_buffer[:max(0, size)])
            del self._read_buffer[:len(result)]
            return result

    def readline(self, size=-1):
        with self.lock:
            if not self.is_open:
                return b''
            self.advance()
            if self._read_buffer:
                end = self._read_buffer.find(b'\n')
                count = len(self._read_buffer) if end < 0 else end + 1
                if size >= 0:
                    count = min(count, size)
                result = bytes(self._read_buffer[:count])
                del self._read_buffer[:count]
                return result
            if self.replies:
                self._read_buffer.extend(self.replies.popleft())
                return self.readline(size)
        self.cancel.wait(self.timeout)
        return self.read(0) if not self.is_open else self._readline_available(size)

    def _readline_available(self, size):
        with self.lock:
            self.advance()
            if not self.replies and not self._read_buffer:
                return b''
            return self.readline(size)

    def readlines(self):
        result = []
        while self.in_waiting:
            result.append(self.readline())
        return result

    def confirm_tool_change(self, tool, token=None):
        with self.lock:
            if self.pending_tool_change is None or tool != self.pending_tool_change:
                raise ValueError('No matching virtual tool change')
            self._end_tool_change()
            self.paused = False
            self.last_time = self.clock()

    def _end_tool_change(self):
        self.pending_tool_change = None
        self.commands.extend(self._tool_backup)
        self._tool_backup = []
        back, self._tool_return = self._tool_return, None
        if back is None:
            return
        # grblHAL tool_change.c restore(): Z home, the previous X Y, the spindle and coolant, then Z
        position, self.spindle, self.coolant, offset = back
        x, y, z = self.position
        home = self._home_position(2)
        # previous Z is kept without the offsets and gets the present ones back (gc_get_offset)
        self._queue_moves([((x, y, home), 0), ((position[0], position[1], home), 0),
                           ((position[0], position[1], position[2] - offset + self.wco[2]), 0)])
        self._active_acknowledged = True

    def _home_position(self, axis):
        """gnea limits.c: the position after homing is the pull-off ($27) from the switch ($23)."""
        if self.grblhal and int(self.settings[22]) & 8:
            return 0.0
        if int(self.settings[23]) & 1 << axis:
            return self.settings[27] - self.settings[130 + axis]
        return -self.settings[27]

    def _queue_moves(self, moves):
        """Straight moves of one line: (end, rate in mm/min); rate 0 is a rapid."""
        position = self.position
        for end, rate in moves:
            seconds = (math.dist(position, end) * 60 / rate if rate else
                       max(abs(b - a) * 60 / self.settings[110 + i] for i, (a, b) in enumerate(zip(position, end))))
            self._legs.append(([position, end, seconds, 0.0, None], False, not rate, None))
            position = end
        self._next_leg()
        self.probing = False

    def _start_homing(self, axes):
        """Z first, then X and Y (gnea config.h HOMING_CYCLE_0/1); the switches are at the ends of the travel."""
        seek, feed, pulloff = self.settings[25], self.settings[24], self.settings[27]
        position = list(self.position)
        for cycle in ((2,), (0, 1)):
            cycle = [i for i in cycle if i in axes]
            if not cycle:
                continue
            start = tuple(position)
            switch = [-self.settings[130 + i] if int(self.settings[23]) & 1 << i else 0.0 for i in cycle]
            travel = max(abs(position[i] - s) for i, s in zip(cycle, switch))
            # approach and pull-off at $25, the second approach at $24, 4 debounce delays ($26)
            seconds = ((travel + 2 * pulloff) / seek + pulloff / feed) * 60 + 4 * self.settings[26] / 1000
            if self.homing_fault == 9:
                # gnea limits.c: the search ends after HOMING_AXIS_SEARCH_SCALAR 1.5 times the travel
                search = 1.5 * max(self.settings[130 + i] for i in cycle)
                for i in cycle:
                    position[i] += -search if int(self.settings[23]) & 1 << i else search
                seconds = search / seek * 60
            else:
                for i in cycle:
                    position[i] = self._home_position(i)
            self._legs.append(([start, tuple(position), seconds, 0.0, None], False, False, None))
            if self.homing_fault:
                break
        self._next_leg()
        self._homing = True
        self.probing = False
        fault = self.homing_fault
        self._at_end = (lambda: self._homing_failed(fault)) if fault else lambda: self._homed(axes)

    def _homing_failed(self, code):
        self._homing = False
        self._active_acknowledged = True  # mc_reset: the $H line gets no answer
        self._critical(code)
        return False

    def _homed(self, axes):
        if self._status_due:
            self._status_due = self._homing = False
            self._emit_home_report()
        self._homing = self.alarm = self._homing_required = False
        self.homed.update(axes)
        if 2 in axes:
            self._tlo_reference = None
        if len(axes) == 3 and any(self.startup_lines):
            # gnea system.c: system_execute_startup() runs before the ok of $H; the empty line gives that ok
            self._active_acknowledged = True
            self.commands.appendleft('')
            self._run_startup()
        return False

    def _emit_home_report(self):
        self.replies.append(('<Home|MPos:%s|FS:0,0>\n' % self._coordinates(self.position)).encode('ascii'))

    def _begin(self, line):
        # A rejected block must not partially change modal state or consume a contact.
        self._startup = str(line) if isinstance(line, _StartupLine) else None
        self._head_waits = False
        snapshot = self._snapshot()
        physical_position = self.position
        checking = self.check_mode
        try:
            if checking:
                self.position = self._check_position
            self._block(line)
            if checking:
                self.position = physical_position
                self._instant()
            # the planner holds an accepted jog or move; a long arc has its ok later, see _ok_given()
            return self._jogging or (self._plain_move() and self._planned() <= self.planner_size)
        except (ValueError, OverflowError) as error:
            self._go_back(snapshot)
            self.active = self._at_end = self._after_ack = None
            self._legs.clear()
            self._end_code = 0
            self.position = physical_position
            if isinstance(error, _SoftLimit):
                self._critical(2)  # gnea limits.c limits_soft_check, in check mode too: no answer to the line
                raise _SystemError(None) from error
            raise self._explained(error) from error

    def _instant(self):
        self.probing = False
        self.active = [self.position, self.position, 0.0, 0.0, None]

    def _require(self, *states):
        """gnea / grblHAL system.c: STATUS_IDLE_ERROR (8) when the command is not allowed in this state."""
        state = self._state().split(':')[0]
        # a line that is executed in the main loop: what is behind it in the queue is no motion
        if state == 'Run' and self.active is None:
            state = 'Idle'
        if state not in states:
            raise _SystemError(8)

    def _modes(self):
        coolant = ' '.join('M%d' % n for n in sorted(self.coolant)) or 'M9'
        feed = self.feed / (25.4 if self.settings[13] else 1)  # the report units, not G20/G21
        number = self._loaded_tool if self.grblhal else self.selected_tool  # grblHAL prints the tool in the spindle
        g92 = more = tool = ''
        if self.grblhal:  # report.c report_gcode_modes
            g92 = ' G92' if any(self.g92) else ''
            more = ' G40 %s G%d G50' % ('G43.1' if self._tlo_mode else 'G49', self.retract_mode)
            tool = ' M6' if self.pending_tool_change is not None else ''
        return (f'[GC:G{self.motion:g} G{_WCS[self.wcs]:g}{g92} G{self.plane} G{20 if self.scale == 25.4 else 21} '
                f'G{90 if self.absolute else 91} G{93 if self.inverse_time else 94}{more} M{self.spindle}{tool} '
                f'{coolant} T{number} F{feed:g} S{self.rpm:g}]')

    def _system(self, text):
        hal_check = ('Check',) if self.grblhal else ()
        if text == '$' or (self.grblhal and text == '$HELP'):
            extra = ' $I+ $x' if self.grblhal else ''
            self._emit(f'[HLP:$$ $# $G $I{extra} $x=val $J=line $C $X $H ~ ! ? ctrl-x]')
            return
        if self.grblhal and re.fullmatch(r'\$\d+', text):
            key = int(text[1:])
            if key not in self.settings:
                raise _SystemError(53)
            self._emit(f'${key}={self.settings[key]:g}')
            return
        if self.grblhal and re.fullmatch(r'\$E(\*|[AE]G?|G|S[GH]?)', text):
            self._enumerate(text[2:])   # system.c: in each state
            return
        match = re.fullmatch(r'\$SED=(\d+)', text) if self.grblhal else None
        if match:
            if int(match[1]) in self.settings:
                self._emit('[SETTINGDESCR:%d|]' % int(match[1]))
            return
        if text == '$I' or (self.grblhal and text == '$I+'):
            self._require('Idle', 'Alarm', *hal_check)
            version = '1.1f.20261129' if self.grblhal else '1.1h.20190825'
            self._emit(f'[VER:{version}:FlatCAM virtual memory controller]')
            # grblHAL: DEFAULT_PLANNER_BUFFER_BLOCKS 100, RX_BUFFER_SIZE 1024; H and L follow $22 bits 1 and 2
            bits = int(self.settings[22]) if self.grblhal else 0
            self._emit('[OPT:VNM%s%s%s,%d,1024,3,0]' % (
                'Z' if bits & 9 == 9 else '', 'H' if bits & 3 == 3 else '', '' if bits & 5 == 5 else 'L',
                self.planner_size) if self.grblhal else '[OPT:VM,%d,128]' % self.planner_size)
            if self.grblhal:
                self._emit('[AXS:3:XYZ]')
                self._emit('[NEWOPT:ENUMS,RT+,%sTC,SED]' % ('HOME,' if bits & 1 else ''))
                self._emit('[FIRMWARE:grblHAL]')
                self._emit('[AUX IO:0,4,0,0]')
            return
        if text == '$$' or (self.grblhal and text == '$+'):
            self._require('Idle', 'Alarm', 'Check', 'Jog', 'Tool')  # not in a cycle or a hold
            for key, value in sorted(self.settings.items()):
                fmt = 'g'
                if self.grblhal:
                    if key in (0, 24, 25):
                        fmt = '.1f'
                    elif key in (11, 12, 27, 28, 30, 31) or (key // 10 in (10, 11, 12, 13) and key % 10 < 3):
                        fmt = '.3f'
                self._emit(f'${key}={value:{fmt}}')
            return
        if text == '$G':
            self._emit(self._modes())
            return
        if text == '$#':
            if not self.grblhal:
                self._require('Idle', 'Alarm')
            for i, offset in enumerate(self.offsets):
                self._emit('[G%g:%s]' % (_WCS[i], self._coordinates(offset)))
            for code in (28, 30):
                self._emit('[G%d:%s]' % (code, self._coordinates(self.home_positions[code])))
            self._emit('[G92:%s]' % self._coordinates(self.g92))
            self._emit('[TLO:%s]' % self._coordinates((self.tlo,), 'g'))
            probe = self.last_probe or (0, 0, 0)
            self._emit('[PRB:%s:%d]' % (self._coordinates(probe, 'g'),
                                       self.probe_ok))
            return
        if text == '$C':
            # gnea system.c case 'C': "if (sys.state) { return(STATUS_IDLE_ERROR); } // Requires no alarm mode."
            self._require('Idle', 'Check')
            if not self.check_mode:
                self._check_position = self.position
                self.check_mode = True
                # GRBL 1.1 report.c and grblHAL messages.c: the text is only "Enabled" / "Disabled"
                self._emit('[MSG:Enabled]')
            else:
                # gnea system.c: mc_reset(), then "ok", then the reset with its banner
                self._emit('[MSG:Disabled]')
                self._after_ack = self._soft_reset
            return
        if text == '$X':
            if self._homing_required:
                raise _SystemError(46)
            if self.alarm:
                self._emit('[MSG:Caution: Unlocked]')
            self.alarm = False
            return
        match = re.fullmatch(r'\$H([XYZ]?)', text)
        if match:
            if match[1] and not self.grblhal:
                raise _SystemError(3)  # gnea config.h: HOMING_SINGLE_AXIS_COMMANDS is off
            self._require('Idle', 'Alarm')
            if not self.settings[22] or (match[1] and not int(self.settings[22]) & 2):
                raise _SystemError(5)
            if self.grblhal:
                self.spindle = 5
                self.coolant.clear()
            self._start_homing(['XYZ'.index(match[1])] if match[1] else [0, 1, 2])
            return
        if not self.grblhal and text == '$SLP':
            self._require('Idle', 'Alarm')
            self._after_ack = self._sleep
            return
        match = re.fullmatch(r'\$RST=(.)', text)
        if match and match[1] in ('$#*&' if self.grblhal else '$#*'):
            self._require('Idle', 'Alarm', *hal_check)
            if match[1] in '$*':
                self.settings = dict(self._factory_settings)
            if match[1] in '#*':
                self.offsets = [[0.0] * 3 for _ in self.offsets]
                self.home_positions = {28: (0.0, 0.0, 0.0), 30: (0.0, 0.0, 0.0)}
            if match[1] == '*':
                self.startup_lines = ['', '']
            self._emit('[MSG:Restoring defaults]')
            self._after_ack = self._soft_reset
            return
        if text == '$N':
            self._require('Idle', 'Alarm', *hal_check)
            for number, block in enumerate(self.startup_lines):
                self._emit('$N%d=%s' % (number, block))
            return
        match = re.fullmatch(r'\$N([01])=(.*)', text)
        if match:
            self._require('Idle')  # gnea system.c: "Store startup line [IDLE Only]. Prevents motion during ALARM."
            block = ''.join(match[2].split())
            if block.startswith('$'):
                raise _SystemError(1)
            if block:
                self._block(block)  # executed as G-code first; a wrong line is not stored
            self.startup_lines[int(match[1])] = block
            return
        if self.grblhal and text == '$TLR':
            # system.c set_tool_reference: no state check, Status_OK; the reference is the last probe contact
            self._tlo_reference = self.last_probe[2] if self.probe_ok else None
            return
        if self.grblhal and text == '$TPW':
            self._touch_off()
            return
        match = re.fullmatch(r'\$(\d+)=(.*)', text)
        if match:
            self._require('Idle', 'Alarm', *hal_check)
            if not re.fullmatch(r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)', match[2]):
                raise _SystemError(2)
            key, value = int(match[1]), float(match[2])
            if not math.isfinite(value):
                raise _SystemError(2)
            if value < 0:
                raise _SystemError(4)
            if key not in self.settings:
                raise _SystemError(3)
            if key == 10 and (not value.is_integer() or value > (65535 if self.grblhal else 255)):
                raise _SystemError(52 if self.grblhal else 3)
            if key == 0 and value < 3:
                raise _SystemError(6)  # STATUS_SETTING_STEP_PULSE_MIN
            if key == 32 and self.grblhal and value > 2:
                raise _SystemError(3)
            if key in (0, 1, 2, 3, 23, 26) and not self.grblhal:
                value = int(value) & 255  # gnea settings.c: uint8_t int_value = trunc(value)
            if key in (4, 5, 6) and not self.grblhal:
                value = 1 if int(value) & 255 else 0
            if key in (13, 20) or (key in (21, 22, 32) and not self.grblhal):
                value = 1 if int(value) else 0  # gnea settings.c: "if (int_value) flag on, else off"
            if key == 22:
                value = int(value)
                if not value & 1:
                    value = self.settings[20] = 0  # "Force disable soft-limits"
            if key == 20 and value and not int(self.settings[22]) & 1:
                raise _SystemError(10)
            if 100 <= key <= 132 and value <= 0:
                raise ValueError('Motion settings must be positive')
            if key in (24, 25) and value <= 0:
                raise ValueError('The homing rates must be positive')
            if key == 32 and value not in (0, 1):
                raise ValueError('Lathe mode is not modeled')
            if key == 341 and value not in (0, 1, 2, 3, 4):
                raise ValueError('Unknown tool change mode')
            self.settings[key] = value
            return
        raise _SystemError(3)

    def _enumerate(self, kind):
        """grblHAL report.c: the lists of the alarms (EA), errors (EE), setting groups (EG) and settings (ES).

        The numbers and the form are those of the firmware. The texts of the codes are those of the Sender. The
        setting descriptions are empty, as in a build that has none.
        """
        from appPlugins.Common.grbl.grbl_messages import (
            ALARM_TEXTS, ERROR_TEXTS, GRBLHAL_ALARM_TEXTS, GRBLHAL_ERROR_TEXTS)
        for letter, name, texts in (('A', 'ALARMCODE', {**ALARM_TEXTS, **GRBLHAL_ALARM_TEXTS}),
                                    ('E', 'ERRORCODE', {0: '', **ERROR_TEXTS, **GRBLHAL_ERROR_TEXTS})):
            if kind == letter + 'G':
                self._emit('"Alarm Code in v1.1+"," Alarm Message in v1.0-"," Alarm Description"' if letter == 'A' else
                           '"Error Code in v1.1+","Error Message in v1.0-","Error Description"')
            for code, text in sorted(texts.items()):
                if kind == letter + 'G':
                    self._emit('"%d","N/A","%s"' % (code, text))
                elif kind in (letter, '*'):
                    self._emit('[%s:%d||%s]' % (name, code, text))
        if kind in ('G', '*'):
            for group in _HAL_GROUPS:
                self._emit('[SETTINGGROUP:%d|%d|%s]' % group)
        if kind == 'SG':
            self._emit('"$-Code"," Setting"," Units"," Setting Description"')
        elif kind == 'SH':
            self._emit('$-Code\tSetting\tUnits\tDatatype\tData format\tSetting Description\tMin\tMax')
        if kind not in ('S', 'SG', 'SH', '*'):
            return
        for key in sorted(self.settings):
            group, name, unit, datatype, form, low, high = _HAL_SETTINGS[key]
            if kind == 'SG':
                self._emit('"%d","%s","%s","",' % (key, name, unit))
            elif kind == 'SH':
                unit = unit or ('boolean', 'mask', 'mask', 'integer', 'mask', '', '')[datatype]
                form = form or ('axes' if datatype == 4 else '')
                self._emit('\t'.join((str(key), name, unit, _HAL_TYPES[datatype], form, '', low, high, '0', '0')))
            else:
                self._emit('[SETTING:%d|%d|%s|%s|%d|%s|%s|%s|0|0]' % (key, group, name, unit, datatype, form, low, high))

    def _factors(self):
        """The (feed, rapid, spindle) overrides that act now: 100 where M48 to M51 of grblHAL switched them off."""
        feed, rapid = (100, 100) if 'feed' in self.disabled else (self.feed_override, self.rapid_override)
        return feed, rapid, 100 if 'spindle' in self.disabled else self.spindle_override

    def _override_control(self, code, on):
        """grblHAL gcode.c [9. Override control]; M48 and M49 switch the feed, the rapid and the spindle override."""
        for name in {48: ('feed', 'spindle'), 49: ('feed', 'spindle'), 50: ('feed',), 51: ('spindle',),
                     53: ('hold',)}[code]:
            if code == 48 or (on and code != 49):
                self.disabled.discard(name)
            else:
                self.disabled.add(name)

    def _sleep(self):
        """gnea protocol.c: the spindle and the coolant stop; only a reset leaves the Sleep state."""
        self._emit('[MSG:Sleeping]')
        self.spindle = 5
        self.coolant.clear()
        self.sleeping = self.paused = True

    def _touch_off(self):
        """grblHAL tool_change.c tc_probe_workpiece: seek, retract, locate, retract; then the new tool offset."""
        if (self.pending_tool_change is None or not self._tool_acknowledged or self._tool_return is None or
                self.settings[341] not in (1, 2)):
            raise _SystemError(3)
        if self.active is not None:
            raise _SystemError(8)
        x, y, z = self.position
        contact = self._contact_height()
        bottom = max(z - self.settings[342], -self.settings[130 + 2])
        seek, feed, pull = self.settings[344], self.settings[343], self.settings[345]
        self.probe_ok = False
        if not (bottom <= contact < z and min(seek, feed, pull) > 0):
            if bottom < z and contact < z and seek > 0:
                self._queue_moves([((x, y, bottom), seek)])
            else:
                self._instant()

            def failed():
                self.last_probe = self.position
                self._report_probe()
                self._emit('[MSG:Probe failed, try again.]')
                self._end_code = 47
                return False
            self._at_end = failed
            return
        up = min(contact + 2 * _RETRACT, max(self._home_position(2), contact))
        self._queue_moves([((x, y, contact), seek), ((x, y, contact + _RETRACT), pull),
                           ((x, y, contact), feed), ((x, y, up), seek)])

        def measured():
            self.last_probe, self.probe_ok = (x, y, contact), True
            self._report_probe()
            self._report_probe()  # tc_probe_workpiece: two mc_probe_cycle calls
            if self._tlo_reference is not None:
                self.tlo, self._tlo_mode = contact - self._tlo_reference, True
            self._tool_measured = True
            self._emit('[MSG:%s]' % ('Press cycle start to continue.' if self.settings[341] == 2 else
                                     'Remove any touch plate and press cycle start to continue.'))
            return False
        self._at_end = measured

    def _probe_toolsetter(self):
        """grblHAL tool_change.c execute_probe ($341=3): probe the tool at G59.3, set its offset, go back."""
        x, y, z = self.offsets[8]
        here = self.position
        contact = self._contact_height()
        bottom = max(z - self.settings[342], -self.settings[130 + 2])
        seek, feed, pull = self.settings[344], self.settings[343], self.settings[345]
        self._active_acknowledged = True
        self.probe_ok = False
        there = [((x, y, here[2]), 0), ((x, y, z), 0)]
        if z <= contact or not bottom <= contact:
            alarm = 4 if z <= contact else 5

            def failed():
                # the error ends the tool change without the way back
                if alarm == 5:
                    self.last_probe = self.position
                self.alarm, self._alarm_code = True, alarm
                self._emit('ALARM:%d' % alarm)
                if alarm == 5:
                    self._report_probe()
                self._tool_return = None
                self._end_tool_change()
                return False
            self._queue_moves(there + ([((x, y, bottom), seek)] if alarm == 5 else []))
            self._at_end = failed
            return
        self._queue_moves(there + [((x, y, contact), seek), ((x, y, contact + _RETRACT), pull),
                                   ((x, y, contact), feed)])

        def probed():
            self.last_probe, self.probe_ok = (x, y, contact), True
            self._report_probe()
            self._report_probe()
            if self._tlo_reference is None:
                self._tlo_reference = contact
                self._emit('[MSG:Reference tool length offset established]')
            else:
                self.tlo, self._tlo_mode = contact - self._tlo_reference, True
            self._end_tool_change()
            return True
        self._at_end = probed

    def _plan_home(self, home, values):
        # gnea/grbl v1.1h.20190825 grbl/gcode.c, NON_MODAL_GO_HOME_0/1:
        # rapid via the work-coordinate waypoint, then to the saved machine axes.
        start = self.position
        axes = set(values).intersection('XYZ')
        via = tuple(values[a] * self.scale + (0 if self.absolute else start[i]) if a in axes else start[i]
                    for i, a in enumerate('XYZ'))
        end = tuple(v if not axes or a in axes else start[i]
                    for i, (a, v) in enumerate(zip('XYZ', self.home_positions[home])))
        def seconds(p, q):
            return max(abs(b - a) * 60 / self.settings[110 + i] for i, (a, b) in enumerate(zip(p, q)))
        first, second = seconds(start, via), seconds(via, end)
        duration = first + second
        if not math.isfinite(duration):
            raise ValueError('Motion exceeds numeric range')
        def path(fraction):
            t = fraction * duration
            if t < first:
                a, b, f = start, via, t / first
            else:
                a, b, f = via, end, (t - first) / second if second else 1
            return tuple(x + (y - x) * f for x, y in zip(a, b))
        self._check_travel(via, end)
        self.probing = False
        self.active = [start, end, duration, 0.0, path]

    def _block(self, line):
        text = self._stripped(line)
        jog = text.startswith('$J=')
        self._words = ([], [], False)
        if self._locked:
            raise _SystemError(79 if text.startswith('$') else 9)  # grblHAL: a critical alarm needs a reset
        if len(''.join(text.split())) > (256 if self.grblhal else 79):
            raise _SystemError(11)  # LINE_BUFFER_SIZE 80 (gnea protocol.h), 257 (grblHAL protocol.h)
        if not text:
            self._instant()  # gnea protocol.c: "Empty or comment line. For syncing purposes." ok
            return
        if text.startswith('$') and not jog:
            self._system(text)
            if self.active is None:
                self._instant()
            return
        if jog:
            self._require('Idle', 'Jog', 'Tool')
            text = text[3:]
        elif self.alarm:
            raise _SystemError(9)  # gnea protocol.c: "Everything else is gcode. Block if in alarm or jog mode."
        elif self.grblhal and self._last_error not in (0, 40) and not isinstance(line, _StartupLine):
            raise _SystemError(self._last_error)  # grblHAL protocol.c: "Block if error is active"
        values, codes, mcodes = self._parse(text)
        axes = set(values).intersection('XYZ')
        explicit = next((c for c in codes if c in _MOTIONS + _CANNED), None)
        motion = 1 if jog else explicit if explicit is not None else 80 if 80 in codes else self.motion
        nonmodal = next((c for c in codes if c in (10, 28, 30, 92)), None)
        tlo = next((c for c in codes if c in (43.1, 49)), None)
        # grblHAL: G49 is no axis command, the axis words of its block are a move
        moves = (nonmodal is None and (tlo is None or (tlo == 49 and self.grblhal)) and
                 (bool(axes) or explicit is not None))
        canned = moves and motion in _CANNED
        self._words = (codes, mcodes, moves and bool(axes))
        if int(values.get('N', 0)) > 10000000:
            raise _SystemError(27)  # gnea gcode.c: [Exceeds max line number] STATUS_GCODE_INVALID_LINE_NUMBER
        if jog and 'F' not in values:
            raise _SystemError(22)  # gnea gcode.c: for a jog "if (bit_isfalse(value_words,bit(WORD_F))) FAIL(22)"
        if 4 in codes and 'P' not in values:
            raise _SystemError(28)  # STATUS_GCODE_VALUE_WORD_MISSING
        if tlo == 43.1 and axes != {'Z'}:
            raise _SystemError(37)  # STATUS_GCODE_G43_DYNAMIC_AXIS_ERROR (TOOL_LENGTH_OFFSET_AXIS Z)
        if nonmodal in (10, 92) and not axes:
            raise _SystemError(26)
        if nonmodal == 10:
            if 'P' not in values and 'L' not in values:
                raise _SystemError(28)
            if int(values.get('P', 0)) > len(self.offsets):
                raise _SystemError(29)
            if int(values.get('L', 0)) not in (2, 20) or (values.get('L') == 2 and 'R' in values):
                raise _SystemError(20)
        if 53 in codes and motion not in (0, 1):
            raise _SystemError(30)
        if motion == 80 and axes and (not self.grblhal or nonmodal is None):
            raise _SystemError(31)
        if any(c in (62, 63, 64, 65) for c in mcodes):
            # grblHAL gcode.c: P missing, not a port; a fraction is cut off
            if 'P' not in values:
                raise _SystemError(28)
            if int(values['P']) >= len(self.outputs):
                raise _SystemError(39)
        if moves and motion not in (0, 80):
            inverse = not jog and (93 in codes or (self.inverse_time and 94 not in codes))
            if inverse and 'F' not in values:
                raise _SystemError(22)
            if not values.get('F', 0 if self.inverse_time != inverse else self.feed):
                raise _SystemError(22)  # gnea gcode.c: if (gc_block.values.f == 0.0) FAIL(UNDEFINED_FEED_RATE)
            if canned:
                self._parse_canned(motion, values, codes)
            elif motion != 1 and not axes:
                raise _SystemError(26)
            if motion in (2, 3):
                plane = next((int(c) for c in codes if c in (17, 18, 19)), self.plane)
                plane_axes, centers = {17: ('XY', 'IJ'), 18: ('ZX', 'KI'), 19: ('YZ', 'JK')}[plane]
                if not axes.intersection(plane_axes):
                    raise _SystemError(32)
                if 'R' not in values and not set(values).intersection(centers):
                    raise _SystemError(35)
        if 61 in mcodes:  # grblHAL gcode.c [5. Select tool]
            if 'Q' not in values:
                raise _SystemError(28)
            if not values['Q'].is_integer():
                raise _SystemError(23)
            if values['Q'] > 2147483647:
                raise _SystemError(38)
        unused = set(values) - set('FNXYZ' if jog else 'FNSTXYZ')
        if 61 in mcodes:
            unused.discard('Q')
        if 4 in codes or nonmodal == 10 or any(c in (48, 49, 50, 51, 53, 62, 63, 64, 65) for c in mcodes):
            unused.discard('P')
        if canned:
            unused -= set('RL' + ('Q' if motion in (73, 83) else 'P' if motion in (82, 86, 89) else ''))
        if nonmodal == 10:
            unused.discard('L')
        if moves and motion in (2, 3):
            unused -= set('R' if 'R' in values else 'IJK')
        if unused:
            raise _SystemError(36)  # STATUS_GCODE_UNUSED_WORDS
        if jog and (mcodes or any(c not in (20, 21, 90, 91, 53) for c in codes)):
            raise _SystemError(16)  # STATUS_INVALID_JOG_COMMAND
        if jog and not axes:
            # gcode.c (both): no axis word leaves gc_block.values.xyz at the 0 of memset, a machine position
            values.update(X=0.0, Y=0.0, Z=0.0)
            axes, codes = set('XYZ'), codes + [53]
        changes = 6 in mcodes and not self.check_mode and self.settings[341] != 4 and (
            int(values.get('T', self.selected_tool)) != self._loaded_tool)
        if changes and axes:
            raise ValueError('Tool change and motion must be separate blocks')
        if self.pending_tool_change is not None and not jog and moves:
            raise _SystemError(40)  # grblHAL gcode.c: motions (except jogging) not allowed in a tool change
        old_modes = (self.scale, self.absolute, self.motion, self.feed, self.inverse_time)
        if 20 in codes:
            self.scale = 25.4
        if 21 in codes:
            self.scale = 1.0
        if 90 in codes:
            self.absolute = True
        if 91 in codes:
            self.absolute = False
        for code in codes:
            if code in (17, 18, 19):
                self.plane = int(code)
            if code in (93, 94) and self.inverse_time != (code == 93):
                self.inverse_time = code == 93
                self.feed = 0
            if code in _WCS:
                self.wcs = _WCS.index(code)
            if code in (98, 99):
                self.retract_mode = int(code)
        if not canned and (moves or motion == 80):
            self.retract_mode = 98  # grblHAL gcode.c: CCRetractMode_Previous
        for code in mcodes:
            if code in (48, 49, 50, 51, 53):
                self._override_control(int(code), values.get('P', 1) != 0)
        special = 10 in codes or 92 in codes
        if jog:
            self.inverse_time = False
        if self.inverse_time and 'F' not in values:
            self.feed = 0
        if 'F' in values:
            # gnea gcode.c, the F of the block that goes from G93 to G94: the inch factor is not applied
            raw = self.inverse_time or (old_modes[4] and not jog and not self.grblhal)
            self.feed = values['F'] * (1 if raw else self.scale)
            if not math.isfinite(self.feed):
                raise ValueError('Invalid feed')
        if self._laser() and not jog and not self.check_mode:
            self._laser_sync(motion, bool(axes) and nonmodal is None and tlo is None, values, mcodes)
        self.motion = motion
        self._line_number = int(values.get('N', 0))
        home = next((int(c) for c in codes if c in (28, 30)), None)
        for c in codes:
            if c in (28.1, 30.1):
                self.home_positions[int(c)] = self.position
        if 49 in codes:
            self._tlo_mode = False
        if 49 in codes and not moves:
            self.tlo = 0.0
        if 43.1 in codes or (49 in codes and not moves):
            if 43.1 in codes:
                self.tlo, self._tlo_mode = values['Z'] * self.scale, True
            self._instant()
        elif special:
            if 10 in codes:
                number = int(values.get('P', 0))
                target = self.offsets[number - 1 if number else self.wcs]
            else:
                target = self.g92
            for i, axis in enumerate('XYZ'):
                if axis in values:
                    value = values[axis] * self.scale
                    if 92 in codes:
                        value = self.position[i] - self.offsets[self.wcs][i] - (self.tlo if i == 2 else 0) - value
                    elif int(values['L']) == 20:
                        value = self.position[i] - self.g92[i] - (self.tlo if i == 2 else 0) - value
                    target[i] = value
            self._instant()
        else:
            self._jogging = jog
            self._times = None
            # Delegate geometry/timing to VirtualGrbl; coordinates stay machine mm.
            transformed = values.copy()
            if 'F' in transformed and not self.inverse_time:
                transformed['F'] = self.feed / self.scale   # _plan_motion applies the scale again
            if self.absolute and 53 not in codes:
                for i, axis in enumerate('XYZ'):
                    if axis in values:
                        transformed[axis] += self.wco[i] / self.scale
            distance_mode = self.absolute
            if 53 in codes:
                self.absolute = True
            if home:
                self._plan_home(home, transformed)
            elif canned:
                self._plan_canned(motion, transformed, int(values.get('L', 1)))
            else:
                self._plan_motion(transformed, dwell=4 in codes and not moves, checking=self.check_mode)
                if not self.probing and axes:
                    try:
                        self._check_active()
                    except _SoftLimit:
                        if jog:
                            raise _SystemError(15) from None  # STATUS_TRAVEL_EXCEEDED
                        if self.check_mode or not self._limit_arc():
                            raise
            self.absolute = distance_mode
            if not canned:
                self._dwelling = 4 in codes and not moves
                self._active_rapid = motion == 0 or home is not None
            if not self.probing and not self._dwelling and not jog and not canned:
                factor = self._factors()[self._active_rapid]
                self.active[2] *= self._override_ratio(self._times, self._active_rapid, 100, factor)
                for leg in self._legs:
                    leg[0][2] *= 100 / factor
            if 4 in codes and moves:
                # the dwell comes first, then the move of the same block
                probing, self.probing = self.probing, False

                def probe():
                    self.probing = True
                self._legs.appendleft((self.active, False, self._active_rapid, probe if probing else None))
                self.active = [self.position, self.position, values['P'], 0.0, None]
                self._dwelling = True
            if jog:
                self.scale, self.absolute, self.motion, self.feed, self.inverse_time = old_modes
                self._jogging = True
            if self.check_mode:
                self._check_position = self._legs[-1][0][1] if self._legs else self.active[1]
                self._legs.clear()
                self.active = [self.position, self.position, 0, 0, None]
                self.probing = self._dwelling = False
        if 92.1 in codes:
            self.g92 = [0.0] * 3  # after the target: gnea computes it with the old offset
        if 49 in codes:
            self.tlo = 0.0  # grblHAL gc_get_block_offset: the target has the old offset
        if moves and axes and not jog and not self.check_mode:
            for port, value in self._synced_outputs:
                self.outputs[port] = value
            self._synced_outputs = []
        if 'S' in values:
            self.rpm = values['S']
        if not jog and ('T' in values or not self.grblhal):
            # v1.1h gc_execute_line copies the zero-initialized block T even when omitted.
            self.selected_tool = int(values.get('T', 0))
        if 61 in mcodes:
            self.selected_tool = int(values['Q'])
        if self.grblhal and not self.check_mode and (61 in mcodes or self.settings[341] == 4):
            self._loaded_tool = self.selected_tool  # M61, or a tool change mode without M6: the tool is set at once
        for code in mcodes:
            if code in (3, 4, 5):
                self.spindle = int(code)
            elif code in (7, 8):
                self.coolant.add(int(code))
            elif code == 9:
                self.coolant.clear()
            elif code == 1 and not (self.grblhal and self.optional_stop):
                continue  # GRBL ignores M1; grblHAL pauses only with optional stop on.
            elif code in (0, 1, 6):
                if self.check_mode:
                    continue
                if code == 6:
                    self._tool_change()
                else:
                    self._at_end = self._pause_now
            elif code in (64, 65):
                self.outputs[int(values['P'])] = code == 64
            elif code in (62, 63):
                # add_output_command(): it goes with the next planned motion, also one of this block
                if moves and axes and not self.check_mode:
                    self.outputs[int(values['P'])] = code == 62
                else:
                    self._synced_outputs.append((int(values['P']), code == 62))
            elif code in (2, 30):
                self._at_end = self._program_end

    def _parse_canned(self, motion, values, codes):
        """grblHAL gcode.c, the checks of a drill cycle in their order; the sticky words go to self.canned."""
        plane = next((int(c) for c in codes if c in (17, 18, 19)), self.plane)
        linear = {17: 2, 18: 1, 19: 0}[plane]
        scale = 25.4 if 20 in codes else 1.0 if 21 in codes else self.scale
        incremental = 91 in codes or (not self.absolute and 90 not in codes)
        change = motion != self.motion
        axes = set(values).intersection('XYZ')
        canned = dict(self.canned)
        if change:
            if self.inverse_time:
                raise _SystemError(3)
            if 'R' not in values or 'XYZ'[linear] not in values:
                raise _SystemError(28)
            canned = {'dwell': 0.0, 'steps': [0.0] * 3}
        if not axes:
            raise ValueError('A drill cycle needs an axis word')
        if values.get('L', 1) <= 0:
            raise _SystemError(19)  # Status_NonPositiveValue
        wcs = next((_WCS.index(c) for c in codes if c in _WCS), self.wcs)
        offsets = [a + b + (self.tlo if i == 2 else 0)
                   for i, (a, b) in enumerate(zip(self.offsets[wcs], self.g92))]
        if 'R' in values:
            canned['retract'] = values['R'] * scale + (self.position[linear] if incremental else offsets[linear])
        for i, axis in enumerate('XYZ'):
            if axis not in values:
                continue
            value = values[axis] * scale
            if i == linear:
                canned['bottom'] = value + (canned['retract'] if incremental else offsets[i])
            else:
                canned['steps'] = list(canned['steps'])
                canned['steps'][i] = value if incremental else value + offsets[i] - self.position[i]
        if canned['retract'] < canned['bottom']:
            raise _SystemError(54)  # Status_GcodeInvalidRetractPosition
        if motion in (82, 86, 89):
            if 'P' in values:
                canned['dwell'] = values['P']
            elif change:
                raise _SystemError(28)
        if motion in (73, 83):
            if 'Q' in values:
                if values['Q'] <= 0:
                    raise _SystemError(4)
                canned['delta'] = values['Q'] * scale
            elif change:
                raise _SystemError(28)
        else:
            canned['delta'] = canned['retract'] - canned['bottom']
        canned['linear'] = linear
        self.canned = canned

    def _plan_canned(self, motion, values, repeats):
        """grblHAL motion_control.c mc_canned_drill, move by move."""
        if repeats > 1000:
            raise ValueError('Too many repeats for the virtual controller')
        canned = self.canned
        linear, retract, bottom = canned['linear'], canned['retract'], canned['bottom']
        delta = canned['delta'] or 1e-6
        place = list(self.position)
        legs = []

        def move(end, rapid):
            start, end = tuple(place), tuple(end)
            place[:] = end
            if rapid:
                seconds = max(abs(b - a) * 60 / self.settings[110 + i]
                              for i, (a, b) in enumerate(zip(start, end))) * 100 / self._factors()[1]
            else:
                seconds = math.dist(start, end) * 60 / self.feed * 100 / self._factors()[0]
            self._check_travel(end)
            legs.append(([start, end, seconds, 0.0, None], False, rapid, None))

        def at(height):
            end = list(place)
            end[linear] = height
            return end

        stopped = []  # G86: the state at the stop, after the M3 / M4 of the same block acted

        def spindle_off():
            stopped.append(self.spindle)
            self.spindle = 5

        def spindle_back():
            self.spindle = stopped.pop()
        if place[linear] < retract:
            move(at(retract), True)
        level = place[linear]
        back = retract if self.retract_mode == 99 else level
        end = [values[a] * self.scale + (0 if self.absolute else place[i]) if a in values else place[i]
               for i, a in enumerate('XYZ')]
        end[linear] = level
        move(end, True)
        for n in range(repeats):
            if place[linear] > retract:
                move(at(retract), True)
            depth = place[linear]
            while depth > bottom:
                if len(legs) > 20000:
                    raise ValueError('Too many moves for the virtual controller')
                depth = max(bottom, depth - delta)
                move(at(depth), False)
                if canned['dwell'] > 0:
                    here = tuple(place)
                    legs.append(([here, here, canned['dwell'], 0.0, None], True, False, None))
                up = depth + self.settings[28] if motion == 73 and depth != bottom else back
                move(at(up), motion not in (85, 89))
                if motion == 86:  # the spindle stops for the retract
                    legs[-1] = legs[-1][:3] + (spindle_off,)
                    here = tuple(place)
                    legs.append(([here, here, 0.0, 0.0, None], True, False, spindle_back))
            if n < repeats - 1 and not self.absolute:
                move([a + (b if i != linear else 0) for i, (a, b) in enumerate(zip(place, canned['steps']))], True)
        self.probing = False
        self._legs.extend(legs)
        self._next_leg()

    def _laser_sync(self, motion, moving, values, mcodes):
        """gnea gcode.c, laser mode: the power of the block (0 outside G1 G2 G3) and the spindle syncs [4] and [7]."""
        cutting = motion in (1, 2, 3)
        power = values.get('S', self.rpm)
        spindle = next((int(c) for c in mcodes if c in (3, 4, 5)), self.spindle)
        forced = self.spindle == 3 and not moving and cutting != (self.motion in (1, 2, 3))
        if moving or spindle != self.spindle or power != self.rpm or forced:
            self._laser_power = power if cutting else 0.0
        self._laser_dynamic = spindle == 4

    def _pause_now(self):
        self.paused = True
        self._spindle_stopped = self._spindle_stopped or self._laser()
        return False

    def _program_end(self):
        if self.inverse_time:
            self.feed = 0
        self.motion, self.wcs, self.plane = 1, 0, 17
        self.absolute, self.inverse_time = True, False
        self.feed_override = self.rapid_override = self.spindle_override = 100
        self.disabled -= {'feed', 'spindle'}
        self.spindle = 5
        self.coolant.clear()
        self._emit('[MSG:Pgm End]')
        return False

    def _tool_change(self):
        """M6 of grblHAL by $341: 0 waits in the Tool state, 1 retracts for a manual touch off ($TPW), 2 does it at
        G59.3, 3 probes at G59.3 on Resume, 4 ignores it."""
        mode, tool = int(self.settings[341]), self.selected_tool
        if mode == 4 or tool == self._loaded_tool:  # gcode.c: the tool in the spindle is not changed
            self._loaded_tool = tool
            return

        def wait():
            self.pending_tool_change = self._loaded_tool = tool
            self._tool_acknowledged = self._tool_measured = False
            self._emit(f'[MSG:Confirm virtual tool {tool}]')
            self.paused = True
            return False
        if mode in (1, 2, 3):
            if not ({2} if mode == 1 else {0, 1, 2}) <= self.homed:
                raise _SystemError(46)  # tool_change.c: Status_HomingRequired
            self._tool_return = (self.position, self.spindle, set(self.coolant), self.wco[2])
            self.spindle = 5
            self.coolant.clear()
            home = self._home_position(2)
            moves = [(self.position[:2] + (home,), 0)]
            if mode == 2:  # tool_change.c go_toolsetter
                x, y, z = self.offsets[8]
                moves += [((x, y, home), 0), ((x, y, z), 0)]
            self._queue_moves(moves)
        self._at_end = wait

    def _parse(self, text):
        """The words of a block: (values, G codes, M codes); the error numbers of gnea gcode.c, word by word."""
        compact = ''.join(text.split())
        values, codes, mcodes, groups, pos = {}, [], [], set(), 0
        axis_command = False
        while pos < len(compact):
            if not 'A' <= compact[pos] <= 'Z':
                raise _SystemError(1)  # STATUS_EXPECTED_COMMAND_LETTER
            match = _WORD.match(compact, pos)
            if match is None or not math.isfinite(float(match[2])):
                raise _SystemError(2)  # STATUS_BAD_NUMBER_FORMAT
            letter, value, pos = match[1], float(match[2]), match.end()
            if letter in 'GM':
                value = round(value, 2)
                known = ((_HAL_G_GROUPS if letter == 'G' else _HAL_M_GROUPS) if self.grblhal else
                         _G_GROUPS if letter == 'G' else _M_GROUPS)
                if letter == 'M' and not self.grblhal and value == 6:
                    raise _SystemError(20)
                if value not in known:
                    # a fraction on a word that has none: STATUS_GCODE_COMMAND_VALUE_NOT_INTEGER
                    whole = int(value)
                    raise _SystemError(23 if whole != value and whole in known and (
                        letter == 'M' or whole not in (10, 28, 30, 92, 90, 91, 49, 61) + ((59,) if self.grblhal else ())) else 20)
                if letter == 'G' and value in _MOTIONS + _CANNED + (10, 28, 30, 92, 43.1, 49) and not (
                        value == 49 and self.grblhal):
                    if axis_command:
                        raise _SystemError(24)  # STATUS_GCODE_AXIS_COMMAND_CONFLICT
                    axis_command = True
                if known[value] in groups and not (self.grblhal and known[value] == 'M8'):
                    raise _SystemError(21)  # STATUS_GCODE_MODAL_GROUP_VIOLATION
                groups.add(known[value])
                (codes if letter == 'G' else mcodes).append(value)
                continue
            if letter not in 'FIJKLNPRSTXYZ' and not (letter == 'Q' and self.grblhal):
                raise _SystemError(20)
            if letter == 'T' and not self.grblhal and value > 255:
                raise _SystemError(38)  # gnea gcode.c: if (value > MAX_TOOL_NUMBER)
            if letter == 'T' and self.grblhal and value >= 0:
                if not value.is_integer():
                    raise _SystemError(23)
                if value > 2147483647:
                    raise _SystemError(38)
            if letter in values:
                raise _SystemError(25)  # STATUS_GCODE_WORD_REPEATED
            if letter in 'FNPST' and value < 0:
                raise _SystemError(4)  # STATUS_NEGATIVE_VALUE
            values[letter] = value
        return values, codes, mcodes


class MemoryEcutBoard:
    """Clocked RAM board for EcutAPI. Counts are consumed, not machine physics.

    Only the project's verified configuration/output/count/motion record forms
    are accepted. Sensor cycles intentionally fail, rather than invent contacts.
    """

    # Capture 37: 15.9786 free units/record; at X=318 of 400 the RX FIFO
    # was already empty. Model that lead, not a measured firmware buffer size.
    _FIFO_BYTES = 12000
    _LOOKAHEAD = 82

    def __init__(self, *, clock=time.monotonic):
        from collections import deque
        from threading import Lock
        self._lock = Lock()
        self._clock = clock
        self._tick = int(clock() * 1000)
        self._pending = deque()
        self._staged = 0  # Leading records already released from the RX FIFO.
        self._busy = False
        self._motion_id = 0
        self.is_open = False
        self.positions = [0] * 6
        self.outputs = 0
        self.inputs = 0  # Untouched bench input word; no simulated contacts.
        self.configured = False
        self.vid = self.pid = 0

    def open(self):
        self.is_open = True

    def close(self):
        with self._lock:
            self._advance()
            self._clear_motion()
            self.is_open = self.configured = False

    def _clear_motion(self):
        self._pending.clear()
        self._staged = 0
        self._busy = False

    def _advance(self):
        tick = int(self._clock() * 1000)
        elapsed = tick - self._tick
        if elapsed <= 0:
            return
        self._tick = tick
        pending = len(self._pending)
        for _ in range(min(elapsed, pending)):
            record = self._pending.popleft()
            self._motion_id = int.from_bytes(record[1:4], 'big')
            for axis, delta in enumerate(struct.unpack_from('>6h', record, 4)):
                self.positions[axis] += delta
        self._staged = min(len(self._pending), self._LOOKAHEAD)
        # Preserve the endpoint-before-idle order of capture 44 for one model tick.
        self._busy = elapsed <= pending

    def _fifo_free(self):
        return self._FIFO_BYTES - 16 * (len(self._pending) - self._staged)

    def set_inputs(self, word):
        """Test hook: the raw 16-bit input word (pin levels) of the next status reports."""
        with self._lock:
            self.inputs = int(word) & 0xffff

    def poll(self):
        from appPlugins.Common.ecut.ecut_protocol import EcutRxFrame
        with self._lock:
            if not self.is_open:
                return None
            self._advance()
            status = int(self.configured) | (0x80 if self._busy else 0)
            return EcutRxFrame(1, tuple(self.positions), self._motion_id, self.outputs, self.inputs,
                               status, 0, self._fifo_free(), 0, (), 0, True)

    def cmd(self, opcode, params=b''):
        with self._lock:
            self._advance()
            self._command(opcode, params)

    def _command(self, opcode, params):
        from appPlugins.Common.ecut.ecut_protocol import Cmd, EcutError, MAX_TX_PARAMS_SIZE
        if not self.is_open:
            raise EcutError('Memory E-Cut board is closed')
        opcode = int(opcode)
        sizes: dict[int, tuple[int, ...]] = {Cmd.SET_POSITION: (34, MAX_TX_PARAMS_SIZE), Cmd.SET_OUTPUTS: (12,),
                 Cmd.JOG_OFF: (34,), Cmd.STOP: (0,), Cmd.END_STREAM: (0,)}
        if len(params) not in sizes.get(opcode, (MAX_TX_PARAMS_SIZE,)):
            raise EcutError(f'Invalid memory E-Cut parameter size for opcode 0x{opcode:02x}')
        if opcode in (Cmd.CONFIG, Cmd.MODE):
            tag = 2 if opcode == Cmd.CONFIG else 4
            if struct.unpack_from('>H', params, 32)[0] != tag:
                raise EcutError('Unsupported memory E-Cut configuration mode')
        if opcode == Cmd.SPINDLE and struct.unpack_from('>I', params)[0] != 1:
            raise EcutError('Only the PWM spindle packet is modeled')
        if opcode == Cmd.SET_POSITION:
            mask, = struct.unpack_from('>H', params, 32)
            for axis, value in enumerate(struct.unpack_from('>6i', params, 4)):
                if mask & (1 << axis):
                    self.positions[axis] = value
        elif opcode == Cmd.SET_OUTPUTS:
            _, mask, value = struct.unpack_from('>III', params)
            # af_mask_behavior.json: a partial mask replaces the whole output word of the board
            self.outputs = value & 0xffff
        elif opcode in (Cmd.CONFIG, Cmd.MPG_CONFIG, Cmd.AXIS_CONFIG, Cmd.IO_CONFIG,
                        Cmd.PIN_CONFIG, Cmd.MODE, Cmd.MOTION_LIMITS, Cmd.SOFT_LIMITS):
            if opcode == Cmd.MODE:
                self.configured = True
        elif opcode == Cmd.STOP:
            self._clear_motion()  # Preserve measured counts; AF controls outputs independently.
        elif opcode in (Cmd.END_STREAM, Cmd.JOG_OFF, Cmd.SPINDLE):
            pass
        else:
            raise EcutError(f'Memory E-Cut board does not model opcode 0x{opcode:02x} '
                            '(sensor cycles and firmware extensions are unsupported)')

    def send_motion(self, records):
        from appPlugins.Common.ecut.ecut_protocol import EcutError, build_motion_packet
        try:
            build_motion_packet(records)  # Validate the whole packet before accepting any records.
        except ValueError as error:
            raise EcutError(str(error)) from error
        with self._lock:
            if not self.is_open or not self.configured:
                raise EcutError('Memory E-Cut board is not initialized')
            self._advance()
            if len(records) * 16 > self._fifo_free():
                raise EcutError('Memory E-Cut receive FIFO is full')
            self._pending.extend(bytes(record) for record in records)
            self._busy = True


def create_virtual_port(backend_id, *, clock=time.monotonic, init_timeout=5.0):
    """Return a fresh open memory-only Sender port; unknown IDs raise ValueError.

    No physical profile, path, API or transport is accepted. This makes accidental
    device injection/fallback impossible at this boundary. E-Cut settings and
    configuration exist only in this port's API/engine and die when it is closed.
    ``clock`` drives the RAM E-Cut board in seconds (one record per millisecond).
    ``init_timeout`` is the longest wait, in seconds, for the E-Cut worker to initialize the board.
    """
    if backend_id not in VIRTUAL_BACKENDS:
        raise ValueError('Unknown virtual controller: %s' % backend_id)
    if backend_id != 'virtual_ecut':
        return VirtualGrblPort(grblhal=backend_id == 'virtual_grblhal', clock=clock)

    from appPlugins.Common.ecut.ecut_controller import EcutAPI
    from appPlugins.Common.ecut.ecut_config import SpindleControl
    from appPlugins.Common.ecut.ecut_gcode_engine import EcutGcodeEngine, GcodeError
    from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort

    class MemoryAPI(EcutAPI):
        def connect(self):
            if not isinstance(self._usb, MemoryEcutBoard):
                raise ValueError('Virtual E-Cut requires its memory board')
            return super().connect()

        def load_config(self, path):
            raise ValueError('Virtual E-Cut configuration is memory-only')

        def save_config(self, path):
            raise ValueError('Virtual E-Cut configuration is memory-only')

    class MemoryEngine(EcutGcodeEngine):
        def _plan(self, text, jog=False):
            if any(letter == 'G' and value in (31, 38.2) for letter, value in self._words(text)):
                raise GcodeError(20, 'Sensor probing is not modeled by the memory board')
            return super()._plan(text, jog)

        def _system(self, text):
            if text in ('$I', '$I+'):
                return ['[VER:1.1h:FlatCAM virtual E-Cut host model]', '[OPT:V,1,128]',
                        '[AXS:4:XYZA]' if self._axis_count() == 4 else '[AXS:3:XYZ]', '[NEWOPT:NOPROBE]',
                        '[MSG:Memory board; no USB, sensor cycles or firmware timing]', 'ok']
            if text.startswith('$H'):
                raise GcodeError(20, 'Sensor homing is not modeled. Open E-Cut settings and click Reference all')
            return super()._system(text)

    class MemoryPort(EcutSenderPort):
        BANNER = "E-Cut host adapter 1.0 [virtual memory controller]"
        virtual_backend_id = 'virtual_ecut'

        def set_virtual_inputs(self, word):
            """Test hook: set the raw input word of the memory board (no UI)."""
            self._api._usb.set_inputs(word)

    api = MemoryAPI()
    # EcutAPI constructs an unopened USB wrapper. Replace it before any connect.
    api._usb = MemoryEcutBoard(clock=clock)
    for axis in range(6):
        api.configure_axis(axis, enabled=axis < 3)
    api.configure_spindle(SpindleControl.PWM, rpm_max=24000)
    api.configure_output('SPINDLE_CW', pin=0)
    api.configure_output('SPINDLE_CCW', pin=1)
    api.configure_output('FLOOD', pin=2)
    api.configure_output('MIST', pin=3)
    deadline = time.monotonic() + init_timeout
    MemoryPort.INIT_TIMEOUT = init_timeout
    MemoryPort.JOIN_TIMEOUT = init_timeout / 2  # the close of a stuck worker
    port = MemoryPort(api=api, engine=MemoryEngine(api, settings_path=None), settings_path=None)
    while port.get_io_state()['busy'] and time.monotonic() < deadline:
        time.sleep(.005)  # the worker initializes the board: a first command would meet "E-Cut is busy"
    if port.get_io_state()['busy']:
        message = 'The virtual E-Cut board did not initialize within %g s' % init_timeout
        try:
            port.close()  # a stuck worker: a clear error at connect, not a port that answers "busy" forever
        except Exception as error:
            raise RuntimeError(message) from error
        raise RuntimeError(message)
    port.JOIN_TIMEOUT = EcutSenderPort.JOIN_TIMEOUT
    return port
