"""Explicit-data drilling geometry and tool calculations."""

import builtins
import gettext

import numpy as np
import shapely
from shapely import LineString
from shapely.ops import unary_union

from camlib import app_option
from appParsers.ParseExcellon import (fuse_tool_records, hole_ids, drop_duplicate_holes, overlapping_holes,
                                      duplicate_conflicts_message)
from appParsers.gerber_attributes import merge_to_table
import appTranslation as fcTranslate

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


def merge_same_diameter_tools(tools, atc=False):
    """
    Tools with the same diameter (full float precision) and the same settings become one; the others stay.
    With atc (the cncjob_atc option On) tools with different ATC tool numbers stay apart.
    """
    return fuse_tool_records(tools, units='MM', decimals=6, full_precision=True, atc=atc)


def next_tool_id(tools):
    """The next free tool id: one after the highest id of the tools."""
    return max((int(tool_id) for tool_id in tools), default=0) + 1


def spot_tool(data, spot_dia=None, spot_cutz=None, spot_feedrate_z=None, *, app=None):
    """
    The tool of the spot drilling pass, in the format of the Excellon tools (it has no drills of its own: the pass
    drills the holes of all the selected tools). Its data are the data of a drilling tool, with the spot Cut Z and
    Feedrate Z; peck, multidepth, dwell at the bottom and the depth offset do not apply to the spot holes.

    :param data:    the data of a drilling tool (the job-wide values of the spot are read from it, as the other
                    parameters of the tool come from it); the arguments give the values that are not in the data
    """
    def option(key, value):
        if value is not None:
            return value
        return data[key] if key in data else app_option(app, key)

    spot_data = dict(data)
    spot_data.update({
        'tools_drill_cutz': option('tools_drill_spot_cutz', spot_cutz),
        'tools_drill_feedrate_z': option('tools_drill_spot_feedrate_z', spot_feedrate_z),
        'tools_drill_multidepth': False,
        'tools_drill_peck': False,
        'tools_drill_dwell_bottom': False,
        'tools_drill_offset': 0.0,
    })
    # the spot drill is another cutter: it does not take the ATC number of the drill (it gets an automatic one)
    spot_data.pop('atc_tool_number', None)
    return {'tooldia': float(option('tools_drill_spot_dia', spot_dia)), 'drills': [], 'slots': [],
            'solid_geometry': [], 'data': spot_data}


def tool_setting_problems(data, laser):
    """
    The settings of a drilling tool that make dangerous or wrong G-code: a list of messages, empty when the job can be
    made. A laser preprocessor is not checked: its Travel Z is the focus height and it has no Z feed.
    """
    def number(key):
        try:
            return float(data[key])
        except (KeyError, TypeError, ValueError):
            return None

    problems = []
    if laser:
        return problems
    travelz = number('tools_drill_travelz')
    if travelz is not None and travelz <= 0:
        problems.append(_("Travel Z must be above zero: the moves between the holes would be made with the bit in "
                          "or on the material."))
    feedrate_z = number('tools_drill_feedrate_z')
    if feedrate_z is not None and feedrate_z <= 0:
        problems.append(_("Feedrate Z must be above zero."))
    return problems


def job_duplicate_messages(tools, *, units, decimals, to_table=None, tool_ids=None, overlaps=False):
    """
    Drill every hole once: the duplicate holes (same position and diameter, also inside one object) are removed from the
    tool records of `tools` (the first one stays, see drop_duplicate_holes). With `overlaps` the drills that overlap
    another drill without being a duplicate (the centers are closer than the sum of the radii) are listed too: they
    are kept, a slot can need them.

    :return: the warnings for the user: the duplicates that had other values, the overlapping drills
    """
    __, dropped = drop_duplicate_holes(tools, units=units, decimals=decimals, to_table=to_table, tool_ids=tool_ids)
    messages = []
    if dropped:
        messages.append(duplicate_conflicts_message(
            _("A hole that is in the job more than once is drilled once, the values of the first one are kept; "
              "dropped"), dropped, decimals))
    if overlaps:
        drills = []
        for tool_id, tool in tools.items():
            if tool_ids is not None and tool_id not in tool_ids:
                continue
            try:
                radius = float(tool.get('tooldia')) / 2.0
            except (TypeError, ValueError):
                continue
            drills += [(p.x, p.y, radius, None) for p in tool.get('drills') or []]
        found = overlapping_holes(drills, decimals, across_sources=False)
        if found:
            where = ", ".join("(%.*f, %.*f)" % (decimals, x, decimals, y) for x, y in found[:5])
            messages.append("%s: %d. %s: %s%s" % (
                _("Drills that overlap another drill (kept, check them)"), len(found), _("First"), where,
                " ..." if len(found) > 5 else ""))
    return messages


