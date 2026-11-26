# Owned ADV/NVL extension and game-hook regression.
init -10001 python:
    import os as de_os
    import json as de_json
    import time as de_time
    import renpy as de_engine
    de_engine.safe_mode_checked = True
    config.save_directory = None
    de_root = de_os.environ["OWNED_DIFFERENTIAL_ROOT"]
    de_marks = []
    def de_mark(name, elapsed=None):
        de_marks.append(dict(name=name, history=[entry.what for entry in _history_list], elapsed=elapsed))
        with open(de_root + "/safety.json", "w") as output:
            de_json.dump(de_marks, output)
    with open(de_root + "/marks.json", "w") as output:
        de_json.dump({"cases": [{"case": "interaction_safety", "complete": False}]}, output)
    with open(de_root + "/engine.json", "w") as output:
        de_json.dump(renpy.version(), output)

define de_adv = Character("Ada")
define de_other = Character("Mia")
define de_nvl = Character("Nia", kind=nvl)
define de_quoted = Character("Quinn", what_prefix="“", what_suffix="”")
define de_quoted_nvl = Character("Quinn", kind=nvl, what_prefix="“", what_suffix="”")
image de_owned = Solid("#112233")

init 100 python:
    # SDK6 defaults history_length to None. Enable the engine's own history
    # explicitly so every version exposes the same oracle.
    config.history_length = 250
    import pickle as de_pickle
    de_visual_calls = []
    def de_visual_hook(kind, original):
        def hooked(*args, **kwargs):
            de_visual_calls.append(kind)
            return original(*args, **kwargs)
        return hooked
    config.show = de_visual_hook("show", config.show)
    config.hide = de_visual_hook("hide", config.hide)
    config.scene = de_visual_hook("scene", config.scene)
    de_native_menu = menu
    def de_custom_menu(items, *args, **kwargs):
        # The outer published row must retain its own native action even when
        # this custom renderer changes order before delegating to the SDK.
        return de_native_menu(list(reversed(items)), *args, **kwargs)
    menu = de_custom_menu

    def de_choice_after(caption):
        de_mark("choice: " + caption, any(key[1] == caption and value for key, value in persistent._chosen.items()))

# SDK6's template defines this screen at init 0, after nd_fixture.rpy.
# Install the owned oracle explicitly after the standard template screens.
init 200:
    screen choice(items):
        frame:
            xalign 0.5
            yalign 0.5
            vbox:
                for caption, action, chosen in items:
                    if action:
                        textbutton caption action ([Function(renpy.call_in_new_context, "de_choice_child"), action, Function(de_choice_after, caption)] if caption == "Nested choice" else [[action, Function(de_choice_after, caption)]])
                    else:
                        text caption

label start:
    scene de_owned
    hide de_owned
    python:
        de_mark("visual hooks", list(de_visual_calls))
        de_saved_menu = de_pickle.dumps(menu, 2)
        de_current_menu = menu
        menu = nvl_menu
        de_restored_menu = de_pickle.loads(de_saved_menu)
        de_restored_ok = (getattr(de_restored_menu, "_vnf_original", None) is de_custom_menu
                          and getattr(de_restored_menu, "_vnf_public_name", None) == "menu")
        if not de_restored_ok:
            raise Exception("Custom menu did not restore with its shim wrapper")
        de_mark("menu restored", de_restored_ok)
        menu = de_restored_menu
        # These callables cannot be captured by value by the native pickler.
        # A saved wrapper must retain the public lookup route instead.
        for de_temporary in (lambda *a, **kw: None, de_visual_hook("unused", de_custom_menu)):
            de_temporary_wrapper = _vnf_make_menu_wrapper(de_temporary, public_name="menu")
            de_temporary_saved = de_pickle.dumps(de_temporary_wrapper, 2)
            de_temporary_loaded = de_pickle.loads(de_temporary_saved)
            if de_temporary_loaded is not menu:
                raise Exception("Temporary menu lookup changed")
        de_mark("temporary menus restored", True)
    menu:
        "Batch dialogue":
            jump de_batch
        "Split dialogue":
            jump de_split
        "Paced dialogue":
            jump de_paced
        "Caption dialogue":
            jump de_caption
        "Interactive NVL":
            jump de_nvl_split
        "Nested choice":
            jump start
        "Legacy choices":
            jump de_legacy_choices
        "Duplicate values":
            jump de_duplicate_values
        "Choice provenance":
            jump de_choice_provenance
        "Visible text":
            jump de_visible_text
        "Finish dialogue":
            return

