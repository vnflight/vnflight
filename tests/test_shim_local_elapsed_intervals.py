"""Wall corrections do not change local pacing, retry or watchdog budgets."""
import builtins
import json
import threading
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions, SHIM_PROTOCOL_VERSION
from test_nvl_scroll_origin import SDK, environment


@pytest.mark.parametrize('origin', [0.0, 500.0])
@pytest.mark.parametrize('wall_jump', [-3600, 3600])
@pytest.mark.parametrize('recovers', [False, True])
def test_registration_has_one_elapsed_budget_and_a_stable_epoch_receipt(origin, wall_jump, recovers):
    elapsed, wall, calls, receipts = [origin], [1700000000.0], [], []
    def sleep(delay):
        elapsed[0] += delay
    clock = NS(time=lambda: wall[0], sleep=sleep)
    def urlopen(request, timeout):
        calls.append((request.data, timeout, elapsed[0]))
        assert timeout <= origin + 1 - elapsed[0] + 1e-9
        elapsed[0] += min(.1, timeout)
        wall[0] += wall_jump
        if recovers and len(calls) == 2:
            return NS(read=lambda: json.dumps(dict(slot_id=7, shim_protocol_version=SHIM_PROTOCOL_VERSION)).encode())
        raise OSError('still starting')
    config = NS(enabled=True, shim_token='fixture-token', _launch_file={'launch_id': 'fixture'})
    client = NS(_cfg=config, game_id='fixture', _source_id='same-shim', _predecessors=[],
                slot_id=None, _outbox_condition=threading.Condition(),
                _screenshot_outbox_condition=threading.Condition(),
                _admin_url=lambda path: path, _auth_headers=lambda: {})
    ns = load_shim_functions('assign_slot', namespace={
        '__import__': lambda name, *a, **kw: clock if name == 'time' else builtins.__import__(name, *a, **kw),
        '_VNF_HAS_URLLIB': True, '_VNFLIGHT_SHIM_PROTOCOL_VERSION': SHIM_PROTOCOL_VERSION,
        '_vnf_is_legacy': False, '_vnf_elapsed_time': lambda: elapsed[0],
        '_vnf_urllib_request': NS(Request=lambda url, **kw: NS(**kw), urlopen=urlopen),
        '_vnf_record_launch_registration': lambda *a, **kw: receipts.append((a, kw)),
    })
    assert ns['assign_slot'](client, disable_on_failure=True, retry_window=1) is recovers
    assert len(calls) == (2 if recovers else 3)
    assert len({body for body, _, _ in calls}) == 1
    assignment = json.loads(calls[0][0])
    assert assignment['registration_retry_until'] == 1700000001.0
    assert assignment['shim_instance'] == 'same-shim'
    assert elapsed[0] == pytest.approx(origin + (.45 if recovers else 1.0))
    assert receipts[-1][0][1] == ('assigned' if recovers else 'failed')
    assert client.slot_id == (7 if recovers else None)


@pytest.mark.parametrize('origin', [0.0, 500.0])
@pytest.mark.parametrize('wall_jump', [-3600, 3600])
@pytest.mark.parametrize('version', SDK)
def test_scroll_distance_and_bottom_grace_follow_elapsed_time(version, origin, wall_jump):
    ns, vp, _, elapsed, _ = environment(version, value=0, limit=100, delay=1, speed=10)
    elapsed[0] = origin
    wall = [1700000000.0]
    ns['_vnf_time'] = NS(time=lambda: wall[0])
    tick, busy = ns['_vnf_nvl_auto_scroll_tick'], ns['_vnf_nvl_scroll_in_progress']
    assert not busy()
    tick()
    assert busy()
    wall[0] += wall_jump
    elapsed[0] = origin + 1.5
    tick()
    assert vp.yadjustment.value == pytest.approx(5)
    elapsed[0] = origin + 11
    tick()
    assert vp.yadjustment.value == 100 and busy()
    wall[0] -= 2 * wall_jump
    elapsed[0] = origin + 12.99
    assert busy()
    elapsed[0] = origin + 13
    assert not busy()
    # A user viewport edit rebases pacing on the same clock.
    vp.yadjustment.change(20)
    ns['_vnf_rebase_nvl_scroll'](vp.yadjustment)
    elapsed[0] += 1.5
    tick()
    assert vp.yadjustment.value == pytest.approx(25)


