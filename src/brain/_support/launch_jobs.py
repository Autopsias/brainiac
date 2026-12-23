"""Recognize existing, host-owned macOS hourly jobs even after a vault move."""
from __future__ import annotations

import contextlib
import hashlib
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

from xml.parsers.expat import ExpatError

from .mount_rules import proven_off_all_mounts
from .vault_paths import real_key, vault_slug8


_LABEL_RE = re.compile(r"com\.brainiac\.nightly\.[a-f0-9]{8}")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_PLIST_KEYS = frozenset({
    "Label", "ProgramArguments", "EnvironmentVariables",
    "StartInterval", "StartCalendarInterval",
    "StandardOutPath", "StandardErrorPath", "RunAtLoad", "Disabled",
})
_ALLOWED_ENV_KEYS = frozenset({
    "BRAIN_VAULT", "BRAIN_BIN", "BRAIN_LOG_DIR", "BRAIN_WORKSPACE_SWEEP_DIRS",
    "BRAIN_APP_DATA_DIR", "BRAIN_NO_AUTO_UPDATE",
    "BRAIN_AUDIT_KEYCHAIN_SERVICE", "BRAIN_AUDIT_KEYCHAIN_ACCOUNT",
    "BRAIN_ENCRYPTION_KEYCHAIN_SERVICE", "BRAIN_ENCRYPTION_KEYCHAIN_ACCOUNT",
    "BRAIN_INDEX_DIR", "BRAINIAC_HOME", "BRAIN_RUNTIME_DIR",
    "BRAIN_NO_LEGACY_KEYSTORE", "BRAIN_LAUNCH_AGENTS_DIR",
    "BRAIN_NOTIFY", "BRAIN_DELIVERABLES_DIR",
})
_ABS_ENV_KEYS = frozenset({
    "BRAIN_VAULT", "BRAIN_BIN", "BRAIN_LOG_DIR", "BRAIN_APP_DATA_DIR",
    "BRAIN_INDEX_DIR", "BRAINIAC_HOME", "BRAIN_RUNTIME_DIR",
    "BRAIN_DELIVERABLES_DIR", "BRAIN_LAUNCH_AGENTS_DIR",
})
_CAL_KEYS = frozenset({"Minute", "Hour", "Day", "Weekday", "Month"})
_BLOCKED_PRINT_ENV_PREFIXES = ("DYLD_", "LD_", "BASH_FUNC_")
_BLOCKED_PRINT_ENV_KEYS = frozenset({"BASH_ENV", "ENV", "PYTHONPATH", "PYTHONSTARTUP", "SHELLOPTS", "IFS", "PS4", "CDPATH"})
_MAX_JOB_FILE_BYTES = 1_048_576
_OPEN_RO_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_OPEN_DIR_FLAGS = _OPEN_RO_FLAGS | getattr(os, "O_DIRECTORY", 0)


def _launch_agents_root(directory=None) -> Path:
    folder = directory or os.environ.get("BRAIN_LAUNCH_AGENTS_DIR")
    return Path(folder).expanduser() if folder else Path.home() / "Library/LaunchAgents"


def _valid_plist_env(env: Any) -> bool:
    if not isinstance(env, dict) or not (set(env.keys()) <= _ALLOWED_ENV_KEYS):
        return False
    for k, v in env.items():
        if not isinstance(v, str) or "\x00" in v:
            return False
        if k in _ABS_ENV_KEYS and v and not Path(v).is_absolute():
            return False
    return True


def _valid_calendar_interval(val: Any) -> bool:
    items = [val] if isinstance(val, dict) else (val if isinstance(val, list) and val else None)
    if items is None:
        return False
    return all(
        isinstance(item, dict) and item and set(item.keys()) <= _CAL_KEYS
        and all(isinstance(v, int) and not isinstance(v, bool) for v in item.values())
        for item in items
    )


