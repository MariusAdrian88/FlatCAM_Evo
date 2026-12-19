
from PyQt6 import QtWidgets, QtCore, QtGui    # noqa
from PyQt6.QtCore import Qt     # noqa

from appGUI.GUIElements import FCButton, FCCheckBox, FCComboBox, FCFrame, FCLabel, FCSpinner, GLay

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


class AutomationUI:
    pluginName = _("Automation")

    def __init__(self, layout, app):
        self.app = app
        self.layout = layout
        self.layout.setContentsMargins(2, 2, 2, 2)

        self.tools_frame = QtWidgets.QFrame()
        self.tools_frame.setContentsMargins(0, 0, 0, 0)
        self.layout.addWidget(self.tools_frame)

        self.tools_box = QtWidgets.QVBoxLayout()
        self.tools_box.setContentsMargins(0, 0, 0, 0)
        self.tools_box.setSpacing(3)
        self.tools_frame.setLayout(self.tools_box)

        resource = getattr(self.app, 'resource_location', '')
        resource = resource if isinstance(resource, str) else ''
        self.mcp_start_icon = QtGui.QIcon(resource + '/mcp_start64.png') if resource else QtGui.QIcon()
        self.mcp_stop_icon = QtGui.QIcon(resource + '/mcp_stop64.png') if resource else QtGui.QIcon()
        app_instance = QtWidgets.QApplication.instance()
        style = app_instance.style() if app_instance is not None else None

        title_row = QtWidgets.QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(3)
        self.title_label = FCLabel(_("Automation"), size=16, bold=True)
        title_row.addWidget(self.title_label)
        self.info_button = FCButton()
        if style is not None:
            self.info_button.setIcon(style.standardIcon(
                QtWidgets.QStyle.StandardPixmap.SP_MessageBoxInformation))
        self.info_button.setIconSize(QtCore.QSize(16, 16))
        self.info_button.setAccessibleName(_("Automation status"))
        self.info_button.setAccessibleDescription(_("Click to change the MCP port while MCP is stopped."))
        self.info_button.setToolTip(_("Automation status"))
        self.info_button.setFixedSize(22, 22)
        title_row.addWidget(self.info_button)
        title_row.addStretch(1)
        self.tools_box.addLayout(title_row)

        mcp_row = QtWidgets.QHBoxLayout()
        mcp_row.setContentsMargins(0, 0, 0, 0)
        mcp_row.setSpacing(3)
        self.mcp_button = FCButton(_("Start MCP"))
        self.mcp_button.setIcon(self.mcp_start_icon)
        self.mcp_button.setIconSize(QtCore.QSize(16, 16))
        self.mcp_button.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                      QtWidgets.QSizePolicy.Policy.Preferred)
        self.mcp_button.setToolTip(_("Start or stop the MCP server."))
        mcp_row.addWidget(self.mcp_button, stretch=1)
        self.copy_ai_button = FCButton()
        copy_icon = QtGui.QIcon(resource + '/copy16.png') if resource else QtGui.QIcon()
        if copy_icon.isNull() and style is not None:
            copy_icon = style.standardIcon(QtWidgets.QStyle.StandardPixmap.SP_DialogSaveButton)
        self.copy_ai_button.setIcon(copy_icon)
        self.copy_ai_button.setIconSize(QtCore.QSize(16, 16))
        self.copy_ai_button.setAccessibleName(_("Copy AI Setup Instructions"))
        self.copy_ai_button.setToolTip(_(
            "Copy AI Setup Instructions — warning: this copies a secret bearer token. "
            "Anyone who can see the clipboard or the chat can use it while MCP is running."))
        self.copy_ai_button.setEnabled(False)
        mcp_row.addWidget(self.copy_ai_button)
        self.tools_box.addLayout(mcp_row)

        profile_row = QtWidgets.QHBoxLayout()
        profile_label = FCLabel(_("MCP profile"))
        profile_label.setToolTip(_("Full lists all available tools. Compact discovers tools on demand."))
        self.mcp_profile_combo = FCComboBox()
        self.mcp_profile_combo.setToolTip(profile_label.toolTip())
        self.mcp_profile_combo.addItem(_("Full"), 'full')
        self.mcp_profile_combo.addItem(_("Compact"), 'compact')
        profile_row.addWidget(profile_label)
        profile_row.addWidget(self.mcp_profile_combo, stretch=1)
        self.tools_box.addLayout(profile_row)

        # Playback Frame
        self.playback_label = FCLabel('%s' % _("Playback"), color='blue', bold=True)
        self.playback_label.setToolTip(_("How external batches are played back, and how the panel follows them."))
        self.tools_box.addWidget(self.playback_label)
        playback_frame = FCFrame()
        self.tools_box.addWidget(playback_frame)
        playback = GLay(v_spacing=5, h_spacing=3, c_stretch=[1, 1])
        playback_frame.setLayout(playback)

        self.mode_label = FCLabel('%s' % _("Mode"))
        self.mode_label.setToolTip(
            _("How external batches are played back:\n"
              "- Live - operations run as they arrive\n"
              "- Animated - operations run step by step at the Interval\n"
              "- Instant - the whole batch runs at once")
        )
        self.mode_combo = FCComboBox()
        self.mode_combo.setToolTip(self.mode_label.toolTip())
        for text, data in ((_('Live'), 'live'), (_('Animated'), 'animated'), (_('Instant'), 'instant')):
            self.mode_combo.addItem(text, data)
        playback.addWidget(self.mode_label, 0, 0)

        self.interval_label = FCLabel('%s' % _("Interval"))
        self.interval_label.setToolTip(_("Delay between operations in Animated mode, in milliseconds."))
        self.speed_spin = FCSpinner(suffix="ms")
        self.speed_spin.setRange(0, 120000)
        self.speed_spin.setSingleStep(10)
        self.speed_spin.setValue(250)
        self.speed_spin.setToolTip(self.interval_label.toolTip())
        playback.addWidget(self.interval_label, 0, 1)
        playback.addWidget(self.mode_combo, 2, 0)
        playback.addWidget(self.speed_spin, 2, 1)

        buttons = QtWidgets.QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(3)
        self.pause_button = FCButton(_("Pause"))
        self.pause_button.setToolTip(_("Pause the animated playback."))
        self.step_button = FCButton(_("Step"))
        self.step_button.setToolTip(_("Run one operation of the animated playback."))
        self.stop_button = FCButton(_("Stop"))
        self.stop_button.setToolTip(_("Stop the playback."))
        for button in (self.pause_button, self.step_button, self.stop_button):
            buttons.addWidget(button)
        playback.addLayout(buttons, 4, 0, 1, 2)

        self.highlight_cb = FCCheckBox(_("Highlights"))
        self.highlight_cb.setToolTip(_("Highlight the object or area an operation touches."))
        self.highlight_cb.setChecked(True)
        playback.addWidget(self.highlight_cb, 6, 0, 1, 2)
        self.follow_cb = FCCheckBox(_("Follow the AI view"))
        self.follow_cb.setToolTip(_("Move the canvas view to follow the operations."))
        playback.addWidget(self.follow_cb, 8, 0, 1, 2)
        self.outline_cb = FCCheckBox(_("Outline inspected area"))
        self.outline_cb.setToolTip(_("Draw the outline of the inspected area on the canvas."))
        playback.addWidget(self.outline_cb, 10, 0, 1, 2)
        self.grouped_cb = FCCheckBox(_("Grouped undo (one undo step)"))
        self.grouped_cb.setToolTip(_("Apply a batch as one undo step."))
        self.grouped_cb.setChecked(True)
        playback.addWidget(self.grouped_cb, 12, 0, 1, 2)

        # Session Frame
        self.session_label = FCLabel('%s' % _("Session"), color='red', bold=True)
        self.session_label.setToolTip(_("Accept or roll back the current automation session."))
        self.tools_box.addWidget(self.session_label)
        session_frame = FCFrame()
        self.tools_box.addWidget(session_frame)
        session_grid = GLay(v_spacing=5, h_spacing=3, c_stretch=[1, 1])
        session_frame.setLayout(session_grid)

        self.accept_button = FCButton(_("Accept"), bold=True)
        self.accept_button.setToolTip(_("Accept the pending session and keep its changes."))
        self.rollback_button = FCButton(_("Rollback"))
        self.rollback_button.setToolTip(_("Roll back the pending session and discard its changes."))
        session_grid.addWidget(self.accept_button, 0, 0)
        session_grid.addWidget(self.rollback_button, 0, 1)

        self.progress_bar = QtWidgets.QProgressBar()
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        self.progress_bar.setToolTip(_("Progress of the current session."))
        session_grid.addWidget(self.progress_bar, 2, 0, 1, 2)

        self.error_label = QtWidgets.QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        session_grid.addWidget(self.error_label, 4, 0, 1, 2)

        self.activity_list = QtWidgets.QListWidget()
        self.activity_list.setMinimumHeight(90)
        self.activity_list.setToolTip(_("Operations reported by the automation session."))
        session_grid.addWidget(self.activity_list, 6, 0, 1, 2)

        self.capture_label = QtWidgets.QLabel(_("No capture yet"))
        self.capture_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.capture_label.setToolTip(_("Latest capture from the automation session."))
        session_grid.addWidget(self.capture_label, 8, 0, 1, 2)

        # External Permissions Frame
        self.permissions_label = FCLabel('%s' % _("External permissions"), color='darkorange', bold=True)
        self.permissions_label.setToolTip(_("What an external (MCP) client is allowed to do."))
        self.tools_box.addWidget(self.permissions_label)
        permissions_frame = FCFrame()
        self.tools_box.addWidget(permissions_frame)
        permissions_grid = GLay(v_spacing=5, h_spacing=3)
        permissions_frame.setLayout(permissions_grid)

        self.inspect_cb = FCCheckBox(_("Inspection"))
        self.inspect_cb.setToolTip(_("Allow the external client to inspect the project."))
        permissions_grid.addWidget(self.inspect_cb, 0, 0)
        self.capture_cb = FCCheckBox(_("Capture"))
        self.capture_cb.setToolTip(_("Allow the external client to capture canvas images."))
        permissions_grid.addWidget(self.capture_cb, 0, 1)
        self.create_cb = FCCheckBox(_("Creation"))
        self.create_cb.setToolTip(_("Allow the external client to create objects and shapes."))
        permissions_grid.addWidget(self.create_cb, 2, 0)
        self.modify_cb = FCCheckBox(_("Modification"))
        self.modify_cb.setToolTip(_("Allow the external client to modify objects and shapes."))
        permissions_grid.addWidget(self.modify_cb, 2, 1)
        self.remove_shape_cb = FCCheckBox(_("Shape removal"))
        self.remove_shape_cb.setToolTip(_("Allow the external client to remove shapes."))
        permissions_grid.addWidget(self.remove_shape_cb, 4, 0)
        self.delete_object_cb = FCCheckBox(_("Object deletion"))
        self.delete_object_cb.setToolTip(_("Allow the external client to delete objects."))
        permissions_grid.addWidget(self.delete_object_cb, 4, 1)
        self.save_file_cb = FCCheckBox(_("File saving"))
        self.save_file_cb.setToolTip(_("Allow the external client to save files."))
        permissions_grid.addWidget(self.save_file_cb, 6, 0)
        self.read_file_cb = FCCheckBox(_("File reading"))
        self.read_file_cb.setToolTip(_("Allow the external client to read files."))
        permissions_grid.addWidget(self.read_file_cb, 6, 1)
        self.manage_project_cb = FCCheckBox(_("Project management"))
        self.manage_project_cb.setToolTip(_("Allow the external client to manage the project."))
        permissions_grid.addWidget(self.manage_project_cb, 8, 0)
        self.settings_cb = FCCheckBox(_("Session settings"))
        self.settings_cb.setToolTip(_("Allow the external client to change session settings."))
        permissions_grid.addWidget(self.settings_cb, 8, 1)
        self.machine_cb = FCCheckBox(_("Machine control"))
        self.machine_cb.setToolTip(_("Confirm each sender action locally. Hold and stop take effect immediately."))
        permissions_grid.addWidget(self.machine_cb, 9, 0, 1, 2)

        # Object Frame
        self.object_label = FCLabel('%s' % _("Object"), color='green', bold=True)
        self.object_label.setToolTip(_("Object that will be deleted or saved to a file."))
        self.tools_box.addWidget(self.object_label)
        object_frame = FCFrame()
        self.tools_box.addWidget(object_frame)
        object_grid = GLay(v_spacing=5, h_spacing=3, c_stretch=[1, 1])
        object_frame.setLayout(object_grid)

        self.object_combo = FCComboBox()
        self.object_combo.setToolTip(_("The object to delete or save."))
        self.object_combo.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        object_grid.addWidget(self.object_combo, 0, 0, 1, 2)
        self.delete_button = FCButton(_("Delete object…"))
        self.delete_button.setToolTip(_("Delete the selected object."))
        object_grid.addWidget(self.delete_button, 2, 0)
        self.save_button = FCButton(_("Save file…"))
        self.save_button.setToolTip(_("Save the selected object to a file."))
        object_grid.addWidget(self.save_button, 2, 1)

        # Local Replay Permissions Frame
        self.replay_label = FCLabel('%s' % _("Local replay permissions"), color='teal', bold=True)
        self.replay_label.setToolTip(_("Permissions granted to a local replay in this panel."))
        self.tools_box.addWidget(self.replay_label)
        replay_frame = FCFrame()
        self.tools_box.addWidget(replay_frame)
        replay_grid = GLay(v_spacing=5, h_spacing=3)
        replay_frame.setLayout(replay_grid)

        self.replay_permissions = {}
        replay_checks = {}
        for key, label in (('create', _("Creation")), ('modify', _("Modification")),
                           ('remove_shape', _("Shape removal")), ('capture', _("Capture"))):
            checkbox = FCCheckBox(label)
            checkbox.setToolTip(_("Allow this permission for local replay."))
            self.replay_permissions[key] = checkbox
            replay_checks[key] = checkbox
        replay_grid.addWidget(replay_checks['create'], 0, 0)
        replay_grid.addWidget(replay_checks['modify'], 0, 1)
        replay_grid.addWidget(replay_checks['remove_shape'], 2, 0)
        replay_grid.addWidget(replay_checks['capture'], 2, 1)

        self.recording_button = FCButton(_("Record"))
        self.recording_button.setToolTip(_("Record this entire session, including completed operations."))
        replay_grid.addWidget(self.recording_button, 4, 0, 1, 2)
        self.save_recording_button = FCButton(_("Save recording"))
        self.save_recording_button.setToolTip(_("Save the recorded session to a file."))
        replay_grid.addWidget(self.save_recording_button, 6, 0, 1, 2)
        self.replay_button = FCButton(_("Replay"))
        self.replay_button.setToolTip(_("Replay the recorded session."))
        replay_grid.addWidget(self.replay_button, 8, 0, 1, 2)
        self.back_button = FCButton(_("Step back"))
        self.back_button.setToolTip(_("Step back one replayed operation."))
        replay_grid.addWidget(self.back_button, 10, 0, 1, 2)

        self.tools_box.addStretch()
