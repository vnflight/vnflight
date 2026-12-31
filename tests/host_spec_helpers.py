"""Shared zero-socket host fixture builders for canonical specification suites.

Isolates canonical host specifications from active or development-only
``test_*.py`` modules so retiring older test files never breaks ``git archive``
exports or pulls heavy end-to-end suites at import time.
"""
from __future__ import annotations
from vnflight import navigation_handlers

from argparse import Namespace
import asyncio
import copy
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace as NS
import types
from typing import Any
from unittest.mock import patch

from credential_helpers import bound_act_command, scripted_credential
from vnflight import cli, handlers
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.credentials import Credential, CredentialBinding, CredentialRole
from vnflight.decision import decision_interactions, decision_target_key
from vnflight.delivery_ownership import ActionDeliveryOwnership
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.presentation_lane import run_public_tool
from vnflight.shim_schema import INPUT_OPERATION_FIELDS, shim_payload_error
from vnflight.visual_history import VisualDelivery


def _state_with_decision(raw):
    """Script the current bridge wire contract, including its authority."""
    if not raw:
        return {}
    import hashlib
    from vnflight.bridge import GameState
    from vnflight.action_surface import request_decision_id
    from vnflight.decision import decision_interactions, decision_target_key
    raw = dict(raw)
    signature = "{}\x1f{}".format(
        GameState._actionable_screen_signature(raw.get("game_state")),
        GameState._actionable_request_signature(raw.get("pending_request")))
    raw.setdefault("decision", dict(instance_id=raw.get("instance_id", "scripted-bridge"),
        reset_generation=raw.get("reset_generation", 0), epoch=0, timeline_serial=1,
        request_id=request_decision_id(raw.get("pending_request")),
        target_occurrences={decision_target_key(row): 1 for row in decision_interactions(raw)},
        surface=hashlib.sha256(signature.encode()).hexdigest()))
    return raw


def _scraped_button_state(raw):
    """Declare that these fixture buttons passed the shim's native scrape.

    Raw diagnostic buttons alone intentionally cannot authorize an act. These
    older settle fixtures describe a completed scrape, so give them its control
    identities explicitly; tests of missing/covered controls do not use this.
    """
    raw = dict(raw)
    game = dict(raw.get('game_state') or {})
    buttons = game.get('screen_buttons') or (raw.get('screen') or {}).get('buttons') or []
    if buttons and 'interactions' not in game:
        pending = raw.get('pending_request') or {}
        labels = pending.get('choices') or []
        covered = (raw.get('screen') or {}).get('overlay_active')
        choices = [] if covered else [dict(
            id='fixture-choice:' + str(number), display_label=label,
            source='choice', type='choice', index=number)
            for number, label in enumerate(labels, 1)]
        game['interactions'] = choices + [dict(
            row, id=row.get('id', row['label']), display_label=row['label'],
            source='button', type=row.get('type', 'button'),
            index=row.get('index', number), action_names=row.get('actions', []))
            for number, row in enumerate(buttons, len(choices) + 1)
            if not (row['label'] in labels and 'ChoiceReturn' in row.get('actions', []))]
        raw['game_state'] = game
    return _state_with_decision(raw)


def _script_button_states(client, before, *after):
    """Advance the fixture only after submission, never on a preflight read."""
    client._state = _scraped_button_state(before)
    states = list(after) or [before]

    def state():
        client.calls.append(('state', {}))
        if not any(name in ('act', 'act_transaction') for name, _ in client.calls):
            return client._state
        return _scraped_button_state(states.pop(0) if len(states) > 1 else states[0])

    client.state = state


@dataclass
class MockWaitResult:
    events: list = field(default_factory=list)
    pending: dict | None = None
    stream_closed: bool = False
    screen: dict | None = None
    transaction: dict | None = None
    foreign_action_boundary: bool = False


class MockClient(ActionDeliveryOwnership):
    """Minimal mock satisfying the GameClient protocol."""

    def __init__(self):
        self.slot_prefix = "/test"
        self.bridge_url = "http://127.0.0.1:18385"
        self.last_request_id = None
        self.last_choices = None
        self.last_actionable_snapshot = None
        self.observed_actionable_snapshot = None
        self.cursor = 0

        # Configurable responses.
        self._wait_result = MockWaitResult()
        self._pending = None
        self._screenshot = None
        self._screen = None
        self._screen_provider = None
        self._state = {}
        self._game_state = None
        self._transcript = []
        self._command_results = {}
        self._act_result = {"ok": True}
        self._input_result = {"ok": True, "success": True, "confirmed": True}
        self._prefetched_events = []
        self._delivered_action_events = set()
        # Transactional act support.  Mirrors BridgeClient.act_transaction:
        # a successful submission returns an ACCEPTED acknowledgment (no
        # resolved_as yet), and the settled record — carrying the shim's
        # resolution — is served by a scoped wait(action_nonce=...).
        self._act_transaction_result: dict | None = None
        self._act_transactions: dict[str, dict] = {}
        self._active_action_nonces: list[str] = []
        self._last_command_nonce: str | None = None
        self._next_mock_action_id = 1

        # Call tracking.
        self.calls: list[tuple[str, Any]] = []

    @property
    def presented_decision(self):
        # This fixture models a caller already shown its configured starting
        # scene. Real BridgeClient tests exercise missing/stale presentations.
        # Once any public response publishes a decision, preserve that exact
        # record across later internal reads.
        if not hasattr(self, "_fixture_presented"):
            from vnflight.format import build_state_data, format_state_text, presented_controls
            raw = dict(self._state)
            raw.setdefault("pending_request", self._pending)
            raw.setdefault("screen", self._screen)
            if self._game_state:
                raw.setdefault("game_state", self._game_state)
            raw = _state_with_decision(raw)
            data = build_state_data(raw)
            rendered = format_state_text(data, verbose=True)
            pending = data.get("_pending_raw") or {}
            self._fixture_presented = dict(
                request_id=self.last_request_id or pending.get("id"),
                choices=self.last_choices or (pending.get("choices") if not self.last_request_id or self.last_request_id == pending.get("id") else None),
                snapshot=self.last_actionable_snapshot,
                decision=raw["decision"],
                controls=presented_controls(data, rendered))
        return self._fixture_presented

    @presented_decision.setter
    def presented_decision(self, value):
        self._fixture_presented = value

    def reset_action_event_delivery(self):
        self._delivered_action_events.clear()

    def retire_auto_action_nonces(
        self, reason, *, preserve_nonce=None, preserve_nonces=None,
    ):
        preserved = set(preserve_nonces or ())
        if preserve_nonce is not None:
            preserved.add(preserve_nonce)
        self._active_action_nonces = [
            nonce for nonce in self._active_action_nonces
            if nonce in preserved
        ]

    def claim_undelivered_action_events(
        self, events, *, reset_generation=None,
    ):
        claimed = []
        for event in events:
            key = (event.get("action_id", 0), event.get("_seq", 0))
            if key[0] > 0 and key[1] > 0:
                if key in self._delivered_action_events:
                    continue
                self._delivered_action_events.add(key)
            claimed.append(event)
        return claimed

    def _record_delivered_action_events(self, keys, reset_generation=None):
        self._delivered_action_events.update(keys)

    def claim_prefetched_visible_prefix(
        self, before_seq, *, ordinary_action_id=None, action_scoped=False,
    ):
        from vnflight.client import BridgeClient
        return BridgeClient.claim_prefetched_visible_prefix(
            self,
            before_seq,
            ordinary_action_id=ordinary_action_id,
            action_scoped=action_scoped,
        )

    @property
    def action_calls(self) -> list[tuple[str, Any]]:
        """User-facing action calls only (excludes side-effect HTTP probes)."""
        return [
            c for c in self.calls
            if c[0] not in (
                "_get", "_send_command", "act_transaction",
                "action_transaction",
            )
        ]

    def wait(self, timeout=60, **kw):
        self.calls.append(("wait", {"timeout": timeout, **kw}))
        result = self._wait_result
        nonce = kw.get("action_nonce")
        if nonce and getattr(result, "transaction", None) is None:
            record = self._act_transactions.get(nonce)
            if record is not None:
                result = replace(result, transaction=dict(record))
        return result

    def pending(self, *, timeout=3.0):
        self.calls.append(("pending", {"timeout": timeout}))
        return self._pending

    def act(self, target, _nonce=None):
        self.calls.append(("act", target))
        return self._act_result

    def act_transaction(
        self, target, *, action_nonce=None, accept_timeout=15.0,
        deadline=None, invocation=None, expected_snapshot=None, expected_interaction=None, expected_decision=None, expected_epoch=None,
    ):
        """Accept an act and return the durable acknowledgment.

        Submission is delegated to ``self.act`` so a test that stubs the
        submission (transport timeouts, resync retries) exercises the
        transactional path with its stub intact; ``act`` records the
        ``("act", target)`` call as before.
        """
        call = {
            "target": target, "action_nonce": action_nonce,
            "accept_timeout": accept_timeout,
        }
        if invocation is not None:
            call["invocation"] = invocation
        self.calls.append(("act_transaction", call))
        if self._act_transaction_result is not None:
            return dict(self._act_transaction_result)
        base = dict(self.act(target) or {})
        if not base.get("success", base.get("ok")):
            # A rejected submission never becomes a transaction — the real
            # client returns the bridge's 400/409 body unchanged.
            return base
        nonce = action_nonce or f"mock-nonce-{self._next_mock_action_id}"
        action_id = self._next_mock_action_id
        self._next_mock_action_id += 1
        self._last_command_nonce = nonce
        if nonce not in self._active_action_nonces:
            self._active_action_nonces.append(nonce)
        settled = {
            "action_nonce": nonce,
            "action_id": action_id,
            "transaction_state": "settled",
            "pending": False,
            "ok": True,
            "success": True,
            "submitted_target": target,
            "resolved_as": base.get("resolved_as", "choice"),
        }
        # The applied/settled record carries the shim's full resolution
        # payload, matching what the bridge copies off the act command_result.
        for key, value in base.items():
            if key in {"ok", "success", "error"}:
                continue
            settled.setdefault(key, value)
        self._act_transactions[nonce] = settled
        ack = {
            "action_nonce": nonce,
            "action_id": action_id,
            "transaction_state": "accepted",
            "pending": True,
            "ok": True,
            "success": True,
            "submitted_target": target,
            "reset_generation": 0,
        }
        return ack

    def action_transaction(self, action_nonce, *, timeout=3.0):
        """Peek at a transaction (never drains, never acknowledges)."""
        self.calls.append(("action_transaction", action_nonce))
        record = self._act_transactions.get(action_nonce)
        return dict(record) if record is not None else None

    def discard_rendered_action_transaction(
        self, action_nonce, *, action_id=None, timeout=1.5, live_screens=None,
    ):
        self.calls.append(("discard_rendered_action_transaction", {
            "action_nonce": action_nonce,
            "action_id": action_id,
            "timeout": timeout,
        }))
        if action_nonce in self._active_action_nonces:
            self._active_action_nonces.remove(action_nonce)
        record = self._act_transactions.get(action_nonce)
        return MockWaitResult(
            transaction=dict(record) if record is not None else None,
        )

    def _retire_auto_action_nonce(self, action_nonce, reason):
        self.calls.append(("_retire_auto_action_nonce", {
            "action_nonce": action_nonce,
            "reason": reason,
        }))
        if action_nonce in self._active_action_nonces:
            self._active_action_nonces.remove(action_nonce)

    def input_text(self, text, *, deadline=None, request_id=None):
        self.calls.append(("input_text", text))
        if deadline is not None or request_id is not None:
            self.calls.append(("input_text_options", {
                "deadline": deadline,
                "request_id": request_id,
            }))
        return self._input_result

    def poll(self, timeout=0, include_prefetched=True):
        self.calls.append(("poll", {"timeout": timeout, "include_prefetched": include_prefetched}))
        return []

    def screenshot(self):
        self.calls.append(("screenshot", {}))
        return self._screenshot

    def state(self, *, timeout=3.0):
        self.calls.append(("state", {"timeout": timeout}))
        from vnflight.client import actionable_state_snapshot
        from vnflight.presentation import presentation_from_state
        raw = dict(self._state)
        if not raw and self._pending is not None:
            raw["pending_request"] = self._pending
        if self._game_state:
            raw.setdefault("game_state", self._game_state)
        raw = _state_with_decision(raw)
        # A read fills the read caches; only a published reply binds.
        self.observed_actionable_snapshot = actionable_state_snapshot(raw)
        self.last_presentation = presentation_from_state(raw)
        return raw

    def game_state(self, *, timeout=2.0):
        self.calls.append(("game_state", {"timeout": timeout}))
        return self._game_state

    def transcript(self, last=20):
        self.calls.append(("transcript", last))
        return self._transcript[:last]

    def command(self, cmd_name, **args):
        self.calls.append(("command", (cmd_name, args)))
        return self._command_results.get(cmd_name, {"ok": True})

    def _wait_command_result(self, cmd_name, timeout=3.0, after_seq=None, match=None):
        self.calls.append(("_wait_command_result", {
            "command": cmd_name,
            "timeout": timeout,
            "after_seq": after_seq,
            "match": match is not None,
        }))
        result = self._command_results.get(cmd_name)
        if result is not None and match is not None and not match(result):
            return None
        return result

    def set_auto_advance(self, enabled, delay=None, *, deadline=None):
        payload = {"enabled": enabled, "delay": delay}
        if deadline is not None:
            payload["deadline"] = deadline
        self.calls.append(("set_auto_advance", payload))
        return {"ok": True}

    def _get(self, path, timeout=5.0):
        self.calls.append(("_get", path))
        if path == "/state":
            return (200, _state_with_decision(self._state))
        if path == "/screen":
            screen = (
                self._screen_provider()
                if callable(self._screen_provider) else self._screen
            )
            return (200, {"screen": screen})
        return (404, None)

    def _send_command(self, name, args=None, nonce=None, *, timeout=15.0):
        self.calls.append(("_send_command", (name, args)))
        return (True, f"Command '{name}' sent.")


