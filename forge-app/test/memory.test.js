// Local tests for the Forge memory tools: no Atlassian account, no
// @forge/kvs — the same handler factory index.js uses, wired to an
// in-memory store. Run with `npm test` (node --test).

import test from 'node:test';
import assert from 'node:assert/strict';
import { createHandlers, createInMemoryStore, parseTags, parseValueJson } from '../src/memory.js';

function fresh() {
  return createHandlers(createInMemoryStore());
}

test('remember / recall / search flow across agents', async () => {
  const h = fresh();
  const rec = await h.remember({
    namespace: 'product-launch', key: 'pricing', agent: 'researcher',
    valueJson: '{"plan":"team","price_usd_month":20}',
    tags: 'pricing, launch', source: 'competitor scan',
  });
  assert.equal(rec.version, 1);
  assert.equal(rec.owner, 'researcher');
  assert.deepEqual(rec.value, { plan: 'team', price_usd_month: 20 });
  assert.deepEqual(rec.tags, ['launch', 'pricing']);

  const got = await h.recall({ namespace: 'product-launch', key: 'pricing', agent: 'writer' });
  assert.equal(got.value.price_usd_month, 20);

  const hits = await h.search({ query: 'pricing', agent: 'writer' });
  assert.equal(hits[0].key, 'pricing');
  assert.ok(hits[0].score > 0);
});

test('plain text valueJson is stored as a string', async () => {
  const h = fresh();
  const rec = await h.remember({
    namespace: 'notes', key: 'standup', agent: 'a', valueJson: 'ship on Friday',
  });
  assert.equal(rec.value, 'ship on Friday');
  assert.equal(parseValueJson('42'), 42);
  assert.deepEqual(parseTags('B, a, b'), ['a', 'b']);
});

test('optimistic concurrency rejects stale writes in-band', async () => {
  const h = fresh();
  await h.remember({ namespace: 'p', key: 'k', agent: 'a', valueJson: '1', expectedVersion: 0 });
  const dupe = await h.remember({
    namespace: 'p', key: 'k', agent: 'b', valueJson: '2', expectedVersion: 0,
  });
  assert.match(dupe.error, /VersionConflictError/);
  const stale = await h.remember({
    namespace: 'p', key: 'k', agent: 'b', valueJson: '2', expectedVersion: 5,
  });
  assert.match(stale.error, /expected 5, found 1/);
  const ok = await h.remember({
    namespace: 'p', key: 'k', agent: 'b', valueJson: '2', expectedVersion: 1,
  });
  assert.equal(ok.version, 2);
  assert.equal(ok.owner, 'a'); // teammate edit keeps the original owner
});

test('private records never leak to teammates', async () => {
  const h = fresh();
  await h.remember({
    namespace: 'p', key: 'secret', agent: 'a', valueJson: '"x"', visibility: 'private',
  });
  await h.remember({ namespace: 'p', key: 'open', agent: 'a', valueJson: '"y"' });
  const denied = await h.recall({ namespace: 'p', key: 'secret', agent: 'b' });
  assert.match(denied.error, /PermissionDeniedError/);
  assert.deepEqual((await h.listMemories({ agent: 'b' })).map((r) => r.key), ['open']);
  assert.deepEqual(await h.search({ query: 'secret', agent: 'b' }), []);
  const snapshot = await h.exportMemories({ agent: 'b' });
  assert.deepEqual(snapshot.records.map((r) => r.key), ['open']);
  assert.equal((await h.memoryStats({ agent: 'b' })).records, 1);
});

test('only the owner may forget; history and rollback work', async () => {
  const h = fresh();
  await h.remember({ namespace: 'p', key: 'doc', agent: 'a', valueJson: '"one"' });
  await h.remember({ namespace: 'p', key: 'doc', agent: 'b', valueJson: '"two"' });
  assert.match((await h.forget({ namespace: 'p', key: 'doc', agent: 'b' })).error,
    /only owner a may delete/);

  const history = await h.memoryHistory({ namespace: 'p', key: 'doc' });
  assert.deepEqual(history.map((e) => [e.action, e.actor]), [['update', 'b'], ['create', 'a']]);

  const restored = await h.rollbackMemory({
    namespace: 'p', key: 'doc', agent: 'a', toVersion: 1,
  });
  assert.equal(restored.value, 'one');
  assert.equal(restored.version, 3); // restore is a new version
  const after = await h.memoryHistory({ namespace: 'p', key: 'doc' });
  assert.equal(after[0].action, 'rollback');

  assert.deepEqual(await h.forget({ namespace: 'p', key: 'doc', agent: 'a' }), { deleted: true });
  assert.deepEqual(await h.forget({ namespace: 'p', key: 'doc', agent: 'a' }), { deleted: false });
});

test('TTL expiry, stats and snapshot shape', async () => {
  const h = fresh();
  await h.remember({
    namespace: 'p', key: 'ephemeral', agent: 'a', valueJson: '"gone"', ttlSeconds: -1,
  });
  await h.remember({ namespace: 'p', key: 'kept', agent: 'a', valueJson: '"here"' });
  assert.match((await h.recall({ namespace: 'p', key: 'ephemeral', agent: 'a' })).error,
    /NotFoundError/);
  const stats = await h.memoryStats({ agent: 'a' });
  assert.equal(stats.records, 1);
  assert.deepEqual(stats.namespaces, { p: 1 });
  const snapshot = await h.exportMemories({ agent: 'a', namespace: 'p' });
  assert.equal(snapshot.format, 'memory-agent/snapshot@1');
  assert.equal(snapshot.records[0].key, 'kept');
  assert.equal(snapshot.records[0].history, undefined); // history stays internal
});

test('validation errors are returned, not thrown', async () => {
  const h = fresh();
  assert.match((await h.remember({ namespace: 'p', key: 'k', agent: 'a' })).error,
    /valueJson is required/);
  assert.match((await h.remember({
    namespace: 'p', key: 'k', agent: 'a', valueJson: '1', visibility: 'secret',
  })).error, /visibility must be one of/);
  assert.match((await h.recall({ namespace: 'p', key: 'missing', agent: 'a' })).error,
    /NotFoundError/);
});