init 200:
    screen de_tag_probe(tag):
        timer 0.1 action Function(de_tag_capture_and_finish, tag)

    screen de_visible_cover():
        modal True
        zorder 200
        text "Owned cover"
        timer 0.05 repeat True action Function(de_release_cover)

init 100 python:
    de_tag_sources = {
        "done": "Owned done{done}HIDDEN DONE",
        "alt": "Owned alt{alt}HIDDEN {b}ALT{/b}{/alt}",
        "rt": "{rb}Owned rt{/rb}{rt}ANNOTATION RT{/rt}",
        "art": "{rb}Owned art{/rb}{art}ANNOTATION ART{/art}",
    }
    for de_tag in ("done", "alt", "rt", "art"):
        if de_tag not in de_engine.text.extras.text_tags:
            de_tag_sources[de_tag] = "Owned " + de_tag + " {{" + de_tag + "} literal"

    def de_tag_mark(tag):
        # Read the actual drawn Text and layout before the next say replaces
        # it. No shim conversion participates in this native oracle.
        widget = renpy.get_widget("say", "what")
        layout = widget.get_layout()
        if layout is None:
            raise Exception("Visible tag line did not render: " + tag)
        segments, ended = [], False
        for paragraph in layout.paragraphs:
            for segment, text in paragraph:
                ended = ended or segment is layout.end_segment
                segments.append(dict(text=text, after_end=ended,
                    ignored=bool(getattr(segment, "ignore", False)),
                    ruby=bool(getattr(segment, "ruby_top", False))))
        de_mark("visible tag " + tag, dict(text=widget.text,
            start=widget.start, end=widget.end, segments=segments,
            engine_version=list(de_engine.version_tuple[:3])))

    def de_tag_capture_and_finish(tag):
        de_tag_mark(tag)
        renpy.end_interaction(True)

    def de_tag_say(tag):
        # Capture after a draw while the say screen is still present. A pause
        # after noninteractive say has already cleared that transient screen.
        renpy.show_screen("de_tag_probe", tag=tag, _transient=True)
        de_adv(de_tag_sources[tag])

    class DEVisibleCounter(object):
        def __init__(self):
            self.reads = 0
        @property
        def value(self):
            self.reads += 1
            return self.reads

    def de_release_cover():
        if de_os.path.isfile(de_root + "/release-cover"):
            renpy.hide_screen("de_visible_cover")
            de_mark("cover released", True)
            renpy.restart_interaction()

label de_visible_text:
    $ de_scrape_before = vnf_player.scrape_screens
    $ vnf_player.scrape_screens = False
    $ de_tag_say("done")
    $ de_tag_say("alt")
    $ de_tag_say("rt")
    $ de_tag_say("art")
    show text "Three years later…"
    pause 0.1
    hide text
    $ renpy.show("text", what=Text("An explicit text caption"))
    pause 0.1
    hide text
    $ de_visible_counter = DEVisibleCounter()
    show text "Count [de_visible_counter.value]"
    $ de_mark("visible substitution reads", de_visible_counter.reads)
    pause 0.1
    hide text
    $ de_substitutions_before = config.new_substitutions
    $ config.new_substitutions = False
    $ de_visible_reads_before = de_visible_counter.reads
    show text "Literal [de_visible_counter.value]"
    $ de_mark("disabled substitution reads", de_visible_counter.reads - de_visible_reads_before)
    pause 0.1
    hide text
    $ config.new_substitutions = de_substitutions_before
    menu:
        "Exhausted prompt"
        "Hidden option" if False:
            $ de_mark("hidden option ran", True)
    menu:
        "Continue visible":
            pass
    $ renpy.change_language("vnf_fixture")
    $ de_name = "Đinh"
    menu:
        "Choose [de_name]"
        "Go north":
            $ de_mark("translated north", True)
        "Go south":
            $ de_mark("translated south", True)
    $ renpy.change_language(None)
    # The owned witness removes the cover after the runner records its state.
    # Releasing a held timer through an act would change the tested surface.
    $ vnf_player.timed_choices = 'real_time'
    $ vnf_player.timer_start = 'shown'
    show screen de_visible_cover
    menu:
        "Leave cover":
            $ de_mark("covered choice ran", True)
    $ vnf_player.scrape_screens = de_scrape_before
    jump start

