"""Permission-checked project lifecycle, with nonblocking local consent."""

import os
import shutil
import stat
from concurrent.futures import Future
from tempfile import TemporaryDirectory

from PyQt6 import QtCore, QtWidgets

from appHandlers.appUnits import convert_project_units
from appMCP import Approvals, Files


TOOLS = {}
PERMISSIONS = {}


def _tool(tool_name, permission, description, required=(), **properties):
    TOOLS[tool_name] = dict(name=tool_name, description=description, inputSchema=dict(
        type='object', properties=properties, required=list(required), additionalProperties=False))
    PERMISSIONS[tool_name] = permission


PATH = dict(type='string', minLength=1, maxLength=4096)
PAGE = dict(offset=dict(type='integer', minimum=0), limit=dict(type='integer', minimum=1, maximum=100))
_tool('app_get_state', 'inspect', 'Bounded active project, units, busy, selection and editor state; '
      'offset and limit give the other pages of the selection.',
      accept_project=dict(type='string', maxLength=8, description='Only after a project_changed result.'), **PAGE)
_tool('project_list', 'inspect', 'List at most 100 open projects without changing the active project; '
      'offset and limit give the other pages.', **PAGE)
_tool('project_activate', 'manage_project', 'Activate an open project after local approval.',
      required=('name',), name=PATH)
_tool('project_new', 'manage_project', 'Create and activate a new project; existing projects stay open.')
_tool('project_open', 'read_file', 'Open a project file into a new project after local approval.',
      required=('path',), path=PATH)
_tool('project_save', 'save_file', 'Save the active project to its existing path after local approval.')
_tool('project_save_as', 'save_file', 'Save to a new path only; existing files are never overwritten.',
      required=('path',), path=PATH)
_tool('project_close', 'manage_project', 'Close the active project after approval. Dirty projects require '
      'discard:true, explicitly confirmed locally. Save first to retain changes.', discard=dict(type='boolean'))
_tool('project_convert_units', 'settings', 'Convert all project geometry to MM or IN. Clears undo history; '
      'requires local approval.', required=('units',), units=dict(type='string', enum=['MM', 'IN']))


def _error(code, message):
    return dict(status='error', code=code, message=message)


def _stamp(path):
    try:
        stat = os.stat(path)
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns
    except FileNotFoundError:
        return None


