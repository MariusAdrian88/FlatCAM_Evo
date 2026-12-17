"""Merged from: test_milling_single_geometry_tools: A single-geometry Milling job with 2 or more tools had the paths of the earlier tools in its G-code again.; test_milling_lifecycle: ; test_milling_old_tool_data: The CNC job of the Milling plugin (and of the Tcl 'cncjob' command) reads the 'tools_mill_*' options from the tool; test_milling_target_settings: Issue #41: the Milling plugin took the general job settings of a multi-geometry job (preprocessor, End Z, toolchange,; test_milling_apply_param_to_all: Milling Tool: 'Apply parameters to all tools' reads the tools table of the current target.
"""

import importlib
import re
import pytest
import os
import math
from collections import Counter
from types import SimpleNamespace
from unittest.mock import Mock, patch
from shapely.geometry import LineString, Polygon, box
from appObjects.CNCJobObject import CNCJobObject
from camlib import deepcopy_keep_geometry, Geometry, CNCjob
from appPlugins.ToolMilling import ToolMilling
from tests.helpers_objects import make_app_0b as make_app
from contextlib import nullcontext
from copy import deepcopy
from PyQt6 import QtWidgets, QtCore
from shapely import Point
from defaults import AppDefaults
from preprocessors.GRBL_11 import GRBL_11
from preprocessors.GRBL_laser import GRBL_laser
from preprocessors.GRBL_laser_z import GRBL_laser_z
from preprocessors.Line_xyz import Line_xyz
from preprocessors.default import default
from appGUI.GUIElements import FCTable


# ==============================================================================================================
# test_milling_single_geometry_tools: A single-geometry Milling job with 2 or more tools had the paths of the earlier tools in its G-code again.
# ==============================================================================================================

# 3 paths with 9 X-Y cut moves in all (4 + 4 + 1)
PATHS = [Polygon([(0, 0), (10, 0), (10, 5), (0, 5)]).exterior,
         Polygon([(20, 0), (30, 0), (30, 5), (20, 5)]).exterior,
         LineString([(0, 10), (30, 10)])]

N_PATHS = 3

CUT_MOVES = 9

@pytest.mark.parametrize('pp_name, toolchange, startz', [('default', False, ''), ('default', True, 1.0),
                                                         ('GRBL_laser', True, '')])
def test_two_tool_milling_golden(pp_name, toolchange, startz):
    import hashlib
    from tests.test_cncjob_export_gcode import gcode_job, milling_tools
    job = gcode_job(pp_name)
    tools = milling_tools([LineString([(1, 2), (3, 4)])], tools_mill_ppname_g=pp_name,
                          tools_mill_startz=startz, tools_mill_toolchangez=15,
                          tools_mill_toolchangexy='10, 20')
    tools[2] = milling_tools([LineString([(5, 6), (7, 8)])], **tools[1]['data'])[1]
    output = []
    for uid in tools:
        code, header = job.geometry_tool_gcode_gen(uid, tools, (0, 0), (9, 10), 0,
                                                  is_first=uid == 1, is_last=uid == 2,
                                                  toolchange=toolchange)
        output.append(header + code)
    digest = hashlib.sha256(''.join(output).encode()).hexdigest()
    if pp_name == 'GRBL_laser':
        expected = ('c5e42e6787274ea43ab8a24ece313b81f601a6e9f02b4c3c393b768bd7f7ecac' if toolchange else
                    'bbf5910546ea708b8e86bd44ac3eec7207963f3874298ad7c72c19c6b03df7af')
    else:
        expected = {
            (False, ''): '21bbb21e36dbfdca718637f6f189ec75a6678e6a116862bdf5daef181bfb52b3',
            (True, ''): '4a40c95fb8763341b195161d1ae5f182784d64869c968ab85d2bb774117812ac',
            (False, 1.0): '067a74c13e3c14b3d0bfbffd49e6ab35fc5ac1b80d7b34442e115d50f97b63ab',
            (True, 1.0): '73eea86b50265ba98ce232ae3c6929d9a9157c4eb527530af763a9d30f3a2c84',
        }[toolchange, startz]
    assert digest == expected

class MillingHarness(SimpleNamespace):
    """The real ToolMilling methods, without the application GUI."""
    def __getattr__(self, name):
        member = getattr(ToolMilling, name)
        # class constants (Geometry.SCAN_BAND_LINES) are values, not methods
        return member.__get__(self, type(self)) if hasattr(member, '__get__') else member

def preprocessor(name):
    return getattr(importlib.import_module('preprocessors.' + name), name)()

def tool_data(app, uid, pp, min_power=0):
    data = {key: value for key, value in app.options.items() if key.startswith('tools_mill_')}
    data.update(tools_mill_tooldia=0.1 * uid, tools_mill_offset_type=0, tools_mill_ppname_g=pp,
                tools_mill_travelz=2.0, tools_mill_multidepth=False, tools_mill_toolchange=False,
                tools_mill_optimization_type='R', tools_mill_feedrate=100.0 * uid, tools_mill_min_power=min_power,
                # each tool is told apart by its Cut Z (mill) or by its power (laser)
                tools_mill_cutz=0.0 if 'laser' in pp else -0.05 * uid, tools_mill_spindlespeed=100 * uid)
    return data

def milling_job(n_tools, pp='default', min_power=(), from_tcl=False, data=None, per_tool=None,
                attrs=None, separate_selection=False, ui=None, travels=None, drop=(), options=None, pps=(),
                router=None, target=None, dias=None):
    """The job of the real Milling code. data / per_tool: tool data of every tool / of the tool uid; attrs: methods
    of the plugin to replace; separate_selection: the selected tools are a copy of the tools of the object, as in the
    plugin; travels: receives the start point of every travel; dias: the tool diameters (else 0.1 mm * uid). A job
    that fails comes back as 'fail'."""
    app = target.app if target is not None else make_app()
    app.preprocessors = {name: preprocessor(name) for name in ('default', pp, *pps)}
    app.options.update(options or {})
    app.dec_format = lambda value, decimals: round(value, decimals)

    def travel_coordinates(**kw):
        if travels is not None:
            travels.append(kw['start_point'])
        if router is not None:
            return router(**kw)
        return [(None, kw['end_point'])]

    app.exc_areas = SimpleNamespace(exclusion_areas_storage=[], travel_coordinates=travel_coordinates)
    app.regFK, app.inform_no_echo = Mock(), Mock()
    if target is None:
        app.ui = Mock()
    tools = {uid: {'tooldia': 0.1 * uid, 'solid_geometry': list(PATHS),
                   'data': {**tool_data(app, uid, pp, min_power[uid - 1] if min_power else 0),
                            **(data or {}), **(per_tool or {}).get(uid, {})}}
             for uid in range(1, n_tools + 1)}
    for uid, tool in tools.items():
        for key in drop:
            tool["data"].pop(key, None)
        if dias:
            tool['tooldia'] = tool['data']['tools_mill_tooldia'] = dias[uid - 1]
    source = target if target is not None else SimpleNamespace(
        tools=tools, solid_geometry=list(PATHS),
        obj_options=dict(tools[1]['data'], name='board', xmin=0, ymin=0, xmax=30, ymax=10))
    if target is not None:
        tools = target.tools
        for uid, tool in tools.items():
            tool['data'].update(tool_data(app, uid, pp))
            tool['data']['tools_mill_tooldia'] = tool['tooldia']
    jobs = []

    def new_object(kind, name, initializer, **kwargs):
        with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
            job = CNCJobObject(name, app)
        result = initializer(job, app)
        if result == 'fail' or result is False:
            return 'fail'
        assert result is None
        jobs.append(job)
        return job

    milling = MillingHarness(app=app, target_obj=source, units='MM', decimals=4, circle_steps=64,
                             sel_tools=deepcopy_keep_geometry(tools) if separate_selection else tools,
                             new_object=new_object, **(attrs or {}),
                             ui=ui or SimpleNamespace(toolchange_cb=SimpleNamespace(get_value=lambda: False)))
    result = milling.generate_cnc_job_handler(from_tcl=from_tcl, use_thread=False, plot=False)
    if not jobs:
        assert result == 'fail'
        return app, 'fail'
    job = jobs[0]
    job.gc_header = ''
    return app, job

def test_milling_clearing_source_survives_project_reopen_but_not_replacement(tmp_path):
    from appCommon.ProjectFile import load_project_file
    from appHandlers.appIO import appIO
    from appObjects.GerberObject import GerberObject
    from camlib import dict2obj
    from tests.helpers_objects import make_app as make_project_app, make_gerber
    from tests.test_isolation import run_isolate

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        app = make_project_app()
        copper = make_gerber(app, name='copper')
        paths = run_isolate(app, copper, outname='paths')[0]['paths']
        assert paths.obj_options['source_uid'] == copper.obj_options['object_uid']
        paths.obj_options.update(zip(('xmin', 'ymin', 'xmax', 'ymax'), paths.bounds()))
        app, job = milling_job(1, target=paths)
        assert isinstance(job, CNCJobObject), app.inform.mock_calls[-5:]
        app.collection.get_list.return_value = [copper, paths, job]
        app.collection.get_active.return_value = None
        path = str(tmp_path / 'project.FlatPrj')
        io = appIO(app)
        assert io.save_project(path, silent=True), app.log.mock_calls[-5:]
        project = load_project_file(path, object_hook=dict2obj)
        classes = {obj.kind: type(obj) for obj in (copper, paths, job)}
        restored = []

        def restore(kind, name, initialize, *args, **kwargs):
            obj = classes[kind](name, app)
            if initialize(obj, app) == 'fail':
                return 'fail'
            restored.append(obj)
            return obj

        app.app_obj.new_object.side_effect = restore
        app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
        io.restore_project_objects(project, path, True, False)
        copper, paths, job = restored
        app.collection.get_list.return_value = restored
        assert job.obj_options['source_operation'] == 'isolation'
        assert job.get_source_object() is copper
        copper.obj_options['name'] = 'renamed copper'
        assert job.get_source_object() is copper
        app.collection.get_list.return_value = [paths, job, GerberObject('renamed copper', app)]
        assert job.get_source_object() is None
        assert job.obj_options['source_operation'] == 'isolation'


def test_clearing_join_and_copy_keep_only_shared_provenance():
    from appObjects.GeometryObject import GeometryObject

    app = make_app()
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        copper, iso, ncc, plain, result, copied = [GeometryObject(name, app) for name in
                                                  ('copper', 'iso', 'ncc', 'plain', 'result', 'copied')]
    for obj, operation in ((iso, 'isolation'), (ncc, 'ncc')):
        obj.obj_options['source_operation'] = operation
        obj.record_source(copper)
    iso.record_source(copper)
    GeometryObject.merge([iso, ncc], result)
    assert result.obj_options['source_operation'] == 'mixed_clearing'
    assert result.obj_options['source_uid'] == iso.obj_options['source_uid']
    GeometryObject.merge([iso, plain], result)
    assert not {'source_operation', 'source_uid'} & result.obj_options.keys()
    copper.record_source(plain)
    copied.copy_from(copper)
    app.collection.get_list.return_value = [copper, iso, ncc, plain, result, copied]
    iso.record_source(copied)
    assert iso.get_source_object() is copied
    copied.offset((1, 1))
    assert iso.get_source_object() is copied
    assert copied.obj_options['source_uid'] == copper.obj_options['source_uid']
    assert iso.obj_options['source_uid'] != ncc.obj_options['source_uid']

def exported(job):
    """The text of the exported file (File -> Save CNC Code, Tcl write_gcode, View Source)."""
    return job.export_gcode(to_file=True).getvalue()

def tool_marks(gcode, laser=False):
    """How many paths each tool has in the G-code: the plunges to its Cut Z (mill) or the laser on lines with its
    power (laser)."""
    if laser:
        return Counter(re.findall(r'^M0?3 S(\d+)(?:\.0+)?$', gcode, re.MULTILINE))
    return Counter(re.findall(r'^G0?1 Z(-\d+\.\d+)$', gcode, re.MULTILINE))

def cut_moves(gcode):
    return len(re.findall(r'^G0?1 X', gcode, re.MULTILINE))

def expected_marks(tool_numbers, laser=False):
    return Counter({('%d' % (100 * k) if laser else '%.4f' % (-0.05 * k)): N_PATHS for k in tool_numbers})

@pytest.mark.parametrize('pp', ['default', 'GRBL_laser'])
@pytest.mark.parametrize('n_tools', [2])
def test_the_exported_file_has_every_path_once(n_tools, pp):
    __, job = milling_job(n_tools, pp, from_tcl=True)
    assert not {'source_operation', 'source_uid', 'source_name'} & job.obj_options.keys()
    laser = 'laser' in pp
    body = ''.join(tool['gcode'] for tool in job.tools.values())
    for text in (exported(job), job.source_file):
        assert tool_marks(text, laser) == expected_marks(range(1, n_tools + 1), laser)
        assert cut_moves(text) == CUT_MOVES * n_tools
        assert text.count(body) == 1
    for k, tool in job.tools.items():
        assert tool_marks(tool['gcode'], laser) == expected_marks([k], laser), k
    assert job.source_file == body

def xy_cuts(gcode):
    return [(float(x), float(y)) for x, y in re.findall(r'^G0?1 X(-?[\d.]+) Y(-?[\d.]+)', gcode, re.MULTILINE)]

@pytest.mark.parametrize('offset', ['abc'])
def test_custom_offset_without_a_usable_value_is_a_failed_job(offset):
    app, job = milling_job(2, from_tcl=True,
                           data=dict(tools_mill_offset_type=3, tools_mill_offset_value=offset))
    assert job == 'fail'
    assert not any('CNCjob created' in str(c.args[0]) for c in app.inform.emit.call_args_list)

@pytest.mark.parametrize('offset_type, offset_value', [(1, None), (3, 0.125)])
def test_isolation_centerline_marker_gets_no_second_offset(offset_type, offset_value):
    # the generated Isolation geometry carries the centerline marker: the job must not offset it again
    isolation = dict(tools_mill_offset_type=offset_type, tools_iso_centerline=True)
    if offset_value is not None:
        isolation['tools_mill_offset_value'] = offset_value
    __, plain = milling_job(1, from_tcl=True, data=dict(tools_mill_offset_type=0))
    __, job = milling_job(1, from_tcl=True, data=isolation)
    assert job != 'fail'
    assert xy_cuts(job.tools[1]['gcode']) == xy_cuts(plain.tools[1]['gcode'])

@pytest.mark.parametrize('labels', [{'tools_mill_job_type': 2, 'tools_iso_isotype': 'full'}])
def test_an_ordinary_tool_keeps_its_offset_despite_isolation_like_labels(labels):
    # job type 2 (the form sets it for a V tool) and the generic tools_iso_* copy are not provenance
    __, offset = milling_job(1, from_tcl=True,
                             data=dict(tools_mill_offset_type=1, **labels))
    __, plain = milling_job(1, from_tcl=True, data=dict(tools_mill_offset_type=0))
    assert offset != 'fail' and plain != 'fail'
    assert xy_cuts(offset.tools[1]['gcode']) != xy_cuts(plain.tools[1]['gcode'])

@pytest.mark.parametrize('method', [0])
def test_polishing_paints_the_box_with_margin_and_cuts_it(method):
    # the plugin works on a copy of the tools of the object: the plotted geometry of the job is the painted one
    __, job = milling_job(1, from_tcl=True, separate_selection=True,
                          data=dict(tools_mill_job_type=3, tools_mill_polish_method=method, tools_mill_polish_margin=2,
                                    tools_mill_polish_overlap=10, tools_mill_tooldia=0.5))
    xs = [x for x, __ in xy_cuts(job.tools[1]['gcode'])]
    assert min(xs) < 0 and max(xs) > 30
    plotted = job.tools[1]['solid_geometry']
    assert min(g.bounds[0] for g in plotted) < 0 and max(g.bounds[2] for g in plotted) > 30

def test_old_tool_without_optimization_or_probe_settings_makes_a_job():
    # Geometry objects of older versions: no optimization in the tool, no probe settings in the object
    drop = ("tools_mill_optimization_type", "tools_mill_z_p_depth", "tools_mill_probe_plate",
            "tools_mill_feedrate_probe",
            "tools_mill_search_time")
    app, job = milling_job(1, from_tcl=True, drop=drop)
    assert job != 'fail'

def test_each_tool_has_its_own_spindle_direction():
    __, job = milling_job(2, from_tcl=True, per_tool={
        1: dict(tools_mill_spindledir='CW'), 2: dict(tools_mill_spindledir='CCW')})
    assert 'M03' in job.tools[1]['gcode'] and 'M04' not in job.tools[1]['gcode']
    assert 'M04' in job.tools[2]['gcode'] and 'M03' not in job.tools[2]['gcode']

def test_the_next_tool_starts_its_travel_where_the_previous_one_ended():
    travels = []
    __, job = milling_job(2, from_tcl=True, travels=travels,
                          data=dict(tools_mill_area_exclusion=True))
    # 3 paths for each tool: 3 travels to the start of a path, and 1 to the end position of the last tool
    end_of_tool_1 = job.tools[1]['gcode_parsed'][-1]['geom'].coords[-1]
    assert travels[0] == (0, 0)
    assert travels[3] == pytest.approx(end_of_tool_1)
    assert end_of_tool_1 != (0, 0)

def permanent_milling_gcode(strategy, overz=None, areas=None, job_flag=False):
    """The Milling G-code of the cut (10, 0) -> (11, 0) from (0, 0), with a permanent area (machine profile) at
    x 3..6, y -1..1 and the job option Area Exclusion at job_flag; strategy None: no permanent area."""
    from appCommon.Common import ExclusionAreas
    from tests.test_cncjob_export_gcode import gcode_job
    job = gcode_job('default')
    job.app.exc_areas = ExclusionAreas(SimpleNamespace(app_units='MM', log=Mock()))
    job.area_exclusion = job_flag
    job.permanent_areas = areas if areas is not None else (
        [dict(obj_type='profile', shape=box(3, -1, 6, 1), strategy=strategy, overz=overz, name='clamp')]
        if strategy else [])
    return job.linear2gcode(LineString([(10, 0), (11, 0)]), 1.0, old_point=(0, 0))

def exclusion_violations(gcode, strategy, over_z=None):
    from appCommon.machine_profile.check import check_motion
    from appCommon.machine_profile.motion import interpret
    from appCommon.machine_profile.profile import MachineProfile
    from appCommon.machine_profile.records import Setup, ViolationKind
    profile = MachineProfile(name='P', bed_x=200.0, bed_y=200.0, exclusions=[
        {'name': 'clamp', 'polygon': [(3, -1), (6, -1), (6, 1), (3, 1)], 'strategy': strategy, 'over_z': over_z}])
    setup = Setup(dialect='default', wcs_offsets={'G54': (0.0, 0.0, 0.0)}, active_wcs='G54', g92=(0.0, 0.0, 0.0),
                  tlo=0.0, start=(0.0, 0.0, 2.0), units='mm', distance_mode='G90', arc_mode='G91.1', plane='G17',
                  motion_mode='G0')
    result = check_motion(interpret(gcode, setup), profile)
    return [v for v in result.violations if v.kind is ViolationKind.EXCLUSION]

def test_a_permanent_forbid_area_steers_the_travel_with_the_job_flag_off():
    straight = permanent_milling_gcode(None)
    assert 'G00 X10.0000 Y0.0000' in straight.splitlines()
    assert exclusion_violations(straight, 'forbid')
    around = permanent_milling_gcode('forbid')
    assert around != straight
    assert not exclusion_violations(around, 'forbid')
    # a job without permanent areas and with the flag off is the same text as before
    assert permanent_milling_gcode(None, areas=[]) == straight

def test_a_permanent_over_area_lifts_before_the_entry_and_passes_the_check():
    gcode = permanent_milling_gcode('over', overz=5.0)
    lines = gcode.splitlines()
    assert lines[lines.index('G00 X2.4000 Y0.0000') + 1] == 'G00 Z5.0000'
    assert not exclusion_violations(gcode, 'over', over_z=5.0)

def test_tcl_cncjob_routes_around_the_permanent_areas_of_the_active_profile(tmp_path):
    # the Tcl command cncjob makes its job with generate_cnc_job_handler(from_tcl=True)
    from appCommon.Common import ExclusionAreas
    from appCommon.machine_profile.profile import MachineProfile, save_profile
    router = ExclusionAreas(SimpleNamespace(app_units='MM', log=Mock()))
    save_profile(MachineProfile(name='bench', bed_x=500.0, bed_y=500.0, exclusions=[
        {'name': 'clamp', 'polygon': [(22, 3), (26, 3), (26, 7), (22, 7)], 'strategy': 'forbid',
         'over_z': None}]), str(tmp_path))
    data = dict(tools_mill_area_exclusion=False)
    __, plain = milling_job(1, from_tcl=True, data=data, router=router.travel_coordinates)
    __, around = milling_job(1, from_tcl=True, data=data, router=router.travel_coordinates,
                             options={'global_machine_profile': 'bench',
                                      'global_machine_profiles_folder': str(tmp_path)})
    assert plain != 'fail' and around != 'fail'
    assert [a['name'] for a in around.permanent_areas] == ['clamp'] and not plain.permanent_areas
    # the travel from the end of the second path (30, 10) to the start of the third (20, 0) crosses the area
    assert len(xy_rapids(around.tools[1]['gcode'])) > len(xy_rapids(plain.tools[1]['gcode']))
    assert xy_rapids(around.tools[1]['gcode'])[-1] == xy_rapids(plain.tools[1]['gcode'])[-1]

def xy_rapids(gcode):
    return [(float(x), float(y)) for x, y in re.findall(r'^G0?0 X(-?[\d.]+) Y(-?[\d.]+)', gcode, re.MULTILINE)]

def test_no_detour_around_a_permanent_forbid_area_stops_the_job_with_the_area_name():
    wall = lambda shape, name: dict(obj_type='profile', shape=shape, strategy='forbid', overz=None, name=name)
    areas = [wall(box(-3, -3, 3, -2), 'north'), wall(box(-3, 2, 3, 3), 'south'),
             wall(box(-3, -2, -2, 2), 'west'), wall(box(2, -2, 3, 2), 'east')]
    with pytest.raises(ValueError, match='north|south|west|east'):
        permanent_milling_gcode(None, areas=areas)

HOLES_1, HOLES_2 = [(0.0, 0.0), (10.0, 0.0)], [(20.0, 0.0)]

def excellon_paint(sizes=(2.0, 0.4), use_thread=False, mill_dia=0.5, *, options=None, settings=None, areas=(),
                   slots=None, per_tool=None, router=None, drop=()):
    """paint_excellon_cncjpb() of the real Milling code on an Excellon with 1 tool for each hole size (tool 1: the
    holes HOLES_1; tool 2: HOLES_2). Returns (app, milling, jobs, result)."""
    from shapely.geometry import Point
    from appPlugins.ToolMilling import MillingGen  # noqa: F401
    app = make_app()
    app.options.update(options or {})
    units = app.options['units']
    app.app_units = units
    factor = 1 / 25.4 if units == 'IN' else 1
    pp = (settings or {}).get('tools_mill_ppname_g', 'default')
    app.preprocessors = {name: preprocessor(name) for name in {'default', pp}}
    app.dec_format = lambda value, decimals: round(value, decimals)
    app.exc_areas = SimpleNamespace(exclusion_areas_storage=list(areas),
                                    travel_coordinates=router or (lambda **kw: [(None, kw['end_point'])]))
    app.regFK, app.ui, app.inform_no_echo = Mock(), Mock(), Mock()
    tools = {}
    slots = slots or {}
    for uid, (dia, holes) in enumerate(zip(sizes, (HOLES_1, HOLES_2, [(30., 0.)])), 1):
        data = dict(tool_data(app, uid, 'default'), tools_mill_milling_type='drills',
                    tools_mill_milling_dia=mill_dia * factor, tools_mill_milling_overlap=10.0,
                    tools_mill_cutz=-factor)
        data.update(settings or {})
        data.update((per_tool or {}).get(uid, {}))
        for key in drop:
            data.pop(key, None)
        tools[uid] = {'tooldia': dia * factor, 'drills': [Point(x * factor, y * factor) for x, y in holes],
                      'slots': [tuple(Point(x * factor, y * factor) for x, y in slot) for slot in slots.get(uid, [])],
                      'data': data}
    target = SimpleNamespace(kind='excellon', tools=tools, obj_options={'name': 'holes', 'xmin': 0, 'ymin': 0, 'xmax': 30, 'ymax': 0})
    jobs = []

    def new_object(kind, name, initializer, **kwargs):
        with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
            job = CNCJobObject(name, app)
        if initializer(job, app) == 'fail':
            return 'fail'
        jobs.append(job)
        return job

    milling = MillingHarness(app=app, target_obj=target, units=units, decimals=4, circle_steps=16, new_object=new_object,
                             sel_tools=deepcopy_keep_geometry(tools))
    result = milling.paint_excellon_cncjpb(tools_dict=milling.sel_tools, from_tcl=True, plot=False,
                                           use_thread=use_thread)
    return app, milling, jobs, result


