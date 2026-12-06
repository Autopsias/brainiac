# Security Policy

## Reporting a vulnerability

Report suspected vulnerabilities privately via GitHub's **private
vulnerability reporting** on this repository (Security tab → "Report a
vulnerability") rather than opening a public issue. Include repro steps,
affected version/commit, and impact. This is a small, single-maintainer
project — expect an acknowledgement, not an SLA; there is no bug bounty.

## Supported versions

Public releases are tagged `v<semver>` on this repository and published to
PyPI as `brainiac-cli`; versioning follows `pyproject.toml`'s
`[project].version` and `CHANGELOG.md`. Only the **latest tagged release**
is supported — there is no back-porting of fixes to older tags. Each release
is produced via the clean-room export described in
`docs/adr/0001-publish-via-clean-room-export.md`.

## Audit-key rotation runbook

The audit chain (`src/brain/audit.py`) is signed with a single Ed25519 key,
held in an owner-only key file under the app-data folder
(`docs/adr/0017-os-independent-key-store.md`; `$BRAIN_AUDIT_KEY_PEM` and
`$BRAIN_AUDIT_KEY_CMD` still come first outside managed mode). Signing fails
closed when no key resolves. `brain verify-audit` verifies the chain **under the
key currently resolvable**; there is no cross-signing or old-to-new key-boundary
verification.

**The earlier rotation procedure is withdrawn for file-backed hosts.** One key
file serves every vault chain on the host, and the key store refuses to
overwrite a key. Do not replace or delete the key file by hand: every existing
chain would stop verifying. Key rotation was outside the plan that introduced
the key file and needs its own design.
