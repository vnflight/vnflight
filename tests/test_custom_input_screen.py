"""A shim must not change the result of a game's custom input screen."""

import json
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


class _NativeField:
    """Native Input uses an instance dictionary, unlike SimpleNamespace."""
    def __init__(self, **fields):
        self.mask = None
        self.__dict__.update(fields)


@pytest.mark.parametrize('legacy', [False, True])
def test_rollback_input_publishes_after_resume_and_survives_interact(legacy):
    from vnflight.bridge import GameState

    game = GameState()
    events = []
    request = NS(request_id=None, input_delivery={}, poll_scope=None)

    def activate(request_id, scope=None):
        request.request_id = request_id
        request.poll_scope = scope

    def clear():
        request.request_id = None
        request.poll_scope = None

    def resume():
        events.append('game_resumed')
        game.push_event(dict(type='game_resumed', reason='rollback'))

    def publish(kind, **fields):
        events.append(kind)
        game.set_pending_request(dict(type=kind, id='restored-input', **fields))
        return 'restored-input'

    def original(prompt, **kwargs):
        ns['_vnf_observe_rollback_resume']()  # Engine interact callback.
        assert events == ['game_resumed']
        draw(prompt)
        assert events == ['game_resumed', 'input_request']
        assert game.pending_request['id'] == request.request_id == 'restored-input'
        ok, error = game.submit_action(dict(type='input', request_id=request.request_id,
            text='Mira', instance_id=game.instance_id, reset_generation=game.reset_generation))
        assert ok, error
        return 'Mira'

    ns = load_shim_functions('_vnf_input_wrapper', '_vnf_observe_rollback_resume', namespace={
        'vnf_player': NS(enabled=True, debug=False), '_vnf_original_input': original,
        '_vnf_is_legacy': legacy, '_vnf_is_renpy6': legacy,
        '_vnf_sys_mod': NS(_vnf_rollback_pending=[legacy]),
        '_vnf_rollback_resume_seen': [False], '_vnf_finish_rollback_resume': resume,
        '_vnf_request': request, '_VNF_CONTROL_EXCEPTIONS': (),
        '_vnf_set_active_input_request': activate,
        '_vnf_clear_active_request': clear,
        '_vnf_transform_input_prompt': lambda prompt, default, screen: prompt,
        '_vnf_stringify': str, '_vnf_text': str, '_vnf_log': lambda msg: None,
        '_vnf_time': NS(time=lambda: 12),
        'renpy': NS(game=NS(after_rollback=not legacy),
            text=NS(extras=NS(filter_text_tags=lambda text, **kw: text))),
        '_vnf_client': NS(push_request=publish, cancel_request_retry=lambda rid: None,
            push_event_sync=game.push_event),
    })
    from native_input_helpers import install_prompt_draw
    draw = install_prompt_draw(ns)
    ns['_vnf_runtime'].rollback_serial = 1  # Accepted on both SDK paths.
    assert ns['_vnf_input_wrapper']('Name?') == 'Mira'


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("result", [True, False, None, 42, object(), "", "Alex"])
def test_custom_input_return_is_preserved_and_receipt_is_truthful(enabled, result):
    events, cancelled = [], []
    request = NS(request_id=None, input_delivery={}, poll_scope=None)

    def activate(request_id, scope=None):
        request.request_id = request_id
        request.poll_scope = scope
        request.input_delivery = {"input_nonce": "typed-name", "submitted": True,
                                  "text": "Alex"}

    def clear():
        request.request_id = None
        request.poll_scope = None

    def original(prompt, **kwargs):
        assert kwargs["screen"] == "custom_name"
        if enabled:
            draw(prompt)
        return result

    ns = load_shim_functions("_vnf_input_wrapper", namespace={
        "vnf_player": NS(enabled=enabled, debug=False),
        "_vnf_original_input": original, "_vnf_is_legacy": False,
        "_vnf_request": request, "_VNF_CONTROL_EXCEPTIONS": (),
        "_vnf_set_active_input_request": activate,
        "_vnf_clear_active_request": clear,
        "_vnf_transform_input_prompt": lambda prompt, default, screen: prompt,
        "_vnf_stringify": str, "_vnf_text": str, "_vnf_log": lambda msg: None,
        "_vnf_time": NS(time=lambda: 12),
        "renpy": NS(text=NS(extras=NS(filter_text_tags=lambda text, **kw: text))),
        "_vnf_client": NS(push_request=lambda *args, **kw: "name",
            cancel_request_retry=cancelled.append, push_event_sync=events.append),
    })
    from native_input_helpers import install_prompt_draw
    draw = install_prompt_draw(ns)
    actual = ns["_vnf_input_wrapper"]("Name?", default="Sylvie", screen="custom_name")
    assert actual is result
    if not enabled:
        assert events == cancelled == []
        return
    assert cancelled == ["name"] and request.request_id is None
    assert len(events) == 1
    receipt = events[0]
    assert receipt["request_id"] == "name"
    assert receipt["input_nonce"] == "typed-name"
    assert receipt["success"] is isinstance(result, str)
    if isinstance(result, str):
        assert receipt["value"] == result
        assert "reason" not in receipt
    else:
        assert receipt["reason"] == "cancelled"
        if result is None or isinstance(result, (bool, int)):
            assert receipt["value"] == result
    # Custom screens may return arbitrary Python objects; they must reach the
    # game unchanged without making the bridge's cancellation unserializable.
    json.dumps(receipt, allow_nan=False)


