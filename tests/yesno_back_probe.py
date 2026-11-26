"""back() during a Return(True)/Return(False) yes/no prompt shown as `yesno_prompt`.

Runs the REAL shim functions _vnf_interaction_owner, _vnf_is_generic_game_menu_showing
and _vnf_cmd_back from the s46 candidate, against a fake engine modelling Ren'Py
6.99.4's `_quit_prompt` (config.quit_action = ui.gamemenus("_quit_prompt"),
00gamemenu.rpy:78; 00layout.rpy:72-79; _layout/screen_yesno_prompt.rpym:26-31).
Then executes the queued action with the REAL 6.99.4 Return class body
(00action_control.rpy) to show what value ends the prompt's ui.interact().
"""
import builtins as B, os, re, sys, textwrap, types
for n in ("all", "any", "next", "round", "sum", "id", "min", "max", "iter", "sorted", "reversed",
          "vars", "slice", "zip", "abs", "ord", "chr", "hash", "open", "frozenset", "type"):
    setattr(B, "_vnf_bi_" + n, getattr(B, n))

CAND = sys.argv[1]
src = open(os.path.join(CAND, "vnflight.rpy"), encoding="utf-8").read().splitlines()

def extract(name):
    start = next(i for i, l in enumerate(src) if l.startswith("    def " + name + "("))
    out = [src[start]]
    for l in src[start + 1:]:
        if l.strip() and not l.startswith("     "):
            break
        out.append(l)
    return textwrap.dedent("\n".join(out))

# ---- fake engine: 6.99.4 _quit_prompt state --------------------------------
class Info: pass
info = Info(); info._menu = True; info._current_interact_type = "misc"
class Ctx: pass
ctx = Ctx(); ctx.info = info
SCREENS = {}
class Scr:
    def __init__(self, tag): self.tag = tag; self.transient = False; self.modal = True
exports = types.SimpleNamespace(
    get_screen=lambda tag, layer=None: SCREENS.get(tag),
    current_interact_type=lambda: info._current_interact_type)
store = types.SimpleNamespace(main_menu=False)
renpy = types.SimpleNamespace(store=store, exports=exports, context=lambda: info,
                              game=types.SimpleNamespace(context=lambda: ctx))

events, queued = [], []
ns = dict(
    renpy=renpy, _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_LIST_TYPE=list,
    _vnf_suspend_foreign_menu=lambda: False,
    _vnf_has_modal_overlay=lambda *a, **k: next(iter(SCREENS), None),   # yesno_prompt is modal
    _vnf_has_transient_custom_screen=lambda: None,                    # interact type is misc
    _vnf_current_menu_context=[None],
    _vnf_autoskip=types.SimpleNamespace(pause_reasons=()),
    _vnf_request=types.SimpleNamespace(request_id=None, is_input=False),
    _vnf_get_showing_screens=lambda *a, **k: [(t, s) for t, s in SCREENS.items()],
    _vnf_overlay_screens=(), _vnf_passive_overlay_screens=(),
    _vnf_client=types.SimpleNamespace(push_event=events.append),
    _vnf_receipt=lambda **k: k,
    _vnf_guidance=lambda template, *args: template.replace("<", "").replace(">", "").format(*args),
    _vnf_text=str,
    _vnf_queue_back_action=lambda action, args, target=None, generic_menu=False:
        queued.append((action, generic_menu)),
)
ns["Return"] = None  # replaced below by the real SDK class
ns["Hide"] = lambda *a, **k: ("Hide",) + a
ns.setdefault("_vnf_runtime", Info())  # _vnf_command_phase reads its dispatch.
for fn in ("_vnf_is_generic_game_menu_showing", "_vnf_interaction_owner", "_vnf_cmd_back", "_vnf_refusal",
           "_vnf_command_phase"):
    exec(extract(fn), ns)

# ---- Return as Ren'Py 6.99.4 defines it (00action_control.rpy): outside the
# main menu, Return() with no value returns True, the yes/no prompt's "yes".
class Return(object):
    def __init__(self, value=None):
        self.value = value
    def __call__(self):
        return True if self.value is None else self.value
ns["Return"] = Return

def run(tag):
    SCREENS.clear(); SCREENS[tag] = Scr(tag); events.clear(); queued.clear()
    owner = ns["_vnf_interaction_owner"]()
    ns["_vnf_cmd_back"]("back", {"nonce": "n1"})
    print("prompt screen tag:", tag)
    print("  owner.game_menu =", owner["game_menu"], " confirmation_screen =", owner["confirmation_screen"],
          " modal =", owner["modal"])
    if queued:
        action, generic = queued[0]
        rv = action()                      # what the native timer executes
        print("  back QUEUED", type(action).__name__ + "(value=%r)" % action.value,
              "generic_menu=%s; executing it returns %r" % (generic, rv))
        print("  -> 6.99.4 _quit_prompt: `if layout.invoke_yesno_prompt(None, layout.QUIT): jump _quit`"
              " takes the YES branch" if rv else "  -> NO branch")
    for e in events:
        print("  back receipt:", e.get("reason"), "-", e.get("error"))

run("yesno_prompt")   # 6.99.4 (always) / script_version <= 6.99.8 (config.confirm_screen False)
run("confirm")        # modern screens.rpy
