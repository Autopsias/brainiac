"""Handler contract (ING-01/ING-02, ADR-0003 Ruling 1).

Every format handler implements one function contract: given a Path, return an
``ExtractResult``. Handlers never touch the vault, the index, or the audit
chain — that is the orchestrator's job (``brain.ingest.run_ingest``). This
keeps a handler pure and trivially testable: bytes in, Markdown (or a
quarantine reason) out.
"""
from __future__ import annotations

import importlib
import os
import re
import struct
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

# Below this many non-whitespace characters, a "successfully extracted"
# document is treated as empty/near-empty content — the OHRBench finding that
# upstream extraction failure (not the write path) is the dominant corpus-
# corruption vector. Quarantine, never sign a near-empty source.
MIN_CONTENT_CHARS = 40


@dataclass
class ExtractResult:
    """Outcome of one handler's extraction attempt.

    ``quarantine_reason`` is ``None`` on success. ``markdown``/``warnings``/
    ``metadata`` are always populated (possibly empty) so callers never branch
    on attribute presence.
    """

    markdown: str = ""
    warnings: list[str] = field(default_factory=list)
    quarantine_reason: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.quarantine_reason is None

    @staticmethod
    def quarantine(reason: str, *, warnings: list[str] | None = None) -> "ExtractResult":
        return ExtractResult(quarantine_reason=reason, warnings=list(warnings or []))


#: Uncompressed ceiling for an OOXML container (.docx / .pptx). A Word or
#: PowerPoint file is a zip, and its compressed size says nothing about what
#: extraction has to hold in memory: measured 2026-09-02 on this checkout, a
#: 110 KB .docx expanded to 30.5 MB (278:1) and the handler produced 29.7 MB of
#: Markdown at a 68 MB RSS delta — the existing on-disk caps (100 MB docx /
#: 150 MB pptx) never saw it.
#:
#: 256 MB is STATED, not derived. There is no "largest legitimate deck" to
#: multiply here: `vault/raw/originals` does not exist in this checkout and
#: `vault/raw` holds zero .docx/.pptx files (measured 2026-09-01). It is a
#: ceiling well clear of any real document and well under what an extraction
#: bomb needs to hurt. If a genuine deck is ever refused by it, RAISE it
#: deliberately — never widen it to make one file pass.
MAX_OOXML_UNCOMPRESSED_BYTES = 256 * 1024 * 1024

#: The quarantine reason ``ooxml_expansion_gate`` raises. Distinct from the
#: plain-zip handler's ``zip_bomb_suspected`` on purpose: that one is backed
#: by a streamed real-byte count as well as a declared one, this is a
#: declared-size ceiling. Same family of threat, different strength of
#: evidence, so it says so rather than borrowing the stronger word. Like
#: ``zip_bomb_suspected`` it carries NO entry in
#: ``maintenance_retention._QUARANTINE_REMEDY``: a security refusal is an
#: owner judgement, never a mechanical auto-retry.
OOXML_EXPANSION_REASON = "ooxml_expansion_suspected"

#: Member-COUNT ceiling (LOW-02). Reuses ``zip.py``'s ``MAX_MEMBERS`` shape —
#: refuse before the caller's own reader (``docx.Document()`` /
#: ``Presentation()``) walks the parts — but scoped higher: a real .docx/.pptx
#: legitimately declares one part per embedded object — an image, a
#: diagram, a font — which a plain zip upload never does.
#: Measured 2026-09-02
#: (`_evidence/security-followup/s04-office-expansion.txt`, orchestrator-
#: reproduced): 100,000 ZERO-BYTE members in a 10,577,878-byte archive cost
#: 51.5 MB retained / 59.2 MB peak — the SAME peak the pre-s04
#: ``docx.Document()`` path already paid for that member count, so this is not
#: a new cost, only a bound on how large that count is allowed to grow.
MAX_OOXML_MEMBERS = 5_000

#: Its own reason word, same convention as ``OOXML_EXPANSION_REASON`` above —
#: never ``zip_too_many_members``, so a quarantine report never asserts the
#: plain-zip handler's streamed check ran here.
OOXML_TOO_MANY_MEMBERS_REASON = "ooxml_too_many_members"


