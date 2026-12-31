"""Native extension identity survives transport batching and incremental reads."""
from types import SimpleNamespace as NS
import pytest
from vnflight.format import build_wait_data, format_wait_text, format_event
from vnflight.shim_schema import shim_payload_error
from vnflight.presentation import normalize_sections, merge_sections_by_bridge_sequence, _join_story_text
from test_shim_static import load_shim_functions


def events():
    return [dict(type='dialogue', character='Ada', text=text, story_id=str(seq),
                 _seq=seq, **extra) for seq, text, extra in (
        (1, 'Base', {}), (2, 'Base plus', dict(extends='1', append_text=' plus')),
        (3, 'Base plus end', dict(extends='2', append_text=' end')))]


@pytest.mark.parametrize('cut', [0, 1, 2, 3])
def test_extend_batches_and_incremental_reads_preserve_exact_new_text(cut):
    rows = events()
    rendered = [build_wait_data(part) for part in (rows[:cut], rows[cut:]) if part]
    assert ''.join(item['text'] for data in rendered for item in data['story']) == 'Base plus end'
    sections = [section for data in rendered for section in
                format_wait_text(data)['_story_render_sections']]
    assert [identity for section in sections for identity in section['occurrence_ids']] == [
        'bridge:1', 'bridge:2', 'bridge:3']
    assert all(shim_payload_error(row) is None for row in rows)
    assert format_event(rows[1], colour=False) == '[Ada] [continued] plus'


def test_equal_dialogue_and_unproven_replacements_are_not_prefix_deduplicated():
    rows = [dict(type='narration', text=text, story_id=str(i), _seq=i)
            for i, text in enumerate(('Echo', 'Echo', 'Echo again'), 1)]
    data = build_wait_data(rows)
    assert [row['text'] for row in data['story']] == ['Echo', 'Echo', 'Echo again']
    assert format_wait_text(data)['text'] == 'Echo\nEcho\nEcho again'
    replacement = dict(type='narration', text='Changed prefix', story_id='4', extends='3')
    assert build_wait_data([replacement])['story'][0]['replaces_previous'] is True


@pytest.mark.parametrize('fmt', ['text', 'json'])
@pytest.mark.parametrize('adopt_state', [True, False])
@pytest.mark.parametrize('first,next_', [(slice(0, 1), slice(None)), (slice(0, 2), slice(1, 3)),
                                       (slice(0, 1), slice(1, 3))])
def test_composed_wait_replaces_the_folded_prefix_and_preserves_all_identities(fmt, adopt_state, first, next_):
    from vnflight import handlers
    rows = events()
    first_data, next_data = build_wait_data(rows[first]), build_wait_data(rows[next_])
    first = format_wait_text(first_data, fmt=fmt)
    followup = format_wait_text(next_data, fmt=fmt)
    first['_data'], followup['_data'] = first_data, next_data
    handlers._merge_newer_render(first, followup, keep_story=True, adopt_state=adopt_state)
    if fmt == 'json':
        assert [row['text'] for row in first['story']] == ['Base plus end']
    else:
        assert first['text'] == '[Ada] Base plus end'
        assert first['_story_render_sections'][0]['occurrence_ids'] == ['bridge:1', 'bridge:2', 'bridge:3']


def test_late_screen_observation_splits_extend_at_its_native_position():
    rows = events()
    late = dict(channel='screen_text', text='Terminal', _bridge_seq=2, delivery_ids=[9])
    rows[0]['_seq'], rows[1]['_seq'], rows[2]['_seq'] = 1, 3, 4
    base = format_wait_text(build_wait_data(rows))['_story_render_sections']
    merged = merge_sections_by_bridge_sequence(base, [late], join_story_text=_join_story_text)
    assert [row['text'] for row in merged] == ['[Ada] Base', 'Terminal', '[Ada] [continued] plus end']
    assert [row['_bridge_seq'] for row in merged] == [1, 2, 3]


def test_legacy_nvl_suppressed_speaker_does_not_erase_the_extended_lines_speaker():
    rows = events()
    for row in rows:
        row['mode'] = 'nvl'
    rows[-1].update(type='narration')
    rows[-1].pop('character')
    result = build_wait_data(rows)['story']
    assert len(result) == 1 and result[0]['character'] == 'Ada'
    assert result[0]['text'] == 'Base plus end'


