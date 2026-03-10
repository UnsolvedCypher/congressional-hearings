"""
Congressional Hearing Weekly Emailer (with Calendar Attachments)
────────────────────────────────────────────────────────────────
Checks for upcoming committee meetings every Monday and sends:
  • An HTML digest email with one-click Google Calendar links per event
  • An all-in-one hearings.ics file attached, importable into any calendar app

Setup:
    pip install requests schedule psycopg2-binary

Configuration:
    Set environment variables below, or edit the CONFIG block directly.
    See .env.example

Run:
    python hearing_weekly_emailer.py
"""

import os
import re
import time
import uuid
import smtplib
import schedule
import requests
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email import encoders
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote

import psycopg2

# ── Configuration ─────────────────────────────────────────────────────────────

CONFIG = {
    # Congress.gov API
    "congress_api_key": os.environ.get("CONGRESS_API_KEY", "your-key"),
    "congress":         int(os.environ.get("CONGRESS_NUMBER", "119")),
    "days_ahead":       int(os.environ.get("DAYS_AHEAD", "7")),
    "max_meetings":     int(os.environ.get("MAX_MEETINGS", "100")),

    # SMTP — Gmail example; swap host/port for other providers
    "smtp_host":     os.environ.get("SMTP_HOST",     "smtp.mailgun.org"),
    "smtp_port":     int(os.environ.get("SMTP_PORT", "587")),
    "smtp_user":     os.environ.get("SMTP_USER",     "some@email.com"),
    "smtp_password": os.environ.get("SMTP_PASSWORD", "1234"),
    "email_from":    os.environ.get("EMAIL_FROM",    "some@email.com"),

    # Scheduler
    "send_day":  os.environ.get("SEND_DAY",  "monday"),
    "send_time": os.environ.get("SEND_TIME", "08:00"),

    # Database
    "pg_pass": os.environ.get("PG_PASS", "YOUR_PASSWORD")
}

def get_subscribers():
    # For debugging, just have an early return:
    # return "you@email.com,someone@else.com"
    conn = psycopg2.connect(f"postgresql://postgres:{CONFIG['pg_pass']}@localhost:5432/superapp")
    cur = conn.cursor()

    cur.execute("SELECT STRING_AGG(email, ',') FROM congress.hearing_alerts")
    result = cur.fetchone()[0]
    cur.close()
    conn.close()
    return result

BASE_URL    = "https://api.congress.gov/v3"
CONCURRENCY = 5

# ── HTTP ──────────────────────────────────────────────────────────────────────

session = requests.Session()

def api_get(path: str, params: dict = None) -> dict:
    url    = f"{BASE_URL}{path}"
    params = {**(params or {}), "api_key": CONFIG["congress_api_key"], "format": "json"}
    r = session.get(url, params=params, timeout=15)
    r.raise_for_status()
    return r.json()

# ── Date helpers ──────────────────────────────────────────────────────────────

def parse_date(s: str) -> datetime | None:
    if not s:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None

def to_eastern(dt: datetime) -> tuple[datetime, str]:
    """
    Convert a UTC datetime to Eastern Time, accounting for DST.
    DST in the US runs from the 2nd Sunday of March to the 1st Sunday of November.
    Returns (eastern_datetime, timezone_label) e.g. (dt, 'ET') 
    """
    def nth_sunday(year, month, n):
        # Find the nth Sunday of a given month
        d = datetime(year, month, 1, tzinfo=timezone.utc)
        days_until_sunday = (6 - d.weekday()) % 7
        d += timedelta(days=days_until_sunday + 7 * (n - 1))
        return d

    year = dt.year
    dst_start = nth_sunday(year, 3, 2)   # 2nd Sunday of March at 2am
    dst_end   = nth_sunday(year, 11, 1)  # 1st Sunday of November at 2am

    is_dst  = dst_start <= dt < dst_end
    offset  = timedelta(hours=-4 if is_dst else -5)
    label   = "EDT" if is_dst else "EST"
    return dt + offset, label

