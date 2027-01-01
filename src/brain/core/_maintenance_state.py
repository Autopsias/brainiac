"""Maintenance state methods for BrainCore."""
from __future__ import annotations

import threading

from ._shared import (
    Any,
    Path,
    WriterLockBusy,
    config,
    vault_writer_lock,
)
from .._support.core_protocols import CoreBound
from .._support.regular_file import read_regular_text

_INBOX_THREAD_LOCK = threading.RLock()


class MaintenanceStateService(CoreBound):
    """Maintenance state methods for BrainCore."""

    def _acquire_maintain_lock(
        self, lock_path: Path, *, stale_after_seconds: float = 2 * 3600,
    ) -> dict[str, Any] | None:
        """Best-effort single-runner lock. Returns the lock-info dict on
        success, or ``None`` if another live-looking ``maintain`` run holds it
        (caller should skip the run, never block/wait). A lock older than
        ``stale_after_seconds`` — far beyond the ADR's ~60s/5min graphify
        budget — is treated as an abandoned crash and broken automatically.

        A lock whose holder is DEAD is broken immediately (2026-08-18). The
        two-hour timer alone left a crashed run blocking every hourly firing
        for two hours: measured on a live reference vault, where a dead pid held
        this lock for 92 minutes and the corpus-invariant metrics went on
        reporting a regression that was already repaired. Liveness is checked
        only for a lock written by THIS host — the file sits on the Cowork
        mount, and a pid number means nothing across machines — and only ever
        shortens the wait for a dead pid. A pid that is alive on this host keeps
        the lock past ``stale_after_seconds``, for at most 24 hours."""
        import json as _json
        import os as _os
        import socket as _socket
        import time as _time

        lock_path.parent.mkdir(parents=True, exist_ok=True)
        info = {"pid": _os.getpid(), "started": _time.time(),
                "host": _socket.gethostname()}
        try:
            fd = _os.open(str(lock_path), _os.O_CREAT | _os.O_EXCL | _os.O_WRONLY)
            with _os.fdopen(fd, "w") as fh:
                fh.write(_json.dumps(info))
            return info
        except FileExistsError:
            pass
        existing = self._host._read_maintain_lock(lock_path)
        started = existing.get("started")
        expired = (isinstance(started, (int, float))
                   and (_time.time() - started) > stale_after_seconds)
        dead = self._host._maintain_lock_holder_is_dead(existing)
        # A live run keeps its lock past the timer: on 2026-12-01 a second run
        # started beside a slow first one. A day caps a reused or hung pid.
        pid = existing.get("pid")
        if (expired and not dead and isinstance(pid, int) and pid > 0
                and existing.get("host") == info["host"]
                and info["started"] - started <= 24 * 3600):
            expired = False
        # No runner makes a FIFO here; kept, it would skip every later run.
        if expired or dead or lock_path.is_fifo():
            lock_path.unlink(missing_ok=True)
            return self._host._acquire_maintain_lock(lock_path, stale_after_seconds=stale_after_seconds)
        return None

    @staticmethod
    def _maintain_lock_holder_is_dead(existing: dict[str, Any]) -> bool:
        """True only when THIS host wrote the lock and that pid is gone."""
        from .._support.maintain_state_read import maintain_lock_holder_is_dead

        return maintain_lock_holder_is_dead(existing)

    def _read_maintain_lock(self, lock_path: Path) -> dict[str, Any]:
        import json as _json

        try:
            return _json.loads(read_regular_text(lock_path))
        except (OSError, ValueError):
            return {}
    def _release_maintain_lock(self, lock_path: Path) -> None:
        lock_path.unlink(missing_ok=True)
    def _mark_writer_busy(
        self, state: dict[str, Any], branch: str, d: Any, exc: "WriterLockBusy"
    ) -> None:
        """CC-02 skip contract (s02 owns this definition; s05 consumes it).

        A clean writer-busy skip is NOT a failure and NOT work completed:
        - status literal ``skipped-writer-busy``
        - refresh ``last_attempt``; NEVER increment ``consecutive_failures``
        - record ``writer_busy_since`` (first consecutive skip) + holder
          (pid/verb) metadata
        - increment a SEPARATE ``consecutive_skips`` counter
        - NEVER touch ``last_run`` / ``last_successful_index_run`` -- those
          mean work completed, and are what liveness detection keys on.
        """
        prev = _v if isinstance(_v := state.get(branch), dict) else {}
        entry = dict(prev)
        entry["last_attempt"] = d.isoformat()
        entry["status"] = "skipped-writer-busy"
        entry["consecutive_skips"] = int(prev.get("consecutive_skips", 0)) + 1
        entry["writer_busy_since"] = prev.get("writer_busy_since") or d.isoformat()
        entry["writer_busy_holder"] = {
            "pid": exc.holder.get("pid"), "verb": exc.holder.get("verb"),
        }
        # Left exactly as they were -- a skip is not a failure.
        entry["consecutive_failures"] = int(prev.get("consecutive_failures", 0))
        state[branch] = entry
    def _load_maintain_state(self, defects: list[str] | None = None) -> dict[str, Any]:
        """The HOST-PRIVATE copy (F104): the mount file is VM-writable, so it
        is a display projection and is never what the engine decides from.
        Malformed fields are dropped; ``defects`` collects a line for each."""
        from ..maintenance import state_store as _store

        return _store.load(self._host.vault, defects)
    def _save_maintain_state(self, state: dict[str, Any]) -> None:
        """Atomic write (tmp + replace) so a crash mid-write never corrupts
        the file the session-start hook and ``brain status`` both read. Writes
        the host-private authoritative copy, then the mount projection."""
        from ..maintenance import state_store as _store

        _store.save(self._host.vault, state)
    def _note_graphify_build_outcome(
        self, *, status: str, attempted_at: str, detail: str = "",
    ) -> None:
        """Best-effort, ALWAYS-updated record of the graphify build's last
        outcome, persisted into ``.brain/maintain-state.json`` under the
        ``graphify`` entry's ``last_build_*`` keys (finding 4, 2026-07-20
        dedup batch) — deliberately SEPARATE from ``maintain()``'s own
        ``_mark("graphify", ...)`` due/streak bookkeeping (`last_run`,
        `consecutive_failures`, ...), so a raw/manual `brain graphify`
        invocation (never wrapped by `maintain`) still leaves a trace
        `brain status`/the retro fold can see, without ever perturbing
        `maintain`'s own monthly-floor streak logic. Never raises — this is
        observability, not a load-bearing write."""
        try:
            state = self._host._load_maintain_state()
            prev = _v if isinstance(_v := state.get("graphify"), dict) else {}
            entry = dict(prev)
            entry["last_build_attempt"] = attempted_at
            entry["last_build_status"] = status
            if detail:
                entry["last_build_detail"] = detail
            else:
                entry.pop("last_build_detail", None)
            state["graphify"] = entry
            self._host._save_maintain_state(state)
        except Exception:  # noqa: BLE001 — observability only, never blocking
            pass
    def _maintain_heartbeat_summary(self, today: Any = None) -> dict[str, Any]:
        """``brain status`` surfacing (HARDENED:premortem) — a heartbeat older
        than 48h on the ``daily`` branch, or any branch with >=2 consecutive
        failures, is flagged. Reads the SAME file `maintain` writes and the
        session-start hook already reads (one file, two consumers)."""
        import datetime as _dt

        from .. import maintenance as maint

        state = self._host._load_maintain_state()
        if not state:
            return {"status": "no-record", "note": "no maintain-state.json yet — brain maintain has not run"}
        today = today or _dt.date.today()
        branches: dict[str, Any] = {}
        stale, repeated_failures, escalated = [], [], []
        for branch, entry in state.items():
            if str(branch).startswith("_"):
                continue  # [S04 fix 7] marker, not a branch (mirrors maintain()'s own filter)
            if not isinstance(entry, dict):
                continue
            last_run = entry.get("last_run")
            age_hours: float | None = None
            if last_run:
                try:
                    age_hours = (today - _dt.date.fromisoformat(last_run)).days * 24
                except ValueError:
                    age_hours = None
            branches[branch] = {
                "last_run": last_run,
                "last_attempt": entry.get("last_attempt"),
                "status": entry.get("status"),
                "consecutive_failures": entry.get("consecutive_failures", 0),
                "age_hours": age_hours,
            }
            if branch == "daily" and (entry.get("failed") or (age_hours is not None and age_hours > 48)):
                stale.append(branch)
            if int(entry.get("consecutive_failures", 0) or 0) >= 2:
                repeated_failures.append(branch)
            # The same rule as `brain doctor`: a job that stopped running, or lock skips.
            if maint.branch_escalation(branch, entry, today)["escalate"]:
                escalated.append(branch)
        overall = ("stale" if stale else "repeated_failures" if repeated_failures
                   else "escalated" if escalated else "ok")
        return {
            "status": overall, "stale_branches": stale,
            "repeated_failure_branches": repeated_failures,
            "escalated_branches": escalated, "branches": branches,
        }
    def _hot_md_path(self) -> Path:
        return config.memory_dir(self._host.vault) / "hot.md"
    def append_hot_entry(self: Any, dedup_key: str, entry_md: str) -> bool:
        """Public alias for :meth:`_append_hot_once` (ADR-0015 §1.3, host-only)."""
        self._host._require_host("append a hot.md entry")
        return self._host._append_hot_once(dedup_key, entry_md)

    def _append_hot_once(self, key: str, entry_md: str) -> bool:
        """Append ``entry_md`` to ``hot.md`` guarded by an idempotency-key
        HTML comment; a no-op (returns ``False``) if the key is already
        present — the per-branch/per-run-date idempotency guard for every
        scheduled fold that queues a hot-queue entry (HARDENED:codex).

        Two shared gates live HERE so every fold renderer inherits them:
        (1) vault-absolute paths are rewritten vault-relative (retro
        signature ``absolute-paths`` — an absolute path in fold output goes
        stale on a vault move); (2) the idempotency check also scans rotated
        ``archive/hot-*.md`` segments, so an entry rotated out by
        ``_rotate_hot_md`` is never re-appended under the same key."""
        import os as _os
        from ..ingest import pinned_text
        path = self._host._hot_md_path()
        for root in {str(self._host.vault), str(Path(self._host.vault).resolve())}:
            entry_md = entry_md.replace(root.rstrip(_os.sep) + _os.sep, "")
        # Paths OUTSIDE the vault (a plan worktree, a log) still leak the host
        # home (retro signature ``absolute-paths``, run263 in the field): ~/.
        for home in {str(Path.home()), str(Path.home().resolve())}:
            entry_md = entry_md.replace(home.rstrip(_os.sep) + _os.sep, "~/")
        marker = f"<!-- idempotency-key: {key} -->"
        # .brain/ is VM-writable on a co-located mount (F7): hot.md is read and
        # appended through one no-follow descriptor in pinned folders.
        with pinned_text.open_for_append(path, 2) as fd:
            existing = pinned_text.read_fd(fd).decode("utf-8")
            if marker in existing or self._hot_archive_has(path, marker):
                return False
            sep = "\n" if existing and not existing.endswith("\n") else ""
            _os.write(fd, (sep + marker + "\n" + entry_md.rstrip("\n") + "\n\n").encode("utf-8"))
        return True
    def _hot_archive_has(self, path: Path, marker: str) -> bool:
        """True when a rotated ``archive/hot-*.md`` segment holds ``marker``."""
        from ..ingest import pinned_text
        # ponytail: linear scan of rotated segments; index them if they ever
        # number in the hundreds.
        try:
            with pinned_text.pinned_dir(path.parent / "archive", 3, create=False) as d:
                for name in d.names():
                    if not (name.startswith("hot-") and name.endswith(".md")):
                        continue
                    try:
                        if marker in d.read_text(name):
                            return True
                    except OSError:
                        continue
        except FileNotFoundError:
            pass
        return False
    def _rotate_hot_md(self, today: Any) -> bool:
        """Rotate aged, resolved hot.md entries into ``archive/hot-<date>.md``
        once the live file exceeds the soft cap (retro signature
        ``hot-md-bloat``) — same auto-rotate posture handoff.md already has.
        Pure judgment lives in ``maintenance.rotate_hot_md``; this method is
        the file I/O. Returns True when a rotation happened."""
        from .. import maintenance as maint
        from ..ingest import pinned_text
        path = self._host._hot_md_path()
        text = pinned_text.read_text(path, 2)  # no link followed (F7/F120)
        if text is None:
            return False
        kept, rotated = maint.rotate_hot_md(text, today)
        if not rotated:
            return False
        with pinned_text.pinned_dir(path.parent / "archive", 3) as d:
            d.append_text(f"hot-{today.isoformat()}.md", rotated)
        # A temp file renamed over hot.md replaces a link swapped in since the read.
        pinned_text.replace_text(path, kept, 2)
        return True
    def _inbox_path(self) -> Path:
        return config.memory_dir(self._host.vault) / "inbox.jsonl"
    def read_inbox(self: Any) -> list[dict[str, Any]]:
        """Read parsed entries from the host owner-inbox JSONL (ADR-0015 §1.3, host-only)."""
        self._host._require_host("read the owner inbox")
        return self._host._read_inbox()

    def write_inbox(self: Any, entries: list[dict[str, Any]]) -> None:
        """Write entries to the host owner-inbox JSONL (ADR-0015 §1.3, host-only)."""
        self._host._require_host("write the owner inbox")
        self._host._write_inbox(entries)

    def _read_inbox(self) -> list[dict[str, Any]]:
        from .. import inbox as ibx
        from ..ingest.pipeline_files import pinned_parent, read_nofollow
        p = self._host._inbox_path()
        if not (p.exists() or p.is_symlink()):
            return []
        # .brain/ and memory/ are VM-writable on a co-located mount: never follow
        # a planted link, or its target is copied onto the mount by the next write.
        with pinned_parent(p, 2, create=False) as (name, dir_fd):
            return ibx.parse_inbox(read_nofollow(name, dir_fd=dir_fd).decode("utf-8"))

    def _write_inbox(self, entries: list[dict[str, Any]]) -> None:
        from .. import inbox as ibx
        from ..ingest import pinned_text
        # Pinned dirs + O_EXCL temp + rename: a VM-planted link at the name is
        # replaced, never written through (CWE-59).
        pinned_text.replace_bytes(
            self._host._inbox_path(), ibx.render_inbox(entries).encode("utf-8"), 2)
    def enqueue_question(self, question: dict[str, Any], *,
                         source: str = "", today: Any = None) -> bool:
        """Queue ONE owner-only decision (validated options+default). Idempotent
        on (source, question). Host-only: the queue is host session state under
        ``.brain/`` — the headless synthesis session enqueues, an interactive
        ``/brain-inbox`` answers. Returns True if newly appended."""
        from .. import inbox as ibx
        import datetime as _dt
        self._host._require_host("enqueue an owner question")
        d = today or _dt.date.today()
        with _INBOX_THREAD_LOCK, vault_writer_lock(self._host.vault, verb="inbox"):
            entries, appended = ibx.enqueue(
                self._host._read_inbox(), question, created=d.isoformat(), source=source)
            if appended:
                self._host._write_inbox(entries)
        return appended
    def answer_question(self, key: str, answer: str, *, today: Any = None,
                        answered_at: str | None = None) -> bool:
        """Record the owner's answer to queued question ``key``. Host-only. The
        answer is CONSUMED (executed through the audited write path) by the next
        fold — recording it here is plain host queue state, not an index write.

        The answer is ALSO appended to the host-private remediation answers
        ledger (REG-03). ``inbox.jsonl`` lives on the shared mount, so an
        ``answered`` line there is a CLAIM a VM can forge; audited remediation
        reads the ledger instead, and treats a missing ledger row as "not
        answered". Best-effort here, fail-closed there: an unwritable ledger
        must not lose the owner's answer from the queue they are looking at."""
        from .. import inbox as ibx
        from ..remediation import state as _remstate
        import datetime as _dt
        self._host._require_host("answer an owner question")
        d = today or _dt.date.today()
        with _INBOX_THREAD_LOCK, vault_writer_lock(self._host.vault, verb="inbox"):
            entries = self._host._read_inbox()
            # An older answered row can hold the same key, so take the open ones now.
            asked = [e for e in entries if e.get("key") == key and e.get("status", "open") == "open"]
            entries, matched = ibx.record_answer(
                entries, key, answer, answered=d.isoformat(), answered_at=answered_at)
            if matched:
                answered_row = asked[-1]
                texts = {(str(e.get("question", "")), str(e.get("context", ""))) for e in asked}
                question, context = texts.pop() if len(texts) == 1 else ("", "")
                recorded = _remstate.record_owner_answer(self._host.vault, {
                    "key": key, "answer": answer, "answered": d.isoformat(),
                    "answered_at": answered_row.get("answered_at"),
                    # Two texts under one key: nobody can say which one was answered.
                    "question": question, "context": context,
                    "source": answered_row.get("source", ""),
                })
                if not recorded:
                    raise OSError(f"failed to persist authoritative owner answer for {key!r}")
                self._host._write_inbox(entries)
        return matched
    def open_questions(self) -> list[dict[str, Any]]:
        """The open owner-decision queue (host-only read)."""
        from .. import inbox as ibx
        self._host._require_host("read the owner question queue")
        return ibx.open_questions(self._host._read_inbox())
    def _engine_feedback_dir(self) -> Path:
        return config.brain_runtime_dir(self._host.vault) / "engine-feedback"
    def retro(self, *, today: Any = None) -> dict[str, Any]:
        """Retro fold: scan this vault's own maintenance output for engine
        FAILURE SIGNATURES (future dates, absolute-path leakage, duplicate
        findings, future artifacts, hot.md bloat) and write a ready-to-run
        engine-repo prompt into ``.brain/engine-feedback/`` for each. Host-only,
        idempotent (one file per signature per day). Returns the signature ->
        evidence map plus the feedback files written."""
        from ..ingest import pinned_text
        from ..runtime import retro as rmod
        import datetime as _dt
        import re
        self._host._require_host("run the retro fold")
        d = today or _dt.date.today()

        hot_raw = pinned_text.read_bytes(self._host._hot_md_path(), 2) or b""
        findings = rmod.scan(hot_raw.decode("utf-8"), config.brief_dir(self._host.vault), d,
                             hot_md_bytes=len(hot_raw))

        written: list[str] = []
        fb_dir = self._host._engine_feedback_dir()
        # De-dup on the EVIDENCE FINGERPRINT across both the open queue and
        # resolved/ — not on the dated filename. hot.md is append-only, so the
        # entries proving a signature never disappear; keying the file on the
        # run date re-filed an already-fixed, already-resolved defect under a
        # fresh name every run (measured 2026-07-27). A fingerprint already
        # sitting in resolved/ is a defect the operator has closed: never
        # re-open it. Genuinely new evidence yields a new fingerprint and files.
        md_names = (pinned_text.subdir_names(fb_dir, 2, _is_md)
                    + pinned_text.subdir_names(fb_dir / "resolved", 3, _is_md))
        seen = {m.group(1) for n in md_names
                for m in [re.search(r"-([0-9a-f]{12})\.md$", n)] if m}
        todo = [(fp, rmod.render_engine_feedback(sig, ev, d))
                for sig, ev in findings.items()
                if (fp := rmod.evidence_fingerprint(sig, ev)) not in seen]
        if todo:
            # Pinned, not by path (F7): a plain file where the folder belongs
            # raises here, outside the per-file FileExistsError below.
            with pinned_text.pinned_dir(fb_dir, 2) as fb:
                for fp, (slug, md) in todo:
                    if fp in seen:
                        continue
                    try:
                        fb.create_text(f"{slug}.md", md)  # O_EXCL: a planted link is skipped
                    except FileExistsError:
                        continue
                    written.append(f"{slug}.md")
                    seen.add(fp)
        return {"date": d.isoformat(), "findings": findings, "feedback_written": written}
    def pending_engine_feedback(self) -> list[str]:
        """Filenames of engine-feedback prompts waiting to be fired at the repo.

        No ``src/`` code calls this: the SessionStart hooks and ``brain alerts``
        count ``engine-feedback/*.md`` with their own glob."""
        from ..ingest import pinned_text
        return pinned_text.subdir_names(self._host._engine_feedback_dir(), 2, _is_md)


def _is_md(name: str) -> bool:
    return name.endswith(".md") and not name.startswith(".")
