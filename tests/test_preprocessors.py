"""Merged from: test_preprocessors_no_swallowed_errors: Tests for the output of the preprocessors: no swallowed errors and correct G-code.; test_preprocessor_end_move: The final X-Y move to the end position must not be made below the Travel Z.; test_preprocessor_loading: appPreProcessor.load_preprocessors() finds the preprocessors that come with the application next to
"""

import importlib
import pkgutil
import re
import pytest
import appPreProcessor
import preprocessors
import logging
import os
import shutil
import sys
import warnings
from decimal import Decimal
from unittest.mock import Mock, MagicMock
from shapely.geometry import LineString
from camlib import AttrDict, CNCjob
from defaults import AppDefaults
from tests.helpers_objects import make_app_0b as make_app
from appPreProcessor import AppPreProcTools, load_preprocessors
from types import SimpleNamespace


# ==============================================================================================================
# test_preprocessors_no_swallowed_errors: Tests for the output of the preprocessors: no swallowed errors and correct G-code.
# ==============================================================================================================

for _module in pkgutil.iter_modules(preprocessors.__path__):
    importlib.import_module('preprocessors.' + _module.name)

# the registry is module wide and other tests empty or reload it: keep the preprocessors of the collection time
PREPROCESSORS = dict(appPreProcessor.preprocessors)

# the solder paste preprocessors need the solder paste options of a solder paste job
GENERAL = sorted(name for name in PREPROCESSORS if not name.startswith('Paste_'))

def _job(kind, pp_name, toolchange_xy='1.0,2.0', end_xy=None):
    app = make_app()
    app.preprocessors = PREPROCESSORS
    app.log = Mock()
    job = CNCjob(app, units='MM', pp_geometry_name=pp_name, pp_excellon_name=pp_name)
    job.obj_options = {'name': 'job', 'type': kind, 'xmin': 0.0, 'ymin': 0.0, 'xmax': 10.0, 'ymax': 20.0,
                       'tool_dia': 0.2}
    # CNCJobObject sets these 2 on the job
    job.coords_decimals, job.fr_decimals = 4, 2
    job.feedrate_probe = 3.0
    job.xy_toolchange = [float(a) for a in toolchange_xy.split(',')]
    job.xy_end = end_xy
    job.z_cut, job.z_move, job.z_toolchange, job.z_end, job.startz = -1.7, 2.0, 15.0, 15.0, None
    job.multidepth, job.f_plunge, job.f_retract, job.toolchange = False, True, False, True
    job.tool, job.toolC, job.tooldia = 1, 0.8, 0.8
    job.spindlespeed, job.spindledir, job.dwell, job.dwelltime = 10000, 'CW', True, 1000
    job.exc_tools = {1: {'tooldia': 0.8, 'nr_drills': 3, 'data': {}}}
    job.tools = {1: {'tooldia': 0.8, 'nr_drills': 3, 'data': {}}}
    return app, job

def _exceptions(app):
    return [call for call in app.log.error.call_args_list
            if 'Exception occurred within a preprocessor' in str(call)]

METHODS = ('start_code', 'startz_code', 'toolchange_code', 'spindle_code', 'dwell_code', 'rapid_code', 'down_code',
           'linear_code', 'up_to_zero_code', 'lift_code', 'spindle_stop_code', 'end_code')

DRILL_DATA = {'tools_drill_feedrate_z': 300.0, 'tools_drill_feedrate_rapid': 1500.0, 'tools_drill_cutz': -1.7,
              'tools_drill_offset': 0.0, 'tools_drill_depthperpass': 0.5, 'tools_drill_travelz': 2.0}

def params(kind='Geometry', **kw):
    d = dict(units='MM', x=1.0, y=2.0, oldx=None, oldy=None, z_cut=-1.5, z_move=2.0, z_end=15.0, z_toolchange=15.0,
             xy_end=None, xy_toolchange=None, startz=None, is_first_tool=False, f_plunge=False, tool=1, toolC=0.8,
             tools={1: {'tooldia': 0.8, 'nr_drills': 3, 'data': {}}}, feedrate=100.0, z_feedrate=60.0,
             feedrate_rapid=1500.0, spindlespeed=10000, spindledir='CW', dwelltime=1.0, feedrate_probe=25.0,
             z_p_depth=-10.0, laser_on_code='M3', laser_min_power=0, fr_rapids=1500, decimals=4, coords_decimals=4,
             fr_decimals=2, steps_per_circle=64, toolchange=True, multidepth=False, use_ui=False,
             pp_geometry_name='x', pp_excellon_name='x', _bed_offset_x=0.0, _bed_offset_y=0.0, _bed_skew_x=0.0,
             _bed_skew_y=0.0, _bed_limit_x=100.0, _bed_limit_y=100.0,
             obj_options=dict(type=kind, tool_dia=0.8, xmin=0.0, xmax=1.0, ymin=0.0, ymax=1.0))
    d.update(kw)
    return AttrDict(d)

def assert_in_order(text, parts):
    positions = [text.find(part) for part in parts]
    assert -1 not in positions and positions == sorted(positions), text

@pytest.mark.parametrize('pp_name', ['GRBL_laser_z', 'Marlin_laser_z'])
def test_laser_z_header_lists_each_tool_with_its_minimum_power(pp_name):
    p = params(use_ui=True, laser_min_power=5,
               tools={1: {'tooldia': 0.2, 'data': {'tools_mill_feedrate': 300, 'tools_mill_travelz': 2,
                                                  'tools_mill_spindlespeed': 900, 'tools_mill_min_power': 5}}})

    text = PREPROCESSORS[pp_name].start_code(p)

    assert 'Tool: 1 -> Dia: 0.2' in text
    assert 'Tool: 1 -> Power: 900' in text
    assert 'Tool: 1 -> Minimum Power: 5' in text

def test_plotter_units_position_and_feedrate():
    # an inch job drives the same plotter position as the mm job; the plotter takes integers (also for a Decimal
    # depth); the feedrate is clamped to the plotter range (inch/min converted first); the HPGL position is
    # offset, then scaled to plotter units (40 per mm), then clamped
    for name in ('Roland_MDX_20', 'Roland_MDX_540', 'hpgl', 'ISEL_ICP_CNC'):
        pp = PREPROCESSORS[name]
        mm = pp.position_code(params(units='MM', x=25.4, y=-12.7, z_move=2.0))
        inch = pp.position_code(params(units='IN', x=1.0, y=-0.5, z_move=2.0 / 25.4))
        assert mm and mm == inch, name
    for name, res, top in (('Roland_MDX_20', 40, 15), ('Roland_MDX_540', 100, 125)):
        pp = PREPROCESSORS[name]
        assert '.' not in pp.linear_code(params(z_cut=-0.062000124000248)).split('\n')[1]
        assert pp.down_code(params(z_cut=Decimal('-0.5'))).endswith(',%d;' % round(-0.5 * res))
        assert pp.up_to_zero_code(params()).endswith(',0;')
        assert pp.feedrate_code(params(feedrate=1.0)) == 'V0.1;'
        assert pp.feedrate_code(params(feedrate=100000.0)) == 'V%.1f;' % top
        assert pp.feedrate_code(params(units='IN', feedrate=10.0)) == 'V4.2;'
        assert pp.z_feedrate_code(params(z_feedrate=1.0)) == 'V0.1;'
        assert pp.feedrate_rapid_code(params(feedrate_rapid=1.0)) == 'V0.1;'
    pp = PREPROCESSORS['hpgl']
    assert pp.position_code(params(x=10.0, y=5.0, _bed_offset_x=5.0)) == 'PA600,200;'
    assert pp.position_code(params(x=1000.0, y=-1000.0)) == 'PA32767,-32768;'
    assert pp.position_code(params(x=800.0, y=5.0, _bed_offset_x=100.0)) == 'PA32767,200;'
    # the Roland plunge runs at the Z feedrate (the down code once set the XY feedrate over it)
    for name, res in (('Roland_MDX_20', 40), ('Roland_MDX_540', 100)):
        pp = PREPROCESSORS[name]
        p = params(feedrate=600.0, z_feedrate=60.0, z_cut=-0.1)
        assert pp.down_code(p) == 'V1.0;\nZ%d,%d,%d;' % (res, 2 * res, round(-0.1 * res))
        # the cut moves keep the XY feedrate
        assert pp.linear_code(p).startswith('V10.0;\n')

