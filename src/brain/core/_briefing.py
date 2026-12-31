"""Briefing render methods for BrainCore."""
from __future__ import annotations

import logging
from ._shared import (
    Any,
    Path,
    classification,
    config,
    frontmatter,
    safe_slug,
    source_repo_root,
    vault_writer_lock,
)
from .._support.core_protocols import CoreBound


class CoreBriefingService(CoreBound):
    """Briefing render methods for BrainCore."""

    def capture(
        self,
        content: str,
        *,
        note_id: str | None = None,
        note_type: str | None = None,
        classification: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        """Unified capture verb (UX-01).

        HOST path: enforce frontmatter → draft_capture → drain-on-invoke IN THE
                   SAME CALL (validate + sanitise + sign + index) → incremental
                   sync → note immediately retrievable.
        VM path:   enforce frontmatter → draft_capture (capture-inbox/, unsigned,
                   unindexed) → host drain-on-invoke picks it up on the next run.

        No signing key is ever touched on the VM path. The VM drops an untrusted
        draft; the host validates, signs, and indexes it on drain-on-invoke.

        Both legs commit through ONE lane (2026-09-01). Until then the host
        branch called ``write_note`` directly, and the broker (a host process,
        serving Cowork too) ran that branch: a sandbox capture was signed and
        indexed with no untrusted-author checks and could REPLACE an existing
        note, ``raw/`` included. Now the only difference between the legs is
        WHEN the drain runs. What the host lane refuses that the direct write
        did not: an id that already exists (``duplicate-id``; declare
        ``updates: <id>`` to change a note), a forged ``provenance.verified``,
        an id that escapes its subtree.
        """
        from .. import capture as cap_mod

        override: dict[str, Any] = {}
        if note_id:
            override["id"] = note_id
        if note_type:
            override["type"] = note_type
        if classification:
            override["classification"] = classification

        enforced = cap_mod.enforce(content, override=override or None)

        if self._host.role == config.ROLE_HOST:
            meta, _body = frontmatter.parse_text(enforced)
            nid = safe_slug(meta.get("id", "capture"))  # same C-1/C-2 trust boundary
            ntype = str(meta.get("type", "note"))
            staged = self._host.draft_capture(enforced, ident=nid, is_source=(ntype == "source"))
            draft = Path(staged["draft"])
            with vault_writer_lock(self._host.vault, verb="capture"):
                drain_res = self._host.drain_drafts()
            sync_res = self._host.sync(drain=False)  # drained above; just reconcile
            sync_out = {
                "added": sync_res.get("added", 0),
                "updated": sync_res.get("updated", 0),
            }
            refusal = next(
                (s for s in drain_res["details"]["skipped"] if s["draft"] == draft.name),
                None,
            )
            if refusal is not None:
                if refusal["reason"].startswith("duplicate-id"):
                    # The note already exists; a stale draft would be re-refused
                    # on every drain and count as pending forever.
                    draft.unlink(missing_ok=True)
                return {
                    "id": nid,
                    "signed": False,
                    "indexed": False,
                    "role": "host",
                    "refused": refusal["reason"],
                    "sync": sync_out,
                }
            rel = f"raw/{nid}.md" if ntype == "source" else f"brain/resources/{nid}.md"
            return {
                "id": nid,
                "path": str(self._host.vault / rel),
                "signed": True,
                "indexed": True,
                "role": "host",
                "sync": sync_out,
            }
        else:
            res = self._host.draft_capture(enforced, ident=None, is_source=False)
            return {
                "id": res["id"],
                "draft": res["draft"],
                "signed": False,
                "indexed": False,
                "role": "vm",
                "note": "draft in capture-inbox/; host drain-on-invoke will sign + index",
            }
    def brief(
        self, *, max_recent: int = 5, drain: bool = True,
        max_tier: str = classification.DEFAULT_MAX_TIER,
    ) -> dict[str, Any]:
        """Generate the morning brief (UX-02).

        Drains pending captures first (HOST only) — making this the guaranteed
        daily drain FLOOR when run as the scheduled task. Always reports the
        pending count BEFORE the drain attempt so a stalled drain is visible
        next morning via the tripwire line.

        VM leg: reports pending count + index stats (read-only view) but cannot
        drain (no signing key).

        The recent-notes list is routed through the SAME egress.apply_gate
        chokepoint as every other read verb (H-1) — a summary surface must not
        leak titles/paths/classification of withheld-tier notes.
        """
        from ..reports import brief as brief_mod
        from .. import egress
        from ..snapshot import snapshot_status

        pending_before = self._host._count_pending_drafts()
        drain_res: dict[str, Any] = {"promoted": 0, "skipped": 0}

        if self._host.role == config.ROLE_HOST and drain:
            try:
                drain_res = self._host.drain_drafts()
            except Exception as exc:  # noqa: BLE001 — records the error in drain_res and still builds the brief
                drain_res = {"promoted": 0, "skipped": 0, "error": str(exc)}

        try:
            stats = self._host.index.stats()
        except Exception as exc:  # noqa: BLE001 — logs a warning and reports zero index counts
            logging.getLogger(__name__).warning("brief: index.stats() failed; reporting zero counts: %s", exc)
            stats = {"notes": 0, "chunks": 0}

        try:
            recent = self._host.recent(limit=max_recent)
        except Exception as exc:  # noqa: BLE001 — logs a warning and reports no recent notes
            logging.getLogger(__name__).warning("brief: recent() failed; reporting no recent notes: %s", exc)
            recent = []

        surfaced, egress_report = egress.apply_gate(recent, max_tier=max_tier)

        snap = snapshot_status(config.snapshot_dir(self._host.vault))
        age_hours: float | None = None
        if snap.get("snapshot") == "present" and snap.get("age_seconds") is not None:
            age_hours = snap["age_seconds"] / 3600

        cos_liveness: dict[str, Any] | None = None
        if self._host.role == config.ROLE_HOST:
            try:
                from .. import host_hooks as _host_hooks

                hooks = _host_hooks.providers_with(
                    _host_hooks.load_core_hooks(self._host), "brief_hook_liveness",
                )
                if hooks:
                    for provider in hooks:
                        cand = _host_hooks.call_hook_method(
                            provider, "brief_hook_liveness", self._host, default=None,
                        )
                        if cand is not None:
                            cos_liveness = cand
                            break
            except Exception:  # noqa: BLE001 — a liveness read never breaks the brief
                cos_liveness = None

        result = brief_mod.build_brief(
            index_stats=stats,
            recent_notes=surfaced,
            pending_before_drain=pending_before,
            drain_result=drain_res,
            snapshot_age_hours=age_hours,
            max_recent=max_recent,
            maintain_state=self._host._load_maintain_state(),
            cos_liveness=cos_liveness,
        )
        result["egress"] = egress_report
        return result
    def digest(
        self, *, days: int = 7, max_tier: str = classification.DEFAULT_MAX_TIER,
    ) -> dict[str, Any]:
        """Generate the weekly digest (UX-02).

        Shows notes from the past ``days`` days. Available on both host and VM
        legs (read-only; reads from the index/snapshot in use for this role).

        The recent-notes list is gated through egress.apply_gate before it is
        built into the digest (H-1) — same chokepoint as every other read verb.
        """
        from ..reports import brief as brief_mod
        from .. import egress

        try:
            stats = self._host.index.stats()
        except Exception as exc:  # noqa: BLE001 — logs a warning and reports zero index counts
            logging.getLogger(__name__).warning("brief_html: index.stats() failed; reporting zero counts: %s", exc)
            stats = {"notes": 0, "chunks": 0}

        try:
            recent = self._host.recent(limit=500)
        except Exception as exc:  # noqa: BLE001 — logs a warning and reports no recent notes
            logging.getLogger(__name__).warning("brief_html: recent() failed; reporting no recent notes: %s", exc)
            recent = []

        surfaced, egress_report = egress.apply_gate(recent, max_tier=max_tier)

        result = brief_mod.build_digest(
            index_stats=stats, recent_notes=surfaced, days=days,
            maintain_state=self._host._load_maintain_state(),
        )
        result["egress"] = egress_report
        return result
    def _autoresearch_status(self, today: Any) -> dict[str, Any]:
        """Maintenance-visibility line data (HARDENED:claude, AUT-01): scan
        ``eval/runs/autoresearch-*.json`` for the newest ``captured``
        timestamp and judge staleness via the pure
        ``maintenance.autoresearch_staleness`` helper. No autoresearch run has
        landed at this session (aut-04 is session s11, after this one) — a
        missing/unreadable artifact is treated as ``never_run``, never an
        error, so the brief still renders."""
        import datetime as _dt
        import json

        from .. import maintenance as maint

        latest: _dt.datetime | None = None
        repo_root = source_repo_root()
        if repo_root is not None:
            runs_dir = repo_root / "eval" / "runs"
            try:
                for p in runs_dir.glob("autoresearch-*.json"):
                    try:
                        data = json.loads(p.read_text(encoding="utf-8"))
                        ts = _dt.datetime.fromisoformat(str(data.get("captured")))
                    except Exception:  # fail-open: unreadable run file is skipped  # noqa: BLE001 — skips this run file and reads the next
                        continue
                    if latest is None or ts > latest:
                        latest = ts
            except Exception:  # fail-open: no runs dir means no autoresearch history  # noqa: BLE001 — keeps the newest timestamp read so far and goes on
                pass
        return maint.autoresearch_staleness(latest.date() if latest else None, today)
    def brief_html(
        self, *, max_recent: int = 5, drain: bool = True,
        max_tier: str = classification.VM_DEFAULT_MAX_TIER, today: Any = None,
    ) -> dict[str, Any]:
        """Render + write the branded HTML morning brief (AUT-01, ADR-0003
        Ruling c) to ``.brain/brief/``. HOST-ONLY: this writes a FILE, a new
        egress surface the stdout gate does not cover, so every section is
        composed from data already routed through ``egress.apply_gate`` at
        ``max_tier`` (default Internal) before it reaches the pure renderer
        (``brain.reports.brief.render_brief_html``), which does no I/O of its own —
        gathering + gating happens entirely here.
        """
        import datetime as _dt

        from ..reports import brief as brief_mod
        from .. import egress
        from .. import maintenance as maint
        from ..ingest import pinned_text
        from .. import overlay as ov

        self._host._require_host("write the HTML morning brief")
        d = today or _dt.date.today()

        base = self._host.brief(max_recent=max_recent, drain=drain, max_tier=max_tier)

        try:
            stale_links = self._host.index.stale_wikilink_targets()
        except Exception as exc:  # noqa: BLE001 — logs a warning and reports no stale links
            logging.getLogger(__name__).warning("brief_html: stale_wikilink_targets() failed; reporting none: %s", exc)
            stale_links = []
        # The gate, not the index level: a tier conflict can hide an end already.
        ends = {n["id"]: n for s in stale_links for n in (s["from"], s["target"]) if n}
        visible = {n["id"] for n in egress.apply_gate(ends.values(), max_tier=max_tier)[0]}
        stale_links = [
            s for s in stale_links
            if s["from"]["id"] in visible and (s["target"] is None or s["target"]["id"] in visible)
        ]

        try:
            revisit_sample = self._host.index.revisit_sample(today=d, k=10)
        except Exception as exc:  # noqa: BLE001 — logs a warning and reports an empty revisit sample
            logging.getLogger(__name__).warning("brief_html: revisit_sample() failed; reporting none: %s", exc)
            revisit_sample = []
        revisit_sample, _ = egress.apply_gate(revisit_sample, max_tier=max_tier)

        open_recs: list[dict[str, Any]] = []
        try:
            # No link followed, no FIFO waited on (F7): .brain/ is VM-writable.
            open_text = pinned_text.read_text(config.recommendations_open_path(self._host.vault), 2)
            if open_text is not None:
                open_recs = maint.parse_recommendation_lines(open_text)
        except Exception as exc:  # noqa: BLE001 — logs a warning and reports no open recommendations
            logging.getLogger(__name__).warning("brief_html: open recommendations unreadable; reporting none: %s", exc)
            open_recs = []

        hot_head: list[str] = []
        try:
            hot_text = pinned_text.read_text(self._host._hot_md_path(), 2)
            if hot_text is not None:
                hot_head = brief_mod.parse_hot_entries(hot_text)[-5:]
        except Exception as exc:  # noqa: BLE001 — logs a warning and reports no hot.md entries
            logging.getLogger(__name__).warning("brief_html: hot.md unreadable; reporting none: %s", exc)
            hot_head = []

        autoresearch = self._host._autoresearch_status(d)
        brand = ov.resolve_brand(self._host.vault)

        html_text = brief_mod.render_brief_html(
            base, stale_links=stale_links, revisit_sample=revisit_sample,
            open_recommendations=open_recs, hot_head=hot_head,
            autoresearch=autoresearch, brand=brand,
        )

        out_dir = config.brief_dir(self._host.vault)
        dated = out_dir / f"brief-{d.isoformat()}.html"
        latest = out_dir / "brief-latest.html"
        _write_brief_file(dated, html_text)
        _write_brief_file(latest, html_text)
        return {"path": str(dated), "latest_path": str(latest), "bytes": len(html_text)}
    def digest_html(
        self, *, days: int = 7, max_tier: str = classification.VM_DEFAULT_MAX_TIER,
        today: Any = None,
    ) -> dict[str, Any]:
        """Render + write the branded HTML weekly digest (AUT-03, ADR-0003
        Ruling c) to ``.brain/brief/``. HOST-ONLY (writes a file). Notes are
        already routed through ``egress.apply_gate`` inside ``self.digest()``
        before the pure renderer (``brain.reports.brief.render_digest_html``) formats
        them — the renderer performs no I/O."""
        import datetime as _dt

        from ..reports import brief as brief_mod
        from .. import overlay as ov

        self._host._require_host("write the HTML weekly digest")
        d = today or _dt.date.today()

        base = self._host.digest(days=days, max_tier=max_tier)
        brand = ov.resolve_brand(self._host.vault)
        html_text = brief_mod.render_digest_html(base, brand=brand)

        out_dir = config.brief_dir(self._host.vault)
        dated = out_dir / f"digest-{d.isoformat()}.html"
        latest = out_dir / "digest-latest.html"
        _write_brief_file(dated, html_text)
        _write_brief_file(latest, html_text)
        return {"path": str(dated), "latest_path": str(latest), "bytes": len(html_text)}
    def health_report(
        self,
        *,
        today: Any = None,
        days: int | None = None,
        include_path: bool = True,
    ) -> dict[str, Any]:
        """Render + write the static HTML health report (``brain
        health-report``) to ``.brain/brief/health-latest.html`` — a single
        colored verdict (HEALTHY/DEGRADED/BROKEN) + an "act now" list +
        maintain-branch/index/snapshot/trend tables, assembled entirely from
        data the engine already collects (maintain-state.json,
        health-history.jsonl, ``brain doctor``, ``status()``). HOST-ONLY:
        writes a file, same posture as ``brief_html``/``digest_html``. See
        ``brain.reports.healthreport`` for the render contract.

        When ``days`` is given (e.g. ``--days 30``), renders the local
        counts-only window report (FIELD-17 / ACCEPT-12) instead, preserving
        default behavior when ``days`` is omitted. Passing
        ``include_path=False`` omits the vault filesystem ``path`` from the
        returned envelope while still rendering the HTML file locally."""
        from ..reports import healthreport as hr

        self._host._require_host("render the health report")
        out_dir = config.brief_dir(self._host.vault)
        if days is not None:
            if days < 1:
                raise ValueError("days must be >= 1")
            data = hr.collect_month_report_data(
                Path(self._host.vault), days=days, today=today,
            )
            html_text = hr.render_month_report_html(data)
            path = out_dir / f"health-report-{days}d.html"
            _write_brief_file(path, html_text)
            payload: dict[str, Any] = {
                "verdict": data["verdict"],
                "act_now": [],
                "month_report": data,
                "report_rendered": True,
            }
            if include_path:
                payload["path"] = str(path)
            return payload
        data = hr.collect_health_report_data(self._host, today=today)
        html_text = hr.render_health_report_html(data)
        path = out_dir / "health-latest.html"
        _write_brief_file(path, html_text)
        default_payload: dict[str, Any] = {
            "verdict": data["verdict"],
            "act_now": data["act_now"],
        }
        if include_path:
            default_payload["path"] = str(path)
        return default_payload
    def graph_report(self, *, today: Any = None) -> dict[str, Any]:
        """Render + write the static HTML graph explorer (``brain
        graph-report``) to ``.brain/graph/graph-explorer.html`` — a
        self-contained WebGL link-graph + 3D semantic-map page, rebuilt from
        the graphify discovery build (``.brain/graph/graph.json``,
        ``authoritative: false``) plus the live index. HOST-ONLY: reads the
        writable index, writes a file. See ``brain.reports.graphreport`` for the
        payload/render contract. Never crashes on missing embeddings — see
        that module's ``semantic_note`` degrade path."""
        from ..reports import graphreport as gr

        self._host._require_host("render the graph report")
        return gr.generate_graph_report(self._host, today=today)


def _write_brief_file(path: Path, html_text: str) -> None:
    """Write ``.brain/brief/<name>`` through pinned folders (F7): a temp file
    renamed over the name replaces a VM-planted link instead of writing through it."""
    from ..ingest import pinned_text

    pinned_text.replace_text(path, html_text, 2)
