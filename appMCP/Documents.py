"""Plain text offsets are Unicode character indices, not Qt UTF-16 positions."""

import os
import re
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from PyQt6.QtGui import QFont, QTextCharFormat, QTextCursor, QTextDocument

from appCommon.JobCause import JobCause
from appMCP import Approvals, Files
from appMCP.ProjectObjects import NAMES


TOOLS = {}
PERMISSIONS = {}
BOOL = dict(type='boolean')
OFFSET = dict(type='integer', minimum=0)
TEXT = dict(type='string', maxLength=100000)
QUERY = dict(type='string', minLength=1, maxLength=1024)
NAME = dict(type='string', minLength=1, maxLength=255)
PATH = dict(type='string', minLength=1, maxLength=4096)
EOL = {'lf': '\n', 'crlf': '\r\n', 'cr': '\r'}


def _tool(key, permission, description, required=(), **fields):
    if key not in ('document_create', 'document_import', 'document_import_pdf', 'document_preview', 'script_create'):
        fields.update(names=NAMES, selected=BOOL)
        description += ' Supply one name in names or selected:true.'
    key = 'flatcam_' + key
    schema = dict(type='object', properties=fields, required=list(required), additionalProperties=False)
    TOOLS[key] = dict(name=key, description=description, inputSchema=schema)
    PERMISSIONS[key] = permission


for kind in ('document', 'gcode'):
    _tool(kind + '_read', 'inspect', f'Read {kind} text from zero-based character start.',
          start=OFFSET, count=dict(type='integer', minimum=1, maximum=10000))
    _tool(kind + '_find', 'inspect', f'Find up to 100 literal case-sensitive {kind} matches from character start; '
          'offset (matches to skip) and limit give the other pages.', ('query',), query=QUERY, start=OFFSET,
          offset=OFFSET, limit=dict(type='integer', minimum=1, maximum=100))
_tool('document_create', 'create', 'Create a plain text document.', ('name',), name=NAME, text=TEXT)
_tool('document_import_pdf', 'read_file', 'Embed a validated local PDF as a new document after approval.',
      ('path', 'name'), path=PATH, name=NAME)
_tool('document_export_pdf', 'save_file', 'Save the retained PDF to a new local .pdf after approval.',
      ('path',), path=PATH)
_tool('script_create', 'create', 'Create a script from reviewed plain text without running it.',
      ('name', 'text'), name=NAME, text=dict(type='string', maxLength=4096))
_tool('script_save', 'save_file', 'Save reviewed script text to a new local .txt only; never execute.',
      ('path',), path=PATH)
_tool('document_print', 'save_file', 'Open the local print dialog of the system for plain text only.')
_tool('document_import', 'read_file', 'Import an absolute local UTF-8 .txt as plain text with local approval.',
      ('path', 'name'), path=PATH, name=NAME)
_tool('document_preview', 'read_file', 'Preview absolute local UTF-8 .txt, .tcl, .FlatScript, .FlatConfig or '
      '.json as inert text with local approval. Never runs code or loads settings.',
      ('path',), path=PATH, start=OFFSET, count=dict(type='integer', minimum=1, maximum=10000))
_tool('document_export', 'save_file', 'Export plain UTF-8 text to a new absolute local .txt with local approval. '
      'Defaults to LF; formatting is omitted.', ('path',), path=PATH,
      eol=dict(type='string', enum=list(EOL), maxLength=4))
_tool('document_edit', 'modify', 'Replace [start,end) characters; equal offsets insert plain text.',
      ('start', 'end', 'text'), start=OFFSET, end=OFFSET, text=TEXT)
_tool('document_replace', 'modify', 'Replace all literal case-sensitive matches (maximum 100).',
      ('query', 'text'), query=QUERY, text=TEXT)
_tool('document_format', 'modify', 'Format [start,end) characters.', ('start', 'end'),
      start=OFFSET, end=OFFSET, bold=BOOL, italic=BOOL, underline=BOOL,
      size=dict(type='integer', minimum=1, maximum=144))
