# At-rest posture — FDE baseline + dormant conditional encryption (SEC-02)

**Date:** 2026-06-27 · Design of record: `_design_profile_a_architecture_v5` §2.

## Baseline (the documented at-rest control): FDE + OS permissions

On a **single-user machine with FileVault/BitLocker on**, broad app/file-level
encryption above full-disk encryption is **over-engineering** (design v5 §2;
maintainer-confirmed: **no off-device sync today**). The documented at-rest control is:

- **Full-disk encryption** — FileVault (macOS) / BitLocker (Windows). This is the
  NIST CSF 2.0 **PR.DS-01** endpoint answer ("use full disk encryption to protect
  data stored on user endpoints").
- **OS file permissions** on the vault + the derived index dir (app-data, not a
  Controlled-Folder-Access path — `brain.config.index_dir`).

FDE protects the bounded threat it names: a **powered-off/locked, lost/stolen**
device. Once logged in, the volume is transparently decrypted — a process running
as the user (including a prompt-injected agent) reads plaintext regardless of FDE.
That exposure is the **egress path**, addressed in `egress-provider-posture.md`,
**not** by encrypting the disk harder.

## The dormant conditional encryption module (`brain.encryption`)

Built, **OFF by default** (`is_enabled()` → False unless `BRAIN_ENCRYPTION=on`).
AES-256-GCM (authenticated). It exists so the flip is a config change, not a
rebuild. The ONE caller that uses it unconditionally is the **off-device backup**
(`brain.backup`, SEC-03) — the one place encryption genuinely matters — which
forces encryption even while the at-rest flag stays off.

### Flip-list — when at-rest app-encryption IS warranted

Encryption stays OFF unless one of these holds (codified in
`brain.encryption.FLIP_LIST`):

1. **Off-device backup or cloud sync** of a decrypted-readable copy
   (iCloud/OneDrive/Dropbox/network share) — the strongest, most common trigger.
2. **Genuinely regulated data** (PCI mandated; MNPI/PII under a flagged regime).
3. **Shared / multi-user machine** (OS permissions are the weak point).
4. **A cyber team contractually mandates** app-level encryption at rest.

When a trigger fires: set `BRAIN_ENCRYPTION=on`, provision the encryption key
(below), and the encryption primitives engage.

## Key custody — owner-only key files (both keys, ADR-0017)

Two distinct keys, same custody discipline, the same on every operating system:

| Key | Purpose | Module | Env override | Key file |
|---|---|---|---|---|
| **Ed25519 signing key** | audit-chain signatures (SEC-03) | `brain.audit` | `BRAIN_AUDIT_KEY_PEM` / `_CMD` | `audit-signing-key.pem` |
| **AES-256 encryption key** | conditional at-rest + off-device backup | `brain.security.encryption` | `BRAIN_ENCRYPTION_KEY` / `_CMD` | `encryption-key.b64` |

Both files live in `<app-data base>/keys/`, with owner-only permissions (POSIX
`0600` in a `0700` folder; an owner-only DACL on Windows).

Resolution order for both, first hit wins: `env PEM/key` → `env CMD` (custody
backends, e.g. `age`-decrypted) → **key file** → **one-time legacy import** →
**fail closed**. A write or encrypt with no resolvable key **refuses** rather than
producing an unsigned or plaintext artifact. An existing key file is final: an
unusable or unprotected file refuses, and is never repaired or overwritten.

- **Legacy import.** Only when no key file exists, Brainiac reads the old macOS
  Keychain or Windows Credential Manager entry once, copies it into the key file
  and returns the key re-read from the file. It never writes the old store and
  never deletes the old entry. `brain keystore migrate` does this attended.
- **Managed mode** (`BRAIN_MANAGED=1`): env values and key commands are never
  read or run. The order is key file → legacy import.
- **Install.** A host install refuses (exit 3) until a usable key file exists:
  run `brain keystore migrate` (existing key) or `brain audit-key` (new host).
- **Check:** `brain keystore status` (`--json`) shows, per key, the source, the
  file, whether it is owner-only and valid, and the key folder. `brain doctor`
  names an unusable key file, a second key folder or a non-file source.

**Honest limit.** A process running as the same user can read the key file, as it
could ask the old OS store in an unlocked session. The file is weaker in three
cases: that process while the keychain is locked or the user is logged out, a
stolen disk without FDE, and OS backups (ADR-0017 §3). The signed-binary Keychain
ACL that would have prompted a foreign binary was never activated (PW-2).

**Recovery.** The key file is in no Brainiac backup. Keep an offline copy of both
key files. Without the signing key, restore refuses a backup that carries a signed
history; without the encryption key, encrypted backups cannot be decrypted.

**OS backups.** Time Machine, Windows File History and Linux home backups copy the
key folder as plain files; `brain keystore status` reports whether the folder is
included. If the backup target is shared or unencrypted, exclude the folder or
encrypt the backup.

## What is NOT done (honest scope)

- App-level encryption of the live vault is **NOT** enabled (no trigger fired;
  maintainer confirmed no off-device sync). The module is dormant by design — not a
  gap.
- Key rotation has no supported procedure (`SECURITY.md`).
