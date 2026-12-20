"""Verify vendor wheel records and drive host-authenticated transactional staging.

Pure stdlib (plus leaf ``vault_paths``) so ``vendor_semantic_deps``,
``update.channels``, ``update.model``, ``retrieval.embed_onnx``, and
``tools/cowork_workspace_install.sh`` share one atomic replacement and
restart-recovery contract without import cycles.

Security model for staging transactions:
- Host-private authority: every transaction record that authorizes recovery,
  cleanup, or commit lives under ``<app-data-base>/staging-tx/<hash>/``, outside
  the guest-writable workspace mount.
- Strict binding: every transaction has a fresh 24-hex ``tx_id``; backup dirs
  must equal ``.<target>-previous-<tx_id>`` and staged dirs must match
  ``.<target>[.-]stage[.-]<token>``. Unrecognized records or paths are rejected
  before any filesystem mutation.
- Read-only workspace hint: a matching ``.staging-tx*.json`` hint is mirrored in
  ``parent_dir`` solely so read-only guest processes (which cannot read host
  app-data) select the previous verified generation during ``swapping`` and
  ``verifying``. Host mutations never trust workspace hints.
"""
from __future__ import annotations

import base64
import csv
import errno
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .vault_paths import _app_data_base, paths_overlap, real_key

# The version pins live here (not in vendor_semantic_deps) so the two modules do
# not import each other.
PINNED_VERSIONS = {
    "tokenizers": "0.23.1",
    "sqlite-vec": "0.1.9",
    "onnxruntime": "1.23.2",
    "numpy": "2.2.6",
    "coloredlogs": "15.0.1",
    "flatbuffers": "25.12.19",
    "packaging": "26.2",
    "protobuf": "7.35.1",
    "sympy": "1.14.0",
    "humanfriendly": "10.0",
    "mpmath": "1.3.0",
}


def _dist_info_dir(distribution: str) -> str:
    return f"{distribution.replace('-', '_')}-{PINNED_VERSIONS[distribution]}.dist-info"


def _read_record(
    zf: zipfile.ZipFile, distribution: str, record_name: str
) -> tuple[list[str], dict[str, tuple[str, str]]]:
    names = [info.filename for info in zf.infolist() if not info.is_dir()]
    if len(names) != len(set(names)):
        raise ValueError(f"vendored {distribution} wheel contains duplicate ZIP members")
    if record_name not in names:
        raise ValueError(f"vendored {distribution} wheel has no expected {record_name}")
    try:
        record_text = zf.read(record_name).decode("utf-8")
        rows = list(csv.reader(io.StringIO(record_text, newline="")))
    except (UnicodeDecodeError, csv.Error) as exc:
        raise ValueError(f"vendored {distribution} wheel has an invalid RECORD") from exc

    recorded: dict[str, tuple[str, str]] = {}
    for row in rows:
        if len(row) != 3:
            raise ValueError(f"vendored {distribution} wheel has a malformed RECORD row")
        path, digest_field, size_field = row
        if not path or path in recorded:
            raise ValueError(f"vendored {distribution} wheel has duplicate/empty RECORD paths")
        recorded[path] = (digest_field, size_field)
    if set(recorded) != set(names):
        missing = sorted(set(names) - set(recorded))
        extra = sorted(set(recorded) - set(names))
        raise ValueError(
            f"vendored {distribution} wheel RECORD membership mismatch "
            f"(unrecorded={missing}, missing={extra})"
        )
    return names, recorded


def _verify_members(
    zf: zipfile.ZipFile,
    names: list[str],
    recorded: dict[str, tuple[str, str]],
    distribution: str,
    record_name: str,
) -> None:
    for path in names:
        digest_field, size_field = recorded[path]
        if path == record_name:
            if digest_field or size_field:
                raise ValueError(f"vendored {distribution} wheel RECORD self-row must be unhashed")
            continue
        if not digest_field.startswith("sha256=") or not size_field:
            raise ValueError(f"vendored {distribution} wheel RECORD lacks sha256/size for {path!r}")
        body = zf.read(path)
        expected_digest = digest_field.removeprefix("sha256=")
        actual_digest = base64.urlsafe_b64encode(
            hashlib.sha256(body).digest()
        ).rstrip(b"=").decode()
        if not hmac.compare_digest(actual_digest, expected_digest):
            raise ValueError(f"vendored {distribution} wheel RECORD hash mismatch for {path!r}")
        try:
            expected_size = int(size_field)
        except ValueError as exc:
            raise ValueError(
                f"vendored {distribution} wheel RECORD has invalid size for {path!r}"
            ) from exc
        if expected_size != len(body):
            raise ValueError(f"vendored {distribution} wheel RECORD size mismatch for {path!r}")


