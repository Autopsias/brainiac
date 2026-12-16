"""Forward a stale host connection to the sealed broker in the installed wheel."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys

from .._support.skill_pointers import package_file
from .._version import __version__
from .model import _read_version_stamp
from .rollback import journal_present

_CHILD = """
import sys
from pathlib import Path
from brain import config, mcp_adapter
from brain._version import __version__
if (__version__ != sys.argv[1] or config.role() != "host"
        or Path(mcp_adapter.__file__).resolve().parent != Path(sys.argv[2])):
    sys.exit("Brainiac installation changed during handoff")
mcp_adapter.serve(sys.argv[3])
"""


def installed_version(vault):
    """Only follow an installed wheel. Never execute a workspace or an editable checkout."""
    stamp = package_file("_version.py", vault)
    if not stamp.is_relative_to(Path(sys.prefix).resolve()) or "site-packages" not in stamp.parts:
        return None
    home = Path(os.environ.get("BRAINIAC_HOME", Path.home() / ".brainiac"))
    if journal_present(home):
        raise RuntimeError("Brainiac is updating. Try again when the update finishes.")
    version = _read_version_stamp(stamp)
    if not version:
        raise RuntimeError("The installed Brainiac version is unavailable.")
    return version if version != __version__ else None


async def _worker(version, vault, ready, stop):
    """Use the new broker's complete validation, audit and egress path. Never replay a failed write."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    package = package_file("_version.py", vault).parent
    params = StdioServerParameters(
        command=sys.executable, args=["-I", "-c", _CHILD, version, str(package), str(vault)],
        env=dict(os.environ), cwd=package.parent,
    )
    try:
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await asyncio.wait_for(session.initialize(), timeout=25)
            ready.set_result(session)
            await stop.wait()
    finally:
        if not ready.done():
            ready.set_exception(RuntimeError("The updated Brainiac server could not start."))


class Connection:
    """One local worker per changed version until the normal Desktop reconnect."""

    def __init__(self, vault):
        self.vault = vault
        self.lock = asyncio.Lock()
        self.version = self.task = None

    async def close(self):
        if self.task:
            self.stop.set()
            if self.version is None:
                self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = self.version = None

    async def forward(self, name, arguments):
        async with self.lock:
            version = installed_version(self.vault)
            if version != self.version or (self.task and self.task.done()):
                await self.close()
            if not version:
                return None
            try:
                if not self.task:
                    ready = asyncio.get_running_loop().create_future()
                    self.stop = asyncio.Event()
                    self.task = asyncio.create_task(_worker(version, self.vault, ready, self.stop))
                    self.session = await asyncio.wait_for(ready, timeout=30)
                    self.version = version
                return await self.session.call_tool(name, arguments)
            except BaseException:
                await self.close()
                raise


async def run(server):
    server._desk_update = Connection(server._brain_vault)
    try:
        await server.run_stdio_async()
    finally:
        await server._desk_update.close()
