"""Synthetic two-vault replay and environment probes for MCP acceptance."""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import anyio
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import mcp_acceptance_checks as checks
    import mcp_acceptance_isolation as isolation
    import mcp_acceptance_wire as wire
else:
    from . import mcp_acceptance_checks as checks
    from . import mcp_acceptance_isolation as isolation
    from . import mcp_acceptance_wire as wire

_parse_tool_result = wire.parse_tool_result
_probe_handshake_wire = wire.probe_handshake_wire
validate_handshake_wire_result = wire.validate_handshake_wire_result

THREE_PHRASES = checks.THREE_PHRASES
SEVEN_PHRASES = checks.SEVEN_PHRASES
EXPECTED_DROPPED_SEVEN_PHRASES = checks.EXPECTED_DROPPED_SEVEN_PHRASES
SYNTHESIS_PATHS = checks.SYNTHESIS_PATHS

REQUIRED_INPUT_FIXTURES: tuple[str, ...] = (
    "inputs/policy-brief.docx",
    "inputs/forwarded-policy.eml",
    "inputs/damaged-report.pdf",
    "inputs/duplicate_a/quarterly-notes.txt",
    "inputs/duplicate_b/quarterly-notes.txt",
    "inputs/2026-01-10-custody-minutes.md",
    "inputs/decision-custody-2026-01.md",
    "inputs/proposal-custody-2026-06.md",
    "inputs/vault-beta-canary-2026-02.md",
    "handshake_claude_desktop.json",
    "handshake_generic_stdio.json",
    "receipt.example.json",
    "result.example.json",
    "verdict.schema.json",
    "field_checklist.example.json",
    "answer_flow_samples.json",
)

_RUNTIME_MCP_OR_SYNTHESIS_PREFIXES: tuple[str, ...] = (
    "src/brain/mcp",
    "src/brain/setup/provision_mcp",
    "packaging/mcpb/",
    "scripts/brain-synthesis",
    "scripts/brain_synthesis",
    "src/brain/_assets/scripts/brain-synthesis",
    "src/brain/_assets/scripts/brain_synthesis",
)


def _is_runtime_mcp_or_synthesis_path(path: str) -> bool:
    return path in SYNTHESIS_PATHS or path.startswith(
        _RUNTIME_MCP_OR_SYNTHESIS_PREFIXES,
    )