def test_input_width_uses_native_rejection_before_changing_game_variable():
    changes = []

    class Input:
        content = "Old"
        editable = True
        pixel_width = 20
        caret_pos = 3

        def update_text(self, content, editable, check_size=False):
            # Model the real renderer's measured width, with a wide glyph:
            # engine update_text rejects before content/changed are updated.
            width = sum(30 if char == "W" else 8 for char in content)
            assert check_size is True
            if width > self.pixel_width:
                self.caret_pos = self.old_caret_pos
                return
            if content != self.content:
                self.content = content
                changes.append(content)

    widget = Input()
    ns = load_shim_functions("_vnf_show_input_text", "_vnf_constrain_input_text", namespace={
        "_vnf_find_input_widget": lambda: widget,
        "_vnf_synthetic_input_req": None,
        "_vnf_request": NS(input_delivery={"accepted": True}),
        "renpy": NS(exports=NS(restart_interaction=lambda: None), display=NS(screen=NS())),
    })
    ns['_vnf_input_observation_current'] = lambda: True
    assert ns["_vnf_show_input_text"]("AWBC") is True
    assert widget.content == "AB"
    assert changes == ["", "A", "AB"]
    assert widget.caret_pos == 2
    for _ in range(15):
        assert ns["_vnf_show_input_text"]("AWBC") is True
    assert widget.content == "AB" and changes == ["", "A", "AB"]


