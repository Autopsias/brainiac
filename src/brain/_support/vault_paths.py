"""Base vault-path policy: roles, app-data/index location, vault root.

The bottom of the ``brain.config`` layering (leaf: stdlib only). Import these
through ``brain.config``, which re-exports every name; a test that patches a
lookup made HERE (``_app_data_base``) must patch this module.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import re
import stat
import sys
import unicodedata
from collections.abc import Generator
from pathlib import Path
from typing import Any

from .key_support import KeystoreError, recorded_key_folders


class HostPathUnsafe(RuntimeError):
    """A path that must be host-private resolves somewhere a Cowork VM can see.

    Fail closed rather than use it — the same posture ``querylog`` takes when
    ``$BRAIN_INDEX_DIR`` is pointed into the vault. ``cos.ApprovedQueueUnsafe``
    subclasses this so the one rule has one exception type."""


APP_NAME = "profile-a-brain"

INDEX_FILENAME = "index.sqlite"

# Host/VM trust split (S06). The HOST broker is the sole writer (signs the audit
# chain, mutates the index, publishes snapshots). The Cowork Linux VM is a
# READ + DRAFT surface only — it may never write notes, open the index in
# WAL/write mode, or resolve a signing key. Role is resolved from $BRAIN_ROLE,
# default "host". See AGENTS.md §6 + docs/cowork-windows-install.md.
ROLE_HOST = "host"

ROLE_VM = "vm"


def role(explicit: str | None = None) -> str:
    """Resolve the trust role: explicit arg > ``$BRAIN_ROLE`` > ``host``."""
    val = (explicit or os.environ.get("BRAIN_ROLE") or ROLE_HOST).strip().lower()
    return ROLE_VM if val == ROLE_VM else ROLE_HOST


def _app_data_base() -> Path:
    """Per-user app-data base dir (no vault scoping).

    Never returns a Controlled-Folder-Access path (Documents/Desktop/Pictures).

    ``$BRAIN_APP_DATA_DIR`` relocates the whole base. Unlike
    ``$BRAIN_INDEX_DIR`` it keeps every per-vault path BELOW it intact --
    ``vaults/<vault-id>/``, ``locks/``, ``cos-runs/``, ``query-capture-status/``
    all still nest exactly as in production, only the parent moves. That is
    what makes it safe for the test suite, which needs isolation WITHOUT the
    shared-index blast radius of ``$BRAIN_INDEX_DIR`` (see
    ``tests/conftest.py::_no_live_cwd_vault_session``), and it crosses a
    process boundary where a monkeypatch cannot.
    """
    override = os.environ.get("BRAIN_APP_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    # Linux / BSD / Cowork VM
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / APP_NAME


def app_data_base() -> Path:
    """Public per-user app-data base directory (ADR-0015 §1.3).

    Delegates to :func:`_app_data_base`, so a monkeypatch of
    ``brain._support.vault_paths._app_data_base`` applies here too.
    """
    return _app_data_base()


def nfc(value: Any) -> str:
    """NFC text — the one Unicode spelling this codebase compares."""
    return unicodedata.normalize("NFC", str(value))


def real_key(path: Any) -> str:
    """The canonical comparison/storage form of a path: ``~`` expanded,
    symlinks resolved, NFC-normalised. THE key — ``setup.workspaces._key``,
    ``provision._registered`` and the wire lookups all use this one, so a row
    written by any lane is found by every other.

    KNOWN LIMIT, accepted (2026-08-30 review): the NFC step is unconditional,
    so on a filesystem that does NOT fold normalisation (ext4, NTFS) two
    genuinely distinct paths differing only in Unicode normalisation would key
    the same. Reaching it takes both spellings existing as separate directories
    on one machine; making it platform-conditional would reopen the NFD/NFC
    miss this exists to close, on the platform that actually has it.
    """
    return nfc(os.path.realpath(os.path.expanduser(str(path))))


def key_folder() -> Path:
    """``<app-data base>/keys`` (ADR-0017 §4.3); managed mode uses the same rule."""
    return _app_data_base() / "keys"


def paths_overlap(a: str | os.PathLike[str], b: str | os.PathLike[str]) -> bool:
    """True when one path equals, contains or sits inside the other."""
    x, y = (Path(unicodedata.normalize("NFC", os.path.realpath(os.path.expanduser(p))))
            for p in (a, b))
    return x == y or x in y.parents or y in x.parents


def refuse_key_folder_overlap(path: str | os.PathLike[str]) -> None:
    """Refuse a vault, deliverables, projection, snapshot or Cowork root that
    overlaps the current key folder or any folder a key-use record names
    (ADR-0017 §4.11, §4.12)."""
    for keys in (key_folder(), *recorded_key_folders()):
        if paths_overlap(path, keys):
            raise KeystoreError(
                f"{path} equals, contains or sits inside the key folder {keys}. "
                "Move that root, or point $BRAIN_APP_DATA_DIR somewhere else.")


_VAULT_ID_RE = re.compile(r"[0-9a-f]{16}")  # what ``secrets.token_hex(8)`` mints
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_HAS_DIR_FD = os.open in os.supports_dir_fd


def _vault_id_path(vault: str | os.PathLike[str] | None = None) -> Path:
    return vault_root(vault) / ".brain" / "vault-id"


@contextlib.contextmanager
def _vault_id_dir(p: Path, create: bool) -> Generator[tuple[Path, int | None]]:
    """Yield ``(name, dir_fd)`` for ``p``: the vault folder and ``.brain`` are each
    opened ``O_NOFOLLOW`` below the one above (a link there raises ``OSError``)
    and made as real directories when ``create``. A stdlib copy of
    ``ingest.pipeline_files.pinned_parent(p, 2)``: this module is a leaf. Where
    ``dir_fd`` is unsupported (Windows) it is the same check-then-use."""
    if not _HAS_DIR_FD:
        if p.parent.is_symlink() or p.parent.parent.is_symlink():
            raise OSError(errno.ELOOP, "symlinked vault folder refused", str(p.parent))
        if create:
            p.parent.mkdir(parents=True, exist_ok=True)
        yield p, None
        return
    if create:
        p.parent.parent.parent.mkdir(parents=True, exist_ok=True)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(p.parent.parent.parent, dir_flags)
    try:
        for name in (p.parent.parent.name, p.parent.name):
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, dir_fd=fd)
            child = os.open(name, dir_flags | _NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield Path(p.name), fd
    finally:
        os.close(fd)


def _read_vault_id(name: Path, dir_fd: int | None) -> str:
    """The id in a regular file of at most 64 bytes, never through a link; else ``""``."""
    if dir_fd is None and name.is_symlink():
        return ""
    # O_NONBLOCK: a planted FIFO must not block the open before S_ISREG refuses it.
    fd = os.open(name, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=dir_fd)
    try:
        data = os.read(fd, 65) if stat.S_ISREG(os.fstat(fd).st_mode) else b""
    finally:
        os.close(fd)
    vid = data.decode("utf-8", "replace").strip() if len(data) <= 64 else ""
    return vid if _VAULT_ID_RE.fullmatch(vid) else ""


def vault_id(vault: str | os.PathLike[str] | None = None, *, create: bool = False) -> str | None:
    """A stable per-vault identity persisted at ``<vault>/.brain/vault-id``.

    The app-data index+audit dir is keyed on this instead of the vault's
    ABSOLUTE PATH (field bug 3): the path changes when the vault folder moves,
    this id does not — so the index and the hash-chained audit log survive a
    move (no full re-embed, no silent audit-chain fork). ``.brain/`` travels
    WITH the vault folder, so the id persists across a move. Returns ``None``
    if absent and ``create`` is False; best-effort on a read-only vault.

    The file sits on the mount a Cowork VM can write, and the id is published
    back onto it (``pinned-verify.json``, ``exceptions.json``). So it is read
    and replaced without following a link, through the vault and ``.brain``
    folders pinned ``O_NOFOLLOW``, and only the 16-hex form minted below is
    trusted: a link, a non-regular file or any other content counts as absent."""
    p = _vault_id_path(vault)
    try:
        with _vault_id_dir(p, create=False) as (name, dir_fd):
            vid = _read_vault_id(name, dir_fd)
        if vid:
            return vid
    except OSError:
        pass
    if not create:
        return None
    import secrets
    vid = secrets.token_hex(8)
    try:
        with _vault_id_dir(p, create=True) as (name, dir_fd):
            # A new name created O_EXCL|O_NOFOLLOW, then renamed over the entry:
            # a planted link is replaced, never written through.
            tmp = name.with_name(f".{name.name}.{secrets.token_hex(8)}.tmp")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW
            fd = os.open(tmp, flags, 0o644, dir_fd=dir_fd)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(vid + "\n")
                os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp, dir_fd=dir_fd)
                raise
    except OSError:
        return None  # read-only vault — caller falls back to the legacy slug
    return vid


def _legacy_index_slug(v: Path) -> str:
    return f"{v.name}-{hashlib.sha256(str(v).encode()).hexdigest()[:8]}"


def index_dir(vault: str | os.PathLike[str] | None = None) -> Path:
    """Per-vault app-data directory holding this vault's index + audit chain.

    ``$BRAIN_INDEX_DIR`` overrides completely (returned as-is, no per-vault
    nesting — tests and constrained deployments rely on that). Otherwise the
    dir is keyed on the persistent ``vault-id`` (move-stable, field bug 3) when
    one exists, else on the legacy absolute-path hash — so an existing install
    keeps pointing at its current dir until ``migrate_index_location`` mints an
    id and renames it. Any number of vaults coexist without sharing state.

    NOT ENTIRELY DISPOSABLE (INT-01, INT-04, CAP-02). The index and audit chain
    here are a derived cache, but this dir ALSO holds THREE things that are not:

    * ``cos-approved/`` — owner-accepted COS content waiting for its signature,
      which between the accept and the next drain is the ONLY copy;
    * ``cos-attachment-anchors/`` — the host-signed acceptance anchors for
      attachments already released into ``vault/inbox/``. The payload survives
      losing one, but the anchor is what keeps it at its email-derived MNPI
      floor and what proves the bytes are the accepted ones. Lose it and the
      file is REFUSED at the next drain (it fails closed, never downgrading to
      an unlabelled ``Internal`` drop) and has to be re-accepted.
    * ``cos-corpus/`` — the capture corpus (CAP-02): the actual mail text each
      run read, classified MNPI. Unlike the two above it is EVIDENCE rather
      than pending work, so it is not a drain-first item — but it cannot be
      rebuilt from anything. The nightly ages it out at
      ``$BRAIN_COS_CORPUS_DAYS`` (default 30); deleting this dir or repointing
      ``$BRAIN_INDEX_DIR`` destroys it early, and leaving it behind on an
      uninstall leaves unfiltered mail bodies on disk with nothing left running
      to age them out. Either way it is a
      decision, not a side effect. ``brain status`` reports
      ``cos.capture_corpus``.

    All three are here precisely because the Cowork VM cannot reach here.
    Drain first
    (``brain sync``) before deleting this dir, repointing ``$BRAIN_INDEX_DIR``,
    or uninstalling; ``brain status`` reports
    ``cos.approved_awaiting_signature`` + ``cos.attachment_anchors_awaiting_drain``
    and ``brain rebuild`` returns a ``warning`` in its result while either is
    non-zero.
    """
    override = os.environ.get("BRAIN_INDEX_DIR")
    if override:
        d = Path(override).expanduser()
        # ONE value can never be right: the app-data base itself. That pin
        # shadows every vault's `vaults/<slug>/index.sqlite` with a single
        # shared index at the base, while every unpinned context keeps
        # maintaining the per-vault one — two indexes for one vault, and only
        # the unpinned one stays fresh. On 2026-08-31 exactly this pin (in
        # the COS nightly's launchd job) served a stale July index to three
        # runs; their broker drains died on the schema drift and the nights
        # lost their remaining batches. Refuse it loudly here, where the
        # wrong index would otherwise be resolved.
        try:
            is_base = d.resolve() == _app_data_base().resolve()
        except OSError:
            is_base = False
        if is_base:
            raise HostPathUnsafe(
                f"BRAIN_INDEX_DIR ({d}) is the per-user app-data base; that "
                "shadows every per-vault index under vaults/ with one shared "
                "index.sqlite. Unset BRAIN_INDEX_DIR (the engine resolves "
                "the per-vault dir itself) or point it at a dedicated "
                "directory.")
        return d
    return default_index_dir(vault_root(vault))


def default_index_dir(v: Path) -> Path:
    """The per-vault dir when ``$BRAIN_INDEX_DIR`` does not override it."""
    vid = vault_id(v)
    slug = f"{v.name}-{vid[:8]}" if vid else _legacy_index_slug(v)
    return _app_data_base() / "vaults" / slug


def migrate_index_location(vault: str | os.PathLike[str] | None = None) -> Path | None:
    """Mint the persistent ``vault-id`` and, if this vault's index/audit dir is
    still at the legacy absolute-path-hash location, RENAME it to the id-based
    location — so index + audit chain survive a vault move without a rebuild or
    an audit-chain fork (field bug 3). Host-only; best-effort (a failure just
    leaves the legacy layout in place). No-op when ``$BRAIN_INDEX_DIR`` pins the
    dir. Returns the new dir if a rename happened, else ``None``."""
    if os.environ.get("BRAIN_INDEX_DIR"):
        return None
    v = vault_root(vault)
    legacy = _app_data_base() / "vaults" / _legacy_index_slug(v)
    vid = vault_id(v, create=True)
    if not vid:
        return None
    new = _app_data_base() / "vaults" / f"{v.name}-{vid[:8]}"
    if legacy != new and legacy.exists() and not new.exists():
        try:
            new.parent.mkdir(parents=True, exist_ok=True)
            legacy.rename(new)
            return new
        except OSError:
            return None
    return None


def index_path(vault: str | os.PathLike[str] | None = None) -> Path:
    """Absolute path to this vault's SQLite index file."""
    return index_dir(vault) / INDEX_FILENAME