def merge_object_tools(main_tools, extra_tools_list, main_to_table=None, extra_to_tables=None, *,
                       units='MM', decimals=4, messages=None, atc=False):
    """
    Return job-local operations and the shared table that resolves their per-hole TO ids. A hole that is in more than
    one object (or twice in one) is kept once; the warnings about the copies with other values are added to `messages`.
    With atc (the cncjob_atc option On) tools with different ATC tool numbers are not merged.
    """
    table = {}
    combined = {}
    tables = [main_to_table, *(extra_to_tables if extra_to_tables is not None else [None] * len(extra_tools_list))]
    for index, (tools, source) in enumerate(zip([main_tools, *extra_tools_list], tables, strict=True)):
        mapping = merge_to_table(table, source or {})
        for number, tool in tools.items():
            record = dict(tool)
            for key in ('drills_to', 'slots_to'):
                if key in record:
                    record[key] = [mapping.get(int(i), 0) for i in record[key]]
            combined[number if index == 0 else next_tool_id(combined)] = record
    merged = merge_same_diameter_tools(combined, atc)
    found = job_duplicate_messages(merged, units=units, decimals=decimals, to_table=table)
    if messages is not None:
        messages.extend(found)

    # the tools of the extra objects that stay get the next free ids one after the other (no gaps)
    result = {tool_id: tool for tool_id, tool in merged.items() if tool_id in main_tools}
    for tool_id, tool in merged.items():
        if tool_id not in main_tools:
            result[next_tool_id(result)] = tool
    return result, table


def points_in_areas(points, areas, point_ids=None):
    """
    The drill points that are inside the polygons (covered by them); a tool without a point left is dropped.

    :param points:  {tool id: [Shapely Point]}
    :param areas:   a list of Shapely polygons
    """
    zone = unary_union(list(areas))
    shapely.prepare(zone)
    kept = {}
    for tool_id, pts in points.items():
        if not pts:
            continue
        arr = np.empty(len(pts), dtype=object)
        arr[:] = pts
        inside = shapely.covered_by(arr, zone)
        if point_ids is not None:
            point_ids[tool_id] = [i for i, ok in zip(point_ids[tool_id], inside) if ok]
        tool_points = [pt for pt, ok in zip(pts, inside) if ok]
        if tool_points:
            kept[tool_id] = tool_points
    return kept