def ScriptedBridgeClient(
    url: str = "http://127.0.0.1:18385",
    *,
    slot_prefix: str = "/1",
    transcript: list[dict] | None = None,
    screen: dict | None = None,
    state: dict | None = None,
):
    """Build a real ``BridgeClient`` wired to a scripted HTTP transport.

    Opt-in fidelity helper for SEQUENCE tests.  ``MockClient.poll()`` returns
    ``[]`` and the class carries no ``_state_poll_serial``, so it models none
    of the poll contract; fence tests built on it can only hand-set
    ``cursor``, ``_state_poll_serial`` and ``_prefetched_events``, which makes
    them predicate tables rather than sequences.

    This helper overrides nothing but the transport.  ``poll()``, ``wait()``,
    ``state()``, ``screen()`` and the cross-lane delivery ledger are the
    production implementations, so a test moves the cursor, the prefetch
    stash, the ``ordinary_action_id`` fence + retention, ledger recording
    (``_delivered_action_events``), ``_state_poll_serial`` and
    ``_last_poll_foreign_action_boundary`` exactly the way a live bridge
    moves them.

    The scripted bridge keeps ONE durable transcript and answers ``/state``
    with the rows after ``since`` — the contract the real bridge offers — so a
    cursor that has passed a row cannot see it again, and an exhausted
    transcript yields the empty-but-successful 200 that advances
    ``_state_poll_serial`` without advancing the cursor.

    Usage::

        client = ScriptedBridgeClient()
        client.push_events({"type": "narration", "text": "x", "_seq": 120})
        client.poll(timeout=0)          # -> [row]; cursor 120, serial 1
        client.poll(timeout=0)          # -> [];    cursor 120, serial 2

    The class is built lazily so this module keeps its import-inside-the-test
    convention (the package/single-file ``vnflight`` shadowing dance in
    conftest happens before any test body runs).
    """
    from vnflight.client import BridgeClient

    class _ScriptedBridgeClient(BridgeClient):

        def __init__(self):
            super().__init__(url, slot_prefix=slot_prefix, credential=scripted_credential(url, slot_prefix))
            self.script_transcript: list[dict] = [
                dict(event) for event in (transcript or [])
            ]
            self.script_screen: dict | None = screen
            # Non-transcript /state fields (status, pending_request,
            # game_state, reset_generation, ...) merged into every response.
            self.script_state: dict = dict(state or {})
            # Per-nonce receipts, for a sequence that has more than one act
            # in the registry at once.  Falls back to script_state's single
            # "transaction" so existing single-act tests are unaffected.
            self.script_transactions: dict[str, dict] = {}
            # Optional ``(path, payload) -> (code, body) | None`` hook, so a
            # sequence can script POST /command answers (an acceptance, a 409)
            # instead of the blanket 200.
            self.post_handler = None
            self.script_status_code = 200
            self.http_calls: list[tuple[str, dict]] = []
            self.http_posts: list[tuple[str, dict]] = []

        # -- scripting ---------------------------------------------------

        def push_events(self, *events: dict) -> None:
            """Append durable rows a later ``/state`` read will observe."""
            self.script_transcript.extend(dict(event) for event in events)

        def set_screen(self, new_screen: dict | None) -> None:
            self.script_screen = new_screen

        def set_transaction(
            self, transaction: dict | None, *, nonce: str | None = None,
        ) -> None:
            """Script the scoped receipt ``GET /transaction`` answers with.

            Lets a sequence test drive the act settle policy's E1 (the
            bridge's own structural settle) through the production scoped
            drain instead of hand-building a WaitResult.  With *nonce*, the
            receipt answers only that nonce; without it, it is the fallback
            for every nonce.
            """
            if nonce is None:
                self.script_state["transaction"] = transaction
            elif transaction is None:
                self.script_transactions.pop(nonce, None)
            else:
                self.script_transactions[nonce] = transaction

        def state_reads(self) -> int:
            return sum(1 for path, _ in self.http_calls if path == "/state")

        # -- transport ---------------------------------------------------

        def _state_payload(self, params: dict | None) -> dict:
            try:
                since = int((params or {}).get("since") or 0)
            except (TypeError, ValueError):
                since = 0
            seqs = [
                int(event.get("_seq", 0) or 0)
                for event in self.script_transcript
            ]
            payload = dict(self.script_state)
            payload.setdefault("status", "playing")
            payload["transcript"] = [
                dict(event)
                for event, seq in zip(self.script_transcript, seqs)
                if seq > since
            ]
            payload["event_counter"] = max(seqs) if seqs else 0
            payload.setdefault("screen", self.script_screen)
            return _state_with_decision(payload)

        def _get(self, path, params=None, timeout=5.0):
            self.http_calls.append((path, dict(params or {})))
            if self.script_status_code != 200:
                return self.script_status_code, None
            if path == "/state":
                return 200, self._state_payload(params)
            if path == "/screen":
                return 200, {"screen": self.script_screen}
            if path == "/pending":
                return 200, {
                    "pending": self.script_state.get("pending_request"),
                }
            if path == "/transaction":
                requested = str((params or {}).get("action_nonce") or "")
                transaction = self.script_transactions.get(
                    requested, self.script_state.get("transaction"))
                if transaction is None:
                    return 404, None
                return 200, {"transaction": dict(transaction)}
            if path == "/game_state":
                return 200, self._state_payload(None)
            if path == "/transcript":
                return 200, {
                    "transcript": [
                        dict(event) for event in self.script_transcript
                    ],
                }
            return 404, None

        def _post(self, path, data, timeout=5.0):
            self.http_posts.append((path, dict(data or {})))
            if self.post_handler is not None:
                answered = self.post_handler(path, dict(data or {}))
                if answered is not None:
                    return answered
            return 200, {"ok": True}

    return _ScriptedBridgeClient()


