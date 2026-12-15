"""Apply a teardrop result as one project-history action."""

from appHandlers.appHistory import (
    HistoryError, SnapshotStep, history_of, object_state, restore_object_state,
)
from camlib import deepcopy_keep_geometry


class _TeardropsStep(SnapshotStep):
    def __init__(self, obj, before, after, show_markers, previous_markers, markers):
        super().__init__('Teardrops', [(obj.history_uid, before, after)])
        self.show_markers = show_markers
        self.previous_markers = deepcopy_keep_geometry(previous_markers)
        self.markers = deepcopy_keep_geometry(markers)

    def _run(self, history, use_before):
        uid, before, after = self.items[0]
        obj = history.find_or_fail(uid)
        checkpoint = object_state(obj)
        source = obj.source_file
        try:
            state = before if use_before else after
            restore_object_state(obj, state)
            obj.source_file = state['source_file']
            history.restore_state(obj, state)
            self.show_markers(*deepcopy_keep_geometry(
                self.previous_markers if use_before else self.markers))
        except Exception:
            restore_object_state(obj, checkpoint)
            obj.source_file = source
            try:
                history.after_change(obj)
            finally:
                self.show_markers(*deepcopy_keep_geometry(
                    self.markers if use_before else self.previous_markers))
            raise


def apply_result(app, obj, result, show_markers, previous_markers):
    """Apply generated geometry, export it, and record a single undoable edit."""
    markers = deepcopy_keep_geometry((result.corrections, result.conflicts))
    if result.generated == 0:
        show_markers(*markers)
        return

    history = history_of(app)
    before = object_state(obj)
    before['source_file'] = obj.source_file
    saved = getattr(app, 'should_we_save', False)
    try:
        with history.suspended():
            obj.tools = deepcopy_keep_geometry(result.tools)
            obj.solid_geometry = deepcopy_keep_geometry(result.solid_geometry)
            obj.follow_geometry = deepcopy_keep_geometry(result.follow_geometry)
            source = app.f_handlers.export_gerber(
                obj_name=obj.obj_options['name'], filename=None,
                local_use=obj, use_thread=False)
            if not isinstance(source, str) or source == 'fail':
                raise HistoryError('Gerber export failed')
            obj.source_file = source
            # Use the same bounds, notification and plotting path as history replay.
            if hasattr(history, 'after_change'):
                history.after_change(obj)
            else:
                obj.plot()
            show_markers(*deepcopy_keep_geometry(markers))
            after = object_state(obj)
            after['source_file'] = obj.source_file
        step = _TeardropsStep(obj, before, after, show_markers, previous_markers, markers)
        history.push(step)
        app.should_we_save = True
    except Exception:
        restore_object_state(obj, before)
        obj.source_file = before['source_file']
        app.should_we_save = saved
        try:
            obj.plot()
        finally:
            show_markers(*deepcopy_keep_geometry(previous_markers))
        raise
