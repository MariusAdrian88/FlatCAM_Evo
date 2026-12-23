"""The short tool list of the MCP server: 10 tools that reach the native tools by an action name.

This module is data and imports only the standard library, so the bridge can show the menu while FlatCAM is closed.

GROUPS[tool]['actions'] maps an action to a native tool. None is an action of the router: undo, redo, steps and the
shape actions. GROUPS[tool]['preset'] holds the native arguments that the action name already states.
SHAPE_OPS[action][kind] lists the native operations of a shape action; the first one is the usual one.
NEXT[action] is the hint after a success. The router replaces {names} with the JSON list of the new or changed object
names, for example ["top_iso"].
"""
import json
import re

INSTRUCTIONS = """\
You control FlatCAM, a PCB CAM application that is open on the user's screen. Do the work with these tools only. Do \
not write scripts, do not use the mouse, the keyboard or screenshots, and do not describe steps that you can do \
yourself.
1. Call flatcam_status once for object names and units.
2. Then call the tool for the task immediately. Give only the values that the user named; the others come from the \
user's preferences.
3. Follow "next" in each result until the task is complete.
4. If a call fails, correct it with the "use" line and call again. If FlatCAM refuses, tell the user why. Never use \
the mouse instead.
5. If a result says project_changed, stop. Continue only if the user's request is for the new project. If you are \
not sure, ask the user.
Do not ask before you create, change or delete objects: the user can undo it. FlatCAM itself asks the user when an \
approval is necessary.
Typical job: flatcam_project import, flatcam_cam isolate, flatcam_gcode generate, check, export.
"""


# every word that means a stop or a hold of the machine; no other action has one of these names
_URGENT_WORDS = dict(
    **dict.fromkeys(('stop', 'emergency_stop', 'estop', 'e_stop', 'halt', 'abort', 'stop_job', 'stop_machine'), 'stop'),
    **dict.fromkeys(('hold', 'pause', 'feed_hold', 'feedhold', 'pause_job', 'pause_machine'), 'hold'))


# the other actions of the machine: a call that names one of them is never a stop
_OTHER_WORDS = ('status', 'connect', 'disconnect', 'start', 'resume', 'jog', 'spindle')


def _urgent(value, depth=0):
    """'stop', 'hold', 'other' for another machine action, or None when the value says nothing."""
    if depth > 4:
        return None
    if isinstance(value, str):
        if value.lstrip()[:1] in ('{', '['):
            try:
                return _urgent(json.loads(value), depth + 1)
            except (ValueError, RecursionError):
                pass
        if len(value) > 200:
            return None
        word = re.sub(r'[\s-]+', '_', value.strip(' \t\r\n."\'![]').casefold())
        word = re.sub(r'^(flatcam_)?machine[_.]', '', word)
        return 'other' if word in _OTHER_WORDS else _URGENT_WORDS.get(word)
    if isinstance(value, list):
        found = [_urgent(item, depth + 1) for item in value[:10]]
        return next((word for word in ('other', 'stop', 'hold') if word in found), None)
    if isinstance(value, dict):
        for key in ('action', 'name', 'command', 'args'):
            found = _urgent(value.get(key), depth + 1)
            if found:
                return found
    return None


def urgent_action(action):
    """'stop' or 'hold' when the action or the arguments of flatcam_machine mean it, else None."""
    word = _urgent(action)
    return None if word == 'other' else word


def _same(action_names, native_prefix=''):
    """Actions whose native tool has the prefix and the same name."""
    return {name: native_prefix + name for name in action_names.split()}


_ALL = ('gerber', 'excellon', 'geometry')


def _ops(op, kinds=_ALL):
    return {kind: (op,) for kind in kinds}


_GG = ('gerber', 'geometry')

