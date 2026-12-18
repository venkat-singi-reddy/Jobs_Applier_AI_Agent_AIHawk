from urllib.parse import parse_qs, urlparse

import pytest

from src.linkedin.search_url import (
    JobSearchQuery,
    build_search_url,
    queries_from_preferences,
    search_urls_from_preferences,
)


def params(url):
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


def test_default_uses_new_search_results_path():
    url = build_search_url(JobSearchQuery(keywords="python developer"))
    parsed = urlparse(url)
    assert parsed.netloc == "www.linkedin.com"
    assert parsed.path == "/jobs/search-results/"
    assert params(url)["origin"] == "JOB_SEARCH_PAGE_JOB_FILTER"
    assert "%20" in url and "+" not in url


def test_classic_format_still_available():
    url = build_search_url(JobSearchQuery(keywords="python developer"), url_format="classic")
    assert urlparse(url).path == "/jobs/search/"
    assert params(url)["keywords"] == "python developer"
    assert "origin" not in params(url)


def test_all_filters_are_encoded():
    q = JobSearchQuery(
        keywords="data engineer",
        location="Germany",
        geo_id="101282230",
        workplace_types=("hybrid", "remote"),
        experience_levels=("mid_senior_level", "entry"),
        job_types=("contract", "full_time"),
        date_posted="week",
        easy_apply_only=True,
        under_10_applicants=True,
        in_your_network=True,
        company_ids=("1441", "1035"),
        distance=25,
        sort_by="recent",
        start=50,
    )
    p = params(build_search_url(q, url_format="classic"))
    assert p == {
        "keywords": "data engineer",
        "location": "Germany",
        "geoId": "101282230",
        "distance": "25",
        "f_TPR": "r604800",
        "f_E": "2,4",
        "f_JT": "F,C",
        "f_WT": "2,3",
        "f_C": "1441,1035",
        "f_AL": "true",
        "f_EA": "true",
        "f_JIYN": "true",
        "sortBy": "DD",
        "start": "50",
    }


def test_natural_language_keywords_for_ai_search():
    q = JobSearchQuery(keywords="software engineer", location="Germany",
                       workplace_types=("remote",), date_posted="24_hours")
    p = params(build_search_url(q))
    assert p["keywords"] == "remote software engineer, in Germany, posted in the past 24 hours"
    assert p["f_WT"] == "2"
    assert p["f_TPR"] == "r86400"
    plain = params(build_search_url(q, natural_language_keywords=False))
    assert plain["keywords"] == "software engineer"


def test_selecting_every_option_omits_the_filter():
    q = JobSearchQuery(keywords="x", workplace_types=("onsite", "remote", "hybrid"))
    p = params(build_search_url(q))
    assert "f_WT" not in p
    assert p["keywords"] == "x"


def test_custom_window_and_past_hour():
    assert params(build_search_url(JobSearchQuery(posted_within_seconds=7200)))["f_TPR"] == "r7200"
    assert params(build_search_url(JobSearchQuery(date_posted="past_hour")))["f_TPR"] == "r3600"
    assert "f_TPR" not in params(build_search_url(JobSearchQuery(date_posted="all_time")))


def test_pagination():
    q = JobSearchQuery(keywords="x")
    assert "start" not in params(build_search_url(q.page(0)))
    assert params(build_search_url(q.page(2)))["start"] == "50"


@pytest.mark.parametrize("kwargs", [
    {"experience_levels": ("guru",)},
    {"job_types": ("forever",)},
    {"workplace_types": ("moon",)},
    {"date_posted": "decade"},
    {"sort_by": "random"},
    {"company_ids": ("google",)},
])
def test_invalid_values_raise(kwargs):
    with pytest.raises(ValueError):
        build_search_url(JobSearchQuery(**kwargs))


PREFS = {
    "remote": True,
    "hybrid": True,
    "onsite": False,
    "experience_level": {"internship": False, "entry": True, "associate": True,
                         "mid_senior_level": True, "director": False, "executive": False},
    "job_types": {"full_time": True, "contract": False, "part_time": False, "temporary": True,
                  "internship": False, "other": False, "volunteer": True},
    "date": {"all_time": False, "month": False, "week": True, "24_hours": True},
    "positions": ["Software engineer", "Backend developer"],
    "locations": ["Germany", "Netherlands"],
    "distance": 100,
    "linkedin_search": {"easy_apply_only": True, "companies": ["1441"],
                        "geo_ids": {"Germany": "101282230"}},
}


def test_queries_from_preferences():
    queries = queries_from_preferences(PREFS)
    assert len(queries) == 4
    first = queries[0]
    assert first.keywords == "Software engineer" and first.location == "Germany"
    assert first.geo_id == "101282230"
    assert queries[1].geo_id is None
    assert first.workplace_types == ("remote", "hybrid")
    assert first.date_posted == "24_hours"  # narrowest enabled window wins
    assert first.easy_apply_only and first.company_ids == ("1441",)
    assert first.sort_by == "recent"


def test_search_urls_from_preferences():
    urls = search_urls_from_preferences(PREFS)
    p = params(urls[0])
    assert urlparse(urls[0]).path == "/jobs/search-results/"
    assert p["keywords"] == (
        "remote or hybrid Software engineer, entry, associate or mid-senior level, "
        "full-time, temporary or volunteer, in Germany, posted in the past 24 hours"
    )
    assert p["f_E"] == "2,3,4"
    assert p["f_JT"] == "F,T,V"
    assert p["f_WT"] == "2,3"
    assert p["f_AL"] == "true"
    assert p["distance"] == "100"


def test_posted_within_hours_overrides_date():
    prefs = dict(PREFS, linkedin_search={"posted_within_hours": 6, "url_format": "classic"})
    p = params(search_urls_from_preferences(prefs)[0])
    assert p["f_TPR"] == "r21600"
    assert urlparse(search_urls_from_preferences(prefs)[0]).path == "/jobs/search/"
