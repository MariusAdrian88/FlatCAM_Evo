


# ======================================================================
# merged from tests/test_startup_args.py
# ======================================================================
"""
A file given to FlatCAM on the command line (a double-click on a file associated with FlatCAM, or the command line
that a second launch sends to the open window) gets its type from its last extension only. Windows also picks the
program by the last extension: 'top_copper.tcl.gtl' is a Gerber and must not run as a Tcl script.

A Tcl script given this way runs only after a Yes; the default answer is No. The --shellfile option and the headless
runs do not go through App.on_startup_args().
"""

import os
import threading
import time
import types
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from PyQt6 import QtCore, QtNetwork, QtWidgets

import appMain
from appCommon import SingleInstance
from appHandlers.appIO import appIO
from defaults import AppDefaults

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope='module')
def qapp():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _list_text(key):
    """the read-only text box of a file association list in Preferences -> Utilities, with the default list"""
    return SimpleNamespace(get_value=lambda: AppDefaults.factory_defaults[key])


def make_app(answer=False, f_handlers=None):
    """
    The parts of App that on_startup_args() uses.

    :param answer:  what the user answers to the 'Run this script?' question
    """
    ui = SimpleNamespace(
        util_pref_form=SimpleNamespace(
            fa_excellon_group=SimpleNamespace(exc_list_text=_list_text('fa_excellon')),
            fa_gcode_group=SimpleNamespace(gco_list_text=_list_text('fa_gcode')),
            fa_gerber_group=SimpleNamespace(grb_list_text=_list_text('fa_gerber'))),
        plot_tab_area=Mock(),
        plot_tab=Mock())
    app = SimpleNamespace(
        ui=ui,
        f_handlers=f_handlers if f_handlers is not None else Mock(),
        log=Mock(),
        inform=Mock(),
        app_quit=Mock(),
        defaults=Mock(),
        options={'units': 'MM'},
        preferencesUiManager=Mock(),
        regFK=None,
        ask_run_script_arg=Mock(return_value=answer))
    for name in ('_open_startup_items', '_open_startup_item', '_open_import_item', '_report_open_failure'):
        setattr(app, name, types.MethodType(getattr(appMain.App, name), app))
    return app


def test_plot_drop_queues_native_project_once(qapp, tmp_path, subtests):
    for index, filename in enumerate(['native board.lpp', 'native archive.LPPZ', 'project folder', 'wrapper']):
        with subtests.test(filename):
            case_dir = tmp_path / str(index)
            case_dir.mkdir()
            plot_drop_queues_native_project_once(qapp, case_dir, filename)


def plot_drop_queues_native_project_once(qapp, tmp_path, filename):
    from collections import deque
    from PyQt6 import QtGui
    from appGUI.GUIElements import PlotTabWithDragDrop

    path = tmp_path / filename
    if filename in ('project folder', 'wrapper'):
        from tests.test_librepcb_parser import _board, _outline_rect, _write_project
        root = path / 'project' if filename == 'wrapper' else path
        _write_project(root, [_board('Main', polygons=[_outline_rect(0, 0, 10, 10)])])
    else:
        path.write_bytes(b'')
    unknown = tmp_path / 'unknown.bin'
    unknown.write_bytes(b'')
    gerber = tmp_path / 'top.gbr'
    gerber.write_text('M02*', encoding='utf-8')
    board = tmp_path / 'other.epcb'
    board.write_text('x', encoding='utf-8')
    designs = [tmp_path / ('drawing.' + ext) for ext in ('svg', 'dxf', 'pdf')]
    for design in designs:
        design.write_text('x', encoding='utf-8')
    app = make_app()
    app.qapp = qapp
    app._open_requests = deque()
    app._open_busy = True  # A previous project is still loading.
    app._open_retry_pending = False
    app._start_deferred_version_check = Mock()
    app.worker_task = Mock()
    app.pdf_tool = Mock()
    app.regFK = SimpleNamespace(grb_list=['gbr'], exc_list=[], gcode_list=[], svg_list=['svg'],
                                dxf_list=['dxf'], pdf_list=['pdf'], prj_list=[], conf_list=[])
    for name in ('_drain_open_requests', '_open_request_done', 'on_startup_args'):
        setattr(app, name, types.MethodType(getattr(appMain.App, name), app))
    app.open_files_request = Mock(side_effect=lambda paths: appMain.App.open_files_request(app, paths))
    widget = PlotTabWithDragDrop(app)
    mime = QtCore.QMimeData()
    paths = [path, board, gerber, *designs]
    mime.setUrls([*(QtCore.QUrl.fromLocalFile(str(item)) for item in paths),
                  QtCore.QUrl.fromLocalFile(str(path)),
                  QtCore.QUrl('https://example.org/remote.lpp'), QtCore.QUrl.fromLocalFile(str(unknown))])
    event = QtGui.QDropEvent(QtCore.QPointF(1, 1), QtCore.Qt.DropAction.CopyAction, mime,
                            QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier)
    try:
        widget.dropEvent(event)
        assert event.isAccepted()
        app.open_files_request.assert_called_once_with([item.as_posix() for item in paths])
        app.f_handlers.on_file_import_librepcb.assert_not_called()
        assert list(app._open_requests) == [[item.as_posix() for item in paths]]
        app.worker_task.emit.assert_not_called()
        app._open_request_done()
        app.f_handlers.on_file_import_librepcb.assert_called_once_with(name=path.as_posix())
        assert app.f_handlers.method_calls == [
            call.on_file_import_librepcb(name=path.as_posix()),
            call.on_file_import_easyeda_pro(name=board.as_posix()),
            call.on_file_open_gerber(name=gerber.as_posix())]
        assert app.worker_task.emit.call_args_list == [
            call({'fcn': app.f_handlers.import_svg, 'params': [designs[0].as_posix(), 'geometry', None]}),
            call({'fcn': app.f_handlers.import_dxf, 'params': [designs[1].as_posix(), 'geometry', None]})]
        app.pdf_tool.start_import.assert_called_once_with(designs[2].as_posix())
        app.f_handlers.open_project.assert_not_called()
        assert not app._open_requests and not app._open_busy
        mime.setUrls([QtCore.QUrl('https://example.org/remote.lpp'),
                      QtCore.QUrl.fromLocalFile(str(unknown))])
        unsupported = QtGui.QDropEvent(QtCore.QPointF(1, 1), QtCore.Qt.DropAction.CopyAction, mime,
                                      QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier)
        widget.dropEvent(unsupported)
        assert not unsupported.isAccepted()
        assert app.open_files_request.call_count == 1
        if filename == 'project folder':
            from appGUI.MainGUI import MainGUI
            app.f_handlers.reset_mock()
            mime.setUrls([QtCore.QUrl.fromLocalFile(str(path))])
            window_drop = QtGui.QDropEvent(QtCore.QPointF(1, 1), QtCore.Qt.DropAction.CopyAction, mime,
                                          QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier)
            MainGUI.dropEvent(widget, window_drop)
            assert window_drop.isAccepted()
            app.f_handlers.on_file_import_librepcb.assert_called_once_with(name=path.as_posix())
    finally:
        widget.close()


