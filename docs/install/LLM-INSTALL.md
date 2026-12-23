# LLM-INSTALL.md — Brainiac install runbook for AI assistants

> **You run every command; the human types none.** If the human or the operating
system denies access (a permission prompt, a key store, a folder), stop that
step, say what was not done, and do not look for another way in.

**You are an AI assistant with shell access, and a human asked you to
> install Brainiac.** This file is your complete instruction set. Follow it
> top to bottom. Do not improvise alternative install methods; do not skip
> verification gates. Everything here is verified against the shipped code.

**Prime directive: detect, don't ask.** You may ask the human ONLY the
questions in §Q. Every other fact
you need — OS, shell, whether you're sandboxed, network, an existing install
— you can and must detect yourself.

---

## Q · The ONLY questions you may ask (verbatim, when their trigger hits)

| # | Trigger | Question |
|---|---|---|
| Q1 | always (unless already told) | "Where should your brain live? Give me a folder — I'll use `<folder>/vault`. (Default: `~/brainiac-workspace`)" |
| C1 | always, before the first write (see §C) | "Go ahead with these changes? [yes/no]" |
| C2 | macOS, with C1 | "Weekly synthesis runs a model every Sunday and can cost money. Turn it on? [yes/no]" If `~/Library/LaunchAgents/com.brainiac.synthesis.plist` exists: "A weekly synthesis job is already on for this Mac. It will also cover this vault and can cost money. OK? [yes/no]" |
| C3 | with C1 | "Download the ~563 MB search model now, or later? [now/later]" |
| C4 | an old key is found (§5) | "An older Brainiac key is in your system's key store. Setup would copy it into a key file; the old entry stays unchanged. Copy it? [yes/no]" |
| Q2 | the chosen folder is already a vault with notes | "That vault already has notes. Index them where they are, or use a fresh folder? [index / fresh-folder]" |
| C5 | the human has a plain folder of notes to bring in (§4) | "Import copies your notes into the vault; the originals stay as they are. Each copy is labelled `Internal` (emails `MNPI`) unless its own header says something higher, which it keeps. Claude Desktop can read the `Internal` ones. Import them? [yes/no]" |
| C6 | Claude Desktop, and notes have no label or one above `Internal` (§6) | "Claude Desktop cannot see notes with no label or a higher one. Let it read every note in this vault? [yes/no]" |
| Q3 | after verification passes | "Do you also use Claude Desktop's Cowork (the Linux-VM sandbox mode) and want this brain available there? [yes/no]" |
| Q5 | after verification passes | "Fill your profile now (about 5 short questions: who you are, the people you work with, the names to keep private, your tone) or later? Until it is filled, the outbound guard has no terms to catch. [now/later]" |

Bundle Q1+C1+C2+C3 into one message, and Q3+Q5 into another. Everything else:
decide from detection and tell the human what you decided in one line each.

## C · Consent — before the first write

Run the §0 probes first (they write nothing). Then show this list and ask C1:

- **Installed:** the engine (Python packages from PyPI) and the search model, a
  download of about 563 MB.
- **Written:** `<folder>` (your vault); an audit signing key file; a
  session-start hook or client settings for the assistant you use
  (`CLAUDE.md`, `AGENTS.md`, `.gemini/settings.json`, the Claude Desktop
  config, or the `brainiac-kernel` plugin).
- **Scheduled jobs:** an hourly maintenance task (`com.brainiac.nightly.<id>`,
  on Windows `brain-daily-brief-<id>`) and, on macOS, a weekly synthesis task
  (`com.brainiac.synthesis`, Sunday 08:00).

**C1 = no:** stop and change nothing. **C2** needs its own yes. No job yet:
without a yes, put `BRAIN_SYNTHESIS=off` directly before `brain` in every
`brain init` below; with one, `BRAIN_SYNTHESIS=on`. Job already there: set no
variable; on a no, set up nothing, unless the human also says yes to turning the
job off for every vault. **C3 = later:** set `BRAIN_EMBEDDER=hash` on every
`brain init`, `brain rebuild` and `brain search` below (macOS or Linux: directly
before the word `brain`; Windows PowerShell: `$env:BRAIN_EMBEDDER='hash';`
before the line). Search then matches words only, and the download starts at the
next `brain sync`, which the hourly task runs.

## 0 · Detect your execution context (before ANY install command)

Run these probes and branch:

```bash
uname -s 2>/dev/null || echo Windows      # OS
echo $HOME; whoami                        # real user?
```

