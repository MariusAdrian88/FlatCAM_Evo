"""Convert MCP request coordinates at the boundary; direct editor captures are native."""
from appAutomation.Automation import _unit_factor

OPTIONS = dict(resolution='array', grid='boolean', axes='boolean', background='string', overlay='boolean')
TOOLS = {
    'canvas_capture': ({'overlay': 'boolean', 'timeout': 'integer'}, []),
    'canvas_capture_area': (dict(OPTIONS, bounds='array'), ['bounds']),
    'canvas_capture_object': (dict(OPTIONS, name='string', bounds='array'), ['name']),
    'canvas_capture_selection': (OPTIONS, []),
    'canvas_capture_layers': (dict(OPTIONS, names='array', bounds='array'), ['names']),
    'canvas_capture_changes': (OPTIONS, []),
    'canvas_zoom_fit': ({}, []),
    'canvas_zoom_area': ({'bounds': 'array'}, ['bounds']),
    'canvas_highlight': ({'id': 'string'}, ['id']),
}


def dispatch(runner, name, args):
    capture = runner.capture
    units = args.pop('units')
    if 'bounds' in args:
        capture.validate(args)
        factor = _unit_factor(units, runner.storage.units)
        args['bounds'] = [v * factor for v in args['bounds']]
        capture.validate(args)
    if name.startswith('canvas_capture'):
        if not runner.permissions['capture']:
            raise PermissionError('Capture is not permitted.')
        if name == 'canvas_capture':
            return capture.capture_canvas(runner.revision, **args)
        # Only names from TOOLS reach this binding.
        return getattr(capture, name.removeprefix('canvas_'))(**args)
    if not runner.permissions['inspect']:
        raise PermissionError('Inspection is not permitted.')
    if name == 'canvas_highlight':
        runner.inspect(runner.session, args['id'])
    elif not runner.follow:
        raise PermissionError('Enable Follow the AI view to allow zoom.')
    elif name == 'canvas_zoom_fit':
        if runner.adapter:
            runner.editor.app.on_zoom_fit()
        else:
            runner.editor.on_zoom_fit()
    else:
        runner._follow(args['bounds'])
    return dict(status='ok', revision=runner.revision)