def test_isel_units_and_micrometres():
    # G70 selects inches on the ISEL controller: an inch job must select it, a mm job must not
    pp = PREPROCESSORS['ISEL_CNC']
    assert 'G70\n' in pp.start_code(params(units='IN'))
    assert 'G71\n' in pp.start_code(params())
    assert 'G70' not in pp.start_code(params())
    # the ISEL_ICP_CNC controller takes micrometres for z and the feedrate in um/s
    pp = PREPROCESSORS['ISEL_ICP_CNC']
    p = params(units='IN', z_move=0.1, z_cut=-0.05, feedrate=60.0, z_feedrate=30.0)
    assert pp.lift_code(p) == 'FASTABS Z2540'
    assert pp.down_code(p) == 'MOVEABS Z-1270'
    assert pp.feedrate_code(p) == 'VEL 25400'
    assert pp.z_feedrate_code(p) == 'VEL 12700'
    assert pp.feedrate_code(params(feedrate=120.0)) == 'VEL 2000'

def test_end_moves_to_end_xy_and_z():
    # the end X-Y comes after the lift to the end Z, the end Z is the last move, the end X-Y is formatted
    cases = [
        ('grbl_laser_eleks_drd', dict(xy_end=[1.0, 2.0]), ['X1.000 Y2.000']),
        ('ISEL_ICP_CNC', dict(xy_end=[10.0, 20.0]), ['FASTABS Z15000', 'FASTABS X10000 Y20000', 'PROGEND']),
        # a low end Z: the X-Y move is made at the move height, then the end Z is reached
        ('ISEL_ICP_CNC', dict(xy_end=[10.0, 20.0], z_end=0.5),
         ['FASTABS Z2000', 'FASTABS X10000 Y20000', 'FASTABS Z500']),
        ('NCCAD9', dict(xy_end=[1.0, 2.0]), ['G00 Z15', 'G0 X1.000 Y2.000', 'G77']),
        ('Line_xyz', dict(xy_end=[1 / 3, 2.5], z_end=0.5), ['X0.333 Y2.500 Z2.000', 'X0.333 Y2.500 Z0.500']),
        ('Paste_1', dict(xy_end=[1.23456, 2.0]), ['G01 Z15.000 F1500', 'G01 X1.235 Y2.000 F1500']),
    ]
    for name, kw, parts in cases:
        assert_in_order(PREPROCESSORS[name].end_code(params(coords_decimals=3, **kw)), parts)
    for name in ('default_laser', 'GRBL_laser', 'GRBL_laser_z', 'grbl_laser_eleks_drd', 'Marlin_laser_FAN_pin',
                 'Marlin_laser_Spindle_pin'):
        assert 'X2.123 Y3.000' in PREPROCESSORS[name].end_code(params(xy_end=[2.123456, 3.0], coords_decimals=3)), name

def test_bed_offset_and_skew_move_the_position():
    cases = [
        ('ISEL_ICP_CNC', 'position_code', dict(x=1.0, y=2.0, _bed_offset_x=1.0, _bed_offset_y=2.0), 'X2000 Y4000'),
        ('ISEL_ICP_CNC', 'position_code', dict(x=10.0, y=20.0, _bed_skew_y=5.0), 'X10000 Y20500'),
        ('grbl_laser_eleks_drd', 'rapid_code', dict(kind='Excellon', _bed_offset_x=10.0, _bed_offset_y=20.0,
                                                     coords_decimals=3), 'X10.900 Y22.000'),
        ('Marlin', 'rapid_code', dict(_bed_offset_x=1.0, _bed_skew_x=2.0), 'G0 X2.0400 Y2.0000'),
    ]
    for name, method, kw, expected in cases:
        assert expected in getattr(PREPROCESSORS[name], method)(params(**kw)), name

def test_tool_change_moves_to_the_tool_change_xy_and_a_drill_job_gets_it():
    cases = [
        ('Line_xyz', dict(xy_toolchange=[5.0, 7.0], f_plunge=True), 'G00 X5.0000 Y7.0000 Z15.0000'),
        # no old position: the move goes to 0,0 instead of raising
        ('Line_xyz', dict(kind='Excellon', oldx=None, oldy=None, x=None, y=None), 'G00 X0.0000 Y0.0000 Z15.0000'),
        ('ISEL_CNC', dict(xy_toolchange=[5.0, 6.0]), 'G00 X5.0000 Y6.0000'),
        ('ISEL_ICP_CNC', dict(xy_toolchange=[5.0, 6.0]), 'FASTABS X5000 Y6000'),
        # a zero coordinate is still written
        ('NCCAD9', dict(xy_toolchange=[0.0, 5.0]), 'G00 X0.0000 Y5.0000'),
        ('NCCAD9', dict(xy_toolchange=[5.0, 0.0]), 'G00 X5.0000 Y0.0000'),
        ('Check_points', dict(xy_toolchange=[5.0, 5.0]), 'G00 X5.0000 Y5.0000'),
        ('Toolchange_Manual', dict(xy_toolchange=[5.0, 7.0]), 'G00 X5.0000 Y7.0000'),
        # a drill job with tool change gets its tool change (the tool was lost for ISEL_ICP_CNC)
        ('ISEL_CNC', dict(kind='Excellon', f_plunge=True), 'M00'),
        ('ISEL_ICP_CNC', dict(kind='Excellon', f_plunge=True), 'GETTOOL 1'),
    ]
    for name, kw, expected in cases:
        assert expected in PREPROCESSORS[name].toolchange_code(params(**kw)), (name, expected)

def test_tool_change_stops_the_spindle_and_names_the_tool_without_atc():
    # the spindle is off before the operator pause; the motors are not switched off (M84)
    for name, stop, pause in (('Marlin', 'M5', 'M0 '), ('Repetier', 'M107', '@pause'),
                              ('ISEL_ICP_CNC', 'SPINDLE OFF', 'GETTOOL 1')):
        g = PREPROCESSORS[name].toolchange_code(params(xy_toolchange=[5.0, 6.0]))
        lines = g.splitlines()
        pause_line = next(i for i, ln in enumerate(lines) if ln.startswith(pause))
        assert stop in lines[:pause_line], name
        assert 'M84' not in g
    # a machine without automatic tool change: the message names the tool and no M6 or Tn line is written
    for name in ('Marlin', 'Default_no_M6'):
        g = PREPROCESSORS[name].toolchange_code(params(tool=3))
        msg = next(ln for ln in g.splitlines() if ln.startswith(('M0 ', '(MSG')))
        assert 'T3' in msg and '0.8000' in msg
        assert not re.search(r'^(T\d|M6)', g, re.M)

def test_grblhal_tool_change_leaves_the_pause_to_the_firmware():
    # grblHAL waits in the Tool state at M6 for the sender's acknowledge and a Cycle Start; an M0 after it would
    # stop again when the tool change is already done
    native = PREPROCESSORS['grblHAL'].toolchange_code(params(xy_toolchange=[5.0, 7.0]))
    assert_in_order(native, ['M5', 'G00 Z15.0000', 'G00 X5.0000 Y7.0000', 'T1', 'M6'])
    assert 'M0' not in native.splitlines()
    # no M6: the pause is the operator tool change of the sender
    no_m6 = PREPROCESSORS['grblHAL_no_M6'].toolchange_code(params(xy_toolchange=[5.0, 7.0]))
    assert_in_order(no_m6, ['M5', 'G00 Z15.0000', 'G00 X5.0000 Y7.0000', 'T1', 'M0'])
    assert not re.search(r'^M6$', no_m6, re.M)

def test_fluidnc_tool_change_keeps_the_pause_that_its_m6_does_not_make():
    # FluidNC supports M6, but a standard FluidNC M6 only selects the tool/spindle and returns at once; the
    # operator pause is the M0 after it (unlike grblHAL, whose M6 waits in the Tool state)
    pp = PREPROCESSORS['FluidNC']
    g = pp.toolchange_code(params(xy_toolchange=[5.0, 7.0]))
    assert_in_order(g, ['M5', 'G00 Z15.0000', 'G00 X5.0000 Y7.0000', 'T1', 'M6', 'M0'])
    assert '(MSG ' in g

