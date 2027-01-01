"""Pure label matching, copied into the standalone shim by build_vnflight.py.

Keep these functions compatible with Python 2.7. They consume display text,
never markup or expressions. IDs, literal labels, normalized labels, then partial
matches ranked by kind (whole-word prefix, whole words later in the label,
prefix ending mid-word, later word start ending mid-word) are separate ranks;
a tie at any rank refuses.
"""


def control_label_text(value):
    try:
        text_type = unicode
    except NameError:
        text_type = str
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value if isinstance(value, text_type) else text_type(value or "")


def control_label_visible_text(value):
    """The visible alias shared by rendering and lookup; wire values stay raw."""
    import re
    sequences = (
        r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c|$)"
        r"|(?:\x1b[P^_X]|[\x90\x98\x9e\x9f])[\s\S]*?(?:\x1b\\|\x9c|$)"
        r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
        r"|\x1b[ -/]*[@-~]"
    )
    text = re.sub(sequences, "", control_label_text(value))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace(u"\u2028", "\n").replace(u"\u2029", "\n").replace(u"\x85", "\n")
    # Invisible format characters (zero-width space, direction marks, BOM,
    # soft hyphen) neither display nor type; they must not defeat marker
    # quoting or exact label matching. ZWNJ/ZWJ shape visible text (Persian
    # spellings, emoji sequences), so only match keys drop those.
    text = re.sub(u"[\u00ad\u200b\u200e\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]", "", text)
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text).replace("\t", " ")


def control_label_width_fold(text):
    """Fullwidth ASCII forms (U+FF01-FF5E) and the ideographic space match as
    their ASCII forms, so act("rest") and a fullwidth "rest" both keep word
    boundaries in a fullwidth "Forest". A fixed table, the same on every
    interpreter (Ren'Py 6.99.4 has no unicodedata for NFKC)."""
    return u"".join(u"%c" % (ord(char) - 0xFEE0) if 0xFF01 <= ord(char) <= 0xFF5E else char
                    for char in text).replace(u"\u3000", u" ")


def control_label_key(value, exact=False):
    text = control_label_width_fold(control_label_visible_text(value)).replace(
        u"\u200c", u"").replace(u"\u200d", u"")
    for chars, replacement in (
            (u"\u2018\u2019\u201a\u201b\u2032", u"'"),
            (u"\u201c\u201d\u201e\u201f\u2033\u00ab\u00bb", u'"'),
            (u"\u2013\u2014", u"-")):
        for char in chars:
            text = text.replace(char, replacement)
    text = u" ".join(text.split())
    if exact:
        text = text.lower()
        if text.startswith("[") and text.endswith("]"):
            text = text[1:-1].strip() or text
        # Decoration may be ignored around words, never used to prove that
        # two different punctuation-only labels mean the same thing.
        text = text.rstrip(u" .,!?;:\u2026") or text
    return text


def control_label_aliases(row, ids=True):
    """Names a row answers to; ids=False keeps only names a part may match.

    exact_aliases (a printed line such as "2: Go right") name the row only
    whole, like its id.
    """
    label = control_label_text(row.get("display_label") or row.get("label"))
    aliases = [label]
    for field in ("id", "annotation", "description") if ids else ("annotation", "description"):
        value = row.get(field)
        if value is not None and value != "":
            value = control_label_text(value)
            aliases.extend((value, value + u": " + label))
    aliases.extend(control_label_text(value) for value in row.get("aliases", ()) if value)
    if ids:
        aliases.extend(control_label_text(value) for value in row.get("exact_aliases", ()) if value)
    return aliases


def control_label_is_prompt(row):
    return bool(row.get("caption") or row.get("is_caption"))


