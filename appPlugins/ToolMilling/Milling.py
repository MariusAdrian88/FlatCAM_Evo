# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     6/15/2020                                      #
# License:  MIT Licence                                    #
# ##########################################################

from PyQt6 import QtWidgets, QtCore, QtGui
from appTool import AppTool
from appGUI.GUIElements import VerticalScrollArea, FCLabel, FCButton, FCFrame, GLay, FCComboBox, FCCheckBox, \
    FCComboBox2, RadioSet, FCDoubleSpinner, FCSpinner, NumericalEvalTupleEntry, FCTable, \
    OptionalInputSection, OptionalHideInputSection, checkbox_column_width, FCTableCheckBox

import logging
from copy import deepcopy
import numpy as np
import sys
import math
import traceback
from contextlib import contextmanager

from shapely import LineString, Point, box
from shapely.affinity import scale

import gettext
import appTranslation as fcTranslate
import builtins

from appDatabase import load_tools_database, tools_database_error_message
from camlib import Geometry, app_option, atc_job_refused, grace, deepcopy_keep_geometry, object_circle_steps
from appCommon.atc import cutter, cutter_text, excellon_mill_cutter, external_atc_xy, mill_tool_diameter
from appHandlers.appHistory import history_of, object_state, SnapshotStep, HistoryStep, HistoryError, states_equal, \
    retained_sizes
from appGUI.machine_profile_ui import lock_plugin_fields, show_locked_fields
from appGUI.ATC import set_atc_column, atc_tool_label
from appPlugins.ToolMilling.MillingUI import MillingUI, is_laser_preprocessor
from appPlugins.ToolMilling import MillingGen
from appCommon.machine_profile.facts import active_profile_of, job_provenance, permanent_areas, resolve_job_facts
from appCommon.SourceProvenance import source_options
from appCommon.tool_diameter import table_diameter, same_tool_diameter, same_tool_properties
from appPlugins.Common.icon_fallback import icon_or_legacy

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext

log = logging.getLogger('base')

# The tool data of a Geometry saved by an older app version keeps its milling settings under older names. FlatCAM 8.994
# uses the name without the 'tools_mill_' prefix (the tool data of real 8.994 projects; FlatCAMGeometry.py of that
# version). FlatCAM Evo before 12.2023 names the probe depth 'tools_mill_z_pdepth' (renamed in 993a195bd).
# modern key -> its older names in the tool data
LEGACY_MILL_DATA_KEYS = {
    'tools_mill_cutz': ('cutz',),
    'tools_mill_vtipdia': ('vtipdia',),
    'tools_mill_vtipangle': ('vtipangle',),
    'tools_mill_multidepth': ('multidepth',),
    'tools_mill_depth_strategy': ('depth_strategy',),
    'tools_mill_advance': ('advance',),
    'tools_mill_ramp_angle': ('ramp_angle',),
    'tools_mill_depthperpass': ('depthperpass',),
    'tools_mill_travelz': ('travelz',),
    'tools_mill_toolchange': ('toolchange',),
    'tools_mill_toolchangez': ('toolchangez',),
    'tools_mill_toolchangexy': ('toolchangexy',),
    'tools_mill_startz': ('startz',),
    'tools_mill_endz': ('endz',),
    'tools_mill_endxy': ('endxy',),
    'tools_mill_feedrate': ('feedrate',),
    'tools_mill_feedrate_z': ('feedrate_z',),
    'tools_mill_feedrate_rapid': ('feedrate_rapid',),
    'tools_mill_spindlespeed': ('spindlespeed',),    # a laser preprocessor: the laser power, as now
    'tools_mill_spindledir': ('spindledir',),
    'tools_mill_laser_on': ('spindledir',),     # the laser preprocessors of 8.994 used it: M03 for CW, M04 for CCW
    'tools_mill_dwell': ('dwell',),
    'tools_mill_dwelltime': ('dwelltime',),
    'tools_mill_ppname_g': ('ppname_g',),
    'tools_mill_extracut': ('extracut',),
    'tools_mill_extracut_length': ('extracut_length',),
    'tools_mill_f_plunge': ('f_plunge',),
    'tools_mill_z_p_depth': ('tools_mill_z_pdepth', 'z_pdepth'),
    'tools_mill_feedrate_probe': ('feedrate_probe',),
    'tools_mill_area_exclusion': ('area_exclusion',),
    'tools_mill_area_shape': ('area_shape',),
    'tools_mill_area_strategy': ('area_strategy',),
    'tools_mill_area_overz': ('area_overz',),
    'tools_mill_polish': ('polish',),
    'tools_mill_polish_margin': ('polish_margin',),
    'tools_mill_polish_overlap': ('polish_overlap',),
    'tools_mill_polish_method': ('polish_method',),
    'tools_mill_optimization_type': ('optimization_type',),
    'tools_mill_search_time': ('search_time',),
}

# Geometry depth settings that never belong to an Excellon milling record.
GEOMETRY_DEPTH_KEYS = ('tools_mill_depth_strategy', 'tools_mill_advance', 'tools_mill_ramp_angle')

# The older value of these settings in the tool data can be the text of a combo box: the development builds of
# 21-28.10.2020 (0b94eef84 to eb7de1173, before the FlatCAM 8.994 release) saved the polish method as 'Standard', 'Seed'
# or 'Lines' (translated in another interface language); the 8.994 release and FlatCAM Evo save the index. The laser ON
# code comes from the 8.994 spindle direction: the 8.994 GRBL_laser and Z_laser sent M03 for CW, M04 for CCW (its
# multi-geometry job took the direction from the tool, its single-geometry job from the application option). The
# 'tools_mill_spindledir' of FlatCAM Evo before 12.2023 does not give it: the GRBL_laser and Z_laser (GRBL_laser_z) of
# the Evo builds of 12.2020 to 01.2022 (3d83f93d5 to 13ec36e50) still sent M03 or M04 from the spindle direction, those
# of 01.2022 to 12.2023 (13ec36e50 to 993a195bd) M3 for any direction, and their tool data cannot tell them apart. So
# such a tool gets the application laser ON code, also a laser tool saved with CCW in 2021 (it made M04 then).
# modern key -> the modern value of each older text
LEGACY_MILL_DATA_TEXTS = {
    'tools_mill_polish_method': {'standard': 0, 'seed': 1, 'lines': 2},
    'tools_mill_laser_on': {'cw': 'M03', 'ccw': 'M04'},
}

# FlatCAM 8.994 keeps these settings in the tool itself, next to its data. The offset, type and tool_type are combo box
# texts. The 8.994 release saves the type in English; a translated type comes from older versions (before bb2bb7fc2,
# 2020-11-03: 8.993 and older), from a Tools Database entry saved by them, or from the 8.994 polishing (_('Polish')).
# modern key -> (older key, the modern value of each older value; None when the value is the same)
LEGACY_MILL_TOOL_KEYS = {
    'tools_mill_tooldia': ('tooldia', None),
    'tools_mill_offset_value': ('offset_value', None),
    'tools_mill_offset_type': ('offset', {'path': 0, 'in': 1, 'out': 2, 'custom': 3}),
    'tools_mill_job_type': ('type', {'rough': 0, 'finish': 1, 'iso': 2}),
    'tools_mill_tool_shape': ('tool_type', {'c1': 0, 'c2': 1, 'c3': 2, 'c4': 3, 'b': 4, 'v': 5}),
}

# FlatCAM 8.994 preprocessors that have another name now (renamed in baeb4b87e, 13ec36e50 and eb9e7b420)
LEGACY_PREPROCESSOR_NAMES = {'grbl_11': 'GRBL_11', 'line_xyz': 'Line_xyz', 'Z_laser': 'GRBL_laser_z'}


def legacy_choice(value, choices):
    """
    The modern value of an older combo box choice: its English text ('Path', 'Iso', 'C1', 'Standard', 'CW'...; spaces
    and case are ignored, 8.994 sometimes saved them with spaces) or an int that is already a modern index. None when it
    is not recognized (e.g. a translated text).
    """
    if type(value) is int:
        return value if value in choices.values() else None
    return choices.get(str(value).strip().lower())


def legacy_mill_value(tool, key):
    """
    Find the milling setting 'key' that a tool made by an older app version keeps under an older name.

    :param tool:    a tool of a Geometry: {'tooldia': ..., 'data': {...}, ...}
    :param key:     a modern 'tools_mill_*' key
    :return:        (True, a copy of the value; a renamed preprocessor gets its current name, a combo box text its
                    modern value) or (False, None) when the tool has no recognized older setting
    """
    data = tool['data']
    for old_key in LEGACY_MILL_DATA_KEYS.get(key, ()):
        if old_key in data:
            value = deepcopy(data[old_key])
            if key == 'tools_mill_ppname_g' and isinstance(value, str):
                value = LEGACY_PREPROCESSOR_NAMES.get(value, value)
            elif key in LEGACY_MILL_DATA_TEXTS:
                value = legacy_choice(value, LEGACY_MILL_DATA_TEXTS[key])
                if value is None:
                    return False, None
            return True, value
    if key == 'tools_mill_depth_strategy':
        for old_key in ('tools_mill_multidepth', 'multidepth'):
            if old_key in data:
                return True, 'multi' if data[old_key] else 'single'
    if key in LEGACY_MILL_TOOL_KEYS:
        old_key, values = LEGACY_MILL_TOOL_KEYS[key]
        if old_key in tool:
            if values is None:
                return True, deepcopy(tool[old_key])
            value = legacy_choice(tool[old_key], values)
            if value is not None:
                return True, value
    return False, None


class HybridGeoExc:
    def __init__(self, app):
        self.app = app
        self.decimals = self.app.decimals

        """
        self.tools = {}
        This is a dictionary. Each dict key is associated with a tool used in tools_table_mill_geo. The key is the 
        tool_id of the tools and the value is another dict that will hold the data under the following form:
            {tooluid:   {
                        'tooldia': 1,
                        'data': self.default_tool_data
                        'solid_geometry': []
                        }
            }
        """
        self.obj_options = {}
        self.tools = {}
        self.solid_geometry = []

        kind = 'geometry'
        for option in self.app.options:
            if option.find(kind + "_") == 0:
                oname = option[len(kind) + 1:]
                self.obj_options[oname] = app_option(self.app, option)
        for option in self.app.options:
            if option.find('tools_mill_') == 0:
                self.obj_options[option] = app_option(self.app, option)
        for option in self.app.options:
            if option.find('tools_') == 0:
                self.obj_options[option] = app_option(self.app, option)

        self.obj_options['xmin'] = 0
        self.obj_options['ymin'] = 0
        self.obj_options['xmax'] = 0
        self.obj_options['ymax'] = 0


def tool_setting_problems(data, generation=False, excellon=False):
    """
    The settings of a tool that are most likely a mistake: [(level, option keys, message)]. 'warning' is for a job
    that can be made, 'error' for a job that can not be made right. The job itself warns about the signs of Cut Z and
    Travel Z when it is made: generation=True leaves them out. An Excellon milling tool validates only the parameters
    of its cut method; a Geometry tool (excellon=False) keeps the overlap and Multi-Depth checks.
    """
    def number(key):
        try:
            return float(data[key])
        except (KeyError, TypeError, ValueError):
            return None

    problems = []
    laser = is_laser_preprocessor(data.get('tools_mill_ppname_g', ''))
    cutz, travelz = number('tools_mill_cutz'), number('tools_mill_travelz')
    if not laser and not generation:
        if cutz is not None and cutz > 0:
            problems.append(('warning', ('tools_mill_cutz',),
                             _("Cut Z is above zero: the job cuts at the same value below zero.")))
        if travelz is not None and travelz < 0:
            problems.append(('warning', ('tools_mill_travelz',),
                             _("Travel Z is below zero: the job travels at the same value above zero.")))
    dia = number('tools_mill_tooldia')
    if dia is not None and dia <= 0:
        problems.append(('error', ('tools_mill_tooldia', 'tools_mill_milling_dia'),
                         _("The tool diameter must be above zero.")))
    if excellon:
        if laser and data.get('tools_mill_cutz') is None:
            cutz = 0.0
        if generation and (cutz is None or not math.isfinite(cutz)):
            problems.append(('error', ('tools_mill_cutz',), _("Cut Z must be a finite number.")))
        method = MillingGen.excellon_method(data)
        if method not in ('contour', 'pocket', 'helical'):
            problems.append(('error', ('tools_mill_milling_method',),
                             _("Unknown milling method '%s': use Contour, Pocket or Helical.") % str(method)))
            method = 'contour'
        if method == 'pocket':
            overlap = number('tools_mill_milling_overlap')
            if overlap is None or not math.isfinite(overlap):
                problems.append(('error', ('tools_mill_milling_overlap',),
                                 _("The overlap must be a finite number between 0 and 100%.")))
            elif overlap < 0:
                problems.append(('error', ('tools_mill_milling_overlap',),
                                 _("The overlap must be zero or above.")))
            elif overlap >= 100:
                problems.append(('error', ('tools_mill_milling_overlap',),
                                 _("The overlap must be less than 100%: the tool passes do not advance.")))
        polish_overlap = number('tools_mill_polish_overlap')
        if polish_overlap is not None and polish_overlap >= 100 and data.get('tools_mill_job_type') == 3:
            problems.append(('warning', ('tools_mill_polish_overlap',),
                             _("The overlap must be less than 100%: the tool passes do not advance.")))
        if method in ('contour', 'pocket') and data.get('tools_mill_multidepth'):
            depth = number('tools_mill_depthperpass')
            if depth is None or not math.isfinite(depth) or depth <= 0:
                problems.append(('error', ('tools_mill_depthperpass', 'tools_mill_multidepth'),
                                 _("Depth per Pass must be above zero when Multi-Depth is on.")))
        if method == 'helical':
            advance = number('tools_mill_milling_advance')
            if advance is None or not math.isfinite(advance) or advance <= 0:
                problems.append(('error', ('tools_mill_milling_advance',),
                                 _("The helical Advance must be a finite value above zero.")))
    else:
        for key in ('tools_mill_milling_overlap', 'tools_mill_polish_overlap'):
            overlap = number(key)
            if overlap is not None and overlap >= 100 and (key != 'tools_mill_polish_overlap' or
                                                           data.get('tools_mill_job_type') == 3):
                problems.append(('warning', (key,), _("The overlap must be less than 100%: the tool passes do not advance.")))
        # the Geometry depth strategy: an explicit one (also under its unprefixed legacy key), else the
        # legacy Multi-Depth checkbox
        explicit_strategy = data.get('tools_mill_depth_strategy') is not None \
            or data.get('depth_strategy') is not None
        strategy = 'single' if laser else data.get('tools_mill_depth_strategy')
        if strategy is None:
            strategy = data.get('depth_strategy')
        if strategy is None:
            multidepth = data.get('tools_mill_multidepth')
            if multidepth is None:
                multidepth = data.get('multidepth')
            strategy = 'multi' if multidepth else 'single'
        if strategy not in ('single', 'multi', 'helical', 'ramp'):
            problems.append(('error', ('tools_mill_depth_strategy',),
                             _("Unknown depth strategy '%s': use Single Pass, Multi-Depth, Helical or Ramp Entry.")
                             % str(strategy)))
        elif strategy in ('multi', 'ramp'):
            depth = number('tools_mill_depthperpass')
            if 'tools_mill_depthperpass' not in data and 'depthperpass' in data:
                depth = number('depthperpass')
            if depth is None or not math.isfinite(depth):
                problems.append(('error', ('tools_mill_depthperpass', 'tools_mill_depth_strategy'),
                                 _("Depth per Pass must be a finite value above zero when Multi-Depth is on.")
                                 if strategy == 'multi' else
                                 _("The ramp Depth per Pass must be a finite value above zero.")))
            elif depth < 0 or (depth == 0 and explicit_strategy):
                # a legacy Multi-Depth record with a zero step cuts in one pass, as it always did
                problems.append(('error', ('tools_mill_depthperpass', 'tools_mill_depth_strategy'),
                                 _("Depth per Pass must be above zero when Multi-Depth is on.")
                                 if strategy == 'multi' else
                                 _("The ramp Depth per Pass must be a finite value above zero.")))
            if strategy == 'ramp':
                angle = number('tools_mill_ramp_angle')
                if 'tools_mill_ramp_angle' not in data and 'ramp_angle' in data:
                    angle = number('ramp_angle')
                if angle is None or not math.isfinite(angle) or not 0 < angle < 90:
                    problems.append(('error', ('tools_mill_ramp_angle', 'tools_mill_depth_strategy'),
                                     _("The Ramp Angle must be above zero and below 90 degrees.")))
        elif strategy == 'helical':
            advance = number('tools_mill_advance')
            if 'tools_mill_advance' not in data and 'advance' in data:
                advance = number('advance')
            if advance is None or not math.isfinite(advance) or advance <= 0:
                problems.append(('error', ('tools_mill_advance', 'tools_mill_depth_strategy'),
                                 _("The helical Advance must be a finite value above zero.")))
    return problems


class ToolDataStep(HistoryStep):
    """The data of the tools of 1 object before and after a parameter edit: the edit changes nothing else."""

    def __init__(self, label, uid, before, after):
        self.label = label
        self.uid = uid
        self.states = (before, after)      # ({tool uid: data of the tool}, {tool uid: data of the tool})
        self._geoms = retained_sizes(before, after)
        self.size = sum(self._geoms.values())

    def geometry_sizes(self):
        return self._geoms

    def uids(self):
        return {self.uid}

    def _run(self, history, state):
        obj = history.find_or_fail(self.uid)
        for tooluid, data in state.items():
            if tooluid not in obj.tools:
                raise HistoryError(_("The tools of this step do not exist anymore."))
        for tooluid, data in state.items():
            obj.tools[tooluid]['data'] = deepcopy_keep_geometry(data)
        if getattr(obj, 'ui', None) is not None and hasattr(obj, 'to_form'):
            obj.to_form()
        history.after_change(obj, None)

    def undo(self, history):
        self._run(history, self.states[0])

    def redo(self, history):
        self._run(history, self.states[1])


def _tools_data(obj):
    return {uid: deepcopy_keep_geometry(tool['data']) for uid, tool in obj.tools.items() if 'data' in tool}


@contextmanager
def _history_step(tool, label, data_only=False):
    """
    1 Undo step with the state of the target object of the plugin before and after the body (none if the body changed
    nothing). A step recorded inside another step is part of it. Only the handlers of a user action use it: building
    the UI never records. data_only: the body changes only the data of the tools (a parameter edit): the step keeps
    that, not the whole object.
    """
    obj = tool.target_obj
    history = history_of(tool.app)
    nested = getattr(tool, '_history_depth', 0)
    if obj is None or nested or not hasattr(obj, 'history_uid') or not history.is_recording():
        yield
        return
    tool._history_depth = 1
    before = _tools_data(obj) if data_only else object_state(obj)
    try:
        yield
    finally:
        tool._history_depth = 0
        after = _tools_data(obj) if data_only else object_state(obj)
        same = states_equal(before, after)
        if not same:
            if data_only:
                history.push(ToolDataStep(_("Milling") + ': ' + label, obj.history_uid, before, after))
            else:
                history.push(SnapshotStep(_("Milling") + ': ' + label, [(obj.history_uid, before, after)]))


