// memory-agent core logic for the Forge app.
//
// This is a dependency-free port of the Python `memory_agent.store`
// semantics (provenance, optimistic concurrency, visibility scopes,
// ranked search, TTL, append-only history, rollback, snapshots) onto a
// minimal async key-value interface:
//
//     store.get(key)        -> value | undefined
//     store.set(key, value) -> void
//     store.delete(key)     -> void
//
// `src/index.js` wires that interface to Forge hosted storage
// (`@forge/kvs`); the tests wire it to an in-memory Map, so every tool
// can be exercised locally with `npm test` and no Atlassian account.
//
// Storage layout (per app installation, i.e. per site):
//   mem:index                 -> [{namespace, key}, ...]
//   mem:<ns>:<key>            -> one record, history embedded
// Namespace/key are encodeURIComponent-escaped inside the KVS key.
// Embedding the history in the record keeps each write to one record
// key plus (on create/delete) the index key. The index is the one
// read-modify-write value, so two agents creating *different* records
// in the same instant can race on it; the record itself is still
// stored and reachable by recall, and the next create re-adds only its
// own entry. Same-record writes are guarded by expectedVersion.

export const VISIBILITIES = ['private', 'team', 'public'];
const INDEX_KEY = 'mem:index';

export class MemoryToolError extends Error {
  constructor(name, message) {
    super(`${name}: ${message}`);
    this.name = name;
  }
}

const notFound = (ns, key) =>
  new MemoryToolError('NotFoundError', `no memory at ${ns}/${key}`);
const denied = (msg) => new MemoryToolError('PermissionDeniedError', msg);
const conflict = (ns, key, expected, actual) =>
  new MemoryToolError(
    'VersionConflictError',
    `version conflict on ${ns}/${key}: expected ${expected}, found ${actual}`,
  );
const invalid = (msg) => new MemoryToolError('ValueError', msg);

function recordKey(namespace, key) {
  return `mem:${encodeURIComponent(namespace)}:${encodeURIComponent(key)}`;
}

function nowSeconds() {
  return Date.now() / 1000;
}

function tokens(text) {
  return String(text).toLowerCase().match(/[a-z0-9_]+/g) || [];
}

function requireFields(payload, fields) {
  for (const field of fields) {
    if (payload[field] === undefined || payload[field] === null || payload[field] === '') {
      throw invalid(`${field} is required`);
    }
  }
}

// Action inputs are scalars only (string/integer/number/boolean), so
// structured values cross the manifest boundary as JSON text and tag
// lists as comma-separated text. Plain (non-JSON) text is accepted as
// a string value so an agent can remember a sentence without escaping.
export function parseValueJson(valueJson) {
  if (typeof valueJson !== 'string') return valueJson;
  try {
    return JSON.parse(valueJson);
  } catch {
    return valueJson;
  }
}

export function parseTags(tags) {
  if (Array.isArray(tags)) return [...new Set(tags.map((t) => String(t).trim().toLowerCase()).filter(Boolean))].sort();
  if (!tags) return [];
  return [...new Set(String(tags).split(',').map((t) => t.trim().toLowerCase()).filter(Boolean))].sort();
}

function canRead(record, agent) {
  return record.visibility === 'team' || record.visibility === 'public' || record.owner === agent;
}

function publicRecord(record) {
  const { history, ...rest } = record;
  return rest;
}

