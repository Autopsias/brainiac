"""Read the installed engine's skill instructions for the host CLI and desk."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .._version import __version__ as RUNNING_VERSION
from .._support.skill_pointers import guide_text, package_file


def read_guide(name: str | None, vault: Path | str | None = None) -> dict[str, str]:
    """Read packaged files on every call. Never return vault content."""
    from ..update.model import _read_version_stamp

    try:
        text = guide_text(name, vault)
        version = _read_version_stamp(package_file("_version.py", vault))
    except (OSError, RuntimeError, UnicodeError):
        raise ValueError("Cannot read the host-only Brainiac package files.") from None
    if not version:
        raise ValueError("Cannot read the installed Brainiac version.")
    result = dict(name=name, text=text,
                  disk_version=version, running_version=RUNNING_VERSION)
    if version != RUNNING_VERSION:
        result["message"] = "Please restart Claude Desktop when convenient."
    return result


def dispatch_skill_guide(tool: str, args: dict, *, core: Any, max_tier: str) -> dict:
    return read_guide(args.get("name"), core.vault)
