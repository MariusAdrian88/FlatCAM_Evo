# ##########################################################
# FlatCAM Evo: E-Cut USB Motion Controller API             #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     10/19/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################
"""
Public API for E-Cut USB motion controller.

Usage:
    from appPlugins.Common.ecut import EcutAPI

    api = EcutAPI()
    api.load_config('my_machine.json')
    api.connect()
    api.push_config()  # initialize RAM and preserve measured position
    api.run_gcode(['G0 X10 Y10', 'G1 X20 F500'])
    api.disconnect()

ponytail: no Mach3 dependency. FlatCAM's GCode is the planner.
"""
from __future__ import annotations

import logging
import math
import re
import struct
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Optional, Callable, Sequence

from .ecut_protocol import (
    EcutUsb, EcutUsbError, EcutError, Cmd, encode_motion_record, EcutRxFrame,
    MAX_MOTION_RECORDS_PER_PACKET, REPORT_SIZE,
    build_tx_packet, build_axis_config_packet, build_pin_config_packet, build_input_config_packet,
    build_motion_limits_packet, build_target_packet, build_soft_limits_packet, build_spindle_pwm_packet,
)
from .ecut_config import (PLANNER_TUNING_FIELDS, check_planner_tuning, 
    EcutBoardConfig, AxisDirection, SignalPolarity, SpindleControl, InputSignal, ProbeMode,
)

from .ecut_planner import (BacklashState, LinearMove, apply_backlash, backlash_active, backlash_axis_active,
                           backlash_reversal, plan_path_segments, iter_jog_segments, _PathSegments, _StoppedPathSegments)

log = logging.getLogger(__name__)

INT16_MAX = 32767


class EcutRefused(EcutError):
    """An operator control that is not allowed now. Nothing is changed and no fault follows."""
    code = 20


class EcutInterlocked(EcutError):
    """The board is initialized and stopped, but an active limit or E-stop input holds it in alarm."""


class State(Enum):
    DISCONNECTED = 0
    IDLE = 1
    RUNNING = 2
    PAUSED = 3
    ESTOP = 4
    ERROR = 5


_HOMING_PROBING_MSG = 'homing/probing completion is not verified'
_UNVERIFIED_NAMES = {'homing': 'Sensor homing', 'probing': 'Probing',
                     'backlash': 'Backlash compensation', 'mpg': 'MPG handwheel'}


@dataclass(frozen=True)
class _Modal:
    """G-code modal state: units (G20/G21), distance mode (G90/G91), motion mode (G0/G1), feed in mm/min."""
    units_mm: bool = True
    absolute: bool = True
    motion: Optional[str] = None
    feed_mm_min: Optional[float] = None
    angular_feed: Optional[float] = None   # the F number as written: degrees/min of a move without X, Y, Z
    spindle_rpm: float = 0.0
    selected_tool: Optional[int] = None


@dataclass(frozen=True)
class _SpindleAction:
    command: Optional[int]
    rpm: float


@dataclass(frozen=True)
class _DwellAction:
    seconds: float


@dataclass(frozen=True)
class _ToolSelectAction:
    tool: int


@dataclass(frozen=True)
class _ManualPauseAction:
    tool: Optional[int] = None


@dataclass(frozen=True)
class _MoveAction:
    rapid: bool
    absolute: bool
    words: dict          # axis index -> value in mm
    feed_mm_min: Optional[float]
    corner_deviation_mm: Optional[float] = None   # limit for the corner at the END of the move (LinearMove)
    angular_feed: Optional[float] = None   # F as written: the feed of a move without an X, Y, Z displacement
    reduced_rapid: bool = False   # see LinearMove


@dataclass(frozen=True)
class _PlannedPathAction:
    start_steps: tuple[int, ...]
    target_steps: tuple[int, ...]
    segments: Sequence[tuple[int, ...]]
    feed_mm_min: Optional[float]
    # backlash (directions, offsets) before and after the path; a run checks the start state
    backlash_start: tuple = ((0,) * 6, (0,) * 6)
    backlash_end: tuple = ((0,) * 6, (0,) * 6)
    # axes whose offset changes anywhere in the path (a reversal and its way back cancel at the end)
    backlash_changed: frozenset = frozenset()

@dataclass(frozen=True)
class _ProbeAction(_MoveAction):
    pass


class MotionLine(str):
    """G-code text of one move plus the limit for the corner at its end (``LinearMove.corner_deviation_mm``).

    ``run_gcode`` takes plain text lines; the host G-code engine sends this subclass for the moves of a
    G61/G64 program so the path control mode reaches the planner. Plain strings keep the junction setting.
    ``reduced_rapid``: the text is a G1 that stands for a rapid at a reduced rapid override.
    """
    corner_deviation_mm: Optional[float]
    reduced_rapid: bool

    def __new__(cls, text: str, corner_deviation_mm: Optional[float] = None, reduced_rapid: bool = False):
        line = super().__new__(cls, text)
        line.corner_deviation_mm = corner_deviation_mm
        line.reduced_rapid = reduced_rapid or (isinstance(text, MotionLine) and text.reduced_rapid)
        return line


_WORD_RE = re.compile(r'\s*([A-Z])\s*([-+]?(?:\d+\.?\d*|\.\d+))')
_AXIS_LETTERS = 'XYZABC'


def _reversal_events(segments, start_offsets) -> dict:
    """Per axis: (board count at the reversal, offset before, offset after) of each backlash reversal of a path."""
    events, previous = {}, list(start_offsets)
    for block in segments.blocks if isinstance(segments, (_PathSegments, _StoppedPathSegments)) else ():
        for axis, offset in enumerate(block.offsets):
            if offset != previous[axis]:
                events.setdefault(axis, []).append((block.start_steps[axis], previous[axis], offset))
                previous[axis] = offset
    return events


def _strip_comments(line: str) -> str:
    # the GRBL comment rule: `( )` goes first, then a `;` outside of it ends the line
    return re.sub(r'\([^)]*\)|;[\s\S]*', ' ', line).strip()


def _tokenize(line: str, lineno: int) -> list[tuple[str, str, float]]:
    """(letter, raw number text, value) for each word. Anything that is not a word is an error."""
    text = _strip_comments(line).upper()
    words = []
    pos = 0
    while pos < len(text):
        if text[pos:].strip() == '':
            break
        m = _WORD_RE.match(text, pos)
        if not m:
            raise EcutError(f'line {lineno}: cannot parse {text[pos:].strip()!r}')
        value = float(m.group(2))
        if not math.isfinite(value):
            raise EcutError(f'line {lineno}: invalid number in {m.group(0).strip()!r}')
        words.append((m.group(1), m.group(2), value))
        pos = m.end()
    return words


def _compile_line(line: str, lineno: int, modal: _Modal) -> tuple[_Modal, list]:
    """Validate one line against the modal state. Returns the new modal state and the actions to execute.

    Pure: sends nothing. Raises EcutError naming the line number and the offending word.
    """
    words = _tokenize(line, lineno)
    if not words:
        return modal, []

    def bad(letter, raw, why='unsupported'):
        return EcutError(f'line {lineno}: {why} word {letter}{raw}')

    units = dist = motion = None
    dwell = False
    feed_mode = False
    for (letter, raw, v) in words:
        if letter != 'G':
            continue
        code = f'{v:g}'
        if code in ('20', '21'):
            if units is not None:
                raise bad('G', raw, 'conflicting')
            units = (code == '21')
        elif code in ('90', '91'):
            if dist is not None:
                raise bad('G', raw, 'conflicting')
            dist = (code == '90')
        elif code in ('0', '1', '31', '38.2'):
            if motion is not None:
                raise bad('G', raw, 'conflicting')
            motion = 'G' + code
        elif code == '94':
            if feed_mode:
                raise bad('G', raw, 'duplicate')
            feed_mode = True
        elif code == '4':
            if dwell:
                raise bad('G', raw, 'duplicate')
            dwell = True
        elif code == '28':
            raise EcutError(f'line {lineno}: word G{raw}: {_HOMING_PROBING_MSG}')
        else:
            raise bad('G', raw)

    new = modal
    if units is not None:
        new = replace(new, units_mm=units)
    if dist is not None:
        new = replace(new, absolute=dist)
    if motion is not None:
        new = replace(new, motion=motion)

    scale = 1.0 if new.units_mm else 25.4
    axis_words: dict[int, float] = {}
    stop = False
    spindle = None
    speed = None
    duration = tool = manual = None
    for (letter, raw, v) in words:
        if letter == 'G':
            continue
        if letter in _AXIS_LETTERS:
            idx = _AXIS_LETTERS.index(letter)
            if idx in axis_words:
                raise bad(letter, raw, 'duplicate')
            axis_words[idx] = v * (scale if idx < 3 else 1)    # A B C are degrees: no inch scale
        elif letter == 'F':
            if v <= 0:
                raise bad(letter, raw, 'invalid')
            new = replace(new, feed_mm_min=v * scale, angular_feed=v)
        elif letter == 'P':
            if not dwell or duration is not None or v < 0:
                raise bad(letter, raw, 'invalid')
            duration = v
        elif letter == 'T':
            if tool is not None or not v.is_integer() or not 0 <= v <= 0x7fffffff:
                raise bad(letter, raw, 'invalid')
            tool = int(v)
            new = replace(new, selected_tool=tool)
        elif letter == 'M' and f'{v:g}' in ('0', '6'):
            if manual is not None:
                raise bad(letter, raw, 'conflicting')
            manual = int(v)
        elif letter == 'S':
            if speed is not None:
                raise bad(letter, raw, 'duplicate')
            if v < 0:
                raise bad(letter, raw, 'invalid')
            speed = v
            new = replace(new, spindle_rpm=v)
        elif letter == 'M' and f'{v:g}' in ('3', '4', '5'):
            if spindle is not None:
                raise bad(letter, raw, 'conflicting')
            spindle = int(v)
        elif letter == 'M' and f'{v:g}' in ('2', '30'):
            stop = True
        else:
            raise bad(letter, raw)

    if dwell and (duration is None or axis_words or motion is not None):
        raise EcutError(f'line {lineno}: G4 requires nonnegative P seconds and no axis/motion words')
    if manual is not None and (stop or dwell or spindle in (3, 4)):
        raise EcutError(f'line {lineno}: conflicting manual pause commands')
    if manual == 6 and (new.selected_tool is None or axis_words):
        raise EcutError(f'line {lineno}: M6 requires a selected T tool and no axis words')
    actions: list = []
    if tool is not None:
        actions.append(_ToolSelectAction(tool))
    if spindle is not None or speed is not None:
        actions.append(_SpindleAction(spindle, new.spindle_rpm))
    if axis_words:
        if new.motion is None:
            raise EcutError(f'line {lineno}: axis word without a motion mode (G0/G1)')
        if new.motion in ('G1', 'G31', 'G38.2') and not new.feed_mm_min:
            raise EcutError(f'line {lineno}: {new.motion} without a feed rate (F)')
        if new.motion in ('G31', 'G38.2'):
            if len(axis_words) != 1 or next(iter(axis_words)) >= 3:
                raise EcutError(f'line {lineno}: {new.motion} requires one XYZ axis')
            actions.append(_ProbeAction(False, new.absolute, axis_words, new.feed_mm_min))
        else:
            actions.append(_MoveAction(new.motion == 'G0', new.absolute, axis_words, new.feed_mm_min,
                                      angular_feed=new.angular_feed))
    if dwell:
        actions.append(_DwellAction(duration))
    if manual is not None:
        actions.append(_ManualPauseAction(new.selected_tool if manual == 6 else None))
    if stop:
        actions.append('stop')
    return new, actions


def compile_program(lines: list[str], modal: Optional[_Modal] = None, *, checkpoint: Optional[Callable[[], None]] = None) -> list:
    """Validate a whole program; returns the flat list of (line number, action). Sends nothing."""
    modal = modal or _Modal()
    actions: list = []
    for n, line in enumerate(lines, 1):
        if checkpoint is not None:
            checkpoint()
        modal, acts = _compile_line(line, n, modal)
        if isinstance(line, MotionLine):
            acts = [replace(a, corner_deviation_mm=line.corner_deviation_mm, reduced_rapid=line.reduced_rapid)
                    if type(a) is _MoveAction else a for a in acts]
        actions.extend((n, a) for a in acts)
    return actions


class _StepAccumulator:
    def __init__(self, config: EcutBoardConfig):
        self.config = config
        self.steps = [0] * 6

    def to_steps(self, pos_mm: list[Optional[float]]) -> list[int]:
        """Absolute target in steps. A None entry keeps the current step position of that axis."""
        result = []
        for i in range(6):
            ax = self.config.axes[i]
            if not ax.enabled or pos_mm[i] is None:
                result.append(self.steps[i])
                continue
            raw = pos_mm[i] * ax.steps_per_mm
            result.append(int(round(raw * self.config.interpolation_factor * int(ax.direction))))
        return result

    def total_deltas(self, target_mm: list[Optional[float]]) -> list[int]:
        """Step distance to the target; not limited to int16."""
        target_steps = self.to_steps(target_mm)
        if any(not (-0x80000000 <= value <= 0x7fffffff) for value in target_steps):
            raise EcutError('Target exceeds signed 32-bit board position range')
        return [target_steps[i] - self.steps[i] for i in range(6)]

    @staticmethod
    def split(total: list[int], fractions: list[float]) -> list[list[int]]:
        """Split a move into segments with the cumulative fractions of the distance (last one must be 1.0).

        Every axis gets the same fraction, the cumulative step count is rounded, so the segment deltas add up to
        exactly the total and a multi-axis move keeps its direction. Never clips.
        """
        segments = []
        prev = [0] * 6
        last = len(fractions) - 1
        for k, f in enumerate(fractions):
            cum = list(total) if k == last else [int(round(t * f)) for t in total]
            segments.append([cum[i] - prev[i] for i in range(6)])
            prev = cum
        return segments

    @classmethod
    def split_uniform(cls, total: list[int]) -> list[list[int]]:
        """Fewest equal segments so that every delta fits int16."""
        n = max(1, math.ceil(max(abs(t) for t in total) / INT16_MAX))
        while True:
            segments = cls.split(total, [(k + 1) / n for k in range(n)])
            if all(abs(v) <= INT16_MAX for seg in segments for v in seg):
                return segments
            n += 1

    def deltas(self, target_mm: list[Optional[float]]) -> list[int]:
        d = self.total_deltas(target_mm)
        if any(abs(v) > INT16_MAX for v in d):
            raise EcutError('Move does not fit one motion record, use split_uniform()')
        return d

    def advance(self, d: list[int]) -> None:
        for i in range(6):
            self.steps[i] += d[i]

    def reset(self) -> None:
        self.steps = [0] * 6

    def position_mm(self, offsets=None) -> list[float]:
        """Axis positions; ``offsets`` (backlash counts, board minus logical) gives the logical position."""
        offsets = offsets or (0,) * 6
        return [
            (self.steps[i] - offsets[i]) / (self.config.axes[i].steps_per_mm * self.config.interpolation_factor
                                            * int(self.config.axes[i].direction))
            if self.config.axes[i].enabled else 0.0
            for i in range(6)
        ]


# Native FUN_100129a0: input slots 0..31, independent of our UI/name ordering.
_INPUT_WIRE_NAMES = tuple(
    name for axis in 'XYZABC' for name in (axis + '_LIMIT_PLUS', axis + '_LIMIT_MINUS', axis + '_HOME')
) + ('INPUT_1', 'INPUT_2', 'INPUT_3', 'INPUT_4', 'PROBE', 'SPINDLE_INDEX',
     'LIMIT_OVERRIDE', 'ESTOP', 'THC_ON', 'THC_UP', 'THC_DOWN', 'DOOR', 'FEED_HOLD', 'CYCLE_START')


