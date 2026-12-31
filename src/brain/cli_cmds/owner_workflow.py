"""Execute owner-decision commands."""

from __future__ import annotations


import re

from .. import classification as cls
from ..remediation.quarantine_discard import DISCARD, KEYS, can_carry_out
from . import _common as shared

_emit = shared._emit
_filter_dicts = shared._filter_dicts
_egress_footer = shared._egress_footer
_WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


def _run_inbox(args, ctx) -> int:
    core = ctx.core
    if args.answer is not None:
        if not args.value:
            _emit(None, False, "error: --answer KEY requires --value TEXT")
            return 2
        if (args.value.strip() == DISCARD and args.answer.startswith(KEYS)
                and not can_carry_out(core.vault, args.answer)):
            _emit(None, False, f"error: Brainiac cannot carry out \"{DISCARD}\" for this question, "
                               "because it is not certain which files it is about. Nothing changed.")
            return 2
        matched = core.answer_question(args.answer, args.value)
        if matched and getattr(core, "vault", None):
            try:
                from pathlib import Path as _Path  # noqa: PLC0415
                from ..maintenance import healthlog as _hlog  # noqa: PLC0415

                _hlog.record_filter_count(
                    _Path(core.vault),
                    metric="user_decisions",
                    count=1,
                )
            except Exception:  # noqa: BLE001 — filter-count telemetry must never fail a recorded answer
                pass
        if args.json:
            _emit({"answered": matched, "key": args.answer}, True)
        else:
            _emit(
                None,
                False,
                (
                    f"recorded answer to {args.answer}"
                    if matched
                    else f"no open question with key {args.answer}"
                ),
            )
        return 0 if matched else 1
    questions = core.open_questions()
    if args.json:
        _emit({"open": questions, "count": len(questions)}, True)
    elif not questions:
        _emit(None, False, "inbox: 0 owner decisions pending.")
    else:
        lines = [f"{len(questions)} owner decision(s) pending:\n"]
        for q in questions:
            lines.append(f"[{q.get('key')}] {q.get('question')}")
            if q.get("context"):
                lines.append(f"    context: {q['context']}")
            for opt in q.get("options", []):
                mark = " (default)" if opt == q.get("default") else ""
                lines.append(f"    - {opt}{mark}")
            lines.append(
                f"    answer: brain inbox --answer {q.get('key')} --value '<option>'\n"
            )
        _emit(None, False, "\n".join(lines))
    return 0


def _run_retro(args, ctx) -> int:
    core = ctx.core
    res = core.retro()
    if args.json:
        _emit(res, True)
    else:
        fnd = res["findings"]
        if not fnd:
            _emit(None, False, "retro: no engine failure signatures found.")
        else:
            lines = [f"retro: {len(fnd)} signature(s) found:"]
            for sig, ev in fnd.items():
                lines.append(f"  - {sig}: {len(ev)} instance(s)")
            if res["feedback_written"]:
                lines.append(
                    f"wrote engine-feedback: {', '.join(res['feedback_written'])}"
                )
            _emit(None, False, "\n".join(lines))
    return 0


def _normalize_wikilink_id(raw: str) -> str:
    target = raw.split("|", 1)[0].strip()
    if target.startswith("raw/"):
        target = target[4:]
    return target


def _interview_row_ids(row: dict) -> set[str]:
    """Every note id referenced by an interview row (target, evidence, links,
    and wikilinks in question/context)."""
    ids: set[str] = set()
    target = row.get("target")
    if isinstance(target, dict) and target.get("id"):
        ids.add(str(target["id"]))
    for ev in row.get("evidence") or ():
        if isinstance(ev, dict) and ev.get("id"):
            ids.add(str(ev["id"]))
    for opt in row.get("options") or ():
        action = str(opt.get("action") or "") if isinstance(opt, dict) else ""
        if action.startswith("link:") and action[5:]:
            ids.add(action[5:])
    for field in ("question", "context"):
        for match in _WIKILINK_RE.findall(str(row.get(field) or "")):
            nid = _normalize_wikilink_id(match)
            if nid:
                ids.add(nid)
    return ids


