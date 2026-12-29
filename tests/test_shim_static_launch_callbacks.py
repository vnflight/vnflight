"""Static shim contract checks: launch configuration, screenshot lane, scraping, and callbacks."""

from __future__ import annotations
import ast
import json
import re
import textwrap
import types
import pytest
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION
from shim_loader import (
    exec_shim_nodes, function_node, install_fixture_menu_owner, load_shim_functions,
    parse_shim_python,
)
import test_shim_static
from test_shim_static import (
    _FakeCharacter, _FakeClock, _FakeSayNode, _RecordingClient, _character_callback_env,
    _kit_scrape, _launch_file_namespace, _nvl_occurrence_env, _panel_text_helpers,
    _screenshot_namespace, _screenshot_player, _set_launch_env, _turbo_namespace,
    _write_launch_json, assigned_names, global_names,
)


def test_game_state_choices_follow_visible_transformed_choice_actions():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    fn = function_node(parse_shim_python(), "_vnf_prepare_action_surface")

    assert "_visible_choice_actions" in assigned_names(fn)
    assert "_had_choice_context" in assigned_names(fn)
    assert (
        'if _ea.get("source") == "choice" and not _ea.get("hidden")'
        in source
    )
    assert '"choice_value_index"' in source
    assert "_choice_dicts = [" in source
    assert "if _choice_dicts or _had_choice_context:" in source


def test_modal_game_menu_masks_underlying_story_choices():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    function_node(parse_shim_python(), "_vnf_push_game_state")

    assert "_story_choices_masked = _vnf_story_choice_coverage(modal_screens, overlay_active)" in source
    assert "strict=True, require_menu_owner=True" in source
    assert "not _story_choices_masked" in source
    assert '_tag == "menu"' in source
    assert 'scr_data.get("modal") or _implicit_game_menu' in source
    assert "_vnf_is_generic_game_menu_showing()" in source
    assert "_generic_game_menu_active" in source
    assert '"menu" if _generic_game_menu_active' in source

    scrape_start = source.index("def _vnf_scrape_visible_screens")
    scrape_body = source[scrape_start:]
    assert (
        "_generic_game_menu_active = bool(\n"
        "            _vnf_is_generic_game_menu_showing())"
        in scrape_body
    )
    assert '"menu" in _showing_tags and not _at_mm' not in scrape_body


def test_generic_game_menu_blocks_advance_and_reports_menu_context():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")

    periodic = source[
        source.index("    def _vnf_periodic_auto_advance"):
        source.index("    # Do NOT enable auto-advance", source.index(
            "    def _vnf_periodic_auto_advance"))
    ]
    block_reason = source[
        source.index("    def _vnf_story_advance_block_reason"):
        source.index("    def _vnf_detect_context")
    ]
    context = source[
        source.index("    def _vnf_detect_context"):
        source.index("    # -------------------------------------------------------------------------",
                     source.index("    def _vnf_detect_context"))
    ]

    assert "_vnf_interaction_owner()" in periodic
    assert "_vnf_interaction_owner()" in block_reason
    assert "generic_menu = _vnf_is_generic_game_menu_showing()" in context
    assert 'current_screen = "menu"' in context


def test_generic_game_menu_focus_fallback_ignores_underlying_buttons():
    helper_names = (
        "_vnf_needs_focus_button_fallback",
        "_vnf_focus_fallback_existing_widgets",
        "_vnf_is_generic_menu_focus_screen",
        "_vnf_action_transform_modal_filter",
    )
    namespace = load_shim_functions(*helper_names)

    underlying = {"label": "HUD", "screen": "quick_menu"}
    assert namespace["_vnf_needs_focus_button_fallback"](
        [underlying], True
    )
    assert namespace["_vnf_focus_fallback_existing_widgets"](
        [underlying]
    ) == set()

    focused_menu = {"label": "Preferences", "screen": "menu"}
    assert not namespace["_vnf_needs_focus_button_fallback"](
        [underlying, focused_menu], False
    )
    assert namespace["_vnf_needs_focus_button_fallback"](
        [underlying, focused_menu], True
    )
    focus_owned = namespace["_vnf_is_generic_menu_focus_screen"]
    assert focus_owned("menu")
    assert focus_owned("preferences")
    assert not focus_owned("quick_menu")
    assert not focus_owned(None)
    from test_modal_reachability import engine
    actual = engine()
    hud = actual.add('quick_menu', label='HUD')
    menu = actual.add('menu', modal=True, label='Preferences')
    filtered = actual.ns["_vnf_action_transform_modal_filter"](
        [
            {"source": "button", "screen": "quick_menu", "label": "HUD", "_displayable": hud.child},
            {
                "source": "button",
                "screen": "menu",
                "label": "Preferences",
                "_displayable": menu.child,
            },
        ],
        {"has_modal": True, "modal_screens": ["menu"]},
    )
    assert [item["label"] for item in filtered] == ["Preferences"]


def test_game_state_carries_source_stat_sample_time():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    function_node(parse_shim_python(), "_vnf_push_game_state")

    assert '_gs["_stats_ts"] = _stats_ts' in source
    assert "_scrape_inv, _scrape_stats, _vnf_time.time()" in source


def test_screen_content_carries_overlay_rows_by_contributor():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")

    assert '_ov_texts_by_screen[_ov_tag] = list(_osd_texts)' in source
    assert 'ev["overlay_texts_by_screen"] = _ov_texts_by_screen' in source
    assert source.index("_ov_screens.append(_ov_tag)") < source.index(
        "if _osd_texts:")
    assert "if _ov_screens:" in source
    assert 'scr_data["_screen_instance"] = (_vnf_overlay_instance_generation(tag, scr)' in source
    assert "_vnf_overlay_instance_generation(tag, scr)" in source
    assert "_vnf_overlay_instance_serial += 1" in source
    assert "def _vnf_reset_overlay_instance_generations():" in source
    assert source.count("_vnf_reset_overlay_instance_generations()") >= 4
    assert '"instance:" + _vnf_text(' in source


def test_screen_scrape_publishes_registry_wide_retained_overlay_tags():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")

    assignment = "_ov_retained = _vnf_bi_sorted(_vnf_retained_overlay_screens)"
    publication = 'ev["overlay_retained_screens"] = _ov_retained'
    assert assignment in source
    assert publication in source
    assert source.index(assignment) < source.index("for _osd in per_screen:")
    assert source.index(publication) > source.index("if _ov_screens:")


def test_menu_action_transforms_rebuild_visible_choice_value_map():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    function_node(parse_shim_python(), "_vnf_make_menu_wrapper")

    assert "_visible_choices = []" in source
    assert "_visible_value_map = {}" in source
    assert "_visible_choice_labels = []" in source
    assert "_vm_idx = len(_visible_value_map) + 1" in source
    assert 'a["choice_value_index"] = _vm_idx' in source
    assert "_visible_value_map[_vm_idx] = value_map[_old_vm_idx]" in source
    assert "choices = _visible_choices" in source
    assert "value_map = _visible_value_map" in source
    assert "choice_labels = _visible_choice_labels" in source
    assert "_menu_interactions = _vnf_build_interactions(_at_actions)" in source
    assert "_remapped_aug_pre_sets[_vm_idx]" in source
    assert "_remapped_aug_pre_resolve[_vm_idx]" in source


def test_resync_restores_local_choice_state_when_bridge_pending_matches():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")

    assert 'message="Already in sync"' in source
    assert 'message="Restored local choice state"' in source
    assert '_event["nonce"] = _nonce' in source
    assert '_vnf_request.request_id == ctx["req_id"]' in source
    assert "_vnf_request.value_map" in source
    assert 'ctx["req_id"], ctx["value_map"], choices=ctx["choices"]' in source
    assert '_resync_kwargs["reissued_from_request_id"] = ctx["req_id"]' in source
    assert '_resync_kwargs["logical_request_id"] = (' in source
    assert '_resync_kwargs["reissue_root_request_id"] = _resync_kwargs["logical_request_id"]' in source
    assert 'ctx["reissue_root_request_id"] = _resync_kwargs[' in source
    assert "alias_map.setdefault(" in source
    assert "raw_button_refs" not in source


def test_resync_cancels_deferred_activation_before_restoring_choice_state():
    class FakeClient:
        def __init__(self):
            self.events = []

        def _get(self, _path):
            return {"pending": {"id": "request-1"}}

        def push_event(self, event):
            self.events.append(event)

    client = FakeClient()
    deferred = [(123.0, lambda: None)]
    activated = []
    context = [{
        "req_id": "request-1",
        "value_map": {1: "choice-value"},
        "choices": [{"index": 1, "label": "Continue"}],
        "req_kwargs": {},
    }]
    namespace = load_shim_functions(
        "_vnf_cmd_resync",
        namespace={
            "_vnf_current_menu_context": context,
            "_vnf_deferred_choice": deferred,
            "_vnf_pending_vis_check": [None],
            "_vnf_periodic_vis_check": lambda: None,
            "_vnf_client": client,
            "_vnf_request": types.SimpleNamespace(
                request_id=None, value_map=None),
            "_vnf_set_active_choice_request": lambda *args, **kwargs: (
                activated.append((args, kwargs))),
            "vnf_player": types.SimpleNamespace(allow_user_override=True),
            "_vnf_log": lambda _message: None,
        },
    )

    install_fixture_menu_owner(namespace)
    namespace["_vnf_cmd_resync"]("resync", {"nonce": "nonce-1"})

    assert deferred == [None]
    assert activated == [((
        "request-1",
        {1: "choice-value"},
    ), {
        "choices": [{"index": 1, "label": "Continue"}],
        "external_mode": False,
    })]
    assert client.events == [{
        "type": "command_result",
        "command": "resync",
        "success": True,
        "message": "Restored local choice state",
        "nonce": "nonce-1",
    }]


def test_resync_settles_visibility_filter_before_activating_choice():
    class FakeClient:
        def __init__(self):
            self.events = []

        def _get(self, _path):
            return {"pending": {"id": "request-2"}}

        def push_event(self, event):
            self.events.append(event)

    client = FakeClient()
    deferred = [(123.0, lambda: None)]
    pending_vis = [{"req_id": "request-1"}]
    context = [{
        "req_id": "request-1",
        "value_map": {1: "old-value"},
        "choices": [{"index": 1, "label": "Old"}],
        "req_kwargs": {},
    }]

    def settle_visibility():
        pending_vis[0] = None
        context[0] = {
            "req_id": "request-2",
            "value_map": {1: "visible-value"},
            "choices": [{"index": 1, "label": "Visible"}],
            "req_kwargs": {},
            "native_input": context[0]["native_input"],
        }

    activated = []
    namespace = load_shim_functions(
        "_vnf_cmd_resync",
        namespace={
            "_vnf_current_menu_context": context,
            "_vnf_deferred_choice": deferred,
            "_vnf_pending_vis_check": pending_vis,
            "_vnf_periodic_vis_check": settle_visibility,
            "_vnf_client": client,
            "_vnf_request": types.SimpleNamespace(
                request_id=None, value_map=None),
            "_vnf_set_active_choice_request": lambda *args, **kwargs: (
                activated.append((args, kwargs))),
            "vnf_player": types.SimpleNamespace(allow_user_override=True),
            "_vnf_log": lambda _message: None,
        },
    )

    install_fixture_menu_owner(namespace)
    namespace["_vnf_cmd_resync"]("resync", {"nonce": "nonce-2"})

    assert pending_vis == [None]
    assert deferred == [None]
    assert activated[0][0] == ("request-2", {1: "visible-value"})
    assert activated[0][1]["choices"] == [
        {"index": 1, "label": "Visible"},
    ]


