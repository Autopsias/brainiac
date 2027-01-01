"""Stage external intake before the nightly sync."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from .context import MaintenanceRun
from .. import config, maintenance
from .._support.core_protocols import CoreBound

if TYPE_CHECKING:
    from .._support.core_protocols import CoreHost


class IntakeFoldsService(CoreBound):
    """Provide pre-sync maintenance intake folds."""

    def future_artifact_fold(self, run: MaintenanceRun) -> None:
        """Remove future-dated derived brief artifacts before regeneration."""
        reaped = maintenance.reap_future_dated_artifacts(
            config.brief_dir(self._host.vault), run.date
        )
        if reaped:
            run.auto_fixed.append(
                maintenance.auto_fixed_item(
                    "reap-future-artifacts",
                    "brief/",
                    f"removed {len(reaped)} future-dated brief/digest file(s): "
                    f"{', '.join(reaped)}",
                )
            )

    def workspace_sweep_fold(self, run: MaintenanceRun) -> None:
        """Sweep settled workspace files into the ingestion drop zone."""
        sweep_dirs, sweep_age = maintenance.workspace_sweep_config()
        if not sweep_dirs:
            return
        try:
            result = maintenance.sweep_workspace(
                sweep_dirs, self._host.vault / "inbox", sweep_age
            )
            run.results["workspace_sweep"] = result
            for refused in result["refused_dirs"]:
                run.blocked.append(
                    maintenance.blocked_item(
                        f"workspace sweep refused {refused}: it is a symlink "
                        "(a Cowork session can plant one to pull owner files "
                        "into the vault)",
                        "filesystem",
                        "after the link is removed or the source points at the "
                        "real folder",
                    )
                )
            for refused in result["refused_inbox"]:
                run.blocked.append(
                    maintenance.blocked_item(
                        f"workspace sweep refused to move files into {refused}: "
                        "it (or the vault folder above it) is a symlink (a "
                        "Cowork session can plant one to send owner files "
                        "outside the vault)",
                        "filesystem",
                        "after the link is removed and the real folder is back",
                    )
                )
            if result["swept"]:
                run.auto_fixed.append(
                    maintenance.auto_fixed_item(
                        "workspace-sweep",
                        str(self._host.vault / "inbox"),
                        f"swept {len(result['swept'])} settled workspace file(s) "
                        f"into inbox/ (age>{sweep_age}d)",
                    )
                )
        except Exception as exc:  # noqa: BLE001 — records a blocked item so the maintain run continues
            run.blocked.append(
                maintenance.blocked_item(
                    f"workspace sweep failed: {exc}",
                    "filesystem",
                    "next maintain run",
                )
            )

    def provision_drain_fold(self, run: MaintenanceRun) -> None:
        """Report pending new-vault provision requests written by a Cowork session.

        PRV-10. A new vault waits for the owner (decision C1, 2027-01-01); only
        requests of registered vaults are consumed here. Rides the hourly daily branch instead of a new
        scheduled task (AGENTS.md §6). Cheap no-op scan when no request is
        pending."""
        try:
            from ..setup import provision as _provision
            _provision.maintain_fold(
                run.results, run.auto_fixed, run.action_required)
        except Exception as exc:  # noqa: BLE001 — records a blocked item so the maintain run continues
            run.blocked.append(
                maintenance.blocked_item(
                    f"provision drain failed: {exc}",
                    "workspace registry / filesystem",
                    "next maintain run",
                )
            )


class IntakeFoldsMixin:
    """Compatibility base for a class that mixes the intake folds into itself.

    brainiac-cos tests subclass it with only ``self.vault`` set (ADR-0016
    §3.6). Each method runs the typed service with this object as its host.
    """

    def future_artifact_fold(self, run: MaintenanceRun) -> None:
        return IntakeFoldsService(cast("CoreHost", self)).future_artifact_fold(run)

    def workspace_sweep_fold(self, run: MaintenanceRun) -> None:
        return IntakeFoldsService(cast("CoreHost", self)).workspace_sweep_fold(run)

    def provision_drain_fold(self, run: MaintenanceRun) -> None:
        return IntakeFoldsService(cast("CoreHost", self)).provision_drain_fold(run)
