"""A load names the line the loaded save opens on, as a rewind names its landing.

The engine shows the saved line again after a load; the shim flags that row
as a restored snapshot (not new story), so no reader delivers it. The
restored frame (load_ready) now carries the line the loaded statements
showed before it was drawn, and every reply quotes it in the load notice.
"""
from format_helpers import patch_text_interface
from types import SimpleNamespace as NS

from test_session_runtime import running_bridge  # noqa: F401 (fixture)
from test_shim_static import load_shim_functions
from vnflight import format as vf
from vnflight import handlers
from vnflight.format import build_wait_data, format_wait_text

QUOTED = 'It opens on the line: A: "Which way do we go?"]'


# The shim: the restored frame names its line.

def restore_shim(state):
    rows = []
    ns = load_shim_functions(
        '_vnf_restore_event', '_vnf_readable_line', '_vnf_capture_record', '_vnf_publish_restore_capture',
        '_vnf_note_restore_interaction',
        namespace=dict(_VNF_NATIVE_DICT_TYPE=dict, vnf_player=NS(scrape_screens=False),
                       _vnf_stringify=lambda value: None if value is None else str(value),
                       _vnf_client=NS(_queue_post=lambda path, row, **kw: rows.append(row) or object())))
    runtime = ns['_vnf_runtime']
    runtime._vnf_back_pending = None
    runtime._vnf_restore = state
    runtime._vnf_restored_story_origin = None
    return ns, rows


def publish_ready(ns, state, request=None):
    snapshot = dict(screen_content=dict(texts=[], main_menu=False), game_state=dict(interactions=[]))
    ns['_vnf_publish_restore_capture'](state, snapshot, dict(pending_request=request))


MENU = dict(type='choice_request', id='m1', choices=['Tell him.', 'Keep quiet.'], full_items=[
    dict(label='Should I tell him?', is_caption=True), dict(label='Tell him.', is_caption=False),
    dict(label='Keep quiet.', is_caption=False)])


def test_a_menu_whose_prompt_is_a_caption_item_names_its_caption():
    state = dict(restore_id='r1', begun=True, ready=False)
    ns, rows = restore_shim(state)
    publish_ready(ns, state, MENU)
    assert rows[0]['landed_after'] == dict(who=None, what='Should I tell him?')
    # A line the restored frame showed comes first; a menu without a caption
    # names nothing.
    state = dict(restore_id='r2', begun=True, ready=False)
    ns, rows = restore_shim(state)
    ns['_vnf_restore_event'](dict(type='dialogue', character='A', text='Which way?'))
    publish_ready(ns, state, MENU)
    assert rows[0]['landed_after'] == dict(who='A', what='Which way?')
    state = dict(restore_id='r3', begun=True, ready=False)
    ns, rows = restore_shim(state)
    publish_ready(ns, state, dict(MENU, full_items=MENU['full_items'][1:]))
    assert 'landed_after' not in rows[0]
    # After new story (a row past the first interaction), the menu is new too.
    state = dict(restore_id='r4', begun=True, ready=False)
    ns, rows = restore_shim(state)
    ns['_vnf_note_restore_interaction']()
    ns['_vnf_restore_event'](dict(type='narration', text='New line.'))
    publish_ready(ns, state, MENU)
    assert 'landed_after' not in rows[0]


def test_the_restored_frame_names_the_line_the_loaded_statements_showed():
    state = dict(restore_id='r1', begun=True, ready=False)
    ns, rows = restore_shim(state)
    ns['_vnf_restore_event'](dict(type='narration', text='Intro.'))
    ns['_vnf_restore_event'](dict(type='dialogue', character='A', text='Which way  do we go?',
                                  restored_snapshot=True))
    ns['_vnf_restore_event'](dict(type='game_state', interactions=[]))  # Not a line.
    publish_ready(ns, state)
    assert rows[0]['type'] == 'load_ready'
    assert rows[0]['landed_after'] == dict(who='A', what='Which way do we go?')
    # A line after the frame is ready is new story, not where the load landed.
    ns['_vnf_restore_event'](dict(type='narration', text='Later.'))
    assert state['shown'] == dict(who='A', what='Which way do we go?')


def test_every_line_before_the_first_interaction_is_the_saved_screen():
    # The engine resumes at the start of the saved step (a show, $ or pause
    # before the saved line, the first statement after a menu choice): the
    # lines it shows again before the saved interaction are restored
    # snapshots, not new story, and the last one is quoted.
    state = dict(restore_id='r1', begun=True, ready=False)
    ns, rows = restore_shim(state)
    first = ns['_vnf_restore_event'](dict(type='narration', text='Line A.'))
    second = ns['_vnf_restore_event'](dict(type='dialogue', character='Dr. Chen', text='Line B.'))
    assert first.get('restored_snapshot') is True and second.get('restored_snapshot') is True
    publish_ready(ns, state)
    assert rows[0]['landed_after'] == dict(who='Dr. Chen', what='Line B.')