SHAPE_OPS = {
    'find': {'gerber': ('get_shapes', 'find_at', 'find_in_area', 'find_by_aperture', 'get_bounds'),
             'excellon': ('get_shapes',), 'geometry': ('get_shapes',)},
    'delete': _ops('delete_shape'),
    'move': _ops('move_shape'),
    'rotate': _ops('rotate'),
    'mirror': _ops('mirror'),
    'scale': _ops('scale'),
    'duplicate': _ops('duplicate'),
    'array': _ops('array', ('excellon', 'geometry')),
    'circular_array': _ops('circular_array', ('excellon',)),
    'stamp': _ops('stamp_copies', ('geometry',)),
    'resize': {'gerber': ('resize_pad',), 'excellon': ('resize_feature',), 'geometry': ('resize_circles',)},
    'add_pad': _ops('add_pad', ('gerber',)),
    'add_track': _ops('add_track', ('gerber',)),
    'add_elbow': _ops('add_elbow', ('gerber',)),
    'add_region': _ops('add_region', ('gerber',)),
    'add_semidisc': _ops('add_semidisc', ('gerber',)),
    'add_polygon': _ops('add_polygon', _GG),
    'add_rectangle': _ops('add_rectangle', _GG),
    'add_arc': _ops('add_arc', _GG),
    'add_text': _ops('add_text', _GG),
    'add_circle': _ops('add_circle', ('geometry',)),
    'add_path': _ops('add_path', ('geometry',)),
    'add_drill': _ops('add_drill', ('excellon',)),
    'add_slot': _ops('add_slot', ('excellon',)),
    'edit_slot': _ops('edit_slot', ('excellon',)),
    'add_tool': _ops('add_tool', ('excellon',)),
    'resize_tool': _ops('resize_tool', ('excellon',)),
    'delete_tool': _ops('delete_tool', ('excellon',)),
    'apertures': _ops('get_apertures', ('gerber',)),
    'add_aperture': _ops('add_aperture', ('gerber',)),
    'edit_aperture': _ops('edit_aperture', ('gerber',)),
    'change_aperture': _ops('transcode_aperture', ('gerber',)),
    'delete_aperture': _ops('delete_aperture', ('gerber',)),
    'delete_unused_apertures': _ops('delete_unused_apertures', ('gerber',)),
    'merge_apertures': _ops('merge_duplicate_apertures', ('gerber',)),
    'renumber_apertures': _ops('renumber_apertures', ('gerber',)),
    'track_width': _ops('change_track_width', ('gerber',)),
    'buffer': {'gerber': ('buffer_shape',), 'geometry': ('buffer',)},
    'simplify': _ops('simplify', _GG),
    'move_vertex': _ops('edit_vertex', _GG),
    'add_vertex': _ops('insert_vertex', _GG),
    'delete_vertex': _ops('delete_vertex', _GG),
    'set_points': _ops('replace_path', _GG),
    'bend': _ops('bend', _GG),
    'stretch': _ops('stretch', ('gerber',)),
    'erase': _ops('erase', _GG),
    'clip': _ops('clip', ('gerber',)),
    'clip_pad': _ops('clip_replace_pad', ('gerber',)),
    'join_paths': _ops('join_paths', _GG),
    'union': {'gerber': ('join_shapes',), 'geometry': ('union',)},
    'subtract': _ops('difference', ('geometry',)),
    'subtract_keep': {'gerber': ('difference_keep',), 'geometry': ('subtract_keep',)},
    'intersect': _ops('intersection', ('geometry',)),
    'polygonize': _ops('polygonize', _GG),
    'split': {'gerber': ('split_shape',), 'geometry': ('split_path',)},
    'explode': _ops('explode', ('geometry',)),
    'cut': _ops('cut_path', ('geometry',)),
    'fill': _ops('paint', ('geometry',)),
    'delete_by_size': _ops('delete_by_size', ('geometry',)),
    'snap_to_grid': _ops('snap_to_grid', ('gerber',)),
    'round_sizes': _ops('round_sizes', ('gerber',)),
    'snowman': _ops('snowman_fillets', ('gerber',)),
    'pads_from_lines': _ops('drawn_pads_to_flashes', ('gerber',)),
    'check_shapes': {'gerber': ('check_geometry',), 'excellon': ('diagnostics',), 'geometry': ('diagnostics',)},
    'check_overlap': _ops('check_intersections', ('gerber',)),
    'check_gap': _ops('check_clearance', ('gerber',)),
}

SHAPES = {action: tuple(kinds) for action, kinds in SHAPE_OPS.items()}


def _native_shapes():
    result = {}
    for kinds in SHAPE_OPS.values():
        for kind, ops in kinds.items():
            for op in ops:
                result.setdefault(op, []).append(kind)
    return {op: tuple(kinds) for op, kinds in result.items()}


NATIVE_SHAPES = _native_shapes()

_TRANSFORM = {'move': 'move', 'center_at': 'move_to', 'rotate': 'rotate', 'mirror': 'mirror', 'scale': 'scale',
              'skew': 'skew'}
