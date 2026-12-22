"""`brain` — the one universal interface any tool/harness can call.

THIS is the integration surface (not BrainCore, not MCP). It returns sourced
results as JSON and applies the deny-by-default classification filter as the
FINAL stage before stdout. A harness self-discovers the whole contract from
`brain --help` after reading one paragraph in AGENTS.md.

    brain init --validate-overlay [--overlay-dir DIR]   # PER-02: validate the
                                            # per-user overlay/{voice,brand,
                                            # keywords,people}/ layer (minimal
                                            # slice; full init lands later)
    brain search <query> [--json] [-k N] [--no-rerank] [--explain] [--max-tier TIER]
                                            # rerank is ON by default (window 20, BR-03);
                                            # --no-rerank / $BRAIN_RERANK_DISABLED=1 opt out
    brain hybrid-search <query> ...        # alias of search (RRF BM25+dense+exact)
    brain diagnose <query> --target ID     # gated target-miss tracer
    brain eval replay --against FILE.jsonl # host-only private query-log replay
    brain grep <pattern> [--regex] [-k N]  # lexical-first, NO embedding
    brain bases-query --where k=v [-k N]   # structured frontmatter view, NO embedding
    brain bases-query --latest-only        # TMP-02: exclude superseded notes
    brain bases-query --as-of YYYY-MM-DD   # TMP-02: point-in-time view
    brain supersede <old-id> <new-id> [--reason R]   # retire old-id -> new-id [HOST]
    brain graph-expand <id...> [--depth D] # wikilink-BFS + PPR, DISCOVERY-ONLY
    brain graphify [--force] [--dry-run]   # monthly discovery graph build [HOST]
    brain get <id> [--json] [--max-tier TIER]
    brain read <id>                        # alias of get
    brain recent [--json] [-n N] [--max-tier TIER]
    brain draft-capture [--id ID] [--source]   # VM-side capture: stage a DRAFT
    brain status [--json]                  # snapshot gen/age + pending drafts
    brain doctor [--json]                  # health + version table, ALL surfaces (read-only)
    brain alerts [--json] [--one-line]     # degradation digest for a session start —
                                            # pure file reads, VM_ALLOWED
    brain install-hook [--json]            # place + register the SessionStart alert
                                            # hook in ~/.claude [HOST]
    brain health-report [--json]           # static HTML health page -> .brain/brief/
                                            # health-latest.html [HOST]
    brain graph-report [--json]            # static HTML graph explorer -> .brain/graph/
                                            # graph-explorer.html [HOST]
    brain sync [--publish]                 # incremental upsert + drain drafts [HOST]
    brain snapshot [--dest DIR]            # publish read-only snapshot        [HOST]
    brain rebuild [--vault DIR]            # rebuild the derived index (safe)
    brain project --dest DIR [--max-tier TIER]   # real containment: filtered copy
    brain authorize-original PATH [--json]  # HOST: resolve one archived original to
                                            # the MAX tier over its owning notes and
                                            # record the authorisation before printing
    brain ingest [--dry-run]                # host-broker: drain <vault>/inbox/ (ING-01/03)
    brain ingest-transcript <path> --origin O [--language L]   # host-broker (ING-04)
    brain write <relpath> [--reason R]     # host-broker, audited, fails closed
    brain verify-audit [--pubkey F] [--allow-empty] [--json]  # verify the chain — own
                                            # key, or an exported PUBLIC key
                                            # (external verification)   [HOST]
    brain audit-pubkey [--out FILE]        # export the audit PUBLIC key [HOST]
    brain keystore status|migrate          # where each key lives; move it into its
                                            # owner-only key file (ADR-0017)  [HOST]
    brain vm-egress-tier [TIER]            # set/remove the HOST-SIGNED VM
                                            # egress ceiling — the only way to
                                            # raise it (VULN-3386)     [HOST]
    brain connect --client <c> [--remove]  # SUI-02, host-broker: wire/unwire ONE
                                            # client (claude-code|claude-desktop|
                                            # codex|gemini) — diff-first, asks
                                            # before touching any user config file
    brain mcp-config [--json]              # PRINT-ONLY equivalent for the
                                            # claude-desktop MCP stanza (paste it
                                            # yourself instead of `connect` writing it)

Trust role (--role / $BRAIN_ROLE, default host): the Cowork Linux VM runs
``--role vm`` — a READ + DRAFT surface. It may run the read tools + ``status`` +
``draft-capture`` ONLY; the [HOST] commands (write/rebuild/sync/snapshot/project/
verify-audit) are refused on the VM. The VM opens only the read-only published
snapshot (never WAL) and never resolves a signing key. See AGENTS.md §6.

Egress: results are filtered to ``--max-tier``. Default on the trusted host:
the FULL vault (MNPI) — narrow with ``--max-tier`` or ``$BRAIN_DEFAULT_MAX_TIER``.
Default on ``--role vm``: Internal — the untrusted leg keeps the conservative
cap, and elevating it is the explicit human gate. Unlabelled or unrecognised
notes rank as MNPI (default-deny at any cap below MNPI). The same filter is
reused by the optional MCP adapter (a thin wrapper over this).
"""

