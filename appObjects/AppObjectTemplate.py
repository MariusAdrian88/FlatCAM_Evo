# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# https://github.com/MariusAdrian88/FlatCAM_Evo            #
# MIT Licence                                              #
# ##########################################################

# ##########################################################
# File modified by: Marius Stanciu                         #
# ##########################################################

from appHandlers.appHistory import history_of, states_equal
from PyQt6 import QtCore, QtGui, QtWidgets

from appGUI.ObjectUI import ObjectUI
from appCommon.Common import LoudDict
from appCommon.ExclusionZones import all_zones, copy_zones, normalize_zones, with_zones, zones_of
from camlib import app_option, project_units, Geometry, affine_translate_matrix, affine_scale_matrix
from appHandlers.appObjectOps import history_guard
from appPlugins.Common.editor_state import refuse_transform
from appObjects.ProjectContext import unique_name
from appGUI.VisPyVisuals import ShapeCollection

from shapely.ops import unary_union
from shapely import Polygon, MultiPolygon, Point, LineString

from copy import deepcopy, copy
import sys
import logging
import uuid
import math
import sys
import numpy as np

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext


# Interrupts plotting process if FlatCAMObj has been deleted
class ObjectDeleted(Exception):
    pass


class ValidationError(Exception):
    def __init__(self, message, errors):
        super().__init__(message)

        self.errors = errors


class OffsetUiMixin:
    """
    Fills the Offset entry of the common ObjectUI section with the center of the object bounds. For the object classes
    that have `bounds()` and that show the common section (Gerber, Excellon, Geometry).
    """

    def set_offset_values(self, bounds=None):
        xmin, ymin, xmax, ymax = self.bounds() if bounds is None else bounds
        center_coords = (
            self.app.dec_format((xmin + abs((xmax - xmin) / 2)), self.decimals),
            self.app.dec_format((ymin + abs((ymax - ymin) / 2)), self.decimals)
        )
        self.ui.offsetvector_entry.set_value(str(center_coords))


class PropertiesPanelMixin:
    """
    The Properties tree of the selected-object tab. For the object classes whose ObjectUI has the `info_frame` and
    `treeWidget` widgets (Gerber, Excellon, Geometry, CNCJob); it needs `add_properties_items` from FlatCAMObj.
    """

    def on_properties(self, state):
        if state:
            self.ui.info_frame.show()
        else:
            self.ui.info_frame.hide()
            return

        self.ui.treeWidget.clear()
        self.add_properties_items(obj=self, treeWidget=self.ui.treeWidget)
        self.ui.treeWidget.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored,
                                         QtWidgets.QSizePolicy.Policy.MinimumExpanding)

        # make sure that the FCTree widget columns are resized to content
        self.ui.treeWidget.resize_sig.emit()

    def on_properties_expanded(self):
        for col in range(self.treeWidget.columnCount()):
            self.ui.treeWidget.resizeColumnToContents(col)


