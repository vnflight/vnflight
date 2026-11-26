# -*- coding: utf-8 -*-
"""Run the actual cleanup functions under SDK Python 2's exception semantics."""
from __future__ import print_function, unicode_literals
import io
import json
import os
import sys
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(sys.argv[0])))
from probe_rendered_text_py2 import Box, check, function


class ActionError(Exception):
    pass


class CleanupError(BaseException):
    pass


def main():
    root = os.path.dirname(os.path.dirname(os.path.abspath(sys.argv[0])))
    with io.open(os.path.join(root, 'vnflight.rpy'), encoding='utf-8') as stream:
        source = stream.read()
    results = []
    for prior in (False, True):
        for fails in (False, True):
            screen = Box(_current_screen='original')
            screen.push_current_screen = lambda owner: setattr(screen, '_current_screen', owner)
            def pop():
                raise CleanupError('native cleanup')
            screen.pop_current_screen = pop
            def action():
                if fails:
                    raise ActionError('native action')
            ns = dict(renpy=Box(display=Box(screen=screen), run=lambda fn: fn()), _vnf_sys_mod=sys)
            exec(compile(function(source, '_vnf_run_button_action'), 'shim-cleanup', 'exec'), ns)
            try:
                # Python 2 retains this handled exception in the caller frame.
                if prior:
                    try:
                        raise RuntimeError('handled engine IgnoreEvent')
                    except RuntimeError:
                        pass
                ns['_vnf_run_button_action'](action, 'button')
            except BaseException as exc:
                check(type(exc) is (ActionError if fails else CleanupError), repr(exc))
            else:
                raise AssertionError('Native cleanup was swallowed')
            check(screen._current_screen == 'original', screen._current_screen)
            results.append(dict(prior_handled=prior, action_error=fails))
    print(json.dumps(dict(passed=True, python=sys.version, cases=results)))


if __name__ == '__main__':
    main()
