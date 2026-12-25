
import math

from PyQt6 import QtWidgets

from appGUI.GUIElements import FCDoubleSpinner, FCSpinner, RadioSet, FCLabel, FCComboBox, GLay, FCFrame, FCCheckBox, FCEntry, \
    FCChoiceComboBox
from appGUI.preferences.OptionsGroupUI import OptionsGroupUI

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


def _host_problem(text):
    """:return: why the text is not a host name or IP address, or None."""
    from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
    text = str(text).strip()
    if not text:
        return None
    try:
        ToolGCodeSender._network_endpoint(text, 23)
    except ValueError as err:
        return str(err)
    return None


def _pendant_host_problem(text):
    """An empty pendant host would listen on every interface: refused."""
    if not str(text).strip():
        return _("The host is empty.")
    return _host_problem(text)


def _presets_problem(text):
    """:return: why the text is not 4 positive numbers separated by commas, or None."""
    parts = str(text).split(',')
    try:
        values = [float(part) for part in parts]
    except ValueError:
        values = []
    if len(parts) != 4 or len(values) != 4 or not all(math.isfinite(value) and value > 0 for value in values):
        return _("Enter 4 positive numbers separated by commas.")
    return None


class CheckedEntry(FCEntry):
    """
    A text entry that checks its text when the form is read (Apply). A bad text is marked red with the reason and
    the last good value is kept: it is the value that Apply stores.
    """

    def __init__(self, problem, parent=None):
        super().__init__(parent=parent)
        self._problem = problem
        self._good = ''
        self._plain_tip = ''
        self.textEdited.connect(self._clear_mark)

    def setToolTip(self, text):
        self._plain_tip = text
        super().setToolTip(text)

    def set_value(self, val, decimals=None):
        super().set_value(val, decimals)
        self._good = self.text()
        self._clear_mark()

    def _clear_mark(self, *args):
        self.setStyleSheet('')
        super().setToolTip(self._plain_tip)

    def get_value(self):
        text = super().get_value()
        reason = self._problem(text)
        if reason is None:
            self._good = text
            return text
        self.setStyleSheet('QLineEdit {border: 1px solid #c0392b;}')
        message = '%s %s' % (reason, _("The previous value is kept."))
        super().setToolTip(message)
        if self.isVisible():
            QtWidgets.QToolTip.showText(self.mapToGlobal(self.rect().bottomLeft()), message, self)
        return self._good


class BaudCombo(FCComboBox):
    """The baud rates; a custom rate set in the Sender panel is added so that it is shown, not replaced."""

    def set_value(self, val):
        if str(val).isdigit() and self.findText(str(val)) == -1:
            self.addItem(str(val))
        super().set_value(val)


