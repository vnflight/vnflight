"""Run an owned Python fixture with a configured interpreter, without a game."""
import os
from pathlib import Path
import platform
import sys

import pytest


def sdk_directory(version):
    root = Path(os.environ.get('VNFLIGHT_SDK_ROOT', Path(__file__).resolve().parents[2]))
    return root / ('renpy-' + version + '-sdk')


def sdk_python(version):
    """Use the requested SDK's own interpreter for this host, never another SDK."""
    sdk = sdk_directory(version)
    if not sdk.is_dir() and not os.environ.get('VNFLIGHT_SDK_ROOT'):
        pytest.skip('SDK integration fixture is not installed: ' + str(sdk))
    assert sdk.is_dir(), 'Configured SDK is missing: ' + str(sdk)
    legacy = version.startswith('6.')
    prefix = '' if legacy else ('py2-' if version.startswith('7.') else 'py3-')
    machine = platform.machine().lower()
    arch = {'amd64': 'x86_64', 'x86_64': 'x86_64',
            'x86': 'i686', 'i386': 'i686', 'i686': 'i686',
            'arm64': 'aarch64', 'aarch64': 'aarch64'}.get(machine)
    assert arch is not None, 'Unsupported SDK interpreter architecture: ' + machine
    if sys.platform == 'win32':
        directory, executable = prefix + 'windows-' + ('i686' if legacy else arch), 'python.exe'
    elif sys.platform == 'linux':
        directory, executable = prefix + 'linux-' + arch, 'python'
    elif sys.platform == 'darwin':
        directory = 'darwin-x86_64' if legacy else prefix + ('mac-x86_64' if prefix == 'py2-' else 'mac-universal')
        executable = 'python'
    else:
        raise AssertionError('Unsupported SDK interpreter platform: ' + sys.platform)
    python = sdk / 'lib' / directory / executable
    assert python.is_file(), 'Requested SDK host interpreter is missing: ' + str(python)
    return python


# Built-ins the shim calls through ``_vnf_bi_<name>`` store aliases.
SHIM_BUILTIN_ALIASES = ('all', 'any', 'next', 'round', 'sum', 'id', 'min', 'max', 'iter', 'sorted',
                        'reversed', 'vars', 'slice', 'zip', 'abs', 'ord', 'chr', 'hash', 'open',
                        'frozenset', 'type')
# Extracted shim functions run outside the shim's init block in owned fixtures;
# expose the aliases through the interpreter's builtins, as the store would.
_ALIAS_BOOTSTRAP = ("B = __import__('__builtin__' if str is bytes else 'builtins'); "
                    "[setattr(B, '_vnf_bi_' + n, getattr(B, n)) for n in {!r}]; ").format(SHIM_BUILTIN_ALIASES)


def python_script_command(executable, script, *arguments):
    executable = Path(executable)
    stdlib = executable.parent.parent / 'pythonlib2.7'
    if any((stdlib / 'json' / ('__init__' + suffix)).is_file()
           for suffix in ('.py', '.pyc', '.pyo')):
        # SDK6's embedded Python does not add its sibling standard library.
        # Configure that interpreter only; never change the parent Python path
        # or execute the Ren'Py bootstrap/game to obtain standard modules.
        native_modules = (executable.parent / 'Lib' if executable.suffix.lower() == '.exe'
                          else executable.parent / 'lib/python2.7')
        paths = [str(stdlib), str(native_modules)]
        bootstrap = ('import sys; sys.path[:0] = {!r}; import encodings; sys.argv = sys.argv[1:]; '
                     + _ALIAS_BOOTSTRAP +
                     "execfile(sys.argv[0], {{'__name__': '__main__', '__file__': sys.argv[0]}})").format(paths)
        return [str(executable), '-OO', '-E', '-S', '-c', bootstrap, str(script), *map(str, arguments)]
    # Same as running the script directly (its directory first on sys.path),
    # plus the shim alias builtins.
    bootstrap = ('import os, sys; sys.argv = sys.argv[1:]; '
                 'sys.path.insert(0, os.path.dirname(os.path.abspath(sys.argv[0]))); '
                 + _ALIAS_BOOTSTRAP +
                 "exec(compile(open(sys.argv[0], 'rb').read(), sys.argv[0], 'exec'), "
                 "{'__name__': '__main__', '__file__': sys.argv[0]})")
    return [str(executable), '-E', '-c', bootstrap, str(script), *map(str, arguments)]
