# memory-agent — Shared Memory for Multi-Agent Systems

**One store, many agents.** When several agents work on the same task, the
context one agent discovers usually dies inside its own conversation. The
next agent starts cold, re-asks the same questions, and overwrites work it
never saw. `memory-agent` gives the whole team a shared, durable memory
with provenance, versioning, and conflict safety — exposed as a Python
library, a CLI, and a [Model Context Protocol (MCP)](https://modelcontextprotocol.io)
server that any MCP host can plug into.

Zero dependencies: Python 3.10+ standard library and one SQLite file.

## Why not just a shared file or a vector DB?

| Problem | Shared JSON file | Vector DB | memory-agent |
|---|---|---|---|
| Two agents write at once | Last writer wins, silently | Last writer wins | Optimistic concurrency: stale writes are rejected |
| "Who said this, and when?" | Unknown | Metadata, if you remembered | Provenance on every record and every edit |
| One agent's scratch notes leak to all | Yes | Yes | `private` / `team` / `public` visibility scopes |
| A bad edit corrupts context | Restore from backup | Gone | Append-only audit history + one-call rollback |
| Temporary context piles up forever | Yes | Yes | Per-record TTL with automatic expiry |
| Hand context to another team/process | Copy the file, hope | Export embeddings | Portable JSON snapshot export/import |

## Features

- **Shared namespaces** — isolate projects (`product-launch`, `support`, …)
  while agents share freely inside one.
- **Provenance** — every record stores owner, source, timestamps; every
  edit lands in an append-only history with the acting agent's identity.
- **Optimistic concurrency** — pass `expected_version` (the version you
  last read, `0` for create-only); a conflicting write raises
  `VersionConflictError` instead of clobbering a teammate's update.
- **Visibility scopes** — `private` records are readable/writable only by
  their owner and never appear in teammates' lists, searches, or exports.
  Only the owner can delete.
- **Ranked search** — keyword search over keys, tags, and values; key/tag
  hits outrank incidental mentions, so the memory *about* a topic wins.
- **TTL** — ephemeral context expires on its own.
- **Rollback** — restore any earlier version; the restore itself is a new
  version, so history is never rewritten.
- **Snapshots** — export/import a portable JSON snapshot for handoff
  between processes, machines, or teams.
- **MCP server** — stdio JSON-RPC 2.0 (`initialize`, `tools/list`,
  `tools/call`, `ping`) with nine tools; tool errors are reported in-band
  so a calling agent can react (for example, re-read after a conflict).

## Quickstart

```bash
git clone <this-repo> && cd memory-agent
python3 demo.py                 # three agents share one memory
python3 -m unittest discover -s tests -v
python3 meko_adapter.py --mock demo   # Meko adapter, offline mock
```

No installation step is needed to run the demo or tests. To install the
`memory-agent` command:

```bash
pip install .
```

### Python API

```python
from memory_agent import MemoryStore, VersionConflictError

store = MemoryStore("team-memory.db")

# Researcher publishes a finding
store.write("product-launch", "pricing",
            {"plan": "team", "price_usd_month": 20},
            agent="researcher", tags=["pricing"],
            source="competitor scan")

# Writer, in a different process, picks it up
pricing = store.get("product-launch", "pricing", agent="writer")

# Reviewer corrects it; a stale write from the writer is rejected
store.write("product-launch", "pricing",
            {"plan": "team", "price_usd_month": 15}, agent="reviewer")
try:
    store.write("product-launch", "pricing", {"price_usd_month": 20},
                agent="writer", expected_version=1)
except VersionConflictError:
    pricing = store.get("product-launch", "pricing", agent="writer")

# Search, audit, roll back
hits = store.search("pricing seats", agent="writer")
trail = store.history("product-launch", "pricing")
store.rollback("product-launch", "pricing", to_version=1, agent="reviewer")
```

### CLI

```bash
python3 -m memory_agent --db team.db --agent researcher \
    write product-launch pricing '{"price_usd_month": 20}' --tags pricing
python3 -m memory_agent --db team.db --agent writer \
    search pricing --namespace product-launch
python3 -m memory_agent --db team.db stats
```

### MCP server

Add this to your MCP host's configuration (see
[`examples/mcp-client-config.json`](examples/mcp-client-config.json)):

```json
{
  "mcpServers": {
    "memory-agent": {
      "command": "python3",
      "args": ["-m", "memory_agent.mcp_server", "--db", "team-memory.db"],
      "cwd": "/path/to/memory-agent"
    }
  }
}
```

Every agent connected to the same server (and database file) now shares
one memory. Each tool call carries an `agent` identity used for
provenance and visibility checks.

| MCP tool | Purpose |
|---|---|
| `memory_write` | Create/update a record (`expected_version` for conflict safety) |
| `memory_read` | Read one record by namespace + key |
| `memory_search` | Ranked keyword search across keys, tags, values |
| `memory_list` | Recent records, filterable by namespace/tag |
| `memory_delete` | Delete a record (owner only) |
| `memory_history` | Audit trail: who changed what, when |
| `memory_rollback` | Restore an earlier version |
| `memory_stats` | Counts by namespace and owner |
| `memory_export` | Portable JSON snapshot for handoff |

## Atlassian Forge app (Rovo MCP)

