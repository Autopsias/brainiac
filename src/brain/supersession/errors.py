"""Supersede error classes, shared by ``brain.core`` and the folds that call it."""
from __future__ import annotations


class SupersedePreconditionFailed(ValueError):
    """A caller's out-of-band ``expect`` preconditions no longer hold.

    Raised INSIDE ``supersede``'s writer lock, before the first signed write,
    so a proposal decided against one state of the vault can never apply
    against another (VER-02: an owner-accepted supersede proposal sits in the
    queue while the nightly folds keep running).
    """

class SupersedeJournalUnreadable(RuntimeError):
    """The crash journal for an unfinished ``supersede``/``unsupersede`` exists
    but cannot be parsed, so the pre-transaction content of a half-written
    version chain is not recoverable automatically.

    Fail closed: the journal is PRESERVED and every supersession verb refuses
    until a human repairs the two notes and removes it. Its own class because
    the nightly dedup fold swallows a per-pair `Exception` and moves on, which
    would turn a sticky, vault-wide refusal into a silent zero — the fold
    re-raises this one instead of counting it as "nothing to merge".
    """