def test_linuxcnc_start_and_tool_change():
    pp = PREPROCESSORS['LinuxCNC']
    for units, select in (('MM', 'G21'), ('IN', 'G20')):
        start = pp.start_code(params(units=units))
        assert start.rstrip().endswith('\n%s\nG90\nG17\nG94\nG40\nG49' % select)
        # Preserve the operator's path-control mode and tolerance; don't pick a coordinate system.
        assert not re.search(r'^G(?:61(?:\.1)?|64)(?:\s|$)', start, re.M)
        assert 'G54' not in start
    t = pp.toolchange_code(params(xy_toolchange=[5.0, 7.0]))
    assert_in_order(t, ['M5', 'G00 Z15.0000', 'G00 X5.0000 Y7.0000', 'T1', 'M6'])
    # LinuxCNC M6 pauses for the tool change (hal_manualtoolchange); M0 would pause a second time
    assert not re.search(r'^M0$', t, re.M)
    end = pp.end_code(params(xy_end=[10.0, 20.0]))
    assert_in_order(end, ['G00 Z15.0000', 'G00 X10.0000 Y20.0000'])
    # LinuxCNC needs a program end, but export_gcode writes it after the user postamble
    assert not re.search(r'^M2$', end, re.M)

def test_fanuc_start_block_and_manual_setup_stop():
    pp = PREPROCESSORS['Fanuc']
    for units, select in (('MM', 'G21'), ('IN', 'G20')):
        start = pp.start_code(params(units=units))
        assert_in_order(start, [select, 'G17', 'G90', 'G94', 'G40', 'G49', 'G80', 'M05'])
        # the unconditional stop comes before the first generated axis move
        assert start.rstrip().endswith('M00')
        # no inferred compensation, work offset, reference return, path control or coolant
        for pattern in (r'^G43', r'^G5[34]', r'^G28', r'^G6[14]', r'^M0?6\s*$', r'^T\d', r'^M0?[789]\s*$'):
            assert not re.search(pattern, start, re.M), pattern

def test_fanuc_manual_tool_change_reestablishes_the_reference():
    pp = PREPROCESSORS['Fanuc']
    g = pp.toolchange_code(params(xy_toolchange=[5.0, 7.0]))
    assert_in_order(g, ['M05', 'G00 Z15.0000', 'G00 X5.0000 Y7.0000', 'M00'])
    assert 'FlatCAM tool 1' in g and 'Dia = 0.8000 mm' in g and 'reestablish' in g
    assert not re.search(r'^(T\d|M0?6)\s*$', g, re.M)
    # no configured tool-change X-Y: the safe Z retract and the pause only
    g = pp.toolchange_code(params())
    assert_in_order(g, ['M05', 'G00 Z15.0000', 'M00'])
    assert 'G00 X' not in g

def test_fanuc_dwell_is_x_seconds():
    pp = PREPROCESSORS['Fanuc']
    assert pp.dwell_code(params(dwelltime=1.234)) == 'G04 X1.234'
    assert pp.dwell_code(params(dwelltime=0)) == ''

def test_haas_start_block_and_manual_setup_stop():
    pp = PREPROCESSORS['Haas']
    for units, select in (('MM', 'G21'), ('IN', 'G20')):
        start = pp.start_code(params(units=units))
        assert_in_order(start, [select, 'G17', 'G90', 'G94', 'G40', 'G49', 'G80', 'M05'])
        # the unconditional stop comes before the first generated axis move
        assert start.rstrip().endswith('M00')
        # NGC may apply a tool length offset automatically, so G49 has to cancel it explicitly
        assert re.search(r'^G49$', start, re.M)
        # no inferred compensation, work offset, reference return, path control, coolant or tool call
        for pattern in (r'^G43', r'^G5[34]', r'^G28', r'^G53', r'^G6[14]', r'^G187', r'^M0?6\s*$', r'^T\d',
                        r'^[HD]\d', r'^M0?[789]\s*$'):
            assert not re.search(pattern, start, re.M), pattern

def test_haas_manual_tool_change_has_no_tool_call_or_compensation():
    pp = PREPROCESSORS['Haas']
    g = pp.toolchange_code(params(xy_toolchange=[5.0, 7.0]))
    assert_in_order(g, ['M05', 'G00 Z15.0000', 'G00 X5.0000 Y7.0000', 'M00'])
    assert 'FlatCAM tool 1' in g and 'Dia = 0.8000 mm' in g and 'reestablish' in g
    assert not re.search(r'^(T\d|M0?6|[HD]\d|G43)\b', g, re.M)
    # no configured tool-change X-Y: the safe Z retract and the pause only
    g = pp.toolchange_code(params())
    assert_in_order(g, ['M05', 'G00 Z15.0000', 'M00'])
    assert 'G00 X' not in g

def test_haas_dwell_is_p_with_decimal_seconds():
    pp = PREPROCESSORS['Haas']
    # HAAS reads G04 P with a decimal point as seconds; without one, P10 is 10 milliseconds
    assert pp.dwell_code(params(dwelltime=10)) == 'G04 P10.000'
    assert pp.dwell_code(params(dwelltime=1.234)) == 'G04 P1.234'
    assert pp.dwell_code(params(dwelltime=0)) == ''

def test_sinumerik_start_block_selects_the_iso_dialect_first():
    pp = PREPROCESSORS['Sinumerik']
    for units, select in (('MM', 'G21'), ('IN', 'G20')):
        start = pp.start_code(params(units=units))
        # G291 is the first block and is alone in its block; the metadata and the setup comments follow it
        assert start.splitlines()[0] == 'G291'
        assert start.count('G291') == 1
        assert not start.startswith('(')
        assert_in_order(start, ['G291', select, 'G17', 'G90', 'G94', 'G40', 'G49', 'G80', 'M05', 'M00'])
        assert start.rstrip().endswith('M00')
        assert start.index('(TOOL DIAMETER:') > start.index(select)
        assert start.index('(Spindle Speed:') > start.index(select)
        # no inferred compensation, work offset, reference return, path control, coolant or tool call
        for pattern in (r'^G43', r'^G5[34]', r'^G28', r'^G53', r'^G6[14]', r'^G187', r'^M0?6\s*$', r'^T\d',
                        r'^[HD]\d', r'^M0?[789]\s*$'):
            assert not re.search(pattern, start, re.M), pattern

def test_sinumerik_manual_tool_change_and_dwell():
    pp = PREPROCESSORS['Sinumerik']
    g = pp.toolchange_code(params(xy_toolchange=[5.0, 7.0]))
    assert_in_order(g, ['M05', 'G00 Z15.0000', 'G00 X5.0000 Y7.0000', 'M00'])
    assert 'FlatCAM tool 1' in g and 'Dia = 0.8000 mm' in g and 'reestablish' in g
    assert not re.search(r'^(T\d|M0?6|[HD]\d|G43)\b', g, re.M)
    # no configured tool-change X-Y: the safe Z retract and the pause only
    g = pp.toolchange_code(params())
    assert_in_order(g, ['M05', 'G00 Z15.0000', 'M00'])
    assert 'G00 X' not in g
    # G04 X is a decimal number of seconds with G94 active; P would be internal units
    assert pp.dwell_code(params(dwelltime=1.234)) == 'G04 X1.234'
    assert pp.dwell_code(params(dwelltime=0)) == ''

def test_sinumerik_iso_program_ends_with_m30_without_returning_to_siemens_mode():
    pp = PREPROCESSORS['Sinumerik']
    # the ISO dialect manual ends every G291 program with M30 and never switches back; Reset restores the default mode
    for tail in ('M02', 'M2'):
        out = pp.finalize_gcode('G291\nG21\nG00 X1.0000 Y2.0000\n%s\n' % tail)
        assert out == 'G291\nG21\nG00 X1.0000 Y2.0000\nM30\n'
    assert pp.finalize_gcode('G291\nG00 X1.0000') == 'G291\nG00 X1.0000\nM30\n'
    assert 'G290' not in out

