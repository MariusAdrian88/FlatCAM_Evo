import builtins
import gettext
from copy import deepcopy
from math import isfinite

from PyQt6 import QtWidgets
from PyQt6.QtCore import QObject, QSignalBlocker

from appCommon.Common import ExclusionAreas
from appCommon.machine_profile.facts import active_profile_of
from appCommon.units_registry import convert_options, normalize_units, unit_factor
from appHandlers.appHistory import HistoryManager, history_of
from appTool import AppTool
from defaults import is_project_key


_SNAP_ENTRIES = (('grid_gap_x_entry', 'global_gridx'), ('grid_gap_y_entry', 'global_gridy'),
                 ('snap_max_dist_entry', 'global_snap_max'))
_BOUNDS_KEYS = ('xmin', 'ymin', 'xmax', 'ymax')
# The points that the app keeps for the relative position display and the mouse.
_POINT_ATTRS = ('rel_point1', 'rel_point2', 'pos_jump', '_mouse_click_pos', '_mouse_pos')

# The exact converters also write stores that are not in the serialized project.
_COMMON_STORES = ('units', 'file_units_factor', '_drawing_tolerance', '_drawing_tolerance_units',
                  'obj_options', 'tools', 'exclusion_zones')
_OBJECT_STORES = {
    'geometry': ('_photocarve_unit_change', '_solid_geometry_cache', 'default_data'),
    'gerber': ('solid_geometry', 'follow_geometry', 'export_as_regions', 'aperture_macros'),
    'excellon': ('solid_geometry', 'default_data'),
    'cncjob': ('solid_geometry', 'gcode', 'gcode_parsed', 'xy_toolchange', 'xy_end',
               'z_cut', 'z_move', 'feedrate', 'z_feedrate', 'feedrate_rapid', 'tooldia', 'z_toolchange',
               'z_end', 'z_depthpercut', 'gc_start', 'source_file', 'edited_source_file', 'prepend_snippet',
               'append_snippet', 'coords_decimals', 'fr_decimals', 'units_decimals', 'gc_header', 'units_text'),
}


def show_units(label, units: str) -> None:
    """Show the units of the project in the status bar label: text and tooltip."""
    _ = getattr(builtins, '_', gettext.gettext)
    if units == 'IN':
        label.setText('[in]')
        label.setToolTip(_("The application dimensional units is inch."))
    else:
        label.setText('[mm]')
        label.setToolTip(_("The application dimensional units is millimeter."))


def snap_entry_text(value, units):
    if units == 'IN':
        try:
            return format(float(value), '.15g')
        except (TypeError, ValueError):
            pass
    return str(value)


def refresh_unit_views(app) -> None:
    """After a units change, show the project's lengths without writing widget values back."""
    if app.headless is True:
        return
    ui = getattr(app, 'ui', None)
    if ui is None:
        return
    for name, key in _SNAP_ENTRIES:
        entry = getattr(ui, name, None)
        if isinstance(entry, QObject):
            with QSignalBlocker(entry):
                # Gerber snapping reads the grid spacing from this text.
                entry.setText(snap_entry_text(app.options[key], app.options['units']))
    preferences = getattr(app, 'preferencesUiManager', None)
    if preferences is not None:
        pending = preferences.has_pending_edits()
        # the fields that the active machine profile locks show its values in the units of the app
        if active_profile_of(app) is not None:
            from appGUI.machine_profile_ui import apply_machine_profile_locks
            shown = dict(preferences.locked_values)
            apply_machine_profile_locks(app)
            if pending:
                # the Preferences form stays in the old units as a whole
                for key, value in shown.items():
                    if key in preferences.defaults_form_fields:
                        preferences.defaults_form_fields[key].set_value(value)
        if pending:
            _ = getattr(builtins, '_', gettext.gettext)
            app.inform.emit(_("Preferences show values in %s") % preferences._shown_units)
        else:
            preferences.defaults_write_form()


def sync_snap_grid(app, editor_options, from_entries=False):
    """
    Set the grid and the snap distance that an editor's snap() reads (editor_options) from the project options.
    With from_entries (an editor opens) a value that the user typed in the toolbar entry wins; an entry that shows
    the rounded project value keeps the exact project value.
    """
    ui = app.ui if from_entries else None
    for name, key in _SNAP_ENTRIES:
        value = app.options.get(key)
        if from_entries:
            try:
                text = getattr(ui, name).text()
                if value is not None and text == snap_entry_text(value, app.options.get('units')):
                    editor_options[key] = value
                else:
                    editor_options[key] = float(text.replace(',', '.'))
                continue
            except (AttributeError, TypeError, ValueError):
                pass
        if value is not None:
            editor_options[key] = value


