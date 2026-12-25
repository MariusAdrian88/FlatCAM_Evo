"""Run the menu tools of Menu.py: repair the arguments, call the native tools and word the results and errors."""
import json
import re
from concurrent.futures import Future
from difflib import get_close_matches
from time import monotonic
from types import SimpleNamespace

from appAutomation import ObjectShapes
from appAutomation.Automation import operation_permissions
from appHandlers.appHistory import history_of
from appMCP import Machine, Menu
from appMCP.Workflows import Prepared
from appMCP.Gerber import (ArgumentError, BY_KIND, PERMISSION_LABELS, PROJECT_HANDLERS, SERVICES, TOOLS,
                           explain_parameter)
from appObjects.ProjectContext import unique_name

KIND_WORDS = dict(gerber='Gerber', excellon='Excellon', geometry='Geometry', cncjob='CNC job', script='script',
                  document='document')
NESTED = ('settings', 'parameters', 'options', 'properties')
NOTES_KEY = 'global_automation_ai_instructions'
BUSY_LIMIT_S = 10
PAGE_ROWS = 20
# the lists of a change that only name things, so they can be cut
REFERENCES = ('created', 'names', 'objects', 'refs', 'shapes', 'removed', 'changed', 'selection')
# the lists that a read can have beside its paged list, with the key of their count when they are cut
BESIDE = (('names', 'name_count'), ('warnings', 'warning_count'), ('reasons', 'reason_count'))
# the keys of a result whose numbers are lengths or areas
ROUNDED = frozenset(('area at bounds box center clearance coordinates diameter distance dx dy height length minimum '
                     'origin point points position size width x y').split())

# action -> preference of the tool diameter
DIA_PREFERENCES = dict(isolate='tools_iso_tooldia', clear_copper='tools_ncc_tools', paint='tools_paint_tooldia',
                       cutout='tools_cutout_tooldia', drill_mill='tools_mill_tooldia', slot_mill='tools_mill_tooldia')
# the suffix of an output name, where it is not the action
SUFFIX = dict(isolate='iso', clear_copper='ncc')
MAKES_GEOMETRY = ('isolate', 'clear_copper', 'paint', 'cutout', 'follow', 'drill_mill', 'slot_mill')

# the fields of the native transform and layout tools that each action uses; True is required
ACTION_FIELDS = {
    'move': dict(dx=True, dy=True), 'center_at': dict(x=True, y=True),
    'rotate': dict(angle=True, pivot=False, x=False, y=False), 'mirror': dict(axis=True, pivot=False),
    'scale': dict(sx=True, sy=True, pivot=False), 'skew': dict(ax=True, ay=True, pivot=False),
    'align': dict(edge=True), 'distribute': dict(axis=True, spacing=False),
    'show': {}, 'hide': {}, 'show_only': {}, 'show_previous': {},
}
# the optional arguments that the short signature shows
COMMON = dict(isolate='dia passes overlap strategy', clear_copper='dia overlap method margin',
              paint='dia overlap method', cutout='dia margin gaps gapsize', generate='cut_z spindle_rpm feedrate_xy')

# how a shape action names its shapes in place of the native 'id' / 'ids'
SELECTORS = 'at|ref|refs'
FIND_FIELDS = ('at', 'area', 'aperture', 'diameter')
HINTS = {
    'find': 'List the parts with their ref, kind, position and size.',
    'delete': 'Delete the parts at a point or with these refs.',
    'steps': 'Run many shape actions on 1 object, with 1 undo step.',
    'undo': 'Undo the last change that you made.',
    'redo': 'Redo the change that you undid.',
    'check_shapes': 'Find wrong or open contours and duplicates.',
    'check_overlap': 'Find parts that overlap the parts in args.against.',
    'check_gap': 'Find parts closer than args.minimum to the parts in args.against.',
    'resize': 'Change the size of pads, holes or circles.',
    'buffer': 'Grow (distance > 0) or shrink parts.',
}
NOT_A_STEP = ('undo', 'redo', 'steps')
# the actions whose 'objects' can be left out
OPTIONAL_TARGETS = ('capture', 'show_previous')
# target of feeds_speeds -> the arguments that it needs
FEEDS_INPUTS = dict(feed='diameter flutes rpm chip_load', chip='diameter flutes rpm feed',
                    rpm_feed='diameter flutes chip_load feed', surface='diameter rpm',
                    rpm_surface='diameter surface')

_NUMBER_TEXT = re.compile(r'\s*([+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+)(?:e[+-]?\d{1,3})?)\s*'
                          r'(mm/min|in/min|inch/min|mm|inches|inch|in|mils?|um|\u00b5m|\u03bcm)?\s*', re.I)
UNIT_NAMES = {'inch': 'in', 'inches': 'in', 'mils': 'mil', '\u00b5m': 'um', '\u03bcm': 'um', 'inch/min': 'in/min'}
MM = dict(mm=1.0, um=0.001, mil=0.0254)
MM['in'] = 25.4
# the arguments that are lengths, and so can take a unit
LENGTHS = frozenset((
    'area at bounds box center chip_load clearance cut_depth cut_tolerance cut_z cutz depth_per_pass dia diameter '
    'distance drills dx dy end gapsize grid_x grid_y half_length height iso_tooldia length magnet margin '
    'measurements milled_dias min_width minimum module_size new_diameter offset offsets origin overz point points '
    'polygon position positions radius rest_offset ring simplification simplify single slots spacing_columns '
    'spacing_rows start step_mm thickness tip_diameter tolerance tool_diameter tooldia travel_z vertex '
    'voronoi_spacing vtipdia width x x_pitch y y_pitch').split())
# as a single number these are angles
ANGLES = ('start', 'stop', 'end')
# (action, argument): an area, in square units
AREAS = (('delete_by_size', 'area'), ('milled_check', 'sliver_area'))
# these are in microns, also without a unit
MICRONS = (('etch_compensate', 'thickness'), ('etch_compensate', 'offset'), ('plating', 'growth'))
FEEDS = ('feed', 'feedrate_xy', 'feedrate_z', 'feedrate_rapid')
# the tools without 'units' that take their lengths in the units of the named objects
SOURCE_UNITS = ('flatcam_generate_gcode', 'flatcam_milled_check')
UNITS_CHANGERS = ('project_convert_units', 'project_open', 'project_new', 'project_activate',
                  'project_restore_checkpoint', 'project_close')


def _short(value):
    """Input of the client for an answer: a long text is cut."""
    text = str(value)
    return text if len(text) <= 60 else text[:60] + '...'


def native_tool(name):
    return SERVICES[name].TOOLS[name] if name in SERVICES else TOOLS[name]


def _properties(native):
    return native_tool(native)['inputSchema']['properties']


def _matches(name, tool=None):
    """[(menu tool, action)] of the action name; 'tool.action' or the tool names 1 of them."""
    if '.' in name:
        tool, name = name.split('.', 1)
    return [(menu, name) for menu, group in Menu.GROUPS.items()
            if name in group['actions'] and tool in (None, menu)]


def _nested(properties):
    return [key for key in NESTED if key in properties and 'properties' in properties[key]]


def _target_key(native):
    properties = _properties(native)
    if native == 'flatcam_machine_start':
        return 'job'
    return 'names' if 'names' in properties else 'name' if 'name' in properties else None


# ------------------------------------------------------------------------------------------------- signatures
def _type(schema):
    if 'enum' in schema:
        return '|'.join(str(item) for item in schema['enum'])
    kind = schema.get('type')
    if isinstance(kind, list):
        return '|'.join(_type(dict(schema, type=item)) for item in kind if item != 'null')
    if kind == 'array':
        items = schema.get('items', {})
        if items.get('type') == 'number' and schema.get('minItems') == schema.get('maxItems'):
            count = schema.get('minItems')
            if count == 2:
                return '[x,y]'
            if count == 3:
                return '[x,y,z]'
            if count == 4:
                return '[xmin,ymin,xmax,ymax]'
        return '[%s]' % _type(items)
    if kind == 'object' and 'properties' in schema:
        return '{%s}' % ','.join(schema['properties'])
    return dict(number='num', integer='int', string='str', boolean='bool', object='{}').get(kind, 'value')


def _fields(action, native):
    """[(name, type text, required)] of the arguments that the menu takes for the action."""
    schema = native_tool(native)['inputSchema']
    properties = schema['properties']
    required = schema.get('required', ())
    result = []
    target = _target_key(native)
    if target and action != 'show_previous':
        needed = action not in OPTIONAL_TARGETS if target == 'names' else target in required
        result.append(('objects', None, needed))
    fields = ACTION_FIELDS.get(action)
    for key, value in properties.items():
        if key in (target, 'selected', 'units', 'outnames', 'outname', 'preview', 'operation', 'action') \
                and not (key == 'units' and action == 'units') \
                and not (key == 'action' and action in ('view', 'select')):
            continue
        if fields is not None:
            if key in fields:
                result.append((key, _type(value), fields[key]))
            continue
        if key in NESTED and 'properties' in value:
            for name, field in value['properties'].items():
                if name == 'tooldia' and action in DIA_PREFERENCES:
                    name = 'dia'
                optional = name == 'dia' and action in DIA_PREFERENCES
                result.append((name, _type(field), name in _required_names(value) and not optional))
            continue
        result.append((key, _type(value), key in required and not (key == 'action' and action == 'select')))
    return result


