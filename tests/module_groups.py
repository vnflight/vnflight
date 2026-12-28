"""Shared source-module family lists for rule checks, gate checks, and test helpers.

Define each split-module family once here so source-policy scans, clock helpers,
and validation-gate tests cannot drift out of sync when a module is split.
"""

from __future__ import annotations

import importlib
from types import ModuleType

HANDLER_FILENAMES: tuple[str, ...] = (
    "handlers.py",
    "read_handlers.py",
    "wait_handlers.py",
    "act_binding_handlers.py",
    "act_settle_handlers.py",
    "act_handlers.py",
    "lifecycle_handlers.py",
    "navigation_handlers.py",
)

FORMAT_FILENAMES: tuple[str, ...] = (
    "format_primitives.py",
    "interaction_format.py",
    "surface_format.py",
    "wait_format.py",
    "state_format.py",
    "event_format.py",
    "format.py",
)

LIB_FILENAMES: tuple[str, ...] = (
    "launch_lock.py",
    "client_state.py",
    "game_discovery.py",
    "lib.py",
)

CLI_FILENAMES: tuple[str, ...] = (
    "cli.py",
    "cli_install.py",
    "cli_parser.py",
)

BRIDGE_FILENAMES: tuple[str, ...] = (
    "bridge.py",
    "slot_manager.py",
    "bridge_http.py",
)

HANDLER_SOURCE_PATHS: tuple[str, ...] = tuple(f"src/vnflight/{f}" for f in HANDLER_FILENAMES)
FORMAT_SOURCE_PATHS: tuple[str, ...] = tuple(f"src/vnflight/{f}" for f in FORMAT_FILENAMES)
LIB_SOURCE_PATHS: tuple[str, ...] = tuple(f"src/vnflight/{f}" for f in LIB_FILENAMES)


def import_modules(filenames: tuple[str, ...]) -> tuple[ModuleType, ...]:
    """Import every ``src/vnflight/<filename>`` module in order."""
    return tuple(importlib.import_module(f"vnflight.{name[:-3]}") for name in filenames)