def _valid_plist_contract(data: dict[str, Any], label: str) -> bool:
    """Closed-allowlist check: rejects Program, BundleProgram, unknown keys, and poisoned env."""
    if not (set(data.keys()) <= _ALLOWED_PLIST_KEYS) or data.get("Label") != label:
        return False
    args = data.get("ProgramArguments")
    if not (isinstance(args, list) and len(args) == 2 and args[0] == "/bin/bash"
            and isinstance(args[1], str) and "\x00" not in args[1]
            and Path(args[1]).is_absolute() and Path(args[1]).name == "brain-brief.sh"):
        return False
    if not _valid_plist_env(data.get("EnvironmentVariables")):
        return False
    if "StartInterval" in data:
        si = data["StartInterval"]
        if isinstance(si, bool) or not isinstance(si, int) or si <= 0:
            return False
    if "StartCalendarInterval" in data and not _valid_calendar_interval(data["StartCalendarInterval"]):
        return False
    if any(bkey in data and not isinstance(data[bkey], bool) for bkey in ("RunAtLoad", "Disabled")):
        return False
    return all(
        isinstance(data[pkey], str) and data[pkey] and "\x00" not in data[pkey] and Path(data[pkey]).is_absolute()
        for pkey in ("StandardOutPath", "StandardErrorPath") if pkey in data
    )


def _parse_plist_for_vault(
    path: Path, raw_bytes: bytes, target_vault: str, target_slug: str,
) -> tuple[str, dict[str, Any] | None]:
    """Validate one plist's exact bytes against Brainiac's closed-allowlist LaunchAgent contract."""
    if not _LABEL_RE.fullmatch(path.stem):
        return "other", None
    same_label = path.stem == f"com.brainiac.nightly.{target_slug}"
    try:
        data = plistlib.loads(raw_bytes)
        if not isinstance(data, dict):
            return ("untrusted", None) if same_label else ("other", None)
        env = data.get("EnvironmentVariables")
        raw_vault = env.get("BRAIN_VAULT") if isinstance(env, dict) else None
        same_vault = (isinstance(raw_vault, str) and "\x00" not in raw_vault
                      and Path(raw_vault).is_absolute() and real_key(Path(raw_vault)) == target_vault)
        if not same_vault and not same_label:
            return "other", None
        if not same_vault or not _valid_plist_contract(data, path.stem):
            return "untrusted", None
        return ("disabled", data) if data.get("Disabled") is True else ("matched", data)
    except (ExpatError, plistlib.InvalidFileException):
        return ("corrupt", None) if same_label else ("other", None)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        return ("untrusted", None) if same_label else ("other", None)


def _read_fd_owned_regular(fd: int, *, max_bytes: int = _MAX_JOB_FILE_BYTES) -> tuple[os.stat_result, bytes] | None:
    """Verify an already-open descriptor is a regular, host-owned, non-group/world-writable file and read it."""
    try:
        info = os.fstat(fd)
        uid = os.getuid() if hasattr(os, "getuid") else None
        if not stat.S_ISREG(info.st_mode) or (uid is not None and info.st_uid != uid) or (info.st_mode & 0o022):
            return None
        if info.st_size > max_bytes:
            return None
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read(max_bytes + 1)
        return (info, data) if len(data) <= max_bytes else None
    except OSError:
        return None


def _read_owned_local_plist(path: Path) -> bytes | None:
    """Non-blocking single-open O_NOFOLLOW read of a regular, host-owned, non-group/world-writable file."""
    try:
        fd = os.open(str(path), _OPEN_RO_FLAGS)
    except OSError:
        return None
    try:
        res = _read_fd_owned_regular(fd)
        return res[1] if res is not None else None
    finally:
        os.close(fd)


def _matches(path: Path, vault: str) -> bool:
    """Never use data from the workspace to choose a launchd label or command."""
    if not re.fullmatch(r"com\.brainiac\.nightly\.[a-f0-9]{8}", path.stem):
        return False
    raw = _read_owned_local_plist(path)
    if raw is None:
        return False
    status, _ = _parse_plist_for_vault(path, raw, vault, vault_slug8(vault))
    return status == "matched"


def matching_jobs(vault, directory=None) -> list[Path]:
    """Read only Brainiac LaunchAgents. An empty list never authorizes registration."""
    if sys.platform != "darwin" or not vault:
        return []
    folder = directory or os.environ.get("BRAIN_LAUNCH_AGENTS_DIR")
    root = Path(folder).expanduser() if folder else Path.home() / "Library/LaunchAgents"
    target = real_key(Path(vault).expanduser())
    return [p for p in root.glob("com.brainiac.nightly.*.plist") if _matches(p, target)]


def _dir_stat_trusted(info: os.stat_result, uid: int | None, *, is_leaf: bool) -> bool:
    if not stat.S_ISDIR(info.st_mode):
        return False
    if uid is not None and info.st_uid not in ((uid,) if is_leaf else (0, uid)):
        return False
    if info.st_mode & 0o022:
        return (not is_leaf) and info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
    return True


