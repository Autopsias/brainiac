#!/usr/bin/env python3
"""Independent local care check (CARE-03/04) — stdlib-only, outside the engine venv.
Detects an enrolled job stopped >2 awake hours without importing `brain`, reads
host-private connectivity (`update-lookup-state.json`) and repair handoff status."""
from __future__ import annotations

import argparse, contextlib, datetime, errno, hashlib, json, math, os
import plistlib, re, secrets, stat, subprocess, sys, tempfile, time, unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Generator, Iterable, cast

SCHEMA_VERSION, APP_NAME, OVERDUE_AWAKE_SECONDS = 1, "profile-a-brain", 2 * 3600
BUSY_ALERT_SKIPS, BUSY_RECENT_SECONDS, BUSY_GRACE_SECONDS = 6, 70 * 60, 6 * 3600
SAME_BOOT_SLACK, CLOCK_SKEW_SLACK, FUTURE_SLACK = 120, 120, 300
LEGACY_ROUND_TOLERANCE, STATE_LOCK_TIMEOUT_SECONDS = 0.001, 30.0
MAX_JSON_BYTES, MAX_TASK_XML_BYTES = 65536, 262144
REGISTRATION_FILE, SUCCESS_FILE, BUSY_FILE = "scheduled-registration.json", "scheduled-last-success.json", "scheduled-last-busy.json"
_WIN_TASK_NOT_FOUND = frozenset({0x80070002, 0x80070003, 0x8004130B})
_FRAC_RE = re.compile(r"(\.\d+)(?=[+-]\d\d:\d\d|Z|$)")
Clocks = Callable[[], "tuple[float, float] | None"]
PidAliveFn = Callable[[int], "bool | None"]
FlockHeldFn = Callable[[Path], "bool | None"]
JobStatusFn = Callable[[Path, str], "tuple[str, float | None]"]
def _utc_iso(epoch: float) -> str:
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None
def _parse_iso_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = _FRAC_RE.sub(lambda m: (m.group(1) + "000000")[:7], value.strip(), count=1)
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return (dt.replace(tzinfo=datetime.timezone.utc) if dt.tzinfo is None else dt).timestamp()
def _no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate key in JSON object")
    return out
def _reject_json_const(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")
def _path_present(path: Path) -> bool:
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
def _read_bounded_regular(path: Path) -> tuple[bytes | None, os.stat_result | None, str | None]:
    """Read a small regular file via one no-follow non-blocking open."""
    try:
        if path.is_symlink():
            return None, None, "unsafe_file"
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None, None, "missing"
    except OSError as exc:
        return None, None, ("unsafe_file" if exc.errno == getattr(errno, "ELOOP", -1) else "unreadable")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_JSON_BYTES:
            return None, None, "unsafe_file"
        with os.fdopen(fd, "rb", closefd=False) as fh:
            buf = fh.read(MAX_JSON_BYTES + 1)
        return (None, None, "unsafe_file") if len(buf) > MAX_JSON_BYTES else (buf, info, None)
    except OSError:
        return None, None, "unreadable"
    finally:
        os.close(fd)
def _read_plain_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    buf, _, err = _read_bounded_regular(path)
    if err is not None or buf is None:
        return None, err
    try:
        data = json.loads(buf.decode("utf-8"), object_pairs_hook=_no_dup_pairs, parse_constant=_reject_json_const)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        return None, ("unreadable" if isinstance(exc, UnicodeDecodeError) else "malformed")
    return (data, None) if isinstance(data, dict) else (None, "malformed")
def _real_key(path: str | Path) -> str:
    return unicodedata.normalize("NFC", os.path.realpath(os.path.expanduser(str(path))))
def _same_tree_entry(path: Path, root: Path) -> bool:
    try:
        r_stat = root.stat()
    except OSError:
        return False
    for part in (path, *path.parents):
        with contextlib.suppress(OSError):
            if os.path.samestat(part.stat(), r_stat):
                return True
    return False
def _paths_overlap(a: Path, b: Path) -> bool:
    x, y = Path(_real_key(a)), Path(_real_key(b))
    return x == y or x in y.parents or y in x.parents or _same_tree_entry(x, y) or _same_tree_entry(y, x)
def _overlaps_any(candidate: Path, roots: Iterable[Path]) -> bool:
    return any(_paths_overlap(candidate, r) for r in roots)
def _proven_off_roots(base: Path, child: str | None, roots: Iterable[Path]) -> Path | None:
    rlist = list(roots)
    if _overlaps_any(base, rlist):
        return None
    if child is None:
        return base
    target = base / child
    try:
        return None if target.is_symlink() or _overlaps_any(target, rlist) else target
    except OSError:
        return None
def _dedupe_paths(paths: Iterable[Path]) -> list[Path]:
    out, seen = [], set()
    for p in paths:
        if (key := _real_key(p)) not in seen:
            seen.add(key)
            out.append(Path(key))
    return out
def _base_vm_roots(vault_hints: Iterable[Path]) -> list[Path]:
    """Host-declared VM-visible roots only; never inspect writable workspace markers or symlinks."""
    roots = [Path(hint).expanduser() for hint in vault_hints]
    roots.extend(Path(p.strip()).expanduser() for p in os.environ.get("BRAIN_WORKSPACE_ROOT", "").split(os.pathsep) if p.strip())
    if raw_rt := os.environ.get("BRAIN_RUNTIME_DIR", "").strip():
        roots.append(Path(raw_rt).expanduser())
    return _dedupe_paths(roots)

def vault_slug8(vault: Path) -> str:
    return hashlib.sha256(str(Path(vault).expanduser().resolve()).encode("utf-8")).hexdigest()[:8]

def brainiac_home() -> Path:
    ov = os.environ.get("BRAINIAC_HOME", "").strip()
    return Path(ov).expanduser() if ov else Path.home() / ".brainiac"

def app_data_base() -> Path:
    if ov := os.environ.get("BRAIN_APP_DATA_DIR", "").strip():
        return Path(ov).expanduser()
    if sys.platform.startswith("win"):
        return Path(os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")) / APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path(os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")) / APP_NAME
def _parse_registry_entry(entry: Any) -> tuple[list[Path], str | None] | None:
    if not isinstance(entry, dict):
        return None
    paths, vp = [], None
    for key in ("vault_path", "workspace_path"):
        if key not in entry:
            continue
        raw = entry[key]
        if not isinstance(raw, str) or not raw.strip() or "\x00" in raw or not Path(raw).expanduser().is_absolute():
            return None
        paths.append(Path(raw).expanduser())
        vp = raw if key == "vault_path" else vp
    return (paths, vp) if paths else None
def _load_registry_and_roots(vault_hints: Iterable[Path] = ()) -> tuple[dict[str, dict[str, Any]], str, list[Path]]:
    """Load host entries and ALL VM-visible roots, failing closed on corruption or overlap."""
    base_roots, home = _base_vm_roots(vault_hints), brainiac_home()
    home_overlaps = _overlaps_any(home, base_roots)
    if _path_present(home) and home_overlaps:
        return {}, "unsafe_home", base_roots
    doc, err = _read_plain_json(home / "workspaces.json")
    if err == "missing":
        return {}, ("missing_unsafe_home" if home_overlaps else "missing"), base_roots
    if err is not None or doc is None or not isinstance(doc.get("entries"), list):
        return {}, "malformed", base_roots
    by_key, all_roots = {}, list(base_roots)
    for entry in doc["entries"]:
        if (parsed := _parse_registry_entry(entry)) is None:
            return {}, "malformed", _dedupe_paths(all_roots)
        epaths, vp = parsed
        all_roots.extend(epaths)
        if vp is not None and entry.get("target") == "host":
            by_key[_real_key(Path(vp).expanduser())] = entry
    deduped = _dedupe_paths(all_roots)
    return ({}, "unsafe_home", deduped) if _overlaps_any(home, deduped) else (by_key, "ok", deduped)
