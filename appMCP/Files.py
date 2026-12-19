"""Confirmed, synchronous project file operations. Never use the generic file opener."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from PyQt6 import QtCore, QtWidgets


TOOLS = {}
PERMISSIONS = {}
TEXT = dict(type='string', minLength=1)
LIMIT = 100
FORMATS = {
    'gerber': 'gbr ger gerber grb gtl gbl gto gbo gts gbs gtp gbp gko gm1 gml g1 g2 g3 g4',
    'excellon': 'drl xln exc excellon',
    'gcode': 'gcode nc ngc tap cnc',
    'hpgl2': 'plt hpgl hpgl2',
    'svg': 'svg', 'dxf': 'dxf', 'png': 'png', 'pdf': 'pdf',
}
EXTENSIONS = {'.' + ext: kind for kind, extensions in FORMATS.items() for ext in extensions.split()}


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
_tool('file_import', 'read_file', 'Import Gerber, Excellon, SVG, DXF, HPGL2 or G-code as data.', SOURCE)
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
    return box.exec() == buttons.Yes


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


def _import(app, path, kind, item):
    io = app.f_handlers
    before = app.collection.get_list()
    outname = item.get('outname')
    if kind == 'board':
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
        raise ValueError('Import failed.')
    return dict(objects=created)


def _export(app, path, kind, obj):
    io = app.f_handlers
    name = obj.obj_options['name']
    if obj.kind not in ('gerber', 'excellon', 'geometry') or (
            kind in ('gerber', 'excellon') and obj.kind != kind):
        raise ValueError('Incompatible object and output format.')
    # Publish only a complete file, atomically refusing even a racing destination.
    with TemporaryDirectory(dir=path.parent) as folder:
        temp = Path(folder) / path.name
        if kind in ('png', 'pdf'):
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


def dispatch(client, name, args):
    app = client.app
    writing = name.startswith('file_export')
    folder = name == 'file_import_folder'
    identify = name == 'file_identify'
    completed = []

    def check():
        client.require('inspect')
        client.require(PERMISSIONS[name])
        if not writing and not identify:
            client.require('create')
        if app.call_source != 'app' or client.runner.session:
            raise ValueError('Expected an idle project.')

    def approve(message):
        selected = app.collection.get_selected()
        if not _confirm(app, message):
            raise PermissionError('File access declined.')
        check()
        if selected != app.collection.get_selected():
            raise ValueError('Project selection changed during confirmation.')

    try:
        check()
        items = args['files'] if name.endswith('_batch') else [args]
        if folder:
            root = _path(args['path'])
            approve('List supported PCB and CAM files in this folder?\n' + str(root))
            if root.resolve(strict=True) != root:
                raise ValueError('Indirect folder paths are not supported.')
            items = []
            for path in sorted(root.iterdir()):
                if _format(app.f_handlers, path) not in (None, 'png', 'pdf') and path.is_file():
                    items.append(dict(path=str(path)))
        if not 1 <= len(items) <= LIMIT:
            raise ValueError('Expected 1 to %d supported files.' % LIMIT)
        requests = []
        lines = []
        for item in items:
            path = _path(item['path'])
            kind = _format(app.f_handlers, path)
            if writing:
                if kind not in ('gerber', 'excellon', 'svg', 'dxf', 'png', 'pdf'):
                    raise ValueError('Unsupported export format.')
                obj = app.collection.get_by_name(item['name'])
                if obj is None or obj.obj_options['name'] != item['name']:
                    raise ValueError('Unknown object.')
                lines.append('%r → %s' % (item['name'], path))
            else:
                if kind in (None, 'png', 'pdf') or (name == 'file_import_board' and kind != 'board'):
                    raise ValueError('Unsupported input format.')
                obj = None
                lines.append(str(path))
            requests.append((item, path, kind, obj))
        action = 'Export new files' if writing else 'Identify file' if identify else 'Read and import files'
        approve(action + '?\n' + '\n'.join(lines))
        for item, path, kind, obj in requests:
            check()
            if path.resolve(strict=not writing) != path:
                raise ValueError('Indirect paths are not supported.')
            if writing:
                if os.path.lexists(path) or app.collection.get_by_name(item['name']) is not obj:
                    raise ValueError('Destination exists or export target changed.')
                details = _export(app, path, kind, obj)
            else:
                if not path.is_file():
                    raise ValueError('Expected a regular file.')
                if identify:
                    return dict(status='ok', path=str(path), format=kind)
                try:
                    details = _import(app, path, kind, item)
                except Exception as exc:
                    # Parser diagnostics may include arbitrary text from a malformed input.
                    raise ValueError('Could not import %s.' % path.name) from exc
            completed.append(dict(path=str(path), format=kind, **details))
        return dict(status='ok', completed=completed)
    except Exception as exc:
        return dict(status='error', code='file_error', message=str(exc), completed=completed)