export function createMemoryTools(store) {
  async function loadIndex() {
    return (await store.get(INDEX_KEY)) || [];
  }

  async function saveIndex(index) {
    await store.set(INDEX_KEY, index);
  }

  // Returns the live record or undefined; an expired record is deleted
  // (and de-indexed) on first touch, mirroring the Python store.
  async function fetch(namespace, key) {
    const record = await store.get(recordKey(namespace, key));
    if (!record) return undefined;
    if (record.expires_at !== null && record.expires_at !== undefined
        && record.expires_at <= nowSeconds()) {
      await store.delete(recordKey(namespace, key));
      const index = await loadIndex();
      await saveIndex(index.filter((e) => !(e.namespace === namespace && e.key === key)));
      return undefined;
    }
    return record;
  }

  async function allVisible(agent, namespace) {
    const index = await loadIndex();
    const records = [];
    for (const entry of index) {
      if (namespace && entry.namespace !== namespace) continue;
      const record = await fetch(entry.namespace, entry.key);
      if (record && canRead(record, agent)) records.push(record);
    }
    records.sort((a, b) => b.updated_at - a.updated_at);
    return records;
  }

  async function remember(payload = {}) {
    requireFields(payload, ['namespace', 'key', 'agent']);
    if (payload.valueJson === undefined && payload.value === undefined) {
      throw invalid('valueJson is required');
    }
    const { namespace, key, agent } = payload;
    const visibility = payload.visibility || 'team';
    if (!VISIBILITIES.includes(visibility)) {
      throw invalid(`visibility must be one of ${VISIBILITIES.join('/')}, got ${visibility}`);
    }
    const value = payload.value !== undefined ? payload.value : parseValueJson(payload.valueJson);
    const tags = parseTags(payload.tags);
    const now = nowSeconds();
    const expiresAt = payload.ttlSeconds ? now + Number(payload.ttlSeconds) : null;
    const existing = await fetch(namespace, key);

    if (!existing) {
      if (payload.expectedVersion !== undefined && payload.expectedVersion !== null
          && Number(payload.expectedVersion) !== 0) {
        throw conflict(namespace, key, payload.expectedVersion, 0);
      }
      const record = {
        namespace, key, value, owner: agent, visibility, tags,
        version: 1, source: payload.source || '',
        created_at: now, updated_at: now, expires_at: expiresAt,
        history: [{ action: 'create', actor: agent, version: 1, value, note: '', ts: now }],
      };
      await store.set(recordKey(namespace, key), record);
      const index = await loadIndex();
      if (!index.some((e) => e.namespace === namespace && e.key === key)) {
        index.push({ namespace, key });
        await saveIndex(index);
      }
      return publicRecord(record);
    }

    if (existing.visibility === 'private' && existing.owner !== agent) {
      throw denied(`${namespace}/${key} is private to ${existing.owner}`);
    }
    if (payload.expectedVersion !== undefined && payload.expectedVersion !== null
        && Number(payload.expectedVersion) !== existing.version) {
      throw conflict(namespace, key, payload.expectedVersion, existing.version);
    }
    // Owner/visibility only change when the owner rewrites; a teammate
    // editing shared memory keeps the original owner (Python parity).
    const isOwner = existing.owner === agent;
    const record = {
      ...existing,
      value,
      owner: isOwner ? agent : existing.owner,
      visibility: isOwner ? visibility : existing.visibility,
      tags,
      version: existing.version + 1,
      source: payload.source || existing.source,
      updated_at: now,
      expires_at: expiresAt,
      history: [...existing.history,
        { action: 'update', actor: agent, version: existing.version + 1, value, note: '', ts: now }],
    };
    await store.set(recordKey(namespace, key), record);
    return publicRecord(record);
  }

  async function recall(payload = {}) {
    requireFields(payload, ['namespace', 'key', 'agent']);
    const record = await fetch(payload.namespace, payload.key);
    if (!record) throw notFound(payload.namespace, payload.key);
    if (!canRead(record, payload.agent)) {
      throw denied(`${payload.namespace}/${payload.key} is private to ${record.owner}`);
    }
    return publicRecord(record);
  }

  async function search(payload = {}) {
    requireFields(payload, ['query', 'agent']);
    const queryTokens = tokens(payload.query);
    if (!queryTokens.length) return [];
    const wantedTags = parseTags(payload.tags);
    const limit = payload.limit ? Number(payload.limit) : 20;
    const hits = [];
    for (const record of await allVisible(payload.agent, payload.namespace)) {
      if (wantedTags.length && !wantedTags.every((t) => record.tags.includes(t))) continue;
      const keyTokens = tokens(record.key);
      const valueText = typeof record.value === 'string'
        ? record.value : JSON.stringify(record.value);
      const valueTokens = tokens(valueText);
      let score = 0;
      for (const tok of queryTokens) {
        score += 3.0 * keyTokens.filter((t) => t === tok).length;
        score += 2.0 * (record.tags.includes(tok) ? 1 : 0);
        score += 1.0 * Math.min(valueTokens.filter((t) => t === tok).length, 5);
        if (keyTokens.some((t) => t.startsWith(tok) && t !== tok)) score += 1.0;
      }
      if (score > 0) hits.push({ score, ...publicRecord(record) });
    }
    hits.sort((a, b) => (b.score - a.score) || (b.updated_at - a.updated_at));
    return hits.slice(0, limit);
  }

  async function listMemories(payload = {}) {
    requireFields(payload, ['agent']);
    const limit = payload.limit ? Number(payload.limit) : 100;
    let records = await allVisible(payload.agent, payload.namespace);
    if (payload.tag) {
      const tag = String(payload.tag).toLowerCase();
      records = records.filter((r) => r.tags.includes(tag));
    }
    return records.slice(0, limit).map(publicRecord);
  }

  async function forget(payload = {}) {
    requireFields(payload, ['namespace', 'key', 'agent']);
    const record = await fetch(payload.namespace, payload.key);
    if (!record) return { deleted: false };
    if (record.owner !== payload.agent) {
      throw denied(`only owner ${record.owner} may delete ${payload.namespace}/${payload.key}`);
    }
    await store.delete(recordKey(payload.namespace, payload.key));
    const index = await loadIndex();
    await saveIndex(index.filter(
      (e) => !(e.namespace === payload.namespace && e.key === payload.key)));
    return { deleted: true };
  }

  async function memoryHistory(payload = {}) {
    requireFields(payload, ['namespace', 'key']);
    const record = await store.get(recordKey(payload.namespace, payload.key));
    if (!record) return [];
    const limit = payload.limit ? Number(payload.limit) : 50;
    return [...record.history].reverse().slice(0, limit);
  }

  async function rollbackMemory(payload = {}) {
    requireFields(payload, ['namespace', 'key', 'agent', 'toVersion']);
    const record = await fetch(payload.namespace, payload.key);
    if (!record) throw notFound(payload.namespace, payload.key);
    if (!canRead(record, payload.agent)) {
      throw denied(`${payload.namespace}/${payload.key} is private to ${record.owner}`);
    }
    const toVersion = Number(payload.toVersion);
    const snapshot = [...record.history].reverse()
      .find((h) => h.version === toVersion && h.value !== null && h.value !== undefined);
    if (!snapshot) {
      throw new MemoryToolError(
        'NotFoundError',
        `no snapshot of ${payload.namespace}/${payload.key} at version ${toVersion}`);
    }
    const restored = await remember({
      namespace: payload.namespace, key: payload.key, agent: payload.agent,
      value: snapshot.value, visibility: record.visibility,
      tags: record.tags, source: `rollback to v${toVersion}`,
    });
    // Append the rollback marker to the history remember() just wrote.
    const after = await store.get(recordKey(payload.namespace, payload.key));
    after.history.push({
      action: 'rollback', actor: payload.agent, version: restored.version,
      value: snapshot.value, note: `restored v${toVersion}`, ts: nowSeconds(),
    });
    await store.set(recordKey(payload.namespace, payload.key), after);
    return restored;
  }

  async function memoryStats(payload = {}) {
    requireFields(payload, ['agent']);
    const records = await allVisible(payload.agent);
    const namespaces = {};
    const owners = {};
    let historyEvents = 0;
    for (const record of records) {
      namespaces[record.namespace] = (namespaces[record.namespace] || 0) + 1;
      owners[record.owner] = (owners[record.owner] || 0) + 1;
      historyEvents += record.history.length;
    }
    return { records: records.length, namespaces, owners, history_events: historyEvents };
  }

  async function exportMemories(payload = {}) {
    requireFields(payload, ['agent']);
    const records = await allVisible(payload.agent, payload.namespace);
    return {
      format: 'memory-agent/snapshot@1',
      exported_at: nowSeconds(),
      records: records.map(publicRecord),
    };
  }

  return {
    remember, recall, search, listMemories, forget,
    memoryHistory, rollbackMemory, memoryStats, exportMemories,
  };
}

// Wrap tool functions as Forge action handlers: the payload is the
// action inputs object, and tool errors come back in-band as
// {error: "..."} so the calling agent can react (e.g. re-read after a
// version conflict) instead of the invocation failing opaquely. This
// mirrors the Python MCP server's isError content.
export function createHandlers(store) {
  const tools = createMemoryTools(store);
  const handlers = {};
  for (const [name, fn] of Object.entries(tools)) {
    handlers[name] = async (payload = {}) => {
      try {
        return await fn(payload || {});
      } catch (err) {
        return { error: err.message || String(err) };
      }
    };
  }
  return handlers;
}

// In-memory store with the same async shape as the KVS adapter in
// index.js; used by the tests (and handy for local experiments).
export function createInMemoryStore() {
  const map = new Map();
  return {
    async get(key) {
      const value = map.get(key);
      return value === undefined ? undefined : structuredClone(value);
    },
    async set(key, value) {
      map.set(key, structuredClone(value));
    },
    async delete(key) {
      map.delete(key);
    },
  };
}
