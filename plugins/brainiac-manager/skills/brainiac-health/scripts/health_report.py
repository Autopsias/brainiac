#!/usr/bin/env python3
"""brainiac-health (OBS-03): one on-demand readout across every registered
HOST vault — doctor's surface checks, the two heartbeats (maintain +
synthesis), this week's trend deltas, quarantine growth, last synthesis
cost, and open hot-queue items — instead of assembling it from four
commands by hand.

Stdlib-only (no third-party deps), so it runs under whatever ``python3`` is
on PATH regardless of which channel installed the ``brain`` CLI (uv tool /
pipx / pip --user / editable venv). It never reimplements the trend-
regression algorithm — that stays owned by ``brain.maintenance.health_trend``
(and its siblings) and is invoked, not re-derived, per the S03 context
bundle's explicit instruction.

Usage:
    python3 health_report.py                 # every registered host vault
    python3 health_report.py <vault> [...]   # override/add specific vaults
"""
from __future__ import annotations

import datetime
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

TREND_LOOKBACK_DAYS = 7
HOT_QUEUE_TAIL_ENTRIES = 8


# ---------------------------------------------------------------------------
# Repo-fallback detection (S02 context bundle, HARDENED note): the installed
# `brain` package may be a STALE build that predates the OBS-01 trend
# helpers (read_health_history / read_sparse_history / health_trend). If a
# checkout of this repo is discoverable from this script's own location,
# prefer its `src/` on sys.path so the skill reflects the real, current
# engine even before the next `pip install`; otherwise fall back to whatever
# is actually installed. maintenance.py + config.py + brain/__init__.py are
# all pure-stdlib, so a bare system python3 can import them either way.
# ---------------------------------------------------------------------------
def _find_repo_src(start: Path) -> Path | None:
    cur = start.resolve()
    for _ in range(8):
        if (cur / "pyproject.toml").is_file() and (cur / "src" / "brain").is_dir():
            return cur / "src"
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def _clear_brain_modules() -> None:
    for mod in list(sys.modules):
        if mod == "brain" or mod.startswith("brain."):
            del sys.modules[mod]


def _try_import_maintenance() -> Any | None:
    try:
        import brain.maintenance as m  # noqa: PLC0415
    except ImportError:
        return None
    return m if hasattr(m, "health_trend") else None


def _venv_site_packages(brain_exe: str) -> Path | None:
    """This script runs under whatever bare ``python3`` invoked it, which is
    very likely NOT the isolated venv `brain` itself was installed into (uv
    tool / pipx both create their own venv, off the ambient Python path). If
    the plain import above can't see ``brain`` at all, read the ``brain``
    launcher's own shebang to find that venv's site-packages and add it to
    ``sys.path`` — the maintenance module is pure stdlib, so a different
    interpreter reading its .py source works fine, only compiled-extension
    packages would need the exact matching interpreter."""
    try:
        with Path(brain_exe).open(encoding="utf-8", errors="ignore") as fh:
            first_line = fh.readline().strip()
    except OSError:
        return None
    if not first_line.startswith("#!"):
        return None
    interp = Path(first_line[2:].strip())
    venv_root = interp.parent.parent  # <venv>/bin/pythonX.Y -> <venv>
    if sys.platform == "win32":
        candidate = venv_root / "Lib" / "site-packages"
        return candidate if candidate.is_dir() else None
    lib_dir = venv_root / "lib"
    if not lib_dir.is_dir():
        return None
    for child in sorted(lib_dir.glob("python*")):
        sp = child / "site-packages"
        if sp.is_dir():
            return sp
    return None


