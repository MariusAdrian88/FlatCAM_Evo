"""Copper-level behavior of the Gerber teardrop generator."""

import builtins
import importlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from shapely.affinity import rotate
from shapely.geometry import LineString, Point, box
from shapely.ops import unary_union

from appPlugins.ToolTeardrops import TeardropsGen
from appPlugins.ToolTeardrops.TeardropsDetection import Feature, buried_track_keys, features
from camlib import ApertureMacro, deepcopy_keep_geometry


def settings(**overrides):
    values = dict(
        via=False, smd=False, tracks=False, junction=False,
        via_length=30, via_width=70, smd_length=100, smd_width=200,
        tracks_length=100, junction_length=300, junction_height=100,
        fallback='auto',
    )
    values.update(overrides)
    return values


def board(pads=(), traces=(), pours=()):
    """Use normal Gerber flashes, stroked apertures, and region copper."""
    tools = {}
    for diameter, center in pads:
        tools[len(tools) + 10] = dict(
            type='C', size=diameter,
            geometry=[dict(follow=Point(center), solid=Point(center).buffer(diameter / 2))],
        )
    for width, coordinates in traces:
        line = LineString(coordinates)
        tools[len(tools) + 10] = dict(
            type='C', size=width,
            geometry=[dict(follow=line, solid=line.buffer(width / 2))],
        )
    if pours:
        tools[0] = dict(type='REG', size=0, geometry=[dict(solid=pour) for pour in pours])
    copper = unary_union([geo['solid'] for tool in tools.values() for geo in tool['geometry']])
    return tools, [copper]


def copper(result):
    return unary_union(result.solid_geometry)


def generate(pads=(), traces=(), pours=(), drills=None, **options):
    tools, solids = board(pads, traces, pours)
    return TeardropsGen.generate(tools, solids, drills, settings(**options)), unary_union(solids)


def polygon_parts(geometry):
    if geometry.is_empty:
        return []
    if geometry.geom_type == 'Polygon':
        return [geometry]
    if geometry.geom_type in ('MultiPolygon', 'GeometryCollection'):
        return [part for geom in geometry.geoms for part in polygon_parts(geom)]
    return []


def assert_clean(result, before):
    after = copper(result)
    assert result.generated > 0
    assert not result.conflicts
    assert before.difference(after).area < 1e-8
    assert after.is_valid
    parts = polygon_parts(after)
    assert len(parts) == 1
    for part in parts:
        assert part.is_valid and part.exterior.is_simple and part.area > 1e-9
        coords = list(part.exterior.coords)
        assert all(first != second for first, second in zip(coords, coords[1:]))


def assert_concave_tangent_geometry(after, before, sign, tip, min_sag=5e-4, bounds=None):
    assert after.boundary.distance(Point(tip)) < 1e-6
    points = []
    for x, y in polygon_parts(after)[0].exterior.coords[:-1]:
        if sign * y <= 0 or x >= tip[0] - 1e-9:
            continue
        if bounds is not None and not (bounds[0] <= x <= bounds[2]
                                       and bounds[1] <= sign * y <= bounds[3]):
            continue
        if before.distance(Point(x, y)) > 1e-6:
            points.append((x, sign * y))
    points = sorted(set(points))
    assert len(points) >= 3
    (x0, y0), (x1, y1) = points[0], points[-1]
    assert x1 > x0
    deviations = [y0 + (y1 - y0) * (x - x0) / (x1 - x0) - y
                  for x, y in points[1:-1]]
    assert max(deviations) > min_sag
    assert min(deviations) > -1e-6
    last_x, last_y = points[-1]
    assert tip[0] - last_x > 1e-6
    assert abs((last_y - sign * tip[1]) / (tip[0] - last_x)) < 0.2


def assert_concave_tangent(result, before, sign, tip, min_sag=5e-4):
    assert_concave_tangent_geometry(copper(result), before, sign, tip, min_sag)


def rectangle_board(width, height, center, trace_width, coordinates):
    x, y = center
    pad = box(x - width / 2, y - height / 2, x + width / 2, y + height / 2)
    line = LineString(coordinates)
    tools = {
        10: dict(type='R', width=width, height=height,
                 geometry=[dict(follow=Point(center), solid=pad)]),
        11: dict(type='C', size=trace_width,
                 geometry=[dict(follow=line, solid=line.buffer(trace_width / 2))]),
    }
    return tools, [unary_union([pad, line.buffer(trace_width / 2)])]