def _open_trusted_dir_chain(canon_parent: Path) -> int | None:
    """Walk ``canon_parent`` from root via dir_fd + O_NOFOLLOW + fstat; caller closes returned fd."""
    parts = canon_parent.parts
    if not parts or not canon_parent.anchor:
        return None
    uid = os.getuid() if hasattr(os, "getuid") else None
    try:
        cur_fd = os.open(canon_parent.anchor, _OPEN_DIR_FLAGS)
    except OSError:
        return None
    try:
        if not _dir_stat_trusted(os.fstat(cur_fd), uid, is_leaf=(len(parts) == 1)):
            os.close(cur_fd)
            return None
        for idx, segment in enumerate(parts[1:], start=1):
            if segment in ("", ".", "..") or "\x00" in segment:
                os.close(cur_fd)
                return None
            nxt_fd = os.open(segment, _OPEN_DIR_FLAGS, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = nxt_fd
            if not _dir_stat_trusted(os.fstat(cur_fd), uid, is_leaf=(idx == len(parts) - 1)):
                os.close(cur_fd)
                return None
        return cur_fd
    except OSError:
        with contextlib.suppress(OSError):
            os.close(cur_fd)
        return None


def _open_pinned_owned_file(path: Path, vault: str | Path) -> tuple[int, os.stat_result, bytes, Path] | None:
    """Open a host-owned, non-symlink, off-mount regular file via trusted dir_fd chain; caller closes fd."""
    try:
        name = path.name
        if (not path.is_absolute() or name in ("", ".", "..") or "/" in name or "\x00" in name
                or path.is_symlink() or path.parent.is_symlink()):
            return None
        canon_parent = path.parent.resolve()
        canon = canon_parent / name
        if proven_off_all_mounts(canon, vault, what="scheduled job file") != canon:
            return None
        if proven_off_all_mounts(canon_parent, vault, what="scheduled job directory") != canon_parent:
            return None
    except (OSError, ValueError):
        return None
    dfd = _open_trusted_dir_chain(canon_parent)
    if dfd is None:
        return None
    try:
        fd = os.open(name, _OPEN_RO_FLAGS, dir_fd=dfd)
    except OSError:
        return None
    finally:
        os.close(dfd)
    res = _read_fd_owned_regular(fd)
    if res is None:
        os.close(fd)
        return None
    return fd, res[0], res[1], canon


def _matches_pinned(path: Path, vault: str | Path, pinned: os.stat_result, expected_sha: str) -> bool:
    opened = _open_pinned_owned_file(path, vault)
    if opened is None:
        return False
    fd, info, data, _ = opened
    os.close(fd)
    return (info.st_dev == pinned.st_dev and info.st_ino == pinned.st_ino
            and hashlib.sha256(data).hexdigest() == expected_sha)


def _regular_owned_bytes(path: Path, vault: str | Path) -> tuple[bytes, int] | None:
    """Read a host-owned, non-symlink, off-mount regular file safely via dir_fd + O_NOFOLLOW."""
    opened = _open_pinned_owned_file(path, vault)
    if opened is None:
        return None
    fd, info, data, _ = opened
    os.close(fd)
    return data, stat.S_IMODE(info.st_mode)


def _run_launchctl(cmd: list[str], *, run: Any = None, timeout: int = 10) -> Any:
    if run is not None:
        return run(cmd, timeout=timeout)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def launchd_disabled_state(label: str, *, run: Any = None) -> str:
    """Return ``disabled``, ``enabled``, or ``unknown`` from macOS ``launchctl print-disabled``."""
    if sys.platform != "darwin":
        return "unknown"
    try:
        proc = _run_launchctl(["/bin/launchctl", "print-disabled", f"gui/{os.getuid()}"], run=run, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if getattr(proc, "returncode", 1) != 0:
        return "unknown"
    out = getattr(proc, "stdout", "") or ""
    if "disabled services" not in out.lower():
        return "unknown"
    pat = re.compile(rf'^\s*"{re.escape(label)}"\s*=>\s*(disabled|true)\s*$', re.MULTILINE | re.IGNORECASE)
    return "disabled" if pat.search(out) else "enabled"


def _scan_mac_plists(
    root: Path, vault: str | Path, target: str, slug: str,
) -> tuple[list[tuple[Path, bytes, int, dict[str, Any]]], bool, bool, bool]:
    expected_label = f"com.brainiac.nightly.{slug}"
    matched: list[tuple[Path, bytes, int, dict[str, Any]]] = []
    saw_disabled = False
    saw_redirected = False
    saw_corrupt = False
    for plist_path in sorted(root.glob("com.brainiac.nightly.*.plist")):
        if not re.fullmatch(r"com\.brainiac\.nightly\.[a-f0-9]{8}", plist_path.stem):
            continue
        def_read = _regular_owned_bytes(plist_path, vault)
        if def_read is None:
            saw_redirected = saw_redirected or (plist_path.stem == expected_label)
            continue
        def_bytes, def_mode = def_read
        kind, job = _parse_plist_for_vault(plist_path, def_bytes, target, slug)
        if kind == "matched" and job is not None:
            matched.append((plist_path, def_bytes, def_mode, job))
        elif kind == "disabled":
            saw_disabled = True
        elif kind == "untrusted":
            saw_redirected = True
        elif kind == "corrupt":
            saw_corrupt = True
    return matched, saw_disabled, saw_redirected, saw_corrupt


def inspect_mac_job(
    vault: str | Path, directory=None, *, run: Any = None,
) -> tuple[str, dict[str, Any] | None]:
    """Single-read trust + pause inspection of one macOS vault LaunchAgent and its runner."""
    if sys.platform != "darwin" or not vault:
        return "unknown", None
    folder = directory or os.environ.get("BRAIN_LAUNCH_AGENTS_DIR")
    root = Path(folder).expanduser() if folder else Path.home() / "Library/LaunchAgents"
    if not root.is_dir():
        return "not_installed", None
    target, slug = real_key(Path(vault).expanduser()), vault_slug8(vault)
    matched, saw_disabled, saw_redirected, saw_corrupt = _scan_mac_plists(root, vault, target, slug)
    if len(matched) > 1:
        return "unknown", None
    if not matched:
        if saw_disabled:
            return "paused", None
        if saw_redirected:
            return "redirected", None
        return ("unknown", None) if saw_corrupt else ("not_installed", None)
    plist_path, def_bytes, def_mode, job = matched[0]
    disabled_state = launchd_disabled_state(plist_path.stem, run=run)
    if disabled_state != "enabled":
        return ("paused" if disabled_state == "disabled" else "unknown"), None
    runner_path = Path(job["ProgramArguments"][1])
    run_read = _regular_owned_bytes(runner_path, vault)
    if run_read is None:
        return "redirected", None
    run_bytes, run_mode = run_read
    def_sha, run_sha = hashlib.sha256(def_bytes).hexdigest(), hashlib.sha256(run_bytes).hexdigest()
    fp = hashlib.sha256(f"{plist_path.stem}\0{def_sha}\0{run_sha}".encode("utf-8")).hexdigest()
    return "installed", {
        "vault_slug": slug, "label": plist_path.stem,
        "definition_path": plist_path, "definition_sha256": def_sha, "definition_mode": def_mode,
        "runner_path": runner_path, "runner_sha256": run_sha, "runner_mode": run_mode,
        "fingerprint": fp,
    }


def trusted_mac_job_spec(
    vault: str | Path, directory=None, *, run: Any = None,
) -> dict[str, Any] | None:
    """Return trusted definition + runner paths and digests for one enabled macOS vault job."""
    status, spec = inspect_mac_job(vault, directory=directory, run=run)
    return spec if status == "installed" else None


def _extract_brace_block(text: str, header: str) -> list[str] | None:
    out: list[str] = []
    inside = False
    for raw in text.splitlines():
        s = raw.strip()
        if not inside:
            if s == f"{header} = {{":
                inside = True
            continue
        if s == "}":
            return out
        if s:
            out.append(s)
    return None


def _print_env_ok(stdout: str, env: dict[str, Any]) -> bool:
    for entry in _extract_brace_block(stdout, "environment") or []:
        if " => " not in entry:
            continue
        k, v = entry.split(" => ", 1)
        if k in _BLOCKED_PRINT_ENV_KEYS or k.startswith(_BLOCKED_PRINT_ENV_PREFIXES):
            return False
        if k.startswith("BRAIN_") and env.get(k) != v:
            return False
    return True


def _print_matches_job(stdout: str, job: dict[str, Any], def_canon: Path, run_canon: Path) -> bool:
    lines = {line.strip() for line in stdout.splitlines()}
    if {line for line in lines if line.startswith("program = ")} != {"program = /bin/bash"}:
        return False
    path_lines = {line for line in lines if line.startswith("path = ")}
    if path_lines and path_lines != {f"path = {def_canon}"}:
        return False
    expected_runners = {str(run_canon), str(job["ProgramArguments"][1])}
    arg_block = _extract_brace_block(stdout, "arguments")
    if arg_block is not None:
        if len(arg_block) != 2 or arg_block[0] != "/bin/bash" or arg_block[1] not in expected_runners:
            return False
    elif not (expected_runners & lines):
        return False
    env = job["EnvironmentVariables"]
    if {line for line in lines if line.startswith("BRAIN_VAULT => ")} != {f"BRAIN_VAULT => {env['BRAIN_VAULT']}"}:
        return False
    plist_bin = env.get("BRAIN_BIN")
    expected_bins = {f"BRAIN_BIN => {plist_bin}"} if (isinstance(plist_bin, str) and plist_bin) else set()
    if {line for line in lines if line.startswith("BRAIN_BIN => ")} != expected_bins:
        return False
    if "StartInterval" in job:
        iv_lines = {line for line in lines if line.startswith("run interval = ")}
        if iv_lines != {f"run interval = {job['StartInterval']} seconds"}:
            return False
    return _print_env_ok(stdout, env)


def _bootout_service(domain: str, label: str, *, run: Any = None) -> None:
    try:
        _run_launchctl(["/bin/launchctl", "bootout", f"{domain}/{label}"], run=run, timeout=15)
    except (OSError, subprocess.SubprocessError):
        pass


def _bootstrap_service(domain: str, definition: Path, *, run: Any = None) -> Any:
    """``launchctl bootstrap``, retried for up to 5 s on error 5.

    ``bootout`` returns before launchd has finished stopping the job, and a load
    in that window fails with "5: Input/output error". An undo that hit it left
    the hourly job unloaded (3 of 16 runs on a loaded Mac, 2026-12-22).
    """
    for attempt in range(11):
        boot = _run_launchctl(["/bin/launchctl", "bootstrap", domain, str(definition)], run=run, timeout=15)
        if getattr(boot, "returncode", 1) != 5 or attempt == 10:
            break
        time.sleep(0.5)
    return boot


def _is_not_found_print(proc: Any) -> bool:
    if getattr(proc, "returncode", None) == 113:
        return True
    msg = ((getattr(proc, "stderr", "") or "") + "\n" + (getattr(proc, "stdout", "") or "")).lower()
    return "could not find" in msg or "not found" in msg


def _atomic_write_owned(path: Path, data: bytes, raw_mode: int, vault: str | Path) -> bool:
    mode = raw_mode & 0o7777
    if (mode & 0o6022) or (mode & 0o400) == 0:
        return False
    try:
        if path.is_symlink() or path.parent.is_symlink():
            return False
        canon = path.parent.resolve() / path.name
        if proven_off_all_mounts(canon, vault, what="scheduled job file") != canon:
            return False
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    except (OSError, ValueError):
        return False
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, canon)
        return True
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        return False


def _verified_runner_canon(raw_path: str, vault: str | Path) -> Path | None:
    opened = _open_pinned_owned_file(Path(raw_path), vault)
    if opened is None:
        return None
    os.close(opened[0])
    return opened[3]


def _validate_previous_service(
    label: str, plist_path: Path, runner_path: Path, vault: str | Path, def_canon: Path,
    def_stat: os.stat_result, run_stat: os.stat_result, def_sha: str, run_sha: str,
    previous_definition: tuple[bytes, int, str] | None,
    previous_runner: tuple[bytes, int, str] | None,
) -> tuple[bytes, int, dict[str, Any], Path] | None:
    if previous_definition is None:
        return None
    prev_bytes, prev_mode, prev_sha = previous_definition
    if (hashlib.sha256(prev_bytes).hexdigest() != prev_sha
            or not _matches_pinned(plist_path, vault, def_stat, def_sha)
            or not _matches_pinned(runner_path, vault, run_stat, run_sha)):
        return None
    if previous_runner is not None and hashlib.sha256(previous_runner[0]).hexdigest() != previous_runner[2]:
        return None
    kind, prev_job = _parse_plist_for_vault(
        def_canon, prev_bytes, real_key(Path(vault).expanduser()), vault_slug8(vault),
    )
    if kind != "matched" or prev_job is None or prev_job.get("Label") != label:
        return None
    prev_run_canon = _verified_runner_canon(prev_job["ProgramArguments"][1], vault)
    return (prev_bytes, prev_mode, prev_job, prev_run_canon) if prev_run_canon is not None else None


def _restore_previous_service(
    domain: str, label: str, plist_path: Path, runner_path: Path, vault: str | Path,
    def_canon: Path, run_canon: Path, def_stat: os.stat_result, run_stat: os.stat_result,
    def_sha: str, run_sha: str, run_bytes: bytes,
    previous_definition: tuple[bytes, int, str] | None,
    previous_runner: tuple[bytes, int, str] | None, *, run: Any = None,
) -> bool:
    """Restore a previously verified Brainiac plist/runner and reload it if disk files stayed unchanged."""
    checked = _validate_previous_service(
        label, plist_path, runner_path, vault, def_canon,
        def_stat, run_stat, def_sha, run_sha, previous_definition, previous_runner,
    )
    if checked is None:
        return False
    prev_bytes, prev_mode, prev_job, prev_run_canon = checked
    if previous_runner is not None and (prev_run_canon != run_canon or previous_runner[0] != run_bytes):
        if not _atomic_write_owned(prev_run_canon, previous_runner[0], previous_runner[1], vault):
            return False
    if not _atomic_write_owned(def_canon, prev_bytes, prev_mode, vault):
        return False
    try:
        boot = _bootstrap_service(domain, def_canon, run=run)
        if getattr(boot, "returncode", 1) != 0:
            return False
        verify = _run_launchctl(["/bin/launchctl", "print", f"{domain}/{label}"], run=run, timeout=10)
        if getattr(verify, "returncode", 1) == 0 and _print_matches_job(
            getattr(verify, "stdout", "") or "", prev_job, def_canon, prev_run_canon,
        ):
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    _bootout_service(domain, label, run=run)
    return False


def _probe_loaded_state(
    domain: str, label: str, *, run: Any = None,
) -> tuple[bool, Any | None, str | None]:
    """Return ``(was_loaded, proc_or_none, error_or_none)`` before calling bootout."""
    try:
        pre = _run_launchctl(["/bin/launchctl", "print", f"{domain}/{label}"], run=run, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, None, f"launchctl print failed: {exc}"
    if getattr(pre, "returncode", 1) == 0:
        return True, pre, None
    if _is_not_found_print(pre):
        return False, pre, None
    return False, pre, f"launchctl print returned unexpected status {getattr(pre, 'returncode', 1)}"


def _verify_bootstrapped_job(
    domain: str, label: str, plist_path: Path, runner_path: Path, vault: str | Path,
    def_canon: Path, run_canon: Path, def_stat: os.stat_result, run_stat: os.stat_result,
    job: dict[str, Any], def_sha: str, run_sha: str, *, run: Any = None,
) -> tuple[bool, str, bool]:
    """Return ``(ok, detail, may_restore_previous)`` after launchctl bootstrap succeeds."""
    try:
        verify = _run_launchctl(["/bin/launchctl", "print", f"{domain}/{label}"], run=run, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        _bootout_service(domain, label, run=run)
        return False, f"launchctl print failed: {exc}", True
    if getattr(verify, "returncode", 1) != 0:
        _bootout_service(domain, label, run=run)
        return False, "launchctl print verification failed", True
    if not _print_matches_job(getattr(verify, "stdout", "") or "", job, def_canon, run_canon):
        _bootout_service(domain, label, run=run)
        return False, "loaded launchd registration does not match restored definition", True
    if not (_matches_pinned(plist_path, vault, def_stat, def_sha)
            and _matches_pinned(runner_path, vault, run_stat, run_sha)):
        _bootout_service(domain, label, run=run)
        return False, "restored job files changed during launchctl bootstrap", False
    return True, "reloaded and verified", False


def _bootstrap_pinned_job(
    domain: str, label: str, plist_path: Path, runner_path: Path, vault: str | Path,
    def_canon: Path, run_canon: Path, def_stat: os.stat_result, run_stat: os.stat_result,
    job: dict[str, Any], def_sha: str, run_sha: str, run_bytes: bytes, *,
    previous_definition: tuple[bytes, int, str] | None = None,
    previous_runner: tuple[bytes, int, str] | None = None,
    run: Any = None,
) -> dict[str, Any]:
    # Non-owner UIDs and VM mounts cannot modify def_canon, run_canon, or any ancestor
    # (verified via dir_fd + O_NOFOLLOW + O_NONBLOCK + fstat walk and proven_off_all_mounts).
    # Public macOS launchctl(1) accepts only a filesystem path for `bootstrap` (no fd,
    # /dev/fd, or stdin); per `launchctl help`, any same-UID process already has direct
    # authority to modify gui/<uid> and ProgramArguments scripts. Callers serialize via
    # update.lock, and held-open fds block inode reuse for pre/post verification.
    if not (_matches_pinned(plist_path, vault, def_stat, def_sha)
            and _matches_pinned(runner_path, vault, run_stat, run_sha)):
        return {"ok": False, "detail": "restored job files changed before launchctl bootout", "previous_restored": True}
    was_loaded, pre_proc, probe_err = _probe_loaded_state(domain, label, run=run)
    if probe_err is not None:
        return {"ok": False, "detail": probe_err, "previous_restored": True}
    if (was_loaded and pre_proc is not None and previous_definition is not None
            and previous_definition[2] == def_sha
            and _print_matches_job(getattr(pre_proc, "stdout", "") or "", job, def_canon, run_canon)):
        if (_matches_pinned(plist_path, vault, def_stat, def_sha)
                and _matches_pinned(runner_path, vault, run_stat, run_sha)):
            return {"ok": True, "detail": "already loaded and verified"}
        return {"ok": False, "detail": "restored job files changed before verification completed", "previous_restored": True}
    def _fail(detail: str, *, allow_restore: bool) -> dict[str, Any]:
        prev_ok = (
            _restore_previous_service(
                domain, label, plist_path, runner_path, vault, def_canon, run_canon,
                def_stat, run_stat, def_sha, run_sha, run_bytes,
                previous_definition, previous_runner, run=run,
            )
            if (was_loaded and allow_restore) else False
        )
        return {"ok": False, "detail": detail, "previous_restored": prev_ok}

    if was_loaded:
        _bootout_service(domain, label, run=run)
        if not (_matches_pinned(plist_path, vault, def_stat, def_sha)
                and _matches_pinned(runner_path, vault, run_stat, run_sha)):
            return _fail("restored job files changed before launchctl bootstrap", allow_restore=True)

    try:
        boot = _bootstrap_service(domain, def_canon, run=run)
    except (OSError, subprocess.SubprocessError) as exc:
        _bootout_service(domain, label, run=run)
        return _fail(f"launchctl failed: {exc}", allow_restore=True)
    if getattr(boot, "returncode", 1) != 0:
        err = (getattr(boot, "stderr", "") or getattr(boot, "stdout", "") or "").strip()
        return _fail(f"launchctl reload failed: {err}", allow_restore=True)
    ok, detail, allow_restore = _verify_bootstrapped_job(
        domain, label, plist_path, runner_path, vault, def_canon, run_canon,
        def_stat, run_stat, job, def_sha, run_sha, run=run,
    )
    return {"ok": True, "detail": detail} if ok else _fail(detail, allow_restore=allow_restore)


def _validate_reload_args(label: str, def_sha: str, run_sha: str) -> tuple[Path | None, str | None]:
    if sys.platform != "darwin":
        return None, "not macOS"
    if not _LABEL_RE.fullmatch(label or ""):
        return None, "invalid launchd label"
    if not (_HEX64_RE.fullmatch(def_sha or "") and _HEX64_RE.fullmatch(run_sha or "")):
        return None, "expected job file SHA-256 digests are required"
    agents_root = _launch_agents_root(None)
    if agents_root.is_symlink():
        return None, "LaunchAgents directory is a symlink"
    return agents_root, None


def _reload_with_pinned_def(
    label: str, plist_path: Path, runner_path: Path, vault: str | Path, agents_root: Path,
    def_stat: os.stat_result, def_bytes: bytes, def_canon: Path,
    expected_definition_sha256: str, expected_runner_sha256: str, *,
    previous_definition: tuple[bytes, int, str] | None = None,
    previous_runner: tuple[bytes, int, str] | None = None,
    run: Any = None,
) -> dict[str, Any]:
    if def_canon.name != f"{label}.plist" or def_canon.parent != agents_root.resolve():
        return {"ok": False, "detail": "restored plist is outside the expected LaunchAgents directory"}
    if hashlib.sha256(def_bytes).hexdigest() != expected_definition_sha256:
        return {"ok": False, "detail": "restored plist digest mismatch"}
    kind, job = _parse_plist_for_vault(def_canon, def_bytes, real_key(Path(vault).expanduser()), vault_slug8(vault))
    if kind != "matched" or job is None or job.get("Label") != label:
        return {"ok": False, "detail": f"restored plist failed validation ({kind})"}
    opened_run = _open_pinned_owned_file(runner_path, vault)
    if opened_run is None:
        return {"ok": False, "detail": "restored runner failed ownership/off-mount check"}
    run_fd, run_stat, run_bytes, run_canon = opened_run
    try:
        if hashlib.sha256(run_bytes).hexdigest() != expected_runner_sha256:
            return {"ok": False, "detail": "restored runner digest mismatch"}
        plist_runner = Path(job["ProgramArguments"][1])
        if plist_runner.resolve() != run_canon or not _matches_pinned(plist_runner, vault, run_stat, expected_runner_sha256):
            return {"ok": False, "detail": "restored plist runner does not match pinned runner file"}
        disabled_state = launchd_disabled_state(label, run=run)
        if disabled_state != "enabled":
            reason = "paused_by_owner" if disabled_state == "disabled" else "scheduler_unknown"
            return {"ok": False, "reason": reason, "detail": f"refusing reload ({reason})"}
        return _bootstrap_pinned_job(
            f"gui/{os.getuid()}", label, plist_path, runner_path, vault,
            def_canon, run_canon, def_stat, run_stat, job,
            expected_definition_sha256, expected_runner_sha256, run_bytes,
            previous_definition=previous_definition, previous_runner=previous_runner, run=run,
        )
    finally:
        os.close(run_fd)


def reload_and_verify_mac_job(
    label: str, plist_path: Path, runner_path: Path, vault: str | Path, *,
    expected_definition_sha256: str, expected_runner_sha256: str,
    previous_definition: tuple[bytes, int, str] | None = None,
    previous_runner: tuple[bytes, int, str] | None = None,
    run: Any = None,
) -> dict[str, Any]:
    """Reload a restored macOS LaunchAgent WITHOUT ``-w`` (or deprecated ``load``).

    Verifies host ownership, off-mount location, closed plist contract, and SHA-256
    digests before any ``bootout``; restores a supplied verified prior service when
    ``bootstrap`` fails on unchanged files; and re-checks ``(st_dev, st_ino, sha256)``
    plus ``launchctl print`` afterward. Because macOS ``launchctl bootstrap`` takes a
    pathname rather than a descriptor, same-UID races remain inside the ``gui/<uid>``
    trust boundary (see ``launchctl help``).
    """
    agents_root, arg_err = _validate_reload_args(label, expected_definition_sha256, expected_runner_sha256)
    if arg_err is not None or agents_root is None:
        return {"ok": False, "detail": arg_err or "invalid reload arguments"}
    opened_def = _open_pinned_owned_file(plist_path, vault)
    if opened_def is None:
        return {"ok": False, "detail": "restored plist failed ownership/off-mount check"}
    def_fd, def_stat, def_bytes, def_canon = opened_def
    try:
        return _reload_with_pinned_def(
            label, plist_path, runner_path, vault, agents_root,
            def_stat, def_bytes, def_canon, expected_definition_sha256, expected_runner_sha256,
            previous_definition=previous_definition, previous_runner=previous_runner, run=run,
        )
    finally:
        os.close(def_fd)


def hourly_job_current(vault, home, expected_script: Path | None = None):
    """Check what launchd loaded, not just the file saved on disk. Keep login preferences."""
    matches = matching_jobs(vault)
    if len(matches) != 1:
        return False
    path = matches[0]
    try:
        raw_plist = _read_owned_local_plist(path)
        if raw_plist is None:
            return False
        job = plistlib.loads(raw_plist)
        script = Path(job["ProgramArguments"][1])
        raw_script = _read_owned_local_plist(script)
        if raw_script is None:
            return False
        engine = home / "venv/bin/brain"
        expected = expected_script or (Path(__file__).resolve().parents[1] / "_assets/scripts/brain-brief.sh")
        loaded = subprocess.check_output(
            ["/bin/launchctl", "print", f"gui/{os.getuid()}/{path.stem}"], text=True, timeout=5)
        lines = {line.strip() for line in loaded.splitlines()}
        required = {"program = /bin/bash", str(script), f"BRAIN_VAULT => {vault}",
                    "run interval = 3600 seconds"}
        bins = {line for line in lines if line.startswith("BRAIN_BIN => ")}
        default = home == Path.home() / ".brainiac" and not bins
        return (required <= lines and job["StartInterval"] == 3600
                and raw_script == expected.read_bytes() and engine.is_file()
                and (default or bins == {f"BRAIN_BIN => {engine}"})
                and job["EnvironmentVariables"].get("BRAIN_BIN", str(engine)) == str(engine))
    except (OSError, KeyError, TypeError, IndexError, ValueError, ExpatError,
            plistlib.InvalidFileException, subprocess.SubprocessError):
        return False
