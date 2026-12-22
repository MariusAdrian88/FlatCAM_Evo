"""Move project artwork to a new coordinate origin as one history step."""

from appHandlers.appHistory import (apply_matrix_to_object, object_state, restore_object_state,
                                    supports_matrix, transform_metadata)
from appHandlers.appSourceRegen import flush
from appMCP import Projects, Transforms


NAME = 'project_set_origin'
PERMISSIONS = {NAME: 'manage_project'}
TOOLS = {NAME: dict(
    name=NAME, description='Move the specified project point to (0, 0) in one undoable step. '
                           'Disconnect the machine first. Rejects CNC jobs. Leaves machine work offsets unchanged.',
    inputSchema=dict(type='object', additionalProperties=False, required=['point', 'units'], properties=dict(
        point=dict(type='array', minItems=2, maxItems=2, items=dict(type='number')),
        units=dict(type='string', enum=['mm', 'in']))))}


def dispatch(client, name, args):
    app = client.app
    Projects._ready(client, app.projects.active)
    history = Transforms._history(client)
    objects = [o for o in app.collection.get_list() if o.kind not in ('document', 'script')]
    if not objects:
        raise ValueError('The project has no artwork to move.')
    if any(not supports_matrix(o) or history.find(o.history_uid) is not o for o in objects):
        raise ValueError('Expected only Gerber, Excellon or Geometry artwork. Remove generated jobs first.')
    factor = (25.4 if args['units'] == 'in' else 1.) / (25.4 if app.app_units.lower() in ('in', 'inch') else 1.)
    x, y = args['point']
    matrix = (1, 0, 0, 1, -x * factor, -y * factor)
    if not x and not y:
        return dict(status='ok', count=0)
    for obj in objects:
        Transforms._expected(obj, Transforms._bounds(obj.bounds()), matrix)
    flush(app, objects)
    dirty = app.should_we_save
    snapshots = [(obj, object_state(obj), getattr(obj, 'source_file', None)) for obj in objects]
    pairs = [(obj, matrix, transform_metadata(obj)) for obj in objects]
    try:
        for obj in objects:
            apply_matrix_to_object(obj, matrix)
            Transforms._bounds(obj.bounds())
        for obj in objects:
            history.after_change(obj, matrix)
        client.require('modify')
        client.require('manage_project')
        # A history group commits partial progress on exception. Publish a single matrix step only at the end.
        history.record_matrix('Set Origin', pairs)
    except Exception as exc:
        for obj, state, source in snapshots:
            restore_object_state(obj, state)
            if hasattr(obj, 'source_file'):
                obj.source_file = source
        try:
            for obj in objects:
                history.after_change(obj)
        finally:
            app.should_we_save = dirty
        return dict(status='error', code='origin_failed', message=str(exc))
    client.steps[history.undo_stack[-1]] = frozenset({'modify', 'manage_project'})
    return dict(status='ok', count=len(objects))
