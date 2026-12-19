"""
MongoDB access for the crawler and the MCP metadata server.

Connection settings come from the environment, never from the repository:

``MONGODB_URI``                    e.g. ``mongodb://localhost:27017`` or an Atlas URI
``MONGODB_DB``                     database name (optional if the URI names one)
``MONGODB_RECRUITERS_COLLECTION``  defaults to ``recruiter_details``
``MONGODB_PROMPTS_COLLECTION``     defaults to ``app_prompts``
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
DEFAULT_PROMPTS_COLLECTION = "app_prompts"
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
        "prompts_collection": (os.environ.get("MONGODB_PROMPTS_COLLECTION")
                               or block.get("prompts_collection")
                               or DEFAULT_PROMPTS_COLLECTION),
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

RECRUITER_FIELDS = ("name", "title", "profile_url", "email", "company", "role", "job_id", "job_url",
                    "is_job_poster", "apply_method", "external_apply_url", "location")

# Other spellings of our fields that an existing collection may use. The first
# one found in the collection wins; otherwise the first alias is used.
FIELD_ALIASES: Dict[str, tuple] = {
    "name": ("recruiter_name", "name", "full_name"),
    "profile_url": ("linkedin_url", "profile_url", "linkedin_profile", "linkedin"),
    "title": ("recruiter_title", "title", "headline", "designation"),
    "company": ("company", "company_name"),
    "email": ("email", "email_address"),
}
JOB_FIELDS = ("role", "job_id", "job_url", "apply_method", "external_apply_url", "location", "is_job_poster")


def _norm(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def match_existing_fields(existing: Iterable[str], wanted: Iterable[str] = RECRUITER_FIELDS) -> Dict[str, str]:
    """Map our field names to the collection's spelling (``linkedin_url`` for
    ``profile_url``, ``profileUrl`` for ``profile_url`` and so on), so new
    documents look like the existing ones."""
    by_norm = {}
    for key in existing:
        if "." not in key:
            by_norm.setdefault(_norm(key), key)
    mapping = {}
    for field in wanted:
        aliases = FIELD_ALIASES.get(field, (field,))
        found = next((by_norm[_norm(a)] for a in aliases if _norm(a) in by_norm), None)
        mapping[field] = found or aliases[0]
    return mapping


class RecruiterStore:
    """Upserts recruiters into ``recruiter_details``.

    One document per recruiter, matched by LinkedIn profile URL (or, without
    one, by name + company). New documents get ``source: "linkedin"`` and an
    ``email`` field (null until known). Email is never used as a key and no
    unique index is created. Each job the recruiter posted is added to
    ``linkedin_jobs``; the latest job is also stored at the top level. The
    collection's metadata is read once when the store opens so existing field
    names are reused.
    """

    def __init__(self, db, collection: str = DEFAULT_RECRUITERS_COLLECTION,
                 metadata: Optional[MetadataCache] = None):
        self.collection = db[collection]
        meta = (metadata or MetadataCache(db)).get(collection)
        names = [f["name"] for f in meta["fields"]]
        self.field_map = match_existing_fields(names)
        self.source_field = match_existing_fields(names, ["source"])["source"]
        if meta["document_count"]:
            renamed = {k: v for k, v in self.field_map.items() if k != v}
            logger.info(f"{collection}: {meta['document_count']} documents; "
                        f"using existing field names {renamed or 'as is'}")

    def save(self, recruiters: Iterable) -> int:
        """Upsert recruiters; returns how many documents were new."""
        f = self.field_map
        new = 0
        now = datetime.now(timezone.utc)
        for person in recruiters:
            data = person.to_dict() if hasattr(person, "to_dict") else dict(person)
            if data.get("profile_url"):
                query = {f["profile_url"]: data["profile_url"]}
            elif data.get("name"):
                query = {f["name"]: data["name"], f["company"]: data.get("company", "")}
            else:
                continue
            update_set = {f[k]: data.get(k, "") for k in ("name", "title", "profile_url", "company")
                          if data.get(k)}
            update_set.update({f[k]: data.get(k, "") for k in JOB_FIELDS})
            update_set["updated_at"] = now
            on_insert = {self.source_field: SOURCE_LINKEDIN, "captured_at": now}
            if data.get("email"):
                update_set[f["email"]] = data["email"]
            else:
                on_insert[f["email"]] = None  # never overwrite an email found elsewhere
            job = {k: data.get(k, "") for k in JOB_FIELDS}
            result = self.collection.update_one(
                query,
                {"$set": update_set, "$setOnInsert": on_insert, "$addToSet": {"linkedin_jobs": job}},
                upsert=True,
            )
            if result.upserted_id is not None:
                new += 1
        return new
