# Ingestion — `brain ingest` and `brain ingest-transcript`

Design of record: `docs/adr/0003-parity-architecture.md` Ruling 1 (placement,
trust split, cadence). This doc is the user-facing contract: what goes in,
what comes out, and the bounds each handler enforces. Both verbs are
**host-broker only** — refused on the Cowork VM leg before any filesystem
side effect (AGENTS.md §6).

## `brain ingest` — the drop-zone pipeline (ING-01/02/03)

Drop a file into `<vault>/inbox/` and run `brain ingest` (or just
`brain sync`, which drains the drop zone on every host run). Each file is
claimed, dispatched by extension to a handler, and — on success — the
extracted Markdown is committed through the audited `write_note` path while
the untouched original is archived immutably under
`raw/originals/<date>-<slug>/`. A handler that can't make sense of a file
returns a quarantine reason instead of raising; nothing is ever silently
dropped — check `inbox/_quarantine/<reason>/` (a deliverable: `inbox/_held/<level>/<project>/`,
and drop it again into `inbox/_deliverables/<project>/`) and the `quarantined` list in
the JSON report.

### Handlers

| Extension(s) | Handler | Notes |
|---|---|---|
| `.pdf` | pypdf | text extraction; encrypted/no-text-layer PDFs quarantine |
| `.docx` | python-docx | paragraphs + Markdown tables; an encrypted file quarantines as `office_encrypted` |
| `.pptx` | python-pptx | slide text; an encrypted file quarantines as `office_encrypted` |
| `.xlsx` | openpyxl | one Markdown table per sheet; cached formula values preferred; an encrypted file quarantines as `office_encrypted` |
| `.txt` `.md` `.markdown` `.csv` | stdlib | pass-through |
| `.png` `.jpg` `.jpeg` `.webp` `.gif` `.bmp` `.tiff` | Pillow (+ optional pytesseract) | metadata always; OCR text ONLY when a local `pytesseract` + tesseract binary are both present — **never cloud OCR**, no cloud code path exists in this kernel at all. Missing OCR degrades to a metadata-only note, never a quarantine. |
| `.eml` | stdlib `email` | headers + body (`text/plain`, falling back to a stripped `text/html`) + an attachment manifest. Each attachment **re-enters this same dispatcher** as its own ingest candidate (bounded — see Recursion below). |
| `.html` `.htm` | stdlib `html.parser` (+ optional `lxml` fast path) | readable-text conversion; `<title>` becomes the note's `# ` heading when present |
| `.zip` | stdlib `zipfile` | bounded, Zip-Slip-hardened member expansion (below); each member **re-enters this same dispatcher** |

Any other extension quarantines with reason `no_handler_for_extension`.

**On Python 3.10, pictures and PowerPoint files are refused.** The newest image
library for Python 3.10 (Pillow 12) has known security faults. These files
quarantine as `python_too_old_for_images`, and a scanned PDF is not read. Reinstall
Brainiac with Python 3.11 or later, then move the files back to `inbox/`.

**An encrypted Office file is not a broken one (2026-09-27).** A password- or
rights-protected `.docx`/`.pptx`/`.xlsx` is an OLE container holding an
`EncryptedPackage` stream, not a zip, so no handler can read it. It quarantines
as `office_encrypted` with a `.reason.txt` that says so, and nothing retries
it. Save an unlocked copy into `inbox/` if its text belongs in the vault.

`brain ingest --dry-run --json` (or the drop-zone `capability_report()`)
shows which handlers are currently available given installed dependencies.

### Extraction-quality gate

