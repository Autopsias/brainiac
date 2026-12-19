"""Claude Desktop / Cowork registration doctor checks.

Split out of ``doctor/plugins.py`` (2026-08-21 size ratchet) — a distinct
responsibility from that module's install-channel/CLI-plugin surfaces: these
three checks all read Claude Desktop's OWN on-disk registration state
(``claude_desktop_config.json`` mcpServers, ``extensions-installations.json``,
and the per-session plugin-store cache), not the engine's install channel.
``doctor.py`` re-exports every name here so every existing
``brain.doctor.<name>`` caller (tests, ``doctor_context.build_context_and_checks``)
keeps working unchanged. Covered by ``tests/test_doctor_workspace.py``.
"""
from __future__ import annotations

import heapq
import io
import os
import re
import stat
import zipfile
import zlib
from pathlib import Path
from typing import Optional

from ._common import (
    CURRENT as CURRENT,
    MANUAL_REQUIRED as MANUAL_REQUIRED,
    NOT_DETECTABLE as NOT_DETECTABLE,
    STALE as STALE,
    UNMANAGED as UNMANAGED,
    UNKNOWN as UNKNOWN,
    _compare as _compare,
    _read_json as _read_json,
    _row as _row,
)
from .plugins import PLUGIN_NAMES
from ..security.zip_bounded import read_member_bounded
from .._support.skill_pointers import KERNEL_SKILLS, EXTRAS_SKILLS, guide_text, pointer_body

# --------------------------------------------------------------------------
# Surface — Desktop MCP registration collision (SUI-03 hardening addendum).
# A user can end up with BOTH the .mcpb-installed extension (Settings ->
# Extensions -> Advanced -> Install Extension, or double-click) AND a
# claude_desktop_config.json `mcpServers` stanza (written by `brain connect
# --client claude-desktop`) registering brainiac's MCP server at once —
# Desktop does not reconcile the two, so this is a "pick ONE" hygiene
# warning, not a version-staleness problem: UNMANAGED, never gates the exit
# code (ADR-0005 Ruling 2 — only STALE/UNKNOWN gate).
#
# Ground-truthed on-machine 2026-07-11 (S10 recon): Desktop's
# ``extensions-installations.json`` is ``{"extensions": {<id>: {"manifest":
# {"name": ..., ...}, ...}}}`` — matched on ``manifest.name`` rather than the
# ``id`` key, since built-in directory extensions use an ``ant.dir.*`` id
# scheme that a locally side-loaded .mcpb won't share.
# --------------------------------------------------------------------------

def check_mcp_vault_paths(config_path: Optional[Path] = None) -> list[dict]:
    """Every brainiac MCP server points at a vault that EXISTS (2026-08-17).

    A stale entry does not fail loudly — it keeps answering, from whatever
    index still sits at the old path's hash. Measured here: the registered
    server pointed at a vault moved five weeks earlier, and Claude Desktop had
    been served from a frozen index with 286 fewer notes the whole time.
    Results came back, so nothing looked wrong.

    Only `brain-mcp` servers are judged; other MCP servers are none of this
    engine's business.
    """
    from ..setup import connect as _connect

    rows: list[dict] = []
    cfg = config_path or _connect.claude_desktop_config_path()
    data = _read_json(cfg) or {}
    servers = data.get("mcpServers") or {}
    for name, entry in sorted(servers.items()):
        if "brain-mcp" not in str((entry or {}).get("command", "")):
            continue
        vault = str(((entry or {}).get("env") or {}).get("BRAIN_VAULT") or "")
        surface = f"MCP server vault ({name})"
        if not vault:
            rows.append(_row(surface, UNKNOWN, "entry sets no BRAIN_VAULT",
                             remediation="brain connect --client claude-desktop"))
        elif Path(vault).is_dir():
            rows.append(_row(surface, CURRENT, f"{vault} exists"))
        else:
            rows.append(_row(
                surface, STALE,
                f"{vault} DOES NOT EXIST — this server still answers, from "
                "whatever stale index sits at that path's hash",
                remediation=("brain connect --client claude-desktop --name "
                             f"{name} (from the vault's real location), or "
                             "remove the entry")))
    return rows


