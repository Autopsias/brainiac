# ADR 0018 — Read skill guides from the installed engine

Proposed on 16 December 2026. This changes the skill delivery rules in ADR 0002 and ADR 0005.

## Context

Cowork can report “latest version” while the marketplace still serves an older copy.
Users need routine changes to skill instructions without a second update step.

## Decision

Keep one editable guide per skill in `.claude/skills/`.
The packager copies the complete guides to `.agents/skills/` and the engine package.
It generates the same short pointer for each kernel or extras skill in the plugin and the individual bundle.
The pointer keeps the name and description that select the skill.

In Cowork the pointer calls `skill_guide(name)` on the trusted desk for the current workspace first.
If the connection is ambiguous, it stops.
In Claude Code it runs `brain skill-guide <name>`.
Both routes read the installed guide on each call, including in an existing server process.
Only the text of that guide supplies instructions. The reader accepts known skill names and rejects paths.
It refuses files on a vault or a Cowork mount. Notes, workspace copies and staged bundles cannot supply instructions.
If the guide is unavailable, the skill stops and gives recovery steps.
The manager keeps its full text so that it can install or repair the engine.

## Consequences

Existing users update their plugins once after the engine update and restart Claude Desktop once.
A new invocation then reads the guide that the latest successful engine update installed.
A new skill, a changed description or a changed pointer still requires a plugin update.
A description difference is informational. A version label alone never requires a pointer update.
An older desk reports both versions and suggests a restart if the running code differs from the installed code.
A host desk with automatic activation checks the installed version before each tool call.
If it changes, the desk starts a local process with the same interpreter and vault.
That process must load the expected version from the same package directory.
It uses the full broker, including the permission checks and audit log.
The existing connection keeps its original tool names. New tool names require a new connection.
The desk never repeats a failed write automatically.

## Hourly updates

If PyPI returns 404 for the release listing, the engine keeps its current guides and checks again on the next eligible run.
It still checks the publisher and the file digest before installation. Other verification failures still alert the owner.
The maintenance process keeps its lock while the newly installed engine finishes staging and checks the result.
This avoids a second maintenance run that would stop at the lock and leave the old hold in place.
Installed wheels check PyPI even when the computer also has a development checkout.
Only an editable installation follows the local source version.
## Verified workspace updates

The public release includes a signed list of program files in the Python package.
Each file has a SHA-256 checksum. The package supplies the Ed25519 verification key.
The host checks the publisher and the package digest before installation.
The key protects the separate download. It cannot protect against a compromised publisher.

For a registered Cowork workspace, the host downloads the matching archive from the public GitHub release.
It checks the signature, version, archive size, checksum and every file before replacing any program.
The host keeps one verified download for offline repairs.
The scheduled check compares every required workspace file with the signed list, even when the version stays the same.
A missing or changed file starts a repair. A skipped refresh cannot clear a required repair.
The updater checks existing instructions through the installed guide reader.
A development checkout without a release manifest still uses the local packager.
The host rejects mounted sources and redirected input directories.

The scheduled updater keeps the previous engine and workspace programs through the final checks.
After an interruption, a host record tells the next scheduled run to restore unfinished changes or finish a verified switch.
The first upgrade from an older updater follows its existing engine recovery rules.
Program recovery excludes notes, snapshots, user drafts, models, vendor caches and application settings.
The updater never tries to undo a write to the vault or an external plugin operation.

It retries failed component checks at most once per day, up to three attempts including the first failure.
It checks an existing user plugin on disk after the Claude Code update command.
It never reinstalls a removed plugin, selects a different vault or rewrites Desktop settings to make a check pass.

On macOS, the updater recognizes an existing job by its host configuration and vault path, even after a move.
It refuses ambiguous jobs. A change to the registrar alone can leave a verified hourly job in place.
A changed schedule, a weekly job change or an uncertain result still requires an attended refresh.

## Anthropic connector support, 16 December 2026

[Skills over MCP](https://claude.com/resources/articles/skills-over-mcp-tasks-and-more) can supply names, descriptions and full instructions together.
[Anthropic’s server requirements](https://claude.com/docs/connectors/building/skills) specify MCP revision `2026-07-28` and Streamable HTTP for Claude connectors.
Anthropic also supports local standard input and output in [Claude Code](https://code.claude.com/docs/en/mcp#use-skills-from-mcp-servers).
Claude can request permission before loading a skill. Account and model restrictions apply.

In a test with an empty vault, the installed desk selected protocol `2025-11-25` and rejected `server/discover` and `skills/list`.
Keep the local desk and the short plugin instructions. Recheck when Claude Desktop documents local support and the installed server can advertise skills.
The [managed file transfer feature](https://claude.com/changelog/desktop-3p-mcp-file-transfers) moves files during a session. It does not update the installed engine.

## Alternatives rejected

- **Marketplace sync alone.** [Automatic sync](https://claude.com/docs/plugins/overview) is useful for plugin changes.
  Anthropic gives no interval for personal accounts. Server delays can leave an older guide in place.
- **Write into Cowork's plugin folder.** Cowork owns that cache and can replace the files.
  Local edits bypass the supported installation process and cannot guarantee which copy a new session uses.
