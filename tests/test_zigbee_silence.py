"""Zigbee liveness: a silent network while z2m runs (hung coordinator)."""
import tempfile

import thermostat_monitor as tm


def make_mgr(**alerts):
    cfg = {'mqtt': {'base_topic': 'zigbee2mqtt'},
           'alerts': dict({'enabled': False}, **alerts),
           'thermostats': {},
           'device_state_file': tempfile.mkdtemp() + '/devices.json'}
    return tm.Manager(cfg)


class Msg:
    def __init__(self, topic, payload=b'{}', retain=False):
        self.topic, self.payload, self.retain = topic, payload, retain


class Client:
    def __init__(self):
        self.subs, self.pub = [], []

    def subscribe(self, t):
        self.subs.append(t)

    def publish(self, *a, **k):
        self.pub.append(a)


def test_device_topics_only():
    mgr = make_mgr()
    assert mgr._is_zigbee_device_topic('zigbee2mqtt/UG Ost Plug')
    assert not mgr._is_zigbee_device_topic('zigbee2mqtt/bridge')
    assert not mgr._is_zigbee_device_topic('zigbee2mqtt/bridge/health')
    assert not mgr._is_zigbee_device_topic('zigbee2mqtt/UG Ost Plug/availability')
    assert not mgr._is_zigbee_device_topic('fan-control/fan-control-1/status')


def test_silence_opens_after_the_limit_and_clears_on_a_live_report():
    mgr = make_mgr()
    mgr.start_ts = 1000.0
    assert mgr._zigbee_silence_issue(1000 + 300) is None       # grace from start
    iss = mgr._zigbee_silence_issue(1000 + 301)
    assert iss.key == 'zigbee:silent' and iss.severity == 'critical'
    assert 'since this service started' in iss.detail

    mgr.on_message(Client(), None, Msg('zigbee2mqtt/UG Ost Plug'))
    import time
    now = time.time()
    assert mgr._zigbee_silence_issue(now + 10) is None
    iss = mgr._zigbee_silence_issue(now + 360)
    assert iss and '6 min' in iss.detail and 'last device report at' in iss.detail


def test_retained_bridge_and_availability_are_no_life_sign():
    mgr = make_mgr()
    c = Client()
    mgr.on_message(c, None, Msg('zigbee2mqtt/UG Ost Plug', retain=True))
    mgr.on_message(c, None, Msg('zigbee2mqtt/bridge/state', b'{"state":"online"}'))
    mgr.on_message(c, None, Msg('zigbee2mqtt/UG Ost Plug/availability', b'{"state":"online"}'))
    assert mgr.zigbee_last_msg is None


def test_check_can_be_switched_off_and_then_does_not_subscribe():
    mgr = make_mgr(zigbee_silence=0)
    mgr.start_ts = 0
    assert mgr._zigbee_silence_issue(10 ** 6) is None
    c = Client()
    mgr.on_connect(c, None, None, 0)
    assert 'zigbee2mqtt/+' not in c.subs
    mgr = make_mgr()
    c = Client()
    mgr.on_connect(c, None, None, 0)
    assert 'zigbee2mqtt/+' in c.subs


def test_silence_is_in_collect_issues():
    mgr = make_mgr()
    mgr.start_ts = 0
    import time
    keys = [i.key for i in mgr.collect_issues('heating', 10 ** 6, time.localtime(), None)]
    assert 'zigbee:silent' in keys