[`forge-app/`](forge-app/) packages the same nine tools as an
Atlassian Forge app: a `rovo:mcp` module exposes `remember`,
`recall`, `search-memories`, `list-memories`, `forget`,
`memory-history`, `rollback-memory`, `memory-stats` and
`export-memories` (mapping 1:1 to the MCP tools above) to Rovo Studio
custom agents, backed by Forge hosted storage with only the
`storage:app` scope. `npm test` in `forge-app/` exercises all nine
tools offline; [forge-app/README.md](forge-app/README.md) walks
through `forge register` → `forge deploy` → `forge install`, adding
the tools to a Rovo agent, enabling third-party MCP access, and
generating a shareable installation link from the developer console.

## ContextCon / Meko adapter

[`meko_adapter.py`](meko_adapter.py) connects memory-agent to a
Meko (by YugabyteDB) datapack — Meko's single MCP
endpoint exposes `context_search`, memory, knowledge and traces — so
a local team store can publish into governed shared context and pull
one ranked slice back:

| Meko pillar | MCP tool called | Adapter method |
|---|---|---|
| Context search | `context_search` | `context_search(query)` |
| Memory | `memory_add` / `memory_search` | `memory_add(...)`, `memory_search(...)`, `push_snapshot(store, agent)` |
| Knowledge | `knowledgebase_search` / `knowledgebase_upload_document` | `knowledge_search(...)`, `knowledge_upload(...)` |
| Traces | `conversation_create` / `conversation_add_message` | `trace_start(title)`, `trace_event(id, ...)` |

Configuration is environment-only — no endpoint or key is hard-coded
or committed:

```bash
export MEKO_MCP_URL=<your Meko datapack MCP endpoint>
export MEKO_API_KEY=<token, only if your endpoint requires one>
export MEKO_DATAPACK_ID=<optional datapack id>
python3 meko_adapter.py list-tools            # verify the live surface
python3 meko_adapter.py context-search pricing
```

The client speaks MCP streamable HTTP (JSON-RPC 2.0, JSON or SSE
responses, session header honoured) with the standard library only.
Because argument names vary between Meko deployments, it first calls
`tools/list` and adapts its arguments to each tool's declared input
schema; if a tool is missing it fails loudly, listing what the
endpoint does offer, rather than guessing. `push_snapshot` exports
the records visible to an agent (other agents' `private` records
never leave the local store) and writes each into Meko memory with
namespace/key/owner/version/tags/source as metadata, so provenance
survives the trip.

### Offline mock — and what counts as proof of Meko use

No Meko account is needed to develop or evaluate the adapter:

```bash
python3 meko_adapter.py --mock demo     # or MEKO_MOCK=1
python3 -m unittest discover -s tests   # includes adapter tests
```

The mock is an in-memory datapack implementing the same tool names
and result shapes; **every mock result is labelled `"mock": true`,
and mock output is not evidence of live Meko usage.** For a
submission that must demonstrate real Meko use, capture from a live
datapack instead:

1. `MEKO_MCP_URL=... python3 meko_adapter.py list-tools` output
   showing the endpoint's actual tools;
2. a `push_snapshot` (or `memory_add`) followed by
   `context-search` returning that record from the live datapack,
   ideally from a second agent/session to show cross-agent sharing;
3. the trace conversation id from `trace_start`/`trace_event`, and
   a screenshot of the datapack in the Meko UI showing the memory,
   knowledge document and trace.

Keep the endpoint token out of the repo and screenshots; the adapter
reads it only from `MEKO_API_KEY` and never logs it.

## Demo

`python3 demo.py` runs a three-agent launch team end to end: the
researcher publishes findings, the writer drafts from context it never
saw directly, the reviewer corrects a price, a stale write is blocked,
a bad edit is rolled back, and a snapshot is handed to a fresh store —
with private notes never leaking. It uses an in-memory database and
asserts every step, so a clean run is also a smoke test.

## Design notes

- **SQLite, one file.** Durable, transactional, inspectable with any
  SQLite tool, and trivial to back up or ship. A lock makes a single
  store instance thread-safe; separate processes share the file through
  SQLite's own locking.
- **Identity is explicit.** There is no ambient "current user": every
  call names its agent. That is what makes provenance and visibility
  enforceable instead of decorative.
- **History is append-only.** Updates, deletes, expiries, and rollbacks
  are events; current state is a projection. Nothing is silently lost.
- **Search is deterministic.** Token scoring over keys/tags/values needs
  no embedding model, runs offline, and is easy to reason about. The
  store interface leaves room for a semantic index beside it.
- **No dependencies.** The MCP transport is plain JSON-RPC 2.0 over
  stdio, implemented directly, so the server runs anywhere Python does.

## Project layout

```
memory_agent/
  store.py        SQLite shared-memory store (provenance, ACL, TTL, search)
  mcp_server.py   MCP JSON-RPC server over stdio (9 tools)
  cli.py          command-line interface
demo.py           three-agent end-to-end demo (self-checking)
meko_adapter.py   ContextCon/Meko client (context_search/memory/
                  knowledge/traces) with offline mock
forge-app/        Atlassian Forge app: rovo:mcp tools on Forge storage
tests/            unittest suite (store, MCP, Meko adapter, Forge manifest)
examples/         MCP client configuration
```

## Roadmap

- Semantic (embedding) search alongside keyword search
- Subscriptions: notify agents when a namespace they watch changes
- HTTP transport for cross-machine teams, with per-agent tokens
- Memory compaction: summarise stale namespaces into digest records

## License

MIT — see [LICENSE](LICENSE).
