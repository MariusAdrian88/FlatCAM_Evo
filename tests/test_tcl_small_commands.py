"""Small Tcl commands: save_sys, check_rules, qrcode, subtract_objects, invert_gerber and the project commands."""
import collections
import os
import sys
import threading
import time
import tkinter
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PyQt6 import QtCore, QtWidgets

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from defaults import AppDefaults, AppOptions
from appPlugins.ToolShell import FCShell
from appWorkerStack import TaskHandle, WorkerStack
from tclCommands.TclCommand import TclCommand, TclCommandSignaled
from tclCommands.TclCommandAddAperture import TclCommandAddAperture
from tclCommands.TclCommandSetPath import TclCommandSetPath
from tclCommands.TclCommandGetActive import TclCommandGetActive
from tclCommands.TclCommandSaveProject import TclCommandSaveProject
from tclCommands.TclCommandSaveSys import TclCommandSaveSys
from tclCommands.TclCommandSetSys import TclCommandSetSys
from tclCommands.TclCommandVersion import TclCommandVersion
from tclCommands.TclCommandQuit import TclCommandQuit


class Signals(QtCore.QObject):
    thread_exception = QtCore.pyqtSignal(object)
    worker_task = QtCore.pyqtSignal(object)

    def app_is_idle(self):
        pass


def new_tcl(attempts=5):
    """tkinter.Tcl(), tried again: under the load of the parallel workers Windows can fail the read of init.tcl
    ("couldn't read file ... init.tcl: No error"); the next try reads it."""
    for attempt in range(attempts):
        try:
            return tkinter.Tcl()
        except tkinter.TclError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.2)


# every stub app stays alive until the end: app and app.shell are a reference cycle, and a garbage collection of an
# old Signals while a new one is in use gives "wrapped C/C++ object of type Signals has been deleted" under xdist
KEEP_ALIVE = []


def start_workers(app, count=1):
    """A real WorkerStack on the stub app (the signaled commands submit their work to it); the test quits it."""
    app.workers = WorkerStack(workers_number=count)
    return app.workers


def make_app():
    app = Signals()
    KEEP_ALIVE.append(app)
    app.log = Mock()
    app.call_source = 'app'
    app.transform_tool = SimpleNamespace(_transform_busy=False)
    app.move_tool = SimpleNamespace(_move_in_progress=False)
    app.preferencesUiManager = SimpleNamespace(resolve_pending_edits=Mock(return_value=True))
    # a long default: a busy machine (parallel test workers) delays the queued work; the timeout tests pass -timeout
    app.options = {'global_background_timeout': 5000, 'global_verbose_error_level': 0}
    shell = SimpleNamespace(app=app, tcl=new_tcl(), TclErrorException=FCShell.TclErrorException,
                            open_processing=Mock())
    shell.raise_tcl_error = lambda text: FCShell.raise_tcl_error(shell, text)
    shell.display_tcl_error = lambda error, info: FCShell.display_tcl_error(shell, error, info)
    app.shell = shell
    return app


class Command(TclCommand):
    aliases = ['test_command']
    required = []
    arg_names = collections.OrderedDict()
    option_types = {'number': float, 'dpp': float, 'all': str}

    def execute(self, args, unnamed_args):
        return args.get('number', 'ordinary text')


class BackgroundCommand(TclCommandSignaled, Command):
    def execute(self, args, unnamed_args):
        return args.get('number', 'ordinary text')


