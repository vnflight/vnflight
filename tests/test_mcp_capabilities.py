import asyncio
import json
import os
import subprocess
import sys
import types

import pytest

from vnflight import mcp


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")


@pytest.fixture(autouse=True)
def provisioned_mcp_runtime(monkeypatch, tmp_path):
    """Formatting/dispatch tests start from an explicit bound session.

    Real provisioning, ownership and stdio teardown are covered separately.
    This fixture never models URL-based credential discovery.
    """
    from credential_helpers import scripted_credential
    def opened(*, bridge_url=None, session_file=None, principal=None, **kwargs):
        url = bridge_url or "http://127.0.0.1:8385"
        runtime = types.SimpleNamespace(
            path=tmp_path / "agent-session.json",
            binding=scripted_credential(url).binding,
            document={"active_reservation": "fixture", "reservations": {
                "fixture": {"slot_id": 1, "game_id": "fixture", "status": "claimed"}}},
            credentials=types.SimpleNamespace(launcher=None),
        )
        def client(role="slot", selector=None):
            selected = str(selector or "1")
            if not selected.isdigit():
                from vnflight.credentials import CredentialError
                raise CredentialError("No unique reservation in the selected session")
            credential = scripted_credential(url, int(selected))
            result = mcp.BridgeClient(url, slot=selected, credential=credential)
            result.credential = credential
            result.session_runtime = runtime
            return result
        runtime.client = client
        return runtime
    monkeypatch.setattr(mcp, "open_session", opened)


def tool_names(capabilities: str | None = None, *, debug: bool = False) -> set[str]:
    caps = mcp.parse_capabilities(capabilities, debug=debug)
    return {tool["name"] for tool in mcp.select_tools(caps)}


def test_act_invocation_stamp_overwrites_reserved_values_and_is_unique():
    supplied = {
        "target": "Ask something else.",
        "_mcp_server_instance_id": "caller-server",
        "_mcp_call_id": "caller-call",
        "_mcp_original_target": "caller-target",
    }

    first = mcp.stamp_act_invocation(supplied, "server-a")
    second = mcp.stamp_act_invocation(supplied, "server-a")

    assert supplied["_mcp_call_id"] == "caller-call"
    assert first["_mcp_server_instance_id"] == "server-a"
    assert second["_mcp_server_instance_id"] == "server-a"
    assert first["_mcp_call_id"] != second["_mcp_call_id"]
    assert first["_mcp_original_target"] == "Ask something else."


def test_private_launch_policy_does_not_depend_on_pre_dispatch_attachment():
    arguments = {"game_id": "echoes_of_tomorrow"}

    prepared = mcp.apply_private_launch_policy(
        "launch", arguments, shared_bridge=False)

    assert arguments == {"game_id": "echoes_of_tomorrow"}
    assert prepared["_stop_existing"] is True
    assert "_stop_existing" not in mcp.apply_private_launch_policy(
        "launch", arguments, shared_bridge=True)


def test_mcp_default_capabilities_expose_play_tools_only():
    names = tool_names()

    assert "wait" in names
    assert "act" in names
    assert "advance" in names
    assert "rewind" in names
    assert "replay" in names
    assert "state" in names
    assert "launch" not in names
    assert "stop" not in names
    assert "games" not in names
    assert "inspect" not in names
    assert "save_scan" not in names
    assert "command" not in names


def test_mcp_lifecycle_capability_adds_launch_stop_games():
    names = tool_names("play,lifecycle")

    assert "wait" in names
    assert "launch" in names
    assert "stop" in names
    assert "games" in names
    assert "save_scan" not in names


def test_mcp_diagnostic_capability_adds_read_only_diagnostics():
    names = tool_names("play,diagnostic")

    assert "inspect" in names
    assert "save_scan" in names
    assert "progress" in names
    assert "command" not in names


def test_mcp_admin_capability_adds_raw_command():
    names = tool_names("play,admin")

    assert "command" in names
    assert "save_scan" not in names


def test_mcp_debug_legacy_alias_adds_diagnostic_and_admin():
    names = tool_names(debug=True)

    assert "launch" not in names
    assert "inspect" in names
    assert "save_scan" in names
    assert "command" in names


def test_mcp_unknown_capability_is_rejected():
    with pytest.raises(ValueError, match="Unknown MCP capabilities"):
        mcp.parse_capabilities("play,chaos")


def test_mcp_tools_allowlist_filters_enabled_tools():
    caps = mcp.parse_capabilities("play")
    names = {tool["name"] for tool in mcp.select_tools(caps, "state,transcript")}

    assert names == {"state", "transcript"}


def test_mcp_tools_allowlist_can_select_diagnostic_tools_when_enabled():
    caps = mcp.parse_capabilities("diagnostic")
    names = {tool["name"] for tool in mcp.select_tools(caps, "save_scan")}

    assert names == {"save_scan"}


def test_mcp_tools_allowlist_rejects_unknown_tools():
    caps = mcp.parse_capabilities("play")

    with pytest.raises(ValueError, match="Unknown MCP tools"):
        mcp.select_tools(caps, "state,nope")


def test_mcp_tools_allowlist_rejects_capability_violation():
    caps = mcp.parse_capabilities("play")

    with pytest.raises(ValueError, match="not enabled by selected capabilities"):
        mcp.select_tools(caps, "state,save_scan")


def test_mcp_state_schema_advertises_format_option():
    caps = mcp.parse_capabilities("play")
    tools = {tool["name"]: tool for tool in mcp.select_tools(caps)}

    state_schema = tools["state"]["parameters"]["properties"]

    assert state_schema["format"]["enum"] == ["text", "quiet", "json", "debug"]


