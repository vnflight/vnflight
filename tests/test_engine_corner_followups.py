"""Public surfaces and native cleanup must keep the engine's meaning."""
from types import SimpleNamespace as NS

import pytest

from vnflight.format import build_state_data, format_state_text, format_wait_text
from test_shim_static import load_shim_functions


@pytest.mark.parametrize('overlay', [False, True])
def test_covered_input_exposes_same_numbered_controls_in_brief_state_and_wait(overlay):
    buttons = [dict(label=name, screen='navigation', actions=['Return'], id='nav:'+name)
               for name in ('Return', 'Save', 'Load')]
    raw = dict(status='running', context=dict(context='game_menu', current_screen='save'),
        pending_request=dict(type='input_request', id='input-one', prompt='Your name?'),
        game_state=dict(screen_buttons=buttons, context='game_menu',
                        interactions=[dict(b, display_label=b['label'], type='button', source='button') for b in buttons]),
        screen=dict(buttons=buttons, context='game_menu', modal_screens=['save'] if overlay else []))
    data = build_state_data(raw)
    assert data['pending']['covered']
    state = format_state_text(data)
    # wait carries a status-delta map, while state carries a status string.
    # Compare their common current-surface payload, as the handler does.
    wait = format_wait_text({key: data[key] for key in (
        'pending', 'buttons', '_overlay_active', '_button_categories') if key in data})
    verbose = format_state_text(data, verbose=True)
    expected = [(1, 'Return'), (2, 'Save'), (3, 'Load')]
    for result in (state, wait, verbose):
        assert [(r['number'], r['label']) for r in result['controls']] == expected
        assert 'Return' in result['buttons']
        assert 'visible controls or the CLI `back` command' in result['pending']


@pytest.mark.parametrize('raw,display', [
    ('Tired.{p}So tired.', 'Tired.\nSo tired.'),
    ('First{p=0.5}Second', 'First\nSecond'),
    ('First{vspace=20}Second', 'First\nSecond'),
    ('Literal {{p} then{p}next', 'Literal {p} then\nnext'),
    ('{{vspace=5}{b}bold{/b}', '{vspace=5}bold'),
])
def test_markup_line_breaks_are_preserved_once(raw, display):
    import native_text_model
    ns = load_shim_functions('_vnf_plain_text', namespace={
        'renpy': NS(text=NS(extras=native_text_model))})
    assert ns['_vnf_plain_text'](raw, allow=set()) == display


@pytest.mark.parametrize('raw,display', [
    ('Literal {{p} marker', 'Literal {p} marker'),
    ('{{p}', '{p}'), ('{{b}bold{{/b}', '{b}bold{/b}'),
    ('First{p}Second', 'First\nSecond'),
])
def test_display_captions_never_cross_the_markup_boundary_twice(raw, display):
    import native_text_model
    from vnflight.format import format_pending_text, _story_echo_key
    ns = load_shim_functions('_vnf_plain_text', namespace={
        'renpy': NS(text=NS(extras=native_text_model))})
    caption = ns['_vnf_plain_text'](raw, allow=set())
    assert caption == display
    pending = dict(type='choice', choices=[dict(label=caption, caption=True), dict(label='Continue', index=1)])
    rendered = format_pending_text(pending)
    # Menu captions are one visual line; framing collapses embedded newlines
    # without interpreting any literal brace/tag text a second time.
    assert '  | ' + ' '.join(display.splitlines()) in rendered
    assert _story_echo_key(display) == ' '.join(display.split()).lower()


@pytest.mark.parametrize('prior', [False, True])
@pytest.mark.parametrize('action_error', [None, ValueError, KeyboardInterrupt])
def test_cleanup_uses_this_invocation_error_not_ambient_exc_info(prior, action_error):
    class CleanupError(Exception): pass
    screen = NS(_current_screen='original')
    screen.push_current_screen = lambda owner: setattr(screen, '_current_screen', owner)
    def pop(): raise CleanupError('native cleanup')
    screen.pop_current_screen = pop
    def action():
        if action_error: raise action_error('native action')
    ns = load_shim_functions('_vnf_run_button_action', namespace={
        'renpy': NS(display=NS(screen=screen), run=lambda action: action()),
        '_vnf_sys_mod': NS(exc_info=lambda: (RuntimeError, RuntimeError('handled'), None) if prior else (None, None, None))})
    with pytest.raises(action_error or CleanupError, match='native'):
        ns['_vnf_run_button_action'](action, 'button')
    assert screen._current_screen == 'original'


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('hook', ['missing', 'return', 'decline', 'error'])
def test_quit_calls_game_hook_on_sdk6_only_and_keeps_final_receipt_contract(legacy, hook):
    class Quit(Exception): pass
    class Restart(BaseException): pass
    events, calls = [], []
    def game_hook(label):
        calls.append(label)
        if hook == 'decline': raise Restart()
        if hook == 'error': raise ValueError('game quit failed')
    def native(save=False):
        calls.append('native')
        raise Quit()
    ns = load_shim_functions('_vnf_cmd_quit', '_vnf_finish_quit', namespace={
        '_vnf_is_renpy6': legacy, '_VNF_CONTROL_EXCEPTIONS': (Restart,),
        '_vnf_runtime': NS(), '_vnf_client': NS(push_event_sync=events.append),
        'renpy': NS(quit=native, has_label=lambda label: hook != 'missing',
                    call_in_new_context=game_hook, game=NS(QuitException=Quit))})
    ns['_vnf_receipt'] = lambda **kw: kw
    try:
        ns['_vnf_cmd_quit']('quit', dict(nonce='quit-one'))
    except Quit:
        ns['_vnf_finish_quit'](True, 'process_exiting')
    except Restart:
        pass
    failure = legacy and hook in ('decline', 'error')
    assert calls == (['quit'] if failure else ['quit', 'native'] if legacy and hook != 'missing' else ['native'])
    assert len(events) == 2
    assert events[-1]['success'] is not failure
    assert ns['_vnf_runtime'].quit_nonce is None
