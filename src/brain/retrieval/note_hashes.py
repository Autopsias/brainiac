"""Note content hashes kept between commands, keyed on the file stamp.

The file lives in the host index folder. Only the host reads or writes it: the VM
role never reaches this module. A missing, damaged or unwritable file only costs
a full read of the notes; the read decides.
"""
from __future__ import annotations

import json
from pathlib import Path

from .. import config
from .._support.regular_file import read_regular_text
from ..atomic_temp import write_bytes_durable
from ..notes import sha256_text
from . import rerank as rerank_mod

CACHE_NAME = "note-hashes.json"
_Entry = tuple[tuple[int, ...], str]
# path -> (file stamp, content hash), for a long-lived process
_NOTE_HASHES: dict[str, _Entry] = {}


def _load(cache: Path) -> dict[str, _Entry]:
    """The stored entries, or nothing when the file fails its own checksum."""
    try:
        digest, body = read_regular_text(cache).split("\n", 1)
        if digest != sha256_text(body):
            return {}
        return {k: (tuple(stamp), str(h)) for k, (stamp, h) in json.loads(body).items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


class NoteHashes:
    """The hashes for one comparison: load once, ``hash`` each note, ``save``."""

    def __init__(self, vault: Path, digest_of=sha256_text) -> None:
        self._cache = config.index_dir(vault) / CACHE_NAME
        self._digest_of = digest_of
        self._stored = _load(self._cache)
        self._seen: dict[str, _Entry] = {}

    def hash(self, path: Path) -> str:
        key = str(path)
        stamp = rerank_mod._stat_stamp(key)
        for cached in (_NOTE_HASHES.get(key), self._stored.get(key)):
            if cached is not None and cached[0] == stamp:
                self._seen[key] = _NOTE_HASHES[key] = cached
                return cached[1]
        digest = self._digest_of(read_regular_text(path))
        if (
            stamp is not None
            and rerank_mod._is_settled(stamp)
            and rerank_mod._stat_stamp(key) == stamp
        ):
            self._seen[key] = _NOTE_HASHES[key] = (stamp, digest)
        return digest

    def save(self, notes: set[str]) -> None:
        """Store the entries of ``notes``, also those a stopped comparison did not reach."""
        entries = {k: v for k, v in {**self._stored, **self._seen}.items() if k in notes}
        if entries == self._stored:
            return
        body = json.dumps(entries)
        try:
            write_bytes_durable(self._cache, (sha256_text(body) + "\n" + body).encode("utf-8"))  # 0600
        except OSError:
            pass  # the next command reads the notes again
