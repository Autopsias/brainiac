# Release runbook — clean-room release procedure

Authority: `docs/adr/0004-versioning-release.md` (Ruling 7, the pipeline this
runbook operationalizes) and `docs/adr/0001-publish-via-clean-room-export.md`
(the export contract). Read both before running a release; this doc is the
repeatable "how", not a re-litigation of the "why".

**Ground rule that never changes:** the git remote's push URL is the hard
sentinel `DISABLED://cleanroom-export-only-see-plan`. No script, skill, or
agent in this repo ever re-enables it or runs `git push` to origin. Every
step below prepares a release; only a human, deliberately, ships it (Step 8).

---

## 1. Preconditions (go / no-go)

All of the following MUST be true before cutting a release. Each is a
pass/fail gate except the eval baseline, which is **informational only** —
it is recorded for the owner's awareness and never blocks the cut.

| Gate | Command / evidence | Status required |
|---|---|---|
| Full test suite green | `python3 -m pytest -q` | 0 failed |
| Packaging lockstep valid at target version | `python3 tools/package_clients.py --validate-only` | exit 0 |
| Soak run: zero silent data loss | `_evidence/soak/report.md` | "No data-loss or availability-class bugs were found" |
| Contamination scan clean | this runbook §4 (hard gate, no override) | zero proper-noun/codename/note-id/person-name hits |
| Eval baseline | `_evidence/eval/heartbeat.txt` | RECORDED (may be a provisional/fast-sanity capture) — **never a blocker**; if the full-corpus reference baseline is deferred, note that explicitly in the release evidence and proceed anyway |

**Who authorizes the cut:** the owner (repo owner / maintainer running this
runbook locally). No CI system or agent self-authorizes a release — the human
running these steps is the authorizer by virtue of executing Step 3 (the
release commit) and Step 5 (the tag).

---

## 2. Version bump + changelog

The SSOT is `pyproject.toml [project].version` (ADR-0004 Ruling 1).

```
python3 tools/release.py set <X.Y.Z>      # or: bump major|minor|patch
```

This bumps `pyproject.toml`, rolls `CHANGELOG.md`'s `## [Unreleased]` into a
dated `## [X.Y.Z] — YYYY-MM-DD` section (refuses if Unreleased is empty or the
target version already has a section), and runs `tools/package_clients.py` to
propagate the version into all three `plugin.json` + `SKILL_VERSION` stamps +
`dist/COMPAT`.

It does **not** build the Cowork VM Linux binaries. That build takes ~12
minutes (the x86_64 arch runs under qemu emulation) and used to block the bump
before the release pipeline had even started, after which the pipeline checked
the same stamps again at the end. `tools/publish_public.py` now starts it in
the background at its first phase and hard-fails in the deploy phase if the
stamps still lag. **If you bump WITHOUT publishing**, run
`tools/build_brain_binary_linux.sh` yourself — otherwise `brain doctor`'s
staged-VM-binary row and the session-start `staging:stale` alert will report
the workspaces as stale, which is the intended visible outcome, not a bug.

If the SSOT is **already** at the target version (e.g. a prior session already
ran `release.py set`), `release.py` refuses with "pyproject.toml is already at
X.Y.Z" — that's expected; in that case just verify the CHANGELOG already has
the dated section (it does if `release.py` produced it) and skip straight to
validation below.

Then set `extraKnownMarketplaces.brainiac.source.ref` in `.claude/settings.json`
to `v` plus `[project].version` and check `git diff .claude/settings.json`
shows only that ref changed.

**Verify packaging lockstep:**

```
python3 tools/package_clients.py --validate-only
```

Must print `All three client packages built + validated OK.` and exit 0. Any
skew (a plugin.json ≠ pyproject) is a hard stop — ADR-0004 Ruling 5 makes this
a breaking packaging change on the first reconciled release (v0.9.0): the
three plugin manifests (previously `brainiac-manager` 1.0.0,
`brainiac-kernel`/`brainiac-extras` 1.1.0) are re-based **down** onto the
engine's line. This is intentional and documented in §6 below — it is not a
bug if a plugin version appears to move backwards for existing installs.

---

## 3. Ordered release steps

Run in this exact order — each step's precondition is the previous step's
postcondition.

1. **Verify working tree clean of unrelated changes.**
   ```
   git status --porcelain
   ```
   Only the version-bump + CHANGELOG + `docs/release-runbook.md` +
   package_clients-derived stamps (plugin.json ×3, `.claude/settings.json` ref,
   `src/brain/_version.py`, `packaging/npm/brainiac-install/package.json`, any
   `dist/COMPAT`/`SKILL_VERSION` stamps that are git-tracked) should be pending. Stop and
   investigate if anything else is dirty.

2. **Commit the release commit — ONE commit.**
   ```
   git add pyproject.toml CHANGELOG.md docs/release-runbook.md \
       .claude/settings.json src/brain/_version.py \
       packaging/npm/brainiac-install/package.json \
       plugins/*/.claude-plugin/plugin.json
   git commit -m "release: cut v<X.Y.Z>"
   ```
   Also stage any tracked `SKILL.md` whose only change is the generated
   `SKILL_VERSION` stamp.

3. **Assert HEAD's version == target.**
   ```
   grep '^version' pyproject.toml
   ```
   Confirm it reads the target version. Do not proceed if it doesn't.

4. **Create the annotated tag — LOCAL ONLY, on this commit.**
   ```
   git tag -a v<X.Y.Z> -m "$(sed -n '/^## \[<X.Y.Z>\]/,/^## \[/p' CHANGELOG.md | sed '$d')"
   ```
   (Or simpler: pass a message summarizing the CHANGELOG section by hand.)
   The tag is created with plain `git tag`; it is **never pushed**. Confirm
   with `git ls-remote --tags disabled-public-DO-NOT-PUSH` that nothing
   remote changed (the command itself will fail/no-op since the push URL is
   disabled — that failure is expected and correct).

5. **Run the export dry-run against the tagged commit** — see §4.

---

## 4. Clean-room export — allowlist contract (ADR-0001)

The export is produced by `tools/export_cleanroom.py`, which enumerates
**git-tracked files at HEAD** (`git ls-files`) and drops anything under an
explicit exclude-prefix list. Nothing gitignored is exported — there are no
exceptions.

### What is exported

Everything `git ls-files` returns MINUS the excludes below. In practice: all
source (`src/brain/`), all plugins (`plugins/*/`), `docs/`, top-level
project files (`pyproject.toml`, `CHANGELOG.md`, `README.md`, `install.sh`,
`.claude-plugin/`, `.codex/`, `.claude/settings.json`), the kernel's own
generic `vault/brain/*` scaffold notes and `overlay/template/*` starter
templates (these are framework meta-content and starter templates, not owner
data — see the contamination-scan adjudication below).

**Not the Cowork `.skill` bundles** (changed 0.19.10). The exporter used to
regenerate `dist/cowork-skills/*.skill` and copy them in as a deliberate
gitignored exception — but the public repo's own `.gitignore` carries
`dist/`, so `git add -A` dropped them on all twelve releases and no one
noticed. They are build output: `tools/cowork_workspace_install.sh` rebuilds
them from source on every stage (deliberately, not only-if-absent), and both
the packager and the SKILL.md sources ship publicly. Shipping prebuilt zips
would reintroduce the stale-bundle bug class that v0.10.5 had to fix.

### What is EXCLUDED (hard, by construction)