@pytest.mark.parametrize(
    'drills,fallback,enabled,expected',
    [
        ([Point(0, 0)], 'auto', 'via', True),
        ([Point(0, 0)], 'auto', 'smd', False),
        ([], 'auto', 'smd', True),
        ([], 'auto', 'via', False),
        (None, 'via', 'via', True),
        (None, 'smd', 'smd', True),
    ],
)
def test_pad_classification_adds_copper_only_for_enabled_kind(drills, fallback, enabled, expected):
    result, before = generate(
        pads=[(2, (0, 0))], traces=[(.4, [(0, 0), (4, 0)])],
        drills=drills, fallback=fallback, **{enabled: True},
    )
    added = copper(result).difference(before)
    assert (added.area > 1e-6) is expected
    assert (result.generated > 0) is expected
    assert before.difference(copper(result)).area < 1e-8
    assert all(isinstance(point, Point) for point in result.corrections + result.conflicts)


def test_smd_widening_fills_both_sides_of_the_neck():
    result, before = generate(
        pads=[(2, (0, 0))], traces=[(.4, [(0, 0), (4, 0)])], drills=[], smd=True,
    )
    added = copper(result).difference(before)
    assert result.generated > 0
    assert added.intersection(box(0, .2, 2, 1)).area > 1e-5
    assert added.intersection(box(0, -1, 2, -.2)).area > 1e-5
    assert copper(result).covers(Point(3, 0))


def test_curved_rectangular_smd_neck_uses_actual_pad_boundary():
    shapes = []
    for curvature in (20, 50, 80):
        tools, solids = rectangle_board(2, 1, (0, 0), .4, [(0, 0), (4, 0)])
        result = TeardropsGen.generate(
            tools, solids, [], settings(smd=True, curved=True, curvature=curvature))
        before = unary_union(solids)
        assert_clean(result, before)
        for sign in (1, -1):
            assert_concave_tangent(result, before, sign, (1.4, .2 * sign))
        shapes.append(copper(result).difference(before))
    assert max(shapes[0].symmetric_difference(other).area for other in shapes[1:]) > 1e-4


def test_curved_round_pad_neck_is_concave_and_tangent():
    shapes = []
    for curvature in (20, 50, 80):
        result, before = generate(
            pads=[(2, (0, 0))], traces=[(.4, [(0, 0), (4, 0)])],
            drills=[Point(0, 0)], via=True, curved=True, curvature=curvature,
        )
        assert_clean(result, before)
        for sign in (1, -1):
            assert_concave_tangent(result, before, sign, (1.6, .2 * sign))
        shapes.append(copper(result).difference(before))
    assert max(shapes[0].symmetric_difference(other).area for other in shapes[1:]) > 1e-4


def test_isolated_two_pad_trace_adds_copper_at_both_necks():
    result, before = generate(
        pads=[(1.27, (0, 0)), (1.5, (2.54, 0))],
        traces=[(.8128, [(0, 0), (2.54, 0)])], via=True,
    )
    after = copper(result)
    added = after.difference(before)
    assert before.difference(after).area < 1e-8
    assert added.intersection(box(0, -1, 1.27, 1)).area > 1e-6
    assert added.intersection(box(1.27, -1, 2.54, 1)).area > 1e-6
    assert not result.conflicts
    assert not any(before.distance(Point(point)) > 1e-6 for point in after.exterior.coords)
    explicit_linear, _ = generate(
        pads=[(1.27, (0, 0)), (1.5, (2.54, 0))],
        traces=[(.8128, [(0, 0), (2.54, 0)])], via=True, curved=False,
    )
    assert explicit_linear.generated == result.generated
    assert copper(explicit_linear).symmetric_difference(after).area < 1e-8


