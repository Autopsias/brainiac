"""Register signed-ingest commands."""

from __future__ import annotations

from .. import classification as cls


def _add_ingest(sub) -> None:
    sp = sub.add_parser(
        "ingest",
        help="host-broker: drain <vault>/inbox/ — extract to Markdown, archive originals immutably, commit through the signed write path (ING-01)",
    )
    sp.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would happen; no moves, no writes, no signing",
    )
    sp.add_argument(
        "--file",
        action="append",
        default=[],
        help="stage one or more authorized files with private host receipts before draining",
    )
    sp.add_argument(
        "--destination",
        default="inbox",
        help="relative ingest destination lane (default: inbox)",
    )
    sp.add_argument(
        "--receipt",
        default=None,
        dest="receipt_id",
        help="inspect one private opaque host ingest receipt (RECEIPT-01)",
    )
    sp.add_argument(
        "--reconcile-receipts",
        action="store_true",
        dest="reconcile_receipts",
        help="reconcile interrupted receipts against signed records and authorized index reads",
    )
    sp.add_argument(
        "--expire-receipts",
        action="store_true",
        dest="expire_receipts",
        help="expire temporary staging bytes and aged private receipts under retention rules",
    )
    sp.add_argument(
        "--client-scope",
        default="interactive",
        dest="client_scope",
        help="caller client scope bound into issued or inspected receipts (default: interactive)",
    )
    sp.add_argument(
        "--max-tier",
        default=None,
        dest="max_tier",
        choices=cls.TIERS,
        help="caller max classification tier for receipt access recheck",
    )
    sp.add_argument("--provider-max-bytes", type=int, default=None, dest="provider_max_bytes")
    sp.add_argument(
        "--provider-max-decompressed-bytes",
        type=int,
        default=None,
        dest="provider_max_decompressed_bytes",
    )
    sp.add_argument("--provider-max-batch-items", type=int, default=None, dest="provider_max_batch_items")
    sp.add_argument("--provider-max-batch-bytes", type=int, default=None, dest="provider_max_batch_bytes")
    sp.add_argument(
        "--intake-dir",
        default=None,
        dest="intake_dir",
        help="dedicated off-vault intake folder for explicit local file import (LOCAL-01)",
    )
    sp.add_argument(
        "--submit",
        action="append",
        default=[],
        dest="submit",
        help="explicitly copy one selected regular file into --intake-dir without touching the original",
    )
    sp.add_argument(
        "--stage-only",
        action="store_true",
        dest="stage_only",
        help="stage --submit copy into --intake-dir without draining (only VM-permitted form when authorized)",
    )
    sp.add_argument(
        "--allowed-root",
        action="append",
        default=[],
        dest="allowed_roots",
        help="authorized workspace or connector-downloads root for --submit",
    )
    sp.add_argument(
        "--project",
        default=None,
        dest="project",
        help="route generated documents through inbox/_deliverables/<project> with a project anchor",
    )
    sp.add_argument(
        "--target-name",
        default=None,
        dest="target_name",
        help="optional destination filename inside --intake-dir for a single --submit file",
    )
    sp.add_argument(
        "--transformation",
        default=None,
        dest="transformation",
        help="transformation label when submitting a converted or locally exported copy",
    )
    sp.add_argument(
        "--original-sha256",
        default=None,
        dest="original_sha256",
        help="original pre-transformation digest recorded as metadata (never replaces copied bytes' digest)",
    )
    sp.add_argument(
        "--expected-sha256",
        default=None,
        dest="expected_sha256",
        help="require the copied bytes' SHA-256 to match this digest (rejects mismatch)",
    )
    sp.add_argument(
        "--no-approve-original-email",
        action="store_true",
        dest="no_approve_original_email",
        help="refuse original .eml files unless explicitly approved",
    )
    sp.add_argument(
        "--write-ack",
        action="store_true",
        dest="write_ack",
        help="write an owner-scoped private receipt acknowledgment in <intake-dir>/.brain-acks/",
    )
    sp.add_argument(
        "--sync",
        action="store_true",
        dest="sync_index",
        help="sync the index and reconcile receipts after local intake ingestion",
    )
    sp.add_argument("--json", action="store_true")


