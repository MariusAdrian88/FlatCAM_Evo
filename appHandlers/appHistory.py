# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File Author: Marius Adrian Stanciu (c)                   #
# Date: 10/21/2026                                         #
# MIT Licence                                              #
# ##########################################################

"""
The Undo / Redo history of a project, outside the editors.

A step does not keep object references: it keeps the history_uid of the objects, so an object that Undo rebuilds
(after a delete) is the same object for the other steps. See docs/superpowers/specs/2026-10-21-app-history-design.md.
"""

import logging
import math
import sys
import threading
from contextlib import contextmanager

import numpy as np
import shapely
from PyQt6 import QtCore
from shapely.geometry.base import BaseGeometry

from appCommon.Common import LoudDict
from appCommon.ExclusionZones import copy_zones
from appParsers.ParseExcellon import Excellon
from appParsers.ParseGerber import (Gerber, update_scale_metadata, update_rotate_metadata,
                                    update_skew_metadata)
from camlib import ApertureMacro, Geometry, deepcopy_keep_geometry

import gettext
import appTranslation as fcTranslate
import builtins

fcTranslate.apply_language('strings')
if '_' not in builtins.__dict__:
    _ = gettext.gettext

log = logging.getLogger('base')

DEFAULT_STEPS = 100
DEFAULT_MEMORY_MB = 256
# the history records nothing in headless mode; the tests of a headless App set this True
RECORD_IN_HEADLESS = False
# bytes for 1 coordinate pair of a Shapely geometry
COORD_BYTES = 16


class HistoryError(Exception):
    """A step can not run (for example, its object does not exist anymore). str(e) is a user message."""


# ##################################################################################################################
# Helpers
# ##################################################################################################################

def invert_matrix(matrix):
    """The inverse of the shapely affine 6-tuple (a, b, d, e, xoff, yoff)."""
    if len(matrix) != 6 or not np.isfinite(matrix).all():
        raise HistoryError(_("The transformation can not be undone."))
    a, b, d, e, xoff, yoff = matrix
    det = a * e - b * d
    if abs(det) <= 1e-12:
        raise HistoryError(_("The transformation can not be undone."))
    ia, ib, id_, ie = e / det, -b / det, -d / det, a / det
    return ia, ib, id_, ie, -(ia * xoff + ib * yoff), -(id_ * xoff + ie * yoff)


def is_rigid(matrix):
    a, b, d, e = matrix[:4]
    return abs(a * a + d * d - 1.0) <= 1e-9 and abs(b * b + e * e - 1.0) <= 1e-9 and abs(a * b + d * e) <= 1e-9


def apply_matrix_to_object(obj, matrix):
    """
    Apply ONE affine matrix (a, b, d, e, xoff, yoff) to the geometry of a Gerber, Excellon or Geometry object,
    through the vectorized paths of the transforms. Updates the bounds in obj_options.
    """

    kind = obj.kind.lower()
    if kind == 'gerber':
        Gerber._affine_all(obj, matrix)
        a, b, d, e = matrix[:4]
        # Reuse the same aperture rules as the ordinary Gerber transforms.
        if abs(b) <= 1e-12 and abs(d) <= 1e-12:
            update_scale_metadata(obj, a, e)
        elif abs(a * b + d * e) <= 1e-12:
            sx = math.hypot(a, d)
            sy = (a * e - b * d) / sx
            update_scale_metadata(obj, sx, sy)
            update_rotate_metadata(obj, math.degrees(math.atan2(d, a)))
        else:
            update_skew_metadata(obj)
        obj._after_transform()
    elif kind == 'excellon':
        a, b, d, e = matrix[:4]
        moved_only = abs(a - 1.0) <= 1e-12 and abs(e - 1.0) <= 1e-12 and abs(b) <= 1e-12 and abs(d) <= 1e-12
        # a translation moves the hole shapes too (as offset does); every other matrix moves the centers and the
        # holes are made again (as rotate, scale and skew do): the circle segments stay aligned to the axes and the
        # tool diameters stay
        Excellon._transform_tools(obj, matrix, transform_solid=moved_only)
        if not moved_only:
            obj.create_geometry()
    elif kind == 'geometry':
        obj._affine_solid_geometry(matrix, any_iterable=True)
    else:
        raise HistoryError('%s: %s' % (_("Object type not supported"), obj.kind))

    xmin, ymin, xmax, ymax = obj.bounds()
    obj.obj_options['xmin'] = xmin
    obj.obj_options['ymin'] = ymin
    obj.obj_options['xmax'] = xmax
    obj.obj_options['ymax'] = ymax


def supports_matrix(obj):
    return str(getattr(obj, 'kind', '')).lower() in ('gerber', 'excellon', 'geometry')


TRANSFORM_OPTIONS = ('rotate', 'mirror_x', 'mirror_y', 'scale_x', 'scale_y', 'skew_x', 'skew_y',
                     'offset_x', 'offset_y')


def transform_metadata(obj):
    """Small exact nongeometry state alongside a matrix, including original key presence."""
    state = {'options': {k: obj.obj_options[k] for k in TRANSFORM_OPTIONS if k in obj.obj_options}}
    if str(obj.kind).lower() == 'gerber':
        state['tools'] = {key: {k: v for k, v in tool.items() if k != 'geometry'}
                          for key, tool in obj.tools.items()}
        state['attrs'] = {k: getattr(obj, k) for k in ('export_as_regions',) if hasattr(obj, k)}
    return deepcopy_keep_geometry(state)