def _menu_state(*labels, request_id="menu-1"):
    """Minimal rendered-menu state: numeric acts are a reply to a rendered
    numbered list, so tests that act by number need one on screen."""
    return {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": request_id,
            "choices": list(labels),
        },
        "game_state": {
            "interactions": [
                {"source": "choice", "type": "choice", "index": i,
                 "display_label": label, "disabled": False}
                for i, label in enumerate(labels, 1)
            ],
        },
    }


_CHOICE_HANDOFF_PRE_ACT_MENU = {
    "pending": (
        "--- CHOICE REQUIRED ---\n"
        "  1: “You’re right. We file the report.”\n"
        "  2: “Not yet. Give me 48 hours.”"
    ),
    "_pending_raw": {
        "id": "menu-1",
        "choices": [
            "“You’re right. We file the report.”",
            "“Not yet. Give me 48 hours.”",
        ],
    },
}


def _choice_handoff_act_params(issued_at, timeout=60.0):
    return {
        "timeout": timeout,
        "action_nonce": "n1",
        "_result_deadline": issued_at + timeout,
        "_act_issued_at": issued_at,
    }


def _choice_handoff_settle(ctx, result, params):
    from vnflight import handlers

    handlers._settle_wait_after_action(
        ctx,
        result,
        params,
        button_context=False,
        pre_state_sig=None,
        pre_rendered=_CHOICE_HANDOFF_PRE_ACT_MENU,
        pre_visible_sig=handlers._visible_output_signature(_CHOICE_HANDOFF_PRE_ACT_MENU),
        pre_pending_id="menu-1",
        pre_was_button_only=False,
        acted_request_id="menu-1",
    )


def _kit_surface_state(request_id="signal-choice"):
    """A reconstructed recorded surface: a plain 3-option story choice
    (choice 1 mentions "toolkit") with a KIT button also on screen."""
    return {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": request_id,
            "choices": [
                "The signal analysis toolkit — pull the waveform apart "
                "layer by layer.",
                "The spacetime equations — if this is temporal, there "
                "must be a mechanism.",
                "ARIA's source logs — whatever this is, it came through "
                "our hardware.",
            ],
        },
        "game_state": {
            "interactions": [
                {"source": "choice", "type": "choice", "index": 1,
                 "display_label": (
                     "The signal analysis toolkit — pull the waveform "
                     "apart layer by layer."),
                 "disabled": False},
                {"source": "choice", "type": "choice", "index": 2,
                 "display_label": (
                     "The spacetime equations — if this is temporal, "
                     "there must be a mechanism."),
                 "disabled": False},
                {"source": "choice", "type": "choice", "index": 3,
                 "display_label": "ARIA's source logs — whatever this "
                                   "is, it came through our hardware.",
                 "disabled": False},
                {"id": "hud:KIT", "source": "button", "type": "other",
                 "index": 4, "display_label": "KIT", "disabled": False,
                 "screen": "hud"},
            ],
            "screen_buttons": [
                {"label": "KIT", "screen": "hud", "index": 4},
            ],
        },
        "screen": {
            "type": "screen_content",
            "screens": ["hud"],
            "buttons": [{"label": "KIT", "screen": "hud"}],
        },
    }


def surface_menu_state(request_id: str, labels: list[str]) -> dict[str, Any]:
    from vnflight.action_surface import (
        actionable_request_surface,
        decision_surface_rows,
        project_presented_actionable_items,
    )

    raw = _state_with_decision(
        {"pending_request": {"type": "choice_request", "id": request_id, "choices": labels}}
    )
    raw["decision"]["surface_rows"] = decision_surface_rows(
        {}, actionable_request_surface(raw["pending_request"]), project_presented_actionable_items
    )
    return raw


def adjust_slider() -> dict[str, Any]:
    return {
        "id": "bar:power",
        "display_label": "Power",
        "source": "button",
        "screen": "panel",
        "type": "bar",
        "category": "adjustments",
        "operations": ["adjust"],
        "control_id": "input:power",
        "units": "adjustment_position",
        "value": 10,
        "range": 100,
        "step": 5,
        "integer_range": True,
        "annotation": "position 10 / 100; step 5",
    }


def adjust_discovery() -> dict[str, Any]:
    row = adjust_slider()
    return {
        "id": row["control_id"],
        "label": "Power",
        "screen": "panel",
        "layer": "screens",
        "kind": "bar",
        "availability": "operable",
        "screen_sensitive": True,
        **{key: row[key] for key in INPUT_OPERATION_FIELDS if key != "control_id"},
    }


def adjust_snapshot() -> dict[str, Any]:
    rows = [
        adjust_slider(),
        {"id": "key:i", "display_label": "Key i", "screen": "panel", "source": "button", "type": "key", "category": "keys"},
        {"id": "continue", "display_label": "Continue", "screen": "panel", "source": "button", "type": "other", "category": "other"},
    ]
    buttons = [dict(row, label=row["display_label"], _category=row["category"]) for row in rows]
    return {"status": "running", "game_state": {"interactions": rows, "screen_buttons": buttons, "input_controls": [adjust_discovery()]}}


def client_wire(monkeypatch: Any, failure: bool = False):
    client = BridgeClient()
    state = _state_with_decision(dict(adjust_snapshot(), instance_id="game", reset_generation=1))
    client._observe_instance(state)
    posts: list[dict[str, Any]] = []
    monkeypatch.setattr(client, "_get", lambda *a, **k: (200, copy.deepcopy(state)))

    def post(path, body, **_kwargs):
        assert path == "/command"
        posts.append(copy.deepcopy(body))
        if failure:
            return 0, None
        return 200, {"ok": True, "action_nonce": body["nonce"], "action_id": 1, "transaction_state": "accepted"}

    monkeypatch.setattr(client, "_post", post)
    return client, state, posts


def run_sequence(results, params=None, client=None):
    client = client or MockClient()
    queue = list(results)
    calls = []

    def command(name, **args):
        calls.append((name, args))
        assert queue, "back_all submitted past its stopping result"
        return queue.pop(0)

    client.command = command
    with patch.object(navigation_handlers, "_BACK_ALL_SETTLE_S", 0):
        result = handlers.handle_tool(
            handlers.HandlerContext(client, output_format="json"), "back_all", params or {}
        )
    return result, calls


def back_ready_dispatch(state: GameState, nonce: str = "back") -> dict[str, Any]:
    assert state.submit_command({"name": "back", "nonce": nonce})[0]
    command = state.consume_command()
    return {
        "type": "command_result",
        "command": "back",
        "nonce": nonce,
        "instance_id": command["instance_id"],
        "reset_generation": command["reset_generation"],
        "success": True,
        "presentation_ready": True,
        "context": {"context": "in_game"},
        "screen_content": {"screens": ["choice"], "texts": ["Returned"], "buttons": []},
        "game_state": {"stats": {"evidence": 2}, "inventory": ["note"], "interactions": []},
        "pending_request": {"type": "choice_request", "id": "story", "choices": ["Next"]},
    }


