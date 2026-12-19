"""
Crawl LinkedIn job search results with the new ``/jobs/search-results/`` URLs.

The AI-powered search page no longer renders the classic job cards
(``li[data-occludable-job-id]``, ``[data-job-id]`` ...), so the crawler does not
depend on CSS class names. It collects job IDs from anything on the page that
carries one (the ``job-card-component-ref-<id>`` keys on the new result
cards, ``currentJobId=`` links, ``/jobs/view/<id>`` links, job posting URNs and
the old data attributes, in case an account is still on the classic page), then opens each job at ``/jobs/view/<id>/`` and reads its text.

The parsing helpers are plain functions so they can be tested without a
browser, and the resulting :class:`~src.job.Job` objects are what the resume
builder and a future auto-apply/auto-answer step consume.
"""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

from src.job import Job
from src.linkedin.apply_link import (
    APPLY_BUTTON_SCRIPT,
    EXTERNAL_APPLY_BUTTON_XPATH,
    extract_company_apply_url,
    has_apply_button,
    is_external,
    pick_apply_href,
    unwrap_redirect,
)
from src.linkedin.recruiter import HIRING_TEAM_SCRIPT, RecruiterInfo, extract_hiring_team
from src.storage.app_prompts import report_issue
from src.linkedin.search_url import (
    JobSearchQuery,
    LINKEDIN_BASE_URL,
    build_search_url,
    job_view_url,
    queries_from_preferences,
    search_settings,
)

try:  # keep the pure helpers importable without the logging stack
    from src.logging import logger
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger(__name__)

_JOB_ID_PATTERNS = (
    # AI search result cards (Dec 2026): <div role="button" componentkey="job-card-component-ref-<id>">
    re.compile(r"job-card-component-ref-(\d{6,})"),
    re.compile(r"currentJobId=(\d{6,})"),
    re.compile(r"/jobs/view/(?:[^/\"'?\s]*-)?(\d{6,})"),
    re.compile(r"urn:li:(?:fsd_|fs_)?jobPosting:(\d{6,})"),
    re.compile(r"jobPosting(?:%3A|:)(\d{6,})"),
    re.compile(r"data-(?:occludable-)?job-id=[\"'](\d{6,})"),
)

_ABOUT_HEADINGS = ("About the job", "About this job", "Job description")
_DESCRIPTION_END_MARKERS = (
    "Set alert for similar jobs",
    "About the company",
    "Seniority level",
)

LOGIN_URL = LINKEDIN_BASE_URL + "/login"
_LOGGED_OUT_MARKERS = ("/login", "/checkpoint", "/authwall", "/uas/", "/signup")


# --- pure helpers ----------------------------------------------------------

def extract_job_ids(html: str) -> List[str]:
    """Return unique job IDs found in ``html``, in page order."""
    found = []
    for pattern in _JOB_ID_PATTERNS:
        for match in pattern.finditer(html or ""):
            found.append((match.start(), match.group(1)))
    seen, ordered = set(), []
    for _, job_id in sorted(found):
        if job_id not in seen:
            seen.add(job_id)
            ordered.append(job_id)
    return ordered


def parse_document_title(title: str) -> tuple:
    """LinkedIn job pages are titled ``"<Role> | <Company> | LinkedIn"``."""
    parts = [p.strip() for p in (title or "").split("|")]
    parts = [p for p in parts if p and p.lower() != "linkedin"]
    # Strip a leading notification counter such as "(3) ".
    if parts:
        parts[0] = re.sub(r"^\(\d+\)\s*", "", parts[0])
    role = parts[0] if parts else ""
    company = parts[1] if len(parts) > 1 else ""
    return role, company


def extract_description(page_text: str) -> str:
    """Cut the job description out of the job page's visible text."""
    text = page_text or ""
    start = -1
    for heading in _ABOUT_HEADINGS:
        start = text.find(heading)
        if start != -1:
            start += len(heading)
            break
    if start == -1:
        return ""
    body = text[start:]
    end = len(body)
    for marker in _DESCRIPTION_END_MARKERS:
        idx = body.find(marker)
        if idx != -1:
            end = min(end, idx)
    return body[:end].strip()