def test_short_pad_branch_generates_pad_and_junction_teardrops():
    result, before = generate(
        pads=[(1.27, (0, 1.27))],
        traces=[(.8, [(-5, 0), (1.27, 0), (1.27, -2.54)]),
                (.8, [(0, 1.27), (0, 0)])],
        via=True, junction=True,
    )
    after = copper(result)
    assert result.generated == 2
    assert after.difference(before).area > 1e-6
    assert not result.conflicts
    assert before.difference(after).area < 1e-8


def test_contained_track_stub_does_not_mask_valid_pad_teardrop():
    result, before = generate(
        pads=[(2, (0, 0)), (2, (10, 0))],
        traces=[(.4, [(0, 0), (.3, 0)]), (1.6, [(0, 0), (.3, 0)]),
                (.4, [(10, 0), (14, 0)])],
        via=True, smd=True, tracks=True, junction=True,
    )
    added = copper(result).difference(before)
    assert result.generated > 0
    assert not result.conflicts
    assert added.area > 1e-6
    assert added.intersection(Point(0, 0).buffer(2)).area < 1e-8
    assert before.difference(copper(result)).area < 1e-8


def test_buried_track_inside_pad_does_not_create_drop_at_another_pad():
    result, before = generate(
        pads=[(3, (0, 0)), (3, (2.8, 0)), (2, (20, 0))],
        traces=[(.2, [(0, 0), (1.39, 0)]), (.4, [(20, 0), (24, 0)])],
        via=True, smd=True, tracks=True, junction=True,
    )
    added = copper(result).difference(before)
    assert result.generated == 1
    assert not result.conflicts
    assert added.area > 1e-6
    assert added.intersection(box(-1.5, -1, 2.5, 1)).area < 1e-8
    assert before.difference(copper(result)).area < 1e-8


def test_buried_tracks_inside_region_do_not_create_track_or_junction_drops():
    transition = unary_union([box(-.95, -.41, .42, .41), box(.40, -.12, .92, .12)])
    junction = unary_union([box(28.7, -.21, 31.3, .21), box(29.79, 0, 30.21, 1.21)])
    result, before = generate(
        pads=[(2, (10, 0))],
        traces=[
            (.8, [(-.5, 0), (0, 0)]), (.2, [(0, 0), (.8, 0)]),
            (.4, [(29, 0), (30, 0)]), (.4, [(30, 0), (31, 0)]),
            (.4, [(30, 0), (30, 1)]),
            (.4, [(10, 0), (14, 0)]),
        ],
        pours=[unary_union([transition, junction])],
        via=True, smd=True, tracks=True, junction=True,
    )
    added = copper(result).difference(before)
    assert result.generated == 1
    assert not result.conflicts
    assert added.area > 1e-6
    assert added.intersection(box(-1, -1, 1, 1)).area < 1e-8
    assert added.intersection(box(28, -1, 32, 2)).area < 1e-8
    assert before.difference(copper(result)).area < 1e-8


def test_buried_track_keys_checks_full_coverage_and_ignores_region_holes():
    pad = box(0, 0, 2, 2)
    region = box(5, 0, 9, 4).difference(box(6, 1, 8, 3))
    features = [
        Feature(('pad', 0), 'pad', pad, Point(1, 1), 2.0, False),
        Feature(('pour', 0), 'pour', region, None, 0.0),
        Feature(('track', 0), 'track', box(.2, .2, 1.8, 1.8),
                LineString([(.2, 1), (1.8, 1)]), .4),
        Feature(('track', 1), 'track', box(0, .5, 1.5, 1.5),
                LineString([(0, 1), (1.5, 1)]), .4),
        Feature(('track', 2), 'track', box(1, .5, 2.5, 1.5),
                LineString([(1, 1), (2.5, 1)]), .4),
        Feature(('track', 3), 'track', box(5.1, .5, 5.9, 1.5),
                LineString([(5.1, 1), (5.9, 1)]), .4),
        Feature(('track', 4), 'track', box(6.2, 1.2, 7.8, 2.8),
                LineString([(6.2, 2), (7.8, 2)]), .4),
    ]
    assert buried_track_keys(features) == {('track', 0), ('track', 1), ('track', 3)}


