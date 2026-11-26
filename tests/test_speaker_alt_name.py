"""An icon name plate keeps its speaker through the author's {alt} text."""
import pytest

from engine_visible_text import engine
from test_shim_static import _FakeSayNode, _character_callback_env, load_shim_functions


@pytest.mark.parametrize("version", ["7.5.2", "8.2.3"])
@pytest.mark.parametrize("who, expected", [
    ("{image=side_eileen_icon.png}{alt}Eileen{/alt}", ("dialogue", "Eileen")),
    ("Eileen", ("dialogue", "Eileen")),
])
def test_icon_speaker_name_uses_alt_text(version, who, expected):
    plain = load_shim_functions("_vnf_plain_text", namespace=dict(renpy=engine(version)))["_vnf_plain_text"]
    callback, pushed = _character_callback_env(
        node=_FakeSayNode(), last_say_who=None, last_say_what=None,
        engine_version=tuple(int(part) for part in version.split(".")))
    g = callback.__globals__
    g.update(_vnf_plain_text=plain, _vnf_text=str, _vnf_extend_delta=lambda *a, **k: None,
             _vnf_publish_story_event=lambda event, *parent: pushed.append(event), _vnf_take_shim_advance=lambda: True,
             _vnf_clock=lambda: 0.0, _vnf_engine_entry=lambda *a, **k: None,
             _vnf_extend_scope=lambda: None, _vnf_menu_redisplay_statement=lambda: False)
    g["_vnf_runtime"] = type("R", (), dict(drawing_empty_window=False, say_owner=None,
                                           _vnf_last_shim_action_time=None))()
    g["_vnf_runtime"].display_say_payload = (who, "I'm right here.")
    callback("begin", True, type="say")
    assert (pushed[0]["type"], pushed[0].get("character")) == expected


@pytest.mark.parametrize("version", ["7.5.2", "8.2.3"])
def test_nvl_row_names_the_same_alt_speaker_as_the_callback(version):
    """The nvl_list row once resolved the plate to no
    name, missed the callback's (speaker, line) marker and published the
    line again as narration."""
    ns = load_shim_functions("_vnf_plain_text", "_vnf_nvl_entry_event",
                             namespace=dict(renpy=engine(version)))
    ns["_vnf_text"] = str
    row = ns["_vnf_nvl_entry_event"](("{image=side_eileen_icon.png}{alt}Eileen{/alt}", "Hello there.", {}))
    assert (row["type"], row.get("character"), row["text"]) == ("dialogue", "Eileen", "Hello there.")
