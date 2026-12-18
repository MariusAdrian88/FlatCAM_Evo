"""Data-only Gerber macros. No session IDs, client requests or capture payloads."""
import hashlib
import json
from copy import copy, deepcopy
from pathlib import Path

from shapely.geometry.base import BaseGeometry

from appAutomation.Operations import OPERATIONS, resolve, shapes
from appEditors.grb_operations import GerberStorage, shape_id
from camlib import factory_fallback
from defaults import AppOptions


def resolution(options, adapter=None):
    """Match object_circle_steps' project/preference/factory lookup."""
    def option(key):
        if isinstance(options, AppOptions) or key in options:
            return options.get(key)
        return factory_fallback(key)

    kind = getattr(adapter, 'kind', 'gerber')
    if kind == 'geometry':
        return {'kind': kind}
    if kind == 'excellon':
        fixed = getattr(adapter.source, '_fixed_steps', None)
        if fixed is not None:
            return {'kind': kind, 'mode': 'fixed', 'steps': int(fixed)}
    settings = {'kind': kind} if kind != 'gerber' else {}
    if option(kind + '_circle_steps_mode') == 'adaptive':
        return dict(settings, mode='adaptive', tolerance=float(option(kind + '_circle_tolerance')))
    return dict(settings, mode='fixed', steps=int(option(kind + '_circle_steps')))


def _locations(tools, identities):
    return [(key, index, shape) for key, tool in tools.items()
            for index, shape in enumerate(tool['geometry']) if shape_id(shape) in identities]


class EditDelta:
    """Only changed records and membership, including exposure order frozen on first insertion."""

    def __init__(self, before, after, geos, result):
        identities = set(result['created'] + result['changed'] + result['deleted'])
        self.old = _locations(before, identities)
        self.new = _locations(after, identities)
        if self.old == self.new:
            self.old = self.new = ()
        self.removed = [(i, k, dict(tool, geometry=[])) for i, (k, tool) in enumerate(before.items()) if k not in after]
        self.added = [(i, k, dict(tool, geometry=[])) for i, (k, tool) in enumerate(after.items()) if k not in before]
        self.records = {shape: (geos.get(shape), shape.geo) for shape in shapes(after)
                        if geos.get(shape) is not shape.geo}
        for _, _, shape in self.old:
            if shape not in self.records and result['deleted']:
                self.records[shape] = (geos[shape], None)

    def apply(self, tools, forward, geos=None):
        for key, index, shape in reversed(self.old if forward else self.new):
            tools[key]['geometry'].pop(index)
        for _, key, _ in self.removed if forward else self.added:
            del tools[key]
        for index, key, tool in self.added if forward else self.removed:
            tail = list(tools)[index:]
            tools[key] = dict(tool, geometry=[])
            for later in tail:
                tools[later] = tools.pop(later)
        for key, index, shape in self.new if forward else self.old:
            tools[key]['geometry'].insert(index, shape)
        for shape, pair in self.records.items():
            record = pair[int(forward)]
            if record is not None:
                shape.geo = record
            if geos is not None:
                if record is None:
                    geos.pop(shape, None)
                else:
                    geos[shape] = record


def _encode(value):
    if isinstance(value, BaseGeometry):
        return value.wkb_hex
    return repr(value)


def fingerprint(tools, units):
    # Storage order matters for both exposure and baseline logical references.
    digest = hashlib.sha256(units.upper().encode())
    for key, tool in tools.items():
        metadata = {k: v for k, v in tool.items() if k != 'geometry'}
        for value in [(key, metadata), *(shape.geo for shape in tool['geometry'])]:
            digest.update(json.dumps(value, default=_encode, sort_keys=True).encode())
            digest.update(b'\n')
    return digest.hexdigest()


def references(tools):
    return {'base%d' % i: shape_id(shape) for i, shape in enumerate(shapes(tools))}


def _translate(params, mapping):
    result = dict(params)
    if 'id' in params:
        result['id'] = mapping[params['id']]
    for key in ('against', 'exclude'):
        if key in params:
            if not isinstance(params[key], list):
                raise ValueError('Expected a list of shape references.')
            result[key] = [mapping[value] for value in params[key]]
    return result