_VISIBILITY = {'show': 'show', 'hide': 'hide', 'show_only': 'isolate', 'show_previous': 'restore'}

GROUPS = {
    'flatcam_status': {
        'description':
            'Read the open project: units, objects with kind and size, the object that the user edits now, blocked '
            'permissions and user notes. Words: what is loaded, which layers, units. Example: {}',
        'actions': {},
    },
    'flatcam_project': {
        'description':
            'Files and the project. Words: load or import Gerber, drill, DXF, SVG, PCB file, image; export a layer; '
            'new, open, save my work; backup checkpoint; set the zero point (origin: args.point [x,y] numbers become '
            '0,0; get a corner with flatcam_inspect bounds); switch mm or inch (units: args.units MM or IN); several '
            'steps at once (workflow). Examples: {"action":"import","args":{"path":"C:/pcb/top.gbr"}} '
            '{"action":"export","objects":["top"],"args":{"path":"C:/pcb/top_new.gbr"}} {"action":"save"}',
        'actions': {
            'import': 'file_import', 'import_board': 'file_import_board', 'import_folder': 'file_import_folder',
            'import_files': 'file_import_batch', 'import_image': 'file_import_photocarve',
            'import_pcbwizard': 'file_import_pcbwizard', 'identify': 'file_identify',
            'export': 'file_export', 'export_files': 'file_export_batch',
            **_same('new open save save_as close list checkpoint restore_checkpoint', 'project_'),
            'switch': 'project_activate', 'units': 'project_convert_units', 'origin': 'project_set_origin',
            'run_workflow': 'workflow_execute', 'check_workflow': 'workflow_validate',
            'resume_workflow': 'workflow_resume', 'workflow_status': 'workflow_status',
            'workflow_results': 'workflow_results', 'cancel_workflow': 'workflow_cancel',
            'replay_workflow': 'workflow_replay',
        },
    },
    'flatcam_objects': {
        'description':
            'Whole objects (layers, files). Words: rename, copy, delete a layer, merge, split, convert; move, '
            'rotate, flip (mirror, args.axis x or y), resize (scale), align; show, hide, color; copies inside the '
            'project (array); undo, redo. For one pad, track or hole use flatcam_shapes. Examples: '
            '{"action":"mirror","objects":["bottom"],"args":{"axis":"y"}} {"action":"delete","objects":["old"]} '
            '{"action":"undo"}',
        'actions': {
            'select': 'flatcam_select_objects', 'selected': 'flatcam_get_selection',
            'create': 'flatcam_create_spatial_object', 'copy': 'flatcam_duplicate_objects',
            **{name: 'flatcam_%s_objects' % name
               for name in ('array', 'rename', 'delete', 'merge', 'split', 'convert')},
            **dict.fromkeys(_TRANSFORM, 'flatcam_transform_objects'),
            'align': 'flatcam_layout_objects', 'distribute': 'flatcam_layout_objects',
            **dict.fromkeys(_VISIBILITY, 'flatcam_visibility'),
            'zoom': 'flatcam_zoom_objects', 'style': 'flatcam_set_object_properties',
            'display': 'flatcam_object_set_display', 'tool_color': 'flatcam_object_set_tool_color',
            'default_colors': 'flatcam_object_restore_default_colors',
            'tool_visibility': 'flatcam_object_set_tool_visibility',
            'mark_apertures': 'flatcam_object_mark_apertures', 'annotations': 'flatcam_object_set_annotations',
            'aperture_table': 'flatcam_object_set_aperture_table', 'select_tools': 'flatcam_object_select_tools',
            'reorder': 'flatcam_object_reorder', 'set_source': 'flatcam_object_record_source',
            'regenerate_source': 'flatcam_object_regenerate_source',
            'undo': None, 'redo': None,
        },
        'preset': {
            **{action: {'operation': value} for action, value in _TRANSFORM.items()},
            'align': {'operation': 'align'}, 'distribute': {'operation': 'distribute'},
            **{action: {'action': value} for action, value in _VISIBILITY.items()},
        },
    },
    'flatcam_shapes': {
        'description':
            'Parts inside one object: pads, tracks, regions, holes, slots, paths, texts, apertures, drill tools. '
            'Words: add a track or drill, delete what is at a point, change a hole size, track width, thinnest trace '
            '(apertures). add_drill, add_pad take args.position [x,y]. find lists parts; steps does many changes '
            'with one undo (args.steps [{action,args}]). check_shapes: open contours, duplicates. Examples: '
            '{"action":"add_track","objects":["top"],"args":{"points":[[1,2],[9,2]],"width":0.3}} '
            '{"action":"delete","objects":["top"],"args":{"at":[5,2.5]}} '
            '{"action":"resize_tool","objects":["holes"],"args":{"diameter":0.8,"new_diameter":0.9}}',
        'actions': dict.fromkeys([*SHAPE_OPS, 'steps']),
    },
    'flatcam_cam': {
        'description':
            'Make machining objects from layers. Words: isolate tracks, remove or clear extra copper (NCC), paint, '
            'cut out or mill the board shape, mill big holes with an end mill (drill_mill), panel (several boards on '
            'one blank), film, fiducials, QR code, teardrops (fillets where tracks meet pads), union or subtract of '
            'layers (combine), keep-out zones. Drill G-code needs no step here: use flatcam_gcode. Tool size is '
            'args.dia, only if the user names one. Examples: {"action":"isolate","objects":["top"]} '
            '{"action":"clear_copper","objects":["top"]} {"action":"cutout","objects":["outline"]}',
        'actions': {
            **_same('isolate paint cutout follow extract etch_compensate fiducials qrcode teardrops solder_paste '
                    'markers', 'flatcam_'),
            'clear_copper': 'flatcam_copper_clear', 'drill_mill': 'flatcam_mill_drills',
            'slot_mill': 'flatcam_mill_slots', 'panel': 'flatcam_panelize', 'film': 'file_export_film',
            'invert': 'flatcam_invert_gerber', 'noncopper': 'flatcam_noncopper_regions',
            'thieving': 'flatcam_copper_thieving', 'punch': 'flatcam_punch_gerber',
            'alignment_holes': 'flatcam_two_sided_alignment', 'combine': 'flatcam_geometry_operation',
            'add_zone': 'flatcam_add_exclusion_zone', 'zones': 'flatcam_list_exclusion_zones',
            'delete_zone': 'flatcam_delete_exclusion_zone', 'add_object_zone': 'flatcam_add_object_exclusion_zone',
            'object_zones': 'flatcam_object_exclusion_zones',
            'clear_object_zones': 'flatcam_clear_object_exclusion_zones',
        },
    },
    'flatcam_gcode': {
        'description':
            'CNC code. Words: make G-code (generate) from an isolation, cutout or drill file, check it, read it, '
            'save it to a file (export), change it (generate: args.cut_z is the cut depth, a negative number), height levelling, V-bit, feed and speed, plating calculators. '
            'Examples: {"action":"generate","objects":["top_iso"]} {"action":"check","objects":["top_iso_cnc"]} '
            '{"action":"export","objects":["top_iso_cnc"],"args":{"path":"C:/pcb/top.nc"}}',
        'actions': {
            'generate': 'flatcam_generate_gcode', 'check': 'flatcam_check_gcode', 'summary': 'flatcam_inspect_gcode',
            'read': 'flatcam_gcode_section', 'find': 'flatcam_gcode_find', 'parts': 'flatcam_gcode_parts',
            'export': 'flatcam_export_gcode', 'edit': 'flatcam_edit_gcode_copy',
            'comment': 'flatcam_gcode_comment_copy', 'level': 'flatcam_level_cncjob',
            'level_offsets': 'flatcam_levelling_offsets',
            **_same('v_diameter v_depth feeds_speeds plating tinning', 'flatcam_calculate_'),
        },
    },
    'flatcam_inspect': {
        'description':
            'Look and measure, changes nothing. Words: show me a picture (capture; the canvas as the user sees it: args.source canvas), distance between points, gap '
            'between two objects, smallest copper gap of one layer (min_gap), size (bounds), holes, anything closer '
            'than a minimum distance (drc, args.minimum), holes outside the copper (drill_alignment), what is at a '
            'point, 3D view. Examples: {"action":"capture"} {"action":"gap","objects":["top","outline"]} '
            '{"action":"distance","args":{"start":[0,0],"end":[10,5]}}',
        'actions': {
            'capture': 'flatcam_capture',
            **_same('distance angle area length', 'flatcam_measure_'), 'gap': 'flatcam_measure_clearance',
            **_same('holes nearest at overlap difference connectivity', 'flatcam_inspect_'),
            'in_area': 'flatcam_inspect_area', 'board': 'flatcam_inspect_board', 'bounds': 'flatcam_object_bounds',
            'drill_alignment': 'flatcam_check_drill_alignment', 'drc': 'flatcam_check_drc',
            'min_gap': 'flatcam_find_optimal', 'milled_check': 'flatcam_milled_check',
            **_same('properties statistics', 'flatcam_object_get_'), 'details': 'flatcam_object_get_details',
            'geometry_tools': 'flatcam_object_get_geometry_tools', 'view': 'flatcam_view',
            'show_3d': 'flatcam_view_pcb_3d', 'geometry_3d': 'flatcam_view_geometry_3d',
            'area_3d': 'flatcam_open_3d_area',
        },
    },
    'flatcam_settings': {
        'description':
            'Setup and text documents. Words: tool database (cutters), preprocessor, machine profile, preferences, '
            'grid, application version and folders, notes, scripts and PDF documents. Examples: '
            '{"action":"find_cutters","args":{"diameter":0.2}} {"action":"preprocessors"} '
            '{"action":"new_document","args":{"name":"notes","text":"Drill first."}}',
        'actions': {
            'cutters': 'flatcam_list_tools', 'find_cutters': 'flatcam_find_tools', 'cutter': 'flatcam_get_tool',
            'preprocessors': 'flatcam_list_preprocessors', 'preprocessor': 'flatcam_describe_preprocessor',
            'machine_profiles': 'flatcam_list_machine_profiles', 'machine_profile': 'flatcam_get_machine_profile',
            'select_machine_profile': 'flatcam_select_machine_profile',
            'preferences': 'flatcam_list_preferences', 'preference': 'flatcam_get_preference',
            'set_preference': 'flatcam_override_preference', 'reset_preferences': 'flatcam_reset_preferences',
            'options': 'flatcam_discover_options', 'save_preferences': 'flatcam_save',
            'keep_project_settings': 'flatcam_use_project_settings_as_preferences',
            'import_preferences': 'flatcam_import_preferences', 'export_preferences': 'flatcam_export_preferences',
            'aperture_library': 'flatcam_list_aperture_library', 'version': 'flatcam_application_version',
            'paths': 'flatcam_application_paths', 'script_folder': 'flatcam_get_path',
            'set_script_folder': 'flatcam_set_path', 'clear_recent': 'flatcam_clear_recent',
            'grid': 'flatcam_grid_settings', 'grid_snap': 'flatcam_grid_snap',
            'tool_autoload': 'flatcam_excellon_set_autoload_db',
            'new_document': 'flatcam_document_create', 'read_document': 'flatcam_document_read',
            'find_in_document': 'flatcam_document_find', 'edit_document': 'flatcam_document_edit',
            'replace_in_document': 'flatcam_document_replace', 'format_document': 'flatcam_document_format',
            'lock_document': 'flatcam_document_settings', 'import_document': 'flatcam_document_import',
            'import_pdf': 'flatcam_document_import_pdf', 'export_document': 'flatcam_document_export',
            'export_pdf': 'flatcam_document_export_pdf', 'preview_file': 'flatcam_document_preview',
            'print_document': 'flatcam_document_print', 'new_script': 'flatcam_script_create',
            'save_script': 'flatcam_script_save',
        },
    },
    'flatcam_machine': {
        'description':
            'The connected CNC machine. Words: connect, start the job, pause (hold), stop, resume, move the head '
            '(jog), spindle on or off (args.enabled true or false), machine state. Examples: {"action":"status"} '
            '{"action":"jog","args":{"direction":"xplus","step_mm":1}} {"action":"hold"}',
        'actions': _same('status connect disconnect start hold stop resume jog spindle', 'flatcam_machine_'),
    },
    'flatcam_help': {
        'description':
            'Get the arguments of actions, 1 to 10 names. Use it before an action whose arguments you do not know. '
            'Long lists of all tools come in pages of 20: args.offset = next_offset, args.limit up to 100 (a document: characters). '
            'Examples: {"actions":["panel","qrcode"]} {"actions":["add_pad"]}',
        'actions': {},
    },
}