@pytest.mark.parametrize('command_name, keys', [
    ('Cncjob', ('dpp', 'toolchangez', 'dwelltime', 'extracut_length', 'startz', 'spindlespeed')),
])
def test_actual_commands_preserve_supported_bare_options(command_name, keys):
    from importlib import import_module

    cls = getattr(import_module('tclCommands.TclCommand' + command_name), 'TclCommand' + command_name)
    command = cls(make_app())
    help_text = command.get_decorated_help()
    usage = next(line for line in help_text.splitlines() if line.startswith('> '))
    for key, value_type in command.option_types.items():
        if key not in command.help['args']:
            continue
        value = '<%s>' % value_type.__name__
        if key in keys:
            value = '[' + value + ']'
        assert '[-%s %s]' % (key, value) in usage
        assert '[-%s %s:' % (key, value) in help_text
    positional = tuple('object' for key in command.required)
    for key in keys:
        args, extra = command.check_args(positional + ('-' + key,))
        assert args[key] is None
        assert extra == []
        args, _ = command.check_args(positional + ('-' + key, '1'))
        assert args[key] == command.option_types[key]('1')
    for key in command.option_types.keys() - set(keys):
        with pytest.raises(FCShell.TclErrorException, match='Missing option value'):
            command.check_args(positional + ('-' + key,))


def test_real_tcl_catch_preserves_literal_error_message():
    app = make_app()
    command = Command(app)
    app.shell.tcl.createcommand('test_command', command.execute_wrapper)
    assert app.shell.tcl.eval('catch {test_command -number} message') == '1'
    assert 'number' in app.shell.tcl.eval('set message')
    text = 'bad [value] $variable; "quoted" \\path\nnext'
    app.shell.tcl.createcommand('bad', lambda: app.shell.display_tcl_error(text, None))
    assert app.shell.tcl.eval('catch {bad} message') == '1'
    assert app.shell.tcl.eval('set message') == text
    assert app.shell.tcl.eval('test_command') == 'ordinary text'


@pytest.fixture
def qt_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_signaled_command_timeout_keeps_pending_handle(qt_app):
    from appMain import App
    from appHandlers.appIO import appIO
    release = threading.Event()

    class Blocking(BackgroundCommand):
        def execute(self, args, unnamed_args):
            release.wait(10)
            return 'late'

    app = make_app()
    stack = start_workers(app)
    app.ui = SimpleNamespace(shell_dock=Mock(), dock_tabs=Mock())
    app.inform = Mock()
    app.shell.close_processing = Mock()
    app.shell.show_tcl_page = Mock()
    app.shell.append_output = Mock()
    app.shell.append_error = Mock()
    app.shell.tcl.createcommand('background', Blocking(app).execute_wrapper)
    try:
        assert App.script_processing(app, 'background -timeout 50') == 'fail'
        assert app.script_state == 'timed_out_work'
        handle = app.script_pending_work[-1]
        assert isinstance(handle, TaskHandle) and handle.done() is False
        io = SimpleNamespace(app=app, log=app.log, inform=app.inform)
        assert appIO.on_file_new_project(io) == 'fail'
        assert App.install_tools(app, init_tcl=True) == 'fail'
        assert App.script_processing(app, 'set changed 1') == 'fail'
        assert app.shell.tcl.eval('info exists changed') == '0'
        release.set()
        assert handle.wait(5000)
        assert App.script_processing(app, 'set changed 1') == '1'
        assert app.script_state == 'completed'

        # -timeout 0 and global_background_timeout 0 (set_sys) mean no limit: the call waits until the task ends
        class Slow(BackgroundCommand):
            def execute(self, args, unnamed_args):
                time.sleep(0.3)
                return 'slow value'

        app.shell.tcl.createcommand('slow', Slow(app).execute_wrapper)
        pending_before = list(app.script_pending_work)
        assert app.shell.tcl.eval('slow -timeout 0') == 'slow value'
        app.options['global_background_timeout'] = 0
        assert app.shell.tcl.eval('slow') == 'slow value'
        assert app.script_pending_work == pending_before
        for bad in ('-1', '2147483648'):
            assert app.shell.tcl.eval('catch {slow -timeout %s} message' % bad) == '1'
            assert 'Timeout must be between 0 and 2147483647 milliseconds' in app.shell.tcl.eval('set message')

        # a task that fails after its call timed out: the user gets one GUI message, as for a worker failure
        from tclCommands.TclCommandOpenProject import TclCommandOpenProject
        app.options['global_background_timeout'] = 5000
        stack.thread_exception.connect(lambda error: App.on_thread_exception(app, error))
        release.clear()

        class Failing(BackgroundCommand):
            def execute(self, args, unnamed_args):
                release.wait(10)
                raise ValueError('late boom')

        app.shell.tcl.createcommand('failing', Failing(app).execute_wrapper)
        app.inform.reset_mock()
        assert app.shell.tcl.eval('catch {failing -timeout 50} message') == '1'
        late = app.script_pending_work[-1]
        release.set()
        assert late.wait(5000)
        QtCore.QCoreApplication.processEvents()
        told = [c for c in app.inform.emit.call_args_list if 'late boom' in str(c)]
        assert len(told) == 1 and 'The task failed' in str(told[0])
        app.script_pending_work[:] = []

        # open_project -timeout 0 waits for the project longer than the global timeout
        class FakeSignal:
            def __init__(self):
                self.slots = []

            def connect(self, slot, *_):
                self.slots.append(slot)

            def disconnect(self, slot):
                self.slots.remove(slot)

        loaded = FakeSignal()
        app.f_handlers = SimpleNamespace(
            project_load_done=loaded,
            open_project=lambda filename, **kw: threading.Timer(
                0.5, lambda: [s(True, 'a.FlatPrj', []) for s in list(loaded.slots)]).start() or True)
        app.options['global_background_timeout'] = 100
        app.shell.tcl.createcommand('open_project', TclCommandOpenProject(app).execute_wrapper)
        app.shell.tcl.eval('open_project a.FlatPrj -timeout 0')
        assert app.shell.tcl.eval('catch {open_project a.FlatPrj} message') == '1'    # the global 100 ms ends it
    finally:
        release.set()
        stack.quit()


