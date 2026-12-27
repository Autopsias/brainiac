"""Keep note bodies out of the folder a Cowork sandbox attaches (CUT-01/criterion 7).

The property this plan buys is not "the vault was moved once", it is "the vault
is not on the mount". Nothing owned the second one: a second attached folder, a
re-run of ``tools/cowork_workspace_install.sh``, a ``/brainiac-cowork-setup``
restage, a ``/brainiac-update`` pass or a manual copy all put it back, every
skill keeps working, nothing fails, and the closure document goes on asserting a
property that stopped being true.

This module is that owner. The scanner it decides on ---
:func:`brain.cowork.leak_scan.recoverable_artifacts`, and the seven artefact
classes it proves --- lives next door; this module carries the two consumers
built on it:

* :func:`assert_workspace_carries_no_note_bodies`, the REFUSAL, called from every
  staging entry point (``tools/cowork_workspace_install.sh`` via
  ``python3 -m brain.cowork_staging``, and :func:`brain.update.channels
  .stage_engine_and_skills`, which ``/brainiac-update`` and provisioning reach
  directly without going through the shell script);
* :func:`brain.doctor.mount_leak.check_cowork_mount_leak`, the RECURRING check,
  which runs wherever ``brain doctor`` runs (``/brainiac-health`` included).

**On leases.** There is no lease mechanism to be active or abandoned. s05b was
retired by owner ruling on 2026-08-27 (criterion 4's per-session isolation
clause struck; the broker cannot distinguish two Cowork sessions), and s05
built the DECISION half only --- explicitly NOT leases, reapers, timers or
staging roots. So every staged original found inside a workspace is by
definition abandoned: nothing owns it and nothing will reclaim it. That is a
statement about what exists today, not a simplification --- if a lease
mechanism is ever built, this is where the active/abandoned split belongs.
"""
from __future__ import annotations

import os
from pathlib import Path

from .cowork.leak_scan import ScanBudgetExceeded, recoverable_artifacts

# The clock on the staging refusal's scan. Its OWN knob, not the doctor's
# `BRAIN_MOUNT_SCAN_BUDGET` (120 s): the doctor row runs on every `maintain` and a
# timeout there is non-gating, whereas this is a rare, attended gate, so a
# timeout here is a REFUSAL and a too-small default would turn every update into
# a permanent false one. Reading the doctor's knob would also invert the layering
# (`doctor_mount_leak` imports this module). Zero or less means no clock.
_SCAN_BUDGET_ENV = "BRAIN_STAGING_SCAN_BUDGET"
_SCAN_BUDGET_DEFAULT = 120.0

# NOT re-exported: `Artifact` and `recoverable_artifacts` have exactly one
# canonical import path, `brain.cowork.leak_scan`. A re-export here would give
# them two, and a test that patches one name would leave the other live --- the
# 2026-08-18 "monkeypatching an alias is not a guard" incident, verbatim.
__all__ = [
    "MountLeak",
    "assert_workspace_carries_no_note_bodies",
    "assert_relocated_vault_leaves_no_note_bodies",
    "vault_is_relocated",
    "staging_root",
    "staging_root_for_write",
    "PlantedLink",
]


def staging_root(
    vault: str | os.PathLike[str],
    workspace: str | os.PathLike[str] | None = None,
) -> Path:
    """The ``.brain`` staging directory the Cowork VM runs on.

    THE ONE relocation-aware resolver. Vault and workspace are SEPARATE
    arguments because after the cutover they are separate places: the notes
    live off the mount, and the engine staging the VM executes
    (``engine/``, ``vendor/``, ``bin/``, ``model/``, ``skills/``, ``routines/``,
    ``capture-inbox/`` --- s01 JOB 4's STAYS rows) has to stay ON the mount,
    where the sandbox can reach it. Deriving one from the other is what breaks:

    * ``tools/cowork_workspace_install.sh`` took the VAULT as ``$1`` and
      derived the workspace as ``$VAULT/..`` (line 359);
    * :func:`brain.update.channels.stage_engine_and_skills` named its parameter
      ``workspace_path`` and was CALLED with ``vault_path``.

    Both are correct only while the vault sits one level inside the workspace.

    An EMPTY workspace string is not a workspace. Callers pass ``None`` for
    "co-located"; the registry stores ``""`` for a malformed entry, and
    ``Path("").resolve()`` is the CURRENT DIRECTORY --- so a bare ``""`` here
    would stage the engine into ``<cwd>/vault/.brain`` and point the leak
    refusal at whatever directory the operator happened to be in.
    :func:`brain.update.channels._restage_cowork_workspace` passes
    ``workspace_path or None`` for exactly that reason.

    Co-located (today, and any vault that never moves) resolves to
    ``<vault>/.brain`` --- byte-identical to the previous behaviour, which is
    what ``tests/test_update_restage.py::
    test_restage_workspaces_cowork_vm_stages_engine_at_vault_path_not_workspace_path``
    pins. Relocated resolves to ``<workspace>/vault/.brain``.
    """
    vault_p = Path(vault).resolve()
    if workspace is None:
        return vault_p / ".brain"
    workspace_p = Path(workspace).resolve()
    if vault_p == workspace_p or workspace_p in vault_p.parents:
        return vault_p / ".brain"
    return workspace_p / "vault" / ".brain"