@pytest.mark.parametrize("mode", ["adv", "nvl"])
@pytest.mark.parametrize("base", ["", "skipped", "shown", "revised"])
def test_extend_links_only_the_displayed_base_even_when_a_skipped_line_shares_its_prefix(mode, base):
    from shim_spec_helpers import _character_callback_env, _FakeSayNode

    callback, rows, state = _character_callback_env(_FakeSayNode(), "Ada", "", mode=mode, return_state=True)
    ns = callback.__globals__
    context = NS(current=("script", 1))
    renpy = ns["renpy"]
    renpy.game.context = lambda: context
    renpy.game.contexts = [context]
    renpy.config = NS(skipping=None)
    ns["_vnf_plain_text"] = lambda value, **kw: value
    gaps = []
    ns["_vnf_client"].note_fast_skipped_line = lambda: gaps.append(True)
    wrappers = load_shim_functions("_vnf_wrap_extend", "_vnf_wrap_display_say", namespace=dict(ns))
    wrappers["_vnf_flush_nvl_entries"] = lambda reason: None
    wrappers["_vnf_nvl_fingerprint"] = lambda entries: entries
    runtime = ns["_vnf_runtime"]
    assert wrappers["_vnf_runtime"] is runtime
    runtime.say_serial = 0

    def engine(who, text, show_function):
        if renpy.config.skipping != "fast":
            callback("begin", interact=True, type="nvl" if mode == "nvl" else "say", what=text)
            show_function(who, text)

    display = wrappers["_vnf_wrap_display_say"](engine)
    def say(text):
        state.last_say_what = text
        display("Ada", text, lambda *args: None)

    extend = wrappers["_vnf_wrap_extend"](lambda suffix: say(state.last_say_what + suffix))
    say("Earlier")
    renpy.config.skipping = "fast" if base == "skipped" else None
    say("Earlier part" if base else "")
    renpy.config.skipping = None
    if base == "shown":
        extend("")  # A no-op extension must preserve the proven base.
    if base == "revised":
        # A change in the rendered prefix still refers to this displayed base.
        state.last_say_what = "Reworded"
    extend(" plus")
    assert len(gaps) == int(base == "skipped")
    assert all("_say_serial" not in row for row in rows)
    last = rows[-1]
    if base == "shown":
        assert len(rows) == 3 and last["extends"] == rows[1]["story_id"]
        assert last["append_text"] == " plus"
    elif base == "revised":
        assert last["extends"] == rows[1]["story_id"] and "append_text" not in last
        assert "[revised] Reworded plus" in format_wait_text(build_wait_data([last]))["text"]
    else:
        assert "extends" not in last and "append_text" not in last
        expected = "Earlier part plus" if base else " plus"
        assert last["text"] == (expected.strip() if mode == "nvl" else expected)
        for batch in (rows, [last]):
            rendered = format_wait_text(build_wait_data(batch))["text"]
            assert "[revised]" not in rendered and "[continued]" not in rendered
            assert last["text"] in rendered