def run_args(app, args):
    appMain.App.on_startup_args(app, args)

def test_exporter_extensions_open_with_their_format(qapp, tmp_path, monkeypatch):
    from appCommon.RegisterFileKeywords import Extensions
    gerber = ('gcl', 'gdd', 'gdl', 'gm', 'gtp1', 'gts1', 'namesbot', 'namestop', 'pastebot', 'pastetop',
              'posibot', 'positop', 'special1', 'special2', 'spl', 'stopbot', 'stoptop',
              'valuesbot', 'valuestop', 'x3b', 'x3t')
    import json
    saved = {
        'fa_gerber': ', '.join(ext.strip() for ext in AppDefaults.factory_defaults['fa_gerber'].split(',')
                              if ext.strip() not in gerber) + ', customgrb',
        'fa_excellon': 'drd, drill, drl, exc, ncd, tap, xln, xnc, customexc',
        'fa_gcode': AppDefaults.factory_defaults['fa_gcode'],
    }
    preferences = tmp_path / 'old.FlatConfig'
    preferences.write_text(json.dumps(saved), encoding='utf-8')
    loaded = AppDefaults()
    assert loaded.load(str(preferences), Mock())
    assert all(loaded[key] == value for key, value in saved.items())
    monkeypatch.setattr(__name__ + '._list_text',
                        lambda key: SimpleNamespace(get_value=lambda: loaded[key]))
    for suffix in gerber:
        assert suffix in Extensions.grb_list
        path = tmp_path / ('layer.' + suffix.title())
        path.write_text('%FSLAX35Y35*%\n%ADD10C,0.01*%\nM02*')
        app = make_app()
        run_args(app, [str(path)])
        assert app.f_handlers.method_calls == [call.on_file_open_gerber(name=str(path))]
    for suffix, content, handler in (
            ('spl', 'M48\nT1C0.0120\n%\n', 'on_file_open_excellon'),
            ('cnc', 'M48\nINCH\nT85C0.035\n%\n', 'on_file_open_excellon'),
            ('cnc', 'G90\nG01 X1 Y2\nM30\n', 'on_file_open_gcode')):
        path = tmp_path / ('drill.' + suffix.upper())
        path.write_text(content)
        app = make_app()
        run_args(app, [str(path)])
        assert app.f_handlers.method_calls == [getattr(call, handler)(name=str(path))]
    # A custom all-three association keeps the old Excellon/G-code/Gerber precedence.
    for content, handler in [('M48\nT1C0.8\n', 'on_file_open_excellon'),
                             ('G90\nG01 X1\n', 'on_file_open_gcode')]:
        path = tmp_path / 'custom.mix'
        path.write_text(content)
        app = make_app()
        prefs = app.ui.util_pref_form
        for group, field in [(prefs.fa_excellon_group, 'exc_list_text'),
                             (prefs.fa_gcode_group, 'gco_list_text'), (prefs.fa_gerber_group, 'grb_list_text')]:
            setattr(group, field, SimpleNamespace(get_value=lambda: 'mix'))
        run_args(app, [str(path)])
        assert app.f_handlers.method_calls == [getattr(call, handler)(name=str(path))]
    from PyQt6 import QtGui
    from appGUI.GUIElements import PlotTabWithDragDrop
    path = tmp_path / 'BOTTOM.ArT,1'
    path.write_text('%FSLAX35Y35*%\n%ADD10C,0.01*%\nM02*')
    drill_spl = tmp_path / 'legacy-drill.spl'
    drill_cnc = tmp_path / 'legacy-drill.cnc'
    for drill in (drill_spl, drill_cnc):
        drill.write_text('M48\nT1C0.8\n%\n')
    paths = [path, tmp_path / 'layer.Spl', drill_spl, drill_cnc, tmp_path / 'drill.CNC']
    app = make_app()
    app.regFK = SimpleNamespace(grb_list=saved['fa_gerber'].replace(' ', '').split(','),
                                exc_list=saved['fa_excellon'].replace(' ', '').split(','),
                                gcode_list=Extensions.gcode_list, svg_list=[], dxf_list=[], pdf_list=[],
                                prj_list=[], conf_list=[])
    app.open_files_request = Mock(side_effect=lambda paths: run_args(app, paths))
    widget = PlotTabWithDragDrop(app)
    mime = QtCore.QMimeData()
    mime.setUrls([QtCore.QUrl.fromLocalFile(str(item)) for item in paths])
    event = QtGui.QDropEvent(QtCore.QPointF(1, 1), QtCore.Qt.DropAction.CopyAction, mime,
                            QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier)
    try:
        widget.dropEvent(event)
        assert event.isAccepted()
        assert app.f_handlers.method_calls == [
            call.on_file_open_gerber(name=paths[0].as_posix()),
            call.on_file_open_gerber(name=paths[1].as_posix()),
            call.on_file_open_excellon(name=paths[2].as_posix()),
            call.on_file_open_excellon(name=paths[3].as_posix()),
            call.on_file_open_gcode(name=paths[4].as_posix())]
    finally:
        widget.close()
    dialog = Mock(return_value=([], ''))
    monkeypatch.setattr(QtWidgets.QFileDialog, 'getOpenFileNames', dialog)
    handler = SimpleNamespace(log=Mock(), inform=Mock(),
                              app=SimpleNamespace(get_last_folder=lambda: '', last_op_gerber_filter=''))
    appIO.on_file_open_gerber(handler)
    patterns = dialog.call_args.kwargs['filter'].split(';;')[0]
    assert '*.art,1' in patterns and '*.ART,1' in patterns
    # Literal basenames from TARGET's exports, not title-cased versions of the registry.
    basenames = ['pic.StopTop', 'pic.StopBot', 'pic.Special1', 'pic.Special2',
                 'ESP_PumpControl.NamesBot', 'ESP_PumpControl.NamesTop', 'ESP_PumpControl.PasteBot',
                 'ESP_PumpControl.PasteTop', 'ESP_PumpControl.PosiBot', 'ESP_PumpControl.PosiTop',
                 'ESP_PumpControl.ValuesBot', 'ESP_PumpControl.ValuesTop',
                 'IRNASIoTbank1.2.Bot', 'IRNASIoTbank1.2.Top', 'IRNASIoTbank1.2.Outline',
                 'Bluetooth_Sentinel.GTP1', 'ESP_PumpControl.X3B', path.name]
    for basename in basenames:
        (tmp_path / basename).touch()
    name_filters = patterns.split('(', 1)[1][:-1].split()
    visible = QtCore.QDir(str(tmp_path)).entryList(
        name_filters, QtCore.QDir.Filter.Files | QtCore.QDir.Filter.CaseSensitive)
    assert set(basenames) <= set(visible)
    assert 'art,1' not in Extensions.grb_list
    assert 'art,1' not in AppDefaults.factory_defaults['fa_gerber']
    from appGUI.WelcomeDialog import WelcomeDialog, welcome_entries
    app.resource_location = ''
    app.get_last_folder = lambda: str(tmp_path)
    welcome = QtWidgets.QDialog()
    welcome.app = app
    welcome.entries = {item['key']: item for _title, items in welcome_entries(app) for item in items}
    browse_dialog = Mock(return_value=('', ''))
    monkeypatch.setattr(QtWidgets.QFileDialog, 'getOpenFileName', browse_dialog)
    try:
        for key, expected in [('gerber', basenames), ('excellon', ['legacy-drill.spl', 'legacy-drill.cnc'])]:
            welcome.selected_key = lambda: key
            WelcomeDialog.browse(welcome)
            patterns = browse_dialog.call_args.kwargs['filter'].split(';;')[0].split('(', 1)[1][:-1].split()
            visible = QtCore.QDir(str(tmp_path)).entryList(
                patterns, QtCore.QDir.Filter.Files | QtCore.QDir.Filter.CaseSensitive)
            assert set(expected) <= set(visible)
    finally:
        welcome.close()


