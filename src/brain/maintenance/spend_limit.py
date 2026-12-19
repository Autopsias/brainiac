"""Optional host-wide monthly spending limit for automatic paid work (CONTROL-07).

Policy:
- Off by default (``mode == "unlimited"`` when no store has been initialized).
  Existing owners without a configured limit see zero behavioral change.
- Never inferred from past costs. Only an explicit owner setting sets, changes,
  or clears the limit (including ``0`` and intentional opt-out ``unlimited``).
- Applies only to automatic paid synthesis and automatic paid retries.
  Interactive work and free maintenance (indexing, backup, update checks,
  alerts, mechanical remediation) are excluded and always continue.
- Policy and ledger live in ONE host-private atomic file (``state.json``) with
  strict duplicate-key rejection, parent-dir fsync durability, exact integer
  micro-USD (``1 USD = 1_000_000 micro_usd``), UTC monthly reset (1st of each
  UTC month at 00:00:00Z), unique operation IDs, and monotonic period/clock
  high-water marks. Once initialized, any missing, symlinked, or corrupt state
  file fails closed instead of restoring authorization.
"""
from __future__ import annotations

import contextlib
import datetime
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import json
import os
from pathlib import Path
import secrets
import shutil
import stat as stat_mod
import sys
import tempfile
import threading
from typing import Any, Generator, TypeGuard

from .. import config

SCHEMA_VERSION = 1
CURRENCY = "USD"
MICRO_USD_PER_USD = 1_000_000
_MICRO_DEC = Decimal(MICRO_USD_PER_USD)
RESET_POLICY = "utc_month_first_00:00Z"
STATE_FILENAME = "state.json"
LOCK_FILENAME = "ledger.lock"
PRICING_FILE_ENV = "BRAIN_SPEND_PRICING_FILE"
MAX_RUN_BUDGET_ENV = "BRAIN_SYNTHESIS_MAX_BUDGET_USD"
UNLIMITED_TOKENS = frozenset({"unlimited", "none", "off", "unset"})

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_WIN_LOCK_OFFSET = 1 << 20


class SpendLimitError(RuntimeError):
    """Raised when spending-limit configuration or ledger state is invalid."""


def _thread_lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


def _check_store_dir(sdir: Path) -> bool:
    """Return True if an initialized store exists, False if never created; fail closed on symlinks/files."""
    if sdir.is_symlink():
        raise SpendLimitError(f"spend limit store must not be a symlink: {sdir}")
    if not sdir.exists():
        return False
    if not sdir.is_dir():
        raise SpendLimitError(f"spend limit store is not a directory: {sdir}")
    return True


def _read_regular_text(path: Path, *, what: str) -> str:
    """Read a regular non-symlink UTF-8 file via O_NOFOLLOW; fail closed otherwise."""
    if path.is_symlink():
        raise SpendLimitError(f"{what} must not be a symlink")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise SpendLimitError(f"{what} is missing") from exc
    except OSError as exc:
        raise SpendLimitError(f"{what} unreadable: {exc}") from exc
    try:
        if not stat_mod.S_ISREG(os.fstat(fd).st_mode):
            raise SpendLimitError(f"{what} is not a regular file")
        chunks: list[bytes] = []
        while block := os.read(fd, 1 << 20):
            chunks.append(block)
    finally:
        os.close(fd)
    try:
        return b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SpendLimitError(f"{what} invalid UTF-8: {exc}") from exc


def _flock_fd(fd: int, *, lock: bool) -> None:
    if sys.platform == "win32":
        import msvcrt
        os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK if lock else msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX if lock else fcntl.LOCK_UN)


@contextlib.contextmanager
def _locked_store(store_dir: Path) -> Generator[None, None, None]:
    """Serialize access across threads and processes for an existing store directory."""
    if not _check_store_dir(store_dir):
        raise SpendLimitError("spend limit store is not initialized")
    config.secure_file_permissions(store_dir, 0o700)
    lock_path = store_dir / LOCK_FILENAME
    if lock_path.is_symlink():
        raise SpendLimitError("spend limit lock file must not be a symlink")
    with _thread_lock_for(lock_path):
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            config.secure_file_permissions(lock_path, 0o600)
            _flock_fd(fd, lock=True)
            try:
                yield
            finally:
                _flock_fd(fd, lock=False)
        finally:
            os.close(fd)


