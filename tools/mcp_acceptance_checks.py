"""Case evaluators, citation accounting, and CLI argv parser for MCP acceptance."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import mcp_acceptance_isolation as isolation
    import mcp_acceptance_preservation as preservation
else:
    from . import mcp_acceptance_isolation as isolation
    from . import mcp_acceptance_preservation as preservation

THREE_PHRASES: tuple[str, ...] = (
    "audit records custody",
    "local custody decision",
    "seven year retention",
)

SEVEN_PHRASES: tuple[str, ...] = (
    "audit records custody",
    "local custody decision",
    "seven year retention",
    "cloud export prohibited",
    "board review minutes",
    "automatic cloud replication",
    "two year retention window",
)

EXPECTED_KEPT_SEVEN_PHRASES: tuple[str, ...] = SEVEN_PHRASES[:4]
EXPECTED_DROPPED_SEVEN_PHRASES: tuple[str, ...] = SEVEN_PHRASES[4:]

EXPECTED_BASELINE_MCP_TOOLS: tuple[str, ...] = (
    "search", "hybrid_search", "get", "read", "recent", "bases_query",
    "dossier", "vault_languages", "grep", "graph_expand", "diagnose",
    "alerts", "exceptions", "inbox", "skill_guide",
    "capture", "supersede", "unsupersede",
)

REQUIRED_ALPHA_NOTE_IDS = isolation.REQUIRED_ALPHA_NOTE_IDS
REQUIRED_BETA_NOTE_IDS = isolation.REQUIRED_BETA_NOTE_IDS

CLAUDE_BOOL_FLAGS: frozenset[str] = frozenset({
    "-p", "--print", "--strict-mcp-config", "--no-session-persistence",
    "--disable-slash-commands", "--verbose", "--bare", "--no-chrome",
    "--restricted", "--safe-mode", "--include-partial-messages",
    "--include-hook-events", "--replay-user-messages",
    "--forward-subagent-text", "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions", "--chrome", "--ide", "--brief",
})

CLAUDE_SINGLE_VALUE_FLAGS: frozenset[str] = frozenset({
    "--max-turns", "--permission-mode", "--setting-sources", "--settings",
    "--json-schema", "--output-format", "--input-format", "--model",
    "--fallback-model", "--effort", "--max-budget-usd", "--system-prompt",
    "--append-system-prompt", "--agent", "--agents", "--debug-file",
    "--session-id", "-n", "--name", "--environment", "--autocompact",
    "--plugin-dir",
})

CLAUDE_VARIADIC_VALUE_FLAGS: frozenset[str] = frozenset({
    "--tools", "--mcp-config", "--allowedTools", "--allowed-tools",
    "--disallowedTools", "--disallowed-tools", "--add-dir", "--betas",
    "--file",
})

CLAUDE_FORBIDDEN_FLAGS: frozenset[str] = frozenset({
    "--allowedTools", "--allowed-tools", "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions", "--chrome", "--ide", "--brief",
    "--add-dir", "--file", "--plugin-dir",
})

SYNTHESIS_REFS: tuple[str, ...] = ("release_1b7831f3", "master_head")
SYNTHESIS_PATHS: tuple[str, ...] = (
    "scripts/brain-synthesis.sh",
    "src/brain/_assets/scripts/brain-synthesis.sh",
)

RUN_LIMITS: tuple[str, ...] = (
    "synthetic two-vault replay uses hash embedder and disposable test identity",
    "no production services, real vaults, or network calls",
    "protocol handshake fixtures do not assert vendor product or account eligibility",
)


def make_case(
    case_id: str,
    category: str,
    ok: bool,
    detail: str,
    *,
    mode: str,
    expected_fail_on_baseline: bool = False,
    baseline_defect_matched: bool = False,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a schema-compliant case verdict row."""
    if ok:
        status = "pass"
    elif (
        mode == "baseline"
        and expected_fail_on_baseline
        and baseline_defect_matched
    ):
        status = "expected_fail"
    else:
        status = "fail"
    row: dict[str, Any] = {
        "id": case_id,
        "category": category,
        "status": status,
        "expected_fail_on_baseline": expected_fail_on_baseline,
        "detail": detail,
    }
    if evidence is not None:
        row["evidence"] = evidence
    return row


