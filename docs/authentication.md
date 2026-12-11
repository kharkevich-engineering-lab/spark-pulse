# Authentication

Two modes: **off**, the default, where the API answers every caller, and **OIDC sign-in**, where the UI and `/api/*` need a session from your identity provider. MCP clients get OAuth 2.1 tokens on top of the same sign-in ([MCP](reference/mcp.md#authentication)).

| Mode | Who gets in | Use it for |
|---|---|---|
| Off | anyone who can reach the port | one machine, bound to loopback |
| OIDC | signed-in users | anything another host can reach |

## Off

`auth_enabled: false` (the default). No login page, no session, every route open.

The boundary is then the socket and the operator's browser:

- **The bind.** `spark-pulse start` and the systemd unit bind `127.0.0.1`. A non-loopback bind with auth off is refused at startup unless `SPARK_PULSE_ALLOW_INSECURE_BIND=1` is set, because it puts every mutating endpoint on the network unauthenticated. The check reads the address the launcher reports in `SPARK_PULSE_BIND_HOST`; a bare `uvicorn --host 0.0.0.0` does not set it and is not caught.
- **The browser.** CORS uses an explicit origin list (`cors_allowed_origins`, never `*`), and a state-changing request whose `Origin` is not this server or a listed origin is refused. A request with no `Origin` (curl, a script, the MCP bridge) passes: it is not a browser.

## OIDC

Any OIDC provider (Keycloak, Authelia, Authentik, Google, Cognito, …). Register an application with:

- redirect URI `https://<your host>/auth/callback`
- scopes `openid profile email`
- the authorization code flow, with a client secret

Then, in `~/.config/spark-pulse/settings.json`:

```json
{
  "auth_enabled": true,
  "oidc_provider_url": "https://keycloak.example.com/realms/myrealm",
  "oidc_client_id": "spark-pulse",
  "external_url": "https://spark-pulse.example.com"
}
```

and the secret in `~/.config/spark-pulse/secrets.json` (0600):

```json
{ "oidc_client_secret": "…" }
```

Restart the service. `SPARK_PULSE_AUTH_ENABLED=true` turns it on from the environment instead. None of these keys can be changed from Settings or `PUT /api/settings`; the page reports them, read-only.

**A half-configured provider is refused.** With `auth_enabled` true and any of the provider URL, client id or secret missing, the process does not start, naming what is missing, rather than serving every request unauthenticated.

**Set `external_url`** whenever there is a proxy in front, or the host name is fixed. Without it the redirect URI is built from the request's `Host` header, which the client chooses. The same value is the issuer the MCP authorization server advertises.

### How a sign-in goes

1. The browser opens `/auth/login?next=<path>`. The provider's endpoints come from its `/.well-known/openid-configuration`, cached for an hour.
2. A fresh `state` and `nonce` are stored for the callback; the browser is sent to the provider.
3. `/auth/callback` takes the `state` once, exchanges the code, and verifies the ID token's signature, audience, expiry and nonce. The subject comes from the verified token; `/userinfo` only adds profile fields.
4. A session row is written to the database and a `token` cookie is set: `HttpOnly`, `SameSite=Lax`, `Secure` when the flow ran over HTTPS, lifetime the provider's `expires_in` (an hour if it gives none).
5. The browser returns to `next`, which must be a path on this server.

`POST /auth/logout` deletes the row and the cookie. `GET /auth/me` says who is signed in. Sign-ins are limited to 20 a minute per address.

Sessions live in the database (`sessions` table), so they survive a restart and every replica of an HA control plane accepts them. The row holds the provider's tokens, which is why the SQLite file is 0600. The provider's refresh token is stored and not used: a session ends when its expiry passes, and the user signs in again.

### What is public

With sign-in on, these answer without a session:

| Path | Why |
|---|---|
| `/`, `/login`, `/assets/*`, `/static/*` | the SPA shell and its login page |
| `/health`, `/api/config` | probes, and what the SPA reads before it knows who you are |
| `/auth/*` | the sign-in itself |
| `/.well-known/*`, `/oauth/*` | MCP's OAuth discovery and authorization server, which authenticate their own callers |
| `/agent/bin`, `/agent/bundle` | the agent download a join command fetches, rate-limited |

Everything else, `/api/*` and `/sse/*` included, answers `401` without a valid session; the SPA sends a `401` to `/login`. `/mcp` accepts only an OAuth access token issued for it, never the cookie, and that token opens nothing else.

## Switching

Change `auth_enabled` and restart. Going from off to OIDC, provide the provider settings and the secret first, or the start is refused. Sessions are kept across restarts either way; turning auth off simply stops asking for them.

For development, `./scripts/run-dev-oidc.sh` and `./scripts/run-dev-oidc-full.sh` start a mock provider on port 9400 and write matching settings ([Development](development.md)).
