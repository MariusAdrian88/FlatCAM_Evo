"""Read local CAM catalogs and scope project-option overrides to one automation client."""

import json
import os
from math import isfinite

from appCommon.machine_profile.profile import list_profiles, resolve_profiles_folder
from appDatabase import load_tools_database
from appPreProcessor import AppPreProcTools, PreProc


TOOLS = {}
PERMISSIONS = {}
TEXT = dict(type='string', minLength=1, maxLength=128)
PAGE = dict(query=TEXT, limit=dict(type='integer', minimum=1, maximum=100),
            offset=dict(type='integer', minimum=0, maximum=1000000))
WRITABLE = dict(tools_iso_passes=dict(type='integer', minimum=1, maximum=100),
                tools_iso_overlap=dict(type='number', minimum=0, maximum=99.99))
OPTIONS = dict(WRITABLE, gerber_solid=dict(type='boolean'), gerber_multicolored=dict(type='boolean'),
               excellon_solid=dict(type='boolean'), geometry_circle_steps=dict(type='integer', minimum=1,
                                                                              maximum=100000))
KEY = dict(type='string', enum=list(WRITABLE))


def _tool(action, description, required=(), permission='inspect', **properties):
    name = 'flatcam_' + action
    schema = dict(type='object', properties=properties, required=list(required), additionalProperties=False)
    TOOLS[name] = dict(name=name, description=description, inputSchema=schema)
    PERMISSIONS[name] = permission


_tool('list_tools', 'List database cutters in project units. Query filters names.', **PAGE)
_tool('find_tools', 'Find database cutters by name substring or diameter in project units, including tolerances.',
      diameter=dict(type='number', minimum=1e-12, maximum=1000000), **PAGE)
_tool('get_tool', 'Read a database cutter by its string ID.', ('id',), id=TEXT)
_tool('list_preprocessors', 'List registered preprocessors by name.', **PAGE)
_tool('describe_preprocessor', 'Read the registered preprocessor family without running it.', ('name',), name=TEXT)
_tool('list_machine_profiles', 'List saved machine profiles without contacting hardware.', **PAGE)
_tool('get_machine_profile', 'Read saved machine dimensions and limits (mm).', ('name',), name=TEXT)
_tool('list_preferences', 'List safe CAM options and their effective session values. Query filters keys.', **PAGE)
_tool('get_preference', 'Read one safe CAM option.', ('key',), key=dict(type='string', enum=list(OPTIONS)))
_tool('override_preference', 'Override isolation passes (integer 1–100) or overlap (0–99.99 percent) for this '
      'automation session only.', ('key', 'value'), 'settings', key=KEY, value=dict(type='number'))
_tool('reset_preferences', 'Remove one session override or all if key is omitted.', permission='settings', key=KEY)
_tool('select_machine_profile', 'Select an exact saved profile while disconnected, after local approval.',
      ('name',), 'settings', name=TEXT)
_tool('application_version', 'Read the running application version.')
_tool('application_paths', 'Discover the application data and saved machine profile folders only.')
_tool('discover_options', 'Discover the allowlisted CAM options and their types; no arbitrary configuration.')
_tool('get_path', 'Read global_tcl_path, the native Tcl file lookup folder. Does not run Tcl.')
_tool('set_path', 'Set the native Tcl file lookup folder after local approval. Existing absolute local folders '
      'only; no directory creation, scripts or evaluation.', ('path',), 'settings',
      path=dict(type='string', minLength=1, maxLength=4096))
for action in ('save_sys', 'save', 'use_project_settings_as_preferences'):
    _tool(action, 'Persist Preferences through the native manager after local approval. Requires settings and '
          'save_file. Refuses pending Preferences edits; never stores MCP grants. ' +
          ('Copies current project settings to Preferences.' if action == 'use_project_settings_as_preferences'
           else 'Saves existing Preferences, not session overrides.'), permission='settings')