def test_heidenhain_iso_start_block_uses_din_iso_and_no_fanuc_resets():
    pp = PREPROCESSORS['Heidenhain_ISO']
    for units, word in (('MM', 'G71'), ('IN', 'G70')):
        start = pp.start_code(params(units=units))
        lines = start.splitlines()
        assert lines[0] == '%%FLATCAM %s *' % word
        assert_in_order(start, ['G17', 'G90', 'G40', 'M00'])
        assert start.rstrip().endswith('M00')
        assert '(SETUP:' not in start
        assert all(line.startswith((';', '%')) or re.match(r'^(G|M)\d', line) for line in lines)
        assert sum(line.count('*') for line in lines) == 1
        # TNC G20 is a working plane and G80 tilts it; G49/G94 and the FANUC compensation and offsets are not used
        for pattern in (r'^G2[01]\b', r'^G49\b', r'^G94\b', r'^G80\b', r'^G43', r'^G44', r'^G28\b', r'^G53\b',
                        r'^G54\b', r'^G99\b', r'^T\d', r'^M0?6\b'):
            assert not re.search(pattern, start, re.M), pattern

def test_heidenhain_iso_tool_change_and_spindle_blocks():
    pp = PREPROCESSORS['Heidenhain_ISO']
    g = pp.toolchange_code(params(xy_toolchange=[5.0, 7.0]))
    assert_in_order(g, ['M05', 'G00 Z15.0000', 'G00 X5.0000 Y7.0000', 'M00'])
    assert 'FlatCAM tool 1' in g and 'Dia = 0.8000 mm' in g and 'reestablish' in g
    assert not re.search(r'^(T\d|M0?6|[HD]\d|G43|G44)\b', g, re.M)
    # the CNCjob writes the spindle start after the tool change; the tool change itself must not hide one
    assert 'M03' not in g and 'M04' not in g
    # the speed is set by the tool call of the tool that the tool change names
    assert pp.spindle_code(params(spindlespeed=10000, spindledir='CW')) == 'T1 G17 S10000\nM03'
    assert pp.spindle_code(params(spindlespeed=12000, spindledir='CCW', tool=3)) == 'T3 G17 S12000\nM04'
    assert 'Change to FlatCAM tool 3' in pp.toolchange_code(params(tool=3))
    assert pp.spindle_code(params(spindlespeed=None)) == 'M03'
    assert pp.spindle_stop_code(params()) == 'M05'

def test_heidenhain_iso_feeds_dwell_and_comments():
    pp = PREPROCESSORS['Heidenhain_ISO']
    mm = params(units='MM', feedrate=250.0, z_feedrate=60.0, dwelltime=1.234567)
    inch = params(units='IN', feedrate=250.0, z_feedrate=60.0, dwelltime=1.234567)
    assert pp.linear_code(mm).endswith(' F250.00')
    assert pp.linear_code(inch).endswith(' F2500.00')
    assert pp.down_code(mm) == 'G01 Z-1.5000 F60.00'
    assert pp.down_code(inch) == 'G01 Z-1.5000 F600.00'
    assert pp.up_to_zero_code(mm) == 'G01 Z0 F60.00'
    assert pp.up_to_zero_code(inch) == 'G01 Z0 F600.00'
    # the G01 moves carry their feed; no coordinate-free feed block
    assert pp.feedrate_code(mm) == '' and pp.z_feedrate_code(mm) == ''
    # G04 F is in seconds in both unit modes
    assert pp.dwell_code(mm) == 'G04 F1.234567'
    assert pp.dwell_code(inch) == 'G04 F1.234567'
    assert pp.dwell_code(params(dwelltime=0.00001)) == 'G04 F0.00001'
    assert pp.dwell_code(params(dwelltime=0)) == ''
    # generated comments are conservative blocks: no newline, no '*' and no trailing '~'
    assert pp._comment('a*b\nc~') == '; a b c'
    # the header shows the values of the job in the units of the job, not the 1/10 inch/min of the G70 blocks
    start = pp.start_code(params(units='IN', feedrate=100.0, z_feedrate=60.0, feedrate_rapid=1500.0))
    assert '; Feedrate_XY: 100.0 in/min' in start and '; Feedrate_Z: 60.0 in/min' in start
    assert '; Feedrate rapids 1500.0 in/min' in start

def test_heidenhain_iso_envelope_uses_the_saved_units_and_numbers_blocks():
    pp = PREPROCESSORS['Heidenhain_ISO']
    text = pp.finalize_gcode('%FLATCAM G70 *\nG17\nG90\nM30\n')
    lines = text.splitlines()
    assert lines[0] == '%FLATCAM G70 *'
    assert lines[-1] == 'N99999999 %FLATCAM G70 *'
    assert [re.match(r'^N(\d+) ', line).group(1) for line in lines[1:-1]] == ['10', '20', '30']
    # the user's M30 is the program end; no second M02 is added
    assert not re.search(r'^N\d+ M02 \*$', text, re.M)
    assert all(line.endswith('*') for line in lines[1:])
    # a standalone comment is a block of its own and is sanitized
    text = pp.finalize_gcode('%FLATCAM G71 *\n; a*b ~\nG17\n')
    assert text.splitlines()[1] == 'N10 ; a b *'
    assert text.splitlines()[-1] == 'N99999999 %FLATCAM G71 *'

def test_tinyg_start_block_selects_units_and_leaves_offsets_to_the_operator():
    pp = PREPROCESSORS['TinyG']
    for units, select in (('MM', 'G21'), ('IN', 'G20')):
        start = pp.start_code(params(units=units))
        assert_in_order(start, [select, 'G90', 'G17', 'G94'])
        # the work zero, path control and tool offset are the operator's: no compensation, work offset, reference
        # return, blending or tool call
        for pattern in (r'^G43', r'^G49', r'^G5[34]', r'^G28', r'^G53', r'^G6[14]', r'^M0?6\s*$', r'^T\d'):
            assert not re.search(pattern, start, re.M), pattern

def test_tinyg_manual_tool_change_stops_the_spindle_and_pauses_before_the_tool_operation():
    pp = PREPROCESSORS['TinyG']
    g = pp.toolchange_code(params(xy_toolchange=[5.0, 7.0]))
    assert_in_order(g, ['M5', 'G00 Z15.0000', 'G00 X5.0000 Y7.0000', 'M0'])
    assert 'FlatCAM tool 1' in g and 'Dia = 0.8000 mm' in g and 'work Z' in g
    assert not re.search(r'^(T\d|M0?6)\s*$', g, re.M)
    # no configured tool-change X-Y: the safe Z retract and the pause only
    g = pp.toolchange_code(params())
    assert_in_order(g, ['M5', 'G00 Z15.0000', 'M0'])
    assert 'G00 X' not in g
    # M3/M4 drive the spindle at the set speed, M5 stops it
    assert pp.spindle_code(params(spindledir='CW')) == 'M3 S10000'
    assert pp.spindle_code(params(spindledir='CCW', spindlespeed=8000)) == 'M4 S8000'
    assert pp.spindle_stop_code(params()) == 'M5'

def test_buildbotics_start_block_leaves_the_setup_to_the_controller():
    pp = PREPROCESSORS['Buildbotics']
    for units, select in (('MM', 'G21'), ('IN', 'G20')):
        start = pp.start_code(params(units=units))
        assert_in_order(start, [select, 'G90', 'G17', 'G94'])
        # no inferred compensation, work offset, reference return, blending, coolant or tool call
        for pattern in (r'^G43', r'^G49', r'^G5[34]', r'^G28', r'^G53', r'^G6[14]', r'^M0?6\s*$', r'^T\d',
                        r'^M0?[789]\s*$'):
            assert not re.search(pattern, start, re.M), pattern

