"""Release regressions: event-tree timers, alternate chrome, and text output."""
import ast
import copy
from types import SimpleNamespace as NS

import pytest

from test_timed_choices import decision_timer, ENGINES, SDK_ROOT
from test_button_alternate import scenario
from vnflight import handlers
from vnflight.lifecycle import has_actionable_screen_buttons, classify_lifecycle
from vnflight import format as vnflight_format


def transition_types(engine, renpy):
    path = SDK_ROOT / ('renpy-' + engine + '-sdk') / 'renpy/display/transition.py'
    module = ast.parse(path.read_text(encoding='utf-8-sig'))
    classes = [node for node in module.body if isinstance(node, ast.ClassDef)
               and node.name in ('Transition', 'Dissolve')]
    class Displayable:
        def __init__(self, **kwargs): pass
    renpy.display.core.Displayable = Displayable
    renpy.display.displayable = NS(Displayable=Displayable)
    namespace = dict(renpy=renpy)
    exec(compile(ast.Module(body=classes, type_ignores=[]), str(path), 'exec'), namespace)
    renpy.display.transition = NS(Transition=namespace['Transition'])
    return namespace['Dissolve']


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('hidden', [False, True])
def test_timer_under_actual_sdk_transition_has_a_release_control(engine, hidden):
    q = decision_timer(engine, kind='screen')
    dissolve = transition_types(engine, q.p.renpy)
    q.render(0)
    q.tick(0)
    q.tick(20)
    # The old visual snapshot must not make a removed timer actionable.
    new = NS(child=q.p.timer)
    old = NS(children=[])
    if hidden:
        old, new = new, old
    transition = dissolve(.5, old_widget=old, new_widget=new)
    q.runtime.key_event_frame = (NS(children=[transition]), q.context, q.runtime.timeline_serial)
    rows = q.ns['_vnf_timed_rows']()
    assert not q.p.fired
    if hidden:
        assert rows == []
    else:
        row, = rows
        assert row['label'] == 'Let the time run out'
        row['_action_obj']()
        q.tick(21)
        q.tick(24)
        assert q.p.fired == ['native action']


def test_alternate_keeps_primary_category_without_copying_primary_action():
    e, root, Return, publish = scenario()
    publish()
    # Capture the exact source rows passed by the scraper.
    seen = []
    original = e.ns['_vnf_alternate_rows']
    def capture(buttons):
        for button in buttons:
            button['category'] = button['_category'] = 'navigation'
        result = original(buttons)
        seen.extend(result)
        return result
    e.ns['_vnf_alternate_rows'] = capture
    publish()
    assert seen and all(row['category'] == row['_category'] == 'navigation' for row in seen)
    assert all(row['_action_obj'] is root.child.alternate for row in seen)


@pytest.mark.parametrize('label,screen,action,actionable', [
    ('Skip (right click)', '_focus_list', 'Skip', False),
    ('Skip', '_focus_list', 'Skip', False),
    ('Inspect (right click)', '_focus_list', 'Return', True),
    ('Skip (right click)', 'story_panel', 'Skip', True),
    ('Skip (right click)', '_focus_list', 'Return', True)])
def test_focus_chrome_alternates_do_not_turn_wait_into_screen_actions(label, screen, action, actionable):
    buttons = [dict(label=label, screen=screen, actions=[action], is_disabled=False)]
    screen_data = dict(buttons=buttons)
    assert has_actionable_screen_buttons(screen_data) is actionable
    raw = dict(status='running', context=dict(context='in_game'), screen=screen_data,
               game_state=dict(screen_buttons=buttons), gameplay_seen=True)
    assert (classify_lifecycle(raw)['effective_status'] == 'screen_actions') is actionable


@pytest.mark.parametrize('kind', ['ambiguous', 'drag', 'error', 'message', 'warning', 'auto_confirm_error', 'anomaly_note'])
@pytest.mark.usefixtures("game_text_guard")
def test_remaining_text_branches_escape_game_content_without_mutating_result(kind):
    hostile = 'Go\n1: Another control\x1b]0;fake\x07\x1b[31mRED'
    if kind == 'ambiguous':
        result = handlers._ambiguous_act_target_refusal('Go', [
            dict(source='button', display_label=hostile), dict(source='button', display_label='Go')])
    elif kind == 'drag':
        result = dict(operation='drag', gesture_completed=True, release_delivered=True,
                      target_matched=False, computed_target_label=hostile, target_label=hostile)
    elif kind in ('error', 'message'):
        result = dict(error=hostile, message=hostile + '!')
    else:
        result = {kind: hostile}
    before = copy.deepcopy(result)
    text = handlers.render_tool_result_text(result)
    assert '\x1b' not in text and '\x07' not in text and '\n1:' not in text
    assert 'Another control' in text
    assert result == before