def _resolve_forbidden_roots(vault: Path, roots: Iterable[Path] | None) -> list[Path] | None:
    if roots is not None:
        return _dedupe_paths([*roots, *_base_vm_roots([vault])])
    _, state, loaded = _load_registry_and_roots([vault])
    return loaded if state in ("ok", "missing", "missing_unsafe_home") else None

def host_private_base(vault: Path, child: str | None = None, *, roots: Iterable[Path] | None = None) -> Path | None:
    if (checked := _resolve_forbidden_roots(vault, roots)) is None:
        return None
    if ov := os.environ.get("BRAIN_INDEX_DIR", "").strip():
        if (cand := _proven_off_roots(Path(ov).expanduser(), child, checked)) is not None:
            return cand
    return _proven_off_roots(app_data_base(), child, checked)

def vault_care_state_dir(vault: Path, *, roots: Iterable[Path] | None = None) -> Path | None:
    """Host-private care state dir, or None if base/child overlaps any VM-visible root."""
    checked = _resolve_forbidden_roots(vault, roots)
    return None if checked is None else _proven_off_roots(app_data_base(), "autonomous-care", checked)

def system_clocks() -> tuple[float, float] | None:
    if sys.platform == "win32":
        import ctypes
        try:
            k32, unbiased = ctypes.windll.kernel32, ctypes.c_uint64(0)  # type: ignore[attr-defined]
            if not k32.QueryUnbiasedInterruptTime(ctypes.byref(unbiased)):
                return None
            k32.GetTickCount64.restype = ctypes.c_uint64
            total = int(k32.GetTickCount64()) / 1000.0
            return (min(unbiased.value / 10_000_000.0, total), total)
        except (AttributeError, OSError):
            return None
    pair = (("CLOCK_UPTIME_RAW", "CLOCK_MONOTONIC_RAW") if sys.platform == "darwin"
            else ("CLOCK_MONOTONIC", "CLOCK_BOOTTIME") if sys.platform.startswith("linux") else None)
    try:
        return None if pair is None else (time.clock_gettime(getattr(time, pair[0])), time.clock_gettime(getattr(time, pair[1])))
    except (AttributeError, OSError):
        return None
def _build_clock_sample(now: float, measured: tuple[float, float] | None) -> dict[str, float] | None:
    if measured is None or (a := _number(measured[0])) is None or (t := _number(measured[1])) is None:
        return None
    awake = max(0.0, a)
    return {"wall_epoch": float(now), "boot_epoch": float(now - max(awake, t)), "awake": float(awake)}

def clock_stamp(*, now: float | None = None, clocks: Clocks | None = None) -> dict[str, float] | None:
    s = _build_clock_sample(time.time() if now is None else now, (clocks or system_clocks)())
    return None if s is None else {"boot_epoch": s["boot_epoch"], "awake": s["awake"]}
def _tracker_dict(epoch: float, acc: float, boot: float, lo_p: float, hi_p: float, la: float, lt: float) -> dict[str, Any]:
    return {"anchor_epoch": float(epoch), "anchor_exact": True, "accumulated_prior_boots": float(acc),
            "boot_epoch": float(boot), "boot_anchor_awake_lower": float(lo_p), "boot_anchor_awake_upper": float(hi_p),
            "last_boot_awake": float(la), "last_boot_total": float(lt)}
def _parse_tracker(raw: Any, epoch: float) -> tuple[float, float, float, float, float, float] | None:
    if not isinstance(raw, dict):
        return None
    vals = [_number(raw.get(k)) for k in ("anchor_epoch", "accumulated_prior_boots", "boot_epoch", "boot_anchor_awake_upper", "last_boot_awake")]
    if any(v is None for v in vals):
        return None
    ta, acc, boot, hi, last = cast("list[float]", vals)
    tol = 1e-9 if raw.get("anchor_exact") is True else LEGACY_ROUND_TOLERANCE
    if abs(ta - epoch) > tol or acc < 0 or hi < 0 or last < 0:
        return None
    lo, tot = _number(raw.get("boot_anchor_awake_lower")), _number(raw.get("last_boot_total"))
    return (acc, boot, min(hi, 0.0 if (lo is None or lo < 0) else lo), hi, last, max(last, tot) if tot is not None else last)
def _tighten_pre(lo: float, hi: float, sample: Any, epoch: float, boot_at: float, awake: float) -> tuple[float, float]:
    if not isinstance(sample, dict):
        return lo, hi
    sw, sb, sa = _number(sample.get("wall_epoch")), _number(sample.get("boot_epoch")), _number(sample.get("awake"))
    if sw is None or sw <= 0 or sb is None or abs(sb - boot_at) > SAME_BOOT_SLACK or sa is None or not (0 <= sa <= awake):
        return lo, hi
    skew = abs(boot_at - sb)
    hi = min(hi, sa + max(0.0, epoch - sw) + skew)
    if sw + skew <= epoch:
        lo = max(lo, sa)
    return min(lo, hi), hi
def _from_pre(lo_p: float, hi_p: float, awake: float, wall: float, prior: float = 0.0) -> tuple[float, float, float, float]:
    lo_p = max(0.0, min(hi_p, max(lo_p, awake - max(0.0, wall - prior))))
    lo = max(0.0, min(wall, prior + max(0.0, awake - hi_p)))
    return lo_p, hi_p, lo, min(wall, max(lo, prior + max(0.0, awake - lo_p)))
def _tighten_all(lo: float, hi: float, samples: Iterable[Any], epoch: float, boot_at: float, awake: float) -> tuple[float, float]:
    for sample in samples:
        lo, hi = _tighten_pre(lo, hi, sample, epoch, boot_at, awake)
    return lo, hi
def _compute_awake_state(
    epoch: float, *, now: float, measured: tuple[float, float] | None,
    stamp: Any = None, tracker: Any = None, last_clock_sample: Any = None, clock_samples: Iterable[Any] = (),
) -> tuple[float | None, float | None, bool, dict[str, Any] | None]:
    """Return ``(lower, upper, exact, next_tracker)`` with no wall-clock fallback.
    Without a stamp or prior same-boot sample, two-clock ``(awake, total)`` is
    identical for pre-epoch sleep (e.g. 6h sleep, 3h awake) and post-epoch sleep
    (3h sleep before, 3h sleep after). Matches ``scheduled.awake_seconds_since``
    (``tests/test_scheduled_first_run.py``): hold on ambiguous 2h spans; never alert on sleep."""
    prev_tr = tracker if isinstance(tracker, dict) else None
    if (sn := _build_clock_sample(now, measured)) is None:
        return None, None, False, prev_tr
    awake, boot_at = sn["awake"], sn["boot_epoch"]
    since_boot, wall = now - boot_at, max(0.0, now - epoch)
    samples = (last_clock_sample, *clock_samples)
    if isinstance(stamp, dict):
        sb, sa = _number(stamp.get("boot_epoch")), _number(stamp.get("awake"))
        if sb is not None and sa is not None and abs(sb - boot_at) <= SAME_BOOT_SLACK and 0 <= sa <= awake:
            el = min(wall, awake - sa)
            return el, el, True, _tracker_dict(epoch, 0.0, boot_at, sa, sa, awake, since_boot)
    prior, pre_lo, pre_hi, tr_boot, la, lt = 0.0, 0.0, min(awake, max(0.0, epoch - boot_at)), boot_at, awake, since_boot
    if (parsed := _parse_tracker(tracker, epoch)) is not None:
        acc, tb, tlo, thi, tlast, ttot = parsed
        rebooted = awake + 1.0 < tlast or (abs(tb - boot_at) > SAME_BOOT_SLACK and boot_at >= tb + ttot - SAME_BOOT_SLACK)
        if not rebooted:
            p_lo, p_hi, lo, hi = _from_pre(*_tighten_all(tlo, thi, samples, epoch, boot_at, awake), awake, wall, acc)
            post = epoch <= boot_at and thi == 0.0
            return lo, (lo if post else hi), (hi - lo <= 1.0 or post), _tracker_dict(epoch, acc, tb, p_lo, p_hi, max(tlast, awake), max(ttot, since_boot))
        prior = min(wall, acc + max(0.0, tlast - thi))
    if epoch <= boot_at:
        lo = min(wall, prior + awake)
        return lo, lo, True, _tracker_dict(epoch, prior, boot_at, 0.0, 0.0, awake, since_boot)
    if prior == 0.0:
        pre_lo, pre_hi = _tighten_all(pre_lo, pre_hi, samples, epoch, boot_at, awake)
    p_lo, p_hi, lo, hi = _from_pre(pre_lo, pre_hi, awake, wall, prior)
    return lo, hi, (hi - lo) <= 1.0, _tracker_dict(epoch, prior, tr_boot, p_lo, p_hi, la, lt)

