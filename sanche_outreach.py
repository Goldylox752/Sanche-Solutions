
import argparse
import csv
import os
import re
import smtplib
import ssl
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ============================================================
# SANCHE SOLUTIONS - ALBERTA B2B LEAD DATABASE
# Leduc | Nisku | Edmonton
# ============================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

SEEDS_FILE = os.path.join(BASE_DIR, "seeds.csv")
DATABASE_FILE = os.path.join(BASE_DIR, "alberta_businesses.csv")
OPTOUT_FILE = os.path.join(BASE_DIR, "optouts.txt")

MAX_PAGES_PER_SITE = 8
MAX_DEPTH = 2
REQUEST_DELAY = 1.5
FOLLOWUP_DAYS = 7
REQUEST_TIMEOUT = 15

HEADERS = {
    "User-Agent": "SancheSolutionsBusinessResearch/1.0 (contact: sanchesolutions@zohomailcloud.ca)"
}

FIELDS = [
    "business_name",
    "location",
    "industry",
    "website",
    "contact_email",
    "phone",
    "email_verification",
    "seed_url",
    "scraped_url",
    "page_type",
    "scrape_status",
    "links_count",
    "consent_basis",
    "consent_source",
    "consent_notes",
    "outreach_eligible",
    "outreach_status",
    "opted_out",
    "initial_sent_at",
    "followup_sent_at",
    "last_updated",
]

EMAIL_PATTERN = re.compile(
    r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b",
    re.IGNORECASE
)

PHONE_PATTERN = re.compile(
    r"(?:\+?1[\s.-]?)?"
    r"(?:\(?\d{3}\)?[\s.-]?)"
    r"\d{3}[\s.-]?\d{4}"
)

SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_csv(path):
    if not os.path.exists(path):
        return []

    with open(path, newline="", encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def save_database(records):
    with open(DATABASE_FILE, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(records)


def normalize_url(url):
    url = url.strip()
    if not url:
        return ""

    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    return url.rstrip("/")


def domain_of(url):
    return urlparse(url).netloc.lower().removeprefix("www.")


def allowed_url(url, root_domain):
    parsed = urlparse(url)

    return (
        parsed.scheme in ("http", "https")
        and domain_of(url) == root_domain
        and not parsed.path.lower().endswith(
            (".pdf", ".jpg", ".jpeg", ".png", ".zip",
             ".doc", ".docx", ".xls", ".xlsx", ".mp4")
        )
    )


def load_seeds():
    if not os.path.exists(SEEDS_FILE):
        raise FileNotFoundError(
            "Create seeds.csv before running the scraper."
        )

    with open(SEEDS_FILE, newline="", encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def fetch_page(url):
    try:
        response = SESSION.get(
            url,
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True
        )

        response.raise_for_status()

        content_type = response.headers.get("Content-Type", "").lower()

        if "text/html" not in content_type:
            return None, "NON_HTML"

        return response.text, f"OK ({response.status_code})"

    except requests.RequestException as error:
        print(f"[ERROR] {url}: {error}")
        return None, "FAILED"


def extract_business_name(soup, fallback):
    if soup.title and soup.title.string:
        return soup.title.string.strip()[:180]

    heading = soup.find("h1")
    if heading:
        return heading.get_text(" ", strip=True)[:180]

    return fallback


def extract_emails(soup, html):
    found = set(EMAIL_PATTERN.findall(html))

    for link in soup.select('a[href^="mailto:"]'):
        address = link.get("href", "").replace("mailto:", "")
        address = address.split("?")[0].strip()

        if EMAIL_PATTERN.fullmatch(address):
            found.add(address)

    ignored = (
        ".png", ".jpg", ".jpeg", ".gif",
        ".webp", ".svg", ".css", ".js"
    )

    return sorted(
        email.lower()
        for email in found
        if not email.lower().endswith(ignored)
    )


def extract_phone(soup):
    text = soup.get_text(" ", strip=True)
    matches = PHONE_PATTERN.findall(text)

    return matches[0].strip() if matches else ""


def verify_email_format(address):
    if not address or not EMAIL_PATTERN.fullmatch(address):
        return "invalid"

    # Syntax validation only; this does not verify mailbox existence.
    return "format_valid_unconfirmed"


def extract_links(soup, current_url, root_domain):
    links = set()

    for anchor in soup.find_all("a", href=True):
        target = urljoin(current_url, anchor["href"])
        target = target.split("#")[0]

        if allowed_url(target, root_domain):
            links.add(target.rstrip("/"))

    return sorted(links)


def page_type(url):
    path = urlparse(url).path.lower()

    if "contact" in path:
        return "contact"
    if "about" in path:
        return "about"
    if "service" in path:
        return "services"
    if "team" in path:
        return "team"

    return "website"


def load_optouts():
    if not os.path.exists(OPTOUT_FILE):
        return set()

    with open(OPTOUT_FILE, encoding="utf-8") as file:
        return {
            line.strip().lower()
            for line in file
            if line.strip()
        }


def crawl_business(seed):
    website = normalize_url(seed.get("website", ""))
    location = seed.get("location", "").strip()
    industry = seed.get("industry", "").strip()

    consent_basis = seed.get("consent_basis", "").strip()
    consent_source = seed.get("consent_source", "").strip()
    consent_notes = seed.get("consent_notes", "").strip()

    if not website:
        return []

    root_domain = domain_of(website)
    queue = [(website, 0)]
    visited = set()
    records = []

    optouts = load_optouts()

    while queue and len(visited) < MAX_PAGES_PER_SITE:
        url, depth = queue.pop(0)
        url = url.rstrip("/")

        if url in visited:
            continue

        visited.add(url)

        html, status = fetch_page(url)

        if not html:
            continue

        soup = BeautifulSoup(html, "html.parser")

        business_name = extract_business_name(
            soup, root_domain
        )

        emails = extract_emails(soup, html)
        phone = extract_phone(soup)
        links = extract_links(soup, url, root_domain)

        for email_address in emails:

            opted_out = email_address.lower() in optouts

            records.append({
                "business_name": business_name,
                "location": location,
                "industry": industry,
                "website": website,
                "contact_email": email_address,
                "phone": phone,
                "email_verification": verify_email_format(email_address),
                "seed_url": website,
                "scraped_url": url,
                "page_type": page_type(url),
                "scrape_status": status,
                "links_count": len(links),
                "consent_basis": consent_basis,
                "consent_source": consent_source,
                "consent_notes": consent_notes,
                "outreach_eligible": "no",
                "outreach_status": (
                    "OPTED_OUT" if opted_out else "REVIEW_REQUIRED"
                ),
                "opted_out": str(opted_out).lower(),
                "initial_sent_at": "",
                "followup_sent_at": "",
                "last_updated": now(),
            })

        if depth < MAX_DEPTH:
            for link in links:
                if link not in visited:
                    queue.append((link, depth + 1))

        time.sleep(REQUEST_DELAY)

    return records


def merge_records(existing, new_records):
    # One database record per business/email combination.
    indexed = {
        (
            r.get("website", "").lower(),
            r.get("contact_email", "").lower()
        ): r
        for r in existing
    }

    for record in new_records:
        key = (
            record["website"].lower(),
            record["contact_email"].lower()
        )

        if key in indexed:
            old = indexed[key]

            # Preserve outreach history and consent review.
            for field in (
                "consent_basis",
                "consent_source",
                "consent_notes",
                "outreach_eligible",
                "outreach_status",
                "opted_out",
                "initial_sent_at",
                "followup_sent_at",
            ):
                record[field] = old.get(field, record[field])

        indexed[key] = record

    return list(indexed.values())


def scrape_all():
    existing = load_csv(DATABASE_FILE)
    seeds = load_seeds()
    new_records = []

    for seed in seeds:
        print(
            f"\n[SCRAPING] {seed.get('website')} "
            f"| {seed.get('location')}"
        )

        try:
            results = crawl_business(seed)
            new_records.extend(results)
            print(f"[FOUND] {len(results)} email records")

        except Exception as error:
            print(f"[ERROR] {error}")

    database = merge_records(existing, new_records)
    save_database(database)

    print("\nDATABASE UPDATED")
    print(f"Total records: {len(database)}")
    print(f"Output: {DATABASE_FILE}")


def send_email(recipient, subject, body):
    smtp_host = os.getenv("SMTP_HOST")
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    email_user = os.getenv("EMAIL_USER")
    email_pass = os.getenv("EMAIL_PASS")

    if not all((smtp_host, email_user, email_pass)):
        raise RuntimeError("Missing Zoho SMTP environment settings.")

    message = EmailMessage()
    message["From"] = email_user
    message["To"] = recipient
    message["Subject"] = subject

    message["List-Unsubscribe"] = (
        "<mailto:sanchesolutions@zohomailcloud.ca?subject=unsubscribe>"
    )

    message.set_content(body)

    context = ssl.create_default_context()

    with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
        server.ehlo()
        server.starttls(context=context)
        server.ehlo()
        server.login(email_user, email_pass)
        server.send_message(message)


def send_eligible_outreach():
    records = load_csv(DATABASE_FILE)
    optouts = load_optouts()

    for record in records:
        address = record.get("contact_email", "").strip().lower()

        if not address:
            continue

        if address in optouts or record.get("opted_out") == "true":
            continue

        if record.get("outreach_eligible", "").lower() != "yes":
            continue

        if record.get("outreach_status") != "READY":
            continue

        if record.get("email_verification") != "format_valid_unconfirmed":
            continue

        if not record.get("consent_source") or not record.get("consent_notes"):
            continue

        if record.get("initial_sent_at"):
            continue

        business = record.get("business_name", "your company")

        body = f"""Hello,

I'm reaching out from Sanche Solutions.

We are developing a network of Alberta businesses and contractors
to identify relevant subcontracting and business opportunities.

I wanted to ask whether {business} is currently open to discussing
qualified business introductions relevant to your services.

If this isn't relevant, please reply with UNSUBSCRIBE and we will
ensure no further marketing messages are sent.

Sanche Solutions
sanchesolutions@zohomailcloud.ca
https://sanchesolutions.ca/

Business mailing address: [INSERT VALID POSTAL ADDRESS]
"""

        try:
            send_email(
                address,
                "Alberta Business Networking - Sanche Solutions",
                body
            )

            record["initial_sent_at"] = now()
            record["outreach_status"] = "INITIAL_SENT"
            record["last_updated"] = now()

            print(f"[SENT] {address}")
            time.sleep(3)

        except Exception as error:
            print(f"[SEND FAILED] {address}: {error}")

    save_database(records)


def send_followups():
    records = load_csv(DATABASE_FILE)
    optouts = load_optouts()

    current = datetime.now(timezone.utc)

    for record in records:
        address = record.get("contact_email", "").lower()

        if not address or address in optouts:
            continue

        if record.get("opted_out") == "true":
            continue

        if record.get("outreach_status") != "INITIAL_SENT":
            continue

        if record.get("followup_sent_at"):
            continue

        try:
            sent = datetime.fromisoformat(
                record["initial_sent_at"]
            )

            if sent.tzinfo is None:
                sent = sent.replace(tzinfo=timezone.utc)

        except (ValueError, TypeError):
            continue

        if current - sent < timedelta(days=FOLLOWUP_DAYS):
            continue

        body = f"""Hello,

I'm following up on my previous message from Sanche Solutions.

If your company is interested in relevant Alberta business
introductions, I'd be happy to discuss further.

If you aren't interested, please reply UNSUBSCRIBE.

Sanche Solutions
sanchesolutions@zohomailcloud.ca
https://sanchesolutions.ca/

Business mailing address: [INSERT VALID POSTAL ADDRESS]
"""

        try:
            send_email(
                address,
                "Following Up - Sanche Solutions",
                body
            )

            record["followup_sent_at"] = now()
            record["outreach_status"] = "FOLLOWUP_SENT"
            record["last_updated"] = now()

            print(f"[FOLLOW-UP] {address}")
            time.sleep(3)

        except Exception as error:
            print(f"[FOLLOW-UP FAILED] {address}: {error}")

    save_database(records)


def report():
    records = load_csv(DATABASE_FILE)

    print("\nSANCHE SOLUTIONS - DATABASE REPORT")
    print("=" * 42)

    for city in ("Leduc", "Nisku", "Edmonton"):
        matching = [
            r for r in records
            if r.get("location", "").lower() == city.lower()
        ]

        print(f"{city}: {len(matching)} records")

    print(f"\nTotal records: {len(records)}")
    print(
        "Unique businesses:",
        len({r.get("website") for r in records if r.get("website")})
    )
    print(
        "Outreach eligible:",
        sum(r.get("outreach_eligible") == "yes" for r in records)
    )
    print(
        "Initial emails sent:",
        sum(bool(r.get("initial_sent_at")) for r in records)
    )
    print(
        "Follow-ups sent:",
        sum(bool(r.get("followup_sent_at")) for r in records)
    )
    print(
        "Opt-outs:",
        sum(r.get("opted_out") == "true" for r in records)
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Sanche Solutions Alberta B2B workflow"
    )

    parser.add_argument(
        "action",
        choices=["scrape", "send", "followup", "report"]
    )

    args = parser.parse_args()

    if args.action == "scrape":
        scrape_all()
    elif args.action == "send":
        send_eligible_outreach()
    elif args.action == "followup":
        send_followups()
    elif args.action == "report":
        report()
