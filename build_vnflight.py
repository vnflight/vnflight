"""Build split or standalone CLI artifacts from src/vnflight/ modules.

Concatenates modules in dependency order, deduplicates imports,
and produces a small script plus its pinned, importable runtime module,
or the same combined body as one standalone script.

Usage:
    python build_vnflight.py [--output vnflight_built.py]
    python build_vnflight.py --single-file --output release/vnflight.py
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import os
import re
import sys
from pathlib import Path

SRC_DIR = Path(__file__).parent / "src" / "vnflight"
SHIM_DIR = Path(__file__).parent / "src" / "shim"
SHIM_OUTPUT = Path(__file__).parent / "vnflight.rpy"
SHIM_CODING_COOKIE = "# -*- coding: utf-8 -*-"
# The committed artifact.  It lives in dist/ so it cannot shadow the src
# package during tests. A release keeps the script and runtime together.
DEFAULT_OUTPUT = Path(__file__).parent / "dist" / "vnflight.py"
RUNTIME_NAME = "_vnflight_runtime.py"

ENTRY_POINT = '''\
#!/usr/bin/env python3
"""Generated vnflight entry point; keep _vnflight_runtime.py beside this file."""
import hashlib as _vnf_hashlib
import importlib.machinery as _vnf_machinery
import importlib.util as _vnf_util
from pathlib import Path as _vnf_Path
import sys as _vnf_sys

__version__ = "{version}"
_VNFLIGHT_RUNTIME_SHA256 = "{digest}"


def _vnf_load_runtime():
    entry = _vnf_Path(__file__).resolve()
    path = entry.with_name("_vnflight_runtime.py")
    try:
        source = path.read_bytes()
    except OSError as exc:
        raise SystemExit("vnflight runtime is missing or unreadable; restore the matching "
                         "vnflight.py and _vnflight_runtime.py pair. " + str(exc))
    if _vnf_hashlib.sha256(source).hexdigest() != _VNFLIGHT_RUNTIME_SHA256:
        raise SystemExit("vnflight runtime does not match this entry point; restore both "
                         "vnflight.py and _vnflight_runtime.py from the same build.")
    # Timestamp caches can serve old code after a same-size edit within one
    # timestamp tick. Only a checked source-hash cache may execute this build.
    cache = _vnf_Path(_vnf_util.cache_from_source(str(path)))
    header = _vnf_util.MAGIC_NUMBER + b"\\x03\\x00\\x00\\x00" + _vnf_util.source_hash(source)
    try:
        with cache.open("rb") as stream:
            cached = stream.read(16) == header
    except OSError:
        cached = False
    if not cached and not _vnf_sys.dont_write_bytecode:
        import py_compile
        try:
            py_compile.compile(str(path), doraise=True,
                               invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
            cached = True
        except (OSError, py_compile.PyCompileError):
            pass  # Read-only release directories remain usable without a cache.
    class PinnedLoader(_vnf_machinery.SourceFileLoader):
        def get_data(self, filename):
            # Bind imports and hash-cache validation to the bytes checked
            # above, even if another build replaces the source concurrently.
            return source if filename == str(path) else super().get_data(filename)
    spec = _vnf_util.spec_from_file_location(
        "_vnflight_runtime", path, loader=PinnedLoader("_vnflight_runtime", str(path)))
    runtime = _vnf_util.module_from_spec(spec)
    runtime._VNFLIGHT_ENTRY_POINT = str(entry)
    _vnf_sys.modules[spec.name] = runtime
    if cached:
        try:
            code = spec.loader.get_code(spec.name)
        except (OSError, EOFError, ImportError, ValueError, SystemError):
            code = compile(source, str(path), "exec")
            if not _vnf_sys.dont_write_bytecode:
                import py_compile
                try:
                    py_compile.compile(str(path), doraise=True,
                                       invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
                except (OSError, py_compile.PyCompileError):
                    pass
    else:
        code = compile(source, str(path), "exec")
    exec(code, runtime.__dict__)
    return runtime


_vnf_runtime = _vnf_load_runtime()
# Keep runpy/import callers able to inspect the generated artifact's API.
globals().update({{name: value for name, value in vars(_vnf_runtime).items()
                  if not name.startswith("__")}})
if __name__ == "__main__":
    raise SystemExit(_vnf_runtime.main())
'''

# Modules in dependency order (later modules may import from earlier ones).
MODULE_ORDER = [
    "jsonl_store.py",
    "credentials.py", # Inactive credential-model-1 resolver and session primitives.
    "game_ids.py",    # Credential identity and friendly selector keys.
    "launch_isolation.py", # Early engine storage isolation for direct launches.
    "process_ownership.py",
    "launch_execution.py",
    "session_runtime.py",
    "adapter_provenance.py", # Informational install/fetch origin records.
    "mod_fetch.py", # Explicit verified adapter snapshot downloads.
    "shim_transport.py", # Shim incarnation and per-lane source admission.
    "shim_schema.py", # Shared shim/bridge schema contracts.
    "admission_outcome.py", # Identity-scoped blocked-request outcomes.
    "action_outcome.py", # Execution evidence shared by frontends.
    "reset_outcomes.py", # Per-target reset reconciliation.
    "reservations.py", # Inactive reservation lifecycle and route authority.
    "durability.py", # Per-slot ordered write-behind tickets.
    "reset_policy.py", # Field ownership for a deferred generation transition.
    "decision.py", # Layered act identity and stage-specific validation.
    "target_matching.py", # Python 2 compatible policy shared with the shim.
    "action_surface.py", # Pure act target/signature projection policy.
    "act_settle.py", # Pure post-act settling verdict policy.
    "lifecycle.py", # Shared lifecycle/state classification.
    "delivery_ownership.py", # Cross-lane action occurrence ownership.
    "call_scope.py",         # Cooperative MCP observation cancellation.
    "overlay.py",   # Shared passive-overlay differencing policy.
    "overlay_ledger.py", # Passive-overlay occurrence ownership policy.
    "render_text.py", # Game text cannot introduce terminal/response structure.
    "presentation.py", # Shared story occurrence ordering and rendering.
    "save_scan.py", # Read-only Ren'Py save scanner.
    "save_names.py", # Portable, collision-resistant display-name aliases.
    "log_retention.py", # Retention limits for vnflight-created logs.
    "owned_notes.py", # Optional retention notes never use credential persistence.
    "cleanup_obligations.py", # Shared exit evidence; never grants process signal authority.
    "passive_storage.py", # Delta storage for passive-overlay transcript snapshots.
    "visual_settings.py", # Operator budgets for experimental visuals.
    "visual_motion.py", # Selected motion-frame metadata and reply deferral.
    "visual_history.py", # Experimental bounded rendered frames, separate from story.
    "archive_retention.py", # Retired observations and owned journal retention.
    "diagnostics.py",   # Non-blocking bridge diagnostic output.
    "slot_transactions.py", # Clock-injected per-slot act transaction, receipt, fence & rewind kernel.
    "slot_admission.py",    # Zero-callback per-slot admission, command-replay, queue-lease & settle kernel.
    "drag_history.py", # Indexed replay evidence, committed before drag submission.
    "presented_table.py", # What a reply delivered: its numbered table, evidence and persisted form.
    "client_decisions.py", # Zero-callback BridgeClient decision, continuation, snapshot & recovery kernel.
    "client.py",    # BridgeClient — HTTP bridge communication.
    "setting_types.py", # Declared setting receipt types, independent of prior values.
    "launch_lock.py",   # Launch-file handshake and lockfile serialization primitives.
    "client_state.py",  # Persistent client state tracking cursor, slot, and continuation leases.
    "game_discovery.py", # Project root, configuration, adapter catalog, SDK, and game-path discovery.
    "lib.py",       # Reusable utilities — shim status, process management, and public re-exports.
    "refusal_log.py", # Core evidence for refused or uncertain actions.
    "input_contract.py", # Public input privacy and completion projections.
    "slot_ingest.py",    # Zero-callback per-slot event-ingest, overlay-delta, restoration & state-projection kernel.
    "format_primitives.py",  # Low-level interface, colour, tool-reference & control-label primitives.
    "interaction_format.py", # Anomaly, button-category, interaction formatting & target matching.
    "surface_format.py",     # Shared pending-decision, button, surface, modal & inventory formatting.
    "wait_format.py",        # Wait-result data assembly and text/JSON rendering.
    "state_format.py",       # State-snapshot data assembly and text/JSON rendering.
    "event_format.py",       # CLI event-stream & UI-inspector text formatting.
    "format.py",             # Public formatting facade.
    "sections.py", # Collapsible screen sections in act replies.
    "settle.py",   # Zero-callback post-action settle observer, signatures & story handback policy.
    "act_resolution.py", # Zero-callback act target preflight, numeric/label/drag resolution & binding policy.
    "info.py",     # The info tool: read-only game information blocks.
    "overlay_presentation.py", # Stateful overlay/screen-text presentation ledger.
    "reader_continuation.py", # MCP narration/delivery position across process restarts.
    "presentation_lane.py", # Serialized presentation ownership for public calls.
    "wait_reconcile.py", # Zero-callback wait reconciliation, render composition, input & rewind-landing kernel.
    "read_handlers.py",  # HandlerContext, shared delivery/timeline tracking & read-only handlers.
    "wait_handlers.py",  # Wait, story-handback, transcript-rescue & render-continuity handlers.
    "act_binding_handlers.py",  # Action binding, presentation, story-window, timeout & consumed-delivery helpers.
    "act_settle_handlers.py",   # Post-act settling, admission/verdict waiting, probe & recovery handlers.
    "act_handlers.py",   # Act, drag & adjust pre-act resolution, submission, auto-retry & pipeline handlers.
    "lifecycle_handlers.py",  # Lifecycle (launch, stop, games, profile) & debug query handlers.
    "navigation_handlers.py", # Navigation, save/load, rewind-landing, input-text & screenshot handlers.
    "handlers.py",  # Shared CLI/MCP gameplay tool semantics.
    "result_json.py", # Friendly JSON per tool result (format="json"); tool_text reads its STORY_KEYS.
    "tool_text.py", # One readable text per tool result, shared by MCP and CLI.
    "mcp.py",
    "bridge.py",    # Bridge per-slot GameState & standalone main() entry point.
    "slot_manager.py", # Multi-slot reservation, registration & transaction-archive manager.
    "bridge_http.py",  # Threaded HTTP bridge handler, header deadline reader & server runner.
    "cli_install.py",  # CLI shim/adapter installer, staging cleanup & mod-fetch commands.
    "cli_parser.py",   # CLI argument parser definitions, flag folding & help grouping.
    "cli.py",       #   exist before the __main__ entry point runs.
]

HEADER = '''\
#!/usr/bin/env python3
"""vnflight — visual novel automation toolkit.

