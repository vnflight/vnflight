"""Shared rendered-menu helpers and pytest fixtures for the split handler test suites."""

from credential_helpers import scripted_credential
from host_spec_helpers import MockClient
import pytest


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


@pytest.fixture
def client():
    return MockClient()


@pytest.fixture
def ctx(client):
    from vnflight.handlers import HandlerContext
    return HandlerContext(client=client)


@pytest.fixture
def mock_credential_session(ctx, tmp_path):
    # Handler tests script the child receipt; real persistence/authority is
    # exercised by test_session_runtime and the CLI subprocess tests.
    from types import SimpleNamespace
    runtime = SimpleNamespace(path=tmp_path / "session.json", data_dir=tmp_path,
        refresh=lambda: None,
        client=lambda selector=None: SimpleNamespace(credential=scripted_credential(
            ctx.client.bridge_url, selector or 1)))
    ctx.client.session_runtime = runtime
    def bind(credential):
        ctx.client.credential = credential
        ctx.client.token = credential.token
        ctx.client.slot_prefix = "/" + str(credential.binding.slot_id)
    ctx.client.bind_credential = bind
    return runtime


def _last_wait_call(client) -> dict:
    """The kwargs of the last client.wait() call."""
    for name, payload in reversed(client.calls):
        if name == "wait":
            return payload
    raise AssertionError("client.wait() was never called")


def _wait_kwargs(client) -> dict:
    """Last wait() kwargs minus the callback for forwarding assertions."""
    return {
        key: value
        for key, value in _last_wait_call(client).items()
        if key != "on_events"
    }


_MODAL_HUB_CHOICES = ["Check the generator", "Call Marcus", "Head outside"]

_MODAL_PANEL_ROWS = [
    "EVIDENCE LOG",
    "1. Cracked antenna mount",
    "2. Marcus's last transmission",
]


def _modal_hub_pending():
    return {
        "type": "choice_request",
        "id": "hub-7",
        "choices": list(_MODAL_HUB_CHOICES),
    }


def _modal_panel_game_state():
    return {
        "screen_buttons": [
            {"label": "CLOSE", "screen": "evidence_screen",
             "actions": ["Hide"], "index": 1},
        ],
        "modal_overlay_screens": ["evidence_screen"],
    }


def _modal_panel_screen():
    return {
        "type": "screen_content",
        "overlay_active": True,
        "modal_screens": ["evidence_screen"],
        "modal_overlay_screens": ["evidence_screen"],
        "overlay_screens": ["echo_terminal_live", "evidence_screen"],
        "overlay_texts_by_screen": {
            "echo_terminal_live": ["> QUERY ARIA"],
            "evidence_screen": list(_MODAL_PANEL_ROWS),
        },
        "screen_names": {"evidence_screen": "LOG"},
        "texts": [
            "Select station section",
            "STATION STATUS",
            "> QUERY ARIA",
        ] + _MODAL_PANEL_ROWS,
        "buttons": [{"label": "CLOSE", "screen": "evidence_screen"}],
    }


# ---------------------------------------------------------------------------
# Passive overlay scrollback (Echoes of Tomorrow's live terminal)
#
# The shim reports mod-registered overlay screens' text in overlay_texts for
# passive (blocking=False) registrations too, but build_state_data() only
# reads that field when overlay_active is set -- which the shim raises for
# BLOCKING overlays only.  A passive scrollback panel therefore reached the
# agent through no channel at all, and wait() at Echoes' ECHO-7 terminal
# returned the stats line and the question list with none of the questions'
# context, in a recorded Echoes run.
# ---------------------------------------------------------------------------

ECHO_TERMINAL_ROWS = [
    "AETHON TERMINAL // LIVE FEED",
    "ECHO-7>",
    "ELARA. I DETECT STORM INTERFERENCE ON THE ARRAY.",
    "OUR TIME IS LIMITED. CHOOSE YOUR QUESTIONS CAREFULLY.",
    "QUESTION WINDOW - 16 MIN // CARRIER LOSS: 2%",
]


def _passive_terminal_screen():
    """A screen_content snapshot shaped like Echoes' live terminal."""
    return {
        "type": "screen_content",
        "texts": ["QUESTION WINDOW - 16 MIN // CARRIER LOSS: 2%"],
        "screens": ["crt_overlay", "echo_terminal_live"],
        "overlay_texts": list(ECHO_TERMINAL_ROWS),
        # No overlay_active: echo_terminal_live is registered blocking=False.
    }