@pytest.mark.parametrize('optimizer', ['R', 'T', 'M', 'B'])
def test_excellon_optimizers_keep_whole_ordered_features(optimizer):
    from appPlugins.ToolMilling import MillingGen

    app, _, jobs, _ = excellon_paint(
        sizes=(2., 2.5, 3.), slots={2: [((12., 1.), (14., 3.))], 3: [((24., 1.), (26., 3.))]},
        options=dict(global_tolerance=0.),
        settings=dict(tools_mill_optimization_type=optimizer, tools_mill_search_time=1,
                      tools_mill_multidepth=True, tools_mill_depthperpass=.5),
        per_tool={1: dict(tools_mill_milling_method='contour'),
                  2: dict(tools_mill_milling_method='pocket', tools_mill_milling_type='both'),
                  3: dict(tools_mill_milling_method='helical', tools_mill_milling_type='both',
                          tools_mill_milling_advance=.5)})
    assert len(jobs) == 1, messages(app)
    for uid, tool in jobs[0].tools.items():
        paths = tool['solid_geometry']
        assert len(paths) == 2
        cuts = xy_cuts(tool['gcode'])
        blocks = []
        for path in paths:
            coords = MillingGen.helical_feature_path([path], -1., .5) if uid == 3 else list(path.coords)
            expected = [(round(p[0], 4), round(p[1], 4)) for p in coords[1:]]
            blocks.extend([expected] * (1 if uid == 3 else 2))
        # every feature is cut as one consecutive block; no whole feature is inserted inside another one
        position = 0
        while position < len(cuts):
            block = next((block for block in blocks if cuts[position:position + len(block)] == block), None)
            assert block is not None, (uid, position)
            blocks.remove(block)
            position += len(block)
        assert not blocks


def test_segmented_helical_slot_follows_distance_at_each_inserted_vertex():
    app, _, jobs, _ = excellon_paint(
        sizes=(2.,), slots={1: [((1., 1.), (7., 9.))]}, options=dict(geometry_seg_x=1., geometry_seg_y=1.),
        settings=dict(tools_mill_milling_method='helical', tools_mill_milling_type='slots',
                      tools_mill_milling_advance=.5))
    assert len(jobs) == 1, messages(app)
    tool = jobs[0].tools[1]
    ring, = tool['solid_geometry']
    moves = re.findall(r'^G0?1 X(-?[\d.]+) Y(-?[\d.]+) Z(-?[\d.]+)', tool['gcode'], re.M)
    assert len(moves) > 3 * (len(ring.coords) - 1)
    previous = ring.coords[0]
    distance = 0.
    for x, y, z in moves:
        point = float(x), float(y)
        assert math.dist(previous, point) <= math.sqrt(2.) + .0002
        distance += math.dist(previous, point)
        assert float(z) == pytest.approx(max(-1., -.5 * distance / ring.length), abs=.0002)
        previous = point
    assert distance == pytest.approx(3 * ring.length, abs=.005)


@pytest.mark.parametrize('method', ['contour', 'pocket', 'helical'])
def test_excellon_detours_between_features_without_splitting_cuts(method):
    from appCommon.Common import ExclusionAreas

    router = ExclusionAreas(SimpleNamespace(app_units='MM', log=Mock()))
    area = dict(obj_type='profile', shape=box(3, -1, 6, 1), strategy='forbid', overz=None, name='clamp')
    settings = dict(tools_mill_milling_method=method, tools_mill_area_exclusion=True,
                    tools_mill_milling_advance=.5)
    _, _, plain, _ = excellon_paint(sizes=(2.,), settings=settings)
    _, _, routed, _ = excellon_paint(
        sizes=(2.,), settings=settings, areas=[area],
        router=lambda **kw: router.travel_coordinates(permanent_areas=[area], **kw))
    before, after = [jobs[0].tools[1]['gcode'] for jobs in (plain, routed)]
    assert exclusion_violations(before, 'forbid')
    assert not exclusion_violations(after, 'forbid')
    # the detours only replace the rapids between the features: every cutting block keeps its XY, its Z schedule
    # and runs without a rapid interrupting it
    cutting_blocks = lambda gcode: [block for block in re.split(r'^G00 .*$', gcode, flags=re.MULTILINE)
                                    if re.search(r'^G01 X', block, re.MULTILINE)]
    assert len(cutting_blocks(before)) == len(cutting_blocks(after)) == 2
    assert cutting_blocks(before) == cutting_blocks(after)


def test_deferred_excellon_abort_does_not_publish_a_partial_job():
    from camlib import grace

    app, _, jobs, _ = excellon_paint(sizes=(2.,), use_thread=True)
    task = app.worker_task.emit.call_args.args[0]
    app.abort_flag = True
    with pytest.raises(grace):
        task['fcn'](*task['params'])
    assert not jobs


def test_mixed_excellon_job_keeps_submitted_methods_and_tool_changes():
    per_tool = {
        1: dict(tools_mill_milling_method='contour', tools_mill_multidepth=True, tools_mill_depthperpass=0.5),
        2: dict(tools_mill_milling_method='pocket', tools_mill_milling_overlap=40.),
        3: dict(tools_mill_milling_method='helical', tools_mill_milling_advance=0.25, tools_mill_multidepth=True)}
    outputs = []
    for deferred in (False, True):
        app, milling, jobs, result = excellon_paint(
            sizes=(2., 2.5, 3.), use_thread=deferred, options={'tools_mill_toolchange': True}, per_tool=per_tool)
        if deferred:
            assert not jobs
            milling.sel_tools[2]['data']['tools_mill_milling_method'] = 'contour'
            task = app.worker_task.emit.call_args.args[0]
            task['fcn'](*task['params'])
        assert len(jobs) == 1, messages(app)
        job, = jobs
        assert list(job.tools) == [1, 2, 3]
        assert re.findall(r'^T(\d+)', job.source_file, re.M) == ['1', '2', '3']
        contour, pocket, helix = job.tools.values()
        assert re.findall(r'^G0?1 Z(-[\d.]+)', contour['gcode'], re.M) == ['-0.5000', '-1.0000'] * 2
        assert all(math.hypot(x - (10 if x > 5 else 0), y) == pytest.approx(.75, abs=.0001)
                   for x, y in xy_cuts(contour['gcode']))
        assert contour['data']['tools_mill_milling_overlap'] == 10.
        assert pocket['data']['tools_mill_milling_overlap'] == 40.
        spiral, = pocket['solid_geometry']
        assert spiral.coords[0] == (20., 0.)
        assert math.dist(spiral.coords[-1], (20., 0.)) == pytest.approx(1.)
        assert not re.search(r'^G0?1 X.* Z', pocket['gcode'], re.M)
        assert not helix['data']['tools_mill_multidepth']
        ring, = helix['solid_geometry']
        cuts = xy_cuts(helix['gcode'])
        assert len(cuts) == 5 * (len(ring.coords) - 1)
        segments = [entry['geom'] for entry in helix['gcode_parsed']]
        cut, = [entry['geom'] for entry in helix['gcode_parsed'] if entry['kind'][0] == 'C']
        assert list(cut.coords)[-len(cuts):] == cuts
        assert all(a.coords[-1] == b.coords[0] for a, b in zip(segments, segments[1:]))
        outputs.append([t['gcode'] for t in job.tools.values()])
    assert outputs[0] == outputs[1]

def messages(app):
    return ' '.join(str(c.args[0]) for c in app.inform.emit.call_args_list if c.args)

def t_numbers(gcode):
    return {int(n) for n in re.findall(r'\bT(\d+)\b', gcode)}

@pytest.mark.parametrize('shape, second, dias, refused', [
    ({}, {}, None, 'T5: 0.1, 0.2'),                                 # 0.1 and 0.2 mm end mills
    ({'tools_mill_tool_shape': 5, 'tools_mill_vtipdia': 0.1, 'tools_mill_vtipangle': 30}, {}, None, None),  # 1 V-bit
    ({'tools_mill_tool_shape': 0}, {'tools_mill_tool_shape': 4}, (0.1, 0.1), 'T5: B 0.1, 0.1'),  # flat + ball
    ({'tools_mill_tool_shape': 0}, {'tools_mill_tool_shape': 1}, (0.1, 0.1), None),  # C1 + C2: 1 flat end mill
])
def test_atc_shared_number_of_two_cutters_makes_no_job(shape, second, dias, refused):
    app, job = milling_job(2, data=dict(shape, atc_tool_number=5), per_tool={2: second}, dias=dias,
                           options={'cncjob_atc': True},
                           ui=SimpleNamespace(toolchange_cb=SimpleNamespace(get_value=lambda: True)))
    if refused:
        assert job == 'fail'
        assert refused in messages(app)
    else:
        assert job != 'fail', messages(app)
        assert t_numbers(job.source_file) == {5}

def test_atc_excellon_milling_uses_the_number_of_the_milling_bit_not_of_the_drill():
    app, __, jobs, result = excellon_paint(
        sizes=(2.0, 1.5), options={'cncjob_atc': True, 'tools_mill_toolchange': True},
        per_tool={1: {'atc_tool_number': 5}, 2: {'atc_tool_number': 6, 'atc_mill_tool_number': 7}})
    assert result is None and len(jobs) == 1, messages(app)
    assert t_numbers(jobs[0].source_file) == {1, 7}

def test_excellon_paint_job_clears_the_holes_and_names_the_skipped_tools():
    app, __, jobs, result = excellon_paint(settings=dict(tools_mill_milling_method='pocket'))
    assert result is None and len(jobs) == 1
    job = jobs[0]
    # tool 2 has holes of 0.4: smaller than the milling bit of 0.5, nothing to clear
    assert list(job.tools) == [1] and job.used_tools == [1]
    cuts = xy_cuts(job.source_file)
    assert cuts and all(min(abs(x - hx) for hx, __ in HOLES_1) < 1.5 for x, __ in cuts)
    assert '0.4' in messages(app)


def test_inch_excellon_milling_keeps_cnc_path_stages(subtests):
    from shapely.affinity import scale
    from shapely.geometry import Point

    # Supply an asymmetric clearing path at the paint boundary; exercise the real CNC generation below it.
    for extra, multiple, exclusion in [(True, False, False), (False, True, False), (False, False, True)]:
        with subtests.test(extra=extra, multiple=multiple, exclusion=exclusion):
            # The open path has tied peaks: simplifying in the reverse direction keeps the other peak.
            path = (LineString([(0, 0), (1, 0.2), (2, 0.2), (3, 0)]) if multiple else
                    LineString([(0, 0), (1, -0.2), (2, 0), (2, 2), (0, 2), (0, 0)]))
            cuts = {}
            for units, factor in [('MM', 1), ('IN', 1 / 25.4)]:
                settings = dict(tools_mill_extracut=extra, tools_mill_extracut_length=0.7 * factor,
                                tools_mill_multidepth=multiple, tools_mill_depthperpass=0.4 * factor,
                                tools_mill_area_exclusion=exclusion, tools_mill_keep_direction=False)
                areas = [{'shape': Point(factor, -0.4 * factor).buffer(0.01 * factor)}] if exclusion else []
                with patch.object(ToolMilling, '_paint_excellon_tool_geometry', return_value=[path]):
                    app, _, jobs, result = excellon_paint(
                        sizes=(2.0,), options={'units': units, 'global_tolerance': (0.15 if multiple else 0.3) * factor,
                                              'cncjob_coords_decimals': 7}, settings=settings, areas=areas)
                assert result is None and len(jobs) == 1
                assert ('crosses an exclusion area' in messages(app)) == exclusion
                cuts[units] = [(x / factor, y / factor) for x, y in xy_cuts(jobs[0].source_file)]
                if units == 'IN':
                    assert jobs[0].tools[1]['solid_geometry'][0].equals_exact(
                        scale(path, xfact=factor, yfact=factor, origin=(0, 0)), 1e-15)
            assert cuts['MM']
            if multiple:
                assert cuts['MM'] == [(1, 0.2), (3, 0), (2, 0.2), (0, 0), (1, 0.2), (3, 0)]
            assert len(cuts['IN']) == len(cuts['MM'])
            for move, expected in zip(cuts['IN'], cuts['MM']):
                assert move == pytest.approx(expected, abs=1.4e-6)


@pytest.mark.parametrize('method', ['contour', 'pocket', 'helical'])
def test_excellon_inch_jobs_keep_the_cut_method_geometry_and_depth(method):
    from shapely.affinity import scale

    results = {}
    for units, factor in (('MM', 1.0), ('IN', 1 / 25.4)):
        app, __, made, result = excellon_paint(
            sizes=(2.0,), options={'units': units, 'global_tolerance': 0.0, 'cncjob_coords_decimals': 7},
            settings=dict(tools_mill_milling_method=method, tools_mill_milling_advance=0.4 * factor,
                          tools_mill_milling_overlap=20.0))
        assert result is None and len(made) == 1, messages(app)
        tool = made[0].tools[1]
        paths = tool['solid_geometry']
        assert len(paths) == len(HOLES_1)
        if units == 'IN':
            paths = [scale(path, xfact=1 / factor, yfact=1 / factor, origin=(0, 0)) for path in paths]
        cuts = [(x / factor, y / factor) for x, y in xy_cuts(tool['gcode'])]
        depths = [float(z) / factor for z in re.findall(r'^G0?1 .*Z(-?[\d.]+)', tool['gcode'], re.MULTILINE)]
        results[units] = (paths, cuts, depths)
    mm_paths, mm_cuts, mm_depths = results['MM']
    in_paths, in_cuts, in_depths = results['IN']
    assert min(in_depths) == pytest.approx(-1.0, abs=3e-6)
    assert len(mm_depths) == len(in_depths)
    assert mm_depths == pytest.approx(in_depths, abs=3e-6)
    for mm, inch in zip(mm_paths, in_paths):
        assert mm.equals_exact(inch, 1e-6)
    assert len(mm_cuts) == len(in_cuts)
    for mm, inch in zip(mm_cuts, in_cuts):
        assert mm == pytest.approx(inch, abs=3e-6)


@pytest.mark.parametrize('optimization, last_cut', [('N', (30.0, 10.0)), ('R', (20.0, 0.0))])
def test_the_optimization_of_the_tool_orders_its_paths(optimization, last_cut):
    app, job = milling_job(1, from_tcl=True, data=dict(tools_mill_optimization_type=optimization))
    assert xy_cuts(job.source_file)[-1] == last_cut
    # the application option is not left changed
    assert app.options['tools_mill_optimization_type'] == 'R'

def test_cut_z_zero_fails_cleanly():
    # Issue #40: a Cut Z of 0 with a non-laser preprocessor is a clean failure and no job, not an unpack error
    app, job = milling_job(2, from_tcl=True, data=dict(tools_mill_cutz=0.0))
    assert job == 'fail'
    messages = ' '.join(str(call.args[0]) for call in app.inform.emit.call_args_list)
    assert 'unpack' not in messages


# ==============================================================================================================
# test_milling_lifecycle
# ==============================================================================================================

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

class MillingHarness_milling_lifecycle(SimpleNamespace):
    """Run the real controller methods without constructing its application GUI."""
    def __getattr__(self, name):
        method = getattr(ToolMilling, name)
        return method.__get__(self, type(self))

class ForbiddenUI:
    def __getattr__(self, name):
        raise AssertionError('Worker/Tcl accessed widget: %s' % name)

def _cnc_harness():
    options = deepcopy(AppDefaults.factory_defaults)
    data = {key: value for key, value in options.items() if key.startswith('tools_mill_')}
    data.update(tools_mill_tooldia=0.8, tools_mill_offset_type=3,
                tools_mill_offset_value=0.125, tools_mill_job_type=0, seg_x=2, seg_y=3)
    geometry = [LineString([(0, 0), (1, 0)])]
    tools = {uid: {'tooldia': 0.8, 'data': deepcopy(data), 'solid_geometry': geometry}
             for uid in (7, 2)}
    source = SimpleNamespace(
        tools=tools, solid_geometry=geometry,
        obj_options=dict(data, name='board', xmin=0, ymin=0, xmax=1, ymax=1))
    events, queued, created, calls = [], [], [], []
    app = SimpleNamespace(
        options=options, defaults={}, decimals=4, abort_flag=False,
        log=SimpleNamespace(debug=lambda *_: None, error=lambda *_: None),
        inform=SimpleNamespace(emit=events.append),
        dec_format=lambda value, decimals: round(value, decimals),
        proc_container=SimpleNamespace(new=lambda *_: nullcontext()),
        collection=SimpleNamespace(promise=lambda name: events.append(('promise', name))),
        worker_task=SimpleNamespace(emit=queued.append))
    milling = MillingHarness_milling_lifecycle()
    milling.app, milling.target_obj, milling.sel_tools = app, source, tools
    milling.units, milling.decimals, milling.circle_steps = 'MM', 4, 32
    values = dict(toolchange_cb=True, offset_entry=0.125, toolchangez_entry=4.5,
                  toolchangexy_entry='2, 3', endz_entry=6.0, endxy_entry='8, 9',
                  pdepth_entry=-0.2, feedrate_probe_entry=12.0, exclusion_cb=True,
                  area_shape_radio='square', strategy_radio='over', over_z_entry=7.0,
                  pp_geo_name_cb='default')
    milling.ui = SimpleNamespace(**{
        key: SimpleNamespace(get_value=lambda key=key: values[key]) for key in values})

    def generate(*args, **kwargs):
        calls.append((args, deepcopy(kwargs)))
        return 'G1 X%d\n' % len(calls), 'HEADER\n'

    def new_object(kind, name, initializer, **kwargs):
        job = SimpleNamespace(kind=kind, obj_options={}, tools={}, gc_start='',
                              geometry_tool_gcode_gen=generate,
                              gcode_parse=lambda **kw: [('parsed', deepcopy(kw))])
        result = initializer(job, app)
        created.append((job, kwargs, result))
        return 'fail' if result == 'fail' else job

    milling.new_object = new_object
    return milling, values, queued, created, calls, events

@pytest.mark.parametrize('mill_type', ['both'])
@pytest.mark.parametrize('offset_type', [2])
def test_milling_excellon_extracted_paint_matches_per_feature_reference(mill_type, offset_type):
    tool = MillingHarness_milling_lifecycle()
    progress = []
    tool.app = SimpleNamespace(abort_flag=False, log=SimpleNamespace(debug=lambda *_: None),
        proc_container=SimpleNamespace(update_view_text=progress.append))
    record = dict(tooldia=2, drills=[Point(0, 0), Point(0, 0)],
                  slots=[((4, 0), (5, 0)), ((4, 0), (5, 0))], data=dict(
        tools_mill_milling_type=mill_type, tools_mill_milling_dia=0.5,
        tools_mill_milling_overlap=20,
        tools_mill_offset_type=offset_type, tools_mill_offset_value=0.1))
    offset = (0, -0.25, 0.25, 0.1)[offset_type]
    actual = tool._paint_excellon_tool_geometry(record, 32)
    # circular holes are one continuous spiral pocket: from the center outward, covering the offset hole
    drill_paths = actual[:len(record['drills'])]
    slot_paths = actual[len(record['drills']):]
    assert len(drill_paths) == 2 and len(slot_paths) == 2
    pocket_radius = 1 + offset
    cutter_radius = record['data']['tools_mill_milling_dia'] / 2
    for path in drill_paths:
        assert isinstance(path, LineString) and not path.is_closed
        coords = list(path.coords)
        assert coords[0] == pytest.approx((0, 0), abs=0.0)
        assert all(a != b for a, b in zip(coords, coords[1:]))
        radii = [math.hypot(x, y) for x, y in coords]
        assert max(radii) == pytest.approx(pocket_radius - cutter_radius)
        sweep = path.buffer(cutter_radius, quad_segs=64)
        assert Point(0, 0).buffer(pocket_radius, 8).difference(sweep).area <= 1e-5
    # slots are one continuous capsule pocket each: from the centerline start outward, covering the offset slot
    for path in slot_paths:
        assert isinstance(path, LineString) and not path.is_closed
        coords = list(path.coords)
        assert coords[0] == pytest.approx((4, 0), abs=1e-6)
        assert all(a != b for a, b in zip(coords, coords[1:]))
        centerline = LineString(((4, 0), (5, 0)))
        reach = [centerline.distance(Point(x, y)) for x, y in coords]
        assert reach[0] == pytest.approx(0.0, abs=1e-9)
        assert all(b >= a - 1e-9 for a, b in zip(reach, reach[1:]))
        assert max(reach) == pytest.approx(pocket_radius - cutter_radius)
        sweep = path.buffer(cutter_radius, quad_segs=64)
        assert centerline.buffer(pocket_radius, 8).difference(sweep).area <= 1e-5
    assert [path.wkb for path in drill_paths] == [drill_paths[0].wkb] * 2
    assert [path.wkb for path in slot_paths] == [slot_paths[0].wkb] * 2
    assert progress[-1] == ' 100%'

@pytest.mark.parametrize('offset_type,expected', [(1, -0.4), (2, 0.4)])
@pytest.mark.parametrize('disable_offset', [False])
def test_milling_cnc_offset_modes(offset_type, expected, disable_offset):
    milling, _, _, created, calls, _ = _cnc_harness()
    for record in milling.sel_tools.values():
        record['data']['tools_mill_offset_type'] = offset_type
    milling.generate_cnc_job_handler(use_thread=False, disable_offset=disable_offset)
    expected = 0 if disable_offset else expected
    assert all(record['data']['tools_mill_offset_value'] == expected
               for record in created[0][0].tools.values())
def test_milling_custom_offset_of_each_tool_is_used():
    # the form shows the offset of the selected row (0.125); tool 2 has a Custom offset of its own
    milling, _, _, created, calls, _ = _cnc_harness()
    milling.sel_tools[2]['data']['tools_mill_offset_value'] = -0.2
    milling.generate_cnc_job_handler(use_thread=False)
    job = created[0][0]
    assert job.tools[7]['data']['tools_mill_offset_value'] == 0.125
    assert job.tools[2]['data']['tools_mill_offset_value'] == -0.2
    assert milling.sel_tools[2]['data']['tools_mill_offset_value'] == -0.2

def test_milling_real_cnc_generation_matches_deferred_submission(qapp):
    from camlib import CNCjob
    from preprocessors.default import default
    from tests.helpers_objects import make_app_0b as make_app  # noqa: F401,E402
    outputs = []
    for deferred in (False, True):
        milling, _, _, _, _, _ = _cnc_harness()
        app = make_app()
        app.preprocessors['default'] = default()
        app.dec_format = lambda value, decimals: round(value, decimals)
        app.exc_areas = SimpleNamespace(travel_coordinates=lambda **kw: [(None, kw['end_point'])])
        milling.app = app
        milling.sel_tools = {7: milling.sel_tools[7]}
        milling.target_obj.tools = milling.sel_tools
        data = milling.sel_tools[7]['data']
        data.update(tools_mill_offset_type=0, tools_mill_toolchange=False,
                    tools_mill_cutz=-0.5, tools_mill_feedrate=120)
        jobs = []

        def new_object(kind, name, initializer, **kwargs):
            job = CNCjob(app)
            job.kind, job.obj_options, job.tools, job.gc_start = kind, {'name': name}, {}, ''
            assert initializer(job, app) != 'fail'
            jobs.append(job)
            return job

        milling.new_object = new_object
        milling.generate_cnc_job_handler(use_thread=deferred, toolchange=False)
        if deferred:
            milling.ui = ForbiddenUI()
            app.options.update(global_tolerance=1, cncjob_coords_decimals=1)
            task = app.worker_task.emit.call_args.args[0]
            task['fcn'](*task['params'])
        job = jobs[0]
        assert 'X1.0000' in job.source_file
        assert job.tools[7]['gcode_parsed']
        outputs.append(job.source_file)
    assert outputs[0] == outputs[1]

@pytest.fixture
def qapp():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    return app

class GeometryObject:
    kind = 'geometry'

    def __init__(self):
        self.obj_options = {}
        self.tools = {1: {'solid_geometry': [], 'data': {}}}

    @property
    def solid_geometry(self):
        return [g for tool in self.tools.values() for g in tool['solid_geometry']]

def _excellon_stub(tools, options=None, steps=32):
    """An ExcellonObject stand-in running the real generate_milling_* methods."""
    from appObjects.ExcellonObject import ExcellonObject
    created = {}
    emitted = []
    promised = []
    app = SimpleNamespace(
        options={'geometry_circle_steps_mode': 'fixed', 'geometry_circle_steps': steps, **(options or {})},
        defaults=SimpleNamespace(get=lambda *_a: None, factory_defaults={'tools_mill_multidepth': False}),
        log=SimpleNamespace(debug=lambda *_args: None),
        inform=SimpleNamespace(emit=lambda *_args: None),
        worker_task=SimpleNamespace(emit=emitted.append),
        collection=SimpleNamespace(promise=promised.append),
    )

    def new_object(kind, name, initializer, **kwargs):
        result = GeometryObject()
        if initializer(result, app) == 'fail':
            return 'fail'
        created['object'] = result
        created['name'] = name
        return result

    app.app_obj = SimpleNamespace(new_object=new_object)
    exc = SimpleNamespace(app=app, decimals=4, units='MM', tools=tools,
                          obj_options={'name': 'holes', 'slot_tooldia': 0.5},
                          get_selected_tools_list=lambda: list(tools))
    for name in ('_milling_tool_keys', '_create_milling_geometry', '_milling_multidepth', '_milling_steps',
                 'generate_milling_drills', 'generate_milling_slots'):
        setattr(exc, name, getattr(ExcellonObject, name).__get__(exc) if name != '_milling_multidepth'
                else ExcellonObject._milling_multidepth)
    return exc, created, emitted, promised