class _HoldableRecords:
    """1 ms records of a planned path. A hold slows the time along the same path.

    While held, the actual speed falls by the axis deceleration limit every record until it is 0.
    After release it rises by the acceleration limit until the planned speed. The emitted counts
    are rounded positions on the planned path, so their sum is exactly the path total.
    A feed override (rate_limit, 0.1 to 1.0) moves the goal speed to that share of the planned
    speed, inside the same deceleration (down) and acceleration (up) limits.
    Without a hold or override the planned records pass unchanged.
    """

    def __init__(self, segments, config: EcutBoardConfig, held: Callable[[], bool],
                 rate_limit: Callable[[], float] = lambda: 1.0):
        self._records = iter(segments)
        self._count = len(segments)
        self._held = held
        self._rate_limit = rate_limit
        self._scales = [abs(axis.steps_per_mm * config.interpolation_factor) for axis in config.axes]
        self._acceleration = [axis.acceleration_mm_s2 for axis in config.axes]
        self._deceleration = [axis.effective_deceleration_mm_s2 for axis in config.axes]
        self._index = 0  # path record that holds self._s
        # path counts at the start of record self._cum_base + k; read ahead from the planned records on demand
        self._cum = deque([(0,) * 6])
        self._cum_base = 0
        self._s = 0  # position on the path, in records; int until the first hold
        self._emitted = [0] * 6
        self._speed = None  # actual mm/s while the time is scaled
        self._windows = {}  # planned speed of the records around self._s
        self.stopped = False

    def _counts_at(self, index):
        """Path counts at the start of planned record ``index`` (reads the records up to it)."""
        index = min(index, self._count)
        while self._cum_base + len(self._cum) - 1 < index:
            record = next(self._records, None)
            last = self._cum[-1]
            self._cum.append(tuple(a + b for a, b in zip(last, record)) if record is not None else last)
        return self._cum[index - self._cum_base]

    def _seek(self, s):
        self._index = min(self._count, int(s))
        self._counts_at(self._index)
        while self._cum_base < self._index - 512:   # the history that the speed so far looks back on
            self._cum.popleft()
            self._cum_base += 1

    def _record(self):
        return tuple(b - a for a, b in zip(self._counts_at(self._index), self._counts_at(self._index + 1)))

    def _window(self, index):
        """Planned speed (mm/s) in the middle of record ``index`` and the axis distances (mm) that gave it.

        The speed is the path length over a window of the planned time line (1 ms per record) around the
        record, that grows until it holds enough counts: a single record is rounded to whole counts and says
        nothing at a slow feed. A window that is centered on the record gives the speed of a ramp at that record
        (a window that lies on one side gives the speed of its middle, which is off by half the window). At the
        start or end of the path the window shrinks to stay centered. With many counts in a record the window
        is short: a long one rounds off the knee of a ramp, and that error would add to a hold ramp.
        """
        found = self._windows.get(index)
        if found is not None:
            return found
        own = max(abs(b - a) for a, b in zip(self._counts_at(index), self._counts_at(index + 1)))
        width = 1 if own >= 500 else 16
        while True:
            half = width // 2
            edge = index - half < self._cum_base or index + 1 + half > self._count
            if edge:
                half = max(0, min(index - self._cum_base, self._count - 1 - index))
            first, last = index - half, min(self._count, index + 1 + half)
            counts = tuple(b - a for a, b in zip(self._counts_at(first), self._counts_at(last)))
            most = max(abs(c) for c in counts)
            # with 1000 counts the rounding is below 0.1 %
            if edge or width >= 512 or most >= 1000 or (width >= 16 and most >= 64):
                break
            width *= 2
        distances = [count / scale for count, scale in zip(counts, self._scales)]
        found = math.hypot(*distances) * 1000 / (last - first), distances
        if len(self._windows) > 32:
            self._windows.clear()
        self._windows[index] = found
        return found

    def _planned(self, index):
        return self._window(index)[0]

    def _speed_at(self, s):
        """Planned speed (mm/s) at path position ``s`` (records), linear between the middles of the records."""
        x = min(max(s - 0.5, 0.0), self._count - 1.0)
        index = int(x)
        speed = self._planned(index)
        if x > index:
            speed += (self._planned(index + 1) - speed) * (x - index)
        return speed

    def _warp(self, index, fraction):
        """Share of record ``index`` that is done at ``fraction`` of its time.

        Inside a ramp the speed changes during the record too. A linear share would give the speed 1 step for
        each record, and a hold or override would add that step to its own ramp. The point stays on the path.
        """
        if not 0 < fraction < 1:
            return fraction
        speed = self._planned(index)
        if not speed:
            return fraction
        # past the ends of the path the speed goes through 0
        before = self._planned(index - 1) if index else -speed
        after = self._planned(index + 1) if index + 1 < self._count else -speed
        change = max(-2.0, min(2.0, (after - before) / (2 * speed)))
        return fraction + change * fraction * (fraction - 1) / 2

    def _limit(self, limits, index):
        """The axis limit along the direction of record ``index`` (mm/s2); 0 without counts there."""
        distances = self._window(index)[1]
        length = math.hypot(*distances)
        return min((limit * length / abs(d) for limit, d in zip(limits, distances) if d), default=0.0)

    @property
    def done(self) -> bool:
        return self._s >= self._count

    @property
    def remaining(self) -> int:
        """Planned path records not yet taken (a hold stretches the time, not the path)."""
        return max(0, math.ceil(self._count - self._s))

    def take(self, count: int) -> list[tuple[int, ...]]:
        out = []
        while len(out) < count and not self.done:
            held = self._held()
            limit_rate = self._rate_limit()
            if not held and limit_rate == 1.0 and self._speed is None and type(self._s) is int:
                # no hold yet: the planned record, unchanged
                record = self._record()
                out.append(record)
                self._emitted = [a + b for a, b in zip(self._emitted, record)]
                self._s += 1
                self._seek(self._s)
                continue
            decel = self._limit(self._deceleration, self._index)
            accel = self._limit(self._acceleration, self._index)
            if self._speed is None:
                # the speed of the record emitted before
                self._speed = self._speed_at(self._s - 0.5) if self._s else 0.0
            # The limits hold for the speed on the machine, not for the time scale: the planned speed has a ramp
            # of its own. So find the rate whose part of the path has the target speed in its middle.
            planned = self._speed_at(self._s)
            rate = min(1.0, self._speed / planned) if planned else 0.0
            for _ in range(4):
                planned = self._speed_at(self._s + rate / 2)
                goal = 0.0 if held else planned * limit_rate
                if self._speed > goal:
                    target = max(goal, self._speed - decel * 0.001)
                else:
                    target = min(goal, self._speed + accel * 0.001)
                # a window without counts has no speed to ramp: the time line still advances by the override share
                empty = not planned or not decel
                rate = limit_rate if empty else max(0.0, min(1.0, target / planned))
            if held:
                if target <= 0 or empty:
                    self._speed, self.stopped = 0.0, True
                    break
            else:
                self.stopped = False
            s = min(float(self._count), self._s + rate)
            speed = rate * self._speed_at(self._s + rate / 2)
            self._seek(s)
            fraction = self._warp(self._index, s - self._index)
            position = [round(o + r * fraction) for o, r in zip(self._counts_at(self._index), self._record())]
            out.append(tuple(p - e for p, e in zip(position, self._emitted)))
            self._emitted, self._s = position, s
            self._speed = speed
            if not held and limit_rate == 1.0 and rate == 1.0 and s == int(s):
                self._s, self._speed = int(s), None  # back at the planned speed on a whole record
        return out


def encode_config(config: EcutBoardConfig) -> bytes:
    """Seven initialization reports, encoded from native FUN_100129a0 and its helpers."""
    config.validate()
    if config.mpg.enabled and not config.unverified.mpg:
        raise EcutError('MPG motion dispatch is not yet verified')
    if config.spindle.control == SpindleControl.STEP_DIR:
        raise EcutError('Step/direction spindle drive is not yet verified')
    signals = []
    for name in _INPUT_WIRE_NAMES:
        sig = config.inputs.get(name, InputSignal())
        if name == 'ESTOP' and config.safety.estop_input_enabled:
            if sig.enabled and (sig.pin != config.safety.estop_input_pin
                                or sig.polarity != config.safety.estop_polarity):
                raise EcutError('Conflicting emergency-stop input assignments')
            sig = InputSignal(True, config.safety.estop_input_pin, config.safety.estop_polarity, 0)
        if name == 'ESTOP' and sig.enabled and sig.pin >= 16:
            raise EcutError('The emergency-stop input requires continuous status; use I0-I15')
        signals.append((sig.enabled and sig.port == 1, sig.pin,
                        sig.polarity == SignalPolarity.ACTIVE_LOW))
    mpg = bytearray(63)
    # 9B: step/direction inversion flags at wire33 and selected MPG counter at35.
    flags = sum((int(ax.dir_active_low) << i) | (int(ax.step_active_low) << (8 + i))
                for i, ax in enumerate(config.axes))
    struct.pack_into('>H', mpg, 32, flags)
    struct.pack_into('>I', mpg, 34, config.mpg.port_select)
    for i, homing in enumerate(config.homing):
        value = int(homing.home_offset_mm * config.axes[i].steps_per_mm)
        struct.pack_into('>i', mpg, 38 + 4 * i, value)
    io = [(ax.step_pin, ax.dir_pin, ax.step_port, ax.dir_port,
           ax.step_active_low, ax.dir_active_low, ax.enabled) for ax in config.axes]
    io.append(tuple(config.spindle_axis_io))
    # Preserve the plugin's X-direction replication quirk in A2 until firmware
    # semantics for this word are independently established.
    axis_flags = 0x3f if config.axes[0].direction == AxisDirection.REVERSE else 0
    return b''.join((
        build_tx_packet(Cmd.CONFIG, bytes(32) + b'\x00\x02'),
        build_tx_packet(Cmd.SET_POSITION, bytes(32) + b'\x00\x3f'),
        build_tx_packet(Cmd.MPG_CONFIG, bytes(mpg)),
        build_axis_config_packet(tuple(int(ax.steps_per_mm) for ax in config.axes),
                                 config.spindle.delay_between_pulse_and_dir_us,
                                 config.interpolation_factor,
                                 tuple(int(ax.work_offset_mm * ax.steps_per_mm) for ax in config.axes)),
        build_input_config_packet(signals, axis_flags),
        build_pin_config_packet(config.step_functions, config.dir_functions, io),
        build_tx_packet(Cmd.MODE, bytes(32) + b'\x00\x04'),
    ))


def effective_inputs(config: EcutBoardConfig) -> list:
    """Inputs as the board reads them, with the same rules as encode_config.

    Each entry: name, pin, inverted (active low), readable, reason. The safety E-stop override applies.
    """
    names = list(config.inputs)
    if config.safety.estop_input_enabled and 'ESTOP' not in names:
        names.append('ESTOP')
    out = []
    for name in names:
        sig = config.inputs.get(name, InputSignal())
        if name == 'ESTOP' and config.safety.estop_input_enabled:
            sig = InputSignal(True, config.safety.estop_input_pin, config.safety.estop_polarity, 0)
        readable = bool(sig.enabled and sig.port == 1 and 0 <= sig.pin <= 15)
        out.append({'name': name, 'pin': sig.pin, 'inverted': sig.polarity == SignalPolarity.ACTIVE_LOW,
                    'readable': readable, 'reason': '' if readable else 'not readable (port/pin)'})
    return out


def effective_outputs(config: EcutBoardConfig) -> list:
    """Digital outputs the board can switch: 1 entry per pin (name, pin, inverted), names merged."""
    by_pin = {}
    for name, sig in config.outputs.items():
        if not sig.enabled or not 0 <= sig.pin <= 7 or name.startswith(('STEP_', 'DIR_', 'SPINDLE_PWM')):
            continue
        entry = by_pin.get(sig.pin)
        if entry is None:
            by_pin[sig.pin] = {'names': [name], 'pin': sig.pin, 'inverted': bool(sig.inverted)}
        else:
            entry['names'].append(name)
    return list(by_pin.values())


def decode_ecut_io(io_state: dict, inputs: list, outputs: list) -> dict:
    """name -> (True | False | None, reason) from EcutSenderPort.get_io_state()."""
    stale = not (io_state.get('fresh') and io_state.get('configured'))
    result = {}
    for entry in inputs:
        if not entry['readable']:
            result[entry['name']] = (None, entry['reason'])
        elif stale:
            result[entry['name']] = (None, 'no fresh state')
        else:
            high = bool(int(io_state['inputs']) & (1 << entry['pin']))
            result[entry['name']] = (high != entry['inverted'], '')
    for entry in outputs:
        for name in entry['names']:
            if stale:
                result[name] = (None, 'no fresh state')
            else:
                high = bool(int(io_state['outputs']) & (1 << entry['pin']))
                result[name] = (high != entry['inverted'], '')
    return result