def _verify_record(zf: zipfile.ZipFile, *, distribution: str) -> None:
    """Verify every extracted file against the wheel's signed-by-hash RECORD."""
    record_name = f"{_dist_info_dir(distribution)}/RECORD"
    names, recorded = _read_record(zf, distribution, record_name)
    _verify_members(zf, names, recorded, distribution, record_name)


# ---------------------------------------------------------------------------
# Host-authenticated transactional staging with strict binding & recovery
# ---------------------------------------------------------------------------

JOURNAL_SCHEMA = "brain-staging-tx-v2"
DEFAULT_JOURNAL = ".staging-tx.json"

_TX_ID_RE = re.compile(r"^[0-9a-f]{24}$")
_JOURNAL_NAME_RE = re.compile(r"^\.staging-tx(?:-[A-Za-z0-9_]+)?\.json$")
_VALID_STATES = frozenset({"swapping", "verifying", "committed"})
_IN_FLIGHT_STATES = frozenset({"swapping", "verifying"})

_ALLOWED_TARGETS = frozenset({
    "engine",
    "model",
    "skills",
    "bin",
    "docs",
    "routines",
    "aarch64",
    "x86_64",
})
_ALLOWED_KINDS = frozenset({"engine", "model", "skills", "vendor_arch", "subdir"})
_MODEL_FILES_EXACT = frozenset({
    "onnx",
    "1_Pooling",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "config.json",
    "vocab.txt",
    "sentencepiece.bpe.model",
    "added_tokens.json",
    "modules.json",
    "README.md",
    ".DS_Store",
})
_MODEL_SUFFIXES = (".onnx", ".onnx_data", ".json", ".txt", ".model")
_VENDOR_MARKERS = frozenset({"tokenizers", "sqlite_vec", "onnxruntime", "numpy"})


def _fsync_dir(directory: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EBADF):
            raise
    finally:
        os.close(fd)


def _safe_component(name: Any) -> str | None:
    if not isinstance(name, str) or not name or name in (".", ".."):
        return None
    if "/" in name or "\\" in name or Path(name).name != name:
        return None
    return name


def _validate_journal_name(name: str) -> str:
    safe = _safe_component(name)
    if safe is None or not _JOURNAL_NAME_RE.fullmatch(safe):
        raise ValueError(f"invalid staging journal name: {name!r}")
    return safe


def _staged_name_valid(target: str, staged: str) -> bool:
    if ".." in staged or "/" in staged or "\\" in staged:
        return False
    pattern = rf"\.{re.escape(target)}[.-]stage[.-][A-Za-z0-9_][A-Za-z0-9_.-]{{2,62}}[A-Za-z0-9_]"
    return bool(re.fullmatch(pattern, staged))


def _backup_name_for(target: str, tx_id: str) -> str:
    return f".{target}-previous-{tx_id}"


def _backup_name_valid(target: str, tx_id: str, backup: str) -> bool:
    return bool(_TX_ID_RE.fullmatch(tx_id)) and backup == _backup_name_for(target, tx_id)


def _host_tx_dir(parent_dir: Path, *, create: bool = False) -> Path:
    """Return the host-private journal directory bound to ``parent_dir``."""
    base = _app_data_base()
    store_root = base / "staging-tx"
    for p in (base, store_root):
        if p.is_symlink():
            raise OSError(f"refusing to use symlinked host staging store: {p}")
    workspace_root = parent_dir.parent if parent_dir.name == ".brain" else parent_dir
    if paths_overlap(store_root, parent_dir) or paths_overlap(store_root, workspace_root):
        raise OSError(
            f"host staging journal store {store_root} overlaps workspace {workspace_root}"
        )
    parent_real = real_key(parent_dir)
    digest = hashlib.sha256(parent_real.encode("utf-8")).hexdigest()[:32]
    slot = store_root / digest
    if slot.is_symlink():
        raise OSError(f"refusing to use symlinked host staging slot: {slot}")
    if create:
        store_root.mkdir(parents=True, exist_ok=True)
        slot.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            for d in (store_root, slot):
                try:
                    os.chmod(d, 0o700)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
                except OSError:
                    pass
    return slot


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    if path.parent.is_symlink() or path.is_symlink():
        raise OSError(f"refusing to write staging journal through a symlink: {path}")
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".staging-tx-tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    _fsync_dir(path.parent)


