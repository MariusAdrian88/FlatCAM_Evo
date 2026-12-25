"""Independent acceleration and braking limits for offline motion planning."""
import math

import pytest

from appPlugins.Common.ecut.ecut_config import EcutBoardConfig, EcutConfigError
from appPlugins.Common.ecut.ecut_planner import (BacklashState, LinearMove, apply_backlash, iter_jog_segments,
                                                 iter_path_segments, plan_linear_path, plan_path_segments)


def config(acceleration=4, deceleration=1):
    cfg = EcutBoardConfig(interpolation_index=0)
    for axis in cfg.axes:
        axis.steps_per_mm = 10000
        axis.max_velocity_mm_s = 2
        axis.acceleration_mm_s2 = acceleration
        axis.deceleration_mm_s2 = deceleration
    return cfg


def move(x, y=None):
    return LinearMove((x, y, None, None, None, None), False, 120)


SCALE = 1000000  # counts per mm: fine enough to read the acceleration from single records


def profile_config(acceleration=1000, deceleration=1000, profile='scurve'):
    cfg = config(acceleration, deceleration)
    cfg.acceleration_profile = profile
    for axis in cfg.axes:
        axis.steps_per_mm = SCALE // cfg.interpolation_factor
        axis.max_velocity_mm_s = 20
    return cfg


def rapid(x, y=None):
    return LinearMove((x, y, None, None, None, None), True)


def speed_changes(speeds):
    """Speed change per record (mm/s), from a stop to a stop."""
    return [b - a for a, b in zip([0] + speeds, speeds + [0])]


def record_speeds(cfg, length):
    block = plan_linear_path(cfg, (0,) * 6, [rapid(length)])[0]
    return [record[0] / SCALE / .001 for record in block.segments]


def test_scurve_ramp_starts_and_ends_with_zero_acceleration():
    def worst_end(speeds):
        cruise = next(i for i, speed in enumerate(speeds) if speed >= max(speeds) - .005)
        changes = speed_changes(speeds[:cruise + 1])[:-1]
        return max(changes[:2] + changes[-2:]) / max(changes)

    for profile, check in (('scurve', lambda share: share < .1), ('trapezoid', lambda share: share > .5)):
        speeds = record_speeds(profile_config(profile=profile), 10)
        assert check(worst_end(speeds)), profile          # acceleration ramp
        assert check(worst_end(speeds[::-1])), profile    # deceleration ramp


@pytest.mark.parametrize('length, acceleration, deceleration', [(10, 1000, 1000), (.2, 1000, 1000), (10, 1000, 400)])
def test_scurve_peak_acceleration_stays_inside_the_axis_limit(length, acceleration, deceleration):
    changes = speed_changes(record_speeds(profile_config(acceleration, deceleration), length))
    assert .9 * acceleration <= max(changes) / .001 <= 1.02 * acceleration
    assert .9 * deceleration <= -min(changes) / .001 <= 1.02 * deceleration


def blended_path():
    # The second block is 1 um long at a feed just below the first: the ramp into it lasts 31 us.
    return [LinearMove((5, 0, None, None, None, None), False, 1200),
            LinearMove((5.001, 0, None, None, None, None), False, 1199),
            LinearMove((9, 4, None, None, None, None), False, 1200)]


def test_scurve_ends_exactly_at_the_target():
    cfg = profile_config()
    blocks = plan_linear_path(cfg, (0,) * 6, blended_path(), junction_deviation_mm=.05)
    assert 0 < blocks[0].segments.profile.duration - blocks[0].segments.profile.t_acc \
        - blocks[0].segments.profile.t_cruise < .002
    for block in blocks:
        assert tuple(map(sum, zip(*block.segments))) == tuple(
            b - a for a, b in zip(block.start_steps, block.target_steps))
    records = plan_path_segments(cfg, (0,) * 6, blended_path(), junction_deviation_mm=.05)
    assert tuple(map(sum, zip(*records))) == (9 * SCALE, 4 * SCALE, 0, 0, 0, 0)