def extract_location(page_text: str) -> str:
    """Read the location from the top card line ``"<location> · 5 hours ago · 6 applicants"``."""
    text = page_text or ""
    for heading in _ABOUT_HEADINGS:
        idx = text.find(heading)
        if idx != -1:
            text = text[:idx]
            break
    for line in text.splitlines():
        parts = [p.strip() for p in line.split("·")]
        if len(parts) >= 2 and re.search(r"\b(ago|Reposted|Posted)\b", line, re.IGNORECASE):
            return parts[0]
    return ""


def detect_apply_method(page_text: str) -> str:
    """Look only at the job's top card (before the description) so that
    "Easy Apply" labels on similar-job suggestions are ignored."""
    text = page_text or ""
    for heading in _ABOUT_HEADINGS:
        idx = text.find(heading)
        if idx != -1:
            text = text[:idx]
            break
    if "Easy Apply" in text:
        return "Easy Apply"
    if re.search(r"\bApply\b", text):
        return "External"
    return ""


def is_blacklisted(job: Job, preferences: dict) -> Optional[str]:
    """Return the reason a job is filtered out by the blacklists, or None."""
    def matches(value: str, words: Iterable[str]) -> Optional[str]:
        value_l = (value or "").lower()
        for word in words or []:
            word_l = str(word).strip().lower()
            if word_l and re.search(r"(?<!\w)" + re.escape(word_l) + r"(?!\w)", value_l):
                return word
        return None

    for field_name, key in (("company", "company_blacklist"),
                            ("role", "title_blacklist"),
                            ("location", "location_blacklist")):
        hit = matches(getattr(job, field_name), preferences.get(key) or [])
        if hit:
            return f"{key}: {hit}"
    return None


# --- crawler ---------------------------------------------------------------