def test_a_line_after_the_first_interaction_is_new_story_and_not_quoted_again():
    # A timed pause the engine ends at once after a load: the line after it
    # is new story, delivered as a row, so the notice does not repeat it.
    state = dict(restore_id='r1', begun=True, ready=False)
    ns, rows = restore_shim(state)
    ns['_vnf_note_restore_interaction']()
    row = ns['_vnf_restore_event'](dict(type='narration', text='P2.'))
    assert not row.get('restored_snapshot')
    publish_ready(ns, state)
    assert 'landed_after' not in rows[0]
    # Before the load begins (the abandoned timeline) nothing is marked.
    state = dict(restore_id='r2', begun=False, ready=False)
    ns, rows = restore_shim(state)
    assert not ns['_vnf_restore_event'](dict(type='narration', text='Old.')).get('restored_snapshot')


def test_a_line_the_game_after_load_label_says_is_story_and_never_the_landing_line():
    # The engine calls _after_load above the restored statement; a game
    # after_load label it jumps to may say a line and wait for a click. That
    # line is new story: delivered, never a restored snapshot, never quoted.
    # Its frame is still the first one the load presents (input is blocked
    # until then).
    state = dict(restore_id='r1', begun=True, ready=False)
    ns, rows = restore_shim(state)
    context = NS(return_stack=['saved-step'], current='after-load-say')
    ns['renpy'] = NS(game=NS(context=lambda: context))
    ns['_vnf_runtime']._vnf_restored_story_origin = (context, 'saved-step', 0)
    notice = ns['_vnf_restore_event'](dict(type='narration', text='Your save was updated.'))
    assert not notice.get('restored_snapshot')
    assert state.get('shown') is None
    ns['_vnf_note_restore_interaction']()
    publish_ready(ns, state)
    assert 'landed_after' not in rows[0]
    context.return_stack[:] = []
    context.current = 'saved-say'
    saved = ns['_vnf_restore_event'](dict(type='narration', text='Saved line here.'))
    assert not saved.get('restored_snapshot')
    # Without an after_load label the same rows are the restored surface.
    state = dict(restore_id='r2', begun=True, ready=False)
    ns, rows = restore_shim(state)
    ns['_vnf_runtime']._vnf_restored_story_origin = None
    assert ns['_vnf_restore_event'](dict(type='narration', text='Saved line here.')).get('restored_snapshot')


SDK_STATEMENTS = 'renpy/common/000statements.rpy'


def statement_functions(filename, ran):
    """parse_pause/execute_pause as compiled from `filename` (the SDK's common file or a game's)."""
    scope = dict(ran=ran)
    exec(compile('def parse_pause(lexer):\n    return dict(delay=None)\n'
                 'def execute_pause(parsed):\n    ran.append(dict(parsed))\n', filename, 'exec'), scope)
    return scope['parse_pause'], scope['execute_pause']


def pause_statement_shim(parse, execute, with_statement=None, note=None):
    """The shim's pause statement hook over a fake SDK statement registry."""
    import types
    registry = {('pause',): dict(parse=parse, execute=execute)}
    renpy = NS(statements=NS(registry=registry), exports=NS(with_statement=with_statement),
               with_statement=with_statement)
    originals = {}
    noted = []
    ns = load_shim_functions(
        '_vnf_sdk_pause_function', '_vnf_wrap_pause_statement', '_vnf_install_pause_statement_hook',
        namespace=dict(renpy=renpy, _vnf_types=types, _VNF_SDK_STATEMENTS_FILE=SDK_STATEMENTS,
                       _vnf_sys_mod=NS(_vnf_patch_originals=originals),
                       _vnf_engine_entry=lambda callback, *a, **k: callback(*a, **k),
                       _vnf_note_restore_interaction=note or (lambda: noted.append(True))))
    return ns, renpy, registry, noted


