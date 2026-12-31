# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     10/16/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################

from PyQt6 import QtWidgets, QtCore, QtGui
from PyQt6.QtCore import Qt

from appGUI.GUIElements import (
    FCLabel, FCButton, FCFrame, GLay, FCComboBox, FCCheckBox, FCJog, FCDoubleSpinner, FCSpinner,
    RadioSet, FCDetachableTab, FCZeroAxes, FCSliderWithDoubleSpinner, FCEntry,
    VerticalScrollArea)
from appCommon.machine_profile.facts import active_profile_of
from appPlugins.Common.levelling_ui import build_probe_points_ui
from appPlugins.ToolGcodeSender.SenderDock import _TabStrip
from appPlugins.ToolGcodeSender.SenderCameraUI import SenderCameraUI, CameraView, CurrentPageTabWidget
from appPlugins.ToolGcodeSender.SenderRegistrationUI import SenderRegistrationUI
from appPlugins.ToolGcodeSender.SenderToolChangeUI import SenderToolChangeUI
from appPlugins.ToolGcodeSender.SenderStatusUI import (
    SenderStatusStrip, HUD_BUTTON_STYLE, _HudCard, set_overlay_theme, overlay_panel_css)

import gettext
import appTranslation as fcTranslate
import builtins
from appPlugins.Common.icon_fallback import icon_or_legacy

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


class _SpindleSpinner(FCSpinner):
    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        hint.setHeight(0)
        return hint

    def paintEvent(self, event):
        super().paintEvent(event)
        option = QtWidgets.QStyleOptionSpinBox()
        self.initStyleOption(option)
        painter = QtGui.QPainter(self)
        painter.setPen(QtGui.QPen(QtGui.QColor('white'), 1))
        for control in (QtWidgets.QStyle.SubControl.SC_SpinBoxUp, QtWidgets.QStyle.SubControl.SC_SpinBoxDown):
            rect = self.style().subControlRect(QtWidgets.QStyle.ComplexControl.CC_SpinBox, option, control, self)
            center = rect.center()
            painter.drawLine(center.x() - 3, center.y(), center.x() + 3, center.y())
            if control == QtWidgets.QStyle.SubControl.SC_SpinBoxUp:
                painter.drawLine(center.x(), center.y() - 2, center.x(), center.y() + 2)


def _label_above(grid, label, field):
    """Move a label | field row of a grid to 2 full-width rows: the label above its field."""
    row = grid.getItemPosition(grid.indexOf(label))[0]
    grid.removeWidget(label)
    grid.removeWidget(field)
    grid.addWidget(label, row, 0, 1, 2)
    grid.addWidget(field, row + 1, 0, 1, 2)


def _flat_scroll_area(area):
    """A scroll area without frame and own background: the page looks like the Job tab (the panel background)."""
    area.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
    area.setStyleSheet('QScrollArea {background: transparent; border: none;}')
    area.viewport().setAutoFillBackground(False)
    area.widget().setAutoFillBackground(False)


