"""Data-only Gerber macros. No session IDs, client requests or capture payloads."""
import hashlib
import json
from copy import copy, deepcopy
from math import isfinite
from pathlib import Path

from shapely.geometry.base import BaseGeometry

from appAutomation.Operations import OPERATIONS, bind_outputs, resolve, shapes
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
    """Changed records, tool definitions and membership, including frozen exposure order."""

    def __init__(self, before, after, geos, result):
        identities = set(result['created'] + result['changed'] + result['deleted'])
        self.old = _locations(before, identities)
        self.new = _locations(after, identities)
        if self.old == self.new:
            self.old = self.new = ()
        self.removed = [(i, k, dict(tool, geometry=[])) for i, (k, tool) in enumerate(before.items()) if k not in after]
        self.added = [(i, k, dict(tool, geometry=[])) for i, (k, tool) in enumerate(after.items()) if k not in before]
        self.metadata = {}
        for key in before.keys() & after.keys():
            old = {k: v for k, v in before[key].items() if k != 'geometry'}
            new = {k: v for k, v in after[key].items() if k != 'geometry'}
            if old != new:
                self.metadata[key] = (deepcopy(old), deepcopy(new))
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
        for key, pair in self.metadata.items():
            geometry = tools[key]['geometry']
            tools[key].clear()
            tools[key].update(deepcopy(pair[int(forward)]), geometry=geometry)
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
    for key in ('against', 'exclude', 'ids'):
        if key in params:
            if not isinstance(params[key], list):
                raise ValueError('Expected a list of shape references.')
            result[key] = [mapping[value] for value in params[key]]
    return result


_CAPTURE_OPTION_KEYS = ('bounds', 'resolution', 'grid', 'axes', 'background', 'overlay')


def _capture_options(options):
    # Only the per-checkpoint capture choices; the trigger flags stay implicit in the checkpoint index.
    # Policy bounds are storage units by this point (converted once in Automation.execute).
    if not isinstance(options, dict):
        return {}
    return {key: deepcopy(options[key]) for key in _CAPTURE_OPTION_KEYS if key in options}


def _validated_capture_options(options):
    """Strict shape for capture options read back from a macro file (untrusted data)."""
    if not isinstance(options, dict) or set(options) - set(_CAPTURE_OPTION_KEYS):
        raise ValueError('Invalid checkpoint capture options.')
    clean = {}
    if 'bounds' in options:
        bounds = options['bounds']
        if bounds is not None:
            if not isinstance(bounds, (list, tuple)) or len(bounds) != 4 or any(
                    type(v) not in (int, float) or not isfinite(v) for v in bounds) or \
                    not bounds[0] < bounds[2] or not bounds[1] < bounds[3]:
                raise ValueError('Invalid checkpoint capture bounds.')
            bounds = tuple(bounds)
        clean['bounds'] = bounds
    if 'resolution' in options:
        size = options['resolution']
        if not isinstance(size, (list, tuple)) or len(size) != 2 or any(
                type(v) is not int or not 0 < v <= 4096 for v in size):
            raise ValueError('Invalid checkpoint capture resolution.')
        clean['resolution'] = tuple(size)
    for key in ('grid', 'axes', 'overlay'):
        if key in options:
            if type(options[key]) is not bool:
                raise ValueError('Invalid checkpoint capture flags.')
            clean[key] = options[key]
    if 'background' in options:
        background = options['background']
        if not isinstance(background, str) or not background or len(background) > 64:
            raise ValueError('Invalid checkpoint capture background.')
        try:
            from PyQt6.QtGui import QColor
        except Exception:
            QColor = None
        if QColor is not None and not QColor.isValidColorName(background):
            raise ValueError('Invalid checkpoint capture background.')
        clean['background'] = background
    return clean


_GEOMETRY_SELECTION_RESETS = frozenset({'select_shape', 'select_by_size'})
_GEOMETRY_SELECTION_USES = frozenset({'invert_selection', 'delete_by_size'})


def _selection_dependent(entries, operations):
    """Whether a selection-dependent operation can see the initial selection.

    A full selection reset makes later operations independent of the baseline.
    Partial selection edits keep the baseline dependence until a reset.
    """
    for entry in entries:
        name = entry.get('op') if isinstance(entry, dict) else None
        if not isinstance(name, str) or name not in operations:
            continue
        if name in _GEOMETRY_SELECTION_RESETS:
            return False
        if name in _GEOMETRY_SELECTION_USES:
            return True
    return False


def _selection_references(storage, names):
    selected = []
    for shape in getattr(storage, 'selected', ()):
        alias = names.get(shape_id(shape))
        if alias is None:
            return None
        selected.append(alias)
    return selected


