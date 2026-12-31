"""Caption lifetime contracts; SDK materialization is checked separately."""
from types import SimpleNamespace as NS

import pytest

from test_normal_play_surface_followup import text_namespace


def setup():
    events = []
    ns, translated = text_namespace(events)
    ns['vnf_player'].scrape_screens = True
    def show(text="Later", tag="text", **kwargs):
        ns["_vnf_call_visual"]("show", ns["native_show"], (tuple(tag.split() + [repr(text)]),), kwargs)
    def texts():
        return [row["text"] for row in events if row.get("source") == "text_overlay"]
    return ns, show, texts, events


@pytest.mark.parametrize("name", ["text", "vtext", "chapter", "chapter heading"])
def test_registered_parameterized_caption_is_read_without_reparameterizing(name):
    ns, show, texts, _ = setup()
    images = ns["renpy"].display.image.images
    images[tuple(name.split())] = ns["renpy"].text.extras.ParameterizedText()
    # The materialized reference carries its already resolved registry name.
    show(tag=name)
    assert texts() == ["Later"]


def test_nested_show_publishes_both_caption_tags_once_in_order():
    ns, _, texts, events = setup()
    native = ns["native_show"]
    call = ns["_vnf_call_visual"]

    def game_show(name):
        call("show", native, (name,), {})
        call("show", native, (("vtext", "'Harbour'"),), {})

    call("show", game_show, (("text", "'Night 3'"),), {})
    assert texts() == ["Night 3", "Harbour"]
    assert [row["type"] for row in events].count("show") == 1
    assert ns["_vnf_client"]._visual_last_story_id == events[-1]["story_id"]


def test_nested_show_checks_final_scene_after_the_outer_hook_returns():
    ns, _, texts, _ = setup()
    call = ns["_vnf_call_visual"]

    def game_show(name):
        ns["native_show"](name)
        call("show", ns["native_show"], (("vtext", "'Transient'"),), {})
        ns["native_hide"]("vtext")

    call("show", game_show, (("text", "'Night 3'"),), {})
    assert texts() == ["Night 3"]


def test_continuous_reposition_and_noop_are_not_new_story_occurrences():
    ns, show, texts, events = setup()
    show()
    show(at_list=[object()])
    ns["_vnf_call_visual"]("show", lambda *a, **kw: None, (("text", "missing"),), {})
    assert texts() == ["Later"]
    show("Earlier")
    assert texts() == ["Later", "Earlier"]
    assert len({row["story_id"] for row in events if "story_id" in row}) == 2


@pytest.mark.parametrize("boundary", ["hide", "empty", "replacement", "disable", "reset"])
def test_new_native_caption_lifetime_can_repeat_the_same_text(boundary):
    ns, show, texts, _ = setup()
    show()
    if boundary == "hide":
        ns["_vnf_call_visual"]("hide", ns["native_hide"], ("text",), {})
    elif boundary == "empty":
        show("")
    elif boundary == "replacement":
        ns["_vnf_call_visual"]("show", ns["native_show"], ("text",), {"what": object()})
    elif boundary == "disable":
        ns["vnf_player"].enabled = False
        show("Unobserved")
        ns["vnf_player"].enabled = True
    else:
        ns["_vnf_reset_timeline_state"]("start")
    show()
    assert texts() == ["Later", "Later"]


@pytest.mark.parametrize("kind", ["show", "hide", "scene"])
def test_native_failures_keep_the_live_baseline_and_propagate(kind):
    ns, show, texts, _ = setup()
    show()
    def failed(*args, **kwargs): raise ValueError("owned native error")
    with pytest.raises(ValueError, match="owned native error"):
        ns["_vnf_call_visual"](kind, failed, ("text",), {})
    show()
    assert texts() == ["Later"]


def test_arbitrary_image_error_text_and_opaque_children_are_not_captions():
    ns, _, _, _ = setup()
    Text = ns["renpy"].text.text.Text
    ImageReference = ns["renpy"].display.image.ImageReference
    read = ns["_vnf_layer_caption_text"]
    assert read(ImageReference(("unknown",), Text("Image not found"))) is None
    assert read(NS(child=Text("Hidden unknown container"))) is None
    assert read(Text("An explicit caption")) == "An explicit caption"


def test_failed_admission_does_not_mark_a_caption_as_delivered():
    ns, show, texts, events = setup()
    original = ns["_vnf_client"].push_event
    ns["_vnf_client"].push_event = lambda event, **kwargs: None
    show()
    assert ns["_vnf_layer_caption_state"]() == {}
    ns["_vnf_client"].push_event = original
    show()
    show()
    assert texts() == ["Later"]


def test_parameterized_image_without_parameters_is_not_a_caption():
    ns, _, _, _ = setup()
    Text = ns['renpy'].text.text.Text
    ImageReference = ns['renpy'].display.image.ImageReference
    ns['renpy'].display.image.images[('top_text',)] = ns['renpy'].text.extras.ParameterizedText()
    error = ImageReference(('top_text',), Text('takes a single string parameter'))
    assert ns['_vnf_layer_caption_text'](error) is None


