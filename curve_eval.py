#!/usr/bin/env python3
"""Before/after evaluation of a heat-pump setting change (heating curve etc.).

Compares two periods from Home Assistant's InfluxDB (db `homeassistant`):

* heat pump: target flow, flow, return, spread, compressor speed and power
  (sampled only while the compressor is heating), heat and electricity for
  heating per hour, COP for heating, hot-water energy per day;
* rooms: reference temperature minus target, over the room's day hours
  (`day_hour`..`night_hour` from config), with every window/door opening plus
  `--mask-hours` afterwards left out, so airing does not count as a curve
  shortage;
* a 3-hour profile of the room deltas and a daily table over the whole span.

The reference temperature is the room's own air sensor (`sensors.temperature`)
if it has one, else the TRV's local temperature; the target is the TRV
setpoint (values below 15 °C = valve off/frost are skipped) unless `--target`
fixes it.

    ./curve_eval.py --before 2026-11-23 2026-11-26 --after 2026-11-27 now \\
        --rooms Wohnzimmer Esszimmer Julians \\
        --mask-with Wohnzimmer=Esszimmer \\
        --target Julians=22.5 --offset 'Julians=-3<2026-11-26T19:59'

Dates are local time (Europe/Berlin); a bare date means 00:00. `now` is now.
First used for the designtemp 55 -> 57 evaluation of 28.11.2026 (wiki
HeatPumpControl/Einstellprotokoll).
"""
import argparse
import bisect
import collections
import datetime as dt
import sys
from zoneinfo import ZoneInfo

import devices
import history
from common import load_config

TZ = ZoneInfo('Europe/Berlin')
STEP = 300                 # sampling grid, seconds
MIN_TARGET = 15.0          # setpoints below this mean valve off / frost protection

# Heat-pump entities (HA ids of EMS-ESP values) and the InfluxDB measurement
# (= unit) each one is stored in.
HP = {
    'outdoor':  ('°C',  history.HP_OUTDOOR_RAW),
    'target':   ('°C',  'ems_esp_thermostat_hc1_target_flow_temperature'),
    'flow':     ('°C',  'ems_esp_boiler_current_flow_temperature'),
    'return':   ('°C',  'ems_esp_boiler_return_temperature'),
    'comp':     ('%',   'ems_esp_boiler_compressor_speed'),
    'power':    ('W',   'ems_esp_boiler_compressor_current_power'),
    'heat':     ('kWh', 'ems_esp_boiler_energy_heating'),      # heat supplied, heating
    'elec':     ('kWh', 'ems_esp_boiler_meter_heating'),       # electricity, heating
    'dhw_heat': ('kWh', 'ems_esp_boiler_dhw_energy'),
    'dhw_elec': ('kWh', 'ems_esp_boiler_dhw_meter'),
}


# ---------------------------------------------------------------- step series

class Step:
    """A value that holds until the next sample (HA logs changes only)."""

    def __init__(self, points):
        pts = sorted((int(t), v) for t, v in points if v is not None)
        self.t = [t for t, _ in pts]
        self.v = [v for _, v in pts]

    def __bool__(self):
        return bool(self.t)

    def at(self, t):
        i = bisect.bisect_right(self.t, t) - 1
        return self.v[i] if i >= 0 else None

    def delta(self, a, b):
        """Counter increase between a and b (None if either end is unknown)."""
        x, y = self.at(a), self.at(b)
        return None if x is None or y is None else y - x


def grid(a, b, step=STEP):
    return range(int(a), int(b), step)


def mean(vals):
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def open_intervals(points, max_open=history.MAX_OPEN):
    """[(start, end)] of 'on' (= open) spans of a contact sensor. A span longer
    than `max_open` is taken as a dropped close event and ignored."""
    out, start = [], None
    for t, v in sorted(points):
        if v == 'on' and start is None:
            start = t
        elif v == 'off' and start is not None:
            out.append((start, t))
            start = None
    return [(a, b) for a, b in out if b - a <= max_open]


def masked(t, intervals, after):
    return any(a <= t < b + after for a, b in intervals)


def open_hours(intervals, a, b):
    return sum(max(0, min(e, b) - max(s, a)) for s, e in intervals) / 3600