def control_label_is_hidden_chrome(row):
    """The stock Ren'Py quick menu as the focus fallback reports it.

    state and wait never print these rows (lifecycle uses this predicate),
    so they answer only to their exact label: a partial act("Load") must
    not click Q.Load. Q.Load is QuickLoad(), a FileLoad
    on the quick page, so its scraped action name is "FileLoad".
    """
    # The focus fallback, or a legacy template's quick menu drawn inside its
    # nvl or input screen (Ren'Py 6.99).
    if control_label_text(row.get("screen")) not in (u"_focus_list", u"nvl", u"input"):
        return False
    label = control_label_text(row.get("label") or row.get("display_label")).strip().lower()
    if label.endswith(u" (right click)"):
        label = label[:-len(u" (right click)")]
    if label in (u"", u"[unlabelled]"):
        # An image-only quick-menu button is chrome when its SDK action opens
        # a standard menu screen (Slay the Princess: history/save/preferences).
        return any(control_label_text(value).strip() in (
            u"ShowMenu screen=history", u"ShowMenu screen=save", u"ShowMenu screen=load",
            u"ShowMenu screen=preferences", u"ShowMenu screen=game_menu",
            u"ShowMenu screen=main_menu") for value in row.get("action_strs") or ())
    if label not in (u"auto", u"auto forward", u"auto-forward", u"back", u"f. skip", u"f.skip",
                     u"fast skip", u"history", u"load",
                     u"load game", u"prefs", u"preferences", u"q. load", u"q.load", u"q. save",
                     u"q.save", u"quick load", u"quick save", u"save", u"save game", u"skip"):
        return False
    return any(control_label_text(action) in (
        u"FileLoad", u"FileSave", u"FileTakeScreenshot", u"QuickLoad", u"QuickSave",
        u"Rollback", u"ShowMenu", u"Skip", u"ToggleField")
        for action in row.get("actions") or row.get("action_names") or ())


def match_control_label(target, rows):
    """Return (row, tied rows, exact); never guess or re-interpret an ID.

    Rows the agent was shown come first through every pass: a menu's
    prompt never shadows a choice (choices rank first, so a choice that
    matches only on a looser pass still wins, and the prompt is matched
    exactly only when no choice matches). Unprinted quick-menu chrome is
    matched last and by exact label only, so it never ties with or beats a
    printed row: act("back") takes "Back to hub", not the hidden Back.
    """
    target = control_label_text(target).strip()
    if not target:
        return None, None, False
    rows = list(rows)
    chrome = [row for row in rows if control_label_is_hidden_chrome(row)]
    shown = [row for row in rows if not control_label_is_hidden_chrome(row)]
    found = control_label_ranked_match(
        target, [row for row in shown if not control_label_is_prompt(row)], partial=True)
    for tier in ([row for row in shown if control_label_is_prompt(row)], chrome):
        if found[0] is None and not found[1] and tier:
            found = control_label_ranked_match(target, tier, partial=False)
    return found


def control_label_ranked_match(target, rows, partial):
    # Id and index have explicit selectors. A digit label must never
    # match a different row solely by its numeric id.
    use_ids = not target.isdigit()
    identities = [row for row in rows if use_ids and row.get("id") == target]
    literal = control_label_key(target)
    exact = control_label_key(target, exact=True)
    ranks = [
        identities,
        [row for row in rows if any(control_label_key(alias) == literal
                                   for alias in control_label_aliases(row, ids=use_ids))],
        [row for row in rows if any(control_label_key(alias, exact=True) == exact
                                   for alias in control_label_aliases(row, ids=use_ids))],
    ]
    for candidates in ranks:
        if candidates:
            return ((candidates[0], None, True) if len(candidates) == 1
                    else (None, candidates, True))
    if not partial or len(exact) < 2:
        return None, None, False
    # A partial name matches only what was shown: an unseen row id such as
    # "quest_log:Close" made act("quest") click Close over "Read quest
    # notes". Ids still match exactly above.
    # One ranked pass by match kind; the best kind wins and a tie refuses.
    # Descriptions and annotations count as prefixes, like the label; only
    # the label is searched past its start.
    ranked = []
    for row in rows:
        if control_label_text(row.get("display_label") or row.get("label")).startswith(u"[image button, "):
            continue
        kinds = [control_label_match_kind(control_label_key(alias, exact=True), exact, False)
                 for alias in control_label_aliases(row, ids=False)]
        # A picture's position is not searched, only the name before it.
        label = control_label_text(row.get("display_label") or row.get("label")).partition(u" [image button, ")[0]
        kinds.append(control_label_match_kind(control_label_key(label, exact=True), exact, True))
        kinds = [kind for kind in kinds if kind is not None]
        if kinds:
            ranked.append((min(kinds), row))
    best = min([kind for kind, _ in ranked] or [None])
    candidates = [row for kind, row in ranked if kind == best]
    return ((candidates[0], None, False) if len(candidates) == 1
            else (None, candidates or None, False))


