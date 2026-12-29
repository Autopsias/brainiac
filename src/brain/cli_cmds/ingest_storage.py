"""Execute signed-ingest commands."""

from __future__ import annotations

import sys
from pathlib import Path

from .. import classification as cls
from . import _common as shared

_emit = shared._emit
_filter_dicts = shared._filter_dicts


def _index_duplicate_rows_and_floors(core, existing_id: str, rel: str):
    """Read protected index rows and persisted floors for ``existing_id``."""
    from ..index_stages.sync import load_classification_floors

    index = getattr(core, "index", None)
    conn = getattr(index, "conn", None) if index is not None else None
    if conn is None or not callable(getattr(conn, "execute", None)):
        return None
    try:
        rows = conn.execute(
            "SELECT classification, path, content_hash FROM notes WHERE id=?",
            (existing_id,),
        ).fetchall()
        floor_by_id, floor_by_path = load_classification_floors(conn)
    except Exception:  # noqa: BLE001 — fail closed on index lookup failure
        return None
    floors = [t for t in (floor_by_id.get(existing_id), floor_by_path.get(rel)) if t]
    return rows, floors


def _disk_duplicate_state(vault, rel: str) -> tuple[str, str] | None:
    """Return ``(declared_tier, content_sha256)`` for ``rel`` on disk, or None."""
    from pathlib import Path

    from .. import frontmatter as fm
    from .._support.containment import contained_in
    from ..notes import sha256_text

    vpath = Path(vault)
    target = vpath / rel
    if not contained_in(target, vpath / "raw") or not target.is_file():
        return None
    try:
        text = target.read_text(encoding="utf-8")
        meta, _ = fm.parse_text(text)
    except (OSError, UnicodeDecodeError):
        return None
    raw_tier = meta.get("classification")
    if not isinstance(raw_tier, str) or raw_tier.strip() not in cls.RANK:
        return None
    return raw_tier.strip(), sha256_text(text)


def _protected_existing_classification(
    core, existing_id: str, *, claimed_tier: str | None = None,
) -> str:
    """Resolve a duplicate note's classification through the protected index.

    Fails closed to ``DEFAULT_DENY_TIER`` (MNPI) on unresolved lookup, path
    mismatch, unaudited raw-file edit/drift, or tier mismatch."""
    from ..index_stages.sync import _chain_key, _strictest_tier

    if not existing_id or not getattr(core, "vault", None):
        return cls.DEFAULT_DENY_TIER
    rel = f"raw/{existing_id}.md"
    loaded = _index_duplicate_rows_and_floors(core, existing_id, rel)
    if loaded is None:
        return cls.DEFAULT_DENY_TIER
    rows, floors = loaded
    if not rows:
        return cls.DEFAULT_DENY_TIER
    if any(_chain_key(str(r[1] or ""), core.vault) != rel for r in rows):
        return cls.DEFAULT_DENY_TIER
    idx_tier = _strictest_tier([*(r[0] for r in rows), *floors])
    if idx_tier is None:
        return cls.DEFAULT_DENY_TIER
    disk = _disk_duplicate_state(core.vault, rel)
    if disk is None:
        return cls.DEFAULT_DENY_TIER
    disk_tier, disk_digest = disk
    if cls.normalize(disk_tier) != idx_tier:
        return cls.DEFAULT_DENY_TIER
    if any(not str(r[2] or "") or str(r[2]) != disk_digest for r in rows):
        return cls.DEFAULT_DENY_TIER
    if claimed_tier is not None and cls.normalize(claimed_tier) != idx_tier:
        return cls.DEFAULT_DENY_TIER
    return idx_tier


def _provider_limits_from_args(args) -> dict[str, int] | None:
    mapping = {
        "max_file_bytes": getattr(args, "provider_max_bytes", None),
        "max_decompressed_bytes": getattr(args, "provider_max_decompressed_bytes", None),
        "max_batch_items": getattr(args, "provider_max_batch_items", None),
        "max_batch_bytes": getattr(args, "provider_max_batch_bytes", None),
    }
    present = {k: v for k, v in mapping.items() if v is not None}
    return present or None