def test_milling_drills_equal_bit_tolerance_small_hole_and_circle_steps():
    tools = {
        1: {'tooldia': 0.8, 'drills': [Point(0, 0)], 'slots': []},
        2: {'tooldia': 2.0, 'drills': [Point(10, 0), Point(12, 1)], 'slots': []},
    }
    exc, created, _, _ = _excellon_stub(tools, steps=32)

    # 0.8000001 (inch/mm rounding) still fits the 0.8 hole: almost-zero ring, not an empty ring
    assert exc.generate_milling_drills(tools=[1, 2], tooldia=0.8000001) == (True, '')
    geometry = created['object'].solid_geometry
    assert len(geometry) == 3
    assert not any(ring.is_empty for ring in geometry)
    assert geometry[0].equals_exact(Point(0, 0).buffer(0.0000001, 8).exterior, 0.0)
    assert geometry[1].equals_exact(Point(10, 0).buffer(0.6, 8).exterior, 1e-9)
    # circle steps count the whole circle: 32 steps -> 8 quad segs -> 33 ring points
    assert len(geometry[1].coords) == 33

    # a bit larger than the hole is refused, no geometry
    created.clear()
    assert exc.generate_milling_drills(tools=[1], tooldia=0.9)[0] is False
    assert not created

    # a small tool with only slots has no drills to mill: it does not cancel the drills of the other tools
    tools[3] = {'tooldia': 0.5, 'drills': [], 'slots': [((0, 0), (1, 0))]}
    assert exc.generate_milling_drills(tools=[2, 3], tooldia=0.9) == (True, '')
    assert len(created['object'].solid_geometry) == 2

def test_milling_slots_circle_steps_and_multidepth_key():
    tools = {1: {'tooldia': 2.0, 'drills': [], 'slots': [((0, 0), (5, 0))]},
             2: {'tooldia': 1.0, 'drills': [], 'slots': []}}
    exc, created, _, _ = _excellon_stub(tools, options={'tools_mill_multidepth': True,
                                                        'tools_mill_depth_strategy': 'single'}, steps=32)

    assert exc.generate_milling_slots(tools=[1, 2], tooldia=1.0) == (True, '')
    geometry = created['object'].solid_geometry
    assert len(geometry) == 1
    expected = LineString([(0, 0), (5, 0)]).buffer(0.5001, 8).exterior
    assert geometry[0].equals_exact(expected, 1e-9)
    assert len(geometry[0].coords) == len(expected.coords) < 50
    # the CNC job reads tools_mill_multidepth and its depth strategy
    assert created['object'].obj_options['tools_mill_multidepth'] is True
    assert created['object'].obj_options['tools_mill_depth_strategy'] == 'multi'
    assert created['object'].tools[1]['data']['tools_mill_depth_strategy'] == 'multi'
    assert 'multidepth' not in created['object'].obj_options

    # nothing to mill (only slotless tool) -> failure, not success
    created.clear()
    assert exc.generate_milling_slots(tools=[2], tooldia=1.0)[0] is False


def test_excellon_milling_method_defaults_and_legacy_clearing_records():
    from appObjects.ExcellonObject import ExcellonObject

    app = make_app()
    options = {key: deepcopy(value) for key, value in app.options.items() if key.startswith('tools_mill_milling')}
    assert (options['tools_mill_milling_method'], options['tools_mill_milling_advance']) == ('contour', 0.3)

    new_tool = ExcellonObject._merge_tool_data(options, {})
    assert new_tool['tools_mill_milling_method'] == 'contour'
    assert new_tool['tools_mill_milling_advance'] == 0.3

    clearing = {'tools_mill_milling_type': 'drills', 'tools_mill_milling_dia': 0.5,
                'tools_mill_milling_overlap': 20.0, 'tools_mill_milling_connect': False}
    legacy = ExcellonObject._merge_tool_data(options, clearing)
    assert legacy['tools_mill_milling_method'] == 'pocket'
    assert legacy['tools_mill_milling_overlap'] == 20.0 and legacy['tools_mill_milling_connect'] is False
    explicit = ExcellonObject._merge_tool_data(options, dict(clearing, tools_mill_milling_method='helical'))
    assert explicit['tools_mill_milling_method'] == 'helical'


def test_excellon_milling_methods_and_advance_survive_save_and_reload():
    import json
    from appObjects.ExcellonObject import ExcellonObject

    app = make_app()
    base = {key: deepcopy(value) for key, value in app.options.items() if key.startswith('tools_mill_')}
    obj = ExcellonObject('holes', app)
    obj.tools = {
        1: {'tooldia': 1.0, 'drills': [], 'slots': [],
            'data': dict(base, tools_mill_milling_method='pocket')},
        2: {'tooldia': 2.0, 'drills': [], 'slots': [],
            'data': dict(base, tools_mill_milling_method='helical', tools_mill_milling_advance=0.254)},
    }
    saved = json.loads(json.dumps(obj.to_dict()))
    saved['tools'] = {int(uid): tool for uid, tool in saved['tools'].items()}
    restored = ExcellonObject('holes', app)
    restored.from_dict(saved)
    assert restored.tools[1]['data']['tools_mill_milling_method'] == 'pocket'
    assert restored.tools[2]['data']['tools_mill_milling_method'] == 'helical'
    assert restored.tools[1]['data']['tools_mill_milling_advance'] == 0.3
    assert restored.tools[2]['data']['tools_mill_milling_advance'] == 0.254


def test_legacy_excellon_milling_project_loads_and_keeps_saved_output(tmp_path):
    from appHandlers.appIO import appIO
    from appCommon.ProjectFile import load_project_file
    from appObjects.ExcellonObject import ExcellonObject
    from camlib import dict2obj
    from tests.helpers_objects import make_app as make_project_app
    from preprocessors.default import default

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        app = make_project_app()
        app.preprocessors = {'default': default()}
        app.dec_format = lambda value, decimals: round(value, decimals)
        exc = ExcellonObject('holes', app)
        legacy = {key: deepcopy(value) for key, value in app.options.items() if key.startswith('tools_mill_')}
        legacy.pop('tools_mill_milling_method', None)
        legacy.update(tools_mill_milling_type='drills', tools_mill_milling_dia=0.5,
                      tools_mill_milling_overlap=20.0, tools_mill_milling_connect=True,
                      tools_mill_multidepth=True, tools_mill_depthperpass=0.4, tools_mill_cutz=-1.0)
        exc.tools = {1: {'tooldia': 2.0, 'drills': [Point(0, 0), Point(10, 0)], 'slots': [],
                         'data': legacy, 'solid_geometry': []}}
        exc.obj_options.update(name='holes', xmin=0, ymin=0, xmax=10, ymax=0)
        saved_geom = LineString([(0, 0), (1, 0)])
        job = CNCJobObject('saved_job', app)
        job.obj_options.update(name='saved_job', type='Geometry')
        job.tools = {1: {'tooldia': 0.5, 'data': deepcopy(legacy), 'gcode': 'G01 X1.0000 Y0.0000\n',
                         'gcode_parsed': [{'geom': saved_geom, 'kind': 'G1'}],
                         'solid_geometry': [saved_geom]}}
        app.collection.get_list.return_value = [exc, job]
        app.collection.get_active.return_value = None
        io = appIO(app)
        path = str(tmp_path / 'legacy_milling.FlatPrj')
        assert io.save_project(path, silent=True)
        project = load_project_file(path, object_hook=dict2obj)
        restored = []

        def restore(kind, name, initialize, *args, **kwargs):
            obj = {'excellon': ExcellonObject, 'cncjob': CNCJobObject}[kind](name, app)
            if initialize(obj, app) == 'fail':
                return 'fail'
            restored.append(obj)
            return obj

        app.app_obj.new_object.side_effect = restore
        app.worker_task.emit.side_effect = lambda task: task['fcn'](*task['params'])
        io.restore_project_objects(project, path, True, False)

    restored_exc, restored_job = restored
    data = restored_exc.tools[1]['data']
    assert (data['tools_mill_milling_connect'], data['tools_mill_milling_overlap'],
            data['tools_mill_multidepth'], data['tools_mill_depthperpass']) == (True, 20.0, True, 0.4)
    from appPlugins.ToolMilling import MillingGen
    assert MillingGen.excellon_method(data) == 'pocket'
    saved = restored_job.tools[1]
    assert saved['gcode'] == 'G01 X1.0000 Y0.0000\n'
    assert [(entry['kind'], entry['geom'].wkb) for entry in saved['gcode_parsed']] == [('G1', saved_geom.wkb)]
    assert [g.wkb for g in saved['solid_geometry']] == [saved_geom.wkb]


def test_legacy_excellon_record_enters_pocket_workflow_and_connect_is_inert():
    legacy = dict(tools_mill_milling_type='drills', tools_mill_milling_overlap=20.0,
                  tools_mill_multidepth=True, tools_mill_depthperpass=0.4, tools_mill_cutz=-1.0)
    outputs = []
    for connect in (True, False):
        app, __, jobs, result = excellon_paint(
            sizes=(2.0,), drop=('tools_mill_milling_method',),
            settings=dict(legacy, tools_mill_milling_connect=connect))
        assert result is None and len(jobs) == 1
        job = jobs[0]
        assert list(job.tools) == [1]
        paths = job.tools[1]['solid_geometry']
        assert len(paths) == len(HOLES_1)
        for path, (cx, cy) in zip(paths, HOLES_1):
            assert isinstance(path, LineString) and not path.is_closed
            coords = list(path.coords)
            assert coords[0] == pytest.approx((cx, cy), abs=1e-6)
            radii = [math.hypot(x - cx, y - cy) for x, y in coords]
            assert radii[-1] == pytest.approx((2.0 - 0.5) / 2.0, abs=1e-4)
        outputs.append((job.tools[1]['gcode'], [p.wkb for p in paths]))
    assert outputs[0] == outputs[1]

    app, __, pocket_jobs, result = excellon_paint(
        sizes=(2.0,), settings=dict(legacy, tools_mill_milling_method='pocket'))
    assert result is None and len(pocket_jobs) == 1
    assert pocket_jobs[0].tools[1]['gcode'] == outputs[0][0]
    assert [p.wkb for p in pocket_jobs[0].tools[1]['solid_geometry']] == outputs[0][1]


def test_excellon_feature_records_carry_each_feature_and_the_tool_identity():
    from appPlugins.ToolMilling import MillingGen

    data = dict(tools_mill_milling_type='both', tools_mill_milling_dia=0.5,
                tools_mill_offset_type=2, tools_mill_offset_value=0.1,
                tools_mill_milling_overlap=20.0)
    tool = dict(tooldia=2.0, drills=[Point(0, 0), Point(3, 4)],
                slots=[((5, 0), (7, 0)), ((8, 1), (8, 1))], data=data)
    records = MillingGen.excellon_feature_records(tool, 0.5, 32)
    assert [r['kind'] for r in records] == ['drill', 'drill', 'slot', 'slot']
    assert records[0]['center'].equals(Point(0, 0)) and records[1]['center'].equals(Point(3, 4))
    assert all(r['start'] is None and r['end'] is None for r in records[:2])
    assert records[2]['start'].equals(Point(5, 0)) and records[2]['end'].equals(Point(7, 0))
    assert records[3]['start'].equals(Point(8, 1)) and records[3]['end'].equals(Point(8, 1))
    # the feature diameter of the Excellon tool and the selected milling bit travel with each feature
    assert all((r['feature_dia'], r['mill_dia']) == (2.0, 0.5) for r in records)
    assert all(r['circle_steps'] == 32 for r in records)
    # the existing offset semantics apply once: compensated radius = (feature dia - mill dia)/2 + offset
    for offset_type, offset, radius in [(0, 0.0, 0.75), (1, -0.25, 0.5), (2, 0.25, 1.0), (3, 0.1, 0.85)]:
        data['tools_mill_offset_type'] = offset_type
        record = MillingGen.excellon_feature_records(dict(tool, drills=[Point(0, 0)], slots=[]), 0.5, 32)[0]
        assert record['offset'] == offset
        assert record['compensated_radius'] == pytest.approx(radius)
    # the milling type keeps filtering the features
    for mill_type, kinds in [('drills', ['drill', 'drill']), ('slots', ['slot', 'slot'])]:
        data['tools_mill_milling_type'] = mill_type
        assert [r['kind'] for r in MillingGen.excellon_feature_records(tool, 0.5, 32)] == kinds
    data['tools_mill_milling_type'] = 'drills'
    del tool['drills']
    assert MillingGen.excellon_feature_records(tool, 0.5, 32) == []
    # each tool keeps its own diameters
    other = dict(tooldia=1.2, drills=[Point(0, 0)], slots=[],
                 data=dict(data, tools_mill_milling_type='drills', tools_mill_milling_dia=0.3))
    other_records = MillingGen.excellon_feature_records(other, 0.3, 32)
    assert [(r['feature_dia'], r['mill_dia']) for r in other_records] == [(1.2, 0.3)]


def test_excellon_contour_methods_emit_compensated_perimeters_per_feature():
    from appPlugins.ToolMilling import MillingGen

    tool = dict(tooldia=2.0, drills=[Point(0, 0), Point(5, 5)],
                slots=[((10, 0), (12, 0)), ((7, 1), (7, 1))],
                data=dict(tools_mill_milling_type='both', tools_mill_milling_dia=0.5,
                          tools_mill_offset_type=0, tools_mill_offset_value=0.1,
                          tools_mill_milling_overlap=20.0))
    expected = [Point(0, 0).buffer(0.75, 8).exterior,
                Point(5, 5).buffer(0.75, 8).exterior,
                LineString([(10, 0), (12, 0)]).buffer(0.75, 8).exterior,
                Point(7, 1).buffer(0.75, 8).exterior]
    records = MillingGen.excellon_feature_records(tool, 0.5, 32)
    for record, shape in zip(records, expected):
        result = MillingGen.mill_feature_paths(record, 'contour')
        assert (result['method'], result['helical'], result['kind']) == ('contour', False, record['kind'])
        assert len(result['paths']) == 1
        path = result['paths'][0]
        assert path.is_ring and path.is_closed
        assert path.equals_exact(shape, 0.0)
    # helical uses the same ordered perimeter as contour
    contour = MillingGen.mill_feature_paths(records[0], 'contour')['paths']
    helical = MillingGen.mill_feature_paths(records[0], 'helical')['paths']
    assert [g.wkb for g in helical] == [g.wkb for g in contour]


def test_excellon_contour_handles_equal_oversized_and_empty_features():
    from appPlugins.ToolMilling import MillingGen

    def tool(drills=(), slots=(), dia=1.0, mill=0.5, offset_type=0, offset_value=0.1):
        return dict(tooldia=dia, drills=list(drills), slots=list(slots), data=dict(
            tools_mill_milling_type='both', tools_mill_milling_dia=mill,
            tools_mill_offset_type=offset_type, tools_mill_offset_value=offset_value,
            tools_mill_milling_overlap=20.0))

    harness = MillingHarness_milling_lifecycle()
    harness.app = SimpleNamespace(abort_flag=False, log=SimpleNamespace(debug=lambda *_: None),
                                  proc_container=SimpleNamespace(update_view_text=lambda *_: None))

    def paths(record, method):
        return MillingGen.mill_feature_paths(record, method, overlap=0.2)['paths']

    equal = MillingGen.excellon_feature_records(
        tool([Point(0, 0)], [((2, 0), (3, 0))], dia=1.0, mill=1.0), 1.0, 32)
    assert [r['compensated_radius'] for r in equal] == [0.0, 0.0]
    for method in ('contour', 'pocket', 'helical'):
        assert not paths(equal[0], method)
        line, = paths(equal[1], method)
        assert list(line.coords) == [(2, 0), (3, 0)]
    with pytest.raises(ValueError):
        MillingGen.mill_feature_paths(equal[0], 'spiral')

    oversized = MillingGen.excellon_feature_records(
        tool([Point(0, 0)], [((2, 0), (3, 0))], dia=0.4, mill=0.5), 0.5, 32)
    assert all(r['compensated_radius'] < 0 for r in oversized)
    for method in ('contour', 'pocket', 'helical'):
        assert all(not paths(r, method) for r in oversized)

    # A positive compensated radius cannot make an oversized cutter fit.
    for dia, mill, offset_type in ((1.0, 1.0, 2), (0.4, 0.5, 2), (0.4, 0.5, 3), (1.0, 1.0, 3)):
        records = MillingGen.excellon_feature_records(
            tool([Point(0, 0)], [((2, 0), (3, 0))], dia=dia, mill=mill,
                 offset_type=offset_type, offset_value=0.25), mill, 32)
        assert len(records) == 2 and all(r['compensated_radius'] > 0 for r in records)
        for record in records:
            for method in ('contour', 'helical', 'pocket'):
                assert not paths(record, method)

    assert MillingGen.excellon_feature_records(tool(), 0.5, 32) == []
    record = tool()
    record['data']['tools_mill_milling_method'] = 'contour'
    assert not harness._paint_excellon_tool_geometry(record, 32)


def test_excellon_equal_or_oversized_cutters_fail_the_job_for_every_method():
    for method in ('contour', 'pocket', 'helical'):
        for size, mill, offset in ((2.0, 2.0, 0), (0.4, 0.5, 0), (0.4, 0.5, 2)):
            app, __, jobs, result = excellon_paint(
                sizes=(size,), mill_dia=mill,
                settings=dict(tools_mill_milling_method=method, tools_mill_milling_advance=0.4,
                              tools_mill_offset_type=offset))
            assert result == 'fail' and not jobs
            assert '[ERROR_NOTCL]' in messages(app)
            assert str(size) in messages(app)


@pytest.mark.parametrize('method, drop', [
    ('pocket', ('tools_mill_milling_method', 'tools_mill_multidepth')),
    ('contour', ('tools_mill_cutz',)),
    ('helical', ('tools_mill_milling_advance',)),
])
def test_excellon_preflight_uses_resolved_job_settings(method, drop):
    outputs = []
    for deferred in (False, True):
        app, __, jobs, result = excellon_paint(
            sizes=(2.,), use_thread=deferred, settings=dict(tools_mill_milling_method=method), drop=drop)
        if deferred:
            assert not jobs
            task = app.worker_task.emit.call_args.args[0]
            task['fcn'](*task['params'])
        assert result is None and len(jobs) == 1, messages(app)
        tool = jobs[0].tools[1]
        assert tool['data']['tools_mill_milling_method'] == method
        outputs.append(tool['gcode'])
    assert outputs[0] == outputs[1]


def test_excellon_preflight_rejects_missing_cut_depth():
    for deferred in (False, True):
        app, __, jobs, result = excellon_paint(
            sizes=(2.,), use_thread=deferred, settings=dict(tools_mill_milling_method='contour', tools_mill_cutz=None))
        assert result == 'fail' and not jobs
        assert '[ERROR_NOTCL]' in messages(app)


@pytest.mark.parametrize('method, advance, overlap, seg_x, limit', [
    ('helical', .01, 0, 0, 1000),
    ('helical', .25, 0, 0, 150),  # two 16-edge holes, four descending turns plus finishing
    ('helical', .5, 0, .01, 1000),
    ('pocket', 0, 99, 0, 1000),
])
def test_excellon_rejects_excessive_path_expansion(method, advance, overlap, seg_x, limit):
    app, __, jobs, result = excellon_paint(
        sizes=(2.,), options=dict(geometry_seg_x=seg_x, tools_mill_expansion_point_limit=limit),
        settings=dict(tools_mill_milling_method=method, tools_mill_milling_advance=advance,
                      tools_mill_milling_overlap=overlap))
    assert result == 'fail' and not jobs
    assert '[ERROR_NOTCL]' in messages(app) and str(limit) in messages(app)


def test_excellon_raised_expansion_limit_allows_a_job_rejected_by_default():
    settings = dict(tools_mill_milling_method='helical', tools_mill_milling_advance=.0001)
    app, __, jobs, result = excellon_paint(
        sizes=(2.,), settings=settings, options=dict(tools_mill_expansion_point_limit=100000))
    assert result == 'fail' and not jobs
    app, __, jobs, result = excellon_paint(
        sizes=(2.,), settings=settings, options=dict(tools_mill_expansion_point_limit=1000000))
    assert result is None and len(jobs) == 1, messages(app)


def test_excellon_invalid_expansion_limit_falls_back_to_the_default():
    from appPlugins.ToolMilling import MillingGen

    app, __, jobs, result = excellon_paint(
        sizes=(2.,), options=dict(tools_mill_expansion_point_limit='bad'),
        settings=dict(tools_mill_milling_method='helical', tools_mill_milling_advance=.00001))
    assert result == 'fail' and not jobs
    assert str(MillingGen.EXCELLON_POINT_LIMIT) in messages(app)


@pytest.mark.parametrize('method', ['contour', 'pocket', 'helical'])
def test_excellon_large_hole_stays_within_the_max_deviation_of_the_true_circle(method):
    # 20 mm hole, 0.8 mm bit: the path radius is 9.6 mm. The chords of the cut are compared with the TRUE circle.
    app, __, jobs, result = excellon_paint(
        sizes=(20.,), mill_dia=.8,
        options=dict(geometry_circle_steps_mode='adaptive', geometry_circle_tolerance=5.),
        settings=dict(tools_mill_milling_method=method, tools_mill_milling_advance=1., tools_mill_cutz=-1.,
                      tools_mill_multidepth=False))
    assert len(jobs) == 1, messages(app)
    points = xy_cuts(jobs[0].tools[1]['gcode'])
    radius = 9.6
    deviations = []
    for a, b in zip(points, points[1:]):
        if abs(math.hypot(*a) - radius) < 1e-3 and abs(math.hypot(*b) - radius) < 1e-3:
            deviations.append(radius - math.hypot((a[0] + b[0]) / 2, (a[1] + b[1]) / 2))
    assert len(deviations) > 20
    assert max(deviations) <= 0.005 + 0.0002


@pytest.mark.parametrize('slots', [False, True])
def test_excellon_all_cut_methods_run_clockwise(slots):
    signs = {}
    for method in ('contour', 'pocket', 'helical'):
        app, __, jobs, result = excellon_paint(
            sizes=(3.,), mill_dia=.8, slots={1: [((0., 0.), (4., 0.))]} if slots else None,
            settings=dict(tools_mill_milling_method=method, tools_mill_milling_advance=1., tools_mill_cutz=-1.,
                          tools_mill_multidepth=False, tools_mill_milling_type='slots' if slots else 'drills'))
        assert len(jobs) == 1, messages(app)
        points = [p for p in xy_cuts(jobs[0].tools[1]['gcode']) if slots or p[0] < 5]
        area = sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1])) / 2
        signs[method] = area < 0
    assert signs == {'contour': True, 'pocket': True, 'helical': True}


def test_excellon_ordinary_boards_stay_below_the_default_expansion_limit():
    from appPlugins.ToolMilling import MillingGen

    app = make_app()
    for method, count in (('contour', 3000), ('pocket', 1500), ('helical', 1500)):
        data = dict(tool_data(app, 1, 'default'), tools_mill_milling_type='drills', tools_mill_milling_dia=.8,
                    tools_mill_milling_method=method, tools_mill_cutz=-1.7, tools_mill_multidepth=True,
                    tools_mill_depthperpass=.5, tools_mill_milling_advance=.3, tools_mill_milling_overlap=10.0)
        tool = {'tooldia': 1., 'drills': [Point(i, 0) for i in range(count)], 'slots': [], 'data': data}
        steps = MillingGen.excellon_circle_steps(app.options, tool)
        records = MillingGen.excellon_feature_records(tool, .8, steps)
        total = sum(MillingGen.excellon_point_estimate(r, data, 0, 0) for r in records)
        assert 0 < total < MillingGen.EXCELLON_POINT_LIMIT, (method, total)
        assert app.options['tools_mill_expansion_point_limit'] == MillingGen.EXCELLON_POINT_LIMIT


@pytest.mark.parametrize('overlap_in_record, method', [(True, 'pocket'), (False, 'contour')])
def test_excellon_record_without_a_cut_method_is_pocket_only_when_it_is_old(overlap_in_record, method):
    drop = ('tools_mill_milling_method',) + (() if overlap_in_record else ('tools_mill_milling_overlap',))
    app, __, jobs, result = excellon_paint(
        sizes=(2.,), options=dict(tools_mill_milling_method='contour'), drop=drop)
    assert len(jobs) == 1, messages(app)
    assert jobs[0].tools[1]['data']['tools_mill_milling_method'] == method


@pytest.mark.parametrize('units', ['MM', 'IN'])
@pytest.mark.parametrize('as_text', [False, True])
def test_excellon_custom_offset_is_a_length_in_the_project_units(units, as_text):
    factor = 1 / 25.4 if units == 'IN' else 1
    offset = -0.2 * factor
    app, __, jobs, result = excellon_paint(
        sizes=(3.,), mill_dia=1., options=dict(units=units),
        settings=dict(tools_mill_milling_method='contour', tools_mill_offset_type=3,
                      tools_mill_offset_value=repr(offset) if as_text else offset))
    assert len(jobs) == 1, messages(app)
    minx, __, maxx, ___ = jobs[0].tools[1]['solid_geometry'][0].bounds
    assert (maxx - minx) / factor == pytest.approx(1.6, abs=1e-3)


@pytest.mark.parametrize('cut_z, advance, turns', [(-1.7, 0.5, 3.4), (-0.3, 0.1, 3), (-0.2, 0.5, 1)])
def test_excellon_helical_distance_on_holes_and_slots(cut_z, advance, turns):
    from appPlugins.ToolMilling import MillingGen

    tool = dict(tooldia=4, drills=[Point(0, 0)], slots=[((0, 0), end) for end in [(20, 0), (0, 20), (12, 16)]],
                data=dict(tools_mill_milling_type='both', tools_mill_offset_type=0))
    records = MillingGen.excellon_feature_records(tool, 2, 64)
    assert len(records) == 4
    for record in records:
        paths = MillingGen.mill_feature_paths(record, 'helical')['paths']
        ring, = paths
        path = MillingGen.helical_feature_path(paths, cut_z, advance)
        assert path[0] == (*ring.coords[0], 0)
        distance = 0
        for previous, point in zip(path, path[1:]):
            step = math.dist(previous[:2], point[:2])
            assert step > 0
            distance += step
            assert previous[2] >= point[2] >= cut_z
            assert point[2] == pytest.approx(max(cut_z, -min(advance, -cut_z) * distance / ring.length))
            if previous[2] > cut_z == point[2]:
                assert distance / ring.length == pytest.approx(turns)
                assert point == path[-1]
        assert path[-1][2] == cut_z
        assert distance / ring.length == pytest.approx(turns + 1)