def object_app(obj):
    app = make_app()
    app.collection = Mock()
    app.collection.get_by_name.return_value = obj
    app.collection.get_active.return_value = obj
    app.inform_shell = Mock()
    app.inform = Mock()
    return app


def test_aperture_ids_are_integer_unique_and_start_at_ten():
    obj = SimpleNamespace(kind='gerber', tools={})
    command = TclCommandAddAperture(object_app(obj))
    command.execute({'name': 'g'}, [])
    assert 10 in obj.tools
    command.execute({'name': 'g'}, [])
    assert 11 in obj.tools
    with pytest.raises(FCShell.TclErrorException):
        command.execute({'name': 'g', 'apid': 10}, [])
    with pytest.raises(FCShell.TclErrorException):
        command.execute({'name': 'g', 'type': 'R', 'width': 1, 'height': 0}, [])


def test_signaled_command_error_has_original_traceback_and_no_gui_message(qt_app):
    from unittest.mock import patch

    class FailingCommand(BackgroundCommand):
        def execute(self, args, unnamed_args):
            raise ValueError('boom')

    app = make_app()
    stack = start_workers(app)
    app.inform = Mock()
    reported = []
    stack.thread_exception.connect(reported.append)
    display = app.shell.display_tcl_error = Mock(wraps=app.shell.display_tcl_error)
    app.shell.tcl.createcommand('background', FailingCommand(app).execute_wrapper)
    try:
        with patch('sys.excepthook') as hook:
            assert app.shell.tcl.eval('catch {background -timeout 5000} message') == '1'
            assert 'boom' in app.shell.tcl.eval('set message')
            hook.assert_not_called()
        QtCore.QCoreApplication.processEvents()
    finally:
        stack.quit()
    error, error_info = display.call_args.args
    assert isinstance(error, ValueError)
    frames = []
    tb = error_info[2]
    while tb is not None:
        frames.append(tb.tb_frame.f_code.co_name)
        tb = tb.tb_next
    assert 'execute' in frames
    assert reported == []
    app.inform.emit.assert_not_called()