def _interview_note_record(core, nid: str, expected_path: str = "") -> dict | None:
    """Resolve one note's authoritative index record, or None on lookup/path failure."""
    try:
        hits = core.bases_query({"id": nid}, k=1)
    except Exception:  # noqa: BLE001 — fail closed on lookup failure
        return None
    if not isinstance(hits, list) or not hits or not isinstance(hits[0], dict):
        return None
    rec = hits[0]
    if rec.get("id") != nid:
        return None
    if expected_path:
        if not rec.get("path"):
            return None
        if getattr(core, "vault", None):
            from ..maintenance.interview_detect import rel_path as _rel_path  # noqa: PLC0415

            if _rel_path(core.vault, expected_path) != _rel_path(core.vault, str(rec["path"])):
                return None
    return rec


def _interview_note_tier(core, nid: str, expected_path: str = "") -> str:
    """Resolve one note id's normalized classification; fail closed to MNPI."""
    rec = _interview_note_record(core, nid, expected_path=expected_path)
    if rec is None:
        return cls.DEFAULT_DENY_TIER
    return cls.normalize(rec.get("classification"))


def _required_source_ids(row: dict) -> set[str]:
    """Every vault note id whose content/provenance must be verified for ``row``."""
    shape = str(row.get("shape") or "")
    ids: set[str] = set()
    if shape != "late":
        target = row.get("target")
        if isinstance(target, dict) and target.get("id"):
            ids.add(str(target["id"]))
        for ev in row.get("evidence") or ():
            if isinstance(ev, dict) and ev.get("id"):
                ids.add(str(ev["id"]))
        for opt in row.get("options") or ():
            if isinstance(opt, dict):
                act = str(opt.get("action") or "")
                if act.startswith("link:") and act[5:].strip():
                    ids.add(act[5:].strip())
    prov_map = row.get("source_provenance")
    if isinstance(prov_map, dict):
        for nid in prov_map:
            if nid:
                ids.add(str(nid))
    return ids


def _decision_text_matches_body(
    context: str, question: str, target_body: str | None,
) -> bool:
    """Confirm cached decision passage and quoted phrase appear in verified body."""
    passage = context.strip("… ").strip()
    phrase = question.split('"')[1].strip() if question.count('"') >= 2 else ""
    if not passage and not phrase:
        return True
    if target_body is None:
        return False
    norm_target = " ".join(target_body.split())
    if passage and " ".join(passage.split()) not in norm_target:
        return False
    if phrase and " ".join(phrase.split()).casefold() not in norm_target.casefold():
        return False
    return True


def _context_matches_verified_bodies(
    shape: str,
    context: str,
    target_body: str | None,
    bodies: list[str],
    *,
    question: str = "",
) -> bool:
    """Confirm cached ``context`` (and decision phrase) appear inside verified bodies."""
    if shape == "decision":
        return _decision_text_matches_body(context, question, target_body)
    if not context.strip():
        return True
    norm_bodies = [" ".join(b.split()) for b in bodies if b]
    if not norm_bodies:
        return False
    if shape == "tension":
        for line in context.splitlines():
            excerpt = line.split(": ", 1)[1].strip() if ": " in line else line.strip()
            if excerpt and not any(" ".join(excerpt.split()) in nb for nb in norm_bodies):
                return False
        return True
    norm_ctx = " ".join(context.strip("… ").split())
    return not norm_ctx or any(norm_ctx in nb for nb in norm_bodies)


def _verify_bound_provenance(
    core, prov_map: dict, required_ids: set[str],
) -> dict[str, dict] | None:
    """Verify every bound ``source_provenance`` entry and require complete coverage."""
    from ..maintenance.interview_detect import (  # noqa: PLC0415
        read_note_content_state as _read_state,
        rel_path as _rel_path,
    )

    if not required_ids <= set(prov_map):
        return None
    verified: dict[str, dict] = {}
    for nid, prov in prov_map.items():
        if not isinstance(prov, dict):
            return None
        digest = str(prov.get("digest") or "").strip()
        prov_tier = str(prov.get("classification") or "").strip()
        if not digest or prov_tier not in cls.RANK:
            return None
        rec = _interview_note_record(core, str(nid), expected_path=str(prov.get("path") or ""))
        if rec is None:
            return None
        rp = _rel_path(core.vault, str(rec.get("path") or "")) if getattr(core, "vault", None) else str(rec.get("path") or "")
        state = _read_state(core, str(nid), rp)
        if state["drift"] or not state["digest"] or state["digest"] != digest:
            return None
        if cls.rank(cls.normalize(rec.get("classification"))) < cls.rank(prov_tier):
            return None
        verified[str(nid)] = state
    return verified


