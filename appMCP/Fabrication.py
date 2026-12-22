"""Create fabrication artwork without modifying the input layer."""

from shapely import Point, unary_union
from shapely.affinity import scale

from appAutomation.Automation import _unit_factor
from appCommon.JobCause import JobCause
from appMCP.Cam import _array, _enum, _number, _output_name, _validate
from appObjects.ProjectContext import is_valid_name
from appPlugins.ToolCopperThieving.CopperThievingGen import copper_fill
from appPlugins.ToolDblSided.DblSidedGen import bounds_drills, replace_generated
from appPlugins.ToolFiducials import FiducialsGen
from appPlugins.ToolInvertGerber import InvertGerberGen
from appPlugins.ToolMarkers.MarkersGen import gerber_marker_data, marker_cross
from appPlugins.ToolOptimal.OptimalGen import find_distances, prepare_geometry
from appPlugins.ToolPunchGerber.PunchGerberGen import punch_geometry
from appPlugins.ToolQRCode import QRCodeGen
from appPlugins.ToolSolderPaste.SolderPasteGen import pad_geometry
from appPlugins.ToolTeardrops.TeardropsGen import generate


TOOLS = {}
PERMISSIONS = {}
UNITS = _enum('mm', 'in', 'MM', 'IN')
COORD = _number(-100000, 100000)
SIZE = _number(maximum=1000, positive=True)


def _tool(name, description, **fields):
    inspect = name == 'flatcam_find_optimal'
    properties = fields
    if not inspect:
        properties['outname'] = dict(type='string', minLength=1, maxLength=200)
    required = list(properties)
    if name != 'flatcam_qrcode':
        properties.update(names=_array(dict(type='string'), 1, 1), selected=dict(type='boolean'))
        description += ' Supply one Gerber via names or selected:true.'
    schema = dict(type='object', properties=properties, required=required, additionalProperties=False)
    TOOLS[name] = dict(name=name, description=description, inputSchema=schema)
    PERMISSIONS[name] = 'inspect' if inspect else 'create'


_tool('flatcam_invert_gerber', 'Invert copper inside a square-cornered bounding box plus margin into a new Gerber.',
      units=UNITS, margin=_number(0, 10000))
_tool('flatcam_noncopper_regions', 'Create Geometry of non-copper regions inside the bounding box plus margin.',
      units=UNITS, margin=_number(0, 10000))
_tool('flatcam_fiducials', 'Add circular fiducials at [x,y] points to a new Gerber copy.',
      units=UNITS, diameter=_number(maximum=1000, positive=True), points=_array(_array(COORD, 2, 2), 1, 100))
_tool('flatcam_qrcode', 'Create a standalone positive QR Gerber from literal data. Lower-left anchor, '
      'module size and position in supplied units.', units=UNITS, x=COORD, y=COORD,
      data=dict(type='string', minLength=1, maxLength=512), module_size=_number(maximum=100, positive=True))
_tool('flatcam_copper_thieving', 'Add solid copper fill within the bounding box plus margin to a new Gerber.',
      units=UNITS, clearance=SIZE, margin=_number(0, 10000))
_tool('flatcam_punch_gerber', 'Punch fixed-diameter holes in all flashed pads on a new Gerber.',
      units=UNITS, diameter=SIZE)
_tool('flatcam_teardrops', 'Create a new Gerber with native pad teardrops, inferring vias from circular pads.',
      units=UNITS, curved=dict(type='boolean'))
_tool('flatcam_solder_paste', 'Create legacy dispensing Geometry for flashed pads fitting the nozzle diameter.',
      units=UNITS, diameter=SIZE, margin_percent=_number(0, 100))
_tool('flatcam_two_sided_alignment', 'Create Excellon alignment holes outside the Gerber bounds for a board flip.',
      units=UNITS, diameter=SIZE, offset=SIZE, turn=_enum('L-R', 'T-B'), failsafe=dict(type='boolean'))
_tool('flatcam_markers', 'Add cross markers centered at [x,y] points to a new Gerber copy.',
      units=UNITS, thickness=SIZE, half_length=SIZE, points=_array(_array(COORD, 2, 2), 1, 100))