Runtime module generated from src/vnflight/ modules.
Do not edit directly — modify the source modules instead.
"""

'''

# Top-level names deliberately defined in more than one module.  In the
# concatenated build the LAST definition wins; every entry here must be an
# intentional override, documented at the definition site.
#   main — cli.py's main() is the artifact entry point and supersedes
#          bridge.py's standalone main().
DUPLICATE_NAME_ALLOWLIST = frozenset({"main"})


def _top_level_names(source: str) -> set[str]:
    """Top-level def/class/assignment names bound by a module body.

    Imports are excluded: the build deduplicates import lines separately,
    and intra-package ``from .x import name`` re-bindings are stripped.
    """
    names: set[str] = set()
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            if isinstance(node.target, ast.Name):
                names.add(node.target.id)
    return names


def _find_duplicate_definitions(
    module_sources: dict[str, str],
    allowlist: frozenset[str] = DUPLICATE_NAME_ALLOWLIST,
) -> dict[str, list[str]]:
    """Map duplicate top-level names to the modules that define them.

    In the concatenated single-file build a name defined by two modules is
    silently shadowed by the later module, so the artifact can behave
    differently from the tested package.  Any duplicate not on the
    allowlist must fail the build.
    """
    definers: dict[str, list[str]] = {}
    for mod_name, source in module_sources.items():
        for name in sorted(_top_level_names(source)):
            definers.setdefault(name, []).append(mod_name)
    return {
        name: mods
        for name, mods in definers.items()
        if len(mods) > 1 and name not in allowlist
    }

# Imports that should appear once at the top.
_STDLIB_IMPORTS: set[str] = set()
_THIRDPARTY_IMPORTS: set[str] = set()

# Patterns for import lines.
_IMPORT_RE = re.compile(r"^(import |from \S+ import )")
_FUTURE_RE = re.compile(r"^from __future__ import ")
_DOCSTRING_RE = re.compile(r'^""".*?"""', re.DOTALL)


def _classify_import(line: str) -> str | None:
    """Classify an import line. Returns 'stdlib', 'thirdparty', or None."""
    stripped = line.strip()
    if not _IMPORT_RE.match(stripped):
        return None
    # Third-party heuristic: known packages.
    thirdparty = {"mcp", "anyio", "anthropic", "openai"}
    if stripped.startswith("from "):
        pkg = stripped.split()[1].split(".")[0]
    else:
        pkg = stripped.split()[1].split(".")[0]
    if pkg in thirdparty:
        return "thirdparty"
    return "stdlib"


def _extract_module(path: Path) -> tuple[list[str], list[str]]:
    """Read a module file, separate imports from body.

    Returns (import_lines, body_lines).
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    imports: list[str] = []
    body: list[str] = []
    in_docstring = False
    past_header = False

    skip_until_close = False  # For multi-line intra-package imports.

    for i, line in enumerate(lines):
        stripped = line.strip()

        # Skip continuation lines of a multi-line intra-package import.
        if skip_until_close:
            if ")" in stripped:
                skip_until_close = False
            continue

        # Skip __future__ imports (we'll add one at the top).
        if _FUTURE_RE.match(stripped):
            continue

        # Skip module-level docstrings.
        if not past_header and stripped.startswith('"""'):
            if stripped.count('"""') >= 2:
                continue  # Single-line docstring.
            in_docstring = not in_docstring
            continue
        if in_docstring:
            if '"""' in stripped:
                in_docstring = False
            continue

        # Classify imports.
        if not past_header and _IMPORT_RE.match(stripped):
            # Skip intra-package imports (from vnflight.lib import ...).
            if stripped.startswith("from vnflight.") or stripped.startswith("from ."):
                if ")" not in stripped and "(" in stripped:
                    skip_until_close = True  # Multi-line import.
                continue
            imports.append(line)
            continue

        # First non-import, non-blank line marks the body.
        if stripped and not past_header:
            past_header = True

        # Strip relative/intra-package imports from function bodies too.
        if past_header and _IMPORT_RE.match(stripped):
            if stripped.startswith("from .") or stripped.startswith("from vnflight."):
                if ")" not in stripped and "(" in stripped:
                    skip_until_close = True
                # Replace with comment + pass (pass prevents empty block
                # when the import was the sole body of try/if/etc.).
                indent = line[:len(line) - len(line.lstrip())]
                body.append(indent + "# (intra-package import stripped by build)")
                body.append(indent + "pass")
                continue

        body.append(line)

    return imports, body