def _unlink_regular_file(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        return
    try:
        path.unlink()
    except FileNotFoundError:
        return


def _check_engine_dir(target: Path, entries: list[Path]) -> None:
    names = {e.name for e in entries}
    brain_sub = target / "brain"
    if names != {"brain"} or brain_sub.is_symlink() or not brain_sub.is_dir():
        raise OSError(
            f"refusing to replace unrecognized engine directory contents: {target}"
        )


def _check_model_dir(target: Path, entries: list[Path]) -> None:
    has_marker = False
    for entry in entries:
        if entry.is_symlink():
            raise OSError(f"refusing to replace model directory containing symlink: {entry}")
        name = entry.name
        if name == "onnx" and entry.is_dir():
            has_marker = True
        elif name in ("tokenizer.json", "config.json") or name.endswith(".onnx"):
            has_marker = True
        if name not in _MODEL_FILES_EXACT and not name.endswith(_MODEL_SUFFIXES):
            raise OSError(
                f"refusing to replace unrecognized model directory contents: {target}"
            )
    if not has_marker:
        raise OSError(
            f"refusing to replace unrecognized model directory contents: {target}"
        )


def _check_skills_dir(target: Path, entries: list[Path]) -> None:
    for entry in entries:
        if not entry.name.endswith(".skill"):
            raise OSError(
                f"refusing to replace unrecognized skills directory contents: {target}"
            )


def _check_vendor_arch_dir(target: Path, entries: list[Path]) -> None:
    names = {e.name for e in entries if not e.is_symlink() and e.is_dir()}
    if not (names & _VENDOR_MARKERS):
        raise OSError(
            f"refusing to replace unrecognized vendor directory contents: {target}"
        )


def assert_safe_target_dir(target: Path, *, kind: str = "subdir") -> None:
    """Refuse symlinks, non-directory targets, and unrecognized installation contents."""
    if kind not in _ALLOWED_KINDS:
        raise ValueError(f"unknown staging target kind: {kind!r}")
    if target.parent.is_symlink():
        raise OSError(f"refusing to stage through a symlink: {target.parent}")
    if target.is_symlink():
        raise OSError(f"refusing to stage through a symlink: {target}")
    if not os.path.lexists(target):
        return
    if not target.is_dir():
        raise OSError(f"refusing to replace non-directory target: {target}")
    entries = [e for e in target.iterdir() if e.name != ".DS_Store"]
    if not entries:
        return
    if kind == "engine":
        _check_engine_dir(target, entries)
    elif kind == "model":
        _check_model_dir(target, entries)
    elif kind == "skills":
        _check_skills_dir(target, entries)
    elif kind == "vendor_arch":
        _check_vendor_arch_dir(target, entries)


@dataclass(frozen=True)
class _TxEntry:
    target: str
    staged: str
    backup: str
    kind: str
    had_previous: bool
    tx_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "staged": self.staged,
            "backup": self.backup,
            "kind": self.kind,
            "had_previous": self.had_previous,
        }


@dataclass(frozen=True)
class _ParsedJournal:
    tx_id: str
    state: str
    entries: list[_TxEntry]


def _parse_entry(parent: Path, raw: Any, *, tx_id: str) -> _TxEntry | None:
    if not isinstance(raw, dict):
        return None
    target = _safe_component(raw.get("target"))
    staged = _safe_component(raw.get("staged"))
    backup = _safe_component(raw.get("backup"))
    kind = raw.get("kind")
    had_previous = raw.get("had_previous")
    if (
        target not in _ALLOWED_TARGETS
        or staged is None
        or not _staged_name_valid(target, staged)
        or backup is None
        or not _backup_name_valid(target, tx_id, backup)
        or kind not in _ALLOWED_KINDS
        or not isinstance(had_previous, bool)
    ):
        return None
    for name in (target, staged, backup):
        if (parent / name).is_symlink():
            return None
    return _TxEntry(
        target=target,
        staged=staged,
        backup=backup,
        kind=kind,
        had_previous=had_previous,
        tx_id=tx_id,
    )


