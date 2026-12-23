"""
Change the shapes of a Gerber, Excellon or Geometry object without an editor, with the load, change and save
functions of the editors. load() and run() work on a copy; save() builds the new content in a worker and puts it
into the object as 1 undo step.
"""
import builtins
import gettext
import hashlib
import logging
from collections import Counter
from concurrent.futures import Future
from copy import copy, deepcopy
from functools import partial
from math import isclose
from time import monotonic
from types import SimpleNamespace

import numpy as np
import shapely
from PyQt6 import QtCore
from shapely import GEOSException, Point, box
from shapely.affinity import scale
from shapely.geometry.base import BaseGeometry

from appAutomation.Automation import view_rect
from appAutomation.EditorTargets import ExcellonTarget, GeometryTarget
from appAutomation.Inspector import QUERIES
from appAutomation.Operations import OPERATIONS, bind_outputs, resolve
from appCommon.Common import GracefulException
from appWorkerStack import StopRequest
from appCommon.tool_diameter import same_diameter
from appEditors.appExcEditor import (AppExcEditor, build_edited_excellon, excellon_save_context,
                                     load_excellon_shapes, native_feature_properties)
from appEditors.appGeoEditor import (AppGeoEditor, apply_edited_geometry, build_edited_geometry, geometry_snapshot,
                                     load_geometry_shapes)
from appEditors.appGerberEditor import (AppGerberEditor, DrawToolShape as GerberShape, gerber_save_context,
                                        is_clear_record, make_edited_gerber)
from appEditors.grb_operations import GerberStorage, shape_id
from appParsers.ParseGerber import update_scale_metadata
from appHandlers.appHistory import (SnapshotStep, history_of, object_state, restore_object_state, states_equal)
from camlib import ApertureMacro, deepcopy_keep_geometry

if '_' not in builtins.__dict__:
    _ = gettext.gettext

log = logging.getLogger('base')

KINDS = ('gerber', 'excellon', 'geometry')
# the read-only operations that run() accepts beside the changes
QUERY_NAMES = tuple(QUERIES)
MAX_REFS = 20
MAX_ROWS = 100
BUSY_RETRY_MS = 50
BUSY_LIMIT_S = 10

_NUMBER = dict(type='number')
_GET_SHAPES = dict(
    offset=dict(type='integer', minimum=0), limit=dict(type='integer', minimum=1, maximum=MAX_ROWS),
    at=dict(type='array', items=_NUMBER, minItems=2, maxItems=2), tolerance=dict(type='number', minimum=0),
    area=dict(type='array', items=_NUMBER, minItems=4, maxItems=4))
# the parameters of get_shapes, the query of the kinds that have no Gerber queries
GET_SHAPES_SCHEMAS = {
    'excellon': dict(type='object', additionalProperties=False,
                     properties=dict(_GET_SHAPES, diameter=dict(type='number', exclusiveMinimum=0))),
    'geometry': dict(type='object', additionalProperties=False, properties=_GET_SHAPES),
}


class ShapeError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ShapeSet(SimpleNamespace):
    """
    The shapes of 1 object as editor shapes, detached from the object: kind, app, units (of the shapes), apertures
    (the editor storage), selected, font, source (the object).
    """


class _Defaults(dict):
    factory_defaults = None


class _AppSnapshot:
    """The App for a worker: the options and the units as the GUI thread had them when the save started."""

    def __init__(self, app, units):
        self._app = app
        self.options = deepcopy(app.options.copy())
        self.defaults = _Defaults(deepcopy(dict(app.defaults.defaults)))
        self.defaults.factory_defaults = app.defaults.factory_defaults
        self.app_units = units
        self.decimals = app.decimals

    def __getattr__(self, name):
        return getattr(self._app, name)


# ----------------------------------------------------------------------------------------------------------------------
# Load
# ----------------------------------------------------------------------------------------------------------------------
def load(app, obj, tool=None):
    """The shapes of the object (a ShapeSet). GUI thread. The object is not changed."""
    kind = obj.kind
    if kind not in KINDS:
        raise ValueError('Not editable: %s' % obj.obj_options['name'])
    if obj.obj_options.get('photocarve'):
        raise ValueError(_("Regenerate photo engraving instead of editing certified paths."))
    shapes = ShapeSet(kind=kind, app=app, units=app.app_units.upper(), apertures={}, selected=[], font=None,
                      source=obj, tool=None, warnings=[], bounds=None, cache={},
                      state=object_state(obj), app_units=app.app_units, obj_units=obj.units,
                      converted=False, as_regions=False, polygons=0, plated=[],
                      project=app.projects.active if app.projects is not None else None,
                      to_attributes=deepcopy(vars(obj).get('to_attributes') or {}))
    _load_kind(shapes, obj, tool)
    shapes.original = _content(shapes)
    # the shapes as they are now: a later change of a shape does not change these copies
    shapes.before = []
    for key, shape in _entries(shapes):
        kept = SimpleNamespace(geo=dict(shape.geo)) if kind == 'gerber' else copy(shape)
        shapes.before.append((key, kept))
    return shapes