class PlantedLink(OSError):
    """A symlink sits in the part of the staging path the Cowork VM can write."""


def staging_root_for_write(
    vault: str | os.PathLike[str],
    workspace: str | os.PathLike[str] | None = None,
) -> Path:
    """:func:`staging_root` for callers that WRITE under it; refuses a planted link.

    ``staging_root`` resolves the vault and the workspace but appends ``vault``
    and ``.brain`` UNRESOLVED, and those two names live on the mount the
    untrusted Cowork VM can write. ``ln -s ~/.config <ws>/vault`` would steer
    every staged file, ELF and ``rmtree`` of the host's staging pass to that
    directory (F85). Only the appended suffix can differ from its resolved form
    --- the base was resolved above --- so this refuses exactly a link there
    and never misfires on an OS-level link in the base (``/tmp``, ``/var``) or
    on ``..``.
    """
    from ._support.key_support import refuse_key_files_in
    from ._support.vault_paths import refuse_key_folder_overlap

    for tree in (vault, workspace):  # never stage into a tree that holds a key folder
        if tree is not None:
            refuse_key_folder_overlap(tree)
            refuse_key_files_in(tree)
    root = staging_root(vault, workspace)
    real = root.resolve()
    if real != root:
        raise PlantedLink(
            f"refusing to stage through a symlink under the attached folder: "
            f"{root} resolves to {real}")
    return root


class MountLeak(RuntimeError):
    """A staging call would leave a note body inside an attached workspace."""


def assert_workspace_carries_no_note_bodies(
    workspace: str | os.PathLike[str], *, caller: str
) -> None:
    """Refuse to stage into ``workspace`` while it carries a recoverable note body.

    This is the refusal EVERY staging entry point makes, not just the shell
    script: ``src/brain/update/channels.py`` reaches the Python staging path
    directly, so ``/brainiac-update`` and provisioning would walk straight past
    a guard that lived only in ``tools/cowork_workspace_install.sh``.

    The scan is BUDGETED (``BRAIN_STAGING_SCAN_BUDGET``, default 120 s, zero or
    less = no clock) because the workspace is writable by the untrusted VM: a
    symlink ``ln -s / <workspace>/x`` hands the scanner the host's whole
    filesystem. A scan that runs out of budget is a REFUSAL, never an all-clear
    and never a crash, and it still names whatever the partial scan found.

    Raises :class:`MountLeak` naming every artefact found, so an operator does
    not have to re-derive the list from a bare refusal.
    """
    try:
        budget = float(os.environ.get(_SCAN_BUDGET_ENV, _SCAN_BUDGET_DEFAULT))
    except ValueError:  # a mistyped override falls back to the bounded default
        budget = _SCAN_BUDGET_DEFAULT
    unfinished = False
    try:
        leaks = recoverable_artifacts(
            workspace, budget_seconds=budget if budget > 0 else None)
    except ScanBudgetExceeded as exc:
        leaks, unfinished = exc.found, True
    if not leaks and not unfinished:
        return
    lines = "\n".join(f"  - {a}" for a in leaks)
    if unfinished:
        found = (f" Found before it stopped ({len(leaks)}, a floor, not a total):\n"
                 f"{lines}\n" if leaks else " ")
        raise MountLeak(
            f"{caller}: refusing to stage into {workspace} -- the scan for note "
            f"bodies did not finish within {budget:.0f}s, which is NOT an all-clear."
            f"{found}Likeliest cause: a symlink out of the folder to a huge tree "
            "(e.g. `ln -s / <folder>/x`), or a very large attached folder. Remove "
            "the link and re-run; if the folder really is that large, re-run with "
            f"{_SCAN_BUDGET_ENV}=<seconds> ({_SCAN_BUDGET_ENV}=0 scans with no clock)."
        )
    raise MountLeak(
        f"{caller}: refusing to stage into {workspace} -- a Cowork sandbox attaches "
        f"this folder and {len(leaks)} artefact(s) inside it still yield note bodies "
        f"(VULN-3385):\n{lines}\n"
        "Move the vault off the mount, publish the snapshot to a host-only "
        "$BRAIN_SNAPSHOT_DIR and keep the derived index under $BRAIN_INDEX_DIR, "
        "then re-run."
    )


