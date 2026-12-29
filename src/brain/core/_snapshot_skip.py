"""Keep the last Cowork copy when nothing that feeds it changed.

Only the hourly job asks for this. In doubt the answer is always "publish": an
unreadable record, a missing key or a failed read never keeps an old copy."""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

from .. import config
from .._support.regular_file import read_regular_text
from ..atomic_temp import write_bytes_durable
from ..snapshot import SNAPSHOT_DB, SnapshotManifest, check_signed_snapshot, read_manifest

logger = logging.getLogger(__name__)

RECORD = "snapshot-published.json"
#: Below the 24 h age limit of the readers, with room for a late hourly run.
MAX_AGE_SECONDS = 12 * 3600


def _index_digest(source_db: Path) -> str:
    """SHA-256 over every row of every table, the unmerged WAL included.

    Not the file bytes: each sync rewrites equal ``meta`` rows, so the file
    changes every hour with no change in what it says. Not a chosen set of
    columns either: a column left out would hide its change from Cowork."""
    h = hashlib.sha256()
    con = sqlite3.connect(f"{source_db.absolute().as_uri()}?mode=ro", uri=True)
    con.text_factory = bytes
    try:
        con.execute("BEGIN")  # one state for all tables
        tables = con.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        for name, sql in tables:
            h.update(repr((name, sql)).encode())
            if (sql or b"").upper().startswith(b"CREATE VIRTUAL"):
                continue  # its rows are in its own shadow tables, listed here too
            quoted = '"' + name.decode().replace('"', '""') + '"'
            width = len(con.execute(f"SELECT * FROM {quoted} LIMIT 0").description)  # nosec B608
            order = ",".join(str(i + 1) for i in range(width))
            for row in con.execute(f"SELECT * FROM {quoted} ORDER BY {order}"):  # nosec B608
                for value in row:
                    data = value if isinstance(value, bytes) else repr(value).encode()
                    h.update(b"%s%d:" % (type(value).__name__.encode(), len(data)))
                    h.update(data)
    finally:
        con.close()
    return h.hexdigest()


def copy_inputs(
    source_db: Path, dest_dir: Path, *, withheld: set[str],
    conflict_floors: tuple[dict[str, str], dict[str, str]], raw_zone_floor: str | None,
) -> dict[str, Any] | None:
    """Everything that decides the content of the copy; ``None`` = cannot tell."""
    try:
        from .. import __version__, audit
        from ..index import SCHEMA_VERSION

        # THE list. A new rule that changes the published copy must join it here,
        # or the hourly job keeps an old copy for up to 12 hours after the change.
        return {
            "source_index": _index_digest(source_db),
            "withheld_notes": sorted(withheld),
            "conflict_levels_by_id": conflict_floors[0],
            "conflict_levels_by_path": conflict_floors[1],
            "raw_zone_level": raw_zone_floor,
            "signing_key_id": hashlib.sha256(audit.public_key_pem()).hexdigest(),
            "schema_version": SCHEMA_VERSION,
            "engine_version": __version__,
            "destination": str(dest_dir),
        }
    except Exception as exc:  # noqa: BLE001 — logs a warning; None makes the caller publish
        logger.warning("snapshot inputs unreadable; the copy is published: %s", exc)
        return None


def _record_path(source_db: Path, vault: Path) -> Path:
    return config.proven_off_mount(source_db.parent, vault, what="snapshot record dir") / RECORD


def remember_copy(
    source_db: Path, vault: Path, inputs: dict[str, Any] | None, manifest: SnapshotManifest,
) -> None:
    """Record what the copy just published was made from. Never fails the publish:
    a record left from an earlier copy no longer equals the manifest."""
    try:
        text = json.dumps({"inputs": inputs, "manifest": manifest.to_dict()}, indent=2) + "\n"
        write_bytes_durable(_record_path(source_db, vault), text.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001 — logs a warning; the next hourly run publishes again
        logger.warning("snapshot record not written: %s", exc)


def unchanged_copy(
    source_db: Path, vault: Path, dest_dir: Path, inputs: dict[str, Any] | None,
) -> SnapshotManifest | None:
    """The manifest of the published copy when it can stay, else ``None``.

    ``dest_dir`` can be VM-writable, so the manifest must equal the host-private
    record: an older copy of this host, put back there, is signed as well."""
    if inputs is None:
        return None
    try:
        record = json.loads(read_regular_text(_record_path(source_db, vault)))
        manifest = read_manifest(dest_dir)
        if manifest is None or record["inputs"] != inputs or record["manifest"] != manifest.to_dict():
            return None
        if not 0 <= time.time() - manifest.created_epoch < MAX_AGE_SECONDS:
            return None
        published = dest_dir / SNAPSHOT_DB
        if published.is_symlink():
            return None
        check_signed_snapshot(dest_dir, published)
        return manifest
    except Exception as exc:  # noqa: BLE001 — no proof that the copy is good: publish a new one
        logger.info("published snapshot not kept: %s", exc)
        return None
