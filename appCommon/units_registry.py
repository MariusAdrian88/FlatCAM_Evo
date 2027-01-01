"""Unit kinds for factory options; unregistered options are not converted."""

import math
import re
from collections.abc import Mapping
from typing import TypeGuard


UNIT_KINDS: dict[str, str] = {
    'cncjob_annotation_fontcolor': 'none',
    'cncjob_annotation_fontsize': 'none',
    'cncjob_bed_max_x': 'length',
    'cncjob_bed_max_y': 'length',
    'cncjob_bed_offset_x': 'length',
    'cncjob_bed_offset_y': 'length',
    'cncjob_bed_skew_x': 'length',
    'cncjob_bed_skew_y': 'length',
    'cncjob_coords_decimals': 'none',
    'cncjob_coords_type': 'none',
    'cncjob_fr_decimals': 'none',
    'cncjob_plot_fill': 'none',
    'cncjob_plot_line': 'none',
    'cncjob_steps_per_circle': 'none',
    'cncjob_tooldia': 'length',
    'cncjob_travel_fill': 'none',
    'cncjob_travel_line': 'none',
    'document_font_color': 'none',
    'document_font_size': 'none',
    'document_font_sizes': 'none',
    'document_sel_color': 'none',
    'document_tab_size': 'none',
    'excellon_circle_steps': 'none',
    'excellon_circle_tolerance': 'fixed',
    'excellon_drill_tooldia': 'length',
    'excellon_editor_array_size': 'none',
    'excellon_editor_circ_angle': 'none',
    'excellon_editor_lin_angle': 'none',
    'excellon_editor_lin_pitch': 'length',
    'excellon_editor_newdia': 'length',
    'excellon_editor_sel_limit': 'none',
    'excellon_editor_slot_angle': 'none',
    'excellon_editor_slot_array_size': 'none',
    'excellon_editor_slot_circ_angle': 'none',
    'excellon_editor_slot_length': 'length',
    'excellon_editor_slot_lin_angle': 'none',
    'excellon_editor_slot_lin_pitch': 'length',
    'excellon_exp_decimals': 'none',
    'excellon_exp_integer': 'none',
    'excellon_format_lower_in': 'none',
    'excellon_format_lower_mm': 'none',
    'excellon_format_upper_in': 'none',
    'excellon_format_upper_mm': 'none',
    'excellon_plot_fill': 'none',
    'excellon_plot_line': 'none',
    'excellon_search_time': 'none',
    'excellon_slot_tooldia': 'length',
    'fa_gerber': 'none',
    'geometry_circle_steps': 'none',
    'geometry_circle_tolerance': 'fixed',
    'geometry_dxf_format': 'none',
    'geometry_editor_sel_limit': 'none',
    'geometry_plot_line': 'none',
    'geometry_seg_x': 'length',
    'geometry_seg_y': 'length',
    'gerber_aperture_buffer_factor': 'none',
    'gerber_aperture_scale_factor': 'none',
    'gerber_bboxmargin': 'length',
    'gerber_circle_steps': 'none',
    'gerber_circle_tolerance': 'fixed',
    'gerber_color_list': 'none',
    'gerber_editor_array_size': 'none',
    'gerber_editor_buff_f': 'length',
    'gerber_editor_circ_angle': 'none',
    'gerber_editor_lin_angle': 'none',
    'gerber_editor_lin_pitch': 'length',
    'gerber_editor_load': 'none',
    'gerber_editor_ma_high': 'area',
    'gerber_editor_ma_low': 'area',
    'gerber_editor_newcode': 'none',
    'gerber_editor_newdim': 'length_list',
    'gerber_editor_newsize': 'length',
    'gerber_editor_pads_tolerance': 'length',
    'gerber_editor_renumber_start': 'none',
    'gerber_editor_scale_f': 'none',
    'gerber_editor_sel_limit': 'none',
    'gerber_editor_snap_grid_x': 'length',
    'gerber_editor_snap_grid_y': 'length',
    'gerber_editor_snowman_position': 'none',
    'gerber_editor_snowman_size': 'none',
    'gerber_editor_step_repeat_columns': 'none',
    'gerber_editor_step_repeat_pitch_x': 'length',
    'gerber_editor_step_repeat_pitch_y': 'length',
    'gerber_editor_step_repeat_rows': 'none',
    'gerber_editor_teardrop_length': 'none',
    'gerber_editor_teardrop_width': 'none',
    'gerber_editor_track_edit_tolerance': 'none',
    'gerber_exp_decimals': 'none',
    'gerber_exp_integer': 'none',
    'gerber_noncoppermargin': 'length',
    'gerber_plot_fill': 'none',
    'gerber_plot_line': 'none',
    'gerber_save_filters': 'none',
    'gerber_simp_tolerance': 'fixed',
    'global_alt_sel_fill': 'none',
    'global_alt_sel_line': 'none',
    'global_axis_color': 'none',
    'global_axis_width': 'none',
    'global_background_timeout': 'none',
    'global_bookmarks': 'none',
    'global_bookmarks_limit': 'none',
    'global_camera_pane_width': 'none',
    'global_compression_level': 'none',
    'global_cursor_color': 'none',
    'global_cursor_size': 'none',
    'global_cursor_width': 'none',
    'global_defaults_save_period_ms': 'none',
    'global_draw_color': 'none',
    'global_grid_context_menu': 'fixed',
    'global_grid_major_every': 'none',
    'global_gridx': 'length',
    'global_gridy': 'length',
    'global_history_memory_mb': 'none',
    'global_history_steps': 'none',
    'global_hud_bg_color': 'none',
    'global_hud_offset': 'none',
    'global_icon_color_dark': 'none',
    'global_icon_color_light': 'none',
    'global_languages': 'none',
    'global_log_verbose': 'none',
    'global_origin_ring_radius': 'none',
    'global_origin_stub_length': 'none',
    'global_pan_button': 'none',
    'global_process_number': 'none',
    'global_proj_item_color_light': 'none',
    'global_proj_item_dis_color_dark': 'none',
    'global_proj_item_dis_color_light': 'none',
    'global_recent_limit': 'none',
    'global_sel_draw_color': 'none',
    'global_sel_fill': 'none',
    'global_sel_line': 'none',
    'global_serial': 'none',
    'global_shell_shape': 'none',
    'global_shortcuts': 'none',
    'global_snap_max': 'length',
    'global_stats': 'none',
    'global_tolerance': 'length',
    'global_tpdf_bmargin': 'length',
    'global_tpdf_lmargin': 'length',
    'global_tpdf_rmargin': 'length',
    'global_tpdf_tmargin': 'length',
    'global_update_url': 'none',
    'global_verbose_error_level': 'none',
    'global_welcome_collapsed': 'none',
    'global_welcome_last': 'none',
    'global_worker_number': 'none',
    'global_workspaceT': 'none',
    'global_zoom_ratio': 'none',
    'terminal_font_size': 'none',
    'text_editor_font_size': 'none',
    'text_editor_tab_width': 'none',
    'tools_2sided_drilldia': 'length',
    'tools_al_avoid_exc_holes_size': 'length',
    'tools_al_columns': 'none',
    'tools_al_controller': 'none',
    'tools_al_probe_depth': 'length',
    'tools_al_probe_fr': 'feedrate',
    'tools_al_probe_tip_dia': 'length',
    'tools_al_rows': 'none',
    'tools_al_travel_z': 'length',
    'tools_calc_electro_area': 'area',
    'tools_calc_electro_cdensity': 'fixed',
    'tools_calc_electro_growth': 'none',
    'tools_calc_electro_length': 'length',
    'tools_calc_electro_width': 'length',
    'tools_calc_vshape_cut_z': 'length',
    'tools_calc_vshape_tip_angle': 'none',
    'tools_calc_vshape_tip_dia': 'length',
    'tools_camera_alignment_tolerance': 'fixed',
    'tools_camera_alignment_tolerance_units': 'fixed',
    'tools_camera_cal_rotation': 'none',
    'tools_camera_offset_x': 'fixed',
    'tools_camera_offset_y': 'fixed',
    'tools_camera_reference_x': 'fixed',
    'tools_camera_reference_y': 'fixed',
    'tools_camera_rotation': 'none',
    'tools_camera_tolerance_units': 'fixed',
    'tools_camera_units': 'fixed',
    'tools_camera_verify_tolerance': 'fixed',
    'tools_camera_view_tolerance': 'fixed',
    'tools_camera_view_z': 'fixed',
    'tools_clearing_error': 'fixed',
    'tools_compare_added_color': 'none',
    'tools_compare_removed_color': 'none',
    'tools_compare_tolerance': 'length',
    'tools_copper_thieving_area': 'area',
    'tools_copper_thieving_circle_steps': 'none',
    'tools_copper_thieving_clearance': 'length',
    'tools_copper_thieving_dots_dia': 'length',
    'tools_copper_thieving_dots_spacing': 'length',
    'tools_copper_thieving_fill_type': 'none',
    'tools_copper_thieving_geo_choice': 'none',
    'tools_copper_thieving_lines_size': 'length',
    'tools_copper_thieving_lines_spacing': 'length',
    'tools_copper_thieving_margin': 'length',
    'tools_copper_thieving_mask_clearance': 'length',
    'tools_copper_thieving_rb_margin': 'length',
    'tools_copper_thieving_rb_thickness': 'length',
    'tools_copper_thieving_reference': 'none',
    'tools_copper_thieving_squares_size': 'length',
    'tools_copper_thieving_squares_spacing': 'length',
    'tools_cr_c2c_val': 'length',
    'tools_cr_c2o_val': 'length',
    'tools_cr_dh_val': 'length',
    'tools_cr_h2c_val': 'length',
    'tools_cr_h2h_val': 'length',
    'tools_cr_h2o_val': 'length',
    'tools_cr_iso_val': 'length',
    'tools_cr_ri_val': 'length',
    'tools_cr_s2o_val': 'length',
    'tools_cr_s2s_val': 'length',
    'tools_cr_s2sm_val': 'length',
    'tools_cr_slot_val': 'length',
    'tools_cr_sm2sm_val': 'length',
    'tools_cr_trace_size_val': 'length',
    'tools_cutout_advance': 'length',
    'tools_cutout_depth_strategy': 'none',
    'tools_cutout_depthperpass': 'length',
    'tools_cutout_drill_dia': 'length',
    'tools_cutout_drill_margin': 'length',
    'tools_cutout_drill_pitch': 'length',
    'tools_cutout_gap_depth': 'length',
    'tools_cutout_gap_type': 'none',
    'tools_cutout_gaps_ff': 'none',
    'tools_cutout_gapsize': 'length',
    'tools_cutout_margin': 'length',
    'tools_cutout_mb_dia': 'length',
    'tools_cutout_mb_spacing': 'length',
    'tools_cutout_ramp_angle': 'none',
    'tools_cutout_tooldia': 'length',
    'tools_cutout_z': 'length',
    'tools_dist_app_color_light': 'none',
    'tools_dist_editor_color_dark': 'none',
    'tools_dist_editor_color_light': 'none',
    'tools_dist_line_width': 'none',
    'tools_dist_text_size': 'none',
    'tools_drill_area_overz': 'length',
    'tools_drill_array_columns': 'none',
    'tools_drill_array_pitch': 'point',
    'tools_drill_array_rows': 'none',
    'tools_drill_cutz': 'length',
    'tools_drill_depthperpass': 'length',
    'tools_drill_drill_overlap': 'none',
    'tools_drill_dwelltime': 'none',
    'tools_drill_endxy': 'point',
    'tools_drill_endz': 'length',
    'tools_drill_feedrate_probe': 'feedrate',
    'tools_drill_feedrate_rapid': 'feedrate',
    'tools_drill_feedrate_z': 'feedrate',
    'tools_drill_job_offset_xy': 'point',
    'tools_drill_laser_on': 'none',
    'tools_drill_mirror_point': 'point',
    'tools_drill_min_power': 'none',
    'tools_drill_offset': 'length',
    'tools_drill_peck_depth': 'length',
    'tools_drill_peck_retract': 'length',
    'tools_drill_preprocessor_list': 'none',
    'tools_drill_probe_plate': 'length',
    'tools_drill_spindlespeed': 'none',
    'tools_drill_spot_cutz': 'length',
    'tools_drill_spot_dia': 'length',
    'tools_drill_spot_feedrate_z': 'feedrate',
    'tools_drill_startz': 'length',
    'tools_drill_toolchangexy': 'point',
    'tools_drill_toolchangez': 'length',
    'tools_drill_travelz': 'length',
    'tools_drill_z_p_depth': 'length',
    'tools_etch_etchant': 'none',
    'tools_etch_factor': 'none',
    'tools_etch_offset': 'fixed',
    'tools_etch_thickness': 'fixed',
    'tools_extract_circular_ring': 'length',
    'tools_extract_cut_margin': 'length',
    'tools_extract_cut_thickness': 'length',
    'tools_extract_hole_fixed_dia': 'length',
    'tools_extract_hole_prop_factor': 'none',
    'tools_extract_oblong_ring': 'length',
    'tools_extract_others_ring': 'length',
    'tools_extract_rectangular_ring': 'length',
    'tools_extract_sm_clearance': 'length',
    'tools_extract_square_ring': 'length',
    'tools_fiducials_dia': 'length',
    'tools_fiducials_line_thickness': 'length',
    'tools_fiducials_margin': 'length',
    'tools_fiducials_type': 'none',
    'tools_film_boundary': 'length',
    'tools_film_color': 'none',
    'tools_film_markers_diameter': 'length',
    'tools_film_markers_location': 'none',
    'tools_film_markers_margin': 'length',
    'tools_film_markers_thickness': 'length',
    'tools_film_pagesize': 'none',
    'tools_film_png_dpi': 'none',
    'tools_film_scale_ref': 'none',
    'tools_film_scale_stroke': 'length',
    'tools_film_scale_type': 'none',
    'tools_film_scale_x_entry': 'conditional',
    'tools_film_scale_y_entry': 'conditional',
    'tools_film_skew_ref': 'none',
    'tools_film_skew_type': 'none',
    'tools_film_skew_x_entry': 'conditional',
    'tools_film_skew_y_entry': 'conditional',
    'tools_follow_tolerance': 'length',
    'tools_grbl_arc_mode': 'fixed',
    'tools_grbl_arc_segment': 'fixed',
    'tools_grbl_auto_reconnect': 'fixed',
    'tools_grbl_baudrate': 'fixed',
    'tools_grbl_connection': 'fixed',
    'tools_grbl_console_history': 'fixed',
    'tools_grbl_edge_distance': 'fixed',
    'tools_grbl_edge_feed': 'fixed',
    'tools_grbl_edge_pulloff': 'fixed',
    'tools_grbl_edge_travelz': 'fixed',
    'tools_grbl_edge_units': 'fixed',
    'tools_grbl_keyboard_jog': 'fixed',
    'tools_grbl_spindle_rpm': 'fixed',
    'tools_grbl_console_visible': 'fixed',
    'tools_grbl_controller': 'fixed',
    'tools_grbl_jog_fr': 'fixed',
    'tools_grbl_jog_fr_a': 'fixed',
    'tools_grbl_jog_presets': 'fixed',
    'tools_grbl_jog_presets_a': 'fixed',
    'tools_grbl_jog_step': 'fixed',
    'tools_grbl_keep_on_reset': 'fixed',
    'tools_grbl_m6_policy': 'fixed',
    'tools_grbl_network_host': 'fixed',
    'tools_grbl_network_port': 'fixed',
    'tools_grbl_pendant_enabled': 'fixed',
    'tools_grbl_pendant_host': 'fixed',
    'tools_grbl_pendant_motion': 'fixed',
    'tools_grbl_pendant_port': 'fixed',
    'tools_grbl_pendant_token': 'fixed',
    'tools_grbl_seg_len': 'fixed',
    'tools_grbl_serial_port': 'fixed',
    'tools_grbl_spindle_dwell': 'fixed',
    'tools_grbl_status_ms': 'fixed',
    'tools_grbl_toolchange_clearance': 'fixed',
    'tools_grbl_toolchange_plate': 'fixed',
    'tools_grbl_toolchange_probe_distance': 'fixed',
    'tools_grbl_toolchange_probe_feed': 'fixed',
    'tools_grbl_toolchange_thickness': 'fixed',
    'tools_grbl_toolchange_units': 'fixed',
    'tools_grbl_toolchange_xy_tolerance': 'fixed',
    'tools_grbl_travelz': 'fixed',
    'tools_grbl_user_buttons': 'fixed',
    'tools_invert_margin': 'length',
    'tools_iso_cutz': 'length',
    'tools_iso_newdia': 'length',
    'tools_iso_order': 'none',
    'tools_iso_overlap': 'none',
    'tools_iso_pad_passes': 'none',
    'tools_iso_passes': 'none',
    'tools_iso_selection': 'none',
    'tools_iso_simplification_tol': 'length',
    'tools_iso_tool_shape': 'none',
    'tools_iso_tooldia': 'length_list',
    'tools_iso_voronoi_spacing': 'length',
    'tools_iso_vtipangle': 'none',
    'tools_iso_vtipdia': 'length',
    'tools_markers_drill_dia': 'length',
    'tools_markers_length': 'length',
    'tools_markers_mode': 'none',
    'tools_markers_offset_x': 'length',
    'tools_markers_offset_y': 'length',
    'tools_markers_thickness': 'length',
    'tools_mill_advance': 'length',
    'tools_mill_area_overz': 'length',
    'tools_mill_cutz': 'length',
    'tools_mill_depth_strategy': 'none',
    'tools_mill_depthperpass': 'length',
    'tools_mill_dwelltime': 'none',
    'tools_mill_endxy': 'point',
    'tools_mill_endz': 'length',
    'tools_mill_extracut_length': 'length',
    'tools_mill_feedrate': 'feedrate',
    'tools_mill_feedrate_probe': 'feedrate',
    'tools_mill_feedrate_rapid': 'feedrate',
    'tools_mill_feedrate_z': 'feedrate',
    'tools_mill_job_type': 'none',
    'tools_mill_expansion_point_limit': 'none',
    'tools_mill_laser_on': 'none',
    'tools_mill_milling_advance': 'length',
    'tools_mill_milling_dia': 'length',
    'tools_mill_milling_method': 'none',
    'tools_mill_milling_overlap': 'none',
    'tools_mill_min_power': 'none',
    'tools_mill_offset_type': 'none',
    'tools_mill_offset_value': 'length',
    'tools_mill_polish_margin': 'length',
    'tools_mill_polish_method': 'none',
    'tools_mill_polish_overlap': 'none',
    'tools_mill_preprocessor_list': 'none',
    'tools_mill_probe_plate': 'length',
    'tools_mill_ramp_angle': 'none',
    'tools_mill_search_time': 'none',
    'tools_mill_spindlespeed': 'none',
    'tools_mill_startz': 'length',
    'tools_mill_tool_shape': 'none',
    'tools_mill_toolchangexy': 'point',
    'tools_mill_toolchangez': 'length',
    'tools_mill_tooldia': 'length_list',
    'tools_mill_travelz': 'length',
    'tools_mill_vtipangle': 'none',
    'tools_mill_vtipdia': 'length',
    'tools_mill_z_p_depth': 'length',
    'tools_milledcheck_cut_tolerance': 'length',
    'tools_milledcheck_highlight_color': 'none',
    'tools_milledcheck_margin': 'length',
    'tools_milledcheck_marker_color': 'none',
    'tools_milledcheck_min_width': 'length',
    'tools_milledcheck_sliver_area': 'area',
    'tools_ncc_crosshatch_angle': 'none',
    'tools_ncc_cutz': 'length',
    'tools_ncc_margin': 'length',
    'tools_ncc_method': 'none',
    'tools_ncc_newdia': 'length',
    'tools_ncc_offset_value': 'length',
    'tools_ncc_order': 'none',
    'tools_ncc_overlap': 'none',
    'tools_ncc_ref': 'none',
    'tools_ncc_simplification': 'fixed',
    'tools_ncc_tipangle': 'none',
    'tools_ncc_tipdia': 'length',
    'tools_ncc_tools': 'length_list',
    'tools_opt_precision': 'none',
    'tools_paint_crosshatch_angle': 'none',
    'tools_paint_cutz': 'length',
    'tools_paint_method': 'none',
    'tools_paint_newdia': 'length',
    'tools_paint_offset': 'length',
    'tools_paint_order': 'none',
    'tools_paint_overlap': 'none',
    'tools_paint_rest_offset': 'length',
    'tools_paint_selectmethod': 'none',
    'tools_paint_simplification': 'fixed',
    'tools_paint_tipangle': 'none',
    'tools_paint_tipdia': 'length',
    'tools_paint_tooldia': 'length',
    'tools_panelize_columns': 'none',
    'tools_panelize_constrainx': 'length',
    'tools_panelize_constrainy': 'length',
    'tools_panelize_rows': 'none',
    'tools_panelize_spacing_columns': 'length',
    'tools_panelize_spacing_rows': 'length',
    'tools_photocarve_allowance': 'length',
    'tools_photocarve_angle': 'none',
    'tools_photocarve_blur': 'length',
    'tools_photocarve_brightness': 'none',
    'tools_photocarve_contrast': 'none',
    'tools_photocarve_frame': 'length',
    'tools_photocarve_gamma': 'none',
    'tools_photocarve_laser_dia': 'length',
    'tools_photocarve_levels': 'none',
    'tools_photocarve_lift_gap': 'length',
    'tools_photocarve_litho_max': 'length',
    'tools_photocarve_litho_min': 'length',
    'tools_photocarve_max_depth': 'length',
    'tools_photocarve_min_depth': 'length',
    'tools_photocarve_overscan': 'length',
    'tools_photocarve_res': 'length',
    'tools_photocarve_rough_angle': 'none',
    'tools_photocarve_rough_dia': 'length',
    'tools_photocarve_rough_tip': 'length',
    'tools_photocarve_sharpen': 'length',
    'tools_photocarve_sim_res': 'length',
    'tools_photocarve_sim_thickness': 'length',
    'tools_photocarve_spacing': 'length',
    'tools_photocarve_stepdown': 'length',
    'tools_photocarve_tolerance': 'length',
    'tools_photocarve_tool_angle': 'none',
    'tools_photocarve_tool_dia': 'length',
    'tools_photocarve_tool_tip': 'length',
    'tools_photocarve_width': 'length',
    'tools_photocarve_x0': 'length',
    'tools_photocarve_y0': 'length',
    'tools_punch_circular_ring': 'length',
    'tools_punch_hole_fixed_dia': 'length',
    'tools_punch_hole_prop_factor': 'none',
    'tools_punch_oblong_ring': 'length',
    'tools_punch_others_ring': 'length',
    'tools_punch_rectangular_ring': 'length',
    'tools_punch_square_ring': 'length',
    'tools_qrcode_border_size': 'none',
    'tools_qrcode_box_size': 'fixed',
    'tools_qrcode_fill_color': 'none',
    'tools_qrcode_margin': 'length',
    'tools_qrcode_min_module': 'length',
    'tools_qrcode_rotation': 'none',
    'tools_qrcode_sel_limit': 'none',
    'tools_qrcode_serial_pad': 'none',
    'tools_qrcode_serial_start': 'none',
    'tools_qrcode_serial_step': 'none',
    'tools_qrcode_version': 'none',
    'tools_solderpaste_calibration': 'none',
    'tools_solderpaste_controller': 'none',
    'tools_solderpaste_dot_dia': 'length',
    'tools_solderpaste_dwellfwd': 'none',
    'tools_solderpaste_dwellrev': 'none',
    'tools_solderpaste_flow_rate': 'fixed',
    'tools_solderpaste_fr_rapids': 'feedrate',
    'tools_solderpaste_frxy': 'feedrate',
    'tools_solderpaste_frz': 'feedrate',
    'tools_solderpaste_frz_dispense': 'feedrate',
    'tools_solderpaste_gear_ratio': 'none',
    'tools_solderpaste_margin': 'none',
    'tools_solderpaste_new': 'length',
    'tools_solderpaste_overlap': 'none',
    'tools_solderpaste_pitch': 'fixed',
    'tools_solderpaste_plunger_feed': 'fixed',
    'tools_solderpaste_pp': 'none',
    'tools_solderpaste_preprocessor_list': 'none',
    'tools_solderpaste_prime': 'fixed',
    'tools_solderpaste_retract': 'fixed',
    'tools_solderpaste_speedfwd': 'none',
    'tools_solderpaste_speedrev': 'none',
    'tools_solderpaste_syringe_dia': 'fixed',
    'tools_solderpaste_thickness': 'fixed',
    'tools_solderpaste_tools': 'length_list',
    'tools_solderpaste_volume': 'fixed',
    'tools_solderpaste_xy_toolchange': 'point',
    'tools_solderpaste_z_dispense': 'length',
    'tools_solderpaste_z_start': 'length',
    'tools_solderpaste_z_stop': 'length',
    'tools_solderpaste_z_toolchange': 'length',
    'tools_solderpaste_z_travel': 'length',
    'tools_sub_margin': 'length',
    'tools_transform_buffer_dis': 'length',
    'tools_transform_buffer_factor': 'none',
    'tools_transform_moveto_point': 'point',
    'tools_transform_offset_x': 'length',
    'tools_transform_offset_y': 'length',
    'tools_transform_ref_point': 'point',
    'tools_transform_rotate': 'none',
    'tools_transform_scale_x': 'none',
    'tools_transform_scale_y': 'none',
    'tools_transform_skew_x': 'none',
    'tools_transform_skew_y': 'none',
    'units_precision': 'none',
}