def control_label_letter(char):
    """Letters, digits and combining marks (Indic vowel signs and viramas,
    combining accents: category M) in any script."""
    if char.isalnum():
        return True
    try:
        import unicodedata  # Missing from the Ren'Py 6.99.4 Windows build.
    except ImportError:
        # Without it every non-ASCII character joins words: fewer word
        # boundaries can only refuse, never match inside a word.
        return ord(char) > 127
    return unicodedata.category(char).startswith("M")


def control_label_spaceless(char):
    """Scripts written without spaces between words (Thai, Lao, Tibetan,
    Myanmar, Khmer, and CJK and later blocks from U+2E80, except Hangul)."""
    code = ord(char)
    return (0x0E00 <= code < 0x10A0 or 0x1780 <= code < 0x1800) or (
        code >= 0x2E80 and not control_label_hangul(char))


def control_label_hangul(char):
    code = ord(char)
    return (0x1100 <= code < 0x1200 or 0x3130 <= code < 0x3190 or 0xA960 <= code < 0xA980
            or 0xAC00 <= code < 0xD800)


def control_label_word_char(char):
    """Letters form words; the rest separates. Scripts without spaces have
    no word boundaries to respect, so their characters never join words."""
    return not control_label_spaceless(char) and control_label_letter(char)


def control_label_splits_number(text, index, end):
    """Whether text[index:end] starts or ends inside a longer number:
    "Buy 1" in "Buy 10", "Pay 1" in "Pay 1,000 gold" or "Pay 1 000 gold".
    A space or an apostrophe joins only a group of three digits."""
    import re
    return bool(
        re.match(r"(?u)\d", text[end - 1]) and re.match(r"(?u)[.,]?\d|[ ']\d{3}(?!\d)", text[end:])
        or re.match(r"(?u)\d", text[index]) and (
            re.search(r"(?u)\d[.,]?$", text[:index])
            or re.search(r"(?u)\d[ ']$", text[:index]) and re.match(r"(?u)\d{3}(?!\d)", text[index:])))


def control_label_match_kind(text, part, inside):
    """How part matches text: 0 a whole-word prefix, 1 whole words later in
    the text, 2 a prefix ending mid-word, 3 later words ending mid-word; None
    when part does not occur at a word start (or, unless inside, at 0).

    act("Rest") must not pick "I walk into the forest." nor act("Talk")
    "I stalk the deer.", and "Take a rest" outranks "Restart the
    day", while act("Foggy Lake") still finds "[map: Foggy Lake - 45m]" and
    act("Rest") alone still finds "Restart chapter". A part that begins or
    ends with punctuation names its own boundary there. A part never splits
    a number: "Buy 1" is not "Buy 10". A part of 2-3
    characters matches only when it holds Hangul or a script without spaces
    (a Korean or CJK word), and only whole: in scripts without spaces that
    means the label's start or a segment set off by spaces or punctuation.
    Short Latin parts never match partially, so act("re") never finds
    "Restart" and act("The") no story line. Callers pass a part of at
    least 2 characters.
    """
    short = len(part) <= 3
    if short and not any(control_label_spaceless(char) or control_label_hangul(char)
                         for char in part):
        return None
    joins = control_label_word_char(part[0])
    ends = control_label_word_char(part[-1])
    best = None
    index = text.find(part)
    while index >= 0 and (inside or not index):
        end = index + len(part)
        if not (joins and index and control_label_word_char(text[index - 1])) and not (
                short and index and (control_label_letter(text[index - 1])
                                     or end < len(text) and control_label_letter(text[end]))) and not (
                control_label_splits_number(text, index, end)):
            whole = not (ends and end < len(text) and control_label_word_char(text[end]))
            kind = (0 if whole else 2) + (1 if index else 0)
            if whole or not short:
                best = kind if best is None else min(best, kind)
        index = text.find(part, index + 1)
    return best


def digit_label_conflicts(selector, controls):
    """A numeric selector must not silently select another digit-labelled row."""
    selector = control_label_text(selector).strip()
    if not selector or any(char not in "0123456789" for char in selector):
        return []
    number = int(selector)
    return [row for row in controls if
            control_label_key(row.get("label"), exact=True) == selector
            and row.get("number") != number]
