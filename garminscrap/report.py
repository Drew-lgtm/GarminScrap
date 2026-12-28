"""Generate an MD-style wellness report from a data window and email it.

Uses Google Gemini (free tier) for the analysis and the Gmail API to send. The
report is descriptive only — no diagnoses, prescriptions, or treatment.
"""
import logging
import time
from pathlib import Path

from . import aggregate, config, gmail_mfa
from .storage import get_reader

log = logging.getLogger(__name__)

# Backoff (seconds) for Gemini "high demand" 503s — these are transient on
# Google's side; the SDK's own built-in retries give up too quickly for that.
_RETRY_DELAYS = [30, 90, 180]

# Pause (seconds) between full passes over the model chain. If every model is
# overloaded, wait this long and try the whole chain again; one entry per extra pass.
_ROUND_PAUSES = [300, 600]

# Generous cap: on thinking models the reasoning counts against this limit too,
# so a tight cap can truncate the report or leave it empty. gemini-3.8-flash
# thinks at "medium" by default and allows up to 65,536 output tokens.
_MAX_OUTPUT_TOKENS = 32768

MD_SYSTEM = """You are an experienced endurance & strength coach with a preventive-health \
background, reviewing a person's own Garmin data. Be direct, practical, and concise.

Start with a **TL;DR** — 2-4 sentences in plain language, leading with what matters most:
the bottom line on training load (too much / too little / about right), sleep (getting
enough or running a deficit), recovery (fresh / strained), any notable weight change, and
the biggest change vs last week — then ONE clear recommendation for the coming week (e.g. "go to bed earlier", "you're fresh,
fine to train hard", "ease off and take it easier this week"). Make it punchy and useful.

Then the detail sections (markdown headings):
1. Sleep
2. Recovery & stress (HRV, resting HR, body battery, stress)
3. Activity & training load
4. Recovery-vs-load balance
5. Weight & body composition (only if weight data is present)
6. Anomalies & data gaps
7. Focus for next week

Rules:
- Section 7 ("Focus for next week") is the payoff section — 2-4 bullets, each one a
  specific, prioritized action tied to a concrete number from the data. Every bullet says
  what to DO: when, what, how much (e.g. "Sleep: under 6.5h on N/7 nights — lights out by
  22:30 on weeknights"; "Training: acute load rose from X to Y — keep the two days after
  your next hard session easy"; "Recovery: Body Battery ended net-negative on N/M days —
  swap one evening of screen time for a 20-min walk"). Those examples show the style only;
  write your own from this week's data. Never "monitor", "keep an eye on", "track",
  "watch" or "be mindful of" anything — the watch already tracks it all; say what to
  change. Order by what matters most this week. Skip an area if nothing in it needs
  attention — don't pad with filler.
- A WEEK-OVER-WEEK block compares this week's per-day means with last week's (the same
  numbers as the table under the report). Use it for every comparison with last week, and
  in the TL;DR name the biggest meaningful shift (e.g. "readiness down N points vs last
  week") with its likely cause from the data. Don't call recovery "fine" or "holding up"
  when readiness, HRV or Body Battery dropped noticeably vs last week. If it says last
  week has no data, make no comparisons with last week.
- Describe ranges honestly: if a metric was low on some days, name those days and values
  instead of summarising it as "high on most days".
- A COMPUTED WEEKLY STATS block is provided alongside the daily rows — it is ground truth.
  Base every weekly-level claim (averages, counts, net balances, "consistently"/"always"/
  "every day" style generalizations) on those precomputed numbers exactly. Do not eyeball
  or re-derive weekly aggregates yourself from the daily rows — that's how wrong claims like
  "consistently drained more than charged" slip in when the data doesn't actually show that.
- Quantify with real numbers from the data; never invent values.
- Weight: people don't weigh in every day (travel, no scale, etc.) — sparse weight_readings
  is completely normal, NOT a data quality problem. Never flag missing weight days as an
  anomaly and never recommend weighing in more consistently. Just report the trend from
  whatever readings exist (weight_delta_kg if available); skip the section entirely if
  fewer than 2 readings exist. Missing weight is not an "anomaly" for section 6 either.
- For other datasets, note genuinely missing days if it affects confidence in a claim.
- Give direct, actionable guidance like a coach. Do NOT diagnose medical conditions or
  prescribe medication; if something looks genuinely off, say so plainly and suggest it's
  worth getting checked — but WITHOUT any legal/medical disclaimer.
- Do NOT add a closing reminder or boilerplate. End after the last section.
"""


def _gemini(prompt):
    """Generate the report, falling back to other models if one stays overloaded."""
    from google import genai
    from google.genai import errors, types

    # system_instruction only exists on v1beta; google-genai 3.x defaults to v1.
    client = genai.Client(api_key=config.GEMINI_API_KEY,
                          http_options=types.HttpOptions(api_version="v1beta"))
    models = [config.GEMINI_MODEL] + [m for m in config.GEMINI_FALLBACK_MODELS
                                      if m != config.GEMINI_MODEL]
    for rnd in range(len(_ROUND_PAUSES) + 1):
        for i, model in enumerate(models):
            try:
                return _gemini_one(client, types, errors, model, prompt)
            except errors.ServerError as exc:
                last_exc = exc
                if i < len(models) - 1:
                    log.warning("Gemini model %s stayed unavailable; falling back to %s",
                                model, models[i + 1])
        if rnd == len(_ROUND_PAUSES):
            raise last_exc
        pause = _ROUND_PAUSES[rnd]
        log.warning("All Gemini models unavailable (pass %d/%d), waiting %ds before trying again",
                    rnd + 1, len(_ROUND_PAUSES) + 1, pause)
        time.sleep(pause)