class ToolsGrblSenderPrefGroupUI(OptionsGroupUI):
    def __init__(self, app, parent=None):
        super(ToolsGrblSenderPrefGroupUI, self).__init__(self, parent=parent)

        self.setTitle(str(_("GCode sender Plugin")))
        self.decimals = app.decimals
        self.options = app.options

        self.grbl_label = FCLabel('%s' % _("General"), bold=True)
        self.layout.addWidget(self.grbl_label)

        connection_frame = FCFrame()
        self.layout.addWidget(connection_frame)
        connection_grid = GLay(v_spacing=5, h_spacing=3)
        connection_frame.setLayout(connection_grid)
        self.controller_radio = FCChoiceComboBox([
            {'label': 'GRBL', 'value': 'grbl'},
            {'label': 'grblHAL', 'value': 'grblhal'},
            {'label': 'E-Cut', 'value': 'ecut'},
            {'label': _('Virtual GRBL'), 'value': 'virtual_grbl'},
            {'label': _('Virtual grblHAL'), 'value': 'virtual_grblhal'},
            {'label': _('Virtual E-Cut'), 'value': 'virtual_ecut'}])
        self.connection_radio = RadioSet([
            {'label': _('USB Serial'), 'value': 'serial'},
            {'label': _('Native USB'), 'value': 'native'},
            {'label': _('Network'), 'value': 'network'}])
        self.serial_port_entry = FCEntry()
        self.network_host_entry = CheckedEntry(_host_problem)
        self.network_host_entry.setToolTip(_("grblHAL raw TCP host/IP on a trusted LAN."))
        self.network_port_entry = FCSpinner()
        self.network_port_entry.set_range(1, 65535)
        self.controller_radio.set_value('grblhal')
        self.connection_radio.set_value('serial')
        self.network_port_entry.set_value(23)
        for row, (label, widget) in enumerate((
                (_("Controller"), self.controller_radio),
                (_("Serial port"), self.serial_port_entry))):
            connection_grid.addWidget(FCLabel('%s:' % label), row, 0)
            connection_grid.addWidget(widget, row, 1)
        self.keep_on_reset_cb = FCCheckBox(_("Keep the machine connection on a new project"))
        self.keep_on_reset_cb.setToolTip(
            _("A new project, a project open or Close All keep a connected machine and its job running.\n"
              "Off: ask what to do."))
        connection_grid.addWidget(self.keep_on_reset_cb, 2, 0, 1, 2)
        self.auto_reconnect_cb = FCCheckBox(_("Reconnect automatically"))
        self.auto_reconnect_cb.setToolTip(
            _("After a lost connection, try to connect again every 2 seconds.\n"
              "A job is never started or resumed."))
        connection_grid.addWidget(self.auto_reconnect_cb, 3, 0, 1, 2)

        # #############################################################################################################
        # Parameters Frame
        # #############################################################################################################
        par_frame = FCFrame()
        self.layout.addWidget(par_frame)

        par_grid = GLay(v_spacing=5, h_spacing=3)
        par_frame.setLayout(par_grid)

        # JOG Step
        self.jog_step_label = FCLabel('%s:' % _("Step"))
        self.jog_step_label.setToolTip(
            _("Each jog action will move the axes with this value.")
        )

        self.jog_step_entry = FCDoubleSpinner()
        self.jog_step_entry.set_precision(self.decimals)
        self.jog_step_entry.set_range(0, 910000.0000)

        par_grid.addWidget(self.jog_step_label, 0, 0)
        par_grid.addWidget(self.jog_step_entry, 0, 1)

        # Keyboard jog
        self.keyboard_jog_cb = FCCheckBox(_("Keyboard jog"))
        self.keyboard_jog_cb.setToolTip(_("The jog keys (see the Shortcuts) move the machine."))
        par_grid.addWidget(self.keyboard_jog_cb, 7, 0, 1, 2)

        # JOG step presets
        self.jog_presets_label = FCLabel('%s:' % _("Step presets"))
        self.jog_presets_label.setToolTip(
            _("Four jog steps in mm, separated by commas.\nThe buttons above the step of the jog block and the keys\n"
              "1 to 4 set them.")
        )
        self.jog_presets_entry = CheckedEntry(_presets_problem)
        par_grid.addWidget(self.jog_presets_label, 1, 0)
        par_grid.addWidget(self.jog_presets_entry, 1, 1)

        # JOG Feedrate
        self.jog_fr_label = FCLabel('%s:' % _("Feedrate"))
        self.jog_fr_label.setToolTip(
            _("Feedrate when jogging.")
        )

        self.jog_fr_entry = FCDoubleSpinner()
        self.jog_fr_entry.set_precision(self.decimals)
        self.jog_fr_entry.set_range(0, 910000.0000)

        par_grid.addWidget(self.jog_fr_label, 2, 0)
        par_grid.addWidget(self.jog_fr_entry, 2, 1)

        # JOG step presets of the rotary A axis
        self.jog_presets_a_label = FCLabel('%s:' % _("A step presets"))
        self.jog_presets_a_label.setToolTip(
            _("Four jog steps of the A axis in degrees, separated by commas.")
        )
        self.jog_presets_a_entry = CheckedEntry(_presets_problem)
        par_grid.addWidget(self.jog_presets_a_label, 3, 0)
        par_grid.addWidget(self.jog_presets_a_entry, 3, 1)

        # JOG Feedrate of the rotary A axis
        self.jog_fr_a_label = FCLabel('%s:' % _("A feedrate"))
        self.jog_fr_a_label.setToolTip(
            _("Feedrate when jogging the A axis, in degrees per minute.")
        )
        self.jog_fr_a_entry = FCDoubleSpinner()
        self.jog_fr_a_entry.set_precision(self.decimals)
        self.jog_fr_a_entry.set_range(0, 910000.0000)
        par_grid.addWidget(self.jog_fr_a_label, 5, 0)
        par_grid.addWidget(self.jog_fr_a_entry, 5, 1)

        # JOG Travel Z
        self.jog_travelz_label = FCLabel('%s:' % _("Travel Z"))
        self.jog_travelz_label.setToolTip(
            _("Safe height (Z) distance when jogging to origin.")
        )

        self.jog_travelz_entry = FCDoubleSpinner()
        self.jog_travelz_entry.set_precision(self.decimals)
        # 0 would move to the origin at the height of the work zero
        self.jog_travelz_entry.set_range(10 ** -self.decimals, 910000.0000)

        par_grid.addWidget(self.jog_travelz_label, 4, 0)
        par_grid.addWidget(self.jog_travelz_entry, 4, 1)

        # Baud rate
        self.baudrate_label = FCLabel('%s:' % _("Baud rate"))
        self.baudrate_label.setToolTip(
            _("The baud rate that is selected for the serial connection.")
        )

        self.baudrate_combo = BaudCombo()
        self.baudrate_combo.addItems(
            ['9600', '19200', '38400', '57600', '115200', '230400', '460800', '500000', '576000', '921600', '1000000',
             '1152000', '1500000', '2000000'])

        # Arc mode
        self.arc_mode_label = FCLabel('%s:' % _("Arcs"))
        self.arc_mode_label.setToolTip(
            _("Split: the sender splits G2/G3 arcs into G1 lines.\n"
              "Send: the sender sends G2/G3 to GRBL.\n"
              "With autolevelling on, arcs are always split.")
        )

        self.arc_mode_radio = RadioSet(
            [
                {'label': _('Split'), 'value': 'split'},
                {'label': _('Send'), 'value': 'send'}
            ])
        self.arc_mode_radio.setToolTip(self.arc_mode_label.toolTip())

        par_grid.addWidget(self.arc_mode_label, 8, 0)
        par_grid.addWidget(self.arc_mode_radio, 8, 1)

        # Arc segment
        self.arc_segment_label = FCLabel('%s:' % _("Arc segment"))
        self.arc_segment_label.setToolTip(
            _("The length of the G1 lines that replace an arc.")
        )

        self.arc_segment_entry = FCDoubleSpinner()
        self.arc_segment_entry.set_precision(self.decimals)
        self.arc_segment_entry.set_range(0.001, 100.0000)

        par_grid.addWidget(self.arc_segment_label, 10, 0)
        par_grid.addWidget(self.arc_segment_entry, 10, 1)

        # Segment length
        self.seg_len_label = FCLabel('%s:' % _("Segment length"))
        self.seg_len_label.setToolTip(
            _("Longest G1 line when the G-code is not segmented.\n"
              "Used only with autolevelling.")
        )

        self.seg_len_entry = FCDoubleSpinner()
        self.seg_len_entry.set_precision(self.decimals)
        self.seg_len_entry.set_range(0.001, 1000.0000)
        self.seg_len_entry.setToolTip(self.seg_len_label.toolTip())

        par_grid.addWidget(self.seg_len_label, 12, 0)
        par_grid.addWidget(self.seg_len_entry, 12, 1)

        # Status interval
        self.status_ms_label = FCLabel('%s:' % _("Status interval (ms)"))
        self.status_ms_label.setToolTip(
            _("How often the sender asks GRBL for a status report.")
        )

        self.status_ms_entry = FCSpinner()
        self.status_ms_entry.set_range(50, 2000)

        par_grid.addWidget(self.status_ms_label, 14, 0)
        par_grid.addWidget(self.status_ms_entry, 14, 1)

        # Spindle dwell
        self.spindle_dwell_label = FCLabel('%s:' % _("Spindle dwell (s)"))
        self.spindle_dwell_label.setToolTip(
            _("Wait after the spindle start of a restart from a line, so it can reach its speed.\n"
              "0 = no wait.")
        )

        self.spindle_dwell_entry = FCDoubleSpinner()
        self.spindle_dwell_entry.set_precision(self.decimals)
        self.spindle_dwell_entry.set_range(0.0, 60.0)
        self.spindle_dwell_entry.setToolTip(self.spindle_dwell_label.toolTip())

        par_grid.addWidget(self.spindle_dwell_label, 15, 0)
        par_grid.addWidget(self.spindle_dwell_entry, 15, 1)

        # Tool-change touchplate
        self.toolchange_plate_label = FCLabel('%s:' % _("Tool-change touchplate"))
        self.toolchange_plate_label.setToolTip(
            _("Disabled: disable calibrated tool-change measurement.\n"
              "Fixed: use a fixed touchplate calibrated against the reference tool.\n"
              "Removable: use a touchplate placed on the PCB, accounting for its thickness.")
        )

        self.toolchange_plate_radio = RadioSet(
            [
                {'label': _('Disabled'), 'value': 'disabled'},
                {'label': _('Fixed'), 'value': 'fixed'},
                {'label': _('Removable'), 'value': 'removable'}
            ])
        self.toolchange_plate_radio.setToolTip(self.toolchange_plate_label.toolTip())

        par_grid.addWidget(self.toolchange_plate_label, 16, 0)
        par_grid.addWidget(self.toolchange_plate_radio, 16, 1)

        # M6 on a controller without a tool change
        self.m6_policy_label = FCLabel('%s:' % _("M6 on GRBL"))
        self.m6_policy_label.setToolTip(
            _("What the sender does with an M6 when the controller has no tool change.\n"
              "Send: write the M6 line.\n"
              "Skip: remove the M6 word.\n"
              "Pause: stop the job at the M6; press Resume after the tool change.")
        )
        self.m6_policy_radio = RadioSet(
            [
                {'label': _('Send'), 'value': 'send'},
                {'label': _('Skip'), 'value': 'skip'},
                {'label': _('Pause'), 'value': 'pause'}
            ])
        self.m6_policy_radio.setToolTip(self.m6_policy_label.toolTip())

        # Calibrated manual tool change
        self.toolchange_distance_label = FCLabel('%s:' % _("Probe distance"))
        self.toolchange_distance_label.setToolTip(
            _("Longest downward probe travel from the start position. Must be positive.")
        )
        self.toolchange_distance_entry = FCDoubleSpinner()
        self.toolchange_distance_entry.set_precision(self.decimals)
        self.toolchange_distance_entry.set_range(0.0001, 910000.0)

        self.toolchange_clearance_label = FCLabel('%s:' % _("Retract clearance"))
        self.toolchange_clearance_label.setToolTip(
            _("Distance above the contact to retract to after a successful probe. Must be positive.")
        )
        self.toolchange_clearance_entry = FCDoubleSpinner()
        self.toolchange_clearance_entry.set_precision(self.decimals)
        self.toolchange_clearance_entry.set_range(0.0001, 910000.0)

        self.toolchange_feed_label = FCLabel('%s:' % _("Probe feedrate"))
        self.toolchange_feed_label.setToolTip(
            _("Feedrate of the probe move. Must be positive.")
        )
        self.toolchange_feed_entry = FCDoubleSpinner()
        self.toolchange_feed_entry.set_precision(self.decimals)
        self.toolchange_feed_entry.set_range(0.0001, 910000.0)

        self.toolchange_xy_label = FCLabel('%s:' % _("Plate position tolerance"))
        self.toolchange_xy_label.setToolTip(
            _("Largest XY distance between the fixed reference contact and a later measurement. Must be positive.")
        )
        self.toolchange_xy_entry = FCDoubleSpinner()
        self.toolchange_xy_entry.set_precision(self.decimals)
        self.toolchange_xy_entry.set_range(0.0001, 910000.0)

        self.toolchange_thickness_label = FCLabel('%s:' % _("Removable plate thickness"))
        self.toolchange_thickness_label.setToolTip(
            _("Thickness of the removable plate placed on the PCB. Must be positive.")
        )
        self.toolchange_thickness_entry = FCDoubleSpinner()
        self.toolchange_thickness_entry.set_precision(self.decimals)
        self.toolchange_thickness_entry.set_range(0.0001, 910000.0)

        par_grid.addWidget(self.toolchange_distance_label, 18, 0)
        par_grid.addWidget(self.toolchange_distance_entry, 18, 1)
        par_grid.addWidget(self.toolchange_clearance_label, 20, 0)
        par_grid.addWidget(self.toolchange_clearance_entry, 20, 1)
        par_grid.addWidget(self.toolchange_feed_label, 22, 0)
        par_grid.addWidget(self.toolchange_feed_entry, 22, 1)
        par_grid.addWidget(self.toolchange_xy_label, 24, 0)
        par_grid.addWidget(self.toolchange_xy_entry, 24, 1)
        par_grid.addWidget(self.toolchange_thickness_label, 26, 0)
        par_grid.addWidget(self.toolchange_thickness_entry, 26, 1)

        # Spindle RPM
        spindle_rpm_label = FCLabel('%s:' % _("Spindle RPM"))
        self.spindle_rpm_entry = FCSpinner()
        self.spindle_rpm_entry.set_range(0, 100000)
        self.spindle_rpm_entry.set_step(500)
        par_grid.addWidget(spindle_rpm_label, 28, 0)
        par_grid.addWidget(self.spindle_rpm_entry, 28, 1)

        self.console_visible_cb = FCCheckBox(_("Show the Machine panel"))
        self.console_visible_cb.setToolTip(
            _("Machine panel: show the panel of the machine at the right: state, job buttons, jog, program and "
              "console."))
        par_grid.addWidget(self.console_visible_cb, 29, 0, 1, 2)
        self.fit_view_cb = FCCheckBox(_("Fit View"))
        self.fit_view_cb.setToolTip(_("Fit the GCode bounds in isometric view after loading the source object."))
        par_grid.addWidget(self.fit_view_cb, 30, 0, 1, 2)

        # These preference fields stay metric when the application's display units change.
        stored_units = 'MM'
        for label in (self.jog_step_label, self.jog_travelz_label, self.arc_segment_label, self.seg_len_label,
                      self.toolchange_distance_label, self.toolchange_clearance_label,
                      self.toolchange_xy_label, self.toolchange_thickness_label):
            label.setText('%s (%s):' % (label.text().rstrip(':'), stored_units))
        for label in (self.jog_fr_label, self.toolchange_feed_label):
            label.setText('%s (%s/min):' % (label.text().rstrip(':'), stored_units))
        self.toolchange_plate_radio.activated_custom.connect(self._on_toolchange_mode)
        self._on_toolchange_mode(self.options.get('tools_grbl_toolchange_plate', 'disabled'))

        # Web pendant (the token is on the Connect tab of the plugin)
        self.pendant_label = FCLabel('%s' % _("Web pendant"), bold=True)
        self.layout.addWidget(self.pendant_label)
        pendant_frame = FCFrame()
        self.layout.addWidget(pendant_frame)
        pendant_grid = GLay(v_spacing=5, h_spacing=3)
        pendant_frame.setLayout(pendant_grid)
        self.pendant_host_entry = CheckedEntry(_pendant_host_problem)
        self.pendant_host_entry.setToolTip(
            _("The address that the pendant listens on. 127.0.0.1: only this computer.\n"
              "0.0.0.0: every computer of the network (the token is always needed).\n"
              "Plain HTTP: traffic and token are not encrypted. Use a trusted network only, never the internet."))
        self.pendant_port_entry = FCSpinner()
        self.pendant_port_entry.set_range(1024, 65535)
        self.pendant_enabled_cb = FCCheckBox(_("Enable"))
        self.pendant_enabled_cb.setToolTip(_("Start the web pendant with the Sender."))
        pendant_grid.addWidget(self.pendant_enabled_cb, 0, 0, 1, 2)
        pendant_grid.addWidget(FCLabel('%s:' % _("Host")), 1, 0)
        pendant_grid.addWidget(self.pendant_host_entry, 1, 1)
        pendant_grid.addWidget(FCLabel('%s:' % _("Port")), 2, 0)
        pendant_grid.addWidget(self.pendant_port_entry, 2, 1)
        self.pendant_motion_cb = FCCheckBox(_("Allow jog, zero and home"))
        self.pendant_motion_cb.setToolTip(
            _("The pendant can jog by a step, set a zero and home the machine.\n"
              "Off: the pendant shows the state and gives Hold, Resume, Stop, E-Stop and the feed override.\n"
              "This is NOT read-only: Resume can restart machine motion."))
        pendant_grid.addWidget(self.pendant_motion_cb, 3, 0, 1, 2)
        self.pendant_monitor_cb = FCCheckBox(_("Monitor only (block all pendant commands)"))
        self.pendant_monitor_cb.toggled.connect(self.pendant_motion_cb.setDisabled)
        pendant_grid.addWidget(self.pendant_monitor_cb, 4, 0, 1, 2)

        # GRBL
        grbl_grid = self._add_section("GRBL")
        grbl_grid.addWidget(self.baudrate_label, 0, 0)
        grbl_grid.addWidget(self.baudrate_combo, 0, 1)
        grbl_grid.addWidget(self.m6_policy_label, 1, 0)
        grbl_grid.addWidget(self.m6_policy_radio, 1, 1)

        # grblHAL
        hal_grid = self._add_section("grblHAL")
        for row, (label, widget) in enumerate((
                (_("grblHAL transport"), self.connection_radio),
                (_("Network host/IP"), self.network_host_entry),
                (_("Network port"), self.network_port_entry))):
            hal_grid.addWidget(FCLabel('%s:' % label), row, 0)
            hal_grid.addWidget(widget, row, 1)

        # E-Cut
        ecut_grid = self._add_section("E-Cut")
        ecut_grid.addWidget(FCLabel('%s' % _("Planner"), bold=True), 0, 0, 1, 2)

        profile_label = FCLabel('%s:' % _("Acceleration profile"))
        profile_label.setToolTip(
            _("Trapezoid: constant acceleration. S-curve: the acceleration starts and ends at zero on each speed "
              "change, for less vibration. A ramp takes up to 1.9 times longer; the acceleration of the axes can "
              "then be set higher."))
        self.ecut_accel_profile_combo = FCChoiceComboBox([
            {'label': _('Trapezoid'), 'value': 'trapezoid'},
            {'label': _('S-curve'), 'value': 'scurve'}])
        self.ecut_accel_profile_combo.setToolTip(profile_label.toolTip())
        ecut_grid.addWidget(profile_label, 1, 0)
        ecut_grid.addWidget(self.ecut_accel_profile_combo, 1, 1)

        def percent_or_time(row, text, tooltip, minimum, maximum):
            label = FCLabel('%s:' % text)
            label.setToolTip(tooltip)
            entry = FCDoubleSpinner()
            entry.set_precision(1)
            entry.set_range(minimum, maximum)
            entry.setToolTip(tooltip)
            ecut_grid.addWidget(label, row, 0)
            ecut_grid.addWidget(entry, row, 1)
            return label, entry

        self.ecut_scurve_strength_label, self.ecut_scurve_strength_entry = percent_or_time(
            2, _("S-curve strength (%)"),
            _("100 % = full S-curve. A lower value gives shorter ramps with a small step in force. Used only with "
              "the S-curve profile."), 0.0, 100.0)
        _label, self.ecut_rapid_accel_entry = percent_or_time(
            3, _("Rapid acceleration (%)"),
            _("Part of the axis acceleration that rapid moves (G0) use. A lower value gives softer rapids; cutting "
              "moves do not change."), 1.0, 100.0)
        _label, self.ecut_rapid_settle_entry = percent_or_time(
            4, _("Settle time after a rapid (ms)"),
            _("Pause after a rapid that ends in a full stop, before the next feed move, so that the machine stops "
              "to shake before the tool enters the material. 0 = no pause."), 0.0, 2000.0)

        self.ecut_accel_profile_combo.currentIndexChanged.connect(self._on_accel_profile)
        self._on_accel_profile()

        # Machine values of the E-Cut: 1 field for 1 option, with the settings pages of the plugin dialog
        from appPlugins.ToolGcodeSender.SenderMotion import EcutMachineField
        self.ecut_machine_field = EcutMachineField()
        self.layout.addWidget(self.ecut_machine_field)

        # Edge probe. The fields show mm; the Preferences manager converts values that were stored in inches.
        edge_grid = self._add_section(_("Edge probe"))

        def edge_length(row, text, tooltip, maximum):
            label = FCLabel('%s:' % text)
            label.setToolTip(tooltip)
            entry = FCDoubleSpinner()
            entry.set_precision(self.decimals)
            entry.set_range(0.0001, maximum)
            entry.setToolTip(tooltip)
            edge_grid.addWidget(label, row, 0)
            edge_grid.addWidget(entry, row, 1)
            return entry

        self.edge_distance_entry = edge_length(
            0, '%s (MM)' % _("Probe distance"), _("The maximum travel of a directional probe."), 10000.0)
        self.edge_feed_entry = edge_length(
            1, '%s (MM/min)' % _("Probe feedrate"), _("The feedrate of the probe move."), 910000.0)
        self.edge_pulloff_entry = edge_length(
            2, '%s (MM)' % _("Pull-off"), _("The distance to move away from a contact."), 10000.0)
        self.edge_travelz_entry = edge_length(
            3, '%s (MM)' % _("Probe Z travel"), _("The safe Z used while moving between centre contacts."), 10000.0)

        # Camera. No camera access here: the device is a text entry and Qt Multimedia is not loaded (issue #82).
        camera_grid = self._add_section(_("Camera"))
        camera_label = FCLabel('%s:' % _("Camera"))
        self.camera_device_entry = FCEntry()
        self.camera_device_entry.setToolTip(
            _("The device id of the camera that shows the work area. Empty: no camera is selected."))
        camera_grid.addWidget(camera_label, 0, 0)
        camera_grid.addWidget(self.camera_device_entry, 0, 1)

        self.camera_rotation_combo = FCChoiceComboBox(
            [{'label': '%d\u00b0' % angle, 'value': angle} for angle in (0, 90, 180, 270)])
        self.camera_rotation_combo.setToolTip(_("Rotate the preview. A change needs revalidation."))
        camera_grid.addWidget(FCLabel('%s:' % _("Orientation")), 1, 0)
        camera_grid.addWidget(self.camera_rotation_combo, 1, 1)

        self.camera_mirror_cb = FCCheckBox(_("Mirror"))
        self.camera_mirror_cb.setToolTip(_("Mirror the preview horizontally. A change needs revalidation."))
        camera_grid.addWidget(self.camera_mirror_cb, 2, 0, 1, 2)

        def tolerance(row, text, tooltip):
            label = FCLabel(text % 'MM')
            label.setToolTip(tooltip)
            entry = FCDoubleSpinner()
            entry.set_precision(max(self.decimals, 4))
            entry.set_range(0.0001, 100.0)
            entry.setToolTip(tooltip)
            camera_grid.addWidget(label, row, 0)
            camera_grid.addWidget(entry, row, 1)
            return entry

        self.camera_verify_tolerance_entry = tolerance(
            3, _("Repeatability tolerance (%s):"),
            _("The largest allowed mismatch of the marked point during verification."))
        self.camera_view_tolerance_entry = tolerance(
            4, _("Viewing Z tolerance (%s):"), _("The largest allowed change of the camera viewing height."))
        self.camera_alignment_tolerance_entry = tolerance(
            5, _("Residual warning limit (%s):"),
            _("A residual above this limit is reported as a warning; it does not block the preview or Apply."))

        self.layout.addStretch(1)

    def _add_section(self, title):
        """:return: the grid of a new frame below the bold heading."""
        self.layout.addWidget(FCLabel(title, bold=True))
        frame = FCFrame()
        self.layout.addWidget(frame)
        grid = GLay(v_spacing=5, h_spacing=3)
        frame.setLayout(grid)
        return grid

    def _on_accel_profile(self, *args):
        enabled = self.ecut_accel_profile_combo.get_value() == 'scurve'
        self.ecut_scurve_strength_label.setEnabled(enabled)
        self.ecut_scurve_strength_entry.setEnabled(enabled)

    def _on_toolchange_mode(self, mode=None, *args):
        mode = str(mode or self.toolchange_plate_radio.get_value() or 'disabled')
        active = mode in ('fixed', 'removable')
        for widget in (self.toolchange_distance_label, self.toolchange_distance_entry,
                       self.toolchange_clearance_label, self.toolchange_clearance_entry,
                       self.toolchange_feed_label, self.toolchange_feed_entry):
            widget.setVisible(active)
        for widget in (self.toolchange_xy_label, self.toolchange_xy_entry):
            widget.setVisible(mode == 'fixed')
        for widget in (self.toolchange_thickness_label, self.toolchange_thickness_entry):
            widget.setVisible(mode == 'removable')