def test_a_command_leaves_the_connections_of_others_alone(qt_app):
    """
    PyQt 6.12.2 can remove another connection when a signal is disconnected by its connection handle. So the end of a
    command could break a menu entry, or the wait for a background command, which then lasted its whole timeout.
    """
    class Informer(QtCore.QObject):
        inform = QtCore.pyqtSignal(str)

    informer = Informer()
    app = make_app()
    app.inform = informer.inform
    chosen = []
    # 100 menus, as only the connections that come before the one of the command in the table of PyQt are in danger
    menus = [QtWidgets.QMenu() for _ in range(100)]
    entries = [menu.addAction('entry', lambda number=number: chosen.append(number))
               for number, menu in enumerate(menus)]
    app.shell.tcl.createcommand('test_command', Command(app).execute_wrapper)
    for _ in range(10):
        assert app.shell.tcl.eval('test_command') == 'ordinary text'
    for entry in entries:
        entry.trigger()
    assert chosen == list(range(100))


class FakeCollection(QtCore.QObject):
    """A collection that, like the real one, takes the objects of a worker by a queued signal."""
    created = QtCore.pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.objects = []
        self.created.connect(self.objects.append)

    def get_list(self):
        return list(self.objects)


class MakeObjects(TclCommand):
    aliases = ['make_objects']
    required = []
    arg_names = collections.OrderedDict()
    option_types = {}

    def execute(self, args, unnamed_args):
        for name in self.names:
            self.app.collection.created.emit(SimpleNamespace(obj_options={'name': name}))


class MakeObjectsSignaled(TclCommandSignaled, MakeObjects):
    aliases = ['make_objects_async']

    def execute(self, args, unnamed_args):
        return MakeObjects.execute(self, args, unnamed_args)


@pytest.mark.parametrize('names,use_worker', [(['with space', 'plain'], False), (['fail'], True)])
def test_a_command_returns_the_names_of_the_objects_it_created(qt_app, names, use_worker):
    app = make_app()
    app.collection = FakeCollection()
    app.collection.objects.append(SimpleNamespace(obj_options={'name': 'old'}))
    app.inform = Mock()
    command = (MakeObjectsSignaled if use_worker else MakeObjects)(app)
    command.names = names
    stack = start_workers(app) if use_worker else None
    app.shell.tcl.createcommand('make', command.execute_wrapper)
    try:
        # a script chains the result: the names come back as a proper Tcl list
        length = app.shell.tcl.eval('set g [make]; llength $g')
        assert length == (str(len(names)) if names else '1')  # no object: None, as before
        assert [app.shell.tcl.eval('lindex $g %d' % i) for i in range(len(names))] == names
    finally:
        if stack is not None:
            stack.quit()
    warned = [call.args[0] for call in app.inform.emit.call_args_list]
    assert bool(warned) == (names == ['fail'])


def test_a_command_warns_when_the_name_of_its_new_object_was_in_use(qt_app):
    """A script run again in the same session: the collection renames the new object (top_iso_1), and the next commands
    that use the name get the object of the first run. The command says so."""
    from appObjects.ObjectCollection import ObjectCollection
    app = make_app()
    app.inform = Mock()
    app.collection = ObjectCollection(Mock(resource_location='.', options={
        'global_allow_edit_in_project_tab': False,
        'global_proj_item_color_dark': '#FFFFFFFF', 'global_proj_item_dis_color_dark': '#808080FF',
        'global_proj_item_color_light': '#000000FF', 'global_proj_item_dis_color_light': '#808080FF'}))

    class Isolate(MakeObjects):
        def execute(self, args, unnamed_args):
            for name in self.names:
                self.app.collection.append(SimpleNamespace(kind='geometry', obj_options={'name': name, 'plot': True},
                                                           ui_type=Mock(), set_ui=Mock(), build_ui=Mock()))

    command = Isolate(app)
    command.names = ['top_iso']
    assert command.execute_wrapper() == 'top_iso'
    assert app.inform.emit.call_args_list == []

    assert command.execute_wrapper() == 'top_iso_1'
    warned, = [call.args[0] for call in app.inform.emit.call_args_list]
    assert warned.startswith('[WARNING_NOTCL]') and "'top_iso'" in warned and "'top_iso_1'" in warned
    assert app.collection.get_by_name('top_iso').requested_name is None


