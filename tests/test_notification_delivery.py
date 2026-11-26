"""Rendered notifications survive their short screen lifetime and reach readers."""
from types import SimpleNamespace as NS

import pytest

from test_modal_reachability import engine
from test_own_modal_choice_publication import install_scraper
from test_visible_action_scrape import Text
from test_transport_recovery import shim_client
from vnflight.format import build_wait_data, format_wait_text, format_event
from vnflight.shim_schema import shim_payload_error


def notifications(e):
    return [event for event in e.p.events if event.get("type") == "notification"]


def show_notification(e, message):
    screen = e.add("notify")
    screen.children = [Text(message)]
    screen.child = screen.children[0]
    return screen


def test_rendered_notification_reaches_wait_and_transcript_without_changing_menu():
    e = engine()
    scrape = install_scraper(e)
    e.p.bridge.set_pending_request(dict(type="choice_request", id="held",
                                       choices=[dict(label="Wait", value=1)]))
    show_notification(e, "Obtained: Rusty Key")
    scrape()
    rows = notifications(e)
    assert len(rows) == 1 and rows[0]["text"] == "Obtained: Rusty Key"
    assert e.p.bridge.pending_request["id"] == "held"
    assert format_event(rows[0], colour=False, verbose=False) == "[Notification] Obtained: Rusty Key"
    rendered = format_wait_text(build_wait_data(e.p.bridge.get_state()["transcript"]))
    assert "[Notification] Obtained: Rusty Key" in rendered["text"]
    assert "Obtained: Rusty Key" in str(format_wait_text(build_wait_data(rows), fmt="json"))
    assert "notify" not in [row.get("screen") for row in
                           e.p.bridge.get_state()["game_state"]["interactions"]]


def test_refresh_is_not_replayed_but_a_new_identical_notification_is():
    e = engine()
    observe = e.ns["_vnf_observe_notification"]
    root = show_notification(e, "Saved")
    observe()
    observe()
    assert len(notifications(e)) == 1
    # A newly shown native screen is a new occurrence, even with identical text.
    e.layers["screens"].clear()
    show_notification(e, "Saved")
    observe()
    assert len(notifications(e)) == 2
    e.layers["screens"].clear()
    observe()
    e.layers["screens"].append(NS(tag="notify", displayable=root, zorder=0))
    observe()
    assert len(notifications(e)) == 3


def test_changed_rendered_message_is_published_and_hidden_showif_text_is_not():
    e = engine()
    root = show_notification(e, "2 coins")
    observe = e.ns["_vnf_observe_notification"]
    observe()
    root.child.text = ["3 coins"]
    observe()
    class ShowIf:
        condition = False
        child = root.child
    root.children, root.child = [ShowIf()], ShowIf()
    observe()
    assert [row["text"] for row in notifications(e)] == ["2 coins", "3 coins"]


def test_notification_is_observed_before_adaptive_scrape_backoff_but_after_render():
    e = engine()
    install_scraper(e)
    show_notification(e, "A short toast")
    e.ns["vnf_player"].adaptive_scrape = True
    e.ns["vnf_player"].scrape_screens_delay = 0.5
    e.ns["_vnf_mouse"] = NS(is_user_active=lambda: False)
    runtime = e.ns["_vnf_runtime"]
    runtime._vnf_last_scrape_time = e.p.env["now"]
    runtime._vnf_last_shim_action_time = 1
    runtime._vnf_consecutive_unchanged_scrapes = 100
    e.ns["_vnf_focus_snapshot_is_current"] = lambda: False
    e.ns["_vnf_scrape_visible_screens"]()
    assert not notifications(e)
    e.ns["_vnf_focus_snapshot_is_current"] = lambda: True
    captures = []
    e.ns["_vnf_get_showing_screens"] = lambda *args, **kwargs: captures.append(True) or []
    e.ns["_vnf_scrape_visible_screens"]()
    assert [row["text"] for row in notifications(e)] == ["A short toast"]
    assert not captures  # The adaptive heavy walk was skipped.


@pytest.mark.parametrize("text", [None, [], {}, 3])
def test_malformed_notification_cannot_enter_reader_state(text):
    assert shim_payload_error(dict(type="notification", text=text))


def test_notification_is_retained_through_lost_reply_and_observation_congestion(shim_client):
    import threading
    sent = []
    delivered = threading.Event()
    def post(path, data, timeout=2):
        if path == "/transport":
            return {"ok": True}
        sent.append(dict(data))
        if len(sent) == 1:
            return None
        delivered.set()
        return {"ok": True}
    shim_client._post = post
    shim_client._outbox_limit = 0
    shim_client.push_event(dict(type="notification", text="Saved"))
    assert delivered.wait(3), "A toast must survive a lost reply and observation congestion"
    assert len(sent) >= 2 and sent[0] == sent[1]
    assert all(row["type"] == "notification" and row["text"] == "Saved" for row in sent)


def test_a_repeated_notify_on_the_same_showing_is_reported_again():
    # On 8.5.2 the observer once saw the same notify displayable
    # after a second identical notify (three purchases, two notifications),
    # though the call itself re-shows the screen (a native probe: each
    # Notify leaves a new ScreenDisplayable). The fake models both: the call
    # draws a new showing, the observer later reads the old object again.
    from test_shim_static import exec_shim_nodes, shim_nodes
    e = engine()
    calls, first = [], []

    def notify(message):
        calls.append(message)
        e.layers["screens"].clear()
        show_notification(e, message)
        first[:] = first or list(e.layers["screens"])
    e.ns["renpy"].exports.notify = notify
    e.ns["_vnf_sys_mod"] = NS(_vnf_patch_originals={})
    exec_shim_nodes(shim_nodes("_vnf_install_notify_counter", "_vnf_save_original", "_vnf_guard_hook",
                               classes=("_VNFPublicCallable",)), e.ns)
    e.ns["_vnf_install_notify_counter"]()
    observe = e.ns["_vnf_observe_notification"]
    e.ns["renpy"].exports.notify("You bought bread")
    observe()
    observe()                                  # a redraw is not a new one
    e.ns["renpy"].exports.notify("You bought bread")
    e.layers["screens"][:] = first             # what the observer read on 8.5.2
    observe()
    assert calls == ["You bought bread"] * 2
    assert [row["text"] for row in notifications(e)] == ["You bought bread"] * 2


def test_a_suppressed_notify_does_not_republish_the_previous_toast():
    # A notifier that shows "First" and filters "Filtered" once produced ["First", "First"]; only a notify that shows counts.
    from test_shim_static import exec_shim_nodes, shim_nodes
    e = engine()

    def notify(message):
        if message == "First":
            e.layers["screens"].clear()
            show_notification(e, message)
    e.ns["renpy"].exports.notify = notify
    e.ns["_vnf_sys_mod"] = NS(_vnf_patch_originals={})
    exec_shim_nodes(shim_nodes("_vnf_install_notify_counter", "_vnf_save_original", "_vnf_guard_hook",
                               classes=("_VNFPublicCallable",)), e.ns)
    e.ns["_vnf_install_notify_counter"]()
    for message in ("First", "Filtered"):
        e.ns["renpy"].exports.notify(message)
        e.ns["_vnf_observe_notification"]()
    assert [row["text"] for row in notifications(e)] == ["First"]
