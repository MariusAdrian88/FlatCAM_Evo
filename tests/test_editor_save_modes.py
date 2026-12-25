"""Exit Editor: Save (in place) and Save as New for the Geometry, Gerber and Excellon editors, and the exit of the
Code Editor (CNCJob) with its tab. Headless."""

from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import math
import pytest
from PyQt6 import QtCore, QtWidgets
from shapely.geometry import Point, box

from appEditors.appExcEditor import AppExcEditor, match_tool_data, tools_with_data
from appEditors.appGerberEditor import AppGerberEditor, edit_copy_name, get_finite_bounds
from appHandlers.appIO import appIO
from appMain import App
from appObjects.GeometryObject import GeometryObject
from appParsers.ParseGerber import Gerber

from tests.helpers_objects import (  # noqa: F401,E402
    app, _headless_qt, make_gerber, make_same_diameter_excellon, NATIVE_GBR, MIXED_GBR, assert_poly_equiv,
)

BOUNDS_KEYS = ('xmin', 'ymin', 'xmax', 'ymax')


# ---------------------------------------------------------------------------------------------------------------
# the Exit Editor dialog and the flow of each button
# ---------------------------------------------------------------------------------------------------------------

class FakeBox:
    """Stands in for FCMessageBox: records the buttons, 'clicks' the button with the text in FakeBox.click."""
    click = None
    last = None

    def __init__(self, *args, **kwargs):
        self.buttons = {}
        FakeBox.last = self

    def addButton(self, text, role):
        button = SimpleNamespace(text=text, role=role)
        self.buttons[text] = button
        return button

    def clickedButton(self):
        return self.buttons.get(FakeBox.click)

    def __getattr__(self, name):
        return Mock()


def editor_app(kind, empty=False):
    app_stub = MagicMock()
    app_stub.call_source = 'grb_editor'
    app_stub.resource_location = ''
    app_stub.old_state_of_tools_toolbar = False
    app_stub.ui.notebook.count.return_value = 0
    app_stub.history = None
    obj = SimpleNamespace(kind=kind, obj_options={'name': 'obj'}, set_offset_values=Mock(), build_ui=Mock(),
                          plot=Mock(), bounds=Mock(return_value=(0, 0, 1, 1)))
    app_stub.grb_editor.gerber_obj = obj
    app_stub.collection.get_selected.return_value = [obj]
    app_stub._edited_obj_is_empty = Mock(return_value=empty)
    app_stub._history_edit_saved = Mock()
    app_stub._history_edit = object()
    return app_stub, obj


def finish(app_stub, click, force_cancel=None):
    FakeBox.click = click
    with patch('appMain.FCMessageBox', FakeBox):
        return App.on_editing_finished(app_stub, force_cancel=force_cancel)






def test_the_sender_panel_stays_while_a_job_runs():
    from appEditors.removed_object import leave_editor_of_removed_object

    def app_with_job(kind):
        app_stub, obj = editor_app(kind)
        sender = app_stub.grbl_sender_tool
        sender.job_active.return_value = True
        sender.machine_connected.return_value = True
        app_stub.ui.plugin_scroll_area.widget.return_value = sender
        app_stub.ui.plot_tab_area.count.return_value = 0
        app_stub.ui.notebook.count.return_value = 1
        app_stub.ui.notebook.indexOf.return_value = 2
        app_stub.ui.notebook.widget.return_value.objectName.return_value = 'plugin_tab'
        return app_stub, obj

    # the exit of an editor
    app_stub, obj = app_with_job('cncjob')
    app_stub.call_source = 'gcode_editor'
    app_stub.gcode_editor.edited_obj = obj
    finish(app_stub, 'No')
    app_stub.ui.plugin_scroll_area.takeWidget.assert_not_called()
    app_stub.ui.notebook.removeTab.assert_not_called()

    # the edited object was removed
    app_stub, _obj = app_with_job('gerber')
    leave_editor_of_removed_object(app_stub)
    app_stub.ui.notebook.removeTab.assert_not_called()

    # no editor starts over the panel
    app_stub, obj = app_with_job('gerber')
    app_stub.call_source = 'app'
    app_stub.collection.get_active.return_value = obj
    with patch('appMain.object_job_running', return_value=False):
        assert App.on_editing_start(app_stub) == 'fail'
    app_stub.grb_editor.edit_fcgerber.assert_not_called()
    assert any('Sender' in call.args[0] for call in app_stub.inform.emit.call_args_list)


