"""Classification tiers + the deny-by-default egress filter (CORE-02).

This is the *egress-decision mechanism*, NOT containment. It only decides what
the cooperative `brain` CLI is willing to print to stdout. Any file-capable
harness can read the Markdown directly and bypass it entirely — that is why real
containment of sensitive tiers is **workspace projection** (see
``brain.runtime.projection``) plus the host/VM trust split, not this filter. The
consensus-hardening tests (tests/test_direct_file_read.py) prove this distinction.

Tiers, low -> high sensitivity:
    Public < Internal < Confidential < Restricted < MNPI

Default-deny (load-bearing): a note whose ``classification`` is missing, empty,
or unrecognised is treated as MNPI (rank 4, most restrictive) at every surfacing
boundary — fail-closed, never fail-open.
"""
from __future__ import annotations

import contextlib
import os
import sys
from dataclasses import dataclass
from typing import Iterable, Sequence

TIERS: tuple[str, ...] = ("Public", "Internal", "Confidential", "Restricted", "MNPI")
RANK: dict[str, int] = {t: i for i, t in enumerate(TIERS)}

# The tier an unlabelled / unrecognised note is treated as (most restrictive).
DEFAULT_DENY_TIER = "MNPI"

# Default egress cap on the TRUSTED HOST: the full vault (owner decision,
# 2026-07-10 — the old Internal default starved every real query: a curated
# vault keeps its load-bearing notes at Confidential/Restricted, so the host
# surface answered from stale low-tier scraps while competitors read
# everything). $BRAIN_DEFAULT_MAX_TIER narrows it back (e.g. "Internal") for
# deployments that want the conservative gate. The untrusted VM leg does NOT inherit this:
# role=vm resolves to VM_DEFAULT_MAX_TIER below (the trifecta break lives at
# the role boundary, not on the owner's own host).
# Set but unrecognised is not unset: the only reason to set it is to NARROW the
# gate, so a misspelled value gives the low level and says so, never the full
# vault (the rule of ``mcp_tools._verbs._egress_ceiling_tier``).
HOST_DEFAULT_ENV = "BRAIN_DEFAULT_MAX_TIER"

# Conservative default for the untrusted read+draft leg (role=vm): surface
# Public + Internal only. A caller may narrow this with --max-tier but cannot
# raise it past the operator-owned VM_EGRESS_CEILING_ENV below.
VM_DEFAULT_MAX_TIER = "Internal"


def tier_in_any_case(raw: str) -> str | None:
    """The level that the owner wrote in a setting: "public" means Public."""
    return next((tier for tier in TIERS if tier.lower() == raw.strip().lower()), None)


def _host_default_tier() -> str:
    raw = os.environ.get(HOST_DEFAULT_ENV, "").strip()
    if not raw:
        return TIERS[-1]
    if tier := tier_in_any_case(raw):
        return tier
    if sys.stderr is not None:  # print(file=None) would write into the JSON on stdout
        with contextlib.suppress(OSError):
            print(f"brain: {HOST_DEFAULT_ENV} holds no known level ({', '.join(TIERS)}). "
                  f"Until it is corrected, the default level is {VM_DEFAULT_MAX_TIER}.", file=sys.stderr)
    return VM_DEFAULT_MAX_TIER


DEFAULT_MAX_TIER = _host_default_tier()

# Default egress cap for the HOST MCP transport (owner ruling 2026-08-17).
# It is the SAME full vault the host CLI resolves, and for the same reason —
# extended to MCP because the 2026-07-10 ruling fixed only the CLI while
# `brain-mcp` kept borrowing VM_DEFAULT_MAX_TIER above. That was measured
# starvation, not caution: a curated vault keeps its load-bearing notes at
# Confidential/Restricted, so Claude Desktop and Cowork's MCP-on-host path
# answered from Public+Internal scraps and the vault could not work as a
# second brain. `brain-mcp` runs ON THE HOST, as the owner, over the owner's
# own single-owner vault — the same trust context as the CLI, so the same
# default. A deployment that wants the conservative cap sets
# $BRAIN_MAX_EGRESS_TIER; the trifecta break is unchanged and still lives at
# the role=vm boundary below, never on the owner's own host.
HOST_MCP_DEFAULT_MAX_TIER = DEFAULT_MAX_TIER

