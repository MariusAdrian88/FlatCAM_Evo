# ###########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# https://github.com/MariusAdrian88/FlatCAM_Evo            #
# Author: Juan Pablo Caram (c)                              #
# Date: 2/5/2014                                            #
# MIT Licence                                               #
# Modified by Marius Stanciu (2019)                          #
# ###########################################################

from appHandlers.appHistory import history_of
from PyQt6 import QtGui, QtWidgets, QtCore
from PyQt6.QtCore import QPoint

from contextlib import nullcontext
from copy import deepcopy
import numpy as np

from appCommon.SafeEval import safe_eval
from appPlugins.Common.editor_state import refuse_transform

from camlib import (affine_mirror_matrix, affine_rotate_matrix, affine_skew_matrix, affine_translate_matrix, app_option)
from appHandlers.appHistory import object_state, restore_object_state, supports_matrix, transform_metadata

import builtins
from appHandlers.appSourceRegen import schedule as schedule_source, waiting as source_waiting
import gettext

if '_' not in builtins.__dict__:
    _ = gettext.gettext

ORIGIN_SNAP_PX = 10     # screen distance of the Set Origin snap to an object corner or center


def history_guard(history, label, obj):
    """
    Context manager for the change of 1 object: a matrix kind is recorded with record_matrix() after the change, the
    other kinds (a CNCJob object) get a snapshot step.
    """
    if supports_matrix(obj):
        return nullcontext(transform_metadata(obj))
    return history.snapshot(label, [obj])


def change_object(obj, change):
    """
    change(obj) moves or transforms the object. For a CNCJob the G-code text (source_file) is made again in the same
    step. If that fails, the job and its text are put back as they were: the Sender must not get an old text for a
    moved job.

    :return: False if the object was not changed
    """
    if str(getattr(obj, 'kind', '')).lower() != 'cncjob':
        return change(obj) != 'fail'
    checkpoint, source = object_state(obj), obj.source_file
    try:
        done = change(obj) != 'fail' and obj.regenerate_source() is not False
    except Exception:
        obj.app.log.exception('change_object()')
        done = False
    if not done:
        restore_object_state(obj, checkpoint)
        obj.source_file = source
    return done


def _finish_origin_move(app, result, retry):
    """GUI completion shared by lower-left and custom-origin group moves."""
    if not result['refreshed']:
        for obj, bounds in result['updates']:
            for key, value in zip(('xmin', 'ymin', 'xmax', 'ymax'), bounds):
                obj.obj_options[key] = value
            try:
                obj.set_offset_values(bounds=bounds)
            except AttributeError:
                pass
            app.app_obj.object_changed.emit(obj)
        # Refresh the overlay once, using bounds already computed by the worker.
        app.delete_selection_shape()
        result['refreshed'] = True
    if result['error'] is not None:
        app.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Failed."), result['error']))
        return
    if result['threaded']:
        if app.plotcanvas.fit_view(blocking=False) is False:
            QtCore.QTimer.singleShot(25, lambda: retry(result))
            return
    else:
        app.plotcanvas.fit_view()
    app.inform.emit('[success] %s...' % _('Origin set'))


