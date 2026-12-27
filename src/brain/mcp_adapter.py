"""Optional MCP facade for the read-only Chat tab transport.

The adapter keeps the public verb table and trust gate stable while the
individual read bodies live in :mod:`brain.mcp_tools._verbs`.

TWO SEAMS, TWO DIFFERENT GUARANTEES (closed-stacks S02, DESK-01)
---------------------------------------------------------------
Do not read either one as doing the other's job.

1. **The registration seam** — :mod:`brain.mcp_tools`. Each module exposes
   ``register(server, *, core)``; :func:`brain.mcp_tools.load` imports them and
   calls each in turn. It exists so s03/s04/s05 each ADD A FILE instead of all
   editing ``serve()``. On its own a seam guarantees nothing: any code calling
   ``@server.tool()`` directly would escape it. So :class:`BrokerServer`
   overrides ``add_tool`` — which is where ``FastMCP.tool()`` and
   ``FastMCP.add_tool()`` both land — and REFUSES a registration made outside
   ``load()``. It also refuses the ``tools=`` constructor argument, which is a
   SECOND door: ``FastMCP.__init__`` passes that list straight to
   ``ToolManager`` without calling ``add_tool`` (mcp 1.28.1, ``server.py:158``
   -> ``:214``). ``add_resource``, ``resource()`` and ``add_prompt`` are
   refused the same way: ``resources/read`` and ``prompts/get`` are separate
   protocol handlers that never reach ``call_tool``, so a resource returning a
   note body would be a content surface with no tally and no SEC-06 row.
   ``completion()`` is refused for exactly that reason: it installs a THIRD
   such handler, ``request_handlers[CompleteRequest]``, which is content-
   capable and equally unmediated. ``custom_route()`` is refused for a weaker
   one — it appends a Starlette route, which only binds on ``sse_app`` /
   ``streamable_http_app`` while ``serve()`` runs stdio, so it is a door that
   is unreachable today rather than an open one; the guard is three lines.

   ``resource()``, ``completion()`` and ``custom_route()`` register nothing
   when CALLED — each returns a decorator that registers when it is APPLIED,
   so refusing in the method body alone guarded only the moment the decorator
   was obtained. Round 3 of the 2026-08-28 review reproduced a decorator
   retained across the seal and applied after it, which registered.
   :func:`_guard_at_application` now re-runs the refusal inside the decorator
   those three return.

   Which public methods those are is NOT decided by this paragraph. It is
   pinned by ``test_every_public_fastmcp_method_is_classified``, which walks
   ``dir(FastMCP)`` and fails when the SDK grows an attribute nobody has
   CLASSIFIED — because prose claiming an enumeration is complete has been
   wrong here twice. It forces the reading; it does not do it, so a name
   filed in the wrong bucket still passes. Beyond the public surface sit the
   private handles
   (``server._tool_manager`` / ``server._resource_manager`` by hand,
   ``server._mcp_server.call_tool``, which rebinds the ``tools/call``
   handler); each needs code already running inside the broker process, and a
   remote MCP client has none of them.

2. **The mediation boundary** — :meth:`BrokerServer.call_tool`, wrapping
   :func:`brain.mcp_tools._mediation.mediate` (that module holds the tally reset, the
   fail-closed record and the four outcomes; every public name there is
   re-exported here, so ``mcp_adapter.mediate`` and
   ``mcp_adapter.BODYLESS_TOOLS`` are unchanged addresses. ``call_tool`` and
   ``dispatch`` ask ``declared_bodyless()`` at call time. It intersects the
   registry, ``_mediation`` and THIS name, so narrowing any one of them reaches
   both routes and widening only one exempts nothing).
   Measured on the installed package (``mcp`` 1.28.1, the official Python SDK)
   on 2026-08-27:
   ``FastMCP._setup_handlers`` binds ``self.call_tool`` as THE ``tools/call``
   handler, and it is the single method every tool invocation routes through
   regardless of how or when the tool was registered. The bundled FastMCP has
   no tool-call middleware — the ``Middleware`` importable from
   ``mcp.server.fastmcp.server`` is ``starlette.middleware.Middleware`` (HTTP),
   and ``Middleware.on_call_tool`` belongs to the standalone ``fastmcp``
   package, which is not installed and would be a new dependency. So the
   override is the mechanism: it resets the per-call egress tally and flushes
   the SEC-06 read record FAIL-CLOSED around every call.

**What the mediation boundary does NOT do: it does not filter.** Filtering
lives in the CLI-backed handler bodies (:mod:`brain.mcp_tools._verbs`, which route
through ``egress.apply_gate``). Interception proves the RECORD, not the FILTER.
Two different holes follow from that, and only one of them is closed here. A
body that never reaches the gate at all is caught: its tally is empty, so
``mediate`` raises :class:`UngatedToolError` — no document, no record — unless
the tool is DECLARED in :data:`BODYLESS_TOOLS`, which is what declaring it
means. A body that DOES gate but gates the WRONG content is not caught, and
cannot be: the tally counts gate CALLS, not what went through them, so such a
call is indistinguishable from a correct one here. It is then recorded or not
by exactly the four outcomes that govern every other call — which is why "it is
recorded" is not something this layer may promise about it. So the honest
statement is: every registered tool came through the seam, and no call returns
having skipped the gate unless it was declared bodyless. Whether a seam
module's body gates the RIGHT content is covered by its own test and by S06's
whole-surface property tests. What a returning call leaves BEHIND is a separate
question with four answers, in :func:`brain.mcp_tools._mediation.mediate`.
"""
from __future__ import annotations

