# Context

Domain language for the `brain` engine. Terms here are the ones that were ambiguous enough
to cause a real design error — not a glossary of every noun in the codebase.

## Index lifecycle

**Rebuild** — a full re-index of the vault from scratch: every note chunked, embedded and
written. Builds into a temp DB and atomically swaps it into the live path on success.
**Budget hours, not minutes.** This line said "90+ minutes" until 2026-09-04, which read
as "about ninety" and sent a plan session into a rebuild it could not finish. The one
window ever captured on the reference vault ran 30.25 minutes and wrote 7,030 of 119,454
chunks (5.9%, 3.8733 chunks/s); extrapolated, that is **8.57 h**, and the engine's own ETA
over the same window put it at 7.78 h. Both are PROJECTIONS from a single unfinished run —
no rate across windows was ever measured — so treat the order of magnitude as the finding,
not the digits. Source: `_plans/security-followup-2026-09-01/_evidence/security-followup/s05-concealment-design.md`.

**Sync** — an incremental reconcile by path + content-hash; only changed/new notes are
re-indexed. **Sync is not a separate operation from rebuild**: `sync()` self-delegates to
`rebuild()` whenever the schema is missing or the embed model changed
(`index.py:558-565`, modes `rebuild(no-schema)` / `rebuild(model-change)`). Any reasoning
that treats them as two independent actors — two lock holders, two durations — is wrong.

**Complete temp DB** — a rebuild staging DB carrying a `meta`-table row marking completion,
written and committed **in the same transaction as its final batch**. Only a complete temp
DB may be swapped into the live path. Introduced because per-batch commits made "the
function returned normally" an insufficient completeness signal. The marker lives *in the
DB*, never in the JSON manifest — a filesystem write cannot join a SQLite transaction, and
the two files have independent durability across a power loss. See
[ADR 0007](docs/adr/0007-resumable-rebuild-staging-artifact.md).

**Staging artifact** — a surviving partial rebuild, deliberately preserved for resume. It
is **DB + WAL + SHM as a unit**, never the DB alone: with WAL enabled, committed batches
may live only in `<temp>-wal` until a checkpoint. Distinct from a *leak*, which is an
orphaned temp file failing validation and is still deleted on sight.

**Manifest** — advisory pre-flight metadata beside a staging artifact (model id, embedding
dimension, schema version, backend, index-format version, vault fingerprint), used to
reject an unusable partial cheaply before opening the DB. It is **not** the completion
authority.

## Concurrency

**Single-writer discipline** — at most one process writes the index at a time, enforced by
an advisory `flock` held for the writer's process lifetime. The lock is taken at the
**outermost write verb** and is re-entrant within a process (because sync delegates to
rebuild). Read paths never take it, and the read-only VM posture (`mode=ro` +
`PRAGMA query_only=ON`) must create no lock file at all.

**Writer-busy skip** — the outcome when a scheduled run cannot acquire the writer lock
because a long rebuild holds it. It is **not a failure**: it exits 0, refreshes
`last_attempt`, and does not increment `consecutive_failures`. Conflating the two would
let one 90-minute rebuild manufacture an hour of "failures" and fire a spurious
escalation.

## Retrieval ranking

**Fusion leg** — one ranked candidate list contributing `w / (rrf_k + rank)` into the RRF
sum. There are two organic legs (lexical/BM25 and dense/vector); ADR 0008 adds a third,
`exact`, for alias and title matches. A leg contributes in **rank space** — it never reasons
about score magnitude, which is the whole point of RRF.

The rank-space property is **load-bearing, not incidental**: it is what gives the fused
score a known RRF ceiling, and that ceiling is what makes every post-fusion *prior* a
damping-only factor (see *prior* vs *boost* below). So a proposal to fuse in **score
space** — a convex combination of normalized leg scores, however well evidenced in the
literature — is not a drop-in tuning change: it moves the ceiling, silently redefines what
the zone-authority and staleness priors mean, and strands the `exact` leg's weights, which
are calibrated in rank space. Such a change requires an ADR superseding this entry, never
a flag alone.

