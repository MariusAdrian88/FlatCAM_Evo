
from PyQt6 import QtGui, QtCore, QtWidgets
from PyQt6.QtCore import QSettings

import os
import re
import sys
from copy import deepcopy

from camlib import factory_fallback
from defaults import AppDefaults, is_project_key
from appCommon.units_registry import CONDITIONAL, convert_options
from appCommon.DataPath import copy_newer, data_path_from_env, is_portable, portable_dir, set_portable
from appCommon.Logging import configure_logging
from appCommon.IconTheme import app_icon
from appGUI.GUIElements import FCMessageBox
from appGUI.canvas_colors import CANVAS_DEFAULTS
from appGUI import shortcuts

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext

# '#RRGGBB' or '#RRGGBBAA'
_COLOR_RE = re.compile(r'#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?')

# Sender lengths and feeds that are stored in the units that a key names: {units key: option keys}
SENDER_UNIT_GROUPS = {
    'tools_grbl_toolchange_units': (
        'tools_grbl_toolchange_probe_distance', 'tools_grbl_toolchange_clearance', 'tools_grbl_toolchange_probe_feed',
        'tools_grbl_toolchange_xy_tolerance', 'tools_grbl_toolchange_thickness'),
    'tools_grbl_edge_units': (
        'tools_grbl_edge_distance', 'tools_grbl_edge_feed', 'tools_grbl_edge_pulloff', 'tools_grbl_edge_travelz'),
    'tools_camera_tolerance_units': ('tools_camera_verify_tolerance', 'tools_camera_view_tolerance'),
    'tools_camera_alignment_tolerance_units': ('tools_camera_alignment_tolerance',),
}
SENDER_UNITS_KEYS = {key: units_key for units_key, keys in SENDER_UNIT_GROUPS.items() for key in keys}


