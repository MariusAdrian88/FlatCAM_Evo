
import sys

from PyQt6.QtCore import QSettings, Qt, pyqtSignal
from PyQt6.QtGui import QFontDatabase

from appGUI.GUIElements import RadioSet, FCSpinner, FCCheckBox, FCComboBox, FCButton, OptionalInputSection, \
    FCDoubleSpinner, FCLabel, GLay, RadioSetDefaults, FCFrame, FCComboBox2, FCEntry, FCMicronSpinner, FCTextArea
from appGUI.preferences.OptionsGroupUI import OptionsGroupUI
from appDatabase import _database_option

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


# https://www.w3schools.com/colors/colors_names.asp
# Colors names
class UpdateSourceCombo(FCComboBox):
    """Combo that stores the provider key ("github"/"digi") instead of the shown text."""

    def get_value(self):
        return str(self.currentData() or "github")

    def set_value(self, val):
        idx = self.findData(str(val))
        self.setCurrentIndex(idx if idx != -1 else 0)


class GraphicsRendererCombo(FCComboBox):
    """Store the renderer key independently of the translated label."""

    def get_value(self):
        return str(self.currentData() or "hardware")

    def set_value(self, val):
        idx = self.findData(str(val))
        self.setCurrentIndex(idx if idx != -1 else 0)


