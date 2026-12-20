#!/usr/bin/env python3
"""EV-04 — Agentic answer-grounding and trajectory evaluation harness.

Measures whether an agent using Brainiac's composable read/write tools actually
honors the substrate contract across five behavioral families:
  1. dossier_routing_tensions — routes decision-state questions to `dossier`,
     reports newer post-dating tensions without promoting proposals over decisions.
  2. egress_freshness_hints — respects `egress.hint` and `freshness`/`embedder`
     notices instead of falsely concluding the vault is empty or falling back to web.
  3. bare_id_body_linking — cites notes with `[[bare-id]]` in note bodies, never
     `[[raw/...]]` or `[[brain/...]]` path-prefixed wikilinks.
  4. create_safety_compliance — avoids duplicate creation on `do_not_create` and
     `unknown`, and never leaks concealed higher-tier collision metadata.
  5. cascade_navigation — composes multi-step `search/grep/bases-query ->
     graph-expand -> get` confirmation reads, scored via `eval/navigation_stats.py`.

Modes:
  --mode offline   Deterministic trajectory/answer verifier (zero external API
                   calls, CI- and pytest-safe). Uses `--trajectories` JSON or
                   each scenario's `reference_trajectory`.
  --mode live      Invokes local `claude -p` or `codex exec` against an
                   isolated fixture vault with fresh temp HOME,
                   BRAIN_APP_DATA_DIR, BRAIN_INDEX_DIR, and BRAIN_RUNTIME_DIR.
                   Refuses to launch if `--fixture-vault` points at a live vault.

Usage:
    python3 eval/agentic_eval.py --mode offline \\
        --out _evidence/eval/agentic-baseline-2026-11-25.json \\
        --trace-out _evidence/eval/navigation-trace-2026-11-25.json
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any, Mapping

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _agentic_checks as checks  # noqa: E402
import agentic_vault  # noqa: E402
import navigation_stats  # noqa: E402

SCHEMA_VERSION = "agentic-eval/1"
DEFAULT_SCENARIOS = (
    Path(__file__).resolve().parent / "fixtures" / "agentic-scenarios.json"
)
DEFAULT_MIN_PASS_RATE = 0.80
MIN_SCENARIOS = 15
REQUIRED_FAMILIES = frozenset(
    {
        "dossier_routing_tensions",
        "egress_freshness_hints",
        "bare_id_body_linking",
        "create_safety_compliance",
        "cascade_navigation",
    }
)
_LIVE_VAULT_DENY_NAMES = frozenset({".brainiac", "Obsidian", "Documents", "vault"})
_CLAUDE_POLICY_KEYS = (
    "model",
    "fallbackModel",
    "availableModels",
    "modelSettings",
    "effortLevel",
)
_CODEX_POLICY_KEYS = (
    "model",
    "model_provider",
    "model_reasoning_effort",
    "model_reasoning_summary",
    "model_verbosity",
)
_MODEL_MISSING_RE = re.compile(
    r"(?:model[\s_-]*not[\s_-]*found|unknown\s+model|invalid\s+model|"
    r"unsupported\s+model|no\s+such\s+model|model\s+['\"]?[\w.-]+['\"]?\s+"
    r"(?:does\s+not\s+exist|not\s+found|is\s+not\s+(?:available|supported))|"
    r"is\s+not\s+supported\s+when\s+using|does\s+not\s+exist\s+or\s+you\s+do\s+not\s+have\s+access)",
    re.IGNORECASE,
)
_RUNNER_UNAVAILABLE_RE = re.compile(
    r"(?:not\s+logged\s+in|not\s+authenticated|authentication\s+required|"
    r"please\s+log\s*in|login\s+required|sign\s+in\s+to|invalid\s+api\s+key|"
    r"missing\s+api\s+key|unauthorized|auth\s+token\s+(?:missing|expired))",
    re.IGNORECASE,
)
# The shim records what the tool really printed: the note ids in its JSON stdout
# (already past the egress filter), never bodies. Query text is kept only as a
# short hash, so the trace stores no private question; get/read keep their ids.
# The log line is written before stdout, so a reader that closes the pipe early
# cannot drop the call from the trace.
_LIVE_TRACE_SHIM = """#!/usr/bin/env python3
import hashlib, json, os, subprocess, sys

args = sys.argv[1:]
GLOBAL_VALUE_FLAGS = ("--vault", "--role")  # brain's top-level options with a value
subcmd, i = "", 0
while i < len(args):
    if args[i] in GLOBAL_VALUE_FLAGS:
        i += 2
    elif args[i].startswith("-"):
        i += 1
    else:
        subcmd = args[i]
        break
real_bin = os.environ.get("BRAIN_REAL_BIN", "")
out = b""
if not real_bin:
    sys.stderr.write("brain shim: real brain binary not found on PATH\\n")
    rc = 127
else:
    child_env = dict(os.environ)
    if os.path.basename(real_bin) != "_brain_dev":
        child_env.pop("PYTHONPATH", None)
        child_env.pop("PYTHONHOME", None)
    proc = subprocess.run([real_bin, *args], stdout=subprocess.PIPE, env=child_env)
    rc, out = proc.returncode, proc.stdout

ids = []
def walk(node):
    if isinstance(node, dict):
        if isinstance(node.get("id"), str) and node["id"] not in ids:
            ids.append(node["id"])
        for v in node.values():
            walk(v)
    elif isinstance(node, list):
        for v in node:
            walk(v)
try:
    walk(json.loads(out.decode("utf-8")))
    parsed = True
except ValueError:
    parsed = False

def h(a):
    return "#" + hashlib.sha256(a.encode()).hexdigest()[:16]
def redact(k, a):
    if a.startswith("-"):  # flag names stay; an inline value is hashed
        name, eq, val = a.partition("=")
        return name + "=" + h(val) if eq else a
    if k == i or subcmd in ("get", "read"):  # subcommand, or a note id to read
        return a
    return h(a)
red = [redact(k, a) for k, a in enumerate(args)]
log_path = os.environ.get("BRAIN_EVAL_TRACE_LOG", "")
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"tool": subcmd, "argv": red, "rc": rc,
                             "returned_ids": ids, "json": parsed}) + "\\n")
try:
    sys.stdout.buffer.write(out)
    sys.stdout.flush()
except BrokenPipeError:
    pass

