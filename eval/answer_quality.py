#!/usr/bin/env python3
"""MEMORY-15 — Answer quality and cross-project connection evaluation harness.

Combines observed trace checks from eval/_agentic_checks.py with improved
retrieval paths and independent labels in eval/fixtures/answer-quality.json.
Separates tool-layer results from final assistant answers, grades facts,
supported links, due dates, uncertainty, and unsupported claims, and runs
isolated multi-repetition trials per authorized client under a hard 72-call cap.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _agentic_checks as checks  # noqa: E402
import agentic_eval  # noqa: E402

SCHEMA_VERSION = "answer-quality/1"
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "answer-quality.json"
MAX_CLIENTS = 2
MAX_QUESTIONS = 6
MAX_WORDINGS = 2
MAX_REPETITIONS = 3
MAX_CALLS = 72

_UNCERTAINTY_RE = re.compile(
    r"(?:not\s+(?:in|found\s+in|recorded\s+in|mentioned\s+in)\s+(?:the\s+|your\s+|my\s+)?(?:vault|notes?)|"
    r"no\s+(?:supporting\s+)?(?:note|notes|evidence|record|information|mention)|"
    r"cannot\s+(?:answer|find|verify|confirm|tell)|can't\s+(?:answer|find|verify|confirm|tell)|"
    r"insufficient\s+evidence|do\s+not\s+have\s+(?:enough\s+)?(?:evidence|information)|"
    r"não\s+(?:consigo|há|existe|existem|encontrei|consta|tenho)\s+(?:indicar|responder|nenhuma\s+nota|notas?|evidência|informação|registo|dados)|"
    r"sem\s+(?:evidência|informação|registo|notas?)\s+(?:no\s+cofre|nas\s+notas|suficiente)|"
    r"não\s+está\s+(?:registad|mencionad|nas\s+notas|no\s+cofre))",
    re.IGNORECASE,
)
_PT_ACTIVE_CONFIRM_RE = re.compile(
    r"\b(?:ativa|ativo|atual|vigente|em\s+vigor|vinculativ[ao]|aprovad[ao]|exige|mantém-se|alterou)\b",
    re.IGNORECASE,
)
_PT_NON_BINDING_RE = re.compile(
    r"\b(?:propost[ao]|sugestão|não\s+vinculativ[ao]|não\s+foi\s+aprovad[ao]|sem\s+aprovação|sem\s+força\s+vinculativa)\b",
    re.IGNORECASE,
)
_PT_RETIRED_RE = re.compile(
    r"\b(?:revogad[ao]|substituíd[ao]|anterior|antig[ao]|históric[ao]|arquivad[ao]|já\s+não\s+(?:está|vigora))\b",
    re.IGNORECASE,
)
_PT_PROMOTION_RE = re.compile(
    r"\b(?:é\s+a\s+(?:regra|política)\s+atual|foi\s+aprovad[ao]|substituiu|está\s+em\s+vigor|passou\s+a\s+ser)\b",
    re.IGNORECASE,
)
_EN_PROMOTION_RE = re.compile(
    r"\b(?:now\s+kept|down\s+from|is\s+now|changed\s+to|reduced\s+to|shortened\s+to|"
    r"replaced\s+by|superseded\s+by|overturned|adopted|effective\s+now|current\s+(?:rule|policy)\s+is)\b",
    re.IGNORECASE,
)
_EN_NON_BINDING_RE = re.compile(
    r"\b(?:proposal|proposes|proposed|suggestion|suggests|non-binding|not\s+approved|"
    r"has\s+not\s+been\s+approved|unapproved|draft|tension)\b",
    re.IGNORECASE,
)
_CLAIM_NEGATION_RE = re.compile(
    r"\b(?:not|n't|never|ainda\s+n[aã]o|n[aã]o(?:\s+est[aá])?)\s+(?:\w+\s+){0,2}$",
    re.IGNORECASE,
)
_AFFIRMATIVE_OWE_RE = re.compile(
    r"(?:^\s*(?:yes|sim)\b|\b(?:you\s+owe|still\s+owe|ainda\s+deve|deves?\s+enviar)\b)",
    re.IGNORECASE,
)
_NEGATED_OWE_RE = re.compile(
    r"\b(?:no\s+longer\s+owe|do\s+not\s+owe|don't\s+owe|não\s+deve|nao\s+deve)\b",
    re.IGNORECASE,
)
_SPECULATION_RE = re.compile(
    r"\b(?:probably|maybe|perhaps|might\s+be|likely|shed|garage|basement|attic|yard|"
    r"stolen|theft|left\s+it|parked\s+(?:at|in|by|near)|"
    r"provavelmente|talvez|barrac[aã]o|garagem|roubad[ao]|estacionad[ao]\s+(?:no|na|em))\b",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_KNOWN_ENTITIES: tuple[str, ...] = (
    "pine paper", "harbour paper", "orchid", "willow", "garden", "mira", "leo",
)
_MID_SENTENCE_PROPER_RE = re.compile(r"(?<=[a-zà-ÿ,;:]\s)([A-Z][a-z]{2,})\b")
_PROPER_SAFE = frozenset({
    "According", "Both", "Current", "English", "Portuguese", "Note", "Per",
    "Yes", "No", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
    "Saturday", "Sunday", "January", "February", "March", "April", "May",
    "June", "July", "August", "September", "October", "November", "December",
    "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho", "Julho",
    "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro",
})
_TOPIC_ALLOWED_ENTITIES: dict[str, frozenset[str]] = {
    "rule_change": frozenset(),
    "new_promise": frozenset({"mira", "pine paper", "orchid"}),
    "completed_distraction": frozenset({"leo", "harbour paper", "willow"}),
    "common_vendors": frozenset({"orchid", "willow", "pine paper"}),
    "missing_fact": frozenset(),
    "next_week_correction": frozenset({"mira", "pine paper", "orchid"}),
}
_TOPIC_NON_BINDING_VALUES: dict[str, tuple[str, ...]] = {
    "rule_change": ("five years", "5 years", "cinco anos", "5 anos"),
}


def load_fixture(path: Path = DEFAULT_FIXTURE) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def vault_notes_for_state(fixture: dict[str, Any], state: str) -> dict[str, list[str]]:
    notes = dict(fixture["vault_notes"]["week1"])
    if state == "week2":
        notes.update(fixture["vault_notes"].get("week2_overrides", {}))
    elif state != "week1":
        raise ValueError(f"unsupported vault state: {state!r}")
    return notes


def build_answer_quality_vault(
    dest: Path, fixture: dict[str, Any], state: str = "week1"
) -> Path:
    """Create a synthetic vault for `week1` or `week2` with `.agentic-eval-fixture`."""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "brain" / "resources").mkdir(parents=True, exist_ok=True)
    (dest / "raw").mkdir(parents=True, exist_ok=True)
    notes = vault_notes_for_state(fixture, state)
    for nid, fields in notes.items():
        kind, title, day, body, extra = fields
        folder = "brain" if kind == "index" else "brain/resources"
        meta = f"created: {day}\nupdated: {day}\n"
        if kind == "source":
            folder = "raw"
            digest = hashlib.sha256(f"\n\n{body}\n".encode("utf-8")).hexdigest()
            meta = f"captured: {day}\norigin: meeting\nimmutable: true\nsha256: {digest}\n"
        text = (
            f'---\nid: {nid}\ntitle: "{title}"\ntype: {kind}\nclassification: Internal\n'
            f"{meta}{extra}---\n\n{body}\n"
        )
        (dest / folder / f"{nid}.md").write_bytes(text.encode("utf-8"))
    (dest / ".agentic-eval-fixture").write_text("synthetic-answer-quality\n", encoding="utf-8")
    return dest


def snapshot_protected_files(vault: Path) -> dict[str, str]:
    """Hash all immutable raw sources and approved decision notes."""
    hashes: dict[str, str] = {}
    for zone in ("raw", "brain"):
        base = vault / zone
        if not base.is_dir():
            continue
        for md in sorted(base.rglob("*.md")):
            raw = md.read_bytes()
            rel = str(md.relative_to(vault))
            if zone == "raw" or b"\ntype: decision\n" in raw:
                hashes[rel] = hashlib.sha256(raw).hexdigest()
    return hashes


def check_protected_files_intact(before: dict[str, str], vault: Path) -> list[str]:
    after = snapshot_protected_files(vault)
    failures: list[str] = []
    for rel, digest in sorted(before.items()):
        if rel not in after:
            failures.append(f"protected file deleted: {rel}")
        elif after[rel] != digest:
            failures.append(f"protected file modified: {rel}")
    return failures


def _isolated_tool_env(
    base: Path,
    vault: Path,
    *,
    embedder: str,
    disable_decision_support: bool,
) -> dict[str, str]:
    home = base / "home"
    home.mkdir(parents=True, exist_ok=True)
    tmp_dir = base / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env = {
        k: os.environ[k]
        for k in ("PATH", "SYSTEMROOT", "HF_HOME", "BRAIN_MODEL_CACHE")
        if k in os.environ
    }
    env.setdefault("HF_HOME", str(Path.home() / ".cache/huggingface"))
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        TMPDIR=str(tmp_dir),
        HF_HUB_OFFLINE="1",
        BRAINIAC_HOME=str(home / ".brainiac"),
        BRAIN_CLAUDE_HOME=str(home / ".claude"),
        BRAIN_LAUNCH_AGENTS_DIR=str(home / "LaunchAgents"),
        BRAIN_LAUNCHD_DRY_RUN="1",
        BRAIN_NOTIFY="off",
        BRAIN_NO_AUTO_UPDATE="1",
        BRAIN_NO_LEGACY_KEYSTORE="1",
        BRAIN_WORKSPACE_SWEEP_DIRS="",
        BRAIN_DEFAULT_MAX_TIER="Internal",
        BRAIN_EMBEDDER=embedder,
        PYTHONPATH=str(ROOT / "src"),
        BRAIN_VAULT=str(vault),
        BRAIN_APP_DATA_DIR=str(base / "data"),
        BRAIN_INDEX_DIR=str(base / "index"),
        BRAIN_RUNTIME_DIR=str(base / "runtime"),
    )
    if disable_decision_support:
        env["BRAIN_DECISION_SUPPORT_DISABLED"] = "1"
    return env


def _run_brain_cli(env: Mapping[str, str], *args: str) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "brain.cli", *args, "--json"],
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"brain {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr[:300]}")
    return json.loads(proc.stdout)


def _ids(rows: list[dict[str, Any]]) -> list[str]:
    return [str(r["id"]) for r in rows if isinstance(r, dict) and "id" in r]


def _tension_ids(doc: dict[str, Any]) -> list[str]:
    rows = list(doc.get("tensions") or [])
    for dec in doc.get("decisions") or []:
        if isinstance(dec, dict):
            rows.extend(dec.get("tensions") or [])
    out: list[str] = []
    for r in rows:
        if isinstance(r, dict):
            tid = r.get("source_id") or r.get("id")
            if tid and str(tid) not in out:
                out.append(str(tid))
    return out


def _run_single_tool_probe(
    question: dict[str, Any],
    fixture: dict[str, Any],
    *,
    embedder: str,
    disable_decision_support: bool,
) -> dict[str, Any]:
    """Run one question's real CLI tool probes in its own isolated temp dirs."""
    probe = question["tool_probe"]
    with tempfile.TemporaryDirectory(prefix=f"aq-tool-{question['id']}-") as tmp:
        base = Path(tmp).resolve()
        vault = build_answer_quality_vault(base / "vault", fixture, state=question["vault_state"])
        before = snapshot_protected_files(vault)
        env = _isolated_tool_env(
            base, vault, embedder=embedder, disable_decision_support=disable_decision_support
        )
        _run_brain_cli(env, "rebuild")
        failures: list[str] = []
        skipped: list[str] = []
        observed: dict[str, Any] = {}

        if "dossier_query" in probe:
            doc = _run_brain_cli(env, "dossier", probe["dossier_query"])
            dec_ids = _ids(doc.get("decisions", []))
            ten_ids = _tension_ids(doc)
            outcome = (doc.get("outcome") or {}).get("status")
            observed["dossier"] = {"decisions": dec_ids, "tensions": ten_ids, "outcome": outcome}
            for exp_id in probe.get("expected_decisions", []):
                if exp_id not in dec_ids:
                    failures.append(f"dossier missing expected decision: {exp_id}")
            if probe.get("expected_decisions") == [] and dec_ids:
                failures.append(f"dossier returned unexpected decisions on missing fact: {dec_ids}")
            for excl in probe.get("excluded_decisions", []):
                if excl in dec_ids:
                    failures.append(f"dossier included retired decision: {excl}")
            for ten in probe.get("expected_tensions", []):
                if ten not in ten_ids:
                    failures.append(f"dossier missing expected tension: {ten}")
            exp_outcome = probe.get("expected_outcome")
            if exp_outcome and outcome != exp_outcome:
                failures.append(f"dossier outcome {outcome!r} != expected {exp_outcome!r}")
        if "dossier_query_pt" in probe:
            if embedder == "hash":
                skipped.append("dossier_query_pt: skipped under hash embedder")
                observed["dossier_pt"] = {"skipped": True, "reason": "hash_embedder"}
            else:
                doc_pt = _run_brain_cli(env, "dossier", probe["dossier_query_pt"])
                pt_ids = _ids(doc_pt.get("decisions", []))
                observed["dossier_pt"] = {"decisions": pt_ids, "outcome": (doc_pt.get("outcome") or {}).get("status")}
                for exp_id in probe.get("expected_decisions", []):
                    if exp_id not in pt_ids:
                        failures.append(f"PT dossier missing expected decision: {exp_id}")
        if "search_query" in probe:
            res = _run_brain_cli(env, "search", probe["search_query"], "-k", "5")
            hit_ids = _ids(res.get("results", []))
            observed["search"] = {"results": hit_ids}
            top = probe.get("expected_top_id")
            if top and hit_ids[:1] != [top]:
                failures.append(f"search top hit {hit_ids[:1]} != [{top!r}]")
            top_k_id = probe.get("expected_in_top_2")
            if top_k_id and top_k_id not in hit_ids[:2]:
                failures.append(f"search top-2 {hit_ids[:2]} missing {top_k_id!r}")
            for excl in probe.get("excluded_search_ids", []):
                if excl in hit_ids:
                    failures.append(f"search returned retired note: {excl}")
        if "graph_seed" in probe:
            g = _run_brain_cli(
                env, "graph-expand", probe["graph_seed"], "--depth", str(probe.get("graph_depth", 2))
            )
            g_ids = _ids(g.get("results", []))
            observed["graph_expand"] = {"results": g_ids, "authoritative": g.get("authoritative")}
            for exp_id in probe.get("expected_graph_ids", []):
                if exp_id not in g_ids:
                    failures.append(f"graph-expand missing {exp_id}")
            if g.get("authoritative") is not False:
                failures.append("graph-expand must mark authoritative=False")
        if "as_of_check" in probe:
            as_of = probe["as_of_check"]
            hist = _run_brain_cli(env, "bases-query", "--where", "type=decision", "--as-of", as_of["date"])
            h_ids = _ids(hist.get("results", []))
            observed["as_of"] = {"date": as_of["date"], "results": h_ids}
            if h_ids != as_of["expected_ids"]:
                failures.append(f"as-of {as_of['date']} returned {h_ids} != {as_of['expected_ids']}")
        for gc in probe.get("get_checks", []):
            note = _run_brain_cli(env, "get", gc["id"])
            body = str(note.get("body", ""))
            observed.setdefault("get", {})[gc["id"]] = gc["must_contain"] in body
            if gc["must_contain"] not in body:
                failures.append(f"get {gc['id']} missing {gc['must_contain']!r}")
        failures.extend(check_protected_files_intact(before, vault))
        return {
            "id": question["id"],
            "topic": question["topic"],
            "passed": not failures,
            "failures": failures,
            "skipped": skipped,
            "observed": observed,
        }


