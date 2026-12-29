import pytest

from garminscrap import config, notify, report

SMTP_LOG = """INFO Gemini tokens: thinking=2808, report=1222, cap=32768
Traceback (most recent call last):
  File "/home/runner/work/GarminScrap/GarminScrap/garminscrap/report.py", line 182, in _send_email
    s.login(config.GMAIL_ADDRESS, config.GMAIL_APP_PASSWORD)
smtplib.SMTPServerDisconnected: Connection unexpectedly closed
"""


@pytest.fixture(autouse=True)
def no_github(monkeypatch):
    for name in ("GITHUB_RUN_ID", "GITHUB_STEP_SUMMARY", "GITHUB_SHA", "GITHUB_EVENT_NAME"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("job, line, cause", [
    ("report", "smtplib.SMTPServerDisconnected: Connection unexpectedly closed", "SMTP login"),
    ("report", "google.auth.exceptions.RefreshError: ('invalid_grant: Token has been expired')",
     "Gmail token"),
    ("report", "The Gmail refresh token cannot send mail. Re-run", "Gmail token"),
    ("scrape", "No Garmin token in R2 at '_auth/token.json'.", "Garmin did not accept"),
    ("scrape", "requests.exceptions.HTTPError: 401 Client Error: Unauthorized",
     "Garmin did not accept"),
    ("scrape", "garminconnect.GarminConnectTooManyRequestsError: Too Many Requests",
     "rate-limiting"),
    ("scrape", "HTTPError: 429 Client Error", "rate-limiting"),
    ("scrape", "HTTPError: 503 Server Error: Service Unavailable", "Garmin's servers"),
    ("report", "google.genai.errors.ClientError: 429 RESOURCE_EXHAUSTED.", "Gemini free quota"),
    ("report", "GEMINI_API_KEY not set.", "API key"),
    ("report", "RuntimeError: Gemini returned no report text (finish_reason=SAFETY)",
     "empty report"),
    ("report", "google.genai.errors.ServerError: 503 UNAVAILABLE. The model is overloaded.",
     "Gemini stayed overloaded"),
    ("report", "No data found for 2026-12-21..2026-12-27 (source=r2).", "no Garmin data"),
    ("scrape", "botocore.exceptions.ClientError: An error occurred (InvalidAccessKeyId)", "R2"),
    ("report", "ModuleNotFoundError: No module named 'markdown'", "package"),
])
def test_diagnose_names_the_cause(job, line, cause):
    assert cause in notify.diagnose(f"INFO starting\n{line}\n", job)[0]


def test_diagnose_unknown_failure_says_so():
    assert notify.diagnose("ValueError: something new\n", "report") == notify.UNKNOWN


def test_same_http_code_means_a_different_service_per_job():
    line = "HTTPError: 429 Too Many Requests"
    assert "Garmin" in notify.diagnose(line, "scrape")[0]
    assert "Gemini" in notify.diagnose(line, "report")[0]


def test_error_line_is_the_exception_not_the_traceback():
    assert notify.error_line(SMTP_LOG) == \
        "smtplib.SMTPServerDisconnected: Connection unexpectedly closed"
    assert notify.error_line("INFO a\nNo data found for x (source=r2).\n") == \
        "No data found for x (source=r2)."
    assert notify.error_line("") == ""


def test_build_report_failure_says_what_and_how_to_resend(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setenv("GITHUB_REPOSITORY", "me/GarminScrap")
    monkeypatch.setenv("GITHUB_SHA", "8401cf9abcdef")
    subject, text, html = notify.build("report", SMTP_LOG, "2026-12-21 to 2026-12-27")
    assert subject == "GarminScrap FAILED (report): Gmail refused the SMTP login"
    assert "The weekly report was NOT emailed." in text
    assert "2026-12-21 to 2026-12-27" in text
    assert "end = 2026-12-27" in text  # how to resend that exact week
    assert "smtplib.SMTPServerDisconnected: Connection unexpectedly closed" in text
    assert "https://github.com/me/GarminScrap/actions/runs/42" in text
    assert "8401cf9" in text and "8401cf9a" not in text
    assert "line 182, in _send_email" in text  # the log tail is included
    assert "<table" in html and "SMTPServerDisconnected" in html


def test_build_does_not_claim_missing_data_is_saved():
    log = "No data found for 2020-01-01..2020-01-07 (source=r2).\n"
    _, text, _ = notify.build("report", log, "2020-01-01 to 2020-01-07")
    assert "No Garmin data is saved for the window" in text
    assert "only the email is missing" not in text
    _, text, _ = notify.build("report", SMTP_LOG, "2026-12-21 to 2026-12-27")
    assert "only the email is missing" in text


def test_build_scrape_failure_and_empty_log():
    subject, text, _ = notify.build("scrape", "", "2026-12-18 to 2026-12-27")
    assert "before its main step produced any output" in subject
    assert "no report was built or emailed" in text
    assert "(no output)" in text


def test_build_cuts_secrets_out_of_the_log_but_not_the_advice(monkeypatch):
    monkeypatch.setenv("R2_BUCKET", "garmin")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSECRETKEY123")
    log = ("botocore.exceptions.ClientError: NoSuchBucket for garmin\n"
           "url https://x/v1beta?key=AIzaSECRETKEY123\n"
           "No Garmin token in R2 at '_auth/token.json'.\n")
    _, text, html = notify.build("scrape", log, "")
    assert "AIzaSECRETKEY123" not in text and "AIzaSECRETKEY123" not in html
    assert "NoSuchBucket for ***" in text
    # the fixed instructions stay readable even though "garmin" is a secret value here
    assert "python -m garminscrap.cli login" in text


def test_html_escapes_log_text():
    _, _, html = notify.build("report", "ValueError: <script>alert(1)</script>\n", "")
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_run_emails_the_notice_and_writes_the_summary(monkeypatch, tmp_path, capsys):
    logf = tmp_path / "run.log"
    logf.write_text(SMTP_LOG, encoding="utf-8")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(config, "REPORT_TO", "me@gmail.com")
    sent = {}
    monkeypatch.setattr(report, "_send_email",
                        lambda subject, body, to, html=None: sent.update(
                            subject=subject, body=body, to=to, html=html))

    assert notify.run("report", str(logf), "2026-12-21 to 2026-12-27") is True
    assert sent["to"] == "me@gmail.com"
    assert sent["subject"].startswith("GarminScrap FAILED (report)")
    assert "What to do:" in sent["body"]
    assert "Gmail refused the SMTP login" in summary.read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert out.startswith("::error title=GarminScrap FAILED (report)")
    assert "\n" not in out.strip()  # one annotation line, newlines encoded


def test_run_survives_a_dead_mail_setup(monkeypatch, tmp_path, capsys):
    """The notice must not crash when sending is the very thing that is broken."""
    monkeypatch.setattr(config, "REPORT_TO", "me@gmail.com")

    def dead(*a, **k):
        raise SystemExit("The Gmail refresh token cannot send mail.")

    monkeypatch.setattr(report, "_send_email", dead)
    assert notify.run("report", str(tmp_path / "missing.log"), "") is False
    assert "::error title=" in capsys.readouterr().out  # still on the run page


def test_run_without_recipient_still_publishes(monkeypatch, capsys):
    monkeypatch.setattr(config, "REPORT_TO", None)
    monkeypatch.setattr(config, "GMAIL_ADDRESS", None)
    monkeypatch.setattr(report, "_send_email", lambda *a, **k: pytest.fail("sent"))
    assert notify.run("scrape", None, "") is False
    assert "::error title=" in capsys.readouterr().out


def test_cli_notify_failure_passes_arguments(monkeypatch):
    from types import SimpleNamespace

    from garminscrap import cli
    seen = {}
    monkeypatch.setattr(notify, "run",
                        lambda job, log_path=None, window="": seen.update(
                            job=job, log=log_path, window=window))
    cli.cmd_notify_failure(SimpleNamespace(job="report", log="run.log", window="a to b"))
    assert seen == {"job": "report", "log": "run.log", "window": "a to b"}