def _read_valid_journal(
    journal_path: Path,
    *,
    parent: Path,
    require_parent_match: bool,
) -> _ParsedJournal | None:
    if journal_path.is_symlink() or not journal_path.is_file():
        return None
    try:
        data = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != JOURNAL_SCHEMA:
        return None
    tx_id = data.get("tx_id")
    state = data.get("state")
    raw_entries = data.get("entries")
    if (
        not isinstance(tx_id, str)
        or not _TX_ID_RE.fullmatch(tx_id)
        or state not in _VALID_STATES
        or not isinstance(raw_entries, list)
        or not raw_entries
    ):
        return None
    if require_parent_match and data.get("parent_dir") != real_key(parent):
        return None
    entries: list[_TxEntry] = []
    seen_targets: set[str] = set()
    for raw in raw_entries:
        parsed = _parse_entry(parent, raw, tx_id=tx_id)
        if parsed is None or parsed.target in seen_targets:
            return None
        seen_targets.add(parsed.target)
        entries.append(parsed)
    return _ParsedJournal(tx_id=tx_id, state=state, entries=entries)


def _remove_bound_dir(parent: Path, entry: _TxEntry, *, which: str) -> None:
    if which == "backup":
        name = entry.backup
        if not _backup_name_valid(entry.target, entry.tx_id, name):
            return
    elif which == "staged":
        name = entry.staged
        if not _staged_name_valid(entry.target, name):
            return
    else:
        return
    path = parent / name
    if path.is_symlink() or not os.path.lexists(path):
        return
    if path.resolve().parent != parent.resolve():
        return
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def _restore_entry(parent: Path, entry: _TxEntry) -> str:
    target = parent / entry.target
    backup = parent / entry.backup
    staged = parent / entry.staged
    if target.is_symlink() or backup.is_symlink():
        raise OSError(f"refusing to recover symlinked staging target: {target}")
    outcome = "noop"
    if backup.is_dir():
        discard: Path | None = None
        if os.path.lexists(target):
            if target.is_symlink():
                raise OSError(f"refusing to recover symlinked staging target: {target}")
            discard = parent / f".{entry.target}-rollback-{secrets.token_hex(4)}"
            os.replace(target, discard)
        os.replace(backup, target)
        _fsync_dir(parent)
        if discard is not None and not discard.is_symlink():
            if discard.is_dir():
                shutil.rmtree(discard, ignore_errors=True)
            else:
                discard.unlink(missing_ok=True)
        outcome = "restored"
    elif not entry.had_previous and os.path.lexists(target) and not staged.exists():
        assert_safe_target_dir(target, kind=entry.kind)
        shutil.rmtree(target, ignore_errors=True)
        _fsync_dir(parent)
        outcome = "removed_unverified_new"
    _remove_bound_dir(parent, entry, which="staged")
    return outcome


def _iter_journal_files(directory: Path, journal_name: str | None = None) -> list[Path]:
    if directory.is_symlink() or not directory.is_dir():
        return []
    if journal_name is not None:
        safe_name = _validate_journal_name(journal_name)
        cand = directory / safe_name
        return [cand] if not cand.is_symlink() and cand.is_file() else []
    return sorted(
        p for p in directory.iterdir()
        if _JOURNAL_NAME_RE.fullmatch(p.name)
        and not p.is_symlink()
        and p.is_file()
    )


def recover_staging_tx(
    parent_dir: Path, *, journal_name: str | None = None
) -> list[dict[str, Any]]:
    """Recover interrupted staging transactions authenticated by host-private records."""
    parent = Path(parent_dir)
    if parent.is_symlink() or not parent.is_dir():
        return []
    host_dir = _host_tx_dir(parent, create=False)
    candidates = _iter_journal_files(host_dir, journal_name)
    recovered: list[dict[str, Any]] = []
    for host_journal in candidates:
        parsed = _read_valid_journal(host_journal, parent=parent, require_parent_match=True)
        if parsed is None:
            continue
        actions: dict[str, str] = {}
        if parsed.state == "committed":
            for entry in parsed.entries:
                _remove_bound_dir(parent, entry, which="backup")
                _remove_bound_dir(parent, entry, which="staged")
                actions[entry.target] = "cleaned_committed"
        else:
            for entry in reversed(parsed.entries):
                actions[entry.target] = _restore_entry(parent, entry)
        _unlink_regular_file(parent / host_journal.name)
        _unlink_regular_file(host_journal)
        _fsync_dir(parent)
        _fsync_dir(host_dir)
        recovered.append({
            "journal": host_journal.name,
            "tx_id": parsed.tx_id,
            "previous_state": parsed.state,
            "actions": actions,
        })
    return recovered


