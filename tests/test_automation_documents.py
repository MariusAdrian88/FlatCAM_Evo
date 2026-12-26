import pytest

from test_automation import real_app


@pytest.fixture
def call(real_app, monkeypatch):
    from appMCP import Documents
    from appMCP.Gerber import Client

    client = Client(real_app)
    monkeypatch.setattr(client.runner, 'permissions', dict(inspect=True, create=True, modify=True,
                                                         read_file=True, save_file=True))
    return lambda tool, **args: Documents.dispatch(client, 'flatcam_' + tool, args)


def test_document_edit_and_format(real_app, call):
    name = call('document_create', name='notes', text='😀 <b> two two')['name']
    target = dict(names=[name])
    assert call('document_find', **target, query='two')['matches'] == [6, 10]
    call('document_replace', **target, query='two', text='one')
    call('document_edit', **target, start=2, end=5, text='x')
    assert call('document_read', **target)['text'] == '😀 x one one'
    call('document_format', **target, start=4, end=7, bold=True)
    obj = real_app.collection.get_by_name(name)
    assert obj._export_qdocument().find('one').charFormat().font().bold()
    call('document_settings', **target, read_only=True)
    with pytest.raises(ValueError):
        call('document_edit', **target, start=0, end=1, text='')

    many = dict(names=[call('document_create', name='many', text='a ' * 150)['name']], query='a')
    plain = call('document_find', **many)
    assert plain == dict(status='ok', matches=list(range(0, 200, 2)), more=True)
    first = call('document_find', **many, offset=0)
    second = call('document_find', **many, offset=first['next_offset'])
    assert first['matches'] + second['matches'] == list(range(0, 300, 2))
    assert first['more'] and not second['more'] and 'next_offset' not in second
    assert call('document_find', **many, start=2, offset=148)['matches'] == [298]
    assert call('document_find', **many, offset=1000, limit=1)['matches'] == []
    with pytest.raises(ValueError):
        call('document_find', **many, limit=101)


def test_job_comment_copy(real_app, call):
    def initialize(job, app):
        job.gcode_imported = True
        job.tools = {1: dict(gcode='G21\nG1 X1 F100\n', data={}, tooldia=1,
                             solid_geometry=[], gcode_parsed=[])}
        job.regenerate_source()

    real_app.app_obj.new_object('cncjob', 'original', initialize, plot=False)
    target = dict(names=['original'])
    before = call('gcode_read', **target)['text']
    assert call('gcode_find', **target, query='X1')['matches'] == [before.index('X1')]
    with pytest.raises(ValueError):
        call('gcode_comment_copy', **target, name='unsafe', comment='stop)\nM3')
    copy = call('gcode_comment_copy', **target, name='review', comment='review only')
    assert call('gcode_read', names=[copy['name']])['text'].startswith(before)
    assert 'review only' in call('gcode_read', names=[copy['name']])['text']
    assert call('gcode_read', **target)['text'] == before


def test_document_files(call, tmp_path, monkeypatch):
    from appMCP import Files

    source = tmp_path / 'notes.txt'
    source.write_bytes('é\r\n<b>literal</b>'.encode())
    monkeypatch.setattr(Files, '_confirm', lambda app, message: False)
    with pytest.raises(PermissionError):
        call('document_import', path=str(source), name='notes_import')
    monkeypatch.setattr(Files, '_confirm', lambda app, message: True)
    name = call('document_import', path=str(source), name='notes_import')['name']
    target = dict(names=[name])
    assert call('document_read', **target)['text'] == 'é\n<b>literal</b>'
    output = tmp_path / 'output.txt'
    call('document_export', **target, path=str(output), eol='crlf')
    assert output.read_bytes() == source.read_bytes()
    for path in (output, tmp_path / 'run.tcl', 'relative.txt'):
        with pytest.raises(ValueError):
            call('document_export', **target, path=str(path))
    assert output.read_bytes() == source.read_bytes()
    assert not (tmp_path / 'run.tcl').exists()