def _verify_unbound_sources(core, row: dict, required_ids: set[str]) -> dict[str, dict] | None:
    """Verify a legacy row without ``source_provenance`` fail-closed across all shapes."""
    from ..maintenance.interview_detect import (  # noqa: PLC0415
        read_note_content_state as _read_state,
        rel_path as _rel_path,
    )

    shape = str(row.get("shape") or "")
    context = str(row.get("context") or "")
    if shape == "late" and context.strip() and not required_ids:
        return None
    raw_target = row.get("target")
    target = raw_target if isinstance(raw_target, dict) else {}
    target_id = str(target.get("id") or "")
    target_path = str(target.get("path") or "")
    verified: dict[str, dict] = {}
    for nid in required_ids:
        exp_path = target_path if nid == target_id else ""
        rec = _interview_note_record(core, nid, expected_path=exp_path)
        if rec is None:
            return None
        rp = _rel_path(core.vault, str(rec.get("path") or "")) if getattr(core, "vault", None) else str(rec.get("path") or "")
        state = _read_state(core, nid, rp)
        if state["drift"]:
            return None
        verified[nid] = state
    return verified


def _verify_interview_row(
    core, row: dict, *, require_provenance: bool = False,
) -> tuple[bool, str]:
    """Verify row freshness across all shapes and return ``(is_fresh, target_excerpt)``.

    The returned ``target_excerpt`` comes strictly from the verified content
    state so prompt rendering never reopens disk after the egress gate."""
    from ..maintenance.interview_detect import (  # noqa: PLC0415
        read_note_content_state as _read_state,
        rel_path as _rel_path,
    )

    required_ids = _required_source_ids(row)
    prov_map = row.get("source_provenance")
    if "source_provenance" in row:
        if not isinstance(prov_map, dict) or not prov_map:
            return False, ""
        verified = _verify_bound_provenance(core, prov_map, required_ids)
    else:
        if require_provenance and (required_ids or str(row.get("context") or "").strip()):
            return False, ""
        verified = _verify_unbound_sources(core, row, required_ids)
    if verified is None:
        return False, ""
    raw_target = row.get("target")
    target = raw_target if isinstance(raw_target, dict) else {}
    target_id = str(target.get("id") or "")
    target_path = str(target.get("path") or "").strip()
    if str(row.get("shape") or "") != "late" and target_id and target_path:
        if _interview_note_record(core, target_id, expected_path=target_path) is None:
            return False, ""
    t_state = verified.get(target_id)
    t_body = t_state.get("body") if t_state else None
    bodies = [str(s["body"]) for s in verified.values() if s.get("body") is not None]
    if not _context_matches_verified_bodies(
        str(row.get("shape") or ""),
        str(row.get("context") or ""),
        t_body,
        bodies,
        question=str(row.get("question") or ""),
    ):
        return False, ""
    for extra_id in _interview_row_ids(row) - set(verified):
        rec = _interview_note_record(core, extra_id)
        if rec is not None:
            rp = _rel_path(core.vault, str(rec.get("path") or "")) if getattr(core, "vault", None) else str(rec.get("path") or "")
            if _read_state(core, extra_id, rp)["drift"]:
                return False, ""
    excerpt = (
        re.sub(r"\s+", " ", str(t_state["body"])).strip()[:600]
        if t_state and t_state.get("body") is not None
        else ""
    )
    return True, excerpt


def _render_verified_prompt(
    vault, rows: list[dict], verified_excerpts: dict[str, str],
) -> str:
    """Render the phrasing-leg prompt strictly from verified in-memory content."""
    from .. import interview as _iv  # noqa: PLC0415

    header = _iv.phrase_prompt(vault, [])
    parts = [header.rstrip("\n"), ""] if header else []
    for i, r in enumerate(rows, 1):
        t = r["target"]
        parts.append(f"=== Q{i} key={r['key']} shape={r['shape']}")
        parts.append(f"target: [[{t['id']}]]")
        parts.append("evidence: " + "; ".join(
            f"[[{e['id']}]] ({e.get('date')})".strip()
            for e in r["evidence"]))
        excerpt = verified_excerpts.get(str(r.get("key") or ""), "")
        if excerpt:
            parts.append(f"excerpt of the target note: {excerpt}")
        if r.get("context"):
            parts.append(f"passage: {r['context']}")
        parts.append("options: " + "; ".join(
            f"action={o['action']}" for o in r["options"]))
        parts.append("")
    return "\n".join(parts)