from contextvars import ContextVar as _ContextVar
import functools as _functools
import inspect as _inspect
from typing import TYPE_CHECKING, Any

_ACTIVE_PROTOCOL: _ContextVar[str | None] = _ContextVar(
    "_brain_active_protocol", default=None,
)


def _resolve_protocol(server: Any, context: Any = None) -> str:
    """Resolve the negotiated MCP protocol version for the active request."""
    req_ctx = getattr(context, "request_context", None)
    req_proto = getattr(req_ctx, "protocol_version", None)
    if req_proto:
        return str(req_proto)
    ctx_session = getattr(req_ctx, "session", None)
    negotiated = getattr(ctx_session, "protocol_version", None)
    if negotiated:
        return str(negotiated)
    active = _ACTIVE_PROTOCOL.get()
    if active:
        return active
    return str(getattr(server, "_brain_protocol", "2025-11-25"))

from . import classification as cls
from . import config
from .core import BrainCore
from .mcp_tools._mediation import (  # re-exported: the mediation boundary lives there
    BODYLESS_TOOLS,
    ReadRecordError,
    UngatedToolError,
    declared_bodyless as _declared_bodyless,
    in_mediated_call,
    mediate,
    read_log_regime,
    set_bodyless_narrowing as _set_bodyless_narrowing,
)
from .mcp_tools._capture_verbs import CaptureRecordError
from .mcp_tools._catalog import (
    DEFAULT_PROFILE as DEFAULT_PROFILE,
    GUIDE_ONLY_TOOLS as GUIDE_ONLY_TOOLS,
    PROFILE_ENV_VAR as PROFILE_ENV_VAR,
    PROFILE_GUIDE_ONLY as PROFILE_GUIDE_ONLY,
    PROFILE_INTERACTIVE as PROFILE_INTERACTIVE,
    PROFILE_READ_ONLY as PROFILE_READ_ONLY,
    PROFILES as PROFILES,
    Principal as Principal,
    TOOL_CATALOG as TOOL_CATALOG,
    TOOL_SPEC_BY_NAME as TOOL_SPEC_BY_NAME,
    ToolSpec as ToolSpec,
    _ACTIVE_PROFILE,
    profile_tools as profile_tools,
    resolve_principal as resolve_principal,
    resolve_profile as resolve_profile,
)
from .mcp_tools._results import (
    SafeResultError as SafeResultError,
    decode_cursor as decode_cursor,
    encode_cursor as encode_cursor,
    new_cursor_key as _new_cursor_key,
    run_mediated_tool_call as _run_mediated_tool_call,
    sanitize_external_payload as sanitize_external_payload,
)
from .mcp_tools._schemas import (
    RESULT_COMPATIBILITY_BY_NAME as RESULT_COMPATIBILITY_BY_NAME,
    RESULT_COMPATIBILITY_TABLE as RESULT_COMPATIBILITY_TABLE,
    SAFE_ERROR_REASONS as SAFE_ERROR_REASONS,
    TOOL_OUTPUT_SCHEMAS as TOOL_OUTPUT_SCHEMAS,
)
from .mcp_tools._dispatch import (
    _CLI_VERB as _CLI_VERB,
    _HANDLERS as _HANDLERS,
    _MCP_NAME as _MCP_NAME,
    READ_TOOLS as READ_TOOLS,
    TOOLS as TOOLS,
    WRITE_TOOLS as WRITE_TOOLS,
    dispatch as dispatch,
)
from .mcp_tools._capture_verbs import dispatch_capture as dispatch_capture
from .mcp_tools._housekeeping_verbs import (
    dispatch_alerts as dispatch_alerts,
    dispatch_exceptions as dispatch_exceptions,
)
from .mcp_tools._intake_verbs import (
    dispatch_receipt_status as dispatch_receipt_status,
)
from .mcp_tools._elicitation import (
    CLARIFICATION_TIMEOUT_ENV_VAR as CLARIFICATION_TIMEOUT_ENV_VAR,
    CLARIFICATION_TTL_ENV_VAR as CLARIFICATION_TTL_ENV_VAR,
    ELICITATION_OPT_IN_ENV_VAR as ELICITATION_OPT_IN_ENV_VAR,
    ClarificationStore as _ClarificationStore,
    ElicitationCapabilities as ElicitationCapabilities,
    elicitation_opted_in as elicitation_opted_in,
    resolve_elicitation_capabilities as resolve_elicitation_capabilities,
    set_elicitation_opt_in as set_elicitation_opt_in,
)
from .mcp_tools._view_verbs import (
    APPROVED_VIEW_URI as APPROVED_VIEW_URI,
    VIEW_DISABLE_ENV_VAR as VIEW_DISABLE_ENV_VAR,
    VIEW_MIME_TYPE as VIEW_MIME_TYPE,
    VIEW_RESOURCE_META as VIEW_RESOURCE_META,
    ViewAssetError as ViewAssetError,
    _ACTIVE_REQUEST_CAPS,
    _ACTIVE_VIEW_CAPABILITIES,
    broker_list_resources as _broker_list_resources,
    broker_read_resource as _broker_read_resource,
    dispatch_evidence_view as dispatch_evidence_view,
    load_verified_view_html as load_verified_view_html,
    resolve_ui_capabilities as resolve_ui_capabilities,
    set_client_capabilities as set_client_capabilities,
)
from .mcp_tools._skill_guide import (
    SKILLS_EXTENSION_KEY as SKILLS_EXTENSION_KEY,
    SKILL_URI_PREFIX as SKILL_URI_PREFIX,
    broker_get_skill as broker_get_skill,
    broker_list_skills as broker_list_skills,
    broker_read_skill_resource as _broker_read_skill_resource,
    build_skills_manifest as build_skills_manifest,
    is_skill_resource_uri as is_skill_resource_uri,
    sign_skills_manifest as sign_skills_manifest,
    skills_enabled as skills_enabled,
    skills_extension_advertisement as skills_extension_advertisement,
)
from .mcp_tools._tasks import (
    TASKS_EXTENSION_KEY as TASKS_EXTENSION_KEY,
    TASK_CREATED_RESULT_TYPE as TASK_CREATED_RESULT_TYPE,
    TASKS_MAX_CONCURRENT_ENV_VAR as TASKS_MAX_CONCURRENT_ENV_VAR,
    TASKS_MAX_TTL_ENV_VAR as TASKS_MAX_TTL_ENV_VAR,
    TASKS_OPT_IN_ENV_VAR as TASKS_OPT_IN_ENV_VAR,
    TASKS_TIMEOUT_ENV_VAR as TASKS_TIMEOUT_ENV_VAR,
    TASK_ELIGIBLE_TOOLS as TASK_ELIGIBLE_TOOLS,
    TaskManager as _TaskManager,
    handle_task_augmented_tool_call as _handle_task_augmented_tool_call,
    prune_expired_task_records as prune_expired_task_records,
    register_task_handlers as _register_task_handlers,
    set_tasks_opt_in as set_tasks_opt_in,
    tasks_extension_advertisement as tasks_extension_advertisement,
    tasks_opted_in as tasks_opted_in,
)
from .mcp_tools._events import (
    EVENTS_COALESCE_MS_ENV_VAR as EVENTS_COALESCE_MS_ENV_VAR,
    EVENTS_OPT_IN_ENV_VAR as EVENTS_OPT_IN_ENV_VAR,
    EVENTS_REPLAY_WINDOW_ENV_VAR as EVENTS_REPLAY_WINDOW_ENV_VAR,
    REVIEW_QUEUE_MIME_TYPE as REVIEW_QUEUE_MIME_TYPE,
    REVIEW_QUEUE_URI as REVIEW_QUEUE_URI,
    ReviewQueueEventHub as _ReviewQueueEventHub,
    broker_read_review_queue_resource as _broker_read_review_queue_resource,
    broker_review_queue_resources as _broker_review_queue_resources,
    events_eligible as events_eligible,
    events_opted_in as events_opted_in,
    is_review_queue_uri as is_review_queue_uri,
    set_connection_type as set_connection_type,
    set_events_opt_in as set_events_opt_in,
    set_unattended as set_unattended,
)
from .mcp_tools._supersede_verbs import dispatch_supersede as dispatch_supersede
from .mcp_tools._verbs import (
    VM_READ_ALIASES as VM_READ_ALIASES,
    VM_WRITE_ALIASES as VM_WRITE_ALIASES,
    dispatch_bases_query as dispatch_bases_query,
    dispatch_diagnose as dispatch_diagnose,
    dispatch_dossier as dispatch_dossier,
    dispatch_graph_expand as dispatch_graph_expand,
    dispatch_grep as dispatch_grep,
    dispatch_note as dispatch_note,
    dispatch_recent as dispatch_recent,
    dispatch_search as dispatch_search,
    dispatch_vault_languages as dispatch_vault_languages,
)
from .mcp_tools._verbs import (
    DEFAULT_EGRESS_CEILING_TIER,
    EGRESS_CEILING_ENV_VAR,
    _clamp_max_tier,
    _egress_ceiling_tier,
    _filtered,
    _variant_queries,
)