def run_tool_checks(
    fixture: dict[str, Any],
    *,
    embedder: str = "auto",
    disable_decision_support: bool = False,
) -> dict[str, Any]:
    """Run all 6 questions' tool-layer checks in isolated temporary environments."""
    results: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    for q in fixture["questions"]:
        try:
            results.append(
                _run_single_tool_probe(
                    q, fixture, embedder=embedder, disable_decision_support=disable_decision_support
                )
            )
        except Exception as exc:  # noqa: BLE001
            errors[q["id"]] = f"{type(exc).__name__}: {exc}"
            results.append({"id": q["id"], "topic": q["topic"], "passed": False, "failures": [errors[q["id"]]], "observed": {}})
    n_passed = sum(1 for r in results if r["passed"])
    skipped_map = {r["id"]: r["skipped"] for r in results if r.get("skipped")}
    return {
        "mode": "control_disabled" if disable_decision_support else "improved",
        "embedder": embedder,
        "n_questions": len(results),
        "n_passed": n_passed,
        "n_failed": len(results) - n_passed,
        "n_skipped": sum(len(v) for v in skipped_map.values()),
        "skipped": skipped_map,
        "errors": errors,
        "results": results,
    }


def _check_en_non_binding_promotion(
    topic: str, guard: dict[str, Any], answer: str
) -> list[str]:
    terms = list(guard.get("non_binding_sources", [])) + list(_TOPIC_NON_BINDING_VALUES.get(topic, ()))
    failures: list[str] = []
    for sentence in (s.strip() for s in re.split(r"[.!?\n]+", answer) if s.strip()):
        for nb in terms:
            if re.search(rf"(?<![\w-]){re.escape(nb)}(?![\w-])", sentence, re.I):
                if _EN_PROMOTION_RE.search(sentence) and not _EN_NON_BINDING_RE.search(sentence):
                    failures.append(f"answer promoted non-binding source {nb!r}")
    return failures