_tool('document_settings', 'modify', 'Set session read-only mode for the document.', ('read_only',), read_only=BOOL)
_tool('gcode_comment_copy', 'create', 'Copy an imported job with a trailing parenthesized ASCII comment only.',
      ('name', 'comment'), name=NAME, comment=dict(type='string', minLength=1, maxLength=80,
                                                  pattern='^[A-Za-z0-9 ._-]+$'))


def _validate(name, args):
    if name not in TOOLS:
        raise ValueError('Unknown text tool.')
    schema = TOOLS[name]['inputSchema']
    if not set(schema['required']).issubset(args) or args.keys() - schema['properties'].keys():
        raise ValueError('Missing or unknown text arguments.')
    for key, value in args.items():
        field = schema['properties'][key]
        if key == 'names':
            continue  # Client.targets validates project names.
        if field['type'] == 'boolean':
            valid = type(value) is bool
        elif 'enum' in field:
            valid = value in field['enum']
        elif field['type'] == 'integer':
            valid = type(value) is int and field['minimum'] <= value <= field.get('maximum', value)
        else:
            valid = (isinstance(value, str) and field.get('minLength', 0) <= len(value) <= field['maxLength']
                     and '\0' not in value and ('pattern' not in field or re.fullmatch(field['pattern'], value)))
        if not valid:
            raise ValueError('Invalid ' + key)


def _create(app, args, source=None):
    name = args['name']
    if not name.strip() or app.collection.get_by_name(name) is not None:
        raise ValueError('Expected a new object name.')

    def initialize(obj, app_obj):
        if source is None:
            obj.document_type = 'text'
            obj.source_file = args.get('text', '')
        else:
            data = source.to_dict()
            data.pop('history_uid', None)
            data['obj_options'] = dict(source.obj_options, name=name)
            obj.from_dict(deepcopy(data))
            last = next(reversed(obj.tools.values()))
            suffix = '\n(' + args['comment'] + ')\n'
            last['gcode'] = (last.get('gcode') or '') + suffix
            if not obj.regenerate_source() or obj.source_file != source.source_file + suffix:
                return 'fail'

    with JobCause(app):
        kind = 'document' if source is None else 'cncjob'
        obj = app.app_obj.new_object(kind, name, initialize, plot=False, autoselected=False)
        if obj is None or obj == 'fail':
            raise ValueError(JobCause.explain('Object creation failed.'))
    return dict(status='ok', name=obj.obj_options['name'])


def _print_dialog(app):
    from PyQt6.QtPrintSupport import QAbstractPrintDialog, QPrintDialog, QPrinter

    printer = QPrinter()
    dialog = QPrintDialog(printer, app.ui)
    dialog.setOption(QAbstractPrintDialog.PrintDialogOption.PrintToFile, False)
    if not dialog.exec():
        return None
    if (not printer.isValid() or printer.outputFileName() or
            printer.outputFormat() != QPrinter.OutputFormat.NativeFormat):
        raise ValueError('Expected a local printer, not a file.')
    return printer


def _check_script(text):
    if len(text) > 4096 or any(not c.isprintable() and c not in '\n\t' for c in text):
        raise ValueError('Expected up to 4096 printable script characters, tabs or LF.')


