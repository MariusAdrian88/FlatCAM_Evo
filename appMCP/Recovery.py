"""Save a native project copy without adopting its filename or clearing dirty state."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from appMCP import Approvals, Files, Projects


CHECKPOINT = 'project_checkpoint'
RESTORE = 'project_restore_checkpoint'
PERMISSIONS = {CHECKPOINT: 'save_file', RESTORE: 'read_file'}
TOOLS = {
    CHECKPOINT: dict(Projects.TOOLS['project_save_as'], name=CHECKPOINT, description=(
        'Save a new local .FlatPrj checkpoint without changing the current project path or dirty state.')),
    RESTORE: dict(Projects.TOOLS['project_open'], name=RESTORE, description=(
        'Open a local .FlatPrj checkpoint in a new project, keeping the original project open.')),
}


def _checkpoint(app, path):
    if os.path.lexists(path) or os.path.realpath(path) != path:
        raise ValueError('Checkpoint destination changed during confirmation.')
    if app.save_in_progress:
        raise ValueError('Wait for the current save to finish.')
    # Native save replaces its destination. Publish the verified copy only if the
    # approved name is still free, even if another writer raced the save.
    with TemporaryDirectory(dir=os.path.dirname(path)) as folder:
        copy = os.path.join(folder, 'checkpoint.FlatPrj')
        if not app.f_handlers.save_project_checked(copy, silent=True):
            raise ValueError('Checkpoint save failed.')
        app.save_timer.stop()
        app.save_in_progress = False
        os.link(copy, path)
    return dict(Projects._state(app), checkpoint=path)


def dispatch(client, name, args):
    if name not in TOOLS:
        return Projects._error('unknown_tool', 'Unknown recovery tool.')
    try:
        permissions = ['inspect', PERMISSIONS[name]]
        for permission in permissions:
            client.require(permission)
        if not isinstance(args, dict) or set(args) != {'path'}:
            raise ValueError('Expected only a checkpoint path.')
        path = args['path']
        if (not isinstance(path, str) or len(path) > 4096 or not os.path.isabs(path)
                or not path.lower().endswith('.flatprj') or os.path.normpath(path).startswith('\\\\')
                or ':' in os.path.splitdrive(path)[1] or not path.isprintable()):
            raise ValueError('Expected an absolute local .FlatPrj path.')
        path = os.path.abspath(path)
        if os.path.normcase(os.path.realpath(path)) != os.path.normcase(path):
            raise ValueError('Use the resolved local checkpoint path directly.')
        if name == RESTORE:
            return Projects.dispatch(client, 'project_open', {'path': path})
        context = client.app.projects.active
        Projects._ready(client, context)
        if os.path.lexists(path):
            return Projects._error('file_exists', 'Checkpoints never overwrite existing files.')
        if not os.path.isdir(os.path.dirname(path)):
            raise ValueError('The destination folder does not exist.')
        try:
            if not Approvals.folder_allowed(client, Path(path), True):
                return Projects._error('cancelled', 'Local approval was declined.')
        except Files.ApprovalTimeout:
            return Projects._error('cancelled', 'Local approval timed out.')
        # the project or a permission can change while the question is open
        for permission in permissions:
            client.require(permission)
        Projects._ready(client, context)
        try:
            return _checkpoint(client.app, path)
        except Exception as exc:
            return Projects._error('operation_failed', str(exc))
    except PermissionError as exc:
        return Projects._error('permission_denied', str(exc))
    except (ValueError, OSError) as exc:
        return Projects._error('invalid_request', str(exc))