def _fsync_dir(directory: Path) -> None:
    """Sync parent directory metadata after atomic rename (POSIX crash durability)."""
    if sys.platform == "win32" or not hasattr(os, "O_DIRECTORY"):
        return
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    if path.is_symlink():
        raise SpendLimitError(f"refusing to write through symlink: {path.name}")
    config.secure_file_permissions(path.parent, 0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        config.secure_file_permissions(Path(tmp_name), 0o600)
        os.replace(tmp_name, path)
        _fsync_dir(path.parent)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _initialize_store_atomically(sdir: Path, payload: dict[str, Any]) -> bool:
    """Atomically publish a brand-new store directory containing ``state.json``."""
    sdir.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{sdir.name}.init.", dir=sdir.parent))
    try:
        config.secure_file_permissions(stage, 0o700)
        _atomic_write_json(stage / STATE_FILENAME, payload)
        try:
            os.rename(stage, sdir)
        except OSError:
            return False
        _fsync_dir(sdir.parent)
        return True
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key: {key!r}")
        out[key] = value
    return out


def _loads_strict_json(text: str, *, what: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except ValueError as exc:
        raise SpendLimitError(f"{what} invalid JSON: {exc}") from exc


def _is_non_bool_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_period(period: Any, *, what: str) -> str:
    if not isinstance(period, str) or len(period) != 7 or period[4] != "-":
        raise SpendLimitError(f"{what}: invalid period {period!r}")
    year_s, month_s = period[:4], period[5:]
    if not (year_s.isdigit() and month_s.isdigit()) or not (1 <= int(month_s) <= 12):
        raise SpendLimitError(f"{what}: invalid period {period!r}")
    return period


def _validate_utc_ts(ts: Any, *, what: str) -> str:
    if not isinstance(ts, str):
        raise SpendLimitError(f"{what}: invalid UTC timestamp {ts!r}")
    try:
        parsed = datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise SpendLimitError(f"{what}: invalid UTC timestamp {ts!r}") from exc
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != ts:
        raise SpendLimitError(f"{what}: non-canonical UTC timestamp {ts!r}")
    return ts


def _resolve_dir(store_dir: Path | None) -> Path:
    return Path(store_dir) if store_dir is not None else config.spend_limit_dir()


def usd_to_micro(value: Any, *, rounding: str = ROUND_CEILING) -> int:
    """Convert a non-negative USD amount into exact integer micro-USD."""
    if isinstance(value, bool) or value is None:
        raise SpendLimitError(f"invalid USD amount: {value!r}")
    text = str(value).strip()
    if not text:
        raise SpendLimitError("USD amount cannot be empty")
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise SpendLimitError(f"invalid USD amount: {value!r}") from exc
    if not dec.is_finite() or dec < 0:
        raise SpendLimitError(f"USD amount must be finite and non-negative: {value!r}")
    return int((dec * _MICRO_DEC).to_integral_value(rounding=rounding))


def micro_to_usd_str(micro: int) -> str:
    """Format integer micro-USD as an exact 6-decimal USD string."""
    return f"{Decimal(int(micro)) / _MICRO_DEC:.6f}"


def format_usd(micro: int | None) -> str:
    """Human-readable USD label (at least 2 decimal places, exact up to 6)."""
    if micro is None:
        return "unlimited"
    whole, frac = micro_to_usd_str(micro).rstrip("0").split(".")
    return f"${whole}.{frac.ljust(2, '0')}"


def parse_limit_setting(raw: Any) -> tuple[str, int | None]:
    """Parse an explicit owner limit setting: non-negative USD or opt-out."""
    if raw is None:
        return "unlimited", None
    if isinstance(raw, bool):
        raise SpendLimitError(f"invalid spend limit value: {raw!r}")
    text = str(raw).strip()
    if not text:
        raise SpendLimitError("spend limit cannot be empty; use 'unlimited' to opt out")
    if text.lower() in UNLIMITED_TOKENS:
        return "unlimited", None
    return "capped", usd_to_micro(text.lstrip("$").strip(), rounding=ROUND_FLOOR)


def utc_now(now: datetime.datetime | None = None) -> datetime.datetime:
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    return now.replace(tzinfo=datetime.timezone.utc) if now.tzinfo is None else now.astimezone(datetime.timezone.utc)


def period_for_utc(ts: datetime.datetime) -> str:
    return ts.strftime("%Y-%m")


def next_reset_utc(period: str) -> str:
    year, month = (int(x) for x in period.split("-"))
    year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return f"{year:04d}-{month:02d}-01T00:00:00Z"


def new_operation_id(provider: str, action: str, vault: str | Path = "") -> str:
    """Mint a unique operation identity for one automatic paid dispatch."""
    vtag = Path(str(vault)).name[:16] if vault else "host"
    clean = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in vtag) or "host"
    return f"{provider}-{action}-{clean}-{utc_now().strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(8)}"


def _unconfigured_policy() -> dict[str, Any]:
    return {"schema": SCHEMA_VERSION, "mode": "unlimited", "limit_micro_usd": None,
            "currency": CURRENCY, "reset_policy": RESET_POLICY, "configured": False, "updated_at": None}


def _new_state(mode: str, limit_micro: int | None, now_dt: datetime.datetime) -> dict[str, Any]:
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"schema": SCHEMA_VERSION, "currency": CURRENCY, "reset_policy": RESET_POLICY,
            "configured": True, "mode": mode, "limit_micro_usd": limit_micro, "updated_at": now_iso,
            "high_water_period": period_for_utc(now_dt), "high_water_utc": now_iso, "operations": {}}


def _validate_policy_fields(data: dict[str, Any]) -> None:
    if not _is_non_bool_int(data.get("schema")) or data.get("schema") != SCHEMA_VERSION:
        raise SpendLimitError(f"unsupported spend limit state schema: {data.get('schema')!r}")
    if data.get("currency") != CURRENCY or data.get("reset_policy") != RESET_POLICY:
        raise SpendLimitError("unsupported spend limit currency or reset_policy")
    if data.get("configured") is not True:
        raise SpendLimitError(f"invalid spend limit configured flag: {data.get('configured')!r}")
    mode, limit_micro = data.get("mode"), data.get("limit_micro_usd")
    ok_unlim = mode == "unlimited" and limit_micro is None
    ok_cap = mode == "capped" and _is_non_bool_int(limit_micro) and limit_micro >= 0
    if not (ok_unlim or ok_cap):
        raise SpendLimitError(f"invalid spend limit policy: mode={mode!r} limit_micro_usd={limit_micro!r}")


