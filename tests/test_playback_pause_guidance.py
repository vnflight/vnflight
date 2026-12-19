"""Observed AFM-off is visible, without silently reclaiming preferences."""
import copy
from types import SimpleNamespace as NS

import pytest

from test_preference_ledger import preference_session
from screen_snapshot_helpers import snapshot_pipeline, Container, Text, Button, Return
from test_screen_snapshot_texts import tick
from test_handlers import MockClient, MockWaitResult
from vnflight import handlers
from vnflight.format import build_state_data, format_state_text, format_wait_text
from vnflight.client import actionable_state_snapshot
from vnflight import format as vnflight_format


PAUSED = dict(auto_advance_requested=True, mode='afm', native_afm_enabled=False,
              pause_reason='native_afm_disabled', line_awaits_click=False)


@pytest.mark.parametrize('fmt', ['text', 'json', 'quiet'])
def test_bare_pause_held_for_decisions_explains_why_waiting_will_not_finish(fmt, monkeypatch):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    status = dict(PAUSED, pause_reason='decision_controls')
    data = build_state_data(dict(status='running', game_state={'playback_status': status}))
    for result in (format_state_text(data, fmt=fmt),
                   format_wait_text(dict(playback_status=status), fmt=fmt)):
        assert result['playback_status'] == status
        assert 'Use the visible controls or answer the input prompt' in result['pacing_guidance']
        assert 'advance() to continue' in result['pacing_guidance']
        assert 'Waiting alone will not advance' in handlers.render_tool_result_text(result)


@pytest.mark.parametrize('fmt', ['text', 'json', 'quiet'])
def test_unverified_pause_names_discovery_failure_and_advance(fmt, monkeypatch):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    status = dict(PAUSED, pause_reason='decision_unverified')
    data = build_state_data(dict(status='running', game_state={'playback_status': status}))
    for result in (format_state_text(data, fmt=fmt),
                   format_wait_text(dict(playback_status=status), fmt=fmt)):
        assert result['playback_status'] == status
        assert 'controls could not be verified' in result['pacing_guidance']
        assert 'advance() to continue' in handlers.render_tool_result_text(result)
        assert 'input form is open' not in result['pacing_guidance']


def test_observing_external_afm_off_does_not_mutate_or_rearm():
    ns, prefs, persistent = preference_session()
    ns['_vnf_enable_auto_advance'](explicit=True)
    prefs.afm_enable = False
    for synchronized in (False, True):
        if synchronized:
            ns['_vnf_pref_sync_auto_advance']()
        before = copy.deepcopy((vars(prefs), vars(persistent), ns['_vnf_runtime'].preference_claims))
        ns['renpy'].restart_interaction = lambda: pytest.fail('observation restarted interaction')
        assert ns['_vnf_playback_status']() == PAUSED
        assert ns['_vnf_playback_status']() == PAUSED
        assert (vars(prefs), vars(persistent), ns['_vnf_runtime'].preference_claims) == before
    ns['renpy'].restart_interaction = lambda: None
    ns['_vnf_enable_auto_advance'](explicit=True)
    status = ns['_vnf_playback_status']()
    assert status['native_afm_enabled'] is True and status['pause_reason'] is None
    ns['_vnf_disable_auto_advance'](explicit=True)
    assert prefs.afm_enable is False
    assert ns['_vnf_playback_status']()['pause_reason'] is None


@pytest.mark.parametrize('condition', ['off', 'disabled', 'inactive', 'text', 'external',
                                      'rewind', 'missing_preference', 'no_claim'])
def test_intentional_or_unobserved_afm_off_does_not_claim_external_pause(condition):
    ns, prefs, _ = preference_session()
    ns['_vnf_enable_auto_advance'](explicit=True)
    prefs.afm_enable = False
    if condition == 'off': ns['vnf_player'].auto_advance = False
    elif condition == 'disabled': ns['vnf_player'].enabled = False
    elif condition == 'inactive': ns['_vnf_runtime']._vnf_auto_advance_active = False
    elif condition in ('text', 'external'): ns['vnf_player'].dialogue_advance_mode = condition
    elif condition == 'rewind': ns['_vnf_runtime'].rewind_hold = object()
    elif condition == 'missing_preference': del prefs.afm_enable
    else: ns['_vnf_runtime'].preference_claims.clear()
    assert ns['_vnf_playback_status']()['pause_reason'] == (
        'held_for_advance' if condition == 'rewind' else None)