_VERSION_RE = re.compile(r'^__version__\s*=\s*"([^"]+)"\s*$', re.M)


def _package_version() -> str:
    """The __version__ string from src/vnflight/__init__.py."""
    text = (SRC_DIR / "__init__.py").read_text(encoding="utf-8")
    match = _VERSION_RE.search(text)
    if not match:
        raise SystemExit("src/vnflight/__init__.py has no __version__ line")
    return match.group(1)


def _build_artifact_bytes() -> tuple[bytes, bytes]:
    all_imports: list[str] = []
    seen_imports: set[str] = set()
    all_body: list[str] = []

    # Guard: duplicate top-level names across modules silently shadow each
    # other in the concatenated file (last module wins), forking the built
    # artifact's behavior from the tested package.  Fail loudly instead.
    module_sources = {
        mod_name: (SRC_DIR / mod_name).read_text(encoding="utf-8")
        for mod_name in MODULE_ORDER
        if (SRC_DIR / mod_name).exists()
    }
    duplicates = _find_duplicate_definitions(module_sources)
    if duplicates:
        for name, mods in sorted(duplicates.items()):
            print(
                f"  ERROR: top-level name {name!r} defined in multiple "
                f"modules: {', '.join(mods)} — the later definition would "
                "shadow the earlier one in the built file. Share one "
                "definition (import it) or add the name to "
                "DUPLICATE_NAME_ALLOWLIST if the override is deliberate.",
                file=sys.stderr,
            )
        raise SystemExit(1)

    for mod_name in MODULE_ORDER:
        mod_path = SRC_DIR / mod_name
        if not mod_path.exists():
            print(f"  skip {mod_name} (not found)", file=sys.stderr)
            continue

        print(f"  include {mod_name}", file=sys.stderr)
        imports, body = _extract_module(mod_path)

        # Strip `if __name__ == "__main__"` blocks from non-CLI modules.
        # Only cli.py (the last real module) keeps its entry point.
        if mod_name != "cli.py":
            filtered_body = []
            skip_main = False
            for line in body:
                if line.strip().startswith('if __name__') and '__main__' in line:
                    skip_main = True
                    continue
                if skip_main:
                    if line and not line[0].isspace():
                        skip_main = False  # Unindented line = end of if block.
                    else:
                        continue
                filtered_body.append(line)
            body = filtered_body

        # Dedup imports.
        for imp in imports:
            key = imp.strip()
            if key not in seen_imports:
                seen_imports.add(key)
                all_imports.append(imp)

        # Add module separator and body.
        all_body.append(f"\n# {'=' * 70}")
        all_body.append(f"# Module: {mod_name}")
        all_body.append(f"# {'=' * 70}\n")
        all_body.extend(body)

    # Merge `from X import a, b` lines for the same module.
    merged_from: dict[str, set[str]] = {}
    plain: list[str] = []
    for imp in all_imports:
        m = re.match(r"from\s+(\S+)\s+import\s+(.+)", imp.strip())
        if m:
            mod = m.group(1)
            names = {n.strip() for n in m.group(2).split(",")}
            merged_from.setdefault(mod, set()).update(names)
        else:
            plain.append(imp)
    all_imports = list(plain)
    for mod, names in sorted(merged_from.items()):
        all_imports.append(f"from {mod} import {', '.join(sorted(names))}\n")

    # Assemble.
    parts = [HEADER, "from __future__ import annotations\n\n"]
    parts.append("\n".join(all_imports))
    parts.append("\n")
    # The version constant lives in src/vnflight/__init__.py, which is not
    # a listed module; copy that one line so the artifact reports the same
    # version as the package without a second copy of the string.
    parts.append(
        "\n# Version (copied from src/vnflight/__init__.py by the build)\n"
        f'__version__ = "{_package_version()}"\n'
    )
    parts.append("\n".join(all_body))

    # Add CLI entry point if not already present.
    combined = "\n".join(parts)
    if 'if __name__ == "__main__"' not in combined:
        parts.append('\n\nif __name__ == "__main__":\n    main()\n')

    runtime_bytes = "\n".join(parts).encode("utf-8")
    entry_bytes = ENTRY_POINT.format(
        version=_package_version(), digest=hashlib.sha256(runtime_bytes).hexdigest()
    ).encode("utf-8")
    return runtime_bytes, entry_bytes


