# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     11/26/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################
"""Job time of the GRBL Sender: the duration of each stream line, the time that is left, the clock text."""

import dataclasses
import itertools
import math
import re

from appPlugins.Common.ecut.ecut_planner import SCURVE_PEAK
from appPlugins.Common.gcode_segment import _ModalState, _COMMENT_RE, _WORD_RE, _words
from appPlugins.Common.grbl.grbl_client import dwell_seconds

DEFAULT_RAPID_MM_MIN = 3000.0


def rapid_rate(settings=None, profile_rapid=None):
    """
    :param settings: the parsed `$$` values of the controller ({110: 5000.0, 111: 5000.0}), or None
    :param profile_rapid: `rapid_max` of the active machine profile (mm/min), or None
    :return: the rapid rate in mm/min: min($110, $111), else the profile, else 3000
    """
    rates = []
    for key in (110, 111):
        try:
            value = float((settings or {}).get(key))
        except (TypeError, ValueError):
            continue
        if value > 0.0:
            rates.append(value)
    if rates:
        return min(rates)
    if profile_rapid and profile_rapid > 0.0:
        return float(profile_rapid)
    return DEFAULT_RAPID_MM_MIN


# G17, G18, G19: the 2 axes of the plane (right-handed, G2 turns clockwise), their center words, the helix axis
_PLANES = {17: ('X', 'Y', 'I', 'J', 'Z'), 18: ('Z', 'X', 'K', 'I', 'Y'), 19: ('Y', 'Z', 'J', 'K', 'X')}


def _arc_length(start, end, words, motion, plane=17):
    """:return: the length of a G2/G3 arc in the plane G17/G18/G19 (no helix part), or 0.0 if it can not be told."""
    values = {}
    for letter, value in words:
        values[letter] = value
    turns = values.get('P', 1.0)
    if not math.isfinite(turns) or turns < 1 or turns != int(turns):
        return 0.0
    # As in the machine profile, each turn after the first adds a full circle.
    extra_sweep = (turns - 1) * math.tau
    first, second, first_word, second_word, _helix = _PLANES[plane]
    if start[first] is None or start[second] is None or end[first] is None or end[second] is None:
        return 0.0
    chord = math.hypot(end[first] - start[first], end[second] - start[second])
    if first_word in values or second_word in values:
        cx = start[first] + values.get(first_word, 0.0)
        cy = start[second] + values.get(second_word, 0.0)
        radius = math.hypot(start[first] - cx, start[second] - cy)
        if radius == 0.0:
            return 0.0
        a0 = math.atan2(start[second] - cy, start[first] - cx)
        a1 = math.atan2(end[second] - cy, end[first] - cx)
        sweep = (a0 - a1) if motion == 2 else (a1 - a0)
        sweep %= 2.0 * math.pi
        if sweep < 1e-9:
            sweep = 2.0 * math.pi
        return radius * (sweep + extra_sweep)
    if 'R' in values:
        radius = abs(values['R'])
        if radius == 0.0 or chord == 0.0 or chord > 2.0 * radius + 1e-9:
            return 0.0
        angle = 2.0 * math.asin(min(1.0, chord / (2.0 * radius)))
        if values['R'] < 0.0:
            angle = 2.0 * math.pi - angle
        return radius * (angle + extra_sweep)
    return 0.0


INCH_PER_MM = 0.0393701     # the constant of the grblHAL source (nuts_bolts.h)


@dataclasses.dataclass(frozen=True)
class ARule:
    """
    How the controller times a move with the rotary A axis (degrees, never scaled for G20).

    :param kind: 'ecut' (the E-Cut engine) or 'grblhal'
    :param a_max_deg_min: the highest A speed (deg/min): $113 of grblHAL, the A max velocity of the E-Cut
    :param a_rapid_deg_min: the A speed of a G0 (deg/min): the same value for both controllers
    :param rotary_fix: grblHAL only, `$701` bit 0: the G94 feed of a move that has XYZ and A measures the XYZ path
        (True), or the XYZ and A path together (False); None: not known
    :param revert: grblHAL only, `$701` bit 1: in G20 a move with A and no rotary fix takes F in in/min back to
        mm/min (True) or keeps F x 25.4 (False); None: not known
    :param xyz_counts_per_mm: E-Cut only: the board counts per mm of X, Y and Z. A G1 with A that changes no count
        of X, Y or Z is an A-only move for the engine (F in deg/min). None: any XYZ length counts.
    """
    kind: str
    a_max_deg_min: float
    a_rapid_deg_min: float
    rotary_fix: object = None
    revert: object = None
    xyz_counts_per_mm: object = None


