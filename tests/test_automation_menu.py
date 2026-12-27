"""The Automation tools that work on the project, without an editor session."""
import collections
import json
import os
import queue
import re
import select
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import shapely
from PyQt6 import QtCore, QtGui, QtWidgets
from PyQt6.QtTest import QTest
from shapely import LineString, Point, Polygon
from vispy.util.event import EmitterGroup, Event

from appAutomation import ObjectShapes
from appCommon import DataPath
from appCommon.DataPath import mcp_session_dir  # the real one; conftest replaces the attribute of the module
from appHandlers.appHistory import apply_matrix_to_object, object_state, states_equal
from appMCP import Cam, Files, Menu, MenuRouter
from appMCP.Gerber import BY_KIND, PROJECT_HANDLERS, SERVICES, Client, explain_parameter
from appMCP.Server import Server
from test_automation import (_pump_until, _streamable_request, _streamable_wait, example,  # noqa: F401
                             real_app)

TELL_USER = ' If this is not enough, tell the user. Do not use the mouse.'


@pytest.fixture(autouse=True)
def _no_plugin_tab_left(request):
    """A project reset deletes an open Plugin tab only in the next event loop turn. A user cannot open a panel in that
    tab before the turn; a test can, so no test starts with the tab of an earlier one."""
    if 'real_app' in request.fixturenames:
        notebook = request.getfixturevalue('real_app').ui.notebook
        for index in range(notebook.count()):
            if notebook.widget(index).objectName() == 'plugin_tab':
                notebook.closeTab(index)
                break
        # also a tab that the last reset of the earlier test removed and did not delete yet
        QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)


class _Canvas:
    """The visible canvas of the user; the headless application has none."""

    size = (640, 480)

    def __init__(self, draws=True, color='#123456', frames=1):
        self.color, self.frames, self.painted = color, frames, 0
        self.events = EmitterGroup(draw=Event)
        self.native = self
        self.draws = draws

    def update(self):
        if self.draws:
            self.painted += 1
            self.events.draw()

    def isVisible(self):
        return True

    def grabFramebuffer(self):
        image = QtGui.QImage(640, 480, QtGui.QImage.Format.Format_ARGB32)
        image.fill(QtGui.QColor(self.color if self.painted >= self.frames else '#000000'))
        return image

    def translate_coords(self, position):
        return position[0] / 10, (480 - position[1]) / 10


def _code(app, error):
    """The code that the client receives for this refusal."""
    sent = []
    Server.fail(SimpleNamespace(finish=sent.append), error)
    return sent[0]['code']


def _open_editor(app, source='grb_editor'):
    app.on_editing_start()
    # the first Gerber load starts the pool processes: it can be longer than the rounds of one _pump_until()
    assert any(_pump_until(lambda: app.call_source == source and _editor_ready(app)) for _ in range(20))


def _editor_ready(app):
    if app.call_source == 'geo_editor':
        return app.geo_editor._history_worker_token is None and not app.geo_editor._history_worker_pending
    editor = app.exc_editor if app.call_source == 'exc_editor' else app.grb_editor
    return editor.history.pending is None


def _close_editor(app):
    if app.call_source == 'grb_editor':
        app.on_editing_finished(gerber_action='discard')
    else:
        app.on_editing_finished(editor_action='discard')
    assert _pump_until(lambda: app.call_source == 'app' and app.grb_editor.history.pending is None)


