"""File names and note ids that fit the limits of a file system."""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

_SLUG_SANITIZE = re.compile(r"[^A-Za-z0-9]+")

#: ``notes.MAX_SLUG_BYTES`` (180) less the date in front and a suffix such as ``-pdf``.
MAX_STEM = 160
#: A file name holds 255 bytes; ``.duplicate-of.txt`` and ``.1`` must still fit.
MAX_NAME = 230


def slugify_stem(stem: str) -> str:
    cleaned = _SLUG_SANITIZE.sub("-", stem).strip("-").lower()
    if 0 < len(cleaned) <= MAX_STEM:
        return cleaned
    # LOW-02: a stem with no A-Za-z0-9 at all (a Portuguese/Japanese/etc.
    # filename) collapsed to the same bare "file" for every such drop, so
    # two of them on one day collided on one id (`<date>-file`). An 8-char
    # sha256 prefix of the ORIGINAL stem keeps different non-Latin
    # filenames apart while staying short and filesystem-safe. A stem that
    # is cut needs the same: two long names can differ only at the end.
    digest = hashlib.sha256(stem.encode("utf-8", "surrogateescape")).hexdigest()[:8]
    return f"{cleaned[:MAX_STEM - 9].rstrip('-') or 'file'}-{digest}"


def fit_name(name: str) -> str:
    """Return ``name``, cut when a side file such as ``<name>.reason.txt`` would not fit."""
    raw = os.fsencode(name)
    if len(raw) <= MAX_NAME:
        return name
    suffix = Path(name).suffix
    if len(os.fsencode(suffix)) > 16:
        suffix = ""
    digest = hashlib.sha256(raw).hexdigest()[:8]
    return f"{raw[:MAX_NAME - 25].decode('utf-8', 'ignore')}-{digest}{suffix}"