def restore_transform_metadata(obj, state):
    state = deepcopy_keep_geometry(state)
    for key in TRANSFORM_OPTIONS:
        obj.obj_options.pop(key, None)
    dict.update(obj.obj_options, state['options'])
    if 'tools' in state:
        for key, metadata in state['tools'].items():
            tool = obj.tools[key]
            geometry = tool.get('geometry')
            has_geometry = 'geometry' in tool
            tool.clear()
            tool.update(metadata)
            if has_geometry:
                tool['geometry'] = geometry
        for key in ('export_as_regions',):
            if key in state['attrs']:
                setattr(obj, key, state['attrs'][key])
            elif hasattr(obj, key):
                delattr(obj, key)


# attributes that are not in ser_attrs (the project file does not keep them) but that an Undo step must keep
HISTORY_EXTRA_ATTRS = {
    # the G-code text: the project load makes it again, but the snippets change it in place
    'cncjob': ('source_file',),
}
EXTRA_KEY = '_history_extra'
# the G-code scan of an imported CNCJob: derived data, not read by from_dict(), not a user edit
PROGRAM_CACHE_KEY = '_history_program_cache'


def object_state(obj):
    """
    The state of an object as project save makes it (the ser_attrs), but the dicts and lists are copied and the
    Shapely geometries are shared (they are immutable): a later change of the object does not change the state.
    The attributes of HISTORY_EXTRA_ATTRS go under EXTRA_KEY; from_dict() does not read them.
    """

    # a LoudDict holds its change callback, a bound method of the object: deepcopy would copy the whole object
    values = {attr: getattr(obj, attr) for attr in obj.ser_attrs if hasattr(obj, attr)}
    state = deepcopy_keep_geometry({k: dict(v) if isinstance(v, LoudDict) else v for k, v in values.items()})
    state['kind'] = obj.kind
    state['history_uid'] = obj.history_uid
    extra = HISTORY_EXTRA_ATTRS.get(str(obj.kind).lower(), ())
    if extra:
        state[EXTRA_KEY] = {attr: getattr(obj, attr) for attr in extra if hasattr(obj, attr)}
    if str(obj.kind).lower() == 'cncjob' and obj.gcode_imported:
        # the scan of the text, so Undo / Redo of an imported job does not scan it again on the GUI thread
        cache = obj.current_program_feature_cache()
        if cache is not None:
            state[PROGRAM_CACHE_KEY] = cache
    return state


def restore_extra(obj, state):
    """Set the attributes of HISTORY_EXTRA_ATTRS that the state keeps."""
    for attr, value in state.get(EXTRA_KEY, {}).items():
        setattr(obj, attr, value)


def restore_object_state(obj, state):
    """Restore atomically with respect to option callbacks; callers refresh the UI afterwards."""

    options = obj.obj_options
    # Undoing an earlier edit must not erase identity assigned by a later clearing job.
    object_uid = options.get('object_uid')
    callback = getattr(options, 'callback', None)
    if isinstance(options, LoudDict):
        options.set_change_callback(lambda key: None)
    try:
        # the cache holds the text objects of the state: deepcopy of the strings keeps them, a copy of the cache would not
        program_cache = state.get(PROGRAM_CACHE_KEY)
        restored = deepcopy_keep_geometry({k: v for k, v in state.items() if k != PROGRAM_CACHE_KEY})
        obj.from_dict(restored)
        if program_cache is not None:
            obj.restore_program_feature_cache(program_cache)
        options.clear()
        dict.update(options, restored.get('obj_options', restored.get('options', {})))
        if object_uid:
            dict.__setitem__(options, 'object_uid', object_uid)
        obj.obj_options = options
        restore_extra(obj, restored)
        obj.history_uid = state['history_uid']
    finally:
        if isinstance(options, LoudDict):
            options.set_change_callback(callback)


def _geometries(item, out):
    stack = [item]
    seen = set()
    while stack:
        cur = stack.pop()
        if isinstance(cur, BaseGeometry):
            out.append(cur)
        elif (isinstance(cur, (dict, list, tuple)) or
              isinstance(cur, np.ndarray) and cur.dtype.hasobject) and id(cur) not in seen:
            seen.add(id(cur))
            stack.extend(cur.values() if isinstance(cur, dict) else cur.flat if isinstance(cur, np.ndarray) else cur)
    return out


def geometry_sizes(*states):
    """
    {id(geometry): bytes} for the geometries in the states, each geometry 1 time. The states keep a reference to
    each geometry, so the ids stay valid while the step exists. A geometry that more states share (the states of
    1 object before and after a parameter edit) is counted 1 time.
    """
    geoms = []
    for state in states:
        _geometries(state, geoms)
    unique = list({id(g): g for g in geoms}.values())
    if not unique:
        return {}
    sizes = shapely.get_num_coordinates(np.asarray(unique, dtype=object)) * COORD_BYTES
    return {id(g): int(n) for g, n in zip(unique, sizes)}


def state_size(*states):
    """Estimated bytes that the states keep alive: the coordinates of their geometries, each geometry 1 time."""
    return sum(geometry_sizes(*states).values())