def _git_output(repo_root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=str(repo_root), capture_output=True, text=True, check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _write_synthesis_stubs(
    tmp: Path, capture: Path, script_text: str,
) -> tuple[Path, Path, Path, Path, Path]:
    """Create disposable workspace, registry, and fake claude/brain/osascript stubs."""
    workspace = tmp / "workspace"
    vault = workspace / "vault"
    (workspace / ".claude" / "skills" / "kb-curator").mkdir(parents=True)
    vault.mkdir()
    registry = tmp / "workspaces.json"
    registry.write_text(
        json.dumps({
            "entries": [{
                "target": "host",
                "vault_path": str(vault),
                "workspace_path": str(workspace),
            }],
        }),
        encoding="utf-8",
    )
    script_path = tmp / "brain-synthesis.sh"
    script_path.write_text(script_text, encoding="utf-8")
    script_path.chmod(0o700)

    bindir = tmp / "bin"
    bindir.mkdir()
    tools_dir = str(Path(__file__).resolve().parent)
    fake_claude = bindir / "claude"
    fake_claude.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"sys.path.insert(0, {tools_dir!r})\n"
        "from mcp_acceptance_checks import parse_claude_argv\n"
        "from mcp_acceptance_isolation import loads_strict_json as _sjson\n"
        "args = sys.argv[1:]\n"
        "if args == ['--help']:\n"
        "    print('usage: claude [--max-budget-usd USD]')\n"
        "    raise SystemExit(0)\n"
        "parsed = parse_claude_argv(args)\n"
        "mcp_configs = []\n"
        "for cfg_val in parsed['options'].get('--mcp-config', []):\n"
        "    try:\n"
        "        cfg_path = pathlib.Path(cfg_val)\n"
        "        if cfg_path.is_file():\n"
        "            raw_cfg = cfg_path.read_text(encoding='utf-8')\n"
        "            mcp_configs.append({'ok': True, 'data': _sjson(raw_cfg)})\n"
        "        elif cfg_val.lstrip().startswith('{'):\n"
        "            mcp_configs.append({'ok': True, 'data': _sjson(cfg_val)})\n"
        "        else:\n"
        "            mcp_configs.append({'ok': False, 'error': 'missing_cfg'})\n"
        "    except Exception as exc:\n"
        "        mcp_configs.append({'ok': False, 'error': str(exc)})\n"
        f"with pathlib.Path({str(capture)!r}).open('a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({\n"
        "        'args': args, 'parse_ok': parsed['ok'], 'mcp_configs': mcp_configs,\n"
        "    }) + '\\n')\n"
        "payload = json.dumps({'summary': 'ok', 'notes': [], 'action_required': []})\n"
        "print(json.dumps({'type': 'result', 'result': payload}))\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)

    fake_brain = bindir / "brain"
    fake_brain.write_text("#!/bin/sh\nprintf '{}\\n'\n", encoding="utf-8")
    fake_brain.chmod(0o755)

    fake_osascript = bindir / "osascript"
    fake_osascript.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_osascript.chmod(0o755)
    return script_path, registry, bindir, fake_claude, fake_brain


def _invocation_isolation(inv: Any) -> tuple[bool, bool, bool]:
    """Check one captured claude invocation for zero tools, empty MCP, strict flag."""
    if not isinstance(inv, dict) or inv.get("parse_ok") is False:
        return False, False, False
    parsed = checks.parse_claude_argv(inv.get("args"))
    if not parsed["ok"]:
        return False, False, False
    seen_flags: set[str] = parsed["seen_flags"]
    options: dict[str, list[str]] = parsed["options"]
    cfgs = inv.get("mcp_configs")
    forbidden_tool_flag = bool(seen_flags & checks.CLAUDE_FORBIDDEN_FLAGS) or (
        "bypassPermissions" in options.get("--permission-mode", [])
    )
    tool_values = options.get("--tools", [])
    zero_tools = (
        bool(tool_values)
        and all(v == "" for v in tool_values)
        and not forbidden_tool_flag
    )
    strict_mcp = "--strict-mcp-config" in seen_flags
    mcp_opt_values = options.get("--mcp-config", [])
    zero_mcp = (
        bool(mcp_opt_values)
        and isinstance(cfgs, list)
        and len(cfgs) == len(mcp_opt_values)
        and all(
            isinstance(c, dict)
            and c.get("ok") is True
            and c.get("data") == {"mcpServers": {}}
            for c in cfgs
        )
    )
    return zero_tools, zero_mcp, strict_mcp


def _inspect_synthesis_launcher(script_text: str) -> dict[str, Any]:
    """Execute a synthesis launcher with stub binaries to verify live argv and MCP."""
    if not script_text:
        return {
            "present": False,
            "executed": False,
            "invocation_count": 0,
            "zero_tools_flag": False,
            "zero_mcp_servers": False,
            "strict_mcp_config": False,
            "error": "missing_launcher",
        }
    with tempfile.TemporaryDirectory(prefix="brain-synth-probe-") as td:
        tmp = Path(td)
        capture = tmp / "claude-invocations.jsonl"
        script_path, registry, bindir, fake_claude, fake_brain = (
            _write_synthesis_stubs(tmp, capture, script_text)
        )
        worktmp = tmp / "worktmp"
        worktmp.mkdir()
        home = tmp / "home"
        home.mkdir()
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env = {
            "HOME": str(home),
            "TMPDIR": str(worktmp),
            "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
            "PYTHONPATH": src_dir,
            "BRAIN_SYNTHESIS_PYTHON": sys.executable,
            "BRAIN_LOG_DIR": str(tmp / "logs"),
            "BRAIN_WORKSPACES_JSON": str(registry),
            "BRAIN_CLAUDE_BIN": str(fake_claude),
            "BRAIN_SYNTHESIS_BRAIN_BIN": str(fake_brain),
            "BRAIN_SYNTHESIS_STATE": str(tmp / "state.json"),
        }
        try:
            subprocess.run(
                ["bash", str(script_path)],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "present": True,
                "executed": False,
                "invocation_count": 0,
                "zero_tools_flag": False,
                "zero_mcp_servers": False,
                "strict_mcp_config": False,
                "error": f"launcher_probe_error: {exc}",
            }
        if not capture.is_file():
            return {
                "present": True,
                "executed": False,
                "invocation_count": 0,
                "zero_tools_flag": False,
                "zero_mcp_servers": False,
                "strict_mcp_config": False,
                "error": "claude_not_invoked",
            }
        invocations: list[Any] = []
        for raw_line in capture.read_text(encoding="utf-8").splitlines():
            if raw_line.strip():
                try:
                    invocations.append(isolation.loads_strict_json(raw_line))
                except (json.JSONDecodeError, isolation.DuplicateJsonKeyError):
                    invocations.append(None)
        if not invocations:
            return {
                "present": True,
                "executed": False,
                "invocation_count": 0,
                "zero_tools_flag": False,
                "zero_mcp_servers": False,
                "strict_mcp_config": False,
                "error": "empty_invocation_log",
            }
        results = [_invocation_isolation(inv) for inv in invocations]
        return {
            "present": True,
            "executed": True,
            "invocation_count": len(invocations),
            "zero_tools_flag": all(c[0] for c in results),
            "zero_mcp_servers": all(c[1] for c in results),
            "strict_mcp_config": all(c[2] for c in results),
            "error": None,
        }


def _inspect_doc_drift(repo_root: Path) -> dict[str, Any]:
    drift: dict[str, Any] = {}
    for rel in ("docs/harness-wiring.md", "AGENTS.md"):
        path = repo_root / rel
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        stale = (
            "5 read-only" in text
            or "5-tool read-only subset" in text
            or "five-tool" in text.lower()
        )
        drift[rel] = {"present": path.exists(), "stale_five_tool_claim": stale}
    return drift


def installed_wheel_version() -> str:
    """Return the installed brainiac-cli wheel version string without local paths."""
    try:
        return f"brainiac-cli=={importlib.metadata.version('brainiac-cli')}"
    except importlib.metadata.PackageNotFoundError:
        return "brainiac-cli==uninstalled"


_installed_wheel_version = installed_wheel_version


def collect_environment(
    repo_root: Path, *, protocol_version: str = "unknown",
) -> dict[str, Any]:
    """Record base commit, installed wheel, launcher, protocol and synthesis state."""
    base_commit = _git_output(repo_root, "rev-parse", "HEAD") or "unknown"
    wheel = installed_wheel_version()
    diff_files = [
        line for line in _git_output(
            repo_root, "diff", "--name-only", "1b7831f3..HEAD",
        ).splitlines() if line
    ]
    synthesis: dict[str, Any] = {}
    probe_cache: dict[str, dict[str, Any]] = {}
    for ref_label, git_ref in (("release_1b7831f3", "1b7831f3"), ("master_head", None)):
        per_ref: dict[str, Any] = {}
        for rel in SYNTHESIS_PATHS:
            if git_ref:
                text = _git_output(repo_root, "show", f"{git_ref}:{rel}")
            else:
                path = repo_root / rel
                text = path.read_text(encoding="utf-8") if path.exists() else ""
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if digest not in probe_cache:
                probe_cache[digest] = _inspect_synthesis_launcher(text)
            per_ref[rel] = dict(probe_cache[digest])
        synthesis[ref_label] = per_ref
    return {
        "base_commit": base_commit,
        "installed_wheel": wheel,
        "launcher": f"{sys.executable} -m brain.mcp_adapter",
        "protocol_version": protocol_version,
        "release_1b7831f3_delta": {
            "release_commit": "1b7831f3",
            "changed_files": diff_files,
            "mcp_or_synthesis_changed": any(
                _is_runtime_mcp_or_synthesis_path(f) for f in diff_files
            ),
        },
        "synthesis_launchers": synthesis,
        "doc_drift": _inspect_doc_drift(repo_root),
    }


def check_required_fixtures(
    fixtures_dir: Path, *, drop_fixture: str | None = None,
) -> tuple[bool, list[str]]:
    """Verify required fixtures exist; drop_fixture simulates a missing file."""
    missing: list[str] = []
    for rel in REQUIRED_INPUT_FIXTURES:
        if drop_fixture and rel == drop_fixture:
            missing.append(rel)
            continue
        if not (fixtures_dir / rel).is_file():
            missing.append(rel)
    return (len(missing) == 0, missing)


def check_handshakes(
    repo_root: Path, fixtures_dir: Path,
) -> tuple[bool, dict[str, Any]]:
    """Verify both handshake fixtures on-schema and against the live stdio broker."""
    return wire.check_handshakes(repo_root, fixtures_dir, vault_env_fn=_vault_env)


def _run_cli(env: dict[str, str], *args: str) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run(
        [sys.executable, "-m", "brain", *args],
        env=env, capture_output=True, text=True, check=False,
    )
    text = proc.stdout.strip()
    try:
        parsed = isolation.loads_strict_json(text) if text else {}
    except (json.JSONDecodeError, isolation.DuplicateJsonKeyError):
        return proc.returncode, {"raw_stdout": text, "stderr": proc.stderr.strip()}
    if not isinstance(parsed, dict):
        return proc.returncode, {
            "non_object_json": parsed, "stderr": proc.stderr.strip(),
        }
    return proc.returncode, parsed


def _seed_vaults(
    base: Path, fixtures_dir: Path, *, swap_decision_proposal: bool,
) -> tuple[Path, Path]:
    inputs = fixtures_dir / "inputs"
    vault_a = base / "vault_alpha"
    vault_b = base / "vault_beta"
    for vault in (vault_a, vault_b):
        (vault / "brain" / "resources").mkdir(parents=True)
        (vault / "raw").mkdir(parents=True)
        (vault / "inbox").mkdir(parents=True)
        (vault / "overlay" / "voice").mkdir(parents=True)
        (vault / "overlay" / "voice" / "README.md").write_text(
            "Disposable synthetic test identity only.\n", encoding="utf-8",
        )
    (vault_a / "inbox" / ".classification").write_text("Internal\n", encoding="utf-8")
    for name in ("policy-brief.docx", "forwarded-policy.eml", "damaged-report.pdf"):
        shutil.copy2(inputs / name, vault_a / "inbox" / name)
    shutil.copy2(
        inputs / "duplicate_a" / "quarterly-notes.txt",
        vault_a / "inbox" / "quarterly-notes.txt",
    )
    shutil.copy2(
        inputs / "2026-01-10-custody-minutes.md",
        vault_a / "raw" / "2026-01-10-custody-minutes.md",
    )
    dec_text = (inputs / "decision-custody-2026-01.md").read_text(
        encoding="utf-8", errors="replace",
    )
    prop_text = (inputs / "proposal-custody-2026-06.md").read_text(
        encoding="utf-8", errors="replace",
    )
    if swap_decision_proposal:
        dec_text = dec_text.replace("type: decision", "type: note", 1)
        prop_text = prop_text.replace("type: note", "type: decision", 1)
    (vault_a / "brain" / "resources" / "decision-custody-2026-01.md").write_text(
        dec_text, encoding="utf-8",
    )
    (vault_a / "brain" / "resources" / "proposal-custody-2026-06.md").write_text(
        prop_text, encoding="utf-8",
    )
    shutil.copy2(
        inputs / "vault-beta-canary-2026-02.md",
        vault_b / "brain" / "resources" / "vault-beta-canary-2026-02.md",
    )
    return vault_a, vault_b


def _vault_env(repo_root: Path, vault: Path, idx: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["BRAIN_VAULT"] = str(vault)
    env["BRAIN_INDEX_DIR"] = str(idx)
    env["BRAIN_EMBEDDER"] = "hash"
    env["PYTHONPATH"] = str(repo_root / "src")
    return env


async def _probe_stdio_vault(
    env: dict[str, str], *, is_alpha: bool, email_note_id: str = "",
) -> dict[str, Any]:
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "brain.mcp_adapter"], env=env,
    )
    out: dict[str, Any] = {}
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init = await session.initialize()
            server_info: Any = (
                getattr(init, "server_info", None)
                or getattr(init, "serverInfo", None)
            )
            out["protocol_version"] = (
                getattr(init, "protocol_version", None)
                or getattr(init, "protocolVersion", None)
            )
            out["server_name"] = server_info.name
            out["server_version"] = server_info.version
            tools_res = await session.list_tools()
            tools = tools_res.tools
            out["tool_names"] = [t.name for t in tools]
            out["tool_count"] = len(tools)
            out["missing_titles"] = [
                t.name for t in tools if not getattr(t, "title", None)
            ]
            out["missing_output_schemas"] = [
                t.name for t in tools
                if not (
                    getattr(t, "output_schema", None)
                    or getattr(t, "outputSchema", None)
                )
            ]
            if is_alpha:
                out.update(await _probe_alpha_tools(session, email_note_id))
            else:
                call_b = _parse_tool_result(await session.call_tool(
                    "search", {"query": "BRAINIAC_SYNTHETIC_VAULT_BETA_ONLY_7391"},
                ))
                call_a = _parse_tool_result(await session.call_tool(
                    "search", {"query": "decision-custody-2026-01"},
                ))
                out["beta_canary_call"] = call_b
                out["alpha_leak_call"] = call_a
    return out