def _required_names(schema):
    return ['dia' if key == 'tooldia' else key for key in schema.get('required', ())]


def _shape_fields(action, kind):
    if action == 'find':
        names = FIND_FIELDS if kind == 'gerber' else ('at', 'area', 'diameter') if kind == 'excellon' \
            else ('at', 'area')
        types = dict(at='[x,y]', area='[xmin,ymin,xmax,ymax]', aperture='str', diameter='num')
        return [('objects', None, True)] + [(name, types[name], False) for name in names]
    result = [('objects', None, True)]
    schema = _shape_schema(kind, Menu.SHAPE_OPS[action][kind][0])
    required = schema.get('required', ())
    for key, value in schema.get('properties', {}).items():
        if key in ('id', 'ids'):
            result.append((SELECTORS, None, action != 'check_shapes'))
        elif key in ('minimum', 'against', 'exclude') and key not in required:
            continue
        else:
            optional = key == 'join_style' or (key == 'origin' and action in ('rotate', 'mirror', 'scale'))
            result.append((key, _type(value), key in required and not optional))
    if kind == 'gerber' and action in ('resize', 'add_pad'):
        result = [(name, text, required_ or name == 'diameter') for name, text, required_ in result]
    return result


def _shape_schema(kind, op):
    if op in ('get_shapes', 'diagnostics') and kind != 'gerber':
        if op == 'diagnostics':
            return dict(type='object', additionalProperties=False,
                        properties=dict(tolerance=dict(type='number', minimum=0)))
        return ObjectShapes.GET_SHAPES_SCHEMAS[kind]
    return BY_KIND[kind][kind + '_' + op]['inputSchema']['properties'].get(
        'params', dict(type='object', additionalProperties=False, properties={}))


def _format(action, fields, short):
    if short and len(fields) > 6:
        common = COMMON.get(action, '').split()
        required = [field for field in fields if field[2] or field[0] == 'objects']
        rest = [field for field in fields if field not in required]
        rest.sort(key=lambda field: common.index(field[0]) if field[0] in common else len(common))
        fields = required + rest[:max(len(common), 6 - len(required))]
        fields.append(('...', None, True))
    words = []
    for name, text, required in fields:
        word = name if required else name + '?'
        words.append(word if text is None else '%s:%s' % (word, text))
    return '%s(%s)' % (action, ', '.join(words))


def signature(name, short=True):
    """The arguments of a menu action, for example isolate(objects, dia?:[num], passes?:int)."""
    texts = []
    for tool, action in _matches(name):
        if tool == 'flatcam_shapes':
            if action == 'steps':
                texts.append('steps(objects, steps:[{action,args}])')
                continue
            kinds = Menu.SHAPES[action]
            variants = {}
            for kind in kinds:
                variants.setdefault(_format(action, _shape_fields(action, kind), False), []).append(kind)
            if len(variants) == 1:
                texts.extend(variants)
            else:
                texts.extend('%s: %s' % ('/'.join(KIND_WORDS[k] for k in group), text)
                             for text, group in variants.items())
            continue
        native = Menu.GROUPS[tool]['actions'][action]
        if native is None:
            texts.append('%s()' % action)
        elif action in ('run_workflow', 'check_workflow'):
            texts.append('%s(steps:[{tool,action,objects,args}]%s)'
                         % (action, ', pause_after?:int' if action == 'run_workflow' else ''))
        else:
            texts.append(_format(action, _fields(action, native), short))
    return ' | '.join(texts)


# ------------------------------------------------------------------------------------------------- repairs
def _as_number(text):
    match = _NUMBER_TEXT.fullmatch(text) if len(text) <= 60 else None
    # 1,000 can be one thousand: a decimal comma with 3 digits after it is not clear
    if match is None or re.fullmatch(r'[+-]?[1-9]\d*,\d{3}', match.group(1)):
        return None
    unit = match.group(2) and match.group(2).lower()
    return float(match.group(1).replace(',', '.')), UNIT_NAMES.get(unit, unit)


class _Units:
    """The units of 1 call: a bare length is in source, the native tool gets target."""

    def __init__(self, action, source, target):
        self.action, self.source, self.target = action, source, target
        # a unit came with a value / the router treated a value as a length or a feed
        self.named = self.measured = False
        # a value depends on the units of the project / a number in microns came without a unit
        self.relative = False
        self.bare_micron = None

    def measure(self, path, kind, listed):
        """'length', 'area', 'feed', 'micron' or None: what a number of this argument measures."""
        if (self.action, path) in MICRONS:
            return 'micron'
        if path in FEEDS:
            return 'feed'
        if (self.action, path) in AREAS:
            return 'area' if kind == 'number' else None
        if kind != 'number' or path not in LENGTHS or path in ANGLES and not listed:
            return None
        return 'length'

    def apply(self, value, unit, path, kind, listed):
        measure = self.measure(path, kind, listed)
        self.named = self.named or unit is not None
        if measure is None:
            if unit:
                raise ArgumentError('%s: takes no unit. Give only the number, for example 2.' % path)
            return value
        self.measured = True
        if unit and measure == 'area':
            raise ArgumentError('%s: takes no unit. Give only the number, for example 2.' % path)
        if unit and unit.endswith('/min') != (measure == 'feed'):
            raise ArgumentError('%s: give %s.' % (path, 'mm/min or in/min, for example "100 mm/min"'
                                                  if measure == 'feed' else 'a length, for example "0.2 mm"'))
        source, target = unit.partition('/')[0] if unit else self.source, self.target
        if measure == 'micron':
            source, target = unit or 'um', 'um'
            self.bare_micron = None if unit else path
        else:
            self.relative = True
        if source == target or type(value) not in (int, float):
            return value
        try:
            return round(value * (MM[source] / MM[target]) ** 2, 9) if measure == 'area' \
                else round(value * MM[source] / MM[target], 9)
        except OverflowError:
            return value


def _coerce(value, schema, path, units=None, listed=False):
    """Repair the form of a value. With units, a length gets the units of the call."""
    kind = schema.get('type')
    choices = schema.get('enum')
    if choices and isinstance(value, str) and value not in choices:
        matches = [item for item in choices if str(item).casefold() == value.strip().casefold()]
        return matches[0] if len(matches) == 1 else value
    if choices and value not in choices and type(value) is int and str(value) in choices:
        return str(value)
    if kind in ('number', 'integer'):
        unit = None
        if isinstance(value, str):
            parsed = _as_number(value)
            if parsed is None:
                raise ArgumentError('%s: "%s" is not a clear number. Give for example %s.'
                                    % (path, _short(value), '2' if kind == 'integer' else '0.2 or "0.2 mm"'))
            value, unit = parsed
        if units is not None:
            value = units.apply(value, unit, path, kind, listed)
        if kind == 'integer' and type(value) is float and value.is_integer():
            return int(value)
        return value
    if kind == 'boolean' and isinstance(value, str) and value.strip().lower() in ('true', 'false'):
        return value.strip().lower() == 'true'
    if kind == 'array':
        if not isinstance(value, list):
            if value is None or isinstance(value, dict) or schema.get('minItems', 0) > 1:
                return value
            value = [value]
        items = schema.get('items')
        return [_coerce(item, items, path, units, True) for item in value] if isinstance(items, dict) else value
    if kind == 'object' and isinstance(value, dict) and 'properties' in schema:
        fields = schema['properties']
        return {key: _coerce(item, fields[key], key, units) if key in fields else item
                for key, item in value.items()}
    return value


def _rename(args, old, *new):
    """Move args[old] to the names in new; the client cannot give both."""
    if old in args:
        if any(key in args for key in new):
            raise ArgumentError('%s: given twice.' % ('dia' if old == 'tooldia' else old))
        value = args.pop(old)
        for key in new:
            args[key] = value


def _split(args, old, first, second):
    if old not in args:
        return
    if first in args or second in args:
        raise ArgumentError('%s: given twice.' % old)
    value = args.pop(old)
    if not isinstance(value, list) or len(value) != 2:
        raise ArgumentError('%s: expected 2 numbers [x, y].' % old)
    args[first], args[second] = value


