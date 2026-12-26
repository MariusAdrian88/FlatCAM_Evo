# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     11/24/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################
"""
The machine profile: passive facts of one machine (mm, machine frame M) and its storage, one JSON file per profile.

No Qt, no app import. The folder of the profiles is resolved by the caller (see `resolve_profiles_folder`).
"""

import builtins
import gettext
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field, fields
from typing import Dict, List, Optional, Tuple

from shapely.geometry import Polygon

from appCommon.machine_profile.records import ViolationKind

if '_' not in builtins.__dict__:
    _ = gettext.gettext

RESERVED_NAME = 'None'
CORNERS = ('bl', 'br', 'tl', 'tr')
_REJECT_BY_DEFAULT = (ViolationKind.OUT_OF_BED, ViolationKind.EXCLUSION, ViolationKind.Z_TRAVEL)
_XYZ_FIELDS = ('work_offset', 'toolchange', 'end')


def _default_rule_modes() -> Dict[str, str]:
    return {k.value: 'reject' if k in _REJECT_BY_DEFAULT else 'warn' for k in ViolationKind}


@dataclass
class MachineProfile:
    name: str = ''
    bed_x: float = 0.0
    bed_y: float = 0.0
    origin_corner: str = 'bl'
    z_travel: float = 0.0
    work_offset: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    toolchange: Optional[Tuple[float, float, float]] = None
    end: Optional[Tuple[float, float, float]] = None
    probe_plate: Optional[Tuple[float, float]] = None
    preprocessor_mill: Optional[str] = None
    preprocessor_drill: Optional[str] = None
    preprocessor_solderpaste: Optional[str] = None
    feed_xy_max: Optional[float] = None
    feed_z_max: Optional[float] = None
    rapid_max: Optional[float] = None
    rpm_min: Optional[float] = None
    rpm_max: Optional[float] = None
    cut_depth_max: Optional[float] = None
    exclusions: List[dict] = field(default_factory=list)
    calibration: Optional[dict] = None
    rule_modes: Dict[str, str] = field(default_factory=_default_rule_modes)
    # E-Cut axis limits, axis name ('X', 'Y', 'Z') -> value. None: not set. Units: mm/min, mm/s2, mm (machine frame).
    axis_velocity_max: Optional[Dict[str, float]] = None
    axis_accel_max: Optional[Dict[str, float]] = None
    soft_limit_min: Optional[Dict[str, float]] = None
    soft_limit_max: Optional[Dict[str, float]] = None


_FIELD_NAMES = tuple(f.name for f in fields(MachineProfile))
AXIS_NAMES = ('X', 'Y', 'Z')
# Left out of the dict while unset, so the hash of a profile made before these fields existed does not change.
_OPTIONAL_KEYS = ('axis_velocity_max', 'axis_accel_max', 'soft_limit_min', 'soft_limit_max')


def to_dict(profile: MachineProfile) -> dict:
    """The JSON-ready dict of a profile (tuples become lists)."""
    return json.loads(json.dumps({n: getattr(profile, n) for n in _FIELD_NAMES
                                  if n not in _OPTIONAL_KEYS or getattr(profile, n) is not None}))


def _is_number(value) -> bool:
    # the range also refuses NaN, infinity and an integer too large for a float
    return isinstance(value, (int, float)) and not isinstance(value, bool) and -1e12 < value < 1e12


def _is_point(value, length: int) -> bool:
    return isinstance(value, (list, tuple)) and len(value) == length and all(map(_is_number, value))


def _is_area(area) -> bool:
    if not isinstance(area, dict):
        return False
    points = area.get('polygon')
    return (isinstance(points, (list, tuple)) and len(points) >= 3
            and all(_is_point(p, 2) for p in points) and Polygon(points).is_valid
            and (area.get('over_z') is None or _is_number(area['over_z']))
            and area.get('strategy', 'forbid') in ('forbid', 'around', 'over'))


def _is_calibration(value) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict) or not isinstance(value.get('enabled', False), bool):
        return False
    matrix = value.get('matrix')
    return matrix is None or (isinstance(matrix, (list, tuple)) and len(matrix) == 2
                              and all(_is_point(row, 2) for row in matrix))


_CHECKS = {
    'name': lambda v: isinstance(v, str),
    'origin_corner': lambda v: v in CORNERS,
    **dict.fromkeys(('bed_x', 'bed_y', 'z_travel'), _is_number),
    **dict.fromkeys(('feed_xy_max', 'feed_z_max', 'rapid_max', 'rpm_min', 'rpm_max', 'cut_depth_max'),
                    lambda v: v is None or _is_number(v)),
    **dict.fromkeys(('preprocessor_mill', 'preprocessor_drill', 'preprocessor_solderpaste'),
                    lambda v: v is None or isinstance(v, str)),
    'work_offset': lambda v: _is_point(v, 3),
    'toolchange': lambda v: v is None or _is_point(v, 3),
    'end': lambda v: v is None or _is_point(v, 3),
    'probe_plate': lambda v: v is None or _is_point(v, 2),
    'exclusions': lambda v: isinstance(v, list) and all(map(_is_area, v)),
    'calibration': _is_calibration,
    'rule_modes': lambda v: isinstance(v, dict) and v.keys() <= _default_rule_modes().keys()
                            and all(mode in ('warn', 'reject') for mode in v.values()),
}