def test_scurve_corner_speed_not_above_trapezoid():
    def speeds(profile, moves):
        blocks = plan_linear_path(profile_config(profile=profile), (0,) * 6, moves, junction_deviation_mm=.05)
        return [(block.entry_speed_mm_s, block.exit_speed_mm_s) for block in blocks]

    for moves in (blended_path(), [rapid(.1), rapid(.2), rapid(10)]):
        for smooth, sharp in zip(speeds('scurve', moves), speeds('trapezoid', moves)):
            assert smooth[0] <= sharp[0] + 1e-9 and smooth[1] <= sharp[1] + 1e-9
    # A corner that only the path geometry limits keeps its speed.
    corner = [rapid(10), rapid(10, 10)]
    assert speeds('scurve', corner)[0][1] == speeds('trapezoid', corner)[0][1] > 0


def test_trapezoid_records_unchanged():
    blocks = plan_linear_path(config(), (0,) * 6, [move(1), move(2), move(2, 1)])
    x = y = 0
    samples = []
    records = list(iter_path_segments(blocks))
    for index, record in enumerate(records, 1):
        x, y = x + record[0], y + record[1]
        if not index % 250:
            samples.append((x, y))
    assert (len(records), x, y) == (3600, 40000, 20000)
    assert samples == [(2499, 0), (9866, 0), (17968, 0), (24820, 0), (30423, 0), (34777, 0), (37881, 0),
                       (39736, 0), (40000, 2121), (40000, 7906), (40000, 12778), (40000, 16402), (40000, 18776),
                       (40000, 19900)]


def test_acceleration_profile_config_round_trip():
    cfg = EcutBoardConfig()
    assert cfg.acceleration_profile == 'trapezoid'
    cfg.acceleration_profile = 'scurve'
    data = cfg.to_dict()
    assert EcutBoardConfig.from_dict(data).acceleration_profile == 'scurve'
    del data['acceleration_profile']
    assert EcutBoardConfig.from_dict(data).acceleration_profile == 'trapezoid'
    cfg.acceleration_profile = 'sine'
    with pytest.raises(EcutConfigError):
        cfg.validate()


def test_scurve_strength_blends_the_straight_ramp_and_the_scurve():
    cfg = profile_config()
    cfg.scurve_strength = 0
    straight = record_speeds(cfg, 10)
    assert straight == record_speeds(profile_config(profile='trapezoid'), 10)
    cfg.scurve_strength = 50
    half = record_speeds(cfg, 10)
    assert len(straight) < len(half) < len(record_speeds(profile_config(), 10))
    changes = speed_changes(half)
    assert 900 <= max(changes) / .001 <= 1020 and 900 <= -min(changes) / .001 <= 1020


@pytest.mark.parametrize('profile', ['trapezoid', 'scurve'])
def test_rapid_acceleration_percent_softens_only_rapid_moves(profile):
    slow, full = profile_config(profile=profile), profile_config(profile=profile)
    slow.rapid_acceleration_percent = 50
    changes = speed_changes(record_speeds(slow, 10))
    assert 450 <= max(changes) / .001 <= 510 and 450 <= -min(changes) / .001 <= 510

    feed = [LinearMove((10, None, None, None, None, None), False, 600)]
    records = [tuple(plan_path_segments(cfg, (0,) * 6, feed)) for cfg in (slow, full)]
    assert records[0] == records[1]
    # the backlash move belongs to the move after it: only the one before a rapid is softened
    for cfg in (slow, full):
        cfg.unverified.backlash = True
        cfg.axes[0].backlash_mm, cfg.axes[0].backlash_compensation_enabled = .5, True
    state = BacklashState((0,) * 6, (1, 0, 0, 0, 0, 0), (0,) * 6)
    for after, softened in ((move(-1), False), (rapid(-1), True)):
        durations = [plan_linear_path(cfg, (0,) * 6, apply_backlash([after], state, cfg)[0])[0].duration_s
                     for cfg in (slow, full)]
        assert (durations[0] > durations[1]) is softened


def test_vibration_tuning_config_round_trip():
    defaults = {'scurve_strength': 100, 'rapid_acceleration_percent': 100, 'rapid_settle_ms': 0}
    changed = {'scurve_strength': 40, 'rapid_acceleration_percent': 25, 'rapid_settle_ms': 150}
    cfg = EcutBoardConfig.from_dict(changed)
    data = cfg.to_dict()
    assert {key: EcutBoardConfig.from_dict(data).to_dict()[key] for key in changed} == changed
    assert {key: EcutBoardConfig.from_dict({}).to_dict()[key] for key in defaults} == defaults
    for key, value in (('scurve_strength', 101), ('rapid_acceleration_percent', 0), ('rapid_settle_ms', -1)):
        with pytest.raises(EcutConfigError):
            EcutBoardConfig.from_dict({**data, key: value}).validate()