def _aliases(action, native, args, words):
    """Give the arguments their native names. 'words' gets native name -> the name that the client sent."""
    def rename(old, *new):
        if old in args:
            _rename(args, old, *new)
            words.update(dict.fromkeys(new, old))

    def split(old, first, second):
        if old in args:
            _split(args, old, first, second)
            words.update({first: old, second: old})

    properties = _properties(native)
    fields = set(properties)
    for key in _nested(properties):
        fields.update(properties[key]['properties'])
    if 'tooldia' in fields:
        rename('dia', 'tooldia')
        rename('diameter', 'tooldia')
    elif 'diameter' in fields and 'dia' not in fields:
        rename('dia', 'diameter')
    elif 'dia' in fields:
        rename('diameter', 'dia')
        rename('tooldia', 'dia')
    if 'spindle_rpm' in fields:
        rename('spindle_speed', 'spindle_rpm')
        rename('dia', 'tool_diameter')
    if 'path' in fields:
        rename('file', 'path')
        rename('filename', 'path')
    if action == 'find' and 'query' in fields:
        rename('pattern', 'query')
    if action == 'read' and 'count' in fields:
        rename('limit', 'count')
    if action == 'move':
        split('offset', 'dx', 'dy')
    elif action == 'center_at':
        for key in ('point', 'position', 'center'):
            split(key, 'x', 'y')
    elif action == 'scale':
        rename('factor', 'sx', 'sy')


def _sent_words(text, words):
    """An error with the parameter names that the client sent, else the names of the menu."""
    text = re.sub(r'\b(?:%s)\.' % '|'.join(NESTED), '', text)
    # 'given twice' names what the client sent already
    if text.endswith('given twice.'):
        return text
    words = dict(dict(tooldia='dia'), **words)
    # check() words 'tooldia' as 'dia' before
    if words['tooldia'] != 'dia':
        words['dia'] = words['tooldia']
    return re.sub(r'(?<![\w.])(%s)(?=[\[:])' % '|'.join(words), lambda match: words[match.group(1)], text)


def _jog_length(args):
    """step_mm is in mm: a value with a unit becomes mm; a bare number beside units in is not clear."""
    given = _given_units(args)
    args.pop('units', None)
    step = args.get('step_mm')
    parsed = _as_number(step) if isinstance(step, str) else None
    if parsed and parsed[1]:
        value, unit = parsed
        if unit.endswith('/min'):
            raise ArgumentError('step_mm: give a length, for example "0.2 mm".')
        args['step_mm'] = round(value * MM[unit], 9)
    elif given == 'in' and step is not None:
        raise ArgumentError('step_mm: is in mm. Give for example "0.1 in", or leave out units.')


def _project_units(client):
    return 'in' if str(client.app.app_units).lower().startswith('in') else 'mm'


def _names(client):
    return [obj.obj_options['name'] for obj in client.app.collection.get_list()]


def _listed(client):
    names = _names(client)
    if not names:
        return 'The project has no objects.'
    more = ' and %d more (flatcam_status lists all)' % (len(names) - 30) if len(names) > 30 else ''
    return 'Objects: %s%s.' % (', '.join(names[:30]), more)


def _pop_page(args, rows=PAGE_ROWS, most=100):
    """Take offset and limit out of the arguments of a read: (offset, limit). 'rows' is the default limit."""
    values = []
    for key, default, low, high in (('offset', 0, 0, None), ('limit', rows, 1, most)):
        value = args.pop(key, None)
        if value is None:
            value = default
        elif isinstance(value, str) and value.strip().isdecimal():
            value = int(value)
        if value is not None and (type(value) is not int or value < low or (high is not None and value > high)):
            raise ArgumentError('%s: expected a whole number %s.'
                                % (key, 'from 1 to %d' % high if high else 'of 0 or more'))
        values.append(value)
    return values


def _cut(result, offset, limit, keys=None, more=True):
    """
    A page of each list of records or names in the result, with 'total' and, for a read, 'next_offset'.
    'keys' limits the lists. A read that finds nothing says 'total': 0.
    """
    if not isinstance(result, dict) or result.get('status') == 'error':
        return result
    names = [key for key, value in result.items() if isinstance(value, list) and (keys is None or key in keys)
             and (not value or isinstance(value[0], (dict, str)))]
    if not names:
        return result
    longest = max(len(result[key]) for key in names)
    result = dict(result)
    if offset or longest > limit:
        for key in names:
            result[key] = result[key][offset:offset + limit]
        result.setdefault('total', longest)
        if more and offset + limit < longest:
            result['next_offset'] = offset + limit
    elif not longest and more:
        result.setdefault('total', 0)
    return result


def _paged(result, offset, keys):
    """The result of a native tool that has pages of its own, with the start of the next page."""
    if not isinstance(result, dict) or result.get('status') == 'error' or 'next_offset' in result:
        return result
    rows = max(len(result.get(key, ())) for key in keys)
    if rows and offset + rows < result.get('total', 0):
        return dict(result, next_offset=offset + rows)
    if not rows and not offset and 'total' not in result and not any(key.endswith('_count') for key in result):
        return dict(result, total=0)
    return result


def _beside(result, keys):
    """
    The lists beside the paged ones are not pages. A long one is cut, with its count. The names of the
    targets are left out if the rows have the names.
    """
    if not isinstance(result, dict) or result.get('status') == 'error':
        return result
    result = dict(result)
    rows = [row for key in keys for row in result.get(key, ())]
    for key, count in BESIDE:
        values = result.get(key)
        if key in keys or not isinstance(values, list) or len(values) <= PAGE_ROWS:
            continue
        if key == 'names' and rows and all(isinstance(row, dict) and 'name' in row for row in rows):
            del result[key]
        else:
            result[key] = values[:PAGE_ROWS]
            result[count] = len(values)
    return result


def _lines_page(result):
    """The next page of a G-code read, which counts lines from 1."""
    if isinstance(result, dict) and result.get('next_start'):
        return dict(result, next_offset=result['next_start'] - 1)
    return result


def shorten(result, units):
    """The form of a menu result for the model: no null, no empty list, no 'ok' inside a list, short lengths."""
    digits = 5 if str(result.get('units') or units).lower().startswith('in') else 4

    def short(value, length=False, listed=False):
        if isinstance(value, float):
            return round(value, digits) if length else value
        if isinstance(value, (list, tuple)):
            return [short(item, length, True) for item in value]
        if not isinstance(value, dict):
            return value
        # 'value' is what a preference holds, also when it is empty
        return {key: short(item, length or key in ROUNDED, listed) for key, item in value.items()
                if key == 'value' or not (item is None or (isinstance(item, (list, tuple)) and not item)
                                          or (listed and key == 'status' and item == 'ok'))}

    return short(result)


def _object_list(objects):
    if objects is None:
        return []
    if isinstance(objects, str):
        objects = [objects]
    if not isinstance(objects, list) or not all(isinstance(name, str) for name in objects):
        raise ArgumentError('objects: expected a list of object names.')
    return list(objects)


def _given_units(args):
    """'mm', 'in' or None, from the argument 'units' of the client."""
    if 'units' not in args:
        return None
    units = args['units']
    word = units.strip().lower() if isinstance(units, str) else None
    if word not in ('mm', 'in', 'inch'):
        raise ArgumentError('units: expected mm or in.')
    return 'mm' if word == 'mm' else 'in'


def _preference_dia(client, action, units):
    value = client.app.options.get(DIA_PREFERENCES[action])
    try:
        parts = str(value).split(',') if isinstance(value, str) else [value]
        values = [float(part) for part in parts if str(part).strip()]
    except (TypeError, ValueError):
        values = []
    if not values or not all(0 < item < float('inf') for item in values):
        raise ArgumentError('dia: missing. Preferences has no valid diameter for %s.' % action)
    project = _project_units(client)
    if units != project:
        values = [round(item * MM[project] / MM[units], 9) for item in values]
    return values


def _output(client, base, taken, prefix):
    name = unique_name(base, taken)
    # isolation adds suffixes to its name: no other object may start with it
    while prefix and any(item.startswith(name + '_') for item in taken):
        taken = taken | {name}
        name = unique_name(base, taken)
    return name