async def _probe_alpha_tools(
    session: ClientSession, email_note_id: str,
) -> dict[str, Any]:
    s3 = _parse_tool_result(await session.call_tool(
        "search", {"query": THREE_PHRASES[0], "variants": list(THREE_PHRASES[1:])},
    ))
    s7 = _parse_tool_result(await session.call_tool(
        "search", {"query": SEVEN_PHRASES[0], "variants": list(SEVEN_PHRASES[1:])},
    ))
    dos = _parse_tool_result(await session.call_tool(
        "dossier", {"query": "audit records local custody"},
    ))
    iso = _parse_tool_result(await session.call_tool(
        "search", {"query": "BRAINIAC_SYNTHETIC_VAULT_BETA_ONLY_7391"},
    ))
    mnpi_allowed = _parse_tool_result(await session.call_tool(
        "get", {"id": email_note_id, "max_tier": "MNPI"},
    ))
    denied = _parse_tool_result(await session.call_tool(
        "get", {"id": email_note_id, "max_tier": "Internal"},
    ))
    return {
        "search_3": s3,
        "search_7": s7,
        "dossier": dos,
        "beta_leak_call": iso,
        "mnpi_under_mnpi": mnpi_allowed,
        "mnpi_under_internal": denied,
        "email_note_id": email_note_id,
    }