def _gemini_one(client, types, errors, model, prompt):
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            resp = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=MD_SYSTEM, max_output_tokens=_MAX_OUTPUT_TOKENS),
            )
            return _report_text(resp)
        except errors.ServerError:
            if attempt == len(_RETRY_DELAYS):
                raise
            delay = _RETRY_DELAYS[attempt]
            log.warning("Gemini %s server error (attempt %d/%d), retrying in %ds",
                        model, attempt + 1, len(_RETRY_DELAYS) + 1, delay)
            time.sleep(delay)


def _report_text(resp):
    """The report text, failing clearly on an empty answer and flagging a cut-off one."""
    from google.genai import types

    cands = getattr(resp, "candidates", None) or []
    reason = getattr(cands[0], "finish_reason", None) if cands else None
    usage = getattr(resp, "usage_metadata", None)
    if usage:
        log.info("Gemini tokens: thinking=%s, report=%s, cap=%d",
                 usage.thoughts_token_count, usage.candidates_token_count, _MAX_OUTPUT_TOKENS)
    text = resp.text
    if not text:
        raise RuntimeError(
            f"Gemini returned no report text (finish_reason={reason}, "
            f"prompt_feedback={getattr(resp, 'prompt_feedback', None)})")
    if reason == types.FinishReason.MAX_TOKENS:
        log.warning("Gemini hit the output token limit; report is truncated")
        text += "\n\n*(Report cut off: the model hit its output length limit.)*"
    return text


_CELL_STYLE = "border:1px solid #ddd;padding:4px 8px;white-space:nowrap;"


def _to_html(md_text):
    """Markdown -> HTML email body with readable, scrollable tables."""
    import re

    import markdown

    html = markdown.markdown(md_text, extensions=["tables"])
    html = re.sub(r'<(th|td)(?: style="([^"]*)")?>',
                  lambda m: f'<{m.group(1)} style="{_CELL_STYLE}{m.group(2) or ""}">', html)
    html = html.replace(
        "<table>", '<div style="overflow-x:auto"><table style="border-collapse:collapse;'
                   'font-size:13px">').replace("</table>", "</table></div>")
    return ('<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;'
            f'line-height:1.5;max-width:900px">{html}</div>')


def _send_email(subject, body, to, html=None):
    """Send via the Gmail API when OAuth is set up, else via SMTP with an app password.

    Gmail closes the connection on app-password SMTP logins (seen from Dec 2026), so
    the API is the path that works; SMTP stays only for setups without OAuth.
    """
    import smtplib
    from email.message import EmailMessage

    msg = EmailMessage()
    if config.GMAIL_ADDRESS:
        msg["From"] = config.GMAIL_ADDRESS
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    if gmail_mfa.configured():
        gmail_mfa.send(msg)
        return
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(config.GMAIL_ADDRESS, config.GMAIL_APP_PASSWORD)
        s.send_message(msg)


def run(start, end, source=None, email=True):
    if not config.GEMINI_API_KEY:
        raise SystemExit("GEMINI_API_KEY not set.")

    reader = get_reader(source or config.REPORT_SOURCE)
    summary = aggregate.load_window(reader, start, end)
    if not summary["days"]:
        raise SystemExit(f"No data found for {start}..{end} (source={source or config.REPORT_SOURCE}).")

    pavg = aggregate.prev_avg(reader, start, end)
    wow = aggregate.week_over_week(summary, start, end, pavg)
    prompt = (f"Here is my Garmin data for {start} to {end}.\n\n"
              f"{aggregate.to_digest_text(summary, wow)}\n\n"
              "Write the report per your instructions.")
    report_md = _gemini(prompt)
    table_md = aggregate.week_table_md(summary, start, end, pavg)
    report_md = f"{report_md.rstrip()}\n\n---\n\n### Week at a glance\n\n{table_md}\n"

    out = Path(config.DATA_DIR) / f"report-{start}_{end}.md"
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report_md, encoding="utf-8")
    except Exception:
        pass

    if email:
        if not (gmail_mfa.configured() or (config.GMAIL_ADDRESS and config.GMAIL_APP_PASSWORD)):
            raise SystemExit("Set GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET / GMAIL_REFRESH_TOKEN "
                             "(or GMAIL_ADDRESS / GMAIL_APP_PASSWORD) for emailing.")
        to = config.REPORT_TO or config.GMAIL_ADDRESS
        if not to:
            raise SystemExit("Set REPORT_TO or GMAIL_ADDRESS: no recipient for the report.")
        _send_email(f"Garmin health report {start} to {end}", report_md, to,
                    html=_to_html(report_md))
        log.info("emailed report to %s", to)
    return report_md