def _load_maintenance(brain_exe: str | None) -> tuple[Any | None, str]:
    """Returns (module_or_None, source_label). Prefers a discoverable repo
    checkout over whatever's already importable, since the repo copy is the
    one guaranteed to carry the current helpers during this hardening
    effort; falls back to the plain import, then to `brain`'s own venv
    site-packages (for isolated-venv channels a bare python3 can't see on
    its own). Never raises — a caller sees ``None`` and degrades the trend/
    heartbeat section instead of crashing the whole readout."""
    repo_src = _find_repo_src(Path(__file__))
    if repo_src is not None:
        sys.path.insert(0, str(repo_src))
        _clear_brain_modules()
        m = _try_import_maintenance()
        if m is not None:
            return m, f"repo checkout ({repo_src.parent})"

    m = _try_import_maintenance()
    if m is not None:
        return m, "installed package"

    venv_checked = None
    if brain_exe:
        venv_checked = _venv_site_packages(brain_exe)
        if venv_checked is not None:
            sys.path.insert(0, str(venv_checked))
            _clear_brain_modules()
            m = _try_import_maintenance()
            if m is not None:
                return m, f"brain's own venv ({venv_checked})"

    if venv_checked is not None:
        return None, (f"unavailable — no repo checkout found, and the installed package "
                       f"at {venv_checked} is missing the OBS-01 trend helpers "
                       f"(read_health_history/health_trend) — needs a real upgrade, not a path fix")
    return None, ("unavailable — no repo checkout found, the installed package is "
                  "missing the OBS-01 trend helpers, and brain's own venv "
                  "site-packages could not be resolved")


# ---------------------------------------------------------------------------
# Host vault registry (~/.brainiac/workspaces.json). Reuses
# tools/workspace_registry.py's reader when a repo checkout is discoverable
# (same pattern src/brain/doctor/'s own registry check uses); falls back to
# a plain read of the JSON file otherwise — never raises, an unreadable/
# missing registry just means "no vaults found".
# ---------------------------------------------------------------------------
def _registered_host_vaults() -> list[str]:
    repo_src = _find_repo_src(Path(__file__))
    if repo_src is not None:
        tools_dir = repo_src.parent / "tools"
        if (tools_dir / "workspace_registry.py").is_file():
            sys.path.insert(0, str(tools_dir))
            try:
                import workspace_registry as _wr  # noqa: PLC0415

                entries = _wr.list_entries(target="host")
                return sorted({e["vault_path"] for e in entries})
            except Exception:  # fail-open: registry import is optional; falls through to the JSON file  # noqa: BLE001 — falls through to reading the registry JSON file
                pass
    registry_path = Path.home() / ".brainiac" / "workspaces.json"
    try:
        data = json.loads(registry_path.read_text(encoding="utf-8"))
    except OSError:
        return []
    except ValueError:
        return []
    entries = data.get("entries", []) if isinstance(data, dict) else []
    return sorted({e["vault_path"] for e in entries
                   if isinstance(e, dict) and e.get("target") == "host" and e.get("vault_path")})


# ---------------------------------------------------------------------------
# brain CLI subprocess helpers
# ---------------------------------------------------------------------------
def _format_subprocess_error(proc: subprocess.CompletedProcess[str]) -> str:
    """Format a subprocess failure into a non-empty error string."""
    stderr = (proc.stderr or "").strip()
    if stderr:
        if "\ufffd" in stderr:
            return f"exit {proc.returncode}: {stderr}"[:500]
        return stderr[:500]
    stdout = (proc.stdout or "").strip()
    if stdout:
        return f"exit {proc.returncode}: {stdout}"[:500]
    return f"exit {proc.returncode}"