class ToolMilling(Geometry, AppTool):
    build_ui_sig = QtCore.pyqtSignal()
    launch_job = QtCore.pyqtSignal()
    locked_form_keys = {}       # {key: note} of the keys that the active machine profile locks in this form
    locked_form_values = {}

    def locked_field_maps(self):
        return self.form_fields, self.general_form_fields

    def __init__(self, app):
        self.app = app
        self.decimals = self.app.decimals

        AppTool.__init__(self, app)
        # no fixed steps: the circles follow the preferences "Circles" of their kind
        Geometry.__init__(self, app=app)

        # #############################################################################
        # ######################### Tool GUI ##########################################
        # #############################################################################
        self.ui = None
        self.pluginName = _("Milling")

        # #############################################################################
        # ########################## VARIABLES ########################################
        # #############################################################################
        self.units = ''
        self.tooluid = 0

        # dict that holds the object names and the option name
        # the key is the object name (defines in ObjectUI) for each UI element that is a parameter
        # particular for a tool and the value is the actual name of the option that the UI element is changing
        self.name2option = {}

        # store here the default data for Geometry Data
        self.default_data = {}

        # store here the Geometry tools selected in the Geo Tools Table
        self.sel_tools = {}

        self.obj_name = ""
        self.target_obj = None
        self._atc_display_on = False

        self.first_click = False
        self.cursor_pos = None
        self.mouse_is_dragging = False

        # store here the points for the "Polygon" area selection shape
        self.points = []

        # variable to store the total amount of drills per job
        self.tot_drill_cnt = 0
        self.tool_row = 0

        # variable to store the total amount of slots per job
        self.tot_slot_cnt = 0
        self.tool_row_slots = 0

        # variable to store the current row in the (geo) tools table
        self.current_row = -1

        # variable to store the distance travelled
        self.travel_distance = 0.0

        self.grid_status_memory = self.app.ui.grid_snap_btn.isChecked()

        # store here the state of the exclusion checkbox state to be restored after building the UI
        # TODO add this in the self.app.options dict and in Preferences
        self.exclusion_area_cb_is_checked = False

        # store here solid_geometry when there are tool with isolation job
        self.solid_geometry = []

        self.tooldia = None

        # multiprocessing
        self.pool = self.app.pool
        self.results = []

        # disconnect flags
        self.area_sel_disconnect_flag = False
        self.poly_sel_disconnect_flag = False

        # updated in the self.set_tool_ui()
        self.form_fields = {}
        self.general_form_fields = {}

        self.old_tool_dia = None
        self.poly_drawn = False

    def install(self, icon=None, separator=None, **kwargs):
        AppTool.install(self, icon, separator, shortcut='Alt+M', **kwargs)

    def run(self, toggle=True):
        self.app.defaults.report_usage("ToolMilling()")

        if toggle:
            # if the splitter is hidden, display it
            if self.app.ui.splitter.sizes()[0] == 0:
                self.app.ui.splitter.setSizes([1, 1])

            # if the Tool Tab is hidden display it, else hide it but only if the objectName is the same
            found_idx = None
            for idx in range(self.app.ui.notebook.count()):
                if self.app.ui.notebook.widget(idx).objectName() == "plugin_tab":
                    found_idx = idx
                    break
            # show the Tab
            if not found_idx:
                try:
                    self.app.ui.notebook.addTab(self.app.ui.plugin_tab, _("Plugin"))
                except RuntimeError:
                    self.app.ui.plugin_tab = QtWidgets.QWidget()
                    self.app.ui.plugin_tab.setObjectName("plugin_tab")
                    self.app.ui.plugin_tab_layout = QtWidgets.QVBoxLayout(self.app.ui.plugin_tab)
                    self.app.ui.plugin_tab_layout.setContentsMargins(2, 2, 2, 2)

                    self.app.ui.plugin_scroll_area = VerticalScrollArea()
                    self.app.ui.plugin_tab_layout.addWidget(self.app.ui.plugin_scroll_area)
                    self.app.ui.notebook.addTab(self.app.ui.plugin_tab, _("Plugin"))
                # focus on Tool Tab
                self.app.ui.notebook.setCurrentWidget(self.app.ui.plugin_tab)

            try:
                if self.app.ui.plugin_scroll_area.widget().objectName() == self.pluginName and found_idx:
                    # if the Tool Tab is not focused, focus on it
                    if not self.app.ui.notebook.currentWidget() is self.app.ui.plugin_tab:
                        # focus on Tool Tab
                        self.app.ui.notebook.setCurrentWidget(self.app.ui.plugin_tab)
                    else:
                        # else remove the Tool Tab
                        self.app.ui.notebook.setCurrentWidget(self.app.ui.properties_tab)
                        self.app.ui.notebook.removeTab(2)

                        # if there are no objects loaded in the app then hide the Notebook widget
                        if not self.app.collection.get_list():
                            self.app.ui.splitter.setSizes([0, 1])
            except AttributeError:
                pass
        else:
            if self.app.ui.splitter.sizes()[0] == 0:
                self.app.ui.splitter.setSizes([1, 1])

        self.set_tool_ui()

        super().run()

        # reset those objects on a new run
        self.target_obj = None
        self.obj_name = ''

        self.build_ui()

        # all the tools are selected by default
        self.ui.tools_table_mill_exc.selectAll()

        self.app.ui.notebook.setTabText(2, _("Milling"))

    def connect_signals(self):
        # #############################################################################
        # ############################ SIGNALS ########################################
        # #############################################################################
        self.build_ui_sig.connect(self.build_ui)

        self.ui.level.toggled.connect(self.on_level_changed)

        # add Tool
        self.ui.search_and_add_btn.clicked.connect(lambda: self.on_tool_add())
        self.ui.deltool_btn.clicked.connect(lambda: self.on_tool_delete())
        self.ui.addtool_from_db_btn.clicked.connect(self.on_tool_add_from_db_clicked)

        self.ui.target_radio.activated_custom.connect(self.on_target_changed)
        self.ui.job_type_combo.currentIndexChanged.connect(self.on_job_changed)
        self.ui.offset_type_combo.currentIndexChanged.connect(self.on_offset_type_changed)
        self.ui.pp_geo_name_cb.activated.connect(self.on_pp_changed)

        self.ui.apply_param_to_all.clicked.connect(self.on_apply_param_to_all_clicked)
        self.ui.tools_table_mill_exc.drag_drop_sig.connect(self.on_exc_rebuild_ui)

        # Exclusion areas signals
        self.ui.exclusion_table.horizontalHeader().sectionClicked.connect(self.exclusion_table_toggle_all)
        self.ui.exclusion_table.lost_focus.connect(self.clear_selection)
        self.ui.exclusion_table.itemClicked.connect(self.draw_sel_shape)
        self.ui.add_area_button.clicked.connect(self.on_add_area_click)
        self.ui.delete_area_button.clicked.connect(self.on_clear_area_click)
        self.ui.delete_sel_area_button.clicked.connect(self.on_delete_sel_areas)
        self.ui.strategy_radio.activated_custom.connect(self.on_strategy)

        # Geo Tools Table signals
        self.ui.tools_table_mill_geo.drag_drop_sig.connect(self.on_geo_rebuild_ui)
        self.ui.tools_table_mill_geo.horizontalHeader().sectionClicked.connect(self.on_toggle_all_rows)

        # Generate CNCJob
        self.launch_job.connect(self.generate_cnc_job_handler)
        self.ui.generate_cnc_button.clicked.connect(self.on_generate_cncjob_click)

        # Reset Tool
        self.ui.reset_button.clicked.connect(self.set_tool_ui)
        # Cleanup on Graceful exit (CTRL+ALT+X combo key)
        self.app.cleanup.connect(self.set_tool_ui)

    def disconnect_signals(self):
        # #############################################################################
        # ############################ SIGNALS ########################################
        # #############################################################################
        try:
            self.build_ui_sig.disconnect()
        except (TypeError, AttributeError):
            pass

        try:
            self.ui.level.toggled.disconnect()
        except (TypeError, AttributeError):
            pass

        # add Tool
        try:
            self.ui.search_and_add_btn.clicked.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.deltool_btn.clicked.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.addtool_from_db_btn.clicked.disconnect()
        except (TypeError, AttributeError):
            pass

        try:
            self.ui.target_radio.activated_custom.disconnect()
        except (TypeError, AttributeError):
            pass

        try:
            self.ui.job_type_combo.currentIndexChanged.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.offset_type_combo.currentIndexChanged.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.pp_geo_name_cb.activated.disconnect()
        except (TypeError, AttributeError):
            pass

        try:
            self.ui.apply_param_to_all.clicked.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.tools_table_mill_exc.drag_drop_sig.disconnect()
        except (TypeError, AttributeError):
            pass

        # Exclusion areas signals
        try:
            self.ui.exclusion_table.horizontalHeader().sectionClicked.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.exclusion_table.lost_focus.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.exclusion_table.itemClicked.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.add_area_button.clicked.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.delete_area_button.clicked.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.delete_sel_area_button.clicked.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.strategy_radio.activated_custom.disconnect()
        except (TypeError, AttributeError):
            pass

        # Geo Tools Table signals
        try:
            self.ui.tools_table_mill_geo.drag_drop_sig.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.tools_table_mill_geo.horizontalHeader().sectionClicked.disconnect()
        except (TypeError, AttributeError):
            pass

        # Generate CNCJob
        try:
            self.launch_job.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.generate_cnc_button.clicked.disconnect()
        except (TypeError, AttributeError):
            pass

        # Reset Tool
        try:
            self.ui.reset_button.clicked.disconnect()
        except (TypeError, AttributeError):
            pass
        # Cleanup on Graceful exit (CTRL+ALT+X combo key)
        # only this plugin's slot: the other plugins and the GRBL Sender keep theirs
        try:
            self.app.cleanup.disconnect(self.set_tool_ui)
        except (TypeError, RuntimeError, AttributeError):
            pass

    def set_context_menu(self):

        # #############################################################################################################
        # ############################### TOOLS TABLE context menu ####################################################
        # #############################################################################################################
        self.ui.tools_table_mill_geo.setupContextMenu()
        self.ui.tools_table_mill_geo.addContextMenu(
            _("Pick from DB"), self.on_tool_add_from_db_clicked,
            icon=icon_or_legacy(self.app, 'plus', 16, '/plus16.png'))
        self.ui.tools_table_mill_geo.addContextMenu(
            _("Copy"), self.on_tool_copy,
            icon=icon_or_legacy(self.app, 'copy', 16, '/copy16.png'))
        self.ui.tools_table_mill_geo.addContextMenu(
            _("Delete"), lambda: self.on_tool_delete(all_tools=None),
            icon=icon_or_legacy(self.app, 'trash', 16, '/trash16.png'))

        # #############################################################################################################
        # ############################## EXCLUSION TABLE context menu #################################################
        # #############################################################################################################
        self.ui.exclusion_table.setupContextMenu()
        self.ui.exclusion_table.addContextMenu(
            '%s %s' % (_("Copy"), _("coords")), self.on_copy_exclusion_area_coords,
            icon=icon_or_legacy(self.app, 'copy', 16, '/copy16.png')
        )
        self.ui.exclusion_table.addContextMenu(
            _("Delete"), self.on_delete_sel_areas, icon=icon_or_legacy(self.app, 'trash', 16, '/trash16.png')
        )

    def unset_context_menu(self):
        self.ui.tools_table_mill_geo.removeContextMenu()

    def init_ui(self):
        self.ui = MillingUI(layout=self.layout, app=self.app, name=self.pluginName)
        self.add_object_creation_controls()

    def _load_default_data(self):
        self.default_data.clear()
        kind = 'geometry'
        for option in self.app.options:
            if option.find(kind + "_") == 0:
                oname = option[len(kind) + 1:]
                self.default_data[oname] = app_option(self.app, option)

            if option.find('tools_') == 0:
                self.default_data[option] = app_option(self.app, option)

        # fill in self.default_data values from self.options
        for opt_key, opt_val in self.app.options.items():
            if opt_key.find('geometry_') == 0:
                oname = opt_key[len('geometry_'):]
                self.default_data[oname] = deepcopy(opt_val)
        for opt_key, opt_val in self.app.options.items():
            if opt_key.find('tools_') == 0:
                self.default_data[opt_key] = deepcopy(opt_val)

    def units_changed(self):
        # The Tools Database callback (on_tool_from_db_inserted) can add a tool while the panel is closed, and it
        # starts from default_data: the defaults are in the old units until they are read again.
        ToolMilling._load_default_data(self)

    def set_tool_ui(self):
        self.units = self.app.app_units.upper()
        self.old_tool_dia = app_option(self.app, 'tools_iso_newdia')

        self.obj_name = ""
        self.target_obj = None

        self.first_click = False
        self.cursor_pos = None
        self.mouse_is_dragging = False

        self.clear_ui(self.layout)
        self.init_ui()

        # Update the GUI data holding structures: before anything uses them (the target change below fills the form)
        self.form_fields = {
            # Excellon properties
            "tools_mill_milling_type": self.ui.milling_type_radio,
            "tools_mill_milling_dia": self.ui.mill_dia_entry,
            "tools_mill_milling_overlap": self.ui.overlap_entry,
            "tools_mill_milling_method": self.ui.cut_method_combo,
            "tools_mill_milling_advance": self.ui.advance_entry,

            # Geometry properties
            # "tools_mill_tooldia": self.ui.addtool_entry,
            "tools_mill_offset_type": self.ui.offset_type_combo,
            "tools_mill_offset_value": self.ui.offset_entry,

            "tools_mill_tool_shape": self.ui.tool_shape_combo,
            "tools_mill_job_type": self.ui.job_type_combo,
            "tools_mill_polish_margin": self.ui.polish_margin_entry,
            "tools_mill_polish_overlap": self.ui.polish_over_entry,
            "tools_mill_polish_method": self.ui.polish_method_combo,

            "tools_mill_vtipdia": self.ui.tipdia_entry,
            "tools_mill_vtipangle": self.ui.tipangle_entry,

            "tools_mill_cutz": self.ui.cutz_entry,
            "tools_mill_multidepth": self.ui.mpass_cb,
            "tools_mill_depth_strategy": self.ui.depth_strategy_combo,
            "tools_mill_depthperpass": self.ui.maxdepth_entry,
            "tools_mill_advance": self.ui.geo_advance_entry,
            "tools_mill_ramp_angle": self.ui.ramp_angle_entry,

            "tools_mill_travelz": self.ui.travelz_entry,
            "tools_mill_feedrate": self.ui.xyfeedrate_entry,
            "tools_mill_feedrate_z": self.ui.feedrate_z_entry,
            "tools_mill_feedrate_rapid": self.ui.feedrate_rapid_entry,

            "tools_mill_extracut": self.ui.extracut_cb,
            "tools_mill_extracut_length": self.ui.e_cut_entry,

            "tools_mill_spindlespeed": self.ui.spindlespeed_entry,
            "tools_mill_dwell": self.ui.dwell_cb,
            "tools_mill_dwelltime": self.ui.dwelltime_entry,
            "tools_mill_min_power": self.ui.las_min_pwr_entry,
            "tools_mill_laser_on": self.ui.laser_turn_on_combo,

            # the ATC number of the cutter: no 'tools_mill_' prefix (see storage_to_form())
            "atc_tool_number": self.ui.atc_tool_entry,
        }

        self.general_form_fields = {
            "tools_mill_toolchange": self.ui.toolchange_cb,
            "tools_mill_toolchangez": self.ui.toolchangez_entry,
            "tools_mill_toolchangexy": self.ui.toolchangexy_entry,

            "tools_mill_endz": self.ui.endz_entry,
            "tools_mill_endxy": self.ui.endxy_entry,

            "tools_mill_z_p_depth": self.ui.pdepth_entry,
            "tools_mill_probe_plate": self.ui.probe_plate_entry,
            "tools_mill_feedrate_probe": self.ui.feedrate_probe_entry,
            "tools_mill_ppname_g": self.ui.pp_geo_name_cb,
            "tools_mill_optimization_type": self.ui.opt_algorithm_combo,
            "tools_mill_search_time": self.ui.opt_time_entry,
            "seg_x":    self.ui.seg_x_entry,
            "seg_y":    self.ui.seg_y_entry,

            # "gcode_type": self.ui.excellon_gcode_type_radio,
            "tools_mill_area_exclusion": self.ui.exclusion_cb,
            "tools_mill_area_shape": self.ui.area_shape_radio,
            "tools_mill_area_strategy": self.ui.strategy_radio,
            "tools_mill_area_overz": self.ui.over_z_entry,
        }

        self.name2option = {
            "milling_type":     "tools_mill_milling_type",
            "milling_dia":      "tools_mill_milling_dia",
            "milling_overlap": "tools_mill_milling_overlap",
            "mill_milling_method": "tools_mill_milling_method",
            "mill_milling_advance": "tools_mill_milling_advance",

            "mill_offset_type": "tools_mill_offset_type",
            "mill_offset":      "tools_mill_offset_value",

            "mill_tool_shape":   "tools_mill_tool_shape",
            "mill_job_type":       "tools_mill_job_type",

            "mill_polish_margin":   "tools_mill_polish_margin",
            "mill_polish_overlap":          "tools_mill_polish_overlap",
            "mill_polish_method":      "tools_mill_polish_method",

            "mill_tipdia":         "tools_mill_vtipdia",
            "mill_tipangle":    "tools_mill_vtipangle",

            "mill_cutz":    "tools_mill_cutz",
            "mill_multidepth":       "tools_mill_multidepth",
            "mill_depth_strategy":   "tools_mill_depth_strategy",
            "mill_depthperpass":       "tools_mill_depthperpass",
            "mill_advance":          "tools_mill_advance",
            "mill_ramp_angle":       "tools_mill_ramp_angle",

            "mill_travelz": "tools_mill_travelz",
            "mill_feedratexy": "tools_mill_feedrate",
            "mill_feedratez": "tools_mill_feedrate_z",
            "mill_fr_rapid": "tools_mill_feedrate_rapid",

            "mill_extracut": "tools_mill_extracut",
            "mill_extracut_length": "tools_mill_extracut_length",

            "mill_spindlespeed": "tools_mill_spindlespeed",
            "mill_dwell": "tools_mill_dwell",
            "mill_dwelltime": "tools_mill_dwelltime",
            "mill_minpower": "tools_mill_min_power",
            "mill_laser_turn_on": "tools_mill_laser_on",
            "mill_atc_tool_number": "atc_tool_number",

            # General Parameters
            "mill_toolchange": "tools_mill_toolchange",
            "mill_toolchangez": "tools_mill_toolchangez",
            "mill_toolchangexy": "tools_mill_toolchangexy",

            "mill_endz": "tools_mill_endz",
            "mill_endxy": "tools_mill_endxy",

            "mill_depth_probe": "tools_mill_z_p_depth",
            "mill_probe_plate": "tools_mill_probe_plate",
            "mill_fr_probe": "tools_mill_feedrate_probe",
            "mill_ppname_g": "tools_mill_ppname_g",
            "mill_opt_type": "tools_mill_optimization_type",
            "mill_search_time": "tools_mill_search_time",
            "mill_seg_x":    "seg_x",
            "mill_seg_y":    "seg_y",

            "mill_exclusion": "tools_mill_area_exclusion",
            "mill_area_shape": "tools_mill_area_shape",
            "mill_strategy": "tools_mill_area_strategy",
            "mill_overz": "tools_mill_area_overz",
        }

        self.unset_context_menu()
        self.set_context_menu()

        self.disconnect_signals()
        self.connect_signals()
        lock_plugin_fields(self)

        # try to select in the Target combobox the active object
        selected_obj = self.app.collection.get_active()
        try:

            if not selected_obj:
                self.ui.target_radio.set_value('geo')
                self.ui.object_combo.setCurrentIndex(0)
            else:
                if selected_obj.kind == 'excellon':
                    self.ui.target_radio.set_value('exc')
                    self.ui.object_combo.set_value(selected_obj.obj_options['name'])
                elif selected_obj.kind == 'geometry':
                    self.ui.target_radio.set_value('geo')
                    self.ui.object_combo.set_value(selected_obj.obj_options['name'])
                else:
                    self.ui.target_radio.set_value('geo')
                    self.ui.object_combo.setCurrentIndex(0)

        except Exception as err:
            self.app.log.exception("ToolMilling.set_tool_ui() --> %s" % str(err))

        # reset the Geometry preprocessor combo
        self.fill_pp_combo()

        # Fill form fields
        self.to_form()

        self.ui.tools_frame.show()

        self.ui.order_combo.set_value(app_option(self.app, 'tools_drill_tool_order'))
        self.ui.milling_type_radio.set_value(app_option(self.app, 'tools_mill_milling_type'))

        # init the working variables
        ToolMilling._load_default_data(self)

        # ########################################
        # #######3 TEMP SETTINGS #################
        # ########################################

        try:
            self.ui.addtool_entry.set_value(selected_obj.obj_options["tools_mill_tooldia"])
        except AttributeError:
            self.ui.addtool_entry.set_value(app_option(self.app, 'tools_mill_tooldia'))

        self.on_object_changed()
        if self.target_obj:
            self.build_ui()

        try:
            self.ui.object_combo.currentIndexChanged.disconnect()
        except (AttributeError, TypeError):
            pass
        self.ui.object_combo.currentIndexChanged.connect(self.on_object_changed)

        self.ui.offset_type_combo.set_value(0)  # 'Path'

        # handle the Plot checkbox
        self.plot_cb_handler()

        # Show/Hide Advanced Options
        app_mode = app_option(self.app, 'global_app_level')
        self.change_level(app_mode)

        self.ui.tools_table_mill_geo.drag_drop = True

    def plot_cb_handler(self):
        # load the Milling object
        self.obj_name = self.ui.object_combo.currentText()

        # Get source object.
        try:
            self.target_obj = self.app.collection.get_by_name(self.obj_name)
        except Exception:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not retrieve object"), str(self.obj_name)))
            return

        try:
            self.ui.plot_cb.stateChanged.disconnect()
        except (AttributeError, TypeError):
            pass

        self.ui.plot_cb.stateChanged.connect(self.on_plot_clicked)
        if self.target_obj is not None:
            self.ui.plot_cb.set_value(self.target_obj.obj_options['plot'])

    def on_plot_clicked(self, state):
        if self.target_obj:
            self.target_obj.obj_options['plot'] = True if state else False

    def change_level(self, level):
        """

        :param level:   application level: either 'b' or 'a'
        :type level:    str
        :return:
        """

        if level == 'a':
            self.ui.level.setChecked(True)
        else:
            self.ui.level.setChecked(False)
        self.on_level_changed(self.ui.level.isChecked())

    def on_level_changed(self, checked):
        # the level only shows or hides fields: it never writes the data of the tools
        if not checked:
            self.ui.level.setText('%s' % _('Beginner'))
            self.ui.level.setStyleSheet("""
                                        QToolButton
                                        {
                                            color: green;
                                        }
                                        """)
            self.ui.apply_param_to_all.hide()
            # Context Menu section
            self.ui.tools_table_mill_geo.removeContextMenu()
        else:
            self.ui.level.setText('%s' % _('Advanced'))
            self.ui.level.setStyleSheet("""
                                        QToolButton
                                        {
                                            color: red;
                                        }
                                        """)
            self.ui.apply_param_to_all.show()
            # Context Menu section
            self.ui.tools_table_mill_geo.setupContextMenu()

        self._update_level_visibility(checked)

        # update the changes in UI depending on the selected preprocessor in Preferences
        # after this moment all the changes in the Posprocessor combo will be handled by the activated signal of the
        # pp combobox
        self.on_pp_changed()

    def _update_level_visibility(self, advanced):
        """The fields that the level and the target show: the only place that decides it."""
        ui = self.ui
        geo = ui.target_radio.get_value() == 'geo'

        # Add Tool section: Geometry tools only
        ui.add_tool_frame.setVisible(bool(advanced and geo))

        # the fields of the Geometry tools: Advanced only
        geo_advanced = bool(advanced and geo)
        for widget in (ui.offset_type_lbl, ui.offset_type_combo, ui.offset_separator_line, ui.job_type_lbl,
                       ui.job_type_combo, ui.job_separator_line, ui.extracut_cb, ui.e_cut_entry):
            widget.setVisible(geo_advanced)
        custom_offset = ui.offset_type_combo.get_value() == 3   # _("Custom")
        ui.offset_label.setVisible(geo_advanced and custom_offset)
        ui.offset_entry.setVisible(geo_advanced and custom_offset)

        # the fields of both targets that Beginner hides
        for widget in (ui.endmove_xy_label, ui.endxy_entry, ui.exclusion_cb,
                       ui.opt_algorithm_label, ui.opt_algorithm_combo):
            widget.setVisible(bool(advanced))
        # the Exclusions frame follows its checkbox in Advanced; Beginner hides both
        if advanced:
            ui.ois_exclusion_exc.on_cb_change()
        else:
            ui.exclusion_frame.setVisible(False)
        # the search time is for the OR-Tools algorithms only
        ortools = bool(advanced) and ui.opt_algorithm_combo.get_value() in ('M', 'B')
        ui.opt_time_label.setVisible(ortools)
        ui.opt_time_entry.setVisible(ortools)
        self._update_cut_method_visibility()
        self._update_atc_visibility()

    def _update_atc_visibility(self):
        """The ATC Tool field is shown only when the ATC option of the application is on; the data is not changed."""
        if self.ui is None:
            return
        atc = app_option(self.app, 'cncjob_atc', False) is True    # the same check as the G-code
        self.ui.atc_tool_label.setVisible(atc)
        self.ui.atc_tool_entry.setVisible(atc)
        self._refresh_atc_display()

    def _refresh_atc_display(self):
        """Show the ATC numbers in the tools tables and in the heading of the one selected tool.

        Only the display changes: the '#' column keeps its sequential text, the selection is not touched and no
        tool data is written. The number of a row is read through the tool UID hidden in column 3, so a sorted
        or sparse table shows each tool's own number; the Excellon table shows the number of its milling bit
        and its totals rows are not tool rows. With ATC off the heading shows the displayed number of the '#'
        column; the tables are only cleared when the ATC display was showing before.
        """
        if self.ui is None:
            return
        atc = app_option(self.app, 'cncjob_atc', False) is True    # the same check as the G-code
        was_atc = self._atc_display_on
        self._atc_display_on = atc
        geo_table = self.ui.tools_table_mill_geo
        exc_table = self.ui.tools_table_mill_exc
        exc = self.ui.target_radio.get_value() == 'exc'
        table, totals = (exc_table, 2) if exc else (geo_table, 0)
        tables = ((geo_table, 'atc_tool_number', 0), (exc_table, 'atc_mill_tool_number', 2))
        rows = sorted({item.row() for item in table.selectedItems()})

        uids = numbers = None
        if atc:
            tools = self.target_obj.tools if self.target_obj else {}
            for tbl, atc_key, tbl_totals in tables:
                tbl_uids, tbl_numbers = [], []
                for row in range(max(tbl.rowCount() - tbl_totals, 0)):
                    uid_item = tbl.item(row, 3)
                    uid = number = None
                    if uid_item is not None:
                        try:
                            uid = int(uid_item.text())
                        except (TypeError, ValueError):
                            uid = None
                        record = tools.get(uid_item.text())
                        if record is None and uid is not None:
                            record = tools.get(uid)
                        if record is not None:
                            number = (record.get('data') or {}).get(atc_key)
                    tbl_uids.append(uid)
                    tbl_numbers.append(number)
                set_atc_column(tbl, True, tbl_numbers)
                if tbl is table:
                    uids, numbers = tbl_uids, tbl_numbers
        elif was_atc:
            for tbl, __, __ in tables:
                set_atc_column(tbl, False, [])

        label = self.ui.tool_data_label
        if len(rows) > 1:
            label.setText("<b>%s: <font color='#0000FF'>%s</font></b>" % (_('Parameters for'), _("Multiple Tools")))
            return
        if len(rows) != 1 or not 0 <= rows[0] < max(table.rowCount() - totals, 0):
            return
        row = rows[0]
        seq_item = table.item(row, 0)
        sequential = seq_item.text().strip() if seq_item is not None else ''
        if not sequential:
            return
        if atc:
            if uids[row] is None:
                return
            # showing the number of the tool loaded while ATC was off: the field was not written while hidden
            with QtCore.QSignalBlocker(self.ui.atc_tool_entry):
                self.ui.atc_tool_entry.set_value(numbers[row] or 0)
            heading = '%s %s' % (_("Tool"), atc_tool_label(sequential, numbers[row]))
        else:
            heading = '%s %s' % (_("Tool"), sequential)
        label.setText("<b>%s: <font color='#0000FF'>%s</font></b>" % (_('Parameters for'), heading))

    def _update_cut_method_visibility(self):
        """The Cut Method fields that the target, the level and the method show: the only place that decides it."""
        ui = self.ui
        exc = ui.target_radio.get_value() == 'exc'
        advanced = bool(ui.level.isChecked())
        method = ui.cut_method_combo.get_value()

        method_visible = bool(exc and advanced)
        overlap_visible = bool(method_visible and method == 'pocket')
        advance_visible = bool(method_visible and method == 'helical')
        # the laser preprocessors hide the Multi-Depth fields, as MillingUI.on_pp_changed() does
        laser = is_laser_preprocessor(ui.pp_geo_name_cb.get_value())
        # Excellon keeps its Multi-Depth checkbox; Geometry has the depth strategy combo instead
        exc_multidepth_visible = bool(advanced and not laser and exc and method in ('contour', 'pocket'))
        strategy = ui.depth_strategy_combo.get_value()
        geo_strategy_visible = bool(advanced and not laser and not exc)
        geo_depth_visible = bool(geo_strategy_visible and strategy in ('multi', 'ramp'))
        geo_advance_visible = bool(geo_strategy_visible and strategy == 'helical')
        ramp_angle_visible = bool(geo_strategy_visible and strategy == 'ramp')
        depthperpass_visible = bool(exc_multidepth_visible or geo_depth_visible)

        ui.cut_method_label.setVisible(method_visible)
        ui.cut_method_combo.setVisible(method_visible)
        ui.ovlabel.setVisible(overlap_visible)
        ui.overlap_entry.setVisible(overlap_visible)
        ui.advance_label.setVisible(advance_visible)
        ui.advance_entry.setVisible(advance_visible)
        ui.depth_strategy_label.setVisible(geo_strategy_visible)
        ui.depth_strategy_combo.setVisible(geo_strategy_visible)
        ui.mpass_cb.setVisible(exc_multidepth_visible)
        ui.maxdepth_label.setVisible(geo_depth_visible)
        ui.maxdepth_entry.setVisible(depthperpass_visible)
        # the Excellon checkbox drives the entry there; a Geometry strategy keeps it enabled on its own
        ui.maxdepth_entry.setEnabled(bool(ui.mpass_cb.isChecked()) if exc else geo_depth_visible)
        ui.geo_advance_label.setVisible(geo_advance_visible)
        ui.geo_advance_entry.setVisible(geo_advance_visible)
        ui.ramp_angle_label.setVisible(ramp_angle_visible)
        ui.ramp_angle_entry.setVisible(ramp_angle_visible)
        # the frame also holds the depth fields of a Geometry target: hide it only when it has nothing to show
        ui.cut_method_frame.setVisible(method_visible or exc_multidepth_visible or geo_strategy_visible)

    def _on_cut_method_changed(self):
        self._update_cut_method_visibility()

    def _on_depth_strategy_changed(self):
        self._update_cut_method_visibility()

    def on_exc_rebuild_ui(self):
        with _history_step(self, _("Reorder tools")):
            ToolMilling._exc_rebuild_ui(self)

    def _exc_rebuild_ui(self):
        if self.target_obj is None:
            return

        # read the table tools uid
        current_uid_list = []
        # we have (n+2) rows because there are 'n' tools, each a row, plus the last 2 rows for totals.
        for row in range(self.ui.tools_table_mill_exc.rowCount() - 2):
            uid = int(self.ui.tools_table_mill_exc.item(row, 3).text())
            current_uid_list.append(uid)

        new_tools = {}
        new_uid = 1

        for current_uid in current_uid_list:
            new_tools[new_uid] = deepcopy_keep_geometry(self.target_obj.tools[current_uid])
            new_uid += 1

        self.target_obj.tools = new_tools

        # the tools table changed therefore we need to rebuild it
        QtCore.QTimer.singleShot(20, self.build_ui)

    def on_geo_rebuild_ui(self):
        with _history_step(self, _("Reorder tools")):
            ToolMilling._geo_rebuild_ui(self)

    def _geo_rebuild_ui(self):
        if self.target_obj is None:
            return

        # read the table tools uid
        current_uid_list = []
        for row in range(self.ui.tools_table_mill_geo.rowCount()):
            uid = int(self.ui.tools_table_mill_geo.item(row, 3).text())
            current_uid_list.append(uid)

        new_tools = {}
        new_uid = 1

        try:
            for current_uid in current_uid_list:
                new_tools[new_uid] = deepcopy_keep_geometry(self.target_obj.tools[current_uid])
                new_uid += 1
        except Exception as err:
            self.app.log.exception("ToolMilling.on_geo_rebuild_ui() -> %s" % str(err))
            return

        self.target_obj.tools = new_tools

        # the tools table changed therefore we need to rebuild it
        QtCore.QTimer.singleShot(20, self.build_ui)

    def build_ui(self):
        self.ui_disconnect()

        # load the Milling object
        self.obj_name = self.ui.object_combo.currentText()

        # Get source object.
        try:
            self.target_obj = self.app.collection.get_by_name(self.obj_name)
        except Exception as err:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not retrieve object"), str(self.obj_name)))
            self.app.log.exception("ToolMilling.build_ui() getting the object --> %s" % str(err))
            self.ui_disconnect()
            self.ui_connect()
            return

        # build the UI
        try:
            if self.ui.target_radio.get_value() == 'geo':
                self.build_ui_mill()
            else:
                self.build_ui_exc()
        except Exception as err:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Could not build the Plugin UI"))
            self.app.log.exception("ToolMilling.build_ui() building the UI --> %s" % str(err))
            self.ui_connect()
            return

        # Build Exclusion Areas section
        self.ui_disconnect()
        e_len = len(self.app.exc_areas.exclusion_areas_storage)
        self.ui.exclusion_table.setRowCount(e_len)

        area_id = 0

        for area in range(e_len):
            area_id += 1

            area_dict = self.app.exc_areas.exclusion_areas_storage[area]

            # --------------------  ID  -------------------------------
            area_id_item = QtWidgets.QTableWidgetItem('%d' % int(area_id))
            area_id_item.setFlags(QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled)
            self.ui.exclusion_table.setItem(area, 0, area_id_item)  # Area id

            # --------------------  Object Type  ----------------------
            object_item = QtWidgets.QTableWidgetItem('%s' % area_dict["obj_type"])
            object_item.setFlags(QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled)
            self.ui.exclusion_table.setItem(area, 1, object_item)  # Origin Object

            # --------------------  Strategy  -------------------------
            strategy_item = FCComboBox2(policy=False)
            strategy_item.addItems([_("Around"), _("Over")])
            idx = 0 if area_dict["strategy"] == 'around' else 1
            # protection against having this translated or loading a project with translated values
            if idx == -1:
                strategy_item.setCurrentIndex(0)
            else:
                strategy_item.setCurrentIndex(idx)
            self.ui.exclusion_table.setCellWidget(area, 2, strategy_item)  # Strategy

            # --------------------  Over Z  ---------------------------
            overz_item = QtWidgets.QTableWidgetItem('%s' % area_dict["overz"])
            overz_item.setFlags(QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled)
            self.ui.exclusion_table.setItem(area, 3, overz_item)  # Over Z

        # make the Overz column editable
        for row in range(e_len):
            self.ui.exclusion_table.item(row, 3).setFlags(QtCore.Qt.ItemFlag.ItemIsSelectable |
                                                          QtCore.Qt.ItemFlag.ItemIsEditable |
                                                          QtCore.Qt.ItemFlag.ItemIsEnabled)

        self.ui.exclusion_table.resizeColumnsToContents()
        self.ui.exclusion_table.resizeRowsToContents()

        area_vheader = self.ui.exclusion_table.verticalHeader()
        area_vheader.hide()
        self.ui.exclusion_table.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        area_hheader = self.ui.exclusion_table.horizontalHeader()
        area_hheader.setMinimumSectionSize(10)
        area_hheader.setDefaultSectionSize(70)

        area_hheader.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Fixed)
        area_hheader.resizeSection(0, 20)
        area_hheader.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        area_hheader.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        area_hheader.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)

        # area_hheader.setStretchLastSection(True)
        self.ui.exclusion_table.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.ui.exclusion_table.setColumnWidth(0, 20)

        self.ui.exclusion_table.setMinimumHeight(self.ui.exclusion_table.getHeight())
        self.ui.exclusion_table.setMaximumHeight(self.ui.exclusion_table.getHeight())

        self.ui_connect()

        # set the text on tool_data_label after loading the object
        if self.ui.target_radio.get_value() == 'exc':
            tools_table = self.ui.tools_table_mill_exc
        else:
            tools_table = self.ui.tools_table_mill_geo
        sel_rows = set()
        sel_items = tools_table.selectedItems()
        for it in sel_items:
            sel_rows.add(it.row())
        if len(sel_rows) > 1:
            self.ui.tool_data_label.setText(
                "<b>%s: <font color='#0000FF'>%s</font></b>" % (_('Parameters for'), _("Multiple Tools"))
            )

    def build_ui_mill(self):
        self.units = self.app.app_units

        if self.target_obj:
            self.ui.param_frame.setDisabled(False)

            tools_dict = self.target_obj.tools

        else:
            tools_dict = {}

        row_idx = 0

        n = len(tools_dict)
        self.ui.tools_table_mill_geo.setRowCount(n)

        for tooluid_key, tooluid_value in tools_dict.items():

            # -------------------- ID ------------------------------------------ #
            tool_id = QtWidgets.QTableWidgetItem('%d' % int(row_idx + 1))
            tool_id.setFlags(QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled |
                             QtCore.Qt.ItemFlag.ItemIsDragEnabled)
            self.ui.tools_table_mill_geo.setItem(row_idx, 0, tool_id)  # Tool name/id

            # -------------------- DIAMETER ------------------------------------- #
            dia_item = QtWidgets.QTableWidgetItem('%.*f' % (self.decimals, float(tooluid_value['tooldia'])))
            # the table shows the diameter rounded: the exact value stays with the item, not only in the text
            dia_item.setData(QtCore.Qt.ItemDataRole.UserRole, float(tooluid_value['tooldia']))
            dia_item.setFlags(QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled |
                              QtCore.Qt.ItemFlag.ItemIsDragEnabled)
            self.ui.tools_table_mill_geo.setItem(row_idx, 1, dia_item)  # Diameter

            # -------------------- TOOL TYPE ------------------------------------- #
            # tool_type_item = FCComboBox(policy=False)
            # for item in ["C1", "C2", "C3", "C4", "B", "V", "L"]:
            #     tool_type_item.addItem(item)
            # idx = tool_type_item.findText(tooluid_value['data']['tools_mill_tool_type'])
            # # protection against having this translated or loading a project with translated values
            # if idx == -1:
            #     tool_type_item.setCurrentIndex(0)
            # else:
            #     tool_type_item.setCurrentIndex(idx)
            # self.ui.tools_table_mill_geo.setCellWidget(row_idx, 2, tool_type_item)

            # -------------------- TOOL UID   ------------------------------------- #
            tool_uid_item = QtWidgets.QTableWidgetItem(str(tooluid_key))
            # ## REMEMBER: THIS COLUMN IS HIDDEN IN OBJECTUI.PY ###
            self.ui.tools_table_mill_geo.setItem(row_idx, 3, tool_uid_item)  # Tool unique ID

            # -------------------- PLOT       ------------------------------------- #
            empty_plot_item = QtWidgets.QTableWidgetItem('')
            empty_plot_item.setFlags(~QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled)
            self.ui.tools_table_mill_geo.setItem(row_idx, 4, empty_plot_item)
            plot_item = FCTableCheckBox()
            if self.ui.plot_cb.isChecked():
                plot_item.setChecked(True)
            self.ui.tools_table_mill_geo.setCellWidget(row_idx, 4, plot_item)

            row_idx += 1

        # make the diameter column editable
        for row in range(row_idx):
            self.ui.tools_table_mill_geo.item(row, 1).setFlags(QtCore.Qt.ItemFlag.ItemIsSelectable |
                                                               QtCore.Qt.ItemFlag.ItemIsEditable |
                                                               QtCore.Qt.ItemFlag.ItemIsEnabled |
                                                               QtCore.Qt.ItemFlag.ItemIsDragEnabled)

        # sort the tool diameter column
        # self.ui.tools_table_mill_geo.sortItems(1)
        # all the tools are selected by default
        # self.ui.tools_table_mill_geo.selectColumn(0)

        self.ui.tools_table_mill_geo.resizeColumnsToContents()
        self.ui.tools_table_mill_geo.resizeRowsToContents()

        vertical_header = self.ui.tools_table_mill_geo.verticalHeader()
        # vertical_header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        vertical_header.hide()
        self.ui.tools_table_mill_geo.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        horizontal_header = self.ui.tools_table_mill_geo.horizontalHeader()
        horizontal_header.setMinimumSectionSize(10)
        horizontal_header.setDefaultSectionSize(70)
        horizontal_header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Fixed)
        horizontal_header.resizeSection(0, 20)
        horizontal_header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        # horizontal_header.setSectionResizeMode(2, QtWidgets.QHeaderView.Fixed)
        # horizontal_header.resizeSection(2, 40)
        horizontal_header.setSectionResizeMode(4, QtWidgets.QHeaderView.ResizeMode.Fixed)
        horizontal_header.resizeSection(4, checkbox_column_width())
        # horizontal_header.setStretchLastSection(True)
        self.ui.tools_table_mill_geo.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.ui.tools_table_mill_geo.setColumnWidth(0, 20)
        # self.ui.tools_table_mill_geo.setColumnWidth(2, 40)
        self.ui.tools_table_mill_geo.setColumnWidth(4, checkbox_column_width())

        # self.ui.tools_table_mill_geo.setSortingEnabled(True)

        self.ui.tools_table_mill_geo.setMinimumHeight(self.ui.tools_table_mill_geo.getHeight())
        self.ui.tools_table_mill_geo.setMaximumHeight(self.ui.tools_table_mill_geo.getHeight())

        self.ui.tools_table_mill_geo.setColumnHidden(4, False)

        self.ui.tools_table_mill_geo.selectAll()

        # set the text on tool_data_label after loading the object
        sel_rows = set()
        sel_items = self.ui.tools_table_mill_geo.selectedItems()
        for it in sel_items:
            sel_rows.add(it.row())
            it.setSelected(True)

        if len(sel_rows) > 1:
            self.ui.tool_data_label.setText(
                "<b>%s: <font color='#0000FF'>%s</font></b>" % (_('Parameters for'), _("Multiple Tools"))
            )
        self._refresh_atc_display()

    def build_ui_exc(self):
        # updated units
        self.units = self.app.app_units.upper()

        self.tot_drill_cnt = 0
        self.tot_slot_cnt = 0
        if self.target_obj:
            self.ui.param_frame.setDisabled(False)

            # the order combo only orders the rows of the table; the tools of the object are never changed
            tools = list(self.target_obj.tools)
            order = self.ui.order_combo.get_value()
            if order in (1, 2):     # 'fwd', 'rev'
                tools.sort(key=lambda uid: self.app.dec_format(float(self.target_obj.tools[uid]['tooldia'])),
                           reverse=(order == 2))
        else:
            tools = []

        n = len(tools)
        # we have (n+2) rows because there are 'n' tools, each a row, plus the last 2 rows for totals.
        self.ui.tools_table_mill_exc.setRowCount(n + 2)
        self.tool_row = 0

        for tool_no in tools:
            # drill_cnt = 0  # variable to store the nr of drills per tool
            # slot_cnt = 0  # variable to store the nr of slots per tool

            # Find no of drills for the current tool
            try:
                drill_cnt = len(self.target_obj.tools[tool_no]["drills"])
            except KeyError:
                drill_cnt = 0
            self.tot_drill_cnt += drill_cnt

            # Find no of slots for the current tool
            try:
                slot_cnt = len(self.target_obj.tools[tool_no]["slots"])
            except KeyError:
                slot_cnt = 0
            self.tot_slot_cnt += slot_cnt

            # Tool name/id
            exc_id_item = QtWidgets.QTableWidgetItem('%d' % int(tool_no))
            exc_id_item.setFlags(QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled |
                                 QtCore.Qt.ItemFlag.ItemIsDragEnabled)
            self.ui.tools_table_mill_exc.setItem(self.tool_row, 0, exc_id_item)

            # Tool Diameter
            dia_item = QtWidgets.QTableWidgetItem('%.*f' % (self.decimals, self.target_obj.tools[tool_no]['tooldia']))
            dia_item.setFlags(QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled |
                              QtCore.Qt.ItemFlag.ItemIsDragEnabled)
            self.ui.tools_table_mill_exc.setItem(self.tool_row, 1, dia_item)

            # Number of drills per tool
            drill_count_item = QtWidgets.QTableWidgetItem('%d' % drill_cnt)
            drill_count_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled | QtCore.Qt.ItemFlag.ItemIsDragEnabled)
            self.ui.tools_table_mill_exc.setItem(self.tool_row, 2, drill_count_item)

            # Tool unique ID
            tool_uid_item = QtWidgets.QTableWidgetItem(str(int(tool_no)))
            # ## REMEMBER: THIS COLUMN IS HIDDEN in UI
            self.ui.tools_table_mill_exc.setItem(self.tool_row, 3, tool_uid_item)

            # Number of slots per tool
            # if the slot number is zero is better to not clutter the GUI with zero's so, we print a space
            slot_count_str = '%d' % slot_cnt if slot_cnt > 0 else ''
            slot_count_item = QtWidgets.QTableWidgetItem(slot_count_str)
            slot_count_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled | QtCore.Qt.ItemFlag.ItemIsDragEnabled)
            self.ui.tools_table_mill_exc.setItem(self.tool_row, 4, slot_count_item)

            self.tool_row += 1

        # add a last row with the Total number of drills
        empty_1 = QtWidgets.QTableWidgetItem('')
        empty_1.setFlags(~QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled)
        empty_1_1 = QtWidgets.QTableWidgetItem('')
        empty_1_1.setFlags(~QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled)

        label_tot_drill_count = QtWidgets.QTableWidgetItem(_('Total Drills'))
        label_tot_drill_count.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)

        tot_drill_count = QtWidgets.QTableWidgetItem('%d' % self.tot_drill_cnt)
        tot_drill_count.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)

        self.ui.tools_table_mill_exc.setItem(self.tool_row, 0, empty_1)
        self.ui.tools_table_mill_exc.setItem(self.tool_row, 1, label_tot_drill_count)
        self.ui.tools_table_mill_exc.setItem(self.tool_row, 2, tot_drill_count)  # Total number of drills
        self.ui.tools_table_mill_exc.setItem(self.tool_row, 4, empty_1_1)

        font = QtGui.QFont()
        font.setBold(True)
        # font.setWeight(75)

        for k in [1, 2]:
            self.ui.tools_table_mill_exc.item(self.tool_row, k).setForeground(QtGui.QColor(127, 0, 255))
            self.ui.tools_table_mill_exc.item(self.tool_row, k).setFont(font)

        self.tool_row += 1

        # add a last row with the Total number of slots
        empty_2 = QtWidgets.QTableWidgetItem('')
        empty_2.setFlags(~QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled)
        empty_2_1 = QtWidgets.QTableWidgetItem('')
        empty_2_1.setFlags(~QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled)

        label_tot_slot_count = QtWidgets.QTableWidgetItem(_('Total Slots'))
        tot_slot_count = QtWidgets.QTableWidgetItem('%d' % self.tot_slot_cnt)
        label_tot_slot_count.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
        tot_slot_count.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)

        self.ui.tools_table_mill_exc.setItem(self.tool_row, 0, empty_2)
        self.ui.tools_table_mill_exc.setItem(self.tool_row, 1, label_tot_slot_count)
        self.ui.tools_table_mill_exc.setItem(self.tool_row, 2, empty_2_1)
        self.ui.tools_table_mill_exc.setItem(self.tool_row, 4, tot_slot_count)  # Total number of slots

        for kl in [1, 2, 4]:
            self.ui.tools_table_mill_exc.item(self.tool_row, kl).setFont(font)
            self.ui.tools_table_mill_exc.item(self.tool_row, kl).setForeground(QtGui.QColor(0, 70, 255))

        # make the diameter column editable
        for row in range(self.ui.tools_table_mill_exc.rowCount() - 2):
            self.ui.tools_table_mill_exc.item(row, 1).setFlags(
                QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled)

        self.ui.tools_table_mill_exc.resizeColumnsToContents()
        self.ui.tools_table_mill_exc.resizeRowsToContents()

        vertical_header = self.ui.tools_table_mill_exc.verticalHeader()
        vertical_header.hide()
        self.ui.tools_table_mill_exc.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        horizontal_header = self.ui.tools_table_mill_exc.horizontalHeader()
        self.ui.tools_table_mill_exc.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        horizontal_header.setMinimumSectionSize(10)
        horizontal_header.setDefaultSectionSize(70)

        horizontal_header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Fixed)
        horizontal_header.resizeSection(0, 20)
        horizontal_header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        horizontal_header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        horizontal_header.setSectionResizeMode(4, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)

        self.ui.tools_table_mill_exc.setSortingEnabled(False)

        self.ui.tools_table_mill_exc.setMinimumHeight(self.ui.tools_table_mill_exc.getHeight())
        self.ui.tools_table_mill_exc.setMaximumHeight(self.ui.tools_table_mill_exc.getHeight())

        # all the tools are selected by default
        self.ui.tools_table_mill_exc.selectAll()
        self._refresh_atc_display()

    def on_target_changed(self, val):
        # handle the Plot checkbox
        self.plot_cb_handler()

        obj_type = 1 if val == 'exc' else 2
        self.ui.object_combo.setRootModelIndex(self.app.collection.index(obj_type, 0, QtCore.QModelIndex()))
        self.ui.object_combo.setCurrentIndex(0)
        self.ui.object_combo.obj_type = {
            "exc": "Excellon", "geo": "Geometry"
        }[val]

        if val == 'exc':
            self.ui.tools_table_mill_exc.show()
            self.ui.order_label.show()
            self.ui.order_combo.show()

            self.ui.tools_table_mill_geo.hide()

            self.ui.mill_type_label.show()
            self.ui.milling_type_radio.show()
            self.ui.mill_dia_label.show()
            self.ui.mill_dia_entry.show()

            self.ui.extracut_cb.hide()
            self.ui.e_cut_entry.hide()

            self.ui.job_type_lbl.hide()
            self.ui.job_type_combo.hide()
            # 'iso' - will hide the Polish UI elements; showing a value is not editing the tools
            self.ui_disconnect()
            try:
                self.ui.job_type_combo.set_value(0)
            finally:
                self.ui_connect()

            self.ui.offset_separator_line.hide()
            self.ui.tool_shape_label.hide()
            self.ui.tool_shape_combo.hide()

            self.ui.add_tool_frame.hide()
        else:
            self.ui.tools_table_mill_exc.hide()
            self.ui.order_label.hide()
            self.ui.order_combo.hide()

            self.ui.tools_table_mill_geo.show()

            self.ui.mill_type_label.hide()
            self.ui.milling_type_radio.hide()
            self.ui.mill_dia_label.hide()
            self.ui.mill_dia_entry.hide()

            self.ui.frxylabel.show()
            self.ui.xyfeedrate_entry.show()
            self.ui.extracut_cb.show()
            self.ui.e_cut_entry.show()

            self.ui.job_type_lbl.show()
            self.ui.job_type_combo.show()
            # self.ui.job_type_combo.set_value(self.app.options["tools_mill_job_val"])

            self.ui.offset_separator_line.show()
            self.ui.tool_shape_label.show()
            self.ui.tool_shape_combo.show()

            self.ui.add_tool_frame.show()

        # set the object as active so the Properties is populated by whatever object is selected
        self.obj_name = self.ui.object_combo.currentText()
        if self.obj_name and self.obj_name != '':
            self.app.collection.set_all_inactive()
            self.app.collection.set_active(self.obj_name)
        # self.build_ui()

        # new object that is now selected
        obj = self.app.collection.get_by_name(self.obj_name)
        if obj is not None and obj.tools:
            last_key = list(obj.tools.keys())[-1]
            self.to_form(storage=self._form_tool_data(obj, last_key))
            if obj.kind == 'geometry':
                self.general_fields_to_form(obj)

        self.on_level_changed(self.ui.level.isChecked())
        self._sync_toolchange_with_tool_count(getattr(obj, 'tools', None))
        self._refresh_atc_display()

    def on_object_changed(self):
        # print(self.app.ui.notebook.currentWidget().objectName() != 'plugin_tab')
        if not self.app.ui.notebook.tabText(2) != _("Milling Tool"):
            return

        # handle the Plot checkbox
        self.plot_cb_handler()
        
        # load the Milling object
        self.obj_name = self.ui.object_combo.currentText()

        # Get source object.
        try:
            self.target_obj = self.app.collection.get_by_name(self.obj_name)
        except Exception:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not retrieve object"), str(self.obj_name)))
            return

        self.set_photocarve_ui()
        if self.target_obj is None:
            self.ui.param_frame.setDisabled(True)
            self.ui.plot_cb.setDisabled(True)
            self.ui.generate_cnc_button.setDisabled(True)
            self.ui_disconnect()
            self.ui.tools_table_mill_geo.setRowCount(0)
            self.ui.tools_table_mill_exc.setRowCount(0)
            self.ui_connect()
        else:
            self.ui.param_frame.setDisabled(False)
            self.ui.plot_cb.setDisabled(False)

            # set the object as active so the Properties is populated by whatever object is selected
            if self.obj_name and self.obj_name != '':
                self.app.collection.set_all_inactive()
                self.app.collection.set_active(self.obj_name)
            self.build_ui()

            if self.target_obj.tools:
                self.ui.param_frame.setDisabled(False)
                self.ui.generate_cnc_button.setDisabled(False)
                last_key = list(self.target_obj.tools.keys())[-1]
                self.to_form(storage=self._form_tool_data(self.target_obj, last_key))
                if self.ui.target_radio.get_value() == 'geo':
                    self.general_fields_to_form(self.target_obj)
            else:
                self.ui.param_frame.setDisabled(True)
                self.ui.generate_cnc_button.setDisabled(True)

        self._sync_toolchange_with_tool_count()
        self.set_photocarve_ui()
        self._refresh_atc_display()

    GENERAL_FIELDS = ('tools_mill_toolchange', 'tools_mill_toolchangez', 'tools_mill_toolchangexy',
                      'tools_mill_endxy', 'tools_mill_endz', 'tools_mill_ppname_g', 'tools_mill_area_exclusion',
                      'tools_mill_area_shape', 'tools_mill_area_strategy', 'tools_mill_area_overz')

    def general_fields_to_form(self, obj):
        """Load job-wide settings from the first tool, including legacy setting names."""
        data = self._form_tool_data(obj, next(iter(obj.tools)))
        self.to_form(storage={key: data[key] for key in self.GENERAL_FIELDS if key in data})

    def _sync_toolchange_with_tool_count(self, tools=None):
        """Enable the Toolchange checkbox when the target has more than one tool."""
        if 'tools_mill_toolchange' in self.locked_form_keys:
            return
        tools = getattr(self.target_obj, 'tools', None) if tools is None else tools
        if not tools or len(tools) < 2:
            return
        # more than one tool means the job has toolchanges; showing a value is not editing the tools, as in to_form()
        self.ui_disconnect()
        try:
            self.ui.toolchange_cb.set_value(True)
        finally:
            self.ui_connect()

    def fill_pp_combo(self, allowed=None):
        """
        Fill the Geometry preprocessor combo; no signals. 'allowed' None gives all of them; else only these names
        (a Photo Carve geometry can use only its certified preprocessors). Returns the names in the combo.
        """
        combo = self.ui.pp_geo_name_cb
        # the 'Paste' preprocessors are only for the Solder Paste plugin (as in the Preferences list)
        names = [name for name in self.app.preprocessors if 'paste' not in name.lower()]
        if allowed is not None:
            names = [name for name in names if name in allowed]
        with QtCore.QSignalBlocker(combo):
            combo.clear()
            for it, name in enumerate(names):
                combo.addItem(name)
                # ToolTips: useful when the names are too long
                combo.setItemData(it, name, QtCore.Qt.ItemDataRole.ToolTipRole)
        self.ui._pp_filter = None if allowed is None else frozenset(allowed)
        return names

    def _photocarve_pp_filter(self):
        """The certified preprocessors of the target, or None (all) for a target without the Photo Carve mark."""
        mark = self.target_obj.obj_options.get('photocarve') if self.target_obj is not None else None
        if not mark:
            return None
        from appPlugins.ToolPhotoCarve.PhotoCarveGcode import LASER_POSTS, MILL_POSTS
        return frozenset(LASER_POSTS if mark.get('z_is_power') else MILL_POSTS)

    def update_pp_choices(self):
        """
        A change of the target type changes the preprocessors that it can use: fill the combo again and select a
        suitable one. Order of choice: the preprocessor of the target's tools, the one shown before, the app option.
        """
        allowed = self._photocarve_pp_filter()
        if getattr(self.ui, '_pp_filter', None) == allowed:
            return
        combo = self.ui.pp_geo_name_cb
        shown = combo.get_value()
        names = self.fill_pp_combo(allowed)
        if not names:
            return
        tools = getattr(self.target_obj, 'tools', None) or {}
        own = [tool.get('data', {}).get('tools_mill_ppname_g') for tool in tools.values()] if allowed else []
        candidates = own + [shown, self.app.options.get('tools_mill_ppname_g')]
        choice = next((name for name in candidates if name in names), sorted(names)[0])
        if choice == shown:
            with QtCore.QSignalBlocker(combo):
                combo.set_value(choice)
        else:
            # a new value: the signal stores it and updates the fields of the preprocessor (laser or not)
            combo.set_value(choice)

    def set_photocarve_ui(self):
        """Certified geometry owns its cutter and depth paths, not the Milling form."""
        marked = bool(self.target_obj and self.target_obj.obj_options.get('photocarve'))
        if not marked and not getattr(self.ui, '_photocarve_locked', False) and \
                getattr(self.ui, '_pp_filter', None) is None:
            return
        self.ui._photocarve_locked = marked
        self.update_pp_choices()
        for name in ('offset_type_combo', 'offset_entry', 'mpass_cb', 'maxdepth_entry',
                     'depth_strategy_combo', 'geo_advance_entry', 'ramp_angle_entry',
                     'extracut_cb', 'e_cut_entry', 'cutz_entry', 'startz_entry', 'exclusion_cb',
                     'area_shape_radio', 'strategy_radio', 'over_z_entry', 'add_area_button',
                     'job_type_combo', 'polish_margin_entry', 'polish_over_entry', 'polish_method_combo',
                     'tool_shape_combo', 'tipdia_entry', 'tipangle_entry', 'addtool_entry',
                     'search_and_add_btn', 'deltool_btn', 'addtool_from_db_btn', 'apply_param_to_all'):
            widget = getattr(self.ui, name, None)
            if widget is not None:
                widget.setDisabled(marked)
        table = self.ui.tools_table_mill_geo
        table.setDragEnabled(not marked)
        table.setAcceptDrops(not marked)
        with QtCore.QSignalBlocker(table):
            for row in range(table.rowCount()):
                item = table.item(row, 1)
                if item is not None:
                    flags = item.flags()
                    item.setFlags(flags & ~QtCore.Qt.ItemFlag.ItemIsEditable if marked else
                                  flags | QtCore.Qt.ItemFlag.ItemIsEditable)
        if marked:
            table.removeContextMenu()
        elif self.ui.level.isChecked():
            self.set_context_menu()
        if not hasattr(self.ui, 'photocarve_label'):
            self.ui.photocarve_label = FCLabel(
                _("Photo Carve geometry: the cutters and the paths come from the Photo Carve plugin. To change "
                  "them, click Generate Geometry there again."))
            self.ui.photocarve_label.setWordWrap(True)
            self.ui.layout.addWidget(self.ui.photocarve_label)
        self.ui.photocarve_label.setVisible(marked)

    def on_object_selection_changed(self, current, previous):
        found_idx = None
        for tab_idx in range(self.app.ui.notebook.count()):
            if self.app.ui.notebook.tabText(tab_idx) == self.ui.pluginName:
                found_idx = True
                break

        if found_idx:
            try:
                sel_obj = self.app.collection.get_active()
                if sel_obj is None:
                    return
                name = sel_obj.obj_options['name']
                kind = sel_obj.kind
                if kind == 'excellon':
                    self.ui.target_radio.set_value('exc')
                    self.ui.object_combo.set_value(name)

                if kind == 'geometry':
                    self.ui.target_radio.set_value('geo')
                    self.ui.object_combo.set_value(name)
            except Exception:
                pass

    def on_job_changed(self, idx):
        if self.ui.target_radio.get_value() == 'geo':
            if idx == 3:    # 'Polish'
                self.ui.polish_margin_lbl.show()
                self.ui.polish_margin_entry.show()
                self.ui.polish_over_lbl.show()
                self.ui.polish_over_entry.show()
                self.ui.polish_method_lbl.show()
                self.ui.polish_method_combo.show()

                self.ui.cutzlabel.setText('%s:' % _("Pressure"))
                self.ui.cutzlabel.setToolTip(
                    _("Negative value. The higher the absolute value\n"
                      "the stronger the pressure of the brush on the material.")
                )
            else:
                self.ui.polish_margin_lbl.hide()
                self.ui.polish_margin_entry.hide()
                self.ui.polish_over_lbl.hide()
                self.ui.polish_over_entry.hide()
                self.ui.polish_method_lbl.hide()
                self.ui.polish_method_combo.hide()

                self.ui.cutzlabel.setText('%s:' % _('Cut Z'))
                self.ui.cutzlabel.setToolTip(
                    _("Drill depth (negative)\n"
                      "below the copper surface.")
                )

    def on_offset_type_changed(self, idx):
        if idx == 3:    # 'Custom'
            self.ui.offset_label.show()
            self.ui.offset_entry.show()
        else:
            self.ui.offset_label.hide()
            self.ui.offset_entry.hide()

    def ui_connect(self):
        # connecting twice would call each slot twice: start from a disconnected form
        self.ui_disconnect()

        # When object selection on canvas change
        # self.app.collection.view.selectionModel().selectionChanged.connect(self.on_object_selection_changed)
        try:
            self.app.proj_selection_changed.disconnect(self.on_object_selection_changed)
        except (TypeError, RuntimeError, AttributeError):
            pass
        self.app.proj_selection_changed.connect(self.on_object_selection_changed)

        # Area Exception - exclusion shape added signal
        try:
            self.app.exc_areas.e_shape_modified.disconnect(self.update_exclusion_table)
        except (TypeError, RuntimeError, AttributeError):
            pass
        self.app.exc_areas.e_shape_modified.connect(self.update_exclusion_table)

        # connect Tool Table Widgets
        for row in range(self.ui.tools_table_mill_geo.rowCount()):
            self.ui.tools_table_mill_geo.cellWidget(row, 4).clicked.connect(self.on_plot_cb_click_table)

        # # Geo Tool Table - rows selected
        self.ui.tools_table_mill_geo.clicked.connect(self.on_row_selection_change)
        self.ui.tools_table_mill_geo.itemChanged.connect(self.on_tool_edit)
        self.ui.tools_table_mill_geo.horizontalHeader().sectionClicked.connect(self.on_toggle_all_rows)

        # Excellon Tool Table - rows selected
        self.ui.tools_table_mill_exc.clicked.connect(self.on_row_selection_change)
        self.ui.tools_table_mill_exc.horizontalHeader().sectionClicked.connect(self.on_toggle_all_rows)

        self.ui.tool_shape_combo.currentIndexChanged.connect(self.on_tt_change)

        # the Cut Method combo shows the fields of the chosen method; it is connected before form_to_storage()
        self.ui.cut_method_combo.currentIndexChanged.connect(self._on_cut_method_changed)
        # the Geometry depth strategy combo shows its own fields, likewise before form_to_storage()
        self.ui.depth_strategy_combo.currentIndexChanged.connect(self._on_depth_strategy_changed)

        # V tool shape params changed
        self.ui.tipdia_entry.valueChanged.connect(self.on_vtip_changed)
        self.ui.tipangle_entry.valueChanged.connect(self.on_vtip_changed)

        # Tool Parameters
        for opt in self.form_fields:
            current_widget: QtWidgets.QWidget = self.form_fields[opt]
            if isinstance(current_widget, FCCheckBox):
                current_widget.stateChanged.connect(self.form_to_storage)   # noqa
            if isinstance(current_widget, RadioSet):
                current_widget.activated_custom.connect(self.form_to_storage)
            elif isinstance(current_widget, FCDoubleSpinner) or isinstance(current_widget, FCSpinner):
                current_widget.returnPressed.connect(self.form_to_storage)
            elif isinstance(current_widget, FCComboBox):
                current_widget.currentIndexChanged.connect(self.form_to_storage)    # noqa
            elif isinstance(current_widget, FCComboBox2):
                current_widget.currentIndexChanged.connect(self.form_to_storage)    # noqa

        # General Parameters
        for opt in self.general_form_fields:
            current_widget = self.general_form_fields[opt]
            if isinstance(current_widget, FCCheckBox):
                current_widget.stateChanged.connect(self.form_to_storage)   # noqa
            if isinstance(current_widget, RadioSet):
                current_widget.activated_custom.connect(self.form_to_storage)
            elif isinstance(current_widget, FCDoubleSpinner) or isinstance(current_widget, FCSpinner):
                current_widget.returnPressed.connect(self.form_to_storage)
            elif isinstance(current_widget, FCComboBox):
                current_widget.currentIndexChanged.connect(self.form_to_storage)    # noqa
            elif isinstance(current_widget, FCComboBox2):
                current_widget.currentIndexChanged.connect(self.form_to_storage)    # noqa
            elif isinstance(current_widget, NumericalEvalTupleEntry):
                current_widget.editingFinished.connect(self.form_to_storage)

        self.ui.order_combo.currentIndexChanged.connect(self.on_order_changed)

        # Exclusion Table widgets connect
        for row in range(self.ui.exclusion_table.rowCount()):
            self.ui.exclusion_table.cellWidget(row, 2).currentIndexChanged.connect(self.on_exclusion_table_strategy)

        self.ui.exclusion_table.itemChanged.connect(self.on_exclusion_table_overz)

    def ui_disconnect(self):
        try:
            self.app.proj_selection_changed.disconnect(self.on_object_selection_changed)
        except (TypeError, RuntimeError, AttributeError):
            pass

        try:
            self.app.exc_areas.e_shape_modified.disconnect(self.update_exclusion_table)
        except (TypeError, RuntimeError, AttributeError):
            pass

        # Excellon Tool Table - rows selected
        try:
            self.ui.tools_table_mill_exc.clicked.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.tools_table_mill_exc.horizontalHeader().sectionClicked.disconnect()
        except (TypeError, AttributeError):
            pass

        # Geo Tool Table
        try:
            self.ui.tools_table_mill_geo.clicked.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.tools_table_mill_geo.itemChanged.disconnect()
        except (TypeError, AttributeError):
            pass
        try:
            self.ui.tools_table_mill_geo.horizontalHeader().sectionClicked.disconnect()
        except (TypeError, AttributeError):
            pass

        # Geometry Tool table widgets
        for row in range(self.ui.tools_table_mill_geo.rowCount()):
            try:
                self.ui.tools_table_mill_geo.cellWidget(row, 4).clicked.disconnect()
            except (TypeError, AttributeError):
                pass

        for tip_entry in (self.ui.tipdia_entry, self.ui.tipangle_entry):
            try:
                tip_entry.valueChanged.disconnect(self.on_vtip_changed)
            except (TypeError, ValueError, RuntimeError):
                pass

        # Tool Parameters
        for opt in getattr(self, 'form_fields', {}):
            current_widget = self.form_fields[opt]
            if isinstance(current_widget, FCCheckBox):
                try:
                    current_widget.stateChanged.disconnect(self.form_to_storage)    # noqa
                except (TypeError, ValueError, RuntimeError):
                    pass
            if isinstance(current_widget, RadioSet):
                try:
                    current_widget.activated_custom.disconnect(self.form_to_storage)
                except (TypeError, ValueError, RuntimeError):
                    pass
            elif isinstance(current_widget, FCDoubleSpinner) or isinstance(current_widget, FCSpinner):
                try:
                    current_widget.returnPressed.disconnect(self.form_to_storage)
                except (TypeError, ValueError, RuntimeError):
                    pass
            elif isinstance(current_widget, FCComboBox):
                try:
                    current_widget.currentIndexChanged.disconnect(self.form_to_storage)     # noqa
                except (TypeError, ValueError, RuntimeError):
                    pass
            elif isinstance(current_widget, FCComboBox2):
                try:
                    current_widget.currentIndexChanged.disconnect(self.form_to_storage)     # noqa
                except (TypeError, ValueError, RuntimeError):
                    pass

        try:
            self.ui.tool_shape_combo.currentIndexChanged.disconnect(self.on_tt_change)
        except (TypeError, ValueError, RuntimeError):
            pass
        try:
            self.ui.cut_method_combo.currentIndexChanged.disconnect(self._on_cut_method_changed)
        except (TypeError, ValueError, RuntimeError):
            pass
        try:
            self.ui.depth_strategy_combo.currentIndexChanged.disconnect(self._on_depth_strategy_changed)
        except (TypeError, ValueError, RuntimeError):
            pass

        # General Parameters
        for opt in getattr(self, 'general_form_fields', {}):
            current_widget = self.general_form_fields[opt]
            if isinstance(current_widget, FCCheckBox):
                try:
                    current_widget.stateChanged.disconnect(self.form_to_storage)    # noqa
                except (TypeError, ValueError, RuntimeError):
                    pass
            if isinstance(current_widget, RadioSet):    # noqa
                try:
                    current_widget.activated_custom.disconnect(self.form_to_storage)
                except (TypeError, ValueError, RuntimeError):
                    pass
            elif isinstance(current_widget, FCDoubleSpinner) or isinstance(current_widget, FCSpinner):
                try:
                    current_widget.returnPressed.disconnect(self.form_to_storage)
                except (TypeError, ValueError, RuntimeError):
                    pass
            elif isinstance(current_widget, FCComboBox):
                try:
                    current_widget.currentIndexChanged.disconnect(self.form_to_storage)    # noqa
                except (TypeError, ValueError, RuntimeError):
                    pass
            elif isinstance(current_widget, FCComboBox2):
                try:
                    current_widget.currentIndexChanged.disconnect(self.form_to_storage)    # noqa
                except (TypeError, ValueError, RuntimeError):
                    pass
            elif isinstance(current_widget, NumericalEvalTupleEntry):
                try:
                    current_widget.editingFinished.disconnect(self.form_to_storage)
                except (TypeError, ValueError, RuntimeError):
                    pass

        try:
            self.ui.order_combo.currentIndexChanged.disconnect()
        except (TypeError, ValueError):
            pass

        # Exclusion Table widgets disconnect
        for row in range(self.ui.exclusion_table.rowCount()):
            try:
                self.ui.exclusion_table.cellWidget(row, 2).currentIndexChanged.disconnect()
            except (TypeError, AttributeError):
                pass

        try:
            self.ui.exclusion_table.itemChanged.disconnect()
        except (TypeError, AttributeError):
            pass

    def on_toggle_all_rows(self):
        """
        will toggle the selection of all rows in Tools table

        :return:
        """

        self.ui_disconnect()

        if self.ui.target_radio.get_value() == 'exc':
            plugin_table = self.ui.tools_table_mill_exc
        else:
            plugin_table = self.ui.tools_table_mill_geo

        # #########################################################################################################
        # Tool Table
        # #########################################################################################################
        sel_model = plugin_table.selectionModel()
        sel_rows_index_list = sel_model.selectedRows()
        sel_rows = [r.row() for r in sel_rows_index_list]

        if len(sel_rows) == plugin_table.rowCount():
            plugin_table.clearSelection()
            self.ui.tool_data_label.setText(
                "<b>%s: <font color='#0000FF'>%s</font></b>" % (_('Parameters for'), _("No Tool Selected"))
            )
        else:
            plugin_table.selectAll()
            if plugin_table.rowCount() == 1:
                # update the QLabel that shows for which Tool we have the parameters in the UI form
                tooluid = int(plugin_table.item(0, 3).text())
                self.ui.tool_data_label.setText(
                    "<b>%s: <font color='#0000FF'>%s %d</font></b>" % (_('Parameters for'), _("Tool"), tooluid)
                )
            else:
                self.ui.tool_data_label.setText(
                    "<b>%s: <font color='#0000FF'>%s</font></b>" % (_('Parameters for'), _("Multiple Tools"))
                )

        sel_rows_index_list = sel_model.selectedRows()
        sel_rows = [r.row() for r in sel_rows_index_list]
        if sel_rows and len(sel_rows) > 0:
            self.ui.param_frame.setDisabled(False)
            self.ui.generate_cnc_button.setDisabled(False)
        else:
            self.ui.param_frame.setDisabled(True)
            self.ui.generate_cnc_button.setDisabled(True)

        self._update_atc_visibility()
        self.ui_connect()

    def on_row_selection_change(self):
        if self.ui.target_radio.get_value() == 'exc':
            plugin_table = self.ui.tools_table_mill_exc
        else:
            plugin_table = self.ui.tools_table_mill_geo

        self.update_ui()

        sel_model = plugin_table.selectionModel()
        sel_rows_index_list = sel_model.selectedRows()
        sel_rows = [r.row() for r in sel_rows_index_list]

        if sel_rows and len(sel_rows) > 0:
            self.ui.param_frame.setDisabled(False)
            self.ui.generate_cnc_button.setDisabled(False)
        else:
            self.ui.param_frame.setDisabled(True)
            self.ui.generate_cnc_button.setDisabled(True)

    def update_ui(self):
        self.ui_disconnect()
        try:
            self._update_ui()
        finally:
            self.ui_connect()

    def _update_ui(self):
        # load the Milling object
        self.obj_name = self.ui.object_combo.currentText()
        # Get source object.
        try:
            self.target_obj = self.app.collection.get_by_name(self.obj_name)
        except Exception:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not retrieve object"), str(self.obj_name)))
            return

        if self.ui.target_radio.get_value() == 'exc':
            plugin_table = self.ui.tools_table_mill_exc
        else:
            plugin_table = self.ui.tools_table_mill_geo

        sel_model = plugin_table.selectionModel()
        sel_rows_index_list = sel_model.selectedRows()
        sel_rows = [r.row() for r in sel_rows_index_list]

        if not sel_rows or len(sel_rows) == 0:
            self.ui.generate_cnc_button.setDisabled(True)
            self.ui.tool_data_label.setText(
                "<b>%s: <font color='#0000FF'>%s</font></b>" % (_('Parameters for'), _("No Tool Selected"))
            )
            return
        else:
            self.ui.generate_cnc_button.setDisabled(False)
            self.ui.param_frame.setDisabled(False)

        if len(sel_rows) == 1:
            # update the QLabel that shows for which Tool we have the parameters in the UI form
            tooluid = int(plugin_table.item(list(sel_rows)[0], 3).text())
            self.ui.tool_data_label.setText(
                "<b>%s: <font color='#0000FF'>%s %d</font></b>" % (_('Parameters for'), _("Tool"), tooluid)
            )
        else:
            self.ui.tool_data_label.setText(
                "<b>%s: <font color='#0000FF'>%s</font></b>" % (_('Parameters for'), _("Multiple Tools"))
            )
            # update UI only if only one row is selected otherwise having multiple rows selected will deform information
            # for the rows other that the current one (first selected)
            return

        for c_row in sel_rows:
            # populate the form with the data from the tool associated with the row parameter
            try:
                item = plugin_table.item(c_row, 3)
                if item is None:
                    return
                tooluid = int(item.text())
                self.storage_to_form(self._form_tool_data(self.target_obj, tooluid))
            except Exception as e:
                self.app.log.error("Tool missing. Add a tool in the Tool Table. %s" % str(e))
                return

        # the V-Shape fields follow the shape of the tool that the form shows now; showing a tool never changes
        # its data (the Cut Z is only calculated when the user edits the V-tip fields or the shape)
        if self.ui.target_radio.get_value() == 'geo':
            self._show_v_shape_fields(self.ui.tool_shape_combo.currentText())
        self._update_cut_method_visibility()
        self._update_atc_visibility()

    def to_form(self, storage=None):
        if storage is None:
            # load the Milling object
            self.obj_name = self.ui.object_combo.currentText()
            # Get source object.
            try:
                self.target_obj = self.app.collection.get_by_name(self.obj_name)
            except Exception:
                self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not retrieve object"), str(self.obj_name)))
                return
            storage = self.app.options if self.target_obj is None else self.target_obj.obj_options

        # calculate self.currnet_row for the cellWidgets in the Tools Table
        if self.ui.target_radio.get_value() == 'geo':
            t_table = self.ui.tools_table_mill_geo
        else:
            t_table = self.ui.tools_table_mill_exc
        self.current_row = t_table.currentRow()

        # Showing values is not editing: with the signals connected each changed combo box or check box would run
        # form_to_storage() and write the shown value into the tools of the target (of the previous target when the
        # target is not set yet, as in on_target_changed()), changing the saved data of the tools.
        self.ui_disconnect()
        try:
            self._set_form_fields(storage)
            # what the changed combo boxes did through their signals: the fields that depend on the tool shape and on
            # the preprocessor (Preferences are not applied: the form shows the saved values)
            try:
                if 'tools_mill_tool_shape' in storage and self.ui.target_radio.get_value() == 'geo':
                    self._show_v_shape_fields(self.ui.tool_shape_combo.currentText())
                self._update_level_visibility(self.ui.level.isChecked())
                self.on_pp_changed()      # last: a laser preprocessor hides the fields that the level just showed
            except Exception as err:
                self.app.log.exception("ToolMilling.to_form() updating the dependent fields --> %s" % str(err))
        finally:
            self.ui_connect()

    def _set_form_fields(self, storage):
        for k in list(self.form_fields.keys()) + list(self.general_form_fields.keys()):
            for option in storage:
                if option.startswith('tools_mill_'):
                    if k == option:
                        try:
                            if k in self.form_fields:
                                self.form_fields[k].set_value(storage[option])
                            else:
                                self.general_form_fields[k].set_value(storage[option])
                        except Exception:
                            # it may fail for form fields found in the tools tables if there are no rows
                            pass
                elif option.startswith('geometry_'):
                    if k == option.replace('geometry_', ''):
                        try:
                            if k in self.form_fields:
                                self.form_fields[k].set_value(storage[option])
                            else:
                                self.general_form_fields[k].set_value(storage[option])
                        except Exception:
                            # it may fail for form fields found in the tools tables if there are no rows
                            pass
        # an old Geometry storage without a strategy shows it from the legacy Multi-Depth checkbox
        if 'tools_mill_depth_strategy' in self.form_fields and 'tools_mill_depth_strategy' not in storage \
                and 'tools_mill_multidepth' in storage:
            self.form_fields['tools_mill_depth_strategy'].set_value(
                'multi' if storage['tools_mill_multidepth'] else 'single')
        # the ATC number has no 'tools_mill_' prefix, so the loop above never shows it: a tool without one is
        # automatic (0), not the number of the tool or target shown before. An Excellon target shows only the
        # number of its milling bit. While ATC is off the hidden field is not written at all: enabling it later
        # shows the current tool through _refresh_atc_display(). A storage with only the job-wide fields
        # (general_fields_to_form) is not a tool and must not hide the number of the tool that was just shown.
        # Showing it is not editing: its signals stay blocked while it is set.
        if set(storage) > set(self.GENERAL_FIELDS) and app_option(self.app, 'cncjob_atc', False) is True:
            with QtCore.QSignalBlocker(self.ui.atc_tool_entry):
                self.ui.atc_tool_entry.set_value(storage.get(self._atc_key()) or 0)
        show_locked_fields(self)

    def storage_to_form(self, dict_storage):
        """
        Will update the GUI with data from the "storage" in this case the dict "self.tools"

        :param dict_storage:    A dictionary holding the data relevant for generating Gcode
        :type dict_storage:     dict
        :return:                None
        :rtype:
        """

        # we get the current row in the (geo) tools table for the form fields found in the table
        if self.ui.target_radio.get_value() == 'geo':
            t_table = self.ui.tools_table_mill_geo
        else:
            t_table = self.ui.tools_table_mill_exc
        self.current_row = t_table.currentRow()

        for storage_key in dict_storage:
            if storage_key in self.form_fields and storage_key not in self.GENERAL_FIELDS \
                    and storage_key != 'atc_tool_number':

                try:
                    self.form_fields[storage_key].set_value(dict_storage[storage_key])
                except Exception as e:
                    self.app.log.error(
                        "ToolMilling.storage_to_form() for key: %s with value: %s--> %s" %
                        (str(storage_key), str(dict_storage[storage_key]), str(e))
                    )
        # a Geometry tool without a strategy shows it from the legacy Multi-Depth checkbox, not the previous tool's
        if self.ui.target_radio.get_value() == 'geo' and 'tools_mill_depth_strategy' in self.form_fields \
                and 'tools_mill_depth_strategy' not in dict_storage and 'tools_mill_multidepth' in dict_storage:
            try:
                self.form_fields['tools_mill_depth_strategy'].set_value(
                    'multi' if dict_storage['tools_mill_multidepth'] else 'single')
            except Exception as e:
                self.app.log.error(
                    "ToolMilling.storage_to_form() for key: tools_mill_depth_strategy --> %s" % str(e))
        # the strategy (or a legacy checkbox) decides which depth fields the shown tool has
        self._update_cut_method_visibility()
        # a tool without an ATC number is automatic (0): the field must not keep the number of the previous tool.
        # An Excellon target shows the number of its milling bit; the number of the drill belongs to Drilling.
        # While ATC is off the hidden field is not written at all: enabling it later shows the current tool
        # through _refresh_atc_display(). Showing it is not editing: its signals stay blocked while it is set.
        if app_option(self.app, 'cncjob_atc', False) is True:
            with QtCore.QSignalBlocker(self.ui.atc_tool_entry):
                self.ui.atc_tool_entry.set_value(dict_storage.get(self._atc_key()) or 0)
        show_locked_fields(self)

    def _atc_key(self):
        """The tool data key of the ATC number that the form edits: the milling bit of an Excellon target has its own."""
        return 'atc_mill_tool_number' if self.ui.target_radio.get_value() == 'exc' else 'atc_tool_number'

    def _mill_cutter(self, tool, excellon):
        """
        The physical cutter of a tool of the target: the milling bit of an Excellon tool, else the tool with the
        diameter that the job cuts with (its data).
        """
        if excellon:
            return excellon_mill_cutter(tool['data'])
        return cutter({'tooldia': tool['data'].get('tools_mill_tooldia', tool.get('tooldia')), 'data': tool['data']})

    def form_to_storage(self):
        """A parameter edited by the user: 1 Undo step. The programmatic loads of the form have their signals off."""
        with _history_step(self, _("Edit parameter"), data_only=True):
            ToolMilling._form_to_storage(self)

    def _form_to_storage(self):
        """
        Will update the 'storage' attribute which is the dict "self.tools" with data collected from GUI

        :return:    None
        :rtype:
        """
        obj_name = self.ui.object_combo.currentText()
        if obj_name is None:
            return

        # the Target Object is Excellon
        if self.ui.target_radio.get_value() == 'exc':
            used_tools_table = self.ui.tools_table_mill_exc
            totals = 2
            if used_tools_table.rowCount() == 2:
                # there is no tool in tool table so, we can't save the GUI elements values to storage
                # Excellon Tool Table has 2 rows by default
                return

        # the Target Object is Geometry
        else:
            used_tools_table = self.ui.tools_table_mill_geo
            totals = 0
            if used_tools_table.rowCount() == 0:
                # there is no tool in tool table so, we can't save the GUI elements values to storage
                return

        if self.target_obj is None:
            return

        widget_changed = self.sender()
        wdg_objname = widget_changed.objectName() if widget_changed is not None else ''

        # if the widget objectName is '' then it is a widget that we are not interested into
        option_changed = self.name2option.get(wdg_objname)
        if option_changed is None or option_changed in self.locked_form_keys:
            return
        if self.target_obj.obj_options.get('photocarve') and option_changed in {
                'tools_mill_tooldia', 'tools_mill_tool_shape', 'tools_mill_vtipdia', 'tools_mill_vtipangle',
                'tools_mill_offset_type', 'tools_mill_offset_value', 'tools_mill_multidepth',
                'tools_mill_depth_strategy', 'tools_mill_advance', 'tools_mill_ramp_angle',
                'tools_mill_depthperpass', 'tools_mill_extracut', 'tools_mill_extracut_length',
                'tools_mill_cutz', 'tools_mill_startz', 'tools_mill_area_exclusion', 'tools_mill_job_type'}:
            return 'fail'

        edited = []
        self.ui_disconnect()
        try:
            # update the tool specific parameters
            selected_tools = set(self._selected_tool_uids(used_tools_table, totals=totals))

            if option_changed in self.form_fields and selected_tools:
                new_option_value = self.form_fields[option_changed].get_value()
                excellon = self.ui.target_radio.get_value() == 'exc'
                # the ATC number of an Excellon target is the number of the milling bit, not of the drill
                atc_key = self._atc_key()
                storage_key = atc_key if option_changed == 'atc_tool_number' else option_changed
                targets = [tool for key, tool in self.target_obj.tools.items() if int(key) in selected_tools]
                if storage_key == atc_key and new_option_value and len(targets) > 1 and \
                        len({self._mill_cutter(tool, excellon) for tool in targets}) > 1:
                    # an ATC number is one cutter: nothing is stored, the field shows the shown tool again
                    self.ui.atc_tool_entry.set_value(targets[0]['data'].get(atc_key, 0))
                    self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                        "ATC: an ATC number is one cutter. Select one tool, or tools of the same cutter."))
                    targets = []
                for tooluid_val in targets:
                    try:
                        before = self._mill_cutter(tooluid_val, excellon)
                        tooluid_val['data'][storage_key] = new_option_value
                        # the legacy checkbox follows the Geometry strategy (an Excellon tool keeps its own)
                        if storage_key == 'tools_mill_depth_strategy' and not excellon:
                            tooluid_val['data']['tools_mill_multidepth'] = new_option_value == 'multi'
                        elif storage_key == 'tools_mill_multidepth' and not excellon:
                            tooluid_val['data']['tools_mill_depth_strategy'] = \
                                'multi' if new_option_value else 'single'
                        edited.append(tooluid_val['data'])
                        # another cutter (shape, V-tip, milling bit): its ATC number is automatic again. A new
                        # Cut Z keeps it: a V tool at another depth is the same cutter.
                        if storage_key != atc_key and tooluid_val['data'].get(atc_key) and \
                                self._mill_cutter(tooluid_val, excellon) != before:
                            tooluid_val['data'][atc_key] = 0
                            self.ui.atc_tool_entry.set_value(0)
                    except Exception as e:
                        self.app.log.error(
                            "ToolMilling.form_to_storage() for key: %s with value: %s --> %s" %
                            (str(option_changed), str(new_option_value), str(e))
                        )

            # update the general parameters in all tools
            if option_changed in self.general_form_fields and self.target_obj.tools:
                new_opt_val = self.general_form_fields[option_changed].get_value()
                for tooluid_key, tooluid_val in self.target_obj.tools.items():
                    try:
                        tooluid_val['data'][option_changed] = new_opt_val
                        edited.append(tooluid_val['data'])
                    except Exception as err:
                        self.app.log.error("ToolMilling.form_to_storage() general parameters --> %s" % str(err))
        finally:
            self.ui_connect()

        # the search time is shown for the OR-Tools algorithms only
        if option_changed == 'tools_mill_optimization_type':
            self._update_level_visibility(self.ui.level.isChecked())

        # the depth fields follow the chosen Geometry strategy (the combo handler ran before the storage)
        if option_changed == 'tools_mill_depth_strategy':
            self._update_cut_method_visibility()

        # a value that is most likely a mistake is stored, and told
        told = set()
        for data in edited:
            for __, keys, message in tool_setting_problems(data, excellon=self.ui.target_radio.get_value() == 'exc'):
                if option_changed in keys and message not in told:
                    told.add(message)
                    self.app.inform.emit('[WARNING_NOTCL] %s' % message)

        # an edited ATC number (or a cutter edit that reset it) shows in the table and in the heading at once
        self._refresh_atc_display()

    def on_tt_change(self):
        cw = self.sender()
        assert isinstance(cw, FCComboBox2)

        tool_type = cw.currentText()
        # first the new shape into the selected tools, then what depends on it; 1 Undo step for all of it
        with _history_step(self, _("Edit parameter")):
            self._form_to_storage()
            self.ui_update_v_shape(tool_type)
            self.ui_update_l_shape(tool_type)

    def ui_update_l_shape(self, t_type):
        if t_type.upper() == 'L':
            self.ui.pp_geo_name_cb.set_value('default_laser')
        else:
            self.ui.pp_geo_name_cb.set_value(app_option(self.app, 'tools_mill_ppname_g'))
        self.on_pp_changed()

    def ui_update_v_shape(self, tool_type_txt):
        """The user changed the shape: V-tip fields; a V tool cuts Isolation, any other shape keeps its job type."""
        self._show_v_shape_fields(tool_type_txt)
        if tool_type_txt == 'V':
            self.ui.job_type_combo.set_value(2)   # 'Isolation'
            self.on_update_cutz()

    def _show_v_shape_fields(self, tool_type_txt):
        """Show the V-tip fields for a V-Shape tool and hide them for any other tool; the tool data is not changed."""
        if tool_type_txt == 'V':
            self.ui.tipdialabel.show()
            self.ui.tipdia_entry.show()
            self.ui.tipanglelabel.show()
            self.ui.tipangle_entry.show()
            self.ui.cutzlabel.setToolTip(
                _("For V-shape tools the depth of cut is\n"
                  "calculated from other parameters like:\n"
                  "- 'V-tip Angle' -> angle at the tip of the tool\n"
                  "- 'V-tip Dia' -> diameter at the tip of the tool \n"
                  "- Tool Dia -> 'Dia' column found in the Tool Table\n"
                  "NB: a value of zero means that Tool Dia = 'V-tip Dia'")
            )
        else:
            self.ui.tipdialabel.hide()
            self.ui.tipdia_entry.hide()
            self.ui.tipanglelabel.hide()
            self.ui.tipangle_entry.hide()
            self.ui.cutzlabel.setToolTip(
                _("Cutting depth (negative)\n"
                  "below the copper surface.")
            )
            self.ui.cutz_entry.setToolTip('')

    def on_vtip_changed(self):
        """The user edited a V-tip field: the Cut Z of the V tools follows it, the other tools are not touched."""
        if self.ui.target_radio.get_value() == 'geo' and self.ui.tool_shape_combo.currentText() == 'V':
            # the V-tip value and the Cut Z that follows it are 1 Undo step
            with _history_step(self, _("Edit parameter")):
                self._form_to_storage()
                self.on_update_cutz()

    def on_update_cutz(self):
        """Calculate the Cut Z of the selected V-Shape tools from the V-tip fields."""
        if self.target_obj and self.target_obj.obj_options.get('photocarve'):
            return 'fail'
        if self.target_obj is None:
            return
        table = self.ui.tools_table_mill_geo
        v_shape = self.ui.tool_shape_combo.findText('V')

        current_new_cutz = None
        for row in sorted({item.row() for item in table.selectedItems()}):
            uid_item = table.item(row, 3)
            dia_item = table.item(row, 1)
            if uid_item is None or dia_item is None:
                continue
            tool_uid = int(uid_item.text())
            tool = self.target_obj.tools.get(tool_uid)
            if tool is None or self._form_tool_data(self.target_obj, tool_uid).get('tools_mill_tool_shape') != v_shape:
                continue

            new_cutz = ToolMilling._v_cutz(self, float(tool['tooldia']))

            # store the new CutZ value into storage (self.tools)
            tool['data']['tools_mill_cutz'] = new_cutz
            if row == table.currentRow() or current_new_cutz is None:
                current_new_cutz = new_cutz

        if current_new_cutz is not None:
            self.ui.cutz_entry.set_value(current_new_cutz)

    def _v_cutz(self, diameter):
        tip = float(self.ui.tipdia_entry.get_value())
        half_angle = math.radians(float(self.ui.tipangle_entry.get_value()) / 2)
        slope = 2 * math.tan(half_angle)
        return -self.app.dec_format((diameter - tip) / slope, self.decimals) if slope else 0.0

    def get_selected_tools_list(self):
        """
        Returns the keys to the "self.tools" dictionary corresponding
        to the selections on the tool list in the appGUI.

        :return:    List of tools.
        :rtype:     list
        """

        return self._selected_tool_uids(self.ui.tools_table_mill_exc, totals=2)

    def _selected_tool_uids(self, table, totals=0):
        """
        The unique tool uids (column 3) of the selected rows of a tools table, in table order.

        :param table:   the tools table
        :param totals:  the number of total rows at the end of the table: they are not tools
        :return:        list of int
        """
        rows = sorted({item.row() for item in table.selectedItems()})
        uids = []
        for row in rows:
            # sometimes the header gets selected, and it has row number -1
            if row < 0 or row >= table.rowCount() - totals:
                continue
            uid_item = table.item(row, 3)
            if uid_item is None:
                continue
            try:
                uid = int(uid_item.text())
            except ValueError:
                continue
            if uid not in uids:
                uids.append(uid)
        return uids

    def on_apply_param_to_all_clicked(self):
        with _history_step(self, _("Apply to all tools")):
            return ToolMilling._on_apply_param_to_all_clicked(self)

    def _on_apply_param_to_all_clicked(self):
        # the tools table of the current target; the hidden Excellon table is not cleared for a Geometry target
        if self.ui.target_radio.get_value() == 'geo':
            tools_table = self.ui.tools_table_mill_geo
        else:
            tools_table = self.ui.tools_table_mill_exc

        if tools_table.rowCount() == 0:
            # there is no tool in tool table so, we can't save the GUI elements values to storage
            self.app.log.debug("ToolMilling.on_apply_param_to_all_clicked() --> no tool in Tools Table, aborting.")
            return

        row = tools_table.currentRow()
        if row < 0:
            row = 0

        # the 2 rows with the totals of the Excellon tools table have no tool UID, or a stale one: setRowCount() keeps
        # the items of the rows built before for an object with more tools
        uid_item = tools_table.item(row, 3)
        tooluid_item = int(uid_item.text()) if uid_item is not None and uid_item.text() else None
        temp_tool_data = None

        for tooluid_key, tooluid_val in self.target_obj.tools.items():
            if int(tooluid_key) == tooluid_item:
                # this will hold the 'data' key of the self.tools[tool] dictionary that corresponds to
                # the current row in the tool table
                temp_tool_data = tooluid_val['data']
                break

        if temp_tool_data is None:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("No Tool Selected"))
            return

        self.ui_disconnect()

        excellon = self.ui.target_radio.get_value() == 'exc'
        atc_key = self._atc_key()
        temp_tool_data = deepcopy(temp_tool_data)
        temp_tool_data.pop('atc_tool_number', None)
        temp_tool_data.pop('atc_mill_tool_number', None)
        for tooluid_key, tooluid_val in self.target_obj.tools.items():
            # the ATC numbers (of the tool and of the milling bit of an Excellon tool) are the cutter of each tool: they
            # are not copied
            old_data = tooluid_val.get('data') or {}
            new_data = deepcopy(temp_tool_data)
            for key in ('atc_tool_number', 'atc_mill_tool_number'):
                if key in old_data:
                    new_data[key] = old_data[key]
            # the copied parameters made another cutter of this tool (shape, V-tip, milling bit): automatic again
            if new_data.get(atc_key) and self._mill_cutter(dict(tooluid_val, data=old_data), excellon) != \
                    self._mill_cutter(dict(tooluid_val, data=new_data), excellon):
                new_data[atc_key] = 0
            tooluid_val['data'] = new_data

        self.app.inform.emit('[success] %s' % _("Current Tool parameters were applied to all tools."))
        self.ui_connect()
        self._refresh_atc_display()

    def on_order_changed(self, order):
        # the order only sorts the rows of the table: the tools of the object stay as they are
        self.build_ui()

    def _table_dia(self, value):
        try:
            dia = table_diameter(value, units=getattr(self.app, 'app_units', 'MM'), decimals=self.decimals)
            if math.isfinite(dia) and dia > 0:
                return dia
        except ValueError:
            pass
        self.app.inform.emit('[ERROR_NOTCL] %s' % _("Please enter a positive tool diameter."))
        return None

    def _accept_candidate(self, candidate, except_uid=None):
        # with ATC on the ATC number distinguishes otherwise identical tools (a missing number is automatic);
        # with ATC off it is ignored, as before
        atc = app_option(self.app, 'cncjob_atc', False) is True
        for uid, record in self.target_obj.tools.items():
            if uid != except_uid and same_tool_diameter(
                    record['tooldia'], candidate['tooldia'], units=getattr(self.app, 'app_units', 'MM'),
                    decimals=self.decimals) and same_tool_properties(record, candidate, atc=atc):
                self.app.inform.emit('[WARNING_NOTCL] %s' % _("Cancelled. Tool already in Tool Table."))
                return False
        return True

    def on_tool_add(self, dia=None, new_geo=None):
        if self.target_obj and self.target_obj.obj_options.get('photocarve'):
            return 'fail'
        with _history_step(self, _("Add tool")):
            return ToolMilling._on_tool_add(self, dia, new_geo)

    def _on_tool_add(self, dia=None, new_geo=None):
        self.app.log.debug("GeometryObject.on_add_tool()")

        if self.target_obj is None:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("No object is selected."))
            return

        self.ui_disconnect()

        filename = self.app.tools_database_path()

        tool_dia = dia if dia is not None else self.ui.addtool_entry.get_value()

        # construct a list of all 'tooluid' in the self.iso_tools
        tool_uid_list = [int(tooluid_key) for tooluid_key in self.target_obj.tools]

        # find maximum from the temp_uid, add 1 and this is the new 'tooluid'
        max_uid = 0 if not tool_uid_list else max(tool_uid_list)
        tooluid = int(max_uid) + 1

        new_tools_dict = deepcopy(self.default_data)

        # determine the new tool diameter
        tool_dia = ToolMilling._table_dia(self, tool_dia)
        if tool_dia is None:
            self.ui_connect()
            return

        try:
            tools_db_dict = load_tools_database(filename, self.app.options, target=1,
                                               diameter=tool_dia,
                                               units=getattr(self.app, 'app_units', None))
        except (OSError, TypeError, ValueError) as error:
            self.app.log.error("Could not load tools DB file.")
            self.app.log.error(str(error))
            self.app.inform.emit('[ERROR] %s' % tools_database_error_message(error))
            self.ui_connect()
            self.on_tool_default_add(dia=tool_dia, new_geo=new_geo)
            return

        tool_found = len(tools_db_dict)

        # test we found a suitable tool in Tools Database or if multiple ones
        if tool_found == 0:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Tool not in Tools Database. Adding a default tool."))
            self.on_tool_default_add(dia=tool_dia, new_geo=new_geo)
            return

        # if we found more than one tool then message "warning" and return
        if tool_found > 1:
            self.app.inform.emit(
                '[WARNING_NOTCL] %s' % _("Cancelled.\n"
                                         "Multiple tools for one tool diameter found in Tools Database."))
            self.ui_connect()
            return

        # i we found only one tool then go forward and add it
        record = next(iter(tools_db_dict.values()))
        new_tdia = ToolMilling._table_dia(self, record['tooldia'])
        if new_tdia is None:
            self.ui_connect()
            return
        for key, value in record['data'].items():
            if not key.startswith('tools_') or key.startswith('tools_mill_'):
                new_tools_dict[key] = deepcopy(value)
        # the ATC number of the database cutter; a database tool without one is automatic (0)
        new_tools_dict.update(name=self.target_obj.obj_options['name'], tools_mill_tooldia=new_tdia,
                              atc_tool_number=record['data'].get('atc_tool_number', 0))
        candidate = {'tooldia': new_tdia, 'data': new_tools_dict, 'solid_geometry':
                     deepcopy_keep_geometry(self.target_obj.solid_geometry if new_geo is None else new_geo)}
        if not ToolMilling._accept_candidate(self, candidate):
            self.ui_connect()
            return
        self.target_obj.tools[tooluid] = candidate
        self.ui_connect()
        self.build_ui()
        self.target_obj.build_ui()

        # select the tool just added
        for row in range(self.ui.tools_table_mill_geo.rowCount()):
            if int(self.ui.tools_table_mill_geo.item(row, 3).text()) == tooluid:
                self.ui.tools_table_mill_geo.selectRow(row)
                break

        # update the UI form
        self.update_ui()

        # if there is at least one tool left in the Tools Table, enable the parameters GUI
        if self.ui.tools_table_mill_geo.rowCount() != 0:
            self.ui.param_frame.setDisabled(False)

        self.app.inform.emit('[success] %s' % _("New tool added to Tool Table from Tools Database."))
        self._sync_toolchange_with_tool_count()

    def on_tool_default_add(self, dia=None, new_geo=None, muted=None):
        if self.target_obj and self.target_obj.obj_options.get('photocarve'):
            return 'fail'
        with _history_step(self, _("Add tool")):
            return ToolMilling._on_tool_default_add(self, dia, new_geo, muted)

    def _on_tool_default_add(self, dia=None, new_geo=None, muted=None):
        self.ui_disconnect()

        tooldia = dia if dia is not None else self.ui.addtool_entry.get_value()

        tooldia = ToolMilling._table_dia(self, tooldia)
        if tooldia is None:
            self.ui_connect()
            return 'fail'

        tool_uid_list = [int(tooluid_key) for tooluid_key in self.target_obj.tools]

        # find maximum from the temp_uid, add 1 and this is the new 'tooluid'
        max_uid = max(tool_uid_list) if tool_uid_list else 0
        self.tooluid = int(max_uid) + 1

        # here we actually add the new tool; if there is no tool in the tool table we add a tool with default data
        # otherwise we add a tool with data copied from last tool
        if self.target_obj.tools:
            last_data = self.target_obj.tools[max_uid]['data']
            last_solid_geometry = self.target_obj.tools[max_uid]['solid_geometry'] if new_geo is None else new_geo

            # if previous geometry was empty (it may happen for the first tool added)
            # then copy the object.solid_geometry
            if not last_solid_geometry:
                last_solid_geometry = self.target_obj.solid_geometry

        else:
            last_data = self.default_data
            last_solid_geometry = self.target_obj.solid_geometry if new_geo is None else new_geo
        data = deepcopy(last_data)
        # a new cutter: the ATC number of the tool that it copies is not its number
        data.update(name=self.target_obj.obj_options['name'], tools_mill_tooldia=tooldia, atc_tool_number=0)
        candidate = {'tooldia': tooldia, 'data': data, 'solid_geometry': deepcopy_keep_geometry(last_solid_geometry)}
        if not ToolMilling._accept_candidate(self, candidate):
            self.ui_connect()
            return 'fail'
        self.target_obj.tools[self.tooluid] = candidate

        # we do this HACK to make sure the tools attribute to be serialized is updated in the self.ser_attrs list
        try:
            self.target_obj.ser_attrs.remove('tools')
        except (TypeError, ValueError):
            pass
        self.target_obj.ser_attrs.append('tools')

        if muted is None:
            self.app.inform.emit('[success] %s' % _("Tool added in Tool Table."))

        self.ui_connect()
        self.build_ui()
        self.target_obj.build_ui()

        # if there is at least one tool left in the Tools Table, enable the parameters GUI
        if self.ui.tools_table_mill_geo.rowCount() != 0:
            self.ui.param_frame.setDisabled(False)

        self._sync_toolchange_with_tool_count()

    def on_tool_add_from_db_clicked(self):
        """
        Called when the user wants to add a new tool from Tools Database. It will create the Tools Database object
        and display the Tools Database tab in the form needed for the Tool adding
        :return: None
        """

        # if the Tools Database is already opened focus on it
        for idx in range(self.app.ui.plot_tab_area.count()):
            if self.app.ui.plot_tab_area.tabText(idx) == _("Tools Database"):
                self.app.ui.plot_tab_area.setCurrentWidget(self.app.tools_db_tab)
                break
        ret_val = self.app.on_tools_database(source='milling')
        if ret_val == 'fail':
            return
        self.app.tools_db_tab.ok_to_add = True
        self.app.tools_db_tab.ui.buttons_frame.hide()
        self.app.tools_db_tab.ui.add_tool_from_db.show()
        self.app.tools_db_tab.ui.cancel_tool_from_db.show()

    def on_tool_from_db_inserted(self, tool):
        # The Tools Database can call this while the panel is closed: target_obj may be a deleted object or one of
        # another project. Get it again by its name, as the other handlers of this plugin do.
        try:
            self.target_obj = self.app.collection.get_by_name(self.obj_name)
        except Exception:
            self.target_obj = None
        if self.target_obj is None:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not retrieve object"), str(self.obj_name)))
            return 'fail'
        if self.target_obj.obj_options.get('photocarve'):
            return 'fail'
        with _history_step(self, _("Add tool from DB")):
            return ToolMilling._on_tool_from_db_inserted(self, tool)

    def _on_tool_from_db_inserted(self, tool):
        """
        Called from the Tools DB object through an App method when adding a tool from Tools Database
        :param tool: a dict with the tool data
        :return: None
        """

        self.ui_disconnect()
        self.units = self.app.app_units.upper()

        tooldia = ToolMilling._table_dia(self, tool['tooldia'])
        if tooldia is None:
            self.ui_connect()
            return 'fail'

        # construct a list of all 'tooluid' in the self.tools
        tool_uid_list = []
        for tooluid_key in self.target_obj.tools:
            tool_uid_item = int(tooluid_key)
            tool_uid_list.append(tool_uid_item)

        # find maximum from the temp_uid, add 1 and this is the new 'tooluid'
        if not tool_uid_list:
            max_uid = 0
        else:
            max_uid = max(tool_uid_list)
        self.tooluid = max_uid + 1

        # the DB data over the defaults: a key that the DB tool does not have is still there for the CNC job
        new_data = deepcopy(self.default_data)
        new_data.update(deepcopy(tool['data']))
        # the ATC number of the database cutter; a database tool without one is automatic (0)
        new_data.update(name=self.target_obj.obj_options['name'], tools_mill_tooldia=tooldia,
                        atc_tool_number=tool['data'].get('atc_tool_number', 0))
        candidate = {'tooldia': tooldia, 'data': new_data,
                     'solid_geometry': deepcopy_keep_geometry(self.target_obj.solid_geometry)}
        if not ToolMilling._accept_candidate(self, candidate):
            self.ui_connect()
            return 'fail'
        self.target_obj.tools[self.tooluid] = candidate

        # we do this HACK to make sure the tools attribute to be serialized is updated in the self.ser_attrs list
        try:
            self.target_obj.ser_attrs.remove('tools')
        except (TypeError, ValueError):
            pass
        self.target_obj.ser_attrs.append('tools')

        self.ui_connect()
        self.build_ui()

        # if there is no tool left in the Tools Table, enable the parameters appGUI
        if self.ui.tools_table_mill_geo.rowCount() != 0:
            self.ui.param_frame.setDisabled(False)

        self._sync_toolchange_with_tool_count()

    def on_tool_edit(self, current_item):
        if self.target_obj and self.target_obj.obj_options.get('photocarve'):
            return 'fail'
        with _history_step(self, _("Edit tool")):
            return ToolMilling._on_tool_edit(self, current_item)

    def _on_tool_edit(self, current_item):
        self.ui_disconnect()

        current_row = current_item.row()
        dia_item = self.ui.tools_table_mill_geo.item(current_row, 1)
        if dia_item is None:
            self.ui_connect()
            return

        # the table shows the diameter rounded: an unchanged text keeps the exact diameter stored with the item
        stored_dia = dia_item.data(QtCore.Qt.ItemDataRole.UserRole)
        if stored_dia is not None and dia_item.text() == '%.*f' % (self.decimals, float(stored_dia)):
            self.ui_connect()
            return
        else:
            try:
                dia = float(dia_item.text())
            except ValueError:
                # try to convert comma to decimal point. if it's still not working error message and return
                try:
                    dia = float(dia_item.text().replace(',', '.'))
                except ValueError:
                    self.app.inform.emit('[ERROR_NOTCL] %s' % _("Wrong value format entered, use a number."))
                    self.ui_connect()
                    self.build_ui_sig.emit()
                    return

            tool_dia = ToolMilling._table_dia(self, dia)
            if tool_dia is None:
                self.ui_connect()
                self.build_ui_sig.emit()
                return

        tooluid = int(self.ui.tools_table_mill_geo.item(current_row, 3).text())
        current = self.target_obj.tools[tooluid]
        if current['tooldia'] == tool_dia:
            self.ui_connect()
            self.build_ui_sig.emit()  # the cell shows the stored value, not the typed text
            return
        # the ATC number belongs to the old cutter: a new diameter is another cutter, automatic until the user sets it
        candidate = dict(current, tooldia=tool_dia, data=dict(current['data'], tools_mill_tooldia=tool_dia,
                                                              atc_tool_number=0))
        is_v_tool = self._form_tool_data(self.target_obj, tooluid).get('tools_mill_tool_shape') == 5
        if is_v_tool:
            candidate['data']['tools_mill_cutz'] = ToolMilling._v_cutz(self, tool_dia)
        if not ToolMilling._accept_candidate(self, candidate, except_uid=tooluid):
            self.ui_connect()
            self.build_ui_sig.emit()
            return

        # update Tool dia
        self.target_obj.tools[tooluid] = candidate
        if is_v_tool:
            self.ui.cutz_entry.set_value(candidate['data']['tools_mill_cutz'])
        self.ui.atc_tool_entry.set_value(0)

        try:
            self.target_obj.ser_attrs.remove('tools')
            self.target_obj.ser_attrs.append('tools')
        except (TypeError, ValueError):
            pass

        self.app.inform.emit('[success] %s' % _("Tool was edited in Tool Table."))
        self.ui_connect()
        self.build_ui_sig.emit()
        self.target_obj.build_ui()
        self._refresh_atc_display()

    def on_tool_copy(self, all_tools=None):
        if self.target_obj and self.target_obj.obj_options.get('photocarve'):
            return 'fail'
        with _history_step(self, _("Copy tool")):
            return ToolMilling._on_tool_copy(self, all_tools)

    def _on_tool_copy(self, all_tools=None):
        self.ui_disconnect()

        # find the tool_uid maximum value in the self.tools
        uid_list = [int(key) for key in self.target_obj.tools]
        max_uid = max(uid_list) if uid_list else 0

        if all_tools is None:
            uids = self._selected_tool_uids(self.ui.tools_table_mill_geo)
            if not uids:
                self.app.inform.emit('[WARNING_NOTCL] %s' % _("Failed. Select a tool to copy."))
                self.ui_connect()
                self.build_ui_sig.emit()
                return
            for tooluid_copy in uids:
                try:
                    new_tool = deepcopy_keep_geometry(self.target_obj.tools[tooluid_copy])
                except KeyError as e:
                    self.app.log.error("on_tool_copy() --> " + str(e))
                    continue
                max_uid += 1
                self.target_obj.tools[max_uid] = new_tool
        else:
            # we copy all tools in tools_table_mill_geo; each copy has its own uid
            try:
                temp_tools = deepcopy_keep_geometry(self.target_obj.tools)
                for tooluid in temp_tools:
                    max_uid += 1
                    self.target_obj.tools[max_uid] = temp_tools[tooluid]
            except Exception as e:
                self.app.log.exception("on_tool_copy() --> " + str(e))

        # we do this HACK to make sure the tools attribute to be serialized is updated in the self.ser_attrs list
        try:
            self.target_obj.ser_attrs.remove('tools')
        except ValueError:
            pass
        self.target_obj.ser_attrs.append('tools')

        self.ui_connect()
        self.build_ui_sig.emit()
        self.app.inform.emit('[success] %s' % _("Tool was copied in Tool Table."))
        self._sync_toolchange_with_tool_count()

    def on_tool_delete(self, all_tools=None):
        if self.target_obj and self.target_obj.obj_options.get('photocarve'):
            return 'fail'
        with _history_step(self, _("Delete tool")):
            return ToolMilling._on_tool_delete(self, all_tools)

    def _on_tool_delete(self, all_tools=None):
        self.ui_disconnect()

        tools = self.target_obj.tools
        if all_tools is None:
            uids = self._selected_tool_uids(self.ui.tools_table_mill_geo)
            if not uids:
                self.app.inform.emit('[WARNING_NOTCL] %s' % _("Failed. Select a tool to delete."))
                self.ui_connect()
                self.build_ui_sig.emit()
                return
            if tools and all(int(key) in uids for key in tools):
                self.app.inform.emit('[WARNING_NOTCL] %s' % _("The object must keep at least one tool."))
                self.ui_connect()
                return
            for key in [key for key in tools if int(key) in uids]:
                tools.pop(key, None)
        else:
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("The object must keep at least one tool."))
            self.ui_connect()
            return

        self.app.plot_all()

        # we do this HACK to make sure the tools attribute to be serialized is updated in the self.ser_attrs list
        try:
            self.target_obj.ser_attrs.remove('tools')
        except (TypeError, ValueError):
            pass
        self.target_obj.ser_attrs.append('tools')

        self.ui_connect()

        self.build_ui()
        self.target_obj.build_ui()
        self.app.inform.emit('[success] %s' % _("Tool was deleted in Tool Table."))

        obj_active = self.target_obj
        if obj_active.kind == 'geometry':
            try:
                xmin, ymin, xmax, ymax = obj_active.bounds()
                obj_active.obj_options['xmin'] = xmin
                obj_active.obj_options['ymin'] = ymin
                obj_active.obj_options['xmax'] = xmax
                obj_active.obj_options['ymax'] = ymax
            except Exception:
                obj_active.obj_options['xmin'] = 0
                obj_active.obj_options['ymin'] = 0
                obj_active.obj_options['xmax'] = 0
                obj_active.obj_options['ymax'] = 0

        # if there is no tool left in the Tools Table, disable the parameters appGUI
        if self.ui.tools_table_mill_geo.rowCount() == 0:
            self.ui.param_frame.setDisabled(True)

    def on_generate_cncjob_click(self):
        self.app.delete_selection_shape()

        self.obj_name = self.ui.object_combo.currentText()

        # Get source object.
        try:
            self.target_obj = self.app.collection.get_by_name(self.obj_name)
        except Exception as e:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not retrieve object"), str(self.obj_name)))
            return "Could not retrieve object: %s with error: %s" % (self.obj_name, str(e))

        if self.target_obj is None:
            self.app.inform.emit('[ERROR_NOTCL] %s.' % _("Object not found"))
            return

        if self.target_obj.kind == 'geometry':
            self.on_generate_cnc_from_geo()
        elif self.target_obj.kind == 'excellon':
            self.on_generate_cnc_from_exc()

    def on_generate_cnc_from_exc(self):
        self.app.log.debug("Generating CNCJob from milling Excellon ...")

        # a new dict: a job that still runs in the worker keeps reading its own tools
        self.sel_tools = {}

        self.obj_name = self.ui.object_combo.currentText()

        # Get source object.
        try:
            self.target_obj = self.app.collection.get_by_name(self.obj_name)
        except Exception as e:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not retrieve object"), str(self.obj_name)))
            return "Could not retrieve object: %s with error: %s" % (self.obj_name, str(e))

        if self.target_obj is None:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Object not found"), str(self.obj_name)))
            return

        try:
            if self.target_obj.special_group:
                msg = '[WARNING_NOTCL] %s %s %s.' % \
                      (
                          _("This Geometry can't be processed because it is"),
                          str(self.target_obj.special_group),
                          _("Geometry")
                      )
                self.app.inform.emit(msg)
                return
        except AttributeError:
            pass

        # the selected tools in table order; the Excellon table has the tools plus 2 rows with the totals
        exc_table = self.ui.tools_table_mill_exc
        selected_uids = self._selected_tool_uids(exc_table, totals=2)
        if not selected_uids and exc_table.rowCount() - 2 == 1:
            # a single tool does not need a selection
            uid_item = exc_table.item(0, 3)
            selected_uids = [int(uid_item.text())] if uid_item is not None and uid_item.text() else []

        if selected_uids:
            for tooluid in selected_uids:
                for tooluid_key, tooluid_value in self.target_obj.tools.items():
                    if int(tooluid_key) == tooluid:
                        self.sel_tools.update({
                            tooluid: deepcopy_keep_geometry(tooluid_value)
                        })

            if not self.ui.level.isChecked():
                for tool in self.sel_tools.values():
                    # Basic mode forces only the method; Multi-Depth and Depth per Pass stay as set
                    tool['data'].update(tools_mill_milling_method='contour')
            self.paint_excellon_cncjpb()
        else:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Failed. No tool selected in the tool table ..."))

    def paint_excellon_cncjpb(self, tools_dict=None, outname=None, from_tcl=False, plot=True, use_thread=True,
                              toolchange=None):
        """
        Mill the holes of the Excellon (self.target_obj) by clearing each one with the milling bit. No widget is read
        when from_tcl is True. The paths of the holes are made by the job itself (in the worker thread when use_thread
        is True), where the user can abort them and where the progress is shown.

        :param tools_dict:  the tools to mill: {uid: Excellon tool record with 'tooldia', 'drills', 'slots', 'data'};
                            default self.sel_tools (it is not changed)
        :param outname:     name of the job, default <Excellon name>_exc_cnc
        :param from_tcl:    True: no widget is read (the Tcl commands)
        :param plot:        plot the job
        :param use_thread:  make the job in the worker thread
        :param toolchange:  add the toolchange event; default the form (or the Preferences for Tcl)
        :return:            'fail' when the job can not be made (use_thread False), else None
        """
        source_tools = self.sel_tools if tools_dict is None else tools_dict
        if use_thread:
            # The worker must build paths from the same selection and settings as the submitted job.
            source_tools = deepcopy_keep_geometry(source_tools)
        else:
            # the caller's records stay as they are: only their data is completed below
            source_tools = {uid: dict(tool, data=dict(tool['data'])) for uid, tool in source_tools.items()}
        # a Geometry depth strategy never belongs to an Excellon milling record
        for tool in source_tools.values():
            for key in GEOMETRY_DEPTH_KEYS:
                tool['data'].pop(key, None)
        # the cut method of a new tool (no Overlap in the record) is the application option, an old record is Pocket;
        # resolved here so that the paths and the job use the same method
        self._complete_milling_tool_data(source_tools, tool_pp_used=from_tcl, excellon=True)
        new_obj = self._prepare_excellon_paint_object()
        seg_x = app_option(self.app, 'geometry_seg_x')
        seg_y = app_option(self.app, 'geometry_seg_y')

        # the tools of the job, without paths until the job makes them
        for uid, source in source_tools.items():
            mill_dia = source['data']['tools_mill_milling_dia']
            data = deepcopy(source['data'])
            data['tools_mill_tooldia'] = mill_dia
            # ATC: the job cuts with the milling bit, its own number; the number of the drill never reaches the job
            data['atc_tool_number'] = data.pop('atc_mill_tool_number', 0)
            data['seg_x'], data['seg_y'] = seg_x, seg_y
            method = MillingGen.excellon_method(data)
            mill_type = data['tools_mill_milling_type']
            if method == 'pocket' and (
                    (mill_type in ('drills', 'both') and source.get('drills')) or
                    (mill_type in ('slots', 'both') and source.get('slots'))):
                # the circular spiral and the capsule slot pocket are continuous open paths cut from the centerline
                # outward: the optimizer must not enter them at the outer end and multi-depth must not reverse them
                data['tools_mill_keep_direction'] = True
            if method == 'helical':
                # Ordinary Geometry may carry the same preference without being an Excellon feature.
                data['tools_mill_excellon_helical'] = True
                data['tools_mill_keep_direction'] = True
                data['tools_mill_multidepth'] = False
            new_obj.tools[uid] = {'tooldia': mill_dia, 'data': data, 'solid_geometry': []}

        context = self._capture_cnc_job_context(new_obj, outname, new_obj.tools, None, None, toolchange, True, from_tcl)
        if context is None:
            return 'fail'

        inch_job = context['units'].upper() == 'IN'
        if inch_job:
            context['excellon_metric_vertices'] = {}

        def make_paths(job_context):
            """In the job: the paths of every tool; the tools without any are left out (and told)."""
            skipped = []
            working_tools = source_tools
            if inch_job:
                working_tools = {uid: self._metric_excellon_tool(tool) for uid, tool in source_tools.items()}
            total = 0
            try:
                point_limit = float(self.app.options.get(
                    'tools_mill_expansion_point_limit', MillingGen.EXCELLON_POINT_LIMIT))
            except (TypeError, ValueError, OverflowError):
                point_limit = MillingGen.EXCELLON_POINT_LIMIT
            if not math.isfinite(point_limit) or point_limit <= 0:
                point_limit = MillingGen.EXCELLON_POINT_LIMIT
            factor = 25.4 if inch_job else 1.
            methods = []
            for uid, tool in working_tools.items():
                # Depth and Advance share job units; only feature dimensions and spacing are metric.
                data = job_context['tools_dict'][uid]['data']
                if data.get('tools_mill_cutz') is None:
                    # Only laser jobs allow no Cut Z; the CNC loader uses zero and a single pass.
                    data = dict(data, tools_mill_cutz=0.0, tools_mill_multidepth=False)
                mill = tool['data']['tools_mill_milling_dia']
                # the same steps as the path generation uses: from the radius of the path
                steps = MillingGen.excellon_circle_steps(self.app.options, tool, mill, 'MM')
                method = MillingGen.excellon_method(data)
                if method not in methods:
                    methods.append(method)
                # features of the same kind and slot length have the same estimate
                estimates = {}
                for record in MillingGen.excellon_feature_records(tool, mill, steps):
                    if self.app.abort_flag:
                        raise grace
                    key = (record['kind'], record['start'].distance(record['end']) if record['kind'] == 'slot' else 0)
                    if key not in estimates:
                        estimates[key] = MillingGen.excellon_point_estimate(
                            record, data, job_context['seg_x'] * factor, job_context['seg_y'] * factor)
                    total += estimates[key]
            if total > point_limit:
                advice = {
                    'contour': _("Contour: increase Depth per Pass or select fewer features."),
                    'pocket': _("Pocket: reduce Overlap, increase Depth per Pass or select fewer features."),
                    'helical': _("Helical: increase Advance or select fewer features."),
                }
                if job_context['seg_x'] > 0 or job_context['seg_y'] > 0:
                    advice['levelling'] = _("Or increase the levelling spacing.")
                shown = str(int(total)) if math.isfinite(total) else _("an unbounded number of")
                self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                    "The whole job needs an estimated %s path points, above the limit of %s. Raise the limit in "
                    "Preferences > Plugins > Milling Plugin > Excellon Milling > Expansion point limit, "
                    "or reduce the job. %s"
                ) % (shown, int(point_limit), ' '.join(
                    advice[name] for name in methods + ['levelling'] if name in advice)))
                return 'fail'
            for uid, source in working_tools.items():
                if inch_job:
                    vertices = job_context['excellon_metric_vertices'][uid] = {}
                    geometry = self._inch_excellon_paths(source, vertices)
                else:
                    geometry = self._paint_excellon_tool_geometry(source)
                if not geometry:
                    skipped.append(str(source_tools[uid]['tooldia']))
                    del new_obj.tools[uid]
                    job_context['used_tools'].remove(uid)
                else:
                    new_obj.tools[uid]['solid_geometry'] = geometry
            if skipped:
                self.app.inform.emit('[WARNING_NOTCL] %s: %s %s' % (
                    _("Nothing to mill for the tools with the hole diameter (the milling bit is as large as the hole "
                      "or larger, or the offset leaves no room)"), ', '.join(skipped), self.units))
            if not new_obj.tools:
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("No tool has holes that can be milled with this bit."))
                return 'fail'

        context['prepare'] = make_paths
        return self._submit_cnc_job_creation(context, plot, use_thread)

    def _prepare_excellon_paint_object(self):
        outname = "%s_%s" % (self.target_obj.obj_options["name"], 'exc_cnc')
        new_obj = HybridGeoExc(app=self.app)
        new_obj.obj_options = dict()
        for opt, val in self.target_obj.obj_options.items():
            new_obj.obj_options[opt] = val
        new_obj.obj_options['name'] = outname
        new_obj.units = app_option(self.app, 'units')
        kind = 'geometry'
        for option in self.app.options:
            if option.find(kind + "_") == 0:
                oname = option[len(kind) + 1:]
                new_obj.obj_options[oname] = app_option(self.app, option)
        return new_obj

    def _metric_excellon_tool(self, source):
        # Use MM working coordinates for GEOS's ring connections, which are sensitive to scaling.
        inch_per_mm = 1 / 25.4

        def metric_point(point):
            return Point(point.x / inch_per_mm, point.y / inch_per_mm)

        tool = dict(source, tooldia=source['tooldia'] / inch_per_mm, data=dict(source['data']))
        tool['data']['tools_mill_milling_dia'] /= inch_per_mm
        offset = tool['data'].get('tools_mill_offset_value')
        if offset is not None:
            # the custom offset is a length: a number, or the text of one
            try:
                tool['data']['tools_mill_offset_value'] = float(offset) / inch_per_mm
            except (TypeError, ValueError):
                pass
        if 'drills' in source:
            tool['drills'] = [metric_point(point) for point in source['drills']]
        if 'slots' in source:
            tool['slots'] = [(metric_point(a), metric_point(b)) for a, b in source['slots']]
        return tool

    def _inch_excellon_paths(self, tool, metric_vertices):
        def inch_path(path):
            result = scale(path, xfact=1 / 25.4, yfact=1 / 25.4, origin=(0, 0))
            # Retain exact MM coordinates for later simplification, even if CNC reverses the path.
            metric_vertices.update(zip(result.coords, path.coords))
            return result

        paths = self._paint_excellon_tool_geometry(tool, working_units='MM')
        return [inch_path(path) for path in paths] if paths else None

    def _paint_excellon_tool_geometry(self, tool, circle_steps=None, working_units=None):
        """
        :param tool:            the Excellon tool record
        :param circle_steps:    the segments of a full circle for the tool paths; None: the preferences
                                "Circles": Geometry for the radius of the path (not of the bit)
        """
        data = tool['data']
        mill_dia = data['tools_mill_milling_dia']
        path_steps = circle_steps
        if circle_steps is None:
            units = working_units or self.app.options.get('units', 'MM')
            path_steps = MillingGen.excellon_circle_steps(self.app.options, tool, mill_dia, units)
        method = MillingGen.excellon_method(data)
        over = data['tools_mill_milling_overlap'] / 100 if method == 'pocket' else 0.0
        records = MillingGen.excellon_feature_records(tool, mill_dia, path_steps)
        if not records:
            return

        geo_len = len(records)
        old_disp_number = 0
        total_geometry = []
        has_geometry = False

        def check_abort():
            if self.app.abort_flag:
                raise grace

        for pol_nr, record in enumerate(records, 1):
            check_abort()
            result = MillingGen.mill_feature_paths(record, method, overlap=over, check_abort=check_abort)
            if result['paths']:
                has_geometry = True
                # Retain paths, not every feature's RTree index, until the tool finishes.
                total_geometry.extend(result['paths'])
            disp_number = int(np.interp(pol_nr, [0, geo_len], [0, 100]))
            if old_disp_number < disp_number <= 100:
                self.app.proc_container.update_view_text(' %d%%' % disp_number)
                old_disp_number = disp_number
        if not has_geometry:
            self.app.log.debug("The tools does not have a suitable geometry for milling.")
            return
        return [g for g in total_geometry if g and not g.is_empty]

    def on_generate_cnc_from_geo(self):
        self.app.log.debug("Generating CNCJob from Geometry ...")

        # a new dict: a job that still runs in the worker keeps reading its own tools
        self.sel_tools = {}

        self.obj_name = self.ui.object_combo.currentText()

        # Get source object.
        try:
            self.target_obj = self.app.collection.get_by_name(self.obj_name)
        except Exception as e:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not retrieve object"), str(self.obj_name)))
            return "Could not retrieve object: %s with error: %s" % (self.obj_name, str(e))

        if self.target_obj is None:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Object not found"), str(self.obj_name)))
            return

        try:
            if self.target_obj.special_group:
                msg = '[WARNING_NOTCL] %s %s %s.' % \
                      (
                          _("This Geometry can't be processed because it is"),
                          str(self.target_obj.special_group),
                          _("Geometry")
                      )
                self.app.inform.emit(msg)
                return
        except AttributeError:
            pass

        # test to see if we have tools available in the tool table
        if self.ui.tools_table_mill_geo.selectedItems():
            # Execute in visible row order, including any explicit user reordering.
            rows = sorted(set(x.row() for x in self.ui.tools_table_mill_geo.selectedItems()))
            for row in rows:
                tooluid = int(self.ui.tools_table_mill_geo.item(row, 3).text())

                for tooluid_key, tooluid_value in self.target_obj.tools.items():
                    if int(tooluid_key) == tooluid:
                        self.sel_tools.update({
                            tooluid: deepcopy_keep_geometry(tooluid_value)
                        })

            self.generate_cnc_job_handler()
            # self.ui.tools_table_mill_geo.clearSelection()

        elif self.ui.tools_table_mill_geo.rowCount() == 1:
            tooluid = int(self.ui.tools_table_mill_geo.item(0, 3).text())

            for tooluid_key, tooluid_value in self.target_obj.tools.items():
                if int(tooluid_key) == tooluid:
                    self.sel_tools.update({
                        tooluid: deepcopy_keep_geometry(tooluid_value)
                    })
            self.generate_cnc_job_handler()
            # self.ui.tools_table_mill_geo.clearSelection()
        else:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Failed. No tool selected in the tool table ..."))

        # for tooluid_key in list(self.sel_tools.keys()):
        #     # Tooldia update
        #     tooldia_val = self.app.dec_format(
        #         float(self.sel_tools[tooluid_key]['data']['tools_mill_tooldia']), self.decimals)
        #     print(tooldia_val)

    def generate_cnc_job_handler(self, geo_obj=None, outname=None, tools_dict=None, tools_in_use=None,
                                 seg_x=None, seg_y=None, toolchange=None, plot=True, use_thread=True,
                                 disable_offset=False, from_tcl=False):
        """
        Creates a multi-tool CNCJob out of this Geometry object.
        The actual work is done by the target CNCJobObject object's
        `geometry_tool_gcode_gen()` method.

        :param geo_obj:         a Geometry object that is used as the parameter for this function
        :param toolchange:
        :param outname:
        :param tools_dict:      a dictionary that holds the whole data needed to create the Gcode
                                (including the solid_geometry)
        :param tools_in_use:    the tools that are used, needed by some preprocessors
        :type  tools_in_use     list of lists, each list in the list is made out of row elements of tools table from GUI
        :param seg_x:            number of segments on the X axis, for auto-levelling
        :param seg_y:            number of segments on the Y axis, for auto-levelling
        :param plot:            if True the generated object will be plotted; if False will not be plotted
        :param use_thread:      if True use threading
        :param disable_offset:  If True then the set offset for each tool will not be used
        :param from_tcl:        If True then the method is called by a Tcl command which does not use the UI
        :return:                None
        """

        self.app.log.debug("ToolMilling.generate_cnc_job_handler()")
        context = self._capture_cnc_job_context(
            geo_obj, outname, tools_dict, seg_x, seg_y, toolchange, disable_offset, from_tcl)
        if context is None:
            return 'fail'
        return self._submit_cnc_job_creation(context, plot, use_thread)

    def _form_tool_data(self, obj, tooluid):
        """
        The tool data that the form shows. For a Geometry made by an older app version it is a copy with the missing
        options resolved as the CNC job resolves them; the tool data of the object is not changed.
        """
        tool = obj.tools[tooluid]
        if getattr(obj, 'kind', None) != 'geometry':
            return tool['data']
        tool = dict(tool, data=dict(tool['data']))
        # the CNC job gives the warning for a saved preprocessor that is not available
        self._complete_milling_tool_data({tooluid: tool}, tool_pp_used=False, warn=False)
        return tool['data']

    def _complete_milling_tool_data(self, tools_dict, tool_pp_used, warn=True, excellon=False):
        """Resolve missing legacy settings before the CNC job reads the tool data."""
        missing_pp = set()
        for tool in tools_dict.values():
            data = tool['data']
            if excellon:
                for key in GEOMETRY_DEPTH_KEYS:
                    data.pop(key, None)
            # only an old Excellon milling record (it holds the Overlap) is a Pocket record; checked before the
            # loop fills the keys. A record without the Overlap is a new tool and gets the application option.
            old_record = 'tools_mill_milling_overlap' in data
            # a strategy derived from the legacy checkbox only: an explicit strategy (also under its old key) is kept
            legacy_depth = 'tools_mill_depth_strategy' not in data and 'depth_strategy' not in data and \
                ('tools_mill_multidepth' in data or 'multidepth' in data)
            for key in list(self.app.options):
                if not key.startswith('tools_mill_') or key in data:
                    continue
                if excellon and key in GEOMETRY_DEPTH_KEYS:
                    continue
                found, value = legacy_mill_value(tool, key)
                if found and key == 'tools_mill_ppname_g' and value not in self.app.preprocessors:
                    # a saved preprocessor that this app does not have (deleted, or a user preprocessor that is not
                    # installed) counts as absent
                    found = False
                    if warn and value not in missing_pp:
                        missing_pp.add(value)
                        self.app.log.warning("ToolMilling: the saved preprocessor %s is not available" % str(value))
                        if tool_pp_used:
                            self.app.inform.emit('[WARNING_NOTCL] %s: %s' % (
                                _("The saved preprocessor is not available, the one from Preferences is used"), value))
                if key == 'tools_mill_milling_method' and not found and old_record:
                    # an old record without a cut method is a legacy Excellon milling record of the clearing workflow
                    data[key] = 'pocket'
                else:
                    data[key] = value if found else deepcopy(app_option(self.app, key))
            if not excellon and legacy_depth and data.get('tools_mill_depth_strategy') == 'multi':
                # a legacy Multi-Depth record with a zero step cuts in one pass, as it always did: keep the
                # checkbox record (no explicit strategy) so the job does not reject the zero step
                try:
                    step = float(data['tools_mill_depthperpass'])
                except (KeyError, TypeError, ValueError):
                    step = None
                if step == 0:
                    data.pop('tools_mill_depth_strategy', None)

    def _capture_cnc_job_context(self, geo_obj, outname, tools_dict, seg_x, seg_y,
                                 toolchange, disable_offset, from_tcl):
        """Resolve GUI inputs on the submitting thread; keep the caller's tool storage shared."""

        geo_obj = geo_obj if geo_obj is not None else self.target_obj
        source_obj = self.target_obj if isinstance(geo_obj, HybridGeoExc) else geo_obj

        # use the name of the first tool selected in self.tools_table_mill_geo which has the diameter passed as tool_dia
        outname = "%s_%s" % (geo_obj.obj_options["name"], 'cnc') if outname is None else outname

        tools_dict = self.sel_tools if tools_dict is None else tools_dict
        # Tcl jobs can reach this entry without opening the plugin. Multi-geometry plugin jobs use the form's
        # preprocessor, so only warn here when the resolved tool preprocessor will be used.
        excellon = isinstance(geo_obj, HybridGeoExc) or getattr(source_obj, 'kind', None) == 'excellon'
        self._complete_milling_tool_data(tools_dict, tool_pp_used=from_tcl, excellon=excellon)
        if not self._tool_settings_allow_a_job(tools_dict, excellon=excellon):
            return None

        if not geo_obj.tools:
            seg_x = seg_x if seg_x is not None else float(geo_obj.obj_options['seg_x'])
            seg_y = seg_y if seg_y is not None else float(geo_obj.obj_options['seg_y'])
        else:
            tools_list = list(geo_obj.tools.keys())
            # the seg_x and seg_y values are the same for all tools os we just take the values from the first tool
            sel_tool = tools_list[0]
            data_dict = geo_obj.tools[sel_tool]['data']
            try:
                seg_x = data_dict['seg_x']
            except KeyError:
                try:
                    seg_x = data_dict['geometry_seg_x']
                except KeyError:
                    try:
                        seg_x = geo_obj.obj_options['seg_x']
                    except KeyError:
                        seg_x = app_option(self.app, 'geometry_seg_x')
            try:
                seg_y = data_dict['seg_y']
            except KeyError:
                try:
                    seg_y = data_dict['geometry_seg_y']
                except KeyError:
                    try:
                        seg_y = geo_obj.obj_options['seg_y']
                    except KeyError:
                        seg_y = app_option(self.app, 'geometry_seg_y')

        try:
            xmin = geo_obj.obj_options['xmin']
            ymin = geo_obj.obj_options['ymin']
            xmax = geo_obj.obj_options['xmax']
            ymax = geo_obj.obj_options['ymax']
        except Exception as e:
            self.app.log.exception("FlatCAMObj.GeometryObject.mtool_gen_cncjob() --> %s\n" % str(e))

            msg = '[ERROR] %s' % _("An internal error has occurred. See shell.\n")
            msg += '%s' % str(e)
            msg += traceback.format_exc()
            self.app.inform.emit(msg)
            return

        options = {}
        for key in ('tools_mill_spindledir', 'cncjob_coords_decimals', 'cncjob_fr_decimals',
                    'global_tolerance', 'tools_mill_toolchange', 'tools_mill_area_exclusion'):
            options[key] = app_option(self.app, key)

        if toolchange is None:
            toolchange = options['tools_mill_toolchange'] if from_tcl else self.ui.toolchange_cb.get_value()
        # ATC: 2 different cutters of the job with one ATC number would cut with the wrong cutter. The tools of the job
        # (Geometry, the milling bits of an Excellon, Photo Carve, the Tcl commands) are all the tools of tools_dict.
        if atc_job_refused(self.app, tools_dict, toolchange=bool(toolchange)):
            return None
        overrides = {}
        if not from_tcl:
            # not the custom offset: the form shows only the value of the selected row, each tool keeps its own value
            fields = {
                'tools_mill_toolchangez': 'toolchangez_entry',
                'tools_mill_toolchangexy': 'toolchangexy_entry',
                'tools_mill_endz': 'endz_entry', 'tools_mill_endxy': 'endxy_entry',
                'tools_mill_z_p_depth': 'pdepth_entry', 'tools_mill_feedrate_probe': 'feedrate_probe_entry',
                'tools_mill_probe_plate': 'probe_plate_entry',
                'tools_mill_area_exclusion': 'exclusion_cb', 'tools_mill_area_shape': 'area_shape_radio',
                'tools_mill_area_strategy': 'strategy_radio', 'tools_mill_area_overz': 'over_z_entry',
                'tools_mill_ppname_g': 'pp_geo_name_cb'}
            for key, widget in fields.items():
                try:
                    overrides[key] = deepcopy(getattr(self.ui, widget).get_value())
                except AttributeError:
                    overrides[key] = False if key == 'tools_mill_area_exclusion' else deepcopy(
                        app_option(self.app, key))

        # the machine facts of the active Machine Profile win over the form and the options (a job-local copy)
        kind = 'photocarve' if geo_obj.obj_options.get('photocarve') else 'mill'
        profile = active_profile_of(self.app)
        overrides = resolve_job_facts(kind, overrides, profile, self.units)
        machine_profile = job_provenance(kind, profile, self.app.options.get)

        return {
            'machine_profile': machine_profile,
            'permanent_areas': permanent_areas(profile, self.units),
            'geo_obj': geo_obj, 'source_obj': source_obj, 'outname': outname, 'tools_dict': tools_dict,
            'used_tools': list(tools_dict), 'excellon': excellon,
            'bounds': {'xmin': xmin, 'ymin': ymin, 'xmax': xmax, 'ymax': ymax},
            'seg_x': seg_x, 'seg_y': seg_y, 'toolchange': toolchange,
            'disable_offset': disable_offset, 'from_tcl': from_tcl,
            'overrides': overrides, 'options': options, 'decimals': self.decimals,
            'units': self.app.options.get('units', 'MM'),
            'source_options': source_options(geo_obj),
            'geo_options': self._job_wide_settings(geo_obj, tools_dict)}

    def _tool_settings_allow_a_job(self, tools_dict, excellon=False):
        """Tell the warnings about the tools (once each); False (with the error) when a tool can not make a job."""
        told = set()
        allowed = True
        for uid, tool in tools_dict.items():
            data = tool['data']
            for level, __, message in tool_setting_problems(data, generation=True, excellon=excellon):
                if level == 'error':
                    allowed = False
                    self.app.inform.emit('[ERROR_NOTCL] %s (%s %s: %s)' % (
                        message, _("tool"), uid,
                        data.get('tools_mill_tooldia', data.get('tools_mill_milling_dia'))))
                elif message not in told:
                    told.add(message)
                    self.app.inform.emit('[WARNING_NOTCL] %s' % message)
        return allowed

    def _job_wide_settings(self, geo_obj, tools_dict):
        """
        The probe depth, the probe plate thickness, the probe feed rate and the path optimization of the job: the value of the object; an
        object made by an older version has none, so the first tool that has it, then the application options.
        """
        settings = {}
        for key in ('tools_mill_z_p_depth', 'tools_mill_probe_plate', 'tools_mill_feedrate_probe',
                    'tools_mill_optimization_type'):
            if key in geo_obj.obj_options:
                settings[key] = geo_obj.obj_options[key]
                continue
            tool_values = [tool['data'][key] for tool in tools_dict.values() if key in tool['data']]
            settings[key] = tool_values[0] if tool_values else app_option(self.app, key)
        return settings

    def _custom_offset(self, app_obj, value):
        """The custom offset as a number; None (with the message) when it is not a number or it is zero."""
        try:
            offset = float(str(value).replace(',', '.'))
        except ValueError:
            app_obj.inform.emit('[ERROR_NOTCL] %s' % _("Wrong value format entered, use a number."))
            return None
        if not offset:
            app_obj.inform.emit('[WARNING] %s' % _("Tool Offset is selected in Tool Table but no value is provided.\n"
                                                   "Add a Tool Offset or change the Offset Type."))
            return None
        return offset

    def _initialize_cnc_job(self, new_cncjob_obj, app_obj, context):
        self.app.log.debug("Creating a CNCJob out of Geometry")
        assert new_cncjob_obj.kind == 'cncjob', "Initializer expected a CNCJobObject, got %s" % type(new_cncjob_obj)
        geo_obj, tools_dict = context['geo_obj'], context['tools_dict']
        new_cncjob_obj.obj_options.update(context['bounds'])
        new_cncjob_obj.obj_options.update(context['source_options'])
        if context.get('machine_profile'):
            new_cncjob_obj.obj_options['machine_profile'] = context['machine_profile']
            new_cncjob_obj.apply_machine_profile()
        new_cncjob_obj.permanent_areas = context.get('permanent_areas') or []
        new_cncjob_obj.tools.clear()
        new_cncjob_obj.mill_excellon = context['excellon']
        new_cncjob_obj.seg_x = context['seg_x']
        new_cncjob_obj.seg_y = context['seg_y']
        new_cncjob_obj.z_p_depth = float(context['geo_options']['tools_mill_z_p_depth'])
        new_cncjob_obj.probe_plate = float(context['geo_options'].get('tools_mill_probe_plate', 0.0))
        new_cncjob_obj.feedrate_probe = float(context['geo_options']['tools_mill_feedrate_probe'])

        if not geo_obj.solid_geometry:
            if all(tool['solid_geometry'] is None for tool in geo_obj.tools.values()):
                app_obj.inform.emit('[ERROR_NOTCL] %s...' % _('Cancelled. Empty file, it has no geometry'))
                return 'fail'
        new_cncjob_obj.tools.update(tools_dict)
        used_tools = context['used_tools']
        new_cncjob_obj.used_tools = used_tools
        total_gcode = ''
        # where the tool is when the next one starts: the end of the cuts of the previous tool
        previous_end = (0, 0)
        for tool_uid_key in used_tools:
            data = tools_dict[tool_uid_key]['data']
            # the tool record of the job: its own data (the diameter and the offset change), the rest is shared
            dia_cnc_dict = dict(tools_dict[tool_uid_key], data=dict(data))
            tooldia_val = table_diameter(mill_tool_diameter(tools_dict[tool_uid_key]),
                                         units=context['units'], decimals=context['decimals'])
            dia_cnc_dict['data']['tools_mill_tooldia'] = tooldia_val
            data.setdefault('tools_mill_optimization_type', context['geo_options']['tools_mill_optimization_type'])

            if data['tools_mill_job_type'] == 3:   # Polishing
                self.app.log.debug("Painting the polished area ...")
                margin = data['tools_mill_polish_margin']
                overlap = data['tools_mill_polish_overlap'] / 100
                paint_method = data['tools_mill_polish_method']
                bounds = context['bounds']
                bbox = MillingGen.polishing_area(bounds, margin, make_box=box)
                try:
                    if self.app.abort_flag:
                        raise grace
                    paint_geo = MillingGen.polishing_geometry(
                        bbox, tooldia_val,
                        object_circle_steps(self.app.options, 'geometry', tooldia_val / 2, context['units']),
                        overlap, paint_method,
                        self.clear_polygon_shrink, self.clear_polygon_seed, self.clear_polygon_lines)
                    if paint_geo is None:
                        self.app.inform.emit('[ERROR_NOTCL] %s' % _('Geometry could not be painted completely'))
                        return 'fail'
                except grace:
                    return "fail"
                except Exception as ero:
                    self.app.log.error("Could not Paint the polygons. %s" % str(ero))
                    mssg = '[ERROR] %s\n%s' % (_("Could not do Paint. Try a different combination of parameters. "
                                                 "Or a different method of Paint"), str(ero))
                    self.app.inform.emit(mssg)
                    return 'fail'
                tools_dict[tool_uid_key]['solid_geometry'] = paint_geo
                self.app.log.debug("Finished painting the polished area ...")

            # Keep the original shared-storage updates after the per-tool copy and polishing.
            data.update(context['overrides'])
            dia_cnc_dict['data'].update(context['overrides'])
            offset_type = dia_cnc_dict['data']['tools_mill_offset_type']
            tool_offset = MillingGen.milling_offset(offset_type, tooldia_val, 0.0)
            if offset_type == 3:
                offset_value = self._custom_offset(app_obj, data['tools_mill_offset_value'])
                if offset_value is None:
                    return 'fail'
                tool_offset = MillingGen.milling_offset(offset_type, tooldia_val, offset_value)
            if context['disable_offset'] is True:
                tool_offset = 0.0
            # the Isolation plugin and the Tcl isolate command mark their generated paths as an already offset centerline.
            # The tools_iso_* keys and the informative job type are not markers: every Milling tool can carry them.
            if data.get('tools_iso_centerline') is True:
                tool_offset = 0.0
            dia_cnc_dict['data']['tools_mill_offset_value'] = tool_offset
            data['tools_mill_offset_value'] = tool_offset
            # the geometry the G-code is made from (the painted one for a polishing job)
            tool_solid_geometry = tools_dict[tool_uid_key]['solid_geometry']
            new_cncjob_obj.coords_decimals = context['options']['cncjob_coords_decimals']
            new_cncjob_obj.fr_decimals = context['options']['cncjob_fr_decimals']
            new_cncjob_obj.obj_options['tooldia'] = tooldia_val
            new_cncjob_obj.obj_options['type'] = 'Geometry'
            new_cncjob_obj.obj_options['tool_dia'] = tooldia_val
            tol = float(context['options']['global_tolerance'])
            metric_vertices = context.get('excellon_metric_vertices', {}).get(tool_uid_key)
            first_pt = previous_end
            if context['toolchange'] and tool_uid_key != used_tools[0] \
                    and not external_atc_xy(self.app, data.get('tools_mill_ppname_g')):
                # the toolchange moves the tool to the toolchange position; with external ATC XY the machine
                # positions XY itself at the change, so the travel starts where the previous tool ended
                first_pt = MillingGen.xy_pair(data.get('tools_mill_toolchangexy')) or previous_end
            new_cncjob_obj.excellon_metric_vertices = metric_vertices
            try:
                gen = new_cncjob_obj.geometry_tool_gcode_gen(
                    tool_uid_key, tools_dict, first_pt=first_pt, last_pt=data['tools_mill_endxy'],
                    tolerance=tol, is_first=tool_uid_key == used_tools[0],
                    is_last=tool_uid_key == used_tools[-1], toolchange=context['toolchange'],
                    use_ui=not context['from_tcl'])
            finally:
                new_cncjob_obj.excellon_metric_vertices = None
            if gen == 'fail':
                self.app.log.debug("ToolMilling.generate_cnc_job_handler() --> "
                                   "Failed to generate GCode for tool: %s" % tool_uid_key)
                return 'fail'
            res, start_gcode = gen
            dia_cnc_dict['gcode'] = res
            total_gcode += res
            if start_gcode != '':
                new_cncjob_obj.gc_start = start_gcode
            app_obj.inform.emit('[success] %s' % _("G-Code parsing in progress..."))
            parsed = new_cncjob_obj.gcode_parse(tool_data=data)
            # the job keeps this list as its own parsed G-code until the next tool; the tool gets a list of its own
            dia_cnc_dict['gcode_parsed'] = list(parsed) if isinstance(parsed, list) else parsed
            previous_end = MillingGen.parsed_end_point(parsed) or previous_end
            app_obj.inform.emit('[success] %s' % _("G-Code parsing finished..."))
            dia_cnc_dict['solid_geometry'] = deepcopy_keep_geometry(tool_solid_geometry)
            app_obj.inform.emit('[success] %s...' % _("Finished G-Code processing"))
            new_cncjob_obj.tools[tool_uid_key] = dia_cnc_dict
        new_cncjob_obj.source_file = total_gcode

    def _submit_cnc_job_creation(self, context, plot, use_thread):
        initializer = self._initialize_cnc_job
        if context['geo_obj'].obj_options.get('photocarve'):
            from appPlugins.ToolPhotoCarve.PhotoCarveGcode import make_photocarve_cncjob
            initializer = make_photocarve_cncjob
        # the different cutters of a job without a tool change
        job_cutters = []

        def job_init(new_cncjob_obj, app_obj):
            # work that belongs to the job (the paths of an Excellon): done here, in the thread of the job
            prepare = context.get('prepare')
            if prepare is not None and prepare(context) == 'fail':
                return 'fail'
            result = initializer(new_cncjob_obj, app_obj, context)
            if result != 'fail' and not context['toolchange']:
                # the tools that the job really has: the Excellon tools without paths are left out by now
                job_cutters.extend(dict.fromkeys(cutter(tool) for tool in new_cncjob_obj.tools.values()))
            return result

        def job_created():
            self.app.inform.emit('[success] %s: %s' % (_("CNCjob created"), context['outname']))
            # after the success message, which would replace it on the status bar
            if len(job_cutters) > 1:
                self._warn_no_toolchange(job_cutters, context['units'], context['from_tcl'])

        def create_job():
            return self.new_object("cncjob", context['outname'], job_init,
                                   source=context['source_obj'], from_tcl=context['from_tcl'],
                                   plot=plot, autoselected=True)

        if use_thread:
            def job_thread(a_obj):
                with self.app.proc_container.new('%s...' % _("Generating")):
                    ret_value = create_job()
                if ret_value != 'fail':
                    job_created()

            self.app.collection.promise(context['outname'])
            self.app.worker_task.emit({'fcn': job_thread, 'params': [self.app]})
        else:
            ret_val = create_job()
            if ret_val != 'fail':
                job_created()
            return 'fail' if ret_val == 'fail' or ret_val is False else None

    def _warn_no_toolchange(self, job_cutters, units, from_tcl):
        """
        Warn that a job has different cutters but no tool change: nothing stops the program between them.

        :param job_cutters: the different cutters of the job (values of appCommon.atc.cutter())
        :param units:       the units of the job
        :param from_tcl:    True: show the warning in the Tcl Shell too
        """
        text = _("This job uses different tools (%s: %s) without a tool change. The program does not stop between them: "
                 "all the paths are cut with the first tool.") % (
            units, ', '.join(cutter_text(value) for value in job_cutters))
        self.app.log.warning(text)
        if from_tcl:
            # no request to open the Messages dock: it would cover the Tcl Shell
            self.app.inform.emit('[WARNING_NOTCL] %s' % text)
            self.app.shell.tcl_warning_signal.emit(text)
        else:
            self.app.inform.emit('[WARNING] %s' % text)

    def on_pp_changed(self):
        current_pp = self.ui.pp_geo_name_cb.get_value()
        self.ui.on_pp_changed(current_pp, self.ui.level.isChecked())
        if self.target_obj and self.target_obj.obj_options.get('photocarve'):
            self.set_photocarve_ui()
        self._update_cut_method_visibility()

    def on_plot_cb_click(self):
        self.target_obj.plot()

        self.ui_disconnect()
        cb_flag = self.ui.plot_cb.isChecked()
        for row in range(self.ui.tools_table_mill_geo.rowCount()):
            table_cb = self.ui.tools_table_mill_geo.cellWidget(row, 4)
            if cb_flag:
                table_cb.setChecked(True)
            else:
                table_cb.setChecked(False)
        self.ui_connect()

    def on_plot_cb_click_table(self):
        table = self.ui.tools_table_mill_geo
        self.ui_disconnect()
        try:
            # the table row of each tool, found once
            uid_rows = {}
            for row in range(table.rowCount()):
                uid_item = table.item(row, 3)
                if uid_item is not None:
                    uid_rows[int(uid_item.text())] = row

            self.target_obj.shapes.clear(update=True)

            for tooluid_key in self.target_obj.tools:
                row = uid_rows.get(int(tooluid_key))
                if row is None:
                    continue
                plot_cb = table.cellWidget(row, 4)
                if plot_cb is None or not plot_cb.isChecked():
                    continue

                tool = self.target_obj.tools[tooluid_key]
                try:
                    color = tool['data']['override_color']
                    self.target_obj.plot_element(element=tool['solid_geometry'], visible=True, color=color)
                except KeyError:
                    self.target_obj.plot_element(element=tool['solid_geometry'], visible=True)
            self.target_obj.shapes.redraw()
        finally:
            self.ui_connect()

    def on_key_press(self, event):
        # modifiers = QtWidgets.QApplication.keyboardModifiers()

        # events out of the self.app.collection view (it's about Project Tab) are of type int
        if isinstance(event, int):
            key = event
        # events from the GUI are of type QKeyEvent
        elif isinstance(event, QtGui.QKeyEvent):
            key = event.key()

        # events from Vispy are of type KeyEvent
        else:
            key = event.key

        if key == QtCore.Qt.Key.Key_Escape or key == 'Escape':
            self.points = []
            self.poly_drawn = False
            self.delete_moving_selection_shape()
            self.delete_tool_selection_shape()

    def on_add_area_click(self):
        shape_button = self.ui.area_shape_radio
        overz_button = self.ui.over_z_entry
        strategy_radio = self.ui.strategy_radio
        cnc_button = self.ui.generate_cnc_button
        solid_geo = self.target_obj.solid_geometry
        obj_type = self.target_obj.kind

        self.app.exc_areas.on_add_area_click(
            shape_button=shape_button, overz_button=overz_button, cnc_button=cnc_button, strategy_radio=strategy_radio,
            solid_geo=solid_geo, obj_type=obj_type)

    def on_clear_area_click(self):
        if not self.app.exc_areas.exclusion_areas_storage:
            self.app.inform.emit("[WARNING_NOTCL] %s" % _("Delete failed. There are no exclusion areas to delete."))
            return

        self.app.exc_areas.on_clear_area_click()
        self.app.exc_areas.e_shape_modified.emit()

    def on_delete_sel_areas(self):
        sel_model = self.ui.exclusion_table.selectionModel()
        sel_indexes = sel_model.selectedIndexes()

        # it will iterate over all indexes which means all items in all columns too, but I'm interested only on rows
        # so the duplicate rows will not be added
        sel_rows = set()
        for idx in sel_indexes:
            sel_rows.add(idx.row())

        if not sel_rows:
            self.app.inform.emit("[WARNING_NOTCL] %s" % _("Delete failed. Nothing is selected."))
            return

        self.app.exc_areas.delete_sel_shapes(idxs=list(sel_rows))
        self.app.exc_areas.e_shape_modified.emit()

    def on_copy_exclusion_area_coords(self):
        sel_model = self.ui.exclusion_table.selectionModel()
        sel_indexes = sel_model.selectedIndexes()

        # it will iterate over all indexes which means all items in all columns too, but I'm interested only on rows
        # so the duplicate rows will not be added
        sel_rows = set()
        for idx in sel_indexes:
            sel_rows.add(idx.row())

        if len(sel_rows) != 1:
            self.app.inform.emit("[WARNING_NOTCL] %s" % _("Only one selected row is allowed."))
            return

        row_idx = list(sel_rows)[0]
        poly = self.app.exc_areas.exclusion_areas_storage[row_idx]['shape']
        poly_coords = list(poly.exterior.coords)

        self.app.clipboard.setText(str(poly_coords))
        self.app.inform.emit('[success] %s' % _("Copied to clipboard."))

    def draw_sel_shape(self):
        sel_model = self.ui.exclusion_table.selectionModel()
        sel_indexes = sel_model.selectedIndexes()

        # it will iterate over all indexes which means all items in all columns too, but I'm interested only on rows
        sel_rows = set()
        for idx in sel_indexes:
            sel_rows.add(idx.row())

        self.delete_sel_shape()

        face = app_option(self.app, 'global_sel_fill')[:-2] \
            + str(hex(int(0.2 * 255)))[2:]
        outline = app_option(self.app, 'global_sel_line')[:-2] \
            + str(hex(int(0.8 * 255)))[2:]

        for row in sel_rows:
            sel_rect = self.app.exc_areas.exclusion_areas_storage[row]['shape']
            self.app.sel_shapes.add(sel_rect, color=outline, face_color=face, update=True, layer=0, tolerance=None)
        self.app.sel_shapes.redraw()

    def clear_selection(self):
        self.app.delete_selection_shape()
        # self.ui.exclusion_table.clearSelection()

    def delete_sel_shape(self):
        self.app.delete_selection_shape()

    def update_exclusion_table(self):
        self.exclusion_area_cb_is_checked = True if self.ui.exclusion_cb.isChecked() else False

        self.build_ui()
        self.ui.exclusion_cb.set_value(self.exclusion_area_cb_is_checked)

    def on_strategy(self, val):
        if val == 'around':
            self.ui.over_z_label.setDisabled(True)
            self.ui.over_z_entry.setDisabled(True)
        else:
            self.ui.over_z_label.setDisabled(False)
            self.ui.over_z_entry.setDisabled(False)

    def exclusion_table_toggle_all(self):
        """
        will toggle the selection of all rows in Exclusion Areas table

        :return:
        """
        sel_model = self.ui.exclusion_table.selectionModel()
        sel_indexes = sel_model.selectedIndexes()

        # it will iterate over all indexes which means all items in all columns too, but I'm interested only on rows
        sel_rows = set()
        for idx in sel_indexes:
            sel_rows.add(idx.row())

        if sel_rows:
            self.ui.exclusion_table.clearSelection()
            self.delete_sel_shape()
        else:
            self.ui.exclusion_table.selectAll()
            self.draw_sel_shape()

    def on_exclusion_table_overz(self, current_item):
        self.ui_disconnect()
        try:
            self._exclusion_table_overz(current_item)
        finally:
            self.ui_connect()

    def _exclusion_table_overz(self, current_item):
        current_row = current_item.row()
        try:
            d = float(self.ui.exclusion_table.item(current_row, 3).text())
        except ValueError:
            # try to convert comma to decimal point. if it's still not working error message and return
            try:
                d = float(self.ui.exclusion_table.item(current_row, 3).text().replace(',', '.'))
            except ValueError:
                self.app.inform.emit('[ERROR_NOTCL] %s' % _("Wrong value format entered, use a number."))
                return
        except AttributeError:
            return

        overz = self.app.dec_format(d, self.decimals)
        idx = int(self.ui.exclusion_table.item(current_row, 0).text())

        for area_dict in self.app.exc_areas.exclusion_areas_storage:
            if area_dict['idx'] == idx:
                area_dict['overz'] = overz

        self.app.inform.emit('[success] %s' % _("Value edited in Exclusion Table."))
        self.build_ui_sig.emit()

    def on_exclusion_table_strategy(self):
        cw = self.sender()
        self.ui_disconnect()
        try:
            cw_index = self.ui.exclusion_table.indexAt(cw.pos())
            cw_row = cw_index.row()
            idx = int(self.ui.exclusion_table.item(cw_row, 0).text())

            for area_dict in self.app.exc_areas.exclusion_areas_storage:
                if area_dict['idx'] == idx:
                    strategy = self.ui.exclusion_table.cellWidget(cw_row, 2).currentIndex()
                    area_dict['strategy'] = "around" if strategy == 0 else 'overz'

            self.app.inform.emit('[success] %s' % _("Value edited in Exclusion Table."))
        finally:
            self.ui_connect()
        self.build_ui_sig.emit()

    def reset_fields(self):
        self.ui.object_combo.setRootModelIndex(self.app.collection.index(0, 0, QtCore.QModelIndex()))