def test_inert_preview(call, real_app, tmp_path, monkeypatch):
    from appMCP import Files

    before = real_app.collection.get_list()
    monkeypatch.setattr(Files, '_confirm', lambda app, message: True)
    for suffix in ('.tcl', '.FlatConfig'):
        path = tmp_path / ('view' + suffix)
        path.write_bytes(b'error "not executed"\r\n')
        result = call('document_preview', path=str(path))
        assert result['text'] == 'error "not executed"\r\n'
        assert result['eol'] == 'crlf'
        with pytest.raises(ValueError):
            call('document_import', path=str(path), name='script')
    assert real_app.collection.get_list() == before


def test_embedded_pdf_round_trip(call, tmp_path, monkeypatch):
    from PyQt6.QtGui import QTextDocument
    from appMCP import Files

    monkeypatch.setattr(Files, '_confirm', lambda app, message: True)
    source = tmp_path / 'input.pdf'
    source.write_bytes(b'not a PDF')
    with pytest.raises(ValueError):
        call('document_import_pdf', name='embedded', path=str(source))
    from PyQt6.QtCore import QBuffer, QIODevice
    from PyQt6.QtGui import QPdfWriter

    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    writer = QPdfWriter(buffer)
    QTextDocument('sample').print(writer)
    del writer
    source.write_bytes(bytes(buffer.data()))
    name = call('document_import_pdf', name='embedded', path=str(source))['name']
    output = tmp_path / 'retained.pdf'
    call('document_export_pdf', names=[name], path=str(output))
    assert output.read_bytes() == source.read_bytes()
    with pytest.raises(ValueError):
        call('document_export_pdf', names=[name], path=str(output))


def test_script_approval_and_save(call, real_app, tmp_path, monkeypatch):
    from appMCP import Files

    monkeypatch.setattr(real_app, 'script_processing', lambda *a, **kw: pytest.fail('script executed'))
    text = 'puts "<literal>"\n'
    path = tmp_path / 'saved.txt'
    monkeypatch.setattr(Files, '_confirm', lambda app, message: pytest.fail('a script in the project asks nothing'))
    with pytest.raises(ValueError):
        call('script_create', name='draft', text='puts \x1b')
    name = call('script_create', name='draft', text=text)['name']
    assert real_app.collection.get_by_name(name).kind == 'script'
    monkeypatch.setattr(Files, '_confirm', lambda app, message: False)
    with pytest.raises(PermissionError):
        call('script_save', names=[name], path=str(path))
    assert not path.exists()
    messages = []
    monkeypatch.setattr(Files, '_confirm', lambda app, message: not messages.append(message))
    with pytest.raises(ValueError):
        call('script_save', names=[name], path=str(tmp_path / 'unsafe.FlatScript'))
    call('script_save', names=[name], path=str(path))
    assert path.read_bytes() == text.encode()
    assert len(messages) == 1 and str(tmp_path) in messages[0]


def test_print_declined(call, real_app, monkeypatch):
    from types import SimpleNamespace
    from appMCP import Documents, Files

    name = call('document_create', name='printable', text='sample')['name']
    # the print dialog of the system is the only question
    monkeypatch.setattr(Files, '_confirm', lambda app, message: pytest.fail('a second question'))
    monkeypatch.setattr(Documents, '_print_dialog', lambda app: None)
    with pytest.raises(PermissionError):
        call('document_print', names=[name])
    # a modal dialog of the system would block the Stop of a connected machine
    monkeypatch.setattr(real_app, 'grbl_sender_tool', SimpleNamespace(machine_connected=lambda: True),
                        raising=False)
    monkeypatch.setattr(Documents, '_print_dialog', lambda app: pytest.fail('the print dialog opened'))
    with pytest.raises(ValueError, match='Disconnect the machine'):
        call('document_print', names=[name])