@pytest.mark.parametrize('wall_jump', [-3600, 3600])
def test_bottom_grace_can_begin_at_clock_origin_zero(wall_jump):
    ns, _, _, elapsed, _ = environment(next(iter(SDK)))
    elapsed[0] = 0.0
    wall = [1700000000.0]
    ns['_vnf_time'] = NS(time=lambda: wall[0])
    ns['_vnf_nvl_auto_scroll_tick']()
    assert ns['_vnf_nvl_scroll_in_progress']()
    wall[0] += wall_jump
    elapsed[0] = 2.0
    assert not ns['_vnf_nvl_scroll_in_progress']()


@pytest.mark.parametrize('origin', [0.0, 500.0])
@pytest.mark.parametrize('wall_jump', [-3600, 3600])
def test_poller_heartbeat_expires_once_on_elapsed_time(origin, wall_jump):
    elapsed, wall, scrapes = [origin], [1700000000.0], []
    ns = load_shim_functions('_vnf_poller_scrape_tick', '_vnf_poller_timers_live', namespace={
        '_vnf_elapsed_time': lambda: elapsed[0], '_vnf_time': NS(time=lambda: wall[0]),
        '_vnf_poller_timer_tick': [None], '_VNF_POLLER_TIMER_STALE_S': .6,
        '_vnf_engine_entry': lambda fn: fn(), '_vnf_scrape_visible_screens': lambda: scrapes.append(elapsed[0]),
        'renpy': NS(exports=NS(get_screen=lambda name: object())),
    })
    live = ns['_vnf_poller_timers_live']
    assert not live()
    ns['_vnf_poller_scrape_tick']()
    assert live() and scrapes == [origin]
    wall[0] += wall_jump
    elapsed[0] = origin + .59
    assert live()
    elapsed[0] = origin + .61
    assert not live()


@pytest.mark.parametrize('kind,interval,field,observer', [
    ('_vnf_6x_scrape_tick', .3, '_vnf_6x_scrape_last', '_vnf_scrape_visible_screens'),
    ('_vnf_6x_context_tick', .5, '_vnf_6x_ctx_last', '_vnf_detect_context'),
])
@pytest.mark.parametrize('wall_jump', [-3600, 3600])
def test_legacy_observation_throttle_survives_wall_adjustment(kind, interval, field, observer, wall_jump):
    elapsed, wall, observations = [0.0], [1700000000.0], []
    ns = load_shim_functions(kind, namespace={
        '_vnf_elapsed_time': lambda: elapsed[0], '_vnf_time': NS(time=lambda: wall[0]),
        field: [None], observer: lambda: observations.append(elapsed[0]),
    })
    ns[kind]()
    assert observations == [0.0]
    wall[0] += wall_jump
    elapsed[0] = interval - .01
    ns[kind]()
    assert observations == [0.0]
    elapsed[0] = interval + .01
    ns[kind]()
    assert observations == [0.0, interval + .01]


@pytest.mark.parametrize('wall_jump', [-3600, 3600])
def test_loop_warning_is_ten_elapsed_seconds_after_interaction(wall_jump):
    elapsed, wall, warnings, native = [0.0], [1700000000.0], [], []
    ns = load_shim_functions('_vnf_reset_loop_counter', '_vnf_patched_check_infinite_loop', namespace={
        '_vnf_elapsed_time': lambda: elapsed[0], '_vnf_time_module': NS(time=lambda: wall[0]),
        '_vnf_cil_orig': lambda: native.append(True), 'vnf_player': NS(enabled=True),
        '_vnf_loop_last_interact': [None], '_vnf_loop_check_count': [0], '_vnf_loop_warned': [False],
        'renpy': NS(write_log=warnings.append, game=NS(context=lambda: NS(current='fixture'))),
    })
    ns['_vnf_reset_loop_counter']()
    wall[0] += wall_jump
    elapsed[0] = 9.99
    ns['_vnf_loop_check_count'][0] = 4999
    ns['_vnf_patched_check_infinite_loop']()
    assert not warnings
    elapsed[0] = 10.0
    ns['_vnf_loop_check_count'][0] = 5999
    ns['_vnf_patched_check_infinite_loop']()
    assert len(warnings) == 1 and '10.0s' in warnings[0]
    ns['_vnf_loop_check_count'][0] = 6999
    ns['_vnf_patched_check_infinite_loop']()
    assert len(warnings) == 1 and len(native) == 3