from __future__ import annotations

import time as _time

import logging
import sys
from typing import TYPE_CHECKING, Any

from . import classification as cls
from .cli_cmds import _common
from .cli_cmds._common import (  # noqa: F401  (facade re-export)
    _SUPPRESS_ELEVATION_HINT as _SUPPRESS_ELEVATION_HINT,  # owner: _common (conftest reads it)
    _TERMINAL_CONTROL as _TERMINAL_CONTROL,
    _emit as _emit,
    _excluded_note as _excluded_note,
    _filter_dicts as _filter_dicts,
    _freshness_block as _freshness_block,
    _json_default as _json_default,
)
if TYPE_CHECKING:
    import argparse
    from .core import BrainCore


def __getattr__(name: str) -> Any:
    # brain.core is ~80% of this module's import cost; load it on first use so
    # coreless verbs (check-egress, run by the PreToolUse guard on every tool
    # call) never pay for it. Tests still monkeypatch cli.BrainCore.
    if name == "BrainCore":
        from .core import BrainCore as _core_cls

        globals()["BrainCore"] = _core_cls
        return _core_cls
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

def _preparse_role_and_vault(raw: list[str]) -> tuple[str | None, str | None]:
    """Extract ``--role`` and ``--vault`` before parser construction so ``--role vm``
    never triggers host hook loading."""
    role: str | None = None
    vault: str | None = None
    i = 0
    while i < len(raw):
        tok = raw[i]
        if tok == "--":
            break
        if tok == "--role" and i + 1 < len(raw):
            role = raw[i + 1]
            i += 2
            continue
        if tok.startswith("--role="):
            role = tok.split("=", 1)[1]
        elif tok == "--vault" and i + 1 < len(raw):
            vault = raw[i + 1]
            i += 2
            continue
        elif tok.startswith("--vault="):
            vault = tok.split("=", 1)[1]
        i += 1
    return role, vault


class _SafeHookSubparsers:
    """Guard built-in CLI subcommands against colliding hook subparsers."""

    def __init__(self, subparsers: Any) -> None:
        self._subparsers = subparsers
        self._registered: set[str] = {
            str(k) for k in getattr(subparsers, "_name_parser_map", ())
        }

    def add_parser(self, name: str, *args: Any, **kwargs: Any) -> Any:
        import argparse

        if name in self._registered:
            logging.warning("host_hooks: ignoring colliding CLI command %r", name)
            return argparse.ArgumentParser(add_help=False)
        aliases = kwargs.get("aliases")
        if aliases is not None:
            safe_aliases = []
            for alias in aliases:
                if alias in self._registered:
                    logging.warning(
                        "host_hooks: ignoring colliding CLI alias %r for %r", alias, name,
                    )
                else:
                    safe_aliases.append(alias)
            kwargs = {**kwargs, "aliases": safe_aliases}
        parser = self._subparsers.add_parser(name, *args, **kwargs)
        self._registered.add(name)
        for alias in kwargs.get("aliases") or ():
            self._registered.add(alias)
        return parser

    def __getattr__(self, item: str) -> Any:
        return getattr(self._subparsers, item)


