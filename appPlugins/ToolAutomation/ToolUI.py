
from PyQt6 import QtWidgets, QtCore, QtGui    # noqa
from PyQt6.QtCore import Qt     # noqa

from appGUI.GUIElements import FCLabel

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
        self.title_label = FCLabel(_("Automation"), bold=True)
        title_row.addWidget(self.title_label)
        self.info_button = QtWidgets.QPushButton()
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
        self.mcp_button = QtWidgets.QPushButton(_("Start MCP"))
        self.mcp_button.setIcon(self.mcp_start_icon)
        self.mcp_button.setIconSize(QtCore.QSize(16, 16))
        self.mcp_button.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                                      QtWidgets.QSizePolicy.Policy.Preferred)
        mcp_row.addWidget(self.mcp_button, stretch=1)
        self.copy_ai_button = QtWidgets.QPushButton()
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

        self.mode_combo = QtWidgets.QComboBox()
        for text, data in ((_('Live'), 'live'), (_('Animated'), 'animated'), (_('Instant'), 'instant')):
            self.mode_combo.addItem(text, data)

        self.speed_spin = QtWidgets.QSpinBox()
        self.speed_spin.setRange(0, 120000)
        self.speed_spin.setSingleStep(10)
        self.speed_spin.setValue(250)
        self.speed_spin.setSuffix(" ms")
        playback = QtWidgets.QGridLayout()
        playback.setHorizontalSpacing(4)
        playback.setVerticalSpacing(1)
        playback.addWidget(QtWidgets.QLabel(_("Mode")), 0, 0)
        playback.addWidget(QtWidgets.QLabel(_("Interval")), 0, 1)
        playback.addWidget(self.mode_combo, 1, 0)
        playback.addWidget(self.speed_spin, 1, 1)
        playback.setColumnStretch(0, 1)
        playback.setColumnStretch(1, 1)
        self.tools_box.addLayout(playback)

        buttons = QtWidgets.QHBoxLayout()
        self.pause_button = QtWidgets.QPushButton(_("Pause"))
        self.step_button = QtWidgets.QPushButton(_("Step"))
        self.stop_button = QtWidgets.QPushButton(_("Stop"))
        for button in (self.pause_button, self.step_button, self.stop_button):
            buttons.addWidget(button)
        self.tools_box.addLayout(buttons)

        self.highlight_cb = QtWidgets.QCheckBox(_("Highlights"))
        self.highlight_cb.setChecked(True)
        self.tools_box.addWidget(self.highlight_cb)
        self.follow_cb = QtWidgets.QCheckBox(_("Follow the AI view"))
        self.tools_box.addWidget(self.follow_cb)
        self.outline_cb = QtWidgets.QCheckBox(_("Outline inspected area"))
        self.tools_box.addWidget(self.outline_cb)
        self.grouped_cb = QtWidgets.QCheckBox(_("Grouped undo (one undo step)"))
        self.grouped_cb.setChecked(True)
        self.tools_box.addWidget(self.grouped_cb)

        accept_row = QtWidgets.QHBoxLayout()
        self.accept_button = QtWidgets.QPushButton(_("Accept"))
        self.rollback_button = QtWidgets.QPushButton(_("Rollback"))
        accept_row.addWidget(self.accept_button)
        accept_row.addWidget(self.rollback_button)
        self.tools_box.addLayout(accept_row)

        self.progress_bar = QtWidgets.QProgressBar()
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        self.tools_box.addWidget(self.progress_bar)

        self.error_label = QtWidgets.QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        self.tools_box.addWidget(self.error_label)

        self.activity_list = QtWidgets.QListWidget()
        self.activity_list.setMinimumHeight(90)
        self.tools_box.addWidget(self.activity_list)

        self.capture_label = QtWidgets.QLabel(_("No capture yet"))
        self.capture_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.tools_box.addWidget(self.capture_label)

        self.tools_box.addWidget(FCLabel(_("External permissions"), bold=True))
        self.inspect_cb = QtWidgets.QCheckBox(_("Inspection"))
        self.capture_cb = QtWidgets.QCheckBox(_("Capture"))
        self.create_cb = QtWidgets.QCheckBox(_("Creation"))
        self.modify_cb = QtWidgets.QCheckBox(_("Modification"))
        self.remove_shape_cb = QtWidgets.QCheckBox(_("Shape removal"))
        self.delete_object_cb = QtWidgets.QCheckBox(_("Object deletion"))
        self.save_file_cb = QtWidgets.QCheckBox(_("File saving"))
        for checkbox in (self.inspect_cb, self.capture_cb, self.create_cb, self.modify_cb,
                         self.remove_shape_cb, self.delete_object_cb, self.save_file_cb):
            self.tools_box.addWidget(checkbox)

        self.object_combo = QtWidgets.QComboBox()
        self.object_combo.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.tools_box.addWidget(self.object_combo)
        object_row = QtWidgets.QHBoxLayout()
        self.delete_button = QtWidgets.QPushButton(_("Delete object…"))
        self.save_button = QtWidgets.QPushButton(_("Save file…"))
        object_row.addWidget(self.delete_button)
        object_row.addWidget(self.save_button)
        self.tools_box.addLayout(object_row)

        self.tools_box.addWidget(FCLabel(_("Local replay permissions"), bold=True))
        self.replay_permissions = {}
        for key, label in (('create', _("Creation")), ('modify', _("Modification")),
                           ('remove_shape', _("Shape removal")), ('capture', _("Capture"))):
            checkbox = QtWidgets.QCheckBox(label)
            self.replay_permissions[key] = checkbox
            self.tools_box.addWidget(checkbox)
        self.recording_button = QtWidgets.QPushButton(_("Record"))
        self.recording_button.setToolTip(_("Record this entire session, including completed operations."))
        self.save_recording_button = QtWidgets.QPushButton(_("Save recording"))
        self.replay_button = QtWidgets.QPushButton(_("Replay"))
        self.back_button = QtWidgets.QPushButton(_("Step back"))
        for button in (self.recording_button, self.save_recording_button, self.replay_button, self.back_button):
            self.tools_box.addWidget(button)

        self.tools_box.addStretch()
