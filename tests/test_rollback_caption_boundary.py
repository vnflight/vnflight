"""A no-wait caption can restore after_rollback without rolling back again."""
from types import SimpleNamespace as NS
import pickle

import pytest

from test_shim_static import load_shim_functions


def runtime(legacy, exception_name, finish):
    restart = type(exception_name, (BaseException,), {})
    game = NS(after_rollback=False, log=NS(rolled_forward=False))
    modules = {}
    if exception_name == 'RollbackException':
        modules['renpy.rollback'] = NS(RollbackException=restart)
    else:
        game.RestartContext = restart

    def native():
        # 8.4+ restores the store after the public function raises. Older SDKs
        # raise RestartContext after restoring it. Neither calls the observer
        # until the restored statement starts.
        game.after_rollback = exception_name != 'RollbackException'
        raise restart()

    ns = load_shim_functions('_vnf_rollback_wrapper', '_vnf_observe_rollback_resume', namespace=dict(
        renpy=NS(game=game), vnf_player=NS(enabled=True), _vnf_is_renpy6=legacy,
        _vnf_original_rollback=native, _vnf_rollback_resume_seen=[False],
        _vnf_sys_mod=NS(modules=modules, _vnf_rollback_pending=[False]),
        _vnf_finish_rollback_resume=finish))

    def rollback():
        with pytest.raises(restart):
            ns['_vnf_rollback_wrapper']()
        game.after_rollback = True

    return ns, game, rollback


@pytest.mark.parametrize('legacy, exception_name', [
    (True, 'RestartContext'), (False, 'RestartContext'), (False, 'RollbackException')])
@pytest.mark.parametrize('no_wait', [False, True])
@pytest.mark.parametrize('periodic_ticks', [0, 1, 3])
def test_caption_flag_restore_does_not_announce_another_rollback(legacy, exception_name, no_wait, periodic_ticks):
    announced = []
    ns, game, rollback = runtime(legacy, exception_name, lambda: announced.append('rollback'))
    observe = ns['_vnf_observe_rollback_resume']
    for expected_count in (1, 2):
        rollback()
        entry_flag = game.after_rollback  # display_say saves this before interact.
        observe()  # Restored caption begins.
        game.after_rollback = False  # Interaction clears the flag before periodic.
        for _ in range(periodic_ticks):
            observe()
        if no_wait:
            game.after_rollback = entry_flag  # character.display_say no_wait path.
        observe()  # Following menu is armed; it is the same rollback.
        observe()
        assert len(announced) == expected_count


def test_failed_boundary_finish_is_not_retried_on_each_observation():
    announced = []
    def finish():
        announced.append('attempt')
        if len(announced) == 1:
            raise RuntimeError('injected observer failure')
    ns, game, rollback = runtime(False, 'RestartContext', finish)
    observe = ns['_vnf_observe_rollback_resume']
    rollback()
    with pytest.raises(RuntimeError, match='injected'):
        observe()
    for flag in (False, True, False, True):
        game.after_rollback = flag
        observe()
    assert announced == ['attempt']
    rollback()
    observe()
    assert announced == ['attempt', 'attempt']


def test_reentrant_finish_does_not_consume_a_queued_rollback_twice():
    announced = []
    def finish():
        announced.append('rollback')
        ns['_vnf_observe_rollback_resume']()
    ns, game, rollback = runtime(False, 'RestartContext', finish)
    rollback()
    rollback()
    ns['_vnf_observe_rollback_resume']()
    assert announced == ['rollback', 'rollback']


class NativeLog:
    def rollback(self, checkpoints=1, force=False, label=None, greedy=True,
                 on_load=False, abnormal=True):
        self.calls.append((checkpoints, force, label, greedy, on_load, abnormal))
        if self.error is not None:
            raise self.error
        return 'native return'


