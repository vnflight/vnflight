"""Masked form text and private action arguments stay off public surfaces."""
from pathlib import Path
from types import SimpleNamespace as N

import pytest

from engine_visible_text import engine as text_engine
from native_input_submission_helpers import make_model
from sdk_action_bindings import install
from test_input_reuse_and_animation import screen_value
from test_modal_reachability import engine
from test_native_input_contract import synthetic_privacy_model
from test_rendered_text_fidelity import engine as rendered_engine
from test_session_runtime import running_bridge
from test_shim_static import exec_shim_nodes, shim_nodes
from test_visible_action_scrape import Button, Return, scrape
from vnflight.format import _format_inspect_result, build_state_data, format_state_text
from vnflight.presentation import presentation_value
from vnflight.presented_table import build_table, shown_decision_snapshot
from vnflight.shim_schema import shim_payload_error

SECRET = 'fixture-private-answer'
VERSIONS = ('7.5.2', '8.5.2')


@pytest.mark.parametrize('version', VERSIONS)
def test_submit_action_keeps_masked_screen_variable_private(running_bridge, version):
    m = synthetic_privacy_model(version, running_bridge, '*')
    owner, _, _ = screen_value(m)
    m.refresh()
    m.accept(SECRET, m.ns['_vnf_request'].request_id)
    m.ns['_vnf_execute_observation']()
    m.refresh()
    assert owner.scope['answer'] == SECRET
    assert SECRET not in repr((m.p.client.requests, m.p.client.events, m.peer.state()))

    e = engine()
    sdk = install(e.ns, version)
    root = e.add('form', label='Submit')
    # Place Submit first so hiding arguments cannot depend on child order.
    root.children.append(m.selected)
    e.ns['renpy'].display.behavior.Input = type(m.selected)
    root.child.action = sdk.Return(owner.scope['answer'])
    rendered = e.publish()
    state = e.p.bridge.get_state()
    data = build_state_data(state)
    table = build_table((None, [], presentation_value(data).get('snapshot')),
                        dict(format_state_text(data, fmt='json'), _data=data))
    checkpoint = shown_decision_snapshot(N(presented_decision=table.as_dict()))
    log = Path(e.p.bridge._log_path).read_text(encoding='utf-8')
    for surface in (log, state, rendered, checkpoint):
        assert 'Submit' in repr(surface)
        assert SECRET not in repr(surface)
    exec_shim_nodes(shim_nodes('_vnf_collect_inspect_data', '_vnf_extract_widget_label',
        '_vnf_get_focus_screen_name'), e.ns)
    e.ns.update(_vnf_apply_screen_transforms=lambda data: data, _vnf_action_transforms=[])
    inspection = e.ns['_vnf_collect_inspect_data']()
    assert inspection['scraped']['buttons'][0]['label'] == 'Submit'
    assert SECRET not in repr(inspection)
    before, = state['game_state']['interactions']
    root.child.action = sdk.Return(SECRET)
    e.publish()
    same, = e.p.bridge.get_state()['game_state']['interactions']
    root.child.action = sdk.Return(SECRET + '-changed')
    e.publish()
    changed, = e.p.bridge.get_state()['game_state']['interactions']
    assert same['id'] == before['id'] == changed['id']
    assert same['binding_revision'] == before['binding_revision'] < changed['binding_revision']


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('kind', ('Input', 'Text'))
def test_inspect_and_inferred_labels_skip_masked_tokens(version, kind):
    api = text_engine(version)
    renpy, widget, ns = rendered_engine(version)
    renpy.text.textsupport = ts = api.text.textsupport
    renpy.text.extras = api.text.extras
    exec_shim_nodes(shim_nodes('_vnf_collect_inspect_data', '_vnf_extract_widget_label',
        '_vnf_get_focus_screen_name', '_vnf_rendered_text_tokens', '_vnf_text_tokens_markup',
        '_vnf_plain_text', '_vnf_cmd_inspect'), ns)
    p = make_model(version)
    renpy.display.behavior.Input = p.Input
    if kind == 'Input':
        field = p.Input(dict(default='', editable=True, length=None,
            pixel_width=None, allow=None, exclude='{}', mask='*'))
        field.caret_pos, field.caret = len(SECRET), object()
        field.set_text = type(widget('')).set_text.__get__(field)
        field.locked, field.tokenized, field.dirty, field.text = False, False, True, None
        field.update_text(SECRET, True)
    else:
        field = widget(SECRET)
        field.mask = '*'
    field.dirty = False
    field.tokens = [tok for s in field.text for tok in (
        ts.tokenize(s) if isinstance(s, str) else [(ts.DISPLAYABLE, s)])]
    button = Button('', Return(SECRET))
    button.child, button.children = field, [field]
    focus = N(widget=button, screen=N(screen_name=('form',)), x=1, y=1, w=10, h=10)
    renpy.display.focus = N(focus_list=[focus], get_focused=lambda: button)
    events = []
    ns['vnf_player'].infer_control_labels = True
    ns.update(_vnf_runtime=N(), _vnf_client=N(push_event=events.append),
        _vnf_receipt=lambda **kw: dict(type='command_result', **kw), _vnf_mod_command_names=lambda: [],
        _vnf_get_showing_screens=lambda *a, **kw: [], _vnf_screen_input_snapshot=lambda: None,
        _vnf_apply_screen_transforms=lambda data: data, _vnf_action_transforms=[])
    ns['_vnf_cmd_inspect']('inspect', {})
    event, = events
    assert not shim_payload_error(event)
    assert event['focus_list'][0]['action_type'] == 'Return'
    assert SECRET not in repr(event)
    assert SECRET not in _format_inspect_result(event, colour=False, focus_only=True)
    assert scrape(ns, field)['texts'] == []
    assert SECRET not in ns['_vnf_button_label'](button, button.action, 'Button')
    row, = scrape(ns, button)['buttons']
    assert SECRET not in repr((row['label'], row['action_strs']))
    exec_shim_nodes(shim_nodes('_vnf_cmd_dump_tree', '_vnf_layer_caption_text'), ns)
    renpy.get_screen = lambda tag: field
    ns['_vnf_log'] = lambda message: None
    assert SECRET not in repr(ns['_vnf_cmd_dump_tree']('dump_tree', dict(screen='form')))
    assert ns['_vnf_layer_caption_text'](field) is None