CONDITIONAL: dict[str, tuple[str, int]] = {
    'tools_film_scale_x_entry': ('tools_film_scale_type', 0),
    'tools_film_scale_y_entry': ('tools_film_scale_type', 0),
    'tools_film_skew_x_entry': ('tools_film_skew_type', 0),
    'tools_film_skew_y_entry': ('tools_film_skew_type', 0),
}
CONVERTED_KINDS = frozenset({'length', 'feedrate', 'area', 'length_list', 'point'})

_NUMBER = re.compile(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?')


def kind_of(key: str, options: Mapping) -> str:
    kind = UNIT_KINDS.get(key, 'none')
    if kind == 'conditional':
        mode_key, length_mode = CONDITIONAL[key]
        return 'length' if options.get(mode_key) == length_mode else 'none'
    return kind


def object_option_kind(key: str, options: Mapping, object_kind: str) -> str:
    """Kind of a key of an object option store.

    The object stores the application options of its kind without the prefix ('gerber_bboxmargin' is
    'bboxmargin'): the key as it is first, then the key with the prefix of the object kind."""
    kind = kind_of(key, options)
    if kind == 'none':
        kind = kind_of(f'{object_kind}_{key}', options)
    return kind


def normalize_units(value):
    """Return 'MM' or 'IN' for a units value, or None if the value is not a valid unit."""
    if not isinstance(value, str):
        return None
    value = value.strip().upper()
    if value in ('MM', 'METRIC'):
        return 'MM'
    if value in ('IN', 'INCH', 'INCHES'):
        return 'IN'
    return None


def unit_factor(from_units, to_units) -> float | None:
    from_units, to_units = normalize_units(from_units), normalize_units(to_units)
    if from_units is None or to_units is None or from_units == to_units:
        return None
    return 25.4 if to_units == 'MM' else 1 / 25.4


def _convert_string(kind, value, factor):
    """The converted text, or None when the text is not a valid literal of the kind."""
    # Validate the whole literal before replacing any numbers. Keep all spacing and delimiters.
    body = value.strip()
    wrapped = body.startswith(('(', '['))
    if wrapped:
        if not body.endswith(')' if body[0] == '(' else ']'):
            return None
        body = body[1:-1]
    parts = body.split(',')
    if wrapped and len(parts) > 1 and not parts[-1].strip():
        parts.pop()  # a trailing comma is legal inside a tuple or list literal
    if (kind == 'point' and len(parts) != 2) or not all(_NUMBER.fullmatch(part.strip()) for part in parts):
        return None
    numbers = [float(part) * factor for part in parts]
    if not all(map(math.isfinite, numbers)):
        return None
    replacements = iter(numbers)

    def token(match):
        old = match.group()
        converted = next(replacements)  # every token takes its number, a zero too
        # A zero keeps its own text ('0.0' stays '0.0').
        if not float(old):
            return old
        text = number_text(converted)
        # A token written with a point keeps one ('1.0' comes back as '1.0', not '1').
        return text + '.0' if '.' in old and text.lstrip('+-').isdigit() else text

    return _NUMBER.sub(token, value)


def number_text(number):
    """Text of a converted number, the same after a round trip MM -> IN -> MM.

    12 significant digits when they hold the number to 1e-14 (0.49999999999999994 is written as 0.5),
    else the exact text of the float, so the text is the exact product."""
    short = format(number, '.12g')
    return short if abs(float(short) - number) <= 1e-14 * abs(number) else repr(number)


def _is_number(value) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def convert_value(kind: str, value, factor: float):
    """Scale a supported value without rounding or changing its container shape."""
    if kind in ('length', 'feedrate', 'area') and _is_number(value):
        return value * (factor ** 2 if kind == 'area' else factor)
    if kind in ('length_list', 'point'):
        if isinstance(value, str):
            result = _convert_string(kind, value, factor)
            return value if result is None else result
        if isinstance(value, (list, tuple)) and value and all(map(_is_number, value)):
            if kind == 'length_list' or len(value) == 2:
                return type(value)(item * factor for item in value)
        if kind == 'length_list' and _is_number(value):
            return value * factor
    return value


def convert_dimension(key, kind, value, factor):
    """Scale a recognized object dimension, rejecting malformed values instead of keeping them."""
    # None, 'None', blank text and an empty list are "unset": the generators skip them, so they stay as they are.
    if value is None or (isinstance(value, (list, tuple)) and not value):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text in ('', 'None'):
            return value
        if kind in ('point', 'length_list') and not re.sub(r'[()\[\]]', '', text).strip():
            return value
        if kind in ('length', 'feedrate', 'area'):
            # A number stored as text converts and stays text; any other text is refused below.
            result = _convert_string('length', value, factor ** 2 if kind == 'area' else factor) \
                if _NUMBER.fullmatch(text) else None
            if result is not None:
                return result
            raise ValueError(f'Invalid {kind} for {key}: {value!r}')
        if kind in ('point', 'length_list'):
            # Decide from the parse, not from object identity: a converted zero text can be the same object.
            result = _convert_string(kind, value, factor)
            if result is not None:
                return result
            raise ValueError(f'Invalid {kind} for {key}: {value!r}')
    result = convert_value(kind, value, factor)
    # Numbers and sequences always come back as new objects when they were valid.
    if result is not value:
        parts = result if isinstance(result, (tuple, list)) else (result,)
        if all(isinstance(part, str) or math.isfinite(part) for part in parts):
            return result
    raise ValueError(f'Invalid {kind} for {key}: {value!r}')


def convert_options(options: Mapping, from_units, to_units, keys=None) -> dict:
    """Return only converted entries, resolving conditional kinds against the full mapping."""
    factor = unit_factor(from_units, to_units)
    if factor is None:
        return {}
    converted = {}
    for key in options if keys is None else keys:
        if key not in options:
            continue
        kind = kind_of(key, options)
        if kind in CONVERTED_KINDS:
            value = options[key]
            result = convert_value(kind, value, factor)
            if result is not value:
                converted[key] = result
    return converted
