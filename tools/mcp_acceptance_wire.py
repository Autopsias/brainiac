"""Closed-world MCP wire parsers and handshake capability verification."""
from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import mcp_acceptance_isolation as isolation
else:
    from . import mcp_acceptance_isolation as isolation

_ALLOWED_TOOL_RESULT_KEYS: frozenset[str] = frozenset({
    "content", "structuredContent", "isError", "resultType", "meta", "_meta",
})
_ALLOWED_TEXT_BLOCK_KEYS: frozenset[str] = frozenset({
    "type", "text", "annotations", "meta", "_meta",
})
_ALLOWED_INIT_RESULT_KEYS: frozenset[str] = frozenset({
    "protocolVersion", "capabilities", "serverInfo", "instructions", "_meta",
})
_ALLOWED_SERVER_INFO_KEYS: frozenset[str] = frozenset({
    "name", "title", "version", "websiteUrl", "icons", "description",
})
_ALLOWED_JSONRPC_RESP_KEYS: frozenset[str] = frozenset({
    "jsonrpc", "id", "result", "error",
})
_KNOWN_SERVER_CAPABILITY_KEYS: frozenset[str] = frozenset({
    "tools", "resources", "prompts", "experimental", "extensions",
    "logging", "completions", "tasks",
})
_DISALLOWED_SERVER_CAPABILITIES: frozenset[str] = frozenset({
    "logging", "completions", "tasks",
})
_REQUIRED_CAPABILITY_AXES: tuple[str, ...] = (
    "local_paths", "mcp_capabilities", "remote_file_support", "account_eligibility",
)
_REQUIRED_MCP_CAP_BOOL_KEYS: tuple[str, ...] = (
    "stdio_tools",
    "resources_refused_by_broker",
    "prompts_refused_by_broker",
    "tool_titles_supported_by_protocol",
    "output_schema_supported_by_protocol",
)
_MCP_KNOWN_PROPS: tuple[str, ...] = (
    "type", "text", "annotations", "meta", "_meta",
    "content", "structuredContent", "isError",
)


def _is_empty_or_none_meta(val: Any) -> bool:
    return val is None or (isinstance(val, dict) and len(val) == 0)


def _is_valid_jsonrpc_id(val: Any) -> bool:
    return (isinstance(val, int) and not isinstance(val, bool)) or (
        isinstance(val, str) and bool(val)
    )


def _same_jsonrpc_id(actual: Any, expected: int | str) -> bool:
    return type(actual) is type(expected) and actual == expected


def _has_only_str_keys(node: Any) -> bool:
    if isinstance(node, dict):
        return all(
            isinstance(k, str) and _has_only_str_keys(v)
            for k, v in node.items()
        )
    if isinstance(node, list):
        return all(_has_only_str_keys(item) for item in node)
    return True


def _canonical_json(obj: dict[str, Any]) -> str | None:
    if not _has_only_str_keys(obj):
        return None
    try:
        return json.dumps(obj, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError):
        return None


def _extract_object_fields(obj: Any) -> tuple[bool, dict[str, Any]]:
    """Extract all fields from a dict, Pydantic model, or namespace object."""
    if isinstance(obj, dict):
        if not all(isinstance(k, str) for k in obj):
            return False, {}
        return True, dict(obj)
    dump = getattr(obj, "model_dump", None)
    if callable(dump):
        dumped = dump(by_alias=True, exclude_none=False)
        if not isinstance(dumped, dict) or not all(
            isinstance(k, str) for k in dumped
        ):
            return False, {}
        return True, dumped
    if hasattr(obj, "__dict__"):
        raw = vars(obj)
        if not all(isinstance(k, str) for k in raw):
            return False, {}
        out = dict(raw)
        for prop in _MCP_KNOWN_PROPS:
            if prop not in out and hasattr(obj, prop):
                out[prop] = getattr(obj, prop)
        return True, out
    return False, {}


def _tool_err(error: str, *, is_error: bool = False) -> dict[str, Any]:
    return {"ok": False, "is_error": is_error, "error": error, "payload": {}}


