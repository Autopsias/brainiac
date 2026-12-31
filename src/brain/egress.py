"""The single egress chokepoint (SEC-01).

Every content-returning surface — the CLI subcommands and the optional MCP
adapter — funnels its results through ONE helper here before stdout, so the
deny-by-default classification gate cannot be silently bypassed by a *new*
subcommand that forgets to filter. This is the "force all integration through the
gated boundary" leg of the SEC-01 hardening (r2-codex): a later
``graph-expand`` / ``bases-query`` path must not surface a tier a sibling path
already withholds.

This module is an egress *decision* mechanism, NOT containment — a file-capable
harness reads the Markdown directly and bypasses it entirely (proven by
tests/test_direct_file_read.py). Real containment of sensitive tiers is
workspace *projection* (brain.runtime.projection) + the host/VM trust split. Per the
vault's own C-3 doctrine, a CLI/prompt-layer filter is defence-in-depth, never
the gate. See docs/operations/egress-provider-posture.md.
"""
from __future__ import annotations

import contextvars as _contextvars
import weakref
from typing import Any, Iterable

from . import classification as cls

# CANONICAL enumeration of every content-returning subcommand (r2-codex).
# Egress/classification-gate test coverage MUST cover each of these — a content
# path that is not on this list and not gated is a posture gap. ``rerank`` is not
# a separate command: ``search --rerank`` re-orders the SAME hits, then the same
# gate fires (covered explicitly in the test).
CONTENT_RETURNING_SUBCOMMANDS: tuple[str, ...] = (
    "search",          # fused RRF BM25+dense
    "hybrid-search",   # alias of search
    "diagnose",        # per-target rank trace; target fields are gated separately
    "dossier",         # decision layer + sources + tensions via apply_gate + gate_dossier_tensions
    "grep",            # lexical scan
    "bases-query",     # structured frontmatter view
    "graph-expand",    # wikilink-BFS + PPR discovery candidates
    "get",             # one note by id
    "read",            # alias of get
    "recent",          # recently-updated list
    # CUT-03 maintenance rituals that surface note-id+classification listings
    # (curate's unclassified-notes lint, integrity's near-dup pairs, promote-
    # scan's raw/ candidates) route through the SAME egress.apply_gate
    # chokepoint as the read verbs above — brain-cli-gaps.md G1 explicitly
    # requires both members of a near-dup pair to be gated before surfacing.
    "curate", "integrity", "promote-scan",
    # DLV-01 deliverable census lists marked note ids + tiers via apply_gate.
    "shelf",
    # ADR-0003 Ruling 8: ingest reports carry promoted note ids + duplicates
    # routed through apply_gate before emission.
    "ingest", "ingest-transcript",
    # UX-02 summary surfaces (H-1) — brief/digest build their note list from
    # the SAME recent() feed as `recent` above, so they route through the
    # SAME apply_gate chokepoint before that list is assembled into the
    # brief/digest structure. See BrainCore.brief / BrainCore.digest.
    "brief", "digest",
    # GRF-01 (ADR-0003 Ruling 6/(a)) — graphify's INFERRED link candidates
    # name note ids the same way graph-expand's discovery candidates do;
    # gated the SAME way (both endpoints of a candidate pair must clear the
    # cap) before they reach the CLI output or a maintain hot-queue entry.
    "graphify",
    # INT-01: interview emits open questions with source excerpts (`context`)
    # and referenced note ids; gated through apply_gate before rendering.
    "interview",
)