| Excluded path | Mechanism |
|---|---|
| `_plans/` | explicit prefix exclude in `export_cleanroom.py` |
| `_evidence/` | explicit prefix exclude in `export_cleanroom.py` |
| `_archive/` | explicit prefix exclude in `export_cleanroom.py` |
| `_workspace/` | explicit prefix exclude in `export_cleanroom.py` |
| `tests/` (corpus-derived — built using the owner's real vault as example data; excluded 2026-07-12) | explicit prefix exclude in `export_cleanroom.py` |
| `vault/.brain/` (runtime index/cache) | gitignored — never in `git ls-files` |
| `vault/inbox/` (ingestion drop zone) | gitignored — never in `git ls-files` |
| `.brain/` (host runtime: memory, maintain-state, brief, graph) | gitignored — never in `git ls-files` |
| `eval/runs/` (**including `eval/runs/s13-final.json`**, which embeds real corpus-derived query/note text) | gitignored — never in `git ls-files`; **explicitly re-verified below because an unlisted leak vector here would pass a bare name-grep** |
| `eval/qrels/`, `eval/golden_set*.json`, `eval/reformulations.json` | gitignored — never in `git ls-files` |
| `dist/` (except the regenerated cowork zips) | gitignored — never in `git ls-files` |
| owner overlay content (a real owner's `overlay/<theirs>/`) | never git-tracked in this repo in the first place — only the generic `overlay/template/` starter ships |
| git history itself | `export_cleanroom.py` copies working-tree files, never `.git/` |

**Verification command** (run every release, not just this one):
```
git check-ignore -v eval/runs/s13-final.json   # must print a match (confirms it's excluded)
git ls-files eval/runs/                         # must print ONLY ne-family-freeze.json
```

`eval/runs/ne-family-freeze.json` is tracked on purpose. It was force-added by
`6eeca308` before the `eval/runs/` ignore rule existed, and it carries no
corpus content: `synthetic_only: true`, synthetic query ids (`ne_alias_01`)
and two paths under `eval/fixtures/`. This line read "must print nothing"
until 0.20.37, so every release either stopped on a false leak or waved the
whole check through. If ANY OTHER path appears, stop and read it — that is the
unlisted leak vector this check exists to catch.

### Running the export

```
python3 tools/export_cleanroom.py --output <scratch-dir>
```

Writes every allowed file into `<scratch-dir>` plus `<scratch-dir>/manifest.json`
(sorted list of every exported path + count).

---

## 5. Contamination scan — HARD GATE

Run over **both** the export tree and `_evidence/` (the soak report and other
evidence carry real filenames/paths that could themselves leak — ADR-0001's
core lesson is that a working-tree-only grep does not prove the shipped
artifact is clean, but `_evidence/` never ships either, so it needs its own
pass here for the owner's own assurance before anything is even considered).

**Denylist:** an external, non-repo file
(`~/brainiac-release-groundtruth.txt` on the release operator's machine) of
owner-derived sensitive terms (codenames, party names, note-id hashes,
distinctive corpus tokens). This file must NEVER be committed to the repo.

**Adjudication rule:** a true leak = owner note CONTENT, codenames, note-ids,
or person/party names appearing in the export tree. Some denylist entries are
common English words that may legitimately appear in unrelated framework
code/docs (e.g. "Discovery", "Retail", "Integration" as generic terms) — those
are benign and must be individually justified in the scan output as "common
word, framework context" rather than silently dropped. The gate requires
**zero** proper-noun / codename / note-id / person-name matches; there is no
override flag if a real one is found — fix the export exclude list (or the
tracked-file mistake) and re-run.

**Scan command (redacted output only — never raw matches or the denylist
itself lands in the repo or in committed evidence):**

```
DENYLIST=~/brainiac-release-groundtruth.txt
EXPORT_DIR=<scratch-dir>

# -I skips binary files: _evidence/ carries multi-GB benchmark/eval artifacts
# (indexes, model caches) that a binary-unaware grep chokes on for minutes
# with zero signal — always pass -I. -f takes its own argument (not bundled
# into -rFoiI): this repo's `grep` resolves to ugrep on macOS, which parses a
# bundled "-f<path>" as flag "-f" + filename "I", not GNU grep's more
# permissive bundling — split -f out for portability across both.
# counts + hashes only — never echo the matched line or the term itself
grep -rFoiI -f "$DENYLIST" "$EXPORT_DIR" 2>/dev/null | sort | uniq -c | \
  awk '{print length($0), "chars — count", $1}' \
  > <scratch-dir-or-evidence>/scan-counts-redacted.txt

grep -rFoiI -f "$DENYLIST" _evidence/ 2>/dev/null | sort | uniq -c \
  > /dev/null  # informational only — _evidence/ never ships, not a hard gate;
               # manual adjudication per the note below, not pass/fail
```

**One-command wrapper (GV-02):** `tools/publish_release.py` operationalizes
this section plus §2-§4 into one command with one pass/fail — see the
"Full pipeline" section at the bottom of this runbook.

In practice: run the grep, and for the redacted evidence file record ONLY:
the command used, the denylist path, the denylist term-count, the number of
raw hits (0 expected), and — if the count is non-zero — a one-line
classification per unique match ("common word X, N occurrences, framework
context, benign" or "REAL LEAK — STOP") without ever printing the matched
term or surrounding text.

---

## 6. Breaking-change transition for existing installs (Ruling 5)

The first reconciled release (v0.9.0) re-bases the three plugin manifests
(previously `brainiac-manager` 1.0.0, `brainiac-kernel` / `brainiac-extras`
1.1.0) **down** onto the engine's 0.9.x line. This is a one-time breaking
packaging change, not a bug.

**Consequence for an existing user on plugin 1.x:** a Claude Code in-place
`/plugin marketplace update` reads `1.1.0 -> 0.9.0` as a **downgrade** and
refuses to apply it. There is no in-place update path across this
reconciliation.

**Required transition — a clean reinstall:**
```
/plugin uninstall brainiac-manager
/plugin uninstall brainiac-kernel
/plugin uninstall brainiac-extras
/plugin marketplace update <marketplace-name>
/plugin install brainiac-manager
/plugin install brainiac-kernel
/plugin install brainiac-extras
```
No plugin-local state is lost — per ADR-0004 Ruling 4's never-touch contract,
all vault/engine/audit-chain/memory state lives outside the plugin
directories, so uninstall/reinstall of the plugin files themselves is safe.
This is a one-time cost paid once, at the moment the version lines merge; from
v0.9.0 on there is only one line and future updates go through
`/brainiac-update` normally.

---

## 7. Fresh-user consumption path

1. `/plugin marketplace add Autopsias/brainiac`
2. `/plugin install brainiac-kernel` (and optionally `brainiac-extras`)
3. `/plugin install brainiac-manager`
4. `/brainiac-install` — runs the host installer end-to-end: clone/locate
   `~/brainiac`, run `install.sh` (private venv, `brain` on PATH, first index
   build), verify `brain search ... --json` returns results, register the
   nightly maintenance task, provision the audit signing key, record the
   vault in the workspace registry, print a pass/fail report.
5. Cowork users: `docs/install/cowork.md` / `/brainiac-cowork-setup` (separate
   zero-install path per ADR-0002 — never conflate with the host installer).

---

## 7.5. Subsequent updates — the consume side (GV-02, no stale-cache no-op)

Every later release reaches an existing install through `/brainiac-update`
(`src/brain/update.py` `run_update()`), never a hand-run sequence. The
ordering is structural, not a convention a skill author could get wrong
again:

1. **Marketplace refresh FIRST, always** — `claude plugin marketplace update
   <marketplace>` runs before anything else reads plugin/version state.
2. **Only then** is `brain doctor`'s before-snapshot captured — the snapshot
   that feeds the per-plugin downgrade-safe reinstall decision (§6) reads the
   marketplace's on-disk checkout, i.e. the exact cache Step 1 just
   refreshed. Computing this snapshot before the refresh (a bug this session
   found and fixed — see `tests/test_update.py`'s
   `test_marketplace_refresh_runs_before_the_doctor_snapshot_used_for_comparison`
   and the companion static-ordering guard) would silently compare against
   pre-refresh data — precisely the "I clicked update and nothing happened"
   trap.
3. Engine venv reinstall, workspace re-stage, and the final `brain doctor`
   verify follow (unchanged from ADR-0004 Ruling 4's ordering).

This makes the stale-cache no-op **structurally impossible**, not just
policy: there is no code path in `run_update()` that reads marketplace state
before refreshing it. Regression coverage: `tests/test_update.py` (ordering
assertion + a static source-order guard so the two call sites can never
silently swap back), `tests/test_migration_verification.py` (extended
never-touch assertions — an update must leave `.brain/memory/`,
`maintain-state.json`, `maintain.lock`, and the audit chain byte-identical).

---

## 7.6. PyPI publication and TestPyPI verification (gated — no direct upload)

> **No direct manual production PyPI upload.** Production PyPI publication runs
> **only** through §7.10's guarded pipeline (`tools/publish_public.py`) and
> `.github/workflows/pypi-publish.yml` (over OIDC Trusted Publishing with a
> PEP 740 attestation) after the §10 pilot-isolation, digest-binding, and
> signed-withdrawal gates pass. Never run a local `twine upload` to production
> PyPI as a fallback; doing so bypasses §10 and strips PEP 740 provenance. The
> notes below cover local build, TestPyPI two-step verification hygiene, and
> gated workflow recovery.

**Ordering contract (binding, not a suggestion):** §7.10 pushes the signed
stable tag in Step 8 (after §10 pilot approval), which triggers
`pypi-publish.yml` and `npm-publish.yml`, then waits for PyPI and npm before
announcing or running `release-asset`. Do not run a direct `twine upload`
before or instead of the gated workflow.

`tools/release.py` is **build automation only** (`bump`/`set` + the
packager) — it has no upload/publish subcommand and must never gain one.
Publishing itself is always a deliberate human act, the same class of
irreversible step as Step 8's `git push` to the public remote: the operator
confirms each gate in §7.10 (using their own `twine` session for TestPyPI only;
production PyPI uses OIDC Trusted Publishing inside `pypi-publish.yml`).
No token, API key, or `.pypirc` credential is ever read, written, or
referenced by any script in this repo.

**1. Build the sdist + wheel** (scriptable, no auth needed):

```
python3 -m pip install --upgrade build twine   # once, into your own env — NOT this repo's
python3 -m build
```

Produces `dist/brainiac_cli-<X.Y.Z>-py3-none-any.whl` and the matching
`.tar.gz`. Confirm the version in the filename matches `pyproject.toml`'s
SSOT (§2) exactly.

**2. TestPyPI dry-run FIRST (isolated from production PyPI):**

In a release run, `tools/publish_public.py` executes the `testpypi` phase only
after §10 pilot-approval and withdrawal verification succeed, and prompts for
operator confirmation (`twine` uses the operator's own TestPyPI session — never
credentials stored in this repo). Only throwaway pre-release RC rehearsals
(§7.7, e.g. `X.Y.Z.rc1`) go to TestPyPI outside a promoted release; never upload
a pilot or unapproved stable build to production PyPI.

**3. Verify the TestPyPI artifact installs and runs, from a clean throwaway
environment** (a scratch dir/venv — never this repo's own `.venv` — see the
TestPyPI RC checklist below for the full script):

```
uv venv /tmp/brainiac-testpypi-check && cd /tmp/brainiac-testpypi-check
# 1. dependencies from PyPI ONLY, via the wheel you just built locally
uv pip install --index-url https://pypi.org/simple/ /path/to/dist/brainiac_cli-<X.Y.Z>-py3-none-any.whl
# 2. then re-install OUR package alone, from the index under test
uv pip install --no-deps --force-reinstall --index-url https://test.pypi.org/simple/ 'brainiac-cli==<X.Y.Z>'
./bin/brain --version   # confirm it prints exactly X.Y.Z
```

**Never collapse this into one `--index-url testpypi --extra-index-url pypi`
install.** pip and uv pick a candidate by VERSION across every configured
index, not by preferring PyPI for dependencies — so anyone who registers one
of this project's unconstrained dependency names on TestPyPI at a higher
version wins the resolution, and their payload runs here through a build hook
or a `.pth` the moment `brain --version` starts Python. That is a release host,
which at this point in the runbook holds PyPI, npm and git credentials.
(Codex cloud review, 2026-08-07; the runbook still documented the unsafe form
until the 2026-08-26 round.)

The two-step form loses nothing: step 1 resolves every dependency from PyPI and
nowhere else, and step 2 makes what `brain --version` runs genuinely the bytes
TestPyPI served back. `tools/publish_public_uploads.py::_clean_venv_check` does
exactly this and REFUSES — before it creates a venv or touches the network — to
resolve dependencies against any non-PyPI index.

**4. Production PyPI (gated CI workflow only — no local `twine upload`):**

Production PyPI publication happens when §7.10 pushes the signed stable tag
`v<X.Y.Z>` (triggering `.github/workflows/pypi-publish.yml`). If that workflow
fails (for example, an OIDC exchange or runner error), fix the workflow or
Trusted Publisher configuration and re-fire it — never bypass it with a local
`twine upload`:

```
gh workflow run pypi-publish.yml --repo Autopsias/brainiac -f target=pypi -f ref=v<X.Y.Z>
```

Manual `workflow_dispatch` enforces the same strict stable tag check,
SHA-pinned verifier, signed `packaging/release/pilot-approval.json`, exact wheel
and sdist SHA-256 digests, and fresh `vars.RELEASE_WITHDRAWAL_DECISION` (§10.2).

**5. Verify the real publish**, and run the self-check row that gates this
whole section:

```
brain doctor --check-registry --json
```

Confirm the "PyPI registry drift" row reads `current` (repo tag == installed
== PyPI latest, all `<X.Y.Z>`) — never `not-detectable` ("not yet published")
and never a marketplace/skills-ahead warning. This is the row that would have
caught a public repo shipped ahead of its PyPI publish; running it here,
before Step 8, is what makes the ordering contract above enforceable rather
than just documented.

**Only after step 3 passes** (TestPyPI smoke check) is Step 8 safe to run;
**step 5** verifies the CI publish that the Step 8 tag push triggers (before
treating the release as complete).

---

## 7.7. TestPyPI RC gate (prepared here — a human runs it)

This subsection is a **checklist**, not an executed run — S07 prepares it so
a human release operator has a ready-to-follow script the first time a real
PyPI cut happens. The filled-in transcript of an actual run belongs at
`_evidence/install-plan/testpypi-rc.md` (see that file for the template and
required fields — its existence is a documented entry criterion for this
plan's human-checkpoint session).

1. Publish a **uniquely-versioned** build to TestPyPI (§7.6 steps 1-2) —
   never re-upload an existing version number; TestPyPI (like PyPI) refuses
   overwrites, and a throwaway pre-release suffix (e.g. `X.Y.Z.rc1`) keeps
   this dry run from colliding with a real release number.
2. Install with the **literal documented commands** — not a hand-tuned
   variant — from each of the three PyPI channels this session ships:
   ```
   uv tool install 'brainiac-cli[mcp]'
   pipx install 'brainiac-cli[mcp]'
   python3 -m pip install --user 'brainiac-cli[mcp]'
   ```
   (for the RC gate only, point each at TestPyPI using the SAME two-step
   form as §7.6 step 3 — deps from `--index-url https://pypi.org/simple/`
   first, then `--no-deps --force-reinstall --index-url
   https://test.pypi.org/simple/`. Never `--extra-index-url`: see the warning
   in §7.6 step 3. The real published commands carry no index-url flag at all.)
3. Exercise **upgrade**: bump the RC suffix, re-publish, run the matching
   channel's real upgrade command (`uv tool upgrade brainiac-cli` / `pipx
   upgrade brainiac-cli` / `pip install --user --upgrade brainiac-cli[mcp]`),
   confirm `brain --version` moved.
4. Exercise **uninstall** for each channel (`uv tool uninstall brainiac-cli`
   / `pipx uninstall brainiac-cli` / `pip uninstall -y brainiac-cli`),
   confirm `brain` is no longer on PATH afterward.
5. Record the full transcript (commands run + their output, PASS/FAIL per
   channel per step) at `_evidence/install-plan/testpypi-rc.md`.

---

## 7.8. Windows pre-release acceptance checklist (human-run, release gate)

> **Why this section is not optional — read before skipping it.** Release
> 0.19.11 shipped to a Windows pilot with three I/O bugs that made `brain
> rebuild` fail after indexing every note. `brain init` still reported
> success, so `brain search` returned zero results with no error anywhere.
> Step 3 below is exactly the check that would have caught it.
>
> Two automated signals exist and neither stopped the release:
>
> - **`tests/test_windows_portability.py`** fault-injects Windows I/O
>   semantics and now runs inside the ordinary `pytest -q` gate (Step 1 of
>   this runbook). It covers the `fcntl`/`fsync`/directory-fd class and the
>   PowerShell-encoding class. It is NOT a substitute for a real run.
> - **The `distribution-matrix` workflow** on the public export repo builds
>   and smoke-tests on `windows-latest`. It **did** catch the `fcntl` bug on
>   2026-07-23 — on dependabot PR branches, where the failures were read as
>   dependabot noise and the release went out six days later. **Check this
>   workflow's most recent run on ANY branch before publishing**, and note
>   that it only re-runs when the export repo is refreshed, so a stale export
>   means a stale signal.
>
> One caveat the CI cannot cover: GitHub's Windows runners use `pwsh`
> (PowerShell 7), which reads BOM-less UTF-8 correctly. The em-dash parse
> failure only reproduces under **Windows PowerShell 5.1**, the default on a
> corporate desktop. That class is guarded only by the ASCII test above and
> by step 1 below on a real machine.

A fresh, **non-admin** Windows machine (or VM) — never the release
operator's own dev box, which already has stale state from prior installs.
Transcript of this run is release evidence, same class as the soak report in
§1.

0. **Confirm the shell is Windows PowerShell 5.1**, not `pwsh` 7 — run
   `$PSVersionTable.PSVersion`. 5.1 is what a corporate desktop launches by
   default and is the only shell that reproduces the ANSI/encoding class of
   failure. Also record `Get-ExecutionPolicy`; the default `Restricted`
   refuses every `.ps1`, so the documented invocation is
   `powershell -ExecutionPolicy Bypass -File .\install.ps1`.
1. **Install:** `.\install.ps1` (default PyPI-first path — confirm it tries
   uv → pipx → pip --user and reports which one succeeded; also run
   `.\install.ps1 -Dev` separately if a checkout is available, to confirm the
   dev/offline path still works). If it prints a PATH directory, confirm that
   directory **actually exists** before moving on.
2. **Init:** `brain init --full --apply` against a fresh vault folder.
   Confirm it **exits 0** (`$LASTEXITCODE`) — a failed index build now makes
   init exit non-zero rather than reporting a clean install.
3. **First search — THE decisive check, never skip:** confirm the seeded
   sample notes are findable (`brain search "welcome" --json` returns a
   NON-EMPTY `results` array, no embedder warning). Zero results here means
   the index was never written, regardless of what any earlier step printed.
4. **Verify scheduled-task registration — BOTH host tasks, not just one:**
   ```
   .\scripts\install-brief-windows.ps1 -VaultPath <path>
   Get-ScheduledTask -TaskName 'brain-daily-brief-*'
   ```
   As of this session, `install-brief-windows.ps1` registers only the
   nightly umbrella task; the second locked host task (`brain-synthesis`,
   weekly) has **no Windows registration path yet** (macOS's
   `install-brief-mac.sh` registers both — see `routines/manifest.json`
   `locked_counts.host_os_scheduled: 2`). Record this as a known gap in the
   transcript rather than a checklist failure — closing it (a
   PowerShell-native `brain-synthesis` runner + Task Scheduler registration)
   is tracked follow-up work, not part of this session's scope.
5. **Update:** `brain update` (or `/brainiac-update`) — confirm `brain
   doctor`'s "Host engine install" row reports the correct channel and the
   before→after table shows a version move on a subsequent release.
6. **Uninstall:** `/brainiac-uninstall` — confirm the channel-aware removal
   (§ lifecycle skill) actually removes the engine via the right command for
   whichever channel step 1 used, and that the scheduled task(s) are gone.

---

## 7.9. npm — published BY THE TAG PUSH, not by a human (revised 2026-08-20)

> **Nobody runs `npm publish` by hand.** Pushing the signed stable tag in
> §7.10 fires `npm-publish.yml` on the public repo, which publishes
> `brainiac-install` over OIDC trusted publishing with a SLSA provenance
> attestation after enforcing the §10 pilot-approval and withdrawal gates.
> There is **no** direct manual `npm publish` fallback for a broken workflow:
> fix the workflow and re-fire it via `gh workflow run` so §10 stays enforced.

**Why this changed.** The pipeline used to publish npm by hand in its own
phase, which ran BEFORE the tag push — so it always won the race and the
workflow found nothing to do. That cost an npm session token that expires
every two hours (it broke the v0.20.22 run and cost a resume), and it
stripped the provenance the CI path attaches:

```
$ npm view brainiac-install@<v> _npmUser.name dist.attestations…
0.20.11   publisher=GitHub Actions   provenance=slsa.dev/provenance/v1
0.20.19   publisher=autopsias        provenance=(none)
0.20.21   publisher=autopsias        provenance=(none)
0.20.22   publisher=autopsias        provenance=(none)
```

GitHub also removes direct publish from 2FA-bypass granular tokens in
January 2027, so the hand path had a deadline regardless.

**The ordering contract is unchanged and now enforced by the trigger
itself:** npm publishes on the tag push, which happens after §7.6's PyPI
publish, so the bootstrap can never point at a `brainiac-cli` version PyPI
does not serve.

**If the workflow fails** — read it, then re-fire it. Neither needs the
release pipeline:

```
gh run list --repo Autopsias/brainiac --workflow npm-publish.yml --limit 3
gh workflow run npm-publish.yml --repo Autopsias/brainiac -f tag=v<X.Y.Z>
```

**If the workflow itself is broken**, stop and fix `npm-publish.yml` (or its
Trusted Publisher / Actions variable configuration), update the pinned verifier
if needed, and re-fire `gh workflow run npm-publish.yml` once verified. Do
**not** run a direct local `npm publish` from a laptop: it bypasses the §10
pilot-isolation, digest-binding, and signed-withdrawal gates and drops SLSA
provenance.

Local pre-push inspection commands (verification only — never publish from
these):

**1. Sync the package version with the release** — AUTOMATIC since v0.19.10.
`tools/package_clients.py` writes the SSOT version into
`packaging/npm/brainiac-install/package.json` on every build, and
`--validate-only` hard-fails on skew, exactly like the three `plugin.json`
manifests (ADR-0004 Ruling 5).

```
python3 tools/package_clients.py --validate-only   # includes the npm manifest
```

**2. Pack + smoke-test the tarball locally** (verification only — does not
publish):

```
cd packaging/npm/brainiac-install
npm test
npm pack --ignore-scripts --pack-destination /tmp/brainiac-npm-check
cd /tmp/brainiac-npm-check
npm install -g --prefix ./install-prefix --install-strategy=hoisted ./brainiac-install-<X.Y.Z>.tgz
./install-prefix/bin/brainiac-install --dry-run   # confirm command plan, exit 0
```

**3. Verify the CI publish** from a clean environment after `npm-publish.yml`
succeeds:

```
npx --yes brainiac-install@<X.Y.Z> --dry-run
```

Confirm it resolves the just-published version and prints the same command
plan as step 2's local smoke test.

**Only after step 2 passes** (local tarball smoke test) is Step 8 safe to run;
**step 3** confirms the CI publish that the Step 8 tag push triggers.

---

## 8. Public artifact landing (gated — human-confirmed via §7.10)

The export tree becomes a **new squashed commit** layered on the public
branch of `Autopsias/brainiac` (never a force-replace, never a push of local
history), tagged `v<X.Y.Z>`. Under §7.10, `tools/publish_public.py` executes
this sequence with explicit human confirmation:

1. Clones the public repo fresh (never re-enables this repo's disabled
   `disabled-public-DO-NOT-PUSH` remote).
2. Copies the export tree's contents in, prunes `.gitignore`-matched paths,
   stages the verified `packaging/release/pilot-approval.json` (§10.2), creates
   a signed squashed commit, and creates a signed tag `v<X.Y.Z>`.
3. Re-runs the contamination scan (§5) on the exact final tree.
4. Stops at the interactive gate, re-verifies §10 pilot approval and fresh
   withdrawal state before the branch push and again before the tag push, and
   pushes from that separate clone — never from this repo.

The **only** sanctioned path to run Step 8 is §7.10's `tools/publish_public.py`
(owner decision 2026-07-30, tightened by §10). It pushes from a fresh clone in
a temp dir after staging `packaging/release/pilot-approval.json`, checking
exact export and artifact digests against §10, re-checking fresh withdrawal state
before both the branch push and the tag push, and stopping at the interactive
gate where the operator types the version. Never push an unapproved stable tag
directly from a hand-assembled clone; if a tag lacks valid §10 approval or is
withdrawn, `pypi-publish.yml` and `npm-publish.yml` also fail closed. What
remains absolute: no tooling ever pushes toward, or re-enables, this repo's
`disabled-public-DO-NOT-PUSH` remote — attempting it is a bug against ADR-0001
(`tests/test_publish_public.py` asserts this against the pipeline's source),
and no unattended/headless process ever performs the push (the gate requires an
interactive keystroke by construction).

---

## 9. Post-publish defect / yank procedure

Because the push URL is permanently disabled here, "yanking" a bad public
release is **not** a local operation — deleting the local tag does nothing to
what a human already pushed to the public repo in Step 8.

If a published release turns out to be defective or itself contaminated:

1. **Do not** delete the local `v<X.Y.Z>` tag and consider the matter closed
   — that only affects this machine's local provenance record, not the
   public artifact.
2. On the **public** repo (via the same human-operated clone/remote used to
   publish), either:
   - **Supersede:** cut a new patch release (`vX.Y.Z+1`) with the fix,
     following this entire runbook again, and update `SECURITY.md`'s
     supported-versions stanza to mark the bad version unsupported.
   - **Retract (only if actively harmful, e.g. real contamination did ship):**
     a human deletes the bad tag on the **public remote** directly
     (`git push public :refs/tags/vX.Y.Z` from the human's own publish clone —
     never from this repo) and, if the commit itself must go, force-pushes a
     corrected squashed commit as a new public history — again, from the
     human's separate publish clone, never as an automated or scripted step
     from this repo.
3. Record the defect and the remediation (superseded-by version, or retracted
   + why) in `CHANGELOG.md` and `SECURITY.md` as normal entries — this repo's
   local tag stays exactly as it was cut; it is release **provenance**
   ("what local commit produced the bad public artifact"), not a live pointer
   to what's currently public.

---

## 10. Pilot isolation, promotion gate, and signed withdrawal (RELEASE-10)

Older installations (such as `0.25.4`) query `https://pypi.org/pypi/brainiac-cli/json`
directly and never read a newly introduced policy file. Keep every pilot build off
the public stable PyPI and npm registries and off `Autopsias/brainiac` stable tags
until a complete pilot passes and receives explicit release approval.

### 10.1 Eligible pilot requirements (`release-pilot-receipt/1`)

`tools/release_promotion.py` validates pilot outcome receipts from consenting pilot
machines before any candidate is eligible for explicit approval:

- **Version and exact artifact binding:** Every receipt names the strict stable
  candidate version (`X.Y.Z`) and exact SHA-256 digests for `export_sha256`,
  `wheel_sha256`, `sdist_sha256`, `workspace_release_sha256`,
  `workspace_archive_sha256`, and `npm_package_sha256`.
- **Required coverage:** One `clean_install`, one `previous_version_upgrade` (from
  an older stable version), and one `recovery` (requiring explicit
  `restore_verified: true`) on every supported platform (`macos`, `linux`,
  `windows`) — 9 required slots minimum, plus every participant in the consented
  `participant_token -> Ed25519 public key` roster.
- **Blocking failures:** Any missing participant from the consented roster,
  missing platform/scenario, failed install/upgrade, failed known read,
  unexpected interruption (`> 0`), omitted or false `restore_verified`, skipped
  check, error, or changed artifact keeps promotion closed.
- **Privacy boundary:** Receipts carry an explicit consent block and an ephemeral
  per-round participant token. No client transmits user content, vault/home paths,
  or a persistent device identity.
- **Disposable rehearsals:** Receipts or approvals marked `rehearsal: true` are
  valid only in explicit rehearsal mode and are unconditionally rejected by
  `tools/publish_public.py` and CI publication workflows. Rehearsal receipts from an
  earlier build can never authorize a later release candidate.
- **No self-authorized upload:** Passing pilot evaluation (`evaluate_pilot_receipts`)
  produces a promotion candidate and always returns `authorizes_upload: false`.

### 10.2 Authenticated pilot approval and workflow gates (`release-pilot-approval/1`)

Explicit human release approval signs `packaging/release/pilot-approval.json` with
the offline Ed25519 **pilot-approval** key (`authority_role: "pilot-approval"`).
Configure the **public** keys, pinned verifier commit, and current signed withdrawal
state in GitHub Actions variables:

- `vars.PILOT_APPROVAL_PUBLIC_KEY` (required): trusted Ed25519 approval public key.
- `vars.RELEASE_WITHDRAWAL_PUBLIC_KEY` (required): distinct Ed25519 withdrawal public key.
- `vars.RELEASE_WITHDRAWAL_DECISION` (required): current signed
  `release-withdrawal-state/1` or `release-eligibility-decision/1` JSON.
- `vars.RELEASE_VERIFIER_SHA` (required): immutable 40-hex commit SHA holding the
  vetted `tools/release_promotion.py` verifier.
- `vars.RELEASE_VERIFIER_REPOSITORY` (optional): `owner/repo` hosting the pinned
  verifier (defaults to `github.repository`).

Never rely on the public repository's default branch as a verifier or withdrawal
trust anchor: `phase_public_git` replaces that branch with the squashed candidate
export before pushing the release tag (ADR-0001). There is no default-branch or
verifier-bundled fallback for withdrawal state. When pinning the verifier inside
`github.repository`, update `vars.RELEASE_VERIFIER_SHA` to a vetted commit distinct
from the candidate release tag (the workflows refuse a candidate commit verifying
itself).

Pass `--pilot-approval`, `--pilot-approval-pubkey`, `--withdrawal-pubkey`, and
`--withdrawal-decision` (prefer a live file path outside the candidate export
and repository, rather than a frozen env JSON string, so mid-run re-checks
observe newly issued withdrawals) to `tools/publish_public.py`.

`tools/publish_public.py` canonicalizes the wheel and sdist to the approved
`source_date_epoch` **before** `verify_wheel` signs `release-dependency-binding.json`
(and requires the separate `release-dependency-binding.pub` trust anchor — never
self-verifying from the key embedded in the binding). It hashes the exact
`.gitignore`-filtered tree that Git stages and pushes, and re-verifies pilot
approval and fresh withdrawal state read-only before every irreversible gate
and **before each separate public upload** (`testpypi`, `public-git` before
**both** the branch push and the tag push, `release-asset` before the
`brainiac.mcpb` create/upload and again before the separate
`brainiac-workspace.zip` upload, and resumed `post-verify` runs).

Both `.github/workflows/pypi-publish.yml` and `.github/workflows/npm-publish.yml`
enforce on **both** tag pushes AND manual `workflow_dispatch` runs:

1. **SHA-pinned verifier outside the candidate tree:** Every verifying job validates
   `vars.RELEASE_VERIFIER_SHA` (`^[0-9a-f]{40}$`) and `vars.RELEASE_VERIFIER_REPOSITORY`,
   checks out that exact commit (`submodules: false`, `lfs: false`), confirms
   `HEAD` matches the pin, removes `.git`, moves it to
   `${RUNNER_TEMP}/trusted-verifier`, refuses a candidate commit verifying itself
   in the same repository, and invokes
   `python3 -I "$verifier"/tools/release_promotion.py`.
2. **Strict stable tag format:** `^v[0-9]+\.[0-9]+\.[0-9]+$` (validated without
   newline matching) resolved to an existing git tag (`refs/tags/<tag>`).
   Prerelease tags, pilot tags, and branch refs fail closed before build or publish.
3. **Authenticated pilot-approval and out-of-band withdrawal check:**
   `verify-workflow` verifies the Ed25519 approval signature against
   `vars.PILOT_APPROVAL_PUBLIC_KEY`, requires the current signed withdrawal decision
   or `release-withdrawal-state/1` strictly from `vars.RELEASE_WITHDRAWAL_DECISION`
   (refusing files inside the candidate tree or pinned verifier checkout), rejects
   rehearsal approvals and withdrawn candidates, checks the git-publishable
   `export_sha256`, `workspace_release_sha256`, `workspace_archive_sha256`, and
   `npm_package_sha256`, and canonicalizes and verifies the exact `wheel_sha256`,
   `sdist_sha256`, and `npm_tarball_sha256` bytes (rejecting any stray files in
   `dist/`) before upload or publish. Unverified rebuilt bytes cannot publish.
4. **Job-level privilege separation and fresh check at publish:** In
   `pypi-publish.yml`, only `publish` holds `id-token: write`, and it re-verifies
   pilot approval, exact `dist/` bytes, and `vars.RELEASE_WITHDRAWAL_DECISION`
   **after** `verify` smoke tests and **after** any `environment` approval wait,
   immediately before `pypa/gh-action-pypi-publish` (using only preinstalled
   `python3 -I` with zero package installs). In `npm-publish.yml`, `build`
   (`contents: read`) packs with `--ignore-scripts`, canonicalizes, verifies
   `--npm-tarball`, and uploads `npm-dist` from `${RUNNER_TEMP}`; `verify`
   (`contents: read`, `needs: build`) runs candidate `npm test` after verifying
   pilot approval; `publish` (`contents: read`, `id-token: write`,
   `needs: [build, verify]`) runs zero candidate tests, `npm pack`, or `require`
   calls, downloads `npm-dist` outside the workspace, re-verifies exact tarball
   bytes and fresh `vars.RELEASE_WITHDRAWAL_DECISION`, and runs
   `npm publish --access public --ignore-scripts` from an empty temp directory;
   `github-release` (`contents: write`) uses `python3 -I` with no `id-token`.
   Because GitHub Actions injects `vars.*` at job start (and after environment
   approval), withdrawing an in-flight release must update
   `vars.RELEASE_WITHDRAWAL_DECISION`, cancel active workflow runs, and reject
   pending environment approvals. Protect `v*` tags and `pypi`/`testpypi`
   environments with signed-tag rulesets and required reviewers so a tag pusher
   cannot replace the workflow YAML itself on `push: tags`.
5. **Post-publish verification:** `tools/publish_public_verify.py` confirms that the
   artifact served by PyPI matches the exact pilot-approved wheel bytes, including
   on resumed runs (`--from release-asset` or `--from post-verify`).

### 10.3 Signed withdrawal and authority separation (`release-eligibility-decision/1` and `release-withdrawal-state/1`)

`tools/release_withdrawal.py` models release withdrawal as a signed eligibility
decision (`release-eligibility-decision/1`) or current withdrawal state
(`release-withdrawal-state/1`, containing zero or more verified withdrawal
decisions) with narrow scope (`scope: "eligibility_only"`,
`remote_execution: false`, exact `version` and `affected_digests`, and monotonic
`seq`). Execution fields (commands, hooks, scripts, download URLs) are rejected
fail-closed.

- **Separate authorities:** The **release-withdrawal** Ed25519 key
  (`vars.RELEASE_WITHDRAWAL_PUBLIC_KEY`) must be distinct from the
  **pilot-approval** key (`vars.PILOT_APPROVAL_PUBLIC_KEY`). The withdrawal
  authority can only stop a release (`decision: "withdraw"`) and cannot approve
  another; the approval authority cannot issue a withdrawal.
- **Online modern client:** Verifies signature and monotonic `seq`, blocks install
  of the withdrawn version or digest, preserves user data, and surfaces one local
  operator notice if already installed (no remote execution or automatic downgrade).
- **Offline client:** Enforces any locally cached verified withdrawal decision and
  high-water `seq`; otherwise keeps the working local install running and defers
  new update eligibility (`defer_until_online_recheck`) until online reconnection.
- **Legacy installation (for example `0.25.4`):** Never relied upon to read a new
  policy file. Pilot builds stay off the public stable registry before promotion.
  After a bad public release, stopping legacy clients requires registry-side yank
  on PyPI, npm deprecation, and a superseding fixed patch after a clean pilot.

---

## 7.10. Guarded one-command publish — `tools/publish_public.py` (owner decision 2026-07-30)

> **PyPI is published by the tag push now (2026-08-25), not by this script.**
> There is no `pypi` phase any more. `phase_public_git` pushes the export
> commit and the tag; that tag fires `.github/workflows/pypi-publish.yml`,
> which builds and uploads over PyPI Trusted Publishing (OIDC) and attaches a
> PEP 740 attestation. The script then WAITS for the index (`wait_for_pypi`,
> called right after the push so `release-asset`'s MCP handshake does not race
> the workflow) and proves the served artifact matches what was built here,
> member by member.
>
> Three consequences worth knowing before a release:
>
> - **The `public-git` gate is now the point of no return for Python too.** It
>   says so. Resuming with `--from public-git` may find the version already
>   published.
> - **A failed upload burns nothing.** A broken OIDC exchange publishes no
>   file, so recovery is re-firing the workflow at the tag, not a version bump:
>   `gh workflow run pypi-publish.yml --repo Autopsias/brainiac -f target=pypi -f ref=v<X.Y.Z>`
> - **The trusted publisher is registered against the workflow FILENAME.**
>   Renaming `pypi-publish.yml` breaks publishing until the form at
>   pypi.org → brainiac-cli → Manage → Publishing is edited to match.
>   `tests/test_pypi_publish_workflow.py` fails first if that drifts.
>
> Why at all: SLSA defines a laptop build as Build L0, and PyPI accepts an
> attestation ONLY from a Trusted Publisher — so a local `twine` upload could
> never carry provenance. npm moved the same way on 2026-08-20.

**This is now the sanctioned way to run §7.6 → §8**, amending the earlier
"publishing is never scripted" rule. The amendment's shape: automation
COMPOSES the steps; the human still PERFORMS each irreversible act, because
the pipeline stops at an interactive gate before every one of them —
TestPyPI upload, PyPI upload, public git push — states what has been
verified and why the act cannot be undone, and proceeds only when the
operator types the exact version string. npm is no longer one of those
gates: the tag push publishes it from CI (§7.9), and the public-git gate
now says so, because that push is what makes the npm version permanent. `--dry-run` runs every verification
and stops at the first gate.

In a Claude Code session, `/publish-release` drives this end to end —
version cut, dry-run, one owner decision card, then the pipeline with
per-act `--confirm` consent recorded in evidence.

```
# Also pass §10.2 flags (--pilot-approval, --pilot-approval-pubkey, --withdrawal-pubkey, --withdrawal-decision)
# or set the matching $BRAINIAC_* environment variables (prefer a live file path for --withdrawal-decision).
.venv/bin/python tools/publish_public.py v<X.Y.Z> --denylist ~/brainiac-release-groundtruth.txt
.venv/bin/python tools/publish_public.py v<X.Y.Z> --denylist <path> --dry-run     # verify only
semgrep --config p/python --config p/secrets --config p/github-actions --timeout 30 --error --skip-unknown-extensions src tools scripts .github packaging   # the public semgrep check; the pipeline does not run it
.venv/bin/python tools/publish_public.py v<X.Y.Z> --denylist <path> --from public-git  # resume a partial run
```

**After a passing dry-run, start the real run with `--from export`, not from
the top.** The suite-result cache (`phase_tests`, `reuse_pass_for_sha`) applies
only on a resume, and only to the same commit. A real run started without
`--from` re-ran the full suite (v0.20.53: 36 min and 15 min, both red from
60 s test timeouts at load 27 to 50, about 1 h 20 min lost). Read `uptime`
first. `--confirm` is repeatable and takes ACT names (`testpypi`, `pypi`,
`public-git`, `release-asset`), never a version. If `brain update` times out
at the deploy phase (1800 s under load), check `brain --version` on the host,
then resume with `--from deploy`.

**Run it with the project's own interpreter, not bare `python3`.** The test
phase runs the suite under whatever interpreter launched the pipeline. This
runbook said `python3` until 0.20.37, and on the release host that resolves to
a Homebrew interpreter missing 10 of the project's declared distributions: the
suite ran 26m43s and reported 38 failed / 94 errors, every one a missing import
rather than a defect. `phase_preflight` now refuses that interpreter in about
three seconds and names the fix, so this is a note about WHY, not a trap you
can still fall into.

```
```

Why it exists (measured, 2026-07-29): the manual chain shipped v0.19.17 to
PyPI without the Windows fixes already committed — the tag was cut one
commit early and no step cross-checked tag content against intent. The
pipeline closes that class structurally, not just procedurally:

- **Everything builds from a throwaway worktree at the tag.** The dev tree's
  uncommitted state (e.g. a concurrent session's WIP) cannot reach the
  artifact — `export_cleanroom.py` copies file bodies from disk, so running
  it from the working tree was a real leak vector.
- **Tag/version cross-check** — the tag's own `pyproject.toml` must carry the
  version the tag names, and that version must be new on PyPI and above its
  latest (the v0.19.17 class fails here).
- **The contamination scanner must catch a planted canary** before its
  all-clear counts (the 0.16.0 false-pass class fails here), and the **built
  sdist is extracted and re-scanned** — the artifact that ships, not just the
  tree.
- **The Windows CI signal is a hard gate** — the latest distribution-matrix
  run on ANY branch must be green; a red run on a dependabot branch blocks
  (the 0.19.11 class). `--accept-windows-ci '<reason>'` overrides with the
  reason recorded in evidence — legitimate when the red run is the very bug
  the release fixes, since the signal only recovers after the publish.
- **The Claude Desktop `.mcpb` ships as a GitHub release asset** (added
  2026-07-31 — see §7.11 below), so the Chat-tab install path in
  `docs/install/README.md` Path G resolves to a real download instead of
  "build it yourself".
- **Post-publish verification is the real user path**: clean-venv
  `pip install` + `brain --version`, sha256 of the PyPI-served artifact
  against what was built, `npx brainiac-install@<ver> --dry-run`, public tag
  visibility.
- **Every phase appends to `_evidence/releases/publish-<version>.md`** as it
  completes — an aborted run leaves a truthful partial transcript, and
  resuming with `--from <phase>` never re-runs a completed upload.

Unchanged invariants: no script reads, writes, or probes any credential
(twine/npm/git prompt in the operator's own session); the public push happens
from a fresh clone in a temp dir; this repo's `disabled-public-DO-NOT-PUSH`
remote is never pushed or reconfigured (ADR-0001 intact — and
`tests/test_publish_public.py` asserts both invariants against the source);
`tools/release.py` still never gains an upload subcommand. Direct manual
uploads to production PyPI or npm (§7.6/§7.9) are **not** permitted as
fallbacks because they bypass the §10 pilot-isolation, digest-binding, and
signed-withdrawal gates (and strip OIDC provenance). Recovery runs only through
`tools/publish_public.py --from <phase>` or `gh workflow run` against the gated
workflows after fixing the underlying failure.

---

## Signed Cowork program files

The publisher builds both Linux programs in a copy of the scanned export.
Docker must support both Intel and ARM Linux builds. The publisher stops if a build fails.
The package includes the engine, skill bundles, both programs, launchers and reference files.
It excludes user data, local model caches and the publisher’s private checkout.

The publisher creates a one-use Ed25519 key in memory. It signs the file list and archive digest.
Only the public key, signature and file list enter the Python package.
The package digest and publisher check establish trust in that key.
The GitHub download alone cannot supply a trusted key.

Keep the matching folder in `dist/workspace-releases/` until publication and verification finish.
A resumed run reuses the signed bytes for the same export.
The release step checks the public tag before it uploads `brainiac-workspace.zip`.
It downloads the archive again and compares its digest.
If the cache is lost after the tag goes public, recover the original archive from the release or a backup.
A new signature requires a new release. Never replace the public archive with a different build.

## 7.11. Claude Desktop `.mcpb` release asset (owner decision 2026-07-31)

The `release-asset` phase runs after `public-git` (the tag has to exist on the
public repo before a release can hang off it) and before `post-verify`. It
builds `packaging/mcpb/build.sh` **from the export tree**, then attaches
`brainiac.mcpb` to a GitHub release at `v<X.Y.Z>` on the public repo.

**Why it exists:** `docs/install/README.md` Path G told Chat-tab users to
download the bundle "from a release", and the public repo had **no releases at
all, for any version** — so the only way to get one was to hand-build and email
it (which is exactly what happened on 2026-07-31). The `.mcpb` is a few-KB Node
stdio shim, byte-identical on macOS and Windows; there was never a per-user
build to do.

Two properties make it a gate rather than a copy step:

- **The handshake runs against the just-published engine**, not the operator's
  installed one. The phase installs `brainiac-cli[mcp]==<version>` from PyPI
  into a throwaway venv and puts it first on `PATH`, so `build.sh`'s MCP
  `initialize`/`list_tools` check proves the shipping bundle talks to the
  shipping engine. Its first real run **immediately caught a live bug**: the
  `[mcp]` extra was pinned `mcp>=1.0`, which resolves to `mcp 2.0.0`, which
  deleted `mcp.server.fastmcp` — so `brain-mcp` died at startup on every fresh
  install and the whole Chat-tab path was broken in the wild. The pin is now
  `mcp>=1.0,<2` (`tests/test_publish_public.py` guards it).
- **The published asset is downloaded back and sha256-compared** to what was
  built. A release that exists is not evidence the right bytes are on it.

Resume-safe: if the release already exists (a run that died after creating it),
the asset is re-uploaded with `--clobber` instead of failing.

---

## Summary — the full pipeline in one sequence

```
tools/release.py set X.Y.Z   (or bump)      # SSOT + CHANGELOG + monotonic-version guard (ADR-0005 Ruling 5, GV-01)
package_clients.py --validate-only          # lockstep gate + monotonic-version gate
git status --porcelain                      # tree clean check
git commit ...                              # ONE release commit
grep '^version' pyproject.toml              # assert version on HEAD
git tag -a vX.Y.Z ...                       # LOCAL tag, never pushed
export_cleanroom.py --output <scratch>      # dry-run export
contamination scan (denylist) over export (hard gate) + _evidence/ (informational, never ships)
install-from-export smoke test              # marketplace add + install + search
[HUMAN] run §7.10 tools/publish_public.py with §10 pilot approval and withdrawal state
```

**One-command wrapper (GV-02):** `tools/publish_release.py` runs the
scriptable middle of this sequence (package validate → export →
contamination scan → optional local tag) as a single command with one
pass/fail — still stopping before the human publish step:

```
python3 tools/publish_release.py --check                                    # gates only, no scan/tag
python3 tools/publish_release.py --denylist ~/brainiac-release-groundtruth.txt          # + hard contamination gate
python3 tools/publish_release.py --denylist ~/brainiac-release-groundtruth.txt --tag    # + cut the local vX.Y.Z tag
```

It never touches the disabled remote and never pushes — Step 8's human act
is unchanged. `tools/release.py`'s own monotonic-version guard (GV-01) fires
first, at the `set`/`bump` step, before any of the above ever runs.

**Publish → consume, the full loop, cross-checked end-to-end (dry-run):**
`tools/publish_release.py --check` (publish side, this session's evidence:
`_evidence/update/monotonic-guard.txt` covers the guard;
`tests/test_cleanroom_export_smoke.py` covers the exported tree staging a
zero-install VM that reports the correct version) feeds exactly the same
exported tree `tests/test_export_cleanroom.py` and
`tests/test_cleanroom_export_smoke.py` assert on; the consume side
(§7.5 above, `src/brain/update.py` `run_update()`) always refreshes the
marketplace before reading any version-comparison state. The two ends meet
at the version SSOT: what `publish_release.py` validates as
`pyproject.toml`'s version is the exact value `/brainiac-update`'s
before/after table and `brain doctor` report on the consumer side.

---

## Appendix — single-writer lock upgrade (INT-05, added 2026-08-02)

**RESTAGE THE PINNED ENGINE FIRST. This is an ordered release step, not a
recommendation.** INT-05 moved the single-writer lock off the Cowork mount
(`<vault>/.brain/writer.lock` → `config.host_lock_dir()/writer-<slug8>.lock`).
This host runs two engines — the hourly launchd job on a `BRAIN_BIN`-pinned
staged build, a hand-run `brain` off `PATH` — and they only exclude each other
once BOTH resolve the same off-mount lock. While one lane is still on the old
build it locks the old mount path and the other locks the host path; `flock` on
two different files excludes nothing, so two writers hit one sqlite index and
the corruption is silent (no error, no defect row — you find it in a later
rebuild).

A compat lock — the new engine also taking the old mount path — was written for
this and then removed: a lock file on the VM-writable mount cannot provide
exclusion at all (unlink the locked inode, drop a replacement at the same name,
and the next holder flocks a different file), and it put the lock acquisition's
`os.ftruncate` behind a name a VM could replace with a symlink. Ordering is the
real control.

The order, per host, per release that crosses this boundary:

1. **Restage the launchd-pinned engine to the new build FIRST** — repoint
   `BRAIN_BIN` at the new path, keeping the previous plist as a `.bak`, then
   `launchctl bootout` + `bootstrap` the job.
2. **Verify by RUNNING it, not by reading the plist** — trigger the job and
   confirm with `ps` that the job's own child process is executing the NEW
   `brain` path. A plist that names the right binary proves nothing about what
   the running job resolved (this is exactly how one lane sat three weeks stale).
3. **Only then use the new engine from `PATH`** (and confirm `which brain` /
   `brain --version` agree with the restaged lane).

If the order is violated, nothing fails loudly — the two lanes simply stop
excluding each other for the length of the window.

Two further consequences for the release process:

- **A mixed-version window is not covered by code.** An un-restaged old engine
  takes only the old mount lock and is therefore NOT excluded, however new the
  other lane is. Shorten the window; do not rely on the engine to close it.
- **`$BRAIN_INDEX_DIR` is host-wide configuration.** It must be identical in
  every context that writes a given vault. A context that sets it differently
  is writing a different index (and takes that index's lock), which is
  consistent but is not what an operator who set it in one shell expects.

**Attachment ingest in-flight at upgrade time: the CLAIM STORE needs no manual
drain, the HELD bucket does.** The pre-INT-04 claim store
(`<vault>/.brain/ingest-provenance.json`) is consumed by the first drain after
the upgrade: any inbox file it covers is REFUSED (`approved_anchor_missing`,
with a defect row) rather than ingested unanchored at `Internal`, and the store
is deleted. Re-accept those attachments; the payloads are intact in
`vault/inbox/_quarantine/`.

**Two in-flight buckets DO need an operator, and neither is self-healing**
(corrected 2026-08-02 — an earlier version of this appendix said "needs no
manual drain" full stop, which was true of the claim store and false of these):

- an attachment sitting in the auto-capture **held** state at upgrade time has
  no `cos_attachment_hold/v1` authorization (or, after round 3, one with no
  signed destination name), so every hourly run logs
  `attachment-release-unauthorized` and it is never released. Nothing returns
  it to `pending`; `expire_proposals` moves it aside at its TTL, so an
  owner-accepted capture is lost after N defect rows if nobody looks;
- an **open owner batch** signed before round 3 carries no `candidates[].name`,
  so accepting it refuses each attachment (`no host-protected destination
  name`, filed under `invalid`). That one IS self-healing: the attachment stays
  in quarantine and rejoins the next batch, which binds the name.

After upgrading, grep the defect ledger for `attachment-release-unauthorized`
(`brain cos-hold list` covers the note-lane holds only, not the attachment
quarantine) and re-propose anything in that bucket through the owner queue.