def test_two_fields_are_offered_separately_and_replaced_screen_cancels_delivery():
    requests, events = [], []
    request = NS(request_id=None, input_delivery={})
    owner = [object()]
    first, second = _NativeField(editable=True, content=""), _NativeField(editable=True, content="")

    def push(kind, **kwargs):
        requests.append(kwargs)
        return "field-" + str(len(requests))

    def activate(identity):
        request.request_id = identity
        request.input_delivery = {}

    ns = load_shim_functions("_vnf_refresh_screen_inputs", "_vnf_input_screen_still_filled",
        "_vnf_input_field_key",
        namespace={"_vnf_synthetic_input_req": None, "_vnf_request": request,
            "_vnf_screen_input_tag": [None], "_vnf_screen_input_key": [None],
            "_vnf_screen_input_widget": [None], "_vnf_screen_input_owner": [None],
            "_vnf_filled_input_screen": [None], "_vnf_log": lambda message: None,
            "_vnf_transform_input_prompt": lambda prompt: "Adapted: " + prompt,
            "_vnf_set_active_input_request": activate,
            "_vnf_clear_active_request": lambda: setattr(request, "request_id", None),
            "_vnf_client": NS(push_request=push, push_event_sync=events.append),
            "_vnf_time": NS(time=lambda: 1),
            "renpy": NS(exports=NS(get_screen=lambda tag, layer=None: owner[0])),
        })

    # Field-binding tests model an already active acquisition; worker lifecycle
    # is exercised against the actual setters in test_legacy_transport_workers.
    ns["_vnf_request_poll_current"] = lambda owner: True
    def scrape():
        return ns["_vnf_refresh_screen_inputs"]([dict(_tag="form", modal=True, texts=["Name"],
                _input_widgets=[((0,), first), ((1,), second)])])

    assert scrape() is True
    assert ns["_vnf_screen_input_widget"][0] is first
    assert "field 1 of 2" in requests[0]["prompt"]
    assert requests[0]["prompt"].startswith("Adapted: ")
    # Model the completed input's existing receipt/clear path.
    ns["_vnf_filled_input_screen"][0] = {
        (None, "form"): (owner[0], [ns["_vnf_input_field_key"]((0,), first)], [first.content])}
    ns["_vnf_synthetic_input_req"] = None
    request.request_id = None
    scrape()
    assert ns["_vnf_screen_input_widget"][0] is second
    assert "field 2 of 2" in requests[1]["prompt"]
    request.input_delivery = {"input_nonce": "second-delivery", "accepted": True}
    scrape()
    assert len(requests) == 2 and events == []
    owner[0] = object()
    scrape()
    assert events[0]["request_id"] == "field-2"
    assert events[0]["input_nonce"] == "second-delivery" and events[0]["success"] is False
    assert len(requests) == 3
    assert ns["_vnf_screen_input_widget"][0] is first


def test_input_inside_button_is_discovered_but_readonly_field_is_not_offered():
    from test_control_scraping_transforms import _text_namespace

    class Input:
        editable = False

    class Button:
        children = [Input()]
        child = children[0]
        action = None

    ns = load_shim_functions("_vnf_walk_screen", "_vnf_button_subtree", "_vnf_button_label",
        "_vnf_action_label_hint", "_vnf_labelize_action_identifier", "_vnf_substitute",
        namespace=_text_namespace())
    data = dict(texts=[], choices=[], value_map={}, buttons=[])
    ns["_vnf_walk_screen"](Button(), data)
    assert data["_has_input_widget"] is True
    assert data["_input_widgets"] == [((0,), Button.child)]
    # InputValue controls editability; a normal click can enable this field.
    assert data["_input_widgets"][0][1].editable is False


def _field_environment():
    requests, events, owners = [], [], {"form": NS(modal=True), "other": NS(modal=True)}
    request = NS(request_id=None, is_input=True, input_delivery={})
    def activate(identity):
        request.request_id, request.input_delivery = identity, {}
    ns = load_shim_functions("_vnf_refresh_screen_inputs", "_vnf_input_screen_still_filled",
        "_vnf_input_field_key", namespace={
            "_vnf_synthetic_input_req": None, "_vnf_request": request,
            "_vnf_screen_input_tag": [None], "_vnf_screen_input_key": [None],
            "_vnf_screen_input_widget": [None], "_vnf_screen_input_owner": [None],
            "_vnf_filled_input_screen": [None], "_vnf_log": lambda message: None,
            "_vnf_transform_input_prompt": lambda prompt: prompt,
            "_vnf_set_active_input_request": activate,
            "_vnf_clear_active_request": lambda: setattr(request, "request_id", None),
            "_vnf_client": NS(push_request=lambda *a, **kw: requests.append(kw) or str(len(requests)),
                push_event_sync=events.append), "_vnf_time": NS(time=lambda: 1),
            "renpy": NS(exports=NS(current_interact_type=lambda: 'misc',
                get_screen=lambda name, layer=None: owners.get(name)))})
    ns["_vnf_request_poll_current"] = lambda owner: True
    return ns, request, requests, events, owners


