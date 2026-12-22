"""The texts that add FlatCAM to the MCP settings of an AI client."""

import builtins
import gettext
import json
import os
import sys

from appCommon.DataPath import DATA_PATH_ENV, data_path_from_env

if '_' not in builtins.__dict__:
    _ = gettext.gettext

SERVER_NAME = 'flatcam'

# Codex stops a tool after 60 s by default, which is as short as the approval time limit
CODEX_TOOL_TIMEOUT = 600

# in a double-quoted argument, PowerShell, cmd or a Unix shell reads one of these as something else
SHELL_UNSAFE = ('"', '\u201c', '\u201d', '\u201e', '$', '`', '%', '!', '\\\\', '\r', '\n')

CLIENTS = [
    ('any', _('Any client')),
    ('opencode', 'OpenCode (version 2)'),
    ('codex', 'Codex'),
    ('claude', 'Claude Code'),
    ('windsurf', 'Windsurf'),
    ('antigravity', 'Antigravity'),
    ('http', _('Direct HTTP')),
]


def bridge_command():
    """
    The command (list) that an AI client starts to reach this installation.
    """
    if not getattr(sys, 'frozen', False):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return [sys.executable, os.path.join(root, 'flatcam.py'), '--mcp']
    if sys.platform == 'win32':
        # FlatCAM.exe has no console: the client talks to the console executable
        return [os.path.join(os.path.dirname(sys.executable), 'FlatCAM-cli.exe'), '--mcp']
    # an AppImage runs from a temporary mount: start the .AppImage file itself
    image = os.environ.get('APPIMAGE') if sys.platform.startswith('linux') else None
    if image and os.path.isfile(image):
        return [os.path.abspath(image), '--mcp']
    return [sys.executable, '--mcp']


def _environment():
    path = data_path_from_env()
    return {DATA_PATH_ENV: path} if path else {}


def _json(data):
    return json.dumps(data, indent=2, ensure_ascii=False)


def _servers_json():
    command, *args = bridge_command()
    entry = {'command': command, 'args': args}
    env = _environment()
    if env:
        entry['env'] = env
    return _json({'mcpServers': {SERVER_NAME: entry}})


def _any_text():
    command, *args = bridge_command()
    lines = [
        _('Command: %s') % command,
        _('Arguments: %s') % ' '.join('"%s"' % arg if ' ' in arg else arg for arg in args),
    ]
    lines += [_('Environment variable: %s') % ('%s=%s' % item) for item in _environment().items()]
    return '\n'.join(lines) + '\n\n' + _servers_json()


def _opencode_text():
    entry = {'type': 'local', 'command': bridge_command(), 'codemode': False}
    env = _environment()
    if env:
        entry['environment'] = env
    return _json({'$schema': 'https://opencode.ai/config.json', 'mcp': {'servers': {SERVER_NAME: entry}}})


def _codex_text():
    def value(data):
        # a JSON string or list of strings is also valid TOML
        return json.dumps(data, ensure_ascii=False)

    command, *args = bridge_command()
    lines = [
        '[mcp_servers.%s]' % SERVER_NAME,
        'command = %s' % value(command),
        'args = %s' % value(args),
        'tool_timeout_sec = %d' % CODEX_TOOL_TIMEOUT,
    ]
    env = _environment()
    if env:
        lines += ['', '[mcp_servers.%s.env]' % SERVER_NAME]
        lines += ['%s = %s' % (name, value(data)) for name, data in env.items()]
    return '\n'.join(lines)


def _claude_command():
    """
    The 'claude mcp add' line, or None when a path cannot be written the same way for every shell.
    """
    command = bridge_command()
    env = ['%s=%s' % item for item in _environment().items()]
    # a backslash before the closing quote would escape it
    if any(text.endswith('\\') or any(bad in text for bad in SHELL_UNSAFE) for text in command + env):
        return None
    words = ['claude', 'mcp', 'add', '--scope', 'user']
    for item in env:
        words += ['--env', '"%s"' % item]
    # '--transport' ends the list of '--env'; "--" is quoted because PowerShell removes a bare one before a script
    words += ['--transport', 'stdio', SERVER_NAME, '"--"']
    return ' '.join(words + ['"%s"' % part for part in command])


def _http_text(url, token):
    if not url or not token:
        raise ValueError('Direct HTTP needs the url and the token of the running server')
    entry = {'type': 'http', 'url': url, 'headers': {'Authorization': 'Bearer ' + token}}
    return _json({'mcpServers': {SERVER_NAME: entry}})


def client_setup(client, url=None, token=None):
    """
    The text to copy into an AI client.

    :param client:  a key of CLIENTS
    :param url:     the url of the running server; used only by 'http'
    :param token:   the token of the running server; used only by 'http'
    """
    if client == 'http':
        return _http_text(url, token)
    if client == 'claude':
        return _claude_command() or _servers_json()
    builders = {'any': _any_text, 'opencode': _opencode_text, 'codex': _codex_text,
                'windsurf': _servers_json, 'antigravity': _servers_json}
    return builders[client]()


def config_place(client):
    """
    One line that says where the text of client_setup() goes.
    """
    keep = ' ' + _('If the file has other servers, add only the "flatcam" part.')
    if client == 'claude':
        if _claude_command():
            return _('Run this command once in a terminal.')
        return _('Add this under "mcpServers" in the file .claude.json in your user folder.') + keep
    places = {
        'any': _('In the MCP server settings of your AI client.'),
        'opencode': _('In the file .config/opencode/opencode.json in your user folder.'),
        'codex': _('At the end of the file .codex/config.toml in your user folder.'),
        'windsurf': _('In the file mcp_config.json that "Open MCP config file" in Cascade opens.'),
        'antigravity': _('In the file .gemini/config/mcp_config.json in your user folder.'),
        'http': _('In the MCP settings of a client that connects by HTTP. Some clients name "url" as "serverUrl".'),
    }
    # Codex takes its part at the end of the file, so nothing there is replaced
    return places[client] if client == 'codex' else places[client] + keep