def apply_act_transaction(gs: GameState, nonce: str, index: int = 1) -> dict[str, Any]:
    command = {
        "name": "act",
        "args": {"index": index, "decision": gs.get_state()["decision"]},
        "nonce": nonce,
        "reset_generation": gs.reset_generation,
    }
    ok, _, ack = gs.submit_command_with_ack(command)
    assert ok is True, ack
    assert gs.consume_command() == bound_act_command(gs, command)
    gs.push_event(
        {
            "type": "command_result",
            "command": "act",
            "nonce": nonce,
            "success": True,
            "resolved_as": "choice",
            "label": "Go",
        }
    )
    return ack


class FakeClientState:
    def get_cursor(self, key):
        return 0

    def get_last_request_id(self, key):
        return None

    def set_cursor(self, key, cursor):
        pass

    def set_last_request_id(self, key, request_id):
        pass

    def save(self):
        pass


class DeadBridgeSession:
    bridge_url = "http://127.0.0.1:8385"
    slot_prefix = ""
    cursor = 0
    last_request_id = None
    _bridge_up = False

    def transcript(self, last=20):
        return []

    def get_transcript(self, last_n=30):
        return []

    def poll(self, timeout=0, include_prefetched=True):
        return []

    def pending(self):
        return None

    def state(self):
        return {}

    def status(self):
        return {}

    def screenshot(self):
        return None

    def is_up(self):
        return False

    def _get(self, path, params=None, timeout=2.0):
        return 0, {"error": "Connection failed: refused"}


class _LiveIdleSession(DeadBridgeSession):
    _bridge_up = True

    def is_up(self):
        return True


def _wait_args(**overrides):
    base = {"json": False, "quiet": False, "verbose": False}
    base.update(overrides)
    return Namespace(**base)


def _install_args(game, root, **overrides):
    base = {
        "game": game,
        "games_dir": str(root),
        "yes": True,
        "always_on": None,
        "no_mods": False,
        "json": False,
        "quiet": False,
    }
    base.update(overrides)
    return Namespace(**base)


def _make_install_root(tmp_path, config=None):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "vnflight.rpy").write_text("# shim\n", encoding="utf-8")
    mods = root / "mods"
    mods.mkdir()
    (mods / "thing.rpy").write_text("# mod\n", encoding="utf-8")
    game_dir = root / "mygame"
    (game_dir / "game").mkdir(parents=True)
    if config is not None:
        (root / "vnflight.json").write_text(json.dumps(config), encoding="utf-8")
    return root, game_dir


_NO_MODS_CONFIG = {"games": {"mygame": {"game_dir": "mygame", "mods": []}}}


class ProfileCaptureSession(BridgeClient):
    def __init__(self):
        super().__init__("http://127.0.0.1:1")
        self.sent_changes = None
        self.sent_nonce = None
        self.wait_after_seq = None
        self.wait_match = None

    def _get(self, path, params=None, timeout=2.0):
        assert path == "/state"
        return 200, {
            "event_counter": 17,
            "transcript": [],
            "instance_id": "profile-capture",
            "reset_generation": 0,
            "command_replay_epoch": 0,
        }

    def _send_command(self, name, args=None, nonce=None, **kwargs):
        self.sent_nonce = nonce
        self.sent_admission = kwargs
        self.sent_args = args or {}
        if name == "set":
            self.sent_changes = (args or {}).get("changes")
        return True, "ok"

    def _wait_command_result(self, command, timeout=5.0, after_seq=None, match=None, **_kwargs):
        self.wait_after_seq = after_seq
        self.wait_match = match
        applied = [
            {"key": key, "old_value": None, "value": value}
            for key, value in (self.sent_changes or {}).items()
        ]
        result = {"success": True, "applied": applied, "nonce": self.sent_nonce, "message": "ok", **self.sent_args}
        if match is not None and not match(result):
            return None
        return result


def _stub_handle_tool(monkeypatch, result):
    calls = []

    def fake(_ctx, name, params):
        calls.append((name, dict(params)))
        return dict(result)

    monkeypatch.setattr(cli, "handle_tool", fake)
    monkeypatch.setattr(cli, "_make_session", lambda _args, _state: _LiveIdleSession())
    monkeypatch.setattr(cli, "_save_session", lambda _s, _args, _state: None)
    return calls


def covered_state(registered: bool = False) -> dict[str, Any]:
    choice = {
        "id": "1",
        "type": "choice",
        "source": "choice",
        "index": 1,
        "choice_index": 1,
        "display_label": "Hidden choice",
        "action_strs": ["Return 1"],
    }
    control = {
        "id": "panel:Return",
        "type": "other" if registered else "nav",
        "source": "button",
        "screen": "panel",
        "index": 1,
        "display_label": "Return",
        "action_strs": ["Return None"],
    }
    button = {
        "id": "panel:Return",
        "label": "Return",
        "screen": "panel",
        "index": 1,
        "category": "item" if registered else "navigation",
    }
    screen: dict[str, Any] = {"screens": ["panel"], "buttons": [button]}
    if registered:
        screen.update(overlay_active=True, modal_screens=["panel"], modal_overlay_screens=["panel"])
    return {
        "status": "waiting_for_input",
        "context": {"context": "in_game" if registered else "game_menu", "current_screen": "preferences"},
        "pending_request": {"type": "choice_request", "id": "parent", "choices": ["Hidden choice"], "interactions": [choice]},
        "screen": screen,
        "game_state": {"interactions": [control], "screen_buttons": [button]},
    }


def context_for(raw: dict[str, Any]) -> HandlerContext:
    client = MockClient()
    client._state = raw
    client._pending = raw["pending_request"]
    client._game_state = raw["game_state"]
    client._screen = raw["screen"]
    return HandlerContext(client=client)


def _scripted_client(current):
    def get(path, params=None, timeout=3):
        gs = current[0]
        if path in ("/state", "/status"):
            return 200, gs.get_state(int((params or {}).get("since", 0)))
        if path == "/transaction":
            return 200, {"transaction": gs.get_action_transaction(params["action_nonce"])}
        if path == "/game_state":
            return 200, {"game_state": gs.get_state().get("game_state")}
        if path == "/pending":
            return 200, {"pending": gs.get_state().get("pending_request")}
        if path == "/screen":
            return 200, {"screen": gs.get_state().get("screen")}
        if path == "/transcript":
            return 200, {"transcript": gs.get_transcript()}
        raise AssertionError(path)

    client = BridgeClient()
    client._get = get
    return client


def resolve_input_wire(result: dict[str, Any]) -> None:
    result.update(status="resolved", success=True, value="Alex", resolved_by="external")


class Clock:
    def __init__(self, elapsed: float = 1000.0):
        self.elapsed, self.epoch = elapsed, 1700000000.0

    def time(self):
        return self.epoch

    def monotonic(self):
        return self.elapsed

    def advance(self, seconds):
        self.elapsed += seconds
        self.epoch += seconds

    def __getattr__(self, name):
        return getattr(time, name)


def submit_lease_command(state: GameState, name: str = "act", nonce: str = "first"):
    ok, message, ack = state.submit_command_with_ack(
        {
            "name": name,
            "nonce": nonce,
            "args": {"index": 1} if name == "act" else {},
            "reset_generation": state.reset_generation,
        }
    )
    assert ok, (message, ack)
    return ack


def load_readiness_frame(
    *,
    ready: bool = False,
    applied: bool = True,
    nonce: str = "load",
    restore_id: str = "restore",
    rows=(),
    generation: int = 2,
) -> dict[str, Any]:
    return {
        "instance_id": "bridge",
        "reset_generation": generation,
        "event_counter": max([10] + [r.get("_seq", 0) for r in rows]),
        "transcript": list(rows),
        "pending_request": {"id": "menu", "type": "choice_request", "choices": ["Stay"]},
        "restoration": {
            "restore_id": restore_id,
            "command_nonce": nonce,
            "boundary_seq": 11,
            "ready": ready,
            "ready_seq": 15 if ready else None,
            "instance_id": "bridge",
            "reset_generation": generation,
            "applied": applied,
        },
    }


def load_readiness_reader(monkeypatch, c, frames):
    frames = list(frames)
    last = frames[-1]

    def get(*_args, **kwargs):
        nonlocal last
        if frames:
            last = frames.pop(0)
        result = copy.deepcopy(last)
        result.setdefault("command_replay_epoch", 0)
        since = int(kwargs.get("params", {}).get("since", 0))
        result["transcript"] = [r for r in result.get("transcript", []) if r.get("_seq", 0) > since]
        return 200, _state_with_decision(result)

    monkeypatch.setattr(c, "_get", get)


def load_readiness_client() -> BridgeClient:
    c = BridgeClient("http://localhost:1")
    c.instance_id = "bridge"
    c._instance_reset_generation = 2
    c.cursor = 10
    c._pending_load = {
        "nonce": "load",
        "instance_id": "bridge",
        "start_seq": 10,
        "args": {"slot": "checkpoint"},
    }
    return c