def test_mixed_board_drop_waits_for_each_real_import_dialog(qapp, tmp_path, monkeypatch):
    from collections import deque
    from PyQt6 import QtGui
    from appGUI.GUIElements import PlotTabWithDragDrop
    from tests.helpers_objects import pcb_import_stub
    from tests.test_librepcb_parser import _board, _outline_rect, _write_project

    root = _write_project(tmp_path / 'folder', [_board('Main', polygons=[_outline_rect(0, 0, 10, 10)])])
    app, io_handler, objects = pcb_import_stub()
    app.ui.util_pref_form = make_app().ui.util_pref_form
    app.qapp = qapp
    app.regFK = SimpleNamespace(grb_list=[], exc_list=[], gcode_list=[], svg_list=[],
                                dxf_list=[], pdf_list=[], prj_list=[], conf_list=[])
    app._open_requests, app._open_busy, app._open_retry_pending = deque(), False, False
    app._start_deferred_version_check = Mock()
    for name in ('open_files_request', '_drain_open_requests', '_open_request_done', 'on_startup_args',
                 '_open_startup_items', '_open_startup_item', '_open_import_item', '_report_open_failure'):
        setattr(app, name, types.MethodType(getattr(appMain.App, name), app))
    pending = []
    monkeypatch.setattr(QtCore.QTimer, 'singleShot', lambda _delay, callback: pending.append(callback))
    widget = PlotTabWithDragDrop(app)
    mime = QtCore.QMimeData()
    paths = [root, root / 'MyProject.lpp']
    mime.setUrls([QtCore.QUrl.fromLocalFile(str(path)) for path in paths])
    event = QtGui.QDropEvent(QtCore.QPointF(1, 1), QtCore.Qt.DropAction.CopyAction, mime,
                            QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier)
    try:
        widget.dropEvent(event)
        assert event.isAccepted()
        assert [job.args[0]['params'] for job in app.worker_task.emit.call_args_list] == [[root.as_posix()]]
        io_handler._pcb_dialog[1].reject()
        assert pending  # The second source has not been rejected as busy or lost.
        # The dialog can queue another timer before the retry. Run one event-loop turn.
        for callback in pending.copy():
            callback()
        assert [job.args[0]['params'] for job in app.worker_task.emit.call_args_list] == [
            [path.as_posix()] for path in paths]
        app.projects.inform_busy.assert_not_called()
        assert not objects
    finally:
        for dialog in app.ui.findChildren(QtWidgets.QDialog):
            dialog.reject()
        widget.close()
        app.ui.close()


def assert_no_command(app):
    app.app_quit.emit.assert_not_called()
    app.defaults.update.assert_not_called()
    app.preferencesUiManager.save_defaults.assert_not_called()


class TestFileType:
    def test_unrelated_sources_do_not_dispatch_to_a_board_importer(self, tmp_path, subtests):
        from unittest.mock import patch

        for source in ['folder', 'unrelated.lp', 'unrelated.zip']:
            with subtests.test(source):
                path = tmp_path / source
                if source == 'folder':
                    path.mkdir()
                    (path / '.librepcb-project').write_text('2', encoding='utf-8')
                else:
                    path.write_text('(not_a_librepcb_board)', encoding='utf-8')
                app = make_app()
                with patch.object(QtWidgets.QMessageBox, 'critical') as error:
                    run_args(app, [str(path)])
                assert not app.f_handlers.method_calls
                if source != 'unrelated.zip':
                    assert 'Not a LibrePCB' in error.call_args.args[2]

    @pytest.mark.parametrize('path', ['C:/boards/top_copper.FlatScript.gbr'])
    def test_gerber(self, path):
        app = make_app()
        run_args(app, [path])
        assert app.f_handlers.method_calls == [call.on_file_open_gerber(name=path)]
        app.ask_run_script_arg.assert_not_called()
        assert_no_command(app)

    def test_board_file_opens_with_the_importer_of_file_import(self, tmp_path, subtests):
        # a dropped or command-line board opens like File -> Import: the extension decides, and for a shared one
        # (.pcb, .brd) the content
        cases = [
            ('pcb-geda', 'board.pcb', b'# release: pcb 4.0\nFileVersion[20170515]\nPCB["x" 1000 1000]\n',
             'on_file_import_geda_pcb'),
            ('pcb-pads', 'board.pcb', b'\x00\xff\x26\x20binary', 'on_file_import_pads'),
            ('brd-eagle', 'board.brd', b'<?xml version="1.0"?><eagle/>', 'on_file_import_eagle_brd'),
            ('brd-allegro', 'board.brd', b'\x00\x13\x04\x00binary', 'on_file_import_allegro_brd'),
            ('plain-extension', 'board.kicad_pcb', b'(kicad_pcb)', 'on_file_import_kicad_pcb'),
            ('extension-of-many', 'board.epcb', b'x', 'on_file_import_easyeda_pro'),
            ('cadstar-uppercase', 'BOARD.CPA', b'(CADSTARPCB', 'on_file_import_cadstar'),
            ('librepcb-project', 'board.lpp', b'', 'on_file_import_librepcb'),
            ('librepcb-zip-uppercase', 'BOARD.LPPZ', b'PK\x03\x04', 'on_file_import_librepcb'),
            ('librepcb-board-content', 'board.lp', b'\xef\xbb\xbf \n; native comment\n (librepcb_board uuid)',
             'on_file_import_librepcb')]
        for case_id, filename, content, handler in cases:
            with subtests.test(case_id):
                case_dir = tmp_path / case_id
                case_dir.mkdir()
                path = case_dir / filename
                path.write_bytes(content)
                app = make_app()
                run_args(app, [str(path)])
                assert app.f_handlers.method_calls == [getattr(call, handler)(name=str(path))]
                app.inform.emit.assert_not_called()


