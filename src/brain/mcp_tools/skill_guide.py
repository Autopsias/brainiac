"""Register the host engine's read-only skill guide tool and native Skills extension."""
from __future__ import annotations

from typing import Any

from ._dispatch import dispatch
from ._events import events_eligible
from ._skill_guide import (
    broker_get_skill,
    broker_list_skills,
    skills_extension_advertisement,
)
from ._tasks import tasks_extension_advertisement


def _register_native_skills_handlers(server: Any) -> None:
    """Register ``server/discover``, ``skills/list``, and ``skills/get`` on the low-level server."""
    lowlevel = getattr(server, "_lowlevel_server", None)
    if lowlevel is None or not hasattr(lowlevel, "add_request_handler"):
        return

    from mcp import types
    from mcp.shared.exceptions import MCPError
    from mcp.types import INVALID_PARAMS, METHOD_NOT_FOUND
    from pydantic import Field

    class SkillsListParams(types.PaginatedRequestParams):
        limit: int | None = Field(default=None, ge=1, le=50)

    class SkillsGetParams(types.RequestParams):
        name: str

    async def _handle_discover(ctx: Any, _params: Any) -> types.DiscoverResult:
        proto = str(getattr(ctx, "protocol_version", None) or "2026-07-28")
        exts = dict(lowlevel.extensions or {})
        exts.update(skills_extension_advertisement(server, protocol=proto))
        exts.update(tasks_extension_advertisement(server, protocol=proto))
        caps = lowlevel.get_capabilities(
            extensions=exts or None,
            protocol_version=proto,
        )
        if caps.resources is not None:
            caps.resources.subscribe = events_eligible(server, context=ctx)[0]
        return types.DiscoverResult(
            supported_versions=["2026-07-28"],
            capabilities=caps,
            instructions=lowlevel.instructions,
        )

    async def _handle_skills_list(ctx: Any, params: SkillsListParams) -> dict[str, Any]:
        proto = str(getattr(ctx, "protocol_version", None) or "")
        try:
            return broker_list_skills(
                server, cursor=params.cursor, limit=params.limit, protocol=proto,
            )
        except PermissionError as exc:
            raise MCPError(code=METHOD_NOT_FOUND, message=str(exc)) from exc
        except ValueError as exc:
            raise MCPError(code=INVALID_PARAMS, message=str(exc)) from exc

    async def _handle_skills_get(ctx: Any, params: SkillsGetParams) -> dict[str, Any]:
        proto = str(getattr(ctx, "protocol_version", None) or "")
        try:
            return broker_get_skill(server, name=params.name, protocol=proto)
        except PermissionError as exc:
            raise MCPError(code=METHOD_NOT_FOUND, message=str(exc)) from exc
        except ValueError as exc:
            raise MCPError(code=INVALID_PARAMS, message=str(exc)) from exc

    lowlevel.add_request_handler("server/discover", types.RequestParams, _handle_discover)
    lowlevel.add_request_handler("skills/list", SkillsListParams, _handle_skills_list)
    lowlevel.add_request_handler("skills/get", SkillsGetParams, _handle_skills_get)


def register(server: Any, *, core: Any) -> None:
    @server.tool()
    def skill_guide(name: str) -> dict:
        """Return the named skill from packaged engine files only, never vault content."""
        return dispatch("skill_guide", {"name": name}, core=core)

    _register_native_skills_handlers(server)
