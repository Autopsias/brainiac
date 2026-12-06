"""Execute ``brain keystore status`` and ``brain keystore migrate`` (ADR-0017 §5).

Nothing here prints key material: reports carry labels, paths, verdicts and
fingerprints only.
"""
from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any

from . import _common as shared

_emit = shared._emit

ORDER = (
    "1. Run `brain keystore migrate --manifest <path>` for every encrypted backup you keep.",
    "2. Check `brain keystore status --json`: each required key is a valid owner-only file.",
    "3. Re-run the install, so the nightly plist loses BRAIN_AUDIT_KEY_PEM.",
    "4. Reload the launchd jobs, then restart the sheet listener. Never before step 2.",
    "5. After one run of each job, `brain doctor` shows no key finding. Delete nothing before that.",
)


def _prior_sources(kind: str) -> list[tuple[str, str, bytes, dict | None]]:
    """Every prior source that holds a ``kind`` key, in resolve order, as
    ``(label, report kind, material, OS-store identity)``. Managed mode drops env
    and command sources BEFORE they are read or run."""
    from .. import config
    from .._support import keystore as ks
    from .._support.keystore_status import ENV
    from ..auditing import keys
    from ..security import encryption as enc

    found: list[tuple[str, str, bytes, dict | None]] = []
    value_var, cmd_var = ENV[kind]

    def decode(raw: bytes, label: str) -> bytes:
        if kind == "signing":
            keys._load_private_key(raw, label)
            return raw
        return enc._decode_key(raw, label)

    def add(label: str, report: str, raw: bytes, identity: dict | None = None) -> None:
        found.append((label, report, decode(raw, label), identity))

    if not config.is_managed():
        if os.environ.get(value_var):
            add(f"env:{value_var}", "plist-pem" if kind == "signing" else "env-value",
                os.environ[value_var].encode("utf-8"))
        if os.environ.get(cmd_var):
            command = os.environ[cmd_var]
            if kind == "signing":
                add(f"env:{cmd_var}", "key-command", keys._pem_from_cmd(command))
            else:  # already decoded: a second decode cuts edge whitespace bytes
                found.append((f"env:{cmd_var}", "key-command", enc._key_from_cmd(command), None))
    identity = ks.legacy_identity(kind)
    service = identity["service"]
    keychain = keys._pem_from_keychain if kind == "signing" else ks.legacy_keychain
    for read, store in ((keychain, "keychain"),
                        (ks.legacy_credential_manager, "credential-manager")):
        raw = read(service, identity["account"])
        if raw and raw.strip():
            add(f"{store}:{service}", "os-store", raw, identity)
    return found


def _import_signing(prior: tuple, own_log: Path | None) -> None:
    from ..auditing import key_import, keys

    label, _report, pem, identity = prior
    with keys._as_key_error():
        key_import.import_signing(pem, keys._load_private_key(pem, label), identity, own_log,
                                  None if identity else label)
    keys._key_from_store()  # signs the pending import event with the key from the file


def _import_encryption(prior: tuple, own_log: Path | None) -> None:
    from .._support import keystore as ks
    from ..auditing import key_import, keys
    from ..auditing.primitives import _exclusive_lock, _last_entry_of, _write_entry

    label, _report, key, identity = prior
    folder = ks.ensure_key_dir()
    with ks.locked(folder / ".lock"):
        if identity and not os.path.lexists(ks.key_path("encryption")):
            ks.record_legacy_identity("encryption", identity)
        ks.create_key("encryption", base64.b64encode(key))
    if own_log is not None and own_log.is_file():  # signed with the verified FILE key
        key, _source = keys._key_from_store()
        with _exclusive_lock(own_log):
            last = _last_entry_of(own_log)
            if last is not None and key_import._signed_by(last, key.public_key()) is None:
                raise keys.KeyUnavailable(f"{own_log} is signed by another key; no event written")
            _write_entry(own_log, key, "keystore-migrate", str(folder),
                         f"encryption key: prior source {label}")


