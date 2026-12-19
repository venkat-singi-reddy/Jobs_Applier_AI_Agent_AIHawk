import json
from types import SimpleNamespace

from src.job import Job
from src.linkedin.claude_assistant import ClaudeAssistant, JobScore, claude_settings
from src.linkedin.job_crawler import LinkedInJobCrawler, save_jobs
from src.linkedin.recruiter import extract_hiring_team, normalize_profile_url
from src.storage.mongo import RecruiterStore
import mongomock


HIRING_PAGE = """Acme Corp
Senior Engineer
Berlin, Germany · 2 days ago · 40 applicants
Easy Apply
Meet the hiring team
Jane Doe
· 3rd
Senior Technical Recruiter at Acme Corp
Job poster
Message
About the job
We build things.
About the company"""

LINKS = [
    {"href": "https://www.linkedin.com/in/jane-doe-123/?miniProfileUrn=urn%3Ali", "text": "Jane Doe\n· 3rd"},
]


def test_extract_hiring_team_with_links():
    people = extract_hiring_team(HIRING_PAGE, LINKS)
    assert len(people) == 1
    jane = people[0]
    assert jane.name == "Jane Doe"
    assert jane.title == "Senior Technical Recruiter at Acme Corp"
    assert jane.profile_url == "https://www.linkedin.com/in/jane-doe-123/"
    assert jane.is_job_poster


def test_extract_hiring_team_text_only_and_missing():
    people = extract_hiring_team(HIRING_PAGE, [])
    assert [(p.name, p.title) for p in people] == [("Jane Doe", "Senior Technical Recruiter at Acme Corp")]
    assert extract_hiring_team("About the job\nNothing here", []) == []
    assert normalize_profile_url("/company/acme/") == ""


class FakeMessages:
    def __init__(self, payload, stop_reason="end_turn"):
        self.payload, self.stop_reason, self.calls = payload, stop_reason, []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            stop_reason=self.stop_reason,
            content=[SimpleNamespace(type="thinking", thinking=""),
                     SimpleNamespace(type="text", text=json.dumps(self.payload))],
        )


def fake_client(payload, stop_reason="end_turn"):
    messages = FakeMessages(payload, stop_reason)
    return SimpleNamespace(beta=SimpleNamespace(messages=messages)), messages


SCORE = {"score": 8, "decision": "apply", "reasons": ["Python match"], "matched_skills": ["Python"],
         "missing_requirements": [], "dealbreakers": []}


def test_score_job_request_shape():
    client, messages = fake_client(SCORE)
    assistant = ClaudeAssistant(client=client, model="claude-opus-5-5", effort="low")
    score = assistant.score_job(Job(role="Engineer", company="Acme", description="Python"),
                                "Resume: Python dev", {"positions": ["Engineer"]})
    assert score == JobScore.from_dict(SCORE)
    call = messages.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert call["output_config"]["effort"] == "low"
    assert "Resume: Python dev" in call["system"][0]["text"]
    assert call["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "Python" in call["messages"][0]["content"]


def test_score_job_refusal_returns_none():
    client, _ = fake_client({}, stop_reason="refusal")
    assert ClaudeAssistant(client=client).score_job(Job(role="x"), "resume") is None


def test_claude_settings_defaults():
    settings = claude_settings({})
    assert settings["enabled"] is False and settings["model"] == "claude-opus-5-5"
    assert claude_settings({"linkedin_search": {"claude": {"min_score": 8}}})["min_score"] == 8


class HiringDriver:
    def __init__(self):
        self.current_url, self.visited = "", []

    def get(self, url):
        self.current_url = url
        self.visited.append(url)

    @property
    def page_source(self):
        if "search-results" in self.current_url and "start=" not in self.current_url:
            return ('<div componentkey="job-card-component-ref-2000001"></div>'
                    '<div componentkey="job-card-component-ref-2000002"></div>')
        return ""

    @property
    def title(self):
        job_id = self.current_url.rstrip("/").split("/")[-1]
        return f"Engineer {job_id} | Acme | LinkedIn"

    def execute_script(self, script):
        if "Meet the hiring team" in script:
            return LINKS
        if "innerText" in script:
            return HIRING_PAGE
        return None


class ScriptedAssistant:
    def __init__(self, scores):
        self.scores = scores

    def score_job(self, job, resume_text, preferences=None):
        return JobScore.from_dict({**SCORE, "score": self.scores[job.job_id]})


def test_crawl_scores_filters_and_saves_recruiters(tmp_path):
    prefs = {"positions": ["Engineer"], "locations": ["Germany"],
             "linkedin_search": {"max_pages": 2, "max_jobs": 10}}
    db = mongomock.MongoClient()["jobs"]
    crawler = LinkedInJobCrawler(
        HiringDriver(), prefs, sleep=lambda _: None, page_load_delay=(0, 0),
        assistant=ScriptedAssistant({"2000001": 8, "2000002": 3}), resume_text="resume",
        min_score=6, recruiter_store=RecruiterStore(db),
    )
    jobs = crawler.crawl()
    assert [j.job_id for j in jobs] == ["2000001"]
    assert jobs[0].recruiter_link == "https://www.linkedin.com/in/jane-doe-123/"

    docs = list(db.recruiter_details.find({}, {"_id": 0}))
    assert len(docs) == 1  # one document per recruiter
    jane = docs[0]
    assert (jane["recruiter_name"], jane["linkedin_url"], jane["company"], jane["source"]) == (
        "Jane Doe", "https://www.linkedin.com/in/jane-doe-123/", "Acme", "linkedin")
    assert "email" in jane and jane["email"] is None
    assert [j["job_id"] for j in jane["linkedin_jobs"]] == ["2000001", "2000002"]
    # A second run updates instead of duplicating.
    assert RecruiterStore(db).save(crawler.recruiters) == 0
    assert db.recruiter_details.count_documents({}) == 1
    assert not list(tmp_path.iterdir())  # no CSV/JSON files

    path = save_jobs(jobs, tmp_path, scores=crawler.scores)
    assert json.loads(path.read_text())[0]["claude_score"]["score"] == 8


def test_max_jobs_caps_opened_jobs_across_queries(tmp_path):
    prefs = {"positions": ["Engineer", "Developer"], "locations": ["Germany"],
             "linkedin_search": {"max_pages": 1, "max_jobs": 1}}
    driver = HiringDriver()
    crawler = LinkedInJobCrawler(
        driver, prefs, sleep=lambda _: None, page_load_delay=(0, 0),
        assistant=ScriptedAssistant({"2000001": 2, "2000002": 2}), min_score=6,
    )
    assert crawler.crawl() == []
    opened = [u for u in driver.visited if "/jobs/view/" in u]
    assert len(opened) == 1  # a filtered job still counts toward max_jobs
    assert len([u for u in driver.visited if "search-results" in u]) == 1
