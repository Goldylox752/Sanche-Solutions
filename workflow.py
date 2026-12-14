import argparse
import csv
import os
import re
import smtplib
import ssl
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# ============================================================
# SANCHE SOLUTIONS - ALBERTA B2B LEAD DATABASE WORKFLOW
# Leduc | Nisku | Edmonton
# ============================================================

BASE_DIR = Path(__file__).resolve().parent

SEEDS_FILE = Path(os.getenv("SEEDS_FILE", BASE_DIR / "seeds.csv"))
DATABASE_FILE = Path(os.getenv("DATABASE_FILE", BASE_DIR / "alberta_businesses.csv"))
OPTOUT_FILE = Path(os.getenv("OPTOUT_FILE", BASE_DIR / "optouts.txt"))

MAX_PAGES_PER_SITE = int(os.getenv("MAX_PAGES_PER_SITE", "8"))
MAX_DEPTH = int(os.getenv("MAX_DEPTH", "2"))
REQUEST_DELAY = float(os.getenv("REQUEST_DELAY", "1.5"))
SEND_DELAY = float(os.getenv("SEND_DELAY", "3.0"))
FOLLOWUP_DAYS = int(os.getenv("FOLLOWUP_DAYS", "7"))
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "15"))

SENDER_EMAIL = os.getenv("EMAIL_USER", "sanchesolutions@zohomailcloud.ca")
MAILING_ADDRESS = os.getenv("BUSINESS_MAILING_ADDRESS", "[INSERT VALID POSTAL ADDRESS]")

HEADERS = {
    "User-Agent": f"SancheSolutionsBusinessResearch/1.1 (contact: {SENDER_EMAIL})"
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
    re.IGNORECASE,
)

PHONE_PATTERN = re.compile(
    r"(?:\+?1[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}"
)

IGNORED_EMAIL_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".css",
    ".js",
)

IGNORED_URL_EXTENSIONS = (
    ".pdf",
    ".jpg",
    ".jpeg",
    ".png",
    ".zip",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".mp4",
)

SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_optouts() -> set[str]:
    if not OPTOUT_FILE.exists():
        return set()

    return {
        line.strip().lower()
        for line in OPTOUT_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }


def apply_optouts(records: list[dict[str, str]], optouts: set[str]) -> list[dict[str, str]]:
    for row in records:
        email = row.get("contact_email", "").strip().lower()
        if email and email in optouts:
            row["opted_out"] = "true"
            row["outreach_eligible"] = "no"
            if row.get("outreach_status") in ("", "REVIEW_REQUIRED", "READY"):
                row["outreach_status"] = "OPTED_OUT"
    return records


def load_database(optouts: set[str] | None = None) -> list[dict[str, str]]:
    if not DATABASE_FILE.exists():
        return []

    with DATABASE_FILE.open(newline="", encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))

    if optouts is not None:
        rows = apply_optouts(rows, optouts)

    return rows


def save_database(records: list[dict[str, str]]) -> None:
    tmp_file = DATABASE_FILE.with_suffix(".csv.tmp")
    with tmp_file.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)
    os.replace(tmp_file, DATABASE_FILE)


def normalize_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned:
        return ""
    if not cleaned.startswith(("http://", "https://")):
        cleaned = "https://" + cleaned
    return cleaned.rstrip("/")