def _declared_member_count(path, limit: int | None = None) -> int | None:
    """Entry count of a zip, read BEFORE ``zipfile.ZipFile`` builds anything.

    WHY THIS EXISTS AT ALL, measured 2026-09-04: the member cap used to be
    checked AFTER ``zipfile.ZipFile(path)``, and that is too late. ZipFile
    reads the whole central directory in its constructor, so 100,001 zero-byte
    members cost their full 59.2 MB peak BEFORE ``len(infolist())`` could be
    asked — identical to the unbounded case. The cap bounded the downstream
    reader and nothing else.

    Returns the LARGER of the end record's entry count and the number of
    central-directory headers actually present. The count field alone is not
    enough (s12 review, 2026-11-02): it is attacker-written, and ZipFile never
    reads it — it builds one ZipInfo per header in the directory's BYTE RANGE.
    So the end record is located with zipfile's own ``_EndRecData`` (the same
    zip64-locator handling) and the headers are walked from the ONE start the
    running ZipFile uses — 46 bytes each, no objects built — stopping once
    ``limit`` is passed. A forged count of 1 over 100,000 headers reads as
    > ``limit`` on 3.10-3.14; a valid archive reads exactly what ZipFile
    builds (s12 rework 4: a guessed second start over-counted a valid zip
    whose payload and comments held header-shaped bytes).

    Returns ``None`` when the count cannot be determined (no end record, a
    short file, an OS error). The caller then falls back to the
    post-construction check, which is still correct — just not cheap. Never
    raises.
    """
    import zipfile

    try:
        with open(path, "rb") as fh:
            endrec = cast(Any, zipfile)._EndRecData(fh)  # private stdlib reader, no stub
            if not endrec:
                return None
            declared, size_cd, location = endrec[4], endrec[5], endrec[9]
            fh.seek(location)
            at = fh.read(4)
            # Mirror ZipFile._RealGetContents. For ZIP64, 3.10-3.13.9 leave
            # `location` on the plain end record and subtract the zip64 record
            # + locator (56 + 20); 3.13.12+/3.14 move it to where the zip64
            # record was found (earlier still if it carries extensible data).
            if at == b"PK\x06\x06":
                start = location - size_cd
            elif at == b"PK\x05\x06":
                start = location - size_cd - (76 if endrec[0] == b"PK\x06\x06" else 0)
            else:
                return None
            if start < 0:
                return None  # ZipFile raises "Bad offset"; let it say so
            fh.seek(start)
            count = seen = 0
            while seen < size_cd and (limit is None or count <= limit):
                head = fh.read(46)
                if len(head) != 46 or head[:4] != b"PK\x01\x02":
                    break  # ZipFile raises here, having built `count` entries
                skip = sum(struct.unpack_from("<3H", head, 28))
                fh.seek(skip, 1)
                seen += 46 + skip
                count += 1
        return max(declared, count)
    except (OSError, struct.error, zipfile.BadZipFile, AttributeError):
        # AttributeError: a future Python without `_EndRecData` degrades to
        # the post-construction cap; the peak tests then fail loudly.
        return None