@pytest.mark.parametrize("scripted", [True, "nvl", "unrecorded", False])
def test_extend_continues_the_last_scripted_line_of_a_nested_context(scripted):
    """The engine keeps _last_say_what in the store, which a nested context
    shares: extend after it continues the nested line. A Python say never
    sets it, nor does a scripted speaker with record_say False, so the same
    words from one are not the base. A switch to NVL mode names "nvl" as the
    last speaker before the line shows; the line stays the base."""
    from shim_spec_helpers import _character_callback_env, _FakeSayNode

    callback, rows, state = _character_callback_env(_FakeSayNode(), "Ada", "", mode="adv", return_state=True)
    ns = callback.__globals__
    outer, child = NS(current=("script", 1)), NS(current=("script", 2))
    stack = [outer]
    renpy = ns["renpy"]
    renpy.game.context = lambda: stack[-1]
    renpy.game.contexts = stack
    renpy.config = NS(skipping=None)
    ns["_vnf_plain_text"] = lambda value, **kw: value
    wrappers = load_shim_functions("_vnf_wrap_extend", "_vnf_wrap_display_say", namespace=dict(ns))
    wrappers["_vnf_flush_nvl_entries"] = lambda reason: None
    wrappers["_vnf_nvl_fingerprint"] = lambda entries: entries
    ns["_vnf_runtime"].say_serial = 0

    def engine(who, text, show_function):
        callback("begin", interact=True, type="say", what=text)
        show_function(who, text)

    display = wrappers["_vnf_wrap_display_say"](engine)
    extend = wrappers["_vnf_wrap_extend"](lambda suffix: display("Ada", "Child base" + suffix, lambda *a: None))
    store = renpy.store
    def say(who, text, record=True):
        # What ast.Say.execute leaves in the store before it speaks.
        node = _FakeSayNode()
        node.who, node.who_fast = who, True
        renpy.ast.eval_who = lambda who, fast=None: NS(record_say=record)
        renpy.game.script.lookup = lambda name: node
        store._last_raw_what = text
        if record:
            store._last_say_who, store._last_say_what = who, text
        if scripted == "nvl":
            store._last_say_who = "nvl"
        display("Ada", text, lambda *a: None)
        store._last_raw_what = ""
    say("ada", "Outer base")
    stack.append(child)
    if scripted:
        # The aside repeats the recorded line word for word.
        store._last_say_what = "Child base"
        say("aside", "Child base", record=scripted != "unrecorded")
    else:
        renpy.game.script.lookup = lambda name: object()
        display("Ada", "Child base", lambda *a: None)
    stack.pop()
    extend(" plus")
    assert rows[-1]["text"] == "Child base plus"
    assert (rows[-1].get("extends") == rows[1]["story_id"]) is (scripted in (True, "nvl"))
    assert ("append_text" in rows[-1]) is (scripted in (True, "nvl"))
    if scripted in (True, "nvl"):
        extend(" plus end")
        assert rows[-1]["extends"] == rows[-2]["story_id"] and rows[-1]["append_text"] == " end"


def test_rewind_to_nvl_extend_baselines_the_restored_page_before_drain():
    from shim_spec_helpers import nvl_environment

    ns, rows, store, _, _ = nvl_environment()
    runtime = ns["_vnf_runtime"]
    runtime.rollback_serial, runtime.timeline_serial = 1, 0
    ns["_vnf_sys_mod"]._vnf_rollback_pending = [False]
    ns["renpy"].game.context = lambda: store
    store.nvl_list[:] = [(None, "Rain fell."), (None, "It is")]
    def resume():
        runtime.timeline_serial += 1
        ns["_vnf_baseline_nvl_capture_state"]()
        rows.append(dict(type="game_resumed", reason="rollback"))
    ns.update(_vnf_rollback_resume_seen=[False], _vnf_finish_rollback_resume=resume,
              _vnf_nvl_prepublished_callbacks=[])
    ns = load_shim_functions("_vnf_wrap_extend", "_vnf_observe_rollback_resume",
                             "_vnf_baseline_nvl_capture_state", namespace=ns)

    def extend(suffix):
        store.nvl_list[-1] = (None, store.nvl_list[-1][1] + suffix)
    ns["_vnf_wrap_extend"](extend)(" me.")
    assert [(row["type"], row.get("text")) for row in rows] == [
        ("game_resumed", None), ("narration", "It is me.")]


@pytest.mark.parametrize("clear", [False, True, "only"])
@pytest.mark.parametrize("same_speaker", [False, True])
def test_nested_nvl_display_keeps_each_occurrence_once(clear, same_speaker):
    from shim_spec_helpers import nvl_environment

    ns, rows, store, outer, _ = nvl_environment()
    inner = outer if same_speaker else type(outer)()
    reset = load_shim_functions("_vnf_reset_nvl_capture_state", namespace=ns)["_vnf_reset_nvl_capture_state"]
    def speak(character, text, nested=None):
        character.do_add(None, text)
        character.do_display(None, text, nested=nested)
        character.do_done(None, text)
        ns["_vnf_flush_nvl_entries"]("watch")

    def child():
        if clear:
            reset()
            store.nvl_list[:] = []
        if clear == "only":
            return
        speak(inner, "Repeat.")
        speak(inner, "Aside.")
        if clear:
            reset()
            store.nvl_list[:] = []

    speak(outer, "Start.")
    speak(outer, "Repeat.", child)
    speak(outer, "After.")
    aside = [] if clear == "only" else ["Repeat.", "Aside."]
    assert [row["text"] for row in rows] == ["Start.", "Repeat.", *aside, "After."]
    assert not ns["_vnf_nvl_recorded_adds_pending_done"] and ns["_vnf_runtime"].nvl_display is None