@pytest.fixture
def client(real_app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(real_app.automation, 'permissions',
                        dict(real_app.automation.permissions, inspect=True, capture=True))
    connection = Client(real_app)

    def call(name, /, **args):
        result = connection.call(name, args)
        if isinstance(result, Future):
            _pump_until(result.done)
            result = result.result()
        elif result is None:
            done = []

            def step():
                done[:] = [connection.progress()]
                return done[0] is not None

            for _ in range(500):
                if step():
                    break
                QTest.qWait(10)
            result = done[0]
        return result

    return call


def _colors(shot):
    image = QtGui.QImage.fromData(shot['png'])
    return {image.pixelColor(x, y).name() for x in range(image.width()) for y in range(image.height())}


def test_capture_without_editor(real_app, client, monkeypatch, subtests):  # noqa: F811
    app = real_app
    plate = Polygon([(0, 0), (20, 0), (20, 20), (0, 20)], [[(5, 5), (15, 5), (15, 15), (5, 15)]])
    app.app_obj.new_gerber_object('top', autoselected=False)
    app.collection.get_by_name('top').solid_geometry = [plate]
    app.app_obj.new_geometry_object('iso')
    app.collection.get_by_name('iso').tools[1]['solid_geometry'] = [LineString([(-1, -1), (21, -1), (21, 21)])]

    def build_job(obj, app_obj):
        obj.gcode_parsed = [dict(geom=LineString([(2, 2), (18, 2)]), kind=['C', 'F'])]

    app.app_obj.new_object('cncjob', 'job', build_job, plot=False, autoselected=False)

    with subtests.test('named objects'):
        shot = client('flatcam_capture', names=['top', 'iso'])
        image = QtGui.QImage.fromData(shot['png'])
        assert app.call_source == 'app' and (image.width(), image.height()) == (512, 512)
        assert set(shot['legend']) == {'top', 'iso'} and set(shot['legend'].values()) <= _colors(shot)
        # the hole of the plate stays empty
        x = int((10 - shot['bounds'][0]) / shot['dx'])
        y = int((shot['bounds'][3] - 10) / shot['dy'])
        assert image.pixelColor(x, y).name() == '#ffffff'
        assert 'unsaved' not in shot
    with subtests.test('all visible objects, and hidden ones only by name'):
        assert set(client('flatcam_capture')['legend']) == {'top', 'iso', 'job'}
        app.collection.get_by_name('iso').obj_options['plot'] = False
        assert set(client('flatcam_capture')['legend']) == {'top', 'job'}
        assert set(client('flatcam_capture', names=['iso'])['legend']) == {'iso'}
        app.collection.get_by_name('iso').obj_options['plot'] = True
    with subtests.test('the image of a menu call'):
        from appMCP.Server import tool_result
        answer = tool_result(client('flatcam_inspect', action='capture', objects=['top']), 'MM')
        assert [block['type'] for block in answer['content']] == ['text', 'image']
        assert 'structuredContent' not in answer
    with subtests.test('bounds in request units'):
        shot = client('flatcam_capture', bounds=[0, 0, 1, 1], units='in', size=100)
        assert shot['units'] == 'MM' and shot['width'] == 100 and shot['bounds'] == pytest.approx((0, 0, 25.4, 25.4))
    with subtests.test('bounds in an inch project'), monkeypatch.context() as inch:
        inch.setattr(app, 'app_units', 'IN')
        shot = client('flatcam_capture', bounds=[0, 0, 25.4, 50.8], units='mm', size=100)
        assert shot['units'] == 'IN' and shot['bounds_units'] == 'IN'
        # the square picture frames the 1 x 2 area
        assert shot['bounds'] == pytest.approx((-0.5, 0, 1.5, 2))
    with subtests.test('a named object without geometry'):
        app.app_obj.new_object('geometry', 'blank', lambda obj, app_obj: None, plot=False, autoselected=False)
        shot = client('flatcam_capture', names=['top', 'blank'])
        assert set(shot['legend']) == {'top'} and shot['empty'] == ['blank']
        assert 'empty' not in client('flatcam_capture', names=['top'])
        app.collection.delete_by_name('blank')
    with subtests.test('not a workflow step'):
        with pytest.raises(ValueError, match='unavailable project operation flatcam_capture'):
            client('workflow_validate', steps=[dict(name='flatcam_capture')])
    with subtests.test('unknown name'):
        with pytest.raises(ValueError, match='existing object names'):
            client('flatcam_capture', names=['nothing'])
    with subtests.test('an invisible window'), monkeypatch.context() as minimized:
        minimized.setattr(app, 'plotcanvas', _Canvas())
        minimized.setattr(app.ui, 'isMinimized', lambda: True)
        answer = client('flatcam_capture', source='canvas')
        assert answer['status'] == 'error' and 'png' not in answer
        assert answer['message'] == 'The FlatCAM window is not visible. Use source "objects".' + TELL_USER + \
            ' Do not use source "canvas" again until the user shows the window.'
    for end in ('permission cleared', 'disconnected', 'interrupted'):
        with subtests.test('a waiting canvas capture', end=end), monkeypatch.context() as waits:
            canvas = _Canvas(draws=False)
            waits.setattr(app, 'plotcanvas', canvas)
            waits.setattr(app.ui, 'isMinimized', lambda: False)
            connection = Client(app)
            before = app.automation.latest_capture
            waiting = connection.call('flatcam_capture', dict(source='canvas'))
            assert not waiting.done()
            if end == 'permission cleared':
                app.automation.permissions['capture'] = False
                canvas.events.draw()
                _pump_until(waiting.done)
                app.automation.permissions['capture'] = True
            elif end == 'disconnected':
                Client(app).close()
                assert not waiting.done()
                connection.close()
            else:
                app.automation.capture.cancel()
                assert waiting.result()['message'] == 'The capture was interrupted. Try again.'
            assert waiting.done() and 'png' not in waiting.result()
            assert app.automation.latest_capture is before
            canvas.draws = True
            assert client('flatcam_capture', source='canvas')['status'] == 'ok'
    with subtests.test('view is only for the canvas'):
        with pytest.raises(ValueError, match='only for source "canvas"'):
            client('flatcam_capture', view='3d')
    tabs, flat, solid = app.ui.plot_tab_area, app.ui.plot_tab, app.area_3d_tab

    def two_views(patch, draws=True):
        # the first paint of a tab that was hidden is still empty
        patch.setattr(app, 'plotcanvas', _Canvas(draws, frames=2))
        patch.setattr(app, 'plotcanvas3d', _Canvas(draws, color='#654321', frames=2))
        patch.setattr(app.ui, 'isMinimized', lambda: False)
        tabs.addTab(solid, 'Plot 3D')
        tabs.setCurrentWidget(flat)

    with subtests.test('the other view, and back'), monkeypatch.context() as views:
        two_views(views)
        released = []
        views.setattr(solid, 'geometry_preview_release', lambda: released.append(True), raising=False)
        shot = client('flatcam_capture', source='canvas', view='3d')
        assert shot['view'] == '3d' and _colors(shot) == {'#654321'} and tabs.currentWidget() is flat
        tabs.setCurrentWidget(solid)
        shot = client('flatcam_capture', source='canvas', view='2d')
        assert shot['view'] == '2d' and _colors(shot) == {'#123456'} and tabs.currentWidget() is solid
        assert not released
        # a closed 2D tab comes back only for the picture
        tabs.removeTab(tabs.indexOf(flat))
        try:
            assert client('flatcam_capture', source='canvas', view='2d')['view'] == '2d'
            assert tabs.currentWidget() is solid and tabs.indexOf(flat) == -1
        finally:
            tabs.insertTab(0, flat, 'Plot Area')
            tabs.removeTab(tabs.indexOf(solid))
    for end in ('time limit', 'disconnected', 'the user changes the tab'):
        with subtests.test('the earlier tab after a wait', end=end), monkeypatch.context() as waits:
            two_views(waits, draws=False)
            other = QtWidgets.QWidget()
            tabs.addTab(other, 'other')
            connection = Client(app)
            waiting = connection.call('flatcam_capture', dict(source='canvas', view='3d'))
            try:
                assert not waiting.done() and tabs.currentWidget() is solid
                if end == 'time limit':
                    app.automation.capture.timeout.timeout.emit()
                elif end == 'disconnected':
                    connection.close()
                else:
                    tabs.setCurrentWidget(other)
                    assert waiting.done() and waiting.result()['message'] == 'The capture was interrupted. Try again.'
                assert waiting.done() and 'png' not in waiting.result()
                assert tabs.currentWidget() is (other if end == 'the user changes the tab' else flat)
            finally:
                app.automation.capture.cancel()
                tabs.removeTab(tabs.indexOf(other))
                tabs.removeTab(tabs.indexOf(solid))
    with subtests.test('a tab added for the picture does not stay'), monkeypatch.context() as left:
        two_views(left, draws=False)
        other = QtWidgets.QWidget()
        tabs.addTab(other, 'other')
        tabs.setCurrentWidget(solid)
        tabs.removeTab(tabs.indexOf(flat))
        connection = Client(app)
        try:
            waiting = connection.call('flatcam_capture', dict(source='canvas', view='2d'))
            tabs.setCurrentWidget(other)
            assert waiting.done() and tabs.currentWidget() is other and tabs.indexOf(flat) == -1
        finally:
            app.automation.capture.cancel()
            connection.close()
            tabs.insertTab(0, flat, 'Plot Area')
            tabs.removeTab(tabs.indexOf(other))
            tabs.removeTab(tabs.indexOf(solid))
    with subtests.test('a machine job keeps the 3D view'), monkeypatch.context() as job:
        two_views(job)
        tabs.setCurrentWidget(solid)

        def keep(_index):
            if tabs.currentWidget() is not solid:
                tabs.setCurrentWidget(solid)

        tabs.currentChanged.connect(keep)
        try:
            answer = client('flatcam_capture', source='canvas', view='2d')
            assert answer['code'] == 'busy' and tabs.currentWidget() is solid
            assert answer['message'] == ('A machine job keeps the 3D view open. Use view "current" or source '
                                         '"objects".' + TELL_USER)
        finally:
            tabs.currentChanged.disconnect(keep)
            tabs.removeTab(tabs.indexOf(solid))
    bars = app.ui.coords_toolbar, app.ui.delta_coords_toolbar
    with subtests.test('the first 3D view, and the toolbars come back'), monkeypatch.context() as first:
        first.setattr(app.ui, 'isMinimized', lambda: False)
        first.setattr(app, 'plotcanvas3d', None)

        def open_3d():
            app.plotcanvas3d = _Canvas(color='#654321')
            tabs.addTab(solid, 'Plot 3D')
            for bar in bars:
                bar.hide()
            tabs.setCurrentWidget(solid)

        first.setattr(app, 'on_3d_area', open_3d)
        tabs.setCurrentWidget(flat)
        for bar in bars:
            bar.show()
        try:
            assert client('flatcam_capture', source='canvas', view='3d')['view'] == '3d'
            assert tabs.currentWidget() is flat and not any(bar.isHidden() for bar in bars)
        finally:
            tabs.removeTab(tabs.indexOf(solid))
    with subtests.test('no 3D view on this computer'), monkeypatch.context() as broken:
        failed = QtWidgets.QWidget()
        broken.setattr(app, 'area_3d_tab', failed)
        broken.setattr(app, 'plotcanvas3d', None)
        # as the application does: the tab is added before the canvas fails
        broken.setattr(app, 'on_3d_area', lambda: tabs.addTab(failed, 'Plot 3D') and 'fail')
        broken.setattr(app.ui, 'isMinimized', lambda: False)
        tabs.setCurrentWidget(flat)
        count = tabs.count()
        answer = client('flatcam_capture', source='canvas', view='3d')
        assert answer['code'] == 'canvas_unavailable' and tabs.currentWidget() is flat
        assert answer['message'] == 'The 3D view is not available on this computer.' + TELL_USER
        assert tabs.count() == count
    with subtests.test('a pressed mouse button'), monkeypatch.context() as pressed:
        two_views(pressed)
        pressed.setattr(QtWidgets.QApplication, 'mouseButtons', lambda: QtCore.Qt.MouseButton.LeftButton)
        answer = client('flatcam_capture', source='canvas', view='3d')
        assert answer['code'] == 'user_editing' and tabs.currentWidget() is flat
        assert answer['message'] == 'The user is working on the canvas now. Try again.' + TELL_USER
        tabs.removeTab(tabs.indexOf(solid))
    with subtests.test('an open Gerber editor'):
        app.collection.set_all_inactive()
        app.collection.set_active('top')
        app.on_editing_start()
        try:
            _pump_until(lambda: app.grb_editor.history.ready())
            assert app.call_source == 'grb_editor'
            shot = client('flatcam_capture')
            assert shot['unsaved'] == 'top' and 'top' in shot['legend'] and shot['png']
            assert 'flatcam_capture' in client('automation_search', query='capture')['tools']
            with monkeypatch.context() as visible:
                visible.setattr(app, 'plotcanvas', _Canvas())
                visible.setattr(app.ui, 'isMinimized', lambda: False)
                shot = client('flatcam_capture', source='canvas')
                assert shot['status'] == 'ok' and _colors(shot) == {'#123456'}
                assert (shot['width'], shot['height']) == (512, 384) and shot['bounds'] == (0, 0, 64, 48)
                current = tabs.currentWidget()
                answer = client('flatcam_capture', source='canvas', view='3d')
                assert answer['code'] == 'user_editing' and tabs.currentWidget() is current
                assert answer['message'] == ('The user edits \'top\' now, so the view cannot change. '
                                             'Use view "current", or source "objects" without view.' + TELL_USER)
                app.plotcanvas.isVisible = lambda: False
                answer = client('flatcam_capture', source='canvas', view='3d')
                assert answer['message'] == ('The user edits \'top\' now, so the view cannot change. '
                                             'Use source "objects" without view.' + TELL_USER)
        finally:
            assert app.on_editing_finished(gerber_action='discard') != 'fail'
            _pump_until(lambda: app.call_source == 'app')
    with subtests.test('without the permission'):
        app.automation.permissions['capture'] = False
        with pytest.raises(PermissionError):
            client('flatcam_capture')


def test_search_finds_common_words(real_app, client, subtests):  # noqa: F811
    permissions = real_app.automation.permissions
    permissions.update(dict.fromkeys(permissions, True))
    for query, tool in [
            ('draw track', 'gerber_add_track'), ('add pad', 'gerber_add_pad'), ('screenshot', 'flatcam_capture'),
            ('open gerber', 'file_import'), ('drill holes', 'flatcam_generate_gcode'),
            ('clear copper', 'flatcam_copper_clear'), ('save project', 'project_save'),
            ('mill board outline', 'flatcam_cutout')]:
        with subtests.test(query):
            found = client('automation_search', query=query)
            assert tool in found['tools'][:3], found['tools']
            assert tool in found['signatures'] and len(found['signatures']) <= 10 and 'blocked' not in found
    with subtests.test('blocked'):
        permissions['capture'] = False
        found = client('automation_search', query='screenshot')
        assert found['blocked']['flatcam_capture'] == 'Capture' and 'flatcam_capture' not in found['tools']
    with subtests.test('no match'):
        found = client('automation_search', query='zzz')
        assert found['tools'] == [] and found['hint'] and set(found) == {'tools', 'hint'}


@pytest.mark.parametrize('change, text', [
    (dict(units=None), 'units: missing. Use mm or in.'),
    (dict(settings=dict(dia='x')), 'settings.dia: expected a list of numbers.'),
    (dict(settings=dict(dia=[0.2], tool=1)), 'settings.tool: unknown.'),
    (dict(settings=dict(dia=[0.2], passes=0)), 'settings.passes: minimum is 1.'),
])
def test_argument_errors_name_the_field(change, text, real_app, client, subtests):  # noqa: F811
    args = dict(names=['top'], outnames=['iso'], units='mm', settings=dict(dia=[0.2]))
    args.update(change)
    args = {k: v for k, v in args.items() if v is not None}
    schema = Cam.TOOLS['flatcam_isolate']['inputSchema']
    assert explain_parameter(args, schema).startswith(text)
    if 'units' in args:
        return

    app = real_app
    app.collection.delete_all()
    permissions = app.automation.permissions
    permissions.update(create=True, modify=True, remove_shape=True)
    app.app_obj.new_gerber_object('top', autoselected=False)

    def refused(code, tool, /, **arguments):
        with pytest.raises((ValueError, PermissionError)) as caught:
            client(tool, **arguments)
        assert _code(app, caught.value) == code
        return str(caught.value)

    with subtests.test('the call and the workflow give the same text'):
        assert refused('invalid_arguments', 'flatcam_isolate', **args).startswith(text)
        steps = [dict(name='flatcam_list_objects'), dict(name='flatcam_isolate', arguments=args)]
        assert refused('invalid_arguments', 'workflow_validate', steps=steps).startswith('Step 1: ' + text)
    with subtests.test('a tool that needs an editor session'):
        assert refused('invalid_request', 'automation_describe', name='gerber_add_pad') == (
            'gerber_add_pad is only available in a Gerber editor session. '
            'Start it with automation_begin on a Gerber object.')
        assert "'flatcam_isolate'" in refused('invalid_arguments', 'automation_describe', name='flatcam_isolat')
    with subtests.test('the operation and the field of an object edit'):
        message = refused('invalid_arguments', 'flatcam_edit_objects', names=['top'], units='mm',
                          operations=[dict(op='delete_shape', params={})])
        assert message.startswith('operations[0] (delete_shape) for top: params.id: missing.')
    with subtests.test('a name that does not exist'):
        assert "'nothing'" in refused('invalid_request', 'flatcam_get_objects', names=['nothing'])
    with subtests.test('a permission that is not given'):
        permissions['create'] = False
        assert refused('permission_denied', 'flatcam_isolate', names=['top'], outnames=['iso'], units='mm',
                       settings=dict(dia=[0.2])) == (
            'Blocked. Ask the user to tick "Creation" in Automation > External permissions.')
    with subtests.test('a shape ID that does not exist'):
        client('flatcam_select_object', name='top')
        _open_editor(app)
        session = client('automation_begin', target='top')['session']
        scope = dict(session=session, target='top', units='mm', expected_revision=0)
        result = client('gerber_get_shapes', params=dict(ids=['no_such_shape']), **scope)
        assert "'no_such_shape'" in str(result)
        client('automation_rollback', **scope)
        _close_editor(app)


@pytest.mark.parametrize('edited, source, word', [
    ('top', 'grb_editor', 'gerber'), ('path', 'geo_editor', 'geometry'), ('holes', 'exc_editor', 'excellon')])
def test_reads_work_while_the_user_edits(edited, source, word, real_app, client, monkeypatch, subtests):  # noqa: F811
    app = real_app
    app.collection.delete_all()
    app.automation.permissions.update(
        create=True, modify=True, save_file=True, read_file=True, delete_object=True, manage_project=True,
        settings=True)
    app.app_obj.new_gerber_object('top', autoselected=False)
    top = app.collection.get_by_name('top')
    top.solid_geometry = [Polygon([(0, 0), (20, 0), (20, 20), (0, 20)])]

    def build_drills(obj, app_obj):
        obj.tools = {1: dict(tooldia=1.0, drills=[Point(5, 5)], slots=[], data={}, solid_geometry=[])}

    def build_job(obj, app_obj):
        obj.source_file = 'G21\nG90\nG0 X1 Y1 Z2\nG1 Z-0.1 F100\nG1 X2\nG0 Z2\nM2\n'
        obj.edited_source_file = obj.source_file

    app.app_obj.new_object('excellon', 'holes', build_drills, plot=False, autoselected=False)
    app.app_obj.new_object('cncjob', 'job', build_job, plot=False, autoselected=False)
    app.app_obj.new_geometry_object('path')
    app.collection.get_by_name('path').tools[1]['solid_geometry'] = [LineString([(0, 0), (5, 5)])]
    app.collection.get_by_name('path').obj_options.update(xmin=0, ymin=0, xmax=5, ymax=5)
    client('flatcam_select_object', name=edited)
    _open_editor(app, source)

    def state():
        return (sorted((o.obj_options['name'], o.kind, repr(sorted(o.obj_options.items()))) for o in
                       app.collection.get_list()),
                [o.obj_options['name'] for o in app.collection.get_selected()], app.call_source)

    before = state()
    reads = [
        ('flatcam_list_objects', {}),
        ('flatcam_object_get_properties', dict(names=['top'])),
        ('flatcam_measure_distance', dict(start=[0, 0], end=[3, 4], units='mm')),
        ('flatcam_inspect_holes', dict(names=['holes'])),
        ('flatcam_check_gcode', dict(names=['job'])),
        ('flatcam_capture', dict(names=['top'])),
    ]
    for name, arguments in reads:
        with subtests.test(name):
            result = client(name, **arguments)
            assert (result['status'], result['unsaved']) == ('ok', edited)
            assert name in client('automation_search', query=name)['tools']
    assert state() == before

    changes = [
        ('flatcam_select_object', dict(name='job')),
        ('flatcam_rename_objects', dict(names=['holes'], new_names=['other'])),
        ('flatcam_transform_objects', dict(names=['holes'], operation='move', dx=1, dy=1, units='mm')),
        ('flatcam_delete_objects', dict(names=['holes'])),
        ('flatcam_object_get_details', dict(names=['holes'])),
        ('flatcam_isolate', dict(names=['top'], outnames=['iso'], units='mm', settings=dict(dia=[0.2]))),
        ('flatcam_invert_gerber', dict(names=['top'], outname='inverted', units='mm', margin=1)),
        ('flatcam_document_create', dict(name='note')),
        ('flatcam_generate_gcode', dict(names=['holes'])),
        ('file_import', dict(path='C:/nothing.gbr')),
        ('project_new', {}),
        ('flatcam_override_preference', dict(key='tools_iso_passes', value=2)),
        ('flatcam_add_object_exclusion_zone', dict(names=['top'], plugin='isolation', units='mm',
                                                  polygon=[[0, 0], [1, 0], [1, 1]])),
        ('flatcam_grid_snap', dict(enabled=True)),
        ('workflow_execute', dict(steps=[dict(name='flatcam_list_objects')])),
    ]
    message = "The user edits '%s' now. Ask the user to save or close it." % edited
    for name, arguments in changes:
        with subtests.test('refused: ' + name):
            with pytest.raises(ValueError) as caught:
                client(name, **arguments)
            assert (str(caught.value), _code(app, caught.value)) == (message, 'user_editing')
    assert state() == before
    with subtests.test('an editor tool without a session'):
        app.automation.permissions.update(remove_shape=True)
        add_name = dict(gerber='gerber_add_pad', geometry='geometry_add_path', excellon='excellon_add_drill')[word]
        for name in (add_name, 'automation_commit'):
            with pytest.raises(ValueError) as caught:
                arguments = dict(params={}) if name == add_name else {}
                client(name, session='none', target=edited, units='mm', expected_revision=0, **arguments)
            assert (str(caught.value), _code(app, caught.value)) == (
                "No editor session. Call automation_begin with the target '%s'." % edited, 'no_session')
    with subtests.test('a running save blocks the reads, not the state'):
        with monkeypatch.context() as saving:
            saving.setattr(app, 'save_in_progress', True)
            with pytest.raises(ValueError, match='save or load'):
                client('flatcam_object_get_properties', names=['top'])
            assert client('app_get_state')['busy'] is True
            assert client('workflow_status')['status'] == 'ok'
    stopped = []
    sender = SimpleNamespace(action_allowed=lambda rule: None, on_stream_stop=lambda: stopped.append('stop'),
                             _on_hold_button=lambda: stopped.append('hold'))
    monkeypatch.setattr(app, 'grbl_sender_tool', sender)
    app.automation.permissions.update(machine=True)

    def machine(when):
        with subtests.test('stop and hold', when=when):
            del stopped[:]
            for action in ('stop', 'hold'):
                name = 'flatcam_machine_' + action
                assert client(name)['status'] == 'ok'
                assert name in client('automation_search', query=name)['tools']
            assert stopped == ['stop', 'hold']

    machine('the user edits')
    with monkeypatch.context() as saving:
        saving.setattr(app, 'save_in_progress', True)
        machine('a save runs')
    _close_editor(app)
    with subtests.test('a workflow can be cancelled during a save'), monkeypatch.context() as saving:
        saving.setattr(app, 'save_in_progress', True)
        with pytest.raises(ValueError, match='No paused workflow'):
            client('workflow_cancel')
    with monkeypatch.context() as loading:
        loading.setattr(app.f_handlers, '_load', object())
        machine('a load runs')

    def begin():
        opened = client('automation_begin', target=edited)
        return dict(session=opened['session'], target=edited, units='mm', expected_revision=0)

    def add(scope):
        if word == 'gerber':
            params = dict(shape='C', position=[30, 30], diameter=1)
            return client('gerber_add_pad', params=params, **scope)
        if word == 'geometry':
            return client('geometry_add_path', params=dict(points=[[30, 30], [31, 31]]), **scope)
        return client('excellon_add_drill', params=dict(position=[30, 30], diameter=1), **scope)

    def size():
        """The number of elements that the saved object holds."""
        def count(item):
            return sum(map(count, item)) if isinstance(item, list) else 1

        key = dict(gerber='geometry', geometry='solid_geometry', excellon='drills')[word]
        return sum(count(t[key]) for t in app.collection.get_by_name(edited).tools.values())

    finish = word + '_finish_edit'
    for again in (False, True):
        with subtests.test('the client finishes its own editor after its commit', new_session=again):
            client('flatcam_select_object', name=edited)
            old = size()
            scope = begin()
            machine('a session runs')
            scope['expected_revision'] = add(scope)['revision']
            client('automation_commit', **scope)
            with pytest.raises(ValueError, match=finish):
                client('flatcam_delete_objects', names=['job'])
            with pytest.raises(ValueError, match='No editor session'):
                add(scope)
            if again:
                # an exit that the editor refuses leaves the editor the client's own
                with monkeypatch.context() as refused:
                    refused.setattr(app, 'on_editing_finished', lambda **kwargs: 'fail')
                    with pytest.raises(ValueError, match='could not exit'):
                        client(finish, **begin())
                scope = begin()
            assert client(finish, **scope)['editor_open'] is False
            assert app.call_source == 'app' and size() == old + 1
    with subtests.test('a cancelled second session keeps the committed changes'):
        client('flatcam_select_object', name=edited)
        old = size()
        scope = begin()
        scope['expected_revision'] = add(scope)['revision']
        client('automation_commit', **scope)
        client(word + '_cancel_edit', **begin())
        client(finish, **begin())
        assert app.call_source == 'app' and size() == old + 1
    with subtests.test('the editor of the user never closes through the client'):
        client('flatcam_select_object', name=edited)
        _open_editor(app, source)
        scope = begin()
        client('automation_commit', **scope)
        only = "The editor of '%s' is open. Only the user can save or close it. Ask the user." % edited
        for name, arguments in ((finish, scope), ('flatcam_delete_objects', dict(names=['job']))):
            with pytest.raises(ValueError) as caught:
                client(name, **arguments)
            assert str(caught.value) == only
        assert client(finish, **begin())['editor_open'] is True
        with monkeypatch.context() as clicking:
            clicking.setattr(app, 'call_source', 'measurement')
            assert client('flatcam_list_objects')['unsaved'] == edited
        # a job of the user ends with a new object: the panel of the editor stays
        panel = app.ui.properties_scroll_area.widget()
        app.app_obj.new_geometry_object('users result')
        assert app.ui.properties_scroll_area.widget() is panel
        app.collection.set_all_inactive()
        app.collection.set_active(edited)
        assert app.ui.properties_scroll_area.widget() is panel
        _close_editor(app)
        app.collection.set_all_inactive()
        app.collection.set_active('users result')
        assert app.ui.properties_scroll_area.widget() is app.collection.get_by_name('users result').ui
    with subtests.test('a tool waits for a click on the canvas'):
        monkeypatch.setattr(app, 'call_source', 'measurement')
        wait = 'A FlatCAM tool waits for a click on the canvas. Ask the user to finish or close it.'
        assert 'unsaved' not in client('flatcam_list_objects')
        for name, arguments in (('flatcam_delete_objects', dict(names=['job'])),
                                ('automation_begin', dict(target=edited)),
                                ('automation_commit', dict(session='none', target=edited, units='mm',
                                                           expected_revision=0))):
            with pytest.raises(ValueError) as caught:
                client(name, **arguments)
            assert (str(caught.value), _code(app, caught.value)) == (wait, 'user_editing')
        monkeypatch.undo()


def _finish(connection, name, args):
    """Call the tool and pump the events until its result."""
    result = connection.call(name, args)
    for _ in range(1500):
        if result is not None:
            return result
        QTest.qWait(10)
        result = connection.progress()
    pytest.fail('The call did not end.')


def _edit(connection, names, *operations, **more):
    return _finish(connection, 'flatcam_edit_objects',
                   dict(more, names=names, units='mm', operations=[dict(op=op, params=p) for op, p in operations]))


def _rows(connection, name):
    result = _edit(connection, [name], ('get_shapes', {}))
    assert result['status'] == 'ok', result
    return result['objects'][name]['found'][0]['shapes']


def _records(obj):
    return sum(len(tool['geometry']) for tool in obj.tools.values())


def _gerber(app, name, lines):
    def build(obj, app_obj):
        obj.parse_lines(lines.split())
        obj.source_file = lines

    app.app_obj.new_object('gerber', name, build, plot=False, autoselected=False)
    return app.collection.get_by_name(name)


_LAYER = """%FSLAX34Y34*% %MOMM*% %ADD10C,1.000*% %ADD11R,2.000X2.000*% %LPD*% D10* X0Y0D02* X100000Y0D01*
D11* X200000Y0D03* %LPC*% D10* X200000Y0D03* M02*"""

_MACRO = """%FSLAX34Y34*% %MOMM*%
%AMRRECT*0 rounded rectangle*$3=$1/2*21,1,$1,$2,0,0,0*1,1,$2,$3,0*1,1,$2,0-$3,0*%
%ADD10C,1.000*% %ADD12RRECT,2.000X1.000*% %LPD*% D10* X0Y0D02* X100000Y0D01* D12* X200000Y0D03* M02*"""


@pytest.fixture
def shape_app(real_app, monkeypatch):  # noqa: F811
    app = real_app
    monkeypatch.setattr('appHandlers.appHistory.RECORD_IN_HEADLESS', True)
    app.collection.delete_all()
    app.history.clear()
    monkeypatch.setattr(app.automation, 'permissions',
                        {key: True for key in app.automation.permissions})
    yield app
    # a failed test must not leave its editor open for the next one
    if app.call_source != 'app':
        assert any(_pump_until(lambda: _editor_ready(app)) for _ in range(20))
        _close_editor(app)


def test_shapes_change_without_editor(shape_app, monkeypatch, subtests):
    app = shape_app
    app.options['gerber_editor_load'] = 2
    connection = Client(app)

    def build_drills(obj, app_obj):
        obj.tools = {1: dict(tooldia=1.0, drills=[Point(1, 1)], slots=[], data={}, solid_geometry=[])}
        obj.create_geometry()

    _gerber(app, 'layer', _LAYER)
    app.app_obj.new_object('excellon', 'holes', build_drills, plot=False, autoselected=False)
    app.app_obj.new_geometry_object('path')
    app.collection.get_by_name('path').tools[1]['solid_geometry'] = [LineString([(0, 0), (5, 5)])]
    app.collection.get_by_name('path').obj_options.update(xmin=0, ymin=0, xmax=5, ymax=5)

    def content(obj):
        """The state of the object, the source text without its date and in any order of its lines."""
        state = object_state(obj)
        text = state.pop('source_file', '') or ''
        if obj.kind == 'geometry':
            # a DXF text holds times and random ids
            text = ''
        state.pop('obj_options')
        if obj.kind == 'gerber':
            # the file order number that a new record gets can differ
            for tool in state['tools'].values():
                for record in tool['geometry']:
                    record.pop('seq', None)
        return state, sorted(line for line in text.splitlines() if 'date' not in line.lower())

    def through_editor(name, prefix, operation, params):
        opened = _finish(connection, 'automation_begin', dict(target=name))
        # the Geometry editor sets its tool diameter entry after the load
        QTest.qWait(100)
        scope = dict(session=opened['session'], target=name, units='mm', expected_revision=0)
        scope['expected_revision'] = _finish(connection, prefix + '_' + operation,
                                             dict(scope, params=params))['revision']
        assert _finish(connection, prefix + '_finish_edit', scope)['editor_open'] is False
        assert _pump_until(lambda: app.call_source == 'app' and app.grb_editor.history.pending is None)

    cases = [
        ('layer', 'gerber', ('add_track', dict(points=[[0, 5], [10, 5]], width=0.5)), ('delete_shape', {})),
        ('holes', 'excellon', ('add_drill', dict(position=[3, 3], diameter=1.0)),
         ('resize_tool', dict(diameter=1.0, new_diameter=2.0))),
        ('path', 'geometry', ('add_circle', dict(center=[10, 10], radius=2)), ('move_shape', dict(offset=[1, 1]))),
    ]
    for name, kind, add, change in cases:
        with subtests.test(kind):
            obj = app.collection.get_by_name(name)
            before = object_state(obj)
            aperture_codes = set(obj.tools) if kind == 'gerber' else None
            steps = len(app.history.undo_stack)
            result = _edit(connection, [name], add)
            assert result['status'] == 'ok', result
            detail = result['objects'][name]
            assert detail['changed'] and detail['total'] >= 1 and 'warning' not in detail
            assert app.call_source == 'app' and len(app.history.undo_stack) == steps + 1
            after = object_state(obj)
            ai = content(obj)
            assert connection.call('flatcam_transform_undo', {})['status'] == 'ok'
            assert states_equal(object_state(obj), before)
            assert connection.call('flatcam_transform_redo', {})['status'] == 'ok'
            assert states_equal(object_state(obj), after)
            # the change that follows names the new shape by the ref of the result
            if kind != 'excellon':
                second = (change[0], dict(change[1], ref=detail['refs'][0]))
            else:
                second = change
            result = _edit(connection, [name], second)
            assert result['status'] == 'ok' and result['objects'][name]['changed'], result
            if kind == 'gerber':
                assert shapely.union_all(obj.solid_geometry).symmetric_difference(
                    shapely.union_all(before['solid_geometry'])).area == pytest.approx(0, abs=1e-6)
                assert aperture_codes <= set(obj.tools)
                assert any(record.get('clear') is not None
                           for tool in obj.tools.values() for record in tool['geometry'])
            elif kind == 'excellon':
                assert [tool['tooldia'] for tool in obj.tools.values()] == [2.0]
            else:
                assert obj.bounds()[2:] == pytest.approx((13, 13))
            for _ in range(2):
                assert connection.call('flatcam_transform_undo', {})['status'] == 'ok'
            assert states_equal(object_state(obj), before)
            through_editor(name, kind, *add)
            editor = content(app.collection.get_by_name(name))
            assert states_equal(ai[0], editor[0])
            assert ai[1] == editor[1], [line for pair in zip(ai[1], editor[1]) if pair[0] != pair[1] for line in pair]
            app.history.undo()

    with subtests.test('a joined Gerber without a file order'):
        obj = _gerber(app, 'joined', _LAYER)
        obj.records_in_order = False
        before = object_state(obj)
        area = obj.solid_geometry
        result = _edit(connection, ['joined'], ('add_pad', dict(shape='C', position=[0, 20], diameter=1)))
        assert result['status'] == 'ok' and 'polarity is lost' in result['objects']['joined']['warning'], result
        added = sum(part.area for part in obj.solid_geometry) - sum(part.area for part in area)
        assert added == pytest.approx(0.785, abs=0.01)
        assert connection.call('flatcam_transform_undo', {})['status'] == 'ok'
        assert states_equal(object_state(obj), before)

    with subtests.test('an inch Gerber in a mm project keeps its size'):
        obj = _gerber(app, 'inches', '%FSLAX26Y26*% %MOIN*% %ADD10C,0.040*% D10* X1000000Y0D03* M02*')
        obj.convert_units('IN')
        obj.units = 'IN'
        result = _edit(connection, ['inches'], ('add_pad', dict(shape='C', position=[50.8, 0], diameter=2.54)))
        assert result['status'] == 'ok', result
        assert obj.units == 'MM' and obj.bounds() == pytest.approx((24.892, -1.27, 52.07, 1.27), abs=1e-3)

    with subtests.test('a Geometry keeps what it can and says what it drops'):
        app.app_obj.new_geometry_object('dots')
        obj = app.collection.get_by_name('dots')
        obj.tools[1]['solid_geometry'] = [LineString([(0, 0), (1, 1)]), Point(2, 2), LineString()]
        obj.tools[2] = dict(obj.tools[1], solid_geometry=[LineString([(0, 0), (2, 2)])])
        add = ('add_path', dict(points=[[3, 3], [4, 4]]))
        result = _edit(connection, ['dots'], add)
        assert result['status'] == 'error' and 'Supply tool: 1, 2.' in result['message'], result
        result = _edit(connection, ['dots'], add, tool=1)
        assert result['objects']['dots']['warning'] == '2 points or invalid shapes are not kept.', result
        assert len(obj.tools[1]['solid_geometry']) == 2 and len(obj.tools[2]['solid_geometry']) == 1
        app.app_obj.new_geometry_object('broken')
        obj = app.collection.get_by_name('broken')
        obj.tools[1]['solid_geometry'] = [shapely.Polygon([(8, 0), (9, 1), (9, 0), (8, 1)]), LineString([(0, 0), (1, 1)])]
        result = _edit(connection, ['broken'], add)
        assert result['objects']['broken']['warning'] == '1 points or invalid shapes are not kept.', result
        result = _edit(connection, ['dots'], add)
        assert (result['status'], result.get('code')) == ('error', 'invalid_target'), result

    with subtests.test('a Geometry says that filled polygons become outlines'):
        app.app_obj.new_geometry_object('filled')
        obj = app.collection.get_by_name('filled')
        bowtie = shapely.Polygon([(8, 0), (9, 1), (9, 0), (8, 1)])
        obj.tools[1]['solid_geometry'] = [Point(0, 0).buffer(1), Point(5, 0).buffer(1), Point(0, 0), bowtie]
        camera = SimpleNamespace(rect=None)

        class Canvas:
            view = SimpleNamespace(camera=camera)

            def __init__(self, canvas):
                self.canvas = canvas

            def __getattr__(self, name):
                return getattr(self.canvas, name)

        with monkeypatch.context() as view:
            view.setattr(connection.runner, 'follow', True)
            view.setattr(app, 'plotcanvas', Canvas(app.plotcanvas))
            result = _edit(connection, ['filled'], ('add_path', dict(points=[[10, 10], [14, 10]])))
        assert result['objects']['filled']['warning'] == \
            '2 points or invalid shapes are not kept. Filled polygons are kept as outlines only.', result
        # a flat change still shows a view with a size
        assert camera.rect[2] > 0 and camera.rect[3] > 0, camera.rect
        # the same for a change in an editor session
        opened = _finish(connection, 'automation_begin', dict(target='filled'))
        QTest.qWait(100)
        scope = dict(session=opened['session'], target='filled', units='mm', expected_revision=0)
        camera.rect = None
        with monkeypatch.context() as view:
            view.setattr(connection.runner, 'follow', True)
            view.setattr(app.geo_editor, 'canvas', Canvas(app.geo_editor.canvas))
            scope['expected_revision'] = _finish(connection, 'geometry_add_path',
                                                 dict(scope, params=dict(points=[[0, 20], [4, 20]])))['revision']
        assert camera.rect[2] > 0 and camera.rect[3] > 0, camera.rect
        assert _finish(connection, 'geometry_finish_edit', scope)['editor_open'] is False
        assert _pump_until(lambda: app.call_source == 'app')

    with subtests.test('a Gerber with an aperture macro'):
        obj = _gerber(app, 'macro', _MACRO)
        assert states_equal(object_state(obj), object_state(obj))
        before = object_state(obj)
        result = _edit(connection, ['macro'], ('add_track', dict(points=[[0, 5], [10, 5]], width=0.5)))
        assert result['status'] == 'ok' and result['objects']['macro']['changed'], result
        after = object_state(obj)
        assert connection.call('flatcam_transform_undo', {})['status'] == 'ok'
        assert states_equal(object_state(obj), before)
        assert connection.call('flatcam_transform_redo', {})['status'] == 'ok'
        assert states_equal(object_state(obj), after)
        steps = len(app.history.undo_stack)
        ref = _rows(connection, 'macro')[0]['ref']
        result = _edit(connection, ['macro'], ('move_shape', dict(ref=ref, offset=[0, 0])))
        assert result['status'] == 'ok' and result['objects']['macro']['changed'] is False, result
        assert len(app.history.undo_stack) == steps

    with subtests.test('the refs of the result name the saved shapes'):
        for operation, params in (('rotate', dict(angle=30, origin=[0, 0])), ('scale', dict(xfactor=2, yfactor=2, origin=[0, 0])),
                                  ('buffer_shape', dict(distance=0.2))):
            for flash in (True, False):
                name = '%s %s' % (operation, flash)
                obj = _gerber(app, name, _LAYER)
                rows = _edit(connection, [name], ('get_shapes', {}))['objects'][name]['found'][0]['shapes']
                ref = next(row['ref'] for row in rows if (row['bounds'][0] > 5) == flash
                           and row['polarity'] != 'clear')
                result = _edit(connection, [name], (operation, dict(params, ref=ref)))
                assert result['status'] == 'ok', result
                detail = result['objects'][name]
                now = {row['ref'] for row in _rows(connection, name)}
                assert detail['total'] == 1 and len(detail['refs']) == 1 and set(detail['refs']) <= now, \
                    (operation, flash, detail)

    with subtests.test('an inch Gerber with a macro in a mm project keeps its size'):
        obj = _gerber(app, 'inch macro',
                      '%FSLAX26Y26*% %MOIN*% %AMBOX*21,1,0.1,0.05,0,0,0*% %ADD10BOX*% %ADD11C,0.1X0.04*% '
                      'D10* X0Y0D03* D11* X1000000Y0D03* M02*')
        obj.convert_units('IN')
        obj.units = 'IN'
        result = _edit(connection, ['inch macro'], ('add_pad', dict(shape='C', position=[50.8, 0], diameter=1)))
        assert result['status'] == 'ok', result
        again = _gerber(app, 'inch macro again', ' '.join(obj.source_file.split()))
        for one in (obj, again):
            parts = sorted(shapely.get_parts(shapely.union_all(one.solid_geometry)), key=lambda part: part.bounds)
            assert [part.area for part in parts[:2]] == pytest.approx(
                [2.54 * 1.27, 3.14159 * (1.27 ** 2 - 0.508 ** 2)], rel=0.02), one.obj_options['name']

    def many(obj, app_obj):
        obj.tools = {
            1: dict(tooldia=1.0, drills=[Point(i * 3, 0) for i in range(120)], slots=[], data={}, solid_geometry=[]),
            2: dict(tooldia=2.0, drills=[Point(0, 10)], slots=[], data={}, solid_geometry=[])}
        obj.create_geometry()

    with subtests.test('more than 100 drills can be read'):
        app.app_obj.new_object('excellon', 'many', many, plot=False, autoselected=False)

        def shapes(**params):
            result = _edit(connection, ['many'], ('get_shapes', params))
            assert result['status'] == 'ok', result
            return result['objects']['many']['found'][0]

        first = shapes()
        assert (len(first['shapes']), first['total'], first['next_offset']) == (100, 121, 100)
        rest = shapes(offset=100, limit=100)
        assert len(rest['shapes']) == 21 and 'next_offset' not in rest
        assert not {row['ref'] for row in first['shapes']} & {row['ref'] for row in rest['shapes']}
        assert [row['diameter'] for row in shapes(diameter=2)['shapes']] == [2.0]
        inch = _finish(connection, 'flatcam_edit_objects', dict(
            names=['many'], units='in', operations=[dict(op='get_shapes', params=dict(diameter=0.03937))]))
        assert inch['objects']['many']['found'][0]['total'] == 120, inch
        assert shapes(at=[357.4, 0], tolerance=0)['total'] == 1
        assert shapes(at=[357, 1])['total'] == 0 and shapes(area=[-1, -1, 4, 1])['total'] == 2
        with pytest.raises(ValueError, match='limit'):
            _edit(connection, ['many'], ('get_shapes', dict(limit=101)))

    with subtests.test('a removed tool is named, and a failed save keeps the object'):
        obj = app.collection.get_by_name('many')
        obj.shape_indexes_dict = {1: [0]}
        push = app.history.push

        def broken(step):
            push(step)
            raise RuntimeError('history failed')

        small = shapes(diameter=2)['shapes'][0]['ref']
        with monkeypatch.context() as fault:
            fault.setattr(app.history, 'push', broken)
            result = _edit(connection, ['many'], ('delete_shape', dict(ref=small)))
            assert result['code'] == 'save_failed' and obj.shape_indexes_dict == {1: [0]}, result

            def no_restore(*_args):
                raise RuntimeError('restore failed')

            stacks = list(app.history.undo_stack), list(app.history.redo_stack)
            fault.setattr(ObjectShapes, 'restore_object_state', no_restore)
            result = _edit(connection, ['many'], ('delete_shape', dict(ref=small)))
            assert result['message'] == ('The change failed, and the object could not be restored. '
                                         'Use undo or reload the project.'), result
            assert (app.history.undo_stack, app.history.redo_stack) == stacks
        app.collection.delete_all()
        app.app_obj.new_object('excellon', 'many', many, plot=False, autoselected=False)
        result = _edit(connection, ['many'], ('delete_shape', dict(ref=shapes(diameter=2)['shapes'][0]['ref'])))
        assert result['objects']['many']['warning'] == 'Tool 2 has no holes and was removed.', result
        result = _edit(connection, ['many'], ('resize_tool', dict(diameter=1.0, new_diameter=1.5)))
        assert result['status'] == 'ok' and 'warning' not in result['objects']['many'], result

    def twin_tools(obj, app_obj):
        obj.tools = {number: dict(tooldia=1.0, drills=[Point(number * 10, 0)],
                                  slots=[(Point(number * 10, 5), Point(number * 10 + 3, 5))],
                                  data={'tools_drill_cutz': -float(number)}, solid_geometry=[]) for number in (1, 2)}
        obj.create_geometry()

    def holes(obj):
        """{depth of the tool: [diameter, drill points, slot ends]}"""
        return {tool['data']['tools_drill_cutz']:
                [round(tool['tooldia'], 6),
                 sorted((round(p.x, 4), round(p.y, 4)) for p in tool.get('drills', [])),
                 sorted(tuple(sorted((round(p.x, 4), round(p.y, 4)) for p in ends)) for ends in tool.get('slots', []))]
                for tool in obj.tools.values()}

    first = [1.0, [(10, 0)], [((10, 5), (13, 5))]]
    moves = [
        ('move_shape', dict(offset=[0, 1]), [1.0, [(20, 1)], [((20, 6), (23, 6))]]),
        ('rotate', dict(angle=90, origin=[0, 0]), [1.0, [(0, 20)], [((-5, 20), (-5, 23))]]),
        ('mirror', dict(axis='y', origin=[0, 0]), [1.0, [(-20, 0)], [((-23, 5), (-20, 5))]]),
        ('duplicate', dict(offset=[0, 1]), [1.0, [(20, 0), (20, 1)], [((20, 5), (23, 5)), ((20, 6), (23, 6))]]),
        ('scale', dict(factor=2, origin=[0, 0]), [2.0, [(40, 0)], [((40, 10), (46, 10))]]),
    ]

    def twin_refs(name):
        rows = [row for row in _rows(connection, name) if row['bounds'][0] > 15]
        return [row['ref'] for row in sorted(rows, key=lambda row: row['bounds'][1])]

    app.collection.delete_all()
    app.app_obj.new_object('excellon', 'twin tools', twin_tools, plot=False, autoselected=False)
    for operation, params, expected in moves:
        with subtests.test('tools of equal diameter keep their holes', operation=operation):
            result = _edit(connection, ['twin tools'],
                           *[(operation, dict(params, ref=ref)) for ref in twin_refs('twin tools')])
            assert result['status'] == 'ok' and 'warning' not in result['objects']['twin tools'], result
            assert holes(app.collection.get_by_name('twin tools')) == {-1.0: first, -2.0: expected}
            app.history.undo()

    for operation, params, count, warning in (
            ('resize_feature', dict(diameter=2), 2, None), ('delete_shape', {}, 1, None),
            ('delete_shape', {}, 2, 'Tool 2 has no holes and was removed.')):
        with subtests.test('the removed tool warning', operation=operation, holes=count):
            result = _edit(connection, ['twin tools'], *[(operation, dict(params, ref=ref))
                                                         for ref in twin_refs('twin tools')[:count]])
            assert result['status'] == 'ok', result
            assert result['objects']['twin tools'].get('warning') == warning, result
            app.history.undo()

    # both tools get the same new width in 1 call: none of them loses its holes
    for operation, params in (('scale', dict(factor=2, origin=[0, 0])), ('resize_feature', dict(diameter=2))):
        with subtests.test('the removed tool warning', operation=operation, holes='all'):
            result = _edit(connection, ['twin tools'],
                           *[(operation, dict(params, ref=row['ref'])) for row in _rows(connection, 'twin tools')])
            assert result['status'] == 'ok' and 'warning' not in result['objects']['twin tools'], result
            assert [(tool['data']['tools_drill_cutz'], round(tool['tooldia'], 6), len(tool['drills']),
                     len(tool['slots'])) for tool in app.collection.get_by_name('twin tools').tools.values()] == \
                [(-1.0, 2.0, 1, 1), (-2.0, 2.0, 1, 1)]
            app.history.undo()

    with subtests.test('tools of equal diameter keep their holes', operation='edit_slot'):
        slot = twin_refs('twin tools')[1]
        result = _edit(connection, ['twin tools'], ('edit_slot', dict(ref=slot, start=[20, 7], end=[25, 7])))
        assert result['status'] == 'ok', result
        assert holes(app.collection.get_by_name('twin tools')) == {
            -1.0: first, -2.0: [1.0, [(20, 0)], [((20, 7), (25, 7))]]}
        app.history.undo()

    with subtests.test('tools of equal diameter keep their holes', operation='in the editor'):
        opened = _finish(connection, 'automation_begin', dict(target='twin tools'))
        QTest.qWait(100)
        scope = dict(session=opened['session'], target='twin tools', units='mm', expected_revision=0)
        found = _finish(connection, 'excellon_get_shapes', scope)['shapes']
        found = sorted((row for row in found if row['bounds'][0] > 15), key=lambda row: row['bounds'][1])
        for operation, row, params in (('move_shape', 0, dict(offset=[0, 1])),
                                       ('edit_slot', 1, dict(start=[20, 7], end=[25, 7]))):
            answer = _finish(connection, 'excellon_' + operation, dict(scope, params=dict(params, id=found[row]['id'])))
            assert answer['status'] == 'ok', answer
            scope['expected_revision'] = answer['revision']
        assert _finish(connection, 'excellon_finish_edit', scope)['editor_open'] is False
        assert _pump_until(lambda: app.call_source == 'app')
        assert holes(app.collection.get_by_name('twin tools')) == {
            -1.0: first, -2.0: [1.0, [(20, 1)], [((20, 7), (25, 7))]]}

    with subtests.test('new tool numbers keep the refs of the other holes'):
        app.collection.delete_all()
        app.app_obj.new_object('excellon', 'many', many, plot=False, autoselected=False)
        refs = {shapes(diameter=2)['shapes'][0]['ref'], shapes(at=[0, 0])['shapes'][0]['ref']}
        result = _edit(connection, ['many'], ('add_tool', dict(diameter=0.5)),
                       ('add_drill', dict(position=[0, 30], diameter=0.5)))
        assert result['status'] == 'ok', result
        assert [tool['tooldia'] for tool in app.collection.get_by_name('many').tools.values()] == [0.5, 1.0, 2.0]
        assert refs == {shapes(diameter=2)['shapes'][0]['ref'], shapes(at=[0, 0])['shapes'][0]['ref']}


@pytest.mark.parametrize('event', ['permission', 'disconnect', 'cancel', 'user_change', 'delete_and_undo', 'editor',
                                   'abort', 'abort_late', 'abort_busy', 'abort_gone', 'apply_error',
                                   'history_error'])
def test_shape_save_is_safe(shape_app, monkeypatch, event):
    app = shape_app
    connection = Client(app)
    for name in ('layer', 'other'):
        _gerber(app, name, _LAYER)
    app.history.clear()
    app.collection.set_all_inactive()
    app.collection.set_active('other')
    assert _pump_until(lambda: not app.projects.is_busy())
    move = dict(names=['layer'], operation='move', dx=1, dy=0, units='mm')
    connection.call('flatcam_transform_objects', move)
    connection.call('flatcam_transform_objects', move)
    connection.call('flatcam_transform_undo', {})
    assert len(app.history.undo_stack) == len(app.history.redo_stack) == 1
    app.should_we_save = False

    gate = threading.Event()
    gate.set()
    build, save, saves = ObjectShapes.make_edited_gerber, ObjectShapes.save, []

    def slow_build(*args):
        assert gate.wait(30)
        return build(*args)

    def kept_save(*args):
        saves.append(save(*args))
        return saves[-1]

    monkeypatch.setattr(ObjectShapes, 'make_edited_gerber', slow_build)
    monkeypatch.setattr(ObjectShapes, 'save', kept_save)
    track = ('add_track', dict(points=[[0, 5], [10, 5]], width=0.5))

    def state():
        obj = app.collection.get_by_name('layer')
        return (object_state(obj), [id(s) for s in app.history.undo_stack], [id(s) for s in app.history.redo_stack],
                sorted(o.obj_options['name'] for o in app.collection.get_list()),
                [o.obj_options['name'] for o in app.collection.get_selected()], app.should_we_save)

    def same(before):
        now = state()
        assert states_equal(now[0], before[0])
        assert now[1:] == before[1:]

    before = state()
    obj = app.collection.get_by_name('layer')
    gate.clear()
    request = dict(names=['layer'], units='mm', operations=[dict(op=track[0], params=track[1])])
    assert connection.call('flatcam_edit_objects', request) is None
    with monkeypatch.context() as fault:
        if event == 'permission':
            app.automation.permissions['create'] = False
        elif event == 'disconnect':
            connection.close()
        elif event == 'cancel':
            assert saves[0].cancel()
        elif event == 'user_change':
            apply_matrix_to_object(obj, (1, 0, 0, 1, 0, 3))
            before = state()
        elif event == 'delete_and_undo':
            kept = object_state(obj)
            app.object_ops.delete_objects_now([obj])
            app.history.rebuild(kept)
            before = before[:4] + state()[4:]
        elif event == 'editor':
            _open_editor(app)
        elif event == 'abort':
            app.abort_all_tasks()
        elif event == 'abort_late':
            # pressed after the object is built, while the refs are made
            made, go_on, saved = threading.Event(), threading.Event(), ObjectShapes._saved

            def slow_saved(*args):
                made.set()
                assert go_on.wait(30)
                return saved(*args)

            fault.setattr(ObjectShapes, '_saved', slow_saved)
            gate.set()
            assert _pump_until(made.is_set)
            app.abort_all_tasks()
            go_on.set()
        elif event in ('abort_busy', 'abort_gone'):
            # pressed while the save waits for a busy application
            release = threading.Event()
            fault.setattr(app, 'save_in_progress', True)
            gate.set()
            assert _pump_until(lambda: app.workers.pending_count() == 0)
            QTest.qWait(100)
            if event == 'abort_busy':
                # a task without a process: nothing else clears the request
                app.workers.submit(release.wait, 30)
                app.abort_all_tasks()
                assert _pump_until(saves[0].done)
                release.set()
            else:
                # nothing runs: the request is gone before the save looks again
                app.abort_all_tasks()
                app.save_in_progress = False
        elif event == 'apply_error':
            apply = ObjectShapes.APPLY['gerber']

            def broken_apply(source, edited):
                apply(source, edited)
                raise RuntimeError('apply failed')

            fault.setitem(ObjectShapes.APPLY, 'gerber', broken_apply)
        else:
            # the undo limit is full: the push removes the oldest step and the redo steps, then fails
            # until the end of the test: the other tests use the same application
            monkeypatch.setitem(app.options, 'global_history_steps', 1)
            push = app.history.push

            def broken_push(step):
                push(step)
                raise RuntimeError('history failed')

            fault.setattr(app.history, 'push', broken_push)
        gate.set()
        assert _pump_until(saves[0].done)
        assert _pump_until(lambda: app.workers.pending_count() == 0)
        # the save step runs after the worker has ended
        QTest.qWait(100)
        codes = dict(permission='permission_denied', disconnect='cancelled', cancel='cancelled',
                     user_change='object_changed', delete_and_undo='object_changed', editor='user_editing',
                     apply_error='save_failed', history_error='save_failed', abort='cancelled', abort_late='cancelled',
                     abort_busy='cancelled', abort_gone='cancelled')
        if event != 'disconnect':
            report = connection.progress()
            assert (report['status'], report['code'], report['completed']) == ('error', codes[event], []), report
        if event != 'cancel':
            assert saves[0].result()['code'] == codes[event]
    if event == 'editor':
        assert app.call_source == 'grb_editor'
        _close_editor(app)
        before = before[:4] + (state()[4], state()[5])
    same(before)
    # the end of the save clears the abort request: the next save runs
    assert _pump_until(lambda: not app.abort_flag)

    app.automation.permissions['create'] = True
    if event == 'disconnect':
        connection = Client(app)
    steps = len(app.history.undo_stack)
    result = _edit(connection, ['layer'], track)
    assert result['status'] == 'ok' and result['objects']['layer']['changed'], result
    assert app.should_we_save and len(app.history.undo_stack) == (1 if event == 'history_error' else steps + 1)
    if event != 'permission':
        return

    # a change without a difference keeps the redo steps
    assert connection.call('flatcam_transform_undo', {})['status'] == 'ok'
    app.should_we_save = False
    before = state()
    ref = _rows(connection, 'layer')[0]['ref']
    result = _edit(connection, ['layer'], ('move_shape', dict(ref=ref, offset=[0, 0])))
    assert result['status'] == 'ok' and result['objects']['layer']['changed'] is False, result
    same(before)

    # a change while the plot of the change before runs waits for it
    def plot_runs(milliseconds):
        release = threading.Event()
        app.workers.submit(release.wait, 30)
        QtCore.QTimer.singleShot(milliseconds, release.set)
        return release

    plot_runs(400)
    result = _edit(connection, ['layer', 'other'], track)
    assert result['completed'] == ['layer', 'other'], result
    plot_runs(400)
    assert _edit(connection, ['layer'], track)['completed'] == ['layer']
    assert _pump_until(lambda: not app.projects.is_busy())
    monkeypatch.setattr(ObjectShapes, 'BUSY_LIMIT_S', 0.2)
    release = plot_runs(30000)
    before = state()
    result = _edit(connection, ['layer'], track)
    release.set()
    assert result['code'] == 'busy', result
    same(before)


def test_shape_references(shape_app, subtests):
    app = shape_app
    connection = Client(app)
    pad = Point(0, 0).buffer(0.5)

    def build(obj, app_obj):
        def record(**more):
            return dict(solid=pad, follow=Point(0, 0), **more)

        # the same outline: 2 apertures, 2 nets and a clear one
        obj.tools = {10: dict(type='C', size=1.0, geometry=[record(to=1), record(to=2),
                                                           dict(clear=pad, follow=Point(0, 0))]),
                     11: dict(type='C', size=1.0, geometry=[record(to=1)])}
        obj.to_attributes = {1: {'.N': ['A']}, 2: {'.N': ['B']}}
        obj.solid_geometry = [pad]

    app.app_obj.new_object('gerber', 'stack', build, plot=False, autoselected=False)
    app.collection.get_by_name('stack').records_in_order = True
    app.collection.get_by_name('stack').tools[10]['geometry'][2]['seq'] = 3
    for tool_number, tool in enumerate(app.collection.get_by_name('stack').tools.values()):
        for index, record in enumerate(tool['geometry']):
            record['seq'] = tool_number * 10 + index
    rows = _rows(connection, 'stack')
    assert len({row['ref'] for row in rows}) == 4 and [row['count'] for row in rows] == [1] * 4, rows

    for name in ('twins', 'copy'):
        obj = _gerber(app, name, '%FSLAX34Y34*% %MOMM*% %ADD10C,1.000*% D10* X0Y0D03* X0Y0D03* X50000Y0D03* M02*')
    obj = app.collection.get_by_name('twins')
    rows = _rows(connection, 'twins')
    assert sorted(row['count'] for row in rows) == [1, 2]
    double = next(row['ref'] for row in rows if row['count'] == 2)
    single = next(row['ref'] for row in rows if row['count'] == 1)
    delete = ('delete_shape', dict(ref=double))
    before = object_state(obj)
    result = _edit(connection, ['twins'], delete)
    assert result['code'] == 'ambiguous' and states_equal(object_state(obj), before), result
    result = _edit(connection, ['twins'], ('delete_shape', dict(ref=double, duplicates='one')))
    assert result['status'] == 'ok' and _records(obj) == 2, result

    moved = _edit(connection, ['twins'], ('move_shape', dict(ref=single, offset=[0, 1])))
    assert moved['status'] == 'ok', moved
    for name, ref in (('twins', single), ('copy', moved['objects']['twins']['refs'][0])):
        result = _edit(connection, [name], ('delete_shape', dict(ref=ref)))
        assert result['code'] == 'not_found', result
        assert 'Shape %s does not exist now. Find the shape again.' % ref in result['message']

    def two_tools(obj, app_obj):
        obj.tools = {number: dict(tooldia=1.0, drills=[Point(1, 1)], slots=[], data={'tools_drill_cutz': -number},
                                  solid_geometry=[]) for number in (1, 2)}
        obj.create_geometry()

    app.app_obj.new_object('excellon', 'two tools', two_tools, plot=False, autoselected=False)
    assert [row['count'] for row in _rows(connection, 'two tools')] == [1, 1]

    def three_tools(obj, app_obj):
        obj.tools = {number: dict(tooldia=dia, drills=[Point(1, 1)], slots=[], data={'tools_drill_cutz': -number},
                                  solid_geometry=[]) for number, dia in ((1, 0.5), (2, 1.0), (3, 1.0))}
        obj.create_geometry()

    with subtests.test('an old ref does not name the hole of the other tool'):
        app.app_obj.new_object('excellon', 'three tools', three_tools, plot=False, autoselected=False)
        by_depth = {}
        for row in _rows(connection, 'three tools'):
            answer = _edit(connection, ['three tools'], ('delete_shape', dict(ref=row['ref'])))
            assert answer['status'] == 'ok', answer
            left = {tool['data']['tools_drill_cutz'] for tool in app.collection.get_by_name('three tools').tools.values()}
            by_depth[({-1, -2, -3} - left).pop()] = row['ref']
            app.history.undo()
        for depth in (-1, -2):
            result = _edit(connection, ['three tools'], ('delete_shape', dict(ref=by_depth[depth])))
            assert result['status'] == 'ok', result
        assert [tool['data']['tools_drill_cutz'] for tool in
                app.collection.get_by_name('three tools').tools.values()] == [-3]

    def attribute_tools(obj, app_obj):
        obj.tools = {number: dict(tooldia=1.0, drills=drills, slots=[], solid_geometry=[],
                                  attributes={'.AperFunction': function})
                     for number, function, drills in ((1, 'ViaDrill', [Point(1, 1), Point(5, 5)]),
                                                      (2, 'ComponentDrill', [Point(1, 1)]))}
        obj.create_geometry()

    def activate(name):
        app.collection.set_all_inactive()
        app.collection.set_active(name)
        return app.collection.get_by_name(name)

    with subtests.test('the attributes of a tool are part of the ref, the other tools are not'):
        app.app_obj.new_object('excellon', 'attribute tools', attribute_tools, plot=False, autoselected=False)
        rows = _rows(connection, 'attribute tools')
        kept = {row['ref'] for row in rows if row['bounds'][0] > 3}
        assert [row['count'] for row in rows] == [1, 1, 1], rows
        refs = {row['ref'] for row in rows}
        for row in rows:
            if row['ref'] not in kept:
                # 1 of these 2 removes the only drill of the second tool
                assert _edit(connection, ['attribute tools'], ('delete_shape', dict(ref=row['ref'])))['status'] == 'ok'
                assert {other['ref'] for other in _rows(connection, 'attribute tools')} == refs - {row['ref']}
                app.history.undo()
                assert {other['ref'] for other in _rows(connection, 'attribute tools')} == refs

    with subtests.test('a hole that is moved onto a hole of another tool gives its own ref'):
        def apart(obj, app_obj):
            obj.tools = {number: dict(tooldia=1.0, drills=[Point(at, at)], slots=[], solid_geometry=[],
                                      attributes={'.AperFunction': function})
                         for number, function, at in ((1, 'ViaDrill', 10), (2, 'ComponentDrill', 20))}
            obj.create_geometry()

        for at, to in ((10, 20), (20, 10)):
            name = 'apart %d' % at
            app.app_obj.new_object('excellon', name, apart, plot=False, autoselected=False)
            rows = {round(row['bounds'][0] + .5): row['ref'] for row in _rows(connection, name)}
            moved = _edit(connection, [name], ('move_shape', dict(ref=rows[at], offset=[to - at, to - at])))
            assert moved['status'] == 'ok', moved
            refs = {row['ref'] for row in _rows(connection, name)}
            assert rows[to] in refs and set(moved['objects'][name]['refs']) == refs - {rows[to]}, moved

        app.app_obj.new_object('excellon', 'swap', apart, plot=False, autoselected=False)
        rows = {round(row['bounds'][0] + .5): row['ref'] for row in _rows(connection, 'swap')}
        swapped = _edit(connection, ['swap'], ('move_shape', dict(ref=rows[10], offset=[10, 10])),
                        ('move_shape', dict(ref=rows[20], offset=[-10, -10])))
        assert swapped['status'] == 'ok', swapped
        refs = {row['ref'] for row in _rows(connection, 'swap')}
        assert set(swapped['objects']['swap']['refs']) == refs and not refs & set(rows.values()), swapped

    with subtests.test('swapped holes keep distinct machining depths in the returned refs'):
        def depths(obj, app_obj):
            obj.tools = {number: dict(tooldia=1.0, drills=[Point(at, at)], slots=[], solid_geometry=[],
                                      plated=True, attributes={'.AperFunction': 'ViaDrill'},
                                      data={'tools_drill_cutz': -number})
                         for number, at in ((1, 10), (2, 20), (3, 30))}
            obj.create_geometry()

        app.app_obj.new_object('excellon', 'depth swap', depths, plot=False, autoselected=False)
        rows = {round(row['bounds'][0] + .5): row['ref'] for row in _rows(connection, 'depth swap')}
        swapped = _edit(connection, ['depth swap'], ('move_shape', dict(ref=rows[10], offset=[10, 10])),
                        ('move_shape', dict(ref=rows[20], offset=[-10, -10])))
        assert swapped['status'] == 'ok', swapped
        refs = {row['ref'] for row in _rows(connection, 'depth swap')}
        assert rows[30] in refs
        assert set(swapped['objects']['depth swap']['refs']) == refs - {rows[30]}, swapped
        assert not set(swapped['objects']['depth swap']['refs']) & set(rows.values()), swapped

    with subtests.test('the Properties tables follow Undo and Redo'):
        holes = activate('attribute tools')
        holes.obj_options['multicolored'] = False
        holes.build_ui()
        table = holes.ui.tools_table
        second = next(row['ref'] for row in _rows(connection, 'attribute tools') if row['ref'] not in kept)
        # the second drill at (1, 1) goes too, so 1 tool disappears
        first = next(row['ref'] for row in _rows(connection, 'attribute tools') if row['ref'] not in kept | {second})

        def drill_counts():
            return [table.item(row, 2).text() for row in range(table.rowCount() - 2)]

        assert drill_counts() == ['2', '1']
        for ref in (second, first):
            assert _edit(connection, ['attribute tools'], ('delete_shape', dict(ref=ref)))['status'] == 'ok'
        edited = drill_counts()
        app.history.undo()
        app.history.undo()
        assert drill_counts() == ['2', '1']
        app.history.redo()
        app.history.redo()
        assert drill_counts() == edited != ['2', '1']

        copper = activate('copy')

        copper.ui.aperture_table_visibility_cb.click()

        def codes():
            assert copper.ui.aperture_table_visibility_cb.isChecked()  # the open table stays open
            assert not copper.ui.apertures_table.isHidden()
            return [copper.ui.apertures_table.item(row, 1).text()
                    for row in range(copper.ui.apertures_table.rowCount())]

        assert codes() == ['10']
        add_pad = ('add_pad', dict(shape='C', position=[9, 9], diameter=3))
        assert _edit(connection, ['copy'], add_pad)['status'] == 'ok'
        assert codes() == ['10', '11']
        app.history.undo()
        assert codes() == ['10']
        app.history.redo()
        assert codes() == ['10', '11']

    before = object_state(obj)
    steps = len(app.history.undo_stack)
    add = ('add_pad', dict(shape='C', position=[9, 9], diameter=1))
    result = _edit(connection, ['twins'], add, ('delete_shape', dict(ref=single)), add)
    assert (result['status'], result['index']) == ('error', 1) and 'operations[1]' in result['message'], result
    assert states_equal(object_state(obj), before) and len(app.history.undo_stack) == steps


def test_every_tool_is_in_the_menu():
    native = set(SERVICES) | set(PROJECT_HANDLERS) | {n for kind in BY_KIND.values() for n in kind}
    mapped = {n for g in Menu.GROUPS.values() for n in g['actions'].values() if n}
    shapes = {f'{kind}_{op}' for op, kinds in Menu.NATIVE_SHAPES.items() for kind in kinds}
    assert native - mapped - shapes == set(Menu.NOT_IN_MENU)


def test_menu_size():
    text = json.dumps(Menu.catalog(), separators=(',', ':'))
    assert len(Menu.catalog()) == 10 and len(text) <= 14000 and len(Menu.INSTRUCTIONS) <= 1000
    assert not re.search(r'\b(editor|session|revision)\b', text + Menu.INSTRUCTIONS)


def test_menu_schema_is_plain():
    allowed = {'type', 'properties', 'required', 'enum', 'items', 'description'}

    def walk(schema):
        assert set(schema) <= allowed and isinstance(schema.get('type', ''), str), schema
        for child in schema.get('properties', {}).values():
            walk(child)
        if 'items' in schema:
            walk(schema['items'])

    for tool in Menu.catalog():
        walk(tool['inputSchema'])


_BOARD = """%FSLAX34Y34*% %MOMM*% %ADD10C,0.500*% %ADD11C,2.000*% %LPD*% D10* X0Y0D02* X100000Y0D01*
D11* X0Y50000D03* X100000Y50000D03* M02*"""


@pytest.fixture
def menu_client(shape_app, monkeypatch):
    """The calls of one AI client with the menu tools, on a project with the Gerber object 'top'."""
    app = shape_app
    _gerber(app, 'top', _BOARD)
    app.history.clear()
    # the user agrees to the local question of a deletion
    from appPlugins.ToolAutomation.Tool import ToolAutomation
    monkeypatch.setattr(ToolAutomation, '_confirm_dialog', lambda tool, text: True)
    connection = Client(app)

    def call(name, /, **args):
        result = connection.call(name, args)
        for _ in range(3000):
            if isinstance(result, Future) and result.done():
                return result.result()
            if result is not None and not isinstance(result, Future):
                return result
            QTest.qWait(10)
            if result is None:
                result = connection.progress()
        pytest.fail('The call did not end.')

    call.connection = connection
    return call


def _structured(result):
    """The data of a tools/call answer: a menu tool sends it only as text."""
    if 'structuredContent' in result:
        return result['structuredContent']
    return json.loads(result['content'][0]['text'])


def test_read_actions_have_pages(real_app, menu_client, dialogs, monkeypatch, tmp_path, subtests):  # noqa: F811
    from appMCP.Server import tool_result
    from appCommon.machine_profile.profile import MachineProfile, save_profile

    app, call = real_app, menu_client
    for number in range(44):
        app.app_obj.new_object('geometry', 'g%02d' % number, lambda obj, app_obj: None, plot=False,
                               autoselected=False)
    _gerber(app, 'pads', '%FSLAX34Y34*% %MOMM*% %ADD10C,1.000*% %LPD*% D10* '
                         + ''.join('X%dY0D03* ' % (number * 20000) for number in range(45)) + 'M02*')

    def pages(key, name, /, limit=None, inner=(), **args):
        found, offset = [], 0
        for _ in range(12):
            more = {} if limit is None else dict(limit=limit)
            if name == 'flatcam_status':
                result = call(name, offset=offset, **more)
            else:
                result = call(name, args=dict(inner, offset=offset, **more), **args)
            assert result.get('status') != 'error', result
            found.append(result)
            if 'next_offset' not in result:
                return found, [row for page in found for row in page.get(key, [])]
            offset = result['next_offset']
        pytest.fail('The pages do not end.')

    with subtests.test('status'):
        found, rows = pages('objects', 'flatcam_status')
        assert [len(page['objects']) for page in found] == [20, 20, 6] and found[0]['total'] == 46
        assert len({row['name'] for row in rows}) == 46
    with subtests.test('find'):
        found, rows = pages('shapes', 'flatcam_shapes', action='find', objects=['pads'])
        assert [len(page['shapes']) for page in found] == [20, 20, 5] and found[0]['total'] == 45
        assert len({row['ref'] for row in rows}) == 45
    with subtests.test('a change names the first 20'):
        result = call('flatcam_objects', action='copy', objects=['g%02d' % number for number in range(25)])
        assert len(result['created']) == 20 and result['total'] == 25 and 'next_offset' not in result
    with subtests.test('a native tool with its own pages'):
        found, rows = pages('preprocessors', 'flatcam_settings', action='preprocessors')
        assert len(found[0]['preprocessors']) == 20 and len(rows) == found[0]['total'] > 20
        assert len({str(row) for row in rows}) == len(rows)
        assert call('flatcam_settings', action='preprocessors', args=dict(limit=101))['status'] == 'error'
    with subtests.test('document matches'):
        assert call('flatcam_settings', action='new_document', args=dict(name='notes', text='x\n' * 150))[
            'status'] == 'ok'
        found, rows = pages('matches', 'flatcam_settings', limit=100, action='find_in_document', objects=['notes'],
                            inner=dict(query='x'))
        assert len(found) == 2 and len(rows) == 150
        nothing = call('flatcam_settings', action='find_in_document', objects=['notes'], args=dict(query='y'))
        assert nothing['total'] == 0

    assert call('flatcam_cam', action='isolate', objects=['top'])['status'] == 'ok'
    job = call('flatcam_gcode', action='generate', objects=['top_iso'])['name']
    obj = app.collection.get_by_name(job)
    text = ['G21', 'G90'] + ['G1 X100 Y%d F100' % line for line in range(150)] + ['M30']
    obj.source_file = '\n'.join(text) + '\n'
    obj.edited_source_file = True
    with subtests.test('violations'):
        save_profile(MachineProfile(name='small', bed_x=2.0, bed_y=2.0, z_travel=2.0), str(tmp_path))
        monkeypatch.setitem(app.options, 'global_machine_profile', 'small')
        monkeypatch.setitem(app.options, 'global_machine_profiles_folder', str(tmp_path))
        found, rows = pages('violations', 'flatcam_gcode', limit=100, action='check', objects=[job])
        assert len(found[0]['violations']) == 100 and len(rows) == found[0]['violation_count'] >= 150
        assert len(call('flatcam_gcode', action='check', objects=[job])['violations']) == 20
    with subtests.test('G-code lines'):
        found, lines = pages('lines', 'flatcam_gcode', limit=60, action='read', objects=[job])
        assert len(found) == 3 and lines == text
        assert len(call('flatcam_gcode', action='read', objects=[job])['lines']) == 20

    with subtests.test('a short result'):
        for result in (call('flatcam_status'), call('flatcam_shapes', action='find', objects=['pads'])):
            full = tool_result(dict(result, extra=None, none=[], rows=[dict(status='ok', x=1.23456789)]))
            short = tool_result(dict(result, extra=None, none=[], rows=[dict(status='ok', x=1.23456789)]), 'MM')
            data = _structured(short)
            assert 'structuredContent' not in short and set(full['structuredContent']) - set(data) == {'extra', 'none'}
            assert data['rows'] == [dict(x=1.2346)]
        assert _structured(tool_result(dict(rows=[dict(x=1.23456789)]), 'IN'))['rows'] == [dict(x=1.23457)]
    with subtests.test('isolate has no depth'):
        refused = call('flatcam_cam', action='isolate', objects=['top'], args=dict(depth=-0.05))
        assert refused['status'] == 'error' and 'flatcam_gcode generate args.cut_z' in refused['message']
    _every_paged_read(app, call, job, tmp_path, subtests)


def _every_paged_read(app, call, job, tmp_path, subtests):
    """The pages of each menu read join to the complete result of its native tool, each item 1 time."""
    from appCommon.machine_profile.profile import MachineProfile, save_profile
    from appMCP import Machine
    from appMCP.Gerber import READS, SERVICES

    boards = ['b%02d' % number for number in range(30)]
    for number, name in enumerate(boards):
        _gerber(app, name, '%%FSLAX34Y34*%% %%MOMM*%% %%ADD10C,1.000*%% %%LPD*%% D10* X%dY0D03* M02*' % (number * 20000))

    def drills(obj, app_obj):
        obj.tools = {1: dict(tooldia=0.8, drills=[Point(x * 2, 0) for x in range(9)], slots=[], data={},
                             solid_geometry=[])}
        obj.create_geometry()

    app.app_obj.new_object('excellon', 'nine', drills, plot=False, autoselected=False)
    for number in range(4):
        save_profile(MachineProfile(name='p%d' % number), str(tmp_path))
    for left in (60, 70, 80):
        square = [[left, 60], [left + 1, 60], [left + 1, 61], [left, 60]]
        call('flatcam_add_exclusion_zone', names=['top_iso'], units='mm',polygon=square, strategy='over', overz=5)
        call('flatcam_add_object_exclusion_zone', names=['top'], units='mm', polygon=square, plugin='isolation')
    call('flatcam_select_objects', action='replace', names=boards[:9])
    call('workflow_execute', steps=[dict(name='flatcam_list_objects', arguments={})] * 5)
    text = ''.join(str(number % 10) for number in range(300))
    call('flatcam_document_create', name='digits', text=text)
    source = tmp_path / 'digits.txt'
    source.write_text(text)

    exercised = set()

    def joined(tool, action, native, keys, objects=None, inner=None, rows=7, **native_args):
        exercised.add(native)
        complete = call(native, **native_args)
        assert complete.get('status') != 'error', complete
        more = complete
        while 'next_offset' in more:
            more = call(native, offset=more['next_offset'], **native_args)
            complete.update({key: complete[key] + more[key] for key in keys})
        found = {key: [] for key in keys}
        offset = 0
        for _ in range(100):
            args = dict(inner or {}, offset=offset, limit=rows)
            page = call(tool, action=action, args=args, **(dict(objects=objects) if objects else {}))
            assert page.get('status') != 'error', page
            for key in keys:
                found[key] += page[key]
            if 'next_offset' not in page:
                break
            assert page['next_offset'] > offset
            offset = page['next_offset']
        else:
            pytest.fail('The pages do not end.')
        assert found == {key: complete[key] for key in keys}
        return complete

    def inspect(action, native, keys=('items',), objects=None, inner=None, **native_args):
        with subtests.test('pages', action=action):
            return joined('flatcam_inspect', action, native, keys, objects, inner,
                          names=objects, **native_args)

    everywhere = [-1.0, -1.0, 100.0, 100.0]
    inspect('holes', 'flatcam_inspect_holes', objects=['nine'])
    inspect('nearest', 'flatcam_inspect_nearest', objects=['pads'], inner=dict(point=[0, 0]), point=[0, 0])
    inspect('at', 'flatcam_inspect_at', objects=boards[:1] + ['top'], inner=dict(point=[0, 0]), point=[0, 0])
    inspect('connectivity', 'flatcam_inspect_connectivity', objects=['pads'])
    inspect('in_area', 'flatcam_inspect_area', objects=['pads'], inner=dict(bounds=everywhere), bounds=everywhere)
    inspect('board', 'flatcam_inspect_board', objects=boards)
    inspect('statistics', 'flatcam_object_get_statistics', objects=boards)
    inspect('properties', 'flatcam_object_get_properties', objects=boards)
    inspect('details', 'flatcam_object_get_details', objects=boards)
    inspect('bounds', 'flatcam_object_bounds', ('objects',), objects=boards, units='mm')
    inspect('geometry_tools', 'flatcam_object_get_geometry_tools', objects=['g%02d' % n for n in range(9)])
    inspect('drill_alignment', 'flatcam_check_drill_alignment', objects=['nine', 'pads'])
    # the bed of the test profile is too small for the program that the milled check writes
    profile, app.options['global_machine_profile'] = app.options['global_machine_profile'], 'None'
    with subtests.test('pages', action='milled_check'):
        checked = joined('flatcam_inspect', 'milled_check', 'flatcam_milled_check', ('items',), ['pads', job],
                         rows=100, names=['pads', job], limit=100)
    with subtests.test('the last page of milled_check'):
        total = checked['total']
        assert total > 3
        last = call('flatcam_inspect', action='milled_check', objects=['pads', job], args=dict(offset=total - 3))
        assert last['items'] == checked['items'][-3:] and 'next_offset' not in last
    with subtests.test('30 rows without arguments'):
        first = call('flatcam_inspect', action='statistics', objects=boards)
        assert len(first['items']) == 20 and first['total'] == 30 and first['next_offset'] == 20

    app.options['global_machine_profile'] = profile
    with subtests.test('pages', action='check'):
        joined('flatcam_gcode', 'check', 'flatcam_check_gcode', ('violations', 'assumptions'), [job],
               rows=40, names=[job], limit=100)
    with subtests.test('pages', action='read'):
        joined('flatcam_gcode', 'read', 'flatcam_gcode_section', ('lines',), [job], names=[job], count=500)
    with subtests.test('pages', action='find'):
        joined('flatcam_gcode', 'find', 'flatcam_gcode_find', ('matches',), [job], dict(query='Y14'),
               rows=2, names=[job], query='Y14')
    with subtests.test('pages', action='parts'):
        joined('flatcam_gcode', 'parts', 'flatcam_gcode_parts', ('lines',), [job], dict(part='header'),
               rows=2, names=[job], part='header', count=500)

    for tool, action, native, key in (
            ('flatcam_project', 'list', 'project_list', 'projects'),
            ('flatcam_project', 'workflow_results', 'workflow_results', 'results'),
            ('flatcam_objects', 'selected', 'flatcam_get_selection', 'objects'),
            ('flatcam_cam', 'zones', 'flatcam_list_exclusion_zones', 'items'),
            ('flatcam_settings', 'cutters', 'flatcam_list_tools', 'tools'),
            ('flatcam_settings', 'machine_profiles', 'flatcam_list_machine_profiles', 'profiles'),
            ('flatcam_settings', 'preprocessors', 'flatcam_list_preprocessors', 'preprocessors'),
            ('flatcam_settings', 'preferences', 'flatcam_list_preferences', 'preferences'),
            ('flatcam_settings', 'options', 'flatcam_discover_options', 'options'),
            ('flatcam_settings', 'aperture_library', 'flatcam_list_aperture_library', 'apertures')):
        with subtests.test('pages', action=action):
            rows = 1 if action in ('list', 'cutters', 'aperture_library') else 2 if action != 'preferences' else 7
            most = dict(limit=100) if 'limit' in MenuRouter._properties(native) else {}
            joined(tool, action, native, (key,), rows=rows, **most)
    with subtests.test('pages', action='find_cutters'):
        joined('flatcam_settings', 'find_cutters', 'flatcam_find_tools', ('tools',), inner=dict(query='a'),
               rows=1, query='a', limit=100)
    with subtests.test('pages', action='object_zones'):
        joined('flatcam_cam', 'object_zones', 'flatcam_object_exclusion_zones', ('items',), ['top'],
               dict(plugin='isolation'), rows=2, names=['top'], plugin='isolation')
    with subtests.test('pages', action='find_in_document'):
        joined('flatcam_settings', 'find_in_document', 'flatcam_document_find', ('matches',), ['digits'],
               dict(query='7'), names=['digits'], query='7')

    for action, native, extra, named in (
            ('read_document', 'flatcam_document_read', dict(objects=['digits']), dict(name='digits')),
            ('preview_file', 'flatcam_document_preview', dict(args=dict(path=str(source))), dict(path=str(source)))):
        with subtests.test('a document counts characters', action=action):
            exercised.add(native)
            whole = call('flatcam_settings', action=action, **extra)
            assert whole['text'] == text and 'next_offset' not in whole
            found, offset = '', 0
            for _ in range(5):
                args = dict(extra.get('args', {}), offset=offset, limit=100)
                page = call('flatcam_settings', action=action, args=args,
                            **(dict(objects=extra['objects']) if 'objects' in extra else {}))
                found += page['text']
                if 'next_offset' not in page:
                    break
                offset = page['next_offset']
            assert found == text and offset == 200

    with subtests.test('each menu read is in the page table, or says why not'):
        natives = {native for group, data in Menu.GROUPS.items() if group != 'flatcam_shapes'
                   for native in data['actions'].values() if native and native not in Machine.TOOLS
                   and (native in READS
                        or (native in SERVICES and SERVICES[native].PERMISSIONS.get(native) == 'inspect'))}
        # they only need the permission to inspect, but they are no reads: they run steps or change the view
        not_reads = {'workflow_execute', 'workflow_validate', 'workflow_resume', 'workflow_replay',
                     'workflow_cancel', 'flatcam_view', 'flatcam_view_pcb_3d', 'flatcam_view_geometry_3d',
                     'flatcam_open_3d_area'}
        assert natives - not_reads - set(Menu.PAGES) - set(Menu.UNPAGED) == set()
        assert not set(Menu.PAGES) & set(Menu.UNPAGED)
        assert set(Menu.PAGES) - exercised == set()


def _sender(app, monkeypatch):
    """A G-code Sender that only notes a stop or a hold."""
    done = []
    monkeypatch.setattr(app, 'grbl_sender_tool', SimpleNamespace(
        action_allowed=lambda rule: None, on_stream_stop=lambda: done.append('stop'),
        _on_hold_button=lambda: done.append('hold')))
    return done


def _during_question(app, name):
    """The answer to a local question; a job of the user makes an object while the question is open."""
    def answer(*_args):
        loop = QtCore.QEventLoop()

        def user_job():
            app.app_obj.new_object('geometry', name, lambda obj, app_obj: None, plot=False, autoselected=False)
            loop.quit()

        QtCore.QTimer.singleShot(0, user_job)
        loop.exec()
        return True

    return answer


def _job_arrives(patch, app, *names):
    """While the next object of the call is added, worker jobs of the user end and their results arrive."""
    append = app.collection.append

    def made(*args, **kwargs):
        patch.setattr(app.collection, 'append', append)
        for name in names:
            job = threading.Thread(target=app.app_obj.new_object, args=('geometry', name, lambda obj, app_obj: None),
                                   kwargs=dict(plot=False, autoselected=False))
            job.start()
            job.join()
        QtWidgets.QApplication.processEvents()
        return append(*args, **kwargs)

    patch.setattr(app.collection, 'append', made)


def test_isolation_job_through_menu(real_app, menu_client, monkeypatch, tmp_path, subtests):  # noqa: F811
    from appCommon.machine_profile.profile import MachineProfile, save_profile
    from appCommon.machine_profile.records import CheckResult
    from appCommon.machine_profile.writer import FileGate
    from appObjects import CNCJobObject

    iso = menu_client('flatcam_cam', action='isolate', objects='top', args=dict(dia='0.2'))
    assert iso['status'] == 'ok' and 'generate' in iso['next'] and iso['created'][0] in iso['next']
    job = menu_client('flatcam_gcode', action='generate', objects=iso['created'], args=dict(cut_z=-0.05))
    assert real_app.collection.get_by_name(job['name']).kind == 'cncjob'

    with subtests.test('a job without a spindle speed says so'):
        assert 'spindle_rpm' in job['warning']
        fast = menu_client('flatcam_gcode', action='generate', objects=iso['created'],
                           args=dict(cut_z=-0.05, spindle_speed=10000))
        assert fast['status'] == 'ok' and 'warning' not in fast, fast
    with subtests.test('export is a next step only after a check without a confirmed violation'), \
            monkeypatch.context() as machine:
        def checked(profile, check):
            machine.setitem(real_app.options, 'global_machine_profile', profile)
            done = menu_client('flatcam_gcode', action='check', objects=job['name'])
            assert done['status'] == 'ok' and done['check'] == check, done
            return done.get('next', '')

        machine.setitem(real_app.options, 'global_machine_profiles_folder', str(tmp_path))
        for name, bed in (('large', 1000), ('small', 1)):
            save_profile(MachineProfile(name=name, bed_x=bed, bed_y=bed, z_travel=50, work_offset=(100, 100, -20)),
                         str(tmp_path))
        for profile in ('None', 'gone'):
            hint = checked(profile, 'not_checked')
            assert 'select a machine profile' in hint and 'gcode check' in hint and 'export' not in hint
            assert len(hint) <= 120 and job['name'] in hint
        # the start position of a generated job is unknown, so a part of it stays unverified
        hint = checked('large', 'partial')
        assert 'Tell the user' in hint and 'gcode export' in hint and job['name'] in hint
        assert checked('small', 'violations') == ''
        machine.setattr(CNCJobObject, '_profile_gate', lambda *args: FileGate(False, 'Correction refused.'))
        assert checked('large', 'not_checked') == ''
        machine.setattr(CNCJobObject, '_profile_gate', lambda *args: FileGate(result=CheckResult()))
        assert 'gcode export' in checked('large', 'checked')
    with subtests.test('a workflow in the menu form'):
        steps = [dict(tool='flatcam_cam', action='isolate', objects='top', args=dict(dia=0.3)),
                 dict(tool='flatcam_gcode', action='generate', objects='top_iso_1')]
        done = menu_client('flatcam_project', action='run_workflow', args=dict(steps=steps))
        assert done['status'] == 'ok' and done['created'][0] == 'top_iso_1', done
        assert real_app.collection.get_by_name(done['created'][1]).kind == 'cncjob'
        bad = menu_client('flatcam_project', action='check_workflow',
                          args=dict(steps=[dict(action='isolate', objects='top', args=dict(dia='x'))]))
        assert bad['code'] == 'invalid_arguments' and bad['message'].startswith('Step 0: dia'), bad
    with subtests.test('the action of another tool'):
        wrong = menu_client('flatcam_gcode', action='clear_copper', objects='top')
        assert wrong['message'] == 'clear_copper is an action of flatcam_cam.', wrong
    with subtests.test('open contours and duplicates without an editor'):
        real_app.app_obj.new_geometry_object('path')
        obj = real_app.collection.get_by_name('path')
        line = LineString([(0, 0), (5, 5)])
        obj.tools[1]['solid_geometry'] = [line, line]
        found = menu_client('flatcam_shapes', action='check_shapes', objects='path')
        assert found['status'] == 'ok' and found['issues']['open'] == 2 and found['issues']['duplicate'], found
        assert real_app.call_source == 'app'

    with subtests.test('a stop beside a running workflow'), monkeypatch.context() as sender:
        done = _sender(real_app, sender)
        connection = menu_client.connection
        steps = [dict(action='isolate', objects='top', args=dict(dia=0.4)),
                 dict(action='isolate', objects='top', args=dict(dia=0.6))]
        assert connection.call('flatcam_project', dict(action='run_workflow', args=dict(steps=steps))) is None
        stop = connection.call('flatcam_machine', dict(action='stop'))
        assert stop['status'] == 'ok' and 'created' not in stop and done == ['stop'], stop
        result = None
        for _ in range(500):
            result = connection.progress()
            if result is not None:
                break
            QTest.qWait(10)
        assert result['status'] == 'ok' and len(result['created']) == 2, result
    menu_client('flatcam_cam', action='isolate', objects='top', args=dict(dia=0.5, outnames=['ring']))
    for label, steps in (
            ('a workflow step', [dict(action='generate', objects='ring', args=dict(cut_z=-0.002, units='in'))]),
            ('a value', [dict(action='generate', objects='ring', args=dict(cut_z='-0.002 in'))])):
        with subtests.test('inch cut depth', where=label):
            done = menu_client('flatcam_project', action='run_workflow', args=dict(steps=steps))
            assert done['status'] == 'ok', done
            job = real_app.collection.get_by_name(done['created'][0])
            assert job.z_cut == pytest.approx(-0.0508, abs=1e-6)
    with subtests.test('an unknown key in a workflow step'):
        for step in (dict(action='isolate', objects='top', bogus=1),
                     dict(action='isolate', objects='top', args=dict(bogus=1)),
                     dict(action='add_path', objects='ring', args=dict(points=[[0, 0], [1, 1]], bogus=1))):
            bad = menu_client('flatcam_project', action='check_workflow', args=dict(steps=[step]))
            assert bad['code'] == 'invalid_arguments' and 'bogus' in bad['message'], bad


def test_menu_repairs_and_defaults(real_app, menu_client, monkeypatch, tmp_path, request, subtests):  # noqa: F811
    monkeypatch.setitem(real_app.options, 'tools_iso_tooldia', '0.1, 0.3')
    first = menu_client('flatcam_cam', action='isolate', objects='top')
    assert first['status'] == 'ok' and first['used'] == {'dia': [0.1, 0.3]}, first
    second = menu_client('flatcam_cam', action='isolate', objects=['top'])
    assert second['status'] == 'ok' and not set(second['created']) & set(first['created']), second

    unknown = menu_client('flatcam_cam', action='isolate', objects='top', args=dict(passs=2))
    assert unknown['code'] == 'invalid_arguments' and unknown['use'].startswith('isolate('), unknown

    for text in ('0,2', '0.2 mm'):
        with subtests.test('a number as text', text=text):
            done = menu_client('flatcam_cam', action='isolate', objects='top', args=dict(dia=text))
            assert done['status'] == 'ok' and 'used' not in done, done

    with subtests.test('a machine argument is not repaired'):
        jog = menu_client('flatcam_machine', action='jog', args=dict(direction='xplus', step_mm='5'))
        assert jog['status'] == 'error' and 'step_mm' in jog['message'], jog

    top = real_app.collection.get_by_name('top')

    def moved(**args):
        before = top.bounds()
        done = menu_client('flatcam_objects', action='move', objects='top', args=args)
        assert done['status'] == 'ok', done
        return [now - then for now, then in zip(top.bounds()[:2], before[:2])]

    with subtests.test('a unit applies only to its value'):
        assert moved(dx='1 in', dy=5) == pytest.approx([25.4, 5])
        assert moved(dx='2 mm', dy=1, units='in') == pytest.approx([2, 25.4])

        def values(name, **args):
            return MenuRouter.normalize(menu_client.connection, name, 'top', args)

        assert values('cutout', margin='0.05 in', gapsize=3)['settings'] == dict(margin=1.27, gapsize=3, dia=2.4)
        dia = values('isolate', dia=['5 mil', '200um', '+0.2', ' .2', '2e-1 mm'])['settings']['dia']
        assert dia == [0.127, 0.2, 0.2, 0.2, 0.2]
        assert values('generate', feedrate_xy='10 in/min')['parameters'] == dict(feedrate_xy=254)
        assert values('etch_compensate', thickness='0.035 mm')['settings']['thickness'] == 35

    for name, args, key in (
            ('rotate', dict(angle='90 mm'), 'angle'), ('isolate', dict(overlap='10 mm'), 'overlap'),
            ('isolate', dict(passes='2 mm'), 'passes'), ('isolate', dict(dia='1/32 in'), 'dia'),
            ('isolate', dict(dia='1,234'), 'dia'), ('isolate', dict(dia='1.234,5'), 'dia'),
            ('isolate', dict(dia='0.2 cm'), 'dia'), ('generate', dict(feedrate_xy='100 mm'), 'feedrate_xy'),
            ('isolate', dict(dia=-1), 'dia[0]: must be more than 0.'),
            ('isolate', dict(bogus=1), 'bogus'), ('isolate', dict(settings=dict(bogus=1)), 'bogus'),
            ('isolate', dict(units='cm'), 'units')):
        with subtests.test('a refused value', args=args):
            count = len(real_app.collection.get_list())
            tool = 'flatcam_objects' if name == 'rotate' else 'flatcam_gcode' if name == 'generate' else 'flatcam_cam'
            bad = menu_client(tool, action=name, objects='top', args=args)
            assert bad['code'] == 'invalid_arguments' and key in bad['message'], bad
            assert len(real_app.collection.get_list()) == count
    with subtests.test('an unclear number gets an example'):
        bad = menu_client('flatcam_cam', action='isolate', objects='top', args=dict(dia='thin'))
        assert 'for example 0.2' in bad['message'], bad

    for tool, args in (
            ('flatcam_status', dict(bogus=1)), ('flatcam_help', dict(actions=['move'], bogus=1)),
            ('flatcam_cam', dict(action='isolate', objects='top', bogus=1)),
            ('flatcam_objects', dict(action='undo', bogus=1)),
            ('flatcam_shapes', dict(action='find', objects='top', args=dict(bogus=1))),
            ('flatcam_shapes', dict(action='steps', objects='top', args=dict(steps=[dict(action='find')], bogus=1))),
            ('flatcam_shapes', dict(action='steps', objects='top', args=dict(steps=[dict(action='find', bogus=1)]))),
            ('flatcam_shapes', dict(action='steps', objects='top',
                                    args=dict(steps=[dict(action='find', args=dict(bogus=1))])))):
        with subtests.test('an unknown key', tool=tool, args=args):
            bad = menu_client(tool, **args)
            assert bad['status'] == 'error' and 'bogus' in bad['message'], bad

    with subtests.test('an Excellon without holes is not exported'):
        def empty(obj, app_obj):
            obj.tools = {}

        real_app.app_obj.new_object('excellon', 'no holes', empty, plot=False, autoselected=False)
        said = []
        real_app.inform.connect(said.append)
        try:
            target = str(real_app.data_path) + '/no_holes.drl'
            assert real_app.f_handlers.export_excellon('no holes', target, use_thread=False) == 'fail'
        finally:
            real_app.inform.disconnect(said.append)
        assert any('no holes to export' in text for text in said) and not os.path.exists(target), said

    for args, key in ((dict(dia=0.2, tooldia=0.3), 'dia'), (dict(dia=0.2, diameter=0.3), 'diameter'),
                      (dict(diameter=0.2, settings=dict(dia=0.3)), 'dia')):
        with subtests.test('given twice', args=args):
            bad = menu_client('flatcam_cam', action='isolate', objects='top', args=args)
            assert bad['message'] == '%s: given twice.' % key, bad
    with subtests.test('given twice', args='offset and dx'):
        bad = menu_client('flatcam_objects', action='move', objects='top', args=dict(offset=[1, 1], dx=1))
        assert bad['message'] == 'offset: given twice.', bad

    for action, args, start in (
            ('delete', dict(refs=5), 'refs: expected'), ('delete', dict(ref=5), 'ref: expected'),
            ('move', dict(ref='zz', offset=[1]), 'offset:'), ('add_pad', dict(at=[1], dia=1), 'at:'),
            ('add_pad', dict(at=[1, 'z'], dia=1), 'at:'), ('add_pad', dict(at=[1, 1], dia=-1), 'dia:'),
            ('add_pad', dict(at=[1, 1], position=[1, 1], dia=1), 'at: given twice.'),
            ('add_pad', dict(position=[1], diameter=1), 'position:'),
            ('scale', dict(ref='zz', factor=2), 'Shape zz does not exist now.'),
            ('find', dict(area=[1]), 'area:'), ('find', dict(at=[1]), 'at:'),
            ('steps', dict(steps=[dict(action='add_pad', args=dict(at=[1], dia=1))]), 'Step 0: at:')):
        with subtests.test('a shape error names what the client sent', action=action, args=args):
            bad = menu_client('flatcam_shapes', action=action, objects='top', args=args)
            assert bad['status'] == 'error' and bad['message'].startswith(start), bad
    with subtests.test('a shape error of a workflow names what the client sent'):
        step = dict(tool='flatcam_shapes', action='add_pad', objects='top', args=dict(at=[1], dia=1))
        bad = menu_client('flatcam_project', action='check_workflow', args=dict(steps=[step]))
        assert 'at: ' in bad['message'] and 'position' not in bad['message'], bad

    def then(made_by, objects, shape='add_path', run=False):
        args = dict(points=[[1, 1], [2, 2]], **(dict(width=0.2) if shape == 'add_track' else {}))
        steps = [made_by, dict(tool='flatcam_shapes', action=shape, objects=objects, args=args)]
        return menu_client('flatcam_project', action='run_workflow' if run else 'check_workflow',
                           args=dict(steps=steps))

    def step(action, objects=None, tool='flatcam_objects', **args):
        return dict(tool=tool, action=action, args=args, **({'objects': objects} if objects else {}))

    array = dict(rows=1, columns=3, x_pitch=60, y_pitch=0, units='mm')
    for made_by, name in ((step('copy', 'top'), 'top_copy'), (step('array', 'top', **array), 'top_copy_2')):
        with subtests.test('a shape step on a copy', name=name):
            done = then(made_by, name, 'add_track', run=True)
            assert done['status'] == 'ok' and real_app.collection.get_by_name(name) is not None, done

    for made_by, name, shape in (
            (step('rename', 'top_copy', new_names=['renamed']), 'renamed', 'add_track'),
            (step('create', name='drawn', kind='geometry', units='mm'), 'drawn', 'add_path'),
            (step('merge', ['top', 'top_copy'], outname='both'), 'both', 'add_track'),
            (step('combine', 'top', 'flatcam_cam', operation='union', outname='joined'), 'joined', 'add_path'),
            (step('convert', ['top', 'top_copy'], outname='turned', kind='geometry'), 'turned_2', 'add_path')):
        with subtests.test('a shape step on a name that the step gives', name=name):
            done = then(made_by, name, shape)
            assert done['status'] == 'ok', done

    split = step('split', 'top', outname='piece')
    several = step('isolate', 'top', 'flatcam_cam', dia=[0.1], passes=2, combine=False, outnames=['rings'])
    for made_by, name in (
            (split, 'piece'), (split, 'piece_3'), (several, 'rings_iso2'),
            (step('import', tool='flatcam_project', path='C:\\pcb\\board.gbr'), 'board.gbr'),
            (step('copy', selected=True), 'top_copy_7')):
        with subtests.test('a name that is not known before the run', name=name):
            bad = then(made_by, name)
            assert bad['message'].startswith("Step 1: objects: '%s' is made by an earlier step" % name), bad

    huge = dict(array, rows=10 ** 9, columns=10 ** 9, y_pitch=1)
    for made_by, name in (
            (step('copy', 'top'), 'nothing'), (step('copy', 'top'), 'top_copy_77'), (split, 'piece_x'),
            (step('array', 'top', **huge), 'nothing'),
            (step('convert', ['top', 'top_copy'], outname='turned', kind='geometry'), 'turned'),
            (step('array', 'top', **array), 'top_copy_9')):
        with subtests.test('a name that no step makes', name=name, action=made_by['action']):
            bad = then(made_by, name)
            assert bad['message'].startswith("Step 1: objects: no object has the name '%s'." % name), bad

    with subtests.test('a target that is a list'):
        bad = menu_client('flatcam_gcode', action='feeds_speeds', args=dict(target=['feed']))
        assert bad['code'] == 'invalid_arguments' and bad['message'].startswith('target:'), bad

    long = 'q' * 100000
    for tool, args in (
            ('flatcam_cam', dict(action=long)), ('flatcam_help', dict(actions=[long])),
            ('flatcam_help', dict(actions=['move'], **{long: 1})), ('flatcam_status', {long: 1}),
            ('flatcam_cam', dict(action='isolate', objects=long)),
            ('flatcam_cam', dict(action='isolate', objects='top', args={long: 1})),
            ('flatcam_cam', dict(action='isolate', objects='top', args={long: 1}, **{long: 2})),
            ('flatcam_objects', dict(action='undo', args={long: 1})),
            ('flatcam_shapes', dict(action='find', objects=long)),
            ('flatcam_shapes', dict(action='delete', objects='top', args=dict(ref=long))),
            ('flatcam_shapes', dict(action='steps', objects='top', args=dict(steps=[dict(action=long)]))),
            ('flatcam_project', dict(action='check_workflow', args=dict(steps=[dict(action=long)]))),
            ('flatcam_project', dict(action='check_workflow', args=dict(steps=[
                dict(tool='flatcam_shapes', action='delete', objects=long)])))):
        with subtests.test('a long input is not echoed', tool=tool, args=str(args)[:80]):
            bad = menu_client(tool, **args)
            assert len(json.dumps(bad)) < 1000, len(json.dumps(bad))

    for profile, expected in (('menu', Menu.INSTRUCTIONS), ('full', None)):
        with subtests.test('instructions at initialize', profile=profile), monkeypatch.context() as server:
            server.setattr(real_app.automation, 'mcp_profile', profile, raising=False)
            sent = []
            Server.dispatch(SimpleNamespace(
                initialized=False, transport='http', client=menu_client.connection, identity=SimpleNamespace(
                    emit=lambda name: None), send=lambda key, **response: sent.append(response)),
                dict(method='initialize', id=1, params=dict(clientInfo=dict(name='test'))))
            assert sent[0]['result'].get('instructions') == expected

    def number_fields(schema, path=(), depth=0):
        """(path, list depth) of each number that the schema can hold."""
        if 'properties' in schema:
            for key, inner in schema['properties'].items():
                yield from number_fields(inner, path + (key,), 0)
        elif schema.get('type') == 'array' and isinstance(schema.get('items'), dict):
            yield from number_fields(schema['items'], path, depth + 1)
        elif schema.get('type') == 'number':
            yield path, depth

    def nested(path, depth, value):
        for _ in range(depth):
            value = [value]
        for key in reversed(path):
            value = {key: value}
        return value

    def number_at(value, path):
        for key in path:
            value = value[key]
        while isinstance(value, list):
            value = value[0]
        return value

    converted = (25.4, 645.16)
    plain = {'area_cm2', 'density', 'volume_ml'}
    for tool, group in Menu.GROUPS.items():
        for action, native in group['actions'].items():
            if not native:
                continue
            schema = MenuRouter.native_tool(native)['inputSchema']
            fields = list(number_fields(schema))
            # each number alone; without 'units' in the native tool also all in 1 call
            calls = [[field] for field in fields]
            if 'units' not in schema['properties'] and len(fields) > 1:
                calls.append(fields)
            for call_fields in calls:
                args = dict(units='in')
                for path, depth in call_fields:
                    given = nested(path, depth, 1)
                    for key, value in given.items():
                        if isinstance(value, dict):
                            args.setdefault(key, {}).update(value)
                        else:
                            args[key] = value
                with subtests.test('a length in inch', action=action, fields=[path for path, _ in call_fields]):
                    try:
                        out = MenuRouter.normalize(menu_client.connection, '%s.%s' % (tool, action), None, args)
                    except MenuRouter.ArgumentError:
                        continue
                    if str(out.get('units', '')).lower() != 'in':
                        for path, _depth in call_fields:
                            assert path[-1] in plain or number_at(out, path) in converted, out

    real_app.app_obj.new_object('excellon', 'drills_u', lambda obj, app_obj: setattr(obj, 'tools', {}),
                                plot=False, autoselected=False)
    names = dict(gerber='top', geometry=first['created'][0], excellon='drills_u')
    plain = {'angle', 'start', 'stop', 'start_angle', 'end_angle', 'xfactor', 'yfactor', 'factor', 'size', 'overlap',
             'size_percent', 'position_percent'}
    for action, kinds in Menu.SHAPE_OPS.items():
        for kind, ops in kinds.items():
            for path, depth in number_fields(MenuRouter._shape_schema(kind, ops[0])):
                with subtests.test('a shape length in inch', action=action, kind=kind, path=path):
                    step = dict(action=action, args=dict(nested(path, depth, 1), units='in'))
                    try:
                        out = MenuRouter.normalize(menu_client.connection, 'flatcam_shapes.steps', names[kind],
                                                   dict(units='mm', steps=[step]))
                    except MenuRouter.ArgumentError:
                        continue
                    params = out['operations'][0]['params']
                    key = path[0] if path[0] in params else 'position'
                    assert path[-1] in plain or number_at(params, (key,) + path[1:]) in converted, params

    def normal(name, objects=None, **args):
        return MenuRouter.normalize(menu_client.connection, name, objects, args)

    with subtests.test('units for a tool that takes none'):
        assert normal('find_cutters', units='in', diameter=0.01)['diameter'] == 0.254
        check = normal('milled_check', units='in', min_width=0.01, margin=0.004, sliver_area=0.01)
        assert [check[key] for key in ('min_width', 'margin', 'sliver_area')] == [0.254, 0.1016, 6.4516]
        assert normal('generate', 'top', units='in', cut_z=-0.1)['parameters'] == dict(cut_z=-2.54)
        assert normal('plating', growth='20 um', units='mm')['growth'] == 20
        with pytest.raises(MenuRouter.ArgumentError, match='^growth: '):
            normal('plating', growth=20, units='mm')
        assert normal('jog', direction='xplus', step_mm='0.1 in') == dict(direction='xplus', step_mm=2.54)
        assert normal('jog', direction='xplus', step_mm=1, units='mm') == dict(direction='xplus', step_mm=1)
        with pytest.raises(MenuRouter.ArgumentError, match='^step_mm: '):
            normal('jog', direction='xplus', step_mm=1, units='in')

    with subtests.test('objects in different units'), monkeypatch.context() as mixed:
        mixed.setattr(real_app.collection.get_by_name(second['created'][0]), 'units', 'IN')
        both = [first['created'][0], second['created'][0]]
        with pytest.raises(MenuRouter.ArgumentError, match='^units: '):
            normal('generate', both, units='mm', cut_z=-0.1)
        assert normal('generate', both, cut_z=-0.1)['parameters'] == dict(cut_z=-0.1)

    with subtests.test('a step that names the object which exists already'):
        base = first['created'][0]
        steps = [dict(tool='flatcam_cam', action='isolate', objects='top'),
                 dict(tool='flatcam_shapes', action='add_path', objects=base, args=dict(points=[[1, 1], [2, 2]]))]
        bad = menu_client('flatcam_project', action='check_workflow', args=dict(steps=steps))
        assert bad['status'] == 'error' and bad['message'].startswith("Step 1: objects: '%s' exists" % base), bad

    for tool, action, args, start in (
            ('flatcam_cam', 'paint', dict(dia='abc'), 'dia:'),
            ('flatcam_cam', 'paint', dict(diameter='abc'), 'diameter:'),
            ('flatcam_cam', 'follow', dict(diameter='2 mm/min'), 'diameter:'),
            ('flatcam_objects', 'move', dict(offset=['a', 1]), 'offset:'),
            ('flatcam_objects', 'move', dict(offset=[1]), 'offset: expected 2 numbers'),
            ('flatcam_objects', 'center_at', dict(point=['a', 1]), 'point:'),
            ('flatcam_objects', 'scale', dict(factor='x'), 'factor:'),
            ('flatcam_objects', 'scale', dict(factor=0), 'factor:'),
            ('flatcam_gcode', 'generate', dict(dia='1 mm/min'), 'dia:'),
            ('flatcam_gcode', 'read', dict(limit=-1), 'limit:'),
            ('flatcam_project', 'import', dict(file=5), 'file:')):
        with subtests.test('an error names what the client sent', action=action, args=args):
            objects = None if action == 'import' else 'top'
            bad = menu_client(tool, action=action, objects=objects, args=args)
            assert bad['status'] == 'error' and bad['message'].startswith(start), bad
    with subtests.test('a workflow error names what the client sent'):
        step = dict(tool='flatcam_cam', action='paint', objects='top', args=dict(dia='abc'))
        bad = menu_client('flatcam_project', action='check_workflow', args=dict(steps=[step]))
        assert bad['message'].startswith('Step 0: dia:'), bad

    with monkeypatch.context() as sender:
        done = _sender(real_app, sender)
        for args in (dict(action='stop', args=dict(reason='x')), dict(action='stop', reason='x'),
                     dict(action='stop', objects=['top']), dict(action='stop', objects=5),
                     dict(action='stop', args=None), dict(action='stop', args=''), dict(action='stop', args=[]),
                     dict(action=' STOP '), dict(action='emergency_stop'), dict(action='Emergency Stop'),
                     dict(action='stop', args='x' * 100000), dict(action='hold', args=7), dict(action='Hold'),
                     dict(action='pause', args=dict(job=1))):
            with subtests.test('stop and hold pass every input', args=str(args)[:60]):
                del done[:]
                result = menu_client('flatcam_machine', **args)
                word = 'stop' if 'stop' in args['action'].lower() else 'hold'
                assert result['status'] == 'ok' and done == [word], result
        for args, word in (
                (dict(args=dict(action='stop')), 'stop'), (dict(action=['stop']), 'stop'),
                (dict(action='["hold"]'), 'hold'), (dict(args='{"action": "hold"}'), 'hold'),
                (dict(action=dict(action='stop'), bogus=1), 'stop'), (dict(action=None, args=dict(action='Stop')), 'stop'),
                (dict(action='machine', args=dict(command='stop')), 'stop'), (dict(args='stop'), 'stop')):
            with subtests.test('a stop in a wrong form', args=args):
                del done[:]
                result = menu_client('flatcam_machine', **args)
                assert result['status'] == 'ok' and done == [word], result
        for args in (dict(action='jog', args=dict(action='stop', direction='xplus', step_mm=1)),
                     dict(action='status', args=dict(action='stop')), dict(action=['stop', 'start']),
                     dict(args=dict(action='start', name='stop')), dict(action='flatcam_machine_resume', args='stop')):
            with subtests.test('another action is no stop', args=args):
                del done[:]
                menu_client('flatcam_machine', **args)
                assert 'stop' not in done and 'hold' not in done, done

    for tool, args in (('flatcam_status', {}), ('flatcam_cam', dict(action='isolate', objects='nope')),
                       ('flatcam_shapes', dict(action='find', objects='nope')),
                       ('flatcam_objects', dict(action='undo'))):
        with subtests.test('no names without Inspection', tool=tool), monkeypatch.context() as blind:
            blind.setitem(real_app.automation.permissions, 'inspect', False)
            with pytest.raises(PermissionError) as caught:
                menu_client(tool, **args)
            assert 'Inspection' in str(caught.value) and 'top' not in str(caught.value)

    def project(action, **args):
        done = menu_client('flatcam_project', action=action, args=args)
        assert done['status'] == 'ok', done
        return done

    def made(*steps, action='run_workflow'):
        """The tool diameters of the objects that the workflow makes, in the units of the project."""
        project(action, **({'steps': list(steps)} if steps else {}))
        return [tool['tooldia'] for name in project('workflow_results')['results'][-1]['created']
                for tool in real_app.collection.get_by_name(name).tools.values()]

    def switch(units):
        return dict(tool='flatcam_project', action='units', args=dict(units=units))

    def isolate(dia):
        return dict(tool='flatcam_cam', action='isolate', objects='top', args=dict(dia=dia))

    request.getfixturevalue('dialogs')  # the user agrees to the conversion, the save and the open
    saved = str(tmp_path / 'metric.FlatPrj')
    project('units', units='MM')
    project('save_as', path=saved)
    for dia, expected in ((0.008, 0.008), ('0.2 mm', 0.2 / 25.4)):
        with subtests.test('a workflow step after mm to inch', dia=dia):
            project('units', units='MM')
            assert made(switch('IN'), isolate(dia)) == pytest.approx([expected])
    with subtests.test('a workflow step after inch to mm'):
        project('units', units='IN')
        assert made(switch('MM'), isolate(0.2)) == pytest.approx([0.2])
    with subtests.test('a workflow step after a project in other units is opened'):
        project('units', units='IN')
        opening = dict(tool='flatcam_project', action='open', args=dict(path=saved))
        assert made(opening, isolate(0.2)) == pytest.approx([0.2])
    with subtests.test('a replay after the units changed'):
        project('units', units='MM')
        before = set(real_app.collection.get_names())
        assert made(isolate(0.2)) == pytest.approx([0.2])
        names = sorted(set(real_app.collection.get_names()) - before)
        assert menu_client('flatcam_objects', action='delete', objects=names)['status'] == 'ok'
        project('units', units='IN')
        assert made(action='replay_workflow') == pytest.approx([0.2])
    project('units', units='MM')  # the app is used by the next tests


def test_shape_actions_and_undo(real_app, menu_client, monkeypatch, subtests):  # noqa: F811
    app = real_app

    def shape(action, **args):
        return menu_client('flatcam_shapes', action=action, objects='top', args=args)

    def undo(action='undo'):
        return menu_client('flatcam_objects', action=action)

    def total():
        return len(shape('find')['shapes'])

    start = total()
    assert shape('add_track', points=[[1, 2.5], [9, 2.5]], width='0.3')['status'] == 'ok'
    gone = shape('delete', at=[5, 2.5])
    assert gone['changed'] and gone['removed'] == 1 and 'total' not in gone
    assert total() == start
    assert undo()['status'] == 'ok' and total() == start + 1
    assert undo('redo')['status'] == 'ok' and total() == start

    with subtests.test('a point on two shapes'):
        shape('add_track', points=[[1, 2.5], [9, 2.5]], width=0.3)
        shape('add_track', points=[[5, 1], [5, 4]], width=0.3)
        before = total()
        found = shape('delete', at=[5, 2.5])
        assert found['code'] == 'ambiguous' and len({row['ref'] for row in found['shapes']}) == 2, found
        assert total() == before

    with subtests.test('a change of the user stays'):
        app.app_obj.new_geometry_object('mine')
        app.object_ops.delete_objects_now([app.collection.get_by_name('mine')])
        refused = undo()
        assert refused['message'] == 'The last change is from the user. Ask the user to undo it.', refused
        assert app.collection.get_by_name('mine') is None
        app.history.clear()

    with subtests.test('the units of a step, and a unit at a value'):
        app.history.clear()
        steps = [dict(action='add_track', args=dict(points=[[0, 1], [0.1, 1]], width=0.01, units='in')),
                 dict(action='add_track', args=dict(points=[[0, 4], ['0.1 in', 4]], width='10 mil'))]
        assert menu_client('flatcam_shapes', action='steps', objects='top', args=dict(steps=steps))['status'] == 'ok'
        for y in (25.4, 4):
            row = shape('find', at=[2.54, y])['shapes'][0]
            assert row['size'] == pytest.approx([2.794, 0.254], abs=1e-3), row

    with subtests.test('a blocked permission'), monkeypatch.context() as blocked:
        blocked.setitem(app.automation.permissions, 'remove_shape', False)
        before = total()
        ref = shape('find')['shapes'][0]['ref']
        with pytest.raises(PermissionError, match='Automation'):
            shape('delete', ref=ref)
        steps = [dict(tool='flatcam_shapes', action='delete', objects='top', args=dict(ref=ref))]
        with pytest.raises(PermissionError, match='Automation'):
            menu_client('flatcam_project', action='run_workflow', args=dict(steps=steps))
        assert total() == before

    with subtests.test('while the user edits'), monkeypatch.context() as sender:
        done = _sender(app, sender)
        menu_client('flatcam_select_object', name='top')
        try:
            _open_editor(app)
            with pytest.raises(ValueError) as caught:
                shape('add_track', points=[[0, 0], [1, 1]], width=0.3)
            assert _code(app, caught.value) == 'user_editing'
            assert menu_client('flatcam_machine', action='stop', args=None)['status'] == 'ok' and done == ['stop']
        finally:
            _close_editor(app)

    with subtests.test('a step of the user while a question is open'), monkeypatch.context() as asked:
        app.app_obj.new_geometry_object('old')
        app.collection.set_active('old')
        app.history.clear()
        users = 'of the user'
        path = str(app.data_path) + '/asked.gbr'
        with open(path, 'w') as stream:
            stream.write(_BOARD)
        job_arrives = _during_question(app, users)

        def question(*_args):
            job_arrives()
            # an import refuses a changed selection
            app.collection.set_all_inactive()
            app.collection.set_active('old')
            return True

        asked.setattr(Files, '_confirm', question)
        done = menu_client('flatcam_project', action='import', args=dict(path=path))
        assert done['status'] == 'ok' and users not in str(done), done
        assert undo()['status'] == 'ok'
        assert app.collection.get_by_name(users) is not None
        assert app.collection.get_by_name('old') is not None

    for case in ('a taken name and 2 objects', 'a workflow', 'an import'):
        with subtests.test('a result of a user job arrives during a call', case=case), \
                monkeypatch.context() as job:
            app.history.clear()
            users = 'users %s' % case
            if case == 'a taken name and 2 objects':
                users = 'taken'
                _job_arrives(job, app, users)
                done = menu_client('flatcam_cam', action='isolate', objects='top',
                                   args=dict(dia=[0.2, 0.3], combine=False, outnames=[users]))
                count = 2
            elif case == 'a workflow':
                _job_arrives(job, app, users)
                done = menu_client('flatcam_project', action='run_workflow', args=dict(steps=[
                    dict(action='isolate', objects='top', args=dict(dia=0.4)),
                    dict(action='isolate', objects='top', args=dict(dia=0.6))]))
                count = 2
            else:
                path = str(app.data_path) + '/job.gbr'
                with open(path, 'w') as stream:
                    stream.write(_BOARD)
                job.setattr(Files, '_confirm', lambda *_args: True)
                _job_arrives(job, app, users)
                done = menu_client('flatcam_project', action='import', args=dict(path=path))
                count = 1
            theirs = [o for o in app.collection.get_list() if o.obj_options['name'].startswith(users)
                      and o.kind == 'geometry' and not o.solid_geometry]
            assert done['status'] == 'ok' and len(theirs) == 1, done
            theirs = theirs[0].obj_options['name']
            assert len(done['created']) == count and theirs not in done['created'], done
            assert all(app.collection.get_by_name(name) is not None for name in done['created']), done
            if case == 'a workflow':
                rows = menu_client.connection.call('workflow_results', {})['results']
                assert [name for row in rows for name in row['created']] == done['created'], rows
            assert "'%s'" % theirs not in str(done) and theirs not in done.get('next', '').split(), done
            for _ in range(count):
                if not any(app.collection.get_by_name(name) for name in done['created']):
                    break
                assert undo()['status'] == 'ok'
            assert not any(app.collection.get_by_name(name) for name in done['created'])
            assert app.collection.get_by_name(theirs) is not None

    with subtests.test('the user acts while a clearing call pumps the events'):
        app.app_obj.new_geometry_object('victim')
        app.history.clear()

        def user():
            victim = app.collection.get_by_name('victim')
            app.history.record_delete('user delete', [victim])
            app.object_ops.delete_objects_now([victim])
            app.app_obj.new_geometry_object('users_result')

        QtCore.QTimer.singleShot(0, user)
        done = menu_client('flatcam_cam', action='clear_copper', objects='top', args=dict(tooldia=[1.0]))
        made = done['created']
        assert done['status'] == 'ok' and len(made) == 1, done
        assert 'users_result' not in made and 'users_result' not in done.get('next', ''), done
        assert undo()['status'] == 'ok'
        names = app.collection.get_names()
        assert made[0] not in names and 'users_result' in names and 'victim' not in names, names
        assert app.history.undo() and 'users_result' not in app.collection.get_names()
        assert app.history.undo() and 'victim' in app.collection.get_names()

    with subtests.test('a workflow step on an object of an earlier step'):
        steps = [dict(tool='flatcam_cam', action='isolate', objects='top', args=dict(outnames=['new_iso'])),
                 dict(tool='flatcam_shapes', action='add_path', objects='new_iso',
                      args=dict(points=[[1, 1], [2, 2]]))]
        checked = menu_client('flatcam_project', action='check_workflow', args=dict(steps=steps))
        assert checked['status'] == 'ok', checked
        done = menu_client('flatcam_project', action='run_workflow', args=dict(steps=steps))
        assert done['status'] == 'ok' and app.collection.get_by_name('new_iso') is not None, done
        early = menu_client('flatcam_project', action='check_workflow', args=dict(steps=[
            dict(steps[1], objects='later'), dict(steps[0], args=dict(outnames=['later']))]))
        assert early['message'].startswith("Step 0: objects: no object has the name 'later'."), early
        unknown = menu_client('flatcam_project', action='check_workflow', args=dict(steps=[
            dict(tool='flatcam_cam', action='invert', objects='top', args=dict(outname='flipped', margin=1)),
            dict(steps[1], objects='flipped')]))
        assert unknown['message'].startswith("Step 1: objects: 'flipped' is made by an earlier step"), unknown

    with subtests.test('a workflow shape step on an imported layer'), monkeypatch.context() as asked:
        asked.setattr(Files, '_confirm', lambda *_args: True)
        folder = str(app.data_path) + '/layers'
        os.mkdir(folder)
        with open(folder + '/layer.gbr', 'w') as stream:
            stream.write(_BOARD)

        def steps_on(name):
            return [dict(action='import_folder', args=dict(path=folder)),
                    dict(tool='flatcam_shapes', action='add_region', objects=name,
                         args=dict(points=[[1, 1], [4, 1], [4, 4], [1, 1]]))]

        checked = menu_client('flatcam_project', action='check_workflow', args=dict(steps=steps_on('layer.gbr')))
        assert checked['status'] == 'ok', checked
        done = menu_client('flatcam_project', action='run_workflow', args=dict(steps=steps_on('layer.gbr')))
        assert done['status'] == 'ok' and done['completed'] == 2, str(done)
        wrong = menu_client('flatcam_project', action='run_workflow', args=dict(steps=steps_on('nothing')))
        assert wrong['status'] == 'error' and wrong['failed_step'] == 1, wrong
        assert "no object has the name 'nothing'" in wrong['message'] and 'layer.gbr' in wrong['message'], wrong

    with subtests.test('redo needs the permission of the change'):
        app.app_obj.new_geometry_object('gone')
        app.history.clear()
        assert menu_client('flatcam_objects', action='delete', objects='gone')['status'] == 'ok'
        assert undo()['status'] == 'ok' and app.collection.get_by_name('gone') is not None
        app.automation.permissions['delete_object'] = False
        with pytest.raises(PermissionError):
            undo('redo')
        assert app.collection.get_by_name('gone') is not None
        app.automation.permissions['delete_object'] = True
        assert undo('redo')['status'] == 'ok' and app.collection.get_by_name('gone') is None


def test_menu_examples_are_valid(real_app, menu_client, subtests):  # noqa: F811
    for name in ('outline', 'bottom', 'old', 'top_iso'):
        _gerber(real_app, name, _BOARD)

    def drills(obj, app_obj):
        obj.tools = {1: dict(tooldia=0.8, drills=[Point(1, 1)], slots=[], data={}, solid_geometry=[])}
        obj.create_geometry()

    real_app.app_obj.new_object('excellon', 'holes', drills, plot=False, autoselected=False)
    decoder = json.JSONDecoder()
    checked = 0
    for tool in Menu.catalog():
        for match in re.finditer(r'\{"action"', tool['description']):
            example = decoder.raw_decode(tool['description'], match.start())[0]
            native = Menu.GROUPS[tool['name']]['actions'][example['action']]
            if native is None and tool['name'] != 'flatcam_shapes':
                continue
            with subtests.test(tool=tool['name'], action=example['action']):
                name = '%s.%s' % (tool['name'], example['action'])
                args = MenuRouter.normalize(menu_client.connection, name, example.get('objects'),
                                            example.get('args', {}))
                native = 'flatcam_edit_objects' if tool['name'] == 'flatcam_shapes' else native
                assert MenuRouter.check(native, args) is None
                checked += 1
    assert checked > 10


def test_project_save_keeps_a_backup(real_app, menu_client, monkeypatch, tmp_path):  # noqa: F811
    from appMCP import Projects

    # the user gives the permission for the folder; a save over the project asks nothing
    monkeypatch.setattr(Files, '_confirm', lambda app, text: True)
    monkeypatch.setattr(QtWidgets.QMessageBox, 'open', lambda box: pytest.fail(box.text()))
    path = tmp_path / 'board.FlatPrj'
    backup = tmp_path / 'board.FlatPrj.bak'
    assert menu_client('project_save_as', path=str(path))['status'] == 'ok'
    assert sorted(tmp_path.iterdir()) == [path]

    for name in ('second', 'third'):
        before = path.read_bytes()
        _gerber(real_app, name, _BOARD)
        assert menu_client('project_save')['status'] == 'ok'
        assert backup.read_bytes() == before != path.read_bytes()
        assert sorted(tmp_path.iterdir()) == [path, backup]

    _gerber(real_app, 'fourth', _BOARD)
    before = path.read_bytes()
    backup.unlink()
    backup.mkdir()  # nothing can be published under this name
    result = menu_client('project_save')
    assert result['code'] == 'backup_failed' and 'did not change' in result['message']
    assert path.read_bytes() == before and real_app.should_we_save
    assert sorted(tmp_path.iterdir()) == [path, backup] and not list(backup.iterdir())
    backup.rmdir()

    replace = os.replace

    def locked_project(source, destination):
        if os.path.normcase(destination) == os.path.normcase(str(path)):
            raise PermissionError('the project file is locked')
        replace(source, destination)

    monkeypatch.setattr(Projects.os, 'replace', locked_project)
    assert menu_client('project_save')['status'] == 'error'
    assert path.read_bytes() == before == backup.read_bytes()
    assert sorted(tmp_path.iterdir()) == [path, backup] and real_app.should_we_save


@pytest.fixture
def dialogs(monkeypatch):
    """The texts of the local questions, all of them answered with yes."""
    from appPlugins.ToolAutomation.Tool import ToolAutomation

    asked = []
    monkeypatch.setattr(Files, '_confirm', lambda app, text: not asked.append(text))
    monkeypatch.setattr(ToolAutomation, '_confirm_dialog', lambda tool, text: not asked.append(text))

    def yes(box):
        asked.append(box.text())
        QtCore.QTimer.singleShot(0, box.button(QtWidgets.QMessageBox.StandardButton.Yes).click)

    monkeypatch.setattr(QtWidgets.QMessageBox, 'open', yes)
    return asked


def _each_time_dialogs(app, menu_client, tmp_path, monkeypatch, subtests):
    """A deletion asks nothing. A safety action asks at every call, and a refusal changes nothing."""
    from appCommon.machine_profile.profile import MachineProfile, save_profile
    from appMCP import Machine
    from appParsers.ParseGCode import parse_gcode
    from appPlugins.ToolAutomation.Tool import ToolAutomation
    from test_automation_gcode import machine_client

    asked, answer = [], [True]
    buttons = QtWidgets.QMessageBox.StandardButton

    def opened(box):
        asked.append(box.text())
        QtCore.QTimer.singleShot(0, box.button(buttons.Yes if answer[0] else buttons.No).click)

    monkeypatch.setattr(QtWidgets.QMessageBox, 'open', opened)
    monkeypatch.setattr(Files, '_confirm', lambda _app, text: asked.append(text) or answer[0])
    monkeypatch.setattr(ToolAutomation, '_confirm_dialog', lambda _tool, text: asked.append(text) or answer[0])

    def run(group, action, objects=None, args=None, route='menu'):
        step = dict(action=action, args=args or {})
        if objects:
            step['objects'] = objects
        try:
            if route == 'workflow':
                return menu_client('flatcam_project', action='run_workflow',
                                   args=dict(steps=[dict(step, tool=group)]))
            return menu_client(group, **step)
        except (PermissionError, ValueError) as exc:
            return dict(status='error', message=str(exc))

    def each_time(call, state, setup=lambda: None, routes=('menu', 'workflow')):
        for route in routes:
            # approved, approved again (nothing is remembered), then refused
            for approve in (True, True, False):
                setup()
                answer[0] = approve
                before, questions = state(), len(asked)
                result = call(route)
                assert len(asked) == questions + 1, (route, approve, asked[questions:], result)
                if approve:
                    assert result['status'] == 'ok', (route, result)
                else:
                    assert result['status'] == 'error' and state() == before, (route, result, before, state())

    with subtests.test('delete objects'):
        for name in ('d1', 'd2'):
            app.app_obj.new_geometry_object(name)
        app.history.clear()
        answer[0] = False
        assert run('flatcam_objects', 'delete', ['d1', 'd2'])['status'] == 'ok' and not asked, asked
        assert app.history.undo() and {'d1', 'd2'} <= set(app.collection.get_names())

    saved = []
    manager = app.preferencesUiManager
    monkeypatch.setattr(manager, 'save_defaults', lambda: saved.append(1))
    monkeypatch.setattr(manager, 'use_project_settings', lambda: saved.append(2))
    monkeypatch.setattr(manager, 'has_pending_edits', lambda: False)
    for action in ('save_preferences', 'keep_project_settings'):
        with subtests.test(action):
            each_time(lambda route: run('flatcam_settings', action, route=route), lambda: list(saved))

    preferences = tmp_path / 'preferences.json'
    preferences.write_text(json.dumps(dict(tools_iso_passes=7)))
    with subtests.test('import preferences'):
        each_time(lambda route: run('flatcam_settings', 'import_preferences', args=dict(path=str(preferences)),
                                    route=route),
                  lambda: dict(getattr(menu_client.connection, 'settings_overrides', {})),
                  setup=lambda: menu_client.connection.__dict__.pop('settings_overrides', None))

    for name in ('first', 'bench'):
        save_profile(MachineProfile(name=name, bed_x=100, bed_y=100, z_travel=20, work_offset=(0, 0, -5)),
                     str(tmp_path))
    monkeypatch.setitem(app.options, 'global_machine_profile', 'first')
    monkeypatch.setitem(app.options, 'global_machine_profiles_folder', str(tmp_path))
    with subtests.test('select a machine profile'):
        each_time(lambda route: run('flatcam_settings', 'select_machine_profile', args=dict(name='bench'),
                                    route=route),
                  lambda: app.options['global_machine_profile'],
                  setup=lambda: app.options.update(global_machine_profile='first'))
    app.options['global_machine_profile'] = 'first'

    app.app_obj.new_geometry_object('zoned')
    app.collection.get_by_name('zoned').tools[1]['solid_geometry'] = [shapely.box(0, 0, 1, 1)]
    zone = dict(units='mm', polygon=[[2, 2], [4, 2], [4, 4], [2, 4]])

    def free(*call_args):
        questions = len(asked)
        answer[0] = False
        result = run(*call_args)
        assert result['status'] == 'ok' and len(asked) == questions, result

    with subtests.test('remove an exclusion zone'):
        def add():
            app.exc_areas.restore([])
            free('flatcam_cam', 'add_zone', 'zoned', dict(zone, strategy='around', overz=3))

        each_time(lambda route: run('flatcam_cam', 'delete_zone', args=dict(idx=app.exc_areas.snapshot()[0]['idx']),
                                    route=route),
                  lambda: len(app.exc_areas.snapshot()), setup=add)
        app.exc_areas.restore([])

    with subtests.test('clear the exclusion zones of an object'):
        source = app.collection.get_by_name('zoned')

        def add_object_zone():
            if not source.zones_of('paint'):
                free('flatcam_cam', 'add_object_zone', 'zoned', dict(zone, plugin='paint'))

        each_time(lambda route: run('flatcam_cam', 'clear_object_zones', 'zoned', dict(plugin='paint'), route),
                  lambda: len(source.zones_of('paint')), setup=add_object_zone)

    parsed = parse_gcode('G21 G90 G94\nG0 X1 Y1 Z0\nG1 X2 F100\nM2\n', target_units='MM')

    def job(obj, app_obj):
        obj.units = 'MM'
        obj.gcode_imported = True
        obj.obj_options['uncorrected_source'] = True
        obj.tools = parsed['tools']
        obj.gcode_parsed = [move for tool in obj.tools.values() for move in tool['gcode_parsed']]
        obj.gcode = 'G21 G90 G94\nG0 X1 Y1 Z0\nG1 X2 F100\nM2\n'
        obj.create_geometry()

    app.app_obj.new_object('cncjob', 'job', job, plot=False, autoselected=False)
    with subtests.test('edit G-code text'):
        number = []

        def edit_copy(route):
            number.append(1)
            return run('flatcam_gcode', 'edit', 'job', dict(
                outname='copy%d' % len(number), replacements=[dict(find='X2', replacement='X3', count=1)]))

        each_time(edit_copy, lambda: sorted(app.collection.get_names()), routes=('menu',))

    with subtests.test('machine'):
        fake, sender, _job, calls = machine_client()
        target = app.collection.get_by_name('job')
        sender.app = app
        sender._target = lambda: target
        sender._start_inputs = lambda op: SimpleNamespace(
            target=target, op=op, source='G21\nG1 X1 F100', autolevel=False, options={})
        sender.machine_connected = lambda: False
        monkeypatch.setattr(Machine, '_checked_job', lambda job, text: ('checked', text))
        monkeypatch.setattr(app, 'grbl_sender_tool', sender)
        monkeypatch.setitem(app.automation.permissions, 'machine', True)

        def connected(value):
            sender.grbl._grbl_connected, sender.grbl.grbl_ser_port = value, object() if value else None
            sender.grbl._grbl_connect_attempt = None
            sender.grbl._controller_state_time = time.monotonic()

        for action, args in (('connect', {}), ('start', dict(job='job')), ('resume', {}),
                             ('jog', dict(direction='xplus', step_mm=1)), ('spindle', dict(enabled=True))):
            each_time(lambda route: run('flatcam_machine', action, args=args), lambda: list(calls),
                      setup=lambda: connected(action != 'connect'), routes=('menu',))
            # a workflow cannot hold a machine action
            refused = run('flatcam_machine', action, args=args, route='workflow')
            assert refused['status'] == 'error', refused
        questions, done = len(asked), len(calls)
        for action, args in (('hold', {}), ('stop', {}), ('spindle', dict(enabled=False)), ('disconnect', {})):
            connected(True)
            assert run('flatcam_machine', action, args=args)['status'] == 'ok', action
        assert len(asked) == questions and len(calls) == done + 4

    with subtests.test('close a project with unsaved changes'):
        monkeypatch.setattr(app, 'grbl_sender_tool', None)

        def dirty_project():
            assert _pump_until(lambda: not app.projects.is_busy())
            if not app.projects.is_dirty(app.projects.active):
                free('flatcam_project', 'new')
                app.app_obj.new_geometry_object('unsaved')

        dirty_project()
        each_time(lambda route: run('flatcam_project', 'close', args=dict(discard=True), route=route),
                  lambda: len(app.projects.contexts), setup=dirty_project, routes=('menu',))


def test_dialog_policy(real_app, menu_client, dialogs, tmp_path, monkeypatch, subtests):  # noqa: F811
    folder, outside = tmp_path / 'granted', tmp_path / 'outside'
    folder.mkdir()
    outside.mkdir()
    gerber = '%FSLAX24Y24*%\n%MOMM*%\n%ADD10C,1*%\nD10*\nX010000Y010000D03*\nM02*\n'
    for path in (folder / 'a.gbr', folder / 'b.gbr', folder / 'c.gbr', outside / 'out.gbr'):
        path.write_text(gerber)

    for name in ('a.gbr', 'b.gbr', 'c.gbr'):
        assert menu_client('file_import', path=str(folder / name))['status'] == 'ok'
    assert len(dialogs) == 1 and str(folder) in dialogs[0] and 'read files' in dialogs[0]

    assert menu_client('file_export', name='a.gbr', path=str(folder / 'copy.gbr'))['status'] == 'ok'
    assert len(dialogs) == 2 and str(folder) in dialogs[1] and 'create files' in dialogs[1]
    assert _pump_until(lambda: not real_app.projects.is_busy())
    result = menu_client('project_checkpoint', path=str(folder / 'state.FlatPrj'))
    assert result['status'] == 'ok', result
    assert len(dialogs) == 2 and (folder / 'state.FlatPrj').is_file()

    link = folder / 'link'
    if os.name == 'nt':
        import _winapi
        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    assert menu_client('file_import', path=str(link / 'out.gbr'))['status'] == 'error'
    assert menu_client('file_export', name='a.gbr', path=str(link / 'new.gbr'))['status'] == 'error'
    assert len(dialogs) == 2 and not (outside / 'new.gbr').exists()
    assert real_app.collection.get_by_name('out.gbr') is None
    with monkeypatch.context() as patch:
        _each_time_dialogs(real_app, menu_client, tmp_path, patch, subtests)

    # the projects: the folder permission for open and save as; none for save, new and activate
    projects = tmp_path / 'projects'
    projects.mkdir()
    original = real_app.projects.active
    del dialogs[:]
    assert menu_client('project_save_as', path=str(projects / 'work.FlatPrj'))['status'] == 'ok'
    assert menu_client('project_save')['status'] == 'ok'
    assert len(dialogs) == 1 and str(projects) in dialogs[0] and 'create files' in dialogs[0]
    assert menu_client('project_open', path=str(projects / 'work.FlatPrj'))['status'] == 'ok'
    assert len(dialogs) == 2 and str(projects) in dialogs[1] and 'read files' in dialogs[1]
    assert _pump_until(lambda: not real_app.projects.is_busy())
    assert menu_client('project_activate', name=original.name)['status'] == 'ok'
    assert _pump_until(lambda: not real_app.projects.is_busy())
    assert menu_client('project_new')['status'] == 'ok'
    # units: a question only if there is something to undo
    assert not real_app.history.can_undo()
    assert menu_client('project_convert_units', units='IN')['status'] == 'ok'
    assert len(dialogs) == 2
    assert menu_client('file_import', path=str(folder / 'a.gbr'))['status'] == 'ok'
    assert _pump_until(lambda: not real_app.projects.is_busy())
    assert len(dialogs) == 2 and real_app.history.can_undo()
    assert menu_client('project_convert_units', units='MM')['status'] == 'ok'
    assert len(dialogs) == 3 and 'Undo is not possible' in dialogs[2]
    # a redo step alone is also lost by a conversion
    assert menu_client('file_import', path=str(folder / 'b.gbr'))['status'] == 'ok'
    assert _pump_until(lambda: not real_app.projects.is_busy())
    real_app.history.undo()
    assert _pump_until(lambda: not real_app.projects.is_busy())
    assert not real_app.history.can_undo() and real_app.history.can_redo()
    assert menu_client('project_convert_units', units='IN')['status'] == 'ok'
    assert len(dialogs) == 4 and 'Undo is not possible' in dialogs[3]
    # unsaved changes are never discarded without a question
    assert menu_client('project_close', discard=True)['status'] == 'ok'
    assert len(dialogs) == 5 and 'discarded' in dialogs[4]


def _client_cases(tmp_path, app, monkeypatch, subtests):
    """Who has the single place of the server, and what FlatCAM keeps for each bridge id."""
    from appMCP.Bridge import DISCONNECTED
    from appPlugins.ToolAutomation.Tool import PERMISSION_WIDGETS, ToolAutomation

    asked, during = [], []

    def question(*args):
        asked.append(args[-1])
        while during:
            during.pop()()
        return True

    monkeypatch.setattr(Files, '_confirm', question)
    monkeypatch.setattr(ToolAutomation, '_confirm_dialog', question)
    monkeypatch.setattr('appHandlers.appHistory.RECORD_IN_HEADLESS', True)
    monkeypatch.setattr(app.automation, 'permissions', dict(app.automation.permissions))
    app.collection.delete_all()
    _gerber(app, 'top', _BOARD)
    app.history.clear()
    tool = app.automation_tool
    tool.run()
    boxes = {key: getattr(tool.ui, widget) for key, widget in PERMISSION_WIDGETS}
    for box in boxes.values():
        box.setChecked(True)

    def http(bridge, message=None, session=None, method='POST'):
        status, headers, body = _streamable_request(
            tool.mcp, method=method, session=session, body=message, extra=[('X-FlatCAM-Bridge', bridge)])
        return status, headers, body

    def connect(bridge):
        """(200, the session) or (the refusal, its text)."""
        status, headers, body = http(bridge, dict(jsonrpc='2.0', id=1, method='initialize', params=dict(
            protocolVersion='2025-06-18', capabilities={}, clientInfo=dict(name='client ' + bridge, version='1'))))
        if status != 200:
            return status, body.decode('utf-8')
        session = headers['mcp-session-id']
        assert http(bridge, dict(jsonrpc='2.0', method='notifications/initialized'), session)[0] == 202
        assert run(bridge, session, 'flatcam_status')['status'] == 'ok'
        return status, session

    def run(bridge, at, name, /, **args):
        status, _headers, body = http(bridge, dict(jsonrpc='2.0', id=2, method='tools/call',
                                                   params=dict(name=name, arguments=args)), at)
        assert status == 200, (status, body)
        return _structured(json.loads(body)['result'])

    def leave(bridge, session):
        assert http(bridge, session=session, method='DELETE')[0] == 200

    def start(profile='menu'):
        tool.ui.mcp_button.click()
        assert tool.mcp.listener.isListening()
        app.automation.mcp_profile = profile

    def stop():
        tool.ui.mcp_button.click()
        assert not tool.mcp.listener.isListening()

    start()
    try:
        with subtests.test('DELETE frees the place at once'):
            status, first = connect('a')
            assert status == 200
            assert connect('b') == (409, 'client a')
            leave('a', first)
            status, second = connect('b')
            assert status == 200
            leave('b', second)

        with subtests.test('a client that is gone loses the place to another one'):
            first = connect('a')[1]
            assert connect('b')[0] == 409
            monkeypatch.setattr(tool.mcp, 'takeover_timeout', 0.2)
            QTest.qWait(400)
            assert tool.mcp.connected  # nobody else wants it
            status, second = connect('b')
            assert status == 200 and http('a', dict(jsonrpc='2.0', id=3, method='ping'), first)[0] == 404
            monkeypatch.setattr(tool.mcp, 'http_idle_timeout', 0.2)
            assert _streamable_wait(lambda: not tool.mcp.connected)  # the server releases it by itself
            tool.mcp.takeover_timeout, tool.mcp.http_idle_timeout = 60.0, 600.0

        with subtests.test('never during a running call'):
            session = connect('a')[1]
            replies = []

            def other_client():
                tool.mcp.takeover_timeout = tool.mcp.http_idle_timeout = 0.2
                QTest.qWait(600)
                replies.append(connect('b'))
                tool.mcp.takeover_timeout, tool.mcp.http_idle_timeout = 60.0, 600.0

            board = tmp_path / 'asked'
            board.mkdir()
            (board / 'spare.gbr').write_text('%FSLAX24Y24*%\n%MOMM*%\n%ADD10C,1*%\nD10*\nX010000Y010000D03*\nM02*\n')
            during.append(other_client)  # while the local question of the import is open
            assert run('a', session, 'file_import', path=str(board / 'spare.gbr'))['status'] == 'ok'
            assert replies == [(409, 'client a')]
            leave('a', session)

        with subtests.test('an open editor session is rolled back before the release'):
            stop()
            start('full')
            session = connect('a')[1]
            begun = run('a', session, 'automation_begin', target='top')
            assert begun['status'] == 'ok', begun
            def shapes():
                return sum(len(tool['geometry']) for tool in app.grb_editor.storage_dict.values())

            before = shapes()
            app.automation.mode = 'instant'
            done = run('a', session, 'automation_execute_batch', **example(begun['session']))
            assert done['status'] == 'ok', done
            assert _pump_until(lambda: not app.automation.running)
            tool.mcp.takeover_timeout = 0.2
            QTest.qWait(400)
            assert connect('b')[0] == 409 and app.call_source == 'grb_editor'
            tool.mcp.http_idle_timeout = 0.2
            assert _streamable_wait(lambda: not tool.mcp.connected)
            tool.mcp.takeover_timeout, tool.mcp.http_idle_timeout = 60.0, 600.0
            assert app.automation.session is None and _pump_until(lambda: app.call_source == 'app')
            status, session = connect('b')
            assert status == 200
            reply = run('b', session, 'automation_begin', target='top')
            assert reply['status'] == 'ok', reply
            assert shapes() == before
            assert run('b', session, 'gerber_cancel_edit', session=reply['session'], target='top',
                       expected_revision=0, units='mm')['status'] == 'ok'
            assert _pump_until(lambda: app.call_source == 'app')
            leave('b', session)
            stop()
            start()

        with subtests.test('a client that the user disconnects stays out until the next start'):
            session = connect('a')[1]
            tool.mcp.disconnect_client()
            assert http('a', dict(jsonrpc='2.0', id=4, method='ping'), session)[0] == 403
            assert connect('a') == (403, DISCONNECTED)
            status, second = connect('b')
            assert status == 200
            leave('b', second)
            stop()
            start()
            status, session = connect('a')
            assert status == 200
            leave('a', session)

        with subtests.test('a cleared permission: the same bridge connects again with its undo steps'):
            _gerber(app, 'gone', _BOARD)
            session = connect('c')[1]
            granted = tmp_path / 'granted'  # tmp_path itself holds the home folder of this test
            granted.mkdir()
            source = granted / 'in.gbr'
            source.write_text('%FSLAX24Y24*%\n%MOMM*%\n%ADD10C,1*%\nD10*\nX010000Y010000D03*\nM02*\n')

            def read_and_write(number, bridge='c'):
                done = len(asked)
                assert run(bridge, session, 'file_import', path=str(source))['status'] == 'ok'
                read = len(asked) - done
                assert run(bridge, session, 'file_export', name='top',
                           path=str(granted / ('%d.gbr' % number)))['status'] == 'ok'
                return read, len(asked) - done - read

            assert read_and_write(1) == (1, 1) and read_and_write(2) == (0, 0)
            app.history.clear()
            assert run('c', session, 'flatcam_objects', action='delete', objects='gone')['status'] == 'ok'
            assert run('c', session, 'flatcam_objects', action='undo')['status'] == 'ok'
            boxes['delete_object'].setChecked(False)
            boxes['save_file'].setChecked(False)
            assert not tool.mcp.connected
            status, session = connect('c')
            assert status == 200
            refused = run('c', session, 'flatcam_objects', action='redo')
            assert refused['status'] == 'error' and app.collection.get_by_name('gone') is not None, refused
            boxes['delete_object'].setChecked(True)
            boxes['save_file'].setChecked(True)
            assert run('c', session, 'flatcam_objects', action='redo')['status'] == 'ok'
            assert app.collection.get_by_name('gone') is None
            assert read_and_write(3) == (0, 1)  # only the grants of the cleared direction are gone

        with subtests.test('Disconnect deletes the folder grants of each bridge'):
            tool.mcp.disconnect_client('permission')  # a lost connection: it keeps its grants
            session = connect('d')[1]
            tool.mcp.disconnect_client()
            session = connect('c')[1]
            assert read_and_write(5) == (1, 1)

        with subtests.test('Stop deletes the folder grants'):
            stop()
            start()
            session = connect('c')[1]
            assert read_and_write(4) == (1, 1)
            leave('c', session)

        with subtests.test('a record lasts as long as its bridge process, also after many other bridges'):
            def lose(bridge):  # the connection goes, the bridge process stays
                connect(bridge)
                tool.mcp.disconnect_client('permission')

            lose('e')
            for number in range(10):
                lose('x%d' % number)
            leave('f', connect('f')[1])  # the bridge process ends
            assert app.f_handlers.on_file_new_project() != 'fail'
            tool = app.automation_tool  # a new project rebuilds the plugins; the server moves to the new one
            _gerber(app, 'mine', _BOARD)

            def delete(bridge, at):
                return run(bridge, at, 'flatcam_objects', action='delete', objects='mine')

            session = connect('e')[1]
            status = run('e', session, 'flatcam_status')
            assert status.get('accept'), status
            assert delete('e', session).get('code') == 'project_changed'
            run('e', session, 'flatcam_status', accept_project=status['accept'])
            assert delete('e', session)['status'] == 'ok'
            leave('e', session)
            _gerber(app, 'mine', _BOARD)
            session = connect('f')[1]  # nothing is kept of it: it binds at once, like a new bridge
            assert delete('f', session)['status'] == 'ok'
            leave('f', session)
    finally:
        if tool.mcp.listener.isListening():
            stop()


def test_bridge_releases_the_client(tmp_path, real_app, monkeypatch, subtests):  # noqa: F811
    from appMCP.Server import stop_servers

    monkeypatch.setattr(DataPath, 'mcp_session_dir', mcp_session_dir)
    for variable in ('LOCALAPPDATA', 'XDG_RUNTIME_DIR', 'HOME', 'USERPROFILE'):
        monkeypatch.setenv(variable, str(tmp_path / 'user'))
    monkeypatch.delenv('FLATCAM_DATA_PATH')
    own = 'session-%d.json' % os.getpid()

    def files():
        return sorted(path.name for path in tmp_path.rglob('session-*'))

    def content():
        with open(os.path.join(mcp_session_dir(), own), encoding='utf-8') as stream:
            return json.load(stream)

    server = Server(real_app)
    try:
        with subtests.test('the file of this process while the server runs'):
            assert os.path.basename(mcp_session_dir()) == 'default'
            assert mcp_session_dir().startswith(str(tmp_path / 'user'))
            server.start()
            first = content()
            assert set(first) == {'port', 'token', 'pid', 'started', 'instance'}
            assert (first['port'], first['token'], first['pid']) == (server.port, server.token, os.getpid())
            assert files() == [own]
            if os.name != 'nt':
                assert os.stat(mcp_session_dir()).st_mode & 0o777 == 0o700
                assert os.stat(os.path.join(mcp_session_dir(), own)).st_mode & 0o777 == 0o600
            server.stop()
            assert files() == []
            server.start()
            assert content()['token'] != first['token'] and content()['instance'] == first['instance']
            server.stop()

        with subtests.test('each way out deletes the file'):
            server.start()
            assert stop_servers() and files() == []  # the critical error box and the exit
            server.start()
            worker = threading.Thread(target=server.stop)
            worker.start()
            worker.join()
            assert files() == []  # at once, not only when the queued close runs
            assert _pump_until(lambda: not server.listener.isListening())

        with subtests.test('only the files of processes that do not run are deleted'):
            folder = tmp_path / 'user' / 'FlatCAM' / 'mcp' / 'default' if os.name == 'nt' else None
            folder = str(folder or mcp_session_dir())
            sleeper = [sys.executable, '-c', 'import time; time.sleep(60)']
            running, ended = subprocess.Popen(sleeper), subprocess.Popen(sleeper)
            try:
                ended.kill()
                ended.wait()
                for pid in (running.pid, ended.pid, 2 ** 40, 0):
                    with open(os.path.join(folder, 'session-%d.json' % pid), 'w') as stream:
                        stream.write('{}')
                for name in ('session-%d-x.tmp' % ended.pid, 'notes.txt'):
                    with open(os.path.join(folder, name), 'w') as stream:
                        stream.write('x')
                server.start()
                kept = sorted([own, 'session-%d.json' % running.pid])
                assert files() == kept and os.path.exists(os.path.join(folder, 'notes.txt'))
                assert running.poll() is None  # the check did not end it
                server.stop()
                assert files() == ['session-%d.json' % running.pid]  # only the own one
            finally:
                running.kill()
                running.wait()

        with subtests.test('a separate settings folder: its own sessions, and no token in it'):
            data = tmp_path / 'settings'
            data.mkdir()
            monkeypatch.setenv('FLATCAM_DATA_PATH', str(data))
            key = os.path.basename(mcp_session_dir())
            assert re.fullmatch('[0-9a-f]{12}', key)
            server.start()
            assert content()['token'] == server.token and list(data.iterdir()) == []
            server.stop()
            monkeypatch.delenv('FLATCAM_DATA_PATH')

        blocked = tmp_path / 'not a folder'
        blocked.write_text('x')
        refused = {'the file cannot be written': str(blocked)}
        if os.name == 'nt':
            refused['not a local drive'] = r'\\127.0.0.1\flatcam-no-share'
        tool = real_app.automation_tool
        monkeypatch.setattr(tool, '_mcp_port', 0)  # not the port of a FlatCAM that the user has open
        for case, base in refused.items():
            with subtests.test(case):
                for variable in ('LOCALAPPDATA', 'XDG_RUNTIME_DIR'):
                    monkeypatch.setenv(variable, base)
                tool.run()
                tool.ui.mcp_button.click()
                try:
                    assert tool.mcp.listener.isListening() and tool.mcp.token
                    assert 'Only Direct HTTP is available' in tool.ui.title_label.toolTip()
                    assert 'Only Direct HTTP is available' in tool.ui.error_label.text()
                    assert tool.mcp.token not in tool.ui.title_label.toolTip() + tool.ui.error_label.text()
                finally:
                    tool.ui.mcp_button.click()
                assert not tool.mcp.listener.isListening() and tool.ui.error_label.text() == ''

        for variable in ('LOCALAPPDATA', 'XDG_RUNTIME_DIR'):
            monkeypatch.setenv(variable, str(tmp_path / 'user'))
        _client_cases(tmp_path, real_app, monkeypatch, subtests)
        _bridge_release_cases(tmp_path, real_app, monkeypatch, subtests)
    finally:
        server.stop()

def _select_profile(app, profile):
    """As the user does it: in the panel, so that it stays when a project change makes the plugins again."""
    combo = app.automation_tool.ui.mcp_profile_combo
    combo.setCurrentIndex(combo.findData(profile))


@pytest.fixture
def binding_app(real_app, monkeypatch):
    # Project binding needs a fresh Automation panel on each switch. The server lifetime test below
    # exercises the complete plugin installation, including the other tools' menus and shortcuts.
    from appPlugins.ToolAutomation.Tool import ToolAutomation
    from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender

    app = real_app

    def install_tools(init_tcl=False):
        app.grbl_sender_tool = ToolGCodeSender(app)
        app.grbl_sender_tool.install(pos=app.ui.menu_plugins_machining)
        app.automation_tool = ToolAutomation(app)
        app.automation_tool.install(pos=app.ui.menu_plugins, before=app.ui.menu_plugins_shell)
        app.app_plugins = [app.grbl_sender_tool, app.automation_tool]

    with monkeypatch.context() as patch:
        patch.setattr(app, 'install_tools', install_tools)
        yield app
    app.init_tools()  # restore the module-scoped real_app for the next test


def test_changes_need_the_project_that_the_ai_saw(tmp_path, binding_app, monkeypatch, subtests):
    from appMCP import Machine
    from appPlugins.ToolAutomation.Tool import PERMISSION_WIDGETS, ToolAutomation

    app = binding_app
    projects = app.projects
    sent = []

    def send(client, name, args):
        sent.append(name)
        return dict(status='ok')

    monkeypatch.setattr(Machine, 'dispatch', send)
    monkeypatch.setattr(Files, '_confirm', lambda *args: True)
    monkeypatch.setattr(ToolAutomation, '_confirm_dialog', lambda *args: True)
    monkeypatch.setattr('appHandlers.appHistory.RECORD_IN_HEADLESS', True)
    monkeypatch.setattr(app.automation, 'permissions', dict(app.automation.permissions))
    kept = list(projects.contexts)

    def add_project():
        assert _streamable_wait(lambda: not projects.is_busy())
        context = projects.new(interactive=False)
        assert context is not None
        _gerber(app, 'top', _BOARD)
        app.history.clear()
        return context

    def switch(context):
        assert _streamable_wait(lambda: not projects.is_busy())
        return projects.switch(context, interactive=False)

    def close(context):
        assert _streamable_wait(lambda: not projects.is_busy())
        return projects.close(context, force=True, interactive=False)

    first = add_project()

    class CurrentTool:
        """The Automation tool of the moment: a project switch makes a new one."""

        def __getattr__(self, name):
            return getattr(app.automation_tool, name)

    tool = CurrentTool()
    tool.run()
    for _key, widget in PERMISSION_WIDGETS:
        getattr(tool.ui, widget).setChecked(True)

    def connect(bridge=None, instance=None, profile='menu'):
        """A connection, as the function of its tool calls: (result, True if the reply tells the acceptance)."""
        extra = [] if bridge is None else [('X-FlatCAM-Bridge', bridge)]
        if instance:
            extra.append(('X-FlatCAM-Instance', instance))
        session = []

        def http(method, params, request_id=1):
            message = dict(jsonrpc='2.0', method=method, params=params)
            if request_id:
                message['id'] = request_id
            status, headers, body = _streamable_request(tool.mcp, body=message, extra=extra,
                                                        session=session[0] if session else None)
            assert status in (200, 202), (status, body)
            return headers, json.loads(body) if body else None

        headers, _ = http('initialize', dict(protocolVersion='2025-06-18', capabilities={},
                                             clientInfo=dict(name='client', version='1')))
        session.append(headers['mcp-session-id'])
        http('notifications/initialized', {}, None)

        def call(name, /, **args):
            headers, body = http('tools/call', dict(name=name, arguments=args), 2)
            return _structured(body['result']), headers.get('x-flatcam-accepted') == '1'

        call.leave = lambda: _streamable_request(tool.mcp, method='DELETE', session=session[0], extra=extra)
        call.tools = lambda: [item['name'] for item in http('tools/list', {}, 3)[1]['result']['tools']]
        return call

    def delete(call):
        result = call('flatcam_objects', action='delete', objects=['top'])[0]
        if result['status'] == 'ok':
            assert app.collection.get_by_name('top') is None
            assert call('flatcam_objects', action='undo')[0]['status'] == 'ok'
        assert app.collection.get_by_name('top') is not None
        return result

    def changed_text(new, old, key):
        return ("The active project is now '%s', not '%s'. Stop. If the user's request is for '%s', call "
                "flatcam_status with accept_project \"%s\". If you are not sure, ask the user." % (new, old, new, key))

    tool.ui.mcp_button.click()
    _select_profile(app, 'menu')
    try:
        ai = connect('seen-a')
        with subtests.test('a change needs a status call first'):
            listed = ai('flatcam_project', action='list')[0]
            assert listed['status'] == 'ok', listed
            result = delete(ai)
            assert (result['code'], result['message']) == \
                ('status_needed', 'Call flatcam_status before the first change.'), result
            result = ai('flatcam_shapes', action='delete', objects=['top'], args=dict(at=[0, 0]))[0]
            assert result['code'] == 'status_needed', result
            status, accepted = ai('flatcam_status')
            assert status['status'] == 'ok' and 'accept' not in status and not accepted
            assert delete(ai)['status'] == 'ok'

        with subtests.test('a new name is not another project'):
            assert projects.rename(first, 'renamed')
            assert delete(ai)['status'] == 'ok'

        with subtests.test('the user switches the project'):
            second = add_project()
            read = ai('flatcam_objects', action='selected')[0]
            assert read['status'] == 'ok' and read['project'] == second.name, read
            result = delete(ai)
            status = ai('flatcam_status')[0]
            assert result['code'] == 'project_changed', result
            assert result['message'] == status['project_changed'] == \
                changed_text(second.name, 'renamed', status['accept'])
            assert delete(ai)['code'] == 'project_changed'  # the status call did not bind
            assert ai('flatcam_status', accept_project='0000x')[1] is False
            assert delete(ai)['code'] == 'project_changed'
            old = status['accept']
            status, accepted = ai('flatcam_status', accept_project=old)
            assert accepted and 'accept' not in status
            assert delete(ai)['status'] == 'ok'

        with subtests.test('an old key, and the way back'):
            third = add_project()
            assert not ai('flatcam_status', accept_project=old)[1]
            assert delete(ai)['code'] == 'project_changed'
            assert switch(second)
            assert delete(ai)['status'] == 'ok'  # bound now: no key
            assert switch(first)
            assert delete(ai)['code'] == 'project_changed'  # bound earlier: needs its key

        with subtests.test('another project with the same name'):
            assert switch(second)
            name = second.name
            assert close(second)
            again = add_project()
            assert projects.rename(again, name)
            assert delete(ai)['code'] == 'project_changed'

        with subtests.test('the AI opens its own project'):
            assert switch(third)
            status = ai('flatcam_status')[0]
            ai('flatcam_status', accept_project=status['accept'])
            assert ai('flatcam_project', action='switch', args=dict(name=first.name))[0]['status'] == 'ok'
            assert delete(ai)['status'] == 'ok'
            assert ai('flatcam_project', action='new')[0]['status'] == 'ok'
            _gerber(app, 'top', _BOARD)
            app.history.clear()
            assert delete(ai)['status'] == 'ok'
            path = str(tmp_path / 'own.FlatPrj')
            saved = ai('flatcam_project', action='save_as', args=dict(path=path))[0]
            assert saved['status'] == 'ok', saved
            assert delete(ai)['status'] == 'ok'
            opened = ai('flatcam_project', action='open', args=dict(path=path))[0]
            assert opened['status'] == 'ok', opened
            assert _streamable_wait(lambda: app.collection.get_by_name('top') is not None)
            app.history.clear()
            assert delete(ai)['status'] == 'ok'

        with subtests.test('the user empties the project'):
            assert _streamable_wait(lambda: not projects.is_busy())
            old = ai('flatcam_status')[0]
            assert 'accept' not in old
            name = projects.active.name
            assert app.f_handlers.on_file_new_project() != 'fail'  # canvas menu > New > Project
            _gerber(app, 'top', _BOARD)
            app.history.clear()
            result = delete(ai)
            status = ai('flatcam_status')[0]
            assert result['code'] == 'project_changed', result
            assert result['message'] == status['project_changed'] == (
                "The project '%s' was emptied after you saw it. Stop. If the user's request is for what it holds "
                "now, call flatcam_status with accept_project \"%s\". If you are not sure, ask the user."
                % (name, status['accept']))
            assert ai('flatcam_status', accept_project=status['accept'])[1]
            assert delete(ai)['status'] == 'ok'
            assert app.f_handlers.on_file_new_project() != 'fail'
            _gerber(app, 'top', _BOARD)
            app.history.clear()
            assert not ai('flatcam_status', accept_project=status['accept'])[1]  # the key of before the reset
            assert delete(ai)['code'] == 'project_changed'
        ai.leave()

        with subtests.test('a different FlatCAM process'):
            assert switch(third)
            gone = 'The FlatCAM that you used is closed.'
            ai = connect('seen-f', instance='f' * 32)
            for result in (delete(ai), ai('flatcam_machine', action='stop')[0],
                           ai('flatcam_project', action='list')[0]):
                assert (result['code'], result['message']) == \
                    ('project_changed', 'Nothing was sent to the machine. ' + gone), result
            assert not sent
            assert ai('flatcam_help', actions=['delete'])[0]['status'] == 'ok'
            status, accepted = ai('flatcam_status')
            assert not accepted and status['accept'] and third.name in status['project_changed']
            assert 'closed' in status['project_changed']
            tool.ui.mcp_button.click()  # the server stops and starts; the bridge connects again
            tool.ui.mcp_button.click()
            ai = connect('seen-f', instance='f' * 32)
            assert delete(ai)['code'] == 'project_changed' and not sent
            status, accepted = ai('flatcam_status', accept_project=status['accept'])
            assert accepted and 'accept' not in status
            assert delete(ai)['status'] == 'ok'
            assert ai('flatcam_machine', action='stop')[0]['status'] == 'ok' and sent == ['flatcam_machine_stop']
            ai.leave()

        with subtests.test('a stop in the same process needs no binding, only its permission'):
            sent.clear()
            other = connect('seen-c')
            assert other('flatcam_machine', action='stop')[0]['status'] == 'ok' and sent == ['flatcam_machine_stop']
            tool.ui.machine_cb.setChecked(False)
            other = connect('seen-c')
            assert other('flatcam_machine', action='stop')[0]['code'] == 'permission_denied' and len(sent) == 1
            tool.ui.machine_cb.setChecked(True)
            other.leave()

        with subtests.test('a change without a permission says so, not the binding'):
            tool.ui.delete_object_cb.setChecked(False)
            other = connect('seen-d')
            assert delete(other)['code'] == 'permission_denied'
            other.leave()
            tool.ui.delete_object_cb.setChecked(True)
            other = connect('seen-d')
            assert delete(other)['code'] == 'status_needed'
            other.leave()

        with subtests.test('Compact: app_get_state binds'):
            _select_profile(app, 'compact')
            compact = connect()

            def run(name, /, **args):
                return compact('automation_execute', name=name, arguments=args)

            result = run('flatcam_delete_objects', names=['top'])[0]
            assert result['message'] == 'Call app_get_state before the first change.', result
            assert run('app_get_state')[0]['status'] == 'ok'
            assert run('flatcam_delete_objects', names=['top'])[0]['status'] == 'ok'
            assert run('flatcam_transform_undo')[0]['status'] == 'ok'
            assert switch(first)
            state = run('app_get_state')[0]
            assert state['project_changed'].count('call app_get_state with accept_project') == 1
            state, accepted = run('app_get_state', accept_project=state['accept'])
            assert accepted and 'accept' not in state
            assert app.automation_tool.ui.mcp_profile_combo.currentData() == 'compact'  # kept by the switch
            compact.leave()

        with subtests.test('a bridge always gets the menu'):
            bridged = connect('seen-e')
            assert 'flatcam_status' in bridged.tools()
            assert bridged('flatcam_status')[0]['status'] == 'ok'
            bridged.leave()

        tool.ui.mcp_button.click()
        _select_profile(app, 'full')
        _two_processes(tmp_path, app, monkeypatch, subtests, sent)
    finally:
        if tool.mcp.listener.isListening():
            tool.ui.mcp_button.click()
        _select_profile(app, 'full')
        for context in list(projects.contexts):
            if context not in kept:
                close(context)


def test_a_project_change_keeps_the_mcp_server(real_app, monkeypatch):  # noqa: F811
    import gc
    import weakref
    from appPlugins.ToolAutomation.Tool import PERMISSION_WIDGETS, ToolAutomation

    app = real_app
    projects = app.projects
    monkeypatch.setitem(app.options, 'global_project_caching', False)
    monkeypatch.setattr(ToolAutomation, '_confirm_dialog', lambda *args: True)
    monkeypatch.setattr(app.automation, 'permissions', dict(app.automation.permissions))
    kept = list(projects.contexts)

    def add_project():
        assert _streamable_wait(lambda: not projects.is_busy())
        assert projects.new(interactive=False) is not None
        _gerber(app, 'top', _BOARD)

    add_project()
    app.automation_tool.run()
    for _key, widget in PERMISSION_WIDGETS:
        getattr(app.automation_tool.ui, widget).setChecked(True)
    app.automation_tool.ui.mcp_button.click()
    server = app.automation_tool.mcp
    port, token, session_file = server.port, server.token, server.session_file
    session = []

    def http(method, params, request_id=1):
        message = dict(jsonrpc='2.0', method=method, params=params)
        if request_id:
            message['id'] = request_id
        status, headers, body = _streamable_request(server, body=message, session=session[0] if session else None)
        assert status in (200, 202), (status, body)
        return headers, json.loads(body) if body else None

    def call(name, /, **args):
        return _structured(http('tools/call', dict(name=name, arguments=args), 2)[1]['result'])

    try:
        _select_profile(app, 'menu')
        headers, _ = http('initialize', dict(protocolVersion='2025-06-18', capabilities={},
                                             clientInfo=dict(name='the client', version='1')))
        session.append(headers['mcp-session-id'])
        http('notifications/initialized', {}, None)
        assert call('flatcam_status')['status'] == 'ok'
        old = weakref.ref(app.automation_tool)
        permissions = dict(app.automation.permissions)

        result = call('flatcam_project', action='new')  # the AI makes the plugins again
        assert result['status'] == 'ok', result
        assert call('flatcam_status')['status'] == 'ok'
        QtWidgets.QApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        gc.collect()
        assert old() is None

        add_project()  # the user makes the plugins again
        assert call('flatcam_objects', action='delete', objects=['top'])['code'] == 'project_changed'

        tool = app.automation_tool
        tool.run()
        assert tool.mcp is server and (server.port, server.token, server.session_file) == (port, token, session_file)
        assert server.listener.isListening() and os.path.isfile(session_file)
        assert app.automation.permissions == permissions
        assert all(getattr(tool.ui, widget).isChecked() for _key, widget in PERMISSION_WIDGETS)
        assert tool.ui.mcp_button.text() == 'Stop MCP' and 'the client' in tool.ui.title_label.toolTip()

        tool.ui.mcp_button.click()
        assert not server.listener.isListening() and not os.path.exists(session_file)

        for running, profile in ((False, 'full'), (False, 'compact'), (True, 'full'), (True, 'compact')):
            if running != server.listener.isListening():
                app.automation_tool.ui.mcp_button.click()
            _select_profile(app, profile)
            add_project()
            app.automation_tool.run()
            assert app.automation_tool.ui.mcp_profile_combo.currentData() == profile, running
            assert app.automation.mcp_profile == profile, running
    finally:
        server.stop()
        _select_profile(app, 'full')
        for context in list(projects.contexts):
            if context not in kept:
                assert _streamable_wait(lambda: not projects.is_busy())
                projects.close(context, force=True, interactive=False)


class _FakeFlatCAM:
    """The HTTP form of the server in FlatCAM, with 1 session file."""

    def __init__(self, folder, instance, token, started):
        fake = self
        self.token, self.instance, self.seen, self.status, self.accepts = token, instance, [], [], False
        self.hung_up = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def answer(self, status, body=b'', **headers):
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key.replace('_', '-'), value)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_DELETE(self):
                fake.seen.append(('DELETE', self.headers, None))
                self.answer(200)

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                fake.seen.append((request['method'], self.headers, request))
                if self.headers['Authorization'] != 'Bearer ' + fake.token:
                    return self.answer(401)
                if 'id' not in request:
                    return self.answer(202)
                extra = {}
                if request['method'] == 'initialize':
                    result = dict(protocolVersion='2025-11-25')
                    extra['Mcp_Session_Id'] = 'session-' + fake.token
                else:
                    if fake.status:
                        return self.answer(fake.status.pop(0), b'Other client')
                    name = request['params']['name']
                    if name == 'wait':
                        # until the bridge closes the request
                        while not select.select([self.connection], [], [], 0.05)[0]:
                            pass
                        return fake.hung_up.set()
                    if fake.accepts:
                        extra['X_FlatCAM_Accepted'] = '1'
                    result = dict(content=[dict(type='text', text=fake.instance + ' ' + name)])
                self.answer(200, json.dumps(dict(jsonrpc='2.0', id=request['id'], result=result)).encode(), **extra)

        self.http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.http.daemon_threads = True
        self.thread = threading.Thread(target=self.http.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()
        os.makedirs(folder, exist_ok=True)
        self.file = os.path.join(folder, 'session-%s.json' % instance)
        with open(self.file, 'w', encoding='utf-8') as file:
            json.dump(dict(port=self.http.server_port, token=token, pid=os.getpid(), started=started,
                           instance=instance), file)

    def stop(self):
        os.remove(self.file)
        self.http.shutdown()
        self.http.server_close()


class _BridgeProcess:
    def __init__(self, errors, reads=True, pump=False):
        """`pump`: the server is in this process, so the wait for an answer runs the Qt events."""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.errors, self.pump = errors, pump
        with open(errors, 'wb') as stream:
            self.process = subprocess.Popen(
                [sys.executable, '-X', 'importtime', 'flatcam.py', '--mcp'], cwd=root, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=stream)
        self.lines, self.answers, self.count = queue.Queue(), {}, 0
        if reads:
            threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.process.stdout:
            self.lines.put(line)

    def send(self, method, params=None, notification=False):
        message = dict(jsonrpc='2.0', method=method, params=params or {})
        if not notification:
            self.count += 1
            message['id'] = self.count
        self.process.stdin.write(json.dumps(message).encode() + b'\n')
        self.process.stdin.flush()
        return message.get('id')

    def answer(self, key):
        while key not in self.answers:
            if self.pump:
                assert _streamable_wait(lambda: not self.lines.empty(), 1000)
            line = self.lines.get(timeout=10)
            assert line.endswith(b'}\n') and b'\r' not in line
            message = json.loads(line)
            self.answers[message['id']] = message
        return self.answers.pop(key)

    def call(self, name):
        result = self.answer(self.send('tools/call', dict(name=name, arguments={})))['result']
        return result['content'][0]['text']

    def tool(self, name, /, **args):
        """The structured result of FlatCAM, or the text of a refusal of the bridge."""
        result = self.answer(self.send('tools/call', dict(name=name, arguments=args)))['result']
        text = result['content'][0]['text']
        return _structured(result) if text.startswith('{') else text

    def hello(self, name):
        self.answer(self.send('initialize', dict(protocolVersion='2025-06-18', capabilities={},
                                                 clientInfo=dict(name=name, version='1'))))
        self.send('notifications/initialized', notification=True)
        return self


def _session_folder(tmp_path, monkeypatch):
    """The real session folder below tmp_path, for this process and for the processes that it starts."""
    monkeypatch.setattr(DataPath, 'mcp_session_dir', mcp_session_dir)
    for variable in ('LOCALAPPDATA', 'XDG_RUNTIME_DIR'):
        monkeypatch.setenv(variable, str(tmp_path / 'user'))
    for variable, folder in ((DataPath.DATA_PATH_ENV, 'data'), ('FLATCAM_TEST_SETTINGS_DIR', 'settings')):
        (tmp_path / folder).mkdir()
        monkeypatch.setenv(variable, str(tmp_path / folder))


def test_bridge_follows_server_restart(tmp_path, real_app, monkeypatch):  # noqa: F811
    from appPlugins.ToolAutomation.Tool import PERMISSION_WIDGETS

    app = real_app
    _session_folder(tmp_path, monkeypatch)
    monkeypatch.setattr('appHandlers.appHistory.RECORD_IN_HEADLESS', True)
    monkeypatch.setattr(app.automation, 'permissions', dict(app.automation.permissions))
    app.collection.delete_all()
    _gerber(app, 'top', _BOARD)
    app.history.clear()
    tool = app.automation_tool
    tool.run()
    for _key, widget in PERMISSION_WIDGETS:
        getattr(tool.ui, widget).setChecked(True)
    monkeypatch.setattr(tool, '_mcp_port', 0)  # not the port of a FlatCAM that the user has open
    bridge = _BridgeProcess(tmp_path / 'stderr.txt', pump=True)

    def session_files():
        return list((tmp_path / 'user').rglob('session-*'))

    def delete_and_undo():
        result = bridge.tool('flatcam_objects', action='delete', objects='top')
        assert result['status'] == 'ok' and app.collection.get_by_name('top') is None, result
        assert bridge.tool('flatcam_objects', action='undo')['status'] == 'ok'

    try:
        tool.ui.mcp_button.click()
        bridge.hello('Test AI')
        assert bridge.tool('flatcam_status')['status'] == 'ok'
        delete_and_undo()
        old_token, old_port = tool.mcp.token, tool.mcp.port

        tool.ui.mcp_button.click()
        assert not session_files()
        assert bridge.tool('flatcam_status').startswith('FlatCAM MCP is not running.')

        tool.ui.mcp_button.click()
        changed = tool.mcp.token != old_token and tool.mcp.port != old_port
        assert changed and len(session_files()) == 1
        delete_and_undo()  # without a status call: the binding is still there
        assert not list((tmp_path / 'data').rglob('session-*'))
        errors = bridge.errors.read_text()
        leaked = old_token in errors or tool.mcp.token in errors
        assert not leaked and 'Traceback' not in errors
    finally:
        bridge.process.kill()
        if tool.mcp is not None and tool.mcp.listener.isListening():
            tool.ui.mcp_button.click()


def _bridge_release_cases(tmp_path, app, monkeypatch, subtests):
    """The place of the server with real bridge processes."""
    from appMCP.Bridge import DISCONNECTED
    from appPlugins.ToolAutomation.Tool import PERMISSION_WIDGETS

    app.collection.delete_all()
    _gerber(app, 'top', _BOARD)
    app.history.clear()
    tool = app.automation_tool
    tool.run()
    boxes = {key: getattr(tool.ui, widget) for key, widget in PERMISSION_WIDGETS}
    for box in boxes.values():
        box.setChecked(True)
    monkeypatch.setattr(tool, '_mcp_port', 0)
    bridges = []

    def bridge(name):
        bridges.append(_BridgeProcess(tmp_path / (name + '.txt'), pump=True).hello(name))
        return bridges[-1]

    def works(client):
        result = client.tool('flatcam_status')
        assert result['status'] == 'ok', result

    def in_use(name):
        return 'FlatCAM is in use by %s. Try again in 1 minute, or ask the user to disconnect it.' % name

    try:
        tool.ui.mcp_button.click()
        with subtests.test('bridge: a closed stdin frees the place at once'):
            first, second = bridge('AI one'), bridge('AI two')
            works(first)
            assert second.tool('flatcam_status') == in_use('AI one')
            first.process.stdin.close()
            assert _streamable_wait(lambda: first.process.poll() is not None, 500) and first.process.returncode == 0
            works(second)

        with subtests.test('bridge: a process that ends without DELETE loses the place after the takeover time'):
            third = bridge('AI three')
            second.process.kill()
            second.process.wait(5)
            assert third.tool('flatcam_status') == in_use('AI two')
            monkeypatch.setattr(tool.mcp, 'takeover_timeout', 0.2)
            QTest.qWait(400)
            works(third)
            tool.mcp.takeover_timeout = 60.0

        with subtests.test('bridge: a cleared permission, the same bridge works again and stays bound'):
            boxes['save_file'].setChecked(False)
            assert not tool.mcp.connected
            result = third.tool('flatcam_objects', action='delete', objects='top')
            assert result['status'] == 'ok', result
            assert app.collection.get_by_name('top') is None
            boxes['save_file'].setChecked(True)

        with subtests.test('bridge: the user disconnects'):
            works(third)
            tool.mcp.disconnect_client()
            assert third.tool('flatcam_status') == DISCONNECTED
            works(bridge('AI four'))
            assert third.tool('flatcam_status') == DISCONNECTED
    finally:
        for item in bridges:
            item.process.kill()
        if tool.mcp.listener.isListening():
            tool.ui.mcp_button.click()


def _second_flatcam():
    """The main function of a second FlatCAM process. It reads 'stop', 'start' and 'quit' from stdin."""
    from PyQt6 import QtWidgets
    from appMain import App
    from appPlugins.ToolAutomation.Tool import PERMISSION_WIDGETS, ToolAutomation

    commands = queue.Queue()

    def read():
        for line in sys.stdin:
            commands.put(line.strip())
        commands.put('quit')

    from appHandlers import appHistory

    appHistory.RECORD_IN_HEADLESS = True
    qapp = QtWidgets.QApplication([])
    app = App(qapp=qapp, headless=True)
    ToolAutomation._confirm_dialog = lambda *args: True
    _gerber(app, 'top', _BOARD)
    tool = app.automation_tool
    tool.run()
    for _key, widget in PERMISSION_WIDGETS:
        getattr(tool.ui, widget).setChecked(True)
    tool._mcp_port = 0
    tool.ui.mcp_button.click()
    threading.Thread(target=read, daemon=True).start()
    command = 'start'
    while command != 'quit':
        print('@' + command + (' listening' if tool.mcp.listener.isListening() else ' closed'), flush=True)
        while commands.empty():
            QTest.qWait(10)
        command = commands.get()
        if command != 'quit':
            tool.ui.mcp_button.click()
    tool.mcp.stop()
    if app.pool is not None:
        app.pool.terminate()
        app.pool.join()
    os._exit(0)


class _SecondFlatCAM:
    def __init__(self, errors):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = 'import sys; sys.path[:0] = ["tests", "."]; import test_automation_menu as t; t._second_flatcam()'
        with open(errors, 'wb') as stream:
            self.process = subprocess.Popen(
                [sys.executable, '-c', code], cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stream,
                env=dict(os.environ, QT_QPA_PLATFORM='offscreen',
                         FLATCAM_INSTANCE_NAME='FlatCAM_EVO-test-second-%d' % os.getpid()))
        self.states = queue.Queue()
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.process.stdout:
            if line.startswith(b'@'):
                self.states.put(line.decode().strip())

    def state(self, command=None):
        if command:
            self.process.stdin.write(command.encode() + b'\n')
            self.process.stdin.flush()
        return self.states.get(timeout=40)

    def end(self):
        if self.process.poll() is None:
            try:
                self.process.stdin.write(b'quit\n')
                self.process.stdin.close()
                self.process.wait(20)
            finally:
                self.process.kill()
                self.process.wait(5)


def _two_processes(tmp_path, app, monkeypatch, subtests, sent):
    """The AI saw a project in process A, a second FlatCAM. B is a fake server, C is the server of this process."""
    _session_folder(tmp_path, monkeypatch)
    if app.collection.get_by_name('top') is None:
        _gerber(app, 'top', _BOARD)
        app.history.clear()
    sent.clear()
    tool = app.automation_tool
    tool.run()
    monkeypatch.setattr(tool, '_mcp_port', 0)
    closed = 'Nothing was sent to the machine. The FlatCAM that you used is closed.'
    other = _SecondFlatCAM(tmp_path / 'second.txt')
    bridge = fake = None

    def refused(name, /, **args):
        result = bridge.tool(name, **args)
        assert (result['code'], result['message']) == ('project_changed', closed), result
        assert app.collection.get_by_name('top') is not None and not sent

    def all_refused():
        refused('flatcam_objects', action='delete', objects='top')
        refused('flatcam_machine', action='stop')

    try:
        with subtests.test('2 processes: the bridge is bound to the second FlatCAM'):
            assert other.state() == '@start listening'
            bridge = _BridgeProcess(tmp_path / 'bridge.txt', pump=True).hello('Test AI')
            assert bridge.tool('flatcam_status')['status'] == 'ok'
            assert bridge.tool('flatcam_objects', action='delete', objects='top')['status'] == 'ok'
            assert bridge.tool('flatcam_objects', action='undo')['status'] == 'ok'

        with subtests.test('2 processes: only the server of A stops'):
            folder = mcp_session_dir()
            fake = _FakeFlatCAM(folder, 'b', 'token-b', time.time() + 60)
            assert other.state('stop') == '@stop closed'
            assert bridge.tool('flatcam_objects', action='delete', objects='top').startswith(
                'FlatCAM MCP is not running.')
            assert not fake.seen

        with subtests.test('2 processes: A ends, B gets the instance of A'):
            other.end()
            bridge.tool('flatcam_status')
            instance = fake.seen[-1][1]['X-FlatCAM-Instance']
            assert instance and instance != fake.instance
            fake.stop()
            fake = None

        with subtests.test('2 processes: B ends before the acceptance, C refuses every change'):
            tool.ui.mcp_button.click()
            all_refused()
            status = bridge.tool('flatcam_status')
            assert status['accept'] and 'closed' in status['project_changed'], status
            all_refused()

        with subtests.test('2 processes: the server of C starts again, still refused'):
            tool.ui.mcp_button.click()
            tool.ui.mcp_button.click()
            all_refused()

        with subtests.test('2 processes: after the key the changes work in C'):
            key = bridge.tool('flatcam_status')['accept']
            status = bridge.tool('flatcam_status', accept_project=key)
            assert status['status'] == 'ok' and 'accept' not in status, status
            assert bridge.tool('flatcam_objects', action='delete', objects='top')['status'] == 'ok'
            assert app.collection.get_by_name('top') is None
            assert bridge.tool('flatcam_machine', action='stop')['status'] == 'ok'
            assert sent == ['flatcam_machine_stop']
    finally:
        if bridge is not None:
            bridge.process.kill()
        if fake is not None:
            fake.stop()
        other.end()
        if tool.mcp.listener.isListening():
            tool.ui.mcp_button.click()


def test_bridge_lists_tools_without_flatcam(tmp_path, monkeypatch, subtests):
    monkeypatch.delenv(DataPath.DATA_PATH_ENV, raising=False)
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    folder = mcp_session_dir()
    bridge = _BridgeProcess(tmp_path / 'stderr.txt')
    servers = []

    def server(instance, token, started):
        servers.append(_FakeFlatCAM(folder, instance, token, started))
        return servers[-1]

    def waits(on):
        key = bridge.send('tools/call', dict(name='wait', arguments={}))
        deadline = time.monotonic() + 5
        while not any(request and request.get('params', {}).get('name') == 'wait'
                      for _method, _headers, request in on.seen):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        return key

    not_running = ('FlatCAM MCP is not running. Ask the user to open FlatCAM and press Start MCP in Plugins > '
                   'Automation. Call this tool again only after the user says that it runs.')
    try:
        with subtests.test('closed FlatCAM'):
            result = bridge.answer(bridge.send('initialize', dict(
                protocolVersion='2025-06-18', capabilities={}, clientInfo=dict(name='Test AI', version='1'))))['result']
            assert result['instructions'] == Menu.INSTRUCTIONS and result['protocolVersion'] == '2025-06-18'
            bridge.send('notifications/initialized', notification=True)
            assert bridge.answer(bridge.send('tools/list'))['result']['tools'] == Menu.catalog()
            assert bridge.answer(bridge.send('ping'))['result'] == {}
            assert bridge.answer(bridge.send('server/discover'))['error']['code'] == -32601
            assert bridge.call('flatcam_status') == not_running

        with subtests.test('restart with a new token'):
            first = server('a', 'token-one', 1)
            assert bridge.call('flatcam_status') == 'a flatcam_status'
            headers = first.seen[0][1]
            assert headers['X-FlatCAM-Instance'] is None and headers['X-FlatCAM-Bridge']
            assert first.seen[0][2]['params']['clientInfo']['name'] == 'Test AI'
            first.stop()
            assert bridge.call('flatcam_status') == not_running
            # the same process starts its server again
            second = server('a', 'token-two', 2)
            assert bridge.call('flatcam_status') == 'a flatcam_status'
            assert second.seen[-1][1]['X-FlatCAM-Bridge'] == headers['X-FlatCAM-Bridge']
            second.stop()

        with subtests.test('accepted process'):
            other = server('b', 'token-b', 3)
            assert bridge.call('flatcam_status') == 'b flatcam_status'
            assert other.seen[-1][1]['X-FlatCAM-Instance'] == 'a'
            other.accepts = True
            bridge.call('flatcam_status')
            other.accepts = False
            bridge.call('flatcam_status')
            assert other.seen[-1][1]['X-FlatCAM-Instance'] == 'b'

        with subtests.test('refusals'):
            other.status = [404]
            assert bridge.call('flatcam_status') == 'b flatcam_status'
            other.status = [404, 404]
            assert bridge.call('flatcam_status') == not_running
            other.status = [403]
            assert bridge.call('flatcam_status') == 'The user disconnected this client in FlatCAM.'
            other.status = [409]
            assert bridge.call('flatcam_status') == (
                'FlatCAM is in use by Other client. Try again in 1 minute, or ask the user to disconnect it.')
            other.token = 'not-in-the-file'
            assert bridge.call('flatcam_status') == not_running
            other.token = 'token-b'
            assert bridge.call('flatcam_status') == 'b flatcam_status'

        with subtests.test('cancel'):
            key = waits(other)
            bridge.send('notifications/cancelled', dict(requestId=key), notification=True)
            assert other.hung_up.wait(5)
            assert bridge.call('flatcam_status') == 'b flatcam_status'
            assert key not in bridge.answers

        with subtests.test('stop beside a waiting call'):
            other.seen.clear()
            other.hung_up.clear()
            waits(other)
            assert bridge.call('flatcam_machine') == 'b flatcam_machine'
            assert not other.hung_up.is_set()

        with subtests.test('closed stdin'):
            bridge.process.stdin.close()
            assert bridge.process.wait(5) == 0 and other.hung_up.wait(5)
            assert [headers['Mcp-Session-Id'] for method, headers, _ in other.seen if method == 'DELETE'] == \
                ['session-token-b']

        with subtests.test('broken stdout'):
            # no reader thread: on Windows a close of a pipe that a thread reads waits for that read
            broken = _BridgeProcess(tmp_path / 'broken.txt', reads=False)
            try:
                broken.send('ping')
                assert broken.process.stdout.readline()
                broken.process.stdout.close()
                broken.send('ping')
                assert broken.process.wait(5) == 1
            finally:
                broken.process.kill()

        errors = bridge.errors.read_text() + (tmp_path / 'broken.txt').read_text()
        # the imports of the bridge follow those of the Python start, which a test run can extend
        imports = bridge.errors.read_text().split('| site\n')[-1]
        assert 'appMCP.Menu' in imports and 'PyQt6' not in imports and 'shapely' not in imports
        assert 'Traceback' not in errors and 'token-' not in errors
    finally:
        bridge.process.kill()
        for item in servers:
            if os.path.exists(item.file):
                item.stop()


@pytest.mark.parametrize('change', ['unchanged', 'rpm', 'permission', 'owner', 'cancel', 'stop', 'hold', 'refused'])
def test_machine_spindle_approval_survives_native_question(change):
    from appGUI.MachineQuestion import ask_beside_stop
    from appMCP import Machine
    from appPlugins.ToolGcodeSender.Sender import ToolGCodeSender
    from test_automation_gcode import machine_client

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    connection, sender, job, calls = machine_client()
    parent = QtWidgets.QWidget()
    rpm = QtWidgets.QSpinBox(parent)
    rpm.setRange(0, 20000)
    rpm.setValue(1000)
    sender.ui.spindle_rpm_entry = SimpleNamespace(get_value=rpm.value)
    sender.ui.spindle_button = QtWidgets.QPushButton(parent)
    sender._spindle_on = False
    sender._action_ok = lambda action: True
    sender._late_spindle_stop = lambda: False
    sent = []
    def send(cmd, motion, **kwargs):
        if change == 'refused':
            return False
        sent.append(cmd)
        return True

    sender._send_spindle_command = send
    sender.on_spindle_button = lambda checked, **kwargs: ToolGCodeSender.on_spindle_button(sender, checked, **kwargs)

    def answer():
        boxes = [widget for widget in QtWidgets.QApplication.topLevelWidgets()
                 if isinstance(widget, QtWidgets.QMessageBox) and widget.isVisible()]
        assert len(boxes) == 1
        assert boxes[0].windowModality() == QtCore.Qt.WindowModality.NonModal
        if change == 'rpm':
            rpm.setValue(12000)  # real valueChanged signal while the second question runs
        elif change == 'permission':
            connection.runner.permissions['machine'] = False
        elif change == 'owner':
            connection.app.automation = object()
        elif change in ('stop', 'hold'):
            assert Machine.dispatch(connection, 'flatcam_machine_' + change, {})['status'] == 'ok'
            sender.grbl._grbl_safety_generation += 1
        button = QtWidgets.QMessageBox.StandardButton.No if change == 'cancel' else \
            QtWidgets.QMessageBox.StandardButton.Yes
        boxes[0].button(button).click()

    def plate():
        QtCore.QTimer.singleShot(0, answer)
        return ask_beside_stop(parent, 'Tool change', 'Is the plate off the board?')

    sender._plate_removed_ok = plate
    try:
        result = Machine.dispatch(connection, 'flatcam_machine_spindle', dict(enabled=True))
        if change == 'unchanged':
            assert result['status'] == 'ok' and sent == ['M3 S1000'], result
        else:
            assert result['status'] == 'error' and sent == [], result
        if change in ('stop', 'hold'):
            assert calls[0][0] == ('on_stream_stop' if change == 'stop' else '_on_hold_button')
    finally:
        parent.deleteLater()


@pytest.mark.parametrize('path', ['idle', 'stream'])
@pytest.mark.parametrize('change', ['permission', 'owner', 'rpm', 'hold', 'state', 'external', 'recovery'])
def test_machine_spindle_rechecks_actual_worker_and_fresh_retry(path, change):
    from appMCP import Machine
    from grbl_stream_helpers import make_stream_tool, FakeGrbl
    from test_automation_gcode import machine_client

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    connection, fields, job, calls = machine_client()
    fake = FakeGrbl()
    tool = make_stream_tool(fake)
    original_app = tool.app
    tool.app = connection.app
    tool.grbl.app = tool.app
    tool.app.grbl_sender_tool = tool
    tool.app.inform = original_app.inform
    tool.app.log = original_app.log
    tasks = []
    tool.app.worker_task = SimpleNamespace(emit=tasks.append)
    tool.ui = fields.ui
    parent = QtWidgets.QWidget()
    rpm = QtWidgets.QSpinBox(parent)
    rpm.setRange(0, 20000)
    rpm.setValue(1000)
    rpm.valueChanged.connect(lambda value: tool._spindle_rpm_changed(value))
    gui_thread = threading.get_ident()

    def value():
        assert threading.get_ident() == gui_thread, 'worker read a Qt widget'
        return rpm.value()

    tool.ui.spindle_rpm_entry = SimpleNamespace(get_value=value)
    tool.ui.spindle_button = QtWidgets.QPushButton(parent)
    tool._spindle_on = False
    tool._action_ok = lambda action: True
    tool.action_allowed = lambda action: None
    tool._machine_situation = lambda: path
    tool._plate_removed_ok = lambda: True
    tool._late_spindle_stop = lambda: False
    runner = connection.runner

    def work():
        failures = []

        def run():
            try:
                if path == 'stream':
                    tool.service_stream_spindle(tool.grbl._grbl_op)
                else:
                    tasks.pop(0)['fcn']()
            except BaseException as exc:
                failures.append(exc)

        worker = threading.Thread(target=run)
        worker.start()
        worker.join(5)
        assert not worker.is_alive()
        assert not failures, failures

    try:
        if path == 'stream':
            assert tool.grbl._grbl_reserve('stream', motion=True) is not None
        assert Machine.dispatch(connection, 'flatcam_machine_spindle', dict(enabled=True))['status'] == 'ok'
        if change == 'permission':
            runner.permissions['machine'] = False
        elif change == 'owner':
            connection.app.automation = object()
        elif change == 'rpm':
            rpm.setValue(12000)
        elif change == 'hold':
            generation = tool.grbl._grbl_safety_generation
            tool._on_hold_button()
            assert b'!' in fake.written
            assert tool.grbl._grbl_safety_generation == generation
        elif change == 'state':
            tool.grbl._controller_state = 'Door'
        elif change == 'external':
            tool.grbl._grbl_mpg_owned = True
        else:
            tool.grbl._grbl_recovery = 'needs_reset'
        work()
        assert b'M3 S1000\n' not in fake.written

        runner.permissions['machine'] = True
        connection.app.automation = runner
        rpm.setValue(1000)
        tool._hold_requested = False
        tool.grbl._controller_state = fake.state = 'Idle'
        tool.grbl._grbl_mpg_owned = False
        tool.grbl._grbl_recovery = None
        tool.grbl._controller_state_time = time.monotonic()
        assert Machine.dispatch(connection, 'flatcam_machine_spindle', dict(enabled=True))['status'] == 'ok'
        work()
        assert fake.written.count(b'M3 S1000\n') == 1
    finally:
        if tool.grbl._grbl_op is not None:
            tool.grbl._grbl_release(tool.grbl._grbl_op)
        parent.deleteLater()


@pytest.mark.parametrize('case', ['on', 'dwell', 'off_step', 'revoked', 'button'])
def test_spindle_request_reaches_the_controller_of_a_running_job_only_while_approved(case, monkeypatch):
    from appMCP import Machine
    from appPlugins.Common.grbl.grbl_client import StepGate
    from grbl_stream_helpers import make_stream_tool, HookFake, ended_how, gcode
    from test_automation_gcode import machine_client

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    monkeypatch.setattr(Machine, 'ask_beside_stop', lambda *args, **kwargs: True)   # the operator answers Yes
    connection = machine_client()[0]
    fake = HookFake()
    tool = make_stream_tool(fake, source=gcode(30))
    ui = tool.ui
    ui.controller_combo.currentData.return_value = 'virtual_grbl'
    ui.connection_combo.currentData.return_value = 'serial'
    ui.com_list_combo.currentText.return_value = 'COM9'
    ui.baudrates_list_combo.currentText.return_value = '115200'
    ui.network_host_entry.get_value.return_value = 'localhost'
    ui.network_port_entry.get_value.return_value = 23
    ui.jog_fr_entry.get_value.return_value = 100
    ui.spindle_rpm_entry.get_value.return_value = 1000
    ui.spindle_button.isChecked.return_value = False
    tool._spindle_on = case == 'off_step'
    tool._plate_removed_ok = lambda: True
    connection.app.grbl_sender_tool = tool
    command = b'M5\n' if case == 'off_step' else b'M3 S1000\n'
    seen = {}

    def request():
        if case == 'button':
            tool.on_spindle_button(True)
            return
        if case == 'dwell':     # GRBL reports Idle in a G4 of the job: the request in the queue stays approved
            tool.grbl._controller_state = 'Run'
        seen['answer'] = Machine.dispatch(connection, 'flatcam_machine_spindle', dict(enabled=case != 'off_step'))
        if case == 'dwell':
            tool.grbl._controller_state = 'Idle'
        if case == 'revoked':
            connection.runner.permissions['machine'] = False

    if case == 'off_step':
        tool._step_gate = StepGate()
        tool._step_gate.enabled = True
        real_wait = tool._on_step_wait

        def on_step_wait(index):
            real_wait(index)
            if index == 0:
                tool._step_gate.release()
                return
            request()
            tool._step_gate.enabled = False

        tool._on_step_wait = on_step_wait
    else:
        fake.actions[('G1 X05.000 Y0.000 F100', 1)] = request

    # a lost step would wait for the operator without a limit
    end, real_readline = time.monotonic() + 10, fake.readline

    def readline():
        if time.monotonic() > end:
            raise OSError('the stream did not finish')
        return real_readline()

    fake.readline = readline
    tool.on_start()

    assert ended_how(tool) == 'finished'
    assert b'!' not in fake.written and b'\x18' not in fake.written
    assert fake.written.count(b'G1 X29.000 Y0.000 F100\n') == 1
    assert fake.written.count(command) == (0 if case == 'revoked' else 1)
    if case == 'revoked':   # the operator hears of the command that was not sent, not only the console
        assert any('[ERROR' in str(call.args[0]) and 'M3 S1000' in str(call.args[0])
                   for call in tool.app.inform.emit.call_args_list)
    if case != 'button':
        assert seen['answer']['status'] == 'ok'


@pytest.mark.parametrize('allowed', [True, False])
def test_spindle_request_refused_while_the_job_drains_does_not_fail_it(allowed):
    from grbl_stream_helpers import make_stream_tool, FakeGrbl
    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    fake = FakeGrbl()
    tool = make_stream_tool(fake)
    op = tool.grbl._grbl_reserve('stream', motion=True)
    try:
        op.spindle_commands = collections.deque([('M3 S1000', lambda: None if allowed else 'Approval expired.')])
        assert tool.grbl._grbl_wait_idle(op)
        assert not op.failed
        assert fake.written.count(b'M3 S1000\n') == (1 if allowed else 0)
    finally:
        tool.grbl._grbl_release(op)


def native_machine_client(tool, monkeypatch, ask=False):
    """A client of a real Sender; the approval question is not the subject here."""
    from appMCP import Approvals, Machine

    if not ask:
        monkeypatch.setattr(Approvals, 'asks', lambda *args: False)
    runner = SimpleNamespace(session=None, permissions=dict(inspect=True, machine=True))
    app = SimpleNamespace(automation=runner, call_source='app', grbl_sender_tool=tool, app_units='MM', decimals=3,
                          automation_tool=SimpleNamespace(_confirm_dialog=lambda text: True), ui=None)

    def require(category):
        if not runner.permissions.get(category):
            raise PermissionError('%s is off' % category)

    client = SimpleNamespace(app=app, runner=runner, session=None, workflow=None, require=require)
    tool.grbl._grbl_connected = True
    tool.grbl._controller_state_time = time.monotonic()
    return lambda action, **args: Machine.dispatch(client, 'flatcam_machine_' + action, args), client


@pytest.mark.parametrize('action, fault', [
    ('jog', None), ('jog', 'mpg'), ('jog', 'dirty'), ('jog', 'tool_busy'), ('hold', None), ('hold', 'port'),
    ('stop', None), ('stop', 'port'), ('stop', 'reset_lost'), ('start', None), ('start', 'mpg'), ('hold', 'held_jog')])
def test_machine_action_that_the_sender_did_not_send_is_an_error(action, fault, monkeypatch):
    import serial
    from grbl_stream_helpers import make_stream_tool, FakeGrbl, gcode

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    fake = FakeGrbl()
    tool = make_stream_tool(fake, source=gcode(3))
    tool.app.app_units, tool.app.decimals = 'MM', 3
    tool.ui.jog_fr_entry.get_value.return_value = 100.0
    tool.ui.jog_step_entry.get_value.return_value = 1.0
    tool.grbl._controller_state = 'Run' if action in ('hold', 'stop') else 'Idle'
    if fault == 'mpg':
        tool.grbl._grbl_mpg_owned = True
    elif fault == 'dirty':
        tool.grbl._grbl_stream_dirty = True
    elif fault == 'tool_busy':
        assert tool.grbl._grbl_reserve('stream', motion=True)
        tool.grbl._grbl_tool_change_pending = tool.grbl._grbl_tool_command_busy = True
        tool.grbl._controller_state = 'Tool'
    if fault == 'held_jog':     # a jog that the adapter itself runs (E-Cut): its cancel is not confirmed
        assert tool.grbl._grbl_reserve('continuous jog', motion=True)
        fake.stop_jog = MagicMock(side_effect=OSError('not confirmed'))
        tool._continuous_jog, tool._native_jog, tool._continuous_jog_timer = (fake, MagicMock()), None, MagicMock()
    elif action in ('hold', 'stop'):      # GRBL ignores '!' in a home cycle: there only the reset byte stops it
        assert tool.grbl._grbl_reserve('home' if fault == 'reset_lost' else 'stream', motion=True)
    if action == 'jog':     # the jog takes its step from the approval
        ui = tool.ui
        for name, value in (('controller_combo', 'virtual_grbl'), ('connection_combo', 'serial'),
                            ('com_list_combo', 'COM9'), ('baudrates_list_combo', '115200'),
                            ('network_host_entry', 'localhost'), ('network_port_entry', 23)):
            widget = getattr(ui, name)
            widget.get_value.return_value = widget.currentText.return_value = value
            widget.currentData.return_value = value
    dispatch = native_machine_client(tool, monkeypatch, ask=action == 'jog')[0]
    if fault == 'port':
        def broken(data):
            raise serial.SerialException('write failed')

        fake.write = broken
    elif fault == 'reset_lost':
        write = fake.write

        def no_reset(data):
            if bytes(data) == b'\x18':
                raise serial.SerialException('write failed')
            return write(data)

        fake.write = no_reset
    args = dict(direction='xplus', step_mm=1) if action == 'jog' else dict(job='job') if action == 'start' else {}

    answer = dispatch(action, **args)

    sent = dict(jog=b'$J=', hold=b'!', stop=b'!', start=b'G1 X02.000')[action]
    if fault is None:
        assert answer['status'] == 'ok', answer
        assert any(sent in data for data in fake.written)
    else:
        assert answer['status'] == 'error', answer
        if fault not in ('held_jog', 'reset_lost'):     # those send a feed hold nevertheless
            assert not any(sent in data for data in fake.written)
        if action in ('hold', 'stop'):
            assert 'can still move' in answer['message']


@pytest.mark.parametrize('action', ['hold', 'stop'])
@pytest.mark.parametrize('case', ['simulation', 'disconnected', 'permission'])
def test_machine_hold_stop_names_the_emergency_stop_only_for_a_lost_byte(action, case, monkeypatch):
    from grbl_stream_helpers import make_stream_tool, FakeGrbl, gcode

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    fake = FakeGrbl()
    tool = make_stream_tool(fake, source=gcode(3))
    tool.app.app_units, tool.app.decimals = 'MM', 3
    tool.grbl._controller_state = 'Run'
    if case == 'permission':
        assert tool.grbl._grbl_reserve('stream', motion=True)
    dispatch, client = native_machine_client(tool, monkeypatch)
    dialog = None
    if case in ('simulation', 'disconnected'):
        tool.grbl.grbl_ser_port, tool.grbl._grbl_connected, tool.grbl._controller_state = None, False, None
    if case == 'simulation':
        dialog = tool._simulation = MagicMock()
        dialog.running, dialog.controller.paused = True, False
    elif case == 'permission':
        client.runner.permissions['machine'] = False

    answer = dispatch(action)

    if case == 'simulation':
        assert answer['status'] == 'ok', answer
        (dialog.pause_resume if action == 'hold' else dialog.stop).assert_called_once_with()
    else:
        assert answer['status'] == 'error', answer
        assert 'can still move' not in answer['message']
    assert b'!' not in fake.written and b'\x18' not in fake.written


@pytest.mark.parametrize('wait', ['plate_question', 'preparation'])
@pytest.mark.parametrize('change', ['none', 'permission', 'owner'])
def test_machine_resume_writes_only_while_it_is_still_approved(wait, change, monkeypatch):
    from test_sender_rules import PLATE_REMOVABLE, coolant_pause, coolant_program, in_job, tool_setup

    qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    if wait == 'plate_question':
        tool, fake = tool_setup(PLATE_REMOVABLE)
        in_job(tool, fake, 'Hold')
        first_byte = b'~'
    else:
        tool, fake = coolant_pause(coolant_program(''))
        first_byte = b'X30\n'
    dispatch, client = native_machine_client(tool, monkeypatch)

    def the_wait():
        # a minute passes: a late but unchanged approval is still good
        monkeypatch.setattr(time, 'monotonic', lambda real=time.monotonic: real() + 60)
        if change == 'permission':
            client.runner.permissions['machine'] = False
        elif change == 'owner':
            client.app.automation = object()

    if wait == 'plate_question':
        tool._plate_removed_ok = lambda: the_wait() or True
    else:
        prepare = tool._prepare_tool_resume

        def slow_prepare(*args):
            prepared = prepare(*args)
            the_wait()
            return prepared

        tool._prepare_tool_resume = slow_prepare
    start = len(fake.written)

    answer = dispatch('resume')

    assert (first_byte in fake.written[start:]) is (change == 'none'), answer
    if wait == 'plate_question':
        assert answer['status'] == ('ok' if change == 'none' else 'error')