def build(output: Path, *, single_file: bool = False) -> None:
    runtime_bytes, entry_bytes = _build_artifact_bytes()
    if single_file:
        output.write_bytes(runtime_bytes)
        print(f"  wrote {output} ({len(runtime_bytes):,} standalone bytes)", file=sys.stderr)
        return

    runtime = output.with_name(RUNTIME_NAME)
    # Pin checkout bytes, including newlines, so separate release files cannot
    # silently mix versions. .gitattributes preserves LF for both artifacts.
    runtime.write_bytes(runtime_bytes)
    output.write_bytes(entry_bytes)
    print(f"  wrote {output} and {runtime} ({len(runtime_bytes):,} runtime bytes)", file=sys.stderr)


SHIM_BUILTIN_ALIASES = ("all", "any", "next", "round", "sum", "id", "min", "max", "iter", "sorted",
                        "reversed", "vars", "slice", "zip", "abs", "ord", "chr", "hash", "open",
                        "frozenset", "type")

SHIM_MANIFEST = (
    # Block 0: top documentation banner and `python early:` block.
    {"kind": "raw", "file": "00_header_and_early.rpy"},
    # Block 1: `init -990 python:` core shim definitions and helpers.
    {"kind": "header", "text": "init -990 python:\n"},
    {"kind": "py", "file": "01_bootstrap_and_config.py"},
    {"kind": "py", "file": "02_bridge_client.py"},
    {"kind": "py", "file": "03_screen_scraper_core.py"},
    {"kind": "py", "file": "04_control_locators.py"},
    {"kind": "py", "file": "05_screen_tree_walker.py"},
    {"kind": "py", "file": "06_pipelines_and_registries.py"},
    {"kind": "py", "file": "07_mouse_guidance_and_menus.py"},
    {"kind": "py", "file": "08_nvl_and_action_execution.py"},
    {"kind": "py", "file": "09_scopes_patching_and_saves.py"},
    # Block 2: `init 999 python:` hook installation, commands, and lifecycle.
    {
        "kind": "header",
        "text": (
            "## ============================================================================\n"
            "## Hook Installation -- runs after all other init blocks\n"
            "## ============================================================================\n"
            "\n"
            "init 999 python:\n"
        ),
    },
    {"kind": "py", "file": "10_narrative_and_scene_hooks.py"},
    {"kind": "py", "file": "11_menu_input_and_playback_hooks.py"},
    {"kind": "py", "file": "12_screenshots_and_flow_commands.py"},
    {"kind": "generated_target_matching"},
    {"kind": "py", "file": "13_act_commands_and_dispatch.py"},
    {"kind": "py", "file": "14_inspect_scrape_and_lifecycle.py"},
    # Block 3: game-start hook and overlay/poller screens.
    {"kind": "raw", "file": "15_game_start_and_screens.rpy"},
)