def _prepare(client, tool, action, objects, args, planned=frozenset(), words=None):
    """(native name, native arguments, the values that the router filled in). 'words' gets the names that the
    client sent."""
    words = {} if words is None else words
    group = Menu.GROUPS[tool]
    native = group['actions'][action]
    if not isinstance(args, dict):
        raise ArgumentError('args: expected an object.')
    args = dict(args)
    for key, value in group.get('preset', {}).get(action, {}).items():
        if args.setdefault(key, value) != value:
            raise ArgumentError('%s: the action %s sets it to %s.' % (key, action, value))
    schema = native_tool(native)['inputSchema']
    properties = schema['properties']
    objects = _object_list(objects)
    # 1: the objects go to 'names', or to the 1 name of the tool
    if objects:
        target = _target_key(native)
        if target is None:
            raise ArgumentError('objects: %s takes no objects.' % action)
        if target != 'names' and len(objects) > 1:
            raise ArgumentError('objects: %s takes 1 object.' % action)
        value = objects if target == 'names' else objects[0]
        if args.setdefault(target, value) != value:
            raise ArgumentError('objects: args.%s names a different object.' % target)
    if native in Machine.TOOLS:
        if action == 'jog':
            _jog_length(args)
        return native, args, {}
    _aliases(action, native, args, words)
    if action == 'isolate':
        inner = args.get('settings')
        for key in ('depth', 'cut_z', 'cut_depth'):
            if key in args or (isinstance(inner, dict) and key in inner):
                raise ArgumentError('%s: isolate has no depth. After it, give the depth to flatcam_gcode generate '
                                    'args.cut_z.' % key)
    if action == 'select' and 'action' not in args and objects:
        args['action'] = 'replace'
    # only a picture of the canvas has a view
    if action == 'capture' and 'view' in args and 'source' not in args:
        args['source'] = 'canvas'
    # 2: a key of the nested object moves there
    for key in _nested(properties):
        inner = properties[key]['properties']
        moved = {name: args.pop(name) for name in list(args) if name not in properties and name in inner}
        given = args.get(key, {})
        if not isinstance(given, dict):
            continue
        given = dict(given)
        if 'tooldia' in inner and 'dia' in given:
            _rename(given, 'dia', 'tooldia')
            words['tooldia'] = 'dia'
        for name, value in moved.items():
            if name in given:
                raise ArgumentError('%s: given twice.' % name)
            given[name] = value
        if given or key in schema.get('required', ()):
            args[key] = given
    # 3: numbers with their units, lists and enum values
    filled = {}
    project = _project_units(client)
    takes_units = 'units' in properties and action != 'units'
    given = None if action == 'units' else _given_units(args)
    # a tool without 'units' gets the units of the project, or those of its source objects
    target = given or project if takes_units else project
    mixed = False
    if native in SOURCE_UNITS:
        names = args.get('names')
        names = [names] if isinstance(names, str) else names
        if not names and args.get('selected'):
            names = [obj.obj_options['name'] for obj in client.app.collection.get_selected()]
        sources = [client.app.collection.get_by_name(str(name)) for name in names or []]
        found = {'in' if str(obj.units).lower().startswith('in') else 'mm' for obj in sources if obj is not None}
        mixed = len(found) > 1
        if len(found) == 1:
            target = found.pop()
    converter = _Units(action, given or target, target)
    if given and takes_units:
        args['units'] = given
    elif given:
        args.pop('units')
    args = _coerce(args, schema, '', converter)
    if mixed and not takes_units and (given or converter.named) and converter.relative:
        raise ArgumentError('units: the objects have different units. Use 1 object, or give no units.')
    if given and not takes_units and converter.bare_micron:
        raise ArgumentError('%s: is in microns. Give it with its unit, for example "20 um", or leave out units.'
                            % converter.bare_micron)
    if action == 'scale' and any(args.get(key) == 0 for key in ('sx', 'sy')):
        raise ArgumentError('sx: must not be 0.')
    if given and not takes_units and not converter.measured:
        # no length to convert: the tool says that it takes no units
        args['units'] = given
    # 4: the units of the project
    if takes_units and 'units' not in args and ('units' in schema.get('required', ()) or converter.named):
        args['units'] = _coerce(project, properties['units'], 'units')
        filled['units'] = project
    units = target
    # 5: the names of the outputs
    names = args.get('names')
    sources = [name for name in names if isinstance(name, str)] if isinstance(names, list) else []
    suffix = SUFFIX.get(action, action)
    taken = set(_names(client)) | set(planned)
    if 'outnames' in schema.get('required', ()) and 'outnames' not in args and sources:
        args['outnames'] = []
        for source in sources:
            name = _output(client, '%s_%s' % (source, suffix), taken, action == 'isolate')
            args['outnames'].append(name)
            taken.add(name)
    if 'outname' in schema.get('required', ()) and 'outname' not in args:
        args['outname'] = unique_name('%s_%s' % (sources[0], suffix) if sources else suffix, taken)
    # 6: the diameter of Preferences
    if action in DIA_PREFERENCES and 'settings' in properties and isinstance(args.get('settings', {}), dict):
        inner = properties['settings']['properties']
        key = 'tooldia' if 'tooldia' in inner else 'dia'
        settings = args.get('settings', {})
        if key not in settings:
            dia = _preference_dia(client, action, units)
            if inner[key]['type'] != 'array':
                dia = dia[0]
            args['settings'] = dict(settings, **{key: dia})
            filled['used'] = dict(dia=dia)
    return native, args, filled


def normalize(client, name, objects, args, planned=frozenset()):
    """
    The arguments of the native tool for a menu action ('action' or 'tool.action'). A shape action gives the
    arguments of flatcam_edit_objects; its parameters can still hold 'at'.
    """
    matches = _matches(name)
    if len(matches) != 1:
        raise ArgumentError('action: %s is in %d tools.' % (name, len(matches)))
    tool, action = matches[0]
    if tool == 'flatcam_shapes':
        call = _shape_call(client, action, objects, args)
        del call['sent']
        return call
    return _prepare(client, tool, action, objects, args, planned)[1]


def check(native, args):
    """None, or why the native tool would refuse the arguments."""
    if native == 'flatcam_edit_objects':
        kind = args['kind']
        for item in args['operations']:
            params = dict(item['params'])
            schema = _shape_schema(kind, item['op'])
            fields = schema.get('properties', {})
            if any(key in params for key in ('at', 'ref', 'refs')):
                for key in ('at', 'ref', 'refs'):
                    params.pop(key, None)
                if 'id' in fields:
                    params['id'] = '1'
                elif 'ids' in fields:
                    params['ids'] = ['1', '2']
            if item['op'] in ('rotate', 'mirror', 'scale'):
                params.setdefault('origin', [0, 0])
            problem = explain_parameter(params, schema)
            if problem:
                return problem
        return None
    schema = native_tool(native)['inputSchema']
    problem = explain_parameter(args, schema)
    if problem is None:
        return None
    for key in NESTED:
        if problem.startswith(key + '.'):
            problem = problem[len(key) + 1:]
    if 'unknown.' in problem and 'Did you mean' not in problem:
        every = [name for key in _nested(schema['properties']) for name in schema['properties'][key]['properties']]
        close = get_close_matches(problem.partition(':')[0], [*schema['properties'], *every], 1)
        if close:
            problem += ' Did you mean %s?' % close[0]
    return problem.replace('tooldia', 'dia')


def _missing(action, native, args):
    """What the native tool would refuse with words that do not name the argument."""
    if 'names' in _properties(native) and action not in OPTIONAL_TARGETS and 'names' not in args \
            and not args.get('selected'):
        return 'objects: missing. Give the object names.'
    for key in _nested(_properties(native)):
        if args.get(key) == {} and native_tool(native)['inputSchema']['properties'][key].get('minProperties'):
            return 'args: give at least 1 of %s.' % ', '.join(_properties(native)[key]['properties'])
    if action == 'feeds_speeds':
        # also a target that is no text
        if 'target' in args:
            problem = explain_parameter(args['target'], _properties(native)['target'], 'target')
            if problem:
                return problem
        for key in FEEDS_INPUTS.get(args.get('target'), '').split():
            if not isinstance(args.get(key), (int, float)) or args[key] <= 0:
                return '%s: a number more than 0 is necessary for target %s.' % (key, args['target'])
    return None


# ------------------------------------------------------------------------------------------------- results
def _menu_names():
    names = {native: '%s %s' % (tool, action) for tool, group in Menu.GROUPS.items()
             for action, native in group['actions'].items() if native}
    names.update({name: 'flatcam_status' for name in Menu.NOT_IN_MENU if name.endswith(('_objects', '_object'))
                  and name.startswith(('flatcam_list', 'flatcam_get'))})
    return names


def _translated(text):
    """The text of a native tool, with the menu names in place of the native names."""
    names = _menu_names()
    text = re.sub(r'\b(?:flatcam|workflow|project|file)_[a-z0-9_]+\b',
                  lambda match: names.get(match.group(0), match.group(0)), text)
    for missing in ('Supply names or selected:true.', 'Expected project targets.',
                    'Expected at least one live project object.'):
        text = text.replace(missing, 'objects: missing. Give the object names.')
    text = re.sub(r'\bnames(?=[:\[])', 'objects', text)
    return text.replace('settings.', '').replace('parameters.', '')


def _client_words(text, sent):
    """A shape error with the parameter names that the client used, in place of the native names."""
    words = dict(id='ref', ids='ref')
    if 'refs' in sent:
        words = dict(id='refs', ids='refs')
    for native, used in (('position', 'at'), ('bounds', 'area'), ('diameter', 'dia'), ('xfactor', 'factor'),
                         ('yfactor', 'factor')):
        if used in sent and native not in sent:
            words[native] = used
    text = re.sub(r'\b(?:params|args)\.', '', text)
    return re.sub(r'(?<![\w.])(%s)(?=[\[:])' % '|'.join(words), lambda match: words[match.group(1)], text)


def _invalid(message, action):
    result = dict(status='error', code='invalid_arguments', message=message)
    use = signature(action) if action else ''
    if use:
        result['use'] = use
    return result


