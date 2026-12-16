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
The desk reports both versions and suggests a convenient restart if the running code differs from the installed code.

## Hourly updates

If PyPI returns 404 for the release listing, the engine keeps its current guides and checks again on the next eligible run.
It still checks the publisher and the file digest before installation. Other verification failures still alert the owner.
The maintenance process keeps its lock while the newly installed engine finishes staging and checks the result.
This avoids a second maintenance run that would stop at the lock and leave the old hold in place.
The engine skips a scheduled job refresh only when the job files and their installation paths match the saved copy.
Changed or uncertain job definitions still require an attended refresh.

## Alternatives rejected

- **Marketplace sync alone.** [Automatic sync](https://claude.com/docs/plugins/overview) is useful for plugin changes.
  Anthropic gives no interval for personal accounts. Server delays can leave an older guide in place.
- **Write into Cowork's plugin folder.** Cowork owns that cache and can replace the files.
  Local edits bypass the supported installation process and cannot guarantee which copy a new session uses.
