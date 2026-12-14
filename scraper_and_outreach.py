
import csv
import email
import imaplib
import os
import re
import smtplib
import ssl
import time

from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import parseaddr
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup


# --------------------------------------------------
# SANche SOLUTIONS CONFIGURATION
# --------------------------------------------------

DEFAULT_TARGET_URLS = [
    "https://example.com",
    "https://example.org",
]

URLS_FILE = "urls.txt"
OUTPUT_CSV = "leads_output.csv"
DRAFTS_CSV = "reply_drafts.csv"

REQUEST_TIMEOUT = 15
DELAY_SECONDS = 2
MAX_SUBPAGES_PER_SEED = 4

ENABLE_OUTREACH = os.getenv("ENABLE_OUTREACH", "false").lower() == "true"
ENABLE_REPLY_CHECK = os.getenv("ENABLE_REPLY_CHECK", "false").lower() == "true"
ENABLE_FOLLOWUP = os.getenv("ENABLE_FOLLOWUP", "false").lower() == "true"

FOLLOWUP_DELAY_DAYS = int(os.getenv("FOLLOWUP_DELAY_DAYS", "4"))
MAX_FOLLOWUPS_PER_RUN = int(os.getenv("MAX_FOLLOWUPS_PER_RUN", "10"))
MAX_EMAILS_PER_RUN = int(os.getenv("MAX_EMAILS_PER_RUN", "10"))
OUTREACH_DELAY_SECONDS = int(os.getenv("OUTREACH_DELAY_SECONDS", "25"))

# Zoho Canada account configuration
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.zohocloud.ca")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))

IMAP_HOST = os.getenv("IMAP_HOST", "imappro.zoho.com")
IMAP_PORT = int(os.getenv("IMAP_PORT", "993"))

EMAIL_USER = os.getenv(
    "EMAIL_USER",
    "sanchesolutions@zohomailcloud.ca"
)
EMAIL_PASS = os.getenv("EMAIL_PASS", "")

SENDER_NAME = os.getenv("SENDER_NAME", "Sanche Solutions")
COMPANY_NAME = os.getenv("COMPANY_NAME", "Sanche Solutions")
MAILING_ADDRESS = os.getenv("MAILING_ADDRESS", "")

DEFAULT_PITCH = os.getenv(
    "DEFAULT_PITCH",
    "B2B business support"
)

WEBSITE = "https://sanchesolutions.ca"

TARGET_KEYWORDS = ("contact", "about")

EMAIL_REGEX = re.compile(
    r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"
)

IGNORED_EMAIL_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg",
    ".webp", ".css", ".js", ".woff", ".woff2"
)

HEADERS = {
    "User-Agent": "SancheSolutionsLeadResearch/1.0"
}