**Fusing constant** (`RRF_K_FUSE`) vs **calibration key** (`RRF_K_EXACT`) — two different
60-vs-3 numbers that are easy to conflate. `RRF_K_EXACT` (60) is ADR 0008's calibration
key: it gates whether the exact leg may participate at all, and is what a stored query-log
record replays against. `RRF_K_FUSE` (3, since RET-11) is the denominator the legs are
actually fused at. Consequence that has already misled one experiment design:
`_exact_leg_enabled(rrf_k)` returns False whenever `rrf_k != RRF_K_EXACT`, so **an eval arm
that varies the fusing constant through the ARGUMENT path silently drops the exact leg
entirely** — which reads as "the candidate broke identifier retrieval" when it was the
coupling. Measured 2026-08-09 (`_evidence/eval-power/s06-attempt-1/exact-leg-participation-probe.txt`):
`eval/capture_run.py --rrf-k` and `eval/rebaseline_rerank_capture.py --rrf-k` take
`exact_leg_len` 2 → 0; the environment variable **`BRAIN_RRF_K` does not** — it moves the
fusing constant with the exact leg still ON. Sweep with the env var, never the flag.

**Prior** vs **boost** — a *prior* is a post-fusion multiplicative factor **≤1.0** (the
zone-authority prior, the staleness penalty). It can only ever damp. The fusion-scale
invariant is that the fused score never exceeds the RRF ceiling, so a **boost** (>1.0) is
not a smaller version of a prior — it is a different mechanism that breaks the invariant.
Wanting a note to rank *higher* is therefore an argument for a new fusion leg, never for a
post-fusion multiplier. (This distinction is exactly the design error `/plan-harden` caught
in the 2026-07-28 retrieval plan, which specified a "bounded post-RRF multiplier".)

**Alias** — an *alternate label*: a string that denotes the same entity as the note's title
with 100% equivalence (an acronym, a spelling variant, a former name). It is NOT a synonym;
context-dependent near-meanings do not earn exact-match treatment. An alias may be owned by
more than one note (a `supersede` leaves the retired note holding its aliases), so
"the note for this alias" is a **tiebreak**, not a lookup.

**evidence** — why a hit matched (which layer fired). **create_safety** — how far an agent
may trust that the note already exists: `exists` requires an *unambiguous* match (uniquely
owned alias, exact title, exact lexical); an ambiguous match is at most `probable`. The
distinction matters because `create_safety` is the field a capture agent reads to decide
*not* to write a duplicate note.

**The fusion defect** vs **the fusion residual** — the *defect* is the RRF breadth-over-strength
failure (a note two legs found mediocrely outranking a note one leg found first). It is
**FIXED**: RET-11 (commit `d5b2c58`, 2026-08-05) lowered the fusing constant to 3, taking
golden hit@10 from 30 to 36 of 66. The *residual* is what that fix did not reach —
`cross_lingual_pt_en` at 6 of 12 rather than 12 (the stratum was called
`monolingual_pt` until PT-01 renamed it on 2026-08-09 — all 22 of its gold documents
are English prose behind Portuguese questions), and one `cross_lingual_en_es` regression.
Conflating the two is not hypothetical: on 2026-08-09 an entire 9-session plan was built to
"fix the fusion defect" because `eval/FOLLOWUPS.md` item 10 still read "(scoped, not
started)" four days after the fix shipped. Work in this area names which of the two it
targets, and cites the shipped baseline rather than the pre-fix numbers.
**The residual is no longer a fusion question.** **56 candidate arms plus the shipped
baseline (57 measured in total)**, across all three successor mechanisms, were measured on
2026-08-09; not one passed both pre-registered eligibility criteria (the
`lexical_identifier` kill floor and the +0.0200 minimum effect), so no candidate earned a
held-out test and the owner closed `eval/FOLLOWUPS.md` item 10 the same day. What remains
is **consistent with a retrieval-recall floor; root cause unconfirmed** — 7 of 10 new
`cross_lingual_en_pt` queries have an unreachable grade-3 gold document, while the same
s09 review also records duplicate families splitting the dense signal between
near-identical vectors, and join defects, as contributors. So reach for retrieval recall,
not for a fusion dial — and do not name the embedder as the cause until something
measures it.