def test_helical_feature_path_covers_irregular_outlines_and_open_cutouts():
    from appPlugins.ToolMilling import MillingGen

    outline = Polygon([(0, 0), (6, 0), (6, 1), (2, 1), (2, 4), (4, 4), (4, 5), (0, 5)]).exterior
    cutout = LineString([(0, 0), (4, 0), (4, 1), (1, 1), (1, 3), (0, 3)])
    cut_z, advance = -1.0, 0.3
    tol = 1e-9
    for source, closed, travel_turns in ((outline, True, 1 / advance + 1), (cutout, False, 5)):
        path = MillingGen.helical_feature_path([source], cut_z, advance)
        assert path and path[0][2] == 0 and path[-1][2] == cut_z
        assert all(a[2] >= b[2] >= cut_z for a, b in zip(path, path[1:]))
        corridor = source.buffer(tol)
        moves = [LineString([a[:2], b[:2]]) for a, b in zip(path, path[1:])]
        assert all(move.length > 0 for move in moves)
        assert all(abs(a[2] - b[2]) <= advance * move.length / source.length + tol
                   for a, b, move in zip(path, path[1:], moves))
        # every move follows the outline or cutout: no chord across corners or the open gap
        assert all(corridor.covers(move) for move in moves)
        full = LineString([(x, y) for x, y, z in path if z == cut_z])
        assert full.length == pytest.approx(source.length, rel=1e-9)
        assert all(Point(x, y).distance(full) <= tol for x, y in source.coords)
        assert sum(move.length for move in moves) == pytest.approx(travel_turns * source.length, rel=1e-9)
        if closed:
            assert full.is_closed
        else:
            assert {tuple(full.coords[0]), tuple(full.coords[-1])} == {tuple(source.coords[0]),
                                                                       tuple(source.coords[-1])}


def test_ramp_feature_path_covers_outlines_and_open_cutouts():
    from appPlugins.ToolMilling import MillingGen

    outline = Polygon([(0, 0), (6, 0), (6, 1), (2, 1), (2, 4), (4, 4), (4, 5), (0, 5)]).exterior
    cutout = LineString([(0, 0), (4, 0), (4, 1), (1, 1), (1, 3), (0, 3)])
    long_line = LineString([(0, 0), (100, 0)])
    tol = 1e-9
    for source, depths, angle in (
        (outline, [-0.3, -0.6, -0.9, -1.0], 30.0),
        (cutout, [-0.3, -0.6, -0.9, -1.0], 30.0),
        (LineString([(0, 0), (1, 0), (1, 1), (0, 0)]), [-1.0], 10.0),
        (LineString([(0, 0), (1, 0), (1, 1)]), [-1.0], 10.0),
        (long_line, [-0.6, -1.2, -1.8], 3.0),
    ):
        cut_z, depthperpass = depths[-1], -depths[0]
        slope = math.tan(math.radians(angle))
        path = MillingGen.ramp_feature_path([source], cut_z, depthperpass, angle)
        assert path and path[0] == (*source.coords[0], 0.0) and path[-1][2] == cut_z
        assert all(a[2] >= b[2] >= cut_z for a, b in zip(path, path[1:]))
        corridor = source.buffer(tol)
        moves = [LineString([a[:2], b[:2]]) for a, b in zip(path, path[1:])]
        assert all(move.length > 0 for move in moves)
        assert all(abs(a[2] - b[2]) <= slope * move.length + tol
                   for a, b, move in zip(path, path[1:], moves))
        # every move follows the outline or cutout: no chord across corners or the open gap
        assert all(corridor.covers(move) for move in moves)
        expected_travel = 0.0
        previous = 0.0
        end = source.coords[0]
        span = source.length
        for depth in depths:
            ramp = (previous - depth) / slope
            full = LineString([(x, y) for x, y, z in path if abs(z - depth) <= tol])
            assert source.difference(full.buffer(tol)).is_empty
            if source.is_closed:
                assert full.is_closed
                phase = -depth / slope % span
                approach = 0.0
            else:
                # On short paths the ramp can bounce repeatedly before reaching depth.
                phase = ramp % (2 * span)
                phase = min(phase, 2 * span - phase)
                approach = min(phase, span - phase)
                if end == source.coords[-1]:
                    phase = span - phase
                end = source.coords[-1] if phase < span / 2 else source.coords[0]
                assert full.coords[-1] == pytest.approx(end, abs=tol)
            assert full.coords[0] == pytest.approx(source.interpolate(phase).coords[0], abs=tol)
            assert full.length == pytest.approx(span + approach, rel=1e-9)
            expected_travel += ramp + span + approach
            previous = depth
        travel = sum(move.length for move in moves)
        assert travel == pytest.approx(expected_travel, rel=1e-9)
        if source is long_line:
            assert travel <= 369.0


def test_ramp_feature_path_invalid_abort_and_pathological_output(monkeypatch):
    from appPlugins.ToolMilling import MillingGen

    source = box(0, 0, 1, 1).exterior
    for paths in ([], [LineString()], [LineString([(0, 0), (0, 0)])], [source, source]):
        assert MillingGen.ramp_feature_path(paths, -1, .5, 30) == []
    for cut_z, depthperpass, angle in [
        (0, .5, 30), (1, .5, 30), (math.nan, .5, 30), (-math.inf, .5, 30),
        (-1, 0, 30), (-1, -.5, 30), (-1, math.nan, 30), (-1, math.inf, 30),
        (-1, .5, 0), (-1, .5, 90), (-1, .5, -10), (-1, .5, 100), (-1, .5, math.nan),
    ]:
        assert MillingGen.ramp_feature_path([source], cut_z, depthperpass, angle) == []
    assert MillingGen.ramp_feature_path([source], -1, 1, 1e-9) == []
    assert MillingGen.ramp_feature_path([source], -1, 1e-9, 30) == []

    def abort():
        raise RuntimeError('abort')

    with pytest.raises(RuntimeError, match='abort'):
        MillingGen.ramp_feature_path([source], -1, .5, 30, check_abort=abort)
    complete = MillingGen.ramp_feature_path([source], -1, .5, 30)
    assert complete and complete[-1][2] == -1
    monkeypatch.setattr(MillingGen, 'EXCELLON_POINT_LIMIT', len(complete) - 1)
    assert MillingGen.ramp_feature_path([source], -1, .5, 30) == []


@pytest.mark.parametrize('settings, levels, drop', [
    (dict(tools_mill_multidepth=False), [-1.0], ('tools_mill_depth_strategy',)),
    (dict(tools_mill_multidepth=True), [-1.0, -0.9, -0.6, -0.3], ('tools_mill_depth_strategy',)),
    (dict(), [-1.0], ()),
    (dict(tools_mill_depth_strategy='single', tools_mill_multidepth=True), [-1.0], ()),
    (dict(tools_mill_depth_strategy='multi', tools_mill_multidepth=False), [-1.0, -0.9, -0.6, -0.3], ()),
])
def test_geometry_depth_strategy_legacy_and_explicit_single_multi(settings, levels, drop):
    app, job = milling_job(1, from_tcl=True, drop=drop, data=dict(
        tools_mill_cutz=-1.0, tools_mill_depthperpass=.3, **settings))
    assert job != 'fail', messages(app)
    z_values = sorted({float(z) for z in re.findall(r'Z(-?[0-9.]+)', job.tools[1]['gcode']) if float(z) < 0})
    assert z_values == levels


@pytest.mark.parametrize('strategy, params', [
    ('helical', dict(tools_mill_advance=0.4)),
    ('ramp', dict(tools_mill_depthperpass=0.5, tools_mill_ramp_angle=80.0)),
])
def test_geometry_coordinated_strategy_emits_full_depth_safe_gcode(strategy, params):
    plain = _coordinated_final_travel(strategy, params, extra=False)
    extended = _coordinated_final_travel(strategy, params, extra=True)
    for path, before, after in zip(PATHS, plain, extended):
        if path.is_closed:
            assert before == pytest.approx(30.0)
            assert after == pytest.approx(31.5)
        else:
            assert before >= path.length
            assert after == pytest.approx(before)


def _coordinated_final_travel(strategy, params, extra):
    app, job = milling_job(1, from_tcl=True, data=dict(
        tools_mill_extracut=extra, tools_mill_extracut_length=1.5,
        tools_mill_cutz=-1.0, tools_mill_travelz=2.0, tools_mill_feedrate=100.0,
        tools_mill_feedrate_z=10.0, tools_mill_depth_strategy=strategy, **params))
    assert job != 'fail', messages(app)
    tool = job.tools[1]
    parsed = tool['gcode_parsed']
    assert [entry['kind'][0] for entry in parsed] == ['T', 'C'] * len(PATHS)
    segments = [entry['geom'] for entry in parsed]
    assert all(a.coords[-1] == b.coords[0] for a, b in zip(segments, segments[1:]))
    assert all(len(entry['geom'].coords) > 2 for entry in parsed if entry['kind'][0] == 'C')

    corridors = [path.buffer(1e-6) for path in PATHS]
    final_travel = [0.0] * len(PATHS)
    position = dict(X=0.0, Y=0.0, Z=0.0)
    cut_z_values = []
    feed = None
    for line in tool['gcode'].splitlines():
        if match := re.search(r'F([0-9.]+)', line):
            feed = float(match.group(1))
        match = re.match(r'^G0?([01]) ', line)
        if not match:
            continue
        words = {key: float(value) for key, value in re.findall(r'([XYZ])(-?[0-9.]+)', line)}
        if not words:
            continue
        before = dict(position)
        position.update(words)
        move = (before['X'], before['Y'], position['X'], position['Y'])
        if 'X' in words or 'Y' in words:
            if match.group(1) == '0':
                assert position['Z'] > 0.0 and before['Z'] > 0.0, line
            elif position['Z'] <= 0.0:
                assert {'X', 'Y', 'Z'} <= set(words), line
                if strategy == 'ramp':
                    if position['Z'] < before['Z']:
                        assert feed == pytest.approx(10 / math.sin(math.radians(80)), abs=0.01)
                    else:
                        assert feed == 100
                segment = LineString([move[:2], move[2:]])
                index = next((i for i, corridor in enumerate(corridors) if corridor.covers(segment)), None)
                assert index is not None, line
                if before['Z'] == position['Z'] == -1.0:
                    final_travel[index] += segment.length
        if 'Z' in words and position['Z'] <= 0.0:
            cut_z_values.append(position['Z'])
    assert cut_z_values and min(cut_z_values) == -1.0
    assert all(z >= -1.0 for z in cut_z_values)
    assert tool['gcode'].count('Z-1.0000') >= len(PATHS)
    return final_travel


def test_geometry_depth_strategy_rejects_invalid_settings_and_posts():
    from appPlugins.ToolMilling.Milling import tool_setting_problems

    invalid = [
        dict(tools_mill_depth_strategy='spiral'),
        dict(tools_mill_depth_strategy='helical', tools_mill_advance=0.0),
        dict(tools_mill_depth_strategy='helical', tools_mill_advance=-0.5),
        dict(tools_mill_depth_strategy='helical', tools_mill_advance=float('nan')),
        dict(tools_mill_depth_strategy='ramp', tools_mill_depthperpass=0.0, tools_mill_ramp_angle=30.0),
        dict(tools_mill_depth_strategy='ramp', tools_mill_depthperpass=0.3, tools_mill_ramp_angle=90.0),
        dict(tools_mill_depth_strategy='ramp', tools_mill_depthperpass=0.3, tools_mill_ramp_angle=float('nan')),
        dict(tools_mill_depth_strategy='multi', tools_mill_depthperpass=0.0),
    ]
    for data in invalid:
        app, job = milling_job(1, from_tcl=True, data=dict(tools_mill_cutz=-1.0, **data))
        assert job == 'fail' and '[ERROR' in messages(app)
    # A laser ignores even invalid values in the hidden depth controls.
    laser = dict(tools_mill_ppname_g='GRBL_laser', tools_mill_depth_strategy='single')
    _, single = milling_job(1, pp='GRBL_laser', from_tcl=True, data=laser)
    for strategy in ('helical', 'ramp'):
        data = dict(laser, tools_mill_depth_strategy=strategy, tools_mill_advance=0.0,
                    tools_mill_depthperpass=0.0, tools_mill_ramp_angle=90.0)
        assert not tool_setting_problems(data, generation=True)
        app, job = milling_job(1, pp='GRBL_laser', from_tcl=True, data=data)
        assert job != 'fail', messages(app)
        assert job.tools[1]['gcode'] == single.tools[1]['gcode']

    for strategy, params in (('helical', dict(tools_mill_advance=0.4)),
                             ('ramp', dict(tools_mill_depthperpass=0.3, tools_mill_ramp_angle=30.0))):
        for post in ('hpgl', 'Check_points'):
            app, job = milling_job(1, pp=post, from_tcl=True, data=dict(
                tools_mill_cutz=-1.0, tools_mill_ppname_g=post, tools_mill_depth_strategy=strategy, **params))
            assert job == 'fail' and '[ERROR_NOTCL]' in messages(app)
            text = messages(app).lower()
            assert strategy in text and post.lower() in text


def test_tool_setting_problems_honors_unprefixed_depth_strategy():
    from appPlugins.ToolMilling.Milling import tool_setting_problems

    base = saved_tool()['data']
    for key in ('tools_mill_depth_strategy', 'tools_mill_advance', 'tools_mill_ramp_angle',
                'tools_mill_depthperpass', 'tools_mill_multidepth'):
        base.pop(key, None)
    cases = [
        dict(depth_strategy='spiral'),
        dict(depth_strategy='helical', advance=0.0),
        dict(depth_strategy='ramp', depthperpass=0.3, ramp_angle=90.0),
        dict(depth_strategy='multi', depthperpass=0.0),
        dict(depth_strategy='ramp', tools_mill_depthperpass=0.3, tools_mill_ramp_angle=0.0),
    ]
    for changes in cases:
        data = dict(base, **changes)
        problems = tool_setting_problems(data)
        assert any(level == 'error' for level, _keys, _msg in problems), changes


def test_geometry_depth_strategy_guards_output_size_and_precision(monkeypatch):
    for depth, step, angle in [(-0.004, 0.1, 3), (-0.9, 0.3, 89)]:
        app, job = milling_job(1, from_tcl=True, options={'cncjob_coords_decimals': 2}, data=dict(
            tools_mill_cutz=depth, tools_mill_depth_strategy='ramp', tools_mill_depthperpass=step,
            tools_mill_ramp_angle=angle))
        assert job == 'fail' and 'precision' in messages(app).lower(), (depth, messages(app))

    from appPlugins.ToolMilling import MillingGen

    # The ramp reaches the far endpoint, so only the return traversal is needed.
    with monkeypatch.context() as patch:
        patch.setitem(globals(), 'PATHS', [LineString([(0, 0), (1, 0)])])
        ramp = dict(tools_mill_cutz=-1.0, tools_mill_depth_strategy='ramp',
                    tools_mill_depthperpass=1.0, tools_mill_ramp_angle=45.0)
        app, job = milling_job(1, from_tcl=True, data=ramp, options=dict(tools_mill_expansion_point_limit=3))
        assert job != 'fail', messages(app)
        app, job = milling_job(1, from_tcl=True, data=ramp, options=dict(tools_mill_expansion_point_limit=2))
        assert job == 'fail' and 'limit of 2' in messages(app).lower()

    cases = [('helical', dict(tools_mill_advance=0.4)),
             ('ramp', dict(tools_mill_depthperpass=0.3, tools_mill_ramp_angle=30.0))]
    old_limit = MillingGen.EXCELLON_POINT_LIMIT
    try:
        MillingGen.EXCELLON_POINT_LIMIT = 5
        for strategy, params in cases:
            app, job = milling_job(1, from_tcl=True, data=dict(
                tools_mill_cutz=-1.0, tools_mill_depth_strategy=strategy, **params))
            assert job == 'fail' and 'limit' in messages(app).lower()
        # a shallow cut clamps Advance like the generator: 9 points per ring (not 7 unclamped)
        MillingGen.EXCELLON_POINT_LIMIT = 8
        app, job = milling_job(1, from_tcl=True, data=dict(
            tools_mill_cutz=-0.1, tools_mill_depth_strategy='helical', tools_mill_advance=0.4))
        assert job == 'fail' and 'limit' in messages(app).lower()
    finally:
        MillingGen.EXCELLON_POINT_LIMIT = old_limit
    for strategy, params in cases:
        app, job = milling_job(1, from_tcl=True, options={'cncjob_coords_decimals': 0}, data=dict(
            tools_mill_cutz=-1.0, tools_mill_depth_strategy=strategy, **params))
        assert job == 'fail'
        assert 'precision' in messages(app).lower() or 'orbit' in messages(app).lower()


def test_geometry_and_excellon_depth_settings_do_not_leak_into_each_other():
    stale_excellon = dict(tools_mill_excellon_helical=True, tools_mill_milling_method='helical',
                          tools_mill_milling_advance=0.05, tools_mill_keep_direction=True,
                          tools_mill_multidepth=True, tools_mill_depthperpass=0.5)
    for explicit, levels in (('single', [-1.0]), (None, [-1.0, -0.5])):
        data = dict(tools_mill_cutz=-1.0, **stale_excellon)
        if explicit is not None:
            data['tools_mill_depth_strategy'] = explicit
        app, job = milling_job(1, from_tcl=True, data=data,
                               drop=('tools_mill_depth_strategy',) if explicit is None else ())
        assert job != 'fail', messages(app)
        z_values = sorted({float(z) for z in re.findall(r'Z(-?[0-9.]+)', job.tools[1]['gcode'])
                           if float(z) < 0})
        assert z_values == levels

    stale = dict(tools_mill_depth_strategy='ramp', tools_mill_advance='bad', tools_mill_ramp_angle=999.0,
                 tools_mill_depthperpass=0.2, tools_mill_multidepth=True)
    for method, extra in (('pocket', {}), ('contour', {}), ('helical', dict(tools_mill_milling_advance=0.4))):
        app, __, jobs, result = excellon_paint(
            sizes=(2.0,), options=dict(tools_mill_depth_strategy='ramp'),
            settings=dict(stale, tools_mill_milling_method=method, **extra))
        assert result is None and len(jobs) == 1, messages(app)
        assert jobs[0].tools[1]['gcode'] and 'Z-1.0000' in jobs[0].tools[1]['gcode']
        assert 'tools_mill_depth_strategy' not in jobs[0].tools[1]['data']
        assert 'tools_mill_advance' not in jobs[0].tools[1]['data']
        assert 'tools_mill_ramp_angle' not in jobs[0].tools[1]['data']


def test_complete_milling_tool_data_migrates_legacy_depth_strategy():
    milling, _jobs = milling_harness(flatcam_8_994_cutout_tool())
    cases = [
        ({'multidepth': True}, 'multi'),
        ({'multidepth': False}, 'single'),
        ({'tools_mill_multidepth': True}, 'multi'),
        ({'tools_mill_multidepth': False}, 'single'),
        ({'multidepth': True, 'depth_strategy': 'ramp'}, 'ramp'),
        ({'tools_mill_multidepth': True, 'tools_mill_depth_strategy': 'helical'}, 'helical'),
    ]
    tools = {uid: {'data': deepcopy(legacy), 'tooldia': 1.0, 'solid_geometry': []}
             for uid, (legacy, _) in enumerate(cases, 1)}

    milling._complete_milling_tool_data(tools, tool_pp_used=False)

    for uid, (legacy, expected) in enumerate(cases, 1):
        data = tools[uid]['data']
        assert data['tools_mill_depth_strategy'] == expected
        assert data['tools_mill_advance'] == 0.5
        assert data['tools_mill_ramp_angle'] == 3.0
        for key, value in legacy.items():
            assert data[key] == value


def test_excellon_tool_data_excludes_geometry_depth_settings():
    milling, _jobs = milling_harness(flatcam_8_994_cutout_tool())
    tool = {'data': {'tools_mill_milling_method': 'helical', 'tools_mill_milling_advance': 0.4,
                     'tools_mill_depth_strategy': 'ramp', 'tools_mill_advance': 0.5,
                     'tools_mill_ramp_angle': 15.0},
            'tooldia': 1.0, 'solid_geometry': []}

    milling._complete_milling_tool_data({1: tool}, tool_pp_used=False, excellon=True)

    assert 'tools_mill_depth_strategy' not in tool['data']
    assert 'tools_mill_advance' not in tool['data']
    assert 'tools_mill_ramp_angle' not in tool['data']
    assert tool['data']['tools_mill_milling_method'] == 'helical'
    assert tool['data']['tools_mill_milling_advance'] == 0.4


def test_cncjob_mill_excellon_persists_and_infers_existing_helical_jobs():
    import json
    from camlib import dict2obj, to_dict

    app, __, jobs, result = excellon_paint(
        sizes=(2.0,), settings={'tools_mill_milling_method': 'helical',
                                'tools_mill_milling_advance': 0.5})
    assert result is None and len(jobs) == 1, messages(app)
    job = jobs[0]
    assert job.mill_excellon is True
    saved = json.loads(json.dumps(job.to_dict(), default=to_dict), object_hook=dict2obj)
    assert saved['mill_excellon'] is True

    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        reloaded = CNCJobObject('reloaded', app)
    reloaded.from_dict(saved)
    assert reloaded.mill_excellon is True
    assert reloaded._mill_depth_strategy(next(iter(reloaded.tools.values()))['data']) == 'excellon_helical'

    old = json.loads(json.dumps(job.to_dict(), default=to_dict), object_hook=dict2obj)
    old.pop('mill_excellon', None)
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        old_job = CNCJobObject('old', app)
    old_job.from_dict(old)
    assert old_job.mill_excellon is True
    assert old_job._mill_depth_strategy(next(iter(old_job.tools.values()))['data']) == 'excellon_helical'

    app2, geo_job = milling_job(1, from_tcl=True, data=dict(
        tools_mill_cutz=-1.0, tools_mill_depth_strategy='helical', tools_mill_advance=0.4))
    assert geo_job != 'fail', messages(app2)
    assert geo_job.mill_excellon is False
    geo_saved = json.loads(json.dumps(geo_job.to_dict(), default=to_dict), object_hook=dict2obj)
    assert geo_saved['mill_excellon'] is False
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        geo_reloaded = CNCJobObject('geo_reloaded', app2)
    geo_reloaded.from_dict(geo_saved)
    assert geo_reloaded.mill_excellon is False
    assert geo_reloaded._mill_depth_strategy(
        next(iter(geo_reloaded.tools.values()))['data']) == 'helical'


def test_excellon_helical_no_orbit_or_invalid_depth():
    from appPlugins.ToolMilling import MillingGen

    for paths in ([], [LineString()], [LineString([(0, 0), (0, 0)])]):
        assert MillingGen.helical_feature_path(paths, -1, 0.5) == []
    for depth, advance in [(-1, 0), (-1, -1), (-1, math.nan), (-math.inf, 1), (0, 1)]:
        assert MillingGen.helical_feature_path([box(0, 0, 1, 1).exterior], depth, advance) == []


def test_excellon_zero_length_slot_helical_reuses_the_round_hole_path():
    from appPlugins.ToolMilling import MillingGen

    def geometry(drills, slots):
        tool = dict(tooldia=2.0, drills=drills, slots=slots, data=dict(
            tools_mill_milling_type='both', tools_mill_milling_dia=0.5,
            tools_mill_offset_type=0, tools_mill_offset_value=0.1,
            tools_mill_milling_overlap=50.0))
        record, = MillingGen.excellon_feature_records(tool, 0.5, 32)
        return record['kind'], MillingGen.mill_feature_paths(record, 'helical')['paths']

    slot_kind, slot_paths = geometry([], [((3.0, 4.0), (3.0, 4.0))])
    drill_kind, drill_paths = geometry([Point(3.0, 4.0)], [])
    assert (slot_kind, drill_kind) == ('slot', 'drill')
    assert [g.wkb for g in slot_paths] == [g.wkb for g in drill_paths]
    assert MillingGen.helical_feature_path(slot_paths, -1.0, 0.5) == MillingGen.helical_feature_path(
        drill_paths, -1.0, 0.5)


def test_excellon_contour_acceptance_lengths_follow_the_circle_resolution():
    from appPlugins.ToolMilling import MillingGen
    from camlib import circle_quad_segs

    def tool(dia, mill, drills=(), slots=()):
        return dict(tooldia=dia, drills=list(drills), slots=list(slots), data=dict(
            tools_mill_milling_type='both', tools_mill_milling_dia=mill,
            tools_mill_offset_type=0, tools_mill_offset_value=0.1,
            tools_mill_milling_overlap=20.0))

    for steps in (32, 64):
        q = circle_quad_segs(steps)
        n = 4 * q
        # Circular hole: feature dia 10.0, mill dia 2.0 -> compensated radius 4.0, perimeter dia 8.0
        record, = MillingGen.excellon_feature_records(
            tool(10.0, 2.0, drills=[Point(0, 0)]), 2.0, steps)
        path, = MillingGen.mill_feature_paths(record, 'contour')['paths']
        assert record['compensated_radius'] == pytest.approx(4.0)
        assert path.is_ring and path.is_closed and len(path.coords) == n + 1
        expected_circle = 2 * n * 4.0 * math.sin(math.pi / n)
        ideal_circle = 2 * math.pi * 4.0
        assert ideal_circle == pytest.approx(25.1327, abs=5e-5)
        assert path.length == pytest.approx(expected_circle)
        assert path.length < ideal_circle
        assert path.bounds == pytest.approx((-4.0, -4.0, 4.0, 4.0))

        # Slot: centerline 10.0, width 6.0, mill dia 2.0 -> compensated radius 2.0
        record, = MillingGen.excellon_feature_records(
            tool(6.0, 2.0, slots=[((0.0, 0.0), (10.0, 0.0))]), 2.0, steps)
        path, = MillingGen.mill_feature_paths(record, 'contour')['paths']
        assert record['compensated_radius'] == pytest.approx(2.0)
        assert path.is_ring and path.is_closed and len(path.coords) == n + 3
        expected_slot = 2 * 10.0 + 2 * n * 2.0 * math.sin(math.pi / n)
        ideal_slot = 2 * 10.0 + 2 * math.pi * 2.0
        assert ideal_slot == pytest.approx(32.5664, abs=5e-5)
        assert path.length == pytest.approx(expected_slot)
        assert path.length < ideal_slot
        assert path.bounds == pytest.approx((-2.0, -2.0, 12.0, 2.0))
        # both straight sides stay, the ends are semicircular
        segments = list(zip(path.coords, path.coords[1:]))
        assert sorted(round(math.dist(a, b), 6) for a, b in segments
                      if abs(math.dist(a, b) - 10.0) < 1e-6) == [10.0, 10.0]
        centerline = LineString([(0.0, 0.0), (10.0, 0.0)])
        assert all(centerline.distance(Point(coord)) == pytest.approx(2.0, abs=1e-9)
                   for coord in path.coords)


