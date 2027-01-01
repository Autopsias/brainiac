---
name: publish-release
description: "Cut and publicly publish a new brainiac version end to end — version bump, scoped release commit, local tag, then the guarded pipeline (tools/publish_public.py: clean-worktree export, contamination gates with scanner self-test, TestPyPI → PyPI → public git push, with npm published by CI on the tag) with the owner approving each irreversible act in-session. Triggers: \"publish the release\", \"cut and publish\", \"ship version X.Y.Z publicly\", \"release to PyPI\", \"push the new version to the public repo\", \"/publish-release\". NOT for local-only version cuts (tools/release.py alone), not for the clean-room export by itself (tools/publish_release.py), and never runs unattended or on a schedule."
disable-model-invocation: true
---

# publish-release — cut and publish a version, gates included

Runs the whole release: version cut → guarded publish → verification, with
the owner approving every irreversible act in-session. Authority for what
each step means: `docs/release-runbook.md` (§2–§3 the cut, §7.10 the
pipeline). This skill sequences them; it never re-defines them.

**Motivating failure (2026-07-29):** v0.19.17 went to PyPI without the
Windows fixes already committed — the tag was cut one commit early, the
export could have leaked a concurrent session's uncommitted work, and the
red Windows CI signal had been read as dependabot noise for six days. The
pipeline closes those classes; this skill makes running it the path of least
resistance.

## Hard rules

- NEVER pass `--confirm` for an act the owner has not approved **in this
  session** via the decision card in step 4. One flag per approved act; there
  is no confirm-everything.
- NEVER stage concurrent work into the release commit — stage the release
  artifacts by name (step 2), even if the tree carries another session's WIP.
- NEVER touch credentials: no reading `~/.pypirc`/`~/.npmrc`, no token
  handling, no `printenv` hunting. If twine/npm/git lack standing auth, their
  own errors say so — report the error and stop; configuring auth is the
  owner's, done outside this skill.
- A failed phase is a finding, not a retry loop: diagnose, fix, resume with
  `--from <phase>` (completed uploads are never re-run).

## Checklist (copy into the session and tick off)

```
[ ] 1. Preflight: ONE interpreter imports pytest+build+twine, tag exists,
       denylist present, [Unreleased] non-empty AND covers every
       public commit since the last tag, WIP identified, security review
       of the changed code recorded
[ ] 2. Cut: release.py bump → scoped commit → local tag
[ ] 3. Verify: pipeline --dry-run (full suite, export, canary, build, CI signal)
[ ] 4. Decision card: owner approves acts (AskUserQuestion, one card, THREE acts)
[ ] 5. Execute: pipeline with --confirm per approved act + --consent-note
[ ] 6. Report: evidence transcript + what is now live where
[ ] 7. Propagate: host, staged workspace, Cowork plugin store, VM leg —
       then verify each moved (a publish updates none of them)
```

## Steps

### 1 · Preflight

**Before anything else, read the open follow-ups** (`python3 ~/.claude/scripts/followup.py list`).
An open item that says "no release before the owner decides" stops the release.

**Run these four assertions FIRST — each one cost a failed run on 2026-08-16.**

```
PY=.venv/bin/python                      # the project env: suite extras + build + twine
$PY -c "import pytest, build, twine, fastembed, ranx"   # must ALL import, from ONE interpreter
git rev-parse --verify refs/tags/v<previous-version>   # last release tag exists; the target tag is checked after the local tag (step 2)
ls ~/brainiac-release-groundtruth.txt    # the denylist
```

- **One interpreter, all three modules.** The pipeline runs the suite AND
  twine with the same `sys.executable`. Homebrew's `python3` has pytest but
  no twine; a bare venv with twine has no pytest. Installing twine into a
  fresh venv "to fix it" swaps a step-7 failure for a step-3 failure. On this
  host the project's `.venv/bin/python` satisfies all of them; since 0.20.56
  `~/.brainiac/venv` lacks the suite extras (fastembed, ranx, ruff) and the
  pipeline refuses it at its gate. Verify, never assume, and invoke the
  pipeline (steps 3 and 5) with it explicitly.