def test_features_ignores_edge_noise_but_keeps_anonymous_copper():
    tools, solids = board(pads=[(2, (0, 0))], traces=[(.4, [(0, 0), (4, 0)])])
    anonymous = box(8, 0, 9, 1)
    detected = features(tools, [unary_union(solids).buffer(1e-10).union(anonymous)])
    unknown = [feature for feature in detected if feature.kind == 'unknown']
    assert len(unknown) == 1
    assert unknown[0].solid.equals(anonymous)
    assert {feature.key for feature in detected if feature.kind != 'unknown'} == {(10, 0), (11, 0)}


def test_track_width_transition_is_tapered_without_a_pad():
    result, before = generate(
        traces=[(1.2, [(-3, 0), (0, 0)]), (.3, [(0, 0), (3, 0)])], tracks=True,
    )
    added = copper(result).difference(before)
    assert result.generated > 0
    assert added.intersection(box(0, .15, 1.2, .6)).area > 1e-5
    assert before.difference(copper(result)).area < 1e-8


def test_curved_track_transition_is_concave_and_tangent():
    shapes = []
    for curvature in (20, 50, 80):
        result, before = generate(
            traces=[(1.2, [(-3, 0), (0, 0)]), (.3, [(0, 0), (3, 0)])],
            tracks=True, curved=True, curvature=curvature,
        )
        assert_clean(result, before)
        for sign in (1, -1):
            assert_concave_tangent(result, before, sign, (1.2, .15 * sign))
        shapes.append(copper(result).difference(before))
    assert max(shapes[0].symmetric_difference(other).area for other in shapes[1:]) > 1e-4


@pytest.mark.parametrize('cross', [False, True])
def test_angled_junctions_fill_reentrant_corners(cross):
    through = rotate(LineString([(-4, 0), (4, 0)]), 27, origin=(0, 0))
    branch = rotate(LineString([(0, -3 if cross else 0), (0, 3)]), 27, origin=(0, 0))
    result, before = generate(
        traces=[(.4, list(through.coords)), (.4, list(branch.coords))], junction=True,
    )
    added = copper(result).difference(before)
    assert result.generated > 0
    assert added.area > .01
    assert added.difference(Point(0, 0).buffer(1.5)).area < 1e-8
    assert before.difference(copper(result)).area < 1e-8


@pytest.mark.parametrize('cross', [False, True])
def test_curved_angled_junctions_are_concave_local_and_curvature_sensitive(cross):
    through = rotate(LineString([(-4, 0), (4, 0)]), 27, origin=(0, 0))
    branch = rotate(LineString([(0, -3 if cross else 0), (0, 3)]), 27, origin=(0, 0))
    shapes = []
    for curvature in (20, 50, 80):
        result, before = generate(
            traces=[(.4, list(through.coords)), (.4, list(branch.coords))],
            junction=True, curved=True, curvature=curvature,
        )
        assert_clean(result, before)
        after = copper(result)
        added = after.difference(before)
        assert added.area > .005
        assert added.difference(Point(0, 0).buffer(1.5)).area < 1e-8
        aligned = rotate(after, -27, origin=(0, 0))
        assert_concave_tangent_geometry(
            aligned, rotate(before, -27, origin=(0, 0)), 1, (.6, .2),
            bounds=(.2, .2, .6, .6),
        )
        shapes.append(added)
    assert max(shapes[0].symmetric_difference(other).area for other in shapes[1:]) > 1e-4


def test_curved_junction_skips_infeasible_side_and_keeps_valid_lower_flares():
    result, before = generate(
        traces=[(3, [(0, -7.58667), (0, .03333)]),
                (1, [(-4.4797, 0), (4.47953, 0)])],
        junction=True, curved=True,
    )
    assert_clean(result, before)
    added = copper(result).difference(before)
    assert added.area > 1e-3
    assert added.intersection(box(-10, 1e-6, 10, 10)).area < 1e-9
    assert added.intersection(box(1.6, -4.5, 4.4, -.6)).area > 1e-3
    assert added.intersection(box(-4.4, -4.5, -1.6, -.6)).area > 1e-3