def log_runtime(monkeypatch, exception_name='RestartContext'):
    restart = type(exception_name, (BaseException,), {})
    game = NS(after_rollback=False, log=NativeLog())
    game.log.calls, game.log.error = [], restart()
    modules = {}
    if exception_name == 'RollbackException':
        modules['renpy.rollback'] = NS(RollbackException=restart)
    else:
        setattr(game, exception_name, restart)
    def cached_public(*args, **kwargs):
        return game.log.rollback(*args, **kwargs)
    announced = []
    ns = load_shim_functions('_vnf_wrap_log_rollback', '_vnf_rollback_wrapper',
                            '_vnf_observe_rollback_resume', '_vnf_save_original', namespace=dict(
        renpy=NS(game=game, store=NS(), config=NS()), vnf_player=NS(enabled=True),
        _vnf_is_renpy6=False, _vnf_original_rollback=cached_public,
        _vnf_rollback_resume_seen=[False],
        _vnf_sys_mod=NS(modules=modules, _vnf_rollback_pending=[False], _vnf_patch_originals={}),
        _vnf_finish_rollback_resume=lambda: announced.append('rollback')))
    original = ns['_vnf_save_original']('RollbackLog.rollback', NativeLog, 'rollback')
    monkeypatch.setattr(NativeLog, 'rollback', ns['_vnf_wrap_log_rollback'](original))
    return ns, game, cached_public, restart, announced


@pytest.mark.parametrize('exception_name', ['RestartContext', 'RestartTopContext', 'RollbackException'])
@pytest.mark.parametrize('entry', ['current_public', 'cached_public', 'log'])
@pytest.mark.parametrize('abnormal', [False, True])
def test_cached_and_current_rollback_share_exactly_one_boundary(monkeypatch, exception_name, entry, abnormal):
    ns, game, cached, restart, announced = log_runtime(monkeypatch, exception_name)
    call = {'current_public': ns['_vnf_rollback_wrapper'],
            'cached_public': cached, 'log': game.log.rollback}[entry]
    for number in (1, 2):
        with pytest.raises(restart) as raised:
            call(2, force=False, label='restored', abnormal=abnormal)
        assert raised.value is game.log.error
        assert ns['_vnf_runtime'].rollback_serial == number
        ns['_vnf_observe_rollback_resume']()
        # A no-wait line can restore this flag repeatedly; it is no new call.
        for flag in (False, True, False, True):
            game.after_rollback = flag
            ns['_vnf_observe_rollback_resume']()
        assert len(announced) == number
    assert game.log.calls == [(2, False, 'restored', True, False, abnormal)] * 2


@pytest.mark.parametrize('outcome', ['return', 'error', 'on_load_keyword', 'on_load_positional'])
def test_log_hook_preserves_nonrollback_calls_without_announcing(monkeypatch, outcome):
    ns, game, cached, restart, announced = log_runtime(monkeypatch)
    if outcome == 'return':
        game.log.error = None
        assert cached() == 'native return'
    else:
        if outcome == 'error':
            game.log.error = ValueError('native failure')
        with pytest.raises(type(game.log.error)) as raised:
            if outcome == 'on_load_positional':
                cached(0, True, 'loaded', False, True)
            else:
                cached(on_load=outcome == 'on_load_keyword')
        assert raised.value is game.log.error
    game.after_rollback = True
    ns['_vnf_observe_rollback_resume']()
    assert len(game.log.calls) == 1 and announced == []
    assert getattr(ns['_vnf_runtime'], 'rollback_serial', 0) == 0


def test_log_hook_reload_disabled_and_method_pickle_keep_native_contract(monkeypatch):
    ns, game, cached, restart, announced = log_runtime(monkeypatch)
    original = ns['_vnf_save_original']('RollbackLog.rollback', NativeLog, 'rollback')
    assert original is ns['_vnf_sys_mod']._vnf_patch_originals['RollbackLog.rollback']
    for enabled in (False, None):
        player = ns.pop('vnf_player') if enabled is None else ns['vnf_player']
        if enabled is False:
            player.enabled = False
        with pytest.raises(restart):
            cached()
    assert getattr(ns['_vnf_runtime'], 'rollback_serial', 0) == 0
    ns['vnf_player'] = NS(enabled=True)
    # Registry reinstall must not retain another shim callback underneath.
    monkeypatch.setattr(NativeLog, 'rollback', ns['_vnf_wrap_log_rollback'](original))
    with pytest.raises(restart):
        cached()
    assert ns['_vnf_runtime'].rollback_serial == 1
    game.log.error = None
    saved = pickle.dumps(game.log.rollback)
    assert pickle.loads(saved)() == 'native return'
    # The saved bound method is still loadable without the shim method installed.
    monkeypatch.setattr(NativeLog, 'rollback', original)
    assert pickle.loads(saved)() == 'native return'
