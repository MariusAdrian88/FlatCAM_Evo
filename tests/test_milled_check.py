from types import SimpleNamespace

import pytest
from shapely import Point, Polygon, box, union_all
from shapely.affinity import scale

from appPlugins.ToolMilledCheck.MilledCheckGen import sweep_program
from appPlugins.ToolMilledCheck.MilledCheckJob import prepare_program
from appPlugins.ToolMilledCheck import MilledCheckGen as gen
from appPlugins.ToolMilledCheck import MilledCheckJob as jobs


def test_check_uses_composed_copper_and_keeps_original_inputs_after_source_edits():
    from PyQt6.QtWidgets import QApplication
    from appObjects.GerberObject import GerberObject
    from tests.helpers_objects import make_app

    qapp = QApplication.instance() or QApplication([])
    app = make_app()
    gerber = GerberObject('board', app)
    gerber.parse_lines([
        '%FSLAX24Y24*%', '%MOMM*%', '%ADD10C,2*%', '%ADD11C,1*%',
        '%TO.N,signal*%', 'D10*', 'X10000Y10000D03*', '%TD*%',
        '%LPC*%', 'D11*', 'X10000Y10000D03*', '%LPD*%',
        '%TO.N,*%', 'D10*', 'X40000Y10000D03*', 'M02*',
    ])
    app.options['tools_milledcheck_margin'] = 0
    job = _job('G21\nG0 X1 Y1 Z2\nG1 Z-0.1 F120\nG1 X4')
    snapshot = jobs.make_snapshot(app, gerber, [job], None)
    original = gen.compute(snapshot)
    assert not original.error
    assert not original.remaining.covers(Point(1, 1))
    assert original.remaining.covers(Point(4, 1.5))
    assert not original.remaining.covers(Point(3.5, 1))
    for state in gerber.to_attributes.values():
        state['.N'].clear()
    gerber.tools.clear()
    gerber.solid_geometry = box(0, 0, 1, 1)
    job.source_file = ''
    job.tools[1]['tooldia'] = 5

    queued = gen.compute(snapshot)
    assert not queued.error and queued.remaining.equals(original.remaining)
    assert _kinds(queued) == _kinds(original)
    assert jobs.run_headless(app, gerber, [job]).status == 'error'