def _next(action, names):
    """The hint after a success, at most 120 characters, or None."""
    template = Menu.NEXT.get(action)
    if not template:
        return None
    names = list(names)
    while names:
        text = template.replace('{names}', json.dumps(names, separators=(',', ':')))
        if len(text) <= 120:
            return text
        names.pop()
    return None


def _spindle_warning(job):
    """FlatCAM writes M03 without a speed when the preference has none."""
    if any('ppname' in key and 'laser' in str(value).lower() for key, value in job.obj_options.items()):
        return None
    code = re.sub(r'\([^)\n]*\)|;.*', '', str(job.source_file))
    if re.search(r'\bM0?[34](?!\d)', code) and not re.search(r'S\s*\d', code):
        return 'No spindle speed. Add spindle_rpm to args if the machine needs it.'
    return None


def _finisher(client, tool, action, before, targets, filled):
    def finish(result):
        if not isinstance(result, dict):
            return result
        if result.get('status') == 'error':
            result = dict(result, message=_translated(str(result.get('message', ''))))
            if result.get('code') == 'invalid_arguments':
                result['use'] = signature(tool + '.' + action)
            return result
        result = dict(result)
        # not all new names: a job of the user can make an object while the call runs
        new = [o.obj_options['name'] for o in client.app.collection.get_list() if o in client.made]
        if new and 'created' not in result and result.get('name') not in new:
            result['created'] = new
        for key, value in filled.items():
            result.setdefault(key, value)
        if action == 'generate':
            job = client.app.collection.get_by_name(result.get('name'))
            warning = _spindle_warning(job) if job is not None else None
            if warning:
                result['warning'] = warning
        names = new or ([] if action.startswith('import') else targets)
        key = action
        if action == 'check' and result.get('check') != 'checked':
            # no export hint after violations. An 'error' without a note says why a check could not run.
            # Without a usable profile the check always has a note (see Gcode._check).
            key = {'partial': 'check_partial', 'not_checked': 'check_no_profile'}.get(result.get('check'))
            if result.get('error') and not result.get('note'):
                key = None
        hint = _next(key, names)
        if hint:
            result['next'] = hint
        return result

    return finish


def _run(client, native, args, finish):
    """Call the native tool. A result that comes later is finished by Client.progress()."""
    client.finisher = None
    result = client._call(native, args)
    if isinstance(result, Future):
        client.awaited, client.finisher = result, finish
        return None
    if result is None:
        client.finisher = finish
        return None
    return finish(result)


# ------------------------------------------------------------------------------------------------- shape actions
def _object(client, action, objects, planned=(), maybe=()):
    objects = _object_list(objects)
    if len(objects) != 1:
        raise ArgumentError('objects: %s takes exactly 1 object.' % action)
    obj = client.app.collection.get_by_name(objects[0])
    if obj is None and (objects[0] in planned or any(re.fullmatch(item, objects[0]) for item in maybe)):
        kind = planned.get(objects[0]) if planned else None
        if kind is None:
            raise ArgumentError("objects: '%s' is made by an earlier step and its kind is not known before the run. "
                                "Run the workflow, then use flatcam_shapes." % _short(objects[0]))
        return SimpleNamespace(kind=kind, obj_options=dict(name=objects[0]))
    if obj is None:
        raise ArgumentError("objects: no object has the name '%s'. %s" % (_short(objects[0]), _listed(client)))
    return obj


def _wrong_kind(action, obj):
    kinds = ' and '.join(KIND_WORDS[kind] for kind in Menu.SHAPES[action])
    word = KIND_WORDS.get(obj.kind, obj.kind)
    return ArgumentError("%s works on %s. '%s' is a %s object." % (action, kinds, obj.obj_options['name'], word))


def _operation(kind, action, args, units):
    """1 operation of flatcam_edit_objects for a shape action."""
    if action not in Menu.SHAPES:
        close = get_close_matches(str(action), Menu.SHAPES, 3)
        hint = ' Use %s.' % ', '.join(close) if close else ''
        raise ArgumentError('action: no shape action %s.%s' % (_short(action), hint))
    if not isinstance(args, dict):
        raise ArgumentError('args: expected an object.')
    args = dict(args)
    # a step can have its own units
    source = _given_units(args) or units
    args.pop('units', None)
    ops = Menu.SHAPE_OPS[action][kind]
    if action == 'find':
        given = [key for key in FIND_FIELDS if key in args]
        if len(given) > 1 and kind == 'gerber':
            raise ArgumentError('%s: give only 1 of at, area, aperture, diameter.' % given[1])
        if kind == 'gerber':
            key = given[0] if given else None
            op = dict(at='find_at', area='find_in_area', aperture='find_by_aperture').get(key, 'get_shapes')
            if key == 'at':
                args['position'] = args.pop('at')
            elif key == 'area':
                args['bounds'] = args.pop('area')
            elif key == 'diameter':
                raise ArgumentError('diameter: works on Excellon. For Gerber use aperture.')
        else:
            op = ops[0]
    else:
        op = ops[0]
    schema = _shape_schema(kind, op)
    fields = schema.get('properties', {})
    if 'position' in fields and 'id' not in fields:
        _rename(args, 'at', 'position')
    if 'diameter' in fields:
        _rename(args, 'dia', 'diameter')
    if 'xfactor' in fields:
        _rename(args, 'factor', 'xfactor', 'yfactor')
    if op == 'add_pad' and 'shape' not in args:
        if 'diameter' in args:
            args['shape'] = 'C'
        elif 'width' in args and 'height' in args:
            args['shape'] = 'R'
    if 'join_style' in fields:
        args.setdefault('join_style', 'round')
    if 'id' in fields or 'ids' in fields:
        if 'ref' in args and not isinstance(args['ref'], str):
            raise ArgumentError('ref: expected a string.')
        refs = args.get('refs', [])
        if not isinstance(refs, str) and not (isinstance(refs, list) and all(isinstance(ref, str) for ref in refs)):
            raise ArgumentError('refs: expected a list of strings.')
    if 'ids' in fields and 'ref' in args and 'refs' not in args:
        args['refs'] = [args.pop('ref')]
    selectors = {key: args.pop(key) for key in ('at', 'ref', 'refs', 'duplicates') if key in args} \
        if 'id' in fields or 'ids' in fields else {}
    if isinstance(selectors.get('refs'), str):
        selectors['refs'] = [selectors['refs']]
    converter = _Units(action, source, units)
    args = _coerce(args, schema, 'args', converter)
    if 'at' in selectors:
        selectors['at'] = _coerce(selectors['at'], dict(type='array', items=dict(type='number'), minItems=2),
                                  'at', converter)
    return dict(op=op, params=dict(args, **selectors))


def _shape_call(client, action, objects, args, planned=(), maybe=()):
    """
    The arguments of a shape action, in the form of flatcam_edit_objects, plus the object kind and the parameter
    names that the client sent with each step.
    """
    obj = _object(client, action, objects, planned, maybe)
    if not isinstance(args, dict):
        raise ArgumentError('args: expected an object.')
    project = _project_units(client)
    units = _given_units(args) or project
    if action == 'steps':
        unknown = [key for key in args if key not in ('steps', 'units', 'tool')]
        if unknown:
            raise ArgumentError('%s: unknown.' % _short(unknown[0]))
        steps = args.get('steps')
        if not isinstance(steps, list) or not steps or len(steps) > 100:
            raise ArgumentError('steps: expected a list of 1 to 100 {action, args}.')
    else:
        steps = [dict(action=action, args={key: value for key, value in args.items() if key != 'tool'})]
    operations, sent = [], []
    for index, step in enumerate(steps):
        prefix = 'Step %d: ' % index if action == 'steps' else ''
        given = {}
        try:
            if not isinstance(step, dict) or not isinstance(step.get('action'), str):
                raise ArgumentError('expected {action, args}.')
            unknown = [key for key in step if key not in ('action', 'args')]
            if unknown:
                raise ArgumentError('%s: unknown. A step is {action, args}.' % _short(unknown[0]))
            name = step['action']
            if name in Menu.SHAPES and obj.kind not in Menu.SHAPES[name]:
                raise _wrong_kind(name, obj)
            given = step.get('args', {})
            operations.append(_operation(obj.kind, name, given, units))
            sent.append(set(given))
        except ArgumentError as exc:
            keys = given if isinstance(given, dict) else {}
            raise ArgumentError(prefix + _client_words(str(exc), keys)) from exc
    result = dict(names=[obj.obj_options['name']], units=units, operations=operations, kind=obj.kind,
                  sent=sent)
    if 'tool' in args:
        result['tool'] = args['tool']
    return result


def _row(row):
    """A shape of a query in short form: ref, kind, position and size."""
    result = dict(ref=row['ref'], kind=row.get('kind') or row.get('type'))
    if row.get('bounds'):
        left, bottom, right, top = row['bounds']
        position = row.get('position') or [(left + right) / 2, (bottom + top) / 2]
        result['position'] = [round(value, 4) for value in position]
        result['size'] = [round(right - left, 4), round(top - bottom, 4)]
    for key in ('aperture', 'diameter', 'width'):
        if key in row:
            result[key] = round(row[key], 4) if isinstance(row[key], float) else row[key]
    if row.get('count', 1) > 1:
        result['count'] = row['count']
    return result