def _generate_shim_target_matching_with_map() -> tuple[str, list[tuple[int, int, str, int]]]:
    """Generate the indented shim copy of target_matching.py plus per-function line ranges.

    Returns ``(block_text, rel_map)`` where each ``rel_map`` tuple is
    ``(rel_start_1idx, rel_end_1idx, source_label, source_start_1idx)`` relative
    to the start of ``block_text``.
    """
    source = (SRC_DIR / "target_matching.py").read_text(encoding="utf-8")
    nodes = [node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)
             and node.name != "digit_label_conflicts"]  # Frontend numbering only.
    func_names = [node.name for node in nodes]

    def _transform(segment: str) -> str:
        out = segment
        for fn_name in func_names:
            out = re.sub(r"\b" + fn_name + r"\b", "_vnf_" + fn_name, out)
        # A game store variable may shadow these built-ins; the shim calls them
        # through aliases snapshotted at init -990.
        return re.sub(r"(?<![\w.])(" + "|".join(SHIM_BUILTIN_ALIASES) + r")\(",
                      r"_vnf_bi_\1(", out)

    lines: list[str] = ["    # BEGIN GENERATED TARGET MATCHING"]
    rel_map: list[tuple[int, int, str, int]] = [(1, 1, "<generated: target_matching marker>", 1)]
    for idx, node in enumerate(nodes):
        if idx > 0:
            lines.append("")
            sep_ln = len(lines)
            rel_map.append((sep_ln, sep_ln, "<generated: target_matching separator>", 1))
        seg = ast.get_source_segment(source, node)
        assert seg is not None
        transformed_lines = _transform(seg).splitlines()
        start_rel = len(lines) + 1
        lines.extend("    " + line if line else "" for line in transformed_lines)
        end_rel = len(lines)
        rel_map.append((start_rel, end_rel, "src/vnflight/target_matching.py", node.lineno))
    lines.append("    # END GENERATED TARGET MATCHING")
    end_marker_ln = len(lines)
    rel_map.append((end_marker_ln, end_marker_ln, "<generated: target_matching marker>", 2))
    return "\n".join(lines) + "\n", rel_map