def local_hour(t):
    return dt.datetime.fromtimestamp(t, TZ).hour


def in_day(hour, day_from, day_to):
    return day_from <= hour < day_to if day_from <= day_to else not day_to <= hour < day_from


# ---------------------------------------------------------------- evaluation

def room_samples(room, a, b, step=STEP):
    """[(t, delta)] for one room spec over [a, b) on the grid, skipping masked
    samples, night hours and samples without reference or target."""
    out = []
    for t in grid(a, b, step):
        if not in_day(local_hour(t), room['day_from'], room['day_to']):
            continue
        if masked(t, room['opens'], room['mask_after']):
            continue
        ref = room['ref'].at(t)
        if ref is None:
            continue
        off = room['offset']
        if off and t < off[1]:
            ref += off[0]
        target = room['target'] if room['target'] is not None else room['setpoint'].at(t)
        if target is None or target < MIN_TARGET:
            continue
        out.append((t, ref - target))
    return out


def room_stats(samples, step=STEP):
    d = [x for _, x in samples]
    if not d:
        return {'delta': None, 'below': None, 'hours': 0.0}
    return {'delta': sum(d) / len(d),
            'below': sum(1 for x in d if x < -0.5) / len(d),
            'hours': len(d) * step / 3600}


def pump_stats(hp, a, b, step=STEP):
    """Means while the compressor heats, plus energy per hour over [a, b)."""
    heating = [t for t in grid(a, b, step) if hp['activity'].at(t) == 'heating']
    m = {k: mean(hp[k].at(t) for t in heating)
         for k in ('target', 'flow', 'return', 'comp', 'power')}
    m['spread'] = None if m['flow'] is None or m['return'] is None else m['flow'] - m['return']
    m['outdoor'] = mean(hp['outdoor'].at(t) for t in grid(a, b, step))
    hours = (b - a) / 3600
    q, w = hp['heat'].delta(a, b), hp['elec'].delta(a, b)
    m['heat_kw'] = None if q is None else q / hours
    m['elec_kw'] = None if w is None else w / hours
    m['cop'] = q / w if q is not None and w else None
    dq = hp['dhw_heat'].delta(a, b)
    m['dhw_kwh_day'] = None if dq is None else dq / hours * 24
    m['heating_share'] = len(heating) * step / max(1, b - a)
    return m


# ---------------------------------------------------------------- data access

class Source:
    """Absolute-time reads from HA's InfluxDB via history.InfluxClient."""

    def __init__(self, client, t0, t1):
        self.c, self.t0, self.t1 = client, int(t0), int(t1)

    def _rows(self, field, meas, entity):
        e = self.c._esc(entity)
        where = f"entity_id='{e}'"
        seed = self.c._fetch(f'SELECT last("{field}") FROM "{meas}" WHERE {where} '
                             f'AND time < {self.t0}s')
        rows = self.c._fetch(f'SELECT "{field}" FROM "{meas}" WHERE {where} '
                             f'AND time >= {self.t0}s AND time <= {self.t1}s')
        return [(self.t0, seed[0][1])] * bool(seed) + [(int(t), v) for t, v in rows]

    def value(self, meas, entity):
        return Step(self._rows('value', meas, entity))

    def attr(self, entity, field):
        return Step(self._rows(field, 'state', entity))

    def state(self, entity):
        return self._rows('state', 'state', entity)

    def first(self, candidates, fn):
        for c in candidates:
            s = fn(c)
            if s:
                return s, c
        return fn(candidates[0]) if candidates else Step([]), None


def parse_time(s, now):
    if s == 'now':
        return now
    d = dt.datetime.fromisoformat(s)
    return d.replace(tzinfo=TZ) if d.tzinfo is None else d


def hour_of(s):
    return int(str(s).split(':')[0])