def begin_bridge_load(state: GameState, restore_id: str = "restore-1", nonce: str | None = "load-1", **extra):
    event = dict(type="game_resumed", reason="load", restore_id=restore_id, **extra)
    if nonce is not None:
        event["command_nonce"] = nonce
    return state.push_event(event)


def ready_bridge_load(restore_id: str = "restore-1", nonce: str | None = "load-1", pending: bool = True):
    event: dict[str, Any] = {
        "type": "load_ready",
        "restore_id": restore_id,
        "screen_content": {"screens": ["choice"], "texts": ["Restored story"], "main_menu": False, "buttons": []},
        "game_state": {"stats": {"trust": 3}, "inventory": [{"name": "key"}]},
        "pending_request": {"type": "choice_request", "id": "restored-menu", "choices": ["Continue", "Wait"]}
        if pending
        else None,
    }
    if nonce is not None:
        event["command_nonce"] = nonce
    return event


def bridge_load_command(state: GameState, nonce: str = "load-1") -> dict[str, Any]:
    return {
        "name": "load",
        "nonce": nonce,
        "args": {"slot": "1-save"},
        "instance_id": state.instance_id,
        "reset_generation": state.reset_generation,
    }


class MenuStream:
    def __init__(self, game: GameState, source: str = "owned-shim", labels: list[str] | None = None):
        self.game = game
        self.source = source
        self.sequence = 0
        self.menu_id = 0
        self.labels = list(labels or ["Ask about the road", "Ask about the weather", "Leave"])

    def event(self, kind: str, **fields):
        self.sequence += 1
        row = {
            "type": kind,
            "_source_id": self.source,
            "_shim_instance": self.source,
            "_source_lane": "story",
            "_source_seq": self.sequence,
            "timeline_serial": 1,
        }
        row.update(fields)
        self.game.push_event(row)
        return row

    def request(self):
        self.menu_id += 1
        self.game.set_pending_request(
            {"type": "choice_request", "id": "menu-" + str(self.menu_id), "choices": list(self.labels), "timeline_serial": 1}
        )

    def frame(self, **change):
        return self.event(
            "game_state",
            **dict(
                {
                    "interactions": [
                        {"id": "choice-" + str(i), "source": "choice", "type": "choice", "index": i, "display_label": label, "screen": "choice"}
                        for i, label in enumerate(self.labels, 1)
                    ],
                    "choices": list(self.labels),
                    "choice_request_id": "menu-" + str(self.menu_id),
                    "screen_buttons": [],
                    "interaction_owner": "owned-context",
                },
                **change,
            ),
        )

    def clicked(self, command: dict[str, Any]):
        fields = {
            "command": "act",
            "nonce": command["nonce"],
            "success": True,
            "resolved_as": "choice",
            "interaction_type": "choice",
            "label": self.labels[1],
            "index": 2,
            "request_id": "menu-" + str(self.menu_id),
        }
        self.event("command_result", execution_pending=True, **fields)
        return self.event("command_result", execution_pending=False, **fields)


def _capture_tool_arguments(monkeypatch, module, tool_name, arguments, capabilities="play",
                            before_calls=(), on_dispatch=None, return_capture=False,
                            server_options=None):
    """Run call_tool; optionally expose its returned public content too."""
    captured = {}

    class FakeTextContent:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class FakeImageContent:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class FakeMCPTool:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class FakeServer:
        def __init__(self, name, version=None):
            self.name = name

        def list_tools(self):
            def decorate(fn):
                captured["list_tools"] = fn
                return fn

            return decorate

        def call_tool(self):
            def decorate(fn):
                captured["call_tool"] = fn
                return fn

            return decorate

        def create_initialization_options(self):
            return {}

        async def run(self, read_stream, write_stream, options):
            for before_name, before_args in before_calls:
                await captured["call_tool"](before_name, before_args)
            captured["result"] = await captured["call_tool"](
                tool_name, dict(arguments))

    class FakeStdio:
        async def __aenter__(self):
            return object(), object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def fake_run_sync(fn, *, abandon_on_cancel=False):
        return fn()

    fake_anyio = types.ModuleType("anyio")
    fake_anyio.run = lambda fn: asyncio.run(fn())
    fake_anyio.to_thread = types.SimpleNamespace(run_sync=fake_run_sync)

    fake_server_mod = types.ModuleType("mcp.server")
    fake_server_mod.Server = FakeServer
    fake_stdio_mod = types.ModuleType("mcp.server.stdio")
    fake_stdio_mod.stdio_server = lambda: FakeStdio()
    fake_types_mod = types.ModuleType("mcp.types")
    fake_types_mod.ImageContent = FakeImageContent
    fake_types_mod.TextContent = FakeTextContent
    fake_types_mod.Tool = FakeMCPTool
    fake_types_mod.CallToolResult = types.SimpleNamespace

    monkeypatch.setitem(sys.modules, "anyio", fake_anyio)
    monkeypatch.setitem(sys.modules, "mcp.server", fake_server_mod)
    monkeypatch.setitem(sys.modules, "mcp.server.stdio", fake_stdio_mod)
    monkeypatch.setitem(sys.modules, "mcp.types", fake_types_mod)

    def fake_handle_tool(_ctx, name, args, *, admission_check=None):
        captured["name"] = name
        captured["arguments"] = dict(args)
        if admission_check is not None:
            refused = admission_check()
            if refused is not None:
                return refused
        if on_dispatch is not None:
            return on_dispatch(_ctx, name, args)
        return {"ok": True}

    monkeypatch.setattr(module, "handle_tool", fake_handle_tool)
    module.run_server(bridge_url="http://127.0.0.1:9", capabilities=capabilities,
                      **(server_options or {}))
    return captured if return_capture else captured.get("arguments", captured.get("result"))


def refusal(**fields):
    # A shim pre-execution refusal: nothing ran.
    return dict(fields, success=False, execution_applied=False)