def ensure_index_dir(vault: str | os.PathLike[str] | None = None) -> Path:
    d = index_dir(vault)
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_audit_log(vault: str | os.PathLike[str] | None = None) -> Path:
    """Default per-vault audit-chain path, with a one-time legacy notice.

    Pre-0.3.0 installs kept ONE global index + audit chain directly under the
    app-data base. The index is a disposable cache (just rebuild), but the old
    audit chain must not silently disappear: it stays frozen at the legacy
    path — verifiable there forever — and new writes start a fresh per-vault
    chain (same model as a key rotation, see SECURITY.md).
    """
    log = index_dir(vault) / "audit_chain.jsonl"
    legacy = _app_data_base() / "audit_chain.jsonl"
    if not os.environ.get("BRAIN_INDEX_DIR") and legacy.exists() and not log.exists():
        print(
            f"brain: NOTE — a pre-0.3.0 global audit chain exists at {legacy}. "
            f"It stays there, frozen and verifiable; new writes chain at {log}.",
            file=sys.stderr,
        )
    return log

# --------------------------------------------------------------------------
# file permission policy (hardening pass)
# --------------------------------------------------------------------------
# The derived SQLite index and the published read-only snapshot can carry note
# bodies up to and including MNPI-tier content (the classification gate is an
# egress *decision*, not containment -- see docs/operations/egress-provider-
# posture.md §2). Neither must ever be left world-readable. The snapshot was
# previously chmod'd 0o444 (read-only, but readable by every local account on a
# shared/multi-user machine); the index inherited whatever the process umask
# happened to be (often 0o644 on a typical single-user default). Both are now
# tightened to owner-only immediately after creation, regardless of umask.
SECURE_FILE_MODE = 0o600  # owner rw only; use 0o640 if a deployment intentionally
                           # shares index/snapshot files with a trusted local group


