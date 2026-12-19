"""
Persistent CSV/JSON logs written while crawling.

``jobs_log.csv``       one row per job the crawler looked at, with Claude's
                       score and the decision (kept / skipped and why).
``recruiters.csv``     one row per recruiter / job poster, de-duplicated by
``recruiters.json``    profile URL and job, appended across runs.
"""

from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Optional

JOB_LOG_FIELDS = [
    "crawled_at", "job_id", "role", "company", "location", "apply_method", "link",
    "score", "claude_decision", "status", "skip_reason", "reasons",
    "missing_requirements", "dealbreakers", "recruiter_names", "recruiter_profiles",
]
RECRUITER_FIELDS = [
    "captured_at", "name", "title", "profile_url", "company", "role",
    "job_id", "job_url", "is_job_poster",
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class CrawlLog:
    def __init__(self, output_dir: Path):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_csv = self.output_dir / "jobs_log.csv"
        self.recruiters_csv = self.output_dir / "recruiters.csv"
        self.recruiters_json = self.output_dir / "recruiters.json"
        self._recruiter_keys = {self._key(r) for r in self._read_recruiters()}

    # -- jobs -------------------------------------------------------------
    def log_job(self, job, status: str, skip_reason: str = "", score=None, recruiters: Iterable = ()) -> None:
        recruiters = list(recruiters)
        row = {
            "crawled_at": _now(),
            "job_id": job.job_id,
            "role": job.role,
            "company": job.company,
            "location": job.location,
            "apply_method": job.apply_method,
            "link": job.link,
            "score": "" if score is None else score.score,
            "claude_decision": "" if score is None else score.decision,
            "status": status,
            "skip_reason": skip_reason,
            "reasons": "" if score is None else " | ".join(score.reasons),
            "missing_requirements": "" if score is None else " | ".join(score.missing_requirements),
            "dealbreakers": "" if score is None else " | ".join(score.dealbreakers),
            "recruiter_names": " | ".join(r.name for r in recruiters),
            "recruiter_profiles": " | ".join(r.profile_url for r in recruiters if r.profile_url),
        }
        self._append_csv(self.jobs_csv, JOB_LOG_FIELDS, [row])

    # -- recruiters -------------------------------------------------------
    def log_recruiters(self, recruiters: Iterable) -> int:
        """Append new recruiters; returns how many were new."""
        rows = []
        for r in recruiters:
            data = r.to_dict() if hasattr(r, "to_dict") else dict(r)
            key = self._key(data)
            if key in self._recruiter_keys:
                continue
            self._recruiter_keys.add(key)
            rows.append({"captured_at": _now(), **{k: data.get(k, "") for k in RECRUITER_FIELDS if k != "captured_at"}})
        if rows:
            self._append_csv(self.recruiters_csv, RECRUITER_FIELDS, rows)
            existing = self._read_recruiters()
            self.recruiters_json.write_text(
                json.dumps(existing + rows, indent=2, ensure_ascii=False), encoding="utf-8")
        return len(rows)

    # -- helpers ----------------------------------------------------------
    @staticmethod
    def _key(data: dict) -> tuple:
        who = data.get("profile_url") or f"{data.get('name', '')}@{data.get('company', '')}"
        return who, str(data.get("job_id", ""))

    def _read_recruiters(self) -> List[dict]:
        if not self.recruiters_json.exists():
            return []
        try:
            return json.loads(self.recruiters_json.read_text(encoding="utf-8")) or []
        except ValueError:
            return []

    @staticmethod
    def _append_csv(path: Path, fields: List[str], rows: List[dict]) -> None:
        new_file = not path.exists()
        with path.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            if new_file:
                writer.writeheader()
            writer.writerows(rows)