def _add_ingest_transcript(sub) -> None:
    sp = sub.add_parser(
        "ingest-transcript",
        help="host-broker: promote one transcript .md into raw/ with explicit provenance (ING-04) — origin is a source audio/video path, or 'verbal'",
    )
    sp.add_argument("path", help="path to the transcript .md file")
    sp.add_argument(
        "--origin",
        required=True,
        help="source audio/video file path, or the literal string 'verbal'",
    )
    sp.add_argument(
        "--language",
        default=None,
        help="ISO 639-1 code (default: detected from filename)",
    )
    sp.add_argument(
        "--document-date",
        default=None,
        dest="document_date",
        help="when the underlying meeting/recording happened (optional): "
        "YYYY-MM-DD, or a full ISO datetime YYYY-MM-DDTHH:MM:SS. A datetime "
        "stamps document_date with the DATE and the time-of-day into a "
        "separate recorded_at field — document_date is a valid-time key the "
        "As Of view compares as a plain date",
    )
    sp.add_argument("--classification", choices=cls.TIERS, help="default: Internal")
    sp.add_argument("--json", action="store_true")


def _add_write(sub) -> None:
    sp = sub.add_parser(
        "write", help="host-broker: write a note (audited, fails closed)"
    )
    sp.add_argument("relpath")
    sp.add_argument("--content", default=None, help="content (default: read stdin)")
    sp.add_argument("--reason", default="")
    sp.add_argument(
        "--untrusted-author",
        action="store_true",
        help=(
            "the note text was written by an untrusted leg (a confined model "
            "session, a VM): apply the draft-drain's controls — safe id, no "
            "forged host-only provenance, trust marker — before signing"
        ),
    )
    sp.add_argument(
        "--context-manifest",
        default=None,
        help=(
            "path to a host JSON manifest of supplied context items to "
            "revalidate under the writer lock before signing (requires "
            "--untrusted-author)"
        ),
    )
    sp.add_argument("--json", action="store_true")


def _add_audit_key(sub) -> None:
    sp = sub.add_parser(
        "audit-key",
        help="host-broker: provision the audit signing key (create-if-absent, NEVER rotates)",
    )
    sp.add_argument("--json", action="store_true")


def _add_verify_audit(sub) -> None:
    sp = sub.add_parser("verify-audit", help="verify the Ed25519 audit chain")
    sp.add_argument(
        "--check-content",
        action="store_true",
        help="also flag notes whose current bytes differ from the last signed content hash (detects post-commit edits)",
    )
    sp.add_argument(
        "--pubkey",
        help="verify against this PUBLIC key PEM file instead of the resolved signing key — external verification that never touches the private key (VULN-3388)",
    )
    sp.add_argument(
        "--allow-empty",
        action="store_true",
        help="treat a chain with no entries as a pass (M-7: an empty chain is "
             "an ERROR by default — a wiped log and a brand-new vault look "
             "identical, and only the operator knows which one this is)",
    )
    sp.add_argument(
        "--rerule-legacy-pins",
        action="store_true",
        help="list the drift dispositions refused ONLY because they were "
             "recorded under the pre-2026-09-02 text-hash convention (M-7). "
             "Implies --check-content. Add --yes to re-record them against "
             "the byte hash they already match; without it this only reports.",
    )
    sp.add_argument(
        "--yes",
        action="store_true",
        help="with --rerule-legacy-pins, actually write the re-ruling. "
             "Re-ruling is an owner act: it re-accepts standing rulings, so "
             "it is never automatic and never runs from a fold.",
    )
    sp.add_argument("--json", action="store_true")


