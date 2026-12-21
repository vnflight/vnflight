"""Content-addressed native baselines. Never cache CLI/MCP execution.

The only omitted native inputs are per-run output/save paths: the owned fixture
starts with private empty saves and its oracle compares semantic marks, not paths.
Engine trees are limited to engine code/binaries; commercial game/ is never read.
"""
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

from .oracle import validate_native
from .renderer import validate_renderer_evidence


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode('ascii')


def value_hash(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def file_hash(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def tree_hash(path, *, source_only=False):
    root = Path(path).resolve()
    if not root.is_dir():
        raise ValueError('Missing baseline dependency directory: ' + str(root))
    rows = []
    for child in sorted(root.rglob('*')):
        if source_only and ('__pycache__' in child.relative_to(root).parts or child.suffix == '.pyc'):
            continue
        if child.is_symlink():
            raise ValueError('Baseline dependency symlinks require an explicit supported input contract')
        if child.is_file():
            rows.append([child.relative_to(root).as_posix(), file_hash(child)])
    return value_hash(rows)


def native_environment(environment):
    """Inputs used by owned fixtures, Python/DLL loading and native rendering.

    Tokens, editor/session identifiers and shell bookkeeping cannot affect these
    offline fixtures. Keep runtime/renderer/locale overrides explicitly.
    """
    names = {'PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'USERPROFILE',
             'APPDATA', 'LOCALAPPDATA', 'LANG', 'LANGUAGE', 'TZ'}
    prefixes = ('RENPY_', 'SDL_', 'SDL2_', 'PYTHON', 'LC_', 'GL_', 'MESA_',
                'ANGLE_', 'EGL_', '__GL_', 'VK_')
    result = {key.upper(): value for key, value in environment.items()
              if key.upper() in names or key.upper().startswith(prefixes)}
    result['PYTHONIOENCODING'] = 'utf-8'  # Run's explicit native override.
    return result


def host_identity(*, private_worker=False):
    if os.name != 'nt':
        raise ValueError('Native baseline caching requires the validated Windows host adapter')
    # Preserve renderer/driver identity, but a reboot alone changes no fixture
    # semantics. Unknown display facts disable reuse.
    command = ('[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; '
               '$videoInfo = @(Get-CimInstance Win32_VideoController | '
               'Select-Object PNPDeviceID,DriverVersion,VideoModeDescription); '
               '@{video=$videoInfo} | ConvertTo-Json -Depth 5 -Compress')
    from .spawn import factory_call
    with factory_call():  # Fixed read-only renderer metadata query.
        result = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', command],
                                check=True, capture_output=True, text=True, encoding='utf-8-sig', timeout=30)
    display = json.loads(result.stdout)
    if not display.get('video'):
        raise ValueError('Incomplete native display identity')
    environment = native_environment(os.environ)
    if private_worker:
        # The coordinator creates an empty profile per engine worker. Its random
        # output location cannot affect native behavior; its *private* status can.
        # Normalize only these exact provisioned paths, never ambient profiles or
        # renderer/runtime inputs. Older ambient-profile baselines cannot match.
        root = Path(os.environ['VNFLIGHT_NATIVE_WORKER_ROOT']).resolve()
        for key, name in (('APPDATA', 'roaming'), ('LOCALAPPDATA', 'local'),
                          ('RENPY_PATH_TO_SAVES', 'saves'), ('RENPY_MULTIPERSISTENT', 'multipersistent')):
            expected = root / name
            if Path(os.environ[key]).resolve() != expected or not expected.is_dir():
                raise ValueError('Native worker profile is not isolated: ' + key)
            environment[key] = '<private-engine-worker>/' + name
    # platform.platform()/node() can fall back to an uncontained shell command
    # when Windows WMI is unavailable. These native APIs never start a process.
    version = sys.getwindowsversion()
    windows = dict(system='Windows', version=list(version.platform_version),
                   compatibility_version=[version.major, version.minor, version.build],
                   platform=version.platform, service_pack=version.service_pack,
                   service_pack_major=version.service_pack_major,
                   service_pack_minor=version.service_pack_minor,
                   suite_mask=version.suite_mask, product_type=version.product_type)
    return dict(platform=windows, machine=socket.gethostname(), display=display,
                desktop_mode='private' if os.environ.get('VNFLIGHT_NATIVE_DESKTOP') else 'shared',
                environment_sha256=value_hash(environment))


def baseline_inputs(core, engine, host):
    core = Path(core)
    executable = Path(engine['executable']).resolve()
    root = executable.parent
    # Include compiled modules and native libraries too: source-only hashes can
    # falsely reuse a baseline after replacing an SDK binary.
    return dict(schema=2, engine_config=engine, host=host,
        executable_sha256=file_hash(executable),
        bootstrap={p.name: file_hash(p) for p in sorted(root.iterdir()) if p.is_file()
                   and (p.name in ('renpy.py', executable.with_suffix('.py').name)
                        or p.suffix.lower() in ('.dll', '.pyd', '.zip'))},
        engine_sha256=tree_hash(root / 'renpy'), libraries_sha256=tree_hash(root / 'lib'),
        template_sha256=tree_hash(engine['template']),
        resources={key: tree_hash(value) for key, value in engine.get('resources', {}).items()},
        fixture_and_oracle_sha256=tree_hash(core / 'tools/native_differential', source_only=True),
        runner_sha256=file_hash(core / 'tools/run_native_differential.py'),
        default_config_sha256=file_hash(core / 'vnflight.default.json'))


class NativeBaselineCache:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)

    def key(self, inputs, case):
        return value_hash(dict(inputs=inputs, case=case))

    def load(self, inputs, case, *, renderer_path=None):
        key = self.key(inputs, case)
        path = self.directory / (key + '.json')
        try:
            envelope = json.loads(path.read_text(encoding='utf-8'))
            payload = envelope['payload']
            if envelope['sha256'] != value_hash(payload):
                return None
            if payload['inputs'] != inputs or payload['case'] != case:
                return None
            record = payload['record']
            if record.get('driver') != 'native':
                return None
            validate_native(record, case)
            verified = validate_renderer_evidence(inputs.get('engine_config', {}), record)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, AssertionError):
            return None
        if renderer_path is not None and verified:
            # A gate may outlive the run that populated this cache. Copy the
            # validated bytes, without reopening the old file or rewriting it.
            path = Path(renderer_path)
            with path.open('xb') as stream:
                stream.write(verified['interaction'])
            record['renderer']['observations']['interaction']['path'] = str(path.resolve())
        return dict(record, baseline_cache=dict(key=key, hit=True))

    def store(self, inputs, case, record):
        if record.get('driver') != 'native':
            raise ValueError('Only native baseline execution can be cached')
        validate_native(record, case)
        validate_renderer_evidence(inputs.get('engine_config', {}), record)
        record = {key: value for key, value in record.items() if key not in ('calls', 'baseline_cache')}
        payload = dict(inputs=inputs, case=case, record=record)
        envelope = dict(payload=payload, sha256=value_hash(payload))
        path = self.directory / (self.key(inputs, case) + '.json')
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.directory,
                                         prefix='baseline-', suffix='.tmp', delete=False) as stream:
            json.dump(envelope, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
            temporary = Path(stream.name)
        try:
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
