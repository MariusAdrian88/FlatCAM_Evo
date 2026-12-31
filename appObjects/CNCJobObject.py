# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# https://github.com/MariusAdrian88/FlatCAM_Evo            #
# Author: Juan Pablo Caram (c)                             #
# Date: 2/5/2014                                           #
# MIT Licence                                              #
# ##########################################################

# ##########################################################
# File modified by: Marius Stanciu                         #
# ##########################################################

from PyQt6 import QtCore, QtGui, QtWidgets

from appEditors.appTextEditor import AppTextEditor
from appObjects.AppObjectTemplate import FlatCAMObj, PropertiesPanelMixin, ObjectDeleted
from appGUI.GUIElements import FCFileSaveDialog, FCCheckBox, FCMessageBox, checkbox_column_width, FCTableCheckBox
from appGUI.ObjectUI import CNCObjectUI
from camlib import CNCjob, deepcopy_keep_geometry, text_preprocessor_name
from appParsers.DXF.writer import build_dxf

import os
import sys
import math
import re

from io import StringIO
from datetime import datetime as dt
from copy import deepcopy
from shapely import affinity, Point, LineString

from appHandlers.appHistory import history_of
from appParsers.ParseGCode import safe_comment_text
from appCommon.SafeEval import safe_eval
from appCommon.SourceProvenance import resolve_source
from appCommon.machine_profile.facts import active_profile_of, is_stale, mm_to_app_units
from appCommon.machine_profile.profile import RESERVED_NAME
from appCommon.machine_profile.records import ViolationKind
from appCommon.machine_profile.writer import FileGate, OutputRejected, gate_file_text
from appGUI.machine_profile_ui import report_gate
import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


def _profile_gate(job, text, uncorrected_source=None):
    """
    The Machine Profile check (and the correction) of a G-code file that the job is about to write (a FileGate).

    A job with a `machine_profile` record is corrected by it. An imported or edited job has unknown provenance: it is
    corrected only when `uncorrected_source` (or the answer stored in the job) is True.
    """
    name = job._app_option('global_machine_profile')
    if not name or name == RESERVED_NAME:
        return FileGate()
    dialect = text_preprocessor_name(job)
    folder = job._app_option('global_machine_profiles_folder') or ''
    unknown = job.edited_source_file or job.gcode_imported
    provenance = None if unknown else job.obj_options.get('machine_profile')
    if uncorrected_source is None:
        uncorrected_source = job.obj_options.get('uncorrected_source')
    return gate_file_text(name, folder, '' if folder else job.app.data_path, text, dialect, job.units, correct=True,
                          provenance=provenance, uncorrected_source=uncorrected_source,
                          decimals=job.coords_decimals)


def _ask_uncorrected_source(job):
    """The GUI asks once whether the G-code of a job of unknown origin is uncorrected; the answer stays in the job."""
    answer = QtWidgets.QMessageBox.question(
        None, _("Machine profile"),
        _("The G-code of this job has an unknown origin (imported or edited), so the machine profile does not know "
          "whether it is already corrected.\n\nIs it uncorrected G-code, as made for the design? Yes: the profile "
          "corrects it when the file is written. No: the file is written as it is."),
        QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
        QtWidgets.QMessageBox.StandardButton.No)
    job.obj_options['uncorrected_source'] = answer == QtWidgets.QMessageBox.StandardButton.Yes


def gcode_file_options(job, text, pp_name=None):
    """
    How to write a generated G-code file: the open() options and the text. CR LF is forced (on Linux and macOS, where
    the text mode writes LF) when the option cncjob_line_ending is on or the preprocessor of the job needs it. The text
    then has no CR LF of its own, so a line never ends with CR CR LF. "pp_name" names the preprocessor when the job
    does not (a solder paste job: pp_solderpaste_name).
    """
    pp = job.app.preprocessors.get(pp_name or text_preprocessor_name(job))
    if not (job._app_option('cncjob_line_ending') or (pp is not None and pp.windows_line_endings)):
        return {}, text
    text = text.replace('\r\n', '\n')
    return ({} if sys.platform == 'win32' else {'newline': '\r\n'}), text


def _warn_missing_preprocessor(job):
    """A saved job names a preprocessor that is not installed: tell which one, the default one is used."""
    names = [job.text_pp_name]
    for tool in (job.tools or {}).values():
        data = tool.get('data', {}) if isinstance(tool, dict) else {}
        names += [data.get(key) for key in ('tools_mill_ppname_g', 'tools_drill_ppname_e', 'ppname_e')]
    missing = next((name for name in names if name and name not in job.app.preprocessors), None)
    job.app.inform.emit('[WARNING_NOTCL] %s: %s. %s' % (
        _("Preprocessor not found"), missing or job.obj_options.get('name', ''),
        _("The default preprocessor is used.")))


