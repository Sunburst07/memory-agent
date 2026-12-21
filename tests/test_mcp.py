import io
import json
import unittest

from memory_agent import MemoryStore
from memory_agent.mcp_server import MCPServer, TOOLS


def call(server, name, arguments, msg_id=1):
    resp = server.handle({
        "jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })
    result = resp["result"]
    return result["isError"], json.loads(result["content"][0]["text"]) \
        if not result["isError"] else result["content"][0]["text"]


class MCPTest(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore(":memory:")
        self.server = MCPServer(self.store)

    def tearDown(self):
        self.store.close()

    def test_initialize_and_ping(self):
        resp = self.server.handle({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05",
                       "capabilities": {}, "clientInfo": {"name": "test"}}})
        self.assertEqual(resp["result"]["serverInfo"]["name"], "memory-agent")
        self.assertEqual(resp["result"]["protocolVersion"], "2024-11-05")
        ping = self.server.handle(
            {"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(ping["result"], {})

    def test_notification_gets_no_response(self):
        self.assertIsNone(self.server.handle(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_unknown_method(self):
        resp = self.server.handle(
            {"jsonrpc": "2.0", "id": 9, "method": "resources/list"})
        self.assertEqual(resp["error"]["code"], -32601)

    def test_tools_list_shape(self):
        resp = self.server.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [t["name"] for t in resp["result"]["tools"]]
        self.assertEqual(names, [t["name"] for t in TOOLS])
        for tool in resp["result"]["tools"]:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertTrue(tool["description"])

    def test_write_read_search_flow(self):
        err, rec = call(self.server, "memory_write", {
            "namespace": "launch", "key": "pricing",
            "value": {"usd": 15}, "agent": "researcher",
            "tags": ["pricing"]})
        self.assertFalse(err)
        self.assertEqual(rec["version"], 1)

        err, got = call(self.server, "memory_read", {
            "namespace": "launch", "key": "pricing", "agent": "writer"})
        self.assertFalse(err)
        self.assertEqual(got["value"], {"usd": 15})
        self.assertEqual(got["owner"], "researcher")

        err, hits = call(self.server, "memory_search", {
            "query": "pricing", "agent": "writer"})
        self.assertFalse(err)
        self.assertEqual(hits[0]["key"], "pricing")
        self.assertGreater(hits[0]["score"], 0)

    def test_tool_errors_are_in_band(self):
        err, text = call(self.server, "memory_read", {
            "namespace": "x", "key": "missing", "agent": "a"})
        self.assertTrue(err)
        self.assertIn("NotFoundError", text)

        call(self.server, "memory_write", {
            "namespace": "x", "key": "k", "value": 1, "agent": "a"})
        err, text = call(self.server, "memory_write", {
            "namespace": "x", "key": "k", "value": 2, "agent": "b",
            "expected_version": 5})
        self.assertTrue(err)
        self.assertIn("VersionConflictError", text)

        err, text = call(self.server, "no_such_tool", {})
        self.assertTrue(err)

    def test_history_rollback_stats_export_tools(self):
        call(self.server, "memory_write", {
            "namespace": "p", "key": "doc", "value": "one", "agent": "a"})
        call(self.server, "memory_write", {
            "namespace": "p", "key": "doc", "value": "two", "agent": "b"})
        err, history = call(self.server, "memory_history", {
            "namespace": "p", "key": "doc"})
        self.assertFalse(err)
        self.assertEqual(len(history), 2)

        err, rec = call(self.server, "memory_rollback", {
            "namespace": "p", "key": "doc", "agent": "a", "to_version": 1})
        self.assertEqual(rec["value"], "one")

        err, stats = call(self.server, "memory_stats", {"agent": "a"})
        self.assertEqual(stats["records"], 1)

        err, snapshot = call(self.server, "memory_export", {"agent": "a"})
        self.assertEqual(snapshot["format"], "memory-agent/snapshot@1")

        err, listed = call(self.server, "memory_list", {"agent": "a"})
        self.assertEqual([r["key"] for r in listed], ["doc"])

        err, deleted = call(self.server, "memory_delete", {
            "namespace": "p", "key": "doc", "agent": "a"})
        self.assertEqual(deleted, {"deleted": True})

    def test_stdio_transport(self):
        requests = "\n".join(json.dumps(m) for m in [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "memory_write", "arguments": {
                 "namespace": "p", "key": "k", "value": "hi",
                 "agent": "a"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "memory_read", "arguments": {
                 "namespace": "p", "key": "k", "agent": "b"}}},
        ]) + "\n"
        out = io.StringIO()
        self.server.serve_stdio(stdin=io.StringIO(requests), stdout=out)
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([line["id"] for line in lines], [1, 2, 3])
        payload = json.loads(lines[2]["result"]["content"][0]["text"])
        self.assertEqual(payload["value"], "hi")


if __name__ == "__main__":
    unittest.main()
