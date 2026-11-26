"""A scene row that moves on by itself is neither numbered nor repeated."""
from vnflight.format import build_state_data, build_wait_data, format_pending_text, format_wait_text
from vnflight import handlers
from vnflight.handlers import _drop_auto_taken_scene_row
from test_handlers import MockClient, MockWaitResult
from vnflight import format as vnflight_format

TAKEN = 'I take a closer look.'


def _game_state(label=TAKEN):
    # Roadwarden: the sole NVL option exists only as a ChoiceReturn
    # button while the shim waits out its auto-skip delay.
    return {'type': 'game_state', '_seq': 384, '_auto_advancing': True, 'interactions': [
        {'type': 'choice', 'source': 'choice', 'screen': 'nvl', 'index': 1, 'display_label': label,
         'label': label, 'id': 'nvl:' + label, 'disabled': False, '_auto_advancing': True}]}


def _composed(label=TAKEN):
    data = build_wait_data([
        {'type': 'narration', 'text': 'She brings the rope back.', '_seq': 386},
        {'type': 'auto_skipped', 'label': TAKEN, '_seq': 387},
        {'type': 'narration', 'text': 'It’s an ordinary rope made of hemp.', '_seq': 388},
    ])
    state = build_state_data({'game_state': _game_state(label), 'pending_request': None})
    data['pending'], data['_pending_raw'] = state['pending'], state['_pending_raw']
    return data


def _shown(data):
    out = format_wait_text(data)
    return '\n'.join((out.get('text', ''), str(out.get('pending') or '')))


def test_the_sample_reproduces_the_r21_scene_row():
    data = _composed()
    assert data['_pending_raw']['_auto_advancing'] is True
    assert 'THE SCENE CONTINUES' in _shown(data)


def test_a_row_taken_in_the_same_response_is_not_offered_again():
    data = _composed()
    assert _drop_auto_taken_scene_row(data, {handlers._normalize_label(TAKEN)}) is True
    text = _shown(data)
    assert 'THE SCENE CONTINUES' not in text
    assert text.count(TAKEN) == 1  # only the note that it was taken


def test_a_different_successor_row_stays():
    data = _composed(label='“Sounds like you’re not sure.”')
    assert _drop_auto_taken_scene_row(data, {handlers._normalize_label(TAKEN)}) is False
    assert 'THE SCENE CONTINUES' in _shown(data)


def test_a_real_menu_with_the_taken_label_stays():
    data = _composed()
    data['_pending_raw'] = dict(data['_pending_raw'], _auto_advancing=False)
    assert _drop_auto_taken_scene_row(data, {handlers._normalize_label(TAKEN)}) is False


def test_an_auto_continuing_row_has_no_number(monkeypatch):
    monkeypatch.setattr(vnflight_format, '_TEXT_INTERFACE', ['mcp'])  # MCP wording
    text = format_pending_text({'type': 'choice', 'auto_advancing': True,
                                'choices': [{'index': 1, 'label': '[Ignore him.]'}]})
    assert '1:' not in text
    assert '(only option, will be taken automatically: [Ignore him.])' in text
    assert 'wait()' in text


def test_a_bulleted_copy_of_the_label_is_not_a_description():
    from vnflight.format import choice_line_suffix
    label = '[Proceed into the cabin.]'
    assert choice_line_suffix({'label': label, 'description': '• ' + label}, 1) == ''
    assert choice_line_suffix({'label': label, 'description': 'Costs a day'}, 1) == ' — Costs a day'


STORY = [
    {'type': 'narration', 'text': 'She brings the rope back.', '_seq': 386},
    {'type': 'auto_skipped', 'label': TAKEN, '_seq': 387},
    {'type': 'narration', 'text': 'It’s an ordinary rope made of hemp.', '_seq': 388},
]


def _stale_client(*waits):
    # /state still serves the game_state sampled during the auto-skip delay.
    client = MockClient()
    client._game_state = _game_state()
    client.cursor = 388
    results = list(waits)
    client.wait = lambda timeout=60, **kw: results.pop(0) if results else MockWaitResult()
    return client


def _rendered(result):
    return handlers.render_tool_result_text(handlers.strip_internal_result_fields(result))


def test_the_final_decision_merge_cannot_restore_the_taken_row():
    # Dropping before _merge_current_decision let the
    # merge put the same stale row straight back.
    ctx = handlers.HandlerContext(_stale_client(MockWaitResult(events=[dict(e) for e in STORY])))
    text = _rendered(handlers.handle_wait(ctx, {'timeout': 1}))
    assert 'will be taken automatically' not in text and 'SCENE CONTINUES' not in text
    assert text.count(TAKEN) == 1
    assert 'No choice yet' in text


def test_a_later_wait_cannot_restore_it_either():
    # A tail drain or the agent's next wait reads the same stale sample
    # without the auto_skipped row in its own events.
    ctx = handlers.HandlerContext(_stale_client(MockWaitResult(events=[dict(e) for e in STORY]),
                                                MockWaitResult()))
    handlers.handle_wait(ctx, {'timeout': 1})
    assert 'will be taken automatically' not in _rendered(handlers.handle_wait(ctx, {'timeout': 1}))


def test_a_real_decision_ends_the_record_of_takes():
    ctx = handlers.HandlerContext(_stale_client(MockWaitResult(events=[dict(e) for e in STORY])))
    handlers.handle_wait(ctx, {'timeout': 1})
    assert ctx._auto_taken_labels == {handlers._normalize_label(TAKEN)}
    ctx.client._game_state = None
    ctx.client.wait = lambda timeout=60, **kw: MockWaitResult(pending={
        'type': 'choice_request', 'id': 'menu-2', 'choices': ['Buy rope', 'Leave']})
    handlers.handle_wait(ctx, {'timeout': 1})
    assert ctx._auto_taken_labels == set()