def test_excellon_contour_rotated_slots_keep_orientation_and_dimensions():
    from appPlugins.ToolMilling import MillingGen
    from camlib import circle_quad_segs

    for angle, bounds in ((30.0, None), (90.0, (0.0, -1.0, 4.0, 13.0))):
        dx, dy = math.cos(math.radians(angle)), math.sin(math.radians(angle))
        start = (2.0, 1.0)
        end = (start[0] + 10.0 * dx, start[1] + 10.0 * dy)
        tool = dict(tooldia=6.0, drills=[], slots=[(start, end)], data=dict(
            tools_mill_milling_type='both', tools_mill_milling_dia=2.0,
            tools_mill_offset_type=0, tools_mill_offset_value=0.1,
            tools_mill_milling_overlap=20.0))
        record, = MillingGen.excellon_feature_records(tool, 2.0, 64)
        path, = MillingGen.mill_feature_paths(record, 'contour')['paths']
        q = circle_quad_segs(64)
        assert path.is_ring and path.is_closed
        assert path.length == pytest.approx(2 * 10.0 + 2 * (4 * q) * 2.0 * math.sin(math.pi / (4 * q)))
        if bounds is not None:
            assert path.bounds == pytest.approx(bounds)
        else:
            expected = LineString([start, end]).buffer(2.0, q).exterior
            assert path.bounds == pytest.approx(expected.bounds)
        segments = list(zip(path.coords, path.coords[1:]))
        long_sides = [(a, b) for a, b in segments if abs(math.dist(a, b) - 10.0) < 1e-6]
        assert len(long_sides) == 2
        for a, b in long_sides:
            side = (b[0] - a[0], b[1] - a[1])
            assert side[0] * dy - side[1] * dx == pytest.approx(0.0, abs=1e-9)
            assert abs(side[0] * dx + side[1] * dy) == pytest.approx(10.0)
        centerline = LineString([start, end])
        assert all(centerline.distance(Point(coord)) == pytest.approx(2.0, abs=1e-9)
                   for coord in path.coords)


def test_excellon_contour_offsets_set_the_final_cut_boundary():
    from appPlugins.ToolMilling import MillingGen

    for offset_type, offset_value, offset in ((0, 0.1, 0.0), (1, 0.1, -1.0),
                                              (2, 0.1, 1.0), (3, 0.25, 0.25)):
        data = dict(tools_mill_milling_type='both', tools_mill_milling_dia=2.0,
                    tools_mill_offset_type=offset_type, tools_mill_offset_value=offset_value,
                    tools_mill_milling_overlap=20.0)
        tool = dict(tooldia=10.0, drills=[Point(0, 0)], slots=[((0, 0), (10, 0))], data=data)
        radius = (10.0 - 2.0) / 2.0 + offset
        records = MillingGen.excellon_feature_records(tool, 2.0, 64)
        assert [r['offset'] for r in records] == [offset, offset]
        assert [r['compensated_radius'] for r in records] == pytest.approx([radius, radius])
        drill, slot = records
        drill_path, = MillingGen.mill_feature_paths(drill, 'contour')['paths']
        slot_path, = MillingGen.mill_feature_paths(slot, 'contour')['paths']
        assert drill_path.bounds == pytest.approx((-radius, -radius, radius, radius))
        assert slot_path.bounds == pytest.approx((-radius, -radius, 10.0 + radius, radius))

    # the real CNC job must not apply the offset a second time (Excellon geometry already carries it)
    for offset_type, offset_value, offset in ((0, 0.1, 0.0), (1, 0.1, -0.25),
                                              (2, 0.1, 0.25), (3, 0.2, 0.2)):
        app, __, jobs, result = excellon_paint(sizes=(2.0,), settings=dict(
            tools_mill_milling_method='contour', tools_mill_offset_type=offset_type,
            tools_mill_offset_value=offset_value))
        assert result is None and len(jobs) == 1
        radius = (2.0 - 0.5) / 2.0 + offset
        cuts = xy_cuts(jobs[0].tools[1]['gcode'])
        near_first = [(x, y) for x, y in cuts if x < 5.0]
        assert min(x for x, __ in near_first) == pytest.approx(-radius, abs=1e-4)
        assert max(x for x, __ in near_first) == pytest.approx(radius, abs=1e-4)
        assert all(math.hypot(x, y) == pytest.approx(radius, abs=1e-4) for x, y in near_first)


def test_excellon_contour_multidepth_reaches_cut_z_without_interior_or_extra_passes():
    hole_radius = (2.0 - 0.5) / 2.0
    for multidepth, depths in ((False, ['-1.0000']), (True, ['-0.4000', '-0.8000', '-1.0000'])):
        app, __, jobs, result = excellon_paint(sizes=(2.0,), settings=dict(
            tools_mill_milling_method='contour', tools_mill_multidepth=multidepth,
            tools_mill_depthperpass=0.4, tools_mill_cutz=-1.0))
        assert result is None and len(jobs) == 1
        job = jobs[0]
        assert list(job.tools) == [1]
        rings = job.tools[1]['solid_geometry']
        assert len(rings) == 2 and all(ring.is_ring and ring.is_closed for ring in rings)
        gcode = job.tools[1]['gcode']
        plunges = re.findall(r'^G0?1 Z(-\d+\.\d+)$', gcode, re.MULTILINE)
        assert plunges == depths * 2
        assert plunges.count(depths[-1]) == 2
        cuts = xy_cuts(gcode)
        per_ring = len(rings[0].coords) - 1
        chunks = [cuts[index:index + per_ring] for index in range(0, len(cuts), per_ring)]
        expected_first = [(round(x, 4), round(y, 4)) for x, y in rings[0].coords[1:]]
        expected_second = [(round(x, 4), round(y, 4)) for x, y in rings[1].coords[1:]]
        assert chunks == [expected_first] * len(depths) + [expected_second] * len(depths)
        # every cut stays on the perimeter around its hole: no interior passes or center connection
        for x, y in cuts:
            center = (0.0, 0.0) if x < 5.0 else (10.0, 0.0)
            assert math.hypot(x - center[0], y - center[1]) == pytest.approx(hole_radius, abs=1e-4)
        # only the rapid to each hole start: no travel between depths and no redundant second loop
        assert len(xy_rapids(gcode)) == 2


def test_excellon_helical_job_emits_one_coordinated_descent_and_finish_per_hole():
    from appPlugins.ToolMilling import MillingGen

    app, __, jobs, result = excellon_paint(sizes=(2.0,), settings=dict(
        tools_mill_milling_method='helical', tools_mill_milling_advance=0.4,
        tools_mill_multidepth=True, tools_mill_depthperpass=0.25, tools_mill_travelz=2.0,
        tools_mill_feedrate=100.0, tools_mill_feedrate_z=30.0))
    assert result is None and len(jobs) == 1, messages(app)
    job = jobs[0]
    tool = job.tools[1]
    moves = []
    position = dict(X=0., Y=0., Z=0.)
    distance = 0.
    for line in tool['gcode'].splitlines():
        if not re.match(r'^G0?[01] ', line):
            continue
        words = {k: float(v) for k, v in re.findall(r'([XYZF])(-?[\d.]+)', line)}
        before = tuple(position[k] for k in 'XYZ')
        position.update(words)
        xyz = tuple(position[k] for k in 'XYZ')
        distance += math.dist(before, xyz)
        if any(k in words for k in 'XYZ'):
            moves.append((int(line.split()[0][1:]), xyz, set(words), position.get('F')))
    for ring in tool['solid_geometry']:
        expected = MillingGen.helical_feature_path([ring], -1., 0.4)
        start = tuple(round(v, 4) for v in expected[0][:2])
        first = next(i for i, move in enumerate(moves) if move[2] >= {'X', 'Y'})
        assert moves[first][:2] == (0, (*start, 2.))
        assert moves[first + 1][:2] == (1, (*start, 0.))
        cuts = moves[first + 2:first + 1 + len(expected)]
        assert all(g == 1 and axes >= set('XYZ') for g, xyz, axes, feed in cuts)
        assert -1. < cuts[0][1][2] < 0.
        assert [m[1] for m in cuts] == [tuple(round(v, 4) for v in pt) for pt in expected[1:]]
        # one feed for the descent: its Z part is at most the Z feed (a shallow ramp keeps the XY feedrate); at Cut Z
        # the finishing orbit runs at the configured XY feedrate
        terminal = next(index for index, pt in enumerate(expected[1:]) if pt[2] == -1.)
        feeds = [feed for g, xyz, axes, feed in cuts]
        assert len(set(feeds[:terminal + 1])) == 1 and 30. < feeds[0] <= 100.
        for a, b in zip(expected, expected[1:terminal + 2]):
            assert feeds[0] * (a[2] - b[2]) / math.dist(a, b) <= 30. + 1e-6
        assert all(feed == 100. for feed in feeds[terminal + 1:])
        moves = moves[first + 1 + len(expected):]
        assert moves[0][0] == 0 and moves[0][1][2] == 2.
    assert not any(g == 1 for g, xyz, axes, feed in moves)
    # the preview has one travel and one cut path for each hole: the helical moves are joined, no point is lost
    parsed = tool['gcode_parsed']
    assert [entry['kind'][0] for entry in parsed] == ['T', 'C'] * len(tool['solid_geometry'])
    assert all(len(entry['geom'].coords) >= len(expected) for entry in parsed if entry['kind'][0] == 'C')
    segments = [entry['geom'] for entry in tool['gcode_parsed']]
    assert all(a.coords[-1] == b.coords[0] for a, b in zip(segments, segments[1:]))
    assert job.travel_distance == pytest.approx(distance, abs=0.01)
    assert 0 < job.routing_time < 10


@pytest.mark.parametrize('post', ['default', 'GRBL_11', 'Marlin'])
def test_excellon_helical_job_emits_coordinated_xyz_for_every_supported_preprocessor(post):
    from appPlugins.ToolMilling import MillingGen

    app, __, jobs, result = excellon_paint(sizes=(2.0,), settings=dict(
        tools_mill_milling_method='helical', tools_mill_milling_advance=0.4, tools_mill_ppname_g=post))
    assert result is None and len(jobs) == 1, messages(app)
    tool = jobs[0].tools[1]
    moves = []
    for line in tool['gcode'].splitlines():
        if not re.match(r'^G0?1 ', line):
            continue
        words = {k: float(v) for k, v in re.findall(r'([XYZ])(-?[\d.]+)', line)}
        if {'X', 'Y', 'Z'} <= set(words):
            moves.append((words['X'], words['Y'], words['Z']))
    expected = sum(len(MillingGen.helical_feature_path([ring], -1.0, 0.4)) - 1
                   for ring in tool['solid_geometry'])
    assert len(moves) == expected
    assert min(z for x, y, z in moves) == pytest.approx(-1.0)


@pytest.mark.parametrize('post', ['GRBL_laser', 'hpgl', 'Check_points'])
def test_excellon_helical_job_rejects_an_unsupported_preprocessor(post):
    app, __, jobs, result = excellon_paint(sizes=(2.0,), settings=dict(
        tools_mill_milling_method='helical', tools_mill_milling_advance=0.4, tools_mill_ppname_g=post))
    assert result == 'fail' and not jobs
    assert 'helical' in messages(app).lower() and post in messages(app)


def test_helical_orbit_requires_distinct_output_positions():
    for decimals in (2, 4):
        app, __, jobs, result = excellon_paint(
            sizes=(0.504,), mill_dia=0.5, options={'cncjob_coords_decimals': decimals},
            settings=dict(tools_mill_milling_method='helical', tools_mill_milling_advance=0.3))
        if decimals == 2:
            assert result == 'fail' and not jobs
            assert '[ERROR_NOTCL]' in messages(app)
        else:
            assert result is None and len(jobs) == 1
            moves = re.findall(r'X(-?[\d.]+) Y(-?[\d.]+).* Z(-?[\d.]+)', jobs[0].tools[1]['gcode'])
            assert len({(float(x), float(y)) for x, y, z in moves if abs(float(x)) < 1 and -1 < float(z) < 0}) > 1


def test_excellon_helical_job_rejects_unrepresentable_descent_precision():
    app, __, jobs, result = excellon_paint(
        sizes=(2.0,), options={'cncjob_coords_decimals': 0},
        settings=dict(tools_mill_milling_method='helical', tools_mill_milling_advance=0.4,
                      tools_mill_cutz=-1.0))
    assert result == 'fail' and not jobs
    assert 'precision' in messages(app).lower()


@pytest.mark.parametrize('feed, feed_z, size, advance, slowed', [
    (600., 60., 2.0, .4, False),    # a shallow ramp: its Z speed is far below the Z feed, so the XY feed stays
    (100., 900., 2.0, .4, False),   # a Z feed above the XY feed never raises the feed
    (600., 60., 1.0, 1.0, True)])   # a steep ramp is slowed down until its Z speed is the Z feed
def test_excellon_helical_descent_feed_keeps_the_z_speed_within_the_z_feed(feed, feed_z, size, advance, slowed):
    from appPlugins.ToolMilling import MillingGen

    app, __, jobs, result = excellon_paint(sizes=(size,), settings=dict(
        tools_mill_milling_method='helical', tools_mill_milling_advance=advance,
        tools_mill_feedrate=feed, tools_mill_feedrate_z=feed_z))
    assert result is None and len(jobs) == 1, messages(app)
    tool = jobs[0].tools[1]
    expected = MillingGen.helical_feature_path([tool['solid_geometry'][0]], -1., advance)
    allowed = min([feed] + [feed_z * math.dist(a, b) / (a[2] - b[2]) for a, b in zip(expected, expected[1:])
                            if a[2] > b[2]])
    assert (allowed < feed) == slowed
    modal, feeds = None, []
    for line in tool['gcode'].splitlines():
        if re.match(r'^G0?1 .*F', line):
            modal = float(re.search(r'F(\d+\.?\d*)', line).group(1))
        if re.match(r'^G0?1 X.* Y.* Z', line):
            feeds.append(modal)
    feeds = feeds[:len(expected) - 1]
    terminal = next(index for index, pt in enumerate(expected[1:]) if pt[2] == -1.)
    assert feeds[:terminal + 1] == [pytest.approx(allowed, abs=0.01)] * (terminal + 1)
    assert feeds[terminal + 1:] == [feed] * (len(feeds) - terminal - 1)


def test_helical_guards_read_the_text_of_the_move_of_a_post_without_x_y_words():
    # a post that writes U V W (no X Y Z words): the guards still pass a valid job and reject the same bad jobs
    import sys
    import types
    import appPreProcessor

    saved = dict(appPreProcessor.preprocessors)

    class Wordless(default):
        def position_code(self, p):
            return 'U%s V%s' % (self.coord(p, p.x), self.coord(p, p.y))

        def linear_xyz_code(self, p):
            return 'G01 ' + self.position_code(p) + ' W' + self.coord(p, p.z_cut)

    module = types.ModuleType('preprocessors.Wordless')
    module.Wordless = Wordless
    sys.modules['preprocessors.Wordless'] = module
    try:
        def run(decimals, size, cut_z=-1.0):
            return excellon_paint(sizes=(size,), mill_dia=0.5, options={'cncjob_coords_decimals': decimals},
                                  settings=dict(tools_mill_milling_method='helical', tools_mill_milling_advance=0.3,
                                                tools_mill_ppname_g='Wordless', tools_mill_cutz=cut_z))
        app, __, jobs, result = run(4, 2.0)
        assert result is None and len(jobs) == 1, messages(app)
        assert re.search(r'^G01 U-?\d+\.\d+ V-?\d+\.\d+ W-1\.0000$', jobs[0].tools[1]['gcode'], re.MULTILINE)
        app, __, jobs, result = run(2, 0.504)       # the orbit collapses to one position at 2 decimals
        assert result == 'fail' and not jobs and 'orbit' in messages(app).lower()
        app, __, jobs, result = run(0, 2.0)         # the descent steps vanish at 0 decimals
        assert result == 'fail' and not jobs and 'precision' in messages(app).lower()
    finally:
        del sys.modules['preprocessors.Wordless']
        appPreProcessor.preprocessors.clear()
        appPreProcessor.preprocessors.update(saved)


def test_excellon_contour_ignores_overlap_and_advance():
    from appPlugins.ToolMilling import MillingGen

    def geometry(overlap, advance):
        tool = dict(tooldia=10.0, drills=[Point(0, 0)], slots=[((2, 0), (8, 0))], data=dict(
            tools_mill_milling_type='both', tools_mill_milling_dia=2.0,
            tools_mill_offset_type=0, tools_mill_offset_value=0.1,
            tools_mill_milling_overlap=overlap, tools_mill_milling_advance=advance,
            tools_mill_milling_method='contour'))
        return [[g.wkb for g in MillingGen.mill_feature_paths(
                    record, 'contour', overlap=overlap / 100.0)['paths']]
                for record in MillingGen.excellon_feature_records(tool, 2.0, 64)]

    reference = geometry(0.0, 0.0)
    for overlap, advance in ((20.0, 0.3), (50.0, 1.0)):
        assert geometry(overlap, advance) == reference

    def job(overlap, advance):
        app, __, jobs, result = excellon_paint(sizes=(2.0,), settings=dict(
            tools_mill_milling_method='contour', tools_mill_milling_overlap=overlap,
            tools_mill_milling_advance=advance))
        assert result is None and len(jobs) == 1
        return jobs[0].source_file, [g.wkb for g in jobs[0].tools[1]['solid_geometry']]

    reference_job = job(0.0, 0.0)
    assert job(50.0, 1.0) == reference_job


def _pocket_spiral_path(tool, overlap=0.5, steps=64):
    from appPlugins.ToolMilling import MillingGen

    records = MillingGen.excellon_feature_records(tool, tool['data']['tools_mill_milling_dia'], steps)
    assert len(records) == 1
    result = MillingGen.mill_feature_paths(records[0], 'pocket', overlap=overlap)
    return records[0], result['paths']


def _pocket_spiral_sweep(path, record):
    return path.buffer(record['mill_dia'] / 2.0, quad_segs=64)


def _feature_area(record, quad_segs=None):
    """The feature area a pocket must clear: the feature buffered by feature_dia / 2 + offset."""
    from camlib import circle_quad_segs
    if quad_segs is None:
        quad_segs = circle_quad_segs(record['circle_steps'])
    radius = record['feature_dia'] / 2.0 + record['offset']
    shape = Point(record['center']) if record['kind'] == 'drill' else LineString([record['start'], record['end']])
    return shape.buffer(radius, quad_segs)


def _pocket_spiral_tool(feature_dia=10.0, mill_dia=2.0, drills=((0.0, 0.0),), overlay=None):
    data = dict(tools_mill_milling_type='drills', tools_mill_milling_dia=mill_dia,
                tools_mill_offset_type=0, tools_mill_offset_value=0.1,
                tools_mill_milling_overlap=50.0)
    data.update(overlay or {})
    return dict(tooldia=feature_dia, drills=[Point(x, y) for x, y in drills], slots=[], data=data)


def _pocket_slot_path(tool, overlap=0.5, steps=64):
    from appPlugins.ToolMilling import MillingGen

    records = MillingGen.excellon_feature_records(tool, tool['data']['tools_mill_milling_dia'], steps)
    assert len(records) == 1 and records[0]['kind'] == 'slot'
    result = MillingGen.mill_feature_paths(records[0], 'pocket', overlap=overlap)
    return records[0], result['paths']


def _pocket_slot_tool(feature_dia=6.0, mill_dia=2.0, slots=(((0.0, 0.0), (10.0, 0.0)),), overlay=None):
    data = dict(tools_mill_milling_type='slots', tools_mill_milling_dia=mill_dia,
                tools_mill_offset_type=0, tools_mill_offset_value=0.1,
                tools_mill_milling_overlap=50.0)
    data.update(overlay or {})
    return dict(tooldia=feature_dia, drills=[], slots=[(tuple(a), tuple(b)) for a, b in slots], data=data)


def test_excellon_pocket_spiral_acceptance_case():
    from camlib import circle_quad_segs

    record, paths = _pocket_spiral_path(_pocket_spiral_tool(10.0, 2.0), overlap=0.5, steps=64)
    assert record['compensated_radius'] == pytest.approx(4.0)
    assert len(paths) == 1
    path = paths[0]
    assert isinstance(path, LineString) and not path.is_closed
    coords = list(path.coords)
    assert all(a != b for a, b in zip(coords, coords[1:]))
    radii = [math.hypot(x, y) for x, y in coords]
    assert radii[0] == 0.0
    assert max(radii) == pytest.approx(4.0, abs=1e-12)
    # S = D * (1 - O) = 1.0 and R = 4.0: 4 spiral turns, then 1 finishing turn at the circle resolution
    n = 4 * circle_quad_segs(64)
    terminal_index = next(i for i, r in enumerate(radii) if abs(r - 4.0) < 1e-12)
    assert terminal_index == 4 * n
    assert len(coords) - 1 - terminal_index == n
    terminal = coords[terminal_index]
    assert terminal == pytest.approx((4.0, 0.0), abs=1e-9)
    assert coords[-1] == terminal
    # one radial advance per revolution
    for i in range(1, terminal_index - n + 1, 17):
        assert radii[i + n] - radii[i] == pytest.approx(1.0)
    # the whole path keeps the same turning direction
    angles = [math.atan2(y, x) for x, y in coords[1:]]
    assert all(0.0 < (a - b) % (2 * math.pi) < math.pi for a, b in zip(angles, angles[1:]))


@pytest.mark.parametrize('feature_dia, mill_dia, overlap, steps', [
    (3.2, 2.0, 0.5, 64),
])
def test_excellon_pocket_spiral_small_holes_requiring_less_than_one_turn(feature_dia, mill_dia, overlap, steps):
    record, paths = _pocket_spiral_path(_pocket_spiral_tool(feature_dia, mill_dia), overlap=overlap, steps=steps)
    radius = record['compensated_radius']
    advance = mill_dia * (1.0 - overlap)
    assert 0.0 < radius < advance
    path, = paths
    assert isinstance(path, LineString) and not path.is_closed
    coords = list(path.coords)
    assert coords[0] == pytest.approx((0.0, 0.0), abs=0.0)
    assert all(a != b for a, b in zip(coords, coords[1:]))
    radii = [math.hypot(x, y) for x, y in coords]
    assert max(radii) == pytest.approx(radius)
    terminal_index = next(i for i, r in enumerate(radii) if abs(r - radius) < 1e-9)
    assert coords[-1] == coords[terminal_index]
    sweep = _pocket_spiral_sweep(path, record)
    area = _feature_area(record)
    assert area.difference(sweep).area <= 1e-5
    # center, transition to the finishing pass and outer boundary are all within the cutter radius of the path
    cutter_radius = record['mill_dia'] / 2.0
    for x, y in [(0.0, 0.0), coords[terminal_index], *area.exterior.coords[:-1]]:
        assert path.distance(Point(x, y)) <= cutter_radius + 1e-6


@pytest.mark.parametrize('feature_dia, mill_dia, overlap, steps', [
    (10.0, 2.0, 0.5, 64),
    (10.0, 2.0, 0.2, 32),
    (10.0, 2.0, 0.0, 32),
    (6.0, 1.0, 0.0, 64),
    (1.6, 1.0, 0.5, 32),
])
def test_excellon_pocket_spiral_cutter_sweep_clears_the_pocket(feature_dia, mill_dia, overlap, steps):
    record, paths = _pocket_spiral_path(_pocket_spiral_tool(feature_dia, mill_dia), overlap=overlap, steps=steps)
    path, = paths
    radius = record['compensated_radius']
    advance = mill_dia * (1.0 - overlap)
    sweep = _pocket_spiral_sweep(path, record)
    area = _feature_area(record)
    missing = area.difference(sweep)
    assert missing.area <= 1e-5
    cutter_radius = mill_dia / 2.0
    assert path.distance(Point(0.0, 0.0)) <= cutter_radius + 1e-6
    # between successive turns
    k = 0
    while advance * (k + 0.5) < radius:
        r = advance * (k + 0.5)
        for angle in (0.37, 1.91, 3.73, 5.29):
            point = Point(r * math.cos(angle), r * math.sin(angle))
            if area.buffer(1e-9).contains(point):
                assert path.distance(point) <= cutter_radius + 1e-6
        k += 1
    # the transition to the finishing pass and the outer boundary
    coords = list(path.coords)
    terminal = next((x, y) for x, y in coords if math.hypot(x, y) >= radius - 1e-9)
    assert path.distance(Point(*terminal)) <= cutter_radius + 1e-6
    for x, y in area.exterior.coords[:-1]:
        assert path.distance(Point(x, y)) <= cutter_radius + 1e-6