class Recorder:
    def __init__(self, storage):
        self.data = dict(version=1, units=storage.units, baseline=fingerprint(storage.apertures, storage.units),
                         resolution=resolution(storage.app.options, storage),
                         operations=[], checkpoints=[], checkpoint_options={})
        self.names = {value: key for key, value in references(storage.apertures).items()}
        if getattr(storage, 'kind', None) == 'geometry':
            selected = _selection_references(storage, self.names)
            if selected is None:
                raise ValueError('Geometry selection does not match the baseline shapes.')
            self.data['selection'] = selected
        self.resolution_changed = False

    def validate_resolution(self):
        if self.resolution_changed:
            raise ValueError('Editor resolution changed during this session. Start a new session to record.')

    def append(self, name, params, result, checkpoint, capture_options=None):
        operations = self.data['operations']
        index = len(operations)
        logical = deepcopy(_translate(params, self.names))
        entry = dict(op=name, units=logical.pop('units'), params=logical)
        if result['created']:
            entry['as'] = 'new%d' % index
            outputs = {}
            bind_outputs(outputs, entry['as'], result)
            self.names.update({identity: alias for alias, identity in outputs.items()})
        operations.append(entry)
        if checkpoint:
            self.data['checkpoints'].append(index)
            options = _capture_options(capture_options)
            if options:
                self.data.setdefault('checkpoint_options', {})[str(index)] = options

    def truncate(self, index):
        del self.data['operations'][index:]
        self.data['checkpoints'] = [i for i in self.data['checkpoints'] if i < index]
        self.data['checkpoint_options'] = {key: value for key, value in
                                            self.data.get('checkpoint_options', {}).items() if int(key) < index}
        self.names = {identity: name for identity, name in self.names.items()
                      if not name.startswith('new') or int(name[3:].split('[', 1)[0]) < index}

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
        if not isinstance(data, dict) or not {
                'version', 'units', 'baseline', 'resolution', 'operations', 'checkpoints'} <= set(data) or \
                set(data) - {'version', 'units', 'baseline', 'resolution', 'operations', 'checkpoints',
                             'selection', 'checkpoint_options'}:
            raise ValueError('Invalid recording.')
        if type(data['version']) is not int or data['version'] != 1:
            raise ValueError('Unsupported recording version.')
        if 'selection' in data and (not isinstance(data['selection'], list) or any(
                not isinstance(value, str) or not value for value in data['selection'])):
            raise ValueError('Invalid recording selection.')
        baseline = adapter.baseline if adapter else editor.storage_dict
        if data['units'] != editor.units:
            raise ValueError('Recording baseline units do not match this layer.')
        if data['resolution'] != resolution(editor.app.options, adapter):
            raise ValueError('Recording baseline resolution does not match this layer.')
        if data['baseline'] != fingerprint(baseline, editor.units):
            raise ValueError('Recording baseline content does not match this layer.')
        entries = data['operations']
        checkpoints = data['checkpoints']
        if not isinstance(entries, list) or not entries or not isinstance(checkpoints, list) or any(
                type(i) is not int or not 0 <= i < len(entries) for i in checkpoints):
            raise ValueError('Invalid operations or checkpoints.')
        if checkpoints and not permission('capture'):
            raise ValueError('Capture is not permitted for local replay.')
        raw_options = data.get('checkpoint_options', {})
        if not isinstance(raw_options, dict):
            raise ValueError('Invalid checkpoint capture options.')
        checkpoint_options = {}
        for key, options in raw_options.items():
            if not isinstance(key, str) or not key or any(ch not in '0123456789' for ch in key):
                raise ValueError('Invalid checkpoint capture options.')
            index = int(key)
            if str(index) != key or index not in checkpoints:
                raise ValueError('Invalid checkpoint capture options.')
            checkpoint_options[index] = _validated_capture_options(options)
        if adapter:
            storage = adapter.detached()
            operations = adapter.operations
        else:
            tools = {key: dict(tool, geometry=[copy(shape) for shape in tool['geometry']])
                     for key, tool in baseline.items()}
            storage = GerberStorage(tools, editor.app, editor.units)
            operations = OPERATIONS
        aliases = references(storage.apertures)
        if adapter and getattr(adapter, 'kind', None) == 'geometry' and \
                _selection_dependent(entries, operations):
            if 'selection' not in data:
                raise ValueError('Recording has no baseline selection for selection-dependent operations.')
            names = {identity: alias for alias, identity in aliases.items()}
            current = _selection_references(storage, names)
            if current is None or set(current) != set(data['selection']):
                raise ValueError('Recording baseline selection does not match this layer.')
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
                bind_outputs(aliases, alias, result)
            elif alias is not None:
                raise ValueError('Creation reference produced no shapes.')
            items.append(entry)
            units.append(unit)
        return items, units, checkpoints, checkpoint_options
    except (KeyError, TypeError, AttributeError, RecursionError, OverflowError) as exc:
        raise ValueError('Invalid recording or logical reference.') from exc