@pytest.mark.parametrize('nested_reference', [False, True])
def test_registered_native_transform_keeps_its_materialized_text(nested_reference):
    ns, _, _, _ = setup()
    r = ns['renpy']
    Text, Transform = r.text.text.Text, r.display.transform.Transform
    ImageReference = r.display.image.ImageReference
    caption = Text('Three years later')
    if nested_reference:
        r.display.image.images[('caption',)] = caption
        caption = ImageReference(('caption',), caption)
    registered = Transform(caption)
    registered.function = lambda *a: pytest.fail('Caption observation ran a transform callback')
    r.display.image.images[('chapter',)] = registered
    materialized = Transform(caption)
    shown = ImageReference(('chapter',), materialized)
    assert ns['_vnf_layer_caption_text'](shown) == 'Three years later'


def test_named_transform_caption_reaches_events_and_restore_snapshot():
    ns, _, texts, events = setup()
    r = ns['renpy']
    Text, Transform = r.text.text.Text, r.display.transform.Transform
    r.display.image.images[('chapter',)] = Transform(Text('The next morning'))
    shown = r.display.image.ImageReference(('chapter',), Transform(Text('The next morning')))
    scenes = r.game.context().scene_lists
    scenes.get_displayable_by_tag = lambda layer, tag: shown
    scenes.layers = {'master': [NS(tag='chapter', displayable=shown)]}
    r.config = NS(layers=['master'], top_layers=[])
    ns['_vnf_call_visual']('show', lambda *a, **kw: None, ('chapter',), {})
    assert texts() == ['The next morning']
    assert ns['_vnf_layer_caption_snapshot']() == [(('master', 'chapter'), 'The next morning')]
    ns['_vnf_call_visual']('show', lambda *a, **kw: None, ('chapter',), {})
    assert texts() == ['The next morning']


def test_named_transform_failure_or_missing_inner_image_is_not_story_text():
    ns, _, _, _ = setup()
    r = ns['renpy']
    Text, Transform = r.text.text.Text, r.display.transform.Transform
    ImageReference = r.display.image.ImageReference
    r.display.image.images[('chapter',)] = Transform(Text('Expected caption'))
    read = ns['_vnf_layer_caption_text']
    assert read(ImageReference(('chapter',), Text('Duplication failed'))) is None
    assert read(ImageReference(('chapter',), Transform(
        ImageReference(('missing',), Text('Image not found'))))) is None


@pytest.mark.parametrize('kind', ['transform', 'reference', 'text'])
def test_caption_traversal_does_not_evaluate_game_subclass_properties(kind):
    ns, _, _, _ = setup()
    r = ns['renpy']
    Text, Transform = r.text.text.Text, r.display.transform.Transform
    ImageReference = r.display.image.ImageReference
    base, field = {'transform': (Transform, 'child'), 'reference': (ImageReference, 'name'),
                   'text': (Text, 'text')}[kind]
    def read(_self): pytest.fail('Caption observation read a game property')
    Custom = type('Custom', (base,), {field: property(read)})
    custom = object.__new__(Custom)
    r.display.image.images[('chapter',)] = Transform(custom)
    assert ns['_vnf_layer_caption_text'](ImageReference(('chapter',), Transform(custom))) is None


def test_caption_traversal_does_not_compare_an_unknown_metaclass():
    ns, _, _, _ = setup()
    r = ns['renpy']
    Transform = r.display.transform.Transform
    class Meta(type):
        def __eq__(cls, other): pytest.fail('Caption observation compared a game type')
    Custom = Meta('Custom', (Transform,), {})
    r.display.image.images[('chapter',)] = Custom(r.text.text.Text('Unknown renderer'))
    shown = r.display.image.ImageReference(('chapter',), r.display.image.images[('chapter',)])
    assert ns['_vnf_layer_caption_text'](shown) is None


def test_native_atl_caption_uses_only_current_child_and_bounds_cycles():
    ns, _, _, _ = setup()
    r = ns['renpy']
    Text, Transform = r.text.text.Text, r.display.transform.Transform
    class ATLTransform(Transform):
        def execute(self, *args): pytest.fail('Caption observation executed ATL')
    r.display.transform.ATLTransform = ATLTransform
    registered = ATLTransform(Text('Already materialized'))
    r.display.image.images[('chapter',)] = registered
    shown = r.display.image.ImageReference(('chapter',), registered)
    assert ns['_vnf_layer_caption_text'](shown) == 'Already materialized'
    registered.child = shown
    assert ns['_vnf_layer_caption_text'](shown) is None