def test_mcp_auto_skip_schema_advertises_command_retry_nonce():
    caps = mcp.parse_capabilities("play")
    tools = {tool["name"]: tool for tool in mcp.select_tools(caps)}

    properties = tools["auto_skip"]["parameters"]["properties"]

    assert "command_nonce" in properties


def test_mcp_profile_schema_lists_only_configured_profiles():
    caps = mcp.parse_capabilities("play,lifecycle")
    base = mcp.select_tools(caps)

    tools = {
        tool["name"]: tool
        for tool in mcp.personalize_profile_tools(
            base,
            {"turbo": {"turbo": True}, "hybrid_text": {"text_cps": 32}},
        )
    }

    expected = ["default", "hybrid_text", "turbo"]
    assert tools["set_profile"]["parameters"]["properties"]["profile"]["enum"] == expected
    assert "command_nonce" in tools["set_profile"]["parameters"]["properties"]
    assert tools["launch"]["parameters"]["properties"]["profile"]["enum"] == expected
    assert "Available: default, hybrid_text, turbo" in tools["set_profile"]["description"]


def test_mcp_hides_profile_controls_without_profile_definitions():
    caps = mcp.parse_capabilities("play,lifecycle")
    base = mcp.select_tools(caps)

    tools = {
        tool["name"]: tool
        for tool in mcp.personalize_profile_tools(base, {})
    }

    assert "set_profile" not in tools
    assert "profile" not in tools["launch"]["parameters"]["properties"]
    original = {tool["name"]: tool for tool in base}
    assert "profile" in original["launch"]["parameters"]["properties"]


def test_mcp_keeps_generic_profile_controls_when_config_is_unreadable():
    caps = mcp.parse_capabilities("play,lifecycle")
    base = mcp.select_tools(caps)

    tools = {
        tool["name"]: tool
        for tool in mcp.personalize_profile_tools_for_config(
            base, None, "vnflight.json: permission denied",
        )
    }

    assert "set_profile" in tools
    assert "enum" not in (
        tools["set_profile"]["parameters"]["properties"]["profile"]
    )
    assert "profile" in tools["launch"]["parameters"]["properties"]


def test_mcp_text_renders_private_story_chronology_before_scrubbing():
    result = {
        "text": "Narration A.\nNarration C.",
        "screen_text": "Terminal B.",
        "_story_render_sections": [
            {"channel": "text", "text": "Narration A."},
            {"channel": "screen_text", "text": "Terminal B."},
            {"channel": "text", "text": "Narration C."},
        ],
    }

    rendered = mcp._mcp_result_text("wait", {"format": "text"}, result, "text")

    assert rendered.index("Narration A.") < rendered.index("Terminal B.")
    assert rendered.index("Terminal B.") < rendered.index("Narration C.")
    public = json.loads(mcp._mcp_result_text(
        "wait", {"format": "json"}, result, "text"))
    assert "_story_render_sections" not in public


def test_input_text_renders_wait_story_once():
    result = {
        "ok": True,
        "text": "The city felt different tonight.",
        "wait": {"text": "The city felt different tonight."},
    }
    rendered = mcp._mcp_result_text("input_text", {}, result, "text")
    assert rendered.count("The city felt different tonight.") == 1
    assert '"wait"' not in rendered
    public = json.loads(mcp._mcp_result_text(
        "input_text", {"format": "debug"}, result, "text"))
    assert public["wait"]["text"] == result["text"]


def test_json_preserves_readable_unicode_and_escapes_only_invalid_scalars():
    payload = dict(text="Đà Lạt 日本語", path="owned\udcff")
    rendered = mcp._mcp_result_text("state", {}, payload, "json")
    assert "Đà Lạt 日本語" in rendered
    assert json.loads(rendered)["path"] == payload["path"]
    rendered.encode("utf-8")  # Valid for the MCP serializer.


def test_raw_command_schema_advertises_its_recovery_nonce():
    command = next(tool for tool in mcp._DEBUG_TOOLS if tool["name"] == "command")
    assert command["parameters"]["properties"]["command_nonce"]["type"] == "string"


def test_mcp_story_navigation_tools_have_distinct_descriptions():
    caps = mcp.parse_capabilities("play")
    tools = {tool["name"]: tool for tool in mcp.select_tools(caps)}

    assert "dialogue interaction" in tools["advance"]["description"]
    assert "dialogue/checkpoint backward" in tools["rewind"]["description"]
    assert "Roll forward" in tools["replay"]["description"]
    assert "Does not move through dialogue history" in tools["back"]["description"]


def test_mcp_call_tool_rejects_hidden_tool(monkeypatch):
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
            # Every tool follows the session format; read the refusal as JSON.
            await captured["call_tool"]("set_format", {"format": "json"})
            captured["result"] = await captured["call_tool"]("command", {})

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

    mcp.run_server(
        bridge_url="http://127.0.0.1:9",
        capabilities="play",
    )

    assert captured["result"].isError is True
    payload = json.loads(captured["result"].content[0].text)
    # A disabled tool never ran: a refusal, still an MCP error.
    assert {key: payload.get(key) for key in ("error", "reason", "tool", "capabilities", "action_outcome")} == {
        "error": "tool_not_enabled",
        "reason": "tool_not_enabled",
        "tool": "command",
        "capabilities": ["play"],
        "action_outcome": "refused",
    }


