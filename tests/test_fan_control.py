"""Radiator-fan control: cooling-driven plug switching (zigbee + tasmota)."""
import tempfile

import thermostat_monitor as tm

CFG = {
    'mqtt': {'base_topic': 'zigbee2mqtt'},
    'alerts': {'enabled': False},
    'heatpump': {'enabled': True, 'boiler_topic': 'ems-esp/boiler_data'},
    'fan_control': {
        'enabled': True, 'act': True, 'on_debounce': 30, 'off_delay': 600,
        'fans': [
            {'type': 'zigbee', 'name': 'SZ Ventilator'},
            {'type': 'tasmota', 'topic': 'vent_wz', 'power': 'POWER'},
        ],
    },
    'thermostats': {},
}


class FakeClient:
    def __init__(self):
        self.pub = []

    def publish(self, topic, payload, qos=0):
        self.pub.append((topic, payload))


def make_mgr():
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in CFG.items()}
    cfg['device_state_file'] = tempfile.mkdtemp() + '/devices.json'
    return tm.Manager(cfg)


def hp(activity):
    return {'raw': {'hpactivity': activity}, 'active': activity == 'cooling'}


def test_circulation_legacy_signal_is_compressor_activity():
    mgr = make_mgr()
    assert mgr._circulation(hp('cooling')) == 'cooling'
    assert mgr._circulation(hp('heating')) == 'heating'
    assert mgr._circulation(hp('off')) is None
    assert mgr._circulation(hp('hot water')) is None
    assert mgr._circulation(None) is None


def pump(pc1flow=1400, heatingpump='on', activity='cooling', three_way='off',
         charging='off', state='cooling'):
    raw = {'heatingpump': heatingpump, 'hpactivity': activity,
           'dhw': {'3wayvalve': three_way, 'charging': charging}}
    if pc1flow is not None:
        raw['pc1flow'] = pc1flow
    return {'state': state, 'raw': raw}


def test_circulation_follows_pc1_through_compressor_pauses():
    """PC1 (buffer -> radiators) keeps pumping while the compressor and PC0
    (`heatingpump`) pause, so the buffer's cold still reaches the radiators."""
    mgr = make_mgr()
    mgr.last_mode = 'cooling'
    assert mgr._circulation(pump()) == 'cooling'
    assert mgr._circulation(pump(heatingpump='off', activity='off')) == 'cooling'
    # PC1 stopped (-1 = no flow) -> nothing to fan
    assert mgr._circulation(pump(pc1flow=-1, activity='off')) is None
    assert mgr._circulation(pump(pc1flow=0)) is None
    # hot-water charge: never radiator circulation
    assert mgr._circulation(pump(three_way='on', activity='hot water')) is None
    mgr.last_mode = 'heating'
    assert mgr._circulation(pump(activity='heating')) == 'heating'
    mgr.last_mode = 'standby'
    assert mgr._circulation(pump()) is None


def test_circulation_without_pc1flow_falls_back_to_pc0():
    mgr = make_mgr()
    mgr.last_mode = 'cooling'
    assert mgr._circulation(pump(pc1flow=None)) == 'cooling'
    assert mgr._circulation(pump(pc1flow=None, heatingpump='off')) is None
    assert mgr._circulation(pump(pc1flow=None, charging='on')) is None


def test_fans_on_after_debounce_then_off_after_delay():
    mgr = make_mgr()
    c = FakeClient()
    t0 = 1000.0
    # cooling starts -> within debounce, nothing yet
    mgr._apply_fan_control(c, hp('cooling'), now=t0)
    assert c.pub == [] and mgr._fans_on in (None, False)
    # past on_debounce -> both plugs switched ON, correct topics/payloads
    mgr._apply_fan_control(c, hp('cooling'), now=t0 + 31)
    assert mgr._fans_on is True
    assert ('zigbee2mqtt/SZ Ventilator/set', '{"state": "ON"}') in c.pub
    assert ('cmnd/vent_wz/POWER', 'ON') in c.pub

    # cooling stops -> held ON during off_delay (no new publish)
    c.pub.clear()
    mgr._apply_fan_control(c, hp('off'), now=t0 + 100)
    assert mgr._fans_on is True and c.pub == []
    # cooling resumes within off_delay -> still on, no flap
    mgr._apply_fan_control(c, hp('cooling'), now=t0 + 200)
    assert mgr._fans_on is True and c.pub == []
    # stops again, off_delay elapses -> both plugs OFF
    mgr._apply_fan_control(c, hp('off'), now=t0 + 300)
    mgr._apply_fan_control(c, hp('off'), now=t0 + 300 + 601)
    assert mgr._fans_on is False
    assert ('zigbee2mqtt/SZ Ventilator/set', '{"state": "OFF"}') in c.pub
    assert ('cmnd/vent_wz/POWER', 'OFF') in c.pub