class AppObjectOps(QtCore.QObject):
    """Handler for object operations: transforms (flip, rotate, skew), copy, delete, move."""

    move_origin_finished = QtCore.pyqtSignal(object)

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.log = app.log
        self.inform = app.inform
        self.options = app.options
        self.defaults = app.defaults
        self.ui = app.ui
        self.move_origin_finished.connect(self._on_move_origin_finished)

    def _report_not_changed(self, objects):
        names = ', '.join(str(obj.obj_options.get('name', '')) for obj in objects)
        self.inform.emit('[ERROR_NOTCL] %s: %s.' % (_("Action was not executed"), names))

    def on_flipy(self):
        """
        Executed when the menu entry in Options -> Flip on Y axis is clicked.

        :return:
        """
        self.defaults.report_usage("on_flipy()")
        if refuse_transform(self.app):
            return

        obj_list = self.app.collection.get_selected()
        xminlist = []
        yminlist = []
        xmaxlist = []
        ymaxlist = []

        if not obj_list:
            self.inform.emit('[WARNING_NOTCL] %s' % _("No object is selected."))
        else:
            try:
                # first get a bounding box to fit all
                for obj in obj_list:
                    xmin, ymin, xmax, ymax = obj.bounds()
                    xminlist.append(xmin)
                    yminlist.append(ymin)
                    xmaxlist.append(xmax)
                    ymaxlist.append(ymax)

                # get the minimum x,y and maximum x,y for all objects selected
                xminimal = min(xminlist)
                yminimal = min(yminlist)
                xmaximal = max(xmaxlist)
                ymaximal = max(ymaxlist)

                px = 0.5 * (xminimal + xmaximal)
                py = 0.5 * (yminimal + ymaximal)

                # execute mirroring
                label = _("Flip on Y axis")
                failed = []
                with history_of(self.app).group(label):
                    for obj in obj_list:
                        with history_guard(history_of(self.app), label, obj) as before:
                            done = change_object(obj, lambda item: item.mirror('X', [px, py]))
                        if not done:
                            failed.append(obj)
                            continue
                        history_of(self.app).record_matrix(
                            label, [(obj, affine_mirror_matrix('X', (px, py)), before)])
                        # the exported text (source_file) must follow the geometry; a CNCJob has it already
                        if str(getattr(obj, 'kind', '')).lower() != 'cncjob':
                            obj.regenerate_source()
                        obj.plot()
                        self.app.app_obj.object_changed.emit(obj)
                if failed:
                    self._report_not_changed(failed)
                else:
                    self.inform.emit('[success] %s.' % _("Flip on Y axis done"))

            except Exception as e:
                self.inform.emit('[ERROR_NOTCL] %s: %s.' % (_("Action was not executed"), str(e)))
                return

    def on_flipx(self):
        """
        Executed when the menu entry in Options -> Flip on X axis is clicked.

        :return:
        """
        self.defaults.report_usage("on_flipx()")
        if refuse_transform(self.app):
            return

        obj_list = self.app.collection.get_selected()
        xminlist = []
        yminlist = []
        xmaxlist = []
        ymaxlist = []

        if not obj_list:
            self.inform.emit('[WARNING_NOTCL] %s' % _("No object is selected."))
        else:
            try:
                # first get a bounding box to fit all
                for obj in obj_list:
                    xmin, ymin, xmax, ymax = obj.bounds()
                    xminlist.append(xmin)
                    yminlist.append(ymin)
                    xmaxlist.append(xmax)
                    ymaxlist.append(ymax)

                # get the minimum x,y and maximum x,y for all objects selected
                xminimal = min(xminlist)
                yminimal = min(yminlist)
                xmaximal = max(xmaxlist)
                ymaximal = max(ymaxlist)

                px = 0.5 * (xminimal + xmaximal)
                py = 0.5 * (yminimal + ymaximal)

                # execute mirroring
                label = _("Flip on X axis")
                failed = []
                with history_of(self.app).group(label):
                    for obj in obj_list:
                        with history_guard(history_of(self.app), label, obj) as before:
                            done = change_object(obj, lambda item: item.mirror('Y', [px, py]))
                        if not done:
                            failed.append(obj)
                            continue
                        history_of(self.app).record_matrix(
                            label, [(obj, affine_mirror_matrix('Y', (px, py)), before)])
                        # the exported text (source_file) must follow the geometry; a CNCJob has it already
                        if str(getattr(obj, 'kind', '')).lower() != 'cncjob':
                            obj.regenerate_source()
                        obj.plot()
                        self.app.app_obj.object_changed.emit(obj)
                if failed:
                    self._report_not_changed(failed)
                else:
                    self.inform.emit('[success] %s.' % _("Flip on X axis done"))

            except Exception as e:
                self.inform.emit('[ERROR_NOTCL] %s: %s.' % (_("Action was not executed"), str(e)))
                return

    def on_rotate(self, silent=False, preset=None):
        """
        Executed when Options -> Rotate Selection menu entry is clicked.

        :param silent:  If silent is True then use the preset value for the angle of the rotation.
        :param preset:  A value to be used as predefined angle for rotation.
        :return:
        """
        self.defaults.report_usage("on_rotate()")
        if refuse_transform(self.app):
            return

        obj_list = self.app.collection.get_selected()
        xminlist = []
        yminlist = []
        xmaxlist = []
        ymaxlist = []

        if not obj_list:
            self.inform.emit('[WARNING_NOTCL] %s' % _("No object is selected."))
        else:
            if silent is False:
                from appGUI.GUIElements import FCInputDoubleSpinner
                rotatebox = FCInputDoubleSpinner(title=_("Transform"), text=_("Enter the Angle value:"),
                                                 min=-360, max=360, decimals=4,
                                                 init_val=float(app_option(self, 'tools_transform_rotate', 90)),
                                                 parent=self.ui)
                rotatebox.setWindowIcon(QtGui.QIcon(self.app.resource_location + '/rotate.png'))
                num, ok = rotatebox.get_value()
            else:
                num = preset
                ok = True

            if ok:
                try:
                    # first get a bounding box to fit all
                    for obj in obj_list:
                        xmin, ymin, xmax, ymax = obj.bounds()
                        xminlist.append(xmin)
                        yminlist.append(ymin)
                        xmaxlist.append(xmax)
                        ymaxlist.append(ymax)

                    # get the minimum x,y and maximum x,y for all objects selected
                    xminimal = min(xminlist)
                    yminimal = min(yminlist)
                    xmaximal = max(xmaxlist)
                    ymaximal = max(ymaxlist)
                    px = 0.5 * (xminimal + xmaximal)
                    py = 0.5 * (yminimal + ymaximal)

                    label = _("Rotate")
                    matrix = affine_rotate_matrix(-float(num), (px, py))
                    failed = []
                    with history_of(self.app).group(label):
                        for sel_obj in obj_list:
                            with history_guard(history_of(self.app), label, sel_obj) as before:
                                done = change_object(sel_obj, lambda item: item.rotate(-float(num), point=(px, py)))
                            if not done:
                                failed.append(sel_obj)
                                continue
                            history_of(self.app).record_matrix(label, [(sel_obj, matrix, before)])
                            # the exported text (source_file) must follow the geometry; a CNCJob has it already
                            if str(getattr(sel_obj, 'kind', '')).lower() != 'cncjob':
                                sel_obj.regenerate_source()
                            sel_obj.plot()
                            self.app.app_obj.object_changed.emit(sel_obj)
                    if failed:
                        self._report_not_changed(failed)
                    else:
                        self.inform.emit('[success] %s' % _("Rotation done."))
                except Exception as e:
                    self.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Rotation movement was not executed."), str(e)))
                    return

    def on_skewx(self):
        """
        Executed when the menu entry in Options -> Skew on X axis is clicked.

        :return:
        """
        self.defaults.report_usage("on_skewx()")
        if refuse_transform(self.app):
            return

        obj_list = self.app.collection.get_selected()
        xminlist = []
        yminlist = []

        if not obj_list:
            self.inform.emit('[WARNING_NOTCL] %s' % _("No object is selected."))
        else:
            from appGUI.GUIElements import FCInputDoubleSpinner
            skewxbox = FCInputDoubleSpinner(title=_("Transform"), text=_("Enter the Angle value:"),
                                            min=-360, max=360, decimals=4,
                                            init_val=float(app_option(self, 'tools_transform_skew_x', 0.0)),
                                            parent=self.ui)
            skewxbox.setWindowIcon(QtGui.QIcon(self.app.resource_location + '/skewX.png'))
            num, ok = skewxbox.get_value()
            if ok:
                # first get a bounding box to fit all
                for obj in obj_list:
                    xmin, ymin, xmax, ymax = obj.bounds()
                    xminlist.append(xmin)
                    yminlist.append(ymin)

                # get the minimum x,y for all objects selected
                xminimal = min(xminlist)
                yminimal = min(yminlist)

                label = _("Skew on X axis")
                matrix = affine_skew_matrix(num, 0, (xminimal, yminimal))
                failed = []
                with history_of(self.app).group(label):
                    for obj in obj_list:
                        with history_guard(history_of(self.app), label, obj) as before:
                            done = change_object(obj, lambda item: item.skew(num, 0, point=(xminimal, yminimal)))
                        if not done:
                            failed.append(obj)
                            continue
                        history_of(self.app).record_matrix(label, [(obj, matrix, before)])
                        # the exported text (source_file) must follow the geometry; a CNCJob has it already
                        if str(getattr(obj, 'kind', '')).lower() != 'cncjob':
                            obj.regenerate_source()

                        # make sure to update the Offset field in Properties Tab
                        try:
                            obj.set_offset_values()
                        except AttributeError:
                            pass

                        obj.plot()
                        self.app.app_obj.object_changed.emit(obj)
                if failed:
                    self._report_not_changed(failed)
                else:
                    self.inform.emit('[success] %s' % _("Skew on X axis done."))

    def on_skewy(self):
        """
        Executed when the menu entry in Options -> Skew on Y axis is clicked.

        :return:
        """
        self.defaults.report_usage("on_skewy()")
        if refuse_transform(self.app):
            return

        obj_list = self.app.collection.get_selected()
        xminlist = []
        yminlist = []

        if not obj_list:
            self.inform.emit('[WARNING_NOTCL] %s' % _("No object is selected."))
        else:
            from appGUI.GUIElements import FCInputDoubleSpinner
            skewybox = FCInputDoubleSpinner(title=_("Transform"), text=_("Enter the Angle value:"),
                                            min=-360, max=360, decimals=4,
                                            init_val=float(app_option(self, 'tools_transform_skew_y', 0.0)),
                                            parent=self.ui)
            skewybox.setWindowIcon(QtGui.QIcon(self.app.resource_location + '/skewY.png'))
            num, ok = skewybox.get_value()
            if ok:
                # first get a bounding box to fit all
                for obj in obj_list:
                    xmin, ymin, xmax, ymax = obj.bounds()
                    xminlist.append(xmin)
                    yminlist.append(ymin)

                # get the minimum x,y for all objects selected
                xminimal = min(xminlist)
                yminimal = min(yminlist)

                label = _("Skew on Y axis")
                matrix = affine_skew_matrix(0, num, (xminimal, yminimal))
                failed = []
                with history_of(self.app).group(label):
                    for obj in obj_list:
                        with history_guard(history_of(self.app), label, obj) as before:
                            done = change_object(obj, lambda item: item.skew(0, num, point=(xminimal, yminimal)))
                        if not done:
                            failed.append(obj)
                            continue
                        history_of(self.app).record_matrix(label, [(obj, matrix, before)])
                        # the exported text (source_file) must follow the geometry; a CNCJob has it already
                        if str(getattr(obj, 'kind', '')).lower() != 'cncjob':
                            obj.regenerate_source()

                        # make sure to update the Offset field in Properties Tab
                        try:
                            obj.set_offset_values()
                        except AttributeError:
                            pass

                        obj.plot()
                        self.app.app_obj.object_changed.emit(obj)
                if failed:
                    self._report_not_changed(failed)
                else:
                    self.inform.emit('[success] %s' % _("Skew on Y axis done."))

    def on_set_origin(self):
        """
        Set the origin to the left mouse click position

        :return: None
        """
        self.defaults.report_usage("on_set_origin()")
        if refuse_transform(self.app):
            return

        self.inform.emit(_('Click to set the origin ...'))
        self.app.inhibit_context_menu = True

        def plotcanvas_fit_view(_):
            self.app.plotcanvas.fit_view()

        self.app.connect_custom_signal(plotcanvas_fit_view, object)

        def origin_replot(_list=None):
            # 1 replot for 1 Set Origin; the click handler is not touched here: it belongs to the click, and a new
            # Set Origin started before this replot ends has its own handler
            try:
                self.app.replot_signal[list].disconnect(origin_replot)
            except TypeError:
                pass

            def worker_task():
                with self.app.proc_container.new('%s...' % _("Plotting")):
                    for obj in self.app.collection.get_list():
                        obj.plot()
                    self.app.custom_signal.emit(None)

            self.app.worker_task.emit({'fcn': worker_task, 'params': []})

        self.app.plotcanvas.graph_event_connect('mouse_release', self.on_set_zero_click)

        # first disconnect it as it may have been used by something else
        try:
            self.app.replot_signal.disconnect()
        except TypeError:
            pass
        self.app.replot_signal[list].connect(origin_replot)

    def origin_snap_point(self, x, y):
        """
        The corner or the center of an object bounding box nearest to (x, y), if it is closer than
        ORIGIN_SNAP_PX screen pixels; else None.
        """
        try:
            tolerance = float(self.app.plotcanvas.pixel_size()) * ORIGIN_SNAP_PX
        except (TypeError, ValueError):
            return None
        if not np.isfinite(tolerance) or tolerance <= 0:
            return None

        best, best_dist = None, tolerance
        for obj in self.app.collection.get_list():
            try:
                xmin, ymin, xmax, ymax = obj.bounds()
            except (TypeError, ValueError, AttributeError):
                continue
            if not np.all(np.isfinite((xmin, ymin, xmax, ymax))):
                continue
            for px, py in ((xmin, ymin), (xmin, ymax), (xmax, ymin), (xmax, ymax),
                           ((xmin + xmax) / 2.0, (ymin + ymax) / 2.0)):
                dist = float(np.hypot(px - x, py - y))
                if dist <= best_dist:
                    best, best_dist = (px, py), dist
        return best

    def on_set_zero_click(self, event, location=None, noplot=False, use_thread=True):
        """
        :param event:
        :param location:
        :param noplot:
        :param use_thread:
        :return:
        """
        noplot_sig = noplot
        right_button = 2

        def start():
            app_obj = self.app
            app_obj.transform_tool._transform_busy = True
            if use_thread is True:
                app_obj.worker_task.emit({'fcn': worker_task, 'params': [app_obj]})
            else:
                worker_task(app_obj)

        def worker_task(app_obj):
            try:
                set_origin(app_obj)
            finally:
                app_obj.transform_tool._transform_busy = False

        def set_origin(app_obj):
            with app_obj.proc_container.new(_("Setting Origin...")):
                obj_list = app_obj.collection.get_list()

                label = _("Set Origin")
                failed = []
                with history_of(app_obj).group(label):
                    for obj in obj_list:
                        with history_guard(history_of(app_obj), label, obj) as before:
                            done = change_object(obj, lambda item: item.offset((x, y)))
                        if not done:
                            failed.append(obj)
                            continue
                        history_of(app_obj).record_matrix(label, [(obj, affine_translate_matrix(x, y), before)])
                        app_obj.app_obj.object_changed.emit(obj)

                        # Update the object bounding box options
                        a, b, c, d = obj.bounds()
                        obj.obj_options['xmin'] = a
                        obj.obj_options['ymin'] = b
                        obj.obj_options['xmax'] = c
                        obj.obj_options['ymax'] = d

                        # make sure to update the Offset field in Properties Tab
                        try:
                            obj.set_offset_values()
                        except AttributeError:
                            pass

                if failed:
                    self._report_not_changed(failed)
                else:
                    app_obj.inform.emit('[success] %s...' % _('Origin set'))

                # update the source_file container with the new offset code; a CNCJob has it already
                for obj in obj_list:
                    if str(getattr(obj, 'kind', '')).lower() != 'cncjob':
                        obj.regenerate_source()

                if noplot_sig is False:
                    app_obj.replot_signal.emit([])

        if location is not None:
            if len(location) != 2:
                self.inform.emit('[ERROR_NOTCL] %s...' % _("Origin coordinates specified but incomplete."))
                return 'fail'

            x, y = location

            if refuse_transform(self.app):
                return 'fail'
            start()

            self.app.should_we_save = True
            return

        if event is not None and event.button == 1:
            event_pos = event.pos

            pos_canvas = self.app.plotcanvas.translate_coords(event_pos)

            # a corner or the center of an object box near the click wins over the grid: the user aims at the board
            pos = self.origin_snap_point(pos_canvas[0], pos_canvas[1])
            if pos is None:
                if self.app.grid_status():
                    pos = self.app.geo_editor.snap(pos_canvas[0], pos_canvas[1])
                else:
                    pos = pos_canvas

            x = 0 - pos[0]
            y = 0 - pos[1]

            # 1 click sets the origin 1 time: disconnect now, not when the replot ends seconds later (a second click
            # would move all the objects again, possibly at the same time in another worker)
            self.app.plotcanvas.graph_event_disconnect('mouse_release', self.on_set_zero_click)
            self.app.inhibit_context_menu = False

            if refuse_transform(self.app):
                return
            start()

            self.app.should_we_save = True
        elif event is not None and event.button == right_button:
            if self.ui.popMenu.mouse_is_panning is False:
                self.app.plotcanvas.graph_event_disconnect('mouse_release', self.on_set_zero_click)
                self.app.inhibit_context_menu = False

                self.inform.emit('[WARNING_NOTCL] %s' % _("Cancelled."))

    def on_move2origin(self, use_thread=True):
        """
        Move selected objects to origin.
        :param use_thread: Control if to use threaded operation. Boolean.
        :return:
        """
        if refuse_transform(self.app):
            return

        # The tree selection belongs to the GUI thread, not the eventual worker.
        obj_list = tuple(self.app.collection.get_selected())
        if not obj_list:
            self.inform.emit('[ERROR_NOTCL] %s' % _("Failed. No object(s) selected..."))
            return
        result = {'updates': [], 'error': None, 'refreshed': False, 'threaded': use_thread is True}

        def worker_task():
            try:
                with self.app.proc_container.new(_("Moving to Origin...")):
                    bounds = [obj.bounds() for obj in obj_list]
                    x = min(bound[0] for bound in bounds)
                    y = min(bound[1] for bound in bounds)
                    label = _("Move to Origin")
                    not_moved = []
                    with history_of(self.app).group(label):
                        for obj in obj_list:
                            with history_guard(history_of(self.app), label, obj) as before:
                                done = change_object(obj, lambda item: item.offset((-x, -y)))
                            if not done:
                                if str(getattr(obj, 'kind', '')).lower() != 'cncjob':
                                    raise ValueError('Object movement failed')
                                not_moved.append(str(obj.obj_options.get('name', '')))
                                continue
                            history_of(self.app).record_matrix(
                                label, [(obj, affine_translate_matrix(-x, -y), before)])
                            result['updates'].append((obj, obj.bounds()))
                    for obj in obj_list:
                        obj.plot()
                    for obj in obj_list:
                        if str(getattr(obj, 'kind', '')).lower() != 'cncjob':
                            obj.regenerate_source()
                    if not_moved:
                        result['error'] = '%s: %s' % (_("Action was not executed"), ', '.join(not_moved))
            except Exception as error:
                self.log.exception('Move2Origin failed')
                result['error'] = str(error)
            finally:
                self.app.transform_tool._transform_busy = False
                self.move_origin_finished.emit(result)

        self.app.transform_tool._transform_busy = True
        if use_thread is True:
            self.app.worker_task.emit({'fcn': worker_task, 'params': []})
        else:
            worker_task()
        self.app.should_we_save = True

    def _on_move_origin_finished(self, result):
        try:
            self._finish_move_origin(result)
        except Exception as error:
            self.log.exception('Move2Origin GUI refresh failed')
            self.inform.emit('[ERROR_NOTCL] %s: %s' % (_("Failed."), str(error)))

    def _finish_move_origin(self, result):
        _finish_origin_move(self.app, result, self._on_move_origin_finished)

    def on_jump_to(self, custom_location=None, fit_center=True):
        """
        Jump to a location by setting the mouse cursor location.

        :param custom_location:     Jump to a specified point. (x, y) tuple.
        :param fit_center:          If to fit view. Boolean.
        :return:
        """
        from appGUI.GUIElements import DialogBoxRadio

        self.defaults.report_usage("on_jump_to()")

        if not custom_location:
            reference = tuple(self.app.mouse_pos)
            dia_box_location = None

            try:
                dia_box_location = safe_eval(self.app.clipboard.text())
            except Exception:
                pass

            if isinstance(dia_box_location, tuple):
                dia_box_location = str(dia_box_location)
            else:
                dia_box_location = None

            get_icon = getattr(self.app, 'get_icon', None)
            _ic = get_icon('jump_to', 32) if callable(get_icon) else None
            dia_box = DialogBoxRadio(title=_("Jump to ..."),
                                     label=_("Enter the coordinates in format X,Y:"),
                                     icon=_ic if isinstance(_ic, QtGui.QIcon) else QtGui.QIcon(self.app.resource_location + '/jump_to32.png'),
                                     initial_text=dia_box_location,
                                     reference=app_option(self, 'global_jump_ref', 'abs'),
                                     parent=self.ui)

            if dia_box.ok is True:
                try:
                    location = safe_eval(dia_box.location)

                    if not isinstance(location, tuple):
                        self.inform.emit(_("Wrong coordinates. Enter coordinates in format: X,Y"))
                        return

                    if dia_box.reference == 'rel':
                        rel_x = reference[0] + location[0]
                        rel_y = reference[1] + location[1]
                        location = (rel_x, rel_y)
                    self.options['global_jump_ref'] = dia_box.reference
                except Exception:
                    return
            else:
                return
        else:
            location = custom_location

        self.app.mouse_pos = [location[0], location[1]]
        self.app.jump_signal.emit(location)

        if fit_center:
            center = self.app.plotcanvas.view.camera.rect.center
            self.app.plotcanvas.view.camera.pan((location[0] - center[0], location[1] - center[1]))

        cursor = QtGui.QCursor()

        jump_loc = self.app.plotcanvas.align_jump((location[0], location[1]))
        j_pos = self.app.plotcanvas.native.mapToGlobal(
            QPoint(round(jump_loc[0]), round(jump_loc[1]))
        )
        cursor.setPos(j_pos.x(), j_pos.y())

        if self.app.grid_status():
            # Update cursor
            self.app.app_cursor.set_data(np.asarray([(location[0], location[1])]),
                                     symbol='++', edge_color=self.app.plotcanvas.cursor_color,
                                     edge_width=app_option(self, 'global_cursor_width', 2),
                                     size=app_option(self, 'global_cursor_size', 20))

        # Set the relative position label
        self.app.dx = location[0] - float(self.app.rel_point1[0])
        self.app.dy = location[1] - float(self.app.rel_point1[1])

        self.ui.update_location_labels(self.app.dx, self.app.dy, location[0], location[1])
        self.app.plotcanvas.on_update_text_hud(self.app.dx, self.app.dy, location[0], location[1])

        self.inform.emit('[success] %s' % _("Done."))
        return location

    def on_locate(self, obj, fit_center=True):
        """
        Jump to one of the corners (or center) of an object by setting the mouse cursor location

        :param obj:         The object on which to locate certain points
        :param fit_center:  If to fit view. Boolean.
        :return:            A point location. (x, y) tuple.
        """
        from appGUI.GUIElements import DialogBoxChoice

        self.defaults.report_usage("on_locate()")

        if obj is None:
            self.inform.emit('[WARNING_NOTCL] %s' % _("No object is selected."))
            return 'fail'

        choices = [
            {"label": _("T Left"), "value": "tl"},
            {"label": _("T Right"), "value": "tr"},
            {"label": _("B Left"), "value": "bl"},
            {"label": _("B Right"), "value": "br"},
            {"label": _("Center"), "value": "c"}
        ]
        get_icon = getattr(self.app, 'get_icon', None)
        _ic = get_icon('locate', 16) if callable(get_icon) else None
        dia_box = DialogBoxChoice(title=_("Locate ..."),
                                  icon=_ic if isinstance(_ic, QtGui.QIcon) else QtGui.QIcon(self.app.resource_location + '/locate16.png'),
                                  choices=choices,
                                  default_choice=app_option(self, 'global_locate_pt', 'bl'),
                                  parent=self.ui)

        if dia_box.ok is True:
            try:
                location_point = dia_box.location_point
                self.options['global_locate_pt'] = dia_box.location_point
            except Exception:
                return
        else:
            return

        loc_b = obj.bounds()
        if location_point == 'bl':
            location = (loc_b[0], loc_b[1])
        elif location_point == 'tl':
            location = (loc_b[0], loc_b[3])
        elif location_point == 'br':
            location = (loc_b[2], loc_b[1])
        elif location_point == 'tr':
            location = (loc_b[2], loc_b[3])
        else:
            # center
            cx = loc_b[0] + abs((loc_b[2] - loc_b[0]) / 2)
            cy = loc_b[1] + abs((loc_b[3] - loc_b[1]) / 2)
            location = (cx, cy)

        self.app.mouse_pos = [location[0], location[1]]
        self.app.locate_signal.emit(location, location_point)

        if fit_center:
            self.app.plotcanvas.fit_center(loc=location)

        cursor = QtGui.QCursor()

        jump_loc = self.app.plotcanvas.align_jump((location[0], location[1]))
        j_pos = self.app.plotcanvas.native.mapToGlobal(
            QPoint(round(jump_loc[0]), round(jump_loc[1]))
        )
        cursor.setPos(j_pos.x(), j_pos.y())

        if self.app.grid_status():
            # Update cursor
            self.app.app_cursor.set_data(np.asarray([(location[0], location[1])]),
                                     symbol='++', edge_color=self.app.plotcanvas.cursor_color,
                                     edge_width=app_option(self, 'global_cursor_width', 2),
                                     size=app_option(self, 'global_cursor_size', 20))

        # Set the relative position label
        self.app.dx = location[0] - float(self.app.rel_point1[0])
        self.app.dy = location[1] - float(self.app.rel_point1[1])

        self.ui.update_location_labels(self.app.dx, self.app.dy, location[0], location[1])
        self.app.plotcanvas.on_update_text_hud(self.app.dx, self.app.dy, location[0], location[1])

        self.inform.emit('[success] %s' % _("Done."))
        return location

    def on_numeric_move(self, val=None):
        """
        Move to a specific location (absolute or relative against current position)

        :param val: custom offset value, (x, y)
        :type val:  tuple
        :return:    None
        :rtype:     None
        """
        from appGUI.GUIElements import DialogBoxRadio
        from shapely.geometry import MultiPolygon, MultiLineString

        # move only the objects selected and plotted and visible
        obj_list = [
            obj for obj in self.app.collection.get_selected() if obj.obj_options['plot'] and obj.visible is True
        ]

        if not obj_list:
            self.inform.emit('[ERROR_NOTCL] %s %s' % (_("Failed."), _("Nothing selected.")))
            return

        def bounds_rec(obj_or_geo):
            try:
                minx = float('inf')
                miny = float('inf')
                maxx = float('-inf')
                maxy = float('-inf')

                work_geo = obj_or_geo.geoms if isinstance(obj_or_geo, (MultiPolygon, MultiLineString)) else obj_or_geo
                for k in work_geo:
                    minx_, miny_, maxx_, maxy_ = bounds_rec(k)
                    minx = min(minx, minx_)
                    miny = min(miny, miny_)
                    maxx = max(maxx, maxx_)
                    maxy = max(maxy, maxy_)
                return minx, miny, maxx, maxy
            except TypeError:
                # it's an App object, return its bounds
                if obj_or_geo:
                    return obj_or_geo.bounds()
                return 0, 0, 0, 0

        bounds = bounds_rec(obj_list)

        if not val:
            dia_box_location = (0.0, 0.0)

            dia_box = DialogBoxRadio(title=_("Move to ..."),
                                     label=_("Enter the coordinates in format X,Y:"),
                                     icon=QtGui.QIcon(self.app.resource_location + '/move32_bis.png'),
                                     initial_text=dia_box_location,
                                     reference=app_option(self, 'global_move_ref', 'abs'),
                                     parent=self.ui)

            if dia_box.ok is True:
                try:
                    location = [float(x) if x != '' else 0.0 for x in dia_box.location.split(',')]
                    if not isinstance(location, (tuple, list)):
                        self.inform.emit(_("Wrong coordinates. Enter coordinates in format: X,Y"))
                        return

                    if dia_box.reference == 'abs':
                        abs_x = location[0] - bounds[0]
                        abs_y = location[1] - bounds[1]
                        location = (abs_x, abs_y)
                    self.options['global_jump_ref'] = dia_box.reference
                except Exception:
                    return
            else:
                return
        else:
            location = val

        self.app.move_tool.move_handler(offset=location, objects=obj_list)

    def on_copy_command(self):
        """
        Will copy a selection of objects, creating new objects.
        :return:
        """
        self.defaults.report_usage("on_copy_command()")

        for obj in self.app.collection.get_selected():
            stale_source = source_waiting(self.app, obj)
            new_obj = None
            obj_name = obj.obj_options["name"]

            def initialize(obj_init, app_obj):
                try:
                    obj_init.copy_from(obj)
                    obj_init.reuse_plot_of(obj)
                except Exception as cerr:
                    app_obj.log.error("App.on_copy_command() --> %s" % str(cerr))
                    return "fail"

            def initialize_excellon(obj_init, app_obj):
                obj_init.copy_from(obj)
                if not obj_init.tools:
                    app_obj.log.debug("on_copy_command() --> no excellon tools")
                    return 'fail'
                obj_init.reuse_plot_of(obj)

            def initialize_script(new_obj, app_obj):
                app_obj.log.debug("Script copied.")
                new_obj.copy_from(obj)

            def initialize_document(new_obj, app_obj):
                app_obj.log.debug("Document copied.")
                new_obj.copy_from(obj)

            try:
                if obj.kind == 'excellon':
                    new_obj = self.app.app_obj.new_object("excellon", str(obj_name) + "_copy", initialize_excellon)
                elif obj.kind == 'gerber':
                    new_obj = self.app.app_obj.new_object("gerber", str(obj_name) + "_copy", initialize)
                elif obj.kind == 'geometry':
                    new_obj = self.app.app_obj.new_object("geometry", str(obj_name) + "_copy", initialize)
                elif obj.kind == 'script':
                    self.app.app_obj.new_object("script", str(obj_name) + "_copy", initialize_script)
                elif obj.kind == 'document':
                    self.app.app_obj.new_object("document", str(obj_name) + "_copy", initialize_document)
                elif obj.kind == 'cncjob':
                    self.log.warning("on_copy_command() --> CNCJob objects cannot be copied.")
                    self.inform.emit('[WARNING_NOTCL] %s' % _("CNCJob objects cannot be copied."))
            except Exception as e:
                self.log.exception("Copy operation failed: %s for object: %s" % (str(e), str(obj_name)))
            self._schedule_copy_source(stale_source, new_obj)

    def _schedule_copy_source(self, stale_source, new_obj):
        """
        The source object waited for its source text (moved a moment ago): the copy has the old text, so it gets
        its own text in the background. The copy does not wait for the export in the GUI thread.

        :param stale_source:    True if the source text of the copied object was not made yet
        :param new_obj:         the result of new_object()
        :return:                None
        """
        if stale_source and new_obj is not None and not isinstance(new_obj, str):
            schedule_source(self.app, [new_obj])

    def on_copy_object2(self, custom_name):
        for obj in self.app.collection.get_selected():
            stale_source = source_waiting(self.app, obj)
            new_obj = None
            obj_name = obj.obj_options["name"]
            outname = str(obj_name) + custom_name

            def initialize_geometry(obj_init, app_obj):
                obj_init.copy_from(obj)
                obj_init.reuse_plot_of(obj)

            def initialize_gerber(obj_init, app_obj):
                obj_init.copy_from(obj)
                if not obj_init.tools:
                    app_obj.log.debug("on_copy_object2() --> no gerber apertures")
                    return 'fail'
                obj_init.reuse_plot_of(obj)

            def initialize_excellon(new_obj, app_obj):
                new_obj.copy_from(obj)
                if not new_obj.tools:
                    app_obj.log.debug("on_copy_object2() --> no excellon tools")
                    return 'fail'
                new_obj.regenerate_source(name=outname)
                new_obj.reuse_plot_of(obj)

            try:
                from appObjects.ObjectCollection import ExcellonObject, GerberObject, GeometryObject
                if isinstance(obj, ExcellonObject):
                    new_obj = self.app.app_obj.new_object("excellon", outname, initialize_excellon)
                elif isinstance(obj, GerberObject):
                    new_obj = self.app.app_obj.new_object("gerber", outname, initialize_gerber)
                elif isinstance(obj, GeometryObject):
                    new_obj = self.app.app_obj.new_object("geometry", outname, initialize_geometry)
            except Exception as er:
                return "Operation failed: %s" % str(er)
            self._schedule_copy_source(stale_source, new_obj)

    def sender_job_uses(self, objects):
        """
        :return: True if a G-code Sender job is running and one of the objects is the CNCJob that the job streams;
                 a delete or a rename of it is refused (the panel, Hold, Resume and Stop belong to this object)
        """
        sender = self.app.grbl_sender_tool
        if sender is None or self.app.headless or sender.job_active() is not True:
            return False
        name = sender.job_target_name
        return name is not None and any(
            ob.kind == 'cncjob' and ob.obj_options['name'] == name for ob in objects)

    def on_rename_object(self, text):
        """
        Will rename an object.

        :param text:    New name for the object.
        :return:
        """
        self.defaults.report_usage("on_rename_object()")

        named_obj = self.app.collection.get_active()
        if named_obj is not None and self.sender_job_uses([named_obj]):
            self.inform.emit('[WARNING_NOTCL] %s' % _("A job of this object is running. "
                                                      "Wait until it ends, or stop it first."))
            return
        if named_obj is not None:
            try:
                old_name = named_obj.obj_options['name']
                # the name of another object gets a number: the history gets the name that the object has now
                new_name = self.app.collection.rename_object(named_obj, text)
                history_of(self.app).record_rename(named_obj, old_name, new_name)
            except Exception as e:
                self.log.error("App.on_rename_object() --> Could not rename: %s" % str(e))

    def on_delete_keypress(self):
        current_widget = self.ui.notebook.currentWidget()
        if current_widget is None:
            return
        notebook_widget_name = current_widget.objectName()

        # work only if the notebook tab on focus is the properties_tab and only if the object is Geometry
        if notebook_widget_name == 'properties_tab':
            active = self.app.collection.get_active()
            if active is not None and active.kind == 'geometry':
                delete_handler = getattr(active, 'on_tool_delete', None)
                if callable(delete_handler):
                    delete_handler()

        # work only if the notebook tab on focus is the Tools_Tab
        elif notebook_widget_name == 'plugin_tab':
            tool_widget = self.ui.plugin_scroll_area.widget().objectName()

            # and only if the tool is NCC Plugin
            if self.app.ncclear_tool is not None and tool_widget == self.app.ncclear_tool.pluginName:
                self.app.ncclear_tool.on_tool_delete()

            # and only if the tool is Paint Plugin
            elif self.app.paint_tool is not None and tool_widget == self.app.paint_tool.pluginName:
                self.app.paint_tool.on_tool_delete()

            # and only if the tool is Solder Paste Dispensing Plugin
            elif self.app.paste_tool is not None and tool_widget == self.app.paste_tool.pluginName:
                self.app.paste_tool.on_tool_delete()

            # and only if the tool is Isolation Plugin
            elif self.app.isolation_tool is not None and tool_widget == self.app.isolation_tool.pluginName:
                self.app.isolation_tool.on_tool_delete()
        else:
            self.on_delete()

    def on_delete(self, force_deletion=False):
        """
        Delete the currently selected FlatCAMObjs.

        :param force_deletion:  used by Tcl command
        :return: None
        """
        if getattr(self.app, '_script_event_pump', False) is True:
            self.inform.emit('[WARNING_NOTCL] %s' % _("Stop the running script before deleting objects."))
            return 'fail'
        self.defaults.report_usage("on_delete()")

        response = None
        bt_ok = None

        if self.app.call_source == 'app':
            if app_option(self, 'global_delete_confirmation', True) is True and force_deletion is False:
                from appGUI.GUIElements import FCMessageBox
                msgbox = FCMessageBox(parent=self.ui)
                title = _("Delete objects")
                txt = _("Are you sure you want to permanently delete\n"
                        "the selected objects?")
                msgbox.setWindowTitle(title)
                get_icon = getattr(self.app, 'get_icon', None)
                _ic = get_icon('app', 128) if callable(get_icon) else None
                msgbox.setWindowIcon(_ic if isinstance(_ic, QtGui.QIcon) else QtGui.QIcon(self.app.resource_location + '/app128.png'))
                msgbox.setText('<b>%s</b>' % title)
                msgbox.setInformativeText(txt)
                get_icon = getattr(self.app, 'get_icon', None)
                _ds_icon = get_icon('deleteshape', 32) if callable(get_icon) else None
                _ds_icon = _ds_icon if isinstance(_ds_icon, QtGui.QIcon) else QtGui.QIcon(self.app.resource_location + '/deleteshape32.png')
                msgbox.setIconPixmap(_ds_icon.pixmap(32, 32))

                bt_ok = msgbox.addButton(_('Ok'), QtWidgets.QMessageBox.ButtonRole.AcceptRole)
                msgbox.addButton(_('Cancel'), QtWidgets.QMessageBox.ButtonRole.RejectRole)

                msgbox.setDefaultButton(bt_ok)
                msgbox.exec()
                response = msgbox.clickedButton()

            if app_option(self, 'global_delete_confirmation', True) is False or force_deletion is True:
                response = bt_ok

            if response == bt_ok:
                if self.app.collection.get_active():
                    self.log.debug("App.on_delete()")

                    selected = list(self.app.collection.get_selected())
                    if self.sender_job_uses(selected):
                        # no history step for a delete that is refused
                        self.delete_objects_now(selected)
                        return 'fail'
                    history_of(self.app).record_delete(
                        '%s: %s' % (_("Delete"), ", ".join(o.obj_options['name'] for o in selected)), selected)
                    self.delete_objects_now(selected)
                else:
                    self.inform.emit('[ERROR_NOTCL] %s %s' % (_("Failed."), _("No object is selected.")))
        else:
            self.inform.emit(_("Save the work in Editor and try again ..."))

    def delete_objects_now(self, objects):
        """
        Delete the objects without a confirmation and without a history step: the cleanup of the visuals of each
        object, then the removal from the collection. on_delete() and the Undo / Redo history use it.
        """
        if getattr(self.app, '_script_event_pump', False) is True:
            self.inform.emit('[WARNING_NOTCL] %s' % _("Stop the running script before deleting objects."))
            return 'fail'
        selected = list(objects)
        if self.sender_job_uses(selected):
            self.inform.emit('[WARNING_NOTCL] %s' % _("A job of this object is running. "
                                                      "Wait until it ends, or stop it first."))
            return 'fail'
        bulk = len(selected) > 1
        clear_tool_shapes = False
        for obj_active in selected:
            if obj_active.kind == 'gerber':
                obj_active.mark_shapes_storage.clear()
                obj_active.mark_shapes.clear(update=not bulk)
                obj_active.mark_shapes.enabled = False
                if self.app.tool_shapes is not None:
                    clear_tool_shapes = True

            elif obj_active.kind == 'cncjob':
                try:
                    obj_active.text_col.enabled = False
                    del obj_active.text_col
                    obj_active.annotation.clear(update=not bulk)
                    del obj_active.annotation
                except AttributeError as e:
                    self.log.debug(
                        "App.on_delete() --> CNCJob object: %s. %s" % (str(obj_active.obj_options['name']),
                                                           str(e))
                    )

        if clear_tool_shapes:
            self.app.tool_shapes.clear(update=True)

        if bulk:
            names = [ob.obj_options['name'] for ob in selected]
            self.app.collection.delete_objects(selected)
            if self.app.collection.get_active() is None:
                self.app.setup_default_properties_tab()
            for name in names:
                self.inform.emit('%s: %s' % (_("Object deleted"), name))
        else:
            for ob in selected:
                if self.app.collection.get_active() is ob:
                    self.delete_first_selected(ob)
                else:
                    # delete_first_selected() removes the active object; this one is not the active one.
                    # The name is read first: the delete removes the attributes of the object.
                    name = ob.obj_options['name']
                    self.app.collection.delete_objects([ob])
                    if self.app.collection.get_active() is None:
                        self.app.setup_default_properties_tab()
                    self.inform.emit('%s: %s' % (_("Object deleted"), name))

        # make sure that the selection shape is deleted, too
        self.app.delete_selection_shape()

        # if there are no longer objects delete also the exclusion areas shapes
        if not self.app.collection.get_list():
            self.app.exc_areas.clear_shapes()

    def delete_first_selected(self, del_obj=None):
        if getattr(self.app, '_script_event_pump', False) is True:
            self.inform.emit('[WARNING_NOTCL] %s' % _("Stop the running script before deleting objects."))
            return 'fail'
        # Keep this for later
        try:
            if del_obj is not None:
                sel_obj = del_obj
            else:
                sel_obj = self.app.collection.get_active()

            name = sel_obj.obj_options["name"]
        except AttributeError:
            self.log.debug("Nothing selected for deletion")
            return

        # Remove from dictionary
        self.app.collection.delete_active()

        # Clear form
        if self.app.collection.get_active() is None:
            self.app.setup_default_properties_tab()

        self.inform.emit('%s: %s' % (_("Object deleted"), name))

    def on_selectall(self):
        """
        Will draw a selection box shape around the selected objects.

        :return:
        """
        # delete the possible selection box around a possible selected object
        self.app.delete_selection_shape()
        for name in self.app.collection.get_names():
            self.app.collection.set_active(name)
            curr_sel_obj = self.app.collection.get_by_name(name)
            # create the selection box around the selected object
            if app_option(self, 'global_selection_shape', True) is True:
                try:
                    self.app.draw_selection_shape(curr_sel_obj)
                except Exception as gerr:
                    self.log.error(
                        "App.on_select_all(). Object %s can't be selected on canvas. Error: %s" % (name, str(gerr)))

    def on_deselect_all(self):
        self.app.collection.set_all_inactive()
        self.app.delete_selection_shape()

    def on_copy_name(self):
        self.defaults.report_usage("on_copy_name()")

        obj = self.app.collection.get_active()
        try:
            name = obj.obj_options["name"]
        except AttributeError:
            self.log.debug("on_copy_name() --> No object selected to copy it's name")
            self.inform.emit('[WARNING_NOTCL] %s' % _("No object is selected."))
            return

        self.app.clipboard.setText(name)
        self.inform.emit(_("Name copied to clipboard ..."))
