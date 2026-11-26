# Owned oracle: compare the request with Text already materialized by the SDK.
init -10001 python:
    import os as ip_os
    import json as ip_json
    import sys as ip_sys
    import renpy as ip_engine
    try:
        import __builtin__ as ip_builtins
    except ImportError:
        import builtins as ip_builtins
    ip_engine.safe_mode_checked = True
    config.save_directory = None
    ip_root = ip_os.environ['OWNED_DIFFERENTIAL_ROOT']
    ip_marks = []
    ip_case = None
    ip_raw_prompt = None
    ip_evaluations = []
    ip_seen = set()
    try:
        ip_strings = (basestring,)
    except NameError:
        ip_strings = (str,)
    def ip_mark(row):
        ip_marks.append(row)
        with open(ip_root + '/input-prompt.json', 'w') as stream:
            ip_json.dump(ip_marks, stream)
    with open(ip_root + '/marks.json', 'w') as stream:
        ip_json.dump({'cases': [{'case': 'input_prompt', 'complete': False}]}, stream)

init python:
    ip_constructor = ip_engine.text.text.Text.__init__
    ip_constructor = getattr(ip_constructor, '__func__', getattr(ip_constructor, 'im_func', ip_constructor))
    ip_code = getattr(ip_constructor, '__code__', getattr(ip_constructor, 'func_code', None))
    ip_has_mask = 'mask' in ip_code.co_varnames[:ip_code.co_argcount]
    with open(ip_root + '/input-prompt-capabilities.json', 'w') as stream:
        ip_json.dump(dict(version=ip_engine.version_only, input_mask=ip_has_mask), stream)
    class IPPerson(object):
        @property
        def name(self):
            # This fixture detects an extra eager substitution by the shim.
            # The engine may rebuild Text; every evaluation still must belong
            # to the SDK's real Text.set_text call, not another observer.
            frame = ip_sys._getframe(1)
            native = False
            for unused in range(20):
                if frame is None:
                    break
                if (frame.f_code.co_name == 'set_text' and
                        type(frame.f_locals.get('self')) is ip_engine.text.text.Text):
                    native = True
                    break
                frame = frame.f_back
            ip_evaluations.append([ip_case, native])
            return 'Ava'
    ip_person = IPPerson()

    def ip_observe():
        if ip_case is None:
            return
        # Owned fixture only: walk the engine's rendered scene independently of
        # every vnflight observer. Do not call Text.update or substitutions.
        pending = [(widget, [], None) for widget in ip_engine.game.interface.old_scene.values()]
        seen = set()
        texts = []
        inputs = []
        text_paths = []
        input_paths = []
        owner = renpy.get_screen('input') if ip_case != 'bare' else None
        while pending:
            widget, path, screen_owner = pending.pop()
            if id(widget) in seen:
                continue
            seen.add(id(widget))
            path = path + [type(widget).__module__ + '.' + type(widget).__name__]
            if type(widget) is ip_engine.display.screen.ScreenDisplayable:
                screen_owner = widget
            location = dict(path=path, owner=id(screen_owner) if screen_owner is not None else None)
            if type(widget) is ip_engine.text.text.Text:
                raw = widget.text_parameter
                raw = raw[0] if isinstance(raw, (ip_builtins.list, ip_builtins.tuple)) and len(raw) == 1 else raw
                if isinstance(raw, ip_strings) and (raw == ip_raw_prompt or ip_case == 'interpolated' and raw == '[prompt]'):
                    texts.append(''.join(widget.text))
                    text_paths.append(location)
            if type(widget) is ip_engine.display.behavior.Input:
                inputs.append(widget)
                input_paths.append(location)
            # Frame.visit deliberately hides its image even though render()
            # renders this exact native child. Only this owned oracle follows
            # it; the production proof must continue to treat Frame as opaque.
            children = ([widget.style.child or widget.image]
                if type(widget) is ip_engine.display.imagelike.Frame else widget.visit())
            pending.extend((child, path, screen_owner) for child in children)
        owner_id = id(owner) if owner is not None else None
        if ((ip_case != 'bare' and owner is None)
                or any(location['owner'] != owner_id for location in input_paths)):
            return  # The previous scene has not drawn this input's owner yet.
        signature = (ip_case, tuple(texts))
        if inputs and signature not in ip_seen:
            ip_seen.add(signature)
            ip_mark(['structure', ip_case, text_paths, input_paths, owner_id])
            ip_mark(['drawn', ip_case, texts, list(ip_evaluations), len(inputs)])

    config.periodic_callbacks.append(ip_observe)

    def ip_input(case, prompt, **kwargs):
        global ip_case, ip_raw_prompt
        ip_case, ip_raw_prompt = case, prompt
        ip_mark(['ready', case])
        value = renpy.input(prompt, **kwargs)
        ip_mark(['returned', case, value, list(ip_evaluations)])
        ip_case = None
        return value

init 10:
    screen input(prompt):
        key 'K_ESCAPE' action Return('native-cancel')
        vbox:
            align (0.5, 0.5)
            if ip_case == 'interpolated':
                text '[prompt]' id 'prompt'
            elif ip_case == 'wrapped':
                add Frame(Text(prompt), 4, 4)
            elif ip_case != 'missing':
                text prompt id 'prompt'
            if ip_case == 'ambiguous':
                text prompt
            input id 'input'

translate ip_fixture strings:
    old 'Name for [ip_person.name]?'
    new 'Nom pour [ip_person.name]?'

label main_menu:
    $ ui.interact()
    jump main_menu

label start:
    $ renpy.change_language('ip_fixture')
    $ ip_input('translated', 'Name for [ip_person.name]?')
    $ ip_input('escaped', 'Literal [[ip_person.name]')
    $ config.new_substitutions = False
    $ ip_input('unsubstituted', 'Keep [ip_person.name]')
    $ config.new_substitutions = True
    if ip_has_mask:
        $ ip_input('masked', 'Owned masked prompt', default='owned-default-secret', mask='*')
    $ ip_input('interpolated', 'Interpolated owned prompt')
    $ ip_input('missing', '{b}Missing owned prompt{/b}')
    $ ip_input('wrapped', 'Wrapped owned prompt')
    $ ip_input('ambiguous', 'Ambiguous owned prompt')
    # Force the SDK's legacy ui.text/ui.input path without changing its code.
    python:
        ip_saved_screens = [(key, screen) for key, screen in ip_engine.display.screen.screens.items() if key[0] == 'input']
        for ip_key, ip_screen in ip_saved_screens:
            del ip_engine.display.screen.screens[ip_key]
    $ ip_input('bare', 'Name for [ip_person.name]?')
    python:
        for ip_key, ip_screen in ip_saved_screens:
            ip_engine.display.screen.screens[ip_key] = ip_screen
    $ ip_mark(['complete', list(ip_evaluations), ip_engine.version_only])
    menu:
        'Finish owned input prompt check':
            return
        'Stay here':
            jump start