- **Do NOT check `npm whoami`, and never run `npm login`.** The pipeline does
  not publish npm at all: the tag push fires `npm-publish.yml`, which
  publishes over OIDC with no credential and with a provenance attestation.
  If npm is missing at
  the end, the fix is the workflow, not an auth session — `post-verify` prints
  the two `gh` commands.
- **Resolve `--denylist` automatically — never ask the owner for its path.**
  Check `~/brainiac-release-groundtruth.txt` (or `tools/check_client_names.py:denylist_path()`);
  never read or print its contents.
- **Check for concurrent jobs before local deploy or Cowork re-staging.** Run
  `ps -ef | grep -E 'publish_public\.py|brain maintain' | grep -v grep` before
  upgrading `~/.brainiac/venv` or re-staging workspaces so you do not collide
  with an in-flight release or hold-lock `brain maintain` run.
- `CHANGELOG.md` must have real content under `## [Unreleased]` — an empty
  section means there is nothing to release; stop and say so.
- **The changelog must cover every PUBLIC commit since the last tag.** A
  non-empty section is not a complete one: 0.20.40 reached the bump with
  three engine fixes and no line for any of them. List the commits and the
  public files they touch, then match each fix to a changelog line:

  ```
  git log $(git describe --tags --abbrev=0)..HEAD --no-merges --format='%h %s'
  git diff --name-only $(git describe --tags --abbrev=0)..HEAD -- src/ plugins/ packaging/
  ```

  COS-only commits stay out (ADR 0013). Check again right before the bump:
  another session can merge in between, as one did on 2026-09-26.

- **ALWAYS record a security review of the changed code before the tag.** WHY: 0.29.1 went
  public with six faults that a review of its changes found the next day. `release.py tag` and
  the pipeline refuse without the record.
  1. `$PY tools/release_review.py check` names the code files that no review covers.
  2. Review that diff (`git diff <base>..HEAD`): 2 to 4 read-only agents, split by folder. A
     finding counts when it names the file, the input that an attacker controls and the effect.
     The review of 48 files cost about 540,000 tokens (2026-12-29).
  3. Repair each confirmed finding. Review the repair commits too, from the reviewed commit on.
  4. `$PY tools/release_review.py record --base <base> --commit <reviewed commit> --summary
     "<who reviewed, what was found, what was repaired>"`. NEVER record a review that did not run.
- **ALWAYS run a new refusing check on the live host before the tag.** WHY: 0.23.0
  and 0.23.1 went public, then `brain keystore migrate` refused on the owner's host
  ("refusing the signing key: the last entry of …/audit_chain.jsonl is malformed or was
  signed by another key"); the tests had used fixture hosts only. If the release adds a
  check that can refuse the host's own data (a migration, a key import, a validator), run
  its read-only or dry-run form on the live host first and put the output in the step-4
  card. With no such form, the card says "unverified on the live host".
- `git status --short`: identify anything dirty that is NOT release material.
  It stays out of the release commit (Hard rules) — list it to the owner in
  the step-4 card so they know what is deliberately excluded.
- Confirm the previous release's tag exists and the working tree's
  `pyproject.toml` version equals PyPI's latest (the pipeline re-checks this,
  but catching it here saves a full dry-run).
- **Release-promotion variables & build-system parity (0.26.0+):** Confirm
  `Autopsias/brainiac` repo variables `PILOT_APPROVAL_PUBLIC_KEY`,
  `RELEASE_WITHDRAWAL_PUBLIC_KEY`, `RELEASE_WITHDRAWAL_DECISION`, and
  `RELEASE_VERIFIER_SHA` are set (`gh variable list -R Autopsias/brainiac`),
  with `RELEASE_VERIFIER_SHA` pinned to an earlier `main` commit (never the
  candidate tag — CI refuses self-verification). Also confirm
  `pyproject.toml` `[build-system]` pins match `.github/workflows/pypi-publish.yml`
  (mismatch breaks wheel-digest verification).

### 2 · Cut the version

```
python3 tools/release.py bump patch        # or: bump minor | set X.Y.Z
```

Stage ONLY the bump artifacts, by name (never `git add -A`):
`pyproject.toml CHANGELOG.md src/brain/_version.py
packaging/npm/brainiac-install/package.json plugins/*/.claude-plugin/plugin.json .claude/settings.json`
(set `extraKnownMarketplaces.brainiac.source.ref` to `v` plus the new version first; ref-only diff)
plus any `SKILL_VERSION`-stamped `SKILL.md` the packager rewrote
(`git diff --name-only` and take the version-stamp-only ones). Commit as
`release: <X.Y.Z> — <one line from the CHANGELOG>`, then tag:

```
$PY tools/release.py tag -m "brainiac <X.Y.Z> — <one line>"   # refuses without a review record
git rev-parse --verify refs/tags/v<X.Y.Z>   # target tag exists, before the pipeline dry-run
```

### 3 · Verify — the pipeline's dry-run

```
$PY tools/publish_public.py v<X.Y.Z> \
  --denylist ~/brainiac-release-groundtruth.txt --dry-run
```

Runs the full suite in a clean worktree at the tag, the export, both
contamination gates (self-test first), the build, and the Windows CI check,
then stops before anything uploads. Two expected stops and their meanings:

**Start the 12-case Windows test when the install tests (step 4) have built the package, and put its
result in the card** (about 2 hours, about 2 USD on the owner's AWS account; the pipeline's own
Windows check is much shorter):
`uv run --no-project tools/windows_check_aws.py start --work <new folder> --package-file <wheel> --package-sha256 <sha256>`,
then `collect --work <same folder>` until it no longer ends with 75. The wheel and its sha256 are in
`~/.cache/brainiac-release-pilot/<X.Y.Z>/`. *Why:* 0.30.0 reached its card without this test, the owner
asked for it, and it found a wrong exit code in the scheduled jobs.

Before the step-4 card, also run the public CI's semgrep, architecture-invariant, and type-diagnostic checks on the tag (the pipeline does not): `semgrep --config p/python --config p/secrets --config p/github-actions --timeout 30 --error --skip-unknown-extensions src tools scripts .github packaging`, `$PY tools/check_architecture_invariants.py --final --require-zero-sys-path`, and `uvx ty check --output-format concise src/brain` (must report `<= 19` diagnostics; `check_architecture_invariants.py` alone only reads the existing `.type-exceptions` file and does not run `ty`). A finding in any of them is a stop. *Why:* v0.20.50–v0.20.53 went public with a red semgrep check, and v0.26.1 and v0.27.0 went public with `lint.yml` red on `> 19` type diagnostics.

- **Contamination hits** — scrub the named class in the tracked files,
  re-commit, re-tag (delete + recreate the LOCAL tag), re-run step 3.
- **Windows CI red/unreachable** — read the linked run log first. Only if
  the failure is demonstrably unrelated to the matrix job (or IS the bug
  this release fixes) does it become an `--accept-windows-ci "<reason>"`;
  put the same reason in the step-4 card.

### 4 · The decision card — one AskUserQuestion

Present ONE card carrying: the dry-run's verified summary (verbatim from the
gate output), anything excluded from the release commit (step 1), any
Windows-CI acceptance reason, and the acts as a multi-select.

**There are THREE gated acts, plus the acceptance waiver when the 55 receipts do
not exist: ask for all four on the same card.** The acts: `testpypi`, `public-git`, `release-asset`
(there is no separate `pypi` upload phase — pushing the tag fires OIDC
publishing for both PyPI and npm). Include `release-asset` explicitly — omitting it
stops the run near the end needing a second, separate approval (measured
2026-08-16) — and say what it carries: it attaches assets to the GitHub
release that CI already created on the tag push, and it has failed since
v0.20.5 on the mcpb handshake gate, so the owner is approving something with
a known failure history, not a formality.

**Run the three install tests before the card, and sign only after the yes.**
`$PY tools/release_pilot.py test v<X.Y.Z> --denylist ~/brainiac-release-groundtruth.txt`
builds the exact files and runs `clean_install`, `previous_version_upgrade` and
`recovery`; put its result in the card. After the owner's yes,
`$PY tools/release_pilot.py sign v<X.Y.Z> --consent-note "<yes, date, decision>"`
writes the approval that step 5 needs. NEVER write these scripts by hand.
ALWAYS run `test`, `sign` and the step 5 publish from the SAME release worktree: each checkout
keeps its own signed workspace files in `dist/workspace-releases/`, so another checkout builds
other bytes and the approval is refused (2026-12-29, 0.29.1).

