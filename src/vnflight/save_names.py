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


LOAD_ARGUMENT_KEYS = frozenset({"slot", "name_derived", "display_name", "other"})


def load_identity(args):
    """The requested slot key, which alone cannot identify a load."""
    if not isinstance(args, dict) or not set(args) <= LOAD_ARGUMENT_KEYS:
        return None
    slot = args.get("slot")
    return slot if isinstance(slot, str) and slot.strip() else None


def load_retry_args(args):
    """Preserve the lookup kind, original key and shared-save permission.

    The shim searches owner-tagged files for a name, but prefers an exact
    filename for a slot. The same key can therefore select different files.
    """
    slot = load_identity(args)
    if slot is not None:
        identity = {"slot": slot}
        if args.get("name_derived") is True:
            # A compact file lookup also checks the display name. Verify its
            # key before dropping the label from retained selector evidence.
            if "display_name" in args:
                name = args["display_name"]
                if not isinstance(name, str) or _save_slot_from_display_name(name) != slot:
                    return {}
            identity["name_derived"] = True
        if args.get("other") is True:
            identity["other"] = True
        return identity
    # A bare shared quick-load request names no slot. Only the same
    # selector can recover it, even after the engine reports a physical slot.
    if isinstance(args, dict) and set(args) == {"other"} and args["other"] is True:
        return {"other": True}
    return {}