SAMPLES = {
    "wait": (dict(text="Owned narration.", pending="CHOICE REQUIRED"),
             dict(error="transcript_unavailable", message="Read failed; retry.")),
    "state": (dict(text="Owned screen.", status="waiting"),
              dict(error="no_game_bound", _tool_error=True)),
    "act": (dict(ok=True, success=True, execution_applied=True, transaction_state="settled", text="Done."),
            dict(ok=False, success=False, transaction_state="rejected", error="This choice is disabled.")),
    "adjust": (dict(ok=True, success=True, execution_applied=True, transaction_state="settled", text="Done."),
               dict(ok=False, success=False, transaction_state="rejected", error="Not a slider.")),
    "drag": (dict(ok=True, success=True, execution_applied=True, transaction_state="settled", text="Done."),
             dict(ok=False, success=False, transaction_state="rejected", error="Not draggable.")),
    "input_text": (dict(ok=True, text="Entered."),
                   dict(ok=False, success=False, error="No input prompt.", action_submitted=False)),
    "screenshot": ({"error": "Screenshot deadline expired"}, {"error": "No screenshot available"}),
    "sections": (dict(note='Replies show "LIST" in full from now on.', buttons="--- LIST ---\n  1: Alpha"),
                 dict(ok=False, success=False, reason="unknown_section", execution_applied=False,
                      error='No section named "X" on this screen. Its sections: "LIST".')),
    "info": (dict(text="--- STATS ---\nCoins: 12"),
             dict(ok=False, success=False, reason="unknown_info_block", execution_applied=False,
                  error='No block named "X". Blocks: "STATS".')),
    "transcript": (dict(text="Line one.\nLine two.", first_cursor="c1", last_cursor="c2",
                        has_more_before=True, has_more_after=True),
                   dict(error="transcript_unavailable", message="Transcript read failed; retry with the same cursor.")),
    "back": (dict(success=True, command="back", text="Earlier screen."),
             dict(success=False, command="back", error="Nothing to go back to.", execution_applied=False)),
    "back_all": (dict(success=True, command="back_all", closed=2, text="Story."),
                 dict(success=False, error="No overlay is open.", execution_applied=False)),
    "advance": (dict(success=True, command="advance", message="Advanced one line."),
                dict(success=False, error="A choice is waiting.", execution_applied=False)),
    "rewind": (dict(success=True, command="rewind", message="Rewound."),
               dict(success=False, error="Nothing to rewind.", execution_applied=False)),
    "replay": (dict(success=True, command="replay", message="Replayed."),
               dict(success=False, error="Nothing to replay.", execution_applied=False)),
    "saves": (dict(success=True, read_only=True, saves=[dict(slot="1-1", name="Owned save")],
                   text='Save slots (pass slot to load):\n"1-1" \u2014 Owned save'),
              dict(success=False, read_only=True, reason="invalid_arguments",
                   error="Use integer offset >= 0 and limit between 1 and 100.")),
    "save": (dict(type="command_result", command="save", success=True, slot="owned-slot",
                  overwritten=True, previous_name="Older owned save", nonce="n1"),
             refusal(command="save", slot="owned-slot", reason="save_exists", existing_name="Older owned save",
                     error="Save slot 'owned-slot' already exists. Choose another slot or explicitly pass overwrite=true.")),
    "load": (dict(success=True, command="load", slot="1-1", text="Loaded story."),
             dict(ok=False, success=False, command="load", reason="invalid_load_arguments", applied=False,
                  mutation_may_have_applied=False, retry_safe=True, error="slot must be non-empty text.")),
    "launch": (dict(ok=True, success=True, message="Launched 'owned-demo' (slot 3)", slot_id=3,
                    profile="owned-fast", session_file="C:/owned/session.json", connected_after_s=1.2),
               dict(ok=False, success=False, partial_launch=True, slot_id=None, game_id="owned-demo",
                    mutation_may_have_applied=True, retry_safe=False, reason="launch_acceptance_unknown",
                    session_file="C:/owned/session.json",
                    error="The launch process exceeded its response budget after it may have started the game. "
                          "Do not retry launch; inspect the returned session file and clean up its owned reservation.")),
    "stop": (dict(ok=True, success=True, slot_id=3, game_launch_id="owned-launch", warnings=["Owned warning."],
                  cleanup_unconfirmed=True, retry_safe=False),
             dict(ok=False, error="No game bound; specify a game or slot to stop.")),
    "games": (dict(games=[dict(id="owned-demo", short_desc="An owned demo.", has_briefing=True, mods="1 adapter")]),
              dict(error="Command failed", output="")),
    "set_profile": (dict(ok=True, success=True, profile="owned-fast", message="Applied profile 'owned-fast' (1 setting changed)",
                         applied=[dict(key="text_speed", old_value=10, value=0),
                                  dict(key="skip_seen", old_value=True, value=True)],
                         skipped=[dict(key="auto_advance", value=True, reason="the launch's auto-advance")]),
                    dict(error="Unknown profile: 'owned-x'. Available: owned-fast")),
    "auto_skip": (dict(success=True, command="auto_skip", mode="update", key="auto_skip_single_choice",
                       value=False, old_value=True, transport_command="set"),
                  dict(ok=False, success=False, command="auto_skip", read_only=True, transaction_state="read_unavailable",
                       reason="query_unavailable", mutation_may_have_applied=False, retry_safe=True,
                       error="The query result was not received. Retry the same read-only query.")),
    "set_format": (dict(ok=True, format="text", anomalies="errors", story_window_seconds=20.0),
                   {"error": "Invalid format"}),
    "bridge_connect": (dict(ok=True, bridge_url="http://127.0.0.1:65000", bridge_up=True),
                       dict(ok=False, reason="bridge_has_reservations",
                            error="This bridge still has a reserved game. Use stop() explicitly before starting another bridge.",
                            reservations=[dict(slot_id=4, game_id="owned-demo", status="reserved")])),
    "inspect": (dict(status="waiting", config=dict(text_speed=0), screens=["say", "quick_menu"],
                     slot_prefix="/3", bridge_url="http://127.0.0.1:65000", last_request_id=None),
                dict(error="state_read_failed", message="The state read failed.")),
    "progress": (dict(success=True, read_only=True, phase="owned act", completion=0.25,
                      choices={"owned_choice": "left"}),
                 dict(ok=False, success=False, command="progress", read_only=True, transaction_state="read_unavailable",
                      reason="query_unavailable", error="The query result was not received. Retry the same read-only query.")),
    "command": (dict(type="command_result", command="get_stats", success=True, stats=dict(owned_hp=3), nonce="n2"),
                dict(success=False, outcome_unconfirmed=True, command="get_stats", command_nonce="owned-nonce",
                     error="The command outcome is unconfirmed.")),
    "recover_transport": (dict(transport=dict(state="healthy")),
                          dict(success=False, error="transport_status_unavailable")),
    "save_scan": (dict(path="C:/owned/saves", recursive=False, count=0, possible_shim_coupled=0, errors=0,
                       current_vnflight=0, legacy_llm=0, other=0, results=[]),
                  dict(path="C:/owned/missing", recursive=False, error="path_not_found")),
}


def is_json(text):
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def numbered_menu_state(compact=False, partial=False, reverse=False, category_source="game_state"):
    labels = ["Go left", "Go right"]
    buttons = [
        {"id": "hud:ada", "label": "Talk to Ada", "index": 3, "screen": "hud", "actions": ["Function"], "_category": "people"},
        {"id": "hud:sword", "label": "Sword", "index": 4, "screen": "hud", "actions": ["Function"], "_category": "equipment"},
    ]
    if partial:
        buttons = [
            dict(b, id="hud:" + label.lower(), label=label, _category="topics")
            for b, label in zip(buttons, ["Journal", "Map"])
        ]
    elif reverse:
        buttons = [dict(b, _category="topics") for b in buttons]
    interactions = [
        {"source": "choice", "type": "choice", "id": "choice:%s" % i, "index": i, "display_label": label}
        for i, label in enumerate(labels, 1)
    ]
    extras = [
        {
            "source": "button",
            "type": "other",
            "category": b["_category"],
            "id": b["id"],
            "index": b["index"],
            "display_label": b["label"],
            "screen": "hud",
            "action_names": ["Function"],
        }
        for b in buttons
    ]
    if partial:
        extras = extras[:1]
    if reverse:
        extras.reverse()
    raw: dict[str, Any] = {
        "status": "waiting_for_input",
        "pending_request": {"type": "choice_request", "id": "menu", "choices": labels},
        "game_state": {"choices": labels, "interactions": interactions + extras, "screen_buttons": buttons},
        "screen": {},
    }
    raw[category_source]["button_categories"] = {
        "equipment": {"header": "Equipment", "compact": compact},
        "people": {"header": "People"},
        "topics": {"header": "Topics"},
    }
    return raw


def read_numbered_menu(raw, verbose, reader):
    client = MockClient()
    client._state = copy.deepcopy(raw)
    client._pending = client._state["pending_request"]
    client._game_state = client._state["game_state"]
    client._screen = client._state["screen"]
    client._wait_result = MockWaitResult(pending=client._pending)
    ctx = handlers.HandlerContext(client)
    if reader == "wait":
        rendered = handlers.handle_wait(ctx, {"timeout": 0, "verbose": verbose})
    else:
        rendered = handlers.handle_state(ctx, {"brief": not verbose})
    return ctx, rendered


def retention_record(status: str = "ended", **extra) -> dict[str, Any]:
    return dict(game_id="owned-fixture", slot_id=1, slot_token="fixture-slot", status=status, **extra)


def continuation_row(seq: int, text: str, **extra) -> dict[str, Any]:
    return dict(type="narration", _seq=seq, text=text, **extra)


def continuation_context(
    tmp_path: Path,
    state: dict[str, Any],
    *,
    session: str = "agent",
    slot: int = 1,
    game: str = "game-a",
    bridge_id: str = "bridge-a",
) -> HandlerContext:
    credential = Credential(
        "slot",
        CredentialBinding("http://127.0.0.1:9600", bridge_id, game, slot),
        "private-fixture-token",
    )
    client = BridgeClient(credential.binding.bridge_url, credential=credential)
    client.session_runtime = NS(path=tmp_path / (session + ".json"))
    client.see_visuals = state.get("see_visuals") is True

    def get(path, params=None, **_kw):
        assert path == "/state"
        data = copy.deepcopy(state)
        since = int((params or {}).get("since", 0))
        data["transcript"] = [r for r in data["transcript"] if r["_seq"] > since]
        return 200, data

    client._get = get
    return HandlerContext(client)


def continuation_state_with(*rows) -> dict[str, Any]:
    return {
        "instance_id": "stream-a",
        "reset_generation": 0,
        "status": "running",
        "event_counter": max((r["_seq"] for r in rows), default=0),
        "transcript": list(rows),
        "transcript_floor": 1,
        "see_visuals": True,
    }


def continuation_reply(ctx: HandlerContext):
    return run_public_tool(ctx, "wait", {}, lambda c, _: {"story": c.client.poll(timeout=0)})["story"]


def rebound_section_state(before: dict[str, Any], after: dict[str, Any], shape: str) -> dict[str, Any]:
    if shape == "moved":
        return after
    after = dict(after)
    after["decision"] = dict(
        copy.deepcopy(before["decision"]),
        target_occurrences={decision_target_key(row): 1 for row in decision_interactions(after)},
    )
    return after


def fake_clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    return now


