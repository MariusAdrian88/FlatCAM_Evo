"""Typed Gerber aperture, track and region adjustments."""


POINT = dict(type='array', items=dict(type='number'), minItems=2, maxItems=2)
IDENTITY = dict(type='string', minLength=1)
POSITIVE = dict(type='number', exclusiveMinimum=0)
INDEX = dict(type='integer', minimum=0)
BOUNDS = dict(type='array', items=dict(type='number'), minItems=4, maxItems=4)
IDS = dict(type='array', items=IDENTITY, minItems=1, uniqueItems=True)


def _schema(fields, required, guarded=False):
    fields = dict(fields)
    if guarded:
        fields.update(minimum=POSITIVE, against=dict(type='array', items=IDENTITY, minItems=1),
                      exclude=dict(type='array', items=IDENTITY))
    result = dict(type='object', properties=fields, required=required, additionalProperties=False)
    if guarded:
        result['dependentRequired'] = dict(minimum=['against'], against=['minimum'],
                                           exclude=['minimum', 'against'])
    return result


SCHEMAS = {
    'bend': _schema(dict(id=IDENTITY, index=INDEX, position=POINT), ['id', 'index', 'position']),
    'difference_keep': _schema(dict(ids=dict(IDS, minItems=2)), ['ids']),
    'invert_selection': _schema(dict(ids=dict(IDS, minItems=0)), ['ids']),
    'join_paths': _schema(dict(ids=dict(IDS, minItems=2)), ['ids']),
    'snap_to_grid': _schema(dict(ids=IDS, grid_x=POSITIVE, grid_y=POSITIVE), ['ids', 'grid_x', 'grid_y']),
    'transcode_aperture': _schema(dict(ids=IDS, aperture=dict(type=['integer', 'string'])), ['ids', 'aperture']),
    'clip': _schema(dict(bounds=BOUNDS), ['bounds']),
    'clip_replace_pad': _schema(dict(bounds=BOUNDS), ['bounds']),
    'stretch': _schema(dict(bounds=BOUNDS, offset=POINT), ['bounds', 'offset']),
    'drawn_pads_to_flashes': _schema(dict(ids=IDS, tolerance=POSITIVE), ['ids', 'tolerance']),
    'delete_marked_polygons': _schema(dict(ids=IDS), ['ids']),
    'erase': _schema(dict(ids=IDS, points=dict(type='array', items=POINT, minItems=4)), ['ids', 'points']),
    'polygonize': _schema(dict(ids=IDS), ['ids']),
    'add_semidisc': _schema(dict(center=POINT, radius=POSITIVE, start=dict(type='number'),
                                stop=dict(type='number'), direction=dict(type='string', enum=['cw', 'ccw']),
                                polarity=dict(type='string', enum=['dark', 'clear'])),
                            ['center', 'radius', 'start', 'stop', 'direction']),
    'renumber_apertures': _schema(dict(start=dict(type='integer', minimum=10)), ['start']),
    'round_sizes': _schema(dict(decimals=dict(type='integer', minimum=0, maximum=9)), ['decimals']),
    'merge_duplicate_apertures': _schema({}, []),
    'snowman_fillets': _schema(dict(ids=IDS, size_percent=POSITIVE,
                                   position_percent=dict(type='number', minimum=0)),
                               ['ids', 'size_percent', 'position_percent']),
    'join_shapes': _schema(dict(ids=dict(type='array', items=IDENTITY, minItems=2, uniqueItems=True)),
                           ['ids']),
    'split_shape': _schema(dict(id=IDENTITY), ['id']),
    'select_by_size': _schema(dict(metric=dict(type='string', enum=['area', 'width', 'height']),
                                  minimum=dict(type='number', minimum=0),
                                  maximum=dict(type='number', minimum=0)),
                             ['metric', 'minimum', 'maximum']),
    'delete_unused_apertures': _schema({}, []),
    'scale': _schema(dict(id=IDENTITY, xfactor=POSITIVE, yfactor=POSITIVE, origin=POINT),
                     ['id', 'xfactor', 'yfactor', 'origin'], True),
    'simplify': _schema(dict(id=IDENTITY, tolerance=POSITIVE), ['id', 'tolerance'], True),
    'add_elbow': _schema(dict(start=POINT, end=POINT, width=POSITIVE,
                             angle=dict(type='integer', enum=[45, 90]),
                             lead=dict(type='string', enum=['x', 'y'])),
                         ['start', 'end', 'width', 'angle', 'lead']),
    'replace_path': _schema(dict(id=IDENTITY, points=dict(type='array', items=POINT, minItems=2)),
                            ['id', 'points'], True),
    'edit_vertex': _schema(dict(id=IDENTITY, index=INDEX, position=POINT), ['id', 'index', 'position'], True),
    'insert_vertex': _schema(dict(id=IDENTITY, index=INDEX, position=POINT), ['id', 'index', 'position'], True),
    'delete_vertex': _schema(dict(id=IDENTITY, index=INDEX), ['id', 'index'], True),
    'buffer_shape': _schema(dict(id=IDENTITY, distance=dict(type='number')), ['id', 'distance'], True),
}
for _name in ('add_aperture', 'edit_aperture'):
    SCHEMAS[_name] = _schema(dict(
        aperture=dict(type='integer', minimum=10) if _name == 'add_aperture' else dict(type=['integer', 'string']),
        shape=dict(type='string', enum=['C', 'R', 'O']), diameter=POSITIVE, width=POSITIVE, height=POSITIVE),
        ['aperture', 'shape'])
    SCHEMAS[_name]['oneOf'] = [
        dict(required=['diameter'], properties=dict(shape=dict(const='C'), width=False, height=False)),
        dict(required=['width', 'height'], properties=dict(shape=dict(enum=['R', 'O']), diameter=False)),
    ]