def make_set_sys_command():
    defaults = AppDefaults(beta=False)
    options = AppOptions(version='test', baseline=defaults, defaults=defaults)
    app = SimpleNamespace(defaults=defaults, options=options, projects=None,
                          settings_changed=False, should_we_save=False)
    return SimpleNamespace(app=app, raise_tcl_error=Mock()), defaults, options


class TestTclSetSys(unittest.TestCase):
    def test_plain_save_sys_keeps_preferences_when_set_sys_changes_the_project(self):
        command, defaults, options = make_set_sys_command()
        original = defaults['tools_cutout_z']
        TclCommandSetSys.execute(command, {'name': 'tools_cutout_z', 'value': -2.5}, [])
        written = {}
        command.app.preferencesUiManager = SimpleNamespace(
            save_defaults=lambda: written.update(tools_cutout_z=defaults['tools_cutout_z']))
        TclCommandSaveSys.execute(command, {}, [])
        self.assertEqual(written, {'tools_cutout_z': original})
        self.assertEqual(options['tools_cutout_z'], -2.5)

# ---- check_rules --------------------------------------------------------------------------------------------------
def make_check_rules(tmp_objects):
    from tclCommands.TclCommandCheckRules import TclCommandCheckRules
    app = object_app(None)
    app.collection.get_by_name.side_effect = tmp_objects.get
    app.app_obj = Mock()
    return TclCommandCheckRules(app), app


def rules_objects():
    from shapely import Point, box
    top = SimpleNamespace(obj_options={'name': 'top.gtl'}, tools={},
                          solid_geometry=[box(0, 0, 1, 1), box(1.1, 0, 2, 1)])
    exc = SimpleNamespace(obj_options={'name': 'drl'}, solid_geometry=[],
                          tools={1: {'tooldia': 0.3, 'drills': [Point(0, 0), Point(1, 0)], 'slots': []}})
    return {'top.gtl': top, 'drl': exc}


def test_check_rules_counts_violations_per_rule():
    command, _app = make_check_rules(rules_objects())
    text = command.execute({'copper_top': 'top.gtl', 'exc_1': 'drl', 'c2c': 0.2, 'dh': 0.5, 'h2h': 0.1}, [])
    lines = text.splitlines()
    assert any('FAILED (1)' in line for line in lines if 'lear' in line and 'Copper' in line)
    assert any('FAILED (2)' in line for line in lines if 'Drill' in line)
    assert any('PASSED' in line for line in lines if 'Hole' in line)
    assert lines[-1].endswith('3')


# ---- qrcode -------------------------------------------------------------------------------------------------------
def make_qrcode(units='MM', obj=None):
    from tclCommands.TclCommandQRCode import TclCommandQRCode
    app = object_app(obj)
    app.app_units = units
    app.app_obj = Mock()
    return TclCommandQRCode(app), app


def qr_gerber():
    from shapely import box
    board = box(-5, -5, 60, 60)
    obj = Mock()
    obj.kind = 'gerber'
    obj.obj_options = {'name': 'board'}
    obj.solid_geometry = [board]
    obj.tools = {0: {'type': 'REG', 'size': 0.0, 'geometry': [{'solid': board, 'follow': board.exterior}]}}
    obj.follow_geometry = []
    obj.bounds.return_value = (-5, -5, 60, 60)
    return obj


def test_qrcode_source_cuts_copper_and_adds_the_code():
    from shapely.ops import unary_union
    obj = qr_gerber()
    command, _app = make_qrcode(obj=obj)
    before = unary_union(obj.solid_geometry).area
    command.execute({'name': 'board', 'data': 'hello', 'x': 10, 'y': 10, 'version': 0, 'polarity': 'neg'}, [])
    assert unary_union(obj.solid_geometry).area < before
    assert len(obj.solid_geometry) > 1
    obj.regenerate_source.assert_called_once()
    command.execute({'data': 'hello', 'output': 'new', 'polarity': 'pos'}, [])
    _name, new = run_init(_app)
    assert len(new.follow_geometry) == len(new.tools[10]['geometry']) > 0  # one point per module
    assert new.export_as_regions is True  # like the plugin: the apertures are 1% larger than the modules


