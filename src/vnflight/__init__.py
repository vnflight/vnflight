"""vnflight — LLM bridge for Ren'Py visual novels."""

# The one version constant.  cli.py (--version), mcp.py (serverInfo),
# bridge.py (/status) read it; build_vnflight.py copies this line into the
# single-file artifact so the two never disagree.
__version__ = "0.9.0"

from .client import BridgeClient, WaitResult
from .format import (
    build_wait_data,
    build_state_data,
    format_wait_text,
    format_state_text,
    format_pending_text,
)

# Lazy imports for functions used by integrations and other consumers.
# lib.py attrs are resolved from lib; CLI/format attrs from their modules.
def __getattr__(name):
    _LIB_ATTRS = {
        "ClientState", "launch_game", "stop_game", "discover_games",
        "generate_prompt",
    }
    if name in _LIB_ATTRS:
        from . import lib as _lib
        return getattr(_lib, name)
    _FMT_ATTRS = {
        "format_event", "format_events",
        "format_pending_request", "format_screen_buttons",
        "format_interactions",
    }
    if name in _FMT_ATTRS:
        from . import format as _fmt
        return getattr(_fmt, name)
    raise AttributeError(f"module 'vnflight' has no attribute {name!r}")

__all__ = [
    "BridgeClient",
    "WaitResult",
    "build_wait_data",
    "build_state_data",
    "format_wait_text",
    "format_state_text",
    "format_pending_text",
]