def _parse_text_block(block: Any) -> tuple[bool, str | None, dict[str, Any]]:
    """Validate a single MCP text block against a closed allowlist of fields."""
    fields_ok, fields = _extract_object_fields(block)
    if not fields_ok:
        return False, "invalid_content_block", {}
    block_type = fields.get("type")
    if block_type is not None and block_type != "text":
        return False, "non_text_content_block", {}
    if not set(fields).issubset(_ALLOWED_TEXT_BLOCK_KEYS):
        return False, "unexpected_block_fields", {}
    if not (
        _is_empty_or_none_meta(fields.get("meta"))
        and _is_empty_or_none_meta(fields.get("_meta"))
    ):
        return False, "unexpected_block_meta", {}
    if fields.get("annotations") is not None:
        return False, "unexpected_block_annotations", {}
    text = fields.get("text")
    if not isinstance(text, str) or not text.strip():
        return False, "missing_text_content", {}
    try:
        parsed = isolation.loads_strict_json(text)
    except isolation.DuplicateJsonKeyError:
        return False, "duplicate_json_key", {}
    except json.JSONDecodeError as exc:
        return False, f"invalid_json: {exc.msg}", {}
    if not isinstance(parsed, dict):
        return False, "non_object_json_payload", {}
    return True, None, parsed


def _parse_structured_content(
    structured: Any,
) -> tuple[bool, str | None, dict[str, Any] | None, str | None]:
    if structured is None:
        return True, None, None, None
    if not isinstance(structured, dict):
        return False, "non_object_structured_content", None, None
    canon = _canonical_json(structured)
    if canon is None:
        return False, "non_serializable_structured_content", None, None
    return True, None, structured, canon


def _parse_content_blocks(
    content: Any,
) -> tuple[bool, str | None, dict[str, Any] | None]:
    if not isinstance(content, list):
        return False, "invalid_content_type", None
    if len(content) > 1:
        return False, "unexpected_extra_content_blocks", None
    if len(content) == 0:
        return True, None, None
    ok, err, parsed = _parse_text_block(content[0])
    return ok, err, parsed if ok else None


def _validate_error_content_blocks(content: Any) -> tuple[bool, str]:
    if content is None:
        return True, "tool_error"
    if not isinstance(content, list):
        return False, "invalid_content_type"
    if len(content) > 1:
        return False, "unexpected_extra_content_blocks"
    if not content:
        return True, "tool_error"
    fields_ok, fields = _extract_object_fields(content[0])
    if not fields_ok:
        return False, "invalid_content_block"
    block_type = fields.get("type")
    if block_type is not None and block_type != "text":
        return False, "non_text_content_block"
    if not set(fields).issubset(_ALLOWED_TEXT_BLOCK_KEYS):
        return False, "unexpected_block_fields"
    if not (
        _is_empty_or_none_meta(fields.get("meta"))
        and _is_empty_or_none_meta(fields.get("_meta"))
    ):
        return False, "unexpected_block_meta"
    if fields.get("annotations") is not None:
        return False, "unexpected_block_annotations"
    msg = fields.get("text")
    return True, msg[:200] if isinstance(msg, str) and msg.strip() else "tool_error"


def parse_tool_result(res: Any) -> dict[str, Any]:
    """Parse an MCP tool call result against a closed-world field allowlist."""
    fields_ok, fields = _extract_object_fields(res)
    if not fields_ok:
        return _tool_err("invalid_tool_result")
    raw_is_error = fields.get("isError")
    if raw_is_error is not None and not isinstance(raw_is_error, bool):
        return _tool_err("invalid_is_error_type")
    if not set(fields).issubset(_ALLOWED_TOOL_RESULT_KEYS):
        return _tool_err("unexpected_response_fields")
    if not (
        _is_empty_or_none_meta(fields.get("meta"))
        and _is_empty_or_none_meta(fields.get("_meta"))
    ):
        return _tool_err("unexpected_response_meta")
    if raw_is_error is True:
        if fields.get("structuredContent") is not None:
            return _tool_err("unexpected_error_structured_content", is_error=True)
        _, err_msg = _validate_error_content_blocks(fields.get("content"))
        return _tool_err(err_msg, is_error=True)

    s_ok, s_err, structured, structured_canon = _parse_structured_content(
        fields.get("structuredContent"),
    )
    if not s_ok:
        return _tool_err(s_err or "invalid_structured_content")

    c_ok, c_err, text_payload = _parse_content_blocks(fields.get("content"))
    if not c_ok:
        return _tool_err(c_err or "invalid_content")

    if text_payload is not None and structured is not None:
        if _canonical_json(text_payload) != structured_canon:
            return _tool_err("structured_content_mismatch")
        return {"ok": True, "is_error": False, "error": None, "payload": text_payload}
    payload = text_payload if text_payload is not None else structured
    if payload is None:
        return _tool_err("empty_tool_content")
    return {"ok": True, "is_error": False, "error": None, "payload": payload}