def ooxml_expansion_gate(
    path: Path, *, cap: int | None = None, member_cap: int | None = None,
) -> "ExtractResult | None":
    """Refuse an OOXML file whose members DECLARE more than ``cap`` bytes, or
    whose member COUNT exceeds ``member_cap``.

    Reads the central directory only — ``ZipInfo.file_size`` — and stops at the
    FIRST member that carries the running sum past the cap, so a bomb is
    refused without decompressing any of it. Returns ``None`` when the file is
    within bounds, or is not a readable zip at all: in that case the handler's
    own open path produces its own error, which is a better message than
    anything this gate could invent.

    **A DECLARED-SIZE CEILING, deliberately, and here is why it is a bound and
    not a hope.** A central directory is attacker-written metadata, so the
    obvious objection is a file whose ``file_size`` fields UNDERSTATE the
    payload. Measured on this checkout, CPython 3.13 (2026-09-02, recorded in
    `_evidence/security-followup/s04-office-expansion.txt`): ``ZipExtFile``
    carries ``_left = zinfo.file_size`` from the CENTRAL directory and stops
    decompressing there, so an understated member yields at most its declared
    byte count and then raises ``BadZipFile: Bad CRC-32``. Both readers behind
    this gate go through ``zipfile`` (``docx.opc.phys_pkg.ZipFileSystem``,
    ``pptx.opc.serialized.ZipPkgReader``), so declared size bounds real output
    for them. ZIP64 does not open a hole either — ``file_size`` is already the
    64-bit value once ``infolist()`` has parsed the extra field.
    ``tests/test_ingest_bounds_and_empty_chain.py`` pins that behaviour with a
    hand-patched mismatched ``file_size``; if a future Python or a reader that
    bypasses ``zipfile`` breaks it, that test fails and this ceiling has to be
    re-derived as a streamed one.

    **Its own reason word, NOT the plain-zip handler's.** ``zip.py`` refuses on
    declared size AND counts real output bytes as they arrive
    (``_read_member_bounded``); this gate does the first only. The outcomes
    happen to coincide today for the reason above, but the two are not the same
    check, and sharing ``zip_bomb_suspected`` would have the quarantine report
    assert a streamed defence this path does not perform.

    **Member COUNT is now bounded too (LOW-02), and the total-bytes ceiling
    above does NOT already cover it — corrected 2026-09-04, the prior wording
    here claimed it did.** A member that declares ``file_size == 0`` adds
    nothing to the running total regardless of how many of them a file
    carries, so 100,000 zero-byte members sail past ``cap`` at a running total
    of 0 while still costing real memory to enumerate (measured
    2026-09-02, `_evidence/security-followup/s04-office-expansion.txt`:
    51.5 MB retained / 59.2 MB peak on CPython 3.13.12 for a 10,577,878-byte
    archive — not a regression, since the pre-s04 ``docx.Document()`` path
    already paid the identical peak for that member count). ``member_cap``
    (default :data:`MAX_OOXML_MEMBERS`) refuses such a file — and refuses it
    from the archive's own end-of-central-directory count, BEFORE
    ``zipfile.ZipFile`` builds one object per member. That ordering IS the
    fix: checked after construction the cap still refused, but the peak stayed
    at the same 59.2 MB, because the constructor had already paid it (measured
    2026-09-04). Read first, the same file peaks under 1 MB. Per-member size stays unbounded here on purpose —
    the total above already caps what THAT would buy, since every member's
    ``file_size`` feeds the same running sum.
    """
    import zipfile

    # Resolved at CALL time, not bound as a default: a default argument would
    # freeze the module constant at import and leave the handler wiring
    # untestable without writing a 256 MB fixture.
    if cap is None:
        cap = MAX_OOXML_UNCOMPRESSED_BYTES
    if member_cap is None:
        member_cap = MAX_OOXML_MEMBERS
    # CHEAP FIRST, and it has to be first: see `_declared_member_count`. The
    # post-construction check below stays as the backstop for an archive whose
    # EOCD cannot be read.
    declared = _declared_member_count(path, limit=member_cap)
    if declared is not None and declared > member_cap:
        return ExtractResult.quarantine(
            OOXML_TOO_MANY_MEMBERS_REASON,
            warnings=[f"{declared} members exceeds cap {member_cap}"],
        )
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > member_cap:
                return ExtractResult.quarantine(
                    OOXML_TOO_MANY_MEMBERS_REASON,
                    warnings=[
                        f"{len(infos)} members exceeds cap {member_cap}"
                    ],
                )
            total = 0
            for info in infos:
                total += info.file_size
                if total > cap:
                    return ExtractResult.quarantine(
                        OOXML_EXPANSION_REASON,
                        warnings=[
                            f"declared uncompressed total exceeds {cap} bytes at "
                            f"member {info.filename!r} (running total {total}; "
                            f"file is {path.stat().st_size} bytes on disk)"
                        ],
                    )
    except (zipfile.BadZipFile, OSError):
        return None
    return None


#: The quarantine reason for an ENCRYPTED Office file (2026-09-27). Same
#: vocabulary as ``pdf.py``'s ``pdf_encrypted``, one word for the three OOXML
#: handlers. Like ``zip_bomb_suspected`` it carries NO entry in
#: ``maintenance_retention._QUARANTINE_REMEDY``: a test pins that table's keys
#: EQUAL to ``remediation.ALLOWED_MECHANICAL_QUARANTINE_REASONS``, the
#: extract_retry allow-list, and retrying an encrypted file never converges.
OFFICE_ENCRYPTED_REASON = "office_encrypted"

from .ole import OOXML_SUFFIXES, is_encrypted_office  # noqa: E402,F401  (re-exported)


def encrypted_office_gate(path: Path) -> "ExtractResult | None":
    """Quarantine an encrypted Office file under its own reason, or ``None``.

    Words are SOURCE-NEUTRAL: a hand-dropped file came from no mailbox."""
    if not is_encrypted_office(path):
        return None
    return ExtractResult.quarantine(OFFICE_ENCRYPTED_REASON, warnings=[
        "this Office file is ENCRYPTED (password- or rights-protected): an "
        "OLE container holding an EncryptedPackage stream, so the vault "
        "cannot read it",
        "nothing to retry: keep the original where it came from, and save an "
        "unlocked copy into inbox/ only if its text should be in the vault"])