__all__ = [
    "READ_TOOLS", "WRITE_TOOLS", "TOOLS", "dispatch", "serve", "build_server",
    # "BrokerServer" is served by __getattr__ below, not defined at module
    # level: it subclasses FastMCP from the optional `mcp` extra, and defining
    # it eagerly would make this module — and so `dispatch()` — unimportable on
    # a minimal install. Naming it in __all__ would be an F822 undefined-name.
    "broker_server_class", "ReadRecordError", "UnmediatedToolError", "mediate",
    "UngatedToolError", "BODYLESS_TOOLS", "read_log_regime", "in_mediated_call",
    "CaptureRecordError",
    "DEFAULT_PROFILE", "GUIDE_ONLY_TOOLS", "PROFILE_ENV_VAR",
    "PROFILE_GUIDE_ONLY", "PROFILE_INTERACTIVE",
    "PROFILE_READ_ONLY", "PROFILES", "Principal", "TOOL_CATALOG",
    "SKILLS_EXTENSION_KEY", "SKILL_URI_PREFIX", "broker_get_skill",
    "broker_list_skills", "build_skills_manifest", "is_skill_resource_uri",
    "sign_skills_manifest", "skills_enabled", "skills_extension_advertisement",
    "TOOL_SPEC_BY_NAME", "ToolSpec", "profile_tools", "resolve_principal",
    "resolve_profile",
    "TOOL_OUTPUT_SCHEMAS", "RESULT_COMPATIBILITY_TABLE",
    "RESULT_COMPATIBILITY_BY_NAME", "SAFE_ERROR_REASONS", "SafeResultError",
    "encode_cursor", "decode_cursor", "sanitize_external_payload",
    "APPROVED_VIEW_URI", "VIEW_DISABLE_ENV_VAR", "VIEW_MIME_TYPE",
    "VIEW_RESOURCE_META", "ViewAssetError", "load_verified_view_html",
    "resolve_ui_capabilities", "set_client_capabilities",
    "ELICITATION_OPT_IN_ENV_VAR", "CLARIFICATION_TTL_ENV_VAR",
    "CLARIFICATION_TIMEOUT_ENV_VAR", "ElicitationCapabilities",
    "elicitation_opted_in", "resolve_elicitation_capabilities",
    "set_elicitation_opt_in",
    "TASKS_EXTENSION_KEY", "TASK_CREATED_RESULT_TYPE",
    "TASKS_OPT_IN_ENV_VAR", "TASKS_MAX_CONCURRENT_ENV_VAR",
    "TASKS_MAX_TTL_ENV_VAR", "TASKS_TIMEOUT_ENV_VAR",
    "TASK_ELIGIBLE_TOOLS", "tasks_opted_in", "set_tasks_opt_in",
    "tasks_extension_advertisement", "prune_expired_task_records",
    "REVIEW_QUEUE_URI", "REVIEW_QUEUE_MIME_TYPE",
    "EVENTS_OPT_IN_ENV_VAR", "EVENTS_REPLAY_WINDOW_ENV_VAR",
    "EVENTS_COALESCE_MS_ENV_VAR", "events_opted_in", "set_events_opt_in",
    "set_connection_type", "set_unattended", "events_eligible",
    "is_review_queue_uri",
    "DEFAULT_EGRESS_CEILING_TIER", "EGRESS_CEILING_ENV_VAR",
    "_clamp_max_tier", "_egress_ceiling_tier",
    "_filtered", "_variant_queries",
]