def check_mcpb_desktop_collision(
    app_support_dir: Path, config_path: Optional[Path] = None, name: str = "brainiac",
) -> dict:
    surface = "Desktop MCP registration (mcpb vs claude_desktop_config.json)"
    if config_path is None:
        # Reuse the SAME platform-aware resolver connect.py's own
        # `brain connect --client claude-desktop` writer uses (win32/darwin/
        # linux) instead of hardcoding the macOS path here too — a second,
        # divergent macOS-only guess is exactly how this check went blind on
        # Windows (%APPDATA%\Claude) despite the .mcpb itself supporting
        # win32 (manifest.json compatibility.platforms).
        from ..setup import connect

        config_path = connect.claude_desktop_config_path()
    config_data = _read_json(config_path) or {}
    config_present = bool(
        isinstance(config_data, dict) and (config_data.get("mcpServers") or {}).get(name)
    )

    installations = _read_json(app_support_dir / "extensions-installations.json") or {}
    exts = installations.get("extensions") if isinstance(installations, dict) else None
    mcpb_present = False
    if isinstance(exts, dict):
        for entry in exts.values():
            manifest = (entry or {}).get("manifest") or {}
            if manifest.get("name") == name:
                mcpb_present = True
                break

    if config_present and mcpb_present:
        return _row(
            surface, UNMANAGED,
            f"BOTH registered: claude_desktop_config.json mcpServers.{name} AND "
            "a .mcpb extension — Claude Desktop does not reconcile them, pick ONE",
            remediation=(
                "remove ONE: `brain connect --client claude-desktop --remove` "
                f"(drops the config.json stanza) OR Claude Desktop -> Settings -> "
                f"Extensions -> {name} -> Remove (drops the .mcpb)"),
            raw={"config_present": config_present, "mcpb_present": mcpb_present})
    if not app_support_dir.exists():
        return _row(surface, NOT_DETECTABLE,
                    f"{app_support_dir} not found — Claude Desktop not installed here")
    return _row(surface, CURRENT,
                f"no collision (config.json entry: {config_present}, .mcpb extension: {mcpb_present})",
                raw={"config_present": config_present, "mcpb_present": mcpb_present})


# --------------------------------------------------------------------------
# Surface 11 — Desktop / Cowork plugin store (best effort, ADR-0018).
# --------------------------------------------------------------------------

_STAMP = re.compile(rb"<!-- SKILL_VERSION:[^\n]*-->\n?")

# brainiac-manager's skills install/update the HOST and refuse to run in
# Cowork (brainiac-update is host-only by design), so its absence from the
# Cowork store is the expected state, not a step the owner owes.
_OPTIONAL_IN_COWORK = {"brainiac-manager"}

# The staged `.skill` bundles sit on the mount the Cowork VM writes, and every
# host doctor run reads them (F40), so each read is capped. Sized from the real
# bundles `tools/package_clients.py build_cowork_zips` makes (14 skills,
# measured 2026-11-23): biggest zip 271 KB, 3 members at most, biggest member
# (chief-of-staff SKILL.md) 631 KB, worst compression 2.7:1, every SKILL.md
# together 827 KB. Each cap leaves 4x or more over that.
_SKILL_ZIP_MAX_BYTES = 2 * 1024 * 1024     # the bundle file: it is read into memory whole
_SKILL_MAX_ENTRIES = 64                    # entries per bundle (real: 3)
_SKILL_MAX_BUNDLES = 64                    # bundles looked at per workspace (real: 14)
_SKILL_MEMBER_MAX_BYTES = 4 * 1024 * 1024  # one SKILL.md, uncompressed (real: 631 KB)
_SKILL_VERSION_MAX_BYTES = 1024            # VERSION holds "x.y.z\n"
_SKILL_MAX_RATIO = 100                     # uncompressed:compressed per member (real: 2.7, a deflate bomb ~1000)
_SKILL_TOTAL_MAX_BYTES = 8 * 1024 * 1024   # every SKILL.md kept, all bundles together (real: 827 KB)


def _read_member_capped(zf: zipfile.ZipFile, name: str, cap: int, raw: bytes) -> Optional[bytes]:
    """One member's bytes, or None when it is over ``cap`` or its compression
    ratio. The header is judged first, so a bomb is refused unread; the read is
    bounded too, because a header can lie. Stored/deflated members are read by
    zipfile, which gives zlib an output limit. It gives bzip2, lzma and zstd none,
    so ``read(cap + 1)`` does not bound them: ``zip_bounded`` decompresses those
    from ``raw`` (the bundle's bytes) with an explicit limit."""
    info = zf.getinfo(name)
    if info.file_size > cap or info.file_size > _SKILL_MAX_RATIO * info.compress_size:
        return None
    with zf.open(info) as fh:  # checks the local header (and refuses encryption); reads nothing yet
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            return read_member_bounded(raw, info)
        data = fh.read(cap + 1)
    return data if len(data) <= cap else None


