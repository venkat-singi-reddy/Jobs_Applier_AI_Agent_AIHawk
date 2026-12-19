# Claude-assisted LinkedIn crawling: plan

Goal: apply to more *relevant* jobs and keep a record of the recruiters behind them.
The crawler (Selenium, your own signed-in browser) does the clicking; Claude makes
the judgment calls through the Anthropic API. Claude Code is the tool you use to
build and run this; the bot itself calls the Claude API directly so it can run
unattended.

## Where Claude helps

| Step | What Claude does | Status |
|---|---|---|
| 1. Score & filter | Reads each job description next to `plain_text_resume.yaml` and your preferences, returns a 0-10 score, apply/maybe/skip, reasons, missing must-haves and dealbreakers (structured JSON). Jobs under `min_score` are skipped. | **This PR** |
| 1. Recruiter capture | Reads the "Meet the hiring team" card on every job page (name, headline, profile URL, company, job, apply link) and upserts it into the MongoDB `recruiter_details` collection with `source: "linkedin"`. The collection's metadata is read once at start so existing field names (e.g. `profileUrl`) are reused. No CSV/JSON files. | **This PR** |
| 1. External apply links | Reads the employer URL from the job's page data, else the Apply link, else clicks Apply and reads the tab it opens (closing it again). Stored on the job and the recruiter document. | **This PR** |
| 1. Directions on ambiguity | When a job page can't be parsed (no title/company/apply method) Claude reads it; when LinkedIn shows an unexpected dialog on the way to an external apply page, Claude picks the button (or gives up). `ask_direction()` is reused by Easy Apply. | **This PR** |
| MCP metadata server | `python -m src.mcp_server.mongo_metadata` (registered in `.mcp.json`): read-only tools `list_collections`, `collection_metadata` (cached after first read), `recent_recruiters`, so Claude Code can see the database. | **This PR** |
| 2. Easy Apply + unknown questions | Fill the Easy Apply modal. Known fields come from the resume; for unknown questions Claude gets the question, its type (text / number / select / radio / checkbox) and the allowed options, and must answer from the resume only. Answers are cached in `answers.json` so the same question is never asked twice; low-confidence answers (salary, legal/visa, "years of X" not in the resume) pause for you or skip the job. | Next |
| 3. Tailored documents | For jobs scored 8+, generate a tailored resume / cover letter with the existing builder before applying. | Later |
| 4. Recruiter follow-up | Draft (not send) a short note to the captured recruiter for each application, for you to review. | Later |

## Using it (step 1)

1. `pip install -r requirements.txt` (adds the `anthropic` SDK).
2. Give the bot a key, never in git: `export ANTHROPIC_API_KEY=...` (or `ant auth login`,
   or an `anthropic_api_key:` line in your local, uncommitted `data_folder/secrets.yaml`).
3. In `work_preferences.yaml` set `linkedin_search.claude.enabled: true` and pick `min_score`.
4. `export MONGODB_URI=...` and `export MONGODB_DB=...` (collection defaults to
   `recruiter_details`, override with `MONGODB_RECRUITERS_COLLECTION`).
5. Run `python main.py` → "Crawl LinkedIn Jobs". Recruiters go to MongoDB; kept jobs
   are still written to `data_folder/output/job_applications/crawled_jobs.json`.
6. External-apply jobs only show up with `easy_apply_only: false` (that flag adds
   LinkedIn's Easy Apply filter to the search itself).

Cost: the resume sits in a cached system prompt, so each job costs roughly the
job description plus a short JSON answer. Set `model: claude-haiku-5-5` for a
much cheaper screen, or keep `claude-opus-5-5` for the best judgment.

## Risks to keep in mind

- **LinkedIn's User Agreement prohibits scraping and automated activity** (bots,
  crawlers, auto-apply). Accounts doing it can be restricted or banned. Use your
  own account at human pace, keep `max_jobs` small, and expect to stop if LinkedIn
  shows a checkpoint.
- Pacing stays conservative: 2.5-5 s random pause per page, one tab, no parallel
  requests, `max_jobs` default 100 per run. Easy Apply (step 2) will add a daily
  application cap and longer pauses between submissions.
- Recruiter data is personal data. Keep the CSV/JSON private and local, use it only
  for your own job search, and don't bulk-message people.
- The hiring-team card's layout was not verified on a live account in this change;
  the parser falls back to text only if the profile links aren't found, and logs
  nothing when the card is absent.

## Self-reported issues for AI fixing (`app_prompts`)

Every exception, logged error and crawling ambiguity is written to the MongoDB
collection `app_prompts` (override with `MONGODB_PROMPTS_COLLECTION`), so an AI
coding tool can pick issues up and fix them.

| Field | Meaning |
|---|---|
| `_id` | fingerprint of the issue (same issue on different jobs = same record) |
| `type` | `exception`, `error` or `ambiguity` |
| `severity` | `low`, `medium`, `high`, `critical` |
| `component` | module / function where it happened |
| `message`, `exception_type`, `stack_trace`, `expected` | what went wrong and what should have happened |
| `context` | job id/URL, page URL, search URL, page-text or dialog snippet (≤ 4,000 chars) |
| `config_snapshot`, `environment` | config in effect (secret-looking keys removed), git commit, Python, OS |
| `prompt` | ready-to-use instructions for an AI tool to fix it |
| `occurrences`, `created_at`, `last_seen`, `reopened_count` | how often and when |
| `issue_addressed` | `false` until fixed; set back to `false` if it happens again |
| `addressed_at`, `addressed_by`, `resolution_notes` | filled in when it's fixed |

Captured automatically: any `logger.error` / `logger.exception` in the app and
uncaught exceptions, plus crawler-specific events (unreadable job pages,
pages the parsers couldn't read so Claude had to, unknown apply method, empty
first results page, unexpected dialogs, Claude refusals / invalid answers /
low-confidence directions, MongoDB write failures). API keys, tokens,
passwords and credentials in URIs are redacted. Reporting never stops the
crawl; without MongoDB, issues are only logged.

In Claude Code, the `jobs-mongo` MCP server offers `list_open_prompts`,
`get_app_prompt` and `mark_prompt_addressed`, e.g. "fix the open app_prompts".