def _interview_row_tier(core, row: dict) -> str:
    """Strictest classification across every note referenced by ``row`` and its
    recorded ``source_provenance``."""
    ids = _interview_row_ids(row)
    if not ids:
        return cls.DEFAULT_DENY_TIER
    raw_target = row.get("target")
    target = raw_target if isinstance(raw_target, dict) else {}
    target_id = str(target.get("id") or "")
    target_path = str(target.get("path") or "").strip()
    best = cls.TIERS[0]
    raw_prov = row.get("source_provenance")
    prov_map = raw_prov if isinstance(raw_prov, dict) else {}
    for prov in prov_map.values():
        tier = cls.normalize(prov.get("classification")) if isinstance(prov, dict) else cls.DEFAULT_DENY_TIER
        if cls.rank(tier) > cls.rank(best):
            best = tier
    for nid in ids:
        exp_path = target_path if nid == target_id else ""
        tier = _interview_note_tier(core, nid, expected_path=exp_path)
        if cls.rank(tier) > cls.rank(best):
            best = tier
            if best == cls.DEFAULT_DENY_TIER:
                break
    return best


def _gate_interview_rows(
    core,
    rows: list[dict],
    max_tier: str,
    *,
    state_rows_by_key: dict[str, dict] | None = None,
    require_provenance: bool = False,
) -> tuple[list[dict], dict, int, dict[str, str]]:
    """Reject stale/drifted rows, then filter fresh rows through the single
    egress chokepoint and return verified target excerpts for prompt rendering."""
    wrapped: list[dict] = []
    stale_rejected = 0
    lookup = state_rows_by_key or {}
    for row in rows:
        key = str(row.get("key") or "")
        full = lookup.get(key) or row
        ok, excerpt = _verify_interview_row(
            core, full, require_provenance=require_provenance,
        )
        if not ok:
            stale_rejected += 1
            continue
        wrapped.append({
            "_row": row,
            "_key": key,
            "_excerpt": excerpt,
            "classification": _interview_row_tier(core, full),
        })
    surfaced, report = _filter_dicts(wrapped, max_tier)
    excerpts = {item["_key"]: item["_excerpt"] for item in surfaced if item["_key"]}
    return [item["_row"] for item in surfaced], report, stale_rejected, excerpts


def _strictest_tier_value(tiers) -> str:
    best = cls.TIERS[0]
    for tier in tiers:
        norm = cls.normalize(tier)
        if cls.rank(norm) > cls.rank(best):
            best = norm
    return best


def _line_tier(core, line: str, key: str | None, key_tiers: dict[str, str]) -> str:
    base = key_tiers.get(key, cls.DEFAULT_DENY_TIER) if key else cls.DEFAULT_DENY_TIER
    tiers = [base]
    for match in _WIKILINK_RE.findall(str(line or "")):
        nid = _normalize_wikilink_id(match)
        if nid:
            tiers.append(_interview_note_tier(core, nid))
    return _strictest_tier_value(tiers)


def _gate_apply_receipt(
    core,
    receipt: dict,
    max_tier: str,
    *,
    key_tiers: dict[str, str],
    default_key: str | None = None,
) -> tuple[dict, dict]:
    """Gate ``--answer`` / ``--apply`` / ``--nightly`` receipt lines and failure
    messages through ``_filter_dicts``, keeping generic counts for withheld items."""
    raw_lines = list(receipt.get("lines") or [])
    line_keys = list(receipt.get("line_keys") or [])
    raw_failed = list(receipt.get("failed") or [])
    wrapped: list[dict] = []
    for idx, line in enumerate(raw_lines):
        key = str(line_keys[idx]) if idx < len(line_keys) else default_key
        wrapped.append({
            "_kind": "line",
            "text": line,
            "classification": _line_tier(core, str(line), key, key_tiers),
        })
    batch_tier = _strictest_tier_value(key_tiers.values()) if key_tiers else cls.DEFAULT_DENY_TIER
    for err in raw_failed:
        err_key = str(err).split(":", 1)[0].strip()
        tier = batch_tier if err_key == "record" else key_tiers.get(err_key, cls.DEFAULT_DENY_TIER)
        wrapped.append({"_kind": "failed", "text": err, "classification": tier})
    surfaced, report = _filter_dicts(wrapped, max_tier)
    out = {k: v for k, v in receipt.items() if k != "line_keys"}
    surfaced_lines = [item["text"] for item in surfaced if item["_kind"] == "line"]
    surfaced_failed = [item["text"] for item in surfaced if item["_kind"] == "failed"]
    withheld_lines = len(raw_lines) - len(surfaced_lines)
    withheld_failed = len(raw_failed) - len(surfaced_failed)
    if "lines" in receipt:
        out["lines"] = surfaced_lines
    if "failed" in receipt:
        out["failed"] = surfaced_failed
    if withheld_lines or withheld_failed:
        out["withheld_lines"] = withheld_lines
        out["withheld_failed"] = withheld_failed
        out["failed_total"] = len(raw_failed)
    return out, report