def _decode_wire_line(
    raw_line: bytes | bytearray,
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        text = raw_line.decode("utf-8")
    except UnicodeDecodeError:
        return None, "invalid_wire_utf8"
    try:
        msg = isolation.loads_strict_json(text)
    except isolation.DuplicateJsonKeyError:
        return None, "duplicate_json_key"
    except json.JSONDecodeError:
        return None, "invalid_wire_json"
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return None, "invalid_jsonrpc_envelope"
    return msg, None


def _read_jsonrpc_response(
    proc: subprocess.Popen[bytes],
    buf: bytearray,
    expected_id: int | str,
    deadline: float,
) -> tuple[dict[str, Any] | None, str | None]:
    """Read newline-delimited strict JSON-RPC messages until expected_id."""
    stdout = proc.stdout
    if stdout is None:
        return None, "missing_stdout_pipe"
    fd = stdout.fileno()
    sel = selectors.DefaultSelector()
    sel.register(fd, selectors.EVENT_READ)
    try:
        while True:
            while b"\n" in buf:
                raw_line, _, rest = buf.partition(b"\n")
                buf[:] = rest
                stripped = raw_line.strip()
                if not stripped:
                    continue
                msg, err = _decode_wire_line(stripped)
                if err is not None:
                    return None, err
                assert msg is not None
                if _same_jsonrpc_id(msg.get("id"), expected_id):
                    return msg, None
                if "id" not in msg and isinstance(msg.get("method"), str):
                    continue
                return None, "unexpected_jsonrpc_message"
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not sel.select(timeout=remaining):
                return None, "handshake_timeout"
            chunk = os.read(fd, 4096)
            if not chunk:
                return None, "handshake_eof"
            buf.extend(chunk)
    finally:
        sel.close()


def _probe_ids_for(init_id: int | str) -> tuple[int | str, int | str, int | str]:
    if isinstance(init_id, int) and not isinstance(init_id, bool):
        return init_id + 1, init_id + 2, init_id + 3
    return f"{init_id}:resources", f"{init_id}:templates", f"{init_id}:prompts"


def _send_jsonrpc(proc: subprocess.Popen[bytes], payload: dict[str, Any]) -> None:
    assert proc.stdin is not None
    proc.stdin.write((json.dumps(payload, allow_nan=False) + "\n").encode("utf-8"))


def _probe_advertised_surfaces(
    proc: subprocess.Popen[bytes],
    buf: bytearray,
    init_id: int | str,
    caps: dict[str, Any],
    deadline: float,
) -> tuple[dict[str, Any], str | None]:
    """Query list endpoints for advertised resources/prompts on the live broker."""
    res_adv = isinstance(caps.get("resources"), dict)
    prm_adv = isinstance(caps.get("prompts"), dict)
    if not (res_adv or prm_adv):
        return {}, None
    _send_jsonrpc(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    res_id, tpl_id, prm_id = _probe_ids_for(init_id)
    calls: list[tuple[int | str, str]] = []
    if res_adv:
        calls.extend(((res_id, "resources/list"), (tpl_id, "resources/templates/list")))
    if prm_adv:
        calls.append((prm_id, "prompts/list"))
    probes: dict[str, Any] = {}
    for req_id, method in calls:
        _send_jsonrpc(
            proc, {"jsonrpc": "2.0", "id": req_id, "method": method, "params": {}},
        )
        resp, err = _read_jsonrpc_response(proc, buf, req_id, deadline)
        if err is not None:
            return probes, f"{method}:{err}"
        probes[method] = resp
    return probes, None


def probe_handshake_wire(
    env: dict[str, str], initialize_request: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any], str | None]:
    """Run initialize and advertised-surface probes against the live stdio broker."""
    init_id = initialize_request.get("id")
    if not _is_valid_jsonrpc_id(init_id):
        return None, {}, "invalid_initialize_id"
    assert isinstance(init_id, (int, str))
    deadline = time.monotonic() + 60.0
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "brain.mcp_adapter"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            bufsize=0,
        )
    except OSError as exc:
        return None, {}, f"handshake_transport_error: {exc}"
    buf = bytearray()
    try:
        _send_jsonrpc(proc, initialize_request)
        init_resp, err = _read_jsonrpc_response(proc, buf, init_id, deadline)
        if err is not None or init_resp is None:
            return None, {}, err or "no_matching_initialize_response"
        result = init_resp.get("result")
        caps = result.get("capabilities") if isinstance(result, dict) else None
        if not isinstance(caps, dict):
            return init_resp, {}, None
        probes, probe_err = _probe_advertised_surfaces(
            proc, buf, init_id, caps, deadline,
        )
        return init_resp, probes, probe_err
    except (OSError, ValueError) as exc:
        return None, {}, f"handshake_transport_error: {exc}"
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
        if proc.stdout is not None:
            proc.stdout.close()