def process_slot_as_drills(slot, overlap, add_last_pt=False):
    """
    The drill points of a slot: its start, then a point every `overlap` (the distance between the drills) along it,
    then its end when add_last_pt is set. A distance of zero or less gives only the start and the end.
    """
    start_pt = slot[0]
    stop_pt = slot[1]
    drills_list = [start_pt]

    spacing = max(float(overlap), 0.0)
    if spacing > 0.0:
        slot_line = LineString([start_pt, stop_pt])
        length = slot_line.length
        count = int(length // spacing)
        if count:
            distances = spacing * np.arange(1, count + 1)
            # only the points inside the slot, as before: the end is added below
            distances = distances[distances < length]
            if len(distances):
                drills_list += list(shapely.line_interpolate_point(slot_line, distances))

    if add_last_pt and stop_pt.distance(drills_list[-1]) >= spacing / 10:
        drills_list.append(stop_pt)
    return drills_list


def create_drill_points(selected_tools, selected_sorted_tools, excellon_tools,
                        drill_overlap=None, add_last_pt=None, slot_processor=process_slot_as_drills, point_ids=None):
    """
    Group selected drills and converted slots without changing source tool records.

    The slots are drilled for the tools whose data has 'tools_drill_drill_slots'. drill_overlap and add_last_pt are
    taken for each tool from its data ('tools_drill_drill_overlap', 'tools_drill_last_drill') when they are None.
    """
    points = {}
    sorted_dia = dict(selected_sorted_tools)
    for tool_key, tl_dict in excellon_tools.items():
        if tool_key not in selected_tools:
            continue

        tool_points = list(tl_dict.get('drills') or [])
        if point_ids is not None:
            point_ids[tool_key] = list(hole_ids(tl_dict, 'drills') or [0] * len(tool_points))

        data = tl_dict.get('data') or {}
        if data.get('tools_drill_drill_slots') and tl_dict.get('slots'):
            overlap = drill_overlap if drill_overlap is not None else data.get('tools_drill_drill_overlap', 0.0)
            last_pt = add_last_pt if add_last_pt is not None else data.get('tools_drill_last_drill', True)
            slot_tool_dia = sorted_dia.get(tool_key, tl_dict.get('tooldia', 0.0))
            spacing = max((1 - (float(overlap or 0.0) / 100.0)) * float(slot_tool_dia), 0.0)
            for index, slot in enumerate(tl_dict['slots']):
                converted = slot_processor(slot=slot, overlap=spacing, add_last_pt=last_pt)
                tool_points += converted
                if point_ids is not None:
                    ids = hole_ids(tl_dict, 'slots')
                    point_ids[tool_key].extend([ids[index] if ids else 0] * len(converted))

        if tool_points:
            points[tool_key] = tool_points
    return points


def parse_xy(value, label):
    """
    A pair of numbers from a tuple, a list or a text like "1.5, -2" or "(1.5,-2)"; None for a blank value.

    :raises ValueError: the value is not a pair of numbers (the message names `label`); a number, a bool or any
        other value that is not a pair (not iterable, or a bool part) is not a pair of numbers
    """
    if value is None:
        return None
    if isinstance(value, str):
        text = value.replace('(', '').replace(')', '').replace('[', '').replace(']', '').strip()
        if not text:
            return None
        parts = text.split(',')
    else:
        try:
            parts = list(value)
        except TypeError:
            parts = []
    try:
        pair = () if any(isinstance(part, bool) for part in parts) else tuple(float(part) for part in parts)
    except (TypeError, ValueError):
        pair = ()
    if len(pair) != 2:
        raise ValueError("%s: %s" % (label, _("use two numbers: x, y")))
    return pair


def job_transform_params(data, *, app=None):
    """
    The job XY transform from the job options (the keys tools_drill_job_offset_xy, tools_drill_mirror,
    tools_drill_mirror_point, tools_drill_array_columns, tools_drill_array_rows, tools_drill_array_pitch). A missing
    key has the default of the preferences.

    :return:    the keyword arguments of transform_points()
    :raises ValueError: a value is not valid; the message says which one
    """
    def option(key):
        return data[key] if key in data else app_option(app, key)

    offset = parse_xy(option('tools_drill_job_offset_xy'), _('Job offset X,Y')) or (0.0, 0.0)
    mirror = str(option('tools_drill_mirror') or 'no').lower()
    if mirror not in ('no', 'x', 'y', 'xy'):
        raise ValueError(_("Mirror: use no, x, y or xy"))
    mirror_point = parse_xy(option('tools_drill_mirror_point'), _('Mirror point X,Y'))
    try:
        columns = int(option('tools_drill_array_columns'))
        rows = int(option('tools_drill_array_rows'))
    except (TypeError, ValueError):
        raise ValueError(_("Array: columns and rows have to be whole numbers")) from None
    if columns < 1 or rows < 1:
        raise ValueError(_("Array: columns and rows have to be 1 or more"))
    pitch = parse_xy(option('tools_drill_array_pitch'), _('Array pitch X,Y'))
    if (columns > 1 and not (pitch and pitch[0])) or (rows > 1 and not (pitch and pitch[1])):
        raise ValueError(_("Array pitch X,Y: needed (not zero) for the columns and rows of the array"))
    return {'offset': offset, 'mirror': mirror, 'mirror_point': mirror_point, 'columns': columns, 'rows': rows,
            'pitch': pitch or (0.0, 0.0)}


def transform_points(points, offset=(0.0, 0.0), mirror='no', mirror_point=None, columns=1, rows=1, pitch=(0.0, 0.0)):
    """
    The drill points of a job moved: first mirrored, then offset, then repeated as an array. The points are not changed.

    :param points:          {tool id: [Shapely Point]}
    :param offset:          (dx, dy)
    :param mirror:          'no', 'x' (the Y values flip, the mirror axis is the X axis), 'y' (the X values flip) or 'xy'
    :param mirror_point:    (x, y) the mirror axes pass through; None: the center of the bounding box of all the points
    :param columns, rows:   the array: copies along X and along Y, `pitch` = (pitch X, pitch Y) apart; 1 x 1 is no array
    :return:                a new {tool id: [Shapely Point]}
    """
    if mirror == 'no' and not columns - 1 and not rows - 1 and not any(offset):
        return points

    coords = {tool: shapely.get_coordinates(np.array(pts, dtype=object)) for tool, pts in points.items() if pts}
    if not coords:
        return points

    if mirror != 'no':
        if mirror_point is None:
            every = np.concatenate(list(coords.values()))
            low, high = every.min(axis=0), every.max(axis=0)
            mirror_point = tuple((low + high) / 2.0)
        flip = np.array([-1.0 if 'y' in mirror else 1.0, -1.0 if 'x' in mirror else 1.0])
        center = np.array(mirror_point, dtype=float)
        coords = {tool: center + (xy - center) * flip for tool, xy in coords.items()}

    shifts = np.array([[col * pitch[0] + offset[0], row * pitch[1] + offset[1]]
                       for row in range(rows) for col in range(columns)], dtype=float)
    return {tool: list(shapely.points((xy[None, :, :] + shifts[:, None, :]).reshape(-1, 2)))
            for tool, xy in coords.items()}


def transform_job_points(points, data, *, app=None):
    """transform_points() with the job options of `data` (see job_transform_params()); ValueError if they are invalid."""
    return transform_points(points, **job_transform_params(data, app=app))


def distance(pt1, pt2):
    return np.sqrt((pt1[0] - pt2[0]) ** 2 + (pt1[1] - pt2[1]) ** 2)


def distance_euclidian(x1, y1, x2, y2):
    return np.sqrt((x1 - x2) ** 2 + (y1 - y2) ** 2)
