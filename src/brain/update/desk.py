"""Forward a stale host connection to the sealed broker in the installed wheel."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import hashlib
import inspect
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable, NamedTuple

from .._support.mcp_profiles import (
    PROFILE_ENV_VAR,
    PROFILE_GUIDE_ONLY,
    REVOKED_ENV_VAR as REVOKED_ENV_VAR,
    WRITE_TOOLS,
    default_host_principal,
    effective_profile as effective_profile,
    is_access_revoked as is_access_revoked,
    profile_tools,
    resolve_profile,
)
from .._support.skill_pointers import package_file, packaged_skill_catalog
from .._version import __version__
from .model import _read_version_stamp
from .rollback import journal_present

CATALOG_TTL_ENV_VAR = "BRAIN_MCP_CATALOG_TTL_SECONDS"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

_CHILD = """
import inspect
import sys
from pathlib import Path
from brain import config, mcp_adapter
from brain._version import __version__
if (__version__ != sys.argv[1] or config.role() != "host"
        or Path(mcp_adapter.__file__).resolve().parent != Path(sys.argv[2])):
    sys.exit("Brainiac installation changed during handoff")
if "profile" in inspect.signature(mcp_adapter.serve).parameters:
    mcp_adapter.serve(sys.argv[3], profile=sys.argv[4])
elif sys.argv[4] == "interactive":
    mcp_adapter.serve(sys.argv[3])
else:
    sys.exit("Installed Brainiac wheel does not support host-selected MCP profiles")
"""


class CatalogRefreshError(RuntimeError):
    """Fail-closed error for catalog binding, refresh, revocation, or handoff."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


class CatalogBindingKey(NamedTuple):
    """Cache and activation binding key across all five isolation axes."""

    release: str
    principal: tuple[int, str, str, str]
    profile: str
    vault: str
    protocol: str


@dataclass(frozen=True)
class CatalogSnapshot:
    """Deterministic, release-bound tool, resource, and guide catalog."""

    binding: CatalogBindingKey
    tools: tuple[Any, ...]
    tool_digests: dict[str, str]
    schema_digests: dict[str, str]
    resources: tuple[Any, ...]
    resource_digests: dict[str, str]
    guide_digests: dict[str, str]
    catalog_digest: str
    captured_at: float