def _a_move_seconds(motion, length_mm, d_a, feed_mm, a_feed, imperial, rule, rapid_mm_min, moves_xyz=None):
    """
    The seconds of a G0/G1/G2/G3 block (G94) that changes A by `d_a` degrees, with no acceleration model.

    :param length_mm: the XYZ path of the block (mm, the helix of an arc included)
    :param feed_mm: the modal F in mm/min (F x 25.4 when it was given in G20)
    :param a_feed: the modal F as it was written (deg/min for an A-only move of the E-Cut)
    :param moves_xyz: True when X, Y or Z moves; None: when the XYZ length is not 0
    :return: the seconds, or None when a setting that the rule needs is not known
    """
    if moves_xyz is None:
        moves_xyz = length_mm > 1e-9
    if motion == 0:
        seconds = d_a / rule.a_rapid_deg_min * 60.0
        if moves_xyz and rapid_mm_min > 0.0:
            seconds = max(seconds, length_mm / rapid_mm_min * 60.0)
        return seconds
    if rule.kind == 'ecut':
        # the engine: F is the speed along the XYZ path when X, Y or Z moves, else deg/min as written
        rate, path = (feed_mm, length_mm) if moves_xyz else (a_feed, d_a)
    else:
        if moves_xyz:
            if rule.rotary_fix is None:
                return None
            fixed = rule.rotary_fix
        else:
            fixed = False
        rate = feed_mm
        if not fixed and imperial:
            if rule.revert is None:
                return None
            if rule.revert:
                rate = feed_mm * INCH_PER_MM
        path = length_mm if fixed else math.hypot(length_mm, d_a)
    seconds = path / rate * 60.0 if rate > 0.0 else 0.0
    if seconds > 0.0:
        seconds = max(seconds, d_a / rule.a_max_deg_min * 60.0)
    return seconds


@dataclasses.dataclass(frozen=True)
class Motion:
    """
    The acceleration settings of a controller: `$120`-`$122` (mm/s^2) and `$11` (mm). The other fields are the
    planner settings of the E-Cut; their defaults are the GRBL behavior.
    """
    accel: tuple
    deviation: float
    ramp: float = 1.0           # the ramps along the path take this much longer (S-curve)
    rapid_scale: float = 1.0    # the part of the acceleration that a rapid uses
    settle_s: float = 0.0       # the pause between a rapid and the next feed move

    def limit(self, unit):
        """:return: the highest acceleration along the unit vector that overloads no axis (mm/s^2)"""
        return min(value / abs(part) for value, part in zip(self.accel, unit) if abs(part) > 1e-12)


def motion_of(settings, tuning=None):
    """
    :param tuning: the planner values of the E-Cut (the keys of EcutBoardConfig), or None
    :return: the Motion of the parsed `$$` values, or None when one of them is not known
    """
    values = [(settings or {}).get(number) for number in (120, 121, 122, 11)]
    if any(value is None or not math.isfinite(value) for value in values):
        return None
    if min(values[:3]) <= 0.0 or values[3] < 0.0:
        return None
    tuning = tuning or {}
    strength = tuning.get('scurve_strength', 0.0) if tuning.get('acceleration_profile') == 'scurve' else 0.0
    return Motion(tuple(values[:3]), values[3], ramp=1.0 + (SCURVE_PEAK - 1.0) * strength / 100.0,
                  rapid_scale=tuning.get('rapid_acceleration_percent', 100.0) / 100.0,
                  settle_s=tuning.get('rapid_settle_ms', 0.0) / 1000.0)


def _unit(vector):
    length = math.sqrt(sum(part * part for part in vector))
    return tuple(part / length for part in vector) if length > 0.0 else None


def _tangents(start, end, words, motion, plane):
    """:return: the directions (X, Y, Z unit vectors) at the start and at the end of a move; the chord when the
        center of an arc is not given"""
    chord = _unit([end[axis] - start[axis] for axis in 'XYZ'])
    if motion not in (2, 3):
        return chord, chord
    first, second, first_word, second_word, helix = _PLANES[plane]
    values = dict(words)
    if first_word not in values and second_word not in values:
        return chord, chord
    center = (start[first] + values.get(first_word, 0.0), start[second] + values.get(second_word, 0.0))
    sign = -1.0 if motion == 2 else 1.0
    out = []
    for point in (start, end):
        vector = {first: -sign * (point[second] - center[1]), second: sign * (point[first] - center[0]), helix: 0.0}
        out.append(_unit([vector[axis] for axis in 'XYZ']) or chord)
    return tuple(out)


