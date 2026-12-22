"""Convert MCP request coordinates at the boundary; direct editor captures are native."""
from concurrent.futures import Future
from types import SimpleNamespace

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


def _capture_project(client, name, args):
    capture = client.runner.capture
    args = dict(args)
    units = args.pop('units', None)
    if units is not None and 'bounds' in args:
        capture.validate(dict(bounds=args['bounds']))
        factor = _unit_factor(units, client.app.app_units)
        args['bounds'] = [v * factor for v in args['bounds']]
    result = capture.capture_project(**args, allowed=lambda: client.runner.permissions['capture'])
    if isinstance(result, Future):
        client.picture = result
    return result


# The picture of the project, in the form of a project service. It needs no editor session.
PROJECT = SimpleNamespace(
    __name__='appMCP.canvas',
    PERMISSIONS={'flatcam_capture': 'capture'},
    TOOLS={'flatcam_capture': dict(
        name='flatcam_capture',
        description='Picture of the project, without an editor. Source objects (default) paints the named or all '
                    'visible objects, one color each (see legend), as last saved. Source canvas is the exact view '
                    'of the user; omit names and bounds. Its view 2d or 3d shows that view and then the earlier one; '
                    'never use the mouse or a computer screenshot for this. '
                    'View 3d shows only 3D previews (PCB or Geometry viewer), not the project objects. '
                    'Bounds use units (default: project units). '
                    'Size in pixels, default 512.',
        inputSchema=dict(type='object', additionalProperties=False, required=[], properties=dict(
            names=dict(type='array', items=dict(type='string'), minItems=1),
            bounds=dict(type='array', items=dict(type='number'), minItems=4, maxItems=4),
            units=dict(type='string', pattern='^([mM]{2}|[iI][nN]([cC][hH])?)$'),
            size=dict(type='integer', minimum=1, maximum=1024),
            source=dict(type='string', enum=['objects', 'canvas']),
            view=dict(type='string', enum=['current', '2d', '3d']))))},
    dispatch=_capture_project)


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