def test_geometry_save_as_new_removes_the_copy_when_the_save_is_rejected():
    app_stub, _obj = editor_app('geometry')
    copy_obj = SimpleNamespace(obj_options={'name': 'obj_edit'})
    app_stub._copy_geometry_for_save_as_new = Mock(return_value=copy_obj)
    app_stub.geo_editor.update_editor_geometry.return_value = 'fail'
    assert finish(app_stub, 'Save as New') == 'fail'
    app_stub.collection.delete_by_name.assert_called_once_with('obj_edit')


# ---------------------------------------------------------------------------------------------------------------
# names, bounds
# ---------------------------------------------------------------------------------------------------------------





# ---------------------------------------------------------------------------------------------------------------
# Geometry: Save as New copy
# ---------------------------------------------------------------------------------------------------------------





# ---------------------------------------------------------------------------------------------------------------
# Gerber
# ---------------------------------------------------------------------------------------------------------------

def gerber_storage(source, drop_first_aperture=False):
    storage = {}
    for ap, tool in source.tools.items():
        storage[ap] = {k: v for k, v in tool.items() if k != 'geometry'}
        storage[ap]['geometry'] = [SimpleNamespace(geo=dict(rec)) for rec in tool['geometry']]
    if drop_first_aperture:
        storage.pop(next(ap for ap in storage if storage[ap]['geometry']))
    return storage


def gerber_stand_in(app, source, storage):
    app.f_handlers = appIO(app)
    app.app_units = 'MM'
    app.custom_signal = MagicMock()
    app.main_thread = QtCore.QThread.currentThread()
    return SimpleNamespace(app=app, gerber_obj=source, gerber_obj_options=source.obj_options, results=[1],
                           loaded_as_regions=False, storage_dict=storage, edited_obj_name=source.obj_options['name'])


def non_bounds_options(obj):
    return {k: v for k, v in obj.obj_options.items() if k not in BOUNDS_KEYS}




def test_gerber_in_place_build_failure_leaves_the_source_unchanged(app):
    source = make_gerber(app, NATIVE_GBR, name='board')
    tools_before = repr(sorted(source.tools))
    solid_before = source.solid_geometry
    storage = gerber_storage(source)
    storage[next(iter(storage))]['geometry'] = [SimpleNamespace(geo=None)]
    stand_in = gerber_stand_in(app, source, storage)

    AppGerberEditor.build_edited_gerber(stand_in, 'board', storage)
    result = app.custom_signal.emit.call_args.args[0]
    assert 'obj' not in result and result['error']

    handlers = []
    app.connect_custom_signal = lambda target, params: handlers.append(target)
    stand_in.deactivate_grb_editor = Mock()
    stand_in.build_edited_gerber = Mock()
    on_complete = Mock()
    AppGerberEditor.update_fcgerber_in_place(stand_in, on_complete=on_complete)
    handlers[0](result)
    stand_in.deactivate_grb_editor.assert_not_called()
    on_complete.assert_not_called()
    assert app.inform.emit.call_args.args[0].startswith('[ERROR_NOTCL]')
    assert repr(sorted(source.tools)) == tools_before and source.solid_geometry is solid_before


@pytest.mark.parametrize('mode', ['save', 'save_as_new'])
def test_gerber_save_modes_keep_the_native_flashes_of_a_clear_object(app, mode):
    source = make_gerber(app, MIXED_GBR, name='board')
    expected = source.solid_geometry
    zones = source.exclusion_zones = {'ncc': [box(1, 1, 2, 2)]}
    tools = AppGerberEditor.build_edit_tools(source.tools, source.solid_geometry, apertures=True)
    storage = {ap: {**{k: v for k, v in tool.items() if k != 'geometry'},
                    'geometry': [SimpleNamespace(geo=dict(rec)) for rec in tool['geometry']]}
               for ap, tool in tools.items()}
    editor = gerber_stand_in(app, source, storage)
    editor.deactivate_grb_editor = Mock()
    app.connect_custom_signal = Mock()
    app.worker_task = Mock()

    if mode == 'save_as_new':
        created = []

        def new_object(kind, name, initialize):
            obj = type(source)(name, app)
            initialize(obj, app)
            created.append(obj)
            return obj

        app.app_obj.new_object.side_effect = new_object
        AppGerberEditor.update_fcgerber(editor)
        job = app.worker_task.emit.call_args.args[0]
        job['fcn'](*job['params'])
        app.connect_custom_signal.call_args.args[0](app.custom_signal.emit.call_args.args[0])
        saved = created[0]
    else:
        editor.build_edited_gerber = lambda name, records: AppGerberEditor.build_edited_gerber(editor, name, records)
        AppGerberEditor.update_fcgerber_in_place(editor)
        job = app.worker_task.emit.call_args.args[0]
        job['fcn'](*job['params'])
        app.connect_custom_signal.call_args.args[0](app.custom_signal.emit.call_args.args[0])
        saved = source

    parsed = Gerber(app, steps_per_circle=64)
    assert parsed.parse_lines(saved.source_file.splitlines()) is None
    flashes = {ap: [rec for rec in tool.get('geometry', ()) if isinstance(rec.get('follow'), Point)]
               for ap, tool in parsed.tools.items() if tool.get('type') in ('C', 'R', 'O')}
    assert flashes.get(11) and flashes.get(12) and flashes.get(17)
    assert 'ADD11R' in saved.source_file and 'ADD12O' in saved.source_file
    assert_poly_equiv(parsed.solid_geometry, expected, rel=1e-3, abs_tol=1e-2)
    assert [z.wkb for z in saved.zones_of('ncc')] == [z.wkb for z in zones['ncc']]






