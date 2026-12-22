# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# License:  MIT Licence                                    #
# ##########################################################

"""
The folder of the application settings: the preferences, the tools database, the recent files, the preprocessors
folder and the log.

By default it is %APPDATA%/FlatCAM on Windows (the 'config' folder of the application for a portable installation)
and ~/.FlatCAM on Linux and macOS. A folder in the FLATCAM_DATA_PATH environment variable is used instead: a second
installation or a portable copy keeps its own settings, and a test or a script can use a throw-away folder.
"""

import filecmp
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile

DATA_PATH_ENV = 'FLATCAM_DATA_PATH'
CURRENT_DEFAULTS_FILENAME = 'current_defaults_evo.FlatConfig'

_CONFIGURATION_FILE = 'configuration.txt'
_TOOLS_DATABASE = 'tools.sqlite3'
_UPDATE_DIR = 'update'
_SKIP_FILE_NAMES = frozenset({'log.txt', _CONFIGURATION_FILE})


def read_graphics_mode(data_path):
    """Read the saved renderer before importing Qt or VisPy.

    The caller supplies the resolved settings folder (including environment and portable overrides).
    Missing, legacy or invalid preferences use the factory hardware mode.
    """
    try:
        with open(os.path.join(data_path, CURRENT_DEFAULTS_FILENAME), 'r', encoding='utf-8-sig') as stream:
            preferences = json.load(stream)
    except (OSError, UnicodeError, ValueError):
        return 'hardware'
    if isinstance(preferences, dict) and preferences.get('global_graphics_renderer') == 'software':
        return 'software'
    return 'hardware'


def data_path_from_env(environ=None):
    """
    The settings folder set in the FLATCAM_DATA_PATH environment variable.

    A relative path is taken from the current working folder, so it must be read before the application changes the
    working folder to its own folder. The spaces around the value are ignored (on Windows,
    'set FLATCAM_DATA_PATH=C:\\folder && python flatcam.py' keeps the space before '&&').

    :param environ: the environment variables; os.environ when None
    :return:        the absolute path of the folder, or None when the variable is not set or is empty
    """
    environ = os.environ if environ is None else environ
    value = environ.get(DATA_PATH_ENV, '').strip()
    if not value:
        return None
    return os.path.abspath(os.path.expanduser(value))


def portable_dir():
    """
    The 'config' folder of the application, where the portable setting is kept.

    A frozen application uses the folder of its executable; the source tree uses this file's project folder, so the
    result does not depend on the current working folder.

    :return: the absolute path of the config folder
    """
    if getattr(sys, 'frozen', False):
        root = os.path.dirname(os.path.abspath(sys.executable))
    else:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, 'config')


def _parse_portable(value):
    """Read only the safe true/false spellings, never eval a configuration value."""
    return value.strip().casefold() in ('true', '1')


def is_portable():
    """
    Whether this Windows copy keeps its settings in the application 'config' folder.

    A missing, malformed or unreadable configuration file means a normal (non-portable) installation. A leading byte
    order mark (Notepad adds one) is ignored.

    :return: True when configuration.txt asks for a portable installation
    """
    if sys.platform != 'win32':
        return False
    try:
        with open(os.path.join(portable_dir(), _CONFIGURATION_FILE), 'r', encoding='utf-8-sig') as stream:
            for line in stream:
                key, separator, value = line.partition('=')
                if separator and key.strip() == 'portable':
                    return _parse_portable(value)
    except (OSError, UnicodeError):
        return False
    return False


def set_portable(value):
    """
    Store whether this copy keeps its settings in the application 'config' folder.

    The other configuration lines are kept. The file is written beside the old one and moved into place, so a failed
    write leaves the old configuration untouched.

    :param value: True for a portable installation, False for a normal one
    :return:      None
    """
    config_dir = portable_dir()
    os.makedirs(config_dir, exist_ok=True)
    config_path = os.path.join(config_dir, _CONFIGURATION_FILE)
    portable_line = 'portable=%s' % ('True' if value else 'False')

    try:
        with open(config_path, 'r', encoding='utf-8-sig') as stream:
            lines = stream.read().splitlines()
    except FileNotFoundError:
        lines = []

    written = []
    replaced = False
    for line in lines:
        key, separator, _ = line.partition('=')
        if separator and key.strip() == 'portable':
            if not replaced:
                written.append(portable_line)
                replaced = True
            continue
        written.append(line)
    if not replaced:
        written.append(portable_line)

    descriptor, temporary_path = tempfile.mkstemp(prefix='.configuration.', suffix='.tmp', dir=config_dir)
    os.close(descriptor)
    try:
        with open(temporary_path, 'w', encoding='utf-8', newline='') as stream:
            stream.write('\n'.join(written) + '\n')
        os.replace(temporary_path, config_path)
    except BaseException:
        try:
            os.remove(temporary_path)
        except OSError:
            pass
        raise