def vault_is_relocated(
    vault: str | os.PathLike[str], workspace: str | os.PathLike[str]
) -> bool:
    """True once ``vault`` lives OUTSIDE the folder a Cowork sandbox attaches.

    The whole point of the cutover, expressed as one predicate so the staging
    refusal and its tests read the same rule.
    """
    vault_p = Path(vault).resolve()
    workspace_p = Path(workspace).resolve()
    return not (vault_p == workspace_p or workspace_p in vault_p.parents)


def assert_relocated_vault_leaves_no_note_bodies(
    workspace: str | os.PathLike[str],
    vault: str | os.PathLike[str],
    *,
    caller: str,
) -> None:
    """Refuse to stage a RELOCATED vault into a workspace that still leaks bodies.

    THE REFUSAL every staging entry point makes -- not just the shell script.
    ``src/brain/update/channels.py`` reaches the Python staging path directly,
    so ``/brainiac-update`` and provisioning would walk straight past a guard
    that lived only in ``tools/cowork_workspace_install.sh``.

    Scoped to a RELOCATED vault, deliberately, and this is the load-bearing
    line: while the vault still sits inside the workspace, "a note body is
    inside the attached folder" is the vault ITSELF, and refusing there would
    break ``/brainiac-update`` on every vault that has not cut over yet --- a
    guard that blocks the ordinary case teaches operators to bypass it. That
    state is not unreported: :func:`brain.doctor.mount_leak
    .check_cowork_mount_leak` runs unconditionally and REPORTS it today as
    ``manual-required`` --- visible in ``brain doctor``, and deliberately NOT
    gating, because every vault is in that state until it cuts over and a gate
    that is red everywhere is a gate nobody reads. It becomes gating
    (``stale``) the moment the vault IS relocated and a body is still there.
    This sentence said "fails ``brain doctor`` on it today" until 2026-08-29,
    which described a guard the code does not have. This function owns the
    OTHER half --- once the vault has moved, staging may never put a corpus, a
    snapshot, an index or an abandoned original back on the mount.

    Raises :class:`MountLeak` naming every artefact found, so an operator does
    not have to re-derive the list from a bare refusal.
    """
    if not vault_is_relocated(vault, workspace):
        return
    assert_workspace_carries_no_note_bodies(workspace, caller=caller)


def _main(argv: list[str] | None = None) -> int:
    """``python3 -m brain.cowork_staging --vault V --workspace W``.

    The shell installer's ONE door to this module, doing both jobs in one
    call so bash never re-derives either rule:

    * prints the staging root (:func:`staging_root`) on stdout, so
      ``tools/cowork_workspace_install.sh`` stops computing ``$VAULT/.brain``
      itself and cannot drift from :func:`brain.update.channels
      .stage_engine_and_skills`;
    * exits **2**, printing the artefact list to stderr, when the vault is
      relocated and the workspace still yields note bodies, or when the
      staging root is reached through a symlink the VM planted (F85).

    Stdlib-only on purpose: this runs BEFORE the installer has resolved a
    semantic-capable interpreter, on whatever bare ``python3`` is on PATH.
    """
    import argparse
    import sys

    from ._support.key_support import KeystoreError

    ap = argparse.ArgumentParser(prog="brain.cowork_staging")
    ap.add_argument("--vault", required=True, help="the vault directory (holds brain/ raw/)")
    ap.add_argument("--workspace", required=True,
                    help="the folder a Cowork sandbox attaches")
    ap.add_argument("--caller", default="cowork_workspace_install.sh")
    args = ap.parse_args(argv)
    try:
        assert_relocated_vault_leaves_no_note_bodies(
            args.workspace, args.vault, caller=args.caller)
        root = staging_root_for_write(args.vault, args.workspace)
    except (MountLeak, PlantedLink, KeystoreError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(root)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry
    raise SystemExit(_main())
