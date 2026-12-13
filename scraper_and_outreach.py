import csv
import email
import imaplib
import os
import re
import smtplib
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# Starting URLs used when no urls.txt file is present
DEFAULT_TARGET_URLS = [
    "https://example.com",
    "https://example.org",
]

URLS_FILE = "urls.txt"
OUTPUT_CSV = "leads_output.csv"
DRAFTS_CSV = "reply_drafts.csv"

REQUEST_TIMEOUT = 10
DELAY_SECONDS = 1.5          # Polite pause between HTTP requests
MAX_SUBPAGES_PER_SEED = 4    # Cap followed /contact and /about pages per starting URL

# Outreach & reply automation settings (set ENABLE_OUTREACH=true / ENABLE_REPLY_CHECK=true via env)
ENABLE_OUTREACH = os.getenv("ENABLE_OUTREACH", "false").strip().lower() == "true"
ENABLE_REPLY_CHECK = os.getenv("ENABLE_REPLY_CHECK", "false").strip().lower() == "true"
ENABLE_FOLLOWUP = os.getenv("ENABLE_FOLLOWUP", "false").strip().lower() == "true"

FOLLOWUP_DELAY_DAYS = int(os.getenv("FOLLOWUP_DELAY_DAYS", "4"))
MAX_FOLLOWUPS_PER_RUN = int(os.getenv("MAX_FOLLOWUPS_PER_RUN", "10"))

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.yourprovider.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
IMAP_HOST = os.getenv("IMAP_HOST", "imap.yourprovider.com")
EMAIL_USER = os.getenv("EMAIL_USER", "outreach@sanchesolutions.ca")
EMAIL_PASS = os.getenv("EMAIL_PASS", "")

SENDER_NAME = os.getenv("SENDER_NAME", "Sanche Solutions")
COMPANY_NAME = os.getenv("COMPANY_NAME", "Sanche Solutions")
MAILING_ADDRESS = os.getenv("MAILING_ADDRESS", "Your Physical or Mailing Address, AB, Canada")
DEFAULT_PITCH = os.getenv("DEFAULT_PITCH", "B2B business support")

MAX_EMAILS_PER_RUN = int(os.getenv("MAX_EMAILS_PER_RUN", "10"))
OUTREACH_DELAY_SECONDS = int(os.getenv("OUTREACH_DELAY_SECONDS", "25"))

TARGET_KEYWORDS = ("contact", "about")
EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
IGNORED_EMAIL_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".webp",
    ".css",
    ".js",
    ".woff",
    ".woff2",
)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; LeadResearchBot/1.1; +https://example.com/bot-info)"
}

CSV_FIELDNAMES = [
    "seed_url",
    "scraped_url",
    "page_type",
    "scrape_status",
    "emails_found",
    "links_count",
    "sample_links",
    "outreach_status",
    "opted_out",
    "initial_sent_at",
    "followup_sent_at",
    "last_updated",
]

DRAFT_FIELDNAMES = [
    "detected_at",
    "from_email",
    "subject",
    "incoming_excerpt",
    "suggested_reply",
]


def load_target_urls(filepath: str = URLS_FILE) -> list[str]:
    """Load target URLs from urls.txt if it exists, otherwise use defaults."""
    if os.path.isfile(filepath):
        urls = []
        with open(filepath, mode="r", encoding="utf-8") as handle:
            for line in handle:
                cleaned = line.strip()
                if cleaned and not cleaned.startswith("#"):
                    urls.append(cleaned)
        if urls:
            return urls
    return DEFAULT_TARGET_URLS


def normalize_url(url: str) -> str:
    """Normalize URL and strip #fragment identifiers."""
    parsed = urlparse(url.strip())
    if not parsed.scheme:
        parsed = urlparse("https://" + url.strip())
    cleaned = parsed._replace(fragment="")
    return cleaned.geturl()


