"""Shared host module groups for installing deterministic clocks in tests.

When a host module is split into submodules that import ``time``, update the
corresponding group here so every test fixture and clock patch stays in sync.
"""
from __future__ import annotations

from types import ModuleType
from typing import Any, Iterable

from module_groups import (
    BRIDGE_FILENAMES,
    CLI_FILENAMES,
    FORMAT_FILENAMES,
    HANDLER_FILENAMES,
    LIB_FILENAMES,
    import_modules,
)
from vnflight import (
    act_settle,
    bridge,
    cli,
    client,
    format as format_mod,
    handlers,
    lib,
    presentation_lane,
    settle,
    slot_transactions,
)

BRIDGE_CLOCK_MODULES: tuple[ModuleType, ...] = import_modules(BRIDGE_FILENAMES)
HANDLER_CLOCK_MODULES: tuple[ModuleType, ...] = import_modules(HANDLER_FILENAMES)
CLI_CLOCK_MODULES: tuple[ModuleType, ...] = import_modules(CLI_FILENAMES)
FORMAT_CLOCK_MODULES: tuple[ModuleType, ...] = import_modules(FORMAT_FILENAMES)
LIB_CLOCK_MODULES: tuple[ModuleType, ...] = import_modules(LIB_FILENAMES)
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
