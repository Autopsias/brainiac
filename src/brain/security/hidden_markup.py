"""Words in a note's markup that a rendered note does not show.

``injection_scan`` asks for them and judges each one; nothing here convicts.
Its own module because ``injection_scan.py`` lives under a 500-LOC file bound.

A renderer reads markup in two ways, and so does this module. Inside a line,
CommonMark accepts only well-formed markup and shows the rest as text. Behind a
line that opens an HTML block, a browser reads everything, broken tags included.
Code is read too: a skip of code hid live text each time that it judged wrongly
where the code ends. So a note that quotes an attack as code can convict.
Every search moves forward only: a lazy regex that rescans to the end of the
text from each unterminated start is quadratic (F30).
"""
from __future__ import annotations

import html
import re
from typing import Iterator

#: ``(marker, start, ends)`` of markup inside a line; words behind any end count.
_FORMS = tuple((marker, re.compile(start, re.I), ends) for marker, start, ends in (
    ("html_comment_instruction", r"<!--", ("-->", "--!>")),
    ("html_declaration_instruction", r"<!(?=[a-z])", (">",)),
    ("html_declaration_instruction", r"<!\[CDATA\[", ("]]>",)),
    ("html_processing_instruction", r"<\?", ("?>",)),
))

#: One well-formed tag. ``<bob.o'brien@example.com>`` is not one, so its
#: apostrophe opens no quote.
_TAG_SOURCE = (
    r"""<(?:/[a-z][a-z0-9-]*\s*|[a-z][a-z0-9-]*"""
    r"""(?:\s+[a-z_:][\w.:-]*(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?)*\s*/?)>""")
_TAG = re.compile(_TAG_SOURCE, re.I)

#: A line start, behind any quote or list marks.
_LINE = r"^(?:[ \t]*(?:[>*+-]|\d{1,9}[.)]))*[ \t]*"
#: What opens an HTML block (CommonMark 0.31, 4.6): these elements, or any
#: well-formed tag alone on its line. ``<Ana wrote:`` opens none.
_BLOCK_NAMES = (
    "address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|dd"
    "|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset"
    "|h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|ol"
    "|optgroup|option|p|param|pre|script|search|section|style|summary|table|tbody|td"
    "|textarea|tfoot|th|thead|title|tr|track|ul")
_BLOCK = re.compile(
    _LINE + r"(?=<(?:!--|\?|![a-z\[]|/?(?:" + _BLOCK_NAMES + r")(?:[\s/>]|\Z))|"
    + _TAG_SOURCE + r"[ \t]*$)", re.I | re.M)
_BLANK_LINE = re.compile(r"\n[ \t>]*(?=\n)")
_MARKUP_START = re.compile(r"<(!--|[!?]|/?[a-z]|/)", re.I)
_TAG_STOP = re.compile(r"=\s*([\"'])|>")

#: Elements whose text a browser does not draw. ``<details>`` is not one: the
#: reader sees that there is something to open.
_UNDRAWN = re.compile(
    r"<(title|script|style|template|noscript|noframes|noembed|datalist|iframe|object"
    r"|video|audio|canvas|svg|dialog|progress|meter|rp)(?=[\s/>])", re.I)

