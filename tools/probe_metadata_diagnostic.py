"""Standalone Python2/3 probe of the owned shim; never starts an engine."""
from __future__ import print_function
import io
import json
import sys
import textwrap

lines = io.open(sys.argv[1], encoding='utf-8').read().splitlines()
start = next(i for i, line in enumerate(lines) if line.startswith('    def _vnf_action_metadata_detail('))
end = start + 1
while end < len(lines) and (not lines[end].strip() or lines[end].startswith('        ')):
    end += 1
source = textwrap.dedent('\n'.join(lines[start:end]))
if '--negative' in sys.argv:
    source = source.replace('type(exc).__name__', 'str(exc)')
touched, logs = [], []
class HostileException(Exception):
    def __str__(self):
        touched.append('str')
        raise UnicodeError('exception value was formatted')
    __unicode__ = __str__
    __repr__ = __str__
    def __format__(self, spec):
        return self.__str__()
class Action(object):
    @property
    def value(self):
        raise HostileException(u'\u0110inh')
namespace = dict(_VNF_CONTROL_EXCEPTIONS=(), _vnf_time_monotonic=lambda: 10,
                 _vnf_action_metadata_log_after=[0], _vnf_log=logs.append)
exec(compile(source, '<actual owned metadata helper>', 'exec'), namespace)
result = namespace['_vnf_action_metadata_detail'](Action(), 'value')
if result is not None or touched or logs != ['Skipping action metadata Action.value (HostileException)']:
    raise RuntimeError('Metadata diagnostic converted an exception or changed its class-only result')
print(json.dumps(dict(result='passed', python=sys.version.split()[0], optimize=sys.flags.optimize,
                      exception_conversions=len(touched), diagnostic=logs[0])))