- **You are sandboxed** (Cowork, a cloud agent, a container — anything where
  commands do NOT run on the human's own machine): **STOP. Do not install
  anything** — it would be wiped and never reach their PATH. Print the §1
  commands as a copy-paste block for the human's own terminal, then guide
  them and verify from their pasted output. (Cowork users: after the host
  install is done by a host-side assistant, the Cowork leg is set up with
  `/brainiac-cowork-setup` — see `cowork.md`.)
- **You are Claude Code running on the host:** prefer the plugin path (§2) —
  it bundles lifecycle management. The script path (§1) also works.
- **Any other assistant with real host shell access** (Codex, Gemini CLI,
  etc.): use the script path (§1).
- **Already installed?** `command -v brain && brain doctor --json` — if
  healthy, skip to §4 (vault setup). Consent (§C) still applies.

## 1 · Install the engine — script path (macOS / Linux)

```bash
(
  d="$(mktemp -d)" && trap 'rm -rf "$d"' EXIT &&
  curl -fsSL https://raw.githubusercontent.com/Autopsias/brainiac/v0.28.1/install.sh -o "$d/install.sh" &&
  printf '%s  %s\n' '74347af8ea8684fd49d44688a6bd9d12103e43a61c6bacb60c9a7608254374f2' "$d/install.sh" | (if command -v shasum >/dev/null 2>&1; then shasum -a 256 -c -; else sha256sum -c -; fi) &&
  bash "$d/install.sh"
)
```

Installs `brainiac-cli[mcp]` from PyPI trying `uv tool install` → `pipx` →
`pip install --user` (first success wins; it reports the channel). **No model
download happens now** — install never blocks on the network beyond PyPI.

**The machine does not need Python.** If there is no usable `python3` and no
`uv`, the script fetches `uv` from `astral.sh` (a self-contained binary that
needs no Python) and installs through it, letting uv download its own CPython
3.12. It says so before doing it. If the human objects to that download, re-run
with `--no-uv-bootstrap` (`-NoUvBootstrap` on Windows) and it names both fixes
instead. Do NOT tell a human to "install Python first" — that advice is stale.

**Windows (PowerShell, no WSL):**

```powershell
$d = Join-Path ([System.IO.Path]::GetTempPath()) ("brainiac-" + [System.Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $d -ErrorAction Stop | Out-Null
try {
  $f = Join-Path $d 'install.ps1'
  irm https://raw.githubusercontent.com/Autopsias/brainiac/v0.28.1/install.ps1 -OutFile $f -ErrorAction Stop
  if ((Get-FileHash -Path $f -Algorithm SHA256).Hash.ToLower() -ne '9ea18511c763f58529e6a8fc561fd1d803a413178a3413ad06470f683c00b2ea') { throw 'Checksum mismatch' }
  powershell -ExecutionPolicy Bypass -File $f
  if ($LASTEXITCODE -ne 0) { throw "Installer failed ($LASTEXITCODE)" }
} finally { Remove-Item -Recurse -Force $d }
```

If it reports a PATH update, tell the human to open a NEW terminal (or open a
new shell yourself) before the next step.

**GATE 1:** `brain --version` prints a version. If `command not found`:
re-check PATH (`uv tool` installs to `~/.local/bin`; Windows needs the new
terminal). Do not proceed until this passes.

## 2 · Install the engine — Claude Code plugin path (preferred inside Claude Code)

```text
/plugin install brainiac-manager --marketplace Autopsias/brainiac
/brainiac-install <workspace>          # does §1+§4+§5+§6 in one command
```

The first line adds the marketplace and installs the plugin in one step. It needs
Claude Code 2.1.275 or later. On an older version, run
`/plugin marketplace add Autopsias/brainiac`, then
`/plugin install brainiac-manager@brainiac`.

If `/brainiac-install` completed successfully, skip to §7 — it already
initialized the vault, registered maintenance, and provisioned the audit key.
Offline / no-GitHub fallback: `git clone https://github.com/Autopsias/brainiac.git ~/brainiac`
then `/plugin marketplace add ~/brainiac`, or `~/brainiac/install.sh --dev`.

## 3 · No network to PyPI at all? (rare)

`git clone https://github.com/Autopsias/brainiac.git ~/brainiac && ~/brainiac/install.sh --dev`
— editable install; builds a lexical-only index of the bundled sample vault
(`BRAIN_EMBEDDER=hash`), zero model download. If even the clone is
impossible, stop and tell the human what network access is required.

## 4 · Create / attach the vault (ask Q1 now if you haven't)

Set the vault path for every command: `export BRAIN_VAULT=<folder>/vault`
(PowerShell: `$env:BRAIN_VAULT='<folder>\vault'`).

**First do the old-key check in §5.** `brain init` imports an old key by
itself when no key file exists.

```bash
brain init --full --apply
```

Branch on what the folder was:

- **Empty / new folder** → this scaffolds + seeds 3 sample notes + **indexes
  them**. Done — searchable immediately.
- **Folder is already a vault with notes** → `init` scaffolds but
  **deliberately skips indexing a non-empty vault**. Ask Q2, then:
  - *index* → `brain rebuild` (REQUIRED — without it the first search returns
    nothing). A Markdown file with no `---` header block is not read: if
    `indexed` is lower than the number of notes, say how many are missing.
  - *fresh-folder* → re-ask Q1 with a different path.
- **A plain folder of notes** → it cannot be `<folder>`: its notes would sit
  outside the vault. Keep `<folder>` separate. Import keeps a file's own
  label when it is higher than `Internal` (an unknown label counts as `MNPI`),
  so name every file whose header says `Confidential`, `Restricted` or `MNPI`:
  Claude Desktop at `Internal` will not see them. Then ask C5. On a yes: `brain init --full
  --import-from <that-folder> --yes`, then `brain rebuild`. Name every
  quarantined file.

**GATE 2:** `brain search "welcome" --json` (fresh vault) or a term you KNOW
is in their notes (existing vault) returns JSON hits with `classification`
tiers and an `egress` block. Empty results on a non-empty vault ⇒ you skipped
`brain rebuild` — run it, retest. Do not proceed until this passes.

## 5 · Register the hourly maintenance task

**Old-key check, BEFORE §4's `brain init`:** run `brain keystore status --json`.
It reads and imports nothing. If `signing.legacy` is `"legacy-only"`, ask
C4. It needs its own yes; C1 does not cover it. **C4 = no**, or the answer is
`"unreadable"`: stop. Run no `brain init`, `provision-local`, `audit-key` or
`keystore migrate`, and report the vault as not set up.

- The plugin path already did this. The script path on macOS/Linux registers
  it during `brain init --full`; **verify, never assume**:
  `brain doctor --check-registry` — it must show the maintenance task
  covering this vault (`com.brainiac.nightly.<id>` on macOS,
  `brain-daily-brief-<id>` on Windows).
- **Windows:** the umbrella task needs the explicit step
  `.\scripts\install-brief-windows.ps1 -VaultPath <folder>\vault` (from a repo
  clone). The weekly `brain-synthesis` task is NOT auto-registered on Windows
  — say so in your report; do not silently skip it.
- If the registrar reports a **missing audit signing key** (the install refuses,
  exit 3, until a usable key file exists): run `brain audit-key` on a new host,
  or `brain keystore migrate` where a key already exists (OS key store, plist PEM
  or key command) — only after a yes to C4. Tell the human in ONE sentence what the key does (signs every
  committed note so the write history is tamper-evident), let them approve any OS
  prompt, never print the key, and advise an offline copy of the key files.
  Check with `brain keystore status`.

**GATE 3:** `brain status` runs clean and reports snapshot + pending-draft
state; `brain doctor` has no FAIL lines.

## 6 · Wire the human's AI clients

For each client the human actually uses (you usually know which one YOU are),
run this with the folder from Q1. `--client` is required:

```bash
brain --vault <folder>/vault connect --client claude-code --target <folder> --yes
brain --vault <folder>/vault connect --client codex --target <folder> --yes
brain --vault <folder>/vault connect --client gemini --target <folder> --yes
brain --vault <folder>/vault connect --client claude-desktop --max-tier Internal --yes
```

With `Internal`, Claude Desktop sees only notes labelled `Public` or `Internal`;
a note with no label counts as `MNPI`. Check what it will see with
`brain search "<word>" --max-tier Internal --json`. If notes are hidden, ask C6.
On a yes, run the same `connect` line with `--max-tier MNPI`; on a no, change
nothing and report that Claude Desktop cannot see them.

A second vault in Claude Desktop needs its own server name: add
`--name brainiac-<folder>`. Claude Desktop's *chat* tab (can't run a shell) can
instead use the `.mcpb` bundle: Settings → Extensions. Pick one, never both.