def states_equal(left, right):
    """Exact, conservative snapshot equality. Unknown equality must retain the edit."""
    if isinstance(left, dict) and isinstance(right, dict) and (PROGRAM_CACHE_KEY in left or PROGRAM_CACHE_KEY in right):
        # the program scan is derived data, not an edit; it is a key of the snapshot root only
        left = {k: v for k, v in left.items() if k != PROGRAM_CACHE_KEY}
        right = {k: v for k, v in right.items() if k != PROGRAM_CACHE_KEY}
    return _values_equal(left, right)


def _values_equal(left, right):
    if left is right:
        return True
    if type(left) is not type(right):
        return False
    try:
        if isinstance(left, dict):
            return left.keys() == right.keys() and all(_values_equal(left[k], right[k]) for k in left)
        if isinstance(left, (list, tuple)):
            return len(left) == len(right) and all(_values_equal(a, b) for a, b in zip(left, right))
        if isinstance(left, np.ndarray):
            return left.dtype == right.dtype and left.shape == right.shape and bool(np.array_equal(left, right))
        if isinstance(left, BaseGeometry):
            return left.wkb == right.wkb
        if isinstance(left, ApertureMacro):
            # it has no equality, and a state holds a copy
            return _values_equal(vars(left), vars(right))
        result = left == right
        return isinstance(result, (bool, np.bool_)) and bool(result)
    except Exception:
        return False


def retained_sizes(*states):
    """Estimated retained storage, identity-deduplicated; not an RSS measurement."""
    sizes = geometry_sizes(*states)
    stack = list(states)
    seen = set()
    while stack:
        value = stack.pop()
        key = id(value)
        if key in seen or isinstance(value, BaseGeometry):
            continue
        seen.add(key)
        sizes[('storage', key)] = sys.getsizeof(value)
        if isinstance(value, dict):
            stack.extend(value.keys())
            stack.extend(value.values())
        elif isinstance(value, (list, tuple, set, frozenset)):
            stack.extend(value)
        elif isinstance(value, np.ndarray):
            if value.base is not None:
                stack.append(value.base)
            if value.dtype.hasobject:
                stack.extend(value.flat)
    return sizes


# ##################################################################################################################
# Steps
# ##################################################################################################################

def history_place():
    """The thread and the event loop level of the caller. Code that runs inside a dialog has a higher level."""
    return threading.get_ident(), QtCore.QThread.currentThread().loopLevel()


class HistoryStep:
    """One undoable action. undo() / redo() raise HistoryError if they can not run."""

    label = ''
    size = 0
    # history_place() of the code that made the change
    origin = None

    def uids(self):
        return set()

    def affected_uids(self):
        """Objects mutated by replay, including optional side effects."""
        return self.uids()

    def geometry_sizes(self):
        """{id(geometry): bytes} of the geometries that the step keeps, or None: the step counts as self.size."""
        return None

    def undo(self, history):
        raise NotImplementedError

    def redo(self, history):
        raise NotImplementedError


class MatrixStep(HistoryStep):
    """An affine matrix applied to objects. Undo applies the inverse matrices in reverse order."""

    def __init__(self, label, items, metadata=None):
        self.label = label
        self.items = [(uid, tuple(float(v) for v in m)) for uid, m in items]
        self.metadata = metadata or {}

    def geometry_sizes(self):
        return retained_sizes(self.metadata, self.items, self.label)

    def uids(self):
        return {uid for uid, _m in self.items}

    def _run(self, history, inverse):
        items = list(reversed(self.items)) if inverse else self.items
        objs = [history.find_or_fail(uid) for uid, _m in items]
        for obj, (_uid, matrix) in zip(objs, items):
            m = invert_matrix(matrix) if inverse else matrix
            apply_matrix_to_object(obj, m)
            if _uid in self.metadata:
                restore_transform_metadata(obj, self.metadata[_uid][0 if inverse else 1])
            history.after_change(obj, m)

    def undo(self, history):
        self._run(history, True)

    def redo(self, history):
        self._run(history, False)


class SnapshotStep(HistoryStep):
    """The state of objects before and after an action that is not affine."""

    def __init__(self, label, items, merge_key=None):
        self.label = label
        self.items = items      # [(uid, before, after)]
        # consecutive snapshots with the same key (for example the edits of 1 field) become 1 step
        self.merge_key = merge_key
        self._geoms = retained_sizes(*[s for _uid, before, after in items for s in (before, after)])
        self.size = sum(self._geoms.values())

    def geometry_sizes(self):
        return self._geoms

    def merge(self, newer):
        """Join a newer snapshot of the same objects: keep this 'before', take the 'after' of the newer one."""
        if (self.merge_key is None or newer.merge_key != self.merge_key or
                [uid for uid, _b, _a in self.items] != [uid for uid, _b, _a in newer.items]):
            return False
        self.items = [(uid, before, after) for (uid, before, _old), (_uid, _b, after) in zip(self.items, newer.items)]
        self._geoms = retained_sizes(*[s for _uid, before, after in self.items for s in (before, after)])
        self.size = sum(self._geoms.values())
        return True

    def uids(self):
        return {uid for uid, _b, _a in self.items}

    def _run(self, history, use_before):
        objs = [history.find_or_fail(uid) for uid, _b, _a in self.items]
        for obj, (_uid, before, after) in zip(objs, self.items):
            history.restore_state(obj, before if use_before else after)

    def undo(self, history):
        self._run(history, True)

    def redo(self, history):
        self._run(history, False)


