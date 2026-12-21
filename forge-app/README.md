# memory-agent for Atlassian Forge (Rovo MCP)

The same shared memory as the Python package, as a Forge app: a
[`rovo:mcp`](https://developer.atlassian.com/platform/forge/manifest-reference/modules/rovo-mcp/)
module exposes nine memory tools to Rovo Studio custom agents — and,
once a site admin enables external exposure, to any third-party
MCP-compatible client. Records live in Forge hosted storage
(`@forge/kvs`, `storage:app` scope only; the app reads no Jira or
Confluence data), scoped to the site where the app is installed.

| Forge tool (action key) | Verb | Python MCP tool | What it does |
|---|---|---|---|
| `remember` | CREATE | `memory_write` | Create/update a record; `expectedVersion` for optimistic concurrency |
| `recall` | GET | `memory_read` | Read one record by namespace + key |
| `search-memories` | GET | `memory_search` | Ranked keyword search over keys, tags, values |
| `list-memories` | GET | `memory_list` | Recent records, filterable by namespace/tag |
| `forget` | DELETE | `memory_delete` | Delete a record (owner only) |
| `memory-history` | GET | `memory_history` | Audit trail: who changed what, when |
| `rollback-memory` | UPDATE | `memory_rollback` | Restore an earlier version (as a new version) |
| `memory-stats` | GET | `memory_stats` | Counts by namespace and owner |
| `export-memories` | GET | `memory_export` | Portable `memory-agent/snapshot@1` JSON snapshot |

Action inputs are scalars only (string/integer/number/boolean), so
`remember` takes the value as JSON text in `valueJson` (plain text is
stored as a string) and tags as comma-separated text. Tool errors —
version conflicts, private-record denials, missing keys — come back
in-band as `{error: "..."}` so the calling agent can react, mirroring
the Python MCP server.

Layout: `manifest.yml` (modules/actions/functions/permissions),
`src/index.js` (one exported handler per action, wired to
`@forge/kvs`), `src/memory.js` (dependency-free tool logic, a port of
`memory_agent/store.py` semantics), `test/memory.test.js` (the same
handlers against an in-memory store).

## Try it locally (no Atlassian account)

```bash
cd forge-app
npm test        # node --test; exercises all nine tools offline
```

## Install on your Atlassian site

Prerequisites: Node.js, a Jira or Confluence Cloud site where you are
an admin and Rovo is activated, and the Forge CLI
(`@forge/cli` 13.3.0 or higher for `rovo:mcp`):

```bash
npm install -g @forge/cli@latest
forge login          # Atlassian account + API token, per CLI prompts
cd forge-app
npm install          # installs @forge/kvs
```

1. **Register once.** This scaffold ships without an `app.id`;
   registering creates the app under your account and writes the ID
   into `manifest.yml`:

   ```bash
   forge register     # choose a Developer Space, name the app
   ```

   Do not re-run `forge register` on an app that already has an ID —
   it mints a new app ID and disconnects the previous environments
   and storage. Commit the updated `manifest.yml` after registering.

2. **Deploy, then install** (deploy must come first; installation
   links the deployed app to a site):

   ```bash
   forge deploy       # builds and deploys to the development environment
   forge install      # pick Jira or Confluence, confirm the
                      # storage:app scope, enter your site URL
                      # (e.g. example.atlassian.net)
   ```

   If you later change scopes in `manifest.yml`, run `forge deploy`
   and `forge install` again (or `forge install --upgrade`).

3. **Use the tools in Rovo Studio.** In Jira/Confluence open
   **Ask Rovo → Create agent** (skip to the manual step), then
   **Tools → Add tools → Connected apps**, select this app and the
   memory tools, name the agent and **Publish**. Then ask it things
   like *"Remember in namespace product-launch, key pricing, as agent
   researcher: the team plan is USD 15/month"* and, in a second agent,
   *"Search memories for pricing as agent writer."* The `agent`
   identity in each call is what provenance and visibility checks use,
   so give each agent a stable name.

4. **(Optional) Connect a third-party MCP client.** External exposure
   is off by default: a site/org admin enables it under
   **Atlassian Administration → Apps → Sites → your site → Connected
   apps**, selecting this app and turning on the tools to expose. The
   app's tools are then reachable at
   `https://mcp.atlassian.com/forge/<appId>`, where `<appId>` is the
   UUID part of `app.id` in `manifest.yml` (after
   `ari:cloud:ecosystem::app/`). Add that URL to the client's remote
   MCP configuration; connecting opens an OAuth consent screen.

## Share an installation link (e.g. for judges)

Anyone who is not a contributor of the app needs an installation
link. Per Atlassian's
[Distribute your apps](https://developer.atlassian.com/platform/forge/distribute-your-apps/)
guide:

1. Deploy to production: `forge deploy -e production`
2. In the Atlassian developer console, open the app →
   **Distribution** → under *Distribution controls* select **Edit**.
3. Choose **Sharing** (anyone with the link; *Sharing within
   organization* only works for people in your own organization),
   fill in the app details (including support/privacy links the form
   asks for), and **Save changes**.
4. Select which Atlassian apps (Jira and/or Confluence) the link
   installs onto, copy the **installation link**, and send it to the
   installer — they must be an admin of their site.

Notes: an app with a license in its manifest or one already submitted
for Marketplace listing cannot be shared by installation link (share
an unlicensed copy instead). Generating a new link disables the old
one. There is no pre-made link in this repo — it can only be created
from the developer console after steps 1–3, for your registered app.

## Limits and honest caveats

- **Identity is cooperative, not authenticated.** The `agent` input is
  a name the calling agent supplies; it drives provenance and the
  private/team/public visibility rules, but it is not tied to an
  Atlassian account. Treat `private` as protection against accidental
  leakage between agents, not as a security boundary against site
  users who can invoke the tools.
- **One site, one memory.** Forge storage is per app installation, so
  each site gets an isolated store. Use `export-memories` snapshots
  to hand context between sites or back to the Python store.
- **Index races.** Records are stored one KVS key each, plus a shared
  index key for list/search/stats. Two agents creating *different*
  records in the same instant can race on the index; the record is
  still stored and reachable by `recall`. Same-record writes are
  guarded by `expectedVersion` as in the Python store.
- `rovo:mcp` is in Preview at Atlassian; the manifest already carries
  the `app.rovo` discovery metadata required from 2027-01-05.

## References

- [Rovo MCP module reference](https://developer.atlassian.com/platform/forge/manifest-reference/modules/rovo-mcp/)
- [Read Jira issues with a Rovo MCP tool](https://developer.atlassian.com/platform/forge/read-jira-issues-with-a-rovo-mcp-tool/) (tutorial this scaffold follows)
- [Action module reference](https://developer.atlassian.com/platform/forge/manifest-reference/modules/rovo-action/)
- [Forge manifest reference](https://developer.atlassian.com/platform/forge/manifest-reference/)
- [Key-value store](https://developer.atlassian.com/platform/forge/storage-reference/kvs/)
- [Distribute your apps](https://developer.atlassian.com/platform/forge/distribute-your-apps/)