def ics_dt(dt: datetime) -> str:
    """Format datetime as iCal UTC timestamp: 20260303T140000Z"""
    return dt.strftime("%Y%m%dT%H%M%SZ")

# ── Congress API ──────────────────────────────────────────────────────────────

def fetch_meeting_list(congress: int, chamber: str, limit: int = 250) -> list[dict]:
    data = api_get(f"/committee-meeting/{congress}/{chamber}", {"limit": limit})
    return data.get("committeeMeetings", [])

def fetch_meeting_detail(congress: int, chamber: str, event_id: str) -> dict | None:
    try:
        data = api_get(f"/committee-meeting/{congress}/{chamber}/{event_id}")
        return data.get("committeeMeeting")
    except requests.HTTPError:
        return None

def get_upcoming_meetings() -> list[dict]:
    congress   = CONFIG["congress"]
    days_ahead = CONFIG["days_ahead"]
    now        = datetime.now(tz=timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff     = now + timedelta(days=days_ahead)
    results    = []

    for chamber in ("senate", "house"):
        stubs = fetch_meeting_list(congress, chamber, limit=min(CONFIG["max_meetings"], 250))
        if not stubs:
            continue

        def fetch_one(stub, ch=chamber):
            return fetch_meeting_detail(congress, ch, str(stub["eventId"]))

        with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
            futures = {pool.submit(fetch_one, s): s for s in stubs}
            for future in as_completed(futures):
                detail = future.result()
                if not detail:
                    continue
                date_str   = detail.get("date") or detail.get("meetingDate")
                meeting_dt = parse_date(date_str)
                if meeting_dt and now <= meeting_dt <= cutoff:
                    detail["_chamber"]   = chamber.capitalize()
                    detail["_meetingDt"] = meeting_dt
                    results.append(detail)

    results.sort(key=lambda x: x["_meetingDt"])
    return results

# ── ICS builder ───────────────────────────────────────────────────────────────

def ics_escape(s: str) -> str:
    """Escape special characters for iCal text fields."""
    return re.sub(r'([\\,;])', r'\\\1', str(s)).replace('\n', '\\n')

def meeting_to_vevent(m: dict) -> str:
    """Convert a meeting dict to an iCal VEVENT block string."""
    dt_start = m["_meetingDt"]
    dt_end   = dt_start + timedelta(hours=2)   # hearings have no set end time; default 2hr

    loc       = m.get("location") or {}
    loc_parts = [loc.get("room"), loc.get("building"), loc.get("address")] if isinstance(loc, dict) else []
    location  = ", ".join(filter(None, loc_parts)) or "U.S. Capitol, Washington D.C."

    committees = "; ".join(c.get("name", "") for c in m.get("committees", []))
    bills      = ", ".join(f"{b.get('type','')} {b.get('number','')}" for b in m.get("bills", []))
    witnesses  = ", ".join(w.get("name", "") for w in m.get("witnesses", []))

    desc_parts = [f"Chamber: {m.get('_chamber', 'N/A')}"]
    if committees: desc_parts.append(f"Committee: {committees}")
    if bills:      desc_parts.append(f"Bills: {bills}")
    if witnesses:  desc_parts.append(f"Witnesses: {witnesses}")
    if m.get("url"): desc_parts.append(f"More info: {m['url']}")
    description = "\\n".join(desc_parts)

    now_str = ics_dt(datetime.now(tz=timezone.utc))

    return "\n".join([
        "BEGIN:VEVENT",
        f"UID:{uuid.uuid4()}@congressional-hearings",
        f"DTSTAMP:{now_str}",
        f"DTSTART:{ics_dt(dt_start)}",
        f"DTEND:{ics_dt(dt_end)}",
        f"SUMMARY:{ics_escape(m.get('title', 'Congressional Hearing')[:230])}",
        f"LOCATION:{ics_escape(location)}",
        f"DESCRIPTION:{ics_escape(description)}",
        "STATUS:CONFIRMED",
        "END:VEVENT",
    ])

def build_ics(meetings: list[dict]) -> str:
    """Build a single .ics file containing all meetings."""
    vevents = "\n".join(meeting_to_vevent(m) for m in meetings)
    return "\n".join([
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Congressional Hearings Emailer//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Congressional Hearings",
        "X-WR-TIMEZONE:UTC",
        vevents,
        "END:VCALENDAR",
    ])

# ── Google Calendar link ──────────────────────────────────────────────────────

def google_cal_link(m: dict) -> str:
    """Generate a prefilled Google Calendar 'Add Event' URL for one meeting."""
    dt    = m["_meetingDt"]
    dt_end = dt + timedelta(hours=2)
    loc   = m.get("location") or {}
    loc_parts = [loc.get("room"), loc.get("building"), loc.get("address")] if isinstance(loc, dict) else []
    location  = ", ".join(filter(None, loc_parts)) or "U.S. Capitol, Washington D.C."

    params = {
        "action":   "TEMPLATE",
        "text":     m.get("title", "Congressional Hearing")[:230],
        "dates":    f"{ics_dt(dt)}/{ics_dt(dt_end)}",
        "location": location,
        "details":  m.get("url", ""),
    }
    query = "&".join(f"{k}={quote(str(v))}" for k, v in params.items())
    return f"https://calendar.google.com/calendar/render?{query}"

# ── Email builder ─────────────────────────────────────────────────────────────

def build_email(meetings: list[dict]) -> tuple[str, str, str]:
    """Returns (subject, plain_text_body, html_body)."""
    now        = datetime.now(tz=timezone.utc)
    week_end   = now + timedelta(days=CONFIG["days_ahead"])
    date_range = f"{now.strftime('%b %d')} – {week_end.strftime('%b %d, %Y')}"

    if not meetings:
        subject = f"Congressional Hearings Digest ({date_range}) — No meetings found"
        plain   = f"No upcoming committee meetings were found for {date_range}."
        html    = f"<p>{plain}</p>"
        return subject, plain, html

    subject = f"Congressional Hearings Digest: {len(meetings)} meeting(s) — {date_range}"

    # ── Plain text ────────────────────────────────────────────────────────────
    lines = [
        "UPCOMING CONGRESSIONAL COMMITTEE MEETINGS",
        f"{date_range}  |  Congress {CONFIG['congress']}",
        "=" * 60, "",
    ]
    for m in meetings:
        dt        = m.get("_meetingDt")
        loc       = m.get("location") or {}
        loc_parts = list(filter(None, [loc.get("room"), loc.get("building"), loc.get("address")])) if isinstance(loc, dict) else []
        committees = ", ".join(c.get("name", "") for c in m.get("committees", []))
        bills      = ", ".join(f"{b.get('type','')} {b.get('number','')}" for b in m.get("bills", []))
        witnesses  = ", ".join(w.get("name", "") for w in m.get("witnesses", []))

        et, et_label = to_eastern(dt) if dt else (None, "ET")
        lines += [
            f"[{m.get('_chamber')}]  {et.strftime('%A, %B %d, %Y  %I:%M %p') + ' ' + et_label if et else 'TBD'}",
            f"Title:      {m.get('title', 'N/A')}",
            f"Type:       {m.get('type', 'N/A')}",
            f"Committee:  {committees or 'N/A'}",
            f"Location:   {', '.join(loc_parts) or 'N/A'}",
        ]
        if bills:      lines.append(f"Bills:      {bills}")
        if witnesses:  lines.append(f"Witnesses:  {witnesses}")
        if m.get("url"): lines.append(f"URL:        {m['url']}")
        lines.append(f"Add to Google Cal: {google_cal_link(m)}")
        lines.append("-" * 60)

    plain = "\n".join(lines)
    plain += "\n\nA hearings.ics file is attached — open it to import all events into any calendar app."

    # ── HTML ──────────────────────────────────────────────────────────────────
    cards = []
    for m in meetings:
        dt        = m.get("_meetingDt")
        chamber   = m.get("_chamber", "")
        loc       = m.get("location") or {}
        loc_parts = list(filter(None, [loc.get("room"), loc.get("building"), loc.get("address")])) if isinstance(loc, dict) else []
        committees = [c.get("name", "") for c in m.get("committees", [])]
        bills      = [f"{b.get('type','')} {b.get('number','')} (Congress {b.get('congress','')})" for b in m.get("bills", [])]
        witnesses  = [f"{w.get('name','')} — {w.get('organization','')}" if w.get("organization") else w.get("name","") for w in m.get("witnesses", [])]

        chamber_color = "#1a4a8a" if chamber == "Senate" else "#8a1a1a"
        badge  = f'<span style="background:{chamber_color};color:#fff;padding:2px 8px;border-radius:3px;font-size:12px;font-weight:bold;">{chamber}</span>'
        et, et_label = to_eastern(dt) if dt else (None, "ET")
        dt_str = et.strftime("%A, %B %d, %Y &nbsp;·&nbsp; %I:%M %p") + f" {et_label}" if et else "Date TBD"

        gcal_url = google_cal_link(m)
        cal_buttons = (
            f'<a href="{gcal_url}" style="display:inline-block;margin-top:10px;margin-right:8px;'
            f'padding:6px 14px;background:#4285F4;color:#fff;border-radius:4px;'
            f'text-decoration:none;font-size:13px;">📅 Add to Google Calendar</a>'
            f'<span style="font-size:12px;color:#888;vertical-align:middle;">'
            f'or open the attached <strong>hearings.ics</strong> for Apple/Outlook Calendar</span>'
        )

        rows = [
            f"<tr><td style='color:#666;padding:3px 12px 3px 0;vertical-align:top;white-space:nowrap;'><b>Date</b></td><td>{dt_str}</td></tr>",
            f"<tr><td style='color:#666;padding:3px 12px 3px 0;vertical-align:top;'><b>Type</b></td><td>{m.get('type','N/A')}</td></tr>",
            f"<tr><td style='color:#666;padding:3px 12px 3px 0;vertical-align:top;'><b>Location</b></td><td>{', '.join(loc_parts) or 'N/A'}</td></tr>",
        ]
        if committees: rows.append(f"<tr><td style='color:#666;padding:3px 12px 3px 0;vertical-align:top;'><b>Committee</b></td><td>{'<br>'.join(committees)}</td></tr>")
        if bills:      rows.append(f"<tr><td style='color:#666;padding:3px 12px 3px 0;vertical-align:top;'><b>Bills</b></td><td>{'<br>'.join(bills)}</td></tr>")
        if witnesses:  rows.append(f"<tr><td style='color:#666;padding:3px 12px 3px 0;vertical-align:top;'><b>Witnesses</b></td><td>{'<br>'.join(witnesses)}</td></tr>")
        if m.get("url"): rows.append(f"<tr><td style='color:#666;padding:3px 12px 3px 0;vertical-align:top;'><b>Details</b></td><td><a href='{m['url']}'>View on Congress.gov</a></td></tr>")

        cards.append(f"""
        <div style="border:1px solid #ddd;border-radius:6px;padding:16px 20px;margin-bottom:16px;background:#fafafa;">
            <div style="margin-bottom:8px;">{badge}</div>
            <div style="font-size:17px;font-weight:bold;margin-bottom:10px;">{m.get('title','N/A')}</div>
            <table style="font-size:14px;border-collapse:collapse;">{"".join(rows)}</table>
            <div style="margin-top:12px;">{cal_buttons}</div>
        </div>""")

    html = f"""
    <html><body style="font-family:Arial,sans-serif;max-width:700px;margin:auto;padding:20px;color:#222;">
        <h2 style="border-bottom:2px solid #1a4a8a;padding-bottom:8px;color:#1a4a8a;">
            🏛 Congressional Hearings Digest
        </h2>
        <p style="color:#555;">{date_range} &nbsp;·&nbsp; Congress {CONFIG['congress']} &nbsp;·&nbsp; {len(meetings)} meeting(s)</p>
        <p style="color:#555;font-size:13px;">
            Click <strong>Add to Google Calendar</strong> on any event below, or open the attached
            <strong>hearings.ics</strong> to import all events at once into Apple Calendar, Outlook, or any calendar app.
        </p>
        {"".join(cards)}
        <p style="color:#aaa;font-size:12px;margin-top:24px;">
            Sent by Congressional hearing announcements: <a href="https://app.matthewmcmillan.me/congress/hearings">Subscribe or unsubscribe</a>
            <br />
            <a href="https://github.com/UnsolvedCypher/congressional-hearings">View source code on GitHub</a>
        </p>
    </body></html>"""

    return subject, plain, html

# ── Email sender ──────────────────────────────────────────────────────────────

def send_email(subject: str, plain: str, html: str, ics: str) -> None:
    email_to = get_subscribers()
    print("")
    recipients = [r.strip() for r in email_to.split(",")]

    # Outer container: mixed (allows both alternative content + attachments)
    msg = MIMEMultipart("mixed")
    msg["Subject"] = subject
    msg["From"]    = CONFIG["email_from"]
    msg["To"]      = CONFIG["email_from"]

    # Alternative part (plain + html)
    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(plain, "plain"))
    alt.attach(MIMEText(html,  "html"))
    msg.attach(alt)

    # .ics attachment
    ics_part = MIMEBase("text", "calendar", method="PUBLISH", name="hearings.ics")
    ics_part.set_payload(ics.encode("utf-8"))
    encoders.encode_base64(ics_part)
    ics_part.add_header("Content-Disposition", "attachment", filename="hearings.ics")
    ics_part.add_header("Content-Type", 'text/calendar; charset="utf-8"; method=PUBLISH')
    msg.attach(ics_part)

    with smtplib.SMTP(CONFIG["smtp_host"], CONFIG["smtp_port"]) as server:
        server.ehlo()
        server.starttls()
        server.login(CONFIG["smtp_user"], CONFIG["smtp_password"])
        server.sendmail(CONFIG["email_from"], recipients, msg.as_string())

    print(f"[{timestamp()}] Email sent to {', '.join(recipients)}")