def secure_file_permissions(path: "os.PathLike[str] | str", mode: int = SECURE_FILE_MODE) -> None:
    """Best-effort tighten ``path`` to ``mode`` (default owner-only 0600).

    Never raises: a chmod call that fails (unsupported filesystem, Windows ACL
    semantics where POSIX mode bits are only partially honored, a race where the
    file vanished) must not break index/snapshot creation -- it degrades to
    "as restrictive as the platform default allowed", not a crash.
    """
    try:
        os.chmod(path, mode)
    except OSError:
        pass


class VaultNotFoundError(RuntimeError):
    """The CWD/vault fallback resolved to a path that is not a vault."""


def vault_root(
    explicit: str | os.PathLike[str] | None = None,
    *,
    allow_missing: bool = False,
) -> Path:
    """Resolve the vault root: explicit arg > ``$BRAIN_VAULT`` > CWD/vault.

    The CWD/vault fallback FAILS CLOSED when ``./vault`` is not yet a Brainiac
    vault (no ``./vault/.brain``): brain must never write to a phantom
    ``./vault/.brain/`` in whatever directory it happened to run from. This was
    a stderr WARNING and that was not enough — a warning is invisible to any
    caller that reads the success JSON, so ``cos-propose`` with $BRAIN_VAULT
    unset silently materialised a phantom vault and reported success (and the
    same footgun once scattered 231 drafts into a stray ``migration/vault/``).

    Creation flows (``brain init``, the installer's sample-vault build) pass
    ``allow_missing=True`` — they are the only callers entitled to bring a vault
    into existence. An explicit ``--vault``/``$BRAIN_VAULT`` is a deliberate act
    and is still trusted as given.
    """
    chosen = explicit or os.environ.get("BRAIN_VAULT")
    if chosen:
        root = Path(chosen).expanduser().resolve()
        refuse_key_folder_overlap(root)
        return root
    cwd_vault = (Path.cwd() / "vault").resolve()
    refuse_key_folder_overlap(cwd_vault)
    if not allow_missing and not (cwd_vault / ".brain").is_dir():
        raise VaultNotFoundError(
            f"no --vault/$BRAIN_VAULT given and the CWD/vault fallback "
            f"({cwd_vault}) is not a vault (no {cwd_vault / '.brain'}). Refusing "
            f"to create one implicitly. Pin the vault you meant: "
            f"export BRAIN_VAULT=/path/to/vault (or pass --vault), or run "
            f"`brain init` to create a new vault here."
        )
    return cwd_vault


