"""The shim permits only loopback endpoints and never inherits a proxy."""
import ast
import ipaddress
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from vnflight.credentials import is_loopback_address


def facade():
    source = (Path(__file__).parents[1] / "vnflight.rpy").read_text(encoding="utf-8")
    start = source.index("    def _vnf_is_loopback_host(")
    end = source.index("    _vnf_urllib_request = _VNFBridgeHTTP", start)
    code = "\n".join(line[4:] for line in source[start:end].splitlines())
    ns = {"_VNF_NATIVE_OBJECT_TYPE": object, "_vnf_urlsplit": urlsplit, "_vnf_native_str": lambda value: value}
    exec(compile(ast.parse(code), "bridge_proxy", "exec"), ns)
    calls = []
    module = SimpleNamespace(
        HTTPRedirectHandler=type('HTTPRedirectHandler', (), {}),
        ProxyHandler=lambda config: config,
        build_opener=lambda *handlers: SimpleNamespace(open=lambda *a, **k: calls.append("direct")),
        urlopen=lambda *a, **k: calls.append("normal"),
    )
    return ns["_VNFBridgeHTTP"](module), calls


@pytest.mark.parametrize("host", [
    "localhost", "127.0.0.1", "127.255.2.9", "::1", "0:0:0:0:0:0:0:1",
    "0000::0001", "0:0::1", "0::0:1", "127.example.com", "127.0.0.1.evil",
    "127.1", "127.00.0.1", "127.256.0.1", "localhost.", "::01:0",
    ":::1", "0:0:0:0:0:0:0:0:1", "::ffff:127.0.0.1", "::ffff:7f00:1",
    "::ffff:128.0.0.1", "::127.0.0.1", "::1%eth0", "1::",
])
def test_proxy_choice_matches_literal_loopback_semantics(host):
    bridge, calls = facade()
    try:
        expected = host == "localhost" or ("%" not in host and is_loopback_address(ipaddress.ip_address(host)))
    except ValueError:
        expected = False
    authority = "[" + host + "]" if ":" in host else host
    # Malformed IPv6 is rejected by the URL parser itself before HTTP dispatch.
    try:
        bridge.urlopen("http://" + authority + ":8385/state")
    except ValueError:
        assert not expected
        assert calls == []
    else:
        assert expected and calls == ["direct"]
