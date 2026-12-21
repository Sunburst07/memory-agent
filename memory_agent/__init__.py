"""memory-agent: shared memory for multi-agent systems.

One store, many agents: provenance, versioning, visibility scopes,
ranked search, audit history and rollback — exposed as a Python API,
a CLI, and an MCP server.
"""

from .store import (
    MemoryRecord,
    MemoryStore,
    NotFoundError,
    PermissionDeniedError,
    VersionConflictError,
)

__version__ = "1.0.0"
__all__ = [
    "MemoryRecord",
    "MemoryStore",
    "NotFoundError",
    "PermissionDeniedError",
    "VersionConflictError",
    "__version__",
]
