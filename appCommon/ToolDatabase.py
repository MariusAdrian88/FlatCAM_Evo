"""Transactional tool-library storage. No Qt objects or persistent connections."""

from contextlib import contextmanager
import json
import math
from pathlib import Path
import sqlite3
from copy import deepcopy

from appCommon.units_registry import convert_options, unit_factor


# a diameter that crossed units differs from the stored one by float noise only
EXACT_WINDOW = 1e-9
# record-level and data-level lengths that the units registry does not list
RECORD_LENGTHS = ('tooldia',)
DATA_LENGTHS = ('tol_min', 'tol_max')
SEGMENT_LENGTHS = ('seg_x', 'seg_y')
# 8.994 stored these milling options under their unprefixed names.
LEGACY_MILL_KEYS = (
    'cutz', 'multidepth', 'depthperpass', 'vtipdia', 'vtipangle', 'travelz', 'feedrate', 'feedrate_z',
    'feedrate_rapid', 'spindlespeed', 'dwell', 'dwelltime', 'extracut', 'extracut_length', 'toolchange',
    'toolchangexy', 'toolchangez', 'startz', 'endz', 'endxy', 'search_time', 'spindledir', 'optimization_type',
    'feedrate_probe', 'area_exclusion', 'area_shape', 'area_strategy', 'area_overz', 'polish', 'polish_margin',
    'polish_overlap', 'polish_method')
SCHEMA_VERSION = 2
APPLICATION_ID = 0x46435444
OPERATION_PREFIXES = {
    0: ('tools_mill_', 'tools_drill_', 'tools_iso_', 'tools_paint_', 'tools_ncc_', 'tools_cutout_'),
    1: ('tools_mill_',), 2: ('tools_drill_',), 3: ('tools_iso_', 'tools_mill_'),
    4: ('tools_paint_', 'tools_mill_'), 5: ('tools_ncc_', 'tools_mill_'),
    6: ('tools_cutout_', 'tools_mill_')
}


class UnitsMismatchError(ValueError):
    def __init__(self, stored, current):
        super().__init__('Tools database units are %s; current units are %s. '
                         'Switch application units before using this library.' % (stored, current))
        self.stored = stored
        self.current = current


@contextmanager
def _connection(filename, write=False):
    path = Path(filename).resolve()
    try:
        connection = sqlite3.connect(path.as_uri() + ('?mode=rwc' if write else '?mode=ro'),
                                     uri=True, timeout=2.0)
        try:
            connection.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
    except sqlite3.Error as error:
        raise OSError('Tools database: %s' % error) from error


def _check_schema(connection, *, writing=False):
    version = connection.execute('PRAGMA user_version').fetchone()[0]
    application = connection.execute('PRAGMA application_id').fetchone()[0]
    if version not in (1, SCHEMA_VERSION) or application != APPLICATION_ID:
        raise ValueError('Unsupported tools database schema: %s' % version)
    if writing and version != SCHEMA_VERSION:
        # Same tables; mark the library only if this write transaction commits.
        connection.execute('PRAGMA user_version = %d' % SCHEMA_VERSION)


def _metadata(connection, units=None):
    values = dict(connection.execute('SELECT key, value FROM metadata'))
    stored_units = values.get('units', '')
    if units and stored_units and stored_units != units.upper():
        raise UnitsMismatchError(stored_units, units.upper())
    return values


def read_state(filename):
    """Return (revision, stored units, tool count) without loading the tool records."""
    with _connection(filename) as connection:
        _check_schema(connection)
        metadata = _metadata(connection)
        count = connection.execute('SELECT COUNT(*) FROM tools').fetchone()[0]
    return int(metadata['revision']), metadata.get('units', ''), count


def read_database(filename, target=None, diameter=None, units=None):
    """Return the stored records and metadata. ``units`` and ``diameter`` are the caller's: a diameter in other
    units than the library's is converted for the lookup only; the records stay in the library units."""
    with _connection(filename) as connection:
        _check_schema(connection)
        metadata = _metadata(connection)
        window = None
        stored = metadata.get('units')
        if diameter is not None and units and stored and units.upper() != stored:
            factor = unit_factor(units, stored)
            if factor is not None:
                diameter = diameter * factor
                window = (diameter * (1 - EXACT_WINDOW), diameter * (1 + EXACT_WINDOW))
        sql = 'SELECT id, record FROM tools'
        clauses = []
        values = []
        if target is not None:
            clauses.append('target IN (0, ?)')
            values.append(target)
        if clauses:
            sql += ' WHERE ' + ' AND '.join(clauses)
        if diameter is None:
            rows = connection.execute(sql + ' ORDER BY position', values).fetchall()
        else:
            conjunction = ' AND ' if clauses else ' WHERE '
            if window is None:
                rows = connection.execute(sql + conjunction + 'diameter = ? ORDER BY position',
                                          values + [diameter]).fetchall()
            else:
                rows = connection.execute(sql + conjunction + 'diameter BETWEEN ? AND ? ORDER BY position',
                                          values + list(window)).fetchall()
            if not rows:
                rows = connection.execute(sql + conjunction + 'tol_min <= ? AND tol_max >= ? ORDER BY position',
                                          values + [diameter, diameter]).fetchall()
        records = {str(key): json.loads(payload) for key, payload in rows}
    return records, metadata