def _local_path(path):
    if (not isinstance(path, str) or not path or len(path) > 4096 or not path.isprintable()
            or not os.path.isabs(path) or not path.lower().endswith('.flatprj')
            or os.path.normpath(path).startswith('\\\\') or ':' in os.path.splitdrive(path)[1]):
        raise ValueError('Expected an absolute local .FlatPrj path without device names or streams.')
    path = os.path.abspath(path)
    if os.name == 'nt':
        import ctypes

        drive = os.path.splitdrive(path)[0]
        if len(drive) != 2 or not drive[0].isalpha() or drive[1] != ':':
            raise ValueError('Expected a local drive path.')
        if ctypes.windll.kernel32.GetDriveTypeW(drive + '\\') not in (2, 3, 5, 6):
            raise ValueError('Network and unavailable drives are not allowed.')
    if os.path.normcase(os.path.realpath(path)) != os.path.normcase(path):
        raise ValueError('Reparse and symbolic-link paths are not allowed.')
    current = path
    while True:
        try:
            attributes = os.lstat(current)
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(attributes.st_mode) or (
                    getattr(attributes, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError('Reparse and symbolic-link paths are not allowed.')
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return path


def _backup(path, folder):
    """Publish the bytes of the present project file as <path>.bak; 'folder' is a scratch folder next to it."""
    copy = os.path.join(folder, 'backup.FlatPrj')
    # copyfile: a copied read-only attribute would block the next backup
    shutil.copyfile(path, copy)
    os.replace(copy, path + '.bak')


def _save(app, path, stamp, save_as):
    """Serialize privately; only the final publish and the backup can touch the user's files.

    Return an error report if the previous version cannot be kept, else None.
    """
    was_dirty = bool(app.should_we_save)
    previous_timer = app.save_timer
    app.should_we_save = False
    app.project_save_pending = True
    published = False
    try:
        with TemporaryDirectory(dir=os.path.dirname(path)) as folder:
            copy = os.path.join(folder, 'project.FlatPrj')
            if not app.f_handlers.save_project_checked(copy, silent=True):
                raise ValueError('Project save failed.')
            _local_path(path)

            def unchanged():
                if _stamp(path) != stamp:
                    raise ValueError('The destination changed during serialization; request again.')

            unchanged()
            if not save_as and stamp is not None:
                try:
                    _backup(path, folder)
                except OSError as exc:
                    return _error('backup_failed', 'The previous version could not be kept as %s.bak, so the '
                                  'project file did not change. %s' % (path, exc.strerror or exc))
                unchanged()
            if save_as or stamp is None:
                # Unlike replace(), link() fails if any writer claimed the name.
                os.link(copy, path)
            else:
                os.replace(copy, path)
            published = True
    finally:
        # Native save starts a delayed-quit timer containing the private filename.
        # It must never survive this operation or become the application's save timer.
        timer = app.save_timer
        if timer is not previous_timer:
            timer.stop()
            timer.timeout.disconnect()
            timer.deleteLater()
            app.save_timer = previous_timer
        app.save_in_progress = False
        app.f_handlers._on_project_save_done(path, published, False, was_dirty)


def _state(app, offset=0, end=100):
    projects = app.projects
    selected = app.collection.get_selected()
    return dict(status='ok', active_project=projects.active.name, units=str(app.app_units),
                busy=bool(projects.is_busy()), editor=str(app.call_source),
                selection=[obj.obj_options['name'] for obj in selected[offset:end]],
                selection_count=len(selected), filename=app.project_filename,
                dirty=bool(projects.is_dirty(projects.active)))


def _ready(client, context):
    app = client.app
    if app.projects.active is not context or context not in app.projects.contexts:
        raise ValueError('The active project changed during confirmation.')
    if app.projects.is_busy() or client.runner.session:
        raise ValueError('Close the editor and wait for active work before managing projects.')
    sender = getattr(app, 'grbl_sender_tool', None)
    if sender is not None and sender.machine_connected():
        raise ValueError('Disconnect the machine before managing projects.')
    # Native lifecycle APIs must not start a second modal preference question.
    if not app.preferencesUiManager.resolve_pending_edits(interactive=False):
        raise ValueError('Resolve pending preference edits first.')


def _confirm(client, context, permissions, text, action, name, args):
    """
    Run `action` for the tool `name`, after a local question if the dialog policy wants one. Returns a Future.
    """
    result = Future()
    result.confirmation = None

    def run():
        try:
            for permission in permissions:
                client.require(permission)
            _ready(client, context)
            value = action()
            if isinstance(value, Future):
                value.add_done_callback(lambda completed: result.set_result(completed.result())
                                        if not result.done() else None)
            else:
                result.set_result(value)
        except PermissionError as exc:
            result.set_result(_error('permission_denied', str(exc)))
        except Exception as exc:
            result.set_result(_error('operation_failed', str(exc)))

    try:
        ask = Approvals.asks(client, name, args)
    except Approvals.Declined:
        result.set_result(_error('cancelled', 'Local approval was declined.'))
        return result
    except Files.ApprovalTimeout:
        result.set_result(_error('cancelled', 'Local approval timed out.'))
        return result
    except PermissionError as exc:
        result.set_result(_error('permission_denied', str(exc)))
        return result
    if not ask:
        run()
        return result
    box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Warning, 'FlatCAM automation', text,
                               QtWidgets.QMessageBox.StandardButton.Yes |
                               QtWidgets.QMessageBox.StandardButton.No, client.app.ui)
    box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    box.setDefaultButton(QtWidgets.QMessageBox.StandardButton.No)
    result.confirmation = box  # keep the modeless dialog alive through its completion
    expired = False
    timer = QtCore.QTimer(box)
    timer.setSingleShot(True)

    def expire():
        nonlocal expired
        expired = True
        box.reject()

    timer.timeout.connect(expire)

    def finished(answer):
        box.finished.disconnect(finished)
        timer.stop()
        result.confirmation = None
        box.deleteLater()
        if result.done():
            return
        if expired:
            result.set_result(_error('cancelled', 'Local approval timed out.'))
            return
        if answer != int(QtWidgets.QMessageBox.StandardButton.Yes):
            result.set_result(_error('cancelled', 'Local approval was declined.'))
            return
        run()

    box.finished.connect(finished)

    def cancelled(completed):
        dialog = completed.confirmation
        if completed.cancelled() and dialog is not None:
            QtCore.QMetaObject.invokeMethod(dialog, 'reject', QtCore.Qt.ConnectionType.QueuedConnection)

    result.add_done_callback(cancelled)
    if any(permission in ('read_file', 'save_file') for permission in permissions):
        timer.start(Files.APPROVAL_TIMEOUT_MS)
    box.open()
    return result


def dispatch(client, name, args):
    try:
        return _dispatch(client, name, args)
    except PermissionError as exc:
        return _error('permission_denied', str(exc))
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return _error('invalid_request', str(exc))


def _dispatch(client, name, args):
    if name not in TOOLS:
        return _error('unknown_tool', 'Unknown project tool.')
    schema = TOOLS[name]['inputSchema']
    if not isinstance(args, dict) or set(args) - set(schema['properties']) or any(
            key not in args for key in schema['required']):
        raise ValueError('Unexpected or missing arguments.')
    app = client.app
    projects = app.projects
    client.require('inspect')
    client.require(PERMISSIONS[name])
    paged = 'offset' in args or 'limit' in args
    if paged:
        from appMCP.Gerber import explain_parameter

        problem = explain_parameter(args, schema)
        if problem:
            raise ValueError(problem)
    offset = args.get('offset', 0)
    end = offset + args.get('limit', 100)

    def more(report, total):
        if paged:
            report['total'] = total
            if end < total:
                report['next_offset'] = end
        return report

    if name == 'app_get_state':
        state = _state(app, offset, end)
        return more(dict(state, **client.see_project(args.get('accept_project'))), state['selection_count'])
    if name == 'project_list':
        return more(dict(status='ok', projects=[
            dict(name=ctx.name, active=ctx is projects.active, filename=projects.filename_of(ctx),
                 dirty=bool(projects.is_dirty(ctx)), object_count=len(ctx.collection.get_list()))
            for ctx in projects.contexts[offset:end]], total=len(projects.contexts)), len(projects.contexts))
    context = projects.active
    _ready(client, context)
    permissions = ['inspect', PERMISSIONS[name]]
    if name == 'project_open':
        permissions.append('manage_project')
    if name == 'project_convert_units':
        permissions.append('modify')
    for permission in permissions:
        client.require(permission)

    path = None
    stamp = None
    if name in ('project_open', 'project_save_as', 'project_save'):
        path = args.get('path') if name != 'project_save' else app.project_filename
        path = _local_path(path)
        stamp = _stamp(path)
        if name == 'project_open' and (stamp is None or not os.path.isfile(path)):
            raise ValueError('Project file does not exist.')
        if name == 'project_save_as' and stamp is not None:
            return _error('file_exists', 'Save As never overwrites an existing file.')
        if name != 'project_open' and not os.path.isdir(os.path.dirname(path)):
            raise ValueError('The destination folder does not exist.')
    target = None
    if name == 'project_activate':
        target = projects.get_by_name(args['name'])
        if target is None:
            raise ValueError('Project not found.')
    if name == 'project_convert_units' and args['units'] not in ('MM', 'IN'):
        raise ValueError('Expected MM or IN.')
    if 'discard' in args and type(args['discard']) is not bool:
        raise ValueError('discard must be boolean.')
    if name == 'project_close' and projects.is_dirty(context) and not args.get('discard', False):
        return _error('unsaved_changes', 'Save first, or explicitly request discard and approve it locally.')

    def perform():
        if path is not None:
            _local_path(path)
            if _stamp(path) != stamp:
                raise ValueError('The file changed during confirmation; request again.')
        # a project that the client opens, creates or activates is one that it saw
        if name == 'project_new':
            made = projects.new(interactive=False)
            if made is None:
                raise ValueError('New project refused.')
            client.record.bind(made)
        elif name == 'project_activate':
            if not projects.switch(target, interactive=False):
                raise ValueError('Project activation refused.')
            client.record.bind(target)
        elif name == 'project_close':
            if not projects.close(context, force=args.get('discard', False), interactive=False):
                raise ValueError('Project close refused.')
        elif name == 'project_convert_units':
            if convert_project_units(app, args['units'], interactive=False) != 'ok':
                raise ValueError('Unit conversion refused or failed.')
        elif name in ('project_save', 'project_save_as'):
            error = _save(app, path, stamp, save_as=name == 'project_save_as')
            if error:
                return error
        elif name == 'project_open':
            # Never reload over an existing context, even when its filename matches.
            made = projects.new(interactive=False)
            if made is None:
                raise ValueError('Could not create a project for loading.')
            client.record.bind(made)
            loaded = Future()

            def done(success, filename, skipped):
                if os.path.abspath(filename) != path:
                    return
                app.f_handlers.project_load_done.disconnect(done)
                # the load emptied the project of the client itself
                client.record.bind(made)
                report = _state(app) if success else _error('load_failed', app.f_handlers.last_load_error)
                report['skipped'] = list(skipped)
                loaded.set_result(report)

            app.f_handlers.project_load_done.connect(done)
            app.f_handlers.open_project(path, cli=True, from_tcl=True)
            return loaded
        return _state(app)

    text = '%s\nProject: %s' % (name, context.name)
    if path:
        text += '\nFile: ' + path
    if name == 'project_close':
        text += '\nThis closes the project. Any unsaved changes will be discarded.'
    if name == 'project_convert_units':
        text += ('\nConvert all geometry to %s and clear the undo history. '
                 'Undo is not possible after the conversion.' % args['units'])
    # the path that the checks accepted is the path of the folder permission
    return _confirm(client, context, permissions, text, perform, name,
                    args if path is None else dict(args, path=path))
