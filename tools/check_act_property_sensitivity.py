"""Run the experimental model against deliberately broken bridge policies.

No source files are changed. Each patch is restored after its run. A surviving
mutation fails this check; a killed mutation prints Hypothesis's minimal trace.
Run from the repo root: python tools/check_act_property_sensitivity.py
Historical checks (test files stay current; only production imports change):
    python tools/check_act_property_sensitivity.py --source-tree ../old --baseline
    python tools/check_act_property_sensitivity.py --source-tree ../old --public
"""
from pathlib import Path
import argparse
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
mode = parser.add_mutually_exclusive_group()
mode.add_argument("--baseline", action="store_true", help="Run the unmodified bridge instead of mutations")
mode.add_argument("--public", action="store_true", help="Run generated public play loops")
parser.add_argument("--source-tree", type=Path, default=ROOT, help="Production source tree; tests always come from this checkout")
parser.add_argument("--examples", type=int, default=150, help="Bridge histories (public test uses its own short budget)")
args = parser.parse_args()
source = (args.source_tree.resolve() / "src")
if not (source / "vnflight" / "bridge.py").is_file():
    parser.error("--source-tree must contain src/vnflight/bridge.py")
if args.source_tree.resolve() != ROOT and not (args.baseline or args.public):
    parser.error("Historical checks require --baseline or --public")
sys.path[:0] = [str(source), str(ROOT / "tests")]

from hypothesis import settings
from hypothesis.stateful import run_state_machine_as_test
from test_act_lifecycle_properties import ActLifecycle
from vnflight.bridge import GameState
import vnflight.bridge

assert Path(vnflight.bridge.__file__).resolve().is_relative_to(source)


original = GameState._act_decision_current_locked


def refuse_everything(self, command, **kwargs):
    return False


def recheck_surface_after_dispatch(self, command, **kwargs):
    kwargs["dispatched"] = False
    return original(self, command, **kwargs)


def accept_everything(self, command, **kwargs):
    return True


if __name__ == "__main__":
    print("Production source:", vnflight.bridge.__file__, flush=True)
    run_settings = settings(max_examples=args.examples, stateful_step_count=50,
        deadline=None, database=None, derandomize=True, report_multiple_bugs=False)
    started = time.perf_counter()
    if args.public:
        from test_public_play_properties import test_returned_numbers_remain_playable
        test_returned_numbers_remain_playable()
        print("PASS: public play loops, %.2fs" % (time.perf_counter() - started))
        sys.exit(0)
    if args.baseline:
        run_state_machine_as_test(ActLifecycle, settings=run_settings)
        print("PASS: baseline, max_examples=%d, %.2fs" % (args.examples, time.perf_counter() - started))
        sys.exit(0)
    for mutation in (refuse_everything, recheck_surface_after_dispatch, accept_everything):
        with patch.object(GameState, "_act_decision_current_locked", mutation):
            try:
                run_state_machine_as_test(ActLifecycle, settings=run_settings)
            except AssertionError as error:
                print("\nKILLED:", mutation.__name__)
                print("\n".join(getattr(error, "__notes__", [])))
            else:
                raise AssertionError("Mutation survived: " + mutation.__name__)
    print("PASS: all three mutations detected, %.2fs" % (time.perf_counter() - started))