def test_the_sdk_timed_pause_statement_is_the_restores_first_interaction():
    # 6.99 runs `pause 60` as with Pause(60), outside ui.interact; after a
    # load the engine skips it at once and runs on into the next line, which
    # was never shown before the save. The SDK's own pause statement marks
    # that interaction; a bare pause interacts through ui.interact itself.
    ran = []
    parse, execute = statement_functions(SDK_STATEMENTS, ran)

    def native_with_statement(trans, always=False):
        return None
    ns, renpy, registry, noted = pause_statement_shim(parse, execute, native_with_statement)
    ns['_vnf_install_pause_statement_hook']()
    wrapped = registry[('pause',)]['execute']
    assert wrapped is not execute
    wrapped(dict(delay=None))
    assert noted == [] and ran == [dict(delay=None)]
    wrapped(dict(delay='60'))
    assert noted == [True] and ran[-1] == dict(delay='60')
    # A save may name the public functions: they stay the native objects.
    assert renpy.with_statement is native_with_statement
    assert renpy.exports.with_statement is native_with_statement
    # A shim reload wraps the SDK function once, never its own wrapper.
    ns['_vnf_install_pause_statement_hook']()
    registry[('pause',)]['execute'](dict(delay='1'))
    assert noted == [True, True] and len(ran) == 3


def test_the_hook_reads_the_parse_result_without_inserting_a_delay():
    from collections import defaultdict
    ran = []
    ns, _renpy, registry, noted = pause_statement_shim(*statement_functions(SDK_STATEMENTS, ran))
    ns['_vnf_install_pause_statement_hook']()
    parsed = defaultdict(float)
    registry[('pause',)]['execute'](parsed)
    assert dict(parsed) == {} and noted == [] and ran == [{}]


def test_a_pause_statement_the_game_registers_is_never_wrapped():
    # A game may register its own pause statement (renpy.register_statement);
    # its parser and executor, and the objects they pass, are the game's own.
    from collections import defaultdict
    ran = []
    parse, execute = statement_functions('game/script.rpy', ran)
    ns, _renpy, registry, noted = pause_statement_shim(parse, execute)
    ns['_vnf_install_pause_statement_hook']()
    assert registry[('pause',)]['execute'] is execute
    parsed = defaultdict(float)
    registry[('pause',)]['execute'](parsed)
    assert dict(parsed) == {} and noted == []
    # The same with the SDK executor under a game parser, or a game file that
    # only shares the common file's tail.
    sdk_parse, sdk_execute = statement_functions(SDK_STATEMENTS, ran)
    for parse_, execute_ in ((parse, sdk_execute), (sdk_parse, execute),
                             statement_functions('game/renpy/common/000statements.rpy', ran)):
        ns, _renpy, registry, noted = pause_statement_shim(parse_, execute_)
        ns['_vnf_install_pause_statement_hook']()
        assert registry[('pause',)]['execute'] is execute_
    # A reload after the game replaced the SDK statement leaves the game's.
    ns, _renpy, registry, noted = pause_statement_shim(sdk_parse, sdk_execute)
    ns['_vnf_install_pause_statement_hook']()
    registry[('pause',)] = dict(parse=parse, execute=execute)
    ns['_vnf_install_pause_statement_hook']()
    assert registry[('pause',)]['execute'] is execute
    # A game that replaced only the parser kept our executor wrapper: a
    # reinstall restores the SDK executor rather than leave the wrapper.
    ns, _renpy, registry, noted = pause_statement_shim(sdk_parse, sdk_execute)
    ns['_vnf_install_pause_statement_hook']()
    registry[('pause',)]['parse'] = parse
    ns['_vnf_install_pause_statement_hook']()
    assert registry[('pause',)]['execute'] is sdk_execute
    parsed = defaultdict(float)
    registry[('pause',)]['execute'](parsed)
    assert dict(parsed) == {} and noted == []


def test_a_line_after_a_timed_pause_statement_is_new_story():
    state = dict(restore_id='r1', begun=True, ready=False)
    ns, rows = restore_shim(state)
    hook, _renpy, registry, _ = pause_statement_shim(*statement_functions(SDK_STATEMENTS, []),
                                                     note=ns['_vnf_note_restore_interaction'])
    hook['_vnf_install_pause_statement_hook']()
    assert ns['_vnf_restore_event'](dict(type='narration', text='Saved.')).get('restored_snapshot') is True
    registry[('pause',)]['execute'](dict(delay='60'))
    row = ns['_vnf_restore_event'](dict(type='narration', text='Owned past the timed pause.'))
    assert not row.get('restored_snapshot')
    publish_ready(ns, state)
    assert 'landed_after' not in rows[0]


def test_the_shim_never_rebinds_renpy_with_statement():
    # A game may keep renpy.with_statement in a store variable; 6.99 pickles
    # the function by its module name, so the binding must stay native.
    import re
    from test_shim_static import SHIM
    source = SHIM.read_text(encoding='utf-8')
    assert not re.search(r'renpy(\.exports)?\.with_statement\s*=(?!=)', source)