def test_visibility_filter_rebases_saved_menu_context_with_replacement():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    start = source.index("    def _vnf_periodic_vis_check():")
    end = source.index(
        '    _vnf_register_engine_callback("periodic_callbacks",', start)
    vis_check = source[start:end]

    assert (
        'and _menu_ctx.get("req_id") == _old_rid' in vis_check
    )
    for assignment in (
        '_vnf_menu_adopt_request(_menu_ctx, _new_rid)',
        '_menu_ctx["req_kwargs"] = _VNF_NATIVE_DICT_TYPE(_new_kw)',
        '_menu_ctx["value_map"] = _VNF_NATIVE_DICT_TYPE(new_value_map)',
        '_menu_ctx["choices"] = _VNF_NATIVE_LIST_TYPE(new_choices)',
    ):
        assert assignment in vis_check


@pytest.mark.parametrize("outcome", ["return", "exception", "control_flow"])
def test_menu_context_clears_after_menu_returns(outcome):
    from test_autoskip_handover import EngineSignal, pipeline

    p = pipeline()
    p.ns["vnf_player"].auto_skip_single_choice = False
    failure = RuntimeError("owned native failure") if outcome == "exception" else EngineSignal()

    def native(items):
        assert p.ns["_vnf_current_menu_context"][0] is not None
        assert p.ns["_vnf_request"].request_id == "request-1"
        p.ns["_vnf_deferred_choice"][0] = object()
        p.ns["_vnf_pending_vis_check"][0] = object()
        if outcome != "return":
            raise failure
        return 0

    if outcome == "return":
        assert p.run(native) == 0
    else:
        with pytest.raises(type(failure)) as caught:
            p.run(native)
        assert caught.value is failure
    for name in ("_vnf_deferred_choice", "_vnf_pending_vis_check", "_vnf_current_menu_context"):
        assert p.ns[name][0] is None
    assert p.ns["_vnf_request"].request_id is None


def test_menu_wrapper_notifies_bridge_when_choice_resolves():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")

    assert 'type="choice_resolved"' in source
    assert "request_id=_wrapper_req[0]" in source
    assert "resolved_by=resolved_by" in source
    assert "_vnf_client.push_event_sync" in source


def test_focus_list_fallback_uses_clicked_actions():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")

    assert "_focus_fallback_full = _vnf_needs_focus_button_fallback(" in source
    assert 'getattr(_w, "clicked", None)' in source
    assert 'getattr(f.widget, "clicked", None)' in source
    assert '"menu" if _generic_game_menu_active' in source
    assert 'else "_focus_list"' in source
    # Identity-based supplementation replaced the old menu-label filter.
    # Exercise the actual scraper/public projection with clicked-only input.
    from test_focus_widget_supplement import focused_menu, Button, Return
    widget = Button('[Continue]', None)
    widget.clicked = Return('owned')
    fixture, rows, public = focused_menu([], [widget, widget])
    assert len(rows) == 1
    assert [row['number'] for row in public['controls']] == [1]
    selected = public['controls'][0]
    assert selected['label'] == '[Continue]'
    raw = fixture.ns['_vnf_runtime']._vnf_interaction_raw_refs[selected['id']]
    assert raw[0] is widget and raw[1] is widget.clicked


def test_input_prompt_transform_runs_before_pending_request():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    module = parse_shim_python()

    assert "self.input_prompt_transform = None" in source
    assert "def _vnf_transform_input_prompt" in source

    input_draw = function_node(module, "_vnf_input_after_draw")
    draw_source = ast.unparse(input_draw)
    assert draw_source.index("_vnf_transform_input_prompt(") < draw_source.index("scope.publish(")

    # Masked prompt transformation and publication order are exercised by
    # test_masked_native_input_returns_to_game_without_public_values.
    assert "_vnf_native_prompt_text(root, scope.input_prompt)" in draw_source


def test_input_prompt_transform_logs_unprintable_exception_safely():
    class UnprintableError(Exception):
        def __str__(self):
            raise UnicodeEncodeError("ascii", "\u0110", 0, 1, "non-ascii")

    def fail(_prompt):
        raise UnprintableError()

    logs = []
    ns = load_shim_functions(
        "_vnf_transform_input_prompt",
        namespace={
            "vnf_player": types.SimpleNamespace(
                input_prompt_transform=fail),
            "_vnf_log": logs.append,
        },
    )

    assert ns["_vnf_transform_input_prompt"]("Prompt") == "Prompt"
    assert logs == [
        "Adapter input_prompt 'fail' failed: UnprintableError",
        "input_prompt_transform error: unknown prompt transform failure"
    ]


