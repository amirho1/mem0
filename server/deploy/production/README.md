# Mem0 production runbook

Mem0 is managed in **Dokploy → Mem0 → production → Mem0 Production** on `moftkhar-prod`. The dashboard is the operator console. Applications use a credential bound to one project, user, and agent.

## Endpoints

| Service | Address | Sign-in |
| --- | --- | --- |
| Official Mem0 dashboard | [mem.moftkhar.ir](https://mem.moftkhar.ir/) | `admin@mem.moftkhar.ir` and the operator password |
| Scoped REST API | [mem.moftkhar.ir/api/v1](https://mem.moftkhar.ir/api/v1) | `Authorization: Bearer <scoped token>` |
| Streamable HTTP MCP | [mem.moftkhar.ir/mcp](https://mem.moftkhar.ir/mcp) | Same scoped bearer token |

Through your existing SSH access, retrieve the initial dashboard password into your password manager from `/opt/mem0-production/secrets/dashboard-admin.json`. This file and `/opt/mem0-production/secrets/starter.token` are readable by server root only. The starter token is scoped to `default / owner / assistant`. The dashboard password can be changed under account settings. After doing so, remove the obsolete bootstrap password file from the server and keep the new password in your password manager.

## Architecture and configuration

Cloudflare proxies `mem.moftkhar.ir` to Dokploy’s Traefik, which issues and renews the origin certificate. Traefik routes the dashboard to the official Next.js image, and `/api/v1`, `/mcp`, and the dashboard’s `/admin-api` requests to the gateway. The gateway speaks native Mem0 REST over a private Compose network. Mem0 uses PostgreSQL 17 and pgvector 0.8.2 for vectors and a separate PostgreSQL database for users, sessions, and request logs. History uses a SQLite database on its own Docker volume. PostgreSQL, the native API, the embedding worker and the inference worker have private network bindings and zero published host ports.

The Mem0 server and dashboard use [the v2.2.1 source revision](https://github.com/mem0ai/mem0/tree/94c3fe9f238f3dbf29c9ce98643bd71eb13077cd/server). The Dockerfiles pin base image digests, the Python runtime uses a hash-locked dependency file, and the dashboard uses the upstream frozen pnpm lockfile. NumPy 2.2.6 is pinned because the server VM exposes an older x86 CPU baseline. [Mem0 self-hosted documentation](https://docs.mem0.ai/open-source/setup)

| Configuration | Where it is set | Purpose |
| --- | --- | --- |
| `POSTGRES_PASSWORD`, `MEM0_PG_APP_PASSWORD` | `postgres.env` and `api.env` | Dedicated database credentials. The app role owns only its two databases. |
| `JWT_SECRET`, `ADMIN_API_KEY`, `MEM0_INTERNAL_API_KEY` | `api.env` and `gateway.env` | Dashboard signing and the private gateway-to-Mem0 key |
| `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `MEM0_DEFAULT_LLM_MODEL`, `LLAMA_API_KEY` | `api.env` and `inference.env` | Local llama.cpp 1.1.0 and Qwen3 0.6B Q8 extraction |
| `MEM0_LOCAL_EXTRACTION`, `MEM0_LLM_MAX_TOKENS` | Optional `api.env` overrides | Schema-constrained prompt and output budget for the local extraction model |
| `MEM0_EMBEDDING_API_KEY`, `MEM0_EMBEDDING_BASE_URL`, `MEM0_DEFAULT_EMBEDDER_MODEL`, `MEM0_EMBEDDING_DIMS` | `api.env`, `embeddings.env`, Compose | Local multilingual E5 small, 384 dimensions |
| `DASHBOARD_URL`, `AUTH_DISABLED`, `MEM0_TELEMETRY`, `REQUEST_LOG_RETENTION_DAYS` | Compose | HTTPS origin, authentication enabled, telemetry disabled, 30 days of request logs |
| `MEM0_SCOPE_KEYS_FILE`, `MEM0_PUBLIC_HOST` | Compose | Read-only scoped credential fingerprints and MCP host/origin validation |
| `MEM0_GITHUB_TOKENS_FILE` | Compose | Read-only GitHub credential map for dashboard project sync |

Secret environment files are under `/etc/dokploy/mem0-production-private`, mode `0600`. The scope store contains SHA-256 fingerprints of random 256-bit bearer tokens. Treat the dashboard as instance-wide admin access. Application credentials enforce isolation on list and search as well as read, update, and deletion by UUID. In the operator dashboard these namespaces appear with the native user ID `project~user~agent`. The upstream dashboard’s API key and provider configuration screens are read-only in this deployment. Credential issue and rotation use the server utility, and model settings use the environment.

OmniRoute was evaluated over the existing Docker network. Its embedding catalog was empty for the tested credential and tested chat routes did not reliably serve structured output. Both production models run locally. Reassess with a dedicated OmniRoute model-restricted key, a successful JSON-object completion, and validated inference through Mem0 before changing the LLM settings. Changing the embedding model or dimensions requires a fresh collection and re-embedding all retained memories. [OmniRoute OpenAI compatibility](https://github.com/cheaper-inference/OmniRoute/blob/main/docs/reference/OPENAI_COMPATIBILITY.md)

## Connect applications

Create a dedicated token on `moftkhar-prod`. The three arguments are the project, user and agent. Capture the output in the application’s secret store.

```bash
sudo python3 /opt/mem0-production/deploy/scopes.py issue myproject alice assistant
sudo python3 /opt/mem0-production/deploy/scopes.py list
sudo python3 /opt/mem0-production/deploy/scopes.py revoke FULL_SHA256_FINGERPRINT
```

Issue the replacement token for the same scope before revoking the old fingerprint. The gateway reads updated scopes without restarting. Choose one credential per user or project-agent service identity to match your trust boundary.

The REST API accepts JSON. `POST /memories` takes `text` and optional `infer` (default `false`, which stores the supplied text verbatim), and `POST /search` takes `query` and optional `limit`. `GET /memories` lists scoped results. `GET`, `PUT`, and `DELETE /memories/{id}` read, replace, and remove one memory. `PUT` takes `text`. Optional automatic extraction accepts up to 1,600 UTF-8 bytes per call and saves only phrases present in the input. Split larger inputs when using extraction. Python `urllib` clients should set an application User-Agent so Cloudflare admits their requests.

```bash
export MEM0_URL=https://mem.moftkhar.ir/api/v1
curl -fsS "$MEM0_URL/memories" \
  -H "Authorization: Bearer $MEM0_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"text":"I prefer concise status updates.","infer":false}'
curl -fsS "$MEM0_URL/search" \
  -H "Authorization: Bearer $MEM0_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"query":"How should I format status updates?"}'
```

In **Open WebUI 0.6.31 or newer**, open **Admin Settings → Integrations → External Tool Servers → Add Connection**. Choose **MCP (Streamable HTTP)**, enter `https://mem.moftkhar.ir/mcp`, choose **Bearer**, enter the scoped token, and save. Enable the connection in an authorized chat and use a model with reliable tool calling. Anyone granted access to that Open WebUI connection shares its scope, so create separate connections and control their visibility when users require isolation. [Open WebUI MCP documentation](https://docs.openwebui.com/features/extensibility/mcp/)

For other clients, add a **Streamable HTTP** server at the same URL with the `Authorization: Bearer <scoped token>` header. Use the client’s secret store or environment-variable support. The tools are `remember`, `list_memories`, `search_memories`, `get_memory`, `update_memory`, and `delete_memory`. Clients that support only OAuth require a separate compatible bridge. This server uses static bearer credentials and its own scoped REST paths. Clients written for the Mem0 Cloud REST contract can use the MCP endpoint or adapt their HTTP calls to this API.

### Connect OAuth clients to project memories

Use the separate [Google OAuth MCP gateway](oauth-mcp/README.md) for ChatGPT, Claude, and Codex. It connects to the same project memories over the private Mem0 network and accepts the allowlisted Google account.

### Give a GPT read-only access to one project

Issue a project-wide read-only key on the server with the stable ID shown in **Projects → Project settings**.

```bash
sudo python3 /opt/mem0-production/deploy/scopes.py issue PROJECT_ID owner gpt --project-read-only
```

This key can read the project's existing and synced memories, search them, and read its Markdown instructions at `GET /api/v1/project`. It cannot add, update, delete, or sync memories. Native dashboard keys remain managed separately. Revoke the scoped key by fingerprint when it is no longer needed or when removing the project.

In an existing custom GPT's action editor, paste [the Mem0 OpenAPI schema](./gpt-action.openapi.json). Choose **API Key → Bearer**, paste the raw Mem0 token, and test the project and memory actions in Preview.

## Back up and restore

- The systemd timer `mem0-production-backup.timer` runs nightly at 02:15 Tehran time with up to five minutes of jitter. Encrypted archives live under `/var/backups/mem0-production` and are kept for 14 days. Each archive contains both PostgreSQL dumps, a SQLite online snapshot, deployment configuration, credential fingerprints, and the service environment files. The archive excludes the decryption passphrase.
- To run a backup on demand, use `sudo systemctl start mem0-production-backup.service`. Review `sudo journalctl -u mem0-production-backup.service -n 25` and `systemctl list-timers mem0-production-backup.timer`. A nightly schedule gives a nominal 24-hour recovery point. The databases are captured individually, so pause Mem0 writes for a coordinated recovery point before a migration.
- A verified encrypted copy from 1 December 2026 is in `~/Library/Application Support/Mem0 Production/Backups` on the operator Mac. Its recovery key is in the Mac login Keychain as `Mem0 Production backup key` under account `moftkhar-prod`. The live key also resides in `/opt/mem0-production/secrets/backup.passphrase`. Future nightly archives stay on `moftkhar-prod` until an independent storage destination is configured.

To restore, select the archive and first restore into an isolated Compose project. Decrypt into a mode `0700` directory and verify `sha256sum -c SHA256SUMS`. Provision a fresh PostgreSQL 17 instance with the matching pgvector image and bootstrap the `mem0` role and databases using the archived environments. Run `pg_restore --exit-on-error --username=postgres --dbname=mem0_app` and the same command for `mem0_vectors`, feeding each matching `.dump` via stdin. Copy `history.db` into a fresh history volume as UID/GID `10001`; keep Mem0 stopped while restoring SQLite. Restore the scoping file with mode `0640` and ownership `root:10001`, the environment files with mode `0600`, and start the pinned release against the recovered volumes. Validate admin login, memory lookup, vector search, and MCP before switching traffic.

For release rollback, keep the previous Compose definition, local image tags, and a pre-release backup. Apply the previous definition in Dokploy and redeploy with volume removal disabled. When a migration is incompatible with the previous version, restore its backup onto fresh volumes and keep the current volumes available for investigation. Enable HTTPS routing only after validating the recovered stack. Rebuild the pinned images with `deploy/build.sh` if the original local copies are unavailable. Use `deploy/fetch-inference-model.sh` to retrieve and verify the pinned inference weights, then stage `qwen3.gguf` in `/opt/mem0-production/models`.

## Self-hosted limits

The open-source server provides the dashboard, single-admin bootstrap, REST operations, and request logging. Project, user, and agent authorization and MCP in this installation are provided by the local gateway. Mem0 Platform workspaces, hosted MCP and managed connectors, webhooks, enterprise governance, and managed high availability are outside this stack. Optional extraction uses a small local model and can miss facts, especially with Persian or long and ambiguous input. It saves only phrases present in the request. The default verbatim mode preserves multilingual input. Retrieval uses the local embedding model and Mem0’s built-in lexical fallbacks. This installation runs on one host. [Mem0 Platform overview](https://docs.mem0.ai/platform/overview)

## Validation on 1 December 2026

- Dashboard and authentication. The browser loaded the official sign-in screen. HTTPS login, invalid password rejection, session refresh, and access to the authenticated dashboard passed. The origin served a valid Let’s Encrypt certificate.
- Memory lifecycle. A synthetic memory was created, listed, retrieved by ID, searched, updated, and deleted over the live REST API. Automatic extraction stored a source-supported English fact. Verbatim mode preserved the Persian test text.
- Isolation. Tokens for a different project, user, or agent returned no results and could neither retrieve nor change a memory in the original scope. The same restriction applied through MCP.
- API and MCP. Requests without a credential received `401`. An MCP SDK client negotiated Streamable HTTP, found all six tools, and called a tool over the public HTTPS endpoint.
- Persistence and recovery. PostgreSQL vectors and SQLite history survived the targeted restarts. An encrypted archive restored into an isolated PostgreSQL instance and its SQLite history passed `integrity_check`.
- Existing services. All 27 baseline containers retained their original IDs. Production web checks returned their usual responses. OmniRoute’s internal health endpoint returned `200`, while its public hostname timed out both before and after the deployment.

## Dashboard projects

In **Dashboard → Projects**, create a project with a generated ID, or enter an existing scoped project ID such as `default` to include the memories already stored by its scoped REST and MCP clients. Renaming changes the display name. Mem0 stores dashboard-created memories under the stable agent ID `project:<id>`. Existing scoped clients keep their original project, user, and agent boundaries. Their credentials continue to address those namespaces, and project-owned dashboard memories are visible to the dashboard admin. A deleted project can be recreated with its previous ID to recover retained memories. The permanent deletion option also removes the project's existing scoped memories. Mem0's audit history and encrypted backups retain historical copies. Scoped credentials can still write afterward until they are revoked.

Project settings, Markdown instructions, and the last sync result live in `mem0_app.dashboard_projects`. An additive, idempotent API startup creates `dashboard_git_sync_jobs` and `dashboard_git_catalogs` in the same database. Existing project and memory data needs no backfill. Run one `sync-worker` service from the same runtime image as the API. It shares the history volume, embedding service, and read-only GitHub token mount. Instructions are returned as Markdown through the authenticated projects API. Mem0's extraction model configuration is instance-wide.

The dashboard uses the existing signed-in admin session and the same PostgreSQL, Mem0 vector store, embedding service, memory history, and UI components. GitHub's REST API supplies an immutable commit tree and blobs. Sync owns its imported memories and uses project, source path, and chunk position to reconcile updates and removals. Each Git memory carries the repository, branch, path, commit hash, blob hash, and chunk position. The project view links to the source at that commit.

### GitHub credentials and sync

1. In GitHub, open **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**. Choose the account or organization that owns the repositories as **Resource owner**, set an expiration, select **All repositories**, and set **Repository permissions → Contents** to **Read-only**. Leave other optional permissions unset. The token can read private repositories under that resource owner, including future repositories you can access. An organization may require approval. For a private repository under a different owner, use a repository-specific token. [GitHub's fine-grained token guide](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#creating-a-fine-grained-personal-access-token)
2. Using your SSH access to `moftkhar-prod`, edit `/etc/dokploy/mem0-production-private/github.tokens.json` in a trusted root editor. Keep the existing entries and add `"*"` with the new token. Enter the token directly in the server file and keep its ownership `root:10001` and mode `0640`. Compose mounts it read-only at `/run/mem0-github/tokens.json`, and the encrypted backup includes it. If your editor replaces the file atomically, recreate the API container through Dokploy to refresh the file bind mount.

   ```json
   {
     "*": "DEFAULT_GITHUB_TOKEN",
     "amirho1/special-repo": "REPOSITORY_SPECIFIC_TOKEN"
   }
   ```

   Sync uses the case-insensitive `owner/repository` entry first, then `"*"`. If neither is configured, public repositories can sync anonymously. Existing maps containing only repository entries still work. If GitHub denies access, check the selected token's expiration, repository access, **Contents** permission, any required approval, and the API rate limit.

3. In the Mem0 project, enter `owner/repository`, the branch name, and one repository-relative file or directory per line. Use `.` for the whole repository. Save, then select **Sync saved repository**. The project displays the latest sync result.

- The worker pins a GitHub commit before reading project content. Job progress survives a closed dashboard or restarted container. A project can have one queued or running sync. The worker retries transient failures twice and reconciles committed chunks before embedding new ones.
- Sync indexes UTF-8 Markdown, text, reStructuredText, AsciiDoc, JSON, YAML, and TOML. Raster images, fonts, and SVG appear in **Project assets**. The API retrieves bytes from GitHub on demand. SVG is available for download. Skipped files have reasons. Symlinks, submodules, hidden and sensitive paths, and text matching known credentials are excluded.
- Stale Git knowledge is pruned after all desired chunks have been written. The previous asset catalog remains visible during a retry or a failed sync. Changing Git settings clears that catalog. Project Git settings changes and deletion are blocked while a job is active.
- Set limits in the Dokploy Compose environment for **Mem0 Production**. Compose sends the same values to `api` and `sync-worker`. An active job uses the settings and limits saved when it was queued.

| Variable | Default |
| --- | ---: |
| `MEM0_GIT_MAX_FILE_BYTES` | 16384 |
| `MEM0_GIT_MAX_FILES` | 24 |
| `MEM0_GIT_MAX_CHUNKS` | 64 |
| `MEM0_GIT_CHUNK_LENGTH` | 1000 |
| `MEM0_GIT_MAX_ASSET_BYTES` | 5242880 |
| `MEM0_GIT_MAX_ASSET_FILES` | 100 |


### Project API

Use the existing dashboard admin JWT with `/admin-api` as the external prefix.

| Method and path | Behavior |
| --- | --- |
| `GET /projects`, `POST /projects` | List projects with memory counts and create a project |
| `GET /projects/{id}`, `PUT /projects/{id}` | Read or replace project settings and Markdown instructions |
| `DELETE /projects/{id}?delete_memories=false` | Delete settings. Set the flag to `true` for permanent memory deletion |
| `GET /projects/{id}/memories?offset=0`, `POST /projects/{id}/memories` | List 20 memories per page or store verbatim `{"text":"…"}` |
| `GET`, `PUT`, `DELETE /projects/{id}/memories/{memory-id}` | Read, update with `{"text":"…"}`, or delete one project memory |
| `POST /projects/{id}/search` | Semantic search with `{"query":"…"}` |
| `POST /projects/{id}/sync` | Queue sync and return `202` with the job ID and status URL |
| `GET /projects/{id}/sync`, `GET /projects/{id}/sync/{job_id}` | Read the latest job or a specific job, including progress and its result |
| `GET /projects/{id}/sync/skipped?offset=0` | Read skipped files from the last published catalog |
| `GET /projects/{id}/assets` | List the registered GitHub asset metadata |
| `GET /projects/{id}/assets/{asset_id}` | Download the pinned asset. Use `?preview=true` for inline raster images |

Read-only project credentials can call `GET /api/v1/project/assets` and `GET /api/v1/project/assets/{asset_id}` for their bound project. A normal project/user/agent token retains its existing scope. Both MCP gateways offer `list_project_assets` and `resources/read` for returned `mem0://` URIs. The Google OAuth gateway takes a project name or ID. The scoped bearer gateway uses the credential’s project.

### Fork releases and rollback

Production uses the `codex/mem0-projects` branch of [amirho1/mem0](https://github.com/amirho1/mem0), based on Mem0 v2.2.1. The Dokploy Git source points to `server/deploy/production/compose.yaml` on that branch. Keep auto-deploy disabled while using locally staged images.

1. Update the two `x-release-*` image tags at the top of `compose.yaml` on the release branch. Use fresh tags for both images.
2. Push a release tag named `mem0-production-*` at the head of `codex/mem0-projects`. For example, tag the current branch head with `git tag mem0-production-2.2.1-projects-2` and push that tag after pushing the branch. Ordinary branch pushes leave the production deployment alone.
3. The **Mem0 production** GitHub Actions workflow builds both images on GitHub-hosted Linux AMD64 runners from the exact tagged commit. It runs the project tests in the new runtime and packages the verified images. After the build succeeds, the deploy job sends the images to production over SSH. The restricted receiver verifies the source revision, image tags, and image labels, saves a backup and rollback files, and triggers Dokploy with the pinned Git tag and existing volumes. The workflow waits for the application containers and public dashboard health check.
4. To roll back, restore the previous source settings and Compose definition in Dokploy and use **Deploy** with the same volumes. The previous images and source snapshot are kept on the production server. Before restoring a release without the worker, let active jobs finish and stop the worker. If emergency rollback interrupts a job, leave the worker stopped and review that job before resuming the newer release. The additive tables can remain in place. For an upstream update, rebase the fork's project changes onto the selected server release and rerun the tests and isolated upgrade. Review pinned requirements, Dockerfiles, and environment patch anchors against that release.

The deployment credential resides in the fork's `mem0-production` GitHub environment. That environment allows only release tags matching `mem0-production-*`. The server-side SSH key is restricted to the Mem0 release receiver, and Dokploy credentials remain on the host. `build.sh apps` builds the two application images from scratch. `build.sh projects` reuses the verified `2.2.1-6` base for local testing, and `build.sh` builds the complete pinned stack.

### Validation on 1 December 2026

- Four focused tests passed in the locked runtime. They cover project CRUD, Markdown persistence, legacy and cross-project memory scoping, GitHub token forwarding, file exclusion, repeated sync, changed and deleted files, and retry after a partial update.
- The isolated Compose stack verified PostgreSQL-backed scopes, semantic search, memory CRUD, an actual public GitHub import from the fork, repeat sync, imported source removal, and both project deletion options.
- Chromium verified sign-in, project switching, Markdown after reload, search, memory editing and confirmed deletion, the Git settings and sync status, and a mobile dark-mode viewport.
- The production dashboard build, TypeScript, Ruff, and both pre-commit hooks passed. Full dashboard Prettier still reports two existing package-manager files, `pnpm-lock.yaml` and `pnpm-workspace.yaml`. The changed dashboard files pass Prettier.
- The private GitHub credential test uses a mock token. Live sync used a public repository.

- Production rolled out from fork commit `0853143f`. The two data volumes and the PostgreSQL, embeddings, inference, and unrelated containers were preserved. Live checks verified HTTPS, dashboard JWT authentication, scoped REST, MCP initialization, and public GitHub sync with commit metadata and repeat-sync counts.