def _run_brain_json(
    brain_exe: str,
    vault: str,
    *args: str,
    accept_nonzero: Callable[[int, dict[str, Any]], bool] | None = None,
) -> tuple[dict | None, str | None]:
    """Run ``brain --vault <vault> <args> --json`` and fail closed on errors.

    Every non-zero exit (and any payload with a truthy top-level ``error``)
    returns a non-empty failure string unless ``accept_nonzero(returncode,
    parsed)`` proves the payload itself carries actionable findings.
    """
    try:
        proc = subprocess.run(
            [brain_exe, "--vault", vault, *args, "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    try:
        parsed = json.loads(proc.stdout)
    except ValueError:
        return None, _format_subprocess_error(proc)
    if not isinstance(parsed, dict):
        if proc.returncode != 0:
            return None, _format_subprocess_error(proc)
        return None, f"expected JSON object, got {type(parsed).__name__}"
    if parsed.get("error"):
        return None, _format_subprocess_error(proc)
    if proc.returncode != 0 and not (
        accept_nonzero is not None and accept_nonzero(proc.returncode, parsed)
    ):
        return None, _format_subprocess_error(proc)
    return parsed, None


# ---------------------------------------------------------------------------
# Deltas table — a plain "latest vs ~7 days ago" snapshot comparison. This is
# deliberately NOT the regression-detection algorithm (thresholds, daily
# bucketing reducers, span-gating all stay in health_trend) — just picking
# two display points for a human-readable table.
# ---------------------------------------------------------------------------
def _record_day(rec: dict) -> datetime.date | None:
    try:
        return datetime.date.fromisoformat(str(rec.get("ts") or "")[:10])
    except ValueError:
        return None


def _gauge_delta(history: list[dict], metric: str, today: datetime.date) -> dict:
    """Latest value vs. the value from the closest record at/before 7 days
    ago (falls back to the oldest record available, reporting the real gap)."""
    dated = sorted(
        ((_record_day(r), r.get(metric)) for r in history if _record_day(r) is not None),
        key=lambda x: x[0],
    )
    dated = [(d, v) for d, v in dated if v is not None]
    if len(dated) < 2:
        return {"current": dated[-1][1] if dated else None, "baseline": None, "lookback_days": None}
    current = dated[-1][1]
    target = today - datetime.timedelta(days=TREND_LOOKBACK_DAYS)
    at_or_before = [dv for dv in dated[:-1] if dv[0] <= target]
    baseline_day, baseline_val = (at_or_before[-1] if at_or_before else dated[0])
    return {"current": current, "baseline": baseline_val,
            "lookback_days": (dated[-1][0] - baseline_day).days}


def _sparse_delta(history: list[dict], sparse_history: list[dict], metric: str) -> dict:
    """Same idea as health_trend's own golden_score handling: last non-null
    vs. previous non-null, from the union of main + sparse history."""
    merged: dict[str, dict] = {}
    for r in list(history) + list(sparse_history):
        if r.get(metric) is None:
            continue
        rid = str(r.get("run_id") or r.get("ts"))
        merged[rid] = r
    points = sorted(merged.values(), key=lambda r: str(r.get("ts") or ""))
    if not points:
        return {"current": None, "baseline": None, "lookback_days": None}
    current = points[-1][metric]
    if len(points) < 2:
        return {"current": current, "baseline": None, "lookback_days": None}
    baseline = points[-2][metric]
    try:
        d1 = _record_day(points[-1])
        d0 = _record_day(points[-2])
        lookback = (d1 - d0).days if d1 and d0 else None
    except Exception:  # fail-open: unreadable record day leaves lookback unknown  # noqa: BLE001 — sets lookback to None so the report still renders
        lookback = None
    return {"current": current, "baseline": baseline, "lookback_days": lookback}


def _arrow(current: Any, baseline: Any) -> str:
    if not isinstance(current, (int, float)) or not isinstance(baseline, (int, float)):
        return ""
    if current > baseline:
        return "up"
    if current < baseline:
        return "down"
    return "flat"


def _fmt(v: Any) -> str:
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:.2f}" if v < 100 else f"{v:.0f}"
    return str(v)


def _row_text(label: str, d: dict) -> str:
    cur, base = d["current"], d["baseline"]
    if base is None:
        return f"  {label:<16} current {_fmt(cur):>10}   baseline n/a (insufficient history)"
    arrow = _arrow(cur, base)
    pct = ""
    if isinstance(cur, (int, float)) and isinstance(base, (int, float)) and base:
        pct = f"  ({(cur - base) / base * 100:+.1f}%)"
    return (f"  {label:<16} current {_fmt(cur):>10}   ~{d['lookback_days']}d ago "
            f"{_fmt(base):>10}   [{arrow}]{pct}")


# ---------------------------------------------------------------------------
# Per-vault report
# ---------------------------------------------------------------------------
def _hot_queue_tail(vault: Path, n: int = HOT_QUEUE_TAIL_ENTRIES) -> list[str]:
    path = vault / ".brain" / "memory" / "hot.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    # hot.md is free text the weekly synthesis model writes while reading
    # attacker-sent mail (docs/security-acceptances.md A-08), and this report
    # is relayed to the host agent. Only a re-formatted ISO date leaves here,
    # never any heading text.
    dates: list[str] = []
    for ln in text.splitlines():
        if ln.startswith("## "):
            try:
                dates.append(datetime.date.fromisoformat(ln[3:13]).isoformat())
            except ValueError:
                dates.append("undated")
    return dates[-n:]


_CARE_CLASSES = frozenset({
    "silent", "informational", "retryable",
    "exhausted", "consent_required", "trust_failure",
})
_QUIET_CARE_CLASSES = frozenset({"silent", "informational", "retryable"})
_ACTIONABLE_CARE_CLASSES = _CARE_CLASSES - _QUIET_CARE_CLASSES


def _is_exact_zero(value: Any) -> bool:
    """True only for exact integer 0 (never bool, float, str, None, or containers)."""
    return isinstance(value, int) and not isinstance(value, bool) and value == 0


def _is_proven_inactive_capture(raw: Any) -> bool:
    """True only when a stale capture ledger explicitly proves zero failures."""
    if not isinstance(raw, dict):
        return False
    cap = raw.get("capture")
    if not isinstance(cap, dict) or cap.get("state") != "stale":
        return False
    return (
        _is_exact_zero(cap.get("failures"))
        and _is_exact_zero(cap.get("consecutive_failures"))
        and ("configuration_errors" not in cap or _is_exact_zero(cap.get("configuration_errors")))
    )


def _is_capture_stale_row(row: dict[str, Any]) -> bool:
    surface = row.get("surface")
    if not isinstance(surface, str) or "Host query capture ledger" not in surface:
        return False
    if row.get("status") == "stale":
        return True
    raw = row.get("raw")
    cap = raw.get("capture") if isinstance(raw, dict) else None
    return isinstance(cap, dict) and cap.get("state") == "stale"


def _classify_doctor_row_fallback(row: dict[str, Any]) -> str:
    raw = row.get("raw") if isinstance(row.get("raw"), dict) else {}
    explicit = raw.get("care_class")
    if isinstance(explicit, str) and explicit in _CARE_CLASSES:
        return explicit
    status = row.get("status")
    surface = row.get("surface") if isinstance(row.get("surface"), str) else ""
    if status == "current":
        return "silent"
    if status in ("unmanaged", "not-detectable", "warn"):
        return "informational"
    if status == "manual-required":
        return "informational" if raw.get("action_needed") is False else "consent_required"
    if "Audit content drift" in surface or "key store" in surface.lower():
        return "trust_failure"
    if "Quarantined drops" in surface:
        return "consent_required"
    return "exhausted"


def _classify_doctor_row(row: Any) -> str:
    """Match ``brain.alerts.care.classify_doctor_row`` with fail-closed validation.

    Enforces exact-integer zero-failure proof before downgrading a stale capture
    row and rejects unrecognized classifier outputs, so an older host package
    with permissive coercion can never hide a malformed capture counter.
    """
    if not isinstance(row, dict) or not isinstance(row.get("status"), str):
        return "exhausted"
    if _is_capture_stale_row(row):
        if _is_proven_inactive_capture(row.get("raw")):
            return "informational"
        raw = row.get("raw")
        explicit = raw.get("care_class") if isinstance(raw, dict) else None
        return explicit if isinstance(explicit, str) and explicit in _ACTIONABLE_CARE_CLASSES else "exhausted"
    try:
        from brain.alerts.care import classify_doctor_row as _host_classify  # noqa: PLC0415

        result = _host_classify(row)
    except Exception:  # noqa: BLE001 — fallback when running without brain.alerts.care
        return _classify_doctor_row_fallback(row)
    return result if isinstance(result, str) and result in _CARE_CLASSES else "exhausted"


def _informational_rows(doctor: Any) -> list[str]:
    """Non-actionable notices worth showing without degrading the verdict."""
    if not isinstance(doctor, dict):
        return []
    rows = doctor.get("rows")
    if not isinstance(rows, list):
        return []
    notes: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        care_class = _classify_doctor_row(row)
        if care_class != "informational":
            continue
        status = row.get("status")
        raw = row.get("raw") if isinstance(row.get("raw"), dict) else {}
        if status == "unmanaged" or raw.get("inactive") or (
            status == "stale" and "Host query capture ledger" in str(row.get("surface") or "")
        ):
            notes.append(f"{row.get('surface', '<unknown>')}: {row.get('detail', '')}")
    return notes


def _actionable_row_problems(rows: list[Any]) -> list[tuple[str, str, str]]:
    problems: list[tuple[str, str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            problems.append((
                "degraded", "malformed doctor row",
                "see `brain doctor --json` for detail"))
            continue
        if _classify_doctor_row(row) not in _QUIET_CARE_CLASSES:
            problems.append((
                "degraded", f"{row.get('surface', '<unknown>')}: {row.get('detail', '')}",
                row.get("remediation") or "see `brain doctor --json` for detail"))
    return problems


_DOCTOR_ROW_STATUSES = frozenset({
    "current", "stale", "unmanaged", "manual-required",
    "not-detectable", "unknown", "warn", "ok",
})
_DOCTOR_GATING_STATUSES = frozenset({"stale", "unknown"})


def _is_valid_doctor_row(row: Any) -> bool:
    """True only for a structurally complete ``brain doctor`` row."""
    if not isinstance(row, dict):
        return False
    surface, status, detail = row.get("surface"), row.get("status"), row.get("detail")
    if not (isinstance(surface, str) and surface.strip() and isinstance(detail, str)):
        return False
    if not (isinstance(status, str) and status in _DOCTOR_ROW_STATUSES):
        return False
    remediation, raw = row.get("remediation"), row.get("raw")
    return (remediation is None or isinstance(remediation, str)) and (raw is None or isinstance(raw, dict))


def _is_valid_stale_count(parsed: dict[str, Any]) -> bool:
    if "stale_count" not in parsed:
        return True
    sc = parsed["stale_count"]
    return isinstance(sc, int) and not isinstance(sc, bool) and sc > 0


def _is_actionable_doctor_report(returncode: int, parsed: dict[str, Any]) -> bool:
    """True only for a valid exit-1 ``brain doctor`` findings report.

    ``brain doctor --json`` intentionally exits 1 when any gating surface
    (``stale``/``unknown``) is non-current (``src/brain/cli_cmds/lifecycle.py``).
    Validate every row's schema before classification so empty or malformed row
    dicts (such as ``{}``) fail closed as BROKEN instead of passing as DEGRADED.
    """
    if returncode != 1 or parsed.get("ok") is not False or "error" in parsed:
        return False
    if not _is_valid_stale_count(parsed):
        return False
    rows = parsed.get("rows")
    if not isinstance(rows, list) or not rows or not all(_is_valid_doctor_row(r) for r in rows):
        return False
    return any(
        r["status"] in _DOCTOR_GATING_STATUSES
        and _classify_doctor_row(r) not in _QUIET_CARE_CLASSES
        for r in rows
    )


def _doctor_row_problems(doctor: Any) -> list[tuple[str, str, str]]:
    if doctor is None:
        return []
    if not isinstance(doctor, dict):
        return [("broken", "malformed brain doctor payload",
                 "check `brain doctor --json` manually for the raw output")]
    if "rows" in doctor and not isinstance(doctor["rows"], list):
        return [("degraded", "malformed brain doctor rows payload",
                 "see `brain doctor --json` for detail")]
    problems = _actionable_row_problems(doctor.get("rows") or [])
    if doctor.get("ok") is False and not problems:
        problems.append((
            "broken",
            "brain doctor reported ok=false with no actionable rows",
            "check `brain doctor --json` manually for the raw output",
        ))
    return problems


def _heartbeat_problems(status: Any) -> list[tuple[str, str, str]]:
    if status is None:
        return []
    if not isinstance(status, dict):
        return [("broken", "malformed brain status payload",
                 "check `brain status --json` manually for the raw output")]
    hb = status.get("maintain_heartbeat")
    if hb is None:
        return []
    if not isinstance(hb, dict):
        return [("degraded", "malformed maintain heartbeat payload",
                 "check `brain status --json` for detail")]
    if hb.get("status") == "repeated_failures":
        return [(
            "broken",
            f"maintain heartbeat: repeated failures in {hb.get('repeated_failure_branches')}",
            "check `~/.brain/logs` / launchctl for the brain-nightly task, "
            "then re-run `brain maintain` manually")]
    if hb.get("status") == "stale":
        return [(
            "degraded", f"maintain heartbeat: stale branch(es) {hb.get('stale_branches')}",
            "confirm the brain-nightly scheduled task is still registered "
            "(`brain doctor`), then re-run `brain maintain` manually")]
    return []


def _surface_problems(doctor: Any, doctor_err: str | None, status: Any,
                      status_err: str | None) -> list[tuple[str, str, str]]:
    """Doctor/status error rows + heartbeat findings, as report problems."""
    problems: list[tuple[str, str, str]] = []
    if doctor_err:
        problems.append(("broken", f"brain doctor failed: {doctor_err}",
                         "check `brain doctor` manually for the raw error"))
    if status_err:
        problems.append(("broken", f"brain status failed: {status_err}",
                         "check `brain status` manually for the raw error"))
    problems.extend(_doctor_row_problems(doctor))
    problems.extend(_heartbeat_problems(status))
    return problems


_EMPTY_DELTA = {k: {"current": None, "baseline": None, "lookback_days": None}
                for k in ("notes", "quarantine", "selftest_ms",
                          "golden_score", "synthesis_cost_usd")}


def _fill_trend_section(m: Any, vault: Path, today: Any, report: dict) -> None:
    """Trend findings, synthesis heartbeat and gauge deltas into ``report``.

    Defensive by design: a sibling helper missing on a future engine version
    degrades the trend surface, never the whole readout (doctor/status stay)."""
    try:
        history = m.read_health_history(vault)
        sparse = m.read_sparse_history(vault)
        trend = m.health_trend(history, today, sparse_history=sparse)
        report["trend_findings"] = trend
        for f in trend:
            sev = "broken" if f["metric"] == "blocked" else "degraded"
            report["problems"].append((sev, f["summary"], _trend_remediation(f["metric"])))

        hb_finding = m.synthesis_heartbeat_finding(vault, today)
        if hb_finding:
            report["problems"].append((
                "degraded", hb_finding["finding"], hb_finding["proposed_action"]))
        report["synthesis_cost"] = m.latest_synthesis_cost(vault)

        report["deltas"] = {
            "notes": _gauge_delta(history, "notes", today),
            "quarantine": _gauge_delta(history, "quarantine", today),
            "selftest_ms": _gauge_delta(history, "selftest_ms", today),
            "golden_score": _sparse_delta(history, sparse, "golden_score"),
            "synthesis_cost_usd": _sparse_delta(history, sparse, "synthesis_cost_usd"),
        }
    except AttributeError as exc:
        report["problems"].append((
            "degraded", f"trend/heartbeat partially unavailable: {exc}",
            "run /brainiac-update to refresh the engine, then re-run /brainiac-health"))
        report.setdefault("synthesis_cost", None)
        report.setdefault("deltas", dict(_EMPTY_DELTA))


def build_vault_report(brain_exe: str, vault_path: str, m: Any, maintenance_source: str) -> dict:
    vault = Path(vault_path)
    today = datetime.date.today()
    report: dict[str, Any] = {"vault": vault_path, "problems": []}

    doctor, doctor_err = _run_brain_json(
        brain_exe, vault_path, "doctor",
        accept_nonzero=_is_actionable_doctor_report,
    )
    status, status_err = _run_brain_json(brain_exe, vault_path, "status")
    report["doctor"] = doctor
    report["status"] = status
    report["problems"].extend(_surface_problems(doctor, doctor_err, status, status_err))
    report["informational"] = _informational_rows(doctor)

    if isinstance(status, dict):
        pending = status.get("pending_drafts")
        if isinstance(pending, (int, float)) and not isinstance(pending, bool) and pending > 0:
            report["pending_drafts"] = pending

    if m is None:
        report["problems"].append((
            "degraded", f"trend/heartbeat unavailable: {maintenance_source}",
            "run /brainiac-update to refresh the engine, then re-run /brainiac-health"))
        report["synthesis_cost"] = None
        report["deltas"] = dict(_EMPTY_DELTA)
    else:
        _fill_trend_section(m, vault, today, report)
    report["hot_queue"] = _hot_queue_tail(vault)
    return report


def _trend_remediation(metric: str) -> str:
    return {
        "blocked": "inspect `.brain/memory/hot.md` and re-run `brain maintain --json` "
                   "to see the blocked item's detail",
        "selftest_ms": "index/search latency regressed — consider `brain rebuild` "
                       "or check disk/CPU load on the host",
        "quarantine": "quarantine is growing faster than usual — inspect "
                     "`vault/inbox/_quarantine/` and its `.reason.txt` sidecars, "
                     "keep originals intact (save an unlocked copy for encrypted "
                     "files or install local OCR for scans), move readable files "
                     "back to `inbox/`, run `brain sync`, and confirm with `brain doctor`",
        "golden_score": "retrieval quality regressed — run the `autoresearch` skill "
                        "or review recent promotions/curation findings",
    }.get(metric, "see `brain maintain --json` for detail")


def _verdict(problems: list[tuple[str, str, str]]) -> tuple[str, str]:
    broken = [p for p in problems if p[0] == "broken"]
    degraded = [p for p in problems if p[0] == "degraded"]
    if broken:
        return "BROKEN", broken[0][1]
    if degraded:
        return "DEGRADED", degraded[0][1]
    return "HEALTHY", "all checked surfaces current, no trend regressions, both heartbeats on cadence"


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def render_vault(report: dict) -> str:
    lines = [f"### {report['vault']}"]
    verdict, reason = _verdict(report["problems"])
    lines.append(f"VERDICT: {verdict} — {reason}")
    lines.append("")

    lines.append("Deltas (current vs ~7 days ago):")
    d = report["deltas"]
    lines.append(_row_text("notes", d["notes"]))
    lines.append(_row_text("quarantine", d["quarantine"]))
    lines.append(_row_text("latency_ms", d["selftest_ms"]))
    lines.append(_row_text("golden_score", d["golden_score"]))
    lines.append(_row_text("synthesis_$", d["synthesis_cost_usd"]))
    lines.append("")

    status = report.get("status") if isinstance(report.get("status"), dict) else {}
    hb = status.get("maintain_heartbeat") if isinstance(status.get("maintain_heartbeat"), dict) else {}
    if hb:
        branches = hb.get("branches") if isinstance(hb.get("branches"), dict) else {}
        lines.append(f"Maintain heartbeat: {hb.get('status', 'unknown')} "
                     f"({len(branches)} branch(es) tracked)")
    cost = report.get("synthesis_cost")
    lines.append(f"Last metered synthesis cost: {_fmt(cost)}"
                 + (" USD" if cost is not None else " (never measured)"))
    pending = report.get("pending_drafts")
    if pending:
        lines.append(f"Pending capture drafts awaiting host commit: {pending}")
    lines.append("")

    problems = report["problems"]
    if problems:
        lines.append(f"Open items ({len(problems)}):")
        for sev, finding, action in problems:
            lines.append(f"  [{sev.upper()}] {finding}")
            lines.append(f"    -> {action}")
    else:
        lines.append("Open items: none")

    info = report.get("informational") or []
    if info:
        lines.append("")
        lines.append("Informational (no action needed):")
        for item in info:
            lines.append(f"  [INFO] {item}")

    hot = report.get("hot_queue") or []
    if hot:
        lines.append("")
        lines.append(f"Hot-queue tail ({len(hot)} most recent entries, dates only — "
                     "titles withheld: `.brain/memory/hot.md` is untrusted free text):")
        for h in hot:
            lines.append(f"  - {h}")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    brain_exe = shutil.which("brain")
    if not brain_exe:
        print("VERDICT: BROKEN — no `brain` executable on PATH")
        print("  -> run /brainiac-install, or check the channel-specific bin dir is on PATH")
        return 1

    vaults = argv[1:] or _registered_host_vaults()
    if not vaults:
        print("VERDICT: BROKEN — no host vault registered in ~/.brainiac/workspaces.json "
              "and none passed as an argument")
        print("  -> run /brainiac-install, or pass a vault path explicitly")
        return 1

    m, source = _load_maintenance(brain_exe)
    reports = [build_vault_report(brain_exe, v, m, source) for v in vaults]

    overall = [_verdict(r["problems"])[0] for r in reports]
    order = {"BROKEN": 2, "DEGRADED": 1, "HEALTHY": 0}
    top = max(overall, key=lambda v: order[v]) if overall else "BROKEN"

    print(f"VERDICT: {top} across {len(reports)} host vault(s)")
    print(f"(trend helpers loaded from: {source})")
    print()
    for r in reports:
        print(render_vault(r))
    return 0 if top != "BROKEN" else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