def _import(kind: str, priors: list, own_log: Path | None, row: dict[str, Any]) -> None:
    """Import when no file exists, then compare the file with the captured prior key."""
    from .._support import keystore as ks

    try:
        if priors and not os.path.lexists(ks.key_path(kind)):
            (_import_signing if kind == "signing" else _import_encryption)(priors[0], own_log)
            row["imported"] = True
        payload = ks.read_key(kind)
        if payload is None:
            if row["required"] == "yes":
                row["error"] = f"no {kind} key: no prior source and no key file"
            return
        row["fingerprint"] = ks.fingerprint(kind, payload)
        if priors:
            same = row["fingerprint"] == ks.fingerprint(kind, priors[0][2])
            row["verdict"] = "match" if same else "mismatch"
    except Exception as exc:  # noqa: BLE001 — reported per key, never a traceback
        row["error"] = str(exc)


def _archive_checks(manifests: list[str]) -> list[dict[str, Any]]:
    """A file-key-only restore check of every manifest that records ``encrypted: true``."""
    from .._support import keystore as ks
    from .._support.keystore_status import manifest_encrypted
    from ..runtime import backup
    from ..security import encryption as enc

    results = []
    for manifest in manifests:
        row: dict[str, Any] = {"manifest": manifest, "archive": None, "result": "fail"}
        try:
            if not manifest_encrypted(manifest):
                continue
            row["archive"] = str(backup.archive_file(Path(manifest)))
            payload = ks.read_key("encryption")
            if payload is not None and backup.archive_proof(
                    Path(manifest), enc._decode_key(payload, "file")):
                row["result"] = "pass"
        except Exception as exc:  # noqa: BLE001 — an unreadable archive is a failed one
            row["error"] = str(exc)
        results.append(row)
    return results


def _confirmed_logs(pairs: list[str]) -> dict[str, str]:
    confirmed = {}
    for pair in pairs:
        vault, sep, log = pair.partition("=")
        if not (sep and vault and log):
            raise ValueError(f"--audit-log needs <vault>=<path>, got {pair!r}")
        confirmed[vault] = log
    return confirmed


def _collect_priors(keys_report: dict[str, dict]) -> tuple[dict[str, list], bool]:
    """Read every prior source of both keys BEFORE anything is written."""
    priors: dict[str, list] = {}
    readable = True
    for kind, row in keys_report.items():
        try:
            priors[kind] = _prior_sources(kind)
        except Exception as exc:  # noqa: BLE001 — an unreadable source is not an absent one
            priors[kind], row["error"], readable = [], str(exc), False
            continue
        if priors[kind]:
            row["prior_source"] = priors[kind][0][1]
    held = priors["encryption"]
    if len({p[2] for p in held}) > 1:
        keys_report["encryption"]["error"] = (
            "the encryption sources hold DIFFERENT keys: " + ", ".join(p[0] for p in held)
            + ". Nothing was written; remove the ones your backups do not use.")
        readable = False
    return priors, readable