def test_blocking_unrelated_trace_rejects_teardrop_without_changing_copper():
    for options in ({}, dict(curved=True, curvature=50)):
        pour = box(1.05, .5, 3, 2)
        protected = LineString([(1.1, -.65), (3, -.65)]).buffer(.1)
        result, before = generate(
            pads=[(2, (0, 0))],
            traces=[(.4, [(0, 0), (4, 0)]), (.2, [(1.1, -.65), (3, -.65)])],
            pours=[pour], drills=[Point(0, 0)], via=True, **options,
        )
        after = copper(result)
        assert result.generated == 0
        assert result.conflicts
        assert not result.corrections
        assert all(isinstance(point, Point) for point in result.conflicts)
        assert after.symmetric_difference(before).area < 1e-8
        assert protected.difference(after).area < 1e-8
        components = list(after.geoms) if after.geom_type == 'MultiPolygon' else [after]
        assert len(components) == 3
        neck = next(part for part in components if part.covers(Point(0, 0)))
        assert neck.distance(protected) > 0
        assert neck.distance(pour) > 0


def test_pour_correction_preserves_original_minimum_clearance():
    pour = box(1.05, .5, 3, 2)
    result, before = generate(
        pads=[(2, (0, 0))], traces=[(.4, [(0, 0), (4, 0)])],
        pours=[pour], drills=[Point(0, 0)], via=True,
    )
    original_neck = next(part for part in before.geoms if part.covers(Point(0, 0)))
    clearance = original_neck.distance(pour)
    assert clearance > 0
    after = copper(result)
    assert result.generated > 0
    assert result.corrections
    assert not result.conflicts
    assert all(isinstance(point, Point) for point in result.corrections)
    assert after.geom_type == 'MultiPolygon'
    assert len(after.geoms) == 2
    neck = next(part for part in after.geoms if part.covers(Point(0, 0)))
    remaining_pour = next(part for part in after.geoms if part.covers(Point(2, 1)))
    assert neck.distance(remaining_pour) >= clearance - 1e-6
    assert original_neck.difference(neck).area < 1e-8
    assert remaining_pour.difference(pour).area < 1e-8
    assert after.difference(before).area > 1e-6


def test_repeated_apply_does_not_accumulate_copper(monkeypatch, subtests):
    monkeypatch.setattr(builtins, '_', str, raising=False)
    plugin = importlib.import_module('appPlugins.ToolTeardrops.Teardrops')
    applied = []
    monkeypatch.setattr(plugin, 'apply_result', lambda *args: applied.append(args))
    macro = ApertureMacro('Pad')
    macro.raw = '1,1,1,0,0*'
    obj = SimpleNamespace(obj_options={'name': 'top'}, tools={12: {'type': 'AM', 'macro': macro}}, solid_geometry=[])
    snapshot = deepcopy_keep_geometry((obj.tools, obj.solid_geometry))
    for source, older, pressed, edited, expected in (
            ('grb_editor', False, False, False, 0), ('measurement', False, False, False, 1),
            ('app', True, False, False, 1), ('app', False, True, False, 0),
            ('app', False, False, False, 1), ('app', False, False, True, 0)):
        with subtests.test('the result of a job that ends late', source=source, older=older, pressed=pressed,
                           edited=edited):
            macro.raw = '1,1,2,0,0*' if edited else '1,1,1,0,0*'
            app = SimpleNamespace(abort_flag=older, call_source=source, inform=Mock(),
                                  distance_tool=SimpleNamespace(original_call_source='app'),
                                  collection=SimpleNamespace(get_by_name=lambda name: obj))
            tool = SimpleNamespace(_token=1, app=app, ui=Mock(), _selected_object=lambda: obj,
                                   show_markers=None, _marker_points=None,
                                   _stop=SimpleNamespace(pressed=pressed, close=Mock()))
            applied.clear()
            plugin.ToolTeardrops._on_completed(tool, 1, obj, snapshot, (Mock(corrections=[], conflicts=[]), None))
            assert len(applied) == expected

    first, _ = generate(
        pads=[(2, (0, 0))], traces=[(.4, [(0, 0), (4, 0)])],
        drills=[Point(0, 0)], via=True,
    )
    second = TeardropsGen.generate(
        first.tools, first.solid_geometry, [Point(0, 0)], settings(via=True),
    )
    assert first.generated > 0
    assert copper(first).symmetric_difference(copper(second)).area < 1e-8
    assert second.generated == 0