def _redact_inaccessible_receipt_ids(res: dict, vault: Path, principal, core) -> None:
    """Remove any receipt identifier the caller's principal is not authorized to read,
    and the level and project in the path of a deliverable held above its cap."""
    from .. import classification as cls
    from ..ingest.receipt_store import is_receipt_accessible, normalize_principal

    for bucket in (
        "processed",
        "duplicates",
        "quarantined",
        "skipped",
        "renditions",
        "claimed",
        "rejected",
    ):
        items = res.get(bucket)
        if not isinstance(items, list):
            continue
        for entry in items:
            if isinstance(entry, dict) and "held" in entry:
                caller = normalize_principal(principal)
                level = entry["held"].split("/")[2]
                if caller is None or cls.rank(level) > cls.rank(caller["max_tier"]):
                    entry["held"] = "inbox/_held"
                    entry.pop("remedy", None)
            if isinstance(entry, dict) and "receipt_id" in entry:
                rid = entry.get("receipt_id")
                if not (rid and is_receipt_accessible(vault, str(rid), principal, core=core)):
                    entry.pop("receipt_id", None)
    if isinstance(res.get("staged_receipts"), list):
        res["staged_receipts"] = [
            rid
            for rid in res["staged_receipts"]
            if rid and is_receipt_accessible(vault, str(rid), principal, core=core)
        ]


def _run_ingest(args, ctx) -> int:
    if getattr(args, "intake_dir", None) is not None or getattr(args, "submit", None):
        return _run_local_intake(args, ctx)
    if (
        getattr(args, "receipt_id", None) is not None
        or getattr(args, "reconcile_receipts", False)
        or getattr(args, "expire_receipts", False)
    ):
        return _run_ingest_receipt_ops(args, ctx)
    core = ctx.core
    files_to_stage = list(getattr(args, "file", None) or [])
    provider_limits = _provider_limits_from_args(args)
    requested_tier = getattr(args, "max_tier", None) or cls.DEFAULT_MAX_TIER
    caller_max_tier = (
        cls.DEFAULT_MAX_TIER
        if cls.rank(requested_tier) > cls.rank(cls.DEFAULT_MAX_TIER)
        else requested_tier
    )
    caller_principal = None
    try:
        from ..ingest.receipts import default_host_principal

        caller_principal = default_host_principal(
            role=getattr(core, "role", None) or "host",
            max_tier=caller_max_tier,
            client_scope=getattr(args, "client_scope", "interactive"),
        )
        if files_to_stage and not args.dry_run:
            from ..deliverables import drop_lane
            from ..ingest.pipeline import run_ingest
            from ..ingest.receipts import stage_file_for_ingest

            core._require_host("ingest the drop zone")
            if caller_principal is None:
                raise PermissionError("caller identity unavailable")
            batch_state = {"items": 0, "bytes": 0}
            staged = [
                stage_file_for_ingest(
                    core.vault,
                    fpath,
                    principal=caller_principal,
                    destination=getattr(args, "destination", "inbox"),
                    operation="ingest_immediate",
                    provider_limits=provider_limits,
                    batch_state=batch_state,
                    core=core,
                )
                for fpath in files_to_stage
            ]
            res = run_ingest(
                core,
                dry_run=False,
                lane=drop_lane,
                principal=caller_principal,
                operation="ingest_immediate",
                provider_limits=provider_limits,
            )
            res["staged_receipts"] = [r["receipt_id"] for r in staged]
        else:
            res = core.ingest_dropzone(dry_run=args.dry_run)
    except Exception as exc:  # RoleError -> fail closed, zero side effects  # noqa: BLE001 — fail closed: prints the refusal and returns 3
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"ingest refused ({type(exc).__name__}): {exc}",
            args.json,
        )
        return 3
    # Egress (ADR-0003 Ruling 8): the report lists promoted note ids +
    # classifications, so it joins the content-returning surface — route
    # the processed list through the same gate as curate/integrity.
    if not args.dry_run and res.get("processed"):
        surfaced, egress_report = _filter_dicts(
            res["processed"],  # each entry already carries its real
            # promoted-note classification (pipeline.py)
            caller_max_tier,
        )
        res["processed"] = surfaced
        res["egress"] = egress_report
    # E4: "duplicates" carries `existing_id` (a real note id, possibly
    # above max tier) via `existing_id`/`classification` — C8 only routed
    # "processed" through the gate, leaving this sub-list to bypass it.
    if not args.dry_run and res.get("duplicates"):
        gated_dups = [
            {
                **entry,
                "classification": _protected_existing_classification(
                    core,
                    str(entry.get("existing_id") or ""),
                    claimed_tier=entry.get("classification"),
                ),
            }
            for entry in res["duplicates"]
        ]
        dup_surfaced, dup_egress = _filter_dicts(
            gated_dups, caller_max_tier
        )
        res["duplicates"] = dup_surfaced
        res["duplicates_egress"] = dup_egress
    if not args.dry_run:
        _redact_inaccessible_receipt_ids(res, core.vault, caller_principal, core)
    if args.json:
        _emit(res, True)
    else:
        _emit(
            None,
            False,
            f"ingest [dry_run={res['dry_run']}]: "
            f"processed={len(res.get('processed', []))} "
            f"quarantined={len(res.get('quarantined', []))} "
            f"duplicates={len(res.get('duplicates', []))} "
            f"skipped={len(res.get('skipped', []))}",
        )
    return 0