def test_focus_only_actions_omit_private_arguments_when_owner_is_opaque():
    from test_action_metadata_containment import fixture, publish
    f, logs = fixture(focus=True)
    button = Button('Submit', Return(SECRET))
    field = Button('', Return(SECRET))
    field.child.mask = '*'
    f.ns['vnf_player'].infer_control_labels = True
    publish(f, [button, field], focus=True)
    state = f.p.bridge.get_state()
    assert 'Submit' in repr(state)
    assert SECRET not in repr(state)


@pytest.mark.parametrize('infer', (False, True))
def test_separate_submit_screen_does_not_describe_masked_sibling(infer):
    e = engine()
    e.ns['vnf_player'].infer_control_labels = infer
    sdk = install(e.ns, '8.5.2')
    submit = e.add('controls', label='Submit')
    submit.child.action = sdk.Return(SECRET)
    e.ns["_vnf_author_text"] = lambda *a: {"description": SECRET}
    if infer:
        submit.child.child.text = ['']
    form = e.add('form', label='Field')
    form.child.child.mask = '*'
    screens, complete = e.ns['_vnf_walk_action_screens']([('controls', submit), ('form', form)])
    assert complete
    button, = screens[0]['buttons']
    assert SECRET not in repr((button['action_strs'], button['label'], button.get("description"),
                               screens[0]['choices']))


def test_error_screen_retains_recovery_controls_without_traceback_text():
    e = engine()
    screen = e.add("_exception", label="Retry")
    text = type(screen.child.child)(SECRET)
    screen.children = [text, screen.child]
    walk = e.ns["_vnf_walk_action_screens"]
    public, _ = walk([("public", screen)])
    assert SECRET in repr(public[0]["texts"])
    protected, complete = walk([("_exception", screen)])
    assert complete and protected[0]["buttons"]
    assert not protected[0]["texts"]
