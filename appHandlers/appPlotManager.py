from PyQt6 import QtCore, QtGui, QtWidgets

from appObjects.ObjectCollection import CNCJobObject
from appObjects.ObjectDispatch import dispatch_attr
from appGUI.GUIElements import FCInputDialogSlider
from appCommon.Common import color_variant
from appHandlers.appHistory import history_of, PlotVisibilityStep
from copy import deepcopy
from threading import Lock
from weakref import WeakKeyDictionary
import builtins
import gettext

if '_' not in builtins.__dict__:
    _ = gettext.gettext


class AppPlotManager(QtCore.QObject):
    """Handler for plot visibility and rendering."""

    plot_finished = QtCore.pyqtSignal(object, object)

    def __init__(self, app):
        super().__init__()
        self.app = app
        self._visibility_locks = WeakKeyDictionary()
        self.plot_finished.connect(self.on_plot_finished)

        # Facades for App attributes used by handler methods
        self.log = app.log
        self.inform = app.inform
        self.options = app.options
        self.worker_task = app.worker_task
        self.plotcanvas = app.plotcanvas
        self.clear_pool = app.clear_pool
        self.app_obj = app.app_obj
        self.defaults = app.defaults
        self.proc_container = app.proc_container

    @property
    def collection(self):
        # the active project can change, so always read the live collection
        return self.app.collection

    def _get_gerber_color_list(self):
        color_list = self.options.get(
            "gerber_color_list",
            self.defaults.get("gerber_color_list")
        )
        if "gerber_color_list" not in self.options:
            color_list = deepcopy(color_list)
            self.options["gerber_color_list"] = color_list
        return color_list

    def on_plots_updated(self):
        """
        Callback used to report when the plots have changed.
        Adjust axes and zooms to fit.

        :return: None
        """
        self.plotcanvas.update()
        self.app.on_zoom_fit()
        self.collection.update_view()

    def on_toolbar_replot(self):
        """
        Callback for toolbar button. Re-plots all objects.

        :return: None
        """

        try:
            obj = self.collection.get_active()
            obj.read_form() if obj else self.app.on_zoom_fit()
        except Exception as e:
            self.log.debug("on_toolbar_replot() -> %s" % str(e))

        self.plot_all()

    def disable_other_plots(self):
        self.defaults.report_usage("disable_other_plots()")

        self.disable_plots(self.collection.get_non_selected())
        self.inform.emit('[success] %s' % _("All non selected plots disabled."))

    def enable_other_plots(self):
        self.defaults.report_usage("enable_other_plots()")

        self.enable_plots(self.collection.get_non_selected())
        self.inform.emit('[success] %s' % _("All non selected plots enabled."))

    def on_enable_sel_plots(self, silent=False):
        if silent is False:
            self.log.debug("App.on_enable_sel_plots()")
        object_list = self.collection.get_selected()
        self.enable_plots(objects=object_list, silent=silent)
        if silent is False:
            self.inform.emit('[success] %s' % _("Selected plots enabled..."))

    def on_disable_sel_plots(self):
        self.log.debug("App.on_disable_sel_plot()")

        # self.inform.emit(_("Disabling plots ..."))
        object_list = self.collection.get_selected()
        self.disable_plots(objects=object_list)
        self.inform.emit('[success] %s' % _("Selected plots disabled..."))

    def disable_all_plots(self):
        self.defaults.report_usage("disable_all_plots()")

        self.disable_plots(self.collection.get_list())
        self.inform.emit('[success] %s' % _("All plots disabled."))

    def enable_all_plots(self):
        self.defaults.report_usage("enable_all_plots()")

        self.enable_plots(self.collection.get_list())
        self.inform.emit('[success] %s' % _("All plots enabled."))

    def enable_plots(self, objects, silent=False):
        """
        Enable plots

        :param objects: list of Objects to be enabled
        :param silent: If True there are no messages from this method
        :return:
        """
        if silent is False:
            self.log.debug("Enabling plots ...")
        self.set_plot_visibility(objects, [])

    def disable_plots(self, objects):
        """
        Disables plots

        :param objects: list of Objects to be disabled
        :return:
        """

        self.log.debug("Disabling plots ...")
        self.set_plot_visibility([], objects)

    def _plot_checkbox(self, obj):
        """The plot checkbox of the object; its UI is made again when it is deleted or not built yet."""
        try:
            plot_cb = obj.ui.plot_cb
            plot_cb.isChecked()
        except RuntimeError:
            obj.set_ui(obj.ui_type(app=self.app))
            plot_cb = obj.ui.plot_cb
        except AttributeError:
            obj.build_ui()
            plot_cb = obj.ui.plot_cb
        return plot_cb

    def set_plot_visibility(self, enabled, disabled):
        """Apply the objects to show and hide in one batch, reusing their plotted shapes when possible."""
        requests = [(obj, True) for obj in enabled] + [(obj, False) for obj in disabled]
        if not requests:
            return

        history = history_of(self.app)
        changes = []
        if history.is_recording():
            for obj, visible in requests:
                if obj.obj_options['plot'] != visible and history.find(obj.history_uid) is obj:
                    changes.append((obj.history_uid, obj.obj_options['plot'], visible))

        active = self.collection.get_active()
        for obj, visible in requests:
            if self._visibility_locks.get(obj) is None:
                self._visibility_locks.setdefault(obj, Lock())
            if obj.obj_options['plot'] is not visible:
                plot_cb = self._plot_checkbox(obj)
                obj.obj_options.set_change_callback(lambda x: None)
                try:
                    # Unopened panels may not have a plot handler connected yet.
                    with QtCore.QSignalBlocker(plot_cb):
                        obj.obj_options['plot'] = visible
                        obj.set_form_item("plot")
                finally:
                    obj.obj_options.set_change_callback(obj.on_options_change)
                obj.sync_tool_plot_checkboxes(visible)
            else:
                # a click on the plot checkbox wrote the option already; objects without a built panel stay as they are
                try:
                    obj.ui.plot_cb.isChecked()
                except (AttributeError, RuntimeError):
                    continue
                obj.sync_tool_plot_checkboxes(visible)

        if disabled:
            try:
                self.app.delete_selection_shape()
            except Exception as e:
                self.log.error("App.set_plot_visibility() --> %s" % str(e))

        self.collection.update_view()

        def worker_task(items):
            with self.proc_container.new(_("Updating plots ...")):
                for plot_obj, visible in items:
                    # Only conflicting work on the same object waits; other objects can run in parallel.
                    with self._visibility_locks[plot_obj]:
                        if plot_obj.obj_options['plot'] is not visible:
                            continue
                        if isinstance(plot_obj, CNCJobObject):
                            try:
                                kind = plot_obj.ui.cncplot_method_combo.get_value()
                            except AttributeError:
                                kind = self.options.get("cncjob_plot_kind", self.defaults.get("cncjob_plot_kind"))
                            if not plot_obj.show_plotted_shapes(visible, kind=kind):
                                if visible:
                                    plot_obj.plot(visible=True, kind=kind)
                                else:
                                    # Hiding an incomplete plot does not need new toolpath buffers.
                                    plot_obj.clear(update=True)
                            if visible and active is plot_obj:
                                plot_obj.bring_to_top()
                        elif not plot_obj.show_plotted_shapes(visible):
                            plot_obj.plot(visible=visible)

        self.worker_task.emit({'fcn': worker_task, 'params': [requests]})

        if changes:
            states = {after for _uid, _before, after in changes}
            if states == {True}:
                label = _("Enable plots")
            elif states == {False}:
                label = _("Disable plots")
            else:
                label = _("Toggle plots")
            history.push(PlotVisibilityStep(label, changes))

    def toggle_plots(self, objects):
        """
        Toggle plots visibility

        :param objects:     list of Objects for which to be toggled the visibility
        :return:            None
        """

        # if no objects selected then do nothing
        if not self.collection.get_selected():
            return

        self.log.debug("Toggling plots ...")
        # self.inform.emit('%s...' % _("Working"))
        enable = [obj for obj in objects if obj.obj_options['plot'] is False]
        disable = [obj for obj in objects if obj.obj_options['plot'] is not False]
        self.set_plot_visibility(enable, disable)
        try:
            self.app.delete_selection_shape()
        except Exception:
            pass

    def clear_plots(self):
        """
        Clear the plots

        :return:            None
        """

        objects = self.collection.get_list()

        for obj in objects:
            obj.clear(obj == objects[-1])

        # Clear pool to free memory
        self.clear_pool()

    def gerber_redraw(self):
        # Keep the existing selection-redraw entry point for all plotted object types.
        if len(self.collection.get_selected()) != 1:
            return

        obj = self.collection.get_active()
        if not obj or not obj.obj_options['plot'] or obj.kind not in ('gerber', 'geometry', 'cncjob', 'excellon'):
            return

        def worker_task(plot_obj):
            # change only the draw order; a new plot of a big object takes a long time
            if not plot_obj.bring_to_top():
                if plot_obj.kind == 'cncjob':
                    try:
                        kind = plot_obj.ui.cncplot_method_combo.get_value()
                    except AttributeError:
                        kind = self.options.get("cncjob_plot_kind", self.defaults.get("cncjob_plot_kind"))
                    plot_obj.plot(visible=True, kind=kind)
                else:
                    plot_obj.plot(visible=True)
                plot_obj.bring_to_top()

        self.worker_task.emit({'fcn': worker_task, 'params': [obj]})

    def on_plot_finished(self, invocation, obj):
        invocation['remaining'] -= 1
        if invocation['remaining'] == 0 and invocation['fit']:
            self.app_obj.object_plotted.emit(obj)

    def plot_all(self, fit_view=True, muted=False, use_thread=True, reuse_shapes=False, *, check_result=False):
        """
        Re-generates all plots from all objects.

        :param fit_view:    if True will plot the objects and will adjust the zoom to fit all plotted objects into view
        :param muted:       if True don't print messages
        :param use_thread:  if True will use threading for plotting the objects
        :param reuse_shapes: if True restore valid full plots instead of preparing their shapes again
        :param check_result: return a success boolean for a synchronous redraw only
        :return:            None for existing callers; bool when checking a synchronous redraw
        """
        checked = check_result and use_thread is not True
        self.log.debug("Plot_all()")
        obj_collection = self.collection.get_list()
        if not obj_collection:
            return True if checked else None

        if muted is not True:
            self.inform[str, bool].emit('%s...' % _("Redrawing all objects"), False)

        plot_objects = [obj for obj in obj_collection if obj.obj_options['plot'] is not False]
        invocation = {'remaining': len(plot_objects), 'fit': fit_view is True}

        def worker_task(obj):
            try:
                with self.proc_container.new("Plotting"):
                    if obj.kind == 'cncjob':
                        kind = self.options.get("cncjob_plot_kind", self.defaults.get("cncjob_plot_kind"))
                        if reuse_shapes and obj.show_plotted_shapes(True, kind=kind):
                            return
                        try:
                            dia = obj.ui.tooldia_entry.get_value()
                        except AttributeError:
                            dia = self.options.get("cncjob_tooldia", self.defaults.get("cncjob_tooldia"))
                        result = obj.plot(kind=kind, dia=dia)
                    else:
                        if reuse_shapes and obj.show_plotted_shapes(True):
                            return
                        result = obj.plot()
                    if checked:
                        return result
            finally:
                self.plot_finished.emit(invocation, obj)

        succeeded = True
        for plot_obj in plot_objects:
            if use_thread is True:
                # Send to worker
                self.worker_task.emit({'fcn': worker_task, 'params': [plot_obj]})
            else:
                if worker_task(plot_obj) is False:
                    succeeded = False
        if checked:
            return succeeded

    def on_set_color_action_triggered(self):
        """
        This slot gets called by clicking on the menu entry in the Set Color submenu of the context menu in Project Tab

        :return:
        """

        new_color = self.options.get('gerber_plot_fill', self.defaults.get('gerber_plot_fill'))
        new_line_color = self.options.get('gerber_plot_line', self.defaults.get('gerber_plot_line'))

        clicked_action = self.sender()

        assert isinstance(clicked_action, QtGui.QAction), "Expected a QAction, got %s" % type(clicked_action)
        act_name = clicked_action.text()
        sel_obj_list = self.collection.get_selected()

        if not sel_obj_list:
            return

        # a default value, I just chose this one
        alpha_level = 'BF'
        for sel_obj in sel_obj_list:
            if hasattr(sel_obj, "alpha_level"):
                alpha_level = sel_obj.alpha_level
            else:
                alpha_option = dispatch_attr(sel_obj, 'alpha_fill_option')
                fixed_alpha = dispatch_attr(sel_obj, 'default_alpha_level')
                if alpha_option:
                    alpha_level = str(hex(int(self.options.get(alpha_option, self.defaults.get(alpha_option))[7:9], 16))[2:])
                elif fixed_alpha is not None:
                    alpha_level = fixed_alpha
                else:
                    self.log.debug(
                        "App.on_set_color_action_triggered() --> Default transparency level "
                        "for this object type not supported yet")
                    continue
                sel_obj.alpha_level = alpha_level

        if act_name == _('Red'):
            new_color = '#FF0000' + alpha_level
        if act_name == _('Blue'):
            new_color = '#0000FF' + alpha_level

        if act_name == _('Yellow'):
            new_color = '#FFDF00' + alpha_level
        if act_name == _('Green'):
            new_color = '#00FF00' + alpha_level
        if act_name == _('Purple'):
            new_color = '#FF00FF' + alpha_level
        if act_name == _('Brown'):
            new_color = '#A52A2A' + alpha_level
        if act_name == _('Indigo'):
            new_color = '#4B0082' + alpha_level
        if act_name == _('White'):
            new_color = '#FFFFFF' + alpha_level
        if act_name == _('Black'):
            new_color = '#000000' + alpha_level

        # selection of a custom color will open a QColor dialog
        if act_name == _('Custom'):
            new_color = QtGui.QColor(self.options.get('gerber_plot_fill', self.defaults.get('gerber_plot_fill'))[:7])
            c_dialog = QtWidgets.QColorDialog()
            plot_fill_color = c_dialog.getColor(initial=new_color)

            if plot_fill_color.isValid() is False:
                return

            new_color = str(plot_fill_color.name()) + alpha_level

        # when it is desired the return to the default color set in Preferences
        if act_name == _("Default"):
            for sel_obj in sel_obj_list:
                fill_option = dispatch_attr(sel_obj, 'plot_default_fill_option')
                line_option = dispatch_attr(sel_obj, 'plot_default_line_option')
                if fill_option and line_option:
                    new_color = self.options.get(fill_option, self.defaults.get(fill_option))
                    new_line_color = self.options.get(line_option, self.defaults.get(line_option))
                else:
                    self.log.debug(
                        "App.on_set_color_action_triggered() --> Default color for this object type not supported yet")
                    continue

                sel_obj.fill_color = new_color
                sel_obj.outline_color = new_line_color
                sel_obj.shapes.redraw(
                    update_colors=(new_color, new_line_color)
                )
                self.collection.update_view(sel_obj)

            self.set_obj_color_in_preferences_dict(sel_obj_list, new_color, new_line_color)
            return

        # set of a custom transparency level
        if act_name == _("Opacity"):
            # alpha_level, ok_button = QtWidgets.QInputDialog.getInt(self.ui, _("Set alpha level ..."),
            #                                                        '%s:' % _("Value"),
            #                                                        min=0, max=255, step=1, value=191)

            alpha_dialog = FCInputDialogSlider(
                self.app.ui, _("Set alpha level ..."), '%s:' % _("Value"), min=0, max=255, step=1, init_val=191)
            alpha_level, ok_button = alpha_dialog.get_results()

            if ok_button:
                group = self.collection.group_items["gerber"]
                group_index = self.collection.index(group.row(), 0, QtCore.QModelIndex())

                alpha_str = format(alpha_level, '02x') if alpha_level != 0 else '00'

                for sel_obj in sel_obj_list:
                    new_color = sel_obj.fill_color[:-2] + alpha_str
                    new_line_color = sel_obj.outline_color
                    sel_obj.alpha_level = alpha_str
                    sel_obj.fill_color = new_color
                    sel_obj.shapes.redraw(update_colors=(new_color, new_line_color))
                    self.collection.update_view(sel_obj)

                    if sel_obj.kind == 'gerber':
                        item = sel_obj.item
                        item_index = self.collection.index(item.row(), 0, group_index)
                        idx = item_index.row()
                        new_c = (new_line_color, new_color, '%s_%d' % (_("Layer"), int(idx + 1)))
                        try:
                            self._get_gerber_color_list()[idx] = new_c
                        except Exception as err_msg:
                            self.inform.emit('[ERROR_NOTCL] %s' % _("Failed."))
                            self.log.error(str(err_msg))
            return

        new_line_color = color_variant(new_color[:7], 0.7)
        if act_name == _("White"):
            new_line_color = color_variant("#dedede", 0.7)

        self.apply_plot_color(sel_obj_list, new_color, new_line_color)

    def set_color_from_swatch(self, obj, new_color):
        """
        Called by the color swatch of a row in the Project Tab. If the object is part of the selection, the color
        goes to all the selected objects, else only to this object.

        :param obj:         the object of the clicked row
        :param new_color:   the fill color, as '#RRGGBBAA'; the alpha of the color becomes the alpha level
        :return:
        """
        selected = self.collection.get_selected()
        obj_list = selected if obj in selected else [obj]

        new_line_color = color_variant(new_color[:7], 0.7)
        if new_color[:7].upper() == '#FFFFFF':
            new_line_color = color_variant("#dedede", 0.7)

        for sel_obj in obj_list:
            sel_obj.alpha_level = new_color[7:9]
        self.apply_plot_color(obj_list, new_color, new_line_color)

    def apply_plot_color(self, obj_list, new_color, new_line_color):
        for sel_obj in obj_list:
            if dispatch_attr(sel_obj, 'has_plot_colors'):
                sel_obj.fill_color = new_color
                sel_obj.outline_color = new_line_color

                sel_obj.shapes.redraw(
                    update_colors=(new_color, new_line_color)
                )
                # the color swatch of the row in the Project Tab
                self.collection.update_view(sel_obj)

        self.set_obj_color_in_preferences_dict(obj_list, new_color, new_line_color)

    def set_obj_color_in_preferences_dict(self, list_of_obj, fill_color, outline_color):
        """
        Will save the set colors into a list that will be used next time when Gerber objects are loaded.
        First loaded Gerber will have the first color in the list, second loaded Gerber object will have set the second
        color in the list and so on.

        :param list_of_obj:         a list of App objects that are currently loaded and selected
        :type list_of_obj:          list
        :param fill_color:          the fill color that will be set for the selected objects
        :type fill_color:           str
        :param outline_color:       the outline color that will be set for the selected objects
        :type outline_color:        str
        :return:
        :rtype:
        """

        # make sure to set the color in the Gerber colors storage self.options["gerber_color_list"]
        group_gerber = self.collection.group_items["gerber"]
        group_gerber_index = self.collection.index(group_gerber.row(), 0, QtCore.QModelIndex())
        all_gerber_list = [x for x in self.collection.get_list() if x.kind == 'gerber']

        for sel_obj in list_of_obj:
            if sel_obj.kind == 'gerber':
                item = sel_obj.item
                item_index = self.collection.index(item.row(), 0, group_gerber_index)
                idx = item_index.row()
                new_c = (outline_color, fill_color, '%s_%d' % (_("Layer"), int(idx + 1)))
                gerber_color_list = self._get_gerber_color_list()
                try:
                    gerber_color_list[idx] = new_c
                except IndexError:
                    for x in range(len(gerber_color_list), len(all_gerber_list)):
                        gerber_color_list.append(
                            (
                                self.options.get('gerber_plot_fill', self.defaults.get('gerber_plot_fill')),  # content color
                                self.options.get('gerber_plot_line', self.defaults.get('gerber_plot_line')),  # outline color
                                '%s_%d' % (_("Layer"), int(idx + 1)))  # layer name
                        )
                    gerber_color_list[idx] = new_c
            elif sel_obj.kind == 'excellon':
                new_c = (outline_color, fill_color)
                self.options["excellon_color"] = new_c