@pytest.mark.parametrize('multidepth, depths', [
    (False, ['-1.0000']),
    (True, ['-0.4000', '-0.8000', '-1.0000']),
])
def test_excellon_pocket_spiral_order_survives_cnc_job_preparation(multidepth, depths):
    app, __, jobs, result = excellon_paint(
        sizes=(2.0,), settings=dict(tools_mill_milling_method='pocket',
                                    tools_mill_milling_overlap=10.0,
                                    tools_mill_multidepth=multidepth,
                                    tools_mill_depthperpass=0.4, tools_mill_cutz=-1.0))
    assert result is None and len(jobs) == 1
    job = jobs[0]
    ring_radius = (2.0 - 0.5) / 2.0
    paths = job.tools[1]['solid_geometry']
    assert len(paths) == 2
    for path, (cx, cy) in zip(paths, HOLES_1):
        assert isinstance(path, LineString) and not path.is_closed
        coords = list(path.coords)
        assert coords[0] == pytest.approx((cx, cy), abs=1e-6)
        radii = [math.hypot(x - cx, y - cy) for x, y in coords]
        assert all(b >= a - 1e-9 for a, b in zip(radii, radii[1:]))
        assert max(radii) == pytest.approx(ring_radius, abs=1e-4)
    gcode = job.tools[1]['gcode']
    assert re.findall(r'^G0?1 Z(-\d+\.\d+)$', gcode, re.MULTILINE) == depths * 2
    cuts = xy_cuts(gcode)
    for cx, cy in HOLES_1:
        hole = [(x, y) for x, y in cuts if (x < 5.0) == (cx < 5.0)]
        assert hole and len(hole) % len(depths) == 0
        per_depth = len(hole) // len(depths)
        chunks = [hole[index:index + per_depth] for index in range(0, len(hole), per_depth)]
        assert all(chunk == chunks[0] for chunk in chunks)
        radii = [math.hypot(x - cx, y - cy) for x, y in chunks[0]]
        # both holes start in their center and cut outward; the optimizer did not reverse the second spiral
        assert radii[0] < 0.2
        assert radii[-1] == pytest.approx(ring_radius, abs=1e-3)
        assert all(b >= a - 1e-3 for a, b in zip(radii, radii[1:]))


@pytest.mark.parametrize('angle', [0.0, 33.0])
def test_excellon_pocket_slot_acceptance_case_clears_the_capsule(angle):
    from camlib import circle_quad_segs

    dx, dy = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    start = (1.5, -0.5)
    end = (start[0] + 10.0 * dx, start[1] + 10.0 * dy)
    record, paths = _pocket_slot_path(_pocket_slot_tool(6.0, 2.0, slots=((start, end),)), overlap=0.5, steps=64)
    assert record['compensated_radius'] == pytest.approx(2.0)
    path, = paths
    assert isinstance(path, LineString) and not path.is_closed
    coords = list(path.coords)
    assert all(a != b for a, b in zip(coords, coords[1:]))
    centerline = LineString([start, end])
    assert coords[0] == pytest.approx(start, abs=1e-9)
    # establishes the centerline first and expands monotonically outward to the compensated radius
    reach = [centerline.distance(Point(x, y)) for x, y in coords]
    assert reach[0] == 0.0
    assert all(b >= a - 1e-9 for a, b in zip(reach, reach[1:]))
    assert max(reach) == pytest.approx(2.0, abs=1e-9)
    # cutter sweep covers the whole capsule: both straight sides, both ends and the transitions
    cutter_radius = record['mill_dia'] / 2.0
    sweep = path.buffer(cutter_radius, quad_segs=64)
    assert _feature_area(record).difference(sweep).area <= 1e-5
    half_width = record['feature_dia'] / 2.0
    axis, normal = (dx, dy), (-dy, dx)
    probes = []
    for t in (0.0, 0.25, 0.5, 0.75, 1.0):
        cx, cy = start[0] + 10.0 * t * dx, start[1] + 10.0 * t * dy
        probes.append(Point(cx, cy))
        for side in (-1.0, 1.0):
            for inset in (0.0, 1.0, 2.0, 2.9):
                distance = side * (half_width - inset)
                probes.append(Point(cx + distance * normal[0], cy + distance * normal[1]))
    for center, outward in ((start, -1.0), (end, 1.0)):
        for k in range(16):
            phi = 2.0 * math.pi * k / 16
            ux, uy = math.cos(phi) * axis[0] + math.sin(phi) * normal[0], \
                math.cos(phi) * axis[1] + math.sin(phi) * normal[1]
            if ux * axis[0] + uy * axis[1] == pytest.approx(0.0) or \
                    (ux * axis[0] + uy * axis[1]) * outward < 0:
                continue
            for radius in (half_width, half_width - 1.5, 0.5):
                probes.append(Point(center[0] + radius * ux, center[1] + radius * uy))
    for probe in probes:
        assert path.distance(probe) <= cutter_radius + 1e-6
    # the last traversal is one complete compensated capsule perimeter at R, not a circle at the midpoint
    terminal_index = next(i for i, r in enumerate(reach) if abs(r - 2.0) < 1e-9)
    finishing = LineString(coords[terminal_index:])
    assert coords[-1] == coords[terminal_index]
    assert all(r == pytest.approx(2.0, abs=1e-9) for r in reach[terminal_index:])
    n = 4 * circle_quad_segs(64)
    assert finishing.length == pytest.approx(2 * 10.0 + 2 * n * 2.0 * math.sin(math.pi / n), abs=1e-6)
    beyond_start = Point(start[0] - 2.0 * dx, start[1] - 2.0 * dy)
    beyond_end = Point(end[0] + 2.0 * dx, end[1] + 2.0 * dy)
    assert path.distance(beyond_start) <= 1e-6 and path.distance(beyond_end) <= 1e-6


def test_excellon_pocket_narrow_slot_covers_the_centerline_before_expanding():
    tool = _pocket_slot_tool(2.2, 2.0, slots=(((0.0, 0.0), (10.0, 0.0)),))
    record, paths = _pocket_slot_path(tool, overlap=0.5, steps=64)
    # R = (2.2 - 2.0) / 2 = 0.1 is much smaller than the stepover S = 1.0
    assert record['compensated_radius'] == pytest.approx(0.1)
    path, = paths
    coords = list(path.coords)
    centerline = LineString([(0.0, 0.0), (10.0, 0.0)])
    reach = [centerline.distance(Point(x, y)) for x, y in coords]
    terminal_index = next(i for i, r in enumerate(reach) if abs(r - 0.1) < 1e-9)
    pre_finishing = LineString(coords[:terminal_index + 1])
    cutter_radius = record['mill_dia'] / 2.0
    # the path alone, before the finishing traversal starts, has already covered the whole centerline
    remaining = centerline.difference(pre_finishing.buffer(cutter_radius, quad_segs=64))
    assert remaining.is_empty or remaining.length <= 1e-9
    for t in (0.0, 0.1, 0.25, 0.5, 0.75, 0.9, 1.0):
        assert pre_finishing.distance(centerline.interpolate(t, normalized=True)) <= cutter_radius + 1e-6
    # and the complete path still covers the whole compensated capsule
    sweep = path.buffer(cutter_radius, quad_segs=64)
    assert _feature_area(record).difference(sweep).area <= 1e-5
    assert max(reach) == pytest.approx(0.1, abs=1e-9)


def test_excellon_pocket_zero_length_slot_reuses_the_circular_spiral():
    point = (2.0, -1.0)
    slot_record, slot_paths = _pocket_slot_path(
        _pocket_slot_tool(6.0, 2.0, slots=((point, point),)), overlap=0.5, steps=64)
    drill_record, drill_paths = _pocket_spiral_path(
        _pocket_spiral_tool(6.0, 2.0, drills=(point,)), overlap=0.5, steps=64)
    assert slot_record['kind'] == 'slot' and drill_record['kind'] == 'drill'
    assert [p.wkb for p in slot_paths] == [p.wkb for p in drill_paths]
    path, = slot_paths
    assert list(path.coords)[0] == pytest.approx(point, abs=0.0)
    assert _feature_area(slot_record).difference(path.buffer(1.0, quad_segs=64)).area <= 1e-5


@pytest.mark.parametrize('multidepth, depths', [
    (False, ['-1.0000']),
    (True, ['-0.4000', '-0.8000', '-1.0000']),
])
def test_excellon_pocket_slot_order_survives_cnc_job_preparation(multidepth, depths):
    app, __, jobs, result = excellon_paint(
        sizes=(2.0,), slots={1: [((0.0, 0.0), (1.0, 0.0))]},
        settings=dict(tools_mill_milling_method='pocket', tools_mill_milling_type='slots',
                      tools_mill_milling_overlap=10.0,
                      tools_mill_multidepth=multidepth,
                      tools_mill_depthperpass=0.4, tools_mill_cutz=-1.0))
    assert result is None and len(jobs) == 1
    job = jobs[0]
    path, = job.tools[1]['solid_geometry']
    assert isinstance(path, LineString) and not path.is_closed
    centerline = LineString([(0.0, 0.0), (1.0, 0.0)])
    radius = (2.0 - 0.5) / 2.0
    coords = list(path.coords)
    assert coords[0] == pytest.approx((0.0, 0.0), abs=1e-6)
    reach = [centerline.distance(Point(x, y)) for x, y in coords]
    assert all(b >= a - 1e-6 for a, b in zip(reach, reach[1:]))
    assert max(reach) == pytest.approx(radius, abs=1e-4)
    gcode = job.tools[1]['gcode']
    assert re.findall(r'^G0?1 Z(-\d+\.\d+)$', gcode, re.MULTILINE) == depths
    cuts = xy_cuts(gcode)
    assert cuts and len(cuts) % len(depths) == 0
    per_depth = len(cuts) // len(depths)
    chunks = [cuts[index:index + per_depth] for index in range(0, len(cuts), per_depth)]
    # the slot pocket is cut from the centerline outward at every depth, never reversed between passes
    assert all(chunk == chunks[0] for chunk in chunks)
    for chunk in chunks:
        radii = [centerline.distance(Point(x, y)) for x, y in chunk]
        assert radii[0] < 0.2
        assert all(b >= a - 1e-3 for a, b in zip(radii, radii[1:]))
        assert radii[-1] == pytest.approx(radius, abs=1e-3)
    if multidepth:
        lines = gcode.splitlines()
        plunge_rows = [index for index, line in enumerate(lines) if re.match(r'^G0?1 Z-\d+\.\d+$', line)]
        assert len(plunge_rows) == len(depths)
        for start, stop in zip(plunge_rows, plunge_rows[1:]):
            # keep-direction: retract at the end of the pass, then rapid back to the centerline start at travel Z
            between = lines[start + 1:stop]
            rapid_rows = [index for index, line in enumerate(between) if line.startswith('G00')]
            assert len(rapid_rows) >= 2, between
            assert between[rapid_rows[-2]:rapid_rows[-1] + 1] == [
                'G00 Z2.0000', 'G00 X0.0000 Y0.0000']


# ==============================================================================================================
# test_milling_old_tool_data: The CNC job of the Milling plugin (and of the Tcl 'cncjob' command) reads the 'tools_mill_*' options from the tool
# ==============================================================================================================

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

_qapp = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

MILL_OPTIONS = {k: v for k, v in AppDefaults.factory_defaults.items() if k.startswith('tools_mill_')}

# the options added in 2023-12: the tool data of a project saved before does not have them
ADDED_2023_12 = ('tools_mill_laser_on', 'tools_mill_z_p_depth')

# application options that differ from the settings saved in the FlatCAM 8.994 tools below
OTHER_OPTIONS = dict(tools_mill_cutz=-0.5, tools_mill_multidepth=False, tools_mill_depthperpass=0.3,
                     tools_mill_travelz=5.0, tools_mill_feedrate=300.0, tools_mill_feedrate_z=30.0,
                     tools_mill_ppname_g='GRBL_laser', tools_mill_spindlespeed=500, tools_mill_endz=25.0,
                     tools_mill_tooldia=2.4, tools_mill_offset_type=2, tools_mill_job_type=3, tools_mill_tool_shape=5,
                     tools_mill_laser_on='M4', tools_mill_min_power=7.0, tools_mill_toolchange=False)

class MillingHarness_milling_old_tool_data(SimpleNamespace):
    """Run the real controller methods without constructing its application GUI."""
    def __getattr__(self, name):
        method = getattr(ToolMilling, name)
        return method.__get__(self, type(self)) if hasattr(method, '__get__') else method

def evo_2023_tool_data():
    data = {k: deepcopy(v) for k, v in MILL_OPTIONS.items() if k not in ADDED_2023_12}
    data.update(tools_mill_tooldia=0.1, tools_mill_offset_type=0, tools_mill_job_type=0, tools_mill_cutz=-0.05,
                tools_mill_travelz=2.0, tools_mill_multidepth=False, tools_mill_toolchange=False,
                tools_mill_spindlespeed=800, tools_mill_optimization_type='R', tools_mill_ppname_g='GRBL_laser')
    # the probe depth had this name before 2023-12
    data['tools_mill_z_pdepth'] = -0.03
    return data

def flatcam_8_994_cutout_tool(**data_changes):
    """A tool of an Edge_Cuts cutout Geometry in a real FlatCAM 8.994 project: no 'tools_mill_*' key."""
    data = {'area_exclusion': False, 'area_overz': 1.0, 'area_shape': 'polygon', 'area_strategy': 'over',
            'cutz': -2.4, 'depthperpass': 1.2, 'dwell': False, 'dwelltime': 1.0, 'endxy': None, 'endz': 15.0,
            'extracut': False, 'extracut_length': 0.1, 'feedrate': 120.0, 'feedrate_rapid': 500.0, 'feedrate_z': 60.0,
            'multidepth': True, 'name': 'board-Edge_Cuts.gbr_cutout', 'optimization_type': 'R', 'plot': True,
            'ppname_g': 'default', 'spindledir': 'CW', 'spindlespeed': 0, 'startz': None, 'toolchange': False,
            'toolchangexy': [0.0, 0.0], 'toolchangez': 15.0, 'tools_cutout_tooldia': 2.4, 'tools_cutout_z': -1.8,
            'travelz': 2.0, 'vtipangle': 30.0, 'vtipdia': 0.1}
    data.update(data_changes)
    return {'offset': 'Path', 'offset_value': 0.0, 'tool_type': 'C1', 'tooldia': '1.75', 'type': 'Rough', 'data': data}

def milling_harness(tool, **options):
    app = make_app(**options)
    # a plain dict, as in the app: a preprocessor name that it does not have raises a KeyError
    app.preprocessors = {'default': default(), 'GRBL_laser': GRBL_laser(), 'GRBL_11': GRBL_11(),
                         'Line_xyz': Line_xyz(), 'GRBL_laser_z': GRBL_laser_z()}
    app.dec_format = lambda value, decimals: round(value, decimals)
    app.exc_areas = SimpleNamespace(travel_coordinates=lambda **kw: [(None, kw['end_point'])])

    geometry = [LineString([(0, 0), (10, 0)]), LineString([(0, 5), (10, 5)])]
    tools = {1: dict(tool, solid_geometry=geometry)}
    obj_options = dict(MILL_OPTIONS, name='old_geo', xmin=0, ymin=0, xmax=10, ymax=5)
    source = SimpleNamespace(kind='geometry', tools=tools, solid_geometry=geometry,
                             obj_options=obj_options)
    jobs = []

    def new_object(kind, name, initializer, **kwargs):
        job = CNCjob(app, pp_geometry_name='GRBL_laser')
        job.kind, job.obj_options, job.tools, job.gc_start = kind, {'name': name}, {}, ''
        if initializer(job, app) == 'fail':
            return 'fail'
        jobs.append(job)
        return job

    milling = MillingHarness_milling_old_tool_data(app=app, target_obj=source, sel_tools=tools, units='MM', decimals=4, circle_steps=16,
                             new_object=new_object, _atc_display_on=False)
    return milling, jobs

def make_cnc_job(tool, **options):
    """
    The CNC job from the saved tool data alone: from_tcl=True, without the form of the Milling plugin. No user action
    makes it like this: the Tcl 'cncjob' command first writes its arguments (or the application options) into the main
    keys of each tool (cut Z, feed rates, spindle speed, preprocessor...), and the plugin takes the general fields of a
    multi-geometry job from its form (make_plugin_cnc_job()).
    """
    milling, jobs = milling_harness(tool, **options)
    result = milling.generate_cnc_job_handler(toolchange=False, plot=False, use_thread=False, from_tcl=True)
    assert result is None and len(jobs) == 1
    return jobs[0].source_file, milling

class FormField:
    """A field of the Milling plugin form."""
    def __init__(self, value):
        self.value = value

    def get_value(self):
        return deepcopy(self.value)

    def set_value(self, value):
        self.value = deepcopy(value)

# the general fields of the Milling plugin form that its CNC job reads: widget -> the option it shows
PLUGIN_FORM = {'offset_entry': 'tools_mill_offset_value', 'toolchange_cb': 'tools_mill_toolchange',
               'toolchangez_entry': 'tools_mill_toolchangez', 'toolchangexy_entry': 'tools_mill_toolchangexy',
               'endz_entry': 'tools_mill_endz', 'endxy_entry': 'tools_mill_endxy',
               'pdepth_entry': 'tools_mill_z_p_depth', 'feedrate_probe_entry': 'tools_mill_feedrate_probe',
               'exclusion_cb': 'tools_mill_area_exclusion', 'area_shape_radio': 'tools_mill_area_shape',
               'strategy_radio': 'tools_mill_area_strategy', 'over_z_entry': 'tools_mill_area_overz',
               'pp_geo_name_cb': 'tools_mill_ppname_g'}

def load_plugin_target(milling):
    """Load the target through the controller and its real Geometry tools table."""
    from appGUI.GUIElements import FCTable

    milling.app.app_units = 'MM'
    milling.app.ui = SimpleNamespace(notebook=SimpleNamespace(tabText=lambda _index: 'Milling'))
    milling.app.collection = SimpleNamespace(get_by_name=lambda _name: milling.target_obj,
                                             set_all_inactive=lambda: None, set_active=lambda _name: None)
    milling.ui = SimpleNamespace(**{widget: FormField(milling.app.options[key])
                                   for widget, key in PLUGIN_FORM.items()})
    milling.ui.object_combo = QtWidgets.QComboBox()
    milling.ui.object_combo.addItem('old_geo')
    milling.ui.target_radio = FormField('geo')
    milling.ui.tools_table_mill_geo = FCTable()
    milling.ui.tools_table_mill_geo.setColumnCount(5)
    milling.ui.tools_table_mill_exc = FCTable()
    milling.ui.tools_table_mill_exc.setColumnCount(5)
    milling.ui.param_frame = QtWidgets.QFrame()
    milling.ui.plot_cb = QtWidgets.QCheckBox()
    milling.ui.generate_cnc_button = QtWidgets.QPushButton()
    milling.ui.tool_data_label = QtWidgets.QLabel()
    milling.form_fields = {key: FormField(milling.app.options[key]) for key in (
        'tools_mill_cutz', 'tools_mill_multidepth', 'tools_mill_depthperpass',
        'tools_mill_travelz', 'tools_mill_feedrate', 'tools_mill_feedrate_z', 'tools_mill_spindlespeed')}
    milling.general_form_fields = {key: getattr(milling.ui, widget) for widget, key in PLUGIN_FORM.items()}
    milling.form_fields.update(milling.general_form_fields)
    milling.ui_disconnect = milling.ui_connect = milling.plot_cb_handler = lambda: None
    milling.build_ui = milling.build_ui_mill
    milling.on_object_changed()

@pytest.mark.parametrize('saved_mode, old_keys', [(False, False), (True, True), (None, True), (None, 'hpgl')])
@pytest.mark.parametrize('toolchange', [False, True])
def test_saved_geometry_output_provenance(qapp, saved_mode, old_keys, toolchange):
    import json
    from camlib import dict2obj, to_dict
    from appObjects.GeometryObject import GeometryObject as RealGeometryObject

    milling, jobs = milling_harness(flatcam_8_994_cutout_tool(multidepth=False))
    app = milling.app
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        obj = RealGeometryObject('old_geo', app)
    saved = obj.to_dict()
    saved['tools'] = deepcopy(milling.target_obj.tools)
    saved['tools'][2] = deepcopy(saved['tools'][1])
    if old_keys == 'hpgl':
        from appParsers.ParseHPGL2 import HPGL2
        app.options.update({'geometry_' + key: value for key, value in saved['tools'][1]['data'].items()
                            if not key.startswith('tools_')})
        parser = HPGL2(app)
        parser.parse_lines(['IN;SP1;PA0,0;PD400,0;PU0,200;PD400,200;PU;'
                            'SP2;PA0,0;PD400,0;PU0,200;PD400,200;PU;'])
        saved['tools'] = parser.tools
    if not old_keys:
        for tool in saved['tools'].values():
            milling._complete_milling_tool_data({1: tool}, tool_pp_used=True)
            tool['data'] = {k: v for k, v in tool['data'].items() if k.startswith('tools_')}
    if saved_mode is not None:
        saved['multigeo'] = saved_mode
    saved['obj_options'].update(name='old_geo', xmin=0, ymin=0, xmax=10, ymax=5)
    obj.from_dict(saved)
    original_data = deepcopy([tool['data'] for tool in obj.tools.values()])

    def generate(source):
        milling.target_obj, milling.sel_tools = source, source.tools
        load_plugin_target(milling)
        milling.generate_cnc_job_handler(toolchange=toolchange, plot=False, use_thread=False)
        return jobs[-1].source_file

    # Reload and copy must keep the output contract, not infer it from tool setting names.
    outputs = []
    for operation in ('original', 'reload', 'copy'):
        with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
            source = RealGeometryObject('old_geo', app)
        if operation == 'copy':
            source.copy_from(obj)
            source.obj_options.update(obj.obj_options)
        elif operation == 'reload':
            source.from_dict(json.loads(json.dumps(obj.to_dict(), default=to_dict), object_hook=dict2obj))
            source.tools = {int(key): tool for key, tool in source.tools.items()}
        else:
            source.from_dict(dict(saved, tools=deepcopy(saved['tools']), obj_options=dict(saved['obj_options'])))
        outputs.append(generate(source))
    assert outputs[0] == outputs[1] == outputs[2]
    text = outputs[0]
    # an old single-geo object makes the same program as any other Geometry: the spindle stops between the
    # tools only for a tool change
    assert len(re.findall(r'^M0?5$', text, re.MULTILINE)) == (3 if toolchange else 1)
    assert [tool['data'] for tool in obj.tools.values()] == original_data


def test_old_single_geometry_project_keeps_tools_and_saved_milling_output():
    from pathlib import Path
    from appCommon.ProjectFile import load_project_file
    from camlib import dict2obj
    from appObjects.GeometryObject import GeometryObject

    golden = Path(__file__).parent / 'data' / 'single_tool_model'
    milling, jobs = milling_harness(flatcam_8_994_cutout_tool(), **OTHER_OPTIONS)
    milling.app.version = milling.app.version_date = 'test'
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        obj = GeometryObject('old_geo', milling.app)
    # one object cut from a project that the previous application saved: a single-geo Geometry whose 2 tools (added
    # with the Milling plugin) each hold the 2 shapes of the file, and each has its own Cut Z
    saved = load_project_file(str(golden / 'old_single_geo.json'), object_hook=dict2obj)['objs'][0]
    assert saved['multigeo'] is False and 'solid_geometry' in saved
    obj.from_dict(saved)
    obj.tools = {int(key): value for key, value in obj.tools.items()}
    assert sorted(obj.tools) == [1, 2]
    assert [obj.tools[uid]['tooldia'] for uid in (1, 2)] == [2.4, 0.5]
    assert [obj.tools[uid]['data']['tools_mill_cutz'] for uid in (1, 2)] == [-1.0, -1.6]
    assert all(len(tool['solid_geometry']) == 2 for tool in obj.tools.values())
    milling.target_obj, milling.sel_tools = obj, obj.tools
    load_plugin_target(milling)
    milling.generate_cnc_job_handler(toolchange=False, plot=False, use_thread=False)
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        job = CNCJobObject('job', milling.app)
    job.tools, job.gc_start, job.source_file = jobs[0].tools, jobs[0].gc_start, jobs[0].source_file
    job.obj_options['type'] = 'Geometry'
    job.gc_header = job.gcode_header()
    text = exported(job)
    expected = (golden / 'old_single_geo.nc').read_text()
    stable = lambda value: re.sub(r'^\(Created on.*$', '(Created on)', value, flags=re.MULTILINE)
    assert stable(text) == stable(expected)

def test_selecting_legacy_geometry_reloads_general_fields_and_allows_form_override():
    milling, jobs = milling_harness(flatcam_8_994_cutout_tool(endz=40.0), **OTHER_OPTIONS)
    milling.target_obj.tools[2] = dict(flatcam_8_994_cutout_tool(endz=99.0),
                                      solid_geometry=list(milling.target_obj.solid_geometry))
    load_plugin_target(milling)
    assert milling.ui.endz_entry.get_value() == 40.0
    milling.target_obj.tools[1] = dict(flatcam_8_994_cutout_tool(),
                                      solid_geometry=list(milling.target_obj.solid_geometry))
    milling.on_object_changed()
    assert milling.ui.endz_entry.get_value() == 15.0
    milling.generate_cnc_job_handler(toolchange=False, plot=False, use_thread=False)
    assert 'G00 Z15.00' in jobs[-1].source_file
    milling.ui.endz_entry.set_value(30.0)
    milling.generate_cnc_job_handler(toolchange=False, plot=False, use_thread=False)
    assert 'G00 Z30.00' in jobs[-1].source_file

