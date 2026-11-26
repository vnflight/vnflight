"""Launch-file bridge URLs must reach the bridge on Ren'Py 6.99's Python 2.

JSON yields ``unicode`` on Python 2. A unicode URL makes httplib/getaddrinfo
encode the host with the ``idna`` codec, which 6.99's stripped stdlib lacks.
The shim's real helpers and bridge facade run here under an SDK interpreter.
"""
import ast
import os
from pathlib import Path
import subprocess

import pytest

from test_shim_static import parse_shim_python
from python_runtime_helpers import python_script_command

NAMES = {'_vnf_stringify', '_vnf_text', '_vnf_native_str', '_vnf_is_loopback_host', '_VNFBridgeHTTP'}


def test_json_sourced_bridge_url_reaches_bridge_on_sdk6_python2(tmp_path):
    executable = Path(os.environ.get('VNFLIGHT_PYTHON2',
        os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'renpy-6.99.4-sdk/lib/windows-i686/python.exe')))
    if not executable.is_file():
        pytest.skip('Set VNFLIGHT_PYTHON2 to run the actual Python 2 fixture gate')
    nodes = [node for node in parse_shim_python().body
             if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in NAMES]
    assert {node.name for node in nodes} == NAMES
    (tmp_path / 'shim_helpers.py').write_text(
        '# -*- coding: utf-8 -*-\n' + '\n\n'.join(ast.unparse(node) for node in nodes) + '\n',
        encoding='utf-8')
    runner = tmp_path / 'probe.py'
    runner.write_text(PY2_PROBE, encoding='utf-8')
    result = subprocess.run(python_script_command(executable, runner, tmp_path / 'shim_helpers.py'),
                            cwd=tmp_path, text=True, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'facade POST ok' in result.stdout, result.stdout + result.stderr
    assert 'raw poll resolve ok' in result.stdout, result.stdout + result.stderr


PY2_PROBE = r'''
from __future__ import print_function
import io
import json
import socket
import sys
import threading
try:
    import urllib2 as request_module
    from urlparse import urlsplit
except ImportError:
    import urllib.request as request_module
    from urllib.parse import urlsplit
try:
    basestring
except NameError:
    basestring = str

namespace = dict(_VNF_NATIVE_OBJECT_TYPE=object, basestring=basestring, _vnf_urlsplit=urlsplit)
source = open(sys.argv[1], 'rb').read()
exec(compile(source, sys.argv[1], 'exec'), namespace)

server = socket.socket()
server.bind(('127.0.0.1', 0))
server.listen(5)
port = server.getsockname()[1]


def serve():
    while True:
        connection, _address = server.accept()
        connection.recv(65536)
        connection.sendall(b'HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nok')
        connection.close()


thread = threading.Thread(target=serve)
thread.daemon = True
thread.start()

# Launch-file mode: the URL and the slot id both come from JSON.
document = json.loads(json.dumps({'bridge_url': 'http://127.0.0.1:%d' % port, 'slot': '1'}))
bridge_url = namespace['_vnf_native_str'](namespace['_vnf_text'](document['bridge_url']))
http = namespace['_VNFBridgeHTTP'](request_module)
url = bridge_url.rstrip('/') + '/' + document['slot'] + u'/event'
body = http.urlopen(http.Request(url, data=b'{}'), timeout=5).read()
if body != b'ok':
    raise SystemExit('unexpected bridge reply: %r' % (body,))
print('facade POST ok')

route = namespace['_vnf_native_str'](urlsplit(bridge_url).path + u'/1/command')
host = urlsplit(namespace['_vnf_native_str'](bridge_url)).hostname
if not isinstance(route, str) or not isinstance(host, str):
    raise SystemExit('identifiers are not native str: %r %r' % (route, host))
socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
print('raw poll resolve ok')
'''


def test_python3_keeps_bridge_urls_as_text():
    from test_shim_static import load_shim_functions

    helper = load_shim_functions('_vnf_native_str')['_vnf_native_str']
    assert helper('http://127.0.0.1:9611') == 'http://127.0.0.1:9611'
    assert type(helper('http://127.0.0.1:9611')) is str
    assert helper(None) is None