class Recorder:
    def __init__(self, storage):
        self.data = dict(version=1, units=storage.units, baseline=fingerprint(storage.apertures, storage.units),
                         resolution=resolution(storage.app.options, storage),
                         operations=[], checkpoints=[])
        self.names = {value: key for key, value in references(storage.apertures).items()}
        self.resolution_changed = False

    def validate_resolution(self):
        if self.resolution_changed:
            raise ValueError('Editor resolution changed during this session. Start a new session to record.')

    def append(self, name, params, result, checkpoint):
        operations = self.data['operations']
        index = len(operations)
        logical = deepcopy(_translate(params, self.names))
        entry = dict(op=name, units=logical.pop('units'), params=logical)
        if result['created']:
            entry['as'] = self.names[result['created'][0]] = 'new%d' % index
        operations.append(entry)
        if checkpoint:
            self.data['checkpoints'].append(index)

    def truncate(self, index):
        del self.data['operations'][index:]
        self.data['checkpoints'] = [i for i in self.data['checkpoints'] if i < index]
        self.names = {identity: name for identity, name in self.names.items()
                      if not name.startswith('new') or int(name[3:]) < index}

    def save_recording(self, path):
        self.validate_resolution()
        if not self.data['operations']:
            raise ValueError('No successful operations to save.')
        Path(path).write_text(json.dumps(self.data, allow_nan=False, indent=2), encoding='utf-8')


def prepare(recording, editor, permission, font, adapter=None):
    """Dry-run the entire macro on detached wrappers before reserving editor history."""
    try:
        if isinstance(recording, (str, Path)):
            recording = json.loads(Path(recording).read_text(encoding='utf-8'))
        data = json.loads(json.dumps(recording, allow_nan=False))
        if not isinstance(data, dict) or set(data) != {
                'version', 'units', 'baseline', 'resolution', 'operations', 'checkpoints'}:
            raise ValueError('Invalid recording.')
        if type(data['version']) is not int or data['version'] != 1:
            raise ValueError('Unsupported recording version.')
        baseline = adapter.baseline if adapter else editor.storage_dict
        if data['units'] != editor.units or data['resolution'] != resolution(editor.app.options, adapter) or \
                data['baseline'] != fingerprint(baseline, editor.units):
            raise ValueError('Recording baseline does not match this layer.')
        entries = data['operations']
        checkpoints = data['checkpoints']
        if not isinstance(entries, list) or not entries or not isinstance(checkpoints, list) or any(
                type(i) is not int or not 0 <= i < len(entries) for i in checkpoints):
            raise ValueError('Invalid operations or checkpoints.')
        if checkpoints and not permission('capture'):
            raise ValueError('Capture is not permitted for local replay.')
        if adapter:
            storage = adapter.detached()
            operations = adapter.operations
        else:
            tools = {key: dict(tool, geometry=[copy(shape) for shape in tool['geometry']])
                     for key, tool in baseline.items()}
            storage = GerberStorage(tools, editor.app, editor.units)
            operations = OPERATIONS
        aliases = references(storage.apertures)
        items = []
        units = []
        for index, entry in enumerate(entries):
            unit = entry.pop('units')
            if not isinstance(unit, str) or unit.upper() not in ('MM', 'IN', 'INCH'):
                raise ValueError('Invalid operation units.')
            name, _, alias = resolve(entry, aliases, unit, operations)
            if not permission(name):
                raise ValueError('Operation %s is not permitted.' % name)
            params = _translate(entry['params'], aliases)
            if name == 'add_text':
                storage.font = font()
            result = operations[name](storage, dict(params, units=unit))
            if result['status'] != 'ok':
                raise ValueError('Operation %d: %s' % (index, result['message']))
            if result['created']:
                if alias != 'new%d' % index:
                    raise ValueError('Invalid creation reference.')
                aliases[alias] = result['created'][0]
            items.append(entry)
            units.append(unit)
        return items, units, checkpoints
    except (KeyError, TypeError, AttributeError, RecursionError, OverflowError) as exc:
        raise ValueError('Invalid recording or logical reference.') from exc