def _is_read(op):
    return op in ObjectShapes.QUERY_NAMES or op in ('get_shapes', 'diagnostics')


def _resolve(shapes, item, units):
    """
    The operations of 1 step on the shapes as they are now: 'at' and the refs become shape names, a missing
    origin becomes the center of the shapes. A dict in place of the list is the error result.
    """
    op, params = item['op'], dict(item['params'])
    schema = _shape_schema(shapes.kind, op)
    fields = schema.get('properties', {})
    at = params.pop('at', None) if 'id' in fields or 'ids' in fields else None
    if at is not None:
        if 'ref' in params or 'refs' in params:
            raise ArgumentError('at: give at or ref, not both.')
        problem = explain_parameter(at, dict(type='array', items=dict(type='number'), minItems=2, maxItems=2), 'at')
        if problem:
            raise ArgumentError(problem)
        if shapes.kind == 'gerber':
            answer = ObjectShapes.query(shapes, 'find_at', dict(position=at), units)
        else:
            answer = ObjectShapes.query(shapes, 'get_shapes', dict(at=at), units)
        if answer['status'] != 'ok':
            return answer
        rows = answer['shapes']
        if not rows:
            raise ArgumentError('at: no shape at %s. Call flatcam_shapes find.' % json.dumps(at))
        if len(rows) > 1 or (rows[0]['count'] > 1 and 'duplicates' not in params):
            count = sum(row['count'] for row in rows)
            return dict(status='error', code='ambiguous',
                        message='at: %d shapes meet this point. Use ref%s. Nothing changed.'
                                % (count, ' with duplicates one|all' if len(rows) == 1 else ''),
                        shapes=[_row(row) for row in rows[:10]], total=len(rows))
        params['ref' if 'id' in fields else 'refs'] = rows[0]['ref'] if 'id' in fields else [rows[0]['ref']]
    if 'refs' in params and not params['refs']:
        raise ArgumentError('refs: needs at least 1 ref. Call flatcam_shapes find.')
    needed = [key for key in ('id', 'ids') if key in schema.get('required', ()) and op != 'check_geometry']
    if needed and not any(key in params for key in ('ref', 'refs', *needed)):
        raise ArgumentError('ref: missing. Give at, ref or refs.')
    for key in ('against', 'exclude'):
        if isinstance(params.get(key), list):
            params[key] = [ObjectShapes.shape_id(shape) for ref in params[key]
                           for shape in ObjectShapes.find(shapes, ref)]
    if op == 'check_geometry' and 'refs' not in params and 'ids' not in params:
        params['ids'] = ObjectShapes.all_ids(shapes)
    if 'id' in fields and isinstance(params.get('refs'), list):
        refs = params.pop('refs')
        variants = [dict(params, ref=ref) for ref in refs]
    else:
        variants = [params]
    if op in ('rotate', 'mirror', 'scale') and 'origin' not in params:
        boxes = []
        for variant in variants:
            found = ObjectShapes.find(shapes, variant.get('ref'))
            if not found and 'ref' in variant:
                raise ObjectShapes.ShapeError('not_found', 'Shape %s does not exist now. Find the shape again.'
                                              % _short(variant['ref']))
            for shape in found:
                geometry = shape.geo['solid'] if shapes.kind == 'gerber' and 'solid' in shape.geo else \
                    shape.geo['follow'] if shapes.kind == 'gerber' else shape.geo
                boxes.append(geometry.bounds)
        if boxes:
            factor = 1.0 if units == ('mm' if shapes.units == 'MM' else 'in') else \
                (1 / 25.4 if shapes.units == 'MM' else 25.4)
            origin = [(min(box[i] for box in boxes) + max(box[i + 2] for box in boxes)) / 2 * factor for i in (0, 1)]
            variants = [dict(variant, origin=origin) for variant in variants]
    return [dict(op=op, params=variant) for variant in variants]


def _shape_action(client, action, objects, args):
    page = (0, PAGE_ROWS)
    if isinstance(args, dict) and (action == 'steps' or all(
            _is_read(op) for ops in Menu.SHAPE_OPS.get(action, {}).values() for op in ops)):
        args = dict(args)
        page = _pop_page(args)
    call = _shape_call(client, action, objects, args)
    kind, units, sent = call.pop('kind'), call['units'], call.pop('sent')
    name = call['names'][0]
    obj = client.app.collection.get_by_name(name)
    reads = all(_is_read(item['op']) for item in call['operations'])
    client.require('inspect')
    categories = {'inspect'}
    supported = [*BY_KIND[kind]['automation_execute_batch']['inputSchema']['properties']['operations']['items']
                 ['properties']['op']['enum'], *ObjectShapes.QUERY_NAMES, 'diagnostics', 'get_shapes']
    if not reads:
        client.require_idle('flatcam_edit_objects')
        for item in call['operations']:
            if not _is_read(item['op']):
                categories.update(operation_permissions(item['op']))
        for category in sorted(categories):
            client.require(category)
        refusal = client.binding_refusal('flatcam_edit_objects')
        if refusal:
            return refusal
    many = action == 'steps'

    def work():
        shapes = ObjectShapes.load(client.app, obj, call.get('tool'))
        results = []
        for index, item in enumerate(call['operations']):
            prefix = 'Step %d: ' % index if many else ''
            try:
                resolved = _resolve(shapes, item, units)
                if isinstance(resolved, dict):
                    return dict(resolved, message=prefix + resolved['message'])
                for operation in resolved:
                    if operation['op'] == 'diagnostics':
                        answer = ObjectShapes.query(shapes, 'diagnostics', operation['params'], units)
                        results.append(dict(answer, op='diagnostics'))
                        continue
                    if operation['op'] not in ('get_shapes',) or kind == 'gerber':
                        client._check_operation(kind, client._without_refs(operation), {}, units, supported)
                    results.extend(ObjectShapes.run(shapes, [operation], units, every=True))
                    failed = results[-1]
                    if failed['status'] != 'ok':
                        return dict(status='error', code=failed.get('code', 'invalid_operation'),
                                    message=prefix + _client_words(_translated(failed['message']), sent[index]))
            except ArgumentError as exc:
                return _invalid(prefix + _client_words(str(exc), sent[index]),
                                None if many else 'flatcam_shapes.' + action)
            except ObjectShapes.ShapeError as exc:
                return dict(status='error', code=exc.code, message=prefix + str(exc))
            except ValueError as exc:
                return _invalid(prefix + _client_words(_translated(str(exc)), sent[index]),
                                None if many else 'flatcam_shapes.' + action)
        if reads:
            return _read_result(results, *page)
        saving = ObjectShapes.save(client, shapes, 'MCP edit', categories)
        while not saving.done():
            yield
        if saving.cancelled():
            return dict(status='error', code='cancelled', message='The call was cancelled. The object did not change.')
        saved = saving.result()
        if saved['status'] == 'ok' and units != _project_units(client):
            saved = dict(saved, units=units)
        return saved

    client.finisher = None
    client.sequence = work()
    result = client.operation_progress()
    if isinstance(result, dict) and result.get('status') == 'error' and result.get('code') == 'invalid_arguments' \
            and not many:
        result = dict(result, use=signature('flatcam_shapes.' + action))
    return client.with_unsaved(result) if reads else result


def _read_result(results, offset, limit):
    def page(answer):
        if 'shapes' in answer:
            answer = dict(answer, shapes=[_row(row) for row in answer['shapes']])
        return _cut(answer, offset, limit)

    if len(results) != 1:
        return dict(status='ok', results=[page(result) for result in results])
    answer = page(dict(results[0]))
    for key in ('op', 'index'):
        answer.pop(key, None)
    return answer


# ------------------------------------------------------------------------------------------------- router actions
def _status(client, accept=None):
    client.require('inspect')
    app = client.app
    objects = []
    for obj in app.collection.get_list():
        row = dict(name=obj.obj_options['name'], kind=obj.kind)
        if obj.kind in ('gerber', 'excellon', 'geometry', 'cncjob'):
            try:
                left, bottom, right, top = obj.bounds()
                size = [round(float(right - left), 3), round(float(top - bottom), 3)]
                if all(0 <= value < float('inf') for value in size):
                    row['size'] = size
            except (TypeError, ValueError):
                pass
        objects.append(row)
    result = dict(status='ok', units=_project_units(client), objects=objects)
    if app.projects is not None and app.projects.active is not None:
        result['project'] = app.projects.active.name
    editing = client.edited_name()
    if editing:
        result['editing'] = editing
    sender = app.grbl_sender_tool
    if sender is not None and vars(sender).get('_grbl_connected'):
        situation = sender._machine_situation()
        if situation.startswith('stream') or situation in ('tool_pause', 'held'):
            result['machine_job'] = dict(state=situation, job=vars(sender).get('job_target_name'))
    blocked = [label for key, label in PERMISSION_LABELS.items() if not client.runner.permissions.get(key)]
    if blocked:
        result['blocked_permissions'] = blocked
    notes = app.defaults.get(NOTES_KEY)
    if isinstance(notes, str) and notes.strip():
        text = notes.strip()
        result['user_notes'] = text if len(text) <= 1000 else text[:1000] + ' [cut after 1000 characters]'
    result.update(client.see_project(accept))
    return result