**Held-out claim** — the act of scoring the held-out half of the pre-registered golden split.
It may happen **exactly once per split generation**, because a split consulted while
choosing among candidates is no longer an unbiased test of them. A claim is therefore a
consumable resource, not a repeatable measurement: `eval/capture_run.py`'s guard is
positional (only a fresh bare capture may claim held-out; a `--from-ranks` replay or a
rerank arm is refused outright), and a spent split can only be replaced by registering a
new one over a changed golden set. The 66-query split (`held_out_v1`) is **spent** — RET-11's
constant sweep and the zone-prior calibration both claimed it. Its successor over the
114-query set, `s05-2026-08-09-expanded114`, is **also spent as of 2026-08-10**. It was
registered on 2026-08-09 and survived one no-finalist pass — s06 measured 57 fusion arms on
the train half, found no finalist, and declined to open the seal; a ledger row reading NOT
MADE is a no-finalist branch, not a blocked measurement. The claim that spent it was
RET-05 query-variant fan-out on 2026-08-10 (+0.0380 recall@10, p = 0.2509 — a null), one
row in `_evidence/eval-power/HELDOUT-CLAIM-LEDGER.md`. **Both registered splits are now
consumed**: the next held-out read needs a new split over a changed golden set, not another
pass at these.

**Query-variant fan-out (RET-05 / the CON-01 variant contract)** — the CALLER translates
the question into each vault language the derived census lists and passes them as repeatable
`--variant` arguments; the engine pools the per-variant rankings in rank space before fusion.
It is **caller-opt-in and will not become an engine default** (owner ruling 2026-08-10,
`_decisions/anylang-s05-ship-ruling.md`), because it missed its own pre-registered held-out
bar: +0.0380 recall@10 at p = 0.2509 against +0.0890 and p < 0.05. Read that null with the
two facts beside it, or it reads as "the mechanism does nothing": on the target case
(`cross_lingual_en_pt`) the held-out stratum moved off an absolute 0.0000 → 0.2000, and
recall@20 rose +0.0980 against recall@10's +0.0380 — fan-out fills the pool and about a third
of the extra gold reaches the top 10 unaided. **The famous +0.1667 for
fan-out + `rerank_fused` is MIS-ATTRIBUTED and must not be cited as a fan-out
number** (corrected 2026-08-11, `_evidence/invariants/s10-claim-readout.md`): it compared a
RERANKED arm against a NON-reranked baseline. Re-measured it reproduces at +0.1491, of which
+0.0848 (57 %) is the reranker the vault already ships; the residual over the SHIPPED
configuration is **+0.0643** (p = 0.0284, 6 wins / 1 loss / 50 ties), **train-half only, never
confirmed** — the held-out half of `s08-2026-08-11-expanded` was never opened and the ledger's
terminal state is CLAIM NOT MADE. On that train-half evidence the owner ruled (2026-08-12,
`_decisions/invariants-s11-ship-ruling.md`) that **`rerank_fused` auto-enables on 2+ variants
and never on a single query**; kill switch `BRAIN_RERANK_FUSED_DISABLED=1`, per-call opt-out
`--no-rerank-fused`. The `--variant` fan-out itself remains caller-opt-in.
Spanish is unreachable here by census rule, not by defect (`es` at 0.65 % is below
`min_share`, so it is not a vault language and no ES variant may be invented). The
correlated-vote guard was measured **harmful** (361 demotions) and stays off.

**Gate** vs **signal** — the golden set + `eval/gate.py` non-inferiority test is the **gate**:
it blocks a ranking change. Real-traffic replay is a **signal**: it runs against a corpus
that has moved since capture, so it can report risk but must not block. A stability number
over a mutated vault cannot separate ranking drift from vault drift without a per-query
vault fingerprint.

## Version chains

**Retire** vs **supersede** — one English word, two DIFFERENT frontmatter shapes, and
choosing the wrong one is a real design error this repo has already made twice.
*Supersede* (`core.supersede`, `brain supersede`, `src/brain/core/_supersession.py:17`)
writes **both** sides of a chain: the old note gets `superseded_by` + `superseded_date` +
`is_latest_version: false`, and the successor gets `previous_version` +
`is_latest_version: true`. It requires a real successor and refuses without one.
*Retire* (`cos/_hold_undo.py:206 _retire_signed_note`) writes a plain marker —
`retired` / `retired_date` / `retired_reason`, **no supersession keys at all** — because
an undo retracts a claim and has no successor. B6 changed it to that shape precisely
because stamping `is_latest_version: false` with no successor left the vault permanently
failing `tools/validate.py:299`. So: a cleanup that keeps one note and points the copies
at it is a **supersession**, never a retirement, and `_retire_signed_note` is the wrong
primitive for it. Named here because the 2026-09-10 *One Email, One Note* plan specified
the supersede SHAPE while naming the retire FUNCTION.

