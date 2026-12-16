"""Chain set, legacy import, import-event recovery and provision for the
signing key (ADR-0017 §4.8-§4.11). ``keys`` is the only caller; every function
works with the key it is given and never re-enters the resolver."""
from __future__ import annotations

import base64
import json
import logging
import os
import sys
from pathlib import Path
from typing import Optional

from .._support import vault_paths as _vp
from .._support.key_support import KeyUnavailable, brainiac_home, registry_rows, writable_registry
from .._support.vault_paths import real_key
from ..atomic_temp import write_json_atomic
from .._support import keystore as _ks
from .primitives import _canonical, _exclusive_lock, _last_entry_of, _write_entry

logger = logging.getLogger("brain.audit")

IMPORT_VERB = "keystore-import"
_LOG_NAME = "audit_chain.jsonl"


def vault_audit_log(vault: str | os.PathLike[str] | None) -> Optional[Path]:
    """The audit log of the caller's selected vault. A ``--vault`` or
    ``$BRAIN_VAULT`` that names no folder refuses (§4.8)."""
    chosen: str | os.PathLike[str] | None = vault or os.environ.get("BRAIN_VAULT")
    if not chosen:
        chosen = Path.cwd() / "vault"
        if not (chosen / ".brain").is_dir():
            return None
    if not Path(chosen).expanduser().is_dir():
        raise KeyUnavailable(
            f"cannot check the audit chain of {chosen}: no such vault folder. "
            "Pass the right --vault or $BRAIN_VAULT.")
    try:
        return _vp.default_audit_log(chosen)
    except _vp.HostPathUnsafe as exc:
        raise KeyUnavailable(f"cannot locate the audit log of {chosen}: {exc}") from exc


def _read(log: Path) -> bytes:
    """The log's bytes; empty when absent; refuses when it cannot be read."""
    try:
        return log.read_bytes()
    except FileNotFoundError:
        return b""
    except OSError as exc:
        raise KeyUnavailable(
            f"cannot read the audit log {log}: {exc}. Fix it before any key is written.") from exc


def chain_set(own_log: Optional[Path]) -> list[Path]:
    """Every audit log a new signing key must agree with. Never falls back to a
    partial or empty set when the registry cannot say where a log is."""
    try:
        rows = registry_rows()
    except (OSError, ValueError) as exc:
        raise KeyUnavailable(f"cannot read the workspace registry: {exc}") from exc
    recorded: dict[str, list[Path]] = {}
    for row in rows:
        vault = str(row.get("vault_path") or "")
        logs = recorded.setdefault(real_key(vault) if vault else "", [])
        logs += [Path(str(p)) for p in
                 (row.get("audit_log"), *row.get("prior_audit_logs", [])) if p]
    logs = []
    for vault, paths in recorded.items():
        if not paths or not all(p.is_absolute() for p in paths):
            raise KeyUnavailable(
                f"the workspace registry has no recorded audit log for {vault or 'a row'}. "
                "Confirm it with `brain keystore migrate --audit-log "
                f"'{vault or '<vault>'}=<path to audit_chain.jsonl>'`.")
        logs += paths
        if vault:  # the default location too: an override job may have moved the record
            logs.append(_vp.default_index_dir(Path(vault)) / _LOG_NAME)
    override = os.environ.get("BRAIN_INDEX_DIR")
    if override:
        logs.append(Path(override).expanduser() / _LOG_NAME)
    logs.append(_vp.app_data_base() / _LOG_NAME)  # the frozen pre-0.3.0 chain
    if own_log is not None:
        logs.append(Path(own_log).absolute())
    return list(dict.fromkeys(logs))


