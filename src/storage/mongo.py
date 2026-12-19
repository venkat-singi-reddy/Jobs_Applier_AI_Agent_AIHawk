"""
MongoDB access for the crawler and the MCP metadata server.

Connection settings come from the environment, never from the repository:

``MONGODB_URI``                    e.g. ``mongodb://localhost:27017`` or an Atlas URI
``MONGODB_DB``                     database name (optional if the URI names one)
``MONGODB_RECRUITERS_COLLECTION``  defaults to ``recruiter_details``
"""

from __future__ import annotations

import os
import re
import threading
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

try:
    from src.logging import logger
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger(__name__)

DEFAULT_RECRUITERS_COLLECTION = "recruiter_details"
SOURCE_LINKEDIN = "linkedin"


class MongoUnavailable(RuntimeError):
    """Raised when pymongo or the connection settings are missing."""


def mongo_settings(preferences: Optional[dict] = None) -> dict:
    """Connection settings: env vars win over the optional ``mongodb`` block."""
    block = dict((preferences or {}).get("mongodb") or {})
    return {
        "uri": os.environ.get("MONGODB_URI") or block.get("uri") or "",
        "database": os.environ.get("MONGODB_DB") or block.get("database") or "",
        "recruiters_collection": (os.environ.get("MONGODB_RECRUITERS_COLLECTION")
                                  or block.get("recruiters_collection")
                                  or DEFAULT_RECRUITERS_COLLECTION),
    }


def get_database(uri: str = "", database: str = "", client=None):
    """Open the database. ``client`` lets tests pass a mongomock client."""
    if client is None:
        if not uri:
            raise MongoUnavailable("Set MONGODB_URI to save recruiters to MongoDB.")
        try:
            import pymongo
        except ImportError as exc:  # pragma: no cover - depends on env
            raise MongoUnavailable("Install pymongo: pip install pymongo") from exc
        client = pymongo.MongoClient(uri, serverSelectionTimeoutMS=10000, appname="aihawk-crawler")
    if database:
        return client[database]
    try:
        return client.get_default_database()
    except Exception as exc:
        raise MongoUnavailable("Set MONGODB_DB or put the database name in MONGODB_URI.") from exc


# --- metadata --------------------------------------------------------------

def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    name = type(value).__name__
    return {"str": "string", "int": "int", "float": "double", "bool": "bool", "dict": "object",
            "list": "array", "datetime": "date", "ObjectId": "objectId"}.get(name, name)


def _walk(doc: dict, prefix: str = ""):
    for key, value in doc.items():
        path = f"{prefix}{key}"
        yield path, value
        if isinstance(value, dict):
            yield from _walk(value, path + ".")


def collection_metadata(db, name: str, sample_size: int = 50) -> dict:
    """Field names, types and how often each appears, plus indexes and size.

    Read-only: samples the most recent ``sample_size`` documents.
    """
    coll = db[name]
    try:
        count = coll.estimated_document_count()
    except Exception:
        count = coll.count_documents({})
    seen: Dict[str, Counter] = {}
    sampled = 0
    for doc in coll.find({}).sort("_id", -1).limit(int(sample_size)):
        sampled += 1
        for path, value in _walk(doc):
            seen.setdefault(path, Counter())[_type_name(value)] += 1
    fields = [
        {"name": path, "types": dict(types), "present_in": sum(types.values())}
        for path, types in sorted(seen.items())
    ]
    try:
        indexes = [{"name": n, "keys": list(i.get("key", []))} for n, i in coll.index_information().items()]
    except Exception:
        indexes = []
    return {"collection": name, "document_count": count, "sampled": sampled,
            "fields": fields, "indexes": indexes}


class MetadataCache:
    """Reads a collection's metadata once per process and reuses it."""

    def __init__(self, db):
        self.db = db
        self._cache: Dict[str, dict] = {}
        self._lock = threading.Lock()

    def get(self, name: str, refresh: bool = False, sample_size: int = 50) -> dict:
        with self._lock:
            if refresh or name not in self._cache:
                self._cache[name] = collection_metadata(self.db, name, sample_size)
            return self._cache[name]

    def collections(self) -> List[str]:
        return sorted(self.db.list_collection_names())


# --- recruiters ------------------------------------------------------------

RECRUITER_FIELDS = ("name", "title", "profile_url", "company", "role", "job_id", "job_url",
                    "is_job_poster", "apply_method", "external_apply_url", "location")


def _norm(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def match_existing_fields(existing: Iterable[str], wanted: Iterable[str] = RECRUITER_FIELDS) -> Dict[str, str]:
    """Map our field names to the collection's spelling (``profileUrl`` for
    ``profile_url`` and so on), so new documents look like the existing ones."""
    by_norm = {}
    for key in existing:
        if "." not in key:
            by_norm.setdefault(_norm(key), key)
    return {field: by_norm.get(_norm(field), field) for field in wanted}


class RecruiterStore:
    """Upserts recruiters into ``recruiter_details`` with ``source: linkedin``.

    One document per (profile, job). The collection's metadata is read once
    when the store opens so existing field names are reused.
    """

    def __init__(self, db, collection: str = DEFAULT_RECRUITERS_COLLECTION,
                 metadata: Optional[MetadataCache] = None):
        self.collection = db[collection]
        meta = (metadata or MetadataCache(db)).get(collection)
        self.field_map = match_existing_fields(f["name"] for f in meta["fields"])
        self.source_field = match_existing_fields((f["name"] for f in meta["fields"]), ["source"])["source"]
        if meta["document_count"]:
            renamed = {k: v for k, v in self.field_map.items() if k != v}
            logger.info(f"{collection}: {meta['document_count']} documents; "
                        f"using existing field names {renamed or 'as is'}")

    def _doc(self, data: dict) -> dict:
        return {self.field_map.get(k, k): v for k, v in data.items() if k in RECRUITER_FIELDS}

    def save(self, recruiters: Iterable) -> int:
        """Upsert recruiters; returns how many documents were new."""
        new = 0
        now = datetime.now(timezone.utc)
        for person in recruiters:
            data = person.to_dict() if hasattr(person, "to_dict") else dict(person)
            doc = self._doc(data)
            key_field = "profile_url" if data.get("profile_url") else "name"
            query = {
                self.source_field: SOURCE_LINKEDIN,
                self.field_map[key_field]: data.get(key_field, ""),
                self.field_map["job_id"]: data.get("job_id", ""),
            }
            if key_field == "name":
                query[self.field_map["company"]] = data.get("company", "")
            result = self.collection.update_one(
                query,
                {"$set": {**doc, self.source_field: SOURCE_LINKEDIN, "updated_at": now},
                 "$setOnInsert": {"captured_at": now}},
                upsert=True,
            )
            if result.upserted_id is not None:
                new += 1
        return new
