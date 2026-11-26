"""Run each SDK's actual pause body through the shim's pacing wrappers."""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


ENGINES = json.loads((Path(__file__).parent / 'fixtures/engine_pause.json').read_text(encoding='utf-8'))


@pytest.mark.parametrize('version', ENGINES)
@pytest.mark.parametrize('mode', ['hybrid', 'external', 'fast_forward'])
@pytest.mark.parametrize('checkpoint', ['default', False, True, 'positional_false', 'positional_none'])
@pytest.mark.parametrize('ending', ['timer', 'game_false', 'fixed_rollback_false'])
def test_pacing_preserves_native_bare_checkpoint_and_rollforward(version, mode, checkpoint, ending):
    checkpoints, behavior, interactions, timers = [], [], [], []
    class Jump(Exception): pass
    class Call(Exception): pass
    context = object()
    config = NS(skipping=None, pause_after_rollback=False, implicit_with_none=False)
    engine = NS(config=config, store=NS(_dismiss_pause=True),
        game=NS(context=lambda: context, after_rollback=ending == 'fixed_rollback_false', CallException=Call,
                JumpException=Jump, interface=NS(do_with=lambda *a: None)),
        exports=NS(roll_forward_info=lambda: False if ending == 'fixed_rollback_false' else None, mode=lambda mode: None,
                   checkpoint=lambda value, **kw: checkpoints.append((value, kw))),
        audio=NS(music=NS(get_delay=lambda value: None)),
        ui=NS(saybehavior=lambda **kw: behavior.append(kw),
              pausebehavior=lambda delay, value, **kw: timers.append((delay, value, kw))))
    def interact(**kwargs):
        interactions.append(kwargs)
        if ending == 'fixed_rollback_false':
            assert kwargs['roll_forward'] is False
        return timers[-1][1] if ending == 'timer' else False
    ns = load_shim_functions('_vnf_pause_wrapper', '_vnf_wrap_interact_rewind_hold', namespace={
        'renpy': engine, '_vnf_is_renpy6': version.startswith('6.'),
        'vnf_player': NS(enabled=True, fast_forward=mode == 'fast_forward',
            allow_user_override=mode != 'external', pause_timeout=5.0, reading_cps=0),
        '_vnf_log': lambda message: None, '_vnf_client': NS(push_event=lambda event: None),
        '_vnf_observe_rollback_resume': lambda: None,
        '_vnf_claim_interact_rewind_hold': lambda: None,
        '_vnf_release_rewind_hold': lambda hold: None,
        '_VNFPublicCallable': lambda fn, *args: fn,
    })
    native = {'renpy': engine}
    exec(ENGINES[version]['source'], native)
    ns['_vnf_original_pause'] = native['pause']
    engine.ui.interact = ns['_vnf_wrap_interact_rewind_hold'](interact)
    args, kwargs = [], {}
    if checkpoint in ('positional_false', 'positional_none'):
        index = native['pause'].__code__.co_varnames.index('checkpoint')
        args = [None, None, None, False] + ([False] if index == 5 else [])
        args.append(False if checkpoint == 'positional_false' else None)
    elif checkpoint != 'default':
        kwargs['checkpoint'] = checkpoint
    expected_result = mode != 'fast_forward' and ending == 'timer'
    assert ns['_vnf_pause_wrapper'](*args, **kwargs) is expected_result
    expected_checkpoint = checkpoint not in (False, 'positional_false')
    assert bool(checkpoints) is expected_checkpoint
    if checkpoints:
        assert checkpoints[0][0] is expected_result
        assert checkpoints[0][1]['keep_rollback'] is True
        assert checkpoints[0][1].get('hard', True) is True
    delay = 5.0 if mode == 'hybrid' else 0.0
    assert timers == [(delay, mode != 'fast_forward',
        {'modal': interactions[0]['pause_modal']} if 'pause_modal' in interactions[0] else {})]
    if not version.startswith('6.'):
        assert interactions[0]['pause'] is None
        assert behavior[0]['afm'] == ' '
    assert ns['_vnf_runtime'].pause_scopes == []
