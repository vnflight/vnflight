"""Shared save stores: each vnflight slot's saves are tagged, and another's needs an explicit choice."""
from format_helpers import patch_text_interface
from vnflight import lifecycle_handlers
from vnflight import navigation_handlers
import hashlib
from types import SimpleNamespace as NS

import pytest

from test_nativeop_load_traces import load_pipeline
from test_shim_static import load_shim_functions, SHIM
from vnflight import cli, credentials, format as vf, handlers, lib, mcp
from vnflight.save_names import _save_slot_from_display_name, load_identity

TAG = "abc123" + "0" * 26
OTHER = "def456" + "0" * 26


def tag_ns(*, owner="", launch_id="owned-launch", private=False, save_slot=""):
    return load_shim_functions("_vnf_save_tag", "_vnf_private_saves", "_vnf_tag_save_json", namespace={
        "_vnf_runtime": NS(_vnf_original_savedir="player" if private else None),
        "_vnf_os_module": NS(environ={}), "_vnf_text": str,
        "vnf_player": NS(_launch_id=launch_id, save_owner=owner, save_slot=save_slot)})


def test_the_tag_comes_from_the_launcher_slot_and_lasts_across_its_relaunches():
    first = tag_ns(owner="slot-3", launch_id="first-launch")["_vnf_save_tag"]()
    relaunched = tag_ns(owner="slot-3", launch_id="second-launch")["_vnf_save_tag"]()
    assert first == relaunched == hashlib.sha256(b"slot-3").hexdigest()[:32]
    assert tag_ns(owner="slot-4")["_vnf_save_tag"]() != first
    # Without a launcher slot every launch is the launcher's one default slot.
    assert tag_ns()["_vnf_save_tag"]() == hashlib.sha256(b"@default").hexdigest()[:32]
    # An isolated launch tags its saves too, with its namespace's slot, so a
    # save that ever reaches a shared folder is never taken for the
    # player's; its own saves are all its own, so ownership checks are off.
    isolated = tag_ns(private=True, save_slot="slot-3")
    assert isolated["_vnf_save_tag"]() == first
    assert tag_ns(private=True)["_vnf_save_tag"]() == hashlib.sha256(b"@default").hexdigest()[:32]
    isolated.update(load_shim_functions("_vnf_shared_save_tag", namespace=isolated))
    assert isolated["_vnf_shared_save_tag"]() is None
    shared_store = tag_ns(owner="slot-3")
    shared_store.update(load_shim_functions("_vnf_shared_save_tag", namespace=shared_store))
    assert shared_store["_vnf_shared_save_tag"]() == first
    # The player's own play (no vnflight launch) writes untagged saves.
    assert tag_ns(launch_id=None)["_vnf_save_tag"]() is None


def test_every_save_this_process_writes_is_tagged_through_the_engine_hook():
    ns = tag_ns(owner="slot-3")
    metadata = {"_save_name": "Autosave"}
    ns["_vnf_tag_save_json"](metadata)
    assert metadata == {"_save_name": "Autosave", "_vnf_owner": ns["_vnf_save_tag"]()}
    untagged = {"_save_name": "Player"}
    tag_ns(launch_id=None)["_vnf_tag_save_json"](untagged)
    assert untagged == {"_save_name": "Player"}
    # Registered after the game's init and kept like the shim's other engine hooks.
    source = SHIM.read_text(encoding="utf-8")
    assert '_vnf_register_engine_callback("save_json_callbacks", _vnf_tag_save_json)' in source


def test_launchers_hand_the_slot_to_the_game_like_the_launch_id(tmp_path):
    env = credentials.build_child_env({}, kind="game", shim_token="secret", game_launch_id="launch-1",
                                      game_id="game", bridge_url="http://127.0.0.1:9500", save_owner="Slot-3")
    assert env["VNFLIGHT_SAVE_OWNER"] == "slot-3"
    assert "VNFLIGHT_SAVE_OWNER" not in credentials.build_child_env(
        {}, kind="game", shim_token="secret", game_launch_id="launch-1", game_id="game",
        bridge_url="http://127.0.0.1:9500")
    with pytest.raises(credentials.CredentialError):
        credentials.build_child_env({}, kind="game", shim_token="secret", game_launch_id="launch-1",
                                    game_id="game", bridge_url="http://127.0.0.1:9500", save_owner="../x")
    target = tmp_path / "vnflight_launch.json"
    path, error = lib._write_launch_payload(tmp_path, target, "http://127.0.0.1:9500", None, None, None,
                                            "launch-1", save_owner="slot-3")
    assert error is None
    import json
    assert json.loads(target.read_text())["save_owner"] == "slot-3"