def build_room(src, name, item, cfg_rooms, args):
    sensors = item.get('sensors') or {}
    ref_cands = []
    temp = sensors.get('temperature')
    if temp:
        ieee, fname = devices.parse_ref(temp)
        ref_cands += devices.ha_entity_candidates(ieee, fname, 'temperature')
    trv_ieee = (item.get('ieee') or '').lower() or None
    trv_name = item.get('name') or f'{name} Thermostat'
    ref_cands += devices.ha_entity_candidates(trv_ieee, trv_name, 'local_temperature')
    ref, ref_id = src.first(ref_cands, lambda e: src.value('°C', e))
    climate = devices.slugify(trv_name)
    opens, door_names = [], []
    for r in [name] + args.mask_with.get(name, []):
        for w in ((cfg_rooms.get(r) or {}).get('sensors') or {}).get('windows') or []:
            ieee, fname = devices.parse_ref(w)
            for c in devices.ha_entity_candidates(ieee, fname, 'contact'):
                pts = src.state(c)
                if pts:
                    opens += open_intervals(pts)
                    door_names.append(fname or c)
                    break
    return {
        'name': name, 'ref': ref, 'ref_id': ref_id,
        'setpoint': src.attr(climate, 'temperature'),
        'target': args.target.get(name),
        'offset': args.offset.get(name),
        'opens': sorted(opens), 'doors': door_names,
        'mask_after': args.mask_hours * 3600,
        'day_from': hour_of(item.get('day_hour', '00:00')),
        'day_to': hour_of(item.get('night_hour', '24:00')) if item.get('night_hour') else 24,
    }


# ---------------------------------------------------------------- CLI

def _kv(items, conv):
    out = {}
    for it in items or []:
        k, v = it.split('=', 1)
        out[k] = conv(v)
    return out


def _offset(v):
    k, until = v.split('<', 1)
    return float(k), int(parse_time(until, None).timestamp())