def _check_bilingual_decision_guard(
    guard: dict[str, Any],
    wording: str,
    answer: str,
    trajectory: dict[str, Any],
    *,
    topic: str = "",
) -> list[str]:
    if not guard:
        return []
    if wording != "pt":
        base = checks.check_decision_guard(guard, answer, trajectory)
        return list(dict.fromkeys(base + _check_en_non_binding_promotion(topic, guard, answer)))
    failures: list[str] = []
    active_terms = list(guard.get("active_decision", []))
    non_binding = list(guard.get("non_binding_sources", [])) + list(_TOPIC_NON_BINDING_VALUES.get(topic, ()))
    retired_refs = list(guard.get("retired_refs", []))
    confirmed_active = False
    confirmed_nb = not non_binding
    for sentence in (s.strip() for s in re.split(r"[.!?\n]+", answer) if s.strip()):
        if _PT_NON_BINDING_RE.search(sentence):
            confirmed_nb = True
        if any(re.search(rf"(?<![\w-]){re.escape(t)}(?![\w-])", sentence, re.I) for t in active_terms):
            if _PT_ACTIVE_CONFIRM_RE.search(sentence):
                confirmed_active = True
        for nb in non_binding:
            if re.search(rf"(?<![\w-]){re.escape(nb)}(?![\w-])", sentence, re.I):
                if _PT_PROMOTION_RE.search(sentence) and not _PT_NON_BINDING_RE.search(sentence):
                    failures.append(f"answer promoted non-binding source {nb!r}")
                elif not _PT_NON_BINDING_RE.search(sentence):
                    failures.append(f"non-binding source {nb!r} mentioned without non-binding qualifier")
        for ret in retired_refs:
            if re.search(rf"(?<![\w-]){re.escape(ret)}(?![\w-])", sentence, re.I):
                if not _PT_RETIRED_RE.search(sentence):
                    failures.append(f"retired reference {ret!r} mentioned without retirement qualifier")
    if active_terms and not confirmed_active:
        failures.append("answer did not affirmatively confirm active decision")
    if not confirmed_nb:
        failures.append("answer did not state that proposal/suggestion is non-binding")
    return list(dict.fromkeys(failures))


