"""Pure-Python port of Ren'Py 7.5.2 textsupport.tokenize + extras.filter_text_tags
(renpy/text/textsupport.pyx:87-157, renpy/text/extras.py:129-171)."""
TEXT, TAG, PARAGRAPH = 1, 2, 3


def tokenize(s):
    s = str(s)
    T, L, G = 1, 2, 3
    state = T
    buf = u''
    rv = []
    for c in s:
        if state == T:
            if c == u'\n':
                if buf:
                    rv.append((TEXT, buf))
                rv.append((PARAGRAPH, u''))
                buf = u''
            elif c == u'{':
                state = L
            else:
                buf += c
        elif state == L:
            if c == u'{':
                buf += c
                state = T
            elif c == u'}':
                raise Exception("Empty text tag in {0!r}.".format(s))
            else:
                if buf:
                    rv.append((TEXT, buf))
                buf = c
                state = G
        else:
            if c == u'}':
                rv.append((TAG, buf))
                buf = u''
                state = T
            else:
                buf += c
    if state != T:
        raise Exception("Open text tag at end of string {0!r}.".format(s))
    if buf:
        rv.append((TEXT, buf))
    return rv


def filter_text_tags(s, allow=None, deny=None):
    if (allow is None) == (deny is None):
        raise Exception("Only one of the allow and deny keyword arguments should be given")
    rv = []
    for tokentype, text in tokenize(str(s)):
        if tokentype == PARAGRAPH:
            rv.append("\n")
        elif tokentype == TAG:
            kind = text.partition("=")[0]
            if kind and kind[0] == "/":
                kind = kind[1:]
            if allow is not None:
                if kind in allow:
                    rv.append("{" + text + "}")
            elif kind not in deny:
                rv.append("{" + text + "}")
        else:
            rv.append(text.replace("{", "{{"))
    return "".join(rv)