class TestOrderAndErrors:
    @staticmethod
    def _handlers():
        # a project load that ends when the test emits project_load_done
        class Handlers(QtCore.QObject):
            project_load_done = QtCore.pyqtSignal(bool, str, list)

        handlers = Handlers()
        handlers.open_project = Mock()
        handlers.on_file_open_gerber = Mock()
        return handlers

    def test_objects_wait_for_the_project_before_them(self, qapp):
        handlers = self._handlers()
        app = make_app(f_handlers=handlers)
        run_args(app, ['C:/b/one.flatprj', 'C:/b/a.gtl', 'C:/b/two.flatprj', 'C:/b/b.gtl'])
        handlers.open_project.assert_called_once_with(filename='C:/b/one.flatprj', run_from_arg=True)
        handlers.on_file_open_gerber.assert_not_called()

        handlers.project_load_done.emit(True, 'C:/b/one.flatprj', [])
        handlers.on_file_open_gerber.assert_called_once_with(name='C:/b/a.gtl')
        assert handlers.open_project.call_count == 2

        handlers.project_load_done.emit(True, 'C:/b/two.flatprj', [])
        assert handlers.on_file_open_gerber.call_count == 2

class TestScriptArgument:

    @pytest.mark.parametrize('answer', [False, True])
    def test_the_script_reaches_the_tcl_shell_only_after_a_yes(self, tmp_path, answer):
        # The real File -> Run Script handler must execute only after consent.
        from tests.test_tcl_small_commands import new_tcl
        script = tmp_path / 'job.tcl'
        script.write_text('set marker ran\n', encoding='utf-8')
        io = Mock()
        io.app.used_time = 0.0
        io.app.script_pending_work = []
        io.app.shell.tcl = new_tcl()
        io.app.script_processing = lambda text, origin='': appMain.App.script_processing(io.app, text, origin=origin)
        io.app.ui.shell_dock.isHidden.return_value = False
        f_handlers = SimpleNamespace(
            on_file_open_script=Mock(),
            on_file_run_script=lambda name=None, silent=False: appIO.on_file_run_script(io, name=name, silent=silent))

        app = make_app(answer=answer, f_handlers=f_handlers)
        run_args(app, [str(script)])

        assert io.app.shell.tcl.eval('info exists marker') == ('1' if answer else '0')
        if answer:
            assert io.app.shell.tcl.eval('set marker') == 'ran'


@pytest.mark.parametrize('source', ['set marker [info script]; set text {café}',
                                   'set marker ran\nset unfinished {'],
                         ids=['utf8-origin', 'incomplete'])
def test_gui_shellfile_uses_safe_script_execution(tmp_path, monkeypatch, qapp, source):
    from tests.test_headless_runner import _gui_script_app
    from appPlugins.ToolShell import FCShell
    app = _gui_script_app()
    script = tmp_path / 'startup.tcl'
    if source is not None:
        script.write_text(source, encoding='utf-8-sig' if 'café' in source else 'utf-8')
    app.headless = False
    app.splash = None
    app.ui = Mock()
    app.options = {}
    app.defaults = SimpleNamespace(get=lambda key: False, old_defaults_found=False)
    app.refresh_rollback_action = Mock()
    app._drain_open_requests = Mock()
    app.cmd_line_shellvar = ''
    app.cmd_line_shellfile = str(script)
    app.new_launch = app.file_open_filter = None
    app.shell.app = app
    app.shell.exec_command = lambda text, **kwargs: FCShell.exec_command_test(
        app.shell, text, reraise=False, **kwargs)
    app.script_processing = lambda text, **kwargs: appMain.App.script_processing(app, text, **kwargs)
    io = SimpleNamespace(app=app, log=app.log, inform=app.inform, splash=None)
    app.f_handlers = SimpleNamespace(
        on_file_run_script=lambda **kwargs: appIO.on_file_run_script(io, **kwargs))
    monkeypatch.setattr(appMain.App, 'args', [])

    appMain.App._setup_startup(app)

    if source is not None and 'café' in source:
        assert app.shell.tcl.eval('set marker') == str(script)
        assert app.shell.tcl.eval('set text') == 'café'
    else:
        assert app.shell.tcl.eval('info exists marker') == '0'
        assert any('ERROR' in call.args[0] for call in app.inform.emit.call_args_list) or \
            app.shell.append_error.called
    assert app.shell.tcl.eval('info script') == ''


class TestSingleInstance:
    """The files of a second launch reach the open instance, whatever else is sent to its socket."""

    @pytest.fixture
    def name(self, qapp, monkeypatch):
        unique = 'FlatCAM_EVO-test-%d-%d' % (os.getpid(), time.time_ns())
        monkeypatch.setattr(SingleInstance, 'server_name', lambda: unique)
        return unique

    @staticmethod
    def _run_client(fn, received, count):
        """
        The second launch is another process: run its side in a thread, so that the event loop of the server serves it.
        """
        result = []
        thread = threading.Thread(target=lambda: result.append(fn()))
        thread.start()
        loop = QtCore.QEventLoop()
        timer = QtCore.QTimer()
        timer.setInterval(20)
        timer.timeout.connect(lambda: loop.quit() if len(received) >= count and not thread.is_alive() else None)
        QtCore.QTimer.singleShot(3000, loop.quit)
        timer.start()
        loop.exec()
        timer.stop()
        thread.join(3)
        return result[0] if result else None

    def test_files_arrive(self, name):
        server = SingleInstance.InstanceServer()
        received = []
        server.files_received.connect(received.append)
        assert server.start()
        server.set_ready()
        try:
            sent = self._run_client(
                lambda: SingleInstance.send_to_running(['C:/a.gbr', 'C:/b.drl'], 3000), received, 1)
            assert sent is True
            assert received == [['C:/a.gbr', 'C:/b.drl']]
        finally:
            server.close()

    def test_bad_client_does_not_stop_the_server(self, name):
        server = SingleInstance.InstanceServer()
        received = []
        server.files_received.connect(received.append)
        assert server.start()
        server.set_ready()

        def client():
            for junk in (b'\xff\xfe not json\n', b'[1, 2]\n', b'{"files": "a.gbr"}\n', b'{"files": [1]}\n'):
                sock = QtNetwork.QLocalSocket()
                sock.connectToServer(name)
                assert sock.waitForConnected(1000)
                sock.write(junk)
                sock.waitForBytesWritten(1000)
                sock.disconnectFromServer()
            return SingleInstance.send_to_running(['C:/a.gbr'], 3000)

        try:
            assert self._run_client(client, received, 1) is True
            assert received == [['C:/a.gbr']]
        finally:
            server.close()