class FlatCAMObj(QtCore.QObject):
    """
    Base type of objects handled in FlatCAM. These become interactive
    in the appGUI, can be plotted, and their options can be modified
    by the user in their respective forms.
    """

    # Instance of the application to which these are related.
    # The app should set this value.
    app = None

    # Dispatch metadata, read by AppObject, ObjectCollection and appPlotManager instead of kind chains.
    # status_color: color of the object name in the status bar message (None: no message).
    status_color = None
    # tool_option_prefix: extra application options (with this prefix) copied into obj_options on creation.
    tool_option_prefix = None
    # inherits_mill_options: the tools_mill_* and tools_* options are copied into obj_options on creation.
    inherits_mill_options = False
    # has_plot_colors: the object has user settable fill / outline plot colors.
    has_plot_colors = False
    # plot_default_fill_option / plot_default_line_option: option keys of the colors restored by "Default".
    plot_default_fill_option = None
    plot_default_line_option = None
    # alpha_fill_option: option key whose color alpha is the default alpha level.
    # default_alpha_level: fixed default alpha level when alpha_fill_option is None.
    alpha_fill_option = None
    default_alpha_level = None
    # source_exporter: name of the appIO export method that writes the text of the object (the source_file) in local
    # use: 'export_gerber', 'export_excellon', 'export_dxf'. None: the object has no regenerable source text.
    source_exporter = None
    # emitted by on_options_change with the key of the option that changed
    optionChanged = QtCore.pyqtSignal(str)

    # signal to plot a single object
    plot_single_object = QtCore.pyqtSignal()

    # signal for Properties
    calculations_finished = QtCore.pyqtSignal(float, float, float, float, float, object)

    # emitted when the exclusion zones of the object changed (edit, undo, redo)
    zones_changed = QtCore.pyqtSignal()

    def _app_option(self, key, fallback=None):
        return app_option(self.app, key, fallback)

    def regenerate_source(self, name=None, *, store=True):
        """
        Rewrites self.source_file after an operation changed the geometry of the object (move, transform, edit,
        origin change, ...). The single place of the ``obj.source_file = f_handlers.export_xxx(...)`` call that
        was repeated at about 55 sites.

        Specification:

        - Which export: ``self.source_exporter`` (class attribute): GerberObject -> ``export_gerber``,
          ExcellonObject -> ``export_excellon``, GeometryObject -> ``export_dxf``; every other kind has None and
          this method does nothing and returns False.
        - Local use only: ``self.app.f_handlers.<exporter>(obj_name=name, filename=None, local_use=self,
          use_thread=False)``. Nothing is written to disk and no file signal is emitted; the export returns
          the text. ``name`` only goes into the ``Filename:`` comment of the header and defaults to
          ``obj_options['name']``.
        - Threading: always ``use_thread=False``. With ``use_thread=True`` the export runs in a worker task and
          a local-use call returns None, so the text would never reach source_file.
        - Units: the text is a self-contained file written in the export preference units (``gerber_exp_*`` /
          ``excellon_exp_*``, it declares them in its header), converted from the object units (the app units;
          the object units for a PCB-document import). This is the format that 'View source', 'Save source' and the
          project file expect, so the object units are not used.
        - Failure: when the export returns 'fail' or None (an exception inside the export, a wrong object type),
          source_file keeps its old value, a warning is logged and False is returned. (The old call sites stored
          'fail' or None as the source text.)

        :param name: the name for the header of the exported text; None: the name of the object
        :param store: False returns generated text without assigning source_file, for queued GUI completion
        :return:     True if source_file was rewritten (the generated text with store=False),
                     False if the kind has no exporter or the export failed
        """
        exporter = self.source_exporter
        if exporter is None:
            return False

        if name is None:
            name = self.obj_options['name']

        result = getattr(self.app.f_handlers, exporter)(obj_name=name, filename=None, local_use=self,
                                                        use_thread=False)
        if result is None or (isinstance(result, str) and result == 'fail'):
            self.app.log.warning("FlatCAMObj.regenerate_source() --> %s failed for %s, the old source_file is kept." %
                                 (exporter, name))
            return False

        if not store:
            return result
        self.source_file = result
        return True

    def __init__(self, name, app):
        """
        Constructor.

        :param name: Name of the object given by the user.
        :param app: The application instance.
        :return: FlatCAMObj
        """

        if isinstance(self, Geometry):
            # PyQt6 forwards the keyword to the next class in the MRO, the camlib base. The object classes run that
            # __init__ first, with their own arguments; the forwarded call returns at once (idempotence guard).
            super().__init__(app=app)
        else:
            # no camlib base follows QObject (ScriptObject, DocumentObject): an 'app' keyword raises TypeError
            super().__init__()

        self.app = app

        # View
        self.ui = None

        # set True by the collection.append() when the object load is complete
        self.load_complete = None

        self.obj_options = LoudDict(name=name)
        self.obj_options.set_change_callback(self.on_options_change)

        self.form_fields = {}

        # store here the default data for Geometry Data
        self.default_data = {}

        self.kind = None  # Override with proper name

        self.shapes = self.app.plotcanvas.new_shape_group()
        self.mark_shapes = self.app.plotcanvas.new_shape_collection(layers=1)

        # the exclusion zones of the object are drawn in this group; it is made here, on the thread that makes the
        # object, like self.shapes (a group is a list of keys of the main collection, no GL object)
        self.zone_shapes = self.app.plotcanvas.new_shape_group()
        # runtime flag: a plugin panel shows the zones of this object (see plot_zones())
        self.zones_panel_open = False

        self.item = None  # Link with project view item

        # signature of the shapes made by the last full plot; see mark_full_plot() and show_plotted_shapes()
        self._full_plot_sig = None

        # (shape count, hash of the geometry) of the shapes of the last full plot, one batch; see reuse_plot_of()
        self._plot_fp = None
        self._plot_batches = 0
        self._reuse_src = None
        self._reuse_offsets = None
        self._plot_shapes = None
        self._own_plot = None

        self.muted_ui = False
        self.deleted = False

        # True while the plot runs in a load batch: the batch redraws the canvas once, when all the objects are plotted
        self.defer_redraw = False

        # True for an object that from_dict() filled: its stored state (bounds, buffered geometry) is trusted
        self.loaded_from_dict = False

        options = getattr(self.app, 'options', {})
        self._drawing_tolerance_units = options.get('units') or project_units(self.app)
        try:
            tolerance = app_option(self.app, 'global_tolerance', units=self._drawing_tolerance_units)
            if tolerance:
                self._drawing_tolerance = float(tolerance)
            else:
                self._drawing_tolerance = 0.001
                self._drawing_tolerance_units = 'MM'
        except ValueError:
            self._drawing_tolerance = 0.001
            self._drawing_tolerance_units = 'MM'

        self.isHovering = False
        self.notHovering = True

        # Flag to show if a selection shape is drawn
        self.selection_shape_drawn = False

        # self.units = 'IN'
        self.units = self.app.app_units

        # this is the treeWidget from the UI; it is updated when the add_properties_items() method is called
        self.treeWidget = None

        # a stable id for the Undo / Redo history: an object that Undo makes again (after a delete) keeps it
        self.history_uid = uuid.uuid4().hex

        self.plot_single_object.connect(self.single_object_plot)

    def __del__(self):
        pass

    def __str__(self):
        return "<FlatCAMObj({:12s}): {:20s}>".format(self.kind, self.obj_options["name"])

    def from_dict(self, d):
        """
        This supersedes ``from_dict`` in derived classes. Derived classes
        must inherit from FlatCAMObj first, then from derivatives of Geometry.

        ``self.obj_options`` is only updated, not overwritten. This ensures that
        options set by the app do not vanish when reading the objects
        from a project file.

        :param d: Dictionary with attributes to set.
        :return: None
        """

        self.loaded_from_dict = True

        # the history id of a rebuilt object (an old project has none: the object keeps its new id)
        if d.get('history_uid'):
            self.history_uid = d['history_uid']

        for attr in self.ser_attrs:

            if attr in ('options', 'obj_options'):
                self.obj_options.update(d.get('obj_options', d.get('options', {})))
            else:
                try:
                    setattr(self, attr, d[attr])
                except KeyError:
                    self.app.log.debug("FlatCAMObj.from_dict() --> KeyError: %s. "
                                       "Means that we are loading an old project that don't"
                                       "have all attributes in the latest application version." % str(attr))
                    pass
        # an old project holds 1 flat list of NCC + Paint zones; a newer one a dict for each plugin
        self.exclusion_zones = normalize_zones(getattr(self, 'exclusion_zones', None))
        from appCommon.solderpaste import restore_paste_metadata
        restore_paste_metadata(self, d)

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

    def random_color(self):
        """
        Return a random opaque color as an RGBA numpy array for VisPy.
        """
        r_color = np.random.rand(4)
        r_color[3] = 1
        return r_color

    def on_options_change(self, key):
        # Update form on programmatically options change
        self.set_form_item(key)

        # Set object visibility for objects that are edited
        if key == 'plot' and self.app.call_source != 'app':
            self.visible = self.obj_options['plot']

        self.optionChanged.emit(key)

    def plot(self, kind=None):
        """
        Plot this object (Extend this method to implement the actual plotting).
        Call this in descendants before doing the plotting.

        :param kind:    Used by only some of the FlatCAM objects
        :return:        Whether to continue plotting or not depending on the "plot" option. Boolean
        """
        # log.debug(sys._getframe(1).f_code.co_name + " --> FlatCAMObj.plot()")

        if self.deleted:
            return False

        # A new plot of the same geometry (a color or Multi-Color change) takes the buffers of the plot that is on
        # the canvas now: add_shapes_batch() uses them if the fingerprint of the shapes is the same.
        self._own_plot = None
        try:
            own_fp = self._plot_fp
            if own_fp is not None and self._has_full_plot() and hasattr(self.shapes, 'snapshot'):
                buffers = self.shapes.snapshot()
                if buffers is not None and self._plot_fp == own_fp and self._has_full_plot():
                    self._own_plot = (own_fp, buffers)
        except Exception as e:
            self.app.log.debug("FlatCAMObj.plot() own buffers --> %s" % str(e))

        self.clear()
        self._full_plot_sig = None
        self._plot_fp = None
        self._plot_batches = 0
        self._plot_shapes = None
        self.plot_zones()
        return True

    def reuse_plot_of(self, src, offsets=None):
        """
        Call it in the initializer of a copy, after copy_from(). The next plot() of this object takes the buffers
        (the triangulation) of the last full plot of ``src`` for its shapes, with its own colors, instead of
        triangulating the same geometry again. It does so only if the shapes are the same: the shape count and a hash
        of all the coordinates (and the types) must match, the plot of ``src`` must be complete, with finished
        buffers and not mapped by a transform since. Otherwise (and on any error) it plots as usual.

        With ``offsets`` (list of (dx, dy)) this object is a panel: len(offsets) copies of the shapes of ``src``, in
        copy-major order, each copy moved by its offset. The plot then takes the buffers of ``src`` and moves them
        by each offset, if the geometry proves to be that (else the normal plot runs).

        Cancellation that could expose coarse float32 source rounding at the destination falls back to a normal
        plot; translated tessellation is not promised to be bitwise identical to a fresh one.

        :param src:     the object this one is a copy of
        :param offsets: list of (dx, dy) of the copies of a panel, or None for a plain copy
        :return:        None
        """
        self._reuse_src = src
        self._reuse_offsets = offsets
        if offsets is not None:
            # kept for every later plot: the copies of the panel take the buffers of its first copy (see
            # _reuse_own_copies), also when src has no plot; a changed geometry fails the check and plots as usual
            self._panel_offsets = offsets

    def _reuse_translated_plot(self, src, shapes_data, fp, tolerance, kwargs, offsets):
        # the keys of the shapes of a panel with the buffers of src moved by the offsets, or None if not valid
        try:
            import shapely
            group = src.shapes
            # The shapes of the last full plot of src and the fingerprint of that plot, read as one value. The
            # buffers are taken later: they are used only if src still has THIS plot then (same fingerprint, same
            # shapes), so a new plot or a transform of src between the check and the snapshot gives a normal plot.
            src_plot = src._plot_shapes
            if fp is None or src is self or src.deleted or not hasattr(group, 'snapshot') or \
                    not hasattr(self.shapes, 'add_batch_copy') or src_plot is None:
                return None
            src_fp, src_shapes = src_plot
            if src_fp is None or src._plot_fp != src_fp:
                return None
            n = len(src_shapes)
            offsets = np.asarray(offsets, dtype=np.float64).reshape(-1, 2)
            count = len(offsets)
            if n == 0 or count == 0 or len(shapes_data) != n * count or len(group._indexes) != n or \
                    not src._has_full_plot():
                return None

            src_geoms = np.empty(n, dtype=object)
            src_geoms[:] = src_shapes
            pan_geoms = np.empty(n * count, dtype=object)
            for i, item in enumerate(shapes_data):
                pan_geoms[i] = item['shape']
            pan_counts = shapely.get_num_coordinates(pan_geoms)
            if not pan_counts.all():
                return None
            pan_xy = shapely.get_coordinates(pan_geoms)

            # Runs: the panel holds each run of source shapes (the drills of a tool, then its slots, ...) copy after
            # copy. order[j] is the source shape of panel shape j, copy[j] the index of its offset.
            found = FlatCAMObj._panel_runs(pan_xy[np.cumsum(pan_counts) - pan_counts], n, offsets)
            if found is None:
                return None
            order, copy = found
            if not FlatCAMObj._is_translated(src_geoms, pan_geoms, pan_counts, pan_xy, order, copy, offsets,
                                             tolerance):
                return None

            buffers = group.snapshot()
            if buffers is None or len(buffers) != n or src._plot_fp != src_fp or src._plot_shapes is not src_plot \
                    or not src._has_full_plot():
                return None
            entries = FlatCAMObj._moved_buffers(buffers, order, copy, offsets)
            return self.shapes.add_batch_copy(entries, shapes_data, tolerance=tolerance, **kwargs)
        except Exception as e:
            self.app.log.debug("FlatCAMObj._reuse_translated_plot() --> %s" % str(e))
            return None

    # A panel prepares 1 copy itself only from this many copies: the other way, the process pool prepares all the
    # shapes at the same time, which is faster for a few copies.
    SELF_PANEL_MIN_COPIES = 8

    def _reuse_own_copies(self, shapes_data, tolerance, kwargs, offsets):
        """
        The keys of the shapes of a panel whose copies are the shapes of its first copy moved by the offsets, without a
        source: the shapes of the first copy are prepared here (simplified, triangulated) and their buffers are moved to
        every other copy. None if the shapes are not that (then the normal plot runs).
        """
        try:
            import shapely
            from appGUI.VisPyVisuals import _update_shape_buffers
            if not hasattr(self.shapes, 'add_batch_copy'):
                return None
            moves = np.asarray(offsets, dtype=np.float64).reshape(-1, 2)
            count, total = len(moves), len(shapes_data)
            if count < FlatCAMObj.SELF_PANEL_MIN_COPIES or total == 0 or total % count:
                return None
            n = total // count
            # the moves from the first copy: they stay valid when the whole panel is moved
            moves = moves - moves[0]
            pan_geoms = np.empty(total, dtype=object)
            for i, item in enumerate(shapes_data):
                pan_geoms[i] = item['shape']
            pan_counts = shapely.get_num_coordinates(pan_geoms)
            if not pan_counts.all():
                return None
            pan_xy = shapely.get_coordinates(pan_geoms)
            found = FlatCAMObj._panel_runs(pan_xy[np.cumsum(pan_counts) - pan_counts], n, moves)
            if found is None:
                return None
            order, copy = found
            # first[i]: the panel shape that is source shape i (its copy at the first offset)
            first = np.empty(n, dtype=np.intp)
            in_first = np.flatnonzero(copy == 0)
            first[order[in_first]] = in_first
            if not FlatCAMObj._is_translated(pan_geoms[first], pan_geoms, pan_counts, pan_xy, order, copy, moves,
                                             tolerance):
                return None

            layer = kwargs.get('layer', 1)
            buffers = []
            for j in first.tolist():
                item = shapes_data[j]
                buffers.append(_update_shape_buffers({
                    'geometry': item['shape'], 'color': item.get('color'), 'alpha': item.get('alpha'),
                    'face_color': item.get('face_color'), 'layer': item.get('layer', layer),
                    'tolerance': item.get('tolerance', tolerance)}))
            entries = FlatCAMObj._moved_buffers(buffers, order, copy, moves)
            return self.shapes.add_batch_copy(entries, shapes_data, tolerance=tolerance, **kwargs)
        except Exception as e:
            self.app.log.debug("FlatCAMObj._reuse_own_copies() --> %s" % str(e))
            return None

    @staticmethod
    def _is_translated(src_geoms, pan_geoms, pan_counts, pan_xy, order, copy, moves, tolerance):
        """
        True if panel shape j is source shape order[j] moved by moves[copy[j]]: the same type, the same parts and rings
        with the same point counts, every point within 1e-9, and no float32 rounding of the source made visible.
        """
        import shapely
        n = len(src_geoms)
        src_counts = shapely.get_num_coordinates(src_geoms)
        if not src_counts.all() or not (shapely.get_type_id(pan_geoms) == shapely.get_type_id(src_geoms)[order]).all() \
                or not (pan_counts == src_counts[order]).all():
            return False
        gather = FlatCAMObj._gather
        # the parts and their rings must have the structure of the parts and rings of the source shape
        src_parts, src_part_owner = shapely.get_parts(src_geoms, return_index=True)
        pan_parts, pan_part_owner = shapely.get_parts(pan_geoms, return_index=True)
        src_np = np.bincount(src_part_owner, minlength=n)
        if not (np.bincount(pan_part_owner, minlength=len(pan_geoms)) == src_np[order]).all():
            return False
        parts = gather(np.cumsum(src_np) - src_np, src_np, order)
        if not (shapely.get_type_id(pan_parts) == shapely.get_type_id(src_parts)[parts]).all() or \
                not (shapely.get_num_coordinates(pan_parts) == shapely.get_num_coordinates(src_parts)[parts]).all():
            return False
        src_rings, src_ring_owner = shapely.get_rings(src_parts, return_index=True)
        pan_rings, pan_ring_owner = shapely.get_rings(pan_parts, return_index=True)
        src_nr = np.bincount(src_ring_owner, minlength=len(src_parts))
        if not (np.bincount(pan_ring_owner, minlength=len(pan_parts)) == src_nr[parts]).all():
            return False
        rings = gather(np.cumsum(src_nr) - src_nr, src_nr, parts)
        if not (shapely.get_num_coordinates(pan_rings) == shapely.get_num_coordinates(src_rings)[rings]).all():
            return False
        src_xy = shapely.get_coordinates(src_geoms)
        expected = src_xy[gather(np.cumsum(src_counts) - src_counts, src_counts, order)] + \
            np.repeat(moves[copy], pan_counts, axis=0)
        if not np.allclose(pan_xy, expected, atol=1e-9, rtol=0):
            return False

        # Cancellation must not expose coarse source float32 rounding near the destination origin.
        # Bound the inherited error by max(one destination ULP, min(drawing tolerance, 1e-6 units));
        # the final float32 conversion can add another destination ULP relative to a fresh plot.
        low, high = src_xy.min(axis=0), src_xy.max(axis=0)
        cancelling = ((moves > 0) & (low < 0)) | ((moves < 0) & (high > 0))
        if cancelling.any():
            dest_low, dest_high = low + moves, high + moves
            dest_scale = np.minimum(np.abs(dest_low), np.abs(dest_high))
            dest_scale[(dest_low <= 0) & (dest_high >= 0)] = 0
            with np.errstate(over='ignore', invalid='ignore'):
                source_error = np.spacing(np.maximum(np.abs(low), np.abs(high)).astype(np.float32)) / 2
                allowed = np.maximum(np.spacing(dest_scale.astype(np.float32)), min(abs(tolerance or 0), 1e-6))
            if (cancelling & (~np.isfinite(source_error) | ~np.isfinite(allowed) |
                              (source_error > allowed))).any():
                return False
        return True

    @staticmethod
    def _moved_buffers(buffers, order, copy, moves):
        # the buffers of panel shape j: buffers[order[j]] moved by moves[copy[j]] (new position arrays, same colors)
        entries = []
        for i, k in zip(order.tolist(), copy.tolist()):
            d = buffers[i]
            off = moves[k]
            d2 = dict(d)
            if len(d['mesh_vertices']):
                d2['mesh_vertices'] = (d['mesh_vertices'] + off).astype(d['mesh_vertices'].dtype)
            if len(d['line_pts']):
                d2['line_pts'] = (d['line_pts'] + off).astype(d['line_pts'].dtype)
            entries.append(d2)
        return entries

    @staticmethod
    def _gather(starts, counts, select):
        # the indexes of the items of the groups ``select`` (group g: starts[g] .. starts[g] + counts[g]), in order
        sizes = counts[select]
        return np.repeat(starts[select] - (np.cumsum(sizes) - sizes), sizes) + np.arange(int(sizes.sum()))

    @staticmethod
    def _panel_runs(pan_first, n, offsets):
        """
        The runs of a panel plot: a run of L source shapes is in the panel L * len(offsets) times, copy after copy.
        A run ends where its first shape comes again, moved by offsets[1] - offsets[0]. Only a candidate: the caller
        checks every coordinate.

        :param pan_first:   (n * len(offsets), 2) the first point of each panel shape
        :param n:           the number of the source shapes
        :param offsets:     (len(offsets), 2) array
        :return:            (order, copy) int arrays (source shape and offset index of each panel shape), or None
        """
        count = len(offsets)
        if count == 1:
            return np.arange(n), np.zeros(n, dtype=np.intp)
        step = offsets[1] - offsets[0]
        orders, copies = [], []
        p = s = 0
        while s < n:
            window = pan_first[p + 1:p + n - s + 1]
            hits = np.flatnonzero(np.all(np.abs(window - (pan_first[p] + step)) <= 1e-9, axis=1))
            if not hits.size:
                return None
            length = int(hits[0]) + 1
            if s + length > n:
                return None
            index = np.arange(length * count)
            orders.append(s + index % length)
            copies.append(index // length)
            p += length * count
            s += length
        return np.concatenate(orders), np.concatenate(copies)

    def _reuse_plot(self, src, shapes_data, fp, tolerance, kwargs):
        # the keys of the shapes with the buffers of src, or None if the plot of src cannot be trusted for these shapes
        try:
            group = src.shapes
            if fp is None or src is self or src.deleted or not hasattr(group, 'snapshot') or \
                    not hasattr(self.shapes, 'add_batch_copy'):
                return None
            if src._plot_fp != fp or not src._has_full_plot() or len(group._indexes) != fp[0]:
                return None
            buffers = group.snapshot()

            # A transform of src sets _plot_fp to None before it maps the buffers: if the plot is still valid now,
            # the buffers of the snapshot are the ones that were hashed.
            if buffers is None or src._plot_fp != fp or not src._has_full_plot():
                return None
            return self.shapes.add_batch_copy(buffers, shapes_data, tolerance=tolerance, **kwargs)
        except Exception as e:
            self.app.log.debug("FlatCAMObj._reuse_plot() --> %s" % str(e))
            return None

    def plot_transformed(self, matrix, kind=None, update=True):
        """
        Update the plot after an affine transform of the geometry of this object, without a new triangulation:
        the vertex arrays of the shapes of the last full plot are mapped by the matrix, and the positions of the
        text annotations too. If that is not possible (no full plot, a shape without buffers) it plots the object
        again. Like plot(), it runs in the calling thread (the plugins call it from a worker thread).
        The simplification tolerance of the last plot stays as it was (it was applied before the transform).

        :param matrix:  shapely 6-tuple (a, b, d, e, xoff, yoff) that was applied to the geometry
        :param kind:    passed to plot() on fallback
        :param update:  False to skip the redraw of the collections (plot_transformed_many() does one for all
                        the objects). A fallback plot() redraws at once.
        :return:        True if the shapes were mapped, False if plot() was called
        """
        if self.deleted:
            return False

        # first: a copy that reads the buffers (reuse_plot_of) must not take mapped ones for the old geometry
        self._plot_fp = None

        done = False
        try:
            if self._has_full_plot() and hasattr(self.shapes, 'transform'):
                # the shapes keep their keys, so the signature of the full plot stays valid
                done = bool(self.shapes.transform(matrix, update=update))
                if done:
                    self._transform_annotations(matrix, update)
        except Exception as e:
            self.app.log.debug("FlatCAMObj.plot_transformed() --> %s" % str(e))
            done = False

        if not done:
            self.plot(kind=kind) if kind is not None else self.plot()
        else:
            # the zones were moved with the geometry; draw them again at the new place
            self.plot_zones()
        return done

    def _transform_annotations(self, matrix, update):
        # map the text annotations of the plot (CNCJob) and their model-side copy by the matrix
        annotation = getattr(self, 'annotation', None)
        if annotation is not None and hasattr(annotation, 'transform'):
            annotation.transform(matrix, update=update)

        annotations = getattr(self, 'annotations_dict', None)
        if annotations:
            a, b, d, e, xoff, yoff = (float(v) for v in matrix)
            for item in annotations.values():
                if len(item['pos']):
                    pts = np.asarray(item['pos'], dtype=np.float64)[:, :2]
                    item['pos'] = [(x, y) for x, y in zip((pts[:, 0] * a + pts[:, 1] * b + xoff).tolist(),
                                                          (pts[:, 0] * d + pts[:, 1] * e + yoff).tolist())]

    def _shapes_signature(self):
        try:
            idx = self.shapes._indexes
        except AttributeError:
            return None
        if not idx:
            return None
        return len(idx), idx[0], idx[-1]

    def mark_full_plot(self):
        """
        Call this at the end of a plot() that added all the shapes of the object, with the current options.
        After this, show_plotted_shapes() can show or hide these shapes without a new plot.

        :return: None
        """
        self._full_plot_sig = self._shapes_signature()
        # a plot that did not use the buffers of the plot before it must not keep them in memory
        self._own_plot = None

    def sync_tool_plot_checkboxes(self, flag):
        """Set the plot checkbox of every tool row to the object state; objects without a tool table do nothing."""

    def show_plotted_shapes(self, visible, kind=None):
        """
        Show or hide the shapes of the last full plot. There is no new tessellation of the geometry,
        so this is much faster than plot() for big objects.

        :param visible: True to show the shapes, False to hide them
        :param kind:    Used by only some of the FlatCAM objects
        :return:        True if done. False if the shapes are not the last full plot; then call plot().
        """
        if not self._has_full_plot():
            return False

        self.shapes.visible = visible
        FlatCAMObj._sync_zone_visibility(self, visible)
        return True

    # ------------------------------------------------------------------------------------------------------------
    # exclusion zones: drawn by the object (a second group of shapes), edited with undo steps
    # ------------------------------------------------------------------------------------------------------------
    ZONE_COLOR = '#CC0000FF'
    ZONE_FACE_COLOR = '#CC000040'
    ZONE_LAYER = 2          # over the copper

    def zones_to_draw(self):
        """The zones that must be on the canvas now: all of them (the explicit show-all toggle), those of the plugin
        whose panel shows the object, or none (Basic mode and an unchecked option hide the panel preview)."""
        if self.deleted or not getattr(self, 'exclusion_zones', None):
            return []
        try:
            if not self.obj_options.get('plot'):
                return []
        except Exception:
            return []
        if getattr(self, 'zones_always_drawn', False):
            return all_zones(self.exclusion_zones)
        plugin = getattr(self, 'zones_panel_open', False)
        return zones_of(self.exclusion_zones, plugin) if plugin else []

    def zones_wanted(self):
        """True if zones must be on the canvas now."""
        return bool(self.zones_to_draw())

    def plot_zones(self, update=True):
        """
        Draw the zones again if zones_to_draw() has some, else remove them. Same thread rule as plot(): it runs in the
        calling thread. It never touches the canvas of an object without zones to draw (headless, Tcl).
        """
        group = getattr(self, 'zone_shapes', None)
        if group is None:
            return
        try:
            had_shapes = bool(group._indexes)
            group.clear(False)
            zones = self.zones_to_draw()
            for zone in zones:
                group.add(shape=zone, color=self.ZONE_COLOR, face_color=self.ZONE_FACE_COLOR, update=False,
                          layer=self.ZONE_LAYER, tolerance=None)
            if update and (zones or had_shapes) and not self.defer_redraw:
                group.redraw()
        except Exception as e:
            self.app.log.exception("FlatCAMObj.plot_zones() --> %s" % str(e))

    def _sync_zone_visibility(self, visible):
        # the zones follow the visibility of the shapes of the object: hidden = not on the canvas. Called through the
        # class by the visibility code, so an object without zones (or a test double) is a no-op.
        group = getattr(self, 'zone_shapes', None)
        if group is None:
            return
        if visible:
            FlatCAMObj.plot_zones(self)
        elif group._indexes:
            group.clear(True)

    def set_zones_panel_open(self, plugin):
        """The panel of a plugin shows the zones of that plugin (the plugin key), or no panel shows them (False)."""
        plugin = plugin or False
        if plugin == self.zones_panel_open:
            return
        self.zones_panel_open = plugin
        self.plot_zones()

    def zones_of(self, plugin):
        """The exclusion zones of one plugin (a new list)."""
        return zones_of(self.exclusion_zones, plugin)

    def set_exclusion_zones(self, store):
        """Replace the zones of all the plugins (no history step; see add_exclusion_zones()), redraw, emit
        zones_changed."""
        self.exclusion_zones = copy_zones(store)
        # the zones are saved with the project
        self.app.should_we_save = True
        self.plot_zones()
        self.zones_changed.emit()

    def add_exclusion_zones(self, plugin, zones, label=None):
        """Add zones of one plugin (Shapely polygons, object coordinates): 1 undo step. Nothing to add: no step."""
        self._edit_zones(with_zones(self.exclusion_zones, plugin, self.zones_of(plugin) + list(zones)),
                         label or _("Add exclusion zones"))

    def clear_exclusion_zones(self, plugin, label=None):
        """Remove all the zones of one plugin: 1 undo step. No zones: no step."""
        self._edit_zones(with_zones(self.exclusion_zones, plugin, []), label or _("Clear exclusion zones"))

    def _edit_zones(self, after, label):
        before = copy_zones(self.exclusion_zones)
        if states_equal(before, after):
            return
        self.set_exclusion_zones(after)
        history_of(self.app).record_zones(label, self, before, after)

    def bring_to_top(self):
        """
        Draw the shapes of the last full plot over the shapes of the other objects. There is no new tessellation
        of the geometry, so this is much faster than plot() for big objects.

        :return:        True if done. False if the shapes are not the last full plot; then call plot().
        """
        if not self._has_full_plot():
            return False

        self.shapes.move_to_top()
        return True

    def _has_full_plot(self):
        # True if the shapes of the last full plot are still on the canvas
        sig = self._shapes_signature()
        if sig is None or sig != self._full_plot_sig:
            return False

        # a clear of all the canvas removes the shapes but not the keys in the group
        data = self.shapes._collection.data
        return sig[1] in data and sig[2] in data

    def single_object_plot(self):
        def plot_task():
            with self.app.proc_container.new('%s ...' % _("Plotting")):
                self.plot()
            self.app.app_obj.object_changed.emit(self)

        self.app.worker_task.emit({'fcn': plot_task, 'params': []})

    def add_shape(self, **kwargs):
        tol = kwargs['tolerance'] if 'tolerance' in kwargs else self.drawing_tolerance

        if self.deleted:
            raise ObjectDeleted()
        else:
            # a plot with single shapes is not a batch that a copy can take
            self._plot_fp = None
            key = self.shapes.add(tolerance=tol, **kwargs)
        return key

    def add_shapes_batch(self, shapes_data, **kwargs):
        """
        Batch version of add_shape(). Submits all shapes in one pool call unless synchronous=True.

        :param shapes_data: list of dicts with keys: 'shape', 'color', 'face_color', 'alpha', 'layer', 'tolerance'
        :param kwargs: passed to ShapeCollectionVisual.add_batch(); synchronous prepares uncached shapes locally
        :return: list of shape keys
        """
        tol = kwargs.pop('tolerance', self.drawing_tolerance)
        synchronous = kwargs.pop('synchronous', False)

        if self.deleted:
            raise ObjectDeleted()

        # Only a plot of exactly one batch is described by the hash; a copy takes the buffers once, at its first batch
        fp = shapes_fingerprint(shapes_data)
        src, self._reuse_src = self._reuse_src, None
        self._plot_batches += 1
        self._plot_fp = fp if self._plot_batches == 1 else None
        # (fingerprint, shapes) of a one-batch plot, as one value: a panel checks its geometry against these shapes
        self._plot_shapes = (fp, [item['shape'] for item in shapes_data]) \
            if self._plot_batches == 1 and fp is not None else None
        offsets, self._reuse_offsets = self._reuse_offsets, None
        if src is not None:
            if offsets is not None:
                keys = self._reuse_translated_plot(src, shapes_data, fp, tol, kwargs, offsets)
            else:
                keys = self._reuse_plot(src, shapes_data, fp, tol, kwargs)
            if keys is not None:
                return keys

        # the buffers of the last plot of this object, taken by plot() before it cleared the shapes
        own, self._own_plot = self._own_plot, None
        if own is not None and self._plot_batches == 1 and fp is not None and own[0] == fp \
                and hasattr(self.shapes, 'add_batch_copy'):
            try:
                keys = self.shapes.add_batch_copy(own[1], shapes_data, tolerance=tol, **kwargs)
            except Exception as e:
                self.app.log.debug("FlatCAMObj.add_shapes_batch() own buffers --> %s" % str(e))
                keys = None
            if keys is not None:
                return keys

        panel_offsets = vars(self).get('_panel_offsets')
        if panel_offsets is not None and self._plot_batches == 1 and fp is not None:
            keys = self._reuse_own_copies(shapes_data, tol, kwargs, panel_offsets)
            if keys is not None:
                return keys

        if synchronous:
            # Keep the batch fingerprint for later reuse without pool serialization of cheap outline rings.
            return [self.shapes.add(**{'tolerance': tol, **kwargs, **item}) for item in shapes_data]
        return self.shapes.add_batch(shapes_data, tolerance=tol, **kwargs)

    def add_mark_shape(self, **kwargs):
        tol = kwargs['tolerance'] if 'tolerance' in kwargs else self.drawing_tolerance

        if self.deleted:
            raise ObjectDeleted()
        else:
            key = self.mark_shapes.add(tolerance=tol, layer=0, **kwargs)
        return key

    @property
    def visible(self):
        """
        This property is used by Editors to turn off plotting for the original object that is edited,
        such that when deleting certain elements there is no background plot in place to confuse things.
        :return:
        :rtype:
        """
        return self.shapes.visible

    @visible.setter
    def visible(self, value, threaded=True):
        self.app.log.debug("FlatCAMObj.visible()")

        # self.shapes.enabled = not self.shapes.enabled

        current_visibility = self.shapes.visible
        self.shapes.visible = current_visibility   # maybe this is slower in VisPy? use enabled property?

        def task(visibility):
            if visibility is True:
                if value is False:
                    self.shapes.visible = False
            else:
                if value is True:
                    self.shapes.visible = True

            # Not all object types has annotations
            try:
                self.annotation.visible = value
            except Exception:
                pass

            # in the same task: the zones follow the shapes of the object
            FlatCAMObj._sync_zone_visibility(self, value)

        if threaded:
            self.app.worker_task.emit({'fcn': task, 'params': [current_visibility]})
        else:
            task(current_visibility)

    def clear(self, update=False):
        self.shapes.clear(update)
        zone_shapes = getattr(self, 'zone_shapes', None)
        if zone_shapes is not None:
            zone_shapes.clear(update)

        # Not all object types has annotations
        try:
            self.annotation.clear(update)
        except Exception:
            pass

    def set_ui(self, ui):
        self.ui = ui

        self.form_fields = {"name": self.ui.name_entry}

        assert isinstance(self.ui, ObjectUI)
        self.ui.name_entry.returnPressed.connect(self.on_name_activate)

        try:
            # it will raise an exception for those FlatCAM objects that do not build UI with the common elements
            self.ui.offset_button.clicked.connect(self.on_offset_button_click)
        except (TypeError, AttributeError):
            pass

        try:
            self.ui.scale_button.clicked.connect(self.on_scale_button_click)
        except (TypeError, AttributeError):
            pass

        try:
            self.ui.offsetvector_entry.returnPressed.connect(self.on_offset_button_click)
        except (TypeError, AttributeError):
            pass

        # Creates problems on focusOut
        try:
            self.ui.scale_entry.returnPressed.connect(self.on_scale_button_click)
        except (TypeError, AttributeError):
            pass

        try:
            self.ui.transformations_button.clicked.connect(lambda: self.app.transform_tool.run(toggle=True))
        except (TypeError, AttributeError):
            pass

        # self.ui.skew_button.clicked.connect(self.on_skew_button_click)

    def build_ui(self):
        """
        Sets up the UI/form for this object. Show the UI in the App.

        :return: None
        """

        # during a project load the Properties tab is built for the selected object when the load ends
        if getattr(self, '_load_batch', None) is not None:
            return

        # the panel of an open editor stays: an object that ends now must not take its place
        if self.app.call_source != 'app' and self.app.ui_actions.editor_panel_shown():
            return

        self.muted_ui = True
        self.app.log.debug(sys._getframe(1).f_code.co_name + "--> FlatCAMObj.build_ui()")

        try:
            # HACK: disconnect the scale entry signal since on focus out event will trigger an undesired scale()
            # it seems that the takewidget() does generate a focus out event for the QDoubleSpinbox ...
            # and reconnect after the takeWidget() is done
            # self.ui.scale_entry.returnPressed.disconnect(self.on_scale_button_click)
            self.app.ui.properties_scroll_area.takeWidget()
            # self.ui.scale_entry.returnPressed.connect(self.on_scale_button_click)
        except Exception as e:
            self.app.log.error("FlatCAMObj.build_ui() --> Nothing to remove: %s" % str(e))

        try:
            self.app.ui.properties_scroll_area.setWidget(self.ui)
        except RuntimeError:
            try:
                self.app.ui.properties_scroll_area.setWidget(self.ui)
            except Exception:
                pass
        # self.ui.setMinimumWidth(100)
        # self.ui.setMaximumWidth(self.app.ui.properties_tab.sizeHint().width())

        self.muted_ui = False

    def on_name_activate(self, silent=None, new_name=None):
        old_name = copy(self.obj_options["name"])
        if new_name is None:
            new_name = self.ui.name_entry.get_value()

        if new_name == '':
            # no object without a name (the Project tree does not allow it either)
            new_name = old_name
        elif new_name != old_name:
            # the name of another object gets a number, as for a new object (ObjectCollection.append()): the lookups
            # by name (the Objects menu, Tcl, the plugin combos) find only the first object with a name
            new_name = unique_name(new_name, {obj.obj_options['name'] for obj in self.app.collection.get_list()
                                              if obj is not self})

        if new_name != old_name:
            # update the SHELL auto-completer model data
            try:
                self.app.regFK.remove_keyword(old_name, update=False)
                self.app.regFK.prepend_keyword(new_name)
                self.app.ui.code_editor.set_model_data(self.app.regFK.myKeywords)
            except Exception:
                self.app.log.debug(
                    "on_name_activate() --> Could not remove the old object name from auto-completer model list")

            history_of(self.app).record_rename(self, old_name, new_name)
            self.obj_options["name"] = new_name
            self.default_data["name"] = new_name
            try:
                self.ui.name_entry.set_value(new_name)
            except (AttributeError, RuntimeError):
                pass
            self.app.collection.update_view(self)
            if silent:
                self.app.inform.emit('[success] %s: %s %s: %s' % (
                    _("Name changed from"), str(old_name), _("to"), str(new_name)
                )
                                     )
        else:
            # the entry shows the name that the object keeps
            try:
                self.ui.name_entry.set_value(old_name)
            except (AttributeError, RuntimeError):
                pass

    def on_offset_button_click(self):
        self.app.defaults.report_usage("obj_on_offset_button")

        self.read_form()
        vector_val = self.ui.offsetvector_entry.get_value()

        if refuse_transform(self.app):
            return

        def worker_task():
            try:
                with self.app.proc_container.new(_("Offsetting...")):
                    with history_guard(history_of(self.app), _("Offset"), self) as before:
                        result = self.offset(vector_val)
                    try:
                        dx, dy = vector_val
                        if result != 'fail' and (dx != 0 or dy != 0):
                            history_of(self.app).record_matrix(
                                _("Offset"), [(self, affine_translate_matrix(dx, dy), before)])
                    except (TypeError, ValueError):
                        pass
                self.app.proc_container.update_view_text('')
                with self.app.proc_container.new('%s ...' % _("Plotting")):
                    self.plot()
                self.app.app_obj.object_changed.emit(self)
            finally:
                self.app.transform_tool._transform_busy = False

        self.app.transform_tool._transform_busy = True
        self.app.worker_task.emit({'fcn': worker_task, 'params': []})

    def on_scale_button_click(self):
        self.read_form()
        try:
            factor = float(self.ui.scale_entry.get_value())
        except Exception as e:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Scaling could not be executed."))
            self.app.log.exception("FlatCAMObj.on_scale_button_click() -- %s" % str(e))
            return

        if type(factor) != float:
            self.app.inform.emit('[ERROR_NOTCL] %s' % _("Scaling could not be executed."))

        # if factor is 1.0 do nothing, there is no point in scaling with a factor of 1.0
        if factor == 1.0:
            self.app.inform.emit('[success] %s' % _("Scale done."))
            return

        self.app.log.debug("FlatCAMObj.on_scale_button_click()")

        if refuse_transform(self.app):
            return

        def worker_task():
            try:
                with self.app.proc_container.new(_("Scaling...")):
                    # scale() of every object kind scales around (0, 0) when no point is given
                    with history_guard(history_of(self.app), _("Scale"), self) as before:
                        result = self.scale(factor)
                    if result != 'fail':
                        history_of(self.app).record_matrix(
                            _("Scale"), [(self, affine_scale_matrix(factor, factor, (0, 0)), before)])
                    self.app.inform.emit('[success] %s' % _("Scale done."))

                self.app.proc_container.update_view_text('')
                with self.app.proc_container.new('%s ...' % _("Plotting")):
                    self.plot()
                self.app.app_obj.object_changed.emit(self)
            finally:
                self.app.transform_tool._transform_busy = False

        self.app.transform_tool._transform_busy = True
        self.app.worker_task.emit({'fcn': worker_task, 'params': []})

    def on_skew_button_click(self):
        self.app.defaults.report_usage("obj_on_skew_button")
        self.read_form()
        x_angle = self.ui.xangle_entry.get_value()
        y_angle = self.ui.yangle_entry.get_value()

        if refuse_transform(self.app):
            return

        def worker_task():
            try:
                with self.app.proc_container.new(_("Skewing...")):
                    # skew() takes its origin inside the object kind: a snapshot does not depend on it
                    with history_of(self.app).snapshot(_("Skew"), [self]):
                        self.skew(x_angle, y_angle)
                self.app.proc_container.update_view_text('')
                with self.app.proc_container.new('%s ...' % _("Plotting")):
                    self.plot()
                self.app.app_obj.object_changed.emit(self)
            finally:
                self.app.transform_tool._transform_busy = False

        self.app.transform_tool._transform_busy = True
        self.app.worker_task.emit({'fcn': worker_task, 'params': []})

    def to_form(self):
        """
        Copies options to the UI form.

        :return: None
        """
        self.app.log.debug(sys._getframe(1).f_code.co_name + " --> FlatCAMObj.to_form()")
        for option in self.obj_options:
            try:
                self.set_form_item(option)
            except Exception as err:
                self.app.log.error("Unexpected error: %s" % str(sys.exc_info()), str(err))

    def read_form(self):
        """
        Reads form into ``self.obj_options``.

        :return: None
        :rtype: None
        """
        self.app.log.debug(sys._getframe(1).f_code.co_name + "--> FlatCAMObj.read_form()")
        for option in self.obj_options:
            try:
                self.read_form_item(option)
            except Exception:
                self.app.log.warning("Unexpected error: %s" % str(sys.exc_info()))

    def set_form_item(self, option):
        """
        Copies the specified option to the UI form.

        :param option: Name of the option (Key in ``self.obj_options``).
        :type option: str
        :return: None
        """

        try:
            self.form_fields[option].set_value(self.obj_options[option])
        except KeyError:
            # self.app.log.warn("Tried to set an option or field that does not exist: %s" % option)
            pass
        except (AttributeError, RuntimeError):
            if option != 'name':
                raise

    def read_form_item(self, option):
        """
        Reads the specified option from the UI form into ``self.obj_options``.

        :param option: Name of the option.
        :type option: str
        :return: None
        """
        try:
            widget = self.form_fields[option]
            value = widget.get_value()
            stored = self.obj_options.get(option)
            # A spin box shows a number at its decimals: the shown number is not a change, keep the stored one.
            if (isinstance(stored, (int, float)) and isinstance(value, (int, float)) and
                    not isinstance(stored, bool) and not isinstance(value, bool)):
                decimals = getattr(widget, 'decimals', None)    # an int on the entries, a method on the spin boxes
                if callable(decimals):
                    decimals = decimals()
                if isinstance(decimals, int) and round(stored, decimals) == round(value, decimals):
                    return
            self.obj_options[option] = value
        except KeyError:
            pass
            # self.app.log.warning("Failed to read option from field: %s" % option)

    def serialize(self):
        """
        Returns a representation of the object as a dictionary so
        it can be later exported as JSON. Override this method.

        :return: Dictionary representing the object
        :rtype: dict
        """
        return

    def deserialize(self, obj_dict):
        """
        Re-builds an object from its serialized version.

        :param obj_dict: Dictionary representing a FlatCAMObj
        :type obj_dict: dict
        :return: None
        """
        return

    def update_filters(self, last_ext, filter_string):
        """
        Will modify the filter string that is used when saving a file (a list of file extensions) to have the last
        used file extension as the first one in the special string

        :param last_ext:        The file extension that was last used to save a file
        :param filter_string:   A key in self.app.options that holds a string with the filter from QFileDialog
        used when saving a file
        :return:                None
        """

        filters = copy(self._app_option(filter_string))
        filter_list = filters.split(';;')
        filter_list_enum_1 = enumerate(filter_list)

        # search for the last element in the filters which should always be "All Files (*.*)"
        last_elem = ''
        for elem in list(filter_list_enum_1):
            if '(*.*)' in elem[1]:
                last_elem = filter_list.pop(elem[0])

        filter_list_enum = enumerate(filter_list)
        for elem in list(filter_list_enum):
            if '.' + last_ext in elem[1]:
                used_ext = filter_list.pop(elem[0])

                # sort the extensions back
                filter_list.sort(key=lambda x: x.rpartition('.')[2])

                # add as a first element the last used extension
                filter_list.insert(0, used_ext)
                # add back the element that should always be the last (All Files)
                filter_list.append(last_elem)

                self.app.options[filter_string] = ';;'.join(filter_list)
                return

    def add_properties_items(self, obj, treeWidget):
        self.treeWidget = treeWidget
        parent = self.treeWidget.invisibleRootItem()
        apertures = ''
        tools = ''
        drills = ''
        slots = ''
        others = ''

        font = QtGui.QFont()
        font.setBold(True)

        p_color = QtGui.QColor("#000000") if self._app_option('global_theme') in ['default', 'light'] \
            else QtGui.QColor("#FFFFFF")

        # main Items categories
        dims = self.treeWidget.addParent(
            parent, _('Dimensions'), expanded=True, color=p_color, font=font)
        options = self.treeWidget.addParent(parent, _('Options'), color=p_color, font=font)

        if obj.kind.lower() == 'gerber':
            apertures = self.treeWidget.addParent(
                parent, _('Apertures'), expanded=True, color=p_color, font=font)
        else:
            tools = self.treeWidget.addParent(
                parent, _('Tools'), expanded=True, color=p_color, font=font)

        if obj.kind.lower() == 'excellon':
            drills = self.treeWidget.addParent(
                parent, _('Drills'), expanded=True, color=p_color, font=font)
            slots = self.treeWidget.addParent(
                parent, _('Slots'), expanded=True, color=p_color, font=font)

        if obj.kind.lower() == 'cncjob':
            others = self.treeWidget.addParent(
                parent, _('Others'), expanded=True, color=p_color, font=font)

        # separator = self.treeWidget.addParent(parent, '')

        def job_thread(obj_prop):
            self.app.proc_container.new(_("Calculating dimensions ... Please wait."))

            length = 0.0
            width = 0.0
            area = 0.0
            copper_area = 0.0

            geo = obj_prop.solid_geometry
            if geo:
                # calculate physical dimensions
                try:
                    xmin, ymin, xmax, ymax = obj_prop.bounds()

                    length = abs(xmax - xmin)
                    width = abs(ymax - ymin)
                except Exception as ee:
                    self.app.log.error("FlatCAMObj.add_properties_items() -> calculate dimensions --> %s" % str(ee))

                # calculate box area
                if self.app.app_units.lower() == 'mm':
                    area = (length * width) / 100
                else:
                    area = length * width

                if obj_prop.kind.lower() == 'gerber' and geo:
                    # calculate copper area
                    try:
                        for geo_el in geo:
                            copper_area += geo_el.area
                    except TypeError:
                        copper_area += geo.area
                    copper_area /= 100
            else:
                xmin = []
                ymin = []
                xmax = []
                ymax = []

                if obj_prop.kind.lower() == 'cncjob':
                    # CNCJob created from Excellon or Geometry object
                    try:
                        for tool_k in obj_prop.tools:
                            x0, y0, x1, y1 = unary_union(obj_prop.tools[tool_k]['solid_geometry']).bounds
                            xmin.append(x0)
                            ymin.append(y0)
                            xmax.append(x1)
                            ymax.append(y1)
                    except Exception as ee:
                        self.app.log.error("FlatCAMObj.add_properties_items() cncjob --> %s" % str(ee))
                else:
                    try:
                        if obj_prop.tools:
                            for tool_k in obj_prop.tools:
                                t_geo = obj_prop.tools[tool_k]['solid_geometry']
                                try:
                                    x0, y0, x1, y1 = unary_union(t_geo).bounds
                                except Exception:
                                    continue
                                xmin.append(x0)
                                ymin.append(y0)
                                xmax.append(x1)
                                ymax.append(y1)
                    except Exception as ee:
                        self.app.log.error("FlatCAMObj.add_properties_items() not cncjob tools --> %s" % str(ee))

                if xmin and ymin and xmax and ymax:
                    xmin = min(xmin)
                    ymin = min(ymin)
                    xmax = max(xmax)
                    ymax = max(ymax)

                    length = abs(xmax - xmin)
                    width = abs(ymax - ymin)

                    # calculate box area
                    if self.app.app_units.lower() == 'mm':
                        area = (length * width) / 100
                    else:
                        area = length * width

                if obj_prop.kind.lower() == 'gerber' and obj_prop.tools:
                    # calculate copper area

                    # create a complete solid_geometry from the tools
                    geo_tools = []
                    for tool_k in obj_prop.tools:
                        if 'solid_geometry' in obj_prop.tools[tool_k]:
                            for geo_el in obj_prop.tools[tool_k]['solid_geometry']:
                                geo_tools.append(geo_el)

                    for geo_el in geo_tools:
                        copper_area += geo_el.area
                    # in cm2
                    copper_area /= 100

            area_chull = 0.0
            if obj_prop.kind.lower() != 'cncjob':
                # calculate and add convex hull area
                if geo:
                    if isinstance(geo, list) and geo[0] is not None:
                        if isinstance(geo, MultiPolygon):
                            env_obj = geo.convex_hull
                        elif (isinstance(geo, MultiPolygon) and len(geo.geoms) == 1) or \
                                (isinstance(geo, list) and len(geo) == 1) and isinstance(geo[0], Polygon):
                            env_obj = unary_union(geo)
                            env_obj = env_obj.convex_hull
                        else:
                            env_obj = unary_union(geo)
                            env_obj = env_obj.convex_hull

                        area_chull = env_obj.area
                    else:
                        area_chull = 0
                else:
                    try:
                        area_chull = None
                        if obj_prop.tools:
                            area_chull_list = []
                            for tool_k in obj_prop.tools:
                                area_el = unary_union(obj_prop.tools[tool_k]['solid_geometry']).convex_hull
                                area_chull_list.append(area_el.area)
                            area_chull = max(area_chull_list)
                    except Exception as er:
                        area_chull = None
                        self.app.log.error("FlatCAMObj.add_properties_items() area chull--> %s" % str(er))

            if self.app.app_units.lower() == 'mm' and area_chull:
                area_chull = area_chull / 100

            if area_chull is None:
                area_chull = 0

            self.calculations_finished.emit(area, length, width, area_chull, copper_area, dims)

        self.app.worker_task.emit({'fcn': job_thread, 'params': [obj]})

        # Options items
        for option in obj.obj_options:
            if option == 'name':
                continue
            self.treeWidget.addChild(options, [str(option), str(obj.obj_options[option])], True)

        # Items that depend on the object type
        if obj.kind.lower() == 'gerber' and obj.tools:
            temp_ap = {}
            for ap in obj.tools:
                temp_ap.clear()
                temp_ap = deepcopy(obj.tools[ap])
                temp_ap.pop('geometry', None)

                solid_nr = 0
                follow_nr_points = 0
                follow_nr_lines = 0
                follow_nr = 0
                clear_nr = 0

                if 'geometry' in obj.tools[ap]:
                    if obj.tools[ap]['geometry']:
                        font.setBold(True)
                        for el in obj.tools[ap]['geometry']:
                            if 'solid' in el:
                                solid_nr += 1
                            if 'follow' in el:
                                if isinstance(el['follow'], Point):
                                    follow_nr_points += 1
                                elif isinstance(el['follow'], LineString):
                                    follow_nr_lines += 1
                                else:
                                    follow_nr += 1
                            if 'clear' in el:
                                clear_nr += 1
                else:
                    font.setBold(False)

                temp_ap['Solid_Geo'] = '%s %s' % (str(solid_nr), _("Polygons"))
                if follow_nr_lines > 0 and follow_nr_points == 0:
                    temp_ap['Follow_Geo'] = '%s %s' % (str(follow_nr_lines), _("LineStrings"))
                elif follow_nr_lines == 0 and follow_nr_points > 0:
                    temp_ap['Follow_Geo'] = '%s %s' % (str(follow_nr_points), _("Points"))
                else:
                    temp_ap['Follow_Geo'] = '%s %s' % \
                                            (str(follow_nr_lines + follow_nr_points + follow_nr), _("Elements"))
                temp_ap['Clear_Geo'] = '%s %s' % (str(clear_nr), _("Polygons"))

                apid = self.treeWidget.addParent(
                    apertures, str(ap), expanded=False, color=p_color, font=font)
                for key in temp_ap:
                    self.treeWidget.addChild(apid, [str(key), str(temp_ap[key])], True)
        elif obj.kind.lower() == 'excellon':
            tot_drill_cnt = 0
            tot_slot_cnt = 0

            for tool, value in obj.tools.items():
                toolid = self.treeWidget.addParent(
                    tools, str(tool), expanded=False, color=p_color, font=font)

                drill_cnt = 0  # variable to store the nr of drills per tool
                slot_cnt = 0  # variable to store the nr of slots per tool

                # Find no of drills for the current tool
                if 'drills' in value and value['drills']:
                    drill_cnt = len(value['drills'])

                tot_drill_cnt += drill_cnt

                # Find no of slots for the current tool
                if 'slots' in value and value['slots']:
                    slot_cnt = len(value['slots'])

                tot_slot_cnt += slot_cnt

                self.treeWidget.addChild(
                    toolid,
                    [
                        _('Diameter'),
                        '%.*f %s' % (self.decimals, value['tooldia'], self.app.app_units.lower())
                    ],
                    True
                )
                self.treeWidget.addChild(toolid, [_('Drills number'), str(drill_cnt)], True)
                self.treeWidget.addChild(toolid, [_('Slots number'), str(slot_cnt)], True)

            self.treeWidget.addChild(drills, [_('Drills total number:'), str(tot_drill_cnt)], True)
            self.treeWidget.addChild(slots, [_('Slots total number:'), str(tot_slot_cnt)], True)
        elif obj.kind.lower() == 'geometry':
            for tool, value in obj.tools.items():
                geo_tool = self.treeWidget.addParent(
                    tools, str(tool), expanded=False, color=p_color, font=font)
                for k, v in value.items():
                    if k == 'solid_geometry':
                        # printed_value = _('Present') if v else _('None')
                        try:
                            printed_value = str(len(v))
                        except (TypeError, AttributeError):
                            printed_value = '1'
                        self.treeWidget.addChild(geo_tool, [str(k), printed_value], True)
                    elif k == 'data':
                        tool_data = self.treeWidget.addParent(
                            geo_tool, str(k).capitalize(), color=p_color, font=font)
                        for data_k, data_v in v.items():
                            self.treeWidget.addChild(tool_data, [str(data_k), str(data_v)], True)
                    else:
                        self.treeWidget.addChild(geo_tool, [str(k), str(v)], True)
        elif obj.kind.lower() == 'cncjob':
            # for CNCJob objects made from Gerber or Geometry
            if obj.obj_options['type'].lower() == 'geometry':
                for tool, value in obj.tools.items():
                    geo_tool = self.treeWidget.addParent(
                        tools, str(tool), expanded=False, color=p_color, font=font)
                    for k, v in value.items():
                        if k == 'solid_geometry':
                            printed_value = _('Present') if v else _('None')
                            self.treeWidget.addChild(geo_tool, [_("Solid Geometry"), printed_value], True)
                        elif k == 'gcode':
                            printed_value = _('Present') if v != '' else _('None')
                            self.treeWidget.addChild(geo_tool, [_("GCode Text"), printed_value], True)
                        elif k == 'gcode_parsed':
                            printed_value = _('Present') if v else _('None')
                            self.treeWidget.addChild(geo_tool, [_("GCode Geometry"), printed_value], True)
                        elif k == 'data':
                            pass
                        else:
                            self.treeWidget.addChild(geo_tool, [str(k), str(v)], True)

                    v = value['data']
                    tool_data = self.treeWidget.addParent(
                        geo_tool, _("Tool Data"), color=p_color, font=font)
                    for data_k, data_v in v.items():
                        self.treeWidget.addChild(tool_data, [str(data_k).capitalize(), str(data_v)], True)

            # for CNCJob objects made from Excellon
            if obj.obj_options['type'].lower() == 'excellon':
                for tool_id, value in obj.tools.items():
                    tool_dia = value['tooldia']
                    exc_tool = self.treeWidget.addParent(
                        tools, str(tool_id), expanded=False, color=p_color, font=font
                    )
                    self.treeWidget.addChild(
                        exc_tool,
                        [
                            _('Diameter'),
                            '%.*f %s' % (self.decimals, tool_dia, self.app.app_units.lower())
                        ],
                        True
                    )
                    for k, v in value.items():
                        if k == 'solid_geometry':
                            printed_value = _('Present') if v else _('None')
                            self.treeWidget.addChild(exc_tool, [_("Solid Geometry"), printed_value], True)
                        elif k == 'nr_drills':
                            self.treeWidget.addChild(exc_tool, [_("Drills number"), str(v)], True)
                        elif k == 'nr_slots':
                            self.treeWidget.addChild(exc_tool, [_("Slots number"), str(v)], True)
                        elif k == 'gcode':
                            printed_value = _('Present') if v != '' else _('None')
                            self.treeWidget.addChild(exc_tool, [_("GCode Text"), printed_value], True)
                        elif k == 'gcode_parsed':
                            printed_value = _('Present') if v else _('None')
                            self.treeWidget.addChild(exc_tool, [_("GCode Geometry"), printed_value], True)
                        else:
                            pass

                    self.treeWidget.addChild(
                        exc_tool,
                        [
                            _("Depth of Cut"),
                            '%.*f %s' % (
                                self.decimals,
                                (obj.z_cut - abs(value['data']['tools_drill_offset'])),
                                self.app.app_units.lower()
                            )
                        ],
                        True
                    )
                    self.treeWidget.addChild(
                        exc_tool,
                        [
                            _("Clearance Height"),
                            '%.*f %s' % (
                                self.decimals,
                                obj.z_move,
                                self.app.app_units.lower()
                            )
                        ],
                        True
                    )
                    self.treeWidget.addChild(
                        exc_tool,
                        [
                            _("Feedrate"),
                            '%.*f %s/min' % (
                                self.decimals,
                                obj.feedrate,
                                self.app.app_units.lower()
                            )
                        ],
                        True
                    )

                    v = value['data']
                    tool_data = self.treeWidget.addParent(
                        exc_tool, _("Tool Data"), color=p_color, font=font)
                    for data_k, data_v in v.items():
                        self.treeWidget.addChild(tool_data, [str(data_k).capitalize(), str(data_v)], True)

            r_time = obj.routing_time
            if r_time > 1:
                units_lbl = 'min'
            else:
                r_time *= 60
                units_lbl = 'sec'
            r_time = math.ceil(float(r_time))
            self.treeWidget.addChild(
                others,
                [
                    '%s:' % _('Routing time'),
                    '%.*f %s' % (self.decimals, r_time, units_lbl)],
                True
            )
            self.treeWidget.addChild(
                others,
                [
                    '%s:' % _('Travelled distance'),
                    '%.*f %s' % (self.decimals, obj.travel_distance, self.app.app_units.lower())
                ],
                True
            )

        # treeWidget.addChild(separator, [''])

    def update_area_chull(self, area, length, width, chull_area, copper_area, location):

        # add dimensions
        self.treeWidget.addChild(
            location,
            ['%s:' % _('Length'), '%.*f %s' % (self.decimals, length, self.app.app_units.lower())],
            True
        )
        self.treeWidget.addChild(
            location,
            ['%s:' % _('Width'), '%.*f %s' % (self.decimals, width, self.app.app_units.lower())],
            True
        )

        # add box area
        if self.app.app_units.lower() == 'mm':
            self.treeWidget.addChild(location, ['%s:' % _('Box Area'), '%.*f %s' % (self.decimals, area, 'cm2')], True)
            self.treeWidget.addChild(
                location,
                ['%s:' % _('Convex_Hull Area'), '%.*f %s' % (self.decimals, chull_area, 'cm2')],
                True
            )

        else:
            self.treeWidget.addChild(location, ['%s:' % _('Box Area'), '%.*f %s' % (self.decimals, area, 'in2')], True)
            self.treeWidget.addChild(
                location,
                ['%s:' % _('Convex_Hull Area'), '%.*f %s' % (self.decimals, chull_area, 'in2')],
                True
            )

        # add copper area
        if self.app.app_units.lower() == 'mm':
            self.treeWidget.addChild(
                location, ['%s:' % _('Copper Area'), '%.*f %s' % (self.decimals, copper_area, 'cm2')], True)
        else:
            self.treeWidget.addChild(
                location, ['%s:' % _('Copper Area'), '%.*f %s' % (self.decimals, copper_area, 'in2')], True)

        for col in range(self.treeWidget.columnCount()):
            self.ui.treeWidget.resizeColumnToContents(col)

    @staticmethod
    def poly2rings(poly):
        return [poly.exterior] + [interior for interior in poly.interiors]

    @property
    def drawing_tolerance(self):
        self.units = self.app.app_units.upper()
        from appCommon.units_registry import unit_factor

        factor = unit_factor(self._drawing_tolerance_units, self.units)
        return self._drawing_tolerance if factor is None else self._drawing_tolerance * factor

    @drawing_tolerance.setter
    def drawing_tolerance(self, value):
        self.units = self.app.app_units.upper()
        self._drawing_tolerance = value
        self._drawing_tolerance_units = self.units or 'MM'

    def delete(self):
        # Free resources
        del self.ui
        del self.obj_options

        # Set flag
        self.deleted = True


def shapes_fingerprint(shapes_data):
    """
    (shape count, hash) of the geometry of a batch of shapes: the order, the types, the size of each shape, of each
    part and of each polygon ring, and all the coordinates. The same fingerprint means the same shapes, so the same
    triangulation. None if it cannot be made.
    """
    try:
        import hashlib
        import shapely
        geoms = np.empty(len(shapes_data), dtype=object)
        for i, item in enumerate(shapes_data):
            geoms[i] = item['shape']
        parts = shapely.get_parts(geoms)
        digest = hashlib.blake2b(digest_size=16)
        for values, dtype in ((shapely.get_type_id(geoms), np.int8),
                              (shapely.get_num_coordinates(geoms), np.int64),
                              (shapely.get_type_id(parts), np.int8),
                              (shapely.get_num_coordinates(parts), np.int64),
                              (shapely.get_num_coordinates(shapely.get_rings(parts)), np.int64),
                              (shapely.get_coordinates(geoms), np.float64)):
            data = np.ascontiguousarray(values, dtype=dtype).tobytes()
            digest.update(len(data).to_bytes(8, 'little'))
            digest.update(data)
        return len(geoms), digest.digest()
    except Exception:
        return None


def plot_transformed_many(objects, matrix):
    """
    plot_transformed() for several objects with ONE redraw of each shared collection, not one for each object.
    An object that cannot be mapped is plotted again (its own redraw). Safe from a worker thread, like plot().

    :param objects: the objects that got the same matrix
    :param matrix:  shapely 6-tuple (a, b, d, e, xoff, yoff) that was applied to the geometry of the objects
    :return:        list: True for an object that was mapped, False for one that was plotted again
    """
    results = []
    collections = {}
    for obj in objects:
        done = bool(obj.plot_transformed(matrix, update=False))
        results.append(done)
        if not done:
            continue
        shapes = getattr(obj.shapes, '_collection', None)
        if shapes is not None:
            collections[id(shapes)] = shapes
        annotation = getattr(obj, 'annotation', None)
        if getattr(annotation, '_index', None) is not None:
            collections[id(annotation._collection)] = annotation._collection

    for collection in collections.values():
        try:
            # a shape collection needs the list: it collects the results of the pool; a text collection has none
            collection.redraw([]) if hasattr(collection, 'transform_keys') else collection.redraw()
        except Exception as e:
            logging.getLogger('base').debug("plot_transformed_many() --> %s" % str(e))
    return results