def shared(ns, tag=TAG):
    ns["_vnf_save_owner_kind"] = load_shim_functions("_vnf_save_owner_kind", namespace={
        "renpy": ns["renpy"], "_VNF_CONTROL_EXCEPTIONS": (), "_VNF_NATIVE_DICT_TYPE": dict,
        "basestring": str})["_vnf_save_owner_kind"]
    ns["_vnf_save_tag"] = lambda: tag
    # A shared store: every save's ownership is checked against the tag.
    ns["_vnf_shared_save_tag"] = lambda: tag


@pytest.fixture
def shared_listing():
    def make(slots, metadata, quick=None):
        events = []
        renpy = NS(loadsave=NS(list_slots=lambda: list(slots), slot_json=metadata.get,
                               slot_mtime=lambda slot: None))
        ns = load_shim_functions("_vnf_cmd_saves", namespace=dict(
            renpy=renpy, basestring=str, _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_SET_TYPE=set,
            _VNF_CONTROL_EXCEPTIONS=(), _vnf_text=str, _vnf_receipt=lambda **kw: kw,
            _vnf_client=NS(push_event=events.append)))
        ns["_vnf_bare_quick_load_target"] = lambda: (quick, None, None)
        shared(ns)
        def list_saves(**args):
            ns["_vnf_cmd_saves"]("saves", args)
            return events[-1]
        return list_saves
    return make


def test_shared_listing_groups_this_slots_other_slots_and_the_players_saves(shared_listing):
    list_saves = shared_listing(["1-1", "1-2", "1-3", "vnf-abc123-named-camp"], {
        "1-1": {"_save_name": "Player"}, "1-2": {"_save_name": "Mine", "_vnf_owner": TAG},
        "1-3": {"_save_name": "Theirs", "_vnf_owner": OTHER},
        "vnf-abc123-named-camp": {"_save_name": "camp", "_vnf_owner": TAG}}, quick="1-1")
    result = list_saves()
    assert [(row["slot"], row["owner"]) for row in result["saves"]] == [
        ("1-2", "own"), ("vnf-abc123-named-camp", "own"), ("1-3", "slot"), ("1-1", "player")]
    assert result["own_total"] == 2 and result["total"] == 4
    assert result["quick_load_owner"] == "player"


def test_shared_listing_text_has_one_heading_per_group(monkeypatch):
    patch_text_interface(monkeypatch, ["mcp"])
    reply = dict(success=True, total=3, offset=0, next_offset=None, own_total=1, saves=[
        dict(slot="vnf-abc123-named-camp", name="camp", owner="own"),
        dict(slot="1-3", name="Theirs", owner="slot"), dict(slot="1-1", name="Player", owner="player")])
    monkeypatch.setattr(lifecycle_handlers, "_run_readonly_command", lambda *args, **kwargs: dict(reply))
    text = handlers.handle_saves(None, {})["text"].splitlines()
    assert text[0] == "Your saves (pass slot to load):"
    assert text[1].startswith('"vnf-abc123-named-camp"')
    assert text[2].startswith("Other vnflight slots' saves (load one with load(slot=..., other=true))")
    assert text[3].startswith('"1-3"')
    assert text[4].startswith("The player's saves (load one with load(slot=..., other=true))")
    assert text[5].startswith('"1-1"')
    reply.update(own_total=0, saves=[dict(slot="1-1", name="Player", owner="player")])
    text = handlers.handle_saves(None, {})["text"].splitlines()
    assert text[:3] == ["Your saves (pass slot to load):", "(none yet)", text[2]]
    assert text[2].startswith("The player's saves")
    # A later page starts with the group its first row is in.
    reply.update(offset=50, saves=[dict(slot="1-1", name="Player", owner="player")])
    assert handlers.handle_saves(None, {"offset": 50})["text"].splitlines()[0].startswith("The player's saves")