class TestRunScriptQuestion:
    @pytest.fixture
    def app(self, qapp):
        return SimpleNamespace(ui=None, resource_location=os.path.join(REPO, 'assets', 'resources'))

    def _ask(self, app, monkeypatch, action, path='C:/scripts/job.tcl'):
        seen = {}

        def fake_exec(msgbox):
            seen['default'] = msgbox.buttonRole(msgbox.defaultButton())
            seen['text'] = msgbox.text() + '\n' + msgbox.informativeText()
            seen['informative'] = msgbox.informativeText()
            action(msgbox)
            return 0

        monkeypatch.setattr(appMain.FCMessageBox, 'exec', fake_exec)
        result = appMain.App.ask_run_script_arg(app, path)
        return result, seen

@pytest.mark.parametrize('bypass', ['', 'args', 'preference'])
def test_startup_welcome_only_for_interactive_empty_launch(qapp, monkeypatch, bypass):
    import appGUI.WelcomeDialog as welcome_module
    shown = []
    class Welcome(QtWidgets.QDialog):
        decision = QtCore.pyqtSignal()

        def __init__(self, app, parent):
            super().__init__(parent)
            shown.append(self)
    monkeypatch.setattr(welcome_module, 'WelcomeDialog', Welcome)
    monkeypatch.setattr(appMain.App, 'args', ['file.gbr'] if bypass == 'args' else [])
    app = SimpleNamespace(ui=QtWidgets.QWidget(), headless=bypass == 'headless',
                          cmd_line_shellfile='script.tcl' if bypass == 'shellfile' else '',
                          cmd_line_shellvar='x=1' if bypass == 'shellvar' else '',
                          cmd_line_command='puts test' if bypass == 'command' else '',
                          _open_requests=[['file.gbr']] if bypass == 'queued' else [],
                          _open_busy=bypass == 'busy', _startup_open_received=bypass == 'received',
                          splash=None, _show_startup_workspace=Mock(),
                          options={'global_welcome': bypass != 'preference'}, defaults={'global_welcome': True})
    try:
        appMain.App._show_startup_welcome(app)
        assert bool(shown) == (bypass == '')
        if shown:
            assert shown[0].isVisible()
    finally:
        for dialog in shown:
            dialog.close()
        app.ui.close()


def test_external_open_dismisses_welcome_and_preserves_request_order(qapp):
    from collections import deque
    opened = []
    app = SimpleNamespace(ui=QtWidgets.QWidget(), qapp=qapp, _open_requests=deque(), _open_busy=False,
                          _open_retry_pending=False, _start_deferred_version_check=Mock())
    for name in ('_drain_open_requests', '_open_request_done'):
        setattr(app, name, types.MethodType(getattr(appMain.App, name), app))
    app.on_startup_args = lambda files, on_done: (opened.extend(files), on_done())
    app._welcome_dialog = QtWidgets.QDialog(app.ui)
    app._welcome_dialog.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
    app._welcome_dialog.show()
    try:
        appMain.App.open_files_request(app, ['first.gbr', 'second.drl'])
        assert not app._welcome_dialog.isVisible()
        assert opened == ['first.gbr', 'second.drl']
        assert not app._open_requests
    finally:
        app.ui.close()


def test_invalid_recent_history_does_not_prevent_startup(qapp, tmp_path, subtests):
    class RecentApp(QtCore.QObject):
        pass

    histories = [None, '{broken', '{"bad":"shape"}', '[null, {}, {"kind":"gerber", "filename":42}]']
    for index, history in enumerate(histories):
        with subtests.test(str(history)):
            data_dir = tmp_path / str(index)
            data_dir.mkdir()
            app = RecentApp()
            app.data_path = str(data_dir)
            app.resource_location = 'assets/resources'
            app.f_handlers = Mock()
            app.image_tool = Mock()
            app.inform = Mock()
            app.log = Mock()
            app.ui = SimpleNamespace(recent=QtWidgets.QMenu(), recent_projects=QtWidgets.QMenu())
            if history is not None:
                (data_dir / 'recent.json').write_text(history, encoding='utf-8')
            (data_dir / 'recent_projects.json').write_text(
                '[{"kind":"project", "filename":"board.FlatPrj"}]', encoding='utf-8')
            appMain.App.setup_recent_items(app)
            assert app.recent == []
            assert app.recent_projects == [{'kind': 'project', 'filename': 'board.FlatPrj'}]
            assert app.ui.recent_projects.actions()[0].text() == 'board.FlatPrj'


def test_recent_board_projects_get_a_menu_item_and_reopen_with_their_handler(qapp, tmp_path, subtests):
    import json

    class RecentApp(QtCore.QObject):
        pass

    for case in ('geda_pcb', 'librepcb file', 'librepcb folder'):
        with subtests.test(case):
            data_dir = tmp_path / case
            data_dir.mkdir()
            kind = 'geda_pcb' if case == 'geda_pcb' else 'librepcb'
            handler = 'on_file_import_geda_pcb' if kind == 'geda_pcb' else 'on_file_import_librepcb'
            app = RecentApp()
            app.data_path = str(data_dir)
            app.resource_location = 'assets/resources'
            opened = []
            app.f_handlers = Mock()
            getattr(app.f_handlers, handler).side_effect = lambda filename: opened.append((kind, filename))
            app.image_tool = Mock()
            app.inform = Mock()
            app.log = Mock()
            app.ui = SimpleNamespace(recent=QtWidgets.QMenu(), recent_projects=QtWidgets.QMenu())
            if case == 'geda_pcb':
                entry = data_dir / 'board.pcb'
                entry.write_text('PCB["x" 100.00mil 100.00mil]\n', encoding='utf-8')
            elif case == 'librepcb folder':
                entry = data_dir / 'project folder'
                from tests.test_librepcb_parser import _board, _outline_rect, _write_project
                _write_project(entry, [_board('Main', polygons=[_outline_rect(0, 0, 10, 10)])])
            else:
                entry = data_dir / 'board.lpp'
                entry.write_text('', encoding='utf-8')
            (data_dir / 'recent.json').write_text(
                json.dumps([{'kind': kind, 'filename': str(entry)}]), encoding='utf-8')
            (data_dir / 'recent_projects.json').write_text('[]', encoding='utf-8')
            appMain.App.setup_recent_items(app)
            action = app.ui.recent.actions()[0]
            assert action.text() == entry.name
            action.trigger()
            assert opened == [(kind, str(entry))]


