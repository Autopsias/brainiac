"""Leaf MCP profile constants and allowlists (zero internal brain imports).

Kept under :mod:`brain._support` so :mod:`brain.setup.connect`,
:mod:`brain.update.desk`, and :mod:`brain.mcp_tools` can all share the exact
same host-selected profile rules without introducing package cycles.
"""
from __future__ import annotations

import contextvars as _contextvars
import os

PROFILE_INTERACTIVE = "interactive"
PROFILE_READ_ONLY = "read_only"
PROFILE_GUIDE_ONLY = "guide_only"
DEFAULT_PROFILE = PROFILE_INTERACTIVE
PROFILE_ENV_VAR = "BRAIN_MCP_PROFILE"

_PROFILE_ALIASES = {
    "interactive": PROFILE_INTERACTIVE,
    "read_only": PROFILE_READ_ONLY,
    "read-only": PROFILE_READ_ONLY,
    "guide_only": PROFILE_GUIDE_ONLY,
    "guide-only": PROFILE_GUIDE_ONLY,
}

_TIER_ORDER: dict[str, int] = {
    "public": 0,
    "internal": 1,
    "confidential": 2,
    "restricted": 3,
    "mnpi": 4,
}
_TIER_CANONICAL: dict[str, str] = {
    "public": "Public",
    "internal": "Internal",
    "confidential": "Confidential",
    "restricted": "Restricted",
    "mnpi": "MNPI",
}


def default_host_principal(client_scope: str | None = None) -> tuple[int, str, str, str]:
    """Build the default local host principal tuple without internal brain imports."""
    getuid = getattr(os, "getuid", None)
    if callable(getuid):
        try:
            os_uid = int(getuid())
        except OSError:
            os_uid = -1
    else:
        os_uid = -1
    ceiling_raw = os.environ.get("BRAIN_MAX_EGRESS_TIER", "").strip().lower()
    tier = _TIER_CANONICAL.get(ceiling_raw, "MNPI")
    return (os_uid, "host", tier, resolve_profile(client_scope))


PROFILE_RANK: dict[str, int] = {
    PROFILE_GUIDE_ONLY: 0,
    PROFILE_READ_ONLY: 1,
    PROFILE_INTERACTIVE: 2,
}
REVOKED_ENV_VAR = "BRAIN_MCP_REVOKED"
_REVOKED_TRUTHY = frozenset({"1", "true", "yes", "on"})

#: Canonical ordered read tool names: canonical reads first, then compatibility
#: read aliases (kept callable while guiding discovery toward canonical tools).
READ_TOOLS: tuple[str, ...] = (
    "search",
    "get",
    "recent",
    "bases_query",
    "dossier",
    "vault_languages",
    "grep",
    "graph_expand",
    "diagnose",
    "alerts",
    "exceptions",
    "skill_guide",
    "receipt_status",
    "evidence_view",
    "hybrid_search",
    "read",
    "inbox",
)

#: Mutation verbs excluded from the host-selected ``read_only`` profile.
WRITE_TOOLS: tuple[str, ...] = ("capture", "supersede", "unsupersede")

#: Full interactive tool catalog order.
TOOLS: tuple[str, ...] = READ_TOOLS + WRITE_TOOLS

#: Narrow host-selected guide-only profile: packaged skill guides only, zero vault access.
GUIDE_ONLY_TOOLS: tuple[str, ...] = ("skill_guide",)

PROFILES: dict[str, tuple[str, ...]] = {
    PROFILE_INTERACTIVE: TOOLS,
    PROFILE_READ_ONLY: READ_TOOLS,
    PROFILE_GUIDE_ONLY: GUIDE_ONLY_TOOLS,
}

#: Active host-selected profile inside an in-flight ``BrokerServer.call_tool``.
#: ContextVar so concurrent tasks on different server instances never bleed.
_ACTIVE_PROFILE: _contextvars.ContextVar[str | None] = _contextvars.ContextVar(
    "brain_mcp_active_profile", default=None,
)


def resolve_profile(profile: str | None = None) -> str:
    """Resolve the host-selected MCP profile, failing closed on unknown values."""
    raw = profile
    if raw is None:
        raw = _ACTIVE_PROFILE.get()
    if raw is None:
        raw = os.environ.get(PROFILE_ENV_VAR, "")
    normalized = str(raw or "").strip().lower()
    if not normalized:
        return DEFAULT_PROFILE
    resolved = _PROFILE_ALIASES.get(normalized)
    if resolved is None:
        raise ValueError(
            f"unknown MCP profile {raw!r}; expected one of {sorted(PROFILES)}"
        )
    return resolved


def profile_tools(profile: str | None = None) -> tuple[str, ...]:
    """Return the ordered tuple of MCP tool names allowed for ``profile``."""
    return PROFILES[resolve_profile(profile)]


def is_access_revoked(server: object | None = None) -> bool:
    """Check whether MCP access has been revoked on this server or environment."""
    if server is not None and bool(getattr(server, "_brain_revoked", False)):
        return True
    raw = os.environ.get(REVOKED_ENV_VAR, "").strip().lower()
    return raw in _REVOKED_TRUTHY


def effective_profile(base_profile: str | None) -> str:
    """Resolve the active profile; env may narrow (interactive -> read_only -> guide_only), never widen."""
    resolved = resolve_profile(base_profile)
    env_raw = os.environ.get(PROFILE_ENV_VAR, "").strip().lower()
    if env_raw:
        try:
            env_profile = resolve_profile(env_raw)
        except ValueError:
            return resolved
        if (
            PROFILE_RANK[env_profile] < PROFILE_RANK[resolved]
            and not (resolved == PROFILE_READ_ONLY and env_profile == PROFILE_GUIDE_ONLY)
        ):
            return env_profile
    return resolved