def _junction_speed(before, after, motion):
    """The highest speed (mm/s) through the corner of 2 moves: plan_buffer_line() of GRBL 1.1 planner.c."""
    cosine = -sum(a * b for a, b in zip(before, after))
    if cosine > 0.999999:
        return 0.0
    if cosine < -0.999999:
        return math.inf
    corner = _unit([b - a for a, b in zip(before, after)])
    half = math.sqrt(0.5 * (1.0 - cosine))
    return math.sqrt(motion.limit(corner) * motion.deviation * half / (1.0 - half))


def _block_seconds(length, entry, leave, top, accel):
    """The seconds of 1 move (mm, mm/s, mm/s^2): speed up to `top` if the length lets it, then slow down."""
    peak = min(top, math.sqrt(max((2.0 * accel * length + entry * entry + leave * leave) / 2.0, 0.0)))
    peak = max(peak, entry, leave)
    cruise = length - (2.0 * peak * peak - entry * entry - leave * leave) / (2.0 * accel)
    return (2.0 * peak - entry - leave) / accel + (max(cruise, 0.0) / peak if peak > 0.0 else 0.0)


def _run_seconds(run, motion):
    """
    The seconds of the moves of a run that starts and ends with the machine at rest.

    :param run: 1 (rapid, length mm, speed mm/s, direction at the start, direction at the end) per move
    """
    # the ramp and rapid settings change the acceleration along the path, not the speed through a corner
    accels = [min(motion.limit(first), motion.limit(last)) / motion.ramp * (motion.rapid_scale if rapid else 1.0)
              for rapid, _length, _speed, first, last in run]
    run = [move[1:] for move in run]
    speeds = [0.0] * (len(run) + 1)         # the speed at the start of each move, and at the end of the last
    for k in range(1, len(run)):
        speeds[k] = min(run[k - 1][1], run[k][1], _junction_speed(run[k - 1][3], run[k][2], motion))
    for k in range(len(run) - 1, -1, -1):   # there must be room to slow down
        speeds[k] = min(speeds[k], math.sqrt(speeds[k + 1] ** 2 + 2.0 * accels[k] * run[k][0]))
    for k in range(len(run)):               # and room to speed up
        speeds[k + 1] = min(speeds[k + 1], math.sqrt(speeds[k] ** 2 + 2.0 * accels[k] * run[k][0]))
    return [_block_seconds(run[k][0], speeds[k], speeds[k + 1], run[k][1], accels[k]) for k in range(len(run))]


def _add_acceleration(out, moves, motion, stops=()):
    """Replace the times of the `moves` (line index, rapid, length, speed, directions) in `out`; a line between 2
    moves that has a time of its own (a dwell, a move with A, G93) stops the machine, and so does each line index
    of `stops` before its move."""
    run = []

    def flush():
        for (index, rapid, *_block), seconds in zip(run, _run_seconds([move[1:] for move in run], motion)):
            out[index] = (0.0, seconds, out[index][2]) if rapid else (seconds, 0.0, out[index][2])
        run.clear()

    for move in moves:
        if run:
            between = out[run[-1][0] + 1:move[0]]
            if (move[0] in stops or any(sum(part) > 0.0 for part in between) or out[move[0]][2] > 0.0
                    or out[run[-1][0]][2] > 0.0):
                flush()
        run.append(move)
    flush()


def line_seconds(lines, rapid_mm_min, units, a_rule=None):
    """
    The duration of each stream line, with no acceleration model: length / feed. An unknown move counts 0.

    :param lines: the stream lines
    :param rapid_mm_min: the rapid rate (mm/min)
    :param units: 'MM' or 'IN', the units before the first G20/G21
    :param a_rule: the ARule of the controller, or None when its rule for the A axis is not known
    :return: 1 value (s) per line, or None when no estimate is possible (a job with an A word and no `a_rule`, a
        setting that the rule needs is not known, a line that is not read)
    """
    parts = line_parts(lines, rapid_mm_min, units, a_rule)
    return None if parts is None else [feed_s + rapid_s + dwell_s for feed_s, rapid_s, dwell_s in parts]


