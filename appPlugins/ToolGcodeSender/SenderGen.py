# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     10/16/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################
"""Job preparation of the GRBL Sender: the lines that are streamed."""

import bisect
import dataclasses
import math
import re
import gettext
import builtins
from types import SimpleNamespace

from appCommon.machine_profile.correct import MARKER_RE
from appCommon.machine_profile.motion import _grbl_number
from appPlugins.Common.grbl.grbl_client import validate_stream_lines, GRBL_RX_BUFFER, GRBL_MAX_LINE, M6_WORD_RE
from appPlugins.ToolGcodeSender import SenderEstimate
from appPlugins.Common.gcode_arcs import arcs_need_live_modes, split_arcs
from appPlugins.Common.gcode_segment import (
    _ModalState, _WORD_RE, _words, _fmt, ambiguous_block, parse_toolpath)

_COMMENT_PAREN_RE = re.compile(r'\([^)]*\)')
# a word starts at its letter, also after a number (N10M1, G1X2M01), as in _words()
_OPTIONAL_STOP_RE = re.compile(r'M\s*\+?\s*(?:0\s*)*1(?:\s*\.(?:\s*0)*)?(?!\s*[0-9.])', re.IGNORECASE)
_ = builtins.__dict__.get('_', gettext.gettext)


def clean_lines_numbered(text, keep_markers=False, optional_stop=False, block_delete=True):
    """
    Make the stream lines out of G-code text: remove the comments ('(...)' and
    ';...'), the '%' lines and the empty lines; strip the spaces.

    :param text: G-code text.
    :param keep_markers: keep the machine profile markers '(MP:FIXED BEGIN <role>)' / '(MP:FIXED END)' as lines
        (the levelling passes them through; the final clean removes them).
    :param optional_stop: the M1 word becomes M0 (a stop); off, the M1 word is removed.
    :param block_delete: a line that starts with '/' is skipped; off, the '/' is removed and the line stays.
    :return: list of (source line number, str). The source line number is 1-based.
    """
    result = []
    # U+FEFF (a BOM of the file, or a stray one) is not G-code: the port must not get its bytes
    for number, raw in enumerate((text or '').replace('﻿', '').splitlines(), start=1):
        if keep_markers and MARKER_RE.match(raw):
            result.append((number, raw.strip()))
            continue
        # a TAB and a no-break space (G-code of other CAM programs) are white space
        line = _strip_comments(raw.replace('\t', ' ').replace(' ', ' ')).strip()
        if line.startswith('/'):
            if block_delete:
                continue
            line = line[1:].strip()
        line = _OPTIONAL_STOP_RE.sub('M0' if optional_stop else '', line).strip()
        # '%' and '%O1234' (the tape mark and the program name) are no G-code
        if not line or _TAPE_MARK_RE.fullmatch(line):
            continue
        result.append((number, line))
    return result


_TAPE_MARK_RE = re.compile(r'%\s*(?:O\s*\d+)?', re.IGNORECASE)


def _strip_comments(raw):
    """The line without its '(...)' comments (also nested ones) and its ';' comment. An unclosed '(' stays as
    '(' and a stray ')' stays: bad_comment_line() finds them."""
    kept, depth = [], 0
    for char in raw:
        if char == '(':
            depth += 1
        elif char == ')' and depth:
            depth -= 1
        elif depth == 0:
            if char == ';':
                break
            kept.append(char)
    return ''.join(kept) + ('(' if depth else '')


def bad_comment_line(numbered):
    """:return: the source line number of the first clean line with a '(', ')' or '%' left (an unclosed comment,
    a stray ')' or a '%' mark with other text), or None. The marker lines of a fixed sequence are no fault."""
    for number, line in numbered:
        if any(char in line for char in '()%') and not MARKER_RE.match(line):
            return number
    return None


def system_command_line(numbered):
    """:return: the source line number of the first clean line that starts with '$' (a controller command such as
    $SLP, $H, $X or $RST: it is no G-code and a job never sends it), or None."""
    for number, line in numbered:
        if line.startswith('$'):
            return number
    return None


def _system_command_error(number):
    return _("Line %d of the G-code is a controller command ($...). A job sends only G-code. "
             "The job was not made.") % number


def _comment_error(number):
    return _("Line %d of the G-code has an unclosed comment, a stray ')' or a '%%' mark. "
             "The job was not made.") % number


def has_control_text(lines, native):
    """
    The rule of a Start and of the Simulation for a job line: no system command and no real-time control.

    :param native: True for a serial controller (ASCII only), False for the E-Cut adapter
    """
    return any(ord(char) < 32 or 0x7f <= ord(char) <= 0xa1 or char in '$!?~' or (native and not char.isascii())
               for line in lines for char in line)


def control_text_error():
    return _('Job source contains a system or real-time command. Use operator controls outside the job.')


def _is_block_deleted(raw):
    """True for a line that starts with '/' (after the comments)."""
    return _COMMENT_PAREN_RE.sub('', raw).split(';', 1)[0].strip().startswith('/')


def clean_lines(text):
    """
    Make the stream lines out of G-code text: remove the comments ('(...)' and
    ';...'), the '%' lines and the empty lines; strip the spaces.

    :param text: G-code text.
    :return: list of str.
    """
    return [line for _number, line in clean_lines_numbered(text)]


def display_lines(lines, units, arc_segment, decimals, split_for_display):
    """
    The lines for the 3D display. In the mode "send" for arcs, the stream holds the arcs: a copy is split
    for the display only, and each display line maps to its stream line.

    :param split_for_display: False when the stream lines are the display lines already
    :return: (lines, stream_index, chord_lines). stream_index[i] is the stream line index of lines[i]
        (None: lines[i] is the stream line i). chord_lines: the stream line indexes of the arcs that
        could not be split: the display draws their chords in grey.
    """
    lines = preview_lines(lines, units, decimals)
    if not split_for_display:
        return lines, None, ()
    lines, _count, source_index, unsplit = split_arcs(list(lines), units, arc_segment, decimals=decimals)
    return lines, source_index, unsplit


@dataclasses.dataclass
class JobStart:
    """The complete controller state at the job start. A field that the controller did not report is None.

    `pos` (X, Y, Z work position) and `feed` are in `units` ('MM' or 'IN', the program units); `dist` is 90/91,
    `motion` 0..3, `feed_mode` 93/94/95, `plane` 17..19, `wcs` 54..59 (59.1..59.3), `spindle` 3/4/5.
    """
    pos: tuple = None
    units: str = None
    dist: int = None
    motion: int = None
    feed_mode: int = None
    plane: int = None
    wcs: float = None
    feed: float = None
    spindle: int = None
    speed: float = None
    coolant: tuple = ()
    arc_abs: bool = False       # G90.1 (GRBL and grblHAL have only G91.1 and report no arc mode)

    @classmethod
    def from_live(cls, work_pos, units, modal, feed=None, spindle=None, speed=None, coolant=()):
        """Build it from a status report and the dict of `parse_grbl_modal`."""
        def number(word, prefix):
            return float(word[len(prefix):]) if word else None

        def whole(value):
            return None if value is None else int(value)

        wcs = number(modal.get('wcs'), 'G')
        return cls(pos=tuple(work_pos), units=units,
                   dist=whole(number(modal.get('distance_mode'), 'G')),
                   motion=whole(number(modal.get('motion_mode'), 'G')),
                   feed_mode=whole(number(modal.get('feed_mode'), 'G')),
                   plane=whole(number(modal.get('plane'), 'G')),
                   wcs=wcs, feed=feed, spindle=spindle, speed=speed, coolant=tuple(sorted(coolant)),
                   arc_abs=modal.get('arc_mode') == 'G90.1')