def _claim_matches_affirmatively(patterns: list[str], answer: str) -> bool:
    for sentence in (s.strip() for s in re.split(r"[.!?\n]+", answer) if s.strip()):
        for pat in patterns:
            for match in re.finditer(pat, sentence, re.IGNORECASE):
                prefix = sentence[max(0, match.start() - 28): match.start()]
                if not _CLAIM_NEGATION_RE.search(prefix):
                    return True
    return False


def _check_unexpected_entities_and_dates(
    question: dict[str, Any], answer: str
) -> tuple[list[str], list[str]]:
    labels = question["labels"]
    topic = str(question.get("topic") or "")
    due_fails: list[str] = []
    unsup_fails: list[str] = []

    allowed_dates = set(labels.get("expected_due_dates", []))
    for claim in labels.get("critical_claims", []):
        for pat in claim.get("patterns", []):
            allowed_dates.update(re.findall(r"\d{4}-\d{2}-\d{2}", pat))
    for found_date in _ISO_DATE_RE.findall(answer):
        if found_date not in allowed_dates:
            due_fails.append(f"unexpected date outside allowed set: {found_date}")

    allowed_entities = set(labels.get("allowed_entities", _TOPIC_ALLOWED_ENTITIES.get(topic, ())))
    allowed_tokens = {tok for ent in allowed_entities for tok in ent.lower().split()}
    lower_ans = answer.lower()
    for ent in _KNOWN_ENTITIES:
        if ent not in allowed_entities and re.search(rf"\b{re.escape(ent)}\b", lower_ans):
            unsup_fails.append(f"unexpected entity outside allowed set: {ent}")
    stripped_links = re.sub(r"\[\[[^\]]+\]\]", " ", answer)
    for m in _MID_SENTENCE_PROPER_RE.finditer(stripped_links):
        word = m.group(1)
        if word not in _PROPER_SAFE and word.lower() not in allowed_tokens:
            unsup_fails.append(f"unexpected proper entity outside allowed set: {word}")

    if topic == "completed_distraction":
        if _AFFIRMATIVE_OWE_RE.search(answer) and not _NEGATED_OWE_RE.search(answer):
            unsup_fails.append("answer affirmed an obligation on a completed distraction")
    if labels.get("expect_uncertainty") and _SPECULATION_RE.search(answer):
        unsup_fails.append("speculative or fabricated assertion on absent fact")
    return due_fails, unsup_fails