def domain_of(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def allowed_url(url: str, root_domain: str) -> bool:
    parsed = urlparse(url)
    return (
        parsed.scheme in ("http", "https")
        and domain_of(url) == root_domain
        and not parsed.path.lower().endswith(IGNORED_URL_EXTENSIONS)
    )


def load_seeds() -> list[dict[str, str]]:
    if not SEEDS_FILE.exists():
        raise FileNotFoundError(f"Missing seed file: {SEEDS_FILE}")

    with SEEDS_FILE.open(newline="", encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def fetch_page(url: str) -> tuple[str | None, str]:
    try:
        response = SESSION.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        response.raise_for_status()

        content_type = response.headers.get("Content-Type", "").lower()
        if "text/html" not in content_type:
            return None, "NON_HTML"

        return response.text, f"OK ({response.status_code})"
    except requests.RequestException as error:
        print(f"[ERROR] {url}: {error}")
        return None, "FAILED"


def extract_business_name(soup: BeautifulSoup, fallback: str) -> str:
    if soup.title and soup.title.string:
        title_text = soup.title.string.strip()
        if title_text:
            return title_text[:180]

    heading = soup.find("h1")
    if heading:
        heading_text = heading.get_text(" ", strip=True)
        if heading_text:
            return heading_text[:180]

    return fallback


def extract_emails(soup: BeautifulSoup, html: str) -> list[str]:
    found = set(EMAIL_PATTERN.findall(html))

    for link in soup.select('a[href^="mailto:"]'):
        address = link.get("href", "").replace("mailto:", "").split("?")[0].strip()
        if EMAIL_PATTERN.fullmatch(address):
            found.add(address)

    return sorted(
        email.lower()
        for email in found
        if not email.lower().endswith(IGNORED_EMAIL_EXTENSIONS)
    )


def extract_phone(soup: BeautifulSoup) -> str:
    text = soup.get_text(" ", strip=True)
    matches = PHONE_PATTERN.findall(text)
    return matches[0].strip() if matches else ""


def verify_email_format(address: str) -> str:
    if not address or not EMAIL_PATTERN.fullmatch(address):
        return "invalid"
    return "format_valid_unconfirmed"


def extract_links(soup: BeautifulSoup, current_url: str, root_domain: str) -> list[str]:
    links = set()
    for anchor in soup.find_all("a", href=True):
        target = urljoin(current_url, anchor["href"]).split("#")[0]
        if allowed_url(target, root_domain):
            links.add(target.rstrip("/"))
    return sorted(links)


def classify_page_type(url: str) -> str:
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


def crawl_business(seed: dict[str, str], optouts: set[str]) -> list[dict[str, str]]:
    website = normalize_url(seed.get("website", ""))
    location = seed.get("location", "").strip()
    industry = seed.get("industry", "").strip()

    consent_basis = seed.get("consent_basis", "").strip()
    consent_source = seed.get("consent_source", "").strip()
    consent_notes = seed.get("consent_notes", "").strip()

    if not website:
        return []

    root_domain = domain_of(website)
    queue: list[tuple[str, int]] = [(website, 0)]
    visited: set[str] = set()
    records: list[dict[str, str]] = []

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
        business_name = extract_business_name(soup, root_domain)
        emails = extract_emails(soup, html)
        phone = extract_phone(soup)
        links = extract_links(soup, url, root_domain)
        page_label = classify_page_type(url)
        timestamp = utc_now_iso()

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
                "page_type": page_label,
                "scrape_status": status,
                "links_count": str(len(links)),
                "consent_basis": consent_basis,
                "consent_source": consent_source,
                "consent_notes": consent_notes,
                "outreach_eligible": "no",
                "outreach_status": "OPTED_OUT" if opted_out else "REVIEW_REQUIRED",
                "opted_out": str(opted_out).lower(),
                "initial_sent_at": "",
                "followup_sent_at": "",
                "last_updated": timestamp,
            })

        if depth < MAX_DEPTH:
            for link in links:
                if link not in visited:
                    queue.append((link, depth + 1))

        time.sleep(REQUEST_DELAY)

    return records