class _InputValue(NS):
    def set_text(self, value):
        pass


def _field(variable="first", location=("screen.rpy", 12), editable=True):
    # Native Input stores a bound value.set_text callback even though
    # InputValue equality, unlike method identity, survives reconstruction.
    value = _InputValue(variable=variable)
    return _NativeField(editable=editable, content="", value=value, changed=value.set_text, _location=location)


def _screen(widget, tag="form"):
    return dict(_tag=tag, modal=True, texts=["Name"], _input_widgets=[((0,), widget)])


@pytest.mark.parametrize("replacement", [
    _field("last"), _field(location=("screen.rpy", 15)), _field(editable=False)])
def test_same_path_replacement_cannot_inherit_an_accepted_delivery(replacement):
    ns, request, requests, events, _ = _field_environment()
    scrape = ns["_vnf_refresh_screen_inputs"]
    scrape([_screen(_field())])
    request.input_delivery = dict(input_nonce="old", accepted=True, text="Alice")
    scrape([_screen(replacement)])
    assert len(events) == 1 and events[0]["success"] is False
    assert events[0]["input_nonce"] == "old"
    if replacement.editable:
        assert len(requests) == 2 and not request.input_delivery.get("accepted")
        assert not request.input_delivery.get("input_nonce")
    else:
        assert request.request_id is None


def test_routine_widget_reconstruction_keeps_its_delivery():
    ns, request, requests, events, _ = _field_environment()
    scrape = ns["_vnf_refresh_screen_inputs"]
    scrape([_screen(_field())])
    request.input_delivery = dict(input_nonce="same", accepted=True, text="Alice")
    rebuilt = _field()
    scrape([_screen(rebuilt)])
    assert len(requests) == 1 and events == []
    assert request.input_delivery["input_nonce"] == "same"
    assert ns["_vnf_screen_input_widget"][0] is rebuilt


def test_completed_fields_on_two_screens_remain_completed_but_new_destination_does_not():
    ns, request, requests, events, owners = _field_environment()
    first, second = _field(), _field("second")
    key = ns["_vnf_input_field_key"]
    ns["_vnf_filled_input_screen"][0] = {
        (None, "form"): (owners["form"], [key((0,), first)], [first.content]),
        (None, "other"): (owners["other"], [key((0,), second)], [second.content])}
    scrape = ns["_vnf_refresh_screen_inputs"]
    scrape([_screen(_field()), _screen(_field("second"), "other")])
    assert requests == events == []
    scrape([_screen(_field("last")), _screen(_field("second"), "other")])
    assert len(requests) == 1 and request.request_id == "1"
    assert ns["_vnf_screen_input_tag"][0] == "form"
    assert ns["_vnf_input_screen_still_filled"]("other", key((0,), second))


