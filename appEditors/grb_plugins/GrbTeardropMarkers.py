"""Overlay markers for the corrections and conflicts of the Gerber editor teardrops."""

from shapely.geometry import LineString

CORRECTION_COLOR = '#FFA500FF'
CONFLICT_COLOR = '#FF0000FF'
MARKER_SIZE_MM = 0.3
MARKER_SIZE_IN = 0.012

_DRAWING = '_teardrop_marker_drawing'      # (canvas, shape collection) of the markers
_POINTS = '_teardrop_marker_points'        # (corrections, conflicts) currently shown
_STATES = '_teardrop_marker_states'        # {(session, id(step)): (step, corrections, conflicts)}
_PENDING = '_teardrop_marker_pending'      # (corrections, conflicts, session) shown inside an operation
_SLOT = '_teardrop_marker_slot'            # connected history_changed slot


def _collection(editor):
    canvas = getattr(editor, 'canvas', None)
    new_collection = getattr(canvas, 'new_shape_collection', None)
    if not callable(new_collection):
        canvas = getattr(getattr(editor, 'app', None), 'plotcanvas', None)
        new_collection = getattr(canvas, 'new_shape_collection', None)
        if not callable(new_collection):
            return None
    drawing = getattr(editor, _DRAWING, None)
    if drawing is not None and drawing[0] is canvas:
        return drawing[1]
    try:
        shapes = new_collection(layers=1)
    except Exception:
        return None
    if shapes is None:
        return None
    setattr(editor, _DRAWING, (canvas, shapes))
    return shapes


def _marker_size(editor):
    app = getattr(editor, 'app', None)
    units = str(getattr(app, 'app_units', 'MM')).upper()
    return MARKER_SIZE_MM if units == 'MM' else MARKER_SIZE_IN


def _clear_visual(editor):
    drawing = getattr(editor, _DRAWING, None)
    if drawing is not None:
        try:
            drawing[1].clear(update=True)
        except Exception:
            pass
    setattr(editor, _POINTS, ([], []))


def _draw(editor, corrections, conflicts):
    _clear_visual(editor)
    setattr(editor, _POINTS, (list(corrections), list(conflicts)))
    if not corrections and not conflicts:
        return
    shapes = _collection(editor)
    if shapes is None:
        return
    size = _marker_size(editor)
    for points, color in ((corrections, CORRECTION_COLOR), (conflicts, CONFLICT_COLOR)):
        for point in points:
            x, y = point.x, point.y
            for coords in (((x - size, y), (x + size, y)), ((x, y - size), (x, y + size))):
                shapes.add(shape=LineString(coords), color=color, layer=0, update=False, tolerance=None)
    shapes.redraw()


def _state_key(history):
    undo_stack = getattr(history, 'undo_stack', None) or ()
    step = undo_stack[-1] if undo_stack else None
    return (getattr(history, 'session', None), id(step) if step is not None else None), step


def _record_markers(editor, corrections, conflicts):
    history = getattr(editor, 'history', None)
    if history is None or getattr(history, 'replaying', False):
        return
    key, step = _state_key(history)
    states = getattr(editor, _STATES, None)
    if states is None:
        states = {}
        setattr(editor, _STATES, states)
    session = key[0]
    reachable = {id(item) for item in list(getattr(history, 'undo_stack', ()) or ()) +
                 list(getattr(history, 'redo_stack', ()) or ())}
    for stale in [item for item, entry in states.items()
                  if item[0] != session or (entry[0] is not None and id(entry[0]) not in reachable)]:
        states.pop(stale, None)
    states[key] = (step, corrections, conflicts)


def _commit_pending(editor):
    pending = getattr(editor, _PENDING, None)
    if pending is None:
        return
    delattr(editor, _PENDING)
    history = getattr(editor, 'history', None)
    if history is not None and getattr(history, 'session', None) != pending[2]:
        return
    _record_markers(editor, pending[0], pending[1])


def _connect_history(editor):
    if getattr(editor, _SLOT, None) is not None:
        return True
    signal = getattr(editor, 'history_changed', None)
    connect = getattr(signal, 'connect', None)
    if not callable(connect):
        return False
    def slot():
        _commit_pending(editor)
    try:
        connect(slot)
    except Exception:
        return False
    setattr(editor, _SLOT, slot)
    return True


def show_markers(editor, corrections, conflicts):
    """Show the teardrop markers of the current edit: orange corrected points, red skipped points."""
    corrections, conflicts = list(corrections or ()), list(conflicts or ())
    _draw(editor, corrections, conflicts)
    history = getattr(editor, 'history', None)
    if history is None or getattr(history, 'replaying', False):
        return
    depth = getattr(history, 'depth', 0)
    if isinstance(depth, int) and depth > 0 and _connect_history(editor):
        # The operation commits its step (or stays at the current state) before history_changed.
        setattr(editor, _PENDING, (corrections, conflicts, getattr(history, 'session', None)))
    else:
        _record_markers(editor, corrections, conflicts)


def clear_markers(editor):
    """Remove the teardrop markers and their recorded states (editor exit)."""
    _clear_visual(editor)
    slot = getattr(editor, _SLOT, None)
    if slot is not None:
        signal = getattr(editor, 'history_changed', None)
        disconnect = getattr(signal, 'disconnect', None)
        if callable(disconnect):
            try:
                disconnect(slot)
            except Exception:
                pass
        delattr(editor, _SLOT)
    for attr in (_STATES, _PENDING):
        if hasattr(editor, attr):
            delattr(editor, attr)


def restore_markers(editor):
    """Show the teardrop markers recorded for the current history state, or none when it has no markers."""
    states = getattr(editor, _STATES, None)
    if states is None:
        return
    if hasattr(editor, _PENDING):
        delattr(editor, _PENDING)
    history = getattr(editor, 'history', None)
    if history is None:
        _clear_visual(editor)
        return
    key, step = _state_key(history)
    entry = states.get(key)
    if entry is None or entry[0] is not step:
        _clear_visual(editor)
    else:
        _draw(editor, entry[1], entry[2])