def test_the_loop_warning_never_raises_into_the_game(monkeypatch):
    import traceback
    log = []
    ns = load_shim_functions('_vnf_patched_check_infinite_loop', namespace={
        '_vnf_elapsed_time': lambda: 60.0, '_vnf_cil_orig': lambda: None, 'vnf_player': NS(enabled=True),
        '_vnf_loop_last_interact': [0.0], '_vnf_loop_check_count': [5999], '_vnf_loop_warned': [False],
        'renpy': NS(write_log=log.append, game=NS(context=lambda: NS(current='fixture'))),
    })
    # Python 2 returns the source line as bytes, whatever its characters.
    monkeypatch.setattr(traceback, 'format_stack', lambda: ['File "game/day.rpy"\n  \u00e9t\u00e9()'.encode('utf-8')])
    ns['_vnf_patched_check_infinite_loop']()
    assert ns['_vnf_loop_warned'] == [True] and '\u00e9t\u00e9()' in log[0]

    def broken():
        raise UnicodeDecodeError('ascii', b'x', 0, 1, 'source line')
    monkeypatch.setattr(traceback, 'format_stack', broken)
    ns['_vnf_loop_warned'][0] = False
    ns['_vnf_loop_check_count'][0] = 6999
    ns['_vnf_patched_check_infinite_loop']()
    assert ns['_vnf_loop_warned'] == [True] and len(log) == 1


@pytest.mark.parametrize('wall_jump', [-3600, 3600])
def test_dialogue_owner_and_auto_advance_share_elapsed_pacing(wall_jump):
    from test_advance_attribution import dialogue
    p, wall, _, say, _, _ = dialogue('8.5.2')
    elapsed, ended = [0.0], []
    p.ns['_vnf_elapsed_time'] = lambda: elapsed[0]
    p.ns['_vnf_effective_dialogue_advance_mode'] = lambda: 'text'
    p.ns['vnf_player'].auto_advance_delay = 1
    p.renpy.exports.end_interaction = ended.append
    def observe():
        assert p.runtime.say_owner['started'] == 0.0
        wall[0] += wall_jump
        elapsed[0] = .99
        p.ns['_vnf_periodic_auto_advance']()
        assert not ended
        elapsed[0] = 1.01
        p.ns['_vnf_periodic_auto_advance']()
        assert ended == [True]
    say('Read once', observe)


@pytest.mark.parametrize('wall_jump', [-3600, 3600])
def test_screenshot_throttle_survives_clock_adjustment(wall_jump):
    from test_shim_static import _FakeClock, _RecordingClient, _screenshot_namespace, _screenshot_player
    clock, calls, wall = _FakeClock(), [], [1700000000.0]
    clock.now = 0.0
    ns, _ = _screenshot_namespace(clock, _RecordingClient(), _screenshot_player(),
        lambda: calls.append(clock.now) or str(clock.now).encode())
    ns['_vnf_time'] = NS(time=lambda: wall[0])
    tick = ns['_vnf_capture_screenshot']
    tick()
    assert calls == [0.0]
    wall[0] += wall_jump
    clock.now = .99
    tick()
    assert calls == [0.0]
    clock.now = 1.01
    tick()
    assert calls == [0.0, 1.01]


@pytest.mark.parametrize('kind,field,observer', [
    ('_vnf_6x_scrape_tick', '_vnf_6x_scrape_last', '_vnf_scrape_visible_screens'),
    ('_vnf_6x_context_tick', '_vnf_6x_ctx_last', '_vnf_detect_context'),
])
def test_legacy_observers_preserve_native_control_flow(kind, field, observer):
    class Jump(Exception):
        pass

    def transfer():
        raise Jump()

    ns = load_shim_functions(kind, '_vnf_observer_hook', namespace={
        'vnf_player': NS(enabled=True), '_VNF_CONTROL_EXCEPTIONS': (Jump,),
        field: [None], observer: transfer})
    with pytest.raises(Jump):
        ns['_vnf_observer_hook'](ns[kind])()