# A lambda, so the name is read on each call and a rebinding here is seen.
_set_bodyless_narrowing(lambda: BODYLESS_TOOLS)

class UnmediatedToolError(RuntimeError):
    """A tool was registered outside :func:`brain.mcp_tools.load`."""


def build_server(
    core: BrainCore, *, name: str = "brain", profile: str | None = None,
) -> Any:
    """Construct the broker, load every seam module, then SEAL registration."""
    import sys as _sys

    from . import mcp_tools
    from ._version import __version__

    role = getattr(core, "role", None) or config.role()
    vault = getattr(core, "vault", None)
    resolved_profile = resolve_profile(profile)
    expected_order = profile_tools(resolved_profile)
    server = broker_server_class()(
        name, version=__version__, brain_vault=vault, brain_role=role,
        brain_profile=resolved_profile,
    )
    server._brain_core = core
    mcp_tools.load(server, core=core)
    _register_task_handlers(server)

    # SEALED. Until 2026-08-28 the only guard was the ``registering()``
    # ContextVar, an AMBIENT FLAG any in-process module can set — the seam's own
    # test flips it. After load there is no legitimate registration left, so all
    # six overridden doors — ``add_tool``, ``add_resource``, ``resource()``,
    # ``add_prompt``, ``completion()`` and ``custom_route()`` — refuse from here
    # on, at APPLICATION time for the three that return a decorator, and forging
    # the flag no longer helps.
    #
    # WHAT THE SEAL BUYS, exactly: it catches LATE registration by in-repo code
    # — s03/s04/s05 adding a surface outside their seam module, by hand or by
    # accident. It is NOT a boundary against code already executing inside the
    # broker process: ``server._tool_manager.add_tool`` reaches the served list
    # without ever calling ``BrokerServer.add_tool``, and
    # ``server._mcp_server.call_tool`` rebinds the ``tools/call`` handler past
    # ``BrokerServer.call_tool``. Both are past the public API and neither is
    # reachable by a remote MCP client (adversarial review 2026-08-28).
    server._brain_registration_sealed = True

    registered = {t.name for t in server._tool_manager.list_tools()}
    if registered != set(expected_order):
        raise UnmediatedToolError(
            f"broker registered {sorted(registered)}, expected {sorted(expected_order)}"
        )
    server._tool_manager._tools = {
        tool_name: server._tool_manager._tools[tool_name]
        for tool_name in expected_order
    }
    print(f"brain-mcp: {read_log_regime(vault, role)}", file=_sys.stderr)
    return server


def serve(
    vault: str | None = None, *, profile: str | None = None,
) -> None:  # pragma: no cover - transport glue
    """Run the optional stdio MCP server for the Chat tab."""
    from .retrieval import model_worker

    model_worker.enable()  # models in an idle-exiting child: the server stays small
    server = build_server(BrainCore(vault=vault), profile=profile)
    if server._brain_role == "host" and server._brain_vault:
        import asyncio
        from .update import desk
        asyncio.run(desk.run(server))
    else:
        import asyncio

        async def _run_and_shutdown() -> None:
            try:
                await server.run_stdio_async()
            finally:
                event_hub = getattr(server, "_brain_event_hub", None)
                if event_hub is not None:
                    await event_hub.shutdown()
                task_mgr = getattr(server, "_brain_task_manager", None)
                if task_mgr is not None:
                    await task_mgr.shutdown()

        asyncio.run(_run_and_shutdown())


