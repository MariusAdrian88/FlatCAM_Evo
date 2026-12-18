"""Batch-local names and the allowlist of native Gerber operations."""
from appEditors import grb_operations as ops


OPERATIONS = {
    'add_pad': ops.add_pad, 'add_track': ops.add_track, 'add_region': ops.add_region,
    'add_polygon': ops.add_polygon, 'add_rectangle': ops.add_rectangle, 'add_arc': ops.add_arc,
    'add_text': ops.add_text, 'delete_shape': ops.delete_shape,
}


def shapes(tools):
    for tool in tools.values():
        yield from tool['geometry']


def resolve(item, aliases, units):
    if not isinstance(item, dict) or set(item) - {'op', 'params', 'as'}:
        raise ValueError('Expected an operation with parameters.')
    name = item.get('op')
    if not isinstance(name, str) or name not in OPERATIONS:
        raise ValueError('Unsupported Gerber operation.')
    alias = item.get('as')
    if 'as' in item and (not isinstance(alias, str) or not alias or alias in aliases or name == 'delete_shape'):
        raise ValueError('Expected a unique creation alias.')
    params = item.get('params')
    if not isinstance(params, dict) or 'units' in params:
        raise ValueError('Supply parameters with units at batch level only.')
    params = dict(params, units=units)
    if name == 'delete_shape' and isinstance(params.get('id'), str):
        params['id'] = aliases.get(params['id'], params['id'])
    return name, params, alias
