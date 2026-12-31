"""The owner confirms or dismisses a level conflict through the inbox.

An import that claims a higher level for a note already in the vault holds the note at
that level (``runtime.tier_conflicts``) until a person decides. This module asks one
question per open conflict and carries out the answer, read from the host-private
ledger only (``state.owner_decisions``)."""
from __future__ import annotations

import datetime
import os
from pathlib import Path
from typing import Any, Mapping

from .. import inbox as _inbox
from ..classification import DEFAULT_DENY_TIER, TIERS, rank
from ..frontmatter import parse_text
from ..lock import vault_writer_lock
from ..notes import sha256_text
from ..runtime import tier_conflicts as _tc
from . import state as _rs
from .._support.regular_file import read_regular_bytes
from .answers import deferred_holds
from .folds import _last_signed
from .questions import DEFER_ANSWER, digest, owner_cap

WAITING_KEY = "tier-conflict:waiting"
KEY_PREFIX = "remediation-level:"
CONFIRM = "keep the higher level"
DISMISS = "go back to the earlier level"
_DECISIONS = {CONFIRM: "confirm", DISMISS: "dismiss"}


def _open_conflicts(core: Any, vault: Path) -> tuple[dict[str, dict[str, Any]], dict[str, str | None]]:
    """``{question key: question}`` and ``{question key: lower limit}``. The key holds the time of the last claim, so a new
    claim after an answer is a new question."""
    store = _tc.load_conflict_store(vault)
    questions, floors = {}, {}
    for note_id in sorted({*store["by_id"], *store["unresolved_containers"]}):
        note = store["by_id"].get(note_id)
        container = store["unresolved_containers"].get(note_id)
        entries = [e for e in (note, container) if e]
        if not any(e.get("status") == "pending_host_review" for e in entries):
            continue
        key = KEY_PREFIX + digest([note_id, *(f"{e.get('effective_tier')} {e.get('updated_at')}"
                                              for e in entries)])[:12]
        floor, blocked = _way_back(core, vault, note) if note else (None, "")
        questions[key] = _question(key, note_id, note, container, blocked)
        floors[key] = floor
    return questions, floors


def _way_back(core: Any, vault: Path, note: Mapping[str, Any]) -> tuple[str, str]:
    """``(lowest level a dismissal may give, why there is no dismissal)``.

    The files are on the shared mount and can change at any time. So each one is read
    once, its text must be the newest signed text of exactly that path, and the level of
    that text goes to the resolver as a lower limit. A later read can only raise it."""
    row = core.index.conn.execute(
        "SELECT classification, path FROM notes WHERE id = ?", (note["note_id"],)).fetchone()
    if row and rank(str(row[0])) > rank(str(note["effective_tier"])):
        return DEFAULT_DENY_TIER, (f"The note itself is now at {row[0]}, so there is no way "
                                   "back to a lower level here.")
    claimed = str(note["rel_path"])     # can be a default path that does not exist
    known = str(row[1]) if row else claimed
    for root in (vault, vault.resolve()):
        if Path(known).is_relative_to(root):
            known = Path(known).relative_to(root).as_posix()
    floor = "Public"
    for rel in {known, claimed}:
        if not os.path.lexists(vault / rel):
            floor = DEFAULT_DENY_TIER if rel == known else floor
            continue
        try:
            text = read_regular_bytes(vault / rel).decode("utf-8")
            signed = _last_signed(core, rel) == sha256_text(text)
            level = str(parse_text(text)[0].get("classification")) if signed else ""
        except (OSError, ValueError):
            signed = False
        if not signed:
            return DEFAULT_DENY_TIER, (
                "The file has no signature for its present text, so check the text and save it "
                "with `brain write` before you can go back to the earlier level.")
        floor = max(floor, level if level in TIERS else DEFAULT_DENY_TIER, key=rank)
    return floor, ""


def _question(key: str, note_id: str, note: Mapping[str, Any] | None,
              container: Mapping[str, Any] | None, blocked: str) -> dict[str, Any]:
    entries = [e for e in (note, container) if e]
    high = max((str(e["effective_tier"]) for e in entries), key=rank)
    low = next((t for e in entries if (t := e.get("trusted_tier") or e.get("existing_tier"))), None)
    was = f"its earlier level is {low}" if low else "its earlier level is in the note"
    scope = f"Brainiac uses {high} until you decide."
    if container:
        scope = (f"Brainiac could not check every part of the file, so it holds EVERY source in "
                 f"`raw/` at {container['effective_tier']} or higher until you decide, and "
                 f"\"{DISMISS}\" ends that for all of them.")
    return {
        "key": key,
        "note_id": note_id,
        "question": (f"`{note_id}` was imported again, and the new file says {high}; {was}. "
                     f"{scope} {blocked + ' ' if blocked else ''}Which level is right?"),
        "options": [CONFIRM, *([] if blocked else [DISMISS]), DEFER_ANSWER],
        "default": DEFER_ANSWER,
        "context": (f"The level comes from the file itself, not from you. The default "
                    f"({DEFER_ANSWER}) keeps {high} and asks again later. The next hourly "
                    "run carries out the answer and writes it to the audit log."),
        "classification": high,
    }


def _carry_out(core: Any, vault: Path, today: datetime.date) -> set[str]:
    """Execute the answers. Returns the keys that the owner put off for now."""
    decisions = _rs.owner_decisions(vault)
    questions, floors = _open_conflicts(core, vault)
    for key, question in questions.items():
        row = decisions.get(key) or {}
        answer = str(row.get("answer") or "").strip()
        decision = _DECISIONS.get(answer) if answer in question["options"] else None
        # The queue is on the shared mount. An answer to a changed text is no answer.
        if decision is None or any(row.get(k) != question[k] for k in ("question", "context")):
            continue
        try:
            _tc.resolve_tier_conflict(vault, question["note_id"], decision=decision, reviewer="owner",
                                      audit_chain=core.audit, index=core.index,
                                      floor=floors[key])
        except (KeyError, ValueError):
            continue    # still open, so it is counted and asked again below
    return deferred_holds(decisions, today)


def ask(core: Any, today: datetime.date) -> list[tuple[str, str]]:
    """Carry out the answers, then ask what fits the queue. Returns ONE banner for the
    conflicts that are not in the queue: a count, because the feed reaches the VM."""
    vault = Path(core.vault)
    try:
        with vault_writer_lock(vault, verb="tier-conflict"):
            holds = _carry_out(core, vault, today)
            waiting, _floors = _open_conflicts(core, vault)
            entries = core._read_inbox()
            asked = {str(e.get("key")) for e in _inbox.open_questions(entries)}
            gone = {k for k in asked if k.startswith(KEY_PREFIX)} - set(waiting)
            if gone:
                entries, _closed = _inbox.expire_questions(entries, gone, expired=today.isoformat())
                core._write_inbox(entries)
                asked -= gone
            for key, question in waiting.items():
                if key in asked | holds or len(asked) >= owner_cap():
                    continue
                if core.enqueue_question(question,
                                         source="remediation:tier-conflict", today=today):
                    asked.add(key)
    except Exception as exc:  # noqa: BLE001 — a conflict nobody can see is the fault this repairs
        return [(WAITING_KEY, "The open level conflicts could not be read or asked "
                              f"({type(exc).__name__}). The higher levels stay in force.")]
    left = len(set(waiting) - asked)
    return [(WAITING_KEY, f"{left} level conflict(s) wait for your decision and are not in "
                          "the inbox now. The higher level stays in force. Each one is "
                          "asked when a place is free.")] if left else []
