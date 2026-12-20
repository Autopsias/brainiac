# Optional Remote MCP Access — Security and Trial Requirements (ACCESS-01)

Cloud or remote MCP access stays optional, disabled by default, and separate from local Brainiac vaults.
A team can evaluate a managed connector in an isolated test sandbox without exposing a personal vault, changing local setup, or registering any public service.

## 1. Scope and isolation boundary

- **Test-only sandbox:** The Streamable HTTP evaluation harness lives exclusively under `tests/fixtures/mcp_remote/` and runs over an in-memory ASGI transport (`httpx.ASGITransport`). It binds no TCP port, opens no public listener, and is excluded from the distributed package by `tools/export_cleanroom.py` (`tests/` prefix).
- **Local workflows stay independent:** Shell clients (`brain` CLI) and local stdio `brain-mcp` brokers require no cloud account, no remote listener, and no network path.
- **Explicit route classes:**
  - `PUBLIC_STATIC_ROUTES` (`GET /.well-known/mcp-server-card.json` only): optional, anonymous, static capabilities only (`server_name`, `transport`, `protocol_versions`, `auth_required`, `capabilities`). Never exposes vault IDs, note titles, caller subjects, or file paths. Returns identical bytes across identities and vaults.
  - All other routes (`POST /mcp` and any non-card path): protected. Every request requires valid authorization, origin validation, request size/rate limits, vault binding, and fail-closed audit logging before any response body is returned.

## 2. Separation of network access, admin approval, and note permission

Network reachability, organization admin approval, and note-level classification are three independent gates.
Passing one gate never widens another:

1. **Network access (private tunnels / origin allowlist):** A private tunnel or allowed `Origin` only permits the HTTP request to reach the endpoint. It grants zero identity or vault access.
2. **Admin approval (organization roles / connector inventory):** An approved org role (`org_role`) and connector allowlist entry permit the caller to invoke the remote connector. Revoking the role denies the next request immediately (`role_revoked`).
3. **Note permission (`max_tier` and vault mapping):** Each caller maps to exactly one vault (`principal_vault_map`) and one classification ceiling (`principal_tier_map`, e.g., `Internal`). A caller with valid network access and an approved org role still cannot read `MNPI` notes above their tier (`withheld_count` increments; `get` returns `null`).

## 3. Enterprise and managed-client requirements

Record and verify each operational requirement before any future external trial:

| Area | Requirement |
|---|---|
| **Remote API use** | Use Streamable HTTP (`MCP-Protocol-Version: 2025-11-25`) over TLS only. Reject token passthrough (mismatched `resource` claim or `X-Forwarded-Authorization` / `X-Upstream-Authorization` headers). |
| **Terminal registration** | Shell clients (`claude`, `codex`, `brain` CLI) do not register remote connectors by default. Any future terminal registration must be explicit, per-workspace, and revocable without affecting local `brain` CLI commands. |
| **Duplicate connections** | Do not attach both a local stdio `brain-mcp` broker and a remote connector to the same vault simultaneously without single-writer coordination. Keep remote trials on dedicated synthetic or isolated vaults. |
| **Managed Desktop** | Managed Desktop deployments enforce organization policy on which connectors appear. Local personal vaults stay outside managed connector configs. |
| **Directory review** | Submitting to any public or enterprise connector directory requires a separate security review, a static-only server card, and explicit owner sign-off. No directory submission is part of this plan. |
| **Connector inventory** | Maintain an explicit inventory of enabled connectors, bound vaults, issuer URLs, and owners so any trial connector can be audited and decommissioned. |
| **Organization roles** | Bind connector access to explicit organization roles (`allowed_roles`) checked on every request. Role removal takes effect immediately without waiting for token expiry. |
| **Managed authorization** | Reuse an established, maintained OAuth/JWT implementation (`PyJWT` + MCP `TokenVerifier`). Verify `iss`, `aud`, RFC 8707 `resource`, `scope`, `exp`, `jti`/`sub` revocation, and individual `vault_id` mapping on every request. |
| **Private tunnels** | Treat private tunnels (VPN, tailnet, or enterprise ingress) as transport isolation only — never as a substitute for per-request JWT verification, origin checks, rate limits, and fail-closed audit. |

## 4. Independent authorization for a future external trial — and how to disable it

Before running any external trial outside the local test sandbox:

1. **Independent authorization:** Obtain explicit written owner and security approval covering the identity provider (`iss`), canonical resource URI (`resource`), allowed origins, per-caller vault mapping, classification ceiling (`max_tier`), and audit log retention target.
2. **Pre-trial verification:** Confirm `tests/test_mcp_remote_access.py` passes, `tools/export_cleanroom.py` excludes test fixtures, and no personal vault path is referenced in the trial configuration.
3. **How to disable immediately:**
   - Set `RemoteSandboxConfig.enabled = False` (or stop the trial process / remove the connector from the managed Desktop inventory).
   - When disabled, all routes (including `/.well-known/mcp-server-card.json` and `/mcp`) return `503 service_disabled`.
   - Revoke active trial roles (`revoked_roles`) or token IDs (`revoked_jtis`) at the identity provider.
   - Local `brain` CLI and local stdio `brain-mcp` workflows continue working offline with zero changes.

## 5. Native file transfers and outbound export rules (TRANSFER-01)

Isolated transfer tests live in `tests/fixtures/mcp_remote/transfers.py` and `tests/fixtures/mcp_remote/exports.py` (never distributed) and enforce the same host intake rules as local copies:

- **Client policy separation:** Claude connector directory and approved-host checks stay separate from managed Desktop HTTP policy. ChatGPT Apps `fileParams` stay separate from Codex. Clients without the published experimental extension (`io.modelcontextprotocol/file-transfer`) receive explicit export and local copy instructions.
- **Scoped references and possession:** Accept only short-lived provider references bound to one caller, vault, and purpose, resolved through a trusted adapter. Reject arbitrary URLs, unapproved redirects, identity changes, invalid media types, oversize streams, expired links, and digest mismatches. A bare cloud file identifier alone never proves possession or import. Never log temporary URLs.
- **Inline and staged uploads:** Enforce `maxInlineBytes` across all decoded files in an inline batch and per-file limits. For staged uploads, check access and quota before issuing private one-use targets and single-use `requestState` bound to tool, arguments, caller, vault, and targets. Reauthorize on the second call, verify all bytes and digests before atomic finalization, reject replay/partial/tampered/concurrent retries, expire abandoned staging, and never index before finalization.
- **Outbound delivery and reclassification:** Keep outbound delivery off by default except for explicitly authorized test fixtures. Recheck access and live classification on every single-download redemption. Block `Restricted`, `MNPI`, and missing or unknown classifications across downloads, derivatives, image previews, Messages API image blocks, and previously issued links after reclassification. Strip sensitive metadata from permitted image previews.