**Star** vs **chain** — `supersede(old, new)` sets `new.previous_version = old` on every
call, so N copies superseded onto ONE keeper leave the keeper naming only the LAST of
them. That asymmetric shape is what `unsupersede`'s own docstring
(`_supersession.py:190`) describes as the malformed state it had to be written to repair:
*"two notes both declared `superseded_by: …-qr-qa` while `qr-qa` named only one of them
as its `previous_version`"*. `tools/validate.py` does **not** catch it — it has no
reciprocity rule, no fork rule, and no "supersession section" in its output at all; its
only supersession checks are the five in `check_bitemporal` (lines 290-310). So a bulk
dedup either chains its members oldest-to-newest, or knowingly writes stars that no
checker will flag.

## Failure surfacing

**Pull surface** — a surface the operator has to go and look at: `brain doctor`,
`brain status`. Cheap to be noisy, so it escalates at `consecutive_failures >= 2`.

**Push surface** — a surface that interrupts the owner unprompted: the brief/digest banner
and the desktop notification. Expensive to be noisy, so it escalates at `>= 3`. The two
thresholds differ **deliberately**; unifying them would either spam the owner or silence
doctor.

**Failure escalation** vs **liveness escalation** — a failure escalation counts branches
that ran and failed (`consecutive_failures`). A liveness escalation flags branches that
stopped running *at all*, keyed on `last_run` age (set only on genuine success) and on the writer-busy skip counters `consecutive_skips` and `writer_busy_since` (`src/brain/maintenance/escalation.py`). It never uses `last_attempt`, because a writer-busy skip refreshes that even when no work happened. Only the latter can detect the mode
that went unnoticed for 32 nights: when the process never runs, no handler fires, no
counter increments, and a failure count stays at zero forever.

## Deliverables shelf

**Deliverable** — a note carrying `deliverable: true`, anchoring a final output *produced
from* vault content for an audience: a deck, a memo, an analysis. It is the opposite end of
the pipe from a `source`, which is material that came *in*. The distinction is the SUBJECT
of the file, never who or what authored it — the same test ENF-06 applies to operational
artifacts. Deliverability is **orthogonal to `type:`**, and deliberately so: `type` is
single-valued and load-bearing for retrieval (`type: decision` is the decision layer,
selected by exact equality at `core/_retrieval.py:124`; `type: project` drives PARA filing),
so a produced decision document that was *retagged* `deliverable` would leave the decision
layer. It stays `type: decision` and gains a key. A new version of a deliverable is a
**supersede**, never an edit, because the shelf shows exactly the latest member of a chain
— with the standing caveat that outside `…-vN` families supersession is only ever
*proposed* (CUR-01), so "latest" on this engine means "not explicitly retired", not "the
newest of a family". The shelf reports that ambiguity rather than hiding it.

**Producing surface** — the thing that created a note, recorded on it as the flat dotted
key `provenance.produced_by`. Two exist: the **drop lane** (`vault/inbox/_deliverables/`,
optionally one level of `<project>/` beneath it — the payload ingests exactly as any
drop-zone file does and one brain-zone anchor note carrying the marker lands with it,
together or not at all) and the **kernel note-writing skills** (`promote`,
`save-conversation`, `kb-curator`). The stamp is unconditional and the marker is a
judgment, which is the point of keeping them separate: *produced but unmarked* — stamped,
no `deliverable: true` — is exactly the set an adoption metric needs, and it is
unknowable if the two are one field. The drop lane also declares its own
**classification**, read from a `.classification` file in the drop folder (most specific
wins) and applied to the raw source and the anchor before the tier guard runs, defaulting
to **MNPI**: the drop zone otherwise declares `Internal` for every ingest and the guard
only ever RAISES against an existing higher-tier twin, so a unique synthesis would enter
at `Internal` however sensitive it is — and the raw source is independently retrievable,
so a high anchor over a low source protects nothing.