def default_data_path():
    """
    The settings folder when no explicit folder is given.

    The FLATCAM_DATA_PATH environment variable wins, then the portable 'config' folder on Windows, then
    %APPDATA%/FlatCAM (or the user profile fallback) on Windows and ~/.FlatCAM on other systems.

    :return: the absolute path of the settings folder
    """
    env_data_path = data_path_from_env()
    if env_data_path:
        return env_data_path
    if sys.platform == 'win32':
        if is_portable():
            return portable_dir()
        base_appdata = os.getenv('APPDATA') or os.path.join(
            os.path.expanduser('~'),
            'AppData',
            'Roaming'
        )
        return os.path.join(base_appdata, 'FlatCAM')
    return os.path.join(os.path.expanduser('~'), '.FlatCAM')


def mcp_session_dir():
    """
    The folder of the files of the running MCP servers. It is always a private folder of the user, never the settings
    folder or the portable folder: those can be on a shared drive, and the files hold a token. A settings folder set
    with FLATCAM_DATA_PATH has its own sessions.

    :return: the path of the folder; it is not created here
    """
    data_path = data_path_from_env()
    key = 'default'
    if data_path:
        key = hashlib.sha256(data_path.encode('utf-8', 'surrogatepass')).hexdigest()[:12]
    if sys.platform == 'win32':
        base = os.environ.get('LOCALAPPDATA') or os.path.join(os.path.expanduser('~'), 'AppData', 'Local')
        return os.path.join(base, 'FlatCAM', 'mcp', key)
    runtime = os.environ.get('XDG_RUNTIME_DIR')
    if runtime:
        return os.path.join(runtime, 'flatcam', key)
    return os.path.join(os.path.expanduser('~'), '.FlatCAM', 'mcp', key)


def _path_key(path):
    """A case-insensitive identity for comparing paths on Windows."""
    return os.path.normcase(os.path.realpath(path))


def _same_folder(source, destination):
    try:
        return os.path.samefile(source, destination)
    except OSError:
        return _path_key(source) == _path_key(destination)


def _is_within(path, parent):
    try:
        return os.path.commonpath([_path_key(path), _path_key(parent)]) == _path_key(parent)
    except ValueError:
        return False


def _walk_error(error):
    raise error


def _should_copy(source, destination):
    if _path_key(source) == _path_key(destination):
        return False
    try:
        destination_stat = os.stat(destination)
    except FileNotFoundError:
        return True
    return os.stat(source).st_mtime > destination_stat.st_mtime


def _same_contents(source, destination):
    return filecmp.cmp(source, destination, shallow=False)


def _is_file(path):
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except FileNotFoundError:
        return False


def _tools_database_retained(source, destination):
    if not _is_file(destination):
        return False
    if not _is_file(source):
        return True
    if _same_contents(source, destination):
        return False
    return not _should_copy(source, destination)


def copy_newer(source, destination):
    """
    Copy a folder over another, keeping the newer file of each pair.

    Only missing files and files whose source is newer are copied. The log and the configuration stay with the
    destination, and the temporary downloads in the subfolders of a top-level 'update' folder are skipped. The newest
    tools database wins; a different destination database is kept only when the source one is missing or not newer.

    :param source:      the folder to copy from
    :param destination: the folder to copy to
    :return:            True when a different destination tools.sqlite3 was kept because the source one was missing
                        or not newer
    """
    source = os.path.abspath(os.fspath(source))
    destination = os.path.abspath(os.fspath(destination))
    if _same_folder(source, destination):
        return False

    database_source = os.path.join(source, _TOOLS_DATABASE)
    database_destination = os.path.join(destination, _TOOLS_DATABASE)

    os.makedirs(destination, exist_ok=True)
    destination_key = _path_key(destination)
    for current, directories, files in os.walk(source, onerror=_walk_error):
        relative = os.path.relpath(current, source)
        parts = [] if relative == os.curdir else relative.split(os.sep)

        kept = []
        for name in directories:
            if parts and parts[0].casefold() == _UPDATE_DIR:
                continue
            if _is_within(os.path.join(current, name), destination_key):
                continue
            kept.append(name)
        directories[:] = kept

        target_dir = os.path.join(destination, *parts) if parts else destination
        os.makedirs(target_dir, exist_ok=True)
        for name in files:
            relative_parts = parts + [name]
            if name.casefold() in _SKIP_FILE_NAMES:
                continue
            source_path = os.path.join(current, name)
            target_path = os.path.join(destination, *relative_parts)
            if _should_copy(source_path, target_path):
                shutil.copy2(source_path, target_path)

    return _tools_database_retained(database_source, database_destination)
