"""Typed Excellon editor parameters, in the batch's explicit units."""



def parameters(point):
    diameter = dict(type='number', exclusiveMinimum=0)
    identity = dict(type='string', minLength=1)
    return {
        'add_tool': dict(diameter=diameter),
        'add_drill': dict(diameter=diameter, position=point),
        'add_slot': dict(diameter=diameter, start=point, end=point),
        'select_shape': dict(id=identity),
        'delete_shape': dict(id=identity),
        'move_shape': dict(id=identity, offset=point),
        'rotate': dict(id=identity, origin=point, angle=dict(type='number')),
        'mirror': dict(id=identity, origin=point, axis=dict(type='string', enum=['x', 'y'])),
        'scale': dict(id=identity, origin=point, factor=diameter),
        'resize_feature': dict(id=identity, diameter=diameter),
        'edit_slot': dict(id=identity, start=point, end=point),
        'select_features': dict(kind=dict(type='string', enum=['all', 'drill', 'slot'])),
        'duplicate': dict(id=identity, offset=point),
        'array': dict(id=identity, count=dict(type='integer', minimum=2, maximum=1000), offset=point),
        'circular_array': dict(id=identity, count=dict(type='integer', minimum=2, maximum=1000),
                               origin=point, angle=dict(type='number', exclusiveMinimum=-360, exclusiveMaximum=360)),
        'delete_tool': dict(diameter=diameter),
        'resize_tool': dict(diameter=diameter, new_diameter=diameter),
    }
