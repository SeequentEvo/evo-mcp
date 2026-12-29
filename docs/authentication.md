<!--
SPDX-FileCopyrightText: 2026 Bentley Systems, Incorporated

SPDX-License-Identifier: Apache-2.0
-->

# Authentication

The Evo MCP server supports two authentication modes depending on the deployment scenario. This document explains how each mode works, including the OAuth flows, session management, and current workarounds.

Both authentication modes require the stateless MCP protocol (2026-07-28 or newer), including for stdio clients. Legacy initialize-based MCP connections are not supported. For HTTP deployments, run the server with stateless HTTP enabled; the built-in HTTP entry point configures this automatically.

## Overview

| Mode | When to use | How it works |
|------|-------------|-------------|
| **Server-managed** | Local dev, single-user, STDIO or HTTP | The MCP server authenticates directly with Bentley IMS. All clients share one identity. |
| **Client-delegated** | Shared server, multi-user, HTTP only | Each AI client authenticates independently via OAuth. The MCP server acts as an authorization server using OIDCProxy. |

## Components

```mermaid
graph LR
    Clients["🖥️ AI Clients<br/><sub>VS Code · Cursor · Claude Desktop · ADK</sub>"]

    subgraph MCP["Evo MCP Server"]
        direction TB
        FastMCP["FastMCP Runtime"]
        Proxy["OIDCProxy"]
        Tools["Tool Modules"]
        Context["EvoContext<br/><sub>managed or per-session</sub>"]

        FastMCP --> Tools --> Context
        FastMCP --> Proxy
        Proxy -. "upstream token" .-> Context
    end

    subgraph IMS["Bentley IMS"]
        AuthZ["OAuth 2.0 / OIDC"]
    end

    Evo["Evo APIs<br/><sub>Discovery · Workspace · Object</sub>"]

    Clients -- "stdio / streamable HTTP" --> FastMCP
    Proxy -- "Proxied OAuth<br/>(delegated)" --> AuthZ
    Context -. "Direct OAuth<br/>(managed)" .-> AuthZ
    Context -- "Bearer token" --> Evo
```

## Container port and callback topology

In containers, we keep one canonical app port inside the container (`MCP_HTTP_PORT`) and map external traffic - received on an arbitrary container port - to the app port.

| Concern | Configuration | Rule |
|---|---|---|
| App bind in container | `MCP_HTTP_HOST`, `MCP_HTTP_PORT` | Must set `MCP_HTTP_HOST=0.0.0.0` so traffic can reach the app. |
| Public MCP URL | `MCP_PUBLIC_BASE_URL` | Must match the URL seen by MCP clients (including proxy/TLS host+port). |
| Managed auth callback | `EVO_REDIRECT_URL` | Cannot be used inside a container as the container does not have a browser to handle the redirect. It also is generally not useful for containerized deployments. |
| Delegated auth callback | `MCP_PUBLIC_BASE_URL`, `OIDCPROXY_REDIRECT_PATH` | Callback is served by MCP at `{MCP_PUBLIC_BASE_URL}{OIDCPROXY_REDIRECT_PATH}`. |

## Server-managed authentication

Used when `CLIENT_DELEGATED_AUTH=false` (the default). The MCP server handles authentication itself — either via an interactive browser login (`AUTH_METHOD=native_app`) or a service token (`AUTH_METHOD=client_credentials`).

All connecting AI clients share a single Evo identity and session. The token is cached to disk (`.cache/`) and survives server restarts.

### Sequence: native_app (interactive)

```mermaid
sequenceDiagram
    participant Client as AI Client<br/>(VS Code / Cursor)
    participant MCP as Evo MCP Server
    participant IMS as Bentley IMS
    participant Evo as Evo APIs

    Client->>MCP: MCP request (tool call)
    activate MCP

    Note over MCP: ManagedAuthContext.initialize()

    alt Cached token valid
        MCP->>MCP: Load token from .cache/
    else No valid cached token
        MCP->>IMS: Open browser → /authorize
        IMS-->>IMS: User signs in
        IMS->>MCP: Redirect with auth code
        MCP->>IMS: Exchange code for tokens
        IMS-->>MCP: Access token
        MCP->>MCP: Save token to .cache/
    end

    MCP->>Evo: API call (Bearer token)
    Evo-->>MCP: Response
    MCP-->>Client: Tool result

    deactivate MCP
```

### Sequence: client_credentials (service)

```mermaid
sequenceDiagram
    participant Client as AI Client
    participant MCP as Evo MCP Server
    participant IMS as Bentley IMS
    participant Evo as Evo APIs

    Client->>MCP: MCP request (tool call)
    activate MCP

    Note over MCP: ManagedAuthContext.initialize()

    alt Cached token valid
        MCP->>MCP: Load token from .cache/
    else No valid cached token
        MCP->>IMS: POST /token<br/>(client_id + client_secret)
        IMS-->>MCP: Access token
        MCP->>MCP: Save token to .cache/
    end

    MCP->>Evo: API call (Bearer token)
    Evo-->>MCP: Response
    MCP-->>Client: Tool result

    deactivate MCP
```

