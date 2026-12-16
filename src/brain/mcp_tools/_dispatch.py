"""The broker's verb table and ``dispatch``, below the facade and the seam.

The seam modules call :func:`dispatch` and :mod:`brain.mcp_adapter` loads those
modules, so the call lives here and neither imports the other for it.
``mcp_adapter`` re-exports every name.
"""
from __future__ import annotations

from typing import Any

from .. import classification as cls
from .. import config
from ..core import BrainCore
from ._capture_verbs import dispatch_capture
from ._housekeeping_verbs import dispatch_alerts, dispatch_exceptions
from ._mediation import BODYLESS_TOOLS, in_mediated_call, mediate
from ._supersede_verbs import dispatch_supersede
from ._skill_guide import dispatch_skill_guide
from ._verbs import (
    VM_READ_ALIASES,
    VM_WRITE_ALIASES,
    _clamp_max_tier,
    dispatch_bases_query,
    dispatch_diagnose,
    dispatch_dossier,
    dispatch_graph_expand,
    dispatch_grep,
    dispatch_note,
    dispatch_recent,
    dispatch_search,
    dispatch_vault_languages,
)

#: MCP tool names a client may call for a READ. A name here is a name a client
#: can type; ``brain bases-query`` is served as ``bases_query``.
#:
#: ``alerts``/``exceptions``/``inbox`` (S03, DESK-03) are the three housekeeping
#: verbs — status, never note content, so they take no ``max_tier`` — that let
#: a Cowork session still answer "what needs me?" once it can no longer read
#: `.brain/` files itself.
READ_TOOLS = (
    "search", "hybrid_search", "get", "read", "recent", "bases_query",
    "dossier", "vault_languages", "grep", "graph_expand", "diagnose",
    "alerts", "exceptions", "inbox", "skill_guide",
)

#: THE READ-ONLY INVARIANT, DECIDED ONCE (S02/DESK-01). Both guards below were
#: keyed on "is this a read", with the read set doing double duty as the
#: allow-list. s04's ``capture`` is a QUASI-WRITE (AGENTS.md §5), so it cannot
#: join :data:`READ_TOOLS` without silently deleting the distinction the whole
#: trust split rests on — and it must not be refused by a guard whose error
#: string says "non-read tool" either.
#:
#: The shape: a SECOND set, and a role gate that BRANCHES on it rather than
#: folding it into one allow-list — ``dispatch`` tests ``VM_WRITE_ALIASES``
#: first and takes the write path with its own provenance/staging rules, then
#: tests ``VM_READ_ALIASES``. s04 (DESK-04) is the first member: ``capture``,
#: which stages an unsigned draft host-side (see :mod:`brain.mcp_tools._capture_verbs`)
#: rather than folding into the read allow-list, which is exactly the quiet
#: drop this note exists to prevent.
WRITE_TOOLS: tuple[str, ...] = ("capture", "supersede", "unsupersede")  # SUP-01: host-only

#: What the broker exposes at all. Never the stop list: the 28 verbs the s01
#: survey scores ``host_only_never`` (``write``, ``rebuild``, ``maintain``,
#: ``ingest``, ``verify-audit``, ``sync``, ``snapshot``, ``anchor``, …) stay
#: host-broker privileges and must never be added here to close a "gap".
TOOLS = READ_TOOLS + WRITE_TOOLS

#: The CLI verb an MCP tool name stands for. Only ``dispatch_search`` reads its
#: ``tool`` argument, and it passes it straight into the query log as ``mode``,
#: which ``querylog_status._validate_record_header`` accepts only as one of
#: ``{"search", "hybrid-search", "dossier"}`` — so an underscored MCP tool name
#: reaching it would break ``brain eval replay`` on the first line it wrote.
_CLI_VERB = {
    "hybrid_search": "hybrid-search",
    "graph_expand": "graph-expand",
    "bases_query": "bases-query",
    "vault_languages": "vault-languages",
}