def is_valid_email(addr: str) -> bool:
    """Filter out obvious image/asset false positives and noreply addresses."""
    cleaned = addr.lower().strip()
    if len(cleaned) < 6 or len(cleaned) > 254:
        return False
    if cleaned.endswith(IGNORED_EMAIL_EXTENSIONS):
        return False
    if cleaned.startswith(("noreply@", "no-reply@", "donotreply@", "do-not-reply@")):
        return False
    return True


def is_same_domain(url_a: str, url_b: str) -> bool:
    """Return True when two URLs share the same host (ignoring leading www.)."""
    host_a = (urlparse(url_a).netloc or "").lower().removeprefix("www.")
    host_b = (urlparse(url_b).netloc or "").lower().removeprefix("www.")
    return bool(host_a) and host_a == host_b


def is_contact_or_about_link(candidate_url: str, link_text: str) -> bool:
    """Match URLs or link labels related to contact or about pages."""
    path = (urlparse(candidate_url).path or "").lower()
    text = (link_text or "").strip().lower()
    return any(keyword in path or keyword in text for keyword in TARGET_KEYWORDS)


def extract_from_html(base_url: str, html: str) -> tuple[list[str], list[str], list[str]]:
    """Extract emails, HTTP/HTTPS links, and internal contact/about subpages."""
    soup = BeautifulSoup(html, "html.parser")

    emails = set()
    all_links = set()
    contact_about_links = []
    seen_subpages = set()

    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"].strip()
        link_text = a_tag.get_text(" ", strip=True)

        if href.lower().startswith("mailto:"):
            raw_addr = href.split(":", 1)[1].split("?", 1)[0].strip()
            for part in re.split(r"[,;]", raw_addr):
                candidate = part.strip()
                if is_valid_email(candidate):
                    emails.add(candidate.lower())
            continue

        if not href or href.startswith(("#", "javascript:", "tel:", "sms:")):
            continue

        absolute_url = normalize_url(urljoin(base_url, href))
        parsed = urlparse(absolute_url)
        if parsed.scheme not in ("http", "https"):
            continue

        all_links.add(absolute_url)

        if (
            absolute_url != base_url
            and is_same_domain(base_url, absolute_url)
            and is_contact_or_about_link(absolute_url, link_text)
            and absolute_url not in seen_subpages
        ):
            seen_subpages.add(absolute_url)
            contact_about_links.append(absolute_url)

    visible_text = soup.get_text(separator=" ", strip=True)
    for match in EMAIL_REGEX.findall(visible_text):
        cleaned_match = match.strip(".,;:!?()[]<>\"'")
        if is_valid_email(cleaned_match):
            emails.add(cleaned_match.lower())

    return (
        sorted(emails),
        sorted(all_links),
        contact_about_links[:MAX_SUBPAGES_PER_SEED],
    )