class _PanelToggle(QtWidgets.QToolButton):
    """A checkable icon button with the set_value/get_value API of the check boxes it replaces."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        # the theme fills a checked tool button with the accent colour and hides the icon: mark the state with
        # a border of the accent colour on the unfilled button
        self.setStyleSheet('QToolButton:checked {background: transparent; border: 2px solid palette(highlight); '
                           'border-radius: 3px;}')

    def set_value(self, value):
        self.setChecked(bool(value))

    def get_value(self):
        return self.isChecked()


class GcodeSenderUI:
    pluginName = _("GCode sender")
    controller_combo = None     # the camera widget is made first and asks _hardware_allowed()

    def update_connection_controls(self, locked=False):
        controller = self.controller_combo.currentData()
        connection = self.connection_combo.currentData()
        grblhal = controller == 'grblhal'
        serial = controller == 'grbl' or (grblhal and connection == 'serial')
        com = controller == 'grbl' or (grblhal and connection in ('serial', 'native'))
        network = grblhal and connection == 'network'
        for visible, widgets in (
                (grblhal, (self.connection_label, self.connection_combo)),
                (com, (self.com_list_label, self.com_list_combo, self.com_search_button)),
                (serial, (self.baudrates_list_label, self.baudrates_list_combo)),
                # the baud list menu is an Advanced control
                (serial and self.level.isChecked(), (self.baud_menu_button,)),
                (network, (self.network_host_label, self.network_host_entry,
                           self.network_port_label, self.network_port_entry)),
                (controller == 'ecut', (self.ecut_usb_label,))):
            for widget in widgets:
                widget.setVisible(visible)
        for widget in (self.controller_combo, self.connection_combo, self.com_list_combo,
                       self.com_search_button, self.baudrates_list_combo, self.baud_menu_button,
                       self.network_host_entry, self.network_port_entry):
            widget.setEnabled(not locked)
        self.com_connect_button.setEnabled(True)
        if not self._hardware_allowed():
            self.camera_widget.stop_preview()
        from .Sender import sender_enabled
        reason = ('' if self._hardware_allowed() else
                  _("The camera is in development. It needs FLATCAM_SENDER_DEV=1.") if not sender_enabled() else
                  _("The camera works only with a physical controller (GRBL, grblHAL or E-Cut)."))
        # the device and preview row sits in the camera page, outside camera_widget
        for widget in (self.camera_widget, self.camera_widget.preview_controls):
            widget.setEnabled(not reason)
            widget.setToolTip(reason)
        # the pendant controls a real machine: Sender.py enables the box only for a physical controller
        self.pendant_cb.setToolTip(self._pendant_tip if self._hardware_allowed() else '%s\n\n%s' % (
            self._pendant_tip, _("The pendant needs a physical controller. Physical connections are disabled in "
                                 "this build.") if not sender_enabled() else
            _("The pendant needs a physical controller. Select GRBL, grblHAL or E-Cut.")))

    def set_connected_tabs(self, connected, color):
        """The tabs that need a connection are enabled with it; the Job tab text shows the connection state."""
        for tab in (self.probing_tab, self.toolchange_tab, self.config_tab):
            self.al_toolbar.tabBar.setTabEnabled(self.al_toolbar.indexOf(tab), connected)
        job_index = self.al_toolbar.indexOf(self.job_tab)
        self.al_toolbar.tabBar.setTabTextColor(job_index, QtGui.QColor(color))
        self.al_tab_strip.sync()
        self.al_tab_strip._buttons[job_index].setStyleSheet('QToolButton {color: %s;}' % color)

    def set_advanced(self, advanced):
        """Beginner hides the web pendant, Optional stop, Block delete, the baud list menu and the Configuration tab."""
        for widget in (self.pendant_section, self.optional_stop_cb, self.block_delete_cb):
            widget.setVisible(advanced)
        self.al_toolbar.setTabVisible(self.al_toolbar.indexOf(self.config_tab), advanced)
        self.al_tab_strip.sync()

    def _hardware_allowed(self):
        from .Sender import sender_enabled
        combo = self.controller_combo
        if combo is not None:
            controller = combo.currentData()
        else:   # the value of the session, as ToolGCodeSender.session_option()
            controller = self.app.__dict__.get('sender_session', {}).get(
                'tools_grbl_controller', self.app.options.get('tools_grbl_controller'))
        return sender_enabled() and controller in ('grbl', 'grblhal', 'ecut')

    def __init__(self, layout, app):
        self.app = app
        self.decimals = self.app.decimals
        self.layout = layout

        self.tools_frame = QtWidgets.QFrame()
        self.tools_frame.setContentsMargins(0, 0, 0, 0)
        self.layout.addWidget(self.tools_frame)
        self.tools_box = QtWidgets.QVBoxLayout()
        self.tools_box.setContentsMargins(0, 0, 0, 0)
        self.tools_frame.setLayout(self.tools_box)

        self.title_box = QtWidgets.QHBoxLayout()
        self.tools_box.addLayout(self.title_box)

        # ## Title
        title_label = FCLabel("%s" % self.pluginName, size=16, bold=True)
        title_label.setToolTip(
            _("Send G-code to a controller (GRBL, grblHAL or E-Cut).")
        )

        title_label.setWordWrap(True)
        self.title_box.addWidget(title_label)
        self.title_box.addStretch()

        # App Level label
        self.level = QtWidgets.QToolButton()
        self.level.setToolTip(
            _(
                "Beginner Mode - many parameters are hidden.\n"
                "Advanced Mode - full control.\n"
                "Permanent change is done in 'Preferences' menu."
            )
        )
        self.level.setCheckable(True)
        self.title_box.addWidget(self.level)

        # Machine Profiles: shown only while a profile is active
        self.machine_profile_label = FCLabel(_("Machine profile: not checked"))
        self.machine_profile_label.setWordWrap(True)
        self.machine_profile_label.setVisible(active_profile_of(self.app) is not None)
        self.tools_box.addWidget(self.machine_profile_label)

        # an icon button in the title row (the text would widen the row): the Machine panel switch
        self.console_cb = _PanelToggle()
        self.console_cb.setIcon(icon_or_legacy(self.app, 'panel', 16, '/panel16.png'))
        self.console_cb.setAccessibleName(_("Machine panel"))
        self.console_cb.setToolTip(
            _("Machine panel: show the panel of the machine at the right: state, jog, program and console."))
        self.title_box.addWidget(self.console_cb)

        self.fit_view_cb = FCCheckBox(_("Fit View"))
        self.fit_view_cb.setToolTip(_("Fit the GCode bounds in isometric view after loading the source object."))


        # #############################################################################################################
        # ################################ The CNCJob object to send ###################################################
        # #############################################################################################################
        self.object_combo = FCComboBox()
        self.object_combo.setModel(self.app.collection)
        self.object_combo.setRootModelIndex(self.app.collection.index(3, 0, QtCore.QModelIndex()))
        self.object_combo.is_last = True
        self.object_combo.setToolTip(_("The CNCJob object to send to the controller."))

        self.al_toolbar = FCDetachableTab(protect=True)
        self.al_toolbar.setTabsClosable(False)
        self.al_toolbar.useOldIndex(True)
        self.al_toolbar.set_detachable(val=False)
        # the tab buttons wrap into rows (the strip of the machine panel): the tab bar never sets the panel width
        self.al_toolbar.tabBar.hide()
        self.al_tab_strip = _TabStrip(self.al_toolbar)
        self.tools_box.addWidget(self.al_tab_strip)
        # the tab pages take all the free height down to the Reset Tool button
        self.tools_box.addWidget(self.al_toolbar, 1)

        # JOB TAB: the source object and the job controls (usable before the connection), then the connection
        # and the web pendant; its text colour shows the connection state
        self.job_tab = QtWidgets.QWidget()
        self.job_tab.setObjectName("job_tab")
        self.job_tab_layout = QtWidgets.QVBoxLayout(self.job_tab)
        self.job_tab_layout.setContentsMargins(2, 2, 2, 2)
        self.al_toolbar.addTab(self.job_tab, _("Job"))

        # PROBING TAB: edge probe, height map and probe points; needs a connection
        self.probing_tab = QtWidgets.QWidget()
        self.probing_tab.setObjectName("probing_tab")
        self.probing_tab_layout = QtWidgets.QVBoxLayout(self.probing_tab)
        self.probing_tab_layout.setContentsMargins(2, 2, 2, 2)
        self.al_toolbar.addTab(self.probing_tab, _("Probing"))
        self.probing_scroll_area = VerticalScrollArea()
        self.probing_content = QtWidgets.QWidget()
        self.probing_box = QtWidgets.QVBoxLayout(self.probing_content)
        self.probing_box.setContentsMargins(0, 0, 0, 0)
        self.probing_scroll_area.setWidget(self.probing_content)
        _flat_scroll_area(self.probing_scroll_area)
        self.probing_tab_layout.addWidget(self.probing_scroll_area)

        # CAMERA PAGE: mounted in the dock by the Sender (no parent here, like jog_page)
        self.camera_page = QtWidgets.QWidget()
        self.camera_page.setObjectName("camera_page")
        self.camera_page_layout = QtWidgets.QVBoxLayout(self.camera_page)
        self.camera_page_layout.setContentsMargins(2, 2, 2, 2)
        self.camera_tabs = CurrentPageTabWidget()
        # the camera view is never in the dock: it lives in the camera pane (SenderCameraPane); hidden until then
        self.camera_view = CameraView(self.camera_page)
        self.camera_view.hide()
        self.camera_widget = SenderCameraUI(self.app, self.camera_tabs, view=self.camera_view,
                                           hardware_allowed=self._hardware_allowed)
        self.camera_page_layout.addWidget(self.camera_widget.preview_controls)
        self.camera_page_layout.addWidget(self.camera_tabs, stretch=1)
        self.camera_tabs.addTab(self.camera_widget, _("Calibration"))
        self.registration_widget = SenderRegistrationUI(self.app, self.camera_tabs)
        self.camera_tabs.addTab(self.registration_widget, _("Board registration"))
        # the camera view moves into the camera pane beside the plot while the preview runs (SenderCameraPane)

        # TOOL CHANGE TAB
        self.toolchange_tab = QtWidgets.QWidget()
        self.toolchange_tab.setObjectName("toolchange_tab")
        self.toolchange_tab_layout = QtWidgets.QVBoxLayout(self.toolchange_tab)
        self.toolchange_tab_layout.setContentsMargins(2, 2, 2, 2)
        self.al_toolbar.addTab(self.toolchange_tab, _("Tool change"))
        self.toolchange_scroll_area = VerticalScrollArea()
        self.toolchange_widget = SenderToolChangeUI(self.app, self.toolchange_tab)
        self.toolchange_scroll_area.setWidget(self.toolchange_widget)
        _flat_scroll_area(self.toolchange_scroll_area)
        self.toolchange_tab_layout.addWidget(self.toolchange_scroll_area)

        # CONFIGURATION TAB: the parameter row, the report and the $$ table (the controller adds `configuration`)
        self.config_tab = QtWidgets.QWidget()
        self.config_tab.setObjectName("config_tab")
        self.config_tab_layout = QtWidgets.QVBoxLayout(self.config_tab)
        self.config_tab_layout.setContentsMargins(2, 2, 2, 2)
        self.al_toolbar.addTab(self.config_tab, _("Configuration"))

        self.al_tab_strip.rebuild()
        self.set_connected_tabs(False, 'red')
        # #############################################################################################################

        # #############################################################################################################
        # GRBL CONNECT
        # #############################################################################################################
        # a section of the Job tab, at most 2 parts per row
        self.connect_frame = FCFrame()
        grbl_conn_grid = GLay(v_spacing=5, h_spacing=3, c_stretch=[0, 1])
        self.connect_frame.setLayout(grbl_conn_grid)

        self.controller_label = FCLabel('%s:' % _("Controller"))
        self.controller_combo = FCComboBox()
        for label, value in (('GRBL', 'grbl'), ('grblHAL', 'grblhal'), ('E-Cut', 'ecut'),
                             (_('Virtual GRBL'), 'virtual_grbl'),
                             (_('Virtual grblHAL'), 'virtual_grblhal'),
                             (_('Virtual E-Cut'), 'virtual_ecut')):
            self.controller_combo.addItem(label, value)
        from .Sender import sender_enabled
        physical_allowed = sender_enabled()
        if not physical_allowed:
            # this build connects only the virtual controllers: the physical ones show, but cannot be selected
            for value in ('grbl', 'grblhal', 'ecut'):
                index = self.controller_combo.findData(value)
                self.controller_combo.model().item(index).setEnabled(False)
                self.controller_combo.setItemData(
                    index, _("Physical connections are disabled in this build. Select a virtual controller."),
                    QtCore.Qt.ItemDataRole.ToolTipRole)
        self.controller_combo.setCurrentIndex(
            self.controller_combo.findData('grblhal' if physical_allowed else 'virtual_grblhal'))
        self.controller_combo.setToolTip(_(
            'Virtual controllers run in memory only. They do not verify a machine, sensors or electrical timing. '
            'Physical connections remain development-only.'))
        self.connection_label = FCLabel('%s:' % _("Connection"))
        self.connection_combo = FCComboBox()
        for label, value in ((_('USB Serial'), 'serial'), (_('Native USB'), 'native'), (_('Network'), 'network')):
            self.connection_combo.addItem(label, value)
        self.connection_combo.setToolTip(_("Native USB uses the operating system's serial CDC port."))
        grbl_conn_grid.addWidget(self.controller_label, 0, 0)
        grbl_conn_grid.addWidget(self.controller_combo, 0, 1)
        grbl_conn_grid.addWidget(self.connection_label, 1, 0)
        grbl_conn_grid.addWidget(self.connection_combo, 1, 1)
        self.network_host_label = FCLabel('%s:' % _("Host/IP"))
        self.network_host_entry = FCEntry()
        self.network_host_entry.setToolTip(_("grblHAL raw TCP host/IP on a trusted LAN."))
        self.network_port_label = FCLabel('%s:' % _("TCP port"))
        self.network_port_entry = FCSpinner()
        self.network_port_entry.set_range(1, 65535)
        self.network_port_entry.set_value(23)
        self.network_port_entry.setToolTip(_("The TCP port of the grblHAL network connection."))
        grbl_conn_grid.addWidget(self.network_host_label, 6, 0)
        grbl_conn_grid.addWidget(self.network_host_entry, 6, 1)
        grbl_conn_grid.addWidget(self.network_port_label, 7, 0)
        grbl_conn_grid.addWidget(self.network_port_entry, 7, 1)
        self.ecut_usb_label = FCLabel(_("Connect the E-Cut USB board directly by USB."))
        self.ecut_usb_label.setWordWrap(True)
        grbl_conn_grid.addWidget(self.ecut_usb_label, 8, 0, 1, 2)

        # COM list: the label and the Search icon on one row, the list on its own full-width row
        self.com_list_label = FCLabel('%s:' % _("Port"))
        self.com_list_label.setToolTip(
            _("Lists the available serial ports.")
        )

        self.com_list_combo = FCComboBox()
        self.com_list_combo.setToolTip(_("The serial port of the controller."))
        self.com_search_button = QtWidgets.QToolButton()
        self.com_search_button.setIcon(icon_or_legacy(self.app, 'find', 32, '/find32.png'))
        self.com_search_button.setAccessibleName(_("Search"))
        self.com_search_button.setToolTip(
            _("Search for the available serial ports.")
        )
        grbl_conn_grid.addWidget(self.com_list_label, 2, 0)
        grbl_conn_grid.addWidget(self.com_search_button, 2, 1, alignment=Qt.AlignmentFlag.AlignRight)
        grbl_conn_grid.addWidget(self.com_list_combo, 3, 0, 1, 2)

        # BAUDRATES list
        self.baudrates_list_label = FCLabel('%s:' % _("Baud"))
        self.baudrates_list_label.setToolTip(
            _("Lists the baud rates of the serial connection.")
        )

        self.baudrates_list_combo = FCComboBox()
        cb_model = QtCore.QStringListModel()
        self.baudrates_list_combo.setModel(cb_model)
        self.baudrates_list_combo.addItems(
            ['9600', '19200', '38400', '57600', '115200', '230400', '460800', '500000', '576000', '921600', '1000000',
             '1152000', '1500000', '2000000'])
        self.baudrates_list_combo.setCurrentText('115200')
        self.baudrates_list_combo.setToolTip(_("The baud rate of the serial connection."))

        # the baud list menu (Advanced): a custom rate is asked for, a rate is deleted
        self.baud_menu_button = QtWidgets.QToolButton()
        self.baud_menu_button.setText('⋯')
        self.baud_menu_button.setAccessibleName(_("Baud rate list"))
        self.baud_menu_button.setToolTip(_("Manage the list of baud rates."))
        self.baud_menu_button.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        baud_menu = QtWidgets.QMenu(self.baud_menu_button)
        self.add_bd_action = baud_menu.addAction(_("Add custom baud rate") + '…')
        self.add_bd_action.setToolTip(_("Add a custom baud rate to the list."))
        self.del_bd_action = baud_menu.addAction(_("Delete selected baud rate"))
        self.del_bd_action.setToolTip(_("Remove the selected baud rate from the list."))
        self.baud_menu_button.setMenu(baud_menu)

        grbl_conn_grid.addWidget(self.baudrates_list_label, 4, 0)
        grbl_conn_grid.addWidget(self.baud_menu_button, 4, 1, alignment=Qt.AlignmentFlag.AlignRight)
        grbl_conn_grid.addWidget(self.baudrates_list_combo, 5, 0, 1, 2)

        # the combos shrink with the panel: their width does not depend on the longest entry
        for combo in (self.controller_combo, self.connection_combo, self.com_list_combo, self.baudrates_list_combo):
            combo.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(6)

        for label, field, name in (
                (self.controller_label, self.controller_combo, _("Controller")),
                (self.connection_label, self.connection_combo, _("Connection")),
                (self.com_list_label, self.com_list_combo, _("Serial port")),
                (self.baudrates_list_label, self.baudrates_list_combo, _("Baud rate")),
                (self.network_host_label, self.network_host_entry, _("Host/IP")),
                (self.network_port_label, self.network_port_entry, _("Network port"))):
            label.setBuddy(field)
            field.setAccessibleName(name)

        ctrl_h_lay = QtWidgets.QHBoxLayout()
        self.controller_reset_button = FCButton(_("Reset"))
        self.controller_reset_button.setToolTip(
            _("Abort the current operation and reset the controller immediately. Homing may be required.")
        )
        self.controller_reset_button.setDisabled(True)
        ctrl_h_lay.addWidget(self.controller_reset_button)

        self.com_connect_button = FCButton()
        self.com_connect_button.setText(_("Connect"))
        self.com_connect_button.setToolTip(
            _("Connect to the selected port with the selected baud rate.")
        )
        self.com_connect_button.setStyleSheet("QPushButton {background-color: red;}")
        ctrl_h_lay.addWidget(self.com_connect_button)

        # Web pendant: the switch, the address with the token and a Copy button
        self.pendant_cb = FCCheckBox(_("Enable"))
        self.pendant_cb.setToolTip(
            _("Share machine status. Unless Monitor only is selected in preferences, the link also allows Hold, "
              "Resume (can restart motion), Stop, E-Stop and feed override. Jog, zero and home are optional."))
        self._pendant_tip = self.pendant_cb.toolTip()
        self.pendant_url_entry = FCEntry()
        self.pendant_url_entry.setReadOnly(True)
        self.pendant_url_entry.setToolTip(_("The address of the pendant, with its token. Do not share it."))
        self.pendant_copy_button = QtWidgets.QToolButton()
        self.pendant_copy_button.setIcon(icon_or_legacy(self.app, 'copy', 16, '/copy16.png'))
        self.pendant_copy_button.setAccessibleName(_("Copy"))
        self.pendant_replace_button = FCButton(_("Replace link"))
        self.pendant_replace_button.setToolTip(_("Invalidate the old pendant link and generate a new one."))
        self.pendant_copy_button.setToolTip(_("Copy the address of the pendant."))
        self.pendant_note_label = FCLabel(_("Open the address of this computer on the network."))
        self.pendant_note_label.setWordWrap(True)
        self.pendant_permission_timer = QtCore.QTimer(self.pendant_note_label)
        self.pendant_permission_timer.setInterval(500)
        self.pendant_url_entry.setVisible(False)
        self.pendant_copy_button.setVisible(False)
        self.pendant_note_label.setVisible(False)
        # the Web pendant section: an Advanced control; the address has its own full-width row
        self.pendant_section = QtWidgets.QWidget()
        pendant_box = QtWidgets.QVBoxLayout(self.pendant_section)
        pendant_box.setContentsMargins(0, 0, 0, 0)
        pendant_box.addWidget(FCLabel(_("Web pendant"), bold=True))
        self.pendant_frame = FCFrame()
        pendant_box.addWidget(self.pendant_frame)
        pendant_grid = GLay(v_spacing=5, h_spacing=3, c_stretch=[1, 0])
        self.pendant_frame.setLayout(pendant_grid)
        pendant_grid.addWidget(self.pendant_cb, 0, 0)
        pendant_grid.addWidget(self.pendant_copy_button, 0, 1)
        pendant_grid.addWidget(self.pendant_url_entry, 1, 0, 1, 2)
        pendant_grid.addWidget(self.pendant_note_label, 2, 0, 1, 2)
        pendant_grid.addWidget(self.pendant_replace_button, 3, 0, 1, 2)

        self.virtual_only_label = FCLabel(_("This build connects only the virtual controllers. "
                                            "Physical connections are in development."))
        self.virtual_only_label.setWordWrap(True)
        self.virtual_only_label.setVisible(not physical_allowed)
        grbl_conn_grid.addWidget(self.virtual_only_label, 9, 0, 1, 2)
        self.controller_combo.currentIndexChanged.connect(lambda _index: self.update_connection_controls())
        self.connection_combo.currentIndexChanged.connect(lambda _index: self.update_connection_controls())
        self.update_connection_controls()

        # #############################################################################################################
        # GRBL JOG
        # #############################################################################################################
        # The only jog controls; the Sender mounts it in the fixed jog block of the dock.
        set_overlay_theme(self.app.options.get('global_theme', 'default'))     # the panels of the Plot 3D overlay
        self.jog_page = QtWidgets.QWidget()
        self.jog_page.setStyleSheet(HUD_BUTTON_STYLE)
        # fixed block of the dock: the pad at the left, the settings column at the right, only the height it needs
        self.jog_page.setSizePolicy(QtWidgets.QSizePolicy.Policy.Preferred, QtWidgets.QSizePolicy.Policy.Maximum)
        self.jog_page_layout = QtWidgets.QVBoxLayout(self.jog_page)
        self.jog_page_layout.setContentsMargins(0, 0, 0, 0)
        # The pad and settings share one row, with no unused control row below their frames.
        jog_top_layout = QtWidgets.QHBoxLayout()
        jog_top_layout.setContentsMargins(0, 0, 0, 0)
        self.jog_page_layout.addLayout(jog_top_layout)

        # the jog pad: made without a parent, the Sender mounts it as a collapsible section on Plot 3D (like
        # progress_row); the settings column below stays in the dock. The section draws the border.
        self.ctrl_grbl_frame = FCFrame()
        self.ctrl_grbl_frame.setStyleSheet('FCFrame {border: none;}')
        grbl_ctrl_grid = GLay(v_spacing=5, h_spacing=3, c_stretch=[0, 1, 0])
        self.ctrl_grbl_frame.setLayout(grbl_ctrl_grid)
        grbl_ctrl_grid.setContentsMargins(0, 0, 0, 0)

        self.ctrl_grbl_frame2 = FCFrame()
        jog_top_layout.addWidget(self.ctrl_grbl_frame2)
        grbl_ctrl2_grid = GLay(v_spacing=5, h_spacing=3)
        self.ctrl_grbl_frame2.setLayout(grbl_ctrl2_grid)

        self.jog_wdg = FCJog(self.app)
        # one frame only: the ctrl_grbl_frame around it
        self.jog_wdg.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        grbl_ctrl_grid.addWidget(self.jog_wdg, 0, 0)

        # the step presets (mm, from the preferences) sit above the step; the Sender labels and wires them
        self.jog_presets_wdg = QtWidgets.QWidget()
        presets_layout = QtWidgets.QHBoxLayout(self.jog_presets_wdg)
        presets_layout.setContentsMargins(0, 0, 0, 0)
        presets_layout.setSpacing(3)
        self.jog_preset_buttons = []
        for _idx in range(4):
            preset_button = QtWidgets.QToolButton()
            preset_button.setToolTip(_("Set the jog step."))
            presets_layout.addWidget(preset_button)
            self.jog_preset_buttons.append(preset_button)
        grbl_ctrl2_grid.addWidget(self.jog_presets_wdg, 0, 0, 1, 2)

        # JOG Step
        self.jog_step_label = FCLabel('%s:' % _("Step"))
        self.jog_step_label.setToolTip(
            _("Each jog action will move the axes with this value.")
        )

        self.jog_step_entry = FCSliderWithDoubleSpinner()
        self.jog_step_entry.setToolTip(_("The distance of one jog step."))
        self.jog_step_entry.set_precision(self.decimals)
        self.jog_step_entry.slider.set_precision(self.decimals)  # else the slider rounds the value to 3 decimals
        self.jog_step_entry.setSingleStep(0.1)
        # the smallest value is the smallest step of the precision; the largest depends on the units
        smallest = 10 ** -self.decimals
        metric = self.app.app_units.upper() == 'MM'
        self.jog_step_entry.set_range(smallest, 500 if metric else 20)

        grbl_ctrl2_grid.addWidget(self.jog_step_label, 1, 0)
        grbl_ctrl2_grid.addWidget(self.jog_step_entry, 1, 1)

        # JOG Feedrate
        self.jog_fr_label = FCLabel('%s:' % _("Feedrate"))
        self.jog_fr_label.setToolTip(
            _("Feedrate when jogging.")
        )

        self.jog_fr_entry = FCSliderWithDoubleSpinner()
        self.jog_fr_entry.setToolTip(_("The feedrate of the jog moves."))
        self.jog_fr_entry.set_precision(self.decimals)
        self.jog_fr_entry.slider.set_precision(self.decimals)
        self.jog_fr_entry.setSingleStep(10)
        self.jog_fr_entry.set_range(smallest, 10000 if metric else 400)

        grbl_ctrl2_grid.addWidget(self.jog_fr_label, 2, 0)
        grbl_ctrl2_grid.addWidget(self.jog_fr_entry, 2, 1)

        self.continuous_jog_cb = FCCheckBox(_("Continuous"))
        self.continuous_jog_cb.setToolTip(
            _("Hold a jog arrow to move. Release it to brake to a stop.\n"
              "A controller with native jog support (E-Cut) is required.")
        )
        self.continuous_jog_cb.setChecked(False)
        self.continuous_jog_cb.setEnabled(False)
        grbl_ctrl2_grid.addWidget(self.continuous_jog_cb, 3, 0)

        self.ecut_motion_button = FCButton(_("E-Cut settings"))
        self.ecut_motion_button.setToolTip(_("Motion, motor calibration, spindle and input/output settings."))
        self.ecut_motion_button.hide()
        grbl_ctrl2_grid.addWidget(self.ecut_motion_button, 5, 0, 1, 2)

        # the rotary A axis (degrees, degrees/min): shown only for an XYZA controller
        self.jog_a_presets_wdg = QtWidgets.QWidget()
        a_presets_layout = QtWidgets.QHBoxLayout(self.jog_a_presets_wdg)
        a_presets_layout.setContentsMargins(0, 0, 0, 0)
        a_presets_layout.setSpacing(3)
        self.jog_a_preset_buttons = []
        for _idx in range(4):
            preset_button = QtWidgets.QToolButton()
            preset_button.setToolTip(_("Set the A jog step."))
            a_presets_layout.addWidget(preset_button)
            self.jog_a_preset_buttons.append(preset_button)
        grbl_ctrl2_grid.addWidget(self.jog_a_presets_wdg, 6, 0, 1, 2)

        self.jog_a_step_label = FCLabel('%s:' % _("A step"))
        self.jog_a_step_label.setToolTip(_("Each A jog action will turn the A axis by this value, in degrees."))
        self.jog_a_step_entry = FCSliderWithDoubleSpinner()
        self.jog_a_step_entry.setToolTip(_("The angle of one jog step of the A axis, in degrees."))
        self.jog_a_step_entry.set_precision(self.decimals)
        self.jog_a_step_entry.slider.set_precision(self.decimals)
        self.jog_a_step_entry.setSingleStep(1)
        self.jog_a_step_entry.set_range(0.001, 360)
        grbl_ctrl2_grid.addWidget(self.jog_a_step_label, 7, 0)
        grbl_ctrl2_grid.addWidget(self.jog_a_step_entry, 7, 1)

        self.jog_a_fr_label = FCLabel('%s:' % _("A feedrate"))
        self.jog_a_fr_label.setToolTip(_("Feedrate when jogging the A axis, in degrees per minute."))
        self.jog_a_fr_entry = FCSliderWithDoubleSpinner()
        self.jog_a_fr_entry.setToolTip(_("The feedrate of the jog moves of the A axis."))
        self.jog_a_fr_entry.set_precision(self.decimals)
        self.jog_a_fr_entry.slider.set_precision(self.decimals)
        self.jog_a_fr_entry.setSingleStep(10)
        self.jog_a_fr_entry.set_range(1, 10000)
        grbl_ctrl2_grid.addWidget(self.jog_a_fr_label, 8, 0)
        grbl_ctrl2_grid.addWidget(self.jog_a_fr_entry, 8, 1)
        self.a_axis_widgets = (self.jog_a_presets_wdg, self.jog_a_step_label, self.jog_a_step_entry,
                               self.jog_a_fr_label, self.jog_a_fr_entry)
        for widget in self.a_axis_widgets:
            widget.hide()

        # #############################################################################################################
        # GRBL CONTROL
        # #############################################################################################################
        # Keep the zero controls for their existing nonvisual connections.
        self.zero_axs_wdg = FCZeroAxes(self.app)
        self.zero_axs_wdg.setParent(self.jog_page)
        self.zero_axs_wdg.hide()
        home_all = self.zero_axs_wdg.grbl_homing_button
        home_all.setText(_("Home all"))
        self.axis_home_buttons = {}
        for axis in 'XYZA':
            button = QtWidgets.QToolButton()
            button.setText(_("Home %s") % axis)
            button.setToolTip(_("Home only the %s axis") % axis)
            button.hide()
            self.axis_home_buttons[axis] = button
        self.zero_axs_wdg.setStyleSheet("""
                            FCZeroAxes
                            {
                                border: 1px solid lightgray;
                                border-radius: 5px
                            }
                            """)

        # EDGE / CENTRE PROBING
        self.probing_box.addWidget(FCLabel(_("Edge probe"), bold=True))
        self.edge_probe_frame = FCFrame()
        self.probing_box.addWidget(self.edge_probe_frame)
        edge_grid = GLay(v_spacing=5, h_spacing=3, c_stretch=[1])
        self.edge_probe_frame.setLayout(edge_grid)

        edge_grid.addWidget(FCLabel('%s:' % _("Direction")), 2, 0)
        self.edge_probe_axis_radio = RadioSet([
            {'label': 'X+', 'value': 'xplus'},
            {'label': 'X-', 'value': 'xminus'},
            {'label': 'Y+', 'value': 'yplus'},
            {'label': 'Y-', 'value': 'yminus'},
        ])
        self.edge_probe_axis_radio.setToolTip(_("The direction of the edge probe."))
        self.edge_probe_axis_radio.set_value('xplus')
        edge_grid.addWidget(self.edge_probe_axis_radio, 3, 0)

        edge_grid.addWidget(FCLabel('%s:' % _("Probe distance")), 4, 0)
        self.edge_probe_distance_entry = FCDoubleSpinner()
        self.edge_probe_distance_entry.set_precision(self.decimals)
        self.edge_probe_distance_entry.set_range(0.0001, 10000.0)
        self.edge_probe_distance_entry.set_value(5.0 if self.app.app_units.upper() == 'MM' else 0.2)
        self.edge_probe_distance_entry.setToolTip(_(
            "The maximum travel of a directional probe, in current units."))
        edge_grid.addWidget(self.edge_probe_distance_entry, 5, 0)

        edge_grid.addWidget(FCLabel('%s:' % _("Probe feedrate")), 6, 0)
        self.edge_probe_feed_entry = FCDoubleSpinner()
        self.edge_probe_feed_entry.set_precision(self.decimals)
        self.edge_probe_feed_entry.set_range(0.0001, 910000.0)
        self.edge_probe_feed_entry.set_value(100.0 if self.app.app_units.upper() == 'MM' else 4.0)
        self.edge_probe_feed_entry.setToolTip(_("The feedrate of the probe move, in current units per minute."))
        edge_grid.addWidget(self.edge_probe_feed_entry, 7, 0)

        edge_grid.addWidget(FCLabel('%s:' % _("Pull-off")), 8, 0)
        self.edge_probe_pulloff_entry = FCDoubleSpinner()
        self.edge_probe_pulloff_entry.set_precision(self.decimals)
        self.edge_probe_pulloff_entry.set_range(0.0001, 10000.0)
        self.edge_probe_pulloff_entry.set_value(1.0 if self.app.app_units.upper() == 'MM' else 0.04)
        self.edge_probe_pulloff_entry.setToolTip(_(
            "The distance to move away from a contact, in current units."))
        edge_grid.addWidget(self.edge_probe_pulloff_entry, 9, 0)

        edge_grid.addWidget(FCLabel('%s:' % _("Probe Z travel")), 10, 0)
        self.edge_probe_travelz_entry = FCDoubleSpinner()
        self.edge_probe_travelz_entry.set_precision(self.decimals)
        self.edge_probe_travelz_entry.set_range(0.0001, 10000.0)
        self.edge_probe_travelz_entry.set_value(2.0 if self.app.app_units.upper() == 'MM' else 0.08)
        self.edge_probe_travelz_entry.setToolTip(_(
            "The safe Z used while moving between centre contacts, in current units."))
        edge_grid.addWidget(self.edge_probe_travelz_entry, 11, 0)

        edge_buttons = QtWidgets.QVBoxLayout()
        self.edge_probe_button = FCButton(_("Probe edge"))
        self.edge_probe_button.setToolTip(_(
            "Probe one bounded contact in the selected direction.\n"
            "The contact is reported in the active work coordinates."))
        edge_buttons.addWidget(self.edge_probe_button)
        self.edge_center_button = FCButton(_("Find XY centre"))
        self.edge_center_button.setToolTip(_(
            "Probe the 2 opposed X contacts and the 2 opposed Y contacts,\n"
            "then report their midpoint as the hole or ring centre."))
        edge_buttons.addWidget(self.edge_center_button)
        edge_grid.addLayout(edge_buttons, 12, 0, 1, 1)

        self.edge_probe_result_label = FCLabel('')
        self.edge_probe_result_label.setWordWrap(True)
        edge_grid.addWidget(self.edge_probe_result_label, 14, 0, 1, 1)

        edge_grid.addWidget(FCLabel('%s:' % _("Tool diameter")), 16, 0)
        self.edge_tool_dia_entry = FCDoubleSpinner()
        self.edge_tool_dia_entry.set_precision(self.decimals)
        self.edge_tool_dia_entry.set_range(0.0, 50.0)
        self.edge_tool_dia_entry.set_value(0.0)
        self.edge_tool_dia_entry.setToolTip(_(
            "The diameter of the probing tool. An edge contact is moved by half of it."))
        edge_grid.addWidget(self.edge_tool_dia_entry, 17, 0)

        self.edge_set_zero_button = FCButton(_("Set zero from result"))
        self.edge_set_zero_button.setToolTip(_(
            "Make the probed edge, or the centre, the work zero of its axes."))
        self.edge_set_zero_button.setDisabled(True)
        edge_grid.addWidget(self.edge_set_zero_button, 18, 0, 1, 1)

        # the height map group: its title and the buttons hide together in the camera mode
        self.heightmap_frame = QtWidgets.QWidget()
        heightmap_box = QtWidgets.QVBoxLayout(self.heightmap_frame)
        heightmap_box.setContentsMargins(0, 0, 0, 0)
        heightmap_box.addWidget(FCLabel(_("Height map"), bold=True))
        self.probing_box.addWidget(self.heightmap_frame)

        # #############################################################################################################
        # GRBL SENDER
        # #############################################################################################################
        self.sender_frame = FCFrame()
        self.config_tab_layout.addWidget(self.sender_frame)

        grbl_send_grid = GLay(v_spacing=5, h_spacing=3, c_stretch=[1, 0])
        self.sender_frame.setLayout(grbl_send_grid)

        # the one command entry: made without a parent, the Sender mounts it under the log of the dock Console page (like jog_page)
        self.command_row = QtWidgets.QWidget()
        command_lay = QtWidgets.QHBoxLayout(self.command_row)
        command_lay.setContentsMargins(0, 0, 0, 0)
        self.grbl_command_entry = FCEntry()
        self.grbl_command_entry.setPlaceholderText(_("Type a command ..."))
        self.grbl_command_entry.setToolTip(_("The command to send. Press Enter or Send."))

        self.grbl_send_button = QtWidgets.QToolButton()
        self.grbl_send_button.setText(_("Send"))
        self.grbl_send_button.setToolTip(
            _("Send a custom command to the controller.")
        )
        command_lay.addWidget(self.grbl_command_entry, 1)
        command_lay.addWidget(self.grbl_send_button)

        # Get Parameter
        self.grbl_get_param_label = FCLabel('%s:' % _("Get Config parameter"))
        self.grbl_get_param_label.setToolTip(
            _("A GRBL configuration parameter.")
        )
        self.grbl_get_param_label.setWordWrap(True)
        grbl_send_grid.addWidget(self.grbl_get_param_label, 0, 0, 1, 2)

        self.grbl_parameter_entry = FCEntry()
        self.grbl_parameter_entry.setPlaceholderText(_("Type GRBL parameter ..."))
        self.grbl_parameter_entry.setToolTip(_("The number of a controller setting, for example 110. Click Get to read it."))

        self.grbl_get_param_button = QtWidgets.QToolButton()
        self.grbl_get_param_button.setText(_("Get"))
        self.grbl_get_param_button.setToolTip(
            _("Get the value of a specified GRBL parameter.")
        )
        grbl_send_grid.addWidget(self.grbl_parameter_entry, 1, 0)
        grbl_send_grid.addWidget(self.grbl_get_param_button, 1, 1)

        # GET Report
        self.grbl_report_button = FCButton(_("Get Report"))
        self.grbl_report_button.setToolTip(
            _("Print the controller report in the Console page of the machine panel.")
        )
        grbl_send_grid.addWidget(self.grbl_report_button, 2, 0, 1, 2)

        hm_lay = QtWidgets.QHBoxLayout()
        heightmap_box.addLayout(hm_lay)
        # GET HEIGHT MAP
        self.grbl_get_heightmap_button = FCButton(_("Probe height map"))
        self.grbl_get_heightmap_button.setToolTip(
            _("Probe the points and make the height map.")
        )
        hm_lay.addWidget(self.grbl_get_heightmap_button, stretch=1)

        # STOP
        self.stop_probing_button = FCButton(_("Stop"))
        self.stop_probing_button.setToolTip(_("Feed hold, then controller reset. The spindle stops."))
        self.stop_probing_button.setStyleSheet("QPushButton {background-color: red; color: white;}")
        # its own row, over the full width of the panel
        self.stop_probing_button.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                               QtWidgets.QSizePolicy.Policy.Fixed)
        heightmap_box.addWidget(self.stop_probing_button)

        self.grbl_save_height_map_button = QtWidgets.QToolButton()
        self.grbl_save_height_map_button.setIcon(QtGui.QIcon(self.app.resource_location + '/save_as.png'))
        self.grbl_save_height_map_button.setToolTip(
            _("Will save the GRBL height map.")
        )
        hm_lay.addWidget(self.grbl_save_height_map_button, stretch=0, alignment=Qt.AlignmentFlag.AlignRight)

        self.start_button = FCButton(_("Start"), bold=True)
        self.start_button.setFixedWidth(120)
        self.start_button.setToolTip(_("Stream the G-code of the selected CNCJob to the controller."))
        self.hold_button = FCButton(_("Hold"))
        self.hold_button.setCheckable(True)
        self.hold_button.setToolTip(_("Feed hold. Resume continues the job."))

        # the Sender owns this header until it mounts it on Plot 3D
        self.operate_header = QtWidgets.QWidget()
        self.operate_header.setStyleSheet(HUD_BUTTON_STYLE)
        self.operate_header.setSizePolicy(QtWidgets.QSizePolicy.Policy.Preferred,
                                          QtWidgets.QSizePolicy.Policy.Maximum)
        header_box = QtWidgets.QVBoxLayout(self.operate_header)
        header_box.setContentsMargins(0, 0, 0, 0)
        self.status_strip = SenderStatusStrip()
        header_box.addWidget(self.status_strip)
        self.home_status_button = FCButton(_("Home status unknown"))
        self.status_strip.layout().itemAt(0).layout().insertWidget(1, self.home_status_button)
        self.homing_popup = QtWidgets.QDialog(self.operate_header, QtCore.Qt.WindowType.Tool)
        self.homing_popup.setWindowTitle(_("Homing"))
        popup_layout = QtWidgets.QVBoxLayout(self.homing_popup)
        self.homing_status_label = QtWidgets.QLabel(_("Home status unknown"))
        self.homing_status_label.setWordWrap(True)
        popup_layout.addWidget(self.homing_status_label)
        popup_layout.addWidget(home_all)
        home_row = QtWidgets.QHBoxLayout()
        for button in self.axis_home_buttons.values():
            home_row.addWidget(button)
        popup_layout.addLayout(home_row)
        close_button = FCButton(_("Close"))
        close_button.clicked.connect(self.homing_popup.hide)
        popup_layout.addWidget(close_button)
        self.recovery_button = self.status_strip.recovery_button

        self.job_row = QtWidgets.QWidget()
        job_lay = QtWidgets.QGridLayout(self.job_row)
        job_lay.setContentsMargins(0, 0, 0, 0)
        job_lay.addWidget(self.start_button, 0, 0)
        job_lay.addWidget(self.hold_button, 0, 1, 1, 2)
        self.check_badge = FCLabel(_("CHECK"))
        self.check_badge.setStyleSheet("QLabel { color: orange; font-weight: bold; background: palette(button); "
                                       "border-radius: 6px; padding: 2px 6px; }")
        self.check_badge.setToolTip(_("Check mode: Start validates the G-code without motion.\n"
                                      "Applies to the next Start. The running job is not checked."))
        self.check_badge.setVisible(False)
        job_lay.addWidget(self.check_badge, 0, 3)
        self.step_button = FCButton(_("Next block"))
        self.step_button.setToolTip(_("Single block: write the next line of the G-code."))
        self.step_button.setVisible(False)
        job_lay.addWidget(self.step_button, 0, 4)
        self.step_badge = FCLabel(_("STEP"))
        self.step_badge.setStyleSheet("QLabel { color: orange; font-weight: bold; background: palette(button); "
                                      "border-radius: 6px; padding: 2px 6px; }")
        self.step_badge.setToolTip(_("Single block: each line waits for Next block."))
        self.step_badge.setVisible(False)
        job_lay.addWidget(self.step_badge, 0, 5)
        header_box.addWidget(self.job_row)

        self.unlock_button = FCButton(_("Unlock"))
        self.unlock_button.setToolTip(_("Send $X: clear the alarm lock."))
        self.sim_button = FCButton(_("Sim"))
        self.sim_button.setToolTip(_("Run the program with a virtual controller."))
        self.check_mode_cb = FCCheckBox(_("Check mode"))
        self.check_mode_cb.setToolTip(_("While checked, every Start validates G-code without motion.\n"
                                       "The controller exits check mode after each job; this request stays checked.\n"
                                       "Uncheck it explicitly before cutting."))
        self.optional_stop_cb = FCCheckBox(_("Optional stop (M1)"))
        self.optional_stop_cb.setToolTip(_("Checked: an M1 in the G-code stops the job like M0.\nUnchecked: M1 is ignored."))
        self.block_delete_cb = FCCheckBox(_("Block delete (/)"))
        self.block_delete_cb.setToolTip(_("Checked: the lines that start with '/' are skipped.\n"
                                          "Unchecked: they are sent without the '/'."))
        self.block_delete_cb.setChecked(True)
        self.single_block_cb = FCCheckBox(_("Single block"))
        self.single_block_cb.setToolTip(_("Checked: each line of the job waits for Next block.\n"
                                          "Not available for an E-Cut program."))
        # Unlock sits at the right end of the alarm row; Alarm always sets an alarm text, so the row is shown
        self.status_strip.alarm_row.addWidget(self.unlock_button)

        # the button shows the spindle state: it also changes when a command or a job starts or stops the spindle
        self.spindle_button = FCButton(_("Spindle"))
        self.spindle_button.setCheckable(True)
        self.spindle_button.setToolTip(_("Start the spindle clockwise (M3) with the RPM value, or stop it (M5).\n"
                                         "ON/OFF follows the controller-reported state, not measured rotation."))
        self.spindle_rpm_entry = _SpindleSpinner()
        self.spindle_rpm_entry.set_range(0, 100000)
        self.spindle_rpm_entry.set_step(500)
        self.spindle_rpm_entry.set_value(10000)
        # no suffix: FCSpinner reads only the number from the text, so a ' RPM' suffix gives 0
        self.spindle_rpm_entry.setToolTip(_("The spindle speed for the Spindle button."))
        self.progress_row = QtWidgets.QWidget()
        self.progress_row.setObjectName('senderProgressRow')
        self.progress_row.setStyleSheet('QWidget#senderProgressRow { background: transparent; border: none; }')
        progress_layout = QtWidgets.QHBoxLayout(self.progress_row)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        self.spindle_box = _HudCard()
        self.spindle_box.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.spindle_box.setFixedWidth(160)
        self.spindle_box.setFixedHeight(42)
        spindle_box_layout = QtWidgets.QVBoxLayout(self.spindle_box)
        spindle_box_layout.setContentsMargins(4, 0, 4, 0)
        spindle_box_layout.setSpacing(0)
        self.spindle_button.setFixedHeight(21)
        self.spindle_rpm_entry.setFixedHeight(21)
        self.spindle_button.setStyleSheet(
            'QPushButton { font-size: 12px; padding: 0px 4px; min-height: 0px; border: none; '
            'border-bottom: 1px solid #808080; background: transparent; } '
            'QPushButton:checked { background-color: green; color: white; }')
        self.spindle_rpm_entry.setStyleSheet(
            'QSpinBox { font-size: 12px; border: none; background: transparent; '
            'padding: 0px 4px; min-height: 0px; } '
            'QLineEdit { font-size: 12px; padding: 0px; min-height: 0px; border: none; '
            'background: transparent; } '
            'QSpinBox::up-button, QSpinBox::down-button { width: 16px; margin: 0px; padding: 0px; '
            'height: 10px; border: none; border-radius: 0px; background: #666666; } '
            'QSpinBox::up-arrow, QSpinBox::down-arrow { image: none; }')
        self.spindle_rpm_entry.setAlignment(Qt.AlignmentFlag.AlignCenter)
        spindle_box_layout.addWidget(self.spindle_button, 1)
        spindle_box_layout.addWidget(self.spindle_rpm_entry, 1)
        progress_layout.addWidget(self.spindle_box)
        self.progress_bar = QtWidgets.QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.progress_bar.setToolTip(_("The part of the program that is certainly finished (an estimate)."))
        progress_layout.addWidget(self.progress_bar, 1, Qt.AlignmentFlag.AlignVCenter)
        self.time_placeholder = _("Elapsed: --:--") + '\n' + _("Estimated remaining: --:--")
        self.time_label = FCLabel(self.time_placeholder)
        self.time_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.time_label.setStyleSheet("QLabel { %s }" % overlay_panel_css())
        self.time_label.setMinimumWidth(self.time_label.sizeHint().width())
        progress_layout.addWidget(self.time_label)
        self.status_label = FCLabel(_("Idle"))
        self.status_label.setWordWrap(True)
        header_box.addWidget(self.status_label)

        # overrides: name, real-time byte
        # a page of the dock: made without a parent, the Sender mounts it in the dock (like jog_page)
        self.overrides_page = QtWidgets.QWidget()
        ov_grid = QtWidgets.QGridLayout(self.overrides_page)
        ov_grid.setContentsMargins(0, 0, 0, 0)
        self.ov_label = FCLabel('%s' % _("Overrides"), bold=True)
        ov_grid.addWidget(self.ov_label, 0, 0, 1, 2)
        self.ov_buttons = {}
        ov_rows = [
            (_("Feed"), [('-10', b'\x92'), ('-1', b'\x94'), ('100%', b'\x90'), ('+1', b'\x93'), ('+10', b'\x91')]),
            (_("Rapid"), [('25%', b'\x97'), ('50%', b'\x96'), ('100%', b'\x95')]),
            (_("Spindle"), [('-10', b'\x9b'), ('-1', b'\x9d'), ('100%', b'\x99'), ('+1', b'\x9c'), ('+10', b'\x9a')]),
        ]
        for row_idx, (name, items) in enumerate(ov_rows, start=1):
            ov_grid.addWidget(FCLabel('%s:' % name), row_idx, 0)
            h_lay = QtWidgets.QHBoxLayout()
            for text, byte in items:
                btn = QtWidgets.QToolButton()
                btn.setText(text)
                h_lay.addWidget(btn)
                self.ov_buttons[(name, text)] = (btn, byte)
            ov_grid.addLayout(h_lay, row_idx, 1)
        self.ov_values_label = FCLabel(_('F: %d%%  R: %d%%  S: %d%%') % (100, 100, 100))
        ov_grid.addWidget(self.ov_values_label, 4, 0, 1, 2)
        ov_grid.setRowStretch(5, 1)

        self.save_levelled_button = FCButton(_("Save levelled G-code"))
        self.save_levelled_button.setIcon(QtGui.QIcon(self.app.resource_location + '/save_as.png'))
        self.save_levelled_button.setToolTip(_("Save the G-code that the sender streams, after the levelling."))

        self.view3d_button = FCButton(_("Show in Plot 3D"))
        self.view3d_button.setToolTip(_("Show the toolpath, the tool and the height map in the Plot 3D tab."))

        # the probe points group: its title, a hint while Autolevelling is off, the points and the precision probe
        self.probe_points_frame = QtWidgets.QWidget()
        autolevel_box = QtWidgets.QVBoxLayout(self.probe_points_frame)
        autolevel_box.setContentsMargins(0, 0, 0, 0)
        autolevel_box.addWidget(FCLabel(_("Probe points"), bold=True))
        self.al_hint_label = FCLabel(_("Enable Autolevelling in the Job page to set the probe points."))
        self.al_hint_label.setWordWrap(True)
        autolevel_box.addWidget(self.al_hint_label)
        self.probing_box.addWidget(self.probe_points_frame)
        self.probing_box.addStretch(1)
        self.autolevel_cb = FCCheckBox(_("Level the G-code"))
        self.autolevel_cb.setToolTip(_("Apply the height map to the G-code before streaming."))
        build_probe_points_ui(self, self.app, autolevel_box)
        self.tool_grid.removeWidget(self.plot_probing_pts_cb)
        self.tool_grid.addWidget(self.plot_probing_pts_cb, 2, 0)
        self.plot_height_map_cb = FCCheckBox(_("Plot height map"))
        self.plot_height_map_cb.setToolTip(_(
            "Show or hide the generated height-map surface in Plot 3D.\n"
            "This also applies to simulated height maps.\n"
            "Hiding the surface doesn't affect levelling."))
        self.plot_height_map_cb.setChecked(True)
        self.tool_grid.removeWidget(self.plot_probing_pts_cb)
        self.tool_grid.addWidget(self.plot_probing_pts_cb, 2, 0, 1, 2)
        self.tool_grid.addWidget(self.plot_height_map_cb, 3, 0, 1, 2)
        self.avoid_exc_label = FCLabel('%s:' % _("Excellon Object"))
        self.avoid_exc_label.setToolTip(_("Avoid holes from this Excellon object when adding probe points."))
        self.avoid_exc_combo = FCComboBox()
        self.avoid_exc_combo.setModel(self.app.collection)
        self.avoid_exc_combo.setRootModelIndex(self.app.collection.index(1, 0, QtCore.QModelIndex()))
        self.avoid_exc_combo.setCurrentIndex(0)
        self.avoid_exc_combo.obj_type = "Excellon"
        self.tool_grid.addWidget(self.avoid_exc_holes_size_label, 8, 0)
        self.tool_grid.addWidget(self.avoid_exc_holes_size_entry, 8, 1)
        self.tool_grid.addWidget(self.avoid_exc_label, 5, 0, 1, 2)
        self.tool_grid.addWidget(self.avoid_exc_combo, 6, 0, 1, 2)
        self.avoid_exc_label.hide()
        self.avoid_exc_combo.hide()
        # the label above its field in every row (a thin panel): the shared builder lays them side by side
        for grid, pairs in (
                (self.tool_grid, ((self.avoid_exc_holes_size_label, self.avoid_exc_holes_size_entry),)),
                (self.param_grid, ((self.probe_tip_dia_label, self.probe_tip_dia_entry),
                                   (self.ptravelz_label, self.ptravelz_entry),
                                   (self.pdepth_label, self.pdepth_entry),
                                   (self.feedrate_probe_label, self.feedrate_probe_entry),
                                   (self.al_method_lbl, self.al_method_radio),
                                   (self.al_columns_label, self.al_columns_entry),
                                   (self.al_rows_label, self.al_rows_entry)))):
            for label, field in pairs:
                _label_above(grid, label, field)
        mode_label = self.param_grid.itemAtPosition(10, 0).widget()
        _label_above(self.param_grid, mode_label, self.al_mode_radio)
        # the 3 methods in a column: in a row they set the width of the panel
        old_radio = self.al_method_radio
        self.param_grid.removeWidget(old_radio)
        self.al_method_radio = RadioSet([{'label': choice['label'], 'value': choice['value']}
                                         for choice in old_radio.choices], orientation='vertical')
        self.al_method_radio.setToolTip(self.al_method_lbl.toolTip())
        self.al_method_radio.setEnabled(old_radio.isEnabled())
        self.al_method_radio.set_value(old_radio.get_value())
        old_radio.deleteLater()
        self.param_grid.addWidget(self.al_method_radio, 13, 0, 1, 2)
        self.al_frame.setVisible(self.autolevel_cb.isChecked())
        self.autolevel_cb.toggled.connect(self.al_frame.setVisible)
        self.al_hint_label.setVisible(not self.autolevel_cb.isChecked())
        self.autolevel_cb.toggled.connect(lambda checked: self.al_hint_label.setVisible(not checked))

        self.precision_probe_cb = FCCheckBox(_("Precision probing"))
        self.precision_probe_cb.setToolTip(_(
            "Two touches. GRBL only: retract after the coarse touch and probe again at the fine feed. "
            "Only the second measurement is used."))
        self.precision_probe_cb.set_value(False)
        self.al_box.addWidget(self.precision_probe_cb)
        precision_grid = GLay(v_spacing=5, h_spacing=3)
        self.al_box.addLayout(precision_grid)
        precision_grid.addWidget(FCLabel('%s:' % _("Fine probe feedrate")), 0, 0, 1, 2)
        self.precision_feed_entry = FCDoubleSpinner()
        self.precision_feed_entry.set_precision(max(self.decimals, 4))
        self.precision_feed_entry.set_range(0.0001, 910000.0)
        self.precision_feed_entry.set_value(10.0 if app.app_units.upper() == 'MM' else 10.0 / 25.4)
        self.precision_feed_entry.setToolTip(_("The feedrate of the second, fine touch, in current units per minute."))
        self.precision_feed_entry.setEnabled(False)
        precision_grid.addWidget(self.precision_feed_entry, 1, 0, 1, 2)
        precision_grid.addWidget(FCLabel('%s:' % _("Precision retract")), 2, 0, 1, 2)
        self.precision_retract_entry = FCDoubleSpinner()
        self.precision_retract_entry.set_precision(max(self.decimals, 4))
        self.precision_retract_entry.set_range(0.0001, 910000.0)
        self.precision_retract_entry.setToolTip(_(
            "Distance above the coarse contact, in current units. "
            "Must release the probe without exceeding Probe Z travel."))
        self.precision_retract_entry.set_value(0.5 if app.app_units.upper() == 'MM' else 0.5 / 25.4)
        self.precision_retract_entry.setEnabled(False)
        precision_grid.addWidget(self.precision_retract_entry, 3, 0, 1, 2)

        # the Job page, top to bottom
        self.obj_combo_title = FCLabel('%s' % _("Source Object"), color='darkorange', bold=True)
        self.obj_combo_title.setToolTip(_("The CNCJob object to send."))
        self.job_tab_layout.addWidget(self.obj_combo_title)
        self.job_tab_layout.addWidget(self.object_combo)
        self.job_tab_layout.addWidget(self.fit_view_cb)
        self.job_tab_layout.addWidget(self.check_mode_cb)
        self.job_tab_layout.addWidget(self.autolevel_cb)
        self.job_tab_layout.addWidget(self.optional_stop_cb)
        self.job_tab_layout.addWidget(self.block_delete_cb)
        self.job_tab_layout.addWidget(self.single_block_cb)
        sim_row = QtWidgets.QHBoxLayout()
        sim_row.addWidget(self.sim_button)
        sim_row.addWidget(self.view3d_button)
        self.job_tab_layout.addLayout(sim_row)
        self.job_tab_layout.addWidget(self.save_levelled_button)
        # the connection section, then the web pendant; the Reset | Connect row stays at the bottom of the tab
        self.job_tab_layout.addWidget(FCLabel(_("Connection"), bold=True))
        self.job_tab_layout.addWidget(self.connect_frame)
        self.job_tab_layout.addWidget(self.pendant_section)
        self.job_tab_layout.addStretch(1)
        self.job_tab_layout.addLayout(ctrl_h_lay)

        # ## Reset Tool
        self.reset_button = FCButton(_("Reset Tool"), bold=True)
        self.reset_button.setIcon(icon_or_legacy(self.app, 'reset', 32, '/reset32.png'))
        self.reset_button.setToolTip(
            _("Will reset the tool parameters.")
        )
        self.tools_box.addWidget(self.reset_button)

    def confirmation_message(self, accepted, minval, maxval):
        if accepted is False:
            self.app.inform[str, bool].emit('[WARNING_NOTCL] %s: [%.*f, %.*f]' % (_("Edited value is out of range"),
                                                                                  self.decimals,
                                                                                  minval,
                                                                                  self.decimals,
                                                                                  maxval), False)
        else:
            self.app.inform[str, bool].emit('[success] %s' % _("Edited value is within limits."), False)

    def confirmation_message_int(self, accepted, minval, maxval):
        if accepted is False:
            self.app.inform[str, bool].emit('[WARNING_NOTCL] %s: [%d, %d]' %
                                            (_("Edited value is out of range"), minval, maxval), False)
        else:
            self.app.inform[str, bool].emit('[success] %s' % _("Edited value is within limits."), False)
