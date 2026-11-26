# Owned cross-engine text-link fixture. No desktop mouse or browser is needed.
init -10001 python:
    import os as hl_os
    import json as hl_json
    import renpy as hl_engine
    hl_engine.safe_mode_checked = True
    config.save_directory = None
    hl_root = hl_os.environ['OWNED_DIFFERENTIAL_ROOT']
    hl_marks = []
    def hl_mark(name, value=None):
        hl_marks.append(dict(name=name, value=value))
        with open(hl_root + '/safety.json', 'w') as output:
            hl_json.dump(hl_marks, output)
    with open(hl_root + '/marks.json', 'w') as output:
        hl_json.dump({'cases': [{'case': 'interaction_safety', 'complete': False}]}, output)
    with open(hl_root + '/engine.json', 'w') as output:
        hl_json.dump(renpy.version(), output)

init 200 python:
    hl_native_functions = style.default.hyperlink_functions
    hl_native_hyperlink = hl_native_functions[1]
    hl_has_protocols = hasattr(config, 'hyperlink_handlers')
    hl_continue_target = 'jump:hl_panel_entry' if hl_has_protocols else 'hl_legacy_continue'
    hl_popup_target = 'show:hl_cover' if hl_has_protocols else 'hl_legacy_cover'
    hl_mark('protocol capability', dict(handlers=hl_has_protocols,
        continue_target=hl_continue_target, popup_target=hl_popup_target))
    def hl_hyperlink(target):
        hl_mark('style callback', target)
        if target == 'glossary:nova':
            return renpy.call_in_new_context('hl_custom_glossary')
        return hl_native_hyperlink(target)
    hl_functions = list(style.default.hyperlink_functions)
    hl_functions[1] = hl_hyperlink
    style.default.hyperlink_functions = tuple(hl_functions)
    # Exercise the unmodified native "opens" callback with waiting act().
    hl_say = Character(None, what_hyperlink_functions=hl_native_functions)

    def hl_forbidden_open(url, *args, **kwargs):
        # The default return policy must intercept every path before this.
        hl_mark('unexpected external open', url)
        raise Exception('Owned fixture forbids opening a browser')
    import webbrowser as hl_webbrowser
    hl_webbrowser.open = hl_forbidden_open
    hl_webbrowser.open_new = hl_forbidden_open
    hl_webbrowser.open_new_tab = hl_forbidden_open

init 1000 python:
    hl_ticks = [0]
    def hl_pacing_tick():
        owner = _vnf_presented_say()
        if (vnf_player.enabled and vnf_player.auto_advance and hl_ticks[0] < 5
                and owner and '{a=hl_glossary}' in owner.get('text', '')):
            hl_ticks[0] += 1
            if hl_ticks[0] == 5:
                hl_mark('automatic pacing ticks', hl_ticks[0])
    _register_periodic(hl_pacing_tick, 0.25)

screen hl_panel():
    modal True
    frame:
        xalign 0.5
        yalign 0.5
        vbox:
            text '{a=[hl_popup_target]}Open popup{/a}'
            text '{a=glossary:nova}Custom glossary{/a}'
            text '{a=https://example.invalid/owned-link}External website{/a}' hyperlink_functions hl_native_functions
            textbutton 'External button' action OpenURL('https://example.invalid/owned-button')
            textbutton 'Mixed external button' action [Function(hl_mark, 'forbidden sibling'), OpenURL('https://example.invalid/owned-mixed')]
            textbutton 'Finish links' action Return(True)

screen hl_cover():
    modal True
    zorder 200
    frame:
        xalign 0.5
        yalign 0.5
        vbox:
            text 'Owned popup is visible'
            textbutton 'Close popup' action (Hide('hl_cover') if hl_has_protocols else Return(True))

label start:
    hl_say 'Read about {a=hl_glossary}Nova{/a}, or {a=[hl_continue_target]}Continue links{/a}.'
    jump hl_panel_entry

label hl_glossary:
    $ hl_mark('glossary entered', 'hl_glossary')
    'Owned glossary definition.'
    $ hl_mark('glossary returned')
    return

label hl_custom_glossary:
    $ hl_mark('custom glossary entered')
    'Owned custom glossary definition.'
    $ hl_mark('custom glossary returned')
    return

label hl_legacy_continue:
    $ renpy.jump_out_of_context('hl_panel_entry')

label hl_legacy_cover:
    call screen hl_cover
    return

label hl_panel_entry:
    $ hl_mark('story jumped', hl_continue_target)
    call screen hl_panel
    $ hl_mark('finished')
    'Owned hyperlink checks finished.'
