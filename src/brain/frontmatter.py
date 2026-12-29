"""YAML frontmatter parse/serialise — stdlib-first, PyYAML if available.

Mirrors the conventions validator (tools/validate.py) so the engine and the
validator never disagree on note shape. Runs on a bare system python3.
"""
from __future__ import annotations

import datetime
import functools

import re
import unicodedata
from typing import Any


# Identity comparison is deliberately narrower than general search
# normalization: it keeps punctuation and accents, normalizes Unicode to NFC,
# casefolds, and collapses whitespace. Title-phrase eligibility uses a
# separate tokenization so it never changes the identity contract.
_PHRASE_TOKEN = re.compile(r"[\w]+(?:[-/][\w]+)*", re.UNICODE)


def normalize_identity(value: object) -> str:
    """Return the ADR-0008 normalized identity form for a string.

    Non-string inputs deliberately normalize to ``\"\"``. Frontmatter
    validation rejects those inputs before indexing; this defensive behavior
    keeps malformed foreign Markdown from manufacturing an identity lookup.
    """
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFC", value).casefold()
    return " ".join(text.split())


def phrase_tokens(value: object) -> list[str]:
    """Tokenize normalized text only for title-phrase eligibility."""
    return _PHRASE_TOKEN.findall(normalize_identity(value))


def identifier_shaped(token: str) -> bool:
    """Whether a one-token literal query is specific enough for evidence."""
    alnum = "".join(ch for ch in token if ch.isalnum())
    return (len(alnum) >= 8 or any(ch.isdigit() for ch in token)
            or any(ch in token for ch in "-_/"))


#: The frontmatter terminator is a LINE that is exactly ``---`` — never a
#: ``---`` that happens to sit inside one. Deliberately ``\r?$`` and not
#: ``\s*$``: in Python ``\s`` matches ``\n``, so ``\s*$`` can swallow blank
#: lines past the delimiter and shift the frontmatter/body boundary. The
#: line-end test is a LOOKAHEAD so the match consumes only the three dashes:
#: a CRLF note's body must keep its own ``\r``, byte for byte, or a content
#: digest taken after a round-trip stops matching the one taken before it.
_FENCE = re.compile(r"^---(?=\r?$)", re.MULTILINE)


def split(text: str) -> tuple[str, str] | None:
    """Return (frontmatter_block, body) or None if no leading frontmatter.

    LINE-ANCHORED (2026-09-02, M-8). The old form was ``text.split("---", 2)``,
    which cut at the first ``---`` ANYWHERE after the opening fence — so a note
    titled ``A --- B`` ended its frontmatter inside its own title line, and
    everything after it (``provenance.trust``, the signed keys, the rest of the
    block) silently became body. A body ``---`` rule was already safe under the
    old form (the split stopped at the closing fence first); the hole was an
    inline ``---`` INSIDE the frontmatter.

    The returned pair is byte-identical to the old one for a well-formed note:
    the block keeps the newline that follows the opening fence, and the body
    keeps the newline that follows the closing one.
    """
    if not text.startswith("---"):
        return None
    # Search from 3, past the opening fence, so ``^`` can never re-match it.
    match = _FENCE.search(text, 3)
    if match is None:
        return None
    return text[3:match.start()], text[match.end():]


def _unquote(value: str) -> str:
    value = _strip_inline_comment(value).strip()
    if len(value) >= 2 and value[:1] in "'\"" and value[-1:] == value[:1]:
        return value[1:-1]
    return value.strip("'\"")


def _inline_list(inner: str) -> list[str]:
    """Parse the small YAML inline-list subset accepted by the fallback.

    The fallback intentionally remains a tiny parser, but aliases are allowed
    to contain commas inside quoted display names, so splitting blindly on
    every comma would make valid inline YAML silently disappear.
    """
    items: list[str] = []
    current: list[str] = []
    quote = ""
    escaped = False
    for char in inner:
        if quote:
            current.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in "'\"":
            quote = char
            current.append(char)
        elif char == ",":
            item = "".join(current).strip()
            if item:
                items.append(_unquote(item))
            current = []
        else:
            current.append(char)
    item = "".join(current).strip()
    if item:
        items.append(_unquote(item))
    return items


#: Frontmatter blocks longer than this skip PyYAML (F9): the flat fallback
#: parser below reads them line by line and cannot expand anything.
MAX_BLOCK_CHARS = 65536


@functools.lru_cache(maxsize=1)
def _loader() -> Any:
    """A SafeLoader that rejects YAML anchors and aliases (F9, alias bomb).

    No note or template uses them; a refusal raises, and ``parse`` then falls
    back to the flat line parser, which never expands a reference."""
    import yaml

    class _NoAliasLoader(yaml.SafeLoader):
        def compose_node(self, parent: Any, index: Any) -> Any:
            event = self.peek_event()
            if isinstance(event, yaml.events.AliasEvent) or getattr(event, "anchor", None):
                raise yaml.YAMLError("YAML anchors and aliases are not allowed")
            return super().compose_node(parent, index)

    return _NoAliasLoader


