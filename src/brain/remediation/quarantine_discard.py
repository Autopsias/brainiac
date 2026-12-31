"""Carry out the owner's "discard it" for a file in quarantine.

The question on the shared mount names no file, so the host keeps its own record of the
exact files behind each question. "discard it" is offered only when that record is
certain. It moves those files to ``inbox/_quarantine/_resolved/`` and deletes nothing."""
from __future__ import annotations

import datetime
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from ..atomic_temp import write_text_atomic
from ..lock import vault_writer_lock
from . import state as _rs

DISCARD = "discard it"
BLOCKED_KEY = "quarantine-discard:blocked"
_FILENAME = "quarantine-questions.json"
_ROOT = Path("inbox") / "_quarantine"
KEYS = ("remediation:quarantine:", "remediation:quarantine-exhausted:")


def _load(vault: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads((_rs.remediation_dir(vault) / _FILENAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    # The folder is chosen by a file on the mount, so the record must name this vault.
    return raw["questions"] if raw["vault"] == _rs.vault_binding(vault) else {}


def _save(vault: Path, questions: dict[str, dict[str, Any]]) -> None:
    write_text_atomic(_rs.private_dir(vault) / _FILENAME, json.dumps(
        {"vault": _rs.vault_binding(vault), "questions": questions}, indent=1, sort_keys=True))


def _identity(st: os.stat_result) -> list[int]:
    if not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
        raise ValueError("not a file")
    return [st.st_ino, st.st_size, st.st_mtime_ns]


def _exact_files(vault: Path, finding: str, files: list[str]) -> dict[str, list[int]]:
    """``{name in the reason folder: identity}``. Raises when one file is not certain.

    An exhausted file has a path that was read from the folder. The other names come from
    the import report: the sender chose them, and a file whose name was taken went to
    ``<stem>.<n><suffix>`` without a word there."""
    # Imported here: at the top it loads the document libraries at each engine start.
    from ..ingest.pipeline_files import pinned_parent
    from ..ingest.pipeline_move_rescue import list_pinned

    kind, reason = finding.split(":", 1)
    from_folder = kind == "quarantine-exhausted"
    if not files or Path(reason).name != reason or reason.startswith("_"):
        raise ValueError("no files to name")
    out = {}
    with pinned_parent(vault / _ROOT / reason / "entry", 3, create=False) as (_, fd):
        folder = vault / _ROOT / reason
        present = list_pinned(folder, fd)
        for file in files:
            name = Path(file).name
            if (Path(file) != _ROOT / reason / name) if from_folder else file != name:
                raise ValueError("not in this folder")
            renamed = re.compile(re.escape(Path(name).stem) + r"\.\d+" + re.escape(Path(name).suffix))
            if not from_folder and (
                    files.count(name) > 1 or any(map(renamed.fullmatch, present))):
                raise ValueError("more than one file has this name")
            out[name] = _identity(os.stat(folder / name if fd is None else name,
                                          dir_fd=fd, follow_symlinks=False))
    return out


def prepare(vault: Path, question: dict[str, Any], files: list[str], today: datetime.date) -> None:
    """Record the files behind ``question`` before it is asked, or withdraw the option."""
    if DISCARD not in question["options"]:
        return
    finding = question["finding"][0]
    try:
        exact = _exact_files(vault, finding, files)
        # The date and number tell two questions with one reason apart, also for the text check.
        context = (f"{question['context']} \"{DISCARD}\" moves the file(s) of this question to "
                   f"`{_ROOT.as_posix()}/_resolved/` in the next hourly run and deletes nothing. "
                   f"Question {question['key'].rsplit(':', 1)[1]}, {today.isoformat()}.")
        _save(vault, {**_load(vault), question["key"]: {
            "question": question["question"], "context": context,
            "reason": finding.split(":", 1)[1],
            "options": question["options"], "asked": today.isoformat(), "files": exact}})
        question["context"] = context
    except Exception:  # noqa: BLE001 — an option nobody can carry out is not offered
        question["options"] = [o for o in question["options"] if o != DISCARD]
        question["context"] += (" Brainiac cannot move the file(s) for you here, because it is not "
                                "certain which ones they are.")


def can_carry_out(vault: Path, key: str) -> bool:
    """Whether "discard it" can do something for the question ``key``."""
    try:
        return key in _load(vault)
    except Exception:  # noqa: BLE001 — an unreadable record carries out nothing
        return False


def _move(vault: Path, key: str, row: dict[str, Any], same_text: bool) -> tuple[int, int]:
    """``(moved, not moved)``. A file that is no longer there needs nothing."""
    from ..ingest.pipeline_files import pinned_parent, unique_destination

    moved = left = 0
    source = vault / _ROOT / row["reason"]
    batch = vault / _ROOT / "_resolved" / f"{row['asked']}-{row['reason']}-{key.rsplit(':', 1)[1]}"
    for name, identity in row["files"].items():
        try:
            # Both folders are on the mount, so both are held open without following a link.
            with pinned_parent(source / name, 3, create=False) as (src, src_fd):
                found = _identity(os.stat(src, dir_fd=src_fd, follow_symlinks=False))
                if found != identity or not same_text:
                    raise ValueError("not the file or not the question that the owner answered")
                for item in (src, src.with_name(f"{src.name}.reason.txt")):
                    if item != src and not os.path.lexists(source / item.name):
                        continue
                    with pinned_parent(unique_destination(batch, item.name), 4) as (dest, dest_fd):
                        os.rename(item, dest, src_dir_fd=src_fd, dst_dir_fd=dest_fd)
                    moved += item == src
        except FileNotFoundError:   # also raised when the destination cannot be made
            left += os.path.lexists(source / name)
        except (OSError, ValueError):
            left += 1
    return moved, left


def _withdraw_unknown(core: Any, questions: dict[str, dict[str, Any]]) -> None:
    """Take the option from an open question that has no record, such as one that an
    earlier version asked: the answer would close it and move nothing."""
    entries, changed = core._read_inbox(), False
    for entry in entries:
        key = str(entry.get("key"))
        if (entry.get("status", "open") == "open" and key.startswith(KEYS)
                and key not in questions and DISCARD in (entry.get("options") or [])):
            entry["options"] = [o for o in entry["options"] if o != DISCARD]
            changed = True
    if changed:
        core._write_inbox(entries)


def is_outdated(question: dict[str, Any], done: set[str]) -> bool:
    """Whether ``question`` was made before this run moved its files. The list of exhausted
    files is older than the move, so the next run asks again with the correct list."""
    kind = question["key"].rsplit(":", 1)[0]
    return question["key"] in done or (
        kind.startswith(KEYS[1]) and any(key.rsplit(":", 1)[0] == kind for key in done))


def carry_out(core: Any, today: datetime.date) -> tuple[set[str], list[tuple[str, str]]]:
    """Execute the answers. Returns the finished questions and at most one banner: a
    count, because the feed reaches the VM."""
    vault, done, blocked = Path(core.vault), set(), 0
    try:
        with vault_writer_lock(vault, verb="quarantine-discard"):
            questions, decisions = _load(vault), _rs.owner_decisions(vault)
            for key in sorted(questions.keys() & decisions.keys()):
                row, decision = questions[key], decisions[key]
                answer = str(decision.get("answer") or "").strip()
                if answer not in row["options"]:
                    continue    # not readable, so the question is asked again
                if answer == DISCARD:
                    # The queue is on the mount. An answer to a changed text is no answer.
                    moved, left = _move(vault, key, row, all(
                        decision.get(k) == row[k] for k in ("question", "context")))
                    if moved:
                        core._append_hot_once(f"maintain:{key}:{moved}", (
                            f"## {today.isoformat()} — Quarantine: {moved} file(s) discarded\n"
                            f"- You answered \"{DISCARD}\". They are in "
                            f"`{_ROOT.as_posix()}/_resolved/`; nothing was deleted.\n"))
                    if left:
                        blocked += left
                        continue
                    done.add(key)
                del questions[key]
                _save(vault, questions)
            _withdraw_unknown(core, questions)
    except Exception as exc:  # noqa: BLE001 — an answer that did nothing must be seen
        return done, [(BLOCKED_KEY, "Your answers about files in quarantine could not be read or "
                                    f"carried out ({type(exc).__name__}). Nothing was deleted.")]
    return done, [(BLOCKED_KEY, (
        f"{blocked} file(s) in quarantine were not moved after your answer \"{DISCARD}\": the "
        "file or the question changed after Brainiac asked. Look in `inbox/_quarantine/` and "
        "move or delete them yourself."))] if blocked else []
