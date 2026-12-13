import csv
import os
import re
import time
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
REQUEST_TIMEOUT = 10
DELAY_SECONDS = 1.5          # Polite pause between HTTP requests
MAX_SUBPAGES_PER_SEED = 4    # Cap followed /contact and /about pages per starting URL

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


def is_valid_email(email: str) -> bool:
    """Filter out obvious image/asset false positives and noreply addresses."""
    addr = email.lower().strip()
    if len(addr) < 6 or len(addr) > 254:
        return False
    if addr.endswith(IGNORED_EMAIL_EXTENSIONS):
        return False
    if addr.startswith(("noreply@", "no-reply@", "donotreply@", "do-not-reply@")):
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


def build_rows(
    seed_url: str,
    scraped_url: str,
    page_type: str,
    result: dict,
    seen_rows: set,
) -> list[dict]:
    """Build deduplicated CSV rows for a scraped page."""
    rows = []
    emails = result["emails"] or [""]

    for email in emails:
        row_key = (seed_url, scraped_url, email)
        if row_key in seen_rows:
            continue
        seen_rows.add(row_key)
        rows.append(
            {
                "seed_url": seed_url,
                "scraped_url": scraped_url,
                "page_type": page_type,
                "status": result["status"],
                "emails_found": email,
                "links_count": len(result["links"]),
                "sample_links": " | ".join(result["links"][:10]),
            }
        )

    return rows


def scrape_with_subpages(urls: list[str]) -> list[dict]:
    """Scrape seed URLs and follow discovered /contact and /about pages per domain."""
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
            all_rows.extend(build_rows(seed_url, seed_url, "seed", seed_result, seen_rows))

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
                    )
                )

                is_last_subpage = sub_index == len(subpages_to_follow) - 1
                if not is_last_subpage or index < len(urls) - 1:
                    time.sleep(DELAY_SECONDS)

    return all_rows


def save_to_csv(rows: list[dict], filename: str = OUTPUT_CSV) -> None:
    """Write scraped lead rows to a UTF-8 CSV file."""
    fieldnames = [
        "seed_url",
        "scraped_url",
        "page_type",
        "status",
        "emails_found",
        "links_count",
        "sample_links",
    ]
    with open(filename, mode="w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    target_urls = load_target_urls(URLS_FILE)
    results = scrape_with_subpages(target_urls)
    save_to_csv(results, OUTPUT_CSV)
    print(f"Done. Scraped {len(target_urls)} seed URL(s) and wrote {len(results)} row(s) to {OUTPUT_CSV}.")