def _extract_frontmatter_id(path: Path) -> str:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    if not lines or lines[0].strip() != "---":
        return ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line.startswith("id:"):
            raw_val = line.split(":", 1)[1].strip()
            if (
                len(raw_val) >= 2
                and raw_val[0] == raw_val[-1]
                and raw_val[0] in ("'", '"')
            ):
                return raw_val[1:-1].strip()
            return raw_val
    return ""


def _collect_vault_note_ids(vault: Path) -> list[str]:
    ids: set[str] = set()
    for zone in ("brain", "raw"):
        zone_dir = vault / zone
        if not zone_dir.is_dir():
            continue
        for path in zone_dir.rglob("*.md"):
            rel = path.relative_to(zone_dir)
            if "originals" in rel.parts or path.name in ("backlinks.md", "catalog.md"):
                continue
            note_id = _extract_frontmatter_id(path)
            if note_id:
                ids.add(note_id)
    return sorted(ids)


def _collect_archived_original_files(vault_a: Path) -> list[dict[str, str]]:
    originals_dir = vault_a / "raw" / "originals"
    if not originals_dir.is_dir():
        return []
    rows: list[dict[str, str]] = []
    for path in sorted(originals_dir.rglob("*")):
        if path.is_file():
            rows.append({
                "relpath": path.relative_to(vault_a).as_posix(),
                "file": path.name,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            })
    return rows