def _load_kind(shapes, obj, tool):
    if shapes.kind == 'gerber':
        _load_gerber(shapes, obj)
    elif shapes.kind == 'excellon':
        _load_excellon(shapes, obj)
    else:
        _load_geometry(shapes, obj, tool)


def _load_gerber(shapes, obj):
    # 2 is the Native load: it falls back to the Apertures load when the file order is not known
    tools, native, regions = AppGerberEditor.select_load_tools(obj, 2)
    for code, aperture in tools.items():
        record = AppGerberEditor.add_apertures(code, aperture)[1]
        copied = deepcopy_keep_geometry({k: v for k, v in record.items() if k != 'geometry'})
        copied['geometry'] = [GerberShape(deepcopy_keep_geometry(s.geo)) for s in record.get('geometry', ())]
        shapes.apertures[code] = copied
    # plot() takes an object for one in the units of the application: the result is in these units
    factor = _length_factor(obj.units or shapes.units, shapes.units)
    if factor != 1.0:
        _scale_gerber(shapes, factor)
    shapes.native, shapes.regions = native, regions
    if not native and any(record.get('clear') is not None for aperture in obj.tools.values()
                          for record in aperture.get('geometry', ())):
        shapes.warnings.append('The clear features become part of the shapes, and their polarity is lost.')


def _length_factor(source, target):
    lengths = {'MM': 1.0, 'IN': 25.4, 'INCH': 25.4}
    return lengths[source.upper()] / lengths[target.upper()]


def _scale_gerber(shapes, factor):
    """Convert the copied records and aperture dimensions, in place."""
    # sizes, holes, the scale of the macros and the shape of the blocks, as a unit conversion of the object does
    metadata = SimpleNamespace(tools=shapes.apertures, export_as_regions=False)
    update_scale_metadata(metadata, factor, factor)
    shapes.converted, shapes.as_regions = True, metadata.export_as_regions
    for aperture in shapes.apertures.values():
        for shape in aperture['geometry']:
            for name in ('solid', 'clear', 'follow'):
                if shape.geo.get(name) is not None:
                    shape.geo[name] = scale(shape.geo[name], factor, factor, origin=(0, 0))


def _load_excellon(shapes, obj):
    loaded = load_excellon_shapes(shapes.app, obj)
    shapes.loaded = loaded
    shapes.units = loaded.units
    shapes.apertures = {key: {'geometry': list(store.get_objects())} for key, store in loaded.storage.items()}
    shapes.editor = SimpleNamespace(app=shapes.app, units=loaded.units, edited_obj=SimpleNamespace(
        _fixed_steps=getattr(obj, '_fixed_steps', None)))
    factor = _length_factor(obj.units, loaded.units)
    shapes.plated = [(number, tool['tooldia'] * factor, tool.get('plated')) for number, tool in obj.tools.items()]
    # (attributes, data) of each tool. The data are large and every hole of the tool is named with them: 1 short value
    shapes.tool_data = {number: (_canon(tool.get('attributes') or {}),
                                 hashlib.sha1(repr(_canon(tool.get('data') or {})).encode()).hexdigest())
                        for number, tool in obj.tools.items()}


def _load_geometry(shapes, obj, tool):
    if not obj.tools:
        raise ValueError(_("No tool in the Geometry object."))
    numbers = ', '.join(str(number) for number in obj.tools)
    if tool is None:
        tool = next(iter(obj.tools))
        if len(obj.shared_tools(tool)) != len(obj.tools):
            raise ValueError('The tools have different shapes. Supply tool: %s.' % numbers)
    elif tool not in obj.tools:
        raise ValueError('tool: no tool %s. Use %s.' % (tool, numbers))
    if obj.units:
        shapes.units = obj.units.upper()
    shapes.tool = tool
    shared = obj.shared_tools(tool)
    shapes.definition = (tuple(sorted(shared, key=str)), round(float(obj.tools[tool]['tooldia']), 6))
    shapes.polygons = _polygons(obj.tools[tool]['solid_geometry'])
    shapes.apertures = {'geometry': {'geometry': load_geometry_shapes(shapes.app, obj, tool)}}
    dropped = _dropped(obj.tools[tool]['solid_geometry'])
    if dropped:
        shapes.warnings.append('%d points or invalid shapes are not kept.' % dropped)


