"""
Automatic Tool Changer (ATC) support of the G-code: the T numbers of the tools and the text of the tool change.

A tool can hold a fixed ATC number in tool['data']['atc_tool_number'] (1 ... 9999); 0, a missing key or an invalid value
means automatic. The functions here are pure except external_atc_xy(), which reads the two ATC options of the app.
"""

import re

ATC_MAX = 9999
KEYWORD = 'ATC'
# tools_mill_tool_shape of a ball, a V-shape and a laser tool (0 ... 3 = C1 ... C4: flat)
B_SHAPE = 4
V_SHAPE = 5
L_SHAPE = 6

# M6 / M06 (any number of leading zeros), not M60 or M61
_M6_RE = re.compile(r'(?<![A-Z_])M0*6(?![0-9.])', re.IGNORECASE)
# ISEL ICP: GETTOOL n is an automatic tool change
_GETTOOL_RE = re.compile(r'^\s*GETTOOL\b', re.IGNORECASE)
# a pause: M0 / M00, alone on the line (the comments taken out)
_PAUSE_RE = re.compile(r'^\s*M0*0\s*$', re.IGNORECASE)
_PAREN_RE = re.compile(r'\([^)]*\)')
# a probe move: G31 (Mach3) or G38.2 ... G38.5 (LinuxCNC, GRBL), not G310 or G38 alone
_PROBE_RE = re.compile(r'(?<![A-Z_])G0*(?:31(?![0-9.])|38\.[2-5](?![0-9]))', re.IGNORECASE)
# the head of a comment that the keyword goes after: '(MSG, ', '(MSG ', '(' or ';' with the spaces after it
_HEAD_RE = re.compile(r'^(\(\s*(?:MSG\b\s*,?\s*)?|;\s*)', re.IGNORECASE)
_HEADER_RE = re.compile(r'(Tool: )([^\s>]+)( ->)')


def atc_number(record):
    """The assigned ATC number of a tool record; 0 for an automatic tool or an invalid stored value."""
    data = record.get('data') if isinstance(record, dict) else None
    value = data.get('atc_tool_number') if isinstance(data, dict) else None
    if value is None or isinstance(value, bool):
        return 0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    # the range first: int() of inf or NaN (a JSON project can hold them) raises
    if not 0 < number <= ATC_MAX or number != int(number):
        return 0
    return int(number)


def _row_id(key):
    """The row ID of a tool key (int or str); 0 when it is not a positive integer."""
    try:
        row = int(key)
    except (TypeError, ValueError):
        return 0
    return row if row > 0 else 0


def _order(key):
    row = _row_id(key)
    return (row == 0, row, str(key))


def job_numbers(tools):
    """
    The T number of each tool of a job: {tool key: number}.

    An assigned number wins (2 tools can share one: the same cutter for 2 operations). An automatic tool keeps its row
    ID if no tool of the job has that number; else it gets the next free number after its row ID. 2 automatic tools never
    share a number. The result does not depend on the order of the dict.
    """
    numbers = {}
    for key, record in tools.items():
        number = atc_number(record)
        if number:
            numbers[key] = number
    taken = set(numbers.values())
    automatic = sorted((key for key in tools if key not in numbers), key=_order)
    pending = []
    for key in automatic:
        row = _row_id(key)
        if row and row not in taken:
            numbers[key] = row
            taken.add(row)
        else:
            pending.append(key)
    for key in pending:
        number = _row_id(key) + 1
        while number in taken:
            number += 1
        if number > ATC_MAX:
            # above the range of the ATC numbers: the lowest free number from 1
            number = 1
            while number in taken:
                number += 1
        numbers[key] = number
        taken.add(number)
    return numbers


def automatic_tools(tools):
    """The keys of the tools that have no assigned ATC number, in row order."""
    return sorted((key for key, record in tools.items() if not atc_number(record)), key=_order)