def test_publish_remaining_copper_round_trips_and_undoes_in_one_step(tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication
    from appHandlers import appHistory
    from appMain import App
    from appParsers.feature_access import fused_solid
    from tests.helpers_objects import export_gerber_text, reparse_gerber

    qapp = QApplication.instance() or QApplication([])
    app = App(qapp=qapp, headless=True)
    app.options['gerber_exp_units'] = 'MM'
    monkeypatch.setattr(appHistory, 'RECORD_IN_HEADLESS', True)
    publications = []
    app.app_obj.object_created.connect(lambda obj, plot, *_: publications.append((obj, plot)))
    copper = box(0, 0, 5, 5).difference(box(1, 1, 4, 4)).union(box(2, 2, 3, 3))
    assert jobs.make_output(app, gen.CheckResult(error='bad input'), 'checked', False) is None
    assert jobs.make_output(app, gen.CheckResult(remaining=Polygon()), 'checked', False) is None
    obj = jobs.make_output(app, gen.CheckResult(remaining=copper, units='MM'), 'checked', False)
    assert publications == [(obj, False)]
    assert obj.units == 'MM'
    assert obj.obj_options['plot'] is False
    exported = reparse_gerber(app, export_gerber_text(app, obj), tmp_path)
    assert fused_solid(exported).equals(copper)
    assert app.history.undo()
    assert app.collection.get_by_name('checked') is None
    assert not app.history.undo()
    assert app.history.redo()
    assert fused_solid(app.collection.get_by_name('checked')).equals(copper)


def _job(text, tools=None, units='MM', imported=False):
    return SimpleNamespace(kind='cncjob', source_file=text, units=units, gcode_imported=imported,
                           edited_source_file='', coords_decimals=6, gcode_parsed=[],
                           obj_options={'name': 'milling', 'type': 'Geometry'},
                           tools=tools or {1: {'tooldia': 0.2}}, used_tools=[],
                           _app_option=lambda key: None)


def _v_tool():
    return {1: {'data': {'tools_mill_tooldia': 0.2, 'tools_mill_tool_shape': 5,
                         'tools_mill_vtipdia': 0.1, 'tools_mill_vtipangle': 90}}}


def test_program_selection_current_text_and_tool_numbers(subtests):
    job = _job('G21 G90\nG0 X10 Y10 Z2\nG1 Z-0.1 F120\nG1 X12\n'
               'T9 M6\nG0 X20 Y10\nG1 X22\nT7 M6\nG0 X30 Y10\nG1 X32',
               {7: {'tooldia': 0.2}, 9: {'tooldia': 1.0}})
    with subtests.test('implicit first tool and explicit tool changes'):
        result = sweep_program(prepare_program(job), 'MM')
        assert result.swept.covers(Point(11, 10))
        assert not result.swept.covers(Point(11, 10.2))
        assert result.swept.covers(Point(21, 10.4))
        assert not result.swept.covers(Point(31, 10.4))
        assert any('first job tool' in warning for warning in result.warnings)
    with subtests.test('edited path'):
        job.source_file = job.source_file.replace('X30', 'X40').replace('X32', 'X42')
        edited = sweep_program(prepare_program(job), 'MM').swept
        assert edited.covers(Point(41, 10)) and not edited.covers(Point(31, 10))
    with subtests.test('unknown tool'):
        job.source_file = job.source_file.replace('T9', 'T99')
        with pytest.raises(ValueError, match='unknown tool T99'):
            sweep_program(prepare_program(job), 'MM')
    with subtests.test('imported block key differs from machine tool'):
        imported = _job('G21\nT8 M6\nG0 X10 Y20 Z2\nG1 Z-0.1 F120\nG1 X14',
                        {1: {'tool': 8, 'tooldia': 0.8}}, imported=True)
        assert sweep_program(prepare_program(imported), 'MM').swept.covers(Point(12, 20.35))
    with subtests.test('selected programs combine sweeps and retain warnings'):
        copper = box(0, 0, 4, 4)
        low = _cut('G0 X2 Y-1 Z2\nG1 Z-0.1\nG1 Y2')
        high = _cut('G0 X2 Y2 Z2\nG1 Z-0.1\nG1 Y5')
        assert 'open' not in _kinds(_check(copper, program=low))
        result = gen.compute(gen.Snapshot(copper, (), (low, high), 'MM'))
        assert result.error is None and _kinds(result) == ['cut_copper', 'open']
        assert any('first job tool' in warning for warning in result.warnings)


def test_cutter_depth_controls_width_and_certainty(subtests):
    job = _job('G21\nG0 X1 Y5 Z2\nG1 Z-0.05 F120\nG1 X9\n'
               'G0 Z2\nG0 X9 Y8\nG1 Z-0.5\nG1 X7', _v_tool())
    blank = box(1, 4, 9.3, 6)
    copper = box(1, 4, 9.3, 4.8).union(box(1, 5.2, 9.3, 6))
    with subtests.test('deep pass elsewhere does not widen shallow cut'):
        program = prepare_program(job)
        remaining = blank.difference(sweep_program(program, 'MM').swept)
        assert remaining.geom_type == 'Polygon'
        assert remaining.covers(Point(4, 4.5)) and remaining.covers(Point(4, 5.5))
        result = _check(copper, program=program)
        assert result.status == 'verified' and _kinds(result) == ['short']
    with subtests.test('editing the shallow pass to cut deeper splits the bridge'):
        job.source_file = job.source_file.replace('Z-0.05', 'Z-0.5')
        program = prepare_program(job)
        assert blank.difference(sweep_program(program, 'MM').swept).geom_type == 'MultiPolygon'
        assert 'short' not in _kinds(_check(copper, program=program))

    for case, text, tools in (
        ('V ramp', 'G0 X10 Y20 Z2\nG1 Z-0.1 F120\nG1 X14 Z-0.5', _v_tool()),
        ('vertical-plane arc', 'G0 X10 Y20 Z2\nG1 Z-0.1 F120\nG18 G2 X14 I2 K0', _v_tool()),
        ('unknown flat depth', 'G0 X10 Y20\nG1 X14 F120', None),
    ):
        with subtests.test(case):
            result = _check(box(10, 18, 14, 22), program=prepare_program(_job('G21\n' + text, tools)))
            assert result.status == 'approximate' and result.reasons
    with subtests.test('unknown V depth'):
        job = _job('G21\nG0 X10 Y20\nG1 X14 F120', _v_tool())
        with pytest.raises(ValueError, match='unknown cutting depth'):
            sweep_program(prepare_program(job), 'MM')
    with subtests.test('flat ramp is clipped at the surface without approximation'):
        ramp = sweep_program(_cut('G0 X1 Y1 Z1\nG1 X9 Z-1'), 'MM')
        assert ramp.swept.bounds == pytest.approx((4.9, 0.9, 9.1, 1.1))
        assert not ramp.reasons


def test_program_units_are_normalized_but_cannot_change_within_a_program(subtests):
    metric = _job('G21\nG0 X25.4 Y50.8 Z2.54\nG1 Z-0.254 F120\nG1 X50.8',
                  {1: {'tooldia': 0.254}})
    inch = _job('G20\nG0 X1 Y2 Z0.1\nG1 Z-0.01 F5\nG1 X2', {1: {'tooldia': 0.01}}, units='IN')
    with subtests.test('separate metric and inch programs agree away from origin'):
        mm_sweep = sweep_program(prepare_program(metric), 'MM').swept
        in_sweep = sweep_program(prepare_program(inch), 'MM').swept
        assert mm_sweep.symmetric_difference(in_sweep).area < 1e-6
    with subtests.test('unit change within one program is an error'):
        with pytest.raises(ValueError, match='[Uu]nits change'):
            sweep_program(prepare_program(_job(metric.source_file + '\nG20\nG1 X3')), 'MM')


def _cut(move='G0 X20 Y20 Z2\nG1 Z-0.1\nG1 X21', width=0.2):
    return gen.Program('test', 'G21 G90\n' + move, 'MM', (gen.Cutter(1, width),))


def _check(copper, records=(), program=None, units='MM', **params):
    result = gen.compute(gen.Snapshot(copper, records, (program or _cut(),), units,
                                      gen.CheckParams(**params)))
    assert result.error is None, result.error
    return result


def _kinds(result):
    return sorted(v.kind for v in result.violations)


def test_source_evidence_distinguishes_nets_nc_islands_and_erased_labels(subtests):
    with subtests.test('clear splits unlabelled source into two fallback identities'):
        whole = box(0, 0, 10, 4)
        clear = box(4, 0, 6, 4)
        assert not _check(whole).violations
        result = _check(whole.difference(clear), [gen.CopperRecord(solid=whole), gen.CopperRecord(clear=clear)])
        assert result.stats.source_islands == 2 and result.stats.source_area == pytest.approx(32)
        assert result.remaining.equals(whole)
        short, = result.violations
        assert short.kind == 'short' and set(short.identities) == {('island', 0), ('island', 1)}
        assert short.unit == '' and short.value is None and short.x == pytest.approx(5)
        assert (short.marker.x, short.marker.y) == (short.x, short.y)
    with subtests.test('label inside a hole is not copper evidence'):
        hole = box(1, 1, 3, 3)
        ring = box(0, 0, 4, 4).difference(hole)
        result = _check(ring, [gen.CopperRecord(solid=ring, nets=['A']), gen.CopperRecord(solid=hole, nets=['B'])])
        assert not result.violations and result.stats.source_area == pytest.approx(12)

    a, b, c = box(0, 0, 2, 2), box(3, 0, 5, 2), box(6, 0, 8, 2)
    records = [gen.CopperRecord(solid=box(0, 0, 1, 2), nets=['A']),
               gen.CopperRecord(solid=b, nets=['A'])]
    with subtests.test('separate features on the same net'):
        assert not _check(a.union(b), records).violations
    with subtests.test('unlabelled island remains distinct from a real net'):
        result = _check(union_all([a, b, c]), records)
        assert _kinds(result) == ['short']
        assert ('net', 'A') in result.violations[0].identities
        assert any(kind == 'island' for kind, _ in result.violations[0].identities)

    b = box(1, 0, 3, 2)
    nc = [gen.CopperRecord(solid=p, nets=[n]) for p, n in zip((a, b, c), ('', 'N/C', 'N/C'))]
    with subtests.test('touching NC features count as one'):
        assert not _check(a.union(b), nc[:2]).violations
    with subtests.test('separate NC feature can short to the first'):
        assert _kinds(_check(union_all([a, b, c]), nc)) == ['short']
    with subtests.test('original NC contact with a named net is not a short'):
        named = gen.CopperRecord(solid=a, nets=['A'])
        assert not _check(a.union(b), [named, nc[1]]).violations
    with subtests.test('unlabelled bridge joins reserved pads and makes them neutral on a named island'):
        joined = union_all([a, c, box(2, 0, 6, 2)])
        assert not _check(joined, [nc[0], nc[2]]).violations
        assert not _check(joined, [named, nc[2]]).violations
    with subtests.test('three nets on one remainder report each pair once'):
        pads = [box(x, 0, x + 1, 2) for x in (0, 2, 4)]
        records = [gen.CopperRecord(pad, nets=[name]) for pad, name in zip(pads, 'ABC')]
        shorts = _check(union_all(pads), records).violations
        assert len(shorts) == 3
        assert {tuple(name for _, name in v.identities) for v in shorts} == {('A', 'B'), ('A', 'C'), ('B', 'C')}


    copper = box(0, 0, 4, 4)
    a, b = [gen.CopperRecord(solid=copper, nets=[name]) for name in ('A', 'B')]
    with subtests.test('dark overlap retains both labels even with all checks off'):
        disabled = dict(shorts=False, opens=False, cuts=False, necks=False, slivers=False)
        conflict, = _check(copper, [a, b], **disabled).violations
        assert conflict.kind == 'source_conflict' and conflict.unit == ''
        assert set(conflict.identities) == {('net', 'A'), ('net', 'B')}
    with subtests.test('clear erases all earlier dark labels before redraw'):
        nc = gen.CopperRecord(solid=copper, nets=['N/C'])
        assert not _check(copper, [a, nc, gen.CopperRecord(clear=copper), b]).violations
    with subtests.test('original conflict is not a new short after cutting'):
        copper = box(0, 0, 8, 4)
        records = [gen.CopperRecord(solid=box(0, 0, 3, 4), nets=['A']),
                   gen.CopperRecord(solid=box(5, 0, 8, 4), nets=['B'])]
        bypass = _cut('G0 X4 Y-0.5 Z2\nG1 Z-0.1\nG1 Y4.5')
        result = _check(copper, records, bypass, margin=1, cuts=False, necks=False)
        assert _kinds(result) == ['source_conflict'] and result.remaining.geom_type == 'Polygon'
        assert _kinds(_check(copper, records, shorts=False)) == ['source_conflict']
    with subtests.test('removed label cannot short through unlabelled remainder'):
        copper = box(0, 0, 4, 4).union(box(5, 0, 7, 4))
        records = [gen.CopperRecord(solid=box(0, 0, 0.4, 4), nets=['A']),
                   gen.CopperRecord(solid=box(5, 0, 7, 4), nets=['B'])]
        cut = _cut('G0 X0.2 Y-1 Z2\nG1 Z-0.1\nG1 Y5', width=0.6)
        assert not _check(copper, records, cut, cuts=False).violations
    with subtests.test('an A/B design conflict does not hide an A/B machining short elsewhere'):
        left, right = box(6, 0, 7, 4), box(8, 0, 9, 4)
        records = [a, b, gen.CopperRecord(left, nets=['A']), gen.CopperRecord(right, nets=['B'])]
        barrier = _cut('G0 X5 Y-1 Z2\nG1 Z-0.1\nG1 Y5')
        result = _check(union_all([box(0, 0, 4, 4), left, right]), records, barrier)
        assert _kinds(result) == ['short', 'source_conflict']


def test_copper_cut_bypass_open_and_total_removal(subtests):
    copper = box(0, 0, 8, 4)
    cut = _cut('G0 X7.7 Y-0.5 Z2\nG1 Z-0.1\nG1 Y4.5')
    with subtests.test('remaining copper bypasses cut at larger margin'):
        assert _kinds(_check(copper, program=cut, margin=1, necks=False)) == ['cut_copper']
    with subtests.test('cut through original copper opens a connection'):
        result = _check(copper, program=cut, necks=False)
        assert _kinds(result) == ['cut_copper', 'open']
        opening = next(v for v in result.violations if v.kind == 'open')
        assert opening.value == 2 and opening.unit == '' and opening.x == pytest.approx(7.7)
        assert next(v for v in result.violations if v.kind == 'cut_copper').unit == 'mm²'
    with subtests.test('cut tolerance suppresses area warning but not open'):
        assert _kinds(_check(copper, program=cut, cut_tol=0.5, necks=False)) == ['open']
    with subtests.test('cut and open reports can be disabled'):
        assert not _check(copper, program=cut, cuts=False, opens=False, necks=False).violations
    with subtests.test('total removal ignores cut tolerance but honors opens toggle'):
        trace = box(0, 0, 2, 0.1)
        wipe = _cut('G0 X-1 Y0.05 Z2\nG1 Z-0.1\nG1 X3')
        removed, = _check(trace, program=wipe, cut_tol=1).violations
        assert removed.kind == 'copper_removed' and removed.unit == 'mm²'
        assert not _check(trace, program=wipe, cut_tol=1, opens=False).violations
    with subtests.test('sub-epsilon residue is removal, not a neck'):
        copper = box(0, 0, 1, 1)
        wipe = _cut('G0 X-2 Y-0.0000005 Z2\nG1 Z-0.1\nG1 X3', width=2)
        assert _kinds(_check(copper, program=wipe, cuts=False)) == ['copper_removed']


def test_necks_detect_lobes_terminals_and_thin_traces_but_not_right_angles(subtests):
    for case, copper, program, expected in (
        ('design trace', box(0, 0, 10, 0.4), None, 0),
        ('worsened trace at two sites', box(0, 0, 10, 0.4),
         _cut('G0 X2 Y0.45 Z2\nG1 Z-0.1\nG1 X3\nG0 Z2\nG0 X7\nG1 Z-0.1\nG1 X8'), 2),
        ('new necks at two sites', box(0, 0, 10, 2),
         _cut('G0 X2 Y2 Z2\nG1 Z-0.1\nG1 Y1.2\nG0 Z2\nG0 X7 Y2\nG1 Z-0.1\nG1 Y1.2', width=1), 2),
        ('right angle', box(0, 0, 4, 1.5).union(box(0, 0, 1.5, 4)), None, 0),
    ):
        with subtests.test(case):
            result = _check(copper, program=program, min_width=1, cuts=False)
            assert _kinds(result) == ['thin_neck'] * expected
            if expected:
                assert all(v.unit == 'mm' and copper.covers(v.marker) for v in result.violations)
                assert sorted(v.x for v in result.violations) == pytest.approx([2.5, 7.5], abs=0.6)
                inch = _check(scale(copper, 1/25.4, 1/25.4, origin=(0, 0)), program=program,
                              units='IN', min_width=1/25.4, cuts=False)
                assert _kinds(inch) == ['thin_neck'] * expected
                assert all(v.unit == 'in' and v.value == pytest.approx(1/25.4) for v in inch.violations)
            assert not _check(copper, program=program, min_width=1, necks=False, cuts=False).violations


def test_area_thresholds_are_physical_in_both_units(subtests):
    copper = box(0, 0, 4, 3)
    cut = _cut('G0 X-1 Y3.3 Z2\nG1 Z-0.1\nG1 X5', width=0.4)
    with subtests.test('sliver area scales by the square of the length factor'):
        mm = _check(copper, program=cut, margin=0.6, sliver_area=1)
        inch = _check(scale(copper, 1/25.4, 1/25.4, origin=(0, 0)), program=cut,
                      units='IN', margin=0.6/25.4, sliver_area=1/25.4**2)
        assert _kinds(mm) == _kinds(inch) == ['sliver']
        assert (mm.units, inch.units) == ('MM', 'IN')
        assert (mm.violations[0].unit, inch.violations[0].unit) == ('mm²', 'in²')
        assert inch.violations[0].value * 25.4**2 == pytest.approx(mm.violations[0].value)
    with subtests.test('sliver falls outside a lower threshold'):
        assert not _check(copper, program=cut, margin=0.6, sliver_area=0.5).violations
    with subtests.test('sliver reporting can be disabled'):
        assert not _check(copper, program=cut, margin=0.6, sliver_area=1, slivers=False).violations

    copper = box(0, 0, 2, 4).union(box(3, 0, 4, 4))
    program = _cut()
    for units, factor in [('MM', 1), ('IN', 1/25.4)]:
        board = scale(copper, factor, factor, origin=(0, 0))
        a = gen.CopperRecord(solid=box(0, 0, factor, factor), nets=['A'])
        for area, expected in [(0.5e-6, []), (2e-6, ['short'])]:
            with subtests.test('minimum physical area for a net label', units=units, area_mm2=area):
                label = gen.CopperRecord(solid=box(3*factor, 0, 4*factor, area*factor), nets=['B'])
                result = _check(board, [a, label], program, units, min_width=0.1*factor,
                                cut_tol=2*factor, sliver_area=3*factor**2)
                assert _kinds(result) == expected


def test_engine_rejects_invalid_inputs_and_propagates_cancellation():
    copper = box(0, 0, 4, 4)
    for key, value in [('margin', -1), ('cut_tol', float('nan')), ('sliver_area', float('inf')),
                       ('min_width', 0)]:
        assert gen.compute(gen.Snapshot(copper, (), (_cut(),), 'MM', gen.CheckParams(**{key: value}))).error
    for width in (0, float('nan'), float('inf')):
        assert gen.compute(gen.Snapshot(copper, (), (_cut(width=width),), 'MM')).error
    bad = Polygon([(0, 0), (1, 0), (1, float('inf')), (0, 1)])
    for snapshot in (gen.Snapshot(bad, (), (_cut(),), 'MM'), gen.Snapshot(copper, (), (), 'MM'),
                     gen.Snapshot(Polygon(), (), (_cut(),), 'MM'),
                     gen.Snapshot(copper, (), (_cut('G0 X1 Y1 Z2'),), 'MM'),
                     gen.Snapshot(copper, (), (_cut('G0 X0 Y0 Z2\nG1 Z-0.1\nG1 X' + '9'*310),), 'MM'),
                     gen.Snapshot(copper, [gen.CopperRecord(clear=bad)], (_cut(),), 'MM')):
        result = gen.compute(snapshot)
        assert result.error and result.status == 'error' and not result.violations
    with pytest.raises(gen.Cancelled):
        gen.compute(gen.Snapshot(copper, (), (_cut(),), 'MM'), cancelled=lambda: True)


def test_executable_xy_sweeps_clip_to_surface_and_follow_full_circles(subtests):
    prefix = 'G21 G90\nG0 X0 Y0 Z1\nG1 Z-0.1 F100\nG1 X1\n'
    for case, move, tools in (
        ('flat cutter above', 'G0 Z2\nG1 X20 F100', None),
        ('V cutter above', 'G0 Z2\nG1 X20 F100', _v_tool()),
        ('at surface', 'G0 Z0\nG1 X20 Z0 F100', None),
        ('leaving surface', 'G0 Z0\nG1 X20 Z2 F100', None),
        ('reaching surface', 'G0 Z2\nG1 X20 Z0 F100', None),
    ):
        with subtests.test(case):
            result = sweep_program(prepare_program(_job(prefix + move, tools)), 'MM')
            assert result.status == 'verified'
            assert result.swept.covers(Point(0.5, 0))
            assert not result.swept.covers(Point(10, 0))
    with subtests.test('crossing ramp'):
        result = sweep_program(_cut('G0 X0 Y0 Z1\nG1 X10 Z-1 F100'), 'MM')
        assert result.swept.covers(Point(8, 0))
        assert not result.swept.covers(Point(2, 0))
    with subtests.test('center-offset circles in both directions in one program'):
        program = _cut('(Type: G-code from Geometry)\nG17\nG0 X0 Y0 Z1\nG1 Z-0.1 F100\nG2 I1 J0\nG1 X-2 Y0\n'
                       'G0 X4 Y0 Z1\nG1 Z-0.1 F100\nG3 I1 J0\nM30')
        result = sweep_program(program, 'MM')
        assert result.status == 'verified'
        for center in (Point(1, 0), Point(5, 0)):
            assert result.swept.covers(center.buffer(1, quad_segs=16).boundary), center
            assert not result.swept.covers(center), center


@pytest.fixture
def milled_panel(monkeypatch):
    from PyQt6.QtWidgets import QApplication
    from appCommon.SourceProvenance import ensure_object_uid
    from appMain import App
    from appPlugins.ToolMilledCheck.MilledCheck import ToolMilledCheck

    qapp = QApplication.instance() or QApplication([])
    app = App(qapp=qapp, headless=True)
    # Use real project objects, but drive the worker queue deterministically.
    app.options['tools_milledcheck_margin'] = 1.0
    app.options['tools_milledcheck_shorts'] = True
    queue = []
    monkeypatch.setattr(app, 'worker_task', SimpleNamespace(emit=queue.append))

    def copper(obj, _app):
        a, b, c = box(0, 0, 2, 2), box(3, 0, 5, 2), box(6, 0, 8, 2)
        obj.solid_geometry = union_all([a, b, c])
        obj.to_attributes = {1: {'.N': ['A']}}
        obj.tools = {10: {'geometry': [{'solid': box(0, 0, 1, 2), 'to': 1},
                                       {'solid': b, 'to': 1}]}}

    def program(obj, _app):
        data = _job('G21 G90\nG0 X20 Y20 Z2\nG1 Z-0.1 F120\nG1 X21')
        obj.source_file = data.source_file
        obj.tools = {1: {'tooldia': .2, 'data': {}, 'gcode': data.source_file, 'gcode_parsed': []}}
        obj.obj_options.update({'type': 'Geometry', 'source_uid': board.obj_options['object_uid']})

    board = app.app_obj.new_object('gerber', 'board', copper, plot=False)
    ensure_object_uid(board)
    job = app.app_obj.new_object('cncjob', 'job', program, plot=False)
    tool = ToolMilledCheck(app)
    tool.run(cncjob=job)

    def finish(before_delivery=lambda: None):
        assert queue, tool.ui.summary_label.text()
        task = queue.pop(0)
        task['fcn'](*task['params'])
        before_delivery()
        qapp.processEvents()

    yield app, tool, board, job, finish
    tool.uninstall()


def test_milled_panel_reports_and_publishes_current_results(milled_panel, monkeypatch, subtests):
    app, tool, board, job, finish = milled_panel
    with subtests.test('unknown depth is not reported as clean'), monkeypatch.context() as patch:
        patch.setattr(job, 'source_file', 'G21 G90\nG0 X20 Y20\nG1 X21 F120')
        tool.ui.check_button.click()
        finish()
        summary = tool.ui.summary_label.text()
        assert 'approximate: shorts can be hidden' in summary
        assert 'No conflicts' not in summary
    with subtests.test('short shown in table and findings and remaining copper created'):
        tool.run(toggle=False, cncjob=job)
        tool.ui.check_button.click()
        finish()
        table = tool.ui.results_table
        assert table.rowCount() == 1
        assert table.item(0, 1).text() == 'Short'
        assert 'A' in table.item(0, 2).text()
        table.cellClicked.emit(0, 1)  # NullCanvas has no marker collection.
        tool.ui.clear_button.click()
        tool.ui.make_button.click()
        findings = app.collection.get_by_name('board_findings')
        assert findings.obj_options['plot'] is True
        assert 0 < findings.solid_geometry.area < board.solid_geometry.area
        tool.ui.remaining_button.click()
        output = app.collection.get_by_name('board_milled')
        assert output.obj_options['plot'] is True
        xmin, ymin, xmax, ymax = board.solid_geometry.bounds
        assert output.solid_geometry.equals(box(xmin - 1, ymin - 1, xmax + 1, ymax + 1))


def test_milled_panel_retires_stale_results(milled_panel, monkeypatch, subtests):
    from appEditors.appGCodeEditor import AppGCodeEditor

    app, tool, board, job, finish = milled_panel
    scene = object()
    overlays = []

    class Overlay:
        parent = scene
        enabled = True

        def __init__(self):
            self.shapes = []
            overlays.append(self)

        def add(self, shape, **kwargs):
            self.shapes.append(shape)

        def clear(self, **kwargs):
            self.shapes.clear()

        def redraw(self):
            pass

    monkeypatch.setattr(type(app.plotcanvas), 'new_shape_collection', lambda self, **kwargs: Overlay())
    for case in ('Gerber deselected', 'panel closed and reopened', 'same-name program edit before delivery',
                 'silent copper metadata edit before publication', 'job deleted before worker delivery'):
        with subtests.test(case), monkeypatch.context() as patch:
            tool.run(toggle=False, cncjob=job)
            tool.ui.check_button.click()
            if case == 'job deleted before worker delivery':
                finish(lambda: app.collection.delete_by_name('job', select_project=False, autohide=False))
            elif case == 'same-name program edit before delivery':
                editor = SimpleNamespace(
                    app=app, gcode_obj=job, deactivate=lambda: None,
                    ui=SimpleNamespace(name_entry=SimpleNamespace(get_value=lambda: 'job'),
                                       gcode_editor_tab=SimpleNamespace(
                                           code_editor=SimpleNamespace(toPlainText=lambda: job.source_file + '\nG1 X22'),
                                           buttonSave=SimpleNamespace(setStyleSheet=lambda _: None, setIcon=lambda _: None))))
                patch.setattr(job, 'source_file', job.source_file)
                patch.setattr(job, 'edited_source_file', job.edited_source_file)
                finish(lambda: AppGCodeEditor.update_fcgcode(editor, job))
            else:
                finish()
                assert tool.ui.make_button.isEnabled()
                assert overlays and overlays[-1].shapes
                if case == 'Gerber deselected':
                    tool.ui.gerber_combo.setCurrentIndex(-1)
                elif case == 'silent copper metadata edit before publication':
                    patch.setitem(board.to_attributes[1], '.N', ['B'])
                    tool.ui.make_button.click()
                else:
                    outgoing = overlays[-1]
                    assert outgoing.parent is scene
                    tool.run()  # Close via the plugin toggle.
                    assert not outgoing.shapes and outgoing.parent is None
                    tool.run(toggle=False, cncjob=job)
            assert tool.ui.results_table.rowCount() == 0
            assert not tool.ui.make_button.isEnabled()
            assert all(not overlay.shapes and overlay.parent is None for overlay in overlays)
            tool.ui.make_button.click()
            assert app.collection.get_by_name('board_milled') is None


def test_milled_check_entry_points_and_job_preselection(milled_panel, monkeypatch, subtests):
    from appCommon.SourceProvenance import ensure_object_uid
    from appGUI.ObjectUI import CNCObjectUI

    app, _, board, job, _ = milled_panel
    tool = app.milled_check_tool
    with subtests.test('Plugins -> Analysis menu opens the panel'):
        action, = [action for action in app.ui.menu_plugins_analysis.actions()
                   if action.text().split('\t', 1)[0] == 'Milled Check']
        action.trigger()
        notebook = app.ui.notebook
        assert notebook.tabText(notebook.currentIndex()) == 'Milled Check'

    ui = CNCObjectUI(app=app)
    for operation in ('isolation', 'ncc', 'paint', 'mixed_clearing'):
        with subtests.test('clearing job offers Milled Check', operation=operation):
            job.obj_options['source_operation'] = operation
            job.set_ui(ui)
            assert not ui.milled_check_button.isHidden()

    job.obj_options.pop('source_operation')
    for case, kind, imported, old in (
        ('ordinary geometry', 'Geometry', False, False),
        ('imported G-code', 'Geometry', True, False),
        ('drill job', 'Excellon', False, False),
        ('legacy project job', 'Geometry', False, True),
    ):
        with subtests.test(case), monkeypatch.context() as patch:
            patch.setitem(job.obj_options, 'type', kind)
            patch.setattr(job, 'gcode_imported', imported)
            patch.setattr(job, 'is_loaded_from_project', old)
            job.set_ui(ui)
            assert ui.milled_check_button.isHidden()
    job.obj_options.update(source_operation='isolation', source_name='original name')

    def sibling_init(obj, _app):
        obj.obj_options.update(type='Geometry', source_operation='ncc',
                               source_uid=board.obj_options['object_uid'])

    sibling = app.app_obj.new_object('cncjob', 'sibling', sibling_init, plot=False)
    def geometry_init(obj, _app):
        obj.tools[1]['solid_geometry'] = [box(0, 0, 1, 1)]

    geometry = app.app_obj.new_object('geometry', 'paint source', geometry_init, plot=False)
    with subtests.test('linked Gerber and sibling job are selected'):
        job.set_ui(ui)
        ui.milled_check_button.click()
        gerber, selected = tool._selection()
        assert gerber is board
        assert selected == (job, sibling)

    with subtests.test('geometry source requires manual Gerber selection'):
        job.obj_options.update(source_operation='paint', source_uid=ensure_object_uid(geometry))
        job.set_ui(CNCObjectUI(app=app))
        job.ui.milled_check_button.click()
        assert tool._selection() == (None, (job,))
        assert tool.ui.hint_label.text() == 'Select the Gerber of this job'


@pytest.fixture
def milled_tcl():
    from PyQt6.QtWidgets import QApplication
    from appMain import App

    qapp = QApplication.instance() or QApplication([])
    app = App(qapp=qapp, headless=True)
    app.app_units = 'MM'
    app.options.update(tools_milledcheck_margin=1.0, tools_milledcheck_shorts=True)

    def copper(obj, _app):
        a, b = box(0, 0, 2, 2), box(3, 0, 5, 2)
        obj.solid_geometry = union_all([a, b])
        obj.to_attributes = {1: {'.N': ['VCC']}, 2: {'.N': ['GND']}}
        obj.tools = {10: {'geometry': [{'solid': a, 'to': 1}, {'solid': b, 'to': 2}]}}

    def program(obj, _app):
        obj.source_file = 'G21 G90\nG0 X20 Y20 Z2\nG1 Z-0.1 F120\nG1 X21'
        obj.tools = {1: {'tooldia': .2, 'data': {}, 'gcode': obj.source_file, 'gcode_parsed': []}}
        obj.obj_options['type'] = 'Geometry'

    app.app_obj.new_object('gerber', 'board', copper, plot=False)
    job = app.app_obj.new_object('cncjob', 'mill job', program, plot=False)
    return app, job, app.shell.tcl.eval


def test_milled_tcl_reports_checks_and_publishes_only_requested_output(milled_tcl, tmp_path, monkeypatch, subtests):
    from appCommon.machine_profile.profile import MachineProfile, save_profile
    from appHandlers import appHistory

    app, job, evaluate = milled_tcl
    monkeypatch.setattr(appHistory, 'RECORD_IN_HEADLESS', True)
    publications = []
    app.app_obj.object_created.connect(lambda obj, plot, *_: publications.append((obj, plot)))
    command = 'milledcheck board -cncjobs {mill job}'
    with subtests.test('report only, with named nets and coordinate units'):
        report = evaluate(command)
        assert 'short=1' in report
        short, = [line for line in report.splitlines() if line.startswith('short at ')]
        assert 'mm' in short and 'VCC' in short and 'GND' in short
        assert not publications
        assert 'short=0' in evaluate(command + ' -shorts Off')

    with subtests.test('requested Gerber is unplotted and takes one undo'):
        evaluate(command + ' -outname checked')
        output = app.collection.get_by_name('checked')
        assert publications == [(output, False)]
        assert output.kind == 'gerber' and output.units == 'MM' and not output.obj_options['plot']
        assert output.solid_geometry.equals(box(-1, -1, 6, 3))
        assert app.history.undo()
        assert app.collection.get_by_name('checked') is None
        assert not app.history.undo()

    for case, arguments, message in (
        ('zero width', '-cncjobs {mill job} -min_width 0', 'min_width'),
        ('no jobs', '-cncjobs {}', 'at least one'),
        ('wrong object kind', '-cncjobs board', 'CNCJob'),
        ('missing job', '-cncjobs missing', 'missing'),
        ('invalid profile answer', '-cncjobs {mill job} -uncorrected true', '-uncorrected must be 0 or 1'),
    ):
        with subtests.test('invalid command', case=case):
            assert evaluate('catch {milledcheck board ' + arguments + ' -outname invalid} message') == '1'
            assert message in evaluate('set message')
            assert app.collection.get_by_name('invalid') is None
    save_profile(MachineProfile(name='bench', bed_x=500, bed_y=500, z_travel=40,
                                work_offset=(0.0, 0.0, -10.0),
                                calibration={'enabled': True, 'matrix': [[1, 0.01], [0, 1]]}), str(tmp_path))
    with monkeypatch.context() as profile:
        profile.setattr(job, '_app_option', {'global_machine_profile': 'bench',
                                              'global_machine_profiles_folder': str(tmp_path)}.get)
        with subtests.test('profile requires an explicit answer'):
            assert evaluate('catch {' + command + ' -outname missing_answer} message') == '1'
            assert 'specify -uncorrected 0 or 1' in evaluate('set message')
            assert app.collection.get_by_name('missing_answer') is None
        with subtests.test('profile answer changes where copper is removed'):
            profile.setattr(job, 'source_file', 'G21 G90\nG0 X0.5 Y1 Z2\nG1 Z-0.1 F120\nG1 X1.5')
            for answer, name in ((0, 'as_written'), (1, 'calibrated')):
                assert 'short=1' in evaluate(f'{command} -uncorrected {answer} -outname {name}')
            for name, covered in (('as_written', False), ('calibrated', True)):
                output = app.collection.get_by_name(name)
                assert output.solid_geometry.covers(Point(0.405, 1)) == covered
                assert not output.obj_options['plot']
        with subtests.test('corrected program leaves the bed'):
            profile.setattr(job, 'source_file', 'G21 G90\nG0 X20 Y20 Z2\nG1 Z-0.1\nG1 X600')
            assert evaluate('catch {' + command + ' -uncorrected 1} message') == '1'
            assert 'leaves the bed' in evaluate('set message')

    with subtests.test('zero shorts with unknown depth is not a clean pass'), monkeypatch.context() as patch:
        patch.setattr(job, 'source_file', 'G21 G90\nG0 X2.5 Y-2\nG1 Y4 F120')
        report = evaluate(command + ' -margin 0')
        assert 'short=0' in report
        assert 'approximate: shorts can be hidden' in report
        assert 'unknown cutting depth' in report
        assert 'clean' not in report.lower()