def _dropped(geometry):
    """How many items of the geometry of a tool the editor load does not keep."""
    if isinstance(geometry, (list, tuple)):
        return sum(map(_dropped, geometry))
    if geometry is None:
        return 1
    if geometry.geom_type.startswith('Multi') or geometry.geom_type == 'GeometryCollection':
        return _dropped(list(geometry.geoms))
    return int(geometry.is_empty or not geometry.is_valid or geometry.geom_type == 'Point')


def _polygons(geometry):
    """How many filled polygons the geometry of a tool has."""
    if isinstance(geometry, (list, tuple)):
        return sum(map(_polygons, geometry))
    if geometry is None or geometry.is_empty:
        return 0
    if geometry.geom_type.startswith('Multi') or geometry.geom_type == 'GeometryCollection':
        return _polygons(list(geometry.geoms))
    return int(geometry.geom_type == 'Polygon' and geometry.is_valid)


def _content(shapes):
    """What the shapes hold now: the tool definitions and, per shape, its values without the file order."""
    definitions = {key: {k: copy(v) for k, v in tool.items() if k != 'geometry'}
                   for key, tool in shapes.apertures.items()}
    items = []
    for key, tool in shapes.apertures.items():
        for shape in tool['geometry']:
            if shapes.kind == 'gerber':
                # the file order and the ids of the operations are no change of the shape
                values = {k: v for k, v in shape.geo.items() if k != 'seq' and not k.startswith('_automation')}
            else:
                values = {k: copy(v) for k, v in vars(shape).items() if k != 'automation_id'}
            items.append((shape, key, values))
    return definitions, items


def _changes(shapes):
    """(True if anything differs from the load, the new and the changed shapes as [(key, shape)])."""
    definitions, items = _content(shapes)
    old_definitions, old_items = shapes.original
    old = {id(shape): (key, values) for shape, key, values in old_items}
    changed = [(key, shape) for shape, key, values in items
               if id(shape) not in old or old[id(shape)][0] != key or not states_equal(old[id(shape)][1], values)]
    differs = bool(changed) or [id(s) for s, _k, _v in items] != [id(s) for s, _k, _v in old_items] or \
        not states_equal(old_definitions, definitions)
    return differs, changed


