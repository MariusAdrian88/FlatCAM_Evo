"""Bind provisional native editor wrappers to the shared session and history boundaries."""
from contextlib import contextmanager
from copy import copy
from functools import partial
from math import isfinite

from shapely import Point, LinearRing, LineString
from shapely.affinity import rotate, scale, translate

from appEditors import exc_operations, geo_operations
from appEditors.appExcEditor import GENERATED_DRILLS, OperationDiameter, keep_to_id
from appEditors.appGeoEditor import DrawToolShape
from appEditors.exc_plugins.ExcProperties import native_feature_properties
from appEditors.grb_operations import _length, _number, _point, _points, shape_id


def _find(storage, identity):
    for key, tool in storage.apertures.items():
        for shape in tool['geometry']:
            if shape_id(shape) == identity:
                return key, shape
    raise ValueError('Unknown editor shape.')


def _replace(storage, key, shape, replacement, target=None):
    target = key if target is None else target
    replacement.automation_id = shape_id(shape)
    if target == key:
        shapes = storage.apertures[key]['geometry']
        shapes[shapes.index(shape)] = replacement
    else:
        storage.apertures[key]['geometry'].remove(shape)
        storage.apertures.setdefault(target, {'geometry': []})['geometry'].append(replacement)
    storage.selected = [replacement if item is shape else item for item in storage.selected]
    return geo_operations.result(replacement, 'changed', shape.geo)


def _geometry_shape(geometry, source=None):
    if geometry.is_empty or not geometry.is_valid or not all(map(isfinite, geometry.bounds)):
        raise ValueError('Expected valid finite geometry.')
    shape = DrawToolShape(geometry)
    if source is not None:
        shape.data = dict(source.data, bounds=shape.data['bounds'])
    return shape