def mill_tool_diameter(record):
    """
    The real diameter of a milling tool record: its 'tooldia'. The copy in the data can be old (the Preferences value).
    Validated (Voronoi) paths are the exception: they are checked against the diameter in the data.
    """
    data = record.get('data') or {}
    if not data.get('tools_iso_validated_paths'):
        try:
            return float(record['tooldia'])
        except (KeyError, TypeError, ValueError):
            pass
    return float(data['tools_mill_tooldia'])


def _diameter(record):
    try:
        return round(mill_tool_diameter(record), 6)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def _rounded(value):
    try:
        return round(float(value), 6)
    except (TypeError, ValueError, OverflowError):
        return None


def cutter(record, milling=True):
    """
    The physical cutter of a tool record: 2 records with the same value are the same cutter.

    A V-shape milling tool (tools_mill_tool_shape == V_SHAPE) is its V-tip diameter and V-tip angle: its effective
    diameter changes with the depth. Any other milling tool is its shape group and its diameter: flat (C1 ... C4, also
    a missing or unknown shape), ball (B) or laser (L). The flutes (C1 ... C4) are not compared. Every tool of a
    drilling job (milling=False) is its diameter only. Tools of 2 shape groups are never the same cutter.
    """
    data = record.get('data') if isinstance(record, dict) else None
    shape = data.get('tools_mill_tool_shape') if milling and isinstance(data, dict) else None
    if shape == V_SHAPE:
        return 'V', _rounded(data.get('tools_mill_vtipdia')), _rounded(data.get('tools_mill_vtipangle'))
    if shape == B_SHAPE:
        return 'B', _diameter(record), None
    if shape == L_SHAPE:
        return 'L', _diameter(record), None
    return 'D', _diameter(record), None


def excellon_mill_cutter(data):
    """The cutter of the Milling job of an Excellon tool (its milling bit, not the drill), from the tool data."""
    data = data if isinstance(data, dict) else {}
    return cutter({'tooldia': data.get('tools_mill_milling_dia'), 'data': data})


def same_cutter(records, milling=True):
    """True when all the tool records are the same physical cutter (see cutter())."""
    return len({cutter(record, milling) for record in records}) <= 1


def cutter_text(value):
    """The cutter (a value of cutter()) for a message: '0.8', 'B 1.0', 'L 0.1' or 'V 0.2 / 60'."""
    kind, size, angle = value
    if kind == 'V':
        return 'V %s / %s' % (size, angle)
    if kind in ('B', 'L'):
        return '%s %s' % (kind, size)
    return str(size)


def shared_cutter_conflicts(tools, used=None, milling=True):
    """
    The ATC numbers that 2 or more different cutters of a job share: [(number, [cutter, ...]), ...], sorted. Such a job
    would change to the wrong cutter.

    :param tools:   the tools ({key: record})
    :param used:    the keys of the tools that the job uses; None = all the tools
    :param milling: False for a drilling job (only the diameter is the cutter)
    """
    job_tools = tools if used is None else {key: tools[key] for key in used if key in tools}
    cutters = {}
    for key, number in job_numbers(job_tools).items():
        cutters.setdefault(number, set()).add(cutter(job_tools[key], milling))
    return [(number, sorted(values, key=str)) for number, values in sorted(cutters.items()) if len(values) > 1]


def header_text(text, numbers):
    """The 'Tool: <row id> ->' lines of a header with the T numbers, in one pass."""
    if not text or not numbers:
        return text
    lookup = {str(key): str(number) for key, number in numbers.items()}

    def repl(match):
        number = lookup.get(match.group(2))
        return match.group(0) if number is None else match.group(1) + number + match.group(3)

    return _HEADER_RE.sub(repl, text)


def _split_comment(line):
    """(code, comments) of a G-code line: the code without the comments, the comment parts in order."""
    comments = _PAREN_RE.findall(line)
    code = _PAREN_RE.sub('', line)
    if ';' in code:
        code, rest = code.split(';', 1)
        comments.append(';' + rest)
    return code, comments


