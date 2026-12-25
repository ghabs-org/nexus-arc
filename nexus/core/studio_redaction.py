"""Hide credentials in text that people or other tools may read.

One pass over the text: find the name of a credential, work out where its value
ends, and replace only that value, so other fields on the line stay readable.
Where a value could reach further than it seems, more is hidden rather than less.
"""

import re

HIDDEN = "[redacted]"
# "=", ":", "=>" and "%3A", after an optional closing quote or bracket as in headers["X"] =
_ASSIGN = r"""(?:[\\"'`]|%(?:25)*2[27])*\]?\s*(?:[:=]+>?|%(?:25)*3[AD])"""
_KEY = re.compile(
    rf"""(?ix)
    (?P<header>authorization|cookie)(?:{_ASSIGN}|[\\"']+\s*,)(?:[ \t]|\r?\n[ \t]+)*
    | bearer(?:{_ASSIGN}\s*|(?:\s|\+|%(?:25)*20)+)
    | (?:(?:api|access|secret(?:[_-]?access)?)[_-]?key|token|password|passwd|pwd|secret
        |(?:(?<=[?&])|(?<=%3F)|(?<=%26))key){_ASSIGN}\s*
    """
)
# User and password in any URL, up to the last "@" before the path. A port is not a password.
_URL_CHARACTER = r"""(?!["'`]\s*[,}\])]|://)[^\s"""
_URL_AUTH = re.compile(
    rf"""(://)[^\s/@:"']{{0,256}}:(?!\d+(?:[/\s"',]|$))
    (?:(?:{_URL_CHARACTER}/]){{0,1024}}@|(?:{_URL_CHARACTER}]){{0,1024}}@)""",
    re.X,
)
_CLOSED = r"""(?=[\\"'`)}\]/>]{0,32}(?:[\s,;&]|$|(?<=\\)[rnt]))"""
_OPEN = r"""[\[(]*\s*(?:[bruf]{1,2}(?=["']))?"""
# A quote inside the value does not end it unless something that follows a value comes next.
_QUOTED = re.compile(
    rf"""{_OPEN}(["'`])(?P<value>(?:(?!\1{_CLOSED})(?:\\.|[^\r\n]))*)(?P<end>\1)?"""
)
_ESCAPED = re.compile(
    rf"""{_OPEN}(\\+)(["'`])(?P<value>(?:(?!(?<!\\)\1\2{_CLOSED})(?:\\.|[^\r\n]))*)(?P<end>\1\2)?"""
)
_OPENING = re.compile(rf"""{_OPEN}(\\*["'`])""")
# Then the opening quote belonged to the text around it, as in {"m": "password=", "error": ...}
_NEXT_FIELD = re.compile(r"""["'`]\s*,\s*["'`][\w.-]{1,64}["'`]\s*:""")
_NEXT_ITEM = re.compile(r"""\s*,\s*(?=\\*["'`])""")
_ENCODED = re.compile(r"(?:(?!%0[AD]|%26|%2C(?:%20|\+)*%22)[^\s&])+", re.I)
_PLAIN = re.compile(r"""(?:[^\s,;&]|[,;&](?!\s|$|\\*["'{\[]|[A-Za-z_][\w.-]{0,63}\s*[:=]))+""")

# Parts of a header value that is not quoted. "\n" may also be written out as an escape.
_WORD = re.compile(r"(?:(?!\\{1,16}[rn])[^\s,;])+")
_PARAMETER = re.compile(r"""[A-Za-z_][\w.-]{0,63}\s*=\s*\\*"[^"\r\n]*\"""")
_GAP = re.compile(r"(?:[ \t,;]|(?P<fold>(?:\r?\n|(?:\\+r)?\\+n)[ \t]+))+")
_WORD_CLOSED = re.compile(r"""\\*["'`][}\])]*$""")
_FIELD = re.compile(
    r"""[\\"'{]*([A-Za-z_][\w.-]{0,63})[\\"']*\s*
    (?:(?P<colon>:)(?=[\s"'\\{\[\d]|$)|=(?=[^\s=,;])(?!\\*["'](?:[\s,;)}\]]|$)))""",
    re.X,
)
# Fields that are never part of a credential, so they end a list of header parameters.
_REPORT = re.compile(
    r"(?i)(?:error|status)(?:[_-]\w+)?|errors|message|msg|reason|details?|request[_-]?id|method|level"
)


