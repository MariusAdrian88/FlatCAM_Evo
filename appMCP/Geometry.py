"""Typed Geometry editor parameters; execution belongs to Automation."""



def parameters(point):
    identity = dict(type='string', minLength=1)
    index = dict(type='integer', minimum=0)
    identities = dict(type='array', items=identity, minItems=2, uniqueItems=True)
    tolerance = dict(type='number', minimum=0)
    targets = dict(identities, minItems=1)
    limits = dict(type='array', items=tolerance, minItems=2, maxItems=2)
    ranges = dict(type='object', properties=dict(area=limits, length=limits),
                  minProperties=1, additionalProperties=False,
                  description='Inclusive ranges: area in squared request units, length in request units.')
    return {
        'add_path': dict(points=dict(type='array', items=point, minItems=2)),
        'paint': dict(id=identity, diameter=dict(type='number', exclusiveMinimum=0),
                      overlap=dict(type='number', minimum=0, exclusiveMaximum=100, description='Percent'),
                      angle=dict(type='number', minimum=0, exclusiveMaximum=180, description='Degrees')),
        'add_polygon': dict(points=dict(type='array', items=point, minItems=3)),
        'add_circle': dict(center=point, radius=dict(type='number', exclusiveMinimum=0)),
        'add_rectangle': dict(start=point, end=point),
        'add_arc': dict(center=point, radius=dict(type='number', exclusiveMinimum=0),
                        start_angle=dict(type='number'), end_angle=dict(type='number'),
                        direction=dict(type='string', enum=['cw', 'ccw'])),
        'bend': dict(id=identity, index=index, mode=dict(type='integer', minimum=1, maximum=5)),
        'buffer': dict(id=identity, distance=dict(type='number'),
                       join_style=dict(type='string', enum=['round', 'mitre', 'bevel'])),
        'simplify': dict(id=identity, tolerance=tolerance),
        'explode': dict(id=identity),
        'split_path': dict(id=identity, position=point, tolerance=tolerance),
        'join_paths': dict(ids=identities, tolerance=tolerance),
        'invert_selection': {},
        'union': dict(ids=identities),
        'intersection': dict(ids=identities),
        'difference': dict(ids=identities),
        'select_by_size': dict(ranges=ranges),
        'delete_by_size': dict(ranges=dict(ranges, description=(
            'Filter the current selection, or all shapes when selection is empty. '
            'Area uses squared request units; length uses request units.'))),
        'resize_circles': dict(ids=targets, diameter=dict(type='number', exclusiveMinimum=0)),
        'cut_path': dict(id=identity, against=targets),
        'subtract_keep': dict(id=identity, against=targets),
        'erase': dict(ids=targets, offset=point),
        'polygonize': dict(ids=targets),
        'stamp_copies': dict(id=identity, offsets=dict(
            type='array', items=point, minItems=1, maxItems=1000,
            description='Independent displacement vectors from the unchanged source shape.')),
        'add_text': dict(position=point, text=dict(type='string', minLength=1),
                         font=dict(type='string', minLength=1), size=dict(
                             type='number', exclusiveMinimum=0, description='Font size in points.'),
                         style=dict(type='string', enum=['regular', 'bold', 'italic', 'bi'])),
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