class FinishedLines:
    """
    The lines of a GRBL or grblHAL job whose motion has certainly ended. An `ok` means only that the line is in the
    planner. The number of moves that did not end yet is at most the planner blocks in use (Bf: of the status; the
    whole planner without Bf:) and the segment buffer of the stepper: a block leaves the planner before its last
    segments run. The count goes back over so many moves from the last acknowledged line.

    Only a line that surely fills a block counts as a move, so the answer can be too early, never too late.
    With an unknown distance mode (no `start`), no line counts until the program sets G90 or G91.
    """
    # words that change the frame, or that move by a path which the words do not give: the position is not known then
    _FRAME_CODES = frozenset((10, 20, 21, 28, 28.1, 30, 30.1, 43.1, 49, 53, 54, 55, 56, 57, 58, 59, 59.1, 59.2, 59.3,
                              90, 91, 92, 92.1))

    def __init__(self, lines, planner, segments, settings=None, start=None):
        """
        :param planner:  the planner blocks of the controller.
        :param segments: the size of its step segment buffer.
        :param settings: the `$` settings, for the steps/mm of $100 to $102.
        :param start:    the JobStart before the first line, or None.
        """
        self.lines, self.planner, self.segments = lines, planner, segments
        settings = settings or {}
        # a move of 1 step is a block; an axis with an unknown resolution gives no move
        resolution = {axis: float(settings.get(100 + i) or 0) for i, axis in enumerate('XYZ')}
        self._step = {axis: 1.01 / value if value > 0 else math.inf for axis, value in resolution.items()}
        self._relative = None if start is None or start.dist is None else start.dist == 91     # None: unknown
        self._factor = 25.4 if start is not None and start.units == 'IN' else 1.0
        self._motion = 0
        self._pos, self._ref = {}, {}
        self._moves = [0]       # [i]: the moves that the first i lines surely make; made as the lines are acknowledged

    def count(self, acknowledged, free=None, idle=False):
        """
        :param acknowledged: the lines with an `ok`.
        :param free: the free planner blocks of a status report, or None.
        :param idle: the controller reported Idle.
        :return: the number of lines that have certainly ended.
        """
        while len(self._moves) <= acknowledged:
            self._moves.append(self._moves[-1] + self._is_move(self.lines[len(self._moves) - 1]))
        waiting = self.planner
        if free is not None:
            self.planner = max(self.planner, free)
            waiting = self.planner - free
            if idle and not waiting:
                return acknowledged
        moves = self._moves
        return max(0, bisect.bisect_left(moves, moves[acknowledged] - waiting - self.segments, 0, acknowledged) - 1)

    def _is_move(self, line):
        """1 if the tool is 1 step or more away from the place of the last counted line, else 0."""
        # GRBL removes spaces and comments before reading numbers (X10 0 is X100).
        words = _code_words(line)
        if any(k == 'M' and v in (2, 30) for k, v in words):
            self._relative = None
            self._pos, self._ref = {}, {}
            return 0
        codes = [value for letter, value in words if letter == 'G']
        for code in codes:
            if code in (0, 1, 2, 3, 80) or 38 < code < 39 or code in (73, 76) or 81 <= code <= 89:
                self._motion = code
            elif code in (90, 91):
                self._relative = code == 91
            elif code in (20, 21):
                self._factor = 25.4 if code == 20 else 1.0
        if (self._relative is None or self._motion not in (0, 1, 2, 3) or
                any(code in self._FRAME_CODES for code in codes) or
                any(letter == 'M' and value == 6 for letter, value in words)):
            self._pos, self._ref = {}, {}
            return 0
        for axis, value in words:
            if axis not in self._step:
                continue
            value *= self._factor
            if self._relative:
                self._ref.setdefault(axis, self._pos.setdefault(axis, 0.0))
                self._pos[axis] += value
            else:
                self._pos[axis] = value
                self._ref.setdefault(axis, value)
        if any(abs(value - self._ref[axis]) >= self._step[axis] for axis, value in self._pos.items()):
            self._ref = dict(self._pos)
            return 1
        return 0


def _split_comments(line):
    """The parts of a line: the even ones are code, the odd ones are comments."""
    return re.split(r'(\([^)]*\)|;.*$)', line)


_M6_WORD_RE = M6_WORD_RE


def has_output_word(line):
    """True if the line has an M word of a spindle, coolant or aux output (M3-M5, M7-M9, M62-M65)."""
    code = ''.join(_split_comments(line)[0::2]).upper()
    return any(k == 'M' and v in (3, 4, 5, 7, 8, 9, 62, 63, 64, 65) for k, v in _words(code))


def _has_m6(line):
    code = ''.join(_split_comments(line)[0::2]).upper()
    return _M6_WORD_RE.search(code) is not None


_M6_T_RE = re.compile(r'(?:%s|T\s*[+-]?\s*(?:\d(?:\s*\d)*(?:\s*\.(?:\s*\d)*)?|\.\s*\d(?:\s*\d)*))'
                      % M6_WORD_RE.pattern, re.IGNORECASE)


def _strip_m6_block(line):
    """The block of an M6 line without its M6 and T words; '' if nothing is left."""
    # GRBL removes comments and spaces even within a number. No digit of T may join the previous axis.
    return ' '.join(_M6_T_RE.sub(' ', _strip_comments(line)).split())


def _safety_words(line):
    """Include possible command codes on both eight- and nine-digit GRBL parsers.

    For refusal checks only: the dialect is not always known during preparation. GRBL ignores
    slashes and compares the fractional part of a command in hundredths, even on an M word.
    """
    code = ''.join(_strip_comments(line).split()).replace('/', '').upper()
    for letter, word in _WORD_RE.findall(code):
        yield letter, float(word)
        if letter in 'GM' and ('.' in word or len(word) > 8):
            for digits in (8, 9):
                yield letter, round(_grbl_number(word, digits), 2)


def stores_coordinates(line):
    """GRBL executes these EEPROM writes even in Check mode."""
    return any(k == 'G' and v in (10, 28.1, 30.1) for k, v in _safety_words(line))


def _program_end_error(lines):
    """The sender's path transformations cannot carry a position across GRBL's reset to G54,
    and no spindle, coolant or aux output may start after the program end."""
    ended = False
    for line in lines:
        if not ended and 'M' not in line.upper():
            continue
        words = list(_safety_words(line))
        # G28.1 and G30.1 overwrite stored return positions even without axis words.
        if ended and any(k in 'XYZAIJKR' or (k == 'G' and v in (28, 28.1, 30, 30.1)) or
                         (k == 'M' and v in (3, 4, 6, 7, 8, 62, 64))
                         for k, v in words) or (
                # an analog output (M67/M68): Q is its value
                ended and any(k == 'M' and v in (67, 68) for k, v in words)
                and any(k == 'Q' and v != 0 for k, v in words)):
            return _("The program continues after M2 or M30. Send the programs separately.")
        if any(k == 'M' and v in (2, 30) for k, v in words):
            ended = True
    return None


def _feed_motion_before_f(lines, motion):
    """True if a feed move, including a probe, precedes the first programmed feed."""
    for line in lines:
        words = _code_words(line)
        if any(k == 'F' for k, _v in words):
            return False
        for k, value in words:
            if k == 'G' and value in (0, 1, 2, 3, 38.2, 38.3, 38.4, 38.5, 80):
                motion = value
        if motion in (1, 2, 3, 38.2, 38.3, 38.4, 38.5) and any(k in 'XYZAIJKR' for k, _v in words):
            return True
    return False


