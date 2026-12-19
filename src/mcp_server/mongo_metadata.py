"""
Read-only MCP server for the job bot's MongoDB.

Lets Claude Code (or any MCP client) see what is in the database: collection
names, each collection's fields/types/indexes, and recent recruiters. Metadata
is read once per collection and cached; pass ``refresh=True`` to re-read.

Run:  python -m src.mcp_server.mongo_metadata      (stdio transport)
Claude Code picks it up from ``.mcp.json`` at the repository root.
Needs MONGODB_URI (and MONGODB_DB unless the URI names a database).
"""

from __future__ import annotations

import re
from typing import Optional

try:  # MCP Python SDK 2.x
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # MCP Python SDK 1.x
    from mcp.server.fastmcp import FastMCP as _Server

from src.storage.mongo import (
    SOURCE_LINKEDIN,
    MetadataCache,
    get_database,
    match_existing_fields,
    mongo_settings,
)

server = _Server(
    "jobs-mongo",
    instructions=(
        "Read-only access to the LinkedIn job bot's MongoDB. Use list_collections and "
        "collection_metadata to learn the schema before reading documents."
    ),
)

_state: dict = {}


def _cache(client=None) -> MetadataCache:
    if "cache" not in _state:
        settings = mongo_settings()
        db = get_database(settings["uri"], settings["database"], client=client)
        _state["cache"] = MetadataCache(db)
        _state["settings"] = settings
    return _state["cache"]


@server.tool()
def list_collections() -> list:
    """List the collections in the bot's MongoDB database."""
    return _cache().collections()


@server.tool()
def collection_metadata(collection: str, refresh: bool = False, sample_size: int = 50) -> dict:
    """Fields (with types and how often they appear), indexes and document count
    for one collection. Cached after the first read; refresh=True re-reads it."""
    return _cache().get(collection, refresh=refresh, sample_size=sample_size)


@server.tool()
def recent_recruiters(company: Optional[str] = None, limit: int = 20) -> list:
    """Most recently captured LinkedIn recruiters, optionally for one company."""
    cache = _cache()
    name = _state["settings"]["recruiters_collection"]
    f = match_existing_fields((x["name"] for x in cache.get(name)["fields"]),
                              ["source", "company", "updated_at"])
    query: dict = {f["source"]: SOURCE_LINKEDIN}
    if company:
        query[f["company"]] = {"$regex": re.escape(company), "$options": "i"}
    docs = cache.db[name].find(query, {"_id": 0}).sort(f["updated_at"], -1).limit(max(1, min(int(limit), 200)))
    return [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in d.items()} for d in docs]


def main():
    server.run("stdio")


if __name__ == "__main__":
    main()