def test_act_false_logs_but_does_not_publish():
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in CFG.items()}
    cfg['fan_control'] = dict(cfg['fan_control'], act=False)
    cfg['device_state_file'] = tempfile.mkdtemp() + '/devices.json'
    mgr = tm.Manager(cfg)
    c = FakeClient()
    mgr._apply_fan_control(c, hp('cooling'), now=1000)       # establish cooling edge
    mgr._apply_fan_control(c, hp('cooling'), now=1031)       # past on_debounce
    assert mgr._fans_on is True        # state advances
    assert c.pub == []                 # but nothing published


def test_disabled_does_nothing():
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in CFG.items()}
    cfg['fan_control'] = dict(cfg['fan_control'], enabled=False)
    cfg['device_state_file'] = tempfile.mkdtemp() + '/devices.json'
    mgr = tm.Manager(cfg)
    c = FakeClient()
    mgr._apply_fan_control(c, hp('cooling'), now=2000)
    assert c.pub == [] and mgr._fans_on is None


def make_room_mgr(**fan_cfg):
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in CFG.items()}
    cfg['fan_control'] = dict(cfg['fan_control'], off_delay=0,
                              fans=[{'type': 'zigbee', 'name': 'SZ Ventilator',
                                     'room': 'Schlafzimmer'},
                                    {'type': 'tasmota', 'topic': 'vent_wz',
                                     'room': 'Wohnzimmer'}], **fan_cfg)
    cfg['season'] = {'cool_target': 21}
    # all-day "day" schedule so the heating setpoint doesn't depend on the clock
    cfg['thermostats'] = {'Schlafzimmer': {'day_hour': '00:00', 'day_temperature': 20,
                                           'night_hour': '00:00', 'night_temperature': 20},
                          'Wohnzimmer': {'day_hour': '00:00', 'day_temperature': 22,
                                         'night_hour': '00:00', 'night_temperature': 22}}
    cfg['device_state_file'] = tempfile.mkdtemp() + '/devices.json'
    return tm.Manager(cfg)


def temps(mgr, sz, wz=None):
    mgr.last_state['Schlafzimmer'] = {'local_temperature': sz}
    if wz is not None:
        mgr.last_state['Wohnzimmer'] = {'local_temperature': wz}


SZ_ON = ('zigbee2mqtt/SZ Ventilator/set', '{"state": "ON"}')
SZ_OFF = ('zigbee2mqtt/SZ Ventilator/set', '{"state": "OFF"}')


def test_cooling_fan_stops_for_the_last_degree_above_target():
    mgr = make_room_mgr()
    c = FakeClient()
    temps(mgr, 23.0, 21.8)                        # WZ within 1 K of 21 -> not needed
    mgr._apply_fan_control(c, hp('cooling'), now=1000)
    mgr._apply_fan_control(c, hp('cooling'), now=1031)
    assert SZ_ON in c.pub
    assert not any(t == 'cmnd/vent_wz/POWER' for t, _ in c.pub)

    c.pub.clear()
    temps(mgr, 22.0)                              # = target + 1 -> off, alone
    mgr._apply_fan_control(c, hp('cooling'), now=1100)
    assert c.pub == [SZ_OFF]
    assert mgr._fans_on is True

    c.pub.clear()
    temps(mgr, 22.4)                              # hysteresis: not yet
    mgr._apply_fan_control(c, hp('cooling'), now=1200)
    assert c.pub == []
    temps(mgr, 22.6)
    mgr._apply_fan_control(c, hp('cooling'), now=1300)
    assert c.pub == [SZ_ON]