def restart_preamble(lines, start_line, travel_z, units, decimals=4, spindle_dwell=0.0, tool_change=False,
                     initial=None, confirmed_tlo=None, live_z=None, live_frame=None):
    """Restore the state BEFORE a 1-based console line, without replaying skipped moves.

    `live_z` (mm, work coordinates) is the Z of the controller now. If it is above the clearance, the X/Y move
    is written first, at that height, and Z goes down to the clearance only over the target. Z never goes down
    to the clearance at a place that nobody checked. `live_frame` is the frame of `live_z`: (active WCS number,
    {WCS number: Z offset in mm}, TLO in mm or None). With it `live_z` is moved into the frame that the
    preparation lines select; a frame that can not be computed refuses.

    Only deterministic GRBL modes are restored. Probes, tool changes, offset writes,
    expressions and controller commands in the skipped section require Beginning.
    Travel Z is in the CNCJob's units; the preamble uses the program's active units.

    With `tool_change` an M6 in the skipped section changes nothing, no tool length offset line is written
    and the first line is not a shortcut. `initial` (a JobStart) is the state at the job start: it seeds the
    position, the modes, the feed, the spindle and the coolant; a mode that the program does not set and the
    JobStart does not report refuses.

    :return: (preparation lines, resumed lines). The resumed lines keep their row count;
        an inherited arc mode is made explicit on its first motion block.
    """
    if not 1 <= start_line <= len(lines):
        raise ValueError(_("Select a line within the program."))
    error = _program_end_error(lines)
    if error:
        raise ValueError(error)
    if start_line == 1 and not tool_change:
        return [], list(lines)
    if travel_z is None or not math.isfinite(travel_z) or travel_z <= 0:
        raise ValueError(_("The CNCJob needs a finite, positive travel Z to start from a line."))
    if units not in ('MM', 'IN'):
        raise ValueError(_("The CNCJob units are not known."))
    state = _ModalState()
    # CNCJob metadata and today's controller position are not the original execution state.
    state.units = state.dist = state.motion = state.inverse = None
    plane, wcs = None, None
    spindle, speed, feed = None, None, None
    coolant = set()
    tool = None
    offset, offset_z = None, 0.0
    seen = set()    # the mode groups that the skipped lines set
    fixed = set()   # the axes that an absolute move of the program placed
    plunge_feed, feeds = None, []
    program_speed = None    # the S of the program, not the one of the controller
    if initial is not None:
        if initial.units in ('MM', 'IN'):
            state.units = 20 if initial.units == 'IN' else 21
        if initial.pos is not None:
            state.pos = dict(zip('XYZ', initial.pos))
            if len(initial.pos) > 3:
                # the A position of the controller, in degrees
                state.a = initial.pos[3]
        state.dist, state.motion = initial.dist, initial.motion
        state.inverse = {94: False, 93: True}.get(initial.feed_mode)
        plane, wcs = initial.plane, initial.wcs
        if initial.feed is not None and initial.feed_mode == 94:
            feed = initial.feed * (25.4 if state.units == 20 else 1.0)
        if initial.spindle is not None:
            spindle = int(initial.spindle)
        if initial.speed is not None:
            speed = initial.speed
        coolant = set(initial.coolant)
    allowed_m = (0, 1, 3, 4, 5, 6, 7, 8, 9) if tool_change else (0, 1, 3, 4, 5, 7, 8, 9)
    allowed_g = {0, 1, 2, 3, 4, 17, 18, 19, 20, 21, 40, 43.1, 49,
                 54, 55, 56, 57, 58, 59, 61, 80, 90, 91, 91.1, 94}
    for number, raw in enumerate(lines[:start_line - 1], 1):
        line = _COMMENT_PAREN_RE.sub('', raw).split(';', 1)[0].strip().upper()
        words = _words(line)
        if (not words or re.sub(r'\s', '', _WORD_RE.sub('', line)) or
                any(not math.isfinite(v) or k not in 'NGXYZIJKRFSPMTA' for k, v in words) or
                any(k == 'G' and v not in allowed_g for k, v in words) or
                any(k == 'M' and v not in allowed_m for k, v in words)):
            raise ValueError(_("Cannot reconstruct the state at program line %d. Start from Beginning.") % number)
        # G91.1 is GRBL's incremental arc-centre mode; it doesn't affect endpoint tracking.
        if any(k == 'G' and 54 <= v <= 59 and wcs != int(v) for k, v in words):
            state.lose()
        # '%.10f': a tiny value must not become an exponent, which reads as an unknown word
        info = state.advance(' '.join('%s%.10f' % (k, v) for k, v in words if (k, v) != ('G', 91.1)))
        fixed &= {k for k, v in state.pos.items() if v is not None} | ({'A'} if state.a is not None else set())
        moved = set() if info is None else set(info['axes']) | ({'A'} & info['letters'])
        if moved and not info['blocked'] and state.motion in (0, 1, 2, 3):
            if state.dist == 90:
                fixed |= moved
            elif state.dist == 91 and not tool_change and not moved <= fixed:
                raise ValueError(_("The program uses incremental moves (G91) from a position that it does not "
                                   "set. Start from Beginning."))
        for k, value in words:
            if k == 'G':
                group = {0: 'motion', 1: 'motion', 2: 'motion', 3: 'motion', 80: 'motion', 90: 'dist',
                         91: 'dist', 94: 'feed'}.get(value)
                if group:
                    seen.add(group)
                if value in (17, 18, 19):
                    plane = int(value)
                elif 54 <= value <= 59:
                    wcs = int(value)
                elif value == 49:
                    offset, offset_z = 'G49', 0.0
                elif value == 43.1:
                    z = dict(words).get('Z')
                    if z is None:
                        raise ValueError(_("The tool length offset has no Z value at line %d.") % number)
                    if state.units is None:
                        raise ValueError(_("The %s at the job start is not known.") % _("units"))
                    offset = 'G43.1'
                    offset_z = z * (25.4 if state.units == 20 else 1.0)
            elif k == 'F':
                feed = None if state.units is None or state.inverse is not False else value * (
                    25.4 if state.units == 20 else 1.0)
                if feed is not None and feed > 0:
                    feeds.append(feed)
            elif k == 'S':
                speed = program_speed = value
                seen.add('speed')
            elif k == 'T':
                tool = value
            elif k == 'M':
                if value in (3, 4, 5):
                    spindle = int(value)
                    seen.add('spindle')
                elif value in (7, 8):
                    coolant.add(int(value))
                elif value == 9:
                    coolant.clear()
                    seen.add('coolant')
        # a Z-only feed move that goes down gives the plunge feed
        if (info is not None and not info['blocked'] and state.motion == 1 and set(info['axes']) == {'Z'}
                and 'A' not in info['letters'] and feed is not None and feed > 0):
            before, after = info['start']['Z'], state.pos['Z']
            if before is None or after is None or after < before:
                plunge_feed = feed
        if state.units is None:
            state.lose()
    if initial is None:
        for known, name in ((state.units, _("units")), (state.inverse, _("feed mode")),
                            (plane, _("plane")), (wcs, _("work coordinate system")),
                            (spindle, _("spindle state")),
                            (speed if spindle in (3, 4) else 0, _("spindle speed")),
                            (offset if offset is not None else confirmed_tlo, _("tool length offset")),
                            (True if 'coolant' in seen else None, _("coolant state"))):
            if known is None:
                raise ValueError(_("The %s at the job start is not known.") % name)
    if initial is not None:
        if state.inverse:
            raise ValueError(_("Inverse time feed (G93) is active. A tool change cannot be resumed.") if tool_change
                             else _("Inverse time feed (G93) is active. The job cannot start from a line."))
        if initial.feed_mode == 95 and 'feed' not in seen:
            raise ValueError(_("Feed per revolution (G95) is active. A tool change cannot be resumed.") if tool_change
                             else _("Feed per revolution (G95) is active. The job cannot start from a line."))
        if not tool_change and offset is None and confirmed_tlo is None:
            # a start from a line: the TLO of the job, else the one that the controller reported at the Start
            raise ValueError(_("The %s at the job start is not known.") % _("tool length offset"))
        for known, group, name in (
                (state.units, None, _("units")),
                (state.dist, 'dist', _("distance mode")), (state.motion, 'motion', _("motion mode")),
                (state.inverse, 'feed', _("feed mode")),
                (plane, None, _("plane")), (wcs, None, _("work coordinate system")),
                (initial.spindle, 'spindle', _("spindle state")),
                (initial.speed if spindle in (3, 4) else 0, 'speed', _("spindle speed"))):
            if known is None and group not in seen:
                raise ValueError(_("The %s at the job start is not known.") % name)
    if state.dist not in (90, 91) or state.motion not in (0, 1, 2, 3, None):
        raise ValueError(_("The motion mode before the selected line is not known."))
    if any(v is None or not math.isfinite(v) for v in state.pos.values()):
        raise ValueError(_("The X, Y and Z position before the selected line is not known. Start from Beginning."))
    if state.a_seen and (state.a is None or not math.isfinite(state.a)):
        raise ValueError(_("The A position before the selected line is not known. Start from Beginning."))
    # before the loop below adds the axes of the resumed lines: did an absolute move of the program set Z?
    # A program that names no work Z at all (a laser) has the Z of the job start as its intended depth.
    z_set = 'Z' in fixed or not any(_has_work_z(_code_words(line)) for line in lines)
    if not tool_change and not {'X', 'Y', 'Z', 'A'} <= fixed:
        # A spindle start or other non-motion block can precede the first incremental move.
        distance = state.dist
        for line in lines[start_line - 1:]:
            words = _code_words(line)
            codes = {v for k, v in words if k == 'G'}
            if codes & {90, 91}:
                distance = 91 if 91 in codes else 90
            if codes & {10, 43.1, 53, 92}:
                continue
            # G28/G30 travel via an intermediate point; a zero offset doesn't move that axis.
            home = codes & {28, 30}
            axes = {k for k, v in words if k in 'XYZA' and (not home or v != 0)}
            if distance == 91 and not axes <= fixed:
                raise ValueError(_("The program uses incremental moves (G91) from a position that it does not set. "
                                   "Start from Beginning."))
            if distance == 90 and not home:
                fixed.update(axes)
            if {'X', 'Y', 'Z', 'A'} <= fixed:
                break
    if live_z is not None and live_frame is not None:
        live_wcs, wcs_z, live_tlo = live_frame
        if wcs != live_wcs:
            if live_wcs not in wcs_z or wcs not in wcs_z:
                raise ValueError(_("The %s at the job start is not known.") % _("work coordinate system"))
            live_z += wcs_z[live_wcs] - wcs_z[wcs]
        if offset is not None and not tool_change:
            if live_tlo is None:
                raise ValueError(_("The %s at the job start is not known.") % _("tool length offset"))
            live_z += live_tlo - offset_z
    scale = 25.4 if state.units == 20 else 1.0
    travel = travel_z * (25.4 if units == 'IN' else 1.0) / scale
    x, y, z = (float(state.pos[k]) for k in 'XYZ')
    # Never lower to travel Z if the preceding position was above it.
    clearance = max(travel, z)
    resumed = list(lines[start_line - 1:])
    replacement, replacement_speed = None, None
    startup_speed, start_index = None, None
    if tool_change:
        # S and M may arrive in either order. Never seed a new start with the previous tool's RPM.
        motion = state.motion
        running = False    # the replacement start of the tail, while it is not stopped again
        for index, line in enumerate(resumed):
            words = _code_words(line)
            if ('M', 6) in words:
                break
            for k, value in words:
                if k == 'M' and value in (3, 4, 5):
                    replacement = value
                    running = value != 5
                    if value != 5:
                        start_index = index
                elif k == 'S':
                    if startup_speed is None:
                        startup_speed = value
                    replacement_speed = value
                elif k == 'G' and value in (0, 1, 2, 3, 38.2, 38.3, 38.4, 38.5, 80):
                    motion = value
            # Positioning moves before the replacement start, rapid or feed, can separate the speed and
            # the start. The search stops at the first feed move of the running start (the cut), or at
            # one under the restored modal spindle when the tail has no M word yet.
            if any(k == 'G' and v in (10, 43.1, 92) for k, v in words):
                continue    # offset parameters are not a move in the inherited motion mode
            if any(k == 'G' and (v in (73, 76) or 81 <= v <= 89) for k, v in words):
                break
            if motion != 0 and any(k in 'XYZAIJKR' for k, v in words) and \
                    (running or (replacement is None and spindle in (3, 4))):
                break
        if replacement in (3, 4) and replacement_speed is None and program_speed is not None and program_speed > 0:
            # S is modal in GRBL: a bare M3/M4 takes the S that the program set before the tool change
            resumed[start_index] = '%s S%s' % (_strip_comments(resumed[start_index]).rstrip(),
                                               _fmt(program_speed, decimals))
            replacement_speed = program_speed
        if replacement is not None:
            spindle, speed = 5, 0
        elif replacement_speed is not None:
            # Restore the first RPM, not a later change intended for the cut.
            speed = startup_speed if spindle in (3, 4) else 0
            if spindle in (3, 4) and (replacement_speed <= 0 or not math.isfinite(replacement_speed)):
                raise ValueError(_("A positive spindle speed is needed for the replacement tool."))
    # without a Z of the program there is no plunge: the tool stays at the clearance until the next Z word
    if not z_set and _cut_before_z(resumed, state.dist, state.motion):
        raise ValueError(_("The program does not set Z before this point, and a cut comes before its next Z value. "
                           "The depth is not known."))
    # a feed is needed only where the re-entry has a feed move: the plunge, or a feed motion before any F word
    feed_known = feed is not None and feed > 0
    # (an unknown feed is treated like a feed of 0: GRBL would use a leftover F, for example of a probe)
    if not feed_known and ((z_set and z < clearance) or _feed_motion_before_f(resumed, state.motion)):
        raise ValueError(_("A positive feed rate is needed before the selected line."))
    if not feed_known:
        feed = None
    if speed is not None and (speed < 0 or (spindle in (3, 4) and speed <= 0)):
        raise ValueError(_("A positive spindle speed is needed before the selected line."))
    out = ['M5', 'M9', 'G%d' % state.units, 'G90', 'G94', 'G91.1', 'G40', 'G61']
    if plane is not None:
        out.append('G%d' % plane)
    if wcs is not None:
        out.append('G%g' % wcs)
    if offset is not None and not tool_change:
        out.append(offset + (' Z%s' % _fmt(offset_z / scale, decimals) if offset == 'G43.1' else ''))
    if tool is not None:
        out.append('T%s' % _fmt(tool, 0))
    # Rounding down can consume the whole clearance above a measured ridge.
    lift = _fmt(clearance, decimals)
    if float(lift) < travel:
        lift = _fmt(float(lift) + 10.0 ** -decimals, decimals)
    move_z = 'G0 Z%s' % lift
    move_xy = ('G0 X%s Y%s' % (_fmt(x, decimals), _fmt(y, decimals)) +
               ('' if state.a is None else ' A%s' % _fmt(state.a, decimals)))
    if live_z is not None and live_z / scale > clearance:
        out.extend([move_xy, move_z])
    else:
        out.extend([move_z, move_xy])
    out.append('M%d' % spindle + ('' if speed is None else ' S%s' % _fmt(speed, decimals)))
    startup_dwell = None
    if tool_change and spindle in (3, 4) and z_set and z < clearance:
        startup_dwell = _take_startup_dwell(resumed)
    if startup_dwell is not None:
        out.append(startup_dwell)
    elif spindle in (3, 4) and spindle_dwell > 0:
        # G4 P is in seconds; '%g' gives 3 and 1.5, never an exponent for 0..60
        out.append('G4 P%g' % spindle_dwell)
    out.extend('M%d' % m for m in sorted(coolant))
    if feed is not None and not z_set:
        out.append('F%s' % _fmt(feed / scale, decimals))
    elif feed is not None:
        # the plunge feed of the program, else its lowest feed: the last F word is often the XY feed
        plunge = plunge_feed or min(feeds, default=feed)
        out.append('G1 Z%s F%s' % (_fmt(z, decimals), _fmt(plunge / scale, decimals)))
        if plunge != feed:
            out.append('F%s' % _fmt(feed / scale, decimals))
    out.append('G%d' % state.dist)
    if state.motion in (2, 3):
        # GRBL rejects a bare G2/G3. Restore it on the first inherited motion instead.
        for index, line in enumerate(resumed):
            words = _words(_COMMENT_PAREN_RE.sub('', line).split(';', 1)[0].upper())
            g_codes = {v for k, v in words if k == 'G'}
            if g_codes & {0, 1, 2, 3, 38.2, 38.3, 38.4, 38.5, 80}:
                break
            if (any(k in 'XYZIJK' for k, v in words) and
                    not g_codes & {10, 28, 30, 43.1, 49, 92}):
                resumed[index] = 'G%d %s' % (state.motion, line)
                break
    else:
        out.append('G%d' % state.motion if state.motion is not None else 'G80')
    if spindle not in (3, 4):
        if z_set and z < 0 and ((initial is not None and initial.spindle in (3, 4)) or
                                any(_starts_spindle(line) for line in lines)):
            # the re-entry would put the tool into the material before the M3 of the job
            raise ValueError(_("The tool is below Z0 with the spindle off at this line. Start from another line."))
        if spindle_dwell > 0:
            _dwell_after_spindle_start(resumed, spindle_dwell, state.motion)
        if replacement in (3, 4) and (not replacement_speed or not math.isfinite(replacement_speed)
                                      or replacement_speed < 0):
            raise ValueError(_("A positive spindle speed is needed for the replacement tool."))
    return out, resumed