**Shelf** — the generated, human-facing folder of latest-version-only COPIES, grouped by
project. It lives **outside `vault/`** and is bound to one vault (default
`<vault>/../brain-deliverables`, override `$BRAIN_DELIVERABLES_DIR`); that placement is
load-bearing, not cosmetic: `scan_vault`
(`notes.py:217`) is the only whole-vault walker, so a shelf outside the tree is excluded
from retrieval **structurally** — no indexing rule is weakened, and walkers not yet written
inherit the exclusion for free. It is INT-03's placement principle: every `.md` under
`vault/` is validated or excluded by an anchored top-level rule, never a third state, which
is why the COS stores (approved queue, attachment anchors, `cos-corpus`) live under the
index dir rather than earning another exclusion inside the tree.
Inside `vault/` the copies would additionally be tarred by `backup.py`, carried by
`brain project`, collide with the path-keyed audit chain, and — being byte-identical to
their own notes — feed `auto_dedup_tier1`, which could retire the real note against its
convenience copy. See [ADR 0010](docs/adr/0010-deliverables-shelf-outside-the-vault.md).

**Ledger-owned path** vs **unknown file** vs **diverged copy** — three states a file on
the shelf can be in, and the fold treats them differently. *Ledger-owned* means the
**host-private ledger** records that path with the sha256 the fold wrote; only these may be
moved aside, and only when their note is superseded or gone. The in-shelf
`shelf-manifest.json` is a published *advisory view* of that ledger and is never read back
for authority — it sits in a folder the owner can write to, so anything able to edit it
could otherwise nominate a hand-dropped file for removal. And the fold never deletes: a
displaced copy moves to `_previous/<run-id>/`. *Unknown* means the fold never
wrote it (the owner dropped it there, or a cloud-sync agent produced a conflict copy) — it
is never touched, only reported. *Diverged* means ledger-owned but the on-disk sha256 no
longer matches: someone edited the copy. A diverged file is treated like an unknown one —
never moved, always reported — which is the whole reason the ledger records a hash. A
fold that writes a hash it never reads has recorded nothing.

## Capture provenance & ingestion learning

**`provenance.*` keys** — flat dotted frontmatter keys, written and read as literal
strings (`provenance.trust` at `capture.py:72`, `core.py:61`, `maintenance.py:1736`).
There is **no `provenance:` mapping**: nesting these keys breaks the drain's
untrusted-input detection (it looks up the literal dotted string) and the validator's
allowlist. New provenance facts (sender, sent date, conversation id, subject) are added
as **sibling flat dotted keys**, never as a nested block. This distinction caused a real
plan-design error on 2026-07-30 (a session premised on "extend the mapping").

**Draft drain** — the hourly host job (`draft_drain.py`, run by `brain maintain`) that reads
the drafts an untrusted leg (the Cowork VM, the weekly synthesis) left in
`.brain/capture-inbox/` and signs and files them through the audited write path. A draft it
refuses STAYS in the inbox and is refused again every hour; the stuck-draft alert reports
it after 48 h. _Avoid_: *capture sync*, *draft import*.

**Symlinked note** — a `.md` path in the vault that is a symbolic link, or that sits under a
linked directory. "Copies, never symlinks" is the rule for the deliverables SHELF only
(AGENTS.md); a note may be a link. What a reader must refuse is a note whose OPENED file is not
regular, lies outside the vault, or lies in an excluded tree (`.brain/`, `inbox/`, `overlay/`,
`cos-ops/`, `raw/originals/`). Decide that on the real path of the open descriptor, never by
resolving the name first, because the VM can swap a link or a parent directory in between.

**Pattern vs category** — two independent graduation keys in the auto-capture gate.
*Pattern* is the existing opaque per-extraction-pattern string (`pattern_stats`,
`autocap-config.json` `patterns`); *category* is the owner-facing ingest taxonomy label
from `overlay/cos/ingest.md`. The never-graduate sentinel set `_UNPATTERNED`
(`cos.py:1461`) contains the string `"unclassified"` — an unknown/missing value on
either key must map to **that existing sentinel**, not a new spelling ("uncategorized"
is graduable, which is the bug).

## COS run evidence