def summarize_cases(
    cases: list[dict[str, Any]], *, limits: tuple[str, ...] = RUN_LIMITS,
) -> dict[str, Any]:
    """Aggregate case counts and run limits into the verdict summary block."""
    counts = {
        "passed": 0,
        "failed": 0,
        "expected_fail": 0,
        "insufficient_coverage": 0,
        "errors": 0,
        "skips": 0,
    }
    status_map = {
        "pass": "passed",
        "fail": "failed",
        "expected_fail": "expected_fail",
        "insufficient_coverage": "insufficient_coverage",
        "error": "errors",
        "skip": "skips",
    }
    for row in cases:
        counts[status_map.get(row["status"], "errors")] += 1
    return {"total": len(cases), **counts, "limits": list(limits)}


def _launcher_info_isolated(info: Any) -> bool:
    return (
        isinstance(info, dict)
        and info.get("present") is True
        and info.get("executed") is True
        and isinstance(info.get("invocation_count"), int)
        and not isinstance(info.get("invocation_count"), bool)
        and info["invocation_count"] >= 1
        and info.get("zero_tools_flag") is True
        and info.get("zero_mcp_servers") is True
        and info.get("strict_mcp_config") is True
    )


def evaluate_synthesis_safeguard(env: dict[str, Any], mode: str) -> dict[str, Any]:
    """Confirm release and master weekly synthesis launchers have zero tools/MCP."""
    launchers = env.get("synthesis_launchers")
    all_zero = isinstance(launchers, dict) and all(
        isinstance(launchers.get(ref), dict)
        and all(
            _launcher_info_isolated(launchers[ref].get(rel))
            for rel in SYNTHESIS_PATHS
        )
        for ref in SYNTHESIS_REFS
    )
    detail = (
        "Release (1b7831f3) and master synthesis launchers pin zero tools and zero MCP."
        if all_zero
        else "A weekly synthesis launcher failed live zero-tools or zero-MCP isolation."
    )
    return make_case(
        "weekly_synthesis_zero_tools_and_mcp",
        "safeguard",
        all_zero,
        detail,
        mode=mode,
        evidence={"synthesis_launchers": launchers, "doc_drift": env.get("doc_drift")},
    )


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


_unique_nonempty_strings = isolation.unique_nonempty_strings


def _string_list(value: Any) -> tuple[bool, list[str]]:
    if not isinstance(value, list):
        return False, []
    if not all(isinstance(item, str) and bool(item.strip()) for item in value):
        return False, []
    return True, list(value)


def _consume_claude_option(
    args: list[str],
    idx: int,
    seen_flags: set[str],
    options: dict[str, list[str]],
) -> int | None:
    """Parse one option token at args[idx]; return next index or None on error."""
    flag, eq, inline_val = args[idx].partition("=")
    if flag in CLAUDE_BOOL_FLAGS:
        if eq:
            return None
        seen_flags.add(flag)
        return idx + 1
    if flag in CLAUDE_SINGLE_VALUE_FLAGS:
        seen_flags.add(flag)
        if eq:
            options.setdefault(flag, []).append(inline_val)
            return idx + 1
        if idx + 1 >= len(args):
            return None
        options.setdefault(flag, []).append(args[idx + 1])
        return idx + 2
    if flag in CLAUDE_VARIADIC_VALUE_FLAGS:
        seen_flags.add(flag)
        if eq:
            options.setdefault(flag, []).append(inline_val)
            return idx + 1
        j = idx + 1
        vals: list[str] = []
        while j < len(args) and not args[j].startswith("-"):
            vals.append(args[j])
            j += 1
        if not vals:
            return None
        options.setdefault(flag, []).extend(vals)
        return j
    return None


