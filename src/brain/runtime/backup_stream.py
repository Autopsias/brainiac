"""Chunked AES-256-GCM for backup archives, so neither backup nor restore holds
the whole vault in memory (CARE-09: a 1 GB vault peaked at 2.3-2.65 GiB RSS
with the one-shot ``encrypt_bytes`` token).

Format: ``STREAM_MAGIC || prefix(7) || frame*``. Each frame is up to ``CHUNK``
plaintext bytes sealed with nonce ``prefix || counter(4, big-endian) || last(1)``
and AAD ``STREAM_MAGIC`` (the STREAM construction): a reordered, dropped or
truncated frame fails authentication. Same key as ``encryption.encrypt_bytes``;
old one-shot ``BRAINENCv1`` archives still restore (read in memory).
"""
from __future__ import annotations

import hashlib
import io
import os
from typing import IO, Optional

from .._support import keystore
from ..security import encryption as enc

STREAM_MAGIC = b"BRAINENCs1"
PREFIX_LEN = 7
CHUNK = 1 << 20
TAG = 16


def _nonce(prefix: bytes, counter: int, last: bool) -> bytes:
    return prefix + counter.to_bytes(4, "big") + (b"\x01" if last else b"\x00")


class EncryptingWriter(io.RawIOBase):
    """File-like sink: buffers plaintext, writes sealed frames to ``out``.

    ``sha256``/``plain_bytes`` cover the plaintext; ``finish()`` seals the last frame."""

    def __init__(self, out: IO[bytes], key: Optional[bytes] = None) -> None:
        enc._require_crypto()
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        source = None
        if key is None:
            key, source = enc.resolve_encryption_key()
        self._aead, self._out = AESGCM(key), out
        self._prefix = os.urandom(PREFIX_LEN)
        self._buf, self._counter = bytearray(), 0
        self.sha256, self.plain_bytes, self.written = hashlib.sha256(), 0, 0
        self._emit(STREAM_MAGIC + self._prefix)
        if source:
            keystore.record_key_use("encryption", source)

    def writable(self) -> bool:
        return True

    def _emit(self, data: bytes) -> None:
        self._out.write(data)
        self.written += len(data)

    def _seal(self, chunk: bytes, last: bool) -> None:
        self._emit(self._aead.encrypt(_nonce(self._prefix, self._counter, last), chunk, STREAM_MAGIC))
        self._counter += 1

    def write(self, data) -> int:  # type: ignore[override]
        data = bytes(data)
        self.sha256.update(data)
        self.plain_bytes += len(data)
        self._buf += data
        while len(self._buf) > CHUNK:  # keep >=1 byte back: the last frame carries the flag
            self._seal(bytes(self._buf[:CHUNK]), False)
            del self._buf[:CHUNK]
        return len(data)

    def finish(self) -> None:
        """Seal the last frame. Explicit, never on close: a failed write must
        not look complete."""
        self._seal(bytes(self._buf), True)
        self._buf.clear()


class DecryptingReader(io.RawIOBase):
    """File-like source over a stream archive; authenticates frame by frame."""

    def __init__(self, src: IO[bytes], key: Optional[bytes] = None) -> None:
        enc._require_crypto()
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        if src.read(len(STREAM_MAGIC)) != STREAM_MAGIC:
            raise enc.EncryptionError("not a brain stream archive (bad magic header)")
        self._prefix = src.read(PREFIX_LEN)
        if len(self._prefix) != PREFIX_LEN:
            raise enc.EncryptionError("stream archive truncated in its header")
        source = None
        if key is None:
            key, source = enc.resolve_encryption_key()
        self._aead, self._src = AESGCM(key), src
        self._pending = src.read(CHUNK + TAG)
        self._out, self._counter, self._done = bytearray(), 0, False
        self.sha256 = hashlib.sha256()
        self._source = source

    def readable(self) -> bool:
        return True

    def _next_frame(self) -> None:
        from cryptography.exceptions import InvalidTag

        frame, nxt = self._pending, self._src.read(CHUNK + TAG)
        last = not nxt
        try:
            plain = self._aead.decrypt(_nonce(self._prefix, self._counter, last), frame,
                                       STREAM_MAGIC)
        except InvalidTag as exc:
            raise enc.EncryptionError("decryption failed: authentication tag mismatch "
                                      "(wrong key, damaged or truncated archive)") from exc
        if self._counter == 0 and self._source:
            keystore.record_key_use("encryption", self._source)
        self._counter += 1
        self._pending, self._done = nxt, last
        self.sha256.update(plain)
        self._out += plain

    def read(self, n: int = -1) -> bytes:  # type: ignore[override]
        while not self._done and (n < 0 or len(self._out) < n):
            self._next_frame()
        n = len(self._out) if n < 0 else min(n, len(self._out))
        data = bytes(self._out[:n])
        del self._out[:n]
        return data

    def drain(self) -> str:
        """Read (and authenticate) to the end; return the plaintext sha256."""
        while self.read(CHUNK):
            pass
        return self.sha256.hexdigest()


class HashingReader(io.RawIOBase):
    """Plaintext (or in-memory v1) source with the same ``drain`` contract."""

    def __init__(self, src: IO[bytes]) -> None:
        self._src, self.sha256 = src, hashlib.sha256()

    def readable(self) -> bool:
        return True

    def read(self, n: int = -1) -> bytes:  # type: ignore[override]
        data = self._src.read(n)
        self.sha256.update(data)
        return data

    def drain(self) -> str:
        while self.read(CHUNK):
            pass
        return self.sha256.hexdigest()


def open_plaintext(fh: IO[bytes], *, key: Optional[bytes] = None,
                   require_encrypted: bool = False):
    """A reader of the archive's plaintext tar.gz, whatever its format; ``encrypted`` flag."""
    head = fh.read(len(STREAM_MAGIC))
    fh.seek(0)
    if head == STREAM_MAGIC:
        return DecryptingReader(fh, key), True
    if head == enc.MAGIC:  # pre-stream one-shot token: small archives only, read whole
        return HashingReader(io.BytesIO(enc.decrypt_bytes(fh.read(), key=key))), True
    if require_encrypted:
        raise enc.EncryptionError("archive is not encrypted (bad magic header)")
    return HashingReader(fh), False


class HashingWriter(io.RawIOBase):
    """Plaintext sink with the ``EncryptingWriter`` counters (``encrypt=False``)."""

    def __init__(self, out: IO[bytes]) -> None:
        self._out, self.sha256, self.plain_bytes, self.written = out, hashlib.sha256(), 0, 0

    def writable(self) -> bool:
        return True

    def write(self, data) -> int:  # type: ignore[override]
        data = bytes(data)
        self._out.write(data)
        self.sha256.update(data)
        self.plain_bytes += len(data)
        self.written += len(data)
        return len(data)

    def finish(self) -> None:
        """Nothing to seal in plaintext."""
