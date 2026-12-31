"""Audit maintenance methods for BrainCore."""
from __future__ import annotations

from ._shared import (
    Any,
    Path,
)
from .._support.core_protocols import CoreBound


class CoreAuditService(CoreBound):
    """Audit maintenance methods for BrainCore."""

    def verify_audit(
        self, *, check_content: bool = False, public_key_pem: bytes | None = None
    ) -> dict[str, Any]:
        # HOST-broker only on the default path: verify() derives the public key
        # from the resolved signing key, and the VM leg must never resolve a
        # key. With an EXPLICIT public key (VULN-3388, external verification)
        # no signing key is resolved at all — a third party verifies a
        # submitted log holding only the exported public half.
        self._host._require_host("verify the audit chain (resolves the signing key)")
        from .. import audit as _audit

        chain = self._host.audit
        assert chain is not None, "a host-role core always builds its audit chain"
        res = chain.verify(public_key_pem_bytes=public_key_pem)
        # INT-02: the content pass runs on the DEFAULT surface too. A
        # signature-only "ok" reads as a content all-clear while notes signed
        # weeks ago sit changed on disk — so the plain command always reports
        # the count, and `--check-content` only adds the per-note detail.
        summary = _audit.drift_summary(self._host.vault, chain)
        res["content_drift_count"] = summary["total"]
        res["content_drift_unexplained"] = summary["unexplained"]
        if check_content:
            res["content_drift"] = summary["records"]
        if summary["unexplained"] and res["status"] == "ok":
            # signatures fine, but a signed note's bytes changed on disk and
            # nothing has triaged it
            res["status"] = "content_drift"
        return res

    def audit_pubkey(self) -> dict[str, Any]:
        """Export the audit chain's PUBLIC key (VULN-3388, external pentest
        2026-08): the verifier half an external party holds to validate a
        submitted log — `verify-audit --pubkey` — without ever touching the
        private key. HOST-broker only (deriving it resolves the signing key).
        """
        import hashlib as _hashlib

        self._host._require_host("export the audit public key")
        from .. import audit as _audit

        pem = _audit.public_key_pem()
        return {
            "public_key_pem": pem.decode("utf-8"),
            "sha256": _hashlib.sha256(pem).hexdigest(),
        }

    def _sync_guard_facts(self) -> dict[str, Any]:
        """The VULN-3387 downgrade guard's inputs: the audit chain's last
        signed hash per path, and the owner's drift dispositions. Both are
        host-side facts the index layer cannot reach on its own. If either
        cannot be read the guard is returned inert (pre-guard behavior) —
        reconciliation must not stop over an unreadable chain, and the drift
        surfaces (verify-audit/doctor) still report independently."""
        audit = getattr(self._host, "audit", None)
        if audit is None:
            return {}
        try:
            signed_hashes = audit.latest_signed_hashes()
        except Exception:  # noqa: BLE001 — unreadable chain => guard inert
            return {}
        from ..auditing.drift import load_drift_dispositions

        return {"signed_hashes": signed_hashes,
                "dispositions": load_drift_dispositions(self._host.vault)}

    def drift_marker(self, path: str, facts: dict[str, Any] | None = None) -> str | None:
        """VULN-3387 inline marker (A-14): what a host reader is told about a
        hit whose CURRENT bytes are not the bytes the audit chain signed.

        ``"unexplained"`` when the file's bytes differ from the last hash the
        chain signed for that path and no owner disposition explains them;
        ``"explained"`` when a disposition does. ``None`` in every other case,
        and None is NOT an assurance: it also covers a path the chain never
        bound, the VM leg (no chain), an unreadable chain and an unreadable
        file. Negative-only by design — the read path mints no positive
        provenance claim (A-12, owner ruling 2026-09-04). The host index keeps
        serving the edited bytes; this only says so on the hit itself instead
        of leaving it to `doctor`/`verify-audit`. ``facts`` is one
        `_drift_marker_facts` result, shared by the hits of one answer.
        """
        if facts is None:
            facts = self._host._drift_marker_facts()
        signed_hashes = facts.get("signed_hashes") or {}
        if not signed_hashes:
            return None
        from ..auditing.drift import match_disposition
        from ..index_stages.sync import _chain_key
        from ..notes import sha256_file

        fp = Path(path)
        if not fp.is_absolute():
            fp = Path(self._host.vault) / fp
        rel = _chain_key(str(fp), Path(self._host.vault))
        signed = signed_hashes.get(rel)
        if signed is None:
            return None
        try:
            actual = sha256_file(fp)
        except OSError:
            return None
        if actual == signed:
            return None
        record = {"path": rel, "issue": "content_drift", "actual_sha256": actual}
        if match_disposition(record, facts.get("dispositions") or {}):
            return "explained"
        return "unexplained"

    def _drift_marker_facts(self) -> dict[str, Any]:
        """`_sync_guard_facts`, cached per core and re-read when the chain or
        the disposition file changes on disk (stat key). The MCP broker is a
        long-lived process: an uncached read re-parses the whole chain per
        hit; a stale cache would call a note signed a minute ago drifted."""
        audit = getattr(self._host, "audit", None)
        if audit is None:
            return {}
        from ..auditing.drift import drift_dispositions_path

        key = []
        for f in (Path(audit.log_path), drift_dispositions_path(Path(self._host.vault))):
            try:
                st = f.stat()
                key.append((st.st_mtime_ns, st.st_size))
            except OSError:
                key.append(None)
        cached = getattr(self._host, "_drift_facts_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        facts = self._host._sync_guard_facts()
        self._host._drift_facts_cache = (key, facts)
        return facts

    def set_vm_egress_tier(self, tier: str | None) -> dict[str, Any]:
        """Set (or with ``None``, remove) the HOST-SIGNED VM egress ceiling
        (VULN-3386). This is the one sanctioned way to raise what a role=vm
        session may read: it signs tier+vault_id with the audit key, so the
        session — which can write everything on the mount, including this
        file — cannot forge or alter it. HOST-broker only; fails closed when
        no signing key resolves."""
        from ..security.vm_ceiling import remove_signed, resolved_ceiling, write_signed

        self._host._require_host("set the VM egress ceiling (signs it)")
        if tier is None:
            removed = remove_signed(self._host.vault)
            enforced, provenance = resolved_ceiling(self._host.vault)
            return {"removed": removed, "enforced": enforced,
                    "provenance": provenance}
        payload = write_signed(self._host.vault, tier)
        enforced, provenance = resolved_ceiling(self._host.vault)
        return {"tier": payload["tier"], "enforced": enforced,
                "provenance": provenance}
    def anchor_chain(self, anchor_dir: str | Path) -> dict[str, Any]:
        """Publish the signed chain head to an OFF-HOST append-only store."""
        self._host._require_host("anchor the audit chain off-host")
        from ..security import anchor as _anchor

        assert self._host.audit is not None  # _require_host: host cores carry a chain
        return _anchor.anchor(self._host.audit.log_path, Path(anchor_dir))
    def verify_anchor(self, anchor_dir: str | Path) -> dict[str, Any]:
        """Verify the live chain against the off-host anchor (detect rewrite)."""
        self._host._require_host("verify the off-host anchor")
        from ..security import anchor as _anchor

        assert self._host.audit is not None
        return _anchor.verify_against_anchor(self._host.audit.log_path, Path(anchor_dir))
    def backup(self, dest_dir: str | Path, *, encrypt: bool = True) -> dict[str, Any]:
        """Create an encrypted off-device backup of the Markdown truth."""
        self._host._require_host("create an off-device backup")
        from ..runtime import backup as _backup

        from functools import partial

        from ..lock import vault_writer_lock

        assert self._host.audit is not None  # _require_host: host cores carry a chain
        # The caller may run a non-default log (core/__init__.py), so pass the live one.
        # The writer lock makes notes and history one moment, as the scheduled path does.
        return _backup.create_backup(
            self._host.vault, Path(dest_dir), encrypt=encrypt,
            audit_log=self._host.audit.log_path,
            snapshot_lock=partial(vault_writer_lock, self._host.vault, verb="backup")).to_dict()
    def restore(self, archive: str | Path, dest_dir: str | Path, *,
                audit_log: str | Path | None = None) -> dict[str, Any]:
        """Restore (and decrypt) a backup archive into the empty folder ``dest_dir``.

        The archived audit chain goes to ``audit_log`` (default: the new vault's
        own log). Refuses anything that would share this vault's log or index."""
        self._host._require_host("restore a backup")
        from .. import audit as _audit_mod
        from ..runtime import backup as _backup

        assert self._host.audit is not None
        log = Path(audit_log) if audit_log else None
        # Resolve signing key without silently importing legacy OS keychain creds.
        # Archives with signed history require it; legacy archives without history do not.
        pub_pem: bytes | None = None
        key_error: Exception | None = None
        try:
            pub_pem = _audit_mod.public_key_pem(allow_legacy_import=False)
        except Exception as exc:  # noqa: BLE001 — raised below if the archive carries signed history
            key_error = exc
        try:
            res = _backup.restore_backup(
                Path(archive), Path(dest_dir), audit_log=log,
                source_vault=Path(self._host.vault), source_audit_log=self._host.audit.log_path,
                source_index=self._host.index.db_path, public_key_pem=pub_pem)
        except _backup.SigningKeyRequired as exc:
            raise _backup.SigningKeyRequired(f"{exc} ({key_error})") from key_error
        restored_dest = Path(res["dest"])
        res["next_steps"] = [
            f"to use the restored folder as your notes folder, point Brainiac at {restored_dest} "
            f"(`brain --vault {restored_dest} status`)",
            "scheduled backups are OFF for the restored folder; turn them on with "
            f"`brain --vault {restored_dest} backup --schedule --dest <folder> --keys-copied`; "
            "the earlier copies on that disk stay visible to it"]
        # Index the restored vault so search and dossier answer at once. The files
        # are already safe, so a failed index build is reported, never raised.
        try:
            from .. import config

            # the restored vault mints a fresh id; re-check it cannot open the live index
            if _backup._same_path(config.index_path(restored_dest), self._host.index.db_path):
                raise ValueError("the restored vault would share the active vault's index")
            restored = self._host.open_host(vault=restored_dest, audit_log=log)
            if res.get("restored_from"):  # the earlier copies stay this folder's copies
                _backup.write_lineage(restored_dest, res["restored_from"])
            if res.get("audit_log") and restored.audit is not None:
                res["audit_log"] = str(restored.audit.log_path)  # after the vault-id move
            built = restored.rebuild()
            res["index"] = {k: v for k, v in built.items() if isinstance(v, (int, str, bool))}
        except Exception as exc:  # noqa: BLE001 — the restore itself succeeded; say how to finish
            res["index_error"] = (f"{type(exc).__name__}: {exc}; run "
                                  f"`brain --vault {restored_dest} sync` to build the index")
        return res