class CreateStep(HistoryStep):
    """
    New objects. Undo deletes them and keeps their state; Redo rebuilds them with the same history_uid.
    hidden: the uids of the source objects that Object AutoHide hid.
    left:   (selected uids, notebook tab) that Object Autoswitch left, or None.
    """

    def __init__(self, label, uids, hidden=(), left=None):
        self.label = label
        self.hidden = list(hidden)
        self.left = left
        self._uids = list(uids)
        self.states = {}
        self._geoms = {}

    def uids(self):
        return set(self._uids)

    def affected_uids(self):
        return self.uids() | set(self.hidden)

    def geometry_sizes(self):
        return self._geoms

    def undo(self, history):
        objs = [history.find_or_fail(uid) for uid in self._uids]
        ui = history.app.ui if self.left else None
        # the user can look at something else now: that stays
        go_back = (self.left is not None and history.collection.get_active() in objs and
                   ui.notebook.currentWidget() is ui.properties_tab)
        self.states = {obj.history_uid: object_state(obj) for obj in objs}
        self._geoms = retained_sizes(*self.states.values())
        self.size = sum(self._geoms.values())
        history.delete_objects(objs)
        self._show_sources(history, True)
        if go_back:
            self._select(history, *self.left)

    def redo(self, history):
        for uid in self._uids:
            history.rebuild(self.states[uid])
        self._show_sources(history, False)
        if self.left is not None:
            self._select(history, self._uids, history.app.ui.properties_tab)
        self.states = {}
        self._geoms = {}
        self.size = 0

    def _show_sources(self, history, visible):
        # a source that does not exist anymore does not stop the step
        sources = [obj for obj in map(history.find, self.hidden) if obj is not None]
        if sources:
            history.app.set_plot_visibility(sources if visible else [], [] if visible else sources)

    @staticmethod
    def _select(history, uids, tab):
        history.collection.set_all_inactive()
        for obj in map(history.find, uids):
            if obj is not None:
                history.collection.set_active(obj.obj_options['name'])
        notebook = history.app.ui.notebook
        if notebook.indexOf(tab) >= 0:
            notebook.setCurrentWidget(tab)


class DeleteStep(HistoryStep):
    """Deleted objects. Undo rebuilds them with the same history_uid; Redo deletes them again."""

    def __init__(self, label, states):
        self.label = label
        self.states = list(states)
        self._geoms = retained_sizes(*self.states)
        self.size = sum(self._geoms.values())

    def uids(self):
        return {s['history_uid'] for s in self.states}

    def geometry_sizes(self):
        return self._geoms

    def undo(self, history):
        for state in self.states:
            history.rebuild(state)

    def redo(self, history):
        history.delete_objects([history.find_or_fail(s['history_uid']) for s in self.states])


class RenameStep(HistoryStep):
    def __init__(self, label, items):
        self.label = label
        self.items = items      # [(uid, old, new)]

    def uids(self):
        return {uid for uid, _o, _n in self.items}

    def geometry_sizes(self):
        return retained_sizes(self.items, self.label)

    def undo(self, history):
        for uid, old, _new in self.items:
            history.rename(history.find_or_fail(uid), old)

    def redo(self, history):
        for uid, _old, new in self.items:
            history.rename(history.find_or_fail(uid), new)


class PlotVisibilityStep(HistoryStep):
    """Object plot visibility before and after one batch."""

    def __init__(self, label, items):
        self.label = label
        self.items = items      # [(uid, before, after)]

    def uids(self):
        return {uid for uid, _before, _after in self.items}

    def geometry_sizes(self):
        return retained_sizes(self.items, self.label)

    def _run(self, history, undo):
        enabled, disabled = [], []
        for uid, before, after in self.items:
            obj = history.find_or_fail(uid)
            visible = before if undo else after
            (enabled if visible else disabled).append(obj)
        history.app.set_plot_visibility(enabled, disabled)

    def undo(self, history):
        self._run(history, True)

    def redo(self, history):
        self._run(history, False)


class ZonesStep(HistoryStep):
    """The zone store (all plugins) before and after one edit (add, clear)."""

    def __init__(self, label, items):
        self.label = label
        self.items = [(uid, copy_zones(before), copy_zones(after)) for uid, before, after in items]

    def uids(self):
        return {uid for uid, _b, _a in self.items}

    def geometry_sizes(self):
        return retained_sizes(self.items, self.label)

    def undo(self, history):
        objs = [history.find_or_fail(uid) for uid, _b, _a in self.items]
        for obj, (_uid, before, _after) in zip(objs, self.items):
            obj.set_exclusion_zones(before)

    def redo(self, history):
        objs = [history.find_or_fail(uid) for uid, _b, _a in self.items]
        for obj, (_uid, _before, after) in zip(objs, self.items):
            obj.set_exclusion_zones(after)