def test_buildbotics_manual_tool_change_has_no_tool_call_or_m6():
    pp = PREPROCESSORS['Buildbotics']
    g = pp.toolchange_code(params(xy_toolchange=[5.0, 7.0]))
    assert_in_order(g, ['M5', 'G00 Z15.0000', 'G00 X5.0000 Y7.0000', 'M0'])
    assert 'FlatCAM tool 1' in g and 'Dia = 0.8000 mm' in g and 'work Z' in g
    assert not re.search(r'^(T\d|M0?6)\s*$', g, re.M)
    # no configured tool-change X-Y: the safe Z retract and the pause only
    g = pp.toolchange_code(params())
    assert_in_order(g, ['M5', 'G00 Z15.0000', 'M0'])
    assert 'G00 X' not in g

def test_buildbotics_dwell_and_spindle_match_the_camotics_interpreter():
    pp = PREPROCESSORS['Buildbotics']
    for name in ('TinyG', 'Buildbotics'):
        for time in (1.234, 10, 0.0001):
            code = PREPROCESSORS[name].dwell_code(params(dwelltime=time))
            assert code.startswith('G4 P')
            assert float(code[4:]) == time
        assert PREPROCESSORS[name].dwell_code(params(dwelltime=0)) == ''
    assert pp.spindle_code(params(spindledir='CW')) == 'M3 S10000'
    assert pp.spindle_code(params(spindledir='CCW', spindlespeed=8000)) == 'M4 S8000'
    assert pp.spindle_stop_code(params()) == 'M5'

def test_mach3_and_mach4_manual_tool_changes():
    for name, pause in (('Mach3', 'M0'), ('Mach4', 'M00 (')):
        pp = PREPROCESSORS[name]
        g = pp.toolchange_code(params(xy_toolchange=[5.0, 7.0]))
        assert_in_order(g, ['M5', 'G00 Z15.0000', 'G00 X5.0000 Y7.0000', 'T1', 'M6', pause])
    # Mach4 shows the tool message in the M00 block and reads a decimal P as seconds
    mach4 = PREPROCESSORS['Mach4']
    assert 'M00 (Change to Tool Dia = 0.8000)' in mach4.toolchange_code(params())
    assert mach4.dwell_code(params()) == 'G4 P1.000'

def test_planetcnc_and_uccnc_keep_an_explicit_manual_pause():
    # Neither controller is guaranteed to pause at M6: PlanetCNC needs Tool Change > Action > Message/Pause, and
    # UCCNC can ignore M6 or run a macro that returns. M0 and the tool message are written explicitly.
    for name in ('PlanetCNC', 'UCCNC'):
        pp = PREPROCESSORS[name]
        g = pp.toolchange_code(params(xy_toolchange=[5.0, 7.0]))
        assert_in_order(g, ['M5', 'G00 Z15.0000', 'G00 X5.0000 Y7.0000', 'T1', 'M6', 'M0'])
        assert '(MSG, Change to Tool Dia = 0.8000)' in g
    # PlanetCNC G4 P is seconds; UCCNC default G4 P is milliseconds
    assert PREPROCESSORS['PlanetCNC'].dwell_code(params()) == 'G4 P1.0'
    assert PREPROCESSORS['UCCNC'].dwell_code(params()) == 'G4 P1000'

def test_a_tiny_dwell_is_never_zero_or_scientific():
    for name in ('default', 'GRBL_11', 'LinuxCNC', 'Mach3', 'Mach4', 'UCCNC', 'PlanetCNC', 'FluidNC', 'TinyG',
                 'Buildbotics', 'Fanuc', 'Haas', 'Sinumerik', 'Heidenhain_ISO'):
        code = PREPROCESSORS[name].dwell_code(params(dwelltime=0.00001))
        match = re.fullmatch(r'G0?4 [XPF](\d+(\.\d+)?)', code)
        assert match and float(match.group(1)) > 0, (name, code)
    # normal values are unchanged
    assert PREPROCESSORS['default'].dwell_code(params(dwelltime=1.5)) == 'G4 P1.5'
    assert PREPROCESSORS['UCCNC'].dwell_code(params(dwelltime=0.0001)) == 'G4 P1'

def test_fanuc_family_tool_change_goes_to_the_start_z_for_the_first_tool():
    for name in ('Fanuc', 'Haas', 'Sinumerik'):
        pp = PREPROCESSORS[name]
        assert 'G00 Z20.0000' in pp.toolchange_code(params(startz=20.0, is_first_tool=True)), name
        assert 'G00 Z15.0000' in pp.toolchange_code(params(startz=20.0, is_first_tool=False)), name

@pytest.mark.parametrize('xy', [[5.0, 7.0]])
def test_probe_tool_change(xy):
    pp = PREPROCESSORS['Toolchange_Probe_MACH3']
    # the spindle is off and the tool is retracted before the tool change, and the wait comes last
    g = pp.toolchange_code(params(xy_toolchange=xy))
    parts = ['M5', 'G00 Z15.0000'] + (['G00 X5.0000 Y7.0000'] if xy else []) + ['T1', 'M6']
    assert_in_order(g, parts)
    assert g.splitlines().index('M0') > g.splitlines().index('M6')
    # the probe touches a plate on top of the material: Z0 is the material top, and the retract between the
    # 2 probes never goes down into the plate
    for kind in ('Geometry', 'Excellon'):
        g = pp.toolchange_code(params(kind=kind, xy_toolchange=xy, probe_plate=1.5, z_move=2.0)).splitlines()
        assert g.count('G92 Z1.5000') == 2 and 'G92 Z0' not in g
        assert g.index('G92 Z1.5000') + 1 == g.index('G00 Z2.5000')
        assert 'Plate = 1.5000' in next(ln for ln in g if ln.startswith('(MSG, Change'))
        for plate in (0.0, None):
            g = pp.toolchange_code(params(kind=kind, xy_toolchange=xy, probe_plate=plate)).splitlines()
            assert g.count('G92 Z0') == 2 and 'G00 Z1.0000' in g
            assert 'Plate' not in ' '.join(g)
        g = pp.toolchange_code(params(kind=kind, xy_toolchange=xy)).splitlines()   # a job without the attribute
        assert g.count('G92 Z0') == 2 and 'G00 Z1.0000' in g

def atc_drill_job(pp_name, numbers, atc=True, external_xy=False, toolchange_xy=None):
    """
    The Drilling G-code (header, tool G-code) of 2 tools with tool change: row 1 (dia 0.8, 3 drills) and row 2 (dia 1.0,
    4 drills), with the ATC numbers {row: number} and the option cncjob_atc.
    """
    from shapely.geometry import Point
    app = make_app(cncjob_atc=atc, cncjob_atc_external_xy=external_xy)
    app.preprocessors = PREPROCESSORS
    app.dec_format = round
    app.pool = None
    app.exc_areas = SimpleNamespace(exclusion_areas_storage=[],
                                    travel_coordinates=lambda **kw: [(None, kw['end_point'])])
    job = CNCjob(app, pp_excellon_name=pp_name)
    job.obj_options = {'name': 'job', 'type': 'Excellon', 'xmin': 0, 'xmax': 30, 'ymin': 0, 'ymax': 20}
    job.coords_decimals, job.fr_decimals, job.use_ui = 4, 2, True
    tools = {}
    for row, dia in ((1, 0.8), (2, 1.0)):
        data = dict(AppDefaults.factory_defaults)
        if toolchange_xy is not None:
            data['tools_drill_toolchangexy'] = toolchange_xy
        if row in numbers:
            data['atc_tool_number'] = numbers[row]
        tools[row] = {'tooldia': dia, 'drills': [Point(row * 5.0, 0.0)], 'slots': [], 'solid_geometry': [],
                      'data': data}
    job.tools = {row: dict(tools[row], nr_drills=row + 2) for row in tools}
    header, gcode = '', ''
    for row in (1, 2):
        code, __, start = job.excellon_tool_gcode_gen(row, [Point(row * 5.0, 0.0)], tools, (0.0, 0.0),
                                                      is_first=row == 1, is_last=row == 2, opt_type='R',
                                                      toolchange=True)
        header += start
        gcode += code
    return app, header, gcode

def test_atc_off_keeps_the_gcode_of_a_tool_that_holds_a_number():
    assert atc_drill_job('GRBL_11', {1: 6}, atc=False)[1:] == atc_drill_job('GRBL_11', {}, atc=False)[1:]

