"""Model Context Protocol (MCP) server over stdio.

Implements the MCP JSON-RPC 2.0 lifecycle (``initialize``,
``notifications/initialized``, ``ping``, ``tools/list``, ``tools/call``)
with the standard library only, so any MCP host — an IDE, a desktop
client, or another agent framework — can plug several agents into the
same shared memory with one config block and no extra dependencies.

Run it directly::

    python -m memory_agent.mcp_server --db team-memory.db

Each tool call carries an ``agent`` identity, which is recorded as
provenance and used for visibility checks.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Optional

from .store import MemoryStore, NotFoundError, PermissionDeniedError, \
    VersionConflictError

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "memory-agent", "version": "1.0.0"}


def _tool(name, description, properties, required):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
        },
    }


_STR = {"type": "string"}
TOOLS = [
    _tool("memory_write",
          "Create or update a shared memory. Use expected_version for "
          "optimistic concurrency (0 = must not exist yet).",
          {"namespace": _STR, "key": _STR, "value": {},
           "agent": _STR,
           "visibility": {"type": "string",
                          "enum": ["private", "team", "public"]},
           "tags": {"type": "array", "items": _STR},
           "ttl_seconds": {"type": "number"},
           "source": _STR,
           "expected_version": {"type": "integer"}},
          ["namespace", "key", "value", "agent"]),
    _tool("memory_read", "Read one memory by namespace and key.",
          {"namespace": _STR, "key": _STR, "agent": _STR},
          ["namespace", "key", "agent"]),
    _tool("memory_search",
          "Ranked keyword search across keys, tags and values.",
          {"query": _STR, "agent": _STR, "namespace": _STR,
           "tags": {"type": "array", "items": _STR},
           "limit": {"type": "integer"}},
          ["query", "agent"]),
    _tool("memory_list", "List recent memories, optionally by namespace/tag.",
          {"agent": _STR, "namespace": _STR, "tag": _STR,
           "limit": {"type": "integer"}},
          ["agent"]),
    _tool("memory_delete", "Delete a memory (owner only).",
          {"namespace": _STR, "key": _STR, "agent": _STR},
          ["namespace", "key", "agent"]),
    _tool("memory_history",
          "Audit trail for a memory: who changed it, when, to what.",
          {"namespace": _STR, "key": _STR, "limit": {"type": "integer"}},
          ["namespace", "key"]),
    _tool("memory_rollback",
          "Restore a memory to an earlier version (kept as a new version).",
          {"namespace": _STR, "key": _STR, "agent": _STR,
           "to_version": {"type": "integer"}},
          ["namespace", "key", "agent", "to_version"]),
    _tool("memory_stats", "Record counts by namespace and owner.",
          {"agent": _STR}, ["agent"]),
    _tool("memory_export",
          "Export a portable JSON snapshot for handoff to another process.",
          {"agent": _STR, "namespace": _STR}, ["agent"]),
]


class MCPServer:
    """Transport-independent MCP handler; ``handle`` takes/returns dicts."""

    def __init__(self, store: MemoryStore):
        self.store = store

    # ------------------------------------------------------------ dispatch
    def handle(self, message: dict) -> Optional[dict]:
        method = message.get("method", "")
        msg_id = message.get("id")
        params = message.get("params") or {}
        if msg_id is None:  # notification, e.g. notifications/initialized
            return None
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": params.get("protocolVersion",
                                                  PROTOCOL_VERSION),
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = self._call_tool(params.get("name", ""),
                                         params.get("arguments") or {})
            else:
                return self._error(msg_id, -32601,
                                   f"method not found: {method}")
        except Exception as exc:  # never crash the transport on one call
            return self._error(msg_id, -32603, f"{type(exc).__name__}: {exc}")
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    @staticmethod
    def _error(msg_id, code, message):
        return {"jsonrpc": "2.0", "id": msg_id,
                "error": {"code": code, "message": message}}

    @staticmethod
    def _content(payload: Any, is_error: bool = False) -> dict:
        text = payload if isinstance(payload, str) else json.dumps(
            payload, ensure_ascii=False, indent=2)
        return {"content": [{"type": "text", "text": text}],
                "isError": is_error}

    # ---------------------------------------------------------------- tools
    def _call_tool(self, name: str, args: dict) -> dict:
        s = self.store
        try:
            if name == "memory_write":
                rec = s.write(
                    args["namespace"], args["key"], args["value"],
                    args["agent"],
                    visibility=args.get("visibility", "team"),
                    tags=args.get("tags"),
                    ttl_seconds=args.get("ttl_seconds"),
                    source=args.get("source", ""),
                    expected_version=args.get("expected_version"))
                return self._content(rec.to_dict())
            if name == "memory_read":
                return self._content(
                    s.read(args["namespace"], args["key"],
                           args["agent"]).to_dict())
            if name == "memory_search":
                hits = s.search(args["query"], agent=args["agent"],
                                namespace=args.get("namespace"),
                                tags=args.get("tags"),
                                limit=args.get("limit", 20))
                return self._content(
                    [{"score": h["score"], **h["record"].to_dict()}
                     for h in hits])
            if name == "memory_list":
                recs = s.list(namespace=args.get("namespace"),
                              agent=args["agent"], tag=args.get("tag"),
                              limit=args.get("limit", 100))
                return self._content([r.to_dict() for r in recs])
            if name == "memory_delete":
                deleted = s.delete(args["namespace"], args["key"],
                                   args["agent"])
                return self._content({"deleted": deleted})
            if name == "memory_history":
                return self._content(s.history(
                    args["namespace"], args["key"],
                    limit=args.get("limit", 50)))
            if name == "memory_rollback":
                rec = s.rollback(args["namespace"], args["key"],
                                 args["to_version"], args["agent"])
                return self._content(rec.to_dict())
            if name == "memory_stats":
                return self._content(s.stats(agent=args["agent"]))
            if name == "memory_export":
                return self._content(s.export_snapshot(
                    agent=args["agent"], namespace=args.get("namespace")))
            return self._content(f"unknown tool: {name}", is_error=True)
        except (NotFoundError, PermissionDeniedError,
                VersionConflictError, ValueError, KeyError) as exc:
            # Tool-level errors are reported in-band per MCP convention,
            # so the calling agent can react (e.g. re-read after conflict).
            return self._content(f"{type(exc).__name__}: {exc}",
                                 is_error=True)

    # ------------------------------------------------------------- transport
    def serve_stdio(self, stdin=None, stdout=None) -> None:
        stdin = stdin or sys.stdin
        stdout = stdout or sys.stdout
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            response = self.handle(message)
            if response is not None:
                stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                stdout.flush()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="memory-agent MCP server")
    parser.add_argument("--db", default="memory.db",
                        help="SQLite file for shared memory "
                             "(default: memory.db)")
    args = parser.parse_args(argv)
    MCPServer(MemoryStore(args.db)).serve_stdio()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