def _generate_shim_target_matching_block() -> str:
    """Generate the indented shim copy of target_matching.py's Python 2 contract."""
    block, _ = _generate_shim_target_matching_with_map()
    return block


def validate_shim_manifest(
    shim_dir: Path = SHIM_DIR,
    manifest: tuple[dict[str, str], ...] = SHIM_MANIFEST,
) -> list[str]:
    """Validate that manifest entries have no duplicates, missing files, or extras."""
    listed: list[str] = []
    seen: set[str] = set()
    for entry in manifest:
        fname = entry.get("file")
        if fname is None:
            continue
        if fname in seen:
            raise ValueError(f"Duplicate shim slice in SHIM_MANIFEST: {fname}")
        seen.add(fname)
        listed.append(fname)
        if not (shim_dir / fname).is_file():
            raise FileNotFoundError(f"Missing shim slice declared in SHIM_MANIFEST: {shim_dir / fname}")
    actual = sorted(
        p.name for p in shim_dir.iterdir()
        if p.name != "__pycache__" and p.is_file()
    )
    unexpected = sorted(set(actual) - seen)
    if unexpected:
        raise ValueError(f"Unexpected shim slice file(s) not listed in SHIM_MANIFEST: {', '.join(unexpected)}")
    return listed


SHIM_DUPLICATE_DEF_ALLOWLIST = frozenset()
_RPY_PYTHON_BLOCK_RE = re.compile(
    r"^\s*(?:(?:init(?:\s+[-\d]+)?\s+python(?:\s+\w+)?)|(?:python(?:\s+\w+)?)):(?:\s*#.*)?\s*$"
)


def _iter_rpy_python_blocks(source: str) -> list[str]:
    """Extract dedented Python block bodies from a raw .rpy slice."""
    lines = source.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    blocks: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not _RPY_PYTHON_BLOCK_RE.match(line):
            i += 1
            continue
        header_indent = len(line) - len(line.lstrip(" "))
        i += 1
        body: list[str] = []
        while i < len(lines):
            cur = lines[i]
            if cur.strip() and (len(cur) - len(cur.lstrip(" "))) <= header_indent:
                break
            body.append(cur)
            i += 1
        non_empty = [len(b) - len(b.lstrip(" ")) for b in body if b.strip()]
        if non_empty:
            trim = min(non_empty)
            blocks.append("\n".join(b[trim:] if len(b) >= trim else "" for b in body))
    return blocks


def _find_duplicate_shim_definitions(
    shim_dir: Path = SHIM_DIR,
    manifest: tuple[dict[str, str], ...] = SHIM_MANIFEST,
    allowlist: frozenset[str] = SHIM_DUPLICATE_DEF_ALLOWLIST,
) -> dict[str, list[str]]:
    """Map duplicate top-level def/class names across all shim Python slices and raw .rpy blocks."""
    definers: dict[str, list[str]] = {}
    for entry in manifest:
        kind = entry["kind"]
        sources: list[tuple[str, str]] = []
        if kind == "py":
            label = f"src/shim/{entry['file']}"
            sources.append((label, (shim_dir / entry["file"]).read_text(encoding="utf-8")))
        elif kind == "raw":
            label = f"src/shim/{entry['file']}"
            raw_text = (shim_dir / entry["file"]).read_text(encoding="utf-8")
            for blk in _iter_rpy_python_blocks(raw_text):
                sources.append((label, blk))
        elif kind == "generated_target_matching":
            label = "src/vnflight/target_matching.py"
            gen_lines = _generate_shim_target_matching_block().splitlines()
            sources.append((label, "\n".join(line[4:] if line.startswith("    ") else line for line in gen_lines)))
        else:
            continue
        for label, src in sources:
            for node in ast.parse(src, filename=label).body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    definers.setdefault(node.name, []).append(label)
    return {
        name: owners
        for name, owners in definers.items()
        if len(owners) > 1 and name not in allowlist
    }