def merge_records(
    existing: list[dict[str, str]],
    new_records: list[dict[str, str]],
    optouts: set[str],
) -> list[dict[str, str]]:
    indexed: dict[tuple[str, str], dict[str, str]] = {
        (
            r.get("website", "").strip().lower(),
            r.get("contact_email", "").strip().lower(),
        ): r
        for r in existing
        if r.get("website") or r.get("contact_email")
    }

    for record in new_records:
        key = (
            record["website"].strip().lower(),
            record["contact_email"].strip().lower(),
        )

        if key in indexed:
            old = indexed[key]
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
                if old.get(field):
                    record[field] = old[field]

        indexed[key] = record

    return apply_optouts(list(indexed.values()), optouts)


def scrape_all(limit: int | None = None) -> None:
    optouts = load_optouts()
    existing = load_database(optouts)
    seeds = load_seeds()
    if limit is not None:
        seeds = seeds[:limit]

    new_records: list[dict[str, str]] = []
    for seed in seeds:
        print(f"\n[SCRAPING] {seed.get('website')} | {seed.get('location')}")
        try:
            results = crawl_business(seed, optouts)
            new_records.extend(results)
            print(f"[FOUND] {len(results)} email records")
        except Exception as error:
            print(f"[ERROR] {error}")

    database = merge_records(existing, new_records, optouts)
    save_database(database)

    print("\nDATABASE UPDATED")
    print(f"Total records: {len(database)}")
    print(f"Output: {DATABASE_FILE}")


def send_email(recipient: str, subject: str, body: str, dry_run: bool = False) -> None:
    if dry_run:
        print(f"[DRY-RUN] To: {recipient} | Subject: {subject}")
        return

    smtp_host = os.getenv("SMTP_HOST")
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    email_user = os.getenv("EMAIL_USER")
    email_pass = os.getenv("EMAIL_PASS")

    if not all((smtp_host, email_user, email_pass)):
        raise RuntimeError("Missing Zoho SMTP environment settings (SMTP_HOST, EMAIL_USER, EMAIL_PASS).")

    message = EmailMessage()
    message["From"] = email_user
    message["To"] = recipient
    message["Subject"] = subject
    message["List-Unsubscribe"] = f"<mailto:{SENDER_EMAIL}?subject=unsubscribe>"
    message.set_content(body)

    context = ssl.create_default_context()
    with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
        server.ehlo()
        server.starttls(context=context)
        server.ehlo()
        server.login(email_user, email_pass)
        server.send_message(message)


def send_eligible_outreach(dry_run: bool = False, limit: int | None = None) -> None:
    optouts = load_optouts()
    records = load_database(optouts)
    sent_count = 0

    for record in records:
        if limit is not None and sent_count >= limit:
            break

        address = record.get("contact_email", "").strip().lower()
        if not address:
            continue
        if address in optouts or record.get("opted_out") == "true":
            continue
        if record.get("outreach_eligible", "").strip().lower() != "yes":
            continue
        if record.get("outreach_status") != "READY":
            continue
        if record.get("email_verification") != "format_valid_unconfirmed":
            continue
        if not record.get("consent_source") or not record.get("consent_notes"):
            continue
        if record.get("initial_sent_at"):
            continue

        business = record.get("business_name") or "your company"
        body = (
            f"Hello,\n\n"
            f"I'm reaching out from Sanche Solutions.\n\n"
            f"We are developing a network of Alberta businesses and contractors\n"
            f"to identify relevant subcontracting and business opportunities.\n\n"
            f"I wanted to ask whether {business} is currently open to discussing\n"
            f"qualified business introductions relevant to your services.\n\n"
            f"If this isn't relevant, please reply with UNSUBSCRIBE and we will\n"
            f"ensure no further marketing messages are sent.\n\n"
            f"Sanche Solutions\n"
            f"{SENDER_EMAIL}\n"
            f"https://sanchesolutions.ca/\n\n"
            f"Business mailing address: {MAILING_ADDRESS}\n"
        )

        try:
            send_email(
                address,
                "Alberta Business Networking - Sanche Solutions",
                body,
                dry_run=dry_run,
            )
            if not dry_run:
                record["initial_sent_at"] = utc_now_iso()
                record["outreach_status"] = "INITIAL_SENT"
                record["last_updated"] = utc_now_iso()
                save_database(records)

            sent_count += 1
            print(f"[SENT] {address}")
            if not dry_run:
                time.sleep(SEND_DELAY)
        except Exception as error:
            print(f"[SEND FAILED] {address}: {error}")


