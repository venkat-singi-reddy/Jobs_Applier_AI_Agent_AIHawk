"""
Find the external ("Apply on company website") link of a LinkedIn job.

LinkedIn rarely puts the employer URL in a plain ``href``. In order:

1. the job's JSON in the page source (``"companyApplyUrl": "..."``),
2. an anchor around the Apply button (often a ``/redir/redirect?url=`` wrapper),
3. clicking the Apply button and reading the URL of the tab it opens
   (done by the crawler, see ``LinkedInJobCrawler._click_external_apply``).
"""

from __future__ import annotations

import html as html_lib
import json
import re
from typing import Iterable, Optional
from urllib.parse import parse_qs, urlsplit

_APPLY_URL_PATTERNS = (
    re.compile(r'"companyApplyUrl"\s*:\s*("(?:[^"\\]|\\.)*")'),
    re.compile(r'&quot;companyApplyUrl&quot;\s*:\s*&quot;(.*?)&quot;'),
)
_REDIRECT_PATHS = ("/redir/redirect", "/safety/go", "/redirect")

# Returns [{tag, href, text, aria}] for Apply buttons/links in the job's top card.
APPLY_BUTTON_SCRIPT = """
const re = /^(apply|apply now|apply on company website)$/i;
return Array.from(document.querySelectorAll('a, button'))
  .filter(el => {
    const text = (el.innerText || '').trim();
    const aria = el.getAttribute('aria-label') || '';
    return re.test(text) || /apply .*on (the )?company website/i.test(aria);
  })
  .filter(el => !/easy apply/i.test((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || '')))
  .slice(0, 5)
  .map(el => ({tag: el.tagName.toLowerCase(), href: el.href || '', text: (el.innerText || '').trim(),
               aria: el.getAttribute('aria-label') || ''}));
"""

# Same labels as APPLY_BUTTON_SCRIPT, for clicking: "Apply", "Apply now",
# "Apply on company website" or an aria-label naming the company website,
# never "Easy Apply".
_LOWER = "translate(%s, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')"
EXTERNAL_APPLY_BUTTON_XPATH = (
    "//button[(" + " or ".join(f"{_LOWER % 'normalize-space(.)'}='{label}'"
                               for label in ("apply", "apply now", "apply on company website"))
    + " or contains(" + _LOWER % "@aria-label" + ", 'company website'))"
    + " and not(contains(" + _LOWER % "concat(normalize-space(.), ' ', @aria-label)" + ", 'easy apply'))]"
)


def unwrap_redirect(url: str) -> str:
    """``https://www.linkedin.com/redir/redirect?url=https%3A%2F%2Fjobs.acme.com`` -> employer URL."""
    if not url:
        return ""
    parts = urlsplit(url)
    if "linkedin.com" in parts.netloc and parts.path.startswith(_REDIRECT_PATHS):
        target = (parse_qs(parts.query).get("url") or [""])[0]
        return target or ""
    return url


def is_external(url: str) -> bool:
    netloc = urlsplit(url or "").netloc.lower()
    return bool(netloc) and not netloc.endswith("linkedin.com")


def extract_company_apply_url(page_source: str) -> str:
    """Read ``companyApplyUrl`` from the job JSON embedded in the page."""
    for pattern in _APPLY_URL_PATTERNS:
        match = pattern.search(page_source or "")
        if not match:
            continue
        raw = match.group(1)
        try:
            url = json.loads(raw) if raw.startswith('"') else html_lib.unescape(raw).replace("\\/", "/")
        except ValueError:
            continue
        url = unwrap_redirect(html_lib.unescape(url))
        if is_external(url):
            return url
    return ""


def pick_apply_href(candidates: Iterable[dict]) -> str:
    """The first Apply anchor whose (unwrapped) href leaves LinkedIn."""
    for cand in candidates or []:
        if not isinstance(cand, dict):
            continue
        url = unwrap_redirect(cand.get("href", ""))
        if is_external(url):
            return url
    return ""


def has_apply_button(candidates: Optional[Iterable[dict]]) -> bool:
    return any(isinstance(c, dict) and c.get("tag") == "button" for c in candidates or [])
