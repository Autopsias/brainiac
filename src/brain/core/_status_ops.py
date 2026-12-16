"""Assemble the cross-surface BrainCore status report."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .. import __version__, config
from ..retrieval.embed import ONNX_MODEL_SIZE_HINT, model_cache_ready
from ..index import SCHEMA_VERSION
from ..snapshot import snapshot_status
from .._support.core_protocols import CoreBound


def _schema_is_newer(stored: Any) -> bool:
    """Return whether stored state was produced by a newer schema."""
    if stored is None:
        return False
    try:
        return int(stored) > SCHEMA_VERSION
    except (TypeError, ValueError):
        return False


def _index_status(core: Any) -> dict[str, Any]:
    """Read index statistics without making status itself fragile."""
    try:
        return core.index.stats()
    except Exception as exc:  # noqa: BLE001 — returns an error block in place of index stats
        return {"error": f"{type(exc).__name__}: {exc}"}


def _add_embedder_status(core: Any, out: dict[str, Any]) -> None:
    """Surface the live embedder beside the model recorded in index metadata."""
    try:
        live_id = core.index.embedder.model_id
        recorded = out.get("index", {}).get("embed_model")
        matches = recorded is None or recorded == live_id
        out["live_embedder"] = {
            "model_id": live_id,
            "is_hash_fallback": live_id == "hash-v1",
            "matches_index_metadata": matches,
        }
        explicit_hash = os.environ.get("BRAIN_EMBEDDER", "").strip().lower() == "hash"
        cached = model_cache_ready(core.index.embedder)
        pending = not explicit_hash and (not matches or cached is False)
        out["embedder"] = {
            "state": "pending" if pending else "ready",
            "model_id": live_id,
            "cached": cached,
            "index_matches": matches,
        }
        if pending and cached is False:
            out["embedder"]["download_size_hint"] = ONNX_MODEL_SIZE_HINT
    except Exception as exc:  # noqa: BLE001 — reports the embedder blocks as errors
        error = f"{type(exc).__name__}: {exc}"
        out["live_embedder"] = {"error": error}
        out["embedder"] = {"state": "error", "error": error}


def _query_capture_status(core: Any) -> dict[str, Any]:
    """Read the role-contained raw-query capture status."""
    try:
        from .. import querylog

        return querylog.status(core.vault, role=core.role)
    except Exception as exc:  # noqa: BLE001 — returns a disabled query-capture block in error state
        return {
            "enabled": False,
            "state": "error",
            "reason": f"{type(exc).__name__}",
        }


def _cos_status(core: Any) -> dict[str, Any] | None:
    """Read extension/COS queue observability without crashing the status surface.

    ``None`` when no approved HostHookProvider supplies status data."""
    from .. import host_hooks as _host_hooks

    hooks = _host_hooks.providers_with(
        _host_hooks.load_core_hooks(core), "status_extension",
    )
    for provider in hooks:
        try:
            ext = _host_hooks.call_hook_method(
                provider, "status_extension", core, default=None,
            )
            if isinstance(ext, dict) and "data" in ext:
                return ext["data"]
        except Exception as exc:  # noqa: BLE001 — returns an error block as the cos status
            return {"error": f"{type(exc).__name__}: {exc}"}
    return None


def _deliverables_status(core: Any) -> dict[str, Any]:
    """DLV-03: the resolved shelf path, or the refusal + notify_key."""
    try:
        from ..deliverables import shelf as deliverables_shelf

        return deliverables_shelf.status_block(core.vault)
    except Exception as exc:  # noqa: BLE001 — returns an error block as the deliverables status
        return {"error": f"{type(exc).__name__}: {exc}"}


class StatusOpsService(CoreBound):
    """Provide BrainCore's host/VM status operation."""

    def status(
        self, snapshot_dest: str | Path | None = None, today: Any = None
    ) -> dict[str, Any]:
        """Report index, snapshot, maintenance, graph, and COS state."""
        destination = (
            Path(snapshot_dest) if snapshot_dest else config.snapshot_dir(self._host.vault)
        )
        index_status = _index_status(self._host)
        stored_schema = index_status.get("schema_version")
        out: dict[str, Any] = {
            "vault": str(self._host.vault),
            "role": self._host.role,
            "index": index_status,
            "version": {
                "package_version": __version__,
                "index_schema_version": stored_schema,
                "binary_schema_version": SCHEMA_VERSION,
                "index_newer_than_binary": _schema_is_newer(stored_schema),
            },
        }
        _add_embedder_status(self._host, out)
        out["snapshot"] = snapshot_status(destination)
        snapshot_schema = out["snapshot"].get("schema_version")
        out["version"]["snapshot_schema_version"] = snapshot_schema
        out["version"]["snapshot_newer_than_binary"] = _schema_is_newer(snapshot_schema)
        out["pending_drafts"] = self._host._count_pending_drafts()
        out["query_capture"] = _query_capture_status(self._host)
        out["maintain_heartbeat"] = self._host._maintain_heartbeat_summary(today=today)
        out["graph"] = self._host._graph_status()
        cos_block = _cos_status(self._host)
        if cos_block is not None:
            out["cos"] = cos_block
        out["deliverables"] = _deliverables_status(self._host)
        from ..alerts.care import stopped_warning

        warning = stopped_warning(self._host.vault, role=self._host.role)
        if warning:  # only when the background job is known to have stopped
            out["care_warning"] = warning
        return out
