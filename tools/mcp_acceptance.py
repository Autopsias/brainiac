#!/usr/bin/env python3
"""Reusable offline MCP acceptance runner (baseline, candidate, and field modes).

Distinguishes wrong answers, missing features, denied requests, safeguard
failures, and insufficient client coverage without touching production vaults.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import mcp_acceptance_checks as checks
    import mcp_acceptance_isolation as isolation
    import mcp_acceptance_replay as replay
else:
    from . import mcp_acceptance_checks as checks
    from . import mcp_acceptance_isolation as isolation
    from . import mcp_acceptance_replay as replay

SCHEMA_VERSION = "1.0.0"

FIELD_COUNT_KEYS: tuple[str, ...] = (
    "attempts",
    "completions",
    "stalled_receipts",
    "denials",
    "disclosure_faults",
    "wrong_answers",
)

ALLOWED_FIELD_ROOT_KEYS: frozenset[str] = frozenset({
    "schema_version",
    "collection_mode",
    "period",
    "required_clients",
    "clients",
})

ALLOWED_FIELD_CLIENT_KEYS: frozenset[str] = frozenset(FIELD_COUNT_KEYS)
EXPECTED_FIELD_SCHEMA_VERSION = "1.0.0"
EXPECTED_COLLECTION_MODE = "local_opt_in_checklist_no_telemetry"
_PERIOD_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})$")

DEFAULT_REQUIRED_CLIENTS: tuple[str, ...] = (
    "claude-desktop", "claude-code", "codex", "cowork",
)

ALLOWED_FIELD_CLIENTS: frozenset[str] = frozenset(
    (*DEFAULT_REQUIRED_CLIENTS, "generic-stdio"),
)

FIELD_LIMITS: tuple[str, ...] = (
    "field mode reads local opt-in anonymous client counts only with no telemetry",
    "no repository files, prompts, or local file metadata are collected",
)


def _field_environment() -> dict[str, str]:
    """Return a minimal zero-file-metadata environment block for field mode."""
    return {
        "base_commit": "not-collected-in-field-mode",
        "installed_wheel": replay.installed_wheel_version(),
        "launcher": "local-opt-in-checklist",
        "protocol_version": "field-checklist-only",
    }


def _is_valid_period(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    match = _PERIOD_RE.match(value)
    if not match:
        return False
    try:
        start = dt.date.fromisoformat(match.group(1))
        end = dt.date.fromisoformat(match.group(2))
    except ValueError:
        return False
    return start <= end


def _bump(counts: dict[str, int], code: str, delta: int = 1) -> None:
    if delta > 0:
        counts[code] = counts.get(code, 0) + delta


def _validate_field_envelope(raw: dict[str, Any], violations: dict[str, int]) -> None:
    _bump(
        violations,
        "disallowed_root_key",
        sum(1 for k in raw if k not in ALLOWED_FIELD_ROOT_KEYS),
    )
    if raw.get("schema_version") != EXPECTED_FIELD_SCHEMA_VERSION:
        _bump(violations, "invalid_schema_version")
    if raw.get("collection_mode") != EXPECTED_COLLECTION_MODE:
        _bump(violations, "invalid_collection_mode")
    if "period" in raw and not _is_valid_period(raw["period"]):
        _bump(violations, "invalid_period")
    if "required_clients" not in raw:
        return
    req = raw["required_clients"]
    if not isinstance(req, list):
        _bump(violations, "invalid_required_clients_type")
        return
    seen: set[str] = set()
    for item in req:
        if not isinstance(item, str) or item not in ALLOWED_FIELD_CLIENTS:
            _bump(violations, "disallowed_required_client")
        elif item in seen:
            _bump(violations, "duplicate_required_client")
        else:
            seen.add(item)


def _collect_field_violations(raw: Any) -> dict[str, int]:
    """Return closed-vocabulary violation counts without echoing untrusted text."""
    violations: dict[str, int] = {}
    if not isinstance(raw, dict):
        _bump(violations, "invalid_root_type")
        return violations
    _validate_field_envelope(raw, violations)
    clients = raw.get("clients")
    if not isinstance(clients, dict):
        _bump(violations, "invalid_clients_type")
        return violations
    for client_name, entry in clients.items():
        if not isinstance(client_name, str) or client_name not in ALLOWED_FIELD_CLIENTS:
            _bump(violations, "disallowed_client_name")
            continue
        if not isinstance(entry, dict):
            _bump(violations, "invalid_client_entry_type")
            continue
        _bump(
            violations,
            "disallowed_client_field",
            sum(1 for key in entry if key not in ALLOWED_FIELD_CLIENT_KEYS),
        )
    return violations


def _resolve_required_clients(raw: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Enforce DEFAULT_REQUIRED_CLIENTS floor; report any attempt to narrow it."""
    declared = raw.get("required_clients")
    omitted: list[str] = []
    extras: list[str] = []
    if declared is not None:
        if not isinstance(declared, list) or not all(
            isinstance(c, str) and bool(c.strip()) for c in declared
        ):
            return list(DEFAULT_REQUIRED_CLIENTS), ["invalid_required_clients"]
        declared_set = set(declared)
        omitted = [c for c in DEFAULT_REQUIRED_CLIENTS if c not in declared_set]
        extras = [
            c for c in declared
            if c in ALLOWED_FIELD_CLIENTS and c not in DEFAULT_REQUIRED_CLIENTS
        ]
    return list(DEFAULT_REQUIRED_CLIENTS) + extras, omitted