def test_extend_scope_preserves_engine_metadata_and_never_crosses_context_or_exception():
    outer, child = object(), object()
    stack, pushed = [outer], []
    runtime = NS(timeline_serial=3)
    ns = load_shim_functions('_vnf_wrap_extend', namespace={
        '_vnf_runtime': runtime, 'vnf_player': NS(enabled=True),
        '_vnf_client': NS(push_event=lambda row: pushed.append(dict(row))),
        '_vnf_flush_nvl_entries': lambda reason: None,
        'renpy': NS(game=NS(context=lambda: stack[-1], contexts=stack)),
    })
    publish = ns['_vnf_publish_story_event']
    publish(dict(type='narration', text='Base'))
    def native(text):
        stack.append(child)
        publish(dict(type='narration', text='Nested'))
        stack.pop()
        assert ns['_vnf_extend_delta']('Base plus') == ' plus'
        publish(dict(type='narration', text='Base plus'))
        publish(dict(type='narration', text='Base plus again'))
        raise ValueError('native failure')
    native.record_say = False
    native.get_extend_text = lambda text: 'Base' + text
    wrapped = ns['_vnf_wrap_extend'](native)
    assert wrapped.record_say is False
    assert wrapped.get_extend_text(' plus') == 'Base plus'
    with pytest.raises(ValueError, match='native failure'):
        wrapped(' plus')
    assert runtime.extend_scope is None
    assert 'extends' not in pushed[1]
    assert pushed[2]['extends'] == pushed[0]['story_id']
    assert pushed[2]['append_text'] == ' plus'
    assert 'extends' not in pushed[3]
    publish(dict(type='narration', text='Base plus end'))
    assert 'extends' not in pushed[-1]


@pytest.mark.parametrize('field,value', [('story_id', 1), ('extends', []), ('append_text', False)])
def test_malformed_extend_metadata_refused_before_storage(field, value):
    row = events()[1]
    row[field] = value
    assert shim_payload_error(row)


@pytest.mark.parametrize('defect', ['wrong_parent', 'other_speaker', 'wrong_text', 'wrong_delta'])
def test_an_unproven_extension_never_removes_the_preceding_line(defect):
    rows = events()[:2]
    if defect == 'wrong_parent': rows[1]['extends'] = 'unrelated'
    elif defect == 'other_speaker': rows[1]['character'] = 'Mia'
    elif defect == 'wrong_text': rows[1].update(text='Different plus', append_text=' plus')
    else: rows[1]['append_text'] = ' invented'
    result = build_wait_data(rows)['story']
    assert len(result) == 2 and result[0]['text'] == 'Base'
    # A mismatched known parent cannot vouch for an incremental fragment.
    if defect != 'wrong_parent':
        assert result[1]['text'] == rows[1]['text']


def test_continuation_uses_the_same_display_escaping_as_the_full_line():
    row = dict(type='dialogue', character='Ada', text='Base 50%%', story_id='2',
               extends='1', append_text=' 50%%')
    assert build_wait_data([row])['story'][0]['text'] == ' 50%%'


def test_story_metadata_failure_still_delivers_the_spoken_line():
    pushed = []
    ns = load_shim_functions('_vnf_publish_story_event', namespace={
        '_vnf_runtime': NS(timeline_serial=1), '_vnf_client': NS(push_event=pushed.append)})
    ns['_vnf_story_edit_metadata'] = lambda event, parent, allow_edit: (_ for _ in ()).throw(ValueError('metadata'))
    ns['_vnf_publish_story_event'](dict(type='narration', text='Still spoken'))
    assert pushed == [dict(type='narration', text='Still spoken')]