def vault_slug8(vault: str | os.PathLike[str] | None = None) -> str:
    """The 8-hex per-vault id — the SAME hash the per-vault app-data dir uses
    (see ``index_dir``). One vault => one stable id, distinct vaults => distinct
    ids, so per-vault artifacts (index, audit chain, nightly task) never collide."""
    return hashlib.sha256(str(vault_root(vault)).encode()).hexdigest()[:8]

# --------------------------------------------------------------------------
# workspace runtime locations (S06 — Cowork-Windows workspace-install path)
# --------------------------------------------------------------------------
# The Cowork Linux VM mounts ONLY the workspace and sees ``vault/.brain/``. The
# runtime dir holds the per-arch ``brain`` binary, the bundled ``model.onnx``,
# the read-only published ``snapshot/`` the VM reads, and the writable
# ``capture-inbox/`` the VM drops drafts into. All four resolve from env first so
# a workspace install can point them at a workspace-root ``.brain/`` if desired;
# the default keeps everything under the gitignored ``vault/.brain/`` (spec §2),
# which ``notes.scan_vault`` already excludes from indexing.
def brain_runtime_dir(vault: str | os.PathLike[str] | None = None) -> Path:
    override = os.environ.get("BRAIN_RUNTIME_DIR")
    if override:
        return Path(override).expanduser()
    return vault_root(vault) / ".brain"
