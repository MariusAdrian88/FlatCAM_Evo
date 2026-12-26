# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     11/12/2020                                     #
# License:  MIT Licence                                    #
# ##########################################################

from PyQt6 import QtWidgets, QtCore
from appTool import AppTool
from camlib import app_option
from defaults import AppDefaults
from appGUI.GUIElements import (
    VerticalScrollArea,
    FCFileSaveDialog,
)

import logging
import math
import re
from copy import deepcopy
import sys

from datetime import datetime as dt

import gettext
import appTranslation as fcTranslate
import builtins

from appEditors.appTextEditor import AppTextEditor
from appCommon.machine_profile.writer import gate_file_text
from appCommon.machine_profile.facts import active_profile_of
from appCommon.machine_profile.output import map_point, probe_header
from appGUI.machine_profile_ui import report_gate

from camlib import CNCjob, deepcopy_keep_geometry

from appPlugins.Common.levelling_core import LevellingCore, _AlContext, _iter_polygons, VORONOI_ENABLED, MAX_AVOID_TRIES
from appPlugins.ToolLevelling.LevellingGen import generate_probing_gcode

from io import StringIO


fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext

log = logging.getLogger('base')


class PluginLevelling(LevellingCore):
    """The levelling part of the Levelling Plugin (tool.levelling). self.host is the ToolLevelling."""

    def _is_supported_al_target(self, target_obj):
        return self.host._is_supported_al_target(target_obj)

    def _al_set_buttons_enabled(self, enabled):
        self.host.ui.h_gcode_button.setDisabled(not enabled)
        self.host.ui.view_h_gcode_button.setDisabled(not enabled)

    def _al_on_height_map_ready(self, target_obj, result=None):
        self.host.apply_autolevel(target_obj=target_obj)


