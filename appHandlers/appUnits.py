import builtins
import gettext
from copy import deepcopy

from PyQt6 import QtWidgets
from PyQt6.QtCore import QObject, QSignalBlocker

from appCommon.units_registry import convert_options, normalize_units
from appHandlers.appHistory import HistoryManager, history_of
from defaults import is_project_key


_SNAP_ENTRIES = (('grid_gap_x_entry', 'global_gridx'), ('grid_gap_y_entry', 'global_gridy'),
                 ('snap_max_dist_entry', 'global_snap_max'))

# The exact converters also write stores that are not in the serialized project.
_COMMON_STORES = ('units', 'file_units_factor', '_drawing_tolerance', '_drawing_tolerance_units',
                  'obj_options', 'tools', 'exclusion_zones')
_OBJECT_STORES = {
    'geometry': ('_photocarve_unit_change', '_solid_geometry_cache'),
    'gerber': ('solid_geometry', 'follow_geometry', 'export_as_regions', 'aperture_macros'),
    'excellon': ('solid_geometry', 'default_data'),
    'cncjob': ('solid_geometry', 'gcode', 'gcode_parsed', 'xy_toolchange', 'xy_end',
               'z_cut', 'z_move', 'feedrate', 'z_feedrate', 'feedrate_rapid', 'tooldia', 'z_toolchange',
               'z_end', 'z_depthpercut', 'gc_start', 'source_file', 'edited_source_file', 'prepend_snippet',
               'append_snippet', 'coords_decimals', 'fr_decimals'),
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
        if preferences.has_pending_edits():
            _ = getattr(builtins, '_', gettext.gettext)
            app.inform.emit(_("Preferences show values in %s") % preferences._shown_units)
        else:
            preferences.defaults_write_form()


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

    if app.call_source != 'app' or projects.is_busy():
        projects.inform_busy()
        reason = _("an editor is open") if app.call_source != 'app' else _("the application is busy")
        return failed('%s: %s' % (_("Cannot convert project units"), reason))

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
        projects._follow_units()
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