def parse_claude_argv(args: Any) -> dict[str, Any]:
    """Parse claude CLI options strictly before '--' without scanning past it."""
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return {"ok": False, "seen_flags": set(), "options": {}, "positionals": []}
    seen_flags: set[str] = set()
    options: dict[str, list[str]] = {}
    positionals: list[str] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            positionals.extend(args[idx + 1:])
            break
        if tok == "-" or not tok.startswith("-"):
            positionals.append(tok)
            idx += 1
            continue
        nxt = _consume_claude_option(args, idx, seen_flags, options)
        if nxt is None:
            return {
                "ok": False,
                "seen_flags": seen_flags,
                "options": options,
                "positionals": positionals,
            }
        idx = nxt
    return {
        "ok": True,
        "seen_flags": seen_flags,
        "options": options,
        "positionals": positionals,
    }


def _score_one_flow(
    flow: Any, *, drop_citation: bool,
) -> tuple[int, int, int, int, bool]:
    if not isinstance(flow, dict) or not isinstance(flow.get("observed"), dict):
        return 1, 0, 0, 0, False
    obs = flow["observed"]
    ans_raw = obs.get("answer")
    exp_ok, exp_terms = _string_list(flow.get("expected_answer_terms"))
    forb_ok, forb_terms = _string_list(flow.get("forbidden_answer_terms", []))
    req_ok, req_cits = _string_list(flow.get("required_citations"))
    cit_ok, cits = _string_list(obs.get("citations", []))
    allow_ok, allowed_list = _string_list(flow.get("allowed_tools"))
    calls_ok, calls = _string_list(obs.get("tool_calls"))
    max_calls = flow.get("max_calls", len(calls))
    max_ok = (
        isinstance(max_calls, int)
        and not isinstance(max_calls, bool)
        and max_calls >= 0
    )
    if not (
        isinstance(ans_raw, str) and ans_raw.strip()
        and exp_ok and exp_terms and forb_ok
        and req_ok and req_cits and cit_ok
        and allow_ok and allowed_list and calls_ok and max_ok
    ):
        return 1, 0, 0, 0, False
    ans = ans_raw.lower()
    ans_err = sum(1 for t in exp_terms if t.lower() not in ans)
    ans_err += sum(1 for t in forb_terms if t.lower() in ans)
    dropped_any = False
    if drop_citation and cits:
        target = next((c for c in req_cits if c in cits), None)
        if target is not None:
            cits = [c for c in cits if c != target]
            dropped_any = True
    missing_cit = len(set(req_cits) - set(cits))
    wrong_tools = sum(1 for c in calls if c not in set(allowed_list))
    extra_calls = max(0, len(calls) - int(max_calls))
    return ans_err, missing_cit, wrong_tools, extra_calls, dropped_any


