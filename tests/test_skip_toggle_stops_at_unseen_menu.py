"""skip_toggle stops skipping even where the native Skip action is insensitive.

With "after choices: keep skipping", Ren'Py leaves config.skipping on into an
unseen menu, where Skip().get_sensitive() is False (00action_menu.rpy).
"""
from types import SimpleNamespace as NS

from test_shim_static import load_shim_functions


class InsensitiveSkip(object):
    def get_sensitive(self):
        return False


def _shim(skipping, menu_context=False):
    restarts = []
    context = NS(_menu=menu_context, seen_current=lambda statement: False)
    config = NS(skipping=skipping, allow_skipping=True)
    renpy = NS(config=config, context=lambda: context,
               exports=NS(restart_interaction=lambda: restarts.append(1)),
               game=NS(context=lambda: context),
               store=NS(main_menu=False, _skipping=True, _preferences=NS(skip_unseen=False)))
    ns = load_shim_functions("_vnf_skip_refusal", "_vnf_cmd_skip_toggle", namespace=dict(
        renpy=renpy, Skip=InsensitiveSkip,
        _vnf_queue_native_command=lambda *a, **k: "queued",
        _vnf_screen_command_refusal=lambda name: None))
    ns.update(renpy=renpy, Skip=InsensitiveSkip)
    return ns, config, restarts


def test_skipping_into_an_unseen_menu_can_be_stopped():
    ns, config, restarts = _shim("slow")
    result = ns["_vnf_cmd_skip_toggle"]("skip_toggle", {})
    assert result["success"] is True and result["skipping"] is False
    assert config.skipping is None and restarts == [1]


def test_unseen_text_without_skipping_is_still_refused():
    ns, config, restarts = _shim(None)
    result = ns["_vnf_cmd_skip_toggle"]("skip_toggle", {})
    assert result["reason"] == "skip_unseen_text" and not restarts


def test_game_menu_context_keeps_the_native_rules():
    ns, config, restarts = _shim("slow", menu_context=True)
    result = ns["_vnf_cmd_skip_toggle"]("skip_toggle", {})
    assert result["success"] is False and config.skipping == "slow" and not restarts