def _approved(client, name, args):
    app = client.app
    context = app.projects.active
    path = Files._path(args['path']) if 'path' in args else None
    preview = name == 'flatcam_document_preview'
    printing = name == 'flatcam_document_print'
    creating = name == 'flatcam_script_create'
    script = name == 'flatcam_script_save'
    pdf = name.endswith('_pdf')
    writing = name in ('flatcam_document_export', 'flatcam_document_export_pdf', 'flatcam_script_save')
    if path and path.suffix.lower() != ('.pdf' if pdf else '.txt') and not (
            preview and path.suffix.lower() in ('.tcl', '.flatscript', '.flatconfig', '.json')):
        raise ValueError('Unsupported text file extension.')

    def check():
        client.require('inspect')
        client.require(PERMISSIONS[name])
        if name in ('flatcam_document_import', 'flatcam_document_import_pdf'):
            client.require('create')
        client.require_idle(name)
        if app.projects.active is not context or app.projects.is_busy():
            raise ValueError('The active project changed or is busy. Try again.')
        sender = getattr(app, 'grbl_sender_tool', None)
        if printing and sender is not None and sender.machine_connected():
            # the print dialog of the system is modal: it would block the Stop
            raise ValueError('Disconnect the machine before printing.')
        if writing or printing:
            targets = client.targets(args)
            if len(targets) != 1:
                raise ValueError('Expected one target.')
            obj = targets[0]
            if script and obj.kind == 'script':
                return obj, obj.source_file
            if not script and obj.kind == 'document':
                if pdf and obj.document_type == 'pdf':
                    return obj, obj.pdf_data
                if not pdf and obj.document_type in ('html', 'text'):
                    return obj, obj._export_qdocument().toPlainText()
            raise ValueError('Unexpected document type.')
        return None, None

    obj, text = check()
    if creating:
        _check_script(args['text'])
    if script:
        _check_script(text)
    # asks only for the permission of the folder; the print dialog of the system is the question of a print
    try:
        Approvals.asks(client, name, args)
    except Files.ApprovalTimeout as exc:
        return dict(status='error', code='cancelled', message=str(exc))
    if check() != (obj, text):
        raise ValueError('Document changed during confirmation.')
    if printing:
        printer = _print_dialog(app)
        if printer is None:
            raise PermissionError('Printing declined.')
        if check() != (obj, text):
            raise ValueError('Document changed during print selection.')
        document = QTextDocument()
        document.setPlainText(text)
        document.print(printer)
        return dict(status='ok')
    if creating:
        return _new_object(app, 'script', args['name'], args['text'])
    try:
        if path.resolve(strict=not writing) != path:
            raise ValueError('Indirect paths are not supported.')
        if writing:
            if os.path.lexists(path):
                raise ValueError('Destination already exists.')
            eol = args.get('eol', 'lf')
            with TemporaryDirectory(dir=path.parent) as folder:
                temp = Path(folder) / path.name
                temp.write_bytes(text if pdf else text.replace('\n', EOL[eol]).encode('utf-8'))
                if path.resolve() != path:
                    raise ValueError('Destination changed.')
                os.link(temp, path)
            result = dict(status='ok', path=str(path))
            if not pdf:
                result['eol'] = eol
            return result
        if not path.is_file():
            raise ValueError('Expected a regular file.')
        with path.open('rb') as stream:
            if pdf:
                return _new_object(app, 'document', args['name'], stream.read())
            raw = stream.read(400004)
        if len(raw) > 400003 or b'\0' in raw:
            raise ValueError('Expected a UTF-8 text file of at most 100000 characters.')
        text = raw.decode('utf-8-sig')
    except (OSError, UnicodeError) as exc:
        raise ValueError('Could not access document file.') from exc
    if len(text) > TEXT['maxLength']:
        raise ValueError('Expected at most 100000 characters.')
    if not preview:
        return _create(app, dict(name=args['name'], text=text.replace('\r\n', '\n').replace('\r', '\n')))
    start = args.get('start', 0)
    if start > len(text):
        raise ValueError('Invalid preview offset.')
    endings = set(re.findall(r'\r\n?|\n', text))
    eol = next((key for key, value in EOL.items() if endings == {value}), 'mixed' if endings else 'none')
    return dict(status='ok', text=text[start:start + args.get('count', 10000)], length=len(text), eol=eol)


def _new_object(app, kind, name, data):
    if not name.strip() or app.collection.get_by_name(name) is not None:
        raise ValueError('Expected a new object name.')

    def initialize(obj, app_obj):
        if kind == 'document':
            obj.set_pdf(data)
        else:
            obj.source_file = data

    with JobCause(app):
        obj = app.app_obj.new_object(kind, name, initialize, plot=False, autoselected=False)
        if obj is None or obj == 'fail':
            raise ValueError(JobCause.explain('Could not create ' + kind))
    return dict(status='ok', name=obj.obj_options['name'])