CSV_FIELDNAMES = [
    "seed_url",
    "scraped_url",
    "page_type",
    "scrape_status",
    "emails_found",
    "links_count",
    "sample_links",
    "consent_basis",
    "consent_source",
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


# --------------------------------------------------
# GENERAL HELPERS
# --------------------------------------------------

def now_string():
    return datetime.now().isoformat(timespec="seconds")


def normalize_url(url):
    url = url.strip()

    if not url:
        return ""

    if not urlparse(url).scheme:
        url = "https://" + url

    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""

    return parsed._replace(fragment="").geturl()


def load_target_urls():
    if os.path.isfile(URLS_FILE):
        with open(URLS_FILE, encoding="utf-8") as handle:
            urls = [
                normalize_url(line)
                for line in handle
                if line.strip() and not line.strip().startswith("#")
            ]

        urls = [url for url in urls if url]

        if urls:
            return list(dict.fromkeys(urls))

    return DEFAULT_TARGET_URLS


def is_valid_email(address):
    address = (address or "").strip().lower()

    if len(address) < 6 or len(address) > 254:
        return False

    if address.endswith(IGNORED_EMAIL_EXTENSIONS):
        return False

    if address.startswith((
        "noreply@", "no-reply@",
        "donotreply@", "do-not-reply@"
    )):
        return False

    return bool(EMAIL_REGEX.fullmatch(address))


def is_same_domain(url_a, url_b):
    host_a = urlparse(url_a).netloc.lower().removeprefix("www.")
    host_b = urlparse(url_b).netloc.lower().removeprefix("www.")

    return bool(host_a) and host_a == host_b


def is_contact_or_about_link(url, text):
    path = urlparse(url).path.lower()
    text = (text or "").lower()

    return any(word in path or word in text for word in TARGET_KEYWORDS)


def parse_timestamp(value):
    if not value:
        return None

    try:
        return datetime.fromisoformat(value)
    except ValueError:
        try:
            return datetime.strptime(value[:10], "%Y-%m-%d")
        except ValueError:
            return None


# --------------------------------------------------
# WEBSITE SCRAPER
# --------------------------------------------------

def extract_from_html(base_url, html):
    soup = BeautifulSoup(html, "html.parser")

    emails = set()
    links = set()
    subpages = []

    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        label = tag.get_text(" ", strip=True)

        if href.lower().startswith("mailto:"):
            raw = href.split(":", 1)[1].split("?", 1)[0]

            for address in re.split(r"[,;]", raw):
                address = address.strip().lower()

                if is_valid_email(address):
                    emails.add(address)

            continue

        if not href or href.lower().startswith((
            "#", "javascript:", "tel:", "sms:"
        )):
            continue

        absolute = normalize_url(urljoin(base_url, href))

        if not absolute:
            continue

        links.add(absolute)

        if (
            absolute != base_url
            and is_same_domain(base_url, absolute)
            and is_contact_or_about_link(absolute, label)
            and absolute not in subpages
        ):
            subpages.append(absolute)

    visible_text = soup.get_text(" ", strip=True)

    for address in EMAIL_REGEX.findall(visible_text):
        address = address.strip(".,;:!?()[]<>\"'").lower()

        if is_valid_email(address):
            emails.add(address)

    return (
        sorted(emails),
        sorted(links),
        subpages[:MAX_SUBPAGES_PER_SEED],
    )


def fetch_and_parse(session, url):
    try:
        response = session.get(url, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()

        content_type = response.headers.get("Content-Type", "").lower()

        if "html" not in content_type:
            return {
                "status": "Skipped: not HTML",
                "emails": [],
                "links": [],
                "subpages": [],
            }

        emails, links, subpages = extract_from_html(
            response.url,
            response.text
        )

        return {
            "status": f"OK ({response.status_code})",
            "emails": emails,
            "links": links,
            "subpages": subpages,
        }

    except requests.RequestException as exc:
        print(f"Scrape error for {url}: {type(exc).__name__}")

        return {
            "status": f"Error: {type(exc).__name__}",
            "emails": [],
            "links": [],
            "subpages": [],
        }


# --------------------------------------------------
# CSV STORAGE
# --------------------------------------------------

def load_existing_rows():
    if not os.path.isfile(OUTPUT_CSV):
        return []

    with open(OUTPUT_CSV, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def save_to_csv(rows):
    with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=CSV_FIELDNAMES
        )
        writer.writeheader()
        writer.writerows(rows)


def append_draft_csv(draft):
    exists = os.path.isfile(DRAFTS_CSV) and os.path.getsize(DRAFTS_CSV) > 0

    with open(DRAFTS_CSV, "a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=DRAFT_FIELDNAMES
        )

        if not exists:
            writer.writeheader()

        writer.writerow({
            field: draft.get(field, "")
            for field in DRAFT_FIELDNAMES
        })


def scrape_with_subpages(urls, existing_rows):
    existing = {
        (
            row.get("seed_url", ""),
            row.get("scraped_url", ""),
            row.get("emails_found", ""),
        ): row
        for row in existing_rows
    }

    results = []
    visited = set()
    seen = set()

    with requests.Session() as session:
        session.headers.update(HEADERS)

        for seed in urls:
            seed = normalize_url(seed)

            if not seed or seed in visited:
                continue

            visited.add(seed)

            pages = [(seed, "seed")]

            seed_result = fetch_and_parse(session, seed)

            for subpage in seed_result["subpages"]:
                if subpage not in visited:
                    pages.append((subpage, "discovered_contact_about"))

            for page_index, (page_url, page_type) in enumerate(pages):
                if page_index == 0:
                    result = seed_result
                else:
                    visited.add(page_url)
                    time.sleep(DELAY_SECONDS)
                    result = fetch_and_parse(session, page_url)

                found_emails = result["emails"] or [""]

                for address in found_emails:
                    key = (seed, page_url, address)

                    if key in seen:
                        continue

                    seen.add(key)
                    previous = existing.get(key, {})

                    results.append({
                        "seed_url": seed,
                        "scraped_url": page_url,
                        "page_type": page_type,
                        "scrape_status": result["status"],
                        "emails_found": address,
                        "links_count": len(result["links"]),
                        "sample_links": " | ".join(result["links"][:10]),
                        "consent_basis": previous.get("consent_basis", ""),
                        "consent_source": previous.get("consent_source", ""),
                        "outreach_status": previous.get(
                            "outreach_status",
                            "new" if address else "no_email"
                        ),
                        "opted_out": previous.get("opted_out", "no"),
                        "initial_sent_at": previous.get("initial_sent_at", ""),
                        "followup_sent_at": previous.get("followup_sent_at", ""),
                        "last_updated": previous.get("last_updated") or now_string(),
                    })

            time.sleep(DELAY_SECONDS)

    # Preserve historical records that were not scraped this time.
    for key, row in existing.items():
        if key not in seen:
            results.append({
                field: row.get(field, "")
                for field in CSV_FIELDNAMES
            })

    return results


# --------------------------------------------------
# EMAIL CONTENT
# --------------------------------------------------

def infer_company_label(row):
    host = urlparse(row.get("seed_url", "")).netloc.lower()
    host = host.removeprefix("www.")

    if not host:
        return "your business"

    return host.split(".")[0].replace("-", " ").title()


def build_cold_email(row):
    company = infer_company_label(row)

    message = EmailMessage()
    message["From"] = f"{SENDER_NAME} <{EMAIL_USER}>"
    message["To"] = row["emails_found"].strip()
    message["Subject"] = f"B2B support for {company} — {COMPANY_NAME}"

    body = f"""Hello {company} team,

I'm reaching out from {COMPANY_NAME} regarding {DEFAULT_PITCH}.

We provide business support including contractor capability statements,
bid proposal templates, professional resumes, and related business
documentation.

If this is relevant to your business, I'd be happy to provide a brief
overview.

Best regards,

{SENDER_NAME}
{COMPANY_NAME}
{WEBSITE}
{EMAIL_USER}
{MAILING_ADDRESS}

To stop receiving emails from us, reply with UNSUBSCRIBE.
"""

    message.set_content(body)
    return message


def build_followup_email(row):
    company = infer_company_label(row)

    message = EmailMessage()
    message["From"] = f"{SENDER_NAME} <{EMAIL_USER}>"
    message["To"] = row["emails_found"].strip()
    message["Subject"] = f"Follow-up — {COMPANY_NAME}"

    message.set_content(f"""Hello {company} team,

I'm following up on my previous message about {DEFAULT_PITCH}.

If this is relevant to your business, I'd be happy to provide more
information.

If you are not interested, reply with UNSUBSCRIBE and I will not
contact you again.

Best regards,

{SENDER_NAME}
{COMPANY_NAME}
{WEBSITE}
{EMAIL_USER}
{MAILING_ADDRESS}
""")

    return message


# --------------------------------------------------
# ZOHO SMTP SSL CONNECTION
# --------------------------------------------------

def smtp_connection():
    if not EMAIL_USER or not EMAIL_PASS:
        raise ValueError("EMAIL_USER and EMAIL_PASS must be configured.")

    context = ssl.create_default_context()

    server = smtplib.SMTP_SSL(
        SMTP_HOST,
        SMTP_PORT,
        timeout=30,
        context=context
    )

    server.login(EMAIL_USER, EMAIL_PASS)

    return server


# --------------------------------------------------
# OUTREACH
# --------------------------------------------------

def has_documented_consent(row):
    """
    Require a recorded consent basis and source before sending.
    A public email address alone is not proof of consent.
    """
    basis = (row.get("consent_basis") or "").strip()
    source = (row.get("consent_source") or "").strip()

    return bool(basis and source)


def send_cold_outreach(rows):
    if not ENABLE_OUTREACH:
        print("Outreach is OFF.")
        return

    already_contacted = {
        row["emails_found"].strip().lower()
        for row in rows
        if row.get("emails_found")
        and row.get("initial_sent_at")
    }

    opted_out = {
        row["emails_found"].strip().lower()
        for row in rows
        if row.get("emails_found")
        and row.get("opted_out", "").lower() == "yes"
    }

    eligible = []

    for row in rows:
        address = (row.get("emails_found") or "").strip().lower()

        if not is_valid_email(address):
            continue

        if address in already_contacted or address in opted_out:
            continue

        if row.get("outreach_status", "").lower() != "new":
            continue

        if not has_documented_consent(row):
            row["outreach_status"] = "review_required"
            continue

        eligible.append(row)

    if not eligible:
        print("No eligible, consent-documented outreach records.")
        return

    sent = 0

    with smtp_connection() as server:
        for row in eligible:
            if sent >= MAX_EMAILS_PER_RUN:
                break

            address = row["emails_found"].strip().lower()

            try:
                server.send_message(build_cold_email(row))

                timestamp = now_string()
                row["outreach_status"] = (
                    f"sent_{datetime.now().strftime('%Y-%m-%d')}"
                )
                row["initial_sent_at"] = timestamp
                row["last_updated"] = timestamp

                already_contacted.add(address)
                sent += 1

                print(f"Sent email to {address}")

            except (smtplib.SMTPException, OSError) as exc:
                print(f"Email failed for {address}: {type(exc).__name__}")
                row["outreach_status"] = "send_error"

            if sent < MAX_EMAILS_PER_RUN:
                time.sleep(OUTREACH_DELAY_SECONDS)

    print(f"Outreach completed. Sent: {sent}")


# --------------------------------------------------
# IMAP REPLY AND UNSUBSCRIBE CHECKING
# --------------------------------------------------

def check_replies(rows):
    if not ENABLE_REPLY_CHECK:
        print("Reply checking is OFF.")
        return

    if not EMAIL_PASS:
        raise ValueError("EMAIL_PASS is required for reply checking.")

    sent_addresses = {
        row["emails_found"].strip().lower()
        for row in rows
        if row.get("emails_found") and row.get("initial_sent_at")
    }

    if not sent_addresses:
        print("No previously contacted addresses to check.")
        return

    context = ssl.create_default_context()

    with imaplib.IMAP4_SSL(
        IMAP_HOST,
        IMAP_PORT,
        ssl_context=context
    ) as mailbox:

        mailbox.login(EMAIL_USER, EMAIL_PASS)
        mailbox.select("INBOX")

        status, data = mailbox.search(None, "ALL")

        if status != "OK":
            print("Could not search the inbox.")
            return

        message_ids = data[0].split()

        for message_id in message_ids[-500:]:
            status, message_data = mailbox.fetch(
                message_id,
                "(RFC822)"
            )

            if status != "OK":
                continue

            raw_email = message_data[0][1]
            message = email.message_from_bytes(raw_email)

            sender = parseaddr(message.get("From", ""))[1].lower()

            if sender not in sent_addresses:
                continue

            body_parts = []

            if message.is_multipart():
                for part in message.walk():
                    if part.get_content_type() == "text/plain":
                        payload = part.get_payload(decode=True)

                        if payload:
                            body_parts.append(
                                payload.decode(
                                    part.get_content_charset() or "utf-8",
                                    errors="replace"
                                )
                            )
            else:
                payload = message.get_payload(decode=True)

                if payload:
                    body_parts.append(
                        payload.decode(
                            message.get_content_charset() or "utf-8",
                            errors="replace"
                        )
                    )

            body = "\n".join(body_parts)
            subject = message.get("Subject", "")

            matching_rows = [
                row for row in rows
                if row.get("emails_found", "").strip().lower() == sender
            ]

            for row in matching_rows:
                if "unsubscribe" in body.lower():
                    row["opted_out"] = "yes"
                    row["outreach_status"] = "opted_out"
                    row["last_updated"] = now_string()
                    print(f"Opt-out recorded for {sender}")

                elif row.get("outreach_status") != "opted_out":
                    row["outreach_status"] = "replied"
                    row["last_updated"] = now_string()

                    append_draft_csv({
                        "detected_at": now_string(),
                        "from_email": sender,
                        "subject": subject,
                        "incoming_excerpt": body[:500],
                        "suggested_reply": (
                            "Thank you for your response. "
                            "I'll review your message and get back to you."
                        ),
                    })

                    print(f"Reply detected from {sender}")

        mailbox.logout()


# --------------------------------------------------
# SCHEDULED FOLLOW-UPS
# --------------------------------------------------

def send_scheduled_followups(rows):
    if not ENABLE_FOLLOWUP:
        print("Follow-up sending is OFF.")
        return

    cutoff = datetime.now() - timedelta(days=FOLLOWUP_DELAY_DAYS)

    eligible = []

    for row in rows:
        address = (row.get("emails_found") or "").strip().lower()

        if not is_valid_email(address):
            continue

        if row.get("opted_out", "").lower() == "yes":
            continue

        if row.get("outreach_status", "").lower() in (
            "replied", "opted_out"
        ):
            continue

        if row.get("followup_sent_at"):
            continue

        if not has_documented_consent(row):
            continue

        sent_at = parse_timestamp(row.get("initial_sent_at", ""))

        if not sent_at or sent_at > cutoff:
            continue

        eligible.append(row)

    if not eligible:
        print("No eligible follow-ups.")
        return

    sent = 0

    with smtp_connection() as server:
        for row in eligible:
            if sent >= MAX_FOLLOWUPS_PER_RUN:
                break

            address = row["emails_found"].strip().lower()

            try:
                server.send_message(build_followup_email(row))

                timestamp = now_string()
                row["followup_sent_at"] = timestamp
                row["outreach_status"] = (
                    f"followed_up_{datetime.now().strftime('%Y-%m-%d')}"
                )
                row["last_updated"] = timestamp

                sent += 1
                print(f"Follow-up sent to {address}")

            except (smtplib.SMTPException, OSError) as exc:
                print(f"Follow-up failed for {address}: {type(exc).__name__}")

            if sent < MAX_FOLLOWUPS_PER_RUN:
                time.sleep(OUTREACH_DELAY_SECONDS)

    print(f"Follow-up run completed. Sent: {sent}")


# --------------------------------------------------
# MAIN
# --------------------------------------------------

def main():
    print("====================================")
    print("Sanche Solutions Lead Research")
    print("====================================")

    urls = load_target_urls()

    print(f"Target websites: {len(urls)}")

    existing_rows = load_existing_rows()

    rows = scrape_with_subpages(urls, existing_rows)

    print(f"Lead records collected: {len(rows)}")

    if ENABLE_REPLY_CHECK:
        check_replies(rows)

    send_cold_outreach(rows)
    send_scheduled_followups(rows)

    save_to_csv(rows)

    print("====================================")
    print(f"Saved results to {OUTPUT_CSV}")
    print("Process completed.")
    print("====================================")


if __name__ == "__main__":
    main()
