import os
import sqlite3
import requests
import re
import imaplib
import email
import html
from email.header import decode_header

def load_env(path=".env"):
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

load_env()
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
GMAIL_USER = os.environ.get("GMAIL_USER", "")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")
GMAIL_LABEL = os.environ.get("GMAIL_LABEL", "INBOX")

# --- 2. Target boards (inhe apne hisaab se add/edit kar sakte ho) ---
GREENHOUSE_BOARDS = [
    "stripe",
    "cloudflare",
    "coinbase",
]

LEVER_BOARDS = [
    "github",
    "slack"
]

# --- 3. Match rules ---
INCLUDE_KEYWORDS = [
    # Core GRC & Frameworks
    "grc", "governance", "risk", "compliance", "isms",
    "iso 27001", "iso/iec 27001", "soc 2", "soc2",
    # India regulatory & privacy (CV-matched)
    "rbi", "cert-in", "cert in", "dpdp", "dpdpa", "data privacy",
    # Audit, KRI, TPRM & Access Governance
    "audit readiness", "evidence collection", "kri", "key risk indicator",
    "vendor risk", "third party risk", "tprm", "vrm",
    "user access review", "uar", "access governance", "rbac", "sod",
    "information security", "infosec", "cybersecurity compliance"
]
EXCLUDE_KEYWORDS = [
    # Seniority / leadership
    "director", "vp", "vice president", "chief", "ciso", "head of",
    "principal", "staff", "architect", "manager", "lead", "senior", "sr.",
    # Experience filters (keep out mid/senior asks)
    "3+ years", "4+ years", "5+ years", "6+ years", "7+ years",
    "8+ years", "10+ years", "3-5 years", "4-6 years", "5-8 years",
    # Off-profile roles (internships & unrelated dev/QA)
    "intern", "internship", "trainee", "apprentice",
    "frontend", "full stack", "fullstack", "mobile developer",
    "qa engineer", "sdet", "manual tester", "penetration tester", "pentest",
    "sales", "marketing", "recruiter", "hr ", "accountant",
    "mumbai", "pune", "india", "remote"
]
LOCATION_KEYWORDS = [
    "mumbai", "pune", "india", "remote"
]


# --- 4. SQLite DB setup ---
conn = sqlite3.connect("jobs.db")
cur = conn.cursor()
cur.execute("""
CREATE TABLE IF NOT EXISTS seen_jobs (
    job_key TEXT PRIMARY KEY,
    title TEXT,
    company TEXT,
    url TEXT
)
""")
conn.commit()

def is_seen(job_key: str) -> bool:
    cur.execute("SELECT 1 FROM seen_jobs WHERE job_key = ?", (job_key,))
    return cur.fetchone() is not None

def mark_seen(job_key: str, title: str, company: str, url: str):
    cur.execute(
        "INSERT OR IGNORE INTO seen_jobs (job_key, title, company, url) VALUES (?, ?, ?, ?)",
        (job_key, title, company, url)
    )
    conn.commit()

def send_telegram(text: str):
    if not BOT_TOKEN or not CHAT_ID:
        print("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID in .env")
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "disable_web_page_preview": False,
    }
    r = requests.post(url, json=payload, timeout=15)
    if not r.ok:
        print("Telegram error:", r.text)

def matches_profile(title: str, location: str, description: str = "") -> bool:
    t = title.lower()
    loc = location.lower()
    desc = description.lower()

    # 1. Hard blocks on title
    if any(bad in t for bad in EXCLUDE_KEYWORDS):
        return False

    # 2. Block experience requirements >= 3 years in title or snippet
    if re.search(r"\b([3-9]|\d{2,})\s*\+?\s*(years?|yrs?)\b", f"{t} {desc[:400]}"):
        return False

    # 3. Require at least one CV-aligned keyword in title
    has_role = any(good in t for good in INCLUDE_KEYWORDS)

    # 4. Location gate (Mumbai / Pune / India / Remote)
    has_loc = any(place in loc for place in LOCATION_KEYWORDS)

    return has_role and has_loc

def fetch_greenhouse(board: str):
    url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs"
    r = requests.get(url, timeout=20)
    if not r.ok:
        print(f"[GH] {board} failed: {r.status_code}")
        return []
    jobs = []
    for item in r.json().get("jobs", []):
        loc = (item.get("location") or {}).get("name", "")
        jobs.append({
            "key": f"gh:{board}:{item.get('id')}",
            "company": board,
            "title": item.get("title", ""),
            "location": loc,
            "url": item.get("absolute_url", ""),
        })
    return jobs