def _scaled_point(point, factor):
    if isinstance(point, (tuple, list)) and all(isinstance(value, (int, float)) for value in point):
        return type(point)(value * factor for value in point)
    return point


def refresh_object_bounds(objects, factor):
    """obj_options xmin..ymax follow the converted geometry; an object without geometry scales its old values."""
    for obj in objects:
        try:
            values = tuple(obj.bounds())
            if len(values) != 4 or not all(isinstance(value, (int, float)) and isfinite(value) for value in values):
                raise ValueError(values)
        except (TypeError, ValueError):
            values = tuple(obj.obj_options.get(key) for key in _BOUNDS_KEYS)
            if not all(isinstance(value, (int, float)) for value in values):
                continue
            values = tuple(value * factor for value in values)
        for key, value in zip(_BOUNDS_KEYS, values):
            obj.obj_options[key] = value


def relabel_editor_units(app, old_units, units):
    """The unit labels of the editor panels are built once: show the new units on them."""
    for name in ('geo_editor', 'grb_editor', 'exc_editor'):
        editor = getattr(app, name)
        # an editor that failed to start is None
        if editor is None:
            continue
        editor_ui = editor.ui
        for root in [value for value in vars(editor_ui).values() if isinstance(value, QtWidgets.QWidget)]:
            for label in (root, *root.findChildren(QtWidgets.QLabel)):
                if isinstance(label, QtWidgets.QLabel) and label.text() in (old_units, old_units + '²'):
                    label.setText(units + label.text()[len(old_units):])
        editor_ui.units = units


def _release_open_panel(app):
    """Close the plugin panel that is open, like a project switch does. A panel that refuses (a connected Sender) stays."""
    panel = app.ui.plugin_scroll_area.widget()
    if panel is None or (isinstance(panel, AppTool) and not panel.confirm_panel_release('project')):
        return
    widget = AppTool.release_plugin_panel(app)
    if widget is not None:
        widget.hide()
    index = app.ui.notebook.indexOf(app.ui.plugin_tab)
    if index >= 0:
        app.ui.notebook.removeTab(index)


def units_changed(app, old_units, converted=False):
    """
    The one step after the units of the open project changed: a conversion (converted) or a switch to a project with
    other units. app.app_units is the new unit. The model parts run in headless mode too; the widget parts do not.
    """
    units = app.app_units
    factor = unit_factor(old_units, units) if converted else None
    # an editor that failed to start is None
    if app.geo_editor is not None:
        sync_snap_grid(app, app.geo_editor.editor_options)
    if factor is not None:
        refresh_object_bounds([obj for obj in app.collection.get_list() if obj.kind in _OBJECT_STORES], factor)
        if app.exc_areas is not None:
            app.exc_areas.convert_units(factor)
        for name in _POINT_ATTRS:
            setattr(app, name, _scaled_point(getattr(app, name), factor))
    for plugin in app.app_plugins:
        plugin.units_changed()
    if app.headless is True:
        return

    # A conversion closes the panel after its last part that can fail (convert_project_units), so that a rollback
    # does not leave a closed panel behind.
    if not converted:
        _release_open_panel(app)
    # no selection or hover shape of the old units stays; the shapes are None when the canvas did not start
    for shapes in (app.tool_shapes, app.hover_shapes):
        if shapes is not None:
            shapes.clear(update=True)
    app.delete_selection_shape()
    if app.plotcanvas is not None:
        app.plotcanvas.follow_units(old_units)
    relabel_editor_units(app, old_units, units)
    if converted:
        try:
            active = app.collection.get_active()
            if active is not None and active.kind in _OBJECT_STORES:
                active.build_ui()
        except Exception:
            app.log.exception('Could not refresh the Properties tab after the units change')


def convert_from_units_menu(app, new_units: str) -> None:
    """The Metric / Inch actions of the status bar menu: convert, then show the real units in the menu."""
    if normalize_units(app.options['units']) != new_units:
        convert_project_units(app, new_units, interactive=True)
    app.ui.sync_units_menu()


