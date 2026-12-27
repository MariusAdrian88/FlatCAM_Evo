# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     11/24/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################
"""
Motion interpreter of the Machine Profiles feature: G-code text + Setup -> list of MotionRecord.

It follows the modal state of the "Check" column of CONTRACTS.md section 1 (see the package docstring for the
frames). W = M - (active WCS offset + G92 + TLO). Every length in a record is in mm. A value that is not known
stays None; a record whose M start or M end is not complete, or that holds a word outside the matrix, is
UNVERIFIED and keeps the reason in `unverified_reason`.

Only the word split of `appParsers/ParseGCode.py` is reused (comment strip, word regex, tool diameter comments).
No Qt, no Sender/E-Cut/Levelling import.

Conventions:
- `Setup.start` is a position in M.
- `arc_center` is in M (x, y, and the Z of the start of the arc).
- A record is verified only when start_m and end_m are complete (X, Y and Z).
- GRBL_11 with G90.1 is UNVERIFIED; native GRBL arcs include its near-zero full-turn rule.
"""

import math
import re
from ctypes import c_float
from dataclasses import replace
from typing import Dict, List, Optional, Tuple

from appParsers.ParseGCode import CHANGE_DIA_RE, COMMENT_RE, COMMENT_TEXT_RE, HEADER_DIA_RE, WORD_RE
from appCommon.machine_profile.records import Frame, MotionRecord, Setup

MM_PER_IN = 25.4
TWO_PI = 2.0 * math.pi
GRBL_ARC_EPSILON = 5e-7
AXIS_INDEX = {'X': 0, 'Y': 1, 'Z': 2}
AXIS_NAME = 'XYZ'
WCS_IDS = {54.0: 'G54', 55.0: 'G55', 56.0: 'G56', 57.0: 'G57', 58.0: 'G58', 59.0: 'G59',
           59.1: 'G59.1', 59.2: 'G59.2', 59.3: 'G59.3'}
WCS_BY_P = dict(enumerate(WCS_IDS.values(), start=1))
KNOWN_LETTERS = 'GMXYZIJKRFSTPLN'
EXPR_AXIS_RE = re.compile(r'([XYZ])\s*[#\[]')
CANNED = frozenset((73.0, 74.0, 76.0) + tuple(float(x) for x in range(81, 90)))
PROBES = frozenset((38.2, 38.3, 38.4, 38.5))
# the first block of a HEIDENHAIN DIN/ISO program: '%<name> G71 *' (G70 = inch)
HEIDENHAIN_ENVELOPE_RE = re.compile(r'^\s*%[^*]*?\bG7([01])\s*\*\s*$', re.IGNORECASE)
# the motion mode of the record of a program that sets spindle speeds but has no move
SPINDLE_ONLY = 'spindle only'
# half of the last digit of a position report in inch ($13=1: 4 decimals), in mm
INCH_REPORT_ERROR = 0.5e-4 * MM_PER_IN
# motion that the check cannot see: an O-word subprogram call, or a G word built from an expression
HIDDEN_MOTION_RE = re.compile(r'^\s*(?:N\s*\d+\s*)?O.*CALL|G\s*[#\[]')
# G words outside the supported set that move nothing: any other unknown G word can move the machine
STILL_G = frozenset((7.0, 8.0, 9.0, 15.0, 16.0, 22.0, 23.0, 28.1, 30.1, 43.2, 50.0, 50.1, 51.0, 51.1, 52.0, 61.1,
                     67.0, 68.0, 69.0, 70.0, 71.0, 92.2, 92.3, 96.0, 97.0, 98.0, 99.0))
FEED_MODE_REASONS = {'G93': 'G93 inverse time feed is not verified',
                     'G95': 'G95 feed per revolution is not verified'}
SUPPORTED = frozenset((0.0, 1.0, 2.0, 3.0, 4.0, 10.0, 17.0, 18.0, 19.0, 20.0, 21.0, 28.0, 30.0, 43.1, 49.0, 53.0,
                       90.0, 91.0, 90.1, 91.1, 92.0, 92.1, 94.0)) | PROBES | frozenset(WCS_IDS)


def _label(value: float) -> str:
    return 'G%d' % value if value == int(value) else 'G%g' % value


def dwell_x_is_time(setup: Setup, code: str, g) -> bool:
    """
    Whether the X of a G4 block is the dwell time. GRBL (the live controller, a GRBL preprocessor) reads only P as
    the time, X is a position. Other dialects read X as the time when the block has no P word and no motion word.

    :param code: the block in upper case, without comments
    :param g: the G values of the block
    """
    if setup.source == 'controller' or 'grbl' in (setup.dialect or '').lower():
        return False
    return 'P' not in code and not any(x in (0.0, 1.0, 2.0, 3.0) or x in CANNED or x in PROBES for x in g)