# ----------------------------------------------------------------------------------------------------------------------
# References
# ----------------------------------------------------------------------------------------------------------------------
def _canon(value):
    """A value without object identity, for the hash of a reference."""
    if isinstance(value, float):
        return round(float(value), 6) + 0.0
    if isinstance(value, dict):
        return tuple(sorted((str(k), _canon(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(map(_canon, value))
    if isinstance(value, BaseGeometry):
        return _wkb([value])[0]
    if isinstance(value, ApertureMacro):
        # the other attributes hold the values of the last flash
        return value.name, value.raw.replace('\n', '').replace('\r', '').strip(' *')
    if value is None or isinstance(value, (str, int, bytes)):
        return value
    return _canon(vars(value)) if hasattr(value, '__dict__') else str(value)


def _wkb(geometries, normalize=False):
    if not geometries:
        return []
    values = np.empty(len(geometries), dtype=object)
    values[:] = geometries
    if normalize:
        values = shapely.normalize(values)
    return shapely.to_wkb(shapely.transform(values, lambda c: np.round(c, 6) + 0.0))


def _payloads(shapes, entries):
    """The values that name each shape of [(key, shape)]."""
    if shapes.kind == 'gerber':
        definitions = {}
        images = []
        for key, shape in entries:
            if key not in definitions:
                definitions[key] = _canon({k: v for k, v in shapes.apertures[key].items() if k != 'geometry'})
            images.append(shape.geo)
        # the composed copper can differ in the start and the direction of a ring, not in its shape
        parts = {}
        for name in ('solid', 'clear', 'follow'):
            found = [i for i, record in enumerate(images) if record.get(name) is not None and
                     (name != 'follow' or record[name].geom_type in ('Point', 'LineString'))]
            parts[name] = dict(zip(found, _wkb([images[i][name] for i in found], normalize=name != 'follow')))
        return [(str(key), definitions[key], is_clear_record(shape.geo),
                 _canon(shapes.to_attributes.get(shape.geo.get('to'))),
                 parts['solid'].get(i), parts['clear'].get(i), parts['follow'].get(i))
                for i, (key, shape) in enumerate(entries)]
    if shapes.kind == 'excellon':
        payloads = []
        for key, shape in entries:
            record = native_feature_properties(shape, key, 0)
            points = [record['center']] if record['type'] == 'drill' else record['endpoints']
            number = _tool_of(shapes, key, shape)
            plated = next((p for n, _width, p in shapes.plated if n == number), None)
            # the attributes and data tell 2 such tools apart; a save numbers the tools again, so not the number.
            # Always part of the ref: it must not change when the other tool is removed
            payloads.append((record['type'], round(float(key), 6), plated,
                             _canon(shapes.to_attributes.get(getattr(shape, '_exc_to_id', 0))),
                             _canon([list(point) for point in points]), *shapes.tool_data.get(number, (None, None))))
        return payloads
    geometries = [shape.geo for _key, shape in entries]
    rings = [i for i, g in enumerate(geometries) if g.geom_type in ('LinearRing', 'Polygon')]
    values = dict(enumerate(_wkb(geometries)))
    values.update(zip(rings, _wkb([geometries[i] for i in rings], normalize=True)))
    return [(shapes.definition, geometries[i].geom_type, values[i]) for i in range(len(geometries))]


def _tool_of(shapes, key, shape):
    """The number of the tool of the object that the shape belongs to now; None for a new diameter."""
    number = getattr(key, 'tool_id', None)
    if number is None:
        number = next((n for n, width, _p in shapes.plated if same_diameter(width, float(key))), None)
    # a tool with a new diameter: its shapes still name it
    return number if number is not None else getattr(getattr(shape, 'exc_source_diameter', None), 'tool_id', None)


def _references(shapes, entries):
    """[(reference, payload)] of [(key, shape)]; a shape that did not change is hashed 1 time."""
    def token(key, shape):
        return str(key), id(shape), id(shape.geo)

    missing = [(key, shape) for key, shape in entries if token(key, shape) not in shapes.cache]
    uid = shapes.source.history_uid
    for (key, shape), payload in zip(missing, _payloads(shapes, missing)):
        digest = hashlib.sha1(repr((uid, shapes.kind, payload)).encode()).hexdigest()[:12]
        # the shape and its geometry stay referenced, so their ids stay theirs
        shapes.cache[token(key, shape)] = (digest, payload, shape, shape.geo)
    return [shapes.cache[token(key, shape)][:2] for key, shape in entries]


def _entries(shapes):
    return [(key, shape) for key, tool in shapes.apertures.items() for shape in tool['geometry']]


def reference(shapes, key, shape):
    """The reference of 1 shape: the same after a save and a new load while the shape does not change."""
    return _references(shapes, [(key, shape)])[0][0]


def find(shapes, ref):
    """The shapes that have the reference, the one that was drawn last at the end."""
    entries = _entries(shapes)
    matches = [(shape, payload) for (_key, shape), (digest, payload) in zip(entries, _references(shapes, entries))
               if digest == ref]
    if any(payload != matches[0][1] for _shape, payload in matches):
        raise ShapeError('ambiguous', 'The ref %s names different shapes. Nothing changed.' % ref)
    if shapes.kind == 'gerber':
        matches.sort(key=lambda match: match[0].geo.get('seq', float('inf')))
    return [shape for shape, _payload in matches]


def _matching(shapes, ref, duplicates):
    found = find(shapes, ref) if isinstance(ref, str) else []
    if not found:
        raise ShapeError('not_found', 'Shape %s does not exist now. Find the shape again.' % str(ref)[:40])
    if len(found) > 1 and duplicates is None:
        raise ShapeError('ambiguous', '%d equal shapes have the ref %s. Supply duplicates: "one" or "all".'
                         % (len(found), ref))
    return found[-1:] if duplicates == 'one' else found


def _targets(shapes, params):
    """The parameters with shape ids in place of 'ref' / 'refs': 1 set for each shape of 'ref'."""
    params = dict(params)
    duplicates = params.pop('duplicates', None)
    if duplicates not in (None, 'one', 'all'):
        raise ValueError('duplicates: expected "one" or "all".')
    if 'refs' in params:
        refs = params.pop('refs')
        if not isinstance(refs, list):
            raise ValueError('refs: expected a list of shape refs.')
        params['ids'] = list(dict.fromkeys(shape_id(s) for ref in refs for s in _matching(shapes, ref, duplicates)))
    if 'ref' not in params:
        return [params]
    ref = params.pop('ref')
    return [dict(params, id=shape_id(shape)) for shape in _matching(shapes, ref, duplicates)]


# ----------------------------------------------------------------------------------------------------------------------
# Change and read
# ----------------------------------------------------------------------------------------------------------------------
def run(shapes, operations, units, every=False):
    """
    Run the operations on the copy. It stops at the first error.

    :return:    1 result per operation, with 'op' and 'index'; the last one has status 'error' after a failure
    """
    if shapes.kind == 'gerber':
        storage, table = GerberStorage(shapes.apertures, shapes.app, shapes.units), OPERATIONS
    else:
        storage = shapes
        table = (ExcellonTarget if shapes.kind == 'excellon' else GeometryTarget).operations
    aliases, results = {}, []
    for index, item in enumerate(operations):
        name = item.get('op')
        try:
            if name in QUERY_NAMES:
                result = query(shapes, name, item.get('params', {}), units, every)
            else:
                params = _targets(shapes, item['params'])
                result = None
                for variant in params:
                    name, variant, alias = resolve(dict(item, params=variant), aliases, units, table)
                    if name == 'add_text' and storage.font is None:
                        storage.font = _font(shapes.app)
                    answer = table[name](storage, variant)
                    result = answer if result is None else _joined(result, answer)
                    if answer['status'] != 'ok':
                        break
                    bind_outputs(aliases, alias, answer)
        except ShapeError as exc:
            result = dict(status='error', code=exc.code, message=str(exc))
        except (ValueError, TypeError, KeyError, OverflowError, GEOSException) as exc:
            result = dict(status='error', code='invalid_operation', message=str(exc))
        results.append(dict(result, op=name, index=index))
        if result['status'] != 'ok':
            break
        if result.get('bounds') is not None:
            box = tuple(result['bounds'])
            old = shapes.bounds or box
            shapes.bounds = (min(old[0], box[0]), min(old[1], box[1]), max(old[2], box[2]), max(old[3], box[3]))
    return results


def _joined(first, second):
    """The results of 1 operation on 2 shapes as 1 result."""
    if second['status'] != 'ok':
        return second
    joined = dict(first)
    for key in ('created', 'changed', 'deleted'):
        joined[key] = first[key] + second[key]
    boxes = [box for box in (first['bounds'], second['bounds']) if box is not None]
    if boxes:
        joined['bounds'] = tuple(fn(values) for fn, values in zip((min, min, max, max), zip(*boxes)))
    return joined


def _font(app):
    from appParsers.ParseFont import ParseFont

    font = ParseFont(app)
    font.get_fonts_by_types()
    return font


def query(shapes, name, params, units, every=False):
    """
    Read the shapes. Each row names its shape with 'ref'; equal shapes share 1 row with their 'count'.

    :param name:    a Gerber query of the editor; 'get_shapes' for Excellon and Geometry
    :param every:   give all rows; the caller makes the pages
    """
    params = _targets(shapes, params)[0]
    entries = _entries(shapes)
    if name == 'diagnostics' and shapes.kind != 'gerber':
        return _diagnostics(shapes, entries, params, units)
    if shapes.kind == 'gerber':
        refs = dict(zip((shape_id(shape) for _key, shape in entries),
                        (digest for digest, _payload in _references(shapes, entries))))
        result = QUERIES[name](GerberStorage(shapes.apertures, shapes.app, shapes.units), dict(params, units=units))
        if result['status'] != 'ok':
            return result
        for violation in result.get('violations', []) + [result.get('nearest') or {}]:
            if 'ids' in violation:
                violation['refs'] = [refs[i] for i in violation.pop('ids')]
        rows = result.get('shapes')
        if rows is None:
            return result
        rows = [(refs[row.pop('id')], row) for row in rows]
    else:
        if name != 'get_shapes' or set(params) - set(GET_SHAPES_SCHEMAS[shapes.kind]['properties']):
            raise ValueError('Use get_shapes with: %s.' % ', '.join(GET_SHAPES_SCHEMAS[shapes.kind]['properties']))
        factor = _length_factor(shapes.units, units)
        entries = _filtered(shapes, entries, params, units)
        rows = []
        for (key, shape), (digest, _payload) in zip(entries, _references(shapes, entries)):
            row = dict(type=shape.geo.geom_type, bounds=[v * factor for v in shape.geo.bounds])
            if shapes.kind == 'excellon':
                record = native_feature_properties(shape, key, 0)
                row.update(type=record['type'], diameter=float(key) * factor)
            rows.append((digest, row))
    merged = {}
    for digest, row in rows:
        if digest in merged:
            merged[digest]['count'] += 1
        else:
            merged[digest] = dict(row, ref=digest, count=1)
    if every:
        return dict(status='ok', shapes=list(merged.values()), total=len(rows))
    if shapes.kind == 'gerber':
        return dict(status='ok', shapes=list(merged.values())[:MAX_ROWS], total=len(rows))
    start = params.get('offset', 0)
    stop = start + min(params.get('limit', MAX_ROWS), MAX_ROWS)
    answer = dict(status='ok', shapes=list(merged.values())[start:stop], total=len(rows))
    if stop < len(merged):
        answer['next_offset'] = stop
    return answer


def all_ids(shapes):
    """The shape ids of all shapes, for a check of the whole object."""
    return [shape_id(shape) for _key, shape in _entries(shapes)]


def _diagnostics(shapes, entries, params, units):
    """The checks of the Geometry and Excellon editors: wrong or open contours, duplicates, wrong holes."""
    if set(params) - {'tolerance'}:
        raise ValueError('Expected only a tolerance.')
    tolerance = params.get('tolerance', 0.001 * _length_factor('MM', units)) * _length_factor(units, shapes.units)
    if shapes.kind == 'excellon':
        from appEditors.exc_plugins.ExcProperties import diagnose_features

        stores = {key: SimpleNamespace(get_objects=lambda found=tool['geometry']: found)
                  for key, tool in shapes.apertures.items()}
        report = diagnose_features(stores, None, tolerance)
        keys = ('empty', 'invalid', 'degenerate', 'duplicate', 'coincident', 'invalid_tools')
        return dict(status='ok', issues={key: len(report[key]) for key in keys},
                    drills=report['drills'], slots=report['slots'])

    from appEditors.appGeoEditor import AppGeoEditor

    keys = ('empty', 'zero_length', 'duplicate', 'invalid', 'open', 'near_endpoints')
    if not entries:
        return dict(status='ok', issues=dict.fromkeys(keys, 0))
    report = AppGeoEditor.diagnose_selected(
        SimpleNamespace(selected=[shape for _key, shape in entries], app=shapes.app), tolerance)
    refs = {id(shape): digest for (_key, shape), (digest, _payload) in zip(entries, _references(shapes, entries))}
    found = {key: list(dict.fromkeys(refs[id(shape)] for shape in report[key]))[:MAX_REFS]
             for key in ('duplicate', 'invalid', 'open')}
    return dict(status='ok', issues={key: len(report[key]) for key in keys},
                refs={key: value for key, value in found.items() if value})


def _filtered(shapes, entries, params, units):
    """The entries that get_shapes asks for: 'at' a point, in an 'area', with a 'diameter'."""
    to_shapes = _length_factor(units, shapes.units)
    tests = []
    if 'at' in params:
        point = Point([v * to_shapes for v in params['at']])
        tolerance = params.get('tolerance', 0.01 * _length_factor('MM', units)) * to_shapes
        tests.append((point, tolerance))
    if 'area' in params:
        left, bottom, right, top = (v * to_shapes for v in params['area'])
        if left >= right or bottom >= top:
            raise ValueError('area: expected increasing bounds [xmin, ymin, xmax, ymax].')
        tests.append((box(left, bottom, right, top), 0.0))
    kept = []
    for key, shape in entries:
        # 0.001 mm: a diameter that was converted from the other units has few digits
        if 'diameter' in params and not isclose(float(key), params['diameter'] * to_shapes,
                                                abs_tol=0.001 * _length_factor('MM', shapes.units)):
            continue
        footprint, radius = shape.geo, 0.0
        if shapes.kind == 'excellon':
            record = native_feature_properties(shape, key, 0)
            if record['type'] == 'drill':
                # a drill is drawn as a cross: the hole is the circle
                footprint, radius = Point(record['center']), float(key) / 2
        if all(footprint.distance(other) <= radius + tolerance for other, tolerance in tests):
            kept.append((key, shape))
    return kept


def _identity(shapes, payload):
    # a save can add tool data, but no tool attributes: the data do not make a shape a new one
    return payload[:-1] if shapes.kind == 'excellon' else payload


def _new_references(before, after):
    """The references of the shapes of 'after' that 'before' did not have, at most MAX_REFS."""
    same = Counter(payload for _digest, payload in _references(before, before.before))
    rest = []
    for digest, payload in _references(after, _entries(after)):
        if same[payload]:
            same[payload] -= 1
        else:
            rest.append((digest, payload))
    # only the shapes without an equal one are compared by less: a moved hole can lie on the hole of another tool
    old = Counter()
    for payload, count in same.items():
        old[_identity(before, payload)] += count
    found = []
    for digest, payload in rest:
        identity = _identity(after, payload)
        if old[identity]:
            old[identity] -= 1
        else:
            found.append(digest)
            if len(found) == MAX_REFS:
                break
    return found


def _saved(shapes, edited, app):
    """The shapes of the built object, as a load after the save gives them."""
    after = ShapeSet(**dict(vars(shapes), app=app, apertures={}, warnings=[], cache={},
                            to_attributes=deepcopy(vars(edited).get('to_attributes') or {}) or shapes.to_attributes))
    _load_kind(after, edited, shapes.tool)
    return after


# ----------------------------------------------------------------------------------------------------------------------
# Save
# ----------------------------------------------------------------------------------------------------------------------
def _error(code, message):
    return dict(status='error', code=code, message=message)


def _prepare(shapes):
    """The build of the new object, as a call that reads only copies. GUI thread."""
    app, obj = shapes.app, shapes.source
    if shapes.kind == 'gerber':
        context = gerber_save_context(_AppSnapshot(app, shapes.units), obj,
                                      options=deepcopy(dict(obj.obj_options)),
                                      loaded_as_regions=shapes.regions, native_load=shapes.native)
        if shapes.converted:
            context.gerber_obj.units = shapes.units
            context.gerber_obj.export_as_regions = shapes.as_regions or context.gerber_obj.export_as_regions
        records = {code: dict(tool, geometry=list(tool['geometry'])) for code, tool in shapes.apertures.items()}
        return partial(make_edited_gerber, context, obj.obj_options['name'], records)
    if shapes.kind == 'excellon':
        storage = {}
        for key, tool in shapes.apertures.items():
            storage[key] = AppGeoEditor.make_storage()
            storage[key].insert_many(tool['geometry'])
        context = excellon_save_context(app, obj, shapes.loaded)
        context.app = _AppSnapshot(app, app.app_units)
        return partial(build_edited_excellon, context, storage)
    source = geometry_snapshot(obj)
    source.app = _AppSnapshot(app, app.app_units)
    return partial(build_edited_geometry, source, shapes.tool, list(shapes.apertures['geometry']['geometry']))


APPLY = {'gerber': AppGerberEditor.apply_edited_gerber, 'excellon': AppExcEditor.apply_edited_excellon,
         'geometry': apply_edited_geometry}


def save(client, shapes, label, permissions):
    """
    Put the changed shapes into the object, as 1 undo step. GUI thread.

    :return:    Future of {'status': 'ok', 'changed', 'refs', 'total'[, 'warning']}, or 'removed' in place of 'total'
                if the change only removed shapes, or
                {'status': 'error', 'code', 'message'}. After an error, and when the future is cancelled, the object
                and the undo history are as they were.
    """
    app = shapes.app
    permissions = frozenset(permissions)
    future = Future()
    differs, changed = _changes(shapes)

    def done(changed_object, refs=(), warnings=()):
        result = dict(status='ok', changed=changed_object, refs=list(refs),
                      total=len(changed) if changed_object else 0)
        if changed_object and not changed:
            del result['total']
            result['removed'] = len(shapes.original[1]) - len(_entries(shapes))
        warnings = list(shapes.warnings) + list(warnings)
        if changed_object:
            warnings += _losses(shapes)
        if warnings:
            result['warning'] = ' '.join(warnings)
        return result

    if not differs:
        future.set_result(done(False))
        return future
    try:
        build = _prepare(shapes)
        snapshot = _AppSnapshot(app, app.app_units)
        before = ShapeSet(**dict(vars(shapes), apertures=shapes.original[0], cache={}))
    except Exception as exc:
        log.exception('ObjectShapes: the save could not start')
        future.set_result(_error('save_failed', 'The change could not be saved: %s. The object did not change.' % exc))
        return future

    def work():
        # the process shows the work in the status bar
        with app.proc_container.new('%s...' % _("Working")):
            edited = build()
            # most builds do not look at the request; only a long union does
            if app.abort_flag:
                raise GracefulException
            try:
                refs = _new_references(before, _saved(shapes, edited, snapshot))
            except Exception:
                log.exception('ObjectShapes: no refs for the saved shapes')
                refs = []
        return edited, refs

    handle = None
    deadline = 0
    stop = StopRequest(app.cleanup)     # the flag is cleared when the tasks end, before the save looks

    def finished(task):
        nonlocal deadline
        if task is not handle:
            return
        app.workers.task_finished.disconnect(finished)
        deadline = monotonic() + BUSY_LIMIT_S
        QtCore.QTimer.singleShot(0, attempt)

    def attempt():
        try:
            busy = app.projects is not None and app.projects.is_busy()
            stopped = stop.pressed
            if not stopped and app.call_source == 'app' and not client.closed and not future.cancelled() and \
                    (busy or app.save_in_progress or app.project_save_pending):
                if monotonic() < deadline:
                    QtCore.QTimer.singleShot(BUSY_RETRY_MS, attempt)
                    return
                if future.set_running_or_notify_cancel():
                    future.set_result(_error('busy', 'FlatCAM is busy. Try again later.'))
            # from here the call can not be cancelled, and nothing runs the event loop
            elif future.set_running_or_notify_cancel():
                future.set_result(_commit(client, shapes, label, permissions, handle, done, stop.pressed))
        except Exception as exc:
            log.exception('ObjectShapes: the save failed')
            if not future.done():
                future.set_result(_error('save_failed', 'The change could not be saved: %s' % exc))
        stop.close()

    app.workers.task_finished.connect(finished)
    handle = app.workers.submit(work, report=False)
    return future


def _losses(shapes):
    """What the save does not keep, for the result of a change."""
    warnings = []
    if shapes.kind == 'excellon':
        # the save keeps each hole in its own tool; its storage key can name another tool of the same new width
        kept = {getattr(getattr(shape, 'exc_source_diameter', None), 'tool_id', None) or _tool_of(shapes, key, shape)
                for key, shape in _entries(shapes)}
        warnings += ['Tool %s has no holes and was removed.' % number
                     for number, _width, _plated in shapes.plated if number not in kept]
    if shapes.polygons:
        warnings.append('Filled polygons are kept as outlines only.')
    return warnings


def _refusal(client, shapes, permissions):
    """Why the change can not be made now, or None."""
    app, obj = shapes.app, shapes.source
    if client.closed:
        return _error('cancelled', 'The call was cancelled. The object did not change.')
    for permission in sorted(permissions):
        try:
            client.require(permission)
        except PermissionError as exc:
            return _error('permission_denied', str(exc))
    if app.call_source != 'app' or client.runner.session:
        return _error('user_editing', client.editing_text())
    history = history_of(app)
    project = app.projects.active if app.projects is not None else None
    changed = _error('object_changed', 'The object or the project changed during the save. Nothing changed. '
                                       'Try again.')
    if project is not shapes.project or app.app_units != shapes.app_units:
        return changed
    unavailable = _error('history_unavailable', 'The Undo history can not record a change now. Nothing changed.')
    if not history.is_recording():
        return unavailable
    # an Undo of a deletion makes a new object with the same history_uid
    if history.find(shapes.state['history_uid']) is not obj:
        return changed
    if history._group is not None or history.blocked_reason():
        return unavailable
    if obj.units != shapes.obj_units or not states_equal(object_state(obj), shapes.state):
        return changed
    return None


def _commit(client, shapes, label, permissions, handle, done, aborted):
    """Check and make the change in 1 call without an event loop."""
    app, obj = shapes.app, shapes.source
    stopped = _error('cancelled', 'The user stopped the task. The object did not change.')
    # directly before the change: the request can come after the build, or while the save waited
    if aborted or isinstance(handle.exception(), GracefulException):
        return stopped
    refusal = _refusal(client, shapes, permissions)
    if refusal is not None:
        return refusal
    if handle.exception() is not None:
        return _error('save_failed', 'The change could not be saved: %s. The object did not change.'
                      % handle.exception())
    history = history_of(app)
    dirty = app.should_we_save
    follow = obj.follow if shapes.kind == 'gerber' else None
    indexes = obj.shape_indexes_dict if shapes.kind == 'excellon' else None
    edited, refs = handle.result()
    step = None
    try:
        with history.restoring_stacks():
            APPLY[shapes.kind](obj, edited)
            if shapes.kind == 'gerber':
                obj.units = shapes.units
            after = object_state(obj)
            if not states_equal(shapes.state, after):
                step = SnapshotStep(label, [(obj.history_uid, shapes.state, after)])
                history.push(step)
                if not history.undo_stack or history.undo_stack[-1] is not step:
                    raise RuntimeError('The Undo history did not record the change')
    except Exception as exc:
        log.exception('ObjectShapes: the change could not be made')
        try:
            restore_object_state(obj, shapes.state)
            if shapes.kind == 'gerber':
                obj.follow = follow
            elif shapes.kind == 'excellon':
                obj.shape_indexes_dict = indexes
        except Exception:
            log.exception('ObjectShapes: the object could not be restored')
            return _error('save_failed', 'The change failed, and the object could not be restored. '
                                         'Use undo or reload the project.')
        app.should_we_save = dirty
        return _error('save_failed', 'The change could not be saved: %s. The object did not change.' % exc)
    if step is None:
        app.should_we_save = dirty
        return done(False)
    app.should_we_save = True
    client.steps[step] = permissions
    warnings = []
    try:
        _show(client, shapes)
    except Exception as exc:
        log.exception('ObjectShapes: the changed object could not be shown')
        warnings.append('The change is saved, but the view could not be updated: %s' % exc)
    return done(True, refs, warnings)


def _show(client, shapes):
    """What an editor does after its save: aperture marks, Properties, plot, object_changed."""
    app, obj = shapes.app, shapes.source
    if shapes.kind == 'gerber':
        try:
            obj.clear_plot_apertures()
        except Exception as exc:
            log.debug('ObjectShapes: %s' % exc)
    # the Properties panel belongs to the active object; another one builds it when it is selected
    if app.collection.get_active() is obj:
        obj.build_ui()
        obj.set_offset_values()
    if shapes.kind != 'excellon' or app.headless is not True:
        obj.plot()
    app.app_obj.object_changed.emit(obj)
    if client.runner.follow and shapes.bounds is not None:
        app.plotcanvas.view.camera.rect = view_rect(shapes.bounds, app.app_units)