def uses_alias(block: str) -> bool:
    """True when the block spells a YAML anchor or alias (or is over the cap).

    Untrusted-path callers refuse such a block outright: the flat fallback in
    :func:`parse` does not expand it, but a refusal is the safe answer."""
    import yaml

    if len(block) > MAX_BLOCK_CHARS:
        return True
    try:
        yaml.load(block, Loader=_loader())  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as exc:
        return "anchors and aliases" in str(exc)
    return False


#: The line ends YAML itself honours.
_YAML_BREAK = re.compile("\r\n|[\r\n\x85\u2028\u2029]")


def parse(block: str) -> dict[str, Any]:
    """Parse a frontmatter block. PyYAML if importable, else a flat mini-parser.

    In addition to scalar fields and inline lists, the fallback intentionally
    supports the standard block-list form for ``aliases``.  This keeps a
    no-PyYAML install aligned with the validator and the ADR-0008 schema.
    """
    try:
        import yaml

        if len(block) > MAX_BLOCK_CHARS:
            raise ValueError("frontmatter block too long for the YAML parser")
        data = yaml.load(block, Loader=_loader())  # noqa: S506 - SafeLoader subclass
        return data if isinstance(data, dict) else {}
    except Exception:  # fail-open: falls through to the built-in parser below  # noqa: BLE001 — falls back to the built-in parser below
        pass
    data: dict[str, Any] = {}
    block_aliases = False
    for line in _YAML_BREAK.split(block):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        stripped = line.strip()
        if block_aliases and line[0] in " \t" and stripped.startswith("-"):
            data.setdefault("aliases", []).append(_unquote(stripped[1:].strip()))
            continue
        if ":" not in line or line[0] in " \t-":
            continue
        key, _, val = line.partition(":")
        key, val = key.strip(), val.strip()
        block_aliases = False
        if val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            data[key] = _inline_list(inner)
        elif key == "aliases" and not val:
            data[key] = []
            block_aliases = True
        else:
            data[key] = _unquote(val)
    return data


def _strip_inline_comment(val: str) -> str:
    """Strip a trailing unquoted ``  # comment`` from a scalar value.

    A quoted value keeps a literal ``#`` (``'#internal'`` is a value, not a
    comment); YAML requires the ``#`` be preceded by whitespace to start a
    comment, so ``val#x`` (no space) is left alone too."""
    val = val.strip()
    if val[:1] in "'\"":
        return val
    idx = val.find(" #")
    if idx == -1:
        return val
    return val[:idx].rstrip()


def parse_text(text: str) -> tuple[dict[str, Any], str]:
    """Convenience: full note text -> (meta, body). Empty meta if none."""
    fm = split(text)
    if fm is None:
        return {}, text
    return parse(fm[0]), fm[1]


#: Every character ``str.splitlines()`` (and YAML 1.1) treats as a line end.
_LINE_BREAKS = {ord(c): " " for c in "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"}