_tool('list_aperture_library', 'Read plain C/R/O aperture presets from the native tool library. Dimensions retain '
      'their stored units. Query filters D-code numbers; no macros or geometry.', **PAGE)
_tool('clear_recent', 'Clear application recent files or projects after local approval; does not delete files.',
      ('kind',), 'settings', kind=dict(type='string', enum=['files', 'projects']))
for action in ('import', 'export'):
    _tool(action + '_preferences', 'After local approval, %s safe JSON session preferences only. '
          'Requires settings and %s_file permission. Absolute local .json path; never overwrites. '
          'Only isolation passes and overlap are transferable.' % (action, 'read' if action == 'import' else 'save'),
          ('path',), 'settings', path=dict(type='string', minLength=1, maxLength=4096))


def _validate(value, spec):
    kind = spec['type']
    if kind == 'string':
        valid = isinstance(value, str) and 0 < len(value) <= spec.get('maxLength', 128) and value.strip()
    elif kind == 'boolean':
        valid = type(value) is bool
    else:
        valid = type(value) is int or (kind == 'number' and type(value) is float and isfinite(value))
        if valid and 'minimum' in spec:
            valid = spec['minimum'] <= value <= spec['maximum']
    if not valid or ('enum' in spec and value not in spec['enum']):
        raise ValueError('Invalid or unsupported setting or catalog value.')


def close(client):
    client.settings_overrides = {}


def _page(args, field, rows):
    query = args.get('query', '').casefold()
    matches = [row for row in rows if query in row['name'].casefold()]
    start = args.get('offset', 0)
    return dict(status='ok', total=len(matches), **{field: matches[start:start + args.get('limit', 50)]})


def _preferences(client, name, args):
    options = client.app.options
    overrides = getattr(client, 'settings_overrides', {})
    key = args.get('key')
    if name == 'flatcam_reset_preferences':
        if key is None:
            close(client)
        else:
            overrides.pop(key, None)
        return dict(status='ok')
    if key is not None and key not in options:
        raise ValueError('Preference unavailable.')
    if name == 'flatcam_override_preference':
        from appMCP.Gerber import ArgumentError, explain_parameter

        problem = explain_parameter(args['value'], WRITABLE[key], 'value')
        if problem:
            raise ArgumentError(problem)
        client.settings_overrides = dict(overrides, **{key: args['value']})
        overrides = client.settings_overrides

    def row(option):
        value = overrides.get(option, options[option])
        _validate(value, OPTIONS[option])
        return dict(name=option, value=value, writable=option in WRITABLE, overridden=option in overrides)

    if key is not None:
        return dict(status='ok', **row(key))
    return _page(args, 'preferences', (row(option) for option in OPTIONS if option in options))


def _cutters(app, name, args):
    if name == 'flatcam_find_tools' and not ('diameter' in args or 'query' in args):
        raise ValueError('Supply diameter or query.')
    units = app.options['units']
    records = load_tools_database(app.tools_database_path(), app.options, units=units, diameter=args.get('diameter'))

    def row(tool_id):
        tool = records[tool_id]
        data = tool['data']
        return dict(id=tool_id, name=tool['name'], diameter=tool['tooldia'], target=data['tool_target'],
                    tol_min=data['tol_min'], tol_max=data['tol_max'])

    if 'id' in args:
        if args['id'] not in records:
            raise ValueError('Unknown cutter.')
        return dict(status='ok', units=units, tool=row(args['id']))
    return dict(_page(args, 'tools', (row(i) for i in sorted(records, key=int))), units=units)


def _profiles(app, args):
    folder = app.options.get('global_machine_profiles_folder') or ''
    profiles = list_profiles(resolve_profiles_folder(folder, '' if folder else app.data_path))
    if 'name' not in args:
        return _page(args, 'profiles', (dict(name=p.name) for p in profiles))
    for profile in profiles:
        if profile.name == args['name']:
            result = dict(name=profile.name)
            for key in ('bed_x', 'bed_y', 'z_travel', 'feed_xy_max', 'feed_z_max', 'rapid_max',
                        'rpm_min', 'rpm_max', 'cut_depth_max'):
                value = getattr(profile, key)
                if value is not None:
                    _validate(value, dict(type='number'))
                    result[key] = value
            return dict(status='ok', profile=result)
    raise ValueError('Unknown machine profile.')