_ISOLATE = 'flatcam_cam isolate objects={names}'
_GENERATE = 'For G-code: flatcam_gcode generate objects={names}'
_IMPORTED = 'Copper: flatcam_cam isolate. Outline: cutout. Drills: flatcam_gcode generate. {names}'

NEXT = {
    **dict.fromkeys(('import', 'import_board', 'import_folder', 'import_files', 'import_pcbwizard'), _IMPORTED),
    **dict.fromkeys(('import_image', 'isolate', 'clear_copper', 'paint', 'cutout', 'drill_mill', 'slot_mill',
                     'follow', 'solder_paste', 'noncopper', 'alignment_holes'), _GENERATE),
    **dict.fromkeys(('invert', 'fiducials', 'markers', 'qrcode', 'thieving', 'punch', 'teardrops',
                     'etch_compensate'), _ISOLATE),
    'panel': 'Gerber: flatcam_cam isolate. Else: flatcam_gcode generate. {names}',
    'generate': 'flatcam_gcode check objects={names}',
    'check': 'To save a file, if it has no violations: flatcam_gcode export objects={names} args.path',
    # not actions: no violation, but some moves can not be checked (usual: the start position is unknown)
    'check_partial': 'Tell the user what is unverified. To save: flatcam_gcode export objects={names} args.path',
    # the check did not run, because no machine profile is selected or found
    'check_no_profile': 'Ask the user to select a machine profile, then flatcam_gcode check objects={names}',
    'level': 'flatcam_gcode export objects={names} args.path',
    'edit': 'flatcam_gcode export objects={names} args.path',
}