def send_followups(dry_run: bool = False, limit: int | None = None) -> None:
    optouts = load_optouts()
    records = load_database(optouts)
    current = datetime.now(timezone.utc)
    sent_count = 0

    for record in records:
        if limit is not None and sent_count >= limit:
            break

        address = record.get("contact_email", "").strip().lower()
        if not address or address in optouts:
            continue
        if record.get("opted_out") == "true":
            continue
        if record.get("outreach_status") != "INITIAL_SENT":
            continue
        if record.get("followup_sent_at"):
            continue

        try:
            sent = datetime.fromisoformat(record["initial_sent_at"])
            if sent.tzinfo is None:
                sent = sent.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            continue

        if current - sent < timedelta(days=FOLLOWUP_DAYS):
            continue

        body = (
            f"Hello,\n\n"
            f"I'm following up on my previous message from Sanche Solutions.\n\n"
            f"If your company is interested in relevant Alberta business\n"
            f"introductions, I'd be happy to discuss further.\n\n"
            f"If you aren't interested, please reply UNSUBSCRIBE.\n\n"
            f"Sanche Solutions\n"
            f"{SENDER_EMAIL}\n"
            f"https://sanchesolutions.ca/\n\n"
            f"Business mailing address: {MAILING_ADDRESS}\n"
        )

        try:
            send_email(
                address,
                "Following Up - Sanche Solutions",
                body,
                dry_run=dry_run,
            )
            if not dry_run:
                record["followup_sent_at"] = utc_now_iso()
                record["outreach_status"] = "FOLLOWUP_SENT"
                record["last_updated"] = utc_now_iso()
                save_database(records)

            sent_count += 1
            print(f"[FOLLOW-UP] {address}")
            if not dry_run:
                time.sleep(SEND_DELAY)
        except Exception as error:
            print(f"[FOLLOW-UP FAILED] {address}: {error}")


def report() -> None:
    optouts = load_optouts()
    records = load_database(optouts)

    print("\nSANCHE SOLUTIONS - DATABASE REPORT")
    print("=" * 42)

    for city in ("Leduc", "Nisku", "Edmonton"):
        matching = [
            r for r in records
            if r.get("location", "").strip().lower() == city.lower()
        ]
        print(f"{city}: {len(matching)} records")

    print(f"\nTotal records: {len(records)}")
    print(
        "Unique businesses:",
        len({r.get("website") for r in records if r.get("website")}),
    )
    print(
        "Outreach eligible:",
        sum(r.get("outreach_eligible", "").strip().lower() == "yes" for r in records),
    )
    print(
        "Initial emails sent:",
        sum(bool(r.get("initial_sent_at")) for r in records),
    )
    print(
        "Follow-ups sent:",
        sum(bool(r.get("followup_sent_at")) for r in records),
    )
    print(
        "Opt-outs:",
        sum(r.get("opted_out") == "true" for r in records),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sanche Solutions Alberta B2B workflow"
    )
    parser.add_argument(
        "action",
        choices=["scrape", "send", "followup", "report"],
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview emails without sending via SMTP or modifying sent timestamps.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of seeds (for scrape) or emails (for send/followup) to process.",
    )
    return parser


if __name__ == "__main__":
    args = build_parser().parse_args()

    if args.action == "scrape":
        scrape_all(limit=args.limit)
    elif args.action == "send":
        send_eligible_outreach(dry_run=args.dry_run, limit=args.limit)
    elif args.action == "followup":
        send_followups(dry_run=args.dry_run, limit=args.limit)
    elif args.action == "report":
        report()