def _code_words(line):
    return _words(''.join(_COMMENT_PAREN_RE.sub('', line).split(';', 1)[0].split()))


def _has_work_z(words):
    """
    A Z of the program in work coordinates, which a move or G92/G10 uses. G53 and G28/G30 name a machine
    position, G43.1 a tool length.
    """
    return (any(k == 'Z' for k, _v in words) and
            not any(k == 'G' and v in (28, 30, 43.1, 53) for k, v in words))


def _cut_before_z(lines, dist, motion):
    """
    For a restart where the program did not set Z: True if a feed move, or a Z value that depends on the
    present Z (G91, G92, G10), comes before the first absolute work Z of `lines`.
    """
    for line in lines:
        words = _code_words(line)
        codes = {v for k, v in words if k == 'G'}
        if codes & {90, 91}:
            dist = 91 if 91 in codes else 90
        for k, value in words:
            if k == 'G' and (value in (0, 1, 2, 3, 38.2, 38.3, 38.4, 38.5, 73, 76, 80) or 81 <= value <= 89):
                motion = value
        if codes & {28, 30}:
            continue
        has_z = _has_work_z(words)
        if codes & {10, 92}:
            if has_z:
                return True
            continue
        if has_z:
            return dist == 91
        if motion not in (None, 0, 80) and any(k in 'XYAIJKR' for k, _v in words):
            return True
    return False