# The reads of the menu that give pages: native tool -> (kind of page, keys of the paged lists).
# 'own': the native tool has offset and limit. 'cut': its result is complete, the router cuts it.
# 'lines': G-code by start and count, lines counted from 1. 'text': a document by start and count, in characters.
# A list that grows with the project needs an entry here.
PAGES = {
    **dict.fromkeys(('flatcam_inspect_holes', 'flatcam_inspect_nearest', 'flatcam_inspect_at', 'flatcam_inspect_area',
                     'flatcam_inspect_connectivity', 'flatcam_inspect_board', 'flatcam_check_drill_alignment',
                     'flatcam_object_get_properties', 'flatcam_object_get_statistics', 'flatcam_object_get_details',
                     'flatcam_milled_check'), ('own', ('items',))),
    'project_list': ('own', ('projects',)),
    'flatcam_check_gcode': ('own', ('violations', 'assumptions')),
    **dict.fromkeys(('flatcam_gcode_find', 'flatcam_document_find'), ('own', ('matches',))),
    **dict.fromkeys(('flatcam_list_tools', 'flatcam_find_tools'), ('own', ('tools',))),
    'flatcam_list_preprocessors': ('own', ('preprocessors',)),
    'flatcam_list_machine_profiles': ('own', ('profiles',)),
    'flatcam_list_preferences': ('own', ('preferences',)),
    'flatcam_list_aperture_library': ('own', ('apertures',)),
    'workflow_results': ('cut', ('results',)),
    **dict.fromkeys(('flatcam_get_selection', 'flatcam_object_bounds'), ('cut', ('objects',))),
    **dict.fromkeys(('flatcam_list_exclusion_zones', 'flatcam_object_exclusion_zones',
                     'flatcam_object_get_geometry_tools'), ('cut', ('items',))),
    'flatcam_discover_options': ('cut', ('options',)),
    **dict.fromkeys(('flatcam_gcode_section', 'flatcam_gcode_parts'), ('lines', ('lines',))),
    **dict.fromkeys(('flatcam_document_read', 'flatcam_document_preview'), ('text', ('text',))),
}

