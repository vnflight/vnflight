# Owned fixture: no game-specific screens, assets, labels or callbacks.
init -10001 python:
    import os as dd_os
    import json as dd_json
    import renpy as dd_engine
    dd_engine.safe_mode_checked = True
    config.save_directory = None
    dd_root = dd_os.environ['OWNED_DIFFERENTIAL_ROOT']
    dd_marks = []
    def dd_mark(row):
        dd_marks.append(row)
        with open(dd_root + '/dismissal.json', 'w') as f:
            dd_json.dump(dd_marks, f)
    with open(dd_root + '/marks.json', 'w') as f:
        dd_json.dump({'cases': [{'case': 'native_dismissal', 'complete': False}]}, f)

screen dd_document(nested=False):
    text 'Owned document: click outside to continue.' align (0.5, 0.1)
    button:
        align (0.5, 0.5)
        xsize 500
        ysize 350
        background '#446'
        action NullAction()
        text 'Owned inert document' align (0.5, 0.5)
    if nested:
        textbutton 'Open nested check' action Function(renpy.call_in_new_context, 'dd_nested')

image owned_transformed_caption = Transform(Text('Owned named transform caption.'))

screen dd_cover():
    modal True
    textbutton 'Close owned cover' action Hide('dd_cover') align (0.5, 0.5)

screen dd_viewer():
    viewport id 'owned_document':
        align (0.5, 0.5)
        xsize 500
        ysize 350
        mousewheel True
        draggable False
        vbox:
            for i in range(24):
                text 'Owned document row %d' % i
    vbar value YScrollValue('owned_document') align (0.8, 0.5) ysize 350

screen dd_nested_screen():
    modal True
    textbutton 'Return from nested check' action Return('nested') align (0.5, 0.5)

screen dd_callback_screen():
    textbutton 'End callback check' action Return('callback') align (0.5, 0.8)

screen dd_interceptor():
    key 'mouseup_1' action NullAction()
    textbutton 'Remove owned interceptor' action Hide('dd_interceptor') align (0.5, 0.8)

screen dd_modern():
    add renpy.display.behavior.DismissBehavior(action=Return('modern'))

label main_menu:
    $ ui.interact()
    jump main_menu

label dd_nested:
    $ dd_mark(['nested', 'ready'])
    call screen dd_nested_screen
    $ dd_mark(['nested', _return])
    return

label start:
    $ dd_mark(['afm', 'ready'])
    $ ui.saybehavior()
    $ dd_result = ui.interact()
    $ dd_mark(['afm', 'returned', dd_result])
    show owned_transformed_caption
    show screen dd_document
    $ dd_mark(['document', 'ready'])
    $ ui.saybehavior()
    $ dd_result = ui.interact(type='pause')
    $ dd_mark(['document', 'returned', dd_result])
    hide owned_transformed_caption
    hide screen dd_document
    show screen dd_viewer
    $ dd_mark(['viewer', 'ready'])
    $ _dismiss_pause = False
    $ ui.saybehavior(afm=' ')
    $ dd_result = ui.interact(type='pause')
    $ _dismiss_pause = True
    $ dd_mark(['viewer', 'returned', dd_result])
    hide screen dd_viewer
    show screen dd_document
    show screen dd_cover
    $ dd_mark(['cover', 'ready'])
    $ ui.saybehavior()
    $ dd_result = ui.interact()
    $ dd_mark(['cover', 'returned', dd_result])
    show screen dd_document(nested=True)
    $ dd_mark(['parent', 'ready'])
    $ ui.saybehavior()
    $ dd_result = ui.interact()
    $ dd_mark(['parent', 'returned', dd_result])
    show screen dd_document
    show screen dd_callback_screen
    $ dd_mark(['callback', 'ready'])
    $ ui.saybehavior(allow_dismiss=lambda: False)
    $ dd_result = ui.interact()
    $ dd_mark(['callback', 'returned', dd_result])
    hide screen dd_callback_screen
    show screen dd_interceptor
    $ dd_mark(['interceptor', 'ready'])
    $ ui.saybehavior()
    $ dd_result = ui.interact(type='pause')
    $ dd_mark(['interceptor', 'returned', dd_result])
    if hasattr(renpy.display.behavior, 'DismissBehavior'):
        $ dd_mark(['modern', 'ready'])
        call screen dd_modern
        $ dd_mark(['modern', 'returned', _return])
    hide screen dd_document
    $ dd_mark(['complete'])
    menu:
        'Finish owned dismissal check':
            return
        'Stay here':
            jump start
