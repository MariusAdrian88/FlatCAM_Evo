"""Confirmed, synchronous project file operations. Never use the generic file opener."""

import os
from copy import deepcopy
from datetime import datetime
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from PyQt6 import QtCore, QtWidgets

from appCommon.Common import GracefulException
from appCommon.JobCause import JobCause
from appMCP import Approvals
from appWorkerStack import StopRequest


TOOLS = {}
PERMISSIONS = {}
TEXT = dict(type='string', minLength=1)
LIMIT = 100
IMAGES = {'png': 'PNG', 'jpeg': 'JPEG', 'bmp': 'BMP'}
FORMATS = {
    'gerber': 'gbr ger gerber grb gtl gbl gto gbo gts gbs gtp gbp gko gm1 gml g1 g2 g3 g4',
    'excellon': 'drl xln exc excellon',
    'gcode': 'gcode nc ngc tap cnc',
    'hpgl2': 'plt hpgl hpgl2',
    'svg': 'svg', 'dxf': 'dxf', 'png': 'png', 'pdf': 'pdf',
    'jpeg': 'jpg jpeg', 'bmp': 'bmp',
}
EXTENSIONS = {'.' + ext: kind for kind, extensions in FORMATS.items() for ext in extensions.split()}
APPROVAL_TIMEOUT_MS = 60000


class ApprovalTimeout(PermissionError):
    pass


def _schema(required, **properties):
    return dict(type='object', required=required, properties=properties, additionalProperties=False)


def _tool(name, permission, description, schema):
    TOOLS[name] = dict(name=name, description=description + ' Requires local confirmation and absolute paths.',
                       inputSchema=schema)
    PERMISSIONS[name] = permission


SOURCE = _schema(['path'], path=TEXT, outname=TEXT)
OUTPUT = _schema(['path', 'name'], path=TEXT, name=TEXT)
_tool('file_identify', 'read_file', 'Identify a supported input by extension (not validation).',
      _schema(['path'], path=TEXT))
_tool('file_import', 'read_file', 'Import Gerber, Excellon, SVG, DXF, HPGL2, G-code, vector PDF or '
      'PNG/JPEG/BMP as 96 DPI dark geometry.', SOURCE)
_tool('file_import_photocarve', 'read_file', 'Generate Photo Carve geometry from PNG/JPEG/BMP using preferences.',
      SOURCE)
_tool('file_import_pcbwizard', 'read_file', 'Import PcbWizard Excellon with its INF tool table (LZ).',
      _schema(['path', 'inf_path'], path=TEXT, inf_path=TEXT, outname=TEXT))
_tool('file_export_film', 'save_file', 'Export black film at object bounds to new SVG, PNG or PDF.',
      _schema(['path', 'name'], path=TEXT, name=TEXT, negative=dict(type='boolean')))
_tool('file_import_board', 'read_file', 'Import a native PCB file. Optional layer names, IDs or drill groups.',
      _schema(['path'], path=TEXT, outname=TEXT, layers=dict(type='array', minItems=1, items=TEXT)))
_tool('file_import_folder', 'read_file', 'Import supported files including boards, non-recursively.',
      _schema(['path'], path=TEXT))
_tool('file_export', 'save_file', 'Export a named object to new Gerber, Excellon, SVG, DXF, PNG or PDF.', OUTPUT)
for action, permission, item in [('import', 'read_file', SOURCE), ('export', 'save_file', OUTPUT)]:
    _tool('file_' + action + '_batch', permission, 'Batch %s in order. Stops on first failure.' % action,
          _schema(['files'], files=dict(type='array', items=item, minItems=1, maxItems=LIMIT)))


def _confirm(app, message):
    box = QtWidgets.QMessageBox(app.ui)
    box.setWindowTitle('FlatCAM Automation')
    box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    box.setText(message)
    buttons = QtWidgets.QMessageBox.StandardButton
    box.setStandardButtons(buttons.Yes | buttons.No)
    box.setDefaultButton(buttons.No)
    expired = False
    timer = QtCore.QTimer(box)
    timer.setSingleShot(True)

    def expire():
        nonlocal expired
        expired = True
        box.reject()

    timer.timeout.connect(expire)
    timer.start(APPROVAL_TIMEOUT_MS)
    try:
        approved = box.exec() == buttons.Yes
    finally:
        timer.stop()
        box.deleteLater()
    if expired:
        raise ApprovalTimeout('File approval timed out.')
    return approved