def _run_ingest_transcript(args, ctx) -> int:
    core = ctx.core
    try:
        res = core.ingest_transcript(
            args.path,
            origin=args.origin,
            language=args.language,
            document_date=args.document_date,
            classification=args.classification,
        )
    except Exception as exc:  # RoleError -> fail closed, zero side effects  # noqa: BLE001 — fail closed: prints the refusal and returns 3
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"ingest-transcript refused ({type(exc).__name__}): {exc}",
            args.json,
        )
        return 3
    # Egress (ADR-0003 Ruling 8, mirrors `ingest`): both fresh promotions and
    # duplicate reports carry real note ids (`id` or `existing_id`), so both
    # route through the single egress chokepoint before emission.
    max_tier = getattr(args, "max_tier", None) or cls.DEFAULT_MAX_TIER
    if res.get("ok") and res.get("duplicate") and res.get("existing_id"):
        existing_tier = _protected_existing_classification(
            core, str(res["existing_id"])
        )
        surfaced, egress_report = _filter_dicts(
            [{**res, "classification": existing_tier}], max_tier
        )
        res = (
            surfaced[0]
            if surfaced
            else {
                "ok": True,
                "duplicate": True,
                "withheld": True,
                "reason": "above max-tier",
            }
        )
        res["egress"] = egress_report
    elif res.get("ok") and not res.get("duplicate") and res.get("id"):
        surfaced, egress_report = _filter_dicts([res], max_tier)
        res = (
            surfaced[0] if surfaced else {"withheld": True, "reason": "above max-tier"}
        )
        res["egress"] = egress_report
    if args.json:
        _emit(res, True)
    else:
        if not res.get("ok"):
            _emit(None, False, f"ingest-transcript failed: {res.get('reason')}")
        elif res.get("withheld"):
            _emit(None, False, "ingest-transcript: withheld above max-tier")
        elif res.get("duplicate"):
            _emit(
                None,
                False,
                f"ingest-transcript: duplicate of raw/{res.get('existing_id')}.md"
                + (f", which is now held at {res.get('classification')}" if res.get("tier_conflict") else ""),
            )
        else:
            _emit(
                None,
                False,
                f"ingest-transcript: {res.get('note')} (origin={args.origin})",
            )
    return 0 if res.get("ok", True) else 3


def _read_stdin() -> str:
    """Bytes, not text stdin: Windows text stdin turns CRLF into LF, so the
    signed note would differ from the bytes piped in. Input that is not UTF-8
    is decoded as text stdin would decode it."""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is None:
        return sys.stdin.read()
    raw = buf.read()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode(sys.stdin.encoding or "utf-8", sys.stdin.errors or "strict")