def test_atc_on_writes_the_number_and_the_keyword_and_drops_the_pause_of_m6():
    __, __, gcode = atc_drill_job('GRBL_11', {1: 6})
    lines = gcode.splitlines()
    assert 'T6' in lines and 'T2' in lines and 'T1' not in lines
    assert '(MSG, ATC Change to Tool Dia = 0.8000 ||| Total drills for tool T6 = 3)' in lines
    assert 'M0' not in lines
    # a preprocessor without M6: a manual change keeps its pause and gets no keyword
    __, __, manual = atc_drill_job('GRBL_11_no_M6', {1: 6})
    assert 'T6' in manual.splitlines() and manual.splitlines().count('M0') == 2 and 'ATC' not in manual

def test_atc_automatic_number_taken_by_another_tool_moves_on_with_the_right_drill_count():
    # row 2 holds the number 1: row 1 (automatic) gets the next free number; each comment counts its own drills
    app, __, gcode = atc_drill_job('GRBL_11', {2: 1})
    assert 'Total drills for tool T2 = 3)' in gcode and 'Total drills for tool T1 = 4)' in gcode
    assert gcode.splitlines().index('T2') < gcode.splitlines().index('T1')
    warnings = [str(c.args[0]) for c in app.inform.emit.call_args_list if '[WARNING_NOTCL]' in str(c.args[0])]
    assert any('1 -> T2' in w for w in warnings)

def test_atc_automatic_number_after_the_last_one_starts_again_from_1():
    from appCommon.atc import job_numbers
    # row 9999 is automatic but its row ID is taken: no T10000, the lowest free number
    tools = {9999: {'data': {}}, 1: {'data': {'atc_tool_number': 9999}}, 2: {'data': {'atc_tool_number': 1}}}
    assert job_numbers(tools) == {1: 9999, 2: 1, 9999: 2}

def test_atc_header_lists_the_tools_by_their_numbers_also_when_swapped():
    __, header, __ = atc_drill_job('GRBL_11', {1: 2, 2: 1})
    assert '(Tool: 2 -> Dia: 0.8)' in header and '(Tool: 1 -> Dia: 1.0)' in header

def test_atc_probe_tool_change_keeps_the_probe_and_all_its_pauses():
    # the pause after M6 is "CONNECT THE PROBE": without it the probe move starts with no probe connected
    __, __, gcode = atc_drill_job('Toolchange_Probe_MACH3', {1: 6})
    block = gcode.split('T6\nM6\n', 1)[1].split('T2\n', 1)[0].splitlines()
    assert block[0].startswith('(MSG, ATC Change to Tool Dia = 0.8000 ||| CONNECT THE PROBE')
    assert block[1] == 'M0' and 'G31 Z-' in ' '.join(block)
    assert block.index('(MSG, Remove any clips or other devices used for probing. CNC work is resuming ...)') + 1 == \
        len(block) - 1 - block[::-1].index('M0')

def test_atc_external_xy_omits_only_the_automatic_toolchange_xy():
    # Drilled, external XY: both changes retract in Z before the tool line, the configured XY move is
    # gone, and the drilling after each change is intact
    cases = (
        ('ISEL_ICP_CNC', 'SPINDLE OFF', 'FASTABS Z381000', 'GETTOOL 9', 'GETTOOL 2', 'MOVEABS Z-43180',
         ('1701800', '2260600')),
        ('GRBL_11', 'M5', 'G00 Z15.0000', 'T9', 'T2', 'Z-1.7000', ('67.0000', '89.0000')),
        ('Line_xyz', 'M5', 'G00 Z15.0000', 'T9', 'T2', 'Z-1.7000', ('67.0000', '89.0000')),
    )
    for pp_name, stop, z, tool1, tool2, cut, xy in cases:
        __, __, gcode = atc_drill_job(pp_name, {1: 9}, external_xy=True, toolchange_xy='67.0, 89.0')
        assert_in_order(gcode, [stop, z, tool1, cut])
        assert_in_order(gcode.split(tool1, 1)[1].split(cut, 1)[1], [stop, z, tool2])
        assert all(value not in gcode for value in xy), (pp_name, gcode)
    # Milled, external XY: the first change retracts to the start Z, the second to the toolchange Z
    app, job = _job('Geometry', 'ISEL_ICP_CNC', toolchange_xy='67.0,89.0')
    app.options['cncjob_atc'] = app.options['cncjob_atc_external_xy'] = True
    tools = {}
    for row, number in ((1, 9), (2, 3)):
        data = dict(AppDefaults.factory_defaults)
        data.update(tools_mill_ppname_g='ISEL_ICP_CNC', tools_mill_spindlespeed=500, tools_mill_startz=20.0,
                    tools_mill_toolchangexy='67.0,89.0', tools_mill_optimization_type='R', atc_tool_number=number)
        tools[row] = {'data': data, 'tooldia': 0.8 if row == 1 else 1.0,
                      'solid_geometry': [LineString([(0, 0), (2, 1)])]}
    job.tools = tools
    for row, z, tool in ((1, 'FASTABS Z20000', 'GETTOOL 9'), (2, 'FASTABS Z15000', 'GETTOOL 3')):
        code, *_ = job.geometry_tool_gcode_gen(row, tools, (0, 0), (0, 0), 0.001, is_first=row == 1,
                                               is_last=row == 2, toolchange=True)
        assert_in_order(code, ['SPINDLE OFF', z, tool, 'MOVEABS Z-2400'])
        assert '67000' not in code and '89000' not in code, code
    # Unchanged: a non-external ISEL change, ATC off / on without external XY, and the manual and probe posts
    __, __, isel = atc_drill_job('ISEL_ICP_CNC', {1: 9}, toolchange_xy='67.0, 89.0')
    assert_in_order(isel, ['SPINDLE OFF', 'FASTABS Z381000', 'FASTABS X1701800 Y2260600', 'GETTOOL 9'])
    for atc, external_xy in ((False, True), (True, False)):
        __, __, gcode = atc_drill_job('GRBL_11', {1: 9}, atc=atc, external_xy=external_xy, toolchange_xy='67.0, 89.0')
        assert 'G00 X67.0000 Y89.0000' in gcode and ('M0' in gcode.splitlines()) == (not atc), gcode
    __, __, manual = atc_drill_job('GRBL_11_no_M6', {1: 9}, external_xy=True, toolchange_xy='67.0, 89.0')
    assert 'G00 X67.0000 Y89.0000' in manual and manual.splitlines().count('M0') == 2 and 'ATC' not in manual
    __, __, probe = atc_drill_job('Toolchange_Probe_MACH3', {1: 9}, external_xy=True, toolchange_xy='67.0, 89.0')
    assert 'G00 X67.0000 Y89.0000' in probe and 'G31 Z-' in probe and probe.splitlines().count('M0') == 4, probe

def test_dwell_fan_and_laser_power_values():
    # dwell: Marlin S is seconds, P is milliseconds; GRBL P is seconds; no time, no line
    for name, time, expected in (('Marlin', 1.0, 'G4 S1'), ('Marlin', 0.5, 'G4 P500'), ('Repetier', 0.5, 'G4 P500'),
                                 ('GRBL_11', 2, 'G4 P2')):
        pp = PREPROCESSORS[name]
        assert pp.dwell_code(params(dwelltime=time)) == expected, name
        assert pp.dwell_code(params(dwelltime=0)) == ''
    # the fan speed is clamped to 0..255
    cases = [
        ('Repetier', 'spindle_code', dict(spindlespeed=12000), 'M106 S255'),
        ('Repetier', 'spindle_code', dict(spindlespeed=127.6), 'M106 S128'),
        ('Marlin_laser_FAN_pin', 'down_code', dict(spindlespeed=12000), 'M106 S255'),
        ('Marlin_laser_FAN_pin', 'lift_code', dict(laser_min_power=10), 'M106 S10 ;laser OFF'),
        ('Marlin_laser_FAN_pin', 'lift_code', dict(laser_min_power=300), 'M106 S255 ;laser OFF'),
    ]
    for name, method, kw, expected in cases:
        assert expected in getattr(PREPROCESSORS[name], method)(params(**kw)), (name, expected)
    # no speed must not fire the laser at full power
    for spindlespeed in (None, 0):
        assert PREPROCESSORS['default_laser'].spindle_code(params(spindlespeed=spindlespeed)) == 'M3 S0'
    assert PREPROCESSORS['default_laser'].down_code(params(spindlespeed=500)) == 'M3 S500'