def test_auto_advancing_projection_does_not_reexecute_entry_predicates():
    projection = function_node(parse_shim_python(), "_vnf_tag_autoskip_interaction")
    calls = {node.func.id for node in ast.walk(projection)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
    assert not calls.intersection({"_vnf_is_autoskip_loop", "_vnf_auto_skip_predicate_allows",
                                   "_vnf_refresh_transform_pause_reasons"})


def test_context_end_detection_tracks_gameplay_seen():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    fn = function_node(parse_shim_python(), "_vnf_detect_context")

    assert "_vnf_gameplay_seen" in source
    assert "_vnf_gameplay_seen" not in global_names(fn)
    # The first context sample alone cannot prove a return from gameplay.
    assert ('context == "in_game" and prev_context is not None '
            'and not getattr(renpy.store, "main_menu", False) '
            'and not _vnf_in_engine_startup() and not _vnf_in_replay()') in " ".join(source.split())
    # Rule D2: leaving gameplay for the main-menu context ends the run once,
    # whatever is drawn there (custom titles may draw neither screen).
    assert ('context == "main_menu" and prev_context != "main_menu" '
            'and _vnf_runtime._vnf_gameplay_seen and not _vnf_in_replay()') in " ".join(source.split())


def test_shim_launch_file_fresh_wins_over_env(tmp_path, monkeypatch):
    """A fresh launch file is this-launch intent: warm Steam can carry
    stale env, so the file overrides all three values."""
    import time as time_mod

    _set_launch_env(monkeypatch, "http://127.0.0.1:7777", "env-token", "env-slot")
    _write_launch_json(tmp_path, {
        "bridge_url": "http://127.0.0.1:9611",
        "shim_token": "file-token",
        "save_slot": "file-slot",
        "written_at": time_mod.time(),
    })

    namespace, _ = _launch_file_namespace(tmp_path)
    cfg = namespace["VNFPlayerConfig"]()

    assert cfg.bridge_url == "http://127.0.0.1:9611"
    assert cfg.shim_token == "file-token"
    assert cfg.save_slot == "file-slot"


def test_shim_pointer_setting_uses_env_and_fresh_launch_file(
    tmp_path, monkeypatch
):
    import time as time_mod

    monkeypatch.setenv("VNFLIGHT_ENABLED", "1")
    monkeypatch.setenv("VNFLIGHT_MOVE_HOST_POINTER", "0")
    namespace, _ = _launch_file_namespace(tmp_path)
    assert namespace["VNFPlayerConfig"]().move_host_pointer is False

    _write_launch_json(tmp_path, {
        "bridge_url": "http://127.0.0.1:9611",
        "move_host_pointer": True,
        "written_at": time_mod.time(),
    })
    namespace, _ = _launch_file_namespace(tmp_path)
    assert namespace["VNFPlayerConfig"]().move_host_pointer is True


def test_shim_launch_file_fresh_without_token_clears_stale_env_token(
    tmp_path, monkeypatch
):
    """A fresh file WITHOUT shim_token/save_slot means THIS launch is
    tokenless — leftover env credentials from an earlier launch must not
    leak in."""
    import time as time_mod

    _set_launch_env(monkeypatch, "http://127.0.0.1:7777", "env-token", "env-slot")
    _write_launch_json(tmp_path, {
        "bridge_url": "http://127.0.0.1:8385",
        "written_at": time_mod.time(),
    })

    namespace, _ = _launch_file_namespace(tmp_path)
    cfg = namespace["VNFPlayerConfig"]()

    assert cfg.bridge_url == "http://127.0.0.1:8385"
    assert cfg.shim_token is None
    assert cfg.save_slot == ""


def test_shim_launch_file_stale_falls_back_to_env(tmp_path, monkeypatch):
    import time as time_mod

    _set_launch_env(monkeypatch, "http://127.0.0.1:7777", "env-token", "env-slot")
    _write_launch_json(tmp_path, {
        "bridge_url": "http://127.0.0.1:9611",
        "shim_token": "file-token",
        "save_slot": "file-slot",
        "written_at": time_mod.time() - 3600,  # > default 900s window
    })

    namespace, _ = _launch_file_namespace(tmp_path)
    cfg = namespace["VNFPlayerConfig"]()

    assert cfg.bridge_url == "http://127.0.0.1:7777"
    assert cfg.shim_token == "env-token"
    assert cfg.save_slot == "env-slot"
    assert namespace["_vnf_runtime"]._vnf_launch_file_note  # one deferred log line


def test_shim_launch_file_ignores_embedded_ttl(tmp_path, monkeypatch):
    import time as time_mod

    _set_launch_env(monkeypatch, "http://127.0.0.1:7777", "env-token", "env-slot")
    _write_launch_json(tmp_path, {
        "bridge_url": "http://127.0.0.1:9611",
        "written_at": time_mod.time() - 3600,
        "ttl": 10 ** 9,  # a planted file cannot extend its own lifetime
    })

    namespace, _ = _launch_file_namespace(tmp_path)
    cfg = namespace["VNFPlayerConfig"]()

    assert cfg.bridge_url == "http://127.0.0.1:7777"


def test_shim_launch_file_malformed_or_absent_is_safe(tmp_path, monkeypatch):
    """Malformed/unreadable/missing files must never break config init —
    fall through to env."""
    _set_launch_env(monkeypatch, "http://127.0.0.1:7777", "env-token", "env-slot")

    # 1. No file at all.
    namespace, _ = _launch_file_namespace(tmp_path)
    cfg = namespace["VNFPlayerConfig"]()
    assert cfg.bridge_url == "http://127.0.0.1:7777"
    assert cfg.shim_token == "env-token"
    assert cfg.save_slot == "env-slot"

    # 2. Garbage bytes.
    (tmp_path / "vnflight_launch.json").write_bytes(b"{not json \xff\xfe")
    namespace, _ = _launch_file_namespace(tmp_path)
    cfg = namespace["VNFPlayerConfig"]()
    assert cfg.bridge_url == "http://127.0.0.1:7777"
    assert namespace["_vnf_runtime"]._vnf_launch_file_note

    # 3. Valid JSON, wrong shape.
    (tmp_path / "vnflight_launch.json").write_text("[1, 2]", encoding="utf-8")
    namespace, _ = _launch_file_namespace(tmp_path)
    cfg = namespace["VNFPlayerConfig"]()
    assert cfg.bridge_url == "http://127.0.0.1:7777"

    # 4. Bogus written_at.
    _write_launch_json(tmp_path, {
        "bridge_url": "http://127.0.0.1:9611",
        "written_at": "not-a-number",
    })
    namespace, _ = _launch_file_namespace(tmp_path)
    cfg = namespace["VNFPlayerConfig"]()
    assert cfg.bridge_url == "http://127.0.0.1:7777"

    # 5. Missing gamedir (renpy.config without gamedir) — reader no-ops.
    import types

    namespace, _ = _launch_file_namespace(tmp_path)
    namespace["renpy"] = types.SimpleNamespace(config=types.SimpleNamespace())
    assert namespace["_vnf_read_launch_file"]() is None


def test_shim_launch_file_claimed_by_other_pid_is_rejected(tmp_path, monkeypatch):
    """Claim protocol: a file another live process already adopted belongs
    to that launch.  Two same-game launches must not share one bridge."""
    import os as os_mod
    import time as time_mod

    _set_launch_env(monkeypatch, "http://127.0.0.1:7777", "env-token", "env-slot")
    _write_launch_json(tmp_path, {
        "bridge_url": "http://127.0.0.1:9611",
        "shim_token": "file-token",
        "written_at": time_mod.time(),
        "claimed_by": os_mod.getpid() + 12345,
        "claimed_at": time_mod.time(),
    })

    namespace, _ = _launch_file_namespace(tmp_path)
    assert namespace["_vnf_read_launch_file"]() is None
    assert "claimed by pid" in namespace["_vnf_runtime"]._vnf_launch_file_note

    cfg = namespace["VNFPlayerConfig"]()
    assert cfg.bridge_url == "http://127.0.0.1:7777"
    assert cfg.shim_token == "env-token"


@pytest.mark.parametrize("age", [0, 3600])
def test_shim_launch_file_own_claim_is_accepted(tmp_path, monkeypatch, age):
    """Our OWN claim must still read: utter_restart re-runs init and
    re-reads the same file."""
    import os as os_mod
    import time as time_mod

    _set_launch_env(monkeypatch, "http://127.0.0.1:7777", "env-token", "env-slot")
    path = _write_launch_json(tmp_path, {
        "bridge_url": "http://127.0.0.1:9611",
        "shim_token": "file-token",
        "written_at": time_mod.time(),
        "launch_id": "this-process-launch",
        "claimed_by": os_mod.getpid(),
        "claimed_at": time_mod.time(),
    })

    namespace, _ = _launch_file_namespace(tmp_path)
    assert namespace["_vnf_claim_launch_file"](json.loads(path.read_text(encoding="utf-8")))
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["written_at"] -= age
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert namespace["_vnf_read_launch_file"]() is not None

    cfg = namespace["VNFPlayerConfig"]()
    assert cfg.bridge_url == "http://127.0.0.1:9611"
    assert cfg.shim_token == "file-token"
    # Already ours: no pointless rewrite, claimed_at is left alone.
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["claimed_by"] == os_mod.getpid()


def test_registration_receipt_preserves_claim_and_token(tmp_path):
    import types

    module = parse_shim_python()
    receipt_node = next(
        node for node in module.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_vnf_record_launch_registration"
    )
    launch = {
        "launch_id": "launch-1",
        "bridge_url": "http://127.0.0.1:8385",
        "shim_token": "secret-token",
        "written_at": 100.0,
        "claimed_by": 1234,
        "claimed_at": 101.0,
    }
    target = _write_launch_json(tmp_path, launch)
    namespace = {
        "_VNF_LAUNCH_FILE_NAME": target.name,
        "_VNF_LAUNCH_RECEIPT_PREFIX": "vnflight_registration_",
        "_VNFLIGHT_SHIM_PROTOCOL_VERSION": SHIM_PROTOCOL_VERSION,
        "json": json,
        "os": __import__("os"),
        "renpy": types.SimpleNamespace(
            config=types.SimpleNamespace(gamedir=str(tmp_path)),
        ),
        "time": __import__("time"),
        "basestring": str,
    }
    safe_id_node = next(node for node in module.body if isinstance(node, ast.FunctionDef)
                        and node.name == "_vnf_safe_launch_id")
    exec_shim_nodes([safe_id_node, receipt_node], namespace)

    assert namespace["_vnf_record_launch_registration"](
        launch, "assigned", slot_id=7,
    ) is True
    assert json.loads(target.read_text(encoding="utf-8")) == launch
    receipt_path = tmp_path / "vnflight_registration_launch-1.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["launch_id"] == "launch-1"
    assert receipt["status"] == "assigned"
    assert receipt["slot_id"] == 7
    assert "shim_token" not in receipt


def test_shim_claims_launch_file_on_adoption(tmp_path, monkeypatch):
    """Adopting a file stamps our pid into it (that is what the launcher
    waits for), preserving the launcher's payload and written_at."""
    import os as os_mod
    import time as time_mod

    _set_launch_env(monkeypatch, "http://127.0.0.1:7777", "env-token", "env-slot")
    written_at = time_mod.time()
    path = _write_launch_json(tmp_path, {
        "bridge_url": "http://127.0.0.1:9611",
        "shim_token": "file-token",
        "save_slot": "file-slot",
        "written_at": written_at,
    })

    namespace, _ = _launch_file_namespace(tmp_path)
    cfg = namespace["VNFPlayerConfig"]()
    assert cfg.bridge_url == "http://127.0.0.1:9611"

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["claimed_by"] == os_mod.getpid()
    assert data["claimed_at"] >= written_at
    # Payload survives untouched -- written_at especially: it is the
    # launcher's freshness stamp, not ours to refresh.
    assert data["bridge_url"] == "http://127.0.0.1:9611"
    assert data["shim_token"] == "file-token"
    assert data["save_slot"] == "file-slot"
    assert data["written_at"] == written_at
    # Atomic-ish: tmp file renamed into place, nothing left behind.
    assert [p.name for p in tmp_path.iterdir()] == ["vnflight_launch.json"]


def test_shim_claim_launch_file_never_raises(tmp_path, monkeypatch):
    """A lost claim costs serialization, not the launch -- every failure
    path returns False quietly."""
    import time as time_mod

    _set_launch_env(monkeypatch, "http://127.0.0.1:7777", "env-token", "env-slot")
    namespace, _ = _launch_file_namespace(tmp_path)
    claim = namespace["_vnf_claim_launch_file"]
    payload = {"bridge_url": "http://127.0.0.1:9611", "written_at": time_mod.time()}

    # Unwritable/nonexistent directory.
    assert claim(payload, str(tmp_path / "no-such-dir")) is False
    assert namespace["_vnf_runtime"]._vnf_launch_file_note
    # No gamedir at all.
    assert claim(payload, "") is False
    # Payload that isn't a mapping.
    assert claim(["not", "a", "dict"], str(tmp_path)) is False
    # Nothing was created by the failures.
    assert list(tmp_path.iterdir()) == []


def test_shim_launch_file_slice_is_py2_compatible(tmp_path):
    """The shim runs on Ren'Py 6/7 (Python 2): the launch-file code must
    not use f-strings or other Py3-only constructs."""
    _, sliced = _launch_file_namespace(tmp_path)
    tree = ast.parse(sliced)
    fstrings = [n for n in ast.walk(tree) if isinstance(n, ast.JoinedStr)]
    assert fstrings == [], "launch-file slice must not use f-strings (Py2)"
    # Guarded byte handling: file read in binary + explicit decode, no
    # Py3-only open(encoding=...) in the reader.
    assert 'open(path, "rb")' in sliced
    assert 'raw.decode("utf-8")' in sliced


def test_explicit_screenshot_identity_survives_newer_automatic_frame():
    clock, client = _FakeClock(), _RecordingClient()
    import base64
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLbtAAAAABJRU5ErkJggg==")
    frames = iter([png + b"requested", png + b"newer"])
    ns, _ = _screenshot_namespace(clock, client, _screenshot_player(), lambda: next(frames))
    assert ns["_vnf_capture_screenshot"](force=True, capture_id="request") is True
    clock.now += 10
    ns["_vnf_capture_screenshot"]()
    from vnflight.bridge import GameState

    manual, automatic = client.pushes
    assert manual["capture_id"] == "request"
    assert automatic.get("capture_id") is None
    # Delayed or missing manual upload. The automatic image is available,
    # but must not be identified as the one the agent requested.
    state = GameState()
    state.push_event(automatic.copy())
    assert state.get_screenshot_snapshot("request")["capture_id"] is None
    state.push_event(manual.copy())
    state.push_event(automatic.copy())
    assert state.get_screenshot_snapshot("request") == {
        "screenshot": manual["image"], "capture_id": "request"}
    assert state.get_screenshot_snapshot()["screenshot"] == automatic["image"]


def test_selected_menu_refusal_excludes_toggles_and_composite_actions():
    ns = load_shim_functions("_vnf_already_selected_menu")
    selected = type("ShowMenu", (), {"get_selected": lambda self: True})()
    other = type("ShowMenu", (), {"get_selected": lambda self: False})()
    toggle = type("ToggleField", (), {"get_selected": lambda self: True})()
    check = ns["_vnf_already_selected_menu"]
    assert check(selected)
    assert check([selected])
    assert not check(other)
    assert not check(toggle)
    assert not check([selected, toggle])
    # Selected only means the screen is showing; arguments change its tab.
    tab = type("ShowMenu", (), {"get_selected": lambda self: True, "args": (),
                                "kwargs": {"tab": "map"}})()
    page = type("ShowMenu", (), {"get_selected": lambda self: True, "args": (2,),
                                 "kwargs": {}})()
    plain = type("ShowMenu", (), {"get_selected": lambda self: True, "args": (),
                                  "kwargs": {}})()
    assert not check(tab) and not check([tab]) and not check(page)
    assert check(plain)


@pytest.mark.parametrize("version", ["6.99.12", "7.5.2", "8.5.2"])
def test_selected_show_menu_with_arguments_stays_usable(version):
    """A notebook on its journal tab: the SDK ShowMenu("notebook", tab="map")
    is selected and sensitive, and switches the tab."""
    from sdk_action_bindings import actions
    ns = load_shim_functions("_vnf_build_action_list", "_vnf_already_selected_menu",
                             "_vnf_act_row_refusal", namespace={"_vnf_pipeline_shared": {}})
    ns["_vnf_runtime"]._vnf_pipeline_shared = {}
    sdk = actions(version)
    current = {"tab": "journal"}
    sdk.renpy.get_screen = lambda name: current if name == "notebook" else None
    sdk.renpy.has_screen = lambda name: name == "notebook"
    sdk.renpy.context = lambda: types.SimpleNamespace(_menu=True)
    sdk.renpy.transition = lambda arg: None
    sdk.renpy.show_screen = lambda name, **kwargs: current.update(tab=kwargs["tab"])
    sdk.config.show_menu_enable = {}
    sdk.config.intra_transition = None
    for action, usable in ((sdk.ShowMenu("notebook", tab="map"), True),
                           (sdk.ShowMenu("notebook"), False)):
        assert action.get_sensitive() and action.get_selected()
        rows, _ = ns["_vnf_build_action_list"]([], [{"screen": "notebook", "label": "Map",
                                                     "_action_obj": action}], [])
        assert rows[0]["disabled"] is not usable
        assert (ns["_vnf_act_row_refusal"](rows[0]) is None) is usable
    sdk.ShowMenu("notebook", tab="map")()
    assert current["tab"] == "map"


@pytest.mark.parametrize("main_menu, enabled, full", [(True, False, True), (False, False, False), (False, True, True)])
@pytest.mark.parametrize("snapshot_available", [False, True])
def test_menu_text_publication_does_not_enable_gameplay_scraping(main_menu, enabled, full, snapshot_available):
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    start = source.index("        if vnf_player.scrape_screens or ev.get(")
    end = source.index("        # Modal screen text:", start)
    client = _RecordingClient()
    ns = {"vnf_player": types.SimpleNamespace(scrape_screens=enabled), "_vnf_client": client,
          "_snapshot_available": snapshot_available,
          "ev": {"type": "screen_content", "main_menu": main_menu,
                 "choices_covered": False, "modal_screens": [],
                 "texts": ["Credits"], "buttons": [{"label": "Return"}]}}
    exec(textwrap.dedent(source[start:end]), ns)
    assert client.pushes[0]["texts"] == (["Credits"] if full else [])


def test_screenshot_min_interval_gate_collapses_rapid_pushes():
    """Two captures inside the min-interval window yield a single push."""
    clock = _FakeClock()
    client = _RecordingClient()
    player = _screenshot_player()
    ns, _ = _screenshot_namespace(clock, client, player, lambda: b"frame-A")
    capture = ns["_vnf_capture_screenshot"]

    capture()
    clock.now += 0.1  # well inside the 1.0s window
    capture()

    assert len(client.pushes) == 1


def test_screenshot_content_dedup_skips_identical_frame():
    """A static screen re-captured after the interval is not re-pushed."""
    clock = _FakeClock()
    client = _RecordingClient()
    player = _screenshot_player()
    ns, _ = _screenshot_namespace(clock, client, player, lambda: b"frame-A")
    capture = ns["_vnf_capture_screenshot"]

    capture()  # pushes
    clock.now += 5.0  # past the interval, but same bytes
    capture()  # deduped -> no push

    assert len(client.pushes) == 1
    # Timestamp still refreshed so it stays quiet instead of re-capturing.
    assert ns["_vnf_screenshot_last_push"][0] == clock.now


def test_screenshot_changed_frame_pushes_again():
    """A changed frame after the interval pushes normally."""
    clock = _FakeClock()
    client = _RecordingClient()
    player = _screenshot_player()
    frames = [b"frame-A", b"frame-B"]
    ns, _ = _screenshot_namespace(
        clock, client, player, lambda: frames.pop(0))
    capture = ns["_vnf_capture_screenshot"]

    capture()  # frame-A -> push
    clock.now += 5.0
    capture()  # frame-B -> push

    assert len(client.pushes) == 2


def test_screenshot_force_bypasses_both_gates():
    """force=True (the manual command) ignores interval AND dedup."""
    clock = _FakeClock()
    client = _RecordingClient()
    player = _screenshot_player()
    ns, _ = _screenshot_namespace(clock, client, player, lambda: b"frame-A")
    capture = ns["_vnf_capture_screenshot"]

    capture(force=True)  # push
    # Same bytes, same instant: interval gate + dedup gate would both skip,
    # but force bypasses them.
    capture(force=True)  # push
    capture(force=True)  # push

    assert len(client.pushes) == 3


def test_screenshot_min_interval_is_configurable_via_player():
    """Lowering screenshot_min_interval lets a vision-heavy profile push
    more often (the field is a plain vnf_player attr, set-able like the
    other screenshot config)."""
    clock = _FakeClock()
    client = _RecordingClient()
    player = _screenshot_player()
    player.screenshot_min_interval = 0.0  # no min-interval gate
    frames = [b"a", b"b", b"c"]
    ns, _ = _screenshot_namespace(
        clock, client, player, lambda: frames.pop(0))
    capture = ns["_vnf_capture_screenshot"]

    capture()
    capture()  # same instant, but interval=0 and different bytes -> push
    capture()

    assert len(client.pushes) == 3


def test_screenshot_throttle_slice_is_py2_compatible():
    """The throttle slice runs on Ren'Py 6/7 (Python 2) — no f-strings."""
    clock = _FakeClock()
    client = _RecordingClient()
    player = _screenshot_player()
    _, sliced = _screenshot_namespace(clock, client, player, lambda: b"x")
    tree = ast.parse(sliced)
    fstrings = [n for n in ast.walk(tree) if isinstance(n, ast.JoinedStr)]
    assert fstrings == [], "throttle slice must not use f-strings (Py2)"


def test_turbo_apply_zeroes_text_speed_and_transitions():
    ns, _ = _turbo_namespace()
    ns["vnf_player"].turbo = True
    ns["_vnf_apply_turbo"]()

    assert ns["_fake_prefs"].text_cps == 0
    assert ns["_fake_prefs"].transitions == 0


def test_turbo_pause_patch_clamps_only_positive_delays():
    ns, _ = _turbo_namespace()
    ns["vnf_player"].turbo = True
    ns["_vnf_apply_turbo"]()

    patched = ns["_fake_renpy"].pause
    assert patched is ns["_fake_renpy"].exports.pause
    assert patched is not ns["_original_pause"]

    patched(5.0)      # long scripted pause -> clamped
    patched(0.1)      # already faster than the cap -> untouched
    patched()         # bare/infinite pause -> left to the shim's own wrapper

    assert ns["_original_pause"].calls == [0.2, 0.1, None]


def test_turbo_pause_patch_is_inert_once_the_flag_is_off():
    """Belt and braces: the wrapper re-checks vnf_player.turbo, so even a
    wrapper left in the chain by a foreign patch stops clamping."""
    ns, _ = _turbo_namespace()
    ns["vnf_player"].turbo = True
    ns["_vnf_apply_turbo"]()
    patched = ns["_fake_renpy"].pause

    ns["vnf_player"].turbo = False
    patched(5.0)

    assert ns["_original_pause"].calls == [5.0]


def test_turbo_pause_patch_does_not_stack_on_repeated_enable():
    """Turning turbo on twice must not wrap the wrapper — otherwise the
    original function becomes unrecoverable."""
    ns, _ = _turbo_namespace()
    ns["vnf_player"].turbo = True
    ns["_vnf_apply_turbo"]()
    first = ns["_fake_renpy"].pause
    ns["_vnf_apply_turbo"]()
    ns["_vnf_apply_turbo"]()

    assert ns["_fake_renpy"].pause is first

    ns["vnf_player"].turbo = False
    ns["_vnf_restore_turbo"]()

    assert ns["_fake_renpy"].pause is ns["_original_pause"]
    assert ns["_fake_renpy"].exports.pause is ns["_original_pause"]


def test_turbo_restore_puts_back_the_exact_previous_values():
    ns, _ = _turbo_namespace()
    ns["vnf_player"].turbo = True
    ns["_vnf_apply_turbo"]()
    # Re-applying while already on must not memorize turbo's own values
    # (0/0) as the restore target.
    ns["_vnf_apply_turbo"]()
    ns["vnf_player"].turbo = False
    ns["_vnf_restore_turbo"]()

    assert ns["_fake_prefs"].text_cps == 30
    assert ns["_fake_prefs"].transitions == 2
    assert not ns["_vnf_runtime"].preference_claims
    assert ns["_vnf_turbo_pause_patch"] == [None]


def test_turbo_sync_applies_a_flag_that_was_set_outside_the_set_command():
    """Profiles / mods / the console can set vnf_player.turbo directly; the
    interact callback reconciles it."""
    ns, _ = _turbo_namespace()
    ns["vnf_player"].turbo = True

    ns["_vnf_sync_turbo"]()
    assert ns["_fake_prefs"].text_cps == 0
    assert ns["_fake_renpy"].pause is not ns["_original_pause"]

    # Idempotent: repeated interactions must not re-save or re-wrap.
    saved = dict(ns["_fake_renpy"].game.persistent._vnf_stashed_prefs)
    patched = ns["_fake_renpy"].pause
    ns["_vnf_sync_turbo"]()
    assert ns["_fake_renpy"].game.persistent._vnf_stashed_prefs == saved
    assert ns["_fake_renpy"].pause is patched

    ns["vnf_player"].turbo = False
    ns["_vnf_sync_turbo"]()
    assert ns["_fake_prefs"].text_cps == 30
    assert ns["_fake_renpy"].pause is ns["_original_pause"]


def test_turbo_sync_preserves_preferences_changed_outside_the_ledger():
    ns, _ = _turbo_namespace()
    ns["vnf_player"].turbo = True
    ns["_vnf_sync_turbo"]()

    # The options screen (or game code) changes the live values. The agreed
    # player-wins rule preserves these instead of fighting the next refresh.
    ns["_fake_prefs"].text_cps = 30
    ns["_fake_prefs"].transitions = 2
    ns["_vnf_sync_turbo"]()

    assert ns["_fake_prefs"].text_cps == 30
    assert ns["_fake_prefs"].transitions == 2
    # Release preserves the same chosen values.
    ns["vnf_player"].turbo = False
    ns["_vnf_sync_turbo"]()
    assert ns["_fake_prefs"].text_cps == 30
    assert ns["_fake_prefs"].transitions == 2


def test_turbo_and_fast_forward_compose_when_nested():
    """Both features zero preferences.text_cps.  Each saves what it found,
    so on/on/off/off (either order) ends at the original value."""
    ns, _ = _turbo_namespace()
    player = ns["vnf_player"]

    # turbo first, then fast_forward, unwound in reverse.
    player.turbo = True
    ns["_vnf_apply_turbo"]()
    player.fast_forward = True          # _vnf_enable_fast_forward saves 0
    player.fast_forward = False         # ...and restores 0 on disable
    player.turbo = False
    ns["_vnf_restore_turbo"]()

    assert ns["_fake_prefs"].text_cps == 30
    assert ns["_fake_prefs"].transitions == 2


def test_turbo_off_does_not_undo_an_active_fast_forward():
    """Non-nested order: disabling turbo while fast_forward is still on must
    leave instant text alone — fast_forward holds its own saved value."""
    ns, _ = _turbo_namespace()
    player = ns["vnf_player"]

    player.turbo = True
    ns["_vnf_apply_turbo"]()
    ns["_vnf_enable_fast_forward"]()
    player.turbo = False
    ns["_vnf_restore_turbo"]()

    assert ns["_fake_prefs"].text_cps == 0    # left to fast_forward
    assert ns["_fake_prefs"].transitions == 2  # turbo owns this outright


def test_turbo_then_fast_forward_restore_in_non_lifo_order():
    """The two runtime modes are independent toggles, not a stack. Turning
    turbo off first hands its pre-turbo text speed to fast-forward; the last
    owner restores it and only then clears the durable stash."""
    ns, _ = _turbo_namespace()
    player = ns["vnf_player"]

    player.turbo = True
    ns["_vnf_apply_turbo"]()
    ns["_vnf_enable_fast_forward"]()
    player.turbo = False
    ns["_vnf_restore_turbo"]()

    text_unstashes = [call for call in ns["_stash_calls"]
                      if call == ("unstash", "text_cps")]
    assert text_unstashes == []
    assert ns["_fake_prefs"].text_cps == 0

    ns["_vnf_disable_fast_forward"]()
    assert ns["_fake_prefs"].text_cps == 30
    assert ns["_stash_calls"].count(("unstash", "text_cps")) == 1


def test_fast_forward_then_turbo_restore_in_non_lifo_order():
    """The symmetric order also leaves the original speed with turbo when
    fast-forward exits first."""
    ns, _ = _turbo_namespace()
    player = ns["vnf_player"]

    ns["_vnf_enable_fast_forward"]()
    player.turbo = True
    ns["_vnf_apply_turbo"]()
    ns["_vnf_disable_fast_forward"]()

    assert ns["_fake_prefs"].text_cps == 0
    assert ("unstash", "text_cps") not in ns["_stash_calls"]

    player.turbo = False
    ns["_vnf_restore_turbo"]()
    assert ns["_fake_prefs"].text_cps == 30
    assert ns["_stash_calls"].count(("unstash", "text_cps")) == 1


def test_fast_forward_does_not_touch_transitions_so_turbo_owns_them():
    """Guards the no-duplication claim: the fast-forward helpers save and
    set text_cps/afm/delays but never preferences.transitions."""
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    start = source.index("    def _vnf_enable_fast_forward():")
    end = source.index("    # --- Turbo mode ---", start)
    ff_source = source[start:end]

    assert '_vnf_pref_claim("fast_forward", "text_cps", 0, 30)' in ff_source
    assert "renpy.game.preferences." not in ff_source
    assert "preferences.transitions" not in ff_source


def test_turbo_survives_a_renpy_without_the_preferences_it_wants():
    """Defensive style: a missing/read-only preference must not stop turbo
    from installing the pause clamp, and must not break restore."""
    import types

    class _LockedPrefs(object):
        def __setattr__(self, name, value):
            raise RuntimeError("read-only preferences")

    ns, _ = _turbo_namespace(preferences=_LockedPrefs())
    ns["vnf_player"].turbo = True
    ns["_vnf_apply_turbo"]()

    assert ns["_fake_renpy"].pause is not ns["_original_pause"]
    ns["_fake_renpy"].pause(5.0)
    assert ns["_original_pause"].calls == [0.2]

    ns["vnf_player"].turbo = False
    ns["_vnf_restore_turbo"]()
    assert ns["_fake_renpy"].pause is ns["_original_pause"]
    assert not ns["_vnf_runtime"].preference_claims


def test_turbo_slice_is_py2_compatible():
    """The shim runs on Ren'Py 6/7 (Python 2) — no f-strings."""
    _, sliced = _turbo_namespace()
    tree = ast.parse(sliced)
    fstrings = [n for n in ast.walk(tree) if isinstance(n, ast.JoinedStr)]
    assert fstrings == [], "turbo slice must not use f-strings (Py2)"


def test_turbo_is_a_settable_config_key_with_a_false_default():
    source = test_shim_static.SHIM.read_text(encoding="utf-8")

    # Declared on the config object -> accepted by `set` (which rejects
    # anything not already an attribute of vnf_player) and captured in the
    # init-time defaults snapshot that get_defaults reports.
    assert "self.turbo = False" in source
    assert "_vnf_config_defaults = _vnf_snapshot_config_defaults()" in source
    assert 'elif key == "turbo":' in source


def test_set_turbo_key_applies_only_on_transition():
    """`set turbo` drives apply/restore, coerces strings to bool, and does
    not re-apply when the value is unchanged."""
    calls = []
    player = types.SimpleNamespace(turbo=False)
    ns = load_shim_functions(

        "_vnf_set_config_key",
        namespace={
            "vnf_player": player,
            "_vnf_log": lambda _message: None,
            "_vnf_apply_turbo": lambda: calls.append("apply"),
            "_vnf_restore_turbo": lambda: calls.append("restore"),
        },
    )
    set_key = ns["_vnf_set_config_key"]

    assert set_key("turbo", "true") == (False, True)
    assert player.turbo is True
    set_key("turbo", True)          # unchanged -> no second apply
    assert set_key("turbo", "false") == (True, False)
    assert player.turbo is False
    set_key("turbo", False)         # unchanged -> no second restore

    assert calls == ["apply", "restore"]

    with pytest.raises(KeyError):
        set_key("not_a_real_key", 1)


def test_screenshot_config_field_is_settable_like_other_screenshot_keys():
    """`screenshot_min_interval` is a simple vnf_player attr captured in the
    init-time defaults snapshot, so `set`/profiles can adjust it."""
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    assert "self.screenshot_min_interval = 1.0" in source
    # Snapshot rule: non-underscore, non-callable attrs become settable
    # defaults; a float field qualifies.
    assert "_vnf_config_defaults = _vnf_snapshot_config_defaults()" in source


def test_stats_delta_distinguishes_null_values_from_removed_keys():
    ns = load_shim_functions("_vnf_stats_delta")
    changed, removed = ns["_vnf_stats_delta"](
        {"nullable": 1, "deleted": 2, "steady": 3},
        {"nullable": None, "steady": 3},
    )

    assert changed == {"nullable": None, "deleted": None}
    assert removed == ["deleted"]

    added, added_removed = ns["_vnf_stats_delta"](
        {"steady": 3},
        {"steady": 3, "new_nullable": None},
    )
    assert added == {"new_nullable": None}
    assert added_removed == []


def test_inventory_delta_preserves_occurrences_and_reports_only_changes():
    ns = load_shim_functions("_vnf_inventory_delta")
    old = [
        {"name": "same"},
        {"name": "same"},
        {"name": "removed"},
        {"name": "quantity", "quantity": 1},
    ]
    new = [
        {"name": "same"},
        {"name": "quantity", "quantity": 2},
        {"name": "added"},
    ]

    changed, removed = ns["_vnf_inventory_delta"](old, new)

    assert changed == [
        {"name": "quantity", "quantity": 2},
        {"name": "added"},
    ]
    assert removed == [
        {"name": "same"},
        {"name": "removed"},
        {"name": "quantity", "quantity": 1},
    ]


def test_inventory_delta_initial_snapshot_reports_every_item():
    ns = load_shim_functions("_vnf_inventory_delta")
    current = [{"name": "first"}, {"name": "second"}]

    changed, removed = ns["_vnf_inventory_delta"](None, current)

    assert changed == current
    assert removed == []
    assert changed is not current


def test_inventory_publisher_keeps_snapshot_but_emits_incremental_status_data():
    events = []
    client = types.SimpleNamespace(push_event=lambda event: events.append(event))
    ns = load_shim_functions(
        "_vnf_stats_delta",
        "_vnf_inventory_delta",
        "_vnf_publish_inventory_stats",
        namespace={
            "_vnf_client": client,
            "vnf_player": types.SimpleNamespace(debug=False),
            "_vnf_last_inventory": None,
            "_vnf_last_stats": None,
            "_vnf_consecutive_unchanged_scrapes": 0,
            "_vnf_last_visible_scrape_hash": None,
            "_vnf_time": types.SimpleNamespace(time=lambda: 1.0),
        },
    )

    ns["_vnf_publish_inventory_stats"]([{"name": "old"}], {})
    ns["_vnf_publish_inventory_stats"](
        [{"name": "old"}, {"name": "new"}], {})

    updates = [event for event in events
               if event.get("type") == "inventory_update"]
    assert updates[-1]["inventory"] == [
        {"name": "old"}, {"name": "new"},
    ]
    assert updates[-1]["changed"] == [{"name": "new"}]
    assert updates[-1]["removed"] == []


def test_panel_text_survives_delta_filter_when_only_counts_change():
    """Re-opening a static-shape panel reports the CURRENT counts.

    The tile labels repeat verbatim between opens; only the interpolated
    numbers move.  Emitting the delta alone would drop every tile whose
    text happened to match an earlier scrape.
    """
    ns = _panel_text_helpers()
    tags = ns["_vnf_panel_text_tags"](
        [{"_tag": "observatory_map"}, {"_tag": "equipment_screen"}],
        ["equipment_screen"],
        set(["equipment_screen"]),
        set(),
    )

    first_texts, first_sources = _kit_scrape(
        [("POWER CELL", 0), ("DATA DRIVE", 0), ("SPARE COUPLING", 0)])
    emitted_first = ns["_vnf_scrape_emit_texts"](
        first_texts, first_sources, set(), tags)
    assert "POWER CELL x0" in emitted_first

    # Second open: same tiles, real counts, and the map text underneath is
    # unchanged so it is (correctly) delta filtered away.
    second_texts, second_sources = _kit_scrape(
        [("POWER CELL", 1), ("DATA DRIVE", 2), ("SPARE COUPLING", 2)])
    emitted_second = ns["_vnf_scrape_emit_texts"](
        second_texts, second_sources, set(first_texts), tags)

    assert "POWER CELL x1" in emitted_second
    assert "DATA DRIVE x2" in emitted_second
    assert "SPARE COUPLING x2" in emitted_second
    assert "POWER CELL x0" not in emitted_second
    assert "Select station section" not in emitted_second


def test_panel_repeated_body_is_still_reported_when_nothing_changed():
    """An unchanged tile must not vanish just because it repeats.

    The count that did NOT move between opens is the one the old delta
    filter dropped, leaving a panel that listed some tiles and not others.
    """
    ns = _panel_text_helpers()
    tags = set(["equipment_screen"])

    first_texts, first_sources = _kit_scrape(
        [("POWER CELL", 1), ("DATA DRIVE", 2)])
    second_texts, second_sources = _kit_scrape(
        [("POWER CELL", 1), ("DATA DRIVE", 3)])

    emitted = ns["_vnf_scrape_emit_texts"](
        second_texts, second_sources, set(first_texts), tags)

    assert "POWER CELL x1" in emitted   # unchanged tile, still reported
    assert "DATA DRIVE x3" in emitted
    assert "EQUIPMENT" in emitted       # panel header repeats every open


def test_panel_conditional_row_appears_on_later_open():
    """A row gated on `if coolant_cartridges > 0` shows up once held."""
    ns = _panel_text_helpers()
    tags = set(["equipment_screen"])

    first_texts, first_sources = _kit_scrape([("POWER CELL", 0)])
    second_texts, second_sources = _kit_scrape(
        [("POWER CELL", 1)], conditional=["COOLANT x1", "RF PREAMP x1"])

    emitted = ns["_vnf_scrape_emit_texts"](
        second_texts, second_sources, set(first_texts), tags)

    assert "COOLANT x1" in emitted
    assert "RF PREAMP x1" in emitted


def test_delta_filter_still_strips_repeated_non_panel_text():
    """The dedup the exemption is carved out of must keep working.

    NVL/terminal scrollback re-scrapes its whole backlog every tick; only
    the new line belongs in the event.
    """
    ns = _panel_text_helpers()
    backlog = ["line one", "line two", "line three"]
    texts = backlog + ["line four"]
    sources = ["nvl"] * len(texts)

    emitted = ns["_vnf_scrape_emit_texts"](
        texts, sources, set(backlog), set())

    assert emitted == ["line four"]


def test_panel_tags_exclude_passive_overlays():
    """Passive overlays are the cumulative renderers — keep them delta'd.

    Echoes' live terminal is registered as a (non-blocking) overlay and
    redraws its entire scrollback; exempting it would re-ship the whole
    log on every scrape.
    """
    ns = _panel_text_helpers()
    per_screen = [
        {"_tag": "echo_terminal_live"},
        {"_tag": "equipment_screen"},
        {"_tag": "observatory_map"},
    ]
    tags = ns["_vnf_panel_text_tags"](
        per_screen,
        [],
        set(["echo_terminal_live", "equipment_screen"]),
        set(["echo_terminal_live"]),
    )

    assert tags == set(["equipment_screen"])


def test_panel_tags_cover_unregistered_modal_screens():
    """A `call screen` popup is a panel even without an overlay registration."""
    ns = _panel_text_helpers()
    tags = ns["_vnf_panel_text_tags"](
        [{"_tag": "confirm"}], ["confirm"], set(), set())
    assert tags == set(["confirm"])


def test_modal_screen_text_event_only_carries_modal_lines():
    """screen_text is a transcript event: new lines, drawn by the modal.

    The map text under the panel used to ride along and be attributed to
    the panel, so the popup read as if it had said something it never
    showed.
    """
    ns = _panel_text_helpers()
    texts, sources = _kit_scrape([("POWER CELL", 1)])
    texts.append("Storm 2/3")
    sources.append("observatory_hud")

    # Nothing seen before: the panel body is new, the HUD line is too, but
    # only the panel's own lines belong to the modal event.
    out = ns["_vnf_modal_delta_texts"](
        texts, sources, set(), set(["equipment_screen"]))
    assert out == ["EQUIPMENT", "POWER CELL x1"]

    # Repeats stay out — screen_text lands in the transcript.
    prev = set(ns["_vnf_scrape_text_pairs"](texts, sources))
    out_again = ns["_vnf_modal_delta_texts"](
        texts, sources, prev, set(["equipment_screen"]))
    assert out_again == []


def test_panel_text_helpers_are_py2_compatible():
    """These run on Ren'Py 6/7 (Python 2): no f-strings, no walrus."""
    module = parse_shim_python()
    for name in ("_vnf_panel_text_tags", "_vnf_scrape_emit_texts",
                 "_vnf_scrape_text_pairs", "_vnf_modal_delta_texts"):
        node = function_node(module, name)
        assert not [n for n in ast.walk(node) if isinstance(n, ast.JoinedStr)]
        assert not [
            n for n in ast.walk(node)
            if isinstance(n, getattr(ast, "NamedExpr", ()))
        ]


def test_scrape_uses_panel_aware_text_helpers():
    """Wiring check: the scrape path must go through the helpers."""
    source = test_shim_static.SHIM.read_text(encoding="utf-8")
    assert "_emit_texts = _vnf_scrape_emit_texts(" in source
    assert "_panel_tags = _vnf_panel_text_tags(" in source
    assert "delta = _vnf_modal_delta_texts(texts, sources, prev_pairs, due," in source
    # The modal event must be handed the previous scrape's (tag, text)
    # PAIRS, not the flat text set the ordinary delta filter uses.
    assert "_prev_pairs = set(_vnf_last_scrape_text_pairs)" in source
    assert ("_vnf_last_scrape_text_pairs[:] = _vnf_scrape_text_pairs("
            in source)
    assert "all_data[\"texts\"], _text_sources, _prev_pairs)" in source


# ---------------------------------------------------------------------------
# Modal transcript dedup is PER SOURCE SCREEN
#
# An earlier change made the screen_text event carry only lines the modal itself drew,
# but it still asked "was this string anywhere in the previous scrape?".  A
# popup that repeats a string the HUD was already showing ("STATION STATUS")
# therefore lost that line the moment it opened -- the modal's transcript
# entry silently omitted text the player could plainly see on it.
# ---------------------------------------------------------------------------


def test_modal_line_kept_when_another_screen_showed_the_same_text_before():
    """New ON THE MODAL beats "seen somewhere else last scrape"."""
    ns = _panel_text_helpers()

    # Previous scrape: no modal, the HUD is showing "STATION STATUS".
    prev_texts = ["Select station section", "STATION STATUS"]
    prev_sources = ["observatory_map", "observatory_hud"]
    prev = set(ns["_vnf_scrape_text_pairs"](prev_texts, prev_sources))

    # The popup opens and its header happens to read "STATION STATUS" too.
    texts = ["Select station section", "STATION STATUS", "STATION STATUS",
             "All systems nominal."]
    sources = ["observatory_map", "observatory_hud", "status_popup",
               "status_popup"]

    out = ns["_vnf_modal_delta_texts"](
        texts, sources, prev, set(["status_popup"]))

    assert out == ["STATION STATUS", "All systems nominal."]


def test_unchanged_modal_rescrape_still_dedups():
    """The modal's own repeat is still suppressed -- transcript purity."""
    ns = _panel_text_helpers()

    texts = ["Select station section", "STATION STATUS", "STATION STATUS",
             "All systems nominal."]
    sources = ["observatory_map", "observatory_hud", "status_popup",
               "status_popup"]
    prev = set(ns["_vnf_scrape_text_pairs"](texts, sources))

    out = ns["_vnf_modal_delta_texts"](
        texts, sources, prev, set(["status_popup"]))

    assert out == []

    # ...and a line the modal adds on the next tick still comes through.
    texts2 = texts + ["Coolant loop: NOMINAL"]
    sources2 = sources + ["status_popup"]
    out2 = ns["_vnf_modal_delta_texts"](
        texts2, sources2, prev, set(["status_popup"]))
    assert out2 == ["Coolant loop: NOMINAL"]


def test_modal_delta_without_attribution_falls_back_to_text_compare():
    """Older callers (sources shorter than texts) keep the old semantics."""
    ns = _panel_text_helpers()

    prev = set(ns["_vnf_scrape_text_pairs"](
        ["Are you sure?"], ["confirm"]))

    # No sources at all -> every line is treated as the modal's, compared
    # against the flat set of texts seen last scrape.
    out = ns["_vnf_modal_delta_texts"](
        ["Are you sure?", "Yes / No"], [], prev, set(["confirm"]))
    assert out == ["Yes / No"]


def test_scrape_text_pairs_pads_missing_sources_with_none():
    ns = _panel_text_helpers()
    pairs = ns["_vnf_scrape_text_pairs"](["a", "b", "c"], ["hud"])
    assert pairs == [("hud", "a"), (None, "b"), (None, "c")]


def test_nvl_character_callback_claims_emitted_boundary_occurrence():
    """Execute the real inverse-ledger branch, not only its AST ordering."""
    markers = [
        (("active", 17), 2, "ARIA>", "Already drained.", None),
    ]
    callback, pushed, state = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who="aria_nvl",
        last_say_what="Already drained.",
        characters={"aria_nvl": _FakeCharacter("ARIA>", kind="nvl")},
        mode="nvl",
        return_state=True,
        prepublished=markers,
    )

    callback("begin", True, type="nvl", what="Already drained.")

    assert pushed == []
    assert markers == []
    assert len(state.nvl_occurrences) == 1
    assert state.nvl_occurrences[0][0]["text"] == "Already drained."


