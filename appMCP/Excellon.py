"""Typed Excellon editor parameters, in the batch's explicit units."""


def parameters(point):
    diameter = dict(type='number', exclusiveMinimum=0)
    return {
        'add_tool': dict(diameter=diameter),
        'add_drill': dict(diameter=diameter, position=point),
        'add_slot': dict(diameter=diameter, start=point, end=point),
    }
