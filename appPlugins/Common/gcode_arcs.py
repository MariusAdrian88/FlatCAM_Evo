"""Pure shared arc splitting for the Sender and Photo Carve simulation."""

import re

from appPlugins.Common.levelling_interp import new_levelling_state, level_gcode_line

_COMMENT_RE = re.compile(r'\([^)]*\)|;.*$')
_WORD_RE = re.compile(r'([A-Z])\s*([+-]?(?:\d+\.?\d*|\.\d+))')


def _controller_code(line):
    return ''.join(_COMMENT_RE.sub('', line).split()).upper()


def _code_words(line):
    return [(letter, float(value)) for letter, value in _WORD_RE.findall(_controller_code(line))]


def arcs_need_live_modes(lines):
    """
    :return: True if the program has an arc and it does not set the units, the distance mode, the plane or the feed
        mode itself up to its first arc (or possible arc: an I, J or R word), or an axis moves before the units and
        the distance mode are set. The state of the controller then decides how the arc runs.
    """
    units, distance = {20.0, 21.0}, {90.0, 91.0}
    missing = [units, distance, {17.0, 18.0, 19.0}, {93.0, 94.0, 95.0}]
    motion = None
    moved_unknown = False       # the position of a move before these modes depends on the controller
    for line in lines:
        words = _code_words(line)
        codes = {value for letter, value in words if letter == 'G'}
        missing = [group for group in missing if not group & codes]
        if (units in missing or distance in missing) and any(letter in 'XYZA' for letter, _value in words):
            moved_unknown = True
        for code in (0.0, 1.0, 2.0, 3.0, 80.0, 81.0, 82.0, 83.0):
            if code in codes:
                motion = code
        center = any(letter in 'IJKR' for letter, _value in words)
        if codes & {2.0, 3.0} or (center and motion is None):
            return moved_unknown or bool(missing)
    return False


def _seed_state(state, initial):
    """Start from the state that the controller reported (a JobStart of SenderGen)."""
    state['abs'] = {90: True, 91: False}.get(initial.dist)
    state['plane'] = initial.plane
    state['inverse_feed'] = {93: True, 94: False}.get(initial.feed_mode)
    state['arc_abs'] = bool(initial.arc_abs)
    state['units'] = state['home_units'] = {'MM': 21, 'IN': 20}.get(initial.units)
    state['wcs'] = state['home_wcs'] = initial.wcs
    if initial.motion is not None:
        state['G'] = initial.motion
    if initial.pos is not None:
        for axis, value in zip('XYZ', initial.pos):
            state[axis] = value
            state['known'].add(axis)


def split_arcs(lines, units, arc_segment, decimals=4, initial=None):
    """
    Split the G2/G3 arcs into G1 lines without a height change: level_gcode_line()
    with a 0 offset splits the arcs and keeps every Z. The modal state of
    level_gcode_line() finds also a bare modal arc line (X20 Y0 I5 J0 after G2).

    :param lines: list of str (clean lines).
    :param units: 'MM' or 'IN'.
    :param arc_segment: the longest chord of 1 piece of a split arc, in `units`.
    :param decimals: decimals of the new words, in `units`.
    :param initial: the state of the controller at the first line (a JobStart of SenderGen). None: a program that
        starts in `units`, G90, G17 and G94.
    :return: (new_lines, count of split arcs, source_index, unsplit).
        source_index[i] is the index in `lines` of the source line of new_lines[i].
        unsplit is the list of the indexes of the arc lines that could not be
        split (plane, frame or position not known); they stay in new_lines as they are.
    """
    state = new_levelling_state(arc_segment=arc_segment, units=units)
    state['numbered'] = True    # an N numbered arc is split too
    segments = {}
    job_units = state['units']
    if job_units is not None:
        # the chord length in each of the 2 units
        segments = {job_units: float(arc_segment),
                    41 - job_units: float(arc_segment) * (25.4 if job_units == 20 else 1.0 / 25.4)}
    if initial is not None:
        _seed_state(state, initial)
    out = []
    source_index = []
    unsplit = []
    for index, line in enumerate(lines):
        split_before = state['arcs_split']
        arcs_before = state['arcs']
        new_units = next((int(value) for letter, value in reversed(_code_words(line))
                          if letter == 'G' and value in (20.0, 21.0)), None)
        if new_units is not None and state['units'] is not None and new_units != state['units']:
            # there is no height map here: the position goes on in the other units
            factor = 25.4 if new_units == 21 else 1.0 / 25.4
            state['probe_xy'] = state['feed'] = None
            for axis in ('X', 'Y', 'Z'):
                if state[axis] is not None:
                    state[axis] *= factor
            if state['applied'] is not None:
                state['applied'] = 0.0
            state['units'] = state['home_units'] = new_units
        state['arc_segment'] = segments.get(state['units'], state['arc_segment'])
        places = decimals + 1 if (job_units, state['units']) == (21, 20) else decimals
        text = level_gcode_line(_controller_code(line), state, lambda x, y: 0.0, places)
        # a work coordinate system makes the position unknown until absolute words set it; no map belongs to it
        state['home_wcs'] = state['wcs']
        # an origin write (G92, G10) makes its axes unknown; absolute words set them in the new frame
        state['shifted'] = state['distorted']
        if state['arcs_split'] > split_before:
            pieces = text.split('\n')
            out.extend(pieces)
            source_index.extend([index] * len(pieces))
            continue
        if state['arcs'] > arcs_before:
            unsplit.append(index)
        out.append(line)
        source_index.append(index)
    return out, state['arcs_split'], source_index, unsplit
