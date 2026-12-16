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

from PyQt6 import QtWidgets, QtCore
from appGUI.GUIElements import checkbox_column_width, FCTableCheckBox
from appGUI.ObjectUI import GerberObjectUI
from appParsers.ParseGerber import Gerber, drop_placeholder_record_keys
from appParsers.gerber_attributes import attribute_changes, merge_to_table, remap_to_ids
from appObjects.AppObjectTemplate import FlatCAMObj, OffsetUiMixin, PropertiesPanelMixin, ObjectDeleted

from camlib import flatten_shapely_geometry, deepcopy_keep_geometry, merge_zones
from appCommon.ExclusionZones import copy_zones

from shapely import MultiLineString, LinearRing, MultiPolygon, Polygon, LineString, Point
from shapely.ops import unary_union
from appParsers.DXF.writer import build_dxf

import re
import numpy as np
import shapely
from copy import deepcopy

from appHandlers.appHistory import history_of
import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


class GerberObject(OffsetUiMixin, PropertiesPanelMixin, FlatCAMObj, Gerber):
    """
    Represents Gerber code.
    """
    # Dispatch metadata, read by AppObject, ObjectCollection and appPlotManager instead of kind chains.
    # status_color: color of the object name in the status bar message (None: no message).
    status_color = 'green'
    source_exporter = 'export_gerber'
    # tool_option_prefix: extra application options (with this prefix) copied into obj_options on creation.
    tool_option_prefix = 'tools_iso_'
    # inherits_mill_options: the tools_mill_* and tools_* options are copied into obj_options on creation.
    inherits_mill_options = True
    # has_plot_colors: the object has user settable fill / outline plot colors.
    has_plot_colors = True
    # plot_default_fill_option / plot_default_line_option: option keys of the colors restored by "Default".
    plot_default_fill_option = 'gerber_plot_fill'
    plot_default_line_option = 'gerber_plot_line'
    # alpha_fill_option: option key whose color alpha is the default alpha level.
    # default_alpha_level: fixed default alpha level when alpha_fill_option is None.
    alpha_fill_option = 'gerber_plot_fill'
    default_alpha_level = None
    replotApertures = QtCore.pyqtSignal()

    do_buffer_signal = QtCore.pyqtSignal()

    ui_type = GerberObjectUI

    def __init__(self, name, app):
        self.app = app
        self.decimals = self.app.decimals

        # the fixed number of the preference, for the code that needs one; the parser follows the preferences
        # (Adaptive / Fixed) circle by circle
        self.circle_steps = int(self._app_option("gerber_circle_steps"))

        Gerber.__init__(self, steps_per_circle=None, app=app)
        FlatCAMObj.__init__(self, name, app=app)

        self.kind = "gerber"

        # The 'name' is already in self.obj_options from FlatCAMObj
        # Automatically updates the UI
        self.obj_options.update({
            "plot": True,
            "multicolored": False,
            "solid": False,
            "noncoppermargin": 0.0,
            "noncopperrounded": False,
            "bboxmargin": 0.0,
            "bboxrounded": False,
            "aperture_display": False,
            "follow": False,
            "milling_type": 'cl',
        })


        self.follow = False

        self.apertures_row = 0

        # store the source file here
        self.source_file = ""

        # list of rows with apertures plotted
        self.marked_rows = []

        # dict to store the polygons selected for isolation; key is the shape added to be plotted and value is the poly
        self.poly_dict = {}

        # store the status of grid snapping
        self.grid_status_memory = None

        self.units_found = self.app.app_units

        self.fill_color = self._app_option('gerber_plot_fill')
        self.outline_color = self._app_option('gerber_plot_line')
        self.alpha_level = 'bf'

        # keep track if the UI is built, so we don't have to build it every time
        self.ui_build = False

        # aperture marking storage
        self.mark_shapes_storage = {}

        # Attributes to be included in serialization
        # Always append to it because it carries contents
        # from predecessors.
        self.ser_attrs = ['obj_options', 'kind', 'fill_color', 'outline_color', 'alpha_level',
                          'exclusion_zones', 'zones_always_drawn'] + self.ser_attrs

    def copy_from(self, src):
        """
        Make this (new, empty) Gerber a copy of ``src``. Used by both copy paths of AppObjectOps
        (``on_copy_command`` and ``on_copy_object2``). Everything is deep-copied, nothing mutable is shared with
        ``src``: the geometry fields go through deepcopy_keep_geometry() (new containers, the immutable Shapely
        geometries are shared).

        Copied: solid_geometry, follow_geometry, tools (the apertures with their geometry), aperture_macros,
        source_file, export_as_regions (the apertures of a region-exported object do not describe its geometry,
        the copy must keep exporting regions), multigeo, int_digits / frac_digits (the number format, serialized
        with the project) and units (``new_object`` converts them to the app units if they differ).

        Not copied, on purpose: obj_options (the new object takes the current app defaults, as every new
        object) and the UI / plot state (colors, marked apertures, selection).

        The 2 old paths differed: ``on_copy_command`` lost aperture_macros, ``on_copy_object2`` lost
        follow_geometry and source_file; both lost multigeo and the number format. The union of both is copied.
        The caller keeps its own checks (``on_copy_object2`` fails on an object without apertures).

        :param src: the GerberObject to copy
        :return:    None
        """
        self.solid_geometry = deepcopy_keep_geometry(src.solid_geometry)
        self.follow_geometry = deepcopy_keep_geometry(getattr(src, 'follow_geometry', self.follow_geometry))
        self.tools = deepcopy_keep_geometry(src.tools)
        self.aperture_macros = deepcopy(getattr(src, 'aperture_macros', self.aperture_macros))
        self.source_file = deepcopy(getattr(src, 'source_file', self.source_file))
        self.export_as_regions = bool(getattr(src, 'export_as_regions', False))
        # the copied records keep their 'seq' numbers
        self.records_in_order = getattr(src, 'records_in_order', False) is True
        # the X2 / X3 attributes: the 'to' ids of the copied records refer to the table
        for name in ('attributes', 'to_attributes', 'file_attributes'):
            if hasattr(src, name):
                setattr(self, name, deepcopy(getattr(src, name)))
        self.int_digits = getattr(src, 'int_digits', self.int_digits)
        self.frac_digits = getattr(src, 'frac_digits', self.frac_digits)
        self.units = getattr(src, 'units', self.units)
        self.exclusion_zones = copy_zones(getattr(src, 'exclusion_zones', None))
        self.zones_always_drawn = bool(getattr(src, 'zones_always_drawn', False))

    def set_ui(self, ui):
        """
        Maps options with GUI inputs.
        Connects GUI events to methods.

        :param ui: GUI object.
        :type ui: GerberObjectUI
        :return: None
        """
        FlatCAMObj.set_ui(self, ui)
        self.app.log.debug("GerberObject.set_ui()")

        self.units = self.app.app_units.upper()

        self.replotApertures.connect(self.on_mark_cb_click_table)

        self.form_fields.update({
            "plot": self.ui.plot_cb,
            "multicolored": self.ui.multicolored_cb,
            "solid": self.ui.solid_cb,
            "noncoppermargin": self.ui.noncopper_margin_entry,
            "noncopperrounded": self.ui.noncopper_rounded_cb,
            "bboxmargin": self.ui.bbmargin_entry,
            "bboxrounded": self.ui.bbrounded_cb,
            "aperture_display": self.ui.aperture_table_visibility_cb,
            "follow": self.ui.follow_cb
        })

        # Fill form fields only on object create
        self.to_form()

        assert isinstance(self.ui, GerberObjectUI), \
            "Expected a GerberObjectUI, got %s" % type(self.ui)

        # #############################################################################
        # ############################ SIGNALS ########################################
        # #############################################################################
        self.ui.level.toggled.connect(self.on_level_changed)

        self.ui.plot_cb.stateChanged.connect(self.on_plot_cb_click)
        self.ui.solid_cb.stateChanged.connect(self.on_solid_cb_click)
        self.ui.multicolored_cb.stateChanged.connect(self.on_multicolored_cb_click)

        # Editor
        self.ui.editor_button.clicked.connect(lambda: self.app.on_editing_start())

        # Properties
        self.ui.info_button.toggled.connect(self.on_properties)
        self.ui.view_3d_button.clicked.connect(lambda: self.app.pcb_viewer_tool.run(toggle=False, source=self))
        self.calculations_finished.connect(self.update_area_chull)
        self.ui.treeWidget.itemExpanded.connect(self.on_properties_expanded)
        self.ui.treeWidget.itemCollapsed.connect(self.on_properties_expanded)

        # Tools
        self.ui.iso_button.clicked.connect(lambda: self.app.isolation_tool.run(toggle=True))
        self.ui.generate_cutout_button.clicked.connect(lambda: self.app.cutout_tool.run(toggle=True))
        self.ui.generate_film_button.clicked.connect(lambda: self.app.film_tool.run(toggle=True))
        self.ui.generate_ncc_button.clicked.connect(lambda: self.app.ncclear_tool.run(toggle=True))
        self.ui.generate_follow_button.clicked.connect(lambda: self.app.follow_tool.run(toggle=True))

        # Utilities
        self.ui.generate_bb_button.clicked.connect(self.on_generatebb_button_click)
        self.ui.generate_noncopper_button.clicked.connect(self.on_generate_non_copper_button_click)
        self.ui.util_button.clicked.connect(lambda st: self.ui.util_frame.show() if st else self.ui.util_frame.hide())

        self.ui.aperture_table_visibility_cb.stateChanged.connect(self.on_aperture_table_visibility_change)
        self.ui.follow_cb.stateChanged.connect(self.on_follow_cb_click)

        self.do_buffer_signal.connect(self.on_generate_buffer)

        # Show/Hide Advanced Options
        app_mode = self._app_option("global_app_level")
        self.change_level(app_mode)

        if self._app_option("gerber_buffering") == 'no':
            self.ui.create_buffer_button.show()
            try:
                self.ui.create_buffer_button.clicked.disconnect(self.on_generate_buffer)
            except TypeError:
                pass
            self.ui.create_buffer_button.clicked.connect(self.on_generate_buffer)
        else:
            self.ui.create_buffer_button.hide()

        # set initial state of the aperture table and associated widgets
        self.on_aperture_table_visibility_change()

        self.units_found = self.app.app_units

        self.set_offset_values()

    def on_level_changed(self, checked):
        if not checked:
            self.ui.level.setText('%s' % _('Beginner'))
            self.ui.level.setStyleSheet("""
                                                QToolButton
                                                {
                                                    color: green;
                                                }
                                                """)

            self.ui.tools_table_label.hide()
            self.ui.tt_frame.hide()
            self.ui.aperture_table_visibility_cb.set_value(False)
            self.ui.aperture_table_visibility_cb.hide()

            self.ui.follow_cb.hide()
        else:
            self.ui.level.setText('%s' % _('Advanced'))
            self.ui.level.setStyleSheet("""
                                                QToolButton
                                                {
                                                    color: red;
                                                }
                                                """)

            self.ui.tools_table_label.show()
            self.ui.tt_frame.show()
            self.ui.aperture_table_visibility_cb.show()

            self.ui.follow_cb.show()

    def build_ui(self):
        FlatCAMObj.build_ui(self)

        if self.ui.aperture_table_visibility_cb.get_value() and self.ui_build is False:
            self.ui_build = True

            try:
                # if connected, disconnect the signal from the slot on item_changed as it creates issues
                self.ui.apertures_table.itemChanged.disconnect()
            except (TypeError, AttributeError):
                pass

            self.apertures_row = 0

            sort = []
            for k in list(self.tools.keys()):
                sort.append(int(k))
            sorted_apertures = sorted(sort)

            n = len(sorted_apertures)
            self.ui.apertures_table.setRowCount(n)

            for ap_code in sorted_apertures:
                # ap_code = str(ap_code)

                # ------------------------ Aperture ID ----------------------------------------------------------------
                ap_id_item = QtWidgets.QTableWidgetItem('%d' % int(self.apertures_row + 1))
                ap_id_item.setFlags(QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled)
                self.ui.apertures_table.setItem(self.apertures_row, 0, ap_id_item)  # Tool name/id

                # ------------------------ Aperture CODE --------------------------------------------------------------
                ap_code_item = QtWidgets.QTableWidgetItem(str(ap_code))
                ap_code_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)

                # ------------------------ Aperture TYPE --------------------------------------------------------------
                ap_type_item = QtWidgets.QTableWidgetItem(str(self.tools[ap_code]['type']))
                ap_type_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)

                if str(self.tools[ap_code]['type']) == 'R' or str(self.tools[ap_code]['type']) == 'O':
                    ap_dim_item = QtWidgets.QTableWidgetItem(
                        '%.*f, %.*f' % (self.decimals, self.tools[ap_code]['width'],
                                        self.decimals, self.tools[ap_code]['height']
                                        )
                    )
                    ap_dim_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
                elif str(self.tools[ap_code]['type']) == 'P':
                    ap_dim_item = QtWidgets.QTableWidgetItem(
                        '%.*f, %.*f' % (self.decimals, self.tools[ap_code]['diam'],
                                        self.decimals, self.tools[ap_code]['nVertices'])
                    )
                    ap_dim_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)
                else:
                    ap_dim_item = QtWidgets.QTableWidgetItem('')
                    ap_dim_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)

                # ------------------------ Aperture SIZE --------------------------------------------------------------
                try:
                    if self.tools[ap_code]['size'] is not None:
                        ap_size_item = QtWidgets.QTableWidgetItem(
                            '%.*f' % (self.decimals, float(self.tools[ap_code]['size'])))
                    else:
                        ap_size_item = QtWidgets.QTableWidgetItem('')
                except KeyError:
                    ap_size_item = QtWidgets.QTableWidgetItem('')
                ap_size_item.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled)

                # ------------------------ Aperture MARK --------------------------------------------------------------
                mark_item = FCTableCheckBox()
                # if self.ui.aperture_table_visibility_cb.isChecked():
                #     mark_item.setChecked(True)

                self.ui.apertures_table.setItem(self.apertures_row, 1, ap_code_item)  # Aperture Code
                self.ui.apertures_table.setItem(self.apertures_row, 2, ap_type_item)  # Aperture Type
                self.ui.apertures_table.setItem(self.apertures_row, 3, ap_size_item)   # Aperture Dimensions
                self.ui.apertures_table.setItem(self.apertures_row, 4, ap_dim_item)   # Aperture Dimensions

                empty_plot_item = QtWidgets.QTableWidgetItem('')
                empty_plot_item.setFlags(~QtCore.Qt.ItemFlag.ItemIsSelectable | QtCore.Qt.ItemFlag.ItemIsEnabled)
                self.ui.apertures_table.setItem(self.apertures_row, 5, empty_plot_item)
                self.ui.apertures_table.setCellWidget(self.apertures_row, 5, mark_item)

                self.apertures_row += 1

            self.ui.apertures_table.selectColumn(0)
            self.ui.apertures_table.resizeColumnsToContents()
            self.ui.apertures_table.resizeRowsToContents()

            vertical_header = self.ui.apertures_table.verticalHeader()
            # vertical_header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
            vertical_header.hide()
            self.ui.apertures_table.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

            horizontal_header = self.ui.apertures_table.horizontalHeader()
            horizontal_header.setMinimumSectionSize(10)
            horizontal_header.setDefaultSectionSize(70)
            horizontal_header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
            horizontal_header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
            horizontal_header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
            horizontal_header.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
            horizontal_header.setSectionResizeMode(4,  QtWidgets.QHeaderView.ResizeMode.Stretch)
            horizontal_header.setSectionResizeMode(5, QtWidgets.QHeaderView.ResizeMode.Fixed)
            horizontal_header.resizeSection(5, checkbox_column_width())
            self.ui.apertures_table.setColumnWidth(5, checkbox_column_width())

            self.ui.apertures_table.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.ui.apertures_table.setSortingEnabled(False)
            self.ui.apertures_table.setMinimumHeight(self.ui.apertures_table.getHeight())
            self.ui.apertures_table.setMaximumHeight(self.ui.apertures_table.getHeight())

            # update the 'mark' checkboxes state according to what is stored in the self.marked_rows list
            if self.marked_rows:
                for row in range(self.ui.apertures_table.rowCount()):
                    try:
                        self.ui.apertures_table.cellWidget(row, 5).set_value(self.marked_rows[row])
                    except IndexError:
                        pass

            self.ui_connect()

    def ui_connect(self):
        for row in range(self.ui.apertures_table.rowCount()):
            try:
                self.ui.apertures_table.cellWidget(row, 5).clicked.disconnect(self.on_mark_cb_click_table)
            except (TypeError, AttributeError):
                pass
            self.ui.apertures_table.cellWidget(row, 5).clicked.connect(self.on_mark_cb_click_table)

        try:
            self.ui.mark_all_cb.clicked.disconnect(self.on_mark_all_click)
        except (TypeError, AttributeError):
            pass
        self.ui.mark_all_cb.clicked.connect(self.on_mark_all_click)

    def ui_disconnect(self):
        for row in range(self.ui.apertures_table.rowCount()):
            try:
                self.ui.apertures_table.cellWidget(row, 5).clicked.disconnect()
            except (TypeError, AttributeError):
                pass

        try:
            self.ui.mark_all_cb.clicked.disconnect(self.on_mark_all_click)
        except (TypeError, AttributeError):
            pass

    def on_properties(self, state):
        if state:
            self.ui.info_frame.show()
        else:
            self.ui.info_frame.hide()
            return

        self.ui.treeWidget.clear()
        self.add_properties_items(obj=self, treeWidget=self.ui.treeWidget)

        # make sure that the FCTree widget columns are resized to content
        self.ui.treeWidget.resize_sig.emit()

    def on_generate_buffer(self):
        self.app.inform.emit('[WARNING_NOTCL] %s...' % _("Buffering solid geometry"))

        def buffer_task():
            with self.app.proc_container.new('%s ...' % _("Buffering")):
                with history_of(self.app).snapshot(_("Buffer"), [self]):
                    output = self.app.pool.apply_async(self.buffer_handler, args=([self.solid_geometry]))
                    self.solid_geometry = output.get()

                self.app.inform.emit('[success] %s' % _("Done."))
                self.plot_single_object.emit()

        self.app.worker_task.emit({'fcn': buffer_task, 'params': []})

    @staticmethod
    def buffer_handler(geo):
        new_geo = geo
        if isinstance(new_geo, list):
            new_geo = MultiPolygon(new_geo)

        new_geo = new_geo.buffer(0.0000001)
        new_geo = new_geo.buffer(-0.0000001)

        return new_geo

    def on_generate_non_copper_button_click(self, *args):
        self.app.defaults.report_usage("GerberObject.on_generate_non_copper_button_click")

        self.read_form()
        name = self.obj_options["name"] + "_noncopper"

        def geo_init(geo_obj, app_obj):
            assert geo_obj.kind == 'geometry', "Expected a Geometry object got %s" % type(geo_obj)

            if isinstance(self.solid_geometry, list):
                try:
                    self.solid_geometry = MultiPolygon(self.solid_geometry)
                except Exception:
                    self.solid_geometry = unary_union(self.solid_geometry)

            bounding_box = self.solid_geometry.envelope.buffer(float(self.obj_options["noncoppermargin"]))
            if not self.obj_options["noncopperrounded"]:
                bounding_box = bounding_box.envelope
            non_copper_diff = bounding_box.difference(self.solid_geometry)
            flattened_non_copper = flatten_shapely_geometry(non_copper_diff)

            if (flattened_non_copper is None or
                    (not isinstance(flattened_non_copper, list) and flattened_non_copper.is_empty)):
                app_obj.inform.emit("[ERROR_NOTCL] %s" % _("Operation could not be done."))
                return "fail"
            geo_obj.tools[1]['solid_geometry'] = flattened_non_copper

        self.app.app_obj.new_object("geometry", name, geo_init)

    def on_generatebb_button_click(self, *args):
        self.app.defaults.report_usage("gerber_on_generatebb_button")
        self.read_form()
        name = self.obj_options["name"] + "_bbox"

        def geo_init(geo_obj, app_obj):
            assert geo_obj.kind == 'geometry', "Expected a Geometry object got %s" % type(geo_obj)

            if isinstance(self.solid_geometry, list):
                try:
                    self.solid_geometry = MultiPolygon(self.solid_geometry)
                except Exception:
                    self.solid_geometry = unary_union(self.solid_geometry)

            distance = float(self.obj_options["bboxmargin"])

            # Bounding box with rounded corners
            if distance >= 0:
                if isinstance(self.solid_geometry, Polygon):
                    bounding_box = self.solid_geometry.buffer(distance).exterior
                elif isinstance(self.solid_geometry, MultiPolygon):
                    try:
                        bounding_box = self.solid_geometry.buffer(distance).exterior
                    except Exception:
                        bounding_box = self.solid_geometry.envelope.buffer(distance)
                else:
                    bounding_box = self.solid_geometry.envelope.buffer(distance)
            else:
                if isinstance(self.solid_geometry, Polygon):
                    bounding_box = self.solid_geometry.buffer(abs(distance*2)).interiors
                elif isinstance(self.solid_geometry, MultiPolygon):
                    try:
                        bounding_box = self.solid_geometry.buffer(abs(distance*2)).interiors
                    except Exception:
                        bounding_box = self.solid_geometry.envelope.buffer(abs(distance*2)).interiors
                else:
                    bounding_box = self.solid_geometry.envelope.buffer(abs(distance*2)).interiors
                bounding_box = unary_union(bounding_box).buffer(-distance).exterior

            if not self.obj_options["bboxrounded"]:  # Remove rounded corners
                bounding_box = bounding_box.envelope

            if bounding_box is None or bounding_box.is_empty:
                app_obj.inform.emit("[ERROR_NOTCL] %s" % _("Operation could not be done."))
                return "fail"

            bounding_box_flattened = flatten_shapely_geometry(bounding_box)
            geo_obj.tools[1]['solid_geometry'] = bounding_box_flattened

        self.app.app_obj.new_object("geometry", name, geo_init)

    def on_plot_cb_click(self, *args):
        if self.muted_ui:
            return
        if self.ui.plot_cb.get_value():
            self.app.set_plot_visibility([self], [])
        else:
            self.app.set_plot_visibility([], [self])

    def on_solid_cb_click(self, *args):
        if self.muted_ui:
            return
        self.read_form_item('solid')
        self.plot()

    def on_multicolored_cb_click(self, *args):
        if self.muted_ui:
            return
        self.read_form_item('multicolored')
        self.plot()

    def on_follow_cb_click(self):
        if self.muted_ui:
            return
        self.read_form_item('follow')
        self.plot()

    def on_aperture_table_visibility_change(self):
        if self.ui.aperture_table_visibility_cb.isChecked():
            # add the shapes storage for marking apertures
            for ap_code in self.tools:
                self.mark_shapes_storage[ap_code] = []

            self.ui.apertures_table.setVisible(True)
            self.mark_shapes.enabled = True

            self.ui.mark_all_cb.setVisible(True)
            self.ui.mark_all_cb.setChecked(False)
            self.build_ui()
        else:
            self.ui.apertures_table.setVisible(False)
            self.ui.mark_all_cb.setVisible(False)

            # on hide disable all mark plots
            try:
                for row in range(self.ui.apertures_table.rowCount()):
                    self.ui.apertures_table.cellWidget(row, 5).set_value(False)
                self.clear_plot_apertures()
                self.mark_shapes.enabled = False
            except Exception as e:
                self.app.log.exception(" GerberObject.on_aperture_visibility_changed() --> %s" % str(e))

    def convert_units(self, units, exact: bool = False):
        """
        Converts the units of the object by scaling dimensions in all geometry
        and options.

        :param units: Units to which to convert the object: "IN" or "MM".
        :type units: str
        :param exact: Use explicit conversion rather than the import guard. Neither path rounds.
        :return: Scaling factor or 'fail' in exact mode; None for imports.
        """

        # units conversion to get a conversion should be done only once even if we found multiple
        # units declaration inside a Gerber file (it can happen to find also the obsolete declaration)
        if not exact and self.conversion_done is True:
            self.app.log.debug("Gerber units conversion cancelled. Already done.")
            return

        self.app.log.debug("FlatCAMObj.GerberObject.convert_units()")

        if exact:
            from appCommon.units_registry import CONVERTED_KINDS, convert_dimension, object_option_kind, unit_factor

            # The options (bboxmargin, noncoppermargin, the tools_* copies, ...) are lengths stored beside the
            # geometry: an explicit conversion scales them with it. They are checked before the geometry moves.
            scale = unit_factor(self.units, units)
            converted = {}
            if scale is not None:
                try:
                    for key, value in self.obj_options.items():
                        kind = object_option_kind(key, self.obj_options, 'gerber')
                        if kind in CONVERTED_KINDS:
                            converted[key] = convert_dimension(key, kind, value, scale)
                except ValueError as error:
                    from appHandlers.appUnits import UnitConversionRefusal
                    message = '%s: %s' % (self.obj_options['name'], error)
                    self.app.log.error(message)
                    return UnitConversionRefusal(message)
            factor = Gerber.convert_units(self, units, exact=True)
            if factor == 'fail':
                return 'fail'
            for key, value in converted.items():
                self.obj_options[key] = value
            return factor
        Gerber.convert_units(self, units)

        # self.obj_options['isotd_list'] = float(self.obj_options['isotd_list']) * factor
        # self.obj_options['bboxmargin'] = float(self.obj_options['bboxmargin']) * factor

    def plot(self, kind=None, **kwargs):
        """

        :param kind:    Not used, for compatibility with the plot method for other objects
        :param kwargs:  Color and face_color, visible
        :return:
        """
        # self.app.log.debug(str(inspect.stack()[1][3]) + " --> GerberObject.plot()")

        # Does all the required setup and returns False
        # if the 'ptint' option is set to False.
        if not FlatCAMObj.plot(self):
            return

        if 'color' in kwargs:
            color = kwargs['color']
        else:
            color = self.outline_color

        if 'face_color' in kwargs:
            face_color = kwargs['face_color']
        else:
            face_color = self.fill_color

        if 'visible' not in kwargs:
            visible = self.obj_options['plot']
        else:
            visible = kwargs['visible']

        # if the Follow Geometry checkbox is checked then plot only the follow geometry
        if self.obj_options['follow']:
            geometry = self.follow_geometry
        else:
            geometry = self.solid_geometry

        random_color = self.random_color
        # one lookup per plot, not one per polygon
        no_outline = self._app_option("gerber_plot_line_enable") is False

        try:
            plot_geometry = geometry.geoms if isinstance(geometry, (MultiPolygon, MultiLineString)) else geometry
            try:
                batch = []
                for g in plot_geometry:
                    if self.obj_options["solid"]:
                        used_color = color
                        used_face_color = random_color() if self.obj_options['multicolored'] else face_color
                    else:
                        used_color = random_color() if self.obj_options['multicolored'] else 'black'
                        used_face_color = None

                    if no_outline:
                        used_color = None
                    if isinstance(g, (Polygon, LineString)):
                        batch.append({
                            'shape': g, 'color': used_color, 'face_color': used_face_color
                        })
                    elif isinstance(g, LinearRing):
                        batch.append({
                            'shape': LineString(g), 'color': used_color, 'face_color': used_face_color
                        })

                if batch:
                    self.add_shapes_batch(batch, visible=visible)

            except TypeError:
                # Single geometry, not iterable
                if self.obj_options["solid"]:
                    used_color = color
                    used_face_color = random_color() if self.obj_options['multicolored'] else face_color
                else:
                    used_color = random_color() if self.obj_options['multicolored'] else 'black'
                    used_face_color = None

                if no_outline:
                    used_color = None
                if isinstance(plot_geometry, (Polygon, LineString)):
                    self.add_shape(shape=plot_geometry, color=used_color, face_color=used_face_color, visible=visible)
                elif isinstance(plot_geometry, LinearRing):
                    plot_geometry = LineString(plot_geometry)
                    self.add_shape(shape=plot_geometry, color=used_color, face_color=used_face_color, visible=visible)

            if not self.defer_redraw:
                self.shapes.redraw()
            self.mark_full_plot()
        except (ObjectDeleted, AttributeError):
            self.shapes.clear(update=True)
        except Exception:
            self.app.log.error("Gerber plot failed: solid=%s follow=%s visible=%s",
                               self.obj_options['solid'], self.obj_options['follow'], visible, exc_info=True)

    def plot_aperture(self, only_flashes=False, run_thread=False, **kwargs):
        """

        :param only_flashes:    plot only flashed
        :param run_thread:      if True run the aperture plot as a thread in a worker
        :param kwargs:          color, visible, redraw (defaults to True)
        :return:
        """

        # log.debug(str(inspect.stack()[1][3]) + " --> GerberObject.plot_aperture()")

        # Does all the required setup and returns False
        # if the 'ptint' option is set to False.
        # if not FlatCAMObj.plot(self):
        #     return

        # for marking apertures, line color and fill color are the same
        color = kwargs['color'] if 'color' in kwargs else self._app_option('gerber_plot_fill')

        if 'marked_aperture' in kwargs:
            aperture_to_plot_mark = kwargs['marked_aperture']
            if aperture_to_plot_mark is None:
                return
        else:
            return

        if 'visible' not in kwargs:
            visibility = True
        else:
            visibility = kwargs['visible']

        def job_thread(app_obj):
            with self.app.proc_container.new('%s ...' % _("Plotting")):
                try:
                    if aperture_to_plot_mark in app_obj.tools:
                        # an aperture added after build_ui has no storage key yet
                        mark_storage = app_obj.mark_shapes_storage.setdefault(aperture_to_plot_mark, [])
                        batch = []
                        for elem in app_obj.tools[aperture_to_plot_mark]['geometry']:
                            if 'solid' in elem:
                                if only_flashes and not isinstance(elem['follow'], Point):
                                    continue
                                geo = elem['solid']
                                s_geo = geo.geoms if isinstance(geo, (MultiLineString, MultiPolygon)) else geo
                                try:
                                    elements = iter(s_geo)
                                except TypeError:
                                    elements = (s_geo,)
                                batch.extend({'shape': el, 'color': color, 'face_color': color} for el in elements)
                        if batch:
                            if app_obj.deleted:
                                raise ObjectDeleted()
                            mark_storage.extend(app_obj.mark_shapes.add_batch(
                                batch, tolerance=app_obj.drawing_tolerance, layer=0, visible=visibility))
                    if kwargs.get('redraw', True):
                        app_obj.mark_shapes.redraw()
                except (ObjectDeleted, AttributeError):
                    app_obj.clear_plot_apertures()
                except Exception as e:
                    self.app.log.exception("GerberObject.plot_aperture() --> %s" % str(e))

        if run_thread:
            self.app.worker_task.emit({'fcn': job_thread, 'params': [self]})
        else:
            job_thread(self)

    def clear_plot_apertures(self, aperture='all'):
        """

        :param aperture: aperture for which to clear the mark shapes
        :type aperture: str, int
        :return:
        """

        if self.mark_shapes_storage:
            if aperture == 'all':
                self.mark_shapes.clear(update=True)
            else:
                for shape_key in self.mark_shapes_storage.get(aperture, []):
                    try:
                        self.mark_shapes.remove(shape_key)
                    except Exception as e:
                        self.app.log.error("GerberObject.clear_plot_apertures() -> %s" % str(e))

                self.mark_shapes_storage[aperture] = []
                self.mark_shapes.redraw()

    def clear_mark_all(self):
        self.ui.mark_all_cb.set_value(False)
        self.marked_rows[:] = []

    def on_mark_cb_click_table(self):
        """
        Will mark aperture geometries on canvas or delete the markings depending on the checkbox state
        :return:
        """

        self.ui_disconnect()
        try:
            cw = self.sender()
            cw_index = self.ui.apertures_table.indexAt(cw.pos())
            cw_row = cw_index.row()
        except AttributeError:
            cw_row = 0
        except TypeError:
            return

        try:
            aperture = int(self.ui.apertures_table.item(cw_row, 1).text())
        except AttributeError:
            self.ui_connect()
            return

        # keep one entry per table row, the table rebuild indexes this list by row
        row_count = self.ui.apertures_table.rowCount()
        if len(self.marked_rows) != row_count:
            self.marked_rows[:] = [False] * row_count
        self.marked_rows[cw_row] = bool(self.ui.apertures_table.cellWidget(cw_row, 5).isChecked())

        if self.ui.apertures_table.cellWidget(cw_row, 5).isChecked():
            # self.plot_aperture(color='#2d4606bf', marked_aperture=aperture, visible=True)
            color = self._app_option('global_sel_draw_color')
            color = (color + 'AF') if len(color) == 7 else (color[:-2] + 'AF')
            self.plot_aperture(color=color, marked_aperture=aperture, visible=True, run_thread=True)
        else:
            self.clear_plot_apertures(aperture=aperture)

        # make sure that the Mark All is disabled if one of the row mark's are disabled and
        # if all the row mark's are enabled also enable the Mark All checkbox
        cb_cnt = 0
        total_row = self.ui.apertures_table.rowCount()
        for row in range(total_row):
            if self.ui.apertures_table.cellWidget(row, 5).isChecked():
                cb_cnt += 1
            else:
                cb_cnt -= 1
        if cb_cnt < total_row:
            self.ui.mark_all_cb.setChecked(False)
        else:
            self.ui.mark_all_cb.setChecked(True)
        self.ui_connect()

    def on_mark_all_click(self):
        self.ui_disconnect()
        mark_all = self.ui.mark_all_cb.isChecked()
        # update the mark_rows list: one entry per table row
        self.marked_rows[:] = [mark_all] * self.ui.apertures_table.rowCount()
        for row in range(self.ui.apertures_table.rowCount()):
            mark_cb = self.ui.apertures_table.cellWidget(row, 5)
            mark_cb.setChecked(mark_all)

        if mark_all:
            color = self._app_option('global_sel_draw_color')
            color = (color + 'AF') if len(color) == 7 else (color[:-2] + 'AF')
            for aperture in self.tools:
                self.plot_aperture(color=color, marked_aperture=aperture, visible=True, redraw=False)
            self.mark_shapes.redraw()
            # HACK: enable/disable the grid for a better look
            self.app.ui.grid_snap_btn.trigger()
            self.app.ui.grid_snap_btn.trigger()
        else:
            self.clear_plot_apertures()

        self.ui_connect()

    def dxf_layers(self):
        """
        DXF layers. Mode 'object': one layer "<name>" with the solid geometry (outline); in centerline mode the
        tracks go to one layer "<name>_W<width>" per distinct aperture size, flashes and regions stay on "<name>".
        Mode 'tool': one layer "<name>_D<code>" per aperture (centerline tracks drawn with the aperture size as
        width, their flashes/regions on "<name>_D<code>_flash"). Centerline mode puts clear geometry on "<name>_clear".
        An object without aperture geometry falls back to solid_geometry on one layer.
        Outline mode cuts each aperture with solid_geometry, so the clear geometry stays subtracted.
        """
        name = self.obj_options.get('name') or 'gerber'
        color = self._app_option(self.plot_default_line_option or 'gerber_plot_line', None)
        per_tool = self._app_option('geometry_dxf_layers', 'tool') != 'object'
        centerline = self._app_option('geometry_dxf_gerber_traces', 'outline') == 'centerline'
        tools = self.tools or {}
        if not any(tool.get('geometry') for tool in tools.values()) or not (per_tool or centerline):
            return [{'name': name, 'geometry': self.solid_geometry, 'color': color}]
        copper = None if centerline else unary_union(flatten_shapely_geometry(self.solid_geometry))

        def usable(geo):
            return geo is not None and not (hasattr(geo, 'is_empty') and geo.is_empty) and \
                not (isinstance(geo, (list, tuple)) and not geo)

        layers = []
        clear = []
        flash_all = []
        widths = {}
        for code, tool in tools.items():
            track = tool.get('type') in ('C', 'R', 'O')
            width = tool.get('size') or min(tool.get('width') or 0.0, tool.get('height') or 0.0) or None
            solids, lines = [], []
            for element in tool.get('geometry') or []:
                if usable(element.get('clear')):
                    clear.append(element['clear'])
                follow, solid = element.get('follow'), element.get('solid')
                if centerline and track and width and follow is not None and \
                        getattr(follow, 'geom_type', '') in ('LineString', 'MultiLineString') and usable(follow):
                    lines.append(follow)
                elif usable(solid):
                    solids.append(solid)
            if copper is not None and solids:
                solids = [unary_union(solids).intersection(copper)]
            if per_tool:
                if lines:
                    layers.append({'name': "%s_D%s" % (name, code), 'geometry': lines, 'color': color, 'width': width})
                if solids:
                    suffix = "_flash" if lines else ""
                    layers.append({'name': "%s_D%s%s" % (name, code, suffix), 'geometry': solids, 'color': color})
            else:
                flash_all += solids
                if lines:
                    widths.setdefault(width, []).extend(lines)
        if not per_tool:
            if flash_all or not widths:
                layers.append({'name': name, 'geometry': flash_all, 'color': color})
            for width, lines in widths.items():
                layers.append({'name': "%s_W%g" % (name, width), 'geometry': lines, 'color': color, 'width': width})
        if centerline and clear:
            layers.append({'name': "%s_clear" % name, 'geometry': clear, 'color': color})
        return layers

    def export_dxf(self):
        """Return a complete DXF drawing of the object on layers, or None on failure."""
        try:
            return build_dxf(self.dxf_layers(), self.app.app_units, self._app_option('geometry_dxf_format'),
                             fit_arcs=bool(self._app_option('geometry_dxf_arcs', True)))
        except Exception as e:
            self.app.log.exception("%s.export_dxf() -> %s" % (type(self).__name__, str(e)))
            return None

    def export_gerber(self, whole, fract, g_zeros='L', factor=1, parts=False, use_plan=None):
        """
        Creates a Gerber file content to be exported to a file.

        :param whole: how many digits in the whole part of coordinates
        :param fract: how many decimals in coordinates
        :param g_zeros: type of the zero suppression used: LZ or TZ; string
        :param factor: factor to be applied onto the Gerber coordinates
        :param parts: True: return (definitions of the block apertures, body) instead of one text, so a Step and
                      Repeat block can hold the body only
        :param use_plan: True: write the records through the export plan; False: write per aperture; None: decide
                         here (``Gerber.uses_record_plan``). A caller that needs the type of the result (a tuple for
                         ``parts``) decides once and passes its decision, so a change of the object in between can
                         not give another writer.
        :return: Gerber_code
        """
        # self.app.log.debug("GerberObject.export_gerber() --> Generating the Gerber code from the selected Gerber file")

        # 'T': the whole part is left padded with zeros to 'whole' digits and the sign stays in front of the padding
        # (the forced '+' sign makes the padding width the same for positive and negative values).
        # 'L': no padding; with the leading zeros omitted the reader takes the last 'fract' digits as the decimals,
        # so trailing zeros added here would multiply the coordinate.
        # A whole path is formatted with one '%' operation; the decimal dot and the '+' sign are removed after.
        if g_zeros == 'T':
            num_fmt = '%%+0%d.%df' % (whole + 1 + (fract + 1 if fract > 0 else 0), fract)
        else:
            num_fmt = '%%.%df' % fract
        move_fmt = 'X%sY%sD02*\n' % (num_fmt, num_fmt)
        draw_fmt = 'X%sY%sD01*\n' % (num_fmt, num_fmt)
        flash_fmt = 'X%sY%sD03*\n' % (num_fmt, num_fmt)

        # A coordinate with more digits than whole + fract: with 'T' the reader would shift it, so the export is
        # refused (checked after the body is built, the writers below catch their own errors).
        too_wide = re.compile(r'[XY]-?\d{%d,}' % (whole + fract + 1)) if g_zeros == 'T' else None
        overflow = []

        def clean(text):
            text = text.replace('.', '')
            if too_wide is None:
                return text
            text = text.replace('+', '')
            if not overflow and too_wide.search(text):
                overflow.append(True)
            return text

        def checked(result):
            if overflow:
                raise ValueError(_("A coordinate does not fit the Gerber format %d:%d.") % (whole, fract))
            return result

        def flash_code(point):
            return clean(flash_fmt % (point.x * factor, point.y * factor))

        def path_code(coords, skip_repeated=True):
            # first command is a move with pen-up D02 at the beginning of the geo
            coords = np.asarray(coords, dtype=float)
            if skip_repeated and len(coords) > 1:
                keep = np.ones(len(coords), dtype=bool)
                keep[1:] = np.any(coords[1:] != coords[:-1], axis=1)
                coords = coords[keep]
            flat = (coords[:, :2] * factor).ravel().tolist()
            return clean((move_fmt + draw_fmt * (len(coords) - 1)) % tuple(flat))

        def region_code(parts, geo_elem, where):
            # the elements of the 0 aperture and of the AM and P apertures are written as regions
            parts.append(to_code(geo_elem))
            if 'solid' in geo_elem:
                geo = geo_elem['solid']
                if not geo.is_empty and not isinstance(geo, (LineString, MultiLineString, Point)):
                    parts.append('G36*\n')
                    parts.append(path_code(geo.exterior.coords, skip_repeated=False))
                    parts.append('D02*\nG37*\n')

                    clear_list = list(geo.interiors)
                    if clear_list:
                        parts.append('%LPC*%\n')
                        for clear_geo in clear_list:
                            parts.append('G36*\n')
                            parts.append(path_code(clear_geo.coords))
                            parts.append('D02*\nG37*\n')
                        parts.append('%LPD*%\n')
                elif isinstance(geo, (LineString, MultiLineString, Point)):
                    try:
                        if not geo.is_empty:
                            parts.append(flash_code(geo) if isinstance(geo, Point) else path_code(geo.coords))
                    except Exception as e:
                        self.app.log.error(
                            "FlatCAMObj.GerberObject.export_gerber() 'follow' for %s --> %s" % (where, str(e)))
            if 'clear' in geo_elem:
                geo = geo_elem['clear']
                if not geo.is_empty:
                    parts.append('%LPC*%\nG36*\n')
                    parts.append(path_code(geo.exterior.coords))
                    parts.append('D02*\nG37*\n%LPD*%\n')

        # TO: the object attributes are written when the state of the next object differs from the current one
        to_table = {int(ident): state for ident, state in (vars(self).get('to_attributes') or {}).items()}
        to_state = {}

        def to_code(geo_elem):
            nonlocal to_state
            new_state = to_table.get(int(geo_elem.get('to') or 0), {})
            lines = attribute_changes('TO', to_state, new_state)
            to_state = new_state
            return ''.join(line + '\n' for line in lines)

        # Gerber code is stored here
        gerber_parts = []

        # The records in order, each one as its own object (see appParsers.gerber_export_plan): the clear objects stay
        # clear objects, each flash keeps its flash point. (Per aperture, as below, a clear object would erase the
        # wrong objects, and the region export keeps no flash.) The block apertures are definitions: they are returned
        # apart for a caller that puts the body in a Step and Repeat block.
        if use_plan is None:
            use_plan = Gerber.uses_record_plan(self)
        if use_plan:
            from appParsers.gerber_export_plan import build_export_plan
            plan = build_export_plan(self)
            definitions = []
            for code, pieces in plan.blocks.items():
                definitions.append('%%ABD%d*%%\n' % code)
                for piece in pieces:
                    definitions.append('G36*\n')
                    definitions.append(path_code(piece.exterior.coords, skip_repeated=False))
                    definitions.append('D02*\nG37*\n')
                definitions.append('%AB*%\n')

            # The points of all the flashes and the centre lines, read in one call. A point equal to the one
            # before it in the same line is left out, as path_code() does.
            ap_items = [item for item in plan.items if item[0] != 'region']
            follows = np.empty(len(ap_items), dtype=object)
            follows[:] = [item[2] for item in ap_items]
            is_flash = (shapely.get_type_id(follows) == 0).tolist() if len(follows) else []
            coords, owner = shapely.get_coordinates(follows, return_index=True)
            if len(coords) > 1:
                keep = np.ones(len(coords), dtype=bool)
                keep[1:] = (owner[1:] != owner[:-1]) | np.any(coords[1:] != coords[:-1], axis=1)
                coords, owner = coords[keep], owner[keep]
            counts = np.bincount(owner, minlength=len(follows))
            starts = (np.cumsum(counts) - counts).tolist()
            counts = counts.tolist()
            values = (coords * factor).ravel().tolist()

            # The exteriors of all the regions, read in one call (written with all their points, as before).
            regions = np.empty(len(plan.items) - len(ap_items), dtype=object)
            regions[:] = [item[1] for item in plan.items if item[0] == 'region']
            r_coords, r_owner = shapely.get_coordinates(shapely.get_exterior_ring(regions), return_index=True)
            r_counts = np.bincount(r_owner, minlength=len(regions))
            r_starts = (np.cumsum(r_counts) - r_counts).tolist()
            r_counts = r_counts.tolist()
            r_values = (r_coords * factor).ravel().tolist()
            r_number = -1

            selected = None
            polarity = 'D'
            number = -1
            write_to = bool(to_table)
            for kind, code, _point, is_clear, geo_elem in plan.items:
                if write_to:
                    gerber_parts.append(to_code(geo_elem or {}))
                if is_clear != (polarity == 'C'):
                    polarity = 'C' if is_clear else 'D'
                    gerber_parts.append('%%LP%s*%%\n' % polarity)
                if kind == 'region':
                    r_number += 1
                    count = r_counts[r_number]
                    gerber_parts.append('G36*\n')
                    if count:
                        first = 2 * r_starts[r_number]
                        gerber_parts.append(clean((move_fmt + draw_fmt * (count - 1)) %
                                                  tuple(r_values[first:first + 2 * count])))
                    else:
                        gerber_parts.append(path_code(code.exterior.coords, skip_repeated=False))
                    gerber_parts.append('D02*\nG37*\n')
                    if code.interiors:
                        # a part that kept its holes (hole_free_parts() could not open them): the holes in the
                        # other polarity
                        gerber_parts.append('%%LP%s*%%\n' % ('D' if is_clear else 'C'))
                        for ring in code.interiors:
                            gerber_parts.append('G36*\n')
                            gerber_parts.append(path_code(ring.coords, skip_repeated=False))
                            gerber_parts.append('D02*\nG37*\n')
                        gerber_parts.append('%%LP%s*%%\n' % polarity)
                    continue
                if code != selected:
                    selected = code
                    gerber_parts.append('D%s*\n' % str(code))
                number += 1
                count = counts[number]
                first = 2 * starts[number]
                points = tuple(values[first:first + 2 * count])
                if is_flash[number]:
                    gerber_parts.append(clean(flash_fmt % points))
                else:
                    gerber_parts.append(clean((move_fmt + draw_fmt * (count - 1)) % points))
            if polarity == 'C':
                gerber_parts.append('%LPD*%\n')
            if parts:
                return checked((''.join(definitions), ''.join(gerber_parts)))
            return checked(''.join(definitions) + ''.join(gerber_parts))

        def native_records(records, aperture_type):
            # Bound coordinate/formatting temporaries; below 128 records batching costs more than it saves.
            for offset in range(0, len(records), 1024):
                chunk = records[offset:offset + 1024]
                codes = None
                if aperture_type in ('C', 'R', 'O') and len(chunk) >= 128:
                    try:
                        if all('follow' in rec and 'clear' not in rec for rec in chunk):
                            follows = np.empty(len(chunk), dtype=object)
                            follows[:] = [rec['follow'] for rec in chunk]
                            types = shapely.get_type_id(follows)
                            if (np.all(np.isin(types, [0, 1, 2])) and
                                    np.all(shapely.get_coordinate_dimension(follows) == 2) and
                                    np.all(shapely.is_valid(follows))):
                                coords, owner = shapely.get_coordinates(follows, return_index=True)
                                if np.all(np.isfinite(coords)):
                                    keep = np.ones(len(coords), dtype=bool)
                                    keep[1:] = ((owner[1:] != owner[:-1]) |
                                                np.any(coords[1:] != coords[:-1], axis=1))
                                    coords, owner = coords[keep], owner[keep]
                                    counts = np.bincount(owner, minlength=len(chunk))
                                    starts = (np.cumsum(counts) - counts).tolist()
                                    values = (coords * factor).ravel().tolist()
                                    codes = []
                                    for kind, start, count in zip(types.tolist(), starts, counts.tolist()):
                                        points = tuple(values[2 * start:2 * (start + count)])
                                        fmt = flash_fmt if kind == 0 else move_fmt + draw_fmt * (count - 1)
                                        codes.append(clean(fmt % points) if count else '')
                    except Exception:
                        # Unsupported follows retain the original per-record logging and output.
                        codes = None
                if codes is None:
                    yield from ((rec, None) for rec in chunk)
                else:
                    yield from zip(chunk, codes)

        # apertures processing
        try:
            if 0 in self.tools:
                if 'geometry' in self.tools[0]:
                    for geo_elem in self.tools[0]['geometry']:
                        region_code(gerber_parts, geo_elem, '0 aperture')
        except Exception as e:
            self.app.log.error("FlatCAMObj.GerberObject.export_gerber() 0 aperture --> %s" % str(e))

        for apid in self.tools:
            if apid == 0:
                continue
            elif self.tools[apid]['type'] in ['AM', 'P']:
                if 'geometry' in self.tools[apid]:
                    for geo_elem in self.tools[apid]['geometry']:
                        region_code(gerber_parts, geo_elem, 'AM')
            else:
                gerber_parts.append('D%s*\n' % str(apid))
                if 'geometry' in self.tools[apid]:
                    for geo_elem, code in native_records(self.tools[apid]['geometry'], self.tools[apid]['type']):
                        if to_table:
                            gerber_parts.append(to_code(geo_elem))
                        if code is not None:
                            gerber_parts.append(code)
                            continue
                        try:
                            if 'follow' in geo_elem:
                                geo = geo_elem['follow']
                                if not geo.is_empty:
                                    if isinstance(geo, Point):
                                        gerber_parts.append(flash_code(geo))
                                    else:
                                        gerber_parts.append(path_code(geo.coords))
                        except Exception as e:
                            self.app.log.error(
                                "FlatCAMObj.GerberObject.export_gerber() 'follow' normal aperture--> %s" % str(e))

                        try:
                            if 'clear' in geo_elem:
                                gerber_parts.append('%LPC*%\n')

                                geo = geo_elem['clear']
                                if not geo.is_empty:
                                    if isinstance(geo, Point):
                                        gerber_parts.append(flash_code(geo))
                                    elif isinstance(geo, Polygon):
                                        gerber_parts.append(path_code(geo.exterior.coords))
                                        for geo_int in geo.interiors:
                                            gerber_parts.append(path_code(geo_int.coords))
                                    else:
                                        gerber_parts.append(path_code(geo.coords))
                                    gerber_parts.append('%LPD*%\n')
                        except Exception as e:
                            self.app.log.error("FlatCAMObj.GerberObject.export_gerber() 'clear' --> %s" % str(e))

        if not self.tools:
            self.app.log.debug("FlatCAMObj.GerberObject.export_gerber() --> Gerber Object is empty: no apertures.")
            return ('', 'fail') if parts else 'fail'

        return checked(('', ''.join(gerber_parts)) if parts else ''.join(gerber_parts))

    def from_dict(self, d):
        FlatCAMObj.from_dict(self, d)
        # projects saved by older copper thieving code hold [] for missing record keys
        drop_placeholder_record_keys(self.tools)

    @staticmethod
    def merge(grb_list, grb_final, log=None):
        """
        Merges the geometry of objects in grb_list into
        the geometry of grb_final.

        :param grb_list:    List of GerberObject Objects to join.
        :param grb_final:   Destination GerberObject object.
        :param log:         Optional logger used for warnings
        :return:            None
        """

        if grb_final.solid_geometry is None:
            grb_final.solid_geometry = []
        elif type(grb_final.solid_geometry) is not list:
            grb_final.solid_geometry = [grb_final.solid_geometry]

        follow_final = getattr(grb_final, 'follow_geometry', None)
        if follow_final is None:
            grb_final.follow_geometry = []
        elif type(follow_final) is not list:
            grb_final.follow_geometry = [follow_final]

        if not grb_final.tools:
            grb_final.tools = {}

        for grb in grb_list:

            # Expand lists
            if type(grb) is list:
                GerberObject.merge(grb_list=grb, grb_final=grb_final, log=log)
            else:   # If not list, just append
                for option in grb.obj_options:
                    if option != 'name':
                        try:
                            grb_final.obj_options[option] = grb.obj_options[option]
                        except KeyError:
                            if log:
                                log.warning("Failed to copy option: %s" % option)

                try:
                    for geos in grb.solid_geometry:
                        grb_final.solid_geometry.append(geos)
                except TypeError:
                    grb_final.solid_geometry.append(grb.solid_geometry)

                follow_src = getattr(grb, 'follow_geometry', None)
                if follow_src is not None:
                    if type(follow_src) is list:
                        grb_final.follow_geometry.extend(follow_src)
                    else:
                        grb_final.follow_geometry.append(follow_src)

                # the 'to' ids of the records of grb are renumbered in the table of grb_final
                src_to = getattr(grb, 'to_attributes', None)
                to_map = {}
                if src_to:
                    if not isinstance(getattr(grb_final, 'to_attributes', None), dict):
                        grb_final.to_attributes = {}
                    to_map = merge_to_table(grb_final.to_attributes, src_to)

                # The 'seq' numbers of the records of grb come after the ones already in grb_final: the export
                # then writes the objects of grb after the objects before it, each object with its own order
                # (the export adds what the order of 2 objects can not give, see gerber_export_plan).
                seq_offset = 1 + max((record['seq'] for tool in grb_final.tools.values()
                                      for record in tool.get('geometry') or ()
                                      if type(record.get('seq')) is int), default=-1)
                first_new = {id(tool) for tool in grb_final.tools.values()}
                for ap in grb.tools:
                    if ap not in grb_final.tools:
                        grb_final.tools[ap] = deepcopy_keep_geometry(grb.tools[ap])
                        remap_to_ids(grb_final.tools[ap], to_map)
                    else:
                        # create a list of integers out of the grb.tools keys and find the max of that value
                        # then, the aperture duplicate is assigned an id value incremented with 1,
                        max_ap = max([int(k) for k in grb_final.tools.keys()]) + 1
                        grb_final.tools[max_ap] = {}
                        grb_final.tools[max_ap]['geometry'] = []

                        for k, v in grb.tools[ap].items():
                            grb_final.tools[max_ap][k] = deepcopy_keep_geometry(v)
                        remap_to_ids(grb_final.tools[max_ap], to_map)
                if seq_offset:
                    for tool in grb_final.tools.values():
                        if id(tool) in first_new:
                            continue
                        for record in tool.get('geometry') or ():
                            if type(record.get('seq')) is int:
                                record['seq'] += seq_offset

        # once the aperture metadata of a source can't describe its geometry, it can't describe the merge either
        grb_final.export_as_regions = bool(getattr(grb_final, 'export_as_regions', False) or
                                           any(getattr(grb, 'export_as_regions', False)
                                               for grb in grb_list if not isinstance(grb, list)))

        grb_final.solid_geometry = unary_union(flatten_shapely_geometry(grb_final.solid_geometry))
        grb_final.follow_geometry = unary_union(flatten_shapely_geometry(grb_final.follow_geometry))
        merge_zones(grb_final, grb_list)

    def _after_transform(self):
        """Hook of every geometry transform below: the aperture table has to be redrawn."""
        self.replotApertures.emit()

    def mirror(self, axis, point):
        result = Gerber.mirror(self, axis=axis, point=point)
        self._after_transform()
        return result

    def offset(self, vect):
        result = Gerber.offset(self, vect=vect)
        self._after_transform()
        return result

    def rotate(self, angle, point):
        result = Gerber.rotate(self, angle=angle, point=point)
        self._after_transform()
        return result

    def scale(self, xfactor, yfactor=None, point=None):
        result = Gerber.scale(self, xfactor=xfactor, yfactor=yfactor, point=point)
        self._after_transform()
        return result

    def skew(self, angle_x, angle_y, point):
        result = Gerber.skew(self, angle_x=angle_x, angle_y=angle_y, point=point)
        self._after_transform()
        return result

    def buffer(self, distance, join="mitre", factor=None, only_exterior=False, muted=False):
        result = Gerber.buffer(self, distance=distance, join=join, factor=factor, only_exterior=only_exterior)
        self._after_transform()
        return result

    def serialize(self):
        return {
            "obj_options": self.obj_options,
            "kind": self.kind
        }