def density_gate(markdown: str, *, min_chars: int = MIN_CONTENT_CHARS) -> str | None:
    """Generic extraction-quality gate (HARDENED:grill): empty-text / low text
    density detector shared by every handler. Strips table-unparsed fences and
    page markers before counting so a document that is ENTIRELY scanned pages
    or an unparsed table dump does not slip past on marker text alone.
    Returns a quarantine reason, or ``None`` if the content passes."""
    import re

    stripped = re.sub(r"^#{1,3}\s.*$", "", markdown, flags=re.MULTILINE)
    stripped = stripped.replace("```", "")
    content_chars = len(stripped.strip())
    if content_chars < min_chars:
        return "empty_or_low_text_density"
    return None


pytesseract: Any
try:  # LOCAL-only OCR binding. ADR-0003 Ruling 1(g): never a pip dependency,
    pytesseract = importlib.import_module("pytesseract")  # never a cloud fallback — absent it, OCR simply degrades.
    _HAS_PYTESSERACT = True
except ImportError:  # pragma: no cover - exercised via degraded-deps test
    pytesseract = None
    _HAS_PYTESSERACT = False

_OCR_LANG: str | None = None
_OCR_LANG_PROBED = False

#: Where a package manager puts the binary when the process PATH cannot reach it.
_TESSERACT_FALLBACKS = ("/opt/homebrew/bin/tesseract", "/usr/local/bin/tesseract")


def _point_at_tesseract() -> None:
    """Give pytesseract an absolute binary when PATH cannot find one.

    launchd runs the hourly job with ``PATH=/usr/bin:/bin:/usr/sbin:/sbin``, so a
    Homebrew tesseract was invisible to it and every scanned PDF quarantined as
    "no local OCR engine is installed" while the binary sat in
    ``/opt/homebrew/bin`` (measured 2026-09-15: 5 files, all scans). An explicit
    ``tesseract_cmd`` that already resolves is left alone."""
    import os
    import shutil

    if shutil.which(str(pytesseract.pytesseract.tesseract_cmd)):
        return
    for candidate in _TESSERACT_FALLBACKS:
        if os.access(candidate, os.X_OK):
            pytesseract.pytesseract.tesseract_cmd = candidate
            return


#: Python 3.10 can only have Pillow 12, whose known faults (A-16) a crafted
#: picture can reach. Pillow 13 has the fixes and needs Python 3.11.
PYTHON_TOO_OLD_FOR_IMAGES = sys.version_info < (3, 11)
PYTHON_TOO_OLD_REASON = "python_too_old_for_images"


def old_python_gate() -> "ExtractResult | None":
    """Refuse a file whose reader opens pictures with the old Pillow, or ``None``."""
    if not PYTHON_TOO_OLD_FOR_IMAGES:
        return None
    return ExtractResult.quarantine(PYTHON_TOO_OLD_REASON, warnings=[
        "on Python 3.10 the image library has known security faults, so Brainiac "
        "does not open pictures or PowerPoint files; reinstall Brainiac with "
        "Python 3.11 or later, then move the file back to inbox/"])


def ocr_available() -> bool:
    """True iff the local OCR engine (binding + tesseract binary) answers and
    pictures may be opened on this Python."""
    return not PYTHON_TOO_OLD_FOR_IMAGES and _HAS_PYTESSERACT and ocr_lang() is not None


def ocr_lang() -> str | None:
    """The traineddata languages to OCR with, or ``None`` when the local
    tesseract binary is absent/unusable. ``$BRAIN_OCR_LANG`` overrides; the
    default picks whichever of eng/por this host actually installed, so a
    Portuguese contract is not read through an English-only model. Probed
    once per process — the answer cannot change under a running drain."""
    global _OCR_LANG, _OCR_LANG_PROBED
    if _OCR_LANG_PROBED:
        return _OCR_LANG
    import os

    _OCR_LANG_PROBED = True
    env = os.environ.get("BRAIN_OCR_LANG")
    if env:
        _OCR_LANG = env
    elif not _HAS_PYTESSERACT:
        _OCR_LANG = None
    else:
        _point_at_tesseract()
        try:
            installed = set(pytesseract.get_languages(config=""))
        except Exception:  # no tesseract binary, or it refused to answer  # noqa: BLE001 — treats no OCR language as installed, so lang is None
            installed = set()
        _OCR_LANG = "+".join(lang for lang in ("eng", "por") if lang in installed) or None
    return _OCR_LANG