def _scalar(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    # A line end in a value would start a new frontmatter line, i.e. forge a key
    # (F107); flatten it to a space so a write is never refused.
    return str(v).translate(_LINE_BREAKS)


#: Words PyYAML resolves to a BOOLEAN under YAML 1.1, so a STRING that spells
#: one has to be quoted or it comes back as ``True``/``False``. Measured
#: 2026-09-02: ``injection_assessment.concealment_scan: off`` — the kill-switch
#: state — read back as ``False``, so every note the switch protected was
#: indistinguishable from one whose state was unrecognised.
_YAML11_BOOLS = frozenset({"y", "n", "yes", "no", "true", "false", "on", "off"})


#: A plain word that starts alphanumeric and that YAML reads as null, a number or a
#: date (booleans are above; a time has ``:``; a sign or ``.`` is quoted anyway).
_YAML11_TYPED = re.compile(
    r"null|Null|NULL|0b[01_]+|0x[0-9a-fA-F_]+|0[0-7_]+|0|[1-9][0-9_]*"
    r"|[0-9][0-9_]*\.[0-9_]*(?:[eE][-+][0-9]+)?|[0-9]{4}-[0-9]{2}-[0-9]{2}")


def yaml_date(value: Any) -> str:
    """:func:`yaml_scalar` for a date key: an ISO date stays plain, so it stays a date."""
    text = str(value)
    try:
        if datetime.date.fromisoformat(text).isoformat() == text:
            return text
    except ValueError:
        pass
    return yaml_scalar(value)


def yaml_scalar(value: Any) -> str:
    """Serialise ``value`` as a SAFE one-line YAML scalar.

    Quotes when the value carries YAML-special characters and — the part a
    bare ``f'"{v}"'`` gets wrong — escapes an embedded backslash/quote and
    strips raw control characters, so free text (an email subject, a sender
    display name) can never inject a second frontmatter line into a signed
    note. Mirrors ingest/pipeline._build_frontmatter's own escaping.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    text = "".join(" " if ch < " " or ch == "\x7f" else ch for ch in text)
    if (any(c in text for c in (":", "#", "[", "]", "{", "}", ",", '"', "\\", "'"))
            or text != text.strip() or not text or not text[:1].isalnum()
            or text.lower() in _YAML11_BOOLS
            or (isinstance(value, str) and _YAML11_TYPED.fullmatch(text))):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return text


def _block_lines(block: str) -> list[str]:
    """The frontmatter block's own lines.

    :func:`split` returns everything between the two ``---`` markers, which
    always begins with the newline that ended the opening marker — so
    splitting leads with an empty element that is punctuation, not
    content. Dropping it here (rather than filtering every blank line, as
    ``set_keys``/``drop_keys`` used to) is what lets a REAL blank line inside
    the block survive a rewrite, which "every other line is preserved
    byte-for-byte" already claimed.

    Only the breaks YAML itself honours end a line. A "\\n"-only split would let
    a key hidden behind "\\r" or U+2028 survive a rewrite and win in the reader."""
    lines = _YAML_BREAK.split(block)
    if lines[-1] == "":
        lines.pop()
    return lines[1:] if lines and lines[0] == "" else lines


def _top_level_key(line: str) -> str | None:
    """The TOP-LEVEL key ``line`` defines, or ``None`` when it defines none.

    Indentation is read off the ORIGINAL line. The old predicate tested
    ``line.strip()[0] not in " \\t-#"`` — but after ``strip()`` the first
    character can never BE a space or a tab, so the "top-level only" half of
    that guard was dead code. A nested ``previous_version:`` under a mapping,
    and a ``superseded_by:`` line indented inside a literal block scalar, both
    matched it and were deleted by ``drop_keys`` (reproduced, adversarial
    review round 3, 2026-08-10): ``unsupersede`` could silently corrupt
    unrelated metadata or prose and then SIGN the result.

    One predicate, shared by both writers — the pair must agree on what a
    top-level key is, or ``drop_keys`` stops being the inverse of
    ``set_keys``."""
    if not line or line[0] in " \t":
        return None                       # nested value / block-scalar content
    stripped = line.strip()
    if not stripped or stripped[0] in "-#" or ":" not in stripped:
        return None
    return stripped.split(":", 1)[0].strip()


def set_keys(text: str, updates: dict[str, Any]) -> str:
    """Return ``text`` with each ``updates`` key set in the frontmatter block —
    replacing an existing ``key: ...`` line in place, appending new keys at the
    end of the block otherwise. Body and every other line are untouched.

    Line-based (mirrors the flat mini-parser above), not a full YAML re-dump —
    the values this is used for (``brain supersede``'s bitemporal keys) are all
    bare scalars, so preserving the rest of the block byte-for-byte matters more
    than a general YAML writer would buy us.
    """
    fm = split(text)
    if fm is None:
        raise ValueError("set_keys: text has no frontmatter block")
    block, body = fm
    remaining = dict(updates)
    seen: set[str] = set()
    out_lines: list[str] = []
    for line in _block_lines(block):
        key = _top_level_key(line)
        if key is not None and key in remaining:
            # EVERY occurrence is rewritten: YAML keeps the LAST duplicate,
            # so rewriting only the first left a forged value in force (F8).
            out_lines.append(f"{key}: {_scalar(remaining[key])}")
            seen.add(key)
            continue
        out_lines.append(line)
    for key, val in remaining.items():
        if key not in seen:
            out_lines.append(f"{key}: {_scalar(val)}")
    new_block = "\n".join(out_lines) + "\n"
    return f"---\n{new_block}---{body}"


def drop_keys(text: str, keys: Any) -> str:
    """Return ``text`` with each named top-level frontmatter key REMOVED.

    The exact inverse of :func:`set_keys`, and line-based for the same reason:
    ``core.unsupersede`` undoes a wrong auto-link by deleting the four
    supersession keys, and every other line of the block must survive
    byte-for-byte. A key that is not present is a silent no-op.

    TOP-LEVEL means top-level: an indented line is content belonging to some
    other key (a nested mapping value, a block scalar's text) and is never
    matched, however it is spelled. See :func:`_top_level_key`.
    """
    fm = split(text)
    if fm is None:
        raise ValueError("drop_keys: text has no frontmatter block")
    block, body = fm
    drop = {str(k) for k in keys}
    out_lines = [line for line in _block_lines(block)
                 if _top_level_key(line) not in drop]
    new_block = "\n".join(out_lines) + "\n"
    return f"---\n{new_block}---{body}"