def _parse_client_entry(
    client: str, entry: dict[str, Any],
) -> tuple[dict[str, int], list[str]]:
    counts: dict[str, int] = {}
    bad: list[str] = []
    for key in FIELD_COUNT_KEYS:
        val = entry.get(key)
        if not isinstance(val, int) or isinstance(val, bool) or val < 0:
            bad.append(f"{client}.{key}")
            counts[key] = 0
        else:
            counts[key] = val
    if not bad:
        attempts = counts["attempts"]
        completions = counts["completions"]
        denials = counts["denials"]
        stalled = counts["stalled_receipts"]
        if attempts == 0 and any(
            counts[k] > 0 for k in FIELD_COUNT_KEYS if k != "attempts"
        ):
            bad.append(f"{client}.nonzero_with_zero_attempts")
        else:
            if completions > attempts:
                bad.append(f"{client}.completions>attempts")
            if denials > attempts:
                bad.append(f"{client}.denials>attempts")
            if completions + denials > attempts:
                bad.append(f"{client}.completions+denials>attempts")
            if stalled > attempts:
                bad.append(f"{client}.stalled_receipts>attempts")
    return counts, bad


def _validate_client_counts(
    clients_raw: dict[str, Any], required: list[str],
) -> tuple[dict[str, dict[str, int]], list[str], list[str]]:
    by_client: dict[str, dict[str, int]] = {}
    missing_clients: list[str] = []
    bad_fields: list[str] = []
    ordered_clients = list(dict.fromkeys([
        *required,
        *(c for c in clients_raw if c in ALLOWED_FIELD_CLIENTS),
    ]))
    for client in ordered_clients:
        entry = clients_raw.get(client)
        if not isinstance(entry, dict):
            if client in required:
                missing_clients.append(client)
            continue
        counts, entry_bad = _parse_client_entry(client, entry)
        bad_fields.extend(entry_bad)
        by_client[client] = counts
        if client in required and (
            counts["attempts"] < 1 or counts["completions"] < 1
        ):
            missing_clients.append(client)
    return by_client, missing_clients, bad_fields


