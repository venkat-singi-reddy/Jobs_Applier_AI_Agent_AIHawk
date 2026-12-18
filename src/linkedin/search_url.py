"""
Build LinkedIn job search URLs.

LinkedIn retired its classic job search page (``/jobs/search/``) in late 2026.
Requests to the old path are now redirected to the AI-powered search page at
``/jobs/search-results/``. On the new page:

* ``keywords`` and ``f_TPR`` (date posted) survive the redirect,
* the filters LinkedIn kept in AI search (date posted, company, experience
  level, job type, remote, Easy Apply, "in your network", "under 10
  applicants") still use their classic ``f_*`` codes,
* ``location`` and ``sortBy`` are dropped by the redirect, and the Hybrid and
  On-site filters are not offered yet.

Because the new search understands natural language, this module can also
fold the location and workplace type into the ``keywords`` text so the AI
search still honours them. Every classic filter code is still sent, so the
same URL keeps working if LinkedIn restores a filter or for accounts that are
still on the classic page (``url_format="classic"``).

This module has no third-party dependencies so it can be unit tested and
reused by the crawler and any future auto-apply code.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Dict, Iterable, List, Optional, Sequence
from urllib.parse import urlencode

LINKEDIN_BASE_URL = "https://www.linkedin.com"
SEARCH_RESULTS_PATH = "/jobs/search-results/"  # current AI-powered search
CLASSIC_SEARCH_PATH = "/jobs/search/"  # retired, kept as a fallback
JOB_VIEW_URL = LINKEDIN_BASE_URL + "/jobs/view/{job_id}/"

URL_FORMAT_SEARCH_RESULTS = "search_results"
URL_FORMAT_CLASSIC = "classic"
URL_FORMATS = (URL_FORMAT_SEARCH_RESULTS, URL_FORMAT_CLASSIC)

# The ``origin`` LinkedIn itself sets when a filter is applied on the new page.
SEARCH_RESULTS_ORIGIN = "JOB_SEARCH_PAGE_JOB_FILTER"

RESULTS_PER_PAGE = 25

# --- LinkedIn filter codes -------------------------------------------------

# f_E
EXPERIENCE_LEVEL_CODES: Dict[str, str] = {
    "internship": "1",
    "entry": "2",
    "associate": "3",
    "mid_senior_level": "4",
    "director": "5",
    "executive": "6",
}

# f_JT
JOB_TYPE_CODES: Dict[str, str] = {
    "full_time": "F",
    "part_time": "P",
    "contract": "C",
    "temporary": "T",
    "internship": "I",
    "volunteer": "V",
    "other": "O",
}

# f_WT
WORKPLACE_CODES: Dict[str, str] = {
    "onsite": "1",
    "remote": "2",
    "hybrid": "3",
}

# f_TPR, a rolling window in seconds ("r<seconds>").
DATE_POSTED_SECONDS: Dict[str, Optional[int]] = {
    "all_time": None,
    "month": 30 * 24 * 3600,
    "week": 7 * 24 * 3600,
    "24_hours": 24 * 3600,
    "past_hour": 3600,
}

# sortBy
SORT_CODES: Dict[str, str] = {
    "recent": "DD",
    "relevant": "R",
}

# Natural-language phrases used to fold filters into the keywords for AI search.
_WORKPLACE_PHRASES = {"onsite": "on-site", "remote": "remote", "hybrid": "hybrid"}
_EXPERIENCE_PHRASES = {
    "internship": "internship",
    "entry": "entry",
    "associate": "associate",
    "mid_senior_level": "mid-senior",
    "director": "director",
    "executive": "executive",
}
_JOB_TYPE_PHRASES = {
    "full_time": "full-time",
    "part_time": "part-time",
    "contract": "contract",
    "temporary": "temporary",
    "internship": "internship",
    "volunteer": "volunteer",
    "other": "other",
}
_DATE_PHRASES = {
    "past_hour": "posted in the past hour",
    "24_hours": "posted in the past 24 hours",
    "week": "posted in the past week",
    "month": "posted in the past month",
}


def _or_list(words: List[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " or " + words[-1]


def _ordered_codes(selected: Iterable[str], codes: Dict[str, str], kind: str) -> List[str]:
    selected = list(selected)
    unknown = [s for s in selected if s not in codes]
    if unknown:
        raise ValueError(f"Unknown {kind}: {', '.join(unknown)}. Valid values: {', '.join(codes)}")
    # Keep LinkedIn's canonical order so URLs are stable regardless of input order.
    return [code for name, code in codes.items() if name in selected]


@dataclass(frozen=True)
class JobSearchQuery:
    """Everything needed to describe one LinkedIn job search."""

    keywords: str = ""
    location: str = ""
    geo_id: Optional[str] = None
    workplace_types: Sequence[str] = ()  # onsite / remote / hybrid
    experience_levels: Sequence[str] = ()  # keys of EXPERIENCE_LEVEL_CODES
    job_types: Sequence[str] = ()  # keys of JOB_TYPE_CODES
    date_posted: str = "all_time"  # key of DATE_POSTED_SECONDS
    posted_within_seconds: Optional[int] = None  # overrides date_posted
    easy_apply_only: bool = False
    under_10_applicants: bool = False
    in_your_network: bool = False
    company_ids: Sequence[str] = ()  # LinkedIn numeric company IDs (f_C)
    distance: Optional[int] = None  # miles, used with a location
    sort_by: Optional[str] = None  # recent / relevant
    start: int = 0  # result offset for pagination
    extra_params: Dict[str, str] = field(default_factory=dict)

    # ------------------------------------------------------------------
    def with_start(self, start: int) -> "JobSearchQuery":
        return replace(self, start=max(0, int(start)))

    def page(self, page_index: int) -> "JobSearchQuery":
        return self.with_start(page_index * RESULTS_PER_PAGE)

    # ------------------------------------------------------------------
    def date_window_seconds(self) -> Optional[int]:
        if self.posted_within_seconds is not None:
            if int(self.posted_within_seconds) <= 0:
                raise ValueError("posted_within_seconds must be a positive number of seconds")
            return int(self.posted_within_seconds)
        if self.date_posted not in DATE_POSTED_SECONDS:
            raise ValueError(
                f"Unknown date_posted '{self.date_posted}'. Valid values: {', '.join(DATE_POSTED_SECONDS)}"
            )
        return DATE_POSTED_SECONDS[self.date_posted]

    def natural_language_keywords(self) -> str:
        """Keywords with the filters phrased for LinkedIn's AI search.

        The AI search page drops ``location``, ``f_E`` and ``f_WT`` from the URL,
        so they are also written out in words, e.g.
        ``"remote software engineer, entry or associate level, full-time, in Germany, posted in the past 24 hours"``.
        """
        core = self.keywords.strip() or "jobs"
        workplace = [w for w in WORKPLACE_CODES if w in self.workplace_types]
        # Only mention a filter when it narrows the search.
        if workplace and len(workplace) < len(WORKPLACE_CODES):
            core = f"{_or_list([_WORKPLACE_PHRASES[w] for w in workplace])} {core}"
        clauses = [core]
        experience = [_EXPERIENCE_PHRASES[e] for e in EXPERIENCE_LEVEL_CODES if e in self.experience_levels]
        if experience and len(experience) < len(EXPERIENCE_LEVEL_CODES):
            clauses.append(f"{_or_list(experience)} level")
        job_types = [_JOB_TYPE_PHRASES[j] for j in JOB_TYPE_CODES if j in self.job_types]
        if job_types and len(job_types) < len(JOB_TYPE_CODES):
            clauses.append(_or_list(job_types))
        if self.location.strip():
            clauses.append(f"in {self.location.strip()}")
        if self.posted_within_seconds is None and self.date_posted in _DATE_PHRASES:
            clauses.append(_DATE_PHRASES[self.date_posted])
        return ", ".join(clauses)

    # ------------------------------------------------------------------
    def to_params(self, url_format: str = URL_FORMAT_SEARCH_RESULTS,
                  natural_language_keywords: bool = True) -> Dict[str, str]:
        if url_format not in URL_FORMATS:
            raise ValueError(f"Unknown url_format '{url_format}'. Valid values: {', '.join(URL_FORMATS)}")

        params: Dict[str, str] = {}
        semantic = url_format == URL_FORMAT_SEARCH_RESULTS

        keywords = (
            self.natural_language_keywords()
            if semantic and natural_language_keywords
            else self.keywords.strip()
        )
        if keywords:
            params["keywords"] = keywords
        if self.location.strip():
            params["location"] = self.location.strip()
        if self.geo_id:
            params["geoId"] = str(self.geo_id)
        if self.distance is not None and (self.location.strip() or self.geo_id):
            params["distance"] = str(int(self.distance))

        window = self.date_window_seconds()
        if window:
            params["f_TPR"] = f"r{window}"

        experience = _ordered_codes(self.experience_levels, EXPERIENCE_LEVEL_CODES, "experience level")
        if experience and len(experience) < len(EXPERIENCE_LEVEL_CODES):
            params["f_E"] = ",".join(experience)

        job_types = _ordered_codes(self.job_types, JOB_TYPE_CODES, "job type")
        if job_types and len(job_types) < len(JOB_TYPE_CODES):
            params["f_JT"] = ",".join(job_types)

        workplace = _ordered_codes(self.workplace_types, WORKPLACE_CODES, "workplace type")
        if workplace and len(workplace) < len(WORKPLACE_CODES):
            params["f_WT"] = ",".join(workplace)

        if self.company_ids:
            ids = [str(c).strip() for c in self.company_ids if str(c).strip()]
            bad = [c for c in ids if not c.isdigit()]
            if bad:
                raise ValueError(f"Company IDs must be numeric LinkedIn IDs, got: {', '.join(bad)}")
            if ids:
                params["f_C"] = ",".join(ids)

        if self.easy_apply_only:
            params["f_AL"] = "true"
        if self.under_10_applicants:
            params["f_EA"] = "true"
        if self.in_your_network:
            params["f_JIYN"] = "true"

        if self.sort_by:
            if self.sort_by not in SORT_CODES:
                raise ValueError(f"Unknown sort_by '{self.sort_by}'. Valid values: {', '.join(SORT_CODES)}")
            params["sortBy"] = SORT_CODES[self.sort_by]

        if semantic:
            params["origin"] = SEARCH_RESULTS_ORIGIN
        if self.start:
            params["start"] = str(self.start)

        params.update({k: str(v) for k, v in self.extra_params.items()})
        return params


def build_search_url(query: JobSearchQuery, url_format: str = URL_FORMAT_SEARCH_RESULTS,
                     natural_language_keywords: bool = True) -> str:
    """Return the LinkedIn job search URL for ``query``."""
    params = query.to_params(url_format=url_format, natural_language_keywords=natural_language_keywords)
    path = SEARCH_RESULTS_PATH if url_format == URL_FORMAT_SEARCH_RESULTS else CLASSIC_SEARCH_PATH
    # LinkedIn encodes spaces as %20 and keeps commas readable in its own URLs.
    query_string = urlencode(params, safe=",")
    query_string = query_string.replace("+", "%20")
    return f"{LINKEDIN_BASE_URL}{path}?{query_string}" if query_string else f"{LINKEDIN_BASE_URL}{path}"


def job_view_url(job_id: str) -> str:
    return JOB_VIEW_URL.format(job_id=job_id)


# --- work_preferences.yaml --------------------------------------------------

def _enabled(section: Optional[dict]) -> List[str]:
    return [key for key, value in (section or {}).items() if value is True]


def _date_posted_from_preferences(date_section: Optional[dict]) -> str:
    """Pick the narrowest enabled date window (matches the old bot's behaviour)."""
    enabled = set(_enabled(date_section))
    for key in ("past_hour", "24_hours", "week", "month", "all_time"):
        if key in enabled:
            return key
    return "all_time"


def search_settings(preferences: dict) -> dict:
    """The ``linkedin_search`` block with defaults applied."""
    settings = dict(preferences.get("linkedin_search") or {})
    settings.setdefault("url_format", URL_FORMAT_SEARCH_RESULTS)
    settings.setdefault("natural_language_keywords", True)
    settings.setdefault("easy_apply_only", False)
    settings.setdefault("under_10_applicants", False)
    settings.setdefault("in_your_network", False)
    settings.setdefault("sort_by", "recent")
    settings.setdefault("posted_within_hours", None)
    settings.setdefault("companies", [])
    settings.setdefault("geo_ids", {})
    settings.setdefault("max_pages", 5)
    settings.setdefault("max_jobs", 100)
    return settings


def queries_from_preferences(preferences: dict) -> List[JobSearchQuery]:
    """One query per (position, location) pair in ``work_preferences.yaml``."""
    settings = search_settings(preferences)
    workplace = [w for w in WORKPLACE_CODES if preferences.get(w) is True]
    positions = preferences.get("positions") or [""]
    locations = preferences.get("locations") or [""]
    geo_ids = settings.get("geo_ids") or {}
    hours = settings.get("posted_within_hours")

    base = dict(
        workplace_types=tuple(workplace),
        experience_levels=tuple(_enabled(preferences.get("experience_level"))),
        job_types=tuple(_enabled(preferences.get("job_types"))),
        date_posted=_date_posted_from_preferences(preferences.get("date")),
        posted_within_seconds=int(float(hours) * 3600) if hours else None,
        easy_apply_only=bool(settings["easy_apply_only"]),
        under_10_applicants=bool(settings["under_10_applicants"]),
        in_your_network=bool(settings["in_your_network"]),
        company_ids=tuple(str(c) for c in settings.get("companies") or []),
        distance=preferences.get("distance"),
        sort_by=settings.get("sort_by") or None,
    )
    return [
        JobSearchQuery(
            keywords=position,
            location=location,
            geo_id=str(geo_ids[location]) if location in geo_ids else None,
            **base,
        )
        for position in positions
        for location in locations
    ]


def search_urls_from_preferences(preferences: dict) -> List[str]:
    settings = search_settings(preferences)
    return [
        build_search_url(
            q,
            url_format=settings["url_format"],
            natural_language_keywords=bool(settings["natural_language_keywords"]),
        )
        for q in queries_from_preferences(preferences)
    ]
