"""
Capture exceptions, errors and crawling ambiguities as AI-ready prompts.

Every issue becomes (or updates) one document in the MongoDB ``app_prompts``
collection. A document holds everything an AI coding tool such as Claude Code
needs to fix the problem without asking: what happened, where, the stack trace,
the job / page involved, a snippet of the page, the config in effect, and a
ready-to-use ``prompt``. ``issue_addressed`` is false until a fix is recorded
(see the ``mark_prompt_addressed`` MCP tool).

Identical issues are de-duplicated by ``fingerprint`` (``_id``): repeats bump
``occurrences`` and ``last_seen``. An issue that comes back after being
marked addressed is reopened.

Secrets never reach the database: config values whose key looks secret are
dropped and API keys, tokens, passwords and credentials in URIs are redacted
from every text field. Reporting never raises; if MongoDB is unavailable the
issue is only logged.

Use :func:`report_issue` anywhere; :func:`configure` it once at startup.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import subprocess
import sys
import threading
import traceback
from datetime import datetime, timezone
from typing import Any, Dict, Optional

try:
    from src.logging import logger
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger(__name__)

COLLECTION = "app_prompts"
KINDS = ("exception", "error", "ambiguity")
SEVERITIES = ("low", "medium", "high", "critical")
REPO = "venkat-singi-reddy/Jobs_Applier_AI_Agent_AIHawk"
_SNIPPET_CHARS = 4000
_TRACE_CHARS = 12000

# --- secret scrubbing ------------------------------------------------------

_SECRET_KEY = re.compile(r"(key|secret|token|password|passwd|pwd|credential|auth|cookie|session|uri|dsn)", re.I)
_SECRET_PATTERNS = (
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"), "[REDACTED_ANTHROPIC_KEY]"),
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"(mongodb(?:\+srv)?://)[^@\s/]+@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{12,}"), r"\1 [REDACTED]"),
    (re.compile(r"(?i)\b(api[_-]?key|token|secret|password|passwd|pwd)\b(\s*[=:]\s*)(['\"]?)[^\s'\",;&]+"),
     r"\1\2\3[REDACTED]"),
    (re.compile(r"(?i)\b(li_at|JSESSIONID)=([^;\s]+)"), r"\1=[REDACTED]"),
)


def scrub(text: Any) -> Any:
    """Redact credentials from a string (other values are returned unchanged)."""
    if not isinstance(text, str):
        return text
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def safe_config(value: Any, _depth: int = 0) -> Any:
    """A copy of the config with secret-looking keys removed and strings scrubbed."""
    if _depth > 6:
        return "..."
    if isinstance(value, dict):
        return {str(k): safe_config(v, _depth + 1) for k, v in value.items()
                if not _SECRET_KEY.search(str(k))}
    if isinstance(value, (list, tuple)):
        return [safe_config(v, _depth + 1) for v in list(value)[:50]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return scrub(value)
    return scrub(str(value))


# --- building records ------------------------------------------------------

def _git_commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True,
                              text=True, timeout=3, cwd=os.path.dirname(os.path.abspath(__file__))
                              ).stdout.strip()
    except Exception:
        return ""


def _top_frame(exc: Optional[BaseException]) -> str:
    if exc is None or exc.__traceback__ is None:
        return ""
    frames = traceback.extract_tb(exc.__traceback__)
    ours = [f for f in frames if "site-packages" not in f.filename] or frames
    f = ours[-1]
    return f"{os.path.relpath(f.filename) if os.path.isabs(f.filename) else f.filename}:{f.name}"


def fingerprint(kind: str, component: str, message: str, exc: Optional[BaseException] = None) -> str:
    """Stable id for 'the same issue': numbers, ids and URLs are ignored."""
    norm = re.sub(r"https?://\S+", "<url>", message or "")
    norm = re.sub(r"\d+", "<n>", norm)[:300]
    parts = [kind, component, type(exc).__name__ if exc else "", norm, _top_frame(exc)]
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:24]


def build_prompt(record: dict) -> str:
    """The instructions an AI coding tool gets for this issue."""
    ctx = record.get("context") or {}
    lines = [
        f"The LinkedIn job bot (repository {REPO}) reported an {record['type']} "
        f"in `{record['component']}` (severity: {record['severity']}).",
        "",
        f"What happened: {record['message']}",
    ]
    if record.get("exception_type"):
        lines.append(f"Exception: {record['exception_type']}")
    if record.get("expected"):
        lines.append(f"Expected: {record['expected']}")
    for label, key in (("Job", "job_url"), ("Page", "page_url"), ("Search", "search_url")):
        if ctx.get(key):
            lines.append(f"{label}: {ctx[key]}")
    if record.get("stack_trace"):
        lines += ["", "Stack trace:", "```", record["stack_trace"], "```"]
    if ctx.get("page_snippet"):
        lines += ["", "Page text / DOM at the time (truncated):", "```", ctx["page_snippet"], "```"]
    lines += [
        "",
        f"It has happened {record.get('occurrences', 1)} time(s); config in effect and "
        "environment are in this record's `config_snapshot` and `environment` fields.",
        "",
        "Task: find the root cause in the code (LinkedIn markup changes are common, so prefer "
        "selectors that don't depend on CSS class names), fix it, and add a test that "
        "reproduces it with the snippet above. Keep request pacing conservative. Then set "
        "`issue_addressed: true` on this record with `addressed_by` and `resolution_notes` "
        "(the MCP tool `mark_prompt_addressed` does this).",
    ]
    if record["type"] == "ambiguity":
        lines.append("This is an ambiguity, not a crash: decide the rule the crawler should follow "
                     "here and implement it, so the same situation is handled without asking.")
    return "\n".join(lines)


class IssueReporter:
    """Writes issues to ``app_prompts``. ``collection`` may be None (log only)."""

    def __init__(self, collection=None, config: Optional[dict] = None, source: str = "linkedin_crawler"):
        self.collection = collection
        self.config_snapshot = safe_config(config or {})
        self.source = source
        self.environment = {
            "git_commit": _git_commit(),
            "python": sys.version.split()[0],
            "platform": platform.platform(),
        }
        self._busy = threading.local()

    def report(self, kind: str, component: str, message: str, *,
               exc: Optional[BaseException] = None, severity: str = "",
               context: Optional[Dict[str, Any]] = None, expected: str = "") -> Optional[str]:
        """Record an issue. Returns its fingerprint, or None if only logged."""
        if getattr(self._busy, "on", False):  # an error while reporting: don't recurse
            return None
        self._busy.on = True
        try:
            return self._report(kind, component, message, exc, severity, context or {}, expected)
        except Exception as report_exc:
            logger.warning(f"Could not record issue in {COLLECTION}: {report_exc}; issue was: {message}. "
                           "Further issues will only be logged this run.")
            self.collection = None  # don't wait on an unreachable database again
            return None
        finally:
            self._busy.on = False

    def _report(self, kind, component, message, exc, severity, context, expected):
        kind = kind if kind in KINDS else "error"
        severity = severity if severity in SEVERITIES else ("high" if kind == "exception" else "medium")
        message = scrub(str(message))[:2000]
        trace = ""
        if exc is not None:
            trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            trace = scrub(trace)[-_TRACE_CHARS:]
        ctx = {k: scrub(v) if isinstance(v, str) else safe_config(v) for k, v in context.items()
               if v not in (None, "")}
        if isinstance(ctx.get("page_snippet"), str):
            ctx["page_snippet"] = ctx["page_snippet"][:_SNIPPET_CHARS]
        fp = fingerprint(kind, component, message, exc)
        log = logger.warning if kind == "ambiguity" else logger.error
        log(f"[{kind}] {component}: {message} (app_prompts {fp})")
        if self.collection is None:
            return None

        now = datetime.now(timezone.utc)
        existing = self.collection.find_one({"_id": fp}, {"issue_addressed": 1, "occurrences": 1})
        record = {
            "type": kind, "severity": severity, "component": component, "message": message,
            "exception_type": type(exc).__name__ if exc else "", "stack_trace": trace,
            "expected": expected, "context": ctx, "occurrences": (existing or {}).get("occurrences", 0) + 1,
        }
        update_set = {
            **{k: v for k, v in record.items() if k != "occurrences"},
            "prompt": build_prompt(record),
            "config_snapshot": self.config_snapshot,
            "environment": self.environment,
            "last_seen": now,
        }
        update = {
            "$set": update_set,
            "$inc": {"occurrences": 1},
            "$setOnInsert": {"created_at": now, "source": self.source, "issue_addressed": False,
                             "addressed_at": None, "addressed_by": None, "resolution_notes": None,
                             "reopened_count": 0},
        }
        if existing and existing.get("issue_addressed"):
            update["$set"]["issue_addressed"] = False
            update["$inc"]["reopened_count"] = 1
            logger.warning(f"Issue {fp} was marked addressed but happened again; reopened.")
        self.collection.update_one({"_id": fp}, update, upsert=True)
        return fp


def mark_addressed(collection, fp: str, addressed_by: str, resolution_notes: str) -> bool:
    result = collection.update_one(
        {"_id": fp},
        {"$set": {"issue_addressed": True, "addressed_at": datetime.now(timezone.utc),
                  "addressed_by": scrub(addressed_by), "resolution_notes": scrub(resolution_notes)}},
    )
    return result.matched_count == 1


# --- process-wide reporter -------------------------------------------------

_reporter = IssueReporter(None)


def configure(collection=None, config: Optional[dict] = None, capture_logged_errors: bool = True) -> IssueReporter:
    """Install the reporter used by :func:`report_issue`.

    With ``capture_logged_errors`` every ``logger.error`` / ``logger.exception``
    anywhere in the app, and any uncaught exception, is recorded too.
    """
    global _reporter
    _reporter = IssueReporter(collection, config)
    if capture_logged_errors:
        _install_hooks()
    return _reporter


def get_reporter() -> IssueReporter:
    return _reporter


def report_issue(kind: str, component: str, message: str, **kwargs) -> Optional[str]:
    """Record an exception, error or ambiguity. Never raises."""
    try:
        return _reporter.report(kind, component, message, **kwargs)
    except Exception:  # pragma: no cover - report() already guards
        return None


_hooks_installed = False


def _install_hooks():
    global _hooks_installed
    if _hooks_installed:
        return
    _hooks_installed = True

    def sink(message):
        rec = message.record
        if rec["extra"].get("app_prompts"):  # our own log lines
            return
        exc = rec["exception"].value if rec["exception"] else None
        report_issue("exception" if exc else "error", f"{rec['name']}.{rec['function']}",
                     rec["message"], exc=exc)

    try:
        logger.add(sink, level="ERROR", filter=lambda r: "app_prompts" not in r["message"])
    except Exception:
        pass

    previous = sys.excepthook

    def excepthook(exc_type, exc, tb):
        if not issubclass(exc_type, KeyboardInterrupt):
            report_issue("exception", "uncaught", str(exc) or exc_type.__name__, exc=exc, severity="critical")
        previous(exc_type, exc, tb)

    sys.excepthook = excepthook
