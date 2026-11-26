"""A menu that changes in place keeps numeric act for the rows its reply shows.

A screen button (here a class-ability toggle) re-renders the open menu with
different rows under the same request; the game publishes no new request.
The reply then rebuilds the menu from live screen rows. Its numbers must
either bind to the live request that published those rows, or the reply
must say that they need a fresh read and grant nothing.
"""
import threading
import time

import pytest

from credential_helpers import provision
from test_session_runtime import running_bridge  # noqa: F401
from vnflight import handlers

REQUEST = "menu-in-place"
CAPTION = "The spider skitters off and spits at you."
BEFORE = ["Clean my eyes.", "Swing my blade.", "Wait, then dash at it.", "Grab it barehanded."]
AFTER = BEFORE[:3]
HINT = "[knowledge] Do not touch the beast. (disabled)"
TOGGLE = "KNOWLEDGE\nYour education could be of use here."
TOGGLE_TARGET = "KNOWLEDGE Your education could be of use here."
NAV = dict(id="quick_menu:Map", source="button", type="nav", screen="quick_menu",
           display_label="Map", action_strs=["Show screen=map"])
GUIDANCE = handlers.UNBOUND_NUMBERS_GUIDANCE.split(".")[0]
NOT_GRANTED = {"numbered_surface_not_presented", "unread_story"}


def rows(labels, *, hint, toggle, nav=True):
    """Live interactions in the order the game reports them."""
    out = [dict(id=CAPTION, source="choice", type="choice", screen="", index=None,
                caption=True, disabled=True, display_label=CAPTION)]
    out += [dict(id=str(i), source="choice", type="choice", screen="", index=i,
                 choice_index=i, display_label=label) for i, label in enumerate(labels, 1)]
    if hint:
        out.append(dict(id=HINT, source="choice", type="choice", screen="", index=None,
                        disabled=True, display_label=HINT))
    if nav:
        out.append(dict(NAV, index=len(labels) + 1))
    if toggle:
        out.append(dict(id="nvl:" + TOGGLE, source="button", type="other", screen="nvl",
                        index=len(labels) + 2, display_label=TOGGLE,
                        action_strs=["SetField field=at value=knowledge"]))
    return out


class Game:
    def __init__(self, slot, source, nav):
        self.slot, self.source, self.sequence, self.nav = slot, source, 0, nav

    def row(self, kind, **fields):
        self.sequence += 1
        row = dict(type=kind, _source_id=self.source, _shim_instance=self.source,
                   _source_lane="story", _source_seq=self.sequence, timeline_serial=1)
        row.update(fields)
        return row

    def push(self, kind, **fields):
        self.slot.push_event(self.row(kind, **fields))

    def menu(self, request=REQUEST, labels=BEFORE):
        """The one request the game publishes for a menu."""
        self.slot.set_pending_request(self.row(
            "choice_request", id=request, choices=[dict(id=str(i), label=label)
                                                   for i, label in enumerate(labels, 1)],
            interactions=rows(labels, hint=True, toggle=False, nav=self.nav)))

    def frame(self, labels, *, hint, toggle, request=REQUEST, order=None):
        live = rows(labels, hint=hint, toggle=toggle, nav=self.nav)
        if order is not None:
            live = [live[0]] + [live[1:][i] for i in order] + live[1 + len(order):]
        buttons = ([dict(id=NAV["id"], label="Map", screen="quick_menu",
                         index=len(labels) + 1, category="navigation")] if self.nav else [])
        self.push("screen_content", choices=list(labels), interactions=live, texts=[],
                  screens=["quick_menu", "nvl"], buttons=buttons, choices_covered=False)
        promoted = ([dict(id="nvl:" + TOGGLE, label=TOGGLE, screen="nvl", index=len(labels) + 2,
                          action_strs=["SetField field=at value=knowledge"],
                          annotation="class ability toggle")] if toggle else [])
        self.push("game_state", choice_request_id=request, choices=list(labels),
                  interactions=live, screen_buttons=buttons, promoted_buttons=promoted,
                  choices_covered=False)


def deadlines(**arguments):
    now = time.monotonic()
    return dict(arguments, _transport_deadline=now + 60, _result_deadline=now + 60,
                _response_deadline=now + 65)


def play_toggle(running_bridge, name, monkeypatch, *, nav=True, fmt="text",
                state_reader=None, around_bind=None):
    client = provision(running_bridge, name)
    slot = running_bridge.slots.get(client.credential.binding.slot_id)
    game = Game(slot, client.fixture_shim_instance, nav)
    game.push("context", context="in_game")
    game.menu()
    game.frame(BEFORE, hint=False, toggle=True)
    stop, commands, errors = threading.Event(), [], []

    def engine():
        try:
            while not stop.wait(.01):
                command = slot.consume_command()
                if command is None:
                    continue
                commands.append(command)
                receipt = dict(command="act", nonce=command["nonce"], success=True)
                if len(commands) == 1:
                    game.push("command_result", execution_pending=True, resolved_as="button",
                              interaction_type="other", label=TOGGLE, **receipt)
                    game.push("command_result", execution_pending=False, **receipt)
                    # The same request, re-rendered with different rows.
                    game.frame(AFTER, hint=True, toggle=False)
                else:
                    game.push("command_result", execution_pending=False, resolved_as="choice",
                              interaction_type="choice", request_id=REQUEST, **receipt)
        except Exception as error:  # pragma: no cover - surfaced below
            errors.append(error)

    worker = threading.Thread(target=engine, daemon=True)
    worker.start()
    ctx = handlers.HandlerContext(client, output_format=fmt)
    try:
        handlers.handle_tool(ctx, "state", deadlines(brief=False, format=fmt))
        # A read that consumes the menu's request event: the toggle's own
        # read then sees only screen rows.
        handlers.handle_tool(ctx, "wait", deadlines(timeout=3, format=fmt))
        assert client.presented_decision["request_id"] == REQUEST
        if state_reader is not None:
            client.state = state_reader(client.state)
        if around_bind is not None:
            monkeypatch.setattr(handlers, "_bind_unnamed_rendered_menu",
                                around_bind(handlers._bind_unnamed_rendered_menu, game, ctx))
        toggled = handlers.handle_tool(ctx, "act", deadlines(target=TOGGLE_TARGET, format=fmt))
        text = handlers.render_tool_result_text(toggled)
        presented = client.presented_decision
        cache = (client.last_request_id, client.last_choices)
        chosen = handlers.handle_tool(ctx, "act", deadlines(target=3, wait=False, format=fmt))
        # wait=False returns on acceptance; let the game consume the command.
        until = time.monotonic() + 3
        while chosen.get("reason") is None and len(commands) < 2 and time.monotonic() < until:
            time.sleep(.02)
        assert not errors
        return dict(client=client, ctx=ctx, toggled=toggled, text=text, presented=presented, cache=cache,
                    chosen=chosen, commands=commands)
    finally:
        stop.set()
        worker.join(3)


