"""The native gate process factory: sync helpers and MCP share one Job."""
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from functools import wraps
import subprocess
import sys

# Gate entrypoints and pytest import this package under two roots.
sys.modules.setdefault('tools.native_differential.spawn' if __name__ == 'native_differential.spawn'
                       else 'native_differential.spawn', sys.modules[__name__])

_guard_owners = set()
_factory_call = ContextVar('native_gate_process_factory', default=False)
GUARDED_SPAWN_EVENTS = frozenset({
    'subprocess.Popen', '_winapi.CreateProcess', 'os.exec', 'os.fork', 'os.forkpty',
    'os.system', 'os.spawn', 'os.posix_spawn', 'os.startfile', 'os.startfile/2',
})


def _audit_spawn(event, args):
    # Audit the operation, so aliases, getattr and os.popen cannot evade it.
    if (_guard_owners and not _factory_call.get() and
            event in GUARDED_SPAWN_EVENTS):
        raise RuntimeError('Gate process creation must use native_differential.spawn')


sys.addaudithook(_audit_spawn)


@contextmanager
def factory_call():
    # This exemption belongs to the calling thread/context. A new thread must
    # enter the factory itself. Direct ctypes system calls emit no audit event;
    # this guard catches accidental bypasses, it is not a security sandbox.
    token = _factory_call.set(True)
    try:
        yield
    finally:
        _factory_call.reset(token)


@contextmanager
def process_guard():
    owner = object()
    _guard_owners.add(owner)
    try:
        yield
    finally:
        _guard_owners.discard(owner)


def guard_process_creation(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        with process_guard():
            return function(*args, **kwargs)
    return guarded


class GateSpawns:
    def _ensure_job(self):
        if self.job is None:
            from .job import WindowsJob
            self._start_process_census()
            self.job = WindowsJob(self.report)
        return self.job

    def spawn(self, *args, **kwargs):
        job = self._ensure_job()
        with factory_call():
            return job.popen(*args, register=self.capture, **kwargs)

    def run(self, args, *, input=None, capture_output=False, timeout=None, check=False, **kwargs):
        if capture_output:
            if 'stdout' in kwargs or 'stderr' in kwargs:
                raise ValueError('capture_output conflicts with stdout/stderr')
            kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if input is not None:
            if 'stdin' in kwargs:
                raise ValueError('input conflicts with stdin')
            kwargs['stdin'] = subprocess.PIPE
        with self.spawn(args, **kwargs) as child:
            try:
                stdout, stderr = child.communicate(input, timeout=timeout)
            except subprocess.TimeoutExpired as original:
                # A CLI descendant can inherit these pipes after its parent
                # exits. End the whole contained case before draining them.
                try:
                    self.job.finish()
                except Exception as exc:
                    self.report.setdefault('process_cleanup_errors', []).append(repr(exc))
                if child.poll() is None:
                    child.kill()
                try:
                    stdout, stderr = child.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    raise original from None
                raise subprocess.TimeoutExpired(args, timeout, output=stdout, stderr=stderr) from None
            except BaseException:
                try:
                    self.job.finish()
                except Exception as exc:
                    self.report.setdefault('process_cleanup_errors', []).append(repr(exc))
                if child.poll() is None:
                    child.kill()
                try:
                    child.wait(timeout=10)
                except Exception as exc:
                    self.report.setdefault('process_cleanup_errors', []).append(repr(exc))
                raise
            if check and child.returncode:
                raise subprocess.CalledProcessError(child.returncode, args, output=stdout, stderr=stderr)
            return subprocess.CompletedProcess(args, child.returncode, stdout, stderr)

    @asynccontextmanager
    async def mcp_client(self, parameters, *, errlog):
        """Use MCP's transport with our pre-execution process ownership.

        MCP otherwise assigns its own Job before a bootstrap can join ours;
        Windows cannot combine those unrelated, populated Job hierarchies.
        This sequential gate substitutes only the process factory during
        connection setup, using MCP's supported synchronous-process wrapper.
        """
        import mcp.client.stdio as stdio
        from mcp.os.win32.utilities import FallbackProcess
        self._ensure_job()  # Refuse unsupported hosts before launching anything.
        original = stdio._create_platform_compatible_process
        async def create(command, args, env=None, errlog=None, cwd=None):
            child = self.spawn([command, *args], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=errlog, env=env, cwd=cwd,
                bufsize=0, creationflags=subprocess.CREATE_NO_WINDOW)
            return FallbackProcess(child)
        stdio._create_platform_compatible_process = create
        try:
            async with stdio.stdio_client(parameters, errlog=errlog) as streams:
                stdio._create_platform_compatible_process = original
                yield streams
        finally:
            if stdio._create_platform_compatible_process is create:
                stdio._create_platform_compatible_process = original

    @contextmanager
    def contain_spawns(self, *modules):
        """Wrap only the fixture's known launch modules, not global subprocess."""
        ledger = self
        class Proxy:
            def __init__(self, original): self.original = original
            def __getattr__(self, name):
                return {'Popen': ledger.spawn, 'run': ledger.run, 'call': ledger.call,
                        'check_call': ledger.check_call, 'check_output': ledger.check_output}.get(
                            name, getattr(self.original, name))
        previous = []
        try:
            for module in modules:
                previous.append((module, module.subprocess))
                module.subprocess = Proxy(module.subprocess)
            with process_guard():
                yield
        finally:
            for module, original in reversed(previous):
                module.subprocess = original

    def call(self, args, **kwargs):
        return self.run(args, **kwargs).returncode

    def check_call(self, args, **kwargs):
        return self.run(args, check=True, **kwargs).returncode

    def check_output(self, args, **kwargs):
        if 'stdout' in kwargs:
            raise ValueError('stdout is controlled by check_output')
        return self.run(args, stdout=subprocess.PIPE, check=True, **kwargs).stdout
