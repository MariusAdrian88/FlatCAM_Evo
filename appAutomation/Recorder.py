"""Data-only Gerber macros. No session IDs, client requests or capture payloads."""
import hashlib
import json
from copy import copy, deepcopy
from pathlib import Path

from shapely.geometry.base import BaseGeometry

from appAutomation.Operations import OPERATIONS, resolve, shapes
from appEditors.grb_operations import GerberStorage, shape_id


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
                         operations=[], checkpoints=[])
        self.names = {value: key for key, value in references(storage.apertures).items()}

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
        if not self.data['operations']:
            raise ValueError('No successful operations to save.')
        Path(path).write_text(json.dumps(self.data, allow_nan=False, indent=2), encoding='utf-8')


def prepare(recording, editor, permission, font):
    """Dry-run the entire macro on detached wrappers before reserving editor history."""
    try:
        if isinstance(recording, (str, Path)):
            recording = json.loads(Path(recording).read_text(encoding='utf-8'))
        data = json.loads(json.dumps(recording, allow_nan=False))
        if not isinstance(data, dict) or set(data) != {'version', 'units', 'baseline', 'operations', 'checkpoints'}:
            raise ValueError('Invalid recording.')
        if type(data['version']) is not int or data['version'] != 1:
            raise ValueError('Unsupported recording version.')
        if data['units'] != editor.units or data['baseline'] != fingerprint(editor.storage_dict, editor.units):
            raise ValueError('Recording baseline does not match this layer.')
        entries = data['operations']
        checkpoints = data['checkpoints']
        if not isinstance(entries, list) or not entries or not isinstance(checkpoints, list) or any(
                type(i) is not int or not 0 <= i < len(entries) for i in checkpoints):
            raise ValueError('Invalid operations or checkpoints.')
        tools = {key: dict(tool, geometry=[copy(shape) for shape in tool['geometry']])
                 for key, tool in editor.storage_dict.items()}
        storage = GerberStorage(tools, editor.app, editor.units)
        aliases = references(tools)
        items = []
        units = []
        for index, entry in enumerate(entries):
            unit = entry.pop('units')
            if not isinstance(unit, str) or unit.upper() not in ('MM', 'IN', 'INCH'):
                raise ValueError('Invalid operation units.')
            name, _, alias = resolve(entry, aliases, unit)
            if not permission(name):
                raise ValueError('Operation %s is not permitted.' % name)
            params = _translate(entry['params'], aliases)
            if name == 'add_text':
                storage.font = font()
            result = OPERATIONS[name](storage, dict(params, units=unit))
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
