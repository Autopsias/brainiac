"""Golden-probe vocabulary, CLI JSON parsing and supersession-chain walking.

Stdlib only, like the runner: no engine imports.
"""
from __future__ import annotations

import json
import math
from collections.abc import Callable
from typing import Any, Optional

Call = Callable[[list], tuple]  # (args) -> (returncode, stdout)

EXIT_OK, EXIT_REGRESSION, EXIT_ACTION_REQUIRED, EXIT_TRANSIENT = 0, 1, 2, 3
# The cycle check (`cur in seen`) is the real guard against a corrupt chain;
# this is only a safety net against a pathological NON-cyclic linear chain.
# 100 is well above any realistic supersession-family depth (a note the nightly
# folds revise a few times a year takes ~decades to approach it — finding [204]:
# a low ceiling of 10 false-alarmed a long, correctly-evolving family) while
# still bounding a runaway walk to ~100 sequential `get`s, not ~1000 (finding
# [228]: each hop is a subprocess round-trip).
MAX_CHAIN_HOPS = 100
# The fixed egress-tier vocabulary (hardcoded because this runner is
# deliberately stdlib-only / engine-decoupled). Kept in sync with
# classification.TIERS by hand — an unknown --max-tier is a config error, not a
# retryable transient (review finding [487]).
VALID_TIERS = ("Public", "Internal", "Confidential", "Restricted", "MNPI")

PROBE_CLASSES = ("decision_state", "currency", "freshness", "tension")
_REQUIRED_KEYS = {
    "decision_state": ("query",),
    "currency": ("anchor_id",),
    "freshness": ("max_age_days",),
    "tension": ("query", "anchor_id"),
}


class ProbeFail(Exception):
    """The probe ran deterministically and the expectation did NOT hold."""


class ProbeInvalid(Exception):
    """Deterministic CONFIG failure (missing anchor id, malformed probe) —
    action_required, never a silent pass, never retried before next run.

    ``kind`` distinguishes a RETIRED/renamed anchor id (``"missing_anchor"`` —
    legitimate vault evolution the stable-anchor claim fallback recovers from)
    from real chain CORRUPTION (``"chain_corrupt"`` — a cycle/runaway that must
    NOT be papered over by the claim fallback; review finding [245])."""

    def __init__(self, msg: str, *, kind: str = "config"):
        super().__init__(msg)
        self.kind = kind


class ProbeTransient(Exception):
    """The brain CLI itself failed (crash / timeout / non-JSON output)."""


def _cli_json(call: Call, args: list) -> tuple:
    """One brain CLI invocation -> (rc, parsed-JSON). Any crash or
    unparseable output is TRANSIENT (retryable), by definition: the probe
    never got a deterministic answer."""
    try:
        rc, out = call(args)
    except Exception as exc:  # timeout, OSError, missing binary  # noqa: BLE001 — re-raises any failure of the injected CLI call as ProbeTransient
        raise ProbeTransient(f"brain CLI failed to run ({args[0]}): {exc}")
    if not out.strip():
        # A `--json` command ALWAYS emits a JSON object; empty stdout is a CLI
        # malfunction, not a valid empty payload (review finding [152]: a
        # rc=0 empty response was read as `{}` and treated as a real note).
        raise ProbeTransient(f"empty output from `brain {args[0]}` (rc={rc})")
    try:
        payload = json.loads(out)
    except ValueError:
        raise ProbeTransient(
            f"non-JSON output from `brain {args[0]}` (rc={rc})")
    return rc, payload


