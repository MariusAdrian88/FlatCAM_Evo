"""Project canvas controls. Panning leaves the operator's mouse pointer alone."""

from math import isfinite

from appAutomation.Automation import _unit_factor
from appMCP.Transforms import _bounds


GRID_FIELDS = ('units', 'x', 'y', 'magnet', 'linked')
PERMISSIONS = {'flatcam_view': 'inspect', 'flatcam_grid_snap': 'settings', 'flatcam_grid_settings': 'settings'}
TOOLS = {
    'flatcam_grid_settings': dict(
        name='flatcam_grid_settings', description='Read current grid with no arguments. To set spacing and maximum '
                                                  'corner snap distance, provide all fields. Linked uses X for both axes.',
        inputSchema=dict(type='object', additionalProperties=False, required=[],
                         dependentRequired={key: [other for other in GRID_FIELDS if other != key]
                                            for key in GRID_FIELDS}, properties=dict(
            units=dict(type='string', enum=['mm', 'in']), linked=dict(type='boolean'),
            x=dict(type='number', exclusiveMinimum=0), y=dict(type='number', exclusiveMinimum=0),
            magnet=dict(type='number', minimum=0)))),
    'flatcam_view': dict(
        name='flatcam_view', description='Requires Follow. Jump to point in units, locate a named object at '
                                        'anchor (default center), zoom or redraw the project.',
        inputSchema=dict(type='object', additionalProperties=False, required=['action'], properties=dict(
            action=dict(type='string', enum=['jump', 'locate', 'zoom_in', 'zoom_out', 'fit', 'redraw']),
            point=dict(type='array', minItems=2, maxItems=2, items=dict(type='number')),
            units=dict(type='string', enum=['mm', 'in']), name=dict(type='string', minLength=1),
            anchor=dict(type='string', enum=['center', 'lower_left', 'lower_right', 'upper_left', 'upper_right'])))),
    'flatcam_grid_snap': dict(
        name='flatcam_grid_snap', description='Set the project canvas grid snap state.',
        inputSchema=dict(type='object', additionalProperties=False, required=['enabled'],
                         properties=dict(enabled=dict(type='boolean')))),
}


def dispatch(client, name, args):
    app = client.app
    if name == 'flatcam_grid_settings':
        ui = app.ui
        units = 'mm' if app.app_units.lower() == 'mm' else 'in'
        if args:
            if set(args) != set(GRID_FIELDS):
                raise ValueError('Provide units, x, y, magnet and linked.')
            factor = _unit_factor(args['units'], units)
            x, y, magnet = (args[key] * factor for key in ('x', 'y', 'magnet'))
            if not all(map(isfinite, (x, y, magnet))) or min(x, y) <= 0:
                raise ValueError('Invalid converted spacing.')
            ui.grid_gap_link_cb.setChecked(args['linked'])
            ui.grid_gap_x_entry.setText(str(x))
            ui.grid_gap_y_entry.setText(str(x if args['linked'] else y))
            ui.snap_max_dist_entry.setText(str(magnet))
        options = app.geo_editor.editor_options
        return dict(status='ok', settings=dict(units=units, linked=ui.grid_gap_link_cb.isChecked(),
                                               x=options['global_gridx'], y=options['global_gridy'],
                                               magnet=options['global_snap_max']))
    if name == 'flatcam_grid_snap':
        if app.grid_status() != args['enabled']:
            app.ui.grid_snap_btn.trigger()
        if app.grid_status() != args['enabled']:
            raise ValueError('Grid snap is unavailable.')
        return dict(status='ok', enabled=app.grid_status())
    if not client.runner.follow:
        raise PermissionError('Enable Follow before changing the view.')
    action = args['action']
    if action == 'jump':
        if set(args) != {'action', 'point', 'units'}:
            raise ValueError('Supply point and units for jump.')
        factor = _unit_factor(args['units'], app.app_units)
        x, y = (v * factor for v in args['point'])
    elif action == 'locate':
        if 'name' not in args or set(args) - {'action', 'name', 'anchor'}:
            raise ValueError('Supply name and optionally anchor for locate.')
        obj, = client.targets(dict(names=[args['name']]))
        left, bottom, right, top = _bounds(obj.bounds())
        anchor = args.get('anchor', 'center')
        if anchor == 'center':
            x, y = (left + right) / 2, (bottom + top) / 2
        else:
            x = left if anchor.endswith('left') else right
            y = bottom if anchor.startswith('lower') else top
    else:
        if len(args) != 1:
            raise ValueError('Only action is expected.')
        if action == 'redraw':
            app.on_toolbar_replot()
        elif action == 'fit':
            app.on_zoom_fit()
        elif action == 'zoom_in':
            app.on_zoom_in()
        else:
            app.on_zoom_out()
        return dict(status='ok', action=action)
    if not isfinite(x) or not isfinite(y):
        raise ValueError('Invalid canvas coordinates.')
    camera = app.plotcanvas.view.camera
    cx, cy = camera.rect.center
    camera.pan((x - cx, y - cy))
    return dict(status='ok', center=[x, y], units=app.app_units)