def test_quick_load_marker_names_other_true_when_the_newest_quick_save_is_not_yours(monkeypatch):
    patch_text_interface(monkeypatch, ["mcp"])
    reply = dict(success=True, total=1, offset=0, next_offset=None, own_total=0, quick_load_slot="quick-1",
                 quick_load_owner="player", saves=[dict(slot="quick-1", name="", owner="player", quick_load=True)])
    monkeypatch.setattr(lifecycle_handlers, "_run_readonly_command", lambda *args, **kwargs: dict(reply))
    text = handlers.handle_saves(None, {})["text"]
    assert "(newest quick save: load(other=true) without slot loads it)" in text
    reply.update(quick_load_owner="own", saves=[dict(slot="quick-1", name="", owner="own", quick_load=True)])
    assert "(newest quick save: load() without slot loads it)" in handlers.handle_saves(None, {})["text"]
    reply.update(quick_load_owner="slot", saves=[])
    assert ('Without a slot, load(other=true) loads the newest quick save, "quick-1".'
            in handlers.handle_saves(None, {})["text"])


def test_isolated_listing_text_is_unchanged(monkeypatch):
    monkeypatch.setattr(lifecycle_handlers, "_run_readonly_command", lambda *args, **kwargs: dict(
        success=True, total=1, offset=0, next_offset=None, saves=[dict(slot="1-1", name="Mine")]))
    assert handlers.handle_saves(None, {})["text"].splitlines()[:2] == [
        "Save slots (pass slot to load):", '"1-1" — Mine']


def load_with(slots, metadata, **args):
    ns, events, _, _, _, calls, _ = load_pipeline()
    ns["renpy"].store = NS()
    ns["renpy"].loadsave.list_slots = lambda: list(slots)
    ns["renpy"].loadsave.slot_json = lambda slot: metadata.get(slot)
    shared(ns)
    try:
        ns["_vnf_cmd_load"]("load", dict(args, nonce="shared"))
    except Exception as exc:
        if type(exc).__name__ != "Loaded":
            raise
    return calls, events


@pytest.mark.parametrize("owner,whose", [({}, "the player's own save"),
                                         ({"_vnf_owner": OTHER}, "another vnflight slot's save")])
def test_loading_another_save_needs_the_explicit_choice(owner, whose):
    metadata = {"1-1": dict(owner, _save_name="Theirs")}
    calls, events = load_with(["1-1"], metadata, slot="1-1")
    assert calls == []
    refusal = events[-1]
    assert refusal["reason"] == "save_not_own" and refusal["other_save"] is True
    assert whose in refusal["error"] and "'1-1'" in refusal["error"]
    assert "Pass other=true" in refusal["error"] and "Pass --other" in refusal["error_cli"]
    calls, _ = load_with(["1-1"], metadata, slot="1-1", other=True)
    assert calls == [("load", "1-1")]


def test_this_slots_saves_load_without_a_choice():
    calls, _ = load_with(["1-2"], {"1-2": {"_save_name": "camp", "_vnf_owner": TAG}}, slot="1-2")
    assert calls == [("load", "1-2")]


def test_a_named_save_from_an_earlier_run_of_this_slot_loads_by_name():
    # The tag is the slot's, so a save written before a relaunch or crash is still this slot's.
    derived = _save_slot_from_display_name("camp")
    own = {"_save_name": "camp", "_vnf_owner": TAG}
    calls, _ = load_with(["1-vnf%s_named_camp" % OTHER, "1-vnf%s_named_camp" % TAG, derived],
                         {"1-vnf%s_named_camp" % TAG: own, derived: {"_save_name": "camp"},
                          "1-vnf%s_named_camp" % OTHER: {"_save_name": "camp", "_vnf_owner": OTHER}},
                         slot=derived, name_derived=True, display_name="camp")
    assert calls == [("load", "1-vnf%s_named_camp" % TAG)]


def test_a_compact_named_save_of_this_slot_loads_by_name():
    derived = _save_slot_from_display_name("camp")
    helpers = load_shim_functions("_vnf_named_save_slots")
    full, compact = helpers["_vnf_named_save_slots"](derived, TAG)
    assert compact.startswith("1-vnf%s_n" % TAG)
    calls, _ = load_with([compact], {compact: {"_save_name": "camp", "_vnf_owner": TAG}},
                         slot=derived, name_derived=True, display_name="camp")
    assert calls == [("load", compact)]


def test_a_name_load_of_another_slots_save_names_the_slot_saves_lists():
    derived = _save_slot_from_display_name("camp")
    theirs = "1-vnf%s_named_camp" % OTHER
    metadata = {theirs: {"_save_name": "camp", "_vnf_owner": OTHER}}
    calls, events = load_with([theirs], metadata, slot=derived, name_derived=True, display_name="camp")
    assert calls == [] and events[-1]["reason"] == "save_not_own" and events[-1]["slot"] == theirs
    assert "'%s' holds another vnflight slot's save" % theirs in events[-1]["error"]
    calls, _ = load_with([theirs], metadata, slot=derived, name_derived=True, display_name="camp", other=True)
    assert calls == [("load", theirs)]