def test_heating_fan_runs_only_until_one_degree_below_setpoint():
    mgr = make_room_mgr()
    for f in mgr.fans:
        f['heating'] = True
    c = FakeClient()
    temps(mgr, 18.5, 21.5)                        # SZ 1.5 K below 20; WZ 0.5 K below 22
    mgr._apply_fan_control(c, hp('heating'), now=1000)
    mgr._apply_fan_control(c, hp('heating'), now=1031)
    assert SZ_ON in c.pub
    assert not any(t == 'cmnd/vent_wz/POWER' for t, _ in c.pub)
    c.pub.clear()
    temps(mgr, 19.0)                              # = setpoint - 1 -> off
    mgr._apply_fan_control(c, hp('heating'), now=1100)
    assert c.pub == [SZ_OFF]


def test_fan_roles_heating_is_opt_in_cooling_is_opt_out():
    """Since 2026-09-24 a fan heats only where it is asked to (`heating: true`);
    every fan cools unless it says `cooling: false`. Master switches
    fan_control.heating / fan_control.cooling can turn a role off house-wide."""
    mgr = make_room_mgr()                       # neither fan says heating: true
    c = FakeClient()
    temps(mgr, 15.0, 15.0)
    mgr._apply_fan_control(c, hp('heating'), now=1000)
    mgr._apply_fan_control(c, hp('heating'), now=1031)
    assert c.pub == []

    mgr = make_room_mgr()
    mgr.fans[1]['heating'] = True               # the Wohnzimmer fan heats
    c = FakeClient()
    temps(mgr, 15.0, 15.0)
    mgr._apply_fan_control(c, hp('heating'), now=1000)
    mgr._apply_fan_control(c, hp('heating'), now=1031)
    assert c.pub == [('cmnd/vent_wz/POWER', 'ON')]

    mgr = make_room_mgr(heating=False)          # master switch off
    mgr.fans[1]['heating'] = True
    c = FakeClient()
    temps(mgr, 15.0, 15.0)
    mgr._apply_fan_control(c, hp('heating'), now=1000)
    mgr._apply_fan_control(c, hp('heating'), now=1031)
    assert c.pub == []

    mgr = make_room_mgr()
    mgr.fans[0]['cooling'] = False              # a heating-only fan
    c = FakeClient()
    temps(mgr, 25.0, 25.0)
    mgr._apply_fan_control(c, hp('cooling'), now=1000)
    mgr._apply_fan_control(c, hp('cooling'), now=1031)
    assert c.pub == [('cmnd/vent_wz/POWER', 'ON')]

def test_fans_stop_as_soon_as_circulation_stops():
    mgr = make_room_mgr()
    c = FakeClient()
    temps(mgr, 25.0, 25.0)
    mgr._apply_fan_control(c, hp('cooling'), now=1000)
    mgr._apply_fan_control(c, hp('cooling'), now=1031)
    c.pub.clear()
    mgr._apply_fan_control(c, hp('off'), now=1040)
    assert SZ_OFF in c.pub and ('cmnd/vent_wz/POWER', 'OFF') in c.pub


def test_open_window_stops_the_rooms_fan():
    mgr = make_room_mgr()
    mgr.room_windows['Schlafzimmer'] = ['SZ Fenster']
    mgr.sensor_state['SZ Fenster'] = {'contact': False}
    c = FakeClient()
    temps(mgr, 25.0, 25.0)
    mgr._apply_fan_control(c, hp('cooling'), now=1000)
    mgr._apply_fan_control(c, hp('cooling'), now=1031)
    assert SZ_ON not in c.pub
    assert ('cmnd/vent_wz/POWER', 'ON') in c.pub


def test_fan_with_unknown_room_temperature_follows_circulation():
    mgr = make_room_mgr()
    c = FakeClient()
    mgr._apply_fan_control(c, hp('cooling'), now=1000)
    mgr._apply_fan_control(c, hp('cooling'), now=1031)
    assert ('cmnd/vent_wz/POWER', 'ON') in c.pub
    assert SZ_ON in c.pub


def make_board_mgr():
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in CFG.items()}
    cfg['fan_control'] = dict(cfg['fan_control'], off_delay=120, fans=[
        {'type': 'fan_remote', 'name': 'WK Fan', 'device': 'fan-control-3', 'channel': 1,
         'speed': 40, 'heating': True, 'cooling': False}])
    cfg['device_state_file'] = tempfile.mkdtemp() + '/devices.json'
    return tm.Manager(cfg)


BOARD_TOPIC = 'fan-control/fan-control-3/1/speed/set'