def _transfer_path(value):
    from appMCP.Files import _path
    path = _path(value)
    if path.suffix.lower() != '.json' or os.path.normcase(os.path.realpath(path)) != os.path.normcase(str(path)):
        raise ValueError('Expected a local JSON path without links.')
    if not path.parent.is_dir():
        raise ValueError('Destination folder does not exist.')
    return path


def _transfer_values(data, options):
    if not isinstance(data, dict) or not data or data.keys() - WRITABLE.keys():
        raise ValueError('Only safe isolation session preferences may be imported.')
    for key, value in data.items():
        if key not in options:
            raise ValueError('Preference unavailable.')
        _validate(value, WRITABLE[key])
    return data


def _folder(value):
    from appMCP.Files import _path
    path = _path(value)
    if not path.is_dir() or os.path.normcase(os.path.realpath(path)) != os.path.normcase(str(path)):
        raise ValueError('Expected an existing local folder without links.')
    return str(path)


def _native_settings(client, name, args):
    from appMCP import Projects
    app = client.app
    persistence = name != 'flatcam_set_path'
    permissions = ['inspect', 'settings'] + (['save_file'] if persistence else [])
    folder = None

    def check():
        for permission in permissions:
            client.require(permission)
        if app.preferencesUiManager.has_pending_edits():
            raise ValueError('Apply or discard pending Preferences edits first.')

    check()
    if not persistence:
        folder = _folder(args['path'])

    def perform():
        check()
        if folder is not None:
            _folder(folder)
            # Native set_path uses a typed Tcl cd call, never eval or a command string.
            app.shell.tcl.call('cd', folder)
            app.options['global_tcl_path'] = folder
        else:
            manager = app.preferencesUiManager
            # The manager copies project keys only; automation grants stay on the runner.
            result = (manager.use_project_settings() if name == 'flatcam_use_project_settings_as_preferences'
                      else manager.save_defaults())
            if result is False:
                raise ValueError('Preferences could not be saved.')
        return dict(status='ok')

    if folder is not None:
        text = 'Set Tcl file lookup folder:\n' + folder
    elif name == 'flatcam_use_project_settings_as_preferences':
        text = 'Replace Preferences with current project settings and save?'
    else:
        text = 'Save existing Preferences?'
    return Projects._confirm(client, app.projects.active, permissions, text, perform, name, args)