def _refuse_unseamed(server: Any, kind: str, obj: Any) -> None:
    """Refuse a registration that is late (sealed) or made outside the seam."""
    from . import mcp_tools

    name = getattr(obj, "name", None) or getattr(obj, "__name__", obj)
    what = f"{kind} {name!r}"
    if getattr(server, "_brain_registration_sealed", False):
        raise UnmediatedToolError(
            f"{what} was registered after build_server() sealed this broker; "
            "the served surface is fixed once the seam has loaded"
        )
    if not mcp_tools.registering():
        raise UnmediatedToolError(
            f"{what} was registered outside brain.mcp_tools.load(); add it to a "
            "seam module's register() instead — a surface registered by hand is "
            "one nobody reviewed for the egress gate"
        )


def _guard_at_application(server: Any, kind: str, obj: Any, decorator: Any) -> Any:
    """Re-run :func:`_refuse_unseamed` when ``decorator`` is APPLIED.

    ``resource()``, ``completion()`` and ``custom_route()`` register nothing
    themselves — each RETURNS a decorator, and the registration happens when
    that decorator is applied to a function. Checking only in the method body
    therefore guards the moment the decorator is OBTAINED. Reproduced
    2026-08-28 (adversarial review, round 3): a decorator obtained inside
    ``load()``, retained, and applied after ``build_server`` set
    ``_brain_registration_sealed`` put a template in
    ``_resource_manager._templates``, a ``CompleteRequest`` handler in
    ``_mcp_server.request_handlers`` and a route in
    ``_custom_starlette_routes`` — all on a sealed broker.

    ``tool()`` and ``prompt()`` need no equivalent: their decorators call
    ``self.add_tool`` / ``self.add_prompt`` at application time, so the
    overrides already run then.

    The wrapper forwards ``*args, **kwargs`` and carries ``functools.wraps``
    because a guard is not allowed to change the contract it guards. The SDK's
    inner decorators do not agree on a parameter name — ``FastMCP.resource``
    calls it ``fn``, lowlevel ``completion()`` and ``FastMCP.custom_route``
    call it ``func`` — so an earlier ``def guarded(fn)`` raised ``TypeError``
    on the legal keyword application ``deco(func=handler)`` for two of the
    three doors, and replaced ``__name__``/``__wrapped__``/the signature for
    all three. Reproduced 2026-08-28 (adversarial review, round 4); every test
    then in the suite applied positionally, which is why none of them saw it.
    """
    @_functools.wraps(decorator)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        _refuse_unseamed(server, kind, obj)
        return decorator(*args, **kwargs)

    return guarded


def _prepare_tool_kwargs(server: Any, fn: Any, kwargs: dict[str, Any]) -> bool:
    """Return False if ``fn`` is hidden by the host profile; else apply catalog metadata."""
    tool_name = kwargs.get("name") or getattr(fn, "__name__", None)
    if tool_name in TOOLS and tool_name not in server._brain_allowed_tools:
        return False
    spec = TOOL_SPEC_BY_NAME.get(str(tool_name or ""))
    if spec is not None:
        if kwargs.get("title") is None:
            kwargs["title"] = spec.title
        if kwargs.get("description") is None:
            kwargs["description"] = spec.description
        if kwargs.get("annotations") is None:
            kwargs["annotations"] = spec.to_annotations()
    return True


def _authorize_call(server: Any, name: str, arguments: dict[str, Any] | None) -> Principal:
    """Enforce revocation and host-selected profile before forwarding or execution."""
    from mcp.server.mcpserver.exceptions import ToolError
    from .update.desk import effective_profile, is_access_revoked

    if is_access_revoked(server):
        server._observed_catalog = None
        raise ToolError("[revoked_access] MCP access has been revoked")
    eff_profile = effective_profile(server._brain_profile)
    eff_allowed = frozenset(profile_tools(eff_profile)) & server._brain_allowed_tools
    sealed = getattr(server, "_brain_registration_sealed", False)
    if name not in eff_allowed and (sealed or name in TOOLS):
        raise ToolError(
            f"tool {name!r} is not enabled for profile {eff_profile!r}"
        )
    return resolve_principal(
        role=server._brain_role,
        max_tier=(arguments or {}).get("max_tier"),
        client_scope=eff_profile,
        default_max_tier=cls.HOST_MCP_DEFAULT_MAX_TIER,
    )


