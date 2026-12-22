"""The local questions of the MCP tools: which calls ask the user, and the permissions that a folder keeps."""

import os
from pathlib import Path

from appHandlers.appHistory import history_of
from appMCP import Records

READ_GRANT = ('Allow the AI client to read files in this folder and its subfolders until you stop the MCP server or '
              'disconnect the client?')
WRITE_GRANT = ('Allow the AI client to create files in this folder and its subfolders until you stop the MCP server '
               'or disconnect the client? It can replace only the open project file, and FlatCAM keeps a backup of it.')

# tool names without the 'flatcam_' prefix
# tools that read or write 1 file, given by args['path']; True: they write it
FOLDER_TOOLS = dict(
    project_open=False, project_restore_checkpoint=False, document_import=False, document_import_pdf=False,
    document_preview=False, project_save_as=True, project_checkpoint=True, document_export=True,
    document_export_pdf=True, script_save=True, export_gcode=True, export_preferences=True)
# tools without a question. All others ask each time, for example: machine connect, start, resume and jog; write or
# import Preferences; select a machine profile, remove an exclusion zone, edit G-code text
NEVER = frozenset((
    'machine_hold', 'machine_stop', 'machine_disconnect', 'document_print', 'file_identify', 'project_new',
    'project_activate', 'project_save', 'document_create', 'script_create', 'gcode_comment_copy',
    'add_exclusion_zone', 'add_object_exclusion_zone', 'delete_objects'))


class Declined(PermissionError):
    """The user did not allow the access to a folder."""


def asks(client, name, args):
    """
    True if the tool must ask its own question for this call. A tool that reads or writes a file asks about the
    folder here: it returns False, or raises Declined or Files.ApprovalTimeout.
    """
    name = name.removeprefix('flatcam_')
    if name in FOLDER_TOOLS:
        if not folder_allowed(client, Path(args['path']), FOLDER_TOOLS[name]):
            raise Declined('File access declined.')
        return False
    if name == 'machine_spindle':
        return bool(args['enabled']) or _job_runs(client.app.grbl_sender_tool)
    if name == 'project_close':
        return bool(args.get('discard')) and bool(client.app.projects.is_dirty(client.app.projects.active))
    if name == 'project_convert_units':
        history = history_of(client.app)
        return history.can_undo() or history.can_redo()
    return name not in NEVER


def _job_runs(sender):
    """True while the machine runs a job or holds it: the tool can be in the material."""
    return sender._machine_situation() in ('stream', 'stream_hold', 'stream_step', 'held', 'tool_pause')


def folder_allowed(client, path, writing):
    """
    True if the client may read (or create) the file or folder `path`. Asks the user if no grant covers it.
    The caller checks the path again directly before the access.
    """
    from appMCP import Files

    if path.resolve() != path:
        raise ValueError('Indirect paths are not supported.')
    folder = path if path.is_dir() else path.parent
    permission = 'save_file' if writing else 'read_file'
    keeps = _can_keep(folder)
    if keeps and any(kind == writing and (folder == top or top in folder.parents)
                     for top, kind in _grants(client)):
        client.require(permission)
        return True
    if keeps:
        text = '%s\n%s' % (WRITE_GRANT if writing else READ_GRANT, folder)
    else:
        text = 'Allow the AI client to %s?\n%s' % ('create this file' if writing else 'read this', path)
    if not Files._confirm(client.app, text):
        return False
    # the client can be gone, or the permission cleared, while the question was open
    client.require(permission)
    if keeps:
        _grants(client).add((folder, writing))
    return True


def forget(client, writing=None):
    """Delete the grants of 1 direction, or all of them: of each bridge, and of `client` if there is one."""
    Records.forget_grants(writing)
    if client is not None:
        client.record.forget_grants(writing)


def _grants(client):
    """The one place that stores the grants: (folder, writing)."""
    return client.record.grants


def _can_keep(folder):
    """False for a drive root, the home folder, a system folder and each folder that contains one of them."""
    if folder == folder.parent:
        return False
    if os.name == 'nt':
        system = [os.environ.get(key) for key in
                  ('SystemRoot', 'ProgramFiles', 'ProgramFiles(x86)', 'ProgramW6432', 'ProgramData')]
    else:
        system = ['/etc', '/private/etc', '/usr', '/bin', '/sbin', '/lib', '/lib64', '/boot', '/dev', '/proc',
                  '/sys', '/System', '/Library']
    system = [Path(value).resolve() for value in system if value]
    if any(folder == top or top in folder.parents for top in system):
        return False
    return not any(folder == top or folder in top.parents for top in system + [Path.home().resolve()])