def build_parser(
    *,
    role: str | None = None,
    vault: Any = None,
    extra_parser_groups: tuple[Any, ...] | None = None,
) -> argparse.ArgumentParser:
    """Build the public parser while preserving command registration order."""
    import argparse

    from . import __version__
    from .cli_cmds import PARSER_GROUPS, load_cli_hook_groups

    parser = argparse.ArgumentParser(
        prog="brain",
        description="Local any-LLM second brain — search/get/recent over Markdown, "
        "sourced JSON out, deny-by-default classification filter.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"brain {__version__}")
    parser.add_argument(
        "--vault", default=None, help="vault root (default: $BRAIN_VAULT or ./vault)"
    )
    parser.add_argument(
        "--role",
        default=None,
        choices=("host", "vm"),
        help="trust role (default: $BRAIN_ROLE or host). 'vm' = read+draft only: "
        "the host-broker commands are refused and the index opens read-only.",
    )
    parser.add_argument(
        "--alert-key",
        default=None,
        help="static alert key when running an offered rescue action (or $BRAIN_ALERT_KEY)",
    )
    subparsers = parser.add_subparsers(dest="cmd", required=True)
    for parser_group in PARSER_GROUPS:
        parser_group.add_parser(subparsers)
    if extra_parser_groups is None:
        extra_parser_groups, _ = load_cli_hook_groups(role=role, vault=vault)
    hook_subparsers = _SafeHookSubparsers(subparsers)
    for parser_group in extra_parser_groups:
        try:
            parser_group.add_parser(hook_subparsers)
        except Exception as exc:  # noqa: BLE001 — broken hook parser must not break built-ins
            logging.warning("host_hooks: hook parser group failed: %s: %s", type(exc).__name__, exc)
    return parser


def _make_core(args: Any, role: str) -> BrainCore:
    """Construct BrainCore with the resolved role. Tolerant of a test double that
    patched ``cli.BrainCore`` with a vault-only signature (back-compat)."""
    core_cls = globals().get("BrainCore") or __getattr__("BrainCore")
    try:
        return core_cls(vault=args.vault, role=role)
    except TypeError:
        return core_cls(vault=args.vault)


# Commands the read+draft-only VM leg may run. Everything else is host-broker.
# capture/brief/digest are included because BrainCore routes correctly by role:
#   capture → draft_capture (VM), write_note (host)
#   brief/digest → read-only stats (VM), drain+stats (host)
# DECISION (H-1, s02): brief/digest STAY in VM_ALLOWED. Gating their output and
# VM membership are separate questions — this call is now explicit rather than
# left implicit. Rationale: once routed through egress.apply_gate (this
# session), brief/digest are exactly as safe on the VM leg as `recent` /
# `search` — read-only, no signing key touched, deny-by-default classification
# filter applied before the summary is assembled. Revisit ONLY if a future
# brief/digest field starts drawing from an ungated source (e.g. raw audit/WAL
# internals) — that would need its own gate or host-only demotion, not a
# blanket VM_ALLOWED removal.
# The CUT-03 maintenance rituals (check/health/curate/integrity/promote-scan/
# maintain) are DELIBERATELY ABSENT here: task-disposition.md calls every one
# of them a write ritual (regen index, sign+drain, query the audit chain), so
# they are host-broker only — refused on role=vm at this gate (defense in
# depth on top of each BrainCore method's own _require_host()).
VM_ALLOWED = frozenset(
    {
        "init",  # --validate-overlay: filesystem-only overlay shape check.
                 # --full: first-install orchestration (overlay + task
                 # registration); safe on either role because --apply is
                 # IGNORED on role=vm, so the VM leg only ever gets the
                 # dry-run probe, never the real OS installer invocation.
        "doctor",  # read-only version/health inspection; no index/key touched
        # The degradation digest. VM_ALLOWED on purpose: it is the ONE surface that
        # tells a Cowork session its vault is degraded, and it reads only plain
        # files on the shared mount that `maintain` already wrote. Its host-home
        # sources are unreachable there and are REPORTED as such, never skipped.
        "alerts",
        # The page `alerts` points at. VM_ALLOWED for the same reason
        # `alerts` is: a Cowork session must be able to READ what needs
        # the owner, and on that leg it reads only the tier-gated mount
        # copy `maintain` already wrote there. It never writes, and
        # never reaches the host-only full page.
        "exceptions",
        # SEC-07's outbound term guard. VM_ALLOWED on purpose, and it is the
        # leg that needs it MOST: the Cowork session is the one reading wild
        # content beside a web tool. Pure overlay file reads — no index, key,
        # or network — and it only ever REFUSES, so admitting it to the VM
        # widens nothing.
        "check-egress",
        "mcp-config",  # prints a config string; no index/key/vault read
        "search",
        "hybrid-search",
        "diagnose",
        "dossier",
        "grep",
        "bases-query",
        "graph-expand",
        "get",
        "read",
        "recent",
        "status",
        "draft-capture",
        "capture",
        "brief",
        "digest",
        # PRV-10: the new-vault request marker. A plain-file drop the host drain
        # completes; the VM leg still never signs, registers, or touches the
        # registry (`provision-drain` stays host-broker only).
        "provision-request",
    }
)


def _utf8_stdio() -> None:
    """Emit UTF-8 regardless of the platform's locale encoding.

    A Windows console/pipe defaults to cp1252, and `_emit` writes JSON with
    ``ensure_ascii=False`` deliberately (readable non-ASCII). Any note carrying
    a character outside Latin-1 therefore raised UnicodeEncodeError *while
    printing* -- caught by main()'s guard below and returned as a bare exit 3.
    That is the 2026-07-30 distribution-matrix Windows failure, and the same
    crash for a real Windows user searching an em-dash-free-but-∈-carrying
    vault. The payload is fine; the stream is what has to change.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:  # StringIO and other non-TextIOWrapper stand-ins
            continue
        try:
            reconfigure(encoding="utf-8")
        except (ValueError, OSError):  # detached/closed stream — nothing to do
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    if argv is None:  # the console script only; programmatic callers stay in-process
        from .runtime import warm_engine

        if (rc := warm_engine.try_forward(sys.argv[1:])) is not None:
            return rc
    try:
        return _main(argv)
    except Exception as exc:  # H-4: top-level guard -- never a raw traceback  # noqa: BLE001 — top-level guard: prints the error, no traceback, returns 3
        raw_args = argv if argv is not None else sys.argv[1:]
        as_json = "--json" in raw_args
        if err_code := getattr(exc, "error_code", None):
            payload: dict[str, Any] = {"error": err_code, "detail": str(exc)}
            if next_step := getattr(exc, "next_step", None):
                payload["next_step"] = next_step
            _emit(payload if as_json else f"{err_code}: {exc}", as_json)
            return 3
        _emit(
            {"error": type(exc).__name__, "detail": str(exc)}
            if as_json
            else f"{exc.__class__.__name__}: {exc}",
            as_json,
        )
        return 3


def _prepare_invocation(args: Any, config: Any) -> str:
    """Resolve role-sensitive defaults before the trust-boundary check."""
    if getattr(args, "rerank", "unset") is None:
        from .retrieval.rerank import rerank_enabled

        args.rerank = rerank_enabled()
    role = config.role(getattr(args, "role", None))
    if getattr(args, "max_tier", "unset") is None:
        args.max_tier = (
            cls.VM_DEFAULT_MAX_TIER if role == config.ROLE_VM else cls.DEFAULT_MAX_TIER
        )
    if role == config.ROLE_VM and hasattr(args, "max_tier"):
        # VULN-3386: the ceiling comes ONLY from the host-signed file (verified
        # against the pinned anchor) — $BRAIN_VM_MAX_EGRESS_TIER is settable by
        # the session's own shell, so it can never raise a VM ceiling.
        from .security import vm_ceiling

        # The ceiling of the vault this command OPENS, not $BRAIN_VAULT's (SEC-04).
        explicit = getattr(args, "vault", None)
        ceiling, _provenance = vm_ceiling.resolved_ceiling(
            config.vault_root(explicit, allow_missing=True) if explicit else None)
        args.max_tier = cls.clamp_to(str(args.max_tier), ceiling)
    config.apply_role_embedder_policy(role)
    return role


def _is_vm_intake_stage_only(args: Any) -> bool:
    """True only for explicit VM staging into a dedicated intake folder (LOCAL-01)."""
    return (
        getattr(args, "cmd", None) == "ingest"
        and bool(getattr(args, "stage_only", False))
        and bool(getattr(args, "submit", None))
        and bool(getattr(args, "intake_dir", None))
        and not getattr(args, "file", None)
        and getattr(args, "receipt_id", None) is None
        and not getattr(args, "reconcile_receipts", False)
        and not getattr(args, "expire_receipts", False)
        and not getattr(args, "dry_run", False)
    )


def _refuse_vm_command(args: Any, role: str, config: Any) -> int | None:
    """Apply the single VM command gate before any BrainCore construction."""
    if role != config.ROLE_VM or args.cmd in VM_ALLOWED or _is_vm_intake_stage_only(args):
        return None
    msg = {
        "error": "role_forbidden",
        "role": role,
        "cmd": args.cmd,
        "detail": f"'{args.cmd}' is a host-broker command; the VM leg is read + draft only "
        f"(allowed: {sorted(VM_ALLOWED)})",
    }
    as_json = getattr(args, "json", False)
    _emit(
        msg
        if as_json
        else f"refused: '{args.cmd}' is host-broker only (role=vm is read+draft). "
        "Run it on the host.",
        as_json,
    )
    return 4


_READ_COMMANDS = frozenset({
    "search", "hybrid-search", "diagnose", "dossier",
    "grep", "bases-query", "graph-expand", "get", "read", "recent",
})

def _check_read_index(cmd: str, role: str, config: Any, core: Any) -> None:
    """Fail fast with IndexNotBuiltError and open host reads in read-only mode once."""
    if cmd not in _READ_COMMANDS or core is None or role == config.ROLE_VM:
        return
    from .index_stages.connection import open_read_only_checked

    open_read_only_checked(core.index)


_INTERVENTION_CMD_MAP: dict[str, str] = {
    "rebuild": "rebuild",
    "update": "update",
    "restore": "restore",
    "restore-index": "restore",
    "maintain": "maintain",
    "repair": "repair",
    "warmup": "repair",
}


def _maybe_record_intervention(args: Any, role: str, config: Any, core: Any) -> None:
    """Record one non-scheduled, non-dry-run rescue intervention (command class + day only)."""
    import os as _os
    from pathlib import Path as _Path

    if role == config.ROLE_VM:
        return
    cmd_class = _INTERVENTION_CMD_MAP.get(getattr(args, "cmd", ""))
    if cmd_class is None:
        return
    if (_os.environ.get("BRAIN_AUTO_UPDATE") == "1"
            or _os.environ.get("BRAIN_SCHEDULED") == "1"
            or _os.environ.get("BRAIN_SETUP_IN_PROGRESS") == "1"):
        return
    if any(
        getattr(args, flag, False)
        for flag in ("dry_run", "check", "check_only", "verify_only", "status", "list")
    ):
        return
    try:
        vault = (
            _Path(core.vault)
            if core is not None and getattr(core, "vault", None)
            else config.vault_root(getattr(args, "vault", None), allow_missing=True)
        )
        if not vault:
            return
        from .maintenance import healthlog as _hlog

        _hlog.record_intervention(_Path(vault), cmd_class)
        alert_key = getattr(args, "alert_key", None) or _os.environ.get("BRAIN_ALERT_KEY")
        _hlog.record_alert_action(_Path(vault), command_class=cmd_class, alert_key=alert_key)
    except Exception:  # noqa: BLE001 — local count logging must never fail a CLI command
        pass


def _merge_hook_runtime_groups(
    base_groups: dict[str, Any],
    base_coreless: frozenset[str],
    hook_runtime: tuple[Any, ...],
) -> tuple[dict[str, Any], set[str]]:
    """Merge approved hook runtime groups without overriding built-in commands."""
    command_groups = dict(base_groups)
    coreless = set(base_coreless)
    for hg in hook_runtime:
        cmds = getattr(hg, "COMMANDS", ()) or ()
        added: list[str] = []
        for cmd in cmds:
            if cmd not in command_groups:
                command_groups[cmd] = hg
                added.append(cmd)
        if getattr(hg, "CORELESS", False):
            coreless.update(added)
    return command_groups, coreless


def _main(argv: list[str] | None = None) -> int:
    from . import config
    from ._egress import terms as egress_terms

    raw = list(sys.argv[1:] if argv is None else argv)
    direct = egress_terms.is_direct_check_egress(raw)
    if direct:
        args = egress_terms.parse_direct_check_egress(raw)
        core = None
        run_cmd = lambda: egress_terms.run_cli_args(args, config, _emit)  # noqa: E731
        role = _prepare_invocation(args, config)
        if (refused := _refuse_vm_command(args, role, config)) is not None:
            return refused
    else:
        from .cli_cmds import (
            COMMAND_GROUPS,
            CORELESS_COMMANDS,
            CommandContext,
            load_cli_hook_groups,
        )

        pre_role, pre_vault = _preparse_role_and_vault(raw)
        hook_parsers, hook_runtime = load_cli_hook_groups(role=pre_role, vault=pre_vault)
        args = build_parser(
            role=pre_role, vault=pre_vault, extra_parser_groups=hook_parsers,
        ).parse_args(argv)
        role = _prepare_invocation(args, config)
        if (refused := _refuse_vm_command(args, role, config)) is not None:
            return refused
        command_groups, coreless = _merge_hook_runtime_groups(
            COMMAND_GROUPS, CORELESS_COMMANDS, hook_runtime,
        )
        core = None
        if args.cmd not in coreless and not (role == config.ROLE_VM and _is_vm_intake_stage_only(args)):
            try:
                core = _make_core(args, role)
            except Exception as exc:  # pragma: no cover - construction is cheap/stable  # noqa: BLE001 — prints the init error and returns 3
                as_json = getattr(args, "json", False)
                _emit({"error": type(exc).__name__, "detail": str(exc)} if as_json else f"init failed: {exc}", as_json)
                return 3
        group = command_groups.get(args.cmd)
        if group is None:  # pragma: no cover - argparse owns the command vocabulary
            return 2
        _check_read_index(args.cmd, role, config, core)
        ctx = CommandContext(role=role, config=config, core=core)
        run_cmd = lambda: group.run(args, ctx)  # noqa: E731
    from . import egress as _egress_reset
    from .cli_cmds import _read_record as _crr

    _egress_reset.take_tally()
    _crr.begin()
    started = _time.perf_counter()
    # INVOCATION-scoped: set only while the command runs, so it never leaks into a
    # later call or a direct _filter_dicts caller in the same process.
    _common._SUPPRESS_ELEVATION_HINT = role == config.ROLE_VM
    try:
        if vault := getattr(args, "vault", None):  # a read-only resolve checks its log too
            from .auditing import keys as audit_keys

            with audit_keys.vault_context(vault):
                rc = run_cmd()
        else:
            rc = run_cmd()
    except BaseException:
        _crr.settle_for(core, role, args, started)
        raise
    finally:
        _common._SUPPRESS_ELEVATION_HINT = False
    if rc == 0:
        _maybe_record_intervention(args, role, config, core)
    withhold, held = _crr.settle_for(core, role, args, started)
    if withhold:
        print(_crr.refusal(args.cmd), file=sys.stderr)
        return _crr.EXIT_RECORD_FAILED
    for chunk in held:
        sys.stdout.write(chunk)
    return rc


# The --help epilog text lives in cli_cmds/_help.py and the read-surface render
# helpers in cli_cmds/_render.py since the 2026-08-16 size ratchet; re-exported so
# every `brain.cli.<name>` caller (and the cli_cmds ``shared`` bindings) is
# unchanged.
def serve_warm(idle_s: float | None = None) -> int:
    """Warm-engine child entry point (runtime.warm_engine boots it): serve with main."""
    from .runtime import warm_engine

    return warm_engine.serve(main, idle_s)


from .cli_cmds._help import EPILOG as EPILOG  # noqa: E402,F401  (facade re-export)
from .cli_cmds._render import (  # noqa: E402,F401  (facade re-export)
    _capture_rerank_metadata as _capture_rerank_metadata,
    _concealment_notice as _concealment_notice,
    _header_line as _header_line,
    _own_mark as _own_mark,
    _egress_footer as _egress_footer,
    _render_diagnose as _render_diagnose,
    _render_explain_hit as _render_explain_hit,
    _render_variant_block as _render_variant_block,
    _variant_block as _variant_block,
)


# The ``__main__`` guard lives at the very END of the module, AFTER the
# facade re-exports above: under runpy (``python -m brain.<mod>``) the guard
# fires at its source position, and every facade name must already be bound
# by then (2026-08-16 size-ratchet fix).
if __name__ == "__main__":
    raise SystemExit(main())