@pytest.mark.parametrize("closes", [False, True])
def test_native_confirm_reopens_only_a_surviving_form_after_the_click_draws(closes):
    from test_target_hover_activation import setup

    click = setup()
    ns, request, requests, events, owners = _field_environment()
    owners["form"] = click.owner
    widget = _field()
    widget.content = "Al"
    key = ns["_vnf_input_field_key"]((0,), widget)
    ns["_vnf_filled_input_screen"][0] = {(None, "form"): (click.owner, [key], ["Al"])}
    def confirm():
        if closes:
            click.e.layers["screens"].clear()
        elif len(widget.content) < 3:
            click.owner.scope["notice"] = "Too short"
    click.owner.child.action = click.sdk.Function(confirm)

    def scrape():
        screens = [_screen(widget)] if click.e.layers["screens"] else []
        ns["_vnf_refresh_screen_inputs"](screens, click_frame=click.ns["_vnf_click_render_ready"]())

    click.queue()
    click.ns["_vnf_execute_native_action_once"]()  # Hover only.
    click.frame()
    scrape()
    click.ns["_vnf_execute_native_action_once"]()
    assert click.ending()[0]["click_executed"]
    scrape()
    assert not requests
    click.frame()
    scrape()
    scrape()
    if closes:
        assert not requests and request.request_id is None
    else:
        assert click.owner.scope["notice"] == "Too short"
        assert len(requests) == 1 and requests[0]["default"] == "Al"
        # A pending correction does not prevent another button activation.
        active = click.ns["_vnf_request"]
        active.request_id, active.is_input = request.request_id, True
        click.ns["_vnf_runtime"]._vnf_synthetic_input_req = active.request_id
        click.queue("another-click")
        click.ns["_vnf_execute_native_action_once"]()
        click.frame()
        click.ns["_vnf_execute_native_action_once"]()
        assert any(row.get("nonce") == "another-click" and row.get("click_executed")
                   for row in click.e.p.events)


def test_form_correction_offers_each_editable_field_once_without_looping():
    ns, request, requests, events, owners = _field_environment()
    fields = [_field(), _field("second"), _field("disabled", editable=False)]
    widgets = [((i,), widget) for i, widget in enumerate(fields)]
    keys = [ns["_vnf_input_field_key"](*row) for row in widgets]
    filled = (owners["form"], list(keys), ["", "", ""])
    ns["_vnf_filled_input_screen"][0] = {(None, "form"): filled}
    def scrape(frame):
        ns["_vnf_refresh_screen_inputs"]([dict(_tag="form", modal=True, texts=[],
            _input_widgets=widgets)], click_frame=frame)

    scrape(dict(owner=owners["other"]))
    assert not requests
    frame = dict(owner=owners["form"])
    for index in (0, 1):
        scrape(frame)
        assert ns["_vnf_screen_input_widget"][0] is fields[index]
        assert request.request_id == str(index + 1)
        filled[1].append(keys[index])
        filled[2].append("")
        ns["_vnf_synthetic_input_req"] = request.request_id = None
    fields[-1].editable = True
    scrape(frame)
    scrape(None)
    assert len(requests) == 2 and request.request_id is None and not events


def test_readonly_field_is_not_offered_until_its_input_value_is_enabled():
    ns, _, requests, _, _ = _field_environment()
    ns["_vnf_refresh_screen_inputs"]([_screen(_field(editable=False))])
    assert requests == []
    ns["_vnf_refresh_screen_inputs"]([_screen(_field(editable=True))])
    assert len(requests) == 1


@pytest.mark.parametrize("completed", [False, True])
def test_input_survives_disappearing_hint_and_opaque_value_rebuild(completed):
    class CustomValue:
        def set_text(self, text):
            pass
    ns, request, requests, events, owners = _field_environment()
    def frame(path):
        value = CustomValue()
        return dict(_tag="form", modal=True, texts=[], _input_widgets=[(path, _NativeField(
            editable=True, content="Alice", value=value, changed=value.set_text,
            _location=("custom.rpy", 42)))])
    scrape = ns["_vnf_refresh_screen_inputs"]
    scrape([frame((1,))])
    request.input_delivery = dict(input_nonce="same", accepted=True, text="Alice")
    if completed:
        ns["_vnf_filled_input_screen"][0] = {
            (None, "form"): (owners["form"], [ns["_vnf_screen_input_key"][0]], ["Alice"])}
        ns["_vnf_synthetic_input_req"] = None
        request.request_id = None
    for path in ((0,), (2,), (0,)):
        scrape([frame(path)])
    assert len(requests) == 1 and events == []
    if not completed:
        assert request.input_delivery["input_nonce"] == "same"


