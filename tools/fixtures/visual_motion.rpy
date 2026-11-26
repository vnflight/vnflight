# Owned shapes and text only. Explicit capture-only experiment, never shipped to games.
init -10001 python:
    import os as vm_os
    import json as vm_json
    import renpy as vm_engine
    vm_engine.safe_mode_checked = True
    config.save_directory = None
    with open(vm_os.environ['OWNED_DIFFERENTIAL_ROOT'] + '/marks.json', 'w') as vm_f:
        vm_json.dump({'cases': [{'case': 'visual_motion', 'complete': False}]}, vm_f)

# The shim installs its screenshot observer at init 999. Hook it afterwards.
init 1000 python:
    import vnf_motion_recorder as vm_module
    import vnf_motion_runtime as vm_runtime_module
    with open(renpy.loader.transfn('motion_config.json')) as vm_f:
        vm_config = vm_json.load(vm_f)
    vm_readback = vm_config.pop('readback', True)
    vm_runtime_captures = vm_config.pop('runtime_captures', False)
    vm_deliver = vm_config.pop('deliver_selected', False)
    vm_boundary_checks = vm_config.pop('boundary_checks', False)
    vm_open_boundary = vm_config.pop('open_boundary', False)
    vm_module.inside_private_input = False
    vm_module.publisher = None
    if vm_deliver:
        import vnf_motion_publisher as vm_publisher_module
        vm_mailbox = vm_os.path.join(vm_os.environ['OWNED_DIFFERENTIAL_ROOT'], 'motion-mailbox')
        vm_os.makedirs(vm_mailbox)
        def vm_send(event):
            result = _vnf_client._queue_screenshot('/event', event, wait=True)
            kind = _vnf_client._delivery_result_kind(result)
            if kind != 'accepted':
                raise RuntimeError('Motion delivery not acknowledged: ' + str(kind))
            return 'acknowledged'
        vm_module.publisher = vm_publisher_module.FixturePublisher(vm_mailbox, vm_send)
        vm_module.publisher.thread.start()
    vm_module.tracker = None
    vm_module.current = None
    vm_module.segments = []
    vm_module.phase = None
    vm_module.boundary_sequence = 0
    # Threads, locks and recorders are live module state, never saved/rolled back.
    def vm_boundary_context(context):
        if not vm_boundary_checks:
            return
        value = (context['shim_instance'], context['timeline_serial'], context['input_masked'])
        if value != getattr(vm_module, 'last_boundary_context', None):
            target = vm_os.path.join(vm_os.environ['OWNED_DIFFERENTIAL_ROOT'], 'motion-context.json')
            with open(target, 'w') as stream:
                vm_json.dump(context, stream)
            vm_module.last_boundary_context = value

    vm_original_after_draw = _vnf_screenshot_after_draw
    vm_transform_module = getattr(renpy.display, 'transform', None) or renpy.display.motion
    vm_atl_type = vm_transform_module.ATLTransform
    vm_original_render = vm_atl_type.render

    def vm_render(transform, *args, **kwargs):
        result = vm_original_render(transform, *args, **kwargs)
        if vm_module.tracker is not None:
            vm_module.tracker.rendered(transform, predicting=renpy.display.predict.predicting)
        return result

    vm_atl_type.render = vm_render

    def vm_grab():
        if vm_open_boundary and vm_module.inside_private_input:
            # Independent probe tripwire at pixel access. Never capture input.
            with open(vm_os.path.join(vm_os.environ['OWNED_DIFFERENTIAL_ROOT'], 'unexpected-readback'), 'w') as stream:
                stream.write('readback attempted')
            raise AssertionError('Motion readback inside owned masked input')
        if not vm_readback:
            return None
        if hasattr(renpy.exports, 'screenshot_to_bytes'):
            return renpy.exports.screenshot_to_bytes((640, 360))
        return _vnf_legacy_screenshot_bytes((640, 360))

    def vm_after_draw(interface):
        vm_original_after_draw(interface)
        request = globals().get('_vnf_request')
        context = dict(timeline_serial=_vnf_runtime.timeline_serial,
            shim_instance=_vnf_client._source_id,
            input_masked=bool(getattr(getattr(request, 'poll_scope', None), 'input_masked', False)
                or (getattr(request, 'input_delivery', None) or {}).get('masked')))
        story = getattr(_vnf_client, '_visual_last_story_id', None)
        if story:
            context['after_story_id'] = story
        else:
            context['before_story'] = True
        vm_boundary_context(context)
        if vm_module.publisher is not None:
            vm_module.publisher.observe(context)
        if vm_module.current is not None and interface is renpy.game.interface:
            if not (vnf_player.see_visuals and vnf_player.visual_motion):
                vm_end()
                return
            trace = vm_module.tracker.after_draw()
            vm_module.current.observe(_vnf_runtime.timeline_serial, vm_module.phase, vm_grab,
                runtime=trace['events'], force=vm_runtime_captures and trace['request_capture'], context=context,
                selection_hint=trace['selection_hint'])

    _vnf_screenshot_after_draw = vm_after_draw

    def vm_begin(name):
        if not (vnf_player.see_visuals and vnf_player.visual_motion):
            return
        vm_module.phase = name
        if vm_deliver:
            renpy.say(None, 'Owned motion phase: ' + name + '.', interact=False)
        vm_module.tracker = vm_runtime_module.RuntimeTracker(_vnf_clock,
            dict((n, getattr(renpy.atl, n)) for n in ('Block', 'Child', 'Interpolation', 'Repeat')))
        vm_module.current = vm_module.MotionRecorder(
            vm_os.path.join(vm_os.environ['OWNED_DIFFERENTIAL_ROOT'], 'motion', name),
            _vnf_clock, **vm_config)
        vm_module.segments.append(vm_module.current)

    def vm_end():
        if vm_module.current is not None and vm_module.current.started is not None:
            vm_module.current.finish('fixture_boundary')
            # Separate runtime trace: the PNG worker may already have closed its manifest.
            target = vm_os.path.join(vm_module.current.directory, 'runtime.json')
            with open(target + '.tmp', 'w') as vm_f:
                vm_json.dump(vm_module.tracker.report(), vm_f)
            vm_os.rename(target + '.tmp', target)
        vm_module.current = None
        vm_module.tracker = None