class EcutAPI:
    """Public API for E-Cut USB motion controller.

    Lifecycle:
        1. Create:          api = EcutAPI()
        2. Configure:       api.load_config('machine.json')  or  api.configure(...)
        3. Connect:         api.connect()
        4. Operate:         api.push_config()  # initialize RAM and preserve measured position, api.run_gcode(...), api.jog(...), etc.
        5. Disconnect:      api.disconnect()
    """
    SILENCE_LIMIT_S = 3.0
    MIN_RECORD_S = .00099   # the board runs one record per ms; 1 % for the tolerance of the two clocks
    PROOF_WAIT_S = 0.5      # see _work_ran
    # a jog that leaves an active limit input: slow, and bounded while the switch stays active
    LIMIT_OFF_FEED_MM_MIN = 100.0
    LIMIT_OFF_MAX_MM = 5.0

    def __init__(self):
        self._config = EcutBoardConfig()
        self._usb = EcutUsb(self._config.vid, self._config.pid)
        self._state = State.DISCONNECTED
        self._acc = _StepAccumulator(self._config)
        self._traj_id = 0
        self._initialized = False
        self._initialized_config = None
        self._expected_outputs = 0
        self._logical_outputs = {}
        self._spindle_direction = None
        self._spindle_rpm = 0.0
        self._spindle_pwm_owned = False
        self._spindle_period_counts = 1000
        self._selected_tool = None
        self._current_tool = None
        self._pending_tool_change = None
        self._pause_reason = None
        self._pause_restore = None
        self._pause_started = None
        self._paused_seconds = 0.0
        self._stop_generation = 0
        self._dwell_service = None   # True: a stop is queued that the caller of the dwell cannot serve
        self._settle_pending = False   # the last path ended with a rapid: see rapid_settle_ms
        self._spindle_action_active = False
        self._spindle_waiting = False           # a program spindle word waits for the end of a hold
        self._operator_stopped_spindle = False  # M5 in that wait: the program word starts it again
        self._spindle_restart_at = 0.0
        self._limit_off = None                  # the limit input that a jog leaves now
        self._limit_jog = False                 # a limit jog runs, also after its input is released
        self._hold_spindle = None   # (direction, rpm) at the hold, when a manual command changed the spindle
        self._records = None        # the records of the present stream
        self._spindle_action_callback = None  # a prepared program adjusts its spindle actions here
        self._input_values = {}
        self._input_pending = {}
        self._expansion_inputs = None
        self._telemetry = {}
        self._homing_axis = None
        self._native_motion_active = False
        self._jog_active = False
        self._jog_cancel = threading.Event()
        self._homed_axes = set()
        # host backlash compensation: last direction per axis (1, -1, 0 unknown) and the offset in counts
        # (board minus logical); the offset lives and dies with the reference of its axis
        self._backlash_dir = [0] * 6
        self._backlash_offset = [0] * 6
        self._takeup_held = None   # continuation check of the backlash take-up of a continuous jog
        self._takeup_cut = False
        self._backlash_pending = set()   # axes whose offset changed in the path that is running
        self._backlash_events = {}   # axis -> [(board count of the reversal, old offset, new offset)] of that path
        self._backlash_reached = {}   # axis -> reversals that the board has reached
        self._backlash_last = {}   # axis -> board count of the last frame that was read
        self._last_probe_result = None
        self._fault_reason = None
        self._fault_alarm = 1
        self._last_rx: Optional[EcutRxFrame] = None
        self._running = False
        self._hold_requested = False   # operator feed hold, see pause()
        self._feed_override = 1.0
        self._rate_limit = 1.0  # live share of the planned speed (0.1 to 1.0) for the streamed records
        self._modal = _Modal(units_mm=self._config.units_mm)
        self._feed_mm_min: Optional[float] = None
        self._on_state_change: Optional[Callable[[State], None]] = None
        self._on_rx: Optional[Callable[[EcutRxFrame], None]] = None
        self._planning_checkpoint: Optional[Callable[[], None]] = None
        # decelerated stop (request_stop): set by the worker only
        self._streaming = False
        self._submitting = False   # records are in flight (also outside a program), until the drain ends
        self._stop_requested = False
        self._stop_deadline = 0.0
        self.stop_completed = False
        self._work: Optional[dict] = None   # the evidence that the board runs the present stream (_work_ran)
        self._reports_path = False          # this board showed the number of a path in its reports
        self._silent_since: Optional[float] = None
        self._silent_last = 0.0
        self._silent_polls = 0
        # host-side queue of the running program (see queue_state); written by the worker only
        self._queue_lock = threading.Lock()
        self._queue = self._empty_queue()

    # ------------------------------------------------------------------
    # Configuration API
    # ------------------------------------------------------------------

    @property
    def config(self) -> EcutBoardConfig:
        return self._config

    def load_config(self, path: str | Path) -> None:
        if self.connected:
            raise EcutError('disconnect() before loading another configuration')
        self._config = EcutBoardConfig.load(path)
        self._usb = EcutUsb(self._config.vid, self._config.pid)
        self._acc = _StepAccumulator(self._config)
        self._modal = _Modal(units_mm=self._config.units_mm)
        log.info('Config loaded from %s', path)

    def save_config(self, path: str | Path) -> None:
        self._config.save(path)

    def configure_axis(self, axis: int, *, steps_per_mm: Optional[float] = None,
                       direction: Optional[AxisDirection] = None,
                       enabled: Optional[bool] = None,
                       max_velocity: Optional[float] = None,
                       acceleration: Optional[float] = None,
                       deceleration: Optional[float] = None,
                       soft_limit_pos: Optional[float] = None,
                       soft_limit_neg: Optional[float] = None,
                       backlash: Optional[float] = None) -> None:
        if not (0 <= axis < 6):
            raise ValueError(f'Axis must be 0-5, got {axis}')
        # Zero clears an explicit braking override and follows acceleration.
        if deceleration is not None and (isinstance(deceleration, bool)
                or not isinstance(deceleration, (int, float))
                or not 0 <= deceleration <= sys.float_info.max):
            raise ValueError('Deceleration must be finite and nonnegative')
        ax = self._config.axes[axis]
        if steps_per_mm is not None:
            ax.steps_per_mm = steps_per_mm
        if direction is not None:
            ax.direction = direction
        if enabled is not None:
            ax.enabled = enabled
        if max_velocity is not None:
            ax.max_velocity_mm_s = max_velocity
        if acceleration is not None:
            ax.acceleration_mm_s2 = acceleration
        if deceleration is not None:
            ax.deceleration_mm_s2 = None if deceleration == 0 else deceleration
        if soft_limit_pos is not None:
            ax.soft_limit_positive_mm = soft_limit_pos
        if soft_limit_neg is not None:
            ax.soft_limit_negative_mm = soft_limit_neg
        if backlash is not None:
            ax.backlash_mm = backlash

    def configure_input(self, signal_name: str, *, enabled: bool = True,
                        pin: int = 0, polarity: SignalPolarity = SignalPolarity.ACTIVE_LOW,
                        debounce_ms: int = 20) -> None:
        if type(pin) is not int or not 0 <= pin < 32 or type(debounce_ms) is not int or debounce_ms < 0:
            raise ValueError('Input pin must be 0..31 and debounce must be nonnegative')
        if signal_name not in self._config.inputs:
            raise ValueError(f'Unknown input signal: {signal_name}')
        sig = self._config.inputs[signal_name]
        sig.enabled = enabled
        sig.pin = pin
        sig.polarity = polarity
        sig.debounce_ms = debounce_ms

    def configure_output(self, signal_name: str, *, enabled: bool = True,
                         pin: int = 0, inverted: bool = False) -> None:
        if type(pin) is not int or not 0 <= pin < 16:
            raise ValueError('Output pin must be 0..15')
        if signal_name not in self._config.outputs:
            raise ValueError(f'Unknown output signal: {signal_name}')
        out = self._config.outputs[signal_name]
        out.enabled = enabled
        out.pin = pin
        out.inverted = inverted

    def configure_homing(self, axis: int, *, enabled: bool = True,
                         direction: AxisDirection = AxisDirection.FORWARD,
                         fast_vel: float = 10.0, slow_vel: float = 2.0,
                         offset: float = 0.0) -> None:
        if not (0 <= axis < 6):
            raise ValueError(f'Axis must be 0-5, got {axis}')
        h = self._config.homing[axis]
        h.enabled = enabled
        h.direction = direction
        h.fast_velocity_mm_s = fast_vel
        h.slow_velocity_mm_s = slow_vel
        h.home_offset_mm = offset

    def configure_probe(self, *, fast_vel: float = 5.0, slow_vel: float = 0.5,
                        max_travel: float = 50.0, retract: float = 1.0) -> None:
        p = self._config.probe
        p.fast_velocity_mm_s = fast_vel
        p.slow_velocity_mm_s = slow_vel
        p.max_travel_mm = max_travel
        p.retract_mm = retract

    def configure_spindle(self, control: SpindleControl, *,
                          rpm_min: float = 0.0, rpm_max: float = 24000.0,
                          pulses_per_rev: int = 0) -> None:
        s = self._config.spindle
        s.control = control
        s.speed_rpm_min = rpm_min
        s.speed_rpm_max = rpm_max
        s.pulses_per_revolution = pulses_per_rev

    def set_interpolation(self, index: int) -> None:
        if not (0 <= index <= 9):
            raise ValueError(f'Interpolation index must be 0-9, got {index}')
        self._config.interpolation_index = index

    # ------------------------------------------------------------------
    # Connection API
    # ------------------------------------------------------------------

    def connect(self) -> bool:
        if self.connected:
            raise EcutError('Already connected')
        try:
            self._usb.vid = self._config.vid
            self._usb.pid = self._config.pid
            self._usb.open()
            self._input_values.clear()
            self._input_pending.clear()
            self._expansion_inputs = None
            self._homed_axes.clear()
            self._clear_backlash()
            self._last_probe_result = None
            self._native_motion_active = False
            self._initialized = False
            self._reports_path = False   # it can be another board
            self._set_state(State.IDLE)
            return True
        except EcutUsbError as e:
            log.error('Connect failed: %s', e)
            self._set_state(State.ERROR)
            return False

    def disconnect(self) -> None:
        try:
            # also after an error: stop and outputs off are always safe to send
            if self.connected:
                self._shutdown(Cmd.STOP)
        finally:
            self._input_values.clear()
            self._input_pending.clear()
            self._expansion_inputs = None
            self._homed_axes.clear()
            self._clear_backlash()
            self._last_probe_result = None
            self._native_motion_active = False
            self._initialized = False
            self._running = False
            self._spindle_direction = None
            self._spindle_rpm = 0.0
            self._spindle_pwm_owned = False
            self._initialized_config = None
            self._usb.close()
            self._set_state(State.DISCONNECTED)

    def restart(self) -> None:
        self.disconnect()
        if not self.connect():
            raise EcutUsbError('Reconnect failed')
        self.push_config()

    def encode_config(self) -> bytes:
        """Encode the selected RAM initialization configuration without opening USB."""
        return encode_config(self._config)

    def effective_inputs(self, config: Optional[EcutBoardConfig] = None) -> list:
        return effective_inputs(self._config if config is None else config)

    def effective_outputs(self, config: Optional[EcutBoardConfig] = None) -> list:
        return effective_outputs(self._config if config is None else config)

    def push_config(self) -> None:
        """Initialize RAM, preserve measured counts and deactivate configured outputs."""
        self._require_connected()
        payload = self.encode_config()  # validate everything before sending anything
        self._input_values.clear()
        self._input_pending.clear()
        self._expansion_inputs = None
        self.forget_settle()
        # the counts are kept (checked below): a reference stays valid while its axis scale is the same
        # a reset during motion stops without deceleration: nothing is kept
        self._forget_reference_if_moving()
        # an offset that is not 0 is part of the reference: a changed backlash setting removes both
        # (homed or not: the offset maps the board counts to the logical position of an unhomed axis too)
        counts_kept = {axis for axis in range(6) if self._same_axis_scale(axis)
                       and (self._same_axis_backlash(axis) or not self._backlash_offset[axis])}
        kept = counts_kept.intersection(self._homed_axes)
        for axis in range(6):
            if axis not in counts_kept:
                self._clear_backlash([axis])
            elif not self._same_axis_backlash(axis):
                self._backlash_dir[axis] = 0   # the last direction is not known for the new setting
        self._homed_axes.clear()
        self._last_probe_result = None
        self._native_motion_active = False
        self._initialized = False
        self._running = False
        self._logical_outputs.clear()
        self._expected_outputs = self._inactive_outputs()
        try:
            self._shutdown(Cmd.STOP)
            inactive = self._inactive_outputs()
            if inactive != self._expected_outputs:
                self._expected_outputs = inactive
                self._usb.cmd(Cmd.SET_OUTPUTS, struct.pack('>III', 0, 0xffff, inactive))
            if self._config.spindle.control == SpindleControl.PWM:
                self._spindle_period_counts = self._config.spindle.pwm_period_counts
                self._send_spindle_pwm(0)
            frame = self._wait_idle(interlock=True)
            positions = frame.axis_positions
            for start in range(0, len(payload), REPORT_SIZE):
                packet = bytearray(payload[start:start + REPORT_SIZE])
                if packet[1] == Cmd.SET_POSITION:
                    struct.pack_into('>6i', packet, 6, *positions)
                self._usb.cmd(packet[1], bytes(packet[2:]))
            self._usb.cmd(Cmd.SET_OUTPUTS, struct.pack('>III', 0, 0xffff, self._expected_outputs))
            frame = self._wait_idle(interlock=True)
            if not frame.configured or frame.axis_positions != positions:
                raise EcutError('Initialization readback did not preserve configured positions')
            self._acc.steps = list(frame.axis_positions)
            self._set_state(State.IDLE)
            self._check_interlocks(frame)
            if self._state == State.ESTOP:
                raise EcutInterlocked('Initialization refused: an input interlock is active')
            self._initialized_config = self._config.to_dict()
            self._initialized = True
            self._homed_axes.update(kept)
            self._fault_reason = None
            self._fault_alarm = 1
            self._set_state(State.IDLE)
        except Exception:
            if self._state != State.ESTOP:
                self._set_state(State.ERROR)
            raise

    def _same_axis_scale(self, axis: int) -> bool:
        previous = self._initialized_config
        if previous is None or previous.get('interpolation_index') != self._config.interpolation_index:
            return False
        before, now = previous['axes'][axis], self._config.axes[axis]
        return before['steps_per_mm'] == now.steps_per_mm and before['direction'] == int(now.direction)

    def _same_axis_backlash(self, axis: int) -> bool:
        previous = self._initialized_config
        if previous is None:
            return False
        before, now = previous['axes'][axis], self._config.axes[axis]
        return (before['backlash_mm'] == now.backlash_mm
                and before['backlash_compensation_enabled'] == now.backlash_compensation_enabled)

    def _clear_backlash(self, axes=range(6)) -> None:
        for axis in axes:
            self._backlash_dir[axis] = self._backlash_offset[axis] = 0
            self._backlash_events.pop(axis, None)
            self._backlash_reached.pop(axis, None)
            self._backlash_last.pop(axis, None)
        self._backlash_pending.difference_update(axes)

    def _lose_backlash(self, axes) -> None:
        """The offset of these axes is not known: they lose their reference and their offset."""
        axes = [axis for axis in axes if backlash_axis_active(self._config.axes[axis])]
        for axis in axes:
            self._homed_axes.discard(axis)
        self._clear_backlash(axes)

    def _backlash_state(self, steps=None) -> BacklashState:
        return BacklashState(tuple(self._acc.steps if steps is None else steps),
                             tuple(self._backlash_dir), tuple(self._backlash_offset))

    def logical_position_mm(self, frame=None) -> list[float]:
        """Axis positions in mm without the backlash offset; of a board frame, else of the host counts."""
        if frame is None:
            return self._acc.position_mm(self._backlash_offset)
        return [(frame.axis_positions[i] - self._frame_offset(i, frame.axis_positions[i]))
                / (ax.steps_per_mm * self._config.interpolation_factor * int(ax.direction))
                for i, ax in enumerate(self._config.axes)]

    def _frame_offset(self, axis: int, board: int) -> int:
        """Backlash offset of an axis at a board count: the offset of a reversal of the running path applies from
        the board reaching the reversal on, and grows with the compensation counts that follow it."""
        events = self._backlash_events.get(axis)
        if not events:
            return self._backlash_offset[axis]
        reached = self._backlash_reached.get(axis, 0)
        last, first = self._backlash_last.get(axis, events[0][0]), True
        while reached < len(events):
            point, old, new = events[reached]
            direction = 1 if new > old else -1   # the direction of travel after the reversal
            # The board is at the reversal or beyond it, or it has moved in the new direction since the last
            # frame: between 2 reversals an axis moves in one direction only, so that move is after the reversal.
            if (board - point) * direction <= 0 or (first and (board - last) * direction > 0):
                reached += 1
                first = False
                continue
            break
        self._backlash_last[axis] = board
        self._backlash_reached[axis] = reached
        if not reached:
            return events[0][1]
        point, old, new = events[reached - 1]
        low, high = sorted((0, new - old))
        offset = old + min(high, max(low, board - point))
        if reached == len(events) and offset == new and (board - point - (new - old)) * (1 if new > old else -1) >= 0:
            del self._backlash_events[axis], self._backlash_reached[axis]   # the path is past its last reversal
        return offset

    def reference_axes(self, axes) -> None:
        """Manual homing, without a home switch: the current position becomes each axis home position.

        The home position is the homing ``home_offset_mm`` of the axis (0 = Mach3 auto zero). The board
        counts change with a0 (the captured all-axis layout) and must read back, else the axes stay
        unreferenced.
        """
        axes = sorted(set(axes))
        if not axes or any(type(axis) is not int or not 0 <= axis < 6 for axis in axes):
            raise ValueError('Reference axes must be in 0..5')
        if any(not self._config.axes[axis].enabled for axis in axes):
            raise EcutError('Cannot reference a disabled axis')
        self._require_state(State.IDLE)
        self._require_motion_allowed()
        if not self._initialized or self._jog_active:
            raise EcutError('Reference requires an initialized, stopped board')
        frame = self._wait_idle()
        if not frame.configured:
            raise EcutError('Reference requires a configured board')
        target = list(frame.axis_positions)
        for axis in axes:
            value = self._config.homing[axis].home_offset_mm * self._axis_scale(axis)
            if not math.isfinite(value) or not -0x80000000 <= value <= 0x7fffffff:
                raise EcutError('Home position exceeds the signed 32-bit board position range')
            target[axis] = round(value)
        for axis in axes:
            self._homed_axes.discard(axis)
        self._clear_backlash(axes)   # the board counts are set new
        self._last_probe_result = None
        packet =bytearray(build_tx_packet(Cmd.SET_POSITION, bytes(32) + b'\x00\x3f'))
        struct.pack_into('>6i', packet, 6, *target)
        self._usb.cmd(packet[1], bytes(packet[2:]))
        # the board applies the counts about 10 ms after a0: idle frames before that still show the old counts
        end = time.monotonic() + 1.0
        while True:
            frame = self._wait_idle()
            if not frame.configured:
                raise EcutError('Board no longer configured; axes stay unreferenced')
            if frame.axis_positions == tuple(target):
                break
            if time.monotonic() >= end:
                raise EcutError('The board did not confirm the new home counts; axes stay unreferenced')
        self._acc.steps = list(target)
        self._homed_axes.update(axes)

    def save_config_to_board(self) -> None:
        raise EcutError('Persistent configuration writes are not verified')

    @property
    def state(self) -> State:
        return self._state

    @property
    def connected(self) -> bool:
        return self._usb.is_open

    def on_state_change(self, callback: Callable[[State], None]) -> None:
        self._on_state_change = callback

    def on_rx_frame(self, callback: Callable[[EcutRxFrame], None]) -> None:
        self._on_rx = callback

    # ------------------------------------------------------------------
    # Motion control API
    # ------------------------------------------------------------------

    def stop(self) -> None:
        self._require_connected()
        self.forget_settle()
        self._forget_reference_if_moving()
        self._native_motion_active = False
        self._running = False
        try:
            self._shutdown(Cmd.STOP)
            try:
                frame = self._wait_idle(interlock=True)
            except EcutInterlocked:
                self._initialized = False   # stopped, outputs off; reset after the release
                return
            self._acc.steps = list(frame.axis_positions)
            if self._state not in (State.ESTOP, State.ERROR):
                self._set_state(State.IDLE)
        except Exception:
            self._initialized = False
            if self._state != State.ESTOP:
                self._set_state(State.ERROR)
            raise

    @property
    def stop_pending(self) -> bool:
        return self._stop_requested

    def request_stop(self) -> None:
        """Stop a streamed program along its path: brake at the deceleration limit, then stop.

        The worker finishes the stop (`_finish_requested_stop`) when the board is stationary, so the machine
        reference stays. At `_stop_deadline` it stops abruptly. Anywhere else this is stop().
        """
        self._require_connected()
        if not (self._streaming and self._running and self._pause_reason is None
                and self._state in (State.RUNNING, State.PAUSED)):
            self.stop()
            return
        if not self._stop_requested:
            self.stop_completed = False
            self._stop_deadline = time.monotonic() + 5.0
            self._stop_requested = True
            self._set_state(State.PAUSED)  # _HoldableRecords brakes while PAUSED

    def is_stationary(self, frame: Optional[EcutRxFrame]) -> bool:
        """Hold complete: the board is configured, idle, its FIFO is empty and it is at the target counts."""
        return (frame is not None and frame.configured and not frame.motion_busy
                and frame.fifo_free == 12000 and self._at_target_counts(frame) and self._work_ran())

    def _work_ran(self) -> bool:
        """The records of the running stream had the time to run, and the board shows that it ran them.

        The end counts prove it when they differ from the start counts. On a closed path they do not: there a frame
        read after the first record must show motion (busy, FIFO in use, other counts) or the number of this path.
        Captures 01 to 03 and 06 report that number in every settled frame; it is there before the motion ends, so
        it never counts alone. A board that never reported a path number gives no proof for a very short closed path:
        there the board was idle and empty for PROOF_WAIT_S more, which is accepted, because a stop would leave the
        cutter in the material. A board that does report the numbers and not this one did not get the path.
        """
        work = self._work
        if work is None:
            return True
        if time.monotonic() < work['ready']:
            return False  # the board runs one record per millisecond: the records cannot be done yet
        if work['seen'] or any(end != begin for end, begin, axis
                               in zip(self._acc.steps, work['start'], self._config.axes) if axis.enabled):
            return True
        if self._reports_path or time.monotonic() < work['ready'] + self.PROOF_WAIT_S:
            return False
        log.warning('E-Cut: no report showed the motion of this closed path; the board is idle and empty')
        work['seen'] = True
        return True

    def _note_work(self, frame: EcutRxFrame) -> None:
        work = self._work
        if work is None:
            return
        if (frame.aux_u32 & 0xFFFFFF) == self._traj_id:
            work['seen'] = self._reports_path = True
        elif (frame.motion_busy or frame.fifo_free != 12000
                or any(now != begin for now, begin, axis in zip(
                    frame.axis_positions, work['start'], self._config.axes) if axis.enabled)):
            work['seen'] = True

    def _at_target_counts(self, frame: EcutRxFrame) -> bool:
        """The measured counts of the enabled axes are the target; a disabled axis keeps any retained count."""
        return all(measured == target for measured, target, axis
                   in zip(frame.axis_positions, self._acc.steps, self._config.axes) if axis.enabled)

    def _finish_requested_stop(self) -> None:
        # nothing moves: _shutdown() does not forget the machine reference (_forget_reference_if_moving)
        self._stop_requested = False
        self._running = False
        self._submitting = False   # the board is stationary: the stop is not abrupt
        try:
            self._shutdown(Cmd.STOP)
            frame = self._wait_idle()
            self._acc.steps = list(frame.axis_positions)
            # a path with a reversal stopped half way: the offset of its axes is not known
            self._lose_backlash(self._backlash_pending)
            if self._state not in (State.ESTOP, State.ERROR):
                self._set_state(State.IDLE)
        except Exception:
            self._initialized = False
            if self._state != State.ESTOP:
                self._set_state(State.ERROR)
            raise
        self._end_requested_stop()

    def _abort_requested_stop(self) -> None:
        # the board did not stop in time: abrupt stop, the reference is forgotten
        self._stop_requested = False
        self.stop()
        self._end_requested_stop()

    def _end_requested_stop(self) -> None:
        self.stop_completed = True
        if self._planning_checkpoint is not None:
            self._planning_checkpoint()  # the sender port ends the program here

    def estop(self) -> None:
        self._require_connected()
        # state first: nothing may be submitted after this point, even if the USB write fails
        self._forget_reference_if_moving()
        self._running = False
        self._set_state(State.ESTOP)
        self._shutdown(Cmd.ESTOP)

    def reset(self) -> None:
        """Software stop and full RAM reinitialization, preserving measured positions."""
        self._limit_off = None
        self.push_config()

    def pause(self) -> None:
        """Feed hold. It stays latched until resume, stop or reset, also when nothing moves yet.

        A continuous jog is not latched: a hold ends it and it is never resumed.
        """
        if self._state == State.RUNNING and self._native_motion_active:
            self._fault_reason = 'Sensor cycle aborted by feed hold; start a fresh cycle after reset'
            self._sensor_error()
            return
        jog = self._jog_active or self._takeup_held is not None
        if not jog and self._state in (State.IDLE, State.RUNNING, State.PAUSED):
            self._hold_requested = True
        if self._state == State.RUNNING:
            self._set_state(State.PAUSED)

    @property
    def hold_requested(self) -> bool:
        return self._hold_requested

    @property
    def selected_tool(self) -> Optional[int]:
        return self._selected_tool

    @property
    def current_tool(self) -> Optional[int]:
        return self._current_tool

    @property
    def pending_tool_change(self) -> Optional[int]:
        return self._pending_tool_change

    @property
    def pause_reason(self) -> Optional[str]:
        return self._pause_reason

    def _check_resume_inputs(self) -> None:
        if self._config.safety.feed_hold_on_door_open and self._input_values.get('DOOR', False):
            raise EcutRefused('Cannot resume while the door input is active')
        if self._input_values.get('FEED_HOLD', False):
            raise EcutRefused('Cannot resume while the feed hold input is active')

    def _input_hold(self) -> bool:
        return bool(self._input_values.get('FEED_HOLD', False)
                    or (self._config.safety.feed_hold_on_door_open and self._input_values.get('DOOR', False)))

    def _check_manual_continue(self) -> None:
        self._require_state(State.PAUSED)
        self._require_motion_allowed()
        self._check_resume_inputs()
        if self._wait_for_rx(timeout=0.5) is None:
            raise EcutError('No status before manual continue')
        self._require_state(State.PAUSED)
        self._check_resume_inputs()

    def confirm_tool_change(self, tool: int) -> None:
        """Operator confirmation only; no automatic motion, offsets or spindle restart."""
        if (type(tool) is not int or self._pause_reason != 'M6'
                or self._pending_tool_change != tool):
            raise EcutError('Confirmation must match the pending M6 tool')
        self._check_manual_continue()
        self._current_tool = tool
        self._pending_tool_change = None
        self._pause_reason = None
        self._set_state(State.RUNNING)

    def resume(self) -> None:
        if self._pause_reason == 'M6':
            raise EcutRefused('Use confirm_tool_change() for the pending tool change')
        if self._stop_requested:
            return
        if self._state != State.PAUSED:
            self._hold_requested = False   # a hold that did not take effect yet
            return
        self._check_resume_inputs()
        if self._pause_reason == 'M0':
            self._check_manual_continue()
            self._hold_requested = False
            restore = self._pause_restore
            self._pause_restore = None
            self._pause_reason = None
            generation = self._stop_generation
            self._set_state(State.RUNNING)
            if not self._running or self._state != State.RUNNING or generation != self._stop_generation:
                return
            if restore is not None:
                direction, rpm, coolant = restore
                try:
                    if direction is not None:
                        self._apply_spindle(rpm, direction)
                    for name, active in coolant.items():
                        if not self._running or generation != self._stop_generation:
                            return
                        if self._state != State.RUNNING:
                            break
                        if active:
                            self.set_output(name, True)
                    # a hold during the restore: the next resume restores what is still missing
                    if (self._state == State.PAUSED and generation == self._stop_generation
                            and any(coolant.values())):
                        self._keep_manual_pause(restore)
                except EcutRefused:
                    self._keep_manual_pause(restore)
                    raise
                except Exception:
                    if self._state != State.ESTOP:
                        self._set_state(State.ERROR)
                    self._initialized = False
                    self._shutdown(Cmd.STOP)
                    raise
        else:
            self._hold_requested = False
            self._restore_held_spindle()
            if self._hold_requested:
                return      # a hold during the spin-up: stay held
            self._set_state(State.RUNNING)

    def _restore_held_spindle(self) -> None:
        """A manual command stopped or reversed the program's spindle in a hold: restore it before the motion."""
        if self._hold_spindle is None:
            return
        direction, rpm = self._hold_spindle
        if direction is not None and not (self._spindle_direction == direction and self.spindle_spinning):
            try:
                self._apply_spindle(rpm, direction)     # returns after the spin-up dwell
            except EcutRefused:
                self._hold_requested = True
                raise
        self._hold_spindle = None

    def _keep_manual_pause(self, restore) -> None:
        self._pause_reason = 'M0'
        self._pause_restore = restore
        self._set_state(State.PAUSED)

    def wait_for_hold_release(self, energizes: bool) -> None:
        """Before outputs of the next work: a held machine does not switch them until resume, stop or reset.

        energizes: an output is switched on; an active door or feed hold input holds that too.
        """
        if self._state != State.IDLE or not (self._hold_requested or (energizes and self._input_hold())):
            return
        generation = self._stop_generation
        self._hold_requested = True
        self._running = True
        self._set_state(State.PAUSED)
        try:
            self._wait_while_paused()
        finally:
            self._running = False
            if self._state in (State.RUNNING, State.PAUSED):
                self._set_state(State.IDLE)
        if self._state in (State.ESTOP, State.ERROR) or generation != self._stop_generation:
            raise EcutError('Stopped during a feed hold')

    def _apply_hold(self) -> None:
        """Enter the latched feed hold before the next motion of the running work."""
        if self._hold_requested and self._state == State.RUNNING:
            self._set_state(State.PAUSED)

    def _require_no_hold(self) -> None:
        if self._hold_requested:
            raise EcutError('Feed hold is active; resume or reset first')

    def _wait_while_paused(self) -> None:
        """Poll until explicit continue, stop or fault; manual waits require live status."""
        while self._state == State.PAUSED and self._running:
            if self._stop_requested:
                # braking is over: finish the stop when the board is stationary, else at the deadline
                if self.is_stationary(self._poll_latest()):
                    self._finish_requested_stop()
                    return
                if time.monotonic() >= self._stop_deadline:
                    self._abort_requested_stop()
                    return
            elif self._pause_reason is not None:
                if self._wait_for_rx(timeout=0.5) is None:
                    raise EcutError('No status during manual pause')
            else:
                self._poll_latest()  # one report per 10 ms would fall behind the board (one per 7 ms)
            time.sleep(0.01)

    def _manual_pause(self, action: _ManualPauseAction) -> None:
        self._require_motion_allowed()
        self._wait_for_motion(timeout=2.0)
        protected = {self._config.outputs[name].pin
                     for name in ('SPINDLE_CW', 'SPINDLE_CCW', 'FLOOD', 'MIST')
                     if self._config.outputs[name].enabled}
        aliases = [name for name, sig in self._config.outputs.items()
                   if sig.enabled and sig.pin in protected and not name.startswith(('STEP_', 'DIR_'))]
        restore = None
        if action.tool is None and self._config.safety.restore_outputs_after_m0:
            restore = (self._spindle_direction, self._spindle_rpm,
                       {name: self._logical_outputs.get(name, False) for name in aliases
                        if name not in ('SPINDLE_CW', 'SPINDLE_CCW')})
        stopping = action.tool is not None and self.spindle_spinning
        # A status callback must not restart the spindle before the tool prompt is armed.
        self._spindle_action_active = action.tool is not None
        try:
            if self._spindle_pwm_owned:
                self._send_spindle_pwm(0)
            for name in aliases:
                self.set_output(name, False)
            if stopping:
                self._spindle_dwell(self._config.spindle.dwell_off_seconds)
        finally:
            self._spindle_action_active = False
        if self._state in (State.ESTOP, State.ERROR) or not self._running:
            raise EcutError('Manual pause interrupted before operator confirmation')
        self._spindle_direction = None
        self._spindle_rpm = 0.0
        self._pause_restore = restore
        self._pending_tool_change = action.tool
        self._pause_reason = 'M6' if action.tool is not None else 'M0'
        if action.tool is not None:
            self._current_tool = None
        # Fields and outputs are ready before notifying the existing state callback.
        self._set_state(State.PAUSED)
        self._wait_while_paused()

    def set_planner_tuning(self, acceleration_profile, scurve_strength, rapid_acceleration_percent,
                           rapid_settle_ms) -> None:
        """The planner settings of the application. They act on the next planned path; the board has no copy."""
        check_planner_tuning(acceleration_profile, scurve_strength, rapid_acceleration_percent, rapid_settle_ms)
        values = dict(zip(PLANNER_TUNING_FIELDS,
                          (acceleration_profile, scurve_strength, rapid_acceleration_percent, rapid_settle_ms)))
        for name, value in values.items():
            setattr(self._config, name, value)
        if self._initialized_config is not None:
            # no new initialization for values that the board does not get
            self._initialized_config.update(values)

    def forget_settle(self) -> None:
        """The next feed move does not follow a rapid."""
        self._settle_pending = False

    def _settle_after_rapid(self) -> bool:
        """The pause between a rapid that stopped and the feed move after it, as a G4 dwell.

        False: a stop ended the run during the pause.
        """
        pending, self._settle_pending = self._settle_pending, False
        seconds = self._config.rapid_settle_ms / 1000.0
        if not (pending and seconds and self._running):
            return True
        self._dwell(seconds)
        return self._running and not self._stop_requested

    def _dwell(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        paused_before = self._paused_seconds
        while self._running and not self._stop_requested:
            self._wait_while_paused()
            if not self._running:
                return
            if self._state in (State.ESTOP, State.ERROR):
                raise EcutError('Dwell interrupted by stop/fault')
            # time spent paused does not count into the dwell
            remaining = deadline + (self._paused_seconds - paused_before) - time.monotonic()
            if remaining <= 0:
                return
            if self._wait_for_rx(timeout=0.5) is None:
                raise EcutError('No status during dwell')
            if self._state in (State.ESTOP, State.ERROR):
                raise EcutError('Dwell interrupted by stop/fault')
            time.sleep(min(.001, remaining))

    # ------------------------------------------------------------------
    # Homing API
    # ------------------------------------------------------------------

    def home_all(self) -> None:
        axes = [i for i, h in enumerate(self._config.homing) if h.enabled]
        self.home_axes(axes)

    def home_axis(self, axis: int) -> None:
        self.home_axes([axis])

    def _shared_home_limit(self, axis: int) -> Optional[str]:
        h = self._config.homing[axis]
        letter = 'XYZABC'[axis]
        end = letter + ('_LIMIT_PLUS' if int(h.direction) > 0 else '_LIMIT_MINUS')
        home, limit = self._config.inputs[letter + '_HOME'], self._config.inputs[end]
        if (h.enabled and not h.hw_limit_when_homing and self._config.homing_mode in (2, 3)
                and home.enabled and limit.enabled and home.port == limit.port == 1
                and home.pin == limit.pin < 16 and home.polarity == limit.polarity):
            return end
        return None

    def _enabled_hold_inputs(self) -> list[str]:
        holds = ['FEED_HOLD']
        if self._config.safety.feed_hold_on_door_open:
            holds.append('DOOR')
        return [name for name in holds if self._config.inputs[name].enabled]

    def _check_pending_homing_hold(self) -> None:
        # Established holds use the normal pause/resume path.
        for name in self._enabled_hold_inputs():
            if self._input_pending.get(name, (False,))[0] and not self._input_values.get(name):
                raise EcutRefused('Homing refused: a hold input is active')

    def _confirm_limit_exit_inputs(self) -> None:
        # Initialization clears debounce history. Require fresh, stable releases before moving.
        enabled = self._enabled_hold_inputs()
        if not enabled:
            return
        delay = max(self._config.inputs[name].debounce_ms for name in enabled) / 1000
        deadline = time.monotonic() + delay + .5
        while True:
            self._require_state(State.IDLE)
            self._check_resume_inputs()
            if any(self._input_pending.get(name, (False,))[0] for name in enabled):
                raise EcutRefused('Move off a limit refused: a hold input is active')
            if all(self._input_values.get(name) is False for name in enabled):
                return
            if time.monotonic() >= deadline:
                raise EcutRefused('Move off a limit refused: hold inputs not confirmed')
            time.sleep(.001)
            self.poll()

    def _leave_limit_alarm(self, axes: list[int]) -> None:
        """Initialize again for homing while the axis stands on a home switch that is also its limit.

        Only the one active limit at the homing end is accepted. With any other limit the direction
        off the switch is not known, or the cycle would drive further into it.
        """
        active = self.limits_triggered
        axis = axes[0]
        if len(axes) == 1 and 0 <= axis < 4:
            end = self._shared_home_limit(axis)
            if end and active == [end]:
                self._check_resume_inputs()
                self._homing_axis = axis   # the interlock check accepts the limit on this home pin
                try:
                    self.push_config()
                    self._confirm_limit_exit_inputs()
                except Exception:
                    # Initialization cleared the alarm; a retry must not bypass the hold checks.
                    if self._state == State.IDLE:
                        self._fault_alarm = 1
                        self._fault_reason = 'Homing refused at limit input %s: reset to continue' % end
                        self.estop()
                    raise
                finally:
                    self._homing_axis = None
                return
        raise EcutError('Homing refused: active limit %s. Home only that axis, if its home switch is this '
                        'limit; else move the axis off the switch by hand and reset' % ', '.join(active))

    def home_order(self, axes: list[int]) -> list[int]:
        """The configured Order; axes with the same Order go Z, X, Y, A: Z lifts the tool first."""
        return sorted(set(axes), key=lambda i: (int(self._config.homing[i].sequence), (2, 0, 1, 3).index(i)))

    def home_input_ready(self, axis: int) -> bool:
        """False if the homing mode needs a physical home input and `axis` does not have a usable one."""
        sig = self._config.inputs['XYZABC'[axis] + '_HOME']
        return self._config.homing_mode == 0 or (sig.enabled and sig.port == 1)

    def home_axes(self, axes: list[int]) -> None:
        """Home X/Y/Z/A using input edges, bounded firmware moves and explicit backoff."""
        if not axes:
            raise EcutError('No homing axes configured')
        if any(not 0 <= axis < 6 for axis in axes):
            raise ValueError('Invalid homing axis')
        self._require_sensor_cycle_capture('homing')
        if self._state == State.ESTOP and self.limits_triggered:
            self._leave_limit_alarm(axes)
        self._require_state(State.IDLE)
        self._require_motion_allowed()
        self._check_pending_homing_hold()
        for axis in axes:
            if not 0 <= axis < 6:
                raise ValueError(f'Invalid axis {axis}')
            if axis >= 4:
                raise EcutError('B/C homing completion is not verified in this plugin')
            h = self._config.homing[axis]
            if not h.enabled or not self._config.axes[axis].enabled:
                raise EcutError('Homing requires an enabled axis and homing configuration')
            if not self.home_input_ready(axis):
                raise EcutError('Homing requires a configured physical home input')
            if h.use_index_pulse or self._config.homing_mode == 4:
                raise EcutError('Index homing completion is not verified')
            if self._config.homing_mode not in (0, 1, 2, 3):
                raise EcutError('Invalid homing mode')
            if any(not math.isfinite(v) or v <= 0 for v in
                   (h.max_travel_mm, h.retract_mm, h.fast_velocity_mm_s, h.slow_velocity_mm_s)):
                raise EcutError('Homing requires positive finite distances and speeds')
        self._running = True
        self._set_state(State.RUNNING)
        try:
            for axis in self.home_order(axes):
                self._homing_axis = axis
                self._homed_axes.discard(axis)
                self._clear_backlash([axis])   # the board counts are set new
                h = self._config.homing[axis]
                name = 'XYZABC'[axis] + '_HOME'
                passes = self._config.homing_count if self._config.homing_mode == 3 else 1
                if type(passes) is not int or not 1 <= passes <= 100:
                    raise EcutError('Homing count must be 1..100')
                for attempt in range(passes if self._config.homing_mode else 0):
                    speed = h.fast_velocity_mm_s
                    if self._config.homing_mode == 3:
                        ratio = self._config.homing_ratio_pct / 100.0
                        if not 0 < ratio <= 1:
                            raise EcutError('Repeated homing ratio must be 1..100 percent')
                        speed = max(h.slow_velocity_mm_s, speed * ratio ** attempt)
                    start = self._measured_counts()
                    scale = self._axis_scale(axis)
                    # a mode-1 seek must prove a fresh approach: release a parked dedicated
                    # switch first (bounded), like a shared one; a stuck switch fails there
                    end = 'XYZABC'[axis] + ('_LIMIT_PLUS' if int(h.direction) > 0 else '_LIMIT_MINUS')
                    home_sig, limit_sig = self._config.inputs[name], self._config.inputs[end]
                    dedicated = not (limit_sig.enabled and home_sig.enabled
                                     and home_sig.port == limit_sig.port == 1
                                     and home_sig.pin == limit_sig.pin < 16
                                     and home_sig.polarity == limit_sig.polarity)
                    if (self._shared_home_limit(axis)
                            or (self._config.homing_mode == 1 and dedicated)) and self._raw_input_active(name):
                        target = list(start)
                        target[axis] -= round(h.retract_mm * int(h.direction) * scale)
                        if target == start:
                            raise EcutError('Home switch release is below one count')
                        self._native_move(Cmd.JOG_ON, target, axis, h.slow_velocity_mm_s, 0x5555)
                        timeout = self._sensor_timeout(axis, h.retract_mm, h.slow_velocity_mm_s)
                        self._wait_switch(name, False, target, timeout)
                        self._stop_native_axis(axis)
                        start = self._measured_counts()
                    target = list(start)
                    target[axis] += round(h.max_travel_mm * int(h.direction) * scale)
                    seek_input = name if self._config.homing_mode == 1 else None
                    self._native_move(Cmd.HOME, target, axis, speed, 0x5555, seek_input=seek_input)
                    self._wait_switch(name, True, target, self._sensor_timeout(axis, h.max_travel_mm, speed))
                    self._stop_native_axis(axis)
                    if self._config.homing_mode in (2, 3):
                        target = self._measured_counts()
                        target[axis] -= round(h.retract_mm * int(h.direction) * scale)
                        self._native_move(Cmd.JOG_ON, target, axis, speed, 0x5555)
                        self._wait_switch(name, False, target, self._sensor_timeout(axis, h.retract_mm, speed))
                        self._stop_native_axis(axis)
                        shared = self._shared_home_limit(axis)
                        if shared:
                            self._wait_switch(shared, False, target, .5)
                self._homing_axis = None
                target = self._measured_counts()
                target[axis] = round(h.home_offset_mm * self._axis_scale(axis))
                self._set_board_counts(target, 1 << axis)
                self._clear_backlash([axis])
                self._homed_axes.add(axis)
        except Exception as error:
            self._sensor_error()
            if self._state != State.ESTOP:
                # a limit or E-stop input keeps its own alarm code; a failed cycle is ALARM:9
                self._fault_alarm = 9
                self._fault_reason = 'Homing failed: %s' % error
            raise
        finally:
            self._homing_axis = None
            self._running = False
            if self._state == State.RUNNING:
                self._set_state(State.IDLE)

    @property
    def homed_axes(self) -> tuple[int, ...]:
        return tuple(sorted(self._homed_axes))

    # ------------------------------------------------------------------
    # Probing API
    # ------------------------------------------------------------------

    def probe(self, axis: int = 2, distance: Optional[float] = None) -> Optional[tuple[float, ...]]:
        """Two-pass probe using AE/retract/AC; results are stationary controller reports.

        No separate firmware hit latch has been established. last_probe_result
        labels the position source so a caller cannot mistake it for such a latch.
        """
        return self._probe_sensor(axis, distance, None)

    def probe_counts(self, axis: int, distance: float, start: Optional[int] = None) -> int:
        """Counts of a probe of ``distance`` mm from the logical count ``start`` (default: the present one).

        EcutError if the cycle cannot run it. The G-code engine asks before the block: a failure in the cycle is
        an alarm.
        """
        scale = self._axis_scale(axis)
        limit = self._config.probe.max_travel_mm * abs(scale) + .5   # compared in counts: float noise of a target
        if not math.isfinite(distance * scale) or not 0 < abs(round(distance * scale)) <= limit:
            raise EcutError('Probe distance must be nonzero and within maximum travel')
        delta = round(distance * scale)
        if start is None:
            start = self._acc.steps[axis] - self._backlash_offset[axis]
        ax = self._config.axes[axis]
        # exact, as the native move checks it: no soft_limit_tolerance_mm
        if ax.soft_limits_enabled and not ax.soft_limit_negative_mm <= (start + delta) / scale <= ax.soft_limit_positive_mm:
            raise EcutError('Probe target is beyond the soft limit')
        return delta

    def _probe_sensor(self, axis: int, distance: Optional[float], speed: Optional[float]):
        self._last_probe_result = None
        if not 0 <= axis < 6:
            raise ValueError(f'Invalid axis {axis}')
        if axis >= 3:
            raise EcutError('Probing outside XYZ is not verified')
        self._require_sensor_cycle_capture('probing')
        program_running = self._running and self._state == State.RUNNING
        if not program_running:
            self._require_state(State.IDLE)
        self._require_motion_allowed()
        cfg = self._config.probe
        sig = self._config.inputs['PROBE']
        if not sig.enabled or sig.port != 1:
            raise EcutError('Probing requires a configured physical probe input')
        if cfg.mode != ProbeMode.TOWARD_WORKPIECE:
            raise EcutError('Probe-away mode is not verified')
        distance = -cfg.max_travel_mm if distance is None else distance
        if any(not math.isfinite(v) or v <= 0 for v in
               (cfg.fast_velocity_mm_s, cfg.slow_velocity_mm_s, cfg.retract_mm, cfg.retract_velocity_mm_s)):
            raise EcutError('Probe speeds and retract distance must be positive and finite')
        self._require_probe_inactive()
        self._last_probe_result = None
        completed = False
        origin = self._measured_counts()
        target = list(origin)
        delta = self.probe_counts(axis, distance, origin[axis] - self._backlash_offset[axis])
        target[axis] += delta
        self._require_motion_allowed()
        self._running = True
        self._set_state(State.RUNNING)
        try:
            hit = None
            seek_speed = cfg.fast_velocity_mm_s if speed is None else speed
            sign = 1 if delta > 0 else -1
            start_logical = origin[axis] - self._backlash_offset[axis]
            for speed in (seek_speed, min(seek_speed, cfg.slow_velocity_mm_s)):
                # a native move reverses the axis like a planned one, but takes up the lash by itself
                self._travel(axis, sign)
                hit_offset = self._backlash_offset[axis]
                # the target is a logical position: it carries the offset that the reversal just set
                target[axis] = start_logical + delta + hit_offset
                self._native_move(Cmd.PROBE, target, axis, speed, 0, seek_input='PROBE')
                self._wait_switch('PROBE', True, target, self._sensor_timeout(axis, cfg.max_travel_mm, speed))
                self._stop_native_axis(axis)
                hit = tuple(self._acc.steps)
                # the retract reverses the axis (its lash take-up changes the motor offset) and never passes
                # the probe start, the only path known to be free; if the switch holds there, the probe fails
                self._travel(axis, -sign)
                free = hit[axis] - hit_offset - sign * round(cfg.retract_mm * abs(self._axis_scale(axis)))
                if sign * free < sign * start_logical:
                    free = start_logical
                retract = list(hit)
                retract[axis] = free + self._backlash_offset[axis]
                self._native_move(Cmd.PROBE, retract, axis, cfg.retract_velocity_mm_s, 0)
                self._wait_switch('PROBE', False, retract, self._sensor_timeout(axis, cfg.retract_mm, cfg.retract_velocity_mm_s))
                self._usb.cmd(Cmd.PROBE_FINISH)
                self._wait_native_target(retract, self._sensor_timeout(axis, cfg.retract_mm, cfg.retract_velocity_mm_s))
                # the hit is only evidence inside the requested backlash-adjusted interval
                travelled = sign * (hit[axis] - hit_offset - start_logical)
                if not 0 <= travelled <= abs(delta):
                    raise EcutError('Probe contact outside requested travel')
            offsets = list(self._backlash_offset)
            offsets[axis] = hit_offset
            point = tuple((hit[i] - offsets[i]) / self._axis_scale(i) for i in range(6))
            self._last_probe_result = {'position_mm': point, 'raw_counts': hit,
                                       'position_source': 'stationary_controller_report',
                                       'firmware_latched': False}
            completed = True
            return point
        except Exception as error:
            self._last_probe_result = None
            self._lose_backlash([axis])
            self._sensor_error()
            if self._state != State.ESTOP:
                # a limit or E-stop input keeps its own alarm code; a failed probe is ALARM:5
                self._fault_alarm = 5
                self._fault_reason = 'Probe failed: %s' % error
            raise
        finally:
            self._running = program_running and completed
            if self._state == State.RUNNING and not self._running:
                self._set_state(State.IDLE)

    @property
    def last_probe_result(self) -> Optional[dict]:
        return dict(self._last_probe_result) if self._last_probe_result is not None else None

    def probe_grid(self, points: list[tuple[float, float]], safe_z_mm: float) -> list[tuple[float, float, float]]:
        """Collect XYZ samples for a height map; abort immediately if any probe fails.

        Samples have the same stationary-report accuracy limitation as probe().
        This method does not change FlatCAM's UI or its height-map format.
        """
        if not math.isfinite(safe_z_mm) or any(len(p) != 2 or not all(math.isfinite(v) for v in p) for p in points):
            raise EcutError('Invalid probe grid coordinates')
        if not points:
            return []
        self._require_sensor_cycle_capture('probing')
        self._require_state(State.IDLE)
        self._require_motion_allowed()
        sig = self._config.inputs['PROBE']
        if not sig.enabled or sig.port != 1 or self._config.probe.mode != ProbeMode.TOWARD_WORKPIECE:
            raise EcutError('Probe grid requires a configured physical toward-workpiece probe')
        self._require_probe_inactive()
        samples = []
        for x, y in points:
            self.run_gcode([f'G21 G90 G0 Z{safe_z_mm:.12g}', f'G0 X{x:.12g} Y{y:.12g}'])
            point = self.probe()
            samples.append((x, y, point[2]))
        self.run_gcode([f'G21 G90 G0 Z{safe_z_mm:.12g}'])
        return samples

    def _raw_input_active(self, name: str, frame: Optional[EcutRxFrame] = None) -> Optional[bool]:
        sig = self._config.inputs[name]
        frame = self._last_rx if frame is None else frame
        if not sig.enabled or sig.port != 1 or frame is None:
            return None
        bank = frame.inputs_0_15 if sig.pin < 16 else self._expansion_inputs
        if bank is None:
            return None
        return bool(bank & (1 << (sig.pin % 16))) == (sig.polarity == SignalPolarity.ACTIVE_HIGH)

    def _require_probe_inactive(self) -> None:
        inputs = self.read_inputs()
        if inputs.get('PROBE', True) or self._raw_input_active('PROBE') is not False:
            raise EcutError('Probe input is already active or unavailable')

    def _travel(self, axis: int, sign: int) -> None:
        """Note a move of ``axis`` in direction ``sign`` (+1/-1) that is not planned (probe)."""
        state = backlash_reversal(self._config, self._backlash_state(), axis, sign)
        self._backlash_dir[axis] = state.dirs[axis]
        self._backlash_offset[axis] = state.offsets[axis]

    def _axis_scale(self, axis: int) -> float:
        ax = self._config.axes[axis]
        return ax.steps_per_mm * self._config.interpolation_factor * int(ax.direction)

    def _measured_counts(self) -> list[int]:
        frame = self._wait_for_rx(0.5)
        if frame is None:
            raise EcutError('No measured position status')
        return list(frame.axis_positions)

    def _sensor_timeout(self, axis: int, distance: float, speed: float) -> float:
        return distance / min(speed, self._config.axes[axis].max_velocity_mm_s) + 2.0

    def _native_move(self, opcode: int, targets: list[int], axis: int, speed: float, flags: int,
                     seek_input: Optional[str] = None) -> None:
        self._require_motion_allowed()
        self._apply_hold()
        self._wait_while_paused()
        if not self._running or self._state != State.RUNNING:
            raise EcutError('Sensor operation stopped before native move')
        if not self._config.axes[axis].enabled:
            raise EcutError('Cannot move a disabled axis')
        ax = self._config.axes[axis]
        logical = (targets[axis] - self._backlash_offset[axis]) / self._axis_scale(axis)
        # Homing is a hardware cycle: it finds the switches and never uses the soft limits.
        enforce_soft = self._homing_axis is None
        if enforce_soft and ax.soft_limits_enabled and not ax.soft_limit_negative_mm <= logical <= ax.soft_limit_positive_mm:
            raise EcutError('Soft limit exceeded by sensor move')
        if any(not -0x80000000 <= value <= 0x7fffffff for value in targets):
            raise EcutError('Sensor move exceeds signed position range')
        speeds = [min(speed, ax.max_velocity_mm_s) if i == axis else 0.0
                  for i, ax in enumerate(self._config.axes)]
        # Native moves need B5 even when every soft limit is disabled.
        maximum, minimum = [], []
        homing_limits = self._homing_axis is None
        for i, setting in enumerate(self._config.axes):
            if homing_limits and setting.soft_limits_enabled:
                factor = setting.steps_per_mm * int(setting.direction)
                # the board counts include the lash offset (the bounds are in steps, the offset in counts)
                offset = int(self._backlash_offset[i] / self._config.interpolation_factor)
                bounds = sorted((int(setting.soft_limit_negative_mm * factor) + offset,
                                 int(setting.soft_limit_positive_mm * factor) + offset))
                minimum.append(bounds[0])
                maximum.append(bounds[1])
            else:
                minimum.append(-0x80000000)
                maximum.append(0x7fffffff)
        packet = build_soft_limits_packet(maximum, minimum)
        self._usb.cmd(packet[1], packet[2:])
        # the packet fields are unsigned 32-bit: a larger configured value is sent at the field maximum
        accel = [min(0xffffffff, int(ax.acceleration_mm_s2 * abs(self._axis_scale(i)) * 65536 / 1000000))
                 for i, ax in enumerate(self._config.axes)]
        velocity = [min(0xffffffff, int(v * abs(self._axis_scale(i)) * 65536 / 1000)) for i, v in enumerate(speeds)]
        packet = build_motion_limits_packet(accel, velocity)
        self._usb.cmd(packet[1], packet[2:])
        self._drain_rx()
        if opcode == Cmd.HOME and self._shared_home_limit(axis):
            frame = self._wait_for_rx(0.5)
            if frame is None or self._raw_input_active('XYZABC'[axis] + '_HOME', frame) is not False:
                raise EcutError('Shared home limit is active or unavailable before seek')
        elif seek_input is not None:
            # neither the raw nor the debounced signal may be active when a seek target goes out
            frame = self._wait_for_rx(0.5)
            if (frame is None or self._raw_input_active(seek_input, frame) is not False
                    or self._input_values.get(seek_input) is not False):
                raise EcutError(f'{seek_input} input is active or unavailable before seek')
        self._require_motion_allowed()
        if not self._running or self._state != State.RUNNING:
            raise EcutError('Sensor operation stopped before native target')
        if self._homing_axis is not None:
            self._check_pending_homing_hold()
        packet = build_target_packet(opcode, tuple(value * 65536 for value in targets),
                                     7 if opcode == Cmd.PROBE else axis, flags)
        self._native_motion_active = True
        self._usb.cmd(packet[1], packet[2:])

    def _wait_switch(self, name: str, active: bool, target: list[int], timeout: float) -> EcutRxFrame:
        end = time.monotonic() + timeout + self._config.inputs[name].debounce_ms / 1000
        while time.monotonic() < end:
            self._wait_while_paused()
            frame = self.poll()
            if self._state in (State.ESTOP, State.ERROR) or not self._running:
                raise EcutError('Sensor operation stopped')
            if frame and self._input_values.get(name) is active:
                return frame
            if (frame and list(frame.axis_positions) == target
                    and self._raw_input_active(name, frame) is not active):
                raise EcutError(f'No contact/release: {name} input state {active} not reached')
            time.sleep(0.001)
        raise EcutError(f'timeout waiting for {name} input state {active}')

    def _wait_native_target(self, target: list[int], timeout: float) -> None:
        self._acc.steps = list(target)
        self._wait_for_motion(timeout)
        if not self._running or self._state != State.RUNNING:
            raise EcutError('Sensor operation stopped before target completion')
        self._native_motion_active = False

    def _stop_native_axis(self, axis: int) -> None:
        self._usb.cmd(Cmd.JOG_OFF, bytes(32) + struct.pack('>H', axis))
        frame = self._wait_idle()
        self._native_motion_active = False
        self._acc.steps = list(frame.axis_positions)

    def _set_board_counts(self, target: list[int], mask: int) -> None:
        self._require_motion_allowed()
        if not self._running or self._state != State.RUNNING:
            raise EcutError('Homing stopped before coordinate assignment')
        params = struct.pack('>I6iIH', 0, *target, 0, mask)
        self._last_probe_result = None
        self._usb.cmd(Cmd.SET_POSITION, params)
        self._drain_rx()
        self._acc.steps = list(target)
        self._wait_for_motion(1.0)
        if not self._running or self._state != State.RUNNING:
            raise EcutError('Sensor operation stopped before coordinate confirmation')

    def _sensor_error(self) -> None:
        self._last_probe_result = None
        self._native_motion_active = False
        self._running = False
        self._initialized = False
        if self._state != State.ESTOP:
            self._set_state(State.ERROR)
        try:
            self.stop()
        except EcutError:
            log.exception('Failed to stop sensor operation')

    # ------------------------------------------------------------------
    # Jogging API
    # ------------------------------------------------------------------

    # Native bounded target and stop layouts are known; the continuous jog lifecycle is not implemented.
    # jog_step() uses the verified motion records instead.

    @property
    def jogging(self) -> bool:
        return self._jog_active

    def jog_start(self, axis: int, direction: int = 0, feed_mm_min: Optional[float] = None,
                  *, should_continue: Optional[Callable[[], bool]] = None,
                  max_travel_mm: Optional[float] = None) -> None:
        """Stream on the owning worker; release requests a planned braking tail.

        Direction 0 is positive, 1 negative. The caller must service release or
        provide a live dead-man callback. USB access stays on this calling thread.
        ``max_travel_mm`` caps the table travel; a backlash take-up is not part of it.
        """
        self._require_state(State.IDLE)
        self._require_no_hold()
        self._require_motion_allowed()
        self.forget_settle()   # no settle pause belongs to a jog
        if self._jog_active:
            raise EcutError('A continuous jog is already active')
        self._jog_cancel.clear()
        # the arguments and the feed are checked before the take-up moves the axis
        next(iter_jog_segments(self._config, tuple(self._acc.steps), axis, direction, feed_mm_min, lambda: False,
                               max_travel_mm=max_travel_mm), None)

        def held():
            keep = should_continue is None or should_continue()
            return keep and not self._jog_cancel.is_set() and self._state == State.RUNNING

        # the take-up of a reversal is part of the jog: it ends at the release too
        self._takeup_held = lambda: (should_continue is None or should_continue()) and not self._jog_cancel.is_set()
        self._takeup_cut = False
        # the take-up runs as a RUNNING move: a feed hold (pause) or a release brakes it like the jog itself
        self._set_state(State.RUNNING)
        self._running = True
        takeup_from = self._acc.steps[axis] - self._backlash_offset[axis]
        try:
            self._compensate_jog(axis, direction)
        finally:
            self._takeup_held = None
            self._running = False
        if self._takeup_cut:
            # the hold came after the last take-up record: the measured counts are the end of the take-up
            frame = self._last_rx
            takeup_end = takeup_from + self._backlash_offset[axis]
            if frame is None or frame.axis_positions[axis] != takeup_end:
                self._lose_backlash([axis])   # the take-up did not reach its end: the offset is not known
            if self._state in (State.RUNNING, State.PAUSED):
                self._set_state(State.IDLE)
            return
        # the soft bound of the jog runs on the logical position
        start = tuple(steps - offset for steps, offset in zip(self._acc.steps, self._backlash_offset))
        segments = iter_jog_segments(self._config, start, axis, direction, feed_mm_min, held,
                                     max_travel_mm=max_travel_mm, start_offsets=tuple(self._backlash_offset))
        # Validation and first release check happen before changing state or USB.
        self._set_state(State.RUNNING)
        try:
            first = next(segments, None)
        except Exception:
            if self._state in (State.RUNNING, State.PAUSED):
                self._set_state(State.IDLE)
            raise
        if first is None:
            if self._state in (State.RUNNING, State.PAUSED):
                self._set_state(State.IDLE)
            return
        moved = False
        self._running = self._jog_active = True
        self._traj_id = (self._traj_id + 1) & 0xffffff
        submitted = 0
        started = last_send = last_status = time.monotonic()
        try:
            self._wait_for_motion(timeout=.5)
            self._require_motion_allowed()
            if not self._running or not held():
                return
            started = last_send = last_status = time.monotonic()
            progress_at = None
            measured = tuple(self._acc.steps)

            def check_status(frame):
                nonlocal last_status, progress_at, measured
                now = time.monotonic()
                if frame is not None:
                    last_status = now
                    if not frame.configured or not 7000 < frame.fifo_free <= 12000:
                        raise EcutError('Invalid or backed-up FIFO status during continuous jog')
                    if frame.axis_positions == tuple(self._acc.steps):
                        progress_at = None
                    elif frame.axis_positions != measured or progress_at is None:
                        progress_at = now
                    # Allow captured firmware prefetch plus the bounded RX interval.
                    elif now - progress_at > .25:
                        raise EcutError('No measured position progress during continuous jog')
                    measured = frame.axis_positions
                if now - last_status > .1:
                    raise EcutError('No fresh status during continuous jog')

            pending = first
            while pending is not None and self._running:
                # At most 24 ms submitted ahead of the host clock; never fill the FIFO.
                while submitted * .001 > time.monotonic() - started + .020:
                    if self._planning_checkpoint is not None:
                        self._planning_checkpoint()
                    check_status(self.poll())
                    self._require_motion_allowed()
                    if not self._running:
                        return
                    time.sleep(.001)
                if self._planning_checkpoint is not None:
                    self._planning_checkpoint()
                self._require_motion_allowed()
                if not self._running:
                    return
                if submitted and time.monotonic() - last_send > .024:
                    raise EcutError('Continuous jog stream underrun; reset required')
                chunk = [pending]
                for _ in range(MAX_MOTION_RECORDS_PER_PACKET - 1):
                    value = next(segments, None)
                    if value is None:
                        break
                    chunk.append(value)
                self._require_motion_allowed()
                if not self._running:
                    return
                last_send = time.monotonic()
                self._usb.send_motion([encode_motion_record(self._traj_id, value) for value in chunk])
                if not moved and any(value[axis] for value in chunk):
                    self._travel(axis, (1 if direction == 0 else -1) * (1 if self._axis_scale(axis) > 0 else -1))
                    moved = True
                for value in chunk:
                    self._acc.advance(value)
                submitted += len(chunk)
                if time.monotonic() - last_send > .024:
                    raise EcutError('Continuous jog stream underrun; reset required')
                check_status(self.poll())
                self._require_motion_allowed()
                if not self._running:
                    return
                pending = next(segments, None)
            if self._running:
                self._usb.cmd(Cmd.END_STREAM)
                self._wait_for_motion(timeout=2.0)
        except Exception:
            self._initialized = False
            if self._state != State.ESTOP:
                self._set_state(State.ERROR)
            try:
                self._shutdown(Cmd.STOP)
            except EcutError:
                log.exception('Failed to stop after continuous jog error')
            raise
        finally:
            self._running = self._jog_active = False
            if self._state in (State.RUNNING, State.PAUSED):
                self._set_state(State.IDLE)

    def _compensate_jog(self, axis: int, direction: int) -> None:
        """Before a continuous jog that reverses the axis: the compensation move, then the direction is noted."""
        if type(axis) is not int or not 0 <= axis < 6 or direction not in (0, 1):
            return   # iter_jog_segments refuses it
        scale = self._axis_scale(axis)
        sign = (1 if direction == 0 else -1) * (1 if scale > 0 else -1)
        before = (tuple(self._backlash_dir), tuple(self._backlash_offset))
        after = backlash_reversal(self._config, self._backlash_state(), axis, sign)
        if after.offsets == before[1]:
            return   # no reversal: jog_start notes the direction when the jog moves
        steps = tuple(self._acc.steps)
        target = [None] * 6
        target[axis] = (steps[axis] - before[1][axis]) / scale
        try:
            feed = self._limit_takeup_feed()
            move = LinearMove(tuple(target), feed is None, feed, None, after.offsets, full_acceleration=True)
            segments = plan_path_segments(self._config, steps, [move],
                                          feed_override=self._feed_override, checkpoint=self._planning_checkpoint,
                                          junction_deviation_mm=self._config.junction_deviation_mm,
                                          start_offsets=before[1])
            end = tuple(steps[i] + after.offsets[i] - before[1][i] for i in range(6))
            self._run_action(_PlannedPathAction(steps, end, segments, self._feed_mm_min, before,
                                                (after.dirs, after.offsets)))
        except Exception:
            self._initialized = False
            if self._state != State.ESTOP:
                self._set_state(State.ERROR)
            try:
                self._shutdown(Cmd.STOP)
            except EcutError:
                log.exception('Failed to stop after the backlash move')
            raise

    def jog_stop(self) -> None:
        """Thread-safe release request; the owning worker sends the braking tail."""
        self._jog_cancel.set()

    @contextmanager
    def _leaving_limit(self, axis: int, direction: int):
        """Accept the one active limit input for a jog of its axis away from it; the alarm is set again after it.

        The axis and the side come from the input name. With any other active input, or more than one (a shared
        pin), the way off is not known.
        """
        self._require_connected()
        frame = self._last_rx
        if (self._state != State.ESTOP or self._fault_alarm == 10 or frame is None or frame.estop_active
                or self._input_values.get('ESTOP', False)):
            raise EcutError('Jog off a limit refused: reset first; no E-stop may be active')
        active = self.limits_triggered
        away = 'XYZABC'[axis] + ('_LIMIT_MINUS' if direction == 0 else '_LIMIT_PLUS')
        if active != [away]:
            raise EcutError('Jog refused: active limit %s. Only a jog of that axis away from the switch is '
                            'permitted, and only with one active limit input; else move the axis by hand'
                            % (', '.join(active) or 'none, reset first'))
        self._check_resume_inputs()
        self._limit_off = away
        self._limit_jog = True
        try:
            self.push_config()
            self._confirm_limit_exit_inputs()
            yield
        finally:
            self._limit_off = None
            self._limit_jog = False
            if self._state == State.IDLE:   # the operator resets after the move
                self._fault_alarm = 1
                self._fault_reason = ('Limit input %s is still active: check its side and wiring, then jog again'
                                      % away if self._input_values.get(away, False) else
                                      'Off the limit input %s: reset to continue' % away)
                self.estop()

    def _limit_takeup_feed(self) -> Optional[float]:
        """Feed of a backlash take-up in a limit jog; None: the take-up is a rapid."""
        if not self._limit_jog:
            return None
        # the planner multiplies the feed by the override: the cap is for the speed after it
        return self.LIMIT_OFF_FEED_MM_MIN / max(1.0, self._feed_override)

    def jog_off_limit(self, axis: int, direction: int, feed_mm_min: float,
                      *, should_continue: Optional[Callable[[], bool]] = None) -> None:
        """Continuous jog away from the active limit input, at a low speed."""
        with self._leaving_limit(axis, direction):
            self.jog_start(axis, direction, min(feed_mm_min, self.LIMIT_OFF_FEED_MM_MIN),
                           should_continue=should_continue, max_travel_mm=self.LIMIT_OFF_MAX_MM)

    def step_off_limit(self, axis: int, distance_mm: float, feed_mm_min: float) -> None:
        """One jog step away from the active limit input, at a low speed."""
        if not 0 < abs(distance_mm) <= self.LIMIT_OFF_MAX_MM:
            raise EcutError('Jog off a limit: the step must be at most %g mm' % self.LIMIT_OFF_MAX_MM)
        with self._leaving_limit(axis, 0 if distance_mm > 0 else 1):
            self.jog_step(axis, distance_mm, feed_mm_min)

    def jog_step(self, axis: int, distance_mm: float, feed_mm_min: Optional[float] = None) -> None:
        self._require_connected()
        self._require_no_hold()
        if not (0 <= axis < 6):
            raise ValueError(f'Invalid axis {axis}')
        self._require_state(State.IDLE)
        target: list[Optional[float]] = [None] * 6
        target[axis] = self.logical_position_mm()[axis] + distance_mm
        self._require_motion_allowed()
        # a RUNNING move: a hold, an input and stop() act on it
        self._set_state(State.RUNNING)
        self._running = True
        try:
            self._move_linear(_MoveAction(feed_mm_min is None, True, {axis: target[axis]}, feed_mm_min))
        except Exception:
            self._initialized = False
            if self._state != State.ESTOP:
                self._set_state(State.ERROR)
            try:
                self._shutdown(Cmd.STOP)
            except EcutError:
                log.exception('Failed to stop after jog error')
            raise
        finally:
            self._running = False
            if self._state in (State.RUNNING, State.PAUSED):
                self._set_state(State.IDLE)

    # ------------------------------------------------------------------
    # GCode execution API
    # ------------------------------------------------------------------

    def run_gcode(self, lines: list[str]) -> None:
        """Validate the whole program first (nothing is sent if any line is unsupported), then execute it.

        Modal state starts as: units from config.units_mm (G21 by default), G90, no motion mode, no feed.
        """
        self._require_state(State.IDLE)
        generation = self._stop_generation
        modal = _Modal(units_mm=self._config.units_mm)
        actions = compile_program(lines, modal, checkpoint=self._planning_checkpoint)
        if any(isinstance(action, _ProbeAction) for _, action in actions):
            self._require_sensor_cycle_capture('probing')
            sig = self._config.inputs['PROBE']
            if not sig.enabled or sig.port != 1 or self._config.probe.mode != ProbeMode.TOWARD_WORKPIECE:
                raise EcutError('Probing program requires a configured physical toward-workpiece probe')
        direction = self._spindle_direction
        for lineno, action in actions:
            if self._planning_checkpoint is not None:
                self._planning_checkpoint()
            if isinstance(action, _ManualPauseAction) and action.tool is not None:
                direction = None
            if isinstance(action, _SpindleAction):
                if action.command in (3, 4):
                    direction = 'SPINDLE_CW' if action.command == 3 else 'SPINDLE_CCW'
                elif action.command == 5:
                    direction = None
                try:
                    self._validate_spindle(action.rpm, direction)
                except EcutError as error:
                    raise EcutError(f'line {lineno}: {error}') from error
        actions = self._plan_program_actions(actions)
        if generation != self._stop_generation:
            raise EcutError('Stopped during program planning')
        self._modal = modal
        self._queue_plan(actions)
        self._set_state(State.RUNNING)
        self._running = True
        try:
            if generation != self._stop_generation:
                return  # stopped by the state callback; leave the board idle, not in error
            for _lineno, action in actions:
                if self._stop_requested:
                    self._finish_requested_stop()
                self._apply_hold()
                self._wait_while_paused()
                if not self._running:
                    break
                self._queue_start(action)
                try:
                    self._run_action(action)
                finally:
                    self._queue_finish()
                self._poll()
            if self._state in (State.ESTOP, State.ERROR):
                # an interlock in a hold or between two blocks: the line must not answer `ok`
                raise EcutError(f'Motion stopped in state {self._state.name}')
        except Exception:
            self._running = False
            if self._state != State.ESTOP:
                self._set_state(State.ERROR)
            self._initialized = False
            try:
                self._shutdown(Cmd.STOP)
            except EcutError:
                log.exception('Failed to stop after motion error')
            raise
        finally:
            # an E-stop (or error) that happened during the run is kept
            if self._state in (State.RUNNING, State.PAUSED):
                self._set_state(State.IDLE)
            self._running = False
            if self._stop_requested:  # the run ended before the stop could finish
                self._stop_requested = False
                self.stop_completed = True
            self._queue_clear()

    @staticmethod
    def _empty_queue() -> dict:
        return {'waiting': 0, 'waiting_records': 0, 'unplanned': 0, 'active': 0, 'active_records': 0}

    def queue_state(self) -> dict:
        """Host-side queue of the running run_gcode call, safe to read from any thread.

        blocks_waiting: motion blocks planned but not started. blocks_active: the block being streamed.
        records_unsent: planned 1 ms records of those blocks not yet written to the board; None while a
        block's records are not planned yet (probe-dependent moves). Records already written to the board
        are not counted: the board reports free FIFO units, not a record count.
        """
        with self._queue_lock:
            queue = dict(self._queue)
        if self._state not in (State.RUNNING, State.PAUSED):
            queue = self._empty_queue()
        known = not queue['unplanned'] and queue['active_records'] is not None
        return {'blocks_waiting': queue['waiting'], 'blocks_active': queue['active'],
                'records_unsent': queue['waiting_records'] + queue['active_records'] if known else None}

    @staticmethod
    def _is_block(action) -> bool:
        return isinstance(action, (_PlannedPathAction, _MoveAction))

    def _queue_plan(self, actions) -> None:
        queue = self._empty_queue()
        for _lineno, action in actions:
            if isinstance(action, _PlannedPathAction):
                queue['waiting'] += 1
                queue['waiting_records'] += len(action.segments)
            elif isinstance(action, _MoveAction):
                queue['waiting'] += 1
                queue['unplanned'] += 1
        with self._queue_lock:
            self._queue = queue

    def _queue_start(self, action) -> None:
        if not self._is_block(action):
            return
        planned = isinstance(action, _PlannedPathAction)
        with self._queue_lock:
            queue = self._queue
            queue['waiting'] = max(0, queue['waiting'] - 1)
            if planned:
                queue['waiting_records'] = max(0, queue['waiting_records'] - len(action.segments))
            else:
                queue['unplanned'] = max(0, queue['unplanned'] - 1)
            queue['active'] = 1
            queue['active_records'] = len(action.segments) if planned else None

    def _queue_progress(self, remaining: int) -> None:
        with self._queue_lock:
            if self._queue['active']:
                self._queue['active_records'] = remaining

    def _queue_finish(self) -> None:
        with self._queue_lock:
            self._queue['active'] = 0
            self._queue['active_records'] = 0

    def _queue_clear(self) -> None:
        with self._queue_lock:
            self._queue = self._empty_queue()

    # ------------------------------------------------------------------
    # Spindle API
    # ------------------------------------------------------------------

    def _refuse_unverified(self, what: str) -> None:
        raise EcutError(f'{what} not verified: the command codes are not proven by the DLL evidence')

    def _validate_spindle(self, rpm: float, direction: Optional[str]) -> None:
        self._require_connected()
        self._config.validate()
        spindle = self._config.spindle
        if spindle.control != SpindleControl.PWM:
            raise EcutError(f'S{rpm:g}/M3/M4/M5 require verified PWM/DAC spindle mode')
        if not self._initialized or self._config.to_dict() != self._initialized_config:
            raise EcutError('Spindle requires initialization with the current configuration')
        if (not isinstance(rpm, (int, float)) or isinstance(rpm, bool) or not math.isfinite(rpm)
                or rpm < 0 or rpm > spindle.speed_rpm_max
                or (rpm > 0 and rpm < spindle.speed_rpm_min)):
            raise EcutError('Spindle RPM is outside the configured range')
        if direction is not None:
            signal = self._config.outputs.get(direction)
            if signal is None or not signal.enabled:
                raise EcutError(f'Spindle run output {direction} is not configured')

    def _send_spindle_pwm(self, duty: int) -> None:
        packet = build_spindle_pwm_packet(self._spindle_period_counts, duty)
        self._spindle_pwm_owned = True
        self._usb.cmd(packet[1], packet[2:])

    def _forget_reference_if_moving(self) -> None:
        # a stop without deceleration can lose steps: home the axes again
        # _running alone is no evidence: a dwell, an M0 pause and the end of a drained program keep the board still
        frame = self._last_rx
        if (self._submitting or self._native_motion_active or self._jog_active or frame is None
                or frame.motion_busy or frame.fifo_free != 12000):
            self._homed_axes.clear()
            self._clear_backlash()

    def _shutdown(self, command: Cmd) -> None:
        """Attempt every independent stop write, retaining the initialized pin polarity."""
        self._forget_reference_if_moving()
        if self._stop_requested:  # an abrupt stop ends a pending decelerated stop
            self._stop_requested = False
            self.stop_completed = True
        self._stop_generation += 1
        self._native_motion_active = False
        self._running = False
        self._hold_requested = False   # stop, reset and every fault end the held work
        self._pending_tool_change = None
        self._pause_reason = None
        self._pause_restore = None
        self._hold_spindle = None
        self._spindle_direction = None
        self._spindle_rpm = 0.0
        self._logical_outputs.clear()
        if self._initialized_config is not None:
            outputs = self._initialized_config['outputs']
            self._expected_outputs = sum(1 << pin for pin in {
                sig['pin'] for name, sig in outputs.items()
                if sig['enabled'] and sig['inverted'] and not name.startswith(('STEP_', 'DIR_'))})
        else:
            self._expected_outputs = self._inactive_outputs()
        commands = [(command, b'')]
        if self._spindle_pwm_owned:
            packet = build_spindle_pwm_packet(self._spindle_period_counts, 0)
            commands.append((packet[1], packet[2:]))
        commands.append((Cmd.SET_OUTPUTS, struct.pack('>III', 0, 0xffff, self._expected_outputs)))
        failure = None
        for opcode, params in commands:
            try:
                self._usb.cmd(opcode, params)
            except Exception as error:
                if failure is None:
                    failure = error
        if failure is not None:
            self._initialized = False
            if self._state != State.ESTOP:
                self._set_state(State.ERROR)
            raise failure

    def _check_spindle_interlocks(self) -> None:
        if self._state in (State.ESTOP, State.ERROR):
            raise EcutError('Spindle command interrupted; reset first')

    @property
    def spindle_spinning(self) -> bool:
        """The run output of the spindle is on."""
        return bool(self._logical_outputs.get(self._spindle_direction, False))

    def _held_still(self, frame: Optional[EcutRxFrame]) -> bool:
        """A hold inside a stream has braked to 0 and the board ran all records that it got."""
        return (self._state == State.PAUSED
                and (self._work is None or (self._records is not None and self._records.stopped))
                and self.is_stationary(frame))

    def _spindle_held(self) -> bool:
        return self._state == State.PAUSED or self._hold_requested or self._input_hold()

    def _wait_spindle_release(self, generation: int) -> bool:
        """A spindle word of a running program waits for the end of a hold. False: the program was stopped."""
        self._spindle_waiting = True
        try:
            while self._running and generation == self._stop_generation and self._spindle_held():
                if self._state == State.RUNNING:
                    self.pause()
                self._wait_while_paused()
        finally:
            self._spindle_waiting = False
        self._check_spindle_interlocks()
        return self._running and generation == self._stop_generation

    @property
    def program_spindle_held(self) -> bool:
        """A spindle word of the program waits in a hold: the operator may stop the spindle."""
        return self._spindle_waiting and self._state == State.PAUSED

    def stop_held_program_spindle(self) -> None:
        """M5 in that wait. The program word starts the spindle again at Resume and waits for the spin-up."""
        was_on = any(self._logical_outputs.get(name) for name in ('SPINDLE_CW', 'SPINDLE_CCW'))
        self._spindle_off_outputs()
        if was_on:
            self._spindle_restart_at = time.monotonic() + self._config.spindle.dwell_off_seconds
        self._operator_stopped_spindle = True

    def _spindle_off_outputs(self) -> None:
        self._send_spindle_pwm(0)
        for name in ('SPINDLE_CW', 'SPINDLE_CCW'):
            if self._config.outputs[name].enabled:
                self.set_output(name, False)
        self._spindle_direction = None
        self._spindle_rpm = 0.0

    def _spindle_dwell(self, seconds: float, energized: bool = False) -> None:
        """A feed hold does not end the dwell: the spindle turns and the work pauses after it."""
        generation = self._stop_generation
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self._dwell_service is not None and self._dwell_service():
                self._spindle_off_outputs()
                raise EcutRefused('Spindle command cancelled by stop/reset')
            if self._wait_for_rx(timeout=0.5) is None:
                raise EcutError('No status during spindle dwell')
            self._check_spindle_interlocks()
            if generation != self._stop_generation:
                raise EcutError('Spindle command cancelled by stop/reset')
            if energized and self._spindle_action_active and self._operator_stopped_spindle:
                return
            # an operator command has no program action to pause: the input ends it
            if energized and not self._spindle_action_active and self._input_hold():
                self._spindle_off_outputs()
                raise EcutRefused('Spindle stopped by the feed hold/door input')
            time.sleep(0.001)

    def _apply_spindle(self, rpm: float, direction: Optional[str]) -> None:
        self._validate_spindle(rpm, direction)
        if self._state in (State.ESTOP, State.ERROR):
            raise EcutError('Spindle activation refused until reset')
        activate = bool(rpm) and direction is not None
        program = self._spindle_action_active   # only a program can wait here for the end of a hold
        generation = self._stop_generation
        def check_active_command():
            self._check_spindle_interlocks()
            if generation != self._stop_generation:
                raise EcutError('Spindle command cancelled by stop/reset')

        try:
            frame = self._wait_for_rx(timeout=0.5)
            if frame is None or self._state in (State.ESTOP, State.ERROR):
                raise EcutError('No safe status before spindle command')
            check_active_command()
            previous = self._spindle_direction
            was_running = self._spindle_rpm > 0 and previous is not None
            # A manual command can arrive while the machine moves. A dwell then starves the motion FIFO and
            # leaves the switches of a homing or probing move unwatched, and a stop leaves the tool in the work.
            moving = (self._jog_active or self._native_motion_active
                      or (self._submitting and not self._held_still(frame)))
            if moving and activate and (self._spindle_rpm <= 0 or previous != direction):
                raise EcutRefused('Spindle start or reversal refused while the machine moves')
            if moving and not activate and not program and self.spindle_spinning:
                raise EcutRefused('Spindle stop refused while the machine moves; hold the job first')
            # an operator may start in a feed hold, but not against an input, a tool change or a stop
            blocked = not program and activate and (self._input_hold() or self._pause_reason == 'M6'
                                                    or self._stop_requested)
            if blocked:
                raise EcutRefused('Spindle start refused: door/feed hold input, tool change or stop is active')
            if (not program and self._running and self._state == State.PAUSED
                    and self._pause_reason is None and self._hold_spindle is None):
                self._hold_spindle = (previous if was_running and self.spindle_spinning else None,
                                      self._spindle_rpm)
            if not activate or previous != direction:
                self._spindle_off_outputs()
                if was_running and not moving:
                    self._spindle_dwell(self._config.spindle.dwell_off_seconds)
            if activate:
                if program:
                    self._operator_stopped_spindle = False
                    if not self._wait_spindle_release(generation):
                        return
                elif self._input_hold():
                    raise EcutRefused('Spindle start refused: door or feed hold input is active')
                spin_up = not was_running or previous != direction
                while True:
                    # The M5 callback only cuts power. Count time already spent stopped in the hold.
                    if program and self._operator_stopped_spindle:
                        remaining = self._spindle_restart_at - time.monotonic()
                        if remaining > 0:
                            self._spindle_dwell(remaining)
                            if not self._wait_spindle_release(generation):
                                return
                        spin_up, self._operator_stopped_spindle = True, False
                    check_active_command()
                    duty = round(self._spindle_period_counts * rpm / self._config.spindle.speed_rpm_max)
                    self._send_spindle_pwm(duty)
                    self.set_output(direction, True)
                    check_active_command()
                    if spin_up:
                        self._spindle_waiting = program
                        try:
                            self._spindle_dwell(self._config.spindle.dwell_on_seconds, energized=True)
                        finally:
                            self._spindle_waiting = False
                    if not program:
                        break
                    if not self._operator_stopped_spindle:
                        self._spindle_direction, self._spindle_rpm = direction, rpm    # it turns during the hold
                    if not self._wait_spindle_release(generation):
                        return
                    if not self._operator_stopped_spindle:
                        break
                if not program and self._input_hold():
                    self._spindle_off_outputs()
                    raise EcutRefused('Spindle stopped by the feed hold/door input')
            check_active_command()
            self._spindle_direction = direction
            self._spindle_rpm = rpm
        except EcutRefused:
            raise
        except Exception:
            self._initialized = False
            if self._state != State.ESTOP:
                self._set_state(State.ERROR)
            try:
                self._shutdown(Cmd.STOP)
            except EcutError:
                log.exception('Failed to clear spindle after command error')
            raise

    def spindle_on_cw(self, rpm: float = 0.0) -> None:
        self._apply_spindle(rpm, 'SPINDLE_CW')

    def spindle_on_ccw(self, rpm: float = 0.0) -> None:
        self._apply_spindle(rpm, 'SPINDLE_CCW')

    def spindle_off(self) -> None:
        self._apply_spindle(0.0, None)

    def spindle_speed(self, rpm: float) -> None:
        self._validate_spindle(rpm, self._spindle_direction)
        if self._spindle_direction is None:
            self._spindle_rpm = rpm
        else:
            self._apply_spindle(rpm, self._spindle_direction)

    # ------------------------------------------------------------------
    # Coolant API
    # ------------------------------------------------------------------

    def flood_on(self) -> None:
        self.set_output('FLOOD', True)

    def flood_off(self) -> None:
        self.set_output('FLOOD', False)

    def mist_on(self) -> None:
        self.set_output('MIST', True)

    def mist_off(self) -> None:
        self.set_output('MIST', False)

    # ------------------------------------------------------------------
    # DRO / Position API
    # ------------------------------------------------------------------

    @property
    def position_mm(self) -> list[float]:
        """The logical position (the tool): the board counts without the backlash offset."""
        return self.logical_position_mm()

    @property
    def position_steps(self) -> list[int]:
        return list(self._acc.steps)

    def set_position(self, axis: int, value_mm: float) -> None:
        if not (0 <= axis < 6):
            raise ValueError(f'Invalid axis {axis}')
        ax = self._config.axes[axis]
        if self.connected:
            raise EcutError('Local coordinate changes while connected are refused; preserve measured counts')
        self._acc.steps[axis] = int(round(value_mm * ax.steps_per_mm * self._config.interpolation_factor
                                         * int(ax.direction)))

    def zero_all(self) -> None:
        if self.connected:
            raise EcutError('Local coordinate changes while connected are refused; preserve measured counts')
        self._acc.reset()

    # The GET_DRO/SET_DRO parameter layout and the reply field are UNVERIFIED guesses: both refuse.

    def get_dro(self, index: int) -> float:
        self._refuse_unverified('DRO access')

    def set_dro(self, index: int, value: float) -> None:
        self._refuse_unverified('DRO access')

    # ------------------------------------------------------------------
    # I/O API
    # ------------------------------------------------------------------

    def read_inputs(self) -> dict[str, bool]:
        self._require_connected()
        end = time.monotonic() + 0.5
        expected = {name for name, sig in self._config.inputs.items() if sig.enabled and sig.port == 1}
        while time.monotonic() < end:
            self.poll()
            if expected <= self._input_values.keys():
                return dict(self._input_values)
            time.sleep(0.001)
        return dict(self._input_values)

    def _inactive_outputs(self) -> int:
        return sum(1 << pin for pin in {sig.pin for name, sig in self._config.outputs.items()
                   if sig.enabled and sig.inverted and not name.startswith(('STEP_', 'DIR_'))})

    def set_output(self, name: str, on: bool) -> None:
        self._require_connected()
        sig = self._config.outputs.get(name)
        if sig is None or not sig.enabled or name.startswith(('STEP_', 'DIR_')):
            raise EcutError(f'Output {name!r} is not configured for digital control')
        self._config.validate()
        if not self._initialized or self._config.to_dict() != self._initialized_config:
            raise EcutError('Output requires initialization with the current configuration')
        if on and self._state in (State.ESTOP, State.ERROR):
            raise EcutError('Output activation refused until reset')
        self._logical_outputs[name] = bool(on)
        active = any(self._logical_outputs.get(other, False) for other, alias in self._config.outputs.items()
                     if alias.enabled and alias.pin == sig.pin and not other.startswith(('STEP_', 'DIR_')))
        mask = 1 << sig.pin
        raw = bool(active) != bool(sig.inverted)
        expected = (self._expected_outputs & ~mask) | (mask if raw else 0)
        # This firmware replaces the entire bitmap even with a partial write mask.
        self._usb.cmd(Cmd.SET_OUTPUTS, struct.pack('>III', 0, 0xffff, expected))
        self._expected_outputs = expected
        self._drain_rx()
        end = time.monotonic() + 1.0
        while time.monotonic() < end:
            frame = self.poll()
            if on and self._state in (State.ESTOP, State.ERROR):
                raise EcutError('Output activation interrupted by interlock')
            if frame and frame.outputs == expected:
                return
            time.sleep(0.001)
        if self._state != State.ESTOP:
            self._set_state(State.ERROR)
        self._initialized = False
        try:
            self.stop()
        except EcutError:
            log.exception('Failed to clear outputs after readback error')
        raise EcutError('timeout verifying digital output bitmap')

    def read_output(self, name: str) -> bool:
        sig = self._config.outputs.get(name)
        if sig is None or not sig.enabled or name.startswith(('STEP_', 'DIR_')):
            raise EcutError(f'Output {name!r} is not configured for digital control')
        self._require_connected()
        frame = self._wait_for_rx(timeout=0.5)
        if frame is None:
            raise EcutError('No output status received')
        return bool(frame.outputs & (1 << sig.pin)) != bool(sig.inverted)

    def _update_inputs(self, frame: EcutRxFrame) -> None:
        if frame.subtype == 4:
            self._expansion_inputs = frame.subtype_values[0]
        if frame.subtype == 1:
            self._telemetry['counters'] = tuple(frame.subtype_values)
        elif frame.subtype == 3:
            self._telemetry['spindle_period'] = frame.subtype_values[1]
        elif frame.subtype == 5:
            self._telemetry['identity'] = tuple(frame.subtype_values)
        now = time.monotonic()
        for name, sig in self._config.inputs.items():
            if not sig.enabled or sig.port != 1:
                continue
            if not 0 <= sig.pin < 32:
                raise EcutError('Input pin outside 0..31')
            bank = frame.inputs_0_15 if sig.pin < 16 else self._expansion_inputs
            if bank is None:
                continue
            active = bool(bank & (1 << (sig.pin % 16))) == (sig.polarity == SignalPolarity.ACTIVE_HIGH)
            pending, since = self._input_pending.get(name, (active, now))
            if active != pending:
                pending, since = active, now
            self._input_pending[name] = (pending, since)
            # Fault activation is immediate; release and ordinary changes debounce.
            immediate_fault = active and (name == 'ESTOP' or '_LIMIT_' in name)
            if sig.debounce_ms == 0 or immediate_fault or now - since >= sig.debounce_ms / 1000:
                self._input_values[name] = active

    @property
    def logical_inputs(self) -> dict[str, bool]:
        """The debounced input signals as the interlocks use them (no USB access)."""
        return self._input_values.copy()

    @property
    def telemetry(self) -> dict:
        return dict(self._telemetry)

    # ------------------------------------------------------------------
    # Feed override API
    # ------------------------------------------------------------------

    @property
    def feed_override(self) -> float:
        return self._feed_override

    @feed_override.setter
    def feed_override(self, value: float) -> None:
        if not math.isfinite(value):
            raise ValueError('Feed override must be finite')
        safety = self._config.safety
        self._feed_override = max(safety.min_feedrate_override_pct / 100.0,
                                  min(safety.max_feedrate_override_pct / 100.0, value))

    @property
    def rate_limit(self) -> float:
        return self._rate_limit

    @rate_limit.setter
    def rate_limit(self, value: float) -> None:
        if not math.isfinite(value):
            raise ValueError('Rate limit must be finite')
        self._rate_limit = max(0.1, min(1.0, value))

    # ------------------------------------------------------------------
    # Status / diagnostics API
    # ------------------------------------------------------------------

    @property
    def last_rx_frame(self) -> Optional[EcutRxFrame]:
        return self._last_rx

    @property
    def estop_active(self) -> bool:
        return self._state == State.ESTOP or (
            self._last_rx is not None and self._last_rx.estop_active
        )

    @property
    def limits_triggered(self) -> list[str]:
        return [name for name, active in self._input_values.items() if active and '_LIMIT_' in name]

    def poll(self) -> Optional[EcutRxFrame]:
        if not self._usb.is_open:
            return None
        try:
            frame = self._usb.poll()
            if frame:
                if not frame.crc_valid:
                    raise EcutUsbError('Invalid RX CRC')
                if not frame.configured and self._initialized:
                    self._initialized = False
                    self._last_probe_result = None
                    self._homed_axes.clear()
                    self._clear_backlash()
                    self._fault_reason = 'Board status is no longer configured; initialize again'
                    if self._state != State.ESTOP:
                        self._set_state(State.ERROR)
                    self._shutdown(Cmd.STOP)
                self._last_rx = frame
                self._silent_since, self._silent_polls = None, 0
                self._note_work(frame)
                self._update_inputs(frame)
                self._check_interlocks(frame)
                if frame.estop_active and self._state != State.ESTOP:
                    self._fault_alarm = 10
                    self._fault_reason = 'The board reports an active E-stop'
                    self.estop()
                if self._on_rx:
                    self._on_rx(frame)
            elif self._initialized:
                self._check_silence()
            return frame
        except Exception:
            if self._usb.is_open:
                self._initialized = False
                if self._state != State.ESTOP:
                    self._set_state(State.ERROR)
                try:
                    self._shutdown(Cmd.STOP)
                except EcutError:
                    log.exception('Failed to clear spindle after status error')
            raise

    def _check_silence(self) -> None:
        """The board reports about 140 times a second, also when it stands. No report for 3 s is a lost link.

        Only polls that find nothing count: the host can be busy for longer than 3 s (planning), and the reports of
        that time wait in the USB queue. A pause of the host itself (a stall, a sleep of the PC) starts the time again.
        """
        now = time.monotonic()
        if self._silent_since is None or now - self._silent_last > 0.5:
            self._silent_since, self._silent_polls = now, 0
        self._silent_last = now
        self._silent_polls += 1
        if self._silent_polls >= 50 and now - self._silent_since >= self.SILENCE_LIMIT_S:
            self._silent_since, self._silent_polls = None, 0
            self._fault_reason = ('No status report from the board for %g s. The machine state is not known: '
                                  'check it, then connect again' % self.SILENCE_LIMIT_S)
            raise EcutUsbError(self._fault_reason)

    def _check_interlocks(self, frame: EcutRxFrame) -> None:
        if self._state in (State.DISCONNECTED, State.ESTOP, State.ERROR):
            return
        safety = self._config.safety
        emergency = self._input_values.get('ESTOP', False)
        if safety.estop_input_enabled:
            pin = safety.estop_input_pin
            bank = frame.inputs_0_15 if pin < 16 else self._expansion_inputs
            if bank is not None:
                emergency |= bool(bank & (1 << (pin % 16))) == (safety.estop_polarity == SignalPolarity.ACTIVE_HIGH)
        limits = self.limits_triggered
        if self._limit_off is not None:
            if self._input_values.get(self._limit_off) is False:
                self._limit_off = None      # released: it protects again
            else:
                limits = [name for name in limits if name != self._limit_off]
        if self._homing_axis is not None:
            shared = self._shared_home_limit(self._homing_axis)
            limits = [name for name in limits if name != shared]
        if emergency or limits:
            self._fault_reason = 'Emergency input' if emergency else 'Limit input: ' + ', '.join(limits)
            self._fault_alarm = 10 if emergency else 1
            self.estop()
            return
        # an input holds a running machine only; an idle one is not latched by a passing signal
        if self._state == State.RUNNING and (
                (safety.feed_hold_on_door_open and self._input_values.get('DOOR', False))
                or self._input_values.get('FEED_HOLD', False)):
            self.pause()

    @property
    def fault_reason(self) -> Optional[str]:
        return self._fault_reason

    @property
    def fault_alarm(self) -> int:
        """Alarm code of the last fault: 10 = E-stop input, 1 = limit input or a cause that is not tracked."""
        return self._fault_alarm

    @property
    def active_pins(self) -> str:
        """Letters of the active inputs for the status report: X Y Z A limits, P probe, E E-stop."""
        pins = {name[0] for name in self.limits_triggered if name[0] in 'XYZA'}
        if self._input_values.get('PROBE', False):
            pins.add('P')
        if self._input_values.get('ESTOP', False) or (self._state == State.ESTOP and self._fault_alarm == 10):
            pins.add('E')
        return ''.join(sorted(pins))

    def config_summary(self) -> str:
        return self._config.summary()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _set_state(self, s: State) -> None:
        if s != self._state:
            old = self._state
            if old == State.PAUSED and self._pause_started is not None:
                self._paused_seconds += time.monotonic() - self._pause_started
                self._pause_started = None
            if s == State.PAUSED:
                self._pause_started = time.monotonic()
            self._state = s
            if s == State.IDLE:   # the path is done: the board holds the end offsets
                self._backlash_events, self._backlash_reached, self._backlash_last = {}, {}, {}
            log.info('State: %s -> %s', old.name, s.name)
            if self._on_state_change:
                self._on_state_change(s)

    def _require_connected(self) -> None:
        if not self._usb.is_open:
            raise EcutError('Not connected')

    def _require_state(self, expected: State) -> None:
        if self._state != expected:
            raise EcutError(f'Expected state {expected.name}, got {self._state.name}')

    def _require_sensor_cycle_capture(self, feature: str) -> None:
        # The cycles are not verified on hardware: the owner turns each one on in E-Cut hardware > Not verified.
        if not self._config.unverified.to_dict()[feature]:
            raise EcutError(f'{_UNVERIFIED_NAMES[feature]} is not verified on hardware. '
                            'Turn it on in E-Cut hardware > Not verified.')

    def _require_motion_allowed(self) -> None:
        if self._state in (State.ESTOP, State.ERROR):
            raise EcutError(f'Motion refused in state {self._state.name}, reset() first')
        self._require_connected()
        if self._config.motion_period_s != 0.001:
            raise EcutError('motion timing is not configured/verified: require 0.001 s records')
        if not self._initialized:
            raise EcutError('Motion requires initialization via push_config()')
        if self._initialized_config is not None and self._config.to_dict() != self._initialized_config:
            raise EcutError('Configuration changed; initialize again before motion')
        self.encode_config()

    def _submit_segments(self, segments: list[list[int]]) -> None:
        """Send segment deltas as motion records, at most MAX_MOTION_RECORDS_PER_PACKET per packet.

        A feed hold brakes along the same path at the configured deceleration and then waits;
        resume accelerates again. The records already in the board FIFO run before the braking starts.
        """
        per_packet = max(1, MAX_MOTION_RECORDS_PER_PACKET)
        in_run = self._running
        self._traj_id = (self._traj_id + 1) & 0xFFFFFF
        if self._last_rx is not None and (self._last_rx.aux_u32 & 0xFFFFFF) == self._traj_id:
            self._traj_id = (self._traj_id + 1) & 0xFFFFFF  # the number of a path of an earlier connection
        self._work = None
        records = _HoldableRecords(segments, self._config, lambda: self._state == State.PAUSED,
                                    lambda: self._rate_limit)
        self._records = records
        packet = 0
        sent = 0
        first_record_time = None
        paused_seconds = 0.0
        self._streaming = in_run  # request_stop() brakes only while records are streamed
        self._submitting = True
        try:
            while True:
                if self._stop_deadline_passed():
                    self._abort_requested_stop()
                    return
                # Native FUN_100082f0 gates up to two four-record reports on >7000 free.
                if packet % 2 == 0 and not self._wait_for_stream_space(in_run, records):
                    return
                if records.stopped and self._takeup_held is not None:
                    break   # the take-up braked to 0 by a hold or release: it is not resumed
                # before the first record nothing moves: wait here, a braking ramp would start the motion
                if records.stopped or (first_record_time is None and self._takeup_held is None
                                       and self._state == State.PAUSED):
                    paused_from = time.monotonic()
                    self._wait_while_paused()
                    paused_seconds += time.monotonic() - paused_from
                self._require_motion_allowed()
                if in_run and not self._running:
                    return  # stop() during the run: do not send the rest of this move
                if self._takeup_held is not None:
                    if not self._takeup_held() and self._state == State.RUNNING:
                        self._set_state(State.PAUSED)   # jog release: brake like a feed hold
                    if self._state == State.PAUSED:
                        self._takeup_cut = True   # hold or release during the backlash take-up
                chunk = records.take(per_packet)
                if not chunk:
                    if records.done:
                        break
                    continue  # held: nothing to send until resume
                if first_record_time is None:
                    first_record_time = time.monotonic()
                    self._work = {'start': tuple(self._acc.steps), 'ready': 0.0, 'seen': False}
                self._work['ready'] = (max(self._work['ready'], time.monotonic())
                                       + self.MIN_RECORD_S * len(chunk))
                self._usb.send_motion([encode_motion_record(self._traj_id, tuple(deltas)) for deltas in chunk])
                sent += len(chunk)
                for deltas in chunk:
                    self._acc.advance(deltas)
                self._queue_progress(records.remaining)
                packet += 1
                self.poll()
            self._require_motion_allowed()
            if in_run and not self._running:
                return
            self._usb.cmd(Cmd.END_STREAM)
            # the board runs 1 record per ms; the records of this stream may still be in its FIFO
            pending_seconds = 0.0
            if first_record_time is not None:
                pending_seconds = max(0.0, sent * 0.001 - (time.monotonic() - first_record_time) + paused_seconds)
            self._wait_for_motion(timeout=2.0 + pending_seconds)
        except Exception:
            # A failed write or drain can leave records in flight despite an older idle report.
            if first_record_time is not None:
                self._forget_reference_if_moving()
            raise
        finally:
            self._streaming = False
            self._submitting = False
            self._work = None

    def _poll_latest(self) -> Optional[EcutRxFrame]:
        """Read all queued status reports; the newest one tells the real FIFO space."""
        latest = self.poll()
        if latest is None or not isinstance(self._usb, EcutUsb):
            return latest
        for _ in range(64):
            frame = self.poll()
            if frame is None:
                break
            latest = frame
        return latest

    def _stop_deadline_passed(self) -> bool:
        return self._stop_requested and time.monotonic() >= self._stop_deadline

    def _wait_for_stream_space(self, in_run: bool, records=None) -> bool:
        start = time.monotonic()
        paused = self._paused_seconds
        while time.monotonic() - start - (self._paused_seconds - paused) < 0.5:
            if self._stop_deadline_passed():
                self._abort_requested_stop()
                return False
            if (records is None or records.stopped) and self._takeup_held is None:
                self._wait_while_paused()
            self._require_motion_allowed()
            if in_run and not self._running:
                return False
            frame = self._poll_latest()
            if self._state in (State.ESTOP, State.ERROR):
                raise EcutError(f'Motion stopped in state {self._state.name}')  # an interlock, not a normal stop
            if in_run and not self._running:
                return False
            if frame is not None:
                if not frame.configured or not 0 <= frame.fifo_free <= 12000:
                    raise EcutError('Invalid FIFO status while streaming motion')
                if frame.fifo_free > 7000:
                    return True
            time.sleep(0.001)
        raise EcutError('Timeout waiting for fresh FIFO status while streaming motion')

    def _exec_line(self, line: str) -> None:
        """Validate and execute one line against the current modal state (comments and blank lines are skipped)."""
        modal, actions = _compile_line(line, 1, self._modal)
        self._modal = modal
        for action in actions:
            self._run_action(action)

    def _run_action(self, action) -> None:
        if action == 'stop':
            self.stop()
        elif isinstance(action, _ToolSelectAction):
            self._selected_tool = action.tool
        elif isinstance(action, _ManualPauseAction):
            self._manual_pause(action)
        elif isinstance(action, _DwellAction):
            self._dwell(action.seconds)
        elif isinstance(action, _SpindleAction):
            self._spindle_action_active = True
            try:
                callback = self._spindle_action_callback
                if callback is not None:
                    action = callback(action)
                if action.command == 3:
                    self.spindle_on_cw(action.rpm)
                elif action.command == 4:
                    self.spindle_on_ccw(action.rpm)
                elif action.command == 5:
                    self.spindle_off()
                else:
                    self.spindle_speed(action.rpm)
            finally:
                self._spindle_action_active = False
        elif isinstance(action, _PlannedPathAction):
            self._require_motion_allowed()
            if (tuple(self._acc.steps) != action.start_steps
                    or (tuple(self._backlash_dir), tuple(self._backlash_offset)) != action.backlash_start):
                raise EcutError('Position changed since path preflight')
            if (len(action.segments) and not action.segments.blocks[0].rapid
                    and not self._settle_after_rapid()):
                return
            self._feed_mm_min = action.feed_mm_min
            changed = set(action.backlash_changed) | {
                i for i in range(6) if action.backlash_end[1][i] != action.backlash_start[1][i]}
            self._backlash_dir[:], self._backlash_offset[:] = action.backlash_end
            self._backlash_events = _reversal_events(action.segments, action.backlash_start[1])
            self._backlash_reached = {}
            # the board is at the path start until the first frame of the path: the base of the first move
            self._backlash_last = {axis: action.segments.blocks[0].start_steps[axis] for axis in self._backlash_events}
            if len(action.segments):
                was_running = self._running
                try:
                    self._backlash_pending |= changed
                    self._submit_segments(action.segments)
                except BaseException:
                    self._lose_backlash(changed)
                    raise
                if not self._stop_requested and (self._running or not was_running):
                    self._backlash_pending -= changed
                    self._settle_pending = action.segments.blocks[-1].rapid
        elif isinstance(action, _ProbeAction):
            if not self._settle_after_rapid():
                return
            axis, value = next(iter(action.words.items()))
            distance = value - self.logical_position_mm()[axis] if action.absolute else value
            self._probe_sensor(axis, distance, action.feed_mm_min / 60.0)
        else:
            self._move_linear(action)

    def _plan_linear_actions(self, actions, start_steps, backlash=None) -> _PlannedPathAction:
        """``backlash``: (directions, offsets) at the start; default the present ones.

        The moves are planned on the logical position (``virtual``); ``apply_backlash`` turns them into board
        moves with the compensation of each reversal.
        """
        self._require_motion_allowed()
        dirs, offsets = backlash or (tuple(self._backlash_dir), tuple(self._backlash_offset))
        virtual = _StepAccumulator(self._config)
        virtual.steps = [start_steps[i] - offsets[i] for i in range(6)]
        moves = []
        feeds = []
        override = self._feed_override
        takeup_feed = None
        for index, (lineno, action) in enumerate(actions):
            if self._planning_checkpoint is not None:
                self._planning_checkpoint()
            override = self._feed_override
            current = virtual.position_mm()
            target = [None] * 6
            for axis, value in action.words.items():
                target[axis] = value if action.absolute else current[axis] + value
            try:
                total = virtual.total_deltas(target)
            except (OverflowError, ValueError) as error:
                raise EcutError(f'line {lineno}: target exceeds the board position range') from error
            # G20: only a move with a real X, Y or Z displacement has its feed in inch/min; else degrees/min
            linear = any(total[:3])
            feed = action.feed_mm_min if linear or action.angular_feed is None else action.angular_feed
            if self._limit_jog:
                # The recovery step and its take-up use the same override, after realtime updates.
                takeup_feed = self.LIMIT_OFF_FEED_MM_MIN / max(1.0, override)
                feed = min(feed, takeup_feed)
            feeds.append(feed)
            moves.append(LinearMove(tuple(target), action.rapid, feed, action.corner_deviation_mm,
                                    reduced_rapid=action.reduced_rapid, source=index))
            virtual.advance(total)
        moves, end = apply_backlash(moves, BacklashState(tuple(start_steps), tuple(dirs), tuple(offsets)), self._config,
                                    takeup_feed_mm_min=takeup_feed)
        segments = plan_path_segments(self._config, tuple(start_steps), moves, feed_override=override,
                                      junction_deviation_mm=self._config.junction_deviation_mm,
                                      checkpoint=self._planning_checkpoint, start_offsets=tuple(offsets))
        target_steps = tuple(virtual.steps[i] + end.offsets[i] for i in range(6))
        changed = set()
        previous = tuple(offsets)
        for move in moves:
            if move.offset_counts is not None:
                changed.update(i for i in range(6) if move.offset_counts[i] != previous[i])
                previous = move.offset_counts
        return _PlannedPathAction(tuple(start_steps), target_steps, segments, feeds[-1],
                                  (tuple(dirs), tuple(offsets)), (end.dirs, end.offsets), frozenset(changed))

    def _plan_program_actions(self, actions):
        """Preflight known paths; probe-dependent moves use confirmed runtime counts."""
        planned = []
        pending = []
        position = tuple(self._acc.steps)
        backlash = (tuple(self._backlash_dir), tuple(self._backlash_offset))
        position_unknown = False

        def flush():
            nonlocal position, backlash
            if pending:
                path = self._plan_linear_actions(pending, position, backlash)
                cuts = self._settle_cuts(path)
                if not cuts:
                    planned.append((pending[0][0], path))
                    position, backlash = path.target_steps, path.backlash_end
                else:
                    # each part is its own path, so the pause runs between them; the path stops there already
                    for first, end in zip([0, *cuts], [*cuts, len(pending)]):
                        path = self._plan_linear_actions(pending[first:end], position, backlash)
                        planned.append((pending[first][0], path))
                        position, backlash = path.target_steps, path.backlash_end
                pending.clear()

        for lineno, action in actions:
            if self._planning_checkpoint is not None:
                self._planning_checkpoint()
            if type(action) is _MoveAction:
                if position_unknown:
                    # Probe hit and retract counts are only known during execution.
                    planned.append((lineno, action))
                    continue
                # X Y Z moves join one blended path, with A as a fourth axis; a move of the rotary axes alone
                # keeps its own path
                if all(axis < 4 for axis in action.words) and any(axis < 3 for axis in action.words):
                    pending.append((lineno, action))
                else:
                    flush()
                    path = self._plan_linear_actions([(lineno, action)], position, backlash)
                    planned.append((lineno, path))
                    position, backlash = path.target_steps, path.backlash_end
            else:
                flush()
                planned.append((lineno, action))
                if isinstance(action, _ProbeAction):
                    position_unknown = True
        flush()
        return planned

    def _settle_cuts(self, path: _PlannedPathAction) -> list[int]:
        """Indices of the source moves where a feed move follows a rapid that stops inside the path."""
        if not self._config.rapid_settle_ms or not len(path.segments):
            return []
        blocks = path.segments.blocks
        return [block.source for before, block in zip(blocks, blocks[1:])
                if before.rapid and not block.rapid and before.exit_speed_mm_s == 0]

    def _move_linear(self, action: _MoveAction) -> None:
        path = self._plan_linear_actions([(0, action)], tuple(self._acc.steps))
        self._run_action(path)

    def _poll(self) -> None:
        self.poll()

    def _wait_for_rx(self, timeout: float = 1.0) -> Optional[EcutRxFrame]:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            frame = self._poll_latest()
            if frame:
                return frame
            time.sleep(0.001)
        return None

    def _drain_rx(self) -> None:
        if isinstance(self._usb, EcutUsb):
            for _ in range(512):
                if self.poll() is None:
                    return
            raise EcutError('Cannot drain queued HID status')

    def _wait_idle(self, interlock: bool = False) -> EcutRxFrame:
        """``interlock``: a board that stays stopped with its E-stop bit set is an interlock, not a fault."""
        end = time.monotonic() + 2.0
        self._drain_rx()
        pressed = False
        while time.monotonic() < end:
            frame = self.poll()
            if frame:
                pressed = False
                if (not frame.motion_busy and frame.fifo_free == 12000
                        and frame.outputs == self._expected_outputs):
                    if not frame.estop_active:
                        return frame
                    pressed = True
            time.sleep(0.001)
        if pressed and interlock:
            self._fault_alarm = 10
            self._fault_reason = 'The board reports an active E-stop'
            self._set_state(State.ESTOP)
            raise EcutInterlocked('Initialization refused: the board reports an active E-stop')
        raise EcutError('timeout waiting for stopped board with inactive outputs')

    def _wait_for_motion(self, timeout: float = 30.0) -> None:
        """Require measured target counts, configured idle state and drained FIFO."""
        end = time.monotonic() + timeout
        # a requested stop has its own deadline: it never ends in the timeout error below
        while time.monotonic() < (self._stop_deadline if self._stop_requested else end):
            if self._state in (State.ESTOP, State.ERROR):
                raise EcutError('E-stop/error while waiting')
            frame = self._poll_latest()  # an old report in the USB queue can show an earlier stop of this path
            if self._state in (State.ESTOP, State.ERROR):
                raise EcutError('E-stop/error while waiting')
            if frame and frame.estop_active:
                raise EcutError('E-stop while waiting')
            if self._stop_requested:
                if self.is_stationary(frame):
                    self._finish_requested_stop()
                    return
            elif (frame and frame.configured and not frame.motion_busy
                    and frame.outputs == self._expected_outputs and frame.fifo_free == 12000
                    and self._at_target_counts(frame) and self._work_ran()):
                return
            time.sleep(0.001)
        if self._stop_requested:
            self._abort_requested_stop()
            return
        frame = self._last_rx
        if self._work is not None and frame is not None and self._at_target_counts(frame) and not self._work_ran():
            raise EcutError('The board did not show that it ran this path; check the machine position')
        raise EcutError(f'timeout after {timeout} s waiting for measured motion target')