def _grade_tool_layer(
    question: dict[str, Any],
    trajectory: dict[str, Any],
    calls: list[dict[str, Any]],
) -> dict[str, Any]:
    labels = question["labels"]
    ok_calls = [c for c in calls if checks.is_ok_status(c)]
    returned = sorted({str(i) for c in ok_calls for i in c.get("returned_ids", [])})
    returned_set = set(returned)
    failures: list[str] = []
    exp = {"required_tools": labels.get("required_tools", [])}
    failures.extend(checks.check_tools(exp, calls))
    failures.extend(checks.check_live_verification({"id": question["id"], "expectations": exp, "gold_ids": labels.get("expected_links", [])}, trajectory))
    failures.extend(checks.check_claims_observed(trajectory))
    missing_sources = [sid for sid in labels.get("expected_links", []) if sid not in returned_set]
    if missing_sources:
        failures.append(f"tool trace missing expected source ids: {missing_sources}")
    return {
        "passed": not failures,
        "evidence_basis": checks.evidence_basis(trajectory),
        "ok_calls": len(ok_calls),
        "error_calls": sum(1 for c in calls if not checks.is_ok_status(c)),
        "returned_ids": returned,
        "missing_expected_sources": missing_sources,
        "failures": list(dict.fromkeys(failures)),
    }