def pending_labels(presented):
    return [row["label"] for row in (presented or {}).get("controls") or ()
            if row.get("section") == "pending"]


def assert_not_granted(run):
    assert run["presented"] is None, run["presented"]
    assert GUIDANCE in str(run["toggled"].get("binding_guidance")), run["toggled"]
    assert run["chosen"].get("reason") in NOT_GRANTED, run["chosen"]
    assert len(run["commands"]) == 1, run["commands"]


@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize("nav", [True, False])
def test_in_place_menu_change_keeps_numeric_act(running_bridge, monkeypatch, nav, fmt):
    run = play_toggle(running_bridge, "in-place-%s-%s" % (nav, fmt), monkeypatch, nav=nav, fmt=fmt)
    if fmt == "text":
        assert "3: " + AFTER[2] in run["text"] and "4: " not in run["text"], run["text"]
    assert not run["toggled"].get("binding_guidance"), run["toggled"]
    assert run["presented"]["request_id"] == REQUEST
    assert pending_labels(run["presented"]) == AFTER
    assert run["chosen"].get("reason") is None and run["chosen"].get("ok") is not False, run["chosen"]
    assert len(run["commands"]) == 2 and run["commands"][1]["args"].get("index") == 3


@pytest.mark.parametrize("change", ["label", "row_shift"])
@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize("nav", [True, False])
def test_live_rows_that_differ_grant_nothing(running_bridge, monkeypatch, nav, fmt, change):
    """The live read projects other rows: nothing binds, the old table is gone."""
    def differing(read):
        def state(*args, **kwargs):
            live = read(*args, **kwargs)
            game_state = (live or {}).get("game_state") or {}
            if game_state.get("choices") == AFTER:
                choices = [row for row in game_state.get("interactions") or ()
                           if row.get("source") == "choice" and row.get("index")]
                if change == "label":
                    choices[2] = dict(choices[2], display_label=AFTER[2] + " (changed)")
                else:
                    choices[1], choices[2] = choices[2], choices[1]
                others = [row for row in game_state.get("interactions") or ()
                          if not (row.get("source") == "choice" and row.get("index"))]
                game_state["interactions"] = others[:1] + choices + others[1:]
            return live
        return state

    run = play_toggle(running_bridge, "differs-%s-%s-%s" % (nav, fmt, change), monkeypatch,
                      nav=nav, fmt=fmt, state_reader=differing)
    if fmt == "text":
        assert "3: " + AFTER[2] in run["text"], run["text"]
        assert GUIDANCE in run["text"], run["text"]
    assert_not_granted(run)


def test_same_labels_under_a_newer_request_grant_nothing(running_bridge, monkeypatch):
    """Story and a same-label menu under a new request arrive during the binding read."""
    def around(real, game, ctx):
        def bind(context, result, params, **kwargs):
            game.push("narration", text="A different combat round starts.")
            game.menu(request="replacement-round", labels=AFTER)
            game.frame(AFTER, hint=True, toggle=False, request="replacement-round")
            return real(context, result, params, **kwargs)
        return bind

    run = play_toggle(running_bridge, "replacement-round", monkeypatch, around_bind=around)
    assert_not_granted(run)


def test_answered_request_is_not_bound_again(running_bridge, monkeypatch):
    def around(real, game, ctx):
        def bind(context, result, params, **kwargs):
            context.client._acted_request_id = REQUEST
            return real(context, result, params, **kwargs)
        return bind

    run = play_toggle(running_bridge, "answered-request", monkeypatch, around_bind=around)
    assert run["presented"] is None
    assert GUIDANCE in str(run["toggled"].get("binding_guidance"))
    assert len(run["commands"]) == 1


def test_takeover_during_the_binding_read_keeps_the_replacement(running_bridge, monkeypatch):
    def around(real, game, ctx):
        def bind(context, result, params, **kwargs):
            read = context.client.state

            def state(*args, **inner):
                live = read(*args, **inner)
                with context._presentation_owner_lock:
                    context._presentation_lane_epoch += 1
                context.client.last_request_id = "replacement-binding"
                context.client.last_choices = ["Replacement"]
                return live
            context.client.state = state
            try:
                return real(context, result, params, **kwargs)
            finally:
                context.client.state = read
        return bind

    run = play_toggle(running_bridge, "takeover-read", monkeypatch, around_bind=around)
    assert run["cache"] == ("replacement-binding", ["Replacement"])
    assert pending_labels(run["presented"]) != AFTER