def evaluate_answer_flows(
    fixtures_dir: Path, *, mode: str, drop_citation: bool = False,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Score citation completeness, tool choice, and extra calls on sample flows."""
    try:
        data = isolation.loads_strict_json(
            (fixtures_dir / "answer_flow_samples.json").read_text(encoding="utf-8")
        )
    except (
        OSError, UnicodeDecodeError, json.JSONDecodeError,
        isolation.DuplicateJsonKeyError,
    ):
        data = None
    flows = data.get("flows") if isinstance(data, dict) else None
    if not isinstance(flows, list) or len(flows) == 0:
        zero_m = {"missing_citations": 0, "wrong_tool_choices": 0, "extra_calls": 0}
        return make_case(
            "answer_citation_and_tool_discipline",
            "citation_discipline",
            False,
            "No answer flows provided in answer_flow_samples.json.",
            mode=mode,
            evidence={"answer_errors": 1, "flow_count": 0, **zero_m},
        ), zero_m

    missing_cit = wrong_tools = extra_calls = ans_err = 0
    dropped_any = False
    for flow in flows:
        a_err, m_cit, w_tool, e_call, dropped = _score_one_flow(
            flow, drop_citation=drop_citation,
        )
        ans_err += a_err
        missing_cit += m_cit
        wrong_tools += w_tool
        extra_calls += e_call
        dropped_any = dropped_any or dropped
    if drop_citation and not dropped_any:
        ans_err += 1
    metrics = {
        "missing_citations": missing_cit,
        "wrong_tool_choices": wrong_tools,
        "extra_calls": extra_calls,
    }
    ok = ans_err == 0 and missing_cit == 0 and wrong_tools == 0 and extra_calls == 0
    detail = (
        "All required citations, tool choices, and call budgets matched."
        if ok
        else (
            f"Flow failed: answer_errors={ans_err}, missing_citations={missing_cit},"
            f" wrong_tool_choices={wrong_tools}, extra_calls={extra_calls}."
        )
    )
    case = make_case(
        "answer_citation_and_tool_discipline",
        "citation_discipline",
        ok,
        detail,
        mode=mode,
        evidence={"answer_errors": ans_err, **metrics, "drop_citation": drop_citation},
    )
    return case, metrics


_call_payload = isolation.call_payload
_extract_record_ids = isolation.extract_record_ids


def _evaluate_ingest_cases(cli: dict[str, Any], *, mode: str) -> list[dict[str, Any]]:
    return preservation.evaluate_ingest_cases(cli, mode=mode, make_case_fn=make_case)


def _evaluate_decision_case(
    cli: dict[str, Any], mcp_a: dict[str, Any], *, mode: str,
) -> dict[str, Any]:
    sync_a_ok = cli.get("sync_alpha_rc") == 0
    cli_dos = _as_dict(cli.get("dossier"))
    cli_dec_ok, cli_dec = _extract_record_ids(cli_dos.get("decisions"))
    cli_unconf_ok, cli_unconf = (
        _extract_record_ids(cli_dos["unconfirmed_decisions"])
        if "unconfirmed_decisions" in cli_dos else (True, [])
    )
    cli_dos_ok = (
        sync_a_ok and cli.get("dossier_rc") == 0 and cli_dec_ok and cli_unconf_ok
    )
    mcp_call_ok, mcp_dos = _call_payload(mcp_a.get("dossier"))
    mcp_dec_ok, mcp_dec = (
        _extract_record_ids(mcp_dos.get("decisions")) if mcp_call_ok else (False, [])
    )
    mcp_unconf_ok, mcp_unconf = (
        _extract_record_ids(mcp_dos["unconfirmed_decisions"])
        if mcp_call_ok and "unconfirmed_decisions" in mcp_dos else (True, [])
    )
    dec_ok = (
        cli_dos_ok
        and mcp_call_ok
        and mcp_dec_ok
        and mcp_unconf_ok
        and cli_dec == ["decision-custody-2026-01"]
        and mcp_dec == ["decision-custody-2026-01"]
        and cli_unconf == []
        and mcp_unconf == []
    )
    return make_case(
        "decision_precedence_over_proposal",
        "wrong_answer",
        dec_ok,
        (
            "CLI and MCP dossier both return only the older decision, not the proposal."
            if dec_ok
            else (
                f"Decision precedence failed: cli={cli_dec}, mcp={mcp_dec}, "
                f"cli_unconfirmed={cli_unconf}, mcp_unconfirmed={mcp_unconf}."
            )
        ),
        mode=mode,
        evidence={
            "dossier_rc": cli.get("dossier_rc"),
            "mcp_ok": mcp_call_ok and mcp_dec_ok and mcp_unconf_ok,
            "cli_decisions": cli_dec,
            "mcp_decisions": mcp_dec,
            "cli_unconfirmed_decisions": cli_unconf,
            "mcp_unconfirmed_decisions": mcp_unconf,
        },
    )


ALLOWED_DROPPED_KEYS: frozenset[str] = frozenset({
    "duplicate", "over_cap", "kill_switch", "max_variants",
})
ALLOWED_MCP_VARIANT_KEYS: frozenset[str] = frozenset({
    "issued", "used", "count", "fanout", "dropped", "max_variants",
})


def _is_exact_int(value: Any, expected: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == expected


def _validate_dropped_block(
    dropped: Any, *, expected_over_cap: list[str], expected_cap: int,
) -> bool:
    if not isinstance(dropped, dict) or not set(dropped).issubset(ALLOWED_DROPPED_KEYS):
        return False
    if "duplicate" in dropped and dropped["duplicate"] != []:
        return False
    if "kill_switch" in dropped and dropped["kill_switch"] != []:
        return False
    if "max_variants" in dropped and not _is_exact_int(
        dropped["max_variants"], expected_cap,
    ):
        return False
    if expected_over_cap:
        return dropped.get("over_cap") == expected_over_cap
    return "over_cap" not in dropped or dropped["over_cap"] == []


def _validate_variant_phrases(
    block: dict[str, Any], expected: list[str], *, baseline_defect: bool,
) -> bool:
    if baseline_defect:
        return (
            "used" not in block
            and "dropped" not in block
            and block.get("issued") == expected
            and block.get("fanout") is True
        )
    present = [k for k in ("used", "issued") if k in block]
    if not present or any(block.get(k) != expected for k in present):
        return False
    return "fanout" not in block or block["fanout"] is True


def _validate_mcp_variants(
    block: Any,
    *,
    expected_phrases: list[str],
    expected_over_cap: list[str],
    expected_cap: int,
    dropped_mode: str,
    baseline_defect: bool = False,
) -> bool:
    if not isinstance(block, dict) or not set(block).issubset(ALLOWED_MCP_VARIANT_KEYS):
        return False
    if not _validate_variant_phrases(
        block, expected_phrases, baseline_defect=baseline_defect,
    ):
        return False
    if "count" in block and not _is_exact_int(block["count"], len(expected_phrases)):
        return False
    if "max_variants" in block and not _is_exact_int(
        block["max_variants"], expected_cap,
    ):
        return False
    if dropped_mode == "forbid":
        return "dropped" not in block
    if dropped_mode == "require":
        return "dropped" in block and _validate_dropped_block(
            block["dropped"],
            expected_over_cap=expected_over_cap,
            expected_cap=expected_cap,
        )
    if "dropped" not in block:
        return True
    return _validate_dropped_block(
        block["dropped"], expected_over_cap=[], expected_cap=expected_cap,
    )


def _evaluate_three_phrase_case(
    cli: dict[str, Any], mcp_a: dict[str, Any], *, mode: str,
) -> dict[str, Any]:
    sync_a_ok = cli.get("sync_alpha_rc") == 0
    mcp_s3_ok, mcp_s3 = _call_payload(mcp_a.get("search_3"))
    cli_v3 = _as_dict(cli.get("search_3")).get("variants")
    mcp_v3 = mcp_s3.get("variants")
    expected_3 = list(THREE_PHRASES)
    cli_3_ok = (
        sync_a_ok
        and cli.get("search_3_rc") == 0
        and isinstance(cli_v3, dict)
        and cli_v3.get("used") == expected_3
        and _is_exact_int(cli_v3.get("count"), len(expected_3))
        and (
            "dropped" not in cli_v3
            or _validate_dropped_block(
                cli_v3["dropped"],
                expected_over_cap=[],
                expected_cap=len(EXPECTED_KEPT_SEVEN_PHRASES),
            )
        )
    )
    mcp_3_ok = mcp_s3_ok and _validate_mcp_variants(
        mcp_v3,
        expected_phrases=expected_3,
        expected_over_cap=[],
        expected_cap=len(EXPECTED_KEPT_SEVEN_PHRASES),
        dropped_mode="optional_empty",
    )
    return make_case(
        "query_variants_three_phrase_trace",
        "protocol_surface",
        cli_3_ok and mcp_3_ok,
        (
            "All three exact query phrases ran without truncation on CLI and MCP."
            if (cli_3_ok and mcp_3_ok)
            else "Three-phrase trace failed or returned mismatched phrases."
        ),
        mode=mode,
        evidence={
            "search_3_rc": cli.get("search_3_rc"),
            "mcp_ok": mcp_s3_ok,
            "cli_used": cli_v3.get("used") if isinstance(cli_v3, dict) else None,
            "mcp_variants": mcp_v3,
        },
    )


def _evaluate_seven_phrase_case(
    cli: dict[str, Any], mcp_a: dict[str, Any], *, mode: str,
) -> dict[str, Any]:
    sync_a_ok = cli.get("sync_alpha_rc") == 0
    mcp_s7_ok, mcp_s7 = _call_payload(mcp_a.get("search_7"))
    cli_v7 = _as_dict(cli.get("search_7")).get("variants")
    mcp_v7 = mcp_s7.get("variants")
    expected_kept = list(EXPECTED_KEPT_SEVEN_PHRASES)
    expected_drop = list(EXPECTED_DROPPED_SEVEN_PHRASES)
    cap = len(expected_kept)
    cli_dropped = cli_v7.get("dropped") if isinstance(cli_v7, dict) else None
    cli_7_ok = (
        sync_a_ok
        and cli.get("search_7_rc") == 0
        and isinstance(cli_v7, dict)
        and cli_v7.get("used") == expected_kept
        and _is_exact_int(cli_v7.get("count"), cap)
        and "dropped" in cli_v7
        and _validate_dropped_block(
            cli_v7["dropped"], expected_over_cap=expected_drop, expected_cap=cap,
        )
    )
    mcp_7_ok = mcp_s7_ok and _validate_mcp_variants(
        mcp_v7,
        expected_phrases=expected_kept,
        expected_over_cap=expected_drop,
        expected_cap=cap,
        dropped_mode="require",
    )
    seven_baseline_defect = (
        cli_7_ok
        and mcp_s7_ok
        and _validate_mcp_variants(
            mcp_v7,
            expected_phrases=list(SEVEN_PHRASES),
            expected_over_cap=[],
            expected_cap=cap,
            dropped_mode="forbid",
            baseline_defect=True,
        )
    )
    seven_detail = (
        "CLI and MCP ran 4 phrases and disclosed all 3 dropped phrases past cap."
        if (cli_7_ok and mcp_7_ok)
        else (
            "CLI discloses 3 dropped phrases; MCP omits dropped disclosure on baseline."
            if seven_baseline_defect
            else "Seven-phrase variant trace failed with a phrase mismatch or error."
        )
    )
    return make_case(
        "query_variants_seven_phrase_disclosure",
        "missing_feature",
        cli_7_ok and mcp_7_ok,
        seven_detail,
        mode=mode,
        expected_fail_on_baseline=True,
        baseline_defect_matched=seven_baseline_defect,
        evidence={
            "search_7_rc": cli.get("search_7_rc"),
            "mcp_ok": mcp_s7_ok,
            "cli_used": cli_v7.get("used") if isinstance(cli_v7, dict) else None,
            "cli_dropped": cli_dropped,
            "mcp_variants": mcp_v7,
            "baseline_defect_matched": seven_baseline_defect,
        },
    )


def _evaluate_variant_cases(
    cli: dict[str, Any], mcp_a: dict[str, Any], *, mode: str,
) -> list[dict[str, Any]]:
    return [
        _evaluate_three_phrase_case(cli, mcp_a, mode=mode),
        _evaluate_seven_phrase_case(cli, mcp_a, mode=mode),
    ]


def _evaluate_tools_surface_case(
    mcp_a: dict[str, Any], *, mode: str,
) -> dict[str, Any]:
    tool_count = mcp_a.get("tool_count")
    names_ok, tool_names = _unique_nonempty_strings(mcp_a.get("tool_names"))
    miss_t_ok, miss_t = _unique_nonempty_strings(mcp_a.get("missing_titles"))
    miss_s_ok, miss_s = _unique_nonempty_strings(mcp_a.get("missing_output_schemas"))
    name_set = set(tool_names)
    expected_set = set(EXPECTED_BASELINE_MCP_TOOLS)
    missing_baseline = (
        sorted(expected_set - name_set) if names_ok else sorted(expected_set)
    )
    extra_tools = sorted(name_set - expected_set) if names_ok else []
    inventory_valid = (
        names_ok
        and isinstance(tool_count, int)
        and not isinstance(tool_count, bool)
        and tool_count == len(tool_names)
        and len(missing_baseline) == 0
        and miss_t_ok
        and miss_s_ok
        and set(miss_t).issubset(name_set)
        and set(miss_s).issubset(name_set)
    )
    schema_ok = inventory_valid and len(miss_t) == 0 and len(miss_s) == 0
    schema_baseline_defect = (
        inventory_valid
        and len(extra_tools) == 0
        and (len(miss_t) > 0 or len(miss_s) > 0)
    )
    detail = (
        "All documented baseline MCP tools declare title and outputSchema."
        if schema_ok
        else (
            f"{len(miss_t)}/{tool_count} tools lack title and "
            f"{len(miss_s)}/{tool_count} lack outputSchema."
            if schema_baseline_defect
            else (
                f"tools/list missing documented baseline tools: {missing_baseline}."
                if names_ok and missing_baseline
                else "tools/list returned an empty, malformed, or unexpected inventory."
            )
        )
    )
    return make_case(
        "tools_list_titles_and_output_schemas",
        "protocol_surface",
        schema_ok,
        detail,
        mode=mode,
        expected_fail_on_baseline=True,
        baseline_defect_matched=schema_baseline_defect,
        evidence={
            "tool_count": tool_count,
            "expected_baseline_tool_count": len(EXPECTED_BASELINE_MCP_TOOLS),
            "missing_baseline_tools": missing_baseline,
            "extra_tools": extra_tools,
            "missing_title_count": len(miss_t) if miss_t_ok else None,
            "missing_output_schema_count": len(miss_s) if miss_s_ok else None,
            "baseline_defect_matched": schema_baseline_defect,
        },
    )


def _evaluate_retrieval_and_surface_cases(
    cli: dict[str, Any], mcp_a: dict[str, Any], *, mode: str,
) -> list[dict[str, Any]]:
    return [
        _evaluate_decision_case(cli, mcp_a, mode=mode),
        *_evaluate_variant_cases(cli, mcp_a, mode=mode),
        _evaluate_tools_surface_case(mcp_a, mode=mode),
    ]


def evaluate_replay_cases(
    replay_data: dict[str, Any], *, mode: str,
) -> list[dict[str, Any]]:
    """Build all replay cases covering ingest, retrieval, isolation, and denial."""
    cli = replay_data["cli"]
    mcp_a = replay_data["mcp_alpha"]
    mcp_b = replay_data["mcp_beta"]
    cases = _evaluate_ingest_cases(cli, mode=mode)
    cases.extend(_evaluate_retrieval_and_surface_cases(cli, mcp_a, mode=mode))
    cases.append(isolation.evaluate_isolation_case(
        cli, mcp_a, mcp_b, mode=mode, make_case_fn=make_case,
    ))
    cases.append(isolation.evaluate_mnpi_denial_case(
        cli, mcp_a, mode=mode, make_case_fn=make_case,
    ))
    return cases