def fetch_lever(board: str):
    url = f"https://api.lever.co/v0/postings/{board}?mode=json"
    r = requests.get(url, timeout=20)
    if not r.ok:
        print(f"[Lever] {board} failed: {r.status_code}")
        return []
    jobs = []
    for item in r.json():
        loc = (item.get("categories") or {}).get("location", "")
        jobs.append({
            "key": f"lever:{board}:{item.get('id')}",
            "company": board,
            "title": item.get("text", ""),
            "location": loc,
            "url": item.get("hostedUrl", ""),
        })
    return jobs

def _decode_str(val):
    if not val:
        return ""
    parts = decode_header(val)
    out = []
    for text, enc in parts:
        if isinstance(text, bytes):
            out.append(text.decode(enc or "utf-8", errors="ignore"))
        else:
            out.append(text)
    return "".join(out)

def _extract_body(msg):
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp:
                continue
            if ctype in ("text/plain", "text/html"):
                payload = part.get_payload(decode=True)
                if payload:
                    txt = payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
                    if ctype == "text/html":
                        txt = re.sub(r"<[^>]+>", " ", txt)
                        txt = html.unescape(txt)
                    body += " " + txt
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            body = payload.decode(msg.get_content_charset() or "utf-8", errors="ignore")
    return re.sub(r"\s+", " ", body).strip()

def fetch_gmail_alerts(max_emails=25):
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        return []

    jobs = []
    mail = imaplib.IMAP4_SSL("imap.gmail.com")
    try:
        mail.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        mailbox = f'"{GMAIL_LABEL}"' if GMAIL_LABEL != "INBOX" else "INBOX"
        status, _ = mail.select(mailbox)
        if status != "OK":
            mail.select("INBOX")

        # Sirf LinkedIn / Naukri alert emails (UNSEEN taaki har baar purane na khulein)
        query = '(UNSEEN OR (FROM "jobalert@linkedin.com") (FROM "naukri.com"))'
        status, data = mail.search(None, "UNSEEN")
        if status != "OK":
            return []

        msg_ids = data[0].split()[-max_emails:]
        for mid in msg_ids:
            typ, msg_data = mail.fetch(mid, "(RFC822)")
            if typ != "OK":
                continue
            msg = email.message_from_bytes(msg_data[0][1])
            sender = _decode_str(msg.get("From", "")).lower()
            subject = _decode_str(msg.get("Subject", ""))
            msg_id = (msg.get("Message-ID") or mid.decode()).strip()

            if not any(k in sender for k in ("linkedin", "naukri", "indeed", "wellfound")):
                continue

            body = _extract_body(msg)
            urls = re.findall(r"https?://[^\s<>\"')]+", body)
            apply_url = next(
                (u for u in urls if any(d in u for d in ("linkedin.com/jobs", "naukri.com/job-listings"))),
                urls[0] if urls else ""
            )

            source = "LinkedIn Alert" if "linkedin" in sender else "Naukri Alert"
            # Location guess agar subject/body mein ho
            loc_guess = "Mumbai / Pune / India"
            for city in ("mumbai", "pune", "bengaluru", "bangalore", "remote", "india"):
                if city in f"{subject} {body[:500]}".lower():
                    loc_guess = city.title()
                    break

            jobs.append({
                "key": f"gmail:{msg_id}:{subject[:40]}",
                "company": source,
                "title": subject,
                "location": loc_guess,
                "url": apply_url,
            })
        mail.logout()
    except Exception as e:
        print(f"[Gmail] error: {e}")
    return jobs

def main():
    all_jobs = []
    for b in GREENHOUSE_BOARDS:
        all_jobs.extend(fetch_greenhouse(b))
    for b in LEVER_BOARDS:
        all_jobs.extend(fetch_lever(b))
    all_jobs.extend(fetch_gmail_alerts())

    new_matches = 0
    for job in all_jobs:
        if is_seen(job["key"]):
            continue
        if matches_profile(job["title"], job["location"]):
            mark_seen(job["key"], job["title"], job["company"], job["url"])
            msg = (
                f"🎯 New Job Match!\n"
                f"Company: {job['company']}\n"
                f"Role: {job['title']}\n"
                f"Location: {job['location']}\n"
                f"Apply: {job['url']}"
            )
            send_telegram(msg)
            new_matches += 1

    print(f"Checked {len(all_jobs)} jobs. Sent {new_matches} new alerts.")

if __name__ == "__main__":
    main()
