"""The ``info`` tool: read-only game information outside the current screen.

``state`` shows the current screen and its choices; the game's status,
stats and inventory are read here. ``info()`` lists every block (a block
the adapter marks ``collapse="closed"`` as its header and one summary
line); ``info(node="INVENTORY")`` returns one block in full, with its
children.

The tree is built from one state read: the built-in blocks STATUS (the
adapter's one-line summary), STATS (every stat no other block lists) and
INVENTORY, and the blocks an adapter registers
(``_vnf_register_info_block``: a header, a parent, the stat keys it shows
and their display names, a fold default). Nothing here is recorded: no delivered rows, no preferences,
no numbered table. Section folding of the replies that show the screen
(``sections.py``) is separate; only the name matching rules are shared.
"""
from __future__ import annotations

from typing import Any

from .format import _inventory_item_parts, _inventory_item_label, _stat_value_text
from .render_text import render_game_label
from .sections import _section_key, short_name

BUILTIN_BLOCKS = ("STATUS", "STATS", "INVENTORY")
INFO_ARGUMENTS = ("node", "format")
_MAX_NODE_LENGTH = 200


def info_arguments(params: dict):
    """The requested node (None for the whole listing), or an error text.

    Returns ``(node, error)``. An empty value counts as absent: clients
    fill optional arguments with "".
    """
    unknown = sorted(key for key in params
                     if not str(key).startswith("_") and key not in INFO_ARGUMENTS)
    if unknown:
        return None, "Unknown argument {}; info takes node.".format(
            ", ".join(repr(key) for key in unknown))
    node = params.get("node")
    if node is None:
        return None, None
    if not isinstance(node, str) or len(node) > _MAX_NODE_LENGTH:
        return None, "node must be a block name, as its header reads."
    return (node.strip() or None), None


def _info_label(value: Any) -> str:
    return render_game_label(value)


def _stat_rows(stats: dict, keys, labels: dict) -> list:
    """Rows for ``keys`` present in ``stats``: label, value and, when the
    adapter sends ``<key>_desc`` beside ``<key>``, that text as a note."""
    rows = []
    for key in keys:
        value = stats.get(key)
        if value is None:
            continue
        row = {"key": key, "label": _info_label(labels.get(key) or key), "value": value}
        note = stats.get(str(key) + "_desc")
        if note not in (None, "") and note != value:
            row["note"] = note
        rows.append(row)
    return rows


def _paired_notes(stats: dict) -> set:
    """``<key>_desc`` keys that render as their ``<key>`` row's note: only
    when that row is shown (``_stat_rows`` skips a None value); otherwise
    the text is a row of its own."""
    return {key for key in stats
            if str(key).endswith("_desc") and stats.get(str(key)[:-len("_desc")]) is not None}


def _info_inventory_rows(inventory) -> list:
    items = inventory.get("current") if isinstance(inventory, dict) else inventory
    rows = []
    for item in items if isinstance(items, list) else ():
        if _inventory_item_label(item) is None:
            continue  # A tracked item the player holds none of.
        name, quantity = _inventory_item_parts(item)
        row = {"label": _info_label(name), "text": _info_label(_inventory_item_label(item))}
        if isinstance(quantity, (int, float)) and not isinstance(quantity, bool):
            row["quantity"] = quantity
        if isinstance(item, dict):
            for field in ("type", "description"):
                if isinstance(item.get(field), str) and item[field].strip():
                    row[field] = _info_label(item[field])
        rows.append(row)
    return rows


def _block(name: str, header: str, kind: str, **fields) -> dict:
    block = {"name": name, "header": _info_label(header), "kind": kind, "rows": [], "children": [],
             "collapse": "open"}
    block.update(fields)
    return block


def _registrations(meta) -> dict:
    """The adapter's info block metadata (``_vnf_register_info_block``),
    each entry checked; a malformed one is ignored."""
    regs = {}
    for name, entry in (meta.items() if isinstance(meta, dict) else ()):
        if not (isinstance(name, str) and name.strip() and isinstance(entry, dict)
                and isinstance(entry.get("header"), str) and entry["header"].strip()):
            continue
        keys = entry.get("keys") if isinstance(entry.get("keys"), list) else []
        labels = entry.get("labels") if isinstance(entry.get("labels"), dict) else {}
        order = entry.get("order")
        regs[name] = {
            "header": entry["header"],
            "parent": entry.get("parent") if isinstance(entry.get("parent"), str) else None,
            "keys": [key for key in keys if isinstance(key, str)],
            "labels": {key: value for key, value in labels.items()
                       if isinstance(key, str) and isinstance(value, str) and value.strip()},
            "collapse": "closed" if entry.get("collapse") == "closed" else "open",
            "order": order if type(order) is int else 0,
        }
    return regs


