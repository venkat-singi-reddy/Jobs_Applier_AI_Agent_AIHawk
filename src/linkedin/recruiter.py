"""
Capture the recruiter / job poster shown on a LinkedIn job page.

Job pages show a "Meet the hiring team" card with the poster's name, LinkedIn
headline and a link to their profile. :data:`HIRING_TEAM_SCRIPT` collects the
profile links inside that card in the browser, and
:func:`extract_hiring_team` pairs them with the card's visible text. Both are
written without CSS class names, which LinkedIn obfuscates.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, asdict
from typing import Dict, Iterable, List, Optional
from urllib.parse import urlsplit

HIRING_TEAM_HEADINGS = ("Meet the hiring team", "People you can reach out to")
_SECTION_END_MARKERS = ("About the job", "About this job", "Job description",
                        "Show more", "About the company")
_NOISE = re.compile(
    r"^(?:·\s*)?(?:1st|2nd|3rd\+?|\d+(?:st|nd|rd|th)|Verified|Job poster|Message|Follow|"
    r"Connect|Show all|See more|More|Premium|Hiring|·|•)$",
    re.IGNORECASE,
)

# Returns [{href, text}] for profile links inside the hiring-team card.
HIRING_TEAM_SCRIPT = """
const headings = %s;
const all = Array.from(document.querySelectorAll('section, div, aside'));
let box = null;
for (const el of all) {
  const t = (el.innerText || '').trim();
  if (headings.some(h => t.startsWith(h)) && el.querySelector('a[href*="/in/"]')) {
    if (!box || box.contains(el)) box = el;   // keep the innermost match
  }
}
if (!box) return [];
return Array.from(box.querySelectorAll('a[href*="/in/"]'))
  .map(a => ({href: a.href, text: (a.innerText || a.getAttribute('aria-label') || '').trim()}));
""" % (list(HIRING_TEAM_HEADINGS),)


@dataclass
class RecruiterInfo:
    name: str
    title: str = ""
    profile_url: str = ""
    email: str = ""          # LinkedIn rarely shows one; stored as null when empty
    company: str = ""
    role: str = ""           # the job they posted
    job_id: str = ""
    job_url: str = ""
    is_job_poster: bool = False
    location: str = ""
    apply_method: str = ""
    external_apply_url: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def normalize_profile_url(href: str) -> str:
    """``https://www.linkedin.com/in/jane-doe-123/?miniProfile=...`` -> canonical URL."""
    if not href:
        return ""
    parts = urlsplit(href)
    match = re.search(r"/in/([^/?#]+)", parts.path)
    if not match:
        return ""
    return f"https://www.linkedin.com/in/{match.group(1)}/"


def _hiring_team_lines(page_text: str) -> List[str]:
    text = page_text or ""
    start = -1
    for heading in HIRING_TEAM_HEADINGS:
        start = text.find(heading)
        if start != -1:
            start += len(heading)
            break
    if start == -1:
        return []
    body = text[start:]
    end = len(body)
    for marker in _SECTION_END_MARKERS:
        idx = body.find(marker)
        if idx != -1:
            end = min(end, idx)
    return [line.strip() for line in body[:end].splitlines() if line.strip()]


def _clean_name(text: str) -> str:
    first = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    # aria-labels look like "View Jane Doe's profile" / "Jane Doe, 3rd degree"
    first = re.sub(r"^View\s+(.+?)[’']s\s+(?:verified\s+)?profile.*$", r"\1", first, flags=re.I)
    first = re.sub(r"\s*[,·•].*$", "", first)
    return first.strip()


def extract_hiring_team(page_text: str, profile_links: Optional[Iterable[Dict]] = None) -> List[RecruiterInfo]:
    """Return the people in the job page's hiring-team card.

    ``profile_links`` is what :data:`HIRING_TEAM_SCRIPT` returns. Without links
    the names and titles are still read from the text.
    """
    lines = _hiring_team_lines(page_text)
    links: Dict[str, str] = {}
    for link in profile_links or []:
        name = _clean_name(link.get("text", ""))
        url = normalize_profile_url(link.get("href", ""))
        if url and name and name not in links:
            links[name] = url
    if not lines and not links:
        return []

    people: List[RecruiterInfo] = []
    current: Optional[RecruiterInfo] = None
    for line in lines:
        if _NOISE.match(line):
            if current and line.lower() == "job poster":
                current.is_job_poster = True
            continue
        name = _clean_name(line)
        starts_person = name in links if links else (current is None or bool(current.title))
        if starts_person:
            current = RecruiterInfo(name=name, profile_url=links.get(name, ""))
            people.append(current)
        elif current and not current.title:
            current.title = line
    # Profile links whose name never appeared in the text (layout changes).
    known = {p.name for p in people}
    for name, url in links.items():
        if name not in known:
            people.append(RecruiterInfo(name=name, profile_url=url))
    return people