Every handler routes its Markdown through the same density gate
(`handlers.base.density_gate`, ≥40 non-heading, non-fence characters by
default) before it is ever signed — a scanned PDF with no text layer, an
empty HTML page, or a docx with one word all quarantine as
`empty_or_low_text_density` rather than polluting the corpus with
near-nothing. A `.zip`'s own "archive contents" listing uses a lower
threshold (a listing's job is enumerating members, not prose density) —
still routed through the same shared gate function, just tuned to that
content's shape.

**OPEN (2026-08-10): the density gate does not protect DDP-01's nightly
auto-dedup.** Measured by `_plans/anylang-query-variants-2026-08-09` s02 on the
reference deployment: **8 of the vault's 21 sha256-identical body families are
122–125 byte `[no text detected]` stubs over DIFFERENT images** — one family has
9 members, another merges a deck's part 1 with its part 2 — and **all eight are
already supersession-linked**, so the nightly deduplicated them. Empty extraction
makes unrelated documents byte-identical, and DDP-01's boilerplate guard keys on
id patterns (`daily-*`, transcripts) so it cannot see an OCR stub. A body-length
floor there would fix it — the same guard the ranking-time family collapse
adopted for exactly this reason (`$BRAIN_FAMILY_MIN_BODY`, default 1024 bytes;
every genuine duplicate on that vault is ≥ 6.3 KB, so the floor sits in a wide
empty gap). Not yet fixed; no ruling.

### Concealed-instruction scan (M-3) — the switch and the four states

Every handler that can see styling searches the document for text hidden from
a human reader but still readable by a model: white-on-white, sub-2pt, parked
off the page, Word's `w:vanish`, `display:none`/`visibility:hidden`, and PDF
text render modes 3 and 7. Hidden text is only QUARANTINED when the revealed
text is also injection-shaped; hidden-and-harmless is recorded and ingested.

**The kill switch — `BRAIN_CONCEALMENT_SCAN`.** This is what to reach for when
the scan is quarantining documents it should not, and it needs no code change
and no release:

```bash
BRAIN_CONCEALMENT_SCAN=off brain ingest        # one run
export BRAIN_CONCEALMENT_SCAN=off              # this shell, until unset
```

`off`, `0`, `false` and `no` all disable it; anything else (including unset)
leaves it on. It turns off DETECTION only — the ordinary injection scan of the
extracted Markdown keeps running, so a document that names an attack in plain
sight is still recorded. Notes ingested while it is off are stamped `off`, so
they are findable afterwards and are never mistaken for scanned-clean ones.
Turn it back on by unsetting it; nothing is re-scanned automatically, and
there is no backfill.

**The seven states.** Every ingested note carries
`injection_assessment.concealment_scan` in its frontmatter:

| State | What it means | What to do |
|---|---|---|
| `full` | Every text this note admitted was searched, occurrence by occurrence, by the walker the source declares. `hidden: 0` beside it really does mean "we looked and found nothing". | Nothing. |
| `incomplete` | The walk ran and something inside it failed — a malformed style declaration, an unreadable shape, a page whose operand visitor raised. Some hiding may be unseen. The warning on the record names how many elements were skipped. | Re-ingest the source if it matters; the file is unchanged on disk. |
| `off` | The kill switch was set when this note was ingested. Nothing was searched. | Re-ingest with the switch unset once the over-fire that caused it is fixed. |
| `unknown` | The lane passed no coverage ledger at all, so there is nothing to say — `xlsx`, `text`, `image`, `zip`. **`hidden: 0` on such a note is not evidence of anything.** | Treat the note as unscanned. |
| `uncovered` | The note carries text from a source no walker reads: OCR of a slide picture or a scanned PDF page, a `text/plain` mail body. A known, enumerated population, not a fault. | Treat that text as unscanned. `security/concealment_gate.py`'s `UNCOVERED_SOURCES` names every one. |
| `uninspected` | **A REGRESSION.** A source that IS covered admitted text its declared walker never reported reading — or the sink was fed by the wrong half of the handler. A covered lane failed. | Find them with `grep -rl 'concealment_scan: uninspected' <vault>/vault/` and fix the walk. |
| `unaccounted` | **A REGRESSION.** Text reached the note's body without passing through the coverage ledger at all, so no claim about what was searched covers it. | Same: `grep -rl 'concealment_scan: unaccounted' <vault>/vault/`. |

The last three were one `unknown` bucket until 2026-09-04. One bucket with
three causes could not tell a known population (`uncovered`, which is most of
the corpus and never changes) from a lane that broke this week, so the
regression was permanently hidden inside the population — which is why only
`uninspected` and `unaccounted` are in `REGRESSION_BUCKETS`.

A fault state is the DEFAULT for anything the code cannot positively account
for, including a text source added later that nobody wrote a walker for. That
is deliberate: four review rounds in a row found `full` claimed over text
nothing had searched, so `full` is now earned rather than assumed.

**Reading the states across a whole vault:**

```bash
brain integrity --injection
#   concealment-scan coverage: full=812, off=0, incomplete=3, uncovered=91,
#     uninspected=0, unaccounted=0, unknown=0, absent=4104, unstamped=0
```

`absent` is a resting number — notes written before the key existed, and notes
that never came through an ingest handler. `unstamped` is not: it counts notes
that WERE assessed and carry no coverage key anyway, which only a pipeline
regression produces, and a non-zero count prints its own `REGRESSION:` line —
as do `uninspected` and `unaccounted`, each naming the `grep` that lists them.

### ZIP bounds (Zip-Slip-hardened, bomb-guarded)

- **Zip-Slip:** every member's path is checked BEFORE any decompression —
  absolute paths, `..` traversal, a Windows-drive-rooted name, and
  symlink/hardlink/non-regular members all quarantine the **whole archive**
  (`zip_unsafe_member`), never just the offending entry. A member's name
  never becomes a filesystem path directly: only a sanitized basename feeds
  a wholly synthetic, generated temp filename.
- **Bomb guard, before AND during decompression:** each member's *declared*
  uncompressed size (from the central directory) is checked against a
  per-member cap and a running total-declared-size cap BEFORE any member is
  opened; each member is then decompressed in bounded chunks, counting REAL
  output bytes as they arrive, so a member whose actual output would exceed
  the cap is aborted mid-stream rather than ever being fully materialized.
- **Caps:** ≤500 members, ≤200 MB per member, ≤500 MB declared total per
  archive (`src/brain/ingest/handlers/zip.py`).

### Recursion (zip members / eml attachments re-entering the dispatcher)

A zip member or an eml attachment is handed back to the SAME dispatcher as
its own ingest candidate — a PDF attachment gets its own `raw/` source, an
unrecognised one quarantines on its own without aborting its siblings or the
container's already-completed promotion. A member of a deliverable's archive is
a deliverable too: it gets its own anchor note, with the tier and project of the
archive. A member that the vault already holds is
filed as a duplicate and gets no anchor, so the project's shelf does not list it. A member whose import is interrupted
is held in `inbox/_held/`, not retried. Bounded on two axes:

- **Depth** (`MAX_NESTED_DEPTH = 3`): a zip-in-zip-in-zip (or an eml whose
  attachment is itself a zip) stops re-entering after 3 levels; items beyond
  that report `nested_depth_exceeded`.
- **A shared budget per top-level candidate** (`≤500 MB` / `≤1000 items`,
  summed across the WHOLE recursion tree, not just one level) — defends
  against a "zip bomb via nesting" pattern that each handler's own
  single-level caps alone wouldn't catch (N archives each individually
  under-cap, nested, would otherwise multiply past any single-level limit).