def awake_seconds_since(
    epoch: float, *, now: float, clocks: Clocks | None = None,
    stamp: Any = None, tracker: Any = None, last_clock_sample: Any = None,
) -> float | None:
    lo, _, exact, _ = _compute_awake_state(
        epoch, now=now, measured=(clocks or system_clocks)(), stamp=stamp, tracker=tracker, last_clock_sample=last_clock_sample)
    return lo if exact else None
def _valid_epoch(value: Any, now: float, label: str, anomalies: list[str]) -> float | None:
    ep = _number(value) if not isinstance(value, str) else _parse_iso_epoch(value)
    if ep is None or ep <= 0:
        anomalies.append(f"{label}_missing")
        return None
    if ep > now + FUTURE_SLACK:
        anomalies.append(f"{label}_future")
        return None
    return ep
def _control_override(slug: str, care_dir: Path, roots: Iterable[Path]) -> str | None:
    cands = [care_dir / f"control-{slug}.json"]
    if (home_dir := _proven_off_roots(brainiac_home(), None, roots)) is not None:
        cands.append(home_dir / "care-control.json")
    for path in cands:
        doc, err = _read_plain_json(path)
        if err or doc is None:
            continue
        st = doc.get("state")
        if doc.get("uninstalled") is True or st == "uninstalled":
            return "uninstalled_by_owner"
        if doc.get("managed_by_admin") is True or st == "managed_by_admin":
            return "managed_by_admin"
        if doc.get("paused") is True or doc.get("disabled") is True or st in ("paused", "disabled"):
            return "paused_by_owner"
    return None