def _run_write(args, ctx) -> int:
    core = ctx.core
    content = args.content if args.content is not None else _read_stdin()
    manifest_arg = getattr(args, "context_manifest", None)
    if getattr(args, "untrusted_author", False):
        # Signing attests that these are the bytes; it does not attest that the
        # author was trusted. Enforce sanitize + create-only / UPD-01 update
        # authorization + classification floors + context manifest under the
        # single writer lock.
        from ..drafts.drain import UntrustedAuthorRefusal
        from ..drafts.update import authorize_and_write_untrusted, load_context_manifest

        try:
            ctx_items = None
            max_ctx_tier = None
            if manifest_arg is not None:
                ctx_items, max_ctx_tier = load_context_manifest(Path(manifest_arg))
            res = authorize_and_write_untrusted(
                core,
                args.relpath,
                content,
                reason=args.reason,
                context_items=ctx_items,
                max_context_tier=max_ctx_tier,
            )
        except UntrustedAuthorRefusal as exc:
            _emit(
                {"error": "UntrustedAuthorRefusal", "detail": str(exc)}
                if args.json
                else f"write refused (untrusted author): {exc}",
                args.json,
            )
            return 3
        except Exception as exc:  # KeyUnavailable / WriterLockBusy / ValueError  # noqa: BLE001 — fail closed: prints the refusal and returns 3
            _emit(
                {"error": type(exc).__name__, "detail": str(exc)}
                if args.json
                else f"write refused ({type(exc).__name__}): {exc}",
                args.json,
            )
            return 3
        _emit(res if args.json else f"wrote {res['written']} (audited)", args.json)
        return 0
    if manifest_arg is not None:
        msg = "--context-manifest requires --untrusted-author"
        _emit({"error": "ValueError", "detail": msg} if args.json else f"write refused: {msg}", args.json)
        return 3
    try:
        res = core.write_note(args.relpath, content, reason=args.reason)
    except Exception as exc:  # KeyUnavailable / ValueError -> fail closed  # noqa: BLE001 — fail closed: prints the refusal and returns 3
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"write refused ({type(exc).__name__}): {exc}",
            args.json,
        )
        return 3
    _emit(res if args.json else f"wrote {res['written']} (audited)", args.json)
    return 0


def _run_audit_key(args, ctx) -> int:
    from .. import audit

    from ..auditing import key_import, keys as audit_keys
    from ..setup.workspaces import backfill_audit_logs

    try:
        backfill_audit_logs()
        with audit_keys.vault_context(args.vault):
            res = key_import.require_key_file(audit.provision_signing_key(),
                                              audit.resolve_signing_key,
                                              key_import.vault_audit_log(args.vault))
    except Exception as exc:  # KeyUnavailable -> report, don't traceback  # noqa: BLE001 — reports the audit key as unavailable and returns 1
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"audit key: unavailable ({exc})",
            args.json,
        )
        return 1
    _emit(
        res
        if args.json
        else f"audit key: {res['status']} ({res.get('source') or res.get('reason')})",
        args.json,
    )
    return 1 if res["status"] == "refused" else 0


def _run_audit_pubkey(args, ctx) -> int:
    core = ctx.core
    try:
        res = core.audit_pubkey()
    except Exception as exc:  # KeyUnavailable / RoleError -> report, no traceback  # noqa: BLE001 — reports the public key as unavailable and returns 1
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"audit public key: unavailable ({exc})",
            args.json,
        )
        return 1
    if getattr(args, "out", None):
        from pathlib import Path as _Path

        out = _Path(args.out)
        out.write_text(res["public_key_pem"], encoding="utf-8")
        _emit(
            res if args.json
            else f"wrote {out} (sha256 {res['sha256'][:16]}…)",
            args.json,
        )
        return 0
    _emit(
        res if args.json else res["public_key_pem"].rstrip("\n"),
        args.json,
    )
    return 0


def _run_vm_egress_tier(args, ctx) -> int:
    core = ctx.core
    try:
        res = core.set_vm_egress_tier(getattr(args, "tier", None))
    except Exception as exc:  # KeyUnavailable / RoleError / bad tier -> closed  # noqa: BLE001 — fail closed: prints the refusal and returns 3
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"vm-egress-tier refused ({type(exc).__name__}): {exc}",
            args.json,
        )
        return 3
    if res.get("removed"):
        _emit(res if args.json
              else f"removed signed VM ceiling — enforced cap is now {res['enforced']}"
                   f" ({res['provenance']})",
              args.json)
        return 0
    _emit(res if args.json
          else f"signed VM ceiling {res['tier']} (VM enforces {res['enforced']}, "
               f"{res['provenance']})",
          args.json)
    return 0


def _rerule_legacy_pins(args, ctx, res: dict) -> dict:
    """M-7 left a re-ruling queue with nothing able to write to it. This is the
    owner-driven writer; it reports first and only acts on --yes."""
    from brain.auditing import drift as audit_drift

    return audit_drift.rerule_legacy_pins(
        ctx.core.vault, res.get("content_drift") or [],
        apply=bool(getattr(args, "yes", False)),
    )