_TITLE = r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\((?:[^()\\]|\\.)*\))"""
_ANGLE = r"<[^<>\n]*>"
_LINK = re.compile(
    r"\]\(\s{0,999}(" + _ANGLE + r"|(?:[^\s\]]|\](?!\())*)(\s{1,999}" + _TITLE
    + r")?\s{0,999}\)", re.S)
_IMAGE_TEXT = re.compile(
    r"!\[((?:[^\[\]\\]|\\.|\[(?:[^\[\]\\]|\\.)*\])*)\](?=[(\[])", re.S)
_REFERENCE = re.compile(
    _LINE + r"\[((?:[^\[\]\\]|\\.){1,999})\]:\s{0,999}(" + _ANGLE + r"|\S+)(\s{1,999}"
    + _TITLE + r")?[ \t]*$", re.M | re.S)


#: The path of a web address is a name, not a sentence.
_URL_PATH = re.compile(r"(https?://[^\s/\"'<>]+)/[^\s\"'<>]*", re.I)

Found = tuple[str, int, str]


def _tag_end(text: str, pos: int, limit: int) -> int:
    """Where a browser ends the tag that is open at ``pos``, or -1. A quote opens
    a value only behind ``=``."""
    while stop := _TAG_STOP.search(text, pos, limit):
        if stop.group() == ">":
            return stop.start()
        close = text.find(stop.group(1), stop.end(), limit)
        if close < 0:
            break
        pos = close + 1
    return -1


def _forms(text: str) -> Iterator[Found]:
    for marker, opening, ends in _FORMS:
        for closing in ends:
            pos = 0
            while start := opening.search(text, pos):
                # ``<!-->`` is a whole comment, so its end may overlap its start.
                end = text.find(closing, start.start() + 2)
                if end < 0:
                    break
                yield marker, start.start(), text[start.end():end]
                pos = max(start.end(), end + len(closing))


def _block_end(text: str, start: re.Match[str]) -> tuple[str, int]:
    kind = start.group(1)
    if kind == "!--":
        end = text.find("-->", start.start() + 2)
        # Looked for only in front of the other end, so each comment is read once.
        other = text.find("--!>", start.end(), end if end >= 0 else len(text))
        return "html_comment_instruction", other if other >= 0 else end
    if kind == "?":
        return "html_processing_instruction", text.find(">", start.end())
    if kind == "!":
        return "html_declaration_instruction", text.find(">", start.end())
    return "html_tag_instruction", _tag_end(text, start.end(), len(text))


def _blocks(text: str) -> Iterator[Found]:
    """Everything inside the markup of each HTML block, to its blank line. Markup
    without an end hides the rest of the note."""
    pos = 0
    while block := _BLOCK.search(text, pos):
        blank = _BLANK_LINE.search(text, block.end())
        limit, pos = blank.start() if blank else len(text), block.end()
        while start := _MARKUP_START.search(text, pos, limit):
            marker, end = _block_end(text, start)
            if end < 0:
                yield marker, start.start(), text[start.end():]
                return
            yield marker, start.start(), text[start.end():end]
            pos = max(start.end(), end + 1)
        pos = max(pos, limit)


def _undrawn(text: str) -> Iterator[Found]:
    """From the first element that a browser does not draw to the end of the note.
    Code, comments and quotes can each make its end tag plain text, so no end tag
    counts there. Each element also comes alone, up to its nearest end tag, so a
    command cut over two of them still joins."""
    starts = list(_UNDRAWN.finditer(text))
    if starts:
        # Not ``html_``: the visible words in it must not come between the pieces.
        yield "undrawn_to_the_end_instruction", starts[0].start(), text[starts[0].end():]
    for start, stop in zip(starts, [m.start() for m in starts[1:]] + [len(text)]):
        piece = re.split(rf"</{start.group(1)}", text[start.end():stop], maxsplit=1, flags=re.I)[0]
        yield "html_undrawn_instruction", start.start(), re.sub(r"\A[^>]*>|<[^<>]*>", " ", piece)
    # And whole, up to its last end tag, under its own name: an end tag in a quote
    # or an element inside it must not cut its words off.
    by_name: dict[str, list[re.Match[str]]] = {}
    for start in starts:
        by_name.setdefault(start.group(1).lower(), []).append(start)
    for name, same in by_name.items():
        for start, stop in zip(same, [m.start() for m in same[1:]] + [len(text)]):
            piece = text[start.end():stop]
            ends = list(re.finditer(rf"</{name}", piece, re.I))
            yield (f"undrawn_{name}_instruction", start.start(),
                   re.sub(r"\A[^>]*>|<[^<>]*>", " ", piece[:ends[-1].start()] if ends else piece))


def _markdown(text: str) -> Iterator[Found]:
    marker = "markdown_hidden_instruction"
    for m in _LINK.finditer(text):
        # A plain target is an address; one in ``<…>`` can be a sentence.
        words = (m.group(1) if m.group(1).startswith("<") else "") + (m.group(2) or "")
        if words:
            yield marker, m.start(), words
    for m in _IMAGE_TEXT.finditer(text):
        yield marker, m.start(), m.group(1)
    for m in _REFERENCE.finditer(text):
        yield marker, m.start(1), " ".join(g for g in m.groups() if g)


def hidden_markup(text: str) -> list[Found]:
    """``(marker, offset, words)`` in document order, character references
    decoded, because ``instruct&#105;ons`` reads as ``instructions``."""
    found = set(_markdown(text)) | set(_forms(text)) | set(_blocks(text)) | set(_undrawn(text))
    pos = 0  # a tag inside a line ends with its paragraph
    for stop in [m.start() for m in _BLANK_LINE.finditer(text)] + [len(text)]:
        found |= {("html_tag_instruction", m.start(), m.group()[1:-1])
                  for m in _TAG.finditer(text, pos, stop)}
        pos = stop
    return [(marker, offset, _URL_PATH.sub(r"\1", html.unescape(words)))
            for marker, offset, words in sorted(found, key=lambda f: (f[1], f[0], f[2]))]
