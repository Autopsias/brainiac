"""Output and egress helpers shared by ``brain.cli`` and the command groups.

A leaf below both, so no command group imports the ``brain.cli`` facade back.
``_SUPPRESS_ELEVATION_HINT`` is owned HERE: ``cli._main`` writes it, every reader
reads this module's global.
"""
from __future__ import annotations

import json
import re
import sys
from typing import Any

from .. import classification as cls
from .. import egress
from ._render import (  # noqa: F401  (the command groups reach these via this module)
    _capture_rerank_metadata as _capture_rerank_metadata,
    _concealment_notice as _concealment_notice,
    _egress_footer as _egress_footer,
    _header_line as _header_line,
    _own_mark as _own_mark,
    _render_diagnose as _render_diagnose,
    _render_explain_hit as _render_explain_hit,
    _render_variant_block as _render_variant_block,
    _variant_block as _variant_block,
)


def _json_default(o: Any) -> Any:
    """Coerce non-JSON-native values to native types for ``json.dump``.

    The dense-retrieval path (``OnnxEmbedder``/near-dup scoring) hands back
    ``numpy`` scalars/arrays despite the ``list[list[float]]`` type contract, and
    stdlib ``json`` cannot serialise ``numpy.float32`` etc. — that crashed
    ``brain integrity --json`` (and would crash ANY ``--json`` subcommand) on the
    first real hit (S11-BUG-01). Duck-typed so no hard ``numpy`` import is needed:
    numpy scalars expose ``.item()`` (→ a native Python scalar), arrays expose
    ``.tolist()``. Sets/tuples degrade to lists. Anything else falls through to
    ``str`` rather than re-raising, so emission never crashes on an odd type."""
    item = getattr(o, "item", None)
    if callable(item):
        try:
            return o.item()
        except (ValueError, TypeError):
            pass
    tolist = getattr(o, "tolist", None)
    if callable(tolist):
        try:
            return o.tolist()
        except (ValueError, TypeError):
            pass
    if isinstance(o, (set, frozenset, tuple)):
        return list(o)
    return str(o)


# Untrusted note text must reach a terminal as text, never as ESC/OSC/C1 sequences
# (F100): C0 except \t \n and CRLF's CR, DEL and C1 print as a visible ``\xNN``.
_TERMINAL_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]|\r(?!\n)")


def _emit(obj: Any, as_json: bool, human: str | None = None) -> None:
    if as_json:
        text = json.dumps(obj, ensure_ascii=False, indent=2, default=_json_default) + "\n"
    else:
        human = human if human is not None else str(obj)
        text = _TERMINAL_CONTROL.sub(lambda m: f"\\x{ord(m[0]):02x}", human) + "\n"
    # Gated content is HELD until its SEC-06 record is written; everything else
    # streams as before. See brain.cli_cmds._read_record for why.
    from . import _read_record as _crr

    if not _crr.hold(text):
        sys.stdout.write(text)


def _excluded_note(res: dict[str, Any]) -> str:
    """INT-03: name the machine-output files this build left OUT of the index.
    Silence is what let an unvalidated tree sit in retrieval unnoticed."""
    n = res.get("excluded_machine_output") or 0
    unsafe = res.get("excluded_unsafe_note") or 0
    out = ""
    if n:
        from ..notes import MACHINE_OUTPUT_DIRS

        out = (
            f"; excluded {n} machine-output file(s) "
            f"({'/'.join(MACHINE_OUTPUT_DIRS)}, not knowledge — never indexed)"
        )
    if unsafe:
        out += f"; refused {unsafe} unsafe note(s) (not a regular file, or a link leaving the vault)"
    return out


# Set True by cli._main() on role=vm: the untrusted leg must not be told to
# "re-run with --max-tier Restricted" — that hint is the self-elevation nudge
# codex flagged, and the VM ceiling clamp makes the instruction a no-op anyway.
_SUPPRESS_ELEVATION_HINT: bool = False


def _filter_dicts(
    items: list[dict], max_tier: str, key: str = "classification"
) -> tuple[list[dict], dict]:
    # THE single egress chokepoint — every content-returning subcommand routes
    # through egress.apply_gate so a new content path cannot silently bypass the
    # deny-by-default gate (SEC-01, r2-codex). The MCP adapter shares it too.
    # ``key`` names the field holding the tier, for the one surface whose rows
    # are not notes: the deliverables census, whose EFFECTIVE tier is the higher
    # of the note's and its anchored raw payload's, and so cannot be the note's
    # own ``classification``. It is a different field name, never a second gate.
    surfaced, report = egress.apply_gate(items, max_tier, key=key)
    # Actionable-elevation nudge (RET-08): a starved result at the default
    # Internal cap reads to the agent as "the vault is empty" and drives it to
    # web search — leaking internal topics outward. Say WHY it's thin and HOW to
    # elevate, in the report dict so it surfaces in BOTH --json (agent-facing)
    # and the text footer. The tier stays the human gate; this only signposts it.
    if (
        report.get("withheld", 0) > 0
        and max_tier != cls.TIERS[-1]
        and not _SUPPRESS_ELEVATION_HINT
    ):
        report["hint"] = (
            f"{report['withheld']} note(s) withheld above the {max_tier} cap — "
            f"re-run with --max-tier Restricted (or MNPI for the most sensitive) "
            f"to include them, rather than treating the vault as empty."
        )
    return surfaced, report


def _freshness_block(core: Any, surfaced: list[dict], max_tier: str) -> dict | None:
    """RET-09: the "the vault continues past your hits" signal. Computed from
    the surfaced hits' valid-time dates; None when no hit carries a date (a
    hitless or dateless result has nothing to compare against). The hint only
    renders when newer material actually exists — an agent answering a
    "latest/current" question must probe past its hits before declaring the
    answer current (this is the exact failure of the 2026-07 G&P benchmark:
    a coherent-but-stale curated answer with newer sources sitting in raw/)."""
    dates = [h.get("date", "") for h in surfaced if h.get("date")]
    if not dates:
        return None
    try:
        fresh = core.source_freshness(max(dates), max_tier)
    except Exception:  # noqa: BLE001 — a freshness probe must never break search
        return None
    if fresh.get("newer_count", 0) > 0:
        fresh["hint"] = (
            f"{fresh['newer_count']} note(s)/source(s) carry dates newer than your "
            f"newest hit ({fresh['newest_hit_date']}; vault newest "
            f"{fresh['vault_newest']}). For 'latest/current' questions, probe past "
            f"these hits (brain recent, bases-query --latest-only, or a narrower "
            f"search) before treating this result as the current state."
        )
    return fresh