# ---------------------------------------------------------------------------------------------------------------
# Excellon
# ---------------------------------------------------------------------------------------------------------------

def tools(*dias):
    return {i + 1: {'tooldia': dia} for i, dia in enumerate(dias)}


def test_match_tool_data_follows_a_renumbering(subtests):
    assert match_tool_data(tools(0.8, 1.0), tools(1.0, 0.8), {0.8: 0.8, 1.0: 1.0}, 4) == {1: 2, 2: 1}


    with subtests.test(case='different tools with the same display text'):
        old = tools(1.00001, 1.00002)
        new = tools(1.00002, 1.00001)
        assert match_tool_data(old, new, {1.00001: 1.00001, 1.00002: 1.00002}, 4) == {1: 2, 2: 1}

    with subtests.test(case='same tool one float step apart'):
        thin = 0.1 / 25.4
        assert match_tool_data(tools(thin), tools(math.nextafter(thin, math.inf)), {thin: thin}, 4) == {1: 1}


def test_new_excellon_editor_tool_gets_the_cut_method_of_the_options_not_pocket():
    from appObjects.ExcellonObject import ExcellonObject
    options = {'tools_mill_milling_method': 'contour', 'tools_mill_milling_overlap': 10.0}
    old = tools(0.8, 0.9)
    old[1]['data'] = {'tools_drill_drillz': -1.0, 'tools_mill_milling_method': 'helical'}
    old[2]['data'] = {'tools_mill_milling_type': 'drills', 'tools_mill_milling_overlap': 20.0}   # an old record
    defaults = {'tools_drill_drillz': -2.0, 'excellon_plot': True}
    result = tools_with_data(old, tools(0.8, 0.9, 1.0), {0.8: 0.8, 0.9: 0.9}, defaults, 4)
    methods = [ExcellonObject._merge_tool_data(options, result[uid]['data'])['tools_mill_milling_method']
               for uid in (1, 2, 3)]
    assert methods == ['helical', 'pocket', 'contour']
    # the options of an old project had no method: the new tool of the editor still gets the option, not pocket
    assert ExcellonObject._merge_tool_data({'tools_mill_milling_method': 'contour'}, defaults) \
        ['tools_mill_milling_method'] == 'contour'


def test_excellon_in_place_apply_keeps_identity_options_and_tool_data(app):
    source = make_same_diameter_excellon(app, name='holes')
    uid = source.history_uid
    options = non_bounds_options(source)
    app.f_handlers = appIO(app)
    app.custom_signal = MagicMock()
    app.main_thread = QtCore.QThread.currentThread()
    new_tools = {
        1: {'tooldia': 1.0, 'drills': [Point(5, 5)], 'solid_geometry': []},
        2: {'tooldia': 2.5, 'drills': [Point(1, 1)], 'solid_geometry': []},
    }
    built = []

    def submit(build, commit):
        # the build runs detached from the source, the commit changes the source
        edited = build()
        built.append(edited)
        assert len(source.tools) == 2 and source.tools[1]['data']['tag'] == 'first'
        assert edited is not source
        commit(edited)

    stand_in = SimpleNamespace(app=app, edited_obj=source, edited_obj_name='holes', new_tools=new_tools,
                               olddia_newdia={1.0: 1.0}, data_defaults={'default': True}, decimals=4,
                               storage_dict={}, units=source.units.upper(), deactivate=Mock(),
                               history=SimpleNamespace(submit=submit))

    AppExcEditor._queue_excellon_save(stand_in, source, True, None)
    edited = built[0]
    assert source.history_uid == uid and source.obj_options['name'] == 'holes'
    assert non_bounds_options(source) == options
    assert set(source.tools) == {1, 2}
    assert source.tools[1]['data']['tag'] == 'first' and source.tools[1]['data']['cutz'] == -1.7
    assert source.tools[2]['data'] == {'default': True}
    assert [(p.x, p.y) for p in source.tools[1]['drills']] == [(5, 5)]
    assert len(source.solid_geometry) == 2
    assert source.source_file
    assert tuple(source.obj_options[k] for k in BOUNDS_KEYS) == pytest.approx(edited.bounds())