def test_milling_cuts_the_tool_shapes_not_an_object_level_copy():
    milling, jobs = milling_harness(flatcam_8_994_cutout_tool())
    milling.target_obj.solid_geometry = [LineString([(90, 90), (100, 90)])]
    milling.generate_cnc_job_handler(toolchange=False, plot=False, use_thread=False, from_tcl=True)
    assert jobs
    assert max(x for x, y in xy_cuts(jobs[0].source_file)) == 10.0

@pytest.mark.parametrize('all_tools', [None, True])
def test_deleting_the_last_milling_tool_keeps_its_shapes(all_tools):
    shapes = [LineString([(0, 0), (10, 0)])]
    tools = {1: {'solid_geometry': shapes, 'data': {}, 'tooldia': 1.0}}
    milling = MillingHarness(app=SimpleNamespace(inform=Mock()), target_obj=SimpleNamespace(tools=tools),
                             ui=SimpleNamespace(tools_table_mill_geo=Mock()),
                             ui_disconnect=Mock(), ui_connect=Mock(), _selected_tool_uids=lambda table: [1])
    milling._on_tool_delete(all_tools=all_tools)
    assert list(tools) == [1]
    assert tools[1]['solid_geometry'] == shapes

@pytest.mark.parametrize('edit_depth', [False, True])
def test_legacy_form_displays_the_generated_parameters(edit_depth):
    tool = flatcam_8_994_cutout_tool()
    milling, jobs = milling_harness(tool, **OTHER_OPTIONS)

    load_plugin_target(milling)

    expected = {'tools_mill_cutz': -2.4, 'tools_mill_multidepth': True, 'tools_mill_depthperpass': 1.2,
                'tools_mill_travelz': 2.0, 'tools_mill_feedrate': 120.0, 'tools_mill_feedrate_z': 60.0}
    assert {key: milling.form_fields[key].get_value() for key in expected} == expected
    assert milling.ui.pp_geo_name_cb.get_value() == 'default'
    assert milling.ui.endz_entry.get_value() == 15.0

    if edit_depth:
        field = milling.form_fields['tools_mill_cutz']
        field.set_value(-0.8)
        field.objectName = lambda: 'cutz'
        milling.sender = lambda: field
        milling.name2option = {'cutz': 'tools_mill_cutz'}
        milling.form_to_storage()

    milling.generate_cnc_job_handler(tools_dict=deepcopy(milling.target_obj.tools),
                                     toolchange=False, plot=False, use_thread=False)

    gcode = jobs[0].source_file
    assert ('G01 Z-0.8000' if edit_depth else 'G01 Z-2.4000') in gcode
    assert 'G01 F120.00' in gcode and 'G01 F60.00' in gcode
    assert 'G00 Z2.0000' in gcode and 'G00 Z15.00' in gcode
    assert jobs[0].pp_geometry_name == milling.ui.pp_geo_name_cb.get_value()
    assert 'Z-0.5000' not in gcode

@pytest.mark.parametrize('saved, app_value, expected', [
    ('Seed', 2, 1),
    # not recognized, so the application value: an index that does not exist
    (7, 1, 1)])
def test_saved_polish_method(saved, app_value, expected):
    # the development builds of 21-28.10.2020 saved the text of the polish method combo box; the FlatCAM 8.994 release
    # and FlatCAM Evo save the index
    tool = flatcam_8_994_cutout_tool(polish_method=saved)

    gcode, _milling = make_cnc_job(tool, **dict(OTHER_OPTIONS, tools_mill_polish_method=app_value))

    assert tool['data']['tools_mill_polish_method'] == expected
    assert type(tool['data']['tools_mill_polish_method']) is int
    # the other saved settings are kept
    assert 'G01 Z-2.4000' in gcode and 'G01 F120.00' in gcode


# ==============================================================================================================
# test_milling_target_settings: Issue #41: the Milling plugin took the general job settings of a multi-geometry job (preprocessor, End Z, toolchange,
# ==============================================================================================================

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

PER_TOOL = ('tools_mill_cutz', 'tools_mill_multidepth', 'tools_mill_depthperpass', 'tools_mill_travelz',
            'tools_mill_feedrate', 'tools_mill_feedrate_z', 'tools_mill_spindlespeed')

LASER = dict(tools_mill_ppname_g='GRBL_laser', tools_mill_endz=20.0, tools_mill_toolchangez=30.0,
             tools_mill_cutz=0.0, tools_mill_feedrate=1000.0)

MILL = dict(tools_mill_ppname_g='default', tools_mill_endz=15.0, tools_mill_toolchangez=12.0,
            tools_mill_cutz=-1.8, tools_mill_feedrate=120.0)

class QtMilling(QtCore.QObject):
    """The real ToolMilling methods on a QObject: the form's signals reach form_to_storage() with their sender()."""
    def __getattr__(self, name):
        method = getattr(ToolMilling, name)
        return method.__get__(self, type(self)) if hasattr(method, '__get__') else method

@pytest.fixture(autouse=True)
def slot_errors(monkeypatch):
    """PyQt6 aborts the process on an exception in a slot: report it as a test failure instead."""
    import sys
    errors = []
    monkeypatch.setattr(sys, 'excepthook', lambda kind, value, tb: errors.append(value))
    yield
    assert not errors, errors

def saved_tool(**changes):
    geometry = [LineString([(0, 0), (10, 0)]), LineString([(0, 5), (10, 5)])]
    data = dict(deepcopy(MILL_OPTIONS), tools_mill_tooldia=1.0, tools_mill_offset_type=0, tools_mill_job_type=0,
                tools_mill_multidepth=False, tools_mill_optimization_type='R', tools_mill_toolchange=False,
                tools_mill_area_exclusion=False)
    data.update(changes)
    return {'tooldia': 1.0, 'solid_geometry': geometry, 'data': data}

def make_object(name, tool=None, **changes):
    tool = tool or saved_tool(**changes)
    tool.setdefault('solid_geometry', [LineString([(0, 0), (10, 0)])])
    return SimpleNamespace(kind='geometry', tools={1: tool}, solid_geometry=tool.get('solid_geometry', []),
                           obj_options=dict(tool['data'], name=name, xmin=0, ymin=0, xmax=10, ymax=5))

def plugin(objects, **options):
    """
    The Milling plugin with its real form and signals, and several Geometry targets. Selecting a target in the Target
    combo box runs on_object_changed(), as the project tree selection does.
    """
    from unittest.mock import MagicMock
    from PyQt6 import QtGui
    from appPlugins.ToolMilling import MillingUI

    harness, jobs = milling_harness(saved_tool(), **options)
    milling = QtMilling()
    vars(milling).update(vars(harness))
    app = milling.app
    app.app_units = options.get('units', 'MM')
    app.resource_location = os.path.abspath('assets/resources')
    app.proj_selection_changed = MagicMock()
    app.exc_areas = MagicMock(exclusion_areas_storage=[], travel_coordinates=lambda **kw: [(None, kw['end_point'])])
    app.ui = SimpleNamespace(notebook=SimpleNamespace(tabText=lambda _index: 'Milling'))
    app.collection = QtGui.QStandardItemModel()
    app.collection.get_by_name = lambda name: objects[name]
    app.collection.set_all_inactive = lambda: None
    app.collection.set_active = lambda _name: None
    milling.ui = MillingUI(layout=QtWidgets.QVBoxLayout(), app=app, name='Milling')
    ui = milling.ui
    ui.object_combo = QtWidgets.QComboBox()      # the app's combo shows the project tree; this one the test targets
    ui.object_combo.addItems(list(objects))
    ui.target_radio.set_value('geo')
    ui.pp_geo_name_cb.clear()
    ui.pp_geo_name_cb.addItems(list(app.preprocessors))
    ui.pp_geo_name_cb.set_value(app.options['tools_mill_ppname_g'])
    milling.form_fields = {
        "tools_mill_offset_type": ui.offset_type_combo, "tools_mill_offset_value": ui.offset_entry,
        "tools_mill_tool_shape": ui.tool_shape_combo, "tools_mill_job_type": ui.job_type_combo,
        "tools_mill_cutz": ui.cutz_entry, "tools_mill_multidepth": ui.mpass_cb,
        "tools_mill_depth_strategy": ui.depth_strategy_combo,
        "tools_mill_depthperpass": ui.maxdepth_entry, "tools_mill_advance": ui.geo_advance_entry,
        "tools_mill_ramp_angle": ui.ramp_angle_entry, "tools_mill_travelz": ui.travelz_entry,
        "tools_mill_feedrate": ui.xyfeedrate_entry, "tools_mill_feedrate_z": ui.feedrate_z_entry,
        "tools_mill_feedrate_rapid": ui.feedrate_rapid_entry, "tools_mill_spindlespeed": ui.spindlespeed_entry,
        "tools_mill_milling_overlap": ui.overlap_entry, "tools_mill_milling_method": ui.cut_method_combo,
        "tools_mill_milling_advance": ui.advance_entry,
        "atc_tool_number": ui.atc_tool_entry,
    }
    milling.general_form_fields = {
        "tools_mill_toolchange": ui.toolchange_cb, "tools_mill_toolchangez": ui.toolchangez_entry,
        "tools_mill_toolchangexy": ui.toolchangexy_entry, "tools_mill_endz": ui.endz_entry,
        "tools_mill_endxy": ui.endxy_entry, "tools_mill_z_p_depth": ui.pdepth_entry,
        "tools_mill_feedrate_probe": ui.feedrate_probe_entry, "tools_mill_ppname_g": ui.pp_geo_name_cb,
        "tools_mill_area_exclusion": ui.exclusion_cb, "tools_mill_area_shape": ui.area_shape_radio,
        "tools_mill_area_strategy": ui.strategy_radio, "tools_mill_area_overz": ui.over_z_entry,
        "tools_mill_optimization_type": ui.opt_algorithm_combo, "tools_mill_search_time": ui.opt_time_entry,
    }
    milling.name2option = {widget.objectName(): key for key, widget in
                           {**milling.form_fields, **milling.general_form_fields}.items() if widget.objectName()}
    milling.plot_cb_handler = lambda: None
    milling.jobs = jobs
    milling.ui_connect()
    return milling

def select(milling, name):
    milling.ui.object_combo.setCurrentText(name)
    milling.on_object_changed()

def generate(milling):
    """Generate CNCJob for the selected target: all its tools, as on_generate_cnc_from_geo() selects them."""
    milling.sel_tools.clear()
    milling.sel_tools.update(deepcopy(milling.target_obj.tools))
    milling.generate_cnc_job_handler(toolchange=False, plot=False, use_thread=False)
    return milling.jobs[-1]

def form_values(milling, keys):
    fields = {**milling.form_fields, **milling.general_form_fields}
    return {key: fields[key].get_value() for key in keys}

def test_job_uses_the_settings_of_the_selected_target():
    objects = {'A': make_object('A', **LASER), 'B': make_object('B', **MILL)}
    milling = plugin(objects)
    select(milling, 'A')
    assert 'laser' in generate(milling).pp_geometry_name
    select(milling, 'B')
    job = generate(milling)
    assert job.pp_geometry_name == 'default'
    assert 'G01 Z-1.8000' in job.source_file

def test_form_edit_goes_to_the_target_only():
    objects = {'A': make_object('A', **LASER), 'B': make_object('B', **MILL)}
    milling = plugin(objects)
    select(milling, 'B')
    milling.general_form_fields['tools_mill_endz'].set_value(33.0)
    field = milling.general_form_fields['tools_mill_endz']
    field.objectName = lambda: 'endz'
    milling.sender = lambda: field
    milling.name2option = {'endz': 'tools_mill_endz'}
    milling.form_to_storage()
    assert objects['B'].tools[1]['data']['tools_mill_endz'] == 33.0
    assert objects['A'].tools[1]['data']['tools_mill_endz'] == 20.0
    select(milling, 'A')
    assert form_values(milling, ['tools_mill_endz']) == {'tools_mill_endz': 20.0}
    assert generate(milling).pp_geometry_name == 'GRBL_laser'

def tools_milling(n_tools=2, diameters=None, units='MM'):
    """The plugin with one Geometry target of n tools; the table shows them."""
    tools = {}
    for uid in range(1, n_tools + 1):
        tool = saved_tool(tools_mill_tooldia=float(uid))
        tool['tooldia'] = float(uid)
        tools[uid] = tool
    obj = make_object('A')
    obj.tools = tools
    obj.build_ui = lambda: None
    obj.ser_attrs = []
    milling = plugin({'A': obj}, units=units)
    milling.build_ui_sig = SimpleNamespace(emit=milling.build_ui)
    milling.default_data = dict(MILL_OPTIONS, tools_mill_tooldia=1.0)
    milling.app.plot_all = lambda *a, **k: None
    select(milling, 'A')
    return milling, obj

def select_rows(milling, rows):
    table = milling.ui.tools_table_mill_geo
    table.clearSelection()
    for row in rows:
        table.selectionModel().select(
            table.model().index(row, 0),
            QtCore.QItemSelectionModel.SelectionFlag.Select | QtCore.QItemSelectionModel.SelectionFlag.Rows)

def test_delete_removes_only_the_selected_rows():
    milling, obj = tools_milling(3)
    select_rows(milling, [0, 2])
    milling._on_tool_delete()
    assert sorted(obj.tools) == [2]

def v_index(milling):
    return milling.ui.tool_shape_combo.findText('V')

def click_row(milling, row):
    table = milling.ui.tools_table_mill_geo
    table.setCurrentCell(row, 0)
    milling.update_ui()

def test_clicking_a_row_keeps_the_cut_z_of_every_tool():
    milling, obj = tools_milling(2)
    obj.tools[1]['data'].update(tools_mill_tool_shape=v_index(milling), tools_mill_cutz=-0.2, tools_mill_vtipdia=0.1,
                                tools_mill_vtipangle=30.0)
    obj.tools[2]['data'].update(tools_mill_tool_shape=0, tools_mill_cutz=-1.0)
    click_row(milling, 0)
    click_row(milling, 1)
    assert obj.tools[2]['data']['tools_mill_cutz'] == -1.0
    assert obj.tools[1]['data']['tools_mill_cutz'] == -0.2
    assert milling.ui.cutz_entry.get_value() == -1.0
    assert milling.ui.tipdia_entry.isHidden()

def test_atc_number_belongs_to_one_tool_row():
    from unittest.mock import MagicMock
    milling, obj = tools_milling(2)
    milling.app.inform = MagicMock()     # the spinner's limit message uses the overloaded inform[str, bool] signal
    # a numbered candidate is a duplicate only of the same number, and only with ATC on
    candidate = {'tooldia': 1.0, 'data': saved_tool(atc_tool_number=6)['data'], 'solid_geometry': []}
    assert milling._accept_candidate(candidate) is False
    milling.app.options['cncjob_atc'] = True
    milling._update_atc_visibility()
    assert milling._accept_candidate(candidate) is True
    obj.tools[1]['data']['atc_tool_number'] = 6
    assert milling._accept_candidate(candidate) is False
    click_row(milling, 0)
    assert milling.ui.atc_tool_entry.get_value() == 6
    # a tool without a number shows 0, not the number of the row shown before; showing it changes no tool
    click_row(milling, 1)
    assert milling.ui.atc_tool_entry.get_value() == 0
    assert obj.tools[1]['data']['atc_tool_number'] == 6
    assert 'atc_tool_number' not in obj.tools[2]['data']
    # a new diameter is another cutter: its number goes to 0
    click_row(milling, 0)
    milling.ui_disconnect()
    item = milling.ui.tools_table_mill_geo.item(0, 1)
    item.setText('1.5')
    milling.on_tool_edit(item)
    assert obj.tools[1]['tooldia'] == 1.5
    assert obj.tools[1]['data']['atc_tool_number'] == 0

def test_atc_display_shows_the_tool_number_and_follows_toggle_and_target():
    from unittest.mock import MagicMock
    # sparse UIDs behind the rows: the field and the ATC number follow the tool behind the row; the heading shows
    # the displayed number unless a pocket is assigned
    sparse = make_object('S')
    sparse.tools = {5: saved_tool(atc_tool_number=5), 9: saved_tool(tools_mill_tooldia=2.0)}
    sparse.tools[9]['tooldia'] = 2.0
    milling = plugin({'S': sparse, 'G': make_object('G', atc_tool_number=9),
                      'E': make_object('E', atc_tool_number=5, atc_mill_tool_number=7)}, cncjob_atc=True)
    milling.app.inform = MagicMock()
    select(milling, 'S')
    click_row(milling, 0)
    assert milling.ui.atc_tool_entry.get_value() == 5
    assert 'Tool 5 [ATC]' in milling.ui.tool_data_label.text()
    # editing the number updates the tool and the heading at once
    milling.ui.atc_tool_entry.set_value(7)
    milling.ui.atc_tool_entry.returnPressed.emit()
    assert sparse.tools[5]['data']['atc_tool_number'] == 7
    assert 'Tool 7 [ATC]' in milling.ui.tool_data_label.text()
    click_row(milling, 1)
    assert milling.ui.atc_tool_entry.get_value() == 0
    assert 'Tool 2 [Auto]' in milling.ui.tool_data_label.text()
    assert milling.ui.tools_table_mill_geo.item(1, 0).toolTip() == '2 [Auto]'
    assert [milling.ui.tools_table_mill_geo.item(row, 0).text() for row in (0, 1)] == ['1', '2']
    # ATC off shows the displayed number, keeps the selection and writes no hidden field on clicks
    milling.app.options['cncjob_atc'] = False
    milling._update_atc_visibility()
    assert milling.ui.atc_tool_entry.isHidden()
    heading = milling.ui.tool_data_label.text()
    assert 'Tool 2' in heading and '[ATC]' not in heading and '[Auto]' not in heading
    assert milling.ui.tools_table_mill_geo.horizontalHeaderItem(0).text() == '#'
    click_row(milling, 0)
    assert milling.ui.atc_tool_entry.get_value() == 0
    assert 'Tool 1' in milling.ui.tool_data_label.text()
    # loading another target with ATC off shows its displayed number too
    select(milling, 'G')
    heading = milling.ui.tool_data_label.text()
    assert 'Tool 1' in heading and '[ATC]' not in heading and '[Auto]' not in heading
    select(milling, 'S')
    click_row(milling, 0)
    # enabling ATC live shows the number of the tool loaded while it was off
    milling.app.options['cncjob_atc'] = True
    milling._update_atc_visibility()
    assert not milling.ui.atc_tool_entry.isHidden()
    assert milling.ui.atc_tool_entry.get_value() == 7
    assert 'Tool 7 [ATC]' in milling.ui.tool_data_label.text()
    assert milling.ui.tools_table_mill_geo.horizontalHeaderItem(0).text() == '# [ATC]'
    # multiple and no selection keep their headings
    table = milling.ui.tools_table_mill_geo
    select_table_rows(table, [0, 1])
    milling.update_ui()
    assert 'Multiple Tools' in milling.ui.tool_data_label.text()
    table.clearSelection()
    milling.update_ui()
    assert 'No Tool Selected' in milling.ui.tool_data_label.text()
    # the first select of a target with ATC on already shows its number; an Excellon target shows its milling bit
    select(milling, 'G')
    assert milling.ui.atc_tool_entry.get_value() == 9
    assert 'Tool 9 [ATC]' in milling.ui.tool_data_label.text()
    switch_target(milling, 'exc', 'E')
    exc_table = milling.ui.tools_table_mill_exc
    assert exc_table.horizontalHeaderItem(0).text() == '# [ATC]'
    assert exc_table.item(0, 0).text() == '1' and exc_table.item(1, 0).text() == '' == exc_table.item(2, 0).text()
    select_table_rows(exc_table, [0])
    milling.update_ui()
    assert milling.ui.atc_tool_entry.get_value() == 7
    assert 'Tool 7 [ATC]' in milling.ui.tool_data_label.text()
    # live disable and enable also restore and paint the Excellon table and heading
    milling.app.options['cncjob_atc'] = False
    milling._update_atc_visibility()
    assert milling.ui.atc_tool_entry.isHidden()
    heading = milling.ui.tool_data_label.text()
    assert 'Tool 1' in heading and '[ATC]' not in heading and '[Auto]' not in heading
    assert exc_table.horizontalHeaderItem(0).text() == '#'
    milling.app.options['cncjob_atc'] = True
    milling._update_atc_visibility()
    assert not milling.ui.atc_tool_entry.isHidden()
    assert milling.ui.atc_tool_entry.get_value() == 7
    assert 'Tool 7 [ATC]' in milling.ui.tool_data_label.text()
    assert exc_table.horizontalHeaderItem(0).text() == '# [ATC]'
    switch_target(milling, 'geo', 'G')
    assert milling.ui.atc_tool_entry.get_value() == 9

def test_v_tip_edit_recomputes_the_cut_z_of_all_selected_v_tools():
    milling, obj = tools_milling(3)
    for uid in (1, 2):
        obj.tools[uid]['data'].update(tools_mill_tool_shape=v_index(milling), tools_mill_vtipangle=90.0)
    obj.tools[3]['data'].update(tools_mill_tool_shape=0, tools_mill_cutz=-1.0)
    click_row(milling, 0)
    select_rows(milling, [0, 1, 2])
    milling.ui.tipangle_entry.set_value(90.0)
    milling.ui.tipdia_entry.set_value(0.5)
    assert obj.tools[1]['data']['tools_mill_cutz'] == pytest.approx(-0.25)
    assert obj.tools[2]['data']['tools_mill_cutz'] == pytest.approx(-0.75)
    assert obj.tools[3]['data']['tools_mill_cutz'] == -1.0

def test_dragging_geometry_rows_reorders_the_tools_of_the_object():
    milling, obj = tools_milling(3)
    table = milling.ui.tools_table_mill_geo
    milling.ui_disconnect()
    for row, uid in enumerate((3, 1, 2)):
        table.item(row, 3).setText(str(uid))
    milling.on_geo_rebuild_ui()
    assert [obj.tools[uid]['tooldia'] for uid in (1, 2, 3)] == [3.0, 1.0, 2.0]

def told(milling, level):
    return ' '.join(str(c.args[0]) for c in milling.app.inform.emit.call_args_list
                    if c.args and str(c.args[0]).startswith('[%s' % level))

@pytest.mark.parametrize('changes, text', [
    (dict(tools_mill_tooldia=0.0), 'diameter must be above zero'),
    (dict(tools_mill_depth_strategy='multi', tools_mill_multidepth=True,
          tools_mill_depthperpass=0.0), 'Depth per Pass must be above zero'),
])
def test_a_tool_that_cannot_make_a_job_blocks_the_job(changes, text):
    objects = {'A': make_object('A', **changes)}
    milling = plugin(objects)
    select(milling, 'A')
    milling.sel_tools.clear()
    milling.sel_tools.update(deepcopy(milling.target_obj.tools))
    assert milling.generate_cnc_job_handler(toolchange=False, plot=False, use_thread=False) == 'fail'
    assert not milling.jobs
    assert text in told(milling, 'ERROR')
    assert 'tool 1' in told(milling, 'ERROR')


@pytest.mark.parametrize('method, changes, rejected', [
    ('contour', dict(tools_mill_milling_overlap=100), False),
    ('contour', dict(tools_mill_milling_advance=0), False),
    ('helical', dict(tools_mill_multidepth=True, tools_mill_depthperpass=0), False),
    ('pocket', dict(tools_mill_milling_overlap=100), True),
    ('helical', dict(tools_mill_milling_advance=0), True),
    ('contour', dict(tools_mill_multidepth=True, tools_mill_depthperpass=0), True),
])
def test_only_the_selected_cut_method_validates_its_parameters(method, changes, rejected):
    from appPlugins.ToolMilling.Milling import tool_setting_problems
    data = saved_tool(tools_mill_milling_method=method, **changes)['data']
    before = deepcopy(data)
    errors = [(level, keys) for level, keys, message in
              tool_setting_problems(data, generation=True, excellon=True) if level == 'error']
    assert bool(errors) is rejected
    assert data == before


@pytest.mark.parametrize('method, changes', [
    ('pocket', dict(tools_mill_milling_overlap=float('nan'))),
    ('pocket', dict(tools_mill_milling_overlap=-1.0)),
    ('helical', dict(tools_mill_milling_advance=float('nan'))),
    ('helical', dict(tools_mill_milling_advance=-0.1)),
    ('contour', dict(tools_mill_multidepth=True, tools_mill_depthperpass=float('nan'))),
])
def test_non_finite_or_out_of_range_active_method_settings_are_rejected(method, changes):
    from appPlugins.ToolMilling.Milling import tool_setting_problems
    data = saved_tool(tools_mill_milling_method=method, **changes)['data']
    assert any(level == 'error' for level, __, __ in tool_setting_problems(data, generation=True, excellon=True))


@pytest.mark.parametrize('bad_method', ['spiral', None])
def test_unknown_cut_method_identifiers_are_validation_errors(bad_method):
    from appPlugins.ToolMilling.Milling import tool_setting_problems
    data = saved_tool(tools_mill_milling_method=bad_method)['data']
    errors = [keys for level, keys, __ in tool_setting_problems(data, generation=True, excellon=True)
              if level == 'error']
    assert ('tools_mill_milling_method',) in errors