def assemble_shim_with_map(
    shim_dir: Path = SHIM_DIR,
    manifest: tuple[dict[str, str], ...] = SHIM_MANIFEST,
) -> tuple[str, list[tuple[int, int, str, int]]]:
    """Assemble root vnflight.rpy (LF-normalized) and return ``(text, line_map)``.

    Each ``line_map`` entry is ``(built_start, built_end, source_label, source_start)``
    using 1-based inclusive line numbers.
    """
    validate_shim_manifest(shim_dir, manifest)
    duplicates = _find_duplicate_shim_definitions(shim_dir, manifest)
    if duplicates:
        details = "; ".join(f"{name}: {', '.join(owners)}" for name, owners in sorted(duplicates.items()))
        raise ValueError(f"Duplicate top-level shim definitions across slices: {details}")

    parts: list[str] = []
    line_map: list[tuple[int, int, str, int]] = []
    built_line = 1
    for entry in manifest:
        kind = entry["kind"]
        if kind == "header":
            text = entry["text"]
            header_tag = next(
                (ln.strip().rstrip(":") for ln in reversed(text.splitlines()) if ln.strip()),
                "header",
            )
            line_count = text.count("\n")
            if line_count:
                line_map.append((built_line, built_line + line_count - 1, f"<shim-header: {header_tag}>", 1))
                built_line += line_count
            parts.append(text)
            continue
        elif kind == "raw":
            raw = (shim_dir / entry["file"]).read_text(encoding="utf-8")
            text = raw.replace("\r\n", "\n").replace("\r", "\n")
            if not text.endswith("\n"):
                text += "\n"
            source_label = f"src/shim/{entry['file']}"
            source_start = 1
        elif kind == "py":
            raw = (shim_dir / entry["file"]).read_text(encoding="utf-8")
            norm = raw.replace("\r\n", "\n").replace("\r", "\n")
            lines = norm.split("\n")
            if lines and lines[-1] == "":
                lines = lines[:-1]
            if not lines or lines[0] != SHIM_CODING_COOKIE:
                raise ValueError(
                    f"Shim Python slice {entry['file']} must begin with {SHIM_CODING_COOKIE!r}"
                )
            body_lines = ["    " + line if line else "" for line in lines[1:]]
            text = "\n".join(body_lines) + "\n"
            source_label = f"src/shim/{entry['file']}"
            # Line 1 in the slice is the stripped coding cookie.
            source_start = 2
        elif kind == "generated_target_matching":
            text, rel_map = _generate_shim_target_matching_with_map()
            for rel_start, rel_end, src_lbl, src_start in rel_map:
                line_map.append((built_line + rel_start - 1, built_line + rel_end - 1, src_lbl, src_start))
            built_line += text.count("\n")
            parts.append(text)
            continue
        else:
            raise ValueError(f"Unknown SHIM_MANIFEST entry kind: {kind!r}")

        line_count = text.count("\n")
        if line_count:
            line_map.append((built_line, built_line + line_count - 1, source_label, source_start))
            built_line += line_count
        parts.append(text)
    return "".join(parts), line_map


def assemble_shim(
    shim_dir: Path = SHIM_DIR,
    manifest: tuple[dict[str, str], ...] = SHIM_MANIFEST,
) -> str:
    """Assemble root vnflight.rpy (LF-normalized text) from src/shim/ and target_matching.py."""
    assembled, _ = assemble_shim_with_map(shim_dir=shim_dir, manifest=manifest)
    return assembled


def locate_shim_line(
    line_no: int,
    *,
    shim_dir: Path = SHIM_DIR,
    manifest: tuple[dict[str, str], ...] = SHIM_MANIFEST,
) -> tuple[str, int]:
    """Map a 1-based line number in built vnflight.rpy back to ``(source, source_line)``."""
    if line_no < 1:
        raise ValueError(f"Shim line number must be >= 1, got {line_no}")
    _, line_map = assemble_shim_with_map(shim_dir=shim_dir, manifest=manifest)
    for built_start, built_end, source_label, source_start in line_map:
        if built_start <= line_no <= built_end:
            return source_label, source_start + (line_no - built_start)
    max_line = line_map[-1][1] if line_map else 0
    raise ValueError(f"Shim line {line_no} is out of range (1..{max_line})")