def _coerce_num(value: Any, field: str, *, integer: bool = False,
                minimum: Optional[float] = None, maximum: Optional[float] = None,
                exclusive_min: bool = False) -> Any:
    """Guarded numeric parse. A non-numeric / non-finite / out-of-range
    value in the probes file is a deterministic CONFIG error (ProbeInvalid
    -> action_required/exit 2) — never an uncaught crash, never scored."""
    if isinstance(value, bool):
        raise ProbeInvalid(f"{field} must be a number, got {value!r}")
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ProbeInvalid(f"{field} must be a number, got {value!r}")
    if not math.isfinite(num):
        raise ProbeInvalid(f"{field} must be finite, got {value!r}")
    if minimum is not None and (num <= minimum if exclusive_min else num < minimum):
        rel = ">" if exclusive_min else ">="
        raise ProbeInvalid(f"{field} must be {rel} {minimum}, got {value!r}")
    if maximum is not None and num > maximum:
        raise ProbeInvalid(f"{field} must be <= {maximum}, got {value!r}")
    return int(num) if integer else num


def _tier_args(max_tier: Optional[str]) -> list:
    # Deliberately EMPTY by default: the probes must measure the surface an
    # agent actually gets (default egress cap included) — pinning a tier
    # would hide a regressed default cap (the round-1 starvation class).
    return ["--max-tier", max_tier] if max_tier else []


def _clean_link(raw: Any) -> str:
    """Normalize a supersession pointer: '[[id|display]]' / 'id.md' -> 'id'."""
    s = str(raw or "").strip().strip('"').strip("'")
    if s.startswith("[[") and s.endswith("]]"):
        s = s[2:-2]
    s = s.split("|", 1)[0].strip()
    if s.endswith(".md"):
        s = s[:-3]
    return s


def _get_note(call: Call, note_id: str, max_tier: Optional[str]) -> tuple:
    """-> (status, note) with status in ok|missing (withheld reads as missing)."""
    rc, payload = _cli_json(
        call, ["get", note_id, "--json"] + _tier_args(max_tier))
    if rc == 0:
        return "ok", payload
    if rc == 1 and payload.get("error") == "not_found":
        # Since 2026-09-01 a note withheld above the caller's ceiling answers
        # EXACTLY like an absent one (no existence oracle), so "missing" here
        # also covers "withheld" — the message at the call site says so.
        return "missing", None
    raise ProbeTransient(f"`brain get {note_id}` returned rc={rc}")


def _chain_head(call: Call, anchor_id: str,
                max_tier: Optional[str]) -> tuple:
    """Follow the supersession chain from ``anchor_id`` to its HEAD.

    A superseded anchor is CORRECT vault evolution (the folds retire ids
    nightly) — follow it, don't alarm. A missing ANCHOR is config-invalid;
    a broken link mid-chain or a withheld note is a real integrity FAIL; a
    cycle / runaway chain is deterministic and unevaluable -> invalid
    (action_required), never a retry.
    -> (head_id, head_note, hops)
    """
    seen: list = []
    cur = anchor_id
    # Bound = MAX_CHAIN_HOPS *links* (MAX_CHAIN_HOPS + 1 notes): the HEAD
    # of a legitimately MAX-hop family is always inspected; only a chain
    # STILL carrying superseded_by past the bound is a runaway.
    while len(seen) <= MAX_CHAIN_HOPS:
        if cur in seen:
            raise ProbeInvalid(
                f"supersession CYCLE at {cur} (chain: {seen}) — fix the "
                f"chain (or the probes file anchor) before re-running",
                kind="chain_corrupt")
        seen.append(cur)
        status, note = _get_note(call, cur, max_tier)
        if status == "missing":
            if cur == anchor_id:
                raise ProbeInvalid(
                    f"anchor id not in index, or withheld above the probe's "
                    f"ceiling: {anchor_id} — update the probes file "
                    f"(renamed/removed note?) or re-check the default --max-tier",
                    kind="missing_anchor")
            raise ProbeFail(
                f"broken supersession chain: {seen[-2]} -> {cur} "
                f"(missing, or withheld above the probe's ceiling)")
        nxt = _clean_link(note.get("superseded_by"))
        if not nxt:
            return cur, note, len(seen) - 1
        cur = nxt
    raise ProbeInvalid(
        f"supersession chain from {anchor_id} still carries superseded_by "
        f"after {MAX_CHAIN_HOPS} hops — cycle/runaway; fix the chain",
        kind="chain_corrupt")
