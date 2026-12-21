"""Command-line interface: inspect and seed shared memory by hand."""

from __future__ import annotations

import argparse
import json
import sys

from .mcp_server import MCPServer
from .store import MemoryStore


def _print(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="memory-agent",
        description="Shared memory for multi-agent systems")
    parser.add_argument("--db", default="memory.db")
    parser.add_argument("--agent", default="cli",
                        help="identity recorded as provenance")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("write", help="write a memory (value is JSON or text)")
    p.add_argument("namespace"); p.add_argument("key"); p.add_argument("value")
    p.add_argument("--visibility", default="team",
                   choices=["private", "team", "public"])
    p.add_argument("--tags", default="", help="comma-separated")
    p.add_argument("--ttl", type=float, default=None, help="seconds")

    p = sub.add_parser("read", help="read one memory")
    p.add_argument("namespace"); p.add_argument("key")

    p = sub.add_parser("search", help="ranked keyword search")
    p.add_argument("query"); p.add_argument("--namespace", default=None)

    p = sub.add_parser("list", help="list recent memories")
    p.add_argument("--namespace", default=None); p.add_argument("--tag", default=None)

    p = sub.add_parser("delete", help="delete a memory you own")
    p.add_argument("namespace"); p.add_argument("key")

    p = sub.add_parser("history", help="audit trail for a memory")
    p.add_argument("namespace"); p.add_argument("key")

    sub.add_parser("stats", help="counts by namespace and owner")
    sub.add_parser("export", help="print a JSON snapshot")
    sub.add_parser("serve", help="run the MCP server on stdio")

    args = parser.parse_args(argv)
    store = MemoryStore(args.db)
    try:
        if args.command == "serve":
            MCPServer(store).serve_stdio()
        elif args.command == "write":
            try:
                value = json.loads(args.value)
            except json.JSONDecodeError:
                value = args.value
            rec = store.write(
                args.namespace, args.key, value, args.agent,
                visibility=args.visibility,
                tags=[t for t in args.tags.split(",") if t],
                ttl_seconds=args.ttl, source="cli")
            _print(rec.to_dict())
        elif args.command == "read":
            _print(store.read(args.namespace, args.key, args.agent).to_dict())
        elif args.command == "search":
            hits = store.search(args.query, agent=args.agent,
                                namespace=args.namespace)
            _print([{"score": h["score"], **h["record"].to_dict()}
                    for h in hits])
        elif args.command == "list":
            _print([r.to_dict() for r in store.list(
                namespace=args.namespace, agent=args.agent, tag=args.tag)])
        elif args.command == "delete":
            _print({"deleted": store.delete(args.namespace, args.key,
                                            args.agent)})
        elif args.command == "history":
            _print(store.history(args.namespace, args.key))
        elif args.command == "stats":
            _print(store.stats(agent=args.agent))
        elif args.command == "export":
            _print(store.export_snapshot(agent=args.agent))
    except Exception as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