def _take_startup_dwell(lines):
    """Move only an initial S / G4 pair's wait before the plunge, leaving numbered rows in place."""
    for index, line in enumerate(lines):
        code = ''.join(_split_comments(line)[0::2]).upper()
        code = ''.join(code.split())
        if not code or re.fullmatch(r'N\d+', code):
            continue     # e.g. the stripped M6 block
        if not re.fullmatch(r'(?:N\d+)?S\+?(?:\d+\.?\d*|\.\d+)', code) or index + 1 == len(lines):
            return None
        following = ''.join(_split_comments(lines[index + 1])[0::2]).upper()
        dwell = re.fullmatch(r'(N\d+)?G0*4(?:\.0*)?P(\+?(?:\d+\.?\d*|\.\d+))', ''.join(following.split()))
        if dwell is None or float(dwell[2]) <= 0:
            return None
        lines[index + 1] = (dwell[1] + ' ' if dwell[1] else '') + 'G4 P0'
        return 'G4 P' + dwell[2]
    return None


def _starts_spindle(line):
    return any(k == 'M' and v in (3, 4) for k, v in _code_words(line))


def _dwell_after_spindle_start(lines, seconds, motion):
    """
    The spindle is off when the job goes on and an M3/M4 of `lines` starts it: add a dwell (G4) to that block, in
    place (the rows keep their numbers). GRBL and grblHAL start the spindle, then dwell, in 1 block (gcode.c steps 7
    and 10). A job that dwells itself before its first feed move gets none.
    """
    start = next((i for i, line in enumerate(lines) if _starts_spindle(line)), None)
    if start is None or any(_has_m6(line) for line in lines[:start]):
        return      # a tool change before it: its own Resume starts the spindle
    free = None     # the first block from the M3 on that can take the G4: no axis word and no other one-shot word
    running, dwelled = False, False
    for index, line in enumerate(lines):
        words = _code_words(line)
        g_words = {v for k, v in words if k == 'G'}
        for value in g_words & {0, 1, 2, 3}:
            motion = int(value)
        if index < start:
            continue
        if index > start and _has_m6(line):
            return
        if ('M', 5) in words:
            running, free = False, None
        starts = ('M', 3) in words or ('M', 4) in words
        if starts:
            running = True
        if not running:
            continue
        if starts or any(k == 'S' for k, v in words):
            free, dwelled = None, False
        if 4 in g_words and any(k == 'P' and v > 0 for k, v in words):
            dwelled, free = True, None
        if g_words & {10, 43.1, 92}:
            continue    # offset parameters are not a move in the inherited motion mode
        axes = any(k in 'XYZA' for k, _v in words)
        # A full circle can specify just its centre, without an endpoint.
        arc = motion in (2, 3) and any(k in 'IJK' for k, _v in words)
        cycle = any(v in (73, 76) or 81 <= v <= 89 for v in g_words)
        if cycle or arc or (axes and (motion != 0 or g_words & {38.2, 38.3, 38.4, 38.5})):
            if dwelled:
                return
            if free is None:
                raise ValueError(_("Cannot add the spindle dwell before the first feed move. "
                                   "Put M3 or M4 on a separate line."))
            break
        if dwelled:
            continue
        if free is None and not axes and not any(k == 'P' for k, _v in words) and not any(
                v in (4, 10, 28, 30, 53, 92, 92.1) for v in g_words) and not any(
                k == 'M' and v in (0, 1, 2, 5, 30) for k, v in words):
            free = index
    if free is not None:
        # a ';' inside '( )' is comment text: only a ';' comment goes, the G4 must not follow it
        code = ''.join(part for part in _split_comments(lines[free]) if not part.startswith(';'))
        lines[free] = '%s G4 P%g' % (code.rstrip(), seconds)


def tool_change_resume(lines, m6_index, next_index, travel_z, units, decimals, spindle_dwell, initial, live_z=None,
                       live_frame=None):
    """The lines to write after the operator changed the tool at the M6 line `m6_index` (0-based).

    :param next_index: the index of the line that the stream continues with (after the M6 and an M0-only line)
    :return: (preamble, tail). The preamble ends with the rest of the M6 block (its M6 and T words removed);
        the tail is the program from `next_index`, an inherited G2/G3 made explicit.
    """
    lines_tc = list(lines)
    lines_tc[m6_index] = _strip_m6_block(lines_tc[m6_index])
    preamble, resumed = restart_preamble(lines_tc, m6_index + 1, travel_z, units, decimals, spindle_dwell,
                                         tool_change=True, initial=initial, live_z=live_z, live_frame=live_frame)
    if resumed[0]:
        preamble.append(resumed[0])
    return preamble, resumed[next_index - m6_index:]