def record_audit_log(vault: str | os.PathLike[str], log_path: str | os.PathLike[str]) -> None:
    """Refresh ``audit_log`` on this vault's registry rows after an append, under
    the same lock file as ``setup.workspaces``."""
    home = brainiac_home()
    path = home / "workspaces.json"
    vault_real, log = real_key(vault), os.path.abspath(log_path)

    def stale(rows: list[dict]) -> list[dict]:
        return [r for r in rows
                if real_key(r.get("vault_path", "")) == vault_real and r.get("audit_log") != log]

    if not stale(registry_rows()):  # the common case: no lock, no write
        return
    with _ks.locked(home / "workspaces.lock"):
        data = writable_registry(path)
        rows = stale(data["entries"])
        for row in rows:
            older = [*row.get("prior_audit_logs", []), row.get("audit_log")]
            keep = [p for p in dict.fromkeys(older) if p and p != log]
            if keep:
                row["prior_audit_logs"] = keep
            row["audit_log"] = log
        if rows:
            write_json_atomic(path, data)


def _derived_audit_log(vault: str, *, take_override: bool = False) -> str:
    """The audit-log path the vault's own rule derives; "" when it cannot.
    ``$BRAIN_INDEX_DIR`` names one vault's folder, so it is taken only on request."""
    try:
        if take_override:
            return str(_vp.default_audit_log(vault).absolute())
        own = _vp.default_index_dir(_vp.vault_root(vault))
        return str((own / _LOG_NAME).absolute())
    except Exception:  # fail-open: an unrecorded path makes the key import refuse  # noqa: BLE001 — returns "" as the derived audit-log path
        return ""


def _still_checkable(path: str) -> bool:
    """Absolute, and a file (readable or not) or not there now (maybe offline).
    An unreadable file stays recorded: the chain check refuses until it reads."""
    return os.path.isabs(path) and (not os.path.exists(path) or os.path.isfile(path))


def _confirm(row: dict, log: str, *, retire: bool) -> list[str]:
    """Set ``log``. Old paths stay in ``prior_audit_logs``; only with ``retire``
    (the operator's ``--audit-log``) is one that can never be checked dropped and returned."""
    older = [p for p in dict.fromkeys([*row.get("prior_audit_logs", []), row.get("audit_log")])
             if p and p != log]
    keep = [p for p in older if not retire or _still_checkable(p)]
    if keep:
        row["prior_audit_logs"] = keep
    else:
        row.pop("prior_audit_logs", None)
    row["audit_log"] = log
    return [p for p in older if p not in keep]


def backfill_audit_logs(confirmed: Optional[dict[str, str]] = None) -> dict:
    """Give Plan 3 rows their ``audit_log``: an operator-``confirmed``
    ``{vault: path}``, else the derived path when that file exists. Returns the
    ``retired`` paths and the confirmed vaults the registry does not know."""
    home = brainiac_home()
    path = home / "workspaces.json"
    wanted = {real_key(v): os.path.abspath(p) for v, p in (confirmed or {}).items()}
    report: dict = {"retired": [], "unknown_vaults": sorted(wanted)}
    if not path.exists():
        return report
    with _ks.locked(home / "workspaces.lock"):
        data = writable_registry(path)
        rows = data["entries"]
        known = {real_key(r.get("vault_path", "")) for r in rows}
        report["unknown_vaults"] = sorted(set(wanted) - known)
        if report["unknown_vaults"]:
            return report  # one unknown vault: no row changes (the caller refuses)
        changed = False
        for row in rows:
            vault = real_key(row.get("vault_path", ""))
            log = wanted.get(vault)
            if not log and not row.get("audit_log"):
                derived = _derived_audit_log(vault)
                log = derived if os.path.isfile(derived) else None
            if log:
                before = json.dumps(row, sort_keys=True)
                report["retired"] += _confirm(row, log, retire=vault in wanted)
                changed |= json.dumps(row, sort_keys=True) != before
        if changed:
            write_json_atomic(path, data)
    return report


def _signed_by(line: str, public_key) -> Optional[dict]:
    """The parsed entry when ``public_key`` signed it, else None."""
    try:
        entry = json.loads(line)
        signed = {k: v for k, v in entry.items() if k != "sig"}
        public_key.verify(base64.urlsafe_b64decode(entry["sig"] + "=="),
                          _canonical(signed).encode("utf-8"))
    except Exception:  # any parse or signature failure means "not signed by this key"  # noqa: BLE001 — fail closed: returns None, so the entry counts as not signed
        return None
    return entry