def migrate(vault: str | None, manifests: list[str], audit_logs: list[str]) -> dict[str, Any]:
    from .._support import keystore as ks
    from .._support.keystore_status import manifest_encrypted
    from ..auditing import key_import

    own_log = key_import.vault_audit_log(vault)  # an unresolvable vault refuses here
    backfill = key_import.backfill_audit_logs(_confirmed_logs(audit_logs))
    if backfill["unknown_vaults"]:
        raise ValueError("--audit-log names no registered vault: "
                         + ", ".join(backfill["unknown_vaults"]))
    keys_report: dict[str, dict] = {
        kind: {"prior_source": "none", "verdict": "none", "imported": False,
               "required": "yes" if kind == "signing" else "unknown",
               "path": str(ks.key_path(kind))}
        for kind in ks.FILE_NAMES}
    priors, readable = _collect_priors(keys_report)
    encrypted = [m for m in manifests if _is_encrypted(m, manifest_encrypted)]
    row = keys_report["encryption"]
    if encrypted or any(p[3] for p in priors["encryption"]):
        row["required"] = "yes"
    elif manifests:
        row["required"] = "no"
    if readable:
        for kind in ("signing", "encryption"):
            _import(kind, priors[kind], own_log, keys_report[kind])
            failed = keys_report[kind].get("error") or keys_report[kind]["verdict"] == "mismatch"
            if kind == "signing" and failed:
                break  # no further write when the signing key is not the verified one
    from ..doctor.keystore import plists_with_key

    plists = [str(path) for path, _vault in plists_with_key()]
    signing = keys_report["signing"]
    if plists and signing["prior_source"] == "none" and signing.get("error"):
        signing["error"] += "; a LaunchAgent plist may hold it"
    archives = _archive_checks(manifests)
    passed = bool(archives) and all(a["result"] == "pass" for a in archives)
    if row["verdict"] == "none" and passed:
        row["verdict"] = "archive-proof"
    for entry in keys_report.values():
        checked = (entry["verdict"] in ("match", "archive-proof") and not entry.get("error")
                   and entry["required"] == "yes")  # ADR-0017: unknown stays NEVER CHECKED
        entry["acceptance"] = "checked" if checked else "NEVER CHECKED"
    ok = (readable and all(a["result"] == "pass" for a in archives)
          and not any(e.get("error") or e["verdict"] == "mismatch" for e in keys_report.values()))
    return {"ok": ok, "key_folder": str(ks.key_dir()), "keys": keys_report,
            "archives": archives, "retired_audit_logs": backfill["retired"],
            "plists_with_key": plists,
            "order": list(ORDER)}


def _is_encrypted(manifest: str, read) -> bool:
    try:
        return read(manifest)
    except ValueError:
        return True  # unreadable: required, and its archive check fails


def _render_status(res: dict[str, Any]) -> str:
    lines = [f"key folder: {res['key_folder']} (OS backup: {res['os_backup']})"]
    for kind in ("signing", "encryption"):
        row = res[kind]
        lines.append(
            f"{kind}: source={row['source']} required={row['required']} legacy={row['legacy']}")
        lines.append(
            f"  file: present={row['file']['present']} valid={row['valid']} "
            f"owner_only={row['owner_only']} fingerprint={row['fingerprint']}")
    for log in res["audit_logs"]:
        prior = " (prior)" if log["prior"] else ""
        lines.append(f"audit log{prior}: {log['state']}: {log['path']} [{log['vault']}]")
    return "\n".join(lines)


def _render_migrate(res: dict[str, Any]) -> str:
    lines = [f"keystore migrate: {'ok' if res['ok'] else 'NOT OK — reload nothing'}"]
    for kind, row in res["keys"].items():
        lines.append(
            f"{kind}: prior source={row['prior_source']} verdict={row['verdict']} "
            f"required={row['required']} acceptance: {row['acceptance']}")
        if row.get("error"):
            lines.append(f"  {row['error']}")
    lines += [f"plist carries BRAIN_AUDIT_KEY_PEM: {p} (not read). If that is your key, export "
              "it in this shell yourself, run migrate again, then re-run the install."
              for p in res["plists_with_key"]]
    lines += [f"archive {a['result']}: {a['archive']} ({a['manifest']})" for a in res["archives"]]
    lines += [f"retired audit log: {p}" for p in res["retired_audit_logs"]]
    return "\n".join([*lines, "", "Migration order (ADR-0017 §5):", *res["order"]])


def _run_keystore(args, ctx) -> int:
    from .._support.keystore_status import status as read_status

    status = args.keystore_cmd == "status"
    try:
        res = (read_status(args.manifest) if status
               else migrate(args.vault, args.manifest, args.audit_log))
    except Exception as exc:  # noqa: BLE001 — a refusal, never a traceback
        failure = {"ok": False, "error": type(exc).__name__, "detail": str(exc)}
        _emit(failure if args.json else None, args.json, f"keystore refused: {exc}")
        return 1
    render = _render_status if status else _render_migrate
    _emit(res if args.json else None, args.json, None if args.json else render(res))
    return 0 if status or res["ok"] else 1


_HANDLERS = {"keystore": _run_keystore}

COMMANDS = tuple(_HANDLERS)


def run(args, ctx) -> int:
    return _HANDLERS[args.cmd](args, ctx)