**Candidate** vs **ingest-relevant** vs **withheld** — three different questions on one
thread, answered by three different pieces of code, and conflating them is how the 2026-09-13
Inbox jam happened. A *candidate* is the staging pass's substance answer (`disposition ==
candidate`: a decision, commitment, position or number with a span). *Ingest-relevant* is the
judge's derived `ingest.relevant` field (`tools/cos_judge_ingest.py ingest_field`), the ONE
predicate the bridge uses to offer a thread; since the owner ruling of 2026-09-13 a real
document attachment also makes a thread relevant. *Withheld* is the archive gate's verdict
(`cos.attachment_lane_pending`): the thread names a file that is not joined, declined or
withdrawn. Only an offered thread gets a manifest line, and only a manifest line makes the
fetch lane ask Outlook for a file, so a thread that is withheld but not relevant is held for a
file nobody will fetch.

**Ledger** vs **counter** — a *ledger* is the per-row append-only record of what the run
did (`_cos_verdict_ledger_*.jsonl`, `_cos_ingestion_ledger_*.jsonl`,
`_chip_reeval_*.jsonl`); a *counter* is the aggregate written to the metrics row. They are
**independent writers and either one can lie about the other**: run 64 rebuilt run 63's
ledger while its counter stayed truthful, and a pre-flight metrics row once reported six
empty nights while 181 real archives went unledgered. A diagnosis is only sound once the
two are **joined** — a count agreeing with itself proves nothing.

**Body budget** vs **body cap** — two different limits, and neither bounds the other.
`BODY_BUDGET_CHARS` (`tools/cos_driver_transport.py:32`, today 4000) is the **characters
kept per message body**, clipped client-side in `cos_driver_page.js getItemOnce`.
`COS_BODY_CAP` (`tools/cos_nightly.sh:137`, today 200) is the **number of bodies opened
per night**. Raising the budget therefore multiplies the judge's total input with nothing
capping it — 200 bodies at 32,000 characters is 6.4 M characters against today's 800 K.
Commit `3d18ddf8` ("the body-cap DEFAULT was 20") moved the COUNT, not a character
budget. There is also a THIRD copy of the number: `BODY_BUDGET = "4000 extracted
characters"` on the next line, a display string that
`tools/cos_driver_ledger_row.py:76` writes into the ledger row — change the int alone and
the ledger keeps claiming the old budget.

**Verdict ledger** vs **ingestion ledger** — the *verdict* ledger is one row per
classified thread (`act` / `read` / `noise` + priority); the *ingestion* ledger is one row
per thread that Phase 1.6 actually processed. The verdict ledger is therefore the
**denominator** and the ingestion ledger the **numerator** — E29's whole content is that
the second covers the in-scope subset of the first (`act`, plus `read` at P0/P1). Reading
either alone cannot see a silent shortfall, which is the failure E29 exists for.

**Producer self-report** vs **host control** — the 30 E-checks are written by the model
running the nightly and are *self-reported*; `cos_runverify.check_self_eval` binds only
that a result line exists for **every id in the frozen bundle's set** (the set, never the
count). Seven checks have some clause re-executed host-side and **E28 alone is fully
re-derived**. So "E<n> PASS" in a run report is a claim, and "scored from the artifacts"
means re-deriving it from the ledger files — never from the report's own PASS line.
`docs/cos-instrument-inventory.md` §7 is the authority on which is which.