def test_a_file_opened_with_other_slashes_is_one_history_record(tmp_path):
    """The Welcome screen listed 'D:\\gerb\\a.gbr' and 'D:/gerb/a.gbr' as 2 files."""
    from appGUI.WelcomeDialog import recent_files
    native = os.path.join(str(tmp_path), 'gerb', 'a.gbr')
    other = native.replace(os.sep, '/') if os.sep == '\\' else native.replace('/', '//')
    app = SimpleNamespace(recent=[], recent_projects=[], options={'global_recent_limit': 10},
                          defaults={'global_recent_limit': 10}, log=Mock(),
                          app_obj=SimpleNamespace(load_batches=True))
    for name in (native, other, os.path.join(str(tmp_path), 'b.drl'), native):
        appMain.App.register_recent(app, 'excellon' if name.endswith('.drl') else 'gerber', name)
    assert [record['filename'] for record in app.recent] == [native, os.path.join(str(tmp_path), 'b.drl')]
    app.recent.append({'kind': 'gerber', 'filename': other})      # an old history file with the copy
    os.makedirs(os.path.dirname(native), exist_ok=True)
    with open(native, 'w', encoding='utf-8') as stream:
        stream.write('data')
    assert recent_files(app, 'gerber') == [native]


def test_each_welcome_key_keeps_its_own_five_recent_files_and_the_menu_stays_at_the_limit(qapp, tmp_path):
    import json
    from appGUI.WelcomeDialog import recent_files

    class RecentApp(QtCore.QObject):
        pass

    app = RecentApp()
    app.data_path = str(tmp_path)
    app.resource_location = 'assets/resources'
    app.f_handlers, app.image_tool, app.inform, app.log = Mock(), Mock(), Mock(), Mock()
    app.ui = SimpleNamespace(recent=QtWidgets.QMenu(), recent_projects=QtWidgets.QMenu())
    app.options = {'global_recent_limit': 10}
    app.defaults = dict(app.options)
    app.app_obj = SimpleNamespace(load_batches=True)
    app.recent, app.recent_projects = [], []
    rare = [str(tmp_path / ('r%d.brd' % n)) for n in range(7)]
    busy = [str(tmp_path / ('b%d.gbr' % n)) for n in range(20)]
    for name in rare + busy:
        open(name, 'w').close()
    for name in rare:
        appMain.App.register_recent(app, 'eagle_brd', name)
    for name in busy:
        appMain.App.register_recent(app, 'gerber', name)
    for name in rare[:5]:
        appMain.App.register_recent(app, 'kicad_pcb', name)      # 15 records now, the menu limit is 10
    assert len(app.recent) == 15
    assert recent_files(app, 'eagle_brd') == rare[:1:-1]
    assert recent_files(app, 'gerber') == busy[:14:-1]
    appMain.App.register_recent(app, 'eagle_brd', str(tmp_path / 'deleted.brd'))     # a newer file that is gone
    assert recent_files(app, 'eagle_brd') == rare[:1:-1]
    assert len([r for r in app.recent if r['kind'] == 'eagle_brd']) == 6      # 5 files + the gone one
    (tmp_path / 'recent.json').write_text(json.dumps(app.recent), encoding='utf-8')
    (tmp_path / 'recent_projects.json').write_text('[]', encoding='utf-8')
    appMain.App.setup_recent_items(app)
    assert len(app.ui.recent.actions()) == 10 + 2          # newest 10 records, separator, clear action


@pytest.fixture
def welcome_startup(qapp, monkeypatch, tmp_path):
    from collections import deque
    from defaults import AppOptions

    class StartupApp(SimpleNamespace):
        pass

    class Window(QtWidgets.QMainWindow):
        def __init__(self):
            super().__init__()
            self.presentations = []

        def showEvent(self, event):
            self.presentations.append(self.windowState())
            super().showEvent(event)

        def place_on_cursor_screen(self):
            pass

    class Splash(QtWidgets.QWidget):
        # QSplashScreen.show() and finish() each wait 1 s for a window exposure that the offscreen platform lacks
        def finish(self, widget):
            self.close()

        def showMessage(self, *args, **kwargs):
            pass

    defaults = AppDefaults(beta=False)
    defaults.old_defaults_found = False
    options = AppOptions(version='test', baseline=defaults, defaults=defaults)
    options.update({'global_welcome': True, 'global_systray_icon': False, 'global_version_check': False})
    app = StartupApp(qapp=qapp, ui=Window(), headless=False, defaults=defaults, options=options,
                          splash=Splash(), log=Mock(), inform=Mock(), trayIcon=None,
                          refresh_rollback_action=Mock(), new_launch=None, file_open_filter=None,
                          cmd_line_shellvar='', cmd_line_shellfile='', cmd_line_command='',
                          _open_requests=deque(), _open_busy=False, _open_retry_pending=False,
                          _queue_version_check=Mock(), version='1.0', version_date='2026/11/07',
                          resource_location='assets/resources', recent=[], recent_projects=[],
                          f_handlers=Mock(), app_obj=Mock(), image_tool=Mock(), pdf_tool=Mock(),
                          get_last_folder=lambda: '', preferencesUiManager=Mock(),
                          projects=SimpleNamespace(new=lambda: SimpleNamespace(filename=None)))
    for name in ('_show_startup_welcome', '_show_startup_workspace', '_drain_open_requests',
                 '_open_request_done', '_start_deferred_version_check', 'bring_to_front', 'open_files_request'):
        if hasattr(appMain.App, name):
            setattr(app, name, types.MethodType(getattr(appMain.App, name), app))
    app.worker_task = SimpleNamespace(emit=lambda task: task['fcn'](*task['params']))
    app.ui.app = app
    settings = QtCore.QSettings(str(tmp_path / 'startup.ini'), QtCore.QSettings.Format.IniFormat)
    settings.setValue('maximized_gui', False)
    monkeypatch.setattr(appMain, 'QSettings', lambda *args: settings)
    monkeypatch.setattr(appMain.App, 'args', [])
    app.ui.setGeometry(70, 60, 900, 620)
    app.splash.show()
    yield app, settings
    welcome = getattr(app, '_welcome_dialog', None)
    if welcome is not None:
        welcome.close()
    app.ui.close()
    app.splash.close()
    qapp.processEvents()
    app.ui.deleteLater()
    app.splash.deleteLater()


@pytest.mark.parametrize('action,maximized', [('continue', False), ('close', True)])
def test_welcome_is_the_only_startup_window_until_dismissed(welcome_startup, qapp, action, maximized):
    from PyQt6 import QtTest
    app, settings = welcome_startup
    settings.setValue('maximized_gui', maximized)
    geometry = app.ui.geometry()
    appMain.App._setup_startup(app)
    assert not app.ui.isVisible()
    assert not app.ui.presentations  # Even a show-then-hide flash is a regression.
    qapp.processEvents()
    welcome = app._welcome_dialog
    assert welcome.isVisible() and not app.splash.isVisible()
    assert not app.ui.isVisible() and not app.ui.presentations
    from appGUI.MainGUI import MainGUI
    app.bring_to_front()
    MainGUI.on_toggle_gui(app.ui)
    assert not app.ui.isVisible() and not app.ui.presentations
    if action == 'escape':
        QtTest.QTest.keyClick(welcome, QtCore.Qt.Key.Key_Escape)
    else:
        getattr(welcome, 'continue_button' if action == 'continue' else 'close_button').click()
    qapp.processEvents()
    assert app.ui.isVisible() and not welcome.isVisible()
    assert app.ui.isMaximized() == maximized
    if not maximized:
        assert app.ui.geometry() == geometry


