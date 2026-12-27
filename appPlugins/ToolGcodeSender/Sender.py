# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     10/16/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################

import collections
import dataclasses
import functools
import logging
import ipaddress
import math
import operator
import os
import random
import re
import threading
import time
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path
from types import SimpleNamespace

from PyQt6 import QtWidgets, QtCore, QtGui, sip

import serial
from shapely.geometry import MultiPoint, Point, box
import serial.tools.list_ports

from appTool import AppTool
from appCommon import MachineSafety
from camlib import app_option
from defaults import AppDefaults
from appGUI.GUIElements import (
    VerticalScrollArea, FCFileSaveDialog, FCMessageBox, RadioSet, FCSpinner)
from appEditors.text_editor.code_edit import CodeEdit
from appGUI.machine_profile_ui import report_gate
from appGUI.MachineQuestion import ask_beside_stop
from camlib import CNCjob, flatten_shapely_geometry

from appPlugins.Common.levelling_core import LevellingEngine
from appPlugins.ToolGcodeSender.SenderLevelling import SenderLevelling
from appPlugins.ToolGcodeSender.SenderEstimate import line_parts, rapid_rate
from appPlugins.Common.grbl.grbl_protocol import (
    parse_grbl_status_state, parse_grbl_setting, parse_grbl_active_wcs, grbl_reply_error, probe_timeout_s,
    parse_grbl_status_report, work_position, scale_position, grbl_report_scale, grbl_modes_confirmed,
    parse_grbl_probe_output, parse_grbl_offsets, check_wcs_not_rotated, grbl_wcs_p_number, parse_grbl_modal, parse_grbl_work_offset)
from appPlugins.Common.gcode_segment import parse_toolpath, _words, _g_key
from appPlugins.Common.levelling_interp import (
    build_bilinear_grid, bilinear_offset, bicubic_offset, bicubic_supported, nearest_offset)
from appPlugins.ToolGcodeSender import SenderGen, SenderKeys, SenderEstimate, SenderMacros, SenderPendant
from appPlugins.Common.grbl.grbl_client import (
    GrblClient, STATUS_POLL, IO_STATUS, IO_STATUS_PERIOD, MONITOR_OPS, is_controller_banner, is_grblhal_banner,
    is_native_jog_banner, list_serial_ports,
    stream_lines, StepGate, validate_stream_lines, _GrblProbeAbort, GRBL_RX_BUFFER, GRBL_MAX_LINE, HOMING_LINE_RE)
from appPlugins.Common.grbl.grbl_protocol import parse_grbl_identity, grbl_capabilities, single_axis_homing_axes
from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
from appPlugins.Common.grbl.grbl_messages import code_text
from appCommon.machine_profile.correct import CorrectionRefused
from appCommon.machine_profile.facts import active_profile_of, active_profile_problem
from appCommon.machine_profile.output import (
    calibration_hash, check_probe_moves, correction_matrix, has_reject, map_point, prepare_output,
    setup_from_controller, setup_from_profile, unmap_point)
from appCommon.machine_profile.records import CheckStatus, Purpose, ViolationKind
from appCommon.machine_profile.writer import FileGate, gate_file_text
from appPlugins.ToolGcodeSender.SenderDock import CommandHistory, GrblConfiguration, GrblConsole
from appPlugins.ToolGcodeSender.SenderIO import SenderIOController
from appPlugins.ToolGcodeSender.SenderCameraPane import CameraPane
from appPlugins.ToolGcodeSender.SenderUI import GcodeSenderUI
from appPlugins.ToolGcodeSender.SenderSimulation import SimulationDialog, SimulationController
from appPlugins.ToolGcodeSender.SenderVirtual import VIRTUAL_BACKENDS, create_virtual_port
from appPlugins.ToolGcodeSender.SenderView3d import SenderView3d, TOOL_COLOR, drawable, incomplete_note
from appPlugins.ToolGcodeSender.SenderWidgets import NoWheelValue
from appPlugins.ToolGcodeSender.CameraCalibration import (
    CameraCalibration, CAMERA_NONE, CAMERA_STORED, CAMERA_STALE, CAMERA_Z_MISMATCH)
from appPlugins.ToolGcodeSender.SenderToolChangeUI import apply_button_text
from appPlugins.ToolGcodeSender.ToolChange import (
    plate_mode, ToolChangeSettings, ToolChangeMeasurement, probe_target, check_contact,
    PLATE_NONE, PLATE_FIXED, PLATE_REMOVABLE,
    STATE_OFF, STATE_NO_REFERENCE, STATE_REFERENCE, STATE_MEASURED, STATE_NEEDS_REMOVAL, STATE_READY)

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext

log = logging.getLogger('base')

# The Sender is not finished or verified: it can move a machine in an unsafe way. Physical connections and the
# camera work only when the environment variable FLATCAM_SENDER_DEV is 1. The test suite sets the variable.
# the `$$` values that the Sender keeps: homing, the junction deviation, steps/mm, the rates and the accelerations
ESTIMATE_SETTINGS = (11, 22, 32, 100, 101, 102, 110, 111, 113, 120, 121, 122)
SENDER_DEV_ENV = 'FLATCAM_SENDER_DEV'


# the settings of the connection widgets
# the settings of the camera panel and of the registration panel
CAMERA_OPTION_KEYS = tuple('tools_camera_' + name for name in (
    'device', 'rotation', 'mirror', 'verify_tolerance', 'view_tolerance', 'tolerance_units'))
ALIGNMENT_OPTION_KEYS = ('tools_camera_alignment_tolerance', 'tools_camera_alignment_tolerance_units')

CONNECTION_OPTION_KEYS = tuple('tools_grbl_' + name for name in (
    'controller', 'connection', 'serial_port', 'network_host', 'network_port', 'baudrate'))


def sender_enabled():
    """:return: True if physical Sender connections are enabled (development switch
    FLATCAM_SENDER_DEV=1 or FLATCAM_SENDER_DEV=true or FLATCAM_SENDER_DEV=yes).
    """
    return os.environ.get(SENDER_DEV_ENV, '').strip().lower() in ('1', 'true', 'yes')


SENDER_ACTIONS = (
    'connect', 'start', 'hold', 'resume', 'next_block', 'stop', 'estop', 'reset', 'unlock', 'home', 'jog', 'zero',
    'wcs', 'spindle', 'spindle_off', 'override', 'rapid_override', 'console', 'macro', 'probe', 'edit', 'config')

# The machine situations in order: the first row that matches is used (see ToolGCodeSender._machine_situation).
# Row = (situation, allowed actions). Monitor operations (MONITOR_OPS) are no operation for these rules.
ACTION_RULES = (
    ('not_connected', ('connect', 'estop', 'edit')),    # an edit of the program does not touch the machine
    ('needs_reset', ('reset', 'stop', 'estop', 'spindle_off')),
    ('needs_home', ('home', 'reset', 'unlock', 'estop', 'spindle_off')),
    ('alarm', ('unlock', 'home', 'reset', 'stop', 'estop', 'console', 'spindle_off')),
    ('operation', ('stop', 'estop')),
    ('console_tool', ('resume', 'stop', 'estop')),      # a console M6 on a grblHAL waits for the operator
    ('program_pause', ('resume', 'stop', 'estop')),     # a console or macro line in Hold (M0) or Door
    ('tool_pause', ('resume', 'stop', 'estop', 'reset', 'jog', 'probe', 'zero', 'console', 'spindle', 'macro',
                    'home', 'spindle_off')),
    ('stream_check', ('stop', 'estop')),
    ('stream_hold', ('resume', 'stop', 'estop', 'override', 'rapid_override')),
    ('stream_tool', ('jog', 'console', 'resume', 'stop', 'estop')),
    ('stream_step', ('next_block', 'hold', 'stop', 'estop', 'override', 'rapid_override', 'spindle', 'spindle_off')),
    ('stream', ('hold', 'stop', 'estop', 'override', 'rapid_override', 'spindle', 'spindle_off')),
    ('held', ('resume', 'stop', 'estop', 'reset', 'spindle_off', 'console')),
    ('idle', tuple(name for name in SENDER_ACTIONS if name not in ('resume', 'next_block', 'hold'))),
)

# The actions that reserve a motion operation: a controller that motion is refused on (its axes) does not take them.
MOTION_ACTIONS = ('start', 'home', 'jog', 'zero', 'spindle', 'macro', 'probe')

# The operator widgets of SenderUI (dotted attribute paths) and the action that enables each of them.
# The real-time bytes of the Rapid override buttons: they take the action 'rapid_override', the others 'override'.
RAPID_OVERRIDE_BYTES = (b'\x95', b'\x96', b'\x97')

# The override buttons (ui.ov_buttons) take the action 'override'; ui.jog_wdg takes 'jog' (see _apply_machine_state).
WIDGET_ACTIONS = {
    'step_button': 'next_block', 'stop_probing_button': 'stop',
    'estop_button': 'estop',
    'controller_reset_button': 'reset', 'unlock_button': 'unlock',
    'zero_axs_wdg.grbl_homing_button': 'home',
    'jog_step_entry': 'jog', 'jog_fr_entry': 'jog', 'jog_presets_wdg': 'jog',
    'jog_a_step_entry': 'jog', 'jog_a_fr_entry': 'jog', 'jog_a_presets_wdg': 'jog',
    'jog_wdg.jog_a_plus_button': 'jog', 'jog_wdg.jog_a_minus_button': 'jog',
    'zero_axs_wdg.grbl_zeroa_button': 'zero',
    'jog_wdg.jog_up_left_button': 'jog', 'jog_wdg.jog_up_right_button': 'jog',
    'jog_wdg.jog_down_left_button': 'jog', 'jog_wdg.jog_down_right_button': 'jog',
    'zero_axs_wdg.grbl_zerox_button': 'zero', 'zero_axs_wdg.grbl_zeroy_button': 'zero',
    'zero_axs_wdg.grbl_zeroz_button': 'zero', 'zero_axs_wdg.grbl_zero_all_button': 'zero',
    'spindle_button': 'spindle',
    'grbl_command_entry': 'console', 'grbl_send_button': 'console',
    'edge_probe_button': 'probe', 'edge_center_button': 'probe',
    'config_tab': 'config',
}


class _ModalConflict(ValueError):
    """The controller reported incompatible modes for one operation."""


def _live_modal(text):
    """Missing groups stay unknown, but contradictory controller state cannot be approved."""
    text = (text or '').upper()
    reports = re.findall(r'\[GC:([^\[\]]*)\]', text)
    if len(reports) > 1 or text.count('[GC:') != len(reports):
        raise _ModalConflict(_("Expected one modal report."))
    if reports:
        words = reports[0].upper().split()
        # Compare and parse the same numeric codes without rounding fractional HAL modes.
        for index, word in enumerate(words):
            if word[0] not in 'GM':
                continue
            match = re.fullmatch(r'([GM])([0-9]+)(?:\.([0-9]+))?', word)
            if not match:
                raise _ModalConflict(_("Malformed modal word in the controller report."))
            letter, integer, fraction = match.groups()
            fraction = (fraction or '').rstrip('0')
            words[index] = letter + (integer.lstrip('0') or '0') + ('.' + fraction if fraction else '')
        for group in (r'G2[01]', r'G9[01]', r'G9[01]\.1', r'G1[789]', r'G9[345]',
                      r'G[0-3]|G38\.[2345]|G80', r'G5[4-9]|G59\.[123]', r'M[345]',
                      r'M[79]', r'M[89]', r'F.+', r'S.+'):
            if sum(bool(re.fullmatch(group, word)) for word in words) > 1:
                raise _ModalConflict(_("Conflicting modal words in the controller report."))
        text = '[GC:%s]' % ' '.join(words)
    return parse_grbl_modal(text)


def _controller_arc_mode(port, modal):
    """GRBL and grblHAL have only incremental arc centers and `$G` does not report it; the E-Cut adapter does not."""
    return modal['arc_mode'] or (None if isinstance(port, EcutSenderPort) else 'G91.1')


class _StreamEnd(str):
    """How a stream ended, with the operation and the result of that job: a late end must not touch a newer job."""
    def __new__(cls, how, op, result):
        end = super().__new__(cls, how)
        end.op, end.result = op, result
        return end


def _qt_deleted(obj):
    """:return: True if obj is a Qt object that Qt has deleted (False for None and for other objects)."""
    if obj is None:
        return False
    try:
        return sip.isdeleted(obj)
    except TypeError:  # not a Qt object
        return False


class GrblStartDialog(QtWidgets.QDialog):
    """Choose a 1-based line in the prepared console program."""

    def __init__(self, line_count, parent=None):
        super().__init__(parent)
        self.setWindowTitle(_("Start job"))
        layout = QtWidgets.QVBoxLayout(self)
        self.start_radio = RadioSet([
            {'label': _("Beginning"), 'value': 'beginning'},
            {'label': _("Line"), 'value': 'line'}])
        self.start_radio.setToolTip(_(
            "Select from where the job starts:\n"
            "- Beginning: start from the first line\n"
            "- Line: start from a custom line"))
        layout.addWidget(self.start_radio)
        self.line_entry = FCSpinner()
        self.line_entry.set_range(1, line_count)
        self.line_entry.set_value(1)
        self.line_entry.installEventFilter(NoWheelValue(self))
        self.line_entry.setToolTip(_("Line number in the G-code program."))
        layout.addWidget(self.line_entry)
        self.start_radio.activated_custom.connect(
            lambda value: self.line_entry.setVisible(value == 'line'))
        self.start_radio.set_value('beginning')
        self.line_entry.hide()
        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class _StartRequest:
    """1 levelled Start: the live frame result is valid only for this request."""

    def __init__(self, seq, al_ctx, target_obj, map_frame, map_imported, safety_generation, check_mode):
        self.seq = seq                          # value of GrblClient._start_seq at the request
        self.al_ctx = al_ctx                    # _al_capture_context(): map generation, target, units
        self.target_obj = target_obj
        self.map_frame = map_frame              # _al_map_frame at the request
        self.map_imported = map_imported
        self.safety_generation = safety_generation
        self.check_mode = check_mode
        self.start_line = None
        self.confirmed_tlo = None


class EcutBoardError(Exception):
    """The E-Cut board check failed (no board, no hidapi): the text is shown to the user as it is."""


class ToolGCodeSender(CNCjob, AppTool):
    CONTINUOUS_JOG_LEASE_S = 0.15   # the native jog ends when the GUI does not renew it within this time
    grbl_port_closed_sig = QtCore.pyqtSignal()
    # the hash of the correction that the height map was probed under (None: no correction)
    _al_map_calibration = None
    # the host tool change pause (T1) and the wait at the single block gate (F8): rows of ACTION_RULES
    _tool_pause = None
    _console_tool_op = None     # the operation of a console M6 that waits for the operator (grblHAL)
    _job_start = None          # the JobStart of the running job (policy 'pause'): kept for every pause of the job
    _m6_policy = 'native'      # the policy of the running job: 'native', 'send', 'skip' or 'pause'
    _step_waiting = False
    _edited_program = None  # {'text', 'target', 'base'}: the program applied on the program page (see _job_text)
    _step_gate = None      # the StepGate of single block (created by the checkbox slot)
    macro_page = None       # the user buttons page of the dock (SenderMacros.MacroPage)
    # the active WCS as the controller reported it ('G54'..'G59', None: not read) and the last work position
    # shown (display units) for the typed work position
    _active_wcs = None
    _last_work = None
    _position_generation = 0
    _edge_result = None     # the last complete edge or centre probe result, for "Set zero from result"
    _gc_inches = False      # the controller's modal units were G20 at the last $G
    _homed_this_session = False     # a home cycle finished since the connect
    _ecut_tuning_pending = False    # the E-Cut must still take the planner values of Preferences
    _ecut_machine_port = None       # the port of the last physical E-Cut connection
    _ecut_prefs_serial = 0          # changes of the E-Cut machine settings in Preferences
    _ecut_board_serial = 0          # the last of these changes that the connected board has
    # The state of the plugin before __init__() sets it: Qt calls event() and eventFilter() while it builds the
    # widget. A dict or a list is made in __init__(), never here.
    ui = None                       # the UI is built at the first run
    units = ''                      # the base classes set it
    _session = None                 # the settings of this session, see __init__()
    _plugin_active = False
    _kept_across_reset = False      # a new project deleted the widgets: run() builds the UI again
    _al_core_signals_connected = False
    _busy_poll_pending = False
    _hiding_console = False         # the plugin hides the dock, not the user
    _console_dock_hooked = False
    _overlay_tab_hooked = False
    _jog_overlay_collapsed = False
    _execution_tabs = None          # the tabs that the running job locks, and their tab bar
    _execution_bar = None
    camera_pane = None
    _view_source = None             # (object, G-code) of the program view
    _preview_generation = 0
    # the timers
    _spindle_edit_timer = None
    _continuous_jog_timer = None
    _ecut_motion_io_timer = None
    _sim_ui_timer = None
    _status_poll_timer = None
    _stream_ui_timer = None
    # the connection
    _physical_connection_selected = False
    _connection_refresh_pending = False
    _connection_backend = None      # the controller of the last connection (None: no connection yet)
    _connect_dialog_open = False
    _connect_handshake = None       # (attempt, answer) of the connect worker
    _grbl_recovery_virtual = False  # the recovery of the client belongs to a virtual machine
    _grbl_physical_recovery = (None, False)     # (recovery, stream dirty) of the physical machine meanwhile
    _ecut_motion_dialog = None
    # the machine: homing, Hold, spindle, pins
    _homing_attempt = None
    _homing_failure = None
    _hold_requested = False
    _hold_requested_time = 0
    _hold_substate = None
    _report_pins = (None, '')       # (port, pins) of the last status report
    _spindle_on = False
    _spindle_unknown = False
    _spindle_edit_dirty = False
    _spindle_requested_rpm = None
    # the jog
    _continuous_jog = None
    _jog_hold_pending = None
    _jog_hold_ready = None
    _cancelled_jog = None     # the jog operation that Hold cancelled
    _native_jog = None
    _native_jog_port = None
    # the job and the simulation
    job_map_generation = None
    _stream_job = None
    _program_paused = False
    _probe_start_op = None
    _edge_probe_op = None
    _tool_recheck_op = None
    _grbl_tool_fence_op = None
    _stopping_simulation = None
    _simulation_stop_requested = False
    # the camera and the tool change
    camera_calibration = None
    _camera_session_id = 0
    _camera_request_id = 0
    _camera_last_z = None
    toolchange = None
    _toolchange_session_id = 0
    _toolchange_request_id = 0
    _toolchange_applied_request = None
    _toolchange_busy = False
    _toolchange_action = None
    _plate_on_board = False         # a removable probe plate is on the board
    # (request, {'frame': ...} or {'error': ...}) from the frame worker; emitted after the port is released
    frame_ready_sig = QtCore.pyqtSignal(object, object)
    save_frame_ready_sig = QtCore.pyqtSignal(object, object)
    al_result_ready_sig = QtCore.pyqtSignal(object)
    build_al_table_sig = QtCore.pyqtSignal()
    show_probing_geo_sig = QtCore.pyqtSignal(bool, bool)
    # (done_lines, total_lines) from the stream worker
    stream_progress_sig = QtCore.pyqtSignal(int, int)
    # a parsed status report (dict) from a worker
    status_report_sig = QtCore.pyqtSignal(object)
    # a request of the web pendant (action, plain args), from the server thread
    # action, args, the generation of the server, the machine session at the receipt
    pendant_request_sig = QtCore.pyqtSignal(str, object, int, object)
    # the web pendant server (None: off) and its state for the server thread, kept under the lock
    _pendant = None
    _pendant_address_used = None
    _pendant_generation = 0     # +1 at each server start and stop: a request of an older server is dropped
    _pendant_data = None
    _pendant_lock = threading.Lock()
    # a port operation (not a monitor operation) was reserved or released, from any thread
    op_changed_sig = QtCore.pyqtSignal()
    homing_failure_sig = QtCore.pyqtSignal(object)
    # the spindle runs (True) or stopped (False): an accepted M3/M4/M5 line, from a worker
    spindle_state_sig = QtCore.pyqtSignal(bool)
    # the reply limit of a line ended while the machine still moves, from a worker
    reply_overdue_sig = QtCore.pyqtSignal()
    # how the stream worker ended: 'finished', 'stopped', 'check_passed', ... (see _on_stream_ended)
    stream_ended_sig = QtCore.pyqtSignal(object)    # the `how` (a str, or a _StreamEnd with its job)
    # the result of a $X from the unlock task: True clears the alarm row (GUI slot)
    unlock_result_sig = QtCore.pyqtSignal(bool, int, object)     # ok, the safety generation and the port at the $X send
    # the capabilities of the controller are known (worker thread): the GUI slot sets the A axis widgets
    capabilities_applied_sig = QtCore.pyqtSignal()
    _simulation = None      # the open simulation dialog
    # the timer of the automatic reconnect, and the state of the lost session
    _reconnect_timer = None
    _reconnect_job = False
    _reconnect_ticking = False
    _reconnect_endpoint = None
    # a text line for the console, from any thread
    console_line_sig = QtCore.pyqtSignal(str)
    preview_ready_sig = QtCore.pyqtSignal(object)
    # the prepared job of a Start (SenderGen._PreparedJob), and the prepared restart of a start from a line
    job_prepared_sig = QtCore.pyqtSignal(object)
    restart_prepared_sig = QtCore.pyqtSignal(object)
    macro_check_sig = QtCore.pyqtSignal(int, object, object)   # request id, profile, _ProfileOutcome of a macro
    _macro_request = 0          # id of the last macro check
    _macro_pending = None       # the macro task that waits for the answer of the user
    probe_finished_sig = QtCore.pyqtSignal(object, object)
    # the rest of a probe request, after a worker read the controller for the machine profile check
    probe_checked_sig = QtCore.pyqtSignal(object)
    # a complete directional-probe result, from a worker
    edge_probe_result_sig = QtCore.pyqtSignal(object)
    simulation_event_sig = QtCore.pyqtSignal(object, str, object)
    ecut_tool_change_sig = QtCore.pyqtSignal(object, int, object)
    ecut_motion_result_sig = QtCore.pyqtSignal(object)
    ecut_connect_result_sig = QtCore.pyqtSignal(object)
    connect_result_sig = QtCore.pyqtSignal(object)
    configuration_result_sig = QtCore.pyqtSignal(object)
    # a fresh status query for a camera capture or observation, from a worker
    camera_capture_sig = QtCore.pyqtSignal(object)
    # the calibrated spindle-equivalent position of a camera-centered point
    camera_observation_sig = QtCore.pyqtSignal(object)
    # a fresh no-motion reference check before a board registration is applied
    camera_reference_sig = QtCore.pyqtSignal(object)
    # the request token of an observation or reference, so the tab can match its answer
    camera_request_sig = QtCore.pyqtSignal(str, int)
    # session, zero/home/reset, camera or calibration changed: a pending registration is old
    camera_context_changed_sig = QtCore.pyqtSignal(str)
    # the answer of a tool-change measurement or apply, from a worker
    toolchange_result_sig = QtCore.pyqtSignal(object)
    work_zero_sent_sig = QtCore.pyqtSignal(object)      # see _on_work_zero_sent()
    # the connect read ended on this port (the IO tab builds its signals), from a worker
    io_discovery_sig = QtCore.pyqtSignal(object)
    # (request, status, text) of an IO tab command, from a worker
    io_result_sig = QtCore.pyqtSignal(object)
    # (port, generation, request) of a Stop whose hold wait ended without a reset byte, from a worker
    brake_ended_sig = QtCore.pyqtSignal(object)
    # a worker sends a home command: see _machine_reference_changed()
    machine_reference_sig = QtCore.pyqtSignal(str)

    # Stop phase: 'braking' (feed hold sent, waiting for it to complete), 'reset_sent' (waiting for the banner)
    # or None. The request counter is raised by each on_grbl_reset() call: a brake task owns the stop only
    # while the counter and the port are still its own.
    _grbl_stop_phase = None
    _grbl_brake_request = 0
    _grbl_brake_holding = 0     # the brake request whose task holds the port (the watchdog of a Stop reads it)

    @property
    def sender_io(self):
        """The controller of the IO tab (made at the first use)."""
        controller = self.__dict__.get('_sender_io')
        if controller is None:
            controller = self.__dict__['_sender_io'] = SenderIOController(self)
        return controller

    @property
    def view3d(self):
        """The 3D view, or None. A closed Plot 3D tab deletes the canvas: then the view is gone too."""
        view = self.__dict__.get('_view3d')
        if view is not None and _qt_deleted(getattr(view.canvas, 'native', None)):
            self.__dict__['_view3d'] = None
            return None
        return view

    @view3d.setter
    def view3d(self, view):
        self.__dict__['_view3d'] = view

    def uninstall(self):
        """
        A new project replaces the plugin: the replaced plugin stops its controller and leaves the machine-stop
        registry and the application-quit signal, which hold it otherwise.
        """
        AppTool.uninstall(self)
        try:
            self.app.app_obj.object_changed.disconnect(self._on_object_source_changed)
        except (TypeError, RuntimeError):
            pass  # never connected
        if self._al_core_signals_connected:
            connections = [(self.app.cleanup, self._on_app_cleanup)]
            collection = self._bound_collection
            if collection is not None:
                connections += [(signal, self._select_available_excellon) for signal in (
                    collection.rowsInserted, collection.rowsRemoved, collection.modelReset)]
            for signal, slot in connections:
                try:
                    signal.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass  # already disconnected
        self._detach_overlay_controls()
        view = self.view3d
        if view is not None:
            view.clear()
            self.view3d = None
        if self._overlay_tab_hooked:
            self._overlay_tab_hooked = False
            try:
                tabs = self.app.ui.plot_tab_area
                tabs.tab_closed_signal.disconnect(self._on_overlay_tab_closed)
                tabs.currentChanged.disconnect(self._on_overlay_tab_changed)
            except (TypeError, RuntimeError):
                pass
        self._clear_dock()
        try:
            self.stop_machine()
        except Exception:
            log.exception('ToolGcodeSender.uninstall() -> the controller did not stop')
        with self.grbl._grbl_op_lock:
            physical = (self._grbl_physical_recovery if self._grbl_recovery_virtual
                        else (self.grbl._grbl_recovery, self.grbl._grbl_stream_dirty))
        # a machine that needs a reset or Home needs it also in the plugin of the new project
        self.app.__dict__['sender_machine_recovery'] = physical
        # a probe plate on the board stays there
        self.app.__dict__['sender_plate_on_board'] = self._plate_on_board
        self._pendant_stop()
        if self._simulation is not None:
            self._close_simulation()
        self._camera_stop_preview()
        for timer in (self._continuous_jog_timer, self._ecut_motion_io_timer, self._sim_ui_timer,
                      self._status_poll_timer, self._stream_ui_timer):
            if timer is not None:
                timer.stop()
        MachineSafety.unregister(self.stop_machine)
        qt_app = QtWidgets.QApplication.instance()
        if qt_app is not None:
            for slot in (self._close_simulation, self._pendant_stop, self._camera_stop_preview):
                try:
                    qt_app.aboutToQuit.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass  # never connected

    def machine_connected(self):
        """True while the controller is connected (idle, or a job runs or is held)."""
        return self.grbl._grbl_port_ready()

    def job_active(self):
        """True while a job or an operation runs, the job waits at a tool change or the controller holds: the
        operator needs Hold, Resume and Stop on screen."""
        situation = self._machine_situation()
        return situation.startswith('stream') or situation in (
            'operation', 'tool_pause', 'held', 'program_pause', 'console_tool')

    def confirm_panel_release(self, reason):
        """
        The panel is about to close or to be replaced ('panel') or the project switches ('project'). A connected
        machine is kept (the preference or the user) or stopped; the user can cancel the action.

        :return: False if the action must not happen
        """
        decision = self.app.decide_machine(reason)
        self.apply_machine_decision(decision)
        return decision != 'cancel'

    def apply_machine_decision(self, decision):
        """
        The answer of App.decide_machine() before the panel hides: 'stop' stops the machine now. 'keep' needs
        nothing: the panel hide never stops a connected machine (on_plugin_cleanup()).
        """
        if decision == 'stop':
            self.stop_machine()

    def stop_machine(self):
        """
        The plugin closes: no reconnect and no E-Cut motion dialog stay, then the client stops the machine and
        closes the port. MachineSafety holds this method: it must be a method of the plugin (a Qt object).
        """
        # the shutdown runs in the finally: a failing step before it must not leave the port open,
        # and its error is not masked (MachineSafety logs a failing stopper and goes on)
        try:
            try:
                try:
                    self._reconnect_stop()
                finally:
                    self.release_held_jog()     # before the shutdown stop bytes
            finally:
                dialog = self._ecut_motion_dialog
                if dialog is not None:
                    self._ecut_motion_dialog = None
                    try:
                        dialog.close()
                    except RuntimeError:
                        pass  # the dialog was already deleted
        finally:
            self.grbl._grbl_shutdown()

    def simulation_open(self):
        """:return: True while a simulation dialog is open: the client sends nothing to the port."""
        return self._simulation is not None

    def detach_for_reset(self):
        """
        A new project keeps this plugin and its connection. Take the panel out of the Plugin tab before the tab is
        deleted (it would delete this widget, and its hide would stop the machine); run() shows it again.
        """
        # a held jog ends with the old panel (no release will reach it), but the kept machine stays connected
        self.release_held_jog()
        self._kept_across_reset = True
        # no status poll and no status delivery to the deleted dock widgets until run() builds the UI again
        self._plugin_active = False
        self._camera_invalidate_requests()      # a late camera result is old, also after the new UI is built
        self._detach_overlay_controls()
        self._clear_dock()
        scroll = self.app.ui.plugin_scroll_area
        if scroll.widget() is self:
            scroll.takeWidget()
            self.hide()

    def _clear_dock(self):
        """The UI of this plugin goes away (new project): hide the dock and remove the widgets of that UI from it,
        so no click reaches a dead tool. The next build_ui() mounts its own."""
        try:
            dock = self.app.ui.grbl_console_dock
            console = dock.widget()
            if isinstance(console, GrblConsole) and console.tool is self:
                self.hide_console()
                console.clear_mounted()
                self.sender_io.detach()
        except RuntimeError:
            pass  # the application already deleted the dock

    def __init__(self, app):
        self.app = app
        # before AppTool.__init__: Qt can call event() while it builds the widget
        self.grbl = GrblClient(self)
        self.levelling = SenderLevelling(self)
        self.decimals = self.app.decimals

        AppTool.__init__(self, app)
        CNCjob.__init__(
            self,
            steps_per_circle=app_option(self.app, 'cncjob_steps_per_circle'),
            app=app
        )
        # what the replaced plugin of the last project knew of the machine (see uninstall())
        self.grbl._grbl_recovery, self.grbl._grbl_stream_dirty = self.app.__dict__.pop(
            'sender_machine_recovery', (None, False))
        self._plate_on_board = self.app.__dict__.pop('sender_plate_on_board', False)
        # the settings that the plugin widgets changed, by option key. They are never saved; the app keeps the dict,
        # so the plugin of the next project has them too. Read with session_option()
        self._session = self.app.__dict__.setdefault('sender_session', {})
        # Preferences changed a connection value while a connection was open: show it when the connection ends
        self._connection_refresh_pending = False

        # the stream job: the lines that the sender streams, and the height-map
        # generation that they were levelled with (None: not levelled)
        self.job_lines = []
        self.job_map_generation = None
        self.job_target_name = None
        # the line number in the G-code text of each line of job_lines (for the messages)
        self.job_line_numbers = []
        self.view3d = None
        self._preview_generation = 0
        self._probe_start_op = None
        self._plugin_active = False
        self._kept_across_reset = False
        self._bound_collection = None
        # what the stream worker tells the GUI thread with stream_ended_sig: {'done', 'last_text', 'errors'}
        self._stream_result = {}
        self._simulation = None
        # drill-referenced camera calibration: stored values, per-session verification and
        # the fresh machine position of the last camera capture
        self.camera_calibration = CameraCalibration.from_options(self.app.options)
        self._camera_session_id = 0
        self._camera_last_z = None
        # the token of the newest camera status request; an older worker answer is stale
        self._camera_request_id = 0

        # calibrated manual tool change: a session-only fixed reference and 1 measurement
        self.toolchange = ToolChangeMeasurement()
        self._toolchange_session_id = 0
        self._toolchange_request_id = 0
        self._toolchange_busy = False
        self._toolchange_action = None

        # the UI and its camera (Qt Multimedia) are built at the first run of the plugin: a headless run or a
        # session that never opens the Sender does not load the camera stack (issue #82)
        self.ui = None
        self.pluginName = GcodeSenderUI.pluginName
        self._continuous_jog = None
        self._key_holds = {}        # the held jog keys: {direction: KeyHold}
        self._sender_keys_down = {}     # the held Sender keys: {physical key: action} (SenderKeys)
        self._continuous_jog_click_button = None
        self._continuous_jog_timer = QtCore.QTimer(self)
        self._continuous_jog_timer.setInterval(50)
        self._continuous_jog_timer.timeout.connect(self._refresh_continuous_jog)
        self._spindle_edit_timer = QtCore.QTimer(self)
        self._spindle_edit_timer.setSingleShot(True)
        self._spindle_edit_timer.timeout.connect(self.on_spindle_rpm_edited)
        self._ecut_motion_dialog = None
        self._ecut_motion_port = None
        self._ecut_motion_revision = None
        self._ecut_motion_loading = False
        self._ecut_motion_io_timer = QtCore.QTimer(self)
        self._ecut_motion_io_timer.setInterval(100)
        self._ecut_motion_io_timer.timeout.connect(self._refresh_ecut_motion_io)

        self._al_core_signals_connected = False
        self.connect_signals_at_init()
        self.simulation_event_sig.connect(self._on_simulation_event)
        self._sim_ui_timer = QtCore.QTimer(self)
        self._sim_ui_timer.setInterval(100)
        self._sim_ui_timer.timeout.connect(self._update_sim_button)
        self._sim_ui_timer.start()
        # an idle controller: its status keeps the Spindle button and the position up to date
        self._status_poll_timer = QtCore.QTimer(self)
        self._status_poll_timer.setInterval(1000)
        self._status_poll_timer.timeout.connect(self._poll_idle_status)
        self._status_poll_timer.start()
        # the stream worker only stores the progress and the console lines; this timer shows them
        self._console_pending = collections.deque(maxlen=5000)
        self._progress_latest = None
        self._progress_acked = None
        self._progress_shown = None
        self._stream_ui_timer = QtCore.QTimer(self)
        self._stream_ui_timer.setInterval(100)
        self._stream_ui_timer.timeout.connect(self._flush_stream_ui)

    def install(self, icon=None, separator=None, **kwargs):
        AppTool.install(self, icon, separator, shortcut='', **kwargs)

    def run(self, toggle=True, cncjob=None):
        if self.app.plugin_tab_locked is True or self.app.headless is True:
            return

        self.app.defaults.report_usage("ToolGcodeSender()")

        if self.app.ui.splitter.sizes()[0] == 0:
            self.app.ui.splitter.setSizes([1, 1])

        notebook = self.app.ui.notebook
        found_idx = next((idx for idx in range(notebook.count())
                          if notebook.widget(idx).objectName() == 'plugin_tab'), -1)
        try:
            if found_idx < 0:
                notebook.addTab(self.app.ui.plugin_tab, _("Plugin"))
        except RuntimeError:
            self.app.ui.plugin_tab = QtWidgets.QWidget()
            self.app.ui.plugin_tab.setObjectName("plugin_tab")
            self.app.ui.plugin_tab_layout = QtWidgets.QVBoxLayout(self.app.ui.plugin_tab)
            self.app.ui.plugin_tab_layout.setContentsMargins(2, 2, 2, 2)
            self.app.ui.plugin_scroll_area = VerticalScrollArea()
            self.app.ui.plugin_tab_layout.addWidget(self.app.ui.plugin_scroll_area)
            notebook.addTab(self.app.ui.plugin_tab, _("Plugin"))

        if toggle and found_idx >= 0:
            try:
                if self.app.ui.plugin_scroll_area.widget().objectName() == self.pluginName:
                    # if the Tool Tab is not focused, focus on it
                    if not self.app.ui.notebook.currentWidget() is self.app.ui.plugin_tab:
                        # focus on Tool Tab
                        self.app.ui.notebook.setCurrentWidget(self.app.ui.plugin_tab)
                    else:
                        # else remove the Tool Tab
                        if not self.confirm_panel_release('panel'):
                            return
                        self.app.ui.notebook.setCurrentWidget(self.app.ui.properties_tab)
                        self.app.ui.notebook.removeTab(found_idx)
                        self.on_plugin_cleanup()

                        # if there are no objects loaded in the app then hide the Notebook widget
                        if not self.app.collection.get_list():
                            self.app.ui.splitter.setSizes([0, 1])
                        return
            except AttributeError:
                pass
        if self.ui is not None and not self._kept_across_reset and self.job_active():
            # a new UI would drop the program of the running job and a later tool change pause: show the panel only
            if self.app.ui.plugin_scroll_area.widget() is not self:
                super().run()       # another panel took the Plugin tab
                if self.app.ui.plugin_scroll_area.widget() is not self:
                    return
                self._plugin_active = True
                self._sync_console_filter()
                notebook.setTabText(notebook.indexOf(self.app.ui.plugin_tab), self.pluginName)
                self._schedule_3d_preview()
            if cncjob is not None and cncjob is not self._target():
                self.app.inform.emit('[WARNING_NOTCL] %s' % _("A job is running. Open another object after it ends."))
            self.app.ui.notebook.setCurrentWidget(self.app.ui.plugin_tab)
            self.show_console_if_wanted()
            return
        self._kept_across_reset = False
        self._plugin_active = True
        self._sync_console_filter()
        super().run()
        self.set_tool_ui()
        supported = self._is_supported_target(cncjob)
        if supported:
            self.ui.object_combo.set_value(cncjob.obj_options['name'])
            self.set_session_option('tools_grbl_console_visible', True)
        self.show_console_if_wanted()
        if supported:
            self._console().show_page('program')
        self._schedule_3d_preview()

        notebook.setTabText(notebook.indexOf(self.app.ui.plugin_tab), self.pluginName)
        self._fit_notebook_width()
        # the layout is polished when the panel is first shown: fit again once the event loop settled
        QtCore.QTimer.singleShot(0, self._fit_notebook_width)

    MAX_PANEL_WIDTH = 720

    def _fit_notebook_width(self):
        """Open the notebook wide enough for the widgets of the panel (the splitter keeps its width only when it is
        already wide enough; never wider than MAX_PANEL_WIDTH or the half of the window)."""
        try:
            ui = self.app.ui
            content = ui.plugin_scroll_area.widget()
            if content is None:
                return
            sizes = ui.splitter.sizes()
            total = int(sum(sizes))
            if len(sizes) != 2 or total <= 0:
                return
            scrollbar = int(ui.plugin_scroll_area.verticalScrollBar().sizeHint().width())
            hint = max(int(content.sizeHint().width()), int(content.minimumSizeHint().width()))
        except RuntimeError:
            return  # the Qt widgets were deleted (the tool was closed before the timer fired)
        # + the margins of the plugin tab and the notebook frame
        wanted = hint + scrollbar + 16
        wanted = min(wanted, self.MAX_PANEL_WIDTH, total // 2)
        if sizes[0] < wanted:
            ui.splitter.setSizes([wanted, total - wanted])

    # the `$$` values of the controller ({110: v, 111: v}), the cumulative line durations of the job (s), the
    # feed override of the last status report (%) and the clock of the stream
    _grbl_settings = None
    _grbl_planner_blocks = None     # the planner size that the controller reported in [OPT:...]
    # the lines that the controller acknowledged, where that is not the progress (GRBL and grblHAL jobs), else None
    _progress_acked = None
    _hold_spindle_stopped = False   # the spindle was stopped with 0x9E in the present feed hold
    job_cumulative = None
    _feed_override_pct = 100
    _rapid_override_pct = 100
    _stream_clock = None

    def set_project_collection(self, old_collection, collection):
        if old_collection is collection:
            return
        super().set_project_collection(old_collection, collection)
        self._bound_collection = collection
        for old_signal, signal in ((old_collection.rowsInserted, collection.rowsInserted),
                                   (old_collection.rowsRemoved, collection.rowsRemoved),
                                   (old_collection.modelReset, collection.modelReset)):
            old_signal.disconnect(self._select_available_excellon)
            signal.connect(self._select_available_excellon)
        self._select_available_excellon()

    def connect_signals_at_init(self):
        # the signals of the tool and of the app live as long as the tool;
        # set_tool_ui() calls this method again for each new LevelUI, so
        # connect them only 1 time
        # (not the selection signal: the close of the plugin tab disconnects it)
        self.connect_selection_signal()
        if not self._al_core_signals_connected:
            self._al_core_signals_connected = True
            self.grbl_port_closed_sig.connect(self._on_grbl_port_closed)
            self.machine_reference_sig.connect(self._machine_reference_changed)
            self.ecut_tool_change_sig.connect(self._on_ecut_tool_change)
            self.ecut_motion_result_sig.connect(self._on_ecut_motion_result)
            self.ecut_connect_result_sig.connect(self._on_ecut_connect_result)
            self.connect_result_sig.connect(self._on_connect_result)
            self.configuration_result_sig.connect(self._on_configuration_result)
            self.al_result_ready_sig.connect(self.levelling._on_al_result_ready)
            self.build_al_table_sig.connect(self.levelling.build_al_table)
            self.show_probing_geo_sig.connect(self.levelling._on_show_probing_geo_sig)
            self.stream_progress_sig.connect(self._on_stream_progress)
            self.status_report_sig.connect(self._on_status_report)
            self.pendant_request_sig.connect(self._on_pendant_request)
            self.op_changed_sig.connect(self._apply_machine_state)
            self.op_changed_sig.connect(self._schedule_busy_poll)
            self.homing_failure_sig.connect(self._on_homing_failure)
            self.unlock_result_sig.connect(self._on_unlock_result)
            self.capabilities_applied_sig.connect(self._on_capabilities_applied)
            self.io_discovery_sig.connect(lambda port: self.sender_io.discover(port))
            self.io_result_sig.connect(lambda result: self.sender_io.on_result(result))
            self.camera_capture_sig.connect(self._on_camera_capture)
            self.toolchange_result_sig.connect(self._on_toolchange_result)
            self.work_zero_sent_sig.connect(self._on_work_zero_sent)
            self.spindle_state_sig.connect(self._on_spindle_state)
            self.reply_overdue_sig.connect(self._on_reply_overdue)
            self.stream_ended_sig.connect(self._on_stream_ended)
            self.brake_ended_sig.connect(self._on_brake_ended)
            self.frame_ready_sig.connect(self._on_frame_ready)
            self.save_frame_ready_sig.connect(self._on_save_frame_ready)
            self.console_line_sig.connect(lambda line: self._console().append(line))
            self.preview_ready_sig.connect(self._on_preview_ready)
            self.job_prepared_sig.connect(self._on_job_prepared)
            self.restart_prepared_sig.connect(self._on_restart_prepared)
            self.macro_check_sig.connect(self._on_macro_check)
            self.probe_finished_sig.connect(self._on_probe_finished)
            self.probe_checked_sig.connect(self._on_probe_checked)
            self.edge_probe_result_sig.connect(self._on_edge_probe_result)
            self._bound_collection = self.app.collection
            self.app.collection.rowsInserted.connect(self._select_available_excellon)
            self.app.collection.rowsRemoved.connect(self._select_available_excellon)
            self.app.collection.modelReset.connect(self._select_available_excellon)
            # a transform writes new G-code: the program view and the 3D preview follow
            self.app.app_obj.object_changed.connect(self._on_object_source_changed)
            # Cleanup on Graceful exit (CTRL+ALT+X combo key)
            self.app.cleanup.connect(self._on_app_cleanup)
            # the application closes or crashes: stop the motion, the spindle and the outputs, then close the port
            MachineSafety.register(self.stop_machine)
            # a new project calls uninstall(): the replaced plugin stops its controller and leaves the registry
            qt_app = QtWidgets.QApplication.instance()
            if qt_app is not None:
                MachineSafety.connect_quit(qt_app)
                qt_app.aboutToQuit.connect(self._close_simulation)
                qt_app.aboutToQuit.connect(self._pendant_stop)
                qt_app.aboutToQuit.connect(self._camera_stop_preview)
        if self.ui is None:
            return
        self.ui.level.toggled.connect(self.levelling.on_level_changed)
        self._select_available_excellon()

        self.ui.avoid_exc_holes_cb.toggled.connect(self.levelling.on_avoid_exc_holes)
        self.ui.avoid_exc_combo.currentIndexChanged.connect(self._update_3d_excellon)

        self.ui.al_mode_radio.activated_custom.connect(self.levelling.on_mode_radio)
        self.ui.al_method_radio.activated_custom.connect(self.levelling.on_method_radio)
        self.ui.precision_probe_cb.toggled.connect(self.on_precision_probe_changed)
        self.ui.precision_feed_entry.valueChanged.connect(self.on_precision_probe_changed)
        self.ui.precision_retract_entry.valueChanged.connect(self.on_precision_probe_changed)
        self.ui.plot_probing_pts_cb.toggled.connect(self.levelling.show_probing_geo)
        self.ui.plot_height_map_cb.toggled.connect(self._update_3d_height_map)
        # GRBL
        self.ui.com_search_button.clicked.connect(self.on_grbl_search_ports)
        self.ui.add_bd_action.triggered.connect(lambda _checked=False: self.on_grbl_add_baudrate())
        self.ui.del_bd_action.triggered.connect(lambda _checked=False: self.on_grbl_delete_baudrate_grbl())
        self.ui.baudrates_list_combo.currentTextChanged.connect(self.on_baudrate_changed)
        self.ui.controller_reset_button.clicked.connect(lambda: self.on_grbl_reset())
        self.ui.recovery_button.clicked.connect(lambda: self.on_grbl_reset())
        self.ui.com_connect_button.clicked.connect(self.on_grbl_connect)
        # first: the lists of a UI that was built in a virtual mode are empty; fill them before they are saved
        self.ui.controller_combo.currentIndexChanged.connect(self._on_controller_picked)
        self.ui.controller_combo.currentIndexChanged.connect(self._save_connection_settings)
        self.ui.connection_combo.currentIndexChanged.connect(self._save_connection_settings)
        self.ui.com_list_combo.currentIndexChanged.connect(self._save_connection_settings)
        self.ui.network_host_entry.editingFinished.connect(self._save_connection_settings)
        self.ui.network_port_entry.valueChanged.connect(self._save_connection_settings)
        for widget in (self.ui.spindle_rpm_entry, self.ui.edge_probe_distance_entry, self.ui.edge_probe_feed_entry,
                       self.ui.edge_probe_pulloff_entry, self.ui.edge_probe_travelz_entry):
            widget.valueChanged.connect(self._save_run_settings)
        self.ui.spindle_rpm_entry.editingFinished.connect(self.on_spindle_rpm_edited)
        self.ui.spindle_rpm_entry.valueChanged.connect(self._spindle_rpm_changed)
        self.ui.spindle_rpm_entry.lineEdit().textEdited.connect(self._spindle_rpm_text_edited)
        self.ui.grbl_send_button.clicked.connect(self.on_grbl_send_command)
        for widget in (self.ui.optional_stop_cb, self.ui.block_delete_cb, self.ui.autolevel_cb):
            widget.stateChanged.connect(self._job_preview_options_changed)
        for widget in (self.ui.optional_stop_cb, self.ui.block_delete_cb, self.ui.autolevel_cb,
                       self.ui.check_mode_cb):       # Single block works line by line: a change of it is no old Start
            widget.stateChanged.connect(self._on_start_option_toggled)
        self.ui.grbl_command_entry.returnPressed.connect(self.on_grbl_send_command)
        # a copy: the options share the list of the factory defaults until the first command
        history = [str(command) for command in (self.app.options.get("tools_grbl_console_history") or [])]
        # None first: the options drop a value equal to the stored one, and then 'history' is not the stored list
        self.app.options["tools_grbl_console_history"] = None
        self.app.options["tools_grbl_console_history"] = history
        self._command_history = CommandHistory(self.ui.grbl_command_entry, history)
        # the same: the options keep their own list of the user buttons
        self.app.options["tools_grbl_user_buttons"] = [
            dict(button) for button in (self.app.options.get("tools_grbl_user_buttons") or [])]
        self.ui.ecut_motion_button.clicked.connect(self.on_ecut_motion_settings)

        # Jog
        for button, direction in ((self.ui.jog_wdg.jog_up_button, 'yplus'),
                                  (self.ui.jog_wdg.jog_down_button, 'yminus'),
                                  (self.ui.jog_wdg.jog_right_button, 'xplus'),
                                  (self.ui.jog_wdg.jog_left_button, 'xminus'),
                                  (self.ui.jog_wdg.jog_z_up_button, 'zplus'),
                                  (self.ui.jog_wdg.jog_z_down_button, 'zminus'),
                                  (self.ui.jog_wdg.jog_a_plus_button, 'aplus'),
                                  (self.ui.jog_wdg.jog_a_minus_button, 'aminus')):
            button.pressed.connect(lambda button=button, direction=direction:
                                   self._on_jog_pressed(button, direction))
            button.released.connect(self._stop_continuous_jog)
            button.clicked.connect(lambda checked=False, button=button, direction=direction:
                                   self._on_jog_clicked(button, direction))
        self.ui.continuous_jog_cb.toggled.connect(
            lambda checked: None if checked else self._stop_continuous_jog())
        self.ui.jog_wdg.jog_origin_button.clicked.connect(lambda: self.on_grbl_jog(direction='origin'))
        for button, direction in ((self.ui.jog_wdg.jog_up_left_button, 'xminus_yplus'),
                                  (self.ui.jog_wdg.jog_up_right_button, 'xplus_yplus'),
                                  (self.ui.jog_wdg.jog_down_left_button, 'xminus_yminus'),
                                  (self.ui.jog_wdg.jog_down_right_button, 'xplus_yminus')):
            button.clicked.connect(lambda checked=False, direction=direction: self.on_grbl_jog(direction=direction))
        for index, button in enumerate(self.ui.jog_preset_buttons):
            button.clicked.connect(lambda checked=False, index=index: self.set_jog_preset(index))
        for index, button in enumerate(self.ui.jog_a_preset_buttons):
            button.clicked.connect(lambda checked=False, index=index: self.set_jog_a_preset(index))

        # Zero
        self.ui.zero_axs_wdg.grbl_zerox_button.clicked.connect(lambda: self.on_grbl_zero(axis='x'))
        self.ui.zero_axs_wdg.grbl_zeroy_button.clicked.connect(lambda: self.on_grbl_zero(axis='y'))
        self.ui.zero_axs_wdg.grbl_zeroz_button.clicked.connect(lambda: self.on_grbl_zero(axis='z'))
        self.ui.zero_axs_wdg.grbl_zeroa_button.clicked.connect(lambda: self.on_grbl_zero(axis='a'))
        self.ui.zero_axs_wdg.grbl_zero_all_button.clicked.connect(lambda: self.on_grbl_zero(axis='all'))
        self.ui.zero_axs_wdg.grbl_homing_button.clicked.connect(self.on_grbl_homing)
        for axis, button in self.ui.axis_home_buttons.items():
            button.clicked.connect(lambda checked=False, letter=axis: self._start_homing(letter))
        self.ui.status_strip.wcs_label.clicked.connect(self._on_wcs_label_clicked)
        self.ui.status_strip.dro.dro_clicked.connect(self.on_dro_clicked)
        self.ui.home_status_button.clicked.connect(self._show_homing_popup)

        # Sender
        self.ui.grbl_report_button.clicked.connect(self.on_grbl_report)
        self.ui.grbl_get_param_button.clicked.connect(self._on_get_parameter_clicked)
        self.ui.grbl_parameter_entry.returnPressed.connect(self._on_get_parameter_clicked)
        self.ui.import_heights_button.clicked.connect(self.levelling.on_import_height_map)
        self.ui.grbl_get_heightmap_button.clicked.connect(self.on_grbl_autolevel)
        self.ui.stop_probing_button.clicked.connect(self.on_stream_stop)
        self.ui.grbl_save_height_map_button.clicked.connect(self.levelling.on_grbl_heightmap_save)
        self.ui.edge_probe_button.clicked.connect(self.on_grbl_edge_probe)
        self.ui.edge_center_button.clicked.connect(self.on_grbl_center_probe)
        self.ui.edge_set_zero_button.clicked.connect(self.on_edge_set_zero)

        # Reset Tool
        self.ui.reset_button.clicked.connect(self.on_reset_tool)

        # Camera calibration
        camera_ui = self.ui.camera_widget
        camera_ui.capture_spindle_sig.connect(self.on_camera_capture_spindle)
        camera_ui.capture_camera_sig.connect(self.on_camera_capture_camera)
        camera_ui.verify_sig.connect(self.on_camera_verify)
        camera_ui.clear_sig.connect(self.on_camera_clear)
        camera_ui.device_changed_sig.connect(self._camera_settings_changed)
        camera_ui.orientation_changed_sig.connect(self._camera_settings_changed)
        camera_ui.tolerance_changed_sig.connect(self._camera_tolerances_changed)
        camera_ui.preview_available_sig.connect(self._camera_preview_available)

        registration_ui = self.ui.registration_widget
        registration_ui.capture_sig.connect(self.request_camera_observation)
        registration_ui.validate_sig.connect(self.request_camera_reference)
        registration_ui.stop_sig.connect(self.on_grbl_stop)
        self.camera_observation_sig.connect(registration_ui.on_camera_observation)
        self.camera_reference_sig.connect(registration_ui.on_camera_reference)
        self.camera_request_sig.connect(registration_ui.on_camera_request)
        self.camera_context_changed_sig.connect(registration_ui.on_context_changed)

        toolchange_ui = self.ui.toolchange_widget
        toolchange_ui.calibrate_sig.connect(self.on_toolchange_calibrate)
        toolchange_ui.measure_sig.connect(self.on_toolchange_measure)
        toolchange_ui.apply_sig.connect(self.on_toolchange_apply)
        toolchange_ui.acknowledge_sig.connect(self.on_toolchange_acknowledge)
        toolchange_ui.clear_sig.connect(self.on_toolchange_clear)
        toolchange_ui.stop_sig.connect(self.on_grbl_stop)

        self.ui.console_cb.toggled.connect(self.on_console_toggled)
        self.ui.fit_view_cb.toggled.connect(self.on_fit_view_toggled)
        self.ui.check_mode_cb.toggled.connect(self._show_check_mode)
        self._show_check_mode()
        if self._step_gate is not None:
            self.ui.single_block_cb.setChecked(self._step_gate.enabled)
        self.ui.single_block_cb.toggled.connect(self._on_single_block)
        self._on_single_block(self.ui.single_block_cb.isChecked())
        self.ui.step_button.clicked.connect(self.on_next_block)
        self.ui.start_button.clicked.connect(self._on_start_stop_button)
        self.ui.hold_button.clicked.connect(self._on_hold_resume_button)
        self.ui.pendant_cb.toggled.connect(self._on_pendant_toggled)
        self.ui.pendant_copy_button.clicked.connect(self._on_pendant_copy)
        self.ui.pendant_replace_button.clicked.connect(self._on_pendant_replace)
        self.ui.pendant_permission_timer.timeout.connect(self._pendant_tick)
        if self._pendant is None and self.session_option('tools_grbl_pendant_enabled'):
            self._pendant_start()
        self._pendant_show()
        self.ui.estop_button.clicked.connect(self.on_emergency_stop)
        self.ui.spindle_button.clicked.connect(self.on_spindle_button)
        self.ui.unlock_button.clicked.connect(self.on_unlock)
        self.ui.sim_button.clicked.connect(self.on_simulation)
        self.ui.save_levelled_button.clicked.connect(self.on_save_levelled_gcode)
        self.ui.view3d_button.clicked.connect(self.on_show_3d)
        for (name, text), (btn, byte) in self.ui.ov_buttons.items():
            btn.clicked.connect(lambda checked=False, b=byte: self.on_grbl_override(b))

    def _on_app_cleanup(self):
        """
        app.cleanup (Ctrl+Alt+X, "Abort current task") aborts CAM work. A connected machine goes on with its
        job, and the Sender keeps the program, the height map and the tool pause.
        """
        if self.machine_connected():
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The G-code Sender stays connected to the machine. Use Stop to stop the machine."))
            return
        self.on_reset_tool()
        self.grbl._grbl_disconnect()

    def on_object_deleted(self, obj):
        if not self.job_active():       # the job goes on: a tool change Resume needs its height map
            self.levelling.on_object_deleted(obj)

    def on_all_objects_deleted(self):
        if self.ui is None or not self.job_active():
            self.levelling.on_all_objects_deleted()

    def on_object_selection_changed(self, current, previous):
        self.levelling.on_object_selection_changed(current, previous)

    def on_reset_tool(self):
        if self.ui is None:
            return  # never run: there is nothing to reset, and a reset must not build the UI
        if self.grbl._grbl_op is not None:
            return  # a running operation owns the widgets: app.cleanup does not rebuild them
        self._probe_start_op = None
        self.levelling._clear_probe_data()
        self.set_tool_ui()

    def set_tool_ui(self):
        spindle_timer = self._spindle_edit_timer
        if spindle_timer is not None:
            spindle_timer.stop()
        self._spindle_requested_rpm = None
        if self._toolchange_busy:
            self._hold_now()
        self._toolchange_new_session('ui')
        self._stop_continuous_jog()
        self._camera_stop_preview()
        # closing or resetting the tool while adding manual points must give
        # the canvas events back to the app
        if self._simulation is not None:
            self._simulation.close()
        self._preview_generation += 1
        self.levelling._release_manual_mouse_events()
        if self.ui is not None:
            try:
                self.ui.registration_widget.shutdown()
            except (AttributeError, RuntimeError):
                pass

        self.units = self.app.app_units.upper()
        self.levelling.al_heights_valid = bool(self.levelling.al_heights_valid) and \
            self.levelling._height_map_is_complete()
        # the check mode and the levelling request stay for the session; the first UI starts unchecked
        check_mode = autolevel = False
        if self.ui is not None:
            try:
                check_mode = self.ui.check_mode_cb.isChecked()
                autolevel = self.ui.autolevel_cb.isChecked()
            except RuntimeError:
                pass    # the old widgets are already deleted
        self.clear_ui(self.layout)
        self.build_ui()

        mode_blocked = self.ui.al_mode_radio.blockSignals(True)
        method_blocked = self.ui.al_method_radio.blockSignals(True)
        try:
            self._populate_tool_ui()
        finally:
            self.ui.al_method_radio.blockSignals(method_blocked)
            self.ui.al_mode_radio.blockSignals(mode_blocked)
        self.ui.check_mode_cb.setChecked(check_mode)
        self.ui.autolevel_cb.setChecked(autolevel)
        self.ui.al_frame.setVisible(autolevel)
        self._toolchange_settings_changed()
        if self.view3d is not None:
            self._schedule_3d_preview()

    def build_ui(self):
        """Make a new GcodeSenderUI (with its dock parts) and connect its signals."""
        self._detach_overlay_controls()
        old_ui = self.ui
        if old_ui is not None:
            for widget in (old_ui.operate_header, old_ui.estop_button, old_ui.progress_row,
                           old_ui.ctrl_grbl_frame):
                if isinstance(widget, QtWidgets.QWidget) and not _qt_deleted(widget):
                    widget.hide()
                    widget.deleteLater()
        self.ui = GcodeSenderUI(layout=self.layout, app=self.app)
        self.ui.operate_header.setParent(self)
        self.ui.operate_header.hide()
        self.ui.progress_row.setParent(self)
        self.ui.progress_row.hide()
        self.ui.ctrl_grbl_frame.setParent(self)     # the jog pad: shown only as the Plot 3D jog section
        self.ui.ctrl_grbl_frame.hide()
        self.ui.estop_button =QtWidgets.QPushButton(_('E-Stop'), self)
        self.ui.estop_button.hide()
        self.ui.estop_button.setFixedHeight(42)
        self.ui.estop_button.setSizePolicy(QtWidgets.QSizePolicy.Policy.Preferred, QtWidgets.QSizePolicy.Policy.Fixed)
        self.ui.estop_button.setStyleSheet(
            'QPushButton {background-color: #800020; color: white; font-size: 16px; font-weight: bold; '
            'border-radius: 6px; text-align: center; padding: 0px 16px; margin: 0px;}')
        self.ui.estop_button.setToolTip(_(
            'SOFTWARE emergency-stop request: abort motion, then reset to stop spindle and outputs.\n'
            'Not a replacement for a physical E-stop circuit. Communication failure can prevent hardware response.\n'
            'The E-Stop key does not work while a file dialog of the operating system is open.'))
        # the $$ table fills the free height of the Configuration page
        self.ui.configuration = GrblConfiguration(self)
        self.ui.config_tab_layout.addWidget(self.ui.configuration, 1)
        self._set_estop_enabled(self.grbl._grbl_port_ready())
        self._refresh_spindle_button()
        self.pluginName = self.ui.pluginName
        self.connect_signals_at_init()
        # the camera view moves into a pane beside the plot while the preview runs; the dock keeps the controls
        self.camera_pane = CameraPane(
            self.app, self.ui.camera_view, self.ui.camera_widget.stop_preview)
        self.ui.camera_widget.preview_button.toggled.connect(self._on_camera_preview_toggled)
        self._console()
        self._mount_emergency_stop()
        # the new widgets show the state of the machine, not their defaults
        self._grbl_set_ui_connected(self.grbl._grbl_port_ready())

    def _set_estop_enabled(self, enabled):
        """Set the state of the Plot 3D emergency stop."""
        if not self._kept_across_reset:
            self.ui.estop_button.setEnabled(enabled)

    def _mount_emergency_stop(self):
        ui = self.ui
        if ui is None:
            return      # shown before the first run built the UI
        header = ui.operate_header
        button = ui.estop_button
        canvas = self.app.plotcanvas3d
        if not isinstance(header, QtWidgets.QWidget) or not isinstance(button, QtWidgets.QWidget):
            return
        tabs = self.app.ui.plot_tab_area
        signal = tabs.tab_closed_signal
        if isinstance(signal, QtCore.pyqtBoundSignal) and not self._overlay_tab_hooked:
            signal.connect(self._on_overlay_tab_closed)
            tabs.currentChanged.connect(self._on_overlay_tab_changed)
            self._overlay_tab_hooked = True
        if not isinstance(getattr(canvas, 'native', None), QtWidgets.QWidget):
            return
        plot = self.app.area_3d_tab
        if isinstance(plot, QtWidgets.QWidget) and self._execution_tabs is None:
            plot.confirm_close = self._confirm_3d_close      # _lock_execution_view() keeps and restores it
        canvas.native.installEventFilter(self)
        view = self.view3d
        if view is None or view.canvas is not canvas:
            if view is not None:
                self._detach_overlay_controls()
                view.clear()
            view = self.view3d = SenderView3d(canvas)
            view.dro.dro_clicked.connect(self.on_dro_clicked)
            view.dro.zero_requested.connect(self.on_dro_zero_requested)
            self._apply_a_axis_ui(self.grbl._grbl_connected)
        view.mount_controls(header, button, ui.progress_row, jog=ui.ctrl_grbl_frame,
                            jog_collapsed=self._jog_overlay_collapsed,
                            jog_toggled=self._on_jog_overlay_toggled, jog_stop=self._stop_continuous_jog)

    def _on_jog_overlay_toggled(self, collapsed):
        """The collapsed state of the jog section on Plot 3D: kept for the session (the dock jog block keeps its own
        option, global_grbl_jog_collapsed)."""
        self._jog_overlay_collapsed = bool(collapsed)

    def _jog_pad_visible(self):
        """True while the jog pad can be pressed: its Plot 3D section is shown and expanded."""
        view = self.view3d
        return view is not None and view.jog_pad_visible()

    def _on_overlay_tab_changed(self, _index):
        if self.ui is not None:
            self.ui.homing_popup.hide()
        if self._plugin_active:
            self._mount_emergency_stop()

    def _detach_overlay_controls(self):
        spindle_timer = self._spindle_edit_timer
        if spindle_timer is not None:
            spindle_timer.stop()
        self._spindle_requested_rpm = None
        ui = self.ui
        if ui is not None and isinstance(ui.homing_popup, QtWidgets.QWidget) and not _qt_deleted(ui.homing_popup):
            ui.homing_popup.hide()
        view = self.view3d
        if view is not None:
            view.detach_controls()
        if ui is None:
            return
        for widget in (ui.operate_header, ui.estop_button, ui.progress_row, ui.ctrl_grbl_frame):
            if isinstance(widget, QtWidgets.QWidget) and not _qt_deleted(widget):
                widget.hide()
                widget.setParent(self)

    def _confirm_3d_close(self):
        """The close button of the Plot 3D tab: refused while the panel has the job or the spindle on that tab."""
        if not self._plugin_active or not (self.job_active() or self._spindle_on):
            return True
        self.app.inform.emit('[WARNING_NOTCL] %s' % _(
            "Plot 3D has the Stop and E-Stop buttons. Stop the job and the spindle before you close it."))
        return False

    def _on_overlay_tab_closed(self, name, _index):
        if name != '3D_area_tab':
            return
        view = self.view3d
        self._detach_overlay_controls()
        if view is not None:
            view.clear()
            self.view3d = None

    def showEvent(self, event):
        super().showEvent(event)
        self._mount_emergency_stop()

    def _populate_tool_ui(self):
        # Both radio groups stay blocked, including the initial to_form().

        # try to select in the CNCJob combobox the active object
        try:
            selected_obj = self.app.collection.get_active()
            if selected_obj.kind == 'cncjob':
                current_name = selected_obj.obj_options['name']
                self.ui.object_combo.set_value(current_name)
        except Exception:
            pass

        loaded_obj = self.app.collection.get_by_name(self.ui.object_combo.get_value())
        # kept probe data belongs to its owner object; drop it if the tool opens on another object
        if not self.job_active() and self.levelling._al_target_name is not None and (
                self.ui.object_combo.get_value() != self.levelling._al_target_name or
                loaded_obj is not self.levelling._al_target_obj):
            self.levelling._clear_probe_data()
        if loaded_obj and loaded_obj.kind == 'cncjob':
            name = loaded_obj.obj_options['name']
        else:
            name = ''

        # Shapes container for the Voronoi cells in Autolevelling
        self.levelling._new_probing_shapes(name)

        self.levelling.form_fields.update({
            "tools_al_probe_tip_dia":           self.ui.probe_tip_dia_entry,
            "tools_al_travel_z":                self.ui.ptravelz_entry,
            "tools_al_probe_depth":             self.ui.pdepth_entry,
            "tools_al_probe_fr":                self.ui.feedrate_probe_entry,
            "tools_al_method":                  self.ui.al_method_radio,
            "tools_al_mode":                    self.ui.al_mode_radio,
            "tools_al_avoid_exc_holes_size":    self.ui.avoid_exc_holes_size_entry,
            "tools_al_rows":                    self.ui.al_rows_entry,
            "tools_al_columns":                 self.ui.al_columns_entry,
        })

        # Fill Form fields
        self.to_form()
        self._jog_defaults_to_form()
        self._restore_connection_settings()
        self.on_grbl_search_ports(muted=True)
        self._restore_baudrate()
        self._restore_run_settings()

        self.ui.plot_probing_pts_cb.set_value(
            app_option(self.app, 'tools_al_plot_points')
        )
        self.ui.avoid_exc_holes_cb.set_value(
            app_option(self.app, 'tools_al_avoid_exc_holes')
        )

        self.ui.al_probe_points_table.setRowCount(0)
        self.ui.al_probe_points_table.resizeColumnsToContents()
        self.ui.al_probe_points_table.resizeRowsToContents()
        v_header = self.ui.al_probe_points_table.verticalHeader()
        v_header.hide()
        self.ui.al_probe_points_table.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        h_header = self.ui.al_probe_points_table.horizontalHeader()
        h_header.setMinimumSectionSize(10)
        h_header.setDefaultSectionSize(70)
        h_header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Fixed)
        h_header.resizeSection(0, 20)
        h_header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        h_header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)

        self.ui.al_probe_points_table.setMinimumHeight(self.ui.al_probe_points_table.getHeight())
        self.ui.al_probe_points_table.setMaximumHeight(self.ui.al_probe_points_table.getHeight())

        # Set initial UI
        self.ui.al_rows_entry.setDisabled(True)
        self.ui.al_rows_label.setDisabled(True)
        self.ui.al_columns_entry.setDisabled(True)
        self.ui.al_columns_label.setDisabled(True)
        self.ui.al_method_lbl.setDisabled(True)
        self.ui.al_method_radio.set_value('v')
        self.ui.al_method_radio.setDisabled(True)

        # Show/Hide Advanced Options
        app_mode = app_option(self.app, 'global_app_level')
        self.levelling.change_level(app_mode)

        try:
            self.ui.object_combo.currentIndexChanged.disconnect()
        except (AttributeError, TypeError):
            pass
        self.ui.object_combo.currentIndexChanged.connect(self.on_object_changed)

        self.levelling.build_tool_ui()

        if self._is_supported_target(loaded_obj):
            self.ui.al_frame.setDisabled(False)
            self.levelling._restore_al_radios(loaded_obj)
            self._restore_al_precision(loaded_obj)
        else:
            self.ui.al_frame.setDisabled(True)

        # a retained (probed/imported) height map was preserved above (its
        # validity was already computed at the top of this method); rebuild
        # the table so the kept points show up again
        if self.levelling.al_heights_valid:
            self.levelling.build_al_table()
            # the slot plots only if 'Plot probing points' is checked
            self.levelling._on_show_probing_geo_sig(True, True)

        self.levelling.on_avoid_exc_holes(
            app_option(self.app, 'tools_al_avoid_exc_holes')
        )

        self.ui.fit_view_cb.set_value(bool(self.session_option('tools_gcode_fit_view')))
        self.ui.console_cb.set_value(bool(self.session_option('tools_grbl_console_visible')))
        self.ui.autolevel_cb.set_value(False)
        if self._physical_connection_allowed():
            self.ui.camera_widget.restore(self._session_values(CAMERA_OPTION_KEYS))
        # a rebuilt UI must not keep a verification made under other limits
        self.camera_calibration.tolerances_changed(*self._camera_tolerances())
        self.ui.registration_widget.restore(self._session_values(ALIGNMENT_OPTION_KEYS))
        self._camera_refresh_ui()
        self._grbl_set_ui_connected(self.grbl._grbl_port_ready())
        self._reload_console_program(loaded_obj)

    def on_object_changed(self):
        if self.job_active():
            # the program view, the progress and a tool change pause belong to the running job: keep its object
            combo = self.ui.object_combo
            shown = self._view_source
            if (shown is not None and self._is_supported_target(shown[0]) and self._tool_pause is None and
                    not (self.grbl._grbl_op is not None and self.grbl._grbl_op.name == 'stream')):
                # a probe or a home: the combo keeps the object of the program view, not of an older job
                self.job_target_name = shown[0].obj_options['name']
            if self.job_target_name is not None:
                blocked = combo.blockSignals(True)
                combo.set_value(self.job_target_name)
                combo.blockSignals(blocked)
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("A job is running. Select another object after it ends."))
            return
        # first: a pending levelled Start request is old before the new target is published
        self.levelling._invalidate_start_requests()
        self._preview_generation += 1
        self._probe_start_op = None
        self._edited_program = None

        # the job and its toolpath belong to the old object
        self.job_lines = []
        self.job_line_numbers = []
        self.job_map_generation = None
        self._progress_latest = None
        self.ui.progress_bar.setValue(0)
        self.ui.time_label.setText(self.ui.time_placeholder)
        if self.view3d is not None:
            self.view3d.set_toolpath([])

        # load the object
        obj_name = self.ui.object_combo.currentText()

        # Get source object.
        try:
            target_obj = self.app.collection.get_by_name(obj_name)
        except Exception:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not retrieve object"), str(obj_name)))
            self._reload_console_program(None)
            return

        self._reload_console_program(target_obj)

        # probe points, heights and probing G-code belong to 1 object (name and
        # identity); forget them when the user selects a different object
        if obj_name != self.levelling._al_target_name or \
                target_obj is not self.levelling._al_target_obj:
            self.levelling._clear_probe_data()

        if self._is_supported_target(target_obj):
            self.ui.al_frame.setDisabled(False)

            # Shapes container for the Voronoi cells in Autolevelling
            self.levelling._new_probing_shapes(obj_name)

            self.levelling._restore_al_radios(target_obj)
            self._restore_al_precision(target_obj)

            # the new container is empty: draw the kept points again
            if self.levelling.al_voronoi_geo_storage:
                self.levelling._on_show_probing_geo_sig(True, True)
        else:
            self.ui.al_frame.setDisabled(True)

        if self.view3d is not None and self._is_supported_target(target_obj):
            self._schedule_3d_preview()

    @staticmethod
    def _is_supported_target(target_obj):
        """The sender accepts every CNCJob; it segments the G-code itself."""
        return target_obj is not None and target_obj.kind == 'cncjob'

    def session_option(self, key):
        """A setting that a plugin widget shows: the value of this session, else the value of Preferences."""
        session = self._session
        return session[key] if key in session else app_option(self.app, key)

    def set_session_option(self, key, value):
        """A change in a plugin widget: it is for this session only, Preferences keep their value."""
        self._session[key] = value

    def _session_values(self, keys):
        return {key: self.session_option(key) for key in keys}

    def _on_controller_picked(self, *_args):
        """A physical controller was selected: show the port, the rate and the camera settings."""
        if not self._physical_connection_allowed():
            return
        # the session still holds the previous controller: _save_connection_settings() runs after this slot
        from_virtual = self.session_option('tools_grbl_controller') in VIRTUAL_BACKENDS
        if from_virtual or not self.ui.com_list_combo.count():
            # Preferences may have changed meanwhile: the save must not write the old widget values back
            if from_virtual:
                self._show_endpoint_settings()
            self._show_camera_settings()
            self.on_grbl_search_ports(muted=True)
        self._restore_baudrate()

    def _show_endpoint_settings(self):
        """Show the connection type and the network endpoint of the session or of Preferences."""
        for key, field in (('connection', self.ui.connection_combo),
                           ('network_host', self.ui.network_host_entry),
                           ('network_port', self.ui.network_port_entry)):
            blocked = field.blockSignals(True)
            if key == 'connection':
                field.setCurrentIndex(max(0, field.findData(self.session_option('tools_grbl_' + key))))
            else:
                field.set_value(self.session_option('tools_grbl_' + key))
            field.blockSignals(blocked)

    def _show_camera_settings(self):
        """Show the camera settings of the session or of Preferences; a changed camera needs a new verification."""
        before = self._camera_settings()
        self.ui.camera_widget.restore(self._session_values(CAMERA_OPTION_KEYS))
        if self._camera_settings() != before:
            self._camera_settings_changed()
        self.camera_calibration.tolerances_changed(*self._camera_tolerances())
        self._camera_refresh_ui()

    def preferences_option_changed(self, key):
        """Preferences saved a new value: it replaces the session value, and the widget of the key shows it."""
        self._session.pop(key, None)
        if self.ui is None:
            return
        if self._kept_across_reset:
            # New Project deleted widgets: run() builds a UI with the new values. Do only what needs no widget.
            if key in CONNECTION_OPTION_KEYS:
                self._connection_refresh_pending = True
            elif key == 'tools_grbl_pendant_enabled':
                if self.session_option(key):
                    self._pendant_start()
                else:
                    self._pendant_stop()
            elif key in ('tools_camera_device', 'tools_camera_rotation', 'tools_camera_mirror'):
                # a changed camera needs a new verification
                self._camera_invalidate_requests()
                self.camera_calibration.settings_changed(
                    *(self.session_option('tools_camera_' + name) for name in ('device', 'rotation', 'mirror')))
            return
        if key in CONNECTION_OPTION_KEYS:
            self._connection_refresh_pending = True
            self._connection_controls()     # shows the value now, or when the connection ends
        elif key in ('tools_grbl_jog_step', 'tools_grbl_jog_fr', 'tools_grbl_jog_fr_a'):
            self._jog_option_to_entry(key)
        elif key == 'tools_grbl_jog_presets':
            self._update_jog_presets()
        elif key == 'tools_grbl_jog_presets_a':
            self._update_jog_a_presets()
        elif key == 'tools_grbl_edge_units':
            self._restore_run_settings([name for name, _field in self._length_fields()])
        elif key == 'tools_grbl_spindle_rpm' or key.startswith('tools_grbl_edge_'):
            self._restore_run_settings((key,))
        elif key == 'tools_gcode_fit_view':
            with QtCore.QSignalBlocker(self.ui.fit_view_cb):
                self.ui.fit_view_cb.set_value(bool(self.session_option(key)))
        elif key == 'tools_grbl_console_visible':
            visible = bool(self.session_option(key))
            with QtCore.QSignalBlocker(self.ui.console_cb):
                self.ui.console_cb.set_value(visible)
            if not visible:
                self.hide_console()
        elif key == 'tools_grbl_pendant_enabled':
            if self.session_option(key):
                self._pendant_start()
            else:
                self._pendant_stop()
                self._pendant_show()
        elif key in CAMERA_OPTION_KEYS and self._physical_connection_allowed():
            camera_ui = self.ui.camera_widget
            camera_ui._sync_units()
            camera_ui.restore(self._session_values(CAMERA_OPTION_KEYS))
            if key in ('tools_camera_device', 'tools_camera_rotation', 'tools_camera_mirror'):
                self._camera_settings_changed()
            else:
                self.camera_calibration.tolerances_changed(*self._camera_tolerances())
                self._camera_invalidate_requests()
                self._camera_refresh_ui()
        elif key in ALIGNMENT_OPTION_KEYS:
            self.ui.registration_widget.restore(self._session_values(ALIGNMENT_OPTION_KEYS))
            self.ui.registration_widget._on_tolerance_changed()     # an old preview used the old limit

    def _jog_option_to_entry(self, key):
        entry = {'tools_grbl_jog_step': self.ui.jog_step_entry, 'tools_grbl_jog_fr': self.ui.jog_fr_entry,
                 'tools_grbl_jog_fr_a': self.ui.jog_a_fr_entry}[key]
        # the step and feed are stored in mm; the rotary A is in degrees/min, never converted
        factor = 25.4 if self.units == 'IN' and key != 'tools_grbl_jog_fr_a' else 1.0
        entry.set_value(float(self.session_option(key)) / factor)  # the range of the entry clamps it

    def _jog_defaults_to_form(self, app_defaults=None):
        """The jog step and feed are stored in mm; the entries show them in the units of the app."""
        self._update_jog_presets()
        self._update_jog_a_presets()
        for key in ('tools_grbl_jog_step', 'tools_grbl_jog_fr', 'tools_grbl_jog_fr_a'):
            self._jog_option_to_entry(key)
        self.ui.jog_a_step_entry.set_value(self._jog_a_presets()[1])
        # the session value changes only when the user edits a field, never with the display rounding of a rebuild
        for entry, slot in ((self.ui.jog_step_entry, self._on_jog_step_edited),
                            (self.ui.jog_fr_entry, self._on_jog_fr_edited),
                            (self.ui.jog_a_fr_entry, self._on_jog_a_fr_edited)):
            try:
                entry.spinner.editingFinished.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
            entry.spinner.editingFinished.connect(slot)

    def _store_jog_option(self, key, entry):
        self.set_session_option(key, entry.get_value() * (25.4 if self.units == 'IN' else 1.0))

    def _on_jog_step_edited(self):
        self._store_jog_option("tools_grbl_jog_step", self.ui.jog_step_entry)

    def _on_jog_fr_edited(self):
        self._store_jog_option("tools_grbl_jog_fr", self.ui.jog_fr_entry)

    def _jog_presets(self):
        """The four selectable steps in display units."""
        factor = 25.4 if self.units == 'IN' else 1.0
        values = self._read_jog_presets('tools_grbl_jog_presets')
        return self._selectable_jog_steps(self.ui.jog_step_entry, values, factor)

    @staticmethod
    def _selectable_jog_steps(entry, values, factor=1.0):
        spinner = entry.spinner
        low, high = spinner.minimum(), spinner.maximum()
        return [max(low, min(high, round(value / factor, spinner.decimals()))) for value in values]

    def _read_jog_presets(self, key):
        values = [None] * 4
        for place, text in enumerate(str(app_option(self.app, key)).split(',')[:4]):
            try:
                value = float(text)
            except ValueError:
                continue
            if math.isfinite(value) and value > 0:
                values[place] = value
        if None in values:
            defaults = [float(v) for v in app_option(None, key).split(',')]
            return [defaults[i] if value is None else value for i, value in enumerate(values)]
        return values

    def _on_jog_a_fr_edited(self):
        self.set_session_option("tools_grbl_jog_fr_a", self.ui.jog_a_fr_entry.get_value())

    def _jog_a_presets(self):
        """The 4 A step presets in degrees from the option; a bad entry keeps the default of its place."""
        values = self._read_jog_presets('tools_grbl_jog_presets_a')
        return self._selectable_jog_steps(self.ui.jog_a_step_entry, values)

    def _update_jog_a_presets(self):
        for button, value in zip(self.ui.jog_a_preset_buttons, self._jog_a_presets()):
            button.setText(str(value).removesuffix('.0'))

    def set_jog_a_preset(self, index):
        """Set the A jog step to preset 'index' (0 to 3), in degrees."""
        if 0 <= index < 4:
            self.ui.jog_a_step_entry.set_value(self._jog_a_presets()[index])

    def _on_capabilities_applied(self):
        """Slot of capabilities_applied_sig (GUI thread)."""
        if self.ui is not None and not self._kept_across_reset:
            self._apply_a_axis_ui(self.grbl._grbl_connected)

    def _apply_a_axis_ui(self, connected=True):
        """The A widgets exist only on a connected XYZA controller."""
        has_a = connected and (self.grbl._grbl_caps or {}).get('axes') == 'XYZA'
        ui = self.ui
        for widget in (ui.jog_wdg.jog_a_plus_button, ui.jog_wdg.jog_a_minus_button):
            widget.setVisible(has_a)
        self._show_rotary_jog_controls(has_a)
        ui.zero_axs_wdg.grbl_zeroa_button.setVisible(has_a)
        dros = [ui.status_strip.dro]
        if self.view3d is not None and self.view3d.dro is not None:
            dros.append(self.view3d.dro)
        for dro in dros:
            dro.set_axes('XYZA' if has_a else 'XYZ')

    def _show_rotary_jog_controls(self, has_a):
        # Linear A shares XYZ's step, presets and feed, including the display-unit conversion.
        rotary = has_a and self._a_axis_linear() is False
        for widget in self.ui.a_axis_widgets:
            widget.setVisible(rotary)

    def _update_jog_presets(self):
        for button, value in zip(self.ui.jog_preset_buttons, self._jog_presets()):
            button.setText(str(value).removesuffix('.0'))

    def set_jog_preset(self, index):
        """Set the jog step to preset 'index' (0 to 3) as an edit of the step field does."""
        if not 0 <= index < 4:
            return
        entry = self.ui.jog_step_entry
        entry.set_value(self._jog_presets()[index])
        self._store_jog_option("tools_grbl_jog_step", entry)

    def _step_jog_preset(self, delta):
        presets = self._jog_presets()
        step = self.session_option("tools_grbl_jog_step")
        if self.units == 'IN':
            step /= 25.4
        # the preset nearest to the step is the current one; the ends stay
        current = min(range(4), key=lambda i: abs(presets[i] - step))
        self.set_jog_preset(max(0, min(3, current + delta)))

    def next_jog_preset(self):
        self._step_jog_preset(1)

    def previous_jog_preset(self):
        self._step_jog_preset(-1)

    def to_form(self, storage=None):
        if storage is None:
            storage = self.app.options

        for k in self.levelling.form_fields:
            for option in storage:
                if option.startswith('tools_al_') or option.startswith('tools_grbl_'):
                    if k == option:
                        try:
                            self.levelling.form_fields[k].set_value(storage[option])
                        except Exception:
                            # it may fail for form fields found in the tools tables if there are no rows
                            pass

    def on_grbl_search_ports(self, muted=None):
        if not self._physical_connection_allowed():
            return
        selected = self.session_option('tools_grbl_serial_port')
        if selected == 'SH-9001 E-Cut USB':
            selected = ''  # the legacy adapter sentinel isn't an OS serial endpoint
        port_list = self.on_grbl_list_serial_ports()
        if selected and selected not in port_list:
            port_list.insert(0, selected)
        blocked = self.ui.com_list_combo.blockSignals(True)
        self.ui.com_list_combo.clear()
        self.ui.com_list_combo.addItems(port_list)
        if selected:
            self.ui.com_list_combo.setCurrentText(selected)
        self.ui.com_list_combo.blockSignals(blocked)
        if muted is not True:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("COM list updated ..."))

    def _physical_connection_allowed(self):
        if threading.current_thread() is not threading.main_thread():
            return sender_enabled() and self.__dict__.get('_physical_connection_selected', False)
        allowed = (sender_enabled() and self.ui is not None and
                   self.ui.controller_combo.currentData() not in VIRTUAL_BACKENDS)
        self._physical_connection_selected = allowed
        return allowed

    def on_grbl_list_serial_ports(self):
        if not self._physical_connection_allowed():
            return []
        return list_serial_ports()

    def _virtual_connect_start(self, controller):
        self._save_connection_settings()
        attempt = object()
        with self.grbl._grbl_op_lock:
            self.grbl._start_seq += 1
            self.grbl._grbl_connected = False
            self.grbl._grbl_connect_attempt = attempt
        self.grbl._last_wco = None
        self.grbl._grbl_report_inches = None
        self._grbl_settings = None
        self._clear_connection_capabilities()
        self._grbl_set_ui_connected(False)
        tuning = self._ecut_planner_tuning() if controller == 'virtual_ecut' else None

        def create_port():
            port = error = None
            answer = b''
            try:
                port = create_virtual_port(controller)
                if tuning is not None:
                    port.set_planner_tuning(*tuning.values())
                answer = self._connection_snapshot(port)
            except Exception as failure:
                error = failure
                if port is not None:
                    port.close()
                    port = None
            try:
                self.connect_result_sig.emit((controller, attempt, port, answer, error))
            except RuntimeError:
                if port is not None:
                    port.close()

        self.app.worker_task.emit({'fcn': create_port, 'params': []})

    def _connection_controls(self):
        if self.ui is None:
            return
        if (self._connection_refresh_pending and self.grbl.grbl_ser_port is None and
                self.grbl._grbl_connect_attempt is None and not self._reconnect_active()):
            self._connection_refresh_pending = False
            from_virtual = self.ui.controller_combo.currentData() in VIRTUAL_BACKENDS
            self._restore_connection_settings()     # calls this method again
            if from_virtual and self._physical_connection_allowed():
                self._show_camera_settings()
            self.on_grbl_search_ports(muted=True)
            self._restore_baudrate()
            return
        combo = self.ui.controller_combo
        if not sender_enabled() and self.grbl.grbl_ser_port is None and combo.currentData() not in VIRTUAL_BACKENDS:
            # a saved physical controller cannot connect in this build: show its virtual twin; the option keeps it
            index = combo.findData('virtual_%s' % combo.currentData())
            blocked = combo.blockSignals(True)
            combo.setCurrentIndex(index if index >= 0 else combo.findData('virtual_grblhal'))
            combo.blockSignals(blocked)
        physical = self._physical_connection_allowed()  # publish selection for connection workers
        self.ui.pendant_cb.setEnabled(physical)
        if not physical and self._pendant is not None:
            self._pendant_stop()
        self.ui.update_connection_controls(
            locked=(self.grbl.grbl_ser_port is not None or self.grbl._grbl_connect_attempt is not None or
                    self._simulation is not None))
        connected = self.grbl._grbl_connected
        pending = self.grbl._grbl_connect_attempt is not None and not connected
        reconnecting = not connected and self._reconnect_active()
        self.ui.com_connect_button.setText(
            _("Connecting... Cancel") if pending else
            (_("Cancel reconnect") if reconnecting else (_("Disconnect") if connected else _("Connect"))))
        self.ui.com_connect_button.setToolTip(
            _("Cancel the pending connection attempt.") if pending else
            _("Stop trying to reconnect.") if reconnecting else
            (_("Disconnect from the controller.") if connected else _("Connect to the selected controller.")))

    def _save_connection_settings(self, *_args):
        if self.grbl.grbl_ser_port is None and self.grbl._grbl_connect_attempt is None:
            if self._reconnect_active() and self._reconnect_endpoint is not None:
                try:
                    selected = self._selected_endpoint()
                except ValueError:
                    selected = None
                if selected != self._reconnect_endpoint:
                    self._reconnect_stop()
            controller = self.ui.controller_combo.currentData()
            if controller in VIRTUAL_BACKENDS or not sender_enabled():
                if controller not in VIRTUAL_BACKENDS:
                    # _connection_controls() selects the virtual twin: tell why
                    self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                        'Physical connections are disabled in this build. Select a virtual controller.'))
                self.set_session_option('tools_grbl_controller', controller)
                self._connection_controls()
                return
            for key, read in (
                    ('controller', self.ui.controller_combo.currentData),
                    ('connection', self.ui.connection_combo.currentData),
                    ('serial_port', self.ui.com_list_combo.currentText),
                    ('network_host', self.ui.network_host_entry.get_value),
                    ('network_port', self.ui.network_port_entry.get_value)):
                value = read()
                if isinstance(value, (str, int)):
                    self.set_session_option('tools_grbl_' + key, value)
        self._connection_controls()

    def _restore_connection_settings(self):
        controller = (self._connection_backend if self.grbl.grbl_ser_port is not None else
                      self.session_option('tools_grbl_controller'))
        field = self.ui.controller_combo
        blocked = field.blockSignals(True)
        field.setCurrentIndex(max(0, field.findData(controller)))
        field.blockSignals(blocked)
        if controller in VIRTUAL_BACKENDS:
            # the endpoint of the physical controller stays: a change of the controller must not save an empty one
            self._show_endpoint_settings()
            self._connection_controls()
            return
        # a legacy E-Cut save stored the USB adapter as the serial port; the port alone fails the
        # serial check, so the legacy GRBL controller ID follows the saved port
        legacy_ecut = (self.grbl.grbl_ser_port is None and
                       self.session_option('tools_grbl_serial_port') == 'SH-9001 E-Cut USB' and
                       self.session_option('tools_grbl_controller') == 'grbl')
        for key, field in (('controller', self.ui.controller_combo), ('connection', self.ui.connection_combo),
                           ('network_host', self.ui.network_host_entry),
                           ('network_port', self.ui.network_port_entry)):
            value = (('ecut' if legacy_ecut else controller) if key == 'controller' else
                     self.session_option('tools_grbl_' + key))
            blocked = field.blockSignals(True)
            try:
                if key in ('controller', 'connection'):
                    index = field.findData(value)
                    field.setCurrentIndex(index if index >= 0 else field.findData(
                        app_option(None, 'tools_grbl_' + key)))
                else:
                    field.set_value(value)
            finally:
                field.blockSignals(blocked)
        self._connection_controls()

    def _on_get_parameter_clicked(self):
        self.on_grbl_get_parameter(param=self.ui.grbl_parameter_entry.get_value())

    def _length_fields(self):
        """The probe fields that hold lengths or feeds in application units, by option key."""
        ui = self.ui
        return (('tools_grbl_edge_distance', ui.edge_probe_distance_entry),
                ('tools_grbl_edge_feed', ui.edge_probe_feed_entry),
                ('tools_grbl_edge_pulloff', ui.edge_probe_pulloff_entry),
                ('tools_grbl_edge_travelz', ui.edge_probe_travelz_entry))

    def _save_run_settings(self, *_args):
        """Keep the spindle RPM and the edge probe values for the session; the lengths and feeds in mm."""
        self.set_session_option('tools_grbl_spindle_rpm', self.ui.spindle_rpm_entry.get_value())
        factor = 25.4 if self.app.app_units.upper() == 'IN' else 1.0
        for key, field in self._length_fields():
            self.set_session_option(key, field.get_value() * factor)

    def _restore_run_settings(self, only=None):
        """
        Show the spindle RPM and the edge probe values of the session, else of Preferences; none: the field stays.

        :param only: the option keys to show; None: all
        """
        options = self.app.options
        session = self._session
        fields = [('tools_grbl_spindle_rpm', self.ui.spindle_rpm_entry)] + list(self._length_fields())
        units = self.app.app_units.upper()
        for key, field in fields:
            if only is not None and key not in only:
                continue
            if key in session:
                value, stored_units = session[key], 'MM'
            elif key in options:
                value, stored_units = options[key], options.get('tools_grbl_edge_units', units)
            else:
                continue
            factor = 1.0 if stored_units == units else (25.4 if units == 'MM' else 1.0 / 25.4)
            blocked = field.blockSignals(True)
            try:
                if key == 'tools_grbl_spindle_rpm':
                    field.set_value(int(value))
                else:
                    field.set_value(float(value) * factor)
            finally:
                field.blockSignals(blocked)

    @staticmethod
    def _network_endpoint(host, port):
        if not isinstance(host, str) or any(ord(char) < 32 or ord(char) == 127 for char in host):
            raise ValueError(_("Invalid network host"))
        host = host.strip()
        if not host or any(char.isspace() or char in '/\\?@#%' or not char.isascii() for char in host):
            raise ValueError(_("Enter a hostname or IP address, not a URL"))
        if ':' in host:
            address = host[1:-1] if host.startswith('[') and host.endswith(']') else host
            host = '[%s]' % ipaddress.IPv6Address(address)
        elif not all(char.isalnum() or char in '.-_' for char in host):
            raise ValueError(_("Enter a hostname or IPv4 address, not a URL"))
        if isinstance(port, bool) or not str(port).isdigit() or not 1 <= int(port) <= 65535:
            raise ValueError(_("Invalid network port"))
        return 'socket://%s:%d' % (host, int(port))

    def _selected_endpoint(self):
        """The endpoint selected in the connection controls. Raises ValueError if it is invalid."""
        port_name = self.ui.com_list_combo.currentText()
        if " (" in port_name:
            port_name = port_name.rpartition(" (")[0]
        controller_widget = self.ui.controller_combo
        controller = controller_widget.currentData()
        if isinstance(controller_widget, QtWidgets.QComboBox) and controller not in ('grbl', 'grblhal', 'ecut'):
            controller = 'grbl'
        # a legacy E-Cut save leaves the controller at grbl; the USB adapter port is not a serial port
        ecut = controller == 'ecut' or (controller == 'grbl' and port_name == 'SH-9001 E-Cut USB')
        transport = self.ui.connection_combo.currentData() if controller == 'grblhal' else 'serial'
        if ecut:
            port_name = 'SH-9001 E-Cut USB'
        elif port_name == 'SH-9001 E-Cut USB' and transport != 'network':
            raise ValueError(_("Select a serial port."))
        if transport == 'network':
            port_name = self._network_endpoint(self.ui.network_host_entry.get_value(),
                                               self.ui.network_port_entry.get_value())
        try:
            baudrate = 0 if ecut else (115200 if transport in ('native', 'network')
                                       else int(self.ui.baudrates_list_combo.currentText()))
        except ValueError:
            raise ValueError(_("Select a valid baudrate.")) from None
        return {'controller': controller, 'port_name': port_name, 'ecut': ecut,
                'transport': transport, 'baudrate': baudrate}

    def on_grbl_connect(self):
        if self._connect_dialog_open:
            return False      # the confirmation of a connect is open
        # a press of the button ends the automatic reconnect
        if not self._reconnect_ticking and self._reconnect_stop() and self.grbl._grbl_connect_attempt is None:
            self._connection_controls()
            return False
        if self.grbl._grbl_connect_attempt is not None and not self.grbl._grbl_connected:
            self.grbl._grbl_disconnect()
            self._connection_controls()
            return False
        jogging = self._continuous_jog is not None and self.grbl.grbl_ser_port is not None
        held_jog_cancelled = False
        if jogging:
            self._stop_continuous_jog()
            held_jog_cancelled = (self.grbl.grbl_ser_port is not None and
                                  not self.grbl._grbl_port_lost and self.grbl._grbl_recovery is None)
        if (self.grbl._grbl_op is not None and not jogging) or self.grbl._grbl_close_pending or \
                self._grbl_stop_phase or self.grbl._grbl_reset_pending:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("The controller is busy. Wait until the running operation stops."))
            return False

        # the Connect button toggles: a click while a port is open closes it
        if self.grbl.grbl_ser_port is not None:
            if self.grbl._controller_state == 'Sleep':      # no motion, and the firmware stopped the spindle
                self.grbl._grbl_disconnect()
                return
            if self._controller_silent():
                # no report can ever confirm a stop: the operator decides, and the answer is checked again
                if not self._machine_question(_("Disconnect"), _(
                        "The controller does not answer. The machine can still move and the spindle can still run: "
                        "use the hardware E-Stop. Disconnect anyway?")) or not self._controller_silent():
                    return False
                self.grbl._grbl_disconnect()
                return
            # a closed port stops nothing: the spindle runs on, a held motion stays in the controller
            if self.grbl._grbl_stream_dirty:
                self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                    "The controller may still have queued moves. Press Reset before disconnecting."))
                return False
            # The worker releases the port before the GUI applies the final modal report.
            # A failed reset invalidates that report but does not stop the spindle.
            if getattr(self._stream_job, 'spindle_finished', False):
                return False
            if self._spindle_unknown or self._spindle_on or self.grbl._controller_state in ('Run', 'Hold', 'Door'):
                self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                    "Motion or spindle stop is not confirmed. Press Stop, then disconnect."))
                return False
            op = self.grbl._grbl_op
            jog_only = (held_jog_cancelled and self._tool_pause is None and
                        self.grbl._controller_state not in ('Home', 'Tool') and
                        (op is None or op.name == 'continuous jog' or op.name in MONITOR_OPS))
            if not jog_only and (
                    self.job_active() or self.grbl._controller_state in ('Jog', 'Home', 'Tool')):
                self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                    "Motion or spindle stop is not confirmed. Press Stop, then disconnect."))
                return False
            self.grbl._grbl_disconnect()
            return

        if self._simulation is not None:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Close the simulation first."))
            return False
        # the previous connection did not close: it can still hold the device
        with self.grbl._grbl_op_lock:
            closing = bool(self.grbl._grbl_closing_ports)
            unclosed = list(self.grbl._grbl_unclosed_ports)
        if closing:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("The previous connection is still closing. Try again."))
            return False
        for unclosed_port in unclosed:
            try:
                unclosed_port.close()
            except Exception as err:
                self.app.log.error("ToolGCodeSender.on_grbl_connect() -> %s" % str(err))
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "The previous connection did not stop. Wait a moment and try again, or restart the application."))
                return False
            with self.grbl._grbl_op_lock:
                self.grbl._grbl_unclosed_ports.remove(unclosed_port)

        controller = self.ui.controller_combo.currentData()
        if controller in VIRTUAL_BACKENDS:
            self._virtual_connect_start(controller)
            return
        if not self._physical_connection_allowed():
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                'Physical connections are disabled in this build. Select a virtual controller.'))
            return False

        pinned = self._reconnect_endpoint if self._reconnect_ticking else None
        if pinned is None:
            try:
                endpoint = self._selected_endpoint()
            except ValueError as err:
                self.app.inform.emit('[ERROR_NOTCL] %s' % str(err))
                return False
            port_name = endpoint['port_name']
            ecut = endpoint['ecut']
            transport = endpoint['transport']
            baudrate = endpoint['baudrate']
        else:
            port_name = pinned['port_name']
            ecut = pinned['ecut']
            transport = pinned['transport']
            baudrate = pinned['baudrate']
        if ecut:
            # the dialog runs a nested event loop: the reconnect timer must not open a second one
            self._connect_dialog_open = True
            try:
                answer = QtWidgets.QMessageBox.question(
                    self, _('Experimental E-Cut connection'),
                    _('Bench use only: this backend targets SH-9001 firmware 2.4.8.288. '
                      'VID/PID and status reports do not establish the model or firmware version. '
                      'Have you independently verified this board and firmware, isolated the machine, '
                      'and provided a physical emergency stop? Connecting writes the board configuration.'),
                    QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                    QtWidgets.QMessageBox.StandardButton.No)
            finally:
                self._connect_dialog_open = False
            if answer != QtWidgets.QMessageBox.StandardButton.Yes:
                # a "No" also ends the automatic reconnect: the next tick must not ask again
                if self._reconnect_stop():
                    self._connection_controls()
                return False
        if pinned is None:
            self._reconnect_endpoint = endpoint
            self._save_connection_settings()
        attempt = object()
        with self.grbl._grbl_op_lock:
            self.grbl._start_seq += 1
            self.grbl._grbl_connected = False
            self.grbl._grbl_connect_attempt = attempt
        # a new controller session: the WCO and the report units of the old one do not apply
        self.grbl._last_wco = None
        self.grbl._grbl_report_inches = None
        self._grbl_settings = None
        self._clear_connection_capabilities()
        self._grbl_set_ui_connected(False)
        if ecut:
            return self._ecut_connect_start(port_name, attempt)
        if transport == 'network':
            self._network_connect_start(port_name, attempt)
            return
        # Both requests of the worker are non-mutating. Legacy GRBL ignores 0x80; RT- ignores '?'.
        self._serial_connect_start(port_name, baudrate, attempt)

    @staticmethod
    def _connection_answered(answer):
        """:return: True if the complete lines of `answer` show a GRBL controller."""
        lines = [text.strip() for text in answer.rpartition(b'\n')[0].decode('utf-8', errors='replace').splitlines()]
        return any(is_controller_banner(text) or text.lower() == 'ok' or parse_grbl_status_report(text) is not None
                   for text in lines)

    @staticmethod
    def _connection_snapshot(port):
        # A snapshot is bounded even if the peer reports continuously; never use readlines().
        return port.read(min(65536, max(1, port.in_waiting)))

    def _network_connect_start(self, port_name, attempt):
        self._connect_worker_start(port_name, attempt, lambda: serial.serial_for_url(
            port_name, timeout=0.1, write_timeout=1.0, do_not_open=True))

    def _serial_connect_start(self, port_name, baudrate, attempt):
        def make_port():
            port = serial.serial_for_url(port_name, baudrate,
                                         bytesize=serial.EIGHTBITS,
                                         parity=serial.PARITY_NONE,
                                         stopbits=serial.STOPBITS_ONE,
                                         timeout=0.1,
                                         write_timeout=1.0,
                                         xonxoff=False,
                                         rtscts=False,
                                         do_not_open=True)
            # Don't reset an already running controller just to discover it.
            try:
                port.dtr = False
                port.rts = False
            except (OSError, serial.SerialException) as err:
                # some native USB drivers have no modem control lines: the open can reset the board
                log.warning("ToolGCodeSender -> DTR/RTS not cleared on %s: %s" % (port_name, str(err)))
            return port

        self._connect_worker_start(port_name, attempt, make_port)

    def _connect_worker_start(self, port_name, attempt, make_port):
        """Open the port, send the wake-up requests and read the answer in a worker, not on the GUI thread."""
        self._physical_connection_allowed()
        def create_port():
            port = error = None
            opened = False
            answer = b''
            try:
                if not self._physical_connection_allowed():
                    raise ValueError('Physical connections are disabled')
                with self.grbl._grbl_op_lock:
                    if self.grbl._grbl_connect_attempt is not attempt:
                        return
                port = make_port()
                port.open()
                opened = True
                with self.grbl._grbl_op_lock:
                    if self.grbl._grbl_connect_attempt is not attempt:
                        port.close()
                        return
                port.write(b'?')
                port.write(b'\x80')
                deadline = time.monotonic() + 1.0
                asked_again = False
                while len(answer) < 65536:
                    if time.monotonic() >= deadline:
                        if asked_again or self._connection_answered(answer):
                            break
                        # a board that resets when the port opens loses the first request while it boots
                        asked_again = True
                        deadline += 1.5
                        # a cancelled attempt writes nothing more
                        with self.grbl._grbl_op_lock:
                            if self.grbl._grbl_connect_attempt is not attempt:
                                port.close()
                                return
                        port.write(b'?')
                    with self.grbl._grbl_op_lock:
                        if self.grbl._grbl_connect_attempt is not attempt:
                            port.close()
                            return
                    answer += self._connection_snapshot(port)
            except Exception as failure:
                error = failure
                if port is not None:
                    try:
                        port.close()
                    except Exception as close_failure:
                        # the result must still be delivered: a pending connect would block every retry
                        self.app.log.error("ToolGcodeSender._connect_worker_start() close -> %s" % str(close_failure))
                if not opened:
                    port = None  # the device was never reached
            try:
                self.connect_result_sig.emit((port_name, attempt, port, answer, error))
            except RuntimeError:
                if port is not None:
                    port.close()  # the plugin was deleted while the worker was connecting

        self.app.worker_task.emit({'fcn': create_port, 'params': []})

    def _on_connect_result(self, response):
        port_name, attempt, port, answer, error = response
        with self.grbl._grbl_op_lock:
            if self.grbl._grbl_connect_attempt is not attempt:
                if port is not None:
                    self._close_ecut_port_async(port)
                return
            if error is None:
                self.grbl.grbl_ser_port = port
                self.grbl._grbl_rx_port = port
                self.grbl._grbl_rx_buffer = b''
                self.grbl._grbl_reply_pending = False
                self._connect_handshake = (attempt, answer)
        if error is not None:
            # The connection worker already closed this failed port; no motion was submitted.
            if port is not None:
                with self.grbl._grbl_op_lock:  # the wake-up failed after the open: the state of the machine is unknown
                    self.grbl._grbl_failure_locked(None, 'port_error')
                    if self._grbl_recovery_virtual:
                        # the last session was virtual: the evidence belongs to the physical machine
                        self._grbl_physical_recovery = ('needs_reset', False)
            self.grbl._grbl_close_port(attempt=attempt)
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not connect to port"), port_name))
            self._connection_controls()
            return
        self._grbl_connect_finish(port_name, port, attempt)

    def _ecut_connect_start(self, port_name, attempt):
        """
        Create the E-Cut port in a worker: its start waits for the HID worker and would stop the GUI.
        The result comes back on the GUI thread through ecut_connect_result_sig.
        """
        if not self._physical_connection_allowed():
            self.grbl._grbl_close_port(attempt=attempt)
            return False
        settings = Path(QtCore.QStandardPaths.writableLocation(
            QtCore.QStandardPaths.StandardLocation.AppDataLocation)) / 'ecut' / 'grbl_settings.json'
        tuning = self._ecut_planner_tuning()
        if tuning is None:
            self.grbl._grbl_close_port(attempt=attempt)
            return False
        machine = self._ecut_machine_values(settings)
        # after it: the import of the settings file into Preferences counts as a change of them
        self._ecut_board_serial = self._ecut_prefs_serial

        def create_port():
            port = error = None
            try:
                if not self._physical_connection_allowed():
                    raise ValueError('Physical connections are disabled')
                from appPlugins.Common.ecut.ecut_config import EcutBoardConfig
                from appPlugins.Common.ecut.ecut_protocol import find_boards, EcutUsbError
                from appPlugins.Common.ecut.ecut_sender_port import EcutSenderPort
                board = EcutBoardConfig()
                try:
                    found = find_boards(board.vid, board.pid)
                except EcutUsbError as err:
                    raise EcutBoardError(str(err)) from err
                if not found:
                    raise EcutBoardError(
                        _("E-Cut board not found (USB VID %04X, PID %04X). Connect the board and try again.")
                        % (board.vid, board.pid))
                port = EcutSenderPort(settings_path=settings, timeout=0.1, write_timeout=1.0,
                                      planner_tuning=tuning, machine_values=machine,
                                      on_machine_values=self._ecut_keep_machine_values,
                                      on_save_failed=lambda reason: self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                                          "E-Cut: settings file not saved (%s). A restart can use old work offsets, "
                                          "stored positions and settings.") % reason))
            except Exception as failure:
                error = failure
            finally:
                try:
                    self.ecut_connect_result_sig.emit((port_name, attempt, port, error))
                except RuntimeError:
                    if port is not None:
                        port.close()  # the plugin was deleted while the worker was connecting

        self.app.worker_task.emit({'fcn': create_port, 'params': []})

    def _close_ecut_port_async(self, port):
        """Close an E-Cut port that is not used (close() joins the worker and can block)."""
        def close_port():
            try:
                port.close()
            except Exception as err:
                # the port can still hold the device: the next Connect retries the close first
                with self.grbl._grbl_op_lock:
                    self.grbl._grbl_unclosed_ports.append(port)
                self.app.log.error("ToolGcodeSender._close_ecut_port_async() -> %s" % str(err))
                self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("The port did not close"), str(err)))

        self.app.worker_task.emit({'fcn': close_port, 'params': []})

    def _on_ecut_connect_result(self, response):
        """GUI thread: finish the E-Cut connection that a worker started."""
        port_name, attempt, port, error = response
        if error is not None:
            if self.grbl._grbl_connect_attempt is attempt:
                self.app.log.error("ToolGcodeSender._on_ecut_connect_result() -> %s" % str(error))
                self.grbl._grbl_close_port(attempt=attempt)
                if isinstance(error, EcutBoardError):
                    self.app.inform.emit("[ERROR_NOTCL] %s" % str(error))
                else:
                    self.app.inform.emit("[ERROR_NOTCL] %s: %s" % (_("Could not connect to port"), port_name))
            return

        try:
            port.tool_change_callback = lambda tool, connection=port: self.ecut_tool_change_sig.emit(
                connection, tool, connection.tool_change_token)
            with self.grbl._grbl_op_lock:
                stale = self.grbl._grbl_connect_attempt is not attempt
                if not stale:
                    self.grbl.grbl_ser_port = port
                    self.grbl._grbl_rx_port = port
                    self.grbl._grbl_rx_buffer = b''
                    self.grbl._grbl_reply_pending = False
            if stale:
                # a new Connect or a Disconnect came first
                self._close_ecut_port_async(port)
                return

            self._ecut_machine_port = port
            self._ecut_tuning_pending = True    # Preferences can change while the connection starts
            if self._ecut_board_serial != self._ecut_prefs_serial:
                self._ecut_machine_push_failed()    # an Apply while the worker opened the board
            # The HID adapter has initialized RAM and queued its verified connection banner.
            port.write("\r\n\r\n".encode('utf-8'))
        except (serial.SerialException, OSError, ValueError) as err:
            self.app.log.error("ToolGcodeSender._on_ecut_connect_result() -> %s" % str(err))
            self.grbl._grbl_close_port(attempt=attempt)
            self.app.inform.emit("[ERROR_NOTCL] %s: %s" % (_("Could not connect to port"), port_name))
            return

        QtCore.QTimer.singleShot(1000, lambda: self._grbl_connect_finish(port_name, port, attempt))

    def _grbl_connect_finish(self, port_name, port, attempt):
        """
        Read the GRBL answer to the wake-up lines. Mark the port as connected
        if GRBL answered, else close the port.
        """
        with self.grbl._grbl_op_lock:
            if self.grbl.grbl_ser_port is not port or self.grbl._grbl_connect_attempt is not attempt:
                return
            if port is None or not port.is_open:
                return
            safety_generation = self.grbl._grbl_safety_generation

        if self._simulation is not None:
            self.grbl._grbl_close_port(port=port, attempt=attempt)
            return

        error = None
        try:
            snapshot = self._connect_handshake
            self._connect_handshake = None
            answer = [snapshot[1] if snapshot is not None and snapshot[0] is attempt
                      else self._connection_snapshot(port)]
        except (serial.SerialException, OSError) as err:
            error = err
            answer = []

        connected = False
        with self.grbl._grbl_op_lock:
            if self.grbl.grbl_ser_port is not port or self.grbl._grbl_connect_attempt is not attempt:
                return
            # Each virtual port is a new controller in memory: the recovery of an earlier controller is not its own.
            # A physical controller gets its own recovery back: a reconnect does not home the machine.
            virtual = getattr(port, 'virtual_backend_id', None) in VIRTUAL_BACKENDS
            was_virtual = self._grbl_recovery_virtual
            if virtual and not was_virtual:
                self._grbl_physical_recovery = (self.grbl._grbl_recovery, self.grbl._grbl_stream_dirty)
            elif was_virtual and not virtual:
                self.grbl._grbl_recovery, self.grbl._grbl_stream_dirty = self._grbl_physical_recovery
            if virtual:
                self.grbl._grbl_recovery = None
                self.grbl._grbl_stream_dirty = False
                self.grbl._grbl_reset_pending = False
                self.grbl._grbl_reply_pending = False
            self._grbl_recovery_virtual = virtual
            if error is not None:
                self.app.log.error("ToolGCodeSender._grbl_connect_finish() -> %s" % str(error))
                self.grbl._grbl_failure_locked(None, 'port_error')
            buffered = self.grbl._grbl_rx_buffer if self.grbl._grbl_rx_port is port else b''
            # Only complete records are classified. A fragment stays buffered so the
            # transaction reader can finish it, for example the rest of an ALARM line.
            complete, _sep, suffix = (buffered + b''.join(answer)).rpartition(b'\n')
            lines = [text.strip() for text in complete.decode('utf-8', errors='replace').splitlines()]
            alarm = any(text.lower().startswith('alarm:') or parse_grbl_status_state(text) == 'Alarm'
                        for text in lines)
            banner = any(is_controller_banner(text) for text in lines)
            self.grbl._grbl_failure_locked(None, 'handshake', '\n'.join(lines))
            # unclassified old records stay buffered, a classified alarm does not
            self.grbl._grbl_rx_buffer = (b'' if alarm else buffered[:buffered.rfind(b'\n') + 1]) + suffix
            self.grbl._grbl_rx_port = port
            reports = [report for text in lines if (report := parse_grbl_status_report(text)) is not None]
            if error is None and (banner or reports or any(text.lower() == 'ok' for text in lines)):
                self.grbl._start_seq += 1
                self._grbl_stop_phase = None
                # Only a startup banner confirms reset; DTR and ok do not.
                if (banner and not alarm and self.grbl._grbl_recovery == 'needs_reset'
                        and safety_generation == self.grbl._grbl_safety_generation):
                    self.grbl._grbl_recovery = 'needs_home'
                    self.grbl._grbl_stream_dirty = False
                    self.grbl._grbl_reset_pending = False
                    self.grbl._grbl_reply_pending = False
                    self.grbl._grbl_rx_buffer = suffix  # drop the classified part, keep the fragment
                self.grbl._grbl_connected = True
                self.grbl._grbl_port_lost = False
                # Capability belongs to this handshake's port, never a previous connection.
                self._native_jog_port = port if any(is_native_jog_banner(text) for text in lines) else None
                # grblHAL prints its own banner; its capabilities ($I+) belong to this session only
                self.grbl._grbl_grblhal = any(is_grblhal_banner(text) for text in lines)
                self.grbl._grbl_identity_pending = True
                self.grbl._grbl_identity = None
                self.grbl._grbl_caps = None
                self._grbl_planner_blocks = None
                self.grbl._grbl_top_bit_realtime = False
                self.grbl._grbl_motion_blocked = None
                self.grbl._grbl_tool_change_pending = False
                self.grbl._grbl_mpg_owned = False
                self.grbl._grbl_sd_owned = False
                # in the order of the lines: a later good report can release what a bad one claimed
                for text in lines:
                    report = parse_grbl_status_report(text)
                    if report is None:
                        self.grbl._grbl_claim_ownership(text)
                    else:
                        self.grbl._grbl_update_ownership(report)
                self.grbl._last_wco = None
                connected = True

        if connected:
            self._connection_backend = getattr(port, 'virtual_backend_id', None) or self.ui.controller_combo.currentData()
            if self._connection_backend == 'virtual_ecut':
                port.tool_change_callback = lambda tool, connection=port: self.ecut_tool_change_sig.emit(
                    connection, tool, connection.tool_change_token)
            # the UI reads the machine situation, which takes the operation lock: after the lock
            self._grbl_set_ui_connected(True)
            self.app.inform.emit("%s: %s" % (_("Port connected"), port_name))
            self._reconnect_done()
            if callable(getattr(port, 'prepare_program', None)) and not any(
                    entry['readable'] and (entry['name'] == 'ESTOP' or 'LIMIT' in entry['name'])
                    for entry in port.effective_inputs()):
                self.app.inform.emit('[WARNING_NOTCL] %s' % _("E-Cut: no E-stop or limit input is enabled."))
            if self.grbl._grbl_recovery is not None:
                self.app.inform.emit('[WARNING_NOTCL] %s' % self.grbl._grbl_recovery_text())
            self._machine_reference_changed('connect')
            # after this slot ended: the read is a new operation, so the port must be free for the caller
            QtCore.QTimer.singleShot(0, self._grbl_read_units_after_connect)
            return

        if self.grbl._grbl_close_port(port=port, attempt=attempt):
            self.app.inform.emit("[ERROR_NOTCL] %s: %s" % (_("Could not connect to the controller on port"), port_name))

    def _grbl_read_report_units(self, op, full=False):
        """
        Read $13 (the report units of GRBL) into self.grbl._grbl_report_inches: True (inches), False (mm) or
        None (not known). A worker thread, under the operation `op`; no motion.

        :return: the status of the transaction ('ok', 'error', 'timeout', 'cancelled' or 'port_error').
        """
        self.sender_io.pin_report = None        # not known until this read succeeds
        text, status = self.grbl._grbl_transact(op, '$$', timeout=5.0, echo=False)
        value = parse_grbl_setting(text, 13) if status == 'ok' else None
        self.grbl._grbl_report_inches = (value == 1.0) if value in (0.0, 1.0) else None
        if getattr(op, 'name', None) == 'stream':
            op.report_units_read = True
        settings = ({number: parse_grbl_setting(text, number) for number in ESTIMATE_SETTINGS}
                    if status == 'ok' else None)
        if status == 'ok':
            self._grbl_note_pin_report(text)
            if self._grbl_hal_has_a():
                if full:
                    # plain `$$` of grblHAL lists only the legacy settings: `$+` also lists $376 and $701. A
                    # failed `$+` leaves the keys None (no estimate for a job with A); the connect goes on.
                    more, more_status = self.grbl._grbl_transact(op, '$+', timeout=5.0, echo=False)
                    for number in (113, 376, 701):
                        found = parse_grbl_setting(more, number) if more_status == 'ok' else None
                        if found is not None or number != 113:
                            settings[number] = found
                else:
                    # $376 and $701 change only through a write, which reads them back with `full`
                    old = self._grbl_settings or {}
                    settings.update({number: old.get(number) for number in (376, 701)})
                    if settings.get(113) is None:
                        settings[113] = old.get(113)            # plain `$$` of grblHAL may not list $113
        self._grbl_settings = settings
        return status

    def _grbl_hal_has_a(self):
        """:return: True when the identity of the controller is grblHAL with an A axis."""
        identity = self.grbl._grbl_identity
        return (identity is not None and (identity['firmware'] or '').lower() == 'grblhal'
                and 'A' in (identity['axis_letters'] or '').upper())

    def _a_axis_linear(self):
        """
        :return: True if the A axis of the connected controller is linear ($376 bit 0 is off), False if it is rotary
            (degrees) or the controller has no A axis, None if the controller did not report $376
        """
        if not self._grbl_hal_has_a():
            if ((self.grbl._grbl_caps or {}).get('axes') == 'XYZA' and
                    (self.grbl._grbl_grblhal or self.grbl._grbl_caps.get('grblhal'))):
                return None     # grblHAL banner but incomplete identity
            return False        # no A axis, or an E-Cut (its A is in degrees)
        rotary = (self._grbl_settings or {}).get(376)
        if not isinstance(rotary, (int, float)) or not math.isfinite(rotary) or rotary < 0 or int(rotary) != rotary:
            return None
        return not int(rotary) & 1

    def _a_axis_rule(self):
        """
        The rule of the controller for the time of a move with the rotary A axis (GUI thread).

        :return: a SenderEstimate.ARule, or None when the rule or a setting that it needs is not known
        """
        port = self.grbl.grbl_ser_port
        if port is not None and self._ecut_settings_capable(port):
            try:
                motion = port.get_motion_settings()
                if not motion['hardware']['axes'][3]['enabled']:
                    return None
                speed = float(motion['axes'][3]['max_velocity_mm_s']) * 60.0     # degrees per minute
                counts = tuple(float(motion['hardware']['axes'][i]['steps_per_mm']) *
                               float(motion['interpolation_factor']) for i in range(3))
            except (serial.SerialException, OSError, KeyError, IndexError, TypeError, ValueError):
                return None
            return SenderEstimate.ARule('ecut', speed, speed, xyz_counts_per_mm=counts) if speed > 0.0 else None
        if not self._grbl_hal_has_a():
            return None
        settings = self._grbl_settings or {}
        speed = settings.get(113)
        rotary = settings.get(376)
        if speed is None or not speed > 0.0 or rotary is None or not int(rotary) & 1:
            return None
        options = settings.get(701)
        if options is None:
            fix = True if 'RF' in self.grbl._grbl_identity['options'] else None
            revert = None
        else:
            fix, revert = bool(int(options) & 1), bool(int(options) & 2)
        return SenderEstimate.ARule('grblhal', speed, speed, fix, revert)

    def _grbl_note_pin_report(self, text):
        """The IO tab learns from a `$$` reply whether the controller reports the pins."""
        # GRBL 1.1 always reports the pins; grblHAL does it with $10 bit 4
        mask = parse_grbl_setting(text, 10)
        self.sender_io.pin_report = (not self.grbl._grbl_grblhal
                                     or (mask is not None and bool(int(mask) & 16)))

    def _grbl_read_after_connect(self, op):
        """
        Read the identity of a grblHAL controller ($I+) and the report units ($13): no motion, a worker
        thread under `op`, no widgets. The capabilities are applied before the first motion is allowed.
        """
        self.grbl._grbl_grblhal = self.grbl._grbl_grblhal
        if self.grbl._grbl_identity_pending or not callable(getattr(op.port, 'prepare_program', None)):
            if self.grbl._grbl_identity_pending:
                report = parse_grbl_status_report(self.grbl._grbl_query_status(op, observe=True))
                if (report is None or report['state'] not in ('Idle', 'Alarm') or
                        self.grbl._grbl_mpg_owned or self.grbl._grbl_sd_owned):
                    self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                        "Controller discovery refused during external execution or MPG ownership. "
                        "Reconnect after it finishes; no reset was sent."))
                    return 'error'
            command = '$I' if callable(getattr(op.port, 'prepare_program', None)) else '$I+'
            text, status = self.grbl._grbl_transact(op, command, timeout=5.0, echo=False)
            if status not in ('ok', 'error'):
                return status
            if status == 'error' or ('[VER:' not in text and '[OPT:' not in text):
                # standard GRBL has no $I+: its plain $I answers the version and the options
                text, status = self.grbl._grbl_transact(op, '$I', timeout=5.0, echo=False)
                if status not in ('ok', 'error'):
                    return status
            if status == 'ok' and ('[VER:' in text or '[OPT:' in text):
                identity = parse_grbl_identity(text)
                self.grbl._grbl_identity = identity
                self.grbl._grbl_caps = grbl_capabilities(identity)
                planner = re.search(r'\[OPT:[^,\]]*,\s*(\d+)', text)
                self._grbl_planner_blocks = int(planner.group(1)) if planner is not None else None
                if getattr(op.port, 'virtual_backend_id', None) in VIRTUAL_BACKENDS:
                    self.grbl._grbl_caps['probe'] = False
                self.grbl._grbl_grblhal = self.grbl._grbl_caps['grblhal'] or self.grbl._grbl_grblhal
                if self.grbl._grbl_grblhal:
                    self._native_jog_port = op.port
                self._grbl_apply_capabilities()
            else:
                # GRBL 0.9 answers $I with no [VER: record: its report format and its limits are not known
                self.grbl._grbl_motion_blocked = _(
                    "The controller did not report its version ($I has no [VER: record). GRBL 0.9 and older are "
                    "not supported. Use GRBL 1.1 or newer, or grblHAL.")
                self.app.inform.emit('[ERROR_NOTCL] %s' % self.grbl._grbl_motion_blocked)
                return 'error'
        if not self.grbl._grbl_verify_startup(op):
            self.grbl._grbl_motion_blocked = _(
                "Resident startup blocks are unsafe or unknown. Physical work and motion-free Check are unavailable. "
                "No startup configuration was changed.")
            # A rejected connection must not sit idle until a later shutdown resets it into
            # the very startup block we rejected. Keep control if a safe close cannot be proved.
            report = parse_grbl_status_report(self.grbl._grbl_query_status(op, observe=True))
            if (report and report['state'] == 'Idle' and not self.grbl._grbl_mpg_owned
                    and not self.grbl._grbl_sd_owned):
                if self.grbl._grbl_transact(op, 'M5 M9', timeout=2.0)[1] == 'ok':
                    with self.grbl._grbl_op_lock:
                        if self.grbl._grbl_active_locked(op):
                            self.grbl._grbl_close_pending = True
                            return 'error'
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "Could not confirm a safe disconnect. Isolate the machine. Reset may run stored startup commands."))
            return 'error'
        status = self._grbl_read_report_units(op, full=True)
        if status == 'ok':
            if self._grbl_read_active_wcs(op) is None or self.grbl._grbl_report_inches is None:
                return 'error'
            self.grbl._grbl_identity_pending = False
        return status

    def _line_limits(self, caps=None):
        """
        :param caps: the capabilities of a simulated controller; None: the connected controller
        :return: (rx_size, max_line) of the connected controller: its receive buffer less 1 byte (127 for GRBL
            when OPT does not report it) and the longest line with the line end. The one source of the limits
            of every line check and of the stream.
        """
        if caps is None:
            caps = self.grbl._grbl_caps or {}
        rx_buffer = caps.get('rx_buffer')
        return (rx_buffer - 1 if rx_buffer else GRBL_RX_BUFFER), caps.get('max_line', GRBL_MAX_LINE)

    def _grbl_apply_capabilities(self):
        """Apply what $I+ reported: the real-time command form, and the configurations that are not supported."""
        caps = self.grbl._grbl_caps or {}
        self.grbl._grbl_top_bit_realtime = caps.get('top_bit_realtime', False)
        blocked = None
        if caps.get('axes') not in (None, 'XYZ', 'XYZA'):
            blocked = _("This grblHAL controller has axes other than X, Y, Z and A. "
                        "Only XYZ and XYZA machines are supported.")
        self.grbl._grbl_motion_blocked = blocked
        self.capabilities_applied_sig.emit()    # worker thread: the widgets change in the GUI slot
        if blocked:
            self.app.inform.emit('[ERROR_NOTCL] %s' % blocked)
        elif caps.get('probe') is False:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The controller reports that it has no probe input. Probing and levelling will not work."))

    def _grbl_read_units_after_release(self, state):
        """
        Read $13 again after an external owner (MPG, SD) released the controller (GUI thread, 1 try). Until the
        controller and the port are free, a later status report asks again.
        """
        if self.grbl._grbl_report_inches is None:
            op = self.grbl._grbl_op
            if (state not in ('Idle', 'Alarm') or (op is not None and op.name not in MONITOR_OPS) or
                    not self.grbl._grbl_port_ready() or self.grbl._grbl_identity_pending or
                    self.grbl._grbl_stream_dirty or self.grbl._grbl_reset_pending or self.simulation_open()):
                return
            self.grbl._grbl_start_op('units', lambda op: self._grbl_read_report_units(op, full=True))
        self.grbl._grbl_units_stale = False

    def _grbl_read_units_after_connect(self):
        """
        Read $I+ and $13 after the connect, in a non-motion operation (GUI thread). The connect finish holds no
        operation, so the read is a new one. It is skipped when GRBL can hold lines of an old job: the
        Start reads $13 again.
        """
        if not self.grbl._grbl_port_ready() or self.grbl._grbl_stream_dirty or self.grbl._grbl_reset_pending:
            return
        def task(op):
            status = self._grbl_read_after_connect(op)
            if status in ('ok', 'error') and not self.grbl._grbl_identity_pending:
                # the controller is known: the IO tab builds its signals
                self.io_discovery_sig.emit(op.port)
            return status

        self.grbl._grbl_start_op('units', task)

    def _grbl_set_ui_connected(self, connected):
        """Show the connection state on the Connect button and on the tabs."""
        self._homing_attempt = None
        self._homing_failure = None
        self._connection_controls()
        self._invalidate_coordinates()
        self._invalidate_configuration()
        single_block = not connected or not callable(getattr(self.grbl.grbl_ser_port, 'prepare_program', None))
        if not single_block:
            self.ui.single_block_cb.setChecked(False)
        self.ui.single_block_cb.setEnabled(single_block)
        self.ui.step_badge.setVisible(self.ui.single_block_cb.isChecked())
        if connected and getattr(self.grbl.grbl_ser_port, 'virtual_backend_id', None) in VIRTUAL_BACKENDS:
            self.ui.status_label.setText(_("Virtual (memory only)"))
        elif connected:
            self.ui.status_label.setText(_("Connected"))
        if connected:
            self.ui.status_strip.set_state(_("Status unknown"))     # up to the first report
        if not connected:
            self.ui.status_strip.clear()
            if self.ui.status_label.text() in (_("Idle"), _("Disconnected"), _("Connected"),
                                                _("Virtual (memory only)")):
                self.ui.status_label.setText('')
            self.ui.progress_bar.setValue(0)
            self.ui.ov_values_label.setText(_('F: %d%%  R: %d%%  S: %d%%') % (100, 100, 100))
            self._unlock_execution_view()
        self.sender_io.refresh()
        # fixed-step jog and the position readouts need a connected controller
        self.ui.ctrl_grbl_frame.setEnabled(connected)
        self.ui.ctrl_grbl_frame2.setEnabled(connected)
        self.ui.ecut_motion_button.setVisible(
            connected and self._ecut_settings_capable(self.grbl.grbl_ser_port))
        if not connected:
            self._close_ecut_motion_settings()
        # continuous jog stays visible, explained and disabled unless this controller has native jog
        continuous = connected and self._continuous_jog_capable(self.grbl.grbl_ser_port)
        self.ui.continuous_jog_cb.setEnabled(continuous)
        self.ui.continuous_jog_cb.setToolTip(
            _("Press and hold to jog; release to cancel. Native GRBL requires a verified 1.1 connection.")
            if continuous else _("Continuous jog requires GRBL 1.1 startup identification or native E-Cut support."))
        if not continuous:
            self.ui.continuous_jog_cb.setChecked(False)
            self._stop_continuous_jog()
        color = 'seagreen' if connected else 'red'
        self.ui.com_connect_button.setStyleSheet("QPushButton {background-color: %s;}" % color)
        # zero and Home sit in the jog block, outside the frames that are enabled above
        self.ui.zero_axs_wdg.setEnabled(connected)
        self._apply_a_axis_ui(connected)
        self._homed_this_session = False
        if not connected:
            self._active_wcs = None
            self._last_work = None
        # Reset Tool rebuilds the UI: not while a port is ready
        self.ui.reset_button.setEnabled(not connected)
        self._apply_machine_state()
        self.ui.camera_widget.set_connected(connected)
        self.ui.registration_widget.set_connected(connected)

        self.ui.set_connected_tabs(connected, color)

    def _on_grbl_port_closed(self):
        """Slot of grbl_port_closed_sig (GUI thread)."""
        if self.grbl.grbl_ser_port is not None or self.grbl._grbl_connect_attempt is not None:
            return  # a queued close notification belongs to an older session
        self._clear_connection_capabilities()
        self.grbl._controller_state = 'Idle'
        # no report yet: the default state is not evidence that the machine stands still
        self.grbl._controller_state_time = float('-inf')
        self._program_paused = False
        self._pendant_set(connected=False, state='', alarm='', wpos=None, mpos=None, done=None, total=None,
                          elapsed=None, remaining=None, report_time=None, recovery=None, recovery_text='')
        self._on_spindle_state(False)
        self._machine_reference_changed('disconnect')
        self._clear_tool_pause()
        self.sender_io.on_disconnect()
        lost, self.grbl._grbl_lost_close = self.grbl._grbl_lost_close, None
        if lost is not None and self.app.options.get("tools_grbl_auto_reconnect", False):
            self._reconnect_job = lost == 'job'
            self._reconnect_start()
        if self._kept_across_reset:
            return      # the widgets of the old project are deleted: build_ui() shows the state
        if not self._plugin_active and not self._reconnect_active():
            self._pendant_stop()        # the panel is closed: the server stayed only for the connected machine
        try:
            self._grbl_set_ui_connected(False)
            self._connection_controls()
        except (AttributeError, RuntimeError):
            # the UI can be already deleted when the application ends
            pass

    def _reconnect_active(self):
        return self._reconnect_timer is not None and self._reconnect_timer.isActive()

    def _reconnect_start(self):
        """Try to connect again every 2 s after a lost port, until it works or the user stops it."""
        if not self._physical_connection_allowed() or self._connection_backend in VIRTUAL_BACKENDS:
            return
        if self._reconnect_timer is None:
            self._reconnect_timer = QtCore.QTimer()
            self._reconnect_timer.setInterval(2000)
            self._reconnect_timer.timeout.connect(self._reconnect_tick)
        self._reconnect_timer.start()
        self.app.inform.emit('[WARNING_NOTCL] %s' % _("Reconnecting..."))

    def _reconnect_stop(self):
        """:return: True if the reconnect was running."""
        was = self._reconnect_active()
        if was:
            self._reconnect_timer.stop()
        return was

    def _reconnect_tick(self):
        """Slot of the reconnect timer. It only connects; it never starts or resumes a job."""
        if (not self._physical_connection_allowed() or
                self._connection_backend not in (None, self.ui.controller_combo.currentData())):
            self._reconnect_stop()
            self._connection_controls()
            return
        if not self._reconnect_active() or self._kept_across_reset or self._connect_dialog_open:
            return
        if not self.app.options.get("tools_grbl_auto_reconnect", False) or self.grbl.grbl_ser_port is not None:
            self._reconnect_stop()
            self._connection_controls()
            return
        if self.grbl._grbl_connect_attempt is not None:
            return  # the last attempt still runs
        if self._reconnect_endpoint is not None:
            try:
                selected = self._selected_endpoint()
            except ValueError:
                selected = None
            if selected != self._reconnect_endpoint:
                self._reconnect_stop()
                self._connection_controls()
                return
        self._reconnect_ticking = True
        try:
            self.on_grbl_connect()
        finally:
            self._reconnect_ticking = False

    def _reconnect_done(self):
        """A connect worked: end the reconnect."""
        if not self._reconnect_stop():
            return
        if self._reconnect_job:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Reconnected. The job was stopped."))
        else:
            self.app.inform.emit('[success] %s' % _("Reconnected."))
        self._reconnect_job = False

    def _clear_connection_capabilities(self):
        self._invalidate_configuration()
        self._grbl_tool_fence_op = None
        self._native_jog_port = None
        self.grbl._grbl_identity = None
        self.grbl._grbl_caps = None
        self.grbl._grbl_identity_pending = True
        self.grbl._grbl_grblhal = False
        self.grbl._grbl_top_bit_realtime = False
        self.grbl._grbl_motion_blocked = None
        self.grbl._grbl_tool_change_pending = False
        self.grbl._grbl_mpg_owned = False
        self.grbl._grbl_sd_owned = False

    def _ecut_machine_values(self, settings):
        """
        The E-Cut machine values of a connect: of this session, else of Preferences. While Preferences has none,
        the values of the driver file ``settings`` are copied into Preferences once; the file is not changed.
        A new install (no machine values anywhere) gets the driver defaults; they are not stored.

        :return: the values for the driver, or None (the driver uses its file, and refuses a bad one)
        """
        key = 'tools_grbl_ecut_machine'
        values = self.session_option(key)
        if values:
            return values
        from appPlugins.Common.ecut.ecut_gcode_engine import default_machine_values, read_machine_values

        values = read_machine_values(settings)
        if not values:
            return default_machine_values(settings)
        self.app.options[key] = values
        self.app.log.info("E-Cut machine settings copied from %s into Preferences (%s)" % (settings, key))
        return values

    def _ecut_planner_tuning(self):
        """:return: the planner values of Preferences with the keys of the E-Cut driver, or None (message sent)"""
        from appPlugins.Common.ecut.ecut_config import PLANNER_TUNING_FIELDS, check_planner_tuning

        options = self.app.options
        try:
            values = (options['tools_grbl_ecut_accel_profile'],
                      float(options['tools_grbl_ecut_scurve_strength']),
                      float(options['tools_grbl_ecut_rapid_accel']),
                      float(options['tools_grbl_ecut_rapid_settle']))
            check_planner_tuning(*values)
        except (TypeError, ValueError) as err:
            self.app.log.error("ToolGcodeSender._ecut_planner_tuning() -> %s" % str(err))
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (
                _("A planner setting of the E-Cut in Preferences is not valid"), str(err)))
            return None
        return dict(zip(PLANNER_TUNING_FIELDS, values))

    def _sync_ecut_planner_tuning(self):
        """
        Give the planner values of Preferences to a connected E-Cut when its values differ.

        :return: False when the E-Cut is not idle: the values stay pending.
        """
        port = self.grbl.grbl_ser_port
        wanted = self._ecut_planner_tuning() if isinstance(port, EcutSenderPort) else None
        if wanted is not None:
            try:
                if port.get_planner_tuning() != wanted:
                    port.set_planner_tuning(*wanted.values())
            except serial.SerialException:
                self._ecut_tuning_pending = True
                return False
            except ValueError as err:
                self.app.log.error("ToolGcodeSender._sync_ecut_planner_tuning() -> %s" % str(err))
                self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (
                    _("A planner setting of the E-Cut in Preferences is not valid"), str(err)))
        self._ecut_tuning_pending = False
        return True

    def ecut_planner_preferences_changed(self):
        """Preferences changed a planner value of the E-Cut (GUI thread). A running job keeps its values."""
        was_pending = self._ecut_tuning_pending
        if self.job_active() and isinstance(self.grbl.grbl_ser_port, EcutSenderPort):
            self._ecut_tuning_pending = True
        else:
            self._sync_ecut_planner_tuning()
        if self._ecut_tuning_pending and not was_pending:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The new E-Cut planner settings act when the machine is idle."))

    def _ecut_keep_machine_values(self, values):
        """
        The E-Cut machine values changed by a motion dialog Apply or a $ write (worker thread): they last until the
        application closes. Not from a board that misses a change of Preferences: its old values would hide it.
        """
        if self._ecut_board_serial == self._ecut_prefs_serial:
            self.set_session_option('tools_grbl_ecut_machine', values)

    def ecut_machine_preferences_changed(self):
        """Preferences changed the E-Cut machine settings (GUI thread): a connected idle E-Cut gets them now."""
        self._ecut_prefs_serial += 1
        port = self.grbl.grbl_ser_port
        if port is None or port is not self._ecut_machine_port:
            return  # not connected, virtual or another controller: the next connect reads Preferences

        values = self.app.options['tools_grbl_ecut_machine']
        op = None
        if values and self.grbl._grbl_connected and not self.job_active():
            op = self.grbl._grbl_reserve('E-Cut settings')
        if op is None:
            self._ecut_machine_push_failed()
            return

        from appPlugins.Common.ecut.ecut_gcode_engine import preferences_motion_payload
        try:
            payload = preferences_motion_payload(values, port.get_motion_settings())
        except (ValueError, serial.SerialException) as err:
            self.grbl._grbl_release(op)
            self._ecut_machine_push_failed(str(err))
            return
        self._ecut_settings_task(op, None, 'save', (payload,), token=self._ecut_prefs_serial)

    def _ecut_machine_push_failed(self, error=None):
        message = _("The new E-Cut machine settings of Preferences act at the next connect. Until then, changes of "
                    "the machine settings on this connection are not kept.")
        if error is not None:
            message = '%s: %s. %s' % (_("The E-Cut did not take the new machine settings"), error, message)
        self.app.inform.emit('[WARNING_NOTCL] %s' % message)

    @staticmethod
    def _ecut_settings_capable(port):
        return all(callable(getattr(port, name, None)) for name in (
            'get_motion_settings', 'save_motion_settings', 'calibration_move',
            'get_io_state', 'set_manual_output'))

    def on_ecut_motion_settings(self):
        port = self.grbl.grbl_ser_port
        if not self._ecut_settings_capable(port):
            return
        dialog = self._ecut_motion_dialog
        if dialog is not None and self._ecut_motion_port is port:
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()
            return
        if self._ecut_motion_loading:
            return
        self._ecut_motion_loading = True

        def read_settings():
            result = error = None
            try:
                with self.grbl._grbl_op_lock:
                    valid = (self.grbl.grbl_ser_port is port and self.grbl._grbl_connected
                             and not self.grbl._grbl_close_pending)
                if not valid:
                    return
                result = port.get_motion_settings()
            except Exception as failure:
                error = str(failure)
            finally:
                self.ecut_motion_result_sig.emit((port, None, 'load', result, error))

        # This is an immutable worker-published snapshot, not a serial transaction.
        self.app.worker_task.emit({'fcn': read_settings, 'params': []})

    def _output_setup_block(self, energizing):
        """
        The shared readiness gate for switching an output on: no energized load while a tool
        measurement is unapplied, a measured plate is still on the board, or a removable plate
        was left there by a discarded measurement. Switching an output off is always permitted.

        :return: the reason that refuses the activation, or None.
        """
        if not energizing:
            return None
        reason = self._tool_setup_block('spindle')
        if reason is not None:
            return reason
        if getattr(self, '_plate_on_board', False):
            return self._plate_text()
        return None

    def _ecut_mapped_output_block(self, port, pin, active):
        """
        The gate for a manual E-Cut output at dispatch, classified by the board map of `pin`:
        aliases share the pin and an inverted output energizes at the low level, so the logical
        state is `active != inverted`. A logical activation needs fresh board feedback and the
        shared setup gate; a logical Off is always permitted. A pin with no enabled output in
        the map energizes at the high level, as the port classifies it, so only the low level
        is Off there. When the role cannot be verified (no map, a throwing map, a malformed
        map) nothing goes out: the level alone does not establish an Off. When the feedback
        cannot be verified an activation is refused, but an established Off still goes out.

        :return: the reason that refuses the activation, or None.
        """
        getter = getattr(port, 'effective_outputs', None)
        if not callable(getter):
            return _("no verified output role")
        try:
            entries = getter()
        except Exception:
            return _("no verified output role")
        if not isinstance(entries, (list, tuple)):
            return _("no verified output role")
        entry = next((e for e in entries if isinstance(e, dict) and e.get('pin') == pin), None)
        if entry is None:
            energizing = bool(active)
        elif not isinstance(entry.get('inverted'), bool):
            return _("no verified output role")
        else:
            energizing = bool(active) != entry['inverted']
        if not energizing:
            return None
        state_getter = getattr(port, 'get_io_state', None)
        if not callable(state_getter):
            return _("no fresh status")
        try:
            state = state_getter()
        except Exception:
            return _("no fresh status")
        if not isinstance(state, dict) or not state.get('fresh') or not state.get('configured'):
            return _("no fresh status")
        return self._output_setup_block(True)

    def _ecut_settings_task(self, op, dialog, action, args, guard=None, token=None):
        """
        `guard`: a callable that returns the reason why the request is old (checked in the worker), or None.
        `token`: sent back as the last item of the result, for a result that must match its request.
        """
        port = op.port
        if dialog is not None:
            dialog.set_busy(True)
            dialog.set_calibration_running(action == 'calibrate')

        def task():
            result = error = None
            try:
                with self.grbl._grbl_op_lock:
                    valid = (self.grbl._grbl_op is op and self.grbl.grbl_ser_port is port
                             and not op.cancel.is_set() and not self.grbl._grbl_close_pending)
                if not valid:
                    raise ValueError(_("The controller operation was cancelled."))
                if guard is not None:
                    old = guard()
                    if old is not None:
                        raise ValueError(old)
                if action == 'output':
                    # rechecked at dispatch: the setup, the plate and the feedback may have aged
                    # between the click and this worker task
                    reason = self._ecut_mapped_output_block(port, args[0], args[1])
                    if reason is not None:
                        raise ValueError(reason)
                method = getattr(port, {'load': 'get_motion_settings', 'save': 'save_motion_settings',
                                        'calibrate': 'calibration_move', 'output': 'set_manual_output',
                                        'reference': 'reference_axes'}[action])
                result = method(*args)
                if action == 'save' and callable(getattr(port, 'prepare_program', None)):
                    self.grbl._grbl_identity_pending = True
                    if self._grbl_read_after_connect(op) != 'ok':
                        self.grbl._grbl_identity_pending = True
                        raise ValueError(_('Settings applied, but capability discovery failed. Reconnect before motion.'))
                if action == 'reference' and {0, 1, 2} <= set(args[0]):
                    with self.grbl._grbl_op_lock:
                        # without home switches, a manual machine home of X, Y and Z replaces Home
                        if (self.grbl._grbl_recovery == 'needs_home' and not op.cancel.is_set()
                                and op.safety_generation == self.grbl._grbl_safety_generation):
                            self.grbl._grbl_recovery = None
                if op.cancel.is_set():
                    # the call returned: the board already took effect, so the result is reported
                    self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                        "Stop came after the E-Cut settings were applied; the board has the new settings."))
            except Exception as failure:
                error = str(failure)
            finally:
                self.grbl._grbl_release(op)
                self.ecut_motion_result_sig.emit((port, dialog, action, result, error)
                                                 + (() if token is None else (token,)))

        self.app.worker_task.emit({'fcn': task, 'params': []})

    def _ecut_motion_action(self, dialog, action, args):
        if (dialog is not self._ecut_motion_dialog or self.grbl.grbl_ser_port is not self._ecut_motion_port
                or not self.grbl._grbl_connected):
            dialog.show_error(_("The controller connection changed. Reopen its settings."))
            return
        if action == 'output':
            # as in the IO tab: no output switches in alarm, in recovery or under an external source
            reason = None
            if self.grbl._controller_state.split(':')[0] == 'Alarm':
                reason = _("The controller is in Alarm")
            elif self.grbl._grbl_recovery is not None or self.grbl._grbl_reset_pending:
                reason = _("The controller needs recovery")
            elif self.grbl._grbl_mpg_owned or self.grbl._grbl_sd_owned:
                reason = _("An external source controls the controller")
            if reason is None:
                reason = self._ecut_mapped_output_block(self.grbl.grbl_ser_port, args[0], args[1])
            if reason is not None:
                dialog.show_error(reason)
                return
        op = self.grbl._grbl_reserve('E-Cut calibration' if action == 'calibrate' else 'E-Cut settings',
                                     motion=action == 'calibrate')
        if op is not None:
            self._ecut_settings_task(op, dialog, action, args)
        else:
            dialog.show_error(_("The controller is busy. Wait until it is idle, then try again."))

    def _on_ecut_motion_result(self, response):
        port, dialog, action, result, error, *token = response
        if action == 'load' and self.grbl.grbl_ser_port is port:
            self._ecut_motion_loading = False
        if self.grbl.grbl_ser_port is not port or not self.grbl._grbl_connected:
            return
        if not port.is_open:
            # a failed action can close the adapter: its error is the only report of the machine state
            if error is not None:
                message = '%s %s' % (error, _("Inspect the machine state."))
                if dialog is not None and dialog is self._ecut_motion_dialog:
                    dialog.show_error(message)
                self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("E-Cut settings"), message))
            return
        if dialog is None and action == 'io_revision':
            self.sender_io.on_revision(port, result, error)
            return
        if dialog is None and action == 'output':
            self.sender_io.on_ecut_output_result(port, result, error, token[0] if token else None)
            return
        if action == 'reference':
            # also after an error (some axes may have the new zero) and with the dialog closed
            self._machine_reference_changed()
        if dialog is not None and dialog is not self._ecut_motion_dialog:
            return
        if dialog is None and action == 'save':     # the push of new Preferences values
            if error is None:
                self._ecut_board_serial = token[0]
                self.sender_io.on_ecut_config_saved(port, result['revision'])
                self.app.inform.emit('[success] %s' % _(
                    "The E-Cut has the new machine settings of Preferences."))
                dialog = self._ecut_motion_dialog
                if dialog is not None and self._ecut_motion_port is port:
                    try:
                        if dialog.board_changed(result):
                            self._ecut_motion_revision = result['revision']
                            self._refresh_ecut_motion_io()
                    except (ValueError, TypeError, KeyError, OverflowError) as failure:
                        dialog.show_error(str(failure))
            else:
                self._ecut_machine_push_failed(error)
            return
        if error is not None:
            if dialog is not None:
                dialog.set_busy(False)
                dialog.show_error(error)
            else:
                self.app.inform.emit('[WARNING_NOTCL] %s: %s' % (_("E-Cut settings"), error))
            return
        if action == 'load':
            from appPlugins.ToolGcodeSender.SenderMotion import EcutMotionDialog
            try:
                dialog = EcutMotionDialog(result, parent=self)
            except (ValueError, TypeError, KeyError, OverflowError) as failure:
                self.app.inform.emit('[WARNING_NOTCL] %s: %s' % (_("Invalid E-Cut settings"), failure))
                return
            dialog.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose, True)
            from appCommon.machine_profile.facts import active_profile_of
            dialog.set_machine_profile(active_profile_of(self.app))
            self._ecut_motion_dialog, self._ecut_motion_port = dialog, port
            self._ecut_motion_revision = result['revision']
            dialog.apply_requested.connect(lambda values: self._ecut_motion_action(dialog, 'save', (values,)))
            dialog.calibration_requested.connect(lambda axis, distance, feed, revision:
                self._ecut_motion_action(dialog, 'calibrate', (axis, distance, feed, revision)))
            dialog.output_requested.connect(lambda pin, active:
                self._ecut_motion_action(dialog, 'output', (pin, active, self._ecut_motion_revision)))
            dialog.stop_requested.connect(self._stop_ecut_calibration)
            dialog.reference_requested.connect(lambda axes: self._ecut_motion_action(dialog, 'reference', (axes,)))
            dialog.sensor_home_requested.connect(lambda: self.on_grbl_homing())
            dialog.finished.connect(lambda _result: self._closed_ecut_motion_settings(dialog))
            dialog.show()
            self._ecut_motion_io_timer.start()
        elif action == 'save':
            try:
                dialog.load_settings(result)
                self._ecut_motion_revision = result['revision']
                self.sender_io.on_ecut_config_saved(port, result['revision'])
            except (ValueError, TypeError, KeyError, OverflowError) as failure:
                dialog.show_error(str(failure))
            dialog.set_busy(False)
        elif action == 'calibrate':
            dialog.calibration_finished(result)
        else:
            dialog.set_busy(False)
        self._refresh_ecut_motion_io()

    def _machine_reference_changed(self, reason='reset'):
        """
        The machine zero is a new one, or can be (Home, Reset, E-Cut reference, a new or a lost connection):
        nothing that was measured before it is valid. It sends nothing to the controller.

        :param reason: see _toolchange_new_session(), it decides whether the height map stays.
        """
        self._invalidate_coordinates()
        self.grbl._last_wco = None
        self._edge_result = None
        self._edge_probe_op = None      # a result that still waits in the event queue is old too
        if self.ui is not None and not self._kept_across_reset and not _qt_deleted(self.ui.edge_set_zero_button):
            self.ui.edge_set_zero_button.setDisabled(True)
        self._camera_new_session(reason)
        self._toolchange_new_session(reason)

    def _stop_ecut_calibration(self):
        with self.grbl._grbl_op_lock:
            op = self.grbl._grbl_op
            if op is None or op.name != 'E-Cut calibration':
                return
            op.cancel.set()
        self._grbl_realtime(b'\x85')

    def _refresh_ecut_motion_io(self):
        dialog, port = self._ecut_motion_dialog, self._ecut_motion_port
        if dialog is None:
            self._ecut_motion_io_timer.stop()
            return
        if port is not self.grbl.grbl_ser_port or not self.grbl._grbl_connected:
            self._close_ecut_motion_settings()
            return
        try:
            state = port.get_io_state()
        except (OSError, ValueError, RuntimeError):
            state = {'connected': False, 'age_s': float('inf'), 'inputs': 0, 'outputs': 0, 'busy': True}
        dialog.update_io(state)

    def _closed_ecut_motion_settings(self, dialog):
        if self._ecut_motion_dialog is dialog:
            self._ecut_motion_io_timer.stop()
            self._ecut_motion_dialog = self._ecut_motion_port = self._ecut_motion_revision = None

    def _ecut_queue_suffix(self):
        """Host-side queue of an E-Cut port for the status line; empty for any other controller."""
        port = self.grbl.grbl_ser_port
        if not callable(getattr(port, 'get_queue_state', None)):
            return ''
        from .SenderEcutIO import ecut_queue_text
        try:
            return '   ' + ecut_queue_text(port.get_queue_state())
        except (OSError, ValueError, RuntimeError):
            return ''

    def _close_ecut_motion_settings(self):
        self._ecut_motion_loading = False
        dialog = self._ecut_motion_dialog
        if dialog is not None:
            dialog.set_busy(False)
            dialog.reject()
            self._closed_ecut_motion_settings(dialog)

    def _on_ecut_tool_change(self, port, tool, token):
        def current():
            return (self.grbl.grbl_ser_port is port and port.is_open
                    and port.pending_tool_change == tool and port.tool_change_token is token)

        if not current():
            return
        answer = ask_beside_stop(
            self.app.ui, _("Manual tool change"),
            (_("Confirm virtual tool %d in memory. No physical tool is verified.") if
             getattr(port, 'virtual_backend_id', None) in VIRTUAL_BACKENDS else
             _("Install tool %d, then confirm to continue. The spindle remains off until a spindle command.")) % tool)
        if not current():
            return
        if answer:
            port.confirm_tool_change(tool, token=token)
        else:
            self._reset_now()

    def on_grbl_add_baudrate(self, value=None):
        """Add a custom baud rate to the list; without a value the user is asked for it."""
        if value is None:
            current = self.ui.baudrates_list_combo.currentText()
            with NoWheelValue():
                value, accepted = QtWidgets.QInputDialog.getInt(
                    self.ui.baud_menu_button, _("Add custom baud rate"), '%s:' % _("Baud"),
                    int(current) if current.isdigit() else 115200, 40, 9999999)
            if not accepted:
                return
        new_bd = str(int(value))
        if int(new_bd) >= 40 and self.ui.baudrates_list_combo.findText(new_bd) == -1:
            self.ui.baudrates_list_combo.addItem(new_bd)
            self.ui.baudrates_list_combo.setCurrentText(new_bd)

    def _restore_baudrate(self):
        """Select the baud rate of the session or of Preferences in the combo; a custom rate that is not in the list is added."""
        if not self._physical_connection_allowed():
            return
        baudrate = str(self.session_option('tools_grbl_baudrate'))
        combo = self.ui.baudrates_list_combo
        if not baudrate.isdigit():
            return
        if combo.findText(baudrate) == -1:
            combo.addItem(baudrate)
        combo.setCurrentText(baudrate)

    def on_baudrate_changed(self, text):
        if not self._physical_connection_allowed():
            return
        if text and text.isdigit():
            self.set_session_option("tools_grbl_baudrate", text)

    def on_grbl_delete_baudrate_grbl(self):
        current_idx = self.ui.baudrates_list_combo.currentIndex()
        self.ui.baudrates_list_combo.removeItem(current_idx)

    def _reply_limits(self, lines):
        """
        :return: 1 reply limit (s) for each line: 30 s (a home cycle: 600 s) plus 2 times the estimated move
            time of the lines up to this one, because a line can be answered only when the earlier moves ended.
        """
        parts = line_parts(lines, rapid_rate(self._grbl_settings), self.app.app_units) or []
        limits, moving = [], 0.0
        for number, line in enumerate(lines):
            if number < len(parts):
                moving += parts[number][0] + parts[number][1]
            homing = HOMING_LINE_RE.fullmatch(line.replace(' ', ''))
            limits.append((600.0 if homing else 30.0) + 2.0 * moving)
        return limits

    def _on_reply_overdue(self):
        """Slot of reply_overdue_sig (GUI thread): no more motion, stop the machine as Stop does."""
        self.app.inform.emit('[ERROR_NOTCL] %s' % _(
            "The machine still moves after the time limit of the command. It is stopped."))
        self._stop_now()

    def on_grbl_send_command(self):
        text = str(self.ui.grbl_command_entry.get_value() or '')
        cmd = text.strip()
        if not cmd or not self._action_ok('console'):
            return
        # Native controllers intercept real-time bytes even inside comments and UTF-8 sequences.
        native = not callable(getattr(self.grbl.grbl_ser_port, 'prepare_program', None))
        if ('\r' in text or '\n' in text or
                (native and (not re.fullmatch(r'[\x20-\x7e]+', text) or
                             (cmd not in ('?', '!', '~') and any(char in text for char in '!?~'))))):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "The line has a real-time command or a character that is not permitted"))
            return
        if not self._setup_maintenance(cmd):
            reason = self._tool_setup_block('console_cut')
            if reason:
                self.app.inform.emit('[WARNING_NOTCL] %s' % reason)
                return
            if not self._plate_removed_ok():
                return
        # the dock entry cleared itself after a send: the one entry does it now
        self.ui.grbl_command_entry.clear()
        self._command_history.add(cmd)
        if self._grbl_queue_tool_command(cmd):
            return
        if cmd == '?':
            self.on_grbl_report()
            return
        if cmd == '~':
            # Cycle start has no line acknowledgement. Use the same hold and recovery checks as Resume.
            self._on_resume_button()
            return
        self._invalidate_coordinates()
        report_inches, settings = self.grbl._grbl_report_inches, self._grbl_settings
        changes_units = self._setting_lines_begin([cmd])

        waits_for_tool = bool((self.grbl._grbl_caps or {}).get('manual_tool_change')) and SenderGen._has_m6(cmd)

        def task(op):
            if waits_for_tool:
                # the operator needs Resume while the controller waits in the Tool state
                self._console_tool_op = op
                self.op_changed_sig.emit()
            try:
                status = self._typed_transact(op, cmd, self._reply_limits([cmd])[0])[1]
                result = self._setting_lines_done(op, [cmd], changes_units, status) == 'ok'
                if waits_for_tool and result:
                    # the controller idles only after the tool change: keep the Resume offer until then
                    self.grbl._grbl_wait_idle(op)
                return result
            finally:
                if waits_for_tool and self._console_tool_op is op:
                    self._console_tool_op = None

        # a typed command can move the machine, so it needs a machine that is not in recovery
        if not self.grbl._grbl_start_op('command', task, motion=True):
            if changes_units:
                self.grbl._grbl_report_inches, self._grbl_settings = report_inches, settings
        elif self._is_home_line(cmd):
            self._machine_reference_changed('home')

    def _typed_transact(self, op, line, timeout):
        """
        _grbl_transact() for a typed or macro line. A `$C` that leaves the check mode makes a soft reset in the
        controller: the reset is expected, and what was known from before it is dropped, as after any reset.

        :return: (reply text, status)
        """
        # Typed lines reach GRBL verbatim. Unlike the job cleaner, firmware ends a comment
        # at the first ')' even when the operator typed another '(' inside it.
        command = GrblClient._grbl_startup_command(line)
        if (not command.startswith('$') and SenderGen.stores_coordinates(command)
                and not callable(getattr(op.port, 'prepare_program', None))):
            state = parse_grbl_status_state(self.grbl._grbl_query_status(op))
            if not state or state == 'Check':
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "Cannot write stored coordinates in Check mode or without a confirmed controller state."))
                return '', 'check' if state == 'Check' else 'error'
        if command != '$C' or parse_grbl_status_state(self.grbl._grbl_query_status(op)) != 'Check':
            return self.grbl._grbl_transact(op, line, timeout=timeout)
        state = self.grbl._grbl_exit_check_mode(op)
        if state == 'failed':
            return '', 'timeout'
        self.machine_reference_sig.emit('reset')
        self.spindle_state_sig.emit(False)
        self.io_result_sig.emit((None, 'ok', ''))
        return ('ok', 'ok') if state == 'idle' else ('', 'alarm')

    @staticmethod
    def _system_command(line):
        """A '$' line as the controller reads it: without comments, spaces and '/'."""
        return ''.join(SenderGen._strip_comments(line).split()).replace('/', '').rstrip('(')

    @staticmethod
    def _is_home_line(line):
        """True for a '$H' home command."""
        command = ToolGCodeSender._system_command(line)
        return re.fullmatch(r'\$H[XYZABCUVW]?', command, re.IGNORECASE) is not None

    @staticmethod
    def _setting_ids(lines):
        # Match the controller's comment and whitespace removal without rewriting the transmitted lines.
        settings = set()
        for line in lines:
            if '$' not in line:
                continue
            # stock GRBL ignores every '/' of a line, so '/$13=1' and '$/13=1' write $13
            command = ''.join(SenderGen._strip_comments(line).split()).replace('/', '')
            if command.upper().startswith('$RST'):
                settings.add('RST')
            elif command.startswith('$') and '=' in command:
                number = command[1:].partition('=')[0]
                if number.isdigit():
                    settings.add(number.lstrip('0') or '0')
                elif re.fullmatch(r'[+-]?(?:\d+\.?\d*|\.\d+)', number):
                    # Stock GRBL reads a float then casts to uint8. Don't guess its rounding:
                    # invalidate and read back all tracked settings, just as for a reset.
                    settings.add('RST')
        return settings

    def _setting_lines_begin(self, lines):
        """
        GUI thread, before the lines of a console command or a macro are sent: a $13 or $RST line makes the
        report units and the Configuration table unknown.

        :return: True if the lines change a setting that the Sender reads back ($13, $RST, $10, $22, $32, or a setting of the
            time estimate: see _setting_lines_change_rule()).
        """
        settings = self._setting_ids(lines)
        changes_units = '13' in settings or 'RST' in settings
        if changes_units:
            self.grbl._grbl_report_inches = None
        modes = {number: None for number in (22, 32) if str(number) in settings or 'RST' in settings}
        if modes and self._grbl_settings is not None:
            self._grbl_settings = {**self._grbl_settings, **modes}
        if changes_units or modes:
            self._invalidate_configuration()
        changes_rule = self._setting_lines_change_rule(lines)
        if changes_rule and self._grbl_settings is not None:
            # unknown until the read-back: the units and the Configuration table are not touched
            self._grbl_settings = {**self._grbl_settings,
                                   **dict.fromkeys((11, 100, 101, 102, 110, 111, 113, 120, 121, 122, 376, 701))}
        # $10 sets the pin reporting of grblHAL: the IO tab reads it again
        return changes_units or changes_rule or bool(modes) or '10' in settings

    @staticmethod
    def _setting_lines_change_rule(lines):
        """
        :return: True if a line writes a setting of the time estimate ($11, $100 to $102, $110, $111, $113, $120
            to $122, and $376, $701 of its rule for a move with A), or is $RST.
        """
        return not ToolGCodeSender._setting_ids(lines).isdisjoint(
            ('11', '100', '101', '102', '110', '111', '113', '120', '121', '122', '376', '701', 'RST'))

    def _setting_lines_done(self, op, lines, changes_units, status):
        """
        Worker thread, after the lines were sent: read the settings and the active WCS back, and tell the IO tab
        that a spindle, coolant or aux word makes its commanded states unknown.

        :return: the status of the last transaction ('ok' or the failure).
        """
        if changes_units and status == 'ok':
            status = self._grbl_read_report_units(op, full=self._setting_lines_change_rule(lines))
        if status == 'ok':
            self._refresh_wcs_after_lines(op, lines)
        if status == 'ok' and any(SenderGen.has_output_word(line) for line in lines):
            self.io_result_sig.emit((None, status, ''))
        return status

    def _refresh_wcs_after_lines(self, op, lines):
        # A G word can start right after the number of another word (N10G55).
        if any(re.search(r'G\s*0*5[4-9](?:\.\d+)?(?![\d.])', line, re.IGNORECASE) for line in lines):
            self._grbl_read_active_wcs(op)

    def _profile_unusable(self):
        """True, and the user was told, if the selected machine profile can not be loaded."""
        problem = active_profile_problem(self.app)
        if problem is None:
            return False
        self.app.inform.emit('[ERROR_NOTCL] %s' % problem)
        return True

    def _macro_profile_gate(self, op, lines):
        """Hook of the machine profile check of a macro (worker thread, before the first write).

        With an active machine profile the lines are checked in the live modal state, the user approves in the GUI
        thread and the state is read again before the first write.

        :return: True if the macro may be sent.
        """
        if self._profile_unusable():
            return False
        profile = active_profile_of(self.app)
        if profile is None:
            return True
        outcome = self._profile_compute('\n'.join(lines), None, profile, op, correct=False, macro=True)
        generation = self.grbl._grbl_safety_generation
        self._macro_request += 1
        pending = SimpleNamespace(request=self._macro_request, event=threading.Event(), answer=False)
        self._macro_pending = pending
        try:
            self.macro_check_sig.emit(pending.request, profile, outcome)
            deadline = time.monotonic() + 120.0
            while not pending.event.wait(0.1):
                if self._macro_wait_over(op, generation):
                    return False
                if time.monotonic() > deadline:
                    self.app.inform.emit('[WARNING_NOTCL] %s' % _("The check was not answered in time. "
                                                                   "Run the button again."))
                    return False
        finally:
            self._macro_pending = None
        if not pending.answer or self._macro_wait_over(op, generation):
            return False
        setup = self._profile_setup(op, profile, refresh=True, live_modes=True)[0]
        if self._profile_unusable():
            return False
        if (setup != outcome.setup or active_profile_of(self.app) != profile or
                self.grbl._grbl_safety_generation != generation):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The machine state changed after the check. "
                                                         "Run the button again."))
            return False
        return True

    def _macro_wait_over(self, op, generation):
        """True if the operation of a macro ended while it waits for the approval (Stop, Reset, E-Stop, port lost)."""
        if op.cancel.is_set():
            return True
        with self.grbl._grbl_op_lock:
            if not self.grbl._grbl_active_locked(op):
                return True
        return self.grbl._grbl_safety_generation != generation

    def _on_macro_check(self, request, profile, outcome):
        """Slot of macro_check_sig (GUI thread): show the check of a macro and answer the waiting task."""
        if request != self._macro_request:
            return
        answer = self._profile_present(profile, outcome, store=False)
        pending = self._macro_pending
        if pending is not None and pending.request == request:
            pending.answer = answer
            pending.event.set()

    def _setup_maintenance(self, line):
        return (line.upper() in ('?', '$', '$$', '$#', '$G', '$I', '$N', 'M5', 'M05', '!', '$X', '$C')
                or self._is_home_line(line))

    def run_macro(self, lines):
        """Send the lines of a user button to the controller, in one operation; stop at the first error."""
        stream = SenderGen.clean_lines('\n'.join(str(line) for line in lines))
        if not stream:
            return False
        maintenance = all(self._setup_maintenance(line) for line in stream)
        if not self._action_ok('maintenance_macro' if maintenance else 'macro'):
            return False
        if not maintenance and not self._plate_removed_ok():
            return False
        too_long = validate_stream_lines(stream, *self._line_limits())
        if too_long is not None:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("The line is too long"), stream[too_long]))
            return False
        # a real-time byte in a line acts at once on the controller. '$' starts a system line: it is permitted
        native = not callable(getattr(self.grbl.grbl_ser_port, 'prepare_program', None))
        for line in stream:
            if SenderGen.has_control_text([line.replace('$', '')], native):
                self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (
                    _("The line has a real-time command or a character that is not permitted"), line))
                return False
        self._invalidate_coordinates()
        report_inches, settings = self.grbl._grbl_report_inches, self._grbl_settings
        changes_units = self._setting_lines_begin(stream)
        limits = self._reply_limits(stream)
        manual_tool = bool((self.grbl._grbl_caps or {}).get('manual_tool_change'))

        def task(op):
            try:
                allowed = self._macro_profile_gate(op, stream)
            except _ModalConflict as err:
                self.app.inform.emit('[ERROR_NOTCL] %s' % err)
                allowed = False
            if not allowed:
                with self.grbl._grbl_op_lock:
                    # nothing was sent: the units and settings of this connection are still valid
                    if changes_units and self.grbl._grbl_active_locked(op):
                        self.grbl._grbl_report_inches, self._grbl_settings = report_inches, settings
                return False
            for number, line in enumerate(stream):
                if self._is_home_line(line):
                    self.machine_reference_sig.emit('home')
                waits_for_tool = manual_tool and SenderGen._has_m6(line)
                if waits_for_tool:
                    # the operator needs Resume while the controller waits in the Tool state
                    self._console_tool_op = op
                    self.op_changed_sig.emit()
                try:
                    text, status = self._typed_transact(op, line, limits[number])
                    # the next line waits until the tool change ended
                    if waits_for_tool and status == 'ok' and not self.grbl._grbl_wait_idle(op):
                        return False
                finally:
                    if waits_for_tool and self._console_tool_op is op:
                        self._console_tool_op = None
                        self.op_changed_sig.emit()
                if status == 'check':
                    return False     # still in Check mode; no motion to abort
                if status != 'ok':
                    # An earlier accepted move can still be in the planner. False bypasses
                    # the normal wait-idle path, so retire this operation only behind recovery.
                    with self.grbl._grbl_op_lock:
                        if number and self.grbl._grbl_active_locked(op):
                            self.grbl._grbl_stream_dirty = True
                        self.grbl._grbl_abort_stream_locked(op, status, text)
                    # an output word that the controller acknowledged (or that may have run) makes the output
                    # states unknown, also when this line failed
                    done = stream[:number + (0 if status == 'error' else 1)]
                    if any(SenderGen.has_output_word(done_line) for done_line in done):
                        self.io_result_sig.emit((None, 'ok', ''))
                    self.app.inform.emit('[ERROR_NOTCL] %s: %s -> %s' % (
                        _("The macro stopped"), line,
                        code_text(grbl_reply_error(text), self.grbl._grbl_grblhal) or status))
                    return False
                self._refresh_wcs_after_lines(op, [line])
            return self._setting_lines_done(op, stream, changes_units, 'ok') == 'ok'

        started = self.grbl._grbl_start_op('macro', task, motion=True)
        if not started and changes_units:
            self.grbl._grbl_report_inches, self._grbl_settings = report_inches, settings
        return started

    def on_spindle_button(self, checked, *, approval_valid=None):
        """
        The Spindle button: M3 S<RPM> or M5. The button shows the spindle state, so it changes only
        when the controller accepts the command (spindle_state_sig).
        """
        self.ui.spindle_button.setChecked(self._spindle_on)
        rpm = self.ui.spindle_rpm_entry.get_value()
        if not self._action_ok('spindle' if checked else 'spindle_off'):
            return False
        if checked and not self._plate_removed_ok():
            return False
        if (rpm != self.ui.spindle_rpm_entry.get_value()
                or approval_valid is not None and not approval_valid()
                or not self._action_ok('spindle' if checked else 'spindle_off')):
            return False
        if not checked and self._late_spindle_stop():
            return False
        if self._machine_situation() == 'stream_hold' and not isinstance(self.grbl.grbl_ser_port, EcutSenderPort):
            return self._switch_held_spindle(checked)
        cmd = 'M3 S%d' % rpm if checked else 'M5'
        if approval_valid is not None:
            return self._send_spindle_command(cmd, checked, approval_valid=approval_valid)
        return self._send_spindle_command(cmd, checked)

    def _late_spindle_stop(self):
        """
        Refuse a manual spindle stop while a GRBL or grblHAL job runs: the controller takes an M5 (or S0) only after
        the moves that it already has. The E-Cut driver refuses it itself.

        :return: True if it was refused.
        """
        if self._machine_situation() != 'stream' or isinstance(self.grbl.grbl_ser_port, EcutSenderPort):
            return False
        self.app.inform.emit('[WARNING_NOTCL] %s' % _(
            "The spindle was not stopped: it would stop only after the moves that the controller already has. "
            "Press Hold first, then stop the spindle."))
        return True

    def _held_spindle_allowed(self, action):
        """
        The spindle in a feed hold of a GRBL or grblHAL job. An M5 line would wait for the end of the buffered moves,
        so the button sends the real-time byte 0x9E. It is a toggle that the controller takes only when the machine
        stands: each direction is allowed 1 time, and never in laser mode (the hold has switched the laser off).
        """
        if (self.grbl._controller_state != 'Hold' or self._hold_decelerating() or
                (self._grbl_settings or {}).get(32) != 0):
            return False
        if action == 'spindle':
            return self._hold_spindle_stopped
        return action == 'spindle_off' and not self._hold_spindle_stopped and self._spindle_on

    def _switch_held_spindle(self, on):
        if not self._grbl_realtime(b'\x9e'):
            return False
        self._hold_spindle_stopped = not on
        self._on_spindle_state(on)
        if not on:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The spindle stops for this hold. Resume starts it again before the machine moves."))
        self._apply_machine_state()
        return True

    def _spindle_rpm_changed(self, value):
        # GUI-published edit epoch: asynchronous approval guards must never read the spin box.
        self._spindle_approval_generation = vars(self).get('_spindle_approval_generation', 0) + 1
        if not self._spindle_on:
            self._spindle_requested_rpm = None
            self._spindle_edit_dirty = False
            return
        self._spindle_edit_dirty = True
        self._spindle_requested_rpm = (
            self.grbl.grbl_ser_port, self.grbl._grbl_safety_generation, value, time.monotonic())
        self._spindle_edit_timer.start(100)

    def _spindle_rpm_text_edited(self, _text):
        if self._spindle_on:
            self._spindle_edit_dirty = True

    def on_spindle_rpm_edited(self):
        self._spindle_edit_timer.stop()
        if not self._spindle_edit_dirty:
            return
        op = self.grbl._grbl_op
        if self._spindle_on and op is not None and op.name == 'spindle':
            self._spindle_edit_timer.start(100)    # coalesce edits while the last idle command retires
            return
        # A refused request requires a fresh edit; never replay it later on focus loss.
        self._spindle_edit_dirty = False
        if self._spindle_on and self._action_ok('spindle'):
            requested = self._spindle_requested_rpm
            rpm = self.ui.spindle_rpm_entry.get_value()
            if requested is not None:
                if requested[:2] != (self.grbl.grbl_ser_port, self.grbl._grbl_safety_generation):
                    return
                rpm = requested[2]
            if not rpm and self._late_spindle_stop():
                return
            self._send_spindle_command('S%d' % rpm, True)

    def _send_spindle_command(self, cmd, motion, *, approval_valid=None):
        if approval_valid is not None and not approval_valid():
            return False
        guard = approval_valid.transaction_guard if approval_valid is not None else None
        # A running stream remains the only reader/writer of newline commands.
        with self.grbl._grbl_op_lock:
            op = self.grbl._grbl_op
            if op is not None and op.name == 'stream':
                if not self.grbl._grbl_active_locked(op) or op.safety_generation != self.grbl._grbl_safety_generation:
                    return False
                if op.__dict__.get('spindle_enabled') is False:
                    return False
                if op.__dict__.get('spindle_finished'):
                    port, generation = op.port, op.safety_generation

                    def after_release():
                        if (self.grbl.grbl_ser_port is port and self.grbl._grbl_safety_generation == generation
                                and self._action_ok('spindle' if motion else 'spindle_off')):
                            try:
                                approved = approval_valid is None or approval_valid()
                                if approved:
                                    self._send_spindle_command(cmd, motion, approval_valid=approval_valid)
                            except (PermissionError, ValueError):
                                approved = False    # authorization expired while the stream released the port
                            if not approved:
                                self.app.inform.emit('[ERROR_NOTCL] %s' % (_('Not sent: %s. %s') % (
                                    cmd, _("The approval of the spindle request ended."))))

                    QtCore.QTimer.singleShot(0, after_release)
                    return True
                request = getattr(op.port, 'request_spindle', None)
                if callable(request):
                    try:
                        result = request(cmd, guard=guard) if guard is not None else request(cmd)
                        if result is False:
                            return False
                    except (serial.SerialException, OSError, ValueError) as error:
                        self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (cmd, error))
                        return False
                else:
                    commands = op.__dict__.setdefault('spindle_commands', collections.deque())
                    commands.append((cmd, guard) if guard is not None else cmd)
                    if not self._step_waiting:
                        self.app.inform.emit('[WARNING_NOTCL] %s: %s' % (cmd, _(
                            "The controller runs this after the moves that it already has, not now. "
                            "The spindle override acts at once.")))
                return True

        def task(op):
            if guard is not None and isinstance(op.port, EcutSenderPort):
                # The adapter has another asynchronous boundary after a serial-style write.
                # Use its spindle queue so authorization reaches the board worker as well.
                reason = guard()
                if reason is not None:
                    self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (cmd, reason))
                    return False
                op.port.request_spindle(cmd, guard=guard)
                return True
            text, status = self.grbl._grbl_transact(op, cmd, timeout=30.0, guard=guard)
            if status != 'ok':
                if motion and op.__dict__.get('transaction_acknowledged') is False and status != 'error':
                    self._spindle_unknown = True
                self.app.inform.emit('[ERROR_NOTCL] %s -> %s' % (
                    cmd, code_text(grbl_reply_error(text), self.grbl._grbl_grblhal) or status))
            return status == 'ok'

        # a start needs a machine that is not in recovery; M5 is always allowed
        return self.grbl._grbl_start_op('spindle', task, motion=motion)

    def _pop_stream_spindle(self, op):
        with self.grbl._grbl_op_lock:
            if not self.grbl._grbl_active_locked(op) or op.safety_generation != self.grbl._grbl_safety_generation:
                return None
            commands = op.__dict__.get('spindle_commands')
            return commands.popleft() if commands else None

    def service_stream_spindle(self, op):
        command = self._pop_stream_spindle(op)
        if command is not None:
            # Called only by the stream owner after all source acknowledgements have retired.
            guard = None
            if isinstance(command, tuple):
                command, guard = command
            return self.grbl._grbl_transact(op, command, timeout=30.0, guard=guard)[1] == 'ok'
        return True

    def _on_spindle_state(self, running):
        """Slot of spindle_state_sig (GUI thread): the Spindle button follows the spindle."""
        self._spindle_on = bool(running)
        self._spindle_unknown = False
        self._refresh_spindle_button()

    def _refresh_spindle_button(self):
        if self.ui is not None:
            try:
                self.ui.spindle_button.setChecked(self._spindle_on)
                self.ui.spindle_button.setText(_("Spindle ON") if self._spindle_on else _("Spindle OFF"))
            except RuntimeError:
                pass  # the UI was deleted

    def _poll_idle_status(self):
        """
        Timer slot (1 s): read the status of an idle controller, so the Spindle button and the
        position follow changes that the sender did not send (alarm, E-stop, another program).
        Not in recovery: after a reset with the homing lock, GRBL reports Alarm, and a status
        query takes that as a new alarm.
        """
        self._show_stale_link()
        monitor = self.grbl._io_monitor_active
        if (not self._plugin_active or self._simulation is not None
                or not self.grbl._grbl_port_ready() or self.grbl._grbl_close_pending or self.grbl._grbl_op is not None
                or self.grbl._grbl_reset_pending
                or (not monitor and (self.grbl._grbl_stream_dirty or self.grbl._grbl_recovery is not None))):
            return

        if self._ecut_tuning_pending:
            self._sync_ecut_planner_tuning()

        def task(op):
            # the query publishes the report it reads
            self.grbl._grbl_query_status(op, timeout=0.5, observe=monitor)

        # its own thread: in the app worker pool it can wait behind a long job while it holds the port
        if monitor:
            # read only: also in recovery and with a dirty stream (the IO tab shows the inputs in an Alarm)
            self.grbl._grbl_start_op(IO_STATUS, task, own_thread=True, read_only=True)
        else:
            self.grbl._grbl_start_op(STATUS_POLL, task, own_thread=True)

    _link_watch_from = float('-inf')    # the silence of the link counts from here
    _stop_tried = (None, 0.0)   # the port and the time of the last Stop or Reset
    stop_not_sent = False       # the last Hold or Stop had a connected controller and a byte did not go out
    STALE_LINK_S = 5.0      # a connected controller that sent no status report for this time has an unknown state

    def _show_stale_link(self):
        """A silent link must not go on showing an old state and position (GUI thread)."""
        now = time.monotonic()
        op = self.grbl._grbl_op
        # an operation that waits for its own reply (homing, a probe, a macro) or for a dialog asks for no status
        asked = (op is None or op.name in MONITOR_OPS or (op.name == 'stream' and self.grbl._grbl_stream_dirty))
        if (not self._plugin_active or self._simulation is not None or
                not self.grbl._grbl_port_ready() or self.grbl._grbl_recovery is not None or
                self.grbl._grbl_reset_pending or not asked):
            self._link_watch_from = now
            return
        if now - max(self.grbl._controller_state_time, self._link_watch_from) <= self.STALE_LINK_S:
            return
        self.ui.status_label.setText(_("No status report from the controller. State and position are unknown."))
        self.ui.status_strip.set_state(_("Status unknown"))
        self.ui.status_strip.set_position(None, None)
        self._update_homing_status(self._machine_situation())
        self._last_work = None
        if self.view3d is not None:
            self.view3d.tool.visible = False

    def set_io_monitor(self, active):
        """
        Start or stop the IO monitor: the idle status poll runs every IO_STATUS_PERIOD s (else 1 s)
        and it also runs in recovery and with a dirty stream. The long transactions request the status
        themselves while it is active.
        """
        self.grbl._io_monitor_active = bool(active)
        self._status_poll_timer.setInterval(int(IO_STATUS_PERIOD * 1000) if active else 1000)

    def on_grbl_report(self):
        def task(op):
            # observe: an Alarm that the recovery already knows (needs_home) is not a new alarm
            line = self.grbl._grbl_query_status(op, observe=True)
            self.console_line_sig.emit(line if line else _("No answer"))

        self.grbl._grbl_start_op('report', task)

    def on_grbl_get_parameter(self, param):
        if not self._action_ok('config'):
            return
        try:
            number = int(str(param).replace('$', '').strip())
        except ValueError:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Not a valid GRBL parameter number."))
            return

        def task(op):
            text, status = self.grbl._grbl_transact(op, '$$', timeout=5.0, echo=False)
            value = parse_grbl_setting(text, number) if status == 'ok' else None
            if value is None:
                self.app.inform.emit('[ERROR_NOTCL] %s: $%d' % (_("GRBL did not report the parameter"), number))
                return
            self.console_line_sig.emit("GRBL Parameter: $%d = %s" % (number, str(value)))

        self.grbl._grbl_start_op('parameter', task)

    def _configuration_supported(self):
        return (self.grbl._grbl_port_ready() and not callable(getattr(self.grbl.grbl_ser_port, 'prepare_program', None))
                and not self.grbl._grbl_identity_pending)

    def _invalidate_configuration(self):
        # the table lives in the Configuration page of the plugin tab; it does not exist before build_ui ends
        configuration = self.ui.__dict__.get('configuration') if self.ui is not None else None
        if configuration is not None:
            configuration.invalidate()

    def _configuration_request(self, page, changes=None):
        if not self._action_ok('config'):
            return
        changes = dict(changes or {})
        identity = (self.grbl.grbl_ser_port, self.grbl._grbl_safety_generation)
        if not self._configuration_supported() or page.tool is not self:
            page.status.setText(_('Configuration requires a connected GRBL/grblHAL controller, not an E-Cut adapter.'))
            return
        if changes and (page.identity != identity or self.grbl._grbl_recovery is not None or
                        self.grbl._grbl_reset_pending):
            page.status.setText(_('Refresh this connection first; recovery must finish before writes.'))
            return
        for number, value in changes.items():
            if (number not in page.values or not re.fullmatch(r'\d+', number) or
                    not re.fullmatch(r'[\x20-\x7e]*', value) or any(char in value for char in '!~?') or
                    validate_stream_lines(['$%s=%s' % (number, value)], *self._line_limits()) is not None):
                page.status.setText(_('Invalid setting value: control/realtime characters and multiline commands are forbidden.'))
                return
            if int(number) in (*range(0, 7), 10, 11, 12, 13, *range(20, 28), 30, 31, 32,
                               *range(100, 103), *range(110, 113), *range(120, 123), *range(130, 133)):
                try:
                    valid = math.isfinite(float(value))
                except ValueError:
                    valid = False
                if not valid:
                    page.status.setText(_('This standard GRBL setting requires a finite numeric value.'))
                    return
        epoch = page.epoch

        def task(op):
            values, outcomes, read_status = {}, {}, 'not read'
            try:
                state = parse_grbl_status_state(self.grbl._grbl_query_status(op))
                if state != 'Idle' or self.grbl._grbl_mpg_owned or self.grbl._grbl_sd_owned:
                    read_status = 'controller not idle or externally owned'
                    return
                if '10' in changes:
                    self.sender_io.pin_report = None        # not known until the readback succeeds
                if '13' in changes:
                    # the report units are not known until the readback succeeds: a failed readback must not
                    # leave the old units trusted, the positions are not shown until the next read
                    with self.grbl._grbl_op_lock:
                        if self.grbl._grbl_active_locked(op):
                            self.grbl._grbl_report_inches = None
                pending = {int(number): None for number in changes
                           if int(number) in (*ESTIMATE_SETTINGS, 376, 701)}
                if pending:
                    # A failed readback must not leave the old modes or rates trusted.
                    with self.grbl._grbl_op_lock:
                        if self.grbl._grbl_active_locked(op):
                            self._grbl_settings = {**(self._grbl_settings or {}), **pending}
                for number, value in changes.items():
                    text, status = self.grbl._grbl_transact(op, '$%s=%s' % (number, value), timeout=5.0, echo=False)
                    outcomes[number] = (status, text.strip())
                    if status not in ('ok', 'error'):
                        read_status = status
                        return
                text, read_status = self.grbl._grbl_transact(op, '$$', timeout=5.0, echo=False)
                if read_status == 'ok':
                    self._grbl_note_pin_report(text)
                    values = GrblConfiguration.parse_settings(text)
                    if not values:
                        read_status = 'no settings reported'
                    with self.grbl._grbl_op_lock:
                        if self.grbl._grbl_active_locked(op):
                            report = parse_grbl_setting(text, 13)
                            self.grbl._grbl_report_inches = report == 1.0 if report in (0.0, 1.0) else None
                            # the estimate reads the rates from these settings: keep $376 and $701
                            old = self._grbl_settings or {}
                            listed = {number: parse_grbl_setting(text, number) for number in ESTIMATE_SETTINGS}
                            if listed.get(113) is None:
                                listed[113] = old.get(113)      # plain `$$` of grblHAL may not list $113
                            self._grbl_settings = {
                                **old, **listed,
                                **{int(number): None for number in changes if number in ('376', '701')}}
            except (serial.SerialException, OSError) as err:
                read_status = str(err)
                raise
            finally:
                self.configuration_result_sig.emit((page, epoch, op.port, op.safety_generation,
                                                     values, changes, outcomes, read_status))

        page.status.setText(_('Reading controller settings...') if not changes else _('Applying explicit changes; waiting for readback...'))
        if not self.grbl._grbl_start_op('configuration', task):
            page.status.setText(_('Controller busy or unavailable. Cached values have not changed.'))

    def _on_configuration_result(self, result):
        page, epoch, port, generation, values, changes, outcomes, status = result
        if (_qt_deleted(page) or page.tool is not self or page.epoch != epoch or
                port is not self.grbl.grbl_ser_port or generation != self.grbl._grbl_safety_generation or
                not self.grbl._grbl_port_ready()):
            return
        page.show_result(values, changes, outcomes, (port, generation), status)
        if changes:
            self._invalidate_coordinates()

    def _continuous_jog_capable(self, port):
        return (port is not None and port is self._native_jog_port) or all(
            callable(getattr(port, name, None)) for name in ('start_jog', 'refresh_jog', 'stop_jog'))

    def _on_jog_clicked(self, button, direction):
        if self._continuous_jog_click_button is button:
            self._continuous_jog_click_button = None
            return
        self.on_grbl_jog(direction=direction)

    def _on_jog_pressed(self, button, direction):
        self._continuous_jog_click_button = None
        port = self.grbl.grbl_ser_port
        if not self.ui.continuous_jog_cb.isChecked():
            ready = self._jog_hold_ready
            self._jog_hold_ready = None
            if ready is None:
                token = object()
                self._jog_hold_pending = token
                generation = self.grbl._grbl_safety_generation

                def held():
                    if (self._jog_hold_pending is token and button.isDown()
                            and button.isVisible() and button.isEnabled() and self.grbl.grbl_ser_port is port
                            and self.grbl._grbl_safety_generation == generation
                            and QtWidgets.QApplication.applicationState() == QtCore.Qt.ApplicationState.ApplicationActive
                            and button.window().isActiveWindow() and self._continuous_jog_capable(port)):
                        self._jog_hold_ready = token
                        self._on_jog_pressed(button, direction)

                QtCore.QTimer.singleShot(200, held)
                return
        self._jog_hold_pending = None
        self._continuous_jog_mode = self.ui.continuous_jog_cb.isChecked()
        if not self._action_ok('jog'):
            self._continuous_jog_click_button = button     # the refusal is shown: the click must not show it again
            return
        if self.grbl._grbl_tool_change_pending:
            return      # the click falls through to the fixed-step jog, which queues the tool command
        if not self._continuous_jog_capable(port):
            return
        rotary = self._jog_is_rotary(direction)
        if rotary is None:
            self._continuous_jog_click_button = button
            return
        if self.ui.check_mode_cb.isChecked():
            self._continuous_jog_click_button = button
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Turn off check mode before jogging."))
            return
        # set before the reserve: the machine-state refresh of the new op keeps this held button enabled and down
        self._continuous_jog_click_button = button
        limit = self._limit_jog()
        op = self.grbl._grbl_reserve('continuous jog', motion=True, allow_in_recovery=limit)
        if op is None:
            return
        try:
            if rotary:  # degrees/min, no inch factor
                feed = self.ui.jog_a_fr_entry.get_value()
                step = self.ui.jog_a_step_entry.get_value()
            else:
                feed = self.ui.jog_fr_entry.get_value() * (25.4 if self.units == 'IN' else 1.0)
                step = self.ui.jog_step_entry.get_value()
            if (self.units not in ('MM', 'IN') or self.app.app_units != self.units
                    or not all(math.isfinite(value) and value > 0 for value in (feed, step))):
                raise ValueError('Invalid jog units, step or feed')
            self._continuous_jog_units = self.units
            if port is self._native_jog_port:
                self._start_native_jog(op, button, direction, feed)
                return
            port.start_jog('xyza'.index(direction[0]), int(direction.endswith('minus')), feed)
        except (serial.SerialException, OSError, ValueError) as error:
            self.grbl._grbl_release(op)
            self.app.inform.emit('[WARNING_NOTCL] %s: %s' % (_("Jog failed"), error))
            return
        self._continuous_jog = (port, button)
        self._continuous_jog_timer.start()

        def wait_for_stop():
            try:
                if limit:
                    self._wait_limit_jog(op)
                else:
                    self.grbl._grbl_wait_idle(op)
            except (serial.SerialException, OSError) as error:
                with self.grbl._grbl_op_lock:
                    self.grbl._grbl_failure_locked(op, 'port_error')
                self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Jog failed"), error))
            finally:
                self.grbl._grbl_release(op)

        self.app.worker_task.emit({'fcn': wait_for_stop, 'params': []})

    def _start_native_jog(self, op, button, direction, feed):
        # One 200 ms segment, then confirmed Idle: no planner/serial backlog.
        fr_entry, step_entry = ((self.ui.jog_a_fr_entry, self.ui.jog_a_step_entry) if self._jog_is_rotary(direction)
                                else (self.ui.jog_fr_entry, self.ui.jog_step_entry))
        state = {'op': op, 'until': time.monotonic() + self.CONTINUOUS_JOG_LEASE_S, 'stopped': False,
                 'units': self.units, 'feed': fr_entry.get_value(), 'step': step_entry.get_value(),
                 'entries': (fr_entry, step_entry), 'session': self.grbl._start_seq}
        self._native_jog = state
        self._continuous_jog = (op.port, button)
        fr_entry.setEnabled(False)
        step_entry.setEnabled(False)
        self._continuous_jog_timer.start()
        segment_s = 0.2
        distance = feed * segment_s / 60.0 * (-1 if direction.endswith('minus') else 1)
        # 'Idle' before half of the segment time: the controller ended the jog itself (a hardware feed hold, then a
        # cancel). A very short segment can be less than 1 motor step, so its time tells nothing.
        early_s = segment_s / 2 if abs(distance) >= (0.5 if self._jog_is_rotary(direction) else 0.05) else 0.0
        command = '$J=G91 G21 %s%.9f F%.9f' % (direction[0].upper(), distance, feed)

        def guard():
            if (state['stopped'] or time.monotonic() > state['until']
                    or self.units != state['units']
                    or self.app.app_units != state['units']
                    or self.grbl._start_seq != state['session']
                    or op.safety_generation != self.grbl._grbl_safety_generation):
                raise InterruptedError('Jog hold retired')

        def worker():
            try:
                if parse_grbl_status_state(self.grbl._grbl_query_status(op, timeout=0.5)) != 'Idle':
                    self.app.inform.emit('[WARNING_NOTCL] %s' % _("The controller must be Idle before jogging."))
                    return
                while True:
                    with self.grbl._grbl_op_lock:
                        guard()
                    sent = time.monotonic()
                    text, status = self.grbl._grbl_transact(op, command, timeout=0.5, echo=False, guard=guard)
                    if status != 'ok':
                        if status == 'error':
                            self.grbl._grbl_report_jog_refusal(op, text)
                        break
                    deadline = time.monotonic() + 2.0
                    while True:
                        with self.grbl._grbl_op_lock:
                            guard()
                        report = self.grbl._grbl_query_status(op, timeout=0.5)
                        status = parse_grbl_status_state(report)
                        parsed = parse_grbl_status_report(report) if report else None
                        if parsed is not None:
                            self.emit_sender_status(parsed, op)
                        if status == 'Idle':
                            if time.monotonic() - sent < early_s:
                                return      # no further segment; the finally block sends the jog cancel
                            break
                        if status != 'Jog' or time.monotonic() >= deadline:
                            with self.grbl._grbl_op_lock:
                                self.grbl._grbl_failure_locked(op, 'probe_invalid')
                            return
                        time.sleep(0.02)
            except InterruptedError as err:
                if "retired" not in str(err):   # too much noise when simply jogging
                    log.debug("ToolGCodeSender -> %s" % str(err))     # the finally block sends the jog cancel
            except (serial.SerialException, OSError):
                with self.grbl._grbl_op_lock:
                    self.grbl._grbl_failure_locked(op, 'port_error')
            finally:
                with self.grbl._grbl_op_lock:
                    if self.grbl._grbl_op is op and self.grbl.grbl_ser_port is op.port:
                        if not state['stopped']:
                            state['stopped'] = True
                            if not self.grbl._grbl_write_realtime_locked(b'\x85'):
                                self.grbl._grbl_failure_locked(op, 'port_error')
                # Drain the pending acknowledgement and confirm cancellation before reuse.
                try:
                    deadline = time.monotonic() + 2.0
                    while True:
                        with self.grbl._grbl_op_lock:
                            if not self.grbl._grbl_active_locked(op):
                                break
                        report = self.grbl._grbl_query_status(op, timeout=0.5)
                        status = parse_grbl_status_state(report)
                        parsed = parse_grbl_status_report(report) if report else None
                        if parsed is not None:
                            # the confirmed state reaches the Sender now: a stale 'Jog' would refuse the next jog
                            self.emit_sender_status(parsed, op)
                        if status == 'Idle':
                            break
                        if status != 'Jog' or time.monotonic() >= deadline:
                            with self.grbl._grbl_op_lock:
                                self.grbl._grbl_failure_locked(op, 'probe_invalid')
                            break
                        time.sleep(0.02)
                except (serial.SerialException, OSError):
                    with self.grbl._grbl_op_lock:
                        self.grbl._grbl_failure_locked(op, 'port_error')
                finally:
                    self.grbl._grbl_release(op)

        threading.Thread(target=worker, name='GrblSender-continuous-jog', daemon=True).start()

    def release_held_jog(self):
        """End a jog held by a key and by a button, independently: a failing key release still stops the
        button jog (and its error then propagates). The one release used by close, detach and shutdown."""
        try:
            SenderKeys.release_all(self)
        finally:
            self._stop_continuous_jog()

    def _stop_continuous_jog(self):
        self._jog_hold_pending = None
        self._jog_hold_ready = None
        active = self._continuous_jog
        if active is None:
            return True
        self._continuous_jog = None
        try:
            self._continuous_jog_timer.stop()
        except RuntimeError:
            # The panel may have destroyed the timer, but the controller still needs its cancel.
            log.exception('ToolGCodeSender._stop_continuous_jog() -> the jog timer was destroyed')
        native = self._native_jog
        if native is not None:
            failed = False
            with self.grbl._grbl_op_lock:
                if not native['stopped']:
                    native['stopped'] = True
                    try:
                        failed = (self.grbl.grbl_ser_port is active[0]
                                  and not self.grbl._grbl_write_realtime_locked(b'\x85'))
                    except (OSError, RuntimeError):
                        log.exception('ToolGCodeSender._stop_continuous_jog() -> the jog cancel was not sent')
                        failed = self.grbl.grbl_ser_port is active[0]
                    if failed:
                        self.grbl._grbl_failure_locked(native['op'], 'port_error')
                        self.stop_not_sent = True
            try:
                for entry in native['entries']:
                    try:
                        entry.setEnabled(True)
                    except RuntimeError:
                        # the entry widget was destroyed with its panel: the cancel already went out
                        log.exception('ToolGCodeSender._stop_continuous_jog() -> a jog entry was destroyed')
            finally:
                self._native_jog = None
            return not failed
        try:
            active[0].stop_jog()
        except (OSError, RuntimeError):
            # an unconfirmed stop on the still-current port: latch needs_reset (the existing recovery
            # gate refuses new motion until Reset/Home) instead of forgetting the jog silently.
            # A stale port latches nothing: its failure must not reach the replacement controller.
            log.exception('ToolGCodeSender._stop_continuous_jog() -> the jog stop was not confirmed')
            if self.grbl.grbl_ser_port is active[0]:
                self.stop_not_sent = True
                with self.grbl._grbl_op_lock:
                    op = self.grbl._grbl_op
                    if op is not None and op.port is active[0]:
                        self.grbl._grbl_failure_locked(op, 'port_error')
            return False
        return True

    def _refresh_continuous_jog(self):
        active = self._continuous_jog
        if active is None:
            return
        # a dead port / deleted widget (OSError, RuntimeError) is a stop; a state error itself propagates
        try:
            port, button = active
            jog_visible = self._jog_pad_visible()     # the pad is on Plot 3D: the dock may be hidden
            native = self._native_jog
            if (self.grbl.grbl_ser_port is not port or not self.grbl._grbl_connected or not button.isDown()
                    or QtWidgets.QApplication.applicationState() != QtCore.Qt.ApplicationState.ApplicationActive
                    or not button.window().isActiveWindow() or not jog_visible
                    or self.ui.continuous_jog_cb.isChecked() != self._continuous_jog_mode
                    or self.units != self._continuous_jog_units
                    or self.app.app_units != self._continuous_jog_units
                    or (native is not None and (
                        self.grbl._grbl_op is not native['op'] or native['stopped']
                        or time.monotonic() > native['until']
                        or self.units != native['units']
                        or native['entries'][0].get_value() != native['feed']
                        or native['entries'][1].get_value() != native['step']))
                    or (native is None and not port.refresh_jog())):
                self._stop_continuous_jog()
            elif native is not None:
                with self.grbl._grbl_op_lock:
                    native['until'] = time.monotonic() + self.CONTINUOUS_JOG_LEASE_S
        except (OSError, RuntimeError):
            log.exception('ToolGCodeSender._refresh_continuous_jog() -> the jog state was not readable')
            self._stop_continuous_jog()

    def _on_console_dock_visibility(self, visible):
        # only the user closes the dock for good: not the plugin, not a window that is minimized or a tab that covers it
        if not self._hiding_console and (visible or self.app.ui.grbl_console_dock.isHidden()):
            self.set_session_option('tools_grbl_console_visible', bool(visible))
            if self.ui is not None:
                with QtCore.QSignalBlocker(self.ui.console_cb):
                    self.ui.console_cb.set_value(bool(visible))
        if not visible:
            self._stop_continuous_jog()
        self.sender_io.evaluate()

    def _on_console_page_changed(self, key):
        """The IO tab reads only while it is current. The camera runs while its pane or window is shown."""
        self.sender_io.evaluate()

    def key_jog(self, direction, pressed):
        """A jog key: with Continuous jog on a capable port the press starts the jog and the release stops it, else a
        press is 1 step."""
        holds = self._key_holds
        if not pressed:
            hold = holds.pop(direction, None)
            if hold is not None:
                try:
                    hold.release()
                finally:
                    self._stop_continuous_jog()     # the jog ends also when the hold object fails
            return
        if direction in holds:
            return
        if not self.app.options['tools_grbl_keyboard_jog']:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Keyboard jog is off."))
            return
        window = self.app.ui.grbl_console_dock.window()
        # without the jog pad or the active dock window the next tick cancels a continuous jog: 1 step then.
        # A tool change has step jogs only, as for a click.
        if (self.ui.continuous_jog_cb.isChecked() and self._continuous_jog_capable(self.grbl.grbl_ser_port)
                and not self.grbl._grbl_tool_change_pending
                and self._jog_pad_visible() and window.isActiveWindow()):
            hold = SenderKeys.KeyHold(window)
            holds[direction] = hold
            self._on_jog_pressed(hold, direction)
        else:
            self.on_grbl_jog(direction)

    def toggle_machine_panel(self):
        """Toggle the machine panel without changing its page or the jog section's expanded state."""
        dock = self.app.ui.grbl_console_dock
        if dock.isVisible():
            self._stop_continuous_jog()
            dock.hide()     # the user closes it: the preference follows
            return
        self._console()
        dock.show()
        dock.raise_()

    def _jog_is_rotary(self, direction):
        if direction not in ('aplus', 'aminus'):
            return False
        if (self.grbl._grbl_caps or {}).get('axes') != 'XYZA':
            return None
        linear = self._a_axis_linear()
        if linear is None:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The controller did not report whether its A axis is linear or rotary ($376)."))
            return None
        return not linear

    def on_grbl_jog(self, direction=None, step=None, *, pendant_guard=None):
        """
        Jog by the step entry or pendant step in display units; degrees only for rotary A.

        :return: False if nothing was requested from the controller.
        """
        if direction is None or not self._action_ok('jog'):
            return False

        rotary = self._jog_is_rotary(direction)
        if rotary is None:
            return False
        if step is None:
            step = (self.ui.jog_a_step_entry if rotary else self.ui.jog_step_entry).get_value()
        feedrate = (self.ui.jog_a_fr_entry if rotary else self.ui.jog_fr_entry).get_value()
        units, port, session = self.units, self.grbl.grbl_ser_port, self.grbl._start_seq
        if units not in ('MM', 'IN') or self.app.app_units != units:
            # the step and feed entries still hold values in the old units
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("The units changed. Open the Sender again."))
            return False
        if not all(math.isfinite(value) and value > 0 for value in (step, feedrate)):
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Jog requires positive finite step and feed."))
            return False
        decimals = 3 if rotary else self.app.decimals
        if float('%.*f' % (decimals, step)) == 0:
            self.app.inform.emit('[WARNING_NOTCL] %s' % (
                _("The jog step is below the resolution %s.") % ('%.*f' % (decimals, 10 ** -decimals))))
            return False
        feed_text = '%g' % feedrate if rotary else str(feedrate)
        travelz = 0.0
        if direction == 'origin':
            try:
                travelz = float(app_option(self.app, 'tools_grbl_travelz')) / (25.4 if units == 'IN' else 1.0)  # in mm
            except (TypeError, ValueError):
                travelz = math.nan
            if not (math.isfinite(travelz) and float('%.*f' % (decimals, travelz)) > 0):
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("Move to Origin needs a Travel Z above 0."))
                return False
        # a rotary A is in degrees: G20 would multiply its feed by 25.4 (grblHAL)
        units_cmd = 'G21' if rotary or units == 'MM' else 'G20'

        step_text = '%.*f' % (decimals, step)
        axis_words = {
            'xplus': 'X%s' % step_text,
            'xminus': 'X-%s' % step_text,
            'yplus': 'Y%s' % step_text,
            'yminus': 'Y-%s' % step_text,
            'zplus': 'Z%s' % step_text,
            'zminus': 'Z-%s' % step_text,
            'aplus': 'A%s' % step_text,
            'aminus': 'A-%s' % step_text,
            'xminus_yplus': 'X-%s Y%s' % (step_text, step_text),
            'xplus_yplus': 'X%s Y%s' % (step_text, step_text),
            'xminus_yminus': 'X-%s Y-%s' % (step_text, step_text),
            'xplus_yminus': 'X%s Y-%s' % (step_text, step_text),
        }
        if direction == 'origin':
            commands = [
                "$J=G90 %s Z%s F%s" % (units_cmd, '%.*f' % (decimals, travelz), str(feedrate)),
                "$J=G90 %s X0.0 Y0.0 F%s" % (units_cmd, str(feedrate)),
            ]
        elif direction in axis_words:
            commands = ["$J=G91 %s %s F%s" % (units_cmd, axis_words[direction], feed_text)]
        else:
            return False

        if self.grbl._grbl_tool_change_pending:
            if direction == 'origin':
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("Use single-axis jogs during a native tool change."))
                return False
            queued = []
            self._grbl_queue_tool_command(commands[0], pendant_guard=pendant_guard, queued=queued)
            return bool(queued)

        limit = self._limit_jog()

        def task(op):
            def guard():
                if (self.units != units or self.app.app_units != units
                        or self.grbl.grbl_ser_port is not port or op.port is not port
                        or self.grbl._start_seq != session
                        or op.safety_generation != self.grbl._grbl_safety_generation
                        or self._cancelled_jog is op):
                    raise InterruptedError('Jog context changed')
                if pendant_guard is not None:
                    return pendant_guard()

            for idx, cmd in enumerate(commands):
                try:
                    text, status = self.grbl._grbl_transact(op, cmd, timeout=10.0, echo=False, guard=guard)
                except InterruptedError:
                    return False
                if limit:
                    self._show_limit_jog_reply(text, status)
                    return False
                if status != 'ok':
                    self.app.inform.emit('[ERROR_NOTCL] %s: %s -> %s' % (
                        _("Jog failed"), cmd, code_text(grbl_reply_error(text), self.grbl._grbl_grblhal) or status))
                    return False
                if idx < len(commands) - 1:
                    if not self.grbl._grbl_wait_idle(op):
                        return False
                    # Idle does not prove the Z move ended: a feed hold or a door input cancels a jog
                    if not self._jog_z_reached(op, float('%.*f' % (decimals, travelz)), units):
                        return False

        return self.grbl._grbl_start_op('jog', task, motion=True, allow_in_recovery=limit)

    def _limit_jog(self):
        """:return: True in a limit alarm that the E-Cut driver lets a jog leave: 1 limit input, no E-stop."""
        port = self.grbl.grbl_ser_port
        if not isinstance(port, EcutSenderPort) or self.grbl._controller_state != 'Alarm':
            return False
        pin_port, pins = self._report_pins
        return pin_port is port and 'E' not in pins and sum(pin in 'XYZA' for pin in pins) == 1

    def _show_limit_jog_reply(self, text, status):
        """Show what the driver answered to a step jog off a limit (worker)."""
        lines = [line.strip() for line in text.splitlines()]
        message = next((line[5:].rstrip(']') for line in lines if line.startswith('[MSG:')), None)
        if any(line.lower().startswith('error:') for line in lines):
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (
                _("Jog failed"), message or code_text(grbl_reply_error(text), self.grbl._grbl_grblhal) or status))
        elif message:
            self.app.inform.emit('[WARNING_NOTCL] %s' % message)
        elif status != 'ok':
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Jog failed"), status))

    def _wait_limit_jog(self, op):
        """
        A continuous jog off a limit ends in the alarm again, not in Idle: wait for the board worker, then
        show its messages. The known alarm latches no new recovery.
        """
        while op.port.jogging:
            with self.grbl._grbl_op_lock:
                if not self.grbl._grbl_active_locked(op):
                    return
            time.sleep(0.05)
        with self.grbl._grbl_op_lock:
            if not self.grbl._grbl_active_locked(op):
                return
            text = op.port.read(op.port.in_waiting).decode('utf-8', errors='replace')
            self.grbl._grbl_report_jog_refusal(op, text)
            if self.grbl._grbl_jog_refused_op is not op:
                for line in text.splitlines():
                    if line.startswith('[MSG:'):
                        self.app.inform.emit('[WARNING_NOTCL] %s' % line.strip()[5:].rstrip(']'))
            self.grbl._grbl_failure_locked(op, 'error', text, observe=True)
        self.grbl._grbl_query_status(op, observe=True)

    def _jog_z_reached(self, op, travelz, units):
        """
        :return: True if a fresh status report shows Idle and the work Z at `travelz` (in `units`). Else False,
            with a message unless the operation was stopped.
        """
        # GRBL sends WCO only in some reports, up to 30 apart after a move
        report = self._camera_wait_report(op, True, deadline=4.0)
        if op.cancel.is_set() or op.failed:
            return False
        inches = self.grbl._grbl_report_inches
        position = work_position(report)
        if (position is not None and inches is not None and report['state'].split(':')[0] == 'Idle'
                and position[2] > 0
                and abs(position[2] * grbl_report_scale(units, inches) - travelz)
                <= (0.02 / 25.4 if units == 'IN' else 0.02)):
            return True
        self.app.inform.emit('[ERROR_NOTCL] %s' % _(
            "Jog to origin stopped: Z is not confirmed at the travel height. X and Y were not moved."))
        return False

    # #############################################################################################################
    # Drill-referenced camera calibration
    # #############################################################################################################

    # a fresh report can need a few frames before it carries WCO; the poll stays inside the operation
    CAMERA_REPORT_DEADLINE = 1.5
    CAMERA_REPORT_PAUSE = 0.05

    @staticmethod
    def _report_machine_position(report, last_wco=None):
        """:return: the machine XYZ of a status report, or None; work is never assumed to be machine."""
        if report is None:
            return None
        if 'mpos' in report:
            return report['mpos']
        wco = report.get('wco', last_wco)
        if 'wpos' in report and wco is not None:
            # GRBL reports work position as machine position minus the work offset
            return tuple(m + o for m, o in zip(report['wpos'], wco))
        return None

    @staticmethod
    def _offsets_position(report, offsets_text, wcs):
        """
        The machine XYZ of a status report that was read with `$#`, in report units, or None.

        A WPos report ($10=0) has WCO only now and then. The sum of the `$#` offsets is taken also when it has one:
        2 reads of 1 state must give the same position to the last digit.
        """
        if report is None:
            return None
        if 'mpos' not in report and offsets_text and '[G92:' in offsets_text and '[TLO:' in offsets_text:
            try:
                records = parse_grbl_offsets(offsets_text)
            except ValueError:
                records = {}
            if wcs in records and wcs not in records.get('rotated', {}):
                tlo = records['TLO'] if isinstance(records['TLO'], tuple) else (0.0, 0.0, records['TLO'])
                report = dict(report, wco=tuple(sum(v) for v in zip(records[wcs][:3], records['G92'][:3], tlo[:3])))
        return ToolGCodeSender._report_machine_position(report)

    @staticmethod
    def _fresh_report_wco(report):
        """
        :return: the work offset of THIS report, or None when it does not carry one.

        The report's own WCO wins; otherwise MPos and WPos in the same report give it.
        A cached offset is never substituted: registration must not invent a frame.
        """
        if not isinstance(report, dict):
            return None
        raw = report.get('wco')
        if raw is None and 'mpos' in report and 'wpos' in report:
            try:
                raw = tuple(float(m) - float(w) for m, w in zip(report['mpos'], report['wpos']))
            except (TypeError, ValueError):
                return None
        if raw is None:
            return None
        try:
            wco = tuple(float(value) for value in raw[:2])
        except (TypeError, ValueError):
            return None
        return wco if all(math.isfinite(value) for value in wco) else None

    def _camera_report_scale(self):
        """:return: the factor from the GRBL report units to the application units, or None."""
        inches = self.grbl._grbl_report_inches
        if inches is None or str(self.units).upper() not in ('MM', 'IN'):
            return None
        return grbl_report_scale(self.units, inches)

    def _camera_settings(self):
        """:return: (camera identity, rotation, mirror) of the Camera page."""
        camera_ui = self.ui.camera_widget
        return camera_ui.current_camera_id(), camera_ui.rotation(), camera_ui.mirror()

    def _camera_tolerances(self):
        """:return: (repeatability, viewing Z) limits selected by the user, in application units."""
        camera_ui = self.ui.camera_widget
        return camera_ui.verify_tolerance(), camera_ui.view_tolerance()

    def _camera_preview_usable(self):
        """:return: True only while the camera is delivering current frames."""
        return bool(self.ui.camera_widget.preview_usable())

    def _camera_state_for(self, units, camera_id, rotation, mirror, machine_z=None):
        tolerance, view_tolerance = self._camera_tolerances()
        return self.camera_calibration.state(
            self._camera_session_id, units, camera_id, rotation, mirror, machine_z=machine_z,
            view_tolerance=view_tolerance, tolerance=tolerance)

    def _camera_invalidate_requests(self):
        """A queued camera answer belongs to the old state; a newer request supersedes it."""
        self._camera_request_id += 1
        if self.ui is not None:
            try:
                self.ui.camera_widget.set_busy(False)
            except RuntimeError:
                pass  # the Qt widget was deleted while the application closes

    def _camera_context_changed(self, reason):
        """Tell the registration tab that the machine reference is not the previewed one anymore."""
        try:
            self.camera_context_changed_sig.emit(str(reason))
        except (AttributeError, RuntimeError):
            pass  # a test double or a tool built without the Qt part

    def _on_camera_preview_toggled(self, checked):
        """The Preview button opens the camera pane beside the plot (or shows it); switching it off closes the pane."""
        if checked:
            if self.ui.camera_widget.camera is not None:    # a failed start leaves no camera: no pane
                self.camera_pane.open()
        else:
            self.camera_pane.close()

    def _camera_stop_preview(self):
        pane = self.camera_pane
        if pane is not None:
            pane.close()
        if self.ui is not None:
            try:
                self.ui.camera_widget.stop_preview()
            except (AttributeError, RuntimeError):
                pass

    def _camera_new_session(self, reason=''):
        """A new connection or reference: pending captures and the session verification are old."""
        self._camera_session_id += 1
        self._camera_last_z = None
        self._camera_invalidate_requests()
        self._camera_context_changed(str(reason or 'session'))
        calibration = self.camera_calibration
        if calibration is None:
            # a test double or a tool built without the camera state
            return
        had_pending = calibration.pending_spindle is not None
        was_verified = calibration.verified
        calibration.start_session(self._camera_session_id)
        self._camera_refresh_ui()
        if self.ui is None or self._kept_across_reset:
            return
        camera_ui = self.ui.camera_widget
        if had_pending:
            camera_ui.set_message(_("The session or reference changed. Capture the spindle reference again."), error=True)
        elif was_verified:
            camera_ui.set_message(_("The session or reference changed. Verify the saved calibration again."), error=True)

    def _camera_refresh_ui(self):
        calibration = self.camera_calibration
        if self.ui is None or calibration is None:
            return
        camera_ui = self.ui.camera_widget
        try:
            camera_id, rotation, mirror = self._camera_settings()
            state, reason = self._camera_state_for(
                self.units, camera_id, rotation, mirror, self._camera_last_z)
            camera_ui.set_calibration_state(
                state, reason, calibration.offset, calibration.view_z, calibration.has_calibration)
        except RuntimeError:
            # the Qt widget was deleted while the application closes
            pass

    @staticmethod
    def _camera_reason_text(reason):
        messages = {
            'no_report': _("No fresh status report from the controller."),
            'not_idle': _("The machine must be idle and stationary before a capture."),
            'not_moved': _("The machine did not move since the capture. Jog at least 1 mm (0.04 in) away, then "
                           "center the mark under the camera again."),
            'units_unknown': _("The application units are not known."),
            'report_units_unknown': _("The GRBL report units ($13) are not known. Reconnect."),
            'no_machine_position': _(
                "The status report has neither a machine position nor a current work offset. Try again."),
            'invalid_position': _("The controller reported an invalid position."),
            'no_spindle_reference': _("Capture the spindle reference first."),
            'capture_sequence_changed': _("The camera, orientation or units changed. Capture the sequence again."),
            'no_camera': _("Select a camera before capturing."),
            'not_connected': _("Connect to the controller first."),
            'camera_changed': _("The camera or orientation differs from the saved calibration."),
            'units_changed': _("The units differ from the saved calibration."),
            'view_z_mismatch': _("The camera is not at the calibrated viewing Z."),
            'not_verified_this_session': _("Verify the saved calibration at the marked point first."),
            'repeatability_failed': _("The marked point does not repeat within the tolerance."),
            'tolerance_changed': _("The verification tolerance changed. Verify the saved calibration again."),
            'no_calibration': _("No camera calibration is saved."),
            'no_fresh_z': _("A fresh machine Z is required for a camera measurement."),
            'invalid_tolerance': _("The selected tolerance is not a positive number."),
            'camera_preview_unavailable': _("Start the live camera preview and wait for an image first."),
            'stale_result': _("The camera answer belongs to an older state and was discarded."),
            'no_work_offset': _(
                "The controller did not report the current work offset in time. Try again; if it persists check "
                "that the status report carries WCO."),
            'work_frame_required': _("The camera observation is not in the work frame. Reconnect and observe again."),
        }
        return messages.get(reason, _("The camera operation was refused."))

    def _camera_message(self, text, error=False):
        self.ui.camera_widget.set_message(text, error=error)
        self.app.inform.emit(('[ERROR_NOTCL] ' if error else '[success] ') + text)

    def _camera_fresh_machine_xyz(self, payload):
        """:return: (machine XYZ in application units, None) or (None, reason code)."""
        report = payload.get('report')
        if report is None:
            return None, 'no_report'
        if str(report.get('state', '')).split(':')[0] != 'Idle':
            return None, 'not_idle'
        units = str(payload.get('units', '')).upper()
        if units not in ('MM', 'IN'):
            return None, 'units_unknown'
        inches = payload.get('report_inches')
        if inches is None:
            return None, 'report_units_unknown'
        machine = self._report_machine_position(report)
        if machine is None:
            return None, 'no_machine_position'
        try:
            scale = grbl_report_scale(units, inches)
            machine = tuple(float(value) * scale for value in machine)
        except (TypeError, ValueError):
            return None, 'invalid_position'
        if any(not math.isfinite(value) for value in machine):
            return None, 'invalid_position'
        return machine, None

    def _camera_wait_report(self, op, need_wco, deadline=None):
        """
        A fresh status report from bounded, non-motion polling inside the current operation.

        GRBL omits WCO from most status frames; the frame contract needs 1 report that carries it,
        or one whose MPos and WPos give it. No cached offset is ever substituted.
        Without `need_wco` a report with MPos is enough; a WPos report needs the offset too.
        """
        end = time.monotonic() + (self.CAMERA_REPORT_DEADLINE if deadline is None else deadline)
        last = None
        while True:
            if op.cancel.is_set() or op.failed:
                return None
            remaining = end - time.monotonic()
            if remaining <= 0.0:
                return last
            line = self.grbl._grbl_query_status(op, timeout=min(0.5, remaining))
            if op.cancel.is_set() or op.failed:
                return None
            report = parse_grbl_status_report(line) if line else None
            if report is not None:
                last = report
                if (str(report.get('state', '')).split(':')[0] != 'Idle' or
                        (not need_wco and 'mpos' in report) or self._fresh_report_wco(report) is not None):
                    return report
            time.sleep(min(self.CAMERA_REPORT_PAUSE, max(0.0, end - time.monotonic())))

    def _camera_query(self, role):
        """Ask for a fresh status report; this is a non-motion operation. Returns its request token."""
        camera_id, rotation, mirror = self._camera_settings()
        units = self.units
        report_inches = self.grbl._grbl_report_inches
        session_id = self._camera_session_id
        previous_id = self._camera_request_id
        request_id = previous_id + 1
        self._camera_request_id = request_id
        need_wco = role in ('observe', 'reference')

        def task(op):
            report = self._camera_wait_report(op, need_wco)
            self.camera_capture_sig.emit({
                'role': role, 'report': report, 'session': session_id, 'units': units,
                'report_inches': report_inches, 'camera_id': camera_id, 'rotation': rotation,
                'mirror': mirror, 'wco': None, 'request': request_id,
            })

        if self.grbl._grbl_start_op('camera', task):
            return request_id
        # refused: the answer of the query in flight is still the current one
        self._camera_request_id = previous_id
        return None

    def _camera_not_ready_text(self):
        """Why the port takes no camera query: there is no connection, or an operation runs on it."""
        if self.grbl._grbl_connected:
            return _("The controller is busy or not ready. Try again when the current operation ends.")
        return self._camera_reason_text('not_connected')

    def _camera_capture(self, role):
        camera_ui = self.ui.camera_widget
        if not self.grbl._grbl_port_ready():
            self._camera_message(self._camera_not_ready_text(), error=True)
            return
        if self.grbl._grbl_report_inches is None:
            self._camera_message(self._camera_reason_text('report_units_unknown'), error=True)
            return
        if str(self.units).upper() not in ('MM', 'IN'):
            self._camera_message(self._camera_reason_text('units_unknown'), error=True)
            return
        if not self._camera_settings()[0]:
            self._camera_message(self._camera_reason_text('no_camera'), error=True)
            return
        if role == 'camera' and not self._camera_preview_usable():
            self._camera_message(self._camera_reason_text('camera_preview_unavailable'), error=True)
            return
        camera_ui.set_busy(True)
        if not self._camera_query(role):
            camera_ui.set_busy(False)

    def on_camera_capture_spindle(self):
        self._camera_capture('spindle')

    def on_camera_capture_camera(self):
        self._camera_capture('camera')

    def on_camera_verify(self):
        camera_ui = self.ui.camera_widget
        if not self.grbl._grbl_port_ready():
            self._camera_message(self._camera_not_ready_text(), error=True)
            return
        if not self.camera_calibration.has_calibration:
            self._camera_message(self._camera_reason_text('no_calibration'), error=True)
            return
        if not self._camera_preview_usable():
            self._camera_message(self._camera_reason_text('camera_preview_unavailable'), error=True)
            return
        camera_ui.set_busy(True)
        if not self._camera_query('verify'):
            camera_ui.set_busy(False)

    def on_camera_clear(self):
        self._camera_invalidate_requests()
        self.camera_calibration.reset()
        self._camera_last_z = None
        self.camera_calibration.start_session(self._camera_session_id)
        self.camera_calibration.save(self.app.options)
        self._camera_refresh_ui()
        self._camera_context_changed('calibration')
        self._camera_message(_("Camera calibration cleared."))

    def _camera_settings_changed(self, *args):
        self._camera_invalidate_requests()
        camera_id, rotation, mirror = self._camera_settings()
        self.camera_calibration.settings_changed(camera_id, rotation, mirror)
        self._camera_refresh_ui()
        self._camera_context_changed('camera')

    def _camera_tolerances_changed(self, *args):
        self.ui.camera_widget.remember_settings()
        self.camera_calibration.tolerances_changed(*self._camera_tolerances())
        self._camera_invalidate_requests()
        self._camera_refresh_ui()

    def _camera_preview_available(self, available):
        """A stopped or failed preview cannot support a camera-centered measurement."""
        if not available:
            self._camera_invalidate_requests()

    def _camera_payload_current(self, payload):
        """:return: True only while the answer belongs to this request, session and settings."""
        if not payload or payload.get('request') != self._camera_request_id:
            return False
        if payload.get('session') != self._camera_session_id:
            return False
        if self.grbl._grbl_connected is False:
            return False
        if str(payload.get('units', '')).upper() != str(self.units).upper():
            return False
        if str(payload.get('units', '')).upper() != str(self.app.app_units).upper():
            return False
        if payload.get('report_inches') != self.grbl._grbl_report_inches:
            return False
        camera_id, rotation, mirror = self._camera_settings()
        if (str(payload.get('camera_id', '')) != str(camera_id) or
                int(payload.get('rotation', 0) or 0) != int(rotation) or
                bool(payload.get('mirror', False)) != bool(mirror)):
            return False
        return True

    def _camera_emit_result(self, payload, role, result):
        """Emit a registration answer with the request token, so an old answer can be discarded."""
        if role in ('observe', 'reference') and result.get('ok') and result.get('frame') == 'work':
            result = dict(result)
            if self._profile_unusable():
                # without the profile the design coordinates of the point are not known
                result.update(ok=False, reason='xy_calibration_unsupported')
            profile = active_profile_of(self.app)
            matrix = correction_matrix(profile)
            try:
                # The correction currently used by motion is a linear 2x2 design -> work transform.
                # Never silently ignore a translation or an unsupported calibration representation.
                if matrix is not None and (len(matrix) != 2 or any(len(row) != 2 for row in matrix)
                                           or not all(math.isfinite(float(v)) for row in matrix for v in row)):
                    raise ValueError('unsupported correction')
                point = unmap_point(profile, result['x'], result['y'])
                if not all(math.isfinite(v) for v in point):
                    raise ValueError('invalid correction')
                result['design_x'], result['design_y'] = point
                result['xy_calibration'] = calibration_hash(profile)
            except (TypeError, ValueError, IndexError, KeyError, ZeroDivisionError):
                result.update(ok=False, reason='xy_calibration_unsupported')
        if payload and payload.get('request') is not None:
            result['request'] = payload.get('request')
        if role == 'observe':
            self.camera_observation_sig.emit(result)
        elif role == 'reference':
            self.camera_reference_sig.emit(result)
        else:
            self._camera_message(self._camera_reason_text(result.get('reason')), error=True)
        return result

    def _on_camera_capture(self, payload):
        if not payload or self._kept_across_reset or self.ui is None:
            return      # a new project deleted the widgets
        camera_ui = self.ui.camera_widget
        role = payload.get('role')
        if str(self.app.app_units).upper() != str(self.units).upper():
            self._camera_new_session('units_changed')
        if not self._camera_payload_current(payload):
            if role in ('observe', 'reference'):
                state, _state_reason = self._camera_state_for(self.units, *self._camera_settings())
                self._camera_emit_result(
                    payload, role, {'ok': False, 'state': state, 'reason': 'stale_result'})
            return
        camera_ui.set_busy(False)

        if role in ('camera', 'verify', 'observe') and not self._camera_preview_usable():
            # the preview can stop while the status query is in flight
            if role == 'observe':
                state, _state_reason = self._camera_state_for(self.units, *self._camera_settings())
                self._camera_emit_result(
                    payload, role, {'ok': False, 'state': state, 'reason': 'camera_preview_unavailable'})
            else:
                self._camera_message(self._camera_reason_text('camera_preview_unavailable'), error=True)
            return

        machine, reason = self._camera_fresh_machine_xyz(payload)
        if machine is None:
            if role in ('observe', 'reference'):
                state, _state_reason = self._camera_state_for(
                    str(payload.get('units', self.units)).upper(), *self._camera_settings())
                self._camera_emit_result(
                    payload, role, {'ok': False, 'state': state, 'reason': reason})
                return
            self._camera_message(self._camera_reason_text(reason), error=True)
            return
        units = str(payload.get('units')).upper()
        camera_id = payload.get('camera_id', '')
        rotation = payload.get('rotation', 0)
        mirror = payload.get('mirror', False)
        session_id = payload.get('session')
        tolerance, view_tolerance = self._camera_tolerances()

        if role == 'observe':
            self._publish_camera_observation(payload, machine, tolerance, view_tolerance)
            return

        if role == 'reference':
            self._publish_camera_reference(payload, machine, tolerance, view_tolerance)
            return

        if role == 'verify':
            ok, reason, distance = self.camera_calibration.verify(
                (machine[0], machine[1]), machine[2], units, session_id, camera_id, rotation, mirror,
                tolerance=tolerance, view_tolerance=view_tolerance)
            self._camera_last_z = machine[2]
            self._camera_refresh_ui()
            if ok:
                self._camera_message(_(
                    "Repeatability verified: the predicted spindle position is %.*f %s from the first reference.")
                    % (self.decimals, distance, units))
            else:
                self._camera_message(self._camera_reason_text(reason), error=True)
            return

        ok, reason = self.camera_calibration.capture(
            role, machine, units, session_id, camera_id, rotation, mirror)
        self._camera_last_z = machine[2]
        if not ok:
            self._camera_message(self._camera_reason_text(reason), error=True)
            self._camera_refresh_ui()
            return
        if role == 'camera':
            self.camera_calibration.save(self.app.options)
            self._camera_context_changed('calibration')
            text = _("Calibration saved. Offset X %.*f  Y %.*f, viewing Z %.*f.") % (
                self.decimals, self.camera_calibration.offset[0],
                self.decimals, self.camera_calibration.offset[1],
                self.decimals, self.camera_calibration.view_z)
        else:
            text = _("Spindle reference captured at X %.*f  Y %.*f. Retract, set the camera viewing height "
                     "and center the same mark.") % (
                         self.decimals, machine[0], self.decimals, machine[1])
        self._camera_refresh_ui()
        self._camera_message(text)

    def _publish_camera_observation(self, payload, machine, tolerance, view_tolerance):
        units = str(payload.get('units', self.units)).upper()
        camera_id = payload.get('camera_id', '')
        rotation = payload.get('rotation', 0)
        mirror = payload.get('mirror', False)
        try:
            scale = grbl_report_scale(units, payload.get('report_inches'))
        except (TypeError, ValueError):
            self._camera_emit_result(
                payload, 'observe', {'ok': False, 'state': CAMERA_STALE, 'reason': 'report_units_unknown'})
            return
        raw_wco = self._fresh_report_wco(payload.get('report'))
        if raw_wco is None:
            state, _reason = self._camera_state_for(units, camera_id, rotation, mirror)
            self._camera_emit_result(
                payload, 'observe', {'ok': False, 'state': state, 'reason': 'no_work_offset'})
            return
        wco = (raw_wco[0] * scale, raw_wco[1] * scale)
        result = self.camera_calibration.observe(
            (machine[0], machine[1]), machine[2], units, payload.get('session'),
            camera_id, rotation, mirror, wco=wco, tolerance=tolerance, view_tolerance=view_tolerance)
        self._camera_last_z = machine[2]
        self._camera_emit_result(payload, 'observe', result)

    def _publish_camera_reference(self, payload, machine, tolerance, view_tolerance):
        """A fresh no-motion check that the work frame and the calibration are still the previewed ones."""
        units = str(payload.get('units', self.units)).upper()
        camera_id = payload.get('camera_id', '')
        rotation = payload.get('rotation', 0)
        mirror = payload.get('mirror', False)
        try:
            scale = grbl_report_scale(units, payload.get('report_inches'))
        except (TypeError, ValueError):
            self._camera_emit_result(
                payload, 'reference', {'ok': False, 'state': CAMERA_STALE, 'reason': 'report_units_unknown'})
            return
        raw_wco = self._fresh_report_wco(payload.get('report'))
        if raw_wco is None:
            self._camera_emit_result(
                payload, 'reference',
                {'ok': False, 'state': self._camera_state_for(units, camera_id, rotation, mirror)[0],
                 'reason': 'no_work_offset'})
            return
        wco = (raw_wco[0] * scale, raw_wco[1] * scale)
        result = self.camera_calibration.observe(
            (machine[0], machine[1]), machine[2], units, payload.get('session'),
            camera_id, rotation, mirror, wco=wco, tolerance=tolerance, view_tolerance=view_tolerance)
        self._camera_last_z = machine[2]
        self._camera_emit_result(payload, 'reference', result)

    def request_camera_observation(self):
        """
        Read a fresh stationary machine position (no motion) and emit camera_observation_sig.

        Task 2 (board fiducial registration) connects to camera_observation_sig, calls this while
        the fiducial is centered under the crosshair, and receives the calibrated spindle-equivalent
        position plus the validity state.
        """
        camera_id, rotation, mirror = self._camera_settings()
        # the fresh report decides the viewing Z; a stale last Z must not refuse the request
        state, reason = self._camera_state_for(self.units, camera_id, rotation, mirror)
        if not self.grbl._grbl_port_ready():
            self.camera_observation_sig.emit({'ok': False, 'state': state, 'reason': 'not_connected'})
            return
        if not self.camera_calibration.has_calibration:
            self.camera_observation_sig.emit({'ok': False, 'state': CAMERA_NONE, 'reason': 'no_calibration'})
            return
        if not self._camera_preview_usable():
            self.camera_observation_sig.emit(
                {'ok': False, 'state': state, 'reason': 'camera_preview_unavailable'})
            return
        if self.grbl._grbl_report_inches is None:
            self.camera_observation_sig.emit({'ok': False, 'state': state, 'reason': 'report_units_unknown'})
            return
        if state != 'verified':
            self.camera_observation_sig.emit({'ok': False, 'state': state, 'reason': reason})
            return
        request = self._camera_query('observe')
        if request is None:
            self.camera_observation_sig.emit({'ok': False, 'state': state, 'reason': 'not_connected'})
            return
        self.camera_request_sig.emit('observe', request)

    def request_camera_reference(self):
        """
        Read a fresh stationary reference (no motion) before applying a board registration.

        The answer carries the current work offset, session, units, camera settings and
        calibration identity so a fit made under another reference can not be applied.
        """
        camera_id, rotation, mirror = self._camera_settings()
        state, reason = self._camera_state_for(self.units, camera_id, rotation, mirror)
        if not self.grbl._grbl_port_ready():
            self.camera_reference_sig.emit({'ok': False, 'state': state, 'reason': 'not_connected'})
            return
        if not self.camera_calibration.has_calibration:
            self.camera_reference_sig.emit({'ok': False, 'state': CAMERA_NONE, 'reason': 'no_calibration'})
            return
        if self.grbl._grbl_report_inches is None:
            self.camera_reference_sig.emit({'ok': False, 'state': state, 'reason': 'report_units_unknown'})
            return
        if state != 'verified':
            self.camera_reference_sig.emit({'ok': False, 'state': state, 'reason': reason})
            return
        request = self._camera_query('reference')
        if request is None:
            self.camera_reference_sig.emit({'ok': False, 'state': state, 'reason': 'not_connected'})
            return
        self.camera_request_sig.emit('reference', request)

    # ------------------------------------------------------------------
    # Calibrated manual tool change (GRBL fixed or removable touchplate)
    # ------------------------------------------------------------------
    def _toolchange_ui(self):
        return self.ui.toolchange_widget if self.ui is not None else None

    def _toolchange_mode(self):
        return plate_mode(self.app.options)

    def _toolchange_settings(self):
        return ToolChangeSettings.from_options(self.app.options, units=str(self.units).upper())

    def _toolchange_map_state(self, units):
        """
        :return: None if no height map is present, else {'ok', 'reason', 'frame'}.
            A map is provably usable when it was probed in this application, bound to a
            known frame, complete, and in the application units. An imported map or a
            map without a bound frame has no verified provenance and is refused.
        """
        frame = self.levelling._al_map_frame
        valid = bool(self.levelling.al_heights_valid)
        imported = bool(self.levelling._al_map_imported)
        if not valid and frame is None and not imported:
            return None
        if not valid or not self.levelling._height_map_is_complete():
            return {'ok': False, 'reason': 'map_incomplete', 'frame': frame}
        if imported or frame is None:
            return {'ok': False, 'reason': 'map_provenance', 'frame': frame}
        if str(self.levelling._al_data_units or '').upper() != str(units).upper():
            return {'ok': False, 'reason': 'map_units', 'frame': frame}
        try:
            if (len(frame) != 3 or len(frame[1]) != 3 or
                    not all(math.isfinite(float(value)) for value in frame[1])):
                raise ValueError('invalid frame')
        except (TypeError, ValueError):
            return {'ok': False, 'reason': 'map_provenance', 'frame': None}
        return {'ok': True, 'reason': None, 'frame': frame}

    @staticmethod
    def _toolchange_frame_epsilon(report_inches, scale):
        return 2.0 * (0.0001 if report_inches else 0.001) * scale + 0.00005

    def _toolchange_map_matches_reference(self, frame, reference, units):
        """Compare a bound map frame (raw report units) with the fixed-plate reference (app units)."""
        if not frame or not reference or 'report_inches' not in reference:
            return False
        report_inches = bool(frame[2])
        if str(frame[0]) != str(reference.get('wcs')):
            return False
        if reference['report_inches'] is None or report_inches != bool(reference['report_inches']):
            return False
        scale = grbl_report_scale(units, report_inches)
        epsilon = self._toolchange_frame_epsilon(report_inches, scale)
        return all(abs(float(raw) * scale - float(reference[key])) <= epsilon
                   for raw, key in zip(frame[1], ('offset_x', 'offset_y', 'offset_z')))

    @staticmethod
    def _toolchange_map_matches_live(frame, map_frame):
        """Compare a bound map frame (raw report units) with a fresh _toolchange_frame()."""
        if not map_frame or frame is None:
            return False
        if str(map_frame[0]) != str(frame['wcs']) or bool(map_frame[2]) != bool(frame['report_inches']):
            return False
        return all(abs(float(raw) * frame['scale'] - app) <= frame['epsilon']
                   for raw, app in zip(map_frame[1], frame['offset']))

    def _toolchange_map_unchanged(self, context):
        """The map captured when the operation started must not change under it."""
        return (self.levelling._al_map_frame == context.get('map_frame') and
                bool(self.levelling._al_map_imported) == context.get('map_imported') and
                bool(self.levelling.al_heights_valid) == context.get('map_heights_valid') and
                self.levelling._al_generation == context.get('map_generation') and
                self.levelling._al_data_units == context.get('map_units'))

    def _toolchange_invalidate_map(self, frame=None):
        """Retire the height map (and the levelled job) when its frame can not be proven."""
        current = self.levelling._al_map_frame
        if frame is not None and current != frame:
            return False
        if (current is None and not self.levelling.al_heights_valid
                and not self.levelling._al_map_imported):
            return False
        self.levelling.al_heights_valid = False
        self.levelling._al_map_frame = None
        self.levelling._al_map_imported = False
        self.job_map_generation = None
        self.levelling._al_bump_generation()
        self.levelling._invalidate_start_requests()
        try:
            self._update_3d_height_map()
        except (AttributeError, RuntimeError):
            pass  # the Qt view was deleted while the application closes
        return True

    def _toolchange_reconcile_map(self, old_offset_z, new_offset_z, manual=False):
        """
        Bind the map to a verified fixed-reference tool correction. The surface contact
        and WCS move by the same tool-length delta: board work heights stay unchanged.

        :param manual: the operator set the new Z zero on the board at a tool change pause (no plate mode needed).
        """
        frame = self.levelling._al_map_frame
        if frame is None or not self.levelling.al_heights_valid:
            return False
        if not manual and self._toolchange_mode() != PLATE_FIXED:
            self._toolchange_invalidate_map(frame)
            return False
        units = str(self.units).upper()
        try:
            delta = float(new_offset_z) - float(old_offset_z)
            scale = grbl_report_scale(units, bool(frame[2]))
            if not math.isfinite(delta) or not math.isfinite(scale) or scale <= 0.0:
                raise ValueError('invalid offset')
        except (TypeError, ValueError):
            self._toolchange_invalidate_map(frame)
            return False
        heights = self.levelling.al_voronoi_geo_storage or {}
        if not heights or any(
                not isinstance(value.get('height'), (int, float)) or
                not math.isfinite(float(value['height'])) for value in heights.values()):
            self._toolchange_invalidate_map(frame)
            return False
        new_frame = (frame[0], (frame[1][0], frame[1][1], frame[1][2] + delta / scale), bool(frame[2]))
        self.levelling._al_map_frame = new_frame
        # the job and a tool change pause that were bound to this map stay bound to the map that Apply kept
        job_bound = self.job_map_generation is not None
        pause = self._tool_pause
        pause_bound = (pause is not None and pause.map_generation is not None and
                       pause.map_generation == self.job_map_generation and pause.map_frame == frame)
        self.job_map_generation = None
        self.levelling._al_bump_generation()
        if job_bound:
            self.job_map_generation = self.levelling._al_generation
        if pause_bound:
            pause.map_generation, pause.map_frame = self.levelling._al_generation, new_frame
        self.levelling._invalidate_start_requests()
        try:
            self._update_3d_height_map()
        except (AttributeError, RuntimeError):
            pass  # the Qt view was deleted while the application closes
        return True

    def _toolchange_message(self, text, error=False):
        ui = self._toolchange_ui()
        if ui is not None:
            try:
                ui.set_message(text, error=error)
            except (AttributeError, RuntimeError):
                pass

    def _toolchange_refresh_ui(self, message='', error=False):
        ui = self._toolchange_ui()
        measurement = self.toolchange
        if ui is None or measurement is None:
            return
        try:
            ui.set_mode(self._toolchange_mode(), self._toolchange_settings() is not None)
            ui.set_connected(self.grbl._grbl_port_ready())
            ui.set_busy(self._toolchange_busy)
            ui.set_state(measurement.state())
            if message:
                ui.set_message(message, error=error)
        except (AttributeError, RuntimeError):
            pass  # the Qt widget was deleted while the application closes

    def _clear_tool_pause(self):
        """Stop, Reset and disconnect end a host tool change pause (GUI thread): the banner goes too."""
        if self._tool_pause is None:
            return
        self._tool_pause = None
        if self.grbl._grbl_recovery is None:
            self.ui.status_strip.set_recovery(None)

    def _tool_pause_text(self):
        """The banner of a host tool change pause."""
        tool = self._tool_pause.tool
        if tool is None:
            return _("Tool change. Change the tool, set Z, then press Resume.")
        return _("Tool change: T%s. Change the tool, set Z, then press Resume.") % tool

    def _toolchange_new_session(self, reason='', keep_map=False):
        """Connect, disconnect, reset or home: a fixed reference and a measurement are old."""
        was_busy = self._toolchange_busy
        map_frame = self.levelling._al_map_frame
        self._toolchange_session_id += 1
        self._toolchange_request_id += 1
        self._toolchange_busy = False
        self._toolchange_action = None
        measurement = self.toolchange
        if measurement is not None:
            measurement.start_session(self._toolchange_session_id)
        invalidated = False
        has_map = (map_frame is not None or bool(self.levelling.al_heights_valid)
                   or bool(self.levelling._al_map_imported))
        if has_map and not keep_map and (was_busy or reason in ('zero', 'disconnect', 'reset')):
            invalidated = self._toolchange_invalidate_map()
        if reason:
            text = _("The machine session changed. Measure the tool or calibrate the plate again.")
            if invalidated:
                text += ' ' + _("The active height map was invalidated. Probe it again.")
            self._toolchange_refresh_ui(text, error=True)

    def _toolchange_settings_changed(self):
        measurement = self.toolchange
        if measurement is None:
            return
        changed = measurement.configure(self._toolchange_mode(), self._toolchange_settings())
        if measurement.units is not None and measurement.units != str(self.app.app_units).upper():
            changed = True
        if changed:
            if self._toolchange_busy:
                self._hold_now()
            self._toolchange_new_session()
        message = ''
        if changed and measurement.session is not None:
            message = _("The tool-change mode or its settings changed. Measure the tool again.")
        self._toolchange_refresh_ui(message, error=bool(message))

    def _toolchange_reason_text(self, reason):
        return {
            'not_idle': _("GRBL must be Idle before a tool-change measurement."),
            'unknown_units': _("GRBL did not report setting $13 (report units). The probe was not started."),
            'modes_not_confirmed': _("The units, G90 or G94 were not confirmed by GRBL. The probe was not started."),
            'report_units_unknown': _("The GRBL report units are not known. Reconnect, then try again."),
            'unsupported_offsets': _(
                "An active G92 offset or tool length offset is set. Clear it before a calibrated tool change."),
            'invalid_frame': _("The active work coordinate system could not be read."),
            'already_triggered': _("The probe was already touching at the start. Raise the tool and try again."),
            'probe_failed': _("The probe did not reach the plate inside the configured distance."),
            'probe_invalid': _("The probe result was not plausible. The work offset was not changed."),
            'retract_failed': _("The Z retract could not be verified. No coordinate was changed."),
            'frame_changed': _("The coordinate frame changed. Check the work offset before continuing."),
            'apply_not_verified': _("GRBL did not confirm and report the new work offset. Check the value."),
            'plate_moved': _("The plate was probed too far from the fixed reference position."),
            'stale_reference': _("The fixed plate reference is from an older session. Calibrate it again."),
            'stale_measurement': _("The measurement is from an older session. Measure the tool again."),
            'no_reference': _("Calibrate the fixed plate with the reference tool first."),
            'no_measurement': _("Measure the installed tool first."),
            'settings_changed': _("The tool-change settings changed. Measure the tool again."),
            'cancelled': _("The tool-change operation was stopped."),
            'invalid_position': _("The reported position is invalid. Check the work offset before continuing."),
            'no_report': _("GRBL did not send a fresh position report. The probe was not started."),
            'timeout': _("The tool-change operation timed out. Follow the GRBL recovery message."),
            'port_error': _("The serial port failed. Check the work offset before continuing."),
            'spindle_active': _("Stop the spindle before measuring a tool."),
            'map_incomplete': _("The height map is incomplete or its heights were invalidated. Probe the map again."),
            'map_provenance': _(
                "The height map has no verified machine frame (an imported map, or one made before its frame "
                "was recorded). It can not be used for a calibrated tool change. Probe the map again."),
            'map_units': _("The units of the height map do not match the project units. Probe the map again."),
            'map_removable': _(
                "A removable plate can reset the board origin and can not preserve an active height map. "
                "Clear the map, set the board Z zero, then probe the map again."),
            'map_reference': _(
                "The height map was made in another WCS or work offset than the fixed plate reference. "
                "Calibrate the plate and probe the map again in the same reference."),
        }.get(reason, _("The tool-change operation failed: %s") % reason)

    def _toolchange_ready(self):
        """:return: (mode, settings), or None after showing why the operation can not start."""
        self._toolchange_settings_changed()
        mode = self._toolchange_mode()
        settings = self._toolchange_settings()
        if mode == PLATE_NONE:
            self._toolchange_message(_("Calibrated tool-change measurement is disabled in Preferences."), error=True)
            return None
        if settings is None:
            self._toolchange_message(
                _("The tool-change settings are invalid. Use finite, positive probe limits."), error=True)
            return None
        if not self.grbl._grbl_port_ready():
            self._toolchange_message(_("Not connected to a controller."), error=True)
            return None
        if self._ecut_without_probe():
            self._toolchange_message(
                _("Calibrated tool-change measurement needs an E-Cut with probing switched on."), error=True)
            return None
        if (str(self.units).upper() not in ('MM', 'IN') or
                str(self.app.app_units).upper() != str(self.units).upper()):
            self._toolchange_message(_("The application units are not known."), error=True)
            return None
        units = str(self.units).upper()
        map_state = self._toolchange_map_state(units)
        if map_state is not None and not map_state['ok']:
            self._toolchange_message(self._toolchange_reason_text(map_state['reason']), error=True)
            return None
        if map_state is not None and mode == PLATE_REMOVABLE:
            self._toolchange_message(self._toolchange_reason_text('map_removable'), error=True)
            return None
        measurement = self.toolchange
        if (map_state is not None and mode == PLATE_FIXED and measurement is not None and
                measurement.reference is not None and
                not self._toolchange_map_matches_reference(map_state['frame'], measurement.reference, units)):
            self._toolchange_message(self._toolchange_reason_text('map_reference'), error=True)
            return None
        if self._toolchange_busy:
            self._toolchange_message(_("A tool-change operation is already running."), error=True)
            return None
        return mode, settings

    def _ecut_without_probe(self):
        """True for an E-Cut port that does not report the probe capability (probing is switched off)."""
        return (self._ecut_settings_capable(self.grbl.grbl_ser_port) and
                (self.grbl._grbl_caps or {}).get('probe') is not True)

    def on_toolchange_calibrate(self):
        if self._action_ok('probe'):
            self._toolchange_start('reference')

    def on_toolchange_measure(self):
        if self._action_ok('probe'):
            self._toolchange_start('measure')

    def _toolchange_start(self, action):
        if (self.grbl._grbl_caps or {}).get('probe') is False:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The controller has no probe input. Probing is unavailable."))
            return
        ready = self._toolchange_ready()
        if ready is None:
            return
        mode, settings = ready
        measurement = self.toolchange
        measurement.configure(mode, settings)
        if action == 'reference' and mode != PLATE_FIXED:
            return
        if action == 'measure' and mode == PLATE_FIXED and measurement.reference is None:
            self._toolchange_message(_("Calibrate the fixed plate with the reference tool first."), error=True)
            return
        reference = dict(measurement.reference) if action == 'measure' and measurement.reference else None
        # A refused operation gives an applied correction back. A pending measurement is not restored:
        # the operator can have changed the tool.
        applied = measurement.measurement if measurement.applied else None
        removed = measurement.plate_removed
        measurement.measurement = None
        measurement.applied = False
        measurement.plate_removed = False
        units = str(self.units).upper()
        session = self._toolchange_session_id
        request = self._toolchange_request_id + 1
        self._toolchange_request_id = request
        self._toolchange_busy = True
        self._toolchange_action = action
        context = self._toolchange_context(mode, settings, units, session, request)
        ui = self._toolchange_ui()
        if ui is not None:
            ui.set_busy(True)
            ui.set_message(_("Probing the plate..."))

        def task(op):
            payload = self._toolchange_probe_worker(op, settings, context, reference)
            payload.update({'kind': 'toolchange', 'action': action, 'request': request,
                            'mode': mode, 'session': session, 'units': units,
                            'settings': context['settings'], 'generation': op.safety_generation,
                            'map_frame': context.get('map_frame'), 'applied_before': applied})
            self.toolchange_result_sig.emit(payload)
            return False  # the worker already verified Idle, including on its success path

        plate_before = self._plate_on_board
        if mode == PLATE_REMOVABLE:
            # from here on the plate lies on the board, also when the probe fails or is stopped
            self._plate_on_board = True
        if not self.grbl._grbl_start_op('tool change', task, motion=True):
            self._plate_on_board = plate_before
            if applied is not None:
                measurement.measurement, measurement.applied, measurement.plate_removed = applied, True, removed
            self._toolchange_busy = False
            self._toolchange_action = None
            if ui is not None:
                ui.set_busy(False)

    def _toolchange_context(self, mode, settings, units, session, request):
        return {'mode': mode, 'settings': settings.signature(), 'units': units, 'session': session,
                'request': request, 'port': self.grbl.grbl_ser_port,
                'stored_units': self.app.options.get('tools_grbl_toolchange_units', 'MM'),
                'map_frame': self.levelling._al_map_frame,
                'map_imported': bool(self.levelling._al_map_imported),
                'map_heights_valid': bool(self.levelling.al_heights_valid),
                'map_generation': self.levelling._al_generation,
                'map_units': self.levelling._al_data_units}

    def _toolchange_guard(self, op, context):
        """No widgets: also used under the transaction's Stop lock immediately before a write."""
        settings = self._toolchange_settings()
        if (op.cancel.is_set() or op.failed or self.grbl._grbl_op is not op or
                context['port'] is not self.grbl.grbl_ser_port or not self.grbl._grbl_connected or
                context['request'] != self._toolchange_request_id or
                context['session'] != self._toolchange_session_id or
                context['mode'] != self._toolchange_mode() or settings is None or
                context['settings'] != settings.signature() or
                context['stored_units'] != self.app.options.get('tools_grbl_toolchange_units', 'MM') or
                context['units'] != str(self.units).upper() or
                context['units'] != str(self.app.app_units).upper() or
                not self._toolchange_map_unchanged(context) or
                self._ecut_without_probe()):
            raise _GrblProbeAbort('', '', 'cancelled')

    def _toolchange_check_job_wcs(self, active_wcs):
        # a plate sets the Z of 1 offset and then reports the job ready: it must be the offset that Resume restores
        other = self._tool_pause_wcs(active_wcs)
        if other is not None:
            raise _GrblProbeAbort('$G', self._tool_pause_wcs_text(other[0], active_wcs), 'job_wcs')

    def _toolchange_step(self, op, context, command, timeout=10.0):
        guard = lambda: self._toolchange_guard(op, context)
        text, status = self.grbl._grbl_transact(op, command, timeout=timeout, guard=guard)
        if status != 'ok':
            raise _GrblProbeAbort(command, text, status)
        guard()
        return text

    def _toolchange_recovery(self, op):
        with self.grbl._grbl_op_lock:
            # An old worker must not hold a replacement session's operation.
            self.grbl._grbl_failure_locked(op, 'probe_invalid')

    def _toolchange_frame(self, op, context, expected=None, position=None, probe_clear=False, start=None, feed=0.0):
        """
        Fresh modal, offset and coherent full XYZ status evidence, never cached WCO.

        :param start: the machine position before the probe; with `position` (the contact) it lets an E-Cut
            port stand anywhere between the contact and the start on Z
        :param feed: the probe feed (units per minute); with `start` it limits the Z travel past the contact
        """
        step = lambda command: self._toolchange_step(op, context, command)
        setup = step('$$')
        report_setting = parse_grbl_setting(setup, 13)
        if report_setting not in (0.0, 1.0):
            raise _GrblProbeAbort('$$', '', 'unknown_units')
        units = context['units']
        scale = grbl_report_scale(units, report_setting == 1.0)
        # Stock GRBL prints .001 mm or .0001 inch; allow two report quanta plus command rounding.
        epsilon = 2.0 * (0.0001 if report_setting else 0.001) * scale + 0.00005
        gc = step('$G')
        words = gc.replace('[GC:', '').replace(']', '').split()
        if 'M5' not in words or any(word in words for word in ('M3', 'M4')):
            raise _GrblProbeAbort('$G', gc, 'spindle_active')
        if 'G43.1' in words:
            raise _GrblProbeAbort('$G', gc, 'unsupported_offsets')
        units_cmd = 'G20' if units == 'IN' else 'G21'
        if (not grbl_modes_confirmed(gc, units_cmd) or
                any(word in words for word in ('G91', 'G93', 'G21' if units == 'IN' else 'G20'))):
            raise _GrblProbeAbort('$G', gc, 'modes_not_confirmed')
        wcs = parse_grbl_active_wcs(gc)
        offset_text = step('$#')
        offsets = parse_grbl_offsets(offset_text)
        if '[G92:' not in offset_text or '[TLO:' not in offset_text:
            raise _GrblProbeAbort('$#', '', 'invalid_frame')
        if wcs not in offsets or wcs in offsets.get('rotated', {}):
            raise _GrblProbeAbort('$#', '', 'invalid_frame')
        tlo = offsets['TLO']
        if (any(value != 0.0 for value in offsets['G92']) or
                any(value != 0.0 for value in (tlo if isinstance(tlo, tuple) else (tlo,)))):
            raise _GrblProbeAbort('$#', '', 'unsupported_offsets')
        offset = tuple(value * scale for value in offsets[wcs])
        if any(not math.isfinite(value) for value in offset):
            raise _GrblProbeAbort('$#', '', 'invalid_position')
        if expected is not None and (wcs != expected['wcs'] or
                bool(report_setting) != expected['report_inches'] or
                any(abs(a - b) > epsilon for a, b in zip(offset, expected['offset']))):
            raise _GrblProbeAbort('$#', '', 'frame_changed')
        end = time.monotonic() + self.CAMERA_REPORT_DEADLINE
        while True:
            self._toolchange_guard(op, context)
            report = parse_grbl_status_report(self.grbl._grbl_query_status(op))
            self._toolchange_guard(op, context)
            if report is None:
                raise _GrblProbeAbort('?', '', 'no_report')
            if report.get('state') != 'Idle':
                raise _GrblProbeAbort('?', '', 'not_idle')
            wco = report.get('wco')
            if wco is None and 'mpos' in report and 'wpos' in report:
                wco = tuple(m - w for m, w in zip(report['mpos'], report['wpos']))
            if wco is not None and len(wco) >= 3:
                wco = wco[:3]
                break
            if time.monotonic() >= end:
                raise _GrblProbeAbort('?', '', 'no_report')
            time.sleep(self.CAMERA_REPORT_PAUSE)
        machine = self._report_machine_position(report)
        if machine is None or any(abs(a * scale - b) > epsilon for a, b in zip(wco, offset)):
            raise _GrblProbeAbort('?', '', 'invalid_position')
        machine = tuple(value * scale for value in machine[:3])
        if any(not math.isfinite(value) for value in machine):
            raise _GrblProbeAbort('?', '', 'invalid_position')
        if 'wpos' in report and any(abs(m - w * scale - o) > epsilon for m, w, o in
                                    zip(machine, report['wpos'], offset)):
            raise _GrblProbeAbort('?', '', 'invalid_position')
        if position is not None:
            if start is not None and self._ecut_settings_capable(self.grbl.grbl_ser_port):
                # E-Cut retracts on its own after the contact: the live position lies from the contact back to
                # the start on the probed axis (1 count = 0.001 mm), and on the other axes at the contact
                tolerance = 0.001 / (25.4 if units == 'IN' else 1.0) + 1e-9
                within = all(abs(a - b) <= tolerance for a, b in zip(machine[:2], position[:2]))
                low, high = sorted((position[2], start[2]))
                within = within and low - tolerance <= machine[2] <= high + tolerance
            else:
                overshoot = 0.0
                accel = parse_grbl_setting(setup, 122)      # mm/s^2
                if start is not None and accel is not None and accel > 0.0:
                    # GRBL takes PRB at the trigger and then decelerates: it stops below the contact. The
                    # 0.1 s covers the motion that was already prepared at the trigger.
                    mm = 25.4 if units == 'IN' else 1.0
                    speed = feed * mm / 60.0
                    overshoot = (speed * speed / (2.0 * accel) + speed * 0.1) / mm
                within = all(abs(a - b) <= epsilon for a, b in zip(machine[:2], position[:2]))
                within = within and position[2] - overshoot - epsilon <= machine[2] <= position[2] + epsilon
            if not within:
                raise _GrblProbeAbort('?', '', 'invalid_position')
        if probe_clear and 'P' in report.get('pins', ''):
            raise _GrblProbeAbort('?', '', 'already_triggered')
        return {'wcs': wcs, 'offset': offset, 'machine': machine,
                'report_inches': bool(report_setting), 'scale': scale, 'epsilon': epsilon}

    def _toolchange_force_modes(self, step, units, changed):
        """
        Send the units of the measurement, G90 and G94.

        :param changed: a list; it gets the modal words that these commands replace, to restore them later
        :return: False if the feed is not among them: a probe then leaves its own feed as the modal F
        """
        gc = step('$G')
        units_cmd = 'G20' if units == 'IN' else 'G21'
        reports = re.findall(r'\[GC:([^\]]*)\]', gc)
        if len(reports) != 1:
            raise _GrblProbeAbort('$G', gc, 'invalid_frame')
        words = reports[0].upper().split()
        if 'M5' not in words or any(word in words for word in ('M3', 'M4')):
            raise _GrblProbeAbort('$G', gc, 'spindle_active')
        feeds = [word for word in words if word.startswith('F')]
        motion = [word for word in words if re.fullmatch(r'G(?:0?[0123]|38\.\d|8\d)', word)]
        if (len(motion) != 1 or motion[0] not in ('G0', 'G00', 'G1', 'G01') or
                len(feeds) != 1 or not re.fullmatch(r'F(?:\d+\.?\d*|\.\d+)', feeds[0]) or
                sum(word in ('G20', 'G21') for word in words) != 1 or
                sum(word in ('G90', 'G91') for word in words) != 1 or
                sum(word in ('G93', 'G94') for word in words) != 1 or 'G95' in words):
            raise _GrblProbeAbort('$G', gc, 'invalid_frame')
        # A nonzero $G feed cannot safely be replayed verbatim across different
        # report and program units (controller variants differ in their scaling).
        replay = True
        if float(feeds[0][1:]) != 0.0:
            report_setting = parse_grbl_setting(step('$$'), 13)
            if report_setting not in (0.0, 1.0):
                raise _GrblProbeAbort('$$', '', 'unknown_units')
            replay = bool(report_setting) == ('G20' in words)
        changed.extend(word for word in words if word in ('G20', 'G21') and word != units_cmd)
        changed.extend(word for word in ('G91', 'G93') if word in words)
        restore = (['G1'] if motion[0] in ('G1', 'G01') else []) + ([feeds[0]] if replay else [])
        if restore:
            changed.append(' '.join(restore))
        for command in (units_cmd, 'G90', 'G94'):
            step(command)
        return replay

    def _toolchange_restore_refused(self, op, step, status, text, changed):
        """
        A refusal before the first motion: put the saved modes back. `changed` is emptied when GRBL confirmed
        each word. Nothing is written after a Stop, an alarm, a port error or a time limit, or when the
        controller is not Idle.
        """
        if (status in ('cancelled', 'timeout', 'port_error', 'not_idle') or 'alarm' in (text or '').lower() or
                op.failed or self.grbl._grbl_recovery is not None):
            return
        try:
            if status == 'error' and self.grbl._grbl_error_block(op, text):
                step('')
            for word in changed:
                step(word)
        except _GrblProbeAbort:
            return
        changed.clear()

    @staticmethod
    def _toolchange_modes_forced(changed):
        # Feed and motion are saved even when the setup commands change nothing.
        return any(word in ('G20', 'G21', 'G91', 'G93') for word in changed)

    def _toolchange_modes_warning(self, changed):
        if changed:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The original units, distance, motion mode or feed may not have been restored. "
                "Reset GRBL before relying on its modal state."))

    def _toolchange_probe_worker(self, op, settings, context, reference):
        """Bounded probe; a worker thread that reads no widgets. Returns a result payload."""
        evidence = {'ok': False, 'reason': 'probe_invalid'}
        motion_started = False
        changed_modes = []
        step = lambda command, timeout=10.0: self._toolchange_step(op, context, command, timeout)
        try:
            self._toolchange_guard(op, context)
            initial = parse_grbl_status_report(self.grbl._grbl_query_status(op))
            state = initial and initial['state']
            if state != 'Idle':
                raise _GrblProbeAbort('?', state or _("no answer"), 'not_idle')
            if 'P' in initial.get('pins', ''):
                raise _GrblProbeAbort('?', '', 'already_triggered')
            feed_restored = self._toolchange_force_modes(step, context['units'], changed_modes)
            step('G4 P0', timeout=10.0)
            frame = self._toolchange_frame(op, context, probe_clear=True)
            machine, offset = frame['machine'], frame['offset']
            # the reference of a fixed plate sets no work Z
            if context['mode'] == PLATE_REMOVABLE or reference is not None:
                self._toolchange_check_job_wcs(frame['wcs'])
            if (context.get('map_frame') is not None and
                    not self._toolchange_map_matches_live(frame, context['map_frame'])):
                raise _GrblProbeAbort('$#', '', 'frame_changed')
            if reference is not None:
                if (reference.get('report_inches') != frame['report_inches'] or
                        reference['wcs'] != frame['wcs'] or any(abs(a - reference[k]) > frame['epsilon']
                        for a, k in zip(offset, ('offset_x', 'offset_y', 'offset_z')))):
                    raise _GrblProbeAbort('$#', '', 'frame_changed')
                if math.hypot(machine[0] - offset[0] - reference['x'],
                              machine[1] - offset[1] - reference['y']) > settings.xy_tolerance:
                    raise _GrblProbeAbort('?', '', 'plate_moved')
            start_work_z = machine[2] - offset[2]
            target = probe_target(start_work_z, settings)
            timeout = probe_timeout_s(start_work_z, target, settings.probe_feed)
            if not all(math.isfinite(value) for value in (start_work_z, target, timeout)):
                raise _GrblProbeAbort('', '', 'probe_invalid')
            probe_cmd = 'G38.2 Z{0:.4f} F{1:.4f}'.format(target, settings.probe_feed)
            if (float('%.4f' % target) >= start_work_z - frame['epsilon'] or
                    float('%.4f' % settings.probe_feed) <= 0.0):
                raise _GrblProbeAbort('', '', 'probe_invalid')
            motion_started = True
            text = step(probe_cmd, timeout=timeout)
            try:
                results = parse_grbl_probe_output(text)
            except ValueError:
                if ':0]' in (text or ''):
                    raise _GrblProbeAbort(probe_cmd, text, 'probe_failed')
                raise _GrblProbeAbort(probe_cmd, text, 'probe_invalid')
            if len(results) != 1:
                raise _GrblProbeAbort(probe_cmd, text, 'probe_invalid')

            contact_machine = tuple(float(value) * frame['scale'] for value in results[0])
            contact_work = (contact_machine[0] - offset[0], contact_machine[1] - offset[1],
                            contact_machine[2] - offset[2])
            start_xy = (machine[0] - offset[0], machine[1] - offset[1])
            ok, reason = check_contact(start_work_z, target, contact_work[2],
                                       (contact_work[0], contact_work[1]), start_xy, epsilon=frame['epsilon'])
            if not ok:
                raise _GrblProbeAbort(
                    probe_cmd, text, 'probe_failed' if reason == 'already_triggered' else 'probe_invalid')

            self._toolchange_frame(op, context, expected=frame, position=contact_machine, start=machine,
                                   feed=settings.probe_feed)
            lift = Decimal(str(contact_work[2])) + Decimal(str(settings.clearance))
            capped = min(Decimal(str(start_work_z)), lift)
            retract_z = float(capped.quantize(Decimal('0.0001'), rounding=ROUND_FLOOR))
            if retract_z <= contact_work[2]:
                raise _GrblProbeAbort(probe_cmd, text, 'probe_invalid')
            # Never lift above the known starting height, even for an oversized clearance.
            step('G0 Z%.4f' % retract_z)
            step('G4 P0', timeout=10.0)
            self._toolchange_frame(op, context, expected=frame, probe_clear=True,
                                   position=(machine[0], machine[1], retract_z + offset[2]))
            for word in changed_modes:
                step(word)
            if not feed_restored:
                self.app.inform.emit('[WARNING_NOTCL] %s' % _("The feed was not restored."))
            return dict(evidence, ok=True, reason='ok',
                        contact_machine=contact_machine, contact_machine_z=contact_machine[2],
                        contact_xy=(contact_work[0], contact_work[1]),
                        offset_z=offset[2], offset_x=offset[0], offset_y=offset[1],
                        wcs=frame['wcs'], report_inches=frame['report_inches'])
        except _GrblProbeAbort as abort:
            # Recovery never retracts: failure means the frame/physical position may be unknown.
            if not motion_started:
                self._toolchange_restore_refused(op, step, abort.status, abort.text, changed_modes)
            refused = self._toolchange_refused(op, abort.status, motion_started or
                                               self._toolchange_modes_forced(changed_modes))
            if not refused and (abort.status in ('cancelled', 'timeout', 'probe_invalid', 'port_error',
                                                 'probe_failed') or 'alarm' in (abort.text or '').lower()):
                self.grbl._grbl_handle_abort(op, abort, None, False)
                self._toolchange_recovery(op)
            else:
                if not refused:
                    self._toolchange_recovery(op)
                self._toolchange_abort_message(abort)
            self._toolchange_modes_warning(changed_modes)
            return dict(evidence, reason=abort.status, refused=refused, map_may_be_stale=bool(motion_started),
                        message=abort.text if abort.status == 'job_wcs' else None)
        except (ValueError, TypeError, KeyError, OSError, serial.SerialException) as error:
            status = 'port_error' if isinstance(error, OSError) else 'invalid_frame'
            if not motion_started:
                self._toolchange_restore_refused(op, step, status, '', changed_modes)
            refused = self._toolchange_refused(op, status, motion_started or
                                               self._toolchange_modes_forced(changed_modes))
            if refused:
                self.app.inform.emit('[ERROR_NOTCL] %s' % self._toolchange_reason_text(status))
            else:
                self._toolchange_recovery(op)
            self._toolchange_modes_warning(changed_modes)
            return dict(evidence, reason=status if refused else 'probe_invalid', refused=refused,
                        map_may_be_stale=bool(motion_started))

    def _toolchange_refused(self, op, status, motion_started):
        """True when nothing moved and the controller state is known: the failure then latches nothing."""
        return (not motion_started and status not in ('timeout', 'port_error') and
                not op.failed and self.grbl._grbl_recovery is None)

    def _toolchange_abort_message(self, abort):
        if abort.status == 'error':
            text = '%s: %s -> %s' % (_("GRBL refused a command"), abort.command,
                                     grbl_reply_error(abort.text) or abort.text)
        elif abort.status == 'job_wcs':
            text = abort.text
        else:
            text = self._toolchange_reason_text(abort.status)
        if self.grbl._grbl_recovery is not None:
            text += ' ' + self.grbl._grbl_recovery_text()
        self.app.inform.emit('[ERROR_NOTCL] %s' % text)

    def on_toolchange_apply(self):
        ready = self._toolchange_ready()
        if ready is None:
            return
        mode, settings = ready
        measurement = self.toolchange
        units = str(self.units).upper()
        session = self._toolchange_session_id
        ok, reason, expected = measurement.applied_offset(settings, session, units)
        if not ok:
            self._toolchange_refresh_ui(self._toolchange_reason_text(reason), error=True)
            return
        wcs = measurement.measurement['wcs']
        snapshot = dict(measurement.measurement)
        request = self._toolchange_request_id + 1
        self._toolchange_request_id = request
        self._toolchange_busy = True
        self._toolchange_action = 'apply'
        context = self._toolchange_context(mode, settings, units, session, request)
        ui = self._toolchange_ui()
        if ui is not None:
            ui.set_busy(True)
            ui.set_message(_("Writing and verifying the work offset..."))

        def task(op):
            payload = self._toolchange_apply_worker(op, wcs, expected, snapshot, context)
            payload.update({'kind': 'toolchange', 'action': 'apply', 'request': request,
                            'mode': mode, 'session': session, 'units': units,
                            'settings': context['settings'], 'generation': op.safety_generation,
                            'map_frame': context.get('map_frame')})
            self.toolchange_result_sig.emit(payload)
            return False

        if not self.grbl._grbl_start_op('tool change', task, motion=True):
            self._toolchange_busy = False
            self._toolchange_action = None
            if ui is not None:
                ui.set_busy(False)

    def _toolchange_apply_worker(self, op, wcs, expected_offset_z, snapshot, context):
        """Write the active WCS Z with G10 L2 and verify it against fresh reports. No motion."""
        step = lambda command, timeout=10.0: self._toolchange_step(op, context, command, timeout)
        write_attempted = False
        changed_modes = []
        try:
            self._toolchange_guard(op, context)
            state = parse_grbl_status_state(self.grbl._grbl_query_status(op))
            if state != 'Idle':
                raise _GrblProbeAbort('?', state or _("no answer"), 'not_idle')
            self._toolchange_force_modes(step, context['units'], changed_modes)
            frame = self._toolchange_frame(op, context)
            self._toolchange_check_job_wcs(frame['wcs'])
            current = frame['offset']
            if (context.get('map_frame') is not None and
                    not self._toolchange_map_matches_live(frame, context['map_frame'])):
                raise _GrblProbeAbort('$#', '', 'frame_changed')
            if (snapshot.get('report_inches') != frame['report_inches'] or wcs != frame['wcs'] or
                    any(abs(a - snapshot[k]) > frame['epsilon'] for a, k in
                        zip(current, ('offset_x', 'offset_y', 'offset_z')))):
                raise _GrblProbeAbort('$#', '', 'frame_changed')
            p_number = grbl_wcs_p_number(wcs)
            command ='G10 L2 P%d Z%.4f' % (p_number, float(expected_offset_z))
            write_attempted = True
            self.grbl._last_wco = None
            self._camera_context_changed('toolchange')
            step(command, timeout=10.0)
            expected = dict(frame, offset=(current[0], current[1], float(expected_offset_z)))
            after = self._toolchange_frame(op, context, expected=expected, position=frame['machine'])
            for word in changed_modes:
                step(word)
            return {'ok': True, 'reason': 'ok', 'new_offset_z': after['offset'][2], 'wcs': wcs,
                    'old_offset_z': float(snapshot['offset_z'])}
        except _GrblProbeAbort as abort:
            if not write_attempted:
                self._toolchange_restore_refused(op, step, abort.status, abort.text, changed_modes)
            if write_attempted or self._toolchange_modes_forced(changed_modes):
                self._toolchange_recovery(op)
            self._toolchange_modes_warning(changed_modes)
            if abort.status == 'job_wcs':
                self._toolchange_abort_message(abort)
            return {'ok': False, 'reason': 'apply_not_verified' if write_attempted else abort.status,
                    'message': abort.text if abort.status == 'job_wcs' else None,
                    'refused': self._toolchange_refused(op, abort.status, write_attempted),
                    'map_may_be_stale': bool(write_attempted)}
        except (ValueError, TypeError, KeyError, OSError, serial.SerialException):
            self._toolchange_recovery(op)
            self._toolchange_modes_warning(changed_modes)
            return {'ok': False, 'reason': 'apply_not_verified', 'map_may_be_stale': bool(write_attempted)}

    def on_toolchange_acknowledge(self):
        self._toolchange_settings_changed()
        measurement = self.toolchange
        if measurement.state() != STATE_NEEDS_REMOVAL:
            return
        measurement.mark_plate_removed()
        self._plate_on_board = False
        self._toolchange_refresh_ui(_("The plate is removed. The board Z zero is ready for the job."))

    def _plate_removal_pending(self):
        """:return: True while the applied measurement waits for the "Plate removed" confirmation."""
        measurement = self.toolchange
        return measurement is not None and measurement.state() == STATE_NEEDS_REMOVAL

    def _tool_setup_block(self, action):
        """
        No cut while a tool setup is open. A measurement that was not applied leaves the work Z of the old tool.
        A job that owns the port may need Stop before a new measurement. A hold without a job
        (a console or macro line, a door, a console M6) refuses no Resume: Apply works after it.

        :return: the reason that refuses `action`, or None.
        """
        if action == 'resume' and self._hold_at_tool_pause():
            return None     # this Resume cuts nothing: it only ends the door state or the hold
        if action not in ('start', 'resume', 'macro', 'spindle', 'console_cut'):
            return None
        if self._plate_removal_pending():
            return self._plate_text()
        measurement = self.toolchange
        if measurement is None or measurement.state() != STATE_MEASURED:
            return None
        if action == 'resume':
            situation = self._machine_situation()
            if situation in ('program_pause', 'held', 'console_tool'):
                return None
        if measurement.mode == PLATE_FIXED:
            return _('A tool measurement is not applied. In the Tool change tab press "%s" or "%s".') % (
                apply_button_text(measurement.mode), _("Forget reference"))
        return _('A tool measurement is not applied. In the Tool change tab press "%s".') % apply_button_text(
            measurement.mode)

    def _approval_state(self):
        """A nonmodal question must not approve a different machine, operation or tool setup."""
        op = self.grbl._grbl_op
        if op is not None and op.name in MONITOR_OPS:
            op = None
        return (self.grbl.grbl_ser_port, self.grbl._grbl_safety_generation, self._grbl_brake_request,
                self._toolchange_session_id, self._toolchange_request_id, self._position_generation,
                self._last_work, self.grbl._last_wco, self.grbl._grbl_motion_blocked,
                self.grbl._grbl_identity_pending, self.grbl._grbl_close_pending,
                self._machine_situation(), self.grbl._controller_state, op, self._tool_pause,
                self._hold_requested, self._hold_substate, self._plate_on_board,
                self.toolchange.state() if self.toolchange is not None else None)

    def _machine_question(self, title, text):
        state = self._approval_state()
        if not ask_beside_stop(self.app.ui, title, text):
            return False
        op = self.grbl._grbl_op
        return (self.grbl.grbl_ser_port is state[0] and self._approval_state() == state
                and (op is None or not op.cancel.is_set()))

    def _plate_removed_ok(self):
        """
        The gate of everything that can cut (GUI thread): a probe plate that was measured must be off the board.
        A measurement that was discarded (Stop, Zero, Home, another mode) does not take the plate off: ask.

        :return: True if the plate is off the board.
        """
        if self._plate_removal_pending():
            self.app.inform.emit('[WARNING_NOTCL] %s' % self._plate_text())
            return False
        if not self._plate_on_board:
            return True
        if not self._machine_question(
                _("Tool change"), _("A removable probe plate can still lie on the board. Is the plate off the board?")):
            return False
        self._plate_on_board = False
        return True

    @staticmethod
    def _plate_text():
        return _('Remove the probe plate from the board, then press "Plate removed" in the Tool change tab.')

    def on_toolchange_clear(self):
        if self._toolchange_busy:
            self._hold_now()
        self._toolchange_new_session()
        self._toolchange_refresh_ui(_("The tool-change reference was discarded."))
        self._apply_machine_state()     # Start and Resume wait for no measurement now

    def _toolchange_discard(self, payload, session):
        """
        After a failed or stale answer. The fixed reference stays when this session is still connected and
        either nothing was done or a tool measurement failed: a new calibration with the next tool in the
        spindle would give a wrong work Z.
        """
        measurement = self.toolchange
        refused = bool(payload.get('refused'))
        if (payload.get('session') != session or self.grbl._grbl_connected is False or
                not (refused or payload.get('action') == 'measure')):
            measurement.forget()
            return
        applied = payload.get('applied_before') if refused else None
        measurement.measurement = applied
        measurement.applied = applied is not None
        measurement.plate_removed = False       # the plate is confirmed again

    def _on_toolchange_result(self, payload):
        if not payload:
            return
        measurement = self.toolchange
        if measurement is None:
            return
        if payload.get('request') != self._toolchange_request_id:
            # a queued answer of an older request must not apply an offset or restore a state
            return
        self._toolchange_busy = False
        self._toolchange_action = None
        ui = self._toolchange_ui()
        if ui is not None:
            ui.set_busy(False)

        mode = self._toolchange_mode()
        settings = self._toolchange_settings()
        units = str(self.units).upper()
        session = self._toolchange_session_id
        if (payload.get('mode') != mode or payload.get('units') != units or
                payload.get('session') != session or settings is None or
                payload.get('settings') != settings.signature() or
                (payload.get('ok') and
                 payload.get('generation') != self.grbl._grbl_safety_generation) or
                str(self.app.app_units).upper() != units or
                self.grbl._grbl_connected is False):
            self._toolchange_discard(payload, session)
            invalidated = (bool(payload.get('map_may_be_stale')) and
                           payload.get('map_frame') is not None and
                           self._toolchange_invalidate_map(payload.get('map_frame')))
            text = _("The answer is stale: the mode, the settings, the units or the session changed.")
            if invalidated:
                text += ' ' + _("The active height map was invalidated. Probe it again.")
            self._toolchange_refresh_ui(text, error=True)
            return
        if not payload.get('ok'):
            # a refused Apply wrote nothing: keep the measurement for the next Apply
            if not (payload.get('refused') and payload.get('action') == 'apply'):
                self._toolchange_discard(payload, session)
            invalidated = (bool(payload.get('map_may_be_stale')) and
                           payload.get('map_frame') is not None and
                           self._toolchange_invalidate_map(payload.get('map_frame')))
            text = payload.get('message') or self._toolchange_reason_text(payload.get('reason'))
            if invalidated:
                text += ' ' + _("The active height map was invalidated. Probe it again.")
            self._toolchange_refresh_ui(text, error=True)
            return

        action = payload.get('action')
        if action == 'reference':
            ok = measurement.record_reference(
                payload['contact_machine_z'], payload['contact_xy'], payload['offset_z'], payload['wcs'],
                units, session, settings, offset_xy=(payload['offset_x'], payload['offset_y']))
            if not ok:
                measurement.forget()
                self._toolchange_refresh_ui(_("The plate reference position is invalid."), error=True)
                return
            measurement.reference['report_inches'] = payload['report_inches']
            self._toolchange_refresh_ui(
                _("Fixed plate reference recorded. Install the next tool, then measure it."))
            return
        if action == 'measure':
            ok = measurement.record_measurement(
                payload['contact_machine_z'], payload['contact_xy'], payload['offset_z'], payload['wcs'],
                units, session, offset_xy=(payload['offset_x'], payload['offset_y']))
            if not ok:
                self._toolchange_refresh_ui(_("The measured position is invalid."), error=True)
                return
            measurement.measurement['report_inches'] = payload['report_inches']
            self._toolchange_refresh_ui(_("Measurement ready. Apply it to set the work offset Z."))
            return
        if action == 'apply':
            new_offset_z = payload.get('new_offset_z')
            if new_offset_z is None or not math.isfinite(float(new_offset_z)):
                self._toolchange_refresh_ui(_("The new work offset Z is invalid."), error=True)
                return
            request = payload.get('request')
            if request is not None and self._toolchange_applied_request == request:
                return  # a repeated delivery must not rebase the map twice
            self._toolchange_applied_request = request
            old_offset_z = payload.get('old_offset_z')
            if old_offset_z is None and measurement.measurement is not None:
                old_offset_z = measurement.measurement.get('offset_z')
            reconciled = False
            if old_offset_z is not None:
                reconciled = self._toolchange_reconcile_map(old_offset_z, new_offset_z)
            elif self.levelling._al_map_frame is not None:
                self._toolchange_invalidate_map(self.levelling._al_map_frame)
            measurement.mark_applied(new_offset_z)
            if mode == PLATE_FIXED:
                text = _("Work offset Z corrected to %.*f. The next tool is measured against the same plate.") % (
                    self.decimals, float(new_offset_z))
            else:
                text = _(
                    "Board Z zero set to the plate thickness. Remove the plate from the PCB, then confirm.")
            if reconciled:
                text += ' ' + _("The height map keeps its board heights in the corrected tool frame.")
            elif payload.get('map_frame') is not None:
                text += ' ' + _("The active height map was invalidated. Probe it again.")
            self._toolchange_refresh_ui(text)

    def _on_wcs_label_clicked(self):
        """A click on the WCS text of the overlay: a menu of G54..G59, the active one checked."""
        if not self._action_ok('wcs'):
            return
        label = self.ui.status_strip.wcs_label
        menu = QtWidgets.QMenu(label)
        for code in ('G54', 'G55', 'G56', 'G57', 'G58', 'G59'):
            action = menu.addAction(code)
            action.setCheckable(True)
            action.setChecked(code == self._active_wcs)
            action.triggered.connect(lambda checked=False, wcs=code: self.on_wcs_selected(wcs))
        menu.exec(label.mapToGlobal(label.rect().bottomLeft()))

    def on_wcs_selected(self, wcs):
        """Send the WCS code ('G54'...), then read the active one back ($G)."""
        if not self._action_ok('wcs'):
            return

        def task(op):
            text, status = self.grbl._grbl_transact(op, wcs, timeout=5.0, echo=False)
            if status != 'ok':
                self.app.inform.emit('[ERROR_NOTCL] %s: %s -> %s' % (
                    _("WCS change failed"), wcs, grbl_reply_error(text) or status))
                return
            self._grbl_read_active_wcs(op)

        self.grbl._grbl_start_op('command', task)

    def _grbl_read_active_wcs(self, op):
        """
        Read $G into self._active_wcs. A worker thread under `op`; no widget (the next status report shows it).

        :return: the active WCS ('G54'...) or None if it could not be read.
        """
        text, status = self.grbl._grbl_transact(op, '$G', timeout=5.0, echo=False)
        try:
            if status != 'ok':
                raise ValueError(status)
            records = re.findall(r'\[GC:([^\[\]]*)\]', text)
            if len(records) != 1:
                raise ValueError(_("Expected one modal report."))
            words = records[0].upper().split()
            units = [word for word in words if re.search(r'G2[01]', word)]
            offsets = [word for word in words if re.search(r'G5[4-9]', word)]
            if (len(units) != 1 or units[0] not in ('G20', 'G21') or len(offsets) != 1
                    or not re.fullmatch(r'G5[4-9]|G59\.[1-3]', offsets[0])):
                raise ValueError(_("Missing or ambiguous units or work coordinate system."))
            self._active_wcs = parse_grbl_active_wcs(offsets[0])
            if op.__dict__.get('spindle_finished'):
                modes = [word for word in words if word in ('M3', 'M4', 'M5')]
                if len(modes) == 1:
                    op.final_spindle = modes[0] != 'M5'
        except ValueError as err:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (
                _("Could not read the active work coordinate system"), str(err)))
            return None
        self._gc_inches = units[0] == 'G20'
        return self._active_wcs

    def _show_active_wcs(self):
        """Show self._active_wcs on the status strip (GUI thread)."""
        self.ui.status_strip.set_wcs(self._active_wcs)

    def on_dro_clicked(self, axis):
        """A click on a DRO Work value: ask for the work position of that axis."""
        if self.view3d is not None and self.view3d.dro.machine_mode:
            return
        if not self._action_ok('zero'):
            return
        index = 'XYZA'.index(axis)
        work = self._last_work
        current = work[index] if work is not None and index < len(work) else 0.0
        with NoWheelValue():
            value, ok = QtWidgets.QInputDialog.getDouble(
                self.app.ui, _("Set work position"), axis, current, -1e6, 1e6, self.app.decimals)
        if ok:
            # the DRO shows the units of the job (see _on_status_report); set_work_position() takes self.units
            shown = str(getattr(self._target(), 'units', None)).upper()
            factor = 1.0 if shown not in ('MM', 'IN') or shown == self.units else \
                (25.4 if shown == 'IN' else 1 / 25.4)
            if axis == 'A' and factor != 1.0:
                linear = self._a_axis_linear()
                if linear is None and value != 0:
                    self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                        "The unit of the A axis is unknown: read the settings of the controller first."))
                    return
                if not linear:
                    factor = 1.0
            self.set_work_position({axis: value * factor})

    def on_dro_zero_requested(self, axis):
        if axis not in ('X', 'Y', 'Z', 'A') or (axis == 'A' and
                (self.grbl._grbl_caps or {}).get('axes') != 'XYZA'):
            return
        if self.view3d is None or self.view3d.dro.machine_mode or not self.grbl._grbl_port_ready():
            return
        work = self._last_work
        index = 'XYZA'.index(axis)
        if (work is None or index >= len(work) or not math.isfinite(work[index]) or
                not self._reported_stationary() or self.grbl._grbl_op is not None or self.grbl._grbl_stream_dirty or
                self._tool_pause is not None or self.grbl._grbl_recovery is not None or
                self.grbl._grbl_reset_pending or self._grbl_stop_phase or self.action_allowed('zero') is not None):
            return
        self.set_work_position({axis: 0.0})

    def on_grbl_zero(self, axis, *, pendant_guard=None):
        has_a = axis in ('a', 'all') and (self.grbl._grbl_caps or {}).get('axes') == 'XYZA'
        if axis == 'a' and not has_a:
            self.app.log.warning("Zero A refused: the controller has no A axis.")
            return
        axes = {'x': ('X',), 'y': ('Y',), 'z': ('Z',), 'a': ('A',)}.get(axis, ('X', 'Y', 'Z'))
        if axis == 'all' and has_a:
            axes += ('A',)
        self.set_work_position({letter: 0.0 for letter in axes}, pendant_guard=pendant_guard)

    def _tool_pause_wcs(self, active_wcs):
        """
        Resume restores the work offset that the job has at the M6: a work Z that is set in another offset is
        lost, and the job then cuts with the Z of the old tool. An offset that the rest of the job selects needs
        the new Z too.

        :param active_wcs: the offset that $G reports now ('G54'...)
        :return: (the offset of the job at the M6, the rest of the job selects `active_wcs`), or None outside a
            host tool pause or when `active_wcs` is the offset of the job.
        """
        pause = self._tool_pause
        if pause is None:
            return None

        def selected(lines):
            return ['G%g' % value for line in lines for letter, value in SenderGen._code_words(line)
                    if letter == 'G' and 54 <= value <= 59.3]

        job_wcs = (['G%g' % pause.job_start.wcs] + selected(pause.lines[:pause.m6_index + 1]))[-1]
        if active_wcs == job_wcs:
            return None
        return job_wcs, active_wcs in selected(pause.lines[pause.m6_index + 1:])

    @staticmethod
    def _tool_pause_wcs_text(job_wcs, active_wcs):
        return _("The job uses %s, but %s is active. Send %s, then set Z again.") % (job_wcs, active_wcs, job_wcs)

    def _tool_pause_z_check(self, op, values):
        """
        A worker thread, before a Z zero at a tool change pause of a levelled job. The job cuts at Z + h(X, Y), so a
        tool that touches the board at X, Y must read Z = h(X, Y) there: a Zero where h is not 0 moves all cuts.
        (A job that zeroes Z after a probe before the M6, which would move that reference, can not be paused.)

        :param values: {axis letter: position in the display units of the Sender}
        :return: (the reason to write nothing or None, the warning for a written Z or None)
        """
        pause, frame = self._tool_pause, self.levelling._al_map_frame
        if ('Z' not in values or pause is None or pause.map_generation is None or frame is None
                or frame[0] != self._active_wcs or not self._pause_map_current(pause)):
            return None, None
        level = pause.inputs.level
        points, units, tol = level.snapshot
        text, status = self.grbl._grbl_transact(op, '$#', timeout=5.0, echo=False)
        report = parse_grbl_status_report(self.grbl._grbl_query_status(op))
        machine = self._offsets_position(report, text if status == 'ok' else None, frame[0])
        inches = self.grbl._grbl_report_inches
        if machine is None or inches is None:
            return _("The position is not known, so the height map can not be read here. Set Z again."), None
        # the map is in the work coordinates of the job: the X / Y offsets are those of its frame
        scale = grbl_report_scale(units, inches)
        x, y = ((machine[axis] - frame[1][axis]) * scale for axis in (0, 1))
        grid = build_bilinear_grid(points, tol) if level.method in ('b', 'c') else None
        if grid is None:
            footprint = MultiPoint([point[:2] for point in points]).convex_hull
        else:
            footprint = box(grid[0][0], grid[1][0], grid[0][-1], grid[1][-1])
        if footprint.distance(Point(x, y)) > tol:
            return _("The tool is outside the height map. Go to a point inside it, then set Z again."), None
        if grid is None:
            height = nearest_offset(points, x, y)
        elif level.method == 'c' and bicubic_supported(grid):
            height = bicubic_offset(grid, x, y)
        else:
            height = bilinear_offset(grid, x, y)
        typed = values['Z'] * grbl_report_scale(units, self.units == 'IN')
        if abs(height - typed) <= (0.02 / 25.4 if units == 'IN' else 0.02):
            return None, None
        shown = '%.*f' % (self.app.decimals, height)
        if values['Z'] == 0:
            return _("The height map is %s here. If the tool touches the board, type %s in the Z position instead "
                     "of Zero, or go to a point where the map is 0.") % (shown, shown), None
        return None, _("The height map is %s here: the typed Z is not a touch on the board, all cuts move by %s "
                       "in Z.") % (shown, '%.*f' % (self.app.decimals, height - typed))

    def set_work_position(self, values, resolve=None, *, pendant_guard=None):
        """
        Make the current position the given work position in the active WCS (G10 L20).

        :param values: {axis letter: position in the display units of the Sender}
        :param resolve: a function(op) that runs in the reserved operation, after the active WCS is read,
            and returns the values (or None to write nothing)
        """
        if not self._action_ok('zero'):
            return
        units, decimals = self.units, self.app.decimals

        def task(op):
            nonlocal values
            if pendant_guard is not None and pendant_guard():
                return
            if self._grbl_read_active_wcs(op) is None:
                return
            active_wcs = self._active_wcs
            other = self._tool_pause_wcs(active_wcs)
            if other is not None and not other[1]:
                self.app.inform.emit('[ERROR_NOTCL] %s' % self._tool_pause_wcs_text(other[0], active_wcs))
                return
            if resolve is not None:
                values = resolve(op)
                if values is None:
                    return
            refusal, note = self._tool_pause_z_check(op, values)
            if refusal is not None:
                self.app.inform.emit('[ERROR_NOTCL] %s' % refusal)
                return
            # G10 L20 makes the current position the given one in the active work coordinate
            # system (G10 L2 would set the offset to machine 0)
            try:
                p_number = grbl_wcs_p_number(self._active_wcs)
            except ValueError as err:
                self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Zero failed"), str(err)))
                return
            # the controller reads the words in its own modal units
            factor = {('MM', True): 1 / 25.4, ('IN', False): 25.4}.get((units, self._gc_inches), 1.0)
            # the rotary A is in degrees: never converted; a linear A is converted like X/Y/Z
            a_linear = self._a_axis_linear()
            if 'A' in values and a_linear is None and factor != 1.0 and values['A'] != 0:
                self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                    "The unit of the A axis is unknown: read the settings of the controller first."))
                return
            words = []
            for letter, value in values.items():
                scale = factor if letter != 'A' or a_linear else 1.0
                text = '%.*f' % (decimals + (3 if scale < 1.0 else 0), value * scale)
                if '.' in text:
                    text = text.rstrip('0').rstrip('.')
                words.append('%s%s' % (letter, text))
            axes = ' '.join(words)
            cmd = 'G10 L20 P%d %s' % (p_number, axes)
            sent = []

            def guard():
                reason = pendant_guard() if pendant_guard is not None else None
                if not (isinstance(reason, str) and reason):
                    sent.append(True)
                    # the work offset changes: the next status report that has no WCO must not use the old one
                    self.grbl._last_wco = None
                return reason

            text, status = self.grbl._grbl_transact(op, cmd, timeout=5.0, echo=False, guard=guard)
            if status != 'ok':
                self.app.inform.emit('[ERROR_NOTCL] %s: %s -> %s' % (
                    _("Zero failed"), cmd, grbl_reply_error(text) or status))
            # an 'error:N' reply: the controller did not run the line. A lost reply leaves the offset unknown.
            refused = status == 'error' and text.split('\n')[-1].strip().lower().startswith('error:')
            if not sent or refused:
                return
            kept = self._read_zeroed_map_offset(op, values) if status == 'ok' else None
            self.work_zero_sent_sig.emit(None if kept is None else kept + (note,))
            if status == 'ok' and other is not None:
                self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                    "%s is set. The job continues in %s: check its Z too.") % (active_wcs, other[0]))

        # the position is not trusted during recovery
        if self.grbl._grbl_start_op('zero', task, motion=True):
            self._invalidate_coordinates()
            self.grbl._last_wco = None

    def _read_zeroed_map_offset(self, op, values):
        """
        A worker thread, after a zero: a new Z zero of the tool that was put in at a tool change pause does not
        change the shape of the board, the height map of the paused levelled job can stay.

        :return: (the map frame, the new Z offset in report units) read from the controller, or None.
        """
        pause, frame = self._tool_pause, self.levelling._al_map_frame
        if (set(values) != {'Z'} or pause is None or pause.map_generation is None or frame is None
                or frame[0] != self._active_wcs or not self._pause_map_current(pause)):
            return None
        text, status = self.grbl._grbl_transact(op, '$#', timeout=5.0, echo=False)
        if status != 'ok':
            return None
        try:
            return frame, parse_grbl_work_offset(text, frame[0])[2]
        except ValueError:
            return None

    def _on_work_zero_sent(self, kept):
        """
        GUI thread: a work offset was written, or it is not known if it was: drop what was measured in the old one.

        :param kept: None, or _read_zeroed_map_offset() + (the warning of _tool_pause_z_check() or None,).
        """
        self._camera_new_session('zero')
        keep_map, note = False, None
        if kept is not None:
            frame, offset_z, note = kept
            if frame == self.levelling._al_map_frame:
                scale = grbl_report_scale(str(self.units).upper(), bool(frame[2]))
                keep_map = self._toolchange_reconcile_map(frame[1][2] * scale, offset_z * scale, manual=True)
        self._toolchange_new_session('zero', keep_map=keep_map)
        if keep_map:
            text = _("The height map is kept.") + ' ' + (
                note or _("Z is correct only if the tool touches the board at this point."))
            self.app.inform.emit('[WARNING_NOTCL] %s' % text)
            self._toolchange_refresh_ui(text, error=True)

    def _single_axis_homing_axes(self):
        if not self.grbl._grbl_connected:
            return ''
        if isinstance(self.grbl.grbl_ser_port, EcutSenderPort):
            return self.grbl.grbl_ser_port.single_axis_homing_axes()
        return single_axis_homing_axes(self._grbl_settings, self.grbl._grbl_identity, self.grbl._grbl_caps)

    def on_grbl_homing(self):
        self._start_homing()

    def _start_homing(self, axis=None, *, pendant_guard=None):
        if not self._action_ok('home'):
            return
        if axis is not None and axis not in self._single_axis_homing_axes():
            return
        self._stop_continuous_jog()
        attempt = self._homing_attempt = object()
        ui = self.ui
        self._homing_failure = None
        self._update_homing_status(self._machine_situation())

        def task(op):
            def failure(message):
                with self.grbl._grbl_op_lock:
                    if self.grbl._grbl_op is not op or op.cancel.is_set() or op.port is not self.grbl.grbl_ser_port:
                        return
                    generation = self.grbl._grbl_safety_generation
                self.homing_failure_sig.emit((attempt, ui, op.port, generation, message))

            if pendant_guard is not None and pendant_guard():
                return False
            with self.grbl._grbl_op_lock:
                pending = self.grbl._grbl_reset_pending
            if pending and not self.grbl._grbl_confirm_reset(op):
                message = _("The controller reset was not confirmed. Press Reset, then Home.")
                failure(message)
                self.app.inform.emit('[ERROR_NOTCL] %s' % message)
                return False
            if self.grbl._grbl_identity_pending:
                if (self._grbl_read_after_connect(op) != 'ok' or self.grbl._grbl_identity_pending or
                        self.grbl._grbl_motion_blocked):
                    message = _("Controller discovery is incomplete. Home was not started.")
                    failure(message)
                    self.app.inform.emit('[ERROR_NOTCL] %s' % message)
                    return False
                self.io_discovery_sig.emit(op.port)
            # a home cycle of a large slow machine can take minutes; GRBL answers 'ok' at the end. Stop and E-Stop
            # end the wait at once
            text, status = self.grbl._grbl_transact(op, '$H' + (axis or ''), timeout=600.0, guard=pendant_guard)
            if status == 'ok' and self.grbl._grbl_wait_idle(op):
                with self.grbl._grbl_op_lock:
                    if not self.grbl._grbl_active_locked(op) or \
                            op.safety_generation != self.grbl._grbl_safety_generation:
                        return False
                    if axis is None:
                        self.grbl._grbl_recovery = None
                        self._homed_this_session = True
                    self.app.inform.emit('[success] %s' % _("Home cycle finished."))
                    generation = self.grbl._grbl_safety_generation
                self.homing_failure_sig.emit((attempt, ui, op.port, generation, None))
                return
            if 'alarm' in (text or '').lower() or status in ('timeout', 'port_error'):
                with self.grbl._grbl_op_lock:
                    self.grbl._grbl_failure_locked(op, status, text)
            message = '%s: %s' % (_("Home cycle failed"), text or status)
            failure(message)
            self.app.inform.emit('[ERROR_NOTCL] %s' % message)

        # A pending-reset home reservation only reads confirmation before permitting $H.
        if self.grbl._grbl_start_op('home', task, motion=True, allow_in_recovery=True):
            self._machine_reference_changed('home')
            self.app.inform.emit("%s" % _("The controller is doing a home cycle."))

    def _action_ok(self, action):
        """:return: True if the action is allowed now; else the reason is shown and False."""
        reason = self.action_allowed(action)
        op = self.grbl._grbl_op
        if (reason is not None and (op is None or op.name in MONITOR_OPS) and self.grbl._grbl_port_ready() and
                self._simulation is None and self.grbl._grbl_reported_busy(action)):
            # the report can be old: ask the controller before a refusal
            self.grbl._grbl_refresh_state()
            reason = self.action_allowed(action)
        if reason is not None:
            self.app.inform.emit('[WARNING_NOTCL] %s' % reason)
        return reason is None

    def _schedule_busy_poll(self):
        """A busy state with no operation of the Sender: ask again in 0.25 s (the timer asks each 1 s), so the
        buttons of a machine that stopped come back at once."""
        op = self.grbl._grbl_op
        if (self._busy_poll_pending or not self._plugin_active or
                (op is not None and op.name not in MONITOR_OPS) or not self.grbl._grbl_reported_busy('')):
            return
        self._busy_poll_pending = True
        QtCore.QTimer.singleShot(250, self._busy_poll)

    def _busy_poll(self):
        self._busy_poll_pending = False
        if self._plugin_active and self.grbl._grbl_reported_busy(''):
            self._poll_idle_status()

    def _machine_situation(self):
        """
        :return: the name of the first ACTION_RULES row that matches the machine now.

        A read without the operation lock: a status slot can run under the lock on the same thread, and the lock
        is not reentrant. Each value is one attribute read; a change after the read sends op_changed_sig or a
        status report, which applies the rules again. The port reservation still checks under the lock.
        """
        op = self.grbl._grbl_op
        reset_pending = self.grbl._grbl_reset_pending
        recovery = self.grbl._grbl_recovery
        phase = self._grbl_stop_phase
        if op is not None and op.name in MONITOR_OPS:
            op = None
        state = self.grbl._controller_state
        streaming = op is not None and op.name == 'stream'
        if not self.grbl._grbl_port_ready():
            return 'not_connected'
        if recovery == 'needs_reset' or phase or reset_pending:
            return 'needs_reset'
        if recovery == 'needs_home':
            if op is not None and op.name == 'home':
                return 'operation'
            return 'needs_home'
        # GRBL 1.1 sends no report while it homes from an alarm: the state stays 'Alarm' until the cycle ends
        if state == 'Alarm' and not (op is not None and op.name == 'home'):
            return 'alarm'
        if not streaming and self._tool_pause is None and (
                (op is None and state == 'Tool') or (op is not None and op is self._console_tool_op)):
            return 'console_tool'
        if op is not None and not streaming:
            if op.name in ('command', 'macro') and state in ('Hold', 'Door'):
                return 'program_pause'
            return 'operation'
        if self._tool_pause is not None:
            return 'tool_pause'
        if streaming:
            if state == 'Check':
                return 'stream_check'
            if state in ('Hold', 'Door'):
                return 'stream_hold'
            if state == 'Tool':
                return 'stream_tool'
            if self._step_waiting and state == 'Idle':
                return 'stream_step'
            return 'stream'
        if state in ('Hold', 'Door'):
            return 'held'
        if state not in ('Idle', 'Check', None):
            return 'operation'
        return 'idle'

    def action_allowed(self, action):
        """:return: None if the action is allowed in the present machine situation, else the reason text."""
        maintenance = action == 'maintenance_macro'
        if maintenance:
            action = 'macro'
        if (action in ('spindle', 'spindle_off') and self.grbl._grbl_op is not None
                and self.grbl._grbl_op.name == 'stream'
                and self.grbl._grbl_op.__dict__.get('spindle_enabled') is False):
            return _("The controller is in check mode.")
        if (action == 'reset' and self.grbl._grbl_op is not None and self.grbl._grbl_op.name == 'home'
                and self.grbl._grbl_port_ready()):
            return None     # a home cycle must remain abortable by Reset, including during recovery
        situation = self._machine_situation()
        allowed = dict(ACTION_RULES)[situation]
        if situation == 'not_connected' and self._simulation is not None:
            # a host-side simulation stays stoppable
            allowed += ('stop', 'hold')
        if situation == 'stream_hold' and isinstance(self.grbl.grbl_ser_port, EcutSenderPort):
            # the E-Cut driver accepts M5 and a start in a stopped hold and refuses them itself while it brakes
            allowed += ('spindle', 'spindle_off')
        elif situation == 'stream_hold' and self._held_spindle_allowed(action):
            allowed += (action,)
        if situation in ('alarm', 'needs_home') and self._limit_jog():
            allowed += ('jog',)     # off the switch: the driver accepts 1 direction and refuses the rest
        if situation in ('alarm', 'needs_home') and self._running_jog() is not None:
            allowed += ('stop', 'hold')     # that jog moves the axis: it can always be stopped
        if self._jog_op() is not None:
            allowed += ('hold',)     # Hold cancels a jog
        if action in allowed:
            if action == 'resume' and self._hold_decelerating():
                return _("Wait for the feed hold to complete before resuming.")
            setup_reason = None if maintenance else self._tool_setup_block(action)
            if setup_reason is not None:
                return setup_reason
            if action in MOTION_ACTIONS and self.grbl._grbl_motion_blocked:
                return str(self.grbl._grbl_motion_blocked)
            if action in MOTION_ACTIONS and action != 'home' and self.grbl._grbl_identity_pending is True:
                return _("Controller discovery is incomplete. Wait, or reconnect after the external job finishes.")
            if action == 'probe' and ((self.grbl._grbl_caps or {}).get('probe') is False
                                      or self._ecut_without_probe()):
                return _("Probing is not available on this controller.")
            if (action == 'rapid_override' and situation.startswith('stream')
                    and callable(getattr(self.grbl.grbl_ser_port, 'prepare_program', None))):
                return _("Rapid override is not available during an E-Cut program.")
            return None
        reasons = {
            'not_connected': _("Not connected to a controller."),
            'needs_reset': _("The controller needs a reset first."),
            'needs_home': _("The controller needs a home cycle first."),
            'alarm': _("The controller is in alarm. Unlock or home it."),
            'operation': _("The controller is busy. Wait, or press Stop."),
            'tool_pause': _("The job waits for the tool change."),
            'console_tool': _("The controller waits for the tool change."),
            'program_pause': _("The controller is on hold. Press Resume or Stop."),
            'stream_check': _("The controller is in check mode."),
            'stream_hold': _("The job is on hold."),
            'stream_tool': _("The controller waits for the tool change."),
            'stream_step': _("The job waits for the next block."),
            'stream': _("A job is running."),
            'held': _("The controller is on hold. Press Resume or Stop."),
            'idle': _("Not available now."),
        }
        return reasons[situation]

    def _hold_decelerating(self):
        return self._hold_requested or (self.grbl._controller_state == 'Hold' and self._hold_substate == '1')

    def _job_button_state(self):
        dialog = self._simulation
        sim_running = dialog is not None and dialog.running
        pending = bool(self._simulation_stop_requested if sim_running else
                       self._grbl_stop_phase or self.grbl._grbl_reset_pending)
        active = sim_running or (self.grbl._grbl_op is not None and self.grbl._grbl_op.name not in MONITOR_OPS)
        active = (active or self._tool_pause is not None or
                  self.grbl._controller_state not in (None, 'Idle', 'Check', 'Alarm'))
        return pending, active

    def _update_job_buttons(self, allowed, situation):
        ui = self.ui
        pending, active = self._job_button_state()
        dialog = self._simulation
        sim = dialog is not None and dialog.running
        stopping = sim or (active and allowed['stop'])
        ui.start_button.setText(_("Stopping...") if pending else _("Stop") if stopping else
                                _("Start (check)") if ui.check_mode_cb.isChecked() else _("Start"))
        ui.start_button.setStyleSheet('QPushButton {background-color: red; color: white; border-radius: 6px;}'
                                     if pending or stopping else '')
        ui.start_button.setEnabled(not pending and (sim or (allowed['stop'] if stopping else allowed['start'])))
        paused = bool(dialog.controller.paused) if sim and dialog.controller is not None else situation in (
            'stream_hold', 'stream_tool', 'tool_pause', 'console_tool', 'program_pause', 'held')
        decelerating = not sim and self._hold_decelerating()
        ui.hold_button.setChecked(paused and not decelerating)
        ui.hold_button.setText(_("Holding...") if decelerating else _("Resume") if paused else _("Hold"))
        ui.hold_button.setEnabled(not decelerating and ((sim or allowed['resume']) if paused else (sim or allowed['hold'])))
        # a disabled Resume tells why in its tooltip, as Start does
        hold_text = _("Feed hold. Resume continues the job.")
        resume_reason = self.action_allowed('resume') if paused and not sim else None
        ui.hold_button.setToolTip(hold_text if resume_reason is None else '%s\n%s' % (hold_text, resume_reason))

    def _on_start_stop_button(self):
        pending, active = self._job_button_state()
        if pending:
            return
        dialog = self._simulation
        if dialog is not None and dialog.running:
            self._simulation_stop_requested = True
            dialog.stop()
            self._apply_machine_state()
            return
        if active and self.action_allowed('stop') is None:
            self.on_stream_stop()
            self._apply_machine_state()
        elif not active and self.action_allowed('start') is None:
            self.on_start()

    def _on_hold_resume_button(self):
        situation = self._machine_situation()
        dialog = self._simulation
        sim = dialog is not None and dialog.running
        paused = bool(dialog.controller.paused) if sim and dialog.controller is not None else situation in (
            'stream_hold', 'stream_tool', 'tool_pause', 'console_tool', 'program_pause', 'held')
        if sim:
            dialog.pause_resume()
        elif not self._hold_decelerating():
            if paused:
                self._on_resume_button()
            elif self.action_allowed('hold') is None:
                self._on_hold_button()
        self._apply_machine_state()

    def _apply_machine_state(self):
        """Enable each operator widget from action_allowed() and show the recovery state (GUI thread only)."""
        if self._kept_across_reset:
            return      # the widgets of the old project are deleted: run() builds the UI again
        ui = self.ui
        situation = self._machine_situation()
        # $376 may arrive after capabilities, or change during a settings operation.
        self._show_rotary_jog_controls(not ui.jog_wdg.jog_a_plus_button.isHidden())
        allowed = {action: self.action_allowed(action) is None for action in SENDER_ACTIONS}
        pending, active = self._job_button_state()
        home_available = allowed['home'] and not pending and not active
        ui.home_status_button.setEnabled(home_available)
        if not home_available and not (self.grbl._grbl_op is not None and self.grbl._grbl_op.name == 'home'):
            ui.homing_popup.hide()
        # the Spindle button also stops a running spindle where only spindle_off is allowed
        allowed['spindle'] = allowed['spindle'] or (allowed['spindle_off'] and ui.spindle_button.isChecked())
        # the Resume button stays off after a refused recheck until _on_status_report clears the refusal
        allowed['resume'] = allowed['resume'] and self._resume_refused_version is None
        # the held button (the A buttons are mapped one by one) stays enabled and down, or its release never arrives
        held = (self._continuous_jog_click_button
                if self.grbl._grbl_op is not None and self.grbl._grbl_op.name == 'continuous jog' else None)
        for path, action in WIDGET_ACTIONS.items():
            widget = operator.attrgetter(path)(ui)
            widget.setEnabled(allowed[action] or widget is held)
        self._update_job_buttons(allowed, situation)
        # a disabled Start tells why in its tooltip, as the continuous jog box does
        start_text = _("Stream the G-code of the selected CNCJob to the controller.")
        start_reason = self.action_allowed('start')
        ui.start_button.setToolTip(start_text if start_reason is None else '%s\n%s' % (start_text, start_reason))
        ui.grbl_get_heightmap_button.setEnabled(allowed['probe'] and bool(ui.al_probe_points_table.rowCount()))
        ui.toolchange_widget.set_connected(self.grbl._grbl_port_ready() and
                                           (self.grbl._grbl_caps or {}).get('probe') is not False and
                                           not self._ecut_without_probe())
        home_axes = self._single_axis_homing_axes()
        for axis, button in ui.axis_home_buttons.items():
            visible = axis != 'A' or (self.grbl._grbl_connected and (self.grbl._grbl_caps or {}).get('axes') == 'XYZA')
            if button.isHidden() == visible:
                button.setVisible(visible)
            button.setEnabled(allowed['home'] and axis in home_axes)
            tip = _("Home only the %s axis") % axis
            if axis not in home_axes:
                if self._ecut_settings_capable(self.grbl.grbl_ser_port):
                    reason = _("Single-axis homing is unavailable. Check the E-Cut homing settings and switches.")
                elif (self.grbl._grbl_caps or {}).get('grblhal'):
                    reason = _("Single-axis homing is not enabled or supported. Check grblHAL $22 bits 0 and 1.")
                else:
                    reason = _("Single-axis homing is not enabled or supported by this firmware.")
                tip += '\n' + reason
            elif not allowed['home']:
                tip += '\n' + str(self.action_allowed('home'))
            button.setToolTip(tip)
        if self.macro_page is not None:
            try:
                self.macro_page.set_run_enabled(allowed['macro'])
            except RuntimeError:
                self.macro_page = None
        overrides = self._port_overrides()
        not_now = _("Not available now on the E-Cut controller.")
        for button, byte in ui.ov_buttons.values():
            kind = self._override_kind(byte)
            refused = overrides is not None and kind not in overrides
            button.setEnabled(allowed['rapid_override' if kind == 'rapid' else 'override'] and not refused)
            if refused:
                button.setToolTip(not_now)
            elif button.toolTip() == not_now:
                button.setToolTip('')
        home_button = ui.zero_axs_wdg.grbl_homing_button
        no_switches = _("No switch homing: open E-Cut settings and click Reference all.")
        home_text = _("Perform a homing cycle on all axis.")
        if not home_axes and self._ecut_settings_capable(self.grbl.grbl_ser_port):
            home_text = no_switches
        if home_button.toolTip() != home_text:
            home_button.setToolTip(home_text)
        ui.home_status_button.setToolTip(home_text)
        ui.edge_set_zero_button.setEnabled(allowed['zero'] and self._edge_result is not None)
        console = self.app.ui.grbl_console_dock.widget()
        if isinstance(console, GrblConsole):
            console.update_edit_controls()
        # a jog arrow that the operator holds must stay enabled, or its release never arrives
        op = self.grbl._grbl_op
        ui.jog_wdg.setEnabled(allowed['jog'] or (op is not None and op.name == 'continuous jog'))
        if situation == 'needs_reset':
            ui.status_strip.set_state(_("Reset needed"))
        elif situation == 'needs_home':
            ui.status_strip.set_state(_("Home needed"))
        self._pendant_set(**self._pendant_recovery(situation))
        # the recovery banner is latched: only the end of the recovery hides it
        if self.grbl._grbl_recovery is None:
            if self._tool_pause is not None:
                ui.status_strip.set_recovery(self._tool_pause_text(), button=False)
            else:
                ui.status_strip.set_recovery(None)
        elif self.grbl._grbl_recovery == 'needs_home':
            ui.status_strip.set_recovery(_("Reset done. Home the machine."), button=False)
        self._update_homing_status(situation)

    def _update_homing_status(self, situation):
        op = self.grbl._grbl_op
        if (self.grbl._grbl_recovery is not None or self.grbl._grbl_reset_pending or
                self.grbl._controller_state == 'Alarm'):
            self._homed_this_session = False
        if op is not None and op.name == 'home':
            text, color = _("Homing..."), '#b7791f'
        elif (not self.grbl._grbl_port_ready() or self.grbl._controller_state is None or
              time.monotonic() - self.grbl._controller_state_time > self.STALE_LINK_S or
              self.grbl._controller_state_generation != self.grbl._grbl_safety_generation):
            text, color = _("Home status unknown"), '#777777'
        elif self.grbl._controller_state == 'Home':
            text, color = _("Homing..."), '#b7791f'
        elif situation in ('needs_reset', 'needs_home', 'alarm'):
            text, color = _("Home needed"), '#b7791f'
        elif self._homed_this_session:
            text, color = _("Homed"), '#26834a'
        elif int((self._grbl_settings or {}).get(22) or 0) & 1:
            text, color = _("Home needed"), '#b7791f'
        else:
            text, color = _("Home status unknown"), '#777777'
        self.ui.home_status_button.setText(text)
        self.ui.home_status_button.setStyleSheet(
            'QPushButton {border: 1px solid %s; border-radius: 10px; padding: 3px 10px; color: %s;}' %
            (color, color))
        failure = self._homing_failure
        if failure and (failure[0] is not self.grbl.grbl_ser_port or failure[1] != self.grbl._grbl_safety_generation or
                        not self.grbl._grbl_port_ready()):
            self._homing_failure = failure = None
        detail = (self.ui.status_strip.alarm_label.text() or self.ui.status_strip.recovery_label.text() or
                  (failure[2] if failure else ''))
        self.ui.homing_status_label.setText('%s\n%s' % (text, detail) if detail else text)

    def _on_homing_failure(self, result):
        attempt, ui, port, generation, message = result
        if (self._kept_across_reset or attempt is not self._homing_attempt or
                ui is not self.ui or port is not self.grbl.grbl_ser_port or
                generation != self.grbl._grbl_safety_generation or not self.grbl._grbl_port_ready()):
            return
        if message is None:
            ui.homing_popup.hide()
            return
        self._homing_failure = (port, generation, message)
        self._update_homing_status(self._machine_situation())

    def _show_homing_popup(self):
        pending, active = self._job_button_state()
        if self.action_allowed('home') is not None or pending or active:
            return
        button = self.ui.home_status_button
        popup = self.ui.homing_popup
        if not popup.isVisible():
            self._homing_attempt = None  # a queued result from an earlier popup must not close this one
        popup.adjustSize()
        point = button.mapToGlobal(QtCore.QPoint(0, button.height()))
        screen = QtWidgets.QApplication.screenAt(point) or button.screen()
        if screen is not None:
            bounds = screen.availableGeometry()
            point.setX(max(bounds.left(), min(point.x(), bounds.right() - popup.width() + 1)))
            point.setY(max(bounds.top(), min(point.y(), bounds.bottom() - popup.height() + 1)))
        popup.move(point)
        popup.show()
        popup.raise_()

    def on_grbl_override(self, byte):
        """A feed, rapid or spindle override button: send its real-time byte."""
        kind = self._override_kind(byte)
        if not self._action_ok('rapid_override' if kind == 'rapid' else 'override'):
            return
        overrides = self._port_overrides()
        if overrides is not None and kind not in overrides:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Not available now on the E-Cut controller."))
            return
        self._grbl_realtime(byte)

    @staticmethod
    def _override_kind(byte):
        """:return: 'feed', 'rapid' or 'spindle' for the real-time byte of an override"""
        if byte in RAPID_OVERRIDE_BYTES:
            return 'rapid'
        return 'feed' if byte <= b'\x94' else 'spindle'

    def _port_overrides(self):
        """:return: the kinds of override that the E-Cut port takes now, or None (the port takes them all)"""
        available = getattr(self.grbl.grbl_ser_port, 'available_overrides', None)
        return available() if callable(available) else None

    def on_grbl_stop(self):
        """A Stop (also of the registration and tool change dialogs): see _hold_now()."""
        if self._action_ok('stop'):
            self._hold_now()

    def _hold_now(self, keep_braking=True):
        """
        Stop the running operation at once: feed hold, and the machine needs recovery.

        :param keep_braking: a Stop that still waits to write its reset byte keeps that request. False if the
            caller starts its own reset.
        :return: True if the feed hold byte was written.
        """
        self._stop_continuous_jog()
        self._toolchange_new_session('stop')
        self._clear_tool_pause()
        if self._simulation is not None:
            self._simulation.stop()
            return False
        with self.grbl._grbl_op_lock:
            self.grbl._start_seq += 1
            self.grbl._grbl_safety_generation += 1
            self.grbl._grbl_reset_pending = False
            op = self.grbl._grbl_op
            if op is not None:
                op.cancel.set()
            connected = self.grbl._grbl_port_ready()
            written = self.grbl._grbl_write_realtime_locked(b'!')
            self.stop_not_sent |= connected and not written
            self.grbl._grbl_recovery = 'needs_reset'
            # the new generation retired the waiting reset of an earlier Stop: it is requested again
            port = self.grbl.grbl_ser_port
            self._stop_tried = (port, time.monotonic())     # read by _controller_silent()
            brake = None
            if keep_braking and self._grbl_stop_phase == 'braking' and port is not None:
                self._grbl_brake_request += 1
                brake = (self.grbl._grbl_safety_generation, False, self._grbl_brake_request, port)

        if brake is not None:
            self._grbl_arm_brake(*brake)
        self._invalidate_coordinates()
        self._unlock_execution_view()
        if not written:
            self.app.inform.emit('[ERROR_NOTCL] %s' % (
                _("The controller did not take the command. If the machine does not stop, use its emergency stop.")
                if self.grbl._grbl_port_ready() else _("Not connected to a controller.")))
            return False
        self.app.inform.emit('[WARNING_NOTCL] %s %s' % (
            _("Stopped. The controller is in feed hold."), self.grbl._grbl_recovery_text()))
        return True

    def on_grbl_reset(self, keep_position=None, wait_hold=False):
        """The Reset button and recovery button: see _reset_now()."""
        if self._action_ok('reset'):
            self._reset_now(keep_position, wait_hold)

    def _reset_now(self, keep_position=None, wait_hold=False):
        """
        Soft reset of the controller; a worker then waits for the startup banner.

        :param keep_position: True if no motion ran, so the position is still valid and the
            machine does not need Home. None (the Reset button): found from the current state.
        :param wait_hold: True after a feed hold (Stop): the reset byte waits until the hold is complete.
        """
        if self._simulation is not None:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Close the simulation first."))
            return False
        self._unlock_execution_view()
        self._invalidate_configuration()
        self._stop_continuous_jog()
        self._machine_reference_changed('reset')
        self._clear_tool_pause()
        self.sender_io.clear_commanded()
        with self.grbl._grbl_op_lock:
            if keep_position is None:
                op = self.grbl._grbl_op
                keep_position = ((op is None or not op.motion) and not self.grbl._grbl_stream_dirty
                                 and self.grbl._grbl_recovery is None and self._reported_stationary())
            self.grbl._start_seq += 1
            self.grbl._grbl_safety_generation += 1
            self._grbl_brake_request += 1
            op = self.grbl._grbl_op
            if op is not None:
                op.cancel.set()
            port = self.grbl.grbl_ser_port
            self._stop_tried = (port, time.monotonic())
            if wait_hold and port is not None:
                # no reset byte yet: status queries still work, and the hold wait runs in an operation
                self._grbl_stop_phase = 'braking'
                self.grbl._grbl_recovery = 'needs_reset'
                request = self._grbl_brake_request
                generation = self.grbl._grbl_safety_generation
            else:
                self._grbl_stop_phase = None
                written, receive_cleared = self._grbl_send_reset_locked(port)

        if wait_hold and port is not None:
            self._grbl_arm_brake(generation, keep_position, request, port)
            return
        self._grbl_reset_written(written, receive_cleared, keep_position)
        return written

    def _grbl_arm_brake(self, generation, keep_position, request, port):
        """Start the hold wait of a Stop and the deadlines of its reset byte."""
        self._grbl_brake_then_reset_later(generation, keep_position, request, port)
        for delay, final in ((2000, False), (7000, True)):
            QtCore.QTimer.singleShot(delay, lambda final=final: self._grbl_brake_watchdog(
                generation, keep_position, request, port, final))

    def _grbl_send_reset_locked(self, port):
        """
        The reset byte with its receive boundary. The caller holds _grbl_op_lock.

        Everything received before the reset byte belongs to the old controller epoch, so an old
        banner cannot confirm this reset.

        :return: (written, receive_cleared)
        """
        with self.grbl._grbl_receive_lock:
            receive_cleared = self.grbl._grbl_begin_reset_epoch_locked(port) if port is not None else False
            connected = self.grbl._grbl_port_ready()
            written = self.grbl._grbl_write_realtime_locked(b'\x18')
        self.stop_not_sent |= connected and not written
        self.grbl._grbl_reset_pending = written and receive_cleared
        # The byte request is not proof of reset, even when the machine looked Idle.
        self.grbl._grbl_recovery = 'needs_reset'
        if not written:
            self.grbl._grbl_write_realtime_locked(b'!')
        return written, receive_cleared

    def _grbl_reset_written(self, written, receive_cleared, keep_position):
        """The messages after a reset byte (GUI thread), and the wait for its banner."""
        if not written:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Not connected to a controller."))
            return
        if not receive_cleared:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "Could not clear the GRBL receive buffer. Reset was sent, but Home is blocked. Press Reset again."))
            return
        self.app.inform.emit("%s" % _("The controller software reset was sent."))
        self._grbl_confirm_reset_later(self.grbl._grbl_safety_generation, keep_position)

    def _grbl_brake_then_reset_later(self, generation, keep_position, request, port, tries=40):
        """
        Stop: wait for the feed hold to complete, then write the reset byte (GUI thread; it tries
        again every 50 ms while an operation holds the port). If the port is still not free after
        the tries (2 s), the reset is written at once: a stuck operation must not delay it.
        """
        if (self._grbl_stop_phase != 'braking' or self.grbl._grbl_safety_generation != generation
                or self._grbl_brake_request != request or self.grbl.grbl_ser_port is not port):
            return

        def retry():
            QtCore.QTimer.singleShot(
                50, lambda: self._grbl_brake_then_reset_later(generation, keep_position, request, port, tries - 1))

        def write_now():
            self._grbl_brake_write_now(generation, keep_position, request, port)

        def task(op):
            try:
                with self.grbl._grbl_op_lock:
                    if (self._grbl_stop_phase != 'braking' or self._grbl_brake_request != request
                            or self.grbl.grbl_ser_port is not port):
                        # the watchdog wrote the reset while this task waited for a worker, or a newer stop owns it
                        return
                    self._grbl_brake_holding = request
                # the hold wait: at most 5 s from the moment this task holds the port, and at most 1 s with no
                # report (a controller that does not answer is not known to brake)
                deadline = time.monotonic() + 5.0
                silent_limit = time.monotonic() + 1.0
                while True:
                    # observe: an ok that is still pending (a probe move, G4) must not stop the '?' request
                    report = parse_grbl_status_report(self.grbl._grbl_query_status(op, timeout=0.5, observe=True))
                    with self.grbl._grbl_op_lock:
                        ended = (op.failed or op.cancel.is_set()
                                 or op.safety_generation != self.grbl._grbl_safety_generation)
                    if ended:
                        break
                    # stopped: Idle, Alarm (GRBL stops motion there), Hold:0 or Door:0 (ready)
                    if report is not None and (report['state'] in ('Idle', 'Alarm') or (
                            report['state'] in ('Hold', 'Door') and report.get('substate') == '0')):
                        break
                    if report is not None:
                        silent_limit = time.monotonic() + 1.0
                    if time.monotonic() >= min(deadline, silent_limit):
                        break
                    if report is None:
                        time.sleep(0.05)     # a query can fail at once: no busy loop
                with self.grbl._grbl_op_lock:
                    if (self._grbl_brake_request != request or self.grbl.grbl_ser_port is not port
                            or self._grbl_stop_phase != 'braking'):
                        # a newer request, another connection or the watchdog owns the stop now
                        return
                    ended = (ended or op.failed or op.cancel.is_set()
                             or op.safety_generation != self.grbl._grbl_safety_generation)
                    if ended:
                        # a banner, a port error or a stop: nothing more is written here
                        self._grbl_stop_phase = None
                        result = (port, self.grbl._grbl_safety_generation, request)
                    else:
                        written, receive_cleared = self._grbl_send_reset_locked(port)
                        self._grbl_stop_phase = 'reset_sent' if written and receive_cleared else None
                        result = None
                if result is not None:
                    self.brake_ended_sig.emit(result)
                    return
                if not written or not receive_cleared:
                    self.app.inform.emit('[ERROR_NOTCL] %s' % _("Could not send the reset. Press Reset, then Home."))
                    return
                self.app.inform.emit("%s" % _("The controller software reset was sent."))
                self._grbl_reset_task(op, keep_position)
            finally:
                with self.grbl._grbl_op_lock:
                    if (self._grbl_brake_request == request and self.grbl.grbl_ser_port is port
                            and self._grbl_stop_phase is not None):
                        self._grbl_stop_phase = None

        if self.grbl._grbl_op is not None:
            if tries > 0:
                retry()
            else:
                write_now()
        elif not self.grbl._grbl_start_op('reset', task, allow_in_recovery=True):
            if tries > 0:
                retry()
            else:
                write_now()

    def _grbl_brake_write_now(self, generation, keep_position, request, port):
        """Write the reset of a Stop at once (GUI thread), if this request still waits for it."""
        with self.grbl._grbl_op_lock:
            if (self._grbl_stop_phase != 'braking' or self.grbl._grbl_safety_generation != generation
                    or self._grbl_brake_request != request or self.grbl.grbl_ser_port is not port):
                return
            self._grbl_stop_phase = None
            op = self.grbl._grbl_op
            if op is not None:
                op.cancel.set()     # its reader must not take the banner of this reset for an unexpected one
            written, receive_cleared = self._grbl_send_reset_locked(port)
        self._grbl_reset_written(written, receive_cleared, keep_position)

    def _grbl_brake_watchdog(self, generation, keep_position, request, port, final):
        """
        The deadline of a Stop from the press (GUI thread timer). At 2 s the reset is written if the brake task
        does not hold the port yet; at 7 s it is written whatever the task does. A written reset, a newer
        request, another port or a newer reset make this a no-op.
        """
        with self.grbl._grbl_op_lock:
            holding = self._grbl_brake_holding == request
        if final or not holding:
            self._grbl_brake_write_now(generation, keep_position, request, port)

    def _on_brake_ended(self, result):
        """
        The hold wait of a Stop ended without a reset byte (a banner, a port error). Start an
        ordinary reset, but only for the connection, the safety generation and the Stop request
        that this result belongs to.
        """
        port, generation, request = result
        if (self.grbl.grbl_ser_port is port and self.grbl._grbl_safety_generation == generation
                and self._grbl_brake_request == request and self.grbl._grbl_recovery == 'needs_reset'
                and self._grbl_stop_phase is None and not self.grbl._grbl_reset_pending):
            self._reset_now(keep_position=False)

    def _grbl_confirm_reset_later(self, generation, keep_position, tries=40):
        """
        Read the startup banner of a reset when the cancelled operation has freed the port
        (GUI thread; it tries again every 50 ms). Without a confirmation, Home still reads it.
        """
        if self.grbl._grbl_safety_generation != generation or not self.grbl._grbl_reset_pending:
            return
        if self.grbl._grbl_op is not None:
            if tries > 0:
                QtCore.QTimer.singleShot(50, lambda: self._grbl_confirm_reset_later(generation, keep_position, tries - 1))
            else:
                self.app.inform.emit('[WARNING_NOTCL] %s' % self.grbl._grbl_recovery_text())
            return

        self.grbl._grbl_start_op('reset', lambda op: self._grbl_reset_task(op, keep_position), allow_in_recovery=True)

    def _grbl_reset_task(self, op, keep_position):
        """Worker: wait for the banner of the reset that was written, then the state after it."""
        if not self.grbl._grbl_confirm_reset(op):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The controller reset was not confirmed. Press Reset, then Home."))
            return
        # A reset byte alone does not confirm that the spindle stopped.
        if getattr(self._stream_job, 'spindle_finished', False):
            self._stream_job.spindle_finished = False
        self.spindle_state_sig.emit(False)
        # also without keep_position: the status shows the state after the reset, not the old one
        state = self.grbl._grbl_post_reset_state(op)
        with self.grbl._grbl_op_lock:
            if not self.grbl._grbl_active_locked(op) or op.safety_generation != self.grbl._grbl_safety_generation:
                return
            if keep_position and state == 'Idle':
                # no motion ran, and a reset in Idle keeps the position
                self.grbl._grbl_recovery = None
                self.app.inform.emit('[success] %s' % _("Controller reset. The spindle and the coolant are off."))
                return
        self.app.inform.emit('[WARNING_NOTCL] %s' % self.grbl._grbl_recovery_text())

    def _on_resume_button(self, *, pendant_guard=None):
        """Resume button guard: block cycle-start when recovery is needed or a reset is pending.

        After Stop or an error
        the stream is dirty and recovery is latched; sending ~ would restart abandoned motion.
        A healthy Hold->Resume is unaffected: _grbl_recovery is None in that path.

        All safety checks and the write happen in ONE critical section to prevent a worker
        from latching recovery between the check and the write.

        This is the one handler that resumes the stream (the Resume button):
        after a tool change it rechecks the rest of the program with the new TLO under an active machine profile.
        """
        if self._hold_decelerating() or not self._action_ok('resume'):
            return False
        if pendant_guard is not None and pendant_guard() is not None:
            return False
        if self._hold_at_tool_pause():
            return self._end_hold_at_tool_pause(pendant_guard=pendant_guard)
        if not self._plate_removed_ok():
            return False
        if pendant_guard is not None and pendant_guard() is not None:
            return False
        if self._tool_pause is not None and self.grbl._grbl_op is None:
            return self._resume_tool_pause(pendant_guard=pendant_guard)
        if self._tool_recheck_state() is not None:
            return self._start_tool_recheck(pendant_guard=pendant_guard)
        return self._send_cycle_start(pendant_guard=pendant_guard)

    def _start_tool_recheck(self, *, pendant_guard=None):
        """
        Read the setup for the recheck before Resume in a worker: a slow or silent link must not stop the GUI
        (GUI thread). _on_tool_reports_read() goes on.

        :return: True if the read started.
        """
        op = self.grbl._grbl_op
        if op is not None and self._tool_recheck_op is op:
            return False    # a second press: the first one still reads
        state = self._tool_recheck_state()
        self._tool_recheck_op = op
        context = SimpleNamespace(op=op, version=state['version'], generation=self.grbl._grbl_safety_generation,
                                  tool_reports=None, pendant_guard=(None if pendant_guard is None else
                                                                     functools.partial(pendant_guard, aged=False)))

        def read_task():
            try:
                context.tool_reports = self._read_tool_reports()
            except Exception as err:
                self.app.log.exception("ToolGcodeSender._start_tool_recheck() -> %s" % str(err))
                context.tool_reports = (None, None, None)
            self.restart_prepared_sig.emit(SimpleNamespace(context=context))

        self.app.worker_task.emit({'fcn': read_task, 'params': []})
        return True

    def _on_tool_reports_read(self, c):
        """The setup of the recheck was read (GUI thread): check the rest of the job, then resume."""
        if self._tool_recheck_op is c.op:
            self._tool_recheck_op = None
        if (c.op is not self.grbl._grbl_op or c.op is None or c.op.cancel.is_set() or
                c.generation != self.grbl._grbl_safety_generation):
            return      # Stop, Reset or a disconnect told the user
        state = self._tool_recheck_state()
        # the version counts the accepted tool commands: `$G` and `$#` of the read are 2 of them (`$$` is not counted)
        if state is None or (None not in c.tool_reports and state['version'] != c.version + 2):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "The machine state changed during the check of the tool change. Press Resume again."))
            return
        if self._hold_decelerating() or not self._action_ok('resume'):
            return
        if self._tool_change_recheck(c.tool_reports):
            self._send_cycle_start(tool_check=c, pendant_guard=getattr(c, 'pendant_guard', None))

    def _hold_at_tool_pause(self):
        """:return: True if the job waits at its host tool pause and the controller is in a door state or a hold."""
        op = self.grbl._grbl_op
        return (self._tool_pause is not None and (op is None or op.name in MONITOR_OPS)
                and self.grbl._controller_state in ('Hold', 'Door'))

    def _end_hold_at_tool_pause(self, *, pendant_guard=None):
        """
        The Resume of _hold_at_tool_pause() (GUI thread): only the cycle start. No job line starts, so the
        measurement stays and Apply works in Idle; the next Resume goes on with the job.

        :return: True if the cycle start was written.
        """
        # a report gives the substate of the door, but it can be older than the close of the door
        report = self.grbl._grbl_refresh_state()
        substate = self._hold_substate if report is None else str(
            report.get('substate', report['state'].partition(':')[2]))
        if self.grbl._controller_state == 'Door' and substate in ('1', '2', '3'):
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The safety door is not ready. Close the door, wait, then press Resume."))
            return False
        return self._send_cycle_start(_(
            "The door state or the hold ended. The job did not start: press Resume again."),
            pendant_guard=pendant_guard)

    def _send_cycle_start(self, done_text=None, tool_check=None, *, pendant_guard=None):
        """Write the cycle start of a Resume, after the last checks (GUI thread)."""
        with self.grbl._grbl_op_lock:
            if self._hold_decelerating():
                return False
            fence_op = self._grbl_tool_fence_op
            if fence_op is not None and fence_op is self.grbl._grbl_op:
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("Wait for the tool change reply fence before resuming."))
                return False
            if self.grbl._grbl_mpg_owned or self.grbl._grbl_sd_owned:
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "External SD/MPG execution owns the controller. Resume it at its source."))
                return False
            if self.grbl._grbl_tool_command_busy:
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("Wait for the tool change command to finish before resuming."))
                return False
            # Recovery latched (needs_reset or needs_home): block resume
            if self.grbl._grbl_recovery is not None:
                self.app.inform.emit('[ERROR_NOTCL] %s' % self.grbl._grbl_recovery_text())
                return False
            # Reset in progress: block resume
            if self.grbl._grbl_reset_pending:
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("A reset is pending. Wait for the banner."))
                return False
            # Stream dirty but no healthy active operation: abandoned job, block resume
            if self.grbl._grbl_stream_dirty and (
                    self.grbl._grbl_op is None or self.grbl._grbl_op.cancel.is_set() or self.grbl._grbl_op.failed):
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("The previous job was abandoned. Press Reset, then Home."))
                return False
            # A tool command can finish while the operator considers the profile warning.
            if tool_check is not None and (
                    tool_check.op is not self.grbl._grbl_op or tool_check.op.cancel.is_set() or tool_check.op.failed or
                    tool_check.generation != self.grbl._grbl_safety_generation or
                    not self.grbl._grbl_tool_change_pending or self._tool_resume is None or
                    self._tool_resume['version'] != tool_check.version + 2):
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "The machine state changed during the check of the tool change. Press Resume again."))
                return False
            if pendant_guard is not None and pendant_guard() is not None:
                return False
            if self._machine_situation() == 'console_tool':
                # a console M6: nothing acknowledged the tool change yet (a job does it in its stream reader)
                if not self.grbl._grbl_write_realtime_locked(b'\xa3'):
                    self.app.inform.emit('[ERROR_NOTCL] %s' % _("Not connected to a controller."))
                    return False
            if pendant_guard is not None and pendant_guard() is not None:
                return False
            written = self.grbl._grbl_write_realtime_locked(b'~')
        if not written:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Not connected to a controller."))
            return False
        if done_text is None:
            # say only what is known: the byte was written
            if self._tool_pause is not None:    # the preparation of the Resume still runs
                done_text = _("The job did not resume yet. Wait, or press Resume again.")
            elif self.grbl._controller_state == 'Door' and self._hold_substate in ('1', '2', '3'):
                done_text = _("The safety door was not ready. Close the door, wait, then press Resume.")
            elif self.grbl._controller_state == 'Tool':
                done_text = _("Cycle start sent.")    # grblHAL can stay in Tool: it wants $TPW first
            else:
                done_text = _("Controller resumed.")
        self.app.inform.emit("%s" % done_text)
        return True

    def _select_available_excellon(self, *args):
        if self.ui is None:
            return
        combo = self.ui.avoid_exc_combo
        root = self.app.collection.index(1, 0, QtCore.QModelIndex())
        if combo.rootModelIndex() != root:
            combo.setRootModelIndex(root)
        if combo.currentIndex() < 0 and combo.count():
            combo.setCurrentIndex(0)
        self._update_3d_excellon()

    def _update_3d_excellon(self, *args):
        if self.view3d is None:
            return
        shapes = self.view3d.excellon_shapes
        shapes.clear()
        if self.ui.avoid_exc_holes_cb.get_value():
            try:
                objects = self.levelling._avoidance_excellon_objects()
            except ValueError:
                objects = []
            for obj in objects:
                for geo in flatten_shapely_geometry(obj.solid_geometry):
                    shapes.add(shape=geo, color=TOOL_COLOR, layer=0)
        shapes.redraw()

    def _al_read_probe_inputs(self):
        """
        Read and check the probing parameters (GUI thread).

        :return: (travel_z, depth, probe_fr), or None (the user was told why).
        """
        try:
            travel_z = float(self.ui.ptravelz_entry.get_value())
            probe_fr = float(self.ui.feedrate_probe_entry.get_value())
            depth = float(self.ui.pdepth_entry.get_value())
        except (TypeError, ValueError):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The probing parameters are not valid numbers."))
            return None
        if not all(math.isfinite(v) for v in (travel_z, probe_fr, depth)):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The probing parameters are not valid numbers."))
            return None
        if depth >= 0:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The probe Z depth must be negative."))
            return None
        if probe_fr <= 0:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The probe feedrate must be more than zero."))
            return None
        if travel_z <= 0:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The probe travel Z must be more than zero."))
            return None
        return travel_z, depth, probe_fr

    def on_grbl_autolevel(self):
        if self._action_ok('probe'):
            self._queue_probe(False)

    def _check_probe_moves(self, profile, setup, commanded, travel_z, depth, units, feed=None):
        """
        The check of the moves of a probe run, before any is sent: the work points that the controller is commanded
        to, from the live state of the controller (or the declared setup of the profile).

        :param setup: live_setup() of the controller, or None.
        :return: True if the probe may go on (GUI thread; the user was told why when not).
        """
        if setup is None:
            setup = setup_from_profile(profile, None, 'inch' if units == 'IN' else 'mm')
        result = check_probe_moves(profile, setup, commanded, travel_z, depth, units, feed)
        if has_reject(result):
            first = next(v for v in result.violations if v.severity == 'reject')
            message = _('Machine profile "%s": probe not started. Line %d: %s') % (
                profile.name, first.line, first.message)
            report_gate(self.app, FileGate(False, message, result=result))
            self.app.inform.emit('[ERROR_NOTCL] %s' % message)
            return False
        return True

    def _on_probe_checked(self, resume):
        resume()

    def _queue_probe(self, start_after_probe):
        if self.ui.check_mode_cb.get_value() is True:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Turn off check mode before probing."))
            return
        if not self._plate_removed_ok() or self._profile_unusable():
            return
        # read every UI value here, in the GUI thread; the worker must not touch widgets
        inputs = self._al_read_probe_inputs()
        if inputs is None:
            return
        travel_z, depth, probe_fr = inputs
        precision = self._al_read_precision_inputs(travel_z, depth, probe_fr)
        if precision is None:
            return
        if not self.levelling.al_voronoi_geo_storage:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("There are no probe points. Add probe points first."))
            return

        # reserve first: a refused click must not retire the running probe or a valid map
        op = self.grbl._grbl_reserve('probe', motion=True)
        if op is None:
            return
        op.precision_inputs = precision

        points = {key: (value['point'].x, value['point'].y)
                  for key, value in self.levelling.al_voronoi_geo_storage.items()}
        # with an active machine profile the controller is commanded to the work points W = C(D) of the grid points
        # (identity without a correction); the height is stored under the grid point. The moves are checked first:
        # a refused probe must not retire a valid map
        profile = active_profile_of(self.app)
        if profile is None:
            self._start_probe(op, start_after_probe, points, travel_z, depth, probe_fr, {})
            return

        commanded = {key: map_point(profile, x, y) for key, (x, y) in points.items()}
        units = self.app.app_units.upper()
        extra = {}
        if correction_matrix(profile) is not None:
            extra = {'commanded': commanded, 'calibration': calibration_hash(profile)}

        def resume(setup):
            """GUI thread. The controller was read in a worker: Stop, the units or the points may have changed."""
            with self.grbl._grbl_op_lock:
                current = (self.grbl._grbl_active_locked(op) and
                           self.grbl._grbl_safety_generation == op.safety_generation)
            now = {key: (value['point'].x, value['point'].y)
                   for key, value in self.levelling.al_voronoi_geo_storage.items()}
            if not current or now != points or self.app.app_units.upper() != units:
                self.app.inform.emit('[WARNING_NOTCL] %s' % _("Probing was stopped."))
            elif self._check_probe_moves(profile, setup, list(commanded.values()), travel_z, depth, units,
                                         probe_fr):
                self._start_probe(op, start_after_probe, points, travel_z, depth, probe_fr, extra)
                return
            self.grbl._grbl_release(op)

        def check_task():
            handed_over = False
            try:
                # the offsets are read again: a zero, a WCS change or G92 may have changed them since the last read
                setup = self.live_setup(op, profile, None, refresh=True)
                self.probe_checked_sig.emit(lambda: resume(setup))
                handed_over = True
            except _ModalConflict as err:
                self.app.inform.emit('[ERROR_NOTCL] %s' % err)
            finally:
                if not handed_over:
                    self.grbl._grbl_release(op)

        self.app.worker_task.emit({'fcn': check_task, 'params': []})

    def _start_probe(self, op, start_after_probe, points, travel_z, depth, probe_fr, extra):
        """Retire the old map and start the probe worker for the reserved `op` (GUI thread)."""
        context = self.levelling._al_capture_context(replacement=True)
        if context is None:
            self.grbl._grbl_release(op)
            return
        if start_after_probe:
            self._probe_start_op = op
            self._apply_machine_state()

        tol = context.tolerance
        units_cmd = 'G20' if context.units == 'IN' else 'G21'
        probe_timeout = probe_timeout_s(travel_z, depth, probe_fr)

        def worker_task():
            try:
                with self.app.proc_container.new('%s...' % _("Probing")):
                    self.grbl._grbl_probe_run(op, context, points, tol, travel_z, depth, probe_fr,
                                              units_cmd, probe_timeout, **extra)
            finally:
                self.grbl._grbl_release(op)
                if start_after_probe:
                    self.probe_finished_sig.emit(op, context)

        self.app.inform.emit('%s' % _("Sending probing GCode to the controller."))
        self.app.worker_task.emit({'fcn': worker_task, 'params': []})

    def on_grbl_edge_probe(self):
        if self._action_ok('probe'):
            self._queue_edge_probe(center=False)

    def on_grbl_center_probe(self):
        if self._action_ok('probe'):
            self._queue_edge_probe(center=True)

    # the spelling used in the UI text
    on_grbl_centre_probe = on_grbl_center_probe

    def _edge_read_inputs(self):
        """
        Read and check the directional probing parameters (GUI thread).

        :return: (travel_z, distance, feed, pulloff), or None (the user was told why).
        """
        try:
            travel_z = float(self.ui.edge_probe_travelz_entry.get_value())
            distance = float(self.ui.edge_probe_distance_entry.get_value())
            feed = float(self.ui.edge_probe_feed_entry.get_value())
            pulloff = float(self.ui.edge_probe_pulloff_entry.get_value())
        except (TypeError, ValueError):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The edge probing parameters are not valid numbers."))
            return None
        values = (travel_z, distance, feed, pulloff)
        if not all(math.isfinite(value) and value > 0 for value in values):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "The probe Z travel, distance, feedrate and pull-off must be positive finite numbers."))
            return None
        # The wire protocol uses four decimal places; never round a bounded move or a feed to zero.
        if not all(round(value, 4) > 0 for value in values):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "The edge probing parameters must be representable to four decimal places."))
            return None
        return round(travel_z, 4), round(distance, 4), round(feed, 4), round(pulloff, 4)

    def _queue_edge_probe(self, center):
        units = self.app.app_units.upper()
        if units not in ('MM', 'IN'):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The project units must be MM or IN."))
            return
        if str(self.units).upper() != units:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "The probe widget units do not match the project units. Refresh the Sender before probing."))
            return
        if self.ui.check_mode_cb.get_value() is True:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Turn off check mode before probing."))
            return
        if not self._plate_removed_ok():
            return
        inputs = self._edge_read_inputs()
        if inputs is None:
            return
        travel_z, distance, feed, pulloff = inputs

        directions = ['xplus', 'xminus', 'yplus', 'yminus'] if center else [
            self.ui.edge_probe_axis_radio.get_value()]

        # reserve first: a refused click must not retire a running operation
        op = self.grbl._grbl_reserve('probe', motion=True)
        if op is None:
            return
        units_cmd = 'G20' if units == 'IN' else 'G21'
        probe_timeout = probe_timeout_s(distance, 0.0, feed)
        self._edge_probe_op = op
        self.ui.edge_probe_result_label.setText('')
        self._edge_result = None
        self.ui.edge_set_zero_button.setDisabled(True)

        def worker_task():
            try:
                with self.app.proc_container.new('%s...' % _("Probing")):
                    self.grbl._grbl_edge_probe_run(op, units, directions, travel_z, distance, feed, pulloff,
                                                   units_cmd, probe_timeout)
            finally:
                self.grbl._grbl_release(op)

        self.app.inform.emit('%s' % _("Sending probing GCode to the controller."))
        self.app.worker_task.emit({'fcn': worker_task, 'params': []})

    def _on_edge_probe_result(self, result):
        """GUI thread: show a complete directional or centre result; never a partial one."""
        if not isinstance(result, dict):
            return
        if result.get('operation') is not self._edge_probe_op:
            return
        if result.get('safety_generation') != self.grbl._grbl_safety_generation:
            return
        if result.get('units') != self.app.app_units.upper():
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The project units changed while the probing ran. The result was discarded."))
            return
        if result.get('kind') == 'failed':
            return
        frame = result.get('frame')
        wcs = frame[0] if frame else ''
        if result.get('kind') == 'center':
            x, y = result['center']
            text = '%s X%.*f Y%.*f' % (_("Centre:"), self.decimals, x, self.decimals, y)
        elif result.get('kind') == 'edge':
            x, y, z = result['contact']
            text = '%s X%.*f Y%.*f Z%.*f' % (
                _("Contact:"), self.decimals, x, self.decimals, y, self.decimals, z)
        else:
            return
        if wcs:
            text += ' (%s, %s)' % (wcs, result.get('units'))
        self.ui.edge_probe_result_label.setText(text)
        result['report_inches'] = self.grbl._grbl_report_inches      # the scale of the machine reports at the probe
        self._edge_result = result
        self.ui.edge_set_zero_button.setEnabled(self.action_allowed('zero') is None)

    def on_edge_set_zero(self):
        """Make the probed edge (its surface) or the probed centre the work zero of its axes (GUI thread)."""
        result = self._edge_result
        if result is None:
            return
        if result.get('report_inches', self.grbl._grbl_report_inches) != self.grbl._grbl_report_inches:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("The report units changed after the probe. Probe again."))
            return
        radius = self.ui.edge_tool_dia_entry.get_value() / 2.0
        self.set_work_position({}, resolve=lambda op: self._edge_zero_values(op, result, radius))

    def _edge_zero_values(self, op, result, radius):
        """
        The zero values of an edge/centre result, from the machine positions (a worker thread under `op`).
        The contact is turned into machine coordinates with the offset of its probe, so the active WCS
        at the click does not matter. None (nothing is written) when the result is not valid any more.
        """
        def refuse(reason):
            self.app.inform.emit('[WARNING_NOTCL] %s: %s' % (_("Set zero refused"), reason))

        if result.get('safety_generation') != op.safety_generation:
            refuse(_("the controller was stopped or reset after the probing."))
            return None
        if (result.get('units') != str(self.units).upper() or
                result.get('units') != str(self.app.app_units).upper()):
            refuse(_("the units changed after the probing."))
            return None
        try:
            _wcs, offset, report_inches = result['frame']
        except (KeyError, TypeError, ValueError):
            refuse(_("the probe frame is not known. Probe again."))
            return None
        if type(report_inches) is not bool:
            refuse(_("the report units of the probe are not known. Probe again."))
            return None
        # The cached $13 can be stale when the setting changed outside the Sender, so read it live at the
        # write: the fresh machine position and offsets below are in the units that $13 selects now.
        units_text, units_status = self.grbl._grbl_transact(op, '$$', timeout=5.0, echo=False)
        live_setting = parse_grbl_setting(units_text, 13) if units_status == 'ok' else None
        if live_setting not in (0.0, 1.0):
            refuse(_("the report units could not be read. Probe again."))
            return None
        self.grbl._grbl_report_inches = live_setting == 1.0
        if self.grbl._grbl_report_inches != report_inches:
            refuse(_("the report units changed after the probe. Probe again."))
            return None
        text, status = self.grbl._grbl_transact(op, '$#', timeout=5.0, echo=False)
        try:
            if status != 'ok':
                raise ValueError(status)
            records = parse_grbl_offsets(text)
        except ValueError as err:
            refuse(_("the offsets could not be read (%s).") % str(err))
            return None
        active_wcs = self._active_wcs      # read by set_work_position from $G just before this resolve
        if active_wcs is None or active_wcs not in records:
            refuse(_("the active work offset could not be read. Probe again."))
            return None
        try:
            check_wcs_not_rotated(records, active_wcs)
        except ValueError as err:
            refuse("%s. Probe again." % str(err))
            return None
        # parse_grbl_offsets supplies a zero G92 for an absent record; that is not evidence that G92 is
        # clear. Only an absent record needs the fresh report WCO to prove the active offset coherent.
        g92_present = any(line.lstrip().startswith('[G92:') for line in text.splitlines())
        if g92_present and any(abs(value) > 1e-9 for value in records['G92']):
            refuse(_("a G92 offset is active."))
            return None
        report = self._camera_wait_report(op, not g92_present)
        if not g92_present:
            wco = self._fresh_report_wco(report)
            if wco is None:
                refuse(_("the work offset could not be verified. Probe again."))
                return None
            quantum = 0.0001 if live_setting else 0.001     # stock GRBL prints .0001 inch or .001 mm
            if any(abs(found - expected) > 2 * quantum + 1e-9
                   for found, expected in zip(wco, records[active_wcs])):
                refuse(_("the work offset does not match the active offset. Probe again."))
                return None
        mpos = self._report_machine_position(report)
        if mpos is None or str(report.get('state', '')).split(':')[0] != 'Idle':
            refuse(_("the machine position is not known."))
            return None
        scale = grbl_report_scale(result['units'], report_inches)

        def delta(index, work_value):
            # the machine position of the probe result, in the report units
            return (mpos[index] - (work_value / scale + offset[index])) * scale

        if result['kind'] == 'center':
            return {'X': delta(0, result['center'][0]), 'Y': delta(1, result['center'][1])}
        direction = next(iter(result['contacts']))
        axis = direction[0].upper()
        index = 'XY'.index(axis)
        # the tool centre stops 1 radius before the surface: in the + direction the surface is beyond the contact
        return {axis: delta(index, result['contact'][index]) - (radius if direction.endswith('plus') else -radius)}

    def _on_probe_finished(self, op, context):
        if op is not self._probe_start_op:
            self._start_free_button()
            return
        self._probe_start_op = None
        if (op.cancel.is_set() or op.failed or op.safety_generation != self.grbl._grbl_safety_generation or
                not self.levelling._al_context_current(context) or not self.levelling.al_heights_valid or
                self.ui.autolevel_cb.get_value() is not True):
            self._start_free_button()
            return
        self._start_levelled(start_line=1)

    def _al_read_precision_inputs(self, travel_z, depth, probe_fr):
        """Capture optional fine probing parameters before reserving or moving GRBL."""
        if self.ui.precision_probe_cb.get_value() is not True:
            return ()
        try:
            feed = float(self.ui.precision_feed_entry.get_value())
            retract = float(self.ui.precision_retract_entry.get_value())
            valid = all(math.isfinite(v) for v in (feed, retract)) and \
                0.0001 <= feed <= min(probe_fr, 910000.0) and \
                0.0001 <= retract <= travel_z - depth
            # The wire protocol uses four decimal places; never round a limit
            # deeper, a retract above clearance, or a positive feed to zero.
            valid = valid and round(feed, 4) <= probe_fr and round(depth, 4) >= depth and \
                round(travel_z, 4) <= travel_z and round(probe_fr, 4) > 0
        except (TypeError, ValueError):
            valid = False
        if not valid:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "Precision probing needs a positive fine feed no faster than the coarse feed, "
                "and a positive retract within the depth-to-clearance range. "
                "Use probing limits representable to four decimal places."))
            return None
        return round(feed, 4), round(retract, 4)

    def _restore_al_precision(self, target_obj):
        # Store the calibration's units with the job, not in mutable global options.
        # Legacy jobs start with precision disabled and physical defaults in mm.
        options = target_obj.obj_options
        units = self.app.app_units.upper()
        saved_units = options.get('tools_al_precision_units', 'MM')
        scale = 1.0 if saved_units == units else (25.4 if units == 'MM' else 1.0 / 25.4)
        fields = (
            (self.ui.precision_probe_cb, options.get('tools_al_precision_probe', False) is True),
            (self.ui.precision_feed_entry, options.get('tools_al_precision_feed', 10.0) * scale),
            (self.ui.precision_retract_entry, options.get('tools_al_precision_retract', 0.5) * scale),
        )
        blocked = [(widget, widget.blockSignals(True)) for widget, value in fields]
        try:
            for widget, value in fields:
                widget.set_value(value)
        finally:
            for widget, previous in blocked:
                widget.blockSignals(previous)
        self._update_precision_probe_ui()

    def _update_precision_probe_ui(self):
        enabled = self.ui.precision_probe_cb.get_value() is True
        self.ui.precision_feed_entry.setEnabled(enabled)
        self.ui.precision_retract_entry.setEnabled(enabled)

    def on_precision_probe_changed(self, *args):
        self._update_precision_probe_ui()
        target_obj = self.app.collection.get_by_name(self.ui.object_combo.get_value())
        if self._is_supported_target(target_obj):
            target_obj.obj_options.update({
                'tools_al_precision_probe': self.ui.precision_probe_cb.get_value() is True,
                'tools_al_precision_feed': self.ui.precision_feed_entry.get_value(),
                'tools_al_precision_retract': self.ui.precision_retract_entry.get_value(),
                'tools_al_precision_units': self.app.app_units.upper(),
            })

    def probing_gcode(self, storage):
        """The sender probes live, so it has no probing G-code file."""
        return ''

    def ui_connect(self):
        self.ui.al_add_button.clicked.connect(self.levelling.on_add_al_probepoints)
        self.ui.show_al_table.stateChanged.connect(self.levelling.on_show_al_table)

    def ui_disconnect(self):
        try:
            self.ui.al_add_button.clicked.disconnect()
        except (TypeError, AttributeError):
            pass

        try:
            self.ui.show_al_table.stateChanged.disconnect()
        except (TypeError, AttributeError):
            pass

    def reset_fields(self):
        self.levelling.al_heights_valid = False
        self.ui.object_combo.setRootModelIndex(self.app.collection.index(3, 0, QtCore.QModelIndex()))

    def _start_request_current(self, req):
        """:return: True if nothing changed since the request was made (GUI thread; takes no lock)."""
        return (req.seq == self.grbl._start_seq
                and self.levelling._al_context_current(req.al_ctx)
                and self._target() is req.target_obj
                and self.grbl._grbl_safety_generation == req.safety_generation
                and self.levelling._al_map_frame == req.map_frame
                and self.levelling._al_map_imported == req.map_imported)

    @staticmethod
    def _tlo_line(lines):
        """:return: the index of the first line with G43, G43.1 or G49, or None."""
        for index, line in enumerate(lines):
            if any(letter == 'G' and _g_key(value) in ('43.0', '43.1', '49.0') for letter, value in _words(line)):
                return index
        return None

    def _mm_option(self, key, default, units):
        """A length option of the sender, which is stored in mm, in `units`."""
        return float(self.app.options.get(key, default)) / (25.4 if str(units).upper() == 'IN' else 1.0)

    def _seg_len(self, target_obj):
        """The longest piece of a split G1 move, in the units of the G-code text of the job."""
        return (self._mm_option("tools_grbl_seg_len", 1.0, target_obj.units) /
                self.levelling._al_text_scale(target_obj)[1])

    # ------------------------------------------------------------------
    # Run control. T16 replaces build_job() with the levelled job and the write callable
    # ------------------------------------------------------------------
    def _target(self):
        return self.app.collection.get_by_name(self.ui.object_combo.get_value())

    def _job_source(self):
        """:return: (the selected CNCJob, its G-code text), or (None, None) (the user was told why)."""
        target = self._target()
        if not self._is_supported_target(target):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Select a CNCJob object."))
            return None, None
        source = self._job_text(target)
        dialects = [str(name or '').lower()
                    for name in (target.pp_geometry_name, target.pp_excellon_name, target.pp_solderpaste_name)]
        hpgl = re.search(r'^\s*(?:IN\s*;|(?:PU|PD|PA|PR|SP)\s*[-+0-9, ]+;)',
                         SenderGen._COMMENT_PAREN_RE.sub('', source), re.IGNORECASE | re.MULTILINE)
        if hpgl or any(name in ('hpgl', 'roland_mdx_20', 'roland_mdx_540', 'isel_icp_cnc', 'isel_cnc', 'nccad9')
                       for name in dialects):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                'This controller dialect is not supported by the native G-code sender or simulation.'))
            return None, None
        if not source.strip():
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The CNCJob has no G-code. Use Update in the CNCJob UI."))
            return None, None
        return target, source

    def build_job(self, text=None, keep_markers=False):
        """
        Make self.job_lines from the selected CNCJob.

        :param text: the G-code text to make the lines from instead of the source of the CNCJob (the text that the
            machine profile corrected: the correction runs before the comments are removed).
        :param keep_markers: keep the '(MP:FIXED ...)' marker lines of a fixed sequence (the levelled job of an
            active profile: the correction after the levelling needs them).
        :return: True if the job has lines, and each line fits in the GRBL receive buffer.
        """
        target, source = self._job_source()
        if target is None:
            return False
        if text is None:
            text = source
        numbered = SenderGen.clean_lines_numbered(
            text, keep_markers, self.ui.optional_stop_cb.get_value() is True,
            self.ui.block_delete_cb.get_value() is True)
        lines = [line for _number, line in numbered]
        bad_index = validate_stream_lines(lines, *self._line_limits())
        if bad_index is not None:
            self.job_lines = []
            self.job_line_numbers = []
            self.app.inform.emit('[ERROR_NOTCL] %s' % (
                _("Line %d of the G-code is longer than GRBL accepts. The job was not made.") %
                numbered[bad_index][0]))
            return False
        self.job_lines = lines
        self.job_line_numbers = [number for number, _line in numbered]
        self.job_target_name = target.obj_options['name']
        self.job_map_generation = None
        self.job_cumulative = None      # the time estimate belongs to the prepared job that these lines replace
        return bool(self.job_lines)

    def build_levelled_job(self, op=None, apply_profile=True):
        """
        Make self.job_lines from the selected CNCJob, with the height map applied.
        GUI thread. Steps: clean -> refuse a tool length change -> split long G1
        (only if the job is not segmented) -> level (level_gcode_line also splits
        the arcs; the strict mode refuses the moves that it can not compensate) -> with an active machine
        profile: correct the levelled design XY and check the output (the marker lines of the fixed sequences
        stay through the levelling, so the stations keep their machine position).

        :param op: the reserved stream operation: the check reads the live state of the controller through it.
        :param apply_profile: False makes design lines without correction; map calibration is still validated.

        The WCS of the levelling is the one of the bound frame (`_al_map_frame`). A map
        that is not bound yet (an imported map) has none: then the first WCS word of the
        program declares it.

        :return: True if the job has lines.
        """
        inputs = self._level_inputs(op, apply_profile)
        if inputs is None:
            return False
        prepared = SenderGen.prepare_levelled_job(inputs, self._profile_compute, self.levelling.autolevell_gcode,
                                                  self._tlo_line, self._line_limits())
        return self._apply_prepared(prepared)

    def _level_inputs(self, op, apply_profile=True, request=None):
        """
        Read the widgets, the height map and the options of a levelled job (GUI thread).

        :return: a SenderGen._StartInputs with `level` set, or None (the user was told why).
        """
        profile = active_profile_of(self.app)
        if self._al_map_calibration != calibration_hash(profile):
            # the heights belong to the points at C(p) of the correction that was in force at the probe
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "The correction of the machine profile (the calibration) changed after the height map was made. "
                "Probe again."))
            return None
        inputs = self._start_inputs(op, apply_profile)
        if inputs is None:
            return None
        target = inputs.target
        if profile is not None:
            try:
                if not SenderGen.correction_required(inputs.source, target, profile):
                    raise ValueError(_('An already XY-corrected import can not be levelled with a design-frame map. '
                                       'Use the original generated job.'))
            except (CorrectionRefused, ValueError) as err:
                self.app.inform.emit('[ERROR_NOTCL] %s' % str(err))
                return None
        ctx = self.levelling._al_capture_context()
        snapshot = self.levelling._al_capture_apply_input(target, units=ctx.units, require_segmented=False)
        if snapshot is None:
            return None
        home_wcs = None
        if self.levelling._al_map_frame is not None:
            # the frame holds the WCS as GRBL names it ('G54'); the levelling state wants the G number
            home_wcs = float(str(self.levelling._al_map_frame[0])[1:])
        # with a profile the marker lines of the fixed sequences go through the levelling (it keeps comments), so
        # that the correction after it leaves the stations alone
        level = SenderGen._LevelInput(
            method=self.ui.al_method_radio.get_value(), snapshot=snapshot,
            seg_len=self._seg_len(target), home_wcs=home_wcs,
            keep_markers=True, generation=self.levelling._al_generation, request=request)
        return dataclasses.replace(inputs, level=level)

    def _profile_setup(self, op, profile, target=None, units=None, refresh=False, live_modes=False):
        """
        The Setup of the check of a stream: the live state of the controller when the Sender is connected (`op` is
        the reserved operation), else the declared setup of the profile.

        It writes nothing of the Sender (a worker runs it): the GUI thread stores the setup and the key.

        :param target: the CNCJob of a stream; None for a macro (the units are `units` or the app units, no dialect)
        :param refresh: ask the controller for its state again
        :param live_modes: retained for callers; every connected execution uses the reported modal state.
        :return: (Setup, the assumptions that this method adds to the result, the key of the live state or None)
        """
        if target is not None:
            units = target.units
        elif units is None:
            units = self.app.app_units
        units = 'inch' if str(units).upper() in ('IN', 'INCH') else 'mm'
        dialect = None if target is None else target.pp_geometry_name
        live = self.live_setup(op, profile, dialect, refresh=refresh) if op is not None else None
        if live is None:
            return setup_from_profile(profile, dialect, units), [], None
        # Object units and conventional startup modes are not evidence of the execution state.
        # Explicit program words establish missing groups in the checker; the rest stay unverified.
        return live, [], self.live_setup_key

    def _confirm_profile_stream(self, note):
        """Ask the user if the stream goes on although the check has warnings (GUI thread). :return: True if yes."""
        return self._ask_profile_question(note, _("Stream anyway?"))

    def _confirm_profile_resume(self, note):
        """Ask the user if the Resume after a tool change goes on although the recheck has warnings (GUI thread)."""
        return self._ask_profile_question(note, _("Resume anyway?"))

    def _ask_profile_question(self, note, question):
        return self._machine_question(_("Machine profile"), '%s\n%s' % (note, question))

    def _accept_check(self, profile, result):
        """
        Show the result of a check of the stream in the status bar dot and decide: a reject stops it (the violations
        dialog opens), warnings or a partial check ask for a confirmation.

        :return: True if the stream may go on.
        """
        if has_reject(result):
            first = next(v for v in result.violations if v.severity == 'reject')
            message = _('Machine profile "%s": stream not started. Line %d: %s') % (
                profile.name, first.line, first.message)
            report_gate(self.app, FileGate(False, message, result=result))
            self.app.inform.emit('[ERROR_NOTCL] %s' % message)
            return False
        note = None
        if result.status is CheckStatus.VIOLATIONS:
            note = _('Machine profile: %d warnings') % sum(1 for v in result.violations
                                                           if v.kind is not ViolationKind.UNVERIFIED)
        elif result.status is CheckStatus.PARTIAL:
            note = _('Machine profile: partially checked')
        report_gate(self.app, FileGate(note=note, result=result))
        if note is None or self._confirm_profile_stream(note):
            return True
        self.app.inform.emit('[WARNING_NOTCL] %s' % _("Cancelled."))
        return False

    def _prepare_for_stream(self, text, target, profile, op, line_map=None):
        """
        The design text (or the levelled design text) of a stream, corrected by the profile when its calibration is
        on and checked as it will be streamed. Runs before the comments are removed (the markers of a fixed sequence
        are comments).

        :param line_map: optional out-parameter: receives the source line of each line of the corrected text.
        :return: the text to make the lines from, or None (the user was told why; nothing starts).
        """
        outcome = self._profile_compute(text, target, profile, op, line_map)
        return outcome.out if self._profile_present(profile, outcome) else None

    def _profile_compute(self, text, target, profile, op, line_map=None, correct=True, macro=False, refresh=False):
        """
        The machine profile step of a stream with no GUI call and no write of the Sender (a worker can run it): the
        setup of the check, then the correction and the check of `text`. `correct=False` only checks the text.
        A macro (`macro=True`) has no target (None), reads the controller again and runs in its live modal state.
        `refresh=True` reads $G and $# again (the Resume of a tool change pause: the operator may have changed them).

        :return: SenderGen._ProfileOutcome
        """
        live_kwargs = {'refresh': True if op is not None else refresh}
        setup, assumed, setup_key = self._profile_setup(op, profile, target, **live_kwargs)
        outcome = SenderGen._ProfileOutcome(setup=setup, setup_key=setup_key)
        decimals = 4 if target is None else target.coords_decimals
        try:
            if correct:
                correct = SenderGen.correction_required(text, target, profile)
            kwargs = {'line_map': line_map} if correct else {'correct': False}
            outcome.out, outcome.result = prepare_output(text, Purpose.STREAM, setup, profile, decimals, **kwargs)
        except CorrectionRefused as refused:
            outcome.refused = refused
            return outcome
        outcome.result.assumptions.extend(assumed)
        return outcome

    def _profile_present(self, profile, outcome, store=True):
        """
        Store the setup of a profile step and show its result (GUI thread): the refused correction, the status bar
        dot, the violations dialog, the confirmation.

        :return: True if the stream may go on.
        """
        if store:
            self._stream_setup = outcome.setup
            self._stream_setup_key = outcome.setup_key
        refused = outcome.refused
        if refused is not None:
            message = _('Machine profile "%s": stream not started. Correction refused at line %d, %s: %s') % (
                profile.name, refused.line, refused.word, refused.reason)
            report_gate(self.app, FileGate(False, message))
            self.app.inform.emit('[ERROR_NOTCL] %s' % message)
            return False
        return self._accept_check(profile, outcome.result)

    # the state of a simulated controller at its start (the defaults of GRBL and grblHAL after a reset)
    SIMULATED_START = SenderGen.JobStart(pos=(0.0, 0.0, 0.0), units='MM', dist=90, motion=0, feed_mode=94, plane=17,
                                         wcs=54.0, spindle=5)

    def build_stream_job(self, op=None, apply_profile=True, rules=None):
        """
        The job for Start and Save: levelled if 'Level the G-code' is checked. With an active machine profile the
        design text is corrected and checked first (`op`: the reserved stream operation, for the live state).

        :param rules: (M6 policy, (rx_size, max_line)) of a simulated controller; None: the connected controller
        """
        if self.ui.autolevel_cb.get_value() is True:
            return self.build_levelled_job(op, apply_profile)
        inputs = self._start_inputs(op, apply_profile)
        if inputs is None:
            return False
        limits = self._line_limits()
        if rules is not None:
            # the Simulation: the A rule of the live port does not apply (no time estimate for a job with A)
            inputs = dataclasses.replace(inputs, m6_policy=rules[0], a_rule=None, a_linear=False)
            limits = rules[1]
        # the same steps as a Start, here in the calling thread
        prepared = SenderGen.prepare_job(
            inputs, self._profile_compute, limits,
            live_start=None if rules is None else lambda: (self.SIMULATED_START, None))
        if not self._apply_prepared(prepared):
            return False
        return rules is None or self._confirm_units(prepared, simulation=True)

    def _program_edit_applied(self):
        """
        A job runs the applied program. An edit that waits for Apply, or for the save of the G-code editor, is
        refused: the user sees other text than the machine gets.

        :return: True if no edit waits; else the user was told and False.
        """
        console = self.app.ui.grbl_console_dock.widget()
        if isinstance(console, GrblConsole):
            if console.unapplied_edit():
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "The program edit is not applied. Click Apply, or turn off Edit to discard it."))
                return False
            # an open edit without a change: the view goes back to the program that a job runs
            console.edit_button.setChecked(False)
        if self.app.call_source == 'gcode_editor':
            editor = self.app.gcode_editor
            target = self._target()
            if (editor.gcode_obj is target and editor.ui.gcode_editor_tab.code_editor.toPlainText().splitlines() !=
                    (target.source_file or '').splitlines()):
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "The G-code editor has changes that are not in the object. Close the editor first."))
                return False
        return True

    def on_start(self):
        # the edit check is first: a later state refresh can discard the edit of the view
        if not self._program_edit_applied() or not self._action_ok('start'):
            return False
        if self._plate_on_board:
            # Start may already have been approved by automation for this particular job.
            inputs = self._start_inputs(None)
            if inputs is None:
                return False
            name = inputs.target.obj_options['name']
            map_generation = self.levelling._al_generation
            if not self._plate_removed_ok():
                return False
            if (self._target() is not inputs.target or inputs.target.obj_options['name'] != name or
                    self._job_text(inputs.target) != inputs.source or not self._start_options_current(inputs) or
                    self.grbl._start_seq != inputs.seq or self.levelling._al_generation != map_generation or
                    not self._program_edit_applied() or not self._action_ok('start')):
                self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                    "The program or machine state changed while the dialog was open. Press Start again."))
                return False
        self._clear_tool_pause()
        self._sync_ecut_planner_tuning()    # for the time estimate and a probe run before the job
        # the WCO of an earlier session or job is not trusted
        self.grbl._last_wco = None
        owner = self.levelling._al_target_obj
        if owner is not None and not self.job_active() and owner is not self._target():
            self.levelling._clear_probe_data()        # the map was kept for a job whose object is not the selected one
        if self._probe_start_op is not None:
            return False
        self._preview_generation += 1
        if self.ui.autolevel_cb.get_value() is True:
            choice = 'new'
            if self.levelling.al_heights_valid and self.levelling._height_map_is_complete():
                context = self.levelling._al_capture_context()
                seq = self.grbl._start_seq
                safety_generation = self.grbl._grbl_safety_generation
                choice = self._choose_height_map()
                if (not self.levelling._al_context_current(context) or seq != self.grbl._start_seq or
                        safety_generation != self.grbl._grbl_safety_generation):
                    self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                        "The height map, source object or machine state changed. Press Start again."))
                    return
            if choice == 'existing':
                self._start_levelled()
            elif choice == 'new':
                if self.ui.check_mode_cb.get_value() is True:
                    self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                        "Check mode needs an existing height map. Probe first or turn off check mode."))
                    return
                if not self._is_supported_target(self._target()):
                    self.app.inform.emit('[ERROR_NOTCL] %s' % _("Select a CNCJob object."))
                    return
                if not self.build_job():
                    return
                self._console().set_program(self.job_lines)
                target = self._target()
                source = self._job_text(target)
                context = self.levelling._al_capture_context()
                generation = self.grbl._grbl_safety_generation
                start_line = self._choose_start_line(len(self.job_lines), beginning_only=True)
                if start_line is None:
                    return
                if (self.ui.check_mode_cb.get_value() is True or not self.levelling._al_context_current(context) or
                        generation != self.grbl._grbl_safety_generation or
                        self._target() is not target or self._job_text(target) != source):
                    self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                        "The program or machine state changed while the dialog was open. Press Start again."))
                    return
                if start_line != 1:
                    self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                        "Starting from a line with auto-levelling needs an existing height map. "
                        "Probe first, then use the existing map."))
                    return
                self._queue_probe(True)
            return
        # the check of the stream reads the live state of the controller: it needs the operation first
        op = self.grbl._grbl_reserve('stream', motion=True)
        if op is None:
            return False
        inputs = self._start_inputs(op)
        if inputs is None:
            self.grbl._grbl_release(op)
            return False

        limits = self._line_limits()

        def prepare_task():
            try:
                prepared = SenderGen.prepare_job(inputs, self._profile_compute, limits,
                                                 live_start=lambda: self._read_live_start(op))
                if inputs.m6_policy == 'pause' and not inputs.check_mode and prepared.error is None and prepared.lines:
                    self._prepare_job_start(inputs, prepared)
            except Exception as err:
                self.app.log.exception("ToolGcodeSender.on_start() -> %s" % str(err))
                prepared = SenderGen._PreparedJob(inputs=inputs, error=_("The Start failed."))
            self.job_prepared_sig.emit(prepared)

        self._apply_machine_state()
        self.app.inform.emit(_("Preparing the job"))
        self.app.worker_task.emit({'fcn': prepare_task, 'params': []})

    def _read_g92_active(self, op):
        """
        Read `$#` (a worker thread, under `op`).

        :return: (g92_active, offsets_text). g92_active is None if the answer is missing or malformed.
        """
        text, status = self.grbl._grbl_transact(op, '$#', timeout=5.0, echo=False)
        # The offset parser supplies zero for absent records; that is not evidence that G92 is clear.
        if status != 'ok' or not any(line.strip().startswith('[G92:') for line in text.splitlines()):
            return None, text
        try:
            g92 = parse_grbl_offsets(text)['G92']
        except ValueError:
            return None, text
        return any(abs(value) > 1e-9 for value in g92), text

    def _read_live_z_mm(self, op, offsets_text):
        """
        The work Z of the controller now, in mm (a worker thread, under `op`): `$G` for the work coordinate system,
        `?` for the position.

        :return: the Z and its frame, or None if the machine is not Idle or the position is not known
        """
        # read $13 each time: a stale value gives a wrong Z, and the restart moves in the wrong order
        if self._grbl_read_report_units(op) != 'ok' or self.grbl._grbl_report_inches is None:
            return None
        modal_text, status = self.grbl._grbl_transact(op, '$G', timeout=5.0, echo=False)
        report = parse_grbl_status_report(self.grbl._grbl_query_status(op))
        if status != 'ok' or report is None or report['state'] != 'Idle' or op.cancel.is_set():
            return None     # a Z read during motion is not the Z at which the restart moves start
        position = work_position(report)
        try:
            wcs = parse_grbl_active_wcs(modal_text)
            frame = self._restart_frame(float(wcs[1:]), offsets_text)
            if position is None and 'mpos' in report:
                if frame[2] is None:
                    return None
                offset = parse_grbl_work_offset(offsets_text, wcs)
                position = tuple(m - o for m, o in zip(report['mpos'], offset))
        except ValueError:
            return None
        if position is None or len(position) < 3:
            return None
        z = position[2] * (25.4 if self.grbl._grbl_report_inches else 1.0)
        return (z, frame) if math.isfinite(z) else None

    def _restart_frame(self, wcs, offsets_text):
        records = parse_grbl_offsets(offsets_text)
        to_mm = grbl_report_scale('MM', self.grbl._grbl_report_inches)
        # parse_grbl_offsets supplies zero for a missing TLO, not evidence for a frame change.
        tlo = records.get('TLO') if any(line.strip().startswith('[TLO:') for line in offsets_text.splitlines()) else None
        tlo_z = tlo[2] if isinstance(tlo, tuple) else tlo
        return (wcs, {float(name[1:]): value[2] * to_mm for name, value in records.items()
                      if re.fullmatch(r'G5[4-9](\.[1-3])?', name)},
                None if tlo_z is None else tlo_z * to_mm)

    def _prepare_job_start(self, inputs, prepared):
        """
        The M6 policy 'pause' (a worker thread, under inputs.op): read the controller state at the Start and
        check that the job can pause at each M6 line and resume. Nothing is written to the controller after the
        reads. It sets prepared.job_start, or prepared.error (the Start is refused).
        """
        lines = prepared.lines
        if not any(SenderGen._has_m6(line) for line in lines):
            return
        start, _tlo, error = self._read_job_start(inputs.op)
        if error is not None:
            prepared.error = error
            return
        numbers = prepared.numbers or list(range(1, len(lines) + 1))
        reason = SenderGen.check_tool_change_job(
            lines, numbers, inputs.travel_z, inputs.units, inputs.decimals, inputs.spindle_dwell, start)
        if reason is not None:
            prepared.error = reason
            return
        prepared.job_start = start

    def _read_live_start(self, op):
        """:return: (SenderGen.JobStart, None) with every mode that an arc split needs, or (None, the reason)"""
        start, _tlo, error = self._read_job_start(op, g92_allowed=True)
        if error is None and None in (start.dist, start.plane, start.feed_mode, start.units):
            start, error = None, _("Could not read the state of the controller. The job was not started.")
        return start, error

    def _read_job_start(self, op, g92_allowed=False, machine=None):
        """
        Read the state of the controller at the Start (a worker thread, under `op`): `$$` units, `$G`, `$#`, `?`.
        Nothing is written to the controller after the reads.

        :param g92_allowed: False refuses an active G92 (a tool change pause can not be resumed with it)
        :param machine: a dict that gets the machine state ('state') and the frame of the position ('frame', in mm,
            see SenderGen.restart_preamble)
        :return: (SenderGen.JobStart, TLO or None if `$#` has no TLO record, None) or (None, None, the reason)
        """
        refused = _("Could not read the state of the controller. The job was not started.")
        if self._grbl_read_report_units(op) != 'ok' or self.grbl._grbl_report_inches is None:
            return None, None, refused
        modal_text, status = self.grbl._grbl_transact(op, '$G', timeout=5.0, echo=False)
        try:
            modal = _live_modal(modal_text if status == 'ok' else '')
        except _ModalConflict as err:
            return None, None, str(err)
        g92_active, offsets_text = self._read_g92_active(op)
        report = parse_grbl_status_report(self.grbl._grbl_query_status(op))
        if status != 'ok' or g92_active is None or report is None or op.cancel.is_set():
            return None, None, refused
        if g92_active and not g92_allowed:
            return None, None, _("A G92 offset is active. A tool change pause cannot be resumed. "
                                 "Clear G92 or choose the M6 policy Send or Skip.")
        try:
            records = parse_grbl_offsets(offsets_text)
            check_wcs_not_rotated(records, modal['wcs'])
        except ValueError as err:
            return None, None, str(err)
        tlo = records['TLO'] if any(line.strip().startswith('[TLO:') for line in offsets_text.splitlines()) else None
        position = work_position(report)
        if position is None and 'mpos' in report and modal['wcs'] is not None:
            if tlo is None:
                return None, None, refused
            try:
                offset = parse_grbl_work_offset(offsets_text, modal['wcs'])
                position = tuple(m - o for m, o in zip(report['mpos'], offset))
                if len(report['mpos']) > 3 and (self.grbl._grbl_caps or {}).get('axes') == 'XYZA':
                    position += (report['mpos'][3] - records[modal['wcs']][3] - records['G92'][3] -
                                 (tlo[3] if isinstance(tlo, tuple) and len(tlo) > 3 else 0.0),)
            except (ValueError, KeyError, IndexError):
                position = None
        if position is None:
            return None, None, refused
        # the positions and the feed of GRBL are in the report units ($13); the JobStart holds the units that the
        # controller runs the first line in ($G G20/G21), not the units of the CNCJob object
        start_units = {'inch': 'IN', 'mm': 'MM'}.get(modal['units'])
        if start_units is None:
            return None, None, refused
        scale = grbl_report_scale(start_units, self.grbl._grbl_report_inches)
        feed = None if modal['feed'] is None else modal['feed'] * scale
        live = tuple(v * scale for v in position[:3])
        if (self.grbl._grbl_caps or {}).get('axes') == 'XYZA' and len(position) > 3:
            scaled = scale_position(position, scale, self._a_axis_linear())     # the rotary A is in degrees
            if len(scaled) < 4:
                return None, None, _("The controller did not report whether its A axis is linear or rotary ($376). "
                                     "Set the report units ($13) to the units of the program. The job was not started.")
            live += (scaled[3],)
        start = SenderGen.JobStart.from_live(live, start_units, modal, feed=feed,
                                             spindle=modal['spindle'], speed=modal['speed'],
                                             coolant=modal['coolant'] or ())
        if machine is not None:
            machine['state'] = report['state']
            machine['frame'] = self._restart_frame(start.wcs, offsets_text)
        return start, tlo, None

    def _rapid_mm_min(self, profile):
        """The rapid rate (mm/min) for the time estimate (GUI thread)."""
        port = self.grbl.grbl_ser_port
        if port is not None and self._ecut_settings_capable(port):
            try:
                axes = port.get_motion_settings()['axes']
                return min(axes[0]['max_velocity_mm_s'], axes[1]['max_velocity_mm_s']) * 60.0
            except (serial.SerialException, OSError, KeyError, IndexError, TypeError) as err:
                log.warning("ToolGCodeSender -> no E-Cut speeds for the time estimate: %s" % str(err))
        return SenderEstimate.rapid_rate(self._grbl_settings, None if profile is None else profile.rapid_max)

    def _estimate_motion(self):
        """:return: the accelerations for the time estimate (GUI thread), or None when they are not known"""
        port = self.grbl.grbl_ser_port
        if port is None or not self._ecut_settings_capable(port):
            return SenderEstimate.motion_of(self._grbl_settings)
        try:
            settings = port.get_motion_settings()
            values = {}
            for i in range(3):
                acceleration = settings['axes'][i]['acceleration_mm_s2']
                deceleration = settings['axes'][i]['deceleration_mm_s2']
                # no deceleration of its own: the controller uses the acceleration
                values[120 + i] = acceleration if deceleration is None else min(acceleration, deceleration)
            return SenderEstimate.motion_of({**values, 11: settings['hardware']['junction_deviation_mm']},
                                            settings['hardware'])
        except (serial.SerialException, OSError, KeyError, IndexError, TypeError):
            return None

    def _start_inputs(self, op, apply_profile=True):
        """
        Read the widgets and the options for the preparation of a stream job (GUI thread).

        :return: a SenderGen._StartInputs, or None (the user was told why).
        """
        target, source = self._job_source()
        if target is None:
            return None
        if apply_profile and self._profile_unusable():
            return None
        profile = active_profile_of(self.app) if apply_profile else None
        if op is not None:
            # from the Start reservation on, a delete or a rename of this CNCJob is refused (sender_job_uses)
            self.job_target_name = target.obj_options['name']
        with self.grbl._grbl_op_lock:
            seq = self.grbl._start_seq
            generation = self.grbl._grbl_safety_generation
        return SenderGen._StartInputs(
            op=op, target=target, source=source, check_mode=self.ui.check_mode_cb.get_value() is True,
            autolevel=self.ui.autolevel_cb.get_value() is True,
            optional_stop=self.ui.optional_stop_cb.get_value() is True,
            block_delete=self.ui.block_delete_cb.get_value() is True,
            arc_mode=self.app.options.get("tools_grbl_arc_mode", 'split'),
            arc_segment=self.levelling._al_arc_segment(target), units=target.units,
            decimals=target.coords_decimals, profile=profile,
            poll_ms=int(self.app.options.get("tools_grbl_status_ms", 200)), seq=seq, generation=generation,
            rapid_mm_min=self._rapid_mm_min(active_profile_of(self.app)), m6_policy=self._effective_m6_policy(),
            a_rule=self._a_axis_rule(), motion=self._estimate_motion(),
            a_linear=self._a_axis_linear() is not False,  # Missing $376: A may depend on live units.
            travel_z=target.z_move,
            spindle_dwell=float(self.app.options.get("tools_grbl_spindle_dwell", 3.0)),
            options=self._start_options(target))

    def _start_options(self, target):
        """
        The widgets and the options that a prepared job was made with (GUI thread). A change of one of them during
        the preparation or in a dialog makes the prepared job old: nothing is sent, the user presses Start again.
        """
        ui = self.ui
        options = {
            'check_mode_cb': ui.check_mode_cb.get_value(),
            'autolevel_cb': ui.autolevel_cb.get_value(),
            'optional_stop_cb': ui.optional_stop_cb.get_value(),
            'block_delete_cb': ui.block_delete_cb.get_value(),
            'al_method_radio': ui.al_method_radio.get_value(),
            'single_block_cb': ui.single_block_cb.isChecked(),
        }
        for key in ('tools_grbl_arc_mode', 'tools_grbl_arc_segment', 'tools_grbl_spindle_dwell',
                    'tools_grbl_seg_len', 'tools_grbl_m6_policy'):
            options[key] = self.app.options.get(key)
        options['profile'] = active_profile_of(self.app)
        options['target'] = (target.units, target.coords_decimals, target.z_move)
        return options

    def _on_start_option_toggled(self, *_args):
        """An option box of the job changed (GUI thread): a Start that has not sent its first line becomes old."""
        with self.grbl._grbl_op_lock:
            if self.grbl._grbl_op is not None and self.grbl._grbl_op.name == 'stream':
                self.grbl._grbl_op.option_toggled = True

    def _start_option_changed(self, op):
        """:return: True if an option changed after the Start was handed to the stream worker (any thread)"""
        options = op.__dict__.get('start_options')
        return options is not None and (op.__dict__.get('option_toggled', False) or any(
            self.app.options.get(key) != value for key, value in options.items()))

    def _start_options_current(self, inputs):
        return inputs.options is None or inputs.options == self._start_options(inputs.target)

    def _effective_m6_policy(self, caps=None, port=None):
        """:return: 'send', 'skip' or 'pause' on a controller with no manual or automatic tool change and no
        E-Cut port, else 'native' (GUI thread).

        :param caps: the capabilities and `port` the port of a simulated controller; None: the live controller
        """
        if caps is None:
            caps, port = self.grbl._grbl_caps or {}, self.grbl.grbl_ser_port
        if (caps.get('manual_tool_change', False) or caps.get('automatic_tool_change', False) or
                callable(getattr(port, 'prepare_program', None))):
            return 'native'
        policy = self.app.options.get("tools_grbl_m6_policy", 'pause')
        return policy if policy in ('send', 'skip', 'pause') else 'pause'

    def _apply_prepared(self, prepared):
        """
        Take a prepared job (GUI thread): show the check of the machine profile and the errors, then make
        the job lines.

        :return: True if the job has lines.
        """
        inputs = prepared.inputs
        self.job_lines = []
        self.job_line_numbers = []
        if not self._present_prepared(prepared, store=True):
            return False
        if inputs.profile is None:
            self._stream_setup = self._stream_setup_key = None
        self.job_lines = prepared.lines
        self.job_line_numbers = prepared.numbers
        self.job_cumulative = prepared.cumulative
        self.job_target_name = inputs.target.obj_options['name']
        self.job_map_generation = None if inputs.level is None else inputs.level.generation
        return True

    def _present_prepared(self, prepared, store):
        if prepared.profile is not None and not self._profile_present(prepared.inputs.profile, prepared.profile, store=store):
            return False
        if prepared.error is not None:
            if prepared.error:
                self.app.inform.emit('[ERROR_NOTCL] %s' % prepared.error)
            return False
        for message in prepared.diagnostics:
            self.app.inform.emit(message)
        if prepared.split_count:
            self.app.inform.emit('%s: %d' % (_("Arc moves split into line moves"), prepared.split_count))
        return bool(prepared.lines)

    def _on_job_prepared(self, prepared):
        """Slot of job_prepared_sig (GUI thread): the job is ready. Check it, then start the stream."""
        inputs = prepared.inputs
        op = inputs.op
        req = None if inputs.level is None else inputs.level.request
        if not self._prepared_current(inputs, req):
            self._start_abandoned(op)
            return
        if not self._apply_prepared(prepared):
            self.grbl._grbl_release(op)
            self._start_free_button()
            return
        if prepared.outside > 0 and not self._confirm_outside_map(prepared.outside):
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Cancelled."))
            self.grbl._grbl_release(op)
            self._start_free_button()
            return
        if not self._confirm_units(prepared):
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Cancelled."))
            self.grbl._grbl_release(op)
            self._start_free_button()
            return
        # the dialog was open: the Start can be old now
        if not self._prepared_current(inputs, req):
            self._start_abandoned(op)
            return
        self._m6_policy = inputs.m6_policy
        self._job_start = prepared.job_start
        op.job_inputs = inputs
        op.live_start = prepared.live_start
        self._start_stream_worker(op, tuple(prepared.lines), tuple(prepared.numbers or ()),
                                  inputs.check_mode, inputs.poll_ms, req)

    def _prepared_current(self, inputs, req):
        """:return: True if the Start (and its levelled request, if any) of a prepared job is the current one."""
        return (self._start_current(inputs.op, inputs.seq, inputs.generation, inputs.target, inputs.source) and
                (self.ui.check_mode_cb.get_value() is True) == inputs.check_mode and
                self._start_options_current(inputs) and (req is None or self._start_request_current(req)))

    def _confirm_units(self, prepared, simulation=False):
        """
        A program with no G20/G21 runs in the units of the controller. Ask if they are not the ones of the object
        and of the preview (GUI thread).

        :return: True if the job may go on.
        """
        start = prepared.live_start
        if not prepared.no_units or start is None or start.units == str(prepared.inputs.units).upper():
            return True
        names = {'MM': _("mm"), 'IN': _("inch")}
        live, preview = names[start.units], names.get(str(prepared.inputs.units).upper(), prepared.inputs.units)
        text = _("The program does not set its units (G20/G21). The controller runs it in %s, "
                 "the preview shows %s.") % (live, preview)
        if prepared.size is not None:
            width, height = prepared.size
            factor = 25.4 if start.units == 'IN' else 1.0 / 25.4
            text += '\n%s' % (_("Size on the machine: %g x %g %s (%g x %g %s). Size in the preview: %g x %g %s.") % (
                round(width, 4), round(height, 4), live, round(width * factor, 4), round(height * factor, 4), preview,
                round(width, 4), round(height, 4), preview))
        msgbox = FCMessageBox(parent=self.app.ui)
        title = _("Units of the program")
        msgbox.setWindowTitle(title)
        msgbox.setText('<b>%s</b>' % title)
        msgbox.setInformativeText('%s\n%s' % (text, _("Simulate anyway?") if simulation else _("Start anyway?")))
        msgbox.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        bt_yes = msgbox.addButton(_('Yes'), QtWidgets.QMessageBox.ButtonRole.YesRole)
        bt_no = msgbox.addButton(_('No'), QtWidgets.QMessageBox.ButtonRole.NoRole)
        msgbox.setDefaultButton(bt_no)
        msgbox.exec()
        return msgbox.clickedButton() == bt_yes

    def _choose_height_map(self):
        msgbox = FCMessageBox(parent=self.app.ui)
        msgbox.setWindowTitle(_("Height map"))
        msgbox.setText(_("A height map is available. Generate a new map or use the existing one?"))
        msgbox.setIcon(QtWidgets.QMessageBox.Icon.Question)
        new_button = msgbox.addButton(_('Generate New'), QtWidgets.QMessageBox.ButtonRole.YesRole)
        existing_button = msgbox.addButton(_('Use Existing'), QtWidgets.QMessageBox.ButtonRole.NoRole)
        cancel_button = msgbox.addButton(_('Cancel'), QtWidgets.QMessageBox.ButtonRole.RejectRole)
        msgbox.setDefaultButton(cancel_button)
        msgbox.exec()
        if msgbox.clickedButton() == new_button:
            return 'new'
        if msgbox.clickedButton() == existing_button:
            return 'existing'
        return 'cancel'

    def _start_free_button(self):
        """A levelled Start ended before the stream: the Start button works again (GUI thread)."""
        if self.grbl._grbl_op is None and not self._kept_across_reset:
            self._apply_machine_state()

    def _confirm_outside_map(self, count, save=False):
        """
        Ask the user if the levelled job starts (or is saved) although some of its points are outside the height
        map (GUI thread).

        :return: True if the user answered Yes.
        """
        msgbox = FCMessageBox(parent=self.app.ui)
        title = _("Height map")
        msgbox.setWindowTitle(title)
        msgbox.setText('<b>%s</b>' % title)
        msgbox.setInformativeText((_("%d points of the job are outside the height map. Save?") if save else
                                   _("%d points of the job are outside the height map. Start?")) % count)
        msgbox.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        bt_yes = msgbox.addButton(_('Yes'), QtWidgets.QMessageBox.ButtonRole.YesRole)
        bt_no = msgbox.addButton(_('No'), QtWidgets.QMessageBox.ButtonRole.NoRole)
        msgbox.setDefaultButton(bt_no)
        msgbox.exec()
        return msgbox.clickedButton() == bt_yes

    def _confirm_imported_frame(self):
        """
        Ask the user if the machine frame is the one of the imported height map (GUI thread).

        :return: True if the user answered Yes.
        """
        msgbox = FCMessageBox(parent=self.app.ui)
        title = _("Imported height map")
        msgbox.setWindowTitle(title)
        msgbox.setText('<b>%s</b>' % title)
        msgbox.setInformativeText(_(
            "This height map was imported. It has no machine frame. "
            "Is the machine in the same WCS and zero as when the map was made?"))
        msgbox.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        bt_yes = msgbox.addButton(_('Yes'), QtWidgets.QMessageBox.ButtonRole.YesRole)
        bt_no = msgbox.addButton(_('No'), QtWidgets.QMessageBox.ButtonRole.NoRole)
        msgbox.setDefaultButton(bt_no)
        msgbox.exec()
        return msgbox.clickedButton() == bt_yes

    @staticmethod
    def _frames_match(live, bound, tolerance=1e-4):
        """
        :return: True if the 2 frames (active_wcs, offset, report_inches) are the same: the same WCS and
            report units, and each axis of the offset within `tolerance` (machine units).
        """
        if live is None or bound is None:
            return False
        if live[0] != bound[0] or bool(live[2]) != bool(bound[2]) or len(live[1]) != len(bound[1]):
            return False
        return all(abs(a - b) <= tolerance for a, b in zip(live[1], bound[1]))

    def _start_levelled(self, start_line=None):
        """
        Phase 0 of a levelled Start (GUI thread): make the request, ask about an imported map, reserve
        the operation 'frame' and read the live frame in a worker (phase 1). _on_frame_ready() goes on.
        """
        # the G-code editor can be open and changed after the probing
        if not self._program_edit_applied():
            return
        # widget values are read here, before the request
        check_mode = self.ui.check_mode_cb.get_value() is True
        target = self._target()
        if not self._is_supported_target(target):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Select a CNCJob object."))
            return
        if not self.grbl._grbl_port_ready():
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Not connected to a controller."))
            return
        ctx = self.levelling._al_capture_context()
        if self.levelling._al_capture_apply_input(target, units=ctx.units, require_segmented=False) is None:
            return
        units_cmd = 'G20' if ctx.units == 'IN' else 'G21'

        # each Start adds 1; the sequence number and the safety generation are read in 1 locked section
        with self.grbl._grbl_op_lock:
            self.grbl._start_seq += 1
            seq = self.grbl._start_seq
            safety_generation = self.grbl._grbl_safety_generation
        req = _StartRequest(seq, ctx, target, self.levelling._al_map_frame, self.levelling._al_map_imported,
                            safety_generation, check_mode)
        req.start_line = start_line

        if req.map_imported:
            if not self._confirm_imported_frame():
                self.app.inform.emit('[WARNING_NOTCL] %s' % _("Cancelled."))
                return
            if not self._start_request_current(req):
                self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                    "The height map, the object or the machine state changed while the dialog was open. "
                    "Press Start again."))
                return

        op = self.grbl._grbl_reserve('frame', motion=False)
        if op is None:
            return

        def worker_task():
            result = {'error': _("The Start failed.")}
            try:
                result = self._grbl_frame_run(op, units_cmd)
            except (serial.SerialException, OSError) as err:
                self.app.log.error("ToolGcodeSender._start_levelled() -> %s" % str(err))
                with self.grbl._grbl_op_lock:
                    self.grbl._grbl_failure_locked(op, 'port_error')
                result = {'error': '%s: %s' % (_("The serial port failed"), str(err))}
            except Exception as err:
                self.app.log.exception("ToolGcodeSender._start_levelled() -> %s" % str(err))
            finally:
                # the GUI hears about it only after the port is free
                self.grbl._grbl_release(op)
                self.frame_ready_sig.emit(req, result)

        self._apply_machine_state()
        self.app.worker_task.emit({'fcn': worker_task, 'params': []})

    def _grbl_frame_run(self, op, units_cmd):
        """
        Phase 1 of a levelled Start (a worker thread, operation 'frame', no motion): GRBL must be Idle,
        then read its frame.

        :return: see _grbl_read_live_frame().
        """
        state = parse_grbl_status_state(self.grbl._grbl_query_status(op))
        if op.cancel.is_set():
            return {'error': _("The Start was stopped."), 'cancelled': True}
        if state == 'Check':
            return {'error': _("GRBL is in check mode. Send $C in the console, or press Reset.")}
        if state != 'Idle':
            return {'error': '%s: %s.' % (_("GRBL must be Idle to start the job. State"), state or _("no answer"))}
        return self.grbl._grbl_read_live_frame(op, units_cmd)

    def _on_frame_ready(self, req, result):
        """
        Slot of frame_ready_sig (GUI thread): phase 1 ended and the port is free. Bind or compare the frame,
        make the levelled job, reserve the operation 'stream' and start phase 2.
        """
        if not self._start_request_current(req):
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The Start request is old (the map, the object or the machine state changed). Press Start again."))
            self._start_free_button()
            return
        if 'error' in result:
            self.app.inform.emit('%s %s' % (
                '[WARNING_NOTCL]' if result.get('cancelled') else '[ERROR_NOTCL]', result['error']))
            self._start_free_button()
            return

        frame = result['frame']
        if self.levelling._al_map_imported and self.levelling._al_map_frame is None:
            # the first Start with this imported map binds it to the live frame
            self.levelling._al_map_frame = frame
            req.map_frame = frame
        elif not self._frames_match(frame, self.levelling._al_map_frame):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "The machine frame (WCS or work offset) changed after the height map was made. Probe again."))
            self._start_free_button()
            return

        # the check of the stream reads the live state of the controller: it needs the operation first
        op = self.grbl._grbl_reserve('stream', motion=True)
        if op is None:
            self._start_free_button()
            return
        inputs = self._level_inputs(op, request=req)
        if inputs is None:
            self.grbl._grbl_release(op)
            self._start_free_button()
            return
        req.confirmed_tlo = result.get('tlo')
        inputs = dataclasses.replace(inputs, check_mode=req.check_mode,
                                     level=dataclasses.replace(inputs.level, live_modes=result.get('modes')))
        self.app.inform.emit(_("Preparing the job"))

        limits = self._line_limits()

        def level_task():
            try:
                prepared = SenderGen.prepare_levelled_job(
                    inputs, self._profile_compute, self.levelling.autolevell_gcode, self._tlo_line, limits)
                if inputs.m6_policy == 'pause' and not inputs.check_mode and prepared.error is None and prepared.lines:
                    self._prepare_job_start(prepared.inputs, prepared)
            except Exception as err:
                self.app.log.exception("ToolGcodeSender._on_frame_ready() -> %s" % str(err))
                prepared = SenderGen._PreparedJob(inputs=inputs, error=str(err))
            self.job_prepared_sig.emit(prepared)

        self.app.worker_task.emit({'fcn': level_task, 'params': []})

    def _choose_start_line(self, line_count, beginning_only=False):
        dialog = GrblStartDialog(line_count, self.app.ui)
        cumulative = self.job_cumulative
        dialog.layout().insertWidget(0, QtWidgets.QLabel('%s ≈ %s' % (
            _("Estimated time"), SenderEstimate.clock_text(
                SenderEstimate.remaining(cumulative, 0, self._feed_override_pct, self._rapid_override_pct)
                if cumulative else None))))
        if beginning_only:
            dialog.start_radio.setEnabled(False)
            reason = QtWidgets.QLabel(_("A new height map must start at the beginning.\n"
                                       "Probe first and use the existing map to start from a line."))
            reason.setWordWrap(True)
            dialog.layout().insertWidget(0, reason)
        elif self.ui.check_mode_cb.get_value() is True:
            dialog.layout().insertWidget(0, QtWidgets.QLabel(_("Check mode: validate without motion.")))
        policy = self._effective_m6_policy()
        if policy in ('skip', 'send'):
            target = self._target()
            text = self._job_text(target) if self._is_supported_target(target) else ''
            if any(SenderGen._has_m6(line) for line in SenderGen.clean_lines(text)):
                dialog.layout().insertWidget(0, QtWidgets.QLabel(
                    _("The tool changes (M6) are removed from the job.") if policy == 'skip' else
                    _("M6 is sent to the controller.")))
        try:
            if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
                return None
            return dialog.line_entry.get_value() if dialog.start_radio.get_value() == 'line' else 1
        finally:
            dialog.deleteLater()

    def _start_stream_worker(self, op, lines, numbers, check_mode, poll_ms, req=None, resume_from=None,
                             resume_lines=None, resumed_lines=None):
        """
        Start the stream worker under the reserved operation `op` (GUI thread). `req`: a levelled Start.
        `resume_from`, `resume_lines`, `resumed_lines`: the Resume of a host tool change (the index of the line
        to go on with, the preamble and the rest of the job): no start line dialog and no restart preparation.
        """
        self._console().set_program(lines)
        self.sender_io.on_job_start()
        target = self._target()
        source = self._job_text(target)
        seq = self.grbl._start_seq
        generation = self.grbl._grbl_safety_generation
        self._apply_machine_state()
        if resume_from is not None:
            start_line = 1
        else:
            start_line = (req.start_line if req is not None and req.start_line is not None
                          else self._choose_start_line(len(lines)))
        with self.grbl._grbl_op_lock:
            current = (self.grbl._grbl_active_locked(op) and not op.cancel.is_set() and
                       generation == self.grbl._grbl_safety_generation and seq == self.grbl._start_seq)
        mode_changed = resume_from is None and (
            (self.ui.check_mode_cb.get_value() is True) != check_mode or
            (op.job_inputs is not None and not self._start_options_current(op.job_inputs)))
        if start_line is None or not current or mode_changed or self._target() is not target or self._job_text(target) != source:
            self.grbl._grbl_release(op)
            self._start_free_button()
            if op.cancel.is_set():
                self._stream_result = {}
                self.stream_ended_sig.emit('stopped')
            if start_line is not None:
                self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                    "The program or machine state changed while the dialog was open. Press Start again."))
            return
        if self._profile_unusable():
            self.grbl._grbl_release(op)
            self._start_free_button()
            return
        profile = active_profile_of(self.app)
        context = SimpleNamespace(op=op, target=target, source=source, seq=seq, generation=generation, lines=lines,
                                  numbers=numbers, check_mode=check_mode, poll_ms=poll_ms, req=req,
                                  start_line=start_line, profile=profile,
                                  resume=self._tool_pause if resume_from is not None else None)
        if resume_from is not None:
            def resume():
                # the Resume rechecked the preamble and the rest of the job with a fresh read of the controller
                op.resume_pause = context.resume     # comes back if the worker refuses the start
                self._clear_tool_pause()
                self._start_stream_launch(op, target, lines, numbers, check_mode, poll_ms, req,
                                          (resume_lines, resume_from, resumed_lines), keep_clock=True)
            self._verify_live_setup(context, resume)
            return
        if start_line == 1:
            self._verify_live_setup(context, lambda: self._start_stream_launch(
                op, target, lines, numbers, check_mode, poll_ms, req, None))
            return
        self._verify_live_setup(context, lambda: self._start_from_line(context))

    def _verify_live_setup(self, c, then):
        """
        Compare the live setup with the one of the machine profile check, then call `then` (GUI thread). The
        controller is asked in a worker: a slow or silent link must not stop the GUI.

        :param c: the context of a Start, or of the Resume of a tool change (c.resume)
        """
        if c.profile is None or self._stream_setup_key is None:
            then()
            return
        c.verified = then
        key, dialect = self._stream_setup_key, None if c.target is None else c.target.pp_geometry_name

        def verify_task():
            prepared = SenderGen._PreparedRestart()
            try:
                if self.live_setup_changed(key, c.op, c.profile, dialect):
                    prepared.error = (_(
                        "The offsets, the WCS, G92 or the tool length offset of the controller changed after the "
                        "machine profile check. Press Resume again.") if c.resume is not None else _(
                        "The offsets, the WCS, G92 or the tool length offset of the controller changed after the "
                        "machine profile check. Press Start again."))
                elif self._live_cache is not None and self._live_cache[0] is c.op.port:
                    # this $G was just read: the progress estimate may count from these modes
                    modal = parse_grbl_modal(self._live_cache[1])
                    c.op.stream_modes = SenderGen.JobStart(
                        units={'inch': 'IN', 'mm': 'MM'}.get(modal['units']),
                        dist={'G90': 90, 'G91': 91}.get(modal['distance_mode']))
            except Exception as err:
                self.app.log.exception("ToolGcodeSender._verify_live_setup() -> %s" % str(err))
                prepared.error = _("Could not read the state of the controller.")
            prepared.context = c
            self.restart_prepared_sig.emit(prepared)

        self.app.worker_task.emit({'fcn': verify_task, 'params': []})

    def _on_live_setup_verified(self, prepared, then):
        """The answer of _verify_live_setup() (GUI thread)."""
        c = prepared.context
        c.verified = None
        if not (self._start_current(c.op, c.seq, c.generation, c.target, c.source) if c.resume is None else
                self._tool_resume_current(c)) or (c.resume is None and c.op.job_inputs is not None and
                                                  not self._start_options_current(c.op.job_inputs)):
            if c.resume is not None:
                self._tool_resume_abandoned(c)
            else:
                self._start_abandoned(c.op)
        elif prepared.error is not None:
            self.app.inform.emit('[ERROR_NOTCL] %s' % prepared.error)
            self.grbl._grbl_release(c.op)
            self._start_free_button()
        else:
            then()

    def _start_from_line(self, context):
        """Prepare a start from a line: the preamble and its check run in a worker; _on_restart_prepared() goes on."""
        op, target, lines, req = context.op, context.target, context.lines, context.req
        start_line, profile = context.start_line, context.profile
        inputs = op.job_inputs
        travel_z, units, decimals = inputs.travel_z, inputs.units, inputs.decimals
        spindle_dwell = inputs.spindle_dwell

        limits = self._line_limits()

        def restart_task():
            def compute(text):
                # the lines are the prepared (corrected) program: the preamble and the resumed part are in the
                # output frame already. Check them as one program from the live position; correct nothing again.
                return self._profile_compute(text, target, profile, op, correct=False)
            try:
                # the modes that the skipped lines do not set come from the controller, read now (not assumed)
                machine = {}
                start, live_tlo, error = self._read_job_start(op, g92_allowed=True, machine=machine)
                # the preamble moves Z from where the tool is now: a Z that is not known or still changes refuses
                live_z = None
                if error is None and machine['state'] == 'Idle':
                    live_z = start.pos[2] * (25.4 if start.units == 'IN' else 1.0)
                if error is None and (live_z is None or not math.isfinite(live_z)):
                    error = _("The controller is not Idle: its Z position is not known. The job was not started.")
                if error is not None:
                    prepared = SenderGen._PreparedRestart(error=error)
                else:
                    prepared = SenderGen.prepare_restart(
                        lines, start_line, travel_z, units, decimals, None if profile is None else compute,
                        spindle_dwell, limits, confirmed_tlo=req.confirmed_tlo if req is not None else live_tlo,
                        initial=start, live_z=live_z, live_frame=machine['frame'])
            except Exception as err:
                self.app.log.exception("ToolGcodeSender._start_stream_worker() -> %s" % str(err))
                prepared = SenderGen._PreparedRestart(error=str(err))
            prepared.context = context
            self.restart_prepared_sig.emit(prepared)

        self.app.worker_task.emit({'fcn': restart_task, 'params': []})

    def _on_restart_prepared(self, prepared):
        """Slot of restart_prepared_sig (GUI thread): present the check of the restart, then start the stream."""
        c = prepared.context
        if c.__dict__.get('verified') is not None:
            self._on_live_setup_verified(prepared, c.verified)
            return
        if c.__dict__.get('tool_reports') is not None:
            self._on_tool_reports_read(c)
            return
        if c.resume is not None:
            self._on_tool_resume_prepared(prepared)
            return
        if not self._start_current(c.op, c.seq, c.generation, c.target, c.source):
            self._start_abandoned(c.op)
            return
        if prepared.error is not None:
            self.app.inform.emit('[ERROR_NOTCL] %s' % prepared.error)
            self.grbl._grbl_release(c.op)
            self._start_free_button()
            return
        if prepared.outcome is not None and not self._profile_present(c.profile, prepared.outcome):
            self.grbl._grbl_release(c.op)
            self._start_free_button()
            return
        if (not self._start_current(c.op, c.seq, c.generation, c.target, c.source) or
                (c.op.job_inputs is not None and not self._start_options_current(c.op.job_inputs))):
            self._start_abandoned(c.op)
            return

        def launch():
            self.app.inform.emit('%s: %d' % (_("Starting from program line"), c.start_line))
            self._start_stream_launch(c.op, c.target, c.lines, c.numbers, c.check_mode, c.poll_ms, c.req,
                                      (prepared.preamble, c.start_line - 1, prepared.resumed))
        # the check dialog was open: read the setup again before the first write
        self._verify_live_setup(c, launch)

    def _resume_tool_pause(self, *, pendant_guard=None):
        """
        The Resume button after a host tool change pause (GUI thread): reserve the stream operation and prepare the
        restart in a worker. _on_tool_resume_prepared() goes on.

        :return: True if the preparation started.
        """
        pause = self._tool_pause
        if not self._pause_map_current(pause):
            self.app.inform.emit('[ERROR_NOTCL] %s' % self._pause_map_text())
            return False
        if pause.generation != self.grbl._grbl_safety_generation:
            self._clear_tool_pause()
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The job was stopped. The Resume was refused."))
            return False
        if self._profile_unusable():
            return False
        profile = pause.inputs.profile
        if active_profile_of(self.app) != profile:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The machine profile changed. Stop and start the job again."))
            return False
        op = self.grbl._grbl_reserve('stream', motion=True)
        if op is None:
            return False
        target = pause.target
        context = SimpleNamespace(op=op, target=target, source=pause.source, seq=self.grbl._start_seq,
                                  generation=pause.generation, lines=pause.lines,
                                  numbers=pause.numbers, check_mode=False, poll_ms=pause.poll_ms, req=None,
                                  start_line=pause.index + 1, profile=profile, resume=pause)
        op.job_inputs = pause.inputs
        op.pendant_resume_guard = None if pendant_guard is None else functools.partial(pendant_guard, aged=False)
        spindle_dwell = pause.inputs.spindle_dwell
        limits = self._line_limits()

        def resume_task():
            try:
                prepared = self._prepare_tool_resume(op, pause, profile, spindle_dwell, limits)
            except Exception as err:
                self.app.log.exception("ToolGcodeSender._resume_tool_pause() -> %s" % str(err))
                prepared = SenderGen._PreparedRestart(error=_("The Resume failed."))
            prepared.context = context
            self.restart_prepared_sig.emit(prepared)

        self.app.inform.emit(_("Preparing the Resume"))
        self.app.worker_task.emit({'fcn': resume_task, 'params': []})
        return True

    def _prepare_tool_resume(self, op, pause, profile, spindle_dwell, limits):
        """
        The restart of a host tool change pause (a worker thread, under `op`): G92 must be clear, then the
        preamble and the rest of the job, and with a machine profile their check from the live position, offsets
        and TLO.

        :return: SenderGen._PreparedRestart
        """
        g92_active, _text = self._read_g92_active(op)
        if g92_active is None:
            return SenderGen._PreparedRestart(error=_("Could not read the state of the controller."))
        if g92_active:
            return SenderGen._PreparedRestart(error=_(
                "A G92 offset is active. A tool change pause cannot be resumed. Clear G92, then press Resume."))
        if pause.map_generation is not None and not self._pause_frame_unchanged(op, pause, _text):
            return SenderGen._PreparedRestart(error=self._pause_map_text())
        live = self._read_live_z_mm(op, _text)
        if live is None:
            return SenderGen._PreparedRestart(error=_(
                "Resume needs an Idle machine with a known position. Wait for the motion to end, then press Resume."))
        target = pause.target
        try:
            preamble, tail = SenderGen.tool_change_resume(pause.lines, pause.m6_index, pause.index, pause.inputs.travel_z,
                                                          pause.inputs.units, pause.inputs.decimals, spindle_dwell,
                                                          pause.job_start, live_z=live[0], live_frame=live[1])
            if validate_stream_lines(preamble + tail, *limits) is not None:
                raise ValueError(_("The restart preparation exceeds the GRBL line length limit."))
        except ValueError as err:
            return SenderGen._PreparedRestart(error=str(err))
        outcome = None
        if profile is not None:
            # the preamble and the rest of the job are in the output frame already: check them, correct nothing
            outcome = self._profile_compute('\n'.join(preamble + tail) + '\n', target, profile, op, correct=False,
                                            refresh=True)
        return SenderGen._PreparedRestart(preamble=preamble, resumed=tail, outcome=outcome)

    @staticmethod
    def _pause_map_text():
        return _("The height map or its frame changed during the tool change. Stop and start the job again.")

    def _pause_frame_unchanged(self, op, pause, offsets_text):
        """
        A worker thread, under `op`: the active WCS and its X and Y offset (`$#` of the Resume) are the ones of the
        height map frame of the paused job. Z may differ: the new tool sets it.
        """
        bound = pause.map_frame
        if bound is None:
            return False
        modal_text, status = self.grbl._grbl_transact(op, '$G', timeout=5.0, echo=False)
        if status != 'ok':
            return False
        try:
            wcs = parse_grbl_active_wcs(modal_text)
            offset = parse_grbl_work_offset(offsets_text, wcs)
        except ValueError:
            return False
        live = (wcs, tuple(offset[:2]) + tuple(bound[1][2:]), bound[2])
        return self._frames_match(live, bound)

    def _on_tool_resume_prepared(self, prepared):
        """Slot part of restart_prepared_sig (GUI thread): the Resume is prepared. Present the check, then stream."""
        c = prepared.context
        if not self._tool_resume_current(c):
            self._tool_resume_abandoned(c)
            return
        if prepared.error is not None:
            self.app.inform.emit('[ERROR_NOTCL] %s' % prepared.error)
            self.grbl._grbl_release(c.op)
            return
        if prepared.outcome is not None and not self._profile_present(c.profile, prepared.outcome):
            self.grbl._grbl_release(c.op)
            return
        if not self._tool_resume_current(c):
            self._tool_resume_abandoned(c)
            return
        # a Zero or an Apply at the pause can have bound the map again: the next pause of the job belongs to that map
        c.op.map_generation = c.resume.map_generation
        # the pause ends in _start_stream_worker, when the checked restart is committed to launch
        self.app.inform.emit(_("Tool change done. Resuming the job."))
        self._start_stream_worker(c.op, c.lines, c.numbers, False, c.poll_ms, resume_from=c.resume.index,
                                  resume_lines=prepared.preamble, resumed_lines=prepared.resumed)

    def _tool_resume_abandoned(self, c):
        """A Resume is old: free the port and tell why (GUI thread)."""
        pendant_guard = c.op.__dict__.get('pendant_resume_guard')
        reason = None if pendant_guard is None else pendant_guard()
        # with the same program, only the approval of a remote Resume ended
        if reason is not None and not self._start_current(c.op, c.seq, c.generation, c.target, c.source):
            reason = None
        self.grbl._grbl_release(c.op)
        if c.op.cancel.is_set():
            self._stream_result = {}
            self.stream_ended_sig.emit('stopped')
        elif self._tool_pause is c.resume:
            if not self._pause_map_current(c.resume):
                text = self._pause_map_text()
            elif reason is not None:
                text = '%s %s' % (_("The Resume was refused."), reason)
            else:
                text = _("The program or object changed during the tool change. The Resume was refused.")
            self.app.inform.emit('[ERROR_NOTCL] %s' % text)

    def _tool_resume_current(self, c):
        """:return: True if the operation, the pause and the program are the ones of the Resume (GUI thread)."""
        pendant_guard = c.op.__dict__.get('pendant_resume_guard')
        if pendant_guard is not None and pendant_guard() is not None:
            return False
        return (self._tool_pause is c.resume and self._pause_map_current(c.resume) and
                not self._profile_unusable() and active_profile_of(self.app) == c.profile and
                self._start_current(c.op, c.seq, c.generation, c.target, c.source))

    def _pause_map_current(self, pause):
        """:return: True if the paused job is not levelled, or its height map and frame are still the ones that
        it was made with (Zero, a new map, a probe or a frame change retire them)."""
        if pause.map_generation is None:
            return True
        return (bool(self.levelling.al_heights_valid) and
                self.job_map_generation == pause.map_generation and
                self.levelling._al_map_frame == pause.map_frame)

    def _start_current(self, op, seq, generation, target, source):
        """:return: True if the operation, the start sequence, the safety generation and the program are the ones of
        the Start that asked (GUI thread)."""
        with self.grbl._grbl_op_lock:
            current = (self.grbl._grbl_active_locked(op) and not op.cancel.is_set() and
                       generation == self.grbl._grbl_safety_generation and seq == self.grbl._start_seq)
        return current and self._target() is target and self._job_text(target) == source

    def _start_abandoned(self, op):
        """A Start is old (Stop, or the program or the machine state changed): free the port and the button."""
        self.grbl._grbl_release(op)
        self._start_free_button()
        if op.cancel.is_set():
            self._stream_result = {}
            self.stream_ended_sig.emit('stopped')
        else:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The program or machine state changed while the job was prepared. Press Start again."))

    def _start_stream_launch(self, op, target, lines, numbers, check_mode, poll_ms, req, restart, keep_clock=False):
        """
        The stream starts (GUI thread): the lock of the view, the 3D preparation and the stream thread.
        `keep_clock`: the Resume of a host tool change goes on with the elapsed time of the job.
        """
        # a new job never starts with older planner values than Preferences has; a Resume goes on
        if not check_mode and not self._sync_ecut_planner_tuning() and not keep_clock:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "The E-Cut did not take the new planner settings. Wait until the machine is idle, "
                "then press Start again."))
            self.grbl._grbl_release(op)
            self._start_free_button()
            return
        self._program_paused = False
        self._stream_job = op
        if not check_mode:
            self._lock_execution_view()
        self._preview_generation += 1
        if self.view3d is not None:
            # the 3D path is prepared in a worker: the stream does not wait for it
            generation = self._preview_generation
            view = self.view3d
            inputs = op.job_inputs
            units, decimals = inputs.units, inputs.decimals
            arc_segment = inputs.arc_segment
            split_for_display = not inputs.autolevel and inputs.arc_mode != 'split'

            def prepare_task():
                result = {'stream': True, 'op': op, 'generation': generation, 'view': view, 'target': target}
                try:
                    display, indexes, chords = SenderGen.display_lines(
                        lines, units, arc_segment, decimals, split_for_display)
                    segments = parse_toolpath(drawable(display))
                    if indexes is not None:
                        segments = [(indexes[i], a, b, rapid) for i, a, b, rapid in segments]
                    result['prepared'] = SenderView3d.prepare_toolpath(segments, chords)
                    result['note'] = incomplete_note(display, chords)
                except Exception as err:
                    self.app.log.exception("ToolGcodeSender.on_start() -> %s" % str(err))
                    result['error'] = str(err)
                self.preview_ready_sig.emit(result)

            self.app.worker_task.emit({'fcn': prepare_task, 'params': []})

        launch_seq, launch_generation = self.grbl._start_seq, self.grbl._grbl_safety_generation
        inputs = op.job_inputs
        if not keep_clock and inputs.options is not None:
            op.start_options = {key: value for key, value in inputs.options.items() if key.startswith('tools_')}
        map_generation = None if inputs.level is None else op.__dict__.get('map_generation', inputs.level.generation)
        continuation = dict(lines=lines, numbers=numbers, inputs=inputs, target=target,
                            source=inputs.source, poll_ms=poll_ms, check_mode=check_mode,
                            job_start=self._job_start, map_generation=map_generation,
                            map_frame=self.levelling._al_map_frame)

        def worker_task():
            how = 'error'
            try:
                how = self._grbl_stream_run(op, lines, numbers, check_mode, poll_ms / 1000.0, req,
                                            restart=restart)
            except (serial.SerialException, OSError) as err:
                self.app.log.error("ToolGcodeSender.on_start() -> %s" % str(err))
                how = self._grbl_stream_crashed(op, 'port_error')
            except Exception as err:
                self.app.log.exception("ToolGcodeSender.on_start() -> %s" % str(err))
                how = self._grbl_stream_crashed(op, 'error')
            finally:
                if how == 'finished':
                    # the program can change the WCS (G54..G59): read it before the release
                    try:
                        self._grbl_read_active_wcs(op)
                    except Exception as err:
                        self.app.log.exception("ToolGcodeSender.on_start() -> %s" % str(err))
                if how == 'tool_change' and 'tool_pause' in self._stream_result:
                    # the pause belongs to this job: a Stop, Reset, E-Stop or disconnect before the GUI completion
                    # changes the sequence or the generation, and the completion is dropped
                    self._stream_result['tool_pause'].update(seq=launch_seq, generation=launch_generation, **continuation)
                # the operation is released after the status map; the GUI hears about it after the release
                ended = _StreamEnd(how, op, self._stream_result)
                self.grbl._grbl_release(op)
                self.stream_ended_sig.emit(ended)

        self._apply_machine_state()
        self.ui.progress_bar.setValue(0)
        self.app.inform.emit('%s: %d' % (_("Streaming lines"), len(lines)))
        self._console_pending.clear()
        self._progress_latest = None
        self._progress_acked = None
        self._progress_shown = None
        if not keep_clock or self._stream_clock is None:
            self._stream_clock = QtCore.QElapsedTimer()
            self._stream_clock.start()
        self._show_job_time(0, len(lines))
        self._stream_ui_timer.start()
        try:
            self._start_stream_thread(worker_task)
        except Exception:
            self._stream_ui_timer.stop()
            self._unlock_execution_view()
            self.grbl._grbl_release(op)
            self._start_free_button()
            raise

    def _start_stream_thread(self, fn):
        """The stream runs for the whole job: its own thread, so it never blocks an app worker."""
        threading.Thread(target=fn, name='GrblSender-stream', daemon=True).start()

    def _grbl_stream_crashed(self, op, reason):
        """An exception ended the stream worker: stop the stream. Stop or Reset of the user keep their state."""
        with self.grbl._grbl_op_lock:
            if op.cancel.is_set():
                return 'stopped'
            self.grbl._grbl_abort_stream_locked(op, reason)
        return reason

    def _grbl_stream_io(self, op, req=None):
        """
        The 2 callables that the pure streamer uses. All port access of the stream goes through them.

        :param req: the _StartRequest of a levelled Start, else None. The write of a levelled Start checks
            the request before the first job line (A8.3 step 4.4): `write.first_job_line_written` is the
            list [bool] of that flag.
        :return: (write, readline)
        """
        first_job_line_written = [False]
        status_request = self.grbl._grbl_realtime_byte(b'?')

        def write(data, guard=None, manual=False):
            job_line = data not in (b'?', status_request)
            # the request check, the write and the flag are 1 locked section: an invalidation either gets
            # the lock first (no job line is written) or comes after the first job line (the job runs on)
            with self.grbl._grbl_op_lock:
                if op.cancel.is_set():
                    return 'cancelled'
                if not self.grbl._grbl_active_locked(op):
                    return 'port_error'
                if job_line and (self.grbl._grbl_mpg_owned or self.grbl._grbl_sd_owned):
                    # a pendant or an SD job took the input stream since the last line
                    write.refused_text = _("External SD/MPG execution owns the controller.")
                    return 'error'
                if req is not None and job_line and not first_job_line_written[0] and req.seq != self.grbl._start_seq:
                    return 'stale'
                if (job_line and not first_job_line_written[0] and self._start_option_changed(op) and
                        not callable(getattr(op.port, 'prepare_program', None))):
                    return 'stale'
                pendant_guard = op.__dict__.get('pendant_resume_guard')
                if job_line and pendant_guard is not None and pendant_guard() is not None:
                    return 'stale'
                # The operator stopped the machine before the first line: the controller is in Hold and a line written
                # now would run at the next Resume, which must not start a job. The E-Cut adapter keeps the hold and
                # the prepared program, and runs it after Resume.
                if (job_line and not first_job_line_written[0] and
                        op.stops_before_stream not in (None, self.grbl._grbl_stop_requests) and
                        not callable(getattr(op.port, 'prepare_program', None))):
                    op.held_write = True
                    return 'stale'
                reason = guard() if guard is not None else None
                if reason:
                    self.grbl._grbl_tool_command_busy = False
                    self.app.inform.emit('[ERROR_NOTCL] %s' % (
                        _('Not sent: %s. %s') % (data.decode('utf-8', 'replace').strip(), reason)))
                    return 'refused'
                try:
                    count = op.port.write(data)
                except (serial.SerialException, OSError) as err:
                    self.app.log.error("ToolGcodeSender.write() -> %s" % str(err))
                    return 'port_error'
                # a short write is a transport failure, never 'stale'
                if count is not None and count != len(data):
                    return 'port_error'
                if job_line and not manual:
                    first_job_line_written[0] = True
                    # Resume has committed. Its authority is not a lease on the running job.
                    op.__dict__.pop('pendant_resume_guard', None)
                return 'ok'

        write.first_job_line_written = first_job_line_written
        write.refused_text = None

        def readline():
            with self.grbl._grbl_op_lock:
                if not self.grbl._grbl_active_locked(op):
                    return b''
            return self.grbl._grbl_readline(op, op.port)

        return write, readline

    def _grbl_stream_control(self, op, data):
        """
        A real-time byte of the stream worker, under the operation lock: the tool change acknowledge (0xA3).

        :return: 'ok', 'cancelled' or 'port_error'.
        """
        with self.grbl._grbl_op_lock:
            if op.cancel.is_set():
                return 'cancelled'
            if not self.grbl._grbl_active_locked(op):
                return 'port_error'
            if not self.grbl._grbl_write_realtime_locked(data):
                return 'port_error'
            return 'ok'

    def _grbl_queue_tool_command(self, command, *, pendant_guard=None, queued=None):
        """
        Tool-state commands share the stream reader; never reserve a competing operation.

        :param queued: a list that gets the command only if it was queued (True is returned for a refusal too).
        """
        with self.grbl._grbl_op_lock:
            if not self.grbl._grbl_tool_change_pending:
                return False
            if (callable(getattr(self.grbl.grbl_ser_port, 'prepare_program', None)) or
                    (self.grbl._grbl_caps or {}).get('automatic_tool_change', False)):
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "Operator commands are unavailable during an automatic or adapter-owned tool change."))
                return True
            op = self.grbl._grbl_op
            if (op is None or op.cancel.is_set() or op.failed or self.grbl._grbl_recovery is not None or
                    self.grbl._grbl_reset_pending or self.grbl._grbl_tool_command_busy):
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("Tool change command is busy or recovery is required."))
                return True
            # Firmware settings and unrestricted motion aren't part of native touch-off.
            if ('\n' in command or '\r' in command or validate_stream_lines([command], *self._line_limits()) is not None or
                    not re.fullmatch(r'(?:\$(?:TPW|TLR|G|#|\$)|\$J=[A-Z0-9+ .\-]+|'
                                     r'G43\.1\s+Z[+\-]?(?:\d+(?:\.\d*)?|\.\d+)|G49)',
                                     command, re.IGNORECASE)):
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "During Tool state use axis jogs, $TPW, $TLR, $G, $#, G43.1 Z... or G49 only."))
                return True
            if command.upper().startswith('$J=') and len(re.findall(r'[XYZABCUVW]', command, re.IGNORECASE)) != 1:
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("Use single-axis jogs during a native tool change."))
                return True
            self.grbl._grbl_tool_commands.append((command, pendant_guard))
            self.grbl._grbl_tool_command_busy = True
            if queued is not None:
                queued.append(command)
            probe = self._tool_tlo_probe
            if probe is not None and command == probe.get('command', '$#'):
                probe['queued'] = True
            return True

    def _drop_waiting_tool_commands(self):
        """
        The Tool state ended: a queued command that was not sent must not run at the next tool change. A command
        on the wire is not in the queue; it stays busy until its reply. Call with _grbl_op_lock held.

        :return: True if a command was dropped.
        """
        if not self.grbl._grbl_tool_commands:
            return False
        probe = self._tool_tlo_probe
        if probe is not None and any(command == probe.get('command', '$#')
                                     for command, _guard in self.grbl._grbl_tool_commands):
            probe['done'].set()     # with no 'ok': the reader of the report gets None
        self.grbl._grbl_tool_commands = []
        self.grbl._grbl_tool_command_busy = False
        return True

    def _tell_tool_command_dropped(self):
        self.app.inform.emit('[WARNING_NOTCL] %s' % _("The tool change ended. The waiting command was not sent."))

    def _grbl_stream_run(self, op, lines, numbers, check_mode, poll_interval, req=None, restart=None):
        """
        The stream worker under 1 operation (a worker thread; it reads no widgets).

        :param numbers:       the line number in the G-code text of each line of `lines`.
        :param check_mode:    True if the user asked for check mode for this job.
        :param poll_interval: seconds between 2 status requests.
        :param req:           the _StartRequest of a levelled Start (phase 2 of A8.3), else None.
        :param restart:       (preamble, zero-based console index, resumed lines), or None for Beginning.
        :return: `how`: 'finished', 'check_passed', 'check_passed_needs_home', 'check_failed',
            'check_exit_failed', 'stopped', 'incomplete', 'rejected' (nothing was sent), 'stale',
            'stale_needs_home' (a stale request: GRBL got no job line), or the name of a failure
            ('port_error', 'timeout', 'error', 'alarm', 'line_too_long', 'unexpected_reset').
            'unexpected_reset' means a Grbl banner was seen mid-stream (controller reset).
            It is final: the success values are set only after the commit of A5.3.
        """
        self._stream_result = {}
        port = op.port
        op.spindle_enabled = not check_mode
        with self.grbl._grbl_op_lock:
            if self.grbl._grbl_op is not op or op.cancel.is_set() or op.failed:
                return 'stopped'
            self._grbl_tool_fence_op = None
            self.grbl._grbl_tool_change_pending = False
            self.grbl._grbl_tool_commands = []
            self.grbl._grbl_tool_command_busy = False
            self._tool_resume = None
            self._tool_tlo_probe = None
        if (self.grbl._grbl_caps or {}).get('probe') is False and any(
                re.search(r'G\s*38\.[2345](?!\d)', line, re.IGNORECASE) for line in lines):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The controller has no probe input. Probing is unavailable."))
            return 'rejected'
        # the final lines (after the corrections, the arc split and the restart preamble): a long line writes
        # nothing, so no $C, no dirty flag and no recovery latch
        preamble, start_index, resumed = restart if restart is not None else ([], 0, list(lines))
        # A program must never toggle $C, home, jog, reset or send real-time controls.
        # This precedes every controller write, for normal jobs as well as no-motion checks.
        native = not callable(getattr(port, 'prepare_program', None))
        if SenderGen.has_control_text(preamble + resumed, native):
            self.app.inform.emit('[ERROR_NOTCL] %s' % SenderGen.control_text_error())
            return 'rejected'
        if check_mode and native and any(SenderGen.stores_coordinates(line) for line in preamble + resumed):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "Check mode can overwrite stored coordinates. Remove G10, G28.1 and G30.1 before checking."))
            return 'rejected'
        bad_index = validate_stream_lines(preamble + resumed, *self._line_limits())
        if bad_index is not None:
            if bad_index < len(preamble):
                message = _("The restart preparation exceeds the GRBL line length limit.")
            else:
                position = start_index + bad_index - len(preamble)
                message = _("Line %d of the G-code is longer than GRBL accepts. The job was not started.") % (
                    numbers[position] if 0 <= position < len(numbers) else position + 1)
            self.app.inform.emit('[ERROR_NOTCL] %s' % message)
            return 'rejected'

        # A8.3 step 4.1: the request must be current when the worker starts
        if req is not None:
            with self.grbl._grbl_op_lock:
                stale = op.safety_generation != req.safety_generation or req.seq != self.grbl._start_seq
            if stale:
                return self._grbl_stale_cleanup(op, False)

        # 1. GRBL must be Idle
        state = parse_grbl_status_state(self.grbl._grbl_query_status(op))
        if state != 'Idle':
            return self._grbl_start_refused(op, state)

        # 2. A5.4 step 2.2: a levelled job compares the live frame ($$, $G, $#) with the bound frame
        #    here. GRBL runs $# only in Idle, so this step comes before $C.
        expected = op.__dict__.get('live_start')
        if req is None and expected is None:
            # a plain job reads $13 (the report units of the status reports) before $C
            status = self._grbl_read_report_units(op)
            if status == 'cancelled' or op.cancel.is_set():
                return 'stopped'
            if status in ('timeout', 'port_error'):
                with self.grbl._grbl_op_lock:
                    self.grbl._grbl_abort_stream_locked(op, status)
                return status
        elif req is not None:
            result = self.grbl._grbl_read_live_frame(op, 'G20' if req.al_ctx.units == 'IN' else 'G21')
            if 'error' in result:
                return self._grbl_frame_refused(op, result['error'], result.get('cancelled', False))
            if not self._frames_match(result['frame'], req.map_frame):
                return self._grbl_frame_refused(op, _(
                    "The machine frame (WCS or work offset) changed after the height map was made. Probe again."))
            if restart is not None and req.confirmed_tlo != result.get('tlo'):
                return self._grbl_frame_refused(op, _("The tool length offset changed. Press Start again."))
        # the arc split and the units question used these modes: they must still be in force
        if expected is not None:
            start, error = self._read_live_start(op)
            if error is not None:
                return self._grbl_frame_refused(op, error)
            same = (start.units, start.dist, start.motion, start.feed_mode, start.plane, start.wcs) == (
                expected.units, expected.dist, expected.motion, expected.feed_mode, expected.plane, expected.wcs)
            if not same or any(abs(a - b) > 0.002 for a, b in zip(start.pos, expected.pos)):
                return self._grbl_frame_refused(op, _(
                    "The modes or the position of the controller changed after the preparation. Press Start again."))

        if native and req is None and self._stream_setup_key is not None and (
                self.grbl._grbl_report_inches is None or
                self.grbl._grbl_report_inches != self._stream_setup.report_inches):
            return self._grbl_frame_refused(op, _("The report units changed. Press Start again."))

        # The stream epoch is dirty from the first write: until a confirmed completion or the reset
        # banner, GRBL can hold lines (and their ok replies) of this job.
        with self.grbl._grbl_op_lock:
            if not self.grbl._grbl_active_locked(op):
                return 'stopped' if op.cancel.is_set() else 'incomplete'
            pendant_guard = op.__dict__.get('pendant_resume_guard')
            if pendant_guard is not None and pendant_guard() is not None:
                return 'rejected'
            # A8.3 step 4.3: after the last preflight query and before $C
            stale = (req is not None and req.seq != self.grbl._start_seq) or self._start_option_changed(op)
            if not stale:
                self.grbl._grbl_stream_dirty = True
        if stale:
            return self._grbl_stale_cleanup(op, False)

        # 3. check mode for this job
        if check_mode:
            how = self._grbl_enter_check_mode(op)
            if how is not None:
                return how

        # old data in the receive buffer is not a reply to the job
        with self.grbl._grbl_op_lock:
            op.require_check = check_mode
            text, status = self.grbl._grbl_prepare_locked(op, port)
            op.require_check = False
            if status is not None:
                if status == 'cancelled' or op.cancel.is_set():
                    return 'stopped'
                self.grbl._grbl_abort_stream_locked(op, status, text)
                return status

        # 4. stream
        write, readline = self._grbl_stream_io(op, req)
        prefix_count = len(preamble)

        def program_done(done):
            # Preparation commands aren't lines of the displayed program.
            return start_index + done - prefix_count if done > prefix_count else 0

        program = preamble + resumed
        prepare_program = getattr(port, 'prepare_program', None)
        tool_change_ack = (not callable(prepare_program) and
                           not (self.grbl._grbl_caps or {}).get('automatic_tool_change', False))
        if program and not check_mode and callable(prepare_program):
            if callable(getattr(port, 'get_queue_state', None)):
                op.sent_done = program_done     # read by _running_progress()
            try:
                prepare_program(program)
                self.op_changed_sig.emit()      # a prepared program takes fewer overrides
            except (serial.SerialException, OSError, ValueError) as error:
                self._stream_result = {'done': 0, 'last_text': str(error),
                                       'line': numbers[start_index] if start_index < len(numbers) else 1,
                                       'errors': [], 'error_indices': []}
                with self.grbl._grbl_op_lock:
                    self.grbl._grbl_abort_stream_locked(op, 'error', str(error))
                return 'error'

        # the recheck before Resume (machine profile): the progress, the position and the TLO of the open tool change
        stream_setup = self._stream_setup
        acked = [0]
        # `ok` means that a line is in the planner. The progress of a job is the line whose motion has surely ended.
        # The E-Cut driver reports the line that it runs, and check mode has no motion.
        executed = [0]
        finished_lines = None
        if not check_mode and not callable(prepare_program):
            hal = self.grbl._grbl_grblhal
            finished_lines = SenderGen.FinishedLines(
                program, self._grbl_planner_blocks or (100 if hal else 15), 10 if hal else 6,
                self._grbl_settings, op.__dict__.get('live_start') or op.__dict__.get('stream_modes'))

        def finished_done():
            # until the first move of this job ended, the line before its start stays the last finished one
            return max(program_done(executed[0]), min(start_index, program_done(acked[0])))

        def show_progress():
            if finished_lines is None:
                self._progress_latest = (program_done(acked[0]), len(lines))
            else:
                self._progress_acked = program_done(acked[0])
                self._progress_latest = (finished_done(), len(lines))

        last_mpos = [None]
        tlo = [None if stream_setup is None else stream_setup.tlo]
        last_command = [None]

        def program_line(index):
            index = start_index + max(0, index - prefix_count)
            return numbers[index] if 0 <= index < len(numbers) else index + 1

        def on_status(line):
            report = parse_grbl_status_report(line)
            if finished_lines is not None and report is not None and report.get('buffer') is not None:
                done = finished_lines.count(acked[0], report['buffer'][0], report['state'].split(':')[0] == 'Idle')
                if done > executed[0]:
                    executed[0] = done
                    show_progress()
            dropped = False
            with self.grbl._grbl_op_lock:
                if self.grbl._grbl_op is not op or op.cancel.is_set() or op.failed or \
                        self.grbl.grbl_ser_port is not port:
                    return
                if report is not None:
                    self.grbl._grbl_update_ownership(report)
                    if 'mpos' in report:
                        last_mpos[0] = report['mpos']
                    elif 'wpos' in report and 'wco' in report:
                        last_mpos[0] = tuple(w + c for w, c in zip(report['wpos'], report['wco']))
                    probe = self._tool_tlo_probe
                    if (probe is not None and probe.get('command') == '?' and
                            report['state'] == 'Tool' and not self.grbl._grbl_tool_command_busy):
                        probe['lines'].append(line)
                        probe['done'].set()
                    if report['state'] == 'Tool' or report.get('tool_pending'):
                        if not self.grbl._grbl_tool_change_pending:
                            # This callback precedes A3; Resume must wait through the reply fence.
                            self._grbl_tool_fence_op = op
                    elif report['state'] in ('Run', 'Idle'):
                        self.grbl._grbl_tool_change_pending = False
                        dropped = self._drop_waiting_tool_commands()
                else:
                    self.grbl._grbl_claim_ownership(line)
            if dropped:
                self._tell_tool_command_dropped()
            self.emit_sender_status(report, op)

        def on_tool_change(m6_index=None):
            with self.grbl._grbl_op_lock:
                if (self.grbl._grbl_op is not op or op.cancel.is_set() or op.failed or
                        self.grbl.grbl_ser_port is not port or self._grbl_tool_fence_op is not op):
                    return
                self.grbl._grbl_tool_change_pending = True
                self._grbl_tool_fence_op = None
                if stream_setup is not None:
                    # M6 may retire before or after the reply fence; progress isn't its index.
                    # Adapters without a manual M6 barrier retain their progress-based estimate.
                    first = (acked[0] if m6_index is None else m6_index) + 1
                    self._tool_resume = {
                        'text': '\n'.join(program[first:]) + '\n', 'setup': stream_setup, 'tlo': tlo[0],
                        'mpos': last_mpos[0], 'version': 0,
                        'numbers': [program_line(first + i) for i in range(len(program) - first)]}
            if not tool_change_ack:
                self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                    "Tool change is controlled by the controller or adapter. Operator commands are unavailable."))
                return
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "Tool change: install the tool, jog/touch off with $TPW or set G43.1 Z..., then press Cycle Start."))

        def tool_command():
            with self.grbl._grbl_op_lock:
                if not self.grbl._grbl_tool_commands:
                    return None
                command, guard = self.grbl._grbl_tool_commands.pop(0)
                last_command[0] = command
                return command, guard

        def tool_command_done(text):
            with self.grbl._grbl_op_lock:
                if self.grbl._grbl_op is not op or op.cancel.is_set() or op.failed or \
                        self.grbl.grbl_ser_port is not port:
                    return
                self.grbl._grbl_tool_command_busy = False
                probe = self._tool_tlo_probe
                if probe is not None and last_command[0] == probe.get('command', '$#'):
                    probe['ok'] = text.lower() == 'ok'
                    probe['done'].set()
                # `$$` only reads: it is no command that the version of the tool change counts
                if text.lower() == 'ok' and self._tool_resume is not None and last_command[0] != '$$':
                    command = last_command[0] or ''
                    new_tlo = re.fullmatch(r'G43\.1\s+Z([+\-]?(?:\d+(?:\.\d*)?|\.\d+))', command, re.IGNORECASE)
                    if new_tlo is not None:
                        tlo[0] = float(new_tlo.group(1))
                    elif command.upper() == 'G49':
                        tlo[0] = 0.0
                    elif command.upper() in ('$TPW', '$TLR'):
                        tlo[0] = None       # the controller measured it: the Sender does not know the value
                    self._tool_resume['tlo'] = tlo[0]
                    self._tool_resume['version'] += 1
            if text.lower() != 'ok':
                self.app.inform.emit('[ERROR_NOTCL] %s' % text)

        def on_stream_line(text):
            # the reply lines of the `$G`, `$#` or `$$` that the recheck before Resume asked for
            probe = self._tool_tlo_probe
            if probe is not None and (re.match(r'\$\d+=', text) if probe.get('command') == '$$'
                                      else text.startswith('[')):
                probe['lines'].append(text)
            self._console_pending.append(text)

        def on_progress(done, _total):
            acked[0] = done
            if finished_lines is not None:
                executed[0] = max(executed[0], finished_lines.count(done))
            show_progress()

        rx_size, max_line = self._line_limits()
        if self._step_gate is not None:
            self._step_gate.reset()     # a press of an ended stream (Stop, error) must not release this one
        res = stream_lines(
            program, write, readline, rx_size=rx_size, max_line=max_line, check_mode=check_mode,
            cancelled=op.cancel.is_set,
            on_progress=on_progress,
            on_line=on_stream_line,
            poll_status=True, poll_interval=poll_interval,
            on_status=on_status,
            ordered=prefix_count,
            status_request=self.grbl._grbl_realtime_byte(b'?'),
            write_control=lambda data: self._grbl_stream_control(op, data),
            # the E-Cut adapter has its own M6 protocol: prepare_program() gives it the whole job
            tool_change_ack=tool_change_ack,
            on_tool_change=None if tool_change_ack else on_tool_change,
            on_manual_tool_change=on_tool_change if tool_change_ack else None, tool_command=tool_command,
            on_tool_command_done=tool_command_done,
            spindle_command=lambda: self._pop_stream_spindle(op),
            write_spindle=lambda data, guard=None: write(data, guard=guard, manual=True),
            step_gate=None if callable(prepare_program) else self._step_gate, on_step_wait=self._on_step_wait,
            host_tool_change=self._m6_policy == 'pause' and not callable(prepare_program),
            error_reset=self.grbl._grbl_grblhal)
        self._step_waiting = False
        status = res['status']
        refused_text = getattr(write, 'refused_text', None)
        if refused_text is not None and status == 'error':
            res['last_text'] = refused_text

        source_number = program_line

        failed_index = res['errors'][-1][0] if res['errors'] else res['done']
        self._stream_result = {
            'done': program_done(res['done']) if finished_lines is None else finished_done(),
            'last_text': res['last_text'],
            'line': source_number(res.get('line_index', failed_index)),
            'errors': [source_number(index) for index, _text in res['errors']],
            'error_replies': [text for _index, text in res['errors']],
            'error_indices': [start_index + index - prefix_count for index in
                              ([index for index, _text in res['errors']] +
                               ([res['line_index']] if status == 'line_too_long' else []))
                              if index >= prefix_count],
        }
        if finished_lines is not None:
            self._stream_result['acknowledged'] = program_done(res['done'])
        command = res.get('command') or res.get('tool_command')
        if command is not None:
            self._stream_result['command'] = command     # an operator command stopped the job, no program line

        def all_finished():
            # the machine stands and the planner is empty: each acknowledged line was cut
            executed[0] = acked[0] = res['done']
            show_progress()
            self._stream_result['done'] = program_done(res['done'])

        if res['errors'] and res['errors'][-1][0] < prefix_count:
            self._stream_result['last_text'] = '%s: %s' % (_("Restart preparation"), res['last_text'])

        # the status map of A5.2 step 6
        if status == 'finished':
            how = self._grbl_stream_finish(op, res, check_mode)
            if how == 'finished':
                all_finished()
            return how
        if status == 'tool_change':
            how = self._grbl_tool_change_stop(op, res, lines, prefix_count, start_index)
            if how == 'tool_change':
                all_finished()      # the controller ran the planner dry for the M5
            return how
        if status == 'cancelled':
            return 'stopped'
        if status == 'stale':
            # the levelled Start request is old; GRBL got no job line (A8.3 step 4.5)
            how = self._grbl_stale_cleanup(op, check_mode)
            if how == 'stale' and op.held_write:
                return self._grbl_start_held()
            if how == 'stale' and op.__dict__.get('pendant_resume_guard') is not None:
                return 'rejected'     # keep the host tool pause: no resumed line reached the controller
            return how
        with self.grbl._grbl_op_lock:
            if op.cancel.is_set():
                # Stop or Reset already owns the recovery state
                return 'stopped'
            self.grbl._grbl_abort_stream_locked(op, status, res['last_text'])
        return status

    def _grbl_frame_refused(self, op, text, cancelled=False):
        """
        The live frame can not start the levelled job. Nothing was written to GRBL, and the stream epoch is
        clean. The user is told why; a failure that the read latched shows its recovery text.

        :return: `how`.
        """
        if cancelled or op.cancel.is_set():
            return 'stopped'
        with self.grbl._grbl_op_lock:
            latched = self.grbl._grbl_recovery is not None
        if latched:
            text += ' ' + self.grbl._grbl_recovery_text()
        self.app.inform.emit('[ERROR_NOTCL] %s' % text)
        return 'rejected'

    def _grbl_stale_cleanup(self, op, check_entered):
        """
        The levelled Start request is old and GRBL got no job line (A8.3). This is not a cancellation and not
        a failure: no recovery state changes here. A `$C` that was sent still needs a confirmed outcome.

        The stream epoch is clean again only through _grbl_commit_success_locked(), after the cleanup, and
        not after a failed exit from check mode.

        :param check_entered: True if the job is in check mode (GRBL is in `Check`).
        :return: `how`: 'stale', 'stale_needs_home', 'check_exit_failed', 'stopped' or 'incomplete'.
        """
        exit_state = None
        if check_entered:
            with self.grbl._grbl_op_lock:
                if op.cancel.is_set():
                    return 'stopped'
                if op.failed:
                    return 'incomplete'
            exit_state = self.grbl._grbl_exit_check_mode(op)
            if exit_state == 'failed':
                with self.grbl._grbl_op_lock:
                    return 'stopped' if op.cancel.is_set() else 'check_exit_failed'
        with self.grbl._grbl_op_lock:
            if not self.grbl._grbl_commit_success_locked(op):
                # a Stop or a Reset during the cleanup keeps its recovery state
                return 'stopped'
        return 'stale_needs_home' if exit_state == 'alarm' else 'stale'

    def _grbl_start_refused(self, op, state):
        """GRBL is not Idle at the start of the stream worker. Nothing was written to GRBL."""
        if op.cancel.is_set():
            return 'stopped'
        if state is None:
            # the status query failed; it latched the failure where it applies
            with self.grbl._grbl_op_lock:
                self.grbl._grbl_abort_stream_locked(op, 'timeout')
            return 'timeout'
        if state == 'Check':
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "GRBL is in check mode. Send $C in the console, or press Reset."))
            return 'rejected'
        text = '%s: %s.' % (_("GRBL must be Idle to start the job. State"), state)
        with self.grbl._grbl_op_lock:
            latched = self.grbl._grbl_recovery is not None
        if latched:
            text += ' ' + self.grbl._grbl_recovery_text()
        self.app.inform.emit('[ERROR_NOTCL] %s' % text)
        return 'rejected'

    def _grbl_start_held(self):
        """A hold came before the first line. 'rejected': no line was sent, a tool change pause stays."""
        self.app.inform.emit('[WARNING_NOTCL] %s' % _(
            "Hold: no line of the job was sent. Press Resume to end the hold, then start again."))
        return 'rejected'

    def _grbl_enter_check_mode(self, op):
        """
        Send $C for this job. GRBL must answer [MSG:Enabled] and then report the state Check.

        :return: None if GRBL is in check mode, else the `how` that ends the job (the abort is done).
        """
        text, status = self.grbl._grbl_transact(op, '$C', timeout=5.0)
        if status == 'cancelled':
            if op.held_write:
                with self.grbl._grbl_op_lock:
                    if op.safety_generation == self.grbl._grbl_safety_generation:
                        self.grbl._grbl_stream_dirty = False     # no $C and no job line went out
                        return self._grbl_start_held()
            return 'stopped'
        if status == 'error' and getattr(op, 'startup_refused', False) and not op.failed:
            return 'rejected'               # no $C or job line was sent; do not demand a hazardous idle reset
        if status == 'ok' and '[msg:enabled]' in (text or '').lower():
            state = parse_grbl_status_state(self.grbl._grbl_query_status(op))
            if state == 'Check':
                return None
            how = 'check_exit_failed'       # GRBL said Enabled: it can be in check mode
        elif status == 'ok' or status == 'error':
            how = 'error'                   # GRBL refused $C, or answered something else
        else:
            how = 'check_exit_failed'       # no answer: GRBL can be in check mode
        # the operator must see why: the reply of GRBL, or that there was none
        reply = ' '.join((text or '').split()) or _("no reply")
        self._stream_result = {'done': 0, 'last_text': '%s %s' % (_("GRBL did not enter check mode:"), reply),
                               'errors': [], 'error_indices': []}
        with self.grbl._grbl_op_lock:
            if op.cancel.is_set():
                return 'stopped'
            self.grbl._grbl_abort_stream_locked(op, status if status in ('timeout', 'port_error') else 'error', text)
        return how

    def _coolant_at_tool_pause(self, lines):
        """
        :param lines: the program lines before the M6 block.
        :return: True if the coolant can be on there. An unknown state counts as on: M9 is safe.
        """
        coolant = None if self._job_start is None else set(self._job_start.coolant)
        for line in lines:
            for letter, value in SenderGen._code_words(line):
                if letter == 'M' and value == 9:
                    coolant = set()
                elif letter == 'M' and value in (7, 8):
                    coolant = (coolant or set()) | {value}
        # the operator can switch it on beside the program (I/O tab): the last status reports tell that
        states = self.sender_io.acc_states
        return coolant is None or bool(coolant) or states.get('Flood') is True or states.get('Mist') is True

    def _grbl_tool_change_stop(self, op, res, lines, prefix_count, start_index):
        """
        The stream stopped before an M6 of a controller with no tool change (the worker): stop the spindle and
        the coolant, and leave the stream epoch clean, as a normal end does. No abort, no recovery latch.

        :return: 'tool_change', or the 'how' of a failure.
        """
        next_index = start_index + res['index'] - prefix_count
        m6_index = next_index - 1
        if not SenderGen._has_m6(lines[m6_index]):
            m6_index -= 1       # an M0 line followed the M6 line
        # the pause owns the outputs: spindle, then coolant. Resume restores both from the program.
        outputs = ['M5'] + (['M9'] if self._coolant_at_tool_pause(lines[:m6_index]) else [])
        for command in outputs:
            text, status = self.grbl._grbl_transact(op, command)
            if status != 'ok':       # also a stop: nothing more is written
                break
        with self.grbl._grbl_op_lock:
            if op.cancel.is_set() or status == 'cancelled':
                return 'stopped'
            if status != 'ok':
                self.grbl._grbl_abort_stream_locked(op, status, text)
                return status
            if not self.grbl._grbl_commit_success_locked(op):
                return 'stopped'
        tool = None
        for index in range(m6_index, -1, -1):
            tool = dict(SenderGen._code_words(lines[index])).get('T')
            if tool is not None:
                break
        self._stream_result['tool_pause'] = {
            'index': next_index,
            'm6_index': m6_index,
            'tool': None if tool is None else int(tool)}
        return 'tool_change'

    def _grbl_stream_finish(self, op, res, check_mode):
        """
        The streamer acknowledged all lines. That does not mean that the job is done: wait for Idle
        (normal mode) or leave the check mode (A5.5). `how` is final only here.
        """
        if check_mode:
            # only a complete validation leaves the check mode by $C
            with self.grbl._grbl_op_lock:
                if op.cancel.is_set():
                    return 'stopped'
                if op.failed:
                    return 'incomplete'
            exit_state = self.grbl._grbl_exit_check_mode(op)
            with self.grbl._grbl_op_lock:
                if exit_state == 'failed':
                    return 'check_exit_failed'
                if not self.grbl._grbl_commit_success_locked(op):
                    return 'stopped'
                if res['errors']:
                    return 'check_failed'
                return 'check_passed' if exit_state == 'idle' else 'check_passed_needs_home'

        while True:
            idle = self.grbl._grbl_wait_idle(op)
            with self.grbl._grbl_op_lock:
                if idle:
                    if op.__dict__.get('spindle_commands'):
                        continue    # a request arrived during the final Idle query; it still belongs to this owner
                    if self.grbl._grbl_commit_success_locked(op):
                        op.spindle_finished = True
                        return 'finished'
                    return 'stopped'
                if op.cancel.is_set():
                    return 'stopped'
                self.grbl._grbl_abort_stream_locked(op, 'timeout')
            return 'incomplete'

    def on_emergency_stop(self):
        """The hardware stop remains available even while an offline simulation is open."""
        if not self._action_ok('estop'):
            return
        dialog = self._simulation
        if dialog is not None:
            dialog.stop()
            if dialog.running:
                # Keep cleanup ownership without blocking the physical reset worker.
                self._stopping_simulation = dialog
                self._simulation = None
            else:
                self._close_simulation()
        try:
            if self.grbl._grbl_port_ready():
                self._stop_now()
            elif self.grbl._grbl_connect_attempt is not None:
                self.grbl._grbl_disconnect()
        finally:
            if dialog is not None:
                dialog.close()

    def _controller_silent(self):
        """
        :return: True if a Stop or Reset on this port was not confirmed, no status report came for STALE_LINK_S
            and the controller does not answer a status request now.
        """
        port, tried = self._stop_tried
        if (port is None or port is not self.grbl.grbl_ser_port or self.grbl._grbl_recovery != 'needs_reset'
                or time.monotonic() - max(tried, self.grbl._controller_state_time) <= self.STALE_LINK_S):
            return False
        # no idle poll runs in recovery: ask, a controller that answers is not silent
        return self.grbl._grbl_refresh_state() is None

    def on_stream_stop(self):
        """The Stop button: see _stop_now(). :return: False if the controller got no stop."""
        self.stop_not_sent = False
        if self._action_ok('stop'):
            return self._stop_now()
        return False

    def _stop_now(self):
        """
        Stop: feed hold now; the stream worker stops writing. Then a soft reset, which also stops
        the spindle. If no motion ran, the position is kept and the machine does not need Home.

        :return: False if the controller got no stop.
        """
        dialog = self._simulation
        if dialog is not None:
            if dialog.running or not self.grbl._grbl_port_ready():
                dialog.stop()
                return True
            self._close_simulation()
        with self.grbl._grbl_op_lock:
            op = self.grbl._grbl_op
            idle = ((op is None or not op.motion) and not self.grbl._grbl_stream_dirty
                    and self.grbl._grbl_recovery is None and self._reported_stationary())
            homing = ((op is not None and (op.name == 'home' or op.homing))
                      or self.grbl._controller_state == 'Home')
        held = self._hold_now(keep_braking=False)
        if not self.grbl._grbl_port_ready():
            return False
        # A moving machine brakes in the feed hold; the reset byte waits until the hold is complete.
        # GRBL and grblHAL ignore a feed hold in a home cycle: only the reset byte stops it.
        wait_hold = not idle and not homing
        reset = self._reset_now(keep_position=idle and not homing, wait_hold=wait_hold)
        return held if wait_hold else reset     # the reset byte of a braking machine comes later

    def on_unlock(self):
        if not self._action_ok('unlock'):
            return

        generation = self.grbl._grbl_safety_generation
        port = self.grbl.grbl_ser_port

        def task(op):
            text, status = self.grbl._grbl_transact(op, '$X', timeout=5.0)
            if status != 'ok':
                self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (
                    _("Unlock failed"), code_text(grbl_reply_error(text), self.grbl._grbl_grblhal) or text or status))
            self.unlock_result_sig.emit(status == 'ok', generation, port)
        self.grbl._grbl_start_op('unlock', task)

    def _on_unlock_result(self, ok, generation, port):
        """Slot of unlock_result_sig (GUI thread): a good $X clears the alarm row."""
        if (not ok or self._kept_across_reset or generation != self.grbl._grbl_safety_generation
                or port is not self.grbl.grbl_ser_port or self.ui is None or _qt_deleted(self.ui.status_strip)):
            return      # a late result of an older Stop/reset, or of a UI that is gone
        self.ui.status_strip.set_alarm(None)

    def on_save_levelled_gcode(self):
        if self.ui.autolevel_cb.get_value() is True and self.grbl._grbl_connected:
            target, source = self._job_source()
            if target is None:
                return
            ctx = self.levelling._al_capture_context()
            if self.levelling._al_capture_apply_input(target, units=ctx.units, require_segmented=False) is None:
                return
            if (self.levelling._al_map_imported and self.levelling._al_map_frame is None
                    and not self._confirm_imported_frame()):
                return
            op = self.grbl._grbl_reserve('frame', motion=False)
            if op is None:
                return
            req = _StartRequest(self.grbl._start_seq, ctx, target, self.levelling._al_map_frame,
                                self.levelling._al_map_imported, self.grbl._grbl_safety_generation, False)
            req.source = source
            req.calibration = calibration_hash(active_profile_of(self.app))

            def read_frame():
                try:
                    result = self._grbl_frame_run(op, 'G20' if ctx.units == 'IN' else 'G21')
                except Exception as err:
                    result = {'error': str(err)}
                finally:
                    self.grbl._grbl_release(op)
                self.save_frame_ready_sig.emit(req, result)

            self.app.worker_task.emit({'fcn': read_frame, 'params': []})
            return
        self._write_levelled_gcode()

    def _on_save_frame_ready(self, req, result):
        if (not self._start_request_current(req) or self._job_text(req.target_obj) != req.source or
                calibration_hash(active_profile_of(self.app)) != req.calibration):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _('The map, source or calibration changed. Save again.'))
            return
        if 'error' in result:
            self.app.inform.emit('[ERROR_NOTCL] %s' % result['error'])
            return
        frame = result['frame']
        if self.levelling._al_map_imported and self.levelling._al_map_frame is None:
            self.levelling._al_map_frame = frame
        elif not self._frames_match(frame, self.levelling._al_map_frame):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                'The machine frame (WCS or work offset) changed after the height map was made. Probe again.'))
            return
        self._write_levelled_gcode()

    def _write_levelled_gcode(self):
        # Prepare exactly as Start: this preserves fixed stations and validates map/calibration before correction.
        if not self._program_edit_applied():
            return
        if self.ui.autolevel_cb.get_value() is True and not self.grbl._grbl_connected:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                'Offline export: the controller work frame cannot be verified. The saved map and declared '
                'machine-profile setup are used; Start will recheck the live frame.'))
        level = self.ui.autolevel_cb.get_value() is True
        inputs = self._level_inputs(None) if level else self._start_inputs(None)
        if inputs is None:
            return
        if level:
            prepared = SenderGen.prepare_levelled_job(inputs, self._profile_compute, self.levelling.autolevell_gcode,
                                                      self._tlo_line, self._line_limits())
        else:
            prepared = SenderGen.prepare_job(inputs, self._profile_compute, self._line_limits())
        if not self._present_prepared(prepared, store=False):
            return
        if level and prepared.outside and not self._confirm_outside_map(prepared.outside, save=True):
            return
        target = inputs.target
        text = '\n'.join(prepared.lines) + '\n'
        modes = SenderGen.missing_start_modes(prepared.lines, target.units) if level or prepared.split_count else ''
        if modes:
            # the new lines are right only in the modes that the levelling and the arc split took
            text = modes + '\n' + text
        source_headers = [raw.strip() for raw in inputs.source.splitlines()
                          if SenderGen._CORRECTED_HEADER_RE.fullmatch(raw.strip())]
        if len(source_headers) == 1:
            text = source_headers[0] + '\n' + text
        if active_profile_of(self.app) is not None:
            gate = gate_file_text(
                self.app.options.get('global_machine_profile'), self.app.options.get('global_machine_profiles_folder'),
                self.app.data_path, text, target.pp_geometry_name, target.units, correct=False,
                decimals=target.coords_decimals)
            report_gate(self.app, gate)
            if not gate.ok:
                self.app.inform.emit('[ERROR_NOTCL] %s' % gate.error)
                return
            if gate.note:
                self.app.inform.emit('[WARNING_NOTCL] %s' % gate.note)
            if gate.text is not None:
                text = gate.text
            profile = active_profile_of(self.app)
            if correction_matrix(profile) is not None:
                from appCommon.machine_profile.output import _with_header
                if not source_headers:
                    text = _with_header(text, profile)
        _filter_ = "G-Code Files (*.nc *.gcode *.cnc *.tap);;All Files (*.*)"
        try:
            filename, _f = FCFileSaveDialog.get_saved_filename(
                caption=_("Save levelled G-code"),
                directory=self.app.get_last_save_folder() + '/' + str(target.obj_options['name']) + '_levelled',
                ext_filter=_filter_)
        except TypeError:
            filename, _f = FCFileSaveDialog.get_saved_filename(caption=_("Save levelled G-code"), ext_filter=_filter_)
        if not filename:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Export cancelled ..."))
            return
        try:
            with open(filename, 'w', encoding='utf-8') as f:
                f.write(text)
        except (OSError, UnicodeError) as err:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not save the file"), str(err)))
            return
        self.app.inform.emit('[success] %s: %s' % (_("Saved"), filename))

    def _grbl_realtime(self, data):
        with self.grbl._grbl_op_lock:
            if data in (b'!', b'\x85'):
                connected = self.grbl._grbl_port_ready()
            written = self.grbl._grbl_write_realtime_locked(data)
            lost = not written and self.grbl._grbl_port_ready() and self._simulation is None
            if data in (b'!', b'\x85'):
                self.stop_not_sent |= connected and not written
            op = self.grbl._grbl_op
            if lost and data in (b'!', b'\x85') and op is not None and op.motion:
                # the machine goes on and the operator asked it to stop: nothing more is sent, a reset is needed
                self.grbl._grbl_failure_locked(op, 'port_error')
        if lost:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The controller did not take the command. If the machine "
                                                       "does not stop, use its emergency stop."))
        elif not written:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Not connected to a controller."))
        return written

    def _running_jog(self):
        """The running jog operation (a step jog or a held jog), else None."""
        op = self.grbl._grbl_op
        if op is None or op.name not in ('jog', 'continuous jog') or not self.grbl._grbl_port_ready():
            return None
        return op

    def _jog_op(self):
        """The running jog that Hold cancels with the jog cancel, else None."""
        op = self._running_jog()
        if op is None:
            return None
        if op.name == 'jog' and isinstance(self.grbl.grbl_ser_port, EcutSenderPort):
            return None     # that port gives no reply for a cancelled $J: its transaction would fail
        return op

    def _cancel_jog(self, op):
        """
        Hold during a jog: the jog cancel byte, no further $J and no recovery.

        :return: False if the cancel was not sent.
        """
        cancelled = self._stop_continuous_jog()     # a held jog
        if op.name == 'jog':
            with self.grbl._grbl_op_lock:
                self._cancelled_jog = op     # read by the write guard of this jog
            return self._grbl_realtime(b'\x85')
        return cancelled

    def _on_hold_button(self):
        """:return: False if the controller got no hold or jog cancel."""
        self.stop_not_sent = False
        if self._action_ok('hold'):
            op = self._jog_op()
            if op is not None:
                return self._cancel_jog(op)
            if self._running_jog() is not None and self._machine_situation() in ('alarm', 'needs_home'):
                return self._stop_now()     # an E-Cut step jog off a limit switch has no jog cancel
            dialog = self._simulation
            if dialog is not None and not self.grbl._grbl_port_ready():
                # no controller: the button pauses the simulation
                if dialog.running and dialog.controller is not None and not dialog.controller.paused:
                    dialog.pause_resume()
                return True
            self._hold_requested = True
            self._hold_requested_time = time.monotonic()
            return self._grbl_realtime(b'!')
        return False

    # #############################################################################################################
    # Web pendant (SenderPendant.py): the server thread only reads the snapshot and emits pendant_request_sig
    # #############################################################################################################
    PENDANT_ACTIONS = {'hold': 'hold', 'resume': 'resume', 'stop': 'stop', 'estop': 'estop', 'feed_ov': 'override',
                       'jog': 'jog', 'zero': 'zero', 'home': 'home'}
    PENDANT_FEED_BYTES = {'+10': b'\x91', '-10': b'\x92', '100': b'\x90'}
    # a motion request that waited longer for a busy GUI thread does not run
    PENDANT_MAX_AGE_S = 2.0

    def _pendant_set(self, **values):
        """Update the snapshot of the pendant (GUI thread). No work while the server is off."""
        if self._pendant is None:
            return
        if 'recovery' in values:
            values['available'] = [name for name, rule in self.PENDANT_ACTIONS.items()
                                   if self.action_allowed(rule) is None]
        if values.get('connected') is False:
            values.update(feed_ov=None, rapid_ov=None, spindle_ov=None)
        if 'report_time' in values:
            # Capture before taking the snapshot lock: the authority helper takes that lock itself.
            values['report_machine'] = self._pendant_machine() if values['report_time'] is not None else None
        with self._pendant_lock:
            self._pendant_data.update(values)

    def _pendant_snapshot(self):
        """The state for /state (a server thread): report_age is computed now, from the last accepted report."""
        with self._pendant_lock:
            data = dict(self._pendant_data)
        data['machine'] = self._pendant_machine()
        report_machine = data.pop('report_machine', None)
        report_session = data.pop('report_session', None)
        reported = data.pop('report_time', None)
        data['report_age'] = None if reported is None else max(0.0, self._pendant_now() - reported)
        # the same limit as the stale look of the position readout
        data['fresh'] = bool(report_machine == data['machine'] and report_session == self._pendant_session() and
                             data.get('connected') and data['report_age'] is not None and
                             data['report_age'] <= SenderPendant.REPORT_FRESH_S)
        data['monitor_only'] = bool(self.app.options.get('tools_grbl_pendant_monitor_only', False))
        data['motion'] = not data['monitor_only'] and bool(self.app.options.get('tools_grbl_pendant_motion', False))
        if not data['fresh']:
            data.update(feed_ov=None, rapid_ov=None, spindle_ov=None)
        if not data['fresh'] or data['monitor_only']:
            data['available'] = []
        elif not data['motion']:
            data['available'] = [name for name in data.get('available', []) if name in SenderPendant.SAFE_ACTIONS]
        return data

    def _pendant_report(self, report):
        """Put a status report into the snapshot."""
        if self._pendant is None:
            return
        state = report['state'].split(':')[0]
        wco = report.get('wco', self.grbl._last_wco)
        # the snapshot and the jog step of the pendant are in the Sender units (the 'units' label below)
        scale = self._camera_report_scale()
        work = work_position(report, wco)
        machine = self._report_machine_position(report, wco)
        ov = report.get('ov')
        values = {
            'connected': True, 'state': state, 'units': self.units, 'wcs': self._active_wcs,
            'alarm': code_text('ALARM:' + report['substate'], self.grbl._grbl_grblhal)
            if state == 'Alarm' and 'substate' in report else ('ALARM' if state == 'Alarm' else ''),
            'wpos': None if work is None or scale is None else list(scale_position(work, scale, self._a_axis_linear())),
            'mpos': None if machine is None or scale is None else list(
                scale_position(machine, scale, self._a_axis_linear())),
            'axes': (self.grbl._grbl_caps or {}).get('axes') or 'XYZ',
            'a_linear': self._a_axis_linear(),
            'report_time': self._pendant_now(), 'report_session': self._pendant_session()}
        values.update(self._pendant_recovery(self._machine_situation()))
        if ov is not None:
            values.update(feed_ov=ov[0], rapid_ov=ov[1], spindle_ov=ov[2])
        else:
            values.update(feed_ov=None, rapid_ov=None, spindle_ov=None)
        self._pendant_set(**values)

    @staticmethod
    def _pendant_now():
        return time.monotonic()

    @staticmethod
    def _pendant_recovery(situation):
        """The recovery fields of the snapshot: the texts of the status strip."""
        if situation == 'needs_reset':
            return {'recovery': 'reset', 'recovery_text': _("Reset needed")}
        if situation == 'needs_home':
            return {'recovery': 'home', 'recovery_text': _("Home needed")}
        return {'recovery': None, 'recovery_text': ''}

    def _pendant_result(self, request_id, status, reason=''):
        if request_id:
            with self._pendant_lock:
                results = dict(self._pendant_data.get('results', {}))
                results[request_id] = {'status': status, 'reason': str(reason)}
                if len(results) > 32:
                    del results[next(iter(results))]
                self._pendant_data['results'] = results

    def _pendant_refused(self, action, reason, request_id=None):
        """Tell the browser why a request did nothing: last_refusal, a new seq each time (GUI thread)."""
        if self._pendant is None:
            return
        with self._pendant_lock:
            previous = self._pendant_data.get('last_refusal')
            self._pendant_data['last_refusal'] = {
                'action': action, 'reason': str(reason), 'seq': (previous['seq'] if previous else 0) + 1}
        self._pendant_result(request_id, 'refused', reason)

    def _pendant_session(self):
        """The machine session of a pendant request: the port, the safety generation and the units."""
        return self.grbl.grbl_ser_port, self.grbl._grbl_safety_generation, self.grbl._grbl_report_inches, self.units

    def _pendant_machine(self):
        """Opaque displayed authority for this controller and job, not a transient monitor operation."""
        # The final-write caller already holds the non-reentrant GRBL lock.
        key = self._pendant_session(), self._pendant_generation, self.grbl._start_seq
        op = self.grbl._grbl_op
        job = self._stream_job
        if op is not None and op.name == 'stream':
            job = op
        if self._tool_pause is not None:
            job = self._tool_pause.inputs
        elif job is not None:
            # The immutable inputs survive the new stream operation of a host tool-change Resume.
            job = job.__dict__.get('job_inputs') or job
        with self._pendant_lock:
            authority = vars(self).get('_pendant_authority')
            if authority is None or authority[0] != key or authority[1] is not job:
                authority = self._pendant_authority = key, job, SenderPendant.new_token()
            return authority[2]

    def _on_pendant_request(self, action, args, generation, session=None):
        """
        GUI thread: a request of the pendant. The rules of the machine situation decide, like for a button.
        A request of another machine session than the one at its receipt (port, safety generation, units) is dropped.
        """
        if action not in self.PENDANT_ACTIONS:
            return
        if self._pendant is None or generation != self._pendant_generation:
            self.app.log.debug('Web pendant: %s dropped, its server is stopped.' % action)
            return
        request_id = args.get('request_id')
        if session is not None and session != self._pendant_session():
            self.app.log.debug('Web pendant: %s dropped, the machine session changed.' % action)
            self._pendant_refused(action, _("Machine session changed."), request_id)
            return
        if self.app.options.get('tools_grbl_pendant_monitor_only', False):
            self._pendant_refused(action, _("Monitor only."), request_id)
            return
        received = args.get('received')
        # Stop, E-Stop and Hold are never dropped for their age
        if (action not in ('hold', 'stop', 'estop') and received is not None and
                self._pendant_now() - received > self.PENDANT_MAX_AGE_S):
            self.app.log.debug('Web pendant: %s dropped, the request is too old.' % action)
            self._pendant_refused(action, _("The request is too old."), request_id)
            return
        if action == 'jog':
            rotary = self._jog_is_rotary(args.get('direction'))
            if (rotary is None or ('a_linear' in args and args['a_linear'] is not (not rotary))
                    or (not rotary and args.get('units', self.units) != self.units)):
                self._pendant_refused(action, _("The units changed. Check the jog step."), request_id)
                return
            cap = 360.0 if rotary else (500.0 if self.units == 'MM' else 20.0)
            if args['step'] > cap:
                self._pendant_refused(action, _("The step is too large."), request_id)
                return
        if action in SenderPendant.MOTION_ACTIONS and not self.app.options.get('tools_grbl_pendant_motion', False):
            self.app.log.debug('Web pendant: %s dropped, motion is off.' % action)
            self._pendant_refused(action, _("Pendant motion is off."), request_id)
            return
        reason = self.action_allowed(self.PENDANT_ACTIONS[action])
        if reason is not None:
            self.app.log.debug('Web pendant: %s dropped: %s' % (action, reason))
            self._pendant_refused(action, reason, request_id)
            return
        if self._kept_across_reset and action not in ('hold', 'feed_ov', 'stop', 'estop'):
            self._pendant_refused(action, _("Not available now."), request_id)
            return      # the widgets of the old project are deleted: only the handlers without a widget run
        if action in SenderPendant.MOTION_ACTIONS or action == 'resume':
            if session is None:
                session = self._pendant_session()
            if received is None:
                received = self._pendant_now()

            def pendant_guard(aged=True):
                # aged=False: the Resume was accepted in time and the Sender prepares it. Only its own work takes
                # time now (a long job has a long check), and it reads the live state again before the first line.
                if (self._pendant is None or generation != self._pendant_generation
                        or session != self._pendant_session()
                        or (aged and self._pendant_now() - received > self.PENDANT_MAX_AGE_S)
                        or self.app.options.get('tools_grbl_pendant_monitor_only', False)
                        or (action in SenderPendant.MOTION_ACTIONS and
                            not self.app.options.get('tools_grbl_pendant_motion', False))):
                    return _("Pendant motion is no longer authorized.")
                if not aged:
                    return (None if args.get('machine') == self._pendant_machine()
                            else _("Machine session changed."))
                try:
                    SenderPendant.PendantServer.check_authority(args, self._pendant_snapshot())
                except PermissionError as err:
                    return str(err)

            reason = pendant_guard()
            if reason is not None:
                self._pendant_refused(action, reason, request_id)
                return

        if action == 'hold':
            self._on_hold_button()
        elif action == 'resume':
            if self._on_resume_button(pendant_guard=pendant_guard) is False:
                # for example a question at the computer that was open for longer than the age limit
                reason = pendant_guard()
                if reason is not None:
                    self.app.inform.emit('[WARNING_NOTCL] %s: %s %s' % (
                        _("Web pendant"), reason, _("Press Resume again.")))
                self._pendant_refused(action, reason or _("The Resume was refused."), request_id)
                return
        elif action == 'stop':
            self.on_stream_stop()
        elif action == 'estop':
            self.on_emergency_stop()
        elif action == 'feed_ov':
            self.on_grbl_override(self.PENDANT_FEED_BYTES[args['value']])
        elif action == 'jog':
            self.on_grbl_jog(args['direction'], step=args['step'], pendant_guard=pendant_guard)
        elif action == 'zero':
            self.on_grbl_zero(args['axis'], pendant_guard=pendant_guard)
        else:
            self._start_homing(pendant_guard=pendant_guard)
        self._pendant_result(request_id, 'dispatched')  # handler called, no controller acknowledgement

    def _pendant_show(self):
        """Show the state of the server in the Job tab (no signal)."""
        server = self._pendant
        ui = self.ui
        if ui is None or self._kept_across_reset:
            return
        try:
            ui.pendant_cb.blockSignals(True)
            ui.pendant_cb.setChecked(server is not None)
            ui.pendant_cb.blockSignals(False)
            if server is not None:
                # also in Beginner: the operator must see the server and be able to switch it off
                ui.pendant_section.setVisible(True)
            ui.pendant_url_entry.setText(server.url() if server is not None else '')
            ui.pendant_url_entry.setVisible(server is not None)
            ui.pendant_copy_button.setVisible(server is not None)
            ui.pendant_replace_button.setVisible(server is not None)
            ui.pendant_note_label.setVisible(server is not None)
            if server is not None:
                self._pendant_show_permissions()
                ui.pendant_permission_timer.start()
            else:
                ui.pendant_permission_timer.stop()
        except RuntimeError:
            pass    # the widgets are deleted

    def _pendant_show_permissions(self):
        if self._pendant is None or self.ui is None or self._kept_across_reset:
            return
        if self.app.options.get('tools_grbl_pendant_monitor_only', False):
            note = _("Monitor only: no pendant commands.")
        else:
            note = _("Hold, Resume (can restart motion), Stop, E-Stop and feed override.")
            if self.app.options.get('tools_grbl_pendant_motion', False):
                note += ' ' + _("Jog, zero and home enabled.")
        if not self._pendant._loopback_bind():
            note += ' ' + _("Other computers of the network can open it. Use this computer's network address.")
        if self.ui.pendant_note_label.text() != note:
            self.ui.pendant_note_label.setText(note)

    def _on_pendant_toggled(self, checked):
        if not self._physical_connection_allowed():
            self._pendant_stop()
            self._pendant_show()
            return
        if checked:
            self._pendant_start()
        else:
            self._pendant_stop()
        self.set_session_option('tools_grbl_pendant_enabled', self._pendant is not None)

    def _pendant_address(self):
        """The (host, port) that the options ask for."""
        return (str(self.app.options.get('tools_grbl_pendant_host', '127.0.0.1')),
                int(self.app.options.get('tools_grbl_pendant_port', 8080)))

    def _pendant_tick(self):
        """Timer of a running pendant: a new host or port of the Preferences restarts the server."""
        if self._pendant is not None and self._pendant_address_used != self._pendant_address():
            self._pendant_stop()
            self._pendant_start()
            return
        self._pendant_show_permissions()

    def _pendant_start(self):
        if not self._physical_connection_allowed():
            self._pendant_show()
            return
        if self._pendant is not None:
            return
        options = self.app.options
        token = options.get('tools_grbl_pendant_token')
        if not token:
            token = options['tools_grbl_pendant_token'] = SenderPendant.new_token()
        address = self._pendant_address()
        host, port = address
        self._pendant_generation += 1
        generation = self._pendant_generation

        def post(action, args):
            request_id = SenderPendant.new_token()
            self.pendant_request_sig.emit(action, dict(args, request_id=request_id, received=self._pendant_now()),
                                          generation, self._pendant_session())
            return request_id

        server = SenderPendant.PendantServer(
            self._pendant_snapshot, post,
            token,
            lambda: bool(self.app.options.get('tools_grbl_pendant_motion', False)),
            lambda: 500.0 if self.units == 'MM' else 20.0,
            host=host, port=port)
        self._pendant_data = {
            'connected': self.machine_connected(), 'state': self.grbl._controller_state, 'alarm': '', 'wpos': None,
            'mpos': None, 'units': self.units, 'wcs': self._active_wcs, 'done': None, 'total': None,
            'elapsed': None, 'remaining': None, 'feed_ov': None, 'rapid_ov': None,
            'spindle_ov': None, 'results': {}, 'available': [],
            'report_time': None, 'recovery': None, 'recovery_text': '', 'last_refusal': None}
        try:
            server.start()
        except OSError:
            self.set_session_option('tools_grbl_pendant_enabled', False)
            self.app.inform.emit('[ERROR_NOTCL] %s' % (_("The web pendant can not use port %d.") % port))
            self._pendant_show()
            return
        self._pendant = server
        self._pendant_address_used = address
        self._pendant_show()

    def _pendant_stop(self):
        """Stop the server (the box is unchecked, the plugin closes or the application ends)."""
        server, self._pendant = self._pendant, None
        self._pendant_generation += 1       # the requests that wait for the GUI thread are dropped
        if server is not None:
            server.stop()
            self._pendant_show()

    def _on_pendant_copy(self):
        if self._pendant is not None:
            QtWidgets.QApplication.clipboard().setText(self._pendant.url())

    def _on_pendant_replace(self):
        if self._pendant is not None:
            self._pendant.token = ''
            self._pendant_stop()  # invalidates queued requests from the old link
            self.app.options['tools_grbl_pendant_token'] = SenderPendant.new_token()
            self._pendant_start()

    def on_program_line_selected(self, index):
        """Inspect selected moves while idle or held; running selection follows progress."""
        if self.grbl._grbl_op is not None and self._program_paused is not True:
            console = self.app.ui.grbl_console_dock.widget()
            if isinstance(console, GrblConsole):
                console._follow_program(console.follow_cb.isChecked())
            return
        if self.view3d is not None:
            self.view3d.set_selected_line(index)

    def _running_progress(self, latest):
        """
        :return: `latest` (done, total), with `done` from the line that an E-Cut program runs. The whole program is
                 uploaded, and each line gets its 'ok', before the machine moves.
        """
        op = self.grbl._grbl_op
        sent_done = None if op is None else op.__dict__.get('sent_done')
        if sent_done is None or latest is None:
            return latest
        state = op.port.get_queue_state()
        if not state['program']:
            return latest
        done = sent_done(max(0, state['program_line'] - 1))
        op.ran_done = done      # read by _on_stream_ended()
        return done, latest[1]

    def _flush_stream_ui(self, drain=False):
        """Show the progress and the console lines that the stream worker stored (GUI thread, 100 ms timer)."""
        latest = self._running_progress(self._progress_latest)
        if self._pendant is not None and latest is not None:
            clock = self._stream_clock
            cumulative = self.job_cumulative
            self._pendant_set(
                done=latest[0], total=latest[1], elapsed=None if clock is None else clock.elapsed() / 1000.0,
                remaining=SenderEstimate.remaining(cumulative, latest[0], self._feed_override_pct,
                                                self._rapid_override_pct)
                if cumulative else None)
        if latest is not None and (latest, self._progress_acked) != self._progress_shown:
            self._progress_shown = (latest, self._progress_acked)
            self._on_stream_progress(*latest)
        elif latest is not None and not self._kept_across_reset:
            self._show_job_time(*latest)        # the clock and the override go on when no line was acknowledged
        pending = self._console_pending
        batch = []
        while pending and (drain or len(batch) < 500):
            batch.append(pending.popleft())
        if batch:
            self._console().append('\n'.join(batch))

    def _elapsed_text(self):
        clock = self._stream_clock
        return SenderEstimate.clock_text(0 if clock is None else clock.elapsed() / 1000.0)

    def _show_job_time(self, done, total):
        """The elapsed time and the estimated time that is left, under the progress bar."""
        dialog = self._simulation
        if dialog is not None and dialog.running and dialog.__dict__.get('clock') is not None:
            # the simulation has its own clock: no time of the last job, and no estimate of a real machine
            self.ui.time_label.setText(_("Elapsed: %s (Simulation)") %
                                       SenderEstimate.clock_text(dialog.clock.elapsed() / 1000.0) + '\n' +
                                       _("Estimated remaining: not available"))
            return
        cumulative = self.job_cumulative
        left = None if not cumulative else SenderEstimate.remaining(
            cumulative, done, self._feed_override_pct, self._rapid_override_pct)
        self.ui.time_label.setText(_("Elapsed: %s") % self._elapsed_text() + '\n' +
                                   _("Estimated remaining: ≈ %s") % SenderEstimate.clock_text(left))

    def _on_stream_progress(self, done, total):
        if self._kept_across_reset:
            return
        self.ui.progress_bar.setValue(int(done * 100 / total) if total else 0)
        self._show_job_time(done, total)
        console = self.app.ui.grbl_console_dock.widget()
        if isinstance(console, GrblConsole):
            console.update_progress(done, acknowledged=self._progress_acked)
        if self.view3d is not None:
            # `done` counts stream lines; the segments of the toolpath carry the index of their stream line
            self.view3d.set_accepted(done - 1)
            if self._program_paused is not True and self.view3d.has_selection:
                self.view3d.set_selected_line(None)

    # the last live setup key and the $G / $# answers of this connection (see live_setup())
    live_setup_key = None
    _live_cache = None
    _stream_setup_key = None      # the live_setup_key of the state that the check of the stream read
    _stream_setup = None          # the Setup of that check (None: the stream runs without a machine profile)
    _tool_resume = None           # the state of the open tool change for the recheck before Resume (see below)
    _resume_refused_version = None    # the version of _tool_resume that the recheck refused
    _tool_tlo_probe = None        # the `$#` read of the recheck: {'lines': [...], 'done': Event}, else None

    def _read_tool_report(self, command):
        """Ask the existing stream reader for a reply or the next stationary Tool report."""
        probe = {'command': command, 'lines': [], 'done': threading.Event()}
        with self.grbl._grbl_op_lock:
            self._tool_tlo_probe = probe
        try:
            if command != '?':
                self._grbl_queue_tool_command(command)
                if not probe.get('queued'):
                    return None
            if not probe['done'].wait(5.0) or (command != '?' and not probe.get('ok')):
                return None
            return '\n'.join(probe['lines'])
        finally:
            with self.grbl._grbl_op_lock:
                if self._tool_tlo_probe is probe:
                    self._tool_tlo_probe = None

    def _tool_recheck_state(self):
        """:return: a copy of the open tool change that Resume must check against the machine profile, else None."""
        with self.grbl._grbl_op_lock:
            state = self._tool_resume
            if (state is None or not self.grbl._grbl_tool_change_pending or
                    self.grbl._grbl_tool_command_busy or self.grbl._grbl_recovery is not None):
                return None
            state = dict(state)
        if active_profile_of(self.app) is None and active_profile_problem(self.app) is None:
            return None
        return state

    def _read_tool_reports(self):
        """:return: the replies of `$G`, `$#` and `?` (a worker thread; each is None if it was not read)."""
        if self.grbl._grbl_report_inches is None:
            # an external owner released during the tool change: the stream holds the port, its reader reads $13
            value = parse_grbl_setting(self._read_tool_report('$$'), 13)
            self.grbl._grbl_report_inches = value == 1.0 if value in (0.0, 1.0) else None
        return self._read_tool_report('$G'), self._read_tool_report('$#'), self._read_tool_report('?')

    def _tool_change_recheck(self, reports=None):
        """
        The recheck before Resume (GUI thread; every route that resumes the stream calls it first). After a tool
        change, the REMAINING motion of the prepared program is checked again with the TLO that the tool change set,
        from the position where the machine waits. Nothing is corrected again.

        :param reports: the replies of _read_tool_reports(); None: read them now.
        :return: False if the Resume is refused (the user was told; a reject disables the Resume button).
        """
        state = self._tool_recheck_state()
        if state is None:
            return True
        if self._profile_unusable():
            return False
        profile = active_profile_of(self.app)
        gc_text, offsets_text, status_text = self._read_tool_reports() if reports is None else reports
        report = parse_grbl_status_report(status_text)
        try:
            modal = _live_modal(gc_text)
        except _ModalConflict as err:
            self.app.inform.emit('[ERROR_NOTCL] %s' % str(err))
            return False
        units = modal['units']
        if (gc_text is None or offsets_text is None or report is None or units is None or
                self.grbl._grbl_report_inches is None):
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "Resume refused: the fresh tool-change position and setup could not be confirmed."))
            return False
        # Setup coordinates, offsets and limits are millimetres; only G-code words use modal units.
        factor = 25.4 if self.grbl._grbl_report_inches else 1.0
        try:
            records = parse_grbl_offsets(offsets_text)
        except ValueError:
            records = {}
        offsets = {key: tuple(value * factor for value in pos[:3]) for key, pos in records.items()
                   if re.fullmatch(r'G5[4-9](\.[1-3])?', key)}
        # The offset parser supplies zeros for absent records. A profile recheck
        # needs measured offsets: an omitted record leaves that axis unverified.
        g92 = records.get('G92') if '[G92:' in offsets_text else None
        tlo = records.get('TLO') if '[TLO:' in offsets_text else None
        tlo_xy = (tlo[0] * factor, tlo[1] * factor) if isinstance(tlo, tuple) else (0.0, 0.0)
        for name in records.get('rotated', {}):
            offsets.pop(name, None)
        mpos = self._offsets_position(report, offsets_text, modal['wcs'])
        if mpos is None:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Resume refused: the machine position is not known."))
            return False
        setup = setup_from_controller(
            profile, state['setup'].dialect, units, tuple(v * factor for v in mpos[:3]), offsets or None,
            modal['wcs'], None if g92 is None else tuple(v * factor for v in g92[:3]),
            None if tlo is None else (tlo[2] if isinstance(tlo, tuple) else tlo) * factor,
            feed_mode=modal['feed_mode'])
        setup = dataclasses.replace(setup, distance_mode=modal['distance_mode'], motion_mode=modal['motion_mode'],
                                    plane=modal['plane'], arc_mode=_controller_arc_mode(self.grbl.grbl_ser_port, modal),
                                    axes=state['setup'].axes, grbl_digits=getattr(state['setup'], 'grbl_digits', None),
                                    tlo_xy=tlo_xy, spindle=modal.get('spindle'), speed=modal.get('speed'),
                                    report_inches=self.grbl._grbl_report_inches,
                                    feed=None if modal.get('feed') is None else modal['feed'] * factor)
        _out, result = prepare_output(state['text'], Purpose.STREAM, setup, profile, correct=False)
        numbers = state['numbers']

        def source_line(line):
            return numbers[line - 1] if 0 < line <= len(numbers) else line

        if has_reject(result):
            first = next(v for v in result.violations if v.severity == 'reject')
            message = _('Machine profile "%s": resume refused after the tool change. Line %d (%s): %s') % (
                profile.name, source_line(first.line), first.kind.value, first.message)
            report_gate(self.app, FileGate(False, message, result=result))
            self.app.inform.emit('[ERROR_NOTCL] %s' % message)
            # the read-only queries above counted as tool commands: latch the version that they left
            with self.grbl._grbl_op_lock:
                current = self._tool_resume
                self._resume_refused_version = state['version'] if current is None else current['version']
            self.ui.hold_button.setDisabled(True)
            return False
        note = None
        if result.status is CheckStatus.VIOLATIONS:
            note = _('Machine profile: %d warnings after the tool change') % sum(
                1 for v in result.violations if v.kind is not ViolationKind.UNVERIFIED)
        elif result.status is CheckStatus.PARTIAL:
            note = _('Machine profile: the rest of the program is partially checked after the tool change')
        report_gate(self.app, FileGate(note=note, result=result))
        if note is not None and not self._confirm_profile_resume(note):
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Cancelled."))
            return False
        if self._profile_unusable():
            return False
        if active_profile_of(self.app) != profile:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The machine profile changed. Stop and start the job again."))
            return False
        return True

    def live_setup(self, op, profile, dialect=None, refresh=False):
        """
        The Setup of the Machine Profile check from the state that the controller reports: MPos of the status
        report, the stored offsets and G92 / TLO of `$#`, the active WCS and the units of `$G`. GRBL, grblHAL and
        the E-Cut port (it answers the same reports) are read in the same way. A worker thread that holds `op`.
        `$G` and `$#` are requested once per connection (`refresh` asks again); an answer that is missing or
        malformed leaves its items unknown (None).

        :return: the Setup, or None if the Sender is not connected. self.live_setup_key holds the key of the state.
        """
        port = self.grbl.grbl_ser_port
        if not self.grbl._grbl_connected or port is None:
            return None
        # Use this reservation's $13 for both profile checks, then verify it again at dispatch.
        if (getattr(op, 'name', None) == 'stream' and not op.__dict__.get('report_units_read')
                and not callable(getattr(port, 'prepare_program', None))):
            self._grbl_read_report_units(op)
        cache = self._live_cache
        fresh = refresh or cache is None or cache[0] is not port
        if fresh:
            texts = []
            for command in ('$G', '$#'):
                text, status = self.grbl._grbl_transact(op, command, timeout=5.0, echo=False)
                texts.append(text if status == 'ok' else None)
            cache = self._live_cache = (port, texts[0], texts[1])
        gc_text, offsets_text = cache[1], cache[2]

        modal = _live_modal(gc_text)
        units, active_wcs = modal['units'], modal['wcs']

        # Setup geometry is in millimetres, independently of the modal units of G-code words.
        inches = self.grbl._grbl_report_inches
        factor = None if inches is None else (25.4 if inches else 1.0)

        def scaled(value):
            return None if value is None or factor is None else tuple(v * factor for v in value[:3])

        wcs_offsets = g92 = tlo = None
        tlo_xy = (0.0, 0.0)
        if offsets_text:
            try:
                records = parse_grbl_offsets(offsets_text)
            except ValueError:
                records = {}
            found = {k: scaled(v) for k, v in records.items() if re.fullmatch(r'G5[4-9](\.[1-3])?', k)}
            wcs_offsets = found or None
            if wcs_offsets is not None and any(v is None for v in wcs_offsets.values()):
                wcs_offsets = None
            if '[G92' in offsets_text and 'G92' in records:
                g92 = scaled(records['G92'])
            if '[TLO' in offsets_text and 'TLO' in records and factor is not None:
                raw = records['TLO']
                tlo = (raw[2] if isinstance(raw, tuple) else raw) * factor
                if isinstance(raw, tuple):
                    tlo_xy = (raw[0] * factor, raw[1] * factor)
            if wcs_offsets is not None:
                for name in records.get('rotated', {}):
                    wcs_offsets.pop(name, None)     # a turned work coordinate system is not known to the check
                wcs_offsets = wcs_offsets or None

        report = parse_grbl_status_report(self.grbl._grbl_query_status(op))
        if report is not None and 'mpos' not in report and not fresh:
            # a WPos report needs the offsets of now: the kept `$#` can be older than the last zero
            return self.live_setup(op, profile, dialect, refresh=True)
        machine_pos = scaled(ToolGCodeSender._offsets_position(report, offsets_text, active_wcs))

        # A job's preprocessor is not evidence of the connected firmware.
        digits = None
        if isinstance(port, EcutSenderPort):
            dialect = 'ECUT'
        else:
            if (dialect or '').lower() in ('ecut', 'e-cut'):
                dialect = None
            identity = getattr(self.grbl, '_grbl_identity', None) or {}
            firmware = (identity.get('firmware') or '').lower()
            if (firmware == 'grblhal' or getattr(self.grbl, '_grbl_grblhal', False)
                    or (self.grbl._grbl_caps or {}).get('grblhal')):
                digits = 9
            elif firmware == 'grbl':
                digits = 8
        setup = setup_from_controller(profile, dialect, units, machine_pos, wcs_offsets, active_wcs, g92, tlo,
                                      feed_mode=modal['feed_mode'])
        setup = dataclasses.replace(setup, distance_mode=modal['distance_mode'], motion_mode=modal['motion_mode'],
                                    plane=modal['plane'], arc_mode=_controller_arc_mode(port, modal),
                                    axes=(self.grbl._grbl_caps or {}).get('axes'), grbl_digits=digits,
                                    tlo_xy=tlo_xy, spindle=modal['spindle'], speed=modal['speed'],
                                    report_inches=inches,
                                    feed=None if modal['feed'] is None or factor is None else modal['feed'] * factor)
        self.live_setup_key = (setup.profile_hash,
                               None if wcs_offsets is None else tuple(sorted(setup.wcs_offsets.items())),
                               active_wcs, setup.g92, setup.tlo, setup.start, setup.units,
                               setup.distance_mode, setup.arc_mode, setup.plane, setup.motion_mode, setup.feed_mode,
                               setup.feed, setup.spindle, setup.speed, setup.tlo_xy, setup.grbl_digits)
        return setup

    def live_setup_changed(self, old_key, op, profile, dialect=None):
        """
        Read the state again and compare the profile, position, offsets and modal groups with `old_key`.
        A live setup is valid only while this is False.
        """
        self.live_setup(op, profile, dialect, refresh=True)
        return self.live_setup_key != old_key

    def _report_scale(self):
        """
        :return: the factor that changes a position of a status report (the units of GRBL $13) into the
            units of the job, or None if $13 or the job units are not known.
        """
        inches = self.grbl._grbl_report_inches
        if inches is None:
            return None
        try:
            units = getattr(self._target(), 'units', None)
        except Exception:
            units = None
        if str(units).upper() not in ('MM', 'IN'):
            units = self.units
        if str(units).upper() not in ('MM', 'IN'):
            return None
        return grbl_report_scale(units, inches)

    def _simulation_available(self):
        return (self._stopping_simulation is None and self._tool_pause is None and
                (self.grbl._grbl_connected or self.grbl._grbl_connect_attempt is None) and
                self.grbl._grbl_op is None and self._probe_start_op is None and
                not self.grbl._grbl_close_pending and not self._program_paused and
                self.grbl._controller_state not in ('Run', 'Hold', 'Door', 'Jog', 'Home') and
                not (self.grbl.grbl_ser_port is not None and not self.grbl._grbl_connected))

    def _update_sim_button(self):
        if self.ui is None:
            return
        # enabled in a tool change pause: the click tells why the simulation can not open
        self.ui.sim_button.setEnabled(self._simulation is None and (
            self._tool_pause is not None or self._simulation_available()))

    def on_simulation(self):
        if self._simulation is not None:
            return
        if self._tool_pause is not None:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "A job waits at a tool change. Resume or stop it before the simulation."))
            return
        if not self._simulation_available():
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The simulation cannot open while the controller connects or works, or while a job is prepared."))
            return
        dialog = SimulationDialog(self)
        dialog.height_map = None        # the 3D view can ask for them before the first run
        dialog.preview = ([], ())
        dialog.progress = 0
        dialog.wco = None               # the work offset that the simulated controller reported (mm)
        dialog.numbers = []
        dialog.start_line_entry = FCSpinner()
        dialog.start_line_entry.set_range(1, 9999999)
        dialog.start_line_entry.set_value(1)
        dialog.start_line_entry.setToolTip(_("The line of the program where the simulation starts."))
        dialog.layout().insertWidget(0, dialog.start_line_entry)
        dialog.layout().insertWidget(0, QtWidgets.QLabel(_("Start line")))
        dialog.layout().insertWidget(2, QtWidgets.QLabel(_("Single block is not simulated: the program runs on.")))
        dialog.clock = None
        self._simulation = dialog
        self._simulation.show()
        self._update_sim_button()
        self._connection_controls()     # the simulated family is fixed while the window is open
        self._apply_machine_state()     # without a controller the Stop button stops the simulation

    def _simulation_rules(self, backend):
        """
        The rules of the simulated controller family (GUI thread, memory only): its `$I` answer gives the
        capabilities, as at the connect of a real controller.

        :return: (capabilities, M6 policy, (rx_size, max_line))
        """
        controller = SimulationController(backend)
        try:
            text = controller.transact(b'$I\n')
        finally:
            controller.close()
        caps = grbl_capabilities(parse_grbl_identity(text or ''))
        return caps, self._effective_m6_policy(caps, controller.port), self._line_limits(caps)

    def _start_simulation(self):
        dialog = self._simulation
        if dialog is None or dialog.running or not self._simulation_available():
            return
        autolevel = self.ui.autolevel_cb.get_value() is True
        profile = active_profile_of(self.app)
        if not self._program_edit_applied():
            return
        start_line = dialog.start_line_entry.get_value()
        if autolevel and start_line > 1:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "The simulation of a levelled job starts at line 1. Set the start line to 1."))
            return
        try:
            # the rules of the simulated controller family, not of the live port
            sim_caps, m6_policy, (rx_size, max_line) = self._simulation_rules(dialog.backend)
        except Exception as err:
            self.app.inform.emit('[ERROR_NOTCL] %s' % str(err))
            return
        if not (self.build_job(keep_markers=True) if autolevel else
                self.build_stream_job(rules=(m6_policy, (rx_size, max_line)))):
            return
        lines = list(self.job_lines)
        if not lines:
            return
        probe_lines = []
        points = ()
        target = self._target()
        scale = 25.4 if target.units.upper() == 'IN' else 1.0
        probe_heights = []
        check_mode = self.ui.check_mode_cb.isChecked()
        restart = None
        if start_line > 1:
            # the same re-entry lines as a real Start from a line, from the state of the new simulated controller
            restart = SenderGen.prepare_restart(
                lines, start_line, target.z_move, target.units, target.coords_decimals,
                None if profile is None else lambda text: self._profile_compute(text, target, profile, None,
                                                                                correct=False),
                float(self.app.options.get("tools_grbl_spindle_dwell", 3.0)), (rx_size, max_line),
                confirmed_tlo=0.0, initial=self.SIMULATED_START)
            if restart.error is not None:
                self.app.inform.emit('[ERROR_NOTCL] %s' % restart.error)
                return
            if restart.outcome is not None and not self._profile_present(profile, restart.outcome):
                return
        if autolevel:
            if dialog.backend == 'virtual_ecut':
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    'Virtual E-Cut has no sensor model. Probe/levelling simulation is unavailable.'))
                return
            if profile is not None:
                try:
                    if not SenderGen.correction_required(self._job_text(target), target, profile):
                        raise ValueError(_('Use the original generated job to simulate design-frame levelling.'))
                except (CorrectionRefused, ValueError) as err:
                    self.app.inform.emit('[ERROR_NOTCL] %s' % str(err))
                    return
            if not self.levelling.al_voronoi_geo_storage:
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("Add probe points before simulating auto-levelling."))
                return
            if self.levelling._al_data_units != target.units.upper():
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "The units of the CNCJob object and of the height map do not match."))
                return
            inputs = self._al_read_probe_inputs()
            if inputs is None:
                return
            travel_z, depth, feed = inputs
            if travel_z * scale <= 0.25:
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "Simulation probe travel Z must be above the 0.25 mm simulated surface."))
                return
            preprocessors = [str(name or '').lower() for name in (target.pp_geometry_name, target.pp_excellon_name)]
            if (self._tlo_line(lines) is not None or target.pp_solderpaste_name is not None or
                    any(marker in name for name in preprocessors for marker in ('roland', 'hpgl', 'laser'))):
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("This program can not be height-compensated."))
                return
            # ponytail: independent samples model warp; use a spatial surface if smooth warp is needed.
            # a fixed seed: 2 runs of the same map give the same heights
            heights = random.Random(0)
            points = tuple((v['point'].x, v['point'].y, heights.uniform(0.0, 0.25) / scale)
                           for v in self.levelling.al_voronoi_geo_storage.values())
            if any(not math.isfinite(value) for point in points for value in point):
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("The height map contains invalid values."))
                return
            # a private engine: the simulated heights stay out of the interpolation state of the real map
            leveler = LevellingEngine(self.app, arc_segment=self.levelling._al_arc_segment(target))
            job = SenderGen.job_proxy(target, lines)
            job.level_segment = self._seg_len(target)
            result = leveler.autolevell_gcode(
                job, self.ui.al_method_radio.get_value(),
                snapshot=(points, target.units.upper(), self.levelling._al_grid_tolerance()), strict=True)
            if result is None:
                return
            lines = [line for line in result['job'].splitlines() if line.strip()]
            if profile is not None:
                outcome = self._profile_compute('\n'.join(lines) + '\n', target, profile, None)
                if not self._profile_present(profile, outcome):
                    return
                lines = [line for _number, line in SenderGen.clean_lines_numbered(outcome.out)]
            if m6_policy == 'skip':
                # only the M6 word goes, as in SenderGen.prepare_levelled_job()
                lines = [line for line in (' '.join(SenderGen._M6_WORD_RE.sub(' ', line).split()) for line in lines)
                         if line]
            if validate_stream_lines(lines, rx_size, max_line) is not None:
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("The levelled G-code has a line longer than GRBL accepts."))
                return
            probe_lines = ['G20 G90' if scale == 25.4 else 'G21 G90', 'G0 Z%.6f' % travel_z]
            for x, y, height in points:
                x, y = map_point(profile, x, y)
                probe_heights.append(height * scale)
                probe_lines.extend(['G0 X%.6f Y%.6f' % (x, y), 'G38.2 Z%.6f F%.6f' % (depth, feed),
                                    'G0 Z%.6f' % travel_z])
            probe_lines.append('G0 X0 Y0')
        if SenderGen.has_control_text(lines, dialog.backend != 'virtual_ecut'):
            self.app.inform.emit('[ERROR_NOTCL] %s' % SenderGen.control_text_error())
            return
        try:
            if autolevel and target.units.upper() == 'IN' and not SenderGen.sets_units(lines):
                raise ValueError(_("The program does not set its units (G20/G21)."))
            segments, chords = self._simulation_preview(lines, target, probe_lines, points, travel_z
                                                        if probe_lines else None)
        except ValueError as err:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("The program cannot be simulated"), str(err)))
            return
        dialog.preview = (segments, chords)
        dialog.height_map = None
        dialog.progress = 0
        dialog.wco = None
        numbers = self.job_line_numbers
        dialog.numbers = list(numbers) if not autolevel and len(numbers) == len(lines) else []
        dialog.clock = QtCore.QElapsedTimer()
        dialog.clock.start()
        try:
            controller = SimulationController(dialog.backend)
        except Exception as err:
            self.app.inform.emit('[ERROR_NOTCL] %s' % str(err))
            return
        self._run_simulation(dialog, controller, target, lines, probe_lines, points, probe_heights, check_mode,
                             m6_policy, sim_caps, rx_size, max_line,
                             None if restart is None else (restart.preamble, restart.resumed))

    def _simulation_preview(self, lines, target, probe_lines, points, travel_z):
        """
        The 3D path of a simulation.

        :return: (segments, chords)
        :raises ValueError: the program can not be drawn (for example an expression)
        """
        if probe_lines:
            # Only the simulator knows the contact position. Keep real probe parsing conservative.
            display = list(probe_lines)
            display[0] = 'G90'
            display[1] = 'G0 X0 Y0 Z%.6f' % travel_z
            for i, (_x, _y, height) in enumerate(points):
                display[3 + 3 * i] = 'G1 Z%.6f' % height
            segments = parse_toolpath(SenderGen.preview_lines(display, target.units, target.coords_decimals),
                                      start=(0, 0, 0))
            # Keep the cutting path visible without accepting it during the probing phase.
            segments.extend((len(probe_lines) + i, a, b, rapid)
                            for i, a, b, rapid in parse_toolpath(
                                SenderGen.preview_lines(lines, target.units, target.coords_decimals),
                                start=(0, 0, 0)))
            chords = ()
        else:
            display, indexes, chords = self._display_lines(lines, target)
            segments = parse_toolpath(display, start=(0, 0, 0))
            if indexes is not None:
                segments = [(indexes[i], a, b, rapid) for i, a, b, rapid in segments]
        return segments, chords

    def _run_simulation(self, dialog, controller, target, lines, probe_lines, points, probe_heights, check_mode,
                        m6_policy, sim_caps, rx_size, max_line, restart=None):
        """
        Start the worker of a prepared simulation (GUI thread).

        :param restart: (preamble, resumed lines) of a start from a line, or None
        """
        if controller.probe_heights is not None:
            controller.probe_heights.extend(probe_heights)
        controller.set_speed(dialog.slider.value())
        dialog.controller = controller
        dialog.units = target.units.upper()
        if dialog.saved_progress is None:
            # the progress of the last job comes back when the window closes
            dialog.saved_progress = self.ui.progress_bar.value()
            dialog.saved_time = self.ui.time_label.text()
        dialog.running = True
        self._simulation_stop_requested = False
        dialog.start_button.setEnabled(False)
        dialog.stop_button.setEnabled(True)
        dialog.pause_button.setEnabled(True)
        dialog.pause_button.setText(_("Pause"))
        self._preview_generation += 1
        self._console().set_program(probe_lines or lines)
        self.ui.progress_bar.setValue(0)
        self._apply_machine_state()
        self.ui.object_combo.setEnabled(False)
        if self.view3d is not None:
            if probe_lines:
                self.view3d.set_height_map(None)
            self.view3d.set_toolpath(*dialog.preview)
            if self.session_option('tools_gcode_fit_view'):
                self.on_fit_view()

        pending = {}
        console_lines = []
        last_update = time.monotonic()

        def flush(force=False):
            nonlocal last_update
            now = time.monotonic()
            # Keep fast simulations from queuing a redraw and selection update for every line.
            if not force and now - last_update < 0.05:
                return
            if console_lines:
                self.simulation_event_sig.emit(dialog, 'console', '\n'.join(console_lines))
                console_lines.clear()
            for kind, value in pending.items():
                self.simulation_event_sig.emit(dialog, kind, value)
            pending.clear()
            last_update = now

        def event(kind, value):
            if kind == 'console':
                console_lines.append(value)
            else:
                pending[kind] = value
            flush()

        # the lines to send and the line of the job that the first one stands for (the preamble lies before it)
        program, first = lines, 0
        if restart is not None:
            preamble, resumed = restart
            first = len(lines) - len(resumed)
            lines = lines[:first] + list(resumed)
            program, first = list(preamble) + list(resumed), first - len(preamble)

        # the inputs of a tool change Resume, as _start_inputs() reads them for a real Start
        travel_z = target.z_move
        spindle_dwell = float(self.app.options.get("tools_grbl_spindle_dwell", 3.0))

        def worker_task():
            result = {'status': 'error', 'done': 0}
            entered_check = False
            try:
                if controller.cancel.is_set():
                    result['status'] = 'cancelled'
                    return
                if probe_lines:
                    result = stream_lines(
                        probe_lines, controller.write, controller.readline, rx_size=rx_size, max_line=max_line,
                        poll_status=True, poll_interval=0.05,
                        stall_timeout=30.0,
                        on_progress=lambda done, total: event('progress', (done, total)),
                        on_line=lambda line: event('console', line),
                        on_status=lambda line: event('status', controller.parse_status(line)))
                    if result['status'] != 'finished' or controller.cancel.is_set():
                        if controller.cancel.is_set():
                            result['status'] = 'cancelled'
                        return
                    flush(force=True)
                    self.simulation_event_sig.emit(dialog, 'program', (lines, points))
                if check_mode:
                    result = stream_lines(['$C'], controller.write, controller.readline)
                    if result['status'] != 'finished':
                        return
                    entered_check = True
                # The same character-counting streamer as the physical controller, with private I/O.
                prepare = getattr(controller.port, 'prepare_program', None)
                if callable(prepare) and not check_mode:
                    prepare(program)
                # the tool change flow of a real Start of this family (_grbl_stream_run)
                host_tool_change = m6_policy == 'pause' and not callable(prepare)
                tool_change_ack = not callable(prepare) and not sim_caps.get('automatic_tool_change', False)
                job_start = None
                if host_tool_change and not check_mode and any(SenderGen._has_m6(line) for line in lines):
                    # as at a real Start: read the controller state and check that each M6 can resume
                    job_start = controller.job_start()
                    reason = (_("Could not read the state of the controller. The job was not started.")
                              if job_start is None else SenderGen.check_tool_change_job(
                                  lines, list(range(1, len(lines) + 1)), travel_z, target.units,
                                  target.coords_decimals, spindle_dwell, job_start))
                    if reason is not None:
                        result.update(status='error', last_text=reason)
                        return

                def run(part, base):
                    """Stream `part` (the job from line `base`); 'tool_change' gives 'index' in `part`."""
                    # GRBL does not accept a new block while M0/M1 holds it. Retire that
                    # block and wait for Resume before feeding the rest of the source.
                    chunks, chunk = [], []
                    for line in part:
                        chunk.append(line)
                        if (not check_mode and not callable(prepare) and
                                re.search(r'(?<![A-Z])M0*[01](?![\d.])', line, re.IGNORECASE)):
                            chunks.append(chunk)
                            chunk = []
                    if chunk:
                        chunks.append(chunk)
                    completed, offset = 0, 0
                    res = {'status': 'finished', 'done': 0}
                    for chunk in chunks:
                        res = stream_lines(
                            chunk, controller.write, controller.readline, rx_size=rx_size, max_line=max_line,
                            poll_status=True, poll_interval=0.05,
                            stall_timeout=30.0, check_mode=check_mode,
                            tool_change_ack=tool_change_ack, host_tool_change=host_tool_change,
                            on_manual_tool_change=lambda index: event('tool', index),
                            on_progress=lambda done, total: event(
                                'progress', (max(0, base + completed + done), len(lines))),
                            on_line=lambda line: event('console', line),
                            on_status=lambda line: event('status', controller.parse_status(line)))
                        completed += res['done']
                        if res['status'] == 'tool_change':
                            res['index'] += offset
                            break
                        if res.get('errors'):
                            # the index of the error in the job, not in the chunk
                            # (an error in the preamble of a start from a line: that line)
                            res['error'] = (max(base + offset + res['errors'][0][0], len(lines) - len(part) if
                                                restart is None else first + len(restart[0])), res['errors'][0][1])
                        offset += len(chunk)
                        if res['status'] != 'finished' or res.get('errors'):
                            break
                        if not check_mode and not controller.wait_idle(event):
                            res['status'] = 'cancelled'
                            break
                    res['done'] = completed
                    return res

                part, base = program, first
                while True:
                    result = run(part, base)
                    result['done'] = max(0, result['done'] + base)
                    if result['status'] != 'tool_change':
                        break
                    # the host tool change: the spindle stops and the operator presses Resume in the dialog
                    next_index = base + result['index']
                    m6_index = next_index - 1
                    if not SenderGen._has_m6(lines[m6_index]):
                        m6_index -= 1       # an M0 line followed the M6 line
                    if controller.transact(b'M5\n') is None:
                        result.update(status='error', last_text='M5')
                        break
                    controller.host_tool_change = controller.paused = True
                    event('tool', m6_index)
                    flush(force=True)
                    while controller.host_tool_change and not controller.cancel.is_set():
                        controller.cancel.wait(.02)
                    if controller.cancel.is_set():
                        break
                    try:
                        preamble, part = SenderGen.tool_change_resume(
                            lines, m6_index, next_index, travel_z, target.units, target.coords_decimals,
                            spindle_dwell, job_start)
                    except ValueError as err:
                        result.update(status='error', last_text=str(err))
                        break
                    # the restart lines of the Resume (no job lines: no progress), then the rest of the job
                    resume_res = stream_lines(
                        preamble, controller.write, controller.readline, rx_size=rx_size, max_line=max_line,
                        poll_status=True, poll_interval=0.05, stall_timeout=30.0,
                        on_line=lambda line: event('console', line),
                        on_status=lambda line: event('status', controller.parse_status(line)))
                    if resume_res['status'] != 'finished' or resume_res.get('errors'):
                        result.update(status='error', last_text=resume_res.get('last_text', ''),
                                      errors=resume_res.get('errors'))
                        break
                    base = next_index
                if result.get('errors'):
                    result['status'] = 'error'
            except Exception as err:
                self.app.log.exception('G-code simulation -> %s' % str(err))
                result['status'] = 'error'
                result['last_text'] = str(err)
            finally:
                if entered_check and not controller.cancel.is_set():
                    try:
                        controller.exit_check()
                    except Exception as err:
                        result.update(status='error', last_text=str(err))
                if controller.cancel.is_set():
                    result['status'] = 'cancelled'
                if hasattr(controller.port, 'position'):
                    controller.position = tuple(controller.port.position)
                try:
                    controller.close()
                except Exception as err:
                    result.update(status='error', last_text=str(err))
                event('position', tuple(controller.position))
                flush(force=True)
                self.simulation_event_sig.emit(dialog, 'finished', result)

        self.app.worker_task.emit({'fcn': worker_task, 'params': []})

    def _on_simulation_event(self, dialog, kind, value):
        if (kind == 'finished' and self._simulation is None and
                self._stopping_simulation is dialog):
            self._stopping_simulation = None
            self._simulation = dialog
        if self._simulation is not dialog:
            return
        if kind == 'progress':
            dialog.progress = value[0]
            self._progress_acked = None     # the simulation shows the acknowledged line
            self._on_stream_progress(*value)
        elif kind == 'console':
            self._console().append(value)
        elif kind == 'program':
            lines, points = value
            target = self._target()
            try:
                display = SenderGen.preview_lines(lines, target.units, target.coords_decimals)
                dialog.preview = (parse_toolpath(display, start=(0, 0, 0)), ())
            except ValueError as err:
                # the preview of the probing made the same check: only the path is missing
                self.app.inform.emit('[ERROR_NOTCL] %s' % str(err))
                dialog.preview = ([], ())
            dialog.height_map = build_bilinear_grid(points, self.levelling._al_grid_tolerance())
            dialog.progress = 0
            self._console().set_program(lines)
            self.ui.progress_bar.setValue(0)
            if self.view3d is not None:
                self._update_3d_height_map()
                self.view3d.set_toolpath(*dialog.preview)
        elif kind == 'status' and value is not None:
            dialog.controller.paused = value['state'].split(':')[0] in ('Hold', 'Door', 'Tool')
            if 'wco' in value:
                dialog.wco = tuple(value['wco'])
            machine = value.get('mpos')
            if machine is None and 'wpos' in value and dialog.wco is not None:
                machine = tuple(w + o for w, o in zip(value['wpos'], dialog.wco))
            if machine is not None:
                dialog.controller.position = tuple(machine)
            dialog.pause_button.setText(_("Resume") if dialog.controller.paused else _("Pause"))
            self._show_simulation_position(dialog, work_position(value, dialog.wco), machine)
            self._apply_machine_state()
        elif kind == 'tool':
            dialog.controller.paused = True
            dialog.pause_button.setText(_("Confirm tool / Resume"))
            self._apply_machine_state()
        elif kind == 'position':
            self._show_simulation_position(dialog, work_position({'mpos': value}, dialog.wco), value)
        elif kind == 'finished':
            dialog.showed_status = True
            dialog.running = False
            self._simulation_stop_requested = False
            dialog.start_button.setEnabled(True)
            dialog.stop_button.setEnabled(False)
            dialog.pause_button.setEnabled(False)
            self._program_paused = False
            self._apply_machine_state()
            self.ui.object_combo.setEnabled(True)
            status = value['status']
            reason = value.get('last_text') or status
            if value.get('error') is not None:
                # the reply of the line that failed; the last reply can be the `ok` of a later line
                index, reply = value['error']
                reason = '%s %d: %s' % (_("Line"), dialog.numbers[index] if index < len(dialog.numbers) else index + 1,
                                        code_text(reply, dialog.backend == 'virtual_grblhal'))
            text = (_("Finished") if status == 'finished' else
                    _("Stopped") if status == 'cancelled' else
                    _("Error") + ': ' + reason)
            self.ui.status_label.setText(_("Simulation") + ': ' + text)
            self.ui.status_strip.set_state('Idle')
            if dialog.closing:
                self._close_simulation()

    def _show_simulation_position(self, dialog, position, machine=None):
        """Show the work position (mm) of the simulated machine; None: the controller did not report its offset."""
        dialog.showed_status = True
        pos = None if position is None else scale_position(
            position, 1 / 25.4 if dialog.units == 'IN' else 1.0)      # the rotary A is in degrees
        machine_pos = None if machine is None else scale_position(
            machine, 1 / 25.4 if dialog.units == 'IN' else 1.0)
        state = 'Hold' if dialog.controller.paused else 'Run'
        self.ui.status_label.setText(_("Simulation") + (': ' + _("position unknown") if pos is None else ''))
        self.ui.status_strip.set_state(state)
        self.ui.status_strip.set_position(pos, dialog.units)
        if self.view3d is not None:
            self.view3d.set_coordinates(pos, machine_pos, dialog.units, state=state)
            if pos is not None:
                self.view3d.set_tool_position(pos)
            self.view3d.tool.visible = pos is not None

    def _close_simulation(self):
        if self._simulation is None:
            return
        if self._simulation.running:
            self._simulation.closing = True
            self._simulation.stop()
            return
        dialog = self._simulation
        self._simulation = None
        dialog.deleteLater()
        if dialog.showed_status:
            # Don't present virtual coordinates or Idle as observations from the real controller.
            self._last_work = None
            self._invalidate_coordinates()
            self.ui.status_label.setText('')
            self.ui.status_strip.set_state(_("Status unknown") if self.grbl._grbl_port_ready() else None)
            if self.view3d is not None:
                self.view3d.tool.visible = False
        self._update_3d_height_map()
        if self.ui is not None:
            if dialog.saved_progress is not None:
                self.ui.progress_bar.setValue(dialog.saved_progress)
                self.ui.time_label.setText(str(dialog.__dict__.get('saved_time') or self.ui.time_placeholder))
            elif not self.ui.time_label.text():
                self.ui.time_label.setText(self.ui.time_placeholder)
            # the program of the console and the (levelled) 3D toolpath of the selected object come back
            self._job_preview_options_changed()
            self._apply_machine_state()
            self._connection_controls()
        self._update_sim_button()

    def _on_status_report(self, report):
        if report is None:
            return
        if '_sender_port' in report and (
                report['_sender_port'] is not self.grbl.grbl_ser_port or
                report['_sender_generation'] != self.grbl._grbl_safety_generation or
                time.monotonic() - report.get('_sender_time', time.monotonic()) > 3.0):
            return
        self.grbl._controller_state = report['state'].split(':')[0]
        self._report_pins = (self.grbl.grbl_ser_port, report.get('pins', ''))
        self._hold_substate = str(report.get('substate', report['state'].partition(':')[2]))
        if self.grbl._controller_state != 'Hold' and self._hold_spindle_stopped:
            self._hold_spindle_stopped = False      # the controller starts the spindle again when the hold ends
            if self.grbl._controller_state == 'Run':
                self.spindle_state_sig.emit(True)
        predates_hold = (self._hold_requested and
                         report.get('_sender_time', float('inf')) < self._hold_requested_time)
        if not predates_hold and self.grbl._controller_state in ('Hold', 'Door', 'Tool') and not (
                self.grbl._controller_state == 'Hold' and self._hold_substate == '1'):
            self._hold_requested = False
        elif self.grbl._controller_state == 'Alarm' or (
                self.grbl._controller_state == 'Idle' and self.grbl._grbl_op is None):
            self._hold_requested = False
        self.grbl._controller_state_time = time.monotonic()
        self.grbl._controller_state_generation = self.grbl._grbl_safety_generation
        self._schedule_busy_poll()
        self._pendant_report(report)
        if self._kept_across_reset:
            return      # the UI of the old project is deleted: run() builds the next one
        self.sender_io.on_status_report(report)
        if self._resume_refused_version is not None:
            # the recheck refused the Resume: the button works again after the next tool command or the end of the tool change
            state = self._tool_resume
            if state is None or state['version'] != self._resume_refused_version:
                self._resume_refused_version = None
                self.ui.hold_button.setDisabled(False)
        was_paused = self._program_paused is True
        # a grblHAL manual M6 holds the job in the Tool state, like Hold and Door
        self._program_paused = report['state'].split(':')[0] in ('Hold', 'Door', 'Tool')
        if was_paused and not self._program_paused and report['state'] == 'Run':
            if self.view3d is not None:
                self.view3d.set_selected_line(None)
            console = self.app.ui.grbl_console_dock.widget()
            if isinstance(console, GrblConsole):
                console._follow_program(console.follow_cb.isChecked())
        if 'wco' in report:
            self.grbl._last_wco = report['wco']
        # A queued reader report may predate the ownership already seen at the port.
        if '_sender_port' not in report:
            self.grbl._grbl_update_ownership(report)
        if self.grbl._grbl_units_stale:
            self._grbl_read_units_after_release(report['state'].split(':')[0])
        camera_scale = self._camera_report_scale()
        machine = self._report_machine_position(report, self.grbl._last_wco)
        if machine is not None and camera_scale is not None:
            camera_z = machine[2] * camera_scale
            if math.isfinite(camera_z):
                self._camera_last_z = camera_z
            calibration = self.camera_calibration
            if calibration is not None:
                calibration.note_position((machine[0] * camera_scale, machine[1] * camera_scale), self.units)
        pos = work_position(report, self.grbl._last_wco)
        text = report['state']
        strip_units = None
        if pos is not None:
            scale = self._report_scale()
            if scale is None:
                # a position in the wrong units is worse than none
                pos = None
                text += '   %s' % _("position unknown (GRBL $13 not read)")
            else:
                pos = scale_position(pos, scale, self._a_axis_linear())
                try:
                    units = getattr(self._target(), 'units', None)
                except Exception:
                    units = None
                if str(units).upper() not in ('MM', 'IN'):
                    units = self.units
                strip_units = units
                text += '   %s (%s): X %.3f  Y %.3f  Z %.3f' % (
                    _("Work position"), units.lower(), *pos[:3])
        if 'spindle_actual' in report:
            # the measured RPM that grblHAL adds to FS when the spindle has an encoder
            text += '   RPM %d' % round(report['spindle_actual'])
        text += self._ecut_queue_suffix()
        if self.view3d is not None and pos is not None and self.grbl._controller_state in (
                'Idle', 'Run', 'Hold', 'Door', 'Jog', 'Home', 'Check'):
            text = self._ecut_queue_suffix().strip()
        rpm = report.get('spindle_actual', report.get('spindle'))
        accessory = report.get('accessory', '').upper()
        if 'S' in accessory or 'C' in accessory:
            self._on_spindle_state(True)
        elif 'accessory' in report or (not self.grbl._grbl_grblhal and 'ov' in report):
            # Stock GRBL omits A when all accessories are off. Without FS the button
            # follows the accessory report, but a pending stop still needs confirmation.
            if rpm is None:
                self._spindle_unknown = self._spindle_unknown or self._spindle_on
                self._spindle_on = False
                self._refresh_spindle_button()
            elif rpm == 0 and report.get('spindle', 0) == 0:
                self._on_spindle_state(False)
        if rpm is not None:
            field = self.ui.spindle_rpm_entry
            field.setToolTip((_("Measured RPM: %d") if 'spindle_actual' in report else
                              _("Controller-reported RPM: %d")) % round(rpm))
            running = self._spindle_on
            requested = self._spindle_requested_rpm
            if requested is not None and (requested[:2] != (self.grbl.grbl_ser_port, self.grbl._grbl_safety_generation)
                                          or report.get('spindle') == requested[2]
                                          or time.monotonic() - requested[3] >= 3.0):
                self._spindle_requested_rpm = requested = None
            pending = (requested is not None
                       and requested[:2] == (self.grbl.grbl_ser_port, self.grbl._grbl_safety_generation)
                       and time.monotonic() - requested[3] < 3.0 and report.get('spindle') != requested[2])
            if running and not pending and not field.hasFocus() and not field.lineEdit().hasFocus():
                blocked = field.blockSignals(True)
                field.set_value(round(rpm))
                field.blockSignals(blocked)
            if self.view3d is not None and pos is not None:
                text += ('   ' if text else '') + 'RPM %d' % round(rpm)
        if getattr(self.grbl.grbl_ser_port, 'virtual_backend_id', None) in VIRTUAL_BACKENDS:
            text = _("Virtual (memory only)") + (': ' + text if text else '')
        self.ui.status_label.setText(text)
        self.ui.status_strip.set_state(report['state'])
        self.ui.status_strip.set_position(pos, strip_units)
        self._last_work = pos
        self._show_active_wcs()
        if report['state'].split(':')[0] != 'Alarm':
            self.ui.status_strip.set_alarm(None)
        elif not self.ui.status_strip.alarm_label.text():
            self.ui.status_strip.set_alarm(
                code_text('ALARM:' + report['substate'], self.grbl._grbl_grblhal) if 'substate' in report else 'ALARM')
        self._apply_machine_state()
        if 'ov' in report:
            self._feed_override_pct = report['ov'][0]
            self._rapid_override_pct = report['ov'][1]
            self.ui.ov_values_label.setText(_('F: %d%%  R: %d%%  S: %d%%') % report['ov'])
        if self.view3d is not None:
            if pos is not None:
                self.view3d.set_tool_position(pos)
            self.view3d.tool.visible = pos is not None     # an old marker is not the position of the tool
        if self.view3d is not None:
            scale = self._report_scale()
            # Use the same session-scoped offset as the status strip and camera.
            work = pos
            try:
                units = getattr(self._target(), 'units', None)
            except Exception:
                units = None
            if units not in ('MM', 'IN'):
                units = self.units
            if scale is None:
                work = machine = None
                units = None
            else:
                linear = self._a_axis_linear()
                machine = scale_position(machine, scale, linear) if machine is not None else None
            # $22: bit 0 enables homing (grblHAL uses more bits of the same setting)
            not_homed = int((self._grbl_settings or {}).get(22) or 0) & 1 == 1 and not self._homed_this_session
            self.view3d.set_coordinates(work, machine, units, wcs=self._active_wcs, state=report['state'],
                                        not_homed=not_homed)
        if self.camera_calibration is not None and self.camera_calibration.has_calibration:
            self._camera_refresh_ui()

    def _reported_stationary(self):
        """
        Positive evidence that the machine stands still: a fresh Idle report of the controller.
        The local flags do not see motion that another source started (pendant, SD card), or a
        jog/command that the controller accepted and still executes.
        """
        return self.grbl._controller_state == 'Idle' and time.monotonic() - self.grbl._controller_state_time <= 3.0

    def emit_sender_status(self, report, op):
        if report is None:
            return
        self.status_report_sig.emit(dict(report, _sender_port=op.port,
                                        _sender_generation=op.safety_generation, _sender_time=time.monotonic()))

    def _invalidate_coordinates(self):
        self._position_generation += 1
        self._last_work = None
        self.grbl._last_wco = None
        # The Plot 3D overlay can be destroyed before the port-closed signal arrives.
        if self.ui is not None and not self._kept_across_reset and not _qt_deleted(self.ui.status_strip):
            self.ui.status_strip.set_position(None, None)
        if self.view3d is not None:
            try:
                self.view3d.set_coordinates(None, None, None)
            except RuntimeError:
                pass  # a destroyed canvas must never prevent the controller stop/reset

    def _lock_execution_view(self):
        if self._execution_tabs is not None:
            return
        tabs = self.app.ui.plot_tab_area
        if not isinstance(tabs, QtWidgets.QTabWidget):
            return
        self.on_show_3d(prepare=False)     # the stream launch prepares its own 3D path
        plot = self.app.area_3d_tab
        if tabs.indexOf(plot) < 0:
            return
        self._execution_tabs = tabs
        self._execution_plot = plot
        self._execution_close_guard = getattr(plot, 'confirm_close', None)
        plot.confirm_close = lambda: False
        self._execution_tab_states = [(tabs.widget(i), tabs.isTabEnabled(i)) for i in range(tabs.count())]
        bar = tabs.tabBar
        self._execution_bar = bar() if callable(bar) else bar
        self._execution_buttons = []
        for i in range(tabs.count()):
            for side in (QtWidgets.QTabBar.ButtonPosition.LeftSide, QtWidgets.QTabBar.ButtonPosition.RightSide):
                button = self._execution_bar.tabButton(i, side)
                if button is not None:
                    self._execution_buttons.append((button, button.isEnabled()))
                    button.setEnabled(False)
        self._execution_bar.installEventFilter(self)
        tabs.currentChanged.connect(self._keep_execution_view)
        self._keep_execution_view()

    def _keep_execution_view(self, *_args):
        tabs = self._execution_tabs
        if tabs is None:
            return
        plot = self._execution_plot
        for i in range(tabs.count()):
            widget = tabs.widget(i)
            if not any(saved is widget for saved, _enabled in self._execution_tab_states):
                self._execution_tab_states.append((widget, tabs.isTabEnabled(i)))
            tabs.setTabEnabled(i, widget is plot)
        if tabs.currentWidget() is not plot:
            tabs.setCurrentWidget(plot)

    def eventFilter(self, obj, event):
        canvas = self.app.plotcanvas3d
        if obj is getattr(canvas, 'native', None) and event.type() in (QtCore.QEvent.Type.Hide, QtCore.QEvent.Type.Close):
            if self.ui is not None and not _qt_deleted(self.ui.homing_popup):
                self.ui.homing_popup.hide()
        if obj is self._execution_bar and event.type() in (
                QtCore.QEvent.Type.MouseButtonPress, QtCore.QEvent.Type.MouseButtonRelease,
                QtCore.QEvent.Type.MouseButtonDblClick, QtCore.QEvent.Type.MouseMove):
            return True  # no close, detach or switch; the canvas and operator controls stay live
        return super().eventFilter(obj, event)

    def _unlock_execution_view(self):
        tabs = self._execution_tabs
        if tabs is None:
            return
        self._execution_tabs = None
        try:
            if self._execution_close_guard is None:
                del self._execution_plot.confirm_close
            else:
                self._execution_plot.confirm_close = self._execution_close_guard
            tabs.currentChanged.disconnect(self._keep_execution_view)
            self._execution_bar.removeEventFilter(self)
            for button, enabled in self._execution_buttons:
                if not _qt_deleted(button):
                    button.setEnabled(enabled)
            for widget, enabled in self._execution_tab_states:
                index = tabs.indexOf(widget)
                if index >= 0:
                    tabs.setTabEnabled(index, enabled)
        except (RuntimeError, TypeError):
            pass  # the application may already have deleted the plot tabs
        self._execution_bar = None

    def _job_preview_options_changed(self, *_args):
        dialog = self._simulation
        if self.grbl._grbl_op is not None or self._tool_pause is not None or (dialog is not None and dialog.running):
            return
        self._reload_console_program(self._target())
        if self.view3d is not None:
            self._schedule_3d_preview()

    def _schedule_3d_preview(self):
        self._preview_generation += 1
        generation = self._preview_generation

        def show_after_load():
            if generation != self._preview_generation or self.ui is None or _qt_deleted(self.ui.status_strip):
                return      # the UI this preview was queued for is gone
            self._cleanup_3d_if_inactive()
            if generation == self._preview_generation:
                self.on_show_3d()

        QtCore.QTimer.singleShot(0, show_after_load)

    def on_show_3d(self, *, prepare=True):
        self.app.on_3d_area()
        canvas = self.app.plotcanvas3d
        if canvas is None:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The Plot 3D tab is not available."))
            return
        if self.view3d is None or self.view3d.canvas is not canvas:
            if self.view3d is not None:
                old_view = self.view3d
                self._detach_overlay_controls()
                old_view.clear()
            self.view3d = SenderView3d(canvas)
            if self.view3d.dro is not None:
                self.view3d.dro.dro_clicked.connect(self.on_dro_clicked)
                self.view3d.dro.zero_requested.connect(self.on_dro_zero_requested)
                self._apply_a_axis_ui(self.grbl._grbl_connected)
            # the sender view starts in the isometric view; later the camera stays as the user turns it
            canvas.view.camera.set_view('iso')
        self._mount_emergency_stop()
        dialog = self._simulation
        if dialog is not None and dialog.running:
            self.view3d.set_toolpath(*dialog.preview)
            self.view3d.set_accepted(dialog.progress - 1)
            self._update_3d_height_map()
            position = work_position({'mpos': dialog.controller.position}, dialog.wco)
            if position is not None:
                self.view3d.set_tool_position(scale_position(position, 1 / 25.4 if dialog.units == 'IN' else 1.0))
            if self.session_option('tools_gcode_fit_view'):
                self.on_fit_view()
            return
        self._update_3d_excellon()
        if self.ui.plot_probing_pts_cb.get_value() and self.levelling.al_voronoi_geo_storage:
            self.levelling.show_probing_geo(True, reset=True)
        else:
            self.view3d.probing_shapes.clear(update=True)
        self._preview_generation += 1
        generation = self._preview_generation
        target = self._target()
        self._update_3d_height_map()
        if not prepare:
            return
        if target is None:
            self.view3d.set_toolpath([])
            if self.session_option('tools_gcode_fit_view'):
                canvas.fit_view()
            return
        # Freeze inputs before queuing work. Workers must never read widgets or mutate the stream job.
        source = self._job_text(target)
        units, decimals = target.units, target.coords_decimals
        arc_mode = self.app.options.get("tools_grbl_arc_mode", 'split')
        arc_segment = self.levelling._al_arc_segment(target)
        level = self.ui.autolevel_cb.get_value() is True
        inputs = self._level_inputs(None) if level else self._start_inputs(None)
        if inputs is None:
            self.view3d.set_toolpath([])
            return
        map_generation = self.levelling._al_generation
        limits = self._line_limits()
        view = self.view3d
        app = self.app

        def worker_task():
            result = {'generation': generation, 'target': target, 'source': source,
                      'map_generation': map_generation, 'view': view, 'levelled': level}
            try:
                if level:
                    # Interpolation state is per instance; preview and Start must not share it.
                    leveler = LevellingEngine(app, arc_segment=arc_segment)
                    prepared = SenderGen.prepare_levelled_job(
                        inputs, self._profile_compute, leveler.autolevell_gcode, self._tlo_line, limits)
                else:
                    prepared = SenderGen.prepare_job(inputs, self._profile_compute, limits)
                if prepared.profile is not None and prepared.profile.refused is not None:
                    raise ValueError(str(prepared.profile.refused))
                if prepared.error is not None:
                    raise ValueError(prepared.error or _("Could not prepare the levelled preview."))
                if prepared.profile is not None and has_reject(prepared.profile.result):
                    violation = next(v for v in prepared.profile.result.violations if v.severity == 'reject')
                    raise ValueError(_('Prepared output line %d: %s') % (violation.line, violation.message))
                job_lines, numbers = prepared.lines, prepared.numbers
                lines = SenderGen.preview_lines(job_lines, units, decimals)
                indexes, chords = None, ()
                if not level and arc_mode != 'split':
                    lines, _count, indexes, chords = SenderGen.split_arcs(
                        lines, units, arc_segment, decimals=decimals)
                segments = parse_toolpath(drawable(lines))
                if indexes is not None:
                    segments = [(indexes[i], a, b, rapid) for i, a, b, rapid in segments]
                result.update(prepared=SenderView3d.prepare_toolpath(segments, chords),
                              lines=job_lines, numbers=numbers, note=incomplete_note(lines, chords))
                result['warning'] = _(
                    'Offline preview: controller position, offsets and inherited modal state are not verified. '
                    'The machine profile uses its declared setup. Missing context can leave gaps in the path.')
                result['diagnostics'] = prepared.diagnostics
                if prepared.profile is not None:
                    for violation in prepared.profile.result.violations:
                        if violation.line:
                            note = _('Prepared output line %d: %s') % (violation.line, violation.message)
                        else:
                            note = _('Prepared output: %s') % violation.message
                        result['diagnostics'].append('[WARNING_NOTCL] %s' % note)
            except Exception as err:
                app.log.exception("ToolGcodeSender.on_show_3d() -> %s" % str(err))
                result['error'] = str(err)
            self.preview_ready_sig.emit(result)

        self.app.worker_task.emit({'fcn': worker_task, 'params': []})

    def _on_preview_ready(self, result):
        if self._kept_across_reset:
            return      # the view of the old project is gone: run() prepares a new preview
        if result.get('stream'):
            if (result['op'] is not self.grbl._grbl_op or result['generation'] != self._preview_generation or
                    result['view'] is not self.view3d or self._target() is not result['target']):
                return
            if 'error' in result:
                self.view3d.set_toolpath([])    # the old path is not the path of this job
                self.app.inform.emit('[ERROR_NOTCL] %s' % result['error'])
                return
            self.view3d.set_prepared_toolpath(result['prepared'])
            if result.get('note'):
                self.app.inform.emit('[WARNING_NOTCL] %s' % result['note'])
            if self._progress_latest is not None:
                self.view3d.set_accepted(self._running_progress(self._progress_latest)[0] - 1)
            return
        if (self.grbl._grbl_op is not None or result['generation'] != self._preview_generation or
                result['view'] is not self.view3d or
                self.view3d is None or self.view3d.canvas is not self.app.plotcanvas3d or
                result['map_generation'] != self.levelling._al_generation or self._target() is not result['target'] or
                self._job_text(result['target']) != result['source']):
            return
        if 'error' in result:
            self.view3d.set_toolpath([])
            self.app.inform.emit('[ERROR_NOTCL] %s' % result['error'])
            return
        self.view3d.set_prepared_toolpath(result['prepared'])
        if result.get('warning'):
            self.app.inform.emit('[WARNING_NOTCL] %s' % result['warning'])
        if result.get('note'):
            self.app.inform.emit('[WARNING_NOTCL] %s' % result['note'])
        for diagnostic in result.get('diagnostics', ()):
            self.app.inform.emit(diagnostic)
        if self.grbl._grbl_op is None and self._tool_pause is None and self._probe_start_op is None:
            self.job_lines = result['lines']
            self.job_line_numbers = result['numbers']
            self.job_target_name = result['target'].obj_options['name']
            self.job_map_generation = result['map_generation'] if result['levelled'] else None
            console = self._console()
            if console.edit_button.isChecked() is not True:
                console.set_program(self.job_lines)
        self._update_3d_height_map()
        if self.session_option('tools_gcode_fit_view'):
            self.on_fit_view()

    def on_fit_view_toggled(self, checked):
        self.set_session_option('tools_gcode_fit_view', bool(checked))

    def _show_check_mode(self, checked=None):
        # the header shows that Start only validates
        checked = self.ui.check_mode_cb.isChecked()
        self.ui.check_badge.setVisible(checked)
        self._apply_machine_state()

    def _on_single_block(self, checked):
        """The Single block checkbox: the gate applies from the next line; the header shows the mode."""
        if self._step_gate is None:
            self._step_gate = StepGate()
        self._step_gate.enabled = bool(checked)
        if not checked:
            self._step_waiting = False
        self.ui.step_button.setVisible(bool(checked))
        self.ui.step_badge.setVisible(bool(checked))
        self.op_changed_sig.emit()

    def _on_step_wait(self, index):
        """The stream waits for Next block (the stream thread): the GUI thread applies the rules."""
        self._step_waiting = True
        self.op_changed_sig.emit()

    def on_next_block(self):
        """Next block: let the waiting stream write 1 line."""
        if not self._action_ok('next_block'):
            return False
        self._step_waiting = False
        self._step_gate.release()
        self._apply_machine_state()
        return True

    def on_fit_view(self):
        if self.view3d is None or not self.view3d._segments:
            return
        canvas = self.view3d.canvas
        canvas.view.camera.set_view('iso')
        canvas.fit_view(points=self.view3d.path.pos, margin=0.1)

    def _display_lines(self, lines, target):
        """
        The lines for the 3D display. In the mode "send" for arcs, the stream holds the arcs: a copy is split
        for the display only, and each display line maps to its stream line.

        :param lines: the stream lines, made from `target` (the CNCJob read at the click)
        :return: (lines, stream_index, chord_lines). stream_index[i] is the stream line index of lines[i]
            (None: lines[i] is the stream line i). chord_lines: the stream line indexes of the arcs that
            could not be split: the display draws their chords in grey.
        """
        split_for_display = (self.ui.autolevel_cb.get_value() is not True and
                             self.app.options.get("tools_grbl_arc_mode", 'split') != 'split')
        return SenderGen.display_lines(
            lines, target.units, self.levelling._al_arc_segment(target),
            target.coords_decimals, split_for_display)

    def _update_3d_height_map(self):
        if self.view3d is None:
            return
        if not self.levelling.al_voronoi_geo_storage:
            self.view3d.probing_shapes.clear(update=True)
        if not self.ui.plot_height_map_cb.get_value():
            self.view3d.set_height_map(None)
            return
        dialog = self._simulation
        if dialog is not None:
            self.view3d.set_height_map(dialog.__dict__.get('height_map'))
            return
        if not self.levelling.al_heights_valid:
            self.view3d.set_height_map(None)
            return
        points = [(v['point'].x, v['point'].y, v['height']) for v in self.levelling.al_voronoi_geo_storage.values()]
        self.view3d.set_height_map(build_bilinear_grid(points, self.levelling._al_grid_tolerance()))

    def _on_stream_ended(self, how):
        """
        Slot of stream_ended_sig (GUI thread). Only 'finished' and 'check_passed' are a success.

        :param how: see _grbl_stream_run().
        """
        job = self._stream_job
        if isinstance(how, _StreamEnd) and job is not None and how.op is not job:
            # a newer job runs: its progress, its view and its tool change state stay
            log.info("ToolGCodeSender -> the end of an older job is dropped: %s" % how)
            return
        self._stream_ui_timer.stop()
        self._flush_stream_ui(drain=True)
        if (isinstance(how, _StreamEnd) and how == 'finished' and
                how.op.safety_generation == self.grbl._grbl_safety_generation):
            running = how.op.__dict__.get('final_spindle')
            how.op.spindle_finished = False
            if running is None:
                self._spindle_unknown = True
            else:
                self._on_spindle_state(running)
        self._unlock_execution_view()
        self.grbl._grbl_tool_change_pending = False
        self.sender_io.refresh()
        kept_pause = None   # a Resume that the worker refused: nothing was sent, the tool change pause stays
        if isinstance(how, _StreamEnd) and how == 'rejected':
            pause = how.op.__dict__.get('resume_pause')
            with self.grbl._grbl_op_lock:
                if (pause is not None and pause.seq == self.grbl._start_seq and
                        pause.generation == self.grbl._grbl_safety_generation and self.grbl.grbl_ser_port is not None):
                    kept_pause = pause
        if how not in ('finished', 'check_passed', 'tool_change') and kept_pause is None:
            self._invalidate_coordinates()
        self.grbl._grbl_tool_commands = []
        self.grbl._grbl_tool_command_busy = False
        result = (how.result if isinstance(how, _StreamEnd) else self._stream_result) or {}
        ran_done = how.op.__dict__.get('ran_done') if isinstance(how, _StreamEnd) else None
        if ran_done is not None and how not in ('finished', 'check_passed'):
            # a stopped E-Cut program: the `ok` count says that all lines ran, the running line says how far it came
            result = dict(result, done=ran_done)
            total = self._progress_latest[1] if self._progress_latest is not None else 0
            if total and not self._kept_across_reset:
                self.ui.progress_bar.setValue(int(100 * ran_done / total))
        dropped_pause = None    # a tool change pause dropped only because the Start sequence changed (object change)
        if how == 'tool_change':
            pause = result.get('tool_pause')
            with self.grbl._grbl_op_lock:
                retired = (pause is None or pause.get('seq') != self.grbl._start_seq or
                           pause.get('generation') != self.grbl._grbl_safety_generation or
                           self.grbl.grbl_ser_port is None)
                if (retired and pause is not None and pause.get('generation') == self.grbl._grbl_safety_generation and
                        self.grbl.grbl_ser_port is not None):
                    dropped_pause = pause
            if retired:
                # Stop, Reset, E-Stop or a disconnect retired the job before this completion ran
                how = 'rejected'
                self._invalidate_coordinates()
        if how == 'tool_change':
            self._tool_pause = SimpleNamespace(**pause)
        elif kept_pause is not None:
            self._tool_pause = kept_pause
        self._apply_machine_state()
        console = self.app.ui.grbl_console_dock.widget()
        if isinstance(console, GrblConsole):
            console.update_progress(result.get('done', 0), result.get('error_indices', []),
                                    acknowledged=result.get('acknowledged'))
        errors = result.get('errors', [])
        if errors and how in ('check_failed', 'check_exit_failed'):
            # the console queue drops old lines: the errors of a Check job come from the stream result
            summary = ['%s: %d' % (_("Check mode errors"), len(errors))]
            summary += ['%s %d: %s' % (_("Line"), number, code_text(reply, self.grbl._grbl_grblhal))
                        for number, reply in zip(errors, result.get('error_replies', []))]
            self._console().append('\n'.join(summary))
        recovery = (' ' + self.grbl._grbl_recovery_text()) if self.grbl._grbl_recovery is not None else ''
        if 'acknowledged' in result and how not in ('finished', 'tool_change', 'rejected'):
            done = result.get('done', 0)
            if done:
                recovery += ' ' + _(
                    "Program line %d is the last line that is certainly finished. This is an estimate: the tool can be "
                    "some lines farther. Check the workpiece before you start from a line.") % done
            else:
                recovery += ' ' + _(
                    "No program line is certainly finished. Check the workpiece before you start from a line.")
        last_text = result.get('last_text', '')
        if last_text.strip().upper() == 'ALARM:1' and \
                callable(getattr(self.grbl.grbl_ser_port, 'prepare_program', None)):
            # the E-Cut adapter uses it for each fault with no code of its own (a silent board, a soft limit)
            last_text = '%s - %s' % (last_text.strip(), _("The E-Cut controller stopped. The console shows the cause."))
        else:
            last_text = code_text(last_text, self.grbl._grbl_grblhal)
        reasons = {
            'alarm': _("The controller is in alarm."), 'error': _("GRBL stopped the job."),
            'timeout': _("The controller did not answer."), 'port_error': _("The serial port failed."),
            'unexpected_reset': _("The controller reset during the job.")}
        # a Sender kept across a project reset has no widgets: the messages still reach the status bar
        widgets = not self._kept_across_reset
        if how in reasons and widgets:
            # the feed hold stays: the banner stays until the recovery ends (_on_status_report)
            self.ui.status_strip.set_recovery(last_text or reasons[how])

        if how == 'finished':
            widgets and self.ui.progress_bar.setValue(100)
            self.app.inform.emit('[success] %s' % (_("Job done. Time elapsed: %s") % self._elapsed_text()))
        elif how == 'check_passed':
            widgets and self.ui.progress_bar.setValue(100)
            self.app.inform.emit('[success] %s' % _("Check mode: GRBL found no error."))
        elif how == 'check_passed_needs_home':
            widgets and self.ui.progress_bar.setValue(100)
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "Check mode: GRBL found no error. GRBL is in alarm after the reset. Press Home."))
        elif how == 'check_failed':
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (
                _("Check mode: GRBL found errors on the lines"), ', '.join(str(n) for n in errors[:20])))
        elif how == 'check_exit_failed':
            text = _("Could not leave check mode.") + recovery
            if errors:
                text += ' %s: %s' % (_("Errors on the lines"), ', '.join(str(n) for n in errors[:20]))
            self.app.inform.emit('[ERROR_NOTCL] %s' % text)
        elif how == 'tool_change':
            self.app.inform.emit('[WARNING_NOTCL] %s' % self._tool_pause_text())
        elif how == 'rejected':
            # the worker told why; nothing was sent
            if dropped_pause is not None:
                # the job stopped at the M6 line and nothing can resume it: tell the operator (no automatic resume)
                index, numbers = dropped_pause.get('index', 0), dropped_pause.get('numbers') or ()
                line = numbers[index] if index < len(numbers) else index + 1
                self.app.inform.emit('[WARNING_NOTCL] %s' % (_(
                    "The program or object changed during the tool change. The job cannot continue. "
                    "Change the tool, then start from line %d.") % line))
        elif how == 'stale':
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The Start request is old (the map, the object, an option or the machine state changed). "
                "Press Start again."))
        elif how == 'stale_needs_home':
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The Start request is old. GRBL is in alarm after it left check mode. "
                "Press Home, then Start again."))
        elif how == 'stopped':
            self.app.inform.emit('[WARNING_NOTCL] %s%s' % (_("The job was stopped."), recovery))
        elif how in ('error', 'alarm'):
            if how == 'alarm' and widgets:
                self.ui.status_strip.set_alarm(last_text or 'ALARM')
            if 'command' in result:
                self.app.inform.emit('[ERROR_NOTCL] %s %s: %s.%s' % (
                    _("GRBL stopped the job at the command"), result['command'], last_text or _("no reply"), recovery))
            elif 'line' in result:
                self.app.inform.emit('[ERROR_NOTCL] %s %d: %s.%s' % (
                    _("GRBL stopped the job at line"), result['line'], last_text or _("no reply"), recovery))
            else:
                # stopped before the first job line: never a message with no reason
                self.app.inform.emit('[ERROR_NOTCL] %s%s%s' % (
                    reasons[how], (' %s.' % last_text) if last_text else '', recovery))
        else:
            self.app.inform.emit('[ERROR_NOTCL] %s%s' % (_("The job did not finish."), recovery))

    def _sync_console_filter(self):
        """The plugin became active or inactive: the console of the dock (if one exists, none is made) turns its
        application event filter on or off."""
        try:
            console = self.app.ui.grbl_console_dock.widget()
        except (AttributeError, RuntimeError):
            return
        if isinstance(console, GrblConsole) and console.tool is self:
            console.sync_event_filter()

    def _console(self):
        """:return: the GrblConsole in the dock (made at the first call)."""
        dock = self.app.ui.grbl_console_dock
        console = dock.widget()
        if not isinstance(console, GrblConsole):
            console = GrblConsole(self)
            dock.setWidget(console)
        elif console.tool is not self:
            # a new project made a new plugin: the console of the dock must not keep the deleted one
            console.set_tool(self)
        dock.toggleViewAction().setVisible(True)
        if self._kept_across_reset:
            return console      # the old widgets are deleted: run() mounts the new ones
        # the Sender UI is rebuilt on reset; the dock keeps one set of jog controls
        ui = self.ui
        if ui is not None:
            if isinstance(ui.jog_page, QtWidgets.QWidget):
                console.set_jog_block(ui.jog_page)
            if isinstance(ui.camera_page, QtWidgets.QWidget):
                console.set_page('camera', _("Camera"), ui.camera_page)
            if isinstance(ui.overrides_page, QtWidgets.QWidget):
                console.set_page('overrides', _("Overrides"), ui.overrides_page)
        if console.page('io') is None:
            console.set_page('io', _("IO"), self.sender_io.new_page())
            self.sender_io.evaluate()
        macros = console.page('macros')
        if macros is None or macros.tool is not self:
            macros = SenderMacros.MacroPage(self)
            console.set_page('macros', _("Buttons"), macros)
            self.macro_page = macros
        if ui is not None and isinstance(ui.command_row, QtWidgets.QWidget):
            console.set_command_row(ui.command_row)
        if not self._console_dock_hooked:
            dock.visibilityChanged.connect(self._on_console_dock_visibility)
            console.page_changed.connect(self._on_console_page_changed)
            self._console_dock_hooked = True
        return console

    def _reload_console_program(self, target_obj):
        # A running stream keeps its own program and acknowledgement indexes.
        if self._simulation is not None and self._simulation.running:
            return
        if self.grbl._grbl_op is not None and self.grbl._grbl_op.name == 'stream':
            return
        edited = self._edited_program
        if edited is not None and (edited['target'] is not target_obj or
                                   edited['base'] != (target_obj.source_file or '')):
            self._edited_program = None
        text = self._job_text(target_obj) if self._is_supported_target(target_obj) else ''
        source = '' if target_obj is None else target_obj.source_file or ''
        self._view_source = (target_obj, source)
        console = self._console()
        lines = [line for _number, line in SenderGen.clean_lines_numbered(
            text, optional_stop=self.ui.optional_stop_cb.get_value() is True,
            block_delete=self.ui.block_delete_cb.get_value() is True)]
        if console.edit_button.isChecked():
            if console.edit_target is target_obj and console.edit_base == source:
                # an open edit of this G-code stays in the view
                console.keep_program_under_edit(lines)
                return
            console.discard_edit()
        console.set_program(lines)
        console.set_edited(self._edited_program is not None)

    def _on_object_source_changed(self, obj):
        """An object changed: if it is the object of the program view and its G-code is new, load it again."""
        shown = self._view_source
        if shown is None or obj is not shown[0] or (obj.source_file or '') == shown[1]:
            return
        self._job_preview_options_changed()

    def _job_text(self, target):
        """:return: the G-code of the target for Start: the text applied on the program page, or its source."""
        source = '' if target is None else target.source_file or ''
        edited = self._edited_program
        if edited is not None and edited['target'] is target and edited['base'] == source:
            return edited['text']
        return source

    def on_program_applied(self, text):
        target = self._target()
        if not self._is_supported_target(target) or self.action_allowed('edit') is not None:
            return
        source = target.source_file or ''
        console = self._console()
        if console.edit_target is not None and (console.edit_target is not target or console.edit_base != source):
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The G-code of the object changed during the edit. The edit is not applied."))
        else:
            self._edited_program = {'text': text, 'target': target, 'base': source}
        self._job_preview_options_changed()

    def on_program_reverted(self):
        self._edited_program = None
        self._job_preview_options_changed()

    def on_console_toggled(self, checked):
        self.set_session_option('tools_grbl_console_visible', bool(checked))
        if checked:
            self.show_console_if_wanted()
        else:
            self.hide_console()

    def show_console_if_wanted(self):
        if self.session_option('tools_grbl_console_visible'):
            console = self._console()
            console.show_page('program')
            self.app.ui.grbl_console_dock.show()
            self.app.ui.grbl_console_dock.raise_()
            console.program_view.setFocus()

    def hide_console(self):
        self._stop_continuous_jog()
        self._hiding_console = True
        try:
            self.app.ui.grbl_console_dock.hide()
        finally:
            self._hiding_console = False

    def on_plugin_cleanup(self):
        """
        The plugin closes: release the Plot 3D tab and hide the console. A connected machine keeps its connection
        and the web pendant; a running or paused job keeps also its height map, probe run and tool change.
        """
        job = self.job_active()
        op = self.grbl._grbl_op
        streamed = self._tool_pause is not None or (op is not None and op.name == 'stream')
        # a probe run that starts a job when it ends: the close cancels it, no motion starts without the panel
        keep_map = job and self._probe_start_op is None
        if not self._kept_across_reset and not self.machine_connected():
            self._pendant_stop()
        self._unlock_execution_view()
        self._invalidate_coordinates()
        self._invalidate_configuration()
        self._detach_overlay_controls()
        self._stop_continuous_jog()
        if not streamed:     # a tool measurement of its own is retired: it moves the machine
            self._toolchange_new_session('close')
        if self._simulation is not None:
            self._simulation.close()
        if self.ui is not None:
            try:
                self.ui.registration_widget.shutdown()
            except (AttributeError, RuntimeError):
                pass
        self._camera_stop_preview()
        # a connected machine and its job go on: only an explicit "Stop and disconnect" (apply_machine_decision()),
        # the plugin uninstall or the application quit stop it, never a panel hide without an answer of the user
        if not self.machine_connected():
            self.stop_machine()
        self._plugin_active = False
        self._sync_console_filter()
        self._preview_generation += 1
        if keep_map:
            self.levelling._release_manual_mouse_events()
        else:
            self._probe_start_op = None
            self.levelling._clear_probe_data()
        self.hide_console()
        view = self.view3d
        self.view3d = None
        if view is None or view.canvas is not self.app.plotcanvas3d:
            return
        view.clear()
        tabs = self.app.ui.plot_tab_area
        index = tabs.indexOf(self.app.area_3d_tab)
        if index >= 0:
            tabs.closeTab(index)

    def _cleanup_3d_if_inactive(self):
        if self._kept_across_reset:
            return      # the panel is closed by a new project only: the connection and the job go on
        ui = self.app.ui
        if ui.plugin_scroll_area.widget() is not self or ui.notebook.indexOf(ui.plugin_tab) < 0:
            self.on_plugin_cleanup()

    def event(self, event):
        if event.type() in (QtCore.QEvent.Type.Hide, QtCore.QEvent.Type.Close,
                            QtCore.QEvent.Type.ApplicationDeactivate, QtCore.QEvent.Type.WindowDeactivate):
            self._stop_continuous_jog()
        result = super().event(event)
        if event.type() in (QtCore.QEvent.Type.Hide, QtCore.QEvent.Type.ParentChange) and \
                self._plugin_active:
            # Wait for takeWidget()/removeTab() to finish; hiding a notebook page isn't a close.
            QtCore.QTimer.singleShot(0, self._cleanup_3d_if_inactive)
        return result
