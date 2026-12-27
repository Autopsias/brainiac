# The deliverables shelf

> The folder where the latest version of every output you produced from vault
> content sits, grouped by project, so you can find it in Finder without
> knowing a single command. It is **generated** — the nightly rebuilds it, and
> nothing you do to the folder itself is ever read back as authority.

Design of record: [ADR 0010](adr/0010-deliverables-shelf-outside-the-vault.md).
Capture rule (what makes a note a deliverable in the first place): AGENTS.md §4.

---

## 1 · What it is

One real copy per **marked, non-retired deliverable**:

```
<shelf>/
├── README.md                 ← generated index: what is here, newest first
├── shelf-manifest.json       ← published advisory view (never read for authority)
├── <project-slug>/           ← one folder per project
│   └── <payload filename>
└── _previous/<run-id>/       ← displaced copies; nothing is ever deleted
```

A note is a deliverable when its frontmatter carries `deliverable: true` (plus
an optional `project:`). The copy on the shelf is the **payload**: the archived
original the note's `source:` points at when there is one, otherwise the note's
own `.md`. `type:` is never changed to mark something — `type: decision` *is*
the decision layer, and retagging would mark the file by removing it from
retrieval.

Its **effective tier is the higher of the note's and its payload's**, and the
README states the highest tier present at the top. The folder is owner-only
(`0700`/`0600`, re-proved every run).

## 2 · Where it lives, and why it is outside `vault/`

Default `<vault>/../brain-deliverables`; override with
`$BRAIN_DELIVERABLES_DIR`. `brain status` prints the resolved path.

`vault/` is walked by machinery that treats every `.md` under it as a note
unless a rule says otherwise. A tree of copies inside it would have needed a
permanent exclusion in `scan_vault`, in `backup.py`, in `brain project --dest`,
and in every whole-vault walker written from then on — each omission a silent
leak. It would also have fed `auto_dedup_tier1` a byte-identical twin of every
Markdown deliverable and let that fold retire the real note against the
convenience copy. Outside the tree, none of those are guards that can be
forgotten; they are absent problems.