@pytest.mark.parametrize('frames', [{}, {'owned': ['Unchanged narration']}])
def test_actual_scrape_and_bridge_publish_afm_only_change_and_clear_without_story(frames, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    f = snapshot_pipeline()
    ns = f.ns
    ns['vnf_player'].auto_advance = True
    ns['renpy'].game.preferences = NS(afm_enable=True)
    ns['_vnf_runtime']._vnf_auto_advance_active = True
    ns['_vnf_runtime'].preference_claims = {'afm_enable': {'auto_advance': (20, True)}}
    tick(f, frames)
    tick(f, frames, force=False)  # Existing post-render stable refinement.
    tick(f, frames, force=False)
    before = copy.deepcopy(f.p.bridge.get_state())
    ns['renpy'].game.preferences.afm_enable = False
    events = tick(f, frames, force=False)
    assert [event['type'] for event in events] == ['game_state'], events
    state = f.p.bridge.get_state()
    assert state['game_state']['playback_status'] == PAUSED
    assert state['config']['auto_advance'] is True
    assert actionable_state_snapshot(state) == actionable_state_snapshot(before)
    tick(f, frames, force=False)  # Existing stable refinement is not story.
    assert tick(f, frames, force=False) == []
    ns['renpy'].game.preferences.afm_enable = True
    events = tick(f, frames, force=False)
    assert [event['type'] for event in events] == ['game_state']
    assert f.p.bridge.current_game_state['playback_status']['pause_reason'] is None


def test_pacing_metadata_preserves_existing_controls_but_does_not_hide_new_text(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    f = snapshot_pipeline()
    ns = f.ns
    ns['vnf_player'].auto_advance = True
    ns['renpy'].game.preferences = NS(afm_enable=True)
    ns['_vnf_runtime']._vnf_auto_advance_active = True
    ns['_vnf_runtime'].preference_claims = {'afm_enable': {'auto_advance': (20, True)}}
    button = Button('Continue', Return('same-target'))
    screen = Container(Text('First text'), button)
    screen.modal = False
    f.p.screens['owned'] = screen
    scrape = ns['_vnf_scrape_visible_screens']
    scrape(force=True)
    before = copy.deepcopy(f.p.bridge.get_state())
    assert before['game_state']['interactions']
    mark = len(f.wire)
    ns['renpy'].game.preferences.afm_enable = False
    scrape(force=False)
    assert [event['type'] for event in f.wire[mark:]] == ['game_state']
    assert actionable_state_snapshot(f.p.bridge.get_state()) == actionable_state_snapshot(before)
    mark = len(f.wire)
    screen.children[0] = Text('Second text')
    ns['renpy'].game.preferences.afm_enable = True
    scrape(force=False)
    emitted = [event['texts'] for event in f.wire[mark:] if event['type'] == 'screen_content']
    assert emitted == [['Second text']]


@pytest.mark.parametrize('fmt', ['text', 'json', 'quiet'])
def test_public_state_and_wait_show_guidance_without_fabricating_story_or_choices(fmt, monkeypatch):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])
    raw = dict(status='running', game_state={'playback_status': PAUSED, 'interactions': []})
    data = build_state_data(raw)
    for result in (format_state_text(data, fmt=fmt, include_details=False),
                   format_wait_text(dict(playback_status=data['playback_status']), fmt=fmt)):
        public = handlers.strip_internal_result_fields(result)
        assert public['playback_status'] == PAUSED
        assert 'advance() to continue manually' in public['pacing_guidance']
        assert 'if set_profile(...) is available, apply one of its listed profiles' in public['pacing_guidance']
        assert 'cmd' not in public['pacing_guidance']
        assert 'MCP: command' not in public['pacing_guidance']
        assert 'auto_advance=true' not in public['pacing_guidance']
        assert 'turbo' not in public['pacing_guidance']
        text = handlers.render_tool_result_text(result)
        assert 'native auto-forward is off' in text
        assert 'player' not in public['pacing_guidance'] and 'game disabled' not in text
        assert not result.get('pending') and not result.get('buttons')


