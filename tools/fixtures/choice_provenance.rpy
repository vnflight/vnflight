# Owned choice variants. No commercial game source or assets.
define de_spaced_nvl = Character("Nia", kind=nvl, what_prefix=" < ", what_suffix=" > ")
define de_translated_nvl = Character("Nia", kind=nvl, what_prefix="Owned prefix ", what_suffix=" owned suffix")

translate None strings:
    old "Owned prefix "
    new "Préfixe "
    old " owned suffix"
    new " suffixe"
    # SDK6 translates the combined pattern; SDK7+ translates the affixes.
    old "Owned prefix [[what] owned suffix"
    new "Préfixe [[what] suffixe"

init 201 python:
    de_ability = "ordinary"
    de_promoted_wrap = False
    de_promoted_callbacks = []
    de_autosave_counter = 0
    de_wrong_screen_calls = []
    def de_disabled_choice():
        return False

    def de_required_choice_callback():
        de_promoted_callbacks.append("required")

    def de_promote_row(ctx):
        for pos, row in enumerate(ctx["choices"]):
            if row.get("label") in ("Promoted force", "Revealed force"):
                # This owned fixture's first row is disabled by its native
                # class condition; the second is sensitive but not drawn yet.
                if row.get("label") == "Promoted force":
                    row = dict(row, disabled=True)
                promoted = _vnf_promote_choice(row, [("de_ability", "force")], "Owned unlocked class",
                    reveal=row.get("label") == "Revealed force")
                promoted["index"] = 1
                ctx["choices"][pos] = promoted
                ctx["value_map"][1] = "promoted"
                ctx["pre_sets"][1] = [("de_ability", "force")]
                ctx["next_idx"] = 2
            elif row.get("label") == "Leave promotion":
                row["index"] = 2
                ctx["value_map"][2] = "leave"
                ctx["next_idx"] = 3
        return ctx
    _vnf_add_menu_augmenter(de_promote_row, priority=5)

    def de_promoted_menu(items):
        # Exercise the SDK's real NVL -> display_menu delegation, including
        # the modal screen owner, instead of calling display_menu directly.
        return _vnf_make_menu_wrapper(_vnf_original_nvl_menu,
            is_nvl_menu=True, public_name="nvl_menu")(items)

    def de_raw_menu(items):
        renpy.show_screen("de_collision_hud")
        try:
            return renpy.call_screen(_screen_name="de_raw_screen", items=items,
                                     name="Owned title", state="Owned state")
        finally:
            renpy.hide_screen("de_collision_hud")

    def de_audio_menu(items):
        return renpy.call_screen("de_audio_screen", items=items)

screen nvl_choice(items, dialogue=None, **kwargs):
    use de_promoted_screen(items)

screen de_promoted_screen(items):
    tag de_promoted_instance
    modal True
    frame:
        xalign 0.5
        yalign 0.5
        vbox:
            for item in items:
                # SDK6.99.4 has tuples; later SDKs expose MenuEntry attributes.
                $ caption, action = item[0], item[1]
                if caption == "Revealed force" and de_ability != "force":
                    null
                elif de_promoted_wrap and caption == "Promoted force":
                    textbutton caption action [Function(de_required_choice_callback), action]
                else:
                    # Recorded Roadwarden runtime shape, using only owned data.
                    textbutton caption action [action, SetField(renpy.store, "de_autosave_counter", 1)] sensitive (caption != "Promoted force")

screen de_collision_hud():
    tag de_raw_screen
    textbutton "Unrelated HUD" action [Function(de_wrong_screen_calls.append, "wrong"), Return("second")]

screen de_raw_screen(items, name, state):
    tag de_raw_instance
    frame:
        xalign 0.5
        yalign 0.5
        vbox:
            for caption, value in items:
                textbutton ("Drawn " + caption) action Return(value)
            textbutton "Click exit" action Return("exit")

screen de_audio_screen(items):
    frame:
        xalign 0.5
        yalign 0.5
        vbox:
            for caption, value in items:
                textbutton caption action [Stop("sound"), [Return(value)], SetField(renpy.store, "de_autosave_counter", 2)]

label de_choice_provenance:
    python:
        de_ability = "ordinary"
        de_autosave_counter = 0
        de_marks_before = len(persistent._chosen)
        # Exercise the augmenter API with owned statement metadata. This menu
        # is Python-called, so there is no AST Menu to supply that metadata.
        _vnf_raw_menu_items[0] = [dict(ast_index=0, label="Promoted force")]
        de_result = de_promoted_menu([("Promoted force", "promoted"), ("Leave promotion", "leave")])
        de_mark("promoted selected", de_result == "promoted" and de_ability == "force"
                and len(persistent._chosen) == de_marks_before + 1
                and any(key[1] == "Promoted force" and value for key, value in persistent._chosen.items()))
        de_mark("promoted siblings executed", de_autosave_counter == 1)
        de_ability = "ordinary"
        de_autosave_counter = 0
        _vnf_raw_menu_items[0] = [dict(ast_index=0, label="Revealed force")]
        de_result = de_promoted_menu([("Revealed force", "promoted"), ("Leave promotion", "leave")])
        de_mark("revealed siblings executed", de_result == "promoted" and de_ability == "force"
                and de_autosave_counter == 1)
        de_ability = "ordinary"
        de_promoted_wrap = True
        _vnf_raw_menu_items[0] = [dict(ast_index=0, label="Promoted force")]
        de_result = de_promoted_menu([("Promoted force", "promoted"), ("Leave promotion", "leave")])
        de_mark("promoted wrapper refused", de_result == "leave" and de_ability == "ordinary"
                and not de_promoted_callbacks)
        de_promoted_wrap = False
        de_result = _vnf_make_menu_wrapper(de_raw_menu, public_name="menu")([
            ("Custom first", "first"), ("Custom second", "second")])
        de_mark("custom selected", de_result == "second" and not de_wrong_screen_calls)
        de_result = _vnf_make_menu_wrapper(de_raw_menu, public_name="menu")([
            ("Click first", "first"), ("Click second", "second")])
        de_mark("custom clicked", de_result == "exit")
        de_result = _vnf_make_menu_wrapper(de_audio_menu, public_name="menu")([("Audio automatic", "audio")])
        de_mark("wrapped automatic", de_result == "audio" and de_autosave_counter == 2)
    nvl clear
    de_spaced_nvl "Owned spaced" nointeract
    extend " plus" nointeract
    $ de_mark("spaced nvl", True)
    nvl clear
    de_translated_nvl "Owned translated" nointeract
    extend " plus" nointeract
    $ de_mark("translated nvl", True)
    nvl clear
    # A table with only the combined translation must also work on SDK6.
    $ de_combined_previous = getattr(renpy.config, "who_what_sub_compat", None)
    if de_combined_previous is not None:
        $ renpy.config.who_what_sub_compat = 0
    de_combined_nvl "Owned combined" nointeract
    extend " plus" nointeract
    $ de_mark("combined translated nvl", True)
    if de_combined_previous is not None:
        $ renpy.config.who_what_sub_compat = de_combined_previous
    nvl clear
    nvl hide
    jump start

define de_combined_nvl = Character("Nia", kind=nvl, what_prefix="Combined prefix ", what_suffix=" combined suffix")
translate None strings:
    old "Combined prefix [[what] combined suffix"
    new "Préfixe [[what] suffixe"