_tool('flatcam_find_optimal', 'Measure the minimum copper gap and safe isolation diameter in requested units.',
      units=UNITS)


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

    if name == 'flatcam_markers':
        thickness = args['thickness'] * factor
        lines = []
        for x, y in args['points']:
            lines.extend(marker_cross((x * factor, y * factor), thickness, args['half_length'] * factor))
        tools, solid, _ = gerber_marker_data(source.tools, source.solid_geometry, source.follow_geometry,
                                             lines, thickness, app.options, units)
        return solid, tools
    if name == 'flatcam_copper_thieving':
        fill, solid, tools = copper_fill(source.solid_geometry, source.tools, None, None, 0, 'rect',
                                         args['clearance'] * factor, args['margin'] * factor, 0,
                                         0, 0, 0, 0, 0, 0, 0, app.options['gerber_circle_steps'])
        if not fill:
            raise ValueError('No space for copper fill.')
        return solid, tools
    if name == 'flatcam_punch_gerber':
        return punch_geometry(source.solid_geometry, source.tools, source.tools.keys(), 'fixed',
                              args['diameter'] * factor, app.decimals, [True] * 5)
    if name == 'flatcam_teardrops':
        result = generate(source.tools, source.solid_geometry, None, dict(curved=args['curved']))
        if not result.generated:
            raise ValueError('No eligible teardrops.')
        return result.solid_geometry, result.tools
    if name == 'flatcam_solder_paste':
        paths = []
        data = dict(tools_solderpaste_margin=args['margin_percent'])
        copper = unary_union(source.solid_geometry)
        for tool in source.tools.values():
            for record in tool.get('geometry', []):
                if isinstance(record.get('follow'), Point) and 'solid' in record:
                    pad = record['solid'].intersection(copper)
                    if not pad.is_empty:
                        lines, _ = pad_geometry(pad, args['diameter'] * factor, data, units)
                        paths.extend(lines)
        return paths, None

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
        if name == 'flatcam_find_optimal':
            polygons = prepare_geometry(source.solid_geometry)
            if len(polygons) < 2:
                raise ValueError('Expected at least two disconnected copper regions.')
            gaps = find_distances(polygons, app.decimals)
            gap = min(gaps)
            safe_dia = app.dec_format(gap - 10 ** -app.decimals, app.decimals)
            if safe_dia <= 0:
                raise ValueError('Could not find a safe tool diameter.')
            scale_factor = _unit_factor(units, args['units'].upper())
            return dict(status='ok', minimum_gap=gap * scale_factor, safe_diameter=safe_dia * scale_factor,
                        units=args['units'].upper(), count=len(gaps[gap]))
        outname = args['outname']
        _output_name(outname)
        if not is_valid_name(outname) or any(obj.obj_options['name'].casefold() == outname.casefold()
                                            for obj in app.collection.get_list()):
            raise ValueError('Expected an unused project object name.')
        factor = _unit_factor(args['units'], units)
        if name == 'flatcam_two_sided_alignment':
            kind = 'excellon'
            diameter = args['diameter'] * factor
            drills = bounds_drills(source.bounds(), diameter, args['offset'] * factor, args['turn'], args['failsafe'])
        else:
            solid, tools = _artwork(app, name, args, source, units)
            kind = 'geometry' if tools is None else 'gerber'
            output = unary_union(solid)
            if output.is_empty or (name != 'flatcam_solder_paste' and not output.area > 0):
                raise ValueError('Empty fabrication output.')

        def initialize(obj, app_obj):
            obj.units = units
            obj.obj_options['units'] = units
            if kind == 'excellon':
                replace_generated(obj, diameter, drills, app.decimals)
                if not obj.source_file:
                    return 'fail'
            elif kind == 'geometry':
                obj.tools[1]['solid_geometry'] = solid
                if name == 'flatcam_solder_paste':
                    obj.tools[1]['tooldia'] = args['diameter'] * factor
            else:
                obj.solid_geometry = solid
                obj.tools = tools
                if obj.regenerate_source(name=outname) is False or not obj.source_file:
                    return 'fail'

        with JobCause(app):
            obj = app.app_obj.new_object(kind, outname, initialize, plot=False, autoselected=False)
            if obj is None or isinstance(obj, str) or app.collection.get_by_name(outname) is not obj:
                raise ValueError(JobCause.explain('Could not create ' + outname))
        return dict(status='ok', created=[outname], kind=kind)
    except Exception as exc:
        return dict(status='error', code='fabrication_failed', message=str(exc)[:1000])