@pytest.mark.parametrize(
    (
        "load_success",
        "marker_results",
        "expected_cursor",
        "expected_marked",
        "expected_mark_calls",
    ),
    [
        (True, [True], 99, False, 0),
        (True, [False, True], 99, False, 0),
        (True, [False], 99, False, 0),
        (False, [True], 99, False, 0),
    ],
)
def test_mcp_load_clears_prefetched_client_state(
    monkeypatch,
    load_success,
    marker_results,
    expected_cursor,
    expected_marked,
    expected_mark_calls,
):
    captured = {}
    real_bridge_client = mcp.BridgeClient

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
            captured["result"] = await captured["call_tool"](
                "load",
                {"slot": "checkpoint"},
            )

    class FakeStdio:
        async def __aenter__(self):
            return object(), object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class FakeBridgeClient(real_bridge_client):
        def __init__(self, bridge_url, slot=None, token=None, credential=None):
            super().__init__(bridge_url, slot=slot, credential=credential)
            captured["client"] = self
            self.bridge_url = bridge_url
            self.slot_prefix = f"/{slot}" if slot is not None else "/1"
            self.cursor = 99
            self.last_request_id = "old-request"
            self.last_choices = ["old choice"]
            self._acted_request_id = "acted-request"
            self._prefetched_events = [{"type": "narration", "text": "stale"}]
            self._last_poll_pending = {"id": "old-pending"}
            self.marked_current_events_seen = False
            self.mark_current_events_seen_calls = 0

        def mark_current_events_seen(
            self,
            *,
            allow_rewind=False,
            require_decision=False,
            preserve_story_after_pending=True,
        ):
            assert allow_rewind is True
            assert preserve_story_after_pending is False
            self.marked_current_events_seen = True
            self.mark_current_events_seen_calls += 1
            marker_result = (
                marker_results.pop(0)
                if marker_results
                else False
            )
            if marker_result:
                self.cursor = 123
            return marker_result

        def attach_to_running_slot(self, *, warn=None):
            self.marked_current_events_seen = True
            self.mark_current_events_seen_calls += 1
            return True

    def fake_handle_tool(ctx, name, args, *, admission_check=None):
        assert name == "load"
        if admission_check is not None:
            assert admission_check() is None
        result = {
            "type": "command_result",
            "command": "load",
            "success": load_success,
        }
        from vnflight.handlers import handle_load
        result["_load_boundary"] = 100
        ctx.client.command = lambda *a, **kw: result
        return handle_load(ctx, args)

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
    monkeypatch.setattr(mcp, "BridgeClient", FakeBridgeClient)
    monkeypatch.setattr(mcp, "handle_tool", fake_handle_tool)
    monotonic = {"value": 0.0}
    monkeypatch.setattr(
        mcp.time,
        "monotonic",
        lambda: monotonic["value"],
    )
    monkeypatch.setattr(
        mcp.time,
        "sleep",
        lambda seconds: monotonic.__setitem__(
            "value", monotonic["value"] + max(seconds, 3.0)
        ),
    )

    mcp.run_server(bridge_url="http://127.0.0.1:8385")

    client = captured["client"]
    assert not captured["result"].isError, captured["result"].content[0].text
    assert client.cursor == expected_cursor
    assert client.marked_current_events_seen is expected_marked
    assert client.mark_current_events_seen_calls == expected_mark_calls
    if load_success:
        assert client.last_request_id is None
        assert client.last_choices is None
        assert client._acted_request_id is None
        assert client._prefetched_events == []
        assert client._last_poll_pending is None
    else:
        assert client.last_request_id == "old-request"
        assert client.last_choices == ["old choice"]
        assert client._acted_request_id == "acted-request"
        assert client._prefetched_events == [{"type": "narration", "text": "stale"}]
        assert client._last_poll_pending == {"id": "old-pending"}


def test_mcp_run_server_binds_explicit_slot(monkeypatch):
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
                return fn

            return decorate

        def call_tool(self):
            def decorate(fn):
                return fn

            return decorate

        def create_initialization_options(self):
            return {}

        async def run(self, read_stream, write_stream, options):
            return None

    class FakeStdio:
        async def __aenter__(self):
            return object(), object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class FakeBridgeClient:
        def __init__(self, bridge_url, slot=None, token=None, credential=None):
            captured["bridge_url"] = bridge_url
            captured["slot"] = slot
            captured["token"] = credential.token
            self.bridge_url = bridge_url
            self.slot_prefix = f"/{slot}" if slot is not None else ""

        def _get(self, *args, **kwargs):
            return 200, {'see_visuals': False}

        def on_binding_reset(self, callback):
            pass

        def mark_current_events_seen(self):
            captured["marked_current_events_seen"] = True
            return True

        def attach_to_running_slot(self, *, warn=None):
            return self.mark_current_events_seen()

    fake_anyio = types.ModuleType("anyio")
    fake_anyio.run = lambda fn: asyncio.run(fn())
    fake_anyio.to_thread = types.SimpleNamespace(run_sync=lambda fn: fn())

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
    monkeypatch.setattr(mcp, "BridgeClient", FakeBridgeClient)

    mcp.run_server(
        bridge_url="http://127.0.0.1:8385",
        slot="33",
    )

    assert captured == {
        "bridge_url": "http://127.0.0.1:8385",
        "slot": "33",
        "token": "scripted-secret",
        "marked_current_events_seen": True,
    }