def test_cancel_and_missing_recent_keep_workspace_hidden_then_browse_reveals_before_open(
        welcome_startup, qapp, monkeypatch, tmp_path):
    app, settings = welcome_startup
    app.recent = [{'kind': 'gerber', 'filename': str(tmp_path / 'missing.gbr')}]
    appMain.App._setup_startup(app)
    qapp.processEvents()
    welcome = app._welcome_dialog
    welcome.select('gerber')
    welcome.open_recent(welcome.recent_list.item(0))
    monkeypatch.setattr(QtWidgets.QFileDialog, 'getOpenFileName', lambda **kwargs: ('', ''))
    welcome.browse_button.click()
    assert welcome.isVisible() and not app.ui.isVisible() and not app.ui.presentations
    filename = tmp_path / 'board.gbr'
    filename.write_text('board', encoding='utf-8')
    opened = []
    painted = []
    paint = type(app.ui).paintEvent

    def paint_workspace(window, event):
        paint(window, event)
        painted.append(True)

    monkeypatch.setattr(type(app.ui), 'paintEvent', paint_workspace)

    def open_board(path):
        opened.append((path, app.ui.isVisible(), bool(painted)))
    app.f_handlers.open_gerber.side_effect = open_board
    monkeypatch.setattr(QtWidgets.QFileDialog, 'getOpenFileName', lambda **kwargs: (str(filename), ''))
    welcome.browse_button.click()
    app.ui.grab()
    qapp.processEvents()
    assert opened == [(str(filename), True, True)] and not welcome.isVisible()


@pytest.mark.parametrize('before_welcome', [False, True])
def test_late_external_files_reveal_workspace_before_dispatch(welcome_startup, qapp, before_welcome):
    app, settings = welcome_startup
    appMain.App._setup_startup(app)
    if not before_welcome:
        qapp.processEvents()
    opened = []
    def open_files(files, on_done):
        assert app.ui.isVisible()
        opened.extend(files)
        on_done()
    app.on_startup_args = open_files
    appMain.App.on_files_from_other_instance(app, ['first.gbr', 'second.drl'])
    qapp.processEvents()
    assert opened == ['first.gbr', 'second.drl'] and app.ui.isVisible()
    welcome = getattr(app, '_welcome_dialog', None)
    assert welcome is None or not welcome.isVisible()


# ======================================================================
# merged from tests/test_start_dir.py
# ======================================================================
"""
Relative file names are relative to the folder FlatCAM was started from, not to the application folder it chdir()s into,
unless the user moved the process with set_path or the Tcl cd.

Windows paths are also tested on the other platforms with ntpath (the tests named ..._emulated); the tests that need the
real platform are skipped elsewhere.
"""

import ntpath
import os
import subprocess
import sys
import textwrap
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tclCommands.TclCommandOpenGerber import TclCommandOpenGerber
from tclCommands.TclCommandSetPath import TclCommandSetPath
from appCommon import StartDir
from appCommon.StartDir import compute_start_dir, resolve_user_path

HOME = os.path.abspath(os.sep + 'home' + os.sep + 'user')

windows_only = pytest.mark.skipif(sys.platform != 'win32', reason="needs the Windows path rules")


def same_folder(a, b):
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


@pytest.fixture
def in_app_folder(monkeypatch):
    """the state of the running application: the process is in the application folder, the start folder is HOME"""
    monkeypatch.setattr(StartDir, 'START_DIR', HOME)
    monkeypatch.chdir(StartDir.APP_DIR)


@pytest.fixture
def windows_paths(monkeypatch):
    """StartDir with the path rules of Windows, on any platform"""
    monkeypatch.setattr(StartDir, 'os', SimpleNamespace(path=ntpath, getcwd=os.getcwd, environ=os.environ, sep='\\'))


def _command(cls):
    command = cls.__new__(cls)
    command.raise_tcl_error = Mock(side_effect=AssertionError)
    return command


class TestComputeStartDir:
    app_dir = os.path.join(HOME, 'FlatCAM.app', 'Contents', 'Frameworks')

    def test_packaged_application_started_inside_itself_gives_home(self):
        assert compute_start_dir(self.app_dir, self.app_dir, frozen=True, home=HOME) == HOME
        assert compute_start_dir(os.path.join(self.app_dir, 'assets'), self.app_dir, frozen=True, home=HOME) == HOME

class TestWindowsPathsEmulated:
    """the rules of Windows paths, run with ntpath on every platform"""

    def test_a_relative_name_is_joined_to_a_unc_folder(self, windows_paths):
        folder = '\\\\server\\share\\proj'
        assert resolve_user_path('board.gtl', start_dir=folder) == folder + '\\board.gtl'

class TestBaseDir:
    """set_path and the Tcl cd move the process: the relative names follow it"""

    def test_set_path_then_open_gerber(self, in_app_folder, tmp_path):
        # the pattern of many scripts: set_path <folder>, then the names relative to it
        tkinter = pytest.importorskip('tkinter')
        app = SimpleNamespace(shell=SimpleNamespace(tcl=tkinter.Tcl()), options={}, inform_shell=Mock())
        set_path = _command(TclCommandSetPath)
        set_path.app = app
        args, unnamed = set_path.check_args((str(tmp_path),))

        set_path.execute(args, unnamed)

        assert app.options['global_tcl_path'] == str(tmp_path).replace('\\', '/')
        args, _ = _command(TclCommandOpenGerber).check_args(('board.gtl',))
        assert same_folder(args['filename'], tmp_path / 'board.gtl')

@pytest.fixture(scope='module')
def command_line_runs(tmp_path_factory):
    """Three command lines run in new interpreters at the same time: appMain takes seconds to import."""
    from concurrent.futures import ThreadPoolExecutor
    folder = tmp_path_factory.mktemp('start_dir_cmdline')
    (folder / 'job.FlatScript').write_text('# nothing\n')
    (folder / 'board.gtl').write_text('M02*\n')
    code = textwrap.dedent("""
        import sys
        sys.path.insert(0, %r)
        import appMain
        print('SHELLFILE=' + appMain.App.cmd_line_shellfile)
        print('ARGS=' + repr(appMain.App.args))
    """) % REPO

    def run(*options):
        return subprocess.run([sys.executable, '-c', code, *options], cwd=str(folder), capture_output=True,
                              text=True, timeout=300)

    with ThreadPoolExecutor(3) as pool:
        jobs = [pool.submit(run, *options) for options in (('--shellfile=job.FlatScript',),
                                                           ('--shellfile=missing.FlatScript',),
                                                           ('board.gtl', 'quit', 'missing.drl'))]
        return folder, [job.result() for job in jobs]