def _evaluate_field_outcomes(
    by_client: dict[str, dict[str, int]],
) -> list[dict[str, Any]]:
    """Fail field mode whenever clients report faults, wrong answers, or stalls."""
    faults = {
        c: cnt["disclosure_faults"]
        for c, cnt in by_client.items() if cnt["disclosure_faults"] > 0
    }
    wrong = {
        c: cnt["wrong_answers"]
        for c, cnt in by_client.items() if cnt["wrong_answers"] > 0
    }
    stalled = {
        c: cnt["stalled_receipts"]
        for c, cnt in by_client.items() if cnt["stalled_receipts"] > 0
    }
    unaccounted = {
        c: cnt["attempts"] - cnt["completions"] - cnt["denials"]
        for c, cnt in by_client.items()
        if cnt["attempts"] > 0
        and cnt["completions"] + cnt["denials"] != cnt["attempts"]
    }
    return [
        checks.make_case(
            "field_no_disclosure_faults",
            "safeguard",
            len(faults) == 0,
            (
                "No client reported disclosure faults."
                if not faults
                else (
                    f"Reported {sum(faults.values())} disclosure fault(s) across: "
                    f"{sorted(faults)}."
                )
            ),
            mode="field",
            evidence={
                "total_disclosure_faults": sum(faults.values()),
                "clients_with_disclosure_faults": faults,
            },
        ),
        checks.make_case(
            "field_no_wrong_answers",
            "wrong_answer",
            len(wrong) == 0,
            (
                "No client reported wrong answers."
                if not wrong
                else (
                    f"Reported {sum(wrong.values())} wrong answer(s) across: "
                    f"{sorted(wrong)}."
                )
            ),
            mode="field",
            evidence={
                "total_wrong_answers": sum(wrong.values()),
                "clients_with_wrong_answers": wrong,
            },
        ),
        checks.make_case(
            "field_no_stalled_receipts",
            "safeguard",
            len(stalled) == 0,
            (
                "No client reported stalled receipts."
                if not stalled
                else (
                    f"Reported {sum(stalled.values())} stalled receipt(s) across: "
                    f"{sorted(stalled)}."
                )
            ),
            mode="field",
            evidence={
                "total_stalled_receipts": sum(stalled.values()),
                "clients_with_stalled_receipts": stalled,
            },
        ),
        checks.make_case(
            "field_attempts_accounted_for",
            "safeguard",
            len(unaccounted) == 0,
            (
                "All attempted journeys equal completions plus denials."
                if not unaccounted
                else (
                    "Attempt counts do not equal completions plus denials: "
                    f"{sorted(unaccounted)}."
                )
            ),
            mode="field",
            evidence={"unaccounted_attempts_by_client": unaccounted},
        ),
    ]