def _rerule_note(out: dict) -> str:
    n = len(out["paths"])
    if not n:
        return ("\nno disposition is refused for the legacy text-hash "
                "convention — nothing to re-rule")
    if not out["applied"]:
        listing = "".join(f"\n  {p}" for p in out["paths"])
        return (f"\n{n} standing ruling(s) refused ONLY for the legacy "
                f"text-hash convention. Each already matches the note's "
                f"current byte hash. Re-run with --yes to re-record them:"
                f"{listing}")
    return (f"\nre-ruled {out['written']} disposition(s) against the byte hash "
            f"they already matched; hashes unchanged, history kept")


def _verify_audit_text(args, res: dict) -> str:
    text = (
        f"audit chain: {res['status']} ({res['entries_checked']} entries, "
        f"{len(res['errors'])} errors)"
    )
    # A `tampered` verdict with a PROVEN benign cause says so. The verdict
    # itself is unchanged (exit code included) — this only stops the loudest
    # alarm the system owns from pointing at a Windows text-mode log with no
    # explanation and no way out (M-7 advisory, 2026-09-02).
    if res.get("diagnosis"):
        text += f"\n  NOT TAMPERING: {res['diagnosis']}"
    # INT-02: never let a signature-only pass read as a content all-clear.
    text += (
        f"\ncontent drift: {res.get('content_drift_count', 0)} note(s) changed "
        f"since signing, {res.get('content_drift_unexplained', 0)} unexplained"
    )
    if not args.check_content:
        text += " — run `brain verify-audit --check-content --json` for the list"
    elif res.get("content_drift"):
        for rec in res["content_drift"]:
            mark = rec.get("disposition") or "UNEXPLAINED"
            text += f"\n  {mark:<24} {rec['issue']:<14} {rec['path']}"
    return text


def _run_verify_audit(args, ctx) -> int:
    core = ctx.core
    pubkey = None
    if getattr(args, "pubkey", None):
        from pathlib import Path as _Path

        pubkey = _Path(args.pubkey).read_bytes()
    if getattr(args, "rerule_legacy_pins", False):
        args.check_content = True
    res = core.verify_audit(check_content=args.check_content, public_key_pem=pubkey)
    rerule = None
    if getattr(args, "rerule_legacy_pins", False):
        rerule = _rerule_legacy_pins(args, ctx, res)
        if rerule["written"]:
            # RE-MEASURE. The write replaced the dispositions this snapshot was
            # taken against, so `res` now describes a vault that no longer
            # exists. The exit code and the --json payload are what CI and
            # `brain doctor` read: without this the command exits 1 and reports
            # the unexplained count it had just cleared itself.
            res = core.verify_audit(check_content=True, public_key_pem=pubkey)
        # --json discards `text`, so the report has to travel in the payload.
        res["rerule"] = rerule
    text = _verify_audit_text(args, res)
    if rerule is not None:
        text += _rerule_note(rerule)
    # M-7 (2026-09-02): an EMPTY chain is not a pass. A vault whose audit log
    # was wiped and a vault that has never signed a note verify identically —
    # zero entries, zero errors — and returning 0 for both meant the wipe read
    # as an all-clear from every caller of this exit code. Only the operator
    # knows which vault this is, so they say so with --allow-empty.
    empty = res["status"] == "empty"
    if empty:
        text += ("\nno signed notes — the chain has no entries. On a brand-new "
                 "vault that is expected: pass --allow-empty. On a vault that "
                 "has signed notes before, the log is MISSING or was wiped.")
    _emit(res if args.json else text, args.json)
    if empty:
        return 0 if getattr(args, "allow_empty", False) else 1
    return 0 if res["status"] == "ok" else 1


def _run_anchor(args, ctx) -> int:
    core = ctx.core
    res = core.anchor_chain(args.anchor_dir)
    rec = res["record"]
    _emit(
        res
        if args.json
        else f"anchored head {rec['head'][:16]}… @ {rec['entry_count']} entries "
        f"-> {res['anchor_log']}",
        args.json,
    )
    return 0


def _run_verify_anchor(args, ctx) -> int:
    core = ctx.core
    res = core.verify_anchor(args.anchor_dir)
    _emit(
        res
        if args.json
        else f"anchor: {res['status']} ({res['checked']} records checked, "
        f"{len(res['divergences'])} divergences)",
        args.json,
    )
    return 0 if res["status"] in ("ok", "no-anchor") else 1