def test_qrcode_refuses_a_fractional_box_size():
    command, app = make_qrcode()
    args = {'data': 'hello', 'output': 'new'}
    for size in (2.5, float('inf'), float('nan')):  # the QR library draws whole box sizes only
        with pytest.raises(FCShell.TclErrorException, match='whole number'):
            command.execute(dict(args, box_size=size), [])
    app.app_obj.new_object.assert_not_called()
    command.execute(dict(args, box_size=3.0), [])
    app.app_obj.new_object.assert_called_once()


@pytest.mark.slow
def test_qrcode_source_insert_is_one_undo_step():
    import sys
    from PyQt6 import QtWidgets
    from shapely import box
    from shapely.ops import unary_union
    import appHandlers.appHistory as appHistory
    from appMain import App
    from tclCommands.TclCommandQRCode import TclCommandQRCode
    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    fc = App(qapp=qapp, headless=True)
    appHistory.RECORD_IN_HEADLESS = True
    try:
        def init(obj, _app):
            board = box(0, 0, 50, 50)
            obj.solid_geometry = [board]
            obj.tools = {0: {'type': 'REG', 'size': 0.0, 'geometry': [{'solid': board, 'follow': board.exterior}]}}
        obj = fc.app_obj.new_object('gerber', 'board', init, plot=False)
        area = unary_union(obj.solid_geometry).area
        steps = len(fc.history.undo_stack)
        command = TclCommandQRCode(fc)
        command.execute({'name': 'board', 'data': 'hello', 'x': 10, 'y': 10, 'polarity': 'neg'}, [])
        assert unary_union(obj.solid_geometry).area < area
        assert len(fc.history.undo_stack) == steps + 1
        fc.history.undo()
        assert unary_union(obj.solid_geometry).area == pytest.approx(area)
    finally:
        appHistory.RECORD_IN_HEADLESS = False


# ---- subtract_objects ---------------------------------------------------------------------------------------------
def make_subtract(objects):
    from tclCommands.TclCommandSubtractObjects import TclCommandSubtractObjects
    app = object_app(None)
    app.collection.get_by_name.side_effect = objects.get
    app.app_obj = Mock()
    app.call_source = 'app'
    app.distance_tool = SimpleNamespace(original_call_source='app')
    return TclCommandSubtractObjects(app), app


def sub_gerber(name, geo):
    return SimpleNamespace(kind='gerber', obj_options={'name': name, 'units': 'MM'},
                           solid_geometry=[geo],
                           tools={10: {'type': 'C', 'size': 1.0, 'geometry': [{'solid': geo, 'follow': geo.exterior}]}})


def sub_excellon(name, x, y):
    from shapely import Point
    return SimpleNamespace(kind='excellon', obj_options={'name': name, 'units': 'MM'},
                           solid_geometry=[],
                           tools={1: {'tooldia': 1.0, 'drills': [Point(x, y)], 'slots': [], 'solid_geometry': []}})


def run_init(app, kind='gerber'):
    args, kwargs = app.app_obj.new_object.call_args
    assert args[0] == kind and kwargs['plot'] is False
    new = Mock()
    new.obj_options = {}
    new.bounds.return_value = (0, 0, 1, 1)
    new.follow_geometry = []
    args[2](new, app)
    return args[1], new


def test_subtract_objects_gerber_minus_gerber_creates_sub_object_with_the_cut_copper():
    from shapely import box
    from shapely.ops import unary_union
    objects = {'cu': sub_gerber('cu', box(0, 0, 10, 10)), 'mask': sub_gerber('mask', box(5, -1, 11, 11))}
    command, app = make_subtract(objects)
    command.execute({'target': 'cu', 'subtractors': 'mask'}, [])
    name, new = run_init(app)
    assert name == 'cu_sub'
    assert unary_union(new.solid_geometry).area == pytest.approx(50)
    new.regenerate_source.assert_called_once()
    assert objects['cu'].solid_geometry[0].area == 100  # the target is untouched