def _path(value):
    path = Path(value)
    if not path.is_absolute() or path.drive.startswith('\\') or '..' in path.parts or any(
            ':' in part or part.endswith((' ', '.')) or (
                os.path.isreserved(part) if hasattr(os.path, 'isreserved') else Path(part).is_reserved())
            for part in path.parts[1:]):
        raise ValueError('Expected an absolute local path.')
    if any(not c.isprintable() for c in value):
        raise ValueError('Invalid path.')
    return path


def _format(io, path):
    suffix = path.suffix.lower()
    if suffix in EXTENSIONS:
        return EXTENSIONS[suffix]
    if any(fmt['ext'] and suffix.endswith(fmt['ext']) for fmt in io.PCB_FORMATS.values()):
        return 'board'
    if path.name.lower().endswith(('.tgz', '.tar.gz', '.tar', '.zip', '.xml', '.cvg', '.xml.gz')):
        return 'board'
    return None


def _pdf(app, path, name, stop):
    from appParsers.ParsePDF import PdfParser
    from appParsers.PdfStreamParser import get_pdf_parser
    from camlib import app_option

    streams = get_pdf_parser(app.defaults).extract_page_streams(str(path))
    parser = PdfParser(units=app.app_units, resolution=app_option(app, 'gerber_circle_steps'),
                       abort=lambda: stop.pressed or app.abort_flag, options=app.options)
    pages = [parser.parse_pdf(pdf_content=stream) for stream in streams]
    for number, layers in enumerate(pages, 1):
        suffix = '_p%d' % number if len(pages) > 1 else ''
        for layer, apertures in layers.items():
            if stop.pressed:
                raise GracefulException
            if apertures:
                render = (app.pdf_tool.layer_rendering_as_excellon if layer == 0 else
                          app.pdf_tool.layer_rendering_as_gerber)
                before = app.collection.get_list()
                render(str(path), apertures, layer, suffix)
                if name:
                    for obj in app.collection.get_list():
                        if obj not in before:
                            app.collection.rename_object(obj, '%s_%s%s' % (name, layer, suffix))


def _pcbwizard(app, path, info, name):
    from appPlugins.ToolPcbWizard.PcbWizardGen import merge_excellon, parse_inf

    tools, formats = parse_inf(info.read_text().splitlines())
    if not tools or len(formats) != 1:
        return 'fail'
    lines = path.read_text().splitlines(keepends=True)
    if not any(line.strip() == 'M48' for line in lines):
        return 'fail'
    source = merge_excellon(lines, tools, *formats[0], 'LZ', app.version, app.version_date,
                            datetime.now().strftime('%A, %d %B %Y at %H:%M'))

    def initialize(obj, app_obj):
        if obj.parse_file(file_obj=StringIO(source)) == 'fail' or obj.create_geometry() == 'fail':
            return 'fail'
        if not any(tool['solid_geometry'] for tool in obj.tools.values()):
            return 'fail'
        obj.source_file = source

    return app.app_obj.new_object('excellon', name, initialize)


def _image(app, path, kind, outname, carve):
    from PIL import Image, ImageOps

    with Image.open(path, formats=[IMAGES[kind]]) as source:
        image = ImageOps.exif_transpose(source)
    if not carve:
        import numpy as np
        from appPlugins.ToolImage.ImageGen import raster_geometries

        rgba = image.convert('RGBA')
        background = Image.new('RGBA', image.size, 'white')
        gray = np.asarray(Image.alpha_composite(background, rgba).convert('L'))
        factor = (25.4 if app.app_units.lower() == 'mm' else 1) / 96
        geometry = raster_geometries(gray, gray <= 250, factor)
        return app.image_tool.import_image(str(path), outname=outname, prepared_geometry=geometry, silent=True)

    from appPlugins.ToolPhotoCarve.PhotoCarveGen import capture_machine, run_job
    from appPlugins.ToolPhotoCarve.PhotoCarveModel import JobParams
    from appPlugins.ToolPhotoCarve.PhotoCarveObject import build_geometry, embed_source

    params = JobParams.from_options(app.options, image.size, *capture_machine(app))
    result = run_job(image, params)
    defaults = deepcopy({k: v for k, v in app.options.items() if k.startswith('tools_mill_')})
    built = build_geometry(result, params, defaults, embed_source(image, str(path), params))

    def initialize(obj, app_obj):
        obj.tools = built['tools']
        obj.obj_options['photocarve'] = built['photocarve']

    return app.app_obj.new_object('geometry', outname or path.stem + '_photocarve', initialize)


