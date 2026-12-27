"""Which notes a text names, for the label of an owner-interview record (SEC-04)."""
from __future__ import annotations

import re
import unicodedata
from pathlib import PurePath
from typing import Any
from urllib.parse import unquote

from .interview_detect import _index_conn, rel_path

_LINK_MARK_RE = re.compile(r"\[\[|\]\]|[\r\n]")
_ARTICLES = frozenset("a an the o os as um uma".split())


def normalize_wikilink_id(raw: str) -> str:
    target = raw.split("|", 1)[0].strip()
    if target.startswith("raw/"):
        target = target[4:]
    return target


def _link_note_id(link: str) -> str:
    """The note one link's inner text names, or "" when that is not clear."""
    named, bar, alias = link.partition("|")
    target, hash_, heading = named.partition("#")
    if "[" in named or "]" in named or (hash_ and not heading.strip()) or (bar and not alias.strip()):
        return ""
    return normalize_wikilink_id(target)


def named_note_ids(text: str) -> set[str]:
    """The one reading of links that decides a label (SEC-04). Every ``[[`` needs its
    own ``]]`` on the same line, also inside another link's alias; one that is not
    closed or not clear gives "", which ``interview_apply._note_tier`` rates MNPI.
    Never repairs text."""
    ids: set[str] = set()
    opened: list[int] = []
    for mark in _LINK_MARK_RE.finditer(f"{text}\n"):
        if mark.group() == "[[":
            opened.append(mark.end())
        elif mark.group() != "]]":
            ids.update("" for _ in opened)
            opened.clear()
        elif opened:
            ids.add(_link_note_id(text[opened.pop():mark.start()]))
    return ids


def _words(text: str) -> str:
    """``text`` as lower-case words with one space around each, so that ``in`` finds
    whole words only, whatever punctuation or Markdown stands between them."""
    folded = unicodedata.normalize("NFKC", text).casefold()
    return " " + re.sub(r"[\W_]+", " ", folded).strip() + " "


def _plain_names(note_id: str, title: str, rel: str) -> set[str]:
    """What names this note without ``[[ ]]``: its id, its file, its title.

    An id is an exact name, so one word is enough. A title needs two words that are not
    articles: "Budget" or "The plan" is what an owner writes about any subject.
    """
    path = PurePath(rel)
    names = {_words(note_id), _words(path.name), _words(str(path.with_suffix("")))}
    words = _words(title)
    if len([w for w in words.split() if w not in _ARTICLES]) > 1:
        names.add(words)
    return {n for n in names if n.strip()}


def plainly_named_ids(core: Any, text: str) -> set[str]:
    """The indexed notes that ``text``, the owner's own words, names by plain id, file
    path, Markdown link or title. With words to judge and no index that can be read it
    gives "", which has the strictest label."""
    if not text.strip():
        return set()
    conn = _index_conn(core)
    if conn is None:
        return {""}
    said = _words(f"{text}\n{unquote(text)}")
    try:
        rows = conn.execute("SELECT id, title, path FROM notes").fetchall()
    except Exception:  # noqa: BLE001 — an index that cannot be read rules no note out
        return {""}
    vault = getattr(core, "vault", None)
    return {str(nid) for nid, title, path in rows
            if any(name in said for name in _plain_names(
                str(nid or ""), str(title or ""), rel_path(vault, str(path or ""))))}