def test_subtract_objects_bad_input_is_a_tcl_error_and_creates_nothing(subtests):
    from shapely import box
    objects = {'cu': sub_gerber('cu', box(0, 0, 10, 10)), 'mask': sub_gerber('mask', box(5, 0, 11, 10)),
               'drl': sub_excellon('drl', 1, 1), 'far': sub_gerber('far', box(50, 50, 51, 51)),
               'nothing': SimpleNamespace(kind='excellon', obj_options={'name': 'nothing'},
                                          solid_geometry=[], tools={})}
    command, app = make_subtract(objects)
    for args in ({'target': 'cu', 'subtractors': 'cu,mask'},
                 {'target': 'cu', 'subtractors': 'nope'},
                 {'target': 'nope', 'subtractors': 'mask'},
                 {'target': 'drl', 'subtractors': 'mask', 'op': 'xor'},
                 {'target': 'cu', 'subtractors': 'mask', 'op': 'merge'},
                 {'target': 'cu', 'subtractors': 'mask', 'target_tools': '99'},
                 {'target': 'cu', 'subtractors': 'nothing'}):
        with pytest.raises(FCShell.TclErrorException):
            command.execute(args, [])
    # an open editor holds (or still loads) an object of the project: nothing is deleted under it
    for editor, option in (('grb_editor', {'keep_target': '0'}), ('exc_editor', {'delete_subtractors': '1'}),
                           ('geo_editor', {'keep_target': '0'}), ('measurement', {'keep_target': '0'})):
        with subtests.test(editor=editor, **option):
            app.call_source = editor
            # the Distance tool, used inside an editor
            app.distance_tool.original_call_source = 'grb_editor'
            with pytest.raises(FCShell.TclErrorException):
                command.execute(dict({'target': 'cu', 'subtractors': 'mask'}, **option), [])
    app.app_obj.new_object.assert_not_called()
    app.collection.delete_by_name.assert_not_called()
    with subtests.test('a canvas mode outside of an editor does not refuse'):
        app.call_source = 'markers_tool'
        command.execute({'target': 'cu', 'subtractors': 'mask', 'keep_target': '0'}, [])
        app.app_obj.new_object.assert_called_once()


# ---- invert_gerber ------------------------------------------------------------------------------------------------
def make_invert(objects):
    from tclCommands.TclCommandInvertGerber import TclCommandInvertGerber
    app = object_app(None)
    app.collection.get_by_name.side_effect = objects.get
    app.app_obj = Mock()
    return TclCommandInvertGerber(app), app


def invert_source(name, copper, bounds):
    return SimpleNamespace(kind='gerber', obj_options={'name': name, 'units': 'MM'},
                           solid_geometry=[copper], bounds=lambda: bounds)


def test_invert_gerber_new_object_is_the_margin_box_minus_the_copper():
    from shapely import box
    from shapely.ops import unary_union
    objects = {'board': invert_source('board', box(2, 2, 8, 8), (0, 0, 10, 10))}
    command, app = make_invert(objects)
    command.execute({'name': 'board', 'margin': 1, 'join': 's'}, [])
    name, new = run_init(app)
    assert name == 'board_inverted'
    assert unary_union(new.solid_geometry).area == pytest.approx(144 - 36)  # 12 x 12 box minus 6 x 6 copper
    assert [path.length for path in new.follow_geometry] == [pytest.approx(48)]  # the outline of the box
    new.regenerate_source.assert_called_once()
    assert objects['board'].solid_geometry[0].area == 36  # the source is untouched


# ---- the project commands (Project tab) ---------------------------------------------------------------------------
class TclError(Exception):
    pass