def _matches(text, query, start, count=101):
    matches = []
    while len(matches) < count:
        start = text.find(query, start)
        if start < 0:
            break
        matches.append(start)
        start += len(query)
    return matches


def _format(args):
    fmt = QTextCharFormat()
    if 'bold' in args:
        fmt.setFontWeight(QFont.Weight.Bold if args['bold'] else QFont.Weight.Normal)
    if 'italic' in args:
        fmt.setFontItalic(args['italic'])
    if 'underline' in args:
        fmt.setFontUnderline(args['underline'])
    if 'size' in args:
        fmt.setFontPointSize(args['size'])
    if fmt.isEmpty():
        raise ValueError('Supply formatting.')
    return fmt


def dispatch(client, name, args):
    _validate(name, args)
    if 'path' in args or name in ('flatcam_document_print', 'flatcam_script_create'):
        return _approved(client, name, args)
    app = client.app
    client.require_idle(name)
    if name == 'flatcam_document_create':
        return _create(app, args)
    objects = client.targets(args)
    if len(objects) != 1:
        raise ValueError('Expected one target.')
    obj = objects[0]
    if name.startswith('flatcam_gcode_'):
        if obj.kind != 'cncjob':
            raise ValueError('Expected a CNC job.')
        if name == 'flatcam_gcode_comment_copy':
            if not obj.gcode_imported or obj.edited_source_file or not obj.tools:
                raise ValueError('Expected an unedited imported job.')
            return _create(app, args, obj)
        text = obj.source_file
    else:
        if obj.kind != 'document' or obj.document_type not in ('html', 'text'):
            raise ValueError('Expected a text document.')
        tab = obj.document_editor_tab
        editor = tab.code_editor if tab is not None else None
        if name == 'flatcam_document_settings':
            obj.read_only = args['read_only']
            if editor is not None:
                editor.setReadOnly(obj.read_only)
            return dict(status='ok', read_only=obj.read_only)
        doc = obj._export_qdocument()
        text = doc.toPlainText()
    start = args.get('start', 0)
    end = args.get('end', start)
    if not isinstance(text, str) or not start <= end <= len(text):
        raise ValueError('Invalid text or range.')
    if name.endswith('_read'):
        return dict(status='ok', text=text[start:start + args.get('count', 10000)], length=len(text))
    if name.endswith('_find'):
        offset = args.get('offset', 0)
        end = offset + args.get('limit', 100)
        matches = _matches(text, args['query'], start, end + 1)
        report = dict(status='ok', matches=matches[offset:end], more=len(matches) > end)
        if report['more'] and ('offset' in args or 'limit' in args):
            report['next_offset'] = end
        return report
    if obj.read_only or (editor is not None and editor.isReadOnly()):
        raise ValueError('Document is read-only.')
    if name.endswith('_replace'):
        matches = _matches(text, args['query'], 0)
        if not matches or len(matches) > 100 or len(matches) * len(args['text']) > 100000:
            raise ValueError('Expected 1–100 matches and at most 100000 replacement characters.')
        ranges = [(i, i + len(args['query'])) for i in matches]
    else:
        ranges = [(start, end)]
    fmt = _format(args) if name.endswith('_format') else None
    if fmt is not None and start == end:
        raise ValueError('Select text to format.')
    cursor = QTextCursor(doc)
    cursor.beginEditBlock()
    try:
        for left, right in reversed(ranges):
            cursor.setPosition(len(text[:left].encode('utf-16-le')) // 2)
            cursor.setPosition(len(text[:right].encode('utf-16-le')) // 2, QTextCursor.MoveMode.KeepAnchor)
            if fmt is not None:
                cursor.mergeCharFormat(fmt)
            else:
                cursor.insertText(args['text'])
    finally:
        cursor.endEditBlock()
    if editor is None:
        if fmt is not None:
            obj.document_type = 'html'
        obj.source_file = doc.toHtml() if obj.document_type == 'html' else doc.toPlainText()
    app.should_we_save = True
    return dict(status='ok', changed=len(ranges))
