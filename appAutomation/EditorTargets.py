"""Bind provisional native editor wrappers to the shared session and history boundaries."""
from contextlib import contextmanager
from copy import copy

from shapely import Point

from appEditors import exc_operations, geo_operations
from appEditors.grb_operations import shape_id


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
    operations = geo_operations.OPERATIONS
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
    operations = exc_operations.OPERATIONS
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
        e = self.editor
        stores = self.original[0]
        if e.storage_dict.keys() - self.apertures.keys() or any(
                len(tool['geometry']) < len(e.storage_dict[key].indexes)
                for key, tool in self.apertures.items() if key in e.storage_dict):
            self.reset_preview()
        for key, tool in self.apertures.items():
            if key in stores and e.storage_dict[key] is stores[key] and \
                    len(tool['geometry']) != len(self.baseline[key]['geometry']):
                e.storage_dict[key] = e.make_storage()
                e.storage_dict[key].replace(inserted=self.baseline[key]['geometry'])
        self._insert(self.apertures)

    def _insert(self, tools):
        e = self.editor
        for key, tool in tools.items():
            if key not in e.storage_dict:
                e.storage_dict[key] = e.make_storage()
            if key not in e.olddia_newdia:
                e.olddia_newdia[key] = key
                e.tool2tooldia[len(e.olddia_newdia)] = key
            store = e.storage_dict[key]
            additions = [s for s in tool['geometry'] if id(s) not in store.indexes]
            store.replace(inserted=additions)
            for shape in additions:
                if hasattr(shape, 'exc_slot'):
                    start, end = shape.exc_slot
                    e.slot_points_edit.setdefault(key, []).append(dict(start=Point(start), stop=Point(end)))
                else:
                    e.points_edit.setdefault(key, []).append(Point(shape.exc_center))
        e._exc_snap_index = None

    def restore(self):
        e = self.editor
        e.storage_dict, e.points_edit, e.slot_points_edit = self.original
        e.history.restore_state(self.state)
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
            # Only the stores extended by this session need independent indexes.
            for key, store in list(e.storage_dict.items()):
                if preview[0][key] is not store:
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

    def refresh(self):
        self.editor.history.refresh()