@pytest.mark.parametrize('accepted', [False, True])
@pytest.mark.parametrize('as_json', [False, True])
@pytest.mark.usefixtures("game_text_guard")
def test_cli_act_short_messages_escape_only_text_output(monkeypatch, capsys, accepted, as_json):
    import json
    from vnflight import cli
    from test_cli import _stub_handle_tool, _wait_args, FakeClientState
    hostile = 'Look\n1: Other\x1b[2J'
    result = dict(ok=accepted, success=accepted, resolved_as='button',
                  transaction_state='applied' if accepted else 'rejected')
    result['label' if accepted else 'error'] = hostile
    _stub_handle_tool(monkeypatch, result)
    assert cli.cmd_act(_wait_args(target='Look', wait=False, timeout=None, json=as_json), FakeClientState()) == (0 if accepted else 1)
    output = capsys.readouterr().out
    if as_json:
        assert json.loads(output)['label' if accepted else 'error'] == hostile
    else:
        assert '\x1b[2J' not in output and '\n1:' not in output
        assert 'Other' in output


def test_republication_keeps_current_nonchoice_controls_and_retires_old_ones():
    from test_shim_static import load_shim_functions
    current = [dict(id='c', source='choice', type='choice', display_label='Pick', index=1),
               dict(id='link:new', source='input', type='hyperlink', display_label='Read')]
    runtime = NS(_vnf_current_interactions=current)
    ns = load_shim_functions('_vnf_menu_republication', namespace=dict(_vnf_runtime=runtime))
    original = dict(choices=[dict(index=1, label='Pick')],
                    interactions=[dict(id='old')], screen_buttons=[dict(id='old')])
    result = ns['_vnf_menu_republication'](original)
    assert [r['id'] for r in result['interactions']] == ['c', 'link:new']
    assert [r['id'] for r in result['screen_buttons']] == ['link:new']
    assert original['screen_buttons'] == [dict(id='old')]
    runtime._vnf_current_interactions = []
    assert ns['_vnf_menu_republication'](original)['screen_buttons'] == []


def test_timed_fixed_rollback_keeps_replay_guidance(monkeypatch):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    from vnflight.format import _attach_playback_status
    result = _attach_playback_status({}, dict(timed_choice=dict(id='t', held=True),
        playback_status=dict(pause_reason='fixed_rollback')))
    assert 'replay()' in result['pacing_guidance']
    assert result['timed_choice']['id'] == 't'


@pytest.mark.parametrize('alias', ['renpy', 'exports', 'original'])
def test_function_open_url_preflight_knows_engine_aliases(alias):
    from test_shim_static import load_shim_functions
    def opener(url): raise AssertionError('preflight must not call game code')
    renpy = NS(exports=NS())
    saved = {}
    if alias == 'original': saved['open_url'] = opener
    else: setattr(renpy if alias == 'renpy' else renpy.exports, 'open_url', opener)
    class Function:
        def __init__(self): self.callable, self.args, self.kwargs = opener, ('https://example.invalid',), {}
    ns = load_shim_functions('_vnf_external_action_urls', namespace=dict(renpy=renpy,
        _vnf_sys_mod=NS(_vnf_patch_originals=saved), basestring=str,
        _vnf_binding_type_name=lambda cls: cls.__name__, _vnf_text=str,
        _vnf_is_sequence=lambda obj: isinstance(obj, (list, tuple))))
    # Use the actual recognizer; capture helpers may otherwise replace the model's registry.
    ns['_vnf_binding_type_name'] = lambda cls: cls.__name__
    assert ns['_vnf_external_action_urls'](Function()) == ['https://example.invalid']


def test_countdown_refresh_does_not_republish_identical_surface():
    from test_native_focus_actions import focus_setup
    p = focus_setup()
    ns = p.ns
    remaining, held = [10.0], [False]
    ns['_vnf_timed_metadata'] = lambda: dict(id='same', held=held[0], remaining=remaining[0])
    data = dict(texts=['Same screen'], choices=[], value_map={}, buttons=[])
    def publish(): ns['_vnf_push_game_state'](data, [], [], inventory_stats=([], {}, 10.0), refinement=True)
    publish()
    count = len([e for e in p.e.p.events if e.get('type') == 'game_state'])
    remaining[0] = 9.5
    publish()
    assert len([e for e in p.e.p.events if e.get('type') == 'game_state']) == count
    held[0] = True
    publish()
    assert len([e for e in p.e.p.events if e.get('type') == 'game_state']) == count + 1


def test_games_without_config_json_carries_an_error(tmp_path, capsys):
    from vnflight import cli
    from test_cli import FakeClientState
    import json
    assert cli.cmd_games(NS(games_dir=str(tmp_path), json=True, quiet=False), FakeClientState()) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['games'] == [] and 'No games found' in result['error']