def _header_end(text, start, cookie):
    """End of an unquoted header value: a scheme, then a credential or name=value parameters."""
    end, words, parameters = start, 0, cookie
    while True:
        part = _PARAMETER.match(text, end) or _WORD.match(text, end)
        if not part:
            return end
        end, words = part.end(), words + 1
        closed = part.re is _WORD and _WORD_CLOSED.search(part.group()[-32:])
        if closed:
            # The quote around the whole header, as in curl -H "Authorization: ..."
            return end - len(closed.group())
        gap = _GAP.match(text, end)
        if not gap or gap.end() == len(text):
            return end
        listed = "," in gap.group() or ";" in gap.group()
        if gap["fold"] and not listed and words > 1:
            return end
        field = _FIELD.match(text, gap.end())
        if field:
            cookie_part = cookie and ";" in gap.group()
            if field["colon"] or _REPORT.fullmatch(field[1]) and not cookie_part:
                return end
            if not parameters:
                if words > 1 or listed:
                    return end
                parameters = True
        end = gap.end()


def _plain_end(text, start):
    """End of a value without quotes, or of one whose opening quote never closes."""
    found = _PLAIN.match(text, start)
    if not found or not _OPENING.match(text, start):
        return found.end() if found else start
    while gap := _GAP.match(text, found.end()):
        more = None if _FIELD.match(text, gap.end()) else _PLAIN.match(text, gap.end())
        if not more:
            break
        found = more
    return found.end()


def _quoted(text, start, unclosed):
    """The quoted value at this position, or None without one or without its closing quote.

    ``unclosed`` keeps, for each kind of quote, how far a search already failed. A later
    search would fail at the same place, so text full of open quotes is read only once.
    """
    opening = _OPENING.match(text, start)
    if not opening or opening.end() <= unclosed.get(opening[1], 0):
        return None
    found = (_ESCAPED if opening[1][0] == "\\" else _QUOTED).match(text, start)
    field = _NEXT_FIELD.search(text, start, found.end())
    if found["end"] and not field:
        return found
    unclosed[opening[1]] = field.start() + 1 if field else found.end()
    return None


def _values(text, key, unclosed):
    """Start and end of each value that belongs to one credential name."""
    start = key.end()
    if "%" in key.group():
        found = _ENCODED.match(text, start)
        return [found.span()] if found else []
    quoted = _quoted(text, start, unclosed)
    if not quoted:
        if key["header"]:
            return [(start, _header_end(text, start, key["header"].lower() == "cookie"))]
        return [(start, _plain_end(text, start))]
    spans = [quoted.span("value")]
    # Header collections keep several values: "Set-Cookie": ["a=1", "b=2"]
    while text[start : start + 1] in {"[", "("}:
        following = _NEXT_ITEM.match(text, quoted.end())
        if not following:
            break
        quoted = _quoted(text, following.end(), unclosed)
        if not quoted:
            return [*spans, (following.end(), _plain_end(text, following.end()))]
        spans.append(quoted.span("value"))
    return spans


def redact(value):
    text = _URL_AUTH.sub(rf"\1{HIDDEN}@", str(value))
    parts, done, position, unclosed = [], 0, 0, {}
    while key := _KEY.search(text, position):
        position = key.end()
        for start, end in _values(text, key, unclosed):
            if end > start:
                parts += text[done:start], HIDDEN
                done = position = end
    return "".join([*parts, text[done:]])