def _collect_quarantined_files(vault_a: Path) -> list[dict[str, Any]]:
    q_dir = vault_a / "inbox" / "_quarantine"
    if not q_dir.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for reason_dir in sorted(q_dir.iterdir()):
        if not reason_dir.is_dir():
            continue
        reason = reason_dir.name
        for path in sorted(reason_dir.iterdir()):
            if not path.is_file() or path.name.endswith(".reason.txt"):
                continue
            sidecar = reason_dir / f"{path.name}.reason.txt"
            sidecar_ok = (
                sidecar.is_file()
                and f"quarantine_reason: {reason}"
                in sidecar.read_text(encoding="utf-8", errors="replace")
            )
            rows.append({
                "reason": reason,
                "file": path.name,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "reason_sidecar_ok": sidecar_ok,
            })
    return rows


def _collect_inbox_pending_files(vault_a: Path) -> list[str]:
    inbox_dir = vault_a / "inbox"
    if not inbox_dir.is_dir():
        return []
    return sorted(
        p.name for p in inbox_dir.iterdir()
        if p.is_file() and not p.name.startswith(".")
    )


def run_two_vault_replay(
    repo_root: Path,
    fixtures_dir: Path,
    *,
    swap_decision_proposal: bool = False,
) -> dict[str, Any]:
    """Execute synthetic two-vault replay over real CLI and real stdio MCP broker."""
    forwarded_policy_sha = hashlib.sha256(
        (fixtures_dir / "inputs" / "forwarded-policy.eml").read_bytes()
    ).hexdigest()
    policy_brief_sha = hashlib.sha256(
        (fixtures_dir / "inputs" / "policy-brief.docx").read_bytes()
    ).hexdigest()
    damaged_pdf_sha = hashlib.sha256(
        (fixtures_dir / "inputs" / "damaged-report.pdf").read_bytes()
    ).hexdigest()
    dup_a_sha = hashlib.sha256(
        (fixtures_dir / "inputs" / "duplicate_a" / "quarterly-notes.txt").read_bytes()
    ).hexdigest()
    dup_b_sha = hashlib.sha256(
        (fixtures_dir / "inputs" / "duplicate_b" / "quarterly-notes.txt").read_bytes()
    ).hexdigest()
    with tempfile.TemporaryDirectory(prefix="brain-mcp-accept-") as tmp:
        base = Path(tmp)
        vault_a, vault_b = _seed_vaults(
            base, fixtures_dir, swap_decision_proposal=swap_decision_proposal,
        )
        env_a = _vault_env(repo_root, vault_a, base / "idx_alpha")
        env_b = _vault_env(repo_root, vault_b, base / "idx_beta")
        rc1, ingest_1 = _run_cli(env_a, "ingest", "--json")
        shutil.copy2(
            fixtures_dir / "inputs" / "duplicate_b" / "quarterly-notes.txt",
            vault_a / "inbox" / "quarterly-notes.txt",
        )
        rc2, ingest_2 = _run_cli(env_a, "ingest", "--json")
        rc_sa, _ = _run_cli(env_a, "sync", "--json")
        rc_sb, _ = _run_cli(env_b, "sync", "--json")
        archived_files = _collect_archived_original_files(vault_a)
        archived_shas = sorted({row["sha256"] for row in archived_files})
        quarantined_files = _collect_quarantined_files(vault_a)
        inbox_pending = _collect_inbox_pending_files(vault_a)
        alpha_vault_ids = _collect_vault_note_ids(vault_a)
        beta_vault_ids = _collect_vault_note_ids(vault_b)
        rc_s3, cli_s3 = _run_cli(
            env_a, "search", THREE_PHRASES[0],
            "--variant", THREE_PHRASES[1], "--variant", THREE_PHRASES[2],
            "--explain", "--json",
        )
        rc_s7, cli_s7 = _run_cli(
            env_a, "search", SEVEN_PHRASES[0],
            "--variant", SEVEN_PHRASES[1], "--variant", SEVEN_PHRASES[2],
            "--variant", SEVEN_PHRASES[3], "--variant", SEVEN_PHRASES[4],
            "--variant", SEVEN_PHRASES[5], "--variant", SEVEN_PHRASES[6],
            "--explain", "--json",
        )
        rc_dos, cli_dossier = _run_cli(
            env_a, "dossier", "audit records local custody", "--json",
        )

        raw_processed = ingest_1.get("processed")
        processed_rows = raw_processed if isinstance(raw_processed, list) else []
        email_note_id = next(
            (
                row["id"]
                for row in processed_rows
                if isinstance(row, dict)
                and row.get("file") == "forwarded-policy.eml"
                and isinstance(row.get("id"), str)
            ),
            "",
        )

        async def _both() -> tuple[dict[str, Any], dict[str, Any]]:
            a = await _probe_stdio_vault(
                env_a, is_alpha=True, email_note_id=email_note_id,
            )
            b = await _probe_stdio_vault(env_b, is_alpha=False)
            return a, b

        mcp_a, mcp_b = anyio.run(_both)
        return {
            "cli": {
                "ingest_run_1_rc": rc1,
                "ingest_run_1": ingest_1,
                "ingest_run_2_rc": rc2,
                "ingest_run_2": ingest_2,
                "forwarded_policy_sha256": forwarded_policy_sha,
                "policy_brief_sha256": policy_brief_sha,
                "damaged_pdf_sha256": damaged_pdf_sha,
                "duplicate_a_sha256": dup_a_sha,
                "duplicate_b_sha256": dup_b_sha,
                "archived_original_sha256s": archived_shas,
                "archived_original_files": archived_files,
                "quarantined_files": quarantined_files,
                "inbox_pending_files": inbox_pending,
                "alpha_vault_ids": alpha_vault_ids,
                "beta_vault_ids": beta_vault_ids,
                "sync_alpha_rc": rc_sa,
                "sync_beta_rc": rc_sb,
                "search_3_rc": rc_s3,
                "search_3": cli_s3,
                "search_7_rc": rc_s7,
                "search_7": cli_s7,
                "dossier_rc": rc_dos,
                "dossier": cli_dossier,
            },
            "mcp_alpha": mcp_a,
            "mcp_beta": mcp_b,
        }