def line_parts(lines, rapid_mm_min, units, a_rule=None, motion=None):
    """
    The duration of each stream line in 3 parts: the seconds that the feed override scales (G1/G2/G3, G93 blocks),
    the seconds that the rapid override scales (G0 rapids) and the seconds that no override scales (G4 dwell).

    A job with an A word needs `a_rule`: the A axis is in degrees in G20 too (it is never scaled). The A start is 0
    like X, Y and Z. The block time is the XYZ path / F (the E-Cut, the grblHAL rotary fix), or the XYZ and A path
    together / F, or dA / F for an A-only move; A is also capped by its speed, and a G0 takes the longer of the
    XYZ time and the A time.

    :param a_rule: the ARule of the controller, or None
    :param motion: the Motion of the controller, or None: the time is length / speed
    :return: 1 (feed seconds, rapid seconds, dwell seconds) per line, or None when no estimate is possible
        (a job with an A word and no `a_rule`, a needed setting that is not known, a line that is not read)
    """
    state = _ModalState(pos=(0.0, 0.0, 0.0))
    state.a = 0.0
    a_feed = 0.0                        # the F word as it was written, for an A-only move of the E-Cut
    state.units = 20 if str(units).upper().startswith('IN') else 21
    feed = 0.0
    plane = 17
    out = []
    moves = []                          # the moves that the acceleration model times
    settles = set()                     # the lines of the feed moves that wait for the machine to settle
    after_rapid = False
    for raw in lines:
        # the controller reads lower case words: read them as the stream does
        line = _COMMENT_RE.sub(' ', raw).split(';')[0].upper()
        if not line.lstrip().startswith(('$', '/')) and re.sub(r'[\s%]', '', _WORD_RE.sub('', line)):
            return None
        masked = line
        new_units = None
        # a block-delete or a system line is skipped by the state: its words change nothing
        for letter, value in ([] if line.lstrip().startswith(('$', '/')) else _words(masked)):
            if letter == 'G' and value in (20.0, 21.0):
                new_units = int(value)
            elif letter == 'G' and value in (17.0, 18.0, 19.0):
                plane = int(value)
        if new_units is not None and state.units is None:
            state.units = new_units
        elif new_units is not None and new_units != state.units:
            # the known position changes its unit with the units
            factor = 25.4 if state.units == 20 else 1.0 / 25.4
            for axis, value in state.pos.items():
                if value is not None:
                    state.pos[axis] = value * factor
            feed *= factor              # the modal feed is in the units of the block that gave the F word
            state.units = new_units
        a_before = state.a
        info = state.advance(line)
        dwell_s = dwell_seconds(line)
        feed_s = 0.0
        rapid_s = 0.0
        if info is not None:
            # a canned cycle (grblHAL) moves more than its words say: no estimate is better than 0 seconds
            if any(letter == 'G' and value in (73, 76, 81, 82, 83, 84, 85, 86, 89) for letter, value in info['words']):
                return None
            d_a = 0.0
            if 'A' in info['letters']:
                if a_rule is None:
                    return None
                if a_before is not None and state.a is not None:
                    d_a = abs(state.a - a_before)
            for letter, value in info['words']:
                if letter == 'F':
                    feed = value
                    a_feed = value
            # a native full circle has no axis word: its end is its start
            full_circle = state.motion in (2, 3) and any(letter in 'IJK' for letter, _value in info['words'])
            moved = bool(info['axes']) or full_circle or d_a > 0.0
            # the E-Cut rule: 1 pause between a rapid that moves and the next feed move that moves
            if (motion is not None and motion.settle_s and not info['blocked']
                    and state.motion in (0, 1, 2, 3, 38.2, 38.3, 38.4, 38.5)
                    and (full_circle or d_a > 0.0
                         or any(info['start'][a] != state.pos[a] for a in info['axes'] if a in 'XYZ'))):
                if state.motion == 0:
                    after_rapid = True
                elif after_rapid:
                    settles.add(len(out))
                    after_rapid = False
            if moved and not info['blocked'] and state.inverse and state.motion in (1, 2, 3):
                # G93: the block takes 60 / F seconds, with the F word of that block
                block_feed = [value for letter, value in info['words'] if letter == 'F']
                if block_feed and block_feed[-1] > 0.0:
                    feed_s += 60.0 / block_feed[-1]
                    if d_a > 0.0:
                        feed_s = max(feed_s, d_a / a_rule.a_max_deg_min * 60.0)
            elif moved and not info['blocked'] and state.motion in (0, 1, 2, 3):
                start, end = info['start'], state.pos
                delta = [end[a] - start[a] for a in 'XYZ' if end[a] is not None and start[a] is not None]
                length = math.sqrt(sum(d * d for d in delta))
                if state.motion in (2, 3):
                    arc = _arc_length(start, end, info['words'], state.motion, plane)
                    if arc:
                        helix = _PLANES[plane][4]       # the third axis of the plane
                        dh = (end[helix] - start[helix]) if end[helix] is not None and start[helix] is not None \
                            else 0.0
                        length = math.hypot(arc, dh)
                rate = feed
                if state.motion == 0:
                    rate = rapid_mm_min / 25.4 if state.units == 20 else rapid_mm_min
                if d_a > 0.0:
                    imperial = state.units == 20
                    moves_xyz = None
                    if a_rule.xyz_counts_per_mm is not None and state.motion == 1:
                        # the engine: a G1 that moves X, Y and Z by less than half a board count changes no count
                        # (the work offset is not known here: half a count is the threshold)
                        factor = 25.4 if imperial else 1.0
                        moves_xyz = any(abs(end[a] - start[a]) * factor * counts >= 0.5
                                        for a, counts in zip('XYZ', a_rule.xyz_counts_per_mm)
                                        if end[a] is not None and start[a] is not None)
                    seconds = _a_move_seconds(state.motion, length * (25.4 if imperial else 1.0), d_a,
                                              feed * (25.4 if imperial else 1.0), a_feed, imperial, a_rule,
                                              rapid_mm_min, moves_xyz)
                    if seconds is None:
                        return None
                    if state.motion == 0:
                        rapid_s += seconds
                    else:
                        feed_s += seconds
                elif length > 0.0 and rate > 0.0:
                    if state.motion == 0:
                        rapid_s += length / rate * 60.0     # the feed override does not change a rapid
                    else:
                        feed_s += length / rate * 60.0
                    if motion is not None and len(delta) == 3:
                        first, last = _tangents(start, end, info['words'], state.motion, plane)
                        scale = 25.4 if state.units == 20 else 1.0
                        if first is not None and last is not None:
                            moves.append((len(out), state.motion == 0, length * scale, rate * scale / 60.0,
                                          first, last))
        out.append((feed_s, rapid_s, dwell_s))
    if moves:
        _add_acceleration(out, moves, motion, settles)
    for index in settles:
        feed_s, rapid_s, dwell_s = out[index]
        out[index] = (feed_s, rapid_s, dwell_s + motion.settle_s)     # no override changes the pause
    return out