**Name in the card every CVE that the `known vulnerabilities` line of the dry run
lists, and each alert of its `critical and high GitHub alerts` line.** Say for each whether
an installed copy contains the package. A CVE with a fix stops the run;
`--accept-known-vulnerability` needs the owner's yes. *Why:* the 0.28.3 card left out a
critical orjson alert, and the owner read about it after the release was public.

**Say what `public-git` now also does.** Pushing the tag fires both
`pypi-publish.yml` (`brainiac-cli` on PyPI) and `npm-publish.yml`
(`brainiac-install` on npm) over OIDC — both versions are permanent. The pipeline's
gate text says this; the card must too, or the owner is approving a
consequence they were not shown.

The owner's selection is the consent — record their exact wording if they add
notes, and pass one `--confirm` per selected act. If they approve a subset
now and the rest later, that later approval is its own card and its own
`--consent-note`; never widen an earlier note to cover a new act.

### 5 · Execute

First check that no other run of this tag is under way:
`pgrep -fl 'publish_public.py v<X.Y.Z>'` must print nothing. If it prints a
run, stop and wait for it; do not start a second one. *Why:* on 2026-11-22
two sessions ran v0.20.56 at the same time; the second stopped at the
public-git gate ("public clone shows no changes") after re-running TestPyPI.

```
$PY tools/publish_public.py v<X.Y.Z> \
  --denylist ~/brainiac-release-groundtruth.txt \
  --from testpypi \
  --pilot-approval ~/.brainiac/release-keys/pilot-approval-<X.Y.Z>.json \
  --pilot-approval-pubkey ~/.brainiac/release-keys/pilot-approval.pub \
  --withdrawal-pubkey ~/.brainiac/release-keys/release-withdrawal.pub \
  --withdrawal-decision ~/.brainiac/release-keys/withdrawal-state.json \
  --confirm <act> [--confirm <act> ...] \
  --consent-note "owner via AskUserQuestion, <date>: <selection summary>" \
  [--acceptance-waiver "<owner-approved waiver reason for routine release>"] \
  [--accept-windows-ci "<reason from step 3>"] \
  [--skip-local-deploy]
```

Never pass `--skip-tests` on a production `public-git` run: `publish_steps.py`
hard-refuses it. Use `--from testpypi` after a passing step-3 `--dry-run` so
`phase_tests` automatically reuses the recorded suite pass for the exact same
commit SHA. For routine releases where the owner waives the full 55-receipt
`PROOF-16` bundle in-session, run the three real macOS pilot scenarios
(`clean_install`, `previous_version_upgrade`, `recovery`) against the canonical
built wheel to generate `pilot-approval-<X.Y.Z>.json` (with
`approved_platforms=["macos"]` and `scope_waiver_reason`) and pass
`--acceptance-waiver` — never park runnable pilot steps on the owner. Pass
`--no-config` to `uv pip install` during pilot venv installs (local `uv`
`exclude-newer` config can hide a freshly published previous version). Never
offer `--skip-tests` for production `public-git` runs
(`tools/publish_steps.py:72-76` refuses it in code; fix any failing test, move
the local tag, and re-run). Add
`--skip-local-deploy` when publishing a prerequisite release
whose host upgrade happens in a separate cutover step. Pass `--confirm` ONLY
for the acts selected in step 4.
If a phase fails midway: report the tool's own error, let the owner fix it
outside the session, then resume with `--from <phase>` plus the still-pending
`--confirm` flags — consent from step 4 carries over within the same session;
a NEW session asks again. Preflight is resume-aware (`expect_published`), so
`--from public-git` does NOT trip the already-on-PyPI guard. A resume also
reuses a suite pass recorded for the SAME commit sha, so the prefix is cheap.

**Auth surfaces the pipeline cannot solve for the owner** — each is the
owner's to hold, and the tool's own error is the report:

- **twine (TestPyPI only)** needs a credential it can find non-interactively
  (`~/.pypirc` section, or keyring). No terminal ⇒ no password prompt; it
  raises `EOFError`. Production PyPI publishes over OIDC on `public-git`.
- **npm needs no auth at all any more** — CI holds it, via OIDC. There is no
  URL to relay and no code to type. `post-verify` waits up to 10 minutes for
  the workflow plus registry lag; if it times out, read and re-fire the
  workflow with the two `gh` commands the error prints.