def test_a_frame_with_no_line_names_nothing():
    state = dict(restore_id='r1', begun=True, ready=False)
    ns, rows = restore_shim(state)
    publish_ready(ns, state)
    assert 'landed_after' not in rows[0]
    # Before the load begins (the abandoned timeline) nothing is recorded.
    state = dict(restore_id='r2', begun=False, ready=False)
    ns, rows = restore_shim(state)
    ns['_vnf_restore_event'](dict(type='narration', text='Old timeline.'))
    assert 'shown' not in state


# The readers: one notice, quoting the line.

def rows(*extra):
    return [dict(type='game_resumed', reason='load', restore_id='r1', _seq=10),
            dict(type='dialogue', character='A', text='Which way do we go?', restored_snapshot=True, _seq=11),
            *extra,
            dict(type='load_ready', restore_id='r1', landed_after=dict(who='A', what='Which way do we go?'),
                 screen_content={}, game_state={}, pending_request=None, _seq=13)]


def test_the_load_notice_quotes_the_line_it_opens_on(monkeypatch):
    patch_text_interface(monkeypatch, ['mcp'])
    delivered = [row for row in rows() if not row.get('restored_snapshot')]
    text = format_wait_text(build_wait_data(delivered))['text']
    assert text.count('[Game loaded') == 1 and text.endswith(QUOTED), text
    # A line the loaded statements showed as new story stays story, after the notice.
    delivered = rows(dict(type='narration', text='Fresh.', _seq=12))
    delivered = [row for row in delivered if not row.get('restored_snapshot')]
    lines = format_wait_text(build_wait_data(delivered))['text'].splitlines()
    assert lines[0].endswith(QUOTED) and lines[-1] == 'Fresh.', lines


def test_a_reader_that_took_the_notice_earlier_gets_the_line_on_its_own(monkeypatch):
    patch_text_interface(monkeypatch, ['mcp'])
    first, _restored, ready = rows()
    assert format_wait_text(build_wait_data([first]))['text'].endswith('what follows is the loaded save.]')
    assert (format_wait_text(build_wait_data([ready]))['text']
            == '[The loaded save opens on the line: A: "Which way do we go?"]')
    # A restored frame without a line adds nothing.
    plain = dict(ready, landed_after=None)
    assert build_wait_data([plain])['story'] == []


def test_the_agents_load_reply_quotes_the_line_and_wait_does_not_repeat_it(running_bridge, monkeypatch):  # noqa: F811
    from scripted_game import Game
    g = Game(running_bridge, 'load-landing', monkeypatch)
    try:
        g.ev('narration', text='Before the load.')
        handlers.handle_tool(g.ctx, 'wait', {'timeout': 1})

        def load(game, command):
            nonce = command['nonce']
            game.ev('game_resumed', reason='load', restore_id='restore', command_nonce=nonce)
            game.ev('command_result', command='load', nonce=nonce, success=True, slot='1-menu',
                    restore_id='restore', presentation_ready=False)
            game.ev('dialogue', character='A', text='Which way do we go?', restored_snapshot=True)
            game.ev('load_ready', restore_id='restore', command_nonce=nonce,
                    screen_content={'screens': [], 'texts': [], 'main_menu': False, 'buttons': []},
                    game_state={}, pending_request=None,
                    landed_after=dict(who='A', what='Which way do we go?'))
        g.script['load'] = load
        text = handlers.render_tool_result_text(handlers.handle_tool(g.ctx, 'load', {'slot': '1-menu'}))
        assert text.count('[Game loaded') == 1 and QUOTED in text, text
        follow = handlers.render_tool_result_text(handlers.handle_tool(g.ctx, 'wait', {'timeout': 1}))
        assert 'Which way' not in follow and '[Game loaded' not in follow, follow
    finally:
        g.close()


def test_a_load_the_game_makes_itself_is_quoted_by_wait(running_bridge, monkeypatch):  # noqa: F811
    from scripted_game import Game
    g = Game(running_bridge, 'game-load-landing', monkeypatch)
    try:
        g.ev('narration', text='Before the load.')
        handlers.handle_tool(g.ctx, 'wait', {'timeout': 1})
        # The game's own Load button or autoload: no command owns it.
        g.ev('game_resumed', reason='load', restore_id='native')
        g.ev('dialogue', character='A', text='Which way do we go?', restored_snapshot=True)
        g.ev('load_ready', restore_id='native',
             screen_content={'screens': [], 'texts': [], 'main_menu': False, 'buttons': []},
             game_state={}, pending_request=None, landed_after=dict(who='A', what='Which way do we go?'))
        text = handlers.render_tool_result_text(handlers.handle_tool(g.ctx, 'wait', {'timeout': 1}))
        assert text.count('[Game loaded') == 1 and QUOTED in text, text
    finally:
        g.close()