# the other reads, with the reason why they have no pages
UNPAGED = {
    'file_identify': 'One file.',
    'workflow_status': 'A state and counts.',
    'flatcam_machine_status': 'One state.',
    'flatcam_inspect_gcode': 'Numbers of one job.',
    'flatcam_levelling_offsets': 'One number for each position that the client gave.',
    'flatcam_capture': 'A picture.',
    **dict.fromkeys(('flatcam_calculate_v_diameter', 'flatcam_calculate_v_depth', 'flatcam_calculate_feeds_speeds',
                     'flatcam_calculate_plating', 'flatcam_calculate_tinning'), 'A calculation.'),
    **dict.fromkeys(('flatcam_measure_distance', 'flatcam_measure_angle', 'flatcam_measure_area',
                     'flatcam_measure_length', 'flatcam_measure_clearance', 'flatcam_inspect_overlap',
                     'flatcam_inspect_difference', 'flatcam_check_drc', 'flatcam_find_optimal'), 'A measurement.'),
    **dict.fromkeys(('flatcam_get_tool', 'flatcam_describe_preprocessor', 'flatcam_get_machine_profile',
                     'flatcam_get_preference', 'flatcam_application_version', 'flatcam_application_paths',
                     'flatcam_get_path'), 'One record.'),
}