def build_info_tree(run: dict) -> list:
    """The top-level blocks of one run's information (``format.run_info``),
    each ``{"name", "header", "kind", "rows", "children", "collapse",
    "path"}``. A block with nothing to show is left out.

    Built in: STATUS (the adapter's ``_summary``), STATS (every stat no
    registered block lists) and INVENTORY. An adapter's registered blocks
    take the stat keys they list, in their order, under their parent (a
    block whose parent is unknown, or circular, sits at the top level).
    Registering a built-in block's name sets its header, labels and
    collapse.
    """
    stats = run.get("stats") if isinstance(run.get("stats"), dict) else {}
    regs = _registrations(run.get("info_blocks"))
    custom = sorted((name for name in regs if name not in BUILTIN_BLOCKS),
                    key=lambda name: (regs[name]["order"], name))
    notes = _paired_notes(stats)
    claimed = {key for name in custom for key in regs[name]["keys"]}

    def builtin(name, default_header, kind, **fields):
        reg = regs.get(name) or {}
        block = _block(name, reg.get("header") or default_header, kind, **fields)
        block["collapse"] = reg.get("collapse", "open")
        return block

    nodes = {}
    summary = stats.get("_summary")
    if isinstance(summary, str) and summary.strip():
        nodes["STATUS"] = builtin("STATUS", "STATUS", "status", text=_info_label(summary))
    public = [key for key in stats if not str(key).startswith("_")
              and key not in claimed and key not in notes]
    nodes["STATS"] = builtin("STATS", "STATS", "stats",
                             rows=_stat_rows(stats, public, (regs.get("STATS") or {}).get("labels") or {}))
    label = stats.get("_inventory_label")
    nodes["INVENTORY"] = builtin(
        "INVENTORY", label.upper() if isinstance(label, str) and label.strip() else "INVENTORY",
        "inventory", rows=_info_inventory_rows(run.get("inventory")))
    for name in custom:
        reg = regs[name]
        block = _block(name, reg["header"], "stats",
                       rows=_stat_rows(stats, [key for key in reg["keys"] if key not in notes], reg["labels"]))
        block["collapse"] = reg["collapse"]
        nodes[name] = block

    def circular(name):
        # A parent chain that comes back to the block would hide it.
        parent = regs[name]["parent"]
        for _ in range(len(regs)):
            if parent == name:
                return True
            if parent not in regs:
                return False
            parent = regs[parent]["parent"]
        return False

    top = [nodes[name] for name in BUILTIN_BLOCKS if name in nodes]
    for name in custom:
        parent = regs[name]["parent"]
        if parent in nodes and not circular(name):
            nodes[parent]["children"].append(nodes[name])
        else:
            top.append(nodes[name])
    blocks = _prune(top)
    _set_paths(blocks, ())
    return blocks


def _prune(blocks) -> list:
    """Blocks with something to show: text, rows, or such a child."""
    kept = []
    for block in blocks:
        block["children"] = _prune(block["children"])
        if block.get("text") or block["rows"] or block["children"]:
            kept.append(block)
    return kept


def _set_paths(blocks, parent: tuple) -> None:
    for block in blocks:
        block["path"] = parent + (block["header"],)
        _set_paths(block["children"], block["path"])


def path_name(block: dict) -> str:
    return "/".join(block["path"])


def _walk(blocks):
    for block in blocks:
        yield block
        yield from _walk(block["children"])


def _names(block: dict) -> set:
    # Only the name the block shows: a renamed block (an adapter's
    # inventory label) is not also reachable by its built-in name.
    return {_section_key(block["header"]), _section_key(short_name(block["header"]))}


def _info_quoted(names) -> str:
    return ", ".join('"{}"'.format(name) for name in names)


def _shared_path_note(name: str, every: list) -> str:
    """For a full name more than one block reads as (a header with a "/" in
    it beside a nested block): how many, and where the nested ones are read."""
    same = [block for block in every if _section_key(path_name(block)) == _section_key(name)]
    if len(same) < 2:
        return ""
    note = '"{}" names {} blocks; they cannot be told apart by that name.'.format(name, len(same))
    parents = ["/".join(block["path"][:-1]) for block in same if len(block["path"]) > 1]
    if parents:
        note += " Read {} to see the one inside it.".format(" or ".join('"{}"'.format(p) for p in parents))
    return note


