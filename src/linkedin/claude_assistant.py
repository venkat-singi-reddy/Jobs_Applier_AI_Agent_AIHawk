"""
Claude helper for the LinkedIn crawler.

Step 1 of the Claude integration (see ``docs/claude_crawler_plan.md``): score
each crawled job against the candidate's resume so the crawler can skip jobs
that are a poor fit. Later steps (answering unknown Easy Apply questions) reuse
:class:`ClaudeAssistant` and its structured-output helper.

Credentials are never stored in the repository. The client resolves them in
this order: the ``ANTHROPIC_API_KEY`` environment variable, an optional
``anthropic_api_key`` entry in ``data_folder/secrets.yaml`` (git-ignored
copies only), or an ``ant auth login`` profile on the machine.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.storage.app_prompts import report_issue

try:
    from src.logging import logger
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "low"
DEFAULT_MIN_SCORE = 6
_FALLBACK_BETA = "server-side-fallback-2026-07-01"

SCORE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "score": {"type": "integer", "description": "0-10 fit of the candidate for this job"},
        "decision": {"type": "string", "enum": ["apply", "maybe", "skip"]},
        "reasons": {"type": "array", "items": {"type": "string"}},
        "matched_skills": {"type": "array", "items": {"type": "string"}},
        "missing_requirements": {"type": "array", "items": {"type": "string"}},
        "dealbreakers": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["score", "decision", "reasons", "matched_skills",
                 "missing_requirements", "dealbreakers"],
    "additionalProperties": False,
}

SCORING_SYSTEM_PROMPT = """You screen LinkedIn job postings for one candidate.
Compare the posting with the candidate's resume and preferences below and rate
how well the candidate fits, from 0 (no fit) to 10 (excellent fit).

Guidance:
- Weigh must-have requirements (years of experience, core stack, language,
  location / work authorization, seniority) more than nice-to-haves.
- A dealbreaker is a hard requirement the candidate clearly cannot meet, such
  as a required language, clearance, citizenship or on-site location they
  excluded. List each one; a job with a dealbreaker scores 3 or lower.
- decision is "apply" for 7 or more, "maybe" for 5-6, "skip" below 5.
- Keep each reason short and concrete. Base everything on the texts given;
  do not invent facts about the candidate.

<candidate_resume>
{resume}
</candidate_resume>

<candidate_preferences>
{preferences}
</candidate_preferences>"""


JOB_PAGE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "role": {"type": "string"},
        "company": {"type": "string"},
        "location": {"type": "string"},
        "apply_method": {"type": "string", "enum": ["Easy Apply", "External", "Closed", "Unknown"]},
        "notes": {"type": "string"},
    },
    "required": ["role", "company", "location", "apply_method", "notes"],
    "additionalProperties": False,
}

DIRECTION_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "choice": {"type": "string", "description": "One of the options given, verbatim"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "reason": {"type": "string"},
    },
    "required": ["choice", "confidence", "reason"],
    "additionalProperties": False,
}

JOB_PAGE_SYSTEM_PROMPT = """You read the visible text of a LinkedIn job page that a
crawler could not parse. Extract the job title (role), hiring company, location
and how to apply: "Easy Apply" if an Easy Apply button is shown, "External" if
the Apply button goes to the company site, "Closed" if the page says the job no
longer accepts applications, otherwise "Unknown". Ignore similar-job
suggestions and ads. Use an empty string for anything the text doesn't show,
and put anything surprising in notes."""

DIRECTION_SYSTEM_PROMPT = """You guide a LinkedIn job-search crawler that hit a
situation its rules don't cover. Pick the single best option for the
candidate's goal: applying to relevant jobs while acting like a careful human
user (never rush, never spam, stop on anything that looks like a security
check). Answer with one of the options given, verbatim."""


class ClaudeUnavailable(RuntimeError):
    """Raised when the Anthropic SDK or credentials are missing."""


@dataclass
class JobScore:
    score: int
    decision: str
    reasons: List[str] = field(default_factory=list)
    matched_skills: List[str] = field(default_factory=list)
    missing_requirements: List[str] = field(default_factory=list)
    dealbreakers: List[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> "JobScore":
        score = max(0, min(10, int(data.get("score", 0))))
        return cls(
            score=score,
            decision=str(data.get("decision") or ""),
            reasons=list(data.get("reasons") or []),
            matched_skills=list(data.get("matched_skills") or []),
            missing_requirements=list(data.get("missing_requirements") or []),
            dealbreakers=list(data.get("dealbreakers") or []),
        )


def claude_settings(preferences: dict) -> dict:
    """The ``linkedin_search.claude`` block with defaults applied."""
    block = dict(((preferences or {}).get("linkedin_search") or {}).get("claude") or {})
    block.setdefault("enabled", False)
    block.setdefault("model", DEFAULT_MODEL)
    block.setdefault("effort", DEFAULT_EFFORT)
    block.setdefault("min_score", DEFAULT_MIN_SCORE)
    return block


def api_key_from_secrets(secrets_path: Optional[Path]) -> Optional[str]:
    """Return ``anthropic_api_key`` from secrets.yaml if present (env var wins)."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return None  # let the SDK read the environment
    if not secrets_path or not Path(secrets_path).exists():
        return None
    try:
        import yaml

        data = yaml.safe_load(Path(secrets_path).read_text(encoding="utf-8")) or {}
    except Exception:
        return None
    key = data.get("anthropic_api_key")
    return str(key).strip() if key else None