def test_repeated_declaration_fields_remain_distinct_when_a_hint_moves():
    ns, request, requests, events, owners = _field_environment()
    scrape = ns["_vnf_refresh_screen_inputs"]
    def frame(offset):
        return dict(_tag="form", modal=True, texts=[], _input_widgets=[
            ((offset,), _field()), ((offset + 1,), _field())])
    scrape([frame(1)])
    ns["_vnf_filled_input_screen"][0] = {
        (None, "form"): (owners["form"], [ns["_vnf_screen_input_key"][0]], [""])}
    ns["_vnf_synthetic_input_req"] = None
    request.request_id = None
    scrape([frame(0)])
    assert len(requests) == 2 and not events
    assert ns["_vnf_screen_input_key"][0][-1] == 1


@pytest.mark.parametrize('called', [False, True])
def test_nonmodal_input_only_owns_progress_when_its_screen_is_called(called):
    ns, request, requests, _, _ = _field_environment()
    ns['renpy'].exports.current_interact_type = lambda: 'say'
    ns['_vnf_called_screen_owner'] = lambda binding=False: dict(screen='form', layer='screens') if called else None
    screen = _screen(_field())
    screen['_layer'] = 'screens'
    screen['modal'] = False
    assert ns['_vnf_refresh_screen_inputs']([screen]) is called
    assert bool(requests) is called
    assert bool(request.request_id) is called


def test_unreadable_declared_slot_does_not_match_another_field():
    ns, request, requests, events, _ = _field_environment()

    class Row:
        identity_fields = ("owner",)
        equality_fields = ("slot",)
        owner = object()

        @property
        def slot(self):
            pytest.fail("passive discovery must not resolve the slot")

        def set_text(self, text):
            pytest.fail("passive discovery must not edit the field")

    def field():
        widget = _field()
        widget.value = Row()
        widget.changed = widget.value.set_text
        return _screen(widget)

    scrape = ns["_vnf_refresh_screen_inputs"]
    scrape([field()])
    request.input_delivery = dict(input_nonce="original", accepted=True, text="Alice")
    scrape([field()])
    assert len(requests) == 2 and not request.input_delivery.get("accepted")
    assert len(events) == 1 and events[0]["input_nonce"] == "original" and not events[0]["success"]


@pytest.mark.parametrize('case', ['closure', 'default', 'sibling', 'action'])
def test_recreated_function_cannot_redirect_an_answer(case):
    ns, request, requests, events, _ = _field_environment()
    scrape = ns['_vnf_refresh_screen_inputs']

    def row(sink):
        widget = _field()
        widget.value = None
        widget.changed = lambda text: sink.append(text)
        if case == 'sibling':
            widget.changed = lambda text: writes.append(text)
        if case == 'default':
            widget.changed = lambda text, dest=sink: dest.append(text)
        if case == 'action':
            widget.changed = None
            widget.action = lambda: sink.append('enter')
        return widget

    writes = []
    first = row(writes)
    next_field = row(writes if case == 'sibling' else [])
    screen = _screen(first)
    if case == 'sibling':
        screen['_input_widgets'].append(((1,), next_field))
    scrape([screen])
    request.input_delivery.update(input_nonce='old', accepted=True, text='Alice')
    scrape([_screen(next_field)])
    assert len(events) == 1 and events[0]['success'] is False
    assert events[0]['input_nonce'] == 'old'
    assert len(requests) == 2 and not request.input_delivery.get('accepted')


def test_recreated_function_is_authorized_only_on_the_observed_redraw():
    ns, request, requests, events, _ = _field_environment()

    def rebuild():
        return lambda text: None

    for _ in range(3):
        widget = _field()
        widget.value = None
        widget.changed = rebuild()
        ns['_vnf_refresh_screen_inputs']([_screen(widget)])
    assert len(requests) == 1 and not events
    check = ns['_vnf_input_callbacks_current']
    assert check(widget, request.input_delivery)
    widget.changed = rebuild()
    assert not check(widget, request.input_delivery)
