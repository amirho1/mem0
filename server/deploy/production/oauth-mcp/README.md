# Mem0 Google OAuth MCP gateway

The gateway uses FastMCP's Google OAuth proxy and the existing Mem0 API. It runs in its own Dokploy Compose service at `https://mcpmem.moftkhar.ir/mcp`. The current dashboard, scoped bearer REST API, and scoped MCP service keep their existing routes and credentials.

The dashboard project registry belongs to the single instance operator. The gateway also recognizes existing `project~user~agent` records for the configured legacy user. Search covers both formats and accepts an optional project filter. New memories require a registered project name or ID and are saved verbatim. Existing memory IDs and associations stay intact. Edit or remove Git-synced memories at the source, then sync the project.

## Google Cloud

1. Sign in as the Google account that should be able to access Mem0. Open [Google Auth Platform Personal mode](https://console.cloud.google.com/auth/overview/personal). Create a dedicated Personal project or select an existing Personal project. Personal mode limits authorization to the creator and avoids the External Testing seven-day refresh-token expiry. [Google Auth Platform setup](https://support.google.com/cloud/answer/15544987#personal-mode)
2. Select **Web application** and name the client **Mem0 Project Memory** if prompted. Set **Authorized redirect URIs** to exactly `https://mcpmem.moftkhar.ir/auth/callback`. Leave **Authorized JavaScript origins** blank. Complete the Google setup and download the client JSON. The `web.client_id` and `web.client_secret` are the two values needed on the server.
3. If prompted to configure data access, use only `openid` and `https://www.googleapis.com/auth/userinfo.email`. Set `GOOGLE_ALLOWED_EMAIL` to the exact Google address you authorized. The gateway verifies that address against Google's token info and checks the Google client audience. To also pin the stable account ID, set `GOOGLE_ALLOWED_SUBJECT` to that account's verified Google `sub`. [Google OpenID Connect](https://developers.google.com/identity/openid-connect/openid-connect)

ChatGPT redirects to ChatGPT after FastMCP completes Google's callback. The Google web client only needs the gateway callback above.

## Dokploy

1. Build the image from this directory and place the same Linux AMD64 image on the Dokploy host. Use a unique tag per build, such as `mem0-oauth-mcp:<gateway-commit>`.

   ```sh
   docker build --platform linux/amd64 -t mem0-oauth-mcp:<gateway-commit> .
   ```

2. Create a separate **Docker Compose** service named **Mem0 OAuth MCP** in the existing Mem0 production environment. Use [compose.yaml](compose.yaml) as its Raw source. In the service's **Environment** tab, set `MEM0_OAUTH_IMAGE` to the staged tag and `MEM0_PRIVATE_NETWORK` to the existing Mem0 Compose application's private network. On this host the network is `mem0-production-4xavas_application`.
3. Create `/etc/dokploy/mem0-production-private/oauth-mcp.env` as a root-owned file with mode `0600`. Keep the values below in that file. The Compose service reads the existing `gateway.env` for `MEM0_INTERNAL_API_KEY` and sends it only to the backend over the private network.

   ```dotenv
   MCP_PUBLIC_ORIGIN=https://mcpmem.moftkhar.ir
   GOOGLE_CLIENT_ID=<web.client_id>
   GOOGLE_CLIENT_SECRET=<web.client_secret>
   GOOGLE_ALLOWED_EMAIL=<owner's Google email>
   MCP_SIGNING_KEY=<output of openssl rand -hex 32, generated once>
   MEM0_LEGACY_USER=owner
   # Optional: authenticated HTTP(S) proxy fallback used only for SSRF-validated
   # CIMD metadata fetches when direct egress is geo-blocked (e.g. antigravity.google).
   CIMD_PROXY_URL=http://<user>:<password>@xray-proxy:8080
   ```

   Leave `GOOGLE_ALLOWED_SUBJECT` absent unless you have the verified account ID. The gateway uses an encrypted FastMCP file store under `FASTMCP_HOME` on the `mem0-oauth-mcp-state` volume. Preserve that volume and the same signing key across restarts and compatible rollbacks. Back up the volume and its key securely. Run one worker with this store. [FastMCP OAuth proxy storage](https://gofastmcp.com/docs/servers/auth/oauth-proxy)

4. In Cloudflare, use the proxied `A` record named `mcpmem` pointing to the Dokploy host. Dokploy requests the origin certificate for `mcpmem.moftkhar.ir`. Add a Dokploy domain for `mcpmem.moftkhar.ir` with service `oauth-mcp`, port `8000`, path `/`, no path stripping, HTTPS, and Let's Encrypt. Apply the existing Mem0 header, request-size, and rate-limit middlewares. Route the hostname at `/` so discovery, OAuth, and the callback work alongside `/mcp`. [Dokploy Compose domains](https://docs.dokploy.com/docs/core/docker-compose/domains)
5. Deploy only **Mem0 OAuth MCP**. Verify that the gateway has no host port mapping and that Mem0's dashboard and API are healthy. To roll back, remove or disable this hostname and stop only the OAuth Compose service, or redeploy the previous verified image without removing the volume.

## Connect ChatGPT

1. Open [ChatGPT Plugins](https://chatgpt.com/plugins). Click **+ → Add custom MCP server**. Use **Mem0 Project Memory** as the name and enter `https://mcpmem.moftkhar.ir/mcp` as the public MCP server URL.
2. Select **OAuth**. Use **Client ID Metadata Documents (CIMD)** when ChatGPT offers it. Dynamic Client Registration (DCR) is also supported. Leave OAuth client ID and secret fields blank when using automatic registration. Use the callback and client metadata document shown in the connection's management page if checking the setup. [OpenAI OAuth requirements](https://developers.openai.com/plugins/build/auth)
3. Review the connection prompt, select **I understand and want to continue**, and choose **Create as a plugin**. When prompted, approve the FastMCP consent screen and sign in with the allowlisted Google account.
4. In a new chat, select the plugin with `@`. Try a search without naming a project and check that each result includes its project. For a write check, ask it to add a disposable memory in a named project, retrieve it, update it, and delete it by its returned ID. Verify that asking to add without a project prompts you to choose one. [OpenAI connection guide](https://developers.openai.com/plugins/deploy/connect-chatgpt#add-the-mcp-server)

Use the same MCP URL in Claude's custom connector settings or in Codex with `codex mcp add mem0 --url https://mcpmem.moftkhar.ir/mcp` followed by `codex mcp login mem0` if sign-in is needed. [Claude remote MCP connections](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp) · [Codex MCP](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

## Verify the release

- `GET /.well-known/oauth-protected-resource/mcp` advertises `https://mcpmem.moftkhar.ir/mcp` and its authorization server. `GET /.well-known/oauth-authorization-server` advertises the same issuer, PKCE `S256`, CIMD, and `/register`. A token-free `POST /mcp` returns `401` with a discovery challenge. [MCP authorization specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
- An unrelated Google account cannot exchange a code for an MCP token. A wrong-resource token request fails, and only valid access tokens can discover or call tools.
- Run a real client login and discover all five tools. Restart only the gateway, use the same connection, and exercise an OAuth refresh grant to confirm that the client registration, token state, and signing key survived. Clean up the disposable memories and recheck the original dashboard.
- For a repeatable local check, run `python -m pytest -q test_gateway.py` from this directory in a test environment with [requirements.lock](requirements.lock) and pytest installed. The suite uses FastMCP's actual HTTP handlers, with Google and Mem0 responses simulated.

### GitHub project assets

Call `list_project_assets` with the project name or ID to locate fonts, images, and design files. The returned `mem0://project-assets/…` URIs can be fetched through MCP `resources/read` with the same Google OAuth session. The Mem0 backend supplies the bytes from the registered GitHub blob.