def _mac_launchctl_disabled(label: str, uid: int) -> bool | None:
    if uid < 0 or not Path("/bin/launchctl").is_file():
        return None
    for domain in (f"gui/{uid}", f"user/{uid}"):
        try:
            proc = subprocess.run(["/bin/launchctl", "print-disabled", domain], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            continue
        for line in proc.stdout.splitlines():
            m = re.match(r'^\s*"([^"]+)"\s*=>\s*(disabled|enabled|true|false)\s*$', line, re.IGNORECASE)
            if m and m.group(1) == label:
                return m.group(2).lower() in ("disabled", "true")
    return None
def _inspect_mac_plist(path: Path, target: str, uid: int) -> tuple[str | None, float | None, bool]:
    buf, info, err = _read_bounded_regular(path)
    if err is not None or buf is None or info is None or (uid >= 0 and info.st_uid != uid) or (info.st_mode & 0o022):
        return None, None, True
    try:
        data = plistlib.loads(buf)
    except (OSError, ValueError, TypeError, RecursionError, plistlib.InvalidFileException):
        return None, None, True
    if not isinstance(data, dict) or data.get("Label") != path.stem or not isinstance(env_vars := data.get("EnvironmentVariables"), dict):
        return None, None, True
    bvault = env_vars.get("BRAIN_VAULT")
    if not isinstance(bvault, str) or "\x00" in bvault or not Path(bvault).is_absolute():
        return None, None, True
    if _real_key(bvault) != target:
        return None, None, False
    disabled = data.get("Disabled") is True or _mac_launchctl_disabled(path.stem, uid) is True
    return ("paused_by_owner" if disabled else "enrolled"), info.st_mtime, False
def _mac_job_status(vault: Path, *, roots: Iterable[Path] = ()) -> tuple[str, float | None]:
    folder = os.environ.get("BRAIN_LAUNCH_AGENTS_DIR", "").strip()
    root = Path(folder).expanduser() if folder else Path.home() / "Library" / "LaunchAgents"
    if _overlaps_any(root, roots):
        return "unknown", None
    try:
        if not stat.S_ISDIR(os.lstat(root).st_mode):
            return "unknown", None
        names = sorted(n for n in os.listdir(root) if re.fullmatch(r"com\.brainiac\.nightly\.[a-f0-9]{8}\.plist", n))
    except FileNotFoundError:
        return "not_installed", None
    except OSError:
        return "unknown", None
    target, exp = _real_key(vault), f"com.brainiac.nightly.{vault_slug8(vault)}.plist"
    ordered = ([exp] if exp in names else []) + [n for n in names if n != exp]
    uid, any_bad = (os.getuid() if hasattr(os, "getuid") else -1), False
    for name in ordered:
        state, mtime, bad = _inspect_mac_plist(root / name, target, uid)
        if state is not None:
            return state, mtime
        any_bad = any_bad or bad
    return ("unknown", None) if any_bad else ("not_installed", None)
def _linux_job_status(slug: str, *, roots: Iterable[Path] = ()) -> tuple[str, float | None]:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    if _overlaps_any(base, roots):
        return "unknown", None
    unit, unit_dir = f"brainiac-nightly-{slug}.timer", base / "systemd" / "user"
    timer = unit_dir / unit
    try:
        info = os.lstat(timer)
    except FileNotFoundError:
        return "not_installed", None
    except OSError:
        return "unknown", None
    if stat.S_ISLNK(info.st_mode):
        try:
            return ("paused_by_owner", info.st_mtime) if os.readlink(timer) == "/dev/null" else ("unknown", None)
        except OSError:
            return "unknown", None
    if not stat.S_ISREG(info.st_mode):
        return "unknown", None
    sctl = next((c for c in ("/usr/bin/systemctl", "/bin/systemctl") if os.path.isfile(c) and os.access(c, os.X_OK)), None)
    if sctl and not os.environ.get("XDG_CONFIG_HOME", "").strip():
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            st = subprocess.run([sctl, "--user", "is-enabled", unit], capture_output=True, text=True, timeout=5).stdout.strip().lower()  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
            if st in ("enabled", "enabled-runtime"):
                return "enrolled", info.st_mtime
            if st in ("disabled", "masked", "masked-runtime"):
                return "paused_by_owner", info.st_mtime
    wants = unit_dir / "timers.target.wants" / unit
    try:
        w_info = os.lstat(wants)
    except FileNotFoundError:
        return "paused_by_owner", info.st_mtime
    except OSError:
        return "unknown", None
    return ("enrolled", info.st_mtime) if (stat.S_ISLNK(w_info.st_mode) and _real_key(wants) == _real_key(timer)) else ("paused_by_owner", info.st_mtime)
def _windows_system_binary(name: str, *, roots: Iterable[Path] = ()) -> str | None:
    """Resolve a Windows System32 executable without consulting CWD or PATH."""
    sys_root = (os.environ.get("SystemRoot") or os.environ.get("WINDIR") or "").strip()
    if not sys_root or not os.path.isabs(sys_root) or ".." in Path(sys_root).parts:
        return None
    if os.name == "nt" and not re.match(r"^[A-Za-z]:[\\/]", sys_root):
        return None
    rp = Path(sys_root)
    cand = rp / "System32" / name
    try:
        if rp.is_symlink() or (rp / "System32").is_symlink() or not stat.S_ISREG(os.lstat(cand).st_mode):
            return None
    except OSError:
        return None
    return None if _overlaps_any(cand, roots) else str(cand)
def _xml_child(elem: ET.Element, name: str) -> ET.Element | None:
    return next((c for c in elem if c.tag.rsplit("}", 1)[-1] == name), None)
def _xml_enabled(elem: ET.Element) -> bool | None:
    if (node := _xml_child(elem, "Enabled")) is None:
        return True
    val = (node.text or "").strip().lower()
    return True if val in ("true", "1") else (False if val in ("false", "0") else None)
def _decode_task_xml(raw: bytes | str) -> str | None:
    if isinstance(raw, bytes):
        if len(raw) > MAX_TASK_XML_BYTES:
            return None
        enc = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-16-le" if b"\x00" in raw[:64] else "utf-8")
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            return None
    elif isinstance(raw, str) and len(raw.encode("utf-8", errors="ignore")) <= MAX_TASK_XML_BYTES:
        text = raw
    else:
        return None
    cleaned = re.sub(r"^\s*<\?xml[^?]*\?>", "", text.lstrip("\ufeff"), count=1)
    return None if ("<!DOCTYPE" in cleaned.upper() or "<!ENTITY" in cleaned.upper()) else cleaned
def _parse_windows_task_xml(raw: bytes | str) -> tuple[str, float | None]:
    if (cleaned := _decode_task_xml(raw)) is None:
        return "unknown", None
    try:
        root = ET.fromstring(cleaned)
    except (ET.ParseError, ValueError, RecursionError):
        return "unknown", None
    if root.tag.rsplit("}", 1)[-1] != "Task":
        return "unknown", None
    reg_info = _xml_child(root, "RegistrationInfo")
    reg_ep = _parse_iso_epoch(getattr(_xml_child(reg_info, "Date"), "text", None) if reg_info is not None else None)
    if (settings := _xml_child(root, "Settings")) is not None and (en := _xml_enabled(settings)) is not True:
        return ("unknown" if en is None else "paused_by_owner"), (None if en is None else reg_ep)
    if (triggers := _xml_child(root, "Triggers")) is not None and len(triggers) > 0:
        flags = [_xml_enabled(t) for t in triggers]
        if any(f is None for f in flags):
            return "unknown", None
        if all(f is False for f in flags):
            return "paused_by_owner", reg_ep
    return "enrolled", reg_ep
def _windows_job_status(slug: str, *, roots: Iterable[Path] = ()) -> tuple[str, float | None]:
    if not (schtasks_bin := _windows_system_binary("schtasks.exe", roots=roots)):
        return "unknown", None
    try:
        proc = subprocess.run([schtasks_bin, "/Query", "/TN", f"brain-daily-brief-{slug}", "/XML", "/HRESULT"], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "unknown", None
    if proc.returncode != 0:
        return ("not_installed", None) if (proc.returncode & 0xFFFFFFFF) in _WIN_TASK_NOT_FOUND else ("unknown", None)
    return _parse_windows_task_xml(proc.stdout)

def native_job_status(vault: Path, slug: str, *, roots: Iterable[Path] = ()) -> tuple[str, float | None]:
    if sys.platform == "darwin":
        return _mac_job_status(vault, roots=roots)
    if sys.platform.startswith("linux"):
        return _linux_job_status(slug, roots=roots)
    return _windows_job_status(slug, roots=roots) if sys.platform == "win32" else ("unknown", None)

_DEFAULT_NATIVE_JOB_STATUS = native_job_status
def _enrollment_anchor(slug: str, entry: dict[str, Any], sched_mtime: float | None, now: float, care_dir: Path) -> tuple[str | None, float | None, Any]:
    doc, _ = _read_plain_json(care_dir / f"enrollment-{slug}.json")
    if doc is not None:
        if (st := doc.get("status")) in ("paused", "disabled", "uninstalled"):
            return ("uninstalled_by_owner" if st == "uninstalled" else "paused_by_owner"), None, None
        if (ep := _number(doc.get("registered_epoch"))) is not None and 0 < ep <= now + FUTURE_SLACK:
            return None, ep, doc.get("awake_clock")
    cand = next((c for c in (sched_mtime, _parse_iso_epoch(entry.get("staged_at"))) if c is not None and 0 < c <= now + FUTURE_SLACK), None)
    return None, cand, None
def _host_enrollment_status(
    vault: Path, slug: str, entry: dict[str, Any] | None, registry_state: str,
    now: float, job_status_fn: JobStatusFn, care_dir: Path, roots: Iterable[Path],
) -> tuple[str, float | None, Any]:
    if (override := _control_override(slug, care_dir, roots)) is not None:
        return override, None, None
    if registry_state == "missing":
        return "uninstalled_by_owner", None, None
    if entry is None:
        return "not_enrolled", None, None
    if entry.get("paused") is True or entry.get("disabled") is True or entry.get("care_paused") is True:
        return "paused_by_owner", None, None
    st, mtime = native_job_status(vault, slug, roots=roots) if job_status_fn is _DEFAULT_NATIVE_JOB_STATUS else job_status_fn(vault, slug)
    if st != "enrolled":
        return {"paused_by_owner": "paused_by_owner", "not_installed": "uninstalled_by_owner"}.get(st, "scheduler_unknown"), None, None
    ov, anchor, stamp = _enrollment_anchor(slug, entry, mtime, now, care_dir)
    return (ov, None, None) if ov is not None else ("enrolled", anchor, stamp)
def _read_private_maintain_state(priv_dir: Path, slug: str, now: float, anomalies: list[str]) -> list[tuple[float, Any, str]]:
    cands: list[tuple[float, Any, str]] = []
    fdoc, ferr = _read_plain_json(priv_dir / f"signed-freshness-{slug}.json")
    if ferr not in (None, "missing"):
        anomalies.append("host_freshness_malformed")
    elif fdoc is not None:
        cands.extend((ep, None, "host_signed_freshness") for v in fdoc.values() if (ep := _valid_epoch(v, now, "host_freshness", anomalies)) is not None)
    spath = priv_dir / f"maintain-state-{slug}.json"
    sdoc, serr = _read_plain_json(spath)
    if serr not in (None, "missing"):
        anomalies.append("host_maintain_state_malformed")
    elif sdoc is not None:
        raw_ep = _parse_iso_epoch(sdoc.get("updated_at")) or _number(sdoc.get("finished_epoch"))
        if raw_ep is not None:
            if (ep := _valid_epoch(raw_ep, now, "host_maintain_state", anomalies)) is not None:
                cands.append((ep, None, "host_maintain_state"))
        elif any(isinstance(v, dict) and v.get("last_run") for v in sdoc.values()):
            with contextlib.suppress(OSError):
                if (ep := _valid_epoch(os.lstat(spath).st_mtime, now, "host_maintain_state", anomalies)) is not None:
                    cands.append((ep, None, "host_maintain_state_mtime"))
    return cands
def _stamp_as_sample(epoch: float | None, stamp: Any) -> dict[str, float] | None:
    sb, sa = (_number(stamp.get("boot_epoch")), _number(stamp.get("awake"))) if (epoch is not None and isinstance(stamp, dict)) else (None, None)
    return None if (sb is None or sa is None or epoch is None) else {"wall_epoch": float(epoch), "boot_epoch": sb, "awake": sa}
def _host_completion_evidence(vault: Path, slug: str, now: float, care_dir: Path, roots: Iterable[Path]) -> tuple[float | None, Any, str | None, list[str], list[dict[str, float]]]:
    anomalies, cands = [], []
    cdoc, cerr = _read_plain_json(care_dir / f"completion-{slug}.json")
    if cerr not in (None, "missing"):
        anomalies.append("host_completion_malformed")
    elif cdoc is not None:
        st, rc = cdoc.get("status"), cdoc.get("exit_code")
        failed = (isinstance(st, str) and st.strip().lower() in ("failed", "error")) or (isinstance(rc, int) and not isinstance(rc, bool) and rc != 0)
        raw = cdoc.get("last_completed_epoch") if failed else (cdoc.get("finished_epoch") if "finished_epoch" in cdoc else cdoc.get("started_epoch"))
        awk = cdoc.get("last_completed_awake_clock") if failed else cdoc.get("awake_clock")
        if raw is not None and (ep := _valid_epoch(raw, now, "host_completion", anomalies)) is not None:
            cands.append((ep, awk, "host_care_completion"))
    if (priv_dir := host_private_base(vault, "maintain-state", roots=roots)) is not None:
        cands.extend(_read_private_maintain_state(priv_dir, slug, now, anomalies))
    else:
        anomalies.append("host_private_base_unsafe")
    if not cands:
        return None, None, None, anomalies, []
    best = max(cands, key=lambda item: (item[0], isinstance(item[1], dict)))
    return best[0], best[1], best[2], anomalies, [s for ep, st, _ in cands if (s := _stamp_as_sample(ep, st)) is not None]
def _mounted_anomalies(vault: Path, now: float, host_epoch: float | None) -> list[str]:
    anomalies, sdir = [], vault / ".brain"
    for fname, field, label, corr in ((REGISTRATION_FILE, "registered_epoch", "mounted_registration", False), (SUCCESS_FILE, "started_epoch", "mounted_success", True), (BUSY_FILE, "epoch", "mounted_busy", False)):
        doc, err = _read_plain_json(sdir / fname)
        if err not in (None, "missing"):
            anomalies.append(f"{label}_malformed")
        elif doc is not None:
            ep = _valid_epoch(doc.get(field), now, label, anomalies)
            if corr and ep is not None and (host_epoch is None or ep > host_epoch + CLOCK_SKEW_SLACK):
                anomalies.append("mounted_success_uncorroborated")
    return anomalies
def _default_pid_alive(pid: int) -> bool | None:
    if sys.platform == "win32" or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return None
def _default_flock_held(path: Path) -> bool | None:
    if sys.platform == "win32":
        return None
    import fcntl
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)
def _busy_grace_active(
    vault: Path, slug: str, now: float, *, care_dir: Path, roots: Iterable[Path],
    pid_alive_fn: PidAliveFn, flock_held_fn: FlockHeldFn,
) -> tuple[bool, str]:
    if (locks_dir := host_private_base(vault, "locks", roots=roots)) is not None:
        lp = locks_dir / f"writer-{slug}.lock"
        doc, err = _read_plain_json(lp)
        if err is None and doc is not None and not isinstance(doc.get("pid"), bool) and isinstance(doc.get("pid"), int) and doc["pid"] > 0:
            started = _number(doc.get("started")) or _parse_iso_epoch(doc.get("started_at"))
            if (started is not None and 0 < started <= now + FUTURE_SLACK and (now - started) < BUSY_GRACE_SECONDS
                    and pid_alive_fn(doc["pid"]) is True and flock_held_fn(lp) is True):
                return True, "writer_lock_active"
    bdoc, berr = _read_plain_json(care_dir / f"busy-{slug}.json")
    if berr is None and bdoc is not None:
        at, skips = _number(bdoc.get("epoch")), _number(bdoc.get("consecutive_skips"))
        if at is not None and skips is not None and 0 <= now - at < BUSY_RECENT_SECONDS and 0 < skips < BUSY_ALERT_SKIPS:
            return True, "host_busy_grace"
    return False, "not_busy"
def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    if path.parent.is_symlink() or path.is_symlink():
        raise OSError("refusing to write care state through a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
def _lock_fd(fd: int, *, acquire: bool, timeout: float | None = None) -> None:
    if os.name == "nt":
        import msvcrt  # type: ignore[import-not-found]
        if not acquire:
            with contextlib.suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            return
        deadline = time.monotonic() + (STATE_LOCK_TIMEOUT_SECONDS if timeout is None else timeout)
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_EX if acquire else fcntl.LOCK_UN)

@contextlib.contextmanager
def _state_lock(slug: str, care_dir: Path, *, dry_run: bool = False) -> Generator[None]:
    if dry_run:
        yield
        return
    if care_dir.is_symlink():
        raise OSError("care state dir is a symlink")
    care_dir.mkdir(parents=True, exist_ok=True)
    lp = care_dir / f"care-monitor-{slug}.lock"
    if lp.is_symlink():
        raise OSError("state lock path is a symlink")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    for opt in ("O_CLOEXEC", "O_NOINHERIT", "O_BINARY"):
        flags |= getattr(os, opt, 0)
    fd = os.open(str(lp), flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("state lock is not a regular file")
        _lock_fd(fd, acquire=True)
        try:
            yield
        finally:
            _lock_fd(fd, acquire=False)
    finally:
        os.close(fd)
def _read_existing_state(state_path: Path) -> tuple[dict[str, Any] | None, str | None]:
    existing, err = _read_plain_json(state_path)
    if err not in (None, "missing"):
        return None, "state_corrupt"
    if existing is not None:
        ver = existing.get("schema_version")
        if isinstance(ver, bool) or not isinstance(ver, int) or ver > SCHEMA_VERSION:
            return None, "schema_unsupported"
    return existing, None
def _has_fresh_completion(prev_inc: dict[str, Any], existing: dict[str, Any] | None, host_ep: float | None, enroll_ep: float | None) -> bool:
    if host_ep is None or (enroll_ep is not None and host_ep < enroll_ep):
        return False
    if (sa := _number(prev_inc.get("stale_anchor_epoch"))) is not None:
        return host_ep >= sa if prev_inc.get("stale_had_completion") is False else host_ep > sa + (0.0 if prev_inc.get("stale_anchor_exact") is True else LEGACY_ROUND_TOLERANCE)
    lr = existing.get("last_trusted_result") if isinstance(existing, dict) else None
    if isinstance(lr, dict) and (le := _number(lr.get("epoch"))) is not None:
        return host_ep > le + (0.0 if lr.get("epoch_exact") is True else LEGACY_ROUND_TOLERANCE)
    if (oe := _number(prev_inc.get("opened_epoch"))) is not None:
        return host_ep >= oe
    op = _parse_iso_epoch(prev_inc.get("opened_at"))
    return op is not None and host_ep >= op + 1.0
def _update_stale_anchor(inc: dict[str, Any], anchor: float | None, had_comp: bool) -> None:
    if anchor is None:
        return
    cur, tol = _number(inc.get("stale_anchor_epoch")), (0.0 if inc.get("stale_anchor_exact") is True else LEGACY_ROUND_TOLERANCE)
    if cur is None or (had_comp and inc.get("stale_had_completion") is not True) or anchor > cur + tol:
        inc.update({"stale_anchor_epoch": float(anchor), "stale_anchor_exact": True, "stale_had_completion": had_comp})
def _transition_incident(
    slug: str, existing: dict[str, Any] | None, *, now: float, now_iso: str, reason_code: str,
    trigger: str, anchor: float | None, had_completion: bool, allow_resolve: bool,
) -> tuple[dict[str, Any] | None, str]:
    raw_inc = existing.get("incident") if isinstance(existing, dict) else None
    prev_inc = raw_inc if isinstance(raw_inc, dict) else None
    prev_open = bool(prev_inc and prev_inc.get("status") == "open")
    if reason_code == "job_stopped_stale":
        if prev_open and prev_inc is not None and prev_inc.get("fault_class") == reason_code:
            inc = {**prev_inc, "last_seen_at": now_iso, "checks_seen": int(prev_inc.get("checks_seen", 1)) + 1}
            _update_stale_anchor(inc, anchor, had_completion)
            return inc, "unchanged"
        seq = (int(prev_inc.get("episode_seq", 0)) if prev_inc else 0) + 1
        return {
            "incident_id": f"care-monitor:{slug}:{reason_code}:{seq}", "surface": "care-monitor",
            "fault_class": reason_code, "episode_seq": seq, "status": "open", "opened_at": now_iso,
            "opened_epoch": float(now), "last_seen_at": now_iso, "resolved_at": None, "notified_at": None,
            "checks_seen": 1, "opened_by_trigger": trigger, "repair_requested": True,
            "stale_anchor_epoch": None if anchor is None else float(anchor),
            "stale_anchor_exact": True, "stale_had_completion": had_completion,
        }, "opened"
    if prev_open and prev_inc is not None:
        inc = {**prev_inc, "last_seen_at": now_iso}
        if allow_resolve:
            inc.update({"status": "resolved", "resolved_at": now_iso, "repair_requested": False})
            inc.pop("notify_claim", None)
            return inc, "resolved"
        inc["checks_seen"] = int(prev_inc.get("checks_seen", 1)) + 1
        return inc, "unchanged"
    return prev_inc, "none"
def _persist_state(
    state_path: Path, slug: str, existing: dict[str, Any] | None, *, now_iso: str, outcome: str,
    reason_code: str, last_trusted_epoch: float | None, last_trusted_source: str | None,
    incident: dict[str, Any] | None, dry_run: bool,
    awake_tracker: dict[str, Any] | None = None, last_clock_sample: dict[str, float] | None = None,
) -> None:
    if dry_run:
        return
    prev = existing if isinstance(existing, dict) else {}
    last_at = _utc_iso(last_trusted_epoch) if last_trusted_epoch is not None else prev.get("last_trusted_at")
    last_res = ({"source": last_trusted_source, "epoch": float(last_trusted_epoch), "epoch_exact": True}
                if last_trusted_epoch is not None else prev.get("last_trusted_result"))
    retry = prev.get("retry") if isinstance(prev.get("retry"), dict) else {"attempts": 0, "attempted_on": None, "escalated": False, "next_eligible_at": None}
    _write_json_atomic(state_path, {
        "schema_version": SCHEMA_VERSION, "vault_id_hash": slug, "updated_at": now_iso, "checked_at": now_iso,
        "last_trusted_at": last_at, "last_trusted_result": last_res,
        "awake_tracker": awake_tracker if awake_tracker is not None else prev.get("awake_tracker"),
        "last_clock_sample": last_clock_sample if last_clock_sample is not None else prev.get("last_clock_sample"),
        "outcome": outcome, "reason_code": reason_code, "retry": retry, "incident": incident,
    })
def _update_notify_slot(vault: Path, incident_id: str, *, claim: bool, claim_token: str | None = None, now: float | None = None) -> str | None:
    now_iso, vpath = _utc_iso(time.time() if now is None else now), Path(vault).expanduser().resolve()
    if (care_dir := vault_care_state_dir(vpath)) is None:
        return None
    slug, sp = vault_slug8(vpath), care_dir / f"care-monitor-{vault_slug8(vpath)}.json"
    try:
        with _state_lock(slug, care_dir):
            existing, err = _read_existing_state(sp)
            inc = existing.get("incident") if (err is None and existing is not None) else None
            if existing is None or not isinstance(inc, dict) or inc.get("status") != "open" or inc.get("incident_id") != incident_id:
                return None
            if claim:
                if inc.get("notified_at"):
                    return None
                token = secrets.token_hex(12)
                new_inc = {**inc, "notified_at": now_iso, "notify_claim": token}
            else:
                if not inc.get("notified_at") or (claim_token is not None and inc.get("notify_claim") != claim_token):
                    return None
                token, new_inc = "released", {**inc, "notified_at": None}
                new_inc.pop("notify_claim", None)
            _write_json_atomic(sp, {**existing, "incident": new_inc, "updated_at": now_iso})  # type: ignore[arg-type]
            return token
    except OSError:
        return None

def claim_incident_notification(vault: Path, incident_id: str, *, now: float | None = None) -> str | None:
    return _update_notify_slot(vault, incident_id, claim=True, now=now)

def release_incident_notification(vault: Path, incident_id: str, claim_token: str | None = None, *, now: float | None = None) -> bool:
    return _update_notify_slot(vault, incident_id, claim=False, claim_token=claim_token, now=now) is not None

def mark_incident_notified(vault: Path, incident_id: str, *, now: float | None = None) -> bool:
    return claim_incident_notification(vault, incident_id, now=now) is not None
def _evaluate_overdue(
    vault: Path, slug: str, now: float, awake_lo: float | None, awake_hi: float | None,
    *, care_dir: Path, roots: Iterable[Path], pid_alive_fn: PidAliveFn, flock_held_fn: FlockHeldFn,
    prev_open: bool, has_fresh: bool,
) -> tuple[str, str, str, bool, str]:
    ongoing = prev_open and not has_fresh
    if not ongoing:
        if awake_lo is None or awake_hi is None:
            return "held", "awake_clock_unavailable", "quiet", False, "not_busy"
        if awake_hi < OVERDUE_AWAKE_SECONDS:
            return "current", "job_healthy", "healthy", False, "not_busy"
        if awake_lo < OVERDUE_AWAKE_SECONDS:
            # Ambiguous cold-start interval [lo, hi] spanning 2h: alerting would falsely fire on sleep.
            return "held", "awake_clock_ambiguous", "quiet", False, "not_busy"
    busy, breason = _busy_grace_active(vault, slug, now, care_dir=care_dir, roots=roots, pid_alive_fn=pid_alive_fn, flock_held_fn=flock_held_fn)
    if busy:
        return "held", "busy_grace", ("incident" if ongoing else "healthy"), True, breason
    return "failed", "job_stopped_stale", "incident", False, breason
def _quiet_result(slug: str, reason: str, trigger: str, *, status: str = "quiet", inc: dict[str, Any] | None = None, action: str = "none", anomalies: list[str] | None = None) -> dict[str, Any]:
    return {"vault_id_hash": slug, "status": status, "reason_code": reason, "awake_elapsed_seconds": None,
            "awake_elapsed_min_seconds": None, "awake_elapsed_max_seconds": None, "incident": inc,
            "incident_action": action, "timestamp_anomalies": anomalies or [], "trigger": trigger, "engine_required": False}
def _handle_non_enrolled(slug: str, enroll_state: str, care_dir: Path, *, now: float, trigger: str, dry_run: bool) -> dict[str, Any]:
    is_unk = enroll_state == "scheduler_unknown"
    can_res = enroll_state in ("paused_by_owner", "uninstalled_by_owner", "managed_by_admin")
    anoms = ["scheduler_query_failed"] if is_unk else []
    sp = care_dir / f"care-monitor-{slug}.json"
    if not _path_present(sp) or (not can_res and not is_unk):
        return _quiet_result(slug, enroll_state, trigger, status=("degraded" if is_unk else "quiet"), anomalies=anoms)
    try:
        with _state_lock(slug, care_dir, dry_run=dry_run):
            existing, err = _read_existing_state(sp)
            if err is not None:
                return _quiet_result(slug, err, trigger, status="degraded", action=err, anomalies=anoms)
            now_iso = _utc_iso(now)
            inc, action = _transition_incident(slug, existing, now=now, now_iso=now_iso, reason_code=enroll_state, trigger=trigger, anchor=None, had_completion=False, allow_resolve=can_res)
            open_inc = inc if inc and inc.get("status") == "open" else None
            _persist_state(sp, slug, existing, now_iso=now_iso, outcome="held", reason_code=enroll_state, last_trusted_epoch=None, last_trusted_source=None, incident=inc, dry_run=dry_run)
            return _quiet_result(slug, enroll_state, trigger, status=("incident" if open_inc else ("degraded" if is_unk else "quiet")), inc=open_inc, action=action, anomalies=anoms)
    except OSError:
        return _quiet_result(slug, "state_lock_failed", trigger, status="degraded", action="state_lock_failed")

def check_vault(
    vault: Path, *, now: float | None = None, clocks: Clocks | None = None,
    trigger: str = "manual", dry_run: bool = False,
    entries: dict[str, dict[str, Any]] | None = None, registry_exists: bool | None = None,
    registry_state: str | None = None, forbidden_roots: Iterable[Path] | None = None,
    job_status_fn: JobStatusFn | None = None, pid_alive_fn: PidAliveFn | None = None, flock_held_fn: FlockHeldFn | None = None,
) -> dict[str, Any]:
    """Evaluate one vault independently without importing the engine."""
    now = time.time() if now is None else now
    job_status_fn = native_job_status if job_status_fn is None else job_status_fn
    pid_alive_fn = _default_pid_alive if pid_alive_fn is None else pid_alive_fn
    flock_held_fn = _default_flock_held if flock_held_fn is None else flock_held_fn
    vault = Path(vault).expanduser().resolve()
    slug = vault_slug8(vault)
    if entries is None or registry_state is None or forbidden_roots is None:
        le, ls, lr = _load_registry_and_roots([vault, *(forbidden_roots or ())])
        entries = le if entries is None else entries
        if registry_state is None:
            registry_state = ("ok" if registry_exists else "missing") if (registry_exists is not None and ls in ("ok", "missing")) else ls
        roots = _dedupe_paths([*lr, *(forbidden_roots or ())])
    else:
        roots = _dedupe_paths([*forbidden_roots, *_base_vm_roots([vault])])
    if registry_state in ("unsafe_home", "malformed"):
        return _quiet_result(slug, "host_app_data_unsafe", trigger, status="degraded", anomalies=["host_home_overlaps_vault" if registry_state == "unsafe_home" else "host_registry_malformed"])
    if (care_dir := vault_care_state_dir(vault, roots=roots)) is None:
        return _quiet_result(slug, "host_app_data_unsafe", trigger, status="degraded", anomalies=["host_app_data_overlaps_vault"])
    if registry_state == "missing_unsafe_home":
        if _path_present(care_dir / f"care-monitor-{slug}.json"):
            return _quiet_result(slug, "host_app_data_unsafe", trigger, status="degraded", anomalies=["host_home_overlaps_vault"])
        registry_state = "missing"
    es, ee, est = _host_enrollment_status(vault, slug, entries.get(_real_key(vault)), registry_state, now, job_status_fn, care_dir, roots)
    if es != "enrolled":
        return _handle_non_enrolled(slug, es, care_dir, now=now, trigger=trigger, dry_run=dry_run)
    sp = care_dir / f"care-monitor-{slug}.json"
    try:
        with _state_lock(slug, care_dir, dry_run=dry_run):
            existing, serr = _read_existing_state(sp)
            if serr is not None:
                return _quiet_result(slug, serr, trigger, status="degraded", action=serr)
            return _check_enrolled_locked(vault, slug, care_dir, sp, existing, ee, est, roots=roots, now=now, clocks=clocks, trigger=trigger, dry_run=dry_run, pid_alive_fn=pid_alive_fn, flock_held_fn=flock_held_fn)
    except OSError:
        return _quiet_result(slug, "state_lock_failed", trigger, status="degraded", action="state_lock_failed")
def _check_enrolled_locked(
    vault: Path, slug: str, care_dir: Path, sp: Path, existing: dict[str, Any] | None,
    enroll_ep: float | None, enroll_stamp: Any, *, roots: Iterable[Path], now: float,
    clocks: Clocks | None, trigger: str, dry_run: bool, pid_alive_fn: PidAliveFn, flock_held_fn: FlockHeldFn,
) -> dict[str, Any]:
    host_ep, host_stamp, host_src, anoms, extra_samples = _host_completion_evidence(vault, slug, now, care_dir, roots)
    anoms.extend(_mounted_anomalies(vault, now, host_ep))
    if host_ep is None:
        anoms.append("host_completion_missing")
    if host_ep is not None and (enroll_ep is None or host_ep >= enroll_ep):
        anchor, stamp = host_ep, host_stamp
    elif enroll_ep is not None:
        anchor, stamp = enroll_ep, enroll_stamp
    else:
        anoms.append("host_enrollment_timestamp_missing")
        anchor, stamp = 0.0, None
    measured = (clocks or system_clocks)()
    if (esamp := _stamp_as_sample(enroll_ep, enroll_stamp)) is not None:
        extra_samples.append(esamp)
    lo, hi, exact, next_tr = _compute_awake_state(
        anchor, now=now, measured=measured, stamp=stamp,
        tracker=(existing.get("awake_tracker") if isinstance(existing, dict) else None),
        last_clock_sample=(existing.get("last_clock_sample") if isinstance(existing, dict) else None),
        clock_samples=extra_samples)
    if lo is None or hi is None:
        anoms.append("awake_clock_unavailable")
    prev_inc = existing.get("incident") if isinstance(existing, dict) else None
    prev_open = bool(isinstance(prev_inc, dict) and prev_inc.get("status") == "open")
    has_fresh = _has_fresh_completion(prev_inc, existing, host_ep, enroll_ep) if (prev_open and isinstance(prev_inc, dict)) else False
    outcome, reason, status, busy, breason = _evaluate_overdue(
        vault, slug, now, lo, hi, care_dir=care_dir, roots=roots, pid_alive_fn=pid_alive_fn, flock_held_fn=flock_held_fn, prev_open=prev_open, has_fresh=has_fresh)
    if reason == "awake_clock_ambiguous":
        anoms.extend(("awake_clock_stamp_missing", "awake_elapsed_ambiguous"))
    now_iso = _utc_iso(now)
    inc, action = _transition_incident(slug, existing, now=now, now_iso=now_iso, reason_code=reason, trigger=trigger, anchor=anchor, had_completion=host_ep is not None, allow_resolve=(reason == "job_healthy" and has_fresh))
    _persist_state(sp, slug, existing, now_iso=now_iso, outcome=outcome, reason_code=reason, last_trusted_epoch=host_ep, last_trusted_source=host_src, incident=inc, dry_run=dry_run, awake_tracker=next_tr, last_clock_sample=_build_clock_sample(now, measured))
    return {"vault_id_hash": slug, "status": ("incident" if inc and inc.get("status") == "open" else status), "reason_code": reason, "awake_elapsed_seconds": round(lo, 1) if (exact and lo is not None) else None, "awake_elapsed_min_seconds": None if lo is None else round(lo, 1), "awake_elapsed_max_seconds": None if hi is None else round(hi, 1), "busy_grace": breason if busy else None, "incident": inc, "incident_action": action, "timestamp_anomalies": sorted(set(anoms)), "trigger": trigger, "engine_required": False}

def connectivity_status(roots: Iterable[Path] = ()) -> dict[str, Any]:
    """Read host-private update-lookup-state.json off-mount without importing brain."""
    empty = {"checked_at": None, "last_trusted_at": None, "consecutive_failures": 0, "incident": None}
    if (home := _proven_off_roots(brainiac_home(), None, roots)) is None:
        return {"status": "degraded", "outcome": "lookup_failed", "reason_code": "host_app_data_unsafe", **empty}
    doc, err = _read_plain_json(home / "update-lookup-state.json")
    if err == "missing":
        return {"status": "unknown", "outcome": None, "reason_code": "lookup_absent", **empty}
    ok_sv = doc is not None and not isinstance(doc.get("schema_version"), bool) and doc.get("schema_version") == SCHEMA_VERSION
    outcome, cf = (doc.get("outcome") if ok_sv else None), (doc.get("consecutive_failures", 0) if ok_sv else None)
    if err or not ok_sv or outcome not in ("current", "update_available", "lookup_failed") or isinstance(cf, bool) or not isinstance(cf, int) or cf < 0:
        return {"status": "degraded", "outcome": "lookup_failed", "reason_code": "lookup_malformed", **empty}
    raw_inc = doc.get("incident") if isinstance(doc.get("incident"), dict) and doc["incident"].get("status") == "open" else None
    inc = ({k: raw_inc.get(k) for k in ("incident_id", "status", "episode_seq", "opened_at", "last_seen_at", "reason_code")} if raw_inc else None)
    return {"status": ("outage" if outcome == "lookup_failed" else outcome), "outcome": outcome,
            "reason_code": str(doc.get("reason_code") or "lookup_network_error"),
            "checked_at": doc.get("checked_at"), "last_trusted_at": doc.get("last_trusted_at"), "consecutive_failures": cf, "incident": inc}
def _handoff_status(roots: Iterable[Path] = (), *, consume: bool = False, dry_run: bool = False) -> dict[str, Any]:
    if (home := _proven_off_roots(brainiac_home(), None, roots)) is None:
        return {"pending": False, "state": "unsafe", "reason_code": "host_app_data_unsafe"}
    helper = Path(__file__).resolve().with_name("brainiac_care_handoff.py")
    if helper.is_file() and not helper.is_symlink() and not _overlaps_any(helper, roots):
        import importlib.util
        if (spec := importlib.util.spec_from_file_location("_brainiac_care_handoff", helper)) and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod.dispatch_handoff(home, roots=roots, dry_run=dry_run) if consume else mod.handoff_status(home, roots)
    doc, err = _read_plain_json(home / "repair-handoff.json")
    if err == "missing":
        return {"pending": False, "state": None, "reason_code": "no_handoff"}
    bad = err or doc is None or isinstance(doc.get("schema_version"), bool) or doc.get("schema_version") != SCHEMA_VERSION or not isinstance(doc.get("state"), str) or (doc["state"] in ("pending", "claimed", "applied") and (not isinstance(doc.get("attempt_id"), str) or not doc["attempt_id"].strip()))
    return {"pending": True, "state": "corrupt", "reason_code": "handoff_malformed"} if bad else {"pending": doc["state"] in ("pending", "claimed", "applied"), "state": doc["state"], "attempt_id": doc.get("attempt_id"), "reason_code": str(doc.get("reason_code") or "repair_pending")}
def check_all(
    vaults: list[Path] | None = None, *, now: float | None = None, clocks: Clocks | None = None,
    trigger: str = "manual", dry_run: bool = False, consume_handoff: bool = False,
    job_status_fn: JobStatusFn | None = None, pid_alive_fn: PidAliveFn | None = None, flock_held_fn: FlockHeldFn | None = None,
) -> dict[str, Any]:
    now, explicit = (time.time() if now is None else now), ([Path(v) for v in vaults] if vaults else [])
    entries, rstate, roots = _load_registry_and_roots(explicit)
    reg_unsafe = rstate not in ("ok", "missing")
    rc_unsafe = "host_app_data_unsafe" if "unsafe" in rstate else "host_registry_malformed"
    conn = {"status": "degraded", "outcome": "lookup_failed", "reason_code": rc_unsafe, "checked_at": None, "last_trusted_at": None, "consecutive_failures": 0, "incident": None} if reg_unsafe else connectivity_status(roots)
    handoff = {"pending": False, "state": "unsafe", "invoked": False, "ok": False, "action": "refused", "reason_code": rc_unsafe} if reg_unsafe else _handoff_status(roots, consume=consume_handoff, dry_run=dry_run)
    targets = _dedupe_paths(explicit if explicit else [Path(e["vault_path"]) for e in entries.values()])
    if not targets:
        st, rc = (("degraded", "host_app_data_unsafe") if rstate in ("malformed", "unsafe_home")
                  else ("quiet", "uninstalled_by_owner" if rstate in ("missing", "missing_unsafe_home") else "no_vaults"))
        return {"status": st, "reason_code": rc, "trigger": trigger, "engine_required": False, "vaults": [], "open_incidents": 0, "degraded_vaults": 0, "connectivity": conn, "repair_handoff": handoff}
    results = [check_vault(v, now=now, clocks=clocks, trigger=trigger, dry_run=dry_run, entries=entries, registry_state=rstate, forbidden_roots=roots, job_status_fn=job_status_fn, pid_alive_fn=pid_alive_fn, flock_held_fn=flock_held_fn) for v in targets]
    inc_n, deg_n = sum(1 for r in results if r["status"] == "incident"), sum(1 for r in results if r["status"] == "degraded")
    return {"status": "incident" if inc_n else ("degraded" if deg_n else "healthy"), "trigger": trigger, "engine_required": False, "vaults": results, "open_incidents": inc_n, "degraded_vaults": deg_n, "connectivity": conn, "repair_handoff": handoff}
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Independent local Brainiac care monitor.")
    p.add_argument("vaults", nargs="*", help="optional vault paths to check")
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.add_argument("--one-line", action="store_true", help="silent when healthy; one line on incident")
    p.add_argument("--trigger", default="manual", choices=("scheduled", "login", "client-launch", "manual"))
    p.add_argument("--dry-run", action="store_true", help="evaluate without writing incident state")
    p.add_argument("--consume-handoff", action="store_true", help="dispatch pending host repair handoff")
    args = p.parse_args(sys.argv[1:] if argv is None else argv[1:])
    report = check_all([Path(v) for v in args.vaults] or None, trigger=args.trigger, dry_run=args.dry_run, consume_handoff=args.consume_handoff)
    open_n, deg_n, st = report["open_incidents"], report.get("degraded_vaults", 0), report["status"]
    if args.json:
        print(json.dumps(report, indent=2))
    elif args.one_line:
        if st in ("incident", "degraded"):
            print(f"BRAINIAC CARE: {open_n} vault job(s) stopped for over 2 awake hours. Ask your assistant to check and repair Brainiac setup." if st == "incident" else "BRAINIAC CARE: care check state could not be verified. Ask your assistant to check Brainiac setup.")
    else:
        print(f"INCIDENT — {open_n} vault(s) need attention" + (f" ({deg_n} degraded)" if deg_n else "") if st == "incident"
              else (f"DEGRADED — {deg_n} vault(s) could not be verified" if deg_n else "DEGRADED — care check state could not be verified") if st == "degraded"
              else f"HEALTHY — {len(report['vaults'])} vault(s) checked")
    return 1 if st in ("incident", "degraded") else 0
if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