def _backup_from_journals(
    journals: list[Path],
    *,
    parent: Path,
    target_name: str,
    require_parent_match: bool,
) -> Path | None:
    for journal_path in journals:
        parsed = _read_valid_journal(
            journal_path, parent=parent, require_parent_match=require_parent_match
        )
        if parsed is None or parsed.state not in _IN_FLIGHT_STATES:
            continue
        for entry in parsed.entries:
            if entry.target == target_name:
                backup = parent / entry.backup
                if not backup.is_symlink() and backup.is_dir():
                    return backup
    return None


def resolve_readable_target(parent_dir: Path, target_name: str) -> Path:
    """Return the verified generation for ``parent_dir / target_name`` (read-only).

    During an in-flight (``swapping`` or ``verifying``) transaction, always
    selects the previous verified generation in ``backup`` even if the new
    unverified replacement already sits at ``parent_dir / target_name``.
    """
    parent = Path(parent_dir)
    safe_target = _safe_component(target_name)
    direct = parent / target_name
    if safe_target not in _ALLOWED_TARGETS or parent.is_symlink() or not parent.is_dir():
        return direct
    try:
        host_dir = _host_tx_dir(parent, create=False)
        host_journals = _iter_journal_files(host_dir)
    except OSError:
        host_journals = []
    backup = _backup_from_journals(
        host_journals, parent=parent, target_name=safe_target, require_parent_match=True
    )
    if backup is not None:
        return backup
    is_vm = os.environ.get("BRAIN_ROLE", "").strip().lower() == "vm"
    if is_vm or direct.is_symlink() or not direct.is_dir():
        hint_journals = _iter_journal_files(parent)
        hint_backup = _backup_from_journals(
            hint_journals, parent=parent, target_name=safe_target, require_parent_match=False
        )
        if hint_backup is not None:
            return hint_backup
    return direct


