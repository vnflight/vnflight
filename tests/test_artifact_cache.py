"""The entry point caches exactly the pinned runtime, with safe no-cache fallback."""
import hashlib
import importlib.util
import marshal
import os
from pathlib import Path
import py_compile
import subprocess
import sys

import pytest

from build_vnflight import ENTRY_POINT
from optional_tools import needs_tool


def artifact_pair(root, text):
    runtime = root / "_vnflight_runtime.py"
    source = text.encode()
    runtime.write_bytes(source)
    entry = root / "vnflight.py"
    entry.write_bytes(ENTRY_POINT.format(version="0.0.0",
        digest=hashlib.sha256(source).hexdigest()).encode())
    return entry, runtime, Path(importlib.util.cache_from_source(str(runtime)))


def invoke(entry, *before):
    env = dict(os.environ)
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    env.pop("PYTHONPYCACHEPREFIX", None)
    return subprocess.run([sys.executable, *before, str(entry)],
        cwd=entry.parent, env=env, capture_output=True, text=True, timeout=15)


SOURCE = 'def main():\n    print("first")\n'


def test_second_launch_uses_checked_hash_cache_without_compiling_runtime(tmp_path):
    entry, runtime, cache = artifact_pair(tmp_path, SOURCE)
    first = invoke(entry)
    assert first.returncode == 0 and first.stdout == "first\n", first.stderr
    assert cache.read_bytes()[4:8] == b"\x03\x00\x00\x00"
    code = """
import builtins, runpy, sys
original = builtins.compile
def guarded(source, filename, *args, **kwargs):
    if str(filename).endswith('_vnflight_runtime.py'):
        raise AssertionError('Runtime recompiled despite its valid cache')
    return original(source, filename, *args, **kwargs)
builtins.compile = guarded
runpy.run_path(sys.argv[1], run_name='__main__')
"""
    result = invoke(entry, "-c", code)
    assert result.returncode == 0 and result.stdout == "first\n", result.stderr