## Client-delegated authentication

Used when `CLIENT_DELEGATED_AUTH=true` with `MCP_TRANSPORT=http`. Each AI client authenticates independently — the MCP server acts as an OAuth authorization server using FastMCP's [OIDCProxy](https://gofastmcp.com/servers/auth#oidcproxy).

Set `EVO_MCP_JWT_SIGNING_KEY` before starting the server. Generate it with `openssl rand -hex 32` and keep it in deployment secret storage or an untracked `.env` file. The server refuses to start in delegated mode if the key is missing or shorter than 32 characters. FastMCP uses the key for proxy token signing and to derive the default OAuth storage encryption key. Bentley IMS does not receive it.

Use a different key per deployment. Keep it stable across restarts and consistent across replicas of the same deployment. When upgrading from a release that used the fixed proxy key, stop the old server, remove its old proxy OAuth store, and have MCP clients reconnect and sign in again.

Delegated HTTP always uses session-bound file transfer, even when `EVO_MCP_REMOTE_FILE_TRANSFER` is unset or `false`. Upload files with `prepare_file_upload` and use the completed `file_ref` in that same session. Local directory and file listing tools are not registered. Downloads return a URL for the client to fetch rather than writing to a server-local path.

OIDCProxy implements the MCP authorization specification:
- **Dynamic Client Registration (DCR)** — clients register themselves
- **Authorization Code + PKCE** — browser-based user authentication proxied to Bentley IMS
- **Token management** — OIDCProxy issues its own tokens backed by upstream IMS tokens

### Full OAuth flow

```mermaid
sequenceDiagram
    participant Client as AI Client<br/>(VS Code / Cursor)
    participant MCP as Evo MCP Server<br/>(FastMCP + OIDCProxy)
    participant IMS as Bentley IMS
    participant Evo as Evo APIs

    Note over Client,MCP: 1. Discovery
    Client->>MCP: GET /mcp (or any endpoint)
    MCP-->>Client: 401 Unauthorized<br/>WWW-Authenticate: Bearer resource_metadata="..."

    Client->>MCP: GET /.well-known/oauth-authorization-server
    Note over MCP: FastMCP advertises "none"<br/>for public client DCR
    MCP-->>Client: OAuth metadata (issuer, endpoints, ...)

    Note over Client,MCP: 2. Dynamic Client Registration
    Client->>MCP: POST /register<br/>{redirect_uris, token_endpoint_auth_method: "none", ...}
    MCP-->>Client: {client_id, ...}

    Note over Client,IMS: 3. Authorization Code + PKCE
    Client->>MCP: GET /auth/authorize<br/>?client_id=...&code_challenge=...&scope=...
    Note over MCP: OIDCProxy strips RFC 8707<br/>"resource" parameter<br/>(forward_resource=False)
    MCP->>IMS: GET /authorize<br/>?client_id=EVO_CLIENT_ID&code_challenge=...
    IMS-->>IMS: User signs in via browser
    IMS->>MCP: GET /signin-callback?code=AUTH_CODE
    MCP->>IMS: POST /token (exchange auth code + PKCE verifier)
    IMS-->>MCP: IMS access token (upstream)

    Note over MCP: OIDCProxy stores upstream token,<br/>issues its own proxy token
    MCP-->>Client: Redirect with authorization code
    Client->>MCP: POST /auth/token (exchange code for proxy token)
    MCP-->>Client: Proxy access token

    Note over Client,Evo: 4. Authenticated MCP requests
    Client->>MCP: POST /mcp (tool call)<br/>Authorization: Bearer <proxy_token><br/>session_id in tool arguments
    activate MCP

    Note over MCP: Validate conversation ownership<br/>with upstream IMS token.<br/>Derive context key:<br/>sha256(user_sub + session_id)

    alt Existing session
        MCP->>MCP: Reuse DelegatedAuthContext
    else New session
        MCP->>MCP: Create DelegatedAuthContext
    end

    alt Token changed since last request
        Note over MCP: Rebuild API clients,<br/>preserve org/hub selection
    end

    MCP->>Evo: API call (IMS Bearer token)
    Evo-->>MCP: Response
    MCP-->>Client: Tool result

    deactivate MCP
```

### Key design decisions

| Decision | Rationale |
|----------|-----------|
| `forward_resource=False` | MCP clients send RFC 8707 `resource` parameter. Bentley IMS rejects unknown resource URLs with `invalid_target`. OIDCProxy strips it before forwarding to IMS. |
| `token_endpoint_auth_method: "none"` | AI clients are public OAuth clients (no client secret). IMS native/SPA apps use PKCE only. |
| Configurable redirect path | In CLIENT DELEGATED AUTH mode, the MCP server receives the IMS OAuth callback. The callback path defaults to `/signin-callback` and can be overridden via `OIDCPROXY_REDIRECT_PATH`. The full redirect URI registered in IMS must be `{MCP_PUBLIC_BASE_URL}{OIDCPROXY_REDIRECT_PATH}`. |
| Conversation ownership | `create_session` issues an explicit conversation ID; each call validates it against the authenticated user. The context key combines that user's `sub` claim with the ID. |