# Three owned colored frames; deliberately include an 80-ms middle frame.
image vm_frame_loop:
    Solid('#d04040', xsize=200, ysize=200)
    pause .40
    Solid('#40d040', xsize=200, ysize=200)
    pause .08
    Solid('#4040d0', xsize=200, ysize=200)
    pause .32
    repeat

transform vm_slide:
    xoffset -180
    linear 2.0 xoffset 180

transform vm_door(side=1):
    xoffset 0
    ease 3.0 xoffset (side * 320)

transform vm_orbit:
    rotate 0
    linear 2.0 rotate 360
    repeat

transform vm_transparent:
    alpha .1
    linear 1.5 alpha .85
    linear 1.5 alpha .1
    repeat

transform vm_blink:
    alpha 1.0
    .1
    alpha 0.0
    .1
    repeat

screen vm_test(kind):
    add Solid('#183048')
    text 'OWNED MOTION FIXTURE' align (.5, .08)
    if kind == 'one_shot':
        add Solid('#f0c080', xsize=80, ysize=80) align (.5, .5) at vm_slide
    elif kind == 'frame_loop':
        add 'vm_frame_loop' align (.5, .5)
    elif kind == 'opening':
        # Detailed one-shot: both moving geometry and changing occlusion.
        for i in range(24):
            add Solid('#405880' if i % 2 else '#d8b070', xsize=24, ysize=320) xpos (340 + i*24) ypos 160
        add Solid('#302820', xsize=300, ysize=340) xpos 340 ypos 150 at vm_door(-1)
        add Solid('#302820', xsize=300, ysize=340) xpos 640 ypos 150 at vm_door(1)
    elif kind == 'menu_loop':
        # The decision stays available while decorative motion continues.
        add Solid('#f0c080', xsize=160, ysize=160) align (.5, .45) at vm_orbit
        textbutton 'Owned available decision' align (.5, .85) action NullAction()
    elif kind == 'transparency':
        add Solid('#e8b8a0', xsize=250, ysize=300) align (.5, .5) at vm_transparent
    elif kind == 'expression':
        add Solid('#e8b8a0', xsize=200, ysize=220) align (.5, .5)
        add Solid('#202030', xsize=40, ysize=8) align (.5, .55) at vm_blink
    elif kind == 'text_only':
        text '{cps=12}Owned changing text over stationary scenery.' align (.5, .4)
        add Solid('#f0c080', xsize=8, ysize=30) align (.8, .7) at vm_blink

label main_menu:
    $ ui.interact()
    jump main_menu

label start:
    if vm_boundary_checks:
        jump vm_boundary_start
    $ vm_begin('frame_loop')
    show screen vm_test('frame_loop')
    $ renpy.pause(4.0, hard=True)
    $ vm_end()
    hide screen vm_test
    $ vm_begin('one_shot')
    show screen vm_test('one_shot')
    $ renpy.pause(4.0, hard=True)
    $ vm_end()
    hide screen vm_test
    $ vm_begin('opening')
    show screen vm_test('opening')
    $ renpy.pause(4.0, hard=True)
    $ vm_end()
    hide screen vm_test
    $ vm_begin('menu_loop')
    show screen vm_test('menu_loop')
    $ renpy.pause(4.0, hard=True)
    $ vm_end()
    hide screen vm_test
    $ vm_begin('transparency')
    show screen vm_test('transparency')
    $ renpy.pause(4.0, hard=True)
    $ vm_end()
    hide screen vm_test
    $ vm_begin('expression')
    show screen vm_test('expression')
    $ renpy.pause(4.0, hard=True)
    $ vm_end()
    hide screen vm_test
    $ vm_begin('text_only')
    show screen vm_test('text_only')
    $ renpy.pause(4.0, hard=True)
    $ vm_end()
    hide screen vm_test
    menu:
        'Owned motion fixture complete.'
        'Keep the fixture open':
            jump start

# Real save/load/rollback exercise, using only the fixture's private save folder.
label vm_boundary_start:
    scene expression Solid('#183048')
    $ renpy.say(None, 'Owned checkpoint before motion.', interact=False)
    menu:
        "Owned boundary decision."
        "Start owned motion":
            pass
        "Stay at owned checkpoint":
            jump vm_boundary_start
    $ vm_module.boundary_sequence += 1
    $ vm_begin('boundary_%d' % vm_module.boundary_sequence)
    show screen vm_test('frame_loop')
    if vm_open_boundary:
        menu:
            "Owned animation in progress."
            "Open owned masked input":
                $ vm_module.inside_private_input = True
                $ renpy.input('Owned private prompt', default='', mask='*')
                $ vm_module.inside_private_input = False
                $ vm_end()
                hide screen vm_test
                jump vm_boundary_start
            "Finish owned animation":
                pass
    $ renpy.pause(4.0, hard=True)
    $ vm_end()
    hide screen vm_test
    $ renpy.say(None, 'Owned checkpoint after motion.', interact=False)
    menu:
        "Owned boundary complete."
        "Return to owned checkpoint":
            jump vm_boundary_start
        "Keep this owned checkpoint":
            jump vm_boundary_hold

label vm_boundary_hold:
    $ renpy.pause(1.0, hard=True)
    jump vm_boundary_hold
