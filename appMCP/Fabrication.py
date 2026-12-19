"""Create fabrication artwork without modifying the input layer."""

from shapely import unary_union
from shapely.affinity import scale

from appAutomation.Automation import _unit_factor
from appMCP.Cam import _array, _enum, _number, _output_name, _validate
from appObjects.ProjectContext import is_valid_name
from appPlugins.ToolFiducials import FiducialsGen
from appPlugins.ToolInvertGerber import InvertGerberGen
from appPlugins.ToolQRCode import QRCodeGen


TOOLS = {}
PERMISSIONS = {}
UNITS = _enum('mm', 'in', 'MM', 'IN')
COORD = _number(-100000, 100000)


def _tool(name, description, **fields):
    properties = dict(outname=dict(type='string', minLength=1, maxLength=200), **fields)
    required = list(properties)
    if name != 'flatcam_qrcode':
        properties.update(names=_array(dict(type='string'), 1, 1), selected=dict(type='boolean'))
        description += ' Supply one Gerber via names or selected:true.'
    schema = dict(type='object', properties=properties, required=required, additionalProperties=False)
    TOOLS[name] = dict(name=name, description=description, inputSchema=schema)
    PERMISSIONS[name] = 'create'


_tool('flatcam_invert_gerber', 'Invert copper inside a square-cornered bounding box plus margin into a new Gerber.',
      units=UNITS, margin=_number(0, 10000))
_tool('flatcam_noncopper_regions', 'Create Geometry of non-copper regions inside the bounding box plus margin.',
      units=UNITS, margin=_number(0, 10000))
_tool('flatcam_fiducials', 'Add circular fiducials at [x,y] points to a new Gerber copy.',
      units=UNITS, diameter=_number(maximum=1000, positive=True), points=_array(_array(COORD, 2, 2), 1, 100))
_tool('flatcam_qrcode', 'Create a standalone positive QR Gerber from literal data. Lower-left anchor, '
      'module size and position in supplied units.', units=UNITS, x=COORD, y=COORD,
      data=dict(type='string', minLength=1, maxLength=512), module_size=_number(maximum=100, positive=True))


def _artwork(app, name, args, source, units):
    factor = _unit_factor(args['units'], units)
    if name == 'flatcam_qrcode':
        size = args['module_size'] * _unit_factor(args['units'], 'MM') * 10
        # The QR image backend truncates fractional box sizes. Generate 1 mm
        # modules and scale from the image origin, preserving the quiet zone.
        modules, utility, _ = QRCodeGen.qr_geometry(args['data'], None, 'M', 10, 4, 'MM')
        pitch = args['module_size'] * factor
        modules = [scale(module, pitch, pitch, origin=(0, 0)) for module in modules]
        utility = scale(utility, pitch, pitch, origin=(0, 0))
        position = (args['x'] * factor, args['y'] * factor)
        return QRCodeGen.new_gerber_geometry(modules, utility, position, 4, size, 's', 'pos', units=units)
    if name == 'flatcam_fiducials':
        points = [(x * factor, y * factor) for x, y in args['points']]
        tools, solid, _ = FiducialsGen.fiducial_geometry(
            points, source.tools, source.solid_geometry, args['diameter'] * factor, 0, 0,
            app.options, app.decimals, units)
        return solid, tools

    margin = args['margin'] * factor
    if name == 'flatcam_noncopper_regions':
        copper = unary_union(source.solid_geometry)
        return [copper.envelope.buffer(margin).envelope.difference(copper)], None
    polys = InvertGerberGen.invert_geometry(source.solid_geometry, source.bounds(), margin,
                                           app.options, 's', units=units)
    return polys, InvertGerberGen.apertures_from_polygons(polys)


def dispatch(client, name, args):
    try:
        _validate(args, TOOLS[name]['inputSchema'], 'arguments')
        app = client.app
        outname = args['outname']
        _output_name(outname)
        if not is_valid_name(outname) or any(obj.obj_options['name'].casefold() == outname.casefold()
                                            for obj in app.collection.get_list()):
            raise ValueError('Expected an unused project object name.')
        source = None
        if name != 'flatcam_qrcode':
            objects = client.targets(args)
            if len(objects) != 1 or objects[0].kind != 'gerber':
                raise ValueError('Expected one Gerber.')
            source = objects[0]
            if unary_union(source.solid_geometry).is_empty:
                raise ValueError('Expected nonempty copper.')
        units = (source.units if source is not None else app.app_units).upper()
        if units not in ('MM', 'IN'):
            raise ValueError('Unsupported object units.')
        solid, tools = _artwork(app, name, args, source, units)
        if not unary_union(solid).area > 0:
            raise ValueError('Empty fabrication output.')
        kind = 'geometry' if tools is None else 'gerber'

        def initialize(obj, app_obj):
            obj.units = units
            obj.obj_options['units'] = units
            if kind == 'geometry':
                obj.tools[1]['solid_geometry'] = solid
            else:
                obj.solid_geometry = solid
                obj.tools = tools
                if obj.regenerate_source(name=outname) is False or not obj.source_file:
                    return 'fail'

        obj = app.app_obj.new_object(kind, outname, initialize, plot=False, autoselected=False)
        if obj is None or isinstance(obj, str) or app.collection.get_by_name(outname) is not obj:
            raise ValueError('Could not create ' + outname)
        return dict(status='ok', created=[outname], kind=kind)
    except Exception as exc:
        return dict(status='error', code='fabrication_failed', message=str(exc)[:1000])