def test_no_preprocessor_swallows_an_exception():
    # every preprocessor and every method the CNCjob calls: a variant per value that takes another branch
    swallowed = []
    variants = (
        # the factory default of the end position (Milling and Drilling preferences) is None
        dict(end_xy=None),
        dict(end_xy=[0.0, 0.0], startz=3.0, use_ui=True, multidepth=True, z_depthpercut=0.5),
        dict(end_xy=[0.0, 0.0], xy_toolchange=None, spindlespeed=None, oldx=None, oldy=None, units='IN'),
    )
    for pp_name in GENERAL:
        pp = PREPROCESSORS[pp_name]
        for kind in ('Geometry', 'Excellon'):
            for variant in variants:
                variant = dict(variant)
                app, job = _job(kind, pp_name, end_xy=variant.pop('end_xy'))
                job.tools[1]['data'] = dict(DRILL_DATA)
                job.x, job.y, job.oldx, job.oldy, job.use_ui = 5.0, 6.0, 5.0, 6.0, False
                job.laser_on_code, job.laser_min_power = 'M03', 0.0
                for key, value in variant.items():
                    setattr(job, key, value)
                for method in METHODS:
                    job.doformat2(getattr(pp, method))
                    if _exceptions(app):
                        swallowed.append((pp_name, kind, variant, method, str(_exceptions(app)[0])[-300:]))
                        app.log.error.reset_mock()

    assert swallowed == [], '\n'.join('%s %s %s %s: %s' % (s[0], s[1], s[2], s[3], s[4][-160:]) for s in swallowed)

def test_preprocessor_error_is_told_to_the_user_once_and_empty_methods_write_no_line():
    app, job = _job('Geometry', 'default')

    def broken(p):
        raise KeyError('missing')

    # the line is not dropped from the G-code: the job fails with the preprocessor method in the message
    with pytest.raises(RuntimeError, match=r"G-code is missing: .*broken - 'missing'"):
        job.doformat(broken)
    # a solder paste job keeps the error of the preprocessor
    job.pp_solderpaste_name = 'Paste_1'
    with pytest.raises(KeyError):
        job.doformat(broken)
    # the tool change of a laser preprocessor returns '': no empty line in the G-code
    assert job.doformat(lambda p: '') == ''

def test_bed_skew_with_a_zero_bed_size_fails_the_job():
    # the skew divided by the bed size 0 in every position: these lines were dropped and the job was made without its
    # X-Y moves (the laser went on and off at one spot)
    app, job = _job('Geometry', 'GRBL_laser')
    job._bed_skew_x, job._bed_limit_y = 0.5, 0
    data = dict(AppDefaults.factory_defaults)
    data.update(tools_mill_ppname_g='GRBL_laser', tools_mill_tooldia=0.1, tools_mill_spindlespeed=500,
                tools_mill_optimization_type='R')
    tools = {1: {'data': data, 'tooldia': 0.1, 'solid_geometry': [LineString([(0, 0), (2, 1)])]}}

    with pytest.raises(RuntimeError, match=r'GRBL_laser\.rapid_code - Bed-skew correction needs a non-zero bed size'):
        job.geometry_tool_gcode_gen(1, tools, (0, 0), (0, 0), 0.001)

def test_extra_cut_of_a_multi_pass_is_made_at_the_pass_depth():
    from shapely.geometry import LinearRing

    app, job = _job('Geometry', 'Line_xyz')
    job.x, job.y, job.oldx, job.oldy, job.area_exclusion = 0.0, 0.0, 0.0, 0.0, False
    job.z_feedrate, job.feedrate, job.feedrate_rapid = 60.0, 100.0, 1500.0
    job._bed_offset_x = job._bed_offset_y = job._bed_skew_x = job._bed_skew_y = 0.0
    job._bed_limit_x = job._bed_limit_y = 100.0
    ring = LinearRing([(0, 0), (10, 0), (10, 10), (0, 10)])

    gcode = job.linear2gcode_extra(ring, 0.8, 0.0, z_cut=-0.5, up=False, old_point=(0, 0))

    cut_depths = set(re.findall(r'^G01 X\S+ Y\S+ Z(\S+)$', gcode, re.M))
    assert cut_depths == {'-0.5000'}, gcode

@pytest.mark.parametrize('end_xy', [None])
def test_line_xyz_writes_its_start_block(end_xy):
    app, job = _job('Geometry', 'Line_xyz', end_xy=end_xy)

    code = job.doformat2(appPreProcessor.preprocessors['Line_xyz'].start_code)

    assert _exceptions(app) == []
    assert 'G21' in code and 'G90' in code and 'G94' in code
    if end_xy is None:
        assert '(X,Y End: None mm)' in code
    else:
        assert '(X,Y End: 3.0000, 4.0000 mm)' in code


# ==============================================================================================================
# test_preprocessor_end_move: The final X-Y move to the end position must not be made below the Travel Z.
# ==============================================================================================================

PREPROCESSORS_preprocessor_end_move = ['Berta_CNC', 'Check_points', 'default', 'Default_no_M6', 'GRBL_11', 'GRBL_11_no_M6', 'GRBL_laser_z',
                 'ISEL_CNC', 'Line_xyz', 'Marlin', 'Marlin_laser_z', 'NCCAD9', 'Repetier', 'Toolchange_Manual',
                 'Toolchange_Probe_MACH3']

TRAVEL_Z = 2.0

LAST_POINT = (3.0, 4.0)     # where the job ends, at the Travel Z

END_XY = (10.0, 20.0)

def preprocessor(name):
    return getattr(importlib.import_module('preprocessors.' + name), name)()

def params_preprocessor_end_move(z_end, z_move=TRAVEL_Z, xy_end=END_XY, x=LAST_POINT[0], y=LAST_POINT[1]):
    # camlib calls end_code() with x, y = the last point (Geometry) or 0, 0 (Excellon)
    return AttrDict(z_end=z_end, z_move=z_move, xy_end=xy_end, x=x, y=y, fr_decimals=4, coords_decimals=4,
                    feedrate_rapid=1500.0, _bed_offset_x=0.0, _bed_offset_y=0.0, _bed_skew_x=0.0, _bed_skew_y=0.0,
                    _bed_limit_x=100.0, _bed_limit_y=100.0)

def rapid_moves(gcode, start):
    """The rapid moves of the G-code as (from, to) points (x, y, z), starting at the start point."""
    moves = []
    pos = start
    for line in gcode.splitlines():
        if not re.match(r'G0?0\s', line):
            continue
        axes = dict(re.findall(r'([XYZ])(-?\d+(?:\.\d+)?)', line))
        new = tuple(float(axes[a]) if a in axes else pos[i] for i, a in enumerate('XYZ'))
        moves.append((pos, new))
        pos = new
    return moves

@pytest.mark.parametrize('name', PREPROCESSORS_preprocessor_end_move[::5] + ['Buildbotics', 'Fanuc', 'Haas', 'Sinumerik', 'TinyG', 'FluidNC',
                                                      'LinuxCNC', 'Mach3', 'Mach4', 'PlanetCNC', 'UCCNC',
                                                      'Heidenhain_ISO'])
def test_end_xy_move_is_not_made_below_the_travel_z(name):
    gcode = preprocessor(name).end_code(params_preprocessor_end_move(z_end=0.5))
    moves = rapid_moves(gcode, LAST_POINT + (TRAVEL_Z,))

    xy_moves = [(a, b) for a, b in moves if a[:2] != b[:2]]
    assert xy_moves, gcode
    for a, b in xy_moves:
        assert min(a[2], b[2]) >= TRAVEL_Z, '%s: X-Y move from %s to %s\n%s' % (name, a, b, gcode)
    # parked at the end position and at End Z
    assert moves[-1][1] == END_XY + (0.5,), gcode