def target_activation_scenario():
    game = GameState()
    game._shim_transport.claim("owned-shim")
    sequence = [0]
    rows = [
        {"id": "sword", "source": "button", "type": "other", "index": 1, "display_label": "Sword", "screen": "inventory", "binding_revision": 1},
        {"id": "use", "source": "button", "type": "other", "index": 2, "display_label": "Use", "screen": "inventory", "binding_revision": 3},
    ]

    def event(kind, **fields):
        sequence[0] += 1
        row = {
            "type": kind,
            "_source_id": "owned-shim",
            "_shim_instance": "owned-shim",
            "_source_lane": "story",
            "_source_seq": sequence[0],
            "timeline_serial": 0,
        }
        row.update(fields)
        assert shim_payload_error(row) is None
        game.push_event(row)
        return row

    def screen(revision=3, **fields):
        return event(
            "game_state",
            interactions=[rows[0], dict(rows[1], binding_revision=revision)],
            screen_buttons=[
                {"label": "Sword", "screen": "inventory", "index": 1},
                {"label": "Use", "screen": "inventory", "index": 2},
            ],
            **fields,
        )

    screen()

    def admit(nonce="one"):
        ok, error, receipt = game.submit_command_with_ack(
            {"name": "act", "nonce": nonce, "reset_generation": game.reset_generation, "args": {"id": "sword"}}
        )
        assert ok, error
        assert game.consume_command()["nonce"] == nonce
        event(
            "command_result",
            command="act",
            nonce=nonce,
            success=True,
            execution_pending=True,
            resolved_as="button",
            interaction_type="other",
        )
        return receipt

    def marker(**fields):
        return event("target_activation_started", **dict({"nonce": "one"}, **fields))

    def final(**fields):
        return event(
            "command_result",
            **dict(
                {
                    "command": "act",
                    "nonce": "one",
                    "success": True,
                    "execution_pending": False,
                    "target_hovered": True,
                    "click_executed": True,
                    "resolved_as": "button",
                    "interaction_type": "other",
                },
                **fields,
            ),
        )

    return NS(game=game, event=event, screen=screen, admit=admit, marker=marker, final=final)


def junction(link, target):
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


GROUPS = ["Faith", "Weapons", "Lore"]


def chooser(selected="Faith", items=("Alpha", "Beta"), list_collapse=None, group_collapse=None, list_header="LIST"):
    groups: dict[str, Any] = {"header": 'GROUPS (act "Group: <name>")', "compact": True}
    listing: dict[str, Any] = {"header": list_header}
    if group_collapse:
        groups["collapse"] = group_collapse
    if list_collapse:
        listing["collapse"] = list_collapse
    buttons = [
        {"label": name, "screen": "chooser", "_category": "demo_groups", "actions": ["SetField"], "is_selected": name == selected}
        for name in GROUPS
    ]
    buttons += [{"label": name, "screen": "chooser", "_category": "demo_list", "actions": ["SetField"]} for name in items]
    buttons.append({"label": "Done", "screen": "chooser", "actions": ["Return"]})
    return {"status": "running", "game_state": {"button_categories": {"demo_groups": groups, "demo_list": listing}, "screen_buttons": buttons}}


def tree_session(*screens):
    client = MockClient()
    client._act_result = {"ok": True, "success": True, "resolved_as": "button", "interaction_type": "other"}

    def state():
        acts = sum(1 for name, _ in client.calls if name == "act")
        client.calls.append(("state", {}))
        return _scraped_button_state(screens[min(acts, len(screens) - 1)])

    client.state = state
    return HandlerContext(client=client)


def tree_act(ctx, target, **params):
    return handle_tool(ctx, "act", dict(params, target=target))


def tree_sections(ctx, **params):
    return handle_tool(ctx, "sections", params)


def tree_acted(ctx):
    return [target for name, target in ctx.client.calls if name == "act"]


def moved_on(ctx, screen):
    ctx.client.state = lambda: _scraped_button_state(screen)


def revised(revision, kind):
    if kind.startswith("choice"):
        screen = chooser(items=("Iron pot", "Chalk"))
        screen["pending_request"] = {
            "type": "choice",
            "id": "menu-{}".format(revision if kind == "choice" else 1),
            "choices": ["Copper door", "Leave"],
        }
    else:
        screen = chooser(items=("Copper cup", "Chalk") if kind == "numbered" else ("Iron pot", "Chalk"))
    if kind == "compact":
        for row in screen["game_state"]["screen_buttons"]:
            if row["label"] == "Faith":
                row["label"] = "Copper bell"
    state = _scraped_button_state(screen)
    for row in state["game_state"]["interactions"]:
        if str(row.get("display_label") or row.get("label")).startswith("Copper"):
            row["binding_revision"] = revision
    state.pop("decision", None)
    return _state_with_decision(state)


PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg=="


def visual_frame(seq, image=PNG, source="capture-source", **context):
    if not context:
        context["before_story"] = True
    return {
        "type": "screenshot",
        "image": image,
        "_source_id": source,
        "visual": {"sequence": seq, "captured_at": float(seq), "timeline_serial": 1, "say_serial": 2, "triggers": ["scene_change"], **context},
    }


def visual_story_result():
    from vnflight.format import build_wait_data
    from vnflight.presentation import story_section

    rows = build_wait_data(
        [
            {"type": "dialogue", "character": "Narrator", "text": "Same words.", "story_id": identity, "_source_id": "shim-source", "_source_seq": n, "_seq": n}
            for n, identity in enumerate(("first", "second"), 1)
        ]
    )["story"]
    return {
        "text": "[Narrator] Same words.\n[Narrator] Same words.",
        "pending": "--- CHOICE REQUIRED ---\n1: Continue",
        "_story_render_sections": [story_section(row) for row in rows],
    }


def visual_delivery_reader(tmp_path: Path, history, *, session="agent", game="game-a", bridge="bridge-a", slot=1):
    credential = Credential(
        CredentialRole.SLOT,
        CredentialBinding("http://127.0.0.1:9600", bridge, game, slot),
        "private-token",
    )
    client = BridgeClient(credential.binding.bridge_url, credential=credential)
    client.session_runtime = NS(path=tmp_path / (session + ".json"))
    client.instance_id = "stream-a"
    client._instance_reset_generation = 0
    client.see_visuals = True

    def read(**options):
        options.pop("timeout")
        return history.snapshot(**options)

    client.visual_history = read
    feed = VisualDelivery()
    client.on_binding_reset(feed.reset)
    return feed, NS(client=client, hooks=NS(format_screenshot=None))


def visual_deliver(feed, ctx, result=None):
    return feed.attach(ctx, result or {"text": "Synthetic scene."}, feed.scope(ctx.client), {})

def visual_view_frame(n, kind="map", anchor=None, occurrence=None, stage="sample"):
    anchor = anchor or ("%032x" % n)
    return visual_frame(
        n,
        view_anchor=anchor,
        view_occurrence=occurrence or anchor,
        view_kind=kind,
        view_stage=stage,
    )


def visual_eligible(*anchors, consumed=(), current=""):
    return dict(anchors=list(anchors), consumed=list(consumed), current_view=current)


def visual_terminal_screen(history, rows=("Owned A",), seqs=(10,), anchor="a" * 32, **changes):
    event = dict(
        type="screen_content",
        _seq=max(seqs),
        _source_id="owned-source",
        _source_seq=max(seqs),
        texts=list(rows),
        overlay_texts=list(rows),
        overlay_screens=["owned"],
        overlay_texts_by_screen={"owned": list(rows)},
        overlay_retained_screens=["owned"],
        overlay_generations={"owned": "generation"},
        passive_overlay_snapshot=True,
        passive_overlay_delta=list(rows),
        passive_overlay_row_seqs=list(seqs),
        passive_overlay_row_seqs_by_screen={"owned": list(seqs)},
        visual_view=dict(kind="terminal", anchor=anchor, content_only=True),
    )
    event.update(changes)
    history.observe_screen(event)
    return event


def _literal_fields(node):
    import ast
    if isinstance(node, ast.Dict):
        if any(not isinstance(key, ast.Constant) for key in node.keys):
            return None
        return {key.value: value for key, value in zip(node.keys, node.values)}
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "dict"
        and not node.args
        and all(keyword.arg for keyword in node.keywords)
    ):
        return {keyword.arg: keyword.value for keyword in node.keywords}
    return None


def _constant_strings(node):
    import ast
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.IfExp):
        return _constant_strings(node.body) + _constant_strings(node.orelse)
    return []


def literal_refusals(path: Path) -> list[str]:
    """Find hand-built pre-submission refusal dicts (returned, assigned, or json.dumps-serialized)."""
    import ast
    found = []
    for node in ast.walk(ast.parse(Path(path).read_text(encoding="utf-8"))):
        if isinstance(node, (ast.Return, ast.Assign)) and node.value is not None:
            value = node.value
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "dumps"
            and node.args
        ):
            value = node.args[0]
        else:
            continue
        fields = _literal_fields(value)
        if not fields:
            continue
        reason, delivery, state = (
            fields.get("reason"),
            fields.get("delivery"),
            fields.get("transaction_state"),
        )
        reasons = _constant_strings(reason) if reason is not None else []
        not_sent = (
            (isinstance(delivery, ast.Name) and delivery.id == "DELIVERY_NOT_SENT")
            or (isinstance(delivery, ast.Constant) and delivery.value == "not_sent")
        )
        not_applied = any(
            isinstance(fields.get(key), ast.Constant) and fields[key].value is val
            for key, val in (("not_applied", True), ("requested_tool_was_run", False))
        )
        if isinstance(state, ast.Constant) and state.value == "failed":
            continue
        if (
            any(
                val.startswith("invalid_")
                and val != "invalid_save_list"
                or val.endswith(("_before_submission", "_before_dispatch"))
                for val in reasons
            )
            or not_sent
            or not_applied
        ):
            found.append(f"{Path(path).name}:{node.lineno} {reasons}")
    return found


