# ##########################################################
# FlatCAM Evo: E-Cut host G-code interpreter               #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     10/20/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################
"""Independent G-code command interpreter over the verified E-Cut API.

Coordinates and settings are stored on the PC. Prepared motion batches use
host lookahead; synchronized laser control remains unverified.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from .ecut_controller import EcutError, EcutInterlocked, EcutRefused, MotionLine,State, _strip_comments, compile_program, encode_config
from .ecut_config import PLANNER_TUNING_FIELDS, EcutBoardConfig, OutputSignal
from .ecut_planner import LinearMove, backlash_active, check_soft_limit_move, feed_path_length, plan_linear_path
from .ecut_protocol import EcutUsbError


class GcodeError(EcutError):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class _Parser:
    motion: int = 0
    plane: int = 17
    units: int = 21
    distance: int = 90
    feed_mode: int = 94
    wcs: int = 0
    feed: float = 0.0
    angular_feed: float = 0.0  # the F number as written (degrees/min of a rotary move), independent of G20/G21
    speed: float = 0.0
    spindle: int = 5
    coolant: set = field(default_factory=set)
    tool: int = 0
    tool_selected: bool = False
    tlo: float = 0.0
    path_mode: int = 64  # modal group 13: 61 exact path, 64 blending
    path_tolerance: float | None = None  # G64 P in mm; None = blend at the junction deviation setting
    g92: list = field(default_factory=lambda: [0.0] * 4)
    position: list = field(default_factory=lambda: [0.0] * 4)
    # the last programmed target of each axis; an axis whose position differs from it was measured
    programmed: list = field(default_factory=lambda: [None] * 4)


_GROUPS = {
    0: 'motion', 1: 'motion', 2: 'motion', 3: 'motion', 80: 'motion',
    31: 'motion', 38.2: 'motion', 38.3: 'motion', 38.4: 'motion', 38.5: 'motion',
    17: 'plane', 18: 'plane', 19: 'plane',
    20: 'units', 21: 'units', 90: 'distance', 91: 'distance',
    91.1: 'arc_distance', 93: 'feed_mode', 94: 'feed_mode',
    40: 'cutter', 43.1: 'tlo', 49: 'tlo', 61: 'path', 64: 'path',
    54: 'wcs', 55: 'wcs', 56: 'wcs', 57: 'wcs', 58: 'wcs', 59: 'wcs',
    4: 'nonmodal', 10: 'nonmodal', 28: 'nonmodal', 30: 'nonmodal',
    28.1: 'nonmodal', 30.1: 'nonmodal', 53: 'nonmodal',
    92: 'nonmodal', 92.1: 'nonmodal',
}
# Machine profile fields added after the first release; older PC profiles lack them.
_ADDED_HARDWARE_FIELDS = ('soft_limit_tolerance_mm', 'input_labels', 'output_labels', 'unverified',
                          'acceleration_profile', 'scurve_strength', 'rapid_acceleration_percent', 'rapid_settle_ms')
# the hardware fields that save_motion_settings accepts a change of; the other ones are read only
_EDITABLE_HARDWARE_FIELDS = ('axes', 'inputs', 'outputs', 'homing', 'probe', 'spindle', 'safety', 'unverified',
                             'config_version', 'junction_deviation_mm', *_ADDED_HARDWARE_FIELDS)
_EDITABLE_AXIS_FIELDS = ('enabled', 'direction', 'step_pin', 'dir_pin', 'step_port', 'dir_port',
                         'step_active_low', 'dir_active_low', 'backlash_mm', 'backlash_compensation_enabled')
# $12 above this turns small circles into polygons
ARC_TOLERANCE_MAX_MM = 0.1
# the parts of the settings file that the host application can own
_MACHINE_PARTS = ('machine', 'motor_setup')
_WORD = re.compile(r'([A-Z])([-+]?(?:\d+(?:\.\d*)?|\.\d+))')


@dataclass(frozen=True)
class _ProgramBatch:
    lines: tuple
    coolant: tuple
    stage: str
    final: str
    ended: bool
    spindle_words: tuple = ()
    source_index: int = 0  # the first sent line of the batch
    tool_change: bool = False


@dataclass(frozen=True)
class _PreparedProgram:
    start: tuple
    batches: tuple


def read_machine_values(path):
    """The machine parts of a settings file, for the host application to take over.

    The ``$`` values of the file are part of them: they act over ``machine`` when the driver loads the file.

    :return: a dict with ``machine`` and/or ``motor_setup``; {} without a file or with a file that does not load
    """
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        values = {name: data[name] for name in _MACHINE_PARTS if name in data}
        if 'motor_setup' in values:
            EcutGcodeEngine._validated_motors(values['motor_setup'])
        if 'machine' in values:
            machine = {key: value for key, value in values['machine'].items() if key not in PLANNER_TUNING_FIELDS}
            loaded = EcutGcodeEngine._checked_config(machine, EcutBoardConfig())
            tuned = copy.deepcopy(loaded)
            for key, value in data.get('native', {}).items():
                EcutGcodeEngine._candidate_setting(tuned, int(key), float(value))
            encode_config(tuned)
            if tuned != loaded:
                machine = {key: value for key, value in tuned.to_dict().items() if key not in PLANNER_TUNING_FIELDS}
            values['machine'] = machine
    except (OSError, ValueError, KeyError, TypeError, AttributeError, EcutError):
        return {}
    return values


def _default_motor_setup():
    return [dict(steps_per_revolution=200, microsteps=1, gear_ratio=1.0, travel_per_revolution_mm=1.0)
            for _ in range(4)]


def default_machine_values(path):
    """The driver defaults in the form of host values, for a host that has no machine values of its own.

    With them the settings file gets no machine parts, so a later start does not take them over as tuned values.

    :return: None if the file ``path`` has machine parts or cannot be read (the driver then uses or refuses it)
    """
    try:
        path = Path(path)
        if path.exists():
            data = json.loads(path.read_text(encoding='utf-8'))
            if any(name in data for name in _MACHINE_PARTS):
                return None
    except (OSError, ValueError, TypeError):
        return None
    return factory_machine_values()


def _stored_machine(config):
    return {key: value for key, value in config.to_dict().items() if key not in PLANNER_TUNING_FIELDS}


def factory_machine_values():
    """The factory machine values in the form of host values."""
    return {'machine': _stored_machine(EcutBoardConfig()), 'motor_setup': _default_motor_setup()}


def machine_settings_snapshot(values):
    """Host values in the form of the motion settings of a board, for an editor without a board.

    A part that ``values`` does not have is the factory one.

    :raise ValueError: the driver does not accept the values
    """
    values = {**factory_machine_values(), **values}
    try:
        config = EcutGcodeEngine._checked_config(values['machine'], EcutBoardConfig())
        motors = EcutGcodeEngine._validated_motors(values['motor_setup'])
    except (ValueError, KeyError, TypeError, AttributeError, EcutError) as error:
        raise ValueError(str(error)) from error
    return {'interpolation_factor': config.interpolation_factor, 'axes': _motion_axes(config), 'motors': motors,
            'hardware': config.to_dict()}


def merged_machine_values(settings):
    """The host values of edited motion settings (``hardware``, ``axes``, ``motors``), without a board.

    :raise ValueError: the driver does not accept the values
    """
    try:
        config = EcutGcodeEngine._checked_config(settings['hardware'], EcutBoardConfig())
        for index, values in enumerate(settings['axes']):
            _apply_axis(config, index, values)
        encode_config(config)
        motors = EcutGcodeEngine._validated_motors(settings['motors'])
    except (ValueError, KeyError, TypeError, AttributeError, EcutError) as error:
        raise ValueError(str(error)) from error
    return {'machine': _stored_machine(config), 'motor_setup': motors}


def preferences_motion_payload(values, board):
    """The ``save_motion_settings`` payload that gives the host values ``values`` to a board.

    ``board`` is its ``get_motion_settings()``. A part that ``values`` does not have, the read only fields and
    the planner values stay as the board has them.

    :raise ValueError: the driver does not accept the values
    """
    wanted = machine_settings_snapshot({'machine': board['hardware'], 'motor_setup': board['motors'], **values})
    hardware = copy.deepcopy(board['hardware'])
    for key in _EDITABLE_HARDWARE_FIELDS:
        if key != 'axes' and key not in PLANNER_TUNING_FIELDS and key in wanted['hardware']:
            hardware[key] = wanted['hardware'][key]
    for axis, new in zip(hardware['axes'][:4], wanted['hardware']['axes']):
        axis.update({key: new[key] for key in _EDITABLE_AXIS_FIELDS})
    return {'revision': board['revision'], 'axes': wanted['axes'], 'motors': wanted['motors'], 'hardware': hardware}


def _motion_axes(config):
    keys = ('steps_per_mm', 'max_velocity_mm_s', 'acceleration_mm_s2', 'deceleration_mm_s2',
            'soft_limits_enabled', 'soft_limit_negative_mm', 'soft_limit_positive_mm',
            'backlash_mm', 'backlash_compensation_enabled')
    return [{key: int(axis.steps_per_mm) if key == 'steps_per_mm' else getattr(axis, key) for key in keys}
            for axis in config.axes[:4]]


def _apply_axis(config, index, values):
    """Put the motion settings of 1 axis into the board config. :return: {``$`` number: value}"""
    native = {}
    for base, name, factor in ((100, 'steps_per_mm', 1), (110, 'max_velocity_mm_s', 60),
                               (120, 'acceleration_mm_s2', 1), (140, 'deceleration_mm_s2', 1),
                               (150, 'soft_limit_negative_mm', 1), (160, 'soft_limit_positive_mm', 1),
                               (170, 'soft_limits_enabled', 1)):
        value = (values[name] or 0) * factor
        EcutGcodeEngine._candidate_setting(config, base + index, float(value))
        native[base + index] = value
    config.axes[index].backlash_mm = values['backlash_mm']
    config.axes[index].backlash_compensation_enabled = values['backlash_compensation_enabled']
    return native


class EcutGcodeEngine:
    """Persistent modal parser. A whole block is planned before any USB effect."""

    def __init__(self, api, settings_path=None, machine_values=None):
        """``machine_values``: ``machine`` and/or ``motor_setup`` of the host application. They act instead of those
        parts of the settings file, and the file keeps its own parts unchanged."""
        self.api = api
        self.settings_path = Path(settings_path) if settings_path else None
        self._host = {10: 1, 12: .002, 13: 0, 32: 0}
        self._wcs = [[0.0] * 4 for _ in range(6)]
        self._stored = [[0.0] * 4 for _ in range(2)]
        self._startup = ['', '']
        self._native = {}
        self._motor_setup = _default_motor_setup()
        self._rapid_override = 100
        self._spindle_override = 100
        self.check_mode = False
        self._homing = False
        self._preparing = False
        self._program_feed_request = None   # the feed override set before a prepared job, restored after it
        self._line_running = False
        self._line_feed_request = None      # a feed override given while a single line runs
        self._held_modal = None             # the spindle words at a hold, before a manual command changed them
        self._save_failed = False           # the last write of the settings file failed
        self.on_save_failed = None          # callable(reason): tells the operator, once per failure
        self.program_line = self.program_lines = 0  # sent lines of the running prepared program
        self._check_snapshot = None
        self._parser = _Parser(position=self._measured_position())
        self._active_parser = None
        self._program_running = False
        self._program_epoch = 0
        self._program_owner = object()
        self._host_parts = {}       # the parts that the host application stores
        self._file_parts = {}       # what the file holds for them: written back as it was
        given_config = self._check_host_values(machine_values) if machine_values else None
        if self.settings_path and self.settings_path.exists():
            self._load()
        elif given_config is not None:
            encode_config(given_config)
            self.api._config = given_config
            self.api._acc.config = given_config
        if 'motor_setup' in self._host_parts:
            self._motor_setup = copy.deepcopy(self._host_parts['motor_setup'])

    def _check_host_values(self, values):
        """Refuse bad values before any USB effect. :return: the board config of ``machine``, or None"""
        try:
            if not isinstance(values, dict) or set(values) - set(_MACHINE_PARTS):
                raise ValueError('a mapping with machine and motor_setup is required')
            config = None
            if 'machine' in values:
                config = self._checked_config(values['machine'], self.api.config)
                encode_config(config)
            if 'motor_setup' in values:
                self._validated_motors(values['motor_setup'])
        except (ValueError, KeyError, TypeError, AttributeError, EcutError) as error:
            raise GcodeError(7, f'Invalid E-Cut machine settings in Preferences: {error}') from error
        self._host_parts = copy.deepcopy(values)
        return config

    @staticmethod
    def _checked_config(machine, template):
        """The board config of a stored ``machine`` dict; the planner settings stay those of ``template``."""
        if isinstance(machine, dict):
            machine = {key: value for key, value in machine.items() if key not in PLANNER_TUNING_FIELDS}
        return EcutBoardConfig.from_dict(EcutGcodeEngine._validated_hardware(machine, template.to_dict()))

    @property
    def settings(self):
        values = dict(self._host)
        values[11] = self.api.config.junction_deviation_mm
        for i, axis in enumerate(self.api.config.axes[:4]):
            values[100 + i] = axis.steps_per_mm
            values[110 + i] = axis.max_velocity_mm_s * 60
            values[120 + i] = axis.acceleration_mm_s2
            values[140 + i] = axis.deceleration_mm_s2 or 0
        values[30] = self.api.config.spindle.speed_rpm_max
        values[31] = self.api.config.spindle.speed_rpm_min
        return values

    @property
    def pending_tool_change(self):
        return self.api.pending_tool_change

    @property
    def pause_reason(self):
        return self.api.pause_reason

    def confirm_tool_change(self, tool):
        self.api.confirm_tool_change(tool)

    def _measured_position(self):
        frame = self.api.last_rx_frame
        if frame is None:
            return [0.0] * 4
        # the logical position: the board counts without the backlash offset
        return self.api.logical_position_mm(frame)[:4]

    def _sync_position(self, parser):
        """Keep the position of an axis while the board stands on it (to half a count), else take the measured one.

        So G91 rounding does not add up, and an arc knows its programmed start.
        """
        measured = self._measured_position()
        parser.position = [kept if abs(kept - real) * abs(self.api._axis_scale(i)) <= .501 else real
                           for i, (kept, real) in enumerate(zip(parser.position, measured))]

    def _axis_count(self):
        """Axes of the G-code position: X Y Z, and A (degrees) when it is enabled in the config."""
        return 4 if self.api.config.axes[3].enabled else 3

    def _refuse_with_backlash(self):
        if backlash_active(self.api.config):
            raise GcodeError(3, 'Turn off backlash compensation for motion settings and the calibration move.')

    def _offset(self, parser=None, wcs=None):
        parser = parser or self._parser
        wcs = self._wcs if wcs is None else wcs
        return [wcs[parser.wcs][i] + parser.g92[i] +
                (parser.tlo if i == 2 else 0) for i in range(4)]

    def _save(self):
        if self.settings_path and not self.check_mode:
            # the planner settings belong to the application: the file does not keep them
            machine = {key: value for key, value in self.api.config.to_dict().items()
                       if key not in PLANNER_TUNING_FIELDS}
            data = {'settings': self._host, 'wcs': self._wcs,
                    'stored': self._stored, 'startup': self._startup, 'native': self._native,
                    'motor_setup': self._motor_setup, 'machine': machine}
            for name in self._host_parts:
                if name in self._file_parts:
                    data[name] = self._file_parts[name]
                else:
                    del data[name]
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.settings_path.with_suffix(self.settings_path.suffix + '.tmp')
            temporary.write_text(json.dumps(data, allow_nan=False), encoding='utf-8')
            temporary.replace(self.settings_path)

    def _save_or_warn(self):
        """A save that no refusal can report: a locked file must not stop a job.

        The values stay in memory and every later save writes all of them. The operator is told once per failure.
        """
        try:
            self._save()
        except OSError as error:
            # not a reply line: a drain before a command drops those
            if not self._save_failed and self.on_save_failed is not None:
                self.on_save_failed(error.strerror or type(error).__name__)
            self._save_failed = True
        else:
            self._save_failed = False

    def _load(self):
        try:
            data = json.loads(self.settings_path.read_text(encoding='utf-8'))
            if not isinstance(data, dict) or not isinstance(data.get('settings'), dict):
                raise ValueError('settings must be a mapping')
            if not isinstance(data.get('native', {}), dict):
                raise ValueError('native settings must be a mapping')
            host = {int(k): v for k, v in data['settings'].items()}
            if set(host) != set(self._host) or host[10] not in (0, 1) or host[13] not in (0, 1) or host[32] != 0:
                raise ValueError('unsupported settings')
            if not math.isfinite(host[12]) or not 0 < host[12] <= ARC_TOLERANCE_MAX_MM:
                raise ValueError('invalid tolerance')
            for key, count in [('wcs', 6), ('stored', 2)]:
                rows = data[key]
                if len(rows) != count or any(len(row) not in (3, 4) or any(
                        isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                        for v in row) for row in rows):
                    raise ValueError('invalid coordinates')
            # files of the 3-axis format carry no A value
            for key in ('wcs', 'stored'):
                data[key] = [list(row) + [0.0] * (4 - len(row)) for row in data[key]]
            if len(data['startup']) != 2 or any(not isinstance(v, str) for v in data['startup']):
                raise ValueError('invalid startup blocks')
            for line in data['startup']:
                if any(letter == 'M' and value in (0, 6) for letter, value in self._words(line)):
                    raise ValueError('startup cannot wait for M0/M6 confirmation')
            native = {int(k): v for k, v in data.get('native', {}).items()}
            for name in self._host_parts:
                if name in data:
                    self._file_parts[name] = data[name]
                data[name] = self._host_parts[name]
            candidate = (self._checked_config(data['machine'], self.api.config) if 'machine' in data
                         else copy.deepcopy(self.api.config))
            motors = self._validated_motors(data.get('motor_setup', self._motor_setup))
            for key, value in native.items():
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    raise ValueError('invalid native setting')
                # the $ values of the file are its machine settings: they do not act over those of the host
                if 'machine' not in self._host_parts:
                    self._candidate_setting(candidate, key, float(value))
            encode_config(candidate)
            self.api._config = candidate
            self.api._acc.config = candidate
            self._native = native
            self._motor_setup = motors
            self._host, self._wcs, self._stored, self._startup = host, data['wcs'], data['stored'], data['startup']
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise GcodeError(7, f'Invalid E-Cut host settings: {error}') from error

    @staticmethod
    def _validated_motors(motors):
        keys = {'steps_per_revolution', 'microsteps', 'gear_ratio', 'travel_per_revolution_mm'}
        if not isinstance(motors, list) or len(motors) != 4:
            raise GcodeError(3, 'Motor setup requires four axes')
        for motor in motors:
            if not isinstance(motor, dict) or set(motor) != keys:
                raise GcodeError(3, 'Invalid motor setup fields')
            for key, value in motor.items():
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value) or value <= 0):
                    raise GcodeError(3, 'Motor setup values must be finite and positive')
                if key in ('steps_per_revolution', 'microsteps') and (int(value) != value or value > 65536):
                    raise GcodeError(3, 'Motor steps and microsteps require integers up to 65536')
        return copy.deepcopy(motors)

    def get_motion_settings(self):
        hardware = self.api.config.to_dict()
        revision = hashlib.sha256(json.dumps([hardware, self._native, self._motor_setup],
                                  sort_keys=True, allow_nan=False).encode('utf-8')).hexdigest()
        return {'revision': revision, 'interpolation_factor': self.api.config.interpolation_factor,
                'axes': _motion_axes(self.api.config),
                'motors': copy.deepcopy(self._motor_setup), 'hardware': hardware,
                'migrated_a_off': self.api.config.migrated_a_off}

    def _require_tuning_idle(self, revision):
        if not isinstance(revision, str) or revision != self.get_motion_settings()['revision']:
            raise GcodeError(3, 'Machine settings changed; reload before applying')
        if self.check_mode or self.api.state != State.IDLE or self.pending_tool_change is not None:
            raise GcodeError(8, 'Motion settings require idle with check mode disabled')

    def _require_outputs_off(self):
        frame = self.api._wait_for_rx(.5)
        if frame is None or not frame.configured or frame.motion_busy or self.api.state != State.IDLE:
            raise GcodeError(8, 'Fresh configured idle board status required')
        if (self.api._spindle_direction is not None
                or self.api._spindle_rpm
                or any(self.api._logical_outputs.values())
                or frame.outputs & 0xffff != self.api._inactive_outputs() & 0xffff):
            raise GcodeError(8, 'Switch the spindle and all outputs off before tuning')
        return frame

    @staticmethod
    def _validated_hardware(values, template):
        values, template = copy.deepcopy(values), copy.deepcopy(template)
        if isinstance(values, dict):
            # fields added after a profile was saved take their defaults
            for name in _ADDED_HARDWARE_FIELDS:
                if name in template and name not in values:
                    values[name] = copy.deepcopy(template[name])
            if 'config_version' in template and 'config_version' not in values:
                values['config_version'] = 1   # not the default: EcutBoardConfig.from_dict migrates an old file
        if isinstance(values, dict) and isinstance(values.get('outputs'), dict):
            for name in set(values['outputs']) - set(template['outputs']):
                if name in {f'ENABLE{i}' for i in range(1, 7)}:
                    defaults = OutputSignal().to_dict()
                    template['outputs'][name] = defaults
                    if isinstance(values['outputs'][name], dict):
                        values['outputs'][name] = {**defaults, **values['outputs'][name]}
        EcutGcodeEngine._validate_hardware_types(values, template)
        return values

    @staticmethod
    def _validate_hardware_types(values, template):
        if isinstance(template, dict):
            if not isinstance(values, dict) or set(values) != set(template):
                raise GcodeError(3, 'Hardware configuration fields do not match the machine profile')
            for key in template:
                EcutGcodeEngine._validate_hardware_types(values[key], template[key])
        elif isinstance(template, list):
            if not isinstance(values, list) or len(values) != len(template):
                raise GcodeError(3, 'Hardware configuration array has an invalid length')
            for value, item in zip(values, template):
                EcutGcodeEngine._validate_hardware_types(value, item)
        elif isinstance(template, bool) and type(values) is not bool:
            raise GcodeError(3, 'Hardware switches require boolean values')
        elif not isinstance(template, bool) and isinstance(template, (int, float)) and isinstance(values, bool):
            raise GcodeError(3, 'Hardware numeric fields cannot be boolean values')

    def _push_or_restore(self, previous, homed):
        """Send the new api._config to the board. A refusal puts the previous settings back on the host AND the board."""
        lash = list(self.api._backlash_dir), list(self.api._backlash_offset)
        try:
            self.api.push_config()
        except BaseException as error:
            self.api._config = previous
            self.api._acc.config = previous
            if not isinstance(error, EcutError) or isinstance(error, EcutUsbError):
                raise
            # the refused push cleared the lash of the axes with a new scale, but the board kept their counts
            self.api._backlash_dir[:], self.api._backlash_offset[:] = lash
            # the board RAM has the refused settings: initialize it again with the previous ones
            try:
                self.api.push_config()
            except EcutUsbError:
                raise
            except EcutError as again:
                raise GcodeError(9, f'Settings refused: {error}. The previous settings could not be '
                                    f'restored ({again}); reset the controller') from error
            text = f'Settings refused: {error}. The previous settings are active again'
            if homed - set(self.api.homed_axes):
                text += '; set the machine home again'
            raise GcodeError(3, text) from error

    def save_motion_settings(self, payload):
        if not isinstance(payload, dict):
            raise GcodeError(3, 'Motion settings must be a mapping')
        self._require_tuning_idle(payload.get('revision'))
        snapshot = self.get_motion_settings()
        if payload.get('interpolation_factor', snapshot['interpolation_factor']) != snapshot['interpolation_factor']:
            raise GcodeError(3, 'Interpolation factor is read only')
        hardware = self._validated_hardware(payload.get('hardware', snapshot['hardware']), snapshot['hardware'])
        for key, value in hardware.items():
            if key not in _EDITABLE_HARDWARE_FIELDS and value != snapshot['hardware'][key]:
                raise GcodeError(3, f'Hardware field {key} is read only')
        for i, values in enumerate(hardware['axes']):
            for key, value in values.items():
                if (i >= 4 or key not in _EDITABLE_AXIS_FIELDS) and value != snapshot['hardware']['axes'][i][key]:
                    raise GcodeError(3, f'Hardware axis field {key} is read only; use the motion settings')
        for values in hardware['inputs'].values():
            if values['enabled'] and (values['port'] != 1 or type(values['pin']) is not int or not 0 <= values['pin'] < 16):
                raise GcodeError(3, 'Only the sixteen native input pins are supported here')
        candidate = EcutBoardConfig.from_dict(hardware)
        axes = payload.get('axes')
        if not isinstance(axes, list) or len(axes) != 4:
            raise GcodeError(3, 'Motion settings require four axes')
        native = dict(self._native)
        for i, values in enumerate(axes):
            if not isinstance(values, dict) or set(values) != set(snapshot['axes'][i]):
                raise GcodeError(3, 'Invalid axis settings fields')
            for key, value in values.items():
                if key in ('soft_limits_enabled', 'backlash_compensation_enabled'):
                    if type(value) is not bool:
                        raise GcodeError(3, 'Axis switches require a boolean')
                elif value is None and key == 'deceleration_mm_s2':
                    continue
                elif (isinstance(value, bool) or not isinstance(value, (int, float))
                      or not math.isfinite(value)):
                    raise GcodeError(3, 'Axis settings must be finite numbers')
            native.update(_apply_axis(candidate, i, values))
        motors = self._validated_motors(payload.get('motors'))
        for key, value in ((11, candidate.junction_deviation_mm), (30, candidate.spindle.speed_rpm_max),
                           (31, candidate.spindle.speed_rpm_min)):
            if key in native:
                native[key] = value
        try:
            encode_config(candidate)
        except (EcutError, ValueError, OverflowError) as error:
            raise GcodeError(3, str(error)) from error
        frame = self._require_outputs_off()
        plan_linear_path(candidate, frame.axis_positions, [], checkpoint=self.api._planning_checkpoint)
        previous = self.api._config
        homed = set(self.api.homed_axes)
        self.api._config = candidate
        self.api._acc.config = candidate
        self._push_or_restore(previous, homed)
        self._native, self._motor_setup = native, motors
        self._parser.spindle, self._parser.coolant = 5, set()
        self._parser.position = self._measured_position()
        try:
            self._save()
        except OSError as error:
            raise GcodeError(7, f'Machine settings applied to RAM; PC storage failed: {error}') from error
        return self.get_motion_settings()

    def set_planner_tuning(self, acceleration_profile, scurve_strength, rapid_acceleration_percent, rapid_settle_ms):
        """The planner settings of the application; the settings file does not keep them."""
        if self.check_mode or self.api.state != State.IDLE or self.pending_tool_change is not None:
            raise GcodeError(8, 'Planner settings require idle with check mode disabled')
        self.api.set_planner_tuning(acceleration_profile, scurve_strength, rapid_acceleration_percent,
                                    rapid_settle_ms)

    def reference_axes(self, axes):
        """Manual machine home, without switches: the current position becomes each axis home position."""
        if self.check_mode or self.api.state != State.IDLE or self.pending_tool_change is not None:
            raise GcodeError(8, 'Machine home requires idle with check mode disabled')
        if not isinstance(axes, (list, tuple)) or not axes or any(type(axis) is not int or not 0 <= axis < 4 for axis in axes):
            raise GcodeError(3, 'Machine home axes must be X, Y, Z or A')
        if any(not self.api.config.axes[axis].enabled for axis in axes):
            raise GcodeError(3, 'Cannot reference a disabled axis')
        self.api.reference_axes(list(axes))
        self._parser.position = self._measured_position()
        return {'homed_axes': list(self.api.homed_axes)}

    def calibration_move(self, axis, distance, feed, revision):
        """Move XYZ in mm at mm/min, or A in degrees at degrees/min (independent of G20)."""
        self._require_tuning_idle(revision)
        self._refuse_with_backlash()
        if type(axis) is not int or not 0 <= axis < 4:
            raise GcodeError(3, 'Calibration axis must be X, Y, Z or A')
        if not self.api.config.axes[axis].enabled:
            raise GcodeError(3, 'Cannot calibrate a disabled axis')
        unit ='deg' if axis == 3 else 'mm'
        if (isinstance(distance, bool) or not isinstance(distance, (int, float))
                or not math.isfinite(distance) or not 0 < abs(distance) <= 10):
            raise GcodeError(3, f'Calibration distance must be nonzero and at most 10 {unit}')
        if (isinstance(feed, bool) or not isinstance(feed, (int, float))
                or not math.isfinite(feed) or not 0 < feed <= self.api.config.axes[axis].max_velocity_mm_s * 60):
            raise GcodeError(3, 'Calibration feed must be positive and within the configured axis rate')
        frame = self._require_outputs_off()
        target = [None] * 6
        ax = self.api.config.axes[axis]
        target[axis] = frame.axis_positions[axis] / (ax.steps_per_mm * self.api.config.interpolation_factor * int(ax.direction)) + distance
        blocks = plan_linear_path(self.api.config, frame.axis_positions,
                                  [LinearMove(tuple(target), False, feed)],
                                  feed_override=self.api.feed_override, checkpoint=self.api._planning_checkpoint)
        if not blocks or sum(block.duration_s for block in blocks) > 30:
            raise GcodeError(3, 'Calibration must produce a measurable move lasting at most 30 seconds')
        modal, epoch = copy.deepcopy(self.api._modal), self._program_epoch
        try:
            self.api.run_gcode([f'G21 G91 G94 G1 {"XYZA"[axis]}{distance:.12g} F{feed:.12g}'])
        finally:
            if epoch == self._program_epoch:
                self.api._modal = modal
                self._parser.position = self._measured_position()
        if self.api.state != State.IDLE:
            raise GcodeError(8, 'Calibration did not complete; inspect board status')
        result = {'revision': revision, 'position_mm': list(self.api.position_mm), 'distance': distance, 'units': unit}
        if axis < 3:
            result['distance_mm'] = distance  # compatibility for linear calibration callers
        return result

    def execute_line(self, line: str) -> list[str]:
        text = line.strip()
        if text.startswith('$'):
            return self._system(text.upper())
        marker = self._stop_marker()
        parser, wcs, stored, lines, coolant, ended = self._validated_plan(text)
        self._check_stop(marker)
        record = []
        if not self.check_mode:
            self._active_parser = parser
            self._line_running = True
            try:
                self._execute(lines, coolant, marker)
            finally:
                self._active_parser = None
                self._line_running = False
                if self._line_feed_request is not None:
                    self.api.feed_override, self._line_feed_request = self._line_feed_request, None
                    self.api.rate_limit = 1
            if any(line.startswith('G21 G90 G38.2 ') for line in lines):
                # the probe retracts after the contact: the machine is not at the programmed target
                parser.position = self._measured_position()
                record = [self._probe_report()]
        self._parser, self._wcs, self._stored = parser, wcs, stored
        if ended:
            if parser.feed_mode == 93:
                parser.feed = parser.angular_feed = 0  # an inverse-time F is not a feed in mm/min
            parser.motion, parser.plane, parser.distance, parser.feed_mode = 1, 17, 90, 94
            parser.wcs, parser.spindle, parser.coolant = 0, 5, set()
            if not self.check_mode:
                self._rapid_override = self._spindle_override = 100
                self.api.feed_override = 1
                self.api.rate_limit = 1
        self._save_or_warn()
        return [*record, 'ok']

    def _program_state(self, parser=None, wcs=None, stored=None):
        values = dict((parser or self._parser).__dict__)
        values['coolant'] = sorted(values['coolant'])
        return json.dumps({'parser': values, 'wcs': self._wcs if wcs is None else wcs,
                           'stored': self._stored if stored is None else stored},
                          sort_keys=True, allow_nan=False)

    def _restore_program_state(self, state):
        values = json.loads(state)
        values['parser']['coolant'] = set(values['parser']['coolant'])
        self._parser = _Parser(**values['parser'])
        self._wcs, self._stored = values['wcs'], values['stored']

    def _program_start(self):
        frame = self.api.last_rx_frame
        return (self._program_epoch, tuple(frame.axis_positions) if frame else (),
                json.dumps(self.api.config.to_dict(), sort_keys=True, allow_nan=False),
                self._program_state(), json.dumps(self._host, sort_keys=True),
                self._rapid_override, self._spindle_override,
                self.check_mode, self._program_owner, tuple(self.api._acc.steps))

    def _planning_checkpoint(self):
        checkpoint = self.api._planning_checkpoint
        if checkpoint is not None:
            checkpoint()

    def prepare_program(self, lines):
        """Preflight a complete file without touching USB, persistence or live state."""
        if self._program_running or self.api.state != State.IDLE:
            raise GcodeError(8, 'Program preparation requires an idle controller')
        start = self._program_start()
        if not start[1]:
            raise GcodeError(8, 'Program preparation requires measured starting counts')
        virtual = copy.copy(self)
        virtual.api = copy.copy(self.api)
        virtual.api.feed_override = 1
        virtual._parser = copy.deepcopy(self._parser)
        if not self.check_mode:
            virtual._sync_position(virtual._parser)
        virtual._wcs, virtual._stored = copy.deepcopy((self._wcs, self._stored))
        virtual._host = copy.deepcopy(self._host)
        virtual._native = copy.deepcopy(self._native)
        virtual.settings_path = None
        virtual.check_mode = True
        virtual._preparing = True
        batches, normalized, source_indices = [], [], []
        pending, pending_stage, pending_final, pending_signature = [], None, None, None
        pending_index = 0

        def flush():
            nonlocal pending, pending_stage, pending_final, pending_signature
            if pending:
                batches.append(_ProgramBatch(tuple(pending), (), pending_stage, pending_final, False,
                                             source_index=pending_index))
            pending, pending_stage, pending_final, pending_signature = [], None, None, None

        for index, line in enumerate(lines):
            self._planning_checkpoint()
            try:
                # comments can hold any text (object names); the code itself must be ASCII
                if (not isinstance(line, str) or not _strip_comments(line).isascii() or
                        any(ord(char) < 32 or char in '?~!$' for char in line)):
                    raise GcodeError(20, 'Prepared files require ASCII G-code without system/realtime commands')
                parser, wcs, stored, block, coolant, ended = virtual._validated_plan(line)
                stage = virtual._program_state(parser, wcs, stored)
                virtual.execute_line(line)
                final = virtual._program_state()
                words = virtual._words(line)
                semantic = bool(coolant or ended or any(
                    letter in 'MST' or (letter == 'G' and value in
                    (4, 10, 28, 30, 28.1, 30.1, 43.1, 49, 54, 55, 56, 57, 58, 59, 92, 92.1))
                    for letter, value in words))
                mode = json.loads(stage)
                mode['parser'].pop('position')
                mode['parser'].pop('programmed')
                signature = json.dumps(mode, sort_keys=True)
                normalized.extend(block)
                source_indices.extend([index] * len(block))
                if semantic or not block:
                    flush()
                    spindle_words = tuple((letter, value) for letter, value in words
                                          if letter == 'S' or (letter == 'M' and value in (3, 4, 5)))
                    batches.append(_ProgramBatch(tuple(block), tuple(coolant), stage, final, ended, spindle_words,
                                                 index, tool_change=('M', 6) in words))
                    if ended:
                        break
                else:
                    if pending and signature != pending_signature:
                        flush()
                    if not pending:
                        pending_stage, pending_signature, pending_index = stage, signature, index
                    pending.extend(block)
                    pending_final = final
            except GcodeError as error:
                error.source_index = index
                raise
        flush()
        try:
            virtual.api._plan_program_actions(compile_program(normalized, checkpoint=self.api._planning_checkpoint))
        except (EcutError, ValueError, OverflowError) as error:
            failure = GcodeError(20, str(error))
            match = re.search(r'line (\d+)', str(error))
            if match and source_indices:
                failure.source_index = source_indices[min(int(match[1]) - 1, len(source_indices) - 1)]
            raise failure from error
        if start != self._program_start():
            raise GcodeError(8, 'Controller state changed during program preparation')
        return _PreparedProgram(start, tuple(batches))

    def execute_program(self, prepared):
        """Execute preflighted motion groups, committing only reached host changes."""
        if (not isinstance(prepared, _PreparedProgram) or self._program_running or
                self.api.state != State.IDLE or prepared.start != self._program_start()):
            raise GcodeError(8, 'Prepared program is stale; prepare it again')
        self._program_epoch += 1
        epoch = self._program_epoch
        marker = self._stop_marker()
        if not self.check_mode:
            requested_feed = self.api.feed_override
            # Plan at the same baseline as preflight, then apply realtime changes to the stream only.
            # An override above 100 % runs at 100 % (the port says so) and comes back after the job.
            self._program_feed_request = requested_feed
            self.api.feed_override = 1
            self.api.rate_limit = self._program_rate(requested_feed)
        self._program_running = True
        self._live_spindle = (self._parser.spindle, self._parser.speed)
        previous_spindle_callback = self.api._spindle_action_callback
        self.program_lines = prepared.batches[-1].source_index + 1 if prepared.batches else 0

        def spindle_action(action):
            spindle, speed = self._live_spindle
            for letter, value in batch.spindle_words:
                if letter == 'S':
                    speed = value
            if action.command is not None:
                spindle = action.command
            self._live_spindle = (spindle, speed)
            self._parser.spindle, self._parser.speed = spindle, speed
            return replace(action, rpm=self._effective_speed(speed))

        self.api._spindle_action_callback = spindle_action
        try:
            for batch in prepared.batches:
                self._check_stop(marker)
                self.program_line = batch.source_index + 1
                previous = self._parser, self._wcs, self._stored
                self._restore_program_state(batch.stage)
                staged = self._parser
                spindle, speed = self._live_spindle
                if self.check_mode:
                    for letter, value in batch.spindle_words:
                        if letter == 'S':
                            speed = value
                        else:
                            spindle = int(value)
                self._live_spindle = (spindle, speed)
                self._parser.spindle, self._parser.speed = spindle, speed
                try:
                    self._save_or_warn()
                    self._check_stop(marker)
                    if batch.coolant and not self.check_mode:
                        self._execute((), batch.coolant, marker)
                finally:
                    # Discard an interrupted stage, but never replace the fresh parser installed by reset.
                    if marker != self._stop_marker() and self._parser is staged:
                        changed = (self._wcs, self._stored) != previous[1:]
                        self._parser, self._wcs, self._stored = previous
                        self._outputs_stopped()
                        if changed:
                            self._save_or_warn()
                if not self.check_mode:
                    self._active_parser = self._parser
                    self._execute(list(batch.lines), (), marker)
                if self._program_epoch != epoch:
                    raise GcodeError(8, 'Prepared program was interrupted')
                self._restore_program_state(batch.final)
                if batch.ended or batch.tool_change:
                    self._live_spindle = (5, self._live_spindle[1])
                self._parser.spindle, self._parser.speed = self._live_spindle
                if batch.ended and not self.check_mode:
                    self._rapid_override = self._spindle_override = 100
                    self._program_feed_request = None
                    self.api.feed_override = 1
                    self.api.rate_limit = 1
                self._save_or_warn()
        finally:
            self.api._spindle_action_callback = previous_spindle_callback
            self._active_parser = None
            if not self.check_mode:
                kept = self._program_feed_request
                self._program_feed_request = None
                self.api.feed_override = self._effective_feed_override() if kept is None else kept
            self._program_running = False
            self.api.rate_limit = 1
            if not self.check_mode:
                self._sync_position(self._parser)

    def _restore_held_modal(self):
        """After a resume that started the program's spindle again: the modal state says so too."""
        if self._held_modal is None or self.api.state == State.PAUSED:
            return
        (generation, (spindle, speed)), self._held_modal = self._held_modal, None
        running = {'SPINDLE_CW': 3, 'SPINDLE_CCW': 4}.get(self.api._spindle_direction)
        if (generation == self.api._stop_generation and self.api.spindle_spinning and running == spindle
                and (self._live_spindle[0] != spindle or not self._live_spindle[1])):
            self._live_spindle = (spindle, speed)
            parser = self._active_parser or self._parser
            parser.spindle, parser.speed = spindle, speed

    def manual_spindle(self, command):
        """Apply a spindle-only request on the board worker, not through the motion parser."""
        match = re.fullmatch(r'(?:M([345])(?: S(\d+))?|S(\d+))', command)
        if match is None or self.check_mode or self.api.state not in (State.IDLE, State.RUNNING, State.PAUSED):
            raise GcodeError(8, 'Spindle request is not available now')
        parser = self._active_parser or self._parser
        spindle = (int(match[1]) if match[1] else
                   {'SPINDLE_CW': 3, 'SPINDLE_CCW': 4}.get(self.api._spindle_direction, 5))
        speed = float(match[2] or match[3]) if match[2] or match[3] else parser.speed
        effective = self._effective_speed(speed)
        # also between two moves of a job: the next one would run with a stopped spindle
        if ((match[1] == '5' or not effective) and self.api.spindle_spinning and self.api.state != State.PAUSED
                and (self._program_running or self._line_running)):
            raise EcutRefused('Spindle stop refused while the machine moves in a job; hold the job first')
        held = (parser.spindle, parser.speed) if self.api.state == State.PAUSED and self.api.pause_reason != 'M6' else None
        if match[1] is None:
            self.api.spindle_speed(effective)    # an S word never starts or reverses a stopped spindle
        elif spindle == 3:
            self.api.spindle_on_cw(effective)
        elif spindle == 4:
            self.api.spindle_on_ccw(effective)
        elif match[1] == '5':
            self.api.spindle_off()
        else:
            self.api.spindle_speed(effective)
        parser.spindle, parser.speed = spindle, speed
        self._live_spindle = (spindle, speed)
        generation = self.api._stop_generation     # a stop or reset makes an older entry invalid
        if held is not None and (self._held_modal is None or self._held_modal[0] != generation):
            self._held_modal = (generation, held)

    def _step_off_limit(self, text):
        """A jog step in a limit alarm: only an incremental step of one axis; the controller checks the side."""
        words = self._words(text)
        modes = {value for letter, value in words if letter == 'G'}
        axes = [(letter, value) for letter, value in words if letter in 'XYZA']
        feeds = [value for letter, value in words if letter == 'F']
        if (91 not in modes or modes - {20, 21, 91} or len(axes) != 1 or len(feeds) != 1 or feeds[0] <= 0
                or len(words) != sum(letter == 'G' for letter, _ in words) + 2):
            raise GcodeError(9, 'In a limit alarm only an incremental jog of one axis is permitted')
        groups = [_GROUPS[value] for letter, value in words if letter == 'G']
        if len(groups) != len(set(groups)):
            raise GcodeError(21, 'More than one command in a modal group')
        letter, distance = axes[0]
        inches = 20 in modes or (21 not in modes and self._parser.units == 20)
        units = 25.4 if inches and letter != 'A' else 1
        self.api.step_off_limit('XYZA'.index(letter), distance * units, feeds[0] * units)
        self._parser.position = self._measured_position()
        return ['[MSG:E-Cut: %s]' % self.api.fault_reason, 'ok']

    def _words(self, text):
        text = ''.join(_strip_comments(text).upper().split())
        words, pos = [], 0
        while pos < len(text):
            match = _WORD.match(text, pos)
            if not match:
                raise GcodeError(2, 'Expected a letter followed by a finite number')
            value = float(match[2])
            if not math.isfinite(value):
                raise GcodeError(2, 'Non-finite number')
            words.append((match[1], value))
            pos = match.end()
        return words

    def _validated_plan(self, text, jog=False):
        marker = self._stop_marker()
        try:
            plan = self._plan(text, jog)
            self._check_stop(marker)
            return plan
        except GcodeError:
            raise
        except (EcutError, ValueError, OverflowError) as error:
            raise GcodeError(20, str(error)) from error

    def _plan(self, text, jog=False):
        parser = copy.deepcopy(self._parser)
        wcs, stored = copy.deepcopy(self._wcs), copy.deepcopy(self._stored)
        if not self.check_mode:
            self._sync_position(parser)
        origin = list(parser.position)
        if jog:
            parser.motion, parser.feed_mode = 1, 94
        values, groups, gs, ms = {}, set(), [], []
        for letter, value in self._words(text):
            if letter == 'G':
                if value not in _GROUPS:
                    raise GcodeError(20, f'Unsupported G{value:g}')
                group = _GROUPS[value]
                if group in groups:
                    raise GcodeError(21, 'More than one command in a modal group')
                groups.add(group)
                gs.append(value)
            elif letter == 'M':
                if value not in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 30):
                    raise GcodeError(20, f'Unsupported M{value:g}')
                group = 'spindle' if value in (3, 4, 5) else 'coolant' if value in (7, 8, 9) else 'flow'
                if group in groups:
                    raise GcodeError(21, 'More than one command in a modal group')
                groups.add(group)
                ms.append(int(value))
            else:
                if letter not in 'FIJKLNPRSTXYZ' and not (letter == 'A' and self._axis_count() == 4):
                    raise GcodeError(20, f'Unsupported {letter} word')
                if letter in values:
                    raise GcodeError(25, f'Repeated {letter} word')
                if letter in 'FNPTS' and value < 0:
                    raise GcodeError(4, f'Negative {letter} value')
                values[letter] = value
        probing = 38.2 in gs or 31 in gs
        if (any(g in gs for g in (38.3, 38.4, 38.5)) or (probing and not self.api.config.unverified.probing)):
            raise GcodeError(20, 'Probing refused: physical input cycle capture is not verified')
        if probing and (self._preparing or jog):
            raise GcodeError(20, 'Probing is not allowed in a prepared file or a jog')
        if probing and not any(k in values for k in 'XYZ'):
            raise GcodeError(26, 'Probe requires an axis word')
        if jog and (ms or any(g not in (20, 21, 90, 91, 53) for g in gs)
                    or any(k not in 'FXYZA' for k in values) or 'F' not in values
                    or not any(k in values for k in 'XYZA')):
            raise GcodeError(16, 'Jog requires axes, F and only G20/G21 G90/G91 G53')
        for letter, maximum in [('N', 10000000), ('T', 255)]:
            if letter in values and (not values[letter].is_integer() or values[letter] > maximum):
                raise GcodeError(23, f'Invalid {letter} integer')
        for g in gs:
            group = _GROUPS[g]
            if group in ('motion', 'plane', 'units', 'distance', 'feed_mode'):
                if group == 'feed_mode' and g != parser.feed_mode:
                    parser.feed = parser.angular_feed = 0
                setattr(parser, group, g if g == 38.2 else int(g))
            elif group == 'wcs':
                parser.wcs = int(g - 54)
            elif group == 'path':
                parser.path_mode, parser.path_tolerance = int(g), None
        scale = 25.4 if parser.units == 20 else 1
        if parser.units == 20:
            lengths = 'XYZIJKR'
            if parser.feed_mode == 94:
                lengths += 'F'
            if 64 in gs:
                lengths += 'P'
            if any(not math.isfinite(values[k] * scale) for k in lengths if k in values):
                raise GcodeError(15, 'Inch conversion overflow')
        if 'F' in values:
            parser.feed = values['F'] * (scale if parser.feed_mode == 94 else 1)
            parser.angular_feed = values['F']
        if 'S' in values:
            parser.speed = values['S']
        if 'T' in values:
            parser.tool, parser.tool_selected = int(values['T']), True
        # A is in degrees: the G20 inch scale applies to X Y Z only
        axes = {i: values[a] * (scale if i < 3 else 1) for i, a in enumerate('XYZA') if a in values}
        consumed = set('FNST')
        non = next((g for g in gs if _GROUPS[g] == 'nonmodal'), None)
        explicit_motion = 'motion' in groups
        axis_non = non in (10, 28, 30, 92)
        if ((axis_non or 'tlo' in groups) and explicit_motion) or (43.1 in gs and (axis_non or non == 53)):
            raise GcodeError(24, 'Conflicting axis commands')
        lines, coolant = [], []
        if 43.1 in gs:
            if set(axes) != {2}:
                raise GcodeError(37, 'G43.1 requires only Z')
            parser.tlo = axes[2]
        if 49 in gs:
            if axes:
                raise GcodeError(24, 'G49 does not accept axes')
            parser.tlo = 0
        offset = self._offset(parser, wcs)
        target = list(parser.position)
        for i, value in axes.items():
            target[i] = value + offset[i] if parser.distance == 90 else target[i] + value
        moving = bool(axes) and not axis_non and 'tlo' not in groups
        if non == 53:
            if parser.motion not in (0, 1):
                raise GcodeError(30, 'G53 requires G0 or G1')
            for i, value in axes.items():
                target[i] = value
        elif non == 4:
            if 'P' not in values:
                raise GcodeError(28, 'G4 requires P seconds')
            consumed.add('P')
        elif non == 10:
            if values.get('L') not in (2, 20) or 'P' not in values or not axes:
                raise GcodeError(28, 'G10 requires L2/L20 P0..6 and axes')
            p = values['P']
            if not p.is_integer() or not 0 <= p <= 6 or 'R' in values:
                raise GcodeError(20, 'Invalid G10 coordinate system')
            index = parser.wcs if p == 0 else int(p) - 1
            for i, value in axes.items():
                wcs[index][i] = value if values['L'] == 2 else (
                    parser.position[i] - parser.g92[i] - (parser.tlo if i == 2 else 0) - value)
            consumed.update('LP')
        elif non == 92:
            if not axes:
                raise GcodeError(26, 'G92 requires an axis')
            for i, value in axes.items():
                parser.g92[i] = parser.position[i] - wcs[parser.wcs][i] - (
                    parser.tlo if i == 2 else 0) - value
        elif non == 92.1:
            parser.g92 = [0.0] * 4
        elif non in (28.1, 30.1):
            if axes:
                raise GcodeError(31, 'Stored-position command does not accept axes')
            stored[0 if non == 28.1 else 1] = list(parser.position)
        elif non in (28, 30):
            if axes:
                lines.append(self._linear(0, target, 0, origin, origin))
            destination = list(parser.position)
            for i in (axes if axes else range(self._axis_count())):
                destination[i] = stored[0 if non == 28 else 1][i]
            # the second leg starts where the first one ended
            leg_start = target if axes else parser.position
            lines.append(self._linear(0, destination, 0, leg_start, leg_start))
            parser.position = destination
            parser.programmed = list(destination)
        if axes and non in (28.1, 30.1, 92.1):
            raise GcodeError(31, 'Unused axis words')
        arc = parser.motion in (2, 3) and not axis_non and 'tlo' not in groups and (
            axes or explicit_motion or any(k in values for k in 'IJKR'))
        if 6 in ms and (arc or non in (28, 30)):
            raise GcodeError(20, 'M6 cannot include motion')
        if arc and non == 4:
            raise GcodeError(24, 'G4 P conflicts with arc P')
        if non in (10, 92, 92.1) or 'tlo' in groups or 'wcs' in groups:
            if not all(math.isfinite(v) for v in self._offset(parser, wcs)):
                raise GcodeError(15, 'Coordinate offset overflow')
            if non == 10 and not all(math.isfinite(v) for v in wcs[index]):
                raise GcodeError(15, 'Coordinate system overflow')
        if 64 in gs and 'P' in values:
            # G64 P<tolerance>: the P word is the tolerance, so it cannot also be a dwell, G10 or arc P.
            if arc or non in (4, 10):
                raise GcodeError(24, 'G64 P conflicts with another P word in the block')
            if not values['P'] > 0:
                raise GcodeError(4, 'G64 P must be a positive tolerance')
            parser.path_tolerance = values['P'] * scale
            consumed.add('P')
        if non in (28, 30):
            corner = self.path_deviation_mm(parser)
            if corner is not None:
                lines = [MotionLine(line, corner) for line in lines]
        points = []
        if moving or arc:
            if parser.motion == 80:
                raise GcodeError(31, 'Axis words with G80')
            if parser.motion != 0 and (parser.feed <= 0 or (
                    parser.feed_mode == 93 and 'F' not in values)):
                raise GcodeError(22, 'A positive F is required for this motion')
            if arc:
                points, length = self._arc(parser, target, values, scale)
                consumed.update('IJKRP')
            else:
                points = [target]
                distance = self._linear_distances(parser.position, target)
                # A zero-count move still needs a positive F before the planner skips it.
                length = feed_path_length(distance) or 1.0
            # G94 feed is stored in mm/min of the linear part; a pure rotary move uses the modal angular feed
            # (degrees/min as written). A mixed move keeps the inch feed of its linear part.
            pure_rotary = bool(axes) and not arc and not any(distance[:3])
            feed = (parser.angular_feed if pure_rotary else parser.feed) if parser.feed_mode == 94 else length * parser.feed
            # Path control: only the end of the programmed move gets the mode's corner limit. G61's 0 would
            # stop at every chord vertex of an arc, so interior vertices keep the junction setting, or the
            # G64 P tolerance, which bounds how far the chords may leave the programmed arc.
            end = None if jog else self.path_deviation_mm(parser)
            interior = None if parser.path_mode == 61 else end
            if arc and parser.path_tolerance:
                # Reserve half the G64 P budget for chord approximation in _arc.
                interior = min(end, parser.path_tolerance / 2)
            if parser.motion in (31, 38.2):
                if len(axes) != 1 or next(iter(axes)) > 2:
                    raise GcodeError(26 if not axes else 20, 'Probe requires exactly one X, Y or Z word')
                axis = next(iter(axes))
                if not self.check_mode:   # no motion in a check: the position after its probe is not known
                    try:
                        self.api.probe_counts(axis, target[axis] - self.api.logical_position_mm()[axis])
                    except EcutError as error:
                        raise GcodeError(33, str(error)) from error
                lines.append(f'G21 G90 G38.2 {"XYZ"[axis]}{target[axis]:.9f} F{feed:.9f}')
                parser.position = target
                parser.motion = 1  # a probe runs only where the block says so
                points = []
            for n, point in enumerate(points, 1):
                line = self._linear(0 if parser.motion == 0 else 1, point, feed, origin, origin)
                corner = end if n == len(points) else interior
                lines.append(line if corner is None else MotionLine(line, corner))
            parser.position = target
            parser.programmed = list(target)
        if any(k not in consumed and k not in 'XYZA' for k in values):
            raise GcodeError(36, 'Unused value words')
        # Validate all targets before a spindle/coolant action can run.
        tolerance = self.api.config.soft_limit_tolerance_mm
        previous = list(origin)
        for line in lines:
            self._planning_checkpoint()
            wordmap = dict(self._words(line))
            for i, name in enumerate('XYZA'[:self._axis_count()]):
                axis = self.api.config.axes[i]
                value = wordmap.get(name, parser.position[i])
                if not axis.enabled and abs(value - self._parser.position[i]) > 1e-9:
                    raise GcodeError(20, f'Axis {name} is disabled')
                scale = self.api._axis_scale(i)
                raw = value * scale
                if not math.isfinite(raw) or not -2147483648 <= raw <= 2147483647:
                    raise GcodeError(15, 'Target outside signed 32-bit counts')
                if name in wordmap and axis.enabled and axis.soft_limits_enabled:
                    try:
                        check_soft_limit_move(axis, previous[i], value, tolerance, name)
                        # The planner checks the actual count endpoints, not just the requested coordinates.
                        check_soft_limit_move(axis, round(previous[i] * scale) / scale, round(raw) / scale,
                                              tolerance, name)
                    except EcutError as error:
                        raise GcodeError(15, f'Soft limit on {name}') from error
                if name in wordmap:
                    previous[i] = value
        before = []
        if 'T' in values:
            before.append(f'T{parser.tool}')
        spindle = next((m for m in ms if m in (3, 4, 5)), None)
        if spindle is not None:
            parser.spindle = spindle
        if spindle is not None or 'S' in values:
            direction = {3: 'SPINDLE_CW', 4: 'SPINDLE_CCW', 5: None}[parser.spindle]
            effective_speed = self._effective_speed(parser.speed)
            self.api._validate_spindle(effective_speed, direction)
            before.append((f'M{spindle} ' if spindle is not None else '') + f'S{effective_speed:g}')
        for m in ms:
            if m in (7, 8, 9):
                names = ('MIST',) if m == 7 else ('FLOOD',) if m == 8 else ('MIST', 'FLOOD')
                for name in names:
                    sig = self.api.config.outputs[name]
                    if m != 9 and not sig.enabled:
                        raise GcodeError(20, f'{name} output is not configured')
                    if sig.enabled:
                        coolant.append((name, m != 9))
                if m == 9:
                    parser.coolant.clear()
                else:
                    parser.coolant.add(m)
        if non == 4:
            before.append(f'G4 P{values["P"]:.6f}')
        if 6 in ms:
            if not parser.tool_selected or axes or 0 in ms:
                raise GcodeError(20, 'M6 requires selected T and no axes')
            lines.append(f'T{parser.tool} M6')
            parser.spindle, parser.coolant = 5, set()
        if 0 in ms:
            lines.append('M0')
        ended = any(m in ms for m in (2, 30))
        if ended:
            # Program end restores G54 while retaining G92 and the tool offset.
            reset = copy.copy(parser)
            reset.wcs = 0
            if not all(math.isfinite(v) for v in self._offset(reset, wcs)):
                raise GcodeError(15, 'Coordinate offset overflow')
            lines.append('M30')
        lines = before + lines
        compile_program(lines, checkpoint=self.api._planning_checkpoint)
        return parser, wcs, stored, lines, coolant, ended

    def _linear_distances(self, start, target):
        # Match the normalized motion words and the planner's rounding of each endpoint.
        distances = []
        for i in range(self._axis_count()):
            scale = self.api._axis_scale(i)
            first = round(float(f'{start[i]:.9f}') * scale, 0)
            last = round(float(f'{target[i]:.9f}') * scale, 0)
            distances.append(abs((last - first) / scale))
        return distances

    def _linear(self, motion, target, feed, start=None, base=None):
        reduced_rapid = motion == 0 and self._rapid_override != 100
        if reduced_rapid:
            start = self._parser.position if start is None else start
            distance = self._linear_distances(start, target)
            length = math.sqrt(sum(v*v for v in distance))
            limits = [self.api.config.axes[i].max_velocity_mm_s * length / distance[i]
                      for i in range(len(distance)) if distance[i] > 0]
            # the planner reads F as the speed along the feed path (XYZ when it moves): ask for the selected
            # share of the rapid speed along the whole path
            feed = (min(limits) * 60 * self._rapid_override / 100 * feed_path_length(distance) / length
                    if limits else 1)
            feed /= max(.1, self.api.feed_override)
            motion = 1
        # A word per axis that changes against the real start of this leg; a disabled A is never a target
        base = self._parser.position if base is None else base
        coordinates = ' '.join(f'{name}{target[i]:.9f}' for i, name in enumerate('XYZA'[:self._axis_count()])
                               if abs(target[i] - base[i]) > 1e-9
                               or (i < 3 and self.api.config.axes[i].enabled))
        line = f'G21 G90 G{motion} {coordinates}' + (f' F{feed:.9f}' if motion else '')
        return MotionLine(line, reduced_rapid=True) if reduced_rapid else line

    def _arc(self, parser, target, values, scale):
        a, b, linear = {17: (0, 1, 2), 18: (2, 0, 1), 19: (1, 2, 0)}[parser.plane]
        start = parser.position
        clockwise = parser.motion == 2
        dx, dy = target[a] - start[a], target[b] - start[b]
        if parser.distance == 91:
            for axis in (a, b):
                if values.get('XYZ'[axis], 0) and target[axis] == start[axis]:
                    raise GcodeError(33, 'Relative arc increment lost at current position')
        has_offsets = any(k in values for k in 'IJK')
        if 'R' in values:
            if has_offsets:
                raise GcodeError(36, 'R and IJK cannot be combined')
            radius = abs(values['R'] * scale)
            chord = math.hypot(dx, dy)
            # one motor count of slack: the rounding of an exact semicircle is not an error
            slack = 1 / min(abs(self.api._axis_scale(i)) for i in (a, b))
            if chord == 0 or radius == 0 or chord > 2 * radius + slack:
                raise GcodeError(34, 'Invalid radius arc')
            radius = max(radius, chord / 2)
            h = math.sqrt(max(0, radius * radius - chord * chord / 4))
            sign = -1 if clockwise else 1
            if values['R'] < 0:
                sign = -sign
            center = (start[a] + dx / 2 - sign * dy * h / chord,
                      start[b] + dy / 2 + sign * dx * h / chord)
        else:
            names = 'IJK'
            if names[linear] in values or not any(names[i] in values for i in (a, b)):
                raise GcodeError(35, 'Arc requires offsets in the selected plane')
            center = (start[a] + values.get(names[a], 0) * scale,
                      start[b] + values.get(names[b], 0) * scale)
            radius = math.hypot(start[a] - center[0], start[b] - center[1])
            end_radius = math.hypot(target[a] - center[0], target[b] - center[1])
            # the GRBL rule: more than 0.5 mm, or more than 0.005 mm and 0.1 % of the radius
            mismatch = abs(radius - end_radius)
            if radius <= 0 or (mismatch > .005 and (mismatch > .5 or mismatch > radius * .001)):
                raise GcodeError(33, 'Arc endpoint radius mismatch')
        begin = math.atan2(start[b] - center[1], start[a] - center[0])
        end = math.atan2(target[b] - center[1], target[a] - center[0])
        # Decide direction before rounding to motor counts, even from a measured start.
        on_start = dx == 0 and dy == 0
        if 'R' not in values and on_start:
            sweep = -2 * math.pi if clockwise else 2 * math.pi
        else:
            sweep = (end - begin) % (2 * math.pi)
            if clockwise:
                sweep -= 2 * math.pi
            # An end beside the start on the same radius line has no angle: the rounding of atan2 must not turn it
            # into a full circle.
            short = math.remainder(end - begin, 2 * math.pi)
            if 'R' not in values and abs(short) <= 1e-15:
                sweep = 0.0
        # P = number of turns (LinuxCNC): P1 is the plain arc, each count above 1 adds one full circle.
        turns = float(values.get('P', 1))
        if not turns.is_integer() or turns < 1:
            raise GcodeError(23, 'Arc P must be a positive integer number of turns')
        if turns > 1:
            if turns > 100000:
                raise GcodeError(14, 'Arc exceeds host segment limit')
            sweep += (turns - 1) * (-2 * math.pi if clockwise else 2 * math.pi)
        tolerance = self._host[12]
        if parser.path_tolerance:
            tolerance = min(tolerance, parser.path_tolerance / 2)
        # At least 8 segments per full circle, whatever the tolerance.
        step = min(math.pi / 4, 2 * math.acos(max(-1, min(1, 1 - tolerance / radius))))
        count = max(1, math.ceil(abs(sweep) / max(step, 1e-9)))
        if count > 100000:
            raise GcodeError(14, 'Arc exceeds host segment limit')
        points = []
        for n in range(1, count + 1):
            self._planning_checkpoint()
            fraction = n / count
            point = list(start)
            angle = begin + sweep * fraction
            point[a], point[b] = center[0] + radius * math.cos(angle), center[1] + radius * math.sin(angle)
            point[linear] += (target[linear] - start[linear]) * fraction
            point[3] += (target[3] - start[3]) * fraction
            points.append(target if n == count else point)
        return points, feed_path_length((abs(sweep) * radius, target[linear] - start[linear], 0.0, target[3] - start[3]))

    def path_deviation_mm(self, parser=None):
        """Corner deviation for `LinearMove.corner_deviation_mm` under the active path control mode.

        None: G64 without P, the junction deviation setting applies. 0.0: G61 exact path.
        Otherwise the G64 P tolerance in mm, never above the junction deviation setting.
        """
        parser = parser or self._parser
        if parser.path_mode == 61:
            return 0.0
        if parser.path_tolerance is None:
            return None
        return min(parser.path_tolerance, self.api.config.junction_deviation_mm)

    def _effective_speed(self, programmed):
        if programmed == 0:
            return 0
        spindle = self.api.config.spindle
        return max(spindle.speed_rpm_min, min(spindle.speed_rpm_max,
                   programmed * self._spindle_override / 100))

    def run_startup(self):
        responses = []
        for line in self._startup:
            if line:
                self.execute_line(line)
                responses.append(f'>{line}:ok')
        return responses

    def _outputs_stopped(self):
        for parser in (self._parser, self._active_parser):
            if parser is not None:
                parser.spindle, parser.coolant = 5, set()
        self._held_modal = None
        self._live_spindle = (5, self._parser.speed)

    def _stop_marker(self):
        return self.api._stop_generation, self._program_epoch

    def _check_stop(self, marker):
        if marker != self._stop_marker():
            raise GcodeError(8, 'G-code block was interrupted')

    def _execute(self, lines, coolant, marker):
        generation, epoch = marker
        try:
            self._check_stop(marker)
            if lines or coolant:
                self.api._require_motion_allowed()
                self._check_stop(marker)
            for name, on in coolant:
                self.api.wait_for_hold_release(on)
                self._check_stop(marker)
                self.api.set_output(name, on)
                self._check_stop(marker)
            if lines:
                self.api.run_gcode(lines)
                # M2/M30 normally stops the controller too, but doesn't cancel the program.
                if lines[-1] != 'M30' or epoch != self._program_epoch:
                    self._check_stop(marker)
        finally:
            # A streamed stop shuts down the outputs only after braking.
            if generation != self.api._stop_generation:
                self._outputs_stopped()

    def _probe_report(self):
        result = self.api.last_probe_result
        point = result['position_mm'] if result is not None else [0.0] * 4
        return f'[PRB:{self._coordinates(point)}:{int(result is not None)}]'

    def _system(self, text):
        if text == '$':
            return ['[HLP:$$ $# $G $I $N $C $X $J= $RST=$/#/*]',
                    '[MSG:E-Cut host adapter; sensor cycles, laser and driver sleep unverified]',
                    '[MSG:E-Cut axis settings: XYZ mm, A degrees; $110..113 units/min; $120..123 units/s2]',
                    '[MSG:E-Cut host extension $140..143 deceleration units/s2; 0 follows acceleration]', 'ok']
        if text == '$$':
            return [f'${key}={value:g}' for key, value in sorted(self.settings.items())] + ['ok']
        if text == '$I':
            return ['[VER:1.1h:E-Cut host compatibility]',
                    '[OPT:V,1,128]',
                    '[NEWOPT:PROBE]' if self.api.config.unverified.probing and any(
                        entry['name'] == 'PROBE' and entry['readable'] for entry in self.api.effective_inputs())
                    else '[NEWOPT:NOPROBE]',
                    '[AXS:4:XYZA]' if self._axis_count() == 4 else '[AXS:3:XYZ]',
                    '[MSG:Host lookahead for prepared motion batches; live feed override up to 100 % during execution]',
                    '[MSG:Experimental bench-only SH-9001 firmware 2.4.8.288 backend; firmware not auto-identified]',
                    '[MSG:Opt-in probe uses unverified stationary controller counts, not a calibrated contact latch; no probes in jobs]',
                    'ok']
        if text == '$G':
            p = self._parser
            feed = p.feed / 25.4 if p.units == 20 and p.feed_mode == 94 else p.feed
            coolant = ' '.join(f'M{m}' for m in sorted(p.coolant)) or 'M9'
            return [f'[GC:G{p.motion} G{54+p.wcs} G{p.plane} G{p.units} G{p.distance} '
                    f'G{p.feed_mode} M{p.spindle} {coolant} T{p.tool} F{feed:g} S{p.speed:g}]', 'ok']
        if text == '$#':
            rows = [f'[G{54+i}:{self._coordinates(v)}]' for i, v in enumerate(self._wcs)]
            rows += [f'[G{28+i*2}:{self._coordinates(v)}]' for i, v in enumerate(self._stored)]
            return rows + [f'[G92:{self._coordinates(self._parser.g92)}]',
                           f'[TLO:{self._length_text(self._parser.tlo)}]',
                           self._probe_report(),
                           'ok']
        if text == '$C':
            if not self.check_mode:
                self._check_snapshot = copy.deepcopy((self._parser, self._wcs, self._stored))
                self.check_mode = True
                return ['[MSG:Enabled]', 'ok']
            self._parser, self._wcs, self._stored = self._check_snapshot
            self._check_snapshot = None
            self.check_mode = False
            return ['[MSG:Disabled]', 'ok']
        if text == '$X':
            if self.check_mode:
                raise GcodeError(8, 'Unlock unavailable in check mode')
            frame = self.api._wait_for_rx(.5)
            if frame is None or self.api.estop_active or self.api.limits_triggered or self.api.state in (State.ERROR, State.ESTOP):
                raise GcodeError(9, 'Unlock refused: reset and fresh safe inputs required')
            self.api._check_resume_inputs()
            return ['[MSG:Caution: Unlocked]', 'ok']
        if text in ('$H', '$HX', '$HY', '$HZ', '$HA'):
            return self._home_cycle(text[2:])
        if text.startswith('$H'):
            raise GcodeError(3, 'Unsupported system command')
        if text == '$SLP':
            raise GcodeError(20, 'Driver disable/sleep command is not verified')
        if text.startswith('$J='):
            if self.check_mode:
                raise GcodeError(8, 'Jog unavailable in check mode')
            if self.api.state == State.ESTOP and self.api.limits_triggered:
                return self._step_off_limit(text[3:])
            marker = self._stop_marker()
            parser, _, _, lines, coolant, _ = self._validated_plan(text[3:], jog=True)
            self._check_stop(marker)
            self.api.forget_settle()   # no settle pause belongs to a jog
            self._execute(lines, coolant, marker)
            self._parser.position = parser.position
            return ['ok']
        if text == '$N':
            return [f'$N{i}={line}' for i, line in enumerate(self._startup)] + ['ok']
        match = re.fullmatch(r'\$N([01])=(.*)', text)
        if match:
            if self.check_mode:
                raise GcodeError(8, 'Startup storage unavailable in check mode')
            if any(letter == 'M' and value in (0, 6) for letter, value in self._words(match[2])):
                raise GcodeError(20, 'Startup blocks cannot wait for M0/M6 confirmation')
            self._validated_plan(match[2])
            self._startup[int(match[1])] = match[2]
            self._save_or_warn()
            return ['ok']
        if text.startswith('$RST='):
            if self.check_mode or self.api.state != State.IDLE:
                raise GcodeError(8, 'Host restore requires idle and check mode disabled')
            kind = text[5:]
            if kind not in ('$', '#', '*'):
                raise GcodeError(3, 'Unsupported restore selector')
            if kind in ('$', '*') and self._native:
                raise GcodeError(20, 'Native setting restore requires the machine profile; automatic reset refused')
            if kind in ('$', '*'):
                self._host = {10: 1, 12: .002, 13: 0, 32: 0}
            if kind in ('#', '*'):
                self._wcs, self._stored = [[0.] * 4 for _ in range(6)], [[0.] * 4 for _ in range(2)]
            if kind == '*':
                self._startup = ['', '']
            self._save_or_warn()
            return ['[MSG:E-Cut PC settings restored; board EEPROM unchanged]', 'ok']
        match = re.fullmatch(r'\$(\d+)=([-+]?(?:\d+(?:\.\d*)?|\.\d+))', text)
        if match:
            self._set_setting(int(match[1]), float(match[2]))
            return ['ok']
        raise GcodeError(3, 'Unsupported system command')

    def single_axis_homing_axes(self):
        """Configured axes that can use the host adapter's single-axis sensor cycle."""
        config = self.api.config
        if not config.unverified.homing or config.homing_mode not in (0, 1, 2, 3):
            return ''
        axes = []
        for index, axis in enumerate('XYZA'):
            homing = config.homing[index]
            if not config.axes[index].enabled or not homing.enabled or homing.use_index_pulse:
                continue
            if config.homing_mode:
                signal = config.inputs[axis + '_HOME']
                if not signal.enabled or signal.port != 1:
                    continue
            axes.append(axis)
        return ''.join(axes)

    def _home_cycle(self, letter):
        """Run a single-axis sensor cycle, or the cycle of all axes in the configured Order."""
        if not self.api.config.unverified.homing:
            raise GcodeError(20, 'Homing refused: physical input cycle capture is not verified. '
                                 'Without home switches, open E-Cut settings and click Reference all')
        if self.check_mode or self.pending_tool_change is not None:
            raise GcodeError(8, 'Homing requires check mode disabled and no tool change pending')
        config = self.api.config
        if letter:
            axes = ['XYZA'.index(letter)]
        else:
            axes = [axis for axis in range(4) if config.homing[axis].enabled and config.axes[axis].enabled]
            # a rotary A without a home switch must not stop the homing of X, Y and Z
            if 3 in axes and not self.api.home_input_ready(3):
                axes.remove(3)
        if not axes:
            self.api.home_axes([])
        self._homing = True
        try:
            # 1 call for each axis: an axis that stands on its shared limit switch leaves it only by itself
            for axis in self.api.home_order(axes):
                self.api.home_axes([axis])
        finally:
            self._homing = False
            self._parser.position = self._measured_position()
        if not letter and config.axes[3].enabled and 3 not in self.api.homed_axes:
            return ['[MSG:A axis was not homed: it has no home switch or its homing is off]', 'ok']
        return ['ok']

    def _set_setting(self, key, value):
        if self.check_mode or self.api.state != State.IDLE or self.pending_tool_change is not None:
            raise GcodeError(8, 'Settings require idle and check mode disabled')
        if not math.isfinite(value):
            raise GcodeError(2, 'Non-finite setting')
        if key in (10, 13, 32, 12):
            if key == 12 and 0 < value <= ARC_TOLERANCE_MAX_MM:
                self._host[key] = value
            elif key == 10 and value in (0, 1):
                self._host[key] = int(value)
            elif key == 13 and value in (0, 1):
                self._host[key] = int(value)
            elif key == 32 and value == 0:
                self._host[key] = 0
            else:
                raise GcodeError(20, 'Unsupported reporting mask or synchronized laser mode')
            self._save_or_warn()
            return
        candidate = copy.deepcopy(self.api.config)
        self._candidate_setting(candidate, key, value)
        try:
            encode_config(candidate)
        except (EcutError, ValueError, OverflowError) as error:
            raise GcodeError(3, str(error)) from error
        previous = self.api._config
        self.api._config = candidate
        self.api._acc.config = candidate
        if key == 11 or 140 <= key <= 143:
            if self.api._initialized_config is not None:
                snapshot = copy.deepcopy(self.api._initialized_config)
                if key == 11:
                    snapshot['junction_deviation_mm'] = value
                else:
                    snapshot['axes'][key - 140]['deceleration_mm_s2'] = value or None
                self.api._initialized_config = snapshot
            self._native[key] = value
            self._save_or_warn()
            return
        self._push_or_restore(previous, set(self.api.homed_axes))
        self._native[key] = value
        self._parser.spindle, self._parser.coolant = 5, set()
        self._parser.position = self._measured_position()
        self._save_or_warn()

    @staticmethod
    def _candidate_setting(candidate, key, value):
        if key == 11:
            if value < 0:
                raise GcodeError(3, 'Junction deviation must be nonnegative')
            candidate.junction_deviation_mm = value
        elif 100 <= key <= 103:
            if not value.is_integer() or value <= 0:
                raise GcodeError(3, 'Native steps/mm requires a positive integer')
            candidate.axes[key - 100].steps_per_mm = int(value)
        elif 110 <= key <= 113 or 120 <= key <= 123:
            if value <= 0:
                raise GcodeError(3, 'Rate/acceleration must be positive')
            axis = key % 10
            if key < 120:
                candidate.axes[axis].max_velocity_mm_s = value / 60
            else:
                candidate.axes[axis].acceleration_mm_s2 = value
        elif 140 <= key <= 143:
            if value < 0:
                raise GcodeError(3, 'Deceleration must be nonnegative; 0 follows acceleration')
            candidate.axes[key - 140].deceleration_mm_s2 = value or None
        elif 150 <= key <= 153:
            candidate.axes[key - 150].soft_limit_negative_mm = value
        elif 160 <= key <= 163:
            candidate.axes[key - 160].soft_limit_positive_mm = value
        elif 170 <= key <= 173:
            if value not in (0, 1):
                raise GcodeError(3, 'Soft limit switch must be 0 or 1')
            candidate.axes[key - 170].soft_limits_enabled = bool(value)
        elif key in (30, 31):
            setattr(candidate.spindle, 'speed_rpm_max' if key == 30 else 'speed_rpm_min', value)
        else:
            raise GcodeError(20, f'Setting ${key} has no verified equivalent on E-Cut')

    def _length_text(self, value):
        # as GRBL prints it: the Sender takes this step (.0001 inch or .001 mm) as the tolerance of its checks
        return f'{value / 25.4:.4f}' if self._host[13] else f'{value:.3f}'

    def _coordinates(self, values):
        # A is a rotary axis in degrees: the inch report mode does not scale it
        return ','.join(f'{v:.3f}' if i == 3 else self._length_text(v)
                        for i, v in enumerate(values[:self._axis_count()]))

    def status_report(self, state=None):
        if state is None:
            state = {State.IDLE: 'Idle', State.RUNNING: 'Run', State.PAUSED: 'Hold:0',
                     State.ESTOP: 'Alarm', State.ERROR: 'Alarm', State.DISCONNECTED: 'Alarm'}[self.api.state]
        if self._homing and state == 'Run':
            state = 'Home'
        if self.check_mode and self.api.state not in (State.ERROR, State.ESTOP, State.DISCONNECTED):
            state = 'Check'
        position, offset = self._measured_position(), self._offset()
        kind = 'MPos' if self._host[10] else 'WPos'
        if kind == 'WPos':
            position = [p - o for p, o in zip(position, offset)]
        override = round(self._effective_feed_override() * 100)
        speed = self.api._spindle_rpm
        # the accessory field of the sender protocol: S = spindle CW, C = spindle CCW
        accessory = {'SPINDLE_CW': 'S', 'SPINDLE_CCW': 'C'}.get(self.api._spindle_direction or '', '')
        for name, letter in (('FLOOD', 'F'), ('MIST', 'M')):
            if self.api._logical_outputs.get(name):
                accessory += letter
        accessory = f'|A:{accessory}' if accessory else ''
        pins = self.api.active_pins
        pins = f'|Pn:{pins}' if pins else ''
        # E-Cut status does not provide measured velocity or spindle RPM.
        return (f'<{state}|{kind}:{self._coordinates(position)}|FS:0,{speed:g}{pins}'
                f'|WCO:{self._coordinates(offset)}|Ov:{override},{self._rapid_override},{self._spindle_override}'
                f'{accessory}>')

    def reset(self):
        self._program_epoch += 1
        interlocked = None
        try:
            self.api.reset()
        except EcutInterlocked as error:
            interlocked = error   # the board is initialized: the host state is reset too
        if self._check_snapshot is not None:
            _, self._wcs, self._stored = self._check_snapshot
        self.check_mode = False
        self._check_snapshot = None
        self._rapid_override = self._spindle_override = 100
        self.api.feed_override = 1
        self.api.rate_limit = 1
        self._program_feed_request = None   # a reset restores 100 %, also after a running program
        self._line_feed_request = None
        self._parser = _Parser(position=self._measured_position())
        if interlocked is not None:
            raise interlocked
        # The G-code Sender detects the adapter by this banner (its banner check).
        return ["E-Cut host adapter 1.0 ['$' for help]"]

    def _effective_feed_override(self):
        running = self._program_running or self._line_running
        return self.api.feed_override * (self.api.rate_limit if running else 1)

    def _program_rate(self, feed):
        safety = self.api.config.safety
        baseline = self.api.feed_override
        if not baseline:
            return 1.0  # a zero ceiling cannot plan motion
        return max(safety.min_feedrate_override_pct / 100, min(feed, baseline)) / baseline

    def realtime(self, code):
        if code == ord('?'):
            return [self.status_report()]
        if code == 0x18:
            return self.reset()
        if self._program_running and 0x90 <= code <= 0x94 and not self.check_mode:
            if code == 0x90:
                rate = 1.0
            else:
                rate = self._effective_feed_override() + {0x91: .1, 0x92: -.1, 0x93: .01, 0x94: -.01}[code]
            above = rate > 1.0 + 1e-9
            self._program_feed_request = None   # the operator changed it: the job end keeps the new value
            self.api.rate_limit = self._program_rate(rate)
            if above:
                return ['[MSG:E-Cut: feed override above 100 % is not available during a program]']
            return []
        if self._line_running and 0x90 <= code <= 0x94 and not self.check_mode:
            # The running line is planned: the override scales its stream, and never above the planned speed.
            increments = {0x91: .1, 0x92: -.1, 0x93: .01, 0x94: -.01}
            previous = (self.api.feed_override if self._line_feed_request is None
                        else self._line_feed_request)
            value = 1.0 if code == 0x90 else max(.1, min(2, previous + increments[code]))
            self._line_feed_request = value
            self.api.rate_limit = self._program_rate(value)
            if value > self.api.feed_override + 1e-9:
                return ['[MSG:E-Cut: the running move cannot go faster than planned; '
                        'the feed override applies from the next move]']
            return []
        if self._program_running and (0x90 <= code <= 0x9e or code in (0xa0, 0xa1)):
            raise GcodeError(20, 'Overrides are unavailable during a prepared program')
        if self.check_mode:
            raise GcodeError(8, 'Physical realtime action unavailable in check mode')
        if code == ord('!'):
            self.api.pause()
        elif code == ord('~'):
            if self.pause_reason == 'M6':
                raise GcodeError(20, 'Use confirm_tool_change() for the pending M6 tool')
            self.api.resume()
            self._restore_held_modal()
        elif code == 0x85:
            self._program_epoch += 1
            self.api.request_stop()
            if not self.api.stop_pending:
                self._outputs_stopped()
        elif code in (0x90, 0x91, 0x92, 0x93, 0x94):
            increments = {0x91: .1, 0x92: -.1, 0x93: .01, 0x94: -.01}
            self.api.feed_override = 1 if code == 0x90 else max(.1, min(2,
                self.api.feed_override + increments[code]))
        elif code in (0x95, 0x96, 0x97):
            self._rapid_override = {0x95: 100, 0x96: 50, 0x97: 25}[code]
        elif code in (0x99, 0x9a, 0x9b, 0x9c, 0x9d):
            if self.pause_reason is not None or self.api.state == State.PAUSED:
                raise GcodeError(20, 'Spindle override refused during operator confirmation/hold')
            previous = self._spindle_override
            changes = {0x9a: 10, 0x9b: -10, 0x9c: 1, 0x9d: -1}
            self._spindle_override = 100 if code == 0x99 else max(10, min(200,
                previous + changes[code]))
            try:
                self.api.spindle_speed(self._effective_speed((self._active_parser or self._parser).speed))
            except Exception:
                self._spindle_override = previous
                raise
        elif code in (0xa0, 0xa1):
            name, modal = ('FLOOD', 8) if code == 0xa0 else ('MIST', 7)
            if not self.api.config.outputs[name].enabled:
                raise GcodeError(20, f'{name} output is not configured')
            active = not self.api.read_output(name)
            if active:
                if self.pause_reason is not None or self.api.state == State.PAUSED or self.api.hold_requested:
                    raise GcodeError(20, 'Coolant toggle refused during operator confirmation/hold')
                self.api._check_resume_inputs()
            self.api.set_output(name, active)
            if active:
                (self._active_parser or self._parser).coolant.add(modal)
            else:
                (self._active_parser or self._parser).coolant.discard(modal)
        elif code == 0x84:
            self.api.pause()
            raise GcodeError(20, 'Safety-door parking is not verified; feed held')
        else:
            raise GcodeError(20, f'Realtime 0x{code:02x} hardware effect is not verified')
        return []
