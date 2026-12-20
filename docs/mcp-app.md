# Brainiac MCP Evidence & Receipt View (VIEW-01)

A compatible MCP chat client can display Brainiac decisions, supporting sources, cautions, discovery-only graph hints, and opaque file import receipts inline. Plain-text and shell clients keep the exact same text and structured tool answers without the view.

## How it works

1. **One fixed, versioned resource**: `ui://brainiac/evidence-view/v1` (`text/html;profile=mcp-app`), served from `src/brain/_assets/mcp/evidence-view.v1.html`.
2. **Package integrity verification**: The broker verifies that the asset is a regular non-symlink file inside the installed `brain` package and matches its pinned SHA-256 digest before serving it.
3. **Separate capability checks**:
   - **Inline mode**: Requires the client to advertise `io.modelcontextprotocol/ui` with `mimeTypes` containing `text/html;profile=mcp-app` (and `inline` when `displayModes` is listed).
   - **Expansion**: Enabled only when the client also advertises `fullscreen` in `displayModes` (or `allowExpand: true`). The view requests `ui/request-display-mode` with `mode: "fullscreen"` or `"inline"`.
4. **Narrow broker allowlist**:
   - Ordinary clients (without UI capability) see zero resources from `list_resources()` and are refused on direct `read_resource()`.
   - Compatible clients see exactly one resource (`ui://brainiac/evidence-view/v1`). Every other URI, template, query parameter, or filesystem path is refused.
   - Revoking capabilities immediately closes both `list_resources()` and direct `read_resource()`.
5. **Independent data tools**: `dossier`, `receipt_status`, `get`, and `graph_expand` remain completely independent of `evidence_view`. Setting `BRAIN_MCP_VIEW_DISABLED=1` disables only the display resource while keeping all text and structured answers intact.

## Security and privacy rules

- **Read-only display**: No edits, no automatic downloads, and no arbitrary file paths.
- **Zero external requests**: Both the resource `_meta.ui.csp` metadata and the HTML `<meta http-equiv="Content-Security-Policy">` lock `default-src 'none'`, `connect-src 'none'`, `img-src 'none'`, `font-src 'none'`, and `frame-src 'none'`. Browser permissions are empty (`permissions: {}`).
- **Untrusted note content**: Every note title, body, tension, and receipt field is rendered via DOM `textContent` only (never `innerHTML`).
- **Fresh authorized reads for drill-down**: Opening a decision, source, or graph neighbor issues a new `get` call through the host bridge rather than reusing unverified cached state, and propagates the active `max_tier` ceiling on both `get` and refresh `evidence_view` calls.
- **Strict host-iframe bridge**: On load inside an iframe, the view sends `ui/initialize` (`protocolVersion: "2026-01-26"`) and completes the handshake with `ui/notifications/initialized`. Incoming `postMessage` events are accepted only when `event.source === window.parent`.
- **No protected text in storage or URLs**: The view never writes to `localStorage`, `sessionStorage`, cookies, `indexedDB`, URLs, or analytics. Protected filenames are never reflected in tool metadata or error responses.
- **Discovery-only graph hints**: Graph neighbors are rendered in a separate section explicitly labeled as non-authoritative discovery hints.