class ToolLevelling(CNCjob, AppTool):
    # a worker sends a probing/import result to the GUI thread with this signal
    al_result_ready_sig = QtCore.pyqtSignal(object)
    build_al_table_sig = QtCore.pyqtSignal()
    apply_autolevel_sig = QtCore.pyqtSignal()
    show_probing_geo_sig = QtCore.pyqtSignal(bool, bool)

    # None until __init__ makes the UI: the levelling core reads it
    ui = None
    _al_core_signals_connected = False

    def __init__(self, app):
        self.app = app
        self.levelling = PluginLevelling(self)
        self.decimals = self.app.decimals

        AppTool.__init__(self, app)
        CNCjob.__init__(
            self,
            steps_per_circle=app_option(self.app, 'cncjob_steps_per_circle'),
            app=app
        )

        self.gcode_viewer_tab = None

        # #############################################################################
        # ######################### Tool GUI ##########################################
        # #############################################################################
        # Keep the legacy public UI factory as the patch target.
        self.ui = sys.modules[__package__].LevelUI(layout=self.layout, app=self.app)
        self.add_object_creation_controls()
        self.pluginName = self.ui.pluginName

        self._al_core_signals_connected = False
        self.connect_signals_at_init()

    def install(self, icon=None, separator=None, **kwargs):
        AppTool.install(self, icon, separator, shortcut='', **kwargs)

    def run(self, toggle=True):
        self.app.defaults.report_usage("ToolLevelling()")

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

        super().run()
        self.set_tool_ui()

        self.app.ui.notebook.setTabText(2, _("Levelling"))

    def connect_signals_at_init(self):
        # the signals of the tool and of the app live as long as the tool;
        # set_tool_ui() calls this method again for each new LevelUI, so
        # connect them only 1 time
        if not self._al_core_signals_connected:
            self._al_core_signals_connected = True
            self.al_result_ready_sig.connect(self.levelling._on_al_result_ready)
            self.build_al_table_sig.connect(self.levelling.build_al_table)
            self.apply_autolevel_sig.connect(self.apply_autolevel)
            self.show_probing_geo_sig.connect(self.levelling._on_show_probing_geo_sig)
            # Cleanup on Graceful exit (CTRL+ALT+X combo key)
            self.app.cleanup.connect(self.set_tool_ui)
        # When object selection on canvas change; the close of the plugin tab disconnects this signal
        self.connect_selection_signal()
        self.ui.level.toggled.connect(self.levelling.on_level_changed)

        self.ui.persist_probe_preference = self.persist_probe_preference
        for signal, slot in (
                (self.ui.plot_probing_pts_cb.stateChanged, self.on_plot_points_changed),
                (self.ui.avoid_exc_holes_cb.stateChanged, self.on_avoid_exc_holes_changed)):
            try:
                signal.disconnect(slot)
            except TypeError:
                pass
        self.ui.plot_probing_pts_cb.stateChanged.connect(self.on_plot_points_changed)
        self.ui.avoid_exc_holes_cb.stateChanged.connect(self.on_avoid_exc_holes_changed)
        self.ui.avoid_exc_holes_cb.toggled.connect(self.levelling.on_avoid_exc_holes)

        self.ui.al_mode_radio.activated_custom.connect(self.levelling.on_mode_radio)
        self.ui.al_method_radio.activated_custom.connect(self.levelling.on_method_radio)
        self.ui.al_controller_combo.currentIndexChanged.connect(self.on_controller_change)
        self.ui.plot_probing_pts_cb.toggled.connect(self.levelling.show_probing_geo)
        self.ui.view_h_gcode_button.clicked.connect(self.on_edit_probing_gcode)
        self.ui.h_gcode_button.clicked.connect(self.on_save_probing_gcode)
        self.ui.import_heights_button.clicked.connect(self.levelling.on_import_height_map)

        # Reset Tool
        self.ui.reset_button.clicked.connect(self.set_tool_ui)

    def persist_probe_preference(self, key, state):
        value = bool(state)
        changed = self.app.options.get(key) != value
        self.app.options[key] = value
        projects = self.app.projects
        if changed and projects is not None:
            projects.mark_settings_changed()

    def on_plot_points_changed(self, state):
        self.persist_probe_preference("tools_al_plot_points", state)

    def on_avoid_exc_holes_changed(self, state):
        self.persist_probe_preference("tools_al_avoid_exc_holes", state)

    def set_tool_ui(self):
        # closing or resetting the tool while adding manual points must give
        # the canvas events back to the app
        self.levelling._release_manual_mouse_events()

        self.units = self.app.app_units.upper()
        # new probe points carry a placeholder height of 0.0, so a full storage
        # alone does not make a valid map: keep the flag that a probe or an import set
        self.levelling.al_heights_valid = bool(self.levelling.al_heights_valid) and \
            self.levelling._height_map_is_complete()
        self.clear_ui(self.layout)
        self.ui = sys.modules[__package__].LevelUI(layout=self.layout, app=self.app)
        self.add_object_creation_controls()
        self.pluginName = self.ui.pluginName
        self.connect_signals_at_init()

        mode_blocked = self.ui.al_mode_radio.blockSignals(True)
        method_blocked = self.ui.al_method_radio.blockSignals(True)
        try:
            self._populate_tool_ui()
        finally:
            self.ui.al_method_radio.blockSignals(method_blocked)
            self.ui.al_mode_radio.blockSignals(mode_blocked)

    def _populate_tool_ui(self):
        # Both radio groups stay blocked, including the initial to_form().

        # try to select in the CNCJob combobox the active object
        try:
            selected_obj = self.app.collection.get_active()
            if selected_obj.kind == 'cncjob':
                current_name = selected_obj.obj_options['name']
                self.ui.object_combo.set_value(current_name)
        except Exception:
            pass

        loaded_obj = self.app.collection.get_by_name(self.ui.object_combo.get_value())
        # kept probe data belongs to its owner object; drop it if the tool opens on another object
        if self.levelling._al_target_name is not None and (
                self.ui.object_combo.get_value() != self.levelling._al_target_name or
                loaded_obj is not self.levelling._al_target_obj):
            self.levelling._clear_probe_data()
        if loaded_obj and loaded_obj.kind == 'cncjob':
            name = loaded_obj.obj_options['name']
        else:
            name = ''

        # Shapes container for the Voronoi cells in Autolevelling
        self.levelling._new_probing_shapes(name)

        self.levelling.form_fields.update({
            "tools_al_probe_tip_dia":           self.ui.probe_tip_dia_entry,
            "tools_al_travel_z":                self.ui.ptravelz_entry,
            "tools_al_probe_depth":             self.ui.pdepth_entry,
            "tools_al_probe_fr":                self.ui.feedrate_probe_entry,
            "tools_al_controller":              self.ui.al_controller_combo,
            "tools_al_method":                  self.ui.al_method_radio,
            "tools_al_mode":                    self.ui.al_mode_radio,
            "tools_al_avoid_exc_holes_size":    self.ui.avoid_exc_holes_size_entry,
            "tools_al_rows":                    self.ui.al_rows_entry,
            "tools_al_columns":                 self.ui.al_columns_entry,
        })

        # Fill Form fields
        if self.app.options.get("tools_al_controller") == 'GRBL':
            self.app.options["tools_al_controller"] = 'MACH3'
            self.app.inform.emit('[WARNING_NOTCL] %s' % _(
                "The Levelling Plugin no longer has GRBL. Use the GCode sender Plugin."))
        self.to_form()
        self.on_controller_change_alter_ui()

        self.ui.plot_probing_pts_cb.set_value(
            app_option(self.app, 'tools_al_plot_points')
        )
        self.ui.avoid_exc_holes_cb.set_value(
            app_option(self.app, 'tools_al_avoid_exc_holes')
        )

        self.ui.al_probe_points_table.setRowCount(0)
        self.ui.al_probe_points_table.resizeColumnsToContents()
        self.ui.al_probe_points_table.resizeRowsToContents()
        v_header = self.ui.al_probe_points_table.verticalHeader()
        v_header.hide()
        self.ui.al_probe_points_table.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        h_header = self.ui.al_probe_points_table.horizontalHeader()
        h_header.setMinimumSectionSize(10)
        h_header.setDefaultSectionSize(70)
        h_header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Fixed)
        h_header.resizeSection(0, 20)
        h_header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        h_header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)

        self.ui.al_probe_points_table.setMinimumHeight(self.ui.al_probe_points_table.getHeight())
        self.ui.al_probe_points_table.setMaximumHeight(self.ui.al_probe_points_table.getHeight())

        # Set initial UI
        self.ui.al_rows_entry.setDisabled(True)
        self.ui.al_rows_label.setDisabled(True)
        self.ui.al_columns_entry.setDisabled(True)
        self.ui.al_columns_label.setDisabled(True)
        self.ui.al_method_lbl.setDisabled(True)
        self.ui.al_method_radio.set_value('v')
        self.ui.al_method_radio.setDisabled(True)

        # Show/Hide Advanced Options
        app_mode = app_option(self.app, 'global_app_level')
        self.levelling.change_level(app_mode)

        try:
            self.ui.object_combo.currentIndexChanged.disconnect()
        except (AttributeError, TypeError):
            pass
        self.ui.object_combo.currentIndexChanged.connect(self.on_object_changed)

        self.levelling.build_tool_ui()

        if self._is_supported_al_target(loaded_obj):
            self.ui.al_frame.setDisabled(False)
            self.levelling._restore_al_radios(loaded_obj)
            self.on_controller_change()
        else:
            self.ui.al_frame.setDisabled(True)

        # a retained (probed/imported) height map was preserved above (its
        # validity was already computed at the top of this method); rebuild
        # the table so the kept points show up again
        if self.levelling.al_heights_valid:
            self.levelling.build_al_table()
            # the slot plots only if 'Plot probing points' is checked
            self.levelling._on_show_probing_geo_sig(True, True)

        self.levelling.on_avoid_exc_holes(
            app_option(self.app, 'tools_al_avoid_exc_holes')
        )

    def on_object_changed(self):

        # load the object
        obj_name = self.ui.object_combo.currentText()

        # Get source object.
        try:
            target_obj = self.app.collection.get_by_name(obj_name)
        except Exception:
            self.app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Could not retrieve object"), str(obj_name)))
            return

        # probe points, heights and probing G-code belong to 1 object (name and
        # identity); forget them when the user selects a different object
        if obj_name != self.levelling._al_target_name or \
                target_obj is not self.levelling._al_target_obj:
            self.levelling._clear_probe_data()

        if self._is_supported_al_target(target_obj):
            self.ui.al_frame.setDisabled(False)

            # Shapes container for the Voronoi cells in Autolevelling
            self.levelling._new_probing_shapes(obj_name)

            self.levelling._restore_al_radios(target_obj)

            # the new container is empty: draw the kept points again
            if self.levelling.al_voronoi_geo_storage:
                self.levelling._on_show_probing_geo_sig(True, True)
        else:
            self.ui.al_frame.setDisabled(True)

    @staticmethod
    def _is_supported_al_target(target_obj):
        if target_obj is None:
            return False
        return (
                (bool(target_obj.is_segmented_gcode) or target_obj.gcode_imported is True) and
                target_obj.obj_options.get('type') in ('Geometry', 'Excellon')
        )

    def to_form(self, storage=None):
        if storage is None:
            storage = self.app.options

        for k in self.levelling.form_fields:
            for option in storage:
                if option.startswith('tools_al_'):
                    if k == option:
                        try:
                            self.levelling.form_fields[k].set_value(storage[option])
                        except Exception:
                            # it may fail for form fields found in the tools tables if there are no rows
                            pass

    def _probing_params(self):
        """The probe parameters, as a comparable dict."""
        target_obj = self.app.collection.get_by_name(self.ui.object_combo.get_value())
        return {'controller': self.ui.al_controller_combo.get_value(), 'units': self.units,
                'travel': self.ui.ptravelz_entry.get_value(), 'depth': self.ui.pdepth_entry.get_value(),
                'feedrate': self.ui.feedrate_probe_entry.get_value(),
                'method': self.ui.al_method_radio.get_value(),
                'target_name': target_obj.obj_options.get('name') if target_obj is not None else None,
                'coords_decimals': getattr(target_obj, 'coords_decimals', None),
                'fr_decimals': getattr(target_obj, 'fr_decimals', None)}

    @staticmethod
    def _probing_code_lines(text):
        # G-code without parenthesised or semicolon comments, in upper case
        return [re.sub(r'\([^)]*\)', '', line).split(';', 1)[0].upper()
                for line in (text or '').splitlines()]

    @classmethod
    def _probing_travel_values(cls, text):
        values = []
        absolute = False
        clear = False
        motion = None
        ended = False
        word = re.compile(r'([GXYZFP])([-+]?(?:\d+\.?\d*|\.\d+))')
        for line in cls._probing_code_lines(text):
            block = ''.join(line.split())
            if not block:
                continue
            if ended:
                return []
            block = re.sub(r'^N[0-9]+', '', block)
            # Only standalone Mach probe logging and program endings are known
            # not to introduce untracked motion or transfer control elsewhere.
            if re.fullmatch(r'M0*(40|41)', block):
                continue
            if re.fullmatch(r'M0*(2|30)', block):
                ended = True
                continue
            if word.sub('', block):
                return []
            words = [(letter, float(number)) for letter, number in word.findall(block)]
            if any(not math.isfinite(number) for letter, number in words):
                return []
            codes = [number for letter, number in words if letter == 'G']
            if 'P' in block and codes != [4]:
                return []
            if any(code not in (0, 1, 4, 17, 20, 21, 31, 38.2, 90, 94) for code in codes):
                return []
            absolute = absolute or 90 in codes
            moves = [code for code in codes if code in (0, 1, 31, 38.2)]
            if len(moves) > 1:
                return []
            if moves:
                motion = moves[0]
            probing = motion in (31, 38.2)
            # A simultaneous Z lift cannot protect the start of an XY move.
            if any(letter in 'XY' for letter, number in words) and (not clear or probing):
                return []
            z = [number for letter, number in words if letter == 'Z']
            if not z:
                if moves and probing:
                    return []
                continue
            if not absolute or motion is None or len(z) != 1 or 4 in codes:
                return []
            if probing:
                if not clear:
                    return []
                clear = False
            else:
                clear = z[0] > 0
                values.extend(z)
        return values if clear else []

    @classmethod
    def _probing_clearance_ok(cls, text):
        values = cls._probing_travel_values(text)
        return bool(values) and all(math.isfinite(value) and value > 0 for value in values)

    @staticmethod
    def _probing_rounded(value, decimals):
        try:
            value = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(value):
            return None
        if isinstance(decimals, int) and not isinstance(decimals, bool) and decimals >= 0:
            return float('%.*f' % (decimals, value))
        return value

    def _probing_is_manual(self):
        snapshot = getattr(self.levelling, '_probing_gcode_snapshot', None)
        return bool(getattr(self.levelling, '_probing_gcode_manual_edit', False)) or \
            (snapshot is not None and self.levelling.probing_gcode_text != snapshot)

    def _probing_text_matches_current(self, text, current):
        """Whether text of unknown origin still matches the current travel, depth and feedrate."""
        if not self._probing_clearance_ok(text):
            return False
        travel = self._probing_rounded(current['travel'], current['coords_decimals'])
        if travel is None or any(not abs(value - travel) <= 1e-9
                                  for value in self._probing_travel_values(text)):
            return False
        command = None
        words = {}
        for line in self._probing_code_lines(text):
            match = re.search(r'(?<![A-Z0-9])G(31|38\.2)(?![0-9])', line)
            if match:
                command = match.group(1)
                words = {letter: float(token) for letter, token in re.findall(
                    r'([ZF])\s*([-+]?(?:INF|NAN)|[-+]?(?:\d+\.?\d*|\.\d+)(?:E[-+]?\d+)?)', line)}
                break
        depth = self._probing_rounded(current['depth'], current['coords_decimals'])
        feed = self._probing_rounded(current['feedrate'], current['fr_decimals'])
        if command is None or depth is None or feed is None or \
                not abs(words.get('Z', math.nan) - depth) <= 1e-9 or \
                not abs(words.get('F', math.nan) - feed) <= 1e-9:
            return False
        if current['controller'] in ('MACH3', 'MACH4') and command == '38.2':
            return False
        return not (current['controller'] == 'LinuxCNC' and command == '31')

    def _prepare_probing_export(self):
        """Refuse (or regenerate) cached probing G-code that no longer matches the parameters.

        Generated text is regenerated when the parameters changed; a manual edit is
        never overwritten: it is exported only while the parameters are unchanged and
        its travel clearance is positive, otherwise the export is refused.
        """
        text = getattr(self.levelling, 'probing_gcode_text', '')
        if not text:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("There is no probing G-code to export."))
            return False

        snapshot = getattr(self.levelling, '_probing_gcode_snapshot', None)
        generated_params = getattr(self.levelling, '_probing_gcode_fingerprint', None)
        current = self._probing_params()

        manual = self._probing_is_manual()
        if manual:
            # a manual edit keeps the parameters its text was generated with (never the
            # fields as they happen to stand when the editor is closed); text without a
            # generated snapshot must instead still match the fields as written
            stale = current != generated_params if generated_params is not None \
                else not self._probing_text_matches_current(text, current)
            if stale:
                self.app.inform.emit(
                    '[ERROR_NOTCL] %s' % _(
                        "The probing G-code was edited manually and the probe parameters changed. "
                        "Export refused; the edited code is kept. Regenerate the probe points to rebuild it."))
                return False

        if manual or (snapshot is not None and text == snapshot and current == generated_params):
            if not self._probing_clearance_ok(text):
                self.app.inform.emit(
                    '[ERROR_NOTCL] %s' % _(
                        "The probing G-code has no positive probe Z travel clearance. Export refused."))
                return False
            return True

        # stale generated text, and legacy text whose provenance cannot be confirmed:
        # rebuild it from the current parameters rather than trusting any part of it
        if self.app.collection.get_by_name(self.ui.object_combo.get_value()) is None:
            regenerated = None
        else:
            storage = (self.levelling.al_voronoi_geo_storage if current['method'] == 'v'
                       else self.levelling.al_bilinear_geo_storage)
            regenerated = self.probing_gcode(storage=storage)
        if regenerated and self._probing_clearance_ok(regenerated):
            self.levelling.probing_gcode_text = regenerated
            return True
        self.app.inform.emit(
            '[ERROR_NOTCL] %s' % _(
                "The probing G-code does not match the current probe parameters "
                "(positive Probe Z travel is required). Export refused."))
        return False

    def on_controller_change(self):
        self.on_controller_change_alter_ui()

        # a manual edit is not silently overwritten by a controller change: keep it and
        # let the export refuse it while the parameters differ, until it is regenerated
        if self.levelling.probing_gcode_text and self._probing_is_manual():
            self.app.inform.emit(
                '[WARNING_NOTCL] %s' % _(
                    "The manually edited probing G-code is kept; it will not be regenerated."))
            return

        # the cached Probing GCode belongs to the previous controller: drop it and build it again for the new one
        # (GRBL gets it's Probing GCode differently, so for GRBL it stays empty)
        self.levelling.probing_gcode_text = ''
        target_obj = self.app.collection.get_by_name(self.ui.object_combo.get_value())
        if target_obj is not None:
            # generate Probing GCode
            al_method = self.ui.al_method_radio.get_value()
            storage = (self.levelling.al_voronoi_geo_storage if al_method == 'v'
                       else self.levelling.al_bilinear_geo_storage)
            self.levelling.probing_gcode_text = self.probing_gcode(storage=storage) or ''

    def on_controller_change_alter_ui(self):
        self.ui.h_gcode_button.show()
        self.ui.view_h_gcode_button.show()
        self.ui.import_heights_button.show()

    def probing_gcode(self, storage):
        """
        :param storage:         either a dict of dicts (voronoi) or a list of tuples (bilinear)
        :return:                Probing GCode
        :rtype:                 str
        """

        target_obj = self.app.collection.get_by_name(self.ui.object_combo.get_value())

        time_str = "{:%A, %d %B %Y at %H:%M}".format(dt.now())

        coords = []
        al_method = self.ui.al_method_radio.get_value()
        # with a machine profile that corrects XY the machine is sent to the work points W = C(D)
        profile = active_profile_of(self.app)
        if al_method == 'v':
            for id_key, value in storage.items():
                x, y = map_point(profile, value['point'].x, value['point'].y)
                coords.append(
                    (
                        self.app.dec_format(x, dec=self.app.decimals),
                        self.app.dec_format(y, dec=self.app.decimals)
                    )
                )
        else:
            for pt in storage:
                x, y = map_point(profile, pt[0], pt[1])
                coords.append(
                    (
                        self.app.dec_format(x, dec=self.app.decimals),
                        self.app.dec_format(y, dec=self.app.decimals)
                    )
                )

        pr_travel = self.ui.ptravelz_entry.get_value()
        probe_fr = self.ui.feedrate_probe_entry.get_value()
        pr_depth = self.ui.pdepth_entry.get_value()
        controller = self.ui.al_controller_combo.get_value()

        if controller not in ('MACH3', 'MACH4', 'LinuxCNC'):
            self.app.log.debug("ToolLevelling.probing_gcode() -> controller not supported")
            return

        text = generate_probing_gcode(
            coords=coords, units=self.units, controller=controller,
            travel=pr_travel, depth=pr_depth, feedrate=probe_fr,
            coords_decimals=target_obj.coords_decimals, fr_decimals=target_obj.fr_decimals,
            name=target_obj.obj_options['name'], version=self.app.version,
            version_date=self.app.version_date, time_str=time_str)
        if not text:
            self.app.log.debug("ToolLevelling.probing_gcode() -> invalid probe parameters")
            self.app.inform.emit(
                '[ERROR_NOTCL] %s' % _(
                    "Probing G-code not generated: Probe Z travel must be a finite positive "
                    "value at the job decimals."))
            return
        # the header names the correction, so that the import of the probe log can map the points back
        full_text = probe_header(profile, self.units) + text
        # remember the exact generated text and its parameters: a later export can tell a
        # stale generated program (regenerated) from a manual edit (kept, then refused)
        self.levelling._probing_gcode_snapshot = full_text
        self.levelling._probing_gcode_fingerprint = {
            'controller': controller, 'units': self.units, 'travel': pr_travel,
            'depth': pr_depth, 'feedrate': probe_fr, 'method': al_method,
            'target_name': target_obj.obj_options.get('name'),
            'coords_decimals': target_obj.coords_decimals, 'fr_decimals': target_obj.fr_decimals}
        self.levelling._probing_gcode_manual_edit = False
        return full_text

    def on_save_probing_gcode(self):
        if not self._prepare_probing_export():
            return 'fail'
        text = self.levelling.probing_gcode_text
        params = self._probing_params()
        _filter_ = app_option(self.app, 'cncjob_save_filters')
        name = "probing_gcode"
        # Resolve the public dialog too: callers can replace the legacy export.
        file_dialog = sys.modules[__package__].FCFileSaveDialog
        try:
            dir_file_to_save = self.app.get_last_save_folder() + '/' + str(name)
            filename, _f = file_dialog.get_saved_filename(
                caption=_("Export Code ..."),
                directory=dir_file_to_save,
                ext_filter=_filter_
            )
        except TypeError:
            filename, _f = file_dialog.get_saved_filename(
                caption=_("Export Code ..."),
                ext_filter=_filter_)

        if filename == '':
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Export cancelled ..."))
            return
        elif text != self.levelling.probing_gcode_text or params != self._probing_params():
            self.app.inform.emit('[WARNING_NOTCL] %s' % _("Probing code or parameters changed. Export cancelled."))
            return 'fail'
        else:
            lines = StringIO(text)
            profile_folder = self.app.options.get('global_machine_profiles_folder') or ''
            gate = gate_file_text(self.app.options.get('global_machine_profile'), profile_folder,
                                  '' if profile_folder else self.app.data_path, text, None,
                                  self.app.app_units)
            report_gate(self.app, gate)
            if not gate.ok:
                self.app.inform.emit('[ERROR_NOTCL] %s' % gate.error)
                return 'fail'
            if gate.note:
                self.app.inform.emit('[WARNING_NOTCL] %s' % gate.note)
            try:
                force_windows_line_endings = app_option(self.app, 'cncjob_line_ending')
                if force_windows_line_endings and sys.platform != 'win32':
                    with open(filename, 'w', newline='\r\n') as f:
                        for line in lines:
                            f.write(line)
                else:
                    with open(filename, 'w') as f:
                        for line in lines:
                            f.write(line)
            except FileNotFoundError:
                self.app.inform.emit('[WARNING_NOTCL] %s' % _("No such file or directory"))
                return
            except PermissionError:
                self.app.inform.emit(
                    '[WARNING] %s' % _("Permission denied, saving not possible.\n"
                                       "Most likely another app is holding the file open and not accessible.")
                )
                return 'fail'

    def on_edit_probing_gcode(self):
        self.app.proc_container.view.set_busy('%s...' % _("Loading"))

        gco = self.levelling.probing_gcode_text
        if gco is None or gco == '':
            self.app.inform.emit('[WARNING_NOTCL] %s...' % _('There is nothing to view'))
            return

        self.gcode_viewer_tab = AppTextEditor(app=self.app, plain_text=True, language='gcode')

        # add the tab if it was closed
        self.app.ui.plot_tab_area.addTab(self.gcode_viewer_tab, '%s' % _("Code Viewer"))
        self.gcode_viewer_tab.setObjectName('code_viewer_tab')

        # delete the absolute and relative position and messages in the infobar
        self.app.ui.update_location_labels(None, None, None, None)

        self.gcode_viewer_tab.code_editor.completer_enable = False
        self.gcode_viewer_tab.buttonRun.hide()

        # Switch plot_area to CNCJob tab
        self.app.ui.plot_tab_area.setCurrentWidget(self.gcode_viewer_tab)

        self.gcode_viewer_tab.t_frame.hide()
        # then append the text from GCode to the text editor
        try:
            self.gcode_viewer_tab.load_text(gco, move_to_start=True, clear_text=True)
        except Exception as e:
            self.app.log.exception('FlatCAMCNCJob.on_edit_probing_gcode() -->%s' % str(e))
            return

        self.gcode_viewer_tab.t_frame.show()
        self.app.proc_container.view.set_idle()

        self.gcode_viewer_tab.buttonSave.hide()
        self.gcode_viewer_tab.buttonOpen.hide()
        self.gcode_viewer_tab.buttonPrint.hide()
        self.gcode_viewer_tab.buttonPreview.hide()
        self.gcode_viewer_tab.buttonReplace.hide()
        self.gcode_viewer_tab.sel_all_cb.hide()
        self.gcode_viewer_tab.entryReplace.hide()

        self.gcode_viewer_tab.button_update_code.show()

        # self.gcode_viewer_tab.code_editor.setReadOnly(True)

        viewer = self.gcode_viewer_tab
        viewer.probing_origin = (getattr(self.levelling, '_probing_gcode_snapshot', None),
                                 getattr(self.levelling, '_probing_gcode_fingerprint', None))
        viewer.button_update_code.clicked.connect(lambda checked=False: self.on_update_probing_gcode(viewer))

        self.app.inform.emit('[success] %s...' % _('Loaded Machine Code into Code Viewer'))

    def on_update_probing_gcode(self, viewer=None):
        if viewer is None:
            viewer = self.gcode_viewer_tab
        text = viewer.code_editor.toPlainText()
        if hasattr(viewer, 'probing_origin'):
            self.levelling._probing_gcode_snapshot, self.levelling._probing_gcode_fingerprint = viewer.probing_origin
        self.levelling.probing_gcode_text = text
        # mark a manual edit, but keep the fingerprint of the text it was edited from:
        # the fields may already have moved on, and must not be adopted for this text
        self.levelling._probing_gcode_manual_edit = \
            text != getattr(self.levelling, '_probing_gcode_snapshot', None)

    def apply_autolevel(self, target_obj=None):
        """
        Apply the probed/imported height map to the currently selected
        CNCJob object's G-code and create a new '<name>_levelled' CNCJob
        object holding the result. The source object is left unchanged.

        Runs on the GUI thread (connected to apply_autolevel_sig, emitted
        from worker threads after a successful probe or height-map
        import), reads the widgets it needs here, then hands the actual
        levelling + object creation off to a worker thread.
        """
        if self.levelling._al_apply_running:
            self.app.inform.emit(
                '[WARNING_NOTCL] %s' % _("Autolevelling apply is already running.")
            )
            return

        if target_obj is None:
            target_obj = self.app.collection.get_by_name(self.ui.object_combo.get_value())
        elif self.app.collection.get_by_name(target_obj.obj_options['name']) is not target_obj:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("The probed object is no longer in the project."))
            return
        al_method = self.ui.al_method_radio.get_value()

        if target_obj is None or target_obj.kind != 'cncjob':
            self.app.inform.emit(
                '[ERROR_NOTCL] %s' % _("No CNCJob object selected for autolevelling.")
            )
            return

        ctx = self.levelling._al_capture_context()
        snapshot = self.levelling._al_capture_apply_input(target_obj, units=ctx.units)
        if snapshot is None:
            return

        def context_current():
            if (self.levelling._al_context_current(ctx) and ctx.target_obj is target_obj and
                    ctx.target_name == target_obj.obj_options['name'] and
                    ctx.units == self.levelling._al_data_units and
                    ctx.units == str(target_obj.units).upper()):
                return True
            self.app.inform.emit('[ERROR_NOTCL] %s' % _(
                "The height map or its CNCJob context changed. Apply autolevelling again."))
            return False

        if not context_current():
            return
        self.levelling._al_apply_running = True

        def worker_task():
            try:
                with self.app.proc_container.new('%s...' % _("Autolevelling")):
                    if not context_current():
                        return
                    diagnostics = []
                    tools_gcode = self.levelling.autolevell_gcode(
                        target_obj, al_method, snapshot=snapshot, diagnostics=diagnostics)
                    if tools_gcode is None:
                        return

                    outname = target_obj.obj_options['name'] + '_levelled'

                    def obj_init(new_obj, app_obj):
                        if not context_current():
                            return 'fail'
                        # copy over the tools/options needed to reconstruct the source_file,
                        # gcode_parsed (plot) and solid_geometry from the levelled per-tool
                        # G-code, exactly as export_gcode()/plot() rebuild them for any other
                        # CNCJob object.
                        #
                        # CNCJobObject.ser_attrs (appObjects/CNCJobObject.py) is the list used
                        # to save/load a project, but it does not cover everything gcode_parse()
                        # / codes_split() need (pp_geometry_name, pp_excellon_name,
                        # pp_solderpaste_name, exc_tools aren't in it - project load rebuilds
                        # those separately), so it isn't a drop-in replacement here; the explicit
                        # list below is extended instead of switching to ser_attrs.
                        new_obj.obj_options.update(
                            {k: v for k, v in target_obj.obj_options.items() if k != 'name'}
                        )
                        new_obj.units = target_obj.units
                        new_obj.used_tools = list(target_obj.used_tools)
                        new_obj.gc_start = target_obj.gc_start
                        new_obj.prepend_snippet = target_obj.prepend_snippet
                        new_obj.append_snippet = target_obj.append_snippet
                        new_obj.is_segmented_gcode = target_obj.is_segmented_gcode
                        new_obj.pp_geometry_name = target_obj.pp_geometry_name
                        new_obj.pp_excellon_name = target_obj.pp_excellon_name
                        new_obj.pp_solderpaste_name = target_obj.pp_solderpaste_name
                        # the text of the new job is made from the text of the source: the same preprocessor wrote
                        # it and it has the same decimals, so a units change of the new job uses the right rule
                        new_obj.text_pp_name = target_obj.text_pp_name
                        new_obj.coords_decimals = target_obj.coords_decimals
                        new_obj.fr_decimals = target_obj.fr_decimals
                        new_obj.units_decimals = deepcopy(target_obj.units_decimals)
                        new_obj.exc_tools = deepcopy_keep_geometry(target_obj.exc_tools)
                        # deepcopy(target_obj.tools) also carries over each tool's
                        # 'solid_geometry' unchanged, on purpose: levelling only ever
                        # rewrites the Z word of cutting moves, never X/Y, so the XY
                        # footprint stays identical to the source object's.
                        new_obj.tools = deepcopy_keep_geometry(target_obj.tools)

                        # accumulate the object-level gcode / gcode_parsed across all tools,
                        # in target_obj.tools order (the same order export_gcode() concatenates
                        # them into source_file); gcode_parse() only ever sets self.gcode_parsed
                        # from self.gcode, so calling it once per tool and keeping only the last
                        # result would silently drop every other tool's geometry
                        total_gcode = ''
                        total_gcode_parsed = []
                        if target_obj.gcode_imported is True:
                            self._al_imported_result(new_obj, target_obj, tools_gcode)
                            return
                        for tooluid, levelled_text in tools_gcode.items():
                            if tooluid not in new_obj.tools:
                                continue
                            # gcode_parse() parses self.gcode (not the per-tool dict), so it
                            # has to be set as the "current" gcode for the duration of the call
                            new_obj.gcode = levelled_text
                            tool_gcode_parsed = new_obj.gcode_parse(
                                tool_data=new_obj.tools[tooluid].get('data', {})
                            )
                            new_obj.tools[tooluid]['gcode_parsed'] = tool_gcode_parsed
                            new_obj.tools[tooluid]['gcode'] = levelled_text

                            total_gcode += levelled_text
                            total_gcode_parsed += tool_gcode_parsed

                        new_obj.gcode = total_gcode
                        new_obj.gcode_parsed = total_gcode_parsed
                        new_obj.create_geometry()

                    if not context_current():
                        return
                    ret = self.new_object('cncjob', outname, obj_init, source=target_obj)
                    if ret == 'fail':
                        self.app.inform.emit(
                            '[ERROR_NOTCL] %s' % _("Failed to create the levelled CNCJob object.")
                        )
                        return

                    if diagnostics and context_current():
                        self.al_result_ready_sig.emit({
                            'kind': 'coverage', 'context': ctx, 'warnings': diagnostics})
                    self.app.inform.emit('[success] %s' % _("Finished autolevelling."))
            finally:
                self.levelling._al_apply_running = False

        self.app.worker_task.emit({'fcn': worker_task, 'params': []})

    @staticmethod
    def _al_imported_result(new_obj, target_obj, tools_gcode):
        """
        Fill the levelled job of an imported G-code file. The text of the blocks is the whole levelled program
        (the blocks are slices of it, no tool holds the text of another), it is parsed once and the parsed moves are
        given to the block they come from.
        """
        from appParsers.ParseGCode import parse_gcode

        new_obj.gcode_imported = True
        new_obj.gcode_encoding = target_obj.gcode_encoding
        texts ={key: text for key, text in tools_gcode.items() if key in new_obj.tools}
        total_gcode = ''.join(texts.values())
        for key, text in texts.items():
            new_obj.tools[key]['gcode'] = text

        parsed = parse_gcode(total_gcode, steps_per_circle=new_obj.steps_per_circle,
                             default_tooldia=float(new_obj.obj_options.get('tooldia') or 0.0),
                             target_units=str(new_obj.units).upper(), scan_features=True)
        blocks = list(parsed['tools'].values())
        by_order = len(blocks) == len(texts)
        total_gcode_parsed = []
        for index, key in enumerate(texts):
            if by_order:
                block = blocks[index]
            else:
                tool_no = new_obj.tools[key].get('tool')
                block = next((b for b in blocks if b.get('tool') == tool_no), None)
            new_obj.tools[key]['gcode_parsed'] = list(block['gcode_parsed']) if block else []
            total_gcode_parsed += new_obj.tools[key]['gcode_parsed']

        new_obj.gcode = total_gcode
        new_obj.gcode_parsed = total_gcode_parsed
        # this runs in the worker thread: scan the new text now, so the next Transform finds it ready
        # the parse result fits only if the job's program is the parsed text, in the same order
        if new_obj.program_text() == total_gcode:
            new_obj.cache_program_features(parsed['features'])
        else:
            new_obj.prepare_program_features()
        new_obj.travel_distance = target_obj.travel_distance
        new_obj.routing_time = target_obj.routing_time
        new_obj.create_geometry()

    def ui_connect(self):
        self.ui.al_add_button.clicked.connect(self.levelling.on_add_al_probepoints)
        self.ui.show_al_table.stateChanged.connect(self.levelling.on_show_al_table)

    def ui_disconnect(self):
        try:
            self.ui.al_add_button.clicked.disconnect()
        except (TypeError, AttributeError):
            pass

        try:
            self.ui.show_al_table.stateChanged.disconnect()
        except (TypeError, AttributeError):
            pass

    def reset_fields(self):
        self.levelling.al_heights_valid = False
        self.ui.object_combo.setRootModelIndex(self.app.collection.index(0, 0, QtCore.QModelIndex()))

    # the application calls these 3 on the plugin (AppTool.connect_selection_signal(), ObjectCollection)
    def on_object_selection_changed(self, current, previous):
        self.levelling.on_object_selection_changed(current, previous)

    def on_object_deleted(self, obj):
        self.levelling.on_object_deleted(obj)

    def on_all_objects_deleted(self):
        self.levelling.on_all_objects_deleted()