@pytest.mark.parametrize('value', [True, '1', float('nan')])
def test_invalid_axis_braking_limit_is_refused(value):
    cfg = config(deceleration=value)
    with pytest.raises(EcutConfigError):
        cfg.validate()


def test_long_move_has_independent_ramp_cruise_and_braking_times():
    block = plan_linear_path(config(), (0,) * 6, [move(10)])[0]
    profile = block.segments.profile
    assert profile.t_acc == pytest.approx(.5)
    assert profile.t_cruise == pytest.approx(3.75)
    assert profile.duration == pytest.approx(6.25)
    assert profile.fraction(5.25) * 10 == pytest.approx(9.5)
    assert sum(record[0] for record in block.segments) == 200000


def test_short_move_is_triangular_with_asymmetric_ramps():
    profile = plan_linear_path(config(), (0,) * 6, [move(1)])[0].segments.profile
    assert profile.peak == pytest.approx(math.sqrt(1.6))
    assert profile.t_cruise == pytest.approx(0, abs=1e-12)
    assert profile.duration == pytest.approx(math.sqrt(2.5))
    assert profile.fraction(profile.t_acc) == pytest.approx(.2)


def test_reverse_lookahead_uses_braking_limit_and_forward_uses_acceleration():
    blocks = plan_linear_path(config(), (0,) * 6, [move(.1), move(2), move(2.1)])
    assert blocks[0].exit_speed_mm_s == pytest.approx(math.sqrt(.8))
    assert blocks[-1].entry_speed_mm_s == pytest.approx(math.sqrt(.2))


def test_coordinated_braking_projects_each_axis_limit():
    cfg = config()
    cfg.axes[1].deceleration_mm_s2 = .5
    profile = plan_linear_path(cfg, (0,) * 6, [move(1, 1)])[0].segments.profile
    assert getattr(profile, 'deceleration', None) == pytest.approx(.5 * math.sqrt(2))


def test_omitted_braking_limit_keeps_symmetric_motion_records():
    legacy = config().to_dict()
    for axis in legacy['axes']:
        del axis['deceleration_mm_s2']
    cfg = EcutBoardConfig.from_dict(legacy)
    assert all(axis.deceleration_mm_s2 is None for axis in cfg.axes)
    implicit = plan_linear_path(cfg, (0,) * 6, [move(1), move(2)])
    for axis in cfg.axes:
        axis.deceleration_mm_s2 = axis.acceleration_mm_s2
    explicit = plan_linear_path(cfg, (0,) * 6, [move(1), move(2)])
    assert [tuple(block.segments) for block in implicit] == [tuple(block.segments) for block in explicit]


@pytest.mark.parametrize('direction', [0, 1])
def test_jog_release_uses_configured_braking_distance(direction):
    cfg = config()
    generated = 0
    def held():
        nonlocal generated
        generated += 1
        return generated <= 600
    records = list(iter_jog_segments(cfg, (0,) * 6, 0, direction, 120, held))
    # At 0.6 s the .5 s acceleration has covered .5 mm, then .2 mm cruise.
    # Braking from 2 mm/s at 1 mm/s2 adds 2 mm and takes 2 seconds.
    assert sum(record[0] for record in records) == (54000 if direction == 0 else -54000)
    assert 2599 <= len(records) <= 2601


def test_jog_brakes_early_enough_for_soft_limit():
    cfg = config()
    cfg.axes[0].soft_limits_enabled = True
    cfg.axes[0].soft_limit_positive_mm = 3
    records = list(iter_jog_segments(cfg, (0,) * 6, 0, 0, 120, lambda: True))
    assert 2749 <= len(records) <= 2751
    assert sum(record[0] for record in records) == 60000
    # The last sample may be shorter than 1 ms, shifting this window by one record.
    assert sum(record[0] for record in records[-1000:]) == pytest.approx(10000, abs=21)