def _merge_egress_reports(reports: list[dict], max_tier: str) -> dict:
    if len(reports) == 1:
        return reports[0]
    by_tier: dict[str, int] = {}
    surfaced = withheld = 0
    hint = ""
    for rep in reports:
        surfaced += int(rep.get("surfaced") or 0)
        withheld += int(rep.get("withheld") or 0)
        for t, count in (rep.get("by_tier") or {}).items():
            by_tier[t] = by_tier.get(t, 0) + int(count)
        if rep.get("hint") and not hint:
            hint = str(rep["hint"])
    merged: dict = {
        "max_tier": max_tier,
        "surfaced": surfaced,
        "withheld": withheld,
        "by_tier": by_tier,
    }
    if withheld and hint:
        merged["hint"] = hint
    return merged


def _interview_text(out: dict) -> str:
    """The plain-text report for a non-JSON `brain interview` run."""
    egress_report = out.get("egress")
    if "open" in out:
        rows = out["open"]
        lines = [f"interview: {len(rows)} open question(s)"]
        for r in rows:
            lines.append(f"[{r['key']}] {r['shape']}: {r['question']}")
        if out.get("stale_rejected"):
            lines.append(f"interview: {out['stale_rejected']} stale row(s) withheld")
        if isinstance(egress_report, dict) and egress_report.get("withheld"):
            lines.append(_egress_footer(egress_report))
        return "\n".join(lines)
    a = out.get("apply") or out.get("answer") or {}
    g = out.get("generate") or {}
    failed_count = a.get("failed_total", len(a.get("failed") or []))
    text = (f"interview: applied {a.get('applied', 0)}, skipped {a.get('skipped', 0)}, "
            f"failed {failed_count}; asked {g.get('asked', 0)} "
            f"(room {(g.get('budget') or {}).get('room', 0)}), "
            f"detector errors {len(g.get('errors') or [])}")
    if isinstance(egress_report, dict) and egress_report.get("withheld"):
        text = f"{text}\n{_egress_footer(egress_report)}"
    return text


def _open_rows_by_key(state) -> dict[str, dict]:
    from .. import interview as _iv  # noqa: PLC0415

    if not isinstance(state, dict):
        return {}
    return {
        str(r["key"]): r for r in _iv.open_rows(state)
        if isinstance(r, dict) and r.get("key")
    }


def _emit_gated_answer_error(exc: ValueError, row_tier: str, max_tier: str) -> int:
    surfaced, _ = _filter_dicts(
        [{"error": str(exc), "classification": row_tier}], max_tier,
    )
    if surfaced:
        _emit(None, False, f"error: {surfaced[0]['error']}")
    else:
        _emit(None, False, "error: interview answer failed (1 item withheld above max-tier)")
    return 1