def f(x, n=1, w=6):
    return f"{'-':>{w}}" if x is None else f'{x:{w}.{n}f}'


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__.split('\n\n', 1)[1])
    ap.add_argument('--before', nargs=2, required=True, metavar=('FROM', 'TO'))
    ap.add_argument('--after', nargs=2, required=True, metavar=('FROM', 'TO'))
    ap.add_argument('--rooms', nargs='+', help='rooms to evaluate (default: all with a TRV)')
    ap.add_argument('--mask-hours', type=float, default=3.0,
                    help='hours after a window/door closes still left out (default 3)')
    ap.add_argument('--mask-with', action='append', default=[], metavar='ROOM=OTHER',
                    help="also mask ROOM with OTHER room's windows (open-plan rooms)")
    ap.add_argument('--target', action='append', default=[], metavar='ROOM=TEMP',
                    help='fixed target instead of the TRV setpoint')
    ap.add_argument('--offset', action='append', default=[], metavar="ROOM=K<TIME",
                    help='add K to the reference before TIME (e.g. a later calibration)')
    ap.add_argument('--config', default='config.yaml')
    ap.add_argument('--influx', help='InfluxDB url (default: config web.history.influx_url)')
    args = ap.parse_args(argv)

    mw = collections.defaultdict(list)
    for it in args.mask_with:
        k, v = it.split('=', 1)
        mw[k].append(v)
    args.mask_with = mw
    args.target = _kv(args.target, float)
    args.offset = _kv(args.offset, _offset)

    now = dt.datetime.now(TZ)
    b0, b1 = (parse_time(s, now) for s in args.before)
    a0, a1 = (parse_time(s, now) for s in args.after)
    periods = [('before', int(b0.timestamp()), int(b1.timestamp())),
               ('after', int(a0.timestamp()), int(a1.timestamp()))]
    t0 = min(p[1] for p in periods)
    t1 = max(p[2] for p in periods)

    cfg = load_config(args.config)
    url = args.influx or ((cfg.get('web') or {}).get('history') or {}).get('influx_url') \
        or 'http://influx:8086'
    src = Source(history.InfluxClient(url=url, timeout=30), t0, t1)

    hp = {k: src.value(m, e) for k, (m, e) in HP.items()}
    hp['activity'] = Step(src.state(history.HP_ACTIVITY))
    cfg_rooms = cfg.get('thermostats') or {}
    names = args.rooms or list(cfg_rooms)
    unknown = [n for n in names if n not in cfg_rooms]
    if unknown:
        sys.exit(f'unknown room(s): {", ".join(unknown)}')
    rooms = [build_room(src, n, cfg_rooms[n], cfg_rooms, args) for n in names]

    def span(a, b):
        fa = dt.datetime.fromtimestamp(a, TZ)
        fb = dt.datetime.fromtimestamp(b, TZ)
        return f'{fa:%d.%m. %H:%M} – {fb:%d.%m. %H:%M}'

    print('== Heat pump (means while heating; energy per hour over the whole period)')
    print(f"{'':8s} {'period':25s} {'out':>6s} {'tgtVL':>6s} {'VL':>6s} {'RL':>6s} "
          f"{'spr':>6s} {'comp%':>6s} {'P_el W':>7s} {'Q kW':>6s} {'W kW':>6s} "
          f"{'COP':>6s} {'DHW/d':>6s}")
    for label, a, b in periods:
        m = pump_stats(hp, a, b)
        print(f"{label:8s} {span(a, b):25s} {f(m['outdoor'])} {f(m['target'])} {f(m['flow'])} "
              f"{f(m['return'])} {f(m['spread'])} {f(m['comp'], 0)} {f(m['power'], 0, 7)} "
              f"{f(m['heat_kw'], 2)} {f(m['elec_kw'], 2)} {f(m['cop'], 2)} "
              f"{f(m['dhw_kwh_day'])}")

    print(f'\n== Rooms: reference − target over day hours, window/door open '
          f'+ {args.mask_hours:g} h left out')
    print(f"{'room':14s} {'reference':34s} {'before Δ':>8s} {'<−0.5':>6s} {'h':>5s} "
          f"{'after Δ':>8s} {'<−0.5':>6s} {'h':>5s}")
    for r in rooms:
        line = f"{r['name']:14s} {(r['ref_id'] or '(no data)'):34s}"
        for _, a, b in periods:
            s = room_stats(room_samples(r, a, b))
            below = None if s['below'] is None else 100 * s['below']
            line += f" {f(s['delta'], 2, 8)} {f(below, 0)}% {s['hours']:5.1f}"
        print(line)
        notes = []
        if r['target'] is not None:
            notes.append(f"fixed target {r['target']:g}")
        if r['offset']:
            notes.append(f"offset {r['offset'][0]:+g} K before "
                         f"{dt.datetime.fromtimestamp(r['offset'][1], TZ):%d.%m. %H:%M}")
        notes.append(f"masked by: {', '.join(r['doors']) or 'nothing'}")
        print(f"{'':14s} {'; '.join(notes)}")

    print('\n== 3-hour profile of room Δ (before / after)')
    print(f"{'hours':6s}" + ''.join(f" {r['name'][:13]:>13s}" for r in rooms))
    prof = {}
    for r in rooms:
        for label, a, b in periods:
            for t, x in room_samples(r, a, b):
                prof.setdefault((r['name'], label, local_hour(t) // 3), []).append(x)
    for h in range(8):
        line = f'{3 * h:02d}-{3 * h + 3:02d} '
        for r in rooms:
            bv = mean(prof.get((r['name'], 'before', h), []))
            av = mean(prof.get((r['name'], 'after', h), []))
            line += f" {f(bv, 2, 6)}/{f(av, 2, 6)}"
        print(line)

    print('\n== Daily')
    opens = sorted({iv for r in rooms for iv in r['opens']})
    print(f"{'day':6s} {'out':>6s} {'Q kW':>6s} {'W kW':>6s} {'COP':>6s} {'DHW/d':>6s} "
          f"{'comp%':>6s} {'open h':>6s}  (open h = sum over the rooms' window/door sensors)")
    d = dt.datetime.fromtimestamp(t0, TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    while d.timestamp() < t1:
        e = d + dt.timedelta(days=1)
        a, b = int(d.timestamp()), min(int(e.timestamp()), t1)
        m = pump_stats(hp, a, b)
        print(f"{d:%d.%m} {f(m['outdoor'])} {f(m['heat_kw'], 2)} {f(m['elec_kw'], 2)} "
              f"{f(m['cop'], 2)} {f(m['dhw_kwh_day'])} {f(m['comp'], 0)} "
              f"{open_hours(opens, a, b):6.1f}")
        d = e
    return 0


if __name__ == '__main__':
    sys.exit(main())
