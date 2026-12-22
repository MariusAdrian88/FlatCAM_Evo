import builtins
import gettext

if '_' not in builtins.__dict__:
    _ = gettext.gettext


def editor_is_open(app):
    """
    True while an object editor (Gerber, Excellon, Geometry, G-code) holds an object of the project.
    A canvas tool also changes call_source, so call_source != 'app' does not mean that.
    """
    source = app.call_source
    # the Distance tool can be used inside an editor
    if source == 'measurement':
        source = app.distance_tool.original_call_source
    return source.endswith('_editor')


def object_job_running(app):
    """True while a transformation job (also a move) changes objects in a worker."""
    return app.transform_tool._transform_busy or app.move_tool._move_in_progress


def transform_refusal(app):
    """The reason why a transformation of an object can not start now, or None."""
    if editor_is_open(app):
        return _("Save the work in Editor and try again ...")
    if object_job_running(app):
        return _("Another transformation is still running. Please wait for it to finish.")
    return None


def refuse_transform(app):
    """True, with the reason in the status bar, if a transformation of an object can not start now."""
    reason = transform_refusal(app)
    if reason:
        app.inform.emit('[WARNING_NOTCL] %s' % reason)
    return reason is not None