@pytest.mark.parametrize('prefix,suffix', [('', ''), ('“', '”'), ('<', '>')])
def test_decorated_extension_proof_matches_shim_and_composed_output(prefix, suffix):
    from vnflight.presentation import story_extension_delta
    ns = load_shim_functions('_vnf_story_extension_delta')
    old, new = prefix + 'Base' + suffix, prefix + 'Base plus' + suffix
    for prove in (story_extension_delta, ns['_vnf_story_extension_delta']):
        assert prove(old, new, prefix, suffix) == ' plus'
        assert prove(old, prefix + 'Other plus' + suffix, prefix, suffix) is None
    rows = events()[:2]
    rows[0].update(text=old, text_prefix=prefix, text_suffix=suffix)
    rows[1].update(text=new, text_prefix=prefix, text_suffix=suffix)
    assert [row['text'] for row in build_wait_data(rows)['story']] == [new]


def test_extension_percent_pair_split_across_statements_uses_full_display_text():
    context = object()
    scope = dict(parent=dict(text='Base %'), consumed=False, context=context, timeline=1)
    ns = load_shim_functions('_vnf_extend_delta', namespace={
        '_vnf_runtime': NS(extend_scope=scope, timeline_serial=1),
        'renpy': NS(game=NS(context=lambda: context))})
    assert ns['_vnf_extend_delta']('Base %%') == '%'
    assert ns['_vnf_extend_delta']('Base %% plus') == '% plus'


@pytest.mark.parametrize("base,added", [
    ("The odds are", " 50% at best."),
    ("Literal %", "% and another %%"),
])
def test_percent_extension_crosses_shim_wire_and_presentation_without_reescaping(base, added):
    context, pushed = object(), []
    runtime = NS(timeline_serial=1, extend_scope=None)
    ns = load_shim_functions("_vnf_publish_story_event", namespace={
        "_vnf_runtime": runtime,
        "_vnf_client": NS(push_event=lambda row: pushed.append(dict(row))),
        "renpy": NS(game=NS(context=lambda: context)),
    })
    ns["_vnf_publish_story_event"](dict(type="narration", text=base))
    runtime.extend_scope = dict(context=context, timeline=1, parent=pushed[0], consumed=False)
    ns["_vnf_publish_story_event"](dict(type="narration", text=base + added))
    assert pushed[-1]["append_text"] == added
    folded = build_wait_data(pushed)["story"]
    assert len(folded) == 1 and folded[0]["text"] == base + added
    assert build_wait_data(pushed[1:])["story"][0]["text"] == added


@pytest.mark.parametrize('translated', [False, True, 'combined'])
def test_nvl_decoration_intake_proves_trimmed_and_translated_literals(translated):
    context = object()
    runtime = NS(timeline_serial=1)
    pushed = []
    ns = load_shim_functions('_vnf_wrap_character_text', namespace={
        '_vnf_runtime': runtime, 'vnf_player': NS(enabled=True),
        '_vnf_client': NS(push_event=pushed.append), '_vnf_flush_nvl_entries': lambda reason: None,
        'renpy': NS(game=NS(context=lambda: context),
            translation=NS(translate_string=lambda text: ({' Left [[what] Right ': ' << [[what] >> '}
                           if translated == 'combined' else {' Left ': ' << ', ' Right ': ' >> '}).get(text, text)
                           if translated else text),
            text=NS(extras=NS(filter_text_tags=lambda text, **kw: text)))})
    def native(character, what):
        prefix, suffix = ('<< ', ' >>') if translated else ('Left ', ' Right')
        ns['_vnf_publish_story_event'](dict(type='dialogue', character='Nia', mode='nvl', text=prefix + what + suffix))
    wrapped = ns['_vnf_wrap_character_text'](native)
    character = NS(what_prefix=' Left ', what_suffix=' Right ')
    wrapped(character, 'Base')
    runtime.extend_scope = dict(parent=pushed[0], context=context, timeline=1, consumed=False)
    wrapped(character, 'Base plus')
    assert len(build_wait_data(pushed)['story']) == 1
    assert pushed[-1]['append_text'] == ' plus'


