"""Tell the owner, in plain words, why a pipeline job failed.

Run from CI in an `if: failure()` step with the job's captured log. It mails a
diagnosis (what failed, the likely cause, what to do, the error line, the end of
the log, a link to the run) and writes the same to the run's summary page. It
never raises: the job has already failed and this must not hide why.
"""
import html
import logging
import os
import re
from pathlib import Path

from . import config

log = logging.getLogger(__name__)

TAIL_LINES = 40

# Values of these variables are cut out of everything sent or published: the
# repo and its run pages are public, and a library error can quote a URL or key.
SECRET_ENV = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET",
              "GEMINI_API_KEY", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "GMAIL_CLIENT_ID",
              "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN", "REPORT_TO", "GARMIN_EMAIL",
              "GARMIN_PASSWORD")

NO_DATA = "There is no Garmin data for that window"

# (pattern in the log, short cause, what to do, jobs it applies to or None for
# both). First match wins, so the more specific causes come first. Bare HTTP
# codes are tied to a job: a 429 means Garmin in the download and Gemini in the
# report.
CAUSES = [
    (r"SMTPServerDisconnected|SMTPAuthenticationError",
     "Gmail refused the SMTP login",
     "Gmail no longer accepts app-password logins. Set the GMAIL_CLIENT_ID, "
     "GMAIL_CLIENT_SECRET and GMAIL_REFRESH_TOKEN secrets so the report goes through "
     "the Gmail API (README, \"Automated MFA and report email\").", None),
    (r"invalid_grant|cannot send mail|RefreshError|invalid_scope",
     "The Gmail token no longer works",
     "Google cancelled or narrowed the token (this happens after a Google password "
     "change, or when the app's access is removed). Run "
     "`python scripts/gmail_auth.py client_secret.json --send-only` and put the new "
     "value in the GMAIL_REFRESH_TOKEN secret.", None),
    (r"No Garmin token in R2|GarminConnectAuthenticationError",
     "Garmin did not accept the saved login",
     "The Garmin token lapsed (it survives about two weeks without a run). Locally run "
     "`python -m garminscrap.cli login`, then `python -m garminscrap.cli push-token`.",
     None),
    (r"\b401\b|Unauthorized",
     "Garmin did not accept the saved login",
     "The Garmin token lapsed (it survives about two weeks without a run). Locally run "
     "`python -m garminscrap.cli login`, then `python -m garminscrap.cli push-token`.",
     ("scrape",)),
    (r"GarminConnectTooManyRequestsError",
     "Garmin is rate-limiting the download",
     "Nothing to fix. Wait an hour, then use \"Re-run failed jobs\" on the run.", None),
    (r"Too Many Requests|\b429\b",
     "Garmin is rate-limiting the download",
     "Nothing to fix. Wait an hour, then use \"Re-run failed jobs\" on the run.",
     ("scrape",)),
    (r"RESOURCE_EXHAUSTED|quota|Too Many Requests|\b429\b",
     "The Gemini free quota is used up",
     "Wait for the quota to reset (daily), then use \"Re-run failed jobs\".", ("report",)),
    (r"GEMINI_API_KEY not set|API key not valid|API_KEY_INVALID|PERMISSION_DENIED",
     "Gemini rejected the API key",
     "Create a new key in Google AI Studio and put it in the GEMINI_API_KEY secret.",
     ("report",)),
    (r"Gemini returned no report text",
     "Gemini answered with an empty report",
     "Usually a one-off. Use \"Re-run failed jobs\"; if it repeats, the prompt was "
     "blocked: see the finish_reason in the error line.", None),
    (r"ServerError|\b503\b|UNAVAILABLE|overloaded",
     "Gemini stayed overloaded through every retry",
     "Nothing to fix. Use \"Re-run failed jobs\" later; the Garmin data is already saved.",
     ("report",)),
    (r"\b50[0234]\b|Server Error|Bad Gateway|Service Unavailable",
     "Garmin's servers answered with an error",
     "Nothing to fix on your side. Use \"Re-run failed jobs\" later.", ("scrape",)),
    (r"No data found for",
     NO_DATA,
     "The download for those days is missing. Run the workflow with a `date` to fetch "
     "a day, or check that the window dates are right.", None),
    (r"NoSuchBucket|InvalidAccessKeyId|SignatureDoesNotMatch|EndpointConnectionError|"
     r"botocore\.exceptions",
     "Cloudflare R2 storage could not be reached or refused the keys",
     "Check the R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY and R2_BUCKET "
     "secrets, and that the API token still exists in Cloudflare.", None),
    (r"ModuleNotFoundError|No matching distribution|Could not find a version",
     "A Python package failed to install or import",
     "A dependency release broke the install. Check requirements.txt against the "
     "error line.", None),
]
UNKNOWN = ("Not a failure this script recognises",
           "Read the error line and the end of the log below, or open the run.")