**GATE 4 — read through the client.** In `<folder>`, with no `BRAIN_VAULT` set
(the folder alone picks the vault):

```bash
cd <folder> && env -u BRAIN_VAULT brain search "welcome" --json
```

```powershell
Set-Location <folder>; Remove-Item Env:BRAIN_VAULT -ErrorAction SilentlyContinue; brain search "welcome" --json
```

For a new vault, the hits must include `welcome-to-your-second-brain`. For
existing notes, search a word one of them holds. Pass only when that note is a
hit and `brain get <id> --json` shows its text. For Claude Desktop, ask
the human to restart it and ask it "search my brain for welcome". Tell them to
open their assistant in `<folder>`.

## 7 · Ask Q3 + Q5 (one message), then finish

- **C3 = now:** setup already downloaded the model while building the index.
  Run `brain warmup` and check that `brain status` shows `embedder: ready`.
  **later:** say that search matches words only until the next `brain sync`
  downloads the model.
- **Q3 = yes:** run the one command that wires the Cowork half —
  `brain provision-local <vault> --workspace <workspace>` (add
  `--model-dir <path>` if this is the first Brainiac vault on this machine;
  see `docs/install/cowork.md` Quickstart for where to get one). It stages
  the engine + model into the workspace; NOTHING installs inside the
  sandbox. Report each wire's status; if wire 6 (the nightly sweep dir)
  carries a `reload` line, print that `launchctl` line for the human to run
  themselves — it's the one step an unattended process can't take. Then the
  human's only manual steps are adding the workspace folder in Cowork and
  pasting the prompt block from the engine's own `docs/install/cowork-session-prompt.md`
  (never the copy staged at `<workspace>/vault/.brain/routines/`: it sits on the
  Cowork mount, where a Cowork session can rewrite it).
  In Claude Code, `/brainiac-cowork-setup` runs this same command and prints
  everything for you. Full detail: `docs/install/cowork.md`.