def _emit_backup_schedule_result(args, res: dict, _sched) -> None:
    if args.json:
        _emit(res, True)
        return
    if args.status:
        _emit(_backup_status_text(res), False)
    elif args.unschedule:
        _emit("scheduled backups are off" if res["unscheduled"] else "no backup was scheduled", False)
    elif getattr(args, "decline", False):
        _emit("encrypted backups declined for this vault (you will not be prompted again; "
              "enable any time with `brain backup --schedule --dest <folder> --keys-copied`)", False)
    elif getattr(args, "verify_restore", False):
        _emit(_restore_drill_text(res), False)
    else:
        fb = res.get("first_backup") or {}
        fb_line = (
            f"First encrypted backup verified (archive verification): "
            f"{fb.get('archive') or (fb.get('last_verified') or {}).get('archive')}. "
            "Run `brain backup --verify-restore` to complete a disposable restore drill."
            if fb.get("status") in ("ok", "already-current")
            else f"First backup status: {fb.get('status')} "
                 f"({fb.get('detail') or fb.get('history_status') or 'check `brain backup --status`'})."
        )
        _emit(_sched.explanation() + f"\nScheduled: a daily encrypted backup to {res['dest']}.\n" + fb_line, False)


def _run_backup_schedule(args, ctx) -> int:
    """--schedule / --status / --unschedule / --decline / --verify-restore."""
    from pathlib import Path as _Path

    from ..folds import backup as _sched
    from ..folds import backup_enrollment as _enroll

    core = ctx.core
    core.require_host("manage scheduled backups")
    vault = core.vault
    exit_code = 0
    try:
        if args.status:
            res = _sched.status(
                vault,
                verify=bool(getattr(args, "verify", False)),
                audit_log=core.audit.log_path if core.audit is not None else None,
            )
        elif args.unschedule:
            res = {"unscheduled": _sched.unschedule(vault)}
        elif getattr(args, "decline", False):
            res = _enroll.decline(vault)
        elif getattr(args, "verify_restore", False):
            res = _enroll.verify_restore_drill(
                core, vault,
                dest=_Path(args.dest) if args.dest else None,
                restore_dest=_Path(args.restore_dest) if getattr(args, "restore_dest", None) else None,
            )
            exit_code = 0 if res.get("ok") else 1
        else:
            if not args.dest:
                raise _sched.ConsentRequired("--schedule needs --dest <folder>")
            sched_data = _sched.consent(vault, args.dest, keys_copied=args.keys_copied,
                                        accept_same_device=args.accept_same_device)
            first = _enroll.run_first_backup(core, vault, sched_data)
            exit_code = 0 if first.get("status") in ("ok", "already-current") else 1
            res = {**sched_data, "first_backup": first,
                   "archive_verification": first.get("archive_verification"),
                   "last_verified": first.get("last_verified")}
    except Exception as exc:  # noqa: BLE001 — prints the refusal and returns 2/3
        _emit({"error": type(exc).__name__, "detail": str(exc)} if args.json
              else f"backup refused: {exc}", args.json)
        return 2 if isinstance(exc, _sched.ConsentRequired) else 3
    _emit_backup_schedule_result(args, res, _sched)
    return exit_code


def _restore_drill_text(res: dict) -> str:
    av = res["archive_verification"]
    cr = res["completed_restore"]
    skipped = av.get("corrupt_skipped") or []
    fb = (
        (
            f" (fell back past corrupt archive(s): {', '.join(skipped)})"
            if skipped else " (fell back to earlier recovery point)"
        )
        if av.get("fell_back") else ""
    )
    sample_state = "verified" if cr.get("sample_verified") else "NOT verified"
    audit_ok = bool(cr.get("audit_verified") and cr.get("audit_continues_checkpoint", True))
    audit_state = "signed history verified" if audit_ok else "history NOT verified"
    return "\n".join([
        f"archive verification (no files extracted): {'PASSED' if av.get('verified') else 'FAILED'} — {av['archive']}{fb}",
        f"completed restore (disposable destination, source vault unchanged={cr.get('source_vault_unchanged')}): "
        f"{'PASSED' if cr.get('verified') else 'FAILED'} — {cr['files_restored']} file(s), "
        f"sample {cr['sample_relpath']} {sample_state}, {cr['audit_chain_records']} record(s) ({audit_state})",
    ])


def _mb(n: int) -> str:
    return f"{n / (1 << 20):.1f} MB"