def _examples():
    """{(tool, action): example call} from the tool descriptions."""
    decoder = json.JSONDecoder()
    found = {}
    for tool, group in Menu.GROUPS.items():
        for match in re.finditer(r'\{"action"', group['description']):
            example = decoder.raw_decode(group['description'], match.start())[0]
            found.setdefault((tool, example['action']), json.dumps(example, separators=(',', ':')))
    return found


def _description(tool, action):
    native = Menu.GROUPS[tool]['actions'][action]
    if action in HINTS:
        return HINTS[action]
    if native is None or tool == 'flatcam_shapes':
        return action.replace('_', ' ').capitalize() + ' in 1 object.'
    for sentence in native_tool(native)['description'].split('. '):
        if not re.search(r'selected|outname|names', sentence):
            return _translated(sentence.rstrip('.') + '.')[:200]
    return action.replace('_', ' ').capitalize() + '.'


def _help(args):
    names = args.get('actions', args.get('action'))
    names = [names] if isinstance(names, str) else names
    if not isinstance(names, list) or not 1 <= len(names) <= 10 or not all(isinstance(n, str) for n in names):
        return _invalid('actions: expected a list of 1 to 10 action names.', None)
    every = sorted({action for group in Menu.GROUPS.values() for action in group['actions']})
    unknown = [key for key in args if key not in ('actions', 'action', 'accept_project')]
    if unknown:
        return _invalid('%s: unknown.' % _short(unknown[0]), None)
    examples = _examples()
    rows = []
    for name in names:
        matches = _matches(name)
        if not matches:
            close = get_close_matches(name, every, 3, 0.4)
            rows.append(dict(action=_short(name), error='Unknown action.%s'
                             % (' Closest: %s.' % ', '.join(close) if close else '')))
        for tool, action in matches:
            row = dict(action=action, tool=tool, use=signature(tool + '.' + action, False),
                       description=_description(tool, action))
            if (tool, action) in examples:
                row['example'] = examples[tool, action]
            rows.append(row)
    return dict(status='ok', actions=rows)


def _wrong_action(tool, action):
    others = [menu for menu, _ in _matches(action)] if isinstance(action, str) else []
    if others:
        return _invalid('%s is an action of %s.' % (action, others[0]), '%s.%s' % (others[0], action))
    close = get_close_matches(str(action), Menu.GROUPS[tool]['actions'], 3, 0.5)
    if not close:
        every = [name for group in Menu.GROUPS.values() for name in group['actions']]
        close = get_close_matches(str(action), every, 3, 0.5)
        close = ['%s (%s)' % (name, _matches(name)[0][0]) for name in close]
    hint = ' Use %s.' % ', '.join(close) if close else ' Actions: %s.' % ', '.join(Menu.GROUPS[tool]['actions'])
    return _invalid('action: %s has no action %s.%s' % (tool, _short(action), hint) if action is not None
                    else 'action: missing.%s' % hint, None)


def _replay(client, redo):
    """Undo or redo, only for a change that this client made."""
    client.require_idle('flatcam_transform_undo')
    word = 'redo' if redo else 'undo'
    refusal = client.binding_refusal('flatcam_transform_' + word)
    if refusal:
        return refusal

    def work():
        app = client.app
        deadline = monotonic() + BUSY_LIMIT_S
        while (app.projects is not None and app.projects.is_busy()) or app.save_in_progress \
                or app.project_save_pending:
            if monotonic() > deadline:
                return dict(status='error', code='busy', message='FlatCAM is busy. Try again later.')
            yield
        history = history_of(app)
        stack = (history.redo_stack if redo else history.undo_stack) if history.is_recording() else []
        if not stack:
            return dict(status='error', code='nothing_to_' + word, message='There is nothing to %s.' % word)
        if stack[-1] not in client.steps:
            return dict(status='error', code='not_yours',
                        message='The last change is from the user. Ask the user to %s it.' % word)
        label = _translated(stack[-1].label)
        result = client._call('flatcam_transform_' + word, {})
        if result.get('status') == 'error':
            return result
        return dict(result, **{'redone' if redo else 'undone': label})

    client.finisher = None
    client.sequence = work()
    return client.operation_progress()


def _plan(client, action, native, args, planned, maybe):
    """
    The objects that a workflow step makes. A name that follows from the step goes to 'planned' with its kind, if
    that is known. For a name that only the run gives, a pattern of it goes to 'maybe'.
    """
    def kind_of(name):
        obj = client.app.collection.get_by_name(str(name))
        return obj.kind if obj is not None else planned.get(name)

    sources = args.get('names') or []
    out = args.get('outname')
    if native in ('flatcam_duplicate_objects', 'flatcam_array_objects'):
        count = 1
        if native == 'flatcam_array_objects':
            rows, columns = args['rows'], args['columns']
            count = rows * columns - 1 if min(rows, columns) > 0 else 0
        if not sources:
            maybe.append(r'.+_copy(_\d+)?')
        elif count * len(sources) <= 100:  # more is refused at the run
            taken = set(_names(client)) | set(planned)
            for source in sources:
                for _copy in range(count):
                    name = unique_name('%s_copy' % source, taken)
                    taken.add(name)
                    planned[name] = kind_of(source)
    elif native == 'flatcam_rename_objects':
        for name, kind in [(new, kind_of(old)) for old, new in zip(sources, args['new_names'])]:
            planned[name] = kind
    elif native == 'flatcam_create_spatial_object':
        planned[args['name']] = args['kind']
    elif native == 'flatcam_merge_objects':
        planned[out] = kind_of(sources[0]) if sources else None
    elif native == 'flatcam_geometry_operation':
        planned[out] = 'geometry'
    elif native == 'flatcam_convert_objects' and len(sources) == 1:
        planned[out] = args['kind']
    elif native == 'flatcam_convert_objects' and sources:
        planned.update({'%s_%d' % (out, number + 1): args['kind'] for number in range(len(sources))})
    elif native in ('flatcam_convert_objects', 'flatcam_split_objects'):
        maybe.append(re.escape(out) + r'(_\d+)?')
    elif native.startswith('file_import'):
        for item in args.get('files') or [args]:
            if item.get('outname'):
                planned[item['outname']] = None
            elif item.get('path'):
                # an importer names the object after the file
                name = re.split(r'[\\/]', str(item['path']))[-1]
                if native == 'file_import_photocarve':
                    name = name.rsplit('.', 1)[0] + '_photocarve'
                maybe.append(re.escape(name) + r'(_\d+)?')
    else:
        made = list(args.get('outnames', ()))
        if 'outname' in args:
            made.append(out)
        for index, name in enumerate(made):
            kind = 'geometry' if action in MAKES_GEOMETRY else None
            if native == 'flatcam_panelize' and sources:
                kind = kind_of(sources[min(index, len(sources) - 1)])
            planned[name] = kind
            if native == 'flatcam_isolate':
                # several passes or tools: the plugin adds an ending to the name
                maybe.append(re.escape(name) + r'_.*iso.*')
        if native == 'flatcam_generate_gcode' and sources:
            planned[unique_name('%s_cnc' % sources[0], set(_names(client)) | set(planned))] = 'cncjob'


def shape_step(client, action, objects, args, planned=(), maybe=()):
    """The arguments of flatcam_edit_objects for a shape step of a workflow."""
    call = _shape_call(client, action, objects, args, planned, maybe)
    sent = call.pop('sent')
    problem = check('flatcam_edit_objects', call)
    if problem:
        raise ArgumentError(_client_words(_translated(problem), sent[0]))
    kind = call.pop('kind')
    # the run has these checks too, but there a blocked one reads as an unknown operation
    for item in call['operations']:
        if not _is_read(item['op']):
            for category in sorted(operation_permissions(item['op'])):
                client.require(category)
    if any('at' in item['params'] for item in call['operations']):
        raise ArgumentError('at: not possible in a workflow. Use ref, or flatcam_shapes steps.')
    if any(item['op'] == 'diagnostics' for item in call['operations']):
        raise ArgumentError('%s on %s cannot be a workflow step.' % (action, KIND_WORDS[kind]))
    return call


def prepare_step(client, tool, action, objects, args, planned=frozenset(), maybe=()):
    """The native arguments of a menu step of a workflow, with the units of the project at this moment."""
    if tool == 'flatcam_shapes':
        return shape_step(client, action, objects, args, planned, maybe)
    words = {}
    try:
        native, call, _filled = _prepare(client, tool, action, objects, args, planned, words)
    except ArgumentError as exc:
        raise ArgumentError(_sent_words(str(exc), words)) from exc
    problem = check(native, call)
    if problem:
        raise ArgumentError('%s Use %s' % (_sent_words(problem, words), signature(tool + '.' + action)))
    return call