- **Q5 = now:** fill the owner overlay at `<vault>/overlay/`, which `brain init`
  scaffolded with template comments only. Ask one question per message and
  accept short answers or "skip":
  1. Name, role, and what you do day to day → `people/roster.md` (first row).
  2. The people you work with most, with their role → `people/roster.md`.
  3. Client, project and codenames to keep private → `keywords/glossary.md`,
     one row each. Put `MNPI` in the Classification column unless the human
     names another tier. Why: a tier in that column LOWERS email ingest from
     its `MNPI` default, so never pick a lower tier yourself.
  4. Acronyms and terms a reader would not know → `keywords/glossary.md`,
     Classification column blank.
  5. Languages, tone, and sign-offs to use or never use → `voice/voice-profile.md`.
  Keep each file's frontmatter, set `updated:` to today, and replace the
  template comments you answered. Then run `brain init --validate-overlay`
  (must print `"valid": true`) and `brain check-egress "<one private term>"`
  (must refuse, exit 6). **Q5 = later:** leave the files as they are and say so
  in the final report.

## 8 · Final report (always, exactly this shape)

Tell the human, in plain language, one line each:

1. Engine version + install channel (`brain --version`, which of uv/pipx/pip).
2. Where their notes live (`<folder>/vault`) and where the index lives
   (per-user app-data dir; it's a disposable cache — `brain rebuild` recreates it).
3. Maintenance: the maintenance task's name + the vault it covers — or exactly
   what was NOT registered and what the human must decide (never silent).
4. Embedder state: `ready` or `pending` (+ what triggers the download).
5. Profile: `filled` (which overlay files) or `empty — the outbound guard
   catches no term until keywords/glossary.md lists the private names`.
6. Three things to ask their assistant next, for example "what do my notes
   say about <topic>?", "save this conversation to my brain", "ingest this
   file". They never run `brain` themselves; the assistant does.
7. Anything you decided on their behalf (one line per decision).

## 9 · Failure playbook

| Symptom | Fix |
|---|---|
| `brain: command not found` after install | new terminal (PATH), or `~/.local/bin` not on PATH — add it |
| first search returns `[]` on a vault with notes | you skipped `brain rebuild` on a non-empty vault (§4) — run it |
| `EmbedderUnavailable` on search | semantic path needs the model: `brain warmup && brain sync`; lexical `brain grep` works meanwhile |
| PyPI unreachable | §3 dev fallback |
| `init --import-from` refused | you're on a VM/sandbox leg — imports are host-only (§0 applies) |
| registrar skipped / no signing key | §5 — provision the key, re-run `brain init --full`; never leave it silent |
| Windows: task not visible | run PowerShell step in §5 from a repo clone; check Task Scheduler for the `brain-daily-brief-<id>` task |

Any other error: show the human the exact error text, fix the root cause,
re-run the gate you were on. Never mark the install done with a failing gate.

---

*Deep references (read only if needed): platform matrix
`docs/install/README.md` · second vault `docs/install/second-vault.md` ·
Cowork `docs/install/cowork.md` · conventions your future sessions must
follow: `AGENTS.md` (read it once after installing — it is the contract).*
