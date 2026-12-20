#!/usr/bin/env python3
"""Offline MCP protocol compatibility matrix for legacy (mcp<2) and candidate (mcp>=2).

Runs synthetic stdio checks, bundle smoke, negative controls, and pinned
@modelcontextprotocol/inspector CLI probes without modifying production pins.
"""
from __future__ import annotations

import argparse
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "mcp_clients"
INSPECTOR_PACKAGE = "@modelcontextprotocol/inspector@2.20.0"
CANDIDATE_MCP_VERSION = "2.4.0"


def _load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _make_synthetic_vault(base: Path) -> tuple[Path, Path]:
    vault = base / "vault"
    app_data = base / "app-data"
    (vault / "brain" / "resources").mkdir(parents=True, exist_ok=True)
    (vault / "raw").mkdir(parents=True, exist_ok=True)
    (vault / "overlay").mkdir(parents=True, exist_ok=True)
    note = vault / "brain" / "resources" / "sample-note.md"
    note.write_text(
        "---\n"
        "id: sample-note\n"
        "title: Sample Compatibility Note\n"
        "type: note\n"
        "classification: Internal\n"
        "created: 2026-12-01\n"
        "updated: 2026-12-01\n"
        "---\n\n"
        "Plain English synthetic body for compatibility testing.\n",
        encoding="utf-8",
    )
    return vault, app_data


