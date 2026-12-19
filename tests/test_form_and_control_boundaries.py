from types import SimpleNamespace as NS
import pytest
from sdk_action_bindings import install
from test_input_control_transforms import environment as input_ctrl_env
from test_input_discovery import Bar, publish as publish_input_controls
from test_layout_names import HBox, ImageButton, Text as LayoutText
from test_modal_reachability import engine as modal_engine
from test_native_input_contract import synthetic_privacy_model
from test_native_input_submission import scenario as input_scenario
from test_nvl_choice_scroll_ownership import pipeline as preresolve_pipeline
from test_session_runtime import running_bridge  # noqa: F401
from test_shim_static import exec_shim_nodes, load_shim_functions, shim_nodes
from test_visible_action_scrape import Button, Return, Text


def test_masked_button_locator_uses_the_public_label():
    e = modal_engine()
    sdk = install(e.ns, "8.5.2")
    e.ns["vnf_player"].infer_control_labels = True
    e.ns["renpy"].display.behavior.ImageButton = ImageButton
    root = e.add("pin_pad", label="unused")
    masked_display = Text("4829")
    masked_display.mask = "*"
    submit_btn = ImageButton(action=sdk.Return("4829"))
    submit_btn._idle_image = NS(filename="submit.png")
    e.ns["_vnf_button_idle_image"] = lambda d: getattr(d, "_idle_image", None)
    submit_btn.style = NS(child=None, alt=None, activate_sound=None)
    submit_btn.is_sensitive = lambda: True
    root.children = [masked_display, submit_btn]
    root.child = submit_btn
    data = dict(texts=[], choices=[], value_map={}, buttons=[])
    e.ns["_vnf_walk_screen"](root, data)
    assert data.get("_masked_form") is True
    published_label = data["buttons"][0]["label"]
    assert published_label in ("[unlabelled]", "[Image: submit.png]")
    locator = e.ns["_vnf_button_locator"](submit_btn, "pin_pad", root=root, path=(1,))
    assert "4829" not in repr(locator[4])
    assert e.ns["_vnf_live_button_action"](submit_btn.action, "pin_pad", locator=locator) is not None
    # Redaction must not make a changed action safe to execute.
    submit_btn.action = sdk.Return("48291")
    refusal = []
    live = e.ns["_vnf_live_button_action"](
        submit_btn.action, "pin_pad", locator=locator, refusal=refusal
    )
    assert live is None and refusal == ["binding_changed"], refusal


@pytest.mark.parametrize("infer", [False, True])
def test_masked_form_omits_nonvisual_descriptions(infer):
    from vnflight.format import build_state_data, format_state_text

    e = modal_engine()
    install(e.ns, "8.5.2")
    secret = "pin-9071"
    e.ns["renpy"].store.pin = secret
    e.ns["_vnf_substitute"] = lambda s: str(s).replace("[pin]", e.ns["renpy"].store.pin)
    e.ns["renpy"].substitutions = NS(
        substitute=lambda s, scope=None, **kw: (
            str(s)
            .replace("[pin]", e.ns["renpy"].store.pin)
            .replace("[text]", (scope or {}).get("text", "")),
            False,
        )
    )
    root = e.add("pin_pad", label="Submit")
    masked_display = Text(secret)
    masked_display.mask = "*"
    btn = Button("", action=Return("ok"))
    btn.style = NS(child=None, alt="Entered PIN: [pin]", activate_sound=None)
    btn._tooltip = f"Current secret: {secret}"
    root.children = [btn, Button("Visible caption", action=Return("back")), masked_display]
    root.child = masked_display
    data = dict(texts=[], choices=[], value_map={}, buttons=[])
    e.ns["_vnf_walk_screen"](root, data)
    assert data.get("_masked_form") is True
    scraped_buttons = data["buttons"]
    assert secret not in repr(scraped_buttons)
    assert any(b["label"] == "Visible caption" for b in scraped_buttons)


    e.ns["vnf_player"].infer_control_labels = infer
    screens, complete = e.ns["_vnf_walk_action_screens"](
        [("pin_pad", root)], locate=True, discover_inputs=True)
    assert complete and screens[0]["_masked_form"]
    aggregate = dict(texts=[], choices=[], value_map={}, buttons=screens[0]["buttons"])
    e.ns["_vnf_push_game_state"](aggregate, screens, [], inventory_stats=([], {}, e.p.env["now"]))
    rendered = format_state_text(build_state_data(e.p.bridge.get_state()), fmt="json")
    assert secret not in repr(rendered["controls"])


@pytest.mark.parametrize("registered", [False, True])
def test_public_field_on_a_masked_form_hides_callback_errors(registered):
    secret = "pw-hunter2-secret"

    def prepare(p):
        root = p.current.scene_lists.screens["screens", "custom_input"]
        pw_widget = p.Input(
            dict(
                default=secret,
                editable=True,
                allow=None,
                exclude="{}",
                length=None,
                pixel_width=None,
                mask="*",
                multiline=False,
            )
        )
        root.child.children.append(pw_widget)
        if registered:
            root.widgets["password"] = pw_widget
        user_widget = p.widgets["owned"]
        user_widget.mask = None

        class SubmitLogin:
            def __call__(self):
                p.deliveries[-1]["external_urls"].append("https://example.invalid/" + secret)
                raise ValueError(f"Auth rejected for password={secret}")

        user_widget.action = SubmitLogin()

    def exercise(p):
        with pytest.raises(ValueError):
            p.ns["_vnf_execute_observation"]()
        return "error"

    p = input_scenario("8.5.2", kind="value", prepare=prepare, exercise=exercise)
    p.run()
    resolved = [e for e in p.client.events if e.get("type") == "input_resolved"]
    assert resolved and resolved[-1]["urls"] == ["[masked]"]
    assert secret not in repr(resolved)