label de_batch:
    de_adv "ADV base" nointeract
    extend " plus" nointeract
    extend " end" nointeract
    $ de_mark("adv")
    de_quoted "Quoted base" nointeract
    extend " plus" nointeract
    extend " end" nointeract
    $ de_mark("quoted adv")
    nvl clear
    de_quoted_nvl "Quoted NVL" nointeract
    extend " plus" nointeract
    $ de_mark("quoted nvl")
    nvl clear
    nvl hide
    de_adv "Repeat" nointeract
    de_adv "Repeat" nointeract
    de_adv "Repeat longer" nointeract
    nvl clear
    de_nvl "NVL base" nointeract
    extend " plus" nointeract
    extend " end" nointeract
    $ de_mark("nvl")
    nvl clear
    python:
        de_callbacks = config.all_character_callbacks[:]
        config.all_character_callbacks[:] = [callback for callback in de_callbacks if callback is not _vnf_character_callback]
    de_nvl "Fallback base" nointeract
    extend " plus" nointeract
    extend " end" nointeract
    $ de_mark("fallback")
    $ config.all_character_callbacks[:] = de_callbacks
    nvl clear
    de_adv "Outer base" nointeract
    $ renpy.call_in_new_context("de_child")
    extend " plus" nointeract
    $ de_mark("nested extend")
    de_adv "Original" nointeract
    $ de_other("Aside", interact=False)
    extend " changed" nointeract
    $ de_mark("python extend")
    jump start

label de_child:
    de_adv "Child base" nointeract
    return

label de_split:
    de_adv "Split base"
    extend " plus"
    extend " end"
    $ de_mark("split")
    jump start

label de_nvl_split:
    nvl clear
    de_nvl "Interactive base"
    extend " plus"
    extend " 50%%"
    $ de_mark("nvl split")
    nvl clear
    jump start

label de_caption:
    $ renpy.change_language("vnf_fixture")
    de_adv "Caption" nointeract
    menu:
        de_adv "Caption"
        "Continue caption":
            pass
    de_adv "Before menu" nointeract
    de_adv "Before menu" nointeract
    menu:
        extend ""
        "Finish caption":
            pass
    $ de_mark("caption")
    $ renpy.change_language(None)
    jump start

label de_choice_child:
    menu:
        "Return from nested choice":
            pass
        "Unused nested choice":
            pass
    return

label de_paced:
    $ de_start = de_time.time()
    de_adv "A long owned line for pacing. A long owned line for pacing. A long owned line for pacing. A long owned line for pacing. A long owned line for pacing."
    $ de_mark("paced base", de_time.time() - de_start)
    $ de_start = de_time.time()
    extend " plus"
    $ de_mark("paced extend", de_time.time() - de_start)
    jump start

label de_legacy_choices:
    $ de_legacy_result = renpy.display_menu([("Look", "shared"), ("Examine", "shared")], screen="de_absent_choice")
    $ de_mark("legacy selected", de_legacy_result == "shared" and any(key[1] == "Examine" and value for key, value in persistent._chosen.items()))
    $ de_auto_result = renpy.display_menu([("Legacy auto", "automatic")], screen="de_absent_choice")
    $ de_mark("legacy automatic", de_auto_result == "automatic" and any(key[1] == "Legacy auto" and value for key, value in persistent._chosen.items()))
    jump start

label de_duplicate_values:
    $ de_duplicate_result = renpy.display_menu([("Look", "shared"), ("Examine", "shared")])
    $ de_mark("duplicate selected", de_duplicate_result == "shared")
    jump start