class TestShellfileOption:
    """appMain parses the command line when the class is defined: run it in a new interpreter."""

    def test_missing_file_ends_the_program_before_anything_starts(self, command_line_runs):
        _, (_, run, _) = command_line_runs
        assert run.returncode == 2
        assert 'missing.FlatScript' in run.stderr
        assert 'SHELLFILE=' not in run.stdout


class TestFileArguments:
    """The files to open that are given as arguments on the command line."""

# ======================================================================
# merged from tests/test_data_path.py
# ======================================================================
"""FLATCAM_DATA_PATH: a folder for the application settings instead of the default one."""
import os
from pathlib import Path
import runpy
import sys
from unittest.mock import MagicMock, Mock, mock_open

import pytest

import appMain


class SetupStub:
    """The attributes and the path helpers of App that App._setup_paths_and_config uses."""
    headless = False
    _launch_server = None
    version = appMain.App.version
    tools_database_path = appMain.App.tools_database_path
    defaults_path = appMain.App.defaults_path
    factory_defaults_path = appMain.App.factory_defaults_path
    recent_files_path = appMain.App.recent_files_path
    recent_projects_path = appMain.App.recent_projects_path
    preprocessors_path = appMain.App.preprocessors_path

    def __init__(self):
        self.log = Mock()
        self.on_startup_args = Mock()
        self.on_files_from_other_instance = Mock()


@pytest.fixture
def setup_paths(tmp_path, monkeypatch):
    """App._setup_paths_and_config with the default settings folders under tmp_path: never the real ones."""
    monkeypatch.setenv('APPDATA', str(tmp_path / 'appdata'))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('USERPROFILE', str(tmp_path / 'home'))
    monkeypatch.delenv('FLATCAM_DATA_PATH', raising=False)
    # the method changes the working folder to the application folder; monkeypatch changes it back
    monkeypatch.chdir(tmp_path)
    # on every platform the method also creates the listener for the files of a second launch
    monkeypatch.setattr(appMain, 'InstanceServer', MagicMock())
    monkeypatch.setattr(appMain, 'QtCore', MagicMock())

    def run():
        app = SetupStub()
        appMain.App._setup_paths_and_config(app)
        return app

    return run


def test_app_makes_the_settings_in_the_folder_of_the_variable(tmp_path, monkeypatch, setup_paths):
    settings = tmp_path / 'settings'
    monkeypatch.setenv('FLATCAM_DATA_PATH', str(settings))

    app = setup_paths()

    assert app.data_path == str(settings)
    for path in (app.defaults_path(), app.factory_defaults_path(), app.tools_database_path(),
                 app.recent_files_path(), app.recent_projects_path()):
        assert os.path.isfile(path)
        assert os.path.dirname(path) == str(settings)
    assert os.path.isdir(os.path.join(str(settings), 'preprocessors'))
    # nothing is written in the default folder
    assert not (tmp_path / 'appdata').exists()
    assert not (tmp_path / 'home').exists()


def test_app_takes_a_relative_folder_from_the_working_folder_at_the_start(tmp_path, monkeypatch, setup_paths):
    monkeypatch.setenv('FLATCAM_DATA_PATH', 'settings')
    start_folder = os.getcwd()

    app = setup_paths()

    assert app.data_path == os.path.join(start_folder, 'settings')
    # the working folder is now the application folder and the settings are still found
    assert os.path.normcase(os.getcwd()) != os.path.normcase(start_folder)
    assert os.path.isfile(app.defaults_path())
    # the absolute path is kept for a restart, which starts from the application folder
    assert os.environ['FLATCAM_DATA_PATH'] == os.path.join(start_folder, 'settings')

    restarted = setup_paths()

    assert restarted.data_path == app.data_path


def test_a_child_process_of_the_tests_does_not_use_the_settings_of_the_user(tmp_path):
    # tests start flatcam.py --headless in a new process: its QSettings wrote the theme 'light' into the registry
    import subprocess
    code = ("from PyQt6.QtCore import QSettings; import os; "
            "print(QSettings('Open Source', 'FlatCAM_EVO').fileName()); print(os.environ['FLATCAM_DATA_PATH'])")
    done = subprocess.run([sys.executable, '-c', code], cwd=str(tmp_path), capture_output=True, text=True,
                          timeout=60)

    assert done.returncode == 0, done.stderr
    settings_file, data_path = done.stdout.splitlines()
    assert not settings_file.upper().startswith('\\HKEY'), settings_file
    assert Path(settings_file).suffix == '.ini'
    folder = Path(os.environ['FLATCAM_TEST_SETTINGS_DIR']).resolve()
    assert folder in Path(settings_file).resolve().parents
    assert data_path == os.environ['FLATCAM_DATA_PATH']


# ======================================================================
# merged from tests/test_translation_locale_dir.py
# ======================================================================
"""
The translations are found without a failed first try: from the source the locale folder is next to appTranslation.py,
frozen with cx_Freeze appTranslation is inside lib/library.zip and the folder is lib/locale.
"""

import os


# ======================================================================
# merged from tests/test_lifecycle_initialization.py
# ======================================================================
# ###########################################################
# FlatCAM EVO - App Lifecycle Integration Tests
# Tests for app initialization order and shutdown sequence
# ###########################################################

import sys
import os
import unittest
from unittest.mock import Mock, patch

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class TestAppShutdownSequence(unittest.TestCase):
    """
    Test that app shutdown sequence works correctly.
    
    Verifies that quit_application() can successfully call
    preferencesUiManager.save_defaults() without AttributeError.
    """
    
    def test_quit_application_before_the_event_loop_still_ends_the_app(self):
        """
        A --shellfile runs in App.__init__(), before app.exec(). QApplication.quit() does nothing while the event
        loop does not run, so `quit_app` hid the window and the process kept running: the quit must also be queued
        for the event loop.
        """
        from appHandlers.appLifecycle import AppLifecycle

        mock_app = Mock()
        # a Mock attribute is truthy: this is the GUI mode, not the headless mode
        mock_app.headless = False
        mock_app.options = {}
        lifecycle = AppLifecycle(app=mock_app)
        lifecycle._confirm_tools_database = Mock(return_value=True)

        # an App built earlier in this process leaves the pool log listener running; its Windows pipe cannot be
        # stopped while sys.platform is patched
        with patch('appHandlers.appLifecycle.sys.platform', 'linux'), \
                patch('appHandlers.appLifecycle.stop_pool_logging'), \
                patch('PyQt6.QtCore.QSettings'), \
                patch('PyQt6.QtWidgets.QApplication.quit') as quit_now, \
                patch('PyQt6.QtCore.QTimer.singleShot') as single_shot:
            self.assertTrue(lifecycle.quit_application(silent=True))

        quit_now.assert_called_once_with()