- **A missing module reads as an auth failure.** Measured 2026-08-16: the run
  died with `No module named twine` on line 1 of its own log, and that was
  diagnosed twice as a credential problem and once as a missing TTY before
  anyone read the first line. Step 1's `import pytest, build, twine` assertion
  exists to make this impossible; if a phase still fails, read the log from
  the TOP — `interactive=True` phases inherit stdout, so the real error is
  there, not in the tail.

### 6 · Report

Lead with what is now live: PyPI version, npm version, public repo tag —
each from the pipeline's own post-verify output, never assumed.

**Check PyPI on the simple index, not the JSON `latest` field.** Measured
2026-08-16: minutes after a successful upload,
`https://pypi.org/pypi/<pkg>/json` still reported `latest: 0.20.11` and
`0.20.13 present: False`, which reads as a failed publish. The authoritative
surfaces agreed the release was live:

```
curl -s https://pypi.org/simple/brainiac-cli/ | grep 0.20.13   # installers read this
curl -s -o /dev/null -w '%{http_code}\n' https://pypi.org/pypi/brainiac-cli/0.20.13/json
```

Likewise, never report an outcome from a harness "task completed" summary —
three times on 2026-08-16 one arrived saying exit 0 while the run's own log
ended `EXIT=1`. Read the log and the transcript.

Read the public checks on the release commit: `gh run list -R Autopsias/brainiac -L 12`. Report any red check and fix it; never call the release done while one is red. Once PyPI, npm, and the GitHub Release are verified live, fixing red `main`-only workflows (`lint`, `supply-chain`, `Skill Mirror Sync`) only needs a commit on `main` — do not cut a new release tag. When fixing `lint` type diagnostics on `main`, also regenerate `.type-exceptions` (`tools/check_types.py --generate-baseline`) in the public clone so the `architecture` job (`--max-type-diagnostics 19`) sees the reduced count.

Link the evidence transcript (`_evidence/releases/publish-<X.Y.Z>.md`). If any
act was declined or failed, state plainly what is NOT published and what the
next command is. Then do step 7 — the release is not finished here.

### 7 · Propagate — publishing updates NOTHING that consumes the release

Publishing moves the public artifacts. Every surface that RUNS the engine is
still on the old version until it is refreshed, and each one hides its
staleness differently. Walk all four (2026-08-16: Cowork sat two releases
behind for a day because only the public half had been done).

| Surface | Refresh | Verify it actually moved |
|---|---|---|
| Host engine + CLI plugins | the pipeline's own deploy phase (below) | `brain --version`; doctor "Host engine venv" row |
| Staged Cowork workspace (engine, model, skills, vendor, AGENTS.md, prompt) | same deploy phase | doctor rows: "Staged workspace", "Staged skill bundles" |
| Cowork plugin store | **no manual step for engine/skill-body updates** (guides load from the engine since v0.25.1); manual refresh inside Cowork only if a cached trigger `name`/`description` changes | full `brain doctor --json` (never truncate with `head`) — check `Desktop/Cowork plugin store` rows |
| Cowork VM leg | picks up the staged workspace | `brain doctor` + `brain status` FROM the VM |

- **ALWAYS install with the pipeline's deploy phase, from the release worktree.** Leave out
  `--skip-local-deploy`. For a later install, run the step 5 command again with
  `--from deploy` and without `--confirm` and `--skip-local-deploy`: it uploads nothing.
- **NEVER run `brain update --engine-src <main checkout>` by hand after a release.** It reads
  the live `master` and an old `dist/`. On 2026-12-27 it put a 0.28.0 program and an
  unreleased commit into both Cowork workspaces of 0.28.3.
- **A VM reporting the new version does not prove the plugin store moved** —
  the VM reads the staged workspace, so it reads new even if the store never
  budged. Check the store's own files.
- Never accept a Cowork "Save and Replace" success toast as evidence: it can
  no-op (Anthropic #46844 / #46836). Re-read the version from the host.
- If the store says "already updated" while the host is newer, the release was
  probably never PUBLISHED — Cowork installs from the marketplace, not from
  this checkout. Re-check the public surfaces before touching Cowork again.

End with: Next / Needs you.