@pytest.mark.parametrize(
    ("engine_version", "persists_on_done"),
    [
        ((6, 99, 12, 4), False),
        ((6, 99, 13), True),
        ((7, 5, 2), True),
        ((0,), True),
    ],
)
def test_nvl_hide_boundary_callback_ownership_matches_engine_era(
        engine_version, persists_on_done):
    """Pre-hide ownership moves forward only when do_done persists the row."""
    lifecycle = []
    markers = []
    occurrence_ns, fallback_pushed, forward_occurrences = (
        _nvl_occurrence_env())

    def forced_flush(source, force_boundary=False):
        lifecycle.append(("flush", source, force_boundary))
        lifecycle.append(("dialogue", "Already drained."))
        markers.append((
            ("active", 23), 4, "ARIA>", "Already drained.", "aria_nvl",
        ))

    hide_ns = load_shim_functions(
        "_vnf_nvl_hide_wrapper", "_vnf_observe_nvl_boundary",
        namespace={
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_observe_rollback_resume": (
                lambda: lifecycle.append(("observe",))),
            "_vnf_flush_nvl_entries": forced_flush,
            "_vnf_nvl_callback_occurrences": forward_occurrences,
            "_vnf_client": types.SimpleNamespace(
                push_event=lambda event:
                    lifecycle.append(("event", event["type"]))),
            "_vnf_log": lambda message: lifecycle.append(("log", message)),
            "_vnf_original_nvl_hide": (
                lambda *args, **kwargs: lifecycle.append(("original",))),
        },
    )

    hide_ns["_vnf_nvl_hide_wrapper"]()

    callback, callback_pushed = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who="aria_nvl",
        last_say_what="Already drained.",
        characters={"aria_nvl": _FakeCharacter("ARIA>", kind="nvl")},
        mode="nvl",
        prepublished=markers,
        engine_version=engine_version,
        note_nvl_callback=occurrence_ns["_vnf_note_nvl_callback_event"],
    )
    callback("begin", True, type="nvl", what="Already drained.")

    assert lifecycle[:4] == [
        ("observe",),
        ("flush", "pre-hide", True),
        ("dialogue", "Already drained."),
        ("event", "nvl_hide"),
    ]
    assert lifecycle[-1] == ("original",)
    assert callback_pushed == []
    assert markers == []
    assert len(forward_occurrences) == (1 if persists_on_done else 0)

    # On modern engines this is the same occurrence persisted by do_done and
    # must be claimed. On 6.99.12 it represents a later identical fallback and
    # must remain visible because do_add already persisted the drained row.
    occurrence_ns["_vnf_publish_nvl_entry"](
        ("ARIA>", "Already drained."), "post-done")
    assert len(fallback_pushed) == (0 if persists_on_done else 1)
    assert forward_occurrences == []