def _broker_env(
    vault: Path,
    app_data: Path,
    *,
    profile: str = "interactive",
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    env["BRAIN_VAULT"] = str(vault)
    env["BRAIN_APP_DATA_DIR"] = str(app_data)
    env["BRAINIAC_HOME"] = str(app_data / "brainiac-home")
    env["BRAIN_INDEX_DIR"] = str(app_data / "index")
    env["BRAIN_EMBEDDER"] = "hash"
    env["BRAIN_MCP_PROFILE"] = profile
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    if extra:
        env.update(extra)
    return env


def _rpc_session(
    python_exe: str,
    env: dict[str, str],
    messages: list[dict[str, Any]],
    *,
    timeout: float = 20.0,
    optional_ids: set[Any] | None = None,
) -> tuple[list[dict[str, Any]], str, int]:
    optional = optional_ids or set()
    expected_ids = {m["id"] for m in messages if "id" in m} - optional
    proc = subprocess.Popen(
        [python_exe, "-m", "brain.mcp_adapter"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=False,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    for msg in messages:
        proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
    proc.stdin.flush()

    responses: list[dict[str, Any]] = []
    seen_ids: set[Any] = set()
    buf = b""
    deadline = time.monotonic() + timeout
    timed_out = False
    fd = proc.stdout.fileno()

    while expected_ids - seen_ids:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            timed_out = True
            break
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        buf += chunk
        while b"\n" in buf:
            raw_line, buf = buf.split(b"\n", 1)
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            responses.append(obj)
            if "id" in obj:
                seen_ids.add(obj["id"])

    proc.stdin.close()
    if timed_out:
        proc.kill()
        proc.wait(timeout=5)
        stderr = proc.stderr.read().decode("utf-8", errors="replace") + "\n[timeout]"
        return responses, stderr, -1
    try:
        proc.wait(timeout=max(1.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        stderr = proc.stderr.read().decode("utf-8", errors="replace") + "\n[timeout]"
        return responses, stderr, -1
    stderr = proc.stderr.read().decode("utf-8", errors="replace")
    return responses, stderr, proc.returncode


def _by_id(responses: list[dict[str, Any]], req_id: int) -> dict[str, Any] | None:
    for item in responses:
        if item.get("id") == req_id:
            return item
    return None


def _check_handshake(
    python_exe: str, env: dict[str, str], fixture_name: str
) -> dict[str, Any]:
    fx = _load_fixture(fixture_name)
    req = fx["initialize_request"]
    expected = fx["expected_server_protocol_version"]
    resps, stderr, rc = _rpc_session(
        python_exe, env, [req, {"jsonrpc": "2.0", "method": "notifications/initialized"}]
    )
    init = _by_id(resps, req["id"])
    if not init or "result" not in init:
        return {"ok": False, "expected": expected, "got": None, "rc": rc, "stderr": stderr[-300:]}
    got = init["result"].get("protocolVersion")
    return {
        "ok": got == expected and rc == 0,
        "expected": expected,
        "got": got,
        "capabilities": init["result"].get("capabilities", {}),
        "rc": rc,
    }


def validate_july_discovery_response(resp: dict[str, Any] | None, rc: int) -> bool:
    """Return True only when server/discover returned 2026-07-28 and capabilities with rc==0."""
    if rc != 0 or not isinstance(resp, dict) or "error" in resp:
        return False
    result = resp.get("result")
    if not isinstance(result, dict) or not result:
        return False
    supported_versions = result.get("supportedVersions")
    versions = result.get("protocolVersions")
    version = result.get("protocolVersion")
    caps = result.get("capabilities")
    has_july_version = (
        (isinstance(supported_versions, list) and "2026-07-28" in supported_versions)
        or (isinstance(versions, list) and "2026-07-28" in versions)
        or (isinstance(version, str) and version.strip() == "2026-07-28")
    )
    has_caps = isinstance(caps, dict) and len(caps) > 0
    return has_july_version and has_caps


def _check_july_discovery(python_exe: str, env: dict[str, str]) -> dict[str, Any]:
    fx = _load_fixture("handshake_july_discovery.json")
    req = fx["discover_request"]
    resps, stderr, rc = _rpc_session(python_exe, env, [req])
    resp = _by_id(resps, req["id"])
    supported = validate_july_discovery_response(resp, rc)
    return {
        "ok": supported,
        "supported": supported,
        "response": resp,
        "rc": rc,
        "stderr_tail": stderr[-300:],
    }


def _check_extra_wire_cases(
    python_exe: str, vault: Path, app_data: Path, init_2025: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    inited = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    ro_env = _broker_env(vault, app_data, profile="read_only")
    ro_resps, _, _ = _rpc_session(
        python_exe,
        ro_env,
        [
            init_2025,
            inited,
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {"name": "capture", "arguments": {"content": "blocked draft"}},
            },
        ],
    )
    hidden_resp = _by_id(ro_resps, 20) or {}
    hidden_refused = bool(
        "error" in hidden_resp or hidden_resp.get("result", {}).get("isError") is True
    )

    env = _broker_env(vault, app_data, profile="interactive")
    unk_req = {
        "jsonrpc": "2.0",
        "id": 30,
        "method": "initialize",
        "params": {
            "protocolVersion": "1999-01-01",
            "capabilities": {},
            "clientInfo": {"name": "unknown-ver-probe", "version": "0.1.0"},
        },
    }
    unk_resps, _, _ = _rpc_session(python_exe, env, [unk_req])
    unk_ver = (_by_id(unk_resps, 30) or {}).get("result", {}).get("protocolVersion")

    broken_app = app_data.parent / "broken-app-data"
    broken_app.write_text("not-a-directory", encoding="utf-8")
    broken_env = _broker_env(vault, broken_app, profile="interactive")
    ba_resps, _, ba_rc = _rpc_session(
        python_exe,
        broken_env,
        [
            init_2025,
            inited,
            {"jsonrpc": "2.0", "id": 40, "method": "tools/call", "params": {"name": "recent", "arguments": {"n": 1}}},
        ],
    )
    ba_resp = _by_id(ba_resps, 40) or {}
    ba_refused = "error" in ba_resp or ba_resp.get("result", {}).get("isError") is True
    ba_no_result = not ba_resp.get("result")
    broken_ok = bool(ba_refused or (ba_rc != 0 and ba_no_result))
    return {
        "direct_call_hidden_tool": {"ok": hidden_refused, "response": hidden_resp},
        "unknown_version": {"ok": bool(unk_ver and unk_ver != "1999-01-01"), "negotiated": unk_ver},
        "broken_audit": {"ok": broken_ok, "rc": ba_rc},
    }


def _check_wire_contract(
    python_exe: str, vault: Path, app_data: Path
) -> dict[str, dict[str, Any]]:
    env = _broker_env(vault, app_data, profile="interactive")
    init_2025 = _load_fixture("handshake_claude_desktop.json")["initialize_request"]
    inited = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    msgs = [
        init_2025,
        inited,
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "alerts", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "resources/list", "params": {}},
        {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "brain://note/sample-note"}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "alerts", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "exceptions", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "receipt_status", "arguments": {"receipt_id": "rcpt_synthetic_0001"}}},
        {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "vault_languages", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 9, "method": "ping", "params": {}},
    ]
    resps, _, rc = _rpc_session(python_exe, env, msgs)
    cancel_resps, _, cancel_rc = _rpc_session(
        python_exe,
        env,
        [
            init_2025,
            inited,
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "alerts", "arguments": {}}},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 11, "reason": "client cancel"}},
            {"jsonrpc": "2.0", "id": 12, "method": "ping", "params": {}},
        ],
        optional_ids={11},
    )
    tools = (_by_id(resps, 2) or {}).get("result", {}).get("tools", [])
    call_resp = _by_id(resps, 3) or {}
    structured_ok = (
        len(tools) > 0
        and all(t.get("title") and t.get("outputSchema") for t in tools)
        and isinstance(call_resp.get("result", {}).get("structuredContent"), dict)
    )
    res_list = _by_id(resps, 4) or {}
    res_read = _by_id(resps, 5) or {}
    resources_restricted = (
        ("error" in res_list or res_list.get("result", {}).get("resources") == [])
        and "error" in res_read
    )
    sim_ok = all(
        (_by_id(resps, i) or {}).get("result", {}).get("isError") is not True
        and "result" in (_by_id(resps, i) or {})
        for i in (6, 7, 8)
    )
    audit_ok = validate_audit_records(app_data, expected_cmd="mcp:vault_languages")
    extra = _check_extra_wire_cases(python_exe, vault, app_data, init_2025)
    return {
        "structured_output": {"ok": structured_ok, "tool_count": len(tools)},
        "resource_restrictions": {"ok": resources_restricted, "list": res_list, "read": res_read},
        "simultaneous_reads": {"ok": sim_ok},
        "audit_recorded": {"ok": audit_ok},
        "cancellation": {"ok": "result" in (_by_id(cancel_resps, 12) or {}) and cancel_rc == 0},
        "disconnect": {"ok": rc == 0, "rc": rc},
        **extra,
    }