def _read_staged_skill(bundle: Path, ssot: str) -> Optional[bytes]:
    """SKILL.md bytes (version stamp stripped) of one staged bundle at the SSOT
    version, or None: another version, over a cap above, or unreadable (not a regular
    file, corrupt, truncated, encrypted or an unsupported compression)."""
    try:
        # The VM can plant any name the glob matches: a FIFO, or a link to a pipe, a
        # tty or a directory. O_NONBLOCK keeps open() from waiting on a FIFO, and the
        # type is judged on the open fd (no stat-then-open gap) before any read.
        fd = os.open(bundle, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            with os.fdopen(fd, "rb", closefd=False) as fh:
                raw = fh.read(_SKILL_ZIP_MAX_BYTES + 1)
        finally:
            os.close(fd)
        # Every central-directory entry starts with this signature, so the count
        # bounds the entries before ZipFile() builds one ZipInfo per entry.
        if len(raw) > _SKILL_ZIP_MAX_BYTES or raw.count(b"PK\x01\x02") > _SKILL_MAX_ENTRIES:
            return None
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            version = _read_member_capped(zf, f"{bundle.stem}/VERSION", _SKILL_VERSION_MAX_BYTES, raw)
            if version is None or version.decode("utf-8").strip() != ssot:
                return None
            text = _read_member_capped(zf, f"{bundle.stem}/SKILL.md", _SKILL_MEMBER_MAX_BYTES, raw)
    # What a hostile zip really raises here (fuzzed on 3.14): BadZipFile, zlib.error,
    # EOFError, ValueError (also UnicodeDecodeError), RuntimeError (encrypted,
    # NotImplementedError), OverflowError (a zip64 offset past 2**63); MemoryError too.
    except (OSError, KeyError, ValueError, EOFError, OverflowError, RuntimeError,
            MemoryError, zlib.error, zipfile.BadZipFile):
        return None
    return None if text is None else _STAMP.sub(b"", text)


def _skill_reference(registry_entries: Optional[list[dict]], ssot: str) -> dict[str, bytes]:
    """name -> current SKILL.md bytes (version stamp stripped), read from the
    workspaces' staged ``.skill`` bundles at the SSOT version.

    Cowork's marketplace is a cloud copy that can lag weeks behind GitHub and
    re-label identical skill text with an old version (measured 2026-10-05:
    0.20.39 installed, text identical to 0.20.41). Comparing TEXT against the
    bundles `brain update` just staged is what tells the owner whether to act.
    """
    from .vmstaging import _cowork_staging_root

    ref: dict[str, bytes] = {}
    kept = 0
    for entry in registry_entries or []:
        if entry.get("target") == "host":
            continue
        skills_dir = _cowork_staging_root(entry) / "skills"
        # nsmallest keeps only the first N names, not a sorted list of all of them
        # (glob still walks the whole folder).
        for bundle in (heapq.nsmallest(_SKILL_MAX_BUNDLES, skills_dir.glob("*.skill"))
                       if skills_dir.is_dir() else []):
            if bundle.stem in ref:
                continue
            text = _read_staged_skill(bundle, ssot)
            if text is not None and kept + len(text) <= _SKILL_TOTAL_MAX_BYTES:
                ref[bundle.stem] = text
                kept += len(text)
    return ref


def _content_drift(plugin_dir: Path, reference: dict[str, bytes]) -> Optional[tuple[int, list[str]]]:
    """(skills compared, names whose text differs), or None when nothing in
    the installed plugin has a reference to compare against."""
    skills_root = plugin_dir / "skills"
    if not skills_root.is_dir():
        return None
    names = sorted(p.name for p in skills_root.iterdir()
                   if p.name in reference and (p / "SKILL.md").is_file())
    if not names:
        return None
    differs = [n for n in names
               if _STAMP.sub(b"", (skills_root / n / "SKILL.md").read_bytes()) != reference[n]]
    return len(names), differs


_POINTER_SKILLS = {"brainiac-kernel": KERNEL_SKILLS, "brainiac-extras": EXTRAS_SKILLS}
_UPDATE_STEPS = (
    "In Claude Desktop, open Plugins. Select Check for updates on the Brainiac marketplace. Select Update "
    "for the affected Brainiac plugins. If the server is busy, Cowork can report "
    '“latest version” too soon. Try once more later. After the first upgrade, restart Claude Desktop once.'
)


def _pointer_state(root: Path, name: str) -> str:
    """Compare the complete route, including the target. A marker alone proves nothing."""
    import yaml

    path = root / "skills" / name / "SKILL.md"
    try:
        if path.resolve() != root.resolve() / "skills" / name / "SKILL.md" or not path.is_file():
            return "incompatible"
        with path.open("rb") as stream:
            data = stream.read(16385)
        if len(data) > 16384:
            return "incompatible"
        text = _STAMP.sub(b"", data, count=1).decode().replace("\r\n", "\n")
        header, sep, body = text.partition("\n---\n")
        if not sep or body.strip() != pointer_body(name).strip():
            return "incompatible"
        # Generated v1 has exactly two single-line fields. Extra keys can change execution.
        prefix = f"---\nname: {name}\ndescription: "
        if not header.startswith(prefix) or not header[len(prefix):].strip() or "\n" in header[len(prefix):]:
            return "incompatible"
        desc = yaml.safe_load(header)["description"]
        if not isinstance(desc, str) or not desc.strip():
            return "incompatible"
    except (OSError, RuntimeError, ValueError, yaml.YAMLError):
        return "incompatible"
    try:
        expected = guide_text(name).partition("\n---\n")[0]
    except (OSError, RuntimeError, ValueError):
        return "unavailable"
    return "current" if header == expected else "description"


def _pointer_row(surface: str, root: Path, names: list[str], version: object) -> dict:
    states = {name: _pointer_state(root, name) for name in names}
    bad = sorted(n for n, state in states.items() if state == "incompatible")
    unavailable = sorted(n for n, state in states.items() if state == "unavailable")
    descriptions = sorted(n for n, state in states.items() if state == "description")
    raw = {"version": version, "checked": len(names), "differs": sorted(bad + descriptions),
           "description_differs": descriptions, "incompatible": bad, "action_needed": bool(bad)}
    if unavailable:
        raw.update(guide_unavailable=unavailable, action_needed=True)
        return _row(surface, MANUAL_REQUIRED, "Cannot read installed guides for " + ", ".join(unavailable) + ".",
                    remediation="Check the Brainiac engine installation and its workspace paths on the host.", raw=raw)
    if bad:
        return _row(surface, MANUAL_REQUIRED, "Incompatible skills: " + ", ".join(bad) + ".",
                    remediation=_UPDATE_STEPS, raw=raw)
    detail = "Skill guides load from the installed engine."
    if descriptions:
        detail += " Only the description differs for " + ", ".join(descriptions) + "."
    return _row(surface, CURRENT, detail, raw=raw)


def _newest_store_copy(sessions_root: Path, pname: str) -> list[tuple[float, Path]]:
    candidates: list[tuple[float, Path]] = []
    try:
        for pjson in sessions_root.glob("*/*/rpm/plugin_*/.claude-plugin/plugin.json"):
            data = _read_json(pjson)
            if data and data.get("name") == pname:
                candidates.append((pjson.stat().st_mtime, pjson))
    except Exception:  # fail-open: unreadable session tree means no candidates  # noqa: BLE001 — best-effort probe: any error returns no candidates
        return []
    return sorted(candidates, key=lambda t: t[0], reverse=True)


def check_desktop_plugin_store(
    app_support_dir: Path, ssot: str, plugin_dir_names: tuple[str, ...] = PLUGIN_NAMES,
    registry_entries: Optional[list[dict]] = None,
) -> list[dict]:
    """Check the most recently seen copy. Kernel and extras never trust staged files."""
    sessions_root = app_support_dir / "local-agent-mode-sessions"
    rows = []
    for pname in plugin_dir_names:
        surface = f"Desktop/Cowork plugin store ({pname})"
        if not sessions_root.exists():
            if pname in _OPTIONAL_IN_COWORK:
                rows.append(_row(surface, UNMANAGED,
                                 "not installed in Cowork — optional: its skills manage the "
                                 "host install and refuse to run in Cowork; nothing to do",
                                 raw={"action_needed": False, "care_class": "informational"}))
                continue
            rows.append(_row(surface, MANUAL_REQUIRED,
                             "no local-agent-mode-sessions dir found — best-effort, "
                             "verify manually in the Cowork/Desktop client",
                             remediation="Open Cowork/Desktop -> Plugins -> check for update"))
            continue
        candidates = _newest_store_copy(sessions_root, pname)
        if not candidates and pname in _OPTIONAL_IN_COWORK:
            rows.append(_row(surface, UNMANAGED,
                             "not installed in Cowork — optional: its skills manage the "
                             "host install and refuse to run in Cowork; nothing to do",
                             raw={"action_needed": False, "care_class": "informational"}))
            continue
        if not candidates:
            rows.append(_row(surface, MANUAL_REQUIRED,
                             "not found in any session dir — best-effort, "
                             "verify manually in the Cowork/Desktop client",
                             remediation=f"In Claude Desktop, open Plugins. Add the Autopsias/brainiac "
                                         f"marketplace and install {pname}. Turn on Sync automatically.",
                             raw={"action_needed": True}))
            continue
        newest_mtime, newest_path = candidates[0]
        data = _read_json(newest_path) or {}
        version = data.get("version")
        if pname in _POINTER_SKILLS:
            rows.append(_pointer_row(surface, newest_path.parent.parent, _POINTER_SKILLS[pname], version))
            continue
        if version is None:
            rows.append(_row(surface, UNKNOWN, f"unknown ({len(candidates)} candidate sessions, unparseable)"))
            continue
        # Only legacy full-text plugins use the bounded bundle comparison.
        drift = _content_drift(newest_path.parent.parent, _skill_reference(registry_entries, ssot))
        if drift is not None:
            rows.append(_content_row(surface, pname, str(version), ssot, drift, registry_entries))
            continue
        import datetime

        mtime_str = datetime.datetime.fromtimestamp(newest_mtime).isoformat(timespec="seconds")
        detail = (f"best-effort, last-seen (mtime {mtime_str}): version {version} "
                  f"(SSOT {ssot}); {len(candidates)} candidate session(s) found")
        # Always manual-required (Ruling 2/4): never gates the exit code, no
        # matter what the version comparison says. The remediation text still
        # differentiates stale-vs-current so it points at the real fix: the
        # CLI only DETECTS this surface (it structurally cannot invoke a Claude
        # slash-command skill); in a Cowork session /skill-creator is what
        # repackages + presents the skill for Save-and-Replace. /brainiac-update
        # is host-only (refuses --role vm) so it is NOT the Cowork fix.
        #
        # ANY mismatch needs action, not just `installed < ssot` (Codex cloud
        # review, 2026-08-07). `installed > ssot` was reported as "looks current
        # — no action needed", but ADR-0004 Ruling 5 / the CLI-plugin path
        # explicitly handle RECONCILIATION DOWNGRADES, where an old installed
        # plugin legitimately carries a numerically higher version than the
        # current SSOT. The surface left stale by a false green here is the
        # LLM-facing Cowork/Desktop skill instructions, so "newer" is not a
        # reason to leave it alone after a security-relevant release.
        skew = _compare(str(version), ssot)
        if skew < 0:
            remediation = ("in a Cowork session use /skill-creator to repackage + "
                           "Save-and-Replace the stale skill(s); re-run brain doctor on "
                           "the host to confirm it took")
        elif skew > 0:
            remediation = (f"installed {version} is AHEAD of SSOT {ssot} — a "
                           "reconciliation downgrade, not a current install; in a "
                           "Cowork session use /skill-creator to repackage + "
                           "Save-and-Replace so the shipped skill matches SSOT")
        else:
            remediation = "looks current — no action needed"
        rows.append(_row(surface, MANUAL_REQUIRED, detail, remediation=remediation,
                         raw={"version": version, "candidates": len(candidates),
                              "newest_mtime": mtime_str, "action_needed": skew != 0}))
    return rows


def _content_row(surface: str, pname: str, version: str, ssot: str,
                 drift: tuple[int, list[str]], registry_entries: Optional[list[dict]]) -> dict:
    checked, differs = drift
    raw = {"version": version, "checked": checked, "differs": differs,
           "action_needed": bool(differs)}
    if not differs:
        return _row(surface, CURRENT,
                    f"{checked} skill(s) match the {ssot} text (Cowork labels it {version}; "
                    "the label can lag, the text is what runs)", raw=raw)
    return _row(surface, MANUAL_REQUIRED,
                f"{len(differs)} of {checked} skill(s) differ from the {ssot} text "
                f"(Cowork labels it {version}): {', '.join(differs)}",
                remediation=_UPDATE_STEPS, raw=raw)


# --------------------------------------------------------------------------
# Claude Desktop's running brain-mcp servers. A Python process keeps the code
# it imported at start, so after `brain update` reinstalls the engine every
# server Desktop already started still serves the OLD engine until Desktop is
# quit and reopened. Measured 2026-10-04: 8 servers started 22:30, engine
# reinstalled 23:15, nothing reported it.
# --------------------------------------------------------------------------

def _ps_rows() -> Optional[list[tuple[int, float, str]]]:
    """(pid, start epoch, command) for every process, or None where `ps` with
    `lstart` is unavailable (Windows)."""
    import datetime
    import os
    import subprocess
    import sys

    if sys.platform == "win32":
        return None
    try:
        out = subprocess.run(["ps", "-axo", "pid=,lstart=,command="], capture_output=True,
                             text=True, timeout=15, env={**os.environ, "LC_ALL": "C"}).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 6)
        if len(parts) < 7:
            continue
        try:
            start = datetime.datetime.strptime(" ".join(parts[1:6]), "%a %b %d %H:%M:%S %Y")
            rows.append((int(parts[0]), start.timestamp(), parts[6]))
        except ValueError:
            continue
    return rows