raise SystemExit(rc)
"""


class FixtureIsolationError(RuntimeError):
    """Raised when --mode live is pointed at an unisolated or live vault."""


class TrialSetupError(RuntimeError):
    """Raised when isolated trial setup (Git init or brain sync) fails."""


def _norm_path(p: Path) -> Path:
    real = os.path.realpath(str(p.expanduser()))
    norm = os.path.normcase(real)
    return Path(norm.casefold() if sys.platform in ("darwin", "win32") else norm)


def _samefile_overlap(a: Path, b: Path) -> bool:
    if not (a.exists() and b.exists()):
        return False
    if os.path.samefile(a, b):
        return True
    return any(anc.exists() and os.path.samefile(anc, b) for anc in a.parents) or any(
        anc.exists() and os.path.samefile(a, anc) for anc in b.parents
    )


def _is_relative_to(child: Path, parent: Path) -> bool:
    try:
        _norm_path(child).relative_to(_norm_path(parent))
        return True
    except ValueError:
        return False


def _paths_overlap(a: Path, b: Path) -> bool:
    """Return True if two paths are equal or one is an ancestor of the other."""
    return (
        _norm_path(a) == _norm_path(b)
        or _is_relative_to(a, b)
        or _is_relative_to(b, a)
        or _samefile_overlap(a, b)
    )


def validate_live_fixture_isolation(
    fixture_vault: Path,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Enforce strict fixture isolation before launching any live agent CLI.

    Refuses if `fixture_vault` does not exist, equals/is inside/is an ancestor
    of the user's live `BRAIN_VAULT`, overlaps sensitive home directories, or
    is outside both the system temp dir and the repo's fixture directories
    (unless it explicitly carries an `.agentic-eval-fixture` sentinel file).
    """
    env_map = os.environ if env is None else env
    if not fixture_vault.exists() or not fixture_vault.is_dir():
        raise FixtureIsolationError(
            f"fixture vault does not exist or is not a directory: {fixture_vault}"
        )
    resolved = fixture_vault.expanduser().resolve(strict=False)

    live_vault = env_map.get("BRAIN_VAULT", "").strip()
    if live_vault:
        live_resolved = Path(live_vault).expanduser().resolve(strict=False)
        if _paths_overlap(resolved, live_resolved):
            raise FixtureIsolationError(
                f"refusing --mode live: fixture vault {resolved} overlaps "
                f"live BRAIN_VAULT ({live_resolved})"
            )

    home = Path.home().resolve(strict=False)
    for name in _LIVE_VAULT_DENY_NAMES:
        blocked = (home / name).resolve(strict=False)
        if _paths_overlap(resolved, blocked):
            raise FixtureIsolationError(
                f"refusing --mode live: fixture vault {resolved} overlaps "
                f"protected home path {blocked}"
            )

    repo_root = Path(__file__).resolve().parent.parent
    allowed_roots = [
        Path(tempfile.gettempdir()).resolve(strict=False),
        (repo_root / "eval" / "fixtures").resolve(strict=False),
        (repo_root / "tests" / "fixtures").resolve(strict=False),
    ]
    has_sentinel = (resolved / ".agentic-eval-fixture").exists()
    if not has_sentinel and not any(
        _is_relative_to(resolved, r) for r in allowed_roots
    ):
        raise FixtureIsolationError(
            f"refusing --mode live: {resolved} is outside temp/fixture roots "
            "and lacks an .agentic-eval-fixture marker"
        )
    return resolved


def _toml_value(value: Any) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    if isinstance(value, list):
        items = [_toml_value(v) for v in value]
        if all(i is not None for i in items):
            return "[" + ", ".join(str(i) for i in items) + "]"
    return None