def geometry_primitive(storage, params, operation):
    if operation == 'add_circle':
        conversion = geo_operations.factor(storage, params, 'center', 'radius')
        center = _point(params['center'], conversion)
        radius = _length(params['radius'], conversion)
        # A fixed boundary keeps Geometry replay deterministic: unlike Excellon,
        # Geometry recordings do not carry a circle-resolution preference.
        geometry = Point(center).buffer(radius, 16).exterior
    else:
        conversion = geo_operations.factor(storage, params, 'start', 'end')
        (x0, y0), (x1, y1) = (_point(params[key], conversion) for key in ('start', 'end'))
        if x0 == x1 or y0 == y1:
            raise ValueError('Rectangle dimensions must be nonzero.')
        geometry = LinearRing([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
    shape = _geometry_shape(geometry)
    storage.apertures['geometry']['geometry'].append(shape)
    return geo_operations.result(shape, 'created')


def geometry_path(storage, params, operation):
    key, source = _find(storage, params.get('id'))
    if not isinstance(source.geo, (LineString, LinearRing)):
        raise ValueError('Expected a native path or polygon boundary.')
    closed = isinstance(source.geo, LinearRing)
    if operation == 'replace_path':
        conversion = geo_operations.factor(storage, params, 'id', 'points')
        points = _points(params, conversion)
    else:
        keys = ('id', 'index') if operation == 'delete_vertex' else ('id', 'index', 'position')
        conversion = geo_operations.factor(storage, params, *keys)
        points = list(source.geo.coords)[:-1] if closed else list(source.geo.coords)
        index = params['index']
        limit = len(points) + (operation == 'insert_vertex')
        if type(index) is not int or not 0 <= index < limit:
            raise ValueError('Expected an in-range zero-based vertex index.')
        if operation == 'delete_vertex':
            points.pop(index)
        elif operation == 'insert_vertex':
            points.insert(index, _point(params['position'], conversion))
        else:
            points[index] = _point(params['position'], conversion)
    if len(points) < (3 if closed else 2):
        raise ValueError('Too few path vertices.')
    geometry = LinearRing(points) if closed else LineString(points)
    if closed and not geometry.is_simple:
        raise ValueError('Expected a simple polygon boundary.')
    return _replace(storage, key, source, _geometry_shape(geometry, source))


def _transform(params, storage, operation):
    if operation in ('move_shape', 'duplicate', 'array'):
        keys = ('id', 'count', 'offset') if operation == 'array' else ('id', 'offset')
        conversion = geo_operations.factor(storage, params, *keys)
        offset = _point(params['offset'], conversion)
        return lambda geo: translate(geo, *offset), 1
    argument = {'rotate': 'angle', 'mirror': 'axis', 'scale': 'factor'}[operation]
    conversion = geo_operations.factor(storage, params, 'id', 'origin', argument)
    origin = _point(params['origin'], conversion)
    if operation == 'rotate':
        angle = _number(params['angle'])
        return lambda geo: rotate(geo, angle, origin=origin), 1
    if operation == 'mirror':
        if params['axis'] not in ('x', 'y'):
            raise ValueError('Expected x or y mirror axis.')
        x, y = (1, -1) if params['axis'] == 'x' else (-1, 1)
        return lambda geo: scale(geo, x, y, origin=origin), 1
    value = _length(params['factor'], 1)
    return lambda geo: scale(geo, value, value, origin=origin), value


def _feature(storage, diameter, source, transform=lambda geo: geo, target=None):
    record = native_feature_properties(source, diameter, 0)
    target = diameter if target is None else target
    scratch = copy(storage)
    scratch.apertures = {target: {'geometry': []}}
    if record['type'] == 'drill':
        center = transform(Point(record['center']))
        exc_operations.add_drill(scratch, dict(units=storage.units, diameter=target,
                                               position=[center.x, center.y]))
    else:
        line = transform(LineString(record['endpoints']))
        exc_operations.add_slot(scratch, dict(units=storage.units, diameter=target,
                                              start=list(line.coords[0]), end=list(line.coords[-1])))
    replacement = scratch.apertures[target]['geometry'][0]
    _feature_metadata(replacement, source, diameter)
    return replacement


def _feature_metadata(replacement, source, diameter):
    replacement.exc_source_diameter = getattr(source, 'exc_source_diameter', diameter)
    keep_to_id(replacement, source)
    if getattr(source, GENERATED_DRILLS, False):
        setattr(replacement, GENERATED_DRILLS, True)


def _destination(storage, diameter, source):
    matches = [key for key in storage.apertures if exc_operations.same_diameter(float(key), diameter)]
    if len(matches) > 1:
        raise ValueError('Expected one unambiguous tool diameter.')
    if matches:
        return matches[0]
    return OperationDiameter(diameter, source.tool_id) if isinstance(source, OperationDiameter) else diameter


def edit_shape(storage, params, operation):
    key, shape = _find(storage, params.get('id'))
    if operation in ('select_shape', 'delete_shape'):
        geo_operations.factor(storage, params, 'id')
        if operation == 'select_shape':
            storage.selected = [shape]
            return geo_operations.result(shape, 'selected')
        storage.apertures[key]['geometry'].remove(shape)
        storage.selected = [item for item in storage.selected if item is not shape]
        return geo_operations.result(shape, 'deleted')
    if operation == 'edit_slot':
        conversion = geo_operations.factor(storage, params, 'id', 'start', 'end')
        if native_feature_properties(shape, key, 0)['type'] != 'slot':
            raise ValueError('Expected a slot.')
        scratch = copy(storage)
        scratch.apertures = {key: {'geometry': []}}
        start, end = (_point(params[field], conversion) for field in ('start', 'end'))
        exc_operations.add_slot(scratch, dict(units=storage.units, diameter=key, start=start, end=end))
        replacement = scratch.apertures[key]['geometry'][0]
        _feature_metadata(replacement, shape, key)
        target = key
    elif operation == 'resize_feature':
        conversion = geo_operations.factor(storage, params, 'id', 'diameter')
        diameter = _length(params['diameter'], conversion)
        target = _destination(storage, diameter, key)
        replacement = _feature(storage, key, shape, target=target)
    else:
        transform, size = _transform(params, storage, operation)
        target = key
        if operation == 'array':
            count = params['count']
            if type(count) is not int or not 2 <= count <= 1000:
                raise ValueError('Expected an array count from 2 to 1000, including the source.')
        else:
            count = 2
        if storage.kind == 'excellon':
            diameter = float(key) * size
            target = key if size == 1 else _destination(storage, diameter, key)
            replacement = _feature(storage, key, shape, transform, target)
        else:
            replacement = _geometry_shape(transform(shape.geo), shape)
        if operation in ('duplicate', 'array'):
            copies = [replacement]
            for _ in range(count - 2):
                previous = copies[-1]
                copies.append(_feature(storage, key, previous, transform) if storage.kind == 'excellon'
                              else _geometry_shape(transform(previous.geo), shape))
            storage.apertures[key]['geometry'].extend(copies)
            response = geo_operations.result(copies[0], 'created')
            response['created'] = [shape_id(item) for item in copies]
            bounds = [item.geo.bounds for item in copies]
            response['bounds'] = (min(b[0] for b in bounds), min(b[1] for b in bounds),
                                  max(b[2] for b in bounds), max(b[3] for b in bounds))
            return response
    return _replace(storage, key, shape, replacement, target)


def edit_tool(storage, params, operation):
    extras = ('new_diameter',) if operation == 'resize_tool' else ()
    diameter, conversion = exc_operations.tool(storage, params, *extras)
    shapes = storage.apertures[diameter]['geometry']
    if operation == 'resize_tool':
        target = _length(params['new_diameter'], conversion)
        if any(exc_operations.same_diameter(float(key), target) for key in storage.apertures):
            raise ValueError('Tool diameter already exists.')
        if isinstance(diameter, OperationDiameter):
            target = OperationDiameter(target, diameter.tool_id)
        replacements = [_feature(storage, diameter, shape, target=target) for shape in shapes]
        for source, replacement in zip(shapes, replacements):
            replacement.automation_id = shape_id(source)
        mapping = dict(zip(shapes, replacements))
        storage.selected = [mapping.get(shape, shape) for shape in storage.selected]
        storage.apertures[target] = {'geometry': replacements}
        action = 'changed'
    else:
        storage.selected = [shape for shape in storage.selected if shape not in shapes]
        action = 'deleted'
    del storage.apertures[diameter]
    bounds = [shape.geo.bounds for shape in shapes]
    response = dict(status='ok', created=[], changed=[], deleted=[], bounds=None, warnings=[])
    response[action] = [shape_id(shape) for shape in shapes]
    if bounds:
        if operation == 'resize_tool':
            bounds.extend(shape.geo.bounds for shape in replacements)
        response['bounds'] = (min(b[0] for b in bounds), min(b[1] for b in bounds),
                              max(b[2] for b in bounds), max(b[3] for b in bounds))
    return response


def select_features(storage, params):
    geo_operations.factor(storage, params, 'kind')
    kind = params['kind']
    if kind not in ('all', 'drill', 'slot'):
        raise ValueError('Expected all, drill or slot feature type.')
    selected = []
    for diameter, tool in storage.apertures.items():
        for shape in tool['geometry']:
            record = native_feature_properties(shape, diameter, 0)
            if kind == 'all' or record['type'] == kind:
                selected.append(shape)
    storage.selected = selected
    bounds = [shape.geo.bounds for shape in selected]
    return dict(status='ok', created=[], changed=[], deleted=[], warnings=[],
                selected=[shape_id(shape) for shape in selected],
                bounds=(min(b[0] for b in bounds), min(b[1] for b in bounds),
                        max(b[2] for b in bounds), max(b[3] for b in bounds)) if bounds else None)


class EditorTarget:
    def __init__(self, editor):
        self.editor = editor
        self.app = editor.app
        self.units = editor.units
        self.selected = list(editor.selected)
        self.initial_selection = list(editor.selected)
        self.apertures = self.tools()
        self.baseline = self.snapshot()

    def snapshot(self):
        return {key: dict(tool, geometry=list(tool['geometry'])) for key, tool in self.apertures.items()}

    def detached(self):
        scratch = copy(self)
        scratch.apertures = self.snapshot()
        scratch.selected = list(self.selected)
        return scratch

    def inspect(self, name, params, factor):
        if name not in ('get_shapes', 'get_selection') or params:
            return dict(status='error', code='invalid_query', message='Unsupported query for this editor.')
        records = []
        for key, tool in self.apertures.items():
            for shape in tool['geometry']:
                if name == 'get_selection' and shape not in self.editor.selected:
                    continue
                row = dict(id=shape_id(shape), type=shape.geo.geom_type,
                           bounds=[v * factor for v in shape.geo.bounds])
                if self.kind == 'excellon':
                    row['diameter'] = float(key) * factor
                records.append(row)
        return dict(status='ok', shapes=records)


class GeometryTarget(EditorTarget):
    operations = {
        **geo_operations.OPERATIONS,
        **{name: partial(geometry_primitive, operation=name) for name in ('add_circle', 'add_rectangle')},
        **{name: partial(geometry_path, operation=name)
           for name in ('replace_path', 'edit_vertex', 'insert_vertex', 'delete_vertex')},
        **{name: partial(edit_shape, operation=name) for name in ('scale', 'duplicate', 'array')},
    }
    kind = 'geometry'
    call_source = 'geo_editor'

    @property
    def source(self):
        return self.editor.fcgeometry

    def tools(self):
        with self.editor.history_access() as accepted:
            if not accepted or self.editor._history_pending is not None or self.editor._history_worker_pending:
                raise ValueError('Geometry editor is busy.')
            if self.editor._loaded_geometry_session != self.editor._history_session:
                raise ValueError('Geometry load incomplete or failed. Reopen the object.')
            return {'geometry': {'geometry': list(self.editor.storage.get_objects())}}

    def reserve(self):
        e = self.editor
        with e.history_access() as accepted:
            if not accepted or e._history_pending is not None or e._history_worker_pending:
                raise ValueError('Geometry editor is busy.')
            preview = e.make_storage()
            preview.replace(inserted=self.apertures['geometry']['geometry'])
            self.original = e.storage
            e.storage = e._automation_pending = preview

    def current(self):
        return self.editor._automation_pending is self.editor.storage

    def _changed_suffix(self, tools):
        # Native replacements append. Include the tail so undo and redo also
        # restore the original order used for recording references.
        current = list(self.editor.storage.get_objects())
        desired = tools['geometry']['geometry']
        start = 0
        for old, new in zip(current, desired):
            if old is not new:
                break
            start += 1
        return current[start:], desired[start:]

    def sync(self):
        e = self.editor
        e.storage.replace(*self._changed_suffix(self.apertures))
        e.selected[:] = self.selected
        e._snap_cache = None

    def restore(self):
        e = self.editor
        e.storage = self.original
        e._automation_pending = None
        e.selected[:] = self.initial_selection
        e._snap_cache = None

    @contextmanager
    def accepting(self):
        # Stage all steps on a separate index. A later failure must not clear
        # earlier undo/redo entries or invalidate the still-reviewable preview.
        e = self.editor
        preview = e.storage
        staged = e.make_storage()
        staged.replace(inserted=self.baseline['geometry']['geometry'])
        undo, redo = list(e._history_undo), list(e._history_redo)
        revision, evicted = e._history_revision, e._history_baseline_evicted
        try:
            self.restore()
            e.storage = staged
            yield
            if getattr(e.active_tool, 'storage', None) is self.original:
                e.active_tool.storage = staged
        except Exception:
            e._history_undo[:], e._history_redo[:] = undo, redo
            e._history_revision, e._history_baseline_evicted = revision, evicted
            e.storage = e._automation_pending = preview
            e.selected[:] = self.selected
            e._snap_cache = None
            e.notify_history()
            raise

    def commit(self, tools, selection):
        e = self.editor
        with e.history_operation(label='Automation') as accepted:
            if not accepted:
                raise ValueError('Geometry editor is busy.')
            e.replace_shapes(*self._changed_suffix(tools))
            e.selected[:] = selection

    def refresh(self):
        self.editor.build_ui_sig.emit()
        self.editor.plot_changes()


class ExcellonTarget(EditorTarget):
    operations = {
        **exc_operations.OPERATIONS,
        **{name: partial(edit_shape, operation=name) for name in (
            'select_shape', 'delete_shape', 'move_shape', 'rotate', 'mirror', 'scale',
            'duplicate', 'array', 'resize_feature', 'edit_slot')},
        **{name: partial(edit_tool, operation=name) for name in ('delete_tool', 'resize_tool')},
        'select_features': select_features,
    }
    kind = 'excellon'
    call_source = 'exc_editor'

    @property
    def source(self):
        return self.editor.edited_obj

    def tools(self):
        return {key: {'geometry': list(store.get_objects())} for key, store in self.editor.storage_dict.items()}

    def reserve(self):
        e = self.editor
        h = e.history
        if not h.ready() or h.pending is not None or h.depth or h.suspended or h.replaying:
            raise ValueError('Excellon editor is busy.')
        self.state = h.state()
        self.original = e.storage_dict, e.points_edit, e.slot_points_edit
        self.pending = (object(), h.session, h.revision, None)
        h.pending = self.pending
        self.reset_preview()
        h.notify()

    def current(self):
        return self.editor.history.pending is self.pending

    def reset_preview(self):
        e = self.editor
        stores, points, slots = self.original
        e.storage_dict = dict(stores)
        e.points_edit = {key: list(values) for key, values in points.items()}
        e.slot_points_edit = {key: list(values) for key, values in slots.items()}
        e.history.restore_state(self.state)

    def sync(self):
        self._insert(self.apertures)
        self.editor.selected = list(self.selected)

    def _insert(self, tools):
        e = self.editor
        for key in e.storage_dict.keys() - tools.keys():
            del e.storage_dict[key]
            e.points_edit.pop(key, None)
            e.slot_points_edit.pop(key, None)
        e.olddia_newdia = {old: new for old, new in e.olddia_newdia.items() if new in tools}
        e.tool2tooldia = {tool: dia for tool, dia in e.tool2tooldia.items() if dia in tools}
        for key, tool in tools.items():
            desired = tool['geometry']
            store = e.storage_dict.get(key)
            current = list(store.get_objects()) if store is not None else None
            if current != desired:
                # Never mutate a baseline index retained by earlier native undo entries.
                if store is None or store is self.original[0].get(key):
                    store = e.make_storage()
                    e.storage_dict[key] = store
                else:
                    store.replace(removed=current)
                store.replace(inserted=desired)
                drills, slots = [], []
                for shape in desired:
                    record = native_feature_properties(shape, key, 0)
                    if record['type'] == 'drill':
                        drills.append(Point(record['center']))
                    else:
                        start, end = record['endpoints']
                        slots.append(dict(start=Point(start), stop=Point(end)))
                e.points_edit[key], e.slot_points_edit[key] = drills, slots
            if key not in e.olddia_newdia:
                e.olddia_newdia[key] = key
            if key not in e.tool2tooldia.values():
                e.tool2tooldia[max(e.tool2tooldia, default=0) + 1] = key
        e.current_storage = e.storage_dict.get(e.tool2tooldia.get(e.last_tool_selected))
        e._exc_snap_index = None

    def restore(self):
        e = self.editor
        e.storage_dict, e.points_edit, e.slot_points_edit = self.original
        e.history.restore_state(self.state)
        e._exc_snap_index = None
        e.history.pending = None
        e.history.notify()

    @contextmanager
    def accepting(self):
        e = self.editor
        h = e.history
        preview = e.storage_dict, e.points_edit, e.slot_points_edit
        state = h.state()
        undo, redo = list(h.undo_stack), list(h.redo_stack)
        revision, evicted = h.revision, h.baseline_evicted
        try:
            self.reset_preview()
            # Each staged commit needs independent indexes, including removed tools.
            for key, store in list(e.storage_dict.items()):
                e.storage_dict[key] = e.make_storage()
                e.storage_dict[key].replace(inserted=self.baseline[key]['geometry'])
            h.pending = None
            yield
            e.current_storage = e.storage_dict.get(e.tool2tooldia.get(e.last_tool_selected))
            h.notify()
            if getattr(e.active_tool, 'storage', None) is self.original[0]:
                e.active_tool.storage = e.storage_dict
        except Exception:
            h.undo_stack[:], h.redo_stack[:] = undo, redo
            h.revision, h.baseline_evicted = revision, evicted
            e.storage_dict, e.points_edit, e.slot_points_edit = preview
            h.restore_state(state)
            h.pending = self.pending
            h.notify()
            raise

    def commit(self, tools, selection):
        with self.editor.history.operation('Automation') as accepted:
            if not accepted:
                raise ValueError('Excellon editor is busy.')
            self._insert(tools)
            self.editor.selected = list(selection)

    def refresh(self):
        self.editor.history.refresh()