#: What an image handler writes when OCR returned nothing. An image with no
#: readable text is still INGESTED (its dimensions and format are a real
#: record, and quarantining a photo helps nobody) — but the resulting note is
#: a FAILED EXTRACTION, not a document, and the ingest pipeline reads this
#: marker to know that re-offering the same bytes is a RETRY rather than a
#: duplicate. Kept here, next to `ocr_image`, so the writer and the reader can
#: never drift apart.
NO_TEXT_MARKER = "[no text detected]"


#: Seconds one OCR call may run before tesseract is killed. Untrusted bytes
#: reach this: a page-sized scan is seconds, but an attacker-shaped or simply
#: pathological image can hold the process for as long as it likes, and this
#: runs inside the hourly `brain-nightly` under the single-writer lock — so a
#: hang here is not one slow file, it is every vault on the host waiting.
#: `pytesseract` kills the child and raises on expiry, which the handler below
#: already degrades to a warning. Raise it with `$BRAIN_OCR_TIMEOUT_SECONDS`
#: for a genuinely huge scan; 0 restores the old unbounded behaviour.
OCR_TIMEOUT_SECONDS = 120


def ocr_timeout() -> int:
    raw = os.environ.get("BRAIN_OCR_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return OCR_TIMEOUT_SECONDS
    try:
        return max(0, int(raw))
    except ValueError:
        return OCR_TIMEOUT_SECONDS


# Pillow's own DecompressionBombWarning threshold. Pillow only RAISES at twice
# this, so a small hostile PNG between the two decodes to ~700 MB of pixels.
MAX_IMAGE_PIXELS = 89_478_485

# The only decoders Pillow may run on a hostile file. Pillow picks the decoder
# from the BYTES, not the extension, so without this a ".png" could reach any
# of its ~40 decoders (PSD, FLI, PCX, ...). Pass as `Image.open(..., formats=)`.
IMAGE_FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF")


def too_many_pixels(img: Any) -> bool:
    """True when the header declares more pixels than we decode.

    Reads `img.size` only, which Image.open takes from the header without
    decoding — so call it BEFORE `load()` or OCR."""
    width, height = img.size
    return width * height > MAX_IMAGE_PIXELS


def ocr_image(img: Any, retry_blank: bool = False) -> tuple[str, list[str]]:
    """LOCAL-only OCR of one PIL image. Never raises: a missing binding, a
    missing tesseract binary, a timeout, or any engine failure all degrade to
    empty text plus a warning — there is no cloud fallback to reach for, so a
    failure here is reported, never fatal to the ingest.

    ``retry_blank`` (stand-alone images only): a blank result gets one
    low-contrast retry whose text is flagged. PDF/PPTX callers drop warnings
    and OCR every embedded picture, so they keep the single pass."""
    if PYTHON_TOO_OLD_FOR_IMAGES:
        return "", ["ocr_unavailable: needs Python 3.11 or later"]
    if not _HAS_PYTESSERACT:
        return "", ["ocr_unavailable: pytesseract not installed"]
    lang = ocr_lang()
    if lang is None:
        return "", ["ocr_unavailable: no local tesseract binary / traineddata"]
    try:
        if retry_blank:
            from .ocr_retry import read_image
            return read_image(pytesseract, img, lang, ocr_timeout())
        text = pytesseract.image_to_string(img, lang=lang, timeout=ocr_timeout())
        return text.strip(), []
    except Exception as exc:  # noqa: BLE001 — returns empty text with an ocr_unavailable warning
        return "", [f"ocr_unavailable: {type(exc).__name__}: {exc}"]


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def strip_control_chars(name: str) -> str:
    """Strip control chars (incl. embedded newlines) from an untrusted name
    (zip member, email attachment/header, HTML title, ...) before it flows
    into generated Markdown body text or a report entry (S06 HARDENED — the
    S05 lesson was frontmatter; a control char in body text can still forge a
    fake heading/table row in the rendered note or a report line)."""
    if not name:
        return name
    return _CONTROL_CHARS.sub("", name)


class Handler(ABC):
    """One handler per file extension family."""

    #: lower-cased extensions this handler claims, e.g. (".pdf",)
    extensions: tuple[str, ...] = ()
    #: human label for capability-probe reporting, e.g. "pypdf"
    dependency_name: str = ""

    @classmethod
    @abstractmethod
    def available(cls) -> bool:
        """True iff this handler's extraction dependency import-succeeds."""

    @classmethod
    @abstractmethod
    def extract(cls, path: Path) -> ExtractResult:
        """Extract ``path`` to Markdown. MUST NOT raise on malformed input —
        catch and return a quarantine ``ExtractResult`` instead (a crash here
        would abort the whole drain, not just this one file)."""
