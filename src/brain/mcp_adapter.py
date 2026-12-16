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
   ``mcp_adapter.BODYLESS_TOOLS`` are unchanged addresses — a BINDING, not an
   alias: ``call_tool`` reads the name in THIS module and ``dispatch`` the
   name in :mod:`brain.mcp_tools._dispatch`, so patching
   ``mcp_mediation.BODYLESS_TOOLS`` alone would not change what either sees).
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

import functools as _functools
from typing import Any

from . import classification as cls
from . import config
from .core import BrainCore
from .mcp_tools._mediation import (  # re-exported: the mediation boundary lives there
    BODYLESS_TOOLS,
    ReadRecordError,
    UngatedToolError,
    in_mediated_call,
    mediate,
    read_log_regime,
)
from .mcp_tools._capture_verbs import CaptureRecordError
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
    _capture_rerank_metadata,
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
    "DEFAULT_EGRESS_CEILING_TIER", "EGRESS_CEILING_ENV_VAR",
    "_capture_rerank_metadata", "_clamp_max_tier", "_egress_ceiling_tier",
    "_filtered", "_variant_queries",
]

class UnmediatedToolError(RuntimeError):
    """A tool was registered outside :func:`brain.mcp_tools.load`."""


def build_server(core: BrainCore, *, name: str = "brain") -> Any:
    """Construct the broker, load every seam module, then SEAL registration."""
    import sys as _sys

    from . import mcp_tools

    role = getattr(core, "role", None) or config.role()
    vault = getattr(core, "vault", None)
    server = broker_server_class()(name, brain_vault=vault, brain_role=role)
    mcp_tools.load(server, core=core)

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
    if registered != set(TOOLS):
        raise UnmediatedToolError(
            f"broker registered {sorted(registered)}, expected {sorted(TOOLS)}"
        )
    print(f"brain-mcp: {read_log_regime(vault, role)}", file=_sys.stderr)
    return server


def serve(vault: str | None = None) -> None:  # pragma: no cover - transport glue
    """Run the optional stdio MCP server for the Chat tab."""
    from .retrieval import model_worker

    model_worker.enable()  # models in an idle-exiting child: the server stays small
    server = build_server(BrainCore(vault=vault))
    if server._brain_role == "host" and server._brain_vault:
        import asyncio
        from .update import desk
        asyncio.run(desk.run(server))
    else:
        server.run()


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


def _make_broker_server() -> type:
    """Define :class:`BrokerServer` against the optional ``mcp`` dependency.

    ``mcp`` is an extra, so the class cannot be defined at import time without
    making the whole module unimportable on a minimal install. Built once and
    cached in the module global below.
    """
    from mcp.server.fastmcp import FastMCP

    class BrokerServer(FastMCP):  # noqa: D401
        """The FastMCP the broker actually serves.

        Two kinds of override, explained once in this MODULE's docstring
        rather than restated here: the registration doors REFUSE anything not
        from the seam, and ``call_tool`` MEDIATES every call. WHICH names are
        doors is a human judgement, recorded in the
        ``_FASTMCP_PUBLIC_SURFACE`` table beside
        ``test_every_public_fastmcp_method_is_classified``: that test forces
        every public name into a bucket, so a name nobody looked at reds the
        suite — a name looked at and filed wrongly does not.
        """

        def __init__(
            self, *args: Any, brain_vault: Any = None, brain_role: str | None = None,
            **kwargs: Any,
        ) -> None:
            # THE SECOND DOOR, closed. ``FastMCP.__init__`` hands ``tools=``
            # STRAIGHT to ``ToolManager(tools=...)`` without ever calling
            # ``add_tool`` (mcp 1.28.1, ``server.py:158`` -> ``:214``), so the
            # override below never sees it. Refused, not routed through the
            # seam: a constructor list is not a seam module.
            if kwargs.get("tools"):
                raise UnmediatedToolError(
                    "FastMCP(tools=[...]) bypasses add_tool and therefore the "
                    "brain.mcp_tools seam; register through a seam module's "
                    "register() instead"
                )
            self._brain_vault = brain_vault
            self._brain_role = brain_role or "host"
            super().__init__(*args, **kwargs)

        def add_tool(self, fn: Any, *args: Any, **kwargs: Any) -> None:
            _refuse_unseamed(self, "tool", fn)
            super().add_tool(fn, *args, **kwargs)

        def add_resource(self, resource: Any) -> None:
            _refuse_unseamed(self, "resource", resource)
            super().add_resource(resource)

        def resource(self, uri: Any, **kwargs: Any) -> Any:
            # NOT covered by ``add_resource``: a ``{param}`` uri, or any
            # function with arguments, calls ``_resource_manager.add_template``
            # directly (mcp 1.28.1, ``server.py:613``) — the shape a per-note
            # ``brain://note/{id}`` resource would take.
            _refuse_unseamed(self, "resource", uri)
            return _guard_at_application(
                self, "resource", uri, super().resource(uri, **kwargs),
            )

        def add_prompt(self, prompt: Any) -> None:
            _refuse_unseamed(self, "prompt", prompt)
            super().add_prompt(prompt)

        def completion(self) -> Any:
            # A THIRD protocol handler, and a public one: it installs
            # ``request_handlers[CompleteRequest]`` (mcp 1.28.1,
            # ``lowlevel/server.py:616``), which never reaches ``call_tool``
            # and does not check that ``params.ref`` names anything
            # registered. Content-capable, no tally, no SEC-06 row.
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

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            desk = getattr(self, "_desk_update", None)
            if desk and name in TOOLS:
                result = await desk.forward(name, arguments)
                if result is not None:
                    return result
            max_tier = _clamp_max_tier(
                str((arguments or {}).get("max_tier", cls.HOST_MCP_DEFAULT_MAX_TIER))
            )
            with mediate(
                vault=self._brain_vault, role=self._brain_role,
                cmd=f"mcp:{name}", max_tier=max_tier,
                expects_gate=name not in BODYLESS_TOOLS,
            ):
                return await super().call_tool(name, arguments)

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