def heidenhain_units(text: str) -> Optional[str]:
    """The units of a HEIDENHAIN DIN/ISO program ('mm', 'inch'); None: the text is not one."""
    match = HEIDENHAIN_ENVELOPE_RE.match(text.lstrip().split('\n', 1)[0].rstrip('\r'))
    return None if match is None else ('inch' if match.group(1) == '0' else 'mm')


def heidenhain_code(body: str) -> Optional[str]:
    """
    The words of a HEIDENHAIN block 'N<n> <words> *': the block number, the end mark and the comments are blanked,
    so each word keeps its column. None: the line holds words but is not such a block.
    """
    code = COMMENT_RE.sub(lambda m: ' ' * len(m.group(0)), body)
    # a ';' comment swallows the end mark of its own block
    if re.fullmatch(r'\s*(N\d+)?\s*\*?\s*', code, re.IGNORECASE):
        return ' ' * len(body)
    match = re.fullmatch(r'(\s*N\d+(?![\d.]))(.*)\*(\s*)', code, re.IGNORECASE)
    if match is None:
        return None
    return ' ' * len(match.group(1)) + match.group(2) + ' ' + match.group(3)


class _State:
    def __init__(self, setup: Setup, numeric=False):
        self.q = _f32 if numeric else float
        self.units = setup.units
        self.dist = setup.distance_mode
        self.arc_mode = setup.arc_mode
        self.plane = setup.plane
        self.mode = setup.motion_mode
        self.dialect = setup.dialect
        self.wcs: Dict[str, list] = {k: list(v) for k, v in (setup.wcs_offsets or {}).items()}
        self.active = setup.active_wcs
        self.g92 = list(setup.g92) if setup.g92 is not None else [None, None, None]
        self.tlo = [*setup.tlo_xy, setup.tlo]
        self.m = list(setup.start) if setup.start is not None else [None, None, None]
        self.w = [None, None, None]
        self.feed = setup.feed if setup.feed_mode == 'G94' else None
        self.s_val = setup.speed
        self.spindle = setup.spindle in (3, 4)
        self.s_events: List[Tuple[int, float]] = []
        self.tool: Optional[int] = None
        self.tool_next: Optional[int] = None
        self.dia: Optional[float] = None
        self.pending: List[str] = []
        self.sticky: Dict[str, str] = {}
        self.heidenhain = False
        # a feed mode other than G94 stays until the program changes it
        self.feed_mode = setup.feed_mode
        if self.feed_mode in FEED_MODE_REASONS:
            self.sticky[self.feed_mode] = FEED_MODE_REASONS[self.feed_mode]
        # the Sinumerik ISO dialect (G291); `started`: a block with code was read
        self.iso = False
        self.started = False
        if numeric:
            for values in [self.m, self.g92, self.tlo, *self.wcs.values()]:
                values[:] = [None if v is None else self.q(v) for v in values]
        self.recompute_w()

    # ---- units and offsets
    @property
    def f(self) -> Optional[float]:
        return {'mm': 1.0, 'inch': MM_PER_IN}.get(self.units)

    def off(self, a: int) -> Optional[float]:
        slot = self.wcs.get(self.active) if self.active else None
        base = slot[a] if slot is not None else None
        g = self.g92[a]
        t = self.tlo[a]
        if base is None or g is None or t is None:
            return None
        return self.q(self.q(base + g) + t)

    def sync(self):
        for a in range(3):
            off = self.off(a)
            if off is None:
                continue
            if self.m[a] is None and self.w[a] is not None:
                self.m[a] = self.w[a] + off
            elif self.w[a] is None and self.m[a] is not None:
                self.w[a] = self.m[a] - off

    def recompute_w(self):
        for a in range(3):
            off = self.off(a)
            self.w[a] = None if off is None or self.m[a] is None else self.m[a] - off

    def frame(self) -> Frame:
        slot = self.wcs.get(self.active) if self.active else None
        return Frame(wcs_id=self.active, wcs_offset=tuple(slot) if slot is not None else None,
                     g92=tuple(self.g92), tlo=self.tlo[2], units=self.units, tlo_xy=tuple(self.tlo[:2]))

    def slot(self, wcs_id: str) -> list:
        return self.wcs.setdefault(wcs_id, [None, None, None])


def _complete(p) -> Optional[Tuple[float, float, float]]:
    return tuple(p) if all(v is not None for v in p) else None


def _unknown_text(p, what: str, state: _State) -> str:
    axes = [AXIS_NAME[a] for a in range(3) if p[a] is None]
    text = '%s position unknown (%s)' % (what, ','.join(axes))
    no_offset = [AXIS_NAME[a] for a in range(3) if p[a] is None and state.off(a) is None]
    if no_offset:
        text += '; offset unknown (%s)' % ','.join(no_offset)
    return text


def _f32(value):
    return c_float(value).value


