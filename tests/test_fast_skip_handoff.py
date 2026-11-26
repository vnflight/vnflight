"""The engine, not the pre-call skip flag, decides whether a Say is shown."""
from types import SimpleNamespace as NS
import sys

import pytest

from test_auto_advance_ownership import harness, show


@pytest.mark.parametrize('mode', ['text', 'external'])
@pytest.mark.parametrize('seen,skip_unseen', [(False, False), (True, False), (False, True)])
@pytest.mark.parametrize('rewound', [False, True])
def test_engine_fast_skip_guard_owns_the_current_line(mode, seen, skip_unseen, rewound):
    ns, _, ended, _ = harness(mode)
    renpy, runtime = ns['renpy'], ns['_vnf_runtime']
    renpy.config = NS(skipping='fast')
    hold = dict(context=renpy.game.context(), claimed=False) if rewound else None
    runtime.rewind_hold = hold
    displayed = not seen and not skip_unseen

    def engine(who, what, interact=True):
        # character.display_say's native order (6/7/8): stop fast skip on
        # unseen text first, then bypass display callbacks if still skipping.
        if interact and not skip_unseen and not seen and renpy.config.skipping == 'fast':
            renpy.config.skipping = None
        if renpy.config.skipping == 'fast':
            ns['_vnf_periodic_auto_advance']()
            return 'skipped'
        show(ns)
        assert runtime.say_owner['shown']
        assert runtime.say_owner['hold'] is hold
        if hold:
            assert hold['claimed']
        ns['_vnf_periodic_auto_advance']()
        ns['_vnf_character_callback']('end', interact=True)
        return 'shown'

    result = ns['_vnf_wrap_display_say'](engine)(None, 'Unseen line')
    assert result == ('shown' if displayed else 'skipped')
    assert ended == ([True] if displayed and not rewound else [])
    assert runtime.rewind_hold is (None if displayed else hold)
    assert runtime.say_owner is None


def test_native_jump_after_fast_skip_handoff_leaves_rewind_hold_reclaimable():
    ns, _, ended, _ = harness()
    renpy, runtime = ns['renpy'], ns['_vnf_runtime']
    renpy.config = NS(skipping='fast')
    hold = runtime.rewind_hold = dict(context=renpy.game.context(), claimed=False)

    class NativeJump(BaseException):
        pass

    def engine(*args):
        renpy.config.skipping = None
        show(ns)
        assert hold['claimed']
        raise NativeJump()

    with pytest.raises(NativeJump):
        ns['_vnf_wrap_display_say'](engine)(None, 'Unseen line')
    assert runtime.rewind_hold is hold and not hold['claimed']
    assert runtime.say_owner is None and not ended


@pytest.mark.parametrize('jump', [False, True])
def test_partial_owner_setup_cleans_up_the_hold_it_already_claimed(jump):
    ns, _, _, _ = harness()
    renpy, runtime = ns['renpy'], ns['_vnf_runtime']
    renpy.config = NS(skipping=None)
    context = renpy.game.context
    hold = runtime.rewind_hold = dict(context=context(), claimed=False)
    failed, ran = [], []

    def one_failed_observation():
        if not failed and hold['claimed'] and sys._getframe(1).f_code.co_name == 'before':
            failed.append(True)
            raise RuntimeError('Owner query failed after the hold was claimed')
        return context()

    class NativeJump(BaseException):
        pass

    def engine(*args):
        ran.append(True)
        if jump:
            raise NativeJump()
        return 'native result'

    renpy.game.context = one_failed_observation
    wrapped = ns['_vnf_wrap_display_say'](engine)
    if jump:
        with pytest.raises(NativeJump):
            wrapped(None, 'Line')
        assert runtime.rewind_hold is hold and not hold['claimed']
    else:
        assert wrapped(None, 'Line') == 'native result'
        assert runtime.rewind_hold is None
    assert failed == ran == [True] and runtime.say_owner is None
