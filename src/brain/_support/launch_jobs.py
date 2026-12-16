"""Recognize existing, host-owned macOS hourly jobs even after a vault move."""
from __future__ import annotations

import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys

from xml.parsers.expat import ExpatError

from .vault_paths import real_key


def _matches(path: Path, vault: str) -> bool:
    """Never use data from the workspace to choose a launchd label or command."""
    if not re.fullmatch(r"com\.brainiac\.nightly\.[a-f0-9]{8}", path.stem):
        return False
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            return False
        with path.open("rb") as stream:
            data = plistlib.load(stream)
        if not isinstance(data, dict):
            return False
        args = data["ProgramArguments"]
        target = Path(data["EnvironmentVariables"]["BRAIN_VAULT"])
        return (data["Label"] == path.stem and not data.get("Disabled")
                and isinstance(args, list) and len(args) == 2 and args[0] == "/bin/bash"
                and Path(args[1]).is_absolute() and Path(args[1]).name == "brain-brief.sh"
                and target.is_absolute() and real_key(target) == vault)
    except (OSError, KeyError, TypeError, ValueError, ExpatError, plistlib.InvalidFileException, RuntimeError):
        return False


def matching_jobs(vault, directory=None) -> list[Path]:
    """Read only Brainiac LaunchAgents. An empty list never authorizes registration."""
    if sys.platform != "darwin" or not vault:
        return []
    folder = directory or os.environ.get("BRAIN_LAUNCH_AGENTS_DIR")
    root = Path(folder).expanduser() if folder else Path.home() / "Library/LaunchAgents"
    target = real_key(Path(vault).expanduser())
    return [p for p in root.glob("com.brainiac.nightly.*.plist") if _matches(p, target)]


def hourly_job_current(vault, home):
    """Check what launchd loaded, not just the file saved on disk. Keep login preferences."""
    matches = matching_jobs(vault)
    if len(matches) != 1:
        return False
    path = matches[0]
    try:
        job = plistlib.loads(path.read_bytes())
        script = Path(job["ProgramArguments"][1])
        engine = home / "venv/bin/brain"
        expected = Path(__file__).resolve().parents[1] / "_assets/scripts/brain-brief.sh"
        loaded = subprocess.check_output(
            ["/bin/launchctl", "print", f"gui/{os.getuid()}/{path.stem}"], text=True, timeout=5)
        lines = {line.strip() for line in loaded.splitlines()}
        required = {"program = /bin/bash", str(script), f"BRAIN_VAULT => {vault}",
                    "run interval = 3600 seconds"}
        bins = {line for line in lines if line.startswith("BRAIN_BIN => ")}
        default = home == Path.home() / ".brainiac" and not bins
        return (required <= lines and job["StartInterval"] == 3600
                and script.read_bytes() == expected.read_bytes() and engine.is_file()
                and (default or bins == {f"BRAIN_BIN => {engine}"})
                and job["EnvironmentVariables"].get("BRAIN_BIN", str(engine)) == str(engine))
    except (OSError, KeyError, TypeError, IndexError, ValueError, ExpatError,
            plistlib.InvalidFileException, subprocess.SubprocessError):
        return False