def _workflow_steps(client, steps):
    """The steps of a workflow in the menu form {tool, action, objects, args} as native steps."""
    if not isinstance(steps, list) or not 1 <= len(steps) <= 100:
        raise ArgumentError('steps: expected a list of 1 to 100 {tool, action, objects, args}.')
    planned, maybe, result = {}, [], []  # the objects that the steps make, see _plan
    # a name that exists -> the name that a step gives its new object in place of it
    renamed, stale, imported = {}, False, False
    for index, step in enumerate(steps):
        try:
            if not isinstance(step, dict):
                raise ArgumentError('expected {tool, action, objects, args}.')
            if 'action' not in step:
                stale = stale or step.get('name') in UNITS_CHANGERS
                result.append(step)
                continue
            unknown = [key for key in step if key not in ('tool', 'action', 'objects', 'args')]
            if unknown:
                raise ArgumentError('%s: unknown. A step is {tool, action, objects, args}.' % _short(unknown[0]))
            action, tool = step['action'], step.get('tool')
            matches = _matches(str(action), tool)
            if not matches:
                others = _matches(str(action))
                raise ArgumentError('%s is an action of %s.' % (action, others[0][0]) if others
                                    else 'unknown action %s.' % _short(action))
            if len(matches) > 1:
                raise ArgumentError('tool: %s is in %s.' % (action, ' and '.join(menu for menu, _ in matches)))
            tool, action = matches[0]
            if action in NOT_A_STEP or 'workflow' in action:
                raise ArgumentError('%s cannot be a workflow step.' % action)
            named = step.get('objects')
            for name in [named] if isinstance(named, str) else named if isinstance(named, list) else []:
                if isinstance(name, str) and name in renamed:
                    raise ArgumentError("objects: '%s' exists already, and the step before names its new object "
                                        "'%s'. Give that name." % (_short(name), _short(renamed[name])))
            sent = step.get('args', {})
            menu = dict(tool=tool, action=action, objects=step.get('objects'), args=sent)
            # after a step that changes the project units, only the run knows the units of this step
            units = None if stale else _project_units(client)
            if tool == 'flatcam_shapes':
                names = _object_list(menu['objects'])
                if imported and len(names) == 1 and names[0] not in planned \
                        and client.app.collection.get_by_name(names[0]) is None:
                    # the import gives this name: the run checks the step
                    call, units = {}, None
                else:
                    call = prepare_step(client, planned=planned, maybe=maybe, **menu)
                result.append(dict(name='flatcam_edit_objects', arguments=Prepared(call, menu, units)))
                continue
            native = Menu.GROUPS[tool]['actions'][action]
            args = prepare_step(client, planned=planned, **menu)
            stale = stale or native in UNITS_CHANGERS
            imported = imported or native in ('file_import_board', 'file_import_folder')
            if 'outnames' in args and 'outnames' not in sent:
                for source, name in zip(args['names'], args['outnames']):
                    base = '%s_%s' % (source, SUFFIX.get(action, action))
                    if name != base and base in _names(client):
                        renamed[base] = name
            _plan(client, action, native, args, planned, maybe)
            result.append(dict(name=native, arguments=Prepared(args, menu, units)))
        except ArgumentError as exc:
            raise ArgumentError('Step %d: %s' % (index, exc)) from exc
    return result


def _dispatch(client, tool, action, objects, args):
    # the answers can name the objects of the user
    if tool != 'flatcam_machine':
        client.require('inspect')
    native = Menu.GROUPS[tool]['actions'][action]
    if tool == 'flatcam_shapes':
        return _shape_action(client, action, objects, args)
    if native is None:
        if objects or args:
            key = 'objects' if objects else _short(next(iter(args)))
            raise ArgumentError('%s: %s takes no arguments.' % (key, action))
        return _replay(client, action == 'redo')
    if action in ('run_workflow', 'check_workflow') and 'steps' in args:
        args = dict(args, steps=_workflow_steps(client, args['steps']))
    before = set(_names(client))
    words = {}
    # offset and limit of a read are not arguments of the native tool: they are taken out before the units
    # and set again after them
    kind, keys = Menu.PAGES.get(native, (None, ()))
    unpaged = native in Menu.UNPAGED
    page = None
    if kind:
        given = [key for key in ('offset', 'limit') if args.get(key) is not None]
        if kind in ('lines', 'text') and 'offset' in given and 'start' in args:
            raise ArgumentError('offset: give offset or start, not both.')
        args = dict(args)
        # a document counts characters, so its default and largest page are those of the native tool
        page = _pop_page(args, None, 10000) if kind == 'text' else _pop_page(args)
    try:
        native, args, filled = _prepare(client, tool, action, objects, args, words=words)
    except ArgumentError as exc:
        raise ArgumentError(_sent_words(str(exc), words)) from exc
    if kind in ('lines', 'text'):
        if 'offset' in given:
            args['start'] = page[0] + (kind == 'lines')
        if 'limit' in given or (kind == 'lines' and 'count' not in args):
            args['count'] = page[1]
    elif kind == 'own':
        args.update(offset=page[0], limit=page[1])
    if native not in Machine.TOOLS:
        if isinstance(args.get('names'), list):
            unknown = [name for name in args['names'] if name not in before]
            if unknown:
                raise ArgumentError("objects: no object has the name '%s'. %s"
                                    % (_short(unknown[0]), _listed(client)))
        problem = _missing(action, native, args) or check(native, args)
        if problem:
            return _invalid(_sent_words(_translated(problem), words), tool + '.' + action)
    targets = args.get('names') or ([args['name']] if args.get('name') in before else [])
    finish = _finisher(client, tool, action, before, targets, filled)

    def paged(result):
        result = finish(result)
        if kind is None:
            return result if unpaged else _cut(result, 0, PAGE_ROWS, REFERENCES, more=False)
        if kind == 'lines':
            return _lines_page(result)
        if kind == 'text':
            if isinstance(result, dict) and result.get('status') != 'error':
                end = args.get('start', 0) + len(result['text'])
                if end < result['length']:
                    return dict(result, next_offset=end)
            return result
        result = _paged(result, page[0], keys) if kind == 'own' else _cut(result, *page, keys)
        return _beside(result, keys)

    try:
        return _run(client, native, args, paged)
    except ValueError as exc:
        text = _sent_words(str(exc), words)
        if text == str(exc):
            raise
        raise type(exc)(text) from exc


def dispatch(client, tool, args):
    """The result of a menu tool: a dict, or None when Client.progress() gives it later."""
    # a stop or a hold takes no input, so no input can block it; the finisher of a running call stays
    word = Menu.urgent_action(args) if tool == 'flatcam_machine' else None
    if word:
        return client._call('flatcam_machine_' + word, {})
    if not isinstance(args, dict):
        raise ArgumentError('arguments: expected an object.')
    if tool == 'flatcam_status':
        unknown = [key for key in args if key not in ('offset', 'limit', 'accept_project')]
        if unknown:
            return _invalid('%s: unknown. flatcam_status takes no arguments.' % _short(unknown[0]), None)
        offset, limit = _pop_page({key: args.get(key) for key in ('offset', 'limit')})
        return _cut(_status(client, args.get('accept_project')), offset, limit, ('objects',))
    if tool == 'flatcam_help':
        return _help(args)
    action = args.get('action')
    if not isinstance(action, str) or action not in Menu.GROUPS[tool]['actions']:
        return _wrong_action(tool, action)
    inner = args.get('args', {})
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except ValueError:
            pass
    if not isinstance(inner, dict):
        return _invalid('args: expected an object.', tool + '.' + action)
    # an argument beside 'args' belongs in it
    extra = {key: value for key, value in args.items() if key not in ('action', 'objects', 'args')}
    twice = sorted(set(extra) & set(inner))
    if twice:
        return _invalid('%s: given twice.' % _short(twice[0]), tool + '.' + action)
    native = Menu.GROUPS[tool]['actions'][action]
    try:
        return _dispatch(client, tool, action, args.get('objects'), dict(inner, **extra))
    except ArgumentError as exc:
        return _invalid(_translated(str(exc)), tool + '.' + action)
    except ObjectShapes.ShapeError as exc:
        return dict(status='error', code=exc.code, message=str(exc))
    except PermissionError:
        raise
    except ValueError as exc:
        text = _translated(str(exc))
        # a refusal of the objects of the call names them
        if type(exc) is ValueError and args.get('objects') and native and 'names' in _properties(native) and text.startswith('Expected') and ' path' not in text:
            return _invalid('objects: ' + text, tool + '.' + action)
        if text != str(exc) and text.startswith(('objects:', 'name:')):
            return _invalid(text, tool + '.' + action)
        raise type(exc)(text) from exc