def check_tool_change_job(lines, numbers, travel_z, units, decimals, spindle_dwell, initial):
    """Check at Start that the job can pause at every M6 line and resume.

    :return: None, or the reason with the source line number of the first M6 line that cannot be resumed.
    """
    for index, line in enumerate(lines):
        if any(k == 'T' and (v < 0 or not v.is_integer()) for k, v in _code_words(line)):
            return _("Line %d: %s") % (numbers[index], _("The tool number must be a non-negative integer."))
        if not _has_m6(line):
            continue
        try:
            tool_change_resume(lines, index, index + 1, travel_z, units, decimals, spindle_dwell, initial)
        except ValueError as err:
            return _("Line %d: %s") % (numbers[index], err)
    return None


def job_proxy(target_obj, lines):
    """
    A stand-in for the CNCJob that LevellingEngine.autolevell_gcode() can level:
    1 tool with the stream text.
    """
    # Edits and optional block deletion can invalidate the imported file's unit tag.
    stream_units = None
    for line in lines:
        words = _words(_COMMENT_PAREN_RE.sub('', line).split(';', 1)[0].upper())
        for letter, value in words:
            if letter == 'G' and value in (20, 21):
                stream_units = 'IN' if value == 20 else 'MM'
        if any(letter in 'XYZIJKR' for letter, _value in words):
            break
    return SimpleNamespace(
        tools={'job': {'gcode': '\n'.join(lines) + '\n'}},
        stream_units=stream_units,
        units=target_obj.units,
        gcode_imported=target_obj.gcode_imported is True,
        coords_decimals=target_obj.coords_decimals,
        seg_x=target_obj.seg_x or 0,
        seg_y=target_obj.seg_y or 0,
        obj_options=target_obj.obj_options,
    )


_CORRECTED_HEADER_RE = re.compile(r'\(Machine profile: ([^()\r\n]*), ([0-9a-f]{12}), XY corrected\)')


def correction_required(text, target, profile):
    """Resolve source provenance, not safety: already corrected text must still be checked."""
    from appCommon.machine_profile.correct import CorrectionRefused
    from appCommon.machine_profile.output import correction_matrix
    from appCommon.machine_profile.profile import content_hash

    if target is None:
        return True
    # a worker calls this: an object that is deleted meanwhile has no obj_options (FlatCAMObj.delete())
    record = (getattr(target, 'obj_options', None) or {}).get('machine_profile') or {}
    if record.get('bed_legacy') and correction_matrix(profile) is not None:
        raise CorrectionRefused(1, 'XY', _('The job has legacy bed compensation. Regenerate it.'))
    headers = []
    executable = False
    for number, raw in enumerate(text.splitlines(), 1):
        if 'xy corrected' in raw.lower():
            match = _CORRECTED_HEADER_RE.fullmatch(raw.strip())
            if executable or match is None:
                raise CorrectionRefused(number, 'XY', _('Ambiguous correction header. Regenerate the job.'))
            headers.append((number, match.group(1), match.group(2)))
        code = _COMMENT_PAREN_RE.sub('', raw).split(';', 1)[0].strip()
        if code and code != '%':
            executable = True
    if headers:
        number, name, digest = headers[0]
        label = re.sub(r'[()\r\n;]', ' ', profile.name)
        if len(headers) != 1 or name != label or digest != content_hash(profile)[:12]:
            raise CorrectionRefused(number, 'XY', _(
                'The corrected export belongs to another machine profile or calibration. Regenerate it.'))
        return False
    if target.gcode_imported is True and correction_matrix(profile) is not None:
        raise CorrectionRefused(1, 'XY', _(
            'The imported file has unknown correction provenance. Use an uncorrected generated job, '
            'or select a profile without XY correction.'))
    return True


def preview_lines(lines, units, decimals):
    """Display copy in project units; never rewrite the stream or its source line indexes."""
    from appParsers.ParseGCode import convert_gcode_units
    text = convert_gcode_units('\n'.join(lines), 1.0, units, max(6, decimals), expressions='refuse')
    return [line.upper() for line in text.split('\n')]


@dataclasses.dataclass
class _ProfileOutcome:
    """The result of the machine profile computation of a stream (a worker): nothing here touches the GUI."""
    out: str = None             # the corrected text
    result: object = None       # the CheckResult
    refused: object = None      # the CorrectionRefused, if the correction was refused
    setup: object = None        # the Setup of the check (the GUI thread stores it)
    setup_key: object = None    # the key of the live state, or None


@dataclasses.dataclass(frozen=True)
class _StartInputs:
    """What a Start reads from the widgets and the options (GUI thread), for the worker of the preparation."""
    op: object                  # the reserved stream operation
    target: object
    source: str                 # the G-code text of the target
    check_mode: bool
    autolevel: bool
    arc_mode: str               # 'split' or 'send'
    arc_segment: float
    units: str
    decimals: int
    profile: object             # the active machine profile, or None
    poll_ms: int
    seq: int                    # the start sequence number
    generation: int             # the safety generation
    level: object = None        # a _LevelInput for a levelled job, else None
    optional_stop: bool = False  # M1 stops the job
    block_delete: bool = True   # the lines that start with '/' are skipped
    rapid_mm_min: float = 3000.0  # the rapid rate for the time estimate
    motion: object = None         # SenderEstimate.Motion: the acceleration for the time estimate, None: not known
    m6_policy: str = 'native'   # 'send', 'skip', 'pause' (a controller with no tool change) or 'native'
    a_rule: object = None       # the SenderEstimate.ARule of the controller (a job with an A word), else None
    travel_z: float = None
    spindle_dwell: float = 0.0
    options: dict = None        # the widgets and options of the Start (_start_options of the Sender), or None
    a_linear: bool = False      # rotary A is in degrees even in G20


@dataclasses.dataclass(frozen=True)
class _LevelInput:
    """What a levelled job reads from the widgets, the height map and the options (GUI thread)."""
    method: str                 # 'v', 'b' or 'c'
    snapshot: tuple             # (points, units, tolerance) of the height map
    seg_len: float              # the longest piece of a split G1 move
    home_wcs: float = None      # the WCS of the bound map frame as a G number
    keep_markers: bool = False  # the marker lines of the fixed sequences stay (an active profile)
    generation: int = None      # the generation of the height map
    request: object = None      # the _StartRequest of the Start, or None
    live_modes: tuple = None    # (plane, motion) that the controller reported at the Start ('G17', 'G0'), or None


@dataclasses.dataclass
class _PreparedJob:
    """The result of prepare_job() and prepare_levelled_job()."""
    diagnostics: list = dataclasses.field(default_factory=list)
    inputs: _StartInputs = None
    lines: list = dataclasses.field(default_factory=list)
    numbers: list = dataclasses.field(default_factory=list)
    line_map: list = dataclasses.field(default_factory=list)
    error: str = None
    profile: _ProfileOutcome = None
    split_count: int = 0
    cumulative: list = None     # the running total of the line durations (s), None: no estimate
    job_start: JobStart = None  # the controller state at the Start (M6 policy 'pause' and an M6 line)
    outside: int = 0            # the levelled samples outside the height map
    live_start: JobStart = None  # the controller state that the job depends on (modes it does not set), or None
    no_units: bool = False      # the program has no G20/G21: the controller runs it in its own units
    size: tuple = None          # the size of such a program when those units are not the ones of the object


@dataclasses.dataclass
class _PreparedRestart:
    """The result of prepare_restart(); `context` is for the GUI slot."""
    preamble: list = dataclasses.field(default_factory=list)
    resumed: list = dataclasses.field(default_factory=list)
    error: str = None
    outcome: _ProfileOutcome = None
    context: object = None


def _cumulative(lines, inputs):
    return SenderEstimate.cumulative(
        SenderEstimate.line_parts(lines, inputs.rapid_mm_min, inputs.units, inputs.a_rule, inputs.motion))


