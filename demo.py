#!/usr/bin/env python3
"""Demo: three agents share one memory instead of re-briefing each other.

Scenario — a small launch team:
  * ``researcher`` gathers facts and writes them to shared memory.
  * ``writer`` reads those facts (never saw the research step) and drafts.
  * ``reviewer`` corrects a fact; a stale write from ``writer`` is rejected
    by optimistic concurrency instead of silently overwriting the fix.
  * Anyone can search the shared context, inspect the audit trail, and
    roll a bad edit back.

Run:  python3 demo.py
"""

from memory_agent import MemoryStore, VersionConflictError

NS = "product-launch"


def say(agent: str, text: str) -> None:
    print(f"[{agent:>10}] {text}")


def main() -> None:
    store = MemoryStore(":memory:")

    print("== 1. Researcher publishes findings to shared memory ==")
    store.write(NS, "audience",
                "Indie developers shipping multi-agent tools; "
                "pain point is context lost between agents.",
                agent="researcher", tags=["research", "audience"],
                source="user interviews, n=14")
    store.write(NS, "pricing",
                {"plan": "team", "price_usd_month": 20, "seats": 5},
                agent="researcher", tags=["research", "pricing"],
                source="competitor scan")
    store.write(NS, "scratch-notes", "half-formed idea, do not quote",
                agent="researcher", visibility="private")
    say("researcher", "wrote audience, pricing (team) + private scratch-notes")

    print("\n== 2. Writer picks up context it never saw directly ==")
    audience = store.get(NS, "audience", agent="writer")
    say("writer", f"read audience: {audience}")
    hits = store.search("pricing seats", agent="writer", namespace=NS)
    say("writer", f"search 'pricing seats' -> "
                  f"{hits[0]['record'].key} = {hits[0]['record'].value}")
    private = store.get(NS, "scratch-notes", agent="writer",
                        default="<not visible>")
    say("writer", f"researcher's private note: {private}")
    assert private == "<not visible>"

    draft = store.write(NS, "launch-post",
                        "Stop re-briefing your agents. Shared memory, "
                        "$20/month for a team of five.",
                        agent="writer", tags=["draft", "copy"],
                        source="draft v1")
    say("writer", f"drafted launch-post at version {draft.version}")

    print("\n== 3. Reviewer fixes the price; a stale write is rejected ==")
    store.write(NS, "pricing",
                {"plan": "team", "price_usd_month": 15, "seats": 5},
                agent="reviewer", tags=["research", "pricing"],
                source="finance sign-off")
    say("reviewer", "pricing corrected to $15 (now version 2)")
    try:
        # Writer still holds version 1 and tries to write from stale state.
        store.write(NS, "pricing",
                    {"plan": "team", "price_usd_month": 20, "seats": 5},
                    agent="writer", expected_version=1)
        raise AssertionError("stale write should have been rejected")
    except VersionConflictError as exc:
        say("system", f"stale write blocked: {exc}")

    print("\n== 4. Audit trail + rollback ==")
    for event in reversed(store.history(NS, "pricing")):
        say("history", f"v{event['version']} {event['action']} "
                       f"by {event['actor']}")
    store.write(NS, "launch-post", "oops, wrong draft pasted here",
                agent="writer", tags=["draft", "copy"])
    restored = store.rollback(NS, "launch-post", to_version=1,
                              agent="reviewer")
    say("reviewer", f"rolled launch-post back: {restored.value!r} "
                    f"(now version {restored.version})")

    print("\n== 5. Snapshot handoff to another process / team ==")
    snapshot = store.export_snapshot(agent="writer", namespace=NS)
    other = MemoryStore(":memory:")
    result = other.import_snapshot(snapshot, agent="writer")
    say("system", f"snapshot: {result['imported']} records imported, "
                  f"{result['skipped']} skipped "
                  f"(private notes never leave their owner)")
    say("system", f"stats: {store.stats(agent='writer')}")

    print("\nDemo complete: shared context, provenance, conflict safety, "
          "audit and rollback — one SQLite file, zero dependencies.")


if __name__ == "__main__":
    main()
