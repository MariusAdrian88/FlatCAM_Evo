# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File Author: Marius Adrian Stanciu (c)                   #
# Date: 12/22/2026                                         #
# MIT Licence                                              #
# ##########################################################

"""
The end of an edit whose object was removed from the project.
"""

import builtins
import gettext

import appTranslation as fcTranslate
from appTool import AppTool

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext

# call_source of an object editor -> the editor attribute that holds the edited object
_EDITED_OBJECT = {
    'geo_editor': 'fcgeometry',
    'grb_editor': 'gerber_obj',
    'exc_editor': 'edited_obj',
    'gcode_editor': 'gcode_obj',
}


def edited_object(app):
    """The object that the open editor loaded, or None if no object editor is open."""
    attr = _EDITED_OBJECT.get(app.call_source)
    if attr is None:
        return None
    return getattr(getattr(app, app.call_source, None), attr, None)


def edited_object_is_removed(app):
    """True if the object of the open editor is not in the project anymore."""
    return getattr(edited_object(app), 'deleted', False) is True


def exit_editor_of_removed_object(app):
    """
    Close the editor whose object was removed; nothing is saved.

    :return:    'fail' while a worker still holds the editor, else None
    """
    runner = getattr(app, 'automation', None)
    if runner is not None and isinstance(getattr(runner, 'session', None), str) and runner.session:
        try:
            runner.rollback(runner.session)
        # the session is released before the editor is rebuilt, and that rebuild fails without the object
        except Exception as e:
            app.log.debug("exit_editor_of_removed_object() --> %s" % str(e))
    editor = getattr(app, app.call_source)
    result = editor.deactivate_grb_editor() if app.call_source == 'grb_editor' else editor.deactivate()
    if result == 'fail':
        return 'fail'
    leave_editor_of_removed_object(app)


def leave_editor_of_removed_object(app):
    """The editor is deactivated already: put the application back to its normal state. Nothing is saved."""
    app._history_edit = None
    if app.old_state_of_tools_toolbar is True:
        app.ui.toolbarplugins.show()

    # a tool of the editor and the G-code editor have tabs of their own
    index = app.ui.notebook.indexOf(app.ui.plugin_tab)
    if index >= 0 and not AppTool.machine_needs_panel(app):
        app.ui.notebook.setCurrentWidget(app.ui.properties_tab)
        app.ui.notebook.removeTab(index)
    for index in range(app.ui.plot_tab_area.count()):
        if app.ui.plot_tab_area.widget(index).objectName() == 'gcode_editor_tab':
            app.ui.plot_tab_area.closeTab(index)
            break

    app.inform.emit('[WARNING_NOTCL] %s' % _("Editor exited. The edited object no longer exists, "
                                             "so the changes are not saved."))
    app.post_edit_sig.emit()