@pytest.mark.parametrize("no_write", [False, True])
def test_same_size_same_timestamp_edit_cannot_load_timestamp_cache(tmp_path, no_write):
    entry, runtime, cache = artifact_pair(tmp_path, SOURCE)
    py_compile.compile(str(runtime), doraise=True,
                       invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    before = cache.read_bytes()
    stamp = runtime.stat()
    artifact_pair(tmp_path, SOURCE.replace("first", "other"))
    os.utime(runtime, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    result = invoke(entry, *(["-B"] if no_write else []))
    assert result.returncode == 0 and result.stdout == "other\n", result.stderr
    if no_write:
        assert cache.read_bytes() == before
    else:
        assert cache.read_bytes()[4:8] == b"\x03\x00\x00\x00"


@pytest.mark.parametrize("mode", ["disabled", "unwritable", "corrupt"])
def test_cache_is_optional_and_not_part_of_the_release(mode, tmp_path):
    entry, runtime, cache = artifact_pair(tmp_path, SOURCE)
    if mode == "unwritable":
        cache.parent.write_text("a file prevents creating a cache directory")
    if mode == "corrupt":
        cache.parent.mkdir()
        cache.write_bytes(importlib.util.MAGIC_NUMBER + b"\x03\x00\x00\x00"
                          + importlib.util.source_hash(runtime.read_bytes()) + b"broken")
    result = invoke(entry, *(["-B"] if mode == "disabled" else []))
    assert result.returncode == 0 and result.stdout == "first\n", result.stderr
    if mode == "disabled":
        assert not cache.exists()


@pytest.mark.parametrize("missing", [False, True])
def test_mixed_or_missing_runtime_is_refused_before_any_body_executes(tmp_path, missing):
    entry, runtime, cache = artifact_pair(tmp_path, SOURCE)
    assert invoke(entry).returncode == 0  # a valid old cache must not bypass the pin
    if missing:
        runtime.unlink()
    else:
        runtime.write_text('raise AssertionError("must not execute")\n')
    result = invoke(entry)
    assert result.returncode != 0 and result.stdout == ""
    assert "restore" in result.stderr and "_vnflight_runtime.py" in result.stderr
    assert "AssertionError" not in result.stderr


@needs_tool('validation_gate.py')
def test_gate_prepares_a_cache_that_no_write_workers_can_use(tmp_path):
    from tools.validation_gate import prepare_runtime_cache
    dist = tmp_path / "dist"
    dist.mkdir()
    entry, runtime, cache = artifact_pair(dist, SOURCE)
    result = prepare_runtime_cache(tmp_path)
    assert result["ready"] is True and Path(result["path"]) == cache
    assert result["runtime_sha256"] == hashlib.sha256(runtime.read_bytes()).hexdigest()
    assert cache.read_bytes()[4:8] == b"\x03\x00\x00\x00"
    # The worker obeys -B but need not compile the runtime.
    code = """
import builtins, runpy, sys
original = builtins.compile
def guarded(source, filename, *args, **kwargs):
    if str(filename).endswith('_vnflight_runtime.py'):
        raise AssertionError('Gate worker compiled its prewarmed runtime')
    return original(source, filename, *args, **kwargs)
builtins.compile = guarded
runpy.run_path(sys.argv[1], run_name='__main__')
"""
    run = invoke(entry, "-B", "-c", code)
    assert run.returncode == 0 and run.stdout == "first\n", run.stderr


@needs_tool('validation_gate.py')
def test_gate_cache_failure_is_optional(tmp_path):
    from tools.validation_gate import prepare_runtime_cache
    dist = tmp_path / "dist"
    dist.mkdir()
    entry, runtime, cache = artifact_pair(dist, SOURCE)
    cache.parent.write_text("no cache directory can be created")
    result = prepare_runtime_cache(tmp_path)
    assert result["ready"] is False and result["error"]
    assert invoke(entry, "-B").returncode == 0


@pytest.mark.parametrize("no_write", [False, True])
@pytest.mark.parametrize("broken", ["truncated", "system_error"])
def test_bad_cache_body_falls_back_and_is_repaired_when_writable(tmp_path, no_write, broken):
    entry, runtime, cache = artifact_pair(tmp_path, SOURCE)
    assert invoke(entry).returncode == 0
    header = cache.read_bytes()[:16]
    if broken == "system_error":
        body = bytearray(marshal.dumps(compile("x = 1", "<fixture>", "exec")))
        # A negative argument count is rejected by CodeType with SystemError.
        # Keep the cache's valid hash header: this exercises decoding, not staleness.
        body[1:5] = b"\xff" * 4
    else:
        body = b""
    damaged = header + body
    cache.write_bytes(damaged)
    result = invoke(entry, *(["-B"] if no_write else []))
    assert result.returncode == 0 and result.stdout == "first\n", result.stderr
    if no_write:
        assert cache.read_bytes() == damaged
    else:
        assert cache.read_bytes() != damaged
        # A later worker may forbid compilation altogether; repair must persist.
        result = invoke(entry, "-B", "-c", """
import builtins, runpy, sys
original = builtins.compile
def guarded(source, filename, *args, **kwargs):
    if str(filename).endswith('_vnflight_runtime.py'):
        raise AssertionError('Corrupt cache was not repaired')
    return original(source, filename, *args, **kwargs)
builtins.compile = guarded
runpy.run_path(sys.argv[1], run_name='__main__')
""")
        assert result.returncode == 0 and result.stdout == "first\n", result.stderr


def test_system_error_in_runtime_is_not_reexecuted(tmp_path):
    entry, _, _ = artifact_pair(tmp_path, """
from pathlib import Path
marker = Path(__file__).with_name('executions')
marker.write_text(marker.read_text() + 'x' if marker.exists() else 'x')
raise SystemError('runtime error, not a broken cache')
""")
    result = invoke(entry)
    assert result.returncode != 0 and "runtime error" in result.stderr
    assert (tmp_path / "executions").read_text() == "x"