def convert_to_other_units(app) -> str:
    """Edit -> Convert Project Units and the Q key: convert the active project to the other units (MM <-> IN)."""
    target = {'MM': 'IN', 'IN': 'MM'}.get(normalize_units(app.options['units']) or '', '')
    return convert_project_units(app, target, interactive=True)


class UnitConversionRefusal(str):
    """Keep the object API's 'fail' result while carrying its validation message."""

    reason: str

    def __new__(cls, reason):
        result = super().__new__(cls, 'fail')
        result.reason = str(reason)
        return result


def convert_project_units(app, new_units: str, interactive: bool, *, on_error=None) -> str:
    """Convert the active project as one transaction, without changing metric defaults."""
    _ = getattr(builtins, '_', gettext.gettext)
    projects = app.projects

    def failed(message):
        if on_error is not None:
            on_error(message)
        return 'fail'

    if app.call_source != 'app' and not app.call_source.endswith('_editor'):
        # The editors set geo_editor, exc_editor, grb_editor and gcode_editor. Any other source is a canvas tool
        # (Distance, Markers, Fiducials, ...): no editor is open, so inform_busy would name the wrong reason.
        message = '%s: %s' % (_("Cannot convert project units"), _("a tool is active on the canvas"))
        app.inform.emit('[WARNING_NOTCL] %s' % message)
        return failed(message)
    if app.call_source != 'app' or projects.is_busy():
        projects.inform_busy()
        reason = _("an editor is open") if app.call_source != 'app' else _("the application is busy")
        return failed('%s: %s' % (_("Cannot convert project units"), reason))
    # the Sender streams the job in the units it was prepared in; its panel keeps Hold and Stop open
    sender = getattr(app, 'grbl_sender_tool', None)
    if sender is not None and sender.job_active() is True:
        message = '%s: %s' % (_("Cannot convert project units"), _("a job is running"))
        app.inform.emit('[WARNING_NOTCL] %s' % message)
        return failed(message)

    units = normalize_units(new_units)
    old_units = normalize_units(app.options['units'])
    if units is None or old_units is None:
        app.inform.emit('[WARNING_NOTCL] %s' % _("Project units must be MM or IN."))
        return failed(_("Project units must be MM or IN."))
    if units == old_units:
        return 'ok'

    ui = getattr(app, 'ui', None)
    if interactive:
        active = projects.active
        answer = QtWidgets.QMessageBox.question(
            ui if isinstance(ui, QtWidgets.QWidget) else None, _("Convert Project Units"),
            _("Convert the open project to %s? All objects get scaled. "
              "The undo history of this project gets cleared.") % units,
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No)
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return 'cancelled'
        if projects.active is not active or projects.is_busy() or normalize_units(app.options['units']) != old_units:
            projects.inform_busy()
            return failed(_("Project state changed during confirmation."))

    options = app.options
    history = history_of(app)
    untouched = projects.is_untouched(projects.active)
    missing = object()
    try:
        converted = convert_options(options, old_units, units, keys=[key for key in options if is_project_key(key)])
        # Keep the callback-bearing mappings themselves, and copy their contents and the model stores
        # with one memo so aliases (such as the CNCJob's shared parsed moves) survive rollback.
        objects = [obj for obj in app.collection.get_list() if obj.kind in _OBJECT_STORES]
        mappings = [options.options, *(obj.obj_options for obj in objects)]
        memo = {id(mapping): mapping for mapping in mappings}
        mapping_states = [(mapping, deepcopy(dict(mapping), memo)) for mapping in mappings]
        snapshots = []
        for obj in objects:
            stores = _COMMON_STORES + _OBJECT_STORES[obj.kind]
            state = {name: deepcopy(obj.__dict__[name], memo) if name in obj.__dict__ else missing for name in stores}
            snapshots.append((obj, state))
        app_units, dirty = app.app_units, app.should_we_save
        exc_areas = app.exc_areas
        exc_state = exc_areas.snapshot() if exc_areas is not None else None
        # an editor that failed to start is None
        editor_options = app.geo_editor.editor_options if app.geo_editor is not None else None
        grid_state = {key: editor_options[key] for _name, key in _SNAP_ENTRIES if key in editor_options} \
            if editor_options is not None else None
        points_state = {name: getattr(app, name) for name in _POINT_ATTRS}
        views_touched = False
        stacks = [(stack, stack[:]) for stack in (history.undo_stack, history.redo_stack)] \
            if isinstance(history, HistoryManager) else []
        progress_text = app.proc_container.new_text
        preferences = getattr(app, 'preferencesUiManager', None) if ui is not None else None
        preference_view = preferences.snapshot_unit_view() if preferences is not None else None
        view_fields = []
        label = getattr(ui, 'units_label', None)
        if label is not None:
            view_fields.append((label, label.toolTip(), label.setToolTip))
        for name in ('units_label', *(name for name, _key in _SNAP_ENTRIES)):
            widget = getattr(ui, name, None)
            if isinstance(widget, QObject):
                view_fields.append((widget, widget.text(), widget.setText))
        view_fields.extend((widget, deepcopy(widget.get_value()), None) for obj in objects
                           for key, widget in obj.form_fields.items() if key in obj.obj_options)
    except Exception as err:
        app.log.exception('Could not prepare project unit conversion')
        message = '%s: %s' % (_("Cannot convert project units"), err)
        app.inform.emit('[ERROR_NOTCL] %s' % message)
        return failed(message)

    try:
        for obj in objects:
            result = obj.convert_units(units, exact=True)
            if isinstance(result, UnitConversionRefusal):
                raise ValueError('%s: %s' % (obj.obj_options['name'], result.reason))
            if result == 'fail':
                raise ValueError(obj.obj_options['name'])
        options.update(converted)
        options['units'] = units
        views_touched = True
        projects._follow_units(converted=True)
    except Exception as err:
        app.log.exception('Project unit conversion failed')
        for obj, state in snapshots:
            for name, value in state.items():
                if value is missing:
                    obj.__dict__.pop(name, None)
                else:
                    obj.__dict__[name] = value
        # Bypass change callbacks during model recovery: they may have been the source of the failure.
        for mapping, state in mapping_states:
            dict.clear(mapping)
            dict.update(mapping, state)
        app.app_units, app.should_we_save = app_units, dirty
        if exc_state is not None:
            exc_areas.restore(exc_state)
        if grid_state is not None:
            editor_options.update(grid_state)
        for name, point in points_state.items():
            setattr(app, name, point)
        for stack, entries in stacks:
            stack[:] = entries
        app.proc_container.new_text = progress_text

        # Never refresh from the model here: a partial Preferences write is not a user edit,
        # and an open object form may have differed from its backing options before conversion.
        view_failed = False
        for widget, value, setter in view_fields:
            try:
                with QSignalBlocker(widget):
                    if setter is not None:
                        setter(value)
                    elif widget.get_value() != value:
                        widget.set_value(value)
            except Exception:
                view_failed = True
                app.log.exception('Could not restore unit widget after rollback')
        if views_touched and app.headless is not True:
            try:
                if app.plotcanvas is not None:
                    app.plotcanvas.follow_units(units)
                relabel_editor_units(app, units, old_units)
            except Exception:
                view_failed = True
                app.log.exception('Could not restore the canvas and the editor labels after unit rollback')
        if preferences is not None:
            try:
                if not preferences.restore_unit_view(preference_view):
                    view_failed = True
            except Exception:
                view_failed = True
                app.log.exception('Could not restore Preferences after unit rollback')
        message = _("Cannot convert project units")
        if view_failed:
            message = _("Cannot convert project units; some views could not be restored")
        message = '%s: %s' % (message, err)
        app.inform.emit('[ERROR_NOTCL] %s' % message)
        return failed(message)

    history.clear()
    if app.headless is not True:
        # last, after every part that can fail: a rollback does not open a closed panel again
        try:
            _release_open_panel(app)
        except Exception:
            app.log.exception('Could not close the plugin panel after the units change')
    if untouched:
        # Choosing units stops following Preferences, but alone creates no work to save.
        projects.active.settings_changed = True
    app.should_we_save = dirty or bool(app.collection.get_list()) or projects.filename_of(projects.active) is not None
    if interactive and not app.headless:
        try:
            redrawn = app.plot_manager.plot_all(use_thread=False, check_result=True)
            if not redrawn:
                app.log.warning('Project converted, redraw failed: an object could not be plotted')
        except Exception:
            redrawn = False
            app.log.exception('Project converted, redraw failed')
        if not redrawn:
            app.inform.emit('[WARNING_NOTCL] %s' % _("Project converted, redraw failed"))
    return 'ok'
