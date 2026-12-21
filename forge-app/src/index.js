// Forge entry point: wires the memory tools (src/memory.js) to Forge
// hosted storage and exports one handler per action declared in
// manifest.yml. The `rovo:mcp` module in the manifest exposes those
// actions as MCP tools to Rovo Studio custom agents (and, once an
// admin enables external exposure, to third-party MCP clients).
//
// Each handler receives the action's inputs as its payload and returns
// a JSON-serializable value; tool errors return as {error: "..."}
// (see createHandlers in memory.js).

import { kvs } from '@forge/kvs';
import { createHandlers } from './memory.js';

// Forge KVS: get returns undefined for a missing key, set stores any
// JSON value, delete succeeds whether the key exists or not.
// Requires the `storage:app` scope declared in manifest.yml.
const kvsStore = {
  get: (key) => kvs.get(key),
  set: (key, value) => kvs.set(key, value),
  delete: (key) => kvs.delete(key),
};

const handlers = createHandlers(kvsStore);

// Handler names must match the `handler: index.<name>` entries in
// manifest.yml; tests/test_forge_manifest.py in the repo root checks
// that the manifest, these exports, and the nine Python MCP tools
// stay in sync.
export const remember = handlers.remember; // memory_write
export const recall = handlers.recall; // memory_read
export const search = handlers.search; // memory_search
export const listMemories = handlers.listMemories; // memory_list
export const forget = handlers.forget; // memory_delete
export const memoryHistory = handlers.memoryHistory; // memory_history
export const rollbackMemory = handlers.rollbackMemory; // memory_rollback
export const memoryStats = handlers.memoryStats; // memory_stats
export const exportMemories = handlers.exportMemories; // memory_export
