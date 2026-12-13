# LinkedIn job search

LinkedIn retired its classic job search page (`/jobs/search/`) in late 2026.
Old links now redirect to the AI-powered search page at
`/jobs/search-results/`, and that redirect drops `location`, `sortBy` and some
filters. This module builds URLs for the new page and crawls its results.

Code: [`src/linkedin/search_url.py`](../src/linkedin/search_url.py) (URL builder) and
[`src/linkedin/job_crawler.py`](../src/linkedin/job_crawler.py) (Selenium crawler).

## Run it

`python main.py` now offers two more actions:

* **Show LinkedIn Job Search URLs** prints one URL per position × location in
  `data_folder/work_preferences.yaml`. Paste one into a browser to check it.
* **Crawl LinkedIn Jobs** opens Chrome, waits for you to sign in to LinkedIn,
  runs every search page by page, opens each job at `/jobs/view/<id>/`, applies
  the blacklists and saves the jobs to
  `data_folder/output/job_applications/crawled_jobs.json`.

Set `linkedin_search.chrome_profile_dir` (for example `data_folder/chrome_profile`)
to stay signed in between runs.

## Filters

| `work_preferences.yaml` | URL parameter | Notes on the new page |
| --- | --- | --- |
| `positions` | `keywords` | kept |
| `locations` | `location`, written into `keywords` | `location` is dropped by LinkedIn, the words keep it |
| `linkedin_search.geo_ids` | `geoId` | optional LinkedIn place ID per location |
| `distance` | `distance` (miles) | |
| `remote` / `hybrid` / `onsite` | `f_WT` = 2 / 3 / 1, written into `keywords` | only Remote has a filter on the new page |
| `experience_level` | `f_E` = 1–6, written into `keywords` | |
| `job_types` | `f_JT` = F, P, C, T, I, V, O, written into `keywords` | |
| `date` (`past_hour`, `24_hours`, `week`, `month`) | `f_TPR=r<seconds>` | kept |
| `linkedin_search.posted_within_hours` | `f_TPR=r<hours*3600>` | any window, overrides `date` |
| `linkedin_search.easy_apply_only` | `f_AL=true` | kept |
| `linkedin_search.under_10_applicants` | `f_EA=true` | |
| `linkedin_search.in_your_network` | `f_JIYN=true` | |
| `linkedin_search.companies` | `f_C=<id>,<id>` | numeric LinkedIn company IDs |
| `linkedin_search.sort_by` | `sortBy=DD` / `R` | classic page only for now |
| pagination | `start=25, 50, ...` | checked on the new page |

Example for "remote software engineer in Germany, past 24 hours, Easy Apply":

```
https://www.linkedin.com/jobs/search-results/?keywords=remote%20software%20engineer,%20in%20Germany,%20posted%20in%20the%20past%2024%20hours&location=Germany&f_TPR=r86400&f_WT=2&f_AL=true&origin=JOB_SEARCH_PAGE_JOB_FILTER
```

Because the AI search reads natural language, the location, workplace type,
experience level, job type and date are also written into `keywords`. Turn this
off with `linkedin_search.natural_language_keywords: false`. To go back to the
old page (for accounts LinkedIn has not migrated yet), set
`linkedin_search.url_format: classic`.

## How the crawler finds jobs

The new result page no longer uses the classic job card classes
(`li[data-occludable-job-id]`, `[data-job-id]`). Each result card is now a
`div[role=button]` with `componentkey="job-card-component-ref-<job id>"`. The
crawler collects job IDs from that key and, as fallbacks, from `currentJobId=`
links, `/jobs/view/<id>` links, job posting URNs and the old data attributes.
Job details come from the visible text of `/jobs/view/<id>/`: the title and
company from the page title, the location from the top card line
(`Germany · 5 hours ago · 6 applicants`) and the description from the text
after "About the job".

Automated use of LinkedIn is against its User Agreement and can get an account
restricted. Keep `max_pages` and `max_jobs` low.