def test_named_load_of_an_untagged_save_needs_the_choice():
    derived = _save_slot_from_display_name("camp")
    calls, events = load_with(["1-named_camp"], {"1-named_camp": {"_save_name": "camp"}},
                              slot=derived, name_derived=True, display_name="camp")
    assert calls == [] and events[-1]["reason"] == "save_not_own"
    assert "the player's own save" in events[-1]["error"]


def test_host_passes_the_other_choice_and_validates_it(monkeypatch):
    calls = []
    monkeypatch.setattr(navigation_handlers, "_run_transport_bounded_command",
                        lambda ctx, command, params, **kwargs: calls.append((command, kwargs))
                        or {"reason": "transport_timeout_before_submission"})
    handlers.handle_load(None, {"slot": "1-1", "other": True})
    handlers.handle_load(None, {"other": True})
    handlers.handle_load(None, {"slot": "1-1", "other": False})
    handlers.handle_save(None, {"slot": "3", "overwrite": True, "other": True})
    handlers.handle_save(None, {"other": True})
    assert calls == [("load", dict(slot="1-1", other=True)), ("load", dict(other=True)),
                     ("load", dict(slot="1-1")), ("save", dict(slot="3", overwrite=True, other=True)),
                     ("save", dict(other=True))]
    assert handlers.handle_load(None, {"slot": "1-1", "other": "yes"})["reason"] == "invalid_load_arguments"
    assert handlers.handle_save(None, {"other": "yes"})["reason"] == "invalid_save_arguments"
    assert load_identity(dict(slot="1-1", other=True)) == "1-1"
    for name in ("load", "save"):
        tool = next(t for t in mcp._TOOLS if t["name"] == name)
        assert tool["parameters"]["properties"]["other"]["type"] == "boolean"


def cli_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "_make_session", lambda *args: NS())
    monkeypatch.setattr(cli, "_cli_context", lambda *args: None)
    monkeypatch.setattr(cli, "_save_session", lambda *args: None)
    monkeypatch.setattr(cli, "_emit_cli_result", lambda *args, **kw: 0)
    monkeypatch.setattr(cli, "_cli_command_retry_guidance", lambda a, s, result, *rest: result)
    monkeypatch.setattr(cli, "handle_tool", lambda ctx, tool, params: calls.append((tool, params)) or {})
    return calls


def test_cli_other_flags(monkeypatch):
    calls = cli_calls(monkeypatch)
    cli.cmd_load(cli.build_parser().parse_args(["load", "1-1", "--other"]), object())
    cli.cmd_save(cli.build_parser().parse_args(["save", "3", "--overwrite", "--other"]), object())
    assert calls == [("load", {"slot": "1-1", "other": True}),
                     ("save", {"overwrite": True, "other": True, "slot": "3"})]


def save_in_shared_store(existing, quick_slots=None, quick_slot="quick-1", **args):
    from test_save_load_receipts import save_engine
    save, calls = save_engine(existing=existing)
    ns = save.ns
    shared(ns)
    written = []
    ns["_vnf_verified_save"] = lambda slot, name, overwrite: written.append(slot)
    if quick_slots is not None:
        ns["renpy"].config.has_quicksave = True
        ns["_vnf_quick_save_rotation"] = lambda: ("quick-", quick_slots)
        ns["_vnf_quick_save_slot"] = lambda: quick_slot
        def quick_write(slot, name, slots, rotation, approved=None):
            written.append(slot)
            return None, dict(quick_save=True, quick_save_slots=quick_slots)
        ns["_vnf_quick_save_write"] = quick_write
    return save(**args), written


def test_a_named_save_in_a_shared_store_gets_the_slot_prefix():
    derived = _save_slot_from_display_name("camp")
    result, written = save_in_shared_store({}, slot=derived, name="camp", name_derived=True)
    assert result["success"] is True and result["slot"] == "1-vnf%s_named_camp" % TAG
    assert written == ["1-vnf%s_named_camp" % TAG]
    result, written = save_in_shared_store({}, slot="3")
    assert result["slot"] == "1-3" and written == ["1-3"]