def test_fan_remote_runs_at_its_speed_with_the_same_delays_as_a_plug():
    mgr = make_board_mgr()
    c = FakeClient()
    mgr._apply_fan_control(c, hp('heating'), now=1000)
    assert c.pub == [(BOARD_TOPIC, '0')]               # state unknown: told it is off
    c.pub.clear()
    mgr._apply_fan_control(c, hp('heating'), now=1031)  # past on_debounce
    assert c.pub == [(BOARD_TOPIC, '40')]
    c.pub.clear()
    mgr._apply_fan_control(c, hp('heating'), now=1100)  # no change, no publish
    mgr._apply_fan_control(c, hp('off'), now=1110)      # held during off_delay
    assert c.pub == []
    mgr._apply_fan_control(c, hp('off'), now=1231)
    assert c.pub == [(BOARD_TOPIC, '0')]


def test_fan_remote_heating_only_stays_off_while_cooling():
    mgr = make_board_mgr()
    c = FakeClient()
    mgr._apply_fan_control(c, hp('cooling'), now=1000)
    mgr._apply_fan_control(c, hp('cooling'), now=1031)
    assert c.pub == [(BOARD_TOPIC, '0')]


def test_fan_remote_board_back_online_is_told_again(monkeypatch):
    class Msg:
        topic = 'fan-control/fan-control-3/status'
        payload = b'online'

    mgr = make_board_mgr()
    c = FakeClient()
    mgr._apply_fan_control(c, hp('heating'), now=1000)
    mgr._apply_fan_control(c, hp('heating'), now=1031)
    c.pub.clear()
    monkeypatch.setattr(mgr, 'heatpump_state', lambda: hp('heating'))
    mgr.on_message(c, None, Msg)
    assert c.pub == [(BOARD_TOPIC, '40')]

    c.pub.clear()
    Msg.payload = b'offline'
    mgr.on_message(c, None, Msg)
    assert c.pub == []


def test_plug_with_unknown_state_is_still_left_alone():
    mgr = make_mgr()
    c = FakeClient()
    mgr._apply_fan_control(c, hp('off'), now=1000)
    assert c.pub == []


def test_stale_open_window_does_not_stop_the_fan_after_a_restart():
    """A sensor silent past its limit is unknown, also right after a restart."""
    mgr = make_room_mgr()
    mgr.room_windows['Schlafzimmer'] = ['SZ Fenster']
    mgr.sensor_state['SZ Fenster'] = {'contact': False}
    mgr.sensor_seen['SZ Fenster'] = '2020-01-01T00:00:00'
    assert not mgr._room_window_open('Schlafzimmer')
    mgr.sensor_seen['SZ Fenster'] = tm.iso_now()
    assert mgr._room_window_open('Schlafzimmer')
    mgr.sensor_seen['SZ Fenster'] = None          # no report yet: trusted from service start
    assert mgr._room_window_open('Schlafzimmer')


# --- fan-remote day/night levels (3.4.0) ---------------------------------------

JULIANS = {'day_hour': '06:00', 'day_temperature': 22.5,
           'night_hour': '23:00', 'night_temperature': 20.5}
JB_TOPIC = 'fan-control/fan-control-1/1/'


def make_day_night_mgr(**fan):
    cfg = {k: (dict(v) if isinstance(v, dict) else v) for k, v in CFG.items()}
    cfg['thermostats'] = {'Julians': dict(JULIANS)}
    f = {'type': 'fan_remote', 'name': 'Julians Lüfter', 'device': 'fan-control-1',
         'channel': 1, 'room': 'Julians', 'heating': True, 'cooling': False}
    f.update(fan)
    cfg['fan_control'] = dict(cfg['fan_control'], off_delay=0, fans=[f])
    cfg['device_state_file'] = tempfile.mkdtemp() + '/devices.json'
    return tm.Manager(cfg)


def at(hour, minute=0):
    """Epoch for a local wall-clock time on a fixed day."""
    import time
    return time.mktime((2026, 11, 26, hour, minute, 0, 0, 0, -1))