#: The MCP tool name a CLI-spelled alias stands for — ``_CLI_VERB`` inverted.
#: :data:`BODYLESS_TOOLS` is MCP-named, so an alias has to be normalised back
#: before it is looked up there.
_MCP_NAME = {cli: mcp for mcp, cli in _CLI_VERB.items()}

_HANDLERS = {
    "search": dispatch_search,
    "hybrid-search": dispatch_search,
    "hybrid_search": dispatch_search,
    "get": dispatch_note,
    "read": dispatch_note,
    "recent": dispatch_recent,
    "dossier": dispatch_dossier,
    "vault_languages": dispatch_vault_languages,
    "vault-languages": dispatch_vault_languages,
    "bases-query": dispatch_bases_query,
    "bases_query": dispatch_bases_query,
    "grep": dispatch_grep,
    "graph-expand": dispatch_graph_expand,
    "graph_expand": dispatch_graph_expand,
    "diagnose": dispatch_diagnose,
    "alerts": dispatch_alerts,
    "skill_guide": dispatch_skill_guide,
    "exceptions": dispatch_exceptions,
    "inbox": dispatch_exceptions,  # alias — see dispatch_exceptions' docstring
    "capture": dispatch_capture,
    "supersede": dispatch_supersede, "unsupersede": dispatch_supersede,
}


def dispatch(
    tool: str,
    args: dict[str, Any],
    *,
    core: BrainCore | None = None,
    vault: str | None = None,
) -> dict[str, Any]:
    """Dispatch one verb after enforcing the VM trust boundary."""
    role = getattr(core, "role", config.role()) if core is not None else config.role()
    if role == config.ROLE_VM:
        # BRANCHED, not keyed on the union. Adversarial review 2026-08-28: a
        # single ``tool not in (READ | WRITE)`` test would give an s04
        # quasi-write byte-identical treatment to ``get`` at the one place the
        # host/VM trust split is actually enforced (AGENTS.md §5). The write
        # branch below is now DEFINED (s04, DESK-04): a name in
        # ``VM_WRITE_ALIASES`` falls through to the same handler dispatch as
        # a read, but arrived via a SEPARATE membership test, so a future
        # write-adjacent verb still cannot join the read allow-list quietly —
        # it has to earn its own line here, same as this one did.
        if tool in VM_WRITE_ALIASES:
            pass
        elif tool not in VM_READ_ALIASES:
            raise ValueError(
                f"role=vm may not dispatch host-only tool {tool!r}; "
                f"the broker exposes reads {READ_TOOLS} and writes {WRITE_TOOLS}"
            )
    core = core or BrainCore(vault=vault)
    max_tier = _clamp_max_tier(str(args.get("max_tier", cls.DEFAULT_MAX_TIER)))
    handler = _HANDLERS.get(tool)
    if handler is None:
        raise ValueError(
            f"unknown tool {tool!r}; the broker exposes reads {READ_TOOLS} "
            f"and writes {WRITE_TOOLS}"
        )
    verb = _CLI_VERB.get(tool, tool)
    if in_mediated_call():
        # Already inside BrokerServer.call_tool: it owns the tally and the
        # record for this call. Resetting here would zero counts it is
        # accumulating and would write a second row for one call.
        return handler(verb, args, core=core, max_tier=max_tier)
    # SEC-06: the bridged surface logs like the CLI does. This is the leg a
    # Cowork session reaches through Claude Desktop, so leaving it unlogged
    # would leave exactly the caller the pentest was about with no record.
    # Direct callers (tests, the s01 probes, any in-process use) get the same
    # guarantee the broker gives.
    with mediate(
        vault=getattr(core, "vault", None), role=role, cmd=f"mcp:{tool}",
        max_tier=max_tier,
        expects_gate=_MCP_NAME.get(tool, tool) not in BODYLESS_TOOLS,
    ):
        return handler(verb, args, core=core, max_tier=max_tier)