class PreferencesUIManager(QtCore.QObject):

    # the colours kept as '#RRGGBBAA': their alpha (the characters 7:9) is set with an alpha slider
    alpha_color_keys = ('gerber_plot_fill', 'gerber_plot_line', 'excellon_plot_fill', 'excellon_plot_line',
                        'cncjob_travel_fill', 'cncjob_travel_line', 'global_sel_fill', 'global_sel_line',
                        'global_alt_sel_fill', 'global_alt_sel_line',
                        'tools_dist_app_color_light', 'tools_dist_app_color_dark',
                        'tools_dist_editor_color_light', 'tools_dist_editor_color_dark')

    # the keys that the active machine profile sets: {key: note} and {key: profile value}. Replaced, never mutated.
    locked = {}
    locked_values = {}
    _lock_tips = {}
    _locked_drafts = {}

    def set_locked(self, keys_notes: dict, values: dict = None):
        """
        Lock the keys that the active machine profile sets: the widget is disabled, shows the profile value and has
        the note as tooltip, and a Preferences save does not write the key. An empty dict unlocks all keys and shows
        the stored values again.
        """
        previous = self.locked
        drafts = dict(self._locked_drafts)
        if self._shown_values is not None and keys_notes.keys() - previous.keys():
            edits = self._edited_values()
            for key in keys_notes.keys() & edits.keys():
                if key not in drafts or edits[key] != drafts[key][2]:
                    drafts[key] = (edits[key], self._shown_units, None)
        values = values or {}
        self.locked = dict(keys_notes)
        self.locked_values = {key: values[key] for key in keys_notes if key in values}
        tips = dict(self._lock_tips)
        for key in previous:
            if key not in self.locked and key in self.defaults_form_fields:
                widget = self.defaults_form_fields[key]
                widget.setEnabled(self.scope == 'defaults' or is_project_key(key))
                widget.setToolTip(tips.pop(key, ''))
                if key in drafts:
                    value, units, _ = drafts[key]
                    self._writing_form = True
                    try:
                        widget.set_value(self._draft_shown(key, value, units))
                    finally:
                        self._writing_form = False
                    drafts[key] = (value, units, widget.get_value())
                else:
                    # a waiting import shows its value, not the stored one; the unlock is no typed edit
                    waiting = self._defaults_draft is not None and (
                        key in self._defaults_draft or
                        (key in CONDITIONAL and CONDITIONAL[key][0] in self._defaults_draft))
                    self._writing_form = True
                    try:
                        self.defaults_write_form_field(key, defaults_dict=self._draft_source() if waiting else None)
                    finally:
                        self._writing_form = False
                    if self._shown_values is not None:
                        self._shown_values[key] = widget.get_value()
        for key, note in self.locked.items():
            if key not in self.defaults_form_fields:
                continue
            widget = self.defaults_form_fields[key]
            if key not in previous:
                tips[key] = widget.toolTip()
            widget.setEnabled(False)
            widget.setToolTip(note)
            if key in self.locked_values:
                widget.set_value(self.locked_values[key])
        self._lock_tips = tips
        self._locked_drafts = drafts

    def __init__(self, defaults: AppDefaults, data_path: str, ui, inform, options):
        """
        Class that control the Preferences window (appGUI/preferences/PreferencesWindow.py)

        :param defaults:    a dictionary storage where all the application settings are stored
        :param data_path:   a path to the file where all the preferences are stored for persistence
        :param ui:          reference to the MainGUI class which constructs the UI
        :param inform:      a pyqtSignal used to display information's in the StatusBar of the GUI
        :param options:     a dict holding the current defaults loaded in the application
        """
        super(PreferencesUIManager, self).__init__()

        self.defaults = defaults
        self.data_path = data_path
        self.ui = ui
        self.inform = inform
        self.ignore_tab_close_event = False
        self._defaults_draft = None
        self.scope = 'defaults'
        self._draft_baseline = {}
        self._resolving_edits = False
        self._writing_form = False

        # if Preferences are changed in the Edit -> Preferences tab the value will be set to True
        self.preferences_changed_flag = False

        # when adding entries here read the comments in the  method found below named:
        # def app_obj.new_object(self, kind, name, initialize, active=True, fit=True, plot=True)
        self.defaults_form_fields = {
            # General App
            "units_precision": self.ui.general_pref_form.general_app_group.precision_metric_entry,
            "global_default_units": self.ui.general_pref_form.general_app_group.units_radio,
            "global_graphic_engine_3d_no_mp": self.ui.general_pref_form.general_app_group.ge_comp_cb,
            "global_graphics_renderer": self.ui.general_pref_form.general_app_group.graphics_renderer_combo,
            "global_project_caching": self.ui.general_pref_form.general_app_group.project_caching_cb,
            "svg_drill_detect": self.ui.general_pref_form.general_app_group.svg_drill_detect_cb,
            "svg_export_physical_decimals_mm": self.ui.general_pref_form.general_app_group.svg_export_physical_mm_sp,
            "svg_export_physical_decimals_in": self.ui.general_pref_form.general_app_group.svg_export_physical_in_sp,
            "svg_export_geometry_decimals_mm": self.ui.general_pref_form.general_app_group.svg_export_geometry_mm_sp,
            "svg_export_geometry_decimals_in": self.ui.general_pref_form.general_app_group.svg_export_geometry_in_sp,
            "svg_export_in_mm": self.ui.general_pref_form.general_app_group.svg_export_in_mm_cb,
            "pdf_circle_to_drill": self.ui.general_pref_form.general_app_group.pdf_circle_to_drill_cb,
            "global_app_level": self.ui.general_pref_form.general_app_group.app_level_radio,
            "global_log_verbose": self.ui.general_pref_form.general_app_group.verbose_combo,
            "global_portable": self.ui.general_pref_form.general_app_group.portability_cb,

            "global_language_current": self.ui.general_pref_form.general_app_group.language_combo,

            "global_systray_icon": self.ui.general_pref_form.general_app_group.systray_cb,
            "global_shell_at_startup": self.ui.general_pref_form.general_app_group.shell_startup_cb,
            "global_project_at_startup": self.ui.general_pref_form.general_app_group.project_startup_cb,
            "global_welcome": self.ui.general_pref_form.general_app_group.welcome_cb,
            "terminal_font_family": self.ui.general_pref_form.general_app_group.terminal_font_combo,
            "terminal_font_size": self.ui.general_pref_form.general_app_group.terminal_font_size_sp,
            "global_version_check": self.ui.general_pref_form.general_app_group.version_check_cb,
            "global_update_provider": self.ui.general_pref_form.general_app_group.update_provider_combo,
            "global_legacy_update_url": self.ui.general_pref_form.general_app_group.legacy_update_url_entry,
            "global_send_stats": self.ui.general_pref_form.general_app_group.send_stats_cb,

            "global_worker_number": self.ui.general_pref_form.general_app_group.worker_number_sb,
            "global_process_number": self.ui.general_pref_form.general_app_group.process_number_sb,
            "global_tolerance": self.ui.general_pref_form.general_app_group.tol_entry,

            # the Keyboard Shortcuts page
            "global_shortcuts": self.ui.general_pref_form.general_shortcuts_group.shortcuts_editor,
            "tools_clearing_error": self.ui.general_pref_form.general_app_group.clearing_error_entry,
            "tools_clearing_edge": self.ui.general_pref_form.general_app_group.clearing_edge_radio,

            "global_compression_level": self.ui.general_pref_form.general_app_group.compress_spinner,
            "global_save_compressed": self.ui.general_pref_form.general_app_group.save_type_cb,

            "global_tpdf_tmargin": self.ui.general_pref_form.general_app_group.tmargin_entry,
            "global_tpdf_bmargin": self.ui.general_pref_form.general_app_group.bmargin_entry,
            "global_tpdf_lmargin": self.ui.general_pref_form.general_app_group.lmargin_entry,
            "global_tpdf_rmargin": self.ui.general_pref_form.general_app_group.rmargin_entry,

            # Automation
            "global_automation_ai_instructions": self.ui.general_pref_form.general_app_group.ai_instructions_entry,

            # General GUI Preferences
            "global_appearance": self.ui.general_pref_form.general_gui_group.appearance_radio,
            "global_styling": self.ui.general_pref_form.general_gui_group.styling_combo,
            **{'global_' + key: getattr(self.ui.general_pref_form.general_gui_group, key + '_entry')
               for key in CANVAS_DEFAULTS},
            "global_dim_text": self.ui.general_pref_form.general_gui_group.dim_text_cb,
            "global_custom_titlebar": self.ui.general_pref_form.general_gui_group.custom_titlebar_cb,
            "global_hamburger_menu": self.ui.general_pref_form.general_gui_group.hamburger_cb,
            "global_titlebar_file_menu": self.ui.general_pref_form.general_gui_group.file_menu_cb,
            "global_layout": self.ui.general_pref_form.general_gui_group.layout_combo,
            "global_hover_shape": self.ui.general_pref_form.general_gui_group.hover_cb,
            "global_joined_redraws": self.ui.general_pref_form.general_gui_group.joined_redraws_cb,
            "global_selection_shape": self.ui.general_pref_form.general_gui_group.selection_cb,
            "global_selection_shape_as_line": self.ui.general_pref_form.general_gui_group.selection_outline_cb,

            "global_sel_fill": self.ui.general_pref_form.general_gui_group.sf_color_entry,
            "global_sel_line": self.ui.general_pref_form.general_gui_group.sl_color_entry,
            "global_alt_sel_fill": self.ui.general_pref_form.general_gui_group.alt_sf_color_entry,
            "global_alt_sel_line": self.ui.general_pref_form.general_gui_group.alt_sl_color_entry,
            "global_draw_color": self.ui.general_pref_form.general_gui_group.draw_color_entry,
            "global_sel_draw_color": self.ui.general_pref_form.general_gui_group.sel_draw_color_entry,

            "global_proj_item_color_light": self.ui.general_pref_form.general_gui_group.proj_color_light_entry,
            "global_proj_item_dis_color_light": self.ui.general_pref_form.general_gui_group.proj_color_dis_light_entry,
            "global_proj_item_color_dark": self.ui.general_pref_form.general_gui_group.proj_color_dark_entry,
            "global_proj_item_dis_color_dark": self.ui.general_pref_form.general_gui_group.proj_color_dis_dark_entry,

            "global_icon_set": self.ui.general_pref_form.general_gui_group.icon_set_combo,
            "global_icon_color_light": self.ui.general_pref_form.general_gui_group.icon_color_light_entry,
            "global_icon_color_dark": self.ui.general_pref_form.general_gui_group.icon_color_dark_entry,
            "global_icon_secondary_light": self.ui.general_pref_form.general_gui_group.icon_secondary_light_entry,
            "global_icon_secondary_dark": self.ui.general_pref_form.general_gui_group.icon_secondary_dark_entry,

            "global_project_autohide": self.ui.general_pref_form.general_gui_group.project_autohide_cb,
            "global_object_autohide": self.ui.general_pref_form.general_gui_group.object_autohide_cb,
            "global_object_autoswitch": self.ui.general_pref_form.general_gui_group.object_autoswitch_cb,

            # General APP Settings
            "global_gridx": self.ui.general_pref_form.general_app_set_group.gridx_entry,
            "global_gridy": self.ui.general_pref_form.general_app_set_group.gridy_entry,
            "global_snap_max": self.ui.general_pref_form.general_app_set_group.snap_max_dist_entry,
            "global_workspace": self.ui.general_pref_form.general_app_set_group.workspace_cb,
            "global_workspaceT": self.ui.general_pref_form.general_app_set_group.wk_cb,
            "global_workspace_orientation": self.ui.general_pref_form.general_app_set_group.wk_orientation_radio,

            "global_axis_color": self.ui.general_pref_form.general_app_set_group.axis_color_entry,
            "global_axis_width": self.ui.general_pref_form.general_app_set_group.axis_width_entry,

            # Opt-in canvas grid options (issue #114)
            "global_grid_snap_sync": self.ui.general_pref_form.general_app_set_group.grid_snap_sync_cb,
            "global_grid_major_every": self.ui.general_pref_form.general_app_set_group.grid_major_every_spinner,
            "global_grid_contrast": self.ui.general_pref_form.general_app_set_group.grid_contrast_spinner,
            "global_grid_scaling_mode": self.ui.general_pref_form.general_app_set_group.grid_scaling_combo,
            "global_origin_marker": self.ui.general_pref_form.general_app_set_group.origin_marker_cb,
            "global_origin_stub_x_color": self.ui.general_pref_form.general_app_set_group.origin_stub_x_color_entry,
            "global_origin_stub_y_color": self.ui.general_pref_form.general_app_set_group.origin_stub_y_color_entry,
            "global_origin_stub_length": self.ui.general_pref_form.general_app_set_group.origin_stub_length_spinner,
            "global_origin_ring_radius": self.ui.general_pref_form.general_app_set_group.origin_ring_radius_spinner,
            "global_canvas_gradient": self.ui.general_pref_form.general_app_set_group.canvas_gradient_cb,
            "global_canvas_gradient_top_color": self.ui.general_pref_form.general_app_set_group.canvas_gradient_top_color_entry,
            "global_canvas_gradient_bottom_color": self.ui.general_pref_form.general_app_set_group.canvas_gradient_bottom_color_entry,

            "global_hud_position": self.ui.general_pref_form.general_app_set_group.hud_position_combo,
            "global_hud_text_color_enabled": self.ui.general_pref_form.general_app_set_group.hud_text_color_cb,
            "global_hud_text_color": self.ui.general_pref_form.general_app_set_group.hud_text_color_entry,
            "global_hud_bg_color": self.ui.general_pref_form.general_app_set_group.hud_bg_color_entry,
            "global_hud_offset": self.ui.general_pref_form.general_app_set_group.hud_offset_entry,

            "global_cursor_type": self.ui.general_pref_form.general_app_set_group.cursor_radio,
            "global_cursor_axis_markers": self.ui.general_pref_form.general_app_set_group.axis_markers_cb,
            "global_cursor_size": self.ui.general_pref_form.general_app_set_group.cursor_size_entry,
            "global_cursor_width": self.ui.general_pref_form.general_app_set_group.cursor_width_entry,
            "global_cursor_color_enabled": self.ui.general_pref_form.general_app_set_group.mouse_cursor_color_cb,
            "global_cursor_color": self.ui.general_pref_form.general_app_set_group.mouse_cursor_entry,
            "global_pan_button": self.ui.general_pref_form.general_app_set_group.pan_button_radio,
            "global_mselect_key": self.ui.general_pref_form.general_app_set_group.mselect_radio,
            "global_delete_confirmation": self.ui.general_pref_form.general_app_set_group.delete_conf_cb,
            "global_ask_save_on_exit": self.ui.general_pref_form.general_app_set_group.ask_save_exit_cb,
            "global_history_steps": self.ui.general_pref_form.general_app_set_group.history_steps_spinner,
            "global_history_memory_mb": self.ui.general_pref_form.general_app_set_group.history_memory_spinner,
            "global_allow_edit_in_project_tab": self.ui.general_pref_form.general_app_set_group.allow_edit_cb,
            "global_open_style": self.ui.general_pref_form.general_app_set_group.open_style_cb,
            "global_toggle_tooltips": self.ui.general_pref_form.general_app_set_group.toggle_tooltips_cb,

            "global_bookmarks_limit": self.ui.general_pref_form.general_app_set_group.bm_limit_spinner,
            "global_activity_icon": self.ui.general_pref_form.general_app_set_group.activity_combo,

            # Gerber General
            "gerber_plot": self.ui.gerber_pref_form.gerber_gen_group.plot_cb,
            "gerber_solid": self.ui.gerber_pref_form.gerber_gen_group.solid_cb,
            "gerber_multicolored": self.ui.gerber_pref_form.gerber_gen_group.multicolored_cb,
            "gerber_store_color_list": self.ui.gerber_pref_form.gerber_gen_group.store_colors_cb,
            "gerber_circle_steps": self.ui.gerber_pref_form.gerber_gen_group.circle_steps_entry,
            "gerber_circle_steps_mode": self.ui.gerber_pref_form.gerber_gen_group.circle_mode_radio,
            "gerber_circle_tolerance": self.ui.gerber_pref_form.gerber_gen_group.circle_tol_entry,
            "gerber_def_units": self.ui.gerber_pref_form.gerber_gen_group.gerber_units_radio,
            "gerber_def_zeros": self.ui.gerber_pref_form.gerber_gen_group.gerber_zeros_radio,
            "gerber_clean_apertures": self.ui.gerber_pref_form.gerber_gen_group.gerber_clean_cb,
            "gerber_extra_buffering": self.ui.gerber_pref_form.gerber_gen_group.gerber_extra_buffering,
            "gerber_plot_on_select": self.ui.gerber_pref_form.gerber_gen_group.gerber_plot_on_select_cb,
            "gerber_board_import_mode": self.ui.gerber_pref_form.gerber_gen_group.board_import_radio,
            "gerber_plot_fill": self.ui.gerber_pref_form.gerber_gen_group.fill_color_entry,
            "gerber_plot_line": self.ui.gerber_pref_form.gerber_gen_group.line_color_entry,
            "gerber_plot_line_enable": self.ui.gerber_pref_form.gerber_gen_group.enable_line_cb,

            # Gerber Options
            "gerber_noncoppermargin": self.ui.gerber_pref_form.gerber_opt_group.noncopper_margin_entry,
            "gerber_noncopperrounded": self.ui.gerber_pref_form.gerber_opt_group.noncopper_rounded_cb,
            "gerber_bboxmargin": self.ui.gerber_pref_form.gerber_opt_group.bbmargin_entry,
            "gerber_bboxrounded": self.ui.gerber_pref_form.gerber_opt_group.bbrounded_cb,

            # Gerber Advanced Options
            "gerber_aperture_display": self.ui.gerber_pref_form.gerber_adv_opt_group.aperture_table_visibility_cb,
            # "gerber_aperture_scale_factor": self.ui.gerber_pref_form.gerber_adv_opt_group.scale_aperture_entry,
            # "gerber_aperture_buffer_factor": self.ui.gerber_pref_form.gerber_adv_opt_group.buffer_aperture_entry,
            "gerber_follow": self.ui.gerber_pref_form.gerber_adv_opt_group.follow_cb,
            "gerber_buffering": self.ui.gerber_pref_form.gerber_adv_opt_group.buffering_radio,
            "gerber_delayed_buffering": self.ui.gerber_pref_form.gerber_adv_opt_group.delayed_buffer_cb,
            "gerber_simplification": self.ui.gerber_pref_form.gerber_adv_opt_group.simplify_cb,
            "gerber_simp_tolerance": self.ui.gerber_pref_form.gerber_adv_opt_group.simplification_tol_spinner,

            # Gerber Export
            "gerber_exp_units": self.ui.gerber_pref_form.gerber_exp_group.gerber_units_radio,
            "gerber_exp_integer": self.ui.gerber_pref_form.gerber_exp_group.format_whole_entry,
            "gerber_exp_decimals": self.ui.gerber_pref_form.gerber_exp_group.format_dec_entry,
            "gerber_exp_zeros": self.ui.gerber_pref_form.gerber_exp_group.zeros_radio,

            # Gerber Editor
            "gerber_editor_sel_limit": self.ui.gerber_pref_form.gerber_editor_group.sel_limit_entry,
            "gerber_editor_newcode": self.ui.gerber_pref_form.gerber_editor_group.addcode_entry,
            "gerber_editor_newsize": self.ui.gerber_pref_form.gerber_editor_group.addsize_entry,
            "gerber_editor_newtype": self.ui.gerber_pref_form.gerber_editor_group.addtype_combo,
            "gerber_editor_newdim": self.ui.gerber_pref_form.gerber_editor_group.adddim_entry,
            "gerber_editor_load": self.ui.gerber_pref_form.gerber_editor_group.load_combo,
            "gerber_editor_array_size": self.ui.gerber_pref_form.gerber_editor_group.grb_array_size_entry,
            "gerber_editor_lin_dir": self.ui.gerber_pref_form.gerber_editor_group.grb_axis_radio,
            "gerber_editor_lin_pitch": self.ui.gerber_pref_form.gerber_editor_group.grb_pitch_entry,
            "gerber_editor_lin_angle": self.ui.gerber_pref_form.gerber_editor_group.grb_angle_entry,
            "gerber_editor_circ_dir": self.ui.gerber_pref_form.gerber_editor_group.grb_circular_dir_radio,
            "gerber_editor_circ_angle":
                self.ui.gerber_pref_form.gerber_editor_group.grb_circular_angle_entry,
            "gerber_editor_scale_f": self.ui.gerber_pref_form.gerber_editor_group.grb_scale_entry,
            "gerber_editor_buff_f": self.ui.gerber_pref_form.gerber_editor_group.grb_buff_entry,
            "gerber_editor_ma_low": self.ui.gerber_pref_form.gerber_editor_group.grb_ma_low_entry,
            "gerber_editor_ma_high": self.ui.gerber_pref_form.gerber_editor_group.grb_ma_high_entry,

            # Excellon General
            "excellon_plot": self.ui.excellon_pref_form.excellon_gen_group.plot_cb,
            "excellon_circle_steps": self.ui.excellon_pref_form.excellon_gen_group.circle_steps_entry,
            "excellon_circle_steps_mode": self.ui.excellon_pref_form.excellon_gen_group.circle_mode_radio,
            "excellon_circle_tolerance": self.ui.excellon_pref_form.excellon_gen_group.circle_tol_entry,
            "excellon_solid": self.ui.excellon_pref_form.excellon_gen_group.solid_cb,
            "excellon_multicolored": self.ui.excellon_pref_form.excellon_gen_group.multicolored_cb,
            "excellon_merge_fuse_tools": self.ui.excellon_pref_form.excellon_gen_group.fuse_tools_cb,
            "excellon_format_upper_in":
                self.ui.excellon_pref_form.excellon_gen_group.excellon_format_upper_in_entry,
            "excellon_format_lower_in":
                self.ui.excellon_pref_form.excellon_gen_group.excellon_format_lower_in_entry,
            "excellon_format_upper_mm":
                self.ui.excellon_pref_form.excellon_gen_group.excellon_format_upper_mm_entry,
            "excellon_format_lower_mm":
                self.ui.excellon_pref_form.excellon_gen_group.excellon_format_lower_mm_entry,
            "excellon_zeros": self.ui.excellon_pref_form.excellon_gen_group.excellon_zeros_radio,
            "excellon_units": self.ui.excellon_pref_form.excellon_gen_group.excellon_units_radio,
            "excellon_update": self.ui.excellon_pref_form.excellon_gen_group.update_excellon_cb,
            "excellon_optimization_type": self.ui.excellon_pref_form.excellon_gen_group.excellon_optimization_combo,
            "excellon_search_time": self.ui.excellon_pref_form.excellon_gen_group.optimization_time_entry,
            "excellon_plot_fill": self.ui.excellon_pref_form.excellon_gen_group.fill_color_entry,
            "excellon_plot_line": self.ui.excellon_pref_form.excellon_gen_group.line_color_entry,

            # Excellon Options
            "excellon_drill_tooldia": self.ui.excellon_pref_form.excellon_opt_group.tooldia_entry,
            "excellon_slot_tooldia": self.ui.excellon_pref_form.excellon_opt_group.slot_tooldia_entry,

            # Excellon Advanced Options
            "excellon_tools_table_display": self.ui.excellon_pref_form.excellon_adv_opt_group.table_visibility_cb,
            "excellon_autoload_db":         self.ui.excellon_pref_form.excellon_adv_opt_group.autoload_db_cb,

            # Excellon Export
            "excellon_exp_units":       self.ui.excellon_pref_form.excellon_exp_group.excellon_units_radio,
            "excellon_exp_format":      self.ui.excellon_pref_form.excellon_exp_group.format_radio,
            "excellon_exp_integer":     self.ui.excellon_pref_form.excellon_exp_group.format_whole_entry,
            "excellon_exp_decimals":    self.ui.excellon_pref_form.excellon_exp_group.format_dec_entry,
            "excellon_exp_zeros":       self.ui.excellon_pref_form.excellon_exp_group.zeros_radio,
            "excellon_exp_slot_type":   self.ui.excellon_pref_form.excellon_exp_group.slot_type_radio,

            # Excellon Editor
            "excellon_editor_sel_limit":    self.ui.excellon_pref_form.excellon_editor_group.sel_limit_entry,
            "excellon_editor_newdia":       self.ui.excellon_pref_form.excellon_editor_group.addtool_entry,
            "excellon_editor_array_size":   self.ui.excellon_pref_form.excellon_editor_group.drill_array_size_entry,
            "excellon_editor_lin_dir":      self.ui.excellon_pref_form.excellon_editor_group.drill_axis_radio,
            "excellon_editor_lin_pitch":    self.ui.excellon_pref_form.excellon_editor_group.drill_pitch_entry,
            "excellon_editor_lin_angle":    self.ui.excellon_pref_form.excellon_editor_group.drill_angle_entry,
            "excellon_editor_circ_dir": self.ui.excellon_pref_form.excellon_editor_group.drill_circular_dir_radio,
            "excellon_editor_circ_angle":
                self.ui.excellon_pref_form.excellon_editor_group.drill_circular_angle_entry,
            # Excellon Slots
            "excellon_editor_slot_direction":
                self.ui.excellon_pref_form.excellon_editor_group.slot_direction_radio,
            "excellon_editor_slot_angle":
                self.ui.excellon_pref_form.excellon_editor_group.slot_angle_spinner,
            "excellon_editor_slot_length":
                self.ui.excellon_pref_form.excellon_editor_group.slot_length_entry,
            # Excellon Slots
            "excellon_editor_slot_array_size":
                self.ui.excellon_pref_form.excellon_editor_group.slot_array_size_entry,
            "excellon_editor_slot_lin_dir": self.ui.excellon_pref_form.excellon_editor_group.slot_array_axis_radio,
            "excellon_editor_slot_lin_pitch":
                self.ui.excellon_pref_form.excellon_editor_group.slot_array_pitch_entry,
            "excellon_editor_slot_lin_angle":
                self.ui.excellon_pref_form.excellon_editor_group.slot_array_angle_entry,
            "excellon_editor_slot_circ_dir":
                self.ui.excellon_pref_form.excellon_editor_group.slot_array_circular_dir_radio,
            "excellon_editor_slot_circ_angle":
                self.ui.excellon_pref_form.excellon_editor_group.slot_array_circular_angle_entry,

            # Geometry General
            "geometry_plot":                self.ui.geo_pref_form.geometry_gen_group.plot_cb,
            "geometry_multicolored":        self.ui.geo_pref_form.geometry_gen_group.multicolored_cb,
            "geometry_circle_steps":        self.ui.geo_pref_form.geometry_gen_group.circle_steps_entry,
            "geometry_circle_steps_mode":   self.ui.geo_pref_form.geometry_gen_group.circle_mode_radio,
            "geometry_circle_tolerance":    self.ui.geo_pref_form.geometry_gen_group.circle_tol_entry,
            "geometry_merge_fuse_tools":    self.ui.geo_pref_form.geometry_gen_group.fuse_tools_cb,
            "geometry_plot_line":           self.ui.geo_pref_form.geometry_gen_group.line_color_entry,

            # Geometry Options
            "geometry_seg_x":            self.ui.geo_pref_form.geometry_adv_opt_group.seg_x_entry,
            "geometry_seg_y":            self.ui.geo_pref_form.geometry_adv_opt_group.seg_y_entry,

            # Geometry Export
            "geometry_dxf_format":      self.ui.geo_pref_form.geometry_exp_group.dxf_format_combo,
            "geometry_dxf_layers":      self.ui.geo_pref_form.geometry_exp_group.dxf_layers_radio,
            "geometry_dxf_gerber_traces": self.ui.geo_pref_form.geometry_exp_group.dxf_traces_radio,
            "geometry_dxf_travel":      self.ui.geo_pref_form.geometry_exp_group.dxf_travel_cb,
            "geometry_dxf_arcs":        self.ui.geo_pref_form.geometry_exp_group.dxf_arcs_cb,
            "geometry_paths_only":      self.ui.geo_pref_form.geometry_exp_group.svg_paths_only_cb,

            # Geometry Editor
            "geometry_editor_sel_limit":        self.ui.geo_pref_form.geometry_editor_group.sel_limit_entry,
            "geometry_editor_milling_type":     self.ui.geo_pref_form.geometry_editor_group.milling_type_radio,

            # CNCJob General
            "cncjob_plot":              self.ui.cncjob_pref_form.cncjob_gen_group.plot_cb,

            "cncjob_tooldia":           self.ui.cncjob_pref_form.cncjob_gen_group.tooldia_entry,
            "cncjob_coords_type":       self.ui.cncjob_pref_form.cncjob_gen_group.coords_type_radio,
            "cncjob_coords_decimals":   self.ui.cncjob_pref_form.cncjob_gen_group.coords_dec_entry,
            "cncjob_fr_decimals":       self.ui.cncjob_pref_form.cncjob_gen_group.fr_dec_entry,
            "cncjob_steps_per_circle":  self.ui.cncjob_pref_form.cncjob_gen_group.steps_per_circle_entry,
            "cncjob_line_ending":       self.ui.cncjob_pref_form.cncjob_gen_group.line_ending_cb,
            "cncjob_atc":               self.ui.cncjob_pref_form.cncjob_gen_group.atc_cb,
            "cncjob_atc_external_xy":   self.ui.cncjob_pref_form.cncjob_gen_group.atc_external_xy_cb,
            "cncjob_plot_line":         self.ui.cncjob_pref_form.cncjob_gen_group.line_color_entry,
            "cncjob_plot_fill":         self.ui.cncjob_pref_form.cncjob_gen_group.fill_color_entry,
            "cncjob_travel_line":       self.ui.cncjob_pref_form.cncjob_gen_group.tline_color_entry,
            "cncjob_travel_fill":       self.ui.cncjob_pref_form.cncjob_gen_group.tfill_color_entry,

            # CNC Job Options
            "cncjob_plot_kind":         self.ui.cncjob_pref_form.cncjob_opt_group.cncplot_method_radio,
            "cncjob_annotation":        self.ui.cncjob_pref_form.cncjob_opt_group.annotation_cb,

            # CNC Job Advanced Options
            "cncjob_annotation_fontsize":   self.ui.cncjob_pref_form.cncjob_adv_opt_group.annotation_fontsize_sp,
            "cncjob_annotation_fontcolor": self.ui.cncjob_pref_form.cncjob_adv_opt_group.annotation_fontcolor_entry,
            "cncjob_sparse_annotations": self.ui.cncjob_pref_form.cncjob_adv_opt_group.sparse_annotations_cb,

            # CNC Job Preprocessors Options
            "cncjob_bed_max_x":     self.ui.cncjob_pref_form.cncjob_pp_group.bed_max_x_entry,
            "cncjob_bed_max_y":     self.ui.cncjob_pref_form.cncjob_pp_group.bed_max_y_entry,
            "cncjob_bed_offset_x":  self.ui.cncjob_pref_form.cncjob_pp_group.bed_offx_entry,
            "cncjob_bed_offset_y":  self.ui.cncjob_pref_form.cncjob_pp_group.bed_offy_entry,
            "cncjob_bed_skew_x":    self.ui.cncjob_pref_form.cncjob_pp_group.bed_skewx_entry,
            "cncjob_bed_skew_y":    self.ui.cncjob_pref_form.cncjob_pp_group.bed_skewy_entry,

            # CNC Job (GCode) Editor
            "cncjob_prepend":               self.ui.cncjob_pref_form.cncjob_editor_group.prepend_text,
            "cncjob_append":                self.ui.cncjob_pref_form.cncjob_editor_group.append_text,

            # Isolation Routing Tool
            "tools_iso_tooldia":        self.ui.plugin_eng_pref_form.tools_iso_group.tool_dia_entry,
            "tools_iso_order":          self.ui.plugin_eng_pref_form.tools_iso_group.iso_order_combo,
            "tools_iso_newdia":         self.ui.plugin_eng_pref_form.tools_iso_group.newdia_entry,

            "tools_iso_tool_shape":     self.ui.plugin_eng_pref_form.tools_iso_group.tool_shape_combo,  # "C1"
            "tools_iso_cutz":           self.ui.plugin_eng_pref_form.tools_iso_group.cutz_entry,
            "tools_iso_vtipdia":        self.ui.plugin_eng_pref_form.tools_iso_group.tipdia_entry,
            "tools_iso_vtipangle":      self.ui.plugin_eng_pref_form.tools_iso_group.tipangle_entry,

            "tools_iso_passes":         self.ui.plugin_eng_pref_form.tools_iso_group.passes_entry,
            "tools_iso_pad_passes":     self.ui.plugin_eng_pref_form.tools_iso_group.pad_passes_entry,
            "tools_iso_overlap":        self.ui.plugin_eng_pref_form.tools_iso_group.overlap_entry,
            "tools_iso_milling_type":   self.ui.plugin_eng_pref_form.tools_iso_group.milling_type_radio,
            "tools_iso_isotype":        self.ui.plugin_eng_pref_form.tools_iso_group.iso_type_radio,
            "tools_iso_strategy":       self.ui.plugin_eng_pref_form.tools_iso_group.strategy_combo,
            "tools_iso_voronoi_spacing": self.ui.plugin_eng_pref_form.tools_iso_group.voronoi_spacing_entry,
            "tools_iso_voronoi_pads": self.ui.plugin_eng_pref_form.tools_iso_group.voronoi_pads_cb,

            "tools_iso_rest":           self.ui.plugin_eng_pref_form.tools_iso_group.rest_cb,
            "tools_iso_combine_passes": self.ui.plugin_eng_pref_form.tools_iso_group.combine_passes_cb,
            "tools_iso_clear_leftovers": self.ui.plugin_eng_pref_form.tools_iso_group.clear_leftovers_cb,
            "tools_iso_trace_boundary": self.ui.plugin_eng_pref_form.tools_iso_group.trace_boundary_cb,
            "tools_iso_check_valid":    self.ui.plugin_eng_pref_form.tools_iso_group.valid_cb,
            "tools_iso_isoexcept":      self.ui.plugin_eng_pref_form.tools_iso_group.except_cb,
            "tools_iso_selection":      self.ui.plugin_eng_pref_form.tools_iso_group.select_combo,
            "tools_iso_poly_ints":      self.ui.plugin_eng_pref_form.tools_iso_group.poly_int_cb,
            "tools_iso_force":          self.ui.plugin_eng_pref_form.tools_iso_group.force_iso_cb,
            "tools_iso_area_shape":     self.ui.plugin_eng_pref_form.tools_iso_group.area_shape_radio,
            "tools_iso_simplification":     self.ui.plugin_eng_pref_form.tools_iso_group.simplify_cb,
            "tools_iso_simplification_tol": self.ui.plugin_eng_pref_form.tools_iso_group.sim_tol_entry,
            "tools_iso_plotting":       self.ui.plugin_eng_pref_form.tools_iso_group.plotting_radio,
            "tools_iso_multi_objects":  self.ui.plugin_eng_pref_form.tools_iso_group.multi_objects_cb,

            # #########################################################################################################
            # #########################################################################################################
            # Milling Tool
            # #########################################################################################################
            # #########################################################################################################

            # "tools_mill_milling_type": 'both',
            # Milling Plugin Options
            "tools_mill_tooldia": self.ui.plugin_pref_form.tools_mill_group.cnctooldia_entry,
            # "tools_mill_offset_type":   0,  # _('Path')
            # "tools_mill_offset_value":        0.0,
            # "tools_mill_job_type":      0,  # 'Rough'
            "tools_mill_vtipdia": self.ui.plugin_pref_form.tools_mill_group.tipdia_entry,
            "tools_mill_vtipangle": self.ui.plugin_pref_form.tools_mill_group.tipangle_entry,

            "tools_mill_cutz": self.ui.plugin_pref_form.tools_mill_group.cutz_entry,
            "tools_mill_travelz": self.ui.plugin_pref_form.tools_mill_group.travelz_entry,
            "tools_mill_feedrate": self.ui.plugin_pref_form.tools_mill_group.cncfeedrate_entry,
            "tools_mill_feedrate_z": self.ui.plugin_pref_form.tools_mill_group.feedrate_z_entry,
            "tools_mill_spindlespeed": self.ui.plugin_pref_form.tools_mill_group.cncspindlespeed_entry,
            "tools_mill_dwell": self.ui.plugin_pref_form.tools_mill_group.dwell_cb,
            "tools_mill_dwelltime": self.ui.plugin_pref_form.tools_mill_group.dwelltime_entry,
            "tools_mill_ppname_g": self.ui.plugin_pref_form.tools_mill_group.pp_geometry_name_cb,
            "tools_mill_toolchange": self.ui.plugin_pref_form.tools_mill_group.toolchange_cb,
            "tools_mill_toolchangez": self.ui.plugin_pref_form.tools_mill_group.toolchangez_entry,
            "tools_mill_endz": self.ui.plugin_pref_form.tools_mill_group.endz_entry,
            "tools_mill_endxy": self.ui.plugin_pref_form.tools_mill_group.endxy_entry,
            "tools_mill_depthperpass": self.ui.plugin_pref_form.tools_mill_group.depthperpass_entry,
            "tools_mill_multidepth": self.ui.plugin_pref_form.tools_mill_group.multidepth_cb,
            "tools_mill_depth_strategy": self.ui.plugin_pref_form.tools_mill_group.depth_strategy_combo,
            "tools_mill_advance": self.ui.plugin_pref_form.tools_mill_group.depth_advance_entry,
            "tools_mill_ramp_angle": self.ui.plugin_pref_form.tools_mill_group.ramp_angle_entry,

            # Miiling Plugin Advanced Options
            "tools_mill_toolchangexy": self.ui.plugin_pref_form.tools_mill_group.toolchangexy_entry,
            "tools_mill_startz": self.ui.plugin_pref_form.tools_mill_group.gstartz_entry,
            "tools_mill_feedrate_rapid": self.ui.plugin_pref_form.tools_mill_group.feedrate_rapid_entry,
            "tools_mill_extracut": self.ui.plugin_pref_form.tools_mill_group.extracut_cb,
            "tools_mill_extracut_length": self.ui.plugin_pref_form.tools_mill_group.e_cut_entry,
            "tools_mill_z_p_depth": self.ui.plugin_pref_form.tools_mill_group.pdepth_entry,
            "tools_mill_probe_plate": self.ui.plugin_pref_form.tools_mill_group.probe_plate_entry,
            "tools_mill_feedrate_probe": self.ui.plugin_pref_form.tools_mill_group.feedrate_probe_entry,
            "tools_mill_spindledir": self.ui.plugin_pref_form.tools_mill_group.spindledir_radio,

            "tools_mill_min_power": self.ui.plugin_pref_form.tools_mill_group.las_min_pwr_entry,
            "tools_mill_laser_on": self.ui.plugin_pref_form.tools_mill_group.laser_turn_on_combo,

            "tools_mill_f_plunge": self.ui.plugin_pref_form.tools_mill_group.fplunge_cb,

            "tools_mill_area_exclusion": self.ui.plugin_pref_form.tools_mill_group.exclusion_cb,
            "tools_mill_area_shape": self.ui.plugin_pref_form.tools_mill_group.area_shape_radio,
            "tools_mill_area_strategy": self.ui.plugin_pref_form.tools_mill_group.strategy_radio,
            "tools_mill_area_overz": self.ui.plugin_pref_form.tools_mill_group.over_z_entry,
            # Polish
            "tools_mill_polish_margin": self.ui.plugin_pref_form.tools_mill_group.polish_margin_entry,
            "tools_mill_polish_overlap": self.ui.plugin_pref_form.tools_mill_group.polish_over_entry,
            "tools_mill_polish_method": self.ui.plugin_pref_form.tools_mill_group.polish_method_combo,

            # those are still in the Geometry Preferences Form
            "tools_mill_optimization_type": self.ui.geo_pref_form.geometry_gen_group.opt_algorithm_combo,
            "tools_mill_search_time": self.ui.geo_pref_form.geometry_gen_group.optimization_time_entry,

            # Excellon Milling
            "tools_mill_milling_type": self.ui.plugin_pref_form.tools_mill_group.milling_type_radio,
            "tools_mill_milling_dia": self.ui.plugin_pref_form.tools_mill_group.mill_dia_entry,
            "tools_mill_milling_method": self.ui.plugin_pref_form.tools_mill_group.cut_method_combo,
            "tools_mill_milling_overlap": self.ui.plugin_pref_form.tools_mill_group.overlap_entry,
            "tools_mill_milling_advance": self.ui.plugin_pref_form.tools_mill_group.advance_entry,
            "tools_mill_expansion_point_limit": self.ui.plugin_pref_form.tools_mill_group.expansion_point_limit_entry,

            # Autolevelling Tool
            "tools_al_avoid_exc_holes_size": self.ui.plugin_eng_pref_form.tools_level_group.avoid_exc_holes_size_entry,
            "tools_al_mode":             self.ui.plugin_eng_pref_form.tools_level_group.al_mode_radio,
            "tools_al_method":           self.ui.plugin_eng_pref_form.tools_level_group.al_method_radio,
            "tools_al_rows":             self.ui.plugin_eng_pref_form.tools_level_group.al_rows_entry,
            "tools_al_columns":          self.ui.plugin_eng_pref_form.tools_level_group.al_columns_entry,
            "tools_al_travel_z":         self.ui.plugin_eng_pref_form.tools_level_group.ptravelz_entry,
            "tools_al_probe_tip_dia":    self.ui.plugin_eng_pref_form.tools_level_group.probe_tip_dia_entry,
            "tools_al_probe_depth":      self.ui.plugin_eng_pref_form.tools_level_group.pdepth_entry,
            "tools_al_probe_fr":         self.ui.plugin_eng_pref_form.tools_level_group.feedrate_probe_entry,
            "tools_al_controller":       self.ui.plugin_eng_pref_form.tools_level_group.al_controller_combo,

            # GRBL Sender Plugin
            "tools_grbl_controller":     self.ui.plugin_eng_pref_form.tools_grbl_group.controller_radio,
            "tools_grbl_connection":     self.ui.plugin_eng_pref_form.tools_grbl_group.connection_radio,
            "tools_grbl_serial_port":    self.ui.plugin_eng_pref_form.tools_grbl_group.serial_port_entry,
            "tools_grbl_network_host":   self.ui.plugin_eng_pref_form.tools_grbl_group.network_host_entry,
            "tools_grbl_network_port":   self.ui.plugin_eng_pref_form.tools_grbl_group.network_port_entry,
            "tools_grbl_jog_step":       self.ui.plugin_eng_pref_form.tools_grbl_group.jog_step_entry,
            "tools_grbl_jog_fr":         self.ui.plugin_eng_pref_form.tools_grbl_group.jog_fr_entry,
            "tools_grbl_jog_presets":    self.ui.plugin_eng_pref_form.tools_grbl_group.jog_presets_entry,
            "tools_grbl_keyboard_jog":   self.ui.plugin_eng_pref_form.tools_grbl_group.keyboard_jog_cb,
            "tools_grbl_jog_presets_a":  self.ui.plugin_eng_pref_form.tools_grbl_group.jog_presets_a_entry,
            "tools_grbl_jog_fr_a":       self.ui.plugin_eng_pref_form.tools_grbl_group.jog_fr_a_entry,
            "tools_grbl_travelz":        self.ui.plugin_eng_pref_form.tools_grbl_group.jog_travelz_entry,
            "tools_grbl_baudrate":       self.ui.plugin_eng_pref_form.tools_grbl_group.baudrate_combo,
            "tools_grbl_arc_mode":       self.ui.plugin_eng_pref_form.tools_grbl_group.arc_mode_radio,
            "tools_grbl_arc_segment":    self.ui.plugin_eng_pref_form.tools_grbl_group.arc_segment_entry,
            "tools_grbl_seg_len":        self.ui.plugin_eng_pref_form.tools_grbl_group.seg_len_entry,
            "tools_grbl_status_ms":      self.ui.plugin_eng_pref_form.tools_grbl_group.status_ms_entry,
            "tools_grbl_spindle_dwell":  self.ui.plugin_eng_pref_form.tools_grbl_group.spindle_dwell_entry,
            "tools_grbl_m6_policy":  self.ui.plugin_eng_pref_form.tools_grbl_group.m6_policy_radio,
            "tools_grbl_keep_on_reset":  self.ui.plugin_eng_pref_form.tools_grbl_group.keep_on_reset_cb,
            "tools_grbl_pendant_host":   self.ui.plugin_eng_pref_form.tools_grbl_group.pendant_host_entry,
            "tools_grbl_pendant_port":   self.ui.plugin_eng_pref_form.tools_grbl_group.pendant_port_entry,
            "tools_grbl_pendant_motion": self.ui.plugin_eng_pref_form.tools_grbl_group.pendant_motion_cb,
            "tools_grbl_pendant_monitor_only": self.ui.plugin_eng_pref_form.tools_grbl_group.pendant_monitor_cb,
            "tools_grbl_auto_reconnect":  self.ui.plugin_eng_pref_form.tools_grbl_group.auto_reconnect_cb,
            "tools_grbl_toolchange_plate": self.ui.plugin_eng_pref_form.tools_grbl_group.toolchange_plate_radio,
            "tools_grbl_toolchange_probe_distance":
                self.ui.plugin_eng_pref_form.tools_grbl_group.toolchange_distance_entry,
            "tools_grbl_toolchange_clearance":
                self.ui.plugin_eng_pref_form.tools_grbl_group.toolchange_clearance_entry,
            "tools_grbl_toolchange_probe_feed":
                self.ui.plugin_eng_pref_form.tools_grbl_group.toolchange_feed_entry,
            "tools_grbl_toolchange_xy_tolerance":
                self.ui.plugin_eng_pref_form.tools_grbl_group.toolchange_xy_entry,
            "tools_grbl_toolchange_thickness":
                self.ui.plugin_eng_pref_form.tools_grbl_group.toolchange_thickness_entry,
            "tools_grbl_ecut_accel_profile":
                self.ui.plugin_eng_pref_form.tools_grbl_group.ecut_accel_profile_combo,
            "tools_grbl_ecut_scurve_strength":
                self.ui.plugin_eng_pref_form.tools_grbl_group.ecut_scurve_strength_entry,
            "tools_grbl_ecut_rapid_accel":
                self.ui.plugin_eng_pref_form.tools_grbl_group.ecut_rapid_accel_entry,
            "tools_grbl_ecut_rapid_settle":
                self.ui.plugin_eng_pref_form.tools_grbl_group.ecut_rapid_settle_entry,
            "tools_grbl_ecut_machine":
                self.ui.plugin_eng_pref_form.tools_grbl_group.ecut_machine_field,
            "tools_grbl_spindle_rpm":
                self.ui.plugin_eng_pref_form.tools_grbl_group.spindle_rpm_entry,
            "tools_grbl_console_visible":
                self.ui.plugin_eng_pref_form.tools_grbl_group.console_visible_cb,
            "tools_gcode_fit_view":
                self.ui.plugin_eng_pref_form.tools_grbl_group.fit_view_cb,
            "tools_grbl_pendant_enabled":
                self.ui.plugin_eng_pref_form.tools_grbl_group.pendant_enabled_cb,
            "tools_grbl_edge_distance":
                self.ui.plugin_eng_pref_form.tools_grbl_group.edge_distance_entry,
            "tools_grbl_edge_feed":
                self.ui.plugin_eng_pref_form.tools_grbl_group.edge_feed_entry,
            "tools_grbl_edge_pulloff":
                self.ui.plugin_eng_pref_form.tools_grbl_group.edge_pulloff_entry,
            "tools_grbl_edge_travelz":
                self.ui.plugin_eng_pref_form.tools_grbl_group.edge_travelz_entry,
            "tools_camera_device":
                self.ui.plugin_eng_pref_form.tools_grbl_group.camera_device_entry,
            "tools_camera_rotation":
                self.ui.plugin_eng_pref_form.tools_grbl_group.camera_rotation_combo,
            "tools_camera_mirror":
                self.ui.plugin_eng_pref_form.tools_grbl_group.camera_mirror_cb,
            "tools_camera_verify_tolerance":
                self.ui.plugin_eng_pref_form.tools_grbl_group.camera_verify_tolerance_entry,
            "tools_camera_view_tolerance":
                self.ui.plugin_eng_pref_form.tools_grbl_group.camera_view_tolerance_entry,
            "tools_camera_alignment_tolerance":
                self.ui.plugin_eng_pref_form.tools_grbl_group.camera_alignment_tolerance_entry,

            # Drilling Tool
            "tools_drill_tool_order":   self.ui.plugin_pref_form.tools_drill_group.order_combo,
            "tools_drill_cutz":         self.ui.plugin_pref_form.tools_drill_group.cutz_entry,
            "tools_drill_multidepth":   self.ui.plugin_pref_form.tools_drill_group.mpass_cb,
            "tools_drill_depthperpass": self.ui.plugin_pref_form.tools_drill_group.maxdepth_entry,
            "tools_drill_travelz":      self.ui.plugin_pref_form.tools_drill_group.travelz_entry,
            "tools_drill_endz":         self.ui.plugin_pref_form.tools_drill_group.endz_entry,
            "tools_drill_endxy":        self.ui.plugin_pref_form.tools_drill_group.endxy_entry,

            "tools_drill_feedrate_z":   self.ui.plugin_pref_form.tools_drill_group.feedrate_z_entry,
            "tools_drill_spindlespeed": self.ui.plugin_pref_form.tools_drill_group.spindlespeed_entry,
            "tools_drill_dwell":        self.ui.plugin_pref_form.tools_drill_group.dwell_cb,
            "tools_drill_dwelltime":    self.ui.plugin_pref_form.tools_drill_group.dwelltime_entry,
            "tools_drill_dwell_bottom": self.ui.plugin_pref_form.tools_drill_group.dwell_bottom_cb,
            "tools_drill_peck":         self.ui.plugin_pref_form.tools_drill_group.peck_cb,
            "tools_drill_peck_depth":   self.ui.plugin_pref_form.tools_drill_group.peck_depth_entry,
            "tools_drill_peck_retract": self.ui.plugin_pref_form.tools_drill_group.peck_retract_entry,
            "tools_drill_spot":         self.ui.plugin_pref_form.tools_drill_group.spot_cb,
            "tools_drill_spot_dia":     self.ui.plugin_pref_form.tools_drill_group.spot_dia_entry,
            "tools_drill_spot_cutz":    self.ui.plugin_pref_form.tools_drill_group.spot_cutz_entry,
            "tools_drill_spot_feedrate_z": self.ui.plugin_pref_form.tools_drill_group.spot_feedrate_entry,
            "tools_drill_job_offset_xy": self.ui.plugin_pref_form.tools_drill_group.job_offset_entry,
            "tools_drill_mirror":       self.ui.plugin_pref_form.tools_drill_group.mirror_radio,
            "tools_drill_mirror_point": self.ui.plugin_pref_form.tools_drill_group.mirror_point_entry,
            "tools_drill_array_columns": self.ui.plugin_pref_form.tools_drill_group.array_columns_entry,
            "tools_drill_array_rows":   self.ui.plugin_pref_form.tools_drill_group.array_rows_entry,
            "tools_drill_array_pitch":  self.ui.plugin_pref_form.tools_drill_group.array_pitch_entry,
            "tools_drill_holes_selection": self.ui.plugin_pref_form.tools_drill_group.holes_radio,
            "tools_drill_toolchange":self.ui.plugin_pref_form.tools_drill_group.toolchange_cb,
            "tools_drill_toolchangez":  self.ui.plugin_pref_form.tools_drill_group.toolchangez_entry,
            "tools_drill_ppname_e":     self.ui.plugin_pref_form.tools_drill_group.pp_excellon_name_cb,

            "tools_drill_drill_slots":      self.ui.plugin_pref_form.tools_drill_group.drill_slots_cb,
            "tools_drill_drill_overlap":    self.ui.plugin_pref_form.tools_drill_group.drill_overlap_entry,
            "tools_drill_last_drill":       self.ui.plugin_pref_form.tools_drill_group.last_drill_cb,

            # Advanced Options
            "tools_drill_offset":           self.ui.plugin_pref_form.tools_drill_group.offset_entry,
            "tools_drill_toolchangexy":     self.ui.plugin_pref_form.tools_drill_group.toolchangexy_entry,
            "tools_drill_startz":           self.ui.plugin_pref_form.tools_drill_group.estartz_entry,
            "tools_drill_feedrate_rapid":   self.ui.plugin_pref_form.tools_drill_group.feedrate_rapid_entry,
            "tools_drill_z_p_depth":         self.ui.plugin_pref_form.tools_drill_group.pdepth_entry,
            "tools_drill_probe_plate":      self.ui.plugin_pref_form.tools_drill_group.probe_plate_entry,
            "tools_drill_feedrate_probe":   self.ui.plugin_pref_form.tools_drill_group.feedrate_probe_entry,
            "tools_drill_spindledir":       self.ui.plugin_pref_form.tools_drill_group.spindledir_radio,

            "tools_drill_min_power":        self.ui.plugin_pref_form.tools_drill_group.las_min_pwr_entry,
            "tools_drill_laser_on":         self.ui.plugin_pref_form.tools_drill_group.laser_turn_on_combo,

            "tools_drill_f_plunge":         self.ui.plugin_pref_form.tools_drill_group.fplunge_cb,
            "tools_drill_f_retract":        self.ui.plugin_pref_form.tools_drill_group.fretract_cb,

            # Area Exclusion
            "tools_drill_area_exclusion":   self.ui.plugin_pref_form.tools_drill_group.exclusion_cb,
            "tools_drill_area_shape":       self.ui.plugin_pref_form.tools_drill_group.area_shape_radio,
            "tools_drill_area_strategy":    self.ui.plugin_pref_form.tools_drill_group.strategy_radio,
            "tools_drill_area_overz":       self.ui.plugin_pref_form.tools_drill_group.over_z_entry,

            # NCC Tool
            "tools_ncc_tools":           self.ui.plugin_eng_pref_form.tools_ncc_group.ncc_tool_dia_entry,
            "tools_ncc_order":           self.ui.plugin_eng_pref_form.tools_ncc_group.ncc_order_combo,
            "tools_ncc_overlap":         self.ui.plugin_eng_pref_form.tools_ncc_group.ncc_overlap_entry,
            "tools_ncc_margin":          self.ui.plugin_eng_pref_form.tools_ncc_group.ncc_margin_entry,
            "tools_ncc_method":          self.ui.plugin_eng_pref_form.tools_ncc_group.ncc_method_combo,
            "tools_ncc_crosshatch_angle": self.ui.plugin_eng_pref_form.tools_ncc_group.crosshatch_angle_entry,
            "tools_ncc_connect":         self.ui.plugin_eng_pref_form.tools_ncc_group.ncc_connect_cb,
            "tools_ncc_contour":         self.ui.plugin_eng_pref_form.tools_ncc_group.ncc_contour_cb,
            "tools_ncc_rest":            self.ui.plugin_eng_pref_form.tools_ncc_group.ncc_rest_cb,
            "tools_ncc_final_cleanup":   self.ui.plugin_eng_pref_form.tools_ncc_group.ncc_final_cleanup_cb,
            "tools_ncc_clear_milling":   self.ui.plugin_eng_pref_form.tools_ncc_group.clear_dir_radio,
            "tools_ncc_offset_choice":  self.ui.plugin_eng_pref_form.tools_ncc_group.ncc_choice_offset_cb,
            "tools_ncc_offset_value":   self.ui.plugin_eng_pref_form.tools_ncc_group.ncc_offset_spinner,
            "tools_ncc_ref":             self.ui.plugin_eng_pref_form.tools_ncc_group.select_combo,
            "tools_ncc_area_shape":     self.ui.plugin_eng_pref_form.tools_ncc_group.area_shape_radio,
            "tools_ncc_milling_type":    self.ui.plugin_eng_pref_form.tools_ncc_group.milling_type_radio,
            "tools_ncc_cutz":            self.ui.plugin_eng_pref_form.tools_ncc_group.cutz_entry,
            "tools_ncc_tipdia":          self.ui.plugin_eng_pref_form.tools_ncc_group.tipdia_entry,
            "tools_ncc_tipangle":        self.ui.plugin_eng_pref_form.tools_ncc_group.tipangle_entry,
            "tools_ncc_newdia":          self.ui.plugin_eng_pref_form.tools_ncc_group.newdia_entry,
            "tools_ncc_plotting":       self.ui.plugin_eng_pref_form.tools_ncc_group.plotting_radio,
            "tools_ncc_check_valid":    self.ui.plugin_eng_pref_form.tools_ncc_group.valid_cb,
            "tools_ncc_operation":      self.ui.plugin_eng_pref_form.tools_ncc_group.op_radio,
            "tools_ncc_simplification": self.ui.plugin_eng_pref_form.tools_ncc_group.simplification_entry,
            "tools_ncc_multi_objects":  self.ui.plugin_eng_pref_form.tools_ncc_group.multi_objects_cb,

            # CutOut Tool
            "tools_cutout_tooldia":          self.ui.plugin_pref_form.tools_cutout_group.cutout_tooldia_entry,
            "tools_cutout_kind":             self.ui.plugin_pref_form.tools_cutout_group.obj_kind_combo,
            "tools_cutout_margin":          self.ui.plugin_pref_form.tools_cutout_group.cutout_margin_entry,
            "tools_cutout_z":               self.ui.plugin_pref_form.tools_cutout_group.cutz_entry,
            "tools_cutout_depthperpass":    self.ui.plugin_pref_form.tools_cutout_group.maxdepth_entry,
            "tools_cutout_depth_strategy":  self.ui.plugin_pref_form.tools_cutout_group.depth_strategy_combo,
            "tools_cutout_advance":         self.ui.plugin_pref_form.tools_cutout_group.advance_entry,
            "tools_cutout_ramp_angle":      self.ui.plugin_pref_form.tools_cutout_group.ramp_angle_entry,
            "tools_cutout_gapsize":         self.ui.plugin_pref_form.tools_cutout_group.cutout_gap_entry,
            "tools_cutout_gaps_ff":         self.ui.plugin_pref_form.tools_cutout_group.gaps_combo,
            "tools_cutout_convexshape":     self.ui.plugin_pref_form.tools_cutout_group.convex_box,
            "tools_cutout_inner":           self.ui.plugin_pref_form.tools_cutout_group.inner_cb,
            "tools_cutout_inner_gaps":      self.ui.plugin_pref_form.tools_cutout_group.inner_gaps_cb,
            "tools_cutout_big_cursor":      self.ui.plugin_pref_form.tools_cutout_group.big_cursor_cb,

            "tools_cutout_gap_type":        self.ui.plugin_pref_form.tools_cutout_group.gaptype_combo,
            "tools_cutout_gap_depth":       self.ui.plugin_pref_form.tools_cutout_group.thin_depth_entry,
            "tools_cutout_mb_dia":          self.ui.plugin_pref_form.tools_cutout_group.mb_dia_entry,
            "tools_cutout_mb_spacing":      self.ui.plugin_pref_form.tools_cutout_group.mb_spacing_entry,

            "tools_cutout_drill_dia":       self.ui.plugin_pref_form.tools_cutout_group.drill_dia_entry,
            "tools_cutout_drill_pitch":     self.ui.plugin_pref_form.tools_cutout_group.drill_pitch_entry,
            "tools_cutout_drill_margin":    self.ui.plugin_pref_form.tools_cutout_group.drill_margin_entry,

            # Paint Area Tool
            "tools_paint_tooldia":       self.ui.plugin_eng_pref_form.tools_paint_group.painttooldia_entry,
            "tools_paint_order":         self.ui.plugin_eng_pref_form.tools_paint_group.paint_order_combo,
            "tools_paint_overlap":       self.ui.plugin_eng_pref_form.tools_paint_group.paintoverlap_entry,
            "tools_paint_offset":        self.ui.plugin_eng_pref_form.tools_paint_group.paintmargin_entry,
            "tools_paint_method":        self.ui.plugin_eng_pref_form.tools_paint_group.paintmethod_combo,
            "tools_paint_crosshatch_angle": self.ui.plugin_eng_pref_form.tools_paint_group.crosshatch_angle_entry,
            "tools_paint_selectmethod":       self.ui.plugin_eng_pref_form.tools_paint_group.selectmethod_combo,
            "tools_paint_area_shape":   self.ui.plugin_eng_pref_form.tools_paint_group.area_shape_radio,
            "tools_paint_connect":        self.ui.plugin_eng_pref_form.tools_paint_group.pathconnect_cb,
            "tools_paint_contour":       self.ui.plugin_eng_pref_form.tools_paint_group.contour_cb,
            "tools_paint_final_cleanup": self.ui.plugin_eng_pref_form.tools_paint_group.final_cleanup_cb,
            "tools_paint_clear_milling": self.ui.plugin_eng_pref_form.tools_paint_group.clear_dir_radio,
            "tools_paint_plotting":     self.ui.plugin_eng_pref_form.tools_paint_group.paint_plotting_radio,

            "tools_paint_rest":          self.ui.plugin_eng_pref_form.tools_paint_group.rest_cb,
            "tools_paint_rest_offset":   self.ui.plugin_eng_pref_form.tools_paint_group.rest_offset_entry,
            "tools_paint_simplification": self.ui.plugin_eng_pref_form.tools_paint_group.simplification_entry,
            "tools_paint_multi_objects": self.ui.plugin_eng_pref_form.tools_paint_group.multi_objects_cb,
            "tools_paint_check_valid":   self.ui.plugin_eng_pref_form.tools_paint_group.valid_cb,
            "tools_paint_cutz":          self.ui.plugin_eng_pref_form.tools_paint_group.cutz_entry,
            "tools_paint_tipdia":        self.ui.plugin_eng_pref_form.tools_paint_group.tipdia_entry,
            "tools_paint_tipangle":      self.ui.plugin_eng_pref_form.tools_paint_group.tipangle_entry,
            "tools_paint_newdia":        self.ui.plugin_eng_pref_form.tools_paint_group.newdia_entry,

            # 2-sided Tool
            "tools_2sided_mirror_axis": self.ui.plugin_eng_pref_form.tools_2sided_group.mirror_axis_radio,
            "tools_2sided_axis_loc":    self.ui.plugin_eng_pref_form.tools_2sided_group.axis_location_radio,
            "tools_2sided_drilldia":    self.ui.plugin_eng_pref_form.tools_2sided_group.drill_dia_entry,
            "tools_2sided_align_type": self.ui.plugin_eng_pref_form.tools_2sided_group.align_type_radio,

            # Film Tool
            "tools_film_shape": self.ui.plugin_pref_form.tools_film_group.convex_box_cb,
            "tools_film_rounded": self.ui.plugin_pref_form.tools_film_group.rounded_cb,
            "tools_film_polarity": self.ui.plugin_pref_form.tools_film_group.film_type_radio,
            "tools_film_boundary": self.ui.plugin_pref_form.tools_film_group.film_boundary_entry,
            "tools_film_scale_stroke": self.ui.plugin_pref_form.tools_film_group.film_scale_stroke_entry,
            "tools_film_color": self.ui.plugin_pref_form.tools_film_group.film_color_entry,

            "tools_film_scale_cb": self.ui.plugin_pref_form.tools_film_group.film_scale_cb,
            "tools_film_scale_type": self.ui.plugin_pref_form.tools_film_group.film_scale_type_combo,  # "length"
            "tools_film_scale_x_entry": self.ui.plugin_pref_form.tools_film_group.film_scalex_entry,
            "tools_film_scale_y_entry": self.ui.plugin_pref_form.tools_film_group.film_scaley_entry,
            "tools_film_scale_ref": self.ui.plugin_pref_form.tools_film_group.film_scale_ref_combo,

            "tools_film_skew_cb": self.ui.plugin_pref_form.tools_film_group.film_skew_cb,
            "tools_film_skew_type": self.ui.plugin_pref_form.tools_film_group.film_skew_type_combo,  # "length"
            "tools_film_skew_x_entry": self.ui.plugin_pref_form.tools_film_group.film_skewx_entry,
            "tools_film_skew_y_entry": self.ui.plugin_pref_form.tools_film_group.film_skewy_entry,
            "tools_film_skew_ref": self.ui.plugin_pref_form.tools_film_group.film_skew_ref_combo,

            "tools_film_mirror_cb": self.ui.plugin_pref_form.tools_film_group.film_mirror_cb,
            "tools_film_mirror_axis_radio": self.ui.plugin_pref_form.tools_film_group.film_mirror_axis,
            "tools_film_file_type_radio": self.ui.plugin_pref_form.tools_film_group.file_type_radio,
            "tools_film_orientation": self.ui.plugin_pref_form.tools_film_group.orientation_radio,
            "tools_film_pagesize": self.ui.plugin_pref_form.tools_film_group.pagesize_combo,
            "tools_film_png_dpi": self.ui.plugin_pref_form.tools_film_group.png_dpi_spinner,

            "tools_film_markers_cb": self.ui.plugin_pref_form.tools_film_group.markers_cb,
            "tools_film_markers_margin": self.ui.plugin_pref_form.tools_film_group.markers_margin_entry,
            "tools_film_markers_location": self.ui.plugin_pref_form.tools_film_group.markers_location_combo,
            "tools_film_markers_thickness": self.ui.plugin_pref_form.tools_film_group.markers_thickness_entry,
            "tools_film_markers_diameter": self.ui.plugin_pref_form.tools_film_group.markers_diameter_entry,
            "tools_film_markers_excellon": self.ui.plugin_pref_form.tools_film_group.markers_excellon_cb,

            # Panelize Tool
            "tools_panelize_spacing_columns": self.ui.plugin_pref_form.tools_panelize_group.pspacing_columns,
            "tools_panelize_spacing_rows": self.ui.plugin_pref_form.tools_panelize_group.pspacing_rows,
            "tools_panelize_columns": self.ui.plugin_pref_form.tools_panelize_group.pcolumns,
            "tools_panelize_rows": self.ui.plugin_pref_form.tools_panelize_group.prows,
            "tools_panelize_optimization": self.ui.plugin_pref_form.tools_panelize_group.poptimization_cb,
            "tools_panelize_constrain": self.ui.plugin_pref_form.tools_panelize_group.pconstrain_cb,
            "tools_panelize_constrainx": self.ui.plugin_pref_form.tools_panelize_group.px_width_entry,
            "tools_panelize_constrainy": self.ui.plugin_pref_form.tools_panelize_group.py_height_entry,
            "tools_panelize_panel_type": self.ui.plugin_pref_form.tools_panelize_group.panel_type_radio,
            "tools_panelize_step_repeat": self.ui.plugin_pref_form.tools_panelize_group.pstep_repeat_cb,

            # Calculators Tool
            "tools_calc_vshape_tip_dia": self.ui.plugin_pref_form.tools_calculators_group.tip_dia_entry,
            "tools_calc_vshape_tip_angle": self.ui.plugin_pref_form.tools_calculators_group.tip_angle_entry,
            "tools_calc_vshape_cut_z": self.ui.plugin_pref_form.tools_calculators_group.cut_z_entry,
            "tools_calc_electro_length": self.ui.plugin_pref_form.tools_calculators_group.pcblength_entry,
            "tools_calc_electro_width": self.ui.plugin_pref_form.tools_calculators_group.pcbwidth_entry,
            "tools_calc_electro_area": self.ui.plugin_pref_form.tools_calculators_group.area_entry,
            "tools_calc_electro_cdensity": self.ui.plugin_pref_form.tools_calculators_group.cdensity_entry,
            "tools_calc_electro_growth": self.ui.plugin_pref_form.tools_calculators_group.growth_entry,

            # Transformations Tool
            "tools_transform_reference": self.ui.plugin_pref_form.tools_transform_group.ref_combo,
            "tools_transform_ref_object": self.ui.plugin_pref_form.tools_transform_group.type_obj_combo,
            "tools_transform_ref_point": self.ui.plugin_pref_form.tools_transform_group.point_entry,

            "tools_transform_rotate": self.ui.plugin_pref_form.tools_transform_group.rotate_entry,

            "tools_transform_skew_x": self.ui.plugin_pref_form.tools_transform_group.skewx_entry,
            "tools_transform_skew_y": self.ui.plugin_pref_form.tools_transform_group.skewy_entry,
            "tools_transform_skew_link": self.ui.plugin_pref_form.tools_transform_group.skew_link_cb,

            "tools_transform_scale_x": self.ui.plugin_pref_form.tools_transform_group.scalex_entry,
            "tools_transform_scale_y": self.ui.plugin_pref_form.tools_transform_group.scaley_entry,
            "tools_transform_scale_link": self.ui.plugin_pref_form.tools_transform_group.scale_link_cb,

            "tools_transform_offset_x": self.ui.plugin_pref_form.tools_transform_group.offx_entry,
            "tools_transform_offset_y": self.ui.plugin_pref_form.tools_transform_group.offy_entry,
            "tools_transform_moveto_ref": self.ui.plugin_pref_form.tools_transform_group.moveto_ref_combo,
            "tools_transform_moveto_point": self.ui.plugin_pref_form.tools_transform_group.moveto_point_entry,

            "tools_transform_buffer_dis": self.ui.plugin_pref_form.tools_transform_group.buffer_entry,
            "tools_transform_buffer_factor": self.ui.plugin_pref_form.tools_transform_group.buffer_factor_entry,
            "tools_transform_buffer_corner": self.ui.plugin_pref_form.tools_transform_group.buffer_rounded_cb,

            # SolderPaste Dispensing Tool
            "tools_solderpaste_tools": self.ui.plugin_pref_form.tools_solderpaste_group.nozzle_tool_dia_entry,
            "tools_solderpaste_new": self.ui.plugin_pref_form.tools_solderpaste_group.addtool_entry,
            "tools_solderpaste_margin": self.ui.plugin_pref_form.tools_solderpaste_group.margin_entry,
            "tools_solderpaste_z_start": self.ui.plugin_pref_form.tools_solderpaste_group.z_start_entry,
            "tools_solderpaste_z_dispense": self.ui.plugin_pref_form.tools_solderpaste_group.z_dispense_entry,
            "tools_solderpaste_z_stop": self.ui.plugin_pref_form.tools_solderpaste_group.z_stop_entry,
            "tools_solderpaste_z_travel": self.ui.plugin_pref_form.tools_solderpaste_group.z_travel_entry,
            "tools_solderpaste_z_toolchange": self.ui.plugin_pref_form.tools_solderpaste_group.z_toolchange_entry,
            "tools_solderpaste_xy_toolchange": self.ui.plugin_pref_form.tools_solderpaste_group.xy_toolchange_entry,
            "tools_solderpaste_frxy": self.ui.plugin_pref_form.tools_solderpaste_group.frxy_entry,
            "tools_solderpaste_frz": self.ui.plugin_pref_form.tools_solderpaste_group.frz_entry,
            "tools_solderpaste_fr_rapids": self.ui.plugin_pref_form.tools_solderpaste_group.fr_rapids_entry,
            "tools_solderpaste_frz_dispense": self.ui.plugin_pref_form.tools_solderpaste_group.frz_dispense_entry,
            "tools_solderpaste_speedfwd": self.ui.plugin_pref_form.tools_solderpaste_group.speedfwd_entry,
            "tools_solderpaste_dwellfwd": self.ui.plugin_pref_form.tools_solderpaste_group.dwellfwd_entry,
            "tools_solderpaste_speedrev": self.ui.plugin_pref_form.tools_solderpaste_group.speedrev_entry,
            "tools_solderpaste_dwellrev": self.ui.plugin_pref_form.tools_solderpaste_group.dwellrev_entry,
            "tools_solderpaste_pp": self.ui.plugin_pref_form.tools_solderpaste_group.pp_combo,
            **self.ui.plugin_pref_form.tools_solderpaste_group.calibration.fields,

            # Subtractor Tool
            "tools_sub_close_paths": self.ui.plugin_pref_form.tools_sub_group.close_paths_cb,
            "tools_sub_keep_target": self.ui.plugin_pref_form.tools_sub_group.keep_target_cb,
            "tools_sub_delete_subtractors": self.ui.plugin_pref_form.tools_sub_group.delete_subs_cb,
            "tools_sub_operation": self.ui.plugin_pref_form.tools_sub_group.op_radio,
            "tools_sub_margin": self.ui.plugin_pref_form.tools_sub_group.margin_entry,
            "tools_sub_suffix": self.ui.plugin_pref_form.tools_sub_group.suffix_entry,

            # Compare Plugin
            "tools_compare_tolerance": self.ui.plugin_pref_form.tools_compare_group.tolerance_entry,

            # Milled Check Plugin
            "tools_milledcheck_margin": self.ui.plugin_pref_form.tools_milledcheck_group.margin_entry,
            "tools_milledcheck_min_width": self.ui.plugin_pref_form.tools_milledcheck_group.min_width_entry,
            "tools_milledcheck_sliver_area": self.ui.plugin_pref_form.tools_milledcheck_group.sliver_area_entry,
            "tools_milledcheck_cut_tolerance": self.ui.plugin_pref_form.tools_milledcheck_group.cut_tolerance_entry,
            "tools_milledcheck_shorts": self.ui.plugin_pref_form.tools_milledcheck_group.shorts_cb,
            "tools_milledcheck_opens": self.ui.plugin_pref_form.tools_milledcheck_group.opens_cb,
            "tools_milledcheck_cuts": self.ui.plugin_pref_form.tools_milledcheck_group.cuts_cb,
            "tools_milledcheck_necks": self.ui.plugin_pref_form.tools_milledcheck_group.necks_cb,
            "tools_milledcheck_slivers": self.ui.plugin_pref_form.tools_milledcheck_group.slivers_cb,
            "tools_milledcheck_marker_color": self.ui.plugin_pref_form.tools_milledcheck_group.marker_color_entry,
            "tools_milledcheck_highlight_color": self.ui.plugin_pref_form.tools_milledcheck_group.highlight_color_entry,

            # Distance Plugin
            "tools_dist_line_width": self.ui.plugin_pref_form.tools_distance_group.line_width_entry,
            "tools_dist_text_size": self.ui.plugin_pref_form.tools_distance_group.text_size_entry,
            "tools_dist_text_bold": self.ui.plugin_pref_form.tools_distance_group.text_bold_cb,
            "tools_dist_app_color_light": self.ui.plugin_pref_form.tools_distance_group.app_color_light_entry,
            "tools_dist_app_color_dark": self.ui.plugin_pref_form.tools_distance_group.app_color_dark_entry,
            "tools_dist_editor_color_light": self.ui.plugin_pref_form.tools_distance_group.editor_color_light_entry,
            "tools_dist_editor_color_dark": self.ui.plugin_pref_form.tools_distance_group.editor_color_dark_entry,

            # Follow Plugin
            "tools_follow_simplification": self.ui.plugin_pref_form.tools_follow_group.simplification_cb,
            "tools_follow_tolerance": self.ui.plugin_pref_form.tools_follow_group.tolerance_entry,
            "tools_follow_union": self.ui.plugin_pref_form.tools_follow_group.union_cb,
            "tools_follow_merge": self.ui.plugin_pref_form.tools_follow_group.merge_cb,
            "tools_follow_select": self.ui.plugin_pref_form.tools_follow_group.select_radio,
            "tools_follow_area_shape": self.ui.plugin_pref_form.tools_follow_group.area_shape_radio,
            "tools_follow_dia_mode": self.ui.plugin_pref_form.tools_follow_group.dia_mode_radio,
            "tools_follow_suffix": self.ui.plugin_pref_form.tools_follow_group.suffix_entry,

            # Corner Markers Tool
            "tools_markers_type": self.ui.plugin_pref_form.tools_markers_group.type_radio,
            "tools_markers_thickness": self.ui.plugin_pref_form.tools_markers_group.thick_entry,
            "tools_markers_length": self.ui.plugin_pref_form.tools_markers_group.l_entry,
            "tools_markers_reference": self.ui.plugin_pref_form.tools_markers_group.ref_radio,
            "tools_markers_offset_x": self.ui.plugin_pref_form.tools_markers_group.offset_x_entry,
            "tools_markers_offset_y": self.ui.plugin_pref_form.tools_markers_group.offset_y_entry,
            "tools_markers_drill_dia": self.ui.plugin_pref_form.tools_markers_group.drill_dia_entry,

            # #######################################################################################################
            # ########################################## PLUGINS 2 ##################################################
            # #######################################################################################################

            # Optimal Tool
            "tools_opt_precision": self.ui.plugin2_pref_form.tools2_optimal_group.precision_sp,

            # Check Rules Tool
            "tools_cr_trace_size": self.ui.plugin2_pref_form.tools2_checkrules_group.trace_size_cb,
            "tools_cr_trace_size_val": self.ui.plugin2_pref_form.tools2_checkrules_group.trace_size_entry,
            "tools_cr_c2c": self.ui.plugin2_pref_form.tools2_checkrules_group.clearance_copper2copper_cb,
            "tools_cr_c2c_val": self.ui.plugin2_pref_form.tools2_checkrules_group.clearance_copper2copper_entry,
            "tools_cr_c2o": self.ui.plugin2_pref_form.tools2_checkrules_group.clearance_copper2ol_cb,
            "tools_cr_c2o_val": self.ui.plugin2_pref_form.tools2_checkrules_group.clearance_copper2ol_entry,
            "tools_cr_s2s": self.ui.plugin2_pref_form.tools2_checkrules_group.clearance_silk2silk_cb,
            "tools_cr_s2s_val": self.ui.plugin2_pref_form.tools2_checkrules_group.clearance_silk2silk_entry,
            "tools_cr_s2sm": self.ui.plugin2_pref_form.tools2_checkrules_group.clearance_silk2sm_cb,
            "tools_cr_s2sm_val": self.ui.plugin2_pref_form.tools2_checkrules_group.clearance_silk2sm_entry,
            "tools_cr_s2o": self.ui.plugin2_pref_form.tools2_checkrules_group.clearance_silk2ol_cb,
            "tools_cr_s2o_val": self.ui.plugin2_pref_form.tools2_checkrules_group.clearance_silk2ol_entry,
            "tools_cr_sm2sm": self.ui.plugin2_pref_form.tools2_checkrules_group.clearance_sm2sm_cb,
            "tools_cr_sm2sm_val": self.ui.plugin2_pref_form.tools2_checkrules_group.clearance_sm2sm_entry,
            "tools_cr_ri": self.ui.plugin2_pref_form.tools2_checkrules_group.ring_integrity_cb,
            "tools_cr_ri_val": self.ui.plugin2_pref_form.tools2_checkrules_group.ring_integrity_entry,
            "tools_cr_h2h": self.ui.plugin2_pref_form.tools2_checkrules_group.clearance_d2d_cb,
            "tools_cr_h2h_val": self.ui.plugin2_pref_form.tools2_checkrules_group.clearance_d2d_entry,
            "tools_cr_dh": self.ui.plugin2_pref_form.tools2_checkrules_group.drill_size_cb,
            "tools_cr_dh_val": self.ui.plugin2_pref_form.tools2_checkrules_group.drill_size_entry,
            "tools_cr_slot": self.ui.plugin2_pref_form.tools2_checkrules_group.slot_size_cb,
            "tools_cr_slot_val": self.ui.plugin2_pref_form.tools2_checkrules_group.slot_size_entry,
            "tools_cr_h2o": self.ui.plugin2_pref_form.tools2_checkrules_group.hole2outline_cb,
            "tools_cr_h2o_val": self.ui.plugin2_pref_form.tools2_checkrules_group.hole2outline_entry,
            "tools_cr_h2c": self.ui.plugin2_pref_form.tools2_checkrules_group.hole2copper_cb,
            "tools_cr_h2c_val": self.ui.plugin2_pref_form.tools2_checkrules_group.hole2copper_entry,
            "tools_cr_iso": self.ui.plugin2_pref_form.tools2_checkrules_group.iso_cb,
            "tools_cr_iso_val": self.ui.plugin2_pref_form.tools2_checkrules_group.iso_entry,

            # QRCode Tool
            "tools_qrcode_version": self.ui.plugin2_pref_form.tools2_qrcode_group.version_entry,
            "tools_qrcode_error": self.ui.plugin2_pref_form.tools2_qrcode_group.error_radio,
            "tools_qrcode_box_size": self.ui.plugin2_pref_form.tools2_qrcode_group.bsize_entry,
            "tools_qrcode_border_size": self.ui.plugin2_pref_form.tools2_qrcode_group.border_size_entry,
            "tools_qrcode_qrdata": self.ui.plugin2_pref_form.tools2_qrcode_group.text_data,
            "tools_qrcode_polarity": self.ui.plugin2_pref_form.tools2_qrcode_group.pol_radio,
            "tools_qrcode_rounded": self.ui.plugin2_pref_form.tools2_qrcode_group.bb_radio,
            "tools_qrcode_fill_color": self.ui.plugin2_pref_form.tools2_qrcode_group.fill_color_entry,
            "tools_qrcode_back_color": self.ui.plugin2_pref_form.tools2_qrcode_group.back_color_entry,
            "tools_qrcode_sel_limit": self.ui.plugin2_pref_form.tools2_qrcode_group.sel_limit_entry,
            "tools_qrcode_version_auto": self.ui.plugin2_pref_form.tools2_qrcode_group.version_auto_cb,
            "tools_qrcode_mask_pattern": self.ui.plugin2_pref_form.tools2_qrcode_group.mask_pattern_combo,
            "tools_qrcode_min_module": self.ui.plugin2_pref_form.tools2_qrcode_group.min_module_entry,
            "tools_qrcode_rotation": self.ui.plugin2_pref_form.tools2_qrcode_group.rotation_radio,
            "tools_qrcode_mirror": self.ui.plugin2_pref_form.tools2_qrcode_group.mirror_cb,
            "tools_qrcode_placement": self.ui.plugin2_pref_form.tools2_qrcode_group.placement_radio,
            "tools_qrcode_anchor": self.ui.plugin2_pref_form.tools2_qrcode_group.anchor_radio,
            "tools_qrcode_multi": self.ui.plugin2_pref_form.tools2_qrcode_group.multi_cb,
            "tools_qrcode_serial_start": self.ui.plugin2_pref_form.tools2_qrcode_group.serial_start_entry,
            "tools_qrcode_serial_step": self.ui.plugin2_pref_form.tools2_qrcode_group.serial_step_entry,
            "tools_qrcode_serial_pad": self.ui.plugin2_pref_form.tools2_qrcode_group.serial_pad_entry,
            "tools_qrcode_output": self.ui.plugin2_pref_form.tools2_qrcode_group.output_radio,
            "tools_qrcode_margin": self.ui.plugin2_pref_form.tools2_qrcode_group.margin_entry,

            # Copper Thieving Tool
            "tools_copper_thieving_clearance": self.ui.plugin2_pref_form.tools2_cfill_group.clearance_entry,
            "tools_copper_thieving_margin": self.ui.plugin2_pref_form.tools2_cfill_group.margin_entry,
            "tools_copper_thieving_area": self.ui.plugin2_pref_form.tools2_cfill_group.area_entry,
            "tools_copper_thieving_reference": self.ui.plugin2_pref_form.tools2_cfill_group.reference_combo,
            "tools_copper_thieving_box_type": self.ui.plugin2_pref_form.tools2_cfill_group.bbox_type_radio,
            "tools_copper_thieving_circle_steps": self.ui.plugin2_pref_form.tools2_cfill_group.circlesteps_entry,
            "tools_copper_thieving_fill_type": self.ui.plugin2_pref_form.tools2_cfill_group.fill_type_combo,
            "tools_copper_thieving_dots_dia": self.ui.plugin2_pref_form.tools2_cfill_group.dot_dia_entry,
            "tools_copper_thieving_dots_spacing": self.ui.plugin2_pref_form.tools2_cfill_group.dot_spacing_entry,
            "tools_copper_thieving_squares_size": self.ui.plugin2_pref_form.tools2_cfill_group.square_size_entry,
            "tools_copper_thieving_squares_spacing":
                self.ui.plugin2_pref_form.tools2_cfill_group.squares_spacing_entry,
            "tools_copper_thieving_lines_size": self.ui.plugin2_pref_form.tools2_cfill_group.line_size_entry,
            "tools_copper_thieving_lines_spacing": self.ui.plugin2_pref_form.tools2_cfill_group.lines_spacing_entry,
            "tools_copper_thieving_rb_margin": self.ui.plugin2_pref_form.tools2_cfill_group.rb_margin_entry,
            "tools_copper_thieving_rb_thickness": self.ui.plugin2_pref_form.tools2_cfill_group.rb_thickness_entry,
            "tools_copper_thieving_only_apds": self.ui.plugin2_pref_form.tools2_cfill_group.only_pads_cb,
            "tools_copper_thieving_mask_clearance": self.ui.plugin2_pref_form.tools2_cfill_group.clearance_ppm_entry,
            "tools_copper_thieving_geo_choice": self.ui.plugin2_pref_form.tools2_cfill_group.ppm_choice_combo,

            # Fiducials Tool
            "tools_fiducials_dia": self.ui.plugin2_pref_form.tools2_fiducials_group.dia_entry,
            "tools_fiducials_margin": self.ui.plugin2_pref_form.tools2_fiducials_group.margin_entry,
            "tools_fiducials_mode": self.ui.plugin2_pref_form.tools2_fiducials_group.mode_radio,
            "tools_fiducials_second_pos": self.ui.plugin2_pref_form.tools2_fiducials_group.pos_radio,
            "tools_fiducials_type": self.ui.plugin2_pref_form.tools2_fiducials_group.fid_type_combo,
            "tools_fiducials_line_thickness": self.ui.plugin2_pref_form.tools2_fiducials_group.line_thickness_entry,
            "tools_fiducials_big_cursor": self.ui.plugin2_pref_form.tools2_fiducials_group.big_cursor_cb,

            # Extract Drills Tool
            "tools_extract_hole_type": self.ui.plugin2_pref_form.tools2_edrills_group.method_radio,
            "tools_extract_hole_fixed_dia": self.ui.plugin2_pref_form.tools2_edrills_group.dia_entry,
            "tools_extract_hole_prop_factor": self.ui.plugin2_pref_form.tools2_edrills_group.factor_entry,
            "tools_extract_circular_ring": self.ui.plugin2_pref_form.tools2_edrills_group.circular_ring_entry,
            "tools_extract_oblong_ring": self.ui.plugin2_pref_form.tools2_edrills_group.oblong_ring_entry,
            "tools_extract_square_ring": self.ui.plugin2_pref_form.tools2_edrills_group.square_ring_entry,
            "tools_extract_rectangular_ring": self.ui.plugin2_pref_form.tools2_edrills_group.rectangular_ring_entry,
            "tools_extract_others_ring": self.ui.plugin2_pref_form.tools2_edrills_group.other_ring_entry,
            "tools_extract_circular": self.ui.plugin2_pref_form.tools2_edrills_group.circular_cb,
            "tools_extract_oblong": self.ui.plugin2_pref_form.tools2_edrills_group.oblong_cb,
            "tools_extract_square": self.ui.plugin2_pref_form.tools2_edrills_group.square_cb,
            "tools_extract_rectangular": self.ui.plugin2_pref_form.tools2_edrills_group.rectangular_cb,
            "tools_extract_others": self.ui.plugin2_pref_form.tools2_edrills_group.other_cb,
            "tools_extract_sm_clearance": self.ui.plugin2_pref_form.tools2_edrills_group.clearance_entry,
            "tools_extract_cut_margin": self.ui.plugin2_pref_form.tools2_edrills_group.margin_cut_entry,
            "tools_extract_cut_thickness": self.ui.plugin2_pref_form.tools2_edrills_group.thick_cut_entry,
            "tools_extract_oblong_slots": self.ui.plugin2_pref_form.tools2_edrills_group.oblong_slots_cb,
            "tools_extract_include_regions": self.ui.plugin2_pref_form.tools2_edrills_group.include_regions_cb,
            "tools_extract_cut_shape": self.ui.plugin2_pref_form.tools2_edrills_group.cut_shape_radio,
            "tools_extract_all_selected": self.ui.plugin2_pref_form.tools2_edrills_group.all_selected_cb,

            # Punch Gerber Tool
            "tools_punch_hole_type": self.ui.plugin2_pref_form.tools2_punch_group.hole_size_radio,
            "tools_punch_hole_fixed_dia": self.ui.plugin2_pref_form.tools2_punch_group.dia_entry,
            "tools_punch_hole_prop_factor": self.ui.plugin2_pref_form.tools2_punch_group.factor_entry,
            "tools_punch_circular_ring": self.ui.plugin2_pref_form.tools2_punch_group.circular_ring_entry,
            "tools_punch_oblong_ring": self.ui.plugin2_pref_form.tools2_punch_group.oblong_ring_entry,
            "tools_punch_square_ring": self.ui.plugin2_pref_form.tools2_punch_group.square_ring_entry,
            "tools_punch_rectangular_ring": self.ui.plugin2_pref_form.tools2_punch_group.rectangular_ring_entry,
            "tools_punch_others_ring": self.ui.plugin2_pref_form.tools2_punch_group.other_ring_entry,
            "tools_punch_circular": self.ui.plugin2_pref_form.tools2_punch_group.circular_cb,
            "tools_punch_oblong": self.ui.plugin2_pref_form.tools2_punch_group.oblong_cb,
            "tools_punch_square": self.ui.plugin2_pref_form.tools2_punch_group.square_cb,
            "tools_punch_rectangular": self.ui.plugin2_pref_form.tools2_punch_group.rectangular_cb,
            "tools_punch_others": self.ui.plugin2_pref_form.tools2_punch_group.other_cb,

            # Invert Gerber Tool
            "tools_invert_margin": self.ui.plugin2_pref_form.tools2_invert_group.margin_entry,
            "tools_invert_join_style": self.ui.plugin2_pref_form.tools2_invert_group.join_radio,
            "tools_invert_source": self.ui.plugin2_pref_form.tools2_invert_group.source_radio,
            "tools_invert_reference": self.ui.plugin2_pref_form.tools2_invert_group.reference_radio,
            "tools_invert_ref_area": self.ui.plugin2_pref_form.tools2_invert_group.ref_area_radio,

            # Etch Compensation Tool
            "tools_etch_thickness": self.ui.plugin2_pref_form.tools2_etch_group.thickness_entry,
            "tools_etch_ratio": self.ui.plugin2_pref_form.tools2_etch_group.ratio_radio,
            "tools_etch_factor": self.ui.plugin2_pref_form.tools2_etch_group.factor_entry,
            "tools_etch_etchant": self.ui.plugin2_pref_form.tools2_etch_group.etchant_combo,
            "tools_etch_offset": self.ui.plugin2_pref_form.tools2_etch_group.offset_entry,
            "tools_etch_suffix": self.ui.plugin2_pref_form.tools2_etch_group.suffix_entry,

            # Utilities
            # File associations
            "fa_excellon": self.ui.util_pref_form.fa_excellon_group.exc_list_text,
            "fa_gcode": self.ui.util_pref_form.fa_gcode_group.gco_list_text,
            # "fa_geometry": self.ui.util_pref_form.fa_geometry_group.close_paths_cb,
            "fa_gerber": self.ui.util_pref_form.fa_gerber_group.grb_list_text,
            "util_autocomplete_keywords": self.ui.util_pref_form.kw_group.kw_list_text,

        }

        from appPlugins.ToolPhotoCarve.PhotoCarveModel import DEFAULTS, PHOTOCARVE_KEYS
        self.defaults_form_fields.update({
            key: getattr(self.ui.plugin_eng_pref_form.tools_photocarve_group, name + '_entry')
            for name, key in zip(DEFAULTS, PHOTOCARVE_KEYS)
        })

    def _pref(self, key, source=None):
        """Read from the applicable form scope, then the loaded preferences, then the factory value (warned once)."""
        storage = self._source(key) if source is None else source
        if key in storage:
            return storage[key]
        if key in self.defaults:
            return self.defaults[key]
        return factory_fallback(key, self.defaults.factory_defaults)

    def _source(self, key):
        """Return the storage that the Preferences form shows for this key."""
        if self.scope == 'project' and is_project_key(key):
            return self.ui.app.options
        return self.defaults

    def _form_modes(self):
        """The Film modes that the form shows now."""
        return {mode: self.defaults_form_fields[mode].get_value() for mode, __ in CONDITIONAL.values()
                if mode in self.defaults_form_fields}

    def _draft_shown(self, key, value, units):
        """The number that was typed in `units`, as the form shows it now (in the units of the form)."""
        return convert_options({**self._form_modes(), key: value}, units, self._shown_units, (key,)).get(key, value)

    def _draft_source(self):
        """The canonical-MM values that the form shows while an import waits, or None without an import."""
        if self._defaults_draft is None:
            return None
        source = dict(self.defaults)
        if self.scope == 'project':
            source.update(deepcopy(dict(self.ui.app.options.options)))
            source.update(convert_options(dict(self.ui.app.options.options), self._shown_units, 'MM'))
        source.update(self._defaults_draft)
        return source

    def _pref_alpha(self, key):
        """
        Return the alpha (0 to 255) of a colour preference. A '#RRGGBB' colour is opaque. A value that is not a colour
        is treated as opaque.
        """
        value = self._pref(key)
        if isinstance(value, str) and _COLOR_RE.fullmatch(value) and len(value) == 9:
            return int(value[7:9], 16)
        return 255

    def _alpha_color(self, key, value):
        """
        Return the value to store for a colour of alpha_color_keys. The colour field accepts any hex text: a '#RRGGBB'
        colour gets the alpha of the stored colour. Invalid edits keep the stored colour, or opaque black if
        the stored colour is also invalid.
        """
        for color in (value, self._pref(key)):
            if isinstance(color, str) and _COLOR_RE.fullmatch(color):
                if color is not value:
                    self.ui.app.log.warning("Preferences: %s %r is not a colour, kept %s" % (key, value, color))
                return color if len(color) == 9 else color + '%02x' % self._pref_alpha(key)
        return '#000000ff'

    _shown_values = None
    _shown_units = 'MM'
    _shown_film_axes = None
    _defaults_draft = None
    scope = 'defaults'
    _draft_baseline = {}
    _resolving_edits = False
    _writing_form = False

    def _replaced_edits(self, edited, values):
        """
        Return the typed edits that the incoming values replace: a key of the values, a Film entry whose mode the
        values change (the entry would change its meaning), a Film mode whose entries the values bring, and the
        entries of a replaced mode.
        """
        modes = {mode for mode, __ in CONDITIONAL.values()}
        replaced = set()
        for key in edited:
            if key in values:
                replaced.add(key)
            elif key in CONDITIONAL:
                mode = CONDITIONAL[key][0]
                if mode in values and values[mode] != self.defaults_form_fields[mode].get_value():
                    replaced.add(key)
            elif key in modes and any(axis in values for axis, (mode, __) in CONDITIONAL.items() if mode == key):
                replaced.add(key)
        replaced.update(key for key in edited if key in CONDITIONAL and CONDITIONAL[key][0] in replaced)
        return replaced

    def _is_hidden_edit(self, key, draft):
        """True if the hidden draft of a locked key is a typed edit, not the value that the form showed before."""
        value, units, __ = draft
        shown = self._draft_shown(key, value, units)
        baseline = (self._shown_values or {}).get(key)
        if isinstance(shown, (int, float)) and isinstance(baseline, (int, float)):
            return abs(shown - baseline) > 1e-9
        return shown != baseline

    def stage_defaults(self, values, *, keep_edits=True):
        """
        Merge canonical-MM Defaults values without publishing them to either live model.

        The typed edits of keys that are not in the values stay in the form as pending edits; a key of the values
        takes the incoming value and the user is told. Restore Defaults passes keep_edits=False.
        """
        typed = {}
        drafts = {}
        modes = {}
        replaced = set()
        old_units = self._shown_units
        if keep_edits and self._shown_values is not None:
            edited = self._edited_values()
            replaced = self._replaced_edits(edited, values)
            typed = {key: value for key, value in edited.items() if key not in replaced}
            # the number typed into a Film entry has the unit and the mode that the form showed
            modes = {mode: self.defaults_form_fields[mode].get_value() for mode, __ in CONDITIONAL.values()
                     if mode in self.defaults_form_fields}
            # a hidden edit of a locked key keeps its original value; an incoming value replaces it
            drafts = {key: draft for key, draft in self._locked_drafts.items() if key not in values}
            # a retyped field is no draft any more
            for key in [key for key in drafts if key in typed and drafts[key][2] != typed[key]]:
                del drafts[key]
            # the import replaces a typed edit that a machine profile hides
            replaced.update(key for key, draft in self._locked_drafts.items()
                            if key in values and key in self.locked and self._is_hidden_edit(key, draft))
        draft = {} if self._defaults_draft is None else dict(self._defaults_draft)
        self._draft_baseline = {**self._draft_baseline,
                                **{key: deepcopy(self.defaults.get(key)) for key in values if key not in draft}}
        draft.update(deepcopy(values))
        self._defaults_draft = draft
        self.defaults_write_form()
        self._locked_drafts = drafts
        if typed:
            exact = {}
            if self._shown_units != old_units:
                # convert from the number as it was typed, not from a widget that rounded it
                for key, value in typed.items():
                    original, units = (drafts[key][0], drafts[key][1]) if key in drafts else (value, old_units)
                    converted = convert_options({**modes, key: original}, units, self._shown_units, (key,))
                    if key in converted or key in drafts:
                        typed[key] = converted.get(key, original)
                        exact[key] = (original, units)
            self._writing_form = True
            try:
                # the modes first: they set the range of their entries
                for key in sorted(typed, key=lambda name: name not in modes):
                    self.defaults_form_fields[key].set_value(typed[key])
                for key, (original, units) in exact.items():
                    drafts[key] = (original, units, self.defaults_form_fields[key].get_value())
            finally:
                self._writing_form = False
        if replaced:
            self.inform.emit('[WARNING_NOTCL] %s %s' % (
                _("The import replaced typed Preferences values that were not applied:"), ', '.join(sorted(replaced))))
        self.on_preferences_edited()

    def accept_defaults_import(self, values):
        """Stage an open-window import, or save it transactionally when Preferences is closed."""
        window = self._window()
        if not self.change_scope('defaults'):
            return 'cancelled'
        self.stage_defaults(values)
        if window is not None and window.isVisible():
            return 'ok'
        result = self.on_save_button(save_to_file=True)
        if result != 'ok':
            self.discard_edits()
        return result

    def _edited_values(self):
        edited = {}
        for key, field in self.defaults_form_fields.items():
            if key in self.locked or (self.scope == 'project' and not is_project_key(key)):
                continue
            try:
                value = field.get_value()
                if (key in self._locked_drafts or self._shown_values is None or key not in self._shown_values or
                        value != self._shown_values[key]):
                    edited[key] = value
            except Exception as err:
                self.ui.app.log.error("Preferences: could not read %s: %s", key, err)
        return edited

    def has_pending_edits(self) -> bool:
        return self._defaults_draft is not None or (
            self._shown_values is not None and bool(self._locked_drafts or self._edited_values()))

    def resolve_pending_edits(self, *, interactive=True) -> bool:
        """Resolve before a transition. Noninteractive callers never ask or alter the form."""
        if self.ui.app.headless is True:
            return True
        if not self.has_pending_edits():
            return True
        if not interactive:
            if self.scope == 'project':
                self.inform.emit('[WARNING_NOTCL] %s' % _(
                    'Apply or discard pending Project Preferences edits before changing projects.'))
                return False
            return True
        msgbox = FCMessageBox(parent=self.ui)
        msgbox.setWindowTitle(_('Pending Preferences edits'))
        msgbox.setText(_('Apply the pending Preferences edits before continuing?'))
        msgbox.setIcon(QtWidgets.QMessageBox.Icon.Question)
        apply_button = msgbox.addButton(_('Apply'), QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        discard_button = msgbox.addButton(_('Discard'), QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
        msgbox.addButton(_('Cancel'), QtWidgets.QMessageBox.ButtonRole.RejectRole)
        msgbox.setDefaultButton(apply_button)
        msgbox.exec()
        response = msgbox.clickedButton()
        if response == discard_button:
            self.discard_edits()
            return True
        if response != apply_button:
            return False
        self._resolving_edits = True
        try:
            return self.on_save_button(save_to_file=False) == 'ok' and not self.has_pending_edits()
        finally:
            self._resolving_edits = False

    def change_scope(self, scope) -> bool:
        if scope == self.scope:
            return True
        if not self.resolve_pending_edits():
            return False
        self.scope = scope
        self.defaults_write_form()
        window = self._window()
        if window is not None:
            window.update_scope()
        return True

    def project_changed(self):
        """Reload only a clean GUI form after a project switch, load or reset."""
        if self.ui.app.headless is not True and not self.has_pending_edits():
            self.defaults_write_form()

    def snapshot_unit_view(self):
        """Capture the displayed Preferences independently of the full-precision model."""
        modes = {mode for mode, _ in CONDITIONAL.values()}
        fields = []
        for key in sorted(self.defaults_form_fields, key=lambda key: key not in modes):
            widget = self.defaults_form_fields[key]
            bounds = (widget.minimum(), widget.maximum()) if isinstance(
                widget, (QtWidgets.QSpinBox, QtWidgets.QDoubleSpinBox)) else None
            fields.append((key, widget, widget.get_value(), bounds))
        # A form write replaces these containers before touching any widgets.
        return fields, (self._shown_units, self._shown_values, self._shown_film_axes, self._locked_drafts)

    def restore_unit_view(self, snapshot) -> bool:
        """Restore the old edit baseline and try every field, even if one fails."""
        fields, baseline = snapshot
        self._shown_units, self._shown_values, self._shown_film_axes, self._locked_drafts = baseline
        restored = True
        for key, widget, value, bounds in fields:
            try:
                with QtCore.QSignalBlocker(widget):
                    # Mode signals are blocked; restore the old range explicitly before the value.
                    if bounds is not None and (widget.minimum(), widget.maximum()) != bounds:
                        widget.setRange(*bounds)
                    if widget.get_value() != value:
                        widget.set_value(value)
            except Exception:
                restored = False
                self.ui.app.log.error('Could not restore Preferences field %s after unit rollback', key)
        return restored

    def defaults_read_form(self, keys=None):
        """
        Read edited fields, optionally restricted to keys, without accepting an unrelated pending draft.
        Canonical drafts and later form edits go only to the selected store.

        :return: None
        """
        if self._writing_form:
            return
        options = self.ui.app.options if self.scope == 'project' else self.defaults
        project_before = deepcopy(dict(self.ui.app.options.options)) if self.scope == 'project' else None
        edited = self._edited_values()
        if keys is not None:
            # Workspace actions own application keys, even while Project scope is selected.
            edited = {key: self.defaults_form_fields[key].get_value() for key in keys
                      if key not in self.locked and (self._shown_values is None or
                          self.defaults_form_fields[key].get_value() != self._shown_values.get(key))}
        else:
            # Publish the full-precision draft first. Widget snapshots identify only edits made afterwards.
            if self._defaults_draft is not None:
                # An import keeps the value of a key that a machine profile locks: the form shows the profile value
                # until the unlock. A hidden edit of that key must not overwrite the import later.
                draft = {key: value for key, value in self._defaults_draft.items() if
                         (self.scope == 'defaults' or (is_project_key(key) and key not in self.locked)) and
                         (is_project_key(key) or self.defaults.get(key) == self._draft_baseline.get(key) or
                          key in edited)}
                if self.scope == 'project':
                    modes = {mode: options.get(mode) for mode, _ in CONDITIONAL.values()}
                    draft.update(convert_options({**modes, **draft}, 'MM', options.get('units', 'MM'), draft))
                options.update(deepcopy(draft))
                self._defaults_draft = None
                self._draft_baseline = {}
        units = options.get('units', 'MM') if self.scope == 'project' else 'MM'
        # A Film entry and its shown mode make up one setting. Keep them together
        # when the destination project or the defaults use a different mode.
        if self._shown_values is not None:
            for key, (mode, _) in CONDITIONAL.items():
                if key in edited and mode not in edited and mode in self._shown_values:
                    shown_mode = self._shown_values[mode]
                    if shown_mode != options.get(mode):
                        edited[mode] = shown_mode
        effective = {mode: options.get(mode) for mode, _ in CONDITIONAL.values()}
        effective.update(edited)
        canonical = convert_options(effective, self._shown_units, 'MM', edited)
        project = convert_options(effective, self._shown_units, units, edited)
        # A changed mode also changes the meaning of its untouched axes. Use the numbers
        # from the form before display rounding, in the selected mode, not the destination's old numbers.
        for key, value in (self._shown_film_axes or {}).items():
            mode, _ = CONDITIONAL[key]
            if mode not in edited or key in edited or key in self.locked:
                continue
            group = {mode: edited[mode], key: value}
            if options.get(mode) != edited[mode]:
                options[key] = convert_options(group, self._shown_units, units).get(key, value)

        drafts = dict(self._locked_drafts)
        for key in drafts.keys() & edited.keys():
            value, draft_units, displayed = drafts[key]
            if edited[key] == displayed:
                # Convert straight from the original draft, not from the rounded restored widget.
                canonical[key] = convert_options({**effective, key: value}, draft_units, 'MM', (key,)).get(key, value)
                project[key] = convert_options({**effective, key: value}, draft_units, units, (key,)).get(key, value)
        # The Sender form always shows mm, independent of the project. If a value of a group that is stored in
        # inches is edited, move the whole group to mm without rounding its untouched values.
        for units_key, lengths in SENDER_UNIT_GROUPS.items():
            if self.defaults.get(units_key) != 'IN' or not any(key in edited for key in lengths):
                continue
            for key in lengths:
                if key not in edited:
                    value = self._pref(key)
                    if isinstance(value, (int, float)):
                        self.defaults[key] = value * 25.4
            self.defaults[units_key] = 'MM'
        for option, value in edited.items():
            try:
                if option in self.alpha_color_keys:
                    value = self._alpha_color(option, value)
                if not is_project_key(option):
                    self.defaults[option] = canonical.get(option, value)
                elif self.scope == 'defaults':
                    self.defaults[option] = canonical.get(option, value)
                else:
                    options[option] = project.get(option, value)
                if self._shown_values is not None:
                    self._shown_values[option] = edited[option]
                if self._shown_film_axes is not None and option in CONDITIONAL:
                    self._shown_film_axes[option] = edited[option]
                drafts.pop(option, None)
            except Exception as e:
                self.ui.app.log.error("App.defaults_read_form() --> %s" % str(e))
                raise
        # Older versions read this flag. A reload can leave it stale even without a combo edit.
        if (keys is None or 'tools_cutout_depth_strategy' in edited) and 'tools_cutout_depth_strategy' not in self.locked:
            strategy = options.get('tools_cutout_depth_strategy')
            if strategy is not None and options.get('tools_cutout_mdepth') != (strategy == 'multi'):
                options['tools_cutout_mdepth'] = strategy == 'multi'
        self._locked_drafts = drafts
        if project_before is not None and dict(self.ui.app.options.options) != project_before:
            if self.ui.app.projects is not None:
                self.ui.app.projects.mark_settings_changed()
            else:
                self.ui.app.settings_changed = True
                self.ui.app.should_we_save = True

    def defaults_write_form(self, factor=None, fl_units=None, source_dict=None, *, keep_locked_drafts=False):
        """
        Will set the values for all the GUI elements in Preferences GUI based on the values found in the
        self.defaults dictionary.

        :param factor:          will apply a factor to the values that written in the GUI elements
        :param fl_units:        current measuring units in FlatCAM: Metric or Inch
        :param source_dict:     the repository of options, usually is the self.defaults
        :param keep_locked_drafts: keep edits hidden by profile locks during an Apply refresh
        :return: None
        """

        if self.ui.app.headless is True:
            return
        window = self._window()
        if window is not None and self.scope == 'defaults':
            window.update_scope()
        self._shown_units = self.ui.app.options.get('units', 'MM')
        if source_dict is None:
            source_dict = self._draft_source()
        self._shown_values = {}
        self._shown_film_axes = {}
        self._locked_drafts = {key: self._locked_drafts[key] for key in self.locked.keys() & self._locked_drafts.keys()
                               } if keep_locked_drafts else {}
        self._writing_form = True
        try:
            for option in self.defaults_form_fields:
                self.defaults_write_form_field(option, factor=factor, units=fl_units, defaults_dict=source_dict)
            for option, widget in self.defaults_form_fields.items():
                try:
                    self._shown_values[option] = widget.get_value()
                except Exception as err:
                    self.ui.app.log.debug("Preferences: could not snapshot %s: %s", option, err)
        finally:
            self._writing_form = False
        # the external ATC positioning choice is shown only while ATC is on (a reload may not toggle it)
        self.ui.cncjob_pref_form.cncjob_gen_group.update_atc_external_xy_visibility()
        window = self._window()
        if window is not None:
            window.update_scope()

    def defaults_write_form_field(self, field, factor=None, units=None, defaults_dict=None):
        """
        Basically it is the worker in the self.defaults_write_form()

        :param field:           the GUI element in Preferences GUI to be updated
        :param factor:          factor to be applied to the field parameter
        :param units:           current FlatCAM measuring units
        :param defaults_dict:   the defaults storage
        :return:                None, it updates GUI elements
        """

        def_dict = self._source(field) if defaults_dict is None else defaults_dict

        try:
            if field in self.locked_values:
                self.defaults_form_fields[field].set_value(self.locked_values[field])
                return
            value = self._pref(field, def_dict)
            source_units = 'MM'
            if defaults_dict is None and self.scope == 'project' and is_project_key(field) and field in def_dict:
                source_units = def_dict.get('units', 'MM')
            if source_units != self._shown_units:
                conversion = {field: value}
                if field in CONDITIONAL:
                    mode, _ = CONDITIONAL[field]
                    conversion[mode] = self._pref(mode, def_dict)
                value = convert_options(conversion, source_units, self._shown_units, (field,)).get(field, value)
            if field == 'tools_grbl_toolchange_plate' and value in (None, 'none'):
                value = 'disabled'
            units_key = SENDER_UNITS_KEYS.get(field)
            if units_key and isinstance(value, (int, float)) and self._pref(units_key, def_dict) == 'IN':
                value *= 25.4
            # log.debug("value is " + str(value) + " and factor is "+str(factor))
            if (factor is not None and not isinstance(value, str) and units_key is None and
                    not field.startswith('tools_grbl_toolchange_')):
                value *= factor

            form_field = self.defaults_form_fields[field]
            if units is None:
                form_field.set_value(value)
                if self._shown_film_axes is not None and field in CONDITIONAL:
                    self._shown_film_axes[field] = value
            elif (units == 'IN' or units == 'MM') and (field == 'global_gridx' or field == 'global_gridy'):
                form_field.set_value(value)
        except KeyError:
            pass
        except AttributeError:
            self.ui.app.log.debug(field)

    def show_preferences_gui(self):
        """
        Called to initialize and show the Preferences appGUI

        :return: None
        """
        self.scope = 'defaults'
        self.discard_edits()
        self._window().update_scope()

        self.pref_connect()

        # Initialize the color box's color in Preferences -> Global -> Colors
        self.__init_color_pickers()

        # log.debug("Finished Preferences GUI form initialization.")

    def _window(self):
        """The Preferences window, None before its first opening."""
        return getattr(self.ui, 'preferences_window', None)

    def pref_connect(self):
        self.pref_disconnect()

        # the buttons of the window are connected by the window
        prepare_update_files = getattr(self.ui.app, "prepare_update_files", None)
        if callable(prepare_update_files):
            self.ui.general_pref_form.general_app_group.prepare_update_files_btn.clicked.connect(
                prepare_update_files
            )

    def pref_disconnect(self):
        try:
            self.ui.general_pref_form.general_app_group.prepare_update_files_btn.clicked.disconnect()
        except Exception:
            pass

    def __init_color_pickers(self):
        # Init Gerber Plot Colors
        self.ui.gerber_pref_form.gerber_gen_group.fill_color_entry.set_value(self._pref('gerber_plot_fill'))
        self.ui.gerber_pref_form.gerber_gen_group.line_color_entry.set_value(self._pref('gerber_plot_line'))

        self.ui.gerber_pref_form.gerber_gen_group.gerber_alpha_entry.set_value(
            self._pref_alpha('gerber_plot_fill'))    # alpha

        # Init Excellon Plot Colors
        self.ui.excellon_pref_form.excellon_gen_group.fill_color_entry.set_value(
            self._pref('excellon_plot_fill'))
        self.ui.excellon_pref_form.excellon_gen_group.line_color_entry.set_value(
            self._pref('excellon_plot_line'))

        self.ui.excellon_pref_form.excellon_gen_group.excellon_alpha_entry.set_value(
            self._pref_alpha('excellon_plot_fill'))

        # Init Geometry Plot Colors
        self.ui.geo_pref_form.geometry_gen_group.line_color_entry.set_value(
            self._pref('geometry_plot_line'))

        # Init CNCJob Travel Line Colors
        self.ui.cncjob_pref_form.cncjob_gen_group.tfill_color_entry.set_value(
            self._pref('cncjob_travel_fill'))
        self.ui.cncjob_pref_form.cncjob_gen_group.tline_color_entry.set_value(
            self._pref('cncjob_travel_line'))

        self.ui.cncjob_pref_form.cncjob_gen_group.cncjob_alpha_entry.set_value(
            self._pref_alpha('cncjob_travel_fill'))      # alpha

        # Init CNCJob Plot Colors
        self.ui.cncjob_pref_form.cncjob_gen_group.fill_color_entry.set_value(
            self._pref('cncjob_plot_fill'))

        self.ui.cncjob_pref_form.cncjob_gen_group.line_color_entry.set_value(
            self._pref('cncjob_plot_line'))

        # Init Left-Right Selection colors
        self.ui.general_pref_form.general_gui_group.sf_color_entry.set_value(self._pref('global_sel_fill'))
        self.ui.general_pref_form.general_gui_group.sl_color_entry.set_value(self._pref('global_sel_line'))

        self.ui.general_pref_form.general_gui_group.left_right_alpha_entry.set_value(
            self._pref_alpha('global_sel_fill'))

        # Init Right-Left Selection colors
        self.ui.general_pref_form.general_gui_group.alt_sf_color_entry.set_value(
            self._pref('global_alt_sel_fill'))
        self.ui.general_pref_form.general_gui_group.alt_sl_color_entry.set_value(
            self._pref('global_alt_sel_line'))

        self.ui.general_pref_form.general_gui_group.right_left_alpha_entry.set_value(
            self._pref_alpha('global_alt_sel_fill'))

        # Init Draw color and Selection Draw Color
        self.ui.general_pref_form.general_gui_group.draw_color_entry.set_value(
            self._pref('global_draw_color'))

        self.ui.general_pref_form.general_gui_group.sel_draw_color_entry.set_value(
            self._pref('global_sel_draw_color'))

        # Init Project Items color - Light Theme
        self.ui.general_pref_form.general_gui_group.proj_color_light_entry.set_value(
            self._pref('global_proj_item_color_light'))

        # Init Project Disabled Items color - Light Theme
        self.ui.general_pref_form.general_gui_group.proj_color_dis_light_entry.set_value(
            self._pref('global_proj_item_dis_color_light'))

        # Init Project Items color - Dark Theme
        self.ui.general_pref_form.general_gui_group.proj_color_dark_entry.set_value(
            self._pref('global_proj_item_color_dark'))

        # Init Project Disabled Items color - Dark Theme
        self.ui.general_pref_form.general_gui_group.proj_color_dis_dark_entry.set_value(
            self._pref('global_proj_item_dis_color_dark'))

        # Init Mouse Cursor color
        self.ui.general_pref_form.general_app_set_group.mouse_cursor_entry.set_value(
            self._pref('global_cursor_color'))

        # Init the Annotation CNC Job color
        self.ui.cncjob_pref_form.cncjob_adv_opt_group.annotation_fontcolor_entry.set_value(
            self._pref('cncjob_annotation_fontcolor'))

        # Init the Tool Film color
        self.ui.plugin_pref_form.tools_film_group.film_color_entry.set_value(
            self._pref('tools_film_color'))

        # Init the Tool QRCode colors
        self.ui.plugin2_pref_form.tools2_qrcode_group.fill_color_entry.set_value(
            self._pref('tools_qrcode_fill_color'))

        self.ui.plugin2_pref_form.tools2_qrcode_group.back_color_entry.set_value(
            self._pref('tools_qrcode_back_color'))

    def _capture_state(self):
        """Copy the models and the edit baseline that an Apply or a copy of the project settings can change."""
        app = self.ui.app
        active = app.projects.active if app.projects is not None else None
        return {
            'defaults': deepcopy(dict(self.defaults)),
            'options': deepcopy(dict(app.options.options)),
            'current': deepcopy(self.defaults.current_defaults),
            'view': deepcopy((self._shown_values, self._shown_film_axes, self._locked_drafts)),
            'draft': deepcopy(self._defaults_draft),
            'baseline': deepcopy(self._draft_baseline),
            'dirty': app.should_we_save,
            'active': active,
            'settings_changed': active.settings_changed if active is not None else False,
        }

    def _restore_state(self, state):
        """
        Put back what _capture_state() copied. The stores are replaced without their change callbacks: a callback
        that fails or reads a half restored store must not leave the rollback half done. The form stays as it is.
        """
        app = self.ui.app
        dict.clear(self.defaults.defaults)
        dict.update(self.defaults.defaults, state['defaults'])
        dict.clear(app.options.options)
        dict.update(app.options.options, state['options'])
        self.defaults.current_defaults = state['current']
        self._shown_values, self._shown_film_axes, self._locked_drafts = state['view']
        self._defaults_draft = state['draft']
        self._draft_baseline = state['baseline']
        app.should_we_save = state['dirty']
        if state['active'] is not None:
            state['active'].settings_changed = state['settings_changed']
        # the Gerber and Excellon classes keep copies of some values
        self.defaults.propagate_defaults()

    def on_save_button(self, save_to_file=True):
        """Apply to the selected store; return 'ok', 'failed' or 'portable_failed'.

        Resolver Apply defers appearance changes until the next start, without requesting a restart.
        Project Save accepts edits without writing application Preferences.
        """
        self.ui.app.log.debug("on_save_button() --> Applying preferences to file.")
        app = self.ui.app
        state = self._capture_state()
        defaults_before = state['defaults']

        if self.scope == 'project':
            try:
                self.defaults_read_form()
            except Exception:
                app.log.exception('Could not apply the project settings')
                self._restore_state(state)
                self.inform.emit('[ERROR_NOTCL] %s' % _("Could not apply the project settings."))
                return 'failed'
            self.defaults_write_form(keep_locked_drafts=True)
            self.preferences_changed_flag = False
            if self._window() is not None:
                self._window().set_edited(False)
                if save_to_file:
                    self._window().close_quietly()
            self.inform.emit('%s' % _('Project settings applied. Save the project to keep them in its file.'))
            return 'ok'

        # deal with appearance change
        appearance_settings = QtCore.QSettings("Open Source", "FlatCAM_EVO")
        if appearance_settings.contains("appearance"):
            appearance = appearance_settings.value('appearance', type=str)
        else:
            appearance = self._pref('global_appearance')

        styling = appearance_settings.value('styling', self._pref('global_styling'), type=str)

        canvas_changes = {}
        for name in CANVAS_DEFAULTS:
            key = 'global_' + name
            if key in self.defaults_form_fields and key not in self.locked:
                old_value = appearance_settings.value(name, self._pref(key), type=str)
                if self.defaults_form_fields[key].get_value() != old_value:
                    canvas_changes[key] = old_value

        should_restart = False
        appearance_new_val = self.ui.general_pref_form.general_gui_group.appearance_radio.get_value()
        styling_new_val = self.ui.general_pref_form.general_gui_group.styling_combo.get_value()
        custom_titlebar = self._pref("global_custom_titlebar")
        custom_titlebar_new_val = self.ui.general_pref_form.general_gui_group.custom_titlebar_cb.get_value()
        icon_changes = {}
        if self.scope == 'defaults' and not self._resolving_edits:
            for key in ('global_icon_set', 'global_icon_color_light', 'global_icon_color_dark',
                        'global_icon_secondary_light', 'global_icon_secondary_dark'):
                if key in self.defaults_form_fields and key not in self.locked:
                    old_value = self._pref(key)
                    if self.defaults_form_fields[key].get_value() != old_value:
                        icon_changes[key] = old_value

        if not self._resolving_edits and (
                appearance_new_val != appearance or styling_new_val != styling or canvas_changes or
                custom_titlebar_new_val != custom_titlebar or icon_changes):
            msgbox = FCMessageBox(parent=self.ui)
            title = _("Application will restart")
            txt = _("Are you sure you want to continue?")
            msgbox.setWindowTitle(title)  # taskbar still shows it
            msgbox.setWindowIcon(QtGui.QIcon(self.ui.app.resource_location + '/app128.png'))
            msgbox.setText('<b>%s</b>' % title)
            msgbox.setInformativeText(txt)
            msgbox.setIcon(QtWidgets.QMessageBox.Icon.Question)

            bt_yes = msgbox.addButton(_('Yes'), QtWidgets.QMessageBox.ButtonRole.YesRole)
            msgbox.addButton(_('Cancel'), QtWidgets.QMessageBox.ButtonRole.NoRole)

            msgbox.setDefaultButton(bt_yes)
            msgbox.exec()
            response = msgbox.clickedButton()

            if icon_changes:
                if response == bt_yes:
                    should_restart = True
                else:
                    for key, old_value in icon_changes.items():
                        self.defaults_form_fields[key].set_value(old_value)

            if appearance_new_val != appearance:
                if response == bt_yes:
                    should_restart = True
                else:
                    self.ui.general_pref_form.general_gui_group.appearance_radio.set_value(appearance)

            if styling_new_val != styling:
                if response == bt_yes:
                    should_restart = True
                else:
                    self.ui.general_pref_form.general_gui_group.styling_combo.set_value(styling)

            if canvas_changes:
                if response == bt_yes:
                    should_restart = True
                else:
                    for key, old_value in canvas_changes.items():
                        self.defaults_form_fields[key].set_value(old_value)

            if custom_titlebar_new_val != custom_titlebar:
                if response == bt_yes:
                    should_restart = True
                else:
                    self.ui.general_pref_form.general_gui_group.custom_titlebar_cb.set_value(custom_titlebar)

        # #############################################################################################################
        # ############################  Here is done the actual preferences updates  ##################################
        # #############################################################################################################
        # update the `defaults` dict from the Preferences UI form
        old_sparse_annotations = self._pref('cncjob_sparse_annotations')
        acceptance_failed = False
        try:
            self.defaults_read_form()
        except Exception:
            self.ui.app.log.exception('Could not apply Preferences')
            acceptance_failed = True
        portable_requested = bool(self._pref('global_portable')) if save_to_file else None
        if acceptance_failed or save_to_file or should_restart:
            if acceptance_failed or self.save_defaults(silent=True) is False:
                # Restore models and the Cancel baseline, but keep the user's form for a retry. A failed save has
                # already shown its own error.
                if acceptance_failed:
                    self.inform.emit('[ERROR_NOTCL] %s' % _("Could not apply Preferences."))
                self._restore_state(state)
                self.preferences_changed_flag = True
                if self._window() is not None:
                    self._window().set_edited(True)
                return 'failed'

        # All values are accepted before callbacks see the new defaults. A waiting draft never triggers them.
        if self.scope == 'defaults':
            self._follow_preferences(defaults_before)
            for key, value in self.defaults.items():
                if key not in defaults_before or defaults_before[key] != value:
                    app.options.options.callback(key)

        self.defaults_write_form(keep_locked_drafts=True)
        self.defaults.current_defaults = deepcopy(dict(self.defaults))
        self.preferences_changed_flag = False
        if self._window() is not None:
            self._window().set_edited(False)
        if save_to_file or should_restart:
            self.inform.emit('[success] %s' % _("Preferences saved."))
        else:
            self.inform.emit('%s' % _("Preferences applied."))
        if should_restart or self._resolving_edits:
            appearance_settings.setValue('appearance', appearance_new_val)
            appearance_settings.setValue('styling', styling_new_val)
            for name in CANVAS_DEFAULTS:
                appearance_settings.setValue(name, self._pref('global_' + name))
        # #############################################################################################################

        sparse_annotations = self._pref('cncjob_sparse_annotations')
        collection = self.ui.app.collection
        if old_sparse_annotations != sparse_annotations and collection is not None:
            for obj in collection.get_list():
                if obj.kind == 'cncjob':
                    obj.text_col.declutter = sparse_annotations
                    obj.text_col.update()

        # the keyboard shortcuts of the form work now; the menus and the F3 list show them
        shortcuts.apply_options(self.ui.app)
        shortcuts.apply_to_gui(self.ui.app)

        self._apply_terminal_font()
        self.ui.app.apply_dim_text(self._pref('global_dim_text'))
        if self.ui.title_bar is not None:
            self.ui.title_bar.set_hamburger(self._pref('global_hamburger_menu'))
            self.ui.title_bar.set_file_button(self._pref('global_titlebar_file_menu'))

        # A failed switch is reported and recovered inside; the font sizes and a requested restart still follow.
        portable_error = None if portable_requested is None else self._apply_portable_setting(portable_requested)
        portable_ok = portable_error is None

        settgs = QSettings("Open Source", "FlatCAM_EVO")

        # save the notebook font size
        fsize = self.ui.general_pref_form.general_app_set_group.notebook_font_size_spinner.get_value()
        settgs.setValue('notebook_font_size', fsize)

        # save the axis font size
        g_fsize = self.ui.general_pref_form.general_app_set_group.axis_font_size_spinner.get_value()
        settgs.setValue('axis_font_size', g_fsize)

        # save the textbox font size
        tb_fsize = self.ui.general_pref_form.general_app_set_group.textbox_font_size_spinner.get_value()
        settgs.setValue('textbox_font_size', tb_fsize)

        # save the HUD font size
        hud_fsize = self.ui.general_pref_form.general_app_set_group.hud_font_size_spinner.get_value()
        settgs.setValue('hud_font_size', hud_fsize)

        # This will write the setting to the platform specific storage.
        del settgs

        # After a failed portable switch the window stays open, so the user sees the error
        if save_to_file and portable_ok and self._window() is not None:
            # close the window
            self._window().close_quietly()

        if should_restart is True:
            if not portable_ok:
                # the app restarts now, so the status bar message would be missed
                self._show_portable_error(portable_error)
            self.ui.app.on_app_restart()

        return 'ok' if portable_ok else 'portable_failed'

    def _apply_terminal_font(self):
        """Give the open System Shell terminals the font of the Preferences (none is created for this)."""
        import sys
        module = sys.modules.get('appPlugins.ToolShell.SystemTerminal')
        if module is not None:
            module.SystemTerminal.apply_font_preferences(self._pref('terminal_font_family'),
                                                         self._pref('terminal_font_size'))

    def _show_portable_error(self, detail):
        msgbox = FCMessageBox(parent=self.ui)
        title = _("Could not change the portable setting.")
        msgbox.setWindowTitle(title)  # taskbar still shows it
        msgbox.setWindowIcon(QtGui.QIcon(self.ui.app.resource_location + '/app128.png'))
        msgbox.setText('<b>%s</b>' % title)
        msgbox.setInformativeText(detail)
        msgbox.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        bt_ok = msgbox.addButton(_('OK'), QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        msgbox.setDefaultButton(bt_ok)
        msgbox.exec()

    def _apply_portable_setting(self, requested):
        """
        Switch the settings folder after a successful Save.

        :param requested: the portable state read from the form before the preferences were reloaded
        :return:          None when all is well; the error text when the switch failed and the previous state
                          was put back
        """
        if sys.platform != 'win32' or data_path_from_env() is not None:
            return None

        old_portable = is_portable()
        if requested == old_portable:
            return None

        old_path = self.data_path
        if requested:
            try:
                retained = copy_newer(old_path, portable_dir())
                set_portable(True)
            except Exception as error:
                return self._restore_portable_setting(old_portable, old_path, error)
            if retained:
                self.inform.emit('%s' % _('Portable starts after a restart.'))
            else:
                self.data_path = portable_dir()
                self.ui.app.data_path = self.data_path
                configure_logging(self.data_path, headless=getattr(self.ui.app, 'headless', False))
                self.inform.emit('[success] %s' % _('Portable is on.'))
        else:
            try:
                set_portable(False)
            except Exception as error:
                return self._restore_portable_setting(old_portable, old_path, error)
            self.inform.emit('[success] %s' % _('Portable is off. The user data folder will be used after a restart.'))
        return None

    def _restore_portable_setting(self, old_portable, old_path, error):
        """Put back the portable flag and folder after a failed switch and report the error; returns its text."""
        self.data_path = old_path
        self.ui.app.data_path = old_path
        checkbox = self.ui.general_pref_form.general_app_group.portability_cb
        with QtCore.QSignalBlocker(checkbox):
            checkbox.set_value(old_portable)
        self.defaults['global_portable'] = old_portable
        self.defaults.current_defaults['global_portable'] = old_portable
        self.ui.app.log.error('Could not change the portable setting: %s' % str(error))
        self.inform.emit('[ERROR_NOTCL] %s %s' % (_('Could not change the portable setting.'), str(error)))
        detail = str(error)
        if self.save_defaults(silent=True) is False:
            # the saved file still holds the requested value: the form stays dirty so the user can retry Save
            self.preferences_changed_flag = True
            if self._window() is not None:
                self._window().set_edited(True)
            restore_failed = _('The preferences file could not be restored with the previous portable setting.')
            self.inform.emit('[ERROR_NOTCL] %s' % restore_failed)
            detail = '%s\n%s' % (detail, restore_failed)
        else:
            # the old setting was written back: the form shows it and holds no pending edit
            if self._shown_values is not None:
                self._shown_values['global_portable'] = checkbox.get_value()
            self.preferences_changed_flag = False
            if self._window() is not None:
                self._window().set_edited(False)
        return detail

    def on_restore_defaults_preferences(self):
        """
        Stage the application's factory default settings without changing live preferences.

        :return: None
        """
        self.ui.app.log.debug("on_restore_defaults_preferences()")
        self._defaults_draft = None
        self._draft_baseline = {}
        self._locked_drafts = {}
        self.stage_defaults({key: value for key, value in self.defaults.factory_defaults.items()
                             if key not in self.locked and (self.scope == 'defaults' or
                                 (is_project_key(key) and key in self.defaults_form_fields))})
        self.inform.emit('[success] %s' % _("Preferences default values are restored."))

    def _follow_preferences(self, before):
        """Follow accepted differences, including both axes whose Film mode changed."""
        keys = {key for key, value in self.defaults.items() if key not in before or before[key] != value}
        keys.update(key for key, (mode, _) in CONDITIONAL.items() if mode in keys)
        if keys and self.ui.app.projects is not None:
            self.ui.app.projects.follow_preferences(keys)

    def use_project_settings(self) -> bool:
        """Explicitly copy project settings to canonical-MM Preferences and persist atomically."""
        if self.has_pending_edits():
            self.inform.emit('[WARNING_NOTCL] %s' % _(
                "Apply or discard pending Preferences edits before using project settings."))
            return False
        state = self._capture_state()
        defaults_before = state['defaults']
        self.defaults.store_from_options(self.ui.app.options)
        if self.save_defaults() is False:
            self._restore_state(state)
            return False
        self._follow_preferences(defaults_before)
        self.defaults.current_defaults = deepcopy(dict(self.defaults))
        self.defaults_write_form()
        return True

    def _is_save_blocked(self, filename):
        """True if a failed legacy import blocks the write of this preferences file."""
        blocked_path = self.defaults.blocked_save_path
        return blocked_path is not None and (os.path.normcase(os.path.realpath(filename)) ==
                                             os.path.normcase(os.path.realpath(blocked_path)))

    def save_defaults_before_exit(self, restart=False) -> bool:
        """
        Save the Preferences before a quit or a restart.

        A file that a failed legacy import blocks is not saved on purpose: the exit goes on. On another write error
        the GUI asks Retry, exit without saving, or Cancel; there is no question in headless mode.

        :param restart: True for a restart, the question then says so
        :return:        True if the exit goes on, False if the app stays open
        """
        if self._is_save_blocked(os.path.join(self.data_path, AppDefaults.defaults_filename)):
            self.ui.app.log.warning('Preferences not saved on exit: the legacy import failed.')
            return True
        while self.save_defaults(silent=True) is False:
            if self.ui.app.headless is True:
                return False
            msgbox = FCMessageBox(parent=self.ui)
            title = _("The Preferences could not be saved.")
            msgbox.setWindowTitle(title)  # taskbar still shows it
            msgbox.setText('<b>%s</b>' % title)
            msgbox.setInformativeText(_("Restart without saving them?") if restart else
                                      _("Quit without saving them?"))
            msgbox.setIcon(QtWidgets.QMessageBox.Icon.Warning)
            bt_retry = msgbox.addButton(_("Retry"), QtWidgets.QMessageBox.ButtonRole.AcceptRole)
            bt_leave = msgbox.addButton(_("Restart without saving") if restart else _("Quit without saving"),
                                        QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
            msgbox.addButton(_("Cancel"), QtWidgets.QMessageBox.ButtonRole.RejectRole)
            msgbox.setDefaultButton(bt_retry)
            msgbox.exec()
            response = msgbox.clickedButton()
            if response == bt_leave:
                return True
            if response != bt_retry:
                return False
        return True

    def save_defaults(self, silent=False, data_path=None, first_time=False):
        """
        Saves application default options from ``self.defaults`` to the EVO preferences file.

        :param silent:      Whether to display a message in status bar or not; boolean
        :param data_path:   Override the directory for the preferences file, for example in portable mode.
        :param first_time:  Boolean. If True will execute some code when the app is run first time
        :return:            False if writing fails, otherwise None
        """
        self.ui.app.log.debug("App.PreferencesUIManager.save_defaults()")

        if data_path is None:
            data_path = self.data_path

        # Save the options to disk
        filename = os.path.join(data_path, AppDefaults.defaults_filename)
        if self._is_save_blocked(filename):
            self.ui.app.log.warning('Preferences save deferred after failed legacy import: %s', filename)
            self.inform.emit('[ERROR_NOTCL] %s' % _(
                "Preferences weren't saved because the legacy import failed. Restart to retry the import."))
            return False

        self.defaults.propagate_defaults()
        try:
            self.defaults.write(filename=filename)
        except Exception as e:
            self.ui.app.log.exception("save_defaults() --> Failed to write defaults to file %s" % str(e))
            self.inform.emit('[ERROR_NOTCL] %s %s' % (_("Failed to write defaults to file."), str(filename)))
            return False

        if not silent:
            self.inform.emit('[success] %s' % _("Preferences saved."))

    def on_preferences_edited(self):
        """
        Executed when a preference was changed in the Preferences window.
        Will show the Apply button in red.
        :return:
        """
        if self._writing_form or isinstance(self.sender(), QtWidgets.QScrollBar):
            return

        if self.preferences_changed_flag is False:
            self.inform.emit('[WARNING_NOTCL] %s' % _("Preferences edited but not saved."))

            if self._window() is not None:
                self._window().set_edited(True)

            self.preferences_changed_flag = True

    def on_close_preferences_tab(self, parent):
        """
        Close question of the window.

        :return: False when Save did not return 'ok', else True
        """
        self.ui.app.log.debug("Preferences GUI was closed.")
        if self.ignore_tab_close_event:
            return True

        # restore stylesheet to default for the statusBar icon
        status_style = self.ui.pref_status_label.styleSheet()
        self.ui.pref_status_label.setStyleSheet("")

        self.pref_disconnect()

        # stop the detection of edits
        if self._window() is not None:
            self._window().set_edit_tracking(self.on_preferences_edited, False)

        if self.has_pending_edits():
            msgbox = FCMessageBox(parent=self.ui)
            title = _('Save Preferences')
            txt = _('One or more values are changed.\n'
                    'Do you want to save?')
            msgbox.setWindowTitle(title)
            msgbox.setWindowIcon(QtGui.QIcon(self.ui.app.resource_location + '/app128.png'))
            msgbox.setText('<b>%s</b>' % title)
            msgbox.setInformativeText(txt)
            msgbox.setIconPixmap(app_icon(self.ui.app, 'save_as', 64).pixmap(64, 64))
            bt_yes = msgbox.addButton(_('Yes'), QtWidgets.QMessageBox.ButtonRole.YesRole)
            msgbox.addButton(_('No'), QtWidgets.QMessageBox.ButtonRole.NoRole)
            msgbox.setDefaultButton(bt_yes)
            msgbox.exec()
            if msgbox.clickedButton() == bt_yes:
                if self.on_save_button(save_to_file=True) != 'ok':
                    self.pref_connect()
                    self._window().set_edit_tracking(self.on_preferences_edited, True)
                    self.ui.pref_status_label.setStyleSheet(status_style)
                    return False
            else:
                self.discard_edits()
                self.inform.emit('')
        return True

    def discard_edits(self):
        """Discard the form and hidden locked edits, never a successful Apply."""
        self._defaults_draft = None
        self._draft_baseline = {}
        self.defaults_write_form()
        self.preferences_changed_flag = False
        if self._window() is not None:
            self._window().set_edited(False)

    def on_pref_close_button(self):
        self.ignore_tab_close_event = True
        self.ui.pref_status_label.setStyleSheet("")
        self.discard_edits()
        if self._window() is not None:
            self._window().close_quietly()

        self.inform.emit('%s' % _("Preferences closed without saving."))
        self.ignore_tab_close_event = False