def test_mcp_startup_refuses_unprovisioned_selector(monkeypatch):
    from vnflight.credentials import CredentialError
    # Dynamic latest-game discovery was intentionally retired: it must not
    # attach to another reservation when a configured selector is stale.
    with pytest.raises(CredentialError, match="No unique reservation"):
        mcp.run_server(bridge_url="http://127.0.0.1:8385", slot="latest:owned_game")


def test_mcp_rebind_refusal_keeps_original_binding(monkeypatch):
    from credential_helpers import scripted_credential
    from vnflight.client import BridgeClient
    from vnflight.credentials import CredentialError
    original = scripted_credential("http://127.0.0.1:8385", 33)
    client = BridgeClient(original.binding.bridge_url, credential=original)
    client.cursor = 17
    def refused(**kwargs):
        raise CredentialError("No unique reservation")
    monkeypatch.setattr(mcp, "open_session", refused)
    with pytest.raises(CredentialError, match="No unique reservation"):
        mcp.switch_bridge_credential(client, "http://127.0.0.1:8386", "missing-session.json")
    assert client.credential == original
    assert client.slot_prefix == "/33"
    assert client.cursor == 17


@pytest.mark.parametrize(
    "marker_result, expected_error",
    [
        (False, "returned_false"),
        (RuntimeError("bridge unavailable"), "bridge unavailable"),
    ],
)
def test_mcp_run_server_traces_explicit_slot_mark_failures(
    monkeypatch,
    capsys,
    marker_result,
    expected_error,
):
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
                return fn

            return decorate

        def call_tool(self):
            def decorate(fn):
                return fn

            return decorate

        def create_initialization_options(self):
            return {}

        async def run(self, read_stream, write_stream, options):
            return None

    class FakeStdio:
        async def __aenter__(self):
            return object(), object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class FakeBridgeClient:
        def __init__(self, bridge_url, slot=None, token=None, credential=None):
            self.bridge_url = bridge_url
            self.slot_prefix = f"/{slot}" if slot is not None else ""

        def _get(self, *args, **kwargs):
            return 200, {'see_visuals': False}

        def on_binding_reset(self, callback):
            pass

        def mark_current_events_seen(self):
            if isinstance(marker_result, Exception):
                raise marker_result
            return marker_result

        def attach_to_running_slot(self, *, warn=None):
            try:
                marked = self.mark_current_events_seen()
            except Exception as exc:
                if warn:
                    warn(str(exc))
                return False
            if marked is False:
                if warn:
                    warn("returned_false")
                return False
            return True

    fake_anyio = types.ModuleType("anyio")
    fake_anyio.run = lambda fn: asyncio.run(fn())
    fake_anyio.to_thread = types.SimpleNamespace(run_sync=lambda fn: fn())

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
    monkeypatch.setattr(mcp, "BridgeClient", FakeBridgeClient)

    mcp.run_server(bridge_url="http://127.0.0.1:8385", slot="33")

    err = capsys.readouterr().err
    assert "mark_current_events_seen failed" in err
    assert expected_error in err