def missing_start_modes(lines, units):
    """
    The mode words that a transformed program needs at its top: the transformation took G90, G17, G94 and `units`
    for each mode that the program does not set before its first axis word.

    :return: a G-code line, '' when the program sets them all
    """
    groups = [(('G20', 'G21'), 'G20' if str(units).upper() == 'IN' else 'G21'), (('G90', 'G91'), 'G90'),
              (('G17', 'G18', 'G19'), 'G17'), (('G93', 'G94', 'G95'), 'G94')]
    seen = set()
    for line in lines:
        words = _words(_COMMENT_PAREN_RE.sub('', line).split(';', 1)[0].upper())
        seen.update('G%d' % value for letter, value in words if letter == 'G' and value == int(value))
        if any(letter in 'XYZABCIJKR' for letter, _value in words):
            break
    return ' '.join(word for group, word in groups if not seen & set(group))


def sets_units(lines, a_linear=False):
    """:return: True if the program sets G20/G21 before any unit-dependent axis word."""
    axes = 'XYZAIJKR' if a_linear else 'XYZIJKR'
    for line in lines:
        words = _words(_COMMENT_PAREN_RE.sub('', line).split(';', 1)[0].upper())
        if any(letter == 'G' and value in (20, 21) for letter, value in words):
            return True
        if any(letter in axes for letter, _value in words):
            return False
    return True


def program_size(lines):
    """:return: (width, height) of the X and Y moves of a program in its own numbers, or None"""
    try:
        points = [point for _index, a, b, _rapid in parse_toolpath(lines) for point in (a, b)]
        if not points:
            return None
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        return max(xs) - min(xs), max(ys) - min(ys)
    except (ValueError, TypeError, IndexError):
        return None


def inherited_mode_error(lines, live):
    """
    The levelling takes G17 and G0 at the start of the program. Refuse a program that inherits another mode.

    :param live: (plane, motion) that the controller reported ('G18', 'G1'), or None
    :return: the text for the user, or None
    """
    if live is None:
        return None
    plane, motion = live
    plane_set = motion_set = False
    for line in lines:
        words = _words(_COMMENT_PAREN_RE.sub('', line).split(';', 1)[0].upper())
        codes = {value for letter, value in words if letter == 'G'}
        plane_set = plane_set or bool(codes & {17, 18, 19})
        motion_set = motion_set or bool(codes & {0, 1, 2, 3, 80, 81, 82, 83})
        if not plane_set and plane not in (None, 'G17') and codes & {2, 3, 81, 82, 83}:
            return _("The program has an arc or drilling cycle and no plane word, and the controller is not in G17. "
                     "Send G17, then press Start again.")
        axes = any(letter in 'XYZ' for letter, _value in words)
        if axes and not motion_set and motion not in (None, 'G0') and not codes & {28, 30, 53, 92, 10}:
            return _("The program moves before its first motion word, and the controller is not in G0. "
                     "Send G0, then press Start again.")
    return None


def _check_split_path(prepared, numbered, lines, source_index, numbers):
    """Check the emitted chords against the same setup, without applying XY correction again."""
    from appCommon.machine_profile.check import check_motion
    from appCommon.machine_profile.motion import interpret
    from appParsers.ParseGCode import COMMENT_TEXT_RE

    outcome = prepared.profile
    # The stream omits comments, but they tell the checker the diameter at each tool change.
    # Keep them at their original position, including comments on the arc block itself.
    rows = iter(outcome.out.splitlines())
    checked, origins = [], []
    consumed = 0
    for index, line in enumerate(lines):
        row = numbered[source_index[index]][0]
        origin = numbers[index] if numbers else row
        while consumed < row:
            for comment in COMMENT_TEXT_RE.finditer(next(rows)):
                checked.append(comment.group())
                origins.append(origin)
            consumed += 1
        checked.append(line)
        origins.append(origin)
    result = check_motion(interpret('\n'.join(checked), outcome.setup), prepared.inputs.profile)
    existing = set(outcome.result.violations)
    for violation in result.violations:
        mapped = dataclasses.replace(violation, line=origins[violation.line - 1])
        if mapped not in existing:
            outcome.result.violations.append(mapped)
            existing.add(mapped)


def _without_nested_comments(raw):
    """Remove nested comments the profile parser cannot read, keeping ordinary tool and marker comments."""
    if raw.count('(') < 2:
        return raw
    depth = 0
    kept = []
    last = 0
    for i, char in enumerate(raw):
        if char == '(':
            if not depth:
                start = i
                nested = False
            else:
                nested = True
            depth += 1
        elif char == ')' and depth:
            depth -= 1
            if not depth and nested:
                kept.append(raw[last:start])
                last = i + 1
        elif char == ';' and not depth:
            break
    return ''.join(kept) + raw[last:]


def prepare_job(inputs, profile_compute, limits=(GRBL_RX_BUFFER, GRBL_MAX_LINE), live_start=None):
    """
    The full-file steps of a Start, with no GUI call (a worker): the machine profile computation, the clean, the
    line check and the arc split.

    :param inputs: _StartInputs
    :param profile_compute: callable(text, target, profile, op, line_map) -> _ProfileOutcome
    :param live_start: callable() -> (JobStart or None, error text or None), asked when the arc split needs modes
        that the program does not set; None: no controller (the program starts in its units, G90, G17 and G94)
    :return: _PreparedJob. A refused correction leaves no lines: the GUI thread tells the user.
    """
    prepared = _PreparedJob(inputs=inputs)
    source = inputs.source
    rows = (_without_nested_comments(raw) for raw in source.splitlines())
    if inputs.block_delete:
        # a block-deleted line does not run: the profile must not check it (a blank line keeps the numbers)
        source = '\n'.join('' if _is_block_deleted(raw) else raw for raw in rows)
    else:
        # The operator enabled these blocks: the correction must see executable words, not an ambiguous '/'.
        # Mask comments to find the slash without changing fixed-sequence markers or source line numbers.
        source_lines = []
        for raw in rows:
            if _is_block_deleted(raw):
                masked = _COMMENT_PAREN_RE.sub(lambda match: ' ' * len(match.group()), raw)
                at = masked.index('/')
                raw = raw[:at] + ' ' + raw[at + 1:]
            source_lines.append(raw)
        source = '\n'.join(source_lines)
    numbered = clean_lines_numbered(source, optional_stop=inputs.optional_stop, block_delete=inputs.block_delete)
    prepared.error = _program_end_error(line for _, line in numbered)
    if prepared.error:
        return prepared
    text = source
    if inputs.profile is not None and inputs.source.strip():
        outcome = prepared.profile = profile_compute(source, inputs.target, inputs.profile, inputs.op,
                                                     prepared.line_map)
        if outcome.refused is not None:
            return prepared
        text = outcome.out
        if text != source:
            numbered = clean_lines_numbered(text, optional_stop=inputs.optional_stop, block_delete=inputs.block_delete)
    bad_number = bad_comment_line(numbered)
    if bad_number is not None:
        # the controller would refuse that text in the middle of the job
        prepared.error = _comment_error(bad_number)
        return prepared
    system_number = system_command_line(numbered)
    if system_number is not None:
        prepared.error = _system_command_error(system_number)
        return prepared
    if inputs.m6_policy == 'skip':
        # only the M6 word goes: the T word and the rest of the block stay; an empty block is dropped
        stripped = [(number, ' '.join(_M6_WORD_RE.sub(' ', line).split())) for number, line in numbered]
        numbered = [(number, line) for number, line in stripped if line]
    lines = [line for _number, line in numbered]
    bad_index = validate_stream_lines(lines, *limits)
    if bad_index is not None:
        prepared.error = _("Line %d of the G-code is longer than GRBL accepts. The job was not made.") % \
                         numbered[bad_index][0]
        return prepared
    numbers = [number for number, _line in numbered]
    if prepared.line_map:
        # the corrected text has other lines than the source: each line maps to the line that it comes from
        line_map = prepared.line_map
        numbers = [line_map[number - 1] if 0 < number <= len(line_map) else number for number in numbers]
    elif text != source:
        numbers = []
    initial = None
    if live_start is not None:
        prepared.no_units = not sets_units(lines, inputs.a_linear)
        if prepared.no_units or (inputs.arc_mode == 'split' and arcs_need_live_modes(lines)):
            initial, prepared.error = live_start()
            if prepared.error is not None:
                return prepared
            prepared.live_start = initial
            if prepared.no_units and initial.units != str(inputs.units).upper():
                prepared.size = program_size(lines)
    if inputs.arc_mode == 'split':
        for index, line in enumerate(lines):
            if ambiguous_block(_words(''.join(line.split()))):
                prepared.error = _("Repeated words or conflicting modes in the G-code. Line %d.") % (
                    numbers[index] if numbers else index + 1)
                return prepared
        original = lines        # `unsplit` holds indexes of these lines, not of the split ones
        lines, count, source_index, unsplit = split_arcs(lines, inputs.units, inputs.arc_segment,
                                                         decimals=inputs.decimals, initial=initial)
        if unsplit:
            if any(letter == 'A' for letter, _value in _words(original[unsplit[0]])):
                message = _("An arc with an A axis move can not be split. Line %d.")
            else:
                message = _("This arc can not be split (plane, frame or position not known). Line %d.")
            prepared.error = message % (numbers[unsplit[0]] if numbers else unsplit[0] + 1)
            return prepared
        if numbers:
            numbers = [numbers[i] for i in source_index]
        bad_index = validate_stream_lines(lines, *limits)
        if bad_index is not None:
            prepared.error = _("Line %d of the G-code is longer than GRBL accepts. The job was not made.") % (
                numbers[bad_index] if numbers else bad_index + 1)
            return prepared
        prepared.split_count = count
        if count and prepared.profile is not None:
            _check_split_path(prepared, numbered, lines, source_index, numbers)
    prepared.lines = lines
    prepared.numbers = numbers
    prepared.cumulative = _cumulative(lines, inputs)
    return prepared


