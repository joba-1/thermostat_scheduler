"""curve_eval: step series, window masking, room deltas, pump stats (no DB)."""
import datetime as dt

import curve_eval as ce

H = 3600


def _t(day, hour, minute=0):
    return int(dt.datetime(2026, 11, day, hour, minute, tzinfo=ce.TZ).timestamp())


def test_step_holds_value_and_counter_delta():
    s = ce.Step([(10, 1.0), (20, None), (30, 3.0)])
    assert s.at(5) is None
    assert s.at(10) == 1.0 and s.at(29) == 1.0 and s.at(99) == 3.0
    assert s.delta(15, 35) == 2.0
    assert s.delta(0, 35) is None
    assert not ce.Step([])


def test_open_intervals_drop_overlong_span_and_masking():
    pts = [(0, 'on'), (100, 'off'), (200, 'on'), (200 + 13 * H, 'off'), (90000, 'on')]
    iv = ce.open_intervals(pts)
    assert iv == [(0, 100)]                     # 13 h span = dropped close; trailing open ignored
    assert ce.masked(50, iv, 0) and ce.masked(100 + 3 * H - 1, iv, 3 * H)
    assert not ce.masked(100 + 3 * H, iv, 3 * H)
    assert ce.open_hours([(0, 2 * H)], H, 10 * H) == 1.0


def test_in_day_handles_wrap():
    assert ce.in_day(5, 5, 23) and not ce.in_day(23, 5, 23)
    assert ce.in_day(23, 22, 6) and ce.in_day(2, 22, 6) and not ce.in_day(12, 22, 6)


def _room(**kw):
    r = {'ref': ce.Step([(_t(25, 0), 20.0)]), 'setpoint': ce.Step([(_t(25, 0), 21.0)]),
         'target': None, 'offset': None, 'opens': [], 'mask_after': 3 * H,
         'day_from': 6, 'day_to': 23}
    r.update(kw)
    return r


def test_room_samples_day_hours_target_and_mask():
    a, b = _t(25, 0), _t(26, 0)
    s = ce.room_samples(_room(), a, b)
    assert len(s) == 17 * 12 and all(x == -1.0 for _, x in s)   # 06-23, 5-min grid
    st = ce.room_stats(s)
    assert st['delta'] == -1.0 and st['below'] == 1.0 and st['hours'] == 17.0
    # fixed target overrides the setpoint
    assert ce.room_stats(ce.room_samples(_room(target=20.0), a, b))['delta'] == 0.0
    # door open 10:00-11:00 + 3 h mask removes 10:00-14:00
    s = ce.room_samples(_room(opens=[(_t(25, 10), _t(25, 11))]), a, b)
    assert len(s) == 13 * 12
    assert not [t for t, _ in s if _t(25, 10) <= t < _t(25, 14)]


def test_room_samples_skip_valve_off_and_apply_offset():
    a, b = _t(25, 0), _t(26, 0)
    sp = ce.Step([(_t(25, 0), 21.0), (_t(25, 12), 5.0)])        # valve off from noon
    assert len(ce.room_samples(_room(setpoint=sp), a, b)) == 6 * 12
    s = ce.room_samples(_room(offset=(-3.0, _t(25, 12))), a, b)
    assert {x for t, x in s if t < _t(25, 12)} == {-4.0}
    assert {x for t, x in s if t >= _t(25, 12)} == {-1.0}


def test_pump_stats_means_while_heating_and_cop():
    a, b = _t(25, 0), _t(25, 10)
    act = ce.Step([(a, 'heating'), (_t(25, 5), 'hot water')])
    const = lambda v: ce.Step([(a, v)])
    hp = {'activity': act, 'outdoor': const(0.0), 'target': const(49.0),
          'flow': ce.Step([(a, 48.0), (_t(25, 5), 30.0)]), 'return': const(44.0),
          'comp': const(50.0), 'power': const(2000.0),
          'heat': ce.Step([(a, 100.0), (b, 150.0)]), 'elec': ce.Step([(a, 10.0), (b, 30.0)]),
          'dhw_heat': ce.Step([(a, 0.0), (b, 5.0)]), 'dhw_elec': const(0.0)}
    m = ce.pump_stats(hp, a, b)
    assert m['flow'] == 48.0 and m['spread'] == 4.0           # hot-water flow not counted
    assert m['heating_share'] == 0.5
    assert m['heat_kw'] == 5.0 and m['elec_kw'] == 2.0 and m['cop'] == 2.5
    assert m['dhw_kwh_day'] == 12.0