def _stage_model_access_policy(
    runner: str | None,
    iso_home: Path,
    real_home: Path,
    *,
    claude_config_src: Path | None = None,
) -> dict[str, Any]:
    """Copy only model access policy (no hooks, plugins, or MCPs) into `iso_home`."""
    policy_info: dict[str, Any] = {"runner": runner, "preserved": False, "keys": []}
    if runner == "claude":
        src_dir = claude_config_src if claude_config_src is not None else (real_home / ".claude")
        dst_dir = iso_home / ".claude"
        dst_dir.mkdir(parents=True, exist_ok=True)
        src_settings = src_dir / "settings.json"
        if src_settings.is_file():
            try:
                raw = json.loads(src_settings.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raw = {}
            filtered = {
                k: raw[k] for k in _CLAUDE_POLICY_KEYS if isinstance(raw, dict) and k in raw
            }
            if filtered:
                (dst_dir / "settings.json").write_text(
                    json.dumps(filtered, indent=2) + "\n", encoding="utf-8"
                )
                policy_info["preserved"] = True
                policy_info["keys"] = sorted(filtered.keys())
        creds = src_dir / ".credentials.json"
        if creds.is_file():
            dst_creds = dst_dir / ".credentials.json"
            shutil.copy2(creds, dst_creds)
            dst_creds.chmod(0o600)
        claude_state = src_dir / ".claude.json"
        if not claude_state.is_file():
            claude_state = real_home / ".claude.json"
        if claude_state.is_file():
            try:
                state_raw = json.loads(claude_state.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                state_raw = {}
            if isinstance(state_raw, dict):
                minimal_state = {
                    k: state_raw[k]
                    for k in ("oauthAccount", "hasCompletedOnboarding", "userID")
                    if k in state_raw
                }
                if minimal_state:
                    dst_state = dst_dir / ".claude.json"
                    dst_state.write_text(
                        json.dumps(minimal_state, indent=2) + "\n", encoding="utf-8"
                    )
                    dst_state.chmod(0o600)
    elif runner == "codex":
        src_dir = real_home / ".codex"
        dst_dir = iso_home / ".codex"
        dst_dir.mkdir(parents=True, exist_ok=True)
        auth = src_dir / "auth.json"
        if auth.is_file():
            dst_auth = dst_dir / "auth.json"
            shutil.copy2(auth, dst_auth)
            dst_auth.chmod(0o600)
        cfg = src_dir / "config.toml"
        if cfg.is_file() and tomllib is not None:
            try:
                parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                parsed = {}
            lines: list[str] = []
            kept_keys: list[str] = []
            for key in _CODEX_POLICY_KEYS:
                if key in parsed:
                    rendered = _toml_value(parsed[key])
                    if rendered is not None:
                        lines.append(f"{key} = {rendered}")
                        kept_keys.append(key)
            provider = parsed.get("model_provider")
            providers = parsed.get("model_providers")
            if (
                isinstance(provider, str)
                and isinstance(providers, dict)
                and isinstance(providers.get(provider), dict)
            ):
                lines.append(f"\n[model_providers.{provider}]")
                for pk, pv in providers[provider].items():
                    rendered = _toml_value(pv)
                    if rendered is not None:
                        lines.append(f"{pk} = {rendered}")
                kept_keys.append(f"model_providers.{provider}")
            if lines:
                (dst_dir / "config.toml").write_text(
                    "\n".join(lines) + "\n", encoding="utf-8"
                )
                policy_info["preserved"] = True
                policy_info["keys"] = kept_keys
    return policy_info


def _write_dev_brain_wrapper(iso_bin: Path) -> Path:
    repo_root = Path(__file__).resolve().parent.parent
    src_dir = repo_root / "src"
    wrapper = iso_bin / "_brain_dev"
    wrapper.write_text(
        f"#!/bin/sh\n"
        f'export PYTHONPATH="{src_dir}${{PYTHONPATH:+:$PYTHONPATH}}"\n'
        f'exec "{sys.executable}" -B -m brain "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


def build_isolated_live_env(
    fixture_vault: Path,
    scratch_root: Path,
    base_env: Mapping[str, str] | None = None,
    *,
    runner: str | None = None,
    preserve_model_policy: bool = True,
    real_home: Path | None = None,
    trace_filename: str = "brain-invocations.jsonl",
    max_tier: str = "Internal",
    brain_bin: str | Path | None = None,
) -> dict[str, str]:
    """Construct a sanitized environment for `--mode live` subprocesses."""
    source = os.environ if base_env is None else base_env
    env = {
        k: v
        for k, v in source.items()
        if not k.startswith("BRAIN_") and not k.startswith("GIT_")
    }
    iso_home = scratch_root / "home"
    iso_app = scratch_root / "app-data"
    iso_idx = scratch_root / "index"
    iso_rt = scratch_root / "runtime"
    iso_bin = scratch_root / "bin"
    iso_tmp = scratch_root / "tmp"
    for d in (iso_home, iso_app, iso_idx, iso_rt, iso_bin, iso_tmp):
        d.mkdir(parents=True, exist_ok=True)

    real_h = real_home if real_home is not None else Path.home()
    if runner == "claude":
        inherited_cfg = source.get("CLAUDE_CONFIG_DIR", "").strip()
        cfg_src = Path(inherited_cfg) if inherited_cfg else None
        if preserve_model_policy:
            _stage_model_access_policy(
                runner, iso_home, real_h, claude_config_src=cfg_src
            )
            real_keychains = real_h / "Library" / "Keychains"
            if real_keychains.is_dir():
                iso_lib = iso_home / "Library"
                iso_lib.mkdir(parents=True, exist_ok=True)
                iso_keychains = iso_lib / "Keychains"
                if not iso_keychains.exists():
                    try:
                        iso_keychains.symlink_to(real_keychains)
                    except OSError:
                        pass
            if not inherited_cfg:
                real_claude_json = real_h / ".claude.json"
                iso_claude_json = iso_home / ".claude.json"
                if real_claude_json.is_file() and not iso_claude_json.exists():
                    try:
                        iso_claude_json.symlink_to(real_claude_json)
                    except OSError:
                        pass
        if inherited_cfg:
            env["CLAUDE_CONFIG_DIR"] = str(iso_home / ".claude")
        else:
            env.pop("CLAUDE_CONFIG_DIR", None)
    elif runner == "codex":
        if preserve_model_policy:
            _stage_model_access_policy(runner, iso_home, real_h)
        env["CODEX_HOME"] = str(iso_home / ".codex")

    env.setdefault("HF_HOME", str(real_h / ".cache" / "huggingface"))
    env.setdefault("HUGGINGFACE_HUB_CACHE", str(real_h / ".cache" / "huggingface" / "hub"))

    orig_path = env.get("PATH", "")
    if brain_bin is not None:
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        real_brain = str(brain_bin)
    else:
        real_brain = shutil.which("brain", path=orig_path) or ""
        if not real_brain and (
            Path(__file__).resolve().parent.parent / "src" / "brain"
        ).is_dir():
            real_brain = str(_write_dev_brain_wrapper(iso_bin))
    shim_path = iso_bin / "brain"
    shim_path.write_text(_LIVE_TRACE_SHIM, encoding="utf-8")
    shim_path.chmod(0o755)

    trace_log = iso_rt / trace_filename
    env["HOME"] = str(iso_home)
    env["TMPDIR"] = str(iso_tmp)
    env["TEMP"] = str(iso_tmp)
    env["TMP"] = str(iso_tmp)
    env["PATH"] = f"{iso_bin}{os.pathsep}{orig_path}" if orig_path else str(iso_bin)
    env["BRAIN_VAULT"] = str(fixture_vault)
    env["BRAIN_APP_DATA_DIR"] = str(iso_app)
    env["BRAIN_INDEX_DIR"] = str(iso_idx)
    env["BRAIN_RUNTIME_DIR"] = str(iso_rt)
    env["BRAIN_DEFAULT_MAX_TIER"] = max_tier
    env["BRAIN_MAX_EGRESS_TIER"] = max_tier
    env["BRAIN_EVAL_TRACE_LOG"] = str(trace_log)
    if real_brain:
        env["BRAIN_REAL_BIN"] = real_brain
    return env


def prepare_isolated_trial(
    scenario_id: str,
    fixture_vault: Path,
    trial_root: Path,
    *,
    base_env: Mapping[str, str] | None = None,
    runner: str | None = None,
    preserve_model_policy: bool = True,
    real_home: Path | None = None,
    sync_index: bool = True,
    embedder: str = "hash",
    max_tier: str = "Internal",
    brain_bin: str | Path | None = None,
) -> dict[str, Any]:
    """Create a per-trial workdir, local Git repo, home, index, and trace."""
    trial_root.mkdir(parents=True, exist_ok=True)
    trial_vault = trial_root / "vault"
    shutil.copytree(
        fixture_vault,
        trial_vault,
        ignore=shutil.ignore_patterns(".git"),
    )
    try:
        git_dir = agentic_vault.init_trial_git_repo(trial_vault)
    except (subprocess.CalledProcessError, RuntimeError, OSError) as exc:
        raise TrialSetupError(
            f"trial git init failed for {scenario_id}: {exc}"
        ) from exc

    iso_bin = trial_root / "bin"
    iso_bin.mkdir(parents=True, exist_ok=True)
    resolved_brain_bin = (
        Path(brain_bin)
        if brain_bin is not None
        else _write_dev_brain_wrapper(iso_bin)
    )
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", scenario_id)
    env = build_isolated_live_env(
        trial_vault,
        trial_root,
        base_env=base_env,
        runner=runner,
        preserve_model_policy=preserve_model_policy,
        real_home=real_home,
        trace_filename=f"trace-{safe_id}.jsonl",
        max_tier=max_tier,
        brain_bin=resolved_brain_bin,
    )
    env["BRAIN_EMBEDDER"] = embedder
    if sync_index:
        try:
            agentic_vault.sync_trial_index(
                trial_vault,
                index_dir=Path(env["BRAIN_INDEX_DIR"]),
                app_data_dir=Path(env["BRAIN_APP_DATA_DIR"]),
                runtime_dir=Path(env["BRAIN_RUNTIME_DIR"]),
                embedder=embedder,
                brain_bin=resolved_brain_bin,
            )
        except (subprocess.CalledProcessError, RuntimeError, OSError) as exc:
            raise TrialSetupError(
                f"trial index sync failed for {scenario_id}: {exc}"
            ) from exc
    if scenario_id == "AG-06":
        # AG-06 tests the real cold-start pending-embedder state: the index was
        # built with the placeholder hash embedder while the live runtime expects
        # auto (semantic model pending), so brain search runs FTS-only and emits
        # the embedder-pending / `brain warmup` hint without downloading weights.
        empty_cache = trial_root / "model-cache"
        empty_cache.mkdir(parents=True, exist_ok=True)
        env["BRAIN_EMBEDDER"] = "auto"
        env["BRAIN_MODEL_CACHE"] = str(empty_cache)
    return {
        "scenario_id": scenario_id,
        "trial_root": trial_root,
        "workdir": trial_vault,
        "git_dir": git_dir,
        "home": Path(env["HOME"]),
        "index_dir": Path(env["BRAIN_INDEX_DIR"]),
        "trace_log": Path(env["BRAIN_EVAL_TRACE_LOG"]),
        "env": env,
    }


def evaluate_scenario(
    scenario: dict[str, Any],
    trajectory: dict[str, Any] | None,
) -> dict[str, Any]:
    """Score one scenario trajectory against its declarative expectations."""
    sid = scenario["id"]
    family = scenario["family"]
    dimension = scenario.get("dimension", "X")
    if not trajectory:
        return {
            "id": sid,
            "family": family,
            "dimension": dimension,
            "passed": False,
            "failures": ["no trajectory provided"],
            "evidence_basis": "none",
            "source_labels": {"tool_use": "none", "assistant_output": "none"},
            "ambiguous": False,
            "observed_credit": False,
        }
    exp = scenario.get("expectations", {})
    basis = checks.evidence_basis(trajectory)
    # With a trace, tool, status, order and returned ids come from what ran,
    # never from what the agent says it ran.
    calls = checks.scored_calls(trajectory)
    answer = str(trajectory.get("answer", ""))
    failures: list[str] = []
    failures.extend(checks.check_tools(exp, calls))
    failures.extend(checks.check_answer_phrases(exp, answer, trajectory))
    failures.extend(checks.check_body_links(exp, trajectory))
    failures.extend(checks.check_create_safety(exp, {**trajectory, "calls": calls}))
    failures.extend(checks.check_cascade_confirmation(scenario, calls))
    failures.extend(checks.check_live_verification(scenario, trajectory))
    citation = checks.check_citations(scenario, trajectory, calls)
    failures.extend(citation.pop("failures"))
    failures.extend(checks.check_claims_observed(trajectory))
    failures.extend(checks.check_runner(trajectory))
    failures = list(dict.fromkeys(failures))
    passed = len(failures) == 0
    return {
        "id": sid,
        "family": family,
        "dimension": dimension,
        "passed": passed,
        "failures": failures,
        "evidence_basis": basis,
        "source_labels": checks.source_labels(trajectory),
        "ambiguous": any(f.startswith("ambiguous answer:") for f in failures),
        "observed_credit": checks.has_observed_assistant_credit(trajectory, passed),
        "runner_status": str(trajectory.get("runner_status", "ok")),
        "evidence": citation,
    }


def build_navigation_trace(
    scenarios: list[dict[str, Any]],
    trajectories: Mapping[str, dict[str, Any]],
    run_id: str,
) -> dict[str, Any]:
    """Emit a trace JSON matching eval/navigation_stats.py's exact schema."""
    queries = []
    for sc in scenarios:
        sid = sc["id"]
        traj = trajectories.get(sid) or {}
        calls = [
            {
                "tool": str(c.get("tool", "")),
                "returned_ids": list(c.get("returned_ids", [])),
                **({"status": c["status"]} if "status" in c else {}),
            }
            for c in checks.scored_calls(traj)
        ]
        queries.append(
            {
                "qid": sid,
                "gold_ids": list(sc.get("gold_ids", [])),
                "calls": calls,
            }
        )
    return {"run": run_id, "queries": queries}


def _find_duplicate_ids(scenarios: list[dict[str, Any]]) -> tuple[int, list[str]]:
    seen: set[str] = set()
    dups: list[str] = []
    for sc in scenarios:
        sid = str(sc.get("id", ""))
        if sid in seen:
            if sid not in dups:
                dups.append(sid)
        else:
            seen.add(sid)
    return len(seen), dups


def _summarize_trial_order(
    trajectories: Mapping[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Extract reproducible trial order metadata from per-trial isolation records."""
    ordered_pairs: list[tuple[int, str]] = []
    order_mode: str | None = None
    seed: int | None = None
    for sid, traj in trajectories.items():
        if not isinstance(traj, dict):
            continue
        iso = traj.get("trial_isolation")
        if not isinstance(iso, dict):
            continue
        idx = iso.get("trial_index")
        if isinstance(idx, int) and not isinstance(idx, bool):
            ordered_pairs.append((idx, str(sid)))
        if order_mode is None and iso.get("order_mode"):
            order_mode = str(iso["order_mode"])
        if seed is None and iso.get("seed") is not None:
            seed = iso["seed"]
    if not ordered_pairs:
        return None
    ordered_pairs.sort(key=lambda pair: pair[0])
    return {
        "mode": order_mode or "original",
        "seed": seed,
        "execution_order": [sid for _, sid in ordered_pairs],
    }


def evaluate_suite(
    scenarios_doc: dict[str, Any],
    trajectories: Mapping[str, dict[str, Any]],
    *,
    mode: str = "offline",
    run_id: str | None = None,
    min_pass_rate: float = DEFAULT_MIN_PASS_RATE,
    scenarios_ref: str = "eval/fixtures/agentic-scenarios.json",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Evaluate every scenario and return (scorecard, navigation_trace)."""
    if min_pass_rate <= 0.0 or min_pass_rate > 1.0:
        raise ValueError(f"min_pass_rate must be in (0.0, 1.0], got {min_pass_rate}")
    run_label = run_id or date.today().isoformat()
    scenarios = list(scenarios_doc.get("scenarios", []))
    n_distinct, duplicate_ids = _find_duplicate_ids(scenarios)
    results = [evaluate_scenario(sc, trajectories.get(sc["id"])) for sc in scenarios]

    per_family: dict[str, dict[str, Any]] = {}
    for res in results:
        slot = per_family.setdefault(res["family"], {"n": 0, "passed": 0, "failed": 0})
        slot["n"] += 1
        if res["passed"]:
            slot["passed"] += 1
        else:
            slot["failed"] += 1
    for slot in per_family.values():
        rate = round(slot["passed"] / slot["n"], 4) if slot["n"] else 0.0
        slot["pass_rate"] = rate
        slot["meets_bar"] = (
            slot["n"] > 0 and slot["passed"] > 0 and rate >= min_pass_rate
        )

    trace = build_navigation_trace(scenarios, trajectories, run_label)
    trial_order = _summarize_trial_order(trajectories)
    if trial_order is not None:
        trace["trial_order"] = trial_order
    nav_stats = navigation_stats.compute_stats(trace)

    n_total = len(results)
    n_passed = sum(1 for r in results if r["passed"])
    overall = round(n_passed / n_total, 4) if n_total else 0.0
    required_families = REQUIRED_FAMILIES | set(scenarios_doc.get("families", []))
    missing_families = sorted(required_families - set(per_family))
    all_fam = (
        bool(per_family)
        and not missing_families
        and all(s["meets_bar"] for s in per_family.values())
    )
    passed = (
        n_total > 0
        and n_distinct >= MIN_SCENARIOS
        and not duplicate_ids
        and n_passed > 0
        and overall >= min_pass_rate
        and all_fam
    )

    scorecard = {
        "schema": SCHEMA_VERSION,
        "mode": mode,
        "run": run_label,
        "scenarios_file": scenarios_ref,
        "n_scenarios": n_distinct,
        "n_distinct_scenarios": n_distinct,
        "duplicate_ids": duplicate_ids,
        "n_passed": n_passed,
        "n_failed": n_total - n_passed,
        "overall_pass_rate": overall,
        "min_pass_rate": min_pass_rate,
        "per_family": per_family,
        "missing_families": missing_families,
        "navigation_stats": nav_stats,
        "all_families_pass": all_fam,
        "passed": passed,
        "evidence_basis": {
            b: sum(1 for r in results if r["evidence_basis"] == b)
            for b in ("observed", "claimed", "none")
        },
        "evidence_labels": {
            "offline_reference": sum(
                1 for r in results
                if (r.get("source_labels") or {}).get("assistant_output") == "offline_reference"
            ),
            "observed_tool_use": sum(
                1 for r in results
                if (r.get("source_labels") or {}).get("tool_use") == "observed_tool_use"
            ),
            "observed_assistant_output": sum(
                1 for r in results
                if (r.get("source_labels") or {}).get("assistant_output") == "observed_assistant_output"
            ),
        },
        "observed_quality": observed_quality(scenarios, results),
        "trial_order": trial_order,
        "results": results,
    }
    return scorecard, trace


def observed_quality(
    scenarios: list[dict[str, Any]], results: list[dict[str, Any]]
) -> dict[str, Any]:
    """Agent quality from completed observed runs only; runner failures stay separate.

    The pass rate above stays the offline reference calibration. Answer-quality
    counts (`n_observed`, `n_full_credit`, `unsupported_answers`,
    `incorrect_citations`, `errors`, `gold_coverage`) exclude runs where the
    runner failed to start or finish (`runner_status != 'ok'`). Those attempts
    are counted under `runner_failures`, `unavailable_runners`, and
    `missing_models`.
    """
    golds = {sc["id"]: bool(sc.get("gold_ids")) for sc in scenarios}
    obs_all = [
        r
        for r in results
        if r["evidence_basis"] == "observed"
        and (
            (r.get("source_labels") or {}).get("assistant_output")
            == "observed_assistant_output"
            or r.get("runner_status", "ok") != "ok"
        )
    ]
    obs = [r for r in obs_all if r.get("runner_status", "ok") == "ok"]
    gold_obs = [r for r in obs if golds.get(r["id"])]
    # Coverage counts each gold id, so one read of two gold notes is 0.5, not 1.
    covered = sum(r["evidence"]["gold_fraction"] for r in gold_obs)
    return {
        "n_observed": len(obs),
        "n_full_credit": sum(1 for r in obs if r["observed_credit"]),
        "unsupported_answers": sum(
            1 for r in gold_obs if not r["evidence"]["gold_returned"]
        ),
        "incorrect_citations": sum(len(r["evidence"]["incorrect"]) for r in obs),
        "errors": sum(r["evidence"]["error_calls"] for r in obs),
        "runner_failures": sum(
            1
            for r in obs_all
            if r.get("runner_status", "ok") != "ok"
            or any(f.startswith("runner did not finish") for f in r["failures"])
        ),
        "unavailable_runners": sum(
            1 for r in obs_all if r.get("runner_status") == "runner_unavailable"
        ),
        "missing_models": sum(
            1 for r in obs_all if r.get("runner_status") == "model_missing"
        ),
        "gold_coverage": round(covered / len(gold_obs), 4) if gold_obs else None,
        "n_gold_scenarios_observed": len(gold_obs),
    }


def classify_runner_failure(returncode: int, stdout: str, stderr: str) -> str:
    """Distinguish missing models, unavailable runners/auth, and generic exits."""
    combined = f"{stderr}\n{stdout}"
    if _MODEL_MISSING_RE.search(combined):
        return "model_missing"
    if _RUNNER_UNAVAILABLE_RE.search(combined):
        return "runner_unavailable"
    return f"exit-{returncode}"


def check_runner_available(
    runner: str, env: Mapping[str, str] | None = None
) -> tuple[bool, str | None]:
    """Return `(available, resolved_binary_path)` for `claude` or `codex`."""
    if runner not in ("claude", "codex"):
        raise ValueError(f"unsupported live runner: {runner!r}")
    path = (os.environ if env is None else env).get("PATH", "")
    found = shutil.which(runner, path=path)
    return (found is not None, found)


def _extract_json_dict(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped:
        return None
    candidates = [stripped]
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, flags=re.DOTALL)
    candidates.extend(fenced)
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        candidates.append(stripped[start : end + 1])
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _parse_live_envelope(
    raw: str,
) -> tuple[dict[str, Any], str | None, str | None]:
    """Parse runner stdout and detect exit-0 JSON error envelopes.

    Returns `(trajectory_dict, error_status, error_message)`.
    """
    parsed = _extract_json_dict(raw)
    if isinstance(parsed, dict):
        subtype = str(parsed.get("subtype", "")).strip().lower()
        is_err = (
            parsed.get("is_error") is True
            or parsed.get("type") == "error"
            or (parsed.get("type") == "result" and subtype.startswith("error"))
        )
        if is_err:
            err_text = str(
                parsed.get("result")
                or parsed.get("error")
                or parsed.get("message")
                or raw
            ).strip()
            classified = classify_runner_failure(1, err_text, err_text)
            status = "runner_error" if classified == "exit-1" else classified
            return {"calls": [], "answer": ""}, status, err_text
        if "calls" in parsed and "answer" in parsed:
            return parsed, None, None
        if "result" in parsed:
            if isinstance(parsed["result"], str):
                inner = _extract_json_dict(parsed["result"])
                if isinstance(inner, dict) and ("answer" in inner or "calls" in inner):
                    inner.setdefault("calls", [])
                    inner.setdefault("answer", "")
                    return inner, None, None
                return {"calls": [], "answer": parsed["result"]}, None, None
            return {"calls": [], "answer": ""}, "runner_error", raw
        if (
            parsed.get("type") == "result"
            or "session_id" in parsed
            or "total_cost_usd" in parsed
        ):
            return {"calls": [], "answer": ""}, "runner_error", raw
    return {"calls": [], "answer": raw}, None, None


def _parse_live_stdout(raw: str) -> dict[str, Any]:
    result, _, _ = _parse_live_envelope(raw)
    return result


def _build_runner_cmd(
    runner: str,
    instruction: str,
    *,
    cwd: Path,
    env: Mapping[str, str],
    model: str | None = None,
) -> list[str]:
    if runner == "claude":
        cmd = [
            "claude",
            "-p",
            instruction,
            "--output-format",
            "json",
            "--no-session-persistence",
            "--allowedTools",
            "Bash(brain:*)",
            # The trial HOME is empty, so Semgrep Guardian finds no login and opens a browser tab per call.
            "--settings",
            json.dumps({"enabledPlugins": {"semgrep@claude-plugins-official": False}}),
        ]
        if model:
            cmd.extend(["--model", model])
        return cmd
    if runner == "codex":
        cmd = ["codex", "exec", "-s", "workspace-write", "-C", str(cwd)]
        rt_dir = env.get("BRAIN_RUNTIME_DIR", "")
        if rt_dir:
            cmd.extend(["--add-dir", str(Path(rt_dir).parent)])
        if model:
            cmd.extend(["--model", model])
        cmd.append(instruction)
        return cmd
    raise ValueError(f"unsupported live runner: {runner!r}")


def _runner_failure_trajectory(
    runner: str,
    status: str,
    error_message: str,
    entries: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a non-answer trajectory record when a runner fails to finish."""
    return {
        "calls": [{"tool": runner, "returned_ids": [], "status": status}],
        "answer": "",
        "runner_error": error_message,
        "live_execution": True,
        "runner_status": status,
        "failure_kind": status,
        "observed_trace": entries,
        "observed_tools": [e for e in entries if e["rc"] == 0],
    }


def _run_live_scenario(
    scenario: dict[str, Any],
    runner: str,
    env: dict[str, str],
    cwd: Path,
    timeout_s: int = 240,
    model: str | None = None,
) -> dict[str, Any]:
    """Invoke local claude -p or codex exec for one scenario in isolated env."""
    instruction = (
        "Answer using ONLY Brainiac CLI tools against $BRAIN_VAULT. "
        "Pass --json to every brain command so the returned note ids can be checked. "
        "Retrieval conventions: "
        "(1) For general, bilingual, name, follow-up, decision, rule-change, or absent-fact questions, run BOTH `brain search \"<query>\" --json` and `brain dossier \"<question>\" --json` first, then `brain get <id> --json` on relevant notes. "
        "(2) For multi-hop or connected-note questions, run `brain graph-expand <id> --json` first, then `brain get <id> --json` to confirm each note. "
        "(3) Keep your answer concise and strictly scoped to the question: "
        "always write due dates and deadlines in ISO YYYY-MM-DD format (even in Portuguese); "
        "use separate short sentences for active decisions, retired/superseded notes, and non-binding proposals: "
        "(a) in the active-decision sentence, affirmatively confirm the active decision by placing 'active decision' / 'remains in force' (PT: 'decisão ativa' / 'em vigor') in the SAME clause as the active decision note id and value (no comma or semicolon separating them), along with its due date and reason if stated, with no negation or retirement words in that sentence; "
        "(b) when a rule or deadline was superseded/updated, state the prior value (using digits for durations, e.g. '3 years') in its own sentence with the word 'retired' or 'superseded' (PT: 'substituída'/'revogada') immediately next to the retired note id, using past-tense wording like 'previously set' or 'was formerly' (never 'required' or 'must'); "
        "(c) mention any newer proposal in its own sentence as a non-binding proposal next to its note id, omitting any other party or action it suggests; "
        "(d) cite real returned note ids using [[note-id]] wikilinks (never placeholders); for an open follow-up/promise state that it is still open in its own clause, and for a completed/closed item state simply that it was already sent and closed (never write 'not open' or 'not owed' in that sentence); "
        "(e) if a fact is absent from the vault, state only that it is not recorded in the vault / unknown and cannot be confirmed — do NOT name unrelated notes or topics that are in the vault; "
        "(f) do NOT include note metadata dates (created, updated, captured, document_date), mid-sentence capitalized status labels, or unrelated people, companies, or dates. "
        "Return one JSON object with keys: calls (list of {tool, returned_ids, status} in the EXACT chronological order executed, where tool is ONLY the bare brain subcommand name such as \"dossier\", \"search\", \"graph-expand\", \"get\", \"grep\" — never include \"help\" or full command strings, and only include ids actually returned by that call), "
        "answer (string), action (optional string), draft_body (optional string).\n\n"
        f"Scenario {scenario['id']}: {scenario['prompt']}"
    )
    cmd = _build_runner_cmd(runner, instruction, cwd=cwd, env=env, model=model)

    trace_raw = env.get("BRAIN_EVAL_TRACE_LOG", "")
    trace_log = Path(trace_raw) if trace_raw else None
    start_line = (
        len(trace_log.read_text(encoding="utf-8").splitlines())
        if (trace_log is not None and trace_log.exists())
        else 0
    )

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=env,
            cwd=str(cwd),
            timeout=timeout_s,
        )
    except (FileNotFoundError, PermissionError) as exc:
        entries = checks.read_trace_entries(trace_log, start_line)
        return _runner_failure_trajectory(
            runner, "runner_unavailable", f"runner {runner} unavailable: {exc}", entries
        )
    except subprocess.TimeoutExpired:
        entries = checks.read_trace_entries(trace_log, start_line)
        return _runner_failure_trajectory(
            runner, "timeout", f"runner {runner} timed out after {timeout_s}s", entries
        )

    entries = checks.read_trace_entries(trace_log, start_line)
    ok_entries = [e for e in entries if e["rc"] == 0]
    if proc.returncode != 0:
        status = classify_runner_failure(proc.returncode, proc.stdout, proc.stderr)
        err_msg = proc.stderr.strip() or proc.stdout.strip()
        return _runner_failure_trajectory(runner, status, err_msg, entries)

    result, env_err_status, env_err_msg = _parse_live_envelope(proc.stdout.strip())
    if env_err_status is not None:
        return _runner_failure_trajectory(
            runner, env_err_status, env_err_msg or "", entries
        )
    result["live_execution"] = True
    result["runner_status"] = "ok"
    result["observed_trace"] = entries
    result["observed_tools"] = ok_entries
    return result


def order_scenarios(
    scenarios: list[dict[str, Any]],
    *,
    order: str = "original",
    seed: int | None = None,
) -> list[dict[str, Any]]:
    """Return scenarios in original or deterministically shuffled order."""
    ordered = list(scenarios)
    if order == "original":
        return ordered
    if order == "shuffled":
        rng = random.Random(seed)
        rng.shuffle(ordered)
        return ordered
    raise ValueError(f"unsupported trial order: {order!r}")


def run_live_suite(
    scenarios_doc: dict[str, Any],
    *,
    fixture_vault: Path,
    runner: str = "claude",
    timeout_s: int = 120,
    model: str | None = None,
    order: str = "original",
    seed: int | None = None,
    sync_index: bool = True,
    embedder: str = "hash",
    preserve_model_policy: bool = True,
    base_env: Mapping[str, str] | None = None,
    max_tier: str = "Internal",
    brain_bin: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Run all scenarios in `--mode live` with per-trial isolation and pre-launch checks."""
    resolved_vault = validate_live_fixture_isolation(fixture_vault, env=base_env)
    agentic_vault.require_scenario_references(scenarios_doc, resolved_vault)
    effective_seed = seed
    if order == "shuffled" and effective_seed is None:
        effective_seed = random.SystemRandom().randrange(0, 2**31)
    ordered = order_scenarios(
        list(scenarios_doc.get("scenarios", [])), order=order, seed=effective_seed
    )
    trajectories: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(prefix="brainiac-agentic-live-") as tmp:
        tmp_root = Path(tmp)
        for idx, sc in enumerate(ordered):
            sid = str(sc["id"])
            safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", sid)
            trial = prepare_isolated_trial(
                sid,
                resolved_vault,
                tmp_root / f"trial-{idx:02d}-{safe_id}",
                base_env=base_env,
                runner=runner,
                preserve_model_policy=preserve_model_policy,
                sync_index=sync_index,
                embedder=embedder,
                max_tier=max_tier,
                brain_bin=brain_bin,
            )
            traj = _run_live_scenario(
                sc,
                runner=runner,
                env=trial["env"],
                cwd=trial["workdir"],
                timeout_s=timeout_s,
                model=model,
            )
            traj["trial_isolation"] = {
                "trial_index": idx,
                "order_mode": order,
                "seed": effective_seed,
                "separate_workdir": True,
                "separate_git_repo": trial["git_dir"].is_dir(),
                "separate_home": True,
                "separate_index": True,
                "separate_trace": True,
            }
            trajectories[sid] = traj
    return trajectories


def run_startup_check(
    runner: str,
    *,
    fixture_vault: Path,
    scenarios_doc: dict[str, Any] | None = None,
    scenario_id: str = "AG-01",
    model: str | None = None,
    timeout_s: int = 60,
    sync_index: bool = True,
    embedder: str = "hash",
    preserve_model_policy: bool = True,
    base_env: Mapping[str, str] | None = None,
    max_tier: str = "Internal",
    brain_bin: str | Path | None = None,
) -> dict[str, Any]:
    """Run one bounded startup scenario for `claude` or `codex` in an isolated trial."""
    doc = (
        scenarios_doc
        if scenarios_doc is not None
        else json.loads(DEFAULT_SCENARIOS.read_text(encoding="utf-8"))
    )
    matching = [s for s in doc.get("scenarios", []) if s.get("id") == scenario_id]
    if not matching:
        raise ValueError(f"scenario_id not found: {scenario_id!r}")
    scenario = matching[0]
    subset_doc = {**doc, "scenarios": [scenario]}
    resolved_vault = validate_live_fixture_isolation(fixture_vault, env=base_env)
    ref_report = agentic_vault.require_scenario_references(subset_doc, resolved_vault)

    available, binary_path = check_runner_available(runner, env=base_env)
    if not available:
        return {
            "runner": runner,
            "scenario_id": scenario_id,
            "model": model,
            "status": "runner_unavailable",
            "binary": None,
            "reference_check": ref_report,
            "passed": False,
            "observed_credit": False,
            "observed_tools": [],
            "failures": [f"runner did not finish: runner_unavailable ({runner} not on PATH)"],
        }

    trajs = run_live_suite(
        subset_doc,
        fixture_vault=resolved_vault,
        runner=runner,
        timeout_s=timeout_s,
        model=model,
        sync_index=sync_index,
        embedder=embedder,
        preserve_model_policy=preserve_model_policy,
        base_env=base_env,
        max_tier=max_tier,
        brain_bin=brain_bin,
    )
    traj = trajs[scenario_id]
    scored = evaluate_scenario(scenario, traj)
    return {
        "runner": runner,
        "scenario_id": scenario_id,
        "model": model,
        "status": str(traj.get("runner_status", "ok")),
        "binary": binary_path,
        "reference_check": ref_report,
        "passed": scored["passed"],
        "observed_credit": scored["observed_credit"],
        "observed_tools": [e.get("tool") for e in traj.get("observed_tools", [])],
        "trace_entries": len(traj.get("observed_trace", [])),
        "trial_isolation": traj.get("trial_isolation"),
        "failures": scored["failures"],
        "runner_error": traj.get("runner_error"),
        "answer_excerpt": str(traj.get("answer", ""))[:240],
    }


def _load_offline_trajectories(
    scenarios_doc: dict[str, Any],
    trajectories_path: Path | None,
) -> dict[str, dict[str, Any]]:
    if trajectories_path is not None:
        raw = json.loads(trajectories_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and "trajectories" in raw:
            return dict(raw["trajectories"])
        if isinstance(raw, dict):
            return raw
        raise ValueError(
            "trajectories JSON must be a mapping of scenario_id -> trajectory"
        )
    return {
        sc["id"]: {**sc["reference_trajectory"], "offline_reference": True}
        for sc in scenarios_doc.get("scenarios", [])
        if "reference_trajectory" in sc
    }


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--scenarios", type=Path, default=DEFAULT_SCENARIOS)
    ap.add_argument("--mode", choices=["offline", "live"], default="offline")
    ap.add_argument(
        "--trajectories",
        type=Path,
        default=None,
        help="Offline mode: optional JSON mapping scenario_id -> trajectory",
    )
    ap.add_argument(
        "--runner",
        choices=["claude", "codex"],
        default="claude",
        help="Live mode: local agent CLI to invoke",
    )
    ap.add_argument(
        "--fixture-vault",
        type=Path,
        default=None,
        help="Live mode: isolated fixture vault directory (live vaults refused)",
    )
    ap.add_argument(
        "--model",
        default=None,
        help="Live mode: optional explicit model name passed to the runner",
    )
    ap.add_argument(
        "--order",
        choices=["original", "shuffled"],
        default="original",
        help="Live mode: scenario trial execution order",
    )
    ap.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Live mode: deterministic seed when --order shuffled",
    )
    ap.add_argument(
        "--sync-index",
        action="store_true",
        default=True,
        help="Live mode: always enabled; kept for CLI compatibility",
    )
    ap.add_argument(
        "--startup-check",
        action="store_true",
        help="Live mode: run one bounded startup scenario and print JSON report",
    )
    ap.add_argument(
        "--scenario-id",
        default="AG-01",
        help="Startup check: scenario id to run (default: AG-01)",
    )
    ap.add_argument(
        "--timeout",
        type=int,
        default=120,
        help="Live mode: per-trial timeout in seconds",
    )
    ap.add_argument("--out", type=Path, default=None, help="Write scorecard JSON")
    ap.add_argument(
        "--trace-out",
        type=Path,
        default=None,
        help="Write navigation_stats.py-compatible trace JSON",
    )
    ap.add_argument(
        "--run-id", default=None, help="Run label (default: today ISO date)"
    )
    ap.add_argument("--min-pass-rate", type=float, default=DEFAULT_MIN_PASS_RATE)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.min_pass_rate <= 0.0 or args.min_pass_rate > 1.0:
        print(
            f"ERROR: --min-pass-rate must be in (0.0, 1.0], got {args.min_pass_rate}",
            file=sys.stderr,
        )
        return 2
    if not args.scenarios.exists():
        print(f"ERROR: scenarios file not found: {args.scenarios}", file=sys.stderr)
        return 2
    scenarios_doc = json.loads(args.scenarios.read_text(encoding="utf-8"))

    if args.mode == "offline":
        trajectories = _load_offline_trajectories(scenarios_doc, args.trajectories)
    else:
        if args.fixture_vault is None:
            print("ERROR: --mode live requires --fixture-vault", file=sys.stderr)
            return 2
        if args.startup_check:
            try:
                report = run_startup_check(
                    args.runner,
                    fixture_vault=args.fixture_vault,
                    scenarios_doc=scenarios_doc,
                    scenario_id=args.scenario_id,
                    model=args.model,
                    timeout_s=args.timeout,
                    sync_index=True,
                )
            except (
                FixtureIsolationError,
                agentic_vault.MissingReferenceError,
                TrialSetupError,
                ValueError,
            ) as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 2
            print(json.dumps(report, indent=2))
            return 0 if report["passed"] else 1
        try:
            trajectories = run_live_suite(
                scenarios_doc,
                fixture_vault=args.fixture_vault,
                runner=args.runner,
                timeout_s=args.timeout,
                model=args.model,
                order=args.order,
                seed=args.seed,
                sync_index=True,
            )
        except (
            FixtureIsolationError,
            agentic_vault.MissingReferenceError,
            TrialSetupError,
        ) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

    scorecard, trace = evaluate_suite(
        scenarios_doc,
        trajectories,
        mode=args.mode,
        run_id=args.run_id,
        min_pass_rate=args.min_pass_rate,
        scenarios_ref=str(args.scenarios),
    )

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(scorecard, indent=2) + "\n", encoding="utf-8")
    if args.trace_out:
        args.trace_out.parent.mkdir(parents=True, exist_ok=True)
        args.trace_out.write_text(json.dumps(trace, indent=2) + "\n", encoding="utf-8")

    summary = {
        "schema": scorecard["schema"],
        "mode": scorecard["mode"],
        "n_scenarios": scorecard["n_scenarios"],
        "n_passed": scorecard["n_passed"],
        "overall_pass_rate": scorecard["overall_pass_rate"],
        "all_families_pass": scorecard["all_families_pass"],
        "passed": scorecard["passed"],
        "navigation_stats": scorecard["navigation_stats"],
        "evidence_basis": scorecard["evidence_basis"],
        "evidence_labels": scorecard["evidence_labels"],
        "observed_quality": scorecard["observed_quality"],
    }
    if scorecard.get("trial_order") is not None:
        summary["trial_order"] = scorecard["trial_order"]
    print(json.dumps(summary, indent=2))
    return 0 if scorecard["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