def test_nvl_character_detection_accepts_renpy_string_subclasses():
    """Use the copied display type on a real-shaped Character, including py2 names."""
    class RenpyString:
        pass

    who = RenpyString()
    callback, pushed, state = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who=who,
        last_say_what="The cold is in her hands now.",
        characters={who: _FakeCharacter("ARIA>", kind="nvl")},
        string_types=(str, RenpyString),
        return_state=True,
    )

    callback("begin", True, what="The cold is in her hands now.")

    assert pushed == [{
        "story_id": pushed[0]["story_id"],
        "type": "dialogue",
        "character": "ARIA>",
        "text": "The cold is in her hands now.",
        "mode": "nvl",
    }]
    assert state.nvl_occurrences == [(pushed[0], who)]


def test_adv_character_with_nvl_mode_does_not_claim_nvl_fallback_row():
    character = _FakeCharacter("ARIA>")
    character.mode = "nvl"
    callback, pushed, state = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who="aria",
        last_say_what="This is still an ADV-owned line.",
        characters={"aria": character},
        mode="nvl",
        return_state=True,
    )

    callback(
        "begin", True, type="say", what="This is still an ADV-owned line.")

    assert pushed == [{
        "story_id": pushed[0]["story_id"],
        "type": "dialogue",
        "character": "ARIA>",
        "text": "This is still an ADV-owned line.",
        "mode": "adv",
    }]
    assert state.nvl_occurrences == []