def test_restore_uses_bottom_layers_and_excludes_retiring_native_tags():
    ns, _, _, _ = setup()
    Text = ns['renpy'].text.text.Text
    scenes = ns['renpy'].game.context().scene_lists
    scenes.layers = {'under': [NS(tag='caption', displayable=Text('Bottom caption'))],
        'master': [NS(tag='hide$old', displayable=Text('Fading')),
                   NS(tag='replaced$old', displayable=Text('Replaced'))]}
    scenes.get_displayable_by_tag = lambda layer, tag: next(
        (row.displayable for row in scenes.layers[layer] if row.tag == tag), None)
    ns['renpy'].config = NS(bottom_layers=['under'], layers=['master', 'under'], top_layers=[])
    assert ns['_vnf_layer_caption_snapshot']() == [(('under', 'caption'), 'Bottom caption')]


def test_native_caption_snapshot_excludes_retired_entries_and_seeds_after_admission():
    ns, _, texts, events = setup()
    Text = ns["renpy"].text.text.Text
    shown = Text("Saved chapter")
    scenes = ns["renpy"].game.context().scene_lists
    scenes.layers = {"master": [NS(tag="caption", displayable=shown),
                                NS(tag="retired", displayable=Text("Old"))]}
    scenes.get_displayable_by_tag = lambda layer, tag: shown if tag == "caption" else None
    ns["renpy"].config = NS(layers=["master"], top_layers=[])
    state = {"restore_id": "restore", "ready": False}
    snapshot = dict(screen_content=dict(texts=["Menu body"]),
                    game_state=dict(interactions=[], snapshot_texts=["Menu body"]))
    ns["_vnf_client"]._queue_post = lambda *a, **kw: None
    ns["_vnf_publish_restore_capture"](state, snapshot, {"pending_request": None})
    assert not state["ready"] and ns["_vnf_layer_caption_state"]() == {}
    ns["_vnf_client"]._queue_post = lambda path, event, **kw: events.append(event) or object()
    ns["_vnf_publish_restore_capture"](state, snapshot, {"pending_request": None})
    result = events[-1]
    assert result["screen_content"]["texts"] == result["game_state"]["snapshot_texts"] == ["Menu body", "Saved chapter"]
    assert state["ready"] and not texts()
    assert ns["_vnf_layer_caption_state"]() == {("master", "caption"): "Saved chapter"}


def test_a_layer_rebuilt_before_the_rollback_notice_is_not_new_story():
    ns, show, texts, events = setup()
    runtime = ns["_vnf_runtime"]
    show("Day one")
    ns["_vnf_call_visual"]("hide", ns["native_hide"], ("text",), {})
    # The log has rolled back, but no say or menu has started the new timeline.
    runtime.rollback_serial = 1
    runtime.rollback_observed_serial = 0
    show("Day one")
    assert texts() == ["Day one"]
    assert runtime.rollback_observed_serial == 0
    runtime.rollback_observed_serial = 1
    ns["_vnf_reset_timeline_state"]("rollback")
    ns["_vnf_call_visual"]("hide", ns["native_hide"], ("text",), {})
    show("Day one")
    assert texts() == ["Day one", "Day one"]


@pytest.mark.parametrize("removed", [False, True])
def test_hidden_layer_caption_waits_for_first_visible_draw(removed):
    ns, _, texts, _ = setup()
    r = ns["renpy"]
    Text, Transform = r.text.text.Text, r.display.transform.Transform
    fade = Transform(Text("The next morning"))
    fade.state = NS(alpha=0.0)
    shown = Transform(fade)
    scenes = r.game.context().scene_lists
    scenes.get_displayable_by_tag = lambda layer, tag: shown
    scenes.layers = {"master": [NS(tag="chapter", displayable=shown)]}
    r.config = NS(layers=["master"], top_layers=[])
    ns["_vnf_call_visual"]("show", lambda *a, **kw: None, ("chapter",), {})
    assert not texts() and not ns["_vnf_layer_caption_snapshot"]()
    observe = ns["_vnf_observe_layer_text"]
    observe((), {}, "draw")
    assert not texts()
    if removed:
        shown = None
        observe((), {}, "hide")
    fade.state.alpha = 0.1
    observe((), {}, "draw")
    fade.state.alpha = 1.0
    observe((), {}, "draw")
    assert texts() == ([] if removed else ["The next morning"])
    if removed:
        assert not ns["_vnf_layer_caption_state"]()


def test_layer_caption_defers_uninitialized_atl_until_visible():
    ns, _, texts, _ = setup()
    r = ns["renpy"]
    class ATLTransform(r.display.transform.Transform):
        def execute(self, *args):
            pytest.fail("Caption inspection must not advance ATL")
    r.display.transform.ATLTransform = ATLTransform
    shown = ATLTransform(r.text.text.Text("Chapter"))
    shown.active = False
    shown.state = NS(alpha=1.0)
    r.game.context().scene_lists.get_displayable_by_tag = lambda *a: shown
    ns["_vnf_call_visual"]("show", lambda *a: None, ("chapter",), {})
    assert not texts()
    shown.active = True
    shown.state.alpha = 0.0
    ns["_vnf_observe_layer_text"]((), {}, "draw")
    assert not texts()
    shown.state.alpha = 1.0
    ns["_vnf_observe_layer_text"]((), {}, "draw")
    assert texts() == ["Chapter"]