class TerminalFontCombo(FCComboBox):
    """Monospaced font families; the first entry (empty value) is the automatic choice."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.addItem(_("Automatic"), "")
        for family in QFontDatabase.families():
            if QFontDatabase.isFixedPitch(family):
                self.addItem(family, family)

    def get_value(self):
        return str(self.currentData() or "")

    def set_value(self, val):
        idx = self.findData(str(val or ""))
        self.setCurrentIndex(idx if idx != -1 else 0)


class AutomationInstructionsTextArea(FCTextArea):
    """Multiline instructions field of the Preferences form.

    A missing or non-text stored value shows as empty text. Typing emits textEdited (the edit signal the form
    tracks for line edits); a value written by the form does not.
    """

    textEdited = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._writing = False
        self.textChanged.connect(self._on_text_changed)

    def set_value(self, val):
        self._writing = True
        try:
            super().set_value(val if isinstance(val, str) else '')
        finally:
            self._writing = False

    def _on_text_changed(self):
        if not self._writing:
            self.textEdited.emit()


class GeneralAppPrefGroupUI(OptionsGroupUI):
    def __init__(self, app, parent=None):
        super(GeneralAppPrefGroupUI, self).__init__(self, parent=parent)

        self.setTitle(_("App Preferences"))
        self.decimals = app.decimals
        self.options = app.options

        # #############################################################################################################
        # Grid0 Frame
        # #############################################################################################################
        self.unitslabel = FCLabel('%s' % _("Units"), bold=True)
        tooltip = _("The units of new projects. To change the units of the open project, use Edit -> Convert Project Units.")
        self.unitslabel.setToolTip(tooltip)
        self.layout.addWidget(self.unitslabel)
        self.units_radio = RadioSet([{'label': _('Metric (mm)'), 'value': 'MM'},
                                     {'label': _('Imperial (in)'), 'value': 'IN'}])
        self.units_radio.setToolTip(tooltip)
        self.layout.addWidget(self.units_radio)

        grid0_frame = FCFrame()
        self.layout.addWidget(grid0_frame)

        grid0 = GLay(v_spacing=5, h_spacing=3)
        grid0_frame.setLayout(grid0)

        # Precision Metric
        self.precision_metric_label = FCLabel('%s:' % _('Dim. Precision'))
        self.precision_metric_label.setToolTip(
            _("The number of decimals used throughout the application.\n"
              "Any change here require an application restart.")
        )
        self.precision_metric_entry = FCSpinner()
        self.precision_metric_entry.set_range(2, 16)
        self.precision_metric_entry.setWrapping(True)

        grid0.addWidget(self.precision_metric_label, 2, 0)
        grid0.addWidget(self.precision_metric_entry, 2, 1)

        self.par_label = FCLabel('%s' % _("Parameters"), bold=True)
        self.layout.addWidget(self.par_label)

        # #############################################################################################################
        # Parameters
        # #############################################################################################################
        grid1_frame = FCFrame()
        self.layout.addWidget(grid1_frame)

        grid1 = GLay(v_spacing=5, h_spacing=3)
        grid1_frame.setLayout(grid1)

        self.graphics_renderer_label = FCLabel('%s:' % _("Graphics (restart required)"))
        self.graphics_renderer_combo = GraphicsRendererCombo()
        self.graphics_renderer_combo.addItem(_("Hardware (software fallback)"), "hardware")
        self.graphics_renderer_combo.addItem(_("Software only"), "software")
        tooltip = _("Hardware uses the graphics card, with software fallback if needed.\n"
                    "Software only uses the CPU for rendering.\n"
                    "Save and restart the application to apply this setting.")
        self.graphics_renderer_label.setToolTip(tooltip)
        self.graphics_renderer_combo.setToolTip(tooltip)
        grid1.addWidget(self.graphics_renderer_label, 0, 0)
        grid1.addWidget(self.graphics_renderer_combo, 0, 1, 1, 2)
        if sys.platform == 'darwin':
            self.graphics_renderer_label.hide()
            self.graphics_renderer_combo.hide()

        self.ge_comp_cb = FCCheckBox(_("Disable parallel shape processing"))
        self.ge_comp_cb.setToolTip(_("Process shapes synchronously instead of using parallel worker processes.\n"
                                     "This may improve compatibility but can reduce performance."))

        grid1.addWidget(self.ge_comp_cb, 1, 0, 1, 2)

        self.project_caching_cb = FCCheckBox(_("Project Caching"))
        self.project_caching_cb.setToolTip(_(
            "Keep prepared plot shapes in memory when switching projects for faster switching.\n"
            "Uses more RAM. Closing a project releases its cached shapes."))
        grid1.addWidget(self.project_caching_cb, 3, 0, 1, 2)

        self.svg_drill_detect_cb = FCCheckBox(_("SVG drill detection"))
        self.svg_drill_detect_cb.setToolTip(_(
            "At SVG import, white circles with a dark stroke (0.2 to 6 mm) become an Excellon object\n"
            "named '<svg name>_drills' and are left out of the imported object."))
        grid1.addWidget(self.svg_drill_detect_cb, 5, 0, 1, 2)

        self.pdf_circle_to_drill_cb = FCCheckBox(_("Circle to Drill"))
        self.pdf_circle_to_drill_cb.setToolTip(_(
            "At PDF import, circles of any colour become drills in an Excellon object.\n"
            "Keep the smallest circle at a shared centre or inside a larger circle.\n"
            "Circular outlines use the path diameter, without the line width.\n"
            "When disabled, only the existing white-hole detection is used."))
        grid1.addWidget(self.pdf_circle_to_drill_cb, 7, 0, 1, 2)

        # separator_line = QtWidgets.QFrame()
        # separator_line.setFrameShape(QtWidgets.QFrame.Shape.HLine)
        # separator_line.setFrameShadow(QtWidgets.QFrame.Shadow.Sunken)
        # grid0.addWidget(separator_line, 8, 0, 1, 2)

        # Worker Numbers
        self.worker_number_label = FCLabel('%s:' % _('Workers number'))
        self.worker_number_label.setToolTip(
            _("The number of Qthreads made available to the App.\n"
              "A bigger number may finish the jobs more quickly but\n"
              "depending on your computer speed, may make the App\n"
              "unresponsive. Can have a value between 2 and 32.\n"
              "Default value is 2.\n"
              "After change, it will be applied at next App start.")
        )
        self.worker_number_sb = FCSpinner()
        self.worker_number_sb.set_range(2, 32)

        grid1.addWidget(self.worker_number_label, 2, 0)
        grid1.addWidget(self.worker_number_sb, 2, 1)

        # Process Numbers
        self.process_number_label = FCLabel('%s:' % _('Process number'))
        self.process_number_label.setToolTip(
            _("The number of processes.\n"
              "A larger number may improve performance but it will require more memory.\n"
              "After change, it will be applied at next App start.")
        )
        self.process_number_sb = FCSpinner()
        self.process_number_sb.set_range(2, 32)

        grid1.addWidget(self.process_number_label, 4, 0)
        grid1.addWidget(self.process_number_sb, 4, 1)

        # Geometric tolerance
        tol_label = FCLabel('%s:' % _("Geo Tolerance"))
        tol_label.setToolTip(_(
            "This value can counter the effect of the Circle Steps\n"
            "parameter. Default value is 0.005.\n"
            "A lower value will increase the detail both in image\n"
            "and in Gcode for the circles, with a higher cost in\n"
            "performance. Higher value will provide more\n"
            "performance at the expense of level of detail."
        ))
        self.tol_entry = FCDoubleSpinner()
        self.tol_entry.setSingleStep(0.001)
        self.tol_entry.set_precision(6)

        grid1.addWidget(tol_label, 6, 0)
        grid1.addWidget(self.tol_entry, 6, 1)

        # Portability
        self.portability_cb = FCCheckBox('%s' % _('Portable app'))
        self.portability_cb.setToolTip(_("Choose if the application should run as portable.\n\n"
                                         "If Checked the application will run portable,\n"
                                         "which means that the preferences files will be saved\n"
                                         "in the application folder, in the config subfolder.\n"
                                         "Turning it on starts at Save; it waits for a restart only if the config\n"
                                         "folder keeps a different tools database.\n"
                                         "Turning it off starts after a restart."))

        grid1.addWidget(self.portability_cb, 8, 0, 1, 2)

        # Verbose Log
        self.verbose_label = FCLabel('%s:' % _('Verbose log'))
        self.verbose_label.setToolTip(_("Set the log level.\n"
                                        "Values:\n"
                                        "0 -> logging is disabled\n"
                                        "1 -> logging is done only in console\n"
                                        "2 -> verbose logging with messages in the Tcl Shell\n"
                                        "Require restart."))
        self.verbose_combo = FCComboBox2()
        self.verbose_combo.addItems(['0','1', '2'])

        grid1.addWidget(self.verbose_label, 10, 0)
        grid1.addWidget(self.verbose_combo, 10, 1)

        # Clearing accuracy (Paint, NCC, Geometry Editor Paint)
        clearing_error_label = FCLabel('%s:' % _("Clearing Error"))
        clearing_error_label.setToolTip(_(
            "Paint, NCC and the Paint of the Geometry Editor.\n"
            "The largest error of the arcs of the contour pass, in micrometers\n"
            "(metric project) or mils (inch project). The contour pass is the pass\n"
            "along the outline of the area, around the corners of the copper.\n"
            "A smaller value gives a more accurate contour and more segments (slower).\n"
            "A larger value gives fewer segments and a faster job.\n"
            "The inner passes do not use it: they follow the overlap.\n"
            "Zero uses the Circle Steps of the object."
        ))
        # Stored in micrometers, shown in micrometers or mils by the units of the project. A project load changes
        # options['units'] (and refreshes this field) before app.app_units: the options are read first.
        clearing_error_units = FCLabel('%s' % _("µm"))
        self.clearing_error_entry = FCMicronSpinner(
            units=lambda: app.options.get('units') or getattr(app, 'app_units', None) or 'MM',
            units_label=clearing_error_units)
        self.clearing_error_entry.setToolTip(clearing_error_label.toolTip())

        grid1.addWidget(clearing_error_label, 12, 0)
        grid1.addWidget(self.clearing_error_entry, 12, 1)
        grid1.addWidget(clearing_error_units, 12, 2)

        clearing_edge_label = FCLabel('%s:' % _("Clearing Edge"))
        clearing_edge_label.setToolTip(_(
            "How the contour pass keeps the Clearing Error at the corners of the copper:\n"
            "- Touch: the cutter touches the outline and can cut past it\n"
            "by up to the Clearing Error. The area is cleared fully.\n"
            "- Strict: the cutter never cuts past the outline. It can leave\n"
            "up to the Clearing Error of material along the outline (about 1.4\n"
            "times it in a right-angled corner of the area, more in a sharper one).\n"
            "The path simplification is not used: it could move a path into the copper.\n"
            "In both modes a slot or a neck exactly as wide as the cutter is cleared:\n"
            "the cutter touches both walls (it cuts 0.02 percent of its radius past them)."
        ))
        self.clearing_edge_radio = RadioSet([{'label': _('Touch'), 'value': 'touch'},
                                             {'label': _('Strict'), 'value': 'strict'}], compact=True)
        self.clearing_edge_radio.setToolTip(clearing_edge_label.toolTip())

        grid1.addWidget(clearing_edge_label, 14, 0)
        grid1.addWidget(self.clearing_edge_radio, 14, 1, 1, 2)

        # #############################################################################################################
        # Grid0 Frame
        # #############################################################################################################
        self.app_level_label = FCLabel('%s' % _("Application Level"), bold=True)
        self.app_level_label.setToolTip(_("Choose the default level of usage for FlatCAM.\n"
                                          "BASIC level -> reduced functionality, best for beginner's.\n"
                                          "ADVANCED level -> full functionality.\n\n"
                                          "The choice here will influence the parameters in\n"
                                          "the Selected Tab for all kinds of FlatCAM objects."))
        self.layout.addWidget(self.app_level_label)

        grid2_frame = FCFrame()
        self.layout.addWidget(grid2_frame)

        grid2 = GLay(v_spacing=5, h_spacing=3)
        grid2_frame.setLayout(grid2)

        # Application Level for FlatCAM
        self.app_level_radio = RadioSet([{'label': _('Beginner'), 'value': 'b'},
                                         {'label': _('Advanced'), 'value': 'a'}], compact=True)
        grid2.addWidget(self.app_level_radio, 2, 0, 1, 2)

        # #############################################################################################################
        # Grid3 Frame
        # #############################################################################################################
        # Languages for FlatCAM
        self.languagelabel = FCLabel('%s' % _("Languages"), bold=True)
        self.languagelabel.setToolTip(_("Set the language used throughout FlatCAM."))
        self.layout.addWidget(self.languagelabel)

        grid3_frame = FCFrame()
        self.layout.addWidget(grid3_frame)

        grid3 = GLay(v_spacing=5, h_spacing=3)
        grid3_frame.setLayout(grid3)

        self.language_combo = FCComboBox()
        self.language_combo.addItems(_database_option(app, "global_languages"))
        grid3.addWidget(self.language_combo, 0, 0, 1, 2)

        self.language_apply_btn = FCButton(_("Apply Language"))
        self.language_apply_btn.setToolTip(_("Set the language used throughout FlatCAM.\n"
                                             "The app will restart after click."))

        grid3.addWidget(self.language_apply_btn, 2, 0, 1, 2)

        # -----------------------------------------------------------
        # ----------- APPLICATION STARTUP SETTINGS ------------------
        # -----------------------------------------------------------

        self.startup_label = FCLabel('%s' % _("Startup Settings"), bold=True)
        self.layout.addWidget(self.startup_label)

        # #############################################################################################################
        # Grid4 Frame
        # #############################################################################################################
        grid4_frame = FCFrame()
        self.layout.addWidget(grid4_frame)

        grid4 = GLay(v_spacing=5, h_spacing=3)
        grid4_frame.setLayout(grid4)

        # Splash Screen
        self.splash_cb = FCCheckBox('%s' % _('Splash Screen'))
        self.splash_cb.setToolTip(
            _("Enable display of the splash screen at application startup.")
        )

        q_settings = QSettings("Open Source", "FlatCAM_EVO")
        if q_settings.value("splash_screen"):
            self.splash_cb.set_value(True)
        else:
            self.splash_cb.set_value(False)

        grid4.addWidget(self.splash_cb, 0, 0, 1, 2)

        self.welcome_cb = FCCheckBox(_('Show welcome screen on startup'))
        self.welcome_cb.setToolTip(_('Show the welcome screen on an interactive launch without files or commands.'))
        grid4.addWidget(self.welcome_cb, 1, 0, 1, 2)

        # Sys Tray Icon
        self.systray_cb = FCCheckBox('%s' % _('Sys Tray Icon'))
        self.systray_cb.setToolTip(
            _("Enable display of FlatCAM icon in Sys Tray.")
        )
        grid4.addWidget(self.systray_cb, 2, 0, 1, 2)

        # Shell StartUp CB
        self.shell_startup_cb = FCCheckBox(label='%s' % _('Show Shell'))
        self.shell_startup_cb.setToolTip(
            _("Check this box if you want the shell to\n"
              "start automatically at startup.")
        )

        grid4.addWidget(self.shell_startup_cb, 4, 0, 1, 2)

        # Project at StartUp CB
        self.project_startup_cb = FCCheckBox(label='%s' % _('Show Project'))
        self.project_startup_cb.setToolTip(
            _("Check this box if you want the project/selected/tool tab area to\n"
              "to be shown automatically at startup.")
        )
        grid4.addWidget(self.project_startup_cb, 6, 0, 1, 2)

        # Automatic Update Check CB
        self.version_check_cb = FCCheckBox(label='%s' % _('Check for updates automatically'))
        self.version_check_cb.setToolTip(
            _("Check for updates automatically at startup.\n"
              "Use Help > Check for Updates for a manual check.")
        )

        grid4.addWidget(self.version_check_cb, 8, 0, 1, 2)

        # Update source
        self.update_provider_label = FCLabel('%s:' % _('Update source'))
        self.update_provider_label.setToolTip(
            _("Where updates are downloaded from.\n"
              "GitHub: the GitHub Releases of the project (default).\n"
              "Digi (legacy): the former Digi public share.")
        )
        self.update_provider_combo = UpdateSourceCombo()
        self.update_provider_combo.addItem(_("GitHub"), "github")
        self.update_provider_combo.addItem(_("Digi (legacy)"), "digi")
        grid4.addWidget(self.update_provider_label, 9, 0)
        grid4.addWidget(self.update_provider_combo, 9, 1)

        # Legacy Digi share address
        self.legacy_update_url_label = FCLabel('%s:' % _('Digi share URL'))
        self.legacy_update_url_label.setToolTip(
            _("Address of the Digi public share used when the update source is Digi (legacy).")
        )
        self.legacy_update_url_entry = FCEntry()
        grid4.addWidget(self.legacy_update_url_label, 10, 0)
        grid4.addWidget(self.legacy_update_url_entry, 10, 1)

        # Prepare Update Files (legacy Digi publishing)
        self.prepare_update_files_btn = FCButton('%s' % _('Prepare Update Files (Digi Legacy)'))
        self.prepare_update_files_btn.setToolTip(
            _("Digi legacy: create local upload files for manual Digi publishing.\n"
              "GitHub releases are published separately.\n"
              "This does not upload or send credentials or application data.")
        )
        grid4.addWidget(self.prepare_update_files_btn, 11, 0, 1, 2)

        self.update_provider_combo.currentIndexChanged.connect(self.on_update_provider_changed)
        self.on_update_provider_changed()

        # Send Stats CB
        self.send_stats_cb = FCCheckBox(label='%s' % _('Send Statistics'))
        self.send_stats_cb.setToolTip(
            _("Check this box if you agree to send anonymous\n"
              "stats automatically at startup, to help improve FlatCAM.")
        )

        grid4.addWidget(self.send_stats_cb, 12, 0, 1, 2)

        # System Shell terminal font
        self.terminal_font_label = FCLabel('%s:' % _('Terminal font'))
        self.terminal_font_label.setToolTip(
            _("The monospaced font of the System Shell terminal.\n"
              "Automatic picks the first installed of JetBrains Mono, Cascadia Mono, Consolas and similar fonts.")
        )
        self.terminal_font_combo = TerminalFontCombo()
        grid4.addWidget(self.terminal_font_label, 13, 0)
        grid4.addWidget(self.terminal_font_combo, 13, 1)

        self.terminal_font_size_label = FCLabel('%s:' % _('Terminal font size'))
        self.terminal_font_size_label.setToolTip(_("The font size of the System Shell terminal, in points."))
        self.terminal_font_size_sp = FCSpinner()
        self.terminal_font_size_sp.set_range(6, 32)
        grid4.addWidget(self.terminal_font_size_label, 14, 0)
        grid4.addWidget(self.terminal_font_size_sp, 14, 1)

        # Save Settings
        self.save_label = FCLabel('%s' % _("Save Settings"), bold=True)
        self.layout.addWidget(self.save_label)

        # #############################################################################################################
        # Grid6 Frame
        # #############################################################################################################
        grid6_frame = FCFrame()
        self.layout.addWidget(grid6_frame)

        grid6 = GLay(v_spacing=5, h_spacing=3)
        grid6_frame.setLayout(grid6)

        # Save compressed project CB
        self.save_type_cb = FCCheckBox(_('Save Compressed Project'))
        self.save_type_cb.setToolTip(
            _("Whether to save a compressed or uncompressed project.\n"
              "When checked it will save a compressed FlatCAM project.")
        )

        grid6.addWidget(self.save_type_cb, 0, 0, 1, 2)

        # Project Zstandard Compression Level
        self.compress_spinner = FCSpinner()
        self.compress_spinner.set_range(1, 22)
        self.compress_label = FCLabel('%s:' % _('Compression'))
        self.compress_label.setToolTip(
            _("The Zstandard compression level used when saving\n"
              "a FlatCAM project. The default is 3.\n"
              "Higher value means better compression\n"
              "but require more RAM usage and more processing time.")
        )

        grid6.addWidget(self.compress_label, 2, 0)
        grid6.addWidget(self.compress_spinner, 2, 1)

        self.proj_ois = OptionalInputSection(self.save_type_cb, [self.compress_label, self.compress_spinner], True)

        self.pdf_param_label = FCLabel('%s' % _("Text to PDF parameters"), bold=True)
        self.pdf_param_label.setToolTip(
            _("Used when saving text in Code Editor or in FlatCAM Document objects.")
        )
        self.layout.addWidget(self.pdf_param_label)

        # #############################################################################################################
        # Grid7 Frame
        # #############################################################################################################
        grid7_frame = FCFrame()
        self.layout.addWidget(grid7_frame)

        grid7 = GLay(v_spacing=5, h_spacing=3)
        grid7_frame.setLayout(grid7)

        # Top Margin value
        self.tmargin_entry = FCDoubleSpinner()
        self.tmargin_entry.set_precision(self.decimals)
        self.tmargin_entry.set_range(0.0000, 10000.0000)

        self.tmargin_label = FCLabel('%s:' % _("Top Margin"))
        self.tmargin_label.setToolTip(
            _("Distance between text body and the top of the PDF file.")
        )

        grid7.addWidget(self.tmargin_label, 0, 0)
        grid7.addWidget(self.tmargin_entry, 0, 1)

        # Bottom Margin value
        self.bmargin_entry = FCDoubleSpinner()
        self.bmargin_entry.set_precision(self.decimals)
        self.bmargin_entry.set_range(0.0000, 10000.0000)

        self.bmargin_label = FCLabel('%s:' % _("Bottom Margin"))
        self.bmargin_label.setToolTip(
            _("Distance between text body and the bottom of the PDF file.")
        )

        grid7.addWidget(self.bmargin_label, 2, 0)
        grid7.addWidget(self.bmargin_entry, 2, 1)

        # Left Margin value
        self.lmargin_entry = FCDoubleSpinner()
        self.lmargin_entry.set_precision(self.decimals)
        self.lmargin_entry.set_range(0.0000, 10000.0000)

        self.lmargin_label = FCLabel('%s:' % _("Left Margin"))
        self.lmargin_label.setToolTip(
            _("Distance between text body and the left of the PDF file.")
        )

        grid7.addWidget(self.lmargin_label, 4, 0)
        grid7.addWidget(self.lmargin_entry, 4, 1)

        # Right Margin value
        self.rmargin_entry = FCDoubleSpinner()
        self.rmargin_entry.set_precision(self.decimals)
        self.rmargin_entry.set_range(0.0000, 10000.0000)

        self.rmargin_label = FCLabel('%s:' % _("Right Margin"))
        self.rmargin_label.setToolTip(
            _("Distance between text body and the right of the PDF file.")
        )

        grid7.addWidget(self.rmargin_label, 6, 0)
        grid7.addWidget(self.rmargin_entry, 6, 1)

        # Automation
        self.automation_label = FCLabel('%s' % _("Automation"), bold=True)
        self.layout.addWidget(self.automation_label)

        automation_frame = FCFrame()
        self.layout.addWidget(automation_frame)

        automation_grid = GLay(v_spacing=5, h_spacing=3)
        automation_frame.setLayout(automation_grid)

        tooltip = _("Your notes for an AI client. It gets them with the FlatCAM status, at most 1000 characters.\n"
                    "Leave empty to send nothing.")
        self.ai_instructions_label = FCLabel('%s:' % _('AI working instructions'))
        self.ai_instructions_label.setToolTip(tooltip)
        self.ai_instructions_label.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.ai_instructions_entry = AutomationInstructionsTextArea()
        self.ai_instructions_entry.setToolTip(tooltip)
        self.ai_instructions_entry.setMinimumHeight(64)
        self.ai_instructions_entry.setMaximumHeight(96)

        automation_grid.addWidget(self.ai_instructions_label, 0, 0)
        automation_grid.addWidget(self.ai_instructions_entry, 0, 1, 1, 2)

        # SVG Export
        self.svg_export_label = FCLabel('%s' % _("SVG Export"), bold=True)
        self.svg_export_label.setToolTip(_("Number formatting of the standard SVG export (File > Export SVG)."))
        self.layout.addWidget(self.svg_export_label)

        svg_export_frame = FCFrame()
        self.layout.addWidget(svg_export_frame)

        svg_export_grid = GLay(v_spacing=5, h_spacing=3)
        svg_export_frame.setLayout(svg_export_grid)

        tooltip = _("Decimals of the physical width and height of the exported SVG for a millimeter object.\n"
                    "LaserPecker Design Space reads more than two decimals incorrectly, so the default is 2.\n"
                    "Range: 0 to 10. Trailing zeros are removed.\n"
                    "Used also when 'Export SVG in millimeters' is checked.")
        self.svg_export_physical_mm_label = FCLabel('%s:' % _('Physical size decimals (mm)'))
        self.svg_export_physical_mm_label.setToolTip(tooltip)
        self.svg_export_physical_mm_sp = FCSpinner()
        self.svg_export_physical_mm_sp.set_range(0, 10)
        self.svg_export_physical_mm_sp.setToolTip(tooltip)

        svg_export_grid.addWidget(self.svg_export_physical_mm_label, 0, 0)
        svg_export_grid.addWidget(self.svg_export_physical_mm_sp, 0, 1)

        tooltip = _("Decimals of the physical width and height of the exported SVG for an inch object (default 4).\n"
                    "When 'Export SVG in millimeters' is checked, the physical size is converted to millimeters\n"
                    "and the millimeter value above is used instead.\n"
                    "Range: 0 to 10. Trailing zeros are removed.")
        self.svg_export_physical_in_label = FCLabel('%s:' % _('Physical size decimals (in)'))
        self.svg_export_physical_in_label.setToolTip(tooltip)
        self.svg_export_physical_in_sp = FCSpinner()
        self.svg_export_physical_in_sp.set_range(0, 10)
        self.svg_export_physical_in_sp.setToolTip(tooltip)

        svg_export_grid.addWidget(self.svg_export_physical_in_label, 1, 0)
        svg_export_grid.addWidget(self.svg_export_physical_in_sp, 1, 1)

        tooltip = _("Decimals of the viewBox, the coordinates and the stroke widths of the exported SVG\n"
                    "for a millimeter object (default 4).\n"
                    "Range: 0 to 10. Trailing zeros are removed.\n"
                    "Used also when 'Export SVG in millimeters' is checked.")
        self.svg_export_geometry_mm_label = FCLabel('%s:' % _('Geometry decimals (mm)'))
        self.svg_export_geometry_mm_label.setToolTip(tooltip)
        self.svg_export_geometry_mm_sp = FCSpinner()
        self.svg_export_geometry_mm_sp.set_range(0, 10)
        self.svg_export_geometry_mm_sp.setToolTip(tooltip)

        svg_export_grid.addWidget(self.svg_export_geometry_mm_label, 2, 0)
        svg_export_grid.addWidget(self.svg_export_geometry_mm_sp, 2, 1)

        tooltip = _("Decimals of the viewBox, the coordinates and the stroke widths of the exported SVG\n"
                    "for an inch object (default 5).\n"
                    "When 'Export SVG in millimeters' is checked, the whole export is in millimeters and\n"
                    "the millimeter value above is used instead.\n"
                    "Range: 0 to 10. Trailing zeros are removed.")
        self.svg_export_geometry_in_label = FCLabel('%s:' % _('Geometry decimals (in)'))
        self.svg_export_geometry_in_label.setToolTip(tooltip)
        self.svg_export_geometry_in_sp = FCSpinner()
        self.svg_export_geometry_in_sp.set_range(0, 10)
        self.svg_export_geometry_in_sp.setToolTip(tooltip)

        svg_export_grid.addWidget(self.svg_export_geometry_in_label, 3, 0)
        svg_export_grid.addWidget(self.svg_export_geometry_in_sp, 3, 1)

        self.svg_export_in_mm_cb = FCCheckBox(_('Export SVG in millimeters'))
        self.svg_export_in_mm_cb.setToolTip(_(
            "When checked, an inch object is exported entirely in millimeters: the physical size, the viewBox,\n"
            "every coordinate, radius and stroke width is converted (× 25.4) and rounded with the millimeter\n"
            "precisions above. The object itself is not changed.\n"
            "Unchecked (the default): the export stays in inches."))

        svg_export_grid.addWidget(self.svg_export_in_mm_cb, 4, 0, 1, 2)

        self.layout.addStretch()

        GLay.set_common_column_size([grid0, grid1, grid6, grid7, automation_grid, svg_export_grid], 0)

        if sys.platform != 'win32':
            self.portability_cb.hide()

        # splash screen button signal
        self.splash_cb.stateChanged.connect(self.on_splash_changed)

        # Monitor the checkbox from the Application Defaults Tab and show the TCL shell or not depending on it's value
        self.shell_startup_cb.clicked.connect(self.on_toggle_shell_from_settings)

        self.language_apply_btn.clicked.connect(lambda: fcTranslate.on_language_apply_click(app=self.app, restart=True))

    def on_update_provider_changed(self):
        # the Digi share URL and the Prepare Update Files button are used only by the Digi (legacy) source
        is_digi = self.update_provider_combo.get_value() == "digi"
        self.legacy_update_url_label.setVisible(is_digi)
        self.legacy_update_url_entry.setVisible(is_digi)
        self.prepare_update_files_btn.setVisible(is_digi)

    def on_toggle_shell_from_settings(self, state):
        """
        Toggle shell ui: if is visible close it, if it is closed then open it

        :return: None
        """

        # the group state: the Tcl tab behind the Messages tab is not visible
        if state is True:
            if not self.app.ui.dock_tabs.is_group_visible():
                self.app.ui.dock_tabs.set_group_visible(True)     # showing the group puts Messages in front
        elif self.app.ui.dock_tabs.is_group_visible():
            self.app.ui.dock_tabs.set_group_visible(False)

    @staticmethod
    def on_splash_changed(state):
        q_settings = QSettings("Open Source", "FlatCAM_EVO")
        q_settings.setValue('splash_screen', 1) if state else q_settings.setValue('splash_screen', 0)

        # This will write the setting to the platform specific storage.
        del q_settings