A duplicate top-level archive (identical bytes to something already
ingested) is never re-expanded — its members were already processed the
first time, by construction of the content-hash dedup manifest.

### Ingesting a mail thread the porter cannot read (2026-09-12)

Some Inbox threads never reach the vault through the COS night, and the
morning sheet names them under **Threads the porter cannot read**. Three causes
(`cos.sheet_threads.BODY_NEVER_READABLE`), and only the third was ever fixable:
an encrypted `message.rpmsg` that only the owner's own credentials decrypt, a
server that answers the request and hands back no item at all, and — until
2026-09-12 — a meeting invitation whose substance lives in calendar fields
rather than in a body. Full measurement:
`docs/cos-feedback-record.md` §12.

For the first two the drop zone IS the path, and it needs nothing new:

1. In Outlook, drag the mail to Finder — that writes a `.eml`. (For a
   rights-protected message, open it and print to PDF instead: the `.eml`
   carries only the encrypted attachment.)
2. Move the file into `<vault>/inbox/`.
3. Wait. `brain maintain` runs hourly and drains the drop zone; `brain ingest`
   does it immediately.

**Verified end to end on 2026-09-12** against a throwaway vault, with a `.eml`
carrying ordinary headers: the note was signed into `raw/`, the original
archived under `raw/originals/<date>-<slug>/`, `provenance.sender`,
`provenance.sent` and `provenance.subject` were read from the headers,
the note classified `MNPI`, the injection scan recorded `clean`, and the text
came back from `brain grep` after an index build. No step needed a flag.

## `brain ingest-transcript` — transcript provenance (ING-04)

Meeting transcripts are produced externally (the transcriber MCP/CLI — never
in-kernel) and are already Markdown, so there is no extraction step: the
transcript file's own text becomes the note body. The one thing the generic
drop-zone pipeline above cannot express is real-world provenance — its
`origin` always points at an archived COPY of whatever file was dropped,
never at the real-world recording the content came from. This verb fills
exactly that gap:

```bash
brain --vault "$BRAIN_VAULT" ingest-transcript /path/to/transcript.md \
  --origin "/path/to/the/recording.m4a"          # or --origin verbal
```

- **`--origin`** (required): a source audio/video file path, or the literal
  string `verbal` for a no-recording capture. Free text, but every string
  value written to frontmatter — including this one — is control-char
  stripped in the ONE shared frontmatter-builder before it's ever signed, so
  a hostile/careless value can't forge a new YAML key.
- **`--language`** (optional): an ISO 639-1 code. If omitted, detected from
  the filename ONLY when a recognised code (`en`/`pt`/`es`/`fr`/`de`/`it`/`nl`)
  appears as its own segment (e.g. `standup_2026-07-05_en.md` -> `en`) —
  never guessed from the transcript's prose; a wrong guess is worse than an
  absent field.
- **`--document-date`** (optional, `YYYY-MM-DD`): the ADR-0003 Ruling 2
  `document_date` bitemporal key, for when the meeting/recording happened if
  it differs from the ingest date.
- **`--classification`** (optional, default `Internal`).

Same underlying machinery as the drop-zone (create-exclusive original
archival, the shared density gate, the SAME content-hash dedup manifest —
one dedup universe across both ingest surfaces) minus the drop-zone
claim/quarantine dance, since there's no `inbox/` involved: a bad input
returns `{"ok": false, "reason": ...}` rather than raising or leaving
anything half-written. A transcript that hides an instruction from a reader is
such an input: the verb refuses it with the reason `concealed_instruction`, and
the source file stays where it is.

## Egress

Both verbs' JSON reports carry real note ids + classifications for freshly
promoted content, so they join the content-returning surface: `brain.cli`
routes `processed`/`duplicates` (and `ingest-transcript`'s single-result
equivalent) through the same deny-by-default classification gate as
`curate`/`integrity`, before stdout — never raw (ADR-0003 Ruling 8).

## Host ingest receipts (`brain ingest --receipt`, RECEIPT-01)

Every authorized file entering the host importer — through immediate delivery
(`brain ingest --file <path>`) or scheduled workspace sweep (`sweep_workspace`
-> `inbox/`) — receives a **private opaque host receipt** (`rcpt_<token>`)
persisted off the VM-visible mount under host app-data (`ingest-receipts/`,
mode `0700` dir / `0600` store file).

### Principal binding and lookup privacy

- Each receipt is bound to `(vault, principal, destination, operation)`, where
  `principal` is the canonical local caller-context tuple
  `(os_uid, role, max_tier, client_scope)`.
- Every lookup (`brain ingest --receipt <id> --json`) rechecks caller identity,
  vault, expiry, and the note's live classification against `max_tier`.
- When caller identity is unavailable, or when another caller queries a hidden
  receipt, lookup returns the exact same `{"found": false, "receipt_id": ...}`
  payload (exit `1`) as a missing receipt.
- Distinct local processes with the same `(os_uid, role, max_tier, client_scope)`
  against the same vault see the same persisted receipt across restarts and
  update forwarding.

### Tracked states

| State | Meaning |
|---|---|
| `received` | Stable copy accepted and receipt persisted on host before acknowledgment. |
| `processing` | Claimed by the host importer, or signed to `raw/` while awaiting index visibility (`stage: written_pending_index`). |
| `indexed` | Reported **only** after an authorized index read confirms the note's content is retrievable. |
| `duplicate` | Identical content hash already ingested (`note_id` points to the existing source). |
| `quarantined` | Refused or failed extraction; preserves extraction `warnings` and specific `recovery_instructions`. |
| `awaiting_review` | Held for owner review (for example, an unresolved duplicate tier conflict). |
| `skipped` | Intentionally bypassed (operational artifact, depth limit, systemic outage). |
| `failed` | Refused by transfer/batch limits, unreadable regular file, or repeated processing failure. |

Nested container members (`.zip`, `.eml`) receive their own child receipts
linked via `parent_receipt_id` / `child_receipt_ids`, so parent and child
outcomes stay independent.

### Transfer limits, crash reconciliation, and retention