def test_a_different_successor_row_survives_the_whole_composition():
    client = _stale_client(MockWaitResult(events=[dict(e) for e in STORY]))
    client._game_state = _game_state('“Sounds like you’re not sure.”')
    text = _rendered(handlers.handle_wait(handlers.HandlerContext(client), {'timeout': 1}))
    assert '(only option, will be taken automatically: “Sounds like you’re not sure.”)' in text


def _hud_button(label, category):
    return dict(type='button', source='button', screen='hud', id='hud:' + label, label=label,
                display_label=label, _category=category, category=category, index=2,
                disabled=False, actions=['ShowMenu'])


def test_persistent_navigation_does_not_end_the_record():
    # A HUD Travel button cleared the record, and
    # the next wait showed the taken row again.
    client = _stale_client(MockWaitResult(events=[dict(e) for e in STORY]), MockWaitResult())
    travel = _hud_button('Travel', 'navigation')
    client._game_state['interactions'].append(travel)
    client._game_state['screen_buttons'] = [travel]
    ctx = handlers.HandlerContext(client)
    first = _rendered(handlers.handle_wait(ctx, {'timeout': 1}))
    assert 'Travel' in first and 'will be taken automatically' not in first
    assert ctx._auto_taken_labels
    assert 'will be taken automatically' not in _rendered(handlers.handle_wait(ctx, {'timeout': 1}))


def test_a_topic_screen_ends_the_record():
    ctx = handlers.HandlerContext(MockClient())
    ctx._auto_taken_labels.add(handlers._normalize_label(TAKEN))
    handlers._forget_auto_taken_at_decision(ctx, {'buttons': [_hud_button('Ask about the road', 'topics')]})
    assert ctx._auto_taken_labels == set()
    ctx._auto_taken_labels.add(handlers._normalize_label(TAKEN))
    handlers._forget_auto_taken_at_decision(ctx, {'buttons': [_hud_button('Travel', 'navigation')]})
    assert ctx._auto_taken_labels


def _act_result_absorbing_the_take():
    # Roadwarden: the act kept its first wait's pending (the row, before
    # the take) and carried the later wait's story onto it unpromoted.
    client = _stale_client(MockWaitResult(), MockWaitResult(events=[dict(e) for e in STORY]))
    ctx = handlers.HandlerContext(client)
    result = handlers.handle_wait(ctx, {'timeout': 1})
    assert 'will be taken automatically' in _rendered(result)
    handlers._merge_newer_render(result, handlers.handle_wait(ctx, {'timeout': 1}), keep_story=True, adopt_state=False)
    return ctx, result


def test_the_absorbed_take_reproduces_the_r23_act_result():
    _, result = _act_result_absorbing_the_take()
    text = _rendered(result)
    assert 'only option, taken automatically: ' + TAKEN in text
    assert 'will be taken automatically: ' + TAKEN in text


def test_the_act_result_does_not_re_offer_a_row_its_story_took():
    ctx, result = _act_result_absorbing_the_take()
    handlers._drop_auto_taken_from_act_result(ctx, result)
    text = _rendered(result)
    assert 'will be taken automatically' not in text and 'SCENE CONTINUES' not in text
    assert text.count(TAKEN) == 1
    assert 'No choice yet' in text


def test_the_act_result_reads_the_take_from_its_own_story():
    # Even when no wait recorded the take on the session.
    ctx, result = _act_result_absorbing_the_take()
    ctx._auto_taken_labels.clear()
    result.setdefault('_story_rows', [{'type': 'narration', 'source': 'auto_skipped', 'label': TAKEN}])
    handlers._drop_auto_taken_from_act_result(ctx, result)
    assert 'will be taken automatically' not in _rendered(result)


def test_the_act_result_keeps_a_different_successor_row():
    ctx, result = _act_result_absorbing_the_take()
    ctx._auto_taken_labels.clear()
    ctx._auto_taken_labels.add(handlers._normalize_label('Something else.'))
    result.pop('_story_rows', None)
    result.pop('story', None)
    for section in result.get('_story_render_sections') or ():
        section.pop('auto_taken_label', None)
    handlers._drop_auto_taken_from_act_result(ctx, result)
    assert 'will be taken automatically: ' + TAKEN in _rendered(result)


def _flattened_act_result():
    # Roadwarden button acts: promotion had already folded the story into
    # text and its render sections; the result carried no story rows at all,
    # and no wait recorded the take on the session.
    ctx, result = _act_result_absorbing_the_take()
    for layer in (result, result.get('_data') or {}, result.get('wait') or {}):
        layer.pop('story', None)
        layer.pop('_story_rows', None)
    ctx._auto_taken_labels.clear()
    return ctx, result


def test_a_flattened_act_result_still_reproduces_the_r24_row():
    _, result = _flattened_act_result()
    text = _rendered(result)
    assert 'only option, taken automatically: ' + TAKEN in text
    assert 'will be taken automatically: ' + TAKEN in text


def test_the_act_result_reads_the_take_from_its_render_sections():
    ctx, result = _flattened_act_result()
    handlers._drop_auto_taken_from_act_result(ctx, result)
    text = _rendered(result)
    assert 'will be taken automatically' not in text and 'SCENE CONTINUES' not in text
    assert text.count(TAKEN) == 1


def test_a_flattened_result_keeps_a_different_successor_row():
    ctx, result = _flattened_act_result()
    for section in result.get('_story_render_sections') or ():
        section.pop('auto_taken_label', None)
    handlers._drop_auto_taken_from_act_result(ctx, result)
    assert 'will be taken automatically: ' + TAKEN in _rendered(result)
