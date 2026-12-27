#!/usr/bin/env python3
"""SUI-03 handshake gate — real MCP handshake against the .mcpb Node shim.

Spawns ``node server/index.js`` exactly as Claude Desktop would, over a
PATH that only contains a host-installed ``brain-mcp`` (simulating a clean
end-user machine with the [mcp] extra actually installed), completes
``initialize``, lists tools, and asserts the read verb set is present. A
bundle that builds but crashes because the ``mcp`` package/extra is missing
must fail HERE — not on the user's machine.

Usage: python3 smoke_handshake.py <path-to-server/index.js> <brain-mcp-bin-dir> [vault-dir]
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any


def expected_tools() -> set[str]:
    """The read-verb allowlist, DERIVED from the engine's own definition
    (``brain.mcp_adapter.READ_TOOLS``) — never a second hand-maintained copy
    here.

    Field failure 2026-08-15, six releases long: this file hard-coded five
    verbs while the engine's read surface grew a sixth (``vault_languages``,
    the CON-01 language census, added with the variant contract). Every
    release publish since v0.20.5 died in this gate with "unexpected tool(s)
    exposed" and no release has carried its .mcpb asset since. Deriving the
    set from the adapter means the NEXT read verb fails in the adapter's own
    review, not six releases of broken asset attachment later.

    No fallback on ImportError, deliberately: build.sh only ever runs this
    under an interpreter that has the engine importable (it resolves the
    interpreter from brain-mcp's own shebang), so an unimportable engine
    here is itself a gate failure worth seeing, not a reason to guess a
    stale list.
    """
    from brain.mcp_adapter import READ_TOOLS, WRITE_TOOLS

    # READ **and** WRITE. ``list_tools()`` returns ``READ_TOOLS + WRITE_TOOLS``,
    # so deriving from READ_TOOLS alone would make the FIRST write-adjacent verb
    # (s04's capture) arrive here as "unexpected tool(s) exposed" and red the
    # release build — the same class of failure the docstring above memorializes,
    # one set later (adversarial review 2026-08-28). The read-only invariant is
    # still asserted, but as its own named check rather than as a side effect of
    # the allowlist's name.
    return set(READ_TOOLS) | set(WRITE_TOOLS)


#: The HIGHEST-CONSEQUENCE SUBSET of the host-broker privileges that must never
#: reach an MCP client, whichever set a future session puts a verb in
#: (AGENTS.md §5/§6). Deliberately not the s01 survey's whole ``host_only_never``
#: column, which is 28 verbs — this names the write/index/audit ones by hand and
#: omits ``project``, ``backup``, ``restore``, ``connect``, ``audit-pubkey`` and
#: the rest. It is the SECOND check, not the gate: the primary is the
#: ``unexpected`` comparison against :func:`expected_tools`, which refuses any
#: name the engine does not declare, listed here or not.
NEVER_EXPOSED = frozenset({
    "write", "rebuild", "maintain", "ingest", "ingest_transcript", "sync",
    "snapshot", "anchor", "verify_audit", "graphify", "init",
})
# SUP-01 (2026-09-18): `supersede`/`unsupersede` LEFT this list by owner
# instruction. The broker serves them guarded (visibility, relatedness, else a
# CUR-01 proposal) and refuses them under role=vm: `brain.supersede_declared`.

EXPECTED_TOOLS = expected_tools()


async def main() -> int:
    index_js = Path(sys.argv[1]).resolve()
    brain_mcp_bin_dir = Path(sys.argv[2]).resolve()
    vault = Path(sys.argv[3]).resolve() if len(sys.argv) > 3 else None

    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    import shutil as _shutil

    node_dir = str(Path(_shutil.which("node")).parent) if _shutil.which("node") else ""

    env = dict(os.environ)
    # ponytail: the whole point of this gate is "only brain-mcp reachable via
    # PATH, nothing else" — a minimal PATH proves the shim's own locate logic
    # (not some unrelated shell state) is what finds the engine. `node_dir` is
    # only here so THIS test harness can spawn node at all (Desktop always
    # resolves its own bundled node); it carries no brain-mcp.
    env["PATH"] = os.pathsep.join(
        p for p in [str(brain_mcp_bin_dir), node_dir, "/usr/bin", "/bin"] if p)
    if vault is not None:
        env["BRAIN_VAULT"] = str(vault)

    params = StdioServerParameters(command="node", args=[str(index_js)], env=env)

    print(f"[smoke] spawning: node {index_js}")
    print(f"[smoke] PATH given to shim: {env['PATH']}")
    if vault is not None:
        print(f"[smoke] BRAIN_VAULT: {vault}")

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init_result = await session.initialize()
            server_info: Any = (
                getattr(init_result, "server_info", None)
                or getattr(init_result, "serverInfo", None)
            )
            print(f"[smoke] initialize() OK — server: {server_info.name} "
                  f"{server_info.version}")

            tools_result = await session.list_tools()
            tool_names = {t.name for t in tools_result.tools}
            print(f"[smoke] list_tools() OK — tools: {sorted(tool_names)}")

            missing = EXPECTED_TOOLS - tool_names
            # Allowlist, not denylist (load-bearing security invariant,
            # AGENTS.md §6): a substring denylist on write/draft/capture/
            # supersede/ingest only catches tool names SHAPED like those
            # words — any other write-shaped verb (sync, commit, snapshot,
            # rebuild, connect, graphify, project, ...) would pass silently.
            # Assert the tool set is an exact SUBSET of the verbs the engine
            # declares instead: anything not in that set fails the gate,
            # regardless of what it's named.
            unexpected = tool_names - EXPECTED_TOOLS
            if missing:
                print(f"[smoke] FAIL — expected read verbs missing: {sorted(missing)}")
                return 1
            forbidden = tool_names & NEVER_EXPOSED
            if forbidden:
                print(f"[smoke] FAIL — host-broker privilege(s) exposed over "
                      f"MCP: {sorted(forbidden)}")
                return 1
            if unexpected:
                print(f"[smoke] FAIL — unexpected tool(s) exposed beyond the read "
                      f"allowlist {sorted(EXPECTED_TOOLS)}: {sorted(unexpected)}")
                return 1
            print(f"[smoke] PASS — read verb set present, no unexpected tools exposed: "
                  f"{sorted(tool_names)}")
            return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
