# GarminScrap

Scrape your own Garmin Connect data to JSON for AI analysis. Runs locally, and
optionally on a free daily GitHub Actions schedule that uploads to Cloudflare R2.

> **This repo is public. No personal data lives here.** Credentials, OAuth
> tokens and scraped data are all gitignored (`.env`, `tokens/`, `data/`).

## How it works

- `python-garminconnect` talks to Garmin's (unofficial) API.
- You log in **once locally** (handles MFA). That saves an OAuth token which
  auto-refreshes for ~1 year, so automated runs never need your password or MFA.
- Data is written as JSON under `data/<date>/<dataset>.json`.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env          # then fill in GARMIN_EMAIL / GARMIN_PASSWORD
```

## Usage

**1. Log in once** (prompts for your MFA code, saves the token):

```bash
python -m garminscrap.cli login
```

This also writes a `GARMIN_TOKEN_B64` blob. CI no longer needs it: the token lives in R2
(see "Token store & re-authenticating").

If Garmin asks for an emailed verification code, you can enter it by hand, or set
up **automated MFA** (see below) so login is fully hands-off.

### Automated MFA and report email (Gmail API)

If the Garmin code arrives in Gmail, the login can read it automatically:

1. In [Google Cloud Console](https://console.cloud.google.com): create a project,
   enable the **Gmail API**, configure the OAuth consent screen (External), and
   **publish it to "Production"** — otherwise the refresh token expires after 7 days.
2. Create an **OAuth client ID** of type *Desktop app*; download `client_secret.json`.
3. Mint a refresh token (opens a browser once):
   ```bash
   python scripts/gmail_auth.py client_secret.json
   ```
4. Put the printed `GMAIL_CLIENT_ID` / `GMAIL_CLIENT_SECRET` / `GMAIL_REFRESH_TOKEN`
   in `.env`. Now `login` reads the code itself — no typing.

That token can read and send mail. For GitHub mint a second one that can only send
(`--out` writes the values to a file instead of the console):

```bash
python scripts/gmail_auth.py client_secret.json --send-only --out gmail-oauth.env
```

**2. Scrape:**

```bash
python -m garminscrap.cli scrape --days 30      # last 30 days
python -m garminscrap.cli scrape --date 2026-06-16
python -m garminscrap.cli scrape --start 2026-01-01 --end 2026-06-01
python -m garminscrap.cli scrape --days 365 --full   # everything (see below)
```

Already-fetched datasets are skipped (use `--force` to overwrite), so an
interrupted run resumes cleanly.

`--full` adds, on top of the 17 core daily datasets: per-day fitness age /
weigh-ins / hydration; whole-window performance metrics (race predictions,
endurance & hill scores, lactate threshold, running tolerance, cycling FTP,
personal records) under `data/period/`; and per-activity detail (splits, HR/power
zones, weather, gear) under `data/activities/detail/<id>/`.

**3. Analyze** — either feed a day's `data/<date>/*.json` plus
[`analysis/INSTRUCTIONS.md`](analysis/INSTRUCTIONS.md) to Claude yourself (free),
or generate a report automatically (needs `ANTHROPIC_API_KEY` in `.env`):

```bash
python -m garminscrap.cli analyze --start 2026-06-10 --end 2026-06-16
```

## AI health report (Gemini + email)

`report` aggregates a window into a compact digest, sends it to Google **Gemini**
(free tier) with a medical-advisor prompt (observations & trends only — no diagnoses),
and emails the result through the Gmail API:

```bash
python -m garminscrap.cli report --days 7                 # read local, email
python -m garminscrap.cli report --days 7 --source r2 --no-email   # from R2, print/save only
```

The email ends with a **Week at a glance** table built in code (exact numbers, not AI):
one row per day — sleep, HRV, resting HR, stress, Body Battery on waking / lowest / end of
day, readiness, steps, activities — plus per-day averages vs. the previous week and the Δ.
Gemini gets the same week-over-week averages, so the written report can call out changes.
The default window is the last 7 *complete* days (ending yesterday).

Setup: a free **Gemini API key** from [Google AI Studio](https://aistudio.google.com),
and the **Gmail API** OAuth values from "Automated MFA" above (the read + send token
locally, the `--send-only` one in GitHub). Put `GEMINI_API_KEY`,
`GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET`, `GMAIL_REFRESH_TOKEN`, `GMAIL_ADDRESS`,
`REPORT_TO` in `.env`. Gmail no longer accepts app-password SMTP logins (it just closes
the connection), so `GMAIL_APP_PASSWORD` is only a fallback when the OAuth values are blank.
Note: Gemini's *free* tier may use your data to improve their models — a privacy
tradeoff to weigh for health data.

## Automated runs (GitHub Actions → Cloudflare R2)

One workflow, [`.github/workflows/weekly.yml`](.github/workflows/weekly.yml), runs
**Mondays 03:17 UTC**: the `scrape` job pulls the last ~10 days into R2, then the `report`
job (only if the scrape succeeded) emails the weekly report. Manual runs: *Run workflow*
with blank inputs = full weekly run; a `date` = scrape that one day only, no email; an
`end` = resend the report for the week ending that day, without scraping. If just
the report fails (e.g. Gemini overloaded), use *Re-run failed jobs* — the scrape isn't repeated.

**When a job fails** it emails you a notice (subject `GarminScrap FAILED (...)`) with what
failed, the likely cause, what to do about it, the error line, the end of the log and a
link to the run; the same text is on the run's summary page. Secret values are cut out of
it. If the mail setup itself is what broke, only the run page and GitHub's own
"Run failed" mail are left.

GitHub's free scheduler can start runs hours late and occasionally skips one, so the email
may arrive later than 03:17. Add these repo **Secrets**:

| Secret | From |
| --- | --- |
| `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET` | Cloudflare R2 |
| `GEMINI_API_KEY`, `GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET`, `GMAIL_REFRESH_TOKEN`, `GMAIL_ADDRESS`, `REPORT_TO` | report (see above) |

### Token store & re-authenticating

CI reads the Garmin token from R2 (`_auth/token.json`, set via `GARMIN_TOKEN_R2_KEY`) and
writes the refreshed token back every run, so its ~2-week sliding-window refresh token stays
alive as long as the job runs at least that often. If it ever lapses (401 in the logs),
re-seed it:

```bash
python -m garminscrap.cli login          # mint a fresh token locally (handles MFA)
python -m garminscrap.cli push-token      # upload it to the R2 token store
```

## Tests

Unit tests mock the Garmin API and Claude, so they run offline with no credentials:

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

## Notes

- Unofficial API; Garmin may change it. Be gentle (the scraper already paces requests).
- Personal use on your own account only.