async def _mediated_call_tool(
    server: Any,
    _super_call: Any,
    name: str,
    arguments: dict[str, Any],
    *,
    context: Any = None,
) -> Any:
    """Enforce profile, update forwarding, cursor binding, SEC-06 mediation, and dual output."""
    from mcp.server.mcpserver.exceptions import ToolError
    from .update.desk import (
        CatalogRefreshError,
        effective_profile,
        is_access_revoked,
        verify_observed_call_contract,
    )

    desk = getattr(server, "_desk_update", None)
    if is_access_revoked(server):
        server._observed_catalog = None
        if desk is not None:
            await desk.invalidate()
        raise ToolError("[revoked_access] MCP access has been revoked")
    principal = _authorize_call(server, name, arguments)
    protocol = _resolve_protocol(server, context)
    if desk and name in server._brain_allowed_tools:
        try:
            result = await desk.forward(
                name,
                arguments,
                observed_catalog=getattr(server, "_observed_catalog", None),
                principal=tuple(principal),
                protocol=protocol,
                server=server,
            )
        except CatalogRefreshError as exc:
            raise ToolError(str(exc)) from exc
        if result is not None:
            return result
        if is_access_revoked(server):
            server._observed_catalog = None
            await desk.invalidate()
            raise ToolError("[revoked_access] MCP access has been revoked")
        principal = _authorize_call(server, name, arguments)
    elif getattr(server, "_observed_catalog", None) is not None:
        eff_profile = effective_profile(server._brain_profile)
        local_snap = await server._local_catalog_snapshot(
            principal=tuple(principal), profile=eff_profile, protocol=protocol,
        )
        try:
            verify_observed_call_contract(name, server._observed_catalog, local_snap)
        except CatalogRefreshError as exc:
            raise ToolError(str(exc)) from exc
    caps_tok = _ACTIVE_VIEW_CAPABILITIES.set(
        resolve_ui_capabilities(server, context=context)
    )
    try:
        return await _run_mediated_tool_call(
            server, name, arguments, principal=principal,
            mediate_fn=mediate, bodyless_tools=_declared_bodyless(),
            active_profile_var=_ACTIVE_PROFILE, context=context,
            protocol=protocol,
        )
    finally:
        _ACTIVE_VIEW_CAPABILITIES.reset(caps_tok)


def _init_broker_state(
    server: Any, *, brain_vault: Any, brain_role: str | None,
    brain_profile: str | None, kwargs: dict[str, Any],
) -> None:
    if kwargs.get("tools"):
        raise UnmediatedToolError(
            "MCPServer(tools=[...]) bypasses add_tool and therefore the "
            "brain.mcp_tools seam; register through a seam module's "
            "register() instead"
        )
    for door_kw in ("resources", "extensions", "middleware"):
        if kwargs.get(door_kw):
            raise UnmediatedToolError(
                f"MCPServer({door_kw}=...) bypasses the brain.mcp_tools seam; "
                "all broker surfaces are fixed by build_server()"
            )
    server._brain_vault = brain_vault
    server._brain_role = brain_role or "host"
    server._brain_profile = resolve_profile(brain_profile)
    server._brain_allowed_tools = frozenset(profile_tools(server._brain_profile))
    server._brain_cursor_key = _new_cursor_key()
    server._brain_clarification_store = _ClarificationStore(key=server._brain_cursor_key)
    server._brain_elicitation_opt_in = False
    server._brain_tasks_opt_in = None
    server._brain_task_manager = _TaskManager(brain_vault)
    server._brain_events_opt_in = None
    server._brain_connection_type = "stdio"
    server._brain_unattended = False
    server._brain_event_hub = _ReviewQueueEventHub(cursor_key=server._brain_cursor_key)
    server._brain_revoked = False
    server._brain_protocol = "2025-11-25"
    server._observed_catalog = None


def _attach_output_schema(server: Any, fn: Any, kwargs: dict[str, Any]) -> None:
    tool_name = kwargs.get("name") or getattr(fn, "__name__", None)
    schema = TOOL_OUTPUT_SCHEMAS.get(str(tool_name or ""))
    tool_obj = server._tool_manager.get_tool(str(tool_name or ""))
    if schema is not None and tool_obj is not None:
        tool_obj.fn_metadata.output_schema = schema
        tool_obj.__dict__.pop("output_schema", None)


def _wrap_sync_for_loop(fn: Any) -> Any:
    """Run sync broker handlers on the event-loop thread under mcp>=2.

    In mcp 2.x, sync tools default to ``anyio.to_thread.run_sync``, which moves
    calls across worker threads and breaks ``BrainCore``'s thread-affine SQLite
    connection. Wrapping sync functions as thin coroutines preserves their
    exact signature/annotations via ``functools.wraps`` while keeping the
    single-threaded event-loop execution model.
    """
    if _inspect.iscoroutinefunction(fn):
        return fn

    @_functools.wraps(fn)
    async def _loop_bound(*args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)

    return _loop_bound


if TYPE_CHECKING:
    _BrokerBase: Any = Any
else:
    _BrokerBase = object


