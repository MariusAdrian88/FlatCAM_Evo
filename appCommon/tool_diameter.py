# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     11/30/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################
"""Comparators of tool diameters shared by the join, the Excellon merge and the clearing plugins.

No Qt and no plugin package here: the handlers and the objects import it without a circular import.
"""

import math

from appCommon.atc import atc_number


def same_diameter(a, b):
    """Two tool diameters are the same physical size; a float 1 ULP apart is still the same tool."""
    return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-12)


def table_diameter(value, *, units, decimals):
    """Return a table diameter in its current units, preserving inch precision."""
    try:
        diameter = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError('Expected a numeric tool diameter') from exc
    return round(diameter, decimals) if units.upper() == 'MM' else diameter


def same_tool_diameter(a, b, *, units, decimals):
    """Compare metric table sizes or full-precision inch sizes."""
    if units.upper() == 'MM':
        return table_diameter(a, units=units, decimals=decimals) == table_diameter(b, units=units, decimals=decimals)
    return same_diameter(a, b)


def tool_properties(record, atc=False):
    """
    Select the path settings and manufacturing metadata of a whole tool record.

    :param atc: the ATC option (cncjob_atc) is On: the ATC tool number is a property too (a missing number is 0).
                Off: the number is ignored, as before.
    """
    # defaults imports the Excellon parser, which imports this module.
    from defaults import is_project_key

    properties = {'plated': record.get('plated'), 'attributes': record.get('attributes')}
    for key, value in record.get('data', {}).items():
        if isinstance(key, str) and key.endswith('_tooldia'):
            continue  # per-row diameter copies go stale; the diameter is compared separately
        if key in ('seg_x', 'seg_y') or (isinstance(key, str) and key.startswith('tools_') and is_project_key(key)):
            properties[key] = value
    if atc:
        properties['atc_tool_number'] = atc_number(record)
        # the number of the milling bit of an Excellon tool (Milling plugin) is a property of its own
        properties['atc_mill_tool_number'] = atc_number(
            {'data': {'atc_tool_number': record.get('data', {}).get('atc_mill_tool_number')}})
    return properties


def same_tool_properties(record_a, record_b, atc=False):
    """Treat records as distinct if their manufacturing properties cannot be compared."""
    try:
        return tool_properties(record_a, atc) == tool_properties(record_b, atc)
    except Exception:
        return False