def _check_bundle_smoke(python_exe: str, vault: Path, base: Path) -> dict[str, Any]:
    bin_dir = base / "shim-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / "brain-mcp"
    shim.write_text(
        f"#!/bin/sh\nPYTHONPATH={REPO_ROOT / 'src'} exec {python_exe} -m brain.mcp_adapter \"$@\"\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    proc = subprocess.run(
        [
            python_exe,
            str(REPO_ROOT / "packaging" / "mcpb" / "smoke_handshake.py"),
            str(REPO_ROOT / "packaging" / "mcpb" / "server" / "index.js"),
            str(bin_dir),
            str(vault),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    return {
        "ok": proc.returncode == 0,
        "rc": proc.returncode,
        "stdout": proc.stdout[-500:],
        "stderr": proc.stderr[-300:],
    }


def validate_resource_response(res_list: dict[str, Any]) -> bool:
    """Return True only when no unregistered resources are exposed."""
    if "error" in res_list:
        return True
    resources = res_list.get("result", {}).get("resources", [])
    return len(resources) == 0


def validate_audit_records(log_dir: Path, *, expected_cmd: str | None = None) -> bool:
    """Return True only when a valid SEC-06 MCP read-log record exists under read-log/."""
    if not log_dir.exists():
        return False
    candidate_dirs = [log_dir / "index" / "read-log", log_dir / "read-log"]
    for read_log_dir in candidate_dirs:
        if not read_log_dir.is_dir():
            continue
        for path in read_log_dir.glob("*.jsonl"):
            if not path.is_file() or path.stat().st_size == 0:
                continue
            for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                cmd = rec.get("cmd")
                if (
                    isinstance(cmd, str)
                    and cmd.startswith("mcp:")
                    and bool(rec.get("ts"))
                    and bool(rec.get("role"))
                    and bool(rec.get("max_tier"))
                ):
                    if expected_cmd is None or cmd == expected_cmd:
                        return True
    return False


def validate_handshake_response(resp: dict[str, Any] | None) -> bool:
    """Return True only when an explicit handshake response with protocolVersion arrived."""
    if not isinstance(resp, dict):
        return False
    result = resp.get("result")
    return isinstance(result, dict) and bool(result.get("protocolVersion"))


def run_negative_controls(base: Path) -> dict[str, dict[str, Any]]:
    """Prove the harness rejects planted defects instead of passing silently."""
    planted_resource = {
        "jsonrpc": "2.0",
        "id": 4,
        "result": {"resources": [{"uri": "brain://note/planted-unregistered"}]},
    }
    empty_audit_dir = base / "empty-audit"
    empty_audit_dir.mkdir(parents=True, exist_ok=True)
    return {
        "planted_unregistered_resource_rejected": {
            "ok": not validate_resource_response(planted_resource),
        },
        "dropped_audit_record_rejected": {
            "ok": not validate_audit_records(empty_audit_dir),
        },
        "missing_handshake_rejected": {
            "ok": not validate_handshake_response(None),
        },
    }


def classify_inspector_era(
    era: str, rc: int, stdout: str, stderr: str
) -> dict[str, Any]:
    """Classify a single Inspector CLI run, separating protocol results from CLI errors."""
    combined = (stderr + "\n" + stdout).lower()
    cli_arg_error = any(
        tok in combined
        for tok in ("unknown option", "invalid option", "missing required argument", "usage:")
    )
    saw_discover = "server/discover" in combined
    tool_count = 0
    try:
        parsed = json.loads(stdout)
        tools = parsed.get("result", {}).get("tools")
        if tools is None:
            tools = parsed.get("tools", [])
        if isinstance(tools, list):
            tool_count = len(tools)
    except json.JSONDecodeError:
        pass
    modern_protocol_rejected = (
        era == "modern"
        and rc != 0
        and not cli_arg_error
        and saw_discover
        and any(
            tok in combined
            for tok in (
                "version negotiation failed",
                "did not offer",
                "method not found",
                "no fallback",
            )
        )
    )
    no_fallback = "no fallback" in combined or "without fallback" in combined
    fallback = (
        era == "auto"
        and rc == 0
        and tool_count > 0
        and saw_discover
        and not no_fallback
        and any(
            tok in combined
            for tok in ("falling back", "fallback to", "legacy fallback", "method not found")
        )
    )
    return {
        "ok": rc == 0 and tool_count > 0,
        "rc": rc,
        "tool_count": tool_count,
        "cli_arg_error": cli_arg_error,
        "saw_july_discover": saw_discover,
        "modern_protocol_rejected": modern_protocol_rejected,
        "fallback_to_legacy": fallback,
        "transcript_tail": (stderr + "\n" + stdout)[-400:],
    }


def run_inspector_eras(
    python_exe: str, vault: Path, app_data: Path, *, timeout: int = 60
) -> dict[str, Any]:
    """Run pinned @modelcontextprotocol/inspector in legacy, modern, and auto eras."""
    npx = shutil.which("npx")
    if not npx:
        return {"available": False, "error": "npx not found on PATH"}
    eras: dict[str, Any] = {}
    for era in ("legacy", "modern", "auto"):
        cmd = [
            npx,
            "--yes",
            INSPECTOR_PACKAGE,
            "--cli",
            "--protocol-era",
            era,
            "--connect-timeout",
            "5000",
            "--format",
            "json",
            "-e",
            f"BRAIN_VAULT={vault}",
            "-e",
            f"BRAIN_APP_DATA_DIR={app_data}",
            "-e",
            f"BRAINIAC_HOME={app_data / 'brainiac-home'}",
            "-e",
            f"BRAIN_INDEX_DIR={app_data / 'index'}",
            "-e",
            "BRAIN_EMBEDDER=hash",
            "-e",
            f"PYTHONPATH={REPO_ROOT / 'src'}",
            "--method",
            "tools/list",
            python_exe,
            "-m",
            "brain.mcp_adapter",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            eras[era] = classify_inspector_era(era, proc.returncode, proc.stdout, proc.stderr)
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout if isinstance(exc.stdout, str) else ""
            err = exc.stderr if isinstance(exc.stderr, str) else ""
            eras[era] = classify_inspector_era(era, -1, out, err + "\n[timeout]")
    return {
        "available": True,
        "inspector_package": INSPECTOR_PACKAGE,
        "eras": eras,
        "strict_modern_rejected_legacy": eras["modern"]["modern_protocol_rejected"],
        "auto_fallback_distinguished": eras["auto"]["fallback_to_legacy"],
    }


def probe_candidate_sdk(python_candidate: str) -> dict[str, Any]:
    """Inspect pinned candidate mcp>=2 SDK in an isolated interpreter."""
    code = (
        "import importlib.metadata as im, json, mcp.types as t\n"
        "out = {\n"
        "  'mcp_version': im.version('mcp'),\n"
        "  'latest_protocol_version': getattr(t, 'LATEST_PROTOCOL_VERSION', None),\n"
        "  'has_sep_1686_tasks': hasattr(t, 'Task') and hasattr(t, 'CreateTaskResult'),\n"
        "}\n"
        "try:\n"
        "  from mcp.server.fastmcp import FastMCP\n"
        "  out['fastmcp_import_ok'] = True\n"
        "except Exception as e:\n"
        "  out['fastmcp_import_ok'] = False\n"
        "  out['fastmcp_import_error'] = f'{type(e).__name__}: {e}'\n"
        "try:\n"
        "  from mcp.server.mcpserver import MCPServer\n"
        "  out['mcpserver_public'] = sorted(n for n in dir(MCPServer) if not n.startswith('_'))\n"
        "except Exception as e:\n"
        "  out['mcpserver_error'] = f'{type(e).__name__}: {e}'\n"
        "try:\n"
        "  import mcp.shared.version\n"
        "  out['shared_version_module'] = True\n"
        "except Exception:\n"
        "  out['shared_version_module'] = False\n"
        "print(json.dumps(out))\n"
    )
    proc = subprocess.run(
        [python_candidate, "-c", code], capture_output=True, text=True, timeout=15
    )
    if proc.returncode != 0:
        return {"ok": False, "error": proc.stderr[-400:]}
    data = json.loads(proc.stdout)
    try:
        mcp_major = int(str(data.get("mcp_version", "0")).split(".", 1)[0])
    except ValueError:
        mcp_major = 0
    mcpserver_import_ok = (
        isinstance(data.get("mcpserver_public"), list) and "mcpserver_error" not in data
    )
    sdk_ready = bool(
        mcp_major >= 2 and mcpserver_import_ok and data.get("has_sep_1686_tasks")
    )
    requirements: list[str] = []
    if not data.get("fastmcp_import_ok"):
        requirements.append("MIG-01: Port BrokerServer from mcp.server.fastmcp.FastMCP to mcp.server.mcpserver.MCPServer")
    if not data.get("shared_version_module"):
        requirements.append("MIG-02: Remove references to mcp.shared.version (removed in mcp 2.x)")
    if "middleware" in data.get("mcpserver_public", []):
        requirements.append("MIG-03: Re-classify new MCPServer public methods (description, extensions, middleware, remove_prompt, title, version) in test_mcp_broker_doors.py")
    data["mcp_major"] = mcp_major
    data["mcpserver_import_ok"] = mcpserver_import_ok
    data["sdk_ready"] = sdk_ready
    data["migration_requirements"] = requirements
    data["ok"] = sdk_ready
    return data


def _run_server_suite(python_exe: str, base: Path, label: str) -> dict[str, Any]:
    suite_dir = base / label
    vault, app_data = _make_synthetic_vault(suite_dir)
    env = _broker_env(vault, app_data)
    return {
        "init_2024_11_05": _check_handshake(python_exe, env, "handshake_generic_stdio.json"),
        "init_2025_11_25": _check_handshake(python_exe, env, "handshake_claude_desktop.json"),
        "july_discovery": _check_july_discovery(python_exe, env),
        "wire": _check_wire_contract(python_exe, vault, app_data),
        "bundle_smoke": _check_bundle_smoke(python_exe, vault, suite_dir),
    }


def _suite_passed(suite: dict[str, Any], *, require_july: bool) -> bool:
    base_ok = (
        suite["init_2024_11_05"]["ok"]
        and suite["init_2025_11_25"]["ok"]
        and all(v["ok"] for v in suite["wire"].values())
        and suite["bundle_smoke"]["ok"]
    )
    if require_july:
        return bool(base_ok and suite["july_discovery"]["ok"])
    return bool(base_ok)


def run_matrix(
    *,
    mode: str,
    python_legacy: str,
    python_candidate: str | None = None,
    skip_inspector: bool = False,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="brain-mcp-compat-") as tmp:
        base = Path(tmp)
        legacy = _run_server_suite(python_legacy, base, "legacy")
        neg = run_negative_controls(base)
        insp_vault, insp_app = _make_synthetic_vault(base / "inspector")
        inspector = (
            {"skipped": True}
            if skip_inspector
            else run_inspector_eras(python_legacy, insp_vault, insp_app)
        )
        if python_candidate:
            candidate = probe_candidate_sdk(python_candidate)
            cand_server = _run_server_suite(python_candidate, base, "candidate")
            candidate["server"] = cand_server
            candidate["server_ok"] = _suite_passed(cand_server, require_july=True)
        else:
            candidate = {"skipped": True, "sdk_ready": False, "server_ok": False}

    legacy_ok = _suite_passed(legacy, require_july=False)
    neg_ok = all(v["ok"] for v in neg.values())
    insp_ok = (
        True
        if skip_inspector
        else (
            inspector.get("available")
            and inspector["eras"]["legacy"]["ok"]
            and inspector["strict_modern_rejected_legacy"]
            and inspector["auto_fallback_distinguished"]
        )
    )
    if mode == "strict-candidate":
        passed = bool(
            python_candidate
            and candidate.get("sdk_ready")
            and candidate.get("server_ok")
            and legacy_ok
            and insp_ok
            and neg_ok
        )
    else:
        passed = bool(legacy_ok and neg_ok and insp_ok)

    return {
        "mode": mode,
        "passed": passed,
        "inspector_package": INSPECTOR_PACKAGE,
        "legacy": legacy,
        "negative_controls": neg,
        "inspector": inspector,
        "candidate": candidate,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MCP protocol compatibility matrix runner.")
    parser.add_argument("--mode", choices=("baseline", "strict-candidate"), default="baseline")
    parser.add_argument("--python-legacy", default=sys.executable)
    parser.add_argument("--python-candidate", default=None)
    parser.add_argument("--skip-inspector", action="store_true")
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)

    report = run_matrix(
        mode=args.mode,
        python_legacy=args.python_legacy,
        python_candidate=args.python_candidate,
        skip_inspector=args.skip_inspector,
    )
    text = json.dumps(report, indent=2)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
