"""Locate destinations without reserializing the surrounding Markdown."""

import re
from collections.abc import Iterator

# Consume syntax in source order. A fence owns everything through its closer,
# including comment markers and backticks. A comment likewise owns its contents.
TOKEN = re.compile(
    r"(?P<fence>^ {0,3}(?:\x60{3,}(?!\x60)[^\x60\r\n]*|~{3,}[^\r\n]*))"
    r"|(?P<comment><!--)|(?P<ticks>\x60+)"
    r"|(?P<html><img(?=[\s/>])(?:[^>\"']|\"[^\"]*\"|'[^']*')*>)"
    r"|(?P<definition>^ {0,3}\[(?:\\.|[^\]\\\r\n])+\]:[ \t]*(?:\r?\n[ \t]*)?)"
    r"|(?P<wiki>!?\[\[(?P<wiki_path>[^\]\r\n|#]+)[^\]\r\n]*\]\])"
    r"|(?P<inline>!?\[)",
    re.MULTILINE | re.IGNORECASE,
)
ATTRIBUTE = re.compile(
    r"""([^\s=/>]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))"""
)
TITLE = re.compile(r"""[ \t\r\n]+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\([^()\r\n]*\))\s*\)""")
CLOSE_PAREN = re.compile(r"\s*\)")
ESCAPABLE = r"""()[]<>\"' """


def closing_bracket(text: str, start: int) -> int | None:
    depth = 1
    i = start
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == "[":
            depth += 1
        elif text[i] == "]":
            depth -= 1
            if not depth:
                return i
        elif text.startswith(("\n\n", "\r\n\r\n"), i):
            break
        i += 1
    return None


def destination(text: str, start: int, definition: bool):
    """Return (path start, path end, token end), leaving title and <> intact."""
    i = start
    while i < len(text) and text[i].isspace():
        i += 1
    if i >= len(text):
        return None
    if text[i] == "<":
        end = text.find(">", i + 1)
        if end < 0 or "\n" in text[i:end]:
            return None
        if definition:
            return i + 1, end, end + 1
        tail = TITLE.match(text, end + 1) or CLOSE_PAREN.match(text, end + 1)
        return (i + 1, end, tail.end()) if tail else None

    begin = i
    depth = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text) and text[i + 1] in ESCAPABLE:
            i += 2
            continue
        if definition and ch.isspace():
            break
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                if definition:
                    break
                return begin, begin + len(text[begin:i].rstrip()), i + 1
            depth -= 1
        elif ch.isspace() and not depth:
            title = TITLE.match(text, i)
            if title:
                return begin, i, title.end()
            if ch in "\r\n":
                tail = CLOSE_PAREN.match(text, i)
                return (begin, i, tail.end()) if tail else None
        i += 1
    return (begin, i, i) if definition else None


def tokens(text: str, *, nested=False) -> Iterator[tuple[str, int, int]]:
    pos = 0
    while match := TOKEN.search(text, pos):
        pos = match.end()
        kind = match.lastgroup
        before = match.start()
        while before and text[before - 1] == "\\":
            before -= 1
        if (match.start() - before) % 2:
            continue
        if kind == "fence":
            run = re.match(r"(\x60+|~+)", match.group().lstrip()).group()
            closer = re.compile(r"^ {0,3}" + run[0] + "{%d,}" % len(run) + r"[ \t]*\r?$", re.M)
            end = closer.search(text, pos)
            pos = end.end() if end else len(text)
        elif kind == "comment":
            end = text.find("-->", pos)
            pos = end + 3 if end >= 0 else len(text)
        elif kind == "ticks":
            closer = re.compile(r"(?<!\x60)" + match.group() + r"(?!\x60)")
            end = closer.search(text, pos)
            if end:
                pos = end.end()
        elif kind == "html":
            for attr in ATTRIBUTE.finditer(text, match.start(), pos):
                if attr[1].lower() == "src":
                    yield "html", *attr.span(attr.lastindex)
                    break
        elif kind == "wiki":
            yield ("wiki" if match.group().startswith("!") else "wiki-link"), *match.span("wiki_path")
        else:
            if kind == "inline":
                end = closing_bracket(text, pos)
                if end is None or not text.startswith("(", end + 1):
                    continue
                # In [![thumbnail](small.png)](large.jpg), protect both files.
                if match.group() == "[" and not nested and ("![" in text[pos:end] or "<" in text[pos:end]):
                    for inner, a, b in tokens(text[pos:end], nested=True):
                        yield inner, pos + a, pos + b
                pos = end + 2
                kind = "markdown" if match.group() == "![" else "link"
            result = destination(text, pos, kind == "definition")
            if result:
                start, stop, pos = result
                yield kind, start, stop
