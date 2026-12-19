"""Batch-local names and the allowlist of native Gerber operations."""
from copy import deepcopy

from appEditors import grb_operations as ops


OPERATIONS = {
    'add_pad': ops.add_pad, 'add_track': ops.add_track, 'add_region': ops.add_region,
    'add_polygon': ops.add_polygon, 'add_rectangle': ops.add_rectangle, 'add_arc': ops.add_arc,
    'add_text': ops.add_text, 'delete_shape': ops.delete_shape,
    'move_shape': ops.move_shape, 'resize_pad': ops.resize_pad, 'change_track_width': ops.change_track_width,
    'rotate': ops.rotate, 'mirror': ops.mirror, 'duplicate': ops.duplicate, 'delete_aperture': ops.delete_aperture,
    'add_aperture': ops.add_aperture, 'edit_aperture': ops.edit_aperture,
    'replace_path': ops.replace_path, 'edit_vertex': ops.edit_vertex, 'insert_vertex': ops.insert_vertex,
    'delete_vertex': ops.delete_vertex, 'buffer_shape': ops.buffer_shape,
}


def capture_policy(request):
    policy = request.get('capture', {})
    if not isinstance(policy, dict) or set(policy) - {
            'checkpoints', 'batch_end', 'validation_failure', 'bounds', 'resolution',
            'grid', 'axes', 'background', 'overlay'}:
        raise ValueError('Invalid capture options.')
    indices = policy.get('checkpoints', [])
    if not isinstance(indices, list) or any(type(i) is not int or not 0 <= i < len(request['operations'])
                                             for i in indices):
        raise ValueError('Expected zero-based capture checkpoints.')
    for key in ('batch_end', 'validation_failure', 'grid', 'axes', 'overlay'):
        if key in policy and type(policy[key]) is not bool:
            raise ValueError('Expected boolean capture flags.')
    return deepcopy(policy)


def shapes(tools):
    for tool in tools.values():
        yield from tool['geometry']


def resolve(item, aliases, units, operations=OPERATIONS):
    if not isinstance(item, dict) or set(item) - {'op', 'params', 'as'}:
        raise ValueError('Expected an operation with parameters.')
    name = item.get('op')
    if not isinstance(name, str) or name not in operations:
        raise ValueError('Unsupported operation for this target.')
    alias = item.get('as')
    if 'as' in item and (not isinstance(alias, str) or not alias or alias in aliases or
                         name in ('add_tool', 'add_aperture') or
                         not (name.startswith('add_') or name == 'duplicate')):
        raise ValueError('Expected a unique creation alias.')
    params = item.get('params')
    if not isinstance(params, dict) or 'units' in params:
        raise ValueError('Supply parameters with units at batch level only.')
    params = dict(params, units=units)
    if isinstance(params.get('id'), str):
        params['id'] = aliases.get(params['id'], params['id'])
    for key in ('against', 'exclude'):
        if isinstance(params.get(key), list):
            params[key] = [aliases.get(i, i) if isinstance(i, str) else i for i in params[key]]
    return name, params, alias
