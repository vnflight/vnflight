"""Same-process baseline/candidate binding benchmark using verbatim SDK fixtures.

Run from the checkout with its test dependencies available. No native games or
game source are involved. Alternating sample order reduces warm-up/order bias.
"""
import argparse
import ast
import gc
import hashlib
import json
from pathlib import Path
import statistics
import subprocess
import sys
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from test_action_binding_snapshot import bound_surface, VERSIONS
from test_shim_static import _parse_rpy_source


def baseline_namespace(candidate, revision):
    source = subprocess.check_output(['git', 'show', revision + ':vnflight.rpy'], cwd=ROOT).decode('utf-8')
    tree = _parse_rpy_source(source, 'baseline.rpy')
    names = ('_vnf_binding_', '_vnf_capture_binding_', '_vnf_capture_action_binding',
             '_vnf_assess_action_binding', '_vnf_compare_action_binding',
             '_vnf_action_binding_fields', '_vnf_capture_sdk_action_types')
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name.startswith(names)]
    ns = dict(candidate.ns)
    ns['_vnf_runtime'] = SimpleNamespace(**vars(candidate.ns['_vnf_runtime']))
    exec(compile(ast.Module(body=nodes, type_ignores=[]), '<baseline-binding>', 'exec'), ns)
    registry = ns['_vnf_capture_sdk_action_types']()
    for name in ('Partial', 'Curry'):
        if hasattr(candidate.sdk, name): registry[getattr(candidate.sdk, name)] = name
    ns['_vnf_runtime'].action_binding_types = registry
    return ns


def workloads():
    class Big:
        def __init__(self):
            self.inv = [dict(name='i%d' % i, n=i) for i in range(200)]
            self.flags = dict(('f%d' % i, False) for i in range(50))
    class Wide:
        def __init__(self):
            for i in range(60): setattr(self, 'a%d' % i, i)
    return dict(big_object=Big(), wide_object=Wide(), dictionary_250={'k%d' % i: i for i in range(250)},
                scalar='Potion', scalar_list=list(range(200)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--baseline', default='557472f')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--iterations', type=int, default=40)
    parser.add_argument('--samples', type=int, default=5)
    args = parser.parse_args()
    report = dict(baseline=subprocess.check_output(['git', 'rev-parse', args.baseline], cwd=ROOT).decode().strip(),
                  candidate_shim_sha256=hashlib.sha256((ROOT / 'vnflight.rpy').read_bytes()).hexdigest(),
                  method='same process, alternating order, median milliseconds/call',
                  scope='Verbatim SDK action definitions executed on host Python; not native engine timing.',
                  python=sys.version, iterations=args.iterations, samples=args.samples, rows=[])
    gc.collect()
    for version in VERSIONS:
        p = bound_surface(version)
        namespaces = dict(baseline=baseline_namespace(p, args.baseline), candidate=p.ns)
        for workload, value in workloads().items():
            old, current = p.sdk.Function(p.use, value), p.sdk.Function(p.use, value)
            records = {tag: ns['_vnf_capture_action_binding'](old) for tag, ns in namespaces.items()}
            outcomes = {tag: ns['_vnf_assess_action_binding'](records[tag], current) for tag, ns in namespaces.items()}
            if len(set(outcomes.values())) != 1:
                raise AssertionError((version, workload, outcomes))
            for operation in ('capture', 'assess'):
                timings = {tag: [] for tag in namespaces}
                for sample in range(args.samples):
                    for tag in (('baseline', 'candidate') if sample % 2 == 0 else ('candidate', 'baseline')):
                        ns = namespaces[tag]
                        call = ((lambda: ns['_vnf_capture_action_binding'](old)) if operation == 'capture' else
                                (lambda: ns['_vnf_assess_action_binding'](records[tag], current)))
                        call()
                        started = time.perf_counter()
                        for _ in range(args.iterations): call()
                        timings[tag].append((time.perf_counter() - started) * 1000 / args.iterations)
                medians = {tag: statistics.median(samples) for tag, samples in timings.items()}
                row = dict(engine_fixture=version, workload=workload, operation=operation, outcome=outcomes['candidate'],
                           milliseconds=medians, speedup=medians['baseline'] / medians['candidate'], samples_ms=timings)
                report['rows'].append(row)
                print(version, workload, operation, '%.2fx' % row['speedup'], flush=True)
    args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__': main()