@pytest.mark.parametrize('translated', [False, True])
def test_caption_redisplay_uses_the_native_say_successor(translated):
    class Menu: pass
    class Say: pass
    class EndTranslate: pass
    say = Say()
    say.interact, say.next = False, Menu()
    say.filename = say.next.filename = 'owned.rpy'
    say.linenumber, say.next.linenumber = 11, 10
    if translated:
        boundary = EndTranslate()
        boundary.next, say.next = say.next, boundary
    ns = load_shim_functions('_vnf_menu_redisplay_statement', namespace={
        '_vnf_executing_menu_statement': lambda: False,
        'renpy': NS(ast=NS(Menu=Menu, Say=Say, EndTranslate=EndTranslate), game=NS(
            context=lambda: NS(current='caption'), script=NS(lookup=lambda name: say)))})
    assert ns['_vnf_menu_redisplay_statement']()
    say.interact = True
    assert not ns['_vnf_menu_redisplay_statement']()
    say.interact, say.next = False, Say()
    assert not ns['_vnf_menu_redisplay_statement']()


def test_extend_cannot_revise_an_intervening_row_outside_display_say():
    ctx, rows = object(), []
    runtime = NS(timeline_serial=1, say_serial=1, say_owner={"serial": 1})
    ns = load_shim_functions("_vnf_wrap_extend", namespace={
        "_vnf_runtime": runtime, "vnf_player": NS(enabled=True),
        "_vnf_client": NS(push_event=lambda row: rows.append(dict(row))),
        "_vnf_flush_nvl_entries": lambda reason: None,
        "renpy": NS(game=NS(context=lambda: ctx, contexts=[ctx])),
    })
    publish = ns["_vnf_publish_story_event"]
    publish(dict(type="narration", text="Base"))
    runtime.say_owner = None
    publish(dict(type="narration", text="System log"))
    ns["_vnf_wrap_extend"](lambda text: publish(dict(type="narration", text="Base" + text)))(" plus")
    assert [row["text"] for row in rows] == ["Base", "System log", "Base plus"]
    assert "extends" not in rows[-1]


def _nvl_extend_scene():
    """Real trackers, watcher drain, say and extend; only the engine is modeled."""
    from shim_spec_helpers import nvl_environment

    ns, rows, store, character, _ = nvl_environment()
    runtime = ns["_vnf_runtime"]
    runtime.timeline_serial, runtime.say_serial, runtime.say_owner = 1, 0, None
    ns["renpy"].game.context = lambda: store
    ns["renpy"].game.contexts = [store]
    from shim_spec_helpers import _FakeSayNode
    store.current = _FakeSayNode()
    ns["renpy"].ast = NS(Say=_FakeSayNode)
    ns["renpy"].game.script = NS(lookup=lambda node: node)
    ns = load_shim_functions("_vnf_wrap_extend", "_vnf_wrap_display_say", namespace=ns)

    def engine(who, what, **kwargs):
        if kwargs.get("adv"):
            ns["_vnf_publish_story_event"](dict(type="narration", mode="adv", text=what))
            if kwargs.get("during"):
                kwargs["during"]()

    display = ns["_vnf_wrap_display_say"](engine)

    def nvl_say(text):
        # Ren'Py 6.99 order: the row is added, shown, then drained on return.
        character.do_add("Nia", text)
        display("Nia", text, interact=False)
        character.do_done("Nia", text)
        ns["_vnf_flush_nvl_entries"]("character_return")

    def adv_say(text, during=None):
        display(None, text, interact=during is not None, adv=True, during=during)
        ns["_vnf_flush_nvl_entries"]("character_return")

    return ns, rows, store, nvl_say, adv_say


@pytest.mark.parametrize("extra", [None, "System log", "Base"])
def test_extend_revises_an_nvl_row_drained_after_its_say_returned(extra):
    ns, rows, store, nvl_say, _ = _nvl_extend_scene()
    nvl_say("Base")
    if extra:
        store.nvl_list.append((None, extra, {}))
    ns["_vnf_wrap_extend"](lambda suffix: nvl_say("Base" + suffix))(" plus")
    texts = [row["text"] for row in rows]
    assert texts == ["Base", *([extra] if extra else []), "Base plus"]
    if extra:
        assert "extends" not in rows[-1] and "append_text" not in rows[-1]
    else:
        assert rows[-1]["extends"] == rows[0]["story_id"] and rows[-1]["append_text"] == " plus"