def _engine_install(command: str) -> Optional[tuple[float, str, bool]]:
    """(install time, version, guide support) of the engine a `<venv>/bin/brain-mcp` runs."""
    for stamp in sorted(Path(command).parent.parent.glob("lib/python*/site-packages/brain/_version.py")):
        match = re.search(r'__version__\s*=\s*"([^"]+)"', stamp.read_text(encoding="utf-8"))
        guides = (stamp.parent / "mcp_tools/skill_guide.py").is_file()
        return stamp.stat().st_mtime, (match.group(1) if match else "?"), guides
    return None


def check_mcp_server_code(config_path: Optional[Path] = None,
                          ps_rows: Optional[list[tuple[int, float, str]]] = None) -> list[dict]:
    """One row per brain-mcp command Desktop launches: are its running
    servers newer than the engine they would load today? Never gating — a
    Desktop restart must not hold `brain update` or CI hostage."""
    import datetime

    from ..setup import connect as _connect

    data = _read_json(config_path or _connect.claude_desktop_config_path()) or {}
    commands = sorted({str((e or {}).get("command")) for e in (data.get("mcpServers") or {}).values()
                       if "brain-mcp" in str((e or {}).get("command", ""))})
    procs = _ps_rows() if ps_rows is None else ps_rows
    rows = []
    for command in commands:
        surface = f"Claude Desktop Brainiac servers ({command})"
        installed = _engine_install(command)
        if procs is None or installed is None:
            rows.append(_row(surface, NOT_DETECTABLE, "cannot read the running servers or the "
                             "engine they load on this platform", raw={"action_needed": False}))
            continue
        at, version, guides = installed
        when = datetime.datetime.fromtimestamp(at).strftime("%Y-%m-%d %H:%M")
        # Desktop runs each server under its `disclaimer --pgroup --` helper,
        # which carries the same command line: count the server, not the
        # wrapper too (it read "16 processes" for 8 servers, 2026-10-11).
        starts = [start for _pid, start, cmd in procs
                  if command in cmd and "/Helpers/disclaimer " not in cmd]
        old = [s for s in starts if s < at]
        if not starts:
            rows.append(_row(surface, NOT_DETECTABLE,
                             f"none running — Claude Desktop will load {version} when it starts them",
                             raw={"action_needed": False}))
        elif old and guides:
            # Since 0.25.1 a running server hands each tool call to the installed engine
            # (update/desk.py). The old text named only guides, and was read as "restart
            # Claude Desktop" (2026-12-18), so the row says plainly that none is needed.
            rows.append(_row(surface, NOT_DETECTABLE,
                             f"{len(old)} of {len(starts)} running server(s) started before the "
                             f"{version} install ({when}). No restart needed: since 0.25.1 "
                             "each tool call runs on the installed engine.",
                             raw={"action_needed": False, "version": version, "predate_install": len(old)}))
        elif old:
            rows.append(_row(surface, MANUAL_REQUIRED,
                             f"{len(old)} of {len(starts)} running server(s) started before the "
                             f"engine was installed ({version}, {when}) — they still serve the old code",
                             remediation="quit Claude Desktop completely (Cmd+Q) and reopen it",
                             raw={"action_needed": True, "version": version}))
        else:
            rows.append(_row(surface, CURRENT,
                             f"{len(starts)} running server(s), all started after the engine "
                             f"install ({version}, {when})", raw={"action_needed": False}))
    return rows