class GroupStep(HistoryStep):
    """More steps as 1 history entry."""

    def __init__(self, label, steps):
        self.label = label
        self.steps = list(steps)

    @property
    def size(self):
        return sum(s.size for s in self.steps)

    def geometry_sizes(self):
        out = {}
        for s in self.steps:
            sizes = s.geometry_sizes()
            if sizes is None:
                if s.size:
                    out[('step', id(s))] = s.size
            else:
                out.update(sizes)
        return out

    def uids(self):
        out = set()
        for s in self.steps:
            out |= s.uids()
        return out

    def affected_uids(self):
        out = set()
        for s in self.steps:
            out |= s.affected_uids()
        return out

    def undo(self, history):
        for s in reversed(self.steps):
            s.undo(history)

    def redo(self, history):
        for s in self.steps:
            s.redo(history)


# ##################################################################################################################
# Manager
# ##################################################################################################################

class HistoryManager:
    """
    The Undo / Redo stacks of 1 project. push() is thread safe; undo() / redo() run on the GUI thread.
    app.history is the manager of the active project; only that one emits app.history_changed.
    """

    def __init__(self, app, collection):
        self.app = app
        self.collection = collection
        self.undo_stack = []
        self.redo_stack = []
        self._lock = threading.RLock()
        self._suspend = 0
        # the open groups: history_place() of the opener -> [label, steps, depth]
        self._groups = {}

    @property
    def _group(self):
        """The open group of the caller, or None."""
        return self._groups.get(history_place())

    # ---------------------------------------------------------------------------------------------------------
    # Limits and state
    # ---------------------------------------------------------------------------------------------------------
    def _option(self, key, default):
        try:
            return int(self.app.options.get(key, default))
        except (AttributeError, TypeError, ValueError):
            return default

    def limits(self):
        steps = max(1, self._option('global_history_steps', DEFAULT_STEPS))
        mem = max(1, self._option('global_history_memory_mb', DEFAULT_MEMORY_MB)) * 1024 * 1024
        return steps, mem

    def _headless(self):
        return getattr(self.app, 'headless', False) and not RECORD_IN_HEADLESS

    def is_recording(self):
        return not self._headless() and self._suspend == 0

    def can_undo(self):
        return bool(self.undo_stack)

    def can_redo(self):
        return bool(self.redo_stack)

    def undo_label(self):
        return self.undo_stack[-1].label if self.undo_stack else ''

    def redo_label(self):
        return self.redo_stack[-1].label if self.redo_stack else ''

    def total_size(self, exclude=frozenset()):
        """
        Estimated retained coordinates and nongeometry payload, identity-deduplicated over both stacks.
        exclude: ids of geometries that do not count (the project still uses them). This is not an RSS cap.
        """
        seen = {}
        extra = 0
        for step in self.undo_stack + self.redo_stack:
            sizes = step.geometry_sizes()
            if sizes is None:
                extra += step.size
            else:
                seen.update(sizes)
        return sum(n for key, n in seen.items() if key not in exclude) + extra

    def _live_geometry_ids(self):
        """The ids of the geometries that the objects of the project use now: the history does not add them."""
        geoms = []
        try:
            for obj in self.collection.get_list():
                for attr in getattr(obj, 'ser_attrs', ()):
                    _geometries(getattr(obj, attr, None), geoms)
        except Exception as e:
            log.debug("HistoryManager._live_geometry_ids() --> %s" % str(e))
        return {id(g) for g in geoms}

    def _enforce(self, protect=None):
        max_steps, max_bytes = self.limits()
        del self.undo_stack[:-max_steps]
        if self.total_size() <= max_bytes:
            return
        # only above the limit: the walk of the live objects costs time on a big project
        live = self._live_geometry_ids()
        if protect is None:
            protect = self.undo_stack[-1] if self.undo_stack else self.redo_stack[-1] if self.redo_stack else None
        while self.redo_stack and self.total_size(live) > max_bytes:
            # the redo step that is farthest away goes first
            candidate = next((s for s in self.redo_stack if s is not protect), None)
            if candidate is None:
                break
            self.redo_stack.remove(candidate)
        while self.undo_stack and self.total_size(live) > max_bytes:
            candidate = next((s for s in self.undo_stack if s is not protect), None)
            if candidate is None:
                break
            self.undo_stack.remove(candidate)
        # Keep the newest action even when oversized: an estimated budget, not an RSS cap.

    def notify(self):
        if getattr(self.app, 'history', None) is not self:
            return
        try:
            self.app.history_changed.emit(self.undo_label(), self.redo_label())
        except Exception as e:
            log.debug("HistoryManager.notify() --> %s" % str(e))

    # ---------------------------------------------------------------------------------------------------------
    # Record
    # ---------------------------------------------------------------------------------------------------------
    def push(self, step):
        if step is None or not self.is_recording():
            return
        step.origin = step.origin or history_place()
        with self._lock:
            # only a group of the same owner takes the step: not one of a user job that arrives while a call pumps
            group = self._groups.get(step.origin)
            if group is not None:
                group[1].append(step)
                return
            # a change of an object that an open group changed too: what the group has goes below it, so that Undo
            # runs in the order of the changes
            uids = step.affected_uids()
            for place, other in self._groups.items():
                if any(uids & part.affected_uids() for part in other[1]):
                    self._append(self._grouped(other[0], other[1], place))
                    other[1] = []
            self._append(step)
        self.notify()

    def _append(self, step):
        top = self.undo_stack[-1] if self.undo_stack and not self.redo_stack else None
        if not (isinstance(top, SnapshotStep) and isinstance(step, SnapshotStep) and top.merge(step)):
            self.undo_stack.append(step)
        self.redo_stack.clear()
        self._enforce()

    @staticmethod
    def _grouped(label, steps, place):
        step = steps[0] if len(steps) == 1 and steps[0].label == label else GroupStep(label, steps)
        step.origin = place
        return step

    @contextmanager
    def group(self, label):
        """
        The steps of the caller inside become 1 GroupStep. Nested groups join the outer one. Another thread, or code
        that runs in a nested event loop (a dialog, process_gui_events()), is another owner with its own steps.
        """
        place = history_place()
        with self._lock:
            group = self._groups.setdefault(place, [label, [], 0])
            group[2] += 1
        try:
            yield
        finally:
            with self._lock:
                group[2] -= 1
                done = group[2] == 0
                if done:
                    del self._groups[place]
            if done and group[1]:
                self.push(self._grouped(group[0], group[1], place))

    @contextmanager
    def suspended(self):
        """push() does nothing inside (project load, the rebuild of an object, a Tcl command)."""
        with self._lock:
            self._suspend += 1
        try:
            yield
        finally:
            with self._lock:
                self._suspend -= 1

    @contextmanager
    def restoring_stacks(self):
        """
        A failure inside leaves the undo and the redo steps as they were, also after a push(). Steps of another
        owner that arrived meanwhile stay.
        """
        here = history_place()
        with self._lock:
            undo, redo = list(self.undo_stack), list(self.redo_stack)
        try:
            yield
        except BaseException:
            with self._lock:
                others = [s for s in self.undo_stack if s not in undo and s.origin != here]
                self.undo_stack[:] = undo + others
                self.redo_stack[:] = [] if others else redo
            self.notify()
            raise

    def record_matrix(self, label, pairs):
        """pairs: [(obj, matrix, before_metadata)] after applying; legacy two-tuples are accepted."""
        items, metadata = [], {}
        for pair in pairs:
            obj, matrix = pair[:2]
            if not supports_matrix(obj):
                continue
            items.append((obj.history_uid, matrix))
            if len(pair) == 3:
                metadata[obj.history_uid] = (pair[2], transform_metadata(obj))
        if items:
            self.push(MatrixStep(label, items, metadata))

    @contextmanager
    def snapshot(self, label, objects, merge_key=None):
        """
        The state of the objects before the body and after it, as 1 SnapshotStep. merge_key: consecutive snapshots
        with the same key and the same objects become 1 step (the edits of 1 field, typed or spun in small changes).
        """
        if not self.is_recording():
            yield
            return
        objects = list(objects)
        before = [object_state(o) for o in objects]
        yield
        items = [(o.history_uid, b, object_state(o)) for o, b in zip(objects, before)]
        items = [(uid, b, a) for uid, b, a in items if not states_equal(b, a)]
        if items:
            self.push(SnapshotStep(label, items, merge_key=merge_key))

    def record_create(self, label, objects, hidden=(), left=None):
        """hidden, left: see CreateStep."""
        uids = [o.history_uid for o in objects]
        if uids:
            step = CreateStep(label, uids, hidden, left)
            step.origin = getattr(objects[0], 'made_at', None)
            self.push(step)

    def record_delete(self, label, objects):
        """Call it BEFORE the objects are deleted."""
        if not self.is_recording():
            return
        states = [object_state(o) for o in objects]
        if states:
            self.push(DeleteStep(label, states))

    def record_zones(self, label, obj, before, after):
        """Call it AFTER the zones of obj changed from the store before to the store after."""
        if self.is_recording() and not states_equal(before, after):
            self.push(ZonesStep(label, [(obj.history_uid, before, after)]))

    def record_rename(self, obj, old, new):
        if old != new:
            self.push(RenameStep('%s: %s' % (_("Rename"), new), [(obj.history_uid, old, new)]))

    # ---------------------------------------------------------------------------------------------------------
    # Undo / Redo
    # ---------------------------------------------------------------------------------------------------------
    def blocked_reason(self):
        if self._headless():
            return _("Undo / Redo is not available in headless mode.")
        if getattr(self.app, 'call_source', 'app') != 'app':
            return _("Close the editor first. The editor has its own Undo / Redo.")
        projects = getattr(self.app, 'projects', None)
        # an open group: an action is running (Ctrl+Z arrived while it pumps the events)
        if self._groups or projects is not None and projects.is_busy():
            return _("Wait for the running task to finish.")
        return None

    def undo(self):
        return self._run(self.undo_stack, self.redo_stack, True)

    def redo(self):
        return self._run(self.redo_stack, self.undo_stack, False)

    def _run(self, source, target, undo):
        reason = self.blocked_reason()
        if reason:
            self.app.inform.emit('[WARNING_NOTCL] %s' % reason)
            return False
        with self._lock:
            if not source:
                return False
            step = source[-1]

        name = _("Undo") if undo else _("Redo")
        checkpoint = None
        bookkeeping = []
        saved = getattr(self.app, 'should_we_save', False)
        try:
            self._prevalidate(step, undo)
            checkpoint = {uid: object_state(obj) if (obj := self.find(uid)) is not None else None
                          for uid in step.affected_uids()}
            for child in self._steps(step):
                if isinstance(child, CreateStep):
                    bookkeeping.append((child, child.states, child._geoms, child.size))
            with self.suspended():
                step.undo(self) if undo else step.redo(self)
        except Exception as e:
            log.exception("HistoryManager._run() %s --> %s" % (step.label, str(e)))
            if checkpoint is not None:
                try:
                    with self.suspended():
                        self._rollback(checkpoint)
                    for child, states, sizes, size in bookkeeping:
                        child.states, child._geoms, child.size = states, sizes, size
                    self.app.should_we_save = saved
                except Exception as recovery:
                    log.error("History rollback incomplete --> %s" % str(recovery))
                    self.clear()
                    self.app.should_we_save = True
                    self.app.inform.emit('[ERROR_NOTCL] %s: %s' %
                                         (_("History recovery incomplete; Undo / Redo cleared"), str(recovery)))
            self.app.inform.emit('[ERROR_NOTCL] %s %s: %s' % (name, step.label, str(e)))
            self.notify()
            return False

        with self._lock:
            source.pop()
            target.append(step)
            self._enforce(protect=step)
        self.app.should_we_save = True
        self.notify()
        self.app.inform.emit('[success] %s: %s' % (name, step.label))
        return True

    def _steps(self, step):
        if isinstance(step, GroupStep):
            for child in step.steps:
                yield from self._steps(child)
        else:
            yield step

    def _prevalidate(self, step, undo):
        """Simulate membership and names before the first mutation, including grouped operations."""
        names = {o.history_uid: o.obj_options.get('name') for o in self.collection.get_list()}

        def run(child):
            if isinstance(child, GroupStep):
                for item in reversed(child.steps) if undo else child.steps:
                    run(item)
                return
            rebuild = isinstance(child, DeleteStep) and undo or isinstance(child, CreateStep) and not undo
            if rebuild:
                states = child.states if isinstance(child, DeleteStep) else [child.states[u] for u in child._uids]
                for state in states:
                    uid = state['history_uid']
                    name = state.get('obj_options', state.get('options', {})).get('name', state['kind'])
                    if uid in names or name in names.values():
                        raise HistoryError(_("Another object has this name") + ': ' + str(name))
                    names[uid] = name
            else:
                if not child.uids().issubset(names):
                    raise HistoryError(_("The object of this step does not exist anymore."))
                if isinstance(child, MatrixStep):
                    for _uid, matrix in child.items:
                        invert_matrix(matrix)
                elif isinstance(child, (CreateStep, DeleteStep)):
                    for uid in child.uids():
                        del names[uid]
                elif isinstance(child, RenameStep):
                    for uid, old, new in child.items:
                        name = old if undo else new
                        if any(other != uid and value == name for other, value in names.items()):
                            raise HistoryError(_("Another object has this name") + ': ' + name)
                        names[uid] = name
                elif isinstance(child, SnapshotStep):
                    for uid, before, after in child.items:
                        state = before if undo else after
                        name = state.get('obj_options', state.get('options', {})).get('name', names[uid])
                        if any(other != uid and value == name for other, value in names.items()):
                            raise HistoryError(_("Another object has this name") + ': ' + str(name))
                        names[uid] = name
        run(step)

    def _rollback(self, checkpoint):
        for uid, state in checkpoint.items():
            obj = self.find(uid)
            if state is None and obj is not None:
                self.delete_objects([obj])
        # Release changed names first so a partially replayed rename cannot obstruct recovery.
        for uid, state in checkpoint.items():
            obj = self.find(uid)
            if state is not None and obj is not None:
                name = state.get('obj_options', state.get('options', {})).get('name')
                if obj.obj_options.get('name') != name:
                    self.rename(obj, '__history_recovery_' + str(uid))
        for uid, state in checkpoint.items():
            if state is None:
                continue
            obj = self.find(uid)
            if obj is None:
                self.rebuild(state)
            elif not states_equal(object_state(obj), state):
                name = state.get('obj_options', state.get('options', {})).get('name')
                if obj.obj_options.get('name') != name:
                    self.rename(obj, name)
                self.restore_state(obj, state)

    def clear(self):
        with self._lock:
            self.undo_stack.clear()
            self.redo_stack.clear()
        self.notify()

    def forget(self, uid):
        """Drop every step that touches the object (its steps can not give a correct result anymore)."""
        with self._lock:
            self.undo_stack[:] = [s for s in self.undo_stack if uid not in s.uids()]
            self.redo_stack[:] = [s for s in self.redo_stack if uid not in s.uids()]
        self.notify()

    # ---------------------------------------------------------------------------------------------------------
    # Object access for the steps (the GUI thread)
    # ---------------------------------------------------------------------------------------------------------
    def find(self, uid):
        for obj in self.collection.get_list():
            if getattr(obj, 'history_uid', None) == uid:
                return obj
        return None

    def find_or_fail(self, uid):
        obj = self.find(uid)
        if obj is None:
            raise HistoryError(_("The object of this step does not exist anymore."))
        return obj

    def after_change(self, obj, matrix=None):
        """Bounds, the Properties offset, object_changed and the plot after a geometry change."""
        try:
            obj.set_offset_values(bounds=obj.bounds())
        except Exception as e:
            log.debug("HistoryManager.after_change() set_offset_values --> %s" % str(e))
        try:
            self.app.app_obj.object_changed.emit(obj)
        except Exception as e:
            log.debug("HistoryManager.after_change() object_changed --> %s" % str(e))
        if (matrix is not None and str(getattr(obj, 'kind', '')).lower() in ('gerber', 'excellon', 'cncjob') and
                getattr(self.app, 'f_handlers', None) is not None):
            # the source text is not part of a matrix step: make it again for the geometry that is shown now
            if obj.regenerate_source() is False:
                raise HistoryError(_("Source regeneration failed"))
        if matrix is not None and hasattr(obj, 'plot_transformed'):
            obj.plot_transformed(matrix)
        else:
            obj.plot()

    def restore_state(self, obj, state):
        changed_keys = set(obj.obj_options)

        def apertures():
            return {code: {k: v for k, v in tool.items() if k != 'geometry'} for code, tool in obj.tools.items()}

        has_table = getattr(obj, 'ui', None) is not None and obj.kind in ('gerber', 'excellon')
        old_apertures = apertures() if has_table and obj.kind == 'gerber' else None
        shown = old_apertures is not None and obj.ui.aperture_table_visibility_cb.isChecked()
        restore_object_state(obj, state)
        options = obj.obj_options
        # Refresh dependent widgets only after all geometry, options and identity are restored.
        if getattr(obj, 'ui', None) is not None and hasattr(obj, 'to_form'):
            obj.to_form()
        if 'plot' in options and hasattr(obj, 'shapes'):
            # Replay is synchronous. The visible property queues a worker and blocks the next Redo.
            obj.shapes.visible = options['plot']
            if hasattr(obj, '_sync_zone_visibility'):
                obj._sync_zone_visibility(options['plot'])
            if hasattr(obj, 'annotation'):
                obj.annotation.visible = options['plot']
        if hasattr(obj, 'optionChanged'):
            for key in changed_keys | set(options):
                obj.optionChanged.emit(key)
        if has_table:
            # the tool table of Properties shows the old tools until it is built again
            try:
                if obj.kind == 'gerber' and not states_equal(old_apertures, apertures()):
                    # a Gerber object builds its aperture table 1 time, the marks belong to the old apertures
                    obj.ui_build, obj.marked_rows = False, []
                    obj.clear_plot_apertures()
                if shown:
                    # the state holds an old value of this view option: the open table stays open
                    obj.ui.aperture_table_visibility_cb.setChecked(True)
                if self.collection.get_active() is obj:
                    obj.build_ui()
            except Exception as e:
                log.debug("HistoryManager.restore_state() build_ui --> %s" % str(e))
        self.after_change(obj, None)

    def delete_objects(self, objects):
        """Delete without a confirmation and without a DeleteStep (see AppObjectOps.delete_objects_now)."""
        self.app.object_ops.delete_objects_now(objects)

    def rebuild(self, state):
        """Make the object again from its state, with the same history_uid (the same path as project open)."""

        def obj_init(new_obj, app_obj):
            if not isinstance(new_obj.obj_options, LoudDict):
                new_obj.obj_options = LoudDict(new_obj.obj_options)
                new_obj.obj_options.set_change_callback(new_obj.on_options_change)
            restore_object_state(new_obj, state)
            if state['kind'] == 'cncjob':
                # as on project open: keep the object's own header and snippets (not the Preferences ones)
                new_obj.is_loaded_from_project = True

        options = state.get('obj_options', state.get('options', {}))
        obj_init.provided_options = ('object_uid',) if 'object_uid' in options else ()
        name = options.get('name', state['kind'])
        ret = self.app.app_obj.new_object(state['kind'], name, obj_init, plot=True, autoselected=False,
                                          record_history=False)
        if ret == 'fail' or self.find(state['history_uid']) is None:
            raise HistoryError(_("The object could not be made again."))

    def rename(self, obj, name):
        if self.app.object_ops.sender_job_uses([obj]):
            raise HistoryError(_("A job of this object is running. Wait until it ends, or stop it first."))
        for other in self.collection.get_list():
            if other is not obj and other.obj_options.get('name') == name:
                raise HistoryError(_("Another object has this name") + ": " + name)
        self.collection.rename_object(obj, name)


