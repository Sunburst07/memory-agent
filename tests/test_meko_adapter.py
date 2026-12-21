import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memory_agent import MemoryStore  # noqa: E402
from meko_adapter import (  # noqa: E402
    HttpMcpTransport,
    MekoAdapter,
    MekoCallError,
    MekoConfigError,
    MekoToolNotFoundError,
    MockMekoTransport,
)


class MockAdapterTest(unittest.TestCase):
    def setUp(self):
        self.adapter = MekoAdapter.from_env(mock=True)

    def test_env_mock_switch(self):
        with mock.patch.dict(os.environ, {"MEKO_MOCK": "1"}, clear=True):
            self.assertTrue(MekoAdapter.from_env().mock)

    def test_missing_endpoint_is_a_clear_error(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(MekoConfigError) as ctx:
                MekoAdapter.from_env()
        self.assertIn("MEKO_MCP_URL", str(ctx.exception))

    def test_four_pillars_round_trip(self):
        adapter = self.adapter
        tools = {t["name"] for t in adapter.list_tools()}
        self.assertTrue({"context_search", "memory_add", "memory_search",
                         "knowledgebase_search",
                         "knowledgebase_upload_document",
                         "conversation_create",
                         "conversation_add_message"} <= tools)

        trace = adapter.trace_start("pricing decision")
        cid = trace["conversation_id"]
        adapter.trace_event(cid, "researcher set pricing to 15",
                            role="researcher")
        adapter.memory_add("[launch/pricing] USD 15/month",
                           metadata={"owner": "researcher"})
        adapter.knowledge_upload("Pricing policy: USD 15/month.",
                                 filename="pricing.md")

        context = adapter.context_search("pricing")
        self.assertTrue(context["mock"])  # never passed off as live
        self.assertEqual(len(context["memory"]), 1)
        self.assertEqual(len(context["knowledge"]), 1)
        self.assertEqual(len(context["conversations"]), 1)
        self.assertEqual(
            adapter.memory_search("pricing")["results"][0]["metadata"]
            ["owner"], "researcher")
        self.assertEqual(
            adapter.knowledge_search("pricing")["results"][0]["filename"],
            "pricing.md")

    def test_push_snapshot_carries_provenance_not_private_records(self):
        store = MemoryStore(":memory:")
        store.write("launch", "pricing", {"usd": 15}, agent="researcher",
                    tags=["pricing"], source="competitor scan")
        store.write("launch", "diary", "secret", agent="researcher",
                    visibility="private")
        result = self.adapter.push_snapshot(store, agent="writer")
        self.assertEqual(result["pushed"], 1)
        self.assertTrue(result["mock"])
        pushed = self.adapter._transport.memories[0]
        self.assertIn("[launch/pricing]", pushed["content"])
        self.assertEqual(pushed["metadata"]["owner"], "researcher")
        self.assertEqual(pushed["metadata"]["version"], 1)
        store.close()

    def test_unknown_tool_lists_what_endpoint_offers(self):
        self.adapter.list_tools()
        with self.assertRaises(MekoToolNotFoundError) as ctx:
            self.adapter.call_tool("no_such_tool", {})
        self.assertIn("context_search", str(ctx.exception))


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, headers: dict):
        super().__init__(body)
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class HttpTransportTest(unittest.TestCase):
    """Live-path behaviour against a scripted endpoint (no network)."""

    def _adapter(self, responder, **kwargs):
        requests = []

        def opener(request, timeout=None):
            payload = json.loads(request.data.decode())
            requests.append((payload, dict(request.headers)))
            return responder(payload)

        transport = HttpMcpTransport(
            "https://meko.example.invalid/mcp", api_key="test-key",
            opener=opener)
        return MekoAdapter(transport, **kwargs), requests

    @staticmethod
    def _json(payload, headers=None):
        return FakeResponse(json.dumps(payload).encode(),
                            {"Content-Type": "application/json",
                             **(headers or {})})

    def test_initialize_session_and_schema_adaptation(self):
        # Endpoint uses text/search_query argument names and an SSE
        # response; the adapter must adapt and honour the session id.
        def responder(payload):
            method = payload.get("method")
            if method == "initialize":
                return self._json(
                    {"jsonrpc": "2.0", "id": payload["id"], "result": {}},
                    {"Mcp-Session-Id": "sess-1"})
            if method == "notifications/initialized":
                return FakeResponse(b"", {"Content-Type": "application/json"})
            if method == "tools/list":
                return self._json({"jsonrpc": "2.0", "id": payload["id"],
                                   "result": {"tools": [{
                                       "name": "memory_add",
                                       "inputSchema": {"type": "object",
                                                       "properties": {
                                                           "text": {},
                                                           "datapackId": {}}}}]}})
            if method == "tools/call":
                body = ('event: message\n'
                        'data: {"jsonrpc":"2.0","id":%d,"result":'
                        '{"content":[{"type":"text",'
                        '"text":"{\\"id\\": \\"m1\\"}"}],"isError":false}}\n'
                        % payload["id"])
                return FakeResponse(
                    body.encode(), {"Content-Type": "text/event-stream"})
            raise AssertionError(method)

        adapter, requests = self._adapter(responder, datapack_id="dp-9")
        result = adapter.memory_add("hello", metadata={"a": 1})
        self.assertEqual(result, {"id": "m1"})

        call = [p for p, _ in requests if p.get("method") == "tools/call"][0]
        # content -> text alias, metadata dropped (not in schema),
        # datapack_id -> datapackId.
        self.assertEqual(call["params"]["arguments"],
                         {"text": "hello", "datapackId": "dp-9"})
        headers = [h for p, h in requests
                   if p.get("method") == "tools/call"][0]
        self.assertEqual(headers.get("Mcp-session-id"), "sess-1")
        self.assertEqual(headers.get("Authorization"), "Bearer test-key")

    def test_tool_error_and_rpc_error_raise(self):
        def responder(payload):
            if payload.get("method") == "initialize":
                return self._json(
                    {"jsonrpc": "2.0", "id": payload["id"], "result": {}})
            if payload.get("method") == "notifications/initialized":
                return FakeResponse(b"", {})
            if payload.get("method") == "tools/list":
                return self._json({"jsonrpc": "2.0", "id": payload["id"],
                                   "result": {"tools": [{
                                       "name": "context_search",
                                       "inputSchema": {"properties": {
                                           "query": {}}}}]}})
            return self._json({"jsonrpc": "2.0", "id": payload["id"],
                               "result": {"content": [{
                                   "type": "text", "text": "boom"}],
                                   "isError": True}})

        adapter, _ = self._adapter(responder)
        with self.assertRaises(MekoCallError) as ctx:
            adapter.context_search("pricing")
        self.assertIn("boom", str(ctx.exception))

    def test_bad_url_rejected(self):
        with self.assertRaises(MekoConfigError):
            HttpMcpTransport("ftp://not-an-mcp-endpoint")

    def test_mock_transport_is_labelled(self):
        transport = MockMekoTransport()
        result = transport("tools/call", {
            "name": "memory_add", "arguments": {"content": "x"}})
        self.assertIn('"mock": true', result["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