# ── Main job ──────────────────────────────────────────────────────────────────

def timestamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def run_job() -> None:
    print(f"[{timestamp()}] Running weekly hearing check...")
    try:
        meetings = get_upcoming_meetings()
        print(f"[{timestamp()}] Found {len(meetings)} upcoming meeting(s).")
        subject, plain, html = build_email(meetings)
        ics = build_ics(meetings) if meetings else ""
        send_email(subject, plain, html, ics)
    except Exception as e:
        print(f"[{timestamp()}] ERROR: {e}")
        raise

def main() -> None:
    missing = [k for k in ("congress_api_key", "smtp_user", "smtp_password")
               if CONFIG[k] in ("YOUR_CONGRESS_API_KEY", "YOUR_APP_PASSWORD", "")]
    if missing:
        print(f"⚠  Missing config for: {', '.join(missing)}")
        print("   Set environment variables or edit CONFIG in the script.")
        return

    send_day  = CONFIG["send_day"].lower()
    send_time = CONFIG["send_time"]

    getattr(schedule.every(), send_day).at(send_time).do(run_job)
    print(f"[{timestamp()}] Scheduler started — every {send_day.capitalize()} at {send_time}.")
    print(f"[{timestamp()}] Congress {CONFIG['congress']} | {CONFIG['days_ahead']} days ahead | → {get_subscribers()}")
    print(f"[{timestamp()}] Press Ctrl+C to stop.\n")

    run_now = input("Run a check now before waiting for the schedule? (y/n): ").strip().lower()
    if run_now == "y":
        run_job()

    while True:
        schedule.run_pending()
        time.sleep(30)

if __name__ == "__main__":
    main()