def build_shim(output: Path = SHIM_OUTPUT, *, shim_dir: Path = SHIM_DIR) -> bool:
    """Assemble vnflight.rpy with LF endings and write only when bytes changed."""
    assembled_bytes = assemble_shim(shim_dir=shim_dir).encode("utf-8")
    if output.is_file() and output.read_bytes() == assembled_bytes:
        return False
    output.write_bytes(assembled_bytes)
    return True


def sync_shim_target_matching() -> None:
    """Rebuild vnflight.rpy from src/shim/ including generated target_matching.py code."""
    build_shim(SHIM_OUTPUT)


def check_artifacts(output: Path = DEFAULT_OUTPUT, shim_output: Path = SHIM_OUTPUT,
                    *, single_file: bool = False, check_shim: bool = True,
                    check_dist: bool = True) -> list[str]:
    """Read-only staleness check for vnflight.rpy and dist/ artifacts."""
    stale: list[str] = []
    expected_shim_bytes = assemble_shim(SHIM_DIR).encode("utf-8") if check_shim else b""
    if not check_shim:
        pass
    elif not shim_output.is_file():
        stale.append(f"{shim_output} (missing)")
    elif shim_output.read_bytes() != expected_shim_bytes:
        stale.append(f"{shim_output} (out of date with src/shim/ or src/vnflight/target_matching.py)")

    if not check_dist:
        return stale
    runtime_bytes, entry_bytes = _build_artifact_bytes()
    if single_file:
        if not output.is_file() or output.read_bytes() != runtime_bytes:
            stale.append(f"{output} (out of date)")
    else:
        runtime = output.with_name(RUNTIME_NAME)
        if not runtime.is_file() or runtime.read_bytes() != runtime_bytes:
            stale.append(f"{runtime} (out of date)")
        if not output.is_file() or output.read_bytes() != entry_bytes:
            stale.append(f"{output} (out of date)")
    return stale


def main() -> None:
    parser = argparse.ArgumentParser(description="Build split or standalone vnflight artifacts")
    parser.add_argument("--output", "-o", default=str(DEFAULT_OUTPUT),
                        help=f"Output file (default: {DEFAULT_OUTPUT})")
    parser.add_argument("--shim-output", default=None,
                        help=f"Shim output path (default: {SHIM_OUTPUT} when building default output)")
    parser.add_argument("--shim-only", action="store_true",
                        help="Build only vnflight.rpy from src/shim/ without rebuilding dist/")
    parser.add_argument("--check", action="store_true",
                        help="Verify vnflight.rpy and dist/ are up-to-date without writing files")
    parser.add_argument("--locate-shim-line", type=int, default=None, metavar="LINE",
                        help="Map a 1-based line number in vnflight.rpy to its src/shim/ source line")
    parser.add_argument("--single-file", action="store_true",
                        help="Merge everything into the output script; omit for the faster "
                             "entry point plus _vnflight_runtime.py")
    args = parser.parse_args()

    if args.locate_shim_line is not None:
        try:
            source_label, source_line = locate_shim_line(args.locate_shim_line)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            raise SystemExit(1)
        print(f"{source_label}:{source_line}")
        return

    output = Path(args.output)
    shim_output = Path(args.shim_output) if args.shim_output else SHIM_OUTPUT

    # Only update root vnflight.rpy on default builds or when --shim-output is explicitly requested,
    # so test invocations like `--output <tmp>/vnflight_check.py` stay read-only on the checkout.
    builds_shim = bool(args.shim_only or args.shim_output
                       or (not args.single_file and output.resolve() == DEFAULT_OUTPUT.resolve()))

    if args.check:
        # Check what the same command without --check would write.
        stale = check_artifacts(output, shim_output, single_file=args.single_file,
                                check_shim=builds_shim, check_dist=not args.shim_only)
        if stale:
            print("Stale generated artifact(s):", file=sys.stderr)
            for item in stale:
                print(f"  {item}", file=sys.stderr)
            raise SystemExit(1)
        print("All generated artifacts are up-to-date.", file=sys.stderr)
        return

    if args.shim_only:
        shim_output.parent.mkdir(parents=True, exist_ok=True)
        build_shim(shim_output)
        print(f"Built shim {shim_output}.", file=sys.stderr)
        return

    if builds_shim:
        shim_output.parent.mkdir(parents=True, exist_ok=True)
        build_shim(shim_output)

    print("Building standalone vnflight..." if args.single_file else
          "Building vnflight entry point and runtime...", file=sys.stderr)
    output.parent.mkdir(parents=True, exist_ok=True)
    build(output, single_file=args.single_file)
    print("Done.", file=sys.stderr)


if __name__ == "__main__":
    main()
