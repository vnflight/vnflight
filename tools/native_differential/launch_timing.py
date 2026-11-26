"""Measure owned fixture materialization in the real CLI, without product edits.

Only the launch subprocess is observed, never the game or its action deadlines.
An entry record survives a killed CLI; an unwound record includes elapsed time,
not a claim that materialization or launch succeeded. CLI output/exit stay intact.

The observer must not slow the launch it measures. A Python-level profile hook
runs on every call and stretched the CLI enough to trip its 5 s credential-lock
waits with four native workers. sys.monitoring (3.12+) disables itself for every
other function after its first call and watches returns only while the target
runs; older interpreters keep the profile hook.
"""
import json
from pathlib import Path
import runpy
import sys
import time

_TARGET_NAME = 'materialize_plan'
# The package module in a checkout; the flat runtime module in dist/.
_TARGET_MODULES = ('vnflight.launch_isolation', '_vnflight_runtime')


def _is_target(code, module_name):
    return code.co_name == _TARGET_NAME and module_name in _TARGET_MODULES


def _record(timing_path, **fields):
    timing_path.write_text(json.dumps(dict(started=True, **fields)), encoding='utf-8')


def _observe_with_monitoring(timing_path, run):
    monitoring = sys.monitoring
    tool = monitoring.PROFILER_ID
    events = monitoring.events
    monitoring.use_tool_id(tool, 'vnflight-launch-timing')
    active = []
    targets = set()

    def frame_module():
        # The callback runs in its own frame; the monitored code is one above.
        frame = sys._getframe(2)
        return frame.f_globals.get('__name__')

    def on_start(code, offset):
        if code in targets or (code.co_name == _TARGET_NAME and _is_target(code, frame_module())):
            targets.add(code)
            if not active:
                _record(timing_path, unwound=False)
                monitoring.set_events(tool, events.PY_START | events.PY_RETURN | events.PY_UNWIND)
            active.append(time.monotonic())
            return None
        return monitoring.DISABLE

    def finish():
        start = active.pop()
        if not active:
            _record(timing_path, unwound=True, seconds=time.monotonic() - start)
            monitoring.set_events(tool, 0)

    def on_return(code, offset, value):
        if code not in targets:
            return monitoring.DISABLE  # a local event: off for this code from now on
        if active:
            finish()
        return None

    def on_unwind(code, offset, exception):
        # Not a local event (cannot be disabled); enabled only while the target runs.
        if code in targets and active:
            finish()

    monitoring.register_callback(tool, events.PY_START, on_start)
    monitoring.register_callback(tool, events.PY_RETURN, on_return)
    monitoring.register_callback(tool, events.PY_UNWIND, on_unwind)
    monitoring.set_events(tool, events.PY_START)
    try:
        run()
    finally:
        monitoring.set_events(tool, 0)
        for event in (events.PY_START, events.PY_RETURN, events.PY_UNWIND):
            monitoring.register_callback(tool, event, None)
        monitoring.free_tool_id(tool)



def _observe_with_profile(timing_path, run):
    if sys.getprofile() is not None:
        raise RuntimeError('Launch timing cannot replace an existing profiler')
    active = []

    def profile(frame, event, arg):
        if not _is_target(frame.f_code, frame.f_globals.get('__name__')):
            return
        if event == 'call':
            _record(timing_path, unwound=False)
            active.append((frame, time.monotonic()))
        elif event == 'return' and active and active[-1][0] is frame:
            _, start = active.pop()
            sys.setprofile(None)
            _record(timing_path, unwound=True, seconds=time.monotonic() - start)

    sys.setprofile(profile)
    try:
        run()
    finally:
        sys.setprofile(None)


def main():
    timing_path, artifact = Path(sys.argv[1]), sys.argv[2]
    original_argv = sys.argv
    observe = (_observe_with_monitoring if hasattr(sys, 'monitoring')
               and sys.monitoring.get_tool(sys.monitoring.PROFILER_ID) is None else _observe_with_profile)
    try:
        sys.argv = [artifact, *original_argv[3:]]
        observe(timing_path, lambda: runpy.run_path(artifact, run_name='__main__'))
    finally:
        sys.argv = original_argv


if __name__ == '__main__':
    main()