# ---------------------------------------------------------------------------------------------------------------
# the G-code Editor (CNCJob): its closed tab
# ---------------------------------------------------------------------------------------------------------------

def plot_area_with_code_tabs(app_stub, click):
    """
    A real Plot Area with the Plot Area, a Code Review and the G-code Editor tab, connected as in the app: closing a
    tab runs App.on_plot_area_tab_closed(), which exits the G-code Editor with the answer `click`.
    """
    from types import MethodType
    from PyQt6 import QtWidgets
    from appGUI.GUIElements import FCDetachableTab2
    from appHandlers.appUIActions import AppUIActions

    tabs = FCDetachableTab2()
    for name in ('plot_area_tab', 'code_editor_tab', 'gcode_editor_tab'):
        page = QtWidgets.QWidget()
        page.setObjectName(name)
        tabs.addTab(page, name)
    app_stub.ui.plot_tab_area = tabs
    app_stub.ui_actions = AppUIActions(app_stub)
    app_stub.on_editing_finished = lambda *args, **kwargs: finish(app_stub, click)
    # connected as in App: PyQt gives the slot the arguments of the signal that it takes
    tabs.tab_closed_signal.connect(MethodType(App.on_plot_area_tab_closed, app_stub))
    app_stub.call_source = 'gcode_editor'

    # leaving the editor (update_fcgcode() for Yes, _deactivate_editor() for No) sets call_source back to 'app'
    def leave(*args):
        app_stub.call_source = 'app'
    app_stub.gcode_editor.update_fcgcode.side_effect = leave
    app_stub._deactivate_editor.side_effect = leave
    return tabs, [tabs.widget(idx) for idx in range(tabs.count())]


def deleted(widget):
    from PyQt6 import sip
    QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
    return sip.isdeleted(widget)


@pytest.mark.parametrize('use_tab_x, click', [(True, 'No')])
def test_cncjob_editor_exit_deletes_its_closed_tab(use_tab_x, click):
    # the editor makes a new tab (an AppTextEditor with the whole G-code) in each session; the closed tab was only
    # removed (removeTab() keeps the widget), so each session kept one more copy of the G-code in memory
    app_stub, _obj = editor_app('cncjob')
    tabs, (plot_page, review_page, editor_page) = plot_area_with_code_tabs(app_stub, click)
    if use_tab_x:
        tabs.closeTab(2)
    else:
        finish(app_stub, click)
    assert app_stub.call_source == 'app'
    assert [tabs.widget(idx) for idx in range(tabs.count())] == [plot_page, review_page]
    assert deleted(editor_page)
    assert not deleted(plot_page) and not deleted(review_page)


def test_gcode_editor_save_renames_the_job_with_the_typed_name():
    # the G-code Editor shows a Name field, but the typed name was only stored (on Enter) and never used: the CNC
    # job kept its old name
    from types import MethodType
    from PyQt6 import QtWidgets
    from appEditors.appGCodeEditor import AppGCodeEditor
    from appGUI.GUIElements import FCEntry
    from appObjects.ObjectCollection import ObjectCollection

    editor = AppGCodeEditor.__new__(AppGCodeEditor)
    editor.app = MagicMock(resource_location='')
    # the rename of the Project tree, without a history step: the Edit step of the save has the name
    editor.app.collection.rename_object = MethodType(ObjectCollection.rename_object,
                                                     SimpleNamespace(app=editor.app, update_view=Mock(),
                                                                     get_list=lambda: [job],
                                                                     _refuse_job_object=lambda objects: False))
    job = SimpleNamespace(obj_options={'name': 'job'}, source_file='G0 X0')
    editor.gcode_obj = job
    editor.ui = SimpleNamespace(name_entry=FCEntry(), gcode_editor_tab=SimpleNamespace(
        code_editor=QtWidgets.QPlainTextEdit('G0 X1'), buttonSave=Mock()))

    # typed, Enter not pressed
    editor.ui.name_entry.set_value('job_edited')
    editor.update_fcgcode(job)
    assert job.source_file == 'G0 X1'
    assert job.obj_options['name'] == 'job_edited'
    editor.app.object_status_changed.emit.assert_called_once_with(job, 'rename', 'job')

    # an empty field or the same name: the name stays
    for text in ('', 'job_edited'):
        editor.ui.name_entry.set_value(text)
        editor.update_fcgcode(job)
        assert job.obj_options['name'] == 'job_edited'
    editor.app.object_status_changed.emit.assert_called_once()

