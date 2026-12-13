from src.job import Job
from src.linkedin.job_crawler import (
    LinkedInJobCrawler,
    detect_apply_method,
    extract_description,
    extract_job_ids,
    extract_location,
    is_blacklisted,
    parse_document_title,
)


SEARCH_RESULTS_HTML = """
<div role="button" tabindex="0" componentkey="job-card-component-ref-4499563948"><span>Card</span></div>
<a href="/jobs/search-results/?currentJobId=4252026496&keywords=python">Python dev</a>
<div data-view-name="job-card"><a href="https://www.linkedin.com/jobs/view/senior-engineer-at-acme-4252026500/">x</a></div>
<code>{"entityUrn":"urn:li:fsd_jobPosting:4252026511"}</code>
<li data-occludable-job-id="4252026522"></li>
<a href="/jobs/search-results/?currentJobId=4252026496">duplicate</a>
"""


def test_extract_job_ids_from_new_and_old_markup():
    assert extract_job_ids(SEARCH_RESULTS_HTML) == [
        "4499563948", "4252026496", "4252026500", "4252026511", "4252026522",
    ]
    assert extract_job_ids("") == []


def test_parse_document_title():
    assert parse_document_title("(3) Senior Engineer | Acme Corp | LinkedIn") == ("Senior Engineer", "Acme Corp")
    assert parse_document_title("LinkedIn") == ("", "")


PAGE_TEXT = """Acme Corp
Senior Engineer
Berlin, Germany · 2 days ago · 40 applicants
Promoted by hirer · No response insights available yet
Remote
Full-time
Easy Apply
Save
About the job
We build things.
You will build more things.
Set alert for similar jobs
Similar jobs
Other role Easy Apply"""


def test_extract_description_and_apply_method():
    assert extract_description(PAGE_TEXT) == "We build things.\nYou will build more things."
    assert detect_apply_method(PAGE_TEXT) == "Easy Apply"
    external = PAGE_TEXT.replace("Easy Apply\nSave", "Apply\nSave")
    assert detect_apply_method(external) == "External"  # ignores similar-job labels
    assert extract_description("no description here") == ""
    assert extract_location(PAGE_TEXT) == "Berlin, Germany"


def test_blacklists():
    prefs = {"company_blacklist": ["Crossover"], "title_blacklist": ["intern"],
             "location_blacklist": ["Brazil"]}
    assert is_blacklisted(Job(role="Engineer", company="crossover", location="Remote"), prefs)
    assert is_blacklisted(Job(role="Software Intern", company="Acme"), prefs)
    assert is_blacklisted(Job(role="Internal tools engineer", company="Acme"), prefs) is None
    assert is_blacklisted(Job(role="Engineer", company="Acme", location="São Paulo, Brazil"), prefs)
    assert is_blacklisted(Job(role="Engineer", company="Acme", location="Berlin"), prefs) is None


class FakeDriver:
    def __init__(self, pages):
        self.pages = pages
        self.current_url = ""
        self.visited = []

    def get(self, url):
        self.current_url = url
        self.visited.append(url)

    @property
    def page_source(self):
        for key, html in self.pages.items():
            if key in self.current_url:
                return html
        return ""

    @property
    def title(self):
        job_id = self.current_url.rstrip("/").split("/")[-1]
        return f"Engineer {job_id} | Company {job_id} | LinkedIn"

    def execute_script(self, script):
        if "innerText" in script:
            return "Germany · 5 hours ago\nEasy Apply\nAbout the job\nGreat job.\nAbout the company"
        return None

    def find_elements(self, *_):
        return []


def test_crawl_with_fake_driver():
    prefs = {
        "remote": True,
        "positions": ["Engineer"],
        "locations": ["Germany"],
        "company_blacklist": ["Company 1000002"],
        "linkedin_search": {"max_pages": 3, "max_jobs": 10},
    }
    driver = FakeDriver({
        "search-results": '<div componentkey="job-card-component-ref-1000001"></div>'
                          '<div componentkey="job-card-component-ref-1000002"></div>',
    })
    crawler = LinkedInJobCrawler(driver, prefs, sleep=lambda _: None, page_load_delay=(0, 0))
    jobs = crawler.crawl()
    assert [j.job_id for j in jobs] == ["1000001"]
    job = jobs[0]
    assert job.link == "https://www.linkedin.com/jobs/view/1000001/"
    assert job.role == "Engineer 1000001" and job.company == "Company 1000001"
    assert job.apply_method == "Easy Apply" and job.description == "Great job."
    assert job.location == "Germany"
    # Second results page returned no new IDs, so crawling stopped there.
    search_pages = [u for u in driver.visited if "search-results" in u]
    assert len(search_pages) == 2 and "start=25" in search_pages[1]
