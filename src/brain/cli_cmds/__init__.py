"""Route parsed CLI commands to responsibility-focused handlers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# HostHookProvider CLI groups are NEVER loaded at module import time because
# `--role vm` is parsed only after `cli_cmds` is imported; callers that need
# hook-provided CLI groups invoke `load_cli_hook_groups(role=..., vault=...)`.


def load_cli_hook_groups(
    *, role: str | None = None, vault: Any = None,
) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    """Return ``(parser_groups, runtime_groups)`` from approved host hooks."""
    from .. import host_hooks  # lazy: check-egress imports this package
    providers = host_hooks.load_host_hooks(role=role, vault=vault)
    parsers: list[Any] = []
    runtime: list[Any] = []
    for provider in providers:
        groups = host_hooks.call_hook_method(provider, "cli_groups", default=None)
        if isinstance(groups, tuple) and len(groups) == 2:
            parsers.extend(groups[0])
            runtime.extend(groups[1])
    return tuple(parsers), tuple(runtime)


@dataclass(frozen=True)
class CommandContext:
    role: str
    config: Any
    core: Any | None


_REGISTRY = ("PARSER_GROUPS", "RUNTIME_GROUPS", "COMMAND_GROUPS", "CORELESS_COMMANDS")


def __getattr__(name: str) -> Any:
    # The command groups load on first use: `brain.cli` imports `_help` and `_render`
    # from this package while it is still half-built, and check-egress stays light.
    if name not in _REGISTRY:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from . import eval, eval_parser
    from . import lifecycle, lifecycle_parser
    from . import connect, connect_parser
    from . import update, update_parser
    from . import retrieval, retrieval_parser
    from . import versioning, versioning_parser
    from . import navigation, navigation_parser
    from . import owner_workflow, owner_workflow_parser
    from . import index_storage, index_storage_parser
    from . import ingest_storage, ingest_storage_parser
    from . import presentation, presentation_parser
    from . import maintenance, maintenance_parser
    from . import keystore, keystore_parser

    PARSER_GROUPS = (
        eval_parser,
        lifecycle_parser,
        connect_parser,
        update_parser,
        retrieval_parser,
        versioning_parser,
        navigation_parser,
        owner_workflow_parser,
        index_storage_parser,
        ingest_storage_parser,
        presentation_parser,
        maintenance_parser,
        keystore_parser,
    )

    RUNTIME_GROUPS = (
        eval,
        lifecycle,
        connect,
        update,
        retrieval,
        versioning,
        navigation,
        owner_workflow,
        index_storage,
        ingest_storage,
        presentation,
        maintenance,
        keystore,
    )

    COMMAND_GROUPS = {
        command: group for group in RUNTIME_GROUPS for command in group.COMMANDS
    }
    CORELESS_COMMANDS = frozenset(
        lifecycle.COMMANDS + connect.COMMANDS + update.COMMANDS + keystore.COMMANDS)
    globals().update(
        PARSER_GROUPS=PARSER_GROUPS,
        RUNTIME_GROUPS=RUNTIME_GROUPS,
        COMMAND_GROUPS=COMMAND_GROUPS,
        CORELESS_COMMANDS=CORELESS_COMMANDS,
    )
    return globals()[name]