def test_nvl_non_ascii_speaker_avoids_python2_str_conversion():
    class Py2UnicodeLike(str):
        def __str__(self):
            raise UnicodeEncodeError("ascii", "Đ", 0, 1, "non-ascii")

        def __format__(self, _spec):
            return "Đinh"

    speaker = Py2UnicodeLike("Đinh")
    callback, pushed = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who="speaker_nvl",
        last_say_what="Tôi ở đây.",
        characters={
            "speaker_nvl": _FakeCharacter(speaker, kind="nvl"),
        },
        mode="nvl",
    )

    callback("begin", True, what="Tôi ở đây.")

    assert pushed[0]["character"] == "Đinh"

    ns = load_shim_functions(
        "_vnf_stringify",
        "_vnf_nvl_speaker_key",
        "_vnf_nvl_event_key",
        namespace={
            "basestring": str,
            "renpy": types.SimpleNamespace(
                text=types.SimpleNamespace(
                    extras=types.SimpleNamespace(
                        filter_text_tags=lambda value, allow=None: value))),
        },
    )
    assert ns["_vnf_nvl_event_key"]({
        "character": speaker,
        "text": "Tôi ở đây.",
    }) == ("Đinh", "Tôi ở đây.")


def test_nvl_real_name_resolver_marks_only_failed_symbol_lookups_unknown():
    characters = {"aria_nvl": _FakeCharacter("ARIA>", kind="nvl")}

    def py_eval(expression):
        if expression not in characters:
            raise NameError(expression)
        return characters[expression]

    renpy = types.SimpleNamespace(
        python=types.SimpleNamespace(py_eval=py_eval),
        store=types.SimpleNamespace(),
        substitutions=types.SimpleNamespace(
            substitute=lambda raw: (raw, True)),
        text=types.SimpleNamespace(
            extras=types.SimpleNamespace(
                filter_text_tags=lambda value, allow=None: value)),
    )
    ns = load_shim_functions(
        "_vnf_clean_event_text",
        "_vnf_stringify",
        "_vnf_character_display_name_state",
        "_vnf_character_display_name",
        "_vnf_nvl_entry_event",
        namespace={
            "renpy": renpy,
            "basestring": str,
            "_vnf_substitute": lambda value: value,
            "_vnf_resolve_display_name_expr": lambda value: value,
        },
    )

    assert ns["_vnf_nvl_entry_event"](
        ("ARIA>", "  Known.  ")) == {
            "type": "dialogue",
            "character": "ARIA>",
            "text": "Known.",
            "mode": "nvl",
        }
    assert ns["_vnf_nvl_entry_event"](
        ("legacy_nvl", "Unknown.")) == {
            "type": "dialogue",
            "character": "legacy_nvl",
            "text": "Unknown.",
            "mode": "nvl",
        }
    assert ns["_vnf_nvl_entry_event"]((None, "Narration.")) == {
        "type": "narration",
        "text": "Narration.",
        "mode": "nvl",
    }