# Hard server-side ceiling for the untrusted VM leg (codex 2026-07-19). On
# role=vm, --max-tier is a caller-controlled argument the LLM can set itself;
# without a clamp the egress-starvation hint ("re-run with --max-tier
# Restricted") turns the intended HUMAN-gated elevation into an instruction the
# model follows autonomously. This is the CLI analogue of the MCP adapter's
# BRAIN_MAX_EGRESS_TIER: a VM caller can never exceed this ceiling regardless of
# what it types. The ceiling a VM leg actually enforces is the HOST-SIGNED one
# (vm_ceiling.resolved_ceiling — VULN-3386); this env resolver is HOST-role
# configuration only, because inside a VM session the environment is
# attacker-settable (external pentest 2026-08 raised a cap by exporting it).
# An unrecognised value falls back to VM_DEFAULT_MAX_TIER.
VM_EGRESS_CEILING_ENV = "BRAIN_VM_MAX_EGRESS_TIER"


def vm_egress_ceiling() -> str:
    """HOST-role resolver for $BRAIN_VM_MAX_EGRESS_TIER. Never a VM ceiling:
    the role=vm clamp goes through vm_ceiling.resolved_ceiling (signed file,
    pinned anchor), which ignores this variable entirely."""
    val = os.environ.get(VM_EGRESS_CEILING_ENV, "").strip()
    return val if val in RANK else VM_DEFAULT_MAX_TIER


def clamp_to(requested: str, ceiling: str) -> str:
    """Return the lower (less-sensitive) of two tiers by rank — a caller can
    never widen egress past the ceiling, only narrow within it."""
    req = requested if requested in RANK else DEFAULT_DENY_TIER
    ceil = ceiling if ceiling in RANK else VM_DEFAULT_MAX_TIER
    return req if RANK[req] <= RANK[ceil] else ceil


def normalize(value: object) -> str:
    """Map a raw frontmatter value to a recognised tier, default-deny on miss."""
    if isinstance(value, str) and value.strip() in RANK:
        return value.strip()
    return DEFAULT_DENY_TIER


def rank(value: object) -> int:
    """Effective sensitivity rank, default-deny (unlabelled -> MNPI rank)."""
    return RANK[normalize(value)]


def is_default_denied(value: object) -> bool:
    """True iff the raw value would be coerced to the default-deny tier."""
    return not (isinstance(value, str) and value.strip() in RANK)


# Lowercased tier -> canonical, for detecting casing mistakes (F-04).
_CANON_BY_LOWER: dict[str, str] = {t.lower(): t for t in TIERS}


def casing_mismatch(value: object) -> str | None:
    """If ``value`` is a KNOWN tier in the wrong case (e.g. 'internal'), return
    its canonical form; else None.

    DESIGN DECISION (F-04): the filter keeps STRICT matching — a non-canonical
    value is default-denied (fail-closed), never silently up-ranked (which would
    be fail-OPEN). But a wrong-case known tier is almost always an authoring slip
    that would make the note invisible forever, so we surface it as a diagnostic
    here (and in redaction_report) instead of letting it vanish silently. The
    fix-at-source is tools/validate.py, which flags non-canonical casing.
    """
    if isinstance(value, str):
        v = value.strip()
        if v not in RANK and v.lower() in _CANON_BY_LOWER:
            return _CANON_BY_LOWER[v.lower()]
    return None


@dataclass(frozen=True)
class ClassificationFilter:
    """Deny-by-default egress filter applied as the FINAL stage before stdout.

    A note is surfaceable iff its effective rank <= the caller's max-tier rank.
    Unlabelled/unrecognised -> MNPI -> only surfaceable when max_tier is MNPI
    (the explicit human-gated path).
    """

    max_tier: str = DEFAULT_MAX_TIER

    def __post_init__(self) -> None:
        if self.max_tier not in RANK:
            raise ValueError(
                f"unknown max_tier {self.max_tier!r}; expected one of {TIERS}"
            )

    @property
    def max_rank(self) -> int:
        return RANK[self.max_tier]

    def allows(self, classification: object) -> bool:
        return rank(classification) <= self.max_rank

    def filter(self, items: Iterable[dict], key: str = "classification") -> list[dict]:
        """Drop any item whose classification exceeds the cap. Pure; no mutation."""
        return [it for it in items if self.allows(it.get(key))]

    def redaction_report(self, items: Sequence[dict], key: str = "classification") -> dict:
        """How many items were withheld and why (for an honest CLI footer)."""
        denied = [it for it in items if not self.allows(it.get(key))]
        default_denied = sum(1 for it in denied if is_default_denied(it.get(key)))
        # Surface wrong-case known tiers (F-04) so they don't vanish silently.
        casing = sorted({
            f"{it.get(key)!r}->{c}"
            for it in items
            if (c := casing_mismatch(it.get(key))) is not None
        })
        report = {
            "total": len(items),
            "surfaced": len(items) - len(denied),
            "withheld": len(denied),
            "withheld_unlabelled_default_deny": default_denied,
            "max_tier": self.max_tier,
        }
        if casing:
            report["casing_mismatch_warnings"] = casing
        return report
