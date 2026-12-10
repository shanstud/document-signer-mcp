# Hosted OAuth pilot — staging only

The production connector keeps working with personal keys. This branch is
a resource-server candidate for a separate OAuth test environment. It does
not migrate real accounts or make Claude Desktop use a hosted connector.
The browser signer and local extension are unchanged.

## Configure the isolated pilot

1. Use a **new staging app, public HTTPS URL and empty volume**, with separate
   portal secrets. Do not restore, mount or import production data. Do not
   run the existing GitHub "Deploy to Fly.io" workflow for staging: it
   targets production. Stage OAuth also refuses the known production origins.
2. Configure a managed OAuth tenant such as Auth0 and enable the Resource
   Parameter Compatibility Profile. Register a custom API whose identifier is
   precisely `https://<staging-host>/mcp`, with RS256 access tokens and a
   `documents:use` scope. Allow refresh with rotation and keep access tokens
   short-lived. Enable a test-only login connection (Google for the two
   operator accounts; an isolated reviewer account can be set up separately).
3. Register exactly one confidential client for Claude, with the
   authorization-code and refresh-token grants, PKCE S256, consent, and
   callback `https://claude.ai/api/mcp/auth_callback`. Do not enable the
   client-credentials grant. Give the client access only to the staging API.
   Set up the client's credentials in Claude's custom connector or the
   approved developer portal, not in Git, user chats, or the signing server.
4. On the staging deployment set `DS_OAUTH_STAGE=1`, `DS_OAUTH_ISSUER`
   (provider's HTTPS issuer origin), `DS_OAUTH_CLIENT_ID` (that client, not
   its secret), `MCP_PUBLIC_BASE_URL` (staging HTTPS origin),
   `MCP_ALLOWED_HOSTS` (staging hostname) and `MCP_WORKDIR` (new volume).
   Set unique staging-only `MCP_HTTP_TOKEN`, `PORTAL_SECRET` and
   `PORTAL_PASSWORD` through hosting secrets. Staging ignores API keys
   at MCP and disables issuing them. The owner-only file portal uses its
   own password; test users use the connector's PDF tools.
5. Verify discovery, consent, sign-out/reconnect and token refresh in Claude
   web; then use that connection in Claude Desktop and mobile. Use two test
   accounts with synthetic PDFs and confirm that each sees only its own files.
   Test expired sessions, 60-minute source/output expiry, old visible
   signatures, a recipient request and cancellation. The local test in CI
   exercises HTTP MCP with locally signed test tokens. It does not exercise
   consent, real provider-issued tokens, or any of the Claude apps.

## Before switching production

Do not link a preexisting API-key workspace by email alone. Legacy keys were
not initially tied to a verified email. Verify the external account and
require current-key proof to link it to the existing internal ID; design a
separate, reviewed recovery path for lost keys. Test link, unlink,
reconnect and rollback without changing retention or exposing another
account's files. The pilot uses issuer + subject for a fresh identity and
stores no OAuth email, profile, raw token or client secret.
Review the existing download URLs (bearer-by-link) before public promotion.
The pilot preserves their expiration and rejects another authenticated
account viewing the file; an unauthenticated browser can still use the
unguessable URL. Never paste test credentials or customer PDFs in an issue.

Use [three worked examples](claude-worked-examples.md); the public
[privacy policy](https://documentsigner.online/privacy/) is already live.
Verify an owner-approved support mailbox and provision reviewer access
through the approved submission channel, not in source code.

References:
[Claude authentication](https://claude.com/docs/connectors/building/authentication) ·
[Auth0 resource compatibility](https://support.auth0.com/center/s/article/mcp-audience-error-with-auth0) ·
[MCP Authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)