**Vacuous pass** — a conditional check that reports PASS because its precondition never
fired (no rows, no actions, nothing in scope). The doctrine repeatedly had to add an
explicit non-vacuity floor for exactly this (E22(a2), E26's non-zero evaluated count,
E29's run-obligation). **A check scored on a run that did nothing is evidence of nothing**
— any acceptance criterion naming an E-check must also name the denominator that makes it
non-vacuous.

**Hold** vs **chip** — a *hold* is a label parked on a conversation (`Held · uncertain`
being the generic one); a *chip* is the tracked commitment the re-evaluation phase
disposes. Chip re-evaluation is the **only** mechanism that removes a hold, so "drain the
holds" and "re-evaluate the chips" are the same operation named from two ends.

**Lane** vs **toolset** — a *lane* is the mutation TRANSPORT the run elected (`rest` |
`native-ui` | `none`); a *toolset* is the browser SURFACE that proved it (`iab` |
`chrome-plugin`). They are recorded as two separate metrics fields (`mutation_lane`,
`mutation_toolset`) because **a lane is only available on some toolsets**: doctrine v5.13
records two shadow lanes UNRUNNABLE for six days because their screens were specified
"REST-shaped" on a surface that "exposes no in-page REST at all", and v5.7 records that
Codex's unattended browser "cannot capture bearers or execute in-page fetch". So "the REST
lane works" is never a complete claim — it is only true *of a named toolset*, and a design
that names a lane without naming its toolset has not said whether it can run unattended.

**Undo canary** vs **unread canary** — same word, unrelated concepts, and they appear in
the same session. The *undo* canary (`cos-ops/_cos_undo_canary.json`) is the periodic drill
proving a mutation can be reversed; E17 gates auto-archive on one that is **lane-matched**,
≤30 days old, and carries **per-step receipts** — "a written file is not a run drill". An
*unread* canary is an ad-hoc read-only probe: one unread message named at run start,
never touched, re-checked at the end to prove the run did not change read state. Qualify
the word every time; an unqualified "the canary passed" is ambiguous about which guarantee
was actually established.

**Outcome contract** vs **host validator** — two separate verdicts on one run. The
*outcome contract* (`tools/cos_contract.py`) is the deterministic pass/fail computed from
the run's own three inputs; the *host validator* (`brain.cos_runverify`, INS-01) scores
the run `VALID`, `VALID_DEGRADED`, `INVALID` or `INCONCLUSIVE` (`RUN_VERDICTS` in `src/brain/cos/_constants.py`) from host-derived stamps. Only `VALID` and `VALID_DEGRADED` permit a claim (`CLAIMABLE_VERDICTS`); a run with no recorded verdict reads `INCONCLUSIVE`. A run needs **both** — the
contract can pass on a run the validator cannot vouch for at all.
When a run is re-validated, the newest verdict is the one of record and the older ones go to its `earlier` list (newest 20, each with the engine that wrote it; `record_run_validity` in `src/brain/cos/_runs.py`).

**Mark** vs **rule** — the two things the owner's morning sheet produces, and they are
different kinds of record. A *mark* is one owner correction on one thread (this archive was
wrong; this label should be X; this draft is too long): it is evidence about a specific
past judgment, it never expires and it is never deduplicated. A *rule* is a general sentence
the owner endorses (`"once ingested and with no draft, archive it"`): it is injected into
the judge's prompt, it expires, and marking the same rule twice yields **one** rule with two
confirmations. `docs/cos-feedback-record.md` freezes this as the record's two row kinds, and
the split is load-bearing in both directions — a mark deduplicated would silently turn one
human act into two confirmations, and a rule with no expiry would go on shaping the judge's
verdicts long after the owner stopped meaning it. An *unset* control is neither: absence of a mark is
not agreement, and only an explicit mark is ever filed.

**Lane**, the third sense — CONTEXT.md defines *lane* as the mutation transport paired with a
toolset (above), and `docs/` also uses it for a pipeline stage (the read lane, the bridge lane,
the file lane). A path a file travels on the owner's own Mac — his Downloads folder — is
**not** a lane in either sense, and calling it one imports an unattended-execution guarantee it
does not carry. Say "the Downloads path" and name who writes it.

## Morning sheet conversation

Added 2026-09-18 (plan `the-sheet-talks-back-2026-09-18`), because one of these words caused a
design error before any code existed.

**Listener** — the small always-on program on the owner's Mac that answers only requests from
that Mac. It serves the morning sheet, files the marks, carries the conversation, runs the gate
and performs the merge. It is fixed host code, never a model.

**Session clone** — the headless session's own full copy of the repository, inside the one
folder it may write. _Avoid_: *session worktree*. A git worktree keeps its index under the main
checkout's `.git/worktrees/` and runs the main checkout's hooks, so a session denied writes to
the main checkout could never commit from one, and allowing that folder reopens the hooks. The
first draft of the plan said "worktree" and was wrong for exactly this reason.

**Gate checkout** — a clone the session can never write to, created fresh for each gate run and
deleted once its result is stored, where the listener tests the merge result of one fetched
commit. The rules that judge it (checkers, baselines, linter settings) come from master, never
from the candidate. The test suite is code the model wrote, so a gate run sits
inside the write boundary too.

**Review repository** — the listener's own bare copy of master, outside every folder a sandbox
may write. It imports a candidate commit from a verified bundle and computes the merge result and
the diff the owner reads (`git merge-tree --write-tree`, which touches no working tree). The main
checkout fetches a candidate only from here, never from a session clone or a gate checkout.

**Write boundary** — the macOS process sandbox around the whole session and around every gate
run: writes refused everywhere except one named folder, reads of the vault and the keys refused.
It is an operating-system control. A working directory, a branch, a git worktree and Claude
Code's own sandbox settings were each probed on 2026-09-18 and none of them is one.

## Key custody

**Key file** — the owner-only file that holds a key under the app-data folder
(`<_app_data_base()>/keys/`: `audit-signing-key.pem` for the signing key,
`encryption-key.b64` for the encryption key). ADR-0017.

**OS key store** — the macOS Keychain or the Windows Credential Manager. A legacy
source only: Brainiac reads it once to import a key and never writes to it.

**Legacy import** — the one-time copy of a key from the OS key store into the key
file. After it, a key the store created or imported is used only as re-read from the file;
in unmanaged mode an env value or key command still comes first (A1).

**Managed mode** — an install where only the key file can provide a key
(`$BRAIN_MANAGED=1`); env and command sources are ignored.

## Today and Action folders

Added 2026-11-22 (plan `today-from-action-2026-11-22`), because the first Today build took
its threads from the Inbox, and the owner corrected that.

**Action folder** — the owner's own to-do folder in Outlook: threads he must act on. The night
learns its id only from a move he made himself. _Avoid_: *backlog*, *queue*.

**Today folder** — at most 5 threads from the Action folder that the owner deals with first.
It is a prioritization of the Action folder, never of the Inbox.

**Pick** — a thread a run (the night or a daytime refresh) moved from Action into Today. A
thread the owner put in Today himself is not a pick, and no run moves it.

**Route** — one of the four folder moves the mutation lane accepts for these folders:
*park* (Inbox to Action), *in* (Action to Today), *back* (Today to Action), *done* (Today to
Archive). Every undo row names its route, so the undo returns the thread to its source. _Avoid_:
*hold* for a park move: a hold is a label on a conversation, not a move.

**Rest** — the 7 days in which a pick that left Today by any way except *done* cannot be picked
again.

**Owner action** — a folder change or a reply that the owner made, read from the difference
between two runs' folder records. A move that any run or undo made is never an owner action.

## Public product

**COS** — the Chief of Staff: the private email assistant (nightly mailbox run, drafts, morning
sheet, read-back, email bridge into the vault). _Avoid_: *email integration*, *mail features* —
the owner ruled on 2026-09-22 that ALL mail code is COS, so there is no mail feature outside it.

**Second brain** — everything that is not COS: capture, ingest of dropped files, index, retrieval,
folds, doctor. It is the only product the public release carries.

**Public export** — the tree `tools/export_cleanroom.py` produces for a release; the public GitHub
repo and the PyPI `brainiac-cli` package are built from it. _Avoid_: *public repo* when you mean
the export — the repo is one consumer of it, and the export is where the COS is left out.

**COS guard** — the one check core code uses to ask whether the COS is installed. It must see a
real module file, never a leftover empty `brain/cos/` folder that Python reads as a namespace
package after a pip upgrade.

**Synthesis outcome** — the one word the weekly synthesis run records, one of `SYNTHESIS_OUTCOMES` in `src/brain/maintenance/watchdog.py`: `ok`, `session-failed`, `notes-unsigned`, `engine-missing`, `publish-deferred`, `publish-failed`, `writer-busy-skip`. `publish-deferred` is **not a failure**: the writer lock was busy at publish and the hourly sync publishes later. See **Writer-busy skip**.

**Mailbox change subsets** — three named subsets of the mutation states in `tools/cos_mutate_policy.py`. `PROVEN_STATES` (`reconciled`, `confirmed`): the server answered or a re-read found the effect. `MAYBE_APPLIED_STATES` (`sent`, `confirmed`, `reconciled`, `unknown`): the request may have reached the mailbox. `KNOWN_RESULT_STATES` (`reconciled`, `aborted-not-applied`): finished with a known result. `verification-failed` is in `STATES` but no writer in the code sets it. `unknown` covers a lost response whose re-read was inconclusive, and a draft row the resume policy declines to re-check.

**Exit code table** — the one table from a night's exit code to its meaning and stop word is `NIGHT_EXITS` in `tests/test_cos_nightly_exit_table.py`; it fails when `tools/cos_nightly.sh` and the table disagree.