def find_block(blocks: list, node: str):
    """``(block, None)`` for the block ``node`` names, or ``(None, refusal
    fields)``.

    A node is named by its header, its short name (the header without a
    trailing parenthetical), or its full path (``STATS/Skills``),
    case-insensitive and whitespace-folded. A bare child name is accepted
    when it names one block in the whole tree.
    """
    wanted = _section_key(node)
    every = list(_walk(blocks))
    by_path = [block for block in every if _section_key(path_name(block)) == wanted]
    if len(by_path) == 1:
        return by_path[0], None
    if by_path:
        # Never fall through to a header match: it would pick one of them.
        return None, dict(reason="ambiguous_info_block", error=_shared_path_note(path_name(by_path[0]), every))
    for scope in (blocks, every):
        found = [block for block in scope if wanted in _names(block)]
        if len(found) == 1:
            return found[0], None
        if len(found) > 1:
            names = list(dict.fromkeys(path_name(block) for block in found))
            notes = [_shared_path_note(name, every) for name in names]
            return None, dict(reason="ambiguous_info_block", error=" ".join([
                '"{}" names more than one block: {}. Use the full name.'.format(node, _info_quoted(names))]
                + [note for note in notes if note]))
    # A copied display header can include a fold marker or inventory count.
    # An authored name or path takes priority over generated decorations.
    decorated = [block for block in every if wanted in {
        _section_key(_header_line(block, folded=folded)[4:-4]) for folded in (True, False)}]
    if len(decorated) == 1:
        return decorated[0], None
    if decorated:
        return None, dict(reason="ambiguous_info_block",
                          error=_shared_path_note(path_name(decorated[0]), every))
    if "/" in node:
        # Walk the path: name the parent's own blocks when it matched.
        level, parent = blocks, None
        for segment in [part for part in node.split("/") if part.strip()]:
            key = _section_key(segment)
            found = [block for block in level if key in _names(block)]
            if len(found) != 1:
                break
            parent = found[0]
            level = parent["children"]
        else:
            if parent is not None:
                return parent, None
        if parent is not None:
            return None, dict(reason="unknown_info_block", error=(
                'No block named "{}". {} holds: {}.'.format(
                    node, path_name(parent), _info_quoted(path_name(child) for child in parent["children"]))
                if parent["children"] else
                'No block named "{}"; {} has no blocks inside it.'.format(node, path_name(parent))))
    return None, dict(reason="unknown_info_block", error='No block named "{}". Blocks: {}.'.format(
        node, _info_quoted(path_name(block) for block in blocks)))


def _count(block: dict) -> int:
    return len(block["rows"]) + sum(_count(child) for child in block["children"])


def _summary_line(block: dict) -> str:
    if block["kind"] == "status":
        return block.get("text") or ""
    count = _count(block)
    noun = "item" if block["kind"] == "inventory" else "entry"
    plural = "entries" if noun == "entry" else "items"
    return "{} {}".format(count, noun if count == 1 else plural)


def _header_line(block: dict, *, folded: bool = False) -> str:
    name = path_name(block)
    if folded:
        return "--- {} (closed) ---".format(name)
    if block["kind"] == "inventory":
        return "--- {} ({}) ---".format(name, len(block["rows"]))
    return "--- {} ---".format(name)


def _row_line(block: dict, row: dict) -> str:
    if block["kind"] == "inventory":
        return "• " + row["text"]
    line = "{}: {}".format(row["label"], _stat_value_text(row["value"]))
    if "note" in row:
        line += " ({})".format(_stat_value_text(row["note"]))
    return line


def _block_lines(block: dict, *, full: bool) -> list:
    if not full and block["collapse"] == "closed":
        return [_header_line(block, folded=True), _summary_line(block)]
    lines = [_header_line(block)]
    if block["kind"] == "status":
        lines.append(block.get("text") or "")
    lines += [_row_line(block, row) for row in block["rows"]]
    for child in block["children"]:
        lines += _block_lines(child, full=full)
    return lines


def _json_row(block: dict, row: dict) -> dict:
    if block["kind"] == "inventory":
        return {key: row[key] for key in ("label", "quantity", "type", "description") if key in row}
    value = row["value"]
    out = {"label": row["label"],
           "value": value if isinstance(value, (bool, int, float))
           else _stat_value_text(value)}
    if "note" in row:
        out["note"] = _stat_value_text(row["note"])
    return out


def _json_block(block: dict, *, full: bool) -> dict:
    out = {"name": path_name(block)}
    if not full and block["collapse"] == "closed":
        out.update(folded=True, summary=_summary_line(block))
        return out
    if block["kind"] == "status":
        out["text"] = block.get("text") or ""
    if block["rows"]:
        out["rows"] = [_json_row(block, row) for row in block["rows"]]
    if block["children"]:
        out["children"] = [_json_block(child, full=full) for child in block["children"]]
    return out


def render_info(blocks: list, node, fmt: str) -> dict:
    """The info reply for the whole tree (``node`` None) or one node."""
    from .action_outcome import refusal
    if node is not None:
        block, refused = find_block(blocks, node)
        if refused is not None:
            return refusal(refused["reason"], refused["error"])
        if fmt == "json":
            out = _json_block(block, full=True)
            out["node"] = out.pop("name")
            return out
        return {"text": "\n".join(_block_lines(block, full=True))}
    if fmt == "json":
        return {"blocks": [_json_block(block, full=False) for block in blocks]}
    if not blocks:
        return {"text": "The game shows no information outside the current screen."}
    return {"text": "\n".join(line for block in blocks for line in _block_lines(block, full=False))}