def fetch_and_parse(session: requests.Session, url: str) -> dict:
    """Fetch a single URL and parse emails, links, and contact/about subpages."""
    try:
        response = session.get(url, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        emails, links, subpages = extract_from_html(url, response.text)
        return {
            "ok": True,
            "status": f"OK ({response.status_code})",
            "emails": emails,
            "links": links,
            "subpages": subpages,
        }
    except requests.RequestException as exc:
        return {
            "ok": False,
            "status": f"Error: {type(exc).__name__}",
            "emails": [],
            "links": [],
            "subpages": [],
        }


def load_existing_rows(filename: str) -> list[dict]:
    """Load existing rows from CSV if present so outreach/opt-out states persist."""
    if not os.path.isfile(filename):
        return []
    with open(filename, mode="r", newline="", encoding="utf-8") as csv_file:
        return list(csv.DictReader(csv_file))


def parse_iso_timestamp(ts_str: str) -> datetime | None:
    """Safely parse ISO timestamp or YYYY-MM-DD date string."""
    cleaned = (ts_str or "").strip()
    if not cleaned:
        return None
    try:
        return datetime.fromisoformat(cleaned)
    except ValueError:
        try:
            return datetime.strptime(cleaned[:10], "%Y-%m-%d")
        except ValueError:
            return None


def build_rows(
    seed_url: str,
    scraped_url: str,
    page_type: str,
    result: dict,
    seen_rows: set,
    existing_by_key: dict[tuple[str, str, str], dict],
) -> list[dict]:
    """Build deduplicated CSV rows while preserving prior outreach/opt-out state."""
    rows = []
    emails = result["emails"] or [""]
    now_str = datetime.now().isoformat(timespec="seconds")

    for found_email in emails:
        row_key = (seed_url, scraped_url, found_email)
        if row_key in seen_rows:
            continue
        seen_rows.add(row_key)

        prev = existing_by_key.get(row_key, {})
        prev_status = (prev.get("outreach_status") or "").strip()
        prev_sent_at = (prev.get("initial_sent_at") or "").strip()

        if not prev_sent_at and prev_status.startswith("sent_"):
            date_part = prev_status.removeprefix("sent_")
            if parse_iso_timestamp(date_part):
                prev_sent_at = f"{date_part}T00:00:00"

        rows.append(
            {
                "seed_url": seed_url,
                "scraped_url": scraped_url,
                "page_type": page_type,
                "scrape_status": result["status"],
                "emails_found": found_email,
                "links_count": len(result["links"]),
                "sample_links": " | ".join(result["links"][:10]),
                "outreach_status": prev_status or ("new" if found_email else "no_email"),
                "opted_out": prev.get("opted_out") or "no",
                "initial_sent_at": prev_sent_at,
                "followup_sent_at": prev.get("followup_sent_at") or "",
                "last_updated": prev.get("last_updated") or now_str,
            }
        )

    return rows


def scrape_with_subpages(urls: list[str], existing_rows: list[dict]) -> list[dict]:
    """Scrape seed URLs and follow discovered /contact and /about pages per domain."""
    existing_by_key = {
        (
            r.get("seed_url", ""),
            r.get("scraped_url", ""),
            r.get("emails_found", ""),
        ): r
        for r in existing_rows
    }
    all_rows = []
    seen_rows = set()
    visited_urls = set()

    with requests.Session() as session:
        session.headers.update(HEADERS)

        for index, raw_url in enumerate(urls):
            if not raw_url or not raw_url.strip():
                continue

            seed_url = normalize_url(raw_url)
            if seed_url in visited_urls:
                continue

            seed_result = fetch_and_parse(session, seed_url)
            visited_urls.add(seed_url)
            all_rows.extend(
                build_rows(seed_url, seed_url, "seed", seed_result, seen_rows, existing_by_key)
            )

            subpages_to_follow = [
                sub_url for sub_url in seed_result["subpages"] if sub_url not in visited_urls
            ]

            if subpages_to_follow or index < len(urls) - 1:
                time.sleep(DELAY_SECONDS)

            for sub_index, sub_url in enumerate(subpages_to_follow):
                visited_urls.add(sub_url)
                sub_result = fetch_and_parse(session, sub_url)
                all_rows.extend(
                    build_rows(
                        seed_url,
                        sub_url,
                        "discovered_contact_about",
                        sub_result,
                        seen_rows,
                        existing_by_key,
                    )
                )

                is_last_subpage = sub_index == len(subpages_to_follow) - 1
                if not is_last_subpage or index < len(urls) - 1:
                    time.sleep(DELAY_SECONDS)

    # Keep any existing rows that were not part of this run's seed set
    for r in existing_rows:
        key = (r.get("seed_url", ""), r.get("scraped_url", ""), r.get("emails_found", ""))
        if key not in seen_rows:
            seen_rows.add(key)
            all_rows.append({col: r.get(col, "") for col in CSV_FIELDNAMES})

    return all_rows


def save_to_csv(rows: list[dict], filename: str = OUTPUT_CSV) -> None:
    """Write lead rows to a UTF-8 CSV file."""
    with open(filename, mode="w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=CSV_FIELDNAMES)
        writer.writeheader()
        writer.writerows(rows)


def append_draft_csv(draft: dict, filename: str = DRAFTS_CSV) -> None:
    """Append a draft reply row to reply_drafts.csv."""
    file_exists = os.path.isfile(filename) and os.path.getsize(filename) > 0
    with open(filename, mode="a", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=DRAFT_FIELDNAMES)
        if not file_exists:
            writer.writeheader()
        writer.writerow({field: draft.get(field, "") for field in DRAFT_FIELDNAMES})


def infer_company_label(row: dict) -> str:
    """Derive a clean company/domain label from seed_url."""
    host = (urlparse(row.get("seed_url", "")).netloc or "").lower().removeprefix("www.")
    if not host:
        return "your business"
    root = host.split(".")[0]
    return root.replace("-", " ").title() if root else host


def build_cold_email(row: dict) -> EmailMessage:
    """Build a plain-text cold outreach email from Sanche Solutions."""
    company_label = infer_company_label(row)
    recipient = row["emails_found"].strip()
    website = row.get("seed_url", "")

    msg = EmailMessage()
    msg["From"] = f"{SENDER_NAME} <{EMAIL_USER}>"
    msg["To"] = recipient
    msg["Subject"] = f"B2B support for {company_label} — {COMPANY_NAME}"

    body = f"""Hi {company_label} team,

I visited {website} and wanted to reach out from {COMPANY_NAME} regarding {DEFAULT_PITCH}.

We help businesses strengthen their operations, positioning, and hiring/proposal materials—including contractor capability statements, bid proposal templates, and candidate/team resumes—without heavy overhead.

If {DEFAULT_PITCH} is something {company_label} is looking to streamline or improve, I'd be happy to send over a quick sample or overview tailored to your team.

Best regards,
{SENDER_NAME}
{COMPANY_NAME}
https://sanchesolutions.ca
{EMAIL_USER}
{MAILING_ADDRESS}

To opt out of future emails from {COMPANY_NAME}, reply with "UNSUBSCRIBE" or email {EMAIL_USER}.
"""
    msg.set_content(body)
    return msg


def build_followup_email(row: dict) -> EmailMessage:
    """Build a plain-text scheduled follow-up email from Sanche Solutions."""
    company_label = infer_company_label(row)
    recipient = row["emails_found"].strip()

    msg = EmailMessage()
    msg["From"] = f"{SENDER_NAME} <{EMAIL_USER}>"
    msg["To"] = recipient
    msg["Subject"] = f"Quick follow-up for {company_label} — {COMPANY_NAME}"

    body = f"""Hi {company_label} team,

I'm following up briefly on my note from {COMPANY_NAME} about {DEFAULT_PITCH}.

Whether you need clear B2B capability statements, proposal templates, or polished resumes/hiring support, I can put together a short example relevant to {company_label} if helpful.

If this isn't a priority for {company_label} right now, no need to reply—or send "UNSUBSCRIBE" and I won't follow up again.

Best regards,
{SENDER_NAME}
{COMPANY_NAME}
https://sanchesolutions.ca
{EMAIL_USER}
{MAILING_ADDRESS}

To opt out of future emails from {COMPANY_NAME}, reply with "UNSUBSCRIBE" or email {EMAIL_USER}.
"""
    msg.set_content(body)
    return msg


def send_cold_outreach(rows: list[dict]) -> None:
    """Send cold outreach emails to eligible 'new' leads."""
    if not ENABLE_OUTREACH:
        print("Outreach sending is OFF (set ENABLE_OUTREACH=true to send emails).")
        return

    if not EMAIL_PASS:
        raise ValueError("EMAIL_PASS environment variable is required when ENABLE_OUTREACH=true.")

    already_contacted = {
        r["emails_found"].strip().lower()
        for r in rows
        if r.get("emails_found")
        and (
            r.get("outreach_status", "").startswith("sent_")
            or r.get("outreach_status", "").startswith("followed_up_")
            or bool((r.get("initial_sent_at") or "").strip())
        )
    }
    opted_out_emails = {
        r["emails_found"].strip().lower()
        for r in rows
        if r.get("emails_found") and r.get("opted_out", "").strip().lower() == "yes"
    }

    sent_count = 0
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(EMAIL_USER, EMAIL_PASS)

        for row in rows:
            if sent_count >= MAX_EMAILS_PER_RUN:
                break

            addr = (row.get("emails_found") or "").strip().lower()
            if not addr or not is_valid_email(addr):
                continue
            if addr in opted_out_emails or row.get("opted_out", "").strip().lower() == "yes":
                row["outreach_status"] = "opted_out"
                continue
            if addr in already_contacted:
                continue
            if row.get("outreach_status", "").strip().lower() != "new":
                continue

            msg = build_cold_email(row)
            server.send_message(msg)
            now_dt = datetime.now()
            now_str = now_dt.isoformat(timespec="seconds")
            row["outreach_status"] = f"sent_{now_dt.strftime('%Y-%m-%d')}"
            row["initial_sent_at"] = now_str
            row["last_updated"] = now_str
            already_contacted.add(addr)
            sent_count += 1
            print(f"Sent outreach to {addr} ({row.get('seed_url', '')})")

            if sent_count < MAX_EMAILS_PER_RUN:
                time.sleep(OUTREACH_DELAY_SECONDS)

    print(f"Outreach run complete. Sent {sent_count} email(s).")


def send_scheduled_followups(rows: list[dict]) -> None:
    """Send scheduled follow-ups to leads past FOLLOWUP_DELAY_DAYS that haven't replied or opted out."""
    if not ENABLE_FOLLOWUP:
        print("Follow-up sending is OFF (set ENABLE_FOLLOWUP=true to send follow-ups).")
        return

    if not EMAIL_PASS:
        raise ValueError("EMAIL_PASS environment variable is required when ENABLE_FOLLOWUP=true.")

    opted_out_or_replied = {
        r["emails_found"].strip().lower()
        for r in rows
        if r.get("emails_found")
        and (
            r.get("opted_out", "").strip().lower() == "yes"
            or r.get("outreach_status", "").strip().lower() in ("replied", "opted_out")
        )
    }

    already_followed_up = {
        r["emails_found"].strip().lower()
        for r in rows
        if r.get("emails_found")
        and (
            bool((r.get("followup_sent_at") or "").strip())
            or r.get("outreach_status", "").strip().startswith("followed_up_")
        )
    }

    cutoff = datetime.now() - timedelta(days=FOLLOWUP_DELAY_DAYS)
    sent_count = 0

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(EMAIL_USER, EMAIL_PASS)

        for row in rows:
            if sent_count >= MAX_FOLLOWUPS_PER_RUN:
                break

            addr = (row.get("emails_found") or "").strip().lower()
            if not addr or not is_valid_email(addr):
                continue
            if addr in opted_out_or_replied or row.get("opted_out", "").strip().lower() == "yes":
                continue
            if addr in already_followed_up:
                continue

            status_val = (row.get("outreach_status") or "").strip().lower()
            if status_val in ("replied", "opted_out", "new", "no_email"):
                continue

            sent_dt = parse_iso_timestamp(row.get("initial_sent_at", ""))
            if not sent_dt and status_val.startswith("sent_"):
                sent_dt = parse_iso_timestamp(status_val.removeprefix("sent_"))

            if not sent_dt or sent_dt > cutoff:
                continue

            msg = build_followup_email(row)
            server.send_message(msg)
            now_dt = datetime.now()
            now_str = now_dt.isoformat(timespec="seconds")
            row["followup_sent_at"] = now_str
            row["outreach_status"] = f"followed_up_{now_dt.strftime('%Y-%m-%d')}"
            row["last_updated"] = now_str
            already_followed_up.add(addr)
            sent_count += 1
            print(f"Sent follow-up to {addr} ({row.get('seed_url', '')})")

            if sent_count < MAX_FOLLOWUPS_PER_RUN:
                time.sleep(OUTREACH_DELAY_SECONDS)

    print(f"Follow-up run complete. Sent {sent_count} follow-up email(s).")


def build_draft_reply(incoming_text: str) -> str:
    """Generate a draft reply for human review (never auto-sends)."""
    lower = (incoming_text or "").lower()
    if any(k in lower for k in ["unsubscribe", "remove me", "opt out", "stop emailing"]):
        return (
            f"Hello,\n\n"
            f"Confirmed—you have been removed from future outreach from {COMPANY_NAME}.\n\n"
            f"Best regards,\n{SENDER_NAME}\n{COMPANY_NAME}"
        )
    return (
        f"Hello,\n\n"
        f"Thanks for getting back to {COMPANY_NAME}. I'd be glad to share more details "
        f"or set up a brief call at a time that works for you.\n\n"
        f"Best regards,\n{SENDER_NAME}\n{COMPANY_NAME}"
    )


def extract_email_body_text(msg: email.message.Message) -> str:
    """Extract plain text from an email message."""
    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            disposition = (part.get("Content-Disposition") or "").lower()
            if content_type == "text/plain" and "attachment" not in disposition:
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    return payload.decode(charset, errors="replace")
        return ""
    payload = msg.get_payload(decode=True)
    if not payload:
        return ""
    charset = msg.get_content_charset() or "utf-8"
    return payload.decode(charset, errors="replace")


def check_replies_imap(rows: list[dict]) -> None:
    """Check unseen inbox messages for replies or opt-outs from known leads."""
    if not ENABLE_REPLY_CHECK:
        print("Reply checking is OFF (set ENABLE_REPLY_CHECK=true to check replies).")
        return

    if not EMAIL_PASS:
        raise ValueError("EMAIL_PASS environment variable is required when ENABLE_REPLY_CHECK=true.")

    lead_rows_by_email: dict[str, list[dict]] = {}
    for row in rows:
        addr = (row.get("emails_found") or "").strip().lower()
        if addr:
            lead_rows_by_email.setdefault(addr, []).append(row)

    now_str = datetime.now().isoformat(timespec="seconds")

    with imaplib.IMAP4_SSL(IMAP_HOST) as mail:
        mail.login(EMAIL_USER, EMAIL_PASS)
        mail.select("INBOX")
        status, data = mail.search(None, "UNSEEN")
        if status != "OK" or not data or not data[0]:
            print("No unseen messages found.")
            return

        for msg_id in data[0].split():
            res, msg_data = mail.fetch(msg_id, "(RFC822)")
            if res != "OK" or not msg_data:
                continue
            raw_msg = email.message_from_bytes(msg_data[0][1])
            from_addr = email.utils.parseaddr(raw_msg.get("From", ""))[1].strip().lower()
            if from_addr not in lead_rows_by_email:
                continue

            subject = raw_msg.get("Subject", "")
            body_text = extract_email_body_text(raw_msg)
            lower_combined = f"{subject}\n{body_text}".lower()
            is_opt_out = any(
                k in lower_combined for k in ["unsubscribe", "remove me", "opt out", "stop emailing"]
            )

            for row in lead_rows_by_email[from_addr]:
                row["last_updated"] = now_str
                if is_opt_out:
                    row["opted_out"] = "yes"
                    row["outreach_status"] = "opted_out"
                elif (row.get("outreach_status") or "").strip().lower() != "opted_out":
                    row["outreach_status"] = "replied"

            append_draft_csv(
                {
                    "detected_at": now_str,
                    "from_email": from_addr,
                    "subject": subject,
                    "incoming_excerpt": " ".join(body_text.split())[:240],
                    "suggested_reply": build_draft_reply(body_text),
                }
            )
            print(f"Processed reply from {from_addr} (opt_out={is_opt_out})")


def main() -> None:
    existing_rows = load_existing_rows(OUTPUT_CSV)
    target_urls = load_target_urls(URLS_FILE)
    rows = scrape_with_subpages(target_urls, existing_rows)

    check_replies_imap(rows)
    send_cold_outreach(rows)
    send_scheduled_followups(rows)

    save_to_csv(rows, OUTPUT_CSV)
    print(f"Saved {len(rows)} row(s) to {OUTPUT_CSV}.")


if __name__ == "__main__":
    main()