class _BrokerServerMixin(_BrokerBase):
    """Registration-door guards and SEC-06 mediation mixed into :class:`MCPServer`."""

    def __init__(
        self, *args: Any, brain_vault: Any = None, brain_role: str | None = None,
        brain_profile: str | None = None, **kwargs: Any,
    ) -> None:
        _init_broker_state(
            self, brain_vault=brain_vault, brain_role=brain_role,
            brain_profile=brain_profile, kwargs=kwargs,
        )
        super().__init__(*args, **kwargs)

    def add_tool(self, fn: Any, *args: Any, **kwargs: Any) -> None:
        _refuse_unseamed(self, "tool", fn)
        if not _prepare_tool_kwargs(self, fn, kwargs):
            return
        super().add_tool(_wrap_sync_for_loop(fn), *args, **kwargs)
        _attach_output_schema(self, fn, kwargs)

    def add_resource(self, resource: Any) -> None:
        _refuse_unseamed(self, "resource", resource)
        super().add_resource(resource)

    def resource(self, uri: Any, **kwargs: Any) -> Any:
        # NOT covered by ``add_resource``: a ``{param}`` uri, or any
        # function with arguments, calls ``_resource_manager.add_template``
        # directly — the shape a per-note ``brain://note/{id}`` resource
        # would take.
        _refuse_unseamed(self, "resource", uri)
        return _guard_at_application(
            self, "resource", uri, super().resource(uri, **kwargs),
        )

    def add_prompt(self, prompt: Any) -> None:
        _refuse_unseamed(self, "prompt", prompt)
        super().add_prompt(prompt)

    def completion(self) -> Any:
        # A THIRD protocol handler, and a public one: it installs a
        # ``completion/complete`` request handler, which never reaches
        # ``call_tool`` and does not check that ``params.ref`` names
        # anything registered. Content-capable, no tally, no SEC-06 row.
        _refuse_unseamed(self, "completion handler", "completion/complete")
        return _guard_at_application(
            self, "completion handler", "completion/complete",
            super().completion(),
        )

    def custom_route(self, path: Any, *args: Any, **kwargs: Any) -> Any:
        # Binds only on the SSE / streamable-HTTP apps, and ``serve()`` runs
        # stdio — so this is a door that is currently unreachable rather
        # than an open one. Refused anyway: it is public, it is free, and
        # the alternative is a footnote nobody re-reads.
        _refuse_unseamed(self, "HTTP route", path)
        return _guard_at_application(
            self, "HTTP route", path,
            super().custom_route(path, *args, **kwargs),
        )

    @property
    def middleware(self) -> Any:
        # In mcp 2.x, ``MCPServer.middleware`` exposes the mutable lowlevel
        # middleware list directly; refuse outside the seam and after seal.
        _refuse_unseamed(self, "middleware", "middleware")
        return tuple(self._lowlevel_server.middleware)

    def revoke_access(self) -> None:
        self._brain_revoked = True
        self._observed_catalog = None
        hub = getattr(self, "_brain_event_hub", None)
        if hub is not None:
            hub.revoke_all()
        desk = getattr(self, "_desk_update", None)
        if desk is not None:
            desk.invalidate_now()

    async def _local_catalog_snapshot(
        self, *, principal: tuple[int, str, str, str], profile: str, protocol: str,
    ) -> Any:
        from ._version import __version__
        from .update.desk import build_catalog_snapshot

        eff_allowed = frozenset(profile_tools(profile)) & self._brain_allowed_tools
        sealed = getattr(self, "_brain_registration_sealed", False)
        local_tools = [
            t for t in await super().list_tools()
            if (t.name in eff_allowed) or (not sealed and t.name not in TOOLS)
        ]
        return build_catalog_snapshot(
            release=__version__, principal=tuple(principal), profile=profile,
            vault=self._brain_vault, protocol=protocol, tools=local_tools,
        )

    async def _handle_list_tools(self, ctx: Any, params: Any) -> Any:
        proto = getattr(ctx, "protocol_version", None) or getattr(getattr(ctx, "session", None), "protocol_version", None)
        tok = _ACTIVE_PROTOCOL.set(str(proto) if proto else None)
        try:
            return await super()._handle_list_tools(ctx, params)
        finally:
            _ACTIVE_PROTOCOL.reset(tok)

    async def _handle_call_tool(self, ctx: Any, params: Any) -> Any:
        proto = getattr(ctx, "protocol_version", None) or getattr(getattr(ctx, "session", None), "protocol_version", None)
        resolved_proto = str(proto) if proto else _resolve_protocol(self)
        tok = _ACTIVE_PROTOCOL.set(str(proto) if proto else None)
        try:
            if getattr(params, "task", None) is not None:
                task_res = await _handle_task_augmented_tool_call(
                    self, ctx=ctx, params=params, protocol=resolved_proto,
                )
                if task_res is not None:
                    return task_res
            return await super()._handle_call_tool(ctx, params)
        finally:
            _ACTIVE_PROTOCOL.reset(tok)

    async def list_tools(self) -> list[Any]:
        from mcp.server.mcpserver.exceptions import ToolError
        from .update.desk import (
            CatalogRefreshError, effective_profile, is_access_revoked,
        )

        desk = getattr(self, "_desk_update", None)
        if is_access_revoked(self):
            self._observed_catalog = None
            if desk is not None:
                await desk.invalidate()
            raise ToolError("[revoked_access] MCP access has been revoked")
        eff_profile = effective_profile(self._brain_profile)
        principal = resolve_principal(
            role=self._brain_role, client_scope=eff_profile,
            default_max_tier=cls.HOST_MCP_DEFAULT_MAX_TIER,
        )
        protocol = _resolve_protocol(self)
        if desk is not None:
            try:
                forwarded = await desk.list_tools(
                    principal=tuple(principal), protocol=protocol, server=self,
                )
            except CatalogRefreshError as exc:
                raise ToolError(str(exc)) from exc
            if forwarded is not None:
                tools, snapshot = forwarded
                self._observed_catalog = snapshot
                return tools
        try:
            snapshot = await self._local_catalog_snapshot(
                principal=tuple(principal), profile=eff_profile, protocol=protocol,
            )
        except CatalogRefreshError as exc:
            raise ToolError(str(exc)) from exc
        self._observed_catalog = snapshot
        return list(snapshot.tools)

    async def _handle_list_resources(self, ctx: Any, params: Any) -> Any:
        caps = getattr(getattr(ctx, "session", None), "client_capabilities", None)
        proto = getattr(ctx, "protocol_version", None) or getattr(getattr(ctx, "session", None), "protocol_version", None)
        tok = _ACTIVE_REQUEST_CAPS.set(caps)
        ptok = _ACTIVE_PROTOCOL.set(str(proto) if proto else None)
        try:
            return await super()._handle_list_resources(ctx, params)
        finally:
            _ACTIVE_PROTOCOL.reset(ptok)
            _ACTIVE_REQUEST_CAPS.reset(tok)

    async def _handle_read_resource(self, ctx: Any, params: Any) -> Any:
        proto = getattr(ctx, "protocol_version", None) or getattr(getattr(ctx, "session", None), "protocol_version", None)
        ptok = _ACTIVE_PROTOCOL.set(str(proto) if proto else None)
        try:
            return await super()._handle_read_resource(ctx, params)
        finally:
            _ACTIVE_PROTOCOL.reset(ptok)

    async def list_resources(self) -> list[Any]:
        from mcp.server.mcpserver.exceptions import ToolError
        from .update.desk import (
            CatalogRefreshError, effective_profile, is_access_revoked,
        )

        desk = getattr(self, "_desk_update", None)
        if is_access_revoked(self):
            self._observed_catalog = None
            if desk is not None:
                await desk.invalidate()
            raise ToolError("[revoked_access] MCP access has been revoked")
        eff_profile = effective_profile(self._brain_profile)
        if eff_profile == PROFILE_GUIDE_ONLY:
            return []
        if desk is not None:
            principal = resolve_principal(
                role=self._brain_role, client_scope=eff_profile,
                default_max_tier=cls.HOST_MCP_DEFAULT_MAX_TIER,
            )
            try:
                forwarded = await desk.list_resources(
                    principal=tuple(principal), protocol=_resolve_protocol(self), server=self,
                )
            except CatalogRefreshError as exc:
                raise ToolError(str(exc)) from exc
            if forwarded is not None:
                return forwarded
        return list(await _broker_list_resources(self)) + _broker_review_queue_resources(self)

    async def read_resource(self, uri: Any, context: Any = None) -> Any:
        from mcp.server.mcpserver.exceptions import ResourceError, ToolError
        from .update.desk import (
            CatalogRefreshError, effective_profile, is_access_revoked,
        )

        desk = getattr(self, "_desk_update", None)
        if is_access_revoked(self):
            self._observed_catalog = None
            if desk is not None:
                await desk.invalidate()
            raise ToolError("[revoked_access] MCP access has been revoked")
        eff_profile = effective_profile(self._brain_profile)
        protocol = _resolve_protocol(self, context)
        if eff_profile == PROFILE_GUIDE_ONLY and not is_skill_resource_uri(uri):
            raise ResourceError(
                f"resource {str(uri)!r} is not enabled for profile 'guide_only'"
            )
        if is_skill_resource_uri(uri) and eff_profile == PROFILE_READ_ONLY:
            raise ResourceError(
                f"resource {str(uri)!r} is not enabled for profile 'read_only'"
            )
        if desk is not None:
            principal = resolve_principal(
                role=self._brain_role, client_scope=eff_profile,
                default_max_tier=cls.HOST_MCP_DEFAULT_MAX_TIER,
            )
            try:
                forwarded = await desk.read_resource(
                    uri,
                    principal=tuple(principal),
                    protocol=protocol,
                    server=self,
                )
            except CatalogRefreshError as exc:
                if exc.code == "revoked_access":
                    raise ToolError(str(exc)) from exc
                raise ResourceError(str(exc)) from exc
            if forwarded is not None:
                return forwarded
        if is_skill_resource_uri(uri):
            return _broker_read_skill_resource(self, uri, protocol=protocol)
        if is_review_queue_uri(uri):
            return _broker_read_review_queue_resource(self, uri, context=context)
        return await _broker_read_resource(self, uri, context=context)

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Any = None,
    ) -> Any:
        return await _mediated_call_tool(
            self, super().call_tool, name, arguments, context=context,
        )


