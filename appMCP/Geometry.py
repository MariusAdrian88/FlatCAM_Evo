"""Typed Geometry editor parameters; execution belongs to Automation."""



def parameters(point):
    identity = dict(type='string', minLength=1)
    index = dict(type='integer', minimum=0)
    return {
        'add_path': dict(points=dict(type='array', items=point, minItems=2)),
        'add_polygon': dict(points=dict(type='array', items=point, minItems=3)),
        'add_circle': dict(center=point, radius=dict(type='number', exclusiveMinimum=0)),
        'add_rectangle': dict(start=point, end=point),
        'replace_path': dict(id=identity, points=dict(type='array', items=point, minItems=2)),
        'edit_vertex': dict(id=identity, index=index, position=point),
        'insert_vertex': dict(id=identity, index=index, position=point),
        'delete_vertex': dict(id=identity, index=index),
        'select_shape': dict(id=identity),
        'move_shape': dict(id=identity, offset=point),
        'rotate': dict(id=identity, origin=point, angle=dict(type='number')),
        'mirror': dict(id=identity, origin=point, axis=dict(type='string', enum=['x', 'y'])),
        'scale': dict(id=identity, origin=point, factor=dict(type='number', exclusiveMinimum=0)),
        'duplicate': dict(id=identity, offset=point),
        'array': dict(id=identity, count=dict(type='integer', minimum=2, maximum=1000), offset=point),
        'delete_shape': dict(id=identity),
    }