def test_nvl_decorated_speaker_reconciles_through_real_resolver():
    occurrences = []
    pushed = []

    def py_eval(expression):
        if expression == "aria_nvl":
            return _FakeCharacter("ARIA>", kind="nvl")
        raise NameError(expression)

    renpy = types.SimpleNamespace(
        python=types.SimpleNamespace(py_eval=py_eval),
        store=types.SimpleNamespace(),
        substitutions=types.SimpleNamespace(
            substitute=lambda raw: (raw, True)),
        text=types.SimpleNamespace(
            extras=types.SimpleNamespace(
                filter_text_tags=lambda value, allow=None: re.sub(
                    r"\{[^}]*\}", "", value))),
    )
    ns = load_shim_functions(
        "_vnf_clean_event_text",
        "_vnf_stringify",
        "_vnf_character_display_name_state",
        "_vnf_nvl_speaker_key",
        "_vnf_nvl_event_key",
        "_vnf_note_nvl_callback_event",
        "_vnf_claim_nvl_callback_event",
        "_vnf_nvl_entry_event",
        "_vnf_publish_nvl_entry",
        namespace={
            "renpy": renpy,
            "basestring": str,
            "_vnf_substitute": lambda value: value,
            "_vnf_resolve_display_name_expr": lambda value: value,
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_client": types.SimpleNamespace(push_event=pushed.append),
        },
    )
    callback_name, resolved = ns["_vnf_character_display_name_state"](
        "aria_nvl")
    assert resolved is True
    callback_event = {
        "type": "dialogue",
        "character": callback_name,
        "text": "Same occurrence.",
        "mode": "nvl",
    }
    ns["_vnf_note_nvl_callback_event"](callback_event, "aria_nvl")

    ns["_vnf_publish_nvl_entry"](
        ("{color=#0ff}[ARIA>]{/color}", "Same occurrence."), "watch")

    assert pushed == []
    assert occurrences == []


def test_nvl_parenthesized_speaker_remains_distinct():
    ns, pushed, occurrences = _nvl_occurrence_env()
    occurrences[:] = [("ARIA", "Same words.", None)]
    ns["_vnf_character_display_name_state"] = lambda who: (str(who), True)

    ns["_vnf_publish_nvl_entry"](("(ARIA)", "Same words."), "watch")

    assert pushed == [{
        "story_id": pushed[0]["story_id"],
        "type": "dialogue",
        "character": "(ARIA)",
        "text": "Same words.",
        "mode": "nvl",
    }]
    assert occurrences == [("ARIA", "Same words.", None)]


def test_nvl_fallback_claims_callback_owned_occurrence_once():
    """An immediate NVL clear seen in play must not publish the line twice."""
    ns, pushed, occurrences = _nvl_occurrence_env()
    callback_event = {
        "type": "dialogue",
        "character": "ARIA>",
        "text": "Core integrity 46%.",
        "mode": "nvl",
    }
    pushed.append(callback_event)
    ns["_vnf_note_nvl_callback_event"](callback_event)

    ns["_vnf_publish_nvl_entry"](
        ("ARIA>", "  Core integrity 46%.  "), "pre-clear")

    assert pushed == [callback_event]
    assert occurrences == []


def test_nvl_callback_and_fallback_share_public_whitespace_contract():
    callback, callback_rows = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who="aria_nvl",
        last_say_what="  Same row.  ",
        characters={"aria_nvl": _FakeCharacter("ARIA>", kind="nvl")},
        mode="nvl",
    )
    callback("begin", True, what="  Same row.  ")

    ns, fallback_rows, _occurrences = _nvl_occurrence_env()
    ns["_vnf_publish_nvl_entry"](
        ("ARIA>", "  Same row.  "), "watch")

    assert callback_rows[0]["text"] == "Same row."
    assert fallback_rows[0]["text"] == "Same row."