def _validate_operation_amounts(op_id: str, op: dict[str, Any], st: str) -> None:
    reserved, actual = op.get("reserved_micro_usd"), op.get("actual_micro_usd")
    if not _is_non_bool_int(reserved) or reserved <= 0:
        raise SpendLimitError(f"operation {op_id!r} has invalid reserved_micro_usd: {reserved!r}")
    if st == "reserved" and actual is not None:
        raise SpendLimitError(f"reserved operation {op_id!r} must not carry actual_micro_usd: {actual!r}")
    if st == "settled" and (not _is_non_bool_int(actual) or actual < 0):
        raise SpendLimitError(f"settled operation {op_id!r} has invalid actual_micro_usd: {actual!r}")
    if st == "cancelled" and actual is not None and (not _is_non_bool_int(actual) or actual != 0):
        raise SpendLimitError(f"cancelled operation {op_id!r} has invalid actual_micro_usd: {actual!r}")


def _validate_pricing_snapshot(op_id: str, snap: Any) -> None:
    if not isinstance(snap, dict) or not isinstance(snap.get("model"), str) or not snap["model"].strip():
        raise SpendLimitError(f"operation {op_id!r} has invalid pricing_snapshot")
    _validate_rate_pair(snap["model"], snap)
    for key in ("enforced_max_input_tokens", "enforced_max_output_tokens"):
        val = snap.get(key)
        if not _is_non_bool_int(val) or val <= 0:
            raise SpendLimitError(f"operation {op_id!r} pricing_snapshot missing positive {key}")


def _validate_operation(op_id: Any, op: Any, *, high_water_period: str) -> None:
    if not isinstance(op_id, str) or not op_id.strip() or not isinstance(op, dict):
        raise SpendLimitError(f"spend ledger has invalid operation entry: {op_id!r}")
    if "op_id" in op and op["op_id"] != op_id:
        raise SpendLimitError(f"spend ledger operation {op_id!r} mismatched op_id {op['op_id']!r}")
    op_period = _validate_period(op.get("period"), what=f"operation {op_id!r}")
    if op_period > high_water_period:
        raise SpendLimitError(f"operation {op_id!r} period {op_period} exceeds high_water_period {high_water_period}")
    st = op.get("status")
    if st not in ("reserved", "settled", "cancelled"):
        raise SpendLimitError(f"operation {op_id!r} has invalid status: {st!r}")
    _validate_operation_amounts(op_id, op, st)
    if op.get("pricing_snapshot") is not None:
        _validate_pricing_snapshot(op_id, op["pricing_snapshot"])