The resolver **fails closed** rather than guessing, and every refusal names
`$BRAIN_DELIVERABLES_DIR` and its recovery in the message. It refuses when the
target's parent is your home directory; when the parent is a git working tree
root and the override was not set explicitly; when the target collides with an
existing non-empty directory the binding registry does not name; when the vault
has no stable id; and when the target is already bound to a **different** vault
(one host-private registry, first claim wins — two sibling vaults under one
parent would otherwise each displace the other's entries).

A refused shelf is **not placed at all**. There is deliberately no fallback
inside `vault/`.

## 3 · How it is maintained

`deliverables_shelf_fold` runs on every `brain-nightly` firing — a fold, not a
second scheduled task, so it rides the umbrella's run lock, state file and
health history. Each run:

1. takes the census (every marked, non-retired note with a resolvable payload);
2. plans one shelf path per entry, suffixing `(<note-id>)` on **all** members of
   a basename collision so the result never depends on scan order;
3. writes the ledger **before** touching a file, claiming every path the run
   could write and recognising both the old and the new bytes;
4. copies what changed, and **moves** — never deletes — anything displaced into
   `_previous/<run-id>/`.

Three guards you will meet in the report:

- **`diverged`** — the bytes on disk are not the fold's. An owner edit or a
  hand-dropped file sitting exactly where a deliverable wants to go. The fold
  touches neither side and carries the ledger row forward so it stays visible.
- **`unknown`** — a file on the shelf no ledger row claims. Reported, never
  touched. (`_previous/` is excluded from this report.)
- **`moves_held`** — a blast-radius cap. A run may replace or retire at most a
  fifth of the ledger (floor 5); a census that reads **zero** over a non-empty
  ledger is the signature of a failed read, not an emptied vault, and holds the
  moves outright. `$BRAIN_SHELF_MAX_MOVES` is the explicit escape.

Three corpus invariants trend the mechanism in `health-history.jsonl`:
`unshelved_deliverables`, `stale_shelf_entries`, and
`unanchored_deliverable_payloads` (drop-lane payloads that never got an anchor —
the one metric that can still see a failure after marking stops entirely).

**Never hand-edit the shelf.** Edits to `README.md` are overwritten on the next
run, and an edited payload turns into a `diverged` row that stops the fold from
maintaining that entry at all. Change the note, not the copy.

### 3.1 Declaring that a drop replaces an older version (SUP-01, 2026-09-18)

A new version is a supersede, never an edit. To declare it without a terminal,
put a sidecar beside the file in the drop folder:

```
vault/inbox/_deliverables/<project>/ASR-2026-final.xlsx
vault/inbox/_deliverables/<project>/ASR-2026-final.xlsx.supersedes
```

The sidecar's body is the old note id, bare or as `[[wikilink]]`; one per line,
`#` starts a comment. A dropped `.md` may carry `replaces: <id>` in its own
frontmatter instead. The next ingest lands payload and anchor as always, then
stages each old id as a default-reject owner question (the drop folder is
VM-writable, so the file alone retires nothing); the owner's accept retires
it under the new one through the audited `supersede`. An old id above the tier
a Cowork VM may read (`Internal` at most) is refused as unknown, so a drop
admitted at the default `MNPI` is retired with `brain supersede`. When
the old id was itself a drop-lane deliverable, its anchor is retired too, so
the shelf shows one version. The sidecar is consumed; it is never ingested.

A declaration that cannot be applied (unknown id, already superseded, the new
note itself) does not fail the ingest. It is reported as
`supersede_declared_failed` — in the maintain results, in `brain alerts`, on
the exceptions page, and as a corpus invariant. Repair it on the host with
`brain supersede <old-id> <new-id>`. Full contract: AGENTS.md §4.

## 4 · The accepted trade-off: Spotlight and Finder show both

The shelf holds **copies**, so macOS indexes the vault note *and* its shelf copy
independently and a Spotlight search returns both. That is accepted, not fixed.

Symlinks would collapse the two, and were rejected: they break on Windows, on
cloud sync, and across the Cowork VirtioFS mount. Hard links were rejected too —
editing the shelf file would edit the archived original, and `raw/` is immutable
by contract.

If the duplication bothers you on a particular machine, exclude the shelf
directory from Spotlight (System Settings → Siri & Spotlight → Search Privacy).
The vault copy stays indexed.

---

## 5 · Backfilling an existing vault — the repeatable procedure

A vault that has been in use before the marker existed holds deliverables
nobody ever marked. This is the procedure that was run against the reference
vault on 2026-08-24; follow it exactly for the next one. Evidence from that run:
`_evidence/s06/backfill-proposal.json` and `_evidence/s07/shelf-after.md`.

### 5.1 Scan — propose, write nothing

Walk **both** populations and emit ONE proposal file:

- **the vault**, for notes that are produced outputs but carry no marker;
- **the owner's own finals folder**, if one exists, for documents the vault
  never ingested.

Rubric — a row is a candidate when it is a **document produced from vault
content about the business**. Exclude, each with its reason recorded in the
proposal so the owner can audit the *exclusions* as well as the candidates:
notes whose authorship cannot be established; entity and generated maps;
knowledge notes with no underlying document; operational vault or tooling
records; payloads that do not resolve; ingested third-party material; production
run records; and any dot-directory of tool state (`.trust/`, `.memo-loop/`) —
that is machine state, not a document.

Every candidate row carries, and the proposal is worthless without them:

| Field | Why |
|---|---|
| `note_sha256` | the note file as approved |
| `frontmatter_sha256` | the frontmatter block alone |
| `payload_sha256` + `payload_kind` | **the archived bytes** — a raw note's own `sha256:` is over extracted Markdown, so hashing the note leaves the approved bytes unbound |
| `audit_head` (batch-level) | the chain tip the decision was made against |
| `title`, `type`, `note_path` | so a substituted note contradicts the row |
| proposed `project` and `classification` | a folder-row with no reasoned tier **fails closed to MNPI** — the drop lane declares `Internal` and the tier guard only raises against an existing higher-tier twin, so an undeclared unique synthesis would enter Internal and reach an Internal-capped VM |

Also record a **complete before-image of the owner's folder** — every file,
including the excluded dot-directories — with a per-file sha256 and one tree
digest. Without every row, "copy, never move" is unverifiable.

Version families (`…-v14`/`…-v15`) are **proposed**, never applied. CUR-01: only
an owner accept may link two documents as a supersession.

### 5.2 Owner review — one decision card

Give the owner the counts, the exclusions with their reasons, and the specific
costs of saying yes (superseded drafts landing beside the current version; one
document reachable under several note names). The answer is a ruling recorded in
the plan's review log, because a checkpoint passes no text to the session that
executes it.

### 5.3 Preflight — one complete pass, over both populations, writing nothing

Everything is verified before anything is written. An abort here is cheap; a
half-applied mass write to a live vault is not.

- every vault row: the id resolves, **all three hashes** still match, the title
  and type do not contradict the row, the note is not already retired;
- the **batch audit head** still equals the live chain tip. If the chain has
  moved, that is an **abort, not a re-bind** — never re-stamp rows against a
  newer head to make a batch apply;
- every folder row: still present, bytes and size unchanged;
- **admissibility through the lane's own dry run** — `handler_for` →
  `handler.available()` → `read_nofollow` → `_extract_verified`. "A handler
  claims this suffix" is not the admission test: it misses an unavailable
  dependency and an extraction that quarantines, and a permanently inadmissible
  file discovered mid-ingest is discovered after approved writes have landed;
- the **shelf side**: resolve it (the resolver can refuse), read the ledger, plan
  the moves, and check the run against the move cap;
- the folder tree digest, compared **here**, before anything is written.

Probe each ad-hoc check with a **known positive** before trusting its all-clear —
a check that returns clean because its input was empty is worse than no check.

**Abort condition.** If any row fails, write the complete mismatch list and stop
without writing anything. Do not repair the proposal. Do not apply the part that
verified.

### 5.4 Apply — one audited batch

Stamps and any approved supersessions go through **one batch verb**
(`deliverables_apply.apply_batch`), not a sequence of individual writes:
`brain write` does not take the writer lock and each `supersede` takes its own,
so the obvious way is N unsynchronised transactions the hourly nightly can
interleave with. The batch takes the outer writer lock **once**, re-checks every
recorded hash and the audit head **under it**, and keeps a per-row journal whose
`pre`/`post` images let an interrupted run resume forward without ever
re-stamping a note something outside the batch has changed.

The stamp is **additive** — `deliverable: true` plus `project:`, and `type:` is
never rewritten. That is what keeps a mass stamp reversible by deleting two
lines.

### 5.5 Absorb the owner's folder — through the ordinary drop lane

Copy each approved file into the drop lane's claim folder and run the normal
drain (`deliverables_absorb.absorb`). No bespoke import path: a second
ingest route is a second thing to keep correct forever.

- **Copy, never move.** The owner's folder is left exactly as found; the undo is
  that the original was never touched.
- Each row's copy goes into a claim folder of its own, whose path holds the row's
  tier and project. It replaces no waiting file and declares nothing for other
  drops. The drain empties the whole lane, so the preflight still refuses if a drop
  folder holds any payload this batch did not stage. A deliverable that waits after
  a failed import is taken too, at its own tier; a row whose bytes were signed below
  the row's tier is refused, and its copy is kept in `inbox/_held/`.
- A row whose import fails waits there for the next run. One that cannot be
  imported is kept in `inbox/_held/`, and its result names the place.
- A **byte-identical duplicate is not re-ingested, and not simply skipped
  either**: it still needs the brain-zone anchor that puts it on the shelf.
  "Already present" describes the payload, never the outcome.
- `raw/` is immutable, so a failure at row 90 of 120 cannot be rolled back. The
  driver's guarantee is **resumability**, and the row-done test is the host's own
  record of what the lane ingested, never the driver's journal — a journal that
  was the sole authority would be a second opinion about the vault's contents,
  and the disagreement would surface as a double ingest. "Present" means **the
  lane ingested these bytes on this host**. The lane's own stage hook
  (`deliverables.anchor_for`) writes the hash of the bytes the drain read,
  archived and signed, and the final raw id into a host-private record
  (`deliverables_ingested`, off the mount beside the drop-lane journal, 0700 dir
  / 0600 file), as its **first** statement, before the anchor write. The record
  is keyed by bytes, never by a file name: a decoy dropped into another lane
  folder, or a staged copy swapped before the drain, is recorded under its own
  hash and cannot stand in for the owner's file (that row stays visibly open, for
  example `quarantined: archive_collision`). The driver reads the mount's
  `ingest-manifest.json` **nowhere**: a Cowork VM writes that file, and one
  forged line used to make the host sign an anchor for a file it never ingested.
  An entry counts only while it is a plain slug and `raw/<id>.md` is a real file
  under `raw/`.
  - **Owner-visible consequences.** The record starts empty, so (a) a file
    absorbed through the driver *before* it existed is not recognised: a re-run
    files the copy into `inbox/_duplicate` and its row reports
    `ingested: false`, `reason: "duplicates: <id>"` and stays open, while the
    anchor the original absorption wrote is untouched; (b) a file that entered
    the vault by an *ordinary* drop (no lane, no anchor) is not recognised
    either, so it cannot be anchored through the driver and needs the batch stamp
    route of section 5.4 (`deliverables_apply.apply_batch`); (c) a lost manifest
    line no longer makes the driver say `already_present`. Each is a visible row
    with a named reason. Renaming the file repairs none of them, because the
    drain keys on the bytes.
  - **Crash window, stated exactly.** The record exists before the anchor write
    and before the driver sees the drain's report, so a kill inside the anchor
    write, or after the drain returned, resumes as `already_present`. One
    sub-window remains, not zero: between the signed raw note write returning and
    the first statement of `anchor_for` (the manifest save, the claim unlink, the
    guard admit). A kill there falls back to the drain's own visible
    `duplicates: <id>` outcome.
  - **What this does not close** (same class, not touched here; checked against
    the tree at the time of this change). `pipeline_stages.py:163-173`
    `_manifest_gate`: the drain still files a drop of forged-line bytes aside as a
    duplicate — a visible veto, no anchor is written. `ingest/transcript.py:170`:
    a forged line makes `ingest-transcript` answer `duplicate: true` and write
    nothing. `maintenance_retention.py:154`: the duplicate-retention fold reads
    it and prunes a parked duplicate only after re-hashing the archived original
    the line leads to (`_verify_duplicate_provenance`), which is itself on the
    mount. `remediation_extract_retry.py:178`: a forged
    line can mark an extraction-retry target done, which stops the retry.
    `cos/_attachment_store.py:97`: the attachment undo and join take the id from
    it (a plain slug) as the note an undo retires — the most consequential of the
    five. An owner-level host process is out of scope (A-14).

### 5.6 Fold and verify — render it, never a count

Run the shelf fold and read **its own report**. Then render the result as the
owner will see it: `ls -R` of the resolved shelf plus the generated README,
quoted into evidence. A green exit code is not evidence the operation succeeded.

Check, in this order:

1. the fold's `copied` / `diverged` / `unknown` / `ledger_entries` agree with the
   rendered listing. On a first run there should be no `diverged` and no
   `unknown` — either one means investigate before going further;
2. `verify-audit` is clean (chain ok, no unexplained content drift);
3. **recompute the owner's folder tree digest** and quote it beside the recorded
   one — a check over only the approved rows would miss exactly the files nobody
   is watching;
4. record the **first** `unshelved_deliverables` value **after** the apply.
   Floors ratchet to best-ever, so a pre-backfill reading pins a floor the
   backfill immediately ratchets away, and the metric would detect nothing
   during the exact window it exists for.
