"""Typed Geometry editor parameters; execution belongs to Automation."""


def parameters(point):
    identity = dict(type='string', minLength=1)
    return {
        'add_path': dict(points=dict(type='array', items=point, minItems=2)),
        'add_polygon': dict(points=dict(type='array', items=point, minItems=3)),
        'select_shape': dict(id=identity),
        'move_shape': dict(id=identity, offset=point),
        'rotate': dict(id=identity, origin=point, angle=dict(type='number')),
        'mirror': dict(id=identity, origin=point, axis=dict(type='string', enum=['x', 'y'])),
        'delete_shape': dict(id=identity),
    }
