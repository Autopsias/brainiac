"""CLI handler for ``brain ingest --intake-dir/--submit`` (extracted from ingest_storage)."""
from __future__ import annotations

from .. import classification as cls
from ._common import _emit, _filter_dicts


def _local_intake_mode_error(args) -> tuple[str, str] | None:
    if getattr(args, "dry_run", False):
        return (
            "dry_run_unsupported",
            "local intake does not support --dry-run; use --stage-only or omit --dry-run",
        )
    if (
        getattr(args, "receipt_id", None) is not None
        or getattr(args, "reconcile_receipts", False)
        or getattr(args, "expire_receipts", False)
        or bool(getattr(args, "file", None))
    ):
        return (
            "conflicting_mode",
            "cannot combine --intake-dir/--submit with --file, --receipt, --reconcile-receipts, or --expire-receipts",
        )
    return None


def _apply_intake_egress_filters(res: dict, core, caller_max_tier: str, *, protect_fn) -> None:
    if res.get("processed"):
        surfaced, egress_report = _filter_dicts(res["processed"], caller_max_tier)
        res["processed"] = surfaced
        res["egress"] = egress_report
    if res.get("duplicates"):
        gated_dups = [
            {
                **entry,
                "classification": protect_fn(
                    core,
                    str(entry.get("existing_id") or ""),
                    claimed_tier=entry.get("classification"),
                ),
            }
            for entry in res["duplicates"]
        ]
        dup_surfaced, dup_egress = _filter_dicts(gated_dups, caller_max_tier)
        res["duplicates"] = dup_surfaced
        res["duplicates_egress"] = dup_egress


def run_local_intake(
    args,
    ctx,
    *,
    protect_fn,
    provider_limits_fn,
    redact_receipts_fn,
) -> int:
    import os

    from ..ingest import local_intake
    from ..ingest.receipts import default_host_principal
    from ..setup import sweepdirs

    if mode_err := _local_intake_mode_error(args):
        reason, detail = mode_err
        _emit(
            {"error": "IntakeError", "reason": reason, "detail": detail}
            if args.json
            else f"local intake refused ({reason}): {detail}",
            args.json,
        )
        return 3

    intake_dir = getattr(args, "intake_dir", None) or os.environ.get(sweepdirs.LOCAL_INTAKE_ENV)
    if not intake_dir:
        _emit(
            {"error": "IntakeError", "reason": "missing_intake_dir",
             "detail": "pass --intake-dir or set $BRAIN_LOCAL_INTAKE_DIR"}
            if args.json
            else "ingest refused: pass --intake-dir or set $BRAIN_LOCAL_INTAKE_DIR",
            args.json,
        )
        return 3
    submits = list(getattr(args, "submit", None) or [])
    allowed_roots = list(getattr(args, "allowed_roots", None) or []) or None
    vault = getattr(ctx.core, "vault", None) if ctx.core is not None else ctx.config.vault_root(
        getattr(args, "vault", None), allow_missing=True,
    )
    staged_copies: list[dict] = []
    trans_by_file: dict[str, dict] = {}
    try:
        for idx, src in enumerate(submits):
            tname = getattr(args, "target_name", None) if len(submits) == 1 and idx == 0 else None
            copied = local_intake.copy_selected_to_intake(
                src,
                intake_dir,
                vault=vault,
                allowed_roots=allowed_roots,
                target_name=tname,
                transformation=getattr(args, "transformation", None),
                original_sha256=getattr(args, "original_sha256", None),
                expected_sha256=getattr(args, "expected_sha256", None),
                role=ctx.role,
            )
            staged_copies.append(copied)
            if copied.get("transformed") or copied.get("transformation") or copied.get("original_sha256"):
                trans_by_file[copied["intake_file"]] = {
                    "transformed": copied["transformed"],
                    "transformation": copied["transformation"],
                    "original_sha256": copied["original_sha256"],
                }
        if getattr(args, "stage_only", False):
            out = {"staged": staged_copies, "intake_dir": str(intake_dir), "role": ctx.role}
            _emit(out if args.json else f"staged {len(staged_copies)} file(s) in {intake_dir}", args.json)
            return 0
        core = ctx.core
        if core is None:
            raise PermissionError("host core unavailable for intake claim")
        requested_tier = getattr(args, "max_tier", None) or cls.DEFAULT_MAX_TIER
        caller_max_tier = (
            cls.DEFAULT_MAX_TIER
            if cls.rank(requested_tier) > cls.rank(cls.DEFAULT_MAX_TIER)
            else requested_tier
        )
        principal = default_host_principal(
            role=getattr(core, "role", None) or "host",
            max_tier=caller_max_tier,
            client_scope=getattr(args, "client_scope", "interactive"),
        )
        from ..deliverables import drop_lane

        selected = [c["intake_file"] for c in staged_copies] if staged_copies else None
        res = local_intake.claim_and_ingest_intake(
            core,
            intake_dir,
            selected_files=selected,
            principal=principal,
            project=getattr(args, "project", None),
            lane=drop_lane,
            approve_original_email=not getattr(args, "no_approve_original_email", False),
            transformation_by_file=trans_by_file or None,
            provider_limits=provider_limits_fn(args),
            write_ack=getattr(args, "write_ack", False),
            sync_index=getattr(args, "sync_index", False),
        )
        if staged_copies:
            res["staged_copies"] = staged_copies
        _apply_intake_egress_filters(res, core, caller_max_tier, protect_fn=protect_fn)
        redact_receipts_fn(res, core.vault, principal, core)
    except local_intake.IntakeError as exc:
        payload = {"error": "IntakeError", "reason": exc.reason, "detail": exc.detail}
        if exc.manual_copy_instructions:
            payload["manual_copy_instructions"] = exc.manual_copy_instructions
        _emit(payload if args.json else f"local intake refused ({exc.reason}): {exc.detail}", args.json)
        return 3
    except Exception as exc:  # noqa: BLE001 — fail closed: prints refusal and returns 3
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if args.json
            else f"local intake refused ({type(exc).__name__}): {exc}",
            args.json,
        )
        return 3
    _emit(
        res
        if args.json
        else (
            f"local intake: claimed={len(res.get('claimed', []))} "
            f"rejected={len(res.get('rejected', []))} "
            f"processed={len(res.get('processed', []))} "
            f"quarantined={len(res.get('quarantined', []))}"
        ),
        args.json,
    )
    return 0