@pytest.mark.parametrize("owner,whose", [({}, "the player's own save"),
                                         ({"_vnf_owner": OTHER}, "another vnflight slot's save")])
def test_overwriting_another_save_needs_overwrite_and_other(owner, whose):
    existing = {"1-3": dict(owner, _save_name="Theirs")}
    result, written = save_in_shared_store(existing, slot="3")
    assert result["reason"] == "save_exists" and result["other_save"] is True and written == []
    assert whose in result["error"] and "overwrite=true and other=true" in result["error"]
    assert "--overwrite and --other" in result["error"].cli
    result, written = save_in_shared_store(existing, slot="3", overwrite=True)
    assert result["reason"] == "save_not_own" and written == []
    assert "Pass other=true as well" in result["error"]
    result, written = save_in_shared_store(existing, slot="3", overwrite=True, other=True)
    assert result["success"] is True and result["overwritten"] is True and written == ["1-3"]


def test_overwriting_this_slots_save_keeps_overwrite_only():
    existing = {"1-3": {"_save_name": "Mine", "_vnf_owner": TAG}}
    result, _ = save_in_shared_store(existing, slot="3")
    assert result["reason"] == "save_exists" and "other_save" not in result
    result, written = save_in_shared_store(existing, slot="3", overwrite=True)
    assert result["success"] is True and written == ["1-3"]


@pytest.mark.parametrize("owner", [{}, {"_vnf_owner": OTHER}])
def test_a_bare_save_does_not_rotate_out_a_quick_save_that_is_not_yours(owner):
    existing = {"quick-1": {"_save_name": "", "_vnf_owner": TAG}, "quick-2": {"_save_name": "", "_vnf_owner": TAG},
                "quick-3": dict(owner, _save_name="")}
    result, written = save_in_shared_store(existing, quick_slots=3)
    assert result["reason"] == "save_not_own" and result["slot"] == "quick-3" and written == []
    assert "Give the save a name" in result["error"] and "would delete it" in result["error"]
    result, written = save_in_shared_store(existing, quick_slots=3, other=True)
    assert result["success"] is True and written == ["quick-1"]
    # Rotating out this slot's own oldest quick save needs no choice.
    existing["quick-3"] = {"_save_name": "", "_vnf_owner": TAG}
    result, written = save_in_shared_store(existing, quick_slots=3)
    assert result["success"] is True and written == ["quick-1"]


def test_a_renamed_quick_slot_still_checks_the_save_its_rotation_drops():
    # Before 8.5 a game's slot-name callback names the quick slot; the rotation
    # still runs and drops the oldest quick save.
    existing = {"quick-2": {"_save_name": ""}, "quick-3": {"_save_name": ""}}
    result, written = save_in_shared_store(existing, quick_slots=3, quick_slot="quick-save")
    assert result["reason"] == "save_not_own" and result["slot"] == "quick-3" and written == []
    result, written = save_in_shared_store(existing, quick_slots=3, quick_slot="quick-save", other=True)
    assert result["success"] is True and written == ["quick-save"]


def test_a_quick_save_keeps_the_last_quick_slot_when_the_one_before_is_missing():
    # cycle_saves renames quick-2 onto quick-3; with no quick-2 that rename
    # does nothing, so the player's quick-3 survives the bare quick save.
    existing = {"quick-1": {"_save_name": "", "_vnf_owner": TAG}, "quick-3": {"_save_name": ""}}
    result, written = save_in_shared_store(existing, quick_slots=3)
    assert result["success"] is True and written == ["quick-1"]


def test_a_single_quick_slot_is_replaced_in_place_only_when_it_is_yours():
    result, written = save_in_shared_store({"quick-1": {"_save_name": ""}}, quick_slots=1)
    assert result["reason"] == "save_not_own" and result["slot"] == "quick-1" and written == []
    result, written = save_in_shared_store({"quick-1": {"_save_name": "", "_vnf_owner": TAG}}, quick_slots=1)
    assert result["success"] is True and written == ["quick-1"]