def _import(app, path, kind, item, action, stop):
    io = app.f_handlers
    before = app.collection.get_list()
    outname = item.get('outname')
    if action == 'file_import_pcbwizard':
        info = _path(item['inf_path'])
        if info.resolve(strict=True) != info or not info.is_file():
            raise ValueError('Expected a regular INF file.')
        result = _pcbwizard(app, path, info, outname or path.name)
    elif kind in IMAGES:
        result = _image(app, path, kind, outname, action == 'file_import_photocarve')
    elif kind == 'pdf':
        result = _pdf(app, path, outname, stop)
    elif kind == 'board':
        result = io.import_board(str(path), layers=item.get('layers'), outname=outname)
    elif kind in ('svg', 'dxf'):
        method = io.import_svg if kind == 'svg' else io.import_dxf
        result = method(str(path), outname=outname)
    else:
        method = {'gerber': io.open_gerber, 'excellon': io.open_excellon,
                  'gcode': io.open_gcode, 'hpgl2': io.open_hpgl2}[kind]
        result = method(str(path), outname=outname)
    created = [dict(name=o.obj_options['name'], kind=o.kind) for o in app.collection.get_list() if o not in before]
    if result == 'fail' or not created:
        raise ValueError(JobCause.explain('Import failed.'))
    return dict(objects=created)


def _export(app, path, kind, obj, film):
    io = app.f_handlers
    name = obj.obj_options['name']
    if obj.kind == 'cncjob':
        if film is not None or kind not in ('dxf', 'svg'):
            raise ValueError('CNC job artwork can be exported as DXF or SVG.')
    elif obj.kind not in ('gerber', 'excellon', 'geometry') or (
            kind in ('gerber', 'excellon') and obj.kind != kind):
        raise ValueError('Incompatible object and output format.')
    # Publish only a complete file, atomically refusing even a racing destination.
    with TemporaryDirectory(dir=path.parent) as folder:
        temp = Path(folder) / path.name
        if film is not None:
            from appPlugins.ToolFilm import FilmGen

            geometry = app.film_tool.get_film_geometry(obj)
            artifact = FilmGen.generate_film(dict(
                geometry=geometry, box=geometry, transform={}, units=obj.units, name=name, format=kind,
                page_size=None, dpi=app.options.get('tools_film_png_dpi', 300), margin=0, color='#000000',
                stroke=app.options.get('tools_film_scale_stroke', 0), negative=film, rounded=False, convex=False))
            data = artifact['data']
            temp.write_bytes(data.encode('utf-8') if kind == 'svg' else data)
        elif kind in ('png', 'pdf'):
            from appPlugins.ToolFilm import FilmGen

            svg, dpi = io.make_image_document(obj, app.options.get('tools_film_png_dpi', 300))
            FilmGen.write_output_file(svg, str(temp), kind, None, obj.units, obj.bounds(), dpi=dpi)
        else:
            if kind == 'svg':
                data = io.make_svg_document(obj)
            else:
                method = {'gerber': io.export_gerber, 'excellon': io.export_excellon, 'dxf': io.export_dxf}[kind]
                data = method(name, str(temp), local_use=obj, use_thread=False)
            if not data or data == 'fail':
                raise ValueError('Export failed.')
            temp.write_text(data, encoding='utf-8')
        size = temp.stat().st_size
        if not size:
            raise ValueError('Empty output.')
        os.link(temp, path)
    return dict(name=name, bytes=size)


def _working(app):
    """A process: a press of Cancel sets the flag only while one (or a worker task) runs."""
    return app.proc_container.new('%s...' % _("Working"))