def test_fan_remote_preset_follows_the_room_day_night_schedule():
    mgr = make_day_night_mgr(preset='high', night_preset='medium')
    c = FakeClient()
    t = at(22, 50)
    mgr._apply_fan_control(c, hp('heating'), now=t)
    mgr._apply_fan_control(c, hp('heating'), now=t + 31)   # past on_debounce
    assert c.pub[-1] == (JB_TOPIC + 'preset/set', 'high')
    c.pub.clear()
    mgr._apply_fan_control(c, hp('heating'), now=t + 120)  # still day: no repeat
    assert c.pub == []
    mgr._apply_fan_control(c, hp('heating'), now=at(23, 0))
    assert c.pub == [(JB_TOPIC + 'preset/set', 'medium')]
    c.pub.clear()
    mgr._apply_fan_control(c, hp('heating'), now=at(23, 30))
    assert c.pub == []
    mgr._apply_fan_control(c, hp('off'), now=at(23, 40))
    assert c.pub == [(JB_TOPIC + 'speed/set', '0')]       # off is always speed 0


def test_fan_remote_night_speed_and_day_fallback():
    mgr = make_day_night_mgr(speed=90, night_speed=60)
    assert mgr._fan_remote_level(mgr.fans[0], time_lt(12)) == ('speed', 90)
    assert mgr._fan_remote_level(mgr.fans[0], time_lt(3)) == ('speed', 60)
    # no night value: the day value all day
    mgr = make_day_night_mgr(preset='low')
    assert mgr._fan_remote_level(mgr.fans[0], time_lt(3)) == ('preset', 'low')
    # no room schedule: always the day value
    mgr = make_day_night_mgr(room=None, speed=50, night_speed=20)
    assert mgr._fan_remote_level(mgr.fans[0], time_lt(3)) == ('speed', 50)


def time_lt(hour):
    import time
    return time.localtime(at(hour))


def test_room_fan_chart_scales_each_fan_on_its_own():
    """A room with a cooling plug and a heating board: the plug's 0/1 is scaled to
    percent, the board's speed is already percent."""
    mgr = make_day_night_mgr(preset='high')
    mgr.fans.append({'type': 'zigbee', 'name': 'NZ2 Julians Lüfter', 'room': 'Julians'})
    spec = mgr._room_fan_chart('Julians')
    assert spec['scale'] == {'fan_control_1_fan_1_speed': 1.0,
                             'nz2_julians_lufter': 100.0}
    assert set(spec['entities']) == set(spec['scale'])


def make_manual_mgr():
    mgr = make_day_night_mgr(preset='high')
    mgr.thermostats['Julians']['type'] = 'TRVZB'
    mgr.thermostat_types = {'TRVZB': {
        'schedule_mode': {'system_mode': 'auto'},
        'manual_marker': {'field': 'system_mode', 'equals': 'heat'},
        'cooling_open': {'system_mode': 'heat', 'occupied_heating_setpoint': 34}}}
    return mgr


def test_manual_setpoint_is_the_fan_target_when_heating():
    """Julians 2026-11-26: set by hand to 24.5; at 21.9 the schedule's 22.5 would
    stop the fan, the valve's own 24.5 keeps it running."""
    mgr = make_manual_mgr()
    fan, lt = mgr.fans[0], time_lt(12)
    mgr.last_state['Julians'] = {'system_mode': 'heat', 'occupied_heating_setpoint': 24.5,
                                 'local_temperature': 21.9}
    assert mgr._manual_setpoint('Julians') == 24.5
    assert mgr._fan_room_gate(fan, 'heating', lt)
    # on schedule again: the schedule's 22.5 applies, 21.9 is close enough
    mgr._fan_gate.clear()
    mgr.last_state['Julians'] = {'system_mode': 'auto', 'occupied_heating_setpoint': 22.5,
                                 'local_temperature': 21.9}
    assert mgr._manual_setpoint('Julians') is None
    assert not mgr._fan_room_gate(fan, 'heating', lt)


def test_manual_setpoint_ignored_when_off_or_cooling():
    mgr = make_manual_mgr()
    mgr.last_state['Julians'] = {'system_mode': 'off', 'occupied_heating_setpoint': 24.5,
                                 'local_temperature': 21.9}
    assert mgr._manual_setpoint('Julians') is None
    mgr.last_state['Julians'] = {'system_mode': 'heat', 'occupied_heating_setpoint': 24.5,
                                 'local_temperature': 21.9}
    # cooling uses the cool target, never a manual heating setpoint
    mgr.season_cfg = {'cool_target': 21}
    mgr._fan_gate.clear()
    assert mgr._fan_room_gate(mgr.fans[0], 'cooling', time_lt(12)) is False