def _backup_point_lines(res: dict) -> list[str]:
    lines: list[str] = []
    point = res["last_verified"]
    if point:
        lines.append(f"last verified recovery point (archive verification): {point['created_iso']} — {point['notes']} "
                     f"notes, {point['files']} files, {point['audit_chain_records']} history "
                     f"records ({point['archive']})"
                     + (" — not re-checked now" if point.get("unchecked") else ""))
        if point.get("engine_version"):
            lines.append(f"restoring it needs Brainiac {point['engine_version']} or later: an "
                         "older engine (for example after an update rollback) cannot open it "
                         "and does not run scheduled backups")
    else:
        lines.append("last verified recovery point (archive verification): none yet")
    drill = res.get("last_restore_drill")
    if drill:
        drill_ok = bool(drill.get(
            "verified",
            drill.get("sample_verified") and drill.get("audit_verified")
            and drill.get("audit_continues_checkpoint", True)
            and drill.get("source_vault_unchanged", True),
        ))
        sample_state = "verified" if drill.get("sample_verified") else "NOT verified"
        lines.append(
            f"last completed restore drill (disposable destination): "
            f"{'PASSED' if drill_ok else 'FAILED'} at {drill['verified_at']} — "
            f"{drill['files_restored']} files, sample {drill['sample_relpath']} {sample_state} "
            f"({drill['archive']})"
        )
    else:
        lines.append("last completed restore drill: none yet (archive verification does not extract "
                     "files; run `brain backup --verify-restore` for a disposable restore drill)")
    return lines


def _backup_status_text(res: dict) -> str:
    if not res["scheduled"]:
        if res.get("ownership_error"):
            return f"scheduled backups: off ({res['ownership_error']})"
        enroll = (res.get("enrollment") or {}).get("state")
        if enroll == "declined":
            return ("scheduled backups: off (declined by owner; enable any time with "
                    "`brain backup --schedule --dest <folder> --keys-copied`)")
        return "scheduled backups: off (turn on with `brain backup --schedule --dest <folder> --keys-copied`, or decline with `brain backup --decline`)"
    sched, health = res["schedule"], res.get("health") or {}
    days = health.get("days_without_success")
    if health.get("stale"):
        lines = [f"scheduled backups: consented to {sched['dest']}, but NOT running: no "
                 f"successful backup for {days} days. Check that the backup disk is plugged "
                 "in and that the maintenance job runs (`brain doctor`)."]
    elif not health.get("last_success"):
        lines = [f"scheduled backups: consented, daily to {sched['dest']}; no backup has run "
                 "yet (the hourly maintenance job makes the first one)"]
    else:
        lines = [f"scheduled backups: running, daily to {sched['dest']}; last successful "
                 f"backup {health['last_success']} ({days} days ago)"]
    if not res["destination_present"]:
        reason = res.get("destination_reason") or "missing"
        detail = res.get("destination_detail") or "plug the backup disk in"
        lines.append(f"destination: MISSING ({reason}: {detail})")
    lines.extend(_backup_point_lines(res))
    if res.get("check_error"):
        lines.append(res["check_error"])
    cap = res.get("capacity")
    if cap and cap.get("low_capacity"):
        lines.append(f"low capacity warning: only {_mb(cap['free_bytes'])} free on the backup disk "
                     f"(below {_mb(cap['threshold_bytes'])} needed); Brainiac never deletes earlier copies")
    copies = res.get("copies")
    if copies:
        lines.append(f"copies on the disk: {copies['count']}, using {_mb(copies['bytes'])}. "
                     "Brainiac never deletes a backup: remove old copies yourself when the "
                     "disk fills (keep the last verified one)"
                     + (f"; {copies['unfinished']} unfinished backup .partial files can be deleted"
                        if copies["unfinished"] else ""))
    if sched.get("last_error"):
        lines.append(f"last problem: {sched['last_error']}")
    lines.append("not in the backup: " + "; ".join(res.get("not_included", [])))
    return "\n".join(lines)