def test_a_load_retry_that_adds_other_is_a_new_load():
    """The refused load and the one that chooses another's save are not one nonce's payload."""
    from vnflight import bridge, client

    plain = {"name": "load", "args": {"slot": "1-1"}, "nonce": "n"}
    chosen = {"name": "load", "args": {"slot": "1-1", "other": True}, "nonce": "n"}
    assert bridge._command_replay_signature(plain) != bridge._command_replay_signature(chosen)
    assert bridge._command_replay_signature(chosen) == bridge._command_replay_signature(dict(chosen))
    assert not client._load_retry_payload_matches({"slot": "1-1", "other": True}, {"slot": "1-1"})
    assert client._load_retry_payload_matches({"slot": "1-1", "other": True}, {"slot": "1-1", "other": True})
    assert client._load_retry_payload_matches({"slot": "1-1"}, {"slot": "1-1"})


@pytest.mark.parametrize("tag", [TAG, None])
@pytest.mark.parametrize("name", ["camp", "before the big choice", "x" * 90])
def test_a_named_save_slot_splits_like_the_engines_page_slot(tag, name):
    # Games split the newest slot at "-" into page and slot; a name with more
    # hyphens crashed one at its title screen.
    helpers = load_shim_functions("_vnf_named_save_slots")
    for spelling in helpers["_vnf_named_save_slots"](_save_slot_from_display_name(name), tag):
        page, rest = spelling.split("-")
        assert page == "1" and rest


def test_named_lookup_ignores_unrelated_spellings_but_accepts_explicit_slots():
    derived = _save_slot_from_display_name("camp")
    for physical in ("vnf-%s-%s" % (TAG, derived), derived, "1-vnfabc123_named_camp"):
        metadata = {physical: {"_save_name": "camp", "_vnf_owner": TAG}}
        calls, events = load_with([physical], metadata, slot=derived, name_derived=True, display_name="camp")
        assert not calls and events[-1]["reason"] == "save_slot_not_found"
        calls, _ = load_with([physical], metadata, slot=physical)
        assert calls == [("load", physical)]


def test_this_slots_compact_spelling_beats_another_slots_full_one():
    derived = _save_slot_from_display_name("camp")
    mine = load_shim_functions("_vnf_named_save_slots")["_vnf_named_save_slots"](derived, TAG)[1]
    theirs = "1-vnf%s_named_camp" % OTHER
    calls, _ = load_with([theirs, mine], {mine: {"_save_name": "camp", "_vnf_owner": TAG},
                                          theirs: {"_save_name": "camp", "_vnf_owner": OTHER}},
                         slot=derived, name_derived=True, display_name="camp")
    assert calls == [("load", mine)]


def test_short_tag_collision_does_not_confer_ownership_or_alias_another_slot():
    a, b = [tag_ns(owner=name)['_vnf_save_tag']() for name in ('slot-6850', 'slot-8267')]
    assert a[:6] == b[:6] == '2ab4f7'
    helpers = load_shim_functions('_vnf_named_save_slots', '_vnf_save_metadata_owner',
                                  namespace={'_VNF_NATIVE_DICT_TYPE': dict, 'basestring': str})
    aliases = helpers['_vnf_named_save_slots']
    assert set(aliases('named-camp', a)).isdisjoint(aliases('named-camp', b))
    owner = helpers['_vnf_save_metadata_owner']
    assert owner({'_vnf_owner': a}, a) == 'own'
    assert owner({'_vnf_owner': a}, b) == 'slot'
    assert owner({'_vnf_owner': a[:6]}, b) == 'slot'


def test_default_and_explicit_vnflight_slots_both_retire_the_ambiguous_digest():
    default = tag_ns()["_vnf_save_tag"]()
    explicit = tag_ns(owner=credentials.validate_save_slot("VNFLIGHT"))["_vnf_save_tag"]()
    old = hashlib.sha256(b"vnflight").hexdigest()[:32]
    assert len({default, explicit, old}) == 3
    classify = load_shim_functions("_vnf_save_metadata_owner")["_vnf_save_metadata_owner"]
    for owner in (default, explicit):
        for other in (default, explicit, old):
            assert (classify({"_vnf_owner": other}, owner) == "own") == (owner == other)


def test_shared_load_uses_selected_file_even_if_slot_json_cached_an_old_owner():
    ns, events, _, _, _, calls, _ = load_pipeline()
    ns["renpy"].store = NS()
    sdk = ns["renpy"].loadsave
    sdk.list_slots = lambda: ["1-1"]
    sdk.slot_json = lambda slot: {"_vnf_owner": TAG}
    sdk.location = NS(newest=lambda slot: NS(json=lambda name: {}))
    shared(ns)
    ns["_vnf_cmd_load"]("load", dict(slot="1-1", nonce="shared"))
    assert not calls and events[-1]["reason"] == "save_not_own"
