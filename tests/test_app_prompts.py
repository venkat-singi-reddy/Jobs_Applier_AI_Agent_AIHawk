import mongomock
import pytest

from src.storage import app_prompts
from src.storage.app_prompts import IssueReporter, mark_addressed, safe_config, scrub


@pytest.fixture
def coll():
    return mongomock.MongoClient()["jobs"]["app_prompts"]


def boom():
    raise ValueError("selector .jobs-card not found for job 4242424242")


def test_exception_record_has_prompt_and_dedupes(coll):
    reporter = IssueReporter(coll, config={"positions": ["Engineer"], "llm_api_key": "sk-abcdefghijklmnopqrstu"})
    fps = []
    for job_id in ("1000001", "1000002"):
        try:
            boom()
        except ValueError as exc:
            fps.append(reporter.report(
                "exception", "linkedin.job_crawler.fetch_job_details", f"Could not read job {job_id}: {exc}",
                exc=exc, context={"job_id": job_id, "job_url": f"https://www.linkedin.com/jobs/view/{job_id}/",
                                  "page_snippet": "About the job\nx" * 1000}))
    assert fps[0] == fps[1]  # job ids don't split the same issue
    doc = coll.find_one({"_id": fps[0]})
    assert doc["occurrences"] == 2 and doc["issue_addressed"] is False
    assert doc["type"] == "exception" and doc["severity"] == "high" and doc["exception_type"] == "ValueError"
    assert "boom" in doc["stack_trace"] and doc["context"]["job_id"] == "1000002"
    assert len(doc["context"]["page_snippet"]) <= 4000
    for key in ("created_at", "last_seen", "addressed_at", "addressed_by", "resolution_notes", "source",
                "environment", "config_snapshot", "prompt"):
        assert key in doc
    assert "llm_api_key" not in doc["config_snapshot"] and doc["config_snapshot"]["positions"] == ["Engineer"]
    assert "Could not read job" in doc["prompt"] and "mark_prompt_addressed" in doc["prompt"]
    assert "Stack trace" in doc["prompt"]


def test_addressed_issue_reopens_when_it_happens_again(coll):
    reporter = IssueReporter(coll)
    fp = reporter.report("ambiguity", "crawler.collect_job_ids", "no job ids on first page", severity="medium")
    assert coll.find_one({"_id": fp})["type"] == "ambiguity"
    assert mark_addressed(coll, fp, "claude-code", "new selector, PR 9")
    doc = coll.find_one({"_id": fp})
    assert doc["issue_addressed"] is True and doc["addressed_by"] == "claude-code"
    reporter.report("ambiguity", "crawler.collect_job_ids", "no job ids on first page")
    doc = coll.find_one({"_id": fp})
    assert doc["issue_addressed"] is False and doc["reopened_count"] == 1 and doc["occurrences"] == 2


def test_secrets_are_scrubbed():
    text = ("api_key=sk-ant-api03-SECRETSECRETSECRET mongodb://user:pa55@host/db "
            "Authorization: Bearer abcdefghijklmnop1234 password: hunter2 li_at=AQEDAT123")
    out = scrub(text)
    for secret in ("SECRETSECRET", "pa55", "abcdefghijklmnop1234", "hunter2", "AQEDAT123"):
        assert secret not in out
    cfg = safe_config({"mongodb": {"uri": "mongodb://u:p@h", "database": "jobs"}, "anthropic_api_key": "x",
                       "nested": [{"token": "t", "ok": 1}]})
    assert cfg == {"mongodb": {"database": "jobs"}, "nested": [{"ok": 1}]}


class BrokenCollection:
    def find_one(self, *a, **k):
        raise RuntimeError("server selection timeout")


def test_reporting_never_raises():
    reporter = IssueReporter(BrokenCollection())
    assert reporter.report("error", "x", "y") is None
    assert reporter.collection is None  # stops retrying an unreachable database
    assert IssueReporter(None).report("error", "x", "y") is None


def test_logged_errors_are_captured(coll, monkeypatch):
    monkeypatch.setattr(app_prompts, "_hooks_installed", False)
    reporter = app_prompts.configure(coll, {})
    from src.logging import logger

    try:
        try:
            boom()
        except ValueError:
            logger.exception("Resume generation failed")
        docs = list(coll.find({"component": {"$regex": "test_logged_errors_are_captured"}}))
        assert len(docs) == 1 and docs[0]["type"] == "exception"
        assert docs[0]["exception_type"] == "ValueError"
    finally:
        app_prompts.configure(None, capture_logged_errors=False)
    assert reporter.collection is coll


def test_mcp_prompt_tools(coll, monkeypatch):
    from src.mcp_server import mongo_metadata as server

    client = mongomock.MongoClient()
    IssueReporter(client["jobs"]["app_prompts"]).report("error", "a.b", "first")
    monkeypatch.setenv("MONGODB_URI", "mongodb://unused")
    monkeypatch.setenv("MONGODB_DB", "jobs")
    server._state.clear()
    server._cache(client=client)
    try:
        open_items = server.list_open_prompts()
        assert [i["message"] for i in open_items] == ["first"]
        full = server.get_app_prompt(open_items[0]["id"])
        assert "first" in full["prompt"]
        assert server.mark_prompt_addressed(open_items[0]["id"], "claude", "fixed")["issue_addressed"]
        assert server.list_open_prompts() == []
    finally:
        server._state.clear()


def test_crawler_records_ambiguity(coll):
    from tests.test_linkedin_job_crawler import FakeDriver
    from src.linkedin.job_crawler import LinkedInJobCrawler

    app_prompts.configure(coll, {}, capture_logged_errors=False)
    try:
        driver = FakeDriver({"search-results": "<div>no cards here</div>"})
        prefs = {"positions": ["Engineer"], "linkedin_search": {"max_pages": 1}}
        LinkedInJobCrawler(driver, prefs, sleep=lambda _: None, page_load_delay=(0, 0)).crawl()
    finally:
        app_prompts.configure(None, capture_logged_errors=False)
    doc = coll.find_one({"type": "ambiguity"})
    assert doc["component"] == "linkedin.job_crawler.collect_job_ids"
    assert "search-results" in doc["context"]["search_url"] and doc["issue_addressed"] is False