def test_unproven_rebuild_retires_each_masked_request_privately(running_bridge):
    m = synthetic_privacy_model("8.5.2", running_bridge, "*")

    class OpaqueRebuiltValue:
        pass

    owner = m.p.current.scene_lists.screens["screens", "form"]

    def make_rebuilt_pair():
        w1 = m.p.Input(
            dict(
                default="",
                editable=True,
                allow=None,
                exclude="{}",
                length=None,
                pixel_width=None,
                mask="*",
                multiline=False,
            )
        )
        w2 = m.p.Input(
            dict(
                default="",
                editable=True,
                allow=None,
                exclude="{}",
                length=None,
                pixel_width=None,
                mask="*",
                multiline=False,
            )
        )
        for w in (w1, w2):
            w._location = ("owned-form.rpy", 10)
            w.value = OpaqueRebuiltValue()
            w.changed = lambda text: None
        owner.child.children = [LayoutText("Repeated masked fields"), w1, w2]
        return [((1,), w1), ((2,), w2)]

    for _ in range(4):
        widgets = make_rebuilt_pair()
        m.ns["_vnf_refresh_screen_inputs"](
            [
                dict(
                    _tag="form",
                    _layer="screens",
                    modal=False,
                    texts=["Repeated masked fields"],
                    _input_widgets=widgets,
                )
            ]
        )
    requests = [r for r in m.p.client.requests if r.get("type") == "input_request"]
    resolutions = [e for e in m.p.client.events if e.get("type") == "input_resolved"]
    assert len(resolutions) >= 1
    # No proof of ownership across redraws. A fresh request must not
    # inherit an answer or drop the previous field's privacy.
    assert len(requests) == len(resolutions) + 1
    assert len({r["id"] for r in requests}) == len(requests)
    assert all(e.get("masked") is True for e in resolutions)


def test_completed_setup_survives_a_later_choice_failure():
    p = preresolve_pipeline("8.5.2")
    ns = p.ns
    published = []
    exec_shim_nodes(shim_nodes("_vnf_report_pending_choice", "_vnf_receipt", "_vnf_refusal"), ns)
    ns["_vnf_publish_command_result"] = lambda nonce, event, *a: published.append(event)
    ns["_vnf_client"] = NS(push_event=published.append)
    ns["_vnf_preresolve"] = ns["_VNFPreResolveState"]()
    ns["_vnf_preresolve"].steps = []
    ns["_vnf_request"].action_nonce = "act-after-setup"
    ns["_vnf_request"].choice_attempt = {"setup_applied": True}
    ns["_vnf_fail_pre_resolve"](
        "Target choice became covered by a modal overlay.", reason="custom_modal", refused=True
    )
    assert len(published) == 1
    receipt = published[0]
    assert (
        receipt.get("execution_applied") is True
        and receipt.get("outcome_unconfirmed") is True
        and (receipt.get("mutation_may_have_applied") is True)
        and (receipt.get("retry_safe") is False)
    )


def test_excluded_navigation_is_not_republished_from_focus(monkeypatch):
    import test_untagged_focus_merge as ufm

    nav_btn = ufm.Button(ufm.Text("Suppressed Nav Chrome"), ufm.Show("save"))
    nav_screen = ufm.ScreenDisplayable("navigation", "screens", ufm.Fixed(nav_btn))
    layers = {
        "master": [],
        "transient": [],
        "screens": [ufm.Entry("navigation", nav_screen)],
        "overlay": [],
    }
    monkeypatch.setattr(
        ufm.renpy, "exports", NS(scene_lists=lambda: NS(layers=layers), get_screen=lambda n: None), raising=False
    )
    monkeypatch.setattr(ufm.renpy.display.focus, "focus_list", [NS(widget=nav_btn, screen=nav_screen)], raising=False)
    monkeypatch.setattr(ufm, "captured", {})
    try:
        ufm.ns["_vnf_scrape_visible_screens"](force=True)
    except ufm.Stop:
        pass
    buttons = ufm.captured["buttons"]
    assert ("Suppressed Nav Chrome", "_focus_list") not in buttons


def test_draw_screen_survives_store_clear():
    ns = load_shim_functions("_vnf_wrap_screenshot_draw")
    wrapped = ns["_vnf_wrap_screenshot_draw"](lambda interface, *a, **kw: "drawn")
    ns.pop("vnf_player", None)
    ns.pop("_vnf_drag_after_draw", None)
    result = wrapped(object(), object(), False, True)
    assert result == "drawn"


def test_volume_bar_explains_why_it_is_read_only():

    class MixerValue:
        def __init__(self):
            self.mixer = "music"

    ns, _ = input_ctrl_env()
    exec_shim_nodes(shim_nodes("_vnf_slider_facts"), ns)
    ns["_vnf_slider_methods_native"] = lambda obj: True
    ns["_vnf_runtime"].input_discovery_types[id(MixerValue)] = (MixerValue, "MixerValue")
    _, rows = publish_input_controls(ns, HBox(LayoutText("Music Volume"), Bar(MixerValue())))
    assert len(rows) == 1
    row = rows[0]
    assert row["destination"] == "volume" and row["availability"] == "discovery_only"
    assert row.get("read_only_reason") == "protected_destination"