def verify_chain_set(logs: list[Path], public_key) -> None:
    """The last entry of every non-empty chain must be signed by ``public_key``."""
    for log in logs:
        lines = [x for x in _read(log).split(b"\n") if x.strip()]
        if lines and _signed_by(lines[-1].decode("utf-8", "replace"), public_key) is None:
            raise KeyUnavailable(
                f"refusing the signing key: the last entry of {log} is malformed or was "
                "signed by another key. No key file was written. `brain keystore status` "
                "lists every recorded audit log.")


# --------------------------------------------------------------------------
# import-event ownership (call the two helpers only under keys/.lock)
# --------------------------------------------------------------------------
def _live_pending(path: Path) -> Optional[dict]:
    """The pending import event that matches the published key. A stale one (no
    key file, another key or folder, unparseable) is removed."""
    if not os.path.lexists(path):
        return None
    data = _ks.read_json(path)
    if data and data.get("kind") != "signing":
        return None
    published = _ks.read_key("signing")
    if (data and published is not None and data.get("target_chain")
            and data.get("key_folder") == str(_ks.key_dir())
            and data.get("fingerprint") == _ks.fingerprint("signing", published)):
        return data
    path.unlink()
    return None


def _create_pending(path: Path, data: dict) -> bool:
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
        fh.flush()
        os.fsync(fh.fileno())
    return True


def _append_import_event(log: Path, key, pending: dict) -> None:
    """Append once per (chain, fingerprint), deduplicated under the append lock."""
    public, mark = key.public_key(), f"fingerprint {pending['fingerprint']}"
    log.parent.mkdir(parents=True, exist_ok=True)
    with _exclusive_lock(log):
        for raw in _read(log).split(b"\n"):
            if IMPORT_VERB.encode() in raw:
                entry = _signed_by(raw.decode("utf-8", "replace"), public)
                if entry and entry.get("verb") == IMPORT_VERB and mark in entry.get("reason", ""):
                    return
        last = _last_entry_of(log)
        if last is not None and _signed_by(last, public) is None:
            raise KeyUnavailable(f"{log} is now signed by another key")
        store = "credential-manager" if sys.platform.startswith("win") else "keychain"
        prior = pending.get("source") or (
            f"{store}:{pending.get('service')}; account {pending.get('account')}")
        _write_entry(log, key, IMPORT_VERB, pending["key_folder"], f"prior source {prior}; {mark}")


def recover_pending(key) -> None:
    """Finish an import event whose key is published (§4.11). ``key`` is the key
    just loaded from the file."""
    path = _ks.key_dir() / _ks.PENDING_NAME
    if not os.path.lexists(path):
        return
    try:
        with _ks.locked(_ks.key_dir() / ".lock"):
            pending = _live_pending(path)
            if pending:
                _append_import_event(Path(pending["target_chain"]), key, pending)
                path.unlink()
    except (OSError, KeyUnavailable):  # the event stays pending; signing goes on
        logger.warning("key import event still pending in %s", path, exc_info=True)


# --------------------------------------------------------------------------
# import and provision
# --------------------------------------------------------------------------
def import_signing(pem: bytes, key, identity: Optional[dict], own_log: Optional[Path],
                   source: Optional[str] = None) -> bytes:
    """Copy the verified prior key into the key file; return the file's bytes.
    ``key`` is ``pem`` loaded. The prior source is never deleted. ``identity`` is the
    OS-store entry read, or None for an env or command ``source``."""
    logs = chain_set(own_log)
    verify_chain_set(logs, key.public_key())
    target = own_log or next((log for log in logs if _read(log).strip()), None)
    mark = _ks.fingerprint("signing", pem)
    folder = _ks.ensure_key_dir()
    pending = folder / _ks.PENDING_NAME
    with _ks.locked(folder / ".lock"):
        _live_pending(pending)  # clears a stale one
        owner = False
        if not os.path.lexists(_ks.key_path("signing")):
            if identity:
                _ks.record_legacy_identity("signing", identity)
            if target is not None:
                owner = _create_pending(pending, {
                    "kind": "signing", "target_chain": str(Path(target).absolute()),
                    "key_folder": str(folder), "fingerprint": mark,
                    "service": (identity or {}).get("service"),
                    "account": (identity or {}).get("account"), "source": source})
        material, _created = _ks.create_key("signing", pem)
        if _ks.fingerprint("signing", material) != mark:
            if owner:
                pending.unlink()
            raise KeyUnavailable(
                f"another process wrote a DIFFERENT key to {_ks.key_path('signing')} during "
                "the import. Nothing was signed; check which key your chains use.")
    return material  # the resolver loads these bytes, then records the pending event