class LinkedInJobCrawler:
    """Collect jobs for every search in ``work_preferences.yaml``.

    Optional helpers:

    * ``assistant`` (:class:`~src.linkedin.claude_assistant.ClaudeAssistant`)
      scores each job against ``resume_text``; jobs below ``min_score`` are
      skipped.
      It also reads job pages the parsers can't, and is asked for direction
      when the crawler hits a situation its rules don't cover.
    * ``recruiter_store`` (:class:`~src.storage.mongo.RecruiterStore`) saves
      every recruiter captured to MongoDB.
    """

    def __init__(self, driver, preferences: dict,
                 sleep: Callable[[float], None] = time.sleep,
                 page_load_delay: Sequence[float] = (2.5, 5.0),
                 assistant=None, resume_text: str = "", min_score: int = 0,
                 recruiter_store=None):
        self.driver = driver
        self.preferences = preferences
        self.settings = search_settings(preferences)
        self._sleep = sleep
        self._delay = page_load_delay
        self.assistant = assistant
        self.resume_text = resume_text
        self.min_score = int(min_score or 0)
        self.recruiter_store = recruiter_store
        self.open_external_apply = bool(self.settings.get("open_external_apply", True))
        self.recruiters: List[RecruiterInfo] = []
        self.scores = {}

    # -- session ----------------------------------------------------------
    def is_logged_in(self) -> bool:
        url = (self.driver.current_url or "").lower()
        return "linkedin.com" in url and not any(m in url for m in _LOGGED_OUT_MARKERS)

    def ensure_logged_in(self, timeout_seconds: int = 300) -> None:
        """Open LinkedIn and wait for the user to sign in in the browser window."""
        self.driver.get(LINKEDIN_BASE_URL + "/feed/")
        self._pause()
        if self.is_logged_in():
            return
        logger.info("Please sign in to LinkedIn in the opened browser window...")
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            self._sleep(3)
            if self.is_logged_in():
                logger.info("LinkedIn sign-in detected.")
                return
        raise RuntimeError("Timed out waiting for LinkedIn sign-in.")

    # -- crawling ---------------------------------------------------------
    def search_urls(self) -> List[str]:
        return [self._url(q) for q in queries_from_preferences(self.preferences)]

    def _url(self, query: JobSearchQuery) -> str:
        return build_search_url(
            query,
            url_format=self.settings["url_format"],
            natural_language_keywords=bool(self.settings["natural_language_keywords"]),
        )

    def collect_job_ids(self, query: JobSearchQuery) -> List[str]:
        max_pages = int(self.settings["max_pages"])
        max_jobs = int(self.settings["max_jobs"])
        ids: List[str] = []
        for page in range(max_pages):
            url = self._url(query.page(page))
            logger.info(f"Searching: {url}")
            self.driver.get(url)
            self._pause()
            self._scroll_results()
            new = [i for i in extract_job_ids(self.driver.page_source) if i not in ids]
            if page == 0 and not new:
                report_issue(
                    "ambiguity", "linkedin.job_crawler.collect_job_ids",
                    "The first results page of a search returned no job IDs. Either the search "
                    "has no results or LinkedIn changed the result-card markup.",
                    severity="medium", expected="Job IDs from job-card-component-ref-<id> or /jobs/view/<id> links",
                    context={"search_url": url, "page_url": self.driver.current_url,
                             "page_snippet": self._page_text()},
                )
            logger.info(f"Page {page + 1}: {len(new)} new jobs")
            if not new:
                break
            ids.extend(new)
            if len(ids) >= max_jobs:
                break
        return ids[:max_jobs]

    def fetch_job(self, job_id: str) -> Job:
        return self.fetch_job_details(job_id)[0]

    def fetch_job_details(self, job_id: str) -> Tuple[Job, List[RecruiterInfo]]:
        """Open the job page once and read the job and its hiring team."""
        url = job_view_url(job_id)
        self.driver.get(url)
        self._pause()
        text = self._page_text()
        role, company = parse_document_title(self.driver.title)
        job = Job(
            role=role,
            company=company,
            location=extract_location(text),
            link=url,
            apply_method=detect_apply_method(text),
            description=extract_description(text),
            job_id=job_id,
        )
        if self.assistant is not None and not (job.role and job.company and job.apply_method):
            self._resolve_with_claude(job, text)
        if job.apply_method != "Easy Apply":
            job.external_apply_url = self._external_apply_url()
            if job.external_apply_url and not job.apply_method:
                job.apply_method = "External"
        if not job.apply_method:
            report_issue(
                "ambiguity", "linkedin.job_crawler.detect_apply_method",
                f"Could not tell how to apply to job {job_id} (no Easy Apply or Apply button found).",
                severity="medium", expected="'Easy Apply', 'External' or 'Closed'",
                context={**self._issue_context(job_id, job), "page_snippet": text[:4000]},
            )
        recruiters = extract_hiring_team(text, self._hiring_team_links())
        for person in recruiters:
            person.company, person.role = job.company, job.role
            person.job_id, person.job_url = job_id, url
            person.location, person.apply_method = job.location, job.apply_method
            person.external_apply_url = job.external_apply_url
        if recruiters:
            job.recruiter_link = next((p.profile_url for p in recruiters if p.profile_url), "")
        return job, recruiters

    def crawl(self) -> List[Job]:
        jobs: List[Job] = []
        seen = set()
        max_jobs = int(self.settings["max_jobs"])
        # max_jobs caps the job pages opened (and Claude calls made) across all
        # queries, not only the jobs kept, so filtering never raises activity.
        for query in queries_from_preferences(self.preferences):
            if len(seen) >= max_jobs:
                break
            for job_id in self.collect_job_ids(query):
                if len(seen) >= max_jobs:
                    break
                if job_id in seen:
                    continue
                seen.add(job_id)
                try:
                    job, recruiters = self.fetch_job_details(job_id)
                except Exception as exc:  # keep crawling on a single bad page
                    logger.warning(f"Could not read job {job_id}: {exc}")
                    report_issue("exception", "linkedin.job_crawler.fetch_job_details",
                                 f"Could not read job {job_id}: {exc}", exc=exc,
                                 context=self._issue_context(job_id))
                    continue
                self._capture_recruiters(recruiters)
                reason = is_blacklisted(job, self.preferences)
                if not reason and job.apply_method == "Closed":
                    reason = "no longer accepting applications"
                if not reason and self.settings["easy_apply_only"] and job.apply_method not in ("Easy Apply", ""):
                    reason = "not Easy Apply"
                score = None
                if not reason and self.assistant is not None:
                    score = self._score(job)
                    if score is not None and score.score < self.min_score:
                        reason = f"Claude score {score.score} < {self.min_score}"
                if reason:
                    logger.info(f"Skipping {job.role} at {job.company} ({reason})")
                    continue
                jobs.append(job)
        return jobs

    # -- Claude / recruiter helpers ---------------------------------------
    def _score(self, job: Job):
        try:
            score = self.assistant.score_job(job, self.resume_text, self.preferences)
        except Exception as exc:  # an API error must not stop the crawl
            logger.warning(f"Claude could not score {job.role} at {job.company}: {exc}")
            report_issue("exception", "linkedin.job_crawler._score",
                         f"Claude could not score {job.role} at {job.company}: {exc}", exc=exc,
                         context=self._issue_context(job.job_id, job))
            return None
        if score is not None:
            self.scores[job.job_id] = score
            logger.info(f"Claude score {score.score}/10 ({score.decision}) for {job.role} at {job.company}")
        return score

    def _capture_recruiters(self, recruiters: List[RecruiterInfo]) -> None:
        if not recruiters:
            return
        self.recruiters.extend(recruiters)
        if self.recruiter_store is None:
            return
        try:
            added = self.recruiter_store.save(recruiters)
        except Exception as exc:  # a database hiccup must not stop the crawl
            logger.warning(f"Could not save recruiters to MongoDB: {exc}")
            report_issue("exception", "storage.mongo.RecruiterStore.save",
                         f"Could not save recruiters to MongoDB: {exc}", exc=exc,
                         context={"recruiters": [r.to_dict() for r in recruiters][:5]})
            return
        logger.info(f"Saved {len(recruiters)} recruiter(s), {added} new: {', '.join(r.name for r in recruiters)}")

    def _resolve_with_claude(self, job: Job, page_text: str) -> None:
        """Fill in what the parsers missed by letting Claude read the page."""
        top = page_text
        for heading in _ABOUT_HEADINGS:
            idx = page_text.find(heading)
            if idx != -1:
                top = page_text[:idx + 1500]
                break
        missing = [k for k in ("role", "company", "apply_method") if not getattr(job, k)]
        report_issue(
            "ambiguity", "linkedin.job_crawler.fetch_job_details",
            f"The parsers could not read {', '.join(missing)} from job page {job.job_id}; "
            "Claude was asked to read the page.",
            severity="medium",
            expected="parse_document_title / detect_apply_method find the role, company and apply method",
            context={**self._issue_context(job.job_id, job), "page_snippet": top,
                     "document_title": getattr(self.driver, "title", "")},
        )
        try:
            found = self.assistant.resolve_job_page(
                top, {"role": job.role, "company": job.company, "location": job.location,
                      "apply_method": job.apply_method})
        except Exception as exc:
            logger.warning(f"Claude could not read job {job.job_id}: {exc}")
            report_issue("exception", "linkedin.job_crawler._resolve_with_claude",
                         f"Claude could not read job {job.job_id}: {exc}", exc=exc,
                         context=self._issue_context(job.job_id, job))
            return
        if not found:
            return
        job.role = job.role or found.get("role", "")
        job.company = job.company or found.get("company", "")
        job.location = job.location or found.get("location", "")
        method = found.get("apply_method", "")
        if not job.apply_method and method in ("Easy Apply", "External", "Closed"):
            job.apply_method = method
        logger.info(f"Claude read job {job.job_id}: {job.role} at {job.company} ({job.apply_method or 'unknown'})")

    # -- external apply ---------------------------------------------------
    def _external_apply_url(self) -> str:
        """Employer apply URL: page JSON, then the Apply anchor, then a click."""
        try:
            url = extract_company_apply_url(self.driver.page_source)
        except Exception:
            url = ""
        if url:
            return url
        try:
            candidates = self.driver.execute_script(APPLY_BUTTON_SCRIPT) or []
        except Exception:
            candidates = []
        if not isinstance(candidates, list):
            candidates = []
        url = pick_apply_href(candidates)
        # Clicking opens a tab; skip it when external jobs are filtered out anyway.
        if (url or not self.open_external_apply or self.settings["easy_apply_only"]
                or not has_apply_button(candidates)):
            return url
        return self._click_external_apply()

    def _click_external_apply(self) -> str:
        """Click Apply, read the URL of the employer tab it opens, close it."""
        driver = self.driver
        original = None
        try:
            from selenium.webdriver.common.by import By

            original = driver.current_window_handle
            before = set(driver.window_handles)
            buttons = [b for b in driver.find_elements(By.XPATH, EXTERNAL_APPLY_BUTTON_XPATH) if b.is_displayed()]
            if not buttons:
                return ""
            buttons[0].click()
            self._sleep(2.0)
            new = [h for h in driver.window_handles if h not in before]
            if not new:
                new = self._continue_through_dialog(before)
            if not new:
                return ""
            driver.switch_to.window(new[0])
            self._sleep(3.0)  # let the redirect chain settle
            url = unwrap_redirect(driver.current_url)
            driver.close()
            driver.switch_to.window(original)
            return url if is_external(url) else ""
        except Exception as exc:
            logger.warning(f"Could not open the external apply link: {exc}")
            report_issue("exception", "linkedin.job_crawler._click_external_apply",
                         f"Could not open the external apply link: {exc}", exc=exc,
                         context={"page_url": getattr(driver, "current_url", "")})
            if original is not None:
                try:
                    driver.switch_to.window(original)
                except Exception:
                    pass
            return ""

    def _continue_through_dialog(self, before: set) -> list:
        """LinkedIn sometimes shows a dialog (share profile, safety notice) before
        opening the employer site. Ask Claude which button continues."""
        from selenium.webdriver.common.by import By

        dialog_buttons = [b for b in self.driver.find_elements(By.XPATH, "//*[@role='dialog']//button")
                          if b.is_displayed() and b.text.strip()]
        if not dialog_buttons:
            return []
        labels = [b.text.strip() for b in dialog_buttons]
        choice = None
        try:
            dialog_snapshot = self.driver.find_element(By.XPATH, "//*[@role='dialog']").text
        except Exception:
            dialog_snapshot = ""
        report_issue(
            "ambiguity", "linkedin.job_crawler._continue_through_dialog",
            "LinkedIn showed a dialog after clicking an external Apply button: buttons "
            + ", ".join(repr(l) for l in labels),
            severity="low", expected="The Apply click opens the employer site in a new tab",
            context={"page_url": self.driver.current_url, "page_snippet": dialog_snapshot,
                     "buttons": labels},
        )
        if self.assistant is not None:
            try:
                dialog_text = self.driver.find_element(By.XPATH, "//*[@role='dialog']").text
            except Exception:
                dialog_text = ""
            answer = self.assistant.ask_direction(
                "After clicking Apply on an external job, LinkedIn showed this dialog. "
                "Which button opens the employer's application page without sharing or "
                "submitting anything? Choose 'Give up' if none does.",
                labels + ["Give up"], context=dialog_text)
            if answer and answer["choice"] != "Give up":
                choice = answer["choice"]
                logger.info(f"Claude chose '{choice}' in the apply dialog: {answer['reason']}")
        else:
            choice = next((l for l in labels if l.lower() in ("continue", "continue to apply")), None)
        if not choice:
            return []
        dialog_buttons[labels.index(choice)].click()
        self._sleep(2.0)
        return [h for h in self.driver.window_handles if h not in before]

    # -- browser helpers --------------------------------------------------
    def _pause(self):
        low, high = self._delay
        self._sleep(random.uniform(low, high))

    def _scroll_results(self, steps: int = 6):
        """Scroll the page and any scrollable results list to load lazy cards."""
        script = """
            const els = [document.scrollingElement, ...document.querySelectorAll('main, ul, div')]
              .filter(e => e && e.scrollHeight > e.clientHeight + 50);
            els.forEach(e => e.scrollTop = e.scrollHeight);
        """
        for _ in range(steps):
            try:
                self.driver.execute_script(script)
            except Exception:
                break
            self._sleep(0.8)

    def _issue_context(self, job_id: str = "", job: Optional[Job] = None) -> dict:
        ctx = {"job_id": job_id, "job_url": job_view_url(job_id) if job_id else "",
               "page_url": getattr(self.driver, "current_url", "")}
        if job is not None:
            ctx.update(role=job.role, company=job.company, apply_method=job.apply_method)
        return ctx

    def _hiring_team_links(self) -> List[dict]:
        try:
            links = self.driver.execute_script(HIRING_TEAM_SCRIPT) or []
        except Exception:
            return []
        return [link for link in links if isinstance(link, dict)] if isinstance(links, list) else []

    def _page_text(self) -> str:
        try:
            return self.driver.execute_script("return document.body ? document.body.innerText : ''") or ""
        except Exception:
            return ""


def save_jobs(jobs: List[Job], output_dir: Path, scores: Optional[dict] = None) -> Path:
    """Write the kept jobs, with Claude's score when there is one."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "crawled_jobs.json"
    rows = []
    for job in jobs:
        row = asdict(job)
        score = (scores or {}).get(job.job_id)
        if score is not None:
            row["claude_score"] = asdict(score)
        rows.append(row)
    path.write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")
    return path
