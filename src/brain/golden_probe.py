"""Golden-set regression probes over the `brain` CLI (WD-02).

GENERIC runner: the probes (queries + expected anchors) live in a per-vault
probes file OUTSIDE this repo — this module never embeds vault content and
takes the probes-file path as its one required argument. It shells out to
the installed `brain` CLI with ``--json`` and imports NOTHING from the
engine, so what it measures is exactly the gated surface an agent sees
(egress filter included).

Four probe classes, one per measured historical failure mode:

  decision_state  ``brain dossier`` must surface the decided claim in the
                  DECISION layer (catches egress starvation, decision-layer
                  crowding, uncaptured decisions).
  currency        the expected note's version-chain HEAD must be latest
                  (catches version-anchoring / recency poisoning).
  freshness       a note updated in the last N days must be reachable
                  through the gated read surface (catches sweep/ingest
                  death).
  tension         a decision with a known newer source must carry the
                  ``tensions`` flag (catches the proposal-promotion class).

Anchoring is by STABLE ANCHOR, not literal HEAD id: the self-organizing
folds (VER-01/PAR-01/supersede) legitimately retire ids, so when an anchor
id has been superseded the runner FOLLOWS the version chain to the current
HEAD instead of firing a false alarm; a decision can also be anchored on
its CLAIM text (``claim_any`` substrings) — when both are given and the
anchor id is gone, the runner falls through to the claim match before
declaring anything invalid. A MISSING anchor with no claim fallback is
probe-INVALID (loud) — never a silent pass — and deterministic invalidity
is distinguished from transient CLI failure so a scheduler retries only
the transient class.

Scoring: weighted mean over the VALID probes -> one 0-1 number; every
probe also emits pass/fail + a reason string. Weights are validated at
load (finite, non-negative) — a bad weight is config-invalid, never
scored; an all-zero weight total is unscoreable config, not a regression.

Exit codes (the s07 maintain-fold interface — disposition precedence
action_required > regression > transient > ok: a deterministic config
problem outranks everything; a real regression on the RESOLVED probes is
never masked by an unrelated transient sibling; transient backs off only
when nothing worse is known):

  0  ok               score >= threshold, nothing invalid or transient
  1  regression       resolved-probe score < threshold — a real retrieval
                      regression (fires even if a sibling probe is transient)
  2  action_required  deterministic config problem (malformed probes file,
                      missing/renamed anchor id, non-numeric/negative
                      weight or field, zero weight total, supersession
                      cycle/runaway): fix the probes file / vault; do NOT
                      retry before the next scheduled run
  3  transient        the brain CLI itself failed / emitted non-JSON —
                      bounded backoff is appropriate

The emitted JSON ALWAYS carries the same ``disposition``/``exit_code`` the
process exits with — no path crashes to a bare traceback/exit 1.

Usage:
  brain-golden-probe <probes.json> [--vault DIR] [--brain-cmd CMD]
                     [--threshold F] [--max-tier TIER] [-k N] [--timeout S]
  python -m brain.golden_probe <probes.json> ...
"""
from __future__ import annotations

import argparse
import importlib
import json
import shlex
import subprocess
import sys
from typing import Any, Callable, Optional

Call = Callable[[list], tuple]  # (args) -> (returncode, stdout)

_golden_probe_chain = importlib.import_module("brain.golden.probe_chain")
EXIT_OK = _golden_probe_chain.EXIT_OK
EXIT_REGRESSION = _golden_probe_chain.EXIT_REGRESSION
EXIT_ACTION_REQUIRED = _golden_probe_chain.EXIT_ACTION_REQUIRED
EXIT_TRANSIENT = _golden_probe_chain.EXIT_TRANSIENT
MAX_CHAIN_HOPS = _golden_probe_chain.MAX_CHAIN_HOPS
VALID_TIERS = _golden_probe_chain.VALID_TIERS
PROBE_CLASSES = _golden_probe_chain.PROBE_CLASSES
_REQUIRED_KEYS = _golden_probe_chain._REQUIRED_KEYS
ProbeFail = _golden_probe_chain.ProbeFail
ProbeInvalid = _golden_probe_chain.ProbeInvalid
ProbeTransient = _golden_probe_chain.ProbeTransient
_cli_json = _golden_probe_chain._cli_json
_coerce_num = _golden_probe_chain._coerce_num
_tier_args = _golden_probe_chain._tier_args
_clean_link = _golden_probe_chain._clean_link
_get_note = _golden_probe_chain._get_note
_chain_head = _golden_probe_chain._chain_head