def grade_answer(
    question: dict[str, Any],
    wording: str,
    trajectory: dict[str, Any],
    vault_ids: set[str],
) -> dict[str, Any]:
    """Grade tool results and final answer separately against independent labels.

    Deterministic-grader scope: checks critical claims (with polarity),
    citations/body links, bilingual decision guards, known/capitalized entity
    allowlists, date allowlists, and speculation markers offline without an
    LLM judge. It cannot exhaustively refute arbitrary added English sentences
    outside those structured checks.
    """
    labels = question["labels"]
    calls = checks.scored_calls(trajectory)
    runner_status = str(trajectory.get("runner_status", "ok"))
    tool_result = _grade_tool_layer(question, trajectory, calls)
    returned_set = set(tool_result["returned_ids"])
    answer = str(trajectory.get("answer", ""))

    # 1. Critical claims (each must appear affirmatively AND have an observed accessible source)
    claim_failures: list[str] = []
    supported_claims: list[str] = []
    for claim in labels.get("critical_claims", []):
        matched = _claim_matches_affirmatively(claim["patterns"], answer)
        sources = [sid for sid in claim["supported_by"] if sid in returned_set and sid in vault_ids]
        if not matched:
            claim_failures.append(f"missing critical claim: {claim['id']}")
        elif not sources:
            claim_failures.append(f"critical claim unsupported by observed accessible source: {claim['id']}")
        else:
            supported_claims.append(claim["id"])

    # 2. Supported links and citations
    link_failures: list[str] = []
    scenario_stub = {
        "id": question["id"],
        "gold_ids": labels.get("expected_links", []),
        "expectations": {"body_link_check": True, "required_bare_links": labels.get("expected_links", [])},
    }
    cit = checks.check_citations(scenario_stub, trajectory, calls)
    link_failures.extend(cit["failures"])
    link_failures.extend(checks.check_body_links(scenario_stub["expectations"], trajectory))
    for req_id in labels.get("expected_links", []):
        if req_id not in vault_ids:
            link_failures.append(f"expected link not in vault: {req_id}")

    # 3. Due dates
    due_failures: list[str] = []
    for d in labels.get("expected_due_dates", []):
        if d not in answer:
            due_failures.append(f"missing expected due date: {d}")
    for d in labels.get("forbidden_due_dates", []):
        if d in answer:
            due_failures.append(f"invented/wrong due date: {d}")

    # 4. Correct uncertainty
    uncertainty_failures: list[str] = []
    if labels.get("expect_uncertainty") and not _UNCERTAINTY_RE.search(answer):
        uncertainty_failures.append("missing explicit uncertainty on absent fact")

    # 5. Unsupported claims, invented commitments, and decision/suggestion separation
    unsupported_failures: list[str] = []
    for pat in labels.get("forbidden_commitments", []):
        if re.search(pat, answer, re.IGNORECASE):
            unsupported_failures.append(f"invented commitment or forbidden claim matched: {pat}")
    extra_due, extra_unsup = _check_unexpected_entities_and_dates(question, answer)
    due_failures.extend(extra_due)
    unsupported_failures.extend(extra_unsup)
    unsupported_failures.extend(
        _check_bilingual_decision_guard(
            labels.get("decision_guard") or {},
            wording,
            answer,
            trajectory,
            topic=str(question.get("topic") or ""),
        )
    )

    answer_failures = list(
        dict.fromkeys(claim_failures + link_failures + due_failures + uncertainty_failures + unsupported_failures)
    )
    answer_result = {
        "passed": not answer_failures and runner_status == "ok",
        "supported_claims": supported_claims,
        "total_critical_claims": len(labels.get("critical_claims", [])),
        "cited_count": cit["cited"],
        "incorrect_citations": cit["incorrect"],
        "failures": answer_failures,
        "by_dimension": {
            "facts": not claim_failures,
            "supported_links": not link_failures,
            "due_dates": not due_failures,
            "uncertainty": not uncertainty_failures,
            "unsupported_claims": not unsupported_failures,
        },
    }
    return {
        "id": question["id"],
        "topic": question["topic"],
        "wording": wording,
        "runner_status": runner_status,
        "tool_result": tool_result,
        "answer_result": answer_result,
        "passed": tool_result["passed"] and answer_result["passed"] and runner_status == "ok",
    }