def summarize_preferences(preferences: dict) -> str:
    """The parts of work_preferences.yaml that matter for fit, as YAML-ish text."""
    keys = ("positions", "locations", "remote", "hybrid", "onsite",
            "experience_level", "job_types", "distance")
    lines = []
    for key in keys:
        if key in (preferences or {}):
            lines.append(f"{key}: {json.dumps(preferences[key], ensure_ascii=False)}")
    return "\n".join(lines)


class ClaudeAssistant:
    """Thin wrapper around the Anthropic Messages API for crawler decisions."""

    def __init__(self, client=None, model: str = DEFAULT_MODEL, effort: str = DEFAULT_EFFORT,
                 api_key: Optional[str] = None):
        if client is None:
            try:
                import anthropic
            except ImportError as exc:  # pragma: no cover - depends on env
                raise ClaudeUnavailable("Install the Anthropic SDK: pip install anthropic") from exc
            client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
        self.client = client
        self.model = model
        self.effort = effort

    def structured(self, system: str, user: str, schema: dict, max_tokens: int = 4096) -> Optional[dict]:
        """Ask Claude for JSON matching ``schema``. Returns None on a refusal.

        The system prompt is marked for prompt caching, so the resume sent with
        every job is only billed in full once per few minutes.
        """
        response = self.client.beta.messages.create(
            model=self.model,
            max_tokens=max_tokens,
            betas=[_FALLBACK_BETA],
            fallbacks="default",
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            output_config={
                "effort": self.effort,
                "format": {"type": "json_schema", "schema": schema},
            },
        )
        context = {"model": self.model, "effort": self.effort, "request_excerpt": user[:1500]}
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            logger.warning("Claude declined the request; leaving this item unscored.")
            report_issue("error", "linkedin.claude_assistant.structured",
                         f"Claude declined a request (category: {getattr(details, 'category', None)})",
                         severity="low", context=context)
            return None
        if response.stop_reason == "max_tokens":
            logger.warning("Claude's answer was cut off (max_tokens); leaving this item unscored.")
            report_issue("error", "linkedin.claude_assistant.structured",
                         f"Claude's answer hit max_tokens={max_tokens}", context=context)
            return None
        text = next((b.text for b in response.content if getattr(b, "type", "") == "text"), "")
        try:
            return json.loads(text)
        except (TypeError, ValueError) as exc:
            logger.warning("Claude returned text that is not valid JSON; leaving this item unscored.")
            report_issue("error", "linkedin.claude_assistant.structured",
                         "Claude returned text that is not valid JSON", exc=exc,
                         context={**context, "response_text": (text or "")[:1500]})
            return None

    def score_job(self, job, resume_text: str, preferences: Optional[dict] = None) -> Optional[JobScore]:
        system = SCORING_SYSTEM_PROMPT.format(
            resume=resume_text.strip() or "(no resume provided)",
            preferences=summarize_preferences(preferences or {}) or "(none)",
        )
        description = job.description or ""
        user = (
            f"<job>\nTitle: {job.role}\nCompany: {job.company}\nLocation: {job.location}\n"
            f"Apply method: {job.apply_method}\n\n{description or '(no description found)'}\n</job>"
        )
        data = self.structured(system, user, SCORE_SCHEMA)
        return JobScore.from_dict(data) if data else None

    def resolve_job_page(self, page_text: str, known: Optional[dict] = None) -> Optional[dict]:
        """Ask Claude to read a job page the parsers couldn't (missing title,
        company or apply method). Returns the fields Claude found, or None."""
        known_lines = "\n".join(f"{k}: {v}" for k, v in (known or {}).items() if v)
        user = (f"<already_parsed>\n{known_lines or '(nothing)'}\n</already_parsed>\n"
                f"<page_text>\n{page_text}\n</page_text>")
        return self.structured(JOB_PAGE_SYSTEM_PROMPT, user, JOB_PAGE_SCHEMA, max_tokens=2048)

    def ask_direction(self, question: str, options: List[str], context: str = "") -> Optional[dict]:
        """Ask Claude what the crawler should do next. Returns
        ``{"choice", "confidence", "reason"}`` with ``choice`` one of ``options``,
        or None if Claude declined or answered outside the options."""
        user = (f"<situation>\n{context}\n</situation>\n<question>{question}</question>\n"
                "<options>\n" + "\n".join(f"- {o}" for o in options) + "\n</options>")
        data = self.structured(DIRECTION_SYSTEM_PROMPT, user, DIRECTION_SCHEMA, max_tokens=2048)
        if data and data.get("choice") not in options:
            report_issue("ambiguity", "linkedin.claude_assistant.ask_direction",
                         f"Claude answered {data.get('choice')!r}, which is not one of the options",
                         severity="low", context={"question": question, "options": options})
        if not data or data.get("choice") not in options:
            return None
        if data.get("confidence") == "low":
            report_issue("ambiguity", "linkedin.claude_assistant.ask_direction",
                         f"Claude was unsure: {question}", severity="low",
                         context={"question": question, "options": options, "choice": data.get("choice"),
                                  "reason": data.get("reason"),
                                  "page_snippet": context})
        return data