def _validate_capability_dict(
    cap: Any, allowed_keys: frozenset[str], *, require_all_false: bool = False,
) -> bool:
    if not isinstance(cap, dict) or not set(cap).issubset(allowed_keys):
        return False
    return all(
        isinstance(val, bool) and (not require_all_false or val is False)
        for val in cap.values()
    )


def _validate_empty_list_probe(resp: Any, list_key: str) -> bool:
    if (
        not isinstance(resp, dict)
        or resp.get("jsonrpc") != "2.0"
        or "error" in resp
        or not set(resp).issubset(_ALLOWED_JSONRPC_RESP_KEYS)
    ):
        return False
    result = resp.get("result")
    if not isinstance(result, dict):
        return False
    if not set(result).issubset({list_key, "nextCursor", "_meta"}):
        return False
    items = result.get(list_key)
    return (
        isinstance(items, list)
        and len(items) == 0
        and result.get("nextCursor") is None
        and _is_empty_or_none_meta(result.get("_meta"))
    )


def _validate_refusable_capability(
    cap: Any,
    *,
    refused: bool,
    allowed_keys: frozenset[str],
    probes: tuple[tuple[str, str], ...],
    surface_probes: dict[str, Any],
    err_prefix: str,
) -> tuple[bool, str | None]:
    if not refused:
        if _validate_capability_dict(cap, allowed_keys):
            return True, None
        return False, f"missing_or_invalid_{err_prefix}_capability"
    if cap is None:
        return True, None
    if not _validate_capability_dict(cap, allowed_keys, require_all_false=True):
        return False, f"{err_prefix}_capability_violation"
    if all(
        _validate_empty_list_probe(surface_probes.get(method), list_key)
        for method, list_key in probes
    ):
        return True, None
    return False, f"{err_prefix}_surface_not_empty"


def _validate_negotiated_capabilities(
    caps: Any, mcp_caps: dict[str, Any], surface_probes: dict[str, Any],
) -> tuple[bool, str | None]:
    """Check negotiated server capabilities against the fixture's MCP contract."""
    if not isinstance(caps, dict):
        return False, "missing_capabilities_object"
    if not set(caps).issubset(_KNOWN_SERVER_CAPABILITY_KEYS):
        return False, "unexpected_server_capabilities"
    if any(caps.get(k) is not None for k in _DISALLOWED_SERVER_CAPABILITIES):
        return False, "disallowed_server_capability"
    exp = caps.get("experimental")
    if exp is not None and exp != {}:
        return False, "unexpected_experimental_capability"
    tools_cap = caps.get("tools")
    if mcp_caps["stdio_tools"]:
        if not _validate_capability_dict(tools_cap, frozenset({"listChanged"})):
            return False, "missing_or_invalid_tools_capability"
    elif tools_cap is not None:
        return False, "unexpected_tools_capability"
    res_ok, res_err = _validate_refusable_capability(
        caps.get("resources"),
        refused=mcp_caps["resources_refused_by_broker"],
        allowed_keys=frozenset({"subscribe", "listChanged"}),
        probes=(
            ("resources/list", "resources"),
            ("resources/templates/list", "resourceTemplates"),
        ),
        surface_probes=surface_probes,
        err_prefix="resources",
    )
    if not res_ok:
        return False, res_err
    return _validate_refusable_capability(
        caps.get("prompts"),
        refused=mcp_caps["prompts_refused_by_broker"],
        allowed_keys=frozenset({"listChanged"}),
        probes=(("prompts/list", "prompts"),),
        surface_probes=surface_probes,
        err_prefix="prompts",
    )