def test_geometry_milling_validation_keeps_its_unconditional_checks():
    from appPlugins.ToolMilling.Milling import tool_setting_problems
    data = saved_tool(tools_mill_milling_method='helical', tools_mill_milling_overlap=100)['data']
    problems = [(level, keys) for level, keys, __ in tool_setting_problems(data)]
    assert ('warning', ('tools_mill_milling_overlap',)) in problems
    assert not any(level == 'error' for level, __ in problems)

    data = saved_tool(tools_mill_milling_method='helical', tools_mill_depth_strategy='multi',
                      tools_mill_multidepth=True, tools_mill_depthperpass=0)['data']
    problems = [(level, keys) for level, keys, __ in tool_setting_problems(data)]
    assert ('error', ('tools_mill_depthperpass', 'tools_mill_depth_strategy')) in problems


@pytest.mark.parametrize('settings', [
    dict(tools_mill_milling_method='contour', tools_mill_milling_advance=0),
    dict(tools_mill_milling_method='helical', tools_mill_multidepth=True, tools_mill_depthperpass=0),
    dict(tools_mill_milling_method='helical', tools_mill_multidepth=False, tools_mill_depthperpass='bad'),
])
def test_inactive_method_settings_do_not_block_the_excellon_job(settings):
    app, __, jobs, result = excellon_paint(settings=settings)
    assert result is None and len(jobs) == 1


@pytest.mark.parametrize('settings', [
    dict(tools_mill_milling_method='helical', tools_mill_milling_advance=0),
    dict(tools_mill_milling_method='spiral'),
])
def test_an_invalid_active_method_setting_rejects_the_excellon_job(settings):
    app, __, jobs, result = excellon_paint(settings=settings)
    assert result == 'fail' and not jobs
    assert '[ERROR_NOTCL]' in messages(app)
    assert '1: 0.5' in messages(app)


# ==============================================================================================================
# test_milling_apply_param_to_all: Milling Tool: 'Apply parameters to all tools' reads the tools table of the current target.
# ==============================================================================================================

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

class MillingHarness_milling_apply_param_to_all(SimpleNamespace):
    """Run the real controller methods without constructing its application GUI."""
    def __getattr__(self, name):
        method = getattr(ToolMilling, name)
        return method.__get__(self, type(self))

@pytest.fixture
def qapp_milling_apply_param_to_all():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

def tools_table(uids, totals=False):
    """A tools table with the tool UID in column 3; the Excellon table ends with 2 rows of totals (no UID)."""
    table = QtWidgets.QTableWidget(len(uids) + (2 if totals else 0), 5)
    for row, uid in enumerate(uids):
        table.setItem(row, 0, QtWidgets.QTableWidgetItem(str(row + 1)))
        table.setItem(row, 3, QtWidgets.QTableWidgetItem(str(uid)))
    if totals:
        for row in (len(uids), len(uids) + 1):
            table.setItem(row, 1, QtWidgets.QTableWidgetItem('Total'))
    return table

def harness(target, geo_table, exc_table, tool_uids):
    events, calls = [], []
    milling = MillingHarness_milling_apply_param_to_all(_atc_display_on=False)
    milling.app = SimpleNamespace(log=SimpleNamespace(debug=lambda *_: None),
                                  inform=SimpleNamespace(emit=events.append))
    milling.ui = SimpleNamespace(target_radio=SimpleNamespace(get_value=lambda: target),
                                 tools_table_mill_geo=geo_table, tools_table_mill_exc=exc_table,
                                 tool_data_label=QtWidgets.QLabel())
    milling.target_obj = SimpleNamespace(tools={uid: {'data': {'tools_mill_feedrate': 100.0 * uid}}
                                                for uid in tool_uids})
    milling.ui_disconnect = lambda: calls.append('disconnect')
    milling.ui_connect = lambda: calls.append('connect')
    return milling, events, calls

def feedrates(milling):
    return [record['data']['tools_mill_feedrate'] for record in milling.target_obj.tools.values()]

@pytest.mark.parametrize('exc_uids', [[1, 2, 3]], ids=['after_excellon'])
def test_geometry_target_uses_the_geometry_tools_table(qapp_milling_apply_param_to_all, exc_uids):
    # the Excellon table is hidden for a Geometry target: it holds its 2 rows of totals (a tool opened on a
    # Geometry) or the rows of the Excellon object milled before
    geo_table = tools_table([1, 2, 3])
    geo_table.setCurrentCell(1, 0)
    milling, events, calls = harness('geo', geo_table, tools_table(exc_uids, totals=True), [1, 2, 3])
    tools = milling.target_obj.tools
    tools[1]['data']['atc_tool_number'] = 11
    tools[2]['data']['atc_tool_number'] = 7
    milling.on_apply_param_to_all_clicked()
    assert feedrates(milling) == [200.0, 200.0, 200.0]
    # each tool keeps its own ATC number: the number of the current tool is not copied
    assert [tools[uid]['data'].get('atc_tool_number') for uid in (1, 2, 3)] == [11, 7, None]
    assert calls == ['disconnect', 'connect']
    assert any('applied to all tools' in str(msg) for msg in events)

def test_excellon_target_uses_the_excellon_tools_table(qapp_milling_apply_param_to_all):
    exc_table = tools_table([1, 2], totals=True)
    exc_table.setCurrentCell(1, 0)
    milling, events, calls = harness('exc', tools_table([]), exc_table, [1, 2])
    milling.on_apply_param_to_all_clicked()
    assert feedrates(milling) == [200.0, 200.0]
    assert calls == ['disconnect', 'connect']

def _profile_run(tmp_path, profile=None, **options):
    from appCommon.machine_profile.profile import save_profile
    if profile is not None:
        save_profile(profile, str(tmp_path))
        options.update(global_machine_profile=profile.name, global_machine_profiles_folder=str(tmp_path))
    ui = SimpleNamespace(toolchange_cb=SimpleNamespace(get_value=lambda: True))
    return milling_job(2, ui=ui, options=options, pps=('Marlin',))

def test_machine_profile_toolchange_and_preprocessor_reach_the_milling_gcode(tmp_path):
    from appCommon.machine_profile.profile import MachineProfile
    profile = MachineProfile(name='bench', toolchange=(12.5, 7.0, 30.0), preprocessor_mill='Marlin')
    app, job = _profile_run(tmp_path, profile)
    __, same_by_hand = _profile_run(tmp_path / 'none', tools_mill_ppname_g='Marlin', tools_mill_toolchangexy='12.5, 7.0',
                                    tools_mill_toolchangez=30.0)
    assert 'X12.5000 Y7.0000' in job.source_file
    # the fixed sequences are marked under a profile, and only then; the code is the same without the marker lines
    assert '(MP:FIXED BEGIN toolchange)' in job.source_file and 'MP:FIXED' not in same_by_hand.source_file
    assert ''.join(line for line in job.source_file.splitlines(True) if 'MP:FIXED' not in line) == \
        same_by_hand.source_file
    assert job.obj_options['machine_profile']['name'] == 'bench'
    assert 'machine_profile' not in same_by_hand.obj_options
    assert app.options['tools_mill_toolchangexy'] != '12.5, 7.0'

def test_machine_profile_none_leaves_the_milling_gcode_and_job_options_unchanged(tmp_path):
    __, plain = _profile_run(tmp_path)
    __, named_none = _profile_run(tmp_path, global_machine_profile='None')
    assert named_none.source_file == plain.source_file
    assert 'machine_profile' not in named_none.obj_options

def test_milling_unchanged_edit_and_project_unit_candidates(tmp_path, subtests):
    milling, obj = tools_milling(1)
    obj.tools[1]['tooldia'] = 0.123456789
    obj.tools[1]['data']['tools_mill_tooldia'] = 0.123456789
    milling.build_ui()

    table = milling.ui.tools_table_mill_geo
    dia_item = table.item(0, 1)
    # the table shows the diameter rounded to 4 decimals
    assert dia_item.text() == '0.1235'

    # an edit that leaves the displayed value as it is must not truncate the stored diameter
    milling._on_tool_edit(dia_item)
    assert obj.tools[1]['tooldia'] == 0.123456789

    for dia in (0.12345, 0.12346, 0.00004):
        milling._on_tool_default_add(dia=dia)
    assert [record['tooldia'] for record in obj.tools.values()] == [0.123456789]

    # the Tools Database can add a tool while the panel is closed: its defaults follow the units of the project
    milling.default_data['tools_mill_cutz'] = 12345.0
    milling.app.options['tools_mill_cutz'] = -0.75
    milling.units_changed()
    assert milling.default_data['tools_mill_cutz'] == -0.75

    for units, library, dia in [('MM', 'IN', 0.0039375), ('IN', 'MM', 0.1)]:
        with subtests.test(library=library, project=units):
            _check_library_diameter_through_search_pick_and_edit(tmp_path, units, library, dia)

def _check_library_diameter_through_search_pick_and_edit(tmp_path, units, library, dia):
    from PyQt6 import QtCore, QtTest
    from appDatabase import write_tools_database, load_tools_database
    from unittest.mock import MagicMock
    milling, obj = tools_milling(1, units=units)
    milling.app.inform = MagicMock()
    milling.units = milling.app.app_units = units
    path = str(tmp_path / 'tools.json')
    milling.app.tools_database_path = lambda: path
    write_tools_database(path, {'1': {'name': 'fine', 'tooldia': dia, 'data': {
        'tool_target': 1, 'tools_mill_cutz': -0.2, 'tol_min': dia - 0.0001, 'tol_max': dia + 0.0001}}}, units=library)
    picked = next(iter(load_tools_database(path, milling.app.options, target=1, units=units).values()))
    expected = round(picked['tooldia'], 4) if units == 'MM' else picked['tooldia']
    entry = milling.ui.addtool_entry
    entry.selectAll()
    QtTest.QTest.keyClicks(entry, f'{expected:.16f}')
    entry.interpretText()
    milling.on_tool_add()
    milling.on_tool_add()
    assert list(obj.tools) == [1, 2]
    milling.on_tool_from_db_inserted(picked)
    milling.on_tool_from_db_inserted(picked)
    job = generate(milling)
    # The picker imports the whole DB record; search imports only the milling settings.
    assert list(obj.tools) == [1, 2, 3]
    assert obj.tools[2]['tooldia'] == expected
    assert job.tools[2]['data']['tools_mill_tooldia'] == expected
    assert job.tools[2]['data']['tools_mill_cutz'] == picked['data']['tools_mill_cutz']
    # the panel's target is gone from the project (deleted, or another project was opened): nothing is added to it
    kept = dict(obj.tools)
    milling.app.collection.get_by_name = lambda name: None
    assert milling.on_tool_from_db_inserted(dict(picked, tooldia=0.75)) == 'fail'
    assert obj.tools == kept
    milling.app.collection.get_by_name = lambda name: obj
    select(milling, 'A')
    table =milling.ui.tools_table_mill_geo
    table.selectRow(1)
    table.editItem(table.item(1, 1))
    editor = table.findChild(QtWidgets.QLineEdit)
    editor.selectAll()
    QtTest.QTest.keyClicks(editor, '0.000012345')
    QtTest.QTest.keyClick(editor, QtCore.Qt.Key.Key_Return)
    QtWidgets.QApplication.processEvents()
    assert generate(milling).tools[2]['data']['tools_mill_tooldia'] == (expected if units == 'MM' else 0.000012345)


def test_milling_equal_size_db_candidate_and_selected_outputs(tmp_path):
    from appDatabase import write_tools_database
    from functools import partial
    milling, obj = tools_milling(1)
    obj.tools[1]['tooldia'] = obj.tools[1]['data']['tools_mill_tooldia'] = 0.8
    path = str(tmp_path / 'fine.json')
    milling.app.tools_database_path = lambda: path
    write_tools_database(path, {'1': {'name': 'fine', 'tooldia': 0.8, 'data': {
        'tool_target': 1, 'tools_mill_cutz': -0.22, 'tol_min': 0, 'tol_max': 0}}}, units='MM')
    milling.on_tool_add(dia=0.80004)
    milling.on_tool_add(dia=0.80004)
    assert [record['tooldia'] for record in obj.tools.values()] == [0.8, 0.8]
    milling.generate_cnc_job_handler = partial(milling.generate_cnc_job_handler, use_thread=False, plot=False)
    for selected in ([2], [2, 1]):
        if len(selected) == 2:
            obj.tools = dict(reversed(obj.tools.items()))
            milling.build_ui()
        table = milling.ui.tools_table_mill_geo
        select_rows(milling, [r for r in range(table.rowCount()) if int(table.item(r, 3).text()) in selected])
        milling.on_generate_cnc_from_geo()
        job = milling.jobs[-1]
        assert list(job.tools) == job.used_tools == selected
        assert job.tools[2]['data']['tools_mill_cutz'] == -0.22


def test_geometry_merge_fuses_equivalent_diameters_but_keeps_operations_apart():
    from math import nextafter
    from appObjects.GeometryObject import GeometryObject

    app = make_app()
    with patch('appObjects.AppObjectTemplate.ShapeCollection', Mock()):
        first, second, other_setting, other_type, other_shape, result = [
            GeometryObject(name, app) for name in
            ('first', 'second', 'setting', 'type', 'shape', 'result')]

    data = deepcopy(MILL_OPTIONS)
    data.update(tools_mill_job_type=0, tools_mill_tool_shape=0)
    dia = 0.1
    near = nextafter(dia, 1.0)

    def record(tooldia, **changes):
        return {'tooldia': tooldia, 'data': dict(data, **changes),
                'solid_geometry': [LineString([(0, 0), (1, 0)])]}

    first.tools = {1: record(dia)}
    second.tools = {1: record(near)}
    other_setting.tools = {1: record(dia, tools_mill_cutz=-2.0)}
    other_type.tools = {1: record(dia, tools_mill_job_type=1)}
    other_shape.tools = {1: record(dia, tools_mill_tool_shape=5)}

    GeometryObject.merge([first, second, other_setting, other_type, other_shape], result, fuse_tools=True)

    # the equal-size operations that also share the job type, the shape and the settings are one tool;
    # a different setting, job type or shape stays its own tool
    assert len(result.tools) == 4
    assert sorted(len(tool['solid_geometry']) for tool in result.tools.values()) == [1, 1, 1, 2]

def test_toolchange_checkbox_follows_more_than_one_tool():
    # more than one tool means the job has a toolchange: the checkbox is enabled on load and when a tool is added
    milling, obj = tools_milling(2)
    assert form_values(milling, ['tools_mill_toolchange']) == {'tools_mill_toolchange': True}

    milling, obj = tools_milling(1)
    assert form_values(milling, ['tools_mill_toolchange']) == {'tools_mill_toolchange': False}
    milling.on_tool_default_add(dia=2.0)
    assert form_values(milling, ['tools_mill_toolchange']) == {'tools_mill_toolchange': True}

    # deleting a tool keeps the choice of the user
    milling, obj = tools_milling(2)
    milling.ui.toolchange_cb.set_value(False)
    select_rows(milling, [0])
    milling.on_tool_delete()
    assert form_values(milling, ['tools_mill_toolchange']) == {'tools_mill_toolchange': False}

    # a target-radio flip to an object with one tool does not use the tools of the previous geometry
    excellon = make_object('E', **MILL)
    excellon.kind = 'excellon'
    geometry = make_object('G', **MILL)
    geometry.tools[2] = saved_tool(tools_mill_tooldia=2.0)
    milling = plugin({'E': excellon, 'G': geometry})
    select(milling, 'G')
    milling.ui.toolchange_cb.set_value(False)
    milling.ui.target_radio.set_value('exc')
    milling.on_target_changed('exc')
    assert form_values(milling, ['tools_mill_toolchange']) == {'tools_mill_toolchange': False}


# ==============================================================================================================
# test_milling_cut_methods: the Milling Tool: the target, the level and the cut method show and save their fields.
# ==============================================================================================================

CUT_METHOD_WIDGETS = ('cut_method_label', 'cut_method_combo', 'ovlabel', 'overlap_entry',
                      'mpass_cb', 'maxdepth_entry', 'advance_label', 'advance_entry', 'cut_method_frame',
                      'depth_strategy_label', 'depth_strategy_combo', 'maxdepth_label',
                      'geo_advance_label', 'geo_advance_entry', 'ramp_angle_label', 'ramp_angle_entry')

METHOD_VISIBLE = {'cut_method_label', 'cut_method_combo', 'cut_method_frame'}
CONTOUR_VISIBLE = METHOD_VISIBLE | {'mpass_cb', 'maxdepth_entry'}
POCKET_VISIBLE = CONTOUR_VISIBLE | {'ovlabel', 'overlap_entry'}
HELICAL_VISIBLE = METHOD_VISIBLE | {'advance_label', 'advance_entry'}
GEO_STRATEGY_VISIBLE = {'depth_strategy_label', 'depth_strategy_combo', 'cut_method_frame'}
GEO_SINGLE_VISIBLE = GEO_STRATEGY_VISIBLE

def cut_method_shown(milling):
    return {name for name in CUT_METHOD_WIDGETS if not getattr(milling.ui, name).isHidden()}

def set_level(milling, advanced):
    milling.ui.level.setChecked(advanced)
    milling.on_level_changed(advanced)

def switch_target(milling, target, name):
    milling.ui.target_radio.set_value(target)
    milling.on_target_changed(target)
    select(milling, name)

def commit_entry(milling, widget, value):
    widget.set_value(value)
    widget.returnPressed.emit()

def select_table_rows(table, rows):
    table.clearSelection()
    for row in rows:
        table.selectionModel().select(
            table.model().index(row, 0),
            QtCore.QItemSelectionModel.SelectionFlag.Select | QtCore.QItemSelectionModel.SelectionFlag.Rows)

@pytest.mark.parametrize('target, advanced, method, expected', [
    ('exc', False, 'contour', set()),
    ('exc', True, 'contour', CONTOUR_VISIBLE),
    ('exc', True, 'pocket', POCKET_VISIBLE),
    ('exc', True, 'helical', HELICAL_VISIBLE),
    ('geo', False, 'pocket', set()),
    ('geo', True, 'pocket', GEO_SINGLE_VISIBLE),
])
def test_cut_method_visibility_matrix(target, advanced, method, expected):
    exc = make_object('E', tools_mill_milling_method=method)
    geo = make_object('G', tools_mill_milling_method=method)
    milling = plugin({'E': exc, 'G': geo})
    if target == 'exc':
        switch_target(milling, 'exc', 'E')
    else:
        select(milling, 'G')
    set_level(milling, advanced)
    assert cut_method_shown(milling) == expected

def test_inactive_cut_method_settings_survive_method_and_mode_changes():
    from functools import partial

    exc = make_object('E', tools_mill_milling_dia=0.5, tools_mill_milling_type='drills')
    milling = plugin({'E': exc, 'G': make_object('G')})
    switch_target(milling, 'exc', 'E')
    set_level(milling, True)
    ui = milling.ui

    ui.cut_method_combo.set_value('pocket')
    commit_entry(milling, ui.overlap_entry, 35.0)
    ui.mpass_cb.set_value(True)
    ui.cut_method_combo.set_value('helical')
    commit_entry(milling, ui.advance_entry, 0.25)
    exc.tools[1].update(tooldia=2., drills=[Point(0, 0)], slots=[])
    exc.tools[1]['data'].update(tools_mill_cutz=-2.4, tools_mill_depthperpass=0.8)
    milling.paint_excellon_cncjpb = partial(milling.paint_excellon_cncjpb, use_thread=False, plot=False)
    for method, visible in [('helical', HELICAL_VISIBLE), ('pocket', POCKET_VISIBLE)]:
        ui.cut_method_combo.set_value(method)
        set_level(milling, False)
        assert cut_method_shown(milling) == set()
        milling.on_generate_cnc_from_exc()
        tool = milling.jobs[-1].tools[1]
        assert tool['data']['tools_mill_milling_method'] == 'contour'
        # Basic mode forces only the method: Cut Z -2.4 in passes of 0.8, not 1 full-depth plunge
        assert tool['data']['tools_mill_multidepth']
        assert sorted(set(float(z) for z in re.findall(r'^G0?1 Z(-[\d.]+)', tool['gcode'], re.M))) == \
            pytest.approx([-2.4, -1.6, -0.8])
        assert tool['solid_geometry'][0].is_ring
        assert not re.search(r'X.* Y.* Z-', tool['gcode'])
        set_level(milling, True)
        assert cut_method_shown(milling) == visible
        assert ui.cut_method_combo.get_value() == method
        data = exc.tools[1]['data']
        assert (data['tools_mill_milling_method'], data['tools_mill_milling_overlap'],
                data['tools_mill_milling_advance'], data['tools_mill_multidepth']) == (method, 35.0, 0.25, True)

    ui.cut_method_combo.set_value('pocket')
    assert cut_method_shown(milling) == POCKET_VISIBLE
    assert ui.overlap_entry.get_value() == 35.0
    ui.cut_method_combo.set_value('helical')
    assert cut_method_shown(milling) == HELICAL_VISIBLE
    assert ui.advance_entry.get_value() == 0.25

def test_switching_target_keeps_the_excellon_method_and_hides_it_for_geometry():
    exc = make_object('E', tools_mill_milling_method='pocket', tools_mill_milling_overlap=35.0)
    geo = make_object('G', tools_mill_milling_overlap=10.0)
    milling = plugin({'E': exc, 'G': geo})
    switch_target(milling, 'exc', 'E')
    set_level(milling, True)
    ui = milling.ui
    ui.cut_method_combo.set_value('helical')
    assert cut_method_shown(milling) == HELICAL_VISIBLE

    switch_target(milling, 'geo', 'G')
    set_level(milling, True)
    assert cut_method_shown(milling) == GEO_SINGLE_VISIBLE
    assert ui.overlap_entry.get_value() == 10.0

    switch_target(milling, 'exc', 'E')
    set_level(milling, True)
    assert cut_method_shown(milling) == HELICAL_VISIBLE
    assert ui.cut_method_combo.get_value() == 'helical'
    assert ui.overlap_entry.get_value() == 35.0
    assert exc.tools[1]['data']['tools_mill_milling_method'] == 'helical'
    assert exc.tools[1]['data']['tools_mill_milling_overlap'] == 35.0

def test_tool_selection_restores_each_method_and_its_parameters():
    exc = make_object('E', tools_mill_milling_method='pocket', tools_mill_milling_overlap=35.0,
                      tools_mill_milling_advance=0.25)
    exc.tools[2] = saved_tool(tools_mill_milling_method='helical', tools_mill_milling_overlap=12.0,
                              tools_mill_milling_advance=0.4)
    milling = plugin({'E': exc, 'G': make_object('G')})
    switch_target(milling, 'exc', 'E')
    set_level(milling, True)
    ui = milling.ui
    table = ui.tools_table_mill_exc

    def select_tool(row):
        select_table_rows(table, [row])
        milling.update_ui()

    assert ui.cut_method_combo.get_value() == 'helical'
    assert ui.advance_entry.get_value() == 0.4

    select_tool(0)
    assert ui.cut_method_combo.get_value() == 'pocket'
    assert ui.overlap_entry.get_value() == 35.0
    assert cut_method_shown(milling) == POCKET_VISIBLE
    ui.cut_method_combo.set_value('contour')
    assert exc.tools[1]['data']['tools_mill_milling_method'] == 'contour'
    assert exc.tools[2]['data']['tools_mill_milling_method'] == 'helical'
    assert exc.tools[2]['data']['tools_mill_milling_overlap'] == 12.0
    assert exc.tools[2]['data']['tools_mill_milling_advance'] == 0.4

    select_tool(1)
    assert ui.cut_method_combo.get_value() == 'helical'
    assert ui.advance_entry.get_value() == 0.4
    assert cut_method_shown(milling) == HELICAL_VISIBLE
    select_tool(0)
    assert ui.cut_method_combo.get_value() == 'contour'
    assert exc.tools[2]['data']['tools_mill_milling_method'] == 'helical'

    milling._on_apply_param_to_all_clicked()
    assert exc.tools[2]['data']['tools_mill_milling_method'] == 'contour'
    assert exc.tools[2]['data']['tools_mill_milling_overlap'] == 35.0


def test_laser_preprocessor_still_hides_multi_depth():
    geo = make_object('G')
    milling = plugin({'G': geo})
    select(milling, 'G')
    set_level(milling, True)
    ui = milling.ui
    assert cut_method_shown(milling) == GEO_SINGLE_VISIBLE

    ui.pp_geo_name_cb.set_value('GRBL_laser')
    milling.on_pp_changed()
    assert cut_method_shown(milling) == set()

    ui.pp_geo_name_cb.set_value('default')
    milling.on_pp_changed()
    assert cut_method_shown(milling) == GEO_SINGLE_VISIBLE

def test_legacy_multi_depth_zero_step_completes_to_one_pass():
    app, job = milling_job(1, from_tcl=True, drop=('tools_mill_depth_strategy',), data=dict(
        tools_mill_cutz=-1.0, tools_mill_multidepth=True, tools_mill_depthperpass=0.0))
    assert job != 'fail', messages(app)
    z_values = sorted({float(z) for z in re.findall(r'Z(-?[0-9.]+)', job.tools[1]['gcode']) if float(z) < 0})
    assert z_values == [-1.0]
    # the completed legacy record keeps its checkbox and gains no explicit strategy
    assert job.tools[1]['data']['tools_mill_multidepth'] is True
    assert 'tools_mill_depth_strategy' not in job.tools[1]['data']


@pytest.mark.parametrize('levelling, exclusions', [(True, False), (False, True)])
@pytest.mark.parametrize('target, name', [('geo', 'G'), ('exc', 'E')])
def test_levelling_and_exclusion_sections_follow_their_checkboxes(target, name, levelling, exclusions):
    milling = plugin({name: make_object(name)})
    switch_target(milling, target, name)
    set_level(milling, True)
    ui = milling.ui
    ui.allow_level_cb.set_value(levelling)
    ui.exclusion_cb.set_value(exclusions)
    assert ui.level_frame.isHidden() != levelling
    assert ui.exclusion_frame.isHidden() != exclusions