def _is_toolchange(code):
    return bool(_M6_RE.search(code) or _GETTOOL_RE.match(code))


# the automatic posts whose tool change block, made with xy_toolchange=None, moves in Z only before its
# M6 / GETTOOL line (Line_xyz does so with the atc_external_xy flag of its block): the machine does its own
# XY positioning for the change. Every other post (manual, probe, laser, no M6) is not listed and is unchanged.
EXTERNAL_ATC_XY_POSTS = frozenset((
    'default', 'GRBL_11', 'grblHAL', 'FluidNC', 'Berta_CNC', 'LinuxCNC', 'Mach3', 'Mach4', 'PlanetCNC',
    'UCCNC', 'ISEL_CNC', 'ISEL_ICP_CNC', 'Line_xyz'))


def external_atc_xy(app, pp_name):
    """
    True when the machine does its own XY positioning for the automatic tool change of the post pp_name: the
    options 'cncjob_atc' and 'cncjob_atc_external_xy' are both On (strictly True, by the project option lookup)
    and pp_name is one of EXTERNAL_ATC_XY_POSTS. The lookup is imported here: camlib imports this module.
    """
    if app is None or pp_name not in EXTERNAL_ATC_XY_POSTS:
        return False
    from camlib import app_option
    return app_option(app, 'cncjob_atc') is True and app_option(app, 'cncjob_atc_external_xy') is True


def _with_keyword(comment):
    """The comment with the keyword after its head: '(MSG, ATC text)', '(MSG ATC text)', '(ATC text)', '; ATC text'."""
    match = _HEAD_RE.match(comment)
    if not match:
        return comment
    head = match.group(1)
    body = comment[len(head):]
    if re.match(KEYWORD + r'\b', body, re.IGNORECASE):
        # already there (a preprocessor of the user that writes it)
        return comment
    return head + KEYWORD + ' ' + body


def _add_keyword(line, comment):
    """The line with the keyword in its first comment equal to comment."""
    index = line.find(comment)
    return line[:index] + _with_keyword(comment) + line[index + len(comment):]


def toolchange_text(text):
    """
    The text of a tool change block for an ATC machine. A block with M6 / M06 (outside the comments) or GETTOOL gets the
    keyword in its tool change comment, and the M0 / M00 pause directly after the change is removed (only blank lines
    or comments between them; later pauses stay). A block without them is a manual change: the text is unchanged.
    A block with a probe move (G31 or G38.x outside the comments) keeps all its pauses: the operator connects the probe
    there, and without that pause the probe move starts with no probe connected. It still gets the keyword.
    """
    if not text:
        return text
    lines = text.split('\n')
    change = None
    for index, line in enumerate(lines):
        if _is_toolchange(_split_comment(line)[0]):
            change = index
            break
    if change is None:
        return text

    # the pause that belongs to the change: the first line with code after it; none with a probe move in the block
    probe = any(_PROBE_RE.search(_split_comment(line)[0]) for line in lines)
    for index in range(change + 1, change + 1 if probe else len(lines)):
        code, comments = _split_comment(lines[index])
        if not code.strip():
            continue
        if _PAUSE_RE.match(code):
            if comments:
                # M00 (text): the pause goes, its comment stays
                lines[index] = ' '.join(c.strip() for c in comments)
            else:
                del lines[index]
        break

    # the tool change comment: the first comment from the change line on, else the last one before it
    target = None
    for index in range(change, len(lines)):
        comments = _split_comment(lines[index])[1]
        if comments:
            target = (index, comments[0])
            break
    if target is None:
        for index in range(change - 1, -1, -1):
            comments = _split_comment(lines[index])[1]
            if comments:
                target = (index, comments[-1])
                break
    if target is not None:
        index, comment = target
        lines[index] = _add_keyword(lines[index], comment)
    return '\n'.join(lines)