_literal_refusals = literal_refusals


def rebound_decision(before: dict, after: dict, shape: str) -> dict:
    """Publish ``after`` with its own decision ('moved') or ``before``'s decision with rebound target occurrences ('same')."""
    import copy
    from vnflight.decision import decision_interactions, decision_target_key

    if shape == "moved":
        return after
    updated = dict(after)
    updated["decision"] = dict(
        copy.deepcopy(before["decision"]),
        target_occurrences={decision_target_key(row): 1 for row in decision_interactions(updated)},
    )
    return updated


class RecordingActClient(MockClient):
    """MockClient recording dispatched act/adjust targets on ``self.sent``."""

    def act_transaction(self, target, **kwargs):
        self.sent = getattr(self, "sent", []) + [target]
        kwargs.pop("operation", None)
        kwargs.pop("value", None)
        return super().act_transaction(target, **kwargs)


def adjust_controls_snapshot() -> dict:
    """Synthetic running game_state with bar ('Power'), key ('Key i'), and button ('Continue')."""
    from vnflight.shim_schema import INPUT_OPERATION_FIELDS

    bar = dict(
        id="bar:power",
        display_label="Power",
        source="button",
        screen="panel",
        type="bar",
        category="adjustments",
        operations=["adjust"],
        control_id="input:power",
        units="adjustment_position",
        value=10,
        range=100,
        step=5,
        integer_range=True,
        annotation="position 10 / 100; step 5",
    )
    disc = dict(
        id=bar["control_id"],
        label="Power",
        screen="panel",
        layer="screens",
        kind="bar",
        availability="operable",
        screen_sensitive=True,
        **{k: bar[k] for k in INPUT_OPERATION_FIELDS if k != "control_id"},
    )
    rows = [
        bar,
        dict(id="key:i", display_label="Key i", screen="panel", source="button", type="key", category="keys"),
        dict(id="continue", display_label="Continue", screen="panel", source="button", type="other", category="other"),
    ]
    buttons = [dict(row, label=row["display_label"], _category=row["category"]) for row in rows]
    return dict(status="running", game_state=dict(interactions=rows, screen_buttons=buttons, input_controls=[disc]))

import random as _spec_random
import struct as _spec_struct
import zlib as _spec_zlib

PNG_1X1 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg=="


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    crc = _spec_zlib.crc32(kind + payload) & 0xFFFFFFFF
    return _spec_struct.pack(">I", len(payload)) + kind + payload + _spec_struct.pack(">I", crc)


def _synthetic_png_bytes(width: int = 24, height: int = 16, level: int = 0, seed: int | None = None) -> bytes:
    if seed is None:
        raw_pixels = (b"\x00" + (b"\x1d\x3c\x5a" * width)) * height
    else:
        rng = _spec_random.Random(seed)
        raw_pixels = b"".join(b"\x00" + rng.randbytes(width * 3) for _ in range(height))
    packed = _spec_zlib.compress(raw_pixels, level)
    ihdr = _png_chunk(b"IHDR", _spec_struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    text = _png_chunk(b"tEXt", b"comment\x00owned")
    idat = _png_chunk(b"IDAT", packed)
    iend = _png_chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + ihdr + text + idat + iend


def _frame(seq: int, image: str = PNG_1X1, source: str = "capture-source", **context: Any) -> dict[str, Any]:
    if not context:
        context["before_story"] = True
    return {
        "type": "screenshot",
        "image": image,
        "_source_id": source,
        "visual": {
            "sequence": seq,
            "captured_at": float(seq),
            "timeline_serial": context.pop("timeline_serial", 1),
            "say_serial": context.pop("say_serial", 2),
            "triggers": context.pop("triggers", ["scene_change"]),
            **context,
        },
    }


def _assert_private_dacl(path: Path) -> None:
    import os
    import stat

    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        return
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("advapi32", use_last_error=True)
    size = wintypes.DWORD()
    api.GetFileSecurityW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    api.GetFileSecurityW(str(path), 4, None, 0, ctypes.byref(size))
    buffer = ctypes.create_string_buffer(size.value)
    assert api.GetFileSecurityW(str(path), 4, buffer, size, ctypes.byref(size))
    control, revision = wintypes.WORD(), wintypes.DWORD()
    assert api.GetSecurityDescriptorControl(buffer, ctypes.byref(control), ctypes.byref(revision))
    assert control.value & 0x1000  # SE_DACL_PROTECTED

# --- Shared act_resolution spec wrappers ---
from types import SimpleNamespace as _ArSimpleNamespace
from vnflight import act_resolution as _ar_mod
from vnflight.presented_table import PresentedTable as _ArPresentedTable

def _mk_call(**kw: Any) -> Any:
    defaults: dict[str, Any] = dict(
        params={},
        target="",
        target_str="",
        is_numeric=False,
        by="auto",
        idx=None,
        operation="act",
        do_wait=True,
        starts_timeline=False,
        target_is_interaction_id=False,
        table=_ArPresentedTable(),
        pre_data={},
        pre_state_result=None,
        read_request_id=None,
        pre_pending_id=None,
        read_choices=None,
        read_actionable_snapshot=None,
        pre_actionable_snapshot=None,
        expected_decision=None,
        expected_snapshot=None,
        expected_interaction=None,
        drag_target=None,
        expected_target_interaction=None,
        expected_epoch=None,
        seen_mode=False,
        seen_number=None,
    )
    if "raw_target" in kw and "target" not in kw:
        kw["target"] = kw.pop("raw_target")
    else:
        kw.pop("raw_target", None)
    if "presented" in kw and "table" not in kw:
        kw["table"] = kw.pop("presented")
    defaults.update(kw)
    return _ArSimpleNamespace(**defaults)


def _parse_initial(**kw: Any) -> Any:
    default_wait = kw.pop("default_wait")
    instance_id = kw.pop("instance_id")
    reset_generation = kw.pop("reset_generation")
    last_rendered_epoch = kw.pop("last_rendered_epoch")
    call = _mk_call(**kw)
    return _ar_mod.parse_initial_act_selector(
        call,
        default_wait=default_wait,
        instance_id=instance_id,
        reset_generation=reset_generation,
        last_rendered_epoch=last_rendered_epoch,
    )


def _validate_pre_act(**kw: Any) -> dict[str, Any] | None:
    last_rendered_epoch = kw.pop("last_rendered_epoch")
    current_epoch = kw.pop("current_epoch")
    return _ar_mod.validate_pre_act_state_read(
        _mk_call(**kw),
        last_rendered_epoch=last_rendered_epoch,
        current_epoch=current_epoch,
    )


def _detect_start(**kw: Any) -> bool:
    return _ar_mod.detect_timeline_start_action(_mk_call(**kw))


def _resolve_drag(**kw: Any) -> tuple[Any, dict[str, Any] | None]:
    current_epoch = kw.pop("current_epoch")
    call = _mk_call(**kw)
    err = _ar_mod.resolve_drag_endpoints(call, current_epoch=current_epoch)
    return (None if err is not None else call), err


def _resolve_numeric(**kw: Any) -> tuple[Any, dict[str, Any] | None, bool]:
    current_epoch = kw.pop("current_epoch")
    seen_follow_result = kw.pop("seen_follow_result")
    call = _mk_call(**kw)
    err, empty = _ar_mod.resolve_numeric_act_target(
        call, current_epoch=current_epoch, seen_follow_result=seen_follow_result
    )
    return (None if (err is not None or empty) else call), err, empty


def _resolve_label(**kw: Any) -> tuple[Any, dict[str, Any] | None, dict[str, Any] | None]:
    current_epoch = kw.pop("current_epoch")
    live_state = kw.pop("live_state")
    shown_fence_record = kw.pop("shown_fence_record")
    last_shown_decision = kw.pop("last_shown_decision")
    decision_prefix_delivered = kw.pop("decision_prefix_delivered")
    retry_box: dict[str, Any] = {}
    params = dict(kw.pop("params", None) or {}, _retry_match=retry_box)
    call = _mk_call(params=params, **kw)
    call.retry_match_updates = retry_box
    err = _ar_mod.resolve_label_act_target(
        call,
        current_epoch=current_epoch,
        live_state=live_state,
        shown_fence_record=shown_fence_record,
        last_shown_decision=last_shown_decision,
        decision_prefix_delivered=decision_prefix_delivered,
    )
    return (None if err is not None else call), err, (dict(retry_box) if retry_box else None)


def _decide_binding(**kw: Any) -> tuple[dict[str, Any] | None, bool]:
    return _ar_mod.decide_numeric_act_binding(_mk_call(**kw))