def test_actual_idle_wait_composition_and_promotion_keep_and_clear_current_pacing():
    client = MockClient()
    ctx = handlers.HandlerContext(client)
    client._wait_result = MockWaitResult(events=[])
    client._game_state = dict(type='game_state', playback_status=PAUSED, interactions=[])
    client._state = dict(status='running', game_state=client._game_state)
    result = handlers.handle_wait(ctx, {'timeout': 0})
    assert result['playback_status'] == PAUSED
    assert 'set_profile' not in result['pacing_guidance']
    assert 'the CLI `cmd "auto_advance_on"` command' in result['pacing_guidance']
    assert 'the CLI `advance` command to continue manually' in result['pacing_guidance']
    assert 'call wait' not in result.get('warning', '')
    promoted = {}
    handlers._merge_newer_render(promoted, result, keep_story=False)
    assert promoted['pacing_guidance'] == result['pacing_guidance']
    client._game_state = dict(client._game_state, playback_status=dict(PAUSED,
        native_afm_enabled=True, pause_reason=None))
    client._state['game_state'] = client._game_state
    fresh = handlers.handle_wait(ctx, {'timeout': 0})
    handlers._merge_newer_render(promoted, fresh, keep_story=False)
    assert 'pacing_guidance' not in promoted
    assert promoted['playback_status']['native_afm_enabled'] is True
    assert not [call for call in client.calls if call[0] in (
        'act', 'act_transaction', 'command', '_send_command',
        'set_auto_advance', 'input_text', 'save', 'load')]


def test_foreign_action_boundary_cannot_import_current_game_pacing():
    client = MockClient()
    client._wait_result = MockWaitResult(events=[])
    client._wait_result.foreign_action_boundary = True
    client._game_state = dict(playback_status=PAUSED)
    result = handlers.handle_wait(handlers.HandlerContext(client), {'timeout': 0})
    assert 'playback_status' not in result and 'pacing_guidance' not in result


def test_missing_current_metadata_clears_prior_pause_without_claiming_resume():
    data = {'playback_status': dict(PAUSED)}
    handlers._merge_decision_data(data, build_state_data({'status': 'running'}))
    assert 'playback_status' not in data
    assert 'pacing_guidance' not in format_wait_text(data)


@pytest.mark.parametrize('profiles', [{}, {'reading': {'auto_advance': True}}])
def test_pause_guidance_uses_normal_play_tools_and_configured_profile_names(profiles, monkeypatch):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])
    from vnflight import mcp
    tools = {tool['name']: tool for tool in mcp.personalize_profile_tools(
        mcp.select_tools(mcp.parse_capabilities('play')), profiles)}
    guidance = format_wait_text({'playback_status': PAUSED})['pacing_guidance']
    assert 'advance' in tools
    assert 'command' not in tools  # Raw commands require debug capability.
    assert 'if set_profile(...) is available' in guidance
    assert 'Use advance() to continue manually' in guidance
    if profiles:
        assert tools['set_profile']['parameters']['properties']['profile']['enum'] == ['default', 'reading']
        assert 'turbo' not in guidance
    else:
        assert 'set_profile' not in tools


@pytest.mark.parametrize('awaits', [False, True])
def test_a_restored_screen_with_controls_names_them_not_advance(awaits, monkeypatch):
    # LLtQ's weekend screen after rewind(to="choice"): held, no line waits
    # for a click, and advance() refuses ("No dialogue or pause is ready").
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])
    status = dict(auto_advance_requested=False, mode=None, native_afm_enabled=False,
                  line_awaits_click=awaits, pause_reason='held_for_advance', rewind_hold=16)
    buttons = [dict(label='Walk in the Gardens (+1 Lonely, +1 Cheerful)', screen='castle'),
               dict(label='Mood', screen='options')]
    guidance = format_wait_text(dict(playback_status=status, buttons=buttons))['pacing_guidance']
    if awaits:
        # A line that waits for a click still continues with advance().
        assert 'advance()' in guidance, guidance
    else:
        assert 'advance()' not in guidance and 'act() on one of its controls' in guidance, guidance


@pytest.mark.parametrize("screens", [[], ["end_page"]])
def test_pause_on_a_button_page_points_to_its_controls(monkeypatch, screens):
    monkeypatch.setattr(vnflight_format, "_TEXT_INTERFACE", ["mcp"])
    status = dict(PAUSED, pause_reason="decision_controls")
    data = {"playback_status": status, "_live_prompt_screens": screens,
            "buttons": [{"label": "Load", "screen": "end_page", "_category": "navigation"}]}
    for render in (format_state_text, format_wait_text):
        guidance = render(data)["pacing_guidance"]
        assert "act()" in guidance and "advance()" not in guidance
        quiet = render(data, fmt="quiet")
        assert "state" in quiet["pacing_guidance"] and "act()" not in quiet["pacing_guidance"]


def test_wait_json_omits_only_the_repeated_prompt():
    data = {"status": "running", "_screen_texts": ["Name?", "Other caption"],
            "pending": {"type": "input", "prompt": "Name?"}}
    result = format_wait_text(data, fmt="json")
    assert result["pending"]["prompt"] == "Name?"
    assert result["screen_text"] == ["Other caption"]
