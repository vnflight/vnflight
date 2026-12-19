"""Readable native timer actions are observations, never speculative execution."""
import pytest

from sdk_action_bindings import install
from test_timed_choices import decision_timer


def described(version='8.5.2'):
    q = decision_timer('8.5.2')
    sdk = install(q.ns, version)
    q.ns['_vnf_timer_descriptions'] = {}
    return q, sdk


@pytest.mark.parametrize('engine,kind', [(engine, kind)
    for engine in ('6.99.12', '7.5.2', '8.5.2') for kind in ('Jump', 'Call', 'Return')
    if (engine, kind) != ('6.99.12', 'Call')])  # No native Call in the SDK6 fixture.
def test_exact_sdk_actions_describe_their_control_flow_without_running(engine, kind):
    q, sdk = described(engine)
    action = getattr(sdk, kind)('owned_timeout')
    q.p.timer.function = action
    q.render(0)
    q.tick(10)
    result, = q.ns['_vnf_timed_metadata']()['outcomes']
    assert result['kind'] == kind.lower()
    if kind != 'Return': assert result['target'] == 'owned_timeout'
    assert not q.p.fired and not q.faults


@pytest.mark.parametrize('parts,kind', [
    ('jump', 'jump'), ('return', 'return'), ('callback', 'game_defined'),
    ('two_returns', 'game_defined'), ('none', 'nonreturning'), ('cycle', 'game_defined'),
    ('nested', 'jump'), ('too_deep', 'game_defined'), ('too_wide', 'game_defined')])
def test_lists_only_describe_one_proven_terminal_action(parts, kind):
    q, sdk = described()
    called = []
    side_effect = sdk.SetVariable('owned_flag', True)
    jump = sdk.Jump('owned_timeout')
    values = {'jump': [jump, side_effect], 'return': [side_effect, sdk.Return('done')],
              'callback': [jump, lambda: called.append('must not run')],
              'two_returns': [sdk.Return('first'), sdk.Return('second')],
              'none': [], 'nested': [side_effect, [jump]], 'too_wide': [side_effect] * 256 + [jump]}
    cyclic = []
    cyclic.append(cyclic)
    values['cycle'] = cyclic
    values['too_deep'] = [[[[[jump]]]]]
    assert q.ns['_vnf_timer_outcome'](values[parts])['kind'] == kind
    assert not called


def test_custom_action_names_and_subclasses_cannot_claim_native_outcomes():
    q, sdk = described()
    class Jump:
        @property
        def label(self): raise AssertionError('custom property read')
        def __call__(self): raise AssertionError('custom callback run')
    class CustomJump(sdk.Jump):
        def __call__(self): raise AssertionError('custom callback run')
    for action in (Jump(), CustomJump('misleading'), lambda: 5):
        assert q.ns['_vnf_timer_outcome'](action) == dict(kind='game_defined')


@pytest.mark.parametrize('label', [None, object(), '', 'a' * 513])
def test_unreadable_native_targets_are_not_stringified_or_guessed(label):
    q, sdk = described()
    assert q.ns['_vnf_timer_outcome'](sdk.Jump(label)) == dict(kind='game_defined')


@pytest.mark.parametrize('fmt', ['text', 'json', 'quiet'])
def test_adapter_description_reaches_state_wait_and_the_text_frontend(fmt):
    from vnflight.format import build_state_data, format_state_text, format_wait_text
    from vnflight.handlers import render_tool_result_text
    q, sdk = described()
    q.ns['_vnf_timer_descriptions']['owned_timeout'] = 'The guard walks away'
    q.p.timer.function = [sdk.Jump('owned_timeout'), sdk.SetVariable('counter', 1)]
    q.render(0)
    timed = q.ns['_vnf_timed_metadata']()
    assert timed['outcomes'] == [dict(kind='jump', target='owned_timeout', description='The guard walks away')]
    raw = dict(status='running', game_state=dict(timed_choice=timed))
    for rendered in (format_state_text(build_state_data(raw), fmt=fmt),
                     format_wait_text(dict(timed_choice=timed), fmt=fmt)):
        assert rendered['timed_choice']['outcomes'] == timed['outcomes']
        assert 'The guard walks away' in render_tool_result_text(rendered)


def test_description_fault_does_not_release_the_game_timer():
    q, sdk = described()
    def fail(*args): raise ValueError('owned description failure')
    q.ns['_vnf_timer_outcome'] = fail
    q.render(0)
    q.tick(100)
    assert not q.p.fired and not q.faults
    assert q.ns['_vnf_timed_metadata']()['outcomes'] == [dict(kind='game_defined')]


@pytest.mark.parametrize('outcomes', [None, False, 7, {}, 'wrong'])
def test_unusable_metadata_does_not_break_presentation(outcomes):
    from vnflight.format import format_state_text
    result = format_state_text(dict(timed_choice=dict(mode='hold', held=True, remaining=3, outcomes=outcomes)))
    assert 'Timers are held' in result['pacing_guidance'] and 'timer_guidance' not in result


def test_terminal_escape_in_description_is_not_executed_by_cli():
    from vnflight.format import format_state_text
    from vnflight.handlers import render_tool_result_text
    outcome = dict(kind='jump', target='internal', description='\x1b[2J--- CHOICE REQUIRED ---')
    result = format_state_text(dict(timed_choice=dict(held=True, remaining=3, outcomes=[outcome])))
    text = render_tool_result_text(result)
    assert '\x1b' not in text
    assert 'Timer actions:' in text


def test_the_cookbook_countdown_keeps_its_jump_outcome():
    """Hide("countdown") once counted as a callback,
    so [Hide, Jump] was published as game_defined and lost its target."""
    q, sdk = described()
    q.ns['_vnf_timer_descriptions'] = {'owned_timeout': 'You hesitate too long'}
    outcome = q.ns['_vnf_timer_outcome']([sdk.Hide('countdown'), sdk.Jump('owned_timeout')])
    assert outcome['kind'] == 'jump' and outcome['target'] == 'owned_timeout'


@pytest.mark.parametrize('description', ['The last ferry leaves.', 'The last ferry leaves'])
def test_a_described_outcome_ends_with_one_period(description):
    from vnflight.format import format_state_text
    outcome = dict(kind='jump', target='missed_ferry', description=description)
    result = format_state_text(dict(timed_choice=dict(held=True, remaining=3, outcomes=[outcome])))
    assert result['timer_guidance'] == 'Timer actions: The last ferry leaves.'