class NullHistory:
    """
    A history that records nothing, with the recording API of HistoryManager. history_of() returns it when the app
    has no history.
    """

    def push(self, step):
        pass

    @contextmanager
    def group(self, label):
        yield

    @contextmanager
    def snapshot(self, label, objects, merge_key=None):
        yield

    @contextmanager
    def suspended(self):
        yield

    def record_matrix(self, label, pairs):
        pass

    def record_create(self, label, objects, hidden=(), left=None):
        pass

    def record_delete(self, label, objects):
        pass

    def record_zones(self, label, obj, before, after):
        pass

    def record_rename(self, obj, old, new):
        pass

    def forget(self, uid):
        pass

    def clear(self):
        pass

    def notify(self):
        pass

    def is_recording(self):
        return False

    def undo(self):
        return False

    def redo(self):
        return False

    def can_undo(self):
        return False

    def can_redo(self):
        return False

    def undo_label(self):
        return ''

    def redo_label(self):
        return ''


NULL_HISTORY = NullHistory()


def history_of(app):
    """
    The history to record into: app.history if it is a HistoryManager, else NULL_HISTORY. The app has no history yet
    (start-up) or it is a test stub.
    """
    history = getattr(app, 'history', None)
    return history if isinstance(history, HistoryManager) else NULL_HISTORY
