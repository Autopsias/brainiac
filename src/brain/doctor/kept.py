"""The kept result of the last full check with no fault, one file for each vault.

The hourly health report writes and reads it. The check looks at the whole computer, so
every ``run_doctor`` that finds a fault, or stops, drops the kept results of all vaults."""
from __future__ import annotations

import functools
import logging
import uuid
from pathlib import Path
from typing import Any, Callable

from .. import config_hostpaths as hp
from .._support.regular_file import read_regular_text
from ..atomic_temp import write_bytes_durable


def _folder() -> Path:
    return hp.host_private_base() / "doctor-last-good"


def kept_path(vault: Path) -> Path:
    return hp.proven_off_mount(_folder(), vault, what="doctor result dir") / f"{hp.vault_slug8(vault)}.json"


def last_drop() -> str:
    """The mark of the last drop. Read it before a check and keep it with the result: a
    drop during the check changes the mark, and the result then never matches."""
    try:
        return read_regular_text(_folder() / "last-drop")
    except FileNotFoundError:
        return ""


def drop_kept_reports() -> None:
    folder = _folder()
    try:
        if not folder.is_dir():
            return  # made before the first check that can be kept: nothing to drop
        try:
            for path in folder.glob("*.json"):
                path.unlink(missing_ok=True)
        finally:
            write_bytes_durable(folder / "last-drop", uuid.uuid4().hex.encode("ascii"))
    except OSError as exc:
        logging.getLogger(__name__).warning("doctor: kept result not dropped: %s", exc)


def drops_kept_reports_on_fault(check: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    @functools.wraps(check)
    def run(*args: Any, **kwargs: Any) -> dict[str, Any]:
        ok = False
        try:
            report = check(*args, **kwargs)
            ok = report["ok"]
            return report
        finally:
            if not ok:
                drop_kept_reports()
    return run