def test_nvl_menu_redisplay_is_owned_after_prior_fallback_flush():
    """A menu-context do_add must not replay a callback-deduped NVL line."""
    callback, callback_rows = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who="aria_nvl",
        last_say_what="The same question remains.",
        characters={"aria_nvl": _FakeCharacter("ARIA>", kind="nvl")},
        mode="nvl",
    )
    occurrence_ns, fallback_rows, occurrences = _nvl_occurrence_env()
    callback.__globals__["_vnf_note_nvl_callback_event"] = (
        occurrence_ns["_vnf_note_nvl_callback_event"])

    store = types.SimpleNamespace(
        nvl_list=[("ARIA>", "The same question remains.")])
    last_len = [0]
    page_fp = [None]
    added = [1]
    tracked_entries = [["ARIA>", "The same question remains."]]
    callback.__globals__["_vnf_nvl_added_since_watch"] = added
    occurrence_ns["_vnf_nvl_added_since_watch"] = added
    watcher_ns = load_shim_functions(
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
        namespace={
            "renpy": types.SimpleNamespace(
                store=store, config=types.SimpleNamespace(nvl_list_length=None)),
            "_vnf_nvl_watch_last_len": last_len,
            "_vnf_nvl_watch_first_fp": page_fp,
            "_vnf_nvl_added_since_watch": added,
            "_vnf_nvl_entries_since_watch": tracked_entries,
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_claim_nvl_callback_event": occurrence_ns["_vnf_claim_nvl_callback_event"],
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": occurrence_ns["_vnf_publish_nvl_entry"],
        },
    )

    callback("begin", True, type="nvl", what="The same question remains.")
    watcher_ns["_vnf_flush_nvl_entries"]("first")
    assert len(callback_rows) == 1
    assert fallback_rows == []
    assert occurrences == []

    # Ren'Py calls NVLCharacter.do_add before the identical noninteractive
    # callback used to reconstruct menu context.
    store.nvl_list.append(("ARIA>", "The same question remains."))
    added[0] += 1
    tracked_entries.append(["ARIA>", "The same question remains."])
    # Model the menu AST and resolved display_say payload of this redisplay.
    callback.__globals__["_vnf_executing_menu_statement"] = lambda: True
    callback.__globals__["_vnf_runtime"].display_say_payload = ("ARIA>", 'The same question remains.')
    callback("begin", False, type="nvl", what="The same question remains.")
    watcher_ns["_vnf_flush_nvl_entries"]("menu-context")

    assert len(callback_rows) == 1
    assert fallback_rows == []
    assert occurrences == []


def test_nvl_capped_batch_expires_evicted_redisplay_ownership():
    """An evicted redisplay marker must not swallow a later missed callback."""
    callback, callback_rows = _character_callback_env(
        node=_FakeSayNode(),
        last_say_who="aria_nvl",
        last_say_what="Again.",
        characters={"aria_nvl": _FakeCharacter("ARIA>", kind="nvl")},
        mode="nvl",
    )
    occurrence_ns, fallback_rows, occurrences = _nvl_occurrence_env()
    callback.__globals__["_vnf_note_nvl_callback_event"] = (
        occurrence_ns["_vnf_note_nvl_callback_event"])

    store = types.SimpleNamespace(nvl_list=[("ARIA>", "Again.")])
    last_len = [0]
    page_fp = [None]
    added = [1]
    tracked_entries = [["ARIA>", "Again."]]
    callback.__globals__["_vnf_nvl_added_since_watch"] = added
    occurrence_ns["_vnf_nvl_added_since_watch"] = added
    watcher_ns = load_shim_functions(
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
        namespace={
            "renpy": types.SimpleNamespace(
                store=store, config=types.SimpleNamespace(nvl_list_length=1)),
            "_vnf_nvl_watch_last_len": last_len,
            "_vnf_nvl_watch_first_fp": page_fp,
            "_vnf_nvl_added_since_watch": added,
            "_vnf_nvl_entries_since_watch": tracked_entries,
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_claim_nvl_callback_event": occurrence_ns["_vnf_claim_nvl_callback_event"],
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": occurrence_ns["_vnf_publish_nvl_entry"],
        },
    )

    callback("begin", True, type="nvl", what="Again.")
    watcher_ns["_vnf_flush_nvl_entries"]("first")

    # The menu redisplay is followed by a genuine identical occurrence before
    # the cap-one page is observed. Only the latter remains visible.
    added[0] += 1
    tracked_entries.append(["ARIA>", "Again."])
    # Model the menu AST and resolved display_say payload of this redisplay.
    callback.__globals__["_vnf_executing_menu_statement"] = lambda: True
    callback.__globals__["_vnf_runtime"].display_say_payload = ("ARIA>", 'Again.')
    callback("begin", False, type="nvl", what="Again.")
    added[0] += 1
    tracked_entries.append(["ARIA>", "Again."])
    callback("begin", True, type="nvl", what="Again.")
    watcher_ns["_vnf_flush_nvl_entries"]("batched")

    assert len(callback_rows) == 2
    assert fallback_rows == []
    assert occurrences == []

    # A later occurrence whose callback is genuinely missed must remain
    # visible through the fallback instead of being claimed by stale state.
    added[0] += 1
    tracked_entries.append(["ARIA>", "Again."])
    watcher_ns["_vnf_flush_nvl_entries"]("missed-callback")

    assert [event["text"] for event in fallback_rows] == ["Again."]
    assert occurrences == []


def test_nvl_tracked_batch_preserves_repeated_extend_occurrences():
    """Collapsed extends use the exact do_add stream, not page arithmetic."""
    occurrence_ns, pushed, occurrences = _nvl_occurrence_env()
    original_rows = [(None, "A"), (None, "B"), (None, "C")]
    store = types.SimpleNamespace(nvl_list=original_rows)
    last_len = [3]
    page_fp = [None]
    added = [2]
    tracked_entries = [[None, "D"], [None, "E"]]
    ns = load_shim_functions(
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
        namespace={
            "renpy": types.SimpleNamespace(
                store=store, config=types.SimpleNamespace(nvl_list_length=3)),
            "_vnf_nvl_watch_last_len": last_len,
            "_vnf_nvl_watch_first_fp": page_fp,
            "_vnf_nvl_added_since_watch": added,
            "_vnf_nvl_entries_since_watch": tracked_entries,
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_claim_nvl_callback_event": occurrence_ns["_vnf_claim_nvl_callback_event"],
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": occurrence_ns["_vnf_publish_nvl_entry"],
        },
    )
    page_fp[0] = ns["_vnf_nvl_fingerprint"](original_rows)

    callback_d = {"type": "narration", "text": "D", "mode": "nvl"}
    pushed.append(callback_d)
    occurrence_ns["_vnf_note_nvl_callback_event"](callback_d)
    store.nvl_list = [(None, "A"), (None, "B"), (None, "E")]
    ns["_vnf_flush_nvl_entries"]("repeated-extend")

    assert [event["text"] for event in pushed] == ["D", "E"]
    assert occurrences == []

    tracked_entries.append([None, "D"])
    added[0] += 1
    store.nvl_list = [(None, "A"), (None, "B"), (None, "D")]
    ns["_vnf_flush_nvl_entries"]("missed-repeat")

    assert [event["text"] for event in pushed] == ["D", "E", "D"]
    assert occurrences == []


def test_nvl_tracked_batch_merges_direct_list_appends_in_order():
    """Custom nvl_list writes around do_add must not be baselined away."""
    occurrence_ns, pushed, occurrences = _nvl_occurrence_env()
    class FakeNVLCharacter:
        def do_add(self, who, what, multiple=None):
            # Real Ren'Py only prepares/evicts here. The row is not yet in
            # nvl_list when the shim's do_add wrapper returns. This override
            # also writes one auxiliary row inside the method.
            store.nvl_list.append((None, "Inside add override"))

        def do_done(self, who, what, multiple=None):
            store.nvl_list.append((who, what))
            store.nvl_list.append((None, "Inside done override"))

    store = types.SimpleNamespace(
        nvl_list=[(None, "Existing")], NVLCharacter=FakeNVLCharacter)
    last_len = [1]
    page_fp = [None]
    tracker_fp = [None]
    done_depth = [0]
    added = [0]
    tracked_entries = []
    pending_done = []
    done_in_progress = []
    sys_state = types.SimpleNamespace(
        _vnf_nvl_added_since_watch=added,
        _vnf_nvl_entries_since_watch=tracked_entries,
        _vnf_nvl_recorded_adds_pending_done=pending_done,
        _vnf_nvl_done_in_progress_entries=done_in_progress,
    )
    ns = load_shim_functions(
        "_vnf_install_nvl_add_tracker",
        "_vnf_install_nvl_done_tracker",
        "_vnf_nvl_fingerprint",
        "_vnf_nvl_delta_start",
        "_vnf_filter_pending_nvl_display_entries",
        "_vnf_filter_in_progress_nvl_done_entries",
        "_vnf_strip_active_nvl_display_entries",
        "_vnf_capture_untracked_nvl_delta",
        "_vnf_publish_and_queue_nvl_entry",
        "_vnf_merge_nvl_method_delta",
        "_vnf_claim_recorded_nvl_add",
        "_vnf_deactivate_recorded_nvl_display",
        "_vnf_reconcile_equal_nvl_tail",
        "_vnf_flush_nvl_entries",
        namespace={
            "renpy": types.SimpleNamespace(
                store=store, config=types.SimpleNamespace(nvl_list_length=None)),
            "vnf_player": types.SimpleNamespace(enabled=True),
            "_vnf_sys_mod": sys_state,
            "_VNF_NATIVE_LIST_TYPE": list,
            "_vnf_nvl_watch_last_len": last_len,
            "_vnf_nvl_watch_first_fp": page_fp,
            "_vnf_nvl_tracker_page_fp": tracker_fp,
            "_vnf_nvl_done_tracker_depth": done_depth,
            "_vnf_nvl_added_since_watch": added,
            "_vnf_nvl_entries_since_watch": tracked_entries,
            "_vnf_nvl_recorded_adds_pending_done": pending_done,
            "_vnf_nvl_done_in_progress_entries": done_in_progress,
            "_vnf_nvl_callback_occurrences": occurrences,
            "_vnf_nvl_entry_event": occurrence_ns["_vnf_nvl_entry_event"],
            "_vnf_nvl_event_key": occurrence_ns["_vnf_nvl_event_key"],
            "_vnf_claim_nvl_callback_event": occurrence_ns[
                "_vnf_claim_nvl_callback_event"],
            "_vnf_note_nvl_callback_event": occurrence_ns[
                "_vnf_note_nvl_callback_event"],
            "_vnf_log": lambda *a, **kw: None,
            "_vnf_publish_nvl_entry": occurrence_ns[
                "_vnf_publish_nvl_entry"],
        },
    )
    initial_fp = ns["_vnf_nvl_fingerprint"](store.nvl_list)
    page_fp[0] = initial_fp
    tracker_fp[0] = initial_fp
    ns["_vnf_install_nvl_add_tracker"]()
    ns["_vnf_install_nvl_done_tracker"]()
    character = FakeNVLCharacter()

    # A custom screen writes directly before the next ordinary do_add. The
    # wrapper's pre-add capture publishes it before the callback-owned row.
    store.nvl_list.append((None, "Direct before"))
    character.do_add(None, "Tracked")

    callback_event = {
        "type": "narration", "text": "Tracked", "mode": "nvl",
    }
    pushed.append(callback_event)
    occurrence_ns["_vnf_note_nvl_callback_event"](callback_event)
    character.do_done(None, "Tracked")

    # A second direct write after do_add must join the same watcher batch.
    store.nvl_list.append((None, "Direct after"))
    ns["_vnf_flush_nvl_entries"]("watch")

    assert [event["text"] for event in pushed] == [
        "Direct before", "Inside add override", "Tracked",
        "Inside done override", "Direct after",
    ]
    assert occurrences == []
    assert tracked_entries == []