# Host-broker / maintenance / status commands return operational status, counts,
# or write receipts rather than arbitrary vault note bodies — they are
# intentionally NOT gated by classification and so are NOT in the list above.
# Listed here for the audit so every registered command sits in an explicit
# disjoint partition.
NON_CONTENT_SUBCOMMANDS: tuple[str, ...] = (
    "draft-capture", "capture", "rebuild", "warmup", "sync", "snapshot",
    "restore-index", "status", "project", "authorize-original",
    "write", "verify-audit", "audit-key", "audit-pubkey", "vm-egress-tier",
    "anchor", "verify-anchor", "backup", "restore",
    "check", "health", "maintain", "sweep-workspace",
    "health-report", "graph-report",
    # TMP-02: two note ids + a status/audit summary — no note bodies returned.
    "supersede", "unsupersede",
    # SUI-02: per-client wiring status (diff/confirm/write report) — no note
    # bodies, no BrainCore construction at all. Host-only (refused at the
    # VM_ALLOWED gate in cli.py before this command ever dispatches).
    "connect",
    # Lifecycle, diagnostics, provisioning, hooks, outbound guard, update,
    # keystore status/migration, and host-only owner workflow/eval commands.
    "init", "doctor", "alerts", "check-egress", "exceptions",
    "install-hook", "mcp-config", "provision-request", "provision-drain",
    "provision-local", "keystore", "update", "eval",
    "inbox", "retro", "skill-guide",
)


def validate_subcommand_registry(
    registered: Iterable[str],
    content: Iterable[str] = CONTENT_RETURNING_SUBCOMMANDS,
    non_content: Iterable[str] = NON_CONTENT_SUBCOMMANDS,
) -> None:
    """Assert ``registered`` is the exact disjoint union of ``content`` and ``non_content``.

    Raises ``ValueError`` on any unclassified registered command, any overlap
    between the two lists, any duplicate inside a list, or any stale classified
    entry that is no longer registered.
    """
    content_list = list(content)
    non_content_list = list(non_content)
    content_dups = sorted({c for c in content_list if content_list.count(c) > 1})
    non_content_dups = sorted({c for c in non_content_list if non_content_list.count(c) > 1})
    if content_dups or non_content_dups:
        raise ValueError(
            f"duplicate subcommand entries: content={content_dups}, non_content={non_content_dups}"
        )
    content_set = set(content_list)
    non_content_set = set(non_content_list)
    overlap = sorted(content_set & non_content_set)
    if overlap:
        raise ValueError(f"subcommand classification overlap: {overlap}")
    registered_set = set(registered)
    classified = content_set | non_content_set
    unclassified = sorted(registered_set - classified)
    if unclassified:
        raise ValueError(f"unclassified registered subcommands: {unclassified}")
    extra = sorted(classified - registered_set)
    if extra:
        raise ValueError(f"classified subcommands not in COMMAND_GROUPS: {extra}")


def _apply_conflict_floors(items: list[dict], key: str) -> list[dict]:
    """Enforce host-controlled durable tier conflicts at the egress boundary.

    Runs BEFORE ``ClassificationFilter`` so a note whose durable conflict floor
    exceeds its indexed/stale classification is withheld from lower-tier readers
    immediately, even before a sync or rebuild completes. Fails closed if the
    host conflict store is unreadable or symlinked.
    """
    core = _drift_source() if _drift_source is not None else None
    vault = getattr(core, "vault", None)
    from . import config as _cfg

    if vault is None or not items or getattr(core, "role", _cfg.ROLE_HOST) != _cfg.ROLE_HOST:
        return items
    from .runtime.tier_conflicts import effective_conflict_policy, floor_for_note

    c_id, c_path, raw_floor = effective_conflict_policy(vault)
    if not c_id and not c_path and not raw_floor:
        return items
    vault_prefix = str(vault).rstrip("/") + "/"
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            out.append(item)
            continue
        nid = str(item.get("id") or "")
        rel = str(item.get("vault_path") or item.get("path") or "").replace("\\", "/")
        if rel.startswith(vault_prefix):
            rel = rel[len(vault_prefix):]
        rel = rel.lstrip("/")
        zone = str(item.get("zone") or "")
        floor = floor_for_note(nid, rel, zone, c_id, c_path, raw_floor)
        if floor and cls.rank(floor) > cls.rank(item.get(key)):
            item = dict(item)
            item[key] = floor
        out.append(item)
    return out