def read_library(filename):
    """Keep the snapshot payloads opaque until their properties are needed. Records stay in the library units."""
    with _connection(filename) as connection:
        _check_schema(connection)
        metadata = _metadata(connection)
        records = {}
        payloads = {}
        # The list shows the ATC number, which has no column of its own: SQLite reads it from the record. An unreadable
        # record or a number that is not a JSON integer gives NULL (automatic).
        for key, name, diameter, target, shape, atc, payload in connection.execute(
                '''SELECT id, name, diameter, target, shape,
                   CASE WHEN json_valid(record) THEN
                       CASE WHEN json_type(record, '$.data.atc_tool_number') = 'integer'
                       THEN json_extract(record, '$.data.atc_tool_number') END
                   END, record FROM tools ORDER BY position'''):
            key = str(key)
            records[key] = {'name': name, 'tooldia': diameter,
                            'data': {'tool_target': target, 'tools_mill_tool_shape': shape,
                                     'atc_tool_number': atc or 0}}
            payloads[key] = payload
    return records, payloads, metadata


def write_database(filename, records, units=None, expected_revision=None, retained_ids=None):
    if units is not None and units.upper() not in ('MM', 'IN'):
        raise ValueError('Unsupported tools database units: %s' % units)
    # Serialize before opening a transaction: bad input can't create an empty database.
    retained = list(records if retained_ids is None else retained_ids)
    positions = {key: position for position, key in enumerate(retained)}
    rows = [(int(key), tool['name'], tool['tooldia'], tool['data']['tool_target'],
             tool['data'].get('tol_min', 0.0), tool['data'].get('tol_max', 0.0),
             tool['data'].get('tools_mill_tool_shape', 0), positions[key],
             json.dumps(tool, separators=(',', ':'), ensure_ascii=False, allow_nan=False))
            for key, tool in records.items()]
    # SQLite creates the file before the transaction; a failed first write must not leave it behind.
    path = Path(filename)
    created = not path.exists()
    try:
        return _write_rows(filename, rows, retained, units, expected_revision)
    except BaseException:
        if created:
            for leftover in (path, Path(str(path) + '-journal')):
                leftover.unlink(missing_ok=True)
        raise


def _write_rows(filename, rows, retained, units, expected_revision):
    with _connection(filename, write=True) as connection:
        version = connection.execute('PRAGMA user_version').fetchone()[0]
        if version == 0 and not connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchone():
            connection.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            connection.execute('''CREATE TABLE tools (
                id INTEGER PRIMARY KEY CHECK(id > 0), name TEXT NOT NULL,
                diameter REAL NOT NULL CHECK(diameter > 0),
                target INTEGER NOT NULL CHECK(target BETWEEN 0 AND 6),
                tol_min REAL NOT NULL CHECK(tol_min >= 0),
                tol_max REAL NOT NULL CHECK(tol_max >= tol_min),
                shape INTEGER NOT NULL CHECK(shape BETWEEN 0 AND 6),
                position INTEGER NOT NULL, record TEXT NOT NULL)''')
            connection.execute('CREATE INDEX tools_target_diameter ON tools(target, diameter)')
            connection.execute('CREATE INDEX tools_target_tolerance ON tools(target, tol_min, tol_max)')
            connection.executemany('INSERT INTO metadata VALUES (?, ?)',
                                   [('revision', '0'), ('units', '')])
            connection.execute('PRAGMA application_id = %d' % APPLICATION_ID)
            connection.execute('PRAGMA user_version = %d' % SCHEMA_VERSION)
        _check_schema(connection, writing=True)
        metadata = _metadata(connection, units)
        revision = int(metadata['revision'])
        if expected_revision is not None and revision != expected_revision:
            raise ValueError('The tools database changed outside this editor. '
                             'Export your edits, then reopen the library before saving.')
        connection.execute('CREATE TEMP TABLE retained_ids (id INTEGER PRIMARY KEY)')
        connection.executemany('INSERT INTO retained_ids VALUES (?)', ((int(key),) for key in retained))
        connection.execute('DELETE FROM tools WHERE id NOT IN (SELECT id FROM retained_ids)')
        connection.executemany('''INSERT INTO tools VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name, diameter=excluded.diameter,
            target=excluded.target, tol_min=excluded.tol_min, tol_max=excluded.tol_max,
            shape=excluded.shape, position=excluded.position, record=excluded.record
            WHERE tools.record != excluded.record OR tools.position != excluded.position''', rows)
        connection.execute("UPDATE metadata SET value=? WHERE key='revision'", (str(revision + 1),))
        if units:
            connection.execute("UPDATE metadata SET value=? WHERE key='units'", (units.upper(),))
    return revision + 1


