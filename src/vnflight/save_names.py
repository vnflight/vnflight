"""Portable aliases for display names, independent of save-file operations."""
import hashlib
import re
import unicodedata


def _save_slot_from_display_name(name: str) -> str:
    """Keep lossless names readable; hash every lossy conversion separately.

    NFC-equivalent display names identify one checkpoint. Case, punctuation,
    whitespace and truncated suffixes otherwise remain significant. Existing
    files are never renamed: their physical slots remain explicit load targets.
    """
    normalized = unicodedata.normalize("NFC", str(name or ""))
    if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", normalized) and len(normalized) <= 72:
        return "named-" + normalized
    slug = re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-") or "checkpoint"
    digest = hashlib.sha256(normalized.encode("utf-8", "surrogatepass")).hexdigest()[:32]
    return "namedh-" + slug[:38].rstrip("-") + "-" + digest


# A load's arguments: the slot it loads, and for a named load the flag and
# display name that only word its receipt.
LOAD_ARGUMENT_KEYS = frozenset({"slot", "name_derived", "display_name"})


def load_identity(args):
    """The one load identity (R1-2): the slot it loads, derived for a name.

    Resuming a load compares this, never the whole payload: a named load
    carries ``name_derived``/``display_name`` beside its derived slot, and
    the client's pending record, the bridge's retained restoration and its
    replay signature must all name the same load for the same slot. Returns
    None for anything that is not a load's argument set.
    """
    if not isinstance(args, dict) or not set(args) <= LOAD_ARGUMENT_KEYS:
        return None
    slot = args.get("slot")
    return slot if isinstance(slot, str) and slot.strip() else None