- **Limits before and during transfer:** the host enforces the smaller of the
  configured and provider limits on every axis: single-file size (default 200
  MiB, `$BRAIN_INGEST_MAX_BYTES`), decompressed size (default 500 MiB,
  `$BRAIN_INGEST_MAX_DECOMPRESSED_BYTES`), batch item count (default 100,
  `$BRAIN_INGEST_MAX_BATCH_ITEMS`), and batch total bytes (default 500 MiB,
  `$BRAIN_INGEST_MAX_BATCH_BYTES`).
- **Crash reconciliation and retries:** `brain ingest --reconcile-receipts` (and
  each `brain ingest` drain) reconciles interrupted `received`/`processing`
  receipts against the verified Ed25519 audit chain and archived original
  digests. Retrying the same `(vault, principal, destination, sha256)` reuses
  one receipt and one outcome without duplicating originals.
- **Retention:** `brain ingest --expire-receipts` and the maintenance
  `retention_fold` expire temporary staging files older than
  `$BRAIN_RECEIPT_TEMP_RETENTION_HOURS` (default `24`) and terminal private
  receipts older than `$BRAIN_RECEIPT_RETENTION_DAYS` (default `30`). Original
  sources under `raw/originals/`, `raw/` notes, and `audit_chain.jsonl` are
  never deleted.

## Explicit local intake (`brain ingest --intake-dir`, LOCAL-01)

A person can import **one selected copy** from an authorized local workspace or
another connector's download folder (for example, `connector-downloads`) without
exposing adjacent files or monitoring working directories.

- **Dedicated off-vault folder:** pass `--intake-dir <dir>` (or set
  `$BRAIN_LOCAL_INTAKE_DIR`). The intake folder must sit **outside the vault**
  and is refused if it is a symlink, `~/Downloads`, `connector-downloads`, a
  chat cache (`~/.claude`, `~/.codex`, `~/.cursor`, `~/Library/Caches`,
  `~/Library/Application Support/Claude`), home, or root.
- **Explicit copy and atomic publish:** `brain ingest --submit <file> --intake-dir <dir> --allowed-root <workspace> [--sync] [--write-ack] --json`
  copies only the selected completed regular file through an exclusive temporary
  file (`0600`, `O_CREAT|O_EXCL|O_NOFOLLOW`), verifies file identity
  `(st_dev, st_ino, st_size, st_mtime_ns)` before and after streaming, publishes
  atomically without clobbering collisions, and leaves the original and all
  adjacent files untouched. Traversal, symlinks, hardlinks, special files,
  partial transfers (`.part`, `.crdownload`, `.tmp`, dotfiles, or files modified
  mid-copy), and collisions are rejected.
- **Host-only ingest, authorized VM staging only:** `brain ingest` remains
  host-only on `--role vm` (exit `4`). Only `--stage-only --submit <file> --intake-dir <dir> --allowed-root <workspace>`
  is permitted on `--role vm`, and only when `<dir>` is listed in
  `$BRAIN_AUTHORIZED_VM_INTAKE_DIRS`; it never opens the index, signs, or writes
  to the vault.
- **Project deliverables & original email:** pass `--project <name>` to route a
  generated document through `inbox/_deliverables/<project>/` so it receives a
  project anchor (`deliverable: true`). Original `.eml` files are ingested when
  approved (pass `--no-approve-original-email` to refuse unapproved `.eml`
  drops).
- **Transformed copies & origin trust:** the receipt always preserves the
  SHA-256 of the **actual copied bytes**. Pass `--transformation <label>` and
  `--original-sha256 <sha>` to record a converted or locally exported copy;
  passing `--expected-sha256` rejects any mismatch so a transformed copy cannot
  claim the original digest. Verified origin (`provenance.verified`) is never
  inferred from a folder path.
- **Private receipt & manual fallback:** receipts are returned directly to the
  host caller and optionally mirrored as owner-scoped acknowledgments in
  `<intake-dir>/.brain-acks/<receipt_id>.ack.json` (`0700` dir / `0600` file)
  when `--write-ack` is set. If a client cannot write to `<intake-dir>`, the
  error includes manual-copy instructions; the host claims any completed regular
  file copied there manually.
- **Native file transfer equivalence (TRANSFER-01):** Isolated connector tests
  (`tests/test_mcp_file_transfers.py`, `tests/test_mcp_exports.py`) verify that
  identical transferred bytes and local copies produce equivalent authorized
  host receipts and deduplicate to one original. Interrupted or abandoned staged
  uploads stay out of search until a valid second call finalizes the batch once.
  Clients without native transfer support keep the explicit export and local
  copy route into `vault/inbox/`.