def apply_gate(
    items: Iterable[dict], max_tier: str = cls.DEFAULT_MAX_TIER,
    key: str = "classification",
) -> tuple[list[dict], dict]:
    """THE chokepoint: deny-by-default filter + honest redaction report.

    Returns ``(surfaced, egress_report)``. Used by the CLI for every
    content-returning subcommand and by the MCP adapter — one code path, no
    second egress surface to keep in sync.
    """
    items = _apply_conflict_floors(list(items), key=key)
    flt = cls.ClassificationFilter(max_tier=max_tier)
    surfaced = flt.filter(items, key=key)
    _mark_content_trust(surfaced)
    _mark_drift(surfaced)
    _mark_own_output(surfaced, key)
    report = flt.redaction_report(items, key=key)
    _tally(len(surfaced), int(report.get("withheld", 0) or 0))
    return surfaced, report


# --------------------------------------------------------------------------
# Read-volume tally (SEC-06). The chokepoint is the only place that knows HOW
# MUCH a command surfaced; the dispatch point is the only place that knows
# WHICH command and for whom. So the gate counts here and `brain.querylog.read_log`
# flushes once per invocation — which means a content verb written next year
# is covered the day it routes through apply_gate, exactly like the gate
# itself.
#
# A ContextVar, NOT a threading.local(). The MCP adapter serves calls
# concurrently, but its concurrency is ASYNCIO TASKS ON ONE THREAD: the
# low-level server does `tg.start_soon(self._handle_message, ...)` per incoming
# message (mcp 1.28.1, `mcp/server/lowlevel/server.py`). `threading.local()`
# gives ZERO isolation between coroutines on the same thread: two overlapping
# `tools/call` requests would share one tally, call B's reset zeroing call A's
# counts mid-flight, and whichever finished first consuming the merged counts
# while the other got `None` — a SEC-06 record reading `surfaced: 0` for a read
# that surfaced Restricted content.
#
# STATE IT IN THE RIGHT TENSE, because the difference decides what a later
# session may safely add: that corruption is LATENT TODAY, not observed. Every
# tool the seam registers is a sync `def`, and mcp 1.28.1 runs a sync body
# inline on the loop (`fastmcp/utilities/func_metadata.py:96`, `return
# fn(**arguments_parsed_dict)` — the `await` is line 94, the async branch), so
# there is no yield point anywhere between `mediate.__enter__` and
# `mediate.__exit__` and two tasks cannot interleave inside it. Measured
# 2026-08-28: with `threading.local()` restored, two REAL concurrent
# `call_tool` coroutines still recorded correctly. The first `async def` seam
# tool — or the first one offloaded to a thread — is what activates the hazard.
# The storage is fixed NOW rather than then because that later session will not
# be looking here, and because a ContextVar is per-TASK under asyncio/anyio
# (each task runs in its own copied Context) AND per-thread (a new thread starts
# from an empty Context), so it is strictly stronger than what it replaces at no
# cost. Written prospectively by closed-stacks S02 after adversarial review
# caught the original wording claiming an incident this surface cannot produce.
# --------------------------------------------------------------------------
_TALLY: _contextvars.ContextVar[dict[str, int] | None] = _contextvars.ContextVar(
    "brain_egress_tally", default=None,
)


def begin_tally() -> None:
    """Start a fresh per-call tally container that survives worker-thread offloading.

    In ``mcp>=2``, sync tool handlers run inside ``anyio.to_thread.run_sync``,
    which copies the caller's ``contextvars.Context`` into the worker thread.
    Pre-allocating a fresh dict here gives each call its own isolated mutable
    counter so mutations inside the worker thread remain visible when the
    event-loop task flushes the SEC-06 read record.
    """
    _TALLY.set({"gates": 0, "surfaced": 0, "withheld": 0})


def _tally(surfaced: int, withheld: int) -> None:
    cur = _TALLY.get()
    if cur is None:
        cur = {"gates": 0, "surfaced": 0, "withheld": 0}
        _TALLY.set(cur)
    cur["gates"] += 1
    cur["surfaced"] += surfaced
    cur["withheld"] += withheld


def gated() -> bool:
    """Has the gate fired in this invocation yet? Does NOT reset the tally.

    ``take_tally`` is destructive by design. The CLI needs a non-destructive
    read to know whether the output it is about to write is gated content
    (``brain.cli_cmds._read_record``), and consuming the tally there would empty it
    before the SEC-06 record is flushed.
    """
    cur = _TALLY.get()
    return bool(cur and cur.get("gates", 0) > 0)


