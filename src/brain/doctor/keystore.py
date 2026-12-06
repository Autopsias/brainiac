"""Key-store findings as doctor rows (ADR-0017 §4.1, §4.11).

One WARN row per finding, each with the command that fixes it; an unusable key
file gates. A LaunchAgent is checked for the KEY NAME only, never its value.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from .._support import keystore as _ks
from .._support.key_support import brainiac_home
from .._support.keystore_status import PLIST_KEY as _PLIST_KEY, plists_with_key
from ._common import STALE, WARN, _row

_INSTALL = "brain keystore migrate && brain --vault '{vault}' init --full --apply"


def _record_file(finding: dict) -> Path:
    mark = hashlib.sha256(str(finding["key_folder"]).encode()).hexdigest()[:12]
    return brainiac_home() / "keystore-seen" / f"{finding['label']}--{mark}.json"


def _describe(f: dict) -> tuple[str, str]:
    """``(detail, fix command)`` for one finding."""
    kind = f["finding"]
    if kind == "second-key-folder":
        return (f"job {f['label']} used the key folder {f['key_folder']}; the records name "
                "more than one", "give every job the same BRAIN_APP_DATA_DIR, then "
                f"rm '{_record_file(f)}'")
    if kind == "non-file-source":
        return (f"job {f['label']} took the {f['kind']} key from {f['source']}, not the key "
                "file", "brain keystore migrate, remove that source from the job, then "
                f"rm '{_record_file(f)}'")
    if kind == "unusable-key-file":
        if f["kind"] == "record":
            return (f["path"], "remove the key-use record the detail names")
        return (f"the {f['kind']} key file {f['path']} is refused",
                "brain keystore status; then restore the file from your offline copy and "
                f"chmod 600 '{f['path']}'")
    if kind == "registry-row-without-audit-log":
        return (f"the workspace registry has no audit log for {f['vault']}",
                f"brain keystore migrate --audit-log '{f['vault']}=<path to audit_chain.jsonl>'")
    return (f"the {f['kind']} key was imported from {f['recorded']['service']}, the "
            "environment now names another entry",
            f"unset {_ks.LEGACY_PREFIX[f['kind']]}_SERVICE {_ks.LEGACY_PREFIX[f['kind']]}_ACCOUNT")


def _plist_rows() -> list[dict]:
    return [_row(f"Key store: plist {path.name}", WARN, f"{path} carries a {_PLIST_KEY} entry",
                 remediation=_INSTALL.format(vault=vault)) for path, vault in plists_with_key()]


def check_keystore() -> list[dict]:
    """No row when there is nothing to report."""
    try:
        findings = _ks.key_use_findings()
    except Exception as exc:  # noqa: BLE001 — never a silent skip
        return [_row("Key store", WARN, f"could not be checked: {exc}",
                     remediation="brain keystore status")]
    rows = []
    for finding in findings:
        detail, fix = _describe(finding)
        status = STALE if finding["finding"] == "unusable-key-file" else WARN
        rows.append(_row(f"Key store: {finding['finding']}", status, detail,
                         remediation=fix, raw=finding))
    return rows + _plist_rows()