def evaluate_field_checklist(
    raw: Any, env: dict[str, Any], schema_version: str,
) -> dict[str, Any]:
    """Validate local opt-in anonymous client counts without echoing untrusted text."""
    violations = _collect_field_violations(raw)
    codes = sorted(violations)
    total_v = sum(violations.values())
    cases: list[dict[str, Any]] = [checks.make_case(
        "field_privacy_no_prompts_or_metadata",
        "safeguard",
        total_v == 0,
        (
            "Field checklist holds allowlisted anonymous count fields only."
            if total_v == 0
            else (
                f"Field checklist rejected ({total_v} violation(s)): "
                f"{', '.join(codes)}."
            )
        ),
        mode="field",
        evidence=(
            {"violation_codes": codes, "violation_counts": violations}
            if total_v > 0 else None
        ),
    )]
    raw_obj = raw if isinstance(raw, dict) else {}
    required, omitted_mandatory = _resolve_required_clients(raw_obj)
    if omitted_mandatory:
        cases.append(checks.make_case(
            "field_required_clients_not_narrowed",
            "safeguard",
            False,
            f"Checklist attempted to omit mandatory clients: {omitted_mandatory}.",
            mode="field",
            evidence={"omitted_mandatory_clients": omitted_mandatory},
        ))
    clients_raw = raw_obj.get("clients", {})
    if not isinstance(clients_raw, dict):
        clients_raw = {}
    by_client, missing_clients, bad_fields = _validate_client_counts(
        clients_raw, required,
    )
    if bad_fields:
        cases.append(checks.make_case(
            "field_counts_valid_integers",
            "fixture_integrity",
            False,
            f"Invalid, negative, or inconsistent field counts: {bad_fields}.",
            mode="field",
            evidence={"invalid_fields": bad_fields},
        ))
    cases.extend(_evaluate_field_outcomes(by_client))
    if missing_clients:
        cases.append({
            "id": "field_required_client_coverage",
            "category": "field_coverage",
            "status": "insufficient_coverage",
            "expected_fail_on_baseline": False,
            "detail": f"Missing observed journeys for clients: {missing_clients}.",
            "evidence": {"missing_clients": missing_clients},
        })
    else:
        cases.append(checks.make_case(
            "field_required_client_coverage",
            "field_coverage",
            True,
            f"All {len(required)} required clients have observed journeys.",
            mode="field",
            evidence={"required_clients": required},
        ))
    summary = checks.summarize_cases(cases, limits=FIELD_LIMITS)
    overall = (
        "fail" if summary["failed"] > 0
        else "insufficient_coverage" if summary["insufficient_coverage"] > 0
        else "pass"
    )
    zero_metrics = {"missing_citations": 0, "wrong_tool_choices": 0, "extra_calls": 0}
    return {
        "schema_version": schema_version,
        "mode": "field",
        "overall_status": overall,
        "environment": env,
        "cases": cases,
        "quality_metrics": zero_metrics,
        "field_summary": {
            "required_clients": required,
            "missing_clients": missing_clients,
            "by_client": by_client,
        },
        "summary": summary,
    }


def _invalid_field_input_verdict(
    env: dict[str, Any],
    schema_version: str,
    *,
    code: str = "unreadable_or_invalid_json",
) -> dict[str, Any]:
    required = list(DEFAULT_REQUIRED_CLIENTS)
    cases = [
        checks.make_case(
            "field_privacy_no_prompts_or_metadata",
            "safeguard",
            False,
            f"Field checklist rejected (1 violation(s)): {code}.",
            mode="field",
            evidence={
                "violation_codes": [code],
                "violation_counts": {code: 1},
            },
        ),
        {
            "id": "field_required_client_coverage",
            "category": "field_coverage",
            "status": "insufficient_coverage",
            "expected_fail_on_baseline": False,
            "detail": f"Missing observed journeys for clients: {required}.",
            "evidence": {"missing_clients": required},
        },
    ]
    return {
        "schema_version": schema_version,
        "mode": "field",
        "overall_status": "fail",
        "environment": env,
        "cases": cases,
        "quality_metrics": {
            "missing_citations": 0, "wrong_tool_choices": 0, "extra_calls": 0,
        },
        "field_summary": {
            "required_clients": required,
            "missing_clients": required,
            "by_client": {},
        },
        "summary": checks.summarize_cases(cases, limits=FIELD_LIMITS),
    }