def provision(pem: bytes, public_key, own_log: Optional[Path]) -> bool:
    """Write a freshly minted key, never beside a chain with entries (§4.9).
    False when another process won with a key the chains accept."""
    from .._support.keystore_status import plists_with_key

    held = [str(path) for path, _vault in plists_with_key()]
    if held:  # the job file may hold the only copy of the key; a new one would orphan it
        raise KeyUnavailable(
            f"{', '.join(held)} carries BRAIN_AUDIT_KEY_PEM and there is no key file. No new "
            "key was made and no job was changed. Export that key in this shell and run "
            "`brain keystore migrate`.")
    logs = chain_set(own_log)
    for log in logs:
        if _read(log).strip():
            raise KeyUnavailable(
                f"{log} already has signed entries and no key file or legacy key exists. A "
                "new key would break `brain verify-audit`. Restore the original key file to "
                f"{_ks.key_path('signing')}.")
    material, created = _ks.create_key("signing", pem)
    if not created:
        from cryptography.hazmat.primitives.serialization import load_pem_private_key

        verify_chain_set(logs, load_pem_private_key(material, password=None).public_key())
    return created


def require_key_file(res: dict, resolve, own_log: Optional[Path] = None) -> dict:
    """A host install is satisfied only by a key FILE: a scheduled job sees no env.
    ``resolve`` is ``resolve_signing_key``, passed in because this module never re-enters it.
    ``own_log`` is the selected vault's audit log; it joins the chain set."""
    if res.get("status") != "present":
        return res
    source = res.get("source")
    explicit = str(source).startswith("env:")
    try:
        payload = _ks.read_key("signing")
        if payload is not None and (not explicit or _signs_now(payload, resolve)):
            why = _unconfirmed(payload, explicit, own_log)
            if why is None:
                return res
            return {"status": "refused", "source": source,
                    "reason": f"the key file {_ks.key_path('signing')}: {why}"}
        why = "there is no key file" if payload is None else "the key file holds a DIFFERENT key"
    except (_ks.KeystoreError, KeyUnavailable) as exc:
        why = str(exc)
    return {"status": "refused", "source": source,
            "reason": f"signing comes from {source} and {why}; a scheduled job cannot see "
                      "that source. Run `brain keystore migrate`."}


def _unconfirmed(payload: bytes, explicit: bool, own_log: Optional[Path]) -> Optional[str]:
    """Why the audit logs do not confirm the key file, else None. A log whose last entry
    another key signed refuses. With no signed log, a plist that still carries a key
    needs an explicit match (the shell's own key) before the install replaces it."""
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    from .._support.keystore_status import plists_with_key

    logs = [log for log in chain_set(own_log) if _read(log).strip()]
    verify_chain_set(logs, load_pem_private_key(payload, password=None).public_key())
    held = [path.name for path, _vault in plists_with_key()]
    if logs or explicit or not held:
        return None
    return (f"no audit log entry confirms it, and {', '.join(held)} still carries "
            "BRAIN_AUDIT_KEY_PEM. Export that key in this shell (an explicit match) and run "
            "again; no job was changed.")


def _signs_now(payload: bytes, resolve) -> bool:
    """Is the key file the key this shell signs with (an env or command source)?"""
    from cryptography.hazmat.primitives.serialization import (Encoding, PublicFormat,
                                                              load_pem_private_key)

    raw = (Encoding.Raw, PublicFormat.Raw)  # public_bytes exists on every key type
    file_key = load_pem_private_key(payload, password=None)
    return (resolve()[0].public_key().public_bytes(*raw)
            == file_key.public_key().public_bytes(*raw))