# ---------------------------------------------------------------------------
# CLI plumbing
# ---------------------------------------------------------------------------
def make_subprocess_call(brain_cmd: str, vault: Optional[str],
                         timeout: float) -> Call:
    """Production ``call``: run the installed brain CLI, capture stdout only
    (warnings go to stderr). Resolved from PATH / an explicit --brain-cmd —
    never repo-relative, so a launchd run with no repo CWD works."""
    base = shlex.split(brain_cmd)
    if vault:
        base += ["--vault", vault]

    def call(args: list) -> tuple:
        proc = subprocess.run(  # noqa: S603 — operator-supplied command
            base + list(args), capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout

    return call


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="brain-golden-probe",
        description="Golden-set retrieval regression probes over the brain "
                    "CLI (see module docstring for the exit-code contract).")
    parser.add_argument("probes_file", help="path to the per-vault probes "
                        "JSON (lives with the vault, NOT in this repo)")
    parser.add_argument("--vault", default=None,
                        help="vault dir (passed to `brain --vault`)")
    parser.add_argument("--brain-cmd", default="brain",
                        help="brain CLI command (default: `brain` from PATH; "
                             "e.g. `python -m brain.cli`)")
    # Numeric flags are parsed as STRINGS then guarded-coerced below, NOT via
    # argparse `type=float/int` — a bad value there raises argparse's own usage
    # error to stderr with NO JSON on stdout, breaking the "JSON always carries
    # the disposition" contract for a CLI config typo (review finding [542]).
    parser.add_argument("--threshold", default=None,
                        help="override the probes-file threshold (0, 1]")
    parser.add_argument("--max-tier", default=None,
                        help="pass an explicit egress cap through to every "
                             "read (default: none — measure the real default)")
    parser.add_argument("-k", default="12", help="dossier depth")
    parser.add_argument("--timeout", default="120", help="per-CLI-call timeout, seconds")
    args = parser.parse_args(argv)

    # Validate ALL CLI config to a JSON action_required (NOT argparse's own
    # exit-2 usage error, which prints no JSON). An unknown --max-tier would
    # make every `brain` call fail argparse and be misread as a retryable
    # transient (finding [487]); the numeric flags are range/type-checked here
    # via the same guarded coercion the probes file uses (findings [400]/[542]).
    def _emit_cli_error(detail: str) -> int:
        print(json.dumps({
            "error": "invalid_config", "detail": detail,
            "disposition": "action_required", "score": None,
            "exit_code": EXIT_ACTION_REQUIRED, "probes_file": args.probes_file,
        }, indent=2))
        return EXIT_ACTION_REQUIRED

    if args.max_tier is not None and args.max_tier not in VALID_TIERS:
        return _emit_cli_error(
            f"--max-tier {args.max_tier!r} is not one of {list(VALID_TIERS)}")
    try:
        threshold = (None if args.threshold is None else _coerce_num(
            args.threshold, "--threshold", minimum=0.0, exclusive_min=True, maximum=1.0))
        k = _coerce_num(args.k, "-k", integer=True, minimum=1)
        timeout = _coerce_num(args.timeout, "--timeout", minimum=0.0, exclusive_min=True)
    except ProbeInvalid as exc:
        return _emit_cli_error(str(exc))

    try:
        with open(args.probes_file, "r", encoding="utf-8") as fh:
            spec = json.load(fh)
        if not isinstance(spec, dict):
            raise ValueError("top level is not an object")
    except Exception as exc:  # missing file / bad JSON: deterministic config  # noqa: BLE001 — prints an invalid_probes_file JSON verdict and exits action_required
        print(json.dumps({
            "error": "invalid_probes_file",
            "detail": f"{args.probes_file}: {exc}",
            "disposition": "action_required", "score": None,
            "exit_code": EXIT_ACTION_REQUIRED,
        }, indent=2))
        return EXIT_ACTION_REQUIRED

    call = make_subprocess_call(args.brain_cmd, args.vault, timeout)
    doc: dict[str, Any]
    try:
        doc = run_probes(spec, call, threshold=threshold, k=k,
                         max_tier=args.max_tier)
    except Exception as exc:  # noqa: BLE001 — prints a JSON disposition (action_required or transient) instead of a traceback
        # Contract: NO path exits with a bare traceback/exit 1. Anything
        # that escapes run_probes still emits a JSON disposition — a
        # deterministic config error is action_required (2), everything
        # unexpected is transient (3): the run never got a deterministic
        # answer, so bounded backoff is the honest disposition.
        if isinstance(exc, ProbeInvalid):
            disposition, code = "action_required", EXIT_ACTION_REQUIRED
        else:
            disposition, code = "transient", EXIT_TRANSIENT
        doc = {
            "error": "unexpected_error",
            "detail": f"{type(exc).__name__}: {exc}",
            "disposition": disposition, "score": None,
            "exit_code": code,
        }
    doc["probes_file"] = args.probes_file
    print(json.dumps(doc, indent=2))
    return int(doc["exit_code"])


_golden_probe_cases = importlib.import_module("brain.golden.probe_cases")

_claims_of = _golden_probe_cases._claims_of
_probe_decision_state = _golden_probe_cases._probe_decision_state
_probe_currency = _golden_probe_cases._probe_currency
_probe_freshness = _golden_probe_cases._probe_freshness
_probe_tension = _golden_probe_cases._probe_tension
_PROBE_FNS = _golden_probe_cases._PROBE_FNS
_validate_probe = _golden_probe_cases._validate_probe
run_probes = _golden_probe_cases.run_probes


if __name__ == "__main__":  # python -m brain.golden_probe
    sys.exit(main())