# the 29 posts that write a milling move (the laser, hpgl, Check_points and Paste posts write none)
HELICAL_POSTS = {'Berta_CNC', 'Buildbotics', 'Default_no_M6', 'Fanuc', 'FluidNC', 'GRBL_11', 'GRBL_11_no_M6', 'Haas',
                 'Heidenhain_ISO', 'ISEL_CNC', 'ISEL_ICP_CNC', 'Line_xyz', 'LinuxCNC', 'Mach3', 'Mach4', 'Marlin',
                 'NCCAD9', 'PlanetCNC', 'Repetier', 'Roland_MDX_20', 'Roland_MDX_540', 'Sinumerik', 'TinyG',
                 'Toolchange_Manual', 'Toolchange_Probe_MACH3', 'UCCNC', 'default', 'grblHAL', 'grblHAL_no_M6'}


def test_helical_milling_posts_declare_one_coordinated_xyz_move():
    # the capability is opt-in: every post that writes a linear move declares it (also the ones with their own text:
    # Roland RML, ISEL, Heidenhain, Repetier, NCCAD9), laser, plotter and check posts do not; one Z word in each move
    p = params(x=1.0, y=2.0, z_cut=-1.5)
    moves = {name: PREPROCESSORS[name].linear_xyz_code(p) for name in GENERAL}
    assert {name for name, text in moves.items() if text is not None} == HELICAL_POSTS
    for name in HELICAL_POSTS:
        assert len(re.findall(r'(?<![A-Za-z])Z', moves[name])) == 1, (name, moves[name])
    plain, with_feed = 'G01 X1.0000 Y2.0000 Z-1.5000', 'G01 X1.0000 Y2.0000 F100.00 Z-1.5000'
    assert moves['default'] == moves['Mach3'] == moves['ISEL_CNC'] == plain
    assert moves['GRBL_11'] == moves['Fanuc'] == moves['grblHAL'] == with_feed
    assert moves['Marlin'] == 'G1 X1.0000 Y2.0000 F100.00 Z-1.5000'
    assert moves['Roland_MDX_20'] == 'Z40,80,-60;' and moves['Roland_MDX_540'] == 'Z100,200,-150;'
    assert moves['ISEL_ICP_CNC'] == 'MOVEABS X1000 Y2000 Z-1500'


def test_fanuc_spindle_word_is_the_rounded_speed_and_none_without_a_speed():
    # Haas and Sinumerik inherit it
    for name in ('Fanuc', 'Haas', 'Sinumerik'):
        post = PREPROCESSORS[name]
        assert post.spindle_code(params(spindlespeed=10000.0, spindledir='CW')) == 'M03 S10000'
        assert post.spindle_code(params(spindlespeed=1000.6, spindledir='CCW')) == 'M04 S1001'
        assert post.spindle_code(params(spindlespeed=0, spindledir='CW')) == 'M03'


def test_nccad9_feed_is_a_tenth_of_mm_per_second_and_a_units_change_keeps_each_line_its_own_feed():
    post = PREPROCESSORS['NCCAD9']
    assert post.inline_feedrate_code(params(units='MM', feedrate=600.0)) == 'F100.0'
    assert post.inline_feedrate_code(params(units='IN', feedrate=23.622047)) == 'F100.0'
    # F words that a user types: .5, 100., 50.0, lower case, a space after the F; the comment is not a program word
    text = 'G01 X1 F.5\nG01 X2 F100.\nG01 X3 F50.0\nG01 X4 f7 ;F9 stay\nG01 X5 F 12\nG01 X6 F3 Y1 F4\n'
    expected = [[0.5], [100.0], [50.0], [7.0], [12.0], [3.0, 4.0]]

    def feeds(gcode):
        return [[float(w) for w in re.findall(r'(?<![A-Za-z])[Ff]\s*(-?[\d.]+)', line.partition(';')[0])]
                for line in gcode.splitlines()]
    inch = post.convert_text_units(text, 1 / 25.4, 'IN', 4, 2)
    back = post.convert_text_units(inch, 25.4, 'MM', 4, 2)
    assert feeds(inch) == feeds(back) == expected
    assert ';F9 stay' in inch and ';F9 stay' in back


def test_line_xyz_without_end_position_goes_down_at_the_end():
    # Excellon jobs call end_code() with x=0, y=0, so Line_xyz moves to X0 Y0 at the end
    gcode = preprocessor('Line_xyz').end_code(params_preprocessor_end_move(z_end=0.5, xy_end=None, x=0.0, y=0.0))
    assert gcode == 'G00 X0.0000 Y0.0000 Z2.0000\nG00 X0.0000 Y0.0000 Z0.5000'


# ==============================================================================================================
# test_preprocessor_loading: appPreProcessor.load_preprocessors() finds the preprocessors that come with the application next to
# ==============================================================================================================

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def write_user_preprocessor(folder, name, source=None, mark=None):
    """Writes <folder>/<name>.py. Without source: a class <name> whose methods return the module level name MARK."""
    os.makedirs(folder, exist_ok=True)
    if source is None:
        methods = ''.join("    def %s(self, p):\n        return MARK\n" % m
                          for m in sorted(AppPreProcTools.__abstractmethods__))
        source = "from appPreProcessor import AppPreProcTools\n\nMARK = %r\n\n\nclass %s(AppPreProcTools):\n%s" % (
            mark, name, methods)
    with open(os.path.join(folder, name + '.py'), 'w', encoding='utf-8') as f:
        f.write(source)

def load(app):
    """load_preprocessors() and the load_module() deprecation warnings it emitted."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        result = load_preprocessors(app)
    deprecated = [str(w.message) for w in caught
                  if issubclass(w.category, DeprecationWarning) and 'load_module' in str(w.message)]
    return result, deprecated

@pytest.fixture
def registry():
    """The registry is module wide: start empty, then restore it and remove the preprocessor modules."""
    saved = dict(appPreProcessor.preprocessors)
    saved_modules = set(sys.modules)
    appPreProcessor.preprocessors.clear()
    # another test module imports the built-in preprocessors as a package at collection time: execute the files again
    # so that this test starts with its own registry
    removed_modules = {name: sys.modules.pop(name) for name in list(sys.modules) if name.startswith('preprocessors.')}
    yield appPreProcessor.preprocessors
    appPreProcessor.preprocessors.clear()
    appPreProcessor.preprocessors.update(saved)
    for name in set(sys.modules) - saved_modules:
        if name.startswith(('FlatCAMPostProcessor', 'preprocessors.')):
            del sys.modules[name]
    sys.modules.update(removed_modules)

@pytest.fixture
def app(tmp_path):
    return SimpleNamespace(data_path=str(tmp_path / 'data'), log=MagicMock())

def test_builtin_preprocessors_load_from_another_working_directory(registry, app, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    result, _deprecated = load(app)

    assert {'default', 'GRBL_11', 'Fanuc', 'Haas', 'GRBL_laser', 'Marlin'} <= set(result)
    assert result == appPreProcessor.preprocessors
    # the application reorders its own dict ('default' first): the registry of the process keeps every name
    result.pop('default')
    assert 'default' in appPreProcessor.preprocessors
    result['default'] = appPreProcessor.preprocessors['default']
    app.log.error.assert_not_called()
    assert result['default'].lift_code(SimpleNamespace(z_move=2.0, coords_decimals=4)) == 'G00 Z2.0000'

def test_user_preprocessor_loads_and_a_broken_file_is_logged_without_stopping_the_others(registry, app, monkeypatch):
    monkeypatch.chdir(ROOT)
    folder = os.path.join(app.data_path, 'preprocessors')
    write_user_preprocessor(folder, 'User_A', mark='A')
    write_user_preprocessor(folder, 'Broken', source="raise RuntimeError('broken preprocessor')\n")

    result, _deprecated = load(app)

    assert result['User_A'].start_code(None) == 'A'
    assert 'GRBL_11' in result and 'default' in result
    app.log.error.assert_called_once()
    assert 'broken preprocessor' in app.log.error.call_args.args[0]
    assert 'FlatCAMPostProcessor_Broken' not in sys.modules
