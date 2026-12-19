import json
from types import SimpleNamespace

import mongomock

from src.job import Job
from src.linkedin.apply_link import (
    extract_company_apply_url,
    has_apply_button,
    pick_apply_href,
    unwrap_redirect,
)
from src.linkedin.claude_assistant import ClaudeAssistant
from src.linkedin.job_crawler import LinkedInJobCrawler
from src.linkedin.recruiter import RecruiterInfo
from src.storage import mongo as mongo_mod
from src.storage.mongo import MetadataCache, RecruiterStore, collection_metadata, match_existing_fields


# --- MongoDB ----------------------------------------------------------------

def test_metadata_and_existing_field_names():
    db = mongomock.MongoClient()["jobs"]
    db.recruiter_details.insert_one({"fullName": "Old", "name": "Old", "profileUrl": "u", "jobId": "1",
                                     "source": "manual", "meta": {"tags": ["a"]}})
    meta = collection_metadata(db, "recruiter_details")
    names = {f["name"] for f in meta["fields"]}
    assert {"profileUrl", "jobId", "meta.tags"} <= names and meta["document_count"] == 1
    mapping = match_existing_fields(names)
    assert mapping["profile_url"] == "profileUrl" and mapping["job_id"] == "jobId"
    assert mapping["title"] == "title"

    store = RecruiterStore(db)
    person = RecruiterInfo(name="Jane", profile_url="https://www.linkedin.com/in/jane/", job_id="9",
                           company="Acme", external_apply_url="https://jobs.acme.com/1")
    assert store.save([person]) == 1
    doc = db.recruiter_details.find_one({"profileUrl": "https://www.linkedin.com/in/jane/"})
    assert doc["source"] == "linkedin" and doc["jobId"] == "9" and "profile_url" not in doc
    assert doc["external_apply_url"] == "https://jobs.acme.com/1"
    assert store.save([person]) == 0


def test_metadata_cache_reads_once():
    db = mongomock.MongoClient()["jobs"]
    cache = MetadataCache(db)
    calls = []
    real = mongo_mod.collection_metadata
    mongo_mod.collection_metadata = lambda *a, **k: calls.append(a) or real(*a, **k)
    try:
        cache.get("recruiter_details")
        cache.get("recruiter_details")
        cache.get("recruiter_details", refresh=True)
    finally:
        mongo_mod.collection_metadata = real
    assert len(calls) == 2


def test_mcp_tools_read_metadata(monkeypatch):
    from src.mcp_server import mongo_metadata as server

    client = mongomock.MongoClient()
    client["jobs"].recruiter_details.insert_one({"name": "Jane", "company": "Acme", "source": "linkedin",
                                                 "updated_at": "2026-12-19"})
    monkeypatch.setenv("MONGODB_URI", "mongodb://unused")
    monkeypatch.setenv("MONGODB_DB", "jobs")
    server._state.clear()
    server._cache(client=client)
    assert server.list_collections() == ["recruiter_details"]
    meta = server.collection_metadata("recruiter_details")
    assert {"name", "company", "source"} <= {f["name"] for f in meta["fields"]}
    assert [r["name"] for r in server.recent_recruiters(company="acme")] == ["Jane"]
    server._state.clear()


# --- external apply links -------------------------------------------------

def test_company_apply_url_from_page_json():
    html = '<code>{"applyMethod":{"companyApplyUrl":"https:\\/\\/jobs.acme.com\\/apply?id=1\\u0026src=li"}}</code>'
    assert extract_company_apply_url(html) == "https://jobs.acme.com/apply?id=1&src=li"
    escaped = '&quot;companyApplyUrl&quot;:&quot;https://boards.greenhouse.io/acme/jobs/1&quot;'
    assert extract_company_apply_url(escaped) == "https://boards.greenhouse.io/acme/jobs/1"
    assert extract_company_apply_url('"companyApplyUrl":"https://www.linkedin.com/jobs/view/1"') == ""
    assert extract_company_apply_url("") == ""


def test_apply_anchor_and_redirects():
    wrapped = "https://www.linkedin.com/redir/redirect?url=https%3A%2F%2Fjobs.lever.co%2Facme%2F1&urlhash=x"
    assert unwrap_redirect(wrapped) == "https://jobs.lever.co/acme/1"
    assert pick_apply_href([{"tag": "a", "href": wrapped}]) == "https://jobs.lever.co/acme/1"
    assert pick_apply_href([{"tag": "button", "href": ""}]) == ""
    assert has_apply_button([{"tag": "button"}]) and not has_apply_button([])


class ExternalJobDriver:
    current_url = ""

    def __init__(self):
        self.visited = []

    def get(self, url):
        self.current_url = url
        self.visited.append(url)

    @property
    def page_source(self):
        if "/jobs/view/" in self.current_url:
            return '{"companyApplyUrl":"https://jobs.acme.com/42"}'
        return '<div componentkey="job-card-component-ref-3000001"></div>' if "start=" not in self.current_url else ""

    title = "LinkedIn"  # unparseable title: Claude has to read the page

    def execute_script(self, script):
        if "innerText" in script and "hiring team" not in script and "apply" not in script.lower():
            return "Acme\nData Engineer\nMunich · 1 day ago\nApply\nAbout the job\nBuild pipelines."
        return []


def test_external_job_captured_and_claude_fills_ambiguous_page():
    payload = {"role": "Data Engineer", "company": "Acme", "location": "Munich",
               "apply_method": "External", "notes": ""}
    calls = []
    messages = SimpleNamespace(create=lambda **kw: calls.append(kw) or SimpleNamespace(
        stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(payload))]))

    class NoScore(ClaudeAssistant):
        def score_job(self, *a, **k):
            return None

    assistant = NoScore(client=SimpleNamespace(beta=SimpleNamespace(messages=messages)))
    prefs = {"positions": ["Engineer"], "linkedin_search": {"max_pages": 1, "max_jobs": 5,
                                                            "easy_apply_only": False}}
    crawler = LinkedInJobCrawler(ExternalJobDriver(), prefs, sleep=lambda _: None,
                                 page_load_delay=(0, 0), assistant=assistant)
    jobs = crawler.crawl()
    assert len(jobs) == 1
    job = jobs[0]
    assert (job.role, job.company) == ("Data Engineer", "Acme")
    assert job.apply_method == "External" and job.external_apply_url == "https://jobs.acme.com/42"
    assert "Build pipelines" in calls[0]["messages"][0]["content"]


def test_ask_direction_validates_choice():
    def client_for(choice):
        msg = SimpleNamespace(create=lambda **kw: SimpleNamespace(stop_reason="end_turn", content=[
            SimpleNamespace(type="text", text=json.dumps({"choice": choice, "confidence": "high",
                                                          "reason": "r"}))]))
        return SimpleNamespace(beta=SimpleNamespace(messages=msg))

    ok = ClaudeAssistant(client=client_for("Continue")).ask_direction("Which?", ["Continue", "Give up"])
    assert ok["choice"] == "Continue"
    assert ClaudeAssistant(client=client_for("Share profile")).ask_direction("Which?", ["Continue"]) is None
