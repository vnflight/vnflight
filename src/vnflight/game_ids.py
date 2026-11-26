"""Separate credential identity from an operator's friendly game selector.

Identity is case-insensitive but retains punctuation and Unicode spelling.
Friendly selection may ignore separators and Unicode presentation differences;
callers must refuse collisions before selecting a concrete slot/credential.
"""
import unicodedata


def game_identity_key(value):
    return str(value or "").lower()


def game_selector_key(value):
    text = unicodedata.normalize("NFC", str(value or "").casefold())
    return "".join(c for c in text if c.isalnum() or unicodedata.category(c).startswith("M"))