## Session lifecycle (delegated mode)

Each authenticated client gets its own `DelegatedAuthContext` managed by a `_CleanupTTLCache`.

```mermaid
stateDiagram-v2
    [*] --> Created: First request with<br/>new session key
    Created --> Active: initialize()<br/>discovers org & hub,<br/>builds API clients

    Active --> Active: Same token →<br/>skip rebuild
    Active --> Rebuilding: Token refreshed<br/>(new upstream token)
    Rebuilding --> Active: Rebuild API clients,<br/>preserve org/hub<br/>via seed values

    Active --> Evicted: TTL expired (1h)<br/>or max sessions (1000)
    Evicted --> [*]: cleanup()<br/>remove temp dir + lock

    note right of Active
        Context key = sha256(user_sub + conversation_id)
        Stored in _CleanupTTLCache
        TTL resets on each request
    end note
```

### Session identity

The delegated context key is derived from two values:

1. **`sub` claim** from the IMS JWT — identifies the user
2. **`session_id`** from `create_session` — identifies the conversation

```
context_key = sha256(user_sub + ":" + session_id)[:32]
```

Call `create_session` once per conversation and include the returned `session_id` in every stateful tool call. When using the tool-search proxy, put it inside `call_tool.arguments`, not alongside `name` and `arguments`. Calls with the same ID run one at a time. Call `end_session` when the conversation finishes. It waits for a running tool call to finish before removing that conversation's context; subsequent calls with the ended ID are rejected. Session IDs are scoped to the authenticated user and expire after `SESSION_TTL_SECONDS` of inactivity (default one hour); after expiration, create a new session. In-memory conversation state is not preserved across server restarts or shared across replicas. Server-managed authentication still shares one context across clients and does not require `create_session`.

### Eviction and cleanup

`_CleanupTTLCache` (subclass of `cachetools.TTLCache`) ensures prompt cleanup:

| Trigger | What happens |
|---------|-------------|
| **TTL expiry** (default: 1 hour since last access) | Context evicted on next cache operation |
| **Max size exceeded** (default: 1000 sessions) | Least-recently-used context evicted |
| **Eviction hook** | `cleanup()` called → removes temp directory; matching `session_locks` entry removed |

## Security: Authorization consent screen

When `CLIENT_DELEGATED_AUTH=true`, the OIDCProxy is configured with `require_authorization_consent="external"`. This means the built-in consent screen is skipped because Bentley IMS handles user consent/login directly as the upstream identity provider.

For Bentley IMS, authorization starts with `prompt=none` to reuse an existing IMS browser session. If IMS requires interaction, the proxy retries the same transaction once without that parameter.

### Optional downstream callback allowlist

`MCP_ALLOWED_CLIENT_REDIRECT_URIS` optionally restricts the callback URIs that MCP clients may submit through Dynamic Client Registration. It is a comma-separated list of exact URLs or FastMCP wildcard patterns:

```bash
MCP_ALLOWED_CLIENT_REDIRECT_URIS=http://localhost:*,http://127.0.0.1:*,https://claude.ai/api/mcp/auth_callback
```

Leave it unset to preserve FastMCP's default behavior of accepting any client callback URI. This setting is distinct from `OIDCPROXY_REDIRECT_PATH`: IMS redirects to `{MCP_PUBLIC_BASE_URL}{OIDCPROXY_REDIRECT_PATH}`, then the MCP server forwards its authorization code to the registered client callback URI.

| Environment | Guidance |
|-------------|----------|
| **Local development** | No consent warning is shown — IMS handles consent upstream. |
| **Production / shared deployment** | IMS already acts as the consent boundary. If you need an additional local consent gate, set `require_authorization_consent=True` in `create_auth_provider()` to protect against [confused deputy attacks](https://modelcontextprotocol.io/docs/tutorials/security/security_best_practices#confused-deputy-problem). |

> **Note:** Enabling the consent screen in production is a future deployment task and is not required for local testing.

## Current workaround

### `forward_resource=False`

**Problem:** MCP clients send an RFC 8707 `resource` parameter (the MCP server URL). Bentley IMS has its own resource model and rejects unknown resource URLs with `invalid_target`.

**Workaround:** `OIDCProxy(forward_resource=False)` strips the parameter before forwarding to IMS.

**Remove when:** This is likely permanent for Bentley IMS deployments, since IMS does not support arbitrary RFC 8707 resource indicators. However, the `forward_resource` parameter was added upstream specifically for this use case.
**Tracking:** [fastmcp#3939](https://github.com/PrefectHQ/fastmcp/issues/3939)