def scrub(text):
    """Cut secret values out of log text before it is mailed or published."""
    for name in SECRET_ENV:
        value = os.environ.get(name)
        if value and len(value) >= 6:
            text = text.replace(value, "***")
    return text


def diagnose(log_text, job):
    for pattern, cause, fix, jobs in CAUSES:
        if (jobs is None or job in jobs) and re.search(pattern, log_text):
            return cause, fix
    return UNKNOWN


def error_line(log_text):
    """The line that names the failure: the last exception line, else the last line."""
    lines = [ln.rstrip() for ln in log_text.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if re.match(r"^[\w.]*(Error|Exception|Exit|Disconnected|Interrupt)\b.*:", ln) \
                or ln.startswith("Error:"):
            return ln
    return lines[-1] if lines else ""


def _run_url():
    env = os.environ
    if not env.get("GITHUB_RUN_ID"):
        return ""
    return (f"{env.get('GITHUB_SERVER_URL', 'https://github.com')}/"
            f"{env.get('GITHUB_REPOSITORY', '')}/actions/runs/{env['GITHUB_RUN_ID']}")


def build(job, log_text, window=""):
    """Return (subject, plain text, html) for the failure notice."""
    if log_text.strip():
        cause, fix = diagnose(log_text, job)
        err = scrub(error_line(log_text))
    else:
        cause = "The job failed before its main step produced any output"
        fix = "Most likely the checkout or the package install. Open the run to see which step."
        err = ""
    tail = scrub("\n".join(log_text.splitlines()[-TAIL_LINES:]))
    url = _run_url()
    end = window.split(" to ")[-1].strip() if window else ""

    if job == "report":
        what = "The weekly report was NOT emailed."
        saved = ("No Garmin data is saved for the window, so there was nothing to report on. "
                 if cause == NO_DATA else
                 "The Garmin data for the window is saved; only the email is missing. ")
        state = (saved + "To send it once the cause is fixed: Actions > Weekly Garmin pipeline > "
                 f"Run workflow, with end = {end or 'the last day of the window'}.")
    else:
        what = "The Garmin download failed, so no report was built or emailed."
        state = ("Days already downloaded are kept and skipped next time. Once the cause "
                 "is fixed, use \"Re-run failed jobs\" on the run, or wait for Monday.")

    facts = [("What happened", what), ("Window", window or "not known"),
             ("Likely cause", cause), ("What to do", fix), ("Error line", err or "none"),
             ("State", state), ("Run", url or "not run in GitHub Actions"),
             ("Trigger", os.environ.get("GITHUB_EVENT_NAME", "local")),
             ("Commit", os.environ.get("GITHUB_SHA", "")[:7] or "unknown")]

    subject = f"GarminScrap FAILED ({job}): {cause}"
    text = "\n\n".join(f"{k}:\n{v}" for k, v in facts)
    text += f"\n\nLast {TAIL_LINES} lines of the log:\n{tail or '(no output)'}\n"
    rows = "".join(
        f'<tr><td style="padding:4px 12px 4px 0;vertical-align:top;white-space:nowrap">'
        f"<b>{html.escape(k)}</b></td><td style=\"padding:4px 0\">{html.escape(v)}</td></tr>"
        for k, v in facts)
    body_html = (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.5;'
        f'max-width:900px"><table style="border-collapse:collapse">{rows}</table>'
        f"<p><b>Last {TAIL_LINES} lines of the log</b></p>"
        '<pre style="background:#f6f6f6;padding:8px;font-size:12px;white-space:pre-wrap">'
        f"{html.escape(tail) or '(no output)'}</pre></div>")
    return subject, text, body_html


def _publish(subject, text):
    """Put the diagnosis on the run page: an error annotation and the job summary."""
    cause_fix = text.split("\n\nError line:")[0]
    print("::error title=" + subject.replace("\n", " ") + "::"
          + cause_fix.replace("%", "%25").replace("\r", "").replace("\n", "%0A"))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"## {subject}\n\n```\n{text}\n```\n")


def run(job, log_path=None, window=""):
    """Mail and publish why `job` failed. Returns True when the mail was sent."""
    try:
        log_text = Path(log_path).read_text(encoding="utf-8", errors="replace") \
            if log_path and Path(log_path).is_file() else ""
        subject, text, body_html = build(job, log_text, window)
    except Exception as exc:  # never let the notice itself break the step
        log.error("could not build the failure notice: %s", exc)
        return False
    _publish(subject, text)
    to = config.REPORT_TO or config.GMAIL_ADDRESS
    if not to:
        log.error("failure notice not emailed: no REPORT_TO / GMAIL_ADDRESS")
        return False
    try:
        from . import report
        report._send_email(subject, text, to, html=body_html)
    except BaseException as exc:  # SystemExit too: a dead mail setup is a likely cause
        log.error("failure notice could not be emailed (%s: %s); it is on the run page",
                  type(exc).__name__, scrub(str(exc)))
        return False
    log.info("failure notice emailed")
    return True