def matching_tools(records, target=None, diameter=None, exact_window=0.0):
    """Exact diameter wins over tolerance; specific operations win over General.

    Multiple equally suitable records are returned so callers can reject ambiguity. ``exact_window`` is a relative
    window for a diameter that was converted from other units; 0 compares for equality.
    """
    candidates = {key: tool for key, tool in records.items()
                  if target is None or tool['data']['tool_target'] in (0, target)}
    if diameter is not None:
        exact = {key: tool for key, tool in candidates.items()
                 if tool['tooldia'] == diameter or (
                     exact_window and abs(tool['tooldia'] - diameter) <= abs(diameter) * exact_window)}
        candidates = exact or {key: tool for key, tool in candidates.items()
                               if tool['data'].get('tol_min', 0.0) <= diameter <=
                               tool['data'].get('tol_max', 0.0)}
        if target is not None:
            specific = {key: tool for key, tool in candidates.items()
                        if tool['data']['tool_target'] == target}
            candidates = specific or candidates
    return candidates


def convert_tool_record(record, from_units, to_units):
    """New copy of a normalized tool record in other units, at full precision (no rounding)."""
    converted = deepcopy(record)
    factor = unit_factor(from_units, to_units)
    if factor is None:
        return converted
    data = converted['data']
    if 'units' in converted:
        converted['units'] = to_units
    options = convert_options(data, from_units, to_units)
    data.update(options)
    for key in LEGACY_MILL_KEYS:
        option = 'tools_mill_' + key
        if key in data and option in options:
            data[key] = data[option]
    if 'z_pdepth' in data:
        data['z_pdepth'] = data['tools_mill_z_p_depth']
    if 'offset_value' in converted:
        converted['offset_value'] = data['tools_mill_offset_value']
    if 'tools_mill_offset_value' in converted:
        converted['tools_mill_offset_value'] = data['tools_mill_offset_value']
    for key in DATA_LENGTHS:
        data[key] *= factor
    for key in SEGMENT_LENGTHS:
        if type(data.get(key)) in (int, float):
            data[key] *= factor
    for key in RECORD_LENGTHS:
        converted[key] *= factor
    return converted


def normalize_apertures(records):
    """Store plain editor aperture definitions, never board geometry or object attributes."""
    if not isinstance(records, dict):
        raise ValueError('Aperture presets must be a dictionary.')
    normalized = {}
    for code, aperture in records.items():
        if type(code) is not int or not 10 <= code <= 2147483647:
            raise ValueError('Aperture code must be an integer between 10 and 2147483647.')
        if not isinstance(aperture, dict):
            raise ValueError('Aperture %s: expected a definition dictionary.' % code)
        kind = aperture.get('type')
        if kind not in ('C', 'R', 'O') or aperture.get('hole'):
            raise ValueError('Aperture %s: only plain C, R and O apertures can be saved as presets.' % code)
        if aperture.get('units') not in ('MM', 'IN') or type(aperture.get('autoload')) is not bool:
            raise ValueError('Aperture %s: invalid units or Autoload value.' % code)
        record = {'type': kind, 'units': aperture['units'], 'autoload': aperture['autoload']}
        for field in (('size',) if kind == 'C' else ('width', 'height')):
            value = aperture.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError('Aperture %s: %s must be finite and positive.' % (code, field))
            record[field] = value
        if kind != 'C':
            record['size'] = math.hypot(record['width'], record['height'])
            if not math.isfinite(record['size']):
                raise ValueError('Aperture %s: dimensions are too large.' % code)
        normalized[code] = record
    return normalized


def _read_apertures(connection):
    # Existing libraries have no aperture table until the first preset is saved.
    if not connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='apertures'").fetchone():
        return {}
    return normalize_apertures({code: json.loads(payload) for code, payload in connection.execute(
        'SELECT code, record FROM apertures ORDER BY code')})


def read_apertures(filename):
    with _connection(filename) as connection:
        _check_schema(connection)
        return _read_apertures(connection)


def write_apertures(filename, records, *, expected):
    records = normalize_apertures(records)
    rows = [(code, json.dumps(record, separators=(',', ':'), allow_nan=False))
            for code, record in records.items()]
    with _connection(filename, write=True) as connection:
        _check_schema(connection, writing=True)
        if _read_apertures(connection) != expected:
            raise ValueError('The aperture database changed outside this window. Reopen it before saving.')
        connection.execute('CREATE TABLE IF NOT EXISTS apertures (code INTEGER PRIMARY KEY, record TEXT NOT NULL)')
        connection.execute('DELETE FROM apertures')
        connection.executemany('INSERT INTO apertures VALUES (?, ?)', rows)
    return records