class CNCJobObject(PropertiesPanelMixin, FlatCAMObj, CNCjob):
    """
    Represents G-Code.
    """
    # Dispatch metadata, read by AppObject, ObjectCollection and appPlotManager instead of kind chains.
    # status_color: color of the object name in the status bar message (None: no message).
    status_color = 'blue'
    # profile_check: the CheckResult of the last export under a machine profile (red moves in the plot)
    profile_check = None
    # profile_source_note: why the last export was not corrected (unknown provenance), None when it was or had no need
    profile_source_note = None
    # tool_option_prefix: extra application options (with this prefix) copied into obj_options on creation.
    tool_option_prefix = None
    # inherits_mill_options: the tools_mill_* and tools_* options are copied into obj_options on creation.
    inherits_mill_options = True
    # has_plot_colors: the object has user settable fill / outline plot colors.
    has_plot_colors = False
    # plot_default_fill_option / plot_default_line_option: option keys of the colors restored by "Default".
    plot_default_fill_option = None
    plot_default_line_option = None
    # alpha_fill_option: option key whose color alpha is the default alpha level.
    # default_alpha_level: fixed default alpha level when alpha_fill_option is None.
    alpha_fill_option = None
    default_alpha_level = None
    build_al_table_sig = QtCore.pyqtSignal()

    ui_type = CNCObjectUI

    def get_source_object(self):
        """Return the original clearing source if it is still in this project."""
        return resolve_source(self)

    def __init__(self, name, app, units="in", kind="generic", z_move=0.1,
                 feedrate=3.0, feedrate_rapid=3.0, z_cut=-0.002, tooldia=0.0,
                 spindlespeed=None):

        self.app = app
        self.app.log.debug("Creating CNCJob object...")

        self.decimals = self.app.decimals

        CNCjob.__init__(self, app=app, units=units, kind=kind, z_move=z_move,
                        feedrate=feedrate, feedrate_rapid=feedrate_rapid, z_cut=z_cut, tooldia=tooldia,
                        spindlespeed=spindlespeed, steps_per_circle=int(self._app_option("cncjob_steps_per_circle")))

        FlatCAMObj.__init__(self, name, app)

        self.kind = "cncjob"

        self.obj_options.update({
            "plot": True,
            "tooldia": 0.4 if str(self.app.app_units).upper() == 'MM' else 0.01575,  # 0.4mm in the app units
            # the units of the G-code text of an imported file ('' if the file says nothing)
            "gcode_units": '',
            "append": "",
            "prepend": "",
            "dwell": False,
            "dwelltime": 1,
            "type": 'Geometry',

            "cncjob_tooldia": self._app_option("cncjob_tooldia"),
            "cncjob_coords_type": self._app_option("cncjob_coords_type"),
            "cncjob_coords_decimals": self._app_option("cncjob_coords_decimals"),
            "cncjob_fr_decimals": self._app_option("cncjob_fr_decimals"),

            # bed square compensation
            "cncjob_bed_max_x": self._app_option("cncjob_bed_max_x"),
            "cncjob_bed_max_y": self._app_option("cncjob_bed_max_y"),
            "cncjob_bed_offset_x": self._app_option("cncjob_bed_offset_x"),
            "cncjob_bed_offset_y": self._app_option("cncjob_bed_offset_y"),
            "cncjob_bed_skew_x": self._app_option("cncjob_bed_skew_x"),
            "cncjob_bed_skew_y": self._app_option("cncjob_bed_skew_y"),

            "cncjob_steps_per_circle": 16,

            # "toolchange_macro": '',
            # "toolchange_macro_enable": False
            "tools_al_travel_z": self._app_option("tools_al_travel_z"),
            "tools_al_probe_depth": self._app_option("tools_al_probe_depth"),
            "tools_al_probe_fr": self._app_option("tools_al_probe_fr"),
            "tools_al_controller": self._app_option("tools_al_controller"),
            "tools_al_method": self._app_option("tools_al_method"),
            "tools_al_mode": self._app_option("tools_al_mode"),
            "tools_al_rows": self._app_option("tools_al_rows"),
            "tools_al_columns": self._app_option("tools_al_columns"),
        })

        '''
            When self.tools is an attribute of a CNCJob object created from a Geometry object.
            This is a dict of dictionaries. Each dict is associated with a tool present in the file. The key is the 
            diameter of the tools and the value is another dict that will hold the data under the following form:
               {tooldia:   {
                           'tooluid': 1,
                           'offset': 'Path',
                           'type_item': 'Rough',
                           'tool_type': 'C1',
                           'data': {} # a dict to hold the parameters
                           'gcode': "" # a string with the actual GCODE
                           'gcode_parsed': {} # dictionary holding the CNCJob geometry and type of geometry 
                           (cut or move)
                           'solid_geometry': []
                           },
                           ...
               }
            It is populated by the Milling plugin (Milling._initialize_cnc_job)
            BEWARE: I rely on the ordered nature of the Python 3.7 dictionary. Things might change ...
        '''

        '''
            When self.tools is an attribute of a CNCJob object created from a Geometry object.
            This is a dict of dictionaries. Each dict is associated with a tool present in the file. The key is the 
            diameter of the tools and the value is another dict that will hold the data under the following form:
              {tooldia:   {
                          'tool': int,
                          'nr_drills': int,
                          'nr_slots': int,
                          'offset': float,
                          'data': {},           a dict to hold the parameters
                          'gcode': "",          a string with the actual GCODE
                          'gcode_parsed': [],   list of dicts holding the CNCJob geometry and 
                                                type of geometry (cut or move)
                          'solid_geometry': [],
                          },
                          ...
              }
           It is populated in the ExcellonObject.on_create_cncjob_click() but actually 
           it's done in camlib.CNCJob.tcl_gcode_from_excellon_by_tool()
           BEWARE: I rely on the ordered nature of the Python 3.7 dictionary. Things might change ...
       '''
        self.tools = {}

        # the current tool that is used to generate GCode
        self.tool = None

        # flag to store if the CNCJob is part of a special group of CNCJob objects that can't be processed by the
        # default engine of FlatCAM. They generated by some of tools and are special cases of CNCJob objects.
        self.special_group = None

        self.coords_decimals = 4
        self.fr_decimals = 2

        self.annotations_dict = {}
        # (annotations_dict, key of the options) that made the text of self.annotation, None if it shows none
        # (see plot_annotations())
        self.annotations_shown = None

        self.text_col = self.app.plotcanvas.new_text_collection()
        self.text_col.declutter = self._app_option('cncjob_sparse_annotations', True)
        self.text_col.enabled = True
        self.annotation = self.app.plotcanvas.new_text_group(collection=self.text_col)

        self.gcode_editor_tab = None
        self.gcode_viewer_tab = None

        self.source_file = ''
        # the G-code as it was saved in the G-code Editor, '' when it was not changed there. While it is set, it is
        # the source_file: set_ui() (also for an opened project) does not make the G-code again from the tools
        self.edited_source_file = ''
        self.units_found = self.app.app_units

        self.prepend_snippet = ''
        self.append_snippet = ''
        # the state of the snippets checkbox, as a plain attribute: regenerate_source() runs in worker threads
        self.snippets_enabled = False
        self.gc_header = ''
        self.gc_start = ''
        self.gc_end = ''

        # it is possible that the user will process only a few tools not all in the parent object
        # here we store the used tools so the UI will build only those that were generated
        self.used_tools = []

        # True for a job made from a G-code file (File > Open G-Code): its text is the file, never regenerated
        self.gcode_imported = False
        # the encoding of that file: the file is written back with it
        self.gcode_encoding = 'utf-8'
        # True for a job made from an Excellon (the Milling plugin): the native reparse needs the Excellon parser
        self.mill_excellon = False

        # Attributes to be included in serialization
        # Always append to it because it carries contents
        # from predecessors.
        self.ser_attrs += [
            'obj_options', 'append_snippet', 'prepend_snippet', 'gc_header', 'gc_start',
            'used_tools', 'gcode_imported', 'gcode_encoding', 'edited_source_file', 'mill_excellon'
        ]

        # this is used, so we don't recreate the GCode for loaded objects in set_ui(), it is already there
        self.is_loaded_from_project = False

    def to_dict(self):
        d = super().to_dict()
        # constant for the previous release: it reads the programs of the tools only when it finds this key True
        d['multitool'] = True
        return d

    def from_dict(self, d):
        # Old single-tool projects store the program on the object, not in the tool.
        d = dict(d)
        if d.get('gcode_imported') and d.get('gcode') and not any(
                tool.get('gcode') for tool in (d.get('tools') or {}).values()):
            tools = {uid: dict(tool) for uid, tool in (d.get('tools') or {1: {}}).items()}
            tool = next(iter(tools.values()))
            tool['gcode'] = d['gcode']
            tool['gcode_parsed'] = tool.get('gcode_parsed') or d.get('gcode_parsed') or []
            tool['solid_geometry'] = tool.get('solid_geometry') or d.get('solid_geometry') or []
            tool.setdefault('data', {})
            tool.setdefault('tooldia', self.obj_options.get('tooldia', 0.0))
            d['tools'] = tools
        # a multi-tool job without tools but with a program on the object is a single-tool job
        if d.get('multitool') is False or (not d.get('tools') and (d.get('multitool') is not True or d.get('gcode'))):
            tools = d.get('tools') or {}
            tool = dict(tools.get(1) or tools.get('1') or next(iter(tools.values()), {}))
            tool['gcode'] = tool.get('gcode') or d.get('gcode', '')
            tool['gcode_parsed'] = tool.get('gcode_parsed') or d.get('gcode_parsed') or []
            tool['solid_geometry'] = (tool.get('solid_geometry') or d.get('solid_geometry') or
                                      [g['geom'] for g in tool['gcode_parsed']])
            saved = d.get('obj_options', d.get('options', {})) or {}
            options = dict(self.obj_options)
            options.update(saved)
            # only the saved options: the defaults of this app did not make the saved program
            data = {k: v for k, v in saved.items() if k.startswith(('tools_mill_', 'tools_drill_'))}
            data.update(tool.get('data') or {})
            # the preprocessor that made the program gives its header and footer
            data.setdefault('tools_mill_ppname_g', saved.get('ppname_g') or 'default')
            data.setdefault('tools_drill_ppname_e', saved.get('ppname_e') or 'default')
            tool['data'] = data
            tool.setdefault('tooldia', options.get('tooldia') or options.get('cncjob_tooldia', 0.0))
            d['tools'] = {1: tool}
            d['used_tools'] = [1]
        elif d.get('gcode') and d.get('tools') and not any(tool.get('gcode') for tool in d['tools'].values()):
            # an odd old file: the program is on the object and no tool holds a part of it
            tools = {uid: dict(tool) for uid, tool in d['tools'].items()}
            tool = next(iter(tools.values()))
            tool['gcode'] = d['gcode']
            tool['gcode_parsed'] = tool.get('gcode_parsed') or d.get('gcode_parsed') or []
            tool['solid_geometry'] = (tool.get('solid_geometry') or d.get('solid_geometry') or
                                      [g['geom'] for g in tool['gcode_parsed']])
            tool.setdefault('data', {})
            d['tools'] = tools
        # an empty multi-tool job can save no tools at all
        d['tools'] = d.get('tools') or {}
        d.pop('multitool', None)
        # the scan of the program text stays only if the text it was made from is still the text of the job
        cache = self._program_feature_cache
        try:
            super().from_dict(d)
        finally:
            self.restore_program_feature_cache(cache)
        keys = {str(uid): uid for uid in self.tools}
        selected = d.get('used_tools')
        self.used_tools = list(self.tools) if selected is None else list(dict.fromkeys(
            keys[str(uid)] for uid in selected if str(uid) in keys))
        if d.get('mill_excellon') is None:
            # an old helical Excellon job did not save the flag: its tool data marks it
            self.mill_excellon = any(
                isinstance(tool, dict) and isinstance(tool.get('data'), dict)
                and tool['data'].get('tools_mill_excellon_helical')
                and tool['data'].get('tools_mill_milling_method') == 'helical'
                for tool in (self.tools or {}).values())

    def build_ui(self):
        # during a project load the Properties tab is built for the selected object when the load ends
        if getattr(self, '_load_batch', None) is not None:
            return

        self.ui_disconnect()

        FlatCAMObj.build_ui(self)
        self.app.log.debug("CNCJobObject.build_ui()")

        self.units = self.app.app_units.upper()

        # if the FlatCAM object is Excellon don't build the CNC Tools Table but hide it
        self.ui.cnc_tools_table.hide()
        self.ui.exc_cnc_tools_table.hide()

        if self.obj_options['type'].lower() == 'geometry':
            self.build_cnc_tools_table()
            self.ui.cnc_tools_table.show()

        if self.obj_options['type'].lower() == 'excellon':
            try:
                self.build_excellon_cnc_tools()
            except Exception as err:
                self.app.log.exception("appObjects.CNCJobObject.build_ui -> %s" % str(err))
            self.ui.exc_cnc_tools_table.show()

        self.ui_connect()

    def _tool_dia(self, tool):
        """The diameter of a tool record; a tool without one (an old project) has the diameter of the job."""
        try:
            return float(tool['tooldia'])
        except (KeyError, TypeError, ValueError):
            return float(self.obj_options.get('tooldia') or 0.0)

    def build_cnc_tools_table(self):
        tool_idx = 0

        # reset the Tools Table
        self.ui.cnc_tools_table.setRowCount(0)

        # for the case when self.tools is empty: it can happen for old projects who stored the data elsewhere
        if not self.tools:
            self.ui.cnc_tools_table.setRowCount(1)
        else:
            n = len(self.used_tools)
            self.ui.cnc_tools_table.setRowCount(n)

        for dia_key, dia_value in self.tools.items():
            if dia_key in self.used_tools:
                tool_idx += 1
                row_no = tool_idx - 1

                t_id = QtWidgets.QTableWidgetItem('%d' % int(tool_idx))
                # id.setFlags(QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled)
                self.ui.cnc_tools_table.setItem(row_no, 0, t_id)  # Tool name/id

                # Make sure that the tool diameter when in MM is with no more than 2 decimals.
                # There are no tool bits in MM with more than 2 decimals diameter.
                # For INCH the decimals should be no more than 4. There are no tools under 10mils.

                dia_item = QtWidgets.QTableWidgetItem('%.*f' % (self.decimals, self._tool_dia(dia_value)))

                offset_txt = list(str(dia_value['data']['tools_mill_offset_value']))
                offset_txt[0] = offset_txt[0].upper()
                offset_item = QtWidgets.QTableWidgetItem(''.join(offset_txt))

                job_item_options = [_('Roughing'), _('Finishing'), _('Isolation'), _('Polishing')]
                tool_shape_options = ["C1", "C2", "C3", "C4", "B", "V", "L"]

                try:
                    job_item_txt = job_item_options[dia_value['data']['tools_mill_job_type']]
                except TypeError:
                    job_item_txt = dia_value['data']['tools_mill_job_type']
                job_item = QtWidgets.QTableWidgetItem(job_item_txt)

                try:
                    tool_shape_item_txt = tool_shape_options[dia_value['data']['tools_mill_tool_shape']]
                except TypeError:
                    tool_shape_item_txt = dia_value['data']['tools_mill_tool_shape']
                tool_shape_item = QtWidgets.QTableWidgetItem(tool_shape_item_txt)

                t_id.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
                dia_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
                offset_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
                job_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
                tool_shape_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)

                # hack so the checkbox stay centered in the table cell
                # used this:
                # https://stackoverflow.com/questions/32458111/pyqt-allign-checkbox-and-put-it-in-every-row
                # plot_item = QtWidgets.QWidget()
                # checkbox = FCCheckBox()
                # checkbox.setCheckState(QtCore.Qt.Checked)
                # qhboxlayout = QtWidgets.QHBoxLayout(plot_item)
                # qhboxlayout.addWidget(checkbox)
                # qhboxlayout.setAlignment(QtCore.Qt.AlignCenter)
                # qhboxlayout.setContentsMargins(0, 0, 0, 0)
                plot_item = FCTableCheckBox()
                tool_uid_item = QtWidgets.QTableWidgetItem(str(dia_key))
                if self.ui.plot_cb.isChecked():
                    plot_item.setChecked(True)

                self.ui.cnc_tools_table.setItem(row_no, 1, dia_item)  # Diameter
                self.ui.cnc_tools_table.setItem(row_no, 2, offset_item)  # Offset
                self.ui.cnc_tools_table.setItem(row_no, 3, job_item)  # Job Type
                self.ui.cnc_tools_table.setItem(row_no, 4, tool_shape_item)  # Tool Shape

                # ## REMEMBER: THIS COLUMN IS HIDDEN IN OBJECTUI.PY # ##
                self.ui.cnc_tools_table.setItem(row_no, 5, tool_uid_item)  # Tool unique ID)
                self.ui.cnc_tools_table.setCellWidget(row_no, 6, plot_item)

        # make the diameter column editable
        # for row in range(tool_idx):
        #     self.ui.cnc_tools_table.item(row, 1).setFlags(QtCore.Qt.ItemFlag.ItemIsSelectable |
        #                                                   QtCore.Qt.ItemFlag.ItemIsEnabled)

        for row in range(tool_idx):
            self.ui.cnc_tools_table.item(row, 0).setFlags(
                self.ui.cnc_tools_table.item(row, 0).flags() ^ QtCore.Qt.ItemFlag.ItemIsSelectable)

        self.ui.cnc_tools_table.resizeColumnsToContents()
        self.ui.cnc_tools_table.resizeRowsToContents()

        vertical_header = self.ui.cnc_tools_table.verticalHeader()
        # vertical_header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        vertical_header.hide()
        self.ui.cnc_tools_table.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        horizontal_header = self.ui.cnc_tools_table.horizontalHeader()
        horizontal_header.setMinimumSectionSize(10)
        horizontal_header.setDefaultSectionSize(70)
        horizontal_header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Fixed)
        horizontal_header.resizeSection(0, 20)
        horizontal_header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        horizontal_header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        horizontal_header.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        horizontal_header.setSectionResizeMode(4, QtWidgets.QHeaderView.ResizeMode.Fixed)
        horizontal_header.resizeSection(4, 40)
        horizontal_header.setSectionResizeMode(6, QtWidgets.QHeaderView.ResizeMode.Fixed)
        horizontal_header.resizeSection(6, checkbox_column_width())
        # horizontal_header.setStretchLastSection(True)
        self.ui.cnc_tools_table.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.ui.cnc_tools_table.setColumnWidth(0, 20)
        self.ui.cnc_tools_table.setColumnWidth(4, 40)
        self.ui.cnc_tools_table.setColumnWidth(6, checkbox_column_width())

        # self.ui.geo_tools_table.setSortingEnabled(True)

        self.ui.cnc_tools_table.setMinimumHeight(self.ui.cnc_tools_table.getHeight())
        self.ui.cnc_tools_table.setMaximumHeight(self.ui.cnc_tools_table.getHeight())

    def build_excellon_cnc_tools(self):
        # for the case that self.tools is empty: old projects
        if not self.tools:
            return

        # reset the Tools Table
        self.ui.exc_cnc_tools_table.setRowCount(0)

        n = len(self.used_tools)
        self.ui.exc_cnc_tools_table.setRowCount(n)

        row_no = 0
        for t_id, dia_value in self.tools.items():
            if t_id in self.used_tools:
                tooldia = self._tool_dia(self.tools[t_id])

                try:
                    cut_z = float(dia_value['data'].get('tools_drill_cutz', dia_value.get('z_cut', self.z_cut)))
                    offset = dia_value['offset'] if 'offset' in dia_value else dia_value.get('offset_z', 0.0)
                    offset_val = self.app.dec_format(float(offset), self.decimals) + cut_z
                except (KeyError, TypeError, ValueError):
                    # for older loaded projects
                    offset_val = self.z_cut

                try:
                    nr_drills = int(dia_value['nr_drills'])
                except (KeyError, ValueError):
                    # for older loaded projects
                    nr_drills = 0

                try:
                    nr_slots = int(dia_value['nr_slots'])
                except (KeyError, ValueError):
                    # for older loaded projects
                    nr_slots = 0

                t_id_item = QtWidgets.QTableWidgetItem('%d' % int(t_id))
                dia_item = QtWidgets.QTableWidgetItem('%.*f' % (self.decimals, float(tooldia)))
                nr_drills_item = QtWidgets.QTableWidgetItem('%d' % nr_drills)
                nr_slots_item = QtWidgets.QTableWidgetItem('%d' % nr_slots)
                cutz_item = QtWidgets.QTableWidgetItem('%f' % offset_val)
                t_id_item_2 = QtWidgets.QTableWidgetItem('%d' % int(t_id))

                t_id_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
                dia_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
                nr_drills_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
                nr_slots_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
                t_id_item_2.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
                cutz_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)

                plot_cnc_exc_item = FCTableCheckBox()

                if self.ui.plot_cb.isChecked():
                    plot_cnc_exc_item.setChecked(True)

                self.ui.exc_cnc_tools_table.setItem(row_no, 0, t_id_item)  # Tool name/id
                self.ui.exc_cnc_tools_table.setItem(row_no, 1, dia_item)  # Diameter
                self.ui.exc_cnc_tools_table.setItem(row_no, 2, nr_drills_item)  # Nr of drills
                self.ui.exc_cnc_tools_table.setItem(row_no, 3, nr_slots_item)  # Nr of slots

                # ## REMEMBER: THIS COLUMN IS HIDDEN IN OBJECTUI.PY # ##
                self.ui.exc_cnc_tools_table.setItem(row_no, 4, t_id_item_2)  # Tool unique ID)
                self.ui.exc_cnc_tools_table.setItem(row_no, 5, cutz_item)
                # add it only if there is any gcode in the tool storage
                if dia_value.get('gcode_parsed'):
                    self.ui.exc_cnc_tools_table.setCellWidget(row_no, 6, plot_cnc_exc_item)

                row_no += 1

        for row in range(row_no):
            self.ui.exc_cnc_tools_table.item(row, 0).setFlags(
                self.ui.exc_cnc_tools_table.item(row, 0).flags() ^ QtCore.Qt.ItemFlag.ItemIsSelectable)

        self.ui.exc_cnc_tools_table.resizeColumnsToContents()
        self.ui.exc_cnc_tools_table.resizeRowsToContents()

        vertical_header = self.ui.exc_cnc_tools_table.verticalHeader()
        vertical_header.hide()
        self.ui.exc_cnc_tools_table.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        horizontal_header = self.ui.exc_cnc_tools_table.horizontalHeader()
        horizontal_header.setMinimumSectionSize(10)
        horizontal_header.setDefaultSectionSize(70)
        horizontal_header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Fixed)
        horizontal_header.resizeSection(0, 20)
        horizontal_header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        horizontal_header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        horizontal_header.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        horizontal_header.setSectionResizeMode(5, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)

        horizontal_header.setSectionResizeMode(6, QtWidgets.QHeaderView.ResizeMode.Fixed)

        # horizontal_header.setStretchLastSection(True)
        self.ui.exc_cnc_tools_table.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.ui.exc_cnc_tools_table.setColumnWidth(0, 20)
        self.ui.exc_cnc_tools_table.setColumnWidth(6, checkbox_column_width())

        self.ui.exc_cnc_tools_table.setMinimumHeight(self.ui.exc_cnc_tools_table.getHeight())
        self.ui.exc_cnc_tools_table.setMaximumHeight(self.ui.exc_cnc_tools_table.getHeight())

    def set_ui(self, ui):
        FlatCAMObj.set_ui(self, ui)

        self.app.log.debug("FlatCAMCNCJob.set_ui()")

        assert isinstance(self.ui, CNCObjectUI), \
            "Expected a CNCObjectUI, got %s" % type(self.ui)

        self.units = self.app.app_units.upper()
        self.units_found = self.app.app_units

        # this signal has to be connected to it's slot before the defaults are populated
        # the decision done in the slot has to override the default value set below
        # self.ui.toolchange_cb.toggled.connect(self.on_toolchange_custom_clicked)

        self.form_fields.update({
            "plot":             self.ui.plot_cb,
            "tooldia":          self.ui.tooldia_entry,
            # "append":         self.ui.append_text,
            # "prepend":        self.ui.prepend_text,
            # "toolchange_macro": self.ui.toolchange_text,
            # "toolchange_macro_enable": self.ui.toolchange_cb,
        })

        # Fill form fields only on object create
        self.to_form()

        # this means that the object that created this CNCJob was an Excellon or Geometry
        try:
            if self.travel_distance:
                self.ui.estimated_frame.show()
                self.ui.t_distance_entry.set_value(self.app.dec_format(self.travel_distance, self.decimals))
                self.ui.units_label.setText(str(self.units).lower())
                self.ui.units_label.setDisabled(True)

                self.ui.t_time_label.show()
                self.ui.t_time_entry.setVisible(True)
                self.ui.t_time_entry.setDisabled(True)
                # if time is more than 1 then we have minutes, else we have seconds
                if self.routing_time > 1:
                    time_r = self.app.dec_format(math.ceil(float(self.routing_time)), self.decimals)
                    self.ui.t_time_entry.set_value(time_r)
                    self.ui.units_time_label.setText('min')
                else:
                    time_r = self.routing_time * 60
                    time_r = self.app.dec_format(math.ceil(float(time_r)), self.decimals)
                    self.ui.t_time_entry.set_value(time_r)
                    self.ui.units_time_label.setText('sec')
                self.ui.units_time_label.setDisabled(True)
        except AttributeError:
            pass

        self.ui.tooldia_entry.hide()
        self.ui.updateplot_button.hide()

        # set the kind of geometries are plotted by default with plot2() from camlib.CNCJob
        self.ui.cncplot_method_combo.set_value(self._app_option("cncjob_plot_kind"))

        # #############################################################################################################
        # ##################################### SIGNALS CONNECTIONS ###################################################
        # #############################################################################################################
        self.ui.level.toggled.connect(self.on_level_changed)

        # annotation signal
        try:
            self.ui.annotation_cb.stateChanged.disconnect(self.on_annotation_change)
        except (TypeError, AttributeError):
            pass
        self.ui.annotation_cb.stateChanged.connect(self.on_annotation_change)

        # set if to display text annotations
        self.ui.annotation_cb.set_value(self._app_option("cncjob_annotation"))

        # update plot button - active only for SingleGeo type objects
        self.ui.updateplot_button.clicked.connect(self.on_updateplot_button_click)

        # Plot Kind
        self.ui.cncplot_method_combo.activated_custom.connect(self.on_plot_kind_change)

        # Export/REview GCode buttons signals
        self.ui.export_gcode_button.clicked.connect(self.on_exportgcode_button_click)
        self.ui.review_gcode_button.clicked.connect(self.on_review_code_click)

        # Editor Signal
        self.ui.editor_button.clicked.connect(lambda: self.app.on_editing_start())

        # Properties
        self.ui.info_button.toggled.connect(self.on_properties)
        self.calculations_finished.connect(self.update_area_chull)
        self.ui.treeWidget.itemExpanded.connect(self.on_properties_expanded)
        self.ui.treeWidget.itemCollapsed.connect(self.on_properties_expanded)

        # Include CNC Job Snippets changed
        self.ui.snippets_cb.toggled.connect(self.on_update_source_file)

        self.ui.autolevel_button.clicked.connect(lambda: self.app.levelling_tool.run(toggle=True))
        self.ui.grbl_sender_button.clicked.connect(
            lambda: self.app.grbl_sender_tool.run(toggle=False, cncjob=self))

        milled_check_button = self.ui.milled_check_button
        milled_check_button.setVisible(
            self.obj_options.get('source_operation') in ('isolation', 'ncc', 'paint', 'mixed_clearing'))
        # This button's action is owned here; replace the connection if the UI is reused.
        try:
            milled_check_button.clicked.disconnect()
        except TypeError:
            pass
        milled_check_button.clicked.connect(
            lambda: self.app.milled_check_tool.run(toggle=False, cncjob=self))

        # ###################################### END Signal connections ###############################################
        # #############################################################################################################

        # On CNCJob object creation, generate the GCode
        if self.is_loaded_from_project is False:
            self.prepend_snippet = self._app_option('cncjob_prepend')
            self.append_snippet = self._app_option('cncjob_append')
            # the file of an imported job has no FlatCAM header
            self.gc_header = '' if self.gcode_imported else self.gcode_header()
        else:
            # this is dealt when loading the project, the header, prepend and append are already loaded
            # by being 'serr_attrs' attributes
            pass

        # as the snippets checkbox is set below: a job of an opened project that was made without snippets does not
        # get the snippets that the Preferences have now
        use_snippets = self.append_snippet != '' or self.prepend_snippet != ''

        if self.edited_source_file:
            # the G-code saved in the G-code Editor is kept: set_ui() runs again when the Properties panel is made
            # again, and for the objects of an opened project (the edited G-code comes with the project)
            self.source_file = self.edited_source_file
        elif self.gcode_imported:
            # the original text; the snippets are added only when the user checks the snippets checkbox
            self.source_file = self.imported_text()
        else:
            gc = self.export_gcode(preamble=self.prepend_snippet, postamble=self.append_snippet, to_file=True,
                                   s_code=self.gc_start, default_snippets=use_snippets)

            # set the Source File attribute with the calculated GCode
            try:
                # gc is StringIO
                self.source_file = gc.getvalue()
            except AttributeError:
                # gc is text
                self.source_file = gc

        if not self.gcode_imported and use_snippets:
            # the source_file is made above, with the snippets: no on_update_source_file() (it would make the G-code
            # again and ask about the G-code saved in the G-code Editor) and no history step
            self.ui.snippets_cb.blockSignals(True)
            self.ui.snippets_cb.set_value(True)
            self.ui.snippets_cb.blockSignals(False)

        self.snippets_enabled = bool(self.ui.snippets_cb.get_value())

        # Show/Hide Advanced Options
        app_mode = self._app_option("global_app_level")
        self.change_level(app_mode)

    def on_level_changed(self, checked):
        if not checked:
            self.ui.level.setText('%s' % _('Beginner'))
            self.ui.level.setStyleSheet("""
                                                QToolButton
                                                {
                                                    color: green;
                                                }
                                                """)

            self.ui.annotation_cb.hide()
        else:
            self.ui.level.setText('%s' % _('Advanced'))
            self.ui.level.setStyleSheet("""
                                                QToolButton
                                                {
                                                    color: red;
                                                }
                                                """)

            self.ui.annotation_cb.show()

    def ui_connect(self):
        for row in range(self.ui.cnc_tools_table.rowCount()):
            try:
                self.ui.cnc_tools_table.cellWidget(row, 6).clicked.connect(self.on_plot_cb_click_table)
            except AttributeError:
                pass
        for row in range(self.ui.exc_cnc_tools_table.rowCount()):
            try:
                self.ui.exc_cnc_tools_table.cellWidget(row, 6).clicked.connect(self.on_plot_cb_click_table)
            except AttributeError:
                pass
        self.ui.plot_cb.stateChanged.connect(self.on_plot_cb_click)

    def ui_disconnect(self):
        for row in range(self.ui.cnc_tools_table.rowCount()):
            try:
                self.ui.cnc_tools_table.cellWidget(row, 6).clicked.disconnect(self.on_plot_cb_click_table)
            except (TypeError, AttributeError):
                pass

        for row in range(self.ui.exc_cnc_tools_table.rowCount()):
            try:
                self.ui.exc_cnc_tools_table.cellWidget(row, 6).clicked.disconnect(self.on_plot_cb_click_table)
            except (TypeError, AttributeError):
                pass

        try:
            self.ui.plot_cb.stateChanged.disconnect(self.on_plot_cb_click)
        except (TypeError, AttributeError):
            pass

    def on_updateplot_button_click(self, *args):
        """
        Callback for the "Updata Plot" button. Reads the form for updates
        and plots the object.
        """
        self.read_form()
        self.on_plot_kind_change(dia=self.ui.tooldia_entry.get_value())

    def on_plot_kind_change(self, *args, dia=None):
        kind = self.ui.cncplot_method_combo.get_value()

        def worker_task():
            with self.app.proc_container.new('%s ...' % _("Plotting")):
                self.plot(kind=kind, dia=dia)

        self.app.worker_task.emit({'fcn': worker_task, 'params': []})

    def on_exportgcode_button_click(self):
        """
        Handler activated by a button clicked when exporting GCode.

        :return:
        """
        self.app.defaults.report_usage("cncjob_on_exportgcode_button")

        self.read_form()
        name = self.obj_options['name']
        save_gcode = False

        if 'Roland' in self.pp_excellon_name or 'Roland' in self.pp_geometry_name:
            _filter_ = "RML1 Files .rol (*.rol);;All Files (*.*)"
        elif 'nccad' in self.pp_excellon_name.lower() or 'nccad' in self.pp_geometry_name.lower():
            _filter_ = "KOSY Files .knc (*.knc);;All Files (*.*)"
        elif 'hpgl' in self.pp_geometry_name:
            _filter_ = "HPGL Files .plt (*.plt);;All Files (*.*)"
        else:
            save_gcode = True
            _filter_ = self._app_option('cncjob_save_filters')

        try:
            dir_file_to_save = self.app.get_last_save_folder() + '/' + str(name)
            filename, _f = FCFileSaveDialog.get_saved_filename(
                caption=_("Export Code ..."),
                directory=dir_file_to_save,
                ext_filter=_filter_
            )
        except TypeError:
            filename, _f = FCFileSaveDialog.get_saved_filename(
                caption=_("Export Code ..."),
                ext_filter=_filter_)

        self.export_gcode_handler(filename, is_gcode=save_gcode)

    def export_gcode_handler(self, filename, is_gcode=True, rename_object=True):
        # preamble = ''
        # postamble = ''
        filename = str(filename)

        if filename == '':
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Export cancelled ..."))
            return
        else:
            if is_gcode is True:
                used_extension = filename.rpartition('.')[2]
                self.update_filters(last_ext=used_extension, filter_string='cncjob_save_filters')

        # the check comes before the rename: a rejected file leaves the object as it is
        gate = _profile_gate(self, self.source_file) if self.source_file != '' else FileGate()
        if gate.ask_source and is_gcode is True:
            _ask_uncorrected_source(self)
            gate = _profile_gate(self, self.source_file)
        report_gate(self.app, gate)
        if not gate.ok:
            self.app.inform.emit('[ERROR_NOTCL] %s' % gate.error)
            return 'fail'

        # the profile changed since the job was made: the export goes on, the user is told to regenerate
        if is_stale(self.obj_options, active_profile_of(self.app)):
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                'The machine profile changed since this job was made. Regenerate the job to apply it.'))

        if rename_object:
            new_name = os.path.split(str(filename))[1].rpartition('.')[0]
            self.on_name_activate(silent=True, new_name=new_name)

        if self.source_file == '':
            return 'fail'

        if self._save_gcode_file(filename, self.source_file if gate.text is None else gate.text) == 'fail':
            return 'fail'

        if self._app_option("global_open_style") is False:
            self.app.file_opened.emit("gcode", filename)
        self.app.file_saved.emit("gcode", filename)
        self.app.inform.emit('[success] %s: %s' % (_("File saved to"), filename))
        if gate.note:
            self.app.inform.emit('[WARNING_NOTCL] %s' % gate.note)

    def on_review_code_click(self):
        """
        Handler activated by a button clicked when reviewing GCode.

        :return:
        """

        self.app.proc_container.view.set_busy('%s...' % _("Loading"))

        # preamble = self.prepend_snippet
        # postamble = self.append_snippet
        #
        # gco = self.export_gcode(preamble=preamble, postamble=postamble, to_file=True)
        # if gco == 'fail':
        #     return
        # else:
        #     self.app.gcode_edited = gco
        self.app.gcode_edited = self.source_file

        self.gcode_editor_tab = AppTextEditor(app=self.app, plain_text=True, language='gcode')

        # add the tab if it was closed
        self.app.ui.plot_tab_area.addTab(self.gcode_editor_tab, '%s' % _("Code Review"))
        self.gcode_editor_tab.setObjectName('code_editor_tab')

        # delete the absolute and relative position and messages in the infobar
        self.app.ui.update_location_labels(None, None, None, None)

        self.gcode_editor_tab.code_editor.completer_enable = False
        self.gcode_editor_tab.buttonRun.hide()

        # Switch plot_area to CNCJob tab
        self.app.ui.plot_tab_area.setCurrentWidget(self.gcode_editor_tab)

        self.gcode_editor_tab.t_frame.hide()
        # then append the text from GCode to the text editor
        try:
            # self.gcode_editor_tab.load_text(self.app.gcode_edited.getvalue(), move_to_start=True, clear_text=True)
            self.gcode_editor_tab.load_text(self.app.gcode_edited, move_to_start=True, clear_text=True)
        except Exception as e:
            self.app.log.exception('FlatCAMCNCJob.on_review_code_click() -->%s' % str(e))
            return

        self.gcode_editor_tab.t_frame.show()
        self.app.proc_container.view.set_idle()

        self.gcode_editor_tab.buttonSave.hide()
        self.gcode_editor_tab.buttonOpen.hide()
        # self.gcode_editor_tab.buttonPrint.hide()
        # self.gcode_editor_tab.buttonPreview.hide()
        self.gcode_editor_tab.buttonReplace.hide()
        self.gcode_editor_tab.sel_all_cb.hide()
        self.gcode_editor_tab.entryReplace.hide()
        self.gcode_editor_tab.code_editor.setReadOnly(True)

        # make sure that the Find entry keeps the focus on the line
        self.gcode_editor_tab.entryFind.keep_focus = False

        self.app.inform.emit('[success] %s...' % _('Loaded Machine Code into Code Editor'))

    def regenerate_source(self, name=None, *, store=True):
        """
        Rewrites source_file from the current G-code of the job (after a move, transform or origin change). Same
        contract as FlatCAMObj.regenerate_source(). It reads no widget, so it can run in a worker thread: the state
        of the snippets checkbox is the plain attribute snippets_enabled.

        :param name: not used, the G-code has no name in it
        :param store: False returns the generated text without assigning source_file
        :return:     True if source_file was rewritten (the text with store=False), False on failure
        """
        preamble = self.prepend_snippet if self.snippets_enabled else ''
        postamble = self.append_snippet if self.snippets_enabled else ''
        try:
            if self.gcode_imported:
                text = self.imported_text(preamble, postamble)
            else:
                gco = self.export_gcode(preamble=preamble, postamble=postamble, to_file=True, s_code=self.gc_start,
                                        default_snippets=self.snippets_enabled)
                text = gco.getvalue() if hasattr(gco, 'getvalue') else gco
        except Exception as err:
            self.app.log.warning("CNCJobObject.regenerate_source() failed, the old source_file is kept: %s" % str(err))
            return False
        if not isinstance(text, str) or text == 'fail':
            self.app.log.warning("CNCJobObject.regenerate_source() failed, the old source_file is kept.")
            return False
        if not store:
            return text
        if self.edited_source_file:
            # the G-code follows the new coordinates; the changes made in the G-code Editor cannot follow them
            self.app.inform.emit('[WARNING] %s: %s' % (
                str(self.obj_options.get('name', '')),
                _("The G-code was made again. The changes made in the GCode Editor are lost.")))
            self.edited_source_file = ''
        self.source_file = text
        return True

    def ask_to_discard_edited_gcode(self):
        """
        Asks before the G-code saved in the G-code Editor is made again from the tools. A method of its own, so a test
        can replace it.

        :return:    True when the user lets the changes go
        """
        msgbox = FCMessageBox(parent=self.app.ui)
        title = _("GCode Editor")
        msgbox.setWindowTitle(title)  # taskbar still shows it
        get_icon = getattr(self.app, 'get_icon', None)
        _ic = get_icon('app', 128) if callable(get_icon) else None
        msgbox.setWindowIcon(
            _ic if isinstance(_ic, QtGui.QIcon) else QtGui.QIcon(self.app.resource_location + '/app128.png'))
        msgbox.setText('<b>%s</b>' % title)
        msgbox.setInformativeText(_("The G-code was changed in the GCode Editor.\n"
                                    "Making it again discards these changes.\n\n"
                                    "Continue?"))
        msgbox.setIcon(QtWidgets.QMessageBox.Icon.Question)
        bt_yes = msgbox.addButton(_('Yes'), QtWidgets.QMessageBox.ButtonRole.YesRole)
        bt_no = msgbox.addButton(_('No'), QtWidgets.QMessageBox.ButtonRole.NoRole)
        msgbox.setDefaultButton(bt_no)
        msgbox.exec()
        return msgbox.clickedButton() == bt_yes

    def on_update_source_file(self):
        if self.edited_source_file and not self.ask_to_discard_edited_gcode():
            # the G-code saved in the G-code Editor is kept; the checkbox goes back
            self.ui.snippets_cb.blockSignals(True)
            self.ui.snippets_cb.set_value(not self.ui.snippets_cb.get_value())
            self.ui.snippets_cb.blockSignals(False)
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Cancelled."))
            return

        preamble = ''
        postamble = ''
        self.snippets_enabled = bool(self.ui.snippets_cb.get_value())
        if self.snippets_enabled:
            preamble = self.prepend_snippet
            postamble = self.append_snippet

        if self.gcode_imported:
            # the original text, with the snippets only when the checkbox is checked
            text = self.imported_text(preamble, postamble)
        else:
            # unchecked: no snippet at all (an empty one is not replaced by the snippet of the Preferences)
            gco = self.export_gcode(preamble=preamble, postamble=postamble, to_file=True,
                                    default_snippets=self.snippets_enabled)
            if gco == 'fail':
                self.app.inform.emit(
                    '[ERROR_NOTCL] %s %s...' % (_('Failed.'), _('CNC Machine Code could not be updated')))
                return
            text = gco.getvalue()
        with history_of(self.app).snapshot(_("Update Source File"), [self]):
            self.source_file = text
            self.edited_source_file = ''
        self.app.inform.emit('[success] %s...' % _('CNC Machine Code was updated'))

    def imported_text(self, preamble='', postamble=''):
        """
        The text of a job made from a G-code file: the file as it was read, with the snippets around it only if they
        are given. No FlatCAM header, no start code, no footer.
        """
        text = ''.join(tool.get('gcode') or '' for tool in self.tools.values())
        if preamble:
            text = preamble + '\n' + text
        if postamble:
            text = text + '\n' + postamble
        return text

    def gcode_header(self, comment_start_symbol=None, comment_stop_symbol=None):
        """
        Will create a header to be added to all GCode files generated by FlatCAM

        :param comment_start_symbol:    A symbol to be used as the first symbol in a comment
        :param comment_stop_symbol:     A symbol to be used as the last symbol in a comment
        :return:                        A string with a GCode header
        """

        self.app.log.debug("FlatCAMCNCJob.gcode_header()")
        time_str = "{:%A, %d %B %Y at %H:%M}".format(dt.now())
        marlin = False
        hpgl = False
        probe_pp = False
        nccad_pp = False

        gcode = ''

        start_comment = comment_start_symbol if comment_start_symbol is not None else '('
        stop_comment = comment_stop_symbol if comment_stop_symbol is not None else ')'
        # the name inside a '( ... )' comment: a ')' in it ('board (1).gbr') would end the comment early
        comment_name = safe_comment_text(self.obj_options['name'])

        # the preprocessor that wrote the text gives the style of the header; a job made before the name was stored
        # is read from its options and its tools
        pp_name = self.text_pp_name
        if pp_name:
            marlin = 'marlin' in pp_name.lower() or 'repetier' in pp_name.lower()
            hpgl = pp_name == 'hpgl'
            probe_pp = 'toolchange_probe' in pp_name.lower()
            nccad_pp = 'nccad' in pp_name.lower()

        if not pp_name and self.obj_options['type'].lower() == 'geometry':
            try:
                for key in self.tools:
                    try:
                        ppg = self.tools[key]['data']['tools_mill_ppname_g']
                    except KeyError:
                        # for older loaded projects
                        ppg = self._app_option('tools_mill_ppname_g')

                    if 'marlin' in ppg.lower() or 'repetier' in ppg.lower():
                        marlin = True
                        break
                    if ppg == 'hpgl':
                        hpgl = True
                        break
                    if "toolchange_probe" in ppg.lower():
                        probe_pp = True
                        break
                    if "nccad" in ppg.lower():
                        nccad_pp = True
            except Exception as e:
                self.app.log.debug("FlatCAMCNCJob.gcode_header() error: --> %s" % str(e))
                pass

        drill_pp = '' if pp_name else (
            self.obj_options.get('tools_drill_ppname_e') or self.obj_options.get('ppname_e') or 'default').lower()

        if 'marlin' in drill_pp or 'repetier' in drill_pp:
            marlin = True

        if "toolchange_probe" in drill_pp:
            probe_pp = True

        if 'nccad' in drill_pp:
            nccad_pp = True

        if marlin is True:
            gcode += ';Marlin(Repetier) G-code generated by FlatCAM Evo v%s - Version Date:    %s\n' % \
                     (str(self.app.version), str(self.app.version_date)) + '\n'

            gcode += ';Name: ' + str(self.obj_options['name']) + '\n'
            gcode += ';Type: ' + "G-code from " + str(self.obj_options['type']) + '\n'

            gcode += ';Units: ' + self.units.upper() + '\n' + "\n"
            gcode += ';Created on ' + time_str + '\n' + '\n'
        elif hpgl is True:
            gcode += 'CO "HPGL code generated by FlatCAM Evo v%s - Version Date:    %s' % \
                     (str(self.app.version), str(self.app.version_date)) + '";\n'

            gcode += 'CO "Name: ' + str(self.obj_options['name']) + '";\n'
            gcode += 'CO "Type: ' + "HPGL code from " + str(self.obj_options['type']) + '";\n'

            gcode += 'CO "Units: ' + self.units.upper() + '";\n'
            gcode += 'CO "Created on ' + time_str + '";\n'
        elif probe_pp is True:
            gcode += '(G-code generated by FlatCAM Evo v%s - Version Date: %s)\n' % \
                     (str(self.app.version), str(self.app.version_date)) + '\n'

            gcode += '(This GCode tool change is done by using a Probe.)\n' \
                     '(Make sure that before you start the job you first do a rough zero for Z axis.)\n' \
                     '(This means that you need to zero the CNC axis and then jog to the toolchange X, Y location,)\n' \
                     '(mount the probe and adjust the Z so more or less the probe tip touch the plate. ' \
                     'Then zero the Z axis.)\n' + '\n'

            gcode += '(Name: ' + comment_name + ')\n'
            gcode += '(Type: ' + "G-code from " + str(self.obj_options['type']) + ')\n'

            gcode += '(Units: ' + self.units.upper() + ')\n' + "\n"
            gcode += '(Created on ' + time_str + ')\n' + '\n'
        elif nccad_pp is True:
            gcode += ';NCCAD9 G-code generated by FlatCAM Evo v%s - Version Date:    %s\n' % \
                     (str(self.app.version), str(self.app.version_date)) + '\n'

            gcode += ';Name: ' + str(self.obj_options['name']) + '\n'
            gcode += ';Type: ' + "G-code from " + str(self.obj_options['type']) + '\n'

            gcode += ';Units: ' + self.units.upper() + '\n' + "\n"
            gcode += ';Created on ' + time_str + '\n' + '\n'
        else:
            gcode += '%sG-code generated by FlatCAM Evo v%s - Version Date: %s%s\n' % \
                     (start_comment, str(self.app.version), str(self.app.version_date), stop_comment) + '\n'

            gcode += '%sName: ' % start_comment + comment_name + '%s\n' % stop_comment
            gcode += '%sType: ' % start_comment + "G-code from " + str(self.obj_options['type']) + '%s\n' % stop_comment

            gcode += '%sUnits: ' % start_comment + self.units.upper() + '%s\n' % stop_comment + "\n"
            gcode += '%sCreated on ' % start_comment + time_str + '%s\n' % stop_comment + '\n'

        return gcode

    @staticmethod
    def gcode_footer(end_command=None):
        """
        Will add the M02 to the end of GCode, if requested.

        :param end_command: 'M02' or 'M30' - String
        :return:
        """
        if end_command:
            return end_command
        else:
            return 'M02'

    def export_gcode(self, filename=None, preamble='', postamble='', to_file=False, from_tcl=False, glob_gcode='',
                     s_code='', default_snippets=True, uncorrected_source=None):
        """
        This will save the GCode from the Gcode object to a file on the OS filesystem

        :param filename:    filename for the GCode file
        :param preamble:    a custom Gcode block to be added at the beginning of the Gcode file
        :param postamble:   a custom Gcode block to be added at the end of the Gcode file
        :param to_file:     if False then no actual file is saved but the app will know that a file was created
        :param from_tcl:    True if run from Tcl Shell
        :param glob_gcode:  Passing an object attribute that is used to hold GCode; string
        :param default_snippets:    True: an empty preamble / postamble is replaced by the snippet of the Preferences;
                                    False: an empty one means no snippet (the 'Use CNC Code Snippets' checkbox is off)
        :return:            None
        """

        mark = getattr(self, 'obj_options', {}).get('photocarve')
        if mark and mark.get('certified') is False:
            self.app.inform.emit('[WARNING] %s' % _(
                "This Photo Carve CNCJob was converted to other units and is not certified. "
                "Make the CNCJob again from the Photo Carve Geometry in the Milling plugin."))

        if getattr(self, 'gcode_imported', False):
            # the file as it was read: no header, no start code, no footer and no snippets of the application
            if glob_gcode:
                text = glob_gcode
                if preamble:
                    text = preamble + '\n' + text
                if postamble:
                    text += '\n' + postamble
            else:
                text = CNCJobObject.imported_text(self, preamble, postamble)
            return CNCJobObject._write_gcode(self, text, filename, to_file, from_tcl, uncorrected_source)

        start_code = self.gc_start if s_code == '' else s_code
        pp = None

        if preamble == '' and default_snippets:
            preamble = self._app_option("cncjob_prepend")
        if postamble == '' and default_snippets:
            postamble = self._app_option("cncjob_append")

        # try:
        #     if self.special_group:
        #         self.app.inform.emit('[WARNING_NOTCL] %s %s %s.' %
        #                              (_("This CNCJob object can't be processed because it is a"),
        #                               str(self.special_group),
        #                               _("CNCJob object")))
        #         return 'fail'
        # except AttributeError:
        #     pass

        # the preprocessor that wrote the text (the stored name, or the one saved with the tools of an older job); the
        # picks below are for the jobs that name none
        pp_name = text_preprocessor_name(self)
        pp = None
        if pp_name:
            if pp_name in self.app.preprocessors:
                pp = self.app.preprocessors[pp_name]
            else:
                _warn_missing_preprocessor(self)
                pp = self.app.preprocessors['default']

        # if this dict is not empty then the object is a Geometry object
        if pp is None and self.obj_options['type'].lower() == 'geometry':
            # for the case that self.tools is empty: old projects
            try:
                first_key = list(self.tools.keys())[0]
                try:
                    pp = self.app.preprocessors[self.tools[first_key]['data']['tools_mill_ppname_g']]
                except KeyError:
                    try:
                        # for older loaded projects
                        self.app.log.debug(
                            "CNCJobObject.export_gcode() --> old project detected. Results are unreliable.")
                        pp = self.app.preprocessors[self._app_option('ppname_g')]
                    except KeyError:
                        # for older loaded projects
                        self.app.log.debug(
                            "CNCJobObject.export_gcode() --> old project detected. Results are unreliable.")
                        pp = self.app.preprocessors[self._app_option('tools_mill_ppname_g')]

            except (TypeError, IndexError):
                pp = self.app.preprocessors['default']
            except KeyError:
                _warn_missing_preprocessor(self)
                pp = self.app.preprocessors['default']

        # if this dict is not empty then the object is an Excellon object
        if pp is None and self.obj_options['type'].lower() == 'excellon':
            # for the case that self.tools is empty: old projects
            try:
                first_key = list(self.tools.keys())[0]
                try:
                    pp = self.app.preprocessors[
                        self.tools[first_key]['data']['tools_drill_ppname_e']
                    ]
                except KeyError:
                    # for older loaded projects
                    try:
                        pp = self.app.preprocessors[
                            self.tools[first_key]['data']['ppname_e']
                        ]
                    except KeyError:
                        self.app.log.debug(
                            "CNCJobObject.export_gcode() --> old project detected. Results are unreliable.")
                        # for older loaded projects
                        pp = self.app.preprocessors[
                            self._app_option('tools_drill_ppname_e')
                        ]
            except TypeError:
                # when self.tools is empty - old projects
                pp = self.app.preprocessors['default']
            except KeyError:
                _warn_missing_preprocessor(self)
                pp = self.app.preprocessors['default']

        include_header = pp.include_header if pp is not None else True
        # Use the resolved saved-job profile for both header and required program-end footer.
        include_footer = getattr(pp, 'include_footer', False)

        gcode = glob_gcode if glob_gcode else ''.join(tool.get('gcode') or '' for tool in self.tools.values())
        if not gcode and not glob_gcode:
            # a native job whose moves live only in the job body (no per-tool text) still exports them
            gcode = self.gcode or ''

        if include_header is False:
            # g = sstart_code + '\n' + preamble + '\n' + gcode + '\n' + postamble
            g = ''
            end_gcode = self.gcode_footer() if self._app_option('cncjob_footer') is True or include_footer else ''
            if preamble != '' and postamble != '':
                g = start_code + '\n' + preamble + '\n' + gcode + '\n' + postamble + '\n' + end_gcode
            if preamble == '':
                g = start_code + '\n' + gcode + '\n' + postamble + '\n' + end_gcode
            if postamble == '':
                g = start_code + '\n' + preamble + '\n' + gcode + '\n' + end_gcode
            if preamble == '' and postamble == '':
                g = start_code + '\n' + gcode + '\n' + end_gcode
        else:
            end_gcode = self.gcode_footer() if self._app_option('cncjob_footer') is True or include_footer else ''

            # detect if using a HPGL preprocessor
            hpgl = False
            # for the case that self.tools is empty: old projects
            try:
                if pp_name:
                    hpgl = 'hpgl' in pp_name
                elif self.obj_options['type'].lower() == 'geometry':
                    for key in self.tools:
                        if 'tools_mill_ppname_g' in self.tools[key]['data']:
                            if 'hpgl' in self.tools[key]['data']['tools_mill_ppname_g']:
                                hpgl = True
                                break
                elif self.obj_options['type'].lower() == 'excellon':
                    for key in self.tools:
                        ppe = self.tools[key]['data'].get('tools_drill_ppname_e') or \
                            self.tools[key]['data'].get('ppname_e')
                        if ppe and 'hpgl' in ppe:
                            hpgl = True
                            break
            except TypeError:
                hpgl = False

            if hpgl:
                processed_body_gcode = ''
                pa_re = re.compile(r"^PA\s*(-?\d+\.\d*),?\s*(-?\d+\.\d*)*;?$")

                # process body gcode
                for gline in gcode.splitlines():
                    match = pa_re.search(gline)
                    if match:
                        x_int = int(float(match.group(1)))
                        y_int = int(float(match.group(2)))
                        new_line = 'PA%d,%d;\n' % (x_int, y_int)
                        processed_body_gcode += new_line
                    else:
                        processed_body_gcode += gline + '\n'

                gcode = processed_body_gcode
                g = self.gc_header + '\n' + start_code + '\n' + preamble + '\n' + \
                    gcode + '\n' + postamble + end_gcode
            else:
                g = ''
                if preamble != '' and postamble != '':
                    g = self.gc_header + start_code + '\n' + preamble + '\n' + gcode + '\n' + \
                        postamble + '\n' + end_gcode
                if preamble == '':
                    g = self.gc_header + start_code + '\n' + gcode + '\n' + postamble + '\n' + end_gcode
                if postamble == '':
                    g = self.gc_header + start_code + '\n' + preamble + '\n' + gcode + '\n' + end_gcode
                if preamble == '' and postamble == '':
                    g = self.gc_header + start_code + '\n' + gcode + '\n' + end_gcode

        finalize_gcode = getattr(pp, 'finalize_gcode', None)
        if callable(finalize_gcode):
            finalized = finalize_gcode(g)
            if isinstance(finalized, str):
                g = finalized

        return CNCJobObject._write_gcode(self, g, filename, to_file, from_tcl, uncorrected_source)

    def _write_gcode(self, g, filename, to_file, raise_on_reject=False, uncorrected_source=None):
        """The tail of export_gcode(): write the text to the file, or return it as a StringIO."""
        lines = StringIO(g)

        # Write
        if filename is not None:
            gate = _profile_gate(self, g, uncorrected_source)
            report_gate(self.app, gate)
            self.profile_check = gate.result
            self.profile_source_note = gate.source_note
            if not gate.ok:
                if raise_on_reject:
                    raise OutputRejected(gate.error)
                self.app.inform.emit('[ERROR_NOTCL] %s' % gate.error)
                return 'fail'
            if gate.note:
                self.app.inform.emit('[WARNING_NOTCL] %s' % gate.note)
            if CNCJobObject._save_gcode_file(self, filename, g if gate.text is None else gate.text) == 'fail':
                return 'fail'
        elif to_file is False:
            # Just for adding it to the recent files list.
            if self._app_option("global_open_style") is False:
                self.app.file_opened.emit("cncjob", filename)
            self.app.file_saved.emit("cncjob", filename)

            self.app.inform.emit('[success] %s: %s' % (_("Saved to"), filename))
        else:
            return lines

    def _save_gcode_file(self, filename, text):
        """
        Writes the G-code text to the file in 1 write. The text goes to a temporary file in the same folder, which
        replaces the file only after a complete write: a write that fails (a full or a removed SD card) leaves the old
        file as it was, not a cut G-code without its end code under the name of the file.

        :param filename:    path of the file
        :param text:        the G-code text
        :return:            'fail' when the file is not written (the message is shown), else None
        """
        if getattr(self, 'gcode_imported', False):
            # the text of the file as it is: no translation of the line endings, the encoding of the file
            file_options = {'newline': '', 'encoding': getattr(self, 'gcode_encoding', 'utf-8'), 'errors': 'replace'}
        else:
            file_options, text = gcode_file_options(self, text)

        temp_filename = filename + '.tmp'
        try:
            with open(temp_filename, 'w', **file_options) as f:
                f.write(text)
                # the errors of the drive come here, before the file is replaced
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_filename, filename)
        except (OSError, UnicodeError) as err:
            try:
                os.remove(temp_filename)
            except OSError:
                pass
            if isinstance(err, FileNotFoundError):
                self.app.inform.emit('[WARNING_NOTCL] %s' % _("No such file or directory"))
            elif isinstance(err, PermissionError):
                self.app.inform.emit(
                    '[WARNING] %s' % _("Permission denied, saving not possible.\n"
                                       "Most likely another app is holding the file open and not accessible.")
                )
            else:
                self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not save the file"), str(err)))
            return 'fail'

    def get_gcode(self, preamble='', postamble=''):
        """
        We need this to be able to get_gcode separately for shell command export_gcode

        The whole G-code of the job, as export_gcode() writes it to a file (the Tcl write_gcode): the start code and
        the G-code of every tool. self.gcode alone is not the job: for a multi-tool job it can hold only the last tool.

        :param preamble:    Extra GCode added to the beginning of the GCode
        :param postamble:   Extra GCode added at the end of the GCode
        :return:            The modified GCode
        """
        return CNCJobObject.export_gcode(self, preamble=preamble, postamble=postamble, to_file=True).getvalue()

    def dxf_layers(self):
        """
        DXF layers of the toolpaths: "<name>_cut" ("<name>_T<id>_cut" per tool in tool mode, lineweight = tool
        diameter) and "<name>_travel" (grey, only when the 'geometry_dxf_travel' option is on). The drills of an
        Excellon job are written as POINT entities on the cut layer.
        """
        name = self.obj_options.get('name') or 'cncjob'
        color = self._app_option('cncjob_plot_line', None)
        travel_on = bool(self._app_option('geometry_dxf_travel', True))
        drills = getattr(self, 'kind', None) == 'excellon'
        per_tool = self._app_option('geometry_dxf_layers', 'tool') != 'object'

        sources = []   # (tool id or None, diameter, parsed list)
        for tool_id, tool in (self.tools or {}).items():
            if isinstance(tool, dict) and tool.get('gcode_parsed'):
                sources.append((tool_id, self._tool_dia(tool), tool['gcode_parsed']))
        if not sources:
            sources.append((None, float(self.tooldia or 0.0), self.gcode_parsed or []))
        if not per_tool:
            sources = [(None, sources[0][1] if len(sources) == 1 else 0.0, [i for s in sources for i in s[2]])]

        layers, travel = [], []
        for tool_id, dia, parsed in sources:
            cut = []
            for item in parsed:
                geom = item.get('geom')
                if geom is None or geom.is_empty:
                    continue
                if str(item.get('kind', 'C'))[:1] == 'T':
                    travel.append(geom)
                elif drills and geom.geom_type in ('LinearRing', 'Polygon') or \
                        (drills and geom.geom_type == 'LineString' and geom.is_closed):
                    cut.append(Point(geom.centroid.x, geom.centroid.y))
                else:
                    cut.append(geom)
            if cut:
                prefix = name if tool_id is None else "%s_T%s" % (name, tool_id)
                layers.append({'name': prefix + '_cut', 'geometry': cut, 'color': color,
                               'lineweight': dia or None})
        if travel and travel_on:
            layers.append({'name': name + '_travel', 'geometry': travel, 'color': '#808080'})
        return layers

    def export_dxf(self):
        """Return a complete DXF drawing of the object on layers, or None on failure."""
        try:
            return build_dxf(self.dxf_layers(), self.app.app_units, self._app_option('geometry_dxf_format'),
                             fit_arcs=bool(self._app_option('geometry_dxf_arcs', True)))
        except Exception as e:
            self.app.log.exception("%s.export_dxf() -> %s" % (type(self).__name__, str(e)))
            return None

    def get_svg(self):
        # we need this to be able get_svg separately for shell command export_svg
        pass

    def on_plot_cb_click(self, *args):
        """
        Handler for clicking on the Plot checkbox.

        :param args:
        :return:
        """
        if self.muted_ui:
            return

        if self.ui.plot_cb.get_value():
            self.app.set_plot_visibility([self], [])
        else:
            self.app.set_plot_visibility([], [self])

    def sync_tool_plot_checkboxes(self, flag):
        """The plot checkbox of every tool follows the object plot checkbox."""
        self.ui_disconnect()
        try:
            for table_cb in self._tool_plot_checkboxes():
                table_cb.setChecked(flag)
        except AttributeError:
            # TODO from Tcl commands - should fix it sometime
            pass
        finally:
            self.ui_connect()

    def show_plotted_shapes(self, visible, kind=None):
        """
        Show or hide the shapes of the last full plot, and the annotations. See FlatCAMObj.show_plotted_shapes().

        :param visible: True to show the shapes, False to hide them
        :param kind:    "all", "travel" or "cut" (None is "all", as in plot()); it must be the kind of the last full plot
        :return:        True if done. False if the shapes are not the last full plot; then call plot().
        """
        if (kind or 'all') != getattr(self, '_full_plot_kind', None):
            return False
        if not super().show_plotted_shapes(visible, kind=kind):
            return False

        # same as the annotations part of plot()
        try:
            if self.ui.annotation_cb.get_value() and visible:
                self.plot_annotations(obj=self, visible=True)
            else:
                self.plot_annotations(obj=self, visible=False)
        except (ObjectDeleted, AttributeError):
            self.annotation.clear(update=True)
        return True

    def on_plot_cb_click_table(self):
        """
        Handler for clicking the plot checkboxes added into a Table on each row. Purpose: toggle visibility for the
        tool/aperture found on that row.
        :return:
        """

        # self.ui.cnc_tools_table.cellWidget(row, 2).widget().setCheckState(QtCore.Qt.Unchecked)
        self.ui_disconnect()
        # cw = self.sender()
        # cw_index = self.ui.cnc_tools_table.indexAt(cw.pos())
        # cw_row = cw_index.row()

        kind = self.ui.cncplot_method_combo.get_value()

        self.shapes.clear(update=True)
        # the shapes are now a part of the object only: the object plot checkbox must plot again, not show them
        self._full_plot_sig = None
        if self.obj_options['type'].lower() == "excellon":
            for r in range(self.ui.exc_cnc_tools_table.rowCount()):
                row_cb = self.ui.exc_cnc_tools_table.cellWidget(r, 6)
                if row_cb is None:
                    # a tool without G-code has no plot checkbox
                    continue
                row_dia = float('%.*f' % (self.decimals, float(self.ui.exc_cnc_tools_table.item(r, 1).text())))
                for tooluid_key in self.tools:
                    tooldia = float('%.*f' % (self.decimals, self._tool_dia(self.tools[tooluid_key])))
                    if row_dia == tooldia:
                        gcode_parsed = self.tools[tooluid_key]['gcode_parsed']
                        if row_cb.isChecked():
                            self.plot2(tooldia=tooldia, obj=self, visible=True, gcode_parsed=gcode_parsed, kind=kind)
        else:
            for tooluid_key in self.tools:
                tooldia = float('%.*f' % (self.decimals, self._tool_dia(self.tools[tooluid_key])))
                gcode_parsed = self.tools[tooluid_key]['gcode_parsed']
                # tool_uid = int(self.ui.cnc_tools_table.item(cw_row, 3).text())

                for r in range(self.ui.cnc_tools_table.rowCount()):
                    if int(self.ui.cnc_tools_table.item(r, 5).text()) == int(tooluid_key):
                        if self.ui.cnc_tools_table.cellWidget(r, 6).isChecked():
                            self.plot2(tooldia=tooldia, obj=self, visible=True, gcode_parsed=gcode_parsed, kind=kind)

        self.shapes.redraw()

        # make sure that the general plot is disabled if one of the row plot's are disabled and
        # if all the row plot's are enabled also enable the general plot checkbox
        row_cbs = self._tool_plot_checkboxes()
        if row_cbs:
            self.ui.plot_cb.setChecked(all(cb.isChecked() for cb in row_cbs))
        self.ui_connect()

    def _tool_plot_checkboxes(self):
        """
        The plot checkboxes of the tool table rows. A CNCJob made from an Excellon shows its tools in
        exc_cnc_tools_table, the other CNCJobs in cnc_tools_table. A row of a tool without G-code has no checkbox.

        :return: list of the checkbox widgets
        """
        if self.obj_options['type'].lower() == "excellon":
            table = self.ui.exc_cnc_tools_table
        else:
            table = self.ui.cnc_tools_table
        checkboxes = []
        for row in range(table.rowCount()):
            row_cb = table.cellWidget(row, 6)
            if row_cb is not None:
                checkboxes.append(row_cb)
        return checkboxes

    def plot(self, visible=None, kind='all', dia=None):
        """
        # Does all the required setup and returns False
        # if the 'ptint' option is set to False.

        :param visible: Boolean to decide if the object will be plotted as visible or disabled on canvas
        :param kind:    String. Can be "all" or "travel" or "cut". For CNCJob plotting
        :param dia:     The diameter used to render the tool paths
        :return:        None
        """
        if not FlatCAMObj.plot(self):
            return

        visible = visible if visible else self.obj_options['plot']

        # Clear old annotations data so plot2() repopulates from current (possibly moved) geometry
        self.annotations_dict = {}

        # Geometry shapes plotting
        try:
            for tooluid_key in self.used_tools:
                tool = self.tools.get(tooluid_key)
                if tool is None:
                    continue
                dia_plot = self.app.dec_format(self._tool_dia(tool), self.decimals)
                gcode_parsed = tool.get('gcode_parsed', [])
                if not gcode_parsed:
                    self.app.log.debug("Tool %s has no 'gcode_parsed'." % str(tooluid_key))
                    continue
                self.plot2(tooldia=dia_plot, obj=self, visible=visible, gcode_parsed=gcode_parsed, kind=kind)
            if not self.defer_redraw:
                self.shapes.redraw()
            self._full_plot_kind = kind
            self.mark_full_plot()
        except (ObjectDeleted, AttributeError) as err:
            self.app.log.debug("CNCJobObject.plot() --> %s" % str(err))
            self.shapes.clear(update=True)
            self.annotation.clear(update=True)

        # Annotations shapes plotting
        try:
            if self.ui.annotation_cb.get_value() and visible:
                self.plot_annotations(obj=self, visible=True)
            else:
                self.plot_annotations(obj=self, visible=False)

        except (ObjectDeleted, AttributeError):
            self.annotation.clear(update=True)

        self.plot_violation_moves(visible)

    def plot_violation_moves(self, visible):
        """Draw the moves of the violation records of the last check in red on top of the plot (a profile is active)."""
        result = self.profile_check
        if result is None or not visible or active_profile_of(self.app) is None:
            return
        batch = []
        for violation in result.violations:
            start, end = violation.start_w, violation.end_w
            if violation.kind is ViolationKind.UNVERIFIED or start is None or end is None:
                continue
            if None in start[:2] or None in end[:2]:
                continue
            points = [(mm_to_app_units(p[0], self.app.app_units), mm_to_app_units(p[1], self.app.app_units))
                      for p in (start, end)]
            batch.append({'shape': LineString(points), 'color': '#ff0000ff'})
        if batch:
            self.add_shapes_batch(batch, visible=True)
            if not self.defer_redraw:
                self.shapes.redraw()

    def on_annotation_change(self, val):
        """
        Handler for toggling the annotation display by clicking a checkbox.
        :return:
        """

        # Annotations shapes plotting
        try:
            if val and self.ui.plot_cb.get_value():
                self.plot_annotations(obj=self, visible=True)
            else:
                self.plot_annotations(obj=self, visible=False)

        except (ObjectDeleted, AttributeError):
            self.annotation.clear(update=True)

        # self.annotation.redraw()

    def convert_units(self, units, exact: bool = False):
        """
        Units conversion used by the CNCJob objects.

        :param units:   Can be "MM" or "IN"
        :param exact:   Keep full tool diameter precision; G-code text retains its output precision.
        :return:
        """

        self.app.log.debug("FlatCAMObj.FlatCAMECNCjob.convert_units()")

        param_list = ['cutz', 'depthperpass', 'travelz', 'feedrate', 'feedrate_z', 'feedrate_rapid',
                      'endz', 'toolchangez']

        # the canonical (namespaced) tool data holds the same dimensions under the tools_mill_ / tools_drill_ names
        canonical_length_params = (
            'tooldia', 'offset_value', 'cutz', 'depthperpass', 'travelz', 'feedrate', 'feedrate_z',
            'feedrate_rapid', 'peck_depth', 'peck_retract', 'spot_dia', 'spot_cutz', 'spot_feedrate_z',
            'endz', 'toolchangez', 'startz', 'offset', 'z_p_depth', 'probe_plate', 'feedrate_probe',
            'area_overz', 'extracut_length', 'vtipdia', 'polish_margin', 'milling_dia', 'milling_advance')
        canonical_xy_params = ('toolchangexy', 'endxy', 'job_offset_xy', 'mirror_point', 'array_pitch')

        def exact_dimensions(storage):
            from appCommon.units_registry import CONVERTED_KINDS, UNIT_KINDS, convert_dimension, kind_of

            converted = {}
            for key, value in storage.items():
                source_key = legacy_keys.get(key, key)
                if not source_key.startswith(('tools_mill_', 'tools_drill_')):
                    continue
                kind = kind_of(source_key, storage)
                if source_key not in UNIT_KINDS:
                    suffix = source_key.split('_', 2)[2]
                    if suffix in canonical_length_params:
                        kind = 'length'
                    elif suffix in canonical_xy_params:
                        kind = 'point'
                if kind in CONVERTED_KINDS:
                    converted[key] = convert_dimension(source_key, kind, value, exact_factor)
            return converted

        def exact_other_options(storage, done):
            # the other lengths of the options of the job (the options of the tool that made it, as 'tools_iso_tooldia'):
            # one conversion for each key by the registry kind, as the other kinds of object do
            from appCommon.units_registry import CONVERTED_KINDS, convert_dimension, object_option_kind

            converted = {}
            for key, value in storage.items():
                if key in done or key == 'tooldia' or key.startswith(('tools_mill_', 'tools_drill_')):
                    continue
                kind = object_option_kind(key, storage, 'cncjob')
                if kind in CONVERTED_KINDS:
                    converted[key] = convert_dimension(key, kind, value, exact_factor)
            return converted

        exact_tools = {}
        exact_options = {}
        exact_positions = {}
        if exact:
            from appCommon.units_registry import convert_dimension, unit_factor

            exact_factor = unit_factor(self.units, units)
            if exact_factor is None:
                return 1.0
            # Stored job positions use the drilling position blank forms, including legacy aliases.
            position_keys = {'xy_toolchange': 'tools_drill_toolchangexy', 'xy_end': 'tools_drill_endxy'}
            legacy_keys = {**position_keys, 'toolchangexy': position_keys['xy_toolchange'],
                           'endxy': position_keys['xy_end'], 'startz': 'tools_drill_startz'}
            exact_options = exact_dimensions(self.obj_options)
            exact_options.update(exact_other_options(self.obj_options, exact_options))
            for key, source_key in position_keys.items():
                exact_positions[key] = convert_dimension(source_key, 'point', getattr(self, key), exact_factor)
            for uid, tool in self.tools.items():
                data = tool.get('data', {})
                data_values = exact_dimensions(data)
                for key in param_list:
                    if key in data:
                        data_values[key] = convert_dimension(key, 'length', data[key], exact_factor)
                exact_tools[uid] = (exact_dimensions(tool), data_values)

        factor = CNCjob.convert_units(self, units, exact=True) if exact else CNCjob.convert_units(self, units)
        self.obj_options["tooldia"] = float(self.obj_options["tooldia"]) * factor
        if factor != 1.0:
            # the header of the app states the units of the job; its other lines (name, type, date) stay
            self.gc_header = re.sub(r'(Units: )(?:MM|IN)\b', lambda m: m.group(1) + units.upper(), self.gc_header)
        if exact:
            self.obj_options.update(exact_options)
            for key, value in exact_positions.items():
                setattr(self, key, value)

        def convert_canonical_values(storage):
            if not isinstance(storage, dict):
                return
            for key in tuple(storage):
                suffix = next((key[len(prefix):] for prefix in ('tools_mill_', 'tools_drill_')
                               if key.startswith(prefix)), None)
                if suffix is None or (suffix not in canonical_length_params
                                      and suffix not in canonical_xy_params):
                    continue
                value = storage[key]
                if value is None or (isinstance(value, str) and value == ''):
                    continue
                try:
                    if suffix in canonical_xy_params:
                        if isinstance(value, str):
                            coords = re.sub(r'[()\[\]]', '', value).split(',')
                            storage[key] = ', '.join(str(safe_eval(coord) * factor) for coord in coords)
                        else:
                            storage[key] = type(value)(coord * factor for coord in value)
                    else:
                        storage[key] = float(value) * factor
                except (TypeError, ValueError):
                    # an unknown or malformed value stays as it is: a conversion must not fail the job
                    continue

        temp_tools_dict = {}
        tool_dia_copy = {}
        data_copy = {}

        for tooluid_key, tooluid_value in self.tools.items():
            for dia_key, dia_value in tooluid_value.items():
                if dia_key == 'tooldia':
                    if not self.obj_options.get('photocarve'):
                        dia_value *= factor
                        if not exact:
                            dia_value = float('%.*f' % (self.decimals, dia_value))
                    tool_dia_copy[dia_key] = dia_value
                if dia_key == 'offset':
                    # a numeric Z offset (an imported Excellon tool) follows the units; the legacy 'Path' stays
                    if factor != 1.0 and isinstance(dia_value, (int, float)) and not isinstance(dia_value, bool):
                        tool_dia_copy[dia_key] = dia_value * factor
                    else:
                        tool_dia_copy[dia_key] = dia_value
                if dia_key == 'offset_value':
                    dia_value *= factor
                    tool_dia_copy[dia_key] = dia_value

                if dia_key == 'type':
                    tool_dia_copy[dia_key] = dia_value
                if dia_key == 'tool_type':
                    tool_dia_copy[dia_key] = dia_value
                if dia_key == 'data':
                    for data_key, data_value in dia_value.items():
                        if exact or data_key not in param_list:
                            data_copy[data_key] = data_value
                        elif data_value is not None:
                            data_copy[data_key] = data_value * factor
                    tool_dia_copy[dia_key] = deepcopy(data_copy)
                    data_copy.clear()

                if dia_key == 'gcode':
                    tool_dia_copy[dia_key] = dia_value
                if dia_key == 'gcode_parsed':
                    tool_dia_copy[dia_key] = dia_value
                if dia_key == 'solid_geometry':
                    tool_dia_copy[dia_key] = dia_value

                # the drill positions of an imported Excellon job follow the units
                if dia_key == 'drills':
                    tool_dia_copy[dia_key] = [affinity.scale(pt, factor, factor, origin=(0, 0)) for pt in dia_value]
                # the other entries of the tool (the T number, the drill counts, ...) stay as they are
                elif dia_key not in ('tooldia', 'offset', 'offset_value', 'type', 'tool_type', 'data', 'gcode',
                                     'gcode_parsed', 'solid_geometry'):
                    tool_dia_copy[dia_key] = dia_value

            # Photo Carve converted its canonical data and XY in camlib.CNCjob.convert_units already
            if exact:
                record_values, data_values = exact_tools[tooluid_key]
                tool_dia_copy.update(record_values)
                if data_values:
                    tool_dia_copy['data'].update(data_values)
            elif factor != 1.0 and not self.obj_options.get('photocarve'):
                convert_canonical_values(tool_dia_copy)
                convert_canonical_values(tool_dia_copy.get('data', {}))

            temp_tools_dict.update({
                tooluid_key: deepcopy_keep_geometry(tool_dia_copy)
            })
            tool_dia_copy.clear()

        self.tools.clear()
        self.tools = deepcopy_keep_geometry(temp_tools_dict)
        if exact:
            return factor