def _run_backup(args, ctx) -> int:
    if (args.schedule or args.status or args.unschedule
            or getattr(args, "decline", False) or getattr(args, "verify_restore", False)):
        return _run_backup_schedule(args, ctx)
    core = ctx.core
    if not args.dest:
        _emit({"error": "UsageError", "detail": "--dest is required"} if args.json
              else "backup refused: --dest is required", args.json)
        return 2
    try:
        res = core.backup(args.dest, encrypt=not args.no_encrypt)
    except Exception as exc:  # EncryptionKeyUnavailable etc. -> fail closed  # noqa: BLE001 — fail closed: prints the refusal and returns 3
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"backup refused ({type(exc).__name__}): {exc}",
            args.json,
        )
        return 3
    _emit(
        res
        if args.json
        else f"backup ({'encrypted' if res['encrypted'] else 'PLAINTEXT'}) "
        f"{res['files']} files -> {res['archive']} "
        f"(sha256 {res['plaintext_sha256'][:16]}…)",
        args.json,
    )
    return 0


def _run_restore(args, ctx) -> int:
    core = ctx.core
    try:
        res = core.restore(args.archive, args.dest, audit_log=args.audit_log)
    except Exception as exc:  # noqa: BLE001 — prints the restore error and returns 3
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"restore failed ({type(exc).__name__}): {exc}",
            args.json,
        )
        return 3
    _emit(
        res
        if args.json
        else f"restored {res['files']} files -> {res['dest']} "
        f"(sha256 {res['plaintext_sha256'][:16]}…); "
        + (f"{res['audit_chain_records']} history records -> {res['audit_log']}"
           if res.get("audit_log") else "no audit history in this archive")
        + (f"\nsearch is NOT ready yet: {res['index_error']}" if res.get("index_error") else "")
        + "".join(f"\nnext: {step}" for step in res.get("next_steps", [])),
        args.json,
    )
    return 4 if res.get("index_error") else 0  # 4: notes restored, index still to build


def _run_local_intake(args, ctx) -> int:
    from .ingest_local_intake import run_local_intake

    return run_local_intake(
        args,
        ctx,
        protect_fn=_protected_existing_classification,
        provider_limits_fn=_provider_limits_from_args,
        redact_receipts_fn=_redact_inaccessible_receipt_ids,
    )


def _run_ingest_receipt_ops(args, ctx) -> int:
    from ..ingest.receipts import (
        default_host_principal,
        expire_receipts_and_temp,
        lookup_receipt_with_reconcile,
        reconcile_receipts,
    )

    core = ctx.core
    try:
        core._require_host("inspect ingest receipts")
    except Exception as exc:  # noqa: BLE001 — fail closed: prints refusal and returns 3
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"ingest refused ({type(exc).__name__}): {exc}",
            args.json,
        )
        return 3
    if getattr(args, "expire_receipts", False):
        res = expire_receipts_and_temp(core.vault, dry_run=getattr(args, "dry_run", False))
        _emit(
            res
            if args.json
            else f"receipts expired={res['expired_receipts']} temp_expired={res['expired_temp_files']}",
            args.json,
        )
        return 0
    if getattr(args, "reconcile_receipts", False) and not getattr(args, "receipt_id", None):
        res = reconcile_receipts(core)
        _emit(
            res
            if args.json
            else (
                f"reconciled checked={res['checked']} "
                f"signed={res['reconciled_signed']} indexed={res['promoted_indexed']}"
            ),
            args.json,
        )
        return 0
    principal = default_host_principal(
        role=getattr(core, "role", None) or "host",
        max_tier=getattr(args, "max_tier", None) or cls.DEFAULT_MAX_TIER,
        client_scope=getattr(args, "client_scope", "interactive"),
    )
    res = lookup_receipt_with_reconcile(core, getattr(args, "receipt_id", "") or "", principal)
    if args.json:
        _emit(res, True)
    elif res.get("found"):
        rec = res["receipt"]
        _emit(None, False, f"receipt {rec['receipt_id']}: status={rec['status']} origin={rec['safe_origin']}")
    else:
        _emit(None, False, f"receipt not found: {res['receipt_id']}")
    return 0 if res.get("found") else 1


_HANDLERS = {
    "ingest": _run_ingest,
    "ingest-transcript": _run_ingest_transcript,
    "write": _run_write,
    "audit-key": _run_audit_key,
    "audit-pubkey": _run_audit_pubkey,
    "vm-egress-tier": _run_vm_egress_tier,
    "verify-audit": _run_verify_audit,
    "anchor": _run_anchor,
    "verify-anchor": _run_verify_anchor,
    "backup": _run_backup,
    "restore": _run_restore,
}

COMMANDS = tuple(_HANDLERS)


def run(args, ctx) -> int:
    return _HANDLERS[args.cmd](args, ctx)