def test_mcp_main_accepts_slot_argument(monkeypatch):
    captured = {}

    def fake_run_server(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(mcp, "run_server", fake_run_server)

    rc = mcp.mcp_main([
        "--bridge", "http://127.0.0.1:8385",
        "--slot", "33",
    ])

    assert rc == 0
    assert captured["slot"] == "33"


def test_mcp_main_accepts_latest_slot_selector(monkeypatch):
    captured = {}

    def fake_run_server(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(mcp, "run_server", fake_run_server)

    rc = mcp.mcp_main([
        "--bridge", "http://127.0.0.1:8385",
        "--slot", "latest:owned_game",
    ])

    assert rc == 0
    assert captured["slot"] == "latest:owned_game"


def test_mcp_module_entry_refuses_credentials_like_the_cli(monkeypatch, capsys):
    """`python -m vnflight.mcp` (the module entry) once died with a traceback where `vnflight mcp` printed the refusal."""
    from vnflight.credentials import CredentialError

    def refused(**_kwargs):
        raise CredentialError("VNFLIGHT_TOKEN is retired; use a provisioned session")

    monkeypatch.setattr(mcp, "run_server", refused)

    assert mcp.mcp_main([]) == 1
    assert "MCP startup refused: VNFLIGHT_TOKEN is retired" in capsys.readouterr().err


def test_mcp_package_import_works_from_repo_root_when_src_is_first():
    code = f"""
import sys
sys.path.insert(0, {SRC!r})
from vnflight import mcp, save_scan
from vnflight.handlers import HandlerContext, handle_save_scan
assert 'save_scan' in {{tool['name'] for tool in mcp.select_tools({{'diagnostic'}})}}
assert save_scan.iter_save_files.__name__ == 'iter_save_files'
assert handle_save_scan(HandlerContext(client=object()), {{}})['error'].startswith('Missing')
"""

    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=10,
    )

    assert proc.returncode == 0, proc.stderr


class _FakeBridgeProc:
    pid = 4242

    def poll(self):
        return None

    def kill(self):  # pragma: no cover - only called when startup fails
        pass


class _FakeBridgeClient:
    def __init__(self, url, **kwargs):
        self.url = url

    def is_up(self):
        return True


def _capture_owned_bridge_cmd(monkeypatch, artifact, data_dir, admin_token="tok123"):
    """Inspect launch argv and environment at the real startup boundary."""
    from vnflight import lib, session_runtime, process_ownership
    captured = {}
    def fake_popen(cmd, **kwargs):
        captured.update(cmd=cmd, kwargs=kwargs)
        return _FakeBridgeProc()
    monkeypatch.setattr(lib, "_single_file_artifact", lambda: artifact)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(session_runtime.secrets, "token_urlsafe", lambda *a: admin_token)
    identity = {"pid": 4242, "created_at": 100, "executable": sys.executable}
    monkeypatch.setattr(process_ownership, "capture_spawned_process", lambda proc: dict(identity))
    monkeypatch.setattr(session_runtime, "read_owned_process", lambda pid: dict(identity))
    monkeypatch.setattr(session_runtime, "owned_process_state", lambda record:
                        "alive" if record == identity else "unknown")
    monkeypatch.setattr(process_ownership, "owned_process_state", lambda record:
                        "alive" if record == identity else "unknown")
    from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
    monkeypatch.setattr(session_runtime, "probe_bridge", lambda *a, **k: {
        "bridge_launch_id": captured["kwargs"]["env"]["VNFLIGHT_BRIDGE_LAUNCH_ID"],
        "bridge_pid": 4242, "shim_protocol_version": SHIM_PROTOCOL_VERSION})
    credential, record, process = session_runtime.start_session_bridge(
        "http://127.0.0.1:9999", data_dir, private=True)
    assert process.pid == 4242
    assert record == identity
    assert credential.token == admin_token
    assert captured["kwargs"]["env"]["VNFLIGHT_ADMIN_TOKEN"] == admin_token
    assert captured["kwargs"]["env"]["VNFLIGHT_KEEP_ALIVE"] == "1"
    assert not any(admin_token in argument for argument in captured["cmd"])
    return captured["cmd"]


def test_start_owned_bridge_package_mode_uses_bridge_module(monkeypatch, tmp_path):
    cmd = _capture_owned_bridge_cmd(
        monkeypatch,
        artifact=None,
        data_dir=tmp_path,
        admin_token="-leading-dash",
    )

    expected_exe = (
        sys._base_executable
        if (os.name == "nt" and sys.implementation.name == "cpython" and sys.prefix != sys.base_prefix)
        else sys.executable
    )
    assert cmd[0] == expected_exe
    assert cmd[1:3] == ["-m", "vnflight.bridge"]
    assert "--token=-leading-dash" not in cmd
    assert "--token" not in cmd


def test_start_owned_bridge_single_file_mode_reinvokes_artifact(
    monkeypatch, tmp_path
):
    """Flat deployment: the owned bridge must be spawned from the artifact.

    ``python -m vnflight.bridge`` has no package to import next to a
    standalone vnflight.py, so the MCP server's private bridge silently
    failed to start and the server fell back to the default port.  This
    is the same argv-self fix lib._launch_game already received.
    """
    artifact = tmp_path / "vnflight.py"
    artifact.write_text("# standalone build", encoding="utf-8")

    cmd = _capture_owned_bridge_cmd(
        monkeypatch,
        artifact=artifact,
        data_dir=tmp_path,
        admin_token="-leading-dash",
    )

    expected_exe = (
        sys._base_executable
        if (os.name == "nt" and sys.implementation.name == "cpython" and sys.prefix != sys.base_prefix)
        else sys.executable
    )
    assert cmd[:3] == [expected_exe, str(artifact), "bridge"]
    assert "--port" in cmd and "9999" in cmd
    assert "--token=-leading-dash" not in cmd
    assert "--token" not in cmd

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


@pytest.mark.parametrize('name,arguments,expected', [
    # SDK type validation is exercised by test_mcp_argument_contract; this
    # fixture calls the handler directly, so use its own spelling guard.
    # Refused before anything ran (the host refusal constructor).
    ('act', {'target': 'Leave', 'timeout': 1}, 'refused'),
    ('launch', {'game_id': 'disabled'}, 'refused'),
    ('set_format', {'format': 'json'}, 'applied'),
    ('set_format', {'format': 'invalid'}, 'refused'),  # an unknown format is refused
    ('set_format', {'anomalies': 'invalid'}, 'refused'),  # ran nothing
    ('state', {'format': 'json'}, 'failed'),
])
def test_mcp_local_and_caught_replies_use_the_public_outcome(monkeypatch, name, arguments, expected):
    def failure(*args):
        raise ValueError('read unavailable')
    captured = _capture_tool_arguments(monkeypatch, mcp, name, arguments,
        before_calls=[('set_format', {'format': 'json'})],
        on_dispatch=failure, return_capture=True)
    result = json.loads(captured['result'].content[0].text)
    assert result['action_outcome'] == expected
    # A bad argument or a disabled tool is an MCP tool error although it was
    # refused before anything ran.
    tool_error = result.get('reason') in {'invalid_argument', 'tool_not_enabled'}
    assert captured['result'].isError is (expected == 'failed' or tool_error)
    if name != 'state':
        assert 'name' not in captured  # Local refusal/configuration sent no game command.
    else:
        assert captured['name'] == 'state'
        assert 'read unavailable' in result['error']


@pytest.mark.parametrize('name,body,failed', [
    ('act', {'error': 'Interaction is disabled: Unavailable'}, False),
    ('back', {'type': 'command_result', 'command': 'back', 'success': False,
              'reason': 'call_screen', 'error': 'This called screen cannot be closed.'}, False),
    ('act', {'transaction_state': 'failed', 'success': False, 'reason': 'click_unverified',
             'execution_applied': False}, False),
    ('act', {'transaction_state': 'rejected', 'reason': 'binding_unproven',
             'error': 'Binding could not be verified.'}, False),
    ('act', {'transaction_state': 'accepted', 'outcome_confirmed': False,
             'presentation_lane_superseded': True}, False),
    ('act', {'_bridge_unreachable': True, 'outcome_unconfirmed': True}, True),
    ('act', {'reason': 'action_observation_failed', 'outcome_unconfirmed': True}, True),
    ('save', {'reason': 'transport_timeout_after_submission', 'acceptance_unknown': True}, True),
    ('wait', {'transaction': {'transaction_state': 'read_unavailable',
                              'reason': 'reservation_ended', 'http_status': 410}}, True),
    ('state', {'error': 'reservation_busy', 'http_status': 503, 'retryable': True}, True),
    ('act', {'reason': 'reservation_not_claimed', 'error': 'Reservation is missing.'}, True),
])
def test_mcp_error_flag_distinguishes_tool_failures_from_game_verdicts(monkeypatch, name, body, failed):
    from vnflight.action_outcome import action_outcome
    captured = _capture_tool_arguments(monkeypatch, mcp, name, {},
        before_calls=[('set_format', {'format': 'debug'})],
        on_dispatch=lambda *_: dict(body), return_capture=True)
    envelope = captured['result']
    result = json.loads(envelope.content[0].text)
    assert captured['name'] == name
    assert envelope.isError is failed
    assert result['action_outcome'] == action_outcome(body)
    for key, value in body.items():
        if not key.startswith('_'):
            assert result[key] == value
    assert not any(key.startswith('_') for key in result)


def test_mcp_save_scan_propagates_class_only_zip_warning(monkeypatch, tmp_path):
    import zipfile
    from test_save_scan import class_reference_pickle
    from vnflight.handlers import handle_tool

    path = tmp_path / 'synthetic.save'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('log', class_reference_pickle(monkeypatch, '_VNFRequestState', 4))
    captured = _capture_tool_arguments(monkeypatch, mcp, 'save_scan',
        {'path': str(tmp_path), 'format': 'json'}, capabilities='diagnostic',
        on_dispatch=handle_tool, return_capture=True)
    result = json.loads(captured['result'].content[0].text)
    assert result['count'] == result['possible_shim_coupled'] == result['current_vnflight'] == 1
    assert result['recursive'] is False
    assert result['results'][0]['risk'] == 'possible_shim_reference'
    assert result['results'][0]['matches'][0]['pattern'] == '_VNFRequestState'


@pytest.mark.parametrize("tool_name, arguments", [
    # load renders the screen it leads to as text by default; read its
    # structured refusal explicitly as JSON.
    ("load", {"names": "checkpoint", "format": "debug"}),
    ("command", {"name": "load", "args": {"names": "checkpoint"}, "format": "debug"}),
])
def test_mcp_load_unknown_selector_never_sends_latest_load(monkeypatch, tool_name, arguments):
    from vnflight.handlers import handle_tool
    monkeypatch.setattr(mcp.BridgeClient, '_get', lambda *a, **k: (200, {'see_visuals': False}))

    commands = []
    def forbidden_command(self, *args, **kwargs):
        commands.append((args, kwargs))
        raise AssertionError("Invalid selector reached load transport")
    monkeypatch.setattr(mcp.BridgeClient, "command", forbidden_command)
    captured = _capture_tool_arguments(
        monkeypatch, mcp, tool_name, arguments, capabilities="all",
        on_dispatch=handle_tool, return_capture=True,
    )
    result = json.loads(captured["result"].content[0].text)
    assert result["reason"] == "invalid_load_arguments"
    assert result["success"] is result["execution_applied"] is False
    assert "Nothing was loaded" in result["error"]
    assert "returned by save" in result["error"]
    assert commands == []


def test_mcp_bridge_connect_clears_old_overlay_through_dispatch(monkeypatch):
    original = mcp.HandlerContext
    contexts = []
    def seeded_context(*args, **kwargs):
        context = original(*args, **kwargs)
        context.overlay.text_snapshot = ["old terminal answer"]
        context.overlay.pending_deliveries = [{"text": "undelivered old answer"}]
        context.overlay.durable_receipts = {("old", "panel", 1): None}
        contexts.append(context)
        return context
    monkeypatch.setattr(mcp, "HandlerContext", seeded_context)
    monkeypatch.setattr(mcp.BridgeClient, "attach_to_running_slot", lambda *a, **k: True)
    monkeypatch.setattr(mcp.BridgeClient, "is_up", lambda self: True)
    result = _capture_tool_arguments(monkeypatch, mcp, "bridge_connect",
        {"url": "http://127.0.0.1:10", "session_file": "provisioned.json"}, capabilities="all",
        before_calls=[("set_format", {"format": "json"})])
    assert result.isError is False
    assert json.loads(result.content[0].text)["ok"]
    assert json.loads(result.content[0].text)["action_outcome"] == 'applied'
    assert len(contexts) == 1
    assert contexts[0].client.bridge_url == "http://127.0.0.1:10"
    assert contexts[0].overlay.text_snapshot == []
    assert contexts[0].overlay.pending_deliveries == []
    assert contexts[0].overlay.durable_receipts == {}


@pytest.mark.parametrize("read_error", [None, {"error": "fixture read unavailable"}])
def test_bridge_start_never_silently_stops_a_bound_game(monkeypatch, read_error):
    calls = []
    def state(client, **kwargs):
        client.state_error = read_error
        return dict(status="running", game_id="owned", transcript=["private text"])
    monkeypatch.setattr(mcp.BridgeClient, "state", state)
    monkeypatch.setattr(mcp, "stop_owned_games", lambda *a: calls.append("stop"))
    monkeypatch.setattr(mcp, "create_private_runtime", lambda *a: calls.append("spawn"))
    result = _capture_tool_arguments(monkeypatch, mcp, "bridge_connect",
                                    {"start": True}, capabilities="all",
                                    before_calls=[("set_format", {"format": "json"})])
    body = json.loads(result.content[0].text)
    assert body["ok"] is False
    assert body["reason"] == ("bridge_inventory_unavailable" if read_error
                              else "bridge_has_reservations")
    # A refusal (nothing was started), not a failure.
    assert body["action_outcome"] == "refused"
    assert not calls
    assert "private text" not in str(body)
    if not read_error:
        assert body["reservations"][0]["slot_id"] is not None
        assert body["reservations"][0]["game_id"] == "owned"
        assert body["reservations"][0]["status"] == "running"


@pytest.mark.parametrize("status", ["pending", "claimed", "ended", "cancelled", "expired"])
def test_bridge_start_checks_launcher_reservation_lifecycle(monkeypatch, status):
    from vnflight.credentials import Credential, CredentialBinding
    original = mcp.open_session
    calls = []
    def opened(**kwargs):
        runtime = original(**kwargs)
        runtime.document = dict(active_reservation=None, reservations={
            "owned": dict(slot_id=1, game_id="fixture", status=status)})
        runtime.credentials.launcher = Credential("launcher",
            CredentialBinding(runtime.binding.bridge_url, runtime.binding.bridge_launch_id), "fixture")
        runtime.refresh = lambda: runtime.document
        return runtime
    def spawn(*args):
        calls.append("spawn")
        raise RuntimeError("fixture reached authorized spawn")
    monkeypatch.setattr(mcp, "open_session", opened)
    monkeypatch.setattr(mcp, "create_private_runtime", spawn)
    result = _capture_tool_arguments(monkeypatch, mcp, "bridge_connect",
                                    {"start": True}, capabilities="all",
                                    before_calls=[("set_format", {"format": "json"})])
    body = json.loads(result.content[0].text)
    if status in ("pending", "claimed"):
        assert not calls and body["reason"] == "bridge_has_reservations"
    else:
        assert calls == ["spawn"] and body["error"] == (
            "Starting a new private bridge failed: fixture reached authorized spawn. "
            "Nothing was stopped: this server still uses its current bridge.")


def test_mcp_act_carries_the_result_deadline_like_wait(monkeypatch):
    """act settles on a deadline-bounded policy, so it must be told the deadline.

    Before this, only wait received ``_result_deadline``; act's settle loop
    fell back to a bare 60 s, which is why stalled overlay acts in a recorded
    session all returned at exactly 60.0 s.
    """
    act_args = _capture_tool_arguments(
        monkeypatch, mcp, "act", {"target": "1"})

    assert act_args["_result_deadline"] == act_args["_transport_deadline"]

    wait_args = _capture_tool_arguments(
        monkeypatch, mcp, "wait", {"timeout": 5})

    assert wait_args["_result_deadline"] == wait_args["_transport_deadline"]


@pytest.mark.parametrize('tool', ['state', 'recover_transport'])
def test_lazy_attach_runs_inside_the_presentation_lane(monkeypatch, tool):
    monkeypatch.setattr(mcp.BridgeClient, '_get', lambda *a, **k: (200, {'see_visuals': False}))
    original = mcp.HandlerContext
    attached = []
    def unbound_context(*args, **kwargs):
        ctx = original(*args, **kwargs)
        client = ctx.client
        credential = client.credential
        client.bind_credential(None)
        def refresh():
            assert ctx._presentation_call_lock.locked()
            attached.append('refresh')
        client.session_runtime.refresh = refresh
        client.session_runtime.client = lambda: types.SimpleNamespace(credential=credential)
        return ctx
    monkeypatch.setattr(mcp, 'HandlerContext', unbound_context)
    monkeypatch.setattr(mcp.BridgeClient, 'attach_to_running_slot', lambda *a, **k: attached.append('attach'))
    result = _capture_tool_arguments(monkeypatch, mcp, tool, {})
    assert isinstance(result, dict)
    assert attached == ['refresh', 'attach']


@pytest.mark.parametrize('path', ['slot', 'game', 'lazy', 'bridge_connect'])
def test_mcp_attachment_preserves_existing_playback_policy(monkeypatch, path):
    """Connecting to a paused game must neither rearm nor mutate its settings."""
    monkeypatch.setattr(mcp.BridgeClient, '_get', lambda *a, **k: (200, {'see_visuals': False}))
    attached, mutations = [], []
    monkeypatch.setattr(mcp.BridgeClient, 'attach_to_running_slot',
                        lambda *a, **k: attached.append(path))
    monkeypatch.setattr(mcp.BridgeClient, 'auto_select_slot', lambda *a, **k: True)
    monkeypatch.setattr(mcp.BridgeClient, 'is_up', lambda *a, **k: True)
    # Capture rather than raise: startup intentionally swallows attach errors,
    # so an exception alone would not detect a hidden mutation attempt.
    monkeypatch.setattr(mcp.BridgeClient, '_post',
                        lambda *a, **k: mutations.append(('post', a, k)))
    options = {'slot': '1'} if path == 'slot' else {'game': '1'} if path == 'game' else {}
    tool, args = 'state', {}
    if path == 'lazy':
        original = mcp.HandlerContext
        def unbound_context(*args, **kwargs):
            ctx = original(*args, **kwargs)
            client, credential = ctx.client, ctx.client.credential
            client.bind_credential(None)
            client.session_runtime.refresh = lambda: None
            client.session_runtime.client = lambda: types.SimpleNamespace(credential=credential)
            return ctx
        monkeypatch.setattr(mcp, 'HandlerContext', unbound_context)
    elif path == 'bridge_connect':
        tool = 'bridge_connect'
        args = {'url': 'http://127.0.0.1:10', 'session_file': 'provisioned.json'}
    captured = _capture_tool_arguments(monkeypatch, mcp, tool, args,
        capabilities='all', server_options=options, return_capture=True,
        before_calls=[('set_format', {'format': 'json'})])
    assert captured['result'].isError is False
    assert json.loads(captured['result'].content[0].text)['ok'] is True
    if tool == 'state':
        assert captured['name'] == tool
    assert attached == [path]
    assert mutations == []


@pytest.mark.parametrize('tool', ['launch', 'stop', 'recover_transport'])
def test_bound_or_lifecycle_dispatch_does_not_add_another_lane(monkeypatch, tool):
    def unexpected(*args, **kwargs):
        pytest.fail('Bound tools and lifecycle commands need no preliminary binding scope')
    monkeypatch.setattr(mcp, 'run_presentation_transition', unexpected)
    result = _capture_tool_arguments(monkeypatch, mcp, tool, {}, capabilities='all')
    assert isinstance(result, dict)


def test_game_bound_tool_without_a_game_is_refused_with_the_way_out():
    err = mcp.unbound_game_error("wait", "mystic_cafe", {"wait", "act"})
    assert err["reason"] == "no_game_bound"
    assert err["tool"] == "wait"
    assert "does not launch" in err["error"]
    from vnflight.lib import cli_command_hint
    assert f"{cli_command_hint()} launch mystic_cafe" in err["error"]
    assert "lifecycle" in err["error"]

    with_launch = mcp.unbound_game_error("state", None, {"state", "launch"})
    assert 'launch(game_id="<game>")' in with_launch["error"]
    assert "lifecycle" not in with_launch["error"]
    # A CLI launch starts the game on another bridge this server cannot see.
    assert f"{cli_command_hint()} launch" not in with_launch["error"]

    for tool in ("wait", "act", "state", "screenshot", "inspect", "command"):
        assert tool in mcp._TOOLS_NEEDING_A_GAME
    for tool in ("launch", "stop", "games", "bridge_connect", "set_format", "save_scan"):
        assert tool not in mcp._TOOLS_NEEDING_A_GAME


def test_owned_bridge_shutdown_stops_its_games_first(monkeypatch):
    from vnflight.handlers import HandlerContext
    calls = []
    runtime = types.SimpleNamespace(refresh=lambda: {"reservations": {
        "own-a": {"status": "claimed", "process": {}},
        "own-b": {"status": "claimed", "process": {}},
        "ended": {"status": "ended"},
    }})
    client = types.SimpleNamespace(session_runtime=runtime)
    def stop(owner, identity, *, warnings, **kw):
        calls.append((owner, identity))
        if identity == 'own-b':
            warnings.append('Owned install cleanup is still pending.')
    monkeypatch.setattr(mcp, "stop_reservation", stop)
    result = mcp.stop_owned_games(HandlerContext(client=client))
    assert result == [{"ok": True}, {"ok": True, 'warnings': ['Owned install cleanup is still pending.']}]
    assert calls == [(runtime, "own-a"), (runtime, "own-b")]
    assert mcp.stop_owned_games(None)["ok"] is False


def test_mcp_server_info_reports_the_package_version():
    """serverInfo.version used to be the mcp library's version (1.26.0),
    not vnflight's."""
    from vnflight import __version__

    info = mcp.mcp_server_info()
    assert info == {"name": "vnflight", "version": __version__}

    lowlevel = pytest.importorskip("mcp.server.lowlevel")
    options = lowlevel.Server(**info).create_initialization_options()
    assert options.server_name == "vnflight"
    assert options.server_version == __version__


@pytest.mark.parametrize("name", ["VNFLIGHT_LAUNCHER_TOKEN", "VNFLIGHT_SLOT_CAPABILITY"])
def test_private_bootstrap_refuses_unbound_environment_secret(monkeypatch, name):
    from vnflight import mcp as server
    from vnflight.credentials import CredentialError
    monkeypatch.delenv("VNFLIGHT_SESSION_ENVELOPE", raising=False)
    monkeypatch.delenv("VNFLIGHT_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("VNFLIGHT_TOKEN", raising=False)
    monkeypatch.setenv(name, "unbound-secret")
    monkeypatch.setattr(server, "create_private_runtime", lambda *a: pytest.fail("Invalid input bootstrapped a bridge"))
    with pytest.raises(CredentialError, match="bound --session-file"):
        server.run_server()


def test_standalone_mcp_rejects_bad_options_before_runtime(monkeypatch, capsys):
    import pytest
    from vnflight import mcp
    monkeypatch.setattr(mcp, "create_private_runtime", lambda *a: pytest.fail("started bridge"))
    with pytest.raises(SystemExit) as exc:
        mcp.mcp_main(["--to=sample-value"])
    assert exc.value.code == 2 and "sample-value" not in capsys.readouterr().err
    pytest.importorskip("mcp")
    with pytest.raises(SystemExit) as exc:
        mcp.mcp_main(["--tools=no_such_tool"])
    assert exc.value.code == 2