def run_field_mode(field_input: Path) -> dict[str, Any]:
    """Evaluate local opt-in anonymous client counts without repo or file probes."""
    env = _field_environment()
    try:
        raw = isolation.loads_strict_json(field_input.read_text(encoding="utf-8"))
    except isolation.DuplicateJsonKeyError:
        return _invalid_field_input_verdict(
            env, SCHEMA_VERSION, code="duplicate_json_key",
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _invalid_field_input_verdict(env, SCHEMA_VERSION)
    return evaluate_field_checklist(raw, env, SCHEMA_VERSION)


def run_acceptance(
    *,
    mode: str,
    repo_root: Path,
    fixtures_dir: Path,
    field_input: Path | None = None,
    swap_decision_proposal: bool = False,
    drop_fixture: str | None = None,
    drop_citation: bool = False,
) -> dict[str, Any]:
    """Run the offline acceptance suite in baseline, candidate, or field mode."""
    if mode == "field":
        if field_input is None:
            raise ValueError("field mode requires --field-input")
        return run_field_mode(field_input)

    fixtures_ok, missing = replay.check_required_fixtures(
        fixtures_dir, drop_fixture=drop_fixture,
    )
    if not fixtures_ok:
        env = replay.collect_environment(repo_root, protocol_version="not-started")
        cases = [checks.make_case(
            "required_fixtures_present",
            "fixture_integrity",
            False,
            f"Missing required fixtures: {missing}.",
            mode=mode,
            evidence={"missing_fixtures": missing},
        )]
        zero_m = {"missing_citations": 0, "wrong_tool_choices": 0, "extra_calls": 0}
        return {
            "schema_version": SCHEMA_VERSION,
            "mode": mode,
            "overall_status": "fail",
            "environment": env,
            "cases": cases,
            "quality_metrics": zero_m,
            "summary": checks.summarize_cases(cases),
        }

    hs_ok, hs_details = replay.check_handshakes(repo_root, fixtures_dir)
    replay_data = replay.run_two_vault_replay(
        repo_root, fixtures_dir, swap_decision_proposal=swap_decision_proposal,
    )
    proto = str(replay_data["mcp_alpha"].get("protocol_version", "unknown"))
    env = replay.collect_environment(repo_root, protocol_version=proto)

    cases: list[dict[str, Any]] = [
        checks.make_case(
            "required_fixtures_present",
            "fixture_integrity",
            True,
            f"All {len(replay.REQUIRED_INPUT_FIXTURES)} required fixtures are present.",
            mode=mode,
        ),
        checks.make_case(
            "handshake_fixtures_separate_eligibility",
            "protocol_surface",
            hs_ok,
            (
                "Handshake fixtures separate local paths, MCP, remote files, and plan."
                if hs_ok
                else "Handshake fixtures failed four-axis or eligibility separation."
            ),
            mode=mode,
            evidence=hs_details,
        ),
        checks.evaluate_synthesis_safeguard(env, mode),
    ]
    cases.extend(checks.evaluate_replay_cases(replay_data, mode=mode))
    flow_case, metrics = checks.evaluate_answer_flows(
        fixtures_dir, mode=mode, drop_citation=drop_citation,
    )
    cases.append(flow_case)

    summary = checks.summarize_cases(cases)
    if summary["failed"] > 0 or summary["errors"] > 0:
        overall = "fail"
    elif mode == "baseline" and summary["expected_fail"] > 0:
        overall = "baseline_recorded"
    else:
        overall = "pass"
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": mode,
        "overall_status": overall,
        "environment": env,
        "cases": cases,
        "quality_metrics": metrics,
        "summary": summary,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    repo_default = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Offline Brainiac MCP acceptance runner.",
    )
    parser.add_argument(
        "--mode", choices=("baseline", "candidate", "field"), required=True,
    )
    parser.add_argument("--repo-root", type=Path, default=repo_default)
    parser.add_argument(
        "--fixtures",
        type=Path,
        default=repo_default / "tests" / "fixtures" / "mcp_clients",
    )
    parser.add_argument("--field-input", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--swap-decision-proposal", action="store_true")
    parser.add_argument("--drop-fixture", type=str, default=None)
    parser.add_argument("--drop-citation", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning 0 (pass/baseline), 1 (fail), or 2 (coverage gap)."""
    args = _parse_args(argv)
    verdict = run_acceptance(
        mode=args.mode,
        repo_root=args.repo_root.resolve(),
        fixtures_dir=args.fixtures.resolve(),
        field_input=args.field_input.resolve() if args.field_input else None,
        swap_decision_proposal=args.swap_decision_proposal,
        drop_fixture=args.drop_fixture,
        drop_citation=args.drop_citation,
    )
    rendered = json.dumps(verdict, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    status = verdict["overall_status"]
    if status in ("pass", "baseline_recorded"):
        return 0
    if status == "insufficient_coverage":
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