def _validate_state(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise SpendLimitError("spend limit state must be a JSON object")
    _validate_policy_fields(data)
    hw_period = _validate_period(data.get("high_water_period"), what="spend limit high_water_period")
    hw_utc = _validate_utc_ts(data.get("high_water_utc"), what="spend limit high_water_utc")
    if hw_utc[:7] > hw_period:
        raise SpendLimitError(f"spend limit high_water_utc {hw_utc} exceeds high_water_period {hw_period}")
    ops = data.get("operations")
    if not isinstance(ops, dict):
        raise SpendLimitError("spend limit operations must be a JSON object")
    for op_id, op in ops.items():
        _validate_operation(op_id, op, high_water_period=hw_period)
    return data


def _load_state_unlocked(store_dir: Path) -> dict[str, Any]:
    """Load and validate unified ``state.json``; never synthesizes defaults on absence."""
    text = _read_regular_text(store_dir / STATE_FILENAME, what="spend limit state")
    return _validate_state(_loads_strict_json(text, what="spend limit state"))


def _effective_period(state: dict[str, Any], now_dt: datetime.datetime) -> tuple[str, bool]:
    now_period = period_for_utc(now_dt)
    hw_period = state["high_water_period"]
    return (hw_period, True) if now_period < hw_period else (now_period, False)


def _advance_high_water(state: dict[str, Any], now_dt: datetime.datetime) -> bool:
    changed = False
    now_period, now_iso = period_for_utc(now_dt), now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if now_period > state["high_water_period"]:
        state["high_water_period"], changed = now_period, True
    if now_iso > state["high_water_utc"]:
        state["high_water_utc"], changed = now_iso, True
    return changed


def _period_totals(state: dict[str, Any], period: str) -> dict[str, Any]:
    settled = reserved = 0
    unresolved_ids: list[str] = []
    unresolved_in_period: list[str] = []
    for op_id, op in state["operations"].items():
        if op["status"] == "reserved":
            unresolved_ids.append(op_id)
            if op["period"] == period:
                reserved += op["reserved_micro_usd"]
                unresolved_in_period.append(op_id)
        elif op["status"] == "settled" and op["period"] == period:
            settled += op["actual_micro_usd"]
    return {"settled_micro_usd": settled, "reserved_micro_usd": reserved,
            "committed_micro_usd": settled + reserved,
            "unresolved_operations": sorted(unresolved_ids),
            "unresolved_in_period": sorted(unresolved_in_period)}


def _status_from_state(state: dict[str, Any], now_dt: datetime.datetime) -> dict[str, Any]:
    period, clock_regressed = _effective_period(state, now_dt)
    totals = _period_totals(state, period)
    limit_micro = state["limit_micro_usd"]
    remaining = max(0, limit_micro - totals["committed_micro_usd"]) if limit_micro is not None else None
    return {
        "mode": state["mode"], "configured": state["configured"], "currency": CURRENCY,
        "reset_policy": RESET_POLICY, "period": period, "reset_at": next_reset_utc(period),
        "clock_regressed": clock_regressed, "limit_micro_usd": limit_micro,
        "limit_usd": micro_to_usd_str(limit_micro) if limit_micro is not None else None,
        "settled_micro_usd": totals["settled_micro_usd"], "settled_usd": micro_to_usd_str(totals["settled_micro_usd"]),
        "reserved_micro_usd": totals["reserved_micro_usd"], "reserved_usd": micro_to_usd_str(totals["reserved_micro_usd"]),
        "committed_micro_usd": totals["committed_micro_usd"], "committed_usd": micro_to_usd_str(totals["committed_micro_usd"]),
        "remaining_micro_usd": remaining, "remaining_usd": micro_to_usd_str(remaining) if remaining is not None else None,
        "unresolved_operations": totals["unresolved_operations"], "unresolved_count": len(totals["unresolved_operations"]),
    }


def load_config(store_dir: Path | None = None) -> dict[str, Any]:
    """Read host-private spending policy; uninitialized store means unlimited, missing/corrupt state fails closed."""
    sdir = _resolve_dir(store_dir)
    if not _check_store_dir(sdir):
        return _unconfigured_policy()
    with _locked_store(sdir):
        st = _load_state_unlocked(sdir)
    return {k: st.get(k) for k in ("schema", "mode", "limit_micro_usd", "currency", "reset_policy", "configured", "updated_at")}


def is_capped(store_dir: Path | None = None) -> bool:
    return load_config(store_dir)["mode"] == "capped"


def set_limit(raw_value: Any, *, store_dir: Path | None = None, now: datetime.datetime | None = None) -> dict[str, Any]:
    """Persist an explicit owner spending limit (USD decimal, ``0``, or ``unlimited``)."""
    mode, limit_micro = parse_limit_setting(raw_value)
    sdir, now_dt = _resolve_dir(store_dir), utc_now(now)
    if not _check_store_dir(sdir):
        initial = _new_state(mode, limit_micro, now_dt)
        if _initialize_store_atomically(sdir, initial):
            return _status_from_state(initial, now_dt)
    with _locked_store(sdir):
        state = _load_state_unlocked(sdir)
        state.update(mode=mode, limit_micro_usd=limit_micro, configured=True,
                     updated_at=now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        _advance_high_water(state, now_dt)
        _atomic_write_json(sdir / STATE_FILENAME, state)
        return _status_from_state(state, now_dt)


def status(store_dir: Path | None = None, now: datetime.datetime | None = None) -> dict[str, Any]:
    """Return current shared monthly spending limit status without mutating state."""
    sdir, now_dt = _resolve_dir(store_dir), utc_now(now)
    if not _check_store_dir(sdir):
        period = period_for_utc(now_dt)
        zero = micro_to_usd_str(0)
        return {"mode": "unlimited", "configured": False, "currency": CURRENCY, "reset_policy": RESET_POLICY,
                "period": period, "reset_at": next_reset_utc(period), "clock_regressed": False,
                "limit_micro_usd": None, "limit_usd": None, "settled_micro_usd": 0, "settled_usd": zero,
                "reserved_micro_usd": 0, "reserved_usd": zero, "committed_micro_usd": 0, "committed_usd": zero,
                "remaining_micro_usd": None, "remaining_usd": None, "unresolved_operations": [], "unresolved_count": 0}
    with _locked_store(sdir):
        return _status_from_state(_load_state_unlocked(sdir), now_dt)


def _parse_positive_bound(max_charge_usd: Any, *, op_id: str, period: str, remaining: int) -> tuple[int | None, dict[str, Any] | None]:
    if max_charge_usd is None:
        return None, {"allowed": False, "enforced": True, "reason": "missing-price-bound",
                      "detail": "No defensible maximum dollar charge is available; pausing automatic paid action while free maintenance continues.",
                      "op_id": op_id, "period": period, "reset_at": next_reset_utc(period), "remaining_micro_usd": remaining}
    try:
        reserved_micro = usd_to_micro(max_charge_usd, rounding=ROUND_CEILING)
    except SpendLimitError as exc:
        return None, {"allowed": False, "enforced": True, "reason": "invalid-price-bound",
                      "detail": str(exc), "op_id": op_id, "period": period}
    if reserved_micro <= 0:
        return None, {"allowed": False, "enforced": True, "reason": "invalid-price-bound",
                      "detail": "Maximum charge bound for a paid action must be positive", "op_id": op_id, "period": period}
    return reserved_micro, None


def _commit_reservation_locked(
    sdir: Path, state: dict[str, Any], op_id: str, max_charge_usd: Any, *,
    vault: str, provider: str, action: str, now_dt: datetime.datetime,
    pricing_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if state["mode"] == "unlimited":
        return {"allowed": True, "enforced": False, "reason": "no-limit-configured", "op_id": op_id}
    if not isinstance(op_id, str) or not op_id.strip():
        return {"allowed": False, "enforced": True, "reason": "invalid-operation-id",
                "detail": "operation id must be a non-empty string", "op_id": op_id}
    period, clock_regressed = _effective_period(state, now_dt)
    hw_changed = _advance_high_water(state, now_dt)
    if op_id in state["operations"]:
        return {"allowed": False, "enforced": True, "reason": "duplicate-operation-id",
                "detail": f"operation {op_id!r} already exists in the spending ledger", "op_id": op_id, "period": period}
    limit_micro = int(state["limit_micro_usd"])
    totals = _period_totals(state, period)
    remaining = max(0, limit_micro - totals["committed_micro_usd"])
    if limit_micro == 0:
        if hw_changed:
            _atomic_write_json(sdir / STATE_FILENAME, state)
        return {"allowed": False, "enforced": True, "reason": "limit-is-zero",
                "detail": "Monthly spending limit is $0.00; pausing automatic paid action while free maintenance continues.",
                "op_id": op_id, "period": period, "reset_at": next_reset_utc(period),
                "remaining_micro_usd": 0, "clock_regressed": clock_regressed}
    reserved_micro, err = _parse_positive_bound(max_charge_usd, op_id=op_id, period=period, remaining=remaining)
    if err is not None:
        return {**err, "clock_regressed": clock_regressed}
    assert reserved_micro is not None
    if totals["committed_micro_usd"] + reserved_micro > limit_micro:
        if hw_changed:
            _atomic_write_json(sdir / STATE_FILENAME, state)
        return {"allowed": False, "enforced": True, "reason": "limit-exceeded",
                "detail": (f"Needs up to {format_usd(reserved_micro)} but only {format_usd(remaining)} remains "
                           f"of the {format_usd(limit_micro)} monthly limit (resets {next_reset_utc(period)})."),
                "op_id": op_id, "period": period, "reset_at": next_reset_utc(period),
                "reserved_micro_usd": reserved_micro, "remaining_micro_usd": remaining, "clock_regressed": clock_regressed}
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    op_record: dict[str, Any] = {
        "op_id": op_id, "period": period, "vault": str(vault), "provider": str(provider), "action": str(action),
        "status": "reserved", "reserved_micro_usd": reserved_micro, "actual_micro_usd": None,
        "created_at": now_iso, "updated_at": now_iso, "settled_at": None, "cancel_reason": None,
    }
    if pricing_snapshot is not None:
        op_record["pricing_snapshot"] = dict(pricing_snapshot)
    state["operations"][op_id] = op_record
    _atomic_write_json(sdir / STATE_FILENAME, state)
    return {"allowed": True, "enforced": True, "reason": "reserved", "op_id": op_id, "period": period,
            "reset_at": next_reset_utc(period), "reserved_micro_usd": reserved_micro,
            "reserved_usd": micro_to_usd_str(reserved_micro),
            "remaining_micro_usd": limit_micro - (totals["committed_micro_usd"] + reserved_micro),
            "clock_regressed": clock_regressed}


def _resolve_existing_store(store_dir: Path | None, op_id: str | None) -> tuple[Path | None, dict[str, Any] | None]:
    try:
        sdir = _resolve_dir(store_dir)
    except config.HostPathUnsafe as exc:
        return None, {"allowed": False, "enforced": True, "reason": "unsafe-store-path", "detail": str(exc), "op_id": op_id}
    try:
        exists = _check_store_dir(sdir)
    except SpendLimitError as exc:
        return None, {"allowed": False, "enforced": True, "reason": "corrupt-ledger", "detail": str(exc), "op_id": op_id}
    if not exists:
        return None, {"allowed": True, "enforced": False, "reason": "no-limit-configured", "op_id": op_id}
    return sdir, None


def reserve(
    op_id: str, max_charge_usd: Any, *, vault: str = "", provider: str = "", action: str = "",
    work_class: str = "automatic", pricing_snapshot: dict[str, Any] | None = None,
    store_dir: Path | None = None, now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Atomically check and reserve funds for one automatic paid operation."""
    if work_class == "interactive":
        return {"allowed": True, "enforced": False, "reason": "interactive-excluded", "op_id": op_id}
    sdir, early = _resolve_existing_store(store_dir, op_id)
    if early is not None:
        return early
    assert sdir is not None
    with _locked_store(sdir):
        try:
            state = _load_state_unlocked(sdir)
        except SpendLimitError as exc:
            return {"allowed": False, "enforced": True, "reason": "corrupt-ledger", "detail": str(exc), "op_id": op_id}
        return _commit_reservation_locked(
            sdir, state, op_id, max_charge_usd, vault=vault, provider=provider, action=action,
            now_dt=utc_now(now), pricing_snapshot=pricing_snapshot,
        )


def reserve_budget_run(
    *, provider: str, action: str, vault: str | Path, supports_budget_flag: bool,
    requested_bound_usd: Any = None, op_id: str | None = None, work_class: str = "automatic",
    store_dir: Path | None = None, now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Atomically verify a provider-enforced dollar cap (``--max-budget-usd``) and reserve."""
    if work_class == "interactive":
        return {"allowed": True, "enforced": False, "reason": "interactive-excluded", "op_id": op_id}
    sdir, early = _resolve_existing_store(store_dir, op_id)
    if early is not None:
        return early
    assert sdir is not None
    now_dt = utc_now(now)
    with _locked_store(sdir):
        try:
            state = _load_state_unlocked(sdir)
        except SpendLimitError as exc:
            return {"allowed": False, "enforced": True, "reason": "corrupt-ledger", "detail": str(exc), "op_id": op_id}
        if state["mode"] == "unlimited":
            return {"allowed": True, "enforced": False, "reason": "no-limit-configured", "op_id": op_id}
        period, clock_regressed = _effective_period(state, now_dt)
        limit_micro = int(state["limit_micro_usd"])
        remaining = max(0, limit_micro - _period_totals(state, period)["committed_micro_usd"])
        if limit_micro == 0:
            if _advance_high_water(state, now_dt):
                _atomic_write_json(sdir / STATE_FILENAME, state)
            return {"allowed": False, "enforced": True, "reason": "limit-is-zero",
                    "detail": "Monthly spending limit is $0.00; pausing automatic paid synthesis while free maintenance continues.",
                    "op_id": op_id, "period": period, "reset_at": next_reset_utc(period),
                    "remaining_micro_usd": 0, "clock_regressed": clock_regressed}
        if not supports_budget_flag:
            if _advance_high_water(state, now_dt):
                _atomic_write_json(sdir / STATE_FILENAME, state)
            return {"allowed": False, "enforced": True, "reason": "missing-price-bound",
                    "detail": (f"{provider} CLI does not support --max-budget-usd; no provider-enforced dollar bound "
                               "covers total input and output charges. Pausing automatic paid synthesis while free maintenance continues."),
                    "op_id": op_id, "period": period, "reset_at": next_reset_utc(period),
                    "remaining_micro_usd": remaining, "clock_regressed": clock_regressed}
        bound = requested_bound_usd
        if bound is None or (isinstance(bound, str) and not bound.strip()):
            bound = micro_to_usd_str(remaining) if remaining > 0 else "0.000001"
        resolved_op = op_id or new_operation_id(provider, action, vault)
        return _commit_reservation_locked(
            sdir, state, resolved_op, bound, vault=str(vault), provider=provider, action=action, now_dt=now_dt,
        )


def _settle_locked(sdir: Path, state: dict[str, Any], op_id: str, actual_charge_usd: Any, now_dt: datetime.datetime) -> dict[str, Any]:
    op = state["operations"].get(op_id)
    if not isinstance(op, dict):
        raise SpendLimitError(f"unknown operation id: {op_id!r}")
    if actual_charge_usd is None:
        return {"op_id": op_id, "status": op["status"], "settled": False,
                "unresolved": op["status"] == "reserved", "reserved_micro_usd": op.get("reserved_micro_usd")}
    actual_micro = usd_to_micro(actual_charge_usd, rounding=ROUND_CEILING)
    if op["status"] == "settled":
        if op.get("actual_micro_usd") == actual_micro:
            return {"op_id": op_id, "status": "settled", "settled": True, "already_settled": True, "actual_micro_usd": actual_micro}
        raise SpendLimitError(
            f"operation {op_id!r} already settled for {op.get('actual_micro_usd')} micro-USD; refusing conflicting charge {actual_micro}")
    if op["status"] == "cancelled":
        raise SpendLimitError(f"cannot settle cancelled operation {op_id!r}")
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    op.update(status="settled", actual_micro_usd=actual_micro, settled_at=now_iso, updated_at=now_iso)
    _advance_high_water(state, now_dt)
    _atomic_write_json(sdir / STATE_FILENAME, state)
    return {"op_id": op_id, "status": "settled", "settled": True, "already_settled": False,
            "actual_micro_usd": actual_micro, "actual_usd": micro_to_usd_str(actual_micro)}


def settle(op_id: str, actual_charge_usd: Any, *, store_dir: Path | None = None, now: datetime.datetime | None = None) -> dict[str, Any]:
    """Reconcile one actual charge for a reserved operation (idempotent on exact replay)."""
    sdir, now_dt = _resolve_dir(store_dir), utc_now(now)
    with _locked_store(sdir):
        return _settle_locked(sdir, _load_state_unlocked(sdir), op_id, actual_charge_usd, now_dt)


def cancel(
    op_id: str, *, reason: str = "cancelled-before-dispatch",
    store_dir: Path | None = None, now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Release an undispatched reservation (never cancels an already-settled charge)."""
    sdir, now_dt = _resolve_dir(store_dir), utc_now(now)
    with _locked_store(sdir):
        state = _load_state_unlocked(sdir)
        op = state["operations"].get(op_id)
        if not isinstance(op, dict):
            raise SpendLimitError(f"unknown operation id: {op_id!r}")
        if op["status"] == "cancelled":
            return {"op_id": op_id, "status": "cancelled", "already_cancelled": True}
        if op["status"] == "settled":
            raise SpendLimitError(f"cannot cancel already-settled operation {op_id!r}")
        op.update(status="cancelled", actual_micro_usd=0, cancel_reason=str(reason),
                  updated_at=now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        _atomic_write_json(sdir / STATE_FILENAME, state)
        return {"op_id": op_id, "status": "cancelled", "already_cancelled": False}


def check_retry_allowance(required_usd: Any = None, *, store_dir: Path | None = None, now: datetime.datetime | None = None) -> dict[str, Any]:
    """Check whether a scheduled paid retry fits before marking retry intent."""
    try:
        st = status(store_dir=store_dir, now=now)
    except (SpendLimitError, config.HostPathUnsafe) as exc:
        return {"allowed": False, "enforced": True, "reason": "invalid-state", "detail": str(exc)}
    if st["mode"] == "unlimited":
        return {"allowed": True, "enforced": False, "reason": "no-limit-configured"}
    limit_micro, remaining = int(st["limit_micro_usd"]), int(st["remaining_micro_usd"])
    if limit_micro == 0:
        return {"allowed": False, "enforced": True, "reason": "limit-is-zero",
                "detail": "Monthly spending limit is $0.00; paid retry is paused while free maintenance continues.",
                "period": st["period"], "reset_at": st["reset_at"]}
    bound_raw = required_usd if required_usd is not None else os.environ.get(MAX_RUN_BUDGET_ENV, "").strip() or None
    if bound_raw is None:
        return {"allowed": False, "enforced": True, "reason": "missing-price-bound",
                "detail": "A monthly spending limit is active, but no defensible maximum dollar bound is configured for synthesis retry; pausing paid retry.",
                "period": st["period"], "reset_at": st["reset_at"]}
    try:
        need_micro = usd_to_micro(bound_raw, rounding=ROUND_CEILING)
    except SpendLimitError as exc:
        return {"allowed": False, "enforced": True, "reason": "invalid-price-bound", "detail": str(exc)}
    if need_micro <= 0:
        return {"allowed": False, "enforced": True, "reason": "invalid-price-bound", "detail": "Configured retry bound must be positive"}
    if need_micro > remaining:
        return {"allowed": False, "enforced": True, "reason": "limit-exceeded",
                "detail": f"Paid retry needs up to {format_usd(need_micro)} but only {format_usd(remaining)} remains until {st['reset_at']}.",
                "period": st["period"], "reset_at": st["reset_at"]}
    return {"allowed": True, "enforced": True, "reason": "fits",
            "required_micro_usd": need_micro, "remaining_micro_usd": remaining,
            "period": st["period"], "reset_at": st["reset_at"]}


def load_pricing_table(pricing_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load verified per-model pricing JSON (never guesses missing prices)."""
    raw_path = pricing_path or (
        Path(os.environ[PRICING_FILE_ENV]).expanduser() if os.environ.get(PRICING_FILE_ENV, "").strip() else None
    )
    if raw_path is None or not raw_path.exists():
        return {}
    data = _loads_strict_json(_read_regular_text(raw_path, what="pricing file"), what="pricing file")
    if not isinstance(data, dict):
        raise SpendLimitError("pricing file must be a JSON object mapping model -> rates")
    return data


def _validate_rate_pair(model: str, entry: dict[str, Any]) -> tuple[Decimal, Decimal]:
    raw_in, raw_out = entry.get("input_usd_per_1m"), entry.get("output_usd_per_1m")
    if isinstance(raw_in, bool) or isinstance(raw_out, bool) or raw_in is None or raw_out is None:
        raise SpendLimitError(f"invalid pricing rates for model {model!r}")
    try:
        in_rate, out_rate = Decimal(str(raw_in).strip()), Decimal(str(raw_out).strip())
    except InvalidOperation as exc:
        raise SpendLimitError(f"invalid pricing rates for model {model!r}") from exc
    if not (in_rate.is_finite() and out_rate.is_finite()) or in_rate < 0 or out_rate < 0:
        raise SpendLimitError(f"invalid pricing rates for model {model!r}")
    return in_rate, out_rate


def _load_validated_model_rates(model: str | None, pricing_path: Path | None = None) -> tuple[Decimal, Decimal] | None:
    if not model or not isinstance(model, str) or not model.strip():
        return None
    entry = load_pricing_table(pricing_path).get(model)
    if not isinstance(entry, dict) or "input_usd_per_1m" not in entry or "output_usd_per_1m" not in entry:
        return None
    return _validate_rate_pair(model, entry)


def _compute_token_charge_from_rates(in_rate: Decimal, out_rate: Decimal, *, input_tokens: int, output_tokens: int) -> Decimal:
    if not (_is_non_bool_int(input_tokens) and _is_non_bool_int(output_tokens)) or input_tokens < 0 or output_tokens < 0:
        raise SpendLimitError("token counts must be non-negative integers")
    total = (Decimal(input_tokens) * in_rate + Decimal(output_tokens) * out_rate) / _MICRO_DEC
    return Decimal(int((total * _MICRO_DEC).to_integral_value(rounding=ROUND_CEILING))) / _MICRO_DEC


def estimate_token_max_charge_usd(
    model: str | None, *, max_input_tokens: int, max_output_tokens: int, pricing_path: Path | None = None,
) -> Decimal | None:
    """Compute a verified worst-case USD upper bound from enforced input and output token caps."""
    if not (_is_non_bool_int(max_input_tokens) and max_input_tokens > 0 and _is_non_bool_int(max_output_tokens) and max_output_tokens > 0):
        return None
    rates = _load_validated_model_rates(model, pricing_path)
    return None if rates is None else _compute_token_charge_from_rates(
        rates[0], rates[1], input_tokens=max_input_tokens, output_tokens=max_output_tokens)


def compute_token_actual_charge_usd(
    model: str | None, *, input_tokens: int | None, output_tokens: int | None,
    invoice_usd: Any = None, pricing_path: Path | None = None, rates_override: dict[str, Any] | None = None,
) -> Decimal | None:
    """Compute actual charge from a provider invoice or validated rates."""
    if invoice_usd is not None:
        return Decimal(usd_to_micro(invoice_usd, rounding=ROUND_CEILING)) / _MICRO_DEC
    if input_tokens is None or output_tokens is None:
        return None
    if rates_override is not None:
        in_rate, out_rate = _validate_rate_pair(str(rates_override.get("model") or model or ""), rates_override)
    else:
        rates = _load_validated_model_rates(model, pricing_path)
        if rates is None:
            return None
        in_rate, out_rate = rates
    return _compute_token_charge_from_rates(in_rate, out_rate, input_tokens=input_tokens, output_tokens=output_tokens)


def reserve_for_token_run(
    *, model: str | None, max_input_tokens: int | None, max_output_tokens: int | None,
    vault: str | Path, provider: str = "codex", action: str = "weekly-synthesis",
    op_id: str | None = None, pricing_path: Path | None = None,
    store_dir: Path | None = None, now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Reserve a worst-case token-priced charge from ONE pricing read and snapshot those exact rates."""
    sdir, early = _resolve_existing_store(store_dir, op_id)
    if early is not None:
        return early
    assert sdir is not None
    try:
        cfg = load_config(sdir)
    except SpendLimitError as exc:
        return {"allowed": False, "enforced": True, "reason": "corrupt-ledger", "detail": str(exc), "op_id": op_id}
    if cfg["mode"] == "unlimited":
        return {"allowed": True, "enforced": False, "reason": "no-limit-configured", "op_id": op_id}
    if not (_is_non_bool_int(max_input_tokens) and max_input_tokens > 0 and _is_non_bool_int(max_output_tokens) and max_output_tokens > 0):
        return {"allowed": False, "enforced": True, "reason": "missing-price-bound",
                "detail": "Both input and output token caps must be enforced; pausing automatic paid action while free maintenance continues.",
                "op_id": op_id}
    try:
        rates = _load_validated_model_rates(model, pricing_path)
    except SpendLimitError as exc:
        return {"allowed": False, "enforced": True, "reason": "invalid-price-bound", "detail": str(exc), "op_id": op_id}
    if rates is None or not model:
        return {"allowed": False, "enforced": True, "reason": "missing-price-bound",
                "detail": f"No verified pricing found for model {model!r}; pausing automatic paid action while free maintenance continues.",
                "op_id": op_id}
    in_rate, out_rate = rates
    max_charge = _compute_token_charge_from_rates(in_rate, out_rate, input_tokens=max_input_tokens, output_tokens=max_output_tokens)
    snapshot = {"model": model, "input_usd_per_1m": str(in_rate), "output_usd_per_1m": str(out_rate),
                "enforced_max_input_tokens": int(max_input_tokens), "enforced_max_output_tokens": int(max_output_tokens)}
    resolved_op = op_id or os.environ.get("BRAIN_SYNTHESIS_OP_ID", "").strip() or new_operation_id(provider, action, vault)
    return reserve(resolved_op, max_charge, vault=str(vault), provider=provider, action=action,
                   pricing_snapshot=snapshot, store_dir=sdir, now=now)


def settle_token_run(
    op_id: str, *, model: str | None, input_tokens: int | None = None, output_tokens: int | None = None,
    invoice_usd: Any = None, store_dir: Path | None = None, now: datetime.datetime | None = None,
) -> tuple[dict[str, Any], float | None]:
    """Reconcile a token-priced run from provider invoice or snapshotted reservation rates only."""
    sdir, now_dt = _resolve_dir(store_dir), utc_now(now)
    with _locked_store(sdir):
        state = _load_state_unlocked(sdir)
        op = state["operations"].get(op_id)
        if not isinstance(op, dict):
            raise SpendLimitError(f"unknown operation id: {op_id!r}")
        snap = op.get("pricing_snapshot")
        if snap is not None and model and snap.get("model") != model:
            raise SpendLimitError(f"operation {op_id!r} reserved for model {snap.get('model')!r}; refusing settlement for {model!r}")
        if invoice_usd is not None:
            actual: Decimal | None = Decimal(usd_to_micro(invoice_usd, rounding=ROUND_CEILING)) / _MICRO_DEC
        elif input_tokens is None or output_tokens is None:
            actual = None
        else:
            if not isinstance(snap, dict):
                raise SpendLimitError(f"operation {op_id!r} has no pricing_snapshot; refusing to reload mutable pricing at settlement")
            in_rate, out_rate = _validate_rate_pair(snap["model"], snap)
            actual = _compute_token_charge_from_rates(in_rate, out_rate, input_tokens=input_tokens, output_tokens=output_tokens)
        res = _settle_locked(sdir, state, op_id, actual, now_dt)
    return res, (round(float(actual), 6) if actual is not None else None)


def render_status_text(st: dict[str, Any]) -> str:
    """Plain-language summary for ``brain maintain --spend-limit[-status]``."""
    if st["mode"] == "unlimited":
        return f"spend-limit: unlimited (no cap configured; period {st['period']}, resets {st['reset_at']}, interactive work excluded)"
    return (f"spend-limit: {format_usd(st['limit_micro_usd'])}/month (period {st['period']}, resets {st['reset_at']})\n"
            f"  settled: {format_usd(st['settled_micro_usd'])}  reserved: {format_usd(st['reserved_micro_usd'])}  "
            f"remaining: {format_usd(st['remaining_micro_usd'])}  unresolved: {st['unresolved_count']}")