def _make_broker_server() -> type:
    """Define :class:`BrokerServer` against the optional ``mcp`` dependency.

    ``mcp`` is an extra, so the class cannot be defined at import time without
    making the whole module unimportable on a minimal install. Built once and
    cached in the module global below.
    """
    from mcp.server.mcpserver import MCPServer

    class BrokerServer(_BrokerServerMixin, MCPServer):  # noqa: D401
        """The MCPServer the broker actually serves."""

    return BrokerServer


_BROKER_SERVER_CLASS: type | None = None


def broker_server_class() -> type:
    """The broker's FastMCP subclass, built on first use and cached.

    ``mcp`` is an optional extra (``pip install brainiac-cli[mcp]``), so the
    class cannot be defined at import time without making this module — and
    therefore ``dispatch()`` — unimportable on a minimal install.
    """
    global _BROKER_SERVER_CLASS
    if _BROKER_SERVER_CLASS is None:
        _BROKER_SERVER_CLASS = _make_broker_server()
    return _BROKER_SERVER_CLASS


def __getattr__(attr: str) -> Any:
    """Expose ``mcp_adapter.BrokerServer`` without importing ``mcp`` eagerly."""
    if attr == "BrokerServer":
        return broker_server_class()
    raise AttributeError(attr)


if __name__ == "__main__":  # pragma: no cover
    serve()