def from_dict(data: dict) -> MachineProfile:
    """Build a profile. A wrong key, type or a non-finite number is refused with a ValueError that names the key."""
    if not isinstance(data, dict):
        raise ValueError("The file is not a machine profile.")
    for key in data:
        if key not in _FIELD_NAMES:
            raise ValueError("Unknown machine profile key: %s" % key)
    for key, value in data.items():
        if key in _CHECKS and not _CHECKS[key](value):
            raise ValueError("Wrong value of the machine profile key: %s" % key)
    values = dict(data)
    for key in _XYZ_FIELDS + ('probe_plate',):
        if values.get(key) is not None:
            values[key] = tuple(values[key])
    for key in _OPTIONAL_KEYS:
        if values.get(key) is not None:
            if not isinstance(values[key], dict) or any(axis not in AXIS_NAMES or not _is_number(number)
                                                        for axis, number in values[key].items()):
                raise ValueError("%s must map the axis names X, Y, Z to numbers." % key)
            values[key] = {axis: float(number) for axis, number in values[key].items()}
    if 'exclusions' in values:
        values['exclusions'] = [dict(e, polygon=[tuple(p) for p in e.get('polygon', [])]) for e in values['exclusions']]
    if 'rule_modes' in values:
        values['rule_modes'] = {**_default_rule_modes(), **values['rule_modes']}
    return MachineProfile(**values)


def content_hash(profile: MachineProfile) -> str:
    """sha256 of the canonical JSON (sorted keys, no whitespace) of the whole profile."""
    canonical = json.dumps(to_dict(profile), sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _safe_filename(name: str) -> str:
    safe = re.sub(r'[^\w\- .]', '_', name, flags=re.ASCII).strip(' .')
    return (safe or 'profile') + '.json'


def _check_name(name: str) -> None:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("The machine profile needs a name.")
    if name == RESERVED_NAME:
        raise ValueError("The name '%s' is reserved." % RESERVED_NAME)


def resolve_profiles_folder(configured: str, data_path: str) -> str:
    """The profiles folder: the configured one, or the app data folder + 'machine_profiles' when it is empty."""
    return configured if configured else os.path.join(data_path, 'machine_profiles')


def profile_path(name: str, folder: str) -> str:
    return os.path.join(folder, _safe_filename(name))


def _name_in_file(path: str) -> Optional[str]:
    """The profile name that the file holds, or None: no file, or not readable as a profile."""
    try:
        with open(path, 'r', encoding='utf-8') as stream:
            held = json.load(stream).get('name')
    except (OSError, ValueError, AttributeError):
        return None
    return held if isinstance(held, str) else None


def save_profile(profile: MachineProfile, folder: str, replaces: Optional[str] = None) -> str:
    """
    Write the profile as one JSON file in the folder (made if missing). Return the path.

    A file that holds a profile of another name is not overwritten. `replaces` is the name that the file may hold:
    None for the name of `profile`, the old name for a rename, '' for a new profile.
    """
    _check_name(profile.name)
    os.makedirs(folder, exist_ok=True)
    path = profile_path(profile.name, folder)
    held = _name_in_file(path)
    if held is not None and held != (profile.name if replaces is None else replaces):
        raise ValueError(_('The machine profile "%s" already uses this file name. Choose another name.') % held)
    fd, tmp = tempfile.mkstemp(dir=folder, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(to_dict(profile), stream, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    return path


def load_profile(path: str) -> MachineProfile:
    with open(path, 'r', encoding='utf-8') as stream:
        return from_dict(json.load(stream))


def load_active(name: str, folder: str) -> Tuple[Optional[MachineProfile], Optional[str]]:
    """
    (profile, reason). (None, None): no profile is selected. (None, reason): a profile is selected, but it cannot be
    loaded.
    """
    if not name or name == RESERVED_NAME:
        return None, None
    path = profile_path(name, folder)
    try:
        profile = load_profile(path)
    except (OSError, ValueError, TypeError, AttributeError) as error:
        return None, str(error)
    if profile.name != name:
        return None, 'the file %s holds the profile "%s"' % (path, profile.name)
    return profile, None


def active_profile(name: str, folder: str) -> Optional[MachineProfile]:
    """The profile of this name, or None: none is selected, or it cannot be loaded (see `load_active`)."""
    return load_active(name, folder)[0]


def list_profiles(folder: str) -> List[MachineProfile]:
    """All the readable profiles of the folder, sorted by name. A file that is not a profile is skipped."""
    if not os.path.isdir(folder):
        return []
    found = []
    for entry in os.listdir(folder):
        if not entry.lower().endswith('.json'):
            continue
        try:
            found.append(load_profile(os.path.join(folder, entry)))
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return sorted(found, key=lambda p: p.name)


def delete_profile(name: str, folder: str) -> bool:
    """Delete the profile file of this name. Return True if a file was removed."""
    path = profile_path(name, folder)
    if os.path.isfile(path):
        os.remove(path)
        return True
    return False