def _valid_server_info(info: Any) -> bool:
    return (
        isinstance(info, dict)
        and set(info).issubset(_ALLOWED_SERVER_INFO_KEYS)
        and isinstance(info.get("name"), str)
        and bool(info["name"].strip())
        and isinstance(info.get("version"), str)
        and bool(info["version"].strip())
    )


def validate_handshake_wire_result(
    init_resp: Any,
    *,
    expected_ver: str,
    mcp_caps: dict[str, Any],
    surface_probes: dict[str, Any] | None = None,
) -> tuple[bool, bool, str | None, dict[str, Any] | None, str | None]:
    """Validate initialize envelope, protocolVersion, serverInfo, and capabilities."""
    if (
        not isinstance(init_resp, dict)
        or init_resp.get("jsonrpc") != "2.0"
        or not set(init_resp).issubset(_ALLOWED_JSONRPC_RESP_KEYS)
    ):
        return False, False, None, None, "invalid_jsonrpc_envelope"
    if "error" in init_resp:
        return False, False, None, None, f"jsonrpc_error: {init_resp['error']}"
    result = init_resp.get("result")
    if not isinstance(result, dict):
        return False, False, None, None, "missing_result_object"
    if not set(result).issubset(_ALLOWED_INIT_RESULT_KEYS):
        return False, False, None, None, "unexpected_initialize_result_fields"
    if not _is_empty_or_none_meta(result.get("_meta")):
        return False, False, None, None, "unexpected_initialize_meta"
    instr = result.get("instructions")
    if instr is not None and not isinstance(instr, str):
        return False, False, None, None, "invalid_instructions_type"
    ver = result.get("protocolVersion")
    negotiated_ver = ver if isinstance(ver, str) and ver else None
    caps = result.get("capabilities")
    negotiated_caps = caps if isinstance(caps, dict) else None
    caps_ok, caps_err = _validate_negotiated_capabilities(
        caps, mcp_caps, surface_probes or {},
    )
    if negotiated_ver is None:
        return False, caps_ok, None, negotiated_caps, "missing_protocol_version"
    if not _valid_server_info(result.get("serverInfo")):
        return False, caps_ok, negotiated_ver, negotiated_caps, "invalid_server_info"
    ver_matches = (
        negotiated_ver == expected_ver
        and mcp_caps.get("protocol_version") == expected_ver
    )
    if not ver_matches:
        return (
            False, caps_ok, negotiated_ver, negotiated_caps,
            "protocol_version_mismatch",
        )
    if not caps_ok:
        return False, False, negotiated_ver, negotiated_caps, caps_err
    return True, True, negotiated_ver, negotiated_caps, None