def make_projects_app():
    first = SimpleNamespace(name='Board_A')
    second = SimpleNamespace(name='Board_B')
    contexts = [first, second]
    projects = SimpleNamespace(
        active=first, names=Mock(return_value=['Board_A', 'Board_B']),
        get_by_name=Mock(side_effect=lambda name: next((c for c in contexts if c.name == name), None)),
        switch=Mock(return_value=True), close=Mock(return_value=True), is_dirty=Mock(return_value=False))

    def raise_tcl_error(text):
        raise TclError(text)

    return SimpleNamespace(log=Mock(), projects=projects, shell=SimpleNamespace(raise_tcl_error=raise_tcl_error),
                           preferencesUiManager=SimpleNamespace(resolve_pending_edits=lambda **kwargs: True))


def test_list_and_select_project():
    from tclCommands.TclCommandListProjects import TclCommandListProjects
    from tclCommands.TclCommandSelectProject import TclCommandSelectProject
    app = make_projects_app()
    assert TclCommandListProjects(app).execute({}, []) == 'Board_A\nBoard_B'
    TclCommandSelectProject(app).execute({'name': 'Board_B'}, [])
    app.projects.switch.assert_called_once_with(app.projects.get_by_name('Board_B'), interactive=False)
    app.projects.switch.reset_mock()
    with pytest.raises(TclError):
        TclCommandSelectProject(app).execute({'name': 'Missing'}, [])
    app.projects.switch.assert_not_called()


def test_close_project_by_default_and_by_name():
    from tclCommands.TclCommandCloseProject import TclCommandCloseProject
    app = make_projects_app()
    TclCommandCloseProject(app).execute({}, [])
    app.projects.close.assert_called_once_with(app.projects.active, force=True, interactive=False)
    app.projects.close.reset_mock()
    TclCommandCloseProject(app).execute({'name': 'Board_B'}, [])
    app.projects.close.assert_called_once_with(app.projects.get_by_name('Board_B'), force=True, interactive=False)


def test_dirty_project_is_closed_only_with_force():
    from tclCommands.TclCommandCloseProject import TclCommandCloseProject
    app = make_projects_app()
    app.projects.is_dirty.return_value = True
    with pytest.raises(TclError):
        TclCommandCloseProject(app).execute({}, [])
    app.projects.close.assert_not_called()
    for value in ('1', 'True', 'true', None):
        app.projects.close.reset_mock()
        TclCommandCloseProject(app).execute({'force': value}, [])
        app.projects.close.assert_called_once_with(app.projects.active, force=True, interactive=False)


class FakeSignal:
    def __init__(self):
        self.slots = []

    def connect(self, slot, connection_type=None):
        self.slots.append(slot)

    def disconnect(self, slot):
        self.slots.remove(slot)

    def emit(self, *args):
        for slot in list(self.slots):
            slot(*args)


def make_open_app(result, delay=0.0):
    import threading
    app = make_projects_app()
    app.options = {}
    app.defaults = {}
    signal = FakeSignal()

    def open_project(filename, **kwargs):
        # the load ends later, on another thread
        threading.Timer(delay, lambda: signal.emit(*result)).start()
        return True

    app.f_handlers = SimpleNamespace(project_load_done=signal, open_project=open_project)
    return app, signal


def test_open_project_failed_and_partial_load_tell_the_user():
    from tclCommands.TclCommandOpenProject import TclCommandOpenProject
    app, _signal = make_open_app((False, 'a.FlatPrj', []), 0.01)
    app.f_handlers.last_load_error = 'File no longer available.'
    with pytest.raises(TclError) as ctx:
        TclCommandOpenProject(app).execute({'filename': 'a.FlatPrj'}, [])
    assert 'File no longer available.' in str(ctx.value)

    app, signal = make_open_app((True, 'a.FlatPrj', ['Bad_1', 'Bad_2']), 0.05)
    out = TclCommandOpenProject(app).execute({'filename': 'a.FlatPrj'}, [])
    assert signal.slots == []
    assert 'Bad_1' in str(out) and 'Bad_2' in str(out)

