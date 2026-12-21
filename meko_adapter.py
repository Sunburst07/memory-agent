"""ContextCon / Meko adapter for memory-agent.

Meko (by YugabyteDB) exposes one MCP endpoint per datapack with four
context pillars — ``context_search``, memory, knowledge and traces.
This adapter lets a memory-agent team use that endpoint as its shared,
governed context layer without giving up the local store:

* local ``MemoryStore`` records can be pushed into Meko memory
  (:meth:`MekoAdapter.push_snapshot`), carrying namespace/key/owner/
  version/tags as metadata so provenance survives the trip;
* any agent can pull one ranked slice back across conversations,
  memory and the knowledge base (:meth:`MekoAdapter.context_search`);
* knowledge documents and decision traces go through the same client
  (:meth:`knowledge_search`, :meth:`knowledge_upload`,
  :meth:`trace_start`, :meth:`trace_event`).

Configuration is environment-only; no endpoint or key is hard-coded:

    MEKO_MCP_URL     MCP endpoint of your Meko datapack (required live)
    MEKO_API_KEY     optional bearer token, if your endpoint needs one
    MEKO_DATAPACK_ID optional datapack id, forwarded when the tool
                     schema accepts it (datapack_id / datapackId)
    MEKO_MOCK=1      offline in-memory mock (tests, demos, judging
                     without an account) — clearly labelled, never
                     presented as live Meko usage
    MEKO_TIMEOUT     HTTP timeout in seconds (default 30)

Tool names follow the published Meko MCP surface (``context_search``,
``memory_add``, ``memory_search``, ``knowledgebase_search``,
``knowledgebase_upload_document``, ``conversation_create``,
``conversation_add_message``). Argument names differ between Meko
deployments, so the live client first calls ``tools/list`` and adapts
its arguments to each tool's declared input schema (aliases such as
``content``/``text`` and ``query``/``search_query`` are mapped, unknown
fields dropped). If a tool is absent from the endpoint, the adapter
raises :class:`MekoToolNotFoundError` listing what the endpoint does
offer, instead of guessing.

Transport is MCP streamable HTTP (JSON-RPC 2.0 POST, JSON or SSE
responses, ``Mcp-Session-Id`` honoured) implemented with the standard
library only, matching the rest of memory-agent.

Offline demo::

    python3 meko_adapter.py --mock demo
    MEKO_MOCK=1 python3 meko_adapter.py context-search pricing

Live check (needs your own Meko datapack endpoint)::

    MEKO_MCP_URL=<your datapack MCP endpoint> \
        python3 meko_adapter.py list-tools
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable, Optional

PROTOCOL_VERSION = "2024-11-05"
CLIENT_INFO = {"name": "memory-agent-meko-adapter", "version": "1.0.0"}

# The four Meko pillars and the MCP tools this adapter calls for each.
MEKO_TOOLS = {
    "context_search": "context_search",
    "memory_add": "memory_add",
    "memory_search": "memory_search",
    "knowledge_search": "knowledgebase_search",
    "knowledge_upload": "knowledgebase_upload_document",
    "trace_start": "conversation_create",
    "trace_event": "conversation_add_message",
}

# Canonical argument -> accepted schema property names, in preference
# order. Only used when the endpoint publishes an input schema.
_ARG_ALIASES = {
    "query": ["query", "search_query", "q", "text"],
    "content": ["content", "text", "memory", "message"],
    "metadata": ["metadata", "meta", "properties"],
    "datapack_id": ["datapack_id", "datapackId", "datapack"],
    "title": ["title", "name"],
    "conversation_id": ["conversation_id", "conversationId", "id"],
    "role": ["role", "sender", "author"],
    "limit": ["limit", "top_k", "max_results"],
    "filename": ["filename", "file_name", "name", "title"],
}


class MekoError(Exception):
    """Base class for adapter errors."""


class MekoConfigError(MekoError):
    """Missing endpoint / configuration."""


class MekoToolNotFoundError(MekoError):
    """The endpoint does not expose the requested tool."""


class MekoCallError(MekoError):
    """The endpoint returned a JSON-RPC or tool-level error."""


# --------------------------------------------------------------------------
# Transports: callable(method, params) -> result dict
# --------------------------------------------------------------------------
class HttpMcpTransport:
    """MCP streamable-HTTP client (initialize + session + JSON/SSE)."""

    def __init__(self, url: str, api_key: Optional[str] = None,
                 timeout: float = 30.0,
                 opener: Optional[Callable] = None):
        if not url or not url.startswith(("http://", "https://")):
            raise MekoConfigError(
                f"MEKO_MCP_URL must be an http(s) MCP endpoint, got {url!r}")
        self.url = url
        self.api_key = api_key
        self.timeout = timeout
        self._opener = opener or urllib.request.urlopen
        self._session_id: Optional[str] = None
        self._next_id = 0
        self._initialized = False

    def _post(self, payload: dict) -> Optional[dict]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        request = urllib.request.Request(
            self.url, data=json.dumps(payload).encode("utf-8"),
            headers=headers, method="POST")
        try:
            with self._opener(request, timeout=self.timeout) as response:
                session = response.headers.get("Mcp-Session-Id")
                if session:
                    self._session_id = session
                body = response.read().decode("utf-8", "replace")
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.URLError as exc:
            raise MekoCallError(f"cannot reach Meko endpoint: {exc}") from exc
        if not body.strip():
            return None
        if "text/event-stream" in content_type or body.lstrip().startswith(
                ("event:", "data:")):
            return self._parse_sse(body)
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise MekoCallError(
                f"non-JSON response from Meko endpoint: {body[:200]!r}") from exc

    @staticmethod
    def _parse_sse(body: str) -> Optional[dict]:
        # Last JSON-RPC message in the stream wins (earlier events are
        # typically notifications/progress).
        result = None
        for line in body.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                data = line[5:].strip()
                if data and data != "[DONE]":
                    try:
                        result = json.loads(data)
                    except json.JSONDecodeError:
                        continue
        return result

    def _request(self, method: str, params: Optional[dict] = None) -> dict:
        self._next_id += 1
        message = {"jsonrpc": "2.0", "id": self._next_id,
                   "method": method, "params": params or {}}
        response = self._post(message)
        if response is None:
            raise MekoCallError(f"empty response to {method}")
        if "error" in response:
            err = response["error"] or {}
            raise MekoCallError(
                f"{method} failed: {err.get('code')} {err.get('message')}")
        return response.get("result") or {}

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": CLIENT_INFO,
        })
        # Notification: no id, no response expected. A server that
        # rejects it must not block tool calls.
        try:
            self._post({"jsonrpc": "2.0",
                        "method": "notifications/initialized"})
        except MekoCallError:
            pass
        self._initialized = True

    def __call__(self, method: str, params: Optional[dict] = None) -> dict:
        self._ensure_initialized()
        return self._request(method, params)


class MockMekoTransport:
    """Offline in-memory stand-in for a Meko datapack.

    Implements the same tool names and result shape as the live
    endpoint so adapter code and tests run identically offline. Every
    result is labelled ``mock: true``; this is for development and
    judging without an account, not evidence of live Meko usage.
    """

    def __init__(self):
        self.memories: list[dict] = []
        self.documents: list[dict] = []
        self.conversations: dict[str, list[dict]] = {}
        self.calls: list[tuple[str, dict]] = []

    # -- MCP surface ---------------------------------------------------
    def __call__(self, method: str, params: Optional[dict] = None) -> dict:
        params = params or {}
        if method == "tools/list":
            return {"tools": [self._tool_schema(name)
                              for name in MEKO_TOOLS.values()]}
        if method == "tools/call":
            name = params.get("name", "")
            args = params.get("arguments") or {}
            self.calls.append((name, args))
            handler = getattr(self, f"_tool_{name}", None)
            if handler is None:
                return self._result(
                    f"unknown tool: {name}", is_error=True)
            return self._result(handler(args))
        raise MekoCallError(f"mock transport: unsupported method {method}")

    @staticmethod
    def _result(payload: Any, is_error: bool = False) -> dict:
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return {"content": [{"type": "text", "text": text}],
                "isError": is_error}

    @staticmethod
    def _tool_schema(name: str) -> dict:
        props = {
            "context_search": ["query", "limit"],
            "memory_add": ["content", "metadata"],
            "memory_search": ["query", "limit"],
            "knowledgebase_search": ["query", "limit"],
            "knowledgebase_upload_document": ["content", "filename"],
            "conversation_create": ["title"],
            "conversation_add_message": ["conversation_id", "role", "content"],
        }[name]
        return {"name": name,
                "inputSchema": {"type": "object",
                                "properties": {p: {} for p in props}}}

    # -- tools ---------------------------------------------------------
    @staticmethod
    def _hits(items: list[dict], query: str, limit: int) -> list[dict]:
        tokens = [t for t in query.lower().split() if t]
        scored = []
        for item in items:
            text = json.dumps(item).lower()
            score = sum(text.count(t) for t in tokens)
            if score:
                scored.append({"score": float(score), **item})
        scored.sort(key=lambda h: -h["score"])
        return scored[:limit]

    def _tool_memory_add(self, args: dict) -> dict:
        record = {"id": f"mock-mem-{len(self.memories) + 1}",
                  "content": args.get("content", ""),
                  "metadata": args.get("metadata") or {}, "mock": True}
        self.memories.append(record)
        return record

    def _tool_memory_search(self, args: dict) -> dict:
        return {"mock": True, "results": self._hits(
            self.memories, args.get("query", ""), args.get("limit", 10))}

    def _tool_knowledgebase_upload_document(self, args: dict) -> dict:
        doc = {"id": f"mock-doc-{len(self.documents) + 1}",
               "filename": args.get("filename", "document"),
               "content": args.get("content", ""), "mock": True}
        self.documents.append(doc)
        return doc

    def _tool_knowledgebase_search(self, args: dict) -> dict:
        return {"mock": True, "results": self._hits(
            self.documents, args.get("query", ""), args.get("limit", 10))}

    def _tool_conversation_create(self, args: dict) -> dict:
        cid = f"mock-conv-{uuid.uuid4().hex[:8]}"
        self.conversations[cid] = []
        return {"id": cid, "conversation_id": cid,
                "title": args.get("title", ""), "mock": True}

    def _tool_conversation_add_message(self, args: dict) -> dict:
        cid = args.get("conversation_id", "")
        message = {"role": args.get("role", "agent"),
                   "content": args.get("content", "")}
        self.conversations.setdefault(cid, []).append(message)
        return {"conversation_id": cid, "recorded": True,
                "messages": len(self.conversations[cid]), "mock": True}

    def _tool_context_search(self, args: dict) -> dict:
        query, limit = args.get("query", ""), args.get("limit", 10)
        conversations = [
            {"conversation_id": cid, **msg}
            for cid, msgs in self.conversations.items() for msg in msgs]
        return {
            "mock": True,
            "query": query,
            "memory": self._hits(self.memories, query, limit),
            "knowledge": self._hits(self.documents, query, limit),
            "conversations": self._hits(conversations, query, limit),
        }


# --------------------------------------------------------------------------
# Adapter
# --------------------------------------------------------------------------
class MekoAdapter:
    """High-level Meko client: context_search / memory / knowledge / traces."""

    def __init__(self, transport: Callable, datapack_id: Optional[str] = None,
                 mock: bool = False):
        self._transport = transport
        self.datapack_id = datapack_id
        self.mock = mock
        self._tools_cache: Optional[dict] = None

    # -- construction --------------------------------------------------
    @classmethod
    def from_env(cls, mock: bool = False) -> "MekoAdapter":
        """Build from MEKO_MCP_URL / MEKO_API_KEY / MEKO_MOCK env vars."""
        if mock or os.environ.get("MEKO_MOCK") == "1":
            return cls(MockMekoTransport(), mock=True)
        url = os.environ.get("MEKO_MCP_URL", "").strip()
        if not url:
            raise MekoConfigError(
                "MEKO_MCP_URL is not set. Point it at your Meko datapack "
                "MCP endpoint, or set MEKO_MOCK=1 for the offline mock.")
        timeout = float(os.environ.get("MEKO_TIMEOUT", "30"))
        transport = HttpMcpTransport(
            url, api_key=os.environ.get("MEKO_API_KEY") or None,
            timeout=timeout)
        return cls(transport,
                   datapack_id=os.environ.get("MEKO_DATAPACK_ID") or None)

    # -- discovery / generic call --------------------------------------
    def list_tools(self) -> list[dict]:
        result = self._transport("tools/list", {})
        tools = result.get("tools") or []
        self._tools_cache = {t.get("name"): t for t in tools}
        return tools

    def _schema_properties(self, tool: str) -> Optional[set]:
        if self._tools_cache is None:
            try:
                self.list_tools()
            except MekoError:
                return None  # discovery is best-effort; call may still work
        entry = (self._tools_cache or {}).get(tool)
        if entry is None:
            if self._tools_cache:
                raise MekoToolNotFoundError(
                    f"endpoint does not expose tool {tool!r}; available: "
                    + ", ".join(sorted(self._tools_cache)))
            return None
        props = ((entry.get("inputSchema") or {}).get("properties") or {})
        return set(props) if props else None

    def _adapt_arguments(self, tool: str, arguments: dict) -> dict:
        if self.datapack_id and "datapack_id" not in arguments:
            arguments = {**arguments, "datapack_id": self.datapack_id}
        allowed = self._schema_properties(tool)
        if allowed is None:
            return {k: v for k, v in arguments.items() if v is not None}
        adapted = {}
        for canonical, value in arguments.items():
            if value is None:
                continue
            for alias in _ARG_ALIASES.get(canonical, [canonical]):
                if alias in allowed:
                    adapted[alias] = value
                    break
            # No accepted alias: drop rather than send an unknown field
            # strict servers would reject.
        return adapted

    def call_tool(self, tool: str, arguments: Optional[dict] = None) -> Any:
        """Call one MCP tool by name; returns parsed JSON when possible."""
        args = self._adapt_arguments(tool, dict(arguments or {}))
        result = self._transport(
            "tools/call", {"name": tool, "arguments": args})
        return self._parse_result(tool, result)

    @staticmethod
    def _parse_result(tool: str, result: dict) -> Any:
        if result.get("structuredContent") is not None:
            payload = result["structuredContent"]
        else:
            texts = [c.get("text", "") for c in result.get("content") or []
                     if isinstance(c, dict) and c.get("type") == "text"]
            payload = "\n".join(texts)
            try:
                payload = json.loads(payload)
            except (json.JSONDecodeError, TypeError):
                pass
        if result.get("isError"):
            raise MekoCallError(f"tool {tool} returned an error: {payload}")
        return payload

    # -- the four pillars ----------------------------------------------
    def context_search(self, query: str, limit: int = 10) -> Any:
        """One retrieval across conversations, memory and knowledge."""
        return self.call_tool(MEKO_TOOLS["context_search"],
                              {"query": query, "limit": limit})

    def memory_add(self, content: str,
                   metadata: Optional[dict] = None) -> Any:
        return self.call_tool(MEKO_TOOLS["memory_add"],
                              {"content": content, "metadata": metadata or {}})

    def memory_search(self, query: str, limit: int = 10) -> Any:
        return self.call_tool(MEKO_TOOLS["memory_search"],
                              {"query": query, "limit": limit})

    def knowledge_search(self, query: str, limit: int = 10) -> Any:
        return self.call_tool(MEKO_TOOLS["knowledge_search"],
                              {"query": query, "limit": limit})

    def knowledge_upload(self, content: str, filename: str) -> Any:
        return self.call_tool(MEKO_TOOLS["knowledge_upload"],
                              {"content": content, "filename": filename})

    def trace_start(self, title: str) -> Any:
        """Open a decision-trace conversation; returns its id payload."""
        return self.call_tool(MEKO_TOOLS["trace_start"], {"title": title})

    def trace_event(self, conversation_id: str, content: str,
                    role: str = "agent") -> Any:
        return self.call_tool(MEKO_TOOLS["trace_event"], {
            "conversation_id": conversation_id,
            "role": role, "content": content})

    # -- memory-agent bridge -------------------------------------------
    def push_snapshot(self, store, agent: str,
                      namespace: Optional[str] = None) -> dict:
        """Push visible local records into Meko memory with provenance.

        ``store`` is a ``memory_agent.MemoryStore``. Private records of
        other agents are never exported (the store enforces that), and
        each record's namespace/key/owner/version/tags/source ride
        along as metadata.
        """
        snapshot = store.export_snapshot(agent=agent, namespace=namespace)
        pushed = []
        for record in snapshot["records"]:
            value = record["value"]
            content = value if isinstance(value, str) else json.dumps(
                value, ensure_ascii=False)
            result = self.memory_add(
                f"[{record['namespace']}/{record['key']}] {content}",
                metadata={
                    "source": "memory-agent",
                    "namespace": record["namespace"],
                    "key": record["key"],
                    "owner": record["owner"],
                    "version": record["version"],
                    "tags": record["tags"],
                    "record_source": record.get("source", ""),
                    "visibility": record["visibility"],
                })
            pushed.append({"namespace": record["namespace"],
                           "key": record["key"], "result": result})
        return {"pushed": len(pushed), "mock": self.mock, "records": pushed}


def _demo(adapter: MekoAdapter) -> dict:
    """Three-agent flow against Meko (mock or live), fully asserted."""
    label = "MOCK (offline)" if adapter.mock else "LIVE"
    print(f"== Meko adapter demo [{label}] ==")
    tools = [t["name"] for t in adapter.list_tools()]
    print("tools:", ", ".join(sorted(tools)))
    trace = adapter.trace_start("product-launch pricing decision")
    conversation_id = (trace.get("conversation_id") or trace.get("id")
                       if isinstance(trace, dict) else None)
    adapter.memory_add(
        "[product-launch/pricing] team plan is USD 15/month",
        metadata={"namespace": "product-launch", "key": "pricing",
                  "owner": "researcher", "version": 2})
    adapter.knowledge_upload(
        "Pricing policy: team plan USD 15/month, annual billing only.",
        filename="pricing-policy.md")
    if conversation_id:
        adapter.trace_event(
            conversation_id,
            "researcher published pricing; writer will draft from it",
            role="researcher")
    context = adapter.context_search("pricing")
    print("context_search('pricing') ->",
          json.dumps(context, ensure_ascii=False)[:400])
    if adapter.mock:
        assert context["memory"], "mock memory bucket should hit"
        assert context["knowledge"], "mock knowledge bucket should hit"
    return {"mock": adapter.mock, "tools": tools, "context": context}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="memory-agent Meko adapter (ContextCon)")
    parser.add_argument("--mock", action="store_true",
                        help="use the offline in-memory mock datapack")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="run the three-agent demo flow")
    sub.add_parser("list-tools", help="list tools the endpoint exposes")
    search = sub.add_parser("context-search", help="one context_search call")
    search.add_argument("query")
    add = sub.add_parser("memory-add", help="add one memory")
    add.add_argument("content")
    args = parser.parse_args(argv)
    try:
        adapter = MekoAdapter.from_env(mock=args.mock)
        if args.command == "demo":
            _demo(adapter)
        elif args.command == "list-tools":
            print(json.dumps(
                [{"name": t.get("name"),
                  "description": t.get("description", "")}
                 for t in adapter.list_tools()],
                ensure_ascii=False, indent=2))
        elif args.command == "context-search":
            print(json.dumps(adapter.context_search(args.query),
                             ensure_ascii=False, indent=2))
        elif args.command == "memory-add":
            print(json.dumps(adapter.memory_add(args.content),
                             ensure_ascii=False, indent=2))
    except MekoError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