class StagingTransaction:
    """Multi-directory atomic staging transaction with host-private journal."""

    def __init__(self, parent_dir: Path, *, journal_name: str = DEFAULT_JOURNAL) -> None:
        self.parent = Path(parent_dir)
        self.journal_name = _validate_journal_name(journal_name)
        self.journal_path = self.parent / self.journal_name
        self.tx_id = secrets.token_hex(12)
        self._pending: list[tuple[str, Path, str]] = []
        self._entries: list[_TxEntry] = []
        self._activated = False
        self._closed = False

    def add(self, target_name: str, staged_dir: Path, *, kind: str) -> None:
        if self._activated:
            raise RuntimeError("cannot add staging entries after activation")
        safe_target = _safe_component(target_name)
        if safe_target not in _ALLOWED_TARGETS:
            raise ValueError(f"unsupported staging target {target_name!r}")
        if staged_dir.is_symlink() or not staged_dir.is_dir():
            raise OSError(f"staged directory is missing or symlinked: {staged_dir}")
        if staged_dir.parent.resolve() != self.parent.resolve():
            raise OSError(f"staged directory {staged_dir} is outside {self.parent}")
        if not _staged_name_valid(safe_target, staged_dir.name):
            raise ValueError(
                f"staged directory {staged_dir.name!r} is not bound to target {safe_target!r}"
            )
        assert_safe_target_dir(self.parent / safe_target, kind=kind)
        self._pending.append((safe_target, staged_dir, kind))

    def _payload(self, state: str, *, include_parent: bool) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema": JOURNAL_SCHEMA,
            "tx_id": self.tx_id,
            "state": state,
            "entries": [e.to_dict() for e in self._entries],
        }
        if include_parent:
            out["parent_dir"] = real_key(self.parent)
        return out

    def _write_journals(self, state: str) -> None:
        host_dir = _host_tx_dir(self.parent, create=True)
        _write_json_atomic(host_dir / self.journal_name, self._payload(state, include_parent=True))
        _write_json_atomic(self.journal_path, self._payload(state, include_parent=False))

    def _clear_journals(self) -> None:
        _unlink_regular_file(self.journal_path)
        host_dir = _host_tx_dir(self.parent, create=False)
        _unlink_regular_file(host_dir / self.journal_name)
        _fsync_dir(self.parent)
        if host_dir.is_dir() and not host_dir.is_symlink():
            _fsync_dir(host_dir)

    def activate(
        self,
        *,
        on_after_backup: Callable[[str, Path, Path], None] | None = None,
        on_after_replace: Callable[[str, Path, Path], None] | None = None,
    ) -> None:
        if self._activated or not self._pending:
            return
        self.parent.mkdir(parents=True, exist_ok=True)
        recover_staging_tx(self.parent, journal_name=self.journal_name)
        entries: list[_TxEntry] = []
        for target_name, staged_dir, kind in self._pending:
            target = self.parent / target_name
            assert_safe_target_dir(target, kind=kind)
            backup_name = _backup_name_for(target_name, self.tx_id)
            if os.path.lexists(self.parent / backup_name):
                raise OSError(f"staging backup path already exists: {self.parent / backup_name}")
            entries.append(
                _TxEntry(
                    target=target_name,
                    staged=staged_dir.name,
                    backup=backup_name,
                    kind=kind,
                    had_previous=os.path.lexists(target),
                    tx_id=self.tx_id,
                )
            )
        self._entries = entries
        self._write_journals("swapping")
        self._activated = True
        try:
            for entry in self._entries:
                target = self.parent / entry.target
                backup = self.parent / entry.backup
                staged = self.parent / entry.staged
                if os.path.lexists(target):
                    assert_safe_target_dir(target, kind=entry.kind)
                    os.replace(target, backup)
                    _fsync_dir(self.parent)
                    if on_after_backup is not None:
                        on_after_backup(entry.target, backup, staged)
                os.replace(staged, target)
                _fsync_dir(self.parent)
                if on_after_replace is not None:
                    on_after_replace(entry.target, target, backup)
            self._write_journals("verifying")
        except BaseException:
            self.rollback()
            raise

    def commit(self) -> None:
        if self._closed or not self._activated:
            return
        self._write_journals("committed")
        for entry in self._entries:
            _remove_bound_dir(self.parent, entry, which="backup")
            _remove_bound_dir(self.parent, entry, which="staged")
        self._clear_journals()
        self._closed = True

    def rollback(self) -> None:
        if self._closed:
            return
        if self._activated:
            for entry in reversed(self._entries):
                _restore_entry(self.parent, entry)
            self._clear_journals()
        else:
            for target_name, staged_dir, kind in self._pending:
                entry = _TxEntry(
                    target=target_name,
                    staged=staged_dir.name,
                    backup=_backup_name_for(target_name, self.tx_id),
                    kind=kind,
                    had_previous=False,
                    tx_id=self.tx_id,
                )
                _remove_bound_dir(self.parent, entry, which="staged")
        self._closed = True


def activate_staged_dirs(
    parent_dir: Path,
    items: list[tuple[str, str, str]],
    *,
    journal_name: str = DEFAULT_JOURNAL,
) -> None:
    """Activate ``[(target_name, staged_name, kind), ...]`` under a host-private
    journal and leave backups retained in ``verifying`` state until commit."""
    parent = Path(parent_dir)
    tx = StagingTransaction(parent, journal_name=journal_name)
    for target_name, staged_name, kind in items:
        tx.add(target_name, parent / staged_name, kind=kind)
    tx.activate()


def commit_staging_tx(
    parent_dir: Path, *, journal_name: str = DEFAULT_JOURNAL
) -> bool:
    """Finalize a host-authenticated ``verifying`` staging journal."""
    parent = Path(parent_dir)
    safe_name = _validate_journal_name(journal_name)
    host_dir = _host_tx_dir(parent, create=False)
    host_journal = host_dir / safe_name
    parsed = _read_valid_journal(host_journal, parent=parent, require_parent_match=True)
    if parsed is None or parsed.state not in ("verifying", "committed"):
        return False
    host_payload = {
        "schema": JOURNAL_SCHEMA,
        "tx_id": parsed.tx_id,
        "parent_dir": real_key(parent),
        "state": "committed",
        "entries": [e.to_dict() for e in parsed.entries],
    }
    hint_payload = {
        "schema": JOURNAL_SCHEMA,
        "tx_id": parsed.tx_id,
        "state": "committed",
        "entries": [e.to_dict() for e in parsed.entries],
    }
    _write_json_atomic(host_journal, host_payload)
    if parent.is_dir() and not parent.is_symlink():
        _write_json_atomic(parent / safe_name, hint_payload)
    for entry in parsed.entries:
        _remove_bound_dir(parent, entry, which="backup")
        _remove_bound_dir(parent, entry, which="staged")
    _unlink_regular_file(parent / safe_name)
    _unlink_regular_file(host_journal)
    _fsync_dir(parent)
    _fsync_dir(host_dir)
    return True