def dispatch(client, name, args):
    from appMCP.Gerber import UserEditing

    app = client.app
    context = app.projects.active
    writing = name.startswith('file_export')
    folder = name == 'file_import_folder'
    identify = name == 'file_identify'
    completed = []
    stop = StopRequest(app.cleanup)

    def cancelled(message):
        return dict(status='error', code='cancelled', completed=completed, message=message)

    def check():
        client.require('inspect')
        client.require(PERMISSIONS[name])
        if not writing and not identify:
            client.require('create')
        client.require_idle(name)
        if app.projects.active is not context:
            raise ValueError('The active project changed.')

    def approve(paths):
        # a parent folder first: its grant covers the subfolders
        for path in sorted(paths, key=lambda p: len(p.parts)):
            if path.resolve(strict=not writing) != path:
                raise ValueError('Indirect paths are not supported.')
            if not Approvals.folder_allowed(client, path, writing):
                raise PermissionError('File access declined.')
        # the project must be the same; an export checks its object again before it writes
        check()

    try:
        check()
        items = args['files'] if name.endswith('_batch') else [args]
        if folder:
            root = _path(args['path'])
            if root.resolve(strict=True) != root:
                raise ValueError('Indirect folder paths are not supported.')
            approve([root])
            if root.resolve(strict=True) != root:
                raise ValueError('Indirect folder paths are not supported.')
            items = []
            for path in sorted(root.iterdir()):
                if _format(app.f_handlers, path) and path.is_file():
                    items.append(dict(path=str(path)))
        if not 1 <= len(items) <= LIMIT:
            raise ValueError('Expected 1 to %d supported files.' % LIMIT)
        requests = []
        paths = []
        for item in items:
            path = _path(item['path'])
            kind = _format(app.f_handlers, path)
            if writing:
                if name == 'file_export_film' and kind not in ('svg', 'png', 'pdf'):
                    raise ValueError('Unsupported film format.')
                if kind not in ('gerber', 'excellon', 'svg', 'dxf', 'png', 'pdf'):
                    raise ValueError('Unsupported export format.')
                obj = app.collection.get_by_name(item['name'])
                if obj is None or obj.obj_options['name'] != item['name']:
                    raise ValueError('Unknown object.')
            else:
                if not kind or (name == 'file_import_board' and kind != 'board') or (
                        name == 'file_import_photocarve' and kind not in IMAGES):
                    raise ValueError('Unsupported input format.')
                if name == 'file_import_pcbwizard':
                    info = _path(item['inf_path'])
                    if kind != 'excellon' or info.suffix.lower() != '.inf':
                        raise ValueError('Expected Excellon and INF files.')
                    paths.append(info)
                obj = None
            requests.append((item, path, kind, obj))
            paths.append(path)
        if not identify:
            approve(paths)
        for item, path, kind, obj in requests:
            check()
            if stop.pressed:
                return cancelled('The user stopped the task.')
            if path.resolve(strict=not writing) != path:
                raise ValueError('Indirect paths are not supported.')
            if writing:
                if os.path.lexists(path) or app.collection.get_by_name(item['name']) is not obj:
                    raise ValueError('Destination exists or export target changed.')
                film = item.get('negative', False) if name == 'file_export_film' else None
                with _working(app):
                    details = _export(app, path, kind, obj, film)
            else:
                if not path.is_file():
                    raise ValueError('Expected a regular file.')
                if identify:
                    return dict(status='ok', path=str(path), format=kind)
                try:
                    with JobCause(app), _working(app):
                        details = _import(app, path, kind, item, name, stop)
                except Exception as exc:
                    if stop.pressed:
                        return cancelled('The user stopped the task. The file %s was not imported.' % path.name)
                    # Parser diagnostics may include arbitrary text from a malformed input.
                    raise ValueError('Could not import %s.' % path.name) from exc
            completed.append(dict(path=str(path), format=kind, **details))
        if stop.pressed:
            return cancelled('The user stopped the task.')
        return dict(status='ok', completed=completed)
    except ApprovalTimeout as exc:
        return dict(status='error', code='cancelled', message=str(exc), completed=completed)
    except UserEditing as exc:
        return dict(status='error', code=exc.code, message=str(exc), completed=completed)
    except Exception as exc:
        return dict(status='error', code='file_error', message=str(exc), completed=completed)
    finally:
        stop.close()
