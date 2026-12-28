"""Shared formatting-interface test helpers."""

from __future__ import annotations

import importlib


TEXT_INTERFACE_MODULES = (
    "vnflight.format_primitives",
    "vnflight.surface_format",
    "vnflight.format",
    "vnflight.tool_text",
)


def patch_text_interface(monkeypatch, iface):
    """Switch the active text interface across all modules sharing _TEXT_INTERFACE."""
    box = list(iface) if isinstance(iface, (list, tuple)) else [iface]
    for mod_name in TEXT_INTERFACE_MODULES:
        mod = importlib.import_module(mod_name)
        monkeypatch.setattr(mod, "_TEXT_INTERFACE", box)
    return box