_NO_OPEN = 'Works only on an object that is open for editing in the window.'
_SELECTION = 'Selection inside an open object; find and delete take refs.'
_LISTED = 'flatcam_status returns it.'

NOT_IN_MENU = {
    'app_get_state': _LISTED,
    'app_get_capabilities': 'The menu shows all actions.',
    **dict.fromkeys(('automation_search', 'automation_describe', 'automation_execute'),
                    'flatcam_help replaces the Compact tools.'),
    **dict.fromkeys(('automation_begin', 'gerber_start_edit', 'automation_commit', 'automation_rollback',
                     'gerber_finish_edit', 'gerber_cancel_edit', 'geometry_finish_edit', 'geometry_cancel_edit',
                     'excellon_finish_edit', 'excellon_cancel_edit', 'automation_set_snap'),
                    'Shape actions change objects without opening them.'),
    'automation_execute_batch': 'flatcam_shapes steps does the same.',
    'flatcam_edit_objects': 'flatcam_shapes uses it.',
    **dict.fromkeys(('automation_undo', 'automation_redo', 'flatcam_transform_undo', 'flatcam_transform_redo'),
                    'undo and redo of flatcam_objects replace it.'),
    'automation_import_shapes': _NO_OPEN,
    'flatcam_list_objects': _LISTED,
    'flatcam_get_objects': _LISTED,
    'flatcam_get_object': 'Exact duplicate of flatcam_get_objects for one name.',
    'flatcam_select_object': 'Exact duplicate of flatcam_select_objects for one name.',
    'flatcam_create_object': 'flatcam_objects create makes all three kinds.',
    'flatcam_save_sys': 'Exact duplicate of flatcam_save.',
    'flatcam_gcode_read': 'flatcam_gcode read returns the same text by lines.',
    **dict.fromkeys(('canvas_capture', 'canvas_capture_area', 'canvas_capture_object', 'canvas_capture_selection',
                     'canvas_capture_layers', 'canvas_capture_changes'),
                    'flatcam_inspect capture makes every picture.'),
    'canvas_zoom_fit': 'flatcam_inspect view does it.',
    'canvas_zoom_area': 'flatcam_inspect view does it.',
    'canvas_highlight': _NO_OPEN,
    **dict.fromkeys(('gerber_get_objects', 'gerber_get_selection', 'geometry_get_selection',
                     'excellon_get_selection', 'gerber_select_by_size', 'gerber_invert_selection',
                     'geometry_select_by_size', 'geometry_select_shape', 'geometry_invert_selection',
                     'excellon_select_shape', 'excellon_select_features'), _SELECTION),
    'gerber_delete_marked_polygons': 'delete with refs does the same.',
}

_PLAIN_ARGS = {
    'action': {'type': 'string'},
    'objects': {'type': 'array', 'items': {'type': 'string'}, 'description': 'Object names from flatcam_status.'},
    'args': {'type': 'object', 'description': 'Arguments of the action. If one is wrong, the error shows the correct '
                                              'form.'},
}

_OWN_SCHEMAS = {
    'flatcam_status': {'type': 'object', 'properties': {
        'offset': {'type': 'integer'}, 'limit': {'type': 'integer'},
        'accept_project': {'type': 'string', 'description': 'Only after a project_changed result, with the user.'}}},
    'flatcam_help': {'type': 'object', 'properties': {
        'actions': {'type': 'array', 'items': {'type': 'string'}, 'description': '1 to 10 action names.'}},
        'required': ['actions']},
}


def _schema(name):
    if name in _OWN_SCHEMAS:
        return _OWN_SCHEMAS[name]
    action = dict(_PLAIN_ARGS['action'], enum=list(GROUPS[name]['actions']))
    return {'type': 'object', 'properties': dict(_PLAIN_ARGS, action=action), 'required': ['action']}


def catalog():
    """The tools in the form of the MCP tools/list result."""
    return [dict(name=name, description=group['description'], inputSchema=_schema(name))
            for name, group in GROUPS.items()]
