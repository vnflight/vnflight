"""Shared host module groups for installing deterministic clocks in tests.

When a host module is split into submodules that import ``time``, update the
corresponding group here so every test fixture and clock patch stays in sync.
"""
from __future__ import annotations

from types import ModuleType
from typing import Any, Iterable

from vnflight import (
    act_handlers,
    act_settle,
    bridge,
    bridge_http,
    cli,
    cli_install,
    cli_parser,
    client,
    client_state,
    event_format,
    format as format_mod,
    format_primitives,
    handlers,
    interaction_format,
    launch_lock,
    lib,
    lifecycle_handlers,
    navigation_handlers,
    presentation_lane,
    read_handlers,
    settle,
    slot_manager,
    slot_transactions,
    state_format,
    surface_format,
    wait_format,
    wait_handlers,
)

BRIDGE_CLOCK_MODULES: tuple[ModuleType, ...] = (
    bridge,
    slot_manager,
    bridge_http,
)
HANDLER_CLOCK_MODULES: tuple[ModuleType, ...] = (
    handlers,
    read_handlers,
    wait_handlers,
    act_handlers,
    navigation_handlers,
    lifecycle_handlers,
)
CLI_CLOCK_MODULES: tuple[ModuleType, ...] = (
    cli,
    cli_install,
    cli_parser,
)
FORMAT_CLOCK_MODULES: tuple[ModuleType, ...] = (
    format_mod,
    format_primitives,
    interaction_format,
    surface_format,
    wait_format,
    state_format,
    event_format,
)
LIB_CLOCK_MODULES: tuple[ModuleType, ...] = (
    lib,
    launch_lock,
    client_state,
)
STORY_CLOCK_MODULES: tuple[ModuleType, ...] = (
    *HANDLER_CLOCK_MODULES,
    act_settle,
    presentation_lane,
    settle,
)
HOST_CLOCK_MODULES: tuple[ModuleType, ...] = (
    *STORY_CLOCK_MODULES,
    *CLI_CLOCK_MODULES,
    client,
)
FULL_HOST_CLOCK_MODULES: tuple[ModuleType, ...] = (
    *HOST_CLOCK_MODULES,
    *BRIDGE_CLOCK_MODULES,
    slot_transactions,
)

_MODULE_GROUPS: dict[ModuleType, tuple[ModuleType, ...]] = {
    bridge: BRIDGE_CLOCK_MODULES,
    handlers: HANDLER_CLOCK_MODULES,
    cli: CLI_CLOCK_MODULES,
    format_mod: FORMAT_CLOCK_MODULES,
    lib: LIB_CLOCK_MODULES,
}


def expand_clock_modules(modules: Iterable[ModuleType]) -> tuple[ModuleType, ...]:
    """Expand parent host modules to include their split submodules, preserving order."""
    seen: set[int] = set()
    expanded: list[ModuleType] = []
    for mod in modules:
        for item in _MODULE_GROUPS.get(mod, (mod,)):
            if id(item) not in seen:
                seen.add(id(item))
                expanded.append(item)
    return tuple(expanded)


def install_clock(
    monkeypatch: Any,
    clock: Any,
    modules: Iterable[ModuleType] = FULL_HOST_CLOCK_MODULES,
) -> Any:
    """Install ``clock`` as ``mod.time`` on every module in ``modules``."""
    for mod in expand_clock_modules(modules):
        if hasattr(mod, "time"):
            monkeypatch.setattr(mod, "time", clock)
    return clock
