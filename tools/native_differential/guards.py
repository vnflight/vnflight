"""Public CLI/MCP steps for the owned retarget and preference policy cases."""
import asyncio
from copy import deepcopy
import time
from native_differential.observations import read_observation as observation, read_complete_async


async def exercise_guard(run, call):
    deadline = time.monotonic() + 40
    bar = control = None
    while time.monotonic() < deadline:
        state = await call('state', {})
        if state.get('unread_story'):
            # A called screen's own text is story the agent reads before its controls.
            state = await call('wait', {'timeout': 1})
        if run.case == 'binding_retarget':
            matches = [row for row in state.get('controls', []) if row.get('label') == 'Use item']
            if len(matches) == 1:
                control = matches[0]
                break
        else:
            bars = [row for row in state.get('input_controls', [])
                    if row.get('kind') == 'bar' and row.get('destination') == 'preference']
            if len(bars) == 1:
                bar = bars[0]
                break
        await asyncio.sleep(.1)
    evidence = run.project / 'guard-evidence.json'
    if run.case == 'binding_retarget':
        assert control is not None, state
        before = await read_complete_async(evidence)
        assert before and before['item'] == 'Potion' and before['used'] == [], before
        # The target's native hovered callback replaces its Function argument
        # after admission, without changing the visible numbered surface.
        run.record['guard_public'] = dict(before=before)
        refused = await call('act', dict(target=str(control['number']), wait=True,
                             action_nonce=run.driver+'-stale-binding'))
        tx = refused.get('transaction') or refused
        deadline = time.monotonic() + 30
        while tx.get('transaction_state') in ('accepted', 'applied') and time.monotonic() < deadline:
            refused = await call('wait', dict(action_nonce=tx['action_nonce'], timeout=10))
            tx = refused.get('transaction') or refused
        changed = await read_complete_async(evidence)
        run.record['guard_public'] = dict(before=before, changed=changed, refused=refused)
        assert tx.get('success') is False or tx.get('ok') is False, refused
        assert tx.get('reason') == 'binding_changed', refused
        assert not tx.get('execution_applied') and not tx.get('click_executed'), refused
        # The hover callback ran (it retargeted the item), so the receipt says
        # a mutation may have applied rather than "nothing ran".
        assert tx.get('mutation_may_have_applied') is True, refused
        assert changed and changed['item'] == changed['rendered_item'] == 'Herb' and changed['used'] == [], changed
        run.record['guard_public']['refusal_verified'] = True
        after = await read_complete_async(evidence)
        assert after['used'] == [], after
        # A fresh read and a fresh act must work. Refusing every act cannot pass.
        # Let the refusal's restart/publication finish before that new decision;
        # this is a read-side settle, never a retry of an act.
        await asyncio.sleep(.5)
        fresh = await call('state', {})
        matches = [row for row in fresh.get('controls', []) if row.get('label') == 'Use item']
        assert len(matches) == 1, fresh
        target = str(matches[0]['number'])
        run.record['guard_public'] = dict(before=before, changed=changed, refused=refused,
                                          after_refusal=after)
    else:
        assert bar is not None and bar['operations'] == [] and bar.get('read_only_reason'), state
        armed = await call('act', dict(target='Arm preference probe', wait=True,
                           action_nonce=run.driver+'-preference-arm'))
        tx = armed.get('transaction') or armed
        deadline = time.monotonic() + 30
        while tx.get('transaction_state') in ('accepted', 'applied') and time.monotonic() < deadline:
            armed = await call('wait', dict(action_nonce=tx['action_nonce'], timeout=10))
            tx = armed.get('transaction') or armed
        assert tx.get('success') is True and tx.get('transaction_state') == 'settled', armed
        before = await read_complete_async(evidence)
        assert before['preference_before'] == before['preference_now'], before
        # The public call binds a fresh decision after the arm callback's redraw.
        state = await call('state', {})
        bars = [row for row in state.get('input_controls', [])
                if row.get('kind') == 'bar' and row.get('destination') == 'preference']
        assert len(bars) == 1, state
        bar = bars[0]
        surface_before = deepcopy({key: state.get(key) for key in ('controls', 'input_controls')})
        requested = 5 if before['preference_now'] != 5 else 10
        attempt = dict(target=bar['label'], value=requested, wait=True,
                       action_nonce=run.driver+'-protected-preference')
        refused = await call('adjust', attempt)
        tx = refused.get('transaction') or refused
        assert tx.get('success') is False or tx.get('ok') is False or tx.get('error'), refused
        assert not tx.get('execution_applied') and not tx.get('adjustment_changed'), refused
        state_after = await call('state', {})
        surface_after = deepcopy({key: state_after.get(key) for key in ('controls', 'input_controls')})
        after = await read_complete_async(evidence)
        assert after['preference_now'] == before['preference_now'], after
        run.record['guard_public'] = dict(bar=bar, armed=armed, before=before, refused=refused,
            after_refusal=after, requested=requested, attempt=attempt,
            discovery_refusal_surfaces=dict(before=surface_before, after=surface_after))
        target = 'Finish preference probe'
    body = await call('act', dict(target=target, wait=True, action_nonce=run.driver+'-guard-finish'))
    tx = body.get('transaction') or body
    deadline = time.monotonic() + 30
    while tx.get('transaction_state') in ('accepted', 'applied') and time.monotonic() < deadline:
        body = await call('wait', dict(action_nonce=tx['action_nonce'], timeout=10))
        tx = body.get('transaction') or body
    assert tx.get('success') is True and tx.get('click_executed') is True, body
    assert tx.get('transaction_state') == 'settled', body
    run.record['receipts'].append(dict(case=run.case, body=body, nonce=tx['action_nonce'], controls={}))
