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
| 1. Recruiter capture | Reads the "Meet the hiring team" card on every job page (name, headline, profile URL, company, job) into `recruiters.csv` / `recruiters.json`, de-duplicated across runs. No extra page loads. | **This PR** |
| 1. Run log | `jobs_log.csv`: every job looked at, kept or skipped, why, Claude's score, recruiter names. | **This PR** |
| 2. Easy Apply + unknown questions | Fill the Easy Apply modal. Known fields come from the resume; for unknown questions Claude gets the question, its type (text / number / select / radio / checkbox) and the allowed options, and must answer from the resume only. Answers are cached in `answers.json` so the same question is never asked twice; low-confidence answers (salary, legal/visa, "years of X" not in the resume) pause for you or skip the job. | Next |
| 3. Tailored documents | For jobs scored 8+, generate a tailored resume / cover letter with the existing builder before applying. | Later |
| 4. Recruiter follow-up | Draft (not send) a short note to the captured recruiter for each application, for you to review. | Later |

## Using it (step 1)

1. `pip install -r requirements.txt` (adds the `anthropic` SDK).
2. Give the bot a key, never in git: `export ANTHROPIC_API_KEY=...` (or `ant auth login`,
   or an `anthropic_api_key:` line in your local, uncommitted `data_folder/secrets.yaml`).
3. In `work_preferences.yaml` set `linkedin_search.claude.enabled: true` and pick `min_score`.
4. Run `python main.py` → "Crawl LinkedIn Jobs". Outputs land in
   `data_folder/output/job_applications/`: `crawled_jobs.json`, `jobs_log.csv`, `recruiters.csv`, `recruiters.json`.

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
