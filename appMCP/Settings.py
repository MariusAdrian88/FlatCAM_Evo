"""Read local CAM catalogs and scope project-option overrides to one automation client."""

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


def _validate(value, spec):
    kind = spec['type']
    if kind == 'string':
        valid = isinstance(value, str) and 0 < len(value) <= 128 and value.strip()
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
        _validate(args['value'], WRITABLE[key])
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