def prepare_levelled_job(inputs, profile_compute, autolevell, tlo_line, limits=(GRBL_RX_BUFFER, GRBL_MAX_LINE)):
    """
    The full-file steps of a levelled Start, with no widget access (a worker): clean, the tool length check,
    the segmentation, the levelling, the machine profile computation, clean and line check.

    :param inputs: _StartInputs with `level` set
    :param profile_compute: callable(text, target, profile, op, line_map) -> _ProfileOutcome
    :param autolevell: callable(proxy, method, snapshot=, diagnostics=, home_wcs=, strict=) -> {tooluid: text} | None
    :param tlo_line: callable(lines) -> index of the first tool length offset line, or None
    :return: _PreparedJob. An empty `error` means that the levelling told the user already.
    """
    level = inputs.level
    prepared = _PreparedJob(inputs=inputs)
    target = inputs.target
    numbered = clean_lines_numbered(inputs.source, level.keep_markers, inputs.optional_stop, inputs.block_delete)
    bad_number = bad_comment_line(numbered)
    if bad_number is not None:
        prepared.error = _comment_error(bad_number)
        return prepared
    system_number = system_command_line(numbered)
    if system_number is not None:
        prepared.error = _system_command_error(system_number)
        return prepared
    lines = [line for _number, line in numbered]
    prepared.error = _program_end_error(lines)
    if prepared.error:
        return prepared
    prepared.error = inherited_mode_error(lines, level.live_modes)
    if prepared.error is not None:
        return prepared
    bad_index = validate_stream_lines(lines, *limits)
    if bad_index is not None:
        prepared.error = _("Line %d of the G-code is longer than GRBL accepts. The job was not made.") % \
                         numbered[bad_index][0]
        return prepared
    if any(k == 'A' for line in lines for k, _v in _words(_COMMENT_PAREN_RE.sub('', line).split(';', 1)[0])):
        prepared.error = _("The program moves the A axis. A levelled job can not do this.")
        return prepared
    tlo_index = tlo_line(lines)
    if tlo_index is not None:
        prepared.error = (_("The program changes the tool length offset (line %d). A levelled job can not do this. "
                            "Remove it, or make a new height map after the change.") % numbered[tlo_index][0])
        return prepared
    job = job_proxy(target, lines)
    job.line_numbers = [number for number, _line in numbered]
    if job.stream_units is None and not sets_units(lines):
        prepared.error = _("Set G20 or G21 before the first move of a levelled job.")
        return prepared
    from appPlugins.Common.levelling_core import LevellingEngine

    # The levelling splits each longer move. The GUI measured seg_len in the original file units.
    job.level_segment = (level.seg_len * LevellingEngine._al_text_scale(target)[1]
                         / LevellingEngine._al_text_scale(job)[1])
    stats = {}
    result = autolevell(job, level.method, snapshot=level.snapshot,
                        diagnostics=prepared.diagnostics, home_wcs=level.home_wcs, strict=True, stats=stats)
    if result is None:
        prepared.error = ''
        return prepared
    prepared.outside = stats.get('outside', 0)
    # Restart and manual M6 both traverse from a live XY that may be on the other side of a ridge.
    # Their reconstructable prefix excludes probes and origin writes, so the original map zero applies.
    if inputs.travel_z is not None and inputs.travel_z > 0:
        ceiling = stats.get('map_ceiling')
        travel = None if ceiling is None else inputs.travel_z + max(0.0, ceiling)
        prepared.inputs = dataclasses.replace(inputs, travel_z=travel)
    if inputs.profile is None:
        job_lines = [line for line in result['job'].splitlines() if line.strip()]
    else:
        outcome = prepared.profile = profile_compute(result['job'], target, inputs.profile, inputs.op, None)
        if outcome.refused is not None:
            return prepared
        job_lines = [line for _number, line in clean_lines_numbered(outcome.out)]
    if inputs.m6_policy == 'skip':
        # only the M6 word goes, as in prepare_job()
        job_lines = [line for line in (' '.join(_M6_WORD_RE.sub(' ', line).split()) for line in job_lines) if line]
    bad_index = validate_stream_lines(job_lines, *limits)
    if bad_index is not None:
        prepared.error = _("Line %d of the levelled G-code is longer than GRBL accepts. The job was not made.") % \
                         (bad_index + 1)
        return prepared
    prepared.lines = job_lines
    prepared.cumulative = _cumulative(job_lines, inputs)
    return prepared


def prepare_restart(lines, start_line, travel_z, units, decimals, profile_compute=None, spindle_dwell=0.0,
                    limits=(GRBL_RX_BUFFER, GRBL_MAX_LINE), confirmed_tlo=None, initial=None,
                    live_z=None, live_frame=None):
    """
    The restart preamble of a start from a line and its profile computation (a worker).

    :param profile_compute: callable(text) -> _ProfileOutcome for the preamble and the resumed part, or None
    :param spindle_dwell: seconds to wait after the spindle start (G4 P), 0 for none
    :param initial: the JobStart that the controller reported at the Start: it gives the modes that the skipped
        lines do not set
    :param live_z: and :param live_frame: the Z of the controller now and its frame (see restart_preamble)
    :return: _PreparedRestart
    """
    try:
        preamble, resumed = restart_preamble(lines, start_line, travel_z, units, decimals,
                                             spindle_dwell, confirmed_tlo=confirmed_tlo, initial=initial,
                                             live_z=live_z, live_frame=live_frame)
        if validate_stream_lines(preamble + resumed, *limits) is not None:
            raise ValueError(_("The restart preparation exceeds the GRBL line length limit."))
    except ValueError as err:
        return _PreparedRestart(error=str(err))
    outcome = None if profile_compute is None else profile_compute('\n'.join(preamble + resumed) + '\n')
    return _PreparedRestart(preamble=preamble, resumed=resumed, outcome=outcome)