def _approved(client, name, args):
    from appMCP import Projects
    app = client.app
    permissions = ['inspect', 'settings']
    for permission in permissions:
        client.require(permission)
    path = None
    payload = None
    if name in ('flatcam_import_preferences', 'flatcam_export_preferences'):
        importing = name == 'flatcam_import_preferences'
        permissions.append('read_file' if importing else 'save_file')
        client.require(permissions[-1])
        path = _transfer_path(args['path'])
        if importing:
            if not path.is_file() or path.stat().st_size > 16384:
                raise ValueError('Expected a small safe preference JSON file.')
            payload = path.read_bytes()
            values = _transfer_values(json.loads(payload), app.options)
        else:
            if os.path.lexists(path):
                raise ValueError('Preference exports never overwrite existing files.')
            overrides = getattr(client, 'settings_overrides', {})
            values = _transfer_values({key: overrides.get(key, app.options[key])
                                       for key in WRITABLE if key in app.options}, app.options)
            payload = json.dumps(values, separators=(',', ':'), allow_nan=False)
    if name == 'flatcam_select_machine_profile':
        _profiles(app, args)  # Match an existing name, never a path or expression.

    def check():
        for permission in permissions:
            client.require(permission)
        sender = getattr(app, 'grbl_sender_tool', None)
        if sender is not None and sender.machine_connected():
            raise ValueError('Disconnect the machine before changing settings.')

    def perform():
        check()
        if path is not None:
            _transfer_path(str(path))
            if importing:
                if path.stat().st_size > 16384 or path.read_bytes() != payload:
                    raise ValueError('Preferences changed during confirmation.')
                _transfer_values(values, app.options)
                client.settings_overrides = dict(getattr(client, 'settings_overrides', {}), **values)
            else:
                # Exclusive creation also rejects a destination created during approval.
                with path.open('x', encoding='utf-8') as stream:
                    stream.write(payload)
        elif name == 'flatcam_select_machine_profile':
            from appGUI.machine_profile_ui import on_selector_changed, refresh_profile_selector
            _profiles(app, args)
            on_selector_changed(app, args['name'])
            refresh_profile_selector(app)
        else:
            attribute = 'recent' if args['kind'] == 'files' else 'recent_projects'
            setattr(app, attribute, [])
            app.flush_recent_items()
        return dict(status='ok')

    check()
    detail = str(path) if path is not None else args.get('name', args.get('kind', ''))
    return Projects._confirm(client, app.projects.active, permissions,
                             '%s\n%s' % (name.removeprefix('flatcam_'), detail), perform, name, args)


def dispatch(client, name, args):
    if name not in TOOLS or not isinstance(args, dict):
        raise ValueError('Unknown settings tool or invalid arguments.')
    schema = TOOLS[name]['inputSchema']
    fields = schema['properties']
    if args.keys() - fields.keys() or not set(schema['required']) <= args.keys():
        raise ValueError('Unexpected or missing arguments.')
    for key, value in args.items():
        _validate(value, fields[key])
    app = client.app
    if name in ('flatcam_set_path', 'flatcam_save_sys', 'flatcam_save',
                'flatcam_use_project_settings_as_preferences'):
        return _native_settings(client, name, args)
    if name == 'flatcam_get_path':
        client.require('inspect')
        return dict(status='ok', path=app.options.get('global_tcl_path', ''))
    if name == 'flatcam_list_aperture_library':
        from appCommon.ToolDatabase import read_apertures
        client.require('inspect')
        records = read_apertures(app.tools_database_path())
        return _page(args, 'apertures', (dict(name=str(code), **record) for code, record in records.items()))
    if name in ('flatcam_select_machine_profile', 'flatcam_import_preferences',
                'flatcam_export_preferences', 'flatcam_clear_recent'):
        return _approved(client, name, args)
    if name == 'flatcam_application_version':
        return dict(status='ok', version=str(app.version))
    if name == 'flatcam_application_paths':
        folder = app.options.get('global_machine_profiles_folder') or ''
        return dict(status='ok', paths=dict(data=app.data_path,
                    machine_profiles=resolve_profiles_folder(folder, '' if folder else app.data_path)))
    if name == 'flatcam_discover_options':
        return dict(status='ok', options=[dict(name=key, schema=spec, writable=key in WRITABLE)
                                         for key, spec in OPTIONS.items()])
    if 'preference' in name:
        return _preferences(client, name, args)
    if 'preprocessor' in name:
        if 'name' not in args:
            return _page(args, 'preprocessors', (dict(name=n) for n in sorted(app.preprocessors)))
        processor = app.preprocessors.get(args['name'])
        if processor is None:
            raise ValueError('Unknown preprocessor.')
        family = 'custom'
        if isinstance(processor, PreProc):
            family = 'cnc'
        elif isinstance(processor, AppPreProcTools):
            family = 'tool'
        return dict(status='ok', name=args['name'], family=family)
    try:
        if 'machine_profile' in name:
            return _profiles(app, args)
        return _cutters(app, name, args)
    except Exception:
        raise ValueError('Unable to read the requested catalog entry.') from None