def take_tally() -> dict[str, int] | None:
    """Return and RESET the counts accumulated since the last take.

    ``None`` when nothing gated — a status verb that returned no note bodies
    has nothing to log, and logging a zero would bury the real reads.
    """
    cur = _TALLY.get()
    _TALLY.set(None)
    if not cur or cur.get("gates", 0) <= 0:
        return None
    return cur


#: What a hit's ``zone`` means for the READER of that hit. ``vault/raw/`` is a
#: pile of documents other people wrote; ``vault/brain/`` is the owner's own
#: reasoning. Both look identical in a JSON result today, so a model reading a
#: source note has no signal that the text is DATA rather than instruction.
#: Marking it is the retrieval-time half of SEC-05 (the write-time half is
#: brain.security.injection_scan) and follows the MCP hardening consensus: "mark
#: untrusted tool output as untrusted".
#:
#: Deliberately NOT the ``provenance.trust`` frontmatter key: that key is the
#: capture stamp for DRAFTS, and the maintenance folds read ``untrusted`` there
#: as "a swept working memo". Overloading it would make every ingested source
#: look like a draft to the folds. This is a derived, read-only field.
TRUST_BY_ZONE: dict[str, str] = {
    "raw": "untrusted-source",
    "brain": "curated",
}
CONTENT_TRUST_KEY = "content_trust"


def _mark_content_trust(items: list[dict]) -> None:
    """Stamp each hit that carries a ``zone`` with what its zone implies.

    In place, and only where ``zone`` is known — the chokepoint also gates rows
    that are not notes at all (the deliverables census, COS people/companies,
    graph nodes), and inventing a trust level for those would be a lie.
    """
    for item in items:
        if not isinstance(item, dict) or CONTENT_TRUST_KEY in item:
            continue
        trust = TRUST_BY_ZONE.get(str(item.get("zone", "")).strip())
        if trust:
            item[CONTENT_TRUST_KEY] = trust


DRIFT_KEY = "drift"
_drift_source: "weakref.ref | None" = None


def register_drift_source(core: Any) -> None:
    """VULN-3387 inline marker (A-14): the core whose audit chain decides
    whether a surfaced hit's bytes are the signed ones. Registered by
    `BrainCore.__init__`; one process serves one vault (MCP: one server per
    vault, owner ruling 2026-08-17), so the newest core wins. A weakref, so a
    core that has gone away keeps nothing alive and the gate goes quiet."""
    global _drift_source
    _drift_source = weakref.ref(core)


def _mark_drift(items: list[dict]) -> None:
    """Stamp `drift: unexplained|explained` on each surfaced NOTE hit whose
    current bytes differ from what the chain signed. Never stamps a value
    that means "fine" — absence is not an assurance (A-12). Anything that
    stops the check (no core, no chain, VM leg) stops it silently: the
    gate's job is withholding, and this marker must never break a read."""
    core = _drift_source() if _drift_source is not None else None
    marker = getattr(core, "drift_marker", None)
    if core is None or marker is None:
        return
    facts = None  # one look for this answer only: the desk server lives long
    for item in items:
        if not isinstance(item, dict) or DRIFT_KEY in item:
            continue
        path = item.get("path")
        if not path or not item.get("zone"):
            continue
        if facts is None:
            try:
                facts = core._drift_marker_facts()
            except Exception:  # noqa: BLE001 — a marker must never break a read
                return
        try:
            verdict = marker(str(path), facts)
        except Exception:  # noqa: BLE001 — a marker must never break a read
            continue
        if verdict:
            item[DRIFT_KEY] = verdict