def _grbl_number(word, limit):
    """GRBL read_float counts leading zeroes against the firmware limit, then scales in float32."""
    whole, _, fraction = word.lstrip('+-').partition('.')
    digits = (whole + fraction)[:limit]
    value = _f32(int(digits))
    exponent = len(whole) - len(digits)
    while exponent <= -2:
        value = _f32(value * _f32(0.01))
        exponent += 2
    if exponent == -1:
        value = _f32(value * _f32(0.1))
    while exponent > 0:
        value = _f32(value * 10)
        exponent -= 1
    return -value if word.startswith('-') else value


def _inch_report(setup: Setup) -> bool:
    """A report has 3 decimals in mm and 4 in inch: a controller value between the mm steps was read in inch."""
    if setup.source != 'controller':
        return False
    if setup.report_inches is not None:
        return setup.report_inches      # $13 was read: no need to guess from the values
    points = list((setup.wcs_offsets or {}).values()) + [setup.g92, setup.start, (setup.tlo,), setup.tlo_xy]
    return any(abs(v * 1000 - round(v * 1000)) > 1e-6 and abs(v / MM_PER_IN * 1e4 - round(v / MM_PER_IN * 1e4)) < 1e-6
               for p in points if p is not None for v in p if v is not None)


class _Interpreter:
    def __init__(self, setup: Setup, controller_math=False):
        self.setup = setup
        self.axes = setup.axes or 'XYZ'
        self.records: List[MotionRecord] = []
        dialect = (setup.dialect or '').lower()
        self.grbl_arcs = 'grbl' in dialect or (setup.source == 'controller' and dialect not in ('ecut', 'e-cut'))
        self.grbl_digits = setup.grbl_digits or (9 if 'grblhal' in dialect and setup.source != 'controller' else 8)
        # Nominal interpretation remains available to geometric rewriting. Safety checks walk
        # the emitted words with the controller's parser and round every stored operation.
        self.numeric = controller_math and self.grbl_arcs
        self.s = _State(setup, numeric=self.numeric)
        self.truncated = False
        self.grbl_xy = None
        self.report_error = INCH_REPORT_ERROR if _inch_report(setup) else 0.0
        # the line of the last block with hidden motion that no move follows
        self.hidden_line = None

    # ------------------------------------------------------------ lexer
    def run(self, text: str) -> List[MotionRecord]:
        grbl = self.setup.source == 'controller' or 'grbl' in (self.setup.dialect or '').lower()
        units = heidenhain_units(text)
        if units is not None:
            # the unit word of the envelope is the unit of the program, not the unit of the application
            self.s.heidenhain = True
            self.s.units = units
        for number, raw in enumerate(text.splitlines(), start=1):
            if raw.lstrip()[:1] == '%':
                continue
            for m in COMMENT_TEXT_RE.finditer(raw):
                self._comment((m.group(1) if m.group(1) is not None else m.group(2)).upper())
            code = COMMENT_RE.sub(' ', raw).upper()
            if self.s.heidenhain:
                block = heidenhain_code(raw)
                if block is None:
                    self.s.pending.append('not a HEIDENHAIN DIN/ISO block (N.. .. *)')
                elif block.lstrip()[:1] == '%':
                    # the numbered end block of the program
                    continue
                else:
                    code = COMMENT_RE.sub(' ', block).upper()
            if grbl and not self.s.heidenhain:
                code = ''.join(code.split())
            tokens = WORD_RE.findall(code)
            if self.grbl_arcs:
                self.grbl_words = {k: v for k, v in tokens if k in 'XYIJ'}
                # Rewriters keep ordinary decimals nominal; the output check also parses
                # short length words, whose binary32 rounding can change the emitted path.
                words = []
                for letter, value in tokens:
                    overlong = len(value.lstrip('+-').replace('.', '')) > self.grbl_digits
                    if overlong:
                        self.truncated = True
                    if overlong or (self.numeric and letter in 'XYZIJKRF'):
                        words.append((letter, _grbl_number(value, self.grbl_digits)))
                    else:
                        words.append((letter, float(value)))
            else:
                words = [(letter, float(value)) for letter, value in tokens]
            leftover = WORD_RE.sub(' ', code).strip()
            if not words and not leftover:
                continue
            self._block(number, raw, words, leftover, code)
            if grbl and not self.s.heidenhain and any(k == 'M' and v in (2, 30) for k, v in words):
                # GRBL executes this block first. Units, G92, tool offset and machine position survive.
                s = self.s
                s.sync()
                s.active, s.dist, s.plane, s.mode = 'G54', 'G90', 'G17', 'G1'
                s.recompute_w()
                if s.feed_mode != 'G94':
                    s.feed = None
                s.feed_mode = 'G94'
                for mode in FEED_MODE_REASONS:
                    s.sticky.pop(mode, None)
                s.spindle = False
        events = tuple(self.s.s_events)
        if events:
            # the speeds after the last move: the last record carries them, or a spindle-only record without a move
            if self.records:
                last = self.records[-1]
                self.records[-1] = replace(last, s_events=last.s_events + events)
            else:
                w = tuple(self.s.w)
                self.records.append(MotionRecord(line=events[0][0], block='', start_w=w, end_w=w,
                                                 frame=self.s.frame(), motion_mode=SPINDLE_ONLY, s_events=events))
        # a call or a macro after the last move can move the machine: its reason needs a record without a move
        if self.hidden_line is not None:
            w = tuple(self.s.w)
            self.records.append(MotionRecord(line=self.hidden_line, block='', start_w=w, end_w=w, frame=self.s.frame(),
                                             unverified_reason='; '.join(dict.fromkeys(self.s.pending))))
        return self.records

    def _comment(self, up: str):
        s = self.s
        m = HEADER_DIA_RE.match(up)
        if m:
            factor = {'MM': 1.0, 'IN': MM_PER_IN}.get(m.group(2), s.f)
            s.dia = float(m.group(1)) * factor if factor else None
            return
        m = CHANGE_DIA_RE.search(up)
        if m:
            s.dia = float(m.group(1)) * s.f if s.f else None

    # ------------------------------------------------------------ one block
    def _block(self, number, raw, words, leftover, code):
        s = self.s
        g, mcodes, vals, ax = [], [], {}, {}
        first_block, s.started = not s.started, True
        if HIDDEN_MOTION_RE.search(code):
            self.hidden_line = number
        # G64 P Q set the path tolerance, they move nothing
        path_mode = any(letter == 'G' and round(v, 2) == 64.0 for letter, v in words)
        for letter, v in words:
            if path_mode and letter in 'PQ':
                continue
            if letter == 'G':
                g.append(round(v, 2))
            elif letter == 'M':
                mcodes.append(round(v))
            elif letter in KNOWN_LETTERS:
                vals[letter] = v
                if letter in AXIS_INDEX:
                    ax[AXIS_INDEX[letter]] = v
            elif letter == 'A' and 'A' in self.axes:
                # a rotary axis of the controller: the bed, depth and feed checks do not cover it
                s.pending.append('axis A is not checked')
            else:
                s.pending.append('word %s%g is outside the supported set' % (letter, v))
        unk = set()
        if leftover:
            s.pending.append('expression or unreadable text')
            unk = {AXIS_INDEX[a] for a in EXPR_AXIS_RE.findall(code)}
            for a in unk:
                ax.pop(a, None)

        x_is_time = 4.0 in g and dwell_x_is_time(self.setup, code, g)
        if x_is_time:
            # the X, S and F words of this dwell can be its time, not a position, a spindle speed or a feed
            ax.pop(0, None)
            for letter in ('X', 'F') if {3, 4} & set(mcodes) else ('X', 'F', 'S'):
                vals.pop(letter, None)

        if 291.0 in g:
            if first_block and len(words) == 1 and not leftover:
                s.iso = True
                return
            s.sticky['G291'] = 'G291 is verified only alone in the first block'
        elif s.iso and any('.' not in value and float(value) != 0.0
                           for letter, value in WORD_RE.findall(code)
                           # the X of a dwell is a time
                           if letter in ('YZIJKR' if x_is_time else 'XYZIJKR')):
            # the control may read such a value as a count of its smallest increment
            s.sticky['ISO'] = 'a length without a decimal point is not verified in the ISO dialect'

        if 'S' in vals:
            s.s_val = vals['S']
        if 'T' in vals:
            s.tool_next = int(vals['T'])
        for mc in mcodes:
            # macro and subprogram calls: G65/G66 are in the unknown G words below
            if mc in (98, 198):
                self.hidden_line = number
            if mc == 6:
                if s.tool_next is None:
                    s.pending.append('M6 without a T word')
                else:
                    s.tool = s.tool_next
            elif mc in (3, 4):
                s.spindle = True
            elif mc == 5:
                s.spindle = False
            elif mc not in (0, 2, 30):
                s.pending.append('word M%d is outside the supported set' % mc)
        if s.spindle and s.s_val is not None and ('S' in vals or any(mc in (3, 4) for mc in mcodes)):
            s.s_events.append((number, s.s_val))

        consumer = None
        motion = None
        g53 = False
        for x in g:
            if x == 291.0:
                continue
            if s.heidenhain and x in (20.0, 21.0):
                s.sticky['G20'] = '%s is not a unit word of HEIDENHAIN' % _label(x)
            elif x == 20.0:
                s.units = 'inch'
            elif x == 21.0:
                s.units = 'mm'
            elif x in (17.0, 18.0, 19.0):
                s.plane = _label(x)
            elif x in (90.0, 91.0):
                s.dist = _label(x)
            elif x in (90.1, 91.1):
                s.arc_mode = _label(x)
            elif x in (93.0, 94.0, 95.0):
                if x == 94.0 and s.feed_mode in FEED_MODE_REASONS:
                    # the F word of the other mode is not a feed per minute
                    s.feed = None
                s.feed_mode = _label(x)
                for mode in FEED_MODE_REASONS:
                    s.sticky.pop(mode, None)
                if s.feed_mode in FEED_MODE_REASONS:
                    s.sticky[s.feed_mode] = FEED_MODE_REASONS[s.feed_mode]
            elif x in (4.0, 61.0, 64.0):
                # a dwell or a path mode: no coordinate changes
                pass
            elif x == 40.0:
                s.sticky.pop('G41', None)
            elif x in (41.0, 42.0):
                s.sticky['G41'] = '%s cutter compensation is not verified' % _label(x)
            elif 54.0 <= x < 60.0:
                s.sync()
                s.active = WCS_IDS.get(x)
                if s.active is None:
                    s.pending.append('%s work coordinate system is unknown' % _label(x))
                s.recompute_w()
            elif x == 53.0:
                g53 = True
            elif x in (0.0, 1.0, 2.0, 3.0) or x in PROBES:
                motion = _label(x)
                s.mode = motion
            elif x in (92.1, 49.0):
                # GRBL computes the target with the old offsets, then cancels them.
                continue
            elif x in (10.0, 92.0, 43.1, 28.0, 30.0):
                consumer = x
            elif x in CANNED:
                s.mode = 'unsupported ' + _label(x)
                s.pending.append('%s canned cycle is not verified' % _label(x))
            elif x == 80.0:
                # cancels a canned cycle: an axis word needs a new motion word
                s.mode = None
            elif x == 43.0:
                s.sync()
                s.tlo[2] = None
                s.recompute_w()
                s.pending.append('G43 uses the tool table (not verified)')
            else:
                s.pending.append('word %s is outside the supported set' % _label(x))
                if x not in STILL_G:
                    self.hidden_line = number

        # the F word is in the units of its block: a G20/G21 of the same block applies first
        if 'F' in vals:
            s.feed = s.q(vals['F'] * s.q(s.f)) if s.f else None
            if s.feed is not None and s.heidenhain and s.units == 'inch':
                # G70 programs the feed in 1/10 inch/min
                s.feed /= 10.0

        has_arc_words = any(k in vals for k in 'IJKR')
        if consumer is not None:
            self._consume(number, raw, consumer, vals, ax, unk)
        elif ax or unk or any(k == 'A' for k, _ in words) or (has_arc_words and s.mode in ('G2', 'G3')):
            self._motion(number, raw, s.mode, vals, ax, unk, g53=g53)
        elif has_arc_words or (g53 and not ax):
            s.pending.append('arc word without an arc move')
        if 92.1 in g or 49.0 in g:
            s.sync()
            if 92.1 in g:
                s.g92 = [0.0, 0.0, 0.0]
            if 49.0 in g:
                s.tlo = [0.0, 0.0, 0.0]
                s.sticky.pop('G43.1', None)
            s.recompute_w()

    # ------------------------------------------------------------ consumers of axis words
    def _consume(self, number, raw, x, vals, ax, unk):
        s = self.s
        f = s.f
        s.sync()
        if x == 43.1:
            if set(ax) - {2} or 2 not in ax:
                s.pending.append('G43.1 needs a Z word only')
            for a in (0, 1):
                if s.tlo[a] != 0.0 or a in ax or a in unk:
                    s.tlo[a] = None
                    s.sticky['G43.1'] = 'G43.1 with a vector tool offset is not verified'
            s.tlo[2] = s.q(ax[2] * s.q(f)) if (2 in ax and f) else None
            s.recompute_w()
        elif x == 92.0:
            if not ax and not unk:
                s.pending.append('G92 without axis words')
            for a in range(3):
                if a not in ax and a not in unk:
                    continue
                slot = s.wcs.get(s.active) if s.active else None
                base = slot[a] if slot is not None else None
                t = s.tlo[a]
                if a in unk or f is None or base is None or t is None or s.m[a] is None:
                    s.g92[a] = None
                else:
                    v = s.q(ax[a] * s.q(f))
                    s.g92[a] = s.q(s.q(s.q(s.m[a] - base) - v) - t)
                s.w[a] = ax[a] * f if (a in ax and f) else None
        elif x == 10.0:
            self._g10(vals, ax, unk)
        else:
            self._home(number, raw, 'G28' if x == 28.0 else 'G30', vals, ax, unk)

    def _g10(self, vals, ax, unk):
        s = self.s
        f = s.f
        level = vals.get('L')
        p = vals.get('P')
        if level not in (2.0, 20.0) or p is None or 'R' in vals:
            s.pending.append('G10 form is not verified')
            return
        p = int(p)
        wcs_id = s.active if p == 0 else WCS_BY_P.get(p)
        if wcs_id is None:
            s.pending.append('G10 P%d: WCS is unknown' % p)
            return
        slot = s.slot(wcs_id)
        for a in range(3):
            if a not in ax and a not in unk:
                continue
            if a in unk or f is None:
                slot[a] = None
            elif level == 2.0:
                slot[a] = s.q(ax[a] * s.q(f))
            else:
                t = s.tlo[a]
                if s.m[a] is None or s.g92[a] is None or t is None:
                    slot[a] = None
                else:
                    v = s.q(ax[a] * s.q(f))
                    slot[a] = s.q(s.q(s.q(s.m[a] - s.g92[a]) - v) - t)
        s.recompute_w()

    def _home(self, number, raw, name, vals, ax, unk):
        s = self.s
        if ax or unk:
            self._motion(number, raw, 'G0', vals, ax, unk)
        s.sync()
        start_w, start_m = tuple(s.w), tuple(s.m)
        reason = '%s position is not stored in the profile' % name
        if _complete(start_m) is None:
            reason += '; start position unknown'
        self._emit(number, raw, name, start_w, (None, None, None), start_m, None, [reason])
        s.m = [None, None, None]
        s.w = [None, None, None]

    # ------------------------------------------------------------ motion
    def _motion(self, number, raw, mode, vals, ax, unk, g53=False):
        s = self.s
        f = s.f
        reasons: List[str] = []
        s.sync()
        start_w, start_m = tuple(s.w), tuple(s.m)
        probe = mode in PROBES_LABELS
        canned = mode is None or mode.startswith('unsupported')
        if canned:
            reasons.append('motion mode unknown' if mode is None else mode)
        elif g53 and mode not in ('G0', 'G1'):
            reasons.append('G53 with %s' % mode)
            canned = True
        if canned:
            end_w = end_m = (None, None, None)
            s.m = [None, None, None]
            s.w = [None, None, None]
            self._emit(number, raw, mode, start_w, end_w, start_m, None, reasons)
            return
        for a in range(3):
            if a in unk:
                s.m[a] = s.w[a] = None
                reasons.append('%s value is an expression' % AXIS_NAME[a])
            elif a in ax:
                if f is None:
                    s.m[a] = s.w[a] = None
                    reasons.append('units unknown')
                    continue
                v = s.q(ax[a] * s.q(f))
                if g53:
                    s.m[a] = v
                    off = s.off(a)
                    s.w[a] = None if off is None else v - off
                elif s.dist == 'G90':
                    off = s.off(a)
                    s.w[a] = v
                    if off is None:
                        s.m[a] = None
                    elif self.numeric:
                        base = s.q(s.wcs[s.active][a] + s.g92[a])
                        s.m[a] = s.q(s.q(v + base) + s.tlo[a])
                    else:
                        s.m[a] = v + off
                elif s.dist == 'G91':
                    s.m[a] = None if s.m[a] is None else s.q(s.m[a] + v)
                    s.w[a] = None if s.w[a] is None else s.w[a] + v
                else:
                    s.m[a] = s.w[a] = None
                    reasons.append('distance mode unknown')
        s.sync()
        end_w, end_m = tuple(s.w), tuple(s.m)
        # Keep the controller's parsed coordinates separate from nominal geometry
        # used by transformations and by the rest of the profile checks.
        if self.numeric:
            self.grbl_start, self.grbl_xy = start_m[:2], end_m[:2]
        elif self.grbl_arcs and f is not None:
            self.grbl_start = self.grbl_xy or start_m[:2]
            xy = list(self.grbl_start)
            for a, letter in enumerate('XY'):
                if a not in ax or end_m[a] is None or letter not in self.grbl_words:
                    if a in unk or xy[a] is None:
                        xy[a] = end_m[a]
                    continue
                v = _f32(_grbl_number(self.grbl_words[letter], self.grbl_digits) * _f32(f))
                if g53:
                    base = 0.0
                elif s.dist == 'G91':
                    base = self.grbl_start[a]
                else:
                    # GRBL adds the two float32 offsets before adding the programmed coordinate.
                    base = _f32(_f32(s.wcs[s.active][a]) + _f32(s.g92[a])) + s.tlo[a]
                xy[a] = _f32(_f32(base) + v) if base is not None else end_m[a]
            self.grbl_xy = tuple(xy)
        arc = None
        if mode in ('G2', 'G3'):
            arc = self._arc(mode, vals, start_m, end_m, reasons)
        if probe:
            for a in range(3):
                if a in ax or a in unk:
                    if start_m[a] is None or end_m[a] is None or end_m[a] != start_m[a]:
                        s.m[a] = s.w[a] = None
        no_xy = mode in ('G0', 'G1') or probe
        no_xy = no_xy and not ({0, 1} & (set(ax) | set(unk)))
        self._emit(number, raw, mode, start_w, end_w, start_m, end_m, reasons, arc, no_xy)

    def _arc(self, mode, vals, start_m, end_m, reasons):
        s = self.s
        f = s.f
        if s.heidenhain:
            # I J are not read as in the other dialects (they set the circle center of the TNC)
            reasons.append('arcs of a HEIDENHAIN program are not verified')
            return None
        if s.plane != 'G17':
            reasons.append('arc in plane %s is not verified' % (s.plane or 'unknown'))
            return None
        if 'K' in vals:
            reasons.append('arc with K word is not verified')
            return None
        if f is None:
            reasons.append('units unknown')
            return None
        if _complete(start_m) is None or _complete(end_m) is None:
            return None
        sx, sy = start_m[0], start_m[1]
        ex, ey = end_m[0], end_m[1]
        coincident = math.hypot(ex - sx, ey - sy) < 1e-9
        cw = mode == 'G2'
        if 'R' in vals:
            if 'I' in vals or 'J' in vals:
                reasons.append('arc with R and I J words')
                return None
            if coincident:
                reasons.append('R arc with an end point equal to the start')
                return None
            r = vals['R'] * f
            d = math.hypot(ex - sx, ey - sy)
            h2 = r * r - d * d / 4.0
            if h2 < 0 and d / 2.0 - abs(r) > 0.01:
                reasons.append('R is smaller than half of the chord')
                return None
            h = math.sqrt(max(h2, 0.0))
            sign = 1.0 if cw else -1.0
            if r < 0:
                sign = -sign
            dx, dy = ex - sx, ey - sy
            cx = (sx + ex) / 2.0 + sign * h * dy / d
            cy = (sy + ey) / 2.0 - sign * h * dx / d
            if self.numeric:
                # gcode.c constructs the R center from the rounded chord, not its
                # nominal decimal endpoints. Preserve diameters (h == 0) as half turns.
                q = s.q
                r = q(vals['R'] * q(f))
                dx, dy = q(ex - sx), q(ey - sy)
                h2 = q(q(q(4.0 * r) * r) - q(dx * dx))
                h2 = q(h2 - q(dy * dy))
                if h2 < 0:
                    reasons.append('R is smaller than half of the controller chord')
                    return None
                h = q(-q(math.sqrt(h2)) / q(math.hypot(dx, dy)))
                if not cw:
                    h = -h
                if r < 0:
                    h = -h
                i = q(0.5 * q(dx - q(dy * h)))
                j = q(0.5 * q(dy + q(dx * h)))
                cx, cy = q(sx + i), q(sy + j)
        elif 'I' in vals or 'J' in vals:
            i, j = (s.q(vals.get(k, 0.0) * s.q(f)) for k in 'IJ')
            if s.arc_mode == 'G91.1':
                cx, cy = s.q(sx + i), s.q(sy + j)
            elif s.arc_mode == 'G90.1':
                if s.dialect == 'GRBL_11':
                    reasons.append('G90.1 is not verified for GRBL_11')
                    return None
                ox, oy = s.off(0), s.off(1)
                if ox is None or oy is None:
                    reasons.append('offset unknown for the G90.1 center')
                    return None
                cx, cy = i + ox, j + oy
            else:
                reasons.append('arc distance mode unknown')
                return None
        else:
            reasons.append('arc without I J or R')
            return None
        r0, r1 = math.hypot(sx - cx, sy - cy), math.hypot(ex - cx, ey - cy)
        if arc_end_off_circle(r0, r1):
            reasons.append('the end point is not on the arc: radius %.4f at the start, %.4f at the end' % (r0, r1))
            return None
        turns = vals.get('P', 1.0)
        if turns < 1 or turns != int(turns):
            reasons.append('arc P word is not a whole number of turns')
            return None
        a0 = math.atan2(sy - cy, sx - cx)
        a1 = math.atan2(ey - cy, ex - cx)
        extent = (a0 - a1) % TWO_PI if cw else (a1 - a0) % TWO_PI
        rounding_error = 0.0
        if self.numeric:
            # mc_arc starts with -offset, which need not equal start - rounded_center.
            rx, ry = -i, -j
            if 'R' not in vals and s.arc_mode == 'G90.1':
                rx, ry = s.q(sx - cx), s.q(sy - cy)
            tx, ty = s.q(ex - cx), s.q(ey - cy)
            cross = s.q(s.q(rx * ty) - s.q(ry * tx))
            dot = s.q(s.q(rx * tx) + s.q(ry * ty))
            angle = s.q(math.atan2(cross, dot))
            if cw:
                if angle >= -GRBL_ARC_EPSILON:
                    angle = s.q(angle - s.q(TWO_PI))
            elif angle <= GRBL_ARC_EPSILON:
                angle = s.q(angle + s.q(TWO_PI))
            extent = abs(angle)
            # Rotation preserves the distance between these two start vectors. This
            # bounds the whole controller sweep, without refusing harmless small arcs.
            rounding_error = math.hypot(sx - cx - rx, sy - cy - ry)
        elif coincident:
            extent = TWO_PI
        elif extent < math.pi and self.grbl_arcs:
            # GRBL 1.1h mc_arc adds a turn when the single-precision directed travel is at or
            # below the epsilon (even distinct endpoints can round to the same position, far from
            # machine zero). atan2 gives -pi or +pi for a half circle: GRBL then makes a half turn.
            rx, ry = _f32(sx - cx), _f32(sy - cy)
            if 'R' not in vals and s.arc_mode == 'G91.1':
                rx, ry = (-_f32(_grbl_number(self.grbl_words.get(k, '0'), self.grbl_digits) * _f32(f))
                          for k in 'IJ')
            px, py = self.grbl_start
            tx = _f32(self.grbl_xy[0] - _f32(_f32(px) - rx))
            ty = _f32(self.grbl_xy[1] - _f32(_f32(py) - ry))
            cross = _f32(_f32(rx * ty) - _f32(ry * tx))
            dot = _f32(_f32(rx * tx) + _f32(ry * ty))
            angle = _f32(math.atan2(-cross if cw else cross, dot))
            if -math.pi / 2 < angle <= GRBL_ARC_EPSILON:
                extent += TWO_PI
        # P = the number of turns: each turn after the first adds a full circle
        extent += (int(turns) - 1) * TWO_PI
        return (cx, cy, start_m[2]), 'cw' if cw else 'ccw', extent, rounding_error

    # ------------------------------------------------------------ record
    def _emit(self, number, raw, mode, start_w, end_w, start_m, end_m, reasons, arc=None, no_xy=False):
        s = self.s
        s_events, s.s_events = tuple(s.s_events), []
        reasons = list(reasons) + s.pending + list(s.sticky.values())
        s.pending = []
        # this move takes the reasons, those of hidden motion before it included
        self.hidden_line = None
        sm = _complete(start_m)
        em = _complete(end_m) if end_m is not None else None
        if sm is None:
            reasons.append(_unknown_text(start_m, 'start', s))
        if end_m is not None and em is None:
            reasons.append(_unknown_text(end_m, 'end', s))
        # the geometry of an arc stays with an unrelated reason (M8), so the check still follows its path
        if arc is not None:
            center, direction, extent, rounding_error = arc
        else:
            center = direction = extent = None
            rounding_error = 0.0
        # an unknown (None) or other feed mode: the F value can not be compared with a limit in mm/min
        feed = s.feed if s.feed_mode == 'G94' else None
        # each reported offset that is in use adds its own rounding; the position alone counts as one
        wcs = (s.wcs.get(s.active) if s.active else None) or (0.0, 0.0, 0.0)
        report_error = tuple(self.report_error * max(1, sum(1 for v in (wcs[a], s.g92[a], s.tlo[a]) if v))
                             for a in range(3))
        self.records.append(MotionRecord(
            line=number, block=raw.strip(), start_w=tuple(start_w), end_w=tuple(end_w), frame=s.frame(),
            start_m=sm, end_m=em, motion_mode=mode, arc_center=center, arc_direction=direction,
            arc_extent=extent, arc_rounding_error=rounding_error, feed=feed,
            s=s.s_val if s.spindle else None, tool=s.tool, tool_diameter=s.dia,
            unverified_reason='; '.join(dict.fromkeys(reasons)) if reasons else None,
            end_m_axes=None if end_m is None else tuple(end_m), s_events=s_events, no_xy_motion=no_xy,
            report_error=report_error))


PROBES_LABELS = frozenset(_label(x) for x in PROBES)


def arc_end_off_circle(r0: float, r1: float) -> bool:
    """
    True when the end point of an I/J arc is not on its circle (radii in mm), with the rule of GRBL (error 33): the
    radii differ by more than 0.005 mm and by more than 0.5 mm or 0.1 % of the radius. The controller refuses it.
    """
    delta = abs(r1 - r0)
    return delta > 0.005 and (delta > 0.5 or delta > 0.001 * r0)


def interpret(text: str, setup: Setup) -> List[MotionRecord]:
    """Walk the G-code text from the state of `setup` and return one MotionRecord for each motion block."""
    return _Interpreter(setup).run(text)


def interpretations_for_check(text: str, setup: Setup):
    """An unidentified controller may be grblHAL in compatibility mode. Check both complete paths."""
    interpreter = _Interpreter(setup, controller_math=True)
    yield interpreter.run(text)
    if interpreter.truncated and setup.source == 'controller' and setup.grbl_digits is None:
        yield _Interpreter(replace(setup, grbl_digits=9), controller_math=True).run(text)