@dataclass(frozen=True)
class _ActiveWorker:
    """Atomically activated worker + verified catalog for one vault."""

    version: str
    release_identity: str
    binding: CatalogBindingKey
    task: asyncio.Task[Any]
    stop: asyncio.Event
    session: Any
    catalog: CatalogSnapshot


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _sha256_json(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _dump_obj(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if hasattr(obj, "model_dump"):
        return obj.model_dump(by_alias=True, exclude_none=True)
    if isinstance(obj, dict):
        return {k: _dump_obj(v) for k, v in sorted(obj.items())}
    if isinstance(obj, (list, tuple)):
        return [_dump_obj(v) for v in obj]
    return str(obj)


def _tool_fields(tool: Any) -> tuple[str, dict[str, Any], dict[str, Any]]:
    name = str(getattr(tool, "name", ""))
    input_schema = _dump_obj(
        getattr(tool, "inputSchema", None)
        if hasattr(tool, "inputSchema")
        else getattr(tool, "input_schema", None)
    )
    output_schema = _dump_obj(
        getattr(tool, "outputSchema", None)
        if hasattr(tool, "outputSchema")
        else getattr(tool, "output_schema", None)
    )
    schema_payload = {"inputSchema": input_schema, "outputSchema": output_schema}
    full_payload = {
        "name": name,
        "title": getattr(tool, "title", None),
        "description": getattr(tool, "description", None),
        "annotations": _dump_obj(getattr(tool, "annotations", None)),
        **schema_payload,
    }
    return name, full_payload, schema_payload


def _resource_fields(resource: Any) -> tuple[str, dict[str, Any]]:
    uri = str(getattr(resource, "uri", ""))
    payload = {
        "uri": uri,
        "name": getattr(resource, "name", None),
        "mimeType": getattr(resource, "mimeType", getattr(resource, "mime_type", None)),
        "description": getattr(resource, "description", None),
        "meta": _dump_obj(getattr(resource, "meta", None)),
    }
    return uri, payload


def build_catalog_snapshot(
    *,
    release: str,
    principal: tuple[int, str, str, str],
    profile: str,
    vault: Path | str | None,
    protocol: str,
    tools: list[Any] | tuple[Any, ...],
    resources: list[Any] | tuple[Any, ...] = (),
    guide_digests: dict[str, str] | None = None,
    package_root: Path | str | None = None,
    expected_version: str | None = None,
) -> CatalogSnapshot:
    """Build a deterministic, canonically ordered catalog bound to all five axes."""
    canonical_order = {name: idx for idx, name in enumerate(profile_tools(profile))}
    ordered_tools = tuple(
        sorted(tools, key=lambda t: (canonical_order.get(str(getattr(t, "name", "")), 999), str(getattr(t, "name", ""))))
    )
    tool_digests: dict[str, str] = {}
    schema_digests: dict[str, str] = {}
    for tool in ordered_tools:
        name, full_payload, schema_payload = _tool_fields(tool)
        tool_digests[name] = _sha256_json(full_payload)
        schema_digests[name] = _sha256_json(schema_payload)

    ordered_resources = tuple(sorted(resources, key=lambda r: str(getattr(r, "uri", ""))))
    resource_digests: dict[str, str] = {}
    for res in ordered_resources:
        uri, payload = _resource_fields(res)
        resource_digests[uri] = _sha256_json(payload)

    if guide_digests is None:
        try:
            raw_guides = packaged_skill_catalog(
                vault, package_root=package_root, expected_version=expected_version,
            )
        except (OSError, RuntimeError, ValueError, UnicodeError) as exc:
            raise CatalogRefreshError("invalid_skill_bundle", str(exc)) from exc
        guide_digests = {k: _sha256_json(v) for k, v in sorted(raw_guides.items())}

    vault_key = str(Path(vault).resolve()) if vault else ""
    binding = CatalogBindingKey(
        release=release,
        principal=tuple(principal),  # type: ignore[arg-type]
        profile=profile,
        vault=vault_key,
        protocol=protocol,
    )
    digest = _sha256_json({
        "release": binding.release,
        "principal": list(binding.principal),
        "profile": binding.profile,
        "protocol": binding.protocol,
        "tool_digests": tool_digests,
        "resource_digests": resource_digests,
        "guide_digests": guide_digests,
    })
    return CatalogSnapshot(
        binding=binding,
        tools=ordered_tools,
        tool_digests=tool_digests,
        schema_digests=schema_digests,
        resources=ordered_resources,
        resource_digests=resource_digests,
        guide_digests=guide_digests,
        catalog_digest=digest,
        captured_at=time.monotonic(),
    )


def verify_observed_call_contract(
    name: str,
    observed: CatalogSnapshot | None,
    active: CatalogSnapshot,
) -> None:
    """Refuse calls made against a stale target, drifted schema, or changed mutation."""
    if observed is None:
        return
    if name not in active.tool_digests:
        raise CatalogRefreshError(
            "stale_target",
            f"tool {name!r} is no longer present in release {active.binding.release}; refresh or reconnect",
        )
    if observed.binding.release == active.binding.release and observed.catalog_digest == active.catalog_digest:
        return
    if name in WRITE_TOOLS and observed.tool_digests.get(name) != active.tool_digests[name]:
        raise CatalogRefreshError(
            "changed_mutation",
            f"mutation tool {name!r} changed in release {active.binding.release}; refresh or reconnect before calling",
        )
    if observed.schema_digests.get(name) != active.schema_digests[name]:
        raise CatalogRefreshError(
            "schema_drift",
            f"tool {name!r} schema changed in release {active.binding.release}; refresh or reconnect before calling",
        )


def installed_version(vault):
    """Only follow an installed wheel. Never execute a workspace or an editable checkout."""
    stamp = package_file("_version.py", vault)
    if not stamp.is_relative_to(Path(sys.prefix).resolve()) or "site-packages" not in stamp.parts:
        return None
    home = Path(os.environ.get("BRAINIAC_HOME", Path.home() / ".brainiac"))
    if journal_present(home):
        raise RuntimeError("Brainiac is updating. Try again when the update finishes.")
    version = _read_version_stamp(stamp)
    if not version:
        raise RuntimeError("The installed Brainiac version is unavailable.")
    return version if version != __version__ else None


async def _worker(version, vault, profile, ready, stop):
    """Use the new broker's complete validation, audit and egress path. Never replay a failed write."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    resolved_profile = resolve_profile(profile)
    package = package_file("_version.py", vault).parent
    child_env = dict(os.environ)
    child_env[PROFILE_ENV_VAR] = resolved_profile
    params = StdioServerParameters(
        command=sys.executable,
        args=["-I", "-c", _CHILD, version, str(package), str(vault), resolved_profile],
        env=child_env,
        cwd=package.parent,
    )
    try:
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await asyncio.wait_for(session.initialize(), timeout=25)
            setattr(session, "_brain_package_root", package)  # private marker, not on the SDK class
            ready.set_result(session)
            await stop.wait()
    finally:
        if not ready.done():
            ready.set_exception(RuntimeError("The updated Brainiac server could not start."))


def _convert_read_resource_result(result: Any) -> list[Any]:
    from mcp.server.lowlevel.helper_types import ReadResourceContents

    items = getattr(result, "contents", result) or []
    out: list[Any] = []
    for item in items:
        if hasattr(item, "blob") and getattr(item, "blob", None) is not None:
            content: str | bytes = base64.b64decode(item.blob)
        elif hasattr(item, "text") and getattr(item, "text", None) is not None:
            content = item.text
        else:
            content = getattr(item, "content", "")
        out.append(
            ReadResourceContents(
                content=content,
                mime_type=getattr(item, "mime_type", None) or getattr(item, "mimeType", None),
                meta=getattr(item, "meta", None),
            )
        )
    return out


async def _close_worker(worker: _ActiveWorker | None) -> None:
    if worker is None:
        return
    worker.stop.set()
    if not worker.task.done():
        await asyncio.gather(worker.task, return_exceptions=True)


def _default_cache_ttl() -> float:
    raw = os.environ.get(CATALOG_TTL_ENV_VAR, "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            return 0.0
    return 0.0


class Connection:
    """One local worker per vault with atomic release activation and bound catalogs."""

    def __init__(
        self,
        vault,
        *,
        profile: str | None = None,
        protocol: str = "2025-11-25",
        cache_ttl: float | None = None,
        before_activate: Callable[[str, CatalogSnapshot], Any] | None = None,
    ):
        self.vault = vault
        self.profile = resolve_profile(profile)
        self.allowed_tools = frozenset(profile_tools(self.profile))
        self.protocol = protocol
        self.cache_ttl = _default_cache_ttl() if cache_ttl is None else max(0.0, float(cache_ttl))
        self._before_activate = before_activate
        self.lock = asyncio.Lock()
        self._active: _ActiveWorker | None = None
        self._cache: dict[CatalogBindingKey, CatalogSnapshot] = {}
        self.spawned_workers: int = 0
        self.activation_count: int = 0
        self.rollback_count: int = 0

    @property
    def version(self) -> str | None:
        return self._active.version if self._active is not None else None

    @property
    def task(self) -> asyncio.Task[Any] | None:
        return self._active.task if self._active is not None else None

    @property
    def session(self) -> Any:
        return self._active.session if self._active is not None else None

    @property
    def active_catalog(self) -> CatalogSnapshot | None:
        return self._active.catalog if self._active is not None else None

    @property
    def active_workers(self) -> int:
        return 1 if (self._active is not None and not self._active.task.done()) else 0

    def _binding_for(
        self,
        version: str,
        *,
        principal: tuple[int, str, str, str] | None,
        prof: str,
        protocol: str | None,
    ) -> CatalogBindingKey:
        if principal is None:
            principal = default_host_principal(client_scope=prof)
        vault_key = str(Path(self.vault).resolve()) if self.vault else ""
        return CatalogBindingKey(
            release=version,
            principal=tuple(principal),  # type: ignore[arg-type]
            profile=prof,
            vault=vault_key,
            protocol=protocol or self.protocol,
        )

    def _cache_valid(self, worker: _ActiveWorker, target: CatalogBindingKey, *, force_refresh: bool) -> bool:
        if force_refresh or worker.task.done() or worker.binding != target:
            return False
        if self.cache_ttl > 0.0 and (time.monotonic() - worker.catalog.captured_at) >= self.cache_ttl:
            return False
        return True

    def invalidate_now(self) -> None:
        """Synchronously detach active worker and clear cached catalog on revocation."""
        active = self._active
        self._active = None
        self._cache.clear()
        if active is not None:
            active.stop.set()
            if not active.task.done():
                active.task.cancel()

    async def close(self):
        active = self._active
        self._active = None
        self._cache.clear()
        await _close_worker(active)

    async def invalidate(self):
        """Immediately invalidate cached catalog entries and close any active worker."""
        self.invalidate_now()
        async with self.lock:
            await self.close()

    def _assert_release_matches(self, version: str, task: asyncio.Task[Any], server: Any, phase: str) -> None:
        if task.done():
            raise CatalogRefreshError("activation_failed", f"worker for {version} exited {phase}")
        if is_access_revoked(server):
            raise CatalogRefreshError("revoked_access", "MCP access has been revoked")
        disk_now = installed_version(self.vault)
        if disk_now != version:
            raise CatalogRefreshError(
                "mixed_version",
                f"installed release changed from {version!r} to {disk_now!r} {phase}",
            )

    async def _fetch_worker_catalog(
        self,
        session: Any,
        version: str,
        prof: str,
        binding: CatalogBindingKey,
        allowed: frozenset[str],
    ) -> CatalogSnapshot:
        try:
            listed = await asyncio.wait_for(session.list_tools(), timeout=15)
        except CatalogRefreshError:
            raise
        except BaseException as exc:
            code = "invalid_skill_bundle" if "invalid_skill_bundle" in str(exc) else "activation_failed"
            raise CatalogRefreshError(code, str(exc)) from exc
        tools = list(getattr(listed, "tools", listed) or [])
        if not tools:
            raise CatalogRefreshError("activation_failed", f"worker for {version} returned an empty catalog")
        unexpected = [t.name for t in tools if t.name not in allowed]
        if unexpected:
            raise CatalogRefreshError(
                "mixed_version",
                f"worker for {version} exposed tools outside profile {prof!r}: {sorted(unexpected)}",
            )
        try:
            res_reply = await asyncio.wait_for(session.list_resources(), timeout=10)
            resources = list(getattr(res_reply, "resources", res_reply) or [])
        except (TimeoutError, RuntimeError, ValueError, OSError):
            resources = []
        pkg_root = getattr(session, "_brain_package_root", None)
        return build_catalog_snapshot(
            release=version,
            principal=binding.principal,
            profile=prof,
            vault=self.vault,
            protocol=binding.protocol,
            tools=tools,
            resources=resources,
            package_root=pkg_root,
            expected_version=version if pkg_root is not None else None,
        )

    async def _stage_candidate(
        self,
        version: str,
        prof: str,
        binding: CatalogBindingKey,
        allowed: frozenset[str],
        *,
        server: Any = None,
    ) -> _ActiveWorker:
        ready: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        stop = asyncio.Event()
        task = asyncio.create_task(_worker(version, self.vault, prof, ready, stop))
        self.spawned_workers += 1
        try:
            session = await asyncio.wait_for(ready, timeout=30)
            self._assert_release_matches(version, task, server, "during activation")
            catalog = await self._fetch_worker_catalog(session, version, prof, binding, allowed)
            if self._before_activate is not None:
                hook_result = self._before_activate(version, catalog)
                if inspect.isawaitable(hook_result):
                    await hook_result
            self._assert_release_matches(version, task, server, "before activation commit")
            return _ActiveWorker(
                version=version,
                release_identity=version,
                binding=binding,
                task=task,
                stop=stop,
                session=session,
                catalog=catalog,
            )
        except BaseException:
            stop.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def _ensure_active(
        self,
        *,
        principal: tuple[int, str, str, str] | None = None,
        protocol: str | None = None,
        force_refresh: bool = False,
        server: Any = None,
    ) -> _ActiveWorker | None:
        if is_access_revoked(server):
            await self.close()
            raise CatalogRefreshError("revoked_access", "MCP access has been revoked")
        prof = effective_profile(self.profile)
        allowed = frozenset(profile_tools(prof))
        version = installed_version(self.vault)
        if not version:
            if self._active is not None:
                await self.close()
            return None
        binding = self._binding_for(version, principal=principal, prof=prof, protocol=protocol)
        if self._active is not None and self._cache_valid(self._active, binding, force_refresh=force_refresh):
            return self._active
        previous = self._active
        try:
            candidate = await self._stage_candidate(version, prof, binding, allowed, server=server)
        except BaseException:
            if previous is not None and not previous.task.done() and not is_access_revoked(server):
                self._active = previous
                self.rollback_count += 1
            else:
                self._active = None
            raise
        # Atomic activation commit: swap pointer first, then retire previous worker.
        self._active = candidate
        self._cache[binding] = candidate.catalog
        self.activation_count += 1
        await _close_worker(previous)
        return candidate

    async def list_tools(
        self,
        *,
        principal: tuple[int, str, str, str] | None = None,
        protocol: str | None = None,
        force_refresh: bool = False,
        server: Any = None,
    ) -> tuple[list[Any], CatalogSnapshot] | None:
        if is_access_revoked(server):
            self.invalidate_now()
            raise CatalogRefreshError("revoked_access", "MCP access has been revoked")
        async with self.lock:
            active = await self._ensure_active(
                principal=principal, protocol=protocol, force_refresh=force_refresh, server=server,
            )
            if active is None:
                return None
            return list(active.catalog.tools), active.catalog

    async def list_resources(
        self,
        *,
        principal: tuple[int, str, str, str] | None = None,
        protocol: str | None = None,
        server: Any = None,
    ) -> list[Any] | None:
        if is_access_revoked(server):
            self.invalidate_now()
            raise CatalogRefreshError("revoked_access", "MCP access has been revoked")
        async with self.lock:
            active = await self._ensure_active(
                principal=principal, protocol=protocol, server=server,
            )
            if active is None:
                return None
            return list(active.catalog.resources)

    async def read_resource(
        self,
        uri: Any,
        *,
        principal: tuple[int, str, str, str] | None = None,
        protocol: str | None = None,
        server: Any = None,
    ) -> list[Any] | None:
        if is_access_revoked(server):
            self.invalidate_now()
            raise CatalogRefreshError("revoked_access", "MCP access has been revoked")
        if effective_profile(self.profile) == PROFILE_GUIDE_ONLY and not str(uri).startswith("skill://brainiac/"):
            raise CatalogRefreshError(
                "forbidden_resource",
                f"resource {str(uri)!r} is not enabled for profile 'guide_only'",
            )
        async with self.lock:
            active = await self._ensure_active(
                principal=principal, protocol=protocol, server=server,
            )
            if active is None:
                return None
            if is_access_revoked(server):
                await self.close()
                raise CatalogRefreshError("revoked_access", "MCP access has been revoked")
            reply = await active.session.read_resource(str(uri))
            return _convert_read_resource_result(reply)

    async def forward(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        observed_catalog: CatalogSnapshot | None = None,
        principal: tuple[int, str, str, str] | None = None,
        protocol: str | None = None,
        server: Any = None,
    ):
        if is_access_revoked(server):
            self.invalidate_now()
            raise CatalogRefreshError("revoked_access", "MCP access has been revoked")
        prof = effective_profile(self.profile)
        allowed = frozenset(profile_tools(prof))
        if name not in allowed:
            raise ValueError(
                f"tool {name!r} is not enabled for profile {prof!r}"
            )
        async with self.lock:
            active = await self._ensure_active(
                principal=principal, protocol=protocol, server=server,
            )
            if active is None:
                if observed_catalog is not None:
                    if server is not None and hasattr(server, "_local_catalog_snapshot"):
                        parent_snap = await server._local_catalog_snapshot(
                            principal=principal, profile=prof, protocol=protocol or self.protocol,
                        )
                        verify_observed_call_contract(name, observed_catalog, parent_snap)
                    elif observed_catalog.binding.release != __version__:
                        code = "changed_mutation" if name in WRITE_TOOLS else "schema_drift"
                        raise CatalogRefreshError(
                            code,
                            f"tool {name!r} observed release {observed_catalog.binding.release!r} "
                            f"does not match parent release {__version__!r}; refresh or reconnect",
                        )
                return None
            verify_observed_call_contract(name, observed_catalog, active.catalog)
            if is_access_revoked(server):
                await self.close()
                raise CatalogRefreshError("revoked_access", "MCP access has been revoked")
            try:
                return await active.session.call_tool(name, arguments)
            except BaseException as exc:
                await self.close()
                if name in WRITE_TOOLS:
                    raise CatalogRefreshError(
                        "uncertain_write",
                        f"mutation {name!r} ended with uncertain outcome; never replayed ({exc})",
                    ) from exc
                raise


async def run(server):
    server._desk_update = Connection(
        server._brain_vault,
        profile=getattr(server, "_brain_profile", None),
    )
    try:
        await server.run_stdio_async()
    finally:
        event_hub = getattr(server, "_brain_event_hub", None)
        if event_hub is not None:
            await event_hub.shutdown()
        task_mgr = getattr(server, "_brain_task_manager", None)
        if task_mgr is not None:
            await task_mgr.shutdown()
        await server._desk_update.close()