def _run_verified_answer(core, args, max_tier: str, today) -> tuple[int | None, dict | None, dict | None]:
    """Verify the stored row against authoritative sources before signing an answer."""
    from .. import interview as _iv  # noqa: PLC0415
    from ..maintenance import interview_apply as _ia  # noqa: PLC0415

    if not args.action:
        _emit(None, False, "error: --answer KEY requires --action ACTION")
        return 2, None, None
    rows_by_key = _open_rows_by_key(_iv.read_state(core.vault))
    ans_row = rows_by_key.get(args.answer)
    ans_tier = _interview_row_tier(core, ans_row) if ans_row is not None else cls.DEFAULT_DENY_TIER
    if ans_row is not None and args.action != _iv.SKIP:
        ok, _excerpt = _verify_interview_row(core, ans_row)
        if not ok:
            return _emit_gated_answer_error(
                ValueError("interview target failed verification against authoritative sources"),
                ans_tier,
                max_tier,
            ), None, None
    try:
        raw_ans = _ia.apply_answer(core, args.answer, args.action, args.note or "", today)
    except ValueError as exc:
        return _emit_gated_answer_error(exc, ans_tier, max_tier), None, None
    gated_ans, ans_rep = _gate_apply_receipt(
        core, raw_ans, max_tier,
        key_tiers={args.answer: ans_tier}, default_key=args.answer,
    )
    return None, gated_ans, ans_rep


def _apply_verified_answers(core, today, apply_fn) -> dict:
    import inspect as _inspect  # noqa: PLC0415

    if "verify_row" in _inspect.signature(apply_fn).parameters:
        return apply_fn(core, today, verify_row=lambda r: _verify_interview_row(core, r)[0])
    return apply_fn(core, today)


def _run_interview(args, ctx) -> int:
    import datetime as _dt                                    # noqa: PLC0415
    from pathlib import Path                                  # noqa: PLC0415

    from .. import interview as _iv                           # noqa: PLC0415
    from ..maintenance import interview_apply as _ia  # noqa: PLC0415
    from ..maintenance.interview_detect import DETECTORS                  # noqa: PLC0415

    core = ctx.core
    max_tier = getattr(args, "max_tier", None) or cls.DEFAULT_MAX_TIER
    today = _dt.date.fromisoformat(args.date) if args.date else None
    out: dict = {}
    egress_reports: list[dict] = []
    if args.answer is not None:
        err_rc, gated_ans, ans_rep = _run_verified_answer(core, args, max_tier, today)
        if err_rc is not None:
            return err_rc
        out["answer"] = gated_ans
        if ans_rep is not None:
            egress_reports.append(ans_rep)
    if args.apply or args.nightly:
        rows_by_key = _open_rows_by_key(_iv.read_state(core.vault))
        key_tiers = {k: _interview_row_tier(core, r) for k, r in rows_by_key.items()}
        raw_apply = _apply_verified_answers(core, today, _ia.apply_answers)
        gated_apply, apply_rep = _gate_apply_receipt(
            core, raw_apply, max_tier, key_tiers=key_tiers,
        )
        out["apply"] = gated_apply
        egress_reports.append(apply_rep)
    if args.generate or args.nightly:
        gen = _iv.generate(core, today, detectors=DETECTORS)
        out["generate"] = gen
        if args.prompt_out and gen["keys"]:
            rows = [r for r in _iv.open_rows(_iv.read_state(core.vault))
                    if r["key"] in gen["keys"]]
            rows, prompt_egress, stale_n, verified_excerpts = _gate_interview_rows(
                core, rows, max_tier, require_provenance=True,
            )
            egress_reports.append(prompt_egress)
            if stale_n:
                out["stale_rejected"] = out.get("stale_rejected", 0) + stale_n
            d = Path(args.prompt_out)
            d.mkdir(parents=True, exist_ok=True)
            (d / "prompt.txt").write_text(
                _render_verified_prompt(core.vault, rows, verified_excerpts),
                encoding="utf-8",
            )
            out["prompt"] = str(d / "prompt.txt")
    if not out:
        state = _iv.read_state(core.vault)
        rows_by_key = _open_rows_by_key(state)
        raw_rows = _iv.sheet_rows(state)
        surfaced_rows, egress_report, stale_n, _excerpts = _gate_interview_rows(
            core, raw_rows, max_tier, state_rows_by_key=rows_by_key,
        )
        out = {"open": surfaced_rows, "egress": egress_report}
        if stale_n:
            out["stale_rejected"] = stale_n
    elif egress_reports:
        out["egress"] = _merge_egress_reports(egress_reports, max_tier)
    if args.json:
        _emit(out, True)
        return 0
    _emit(None, False, _interview_text(out))
    return 0


_HANDLERS = {
    "inbox": _run_inbox,
    "retro": _run_retro,
    "interview": _run_interview,
}

COMMANDS = tuple(_HANDLERS)


def run(args, ctx) -> int:
    return _HANDLERS[args.cmd](args, ctx)
