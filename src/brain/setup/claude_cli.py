"""Where the ``claude`` CLI is. A leaf: ``brain connect`` and ``brain update``
both need it, and ``brain.update`` re-exports it."""
from __future__ import annotations

import os
import shutil
from typing import Optional


def resolve_claude_bin() -> Optional[str]:
    """Locate the ``claude`` CLI the way the shipped scripts already do.

    A bare ``shutil.which`` is correct in a login shell and WRONG under
    launchd, which hands a job the minimal ``/usr/bin:/bin:/usr/sbin:/sbin``
    unless its plist sets PATH. On 2026-08-12 the nightly auto-update aborted
    with "`claude` CLI not found on PATH" while the binary sat at
    ``~/.local/bin/claude`` — the nightly plist sets no PATH, and the synthesis
    plist (which does) is why that lane never hit this.

    Same precedence as ``brain-synthesis.sh``: an explicit override, then PATH,
    then the standard install location. Returns None only if there is genuinely
    no executable to run.
    """
    override = os.environ.get("BRAIN_CLAUDE_BIN")
    if override and os.access(override, os.X_OK):
        return override
    found = shutil.which("claude")
    if found:
        return found
    fallback = os.path.expanduser("~/.local/bin/claude")
    return fallback if os.access(fallback, os.X_OK) else None