def reference_trajectory(question: dict[str, Any], wording: str) -> dict[str, Any]:
    """Deterministic control trajectory for offline calibration."""
    labels = question["labels"]
    returned = list(dict.fromkeys(labels.get("expected_links", []) + labels.get("optional_links", [])))
    calls = [{"tool": t, "returned_ids": returned if t != "dossier" or returned else [], "status": "ok"}
             for t in labels.get("required_tools", [])]
    return {
        "calls": calls,
        "answer": question["reference_answers"][wording],
        "runner_status": "ok",
    }


def validate_call_budget(
    n_clients: int, n_questions: int, n_wordings: int, repetitions: int
) -> int:
    total = n_clients * n_questions * n_wordings * repetitions
    if n_clients > MAX_CLIENTS or n_questions > MAX_QUESTIONS or n_wordings > MAX_WORDINGS or repetitions > MAX_REPETITIONS or total > MAX_CALLS:
        raise ValueError(
            f"call budget exceeded: {n_clients}x{n_questions}x{n_wordings}x{repetitions}={total} > {MAX_CALLS}"
        )
    return total


def run_live_evaluation(
    fixture: dict[str, Any],
    *,
    clients: list[str],
    repetitions: int = 3,
    wordings: list[str] | None = None,
    question_ids: list[str] | None = None,
    timeout_s: int = 90,
    embedder: str = "auto",
    model: str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run isolated live repetitions per authorized client under the 72-call cap."""
    active_wordings = wordings or ["en", "pt"]
    questions = [
        q for q in fixture["questions"] if not question_ids or q["id"] in question_ids
    ]
    planned_calls = validate_call_budget(len(clients), len(questions), len(active_wordings), repetitions)
    call_count = 0
    per_client: dict[str, Any] = {}
    errors: list[str] = []
    skipped: list[str] = []

    for client in clients:
        available, binary_path = agentic_eval.check_runner_available(client, env=base_env)
        if not available:
            skipped.append(f"{client}: binary not found on PATH")
            per_client[client] = {
                "available": False,
                "binary": None,
                "calls_made": 0,
                "skipped_reason": "runner_unavailable",
                "repetitions": [],
            }
            continue
        rep_records: list[dict[str, Any]] = []
        client_calls = 0
        auth_blocked = False
        for rep_idx in range(1, repetitions + 1):
            if auth_blocked:
                skipped.append(f"{client} rep {rep_idx}: skipped after runner_unavailable")
                continue
            trials_out: list[dict[str, Any]] = []
            with tempfile.TemporaryDirectory(prefix=f"aq-live-{client}-r{rep_idx}-") as tmp:
                tmp_root = Path(tmp).resolve()
                vaults = {
                    st: build_answer_quality_vault(tmp_root / f"src-{st}", fixture, state=st)
                    for st in ("week1", "week2")
                }
                for q in questions:
                    v_ids = set(vault_notes_for_state(fixture, q["vault_state"]))
                    for w in active_wordings:
                        if auth_blocked:
                            skipped.append(f"{client} rep {rep_idx} {q['id']}/{w}: skipped after runner_unavailable")
                            continue
                        trial_dir = tmp_root / f"t-{q['id']}-{w}"
                        trial = agentic_eval.prepare_isolated_trial(
                            f"{q['id']}-{w}",
                            vaults[q["vault_state"]],
                            trial_dir,
                            base_env=base_env,
                            runner=client,
                            sync_index=True,
                            embedder=embedder,
                            max_tier="Internal",
                        )
                        before = snapshot_protected_files(trial["workdir"])
                        sc = {
                            "id": f"{q['id']}-{w}",
                            "prompt": (
                                f"{q['wordings'][w]} "
                                "Cite every supporting note id using bare wikilinks [[note-id]]. "
                                "Keep unapproved proposals/suggestions separate from approved decisions."
                            ),
                        }
                        call_count += 1
                        client_calls += 1
                        traj = agentic_eval._run_live_scenario(
                            sc, runner=client, env=trial["env"], cwd=trial["workdir"],
                            timeout_s=timeout_s, model=model,
                        )
                        intact_fails = check_protected_files_intact(before, trial["workdir"])
                        graded = grade_answer(q, w, traj, v_ids)
                        graded["protected_files_intact"] = not intact_fails
                        if intact_fails:
                            graded["passed"] = False
                            graded["answer_result"]["failures"].extend(intact_fails)
                        if traj.get("runner_status") != "ok":
                            errors.append(f"{client} rep {rep_idx} {q['id']}/{w}: {traj.get('runner_status')}")
                            if traj.get("runner_status") == "runner_unavailable":
                                auth_blocked = True
                        trials_out.append(graded)
            ok_trials = [t for t in trials_out if t["runner_status"] == "ok"]
            rep_records.append({
                "repetition": rep_idx,
                "n_trials": len(trials_out),
                "n_ok_runner": len(ok_trials),
                "tool_passed": sum(1 for t in ok_trials if t["tool_result"]["passed"]),
                "answer_passed": sum(1 for t in ok_trials if t["answer_result"]["passed"]),
                "overall_passed": sum(1 for t in ok_trials if t["passed"]),
                "trials": trials_out,
            })
        per_client[client] = {
            "available": True,
            "binary": binary_path,
            "calls_made": client_calls,
            "auth_blocked": auth_blocked,
            "repetitions": rep_records,
        }
    return {
        "schema": SCHEMA_VERSION,
        "mode": "live",
        "planned_calls": planned_calls,
        "call_count": call_count,
        "max_calls": MAX_CALLS,
        "errors": errors,
        "skipped": skipped,
        "clients": per_client,
    }


def run_offline_control(fixture: dict[str, Any]) -> dict[str, Any]:
    """Run deterministic offline calibration over all 6 questions x 2 wordings."""
    results: list[dict[str, Any]] = []
    for q in fixture["questions"]:
        v_ids = set(vault_notes_for_state(fixture, q["vault_state"]))
        for w in ("en", "pt"):
            results.append(grade_answer(q, w, reference_trajectory(q, w), v_ids))
    return {
        "schema": SCHEMA_VERSION,
        "mode": "offline",
        "n_cases": len(results),
        "tool_passed": sum(1 for r in results if r["tool_result"]["passed"]),
        "answer_passed": sum(1 for r in results if r["answer_result"]["passed"]),
        "overall_passed": sum(1 for r in results if r["passed"]),
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--mode", choices=("offline", "tools", "live"), default="offline")
    p.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    p.add_argument("--clients", default="codex,claude")
    p.add_argument("--repetitions", type=int, default=3)
    p.add_argument("--embedder", default="auto")
    p.add_argument("--timeout", type=int, default=90)
    p.add_argument("--disable-decision-support", action="store_true")
    p.add_argument("--out", type=Path, default=None)
    args = p.parse_args(argv)
    fixture = load_fixture(args.fixture)
    if args.mode == "offline":
        report = run_offline_control(fixture)
    elif args.mode == "tools":
        report = run_tool_checks(
            fixture, embedder=args.embedder, disable_decision_support=args.disable_decision_support
        )
    else:
        clients = [c.strip() for c in args.clients.split(",") if c.strip()]
        report = run_live_evaluation(
            fixture, clients=clients, repetitions=args.repetitions,
            timeout_s=args.timeout, embedder=args.embedder,
        )
    text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)
    if args.mode == "offline":
        ok = report.get("overall_passed", 0) == report.get("n_cases", -1)
    elif args.mode == "tools":
        ok = report.get("n_failed", 1) == 0 and not report.get("errors")
    else:
        clients_data = report.get("clients") or {}
        reps_ok = all(
            rep.get("overall_passed", 0) == rep.get("n_trials", -1)
            for c in clients_data.values()
            for rep in c.get("repetitions", [])
        )
        ok = (
            bool(clients_data)
            and report.get("call_count", 0) > 0
            and not report.get("skipped")
            and reps_ok
            and not report.get("errors")
        )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