def _add_audit_pubkey(sub) -> None:
    sp = sub.add_parser(
        "audit-pubkey",
        help="host-broker: export the audit PUBLIC key for external log verification (VULN-3388)",
    )
    sp.add_argument(
        "--out",
        help="write the PEM to FILE instead of stdout (prints the sha256 fingerprint either way)",
    )
    sp.add_argument("--json", action="store_true")


def _add_vm_egress_tier(sub) -> None:
    sp = sub.add_parser(
        "vm-egress-tier",
        help="host-broker: set the HOST-SIGNED egress ceiling a role=vm session may not exceed (VULN-3386)",
    )
    sp.add_argument(
        "tier", nargs="?", default=None,
        help="tier to sign (Public|Internal|Confidential|Restricted|MNPI); omit to remove and fall back to Internal",
    )
    sp.add_argument("--json", action="store_true")


def _add_anchor(sub) -> None:
    sp = sub.add_parser(
        "anchor", help="publish the signed chain head OFF-HOST (host; SEC-03)"
    )
    sp.add_argument(
        "--anchor-dir", required=True, help="off-host append-only anchor dir"
    )
    sp.add_argument("--json", action="store_true")


def _add_verify_anchor(sub) -> None:
    sp = sub.add_parser(
        "verify-anchor",
        help="verify the live chain vs the off-host anchor (detect rewrite)",
    )
    sp.add_argument("--anchor-dir", required=True)
    sp.add_argument("--json", action="store_true")


def _add_backup(sub) -> None:
    sp = sub.add_parser(
        "backup",
        help="encrypted off-device backup of the Markdown truth (host; SEC-03)",
    )
    sp.add_argument("--dest", help="off-device destination dir")
    sp.add_argument(
        "--no-encrypt",
        action="store_true",
        help="write a PLAINTEXT archive (discouraged off-device; default encrypts)",
    )
    mode = sp.add_mutually_exclusive_group()
    mode.add_argument("--schedule", action="store_true",
                      help="turn on a daily backup to --dest, run by the maintenance job, and verify the first recovery point")
    mode.add_argument("--status", action="store_true",
                      help="show the schedule, enrollment state, capacity, and last verified recovery point")
    mode.add_argument("--unschedule", action="store_true", help="turn scheduled backups off")
    mode.add_argument("--decline", action="store_true",
                      help="decline encrypted backups for this vault without repeated prompts")
    mode.add_argument("--verify-restore", dest="verify_restore", action="store_true",
                      help="run a completed restore drill into a disposable folder without changing the source vault")
    sp.add_argument("--keys-copied", action="store_true",
                    help="with --schedule: you keep offline copies of both key files")
    sp.add_argument("--accept-same-device", action="store_true",
                    help="with --schedule: accept a destination on the same disk as the notes")
    sp.add_argument("--verify", action="store_true",
                    help="with --status: re-decrypt and re-verify the newest archive on disk (archive verification only)")
    sp.add_argument("--restore-dest", dest="restore_dest", default=None,
                    help="with --verify-restore: optional empty disposable folder (default: temporary folder cleaned up after drill)")
    sp.add_argument("--json", action="store_true")


def _add_restore(sub) -> None:
    sp = sub.add_parser("restore", help="restore (decrypt) a backup archive into an EMPTY folder (host)")
    sp.add_argument("--archive", required=True)
    sp.add_argument("--dest", required=True, help="restore destination dir (must be empty)")
    sp.add_argument("--audit-log", help="where the restored audit history goes "
                    "(default: the restored vault's own log)")
    sp.add_argument("--json", action="store_true")


def add_parser(sub) -> None:
    _add_ingest(sub)
    _add_ingest_transcript(sub)
    _add_write(sub)
    _add_audit_key(sub)
    _add_audit_pubkey(sub)
    _add_vm_egress_tier(sub)
    _add_verify_audit(sub)
    _add_anchor(sub)
    _add_verify_anchor(sub)
    _add_backup(sub)
    _add_restore(sub)
