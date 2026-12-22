import threading
from types import SimpleNamespace

import pytest
from shapely.geometry import Point, LineString, box

from test_automation import real_app


def cam_client(app):
    return SimpleNamespace(app=app, targets=lambda args: [
        app.collection.get_by_name(name) for name in args['names']])


def source(app, name, kind='gerber'):
    def initialize(obj, app_obj):
        obj.units = app.app_units
        if kind == 'excellon':
            obj.tools = {1: dict(tooldia=1.0, drills=[Point(2, 2)],
                                slots=[(Point(3, 3), Point(5, 3))])}
            obj.create_geometry()
        else:
            shape = box(0, 0, 8, 6)
            if kind == 'gerber':
                obj.solid_geometry = [shape]
                obj.follow_geometry = [LineString([(0, 0), (8, 0), (8, 6), (0, 6), (0, 0)])]
                obj.tools = {
                    10: dict(type='C', size=2.0, geometry=[
                        dict(solid=Point(2, 2).buffer(1), follow=Point(2, 2))]),
                    0: dict(type='REG', geometry=[dict(solid=shape, follow=shape.exterior)])}
            else:
                obj.tools = {1: dict(tooldia=0.5, data=dict(obj.obj_options), solid_geometry=[shape])}
    return app.app_obj.new_object(kind, name, initialize, plot=False)


CAM_OPERATIONS = [
    ('isolate', 'gerber', dict(dia=[0.2], passes=1, combine=True, check_valid=False)),
    ('copper_clear', 'gerber', dict(tooldia=[0.5], margin=1.0, all=True, method='seed')),
    ('paint', 'geometry', dict(tooldia=[0.5], all=True, method='seed')),
    ('cutout', 'gerber', dict(type='rect', dia=0.8, margin=0.2, gaps='TB', gapsize=1.0)),
    ('mill_drills', 'excellon', dict(tooldia=0.5)),
    ('mill_slots', 'excellon', dict(tooldia=0.5)),
    ('panelize', 'gerber', dict(rows=2, columns=2, spacing_columns=1.0, spacing_rows=1.0)),
    ('follow', 'gerber', dict(tooldia=0.2)),
    ('extract', 'gerber', dict(type='drills', method='fixed', dia=0.8)),
    ('etch_compensate', 'gerber', dict(mode='manual', offset=12.0)),
]


def test_cam_creates_completed_native_objects(real_app, subtests):
    from appMCP.Cam import dispatch

    app = real_app
    for operation, kind, settings in CAM_OPERATIONS:
        with subtests.test(operation):
            src = source(app, 'cam_' + operation, kind)
            outname = 'cam_result_' + operation
            result = dispatch(cam_client(app), 'flatcam_' + operation,
                              dict(names=[src.obj_options['name']], outnames=[outname], units='mm',
                                   settings=settings))
            assert result['status'] == 'ok', result
            assert result['created']
            for name in result['created']:
                obj = app.collection.get_by_name(name)
                assert obj is not None
                assert obj.bounds()[2] > obj.bounds()[0]
            assert src in app.collection.get_list()
            if operation == 'panelize':
                assert obj.bounds() == pytest.approx((0, 0, 17, 13))
            elif operation == 'extract':
                assert obj.kind == 'excellon'
                assert next(iter(obj.tools.values()))['tooldia'] == pytest.approx(0.8)
            elif operation == 'etch_compensate':
                assert obj.bounds()[0] < src.bounds()[0]


def test_cam_validation_is_before_creation(real_app):
    from appMCP.Cam import dispatch

    app = real_app
    src = source(app, 'cam_validation')
    client = cam_client(app)
    request = dict(names=[src.obj_options['name']], outnames=['cam_validated'], units='mm',
                   settings=dict(dia=[0.2], passes=1))
    before = len(app.collection.get_list())
    for changes in (dict(units='meters'), dict(outnames=[src.obj_options['name']]),
                    dict(settings=dict(dia=[float('nan')])),
                    dict(settings=dict(dia=['__import__("os")'])),
                    dict(settings=dict(filename='forbidden')),
                    dict(settings=dict(dia=[0.1] * 20, passes=100, combine=False)),
                    dict(settings=dict(passes=True)), dict(outnames=['../escape'])):
        result = dispatch(client, 'flatcam_isolate', dict(request, **changes))
        assert result['status'] == 'error', result
        assert len(app.collection.get_list()) == before


def test_cam_units_convert_settings(real_app):
    from appMCP.Cam import dispatch

    app = real_app
    src = source(app, 'cam_units')
    result = dispatch(cam_client(app), 'flatcam_follow',
                      dict(names=[src.obj_options['name']], outnames=['cam_units_result'], units='in',
                           settings=dict(tooldia=0.01)))
    assert result['status'] == 'ok', result
    obj = app.collection.get_by_name(result['created'][0])
    assert next(iter(obj.tools.values()))['tooldia'] == pytest.approx(0.254)