def _validate_handshake_fixture(
    data: Any,
) -> tuple[
    bool,
    bool,
    str | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
    str | None,
]:
    """Validate a decoded handshake fixture without assuming dict root."""
    if not isinstance(data, dict):
        return False, False, None, None, None, "invalid_fixture_object"
    axes = data.get("capability_axes")
    axes_dict = axes if isinstance(axes, dict) else {}
    local_ok = (
        isinstance(axes_dict.get("local_paths"), str)
        and bool(axes_dict["local_paths"].strip())
    )
    remote_ok = (
        isinstance(axes_dict.get("remote_file_support"), str)
        and bool(axes_dict["remote_file_support"].strip())
    )
    raw_mcp = axes_dict.get("mcp_capabilities")
    mcp_ok = (
        isinstance(raw_mcp, dict)
        and isinstance(raw_mcp.get("protocol_version"), str)
        and bool(raw_mcp["protocol_version"].strip())
        and all(isinstance(raw_mcp.get(k), bool) for k in _REQUIRED_MCP_CAP_BOOL_KEYS)
    )
    elig = axes_dict.get("account_eligibility")
    separated = (
        isinstance(elig, dict)
        and elig.get("protocol_support_implies_eligibility") is False
    )
    has_axes = (
        isinstance(axes, dict)
        and set(axes) == set(_REQUIRED_CAPABILITY_AXES)
        and local_ok and remote_ok and mcp_ok
        and isinstance(elig, dict) and bool(elig)
    )
    raw_ver = data.get("expected_server_protocol_version")
    expected_ver = raw_ver if isinstance(raw_ver, str) and raw_ver.strip() else None
    init_req = data.get("initialize_request")
    req_params = init_req.get("params") if isinstance(init_req, dict) else None
    req_ok = (
        isinstance(init_req, dict)
        and init_req.get("jsonrpc") == "2.0"
        and init_req.get("method") == "initialize"
        and _is_valid_jsonrpc_id(init_req.get("id"))
        and isinstance(req_params, dict)
        and isinstance(req_params.get("protocolVersion"), str)
        and bool(req_params["protocolVersion"].strip())
        and _canonical_json(init_req) is not None
    )
    if not (req_ok and expected_ver is not None and mcp_ok):
        return has_axes, separated, expected_ver, None, None, "invalid_fixture_request"
    assert isinstance(raw_mcp, dict) and isinstance(init_req, dict)
    return has_axes, separated, expected_ver, raw_mcp, init_req, None


def _check_one_handshake(
    env: dict[str, str], path: Path,
) -> tuple[bool, dict[str, Any]]:
    if not path.is_file():
        return False, {"present": False}
    try:
        data = isolation.loads_strict_json(path.read_text(encoding="utf-8"))
    except (
        OSError, UnicodeDecodeError, json.JSONDecodeError,
        isolation.DuplicateJsonKeyError,
    ):
        return False, {
            "present": True,
            "expected_protocol_version": None,
            "negotiated_protocol_version": None,
            "negotiated_capabilities": None,
            "handshake_ok": False,
            "capabilities_ok": False,
            "wire_error": "invalid_json",
            "has_all_four_axes": False,
            "eligibility_separated": False,
        }
    has_axes, separated, expected_ver, mcp_caps, init_req, fix_err = (
        _validate_handshake_fixture(data)
    )
    negotiated_ver: str | None = None
    negotiated_caps: dict[str, Any] | None = None
    wire_ok = False
    caps_ok = False
    wire_err = fix_err
    if fix_err is None and expected_ver is not None and mcp_caps and init_req:
        init_resp, probes, probe_err = probe_handshake_wire(env, init_req)
        if probe_err is not None or init_resp is None:
            wire_err = probe_err or "no_matching_initialize_response"
        else:
            wire_ok, caps_ok, negotiated_ver, negotiated_caps, wire_err = (
                validate_handshake_wire_result(
                    init_resp,
                    expected_ver=expected_ver,
                    mcp_caps=mcp_caps,
                    surface_probes=probes,
                )
            )
    detail = {
        "expected_protocol_version": expected_ver,
        "negotiated_protocol_version": negotiated_ver,
        "negotiated_capabilities": negotiated_caps,
        "handshake_ok": wire_ok,
        "capabilities_ok": caps_ok,
        "wire_error": wire_err,
        "has_all_four_axes": has_axes,
        "eligibility_separated": separated,
    }
    return bool(has_axes and separated and wire_ok and caps_ok), detail


def check_handshakes(
    repo_root: Path,
    fixtures_dir: Path,
    *,
    vault_env_fn: Callable[[Path, Path, Path], dict[str, str]],
) -> tuple[bool, dict[str, Any]]:
    """Verify both handshake fixtures on-schema and against the live stdio broker."""
    names = ("handshake_claude_desktop.json", "handshake_generic_stdio.json")
    details: dict[str, Any] = {}
    ok = True
    with tempfile.TemporaryDirectory(prefix="brain-mcp-hs-") as tmp:
        vault = Path(tmp) / "vault"
        (vault / "brain").mkdir(parents=True)
        (vault / "raw").mkdir(parents=True)
        env = vault_env_fn(repo_root, vault, Path(tmp) / "idx")
        for name in names:
            item_ok, detail = _check_one_handshake(env, fixtures_dir / name)
            details[name] = detail
            if not item_ok:
                ok = False
    return ok, details