# ---------------------------------------------------------------------------
# Host-private verification copies & O_NOFOLLOW byte-digest tree checks
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TreeManifest:
    """Exact directory set and SHA-256 digest map for a verified file tree."""

    dirs: frozenset[str]
    files: dict[str, str]


def make_host_verify_dir(parent_dir: Path, *, prefix: str = "verify-") -> Path:
    """Create a 0o700 host-private staging/verification directory outside ``parent_dir``."""
    host_dir = _host_tx_dir(Path(parent_dir), create=True)
    work = Path(tempfile.mkdtemp(prefix=prefix, dir=host_dir))
    if os.name != "nt":
        try:
            os.chmod(work, 0o700)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
        except OSError:
            pass
    return work


def _sha256_file_nofollow(path: Path, *, label: str) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise RuntimeError(f"{label} unreadable or symlinked: {path.name} ({exc})") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f"{label} contains non-regular file: {path.name}")
        digest = hashlib.sha256()
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()
    finally:
        if fd >= 0:
            os.close(fd)


def _walk_tree_nofollow(
    cur: Path,
    root: Path,
    dirs: set[str],
    files: dict[str, str],
    *,
    label: str,
) -> None:
    with os.scandir(cur) as it:
        entries = sorted(it, key=lambda e: e.name)
    for entry in entries:
        entry_path = Path(entry.path)
        rel = entry_path.relative_to(root).as_posix()
        if entry.is_symlink():
            raise RuntimeError(f"{label} contains symlink: {rel}")
        if entry.is_dir(follow_symlinks=False):
            dirs.add(rel)
            _walk_tree_nofollow(entry_path, root, dirs, files, label=label)
        elif entry.is_file(follow_symlinks=False):
            files[rel] = _sha256_file_nofollow(entry_path, label=label)
        else:
            raise RuntimeError(f"{label} contains non-regular entry: {rel}")


def snapshot_tree_nofollow(root: Path, *, label: str = "tree") -> TreeManifest:
    """Hash every regular file and directory under ``root`` without following symlinks."""
    path = Path(root)
    if path.parent.is_symlink() or path.is_symlink() or not path.is_dir():
        raise RuntimeError(f"{label} is missing, non-directory, or symlinked: {path}")
    dirs: set[str] = set()
    files: dict[str, str] = {}
    _walk_tree_nofollow(path, path, dirs, files, label=label)
    return TreeManifest(dirs=frozenset(dirs), files=files)


def verify_tree_matches_manifest(
    manifest: TreeManifest,
    target_dir: Path,
    *,
    label: str = "activated workspace",
) -> None:
    """Verify ``target_dir`` matches ``manifest`` byte-for-byte without importing it."""
    actual = snapshot_tree_nofollow(target_dir, label=label)
    if actual.dirs != manifest.dirs:
        extra = sorted(actual.dirs - manifest.dirs)
        missing = sorted(manifest.dirs - actual.dirs)
        raise RuntimeError(
            f"{label} directory mismatch (extra={extra[:5]}, missing={missing[:5]})"
        )
    if set(actual.files) != set(manifest.files):
        extra = sorted(set(actual.files) - set(manifest.files))
        missing = sorted(set(manifest.files) - set(actual.files))
        raise RuntimeError(
            f"{label} file mismatch (extra={extra[:5]}, missing={missing[:5]})"
        )
    for rel, expected_sha in manifest.files.items():
        if not hmac.compare_digest(actual.files[rel], expected_sha):
            raise RuntimeError(f"{label} digest mismatch for {rel!r}")


def verify_tree_matches_host_copy(
    verified_dir: Path,
    target_dir: Path,
    *,
    label: str = "activated workspace",
) -> None:
    """Verify ``target_dir`` matches a host-private ``verified_dir`` byte-for-byte."""
    verified = Path(verified_dir)
    target = Path(target_dir)
    if paths_overlap(verified, target):
        raise RuntimeError(
            f"refusing to verify {label} against overlapping path {verified}"
        )
    manifest = snapshot_tree_nofollow(verified, label=f"host verified {label}")
    verify_tree_matches_manifest(manifest, target, label=label)