@pytest.mark.parametrize("extra", ["System log", "Wait"])
@pytest.mark.parametrize("watch", ["during", "after", "before_extend"])
def test_unowned_nvl_row_cannot_become_the_parent_of_an_adv_extend(extra, watch):
    ns, rows, store, _, adv_say = _nvl_extend_scene()

    def append_row():
        # A custom page can also change during an interactive say.
        store.nvl_list.append((None, extra, {}))
        if watch != "before_extend":
            ns["_vnf_flush_nvl_entries"]("watch")

    adv_say("Wait here", during=append_row if watch == "during" else None)
    if watch != "during":
        append_row()
    ns["_vnf_wrap_extend"](lambda suffix: adv_say("Wait here" + suffix))(" please")
    assert [row["text"] for row in rows] == ["Wait here", extra, "Wait here please"]
    batch, split = (format_wait_text(build_wait_data(part))["text"] for part in (rows, rows[-1:]))
    assert (batch, split) == ("Wait here\n" + extra + "\nWait here please", "Wait here please")
    assert "extends" not in rows[-1] and "append_text" not in rows[-1]


def test_queued_nvl_row_is_owned_only_by_the_next_matching_say():
    ns, rows, store, _, adv_say = _nvl_extend_scene()
    character = store.NVLCharacter()
    character.do_add("Nia", "Base")
    adv_say("Other")
    serials = [receipt["serial"] for receipt in ns["_vnf_runtime"].nvl_row_says]
    ns["_vnf_wrap_display_say"](lambda *a, **k: None)("Nia", "Base", interact=False)
    assert serials == [None] == [r["serial"] for r in ns["_vnf_runtime"].nvl_row_says]


@pytest.mark.parametrize("extra", ["Base", "Log", "Base in passing"])
def test_custom_page_row_before_replacement_say_cannot_consume_extend(extra):
    ns, rows, store, nvl_say, _ = _nvl_extend_scene()
    nvl_say("Base")

    def extend(suffix):
        store.nvl_list.pop()
        store.nvl_list.append((None, extra, {}))
        nvl_say("Base" + suffix)

    ns["_vnf_wrap_extend"](extend)(" plus")
    assert [row["text"] for row in rows] == ["Base", extra, "Base plus"]
    assert rows[1]["type"] == "narration"
    assert "extends" not in rows[1] and "append_text" not in rows[1]
    assert rows[2]["extends"] == rows[0]["story_id"]
    assert rows[2]["append_text"] == " plus"
    rendered = format_wait_text(build_wait_data(rows))["text"]
    assert rendered.splitlines() == ["[Nia] Base", extra, "[Nia] [continued] plus"]


@pytest.mark.parametrize("intervening", ["Interlude", "Wait", "Wait here please"])
def test_python_character_display_cannot_own_scripted_extend(intervening):
    ns, rows, store, _, say = _nvl_extend_scene()
    statement = store.current
    say("Wait here")
    store.current = object()
    say(intervening)
    store.current = statement
    ns["_vnf_wrap_extend"](lambda suffix: say("Wait here" + suffix))(" please")
    assert [row["text"] for row in rows] == ["Wait here", intervening, "Wait here please"]
    assert "extends" not in rows[-1] and "append_text" not in rows[-1]
    ns["_vnf_wrap_extend"](lambda suffix: say("Wait here please" + suffix))(" now")
    assert rows[-1]["extends"] == rows[-2]["story_id"]
    assert rows[-1]["append_text"] == " now"


def test_chained_python_extends_keep_the_scripted_parent():
    ns, rows, store, _, say = _nvl_extend_scene()
    say("Base")
    store.current = object()  # Python statement, not ast.Say.
    extend = ns["_vnf_wrap_extend"](say)
    extend("Base one")
    extend("Base one two")
    assert [row.get("append_text") for row in rows] == [None, " one", " two"]
    assert [row["extends"] for row in rows[1:]] == [row["story_id"] for row in rows[:2]]