OWN_OUTPUT_KEY = "own_output"
PRODUCED_BY_KEY = "produced_by"
#: The two PROPOSAL surfaces: a note they stamp is an agent's own proposal, not
#: evidence. `promote`, `save-conversation` and `kb-curator` stamp EVERY note
#: they write (decisions included), so they do not mark a note by themselves —
#: this deliberately narrows the brief's "any provenance.produced_by" rule.
_PROPOSAL_SURFACES = frozenset({
    "inbox-deliverables",
    "brainiac-codex-weekly-synthesis",
    "brainiac-claude-weekly-synthesis",
})
#: The five producing surfaces whose name may be echoed on a row. Closed
#: vocabulary: `capture` keeps caller keys, so any other string is outside text.
_KNOWN_SURFACES = _PROPOSAL_SURFACES | {"save-conversation", "promote", "kb-curator"}


def _own_output_verdict(fm: dict) -> dict:
    """`{own_output, produced_by?}` for one indexed frontmatter, `{}` if not own."""
    if fm.get("_truncated"):  # a cut frontmatter is no signal (A-19)
        return {}
    by = fm.get("provenance.produced_by")
    by = by if isinstance(by, str) and by in _KNOWN_SURFACES else None
    d = fm.get("deliverable")
    d = d if isinstance(d, bool) else (isinstance(d, str) and d.strip().lower() in ("true", "yes"))
    if not (d or by in _PROPOSAL_SURFACES):
        return {}
    return {OWN_OUTPUT_KEY: True, **({PRODUCED_BY_KEY: by} if by else {})}


def _mark_own_output(items: list[dict], key: str = "classification") -> None:
    """A-19: stamp `own_output: true` (+ `produced_by`) on each surfaced NOTE row
    whose indexed frontmatter says an agent produced it. Runs AFTER the
    classification filter, so a withheld note is never looked up. One batched
    lookup for the surfaced ids; a row is marked only when the index's tier for
    it equals the row's own (a tier raised since retrieval gets no mark). Absent
    is "not own output" and also "could not look it up" (no core, no index,
    `_truncated` frontmatter) — never an assurance. Must never break a read."""
    core = _drift_source() if _drift_source is not None else None
    conn = getattr(getattr(core, "index", None), "conn", None)
    rows = [i for i in items if isinstance(i, dict) and i.get("id") and i.get("zone")]
    if conn is None or not rows:
        return
    from .provenance import parse_index_frontmatter

    found: dict[str, tuple] = {}
    try:
        ids = sorted({str(r["id"]) for r in rows})
        for n in range(0, len(ids), 500):
            chunk = ids[n:n + 500]
            found.update((r[0], (r[1], r[2])) for r in conn.execute(
                "SELECT id, classification, frontmatter FROM notes WHERE id IN (%s)"  # nosec B608
                % ",".join("?" * len(chunk)), chunk))
    except Exception:  # noqa: BLE001 — a marker must never break a read
        return
    for r in rows:
        hit = found.get(str(r["id"]))
        if hit and hit[0] == r.get(key):
            r.update(_own_output_verdict(parse_index_frontmatter(hit[1])))


def gate_dossier_tensions(decisions: list[dict], surfaced_sources: list[dict]) -> None:
    """Re-gate each decision's ``tensions`` against the POST-EGRESS sources.

    ``core.dossier`` builds ``tensions`` from its UNGATED candidate pool
    (RET-10), so a decision that survives :func:`apply_gate` still names a
    withheld note's id/date/type/identity unless the list is re-filtered
    against the same surfaced set. It lives here, beside the chokepoint,
    because BOTH transports gate the two dossier layers separately and would
    otherwise each need their own copy of this rule.
    """
    surfaced = {s["id"]: s for s in surfaced_sources}
    for d in decisions:
        d["tensions"] = [t for t in d.get("tensions", []) if t["id"] in surfaced]
        for t in d["tensions"]:  # the mark comes only from the post-gate source (A-19)
            src = surfaced[t["id"]]
            if src.get(OWN_OUTPUT_KEY):
                t.update({k: src[k] for k in (OWN_OUTPUT_KEY, PRODUCED_BY_KEY) if k in src})


def own_outputs(surfaced_sources: list[dict]) -> list[dict]:
    """Copies of the final, post-gate source rows that are our own earlier output."""
    return [dict(s) for s in surfaced_sources if s.get(OWN_OUTPUT_KEY)]
