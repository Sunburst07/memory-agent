import time
import unittest

from memory_agent import (
    MemoryStore, NotFoundError, PermissionDeniedError, VersionConflictError,
)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore(":memory:")

    def tearDown(self):
        self.store.close()

    def test_write_read_roundtrip_with_provenance(self):
        rec = self.store.write("proj", "goal", "ship it", agent="alice",
                               tags=["Plan", "q1"], source="kickoff")
        self.assertEqual(rec.version, 1)
        self.assertEqual(rec.tags, ["plan", "q1"])
        got = self.store.read("proj", "goal", agent="bob")
        self.assertEqual(got.value, "ship it")
        self.assertEqual(got.owner, "alice")
        self.assertEqual(got.source, "kickoff")

    def test_structured_values(self):
        value = {"nested": [1, 2, {"x": True}], "n": None}
        self.store.write("p", "k", value, agent="a")
        self.assertEqual(self.store.get("p", "k", agent="b"), value)

    def test_update_increments_version_keeps_owner(self):
        self.store.write("p", "k", "v1", agent="alice")
        rec = self.store.write("p", "k", "v2", agent="bob")
        self.assertEqual(rec.version, 2)
        self.assertEqual(rec.owner, "alice")
        self.assertEqual(self.store.get("p", "k", agent="carol"), "v2")

    def test_optimistic_concurrency(self):
        self.store.write("p", "k", "v1", agent="alice", expected_version=0)
        with self.assertRaises(VersionConflictError):
            self.store.write("p", "k", "again", agent="bob",
                             expected_version=0)
        self.store.write("p", "k", "v2", agent="bob", expected_version=1)
        with self.assertRaises(VersionConflictError) as ctx:
            self.store.write("p", "k", "stale", agent="alice",
                             expected_version=1)
        self.assertEqual(ctx.exception.actual, 2)

    def test_private_visibility(self):
        self.store.write("p", "secret", 42, agent="alice",
                         visibility="private")
        self.assertEqual(self.store.get("p", "secret", agent="alice"), 42)
        with self.assertRaises(PermissionDeniedError):
            self.store.read("p", "secret", agent="bob")
        with self.assertRaises(PermissionDeniedError):
            self.store.write("p", "secret", 0, agent="bob")
        self.assertEqual([r.key for r in self.store.list(agent="bob")], [])
        self.assertEqual(self.store.search("secret", agent="bob"), [])

    def test_invalid_visibility_rejected(self):
        with self.assertRaises(ValueError):
            self.store.write("p", "k", 1, agent="a", visibility="friends")

    def test_missing_key(self):
        with self.assertRaises(NotFoundError):
            self.store.read("p", "nope", agent="a")
        self.assertIsNone(self.store.get("p", "nope", agent="a"))
        self.assertEqual(self.store.get("p", "nope", agent="a", default=7), 7)

    def test_ttl_expiry(self):
        self.store.write("p", "temp", "gone soon", agent="a",
                         ttl_seconds=0.05)
        self.assertEqual(self.store.get("p", "temp", agent="a"), "gone soon")
        time.sleep(0.08)
        self.assertIsNone(self.store.get("p", "temp", agent="a"))
        actions = [e["action"] for e in self.store.history("p", "temp")]
        self.assertIn("expire", actions)

    def test_search_ranking_and_filters(self):
        self.store.write("p", "pricing-plan", "twenty dollars",
                         agent="a", tags=["pricing"])
        self.store.write("p", "meeting-notes",
                         "we mentioned pricing once in passing", agent="a")
        self.store.write("other", "pricing-faq", "pricing pricing",
                         agent="a")
        hits = self.store.search("pricing", agent="b", namespace="p")
        self.assertEqual([h["record"].key for h in hits],
                         ["pricing-plan", "meeting-notes"])
        tagged = self.store.search("pricing", agent="b", tags=["pricing"])
        self.assertEqual([h["record"].key for h in tagged], ["pricing-plan"])
        self.assertEqual(self.store.search("   ", agent="b"), [])

    def test_delete_owner_only(self):
        self.store.write("p", "k", "v", agent="alice")
        with self.assertRaises(PermissionDeniedError):
            self.store.delete("p", "k", agent="bob")
        self.assertTrue(self.store.delete("p", "k", agent="alice"))
        self.assertFalse(self.store.delete("p", "k", agent="alice"))

    def test_history_and_rollback(self):
        self.store.write("p", "doc", "draft 1", agent="alice")
        self.store.write("p", "doc", "draft 2", agent="bob")
        self.store.write("p", "doc", "broken", agent="bob")
        events = self.store.history("p", "doc")
        self.assertEqual([e["actor"] for e in events],
                         ["bob", "bob", "alice"])
        rec = self.store.rollback("p", "doc", to_version=1, agent="alice")
        self.assertEqual(rec.value, "draft 1")
        self.assertEqual(rec.version, 4)
        with self.assertRaises(NotFoundError):
            self.store.rollback("p", "doc", to_version=99, agent="alice")

    def test_namespaces_isolate(self):
        self.store.write("a", "k", 1, agent="x")
        self.store.write("b", "k", 2, agent="x")
        self.assertEqual(self.store.get("a", "k", agent="y"), 1)
        self.assertEqual(self.store.get("b", "k", agent="y"), 2)
        stats = self.store.stats(agent="y")
        self.assertEqual(stats["namespaces"], {"a": 1, "b": 1})
        self.assertEqual(stats["records"], 2)

    def test_export_import_snapshot(self):
        self.store.write("p", "shared", [1, 2], agent="alice")
        self.store.write("p", "mine", "secret", agent="alice",
                         visibility="private")
        snapshot = self.store.export_snapshot(agent="bob")
        self.assertEqual([r["key"] for r in snapshot["records"]], ["shared"])
        other = MemoryStore(":memory:")
        self.assertEqual(other.import_snapshot(snapshot, agent="bob"),
                         {"imported": 1, "skipped": 0})
        self.assertEqual(other.import_snapshot(snapshot, agent="bob"),
                         {"imported": 0, "skipped": 1})
        self.assertEqual(
            other.import_snapshot(snapshot, agent="bob", overwrite=True),
            {"imported": 1, "skipped": 0})
        with self.assertRaises(ValueError):
            other.import_snapshot({"format": "nope"}, agent="bob")
        other.close()

    def test_list_tag_filter(self):
        self.store.write("p", "a", 1, agent="x", tags=["red"])
        self.store.write("p", "b", 2, agent="x", tags=["blue"])
        self.assertEqual(
            [r.key for r in self.store.list(agent="x", tag="red")], ["a"])


if __name__ == "__main__":
    unittest.main()