def cumulative(parts):
    """:return: the running totals (feed seconds, rapid seconds, dwell seconds) of the `line_parts` (None stays None)."""
    if parts is None:
        return None
    return list(zip(itertools.accumulate(feed_s for feed_s, _rapid, _dwell in parts),
                    itertools.accumulate(rapid_s for _feed, rapid_s, _dwell in parts),
                    itertools.accumulate(dwell_s for _feed, _rapid, dwell_s in parts)))


def remaining(cumulative_list, done, feed_override_pct, rapid_override_pct=100):
    """
    :param cumulative_list: the running totals (feed seconds, rapid seconds, dwell seconds) of the lines
    :param done: the number of lines that are done
    :param feed_override_pct: the feed override (percent), None or <= 0 counts 100
    :param rapid_override_pct: the rapid override (percent), None or <= 0 counts 100
    :return: the seconds that are left: the feed seconds are scaled by the feed override, the rapid seconds by the
        rapid override, the dwell is not scaled
    """
    if not cumulative_list:
        return 0.0
    index = min(max(done, 0), len(cumulative_list))
    spent_feed, spent_rapid, spent_dwell = cumulative_list[index - 1] if index > 0 else (0.0, 0.0, 0.0)
    feed_pct = feed_override_pct if feed_override_pct and feed_override_pct > 0 else 100
    rapid_pct = rapid_override_pct if rapid_override_pct and rapid_override_pct > 0 else 100
    feed_left = max(cumulative_list[-1][0] - spent_feed, 0.0)
    rapid_left = max(cumulative_list[-1][1] - spent_rapid, 0.0)
    dwell_left = max(cumulative_list[-1][2] - spent_dwell, 0.0)
    return feed_left * 100.0 / feed_pct + rapid_left * 100.0 / rapid_pct + dwell_left


def clock_text(seconds):
    """:return: 'hh:mm:ss', or '--:--:--' when `seconds` is None"""
    if seconds is None:
        return '--:--:--'
    seconds = int(round(max(seconds, 0.0)))
    return '%02d:%02d:%02d' % (seconds // 3600, seconds // 60 % 60, seconds % 60)