def test_cam_batch_reports_partial_failure_without_queued_success(real_app, monkeypatch, subtests):
    from appMCP.Cam import dispatch

    app = real_app
    first = source(app, 'cam_batch_first')
    second = source(app, 'cam_batch_second')
    # A Gerber with no centerlines cannot be followed, while the first target can.
    second.follow_geometry = []
    second.tools = {}
    result = dispatch(cam_client(app), 'flatcam_follow', dict(
        names=[first.obj_options['name'], second.obj_options['name']],
        outnames=['cam_batch_output_first', 'cam_batch_output_second'], units='mm',
        settings=dict(tooldia=0.2)))
    assert result['status'] == 'error', result
    assert result['completed'] == [first.obj_options['name']]
    assert result['created'] == ['cam_batch_output_first']
    assert app.collection.get_by_name('cam_batch_output_first') is not None
    assert app.collection.get_by_name('cam_batch_output_second') is None

    def empty(obj, app_obj):
        obj.units = app.app_units
        obj.solid_geometry = []
        obj.follow_geometry = []
        obj.tools = {}

    app.app_obj.new_object('gerber', 'cause_empty', empty, plot=False)
    source(app, 'cause_gerber')
    source(app, 'cause_geometry', 'geometry')
    source(app, 'cause_excellon', 'excellon')
    failures = (
        ('cutout', 'cause_gerber', dict(type='rect', dia=0.8, gaps='8', gapsize=20.0), 'gaps do not fit'),
        ('cutout', 'cause_empty', dict(dia=0.8, gaps='4', gapsize=1.0), 'No geometry'),
        ('isolate', 'cause_empty', dict(dia=[0.2]), 'Empty Geometry'),
        ('paint', 'cause_geometry', dict(tooldia=[50.0], all=True), 'tool diameter is too big'),
        ('copper_clear', 'cause_gerber', dict(tooldia=[50.0], all=True), 'tool diameter is too big'),
    )
    for index, (operation, name, settings, cause) in enumerate(failures):
        with subtests.test('the cause of a refused job', operation=operation, source=name):
            result = dispatch(cam_client(app), 'flatcam_' + operation, dict(
                names=[name], outnames=['cause_out_%d' % index], units='mm', settings=settings))
            assert result['status'] == 'error', result
            assert cause in result['message'], result['message']

    for command, cause in (
            ('cutout cause_gerber -type rect -dia 0.8 -gaps 8 -gapsize 20', 'gaps do not fit'),
            ('paint cause_geometry -tooldia 50 -all 1', 'tool diameter is too big'),
            ('isolate cause_empty -dia 0.2', 'Empty Geometry'),
            ('ncc cause_gerber -tooldia 50 -all', 'tool diameter is too big'),
            ('drillcncjob cause_excellon -drillz -1 -toolchangexy a', 'coordinates like x,y. Got: a')):
        with subtests.test('the Tcl error gives the cause', command=command):
            with pytest.raises(Exception, match=cause):
                app.shell.tcl.eval(command)

    with subtests.test('the error of a job in another thread is not the cause'):
        def cutout_beside_another_job(*args):
            other = threading.Thread(target=app.inform.emit, args=('[ERROR_NOTCL] Text of another job',))
            other.start()
            other.join()
            return []

        monkeypatch.setattr(app.cutout_tool, 'rect_cutout_handler', cutout_beside_another_job)
        result = dispatch(cam_client(app), 'flatcam_cutout', dict(
            names=['cause_gerber'], outnames=['cause_other'], units='mm',
            settings=dict(type='rect', dia=0.8, gaps='4', gapsize=1.0)))
        assert result['status'] == 'error', result
        assert 'another job' not in result['message']
        assert 'No geometry' in result['message']


def test_cam_isolation_separate_passes_and_selected_targets(real_app, monkeypatch):
    from appMCP.Gerber import Client

    app = real_app
    src = source(app, 'cam_separate')
    client = Client(app)
    monkeypatch.setattr(app.automation, 'permissions', dict(inspect=True, settings=True, create=True))
    client.call('flatcam_select_object', dict(name=src.obj_options['name']))
    original = app.options['tools_iso_passes']
    client.call('flatcam_override_preference', dict(key='tools_iso_passes', value=2))
    result = client.call('flatcam_isolate', dict(
        selected=True, outnames=['cam_separate_output'], units='mm',
        settings=dict(dia=[0.2], overlap=20, combine=False, check_valid=False)))
    assert app.options['tools_iso_passes'] == original
    assert result['status'] == 'ok', result
    assert len(result['created']) == 2
    outputs = [app.collection.get_by_name(name) for name in result['created']]
    assert all(obj is not None for obj in outputs)
    assert outputs[0].bounds() != outputs[1].bounds()
